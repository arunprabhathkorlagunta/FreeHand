"""The local Project Catalog authenticates each request and lists only current memberships."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import urllib.error
import urllib.request
from contextlib import closing

import pytest

from freehand import project_service


@pytest.fixture
def catalog(tmp_path):
    db = tmp_path / "catalog.db"

    def admin(action, *args):
        return project_service.main([action, "--db", str(db), *map(str, args)])

    with project_service.make_server(db) as server:
        assert server.server_address[0] == "127.0.0.1"
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()

        def get(path="", token=None):
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/v1/projects{path}")
            if token:
                req.add_header("Authorization", "Bearer " + token)
            try:
                response = urllib.request.urlopen(req, timeout=5)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                assert response.headers["Cache-Control"] == "no-store"
                return response.status, json.load(response)

        try:
            yield db, admin, get
        finally:
            server.shutdown()
            thread.join()


def test_current_membership_controls_both_the_list_and_the_configuration(catalog, tmp_path):
    _, admin, get = catalog
    out = tmp_path / "personal"
    assert admin("issue", "--subject", "Maya", "--out", out) == 0
    token = out.read_text().strip()
    source = tmp_path / "config.json"
    config = {"id": "Docs_1", "name": "Docs", "repositories": [{"name": "web", "url": "https://example.org/web"}],
              "dev": {"env": {"MODE": "dev"}}, "mcpServers": {}}
    source.write_text(json.dumps(config))
    assert admin("put", "--file", source) == 0
    assert admin("grant", "--subject", "maya", "--project", "Docs_1") == 0
    empty = {"subject": "Maya", "projects": []}
    assert get("", token) == (200, empty)
    assert get("/Docs_1/config", token)[0] == 404
    assert admin("grant", "--subject", "Maya", "--project", "Docs_1") == 0
    assert get("", token) == (200, {"subject": "Maya", "projects": [{"id": "Docs_1", "name": "Docs"}]})
    assert get("/docs_1/config", token)[0] == 404
    config["name"] = "Updated"
    source.write_text(json.dumps(config))
    assert admin("put", "--file", source) == 0
    assert get("/Docs_1/config", token) == (200, {**config, "subject": "Maya"})
    assert admin("revoke", "--subject", "Maya", "--project", "Docs_1") == 0
    assert get("", token) == (200, empty)
    assert get("/Docs_1/config", token)[0] == 404


def test_personal_tokens_are_private_and_rotate_only_on_success(catalog, tmp_path, capsys):
    db, admin, get = catalog
    assert get()[0] == 401
    out = tmp_path / "personal"
    assert admin("issue", "--subject", "BA", "--out", out) == 0
    token = out.read_text().strip()
    assert token and out.stat().st_mode & 0o077 == 0
    with closing(sqlite3.connect(db)) as conn:
        digest = conn.execute("SELECT digest FROM credentials").fetchone()[0]
        assert digest == hashlib.sha256(token.encode("ascii")).hexdigest()
    assert token.encode() not in db.read_bytes()
    assert get("/Docs/config", token + "x")[0] == 401
    assert admin("issue", "--subject", "BA", "--out", out) != 0
    assert out.read_text().strip() == token and get("", token)[0] == 200
    second = tmp_path / "replacement"
    assert admin("issue", "--subject", "BA", "--out", second) == 0
    assert get("", token)[0] == 401 and get("", second.read_text().strip())[0] == 200
    captured = capsys.readouterr()
    assert token not in captured.out + captured.err and second.read_text().strip() not in captured.out + captured.err


def test_catalog_rejects_invalid_identifiers_and_subjects_from_project_files(catalog, tmp_path):
    _, admin, _ = catalog
    source = tmp_path / "config.json"
    base = {"id": "Web", "name": "Web", "repositories": [], "dev": {"env": {}}, "mcpServers": {}}
    for change in ({"id": "../web"}, {"id": "x" * 65}, {"subject": "admin"}, {"mcpServers": []}, {"dev": []},
                   {"dev": {"env": {}, "login": {}}}, {"dev": {"env": {}, "unknown": True}}):
        source.write_text(json.dumps({**base, **change}))
        assert admin("put", "--file", source) != 0
    assert admin("grant", "--subject", "BA", "--project", "Web") != 0
    assert admin("issue", "--subject", "non-ascii-é", "--out", tmp_path / "invalid") != 0
    assert not (tmp_path / "invalid").exists()


def test_dev_login_is_personal_and_disappears_on_clear_or_revoke(catalog, tmp_path):
    _, admin, get = catalog
    source = tmp_path / "config.json"
    config = {"name": "Web", "repositories": [], "dev": {"env": {"MODE": "dev"}}, "mcpServers": {}}
    for key in ("A", "B"):
        source.write_text(json.dumps({**config, "id": key}))
        assert admin("put", "--file", source) == 0
    member = ("--subject", "Maya", "--project", "A")
    url = "https://dev.example.org/signin"
    assert admin("login", *member, "--url", url, "--username", "demo") != 0
    for subject in ("Maya", "Sam"):
        assert admin("grant", "--subject", subject, "--project", "A") == 0
        assert admin("issue", "--subject", subject, "--out", tmp_path / subject) == 0
    assert admin("grant", "--subject", "Maya", "--project", "B") == 0

    def dev(subject, project="A"):
        token = (tmp_path / subject).read_text().strip()
        return get(f"/{project}/config", token)[1]["dev"]

    assert admin("login", *member, "--url", "http://127.0.0.1:5000/", "--username", "demo") == 0
    assert admin("login", *member, "--url", url, "--username", "maya-dev") == 0
    login = {"environment": "dev", "url": url, "username": "maya-dev"}
    assert dev("Maya") == {**config["dev"], "login": login}
    assert dev("Sam") == dev("Maya", "B") == config["dev"]
    assert admin("clear-login", *member) == 0
    assert dev("Maya") == config["dev"]
    assert admin("login", *member, "--url", url, "--username", "demo") == 0
    assert admin("revoke", *member) == admin("grant", *member) == 0
    assert dev("Maya") == config["dev"]


def test_dev_login_rejects_unsafe_urls_and_invalid_usernames(catalog, tmp_path):
    _, admin, _ = catalog
    source = tmp_path / "config.json"
    source.write_text('{"id":"A","name":"Web","repositories":[],"dev":{"env":{}},"mcpServers":{}}')
    assert admin("put", "--file", source) == 0
    member = ("--subject", "Maya", "--project", "A")
    assert admin("grant", *member) == 0
    for url in ("http://example.org", "https://user@example.org", "file:///test", "https://example.org?query",
                "https://example.org/#fragment", "https://example.org:bad", "http://localhost.example.org"):
        assert admin("login", *member, "--url", url, "--username", "demo") != 0
    for username in ("", "  ", "two\nlines", "a" * 129):
        assert admin("login", *member, "--url", "https://example.org/", "--username", username) != 0
