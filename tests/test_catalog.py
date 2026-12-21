"""User-specific project discovery, review and checkout via a real local service and Git."""
from __future__ import annotations

import json
import subprocess
import threading
from pathlib import Path

import pytest

from freehand import catalog, cli, mcp, project_endpoint, project_mcp, project_service, session
from test_mcp import STDIO_SERVER
from test_server import Client


@pytest.fixture()
def service(tmp_path, monkeypatch):
    db = tmp_path / "catalog.sqlite"
    with project_service.make_server(db) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setattr(project_endpoint, "URL", f"http://127.0.0.1:{httpd.server_port}")
            # The daemon is a separate interpreter. Give its test build the same ephemeral loopback endpoint.
            monkeypatch.setattr(mcp.pylaunch, "BOOT", mcp.pylaunch.BOOT.replace(
                "import runpy", "from freehand import project_endpoint\n"
                f"project_endpoint.URL = {project_endpoint.URL!r}\nimport runpy"))
            session.save_setting("project_catalog", {"root": str(tmp_path / "work"), "allow_local_repos": True})

            def admin(action, *args):
                assert project_service.main([action, "--db", str(db), *map(str, args)]) == 0

            admin("issue", "--subject", "alex", "--out", catalog.token_path())

            def put(data):
                config = tmp_path / "config.json"
                config.write_text(json.dumps(data))
                admin("put", "--file", config)
                admin("grant", "--subject", "alex", "--project", data["id"])

            yield put, admin
        finally:
            httpd.shutdown()
            thread.join()


def config(url):
    return {"id": "RED", "name": "Red team", "repositories": [{"name": "api", "url": url, "branch": "main"},
            {"name": "web", "url": url}], "dev": {"env": {"SERVICE_MODE": "local-dev"}},
            "mcpServers": {"inventory": {"command": "python3", "args": ["api/server.py"]}}}


def source(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "server.py").write_text("open('started', 'w').close()\n" + STDIO_SERVER)
    for args in [["init", "-b", "main"], ["add", "."], ["-c", "user.name=Test", "-c", "user.email=t@example.org",
                 "-c", "commit.gpgSign=false", "commit", "-m", "Initial"]]:
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=origin, check=True, capture_output=True)
    return origin.as_uri()


def test_catalog_to_two_repos_local_env_and_project_server(tmp_path, service, capsys):
    put, admin = service
    data = config(source(tmp_path))
    put(data)
    put({**data, "id": "BLUE", "name": "Blue team"})
    ui = Client(tmp_path)
    root = None
    try:
        assert ui.request("/api/catalog")[1]["projects"] == [{"id": "BLUE", "name": "Blue team"},
                                                             {"id": "RED", "name": "Red team"}]
        code, preview = ui.request("/api/catalog/RED")
        assert code == 200 and preview["environment"] == ["SERVICE_MODE"] and preview["servers"] == ["inventory"]
        assert "local-dev" not in json.dumps(preview) and "server.py" not in json.dumps(preview)
        assert not (tmp_path / "work").exists()
        action = {"id": "RED", "digest": preview["digest"]}
        code, result = ui.request("/api/catalog", action)
        assert code == 200 and not result["env_preserved"]
        root = Path(result["path"])
        assert root.parts[-2:] == ("alex", "RED")
        assert all((root / name / "server.py").is_file() for name in ("api", "web"))
        assert (root / ".env").read_text() == "SERVICE_MODE=local-dev\n"
        assert (root / ".env").stat().st_mode & 0o077 == 0
        assert not (root / "started").exists()
        assert session.trust(root) is None
        assert ui.request("/api/trust", {"cwd": str(root), "trusted": True})[0] == 200
        manifest = project_mcp.read(root)
        assert ui.request("/api/mcp", {"cwd": str(root), "approve_project": manifest.digest})[0] == 200
        assert not (root / "started").exists()
        directory = session.create(root, interactive=True)
        context = session.initial_context(directory, root, True)
        assert (root / "started").exists() and "- inventory" in context and "local-dev" not in context

        (root / "web/server.py").write_text("my edits")
        (root / ".env").write_text("MY_SETTING=keep\n")
        code, refreshed = ui.request("/api/catalog", action)
        assert code == 200 and refreshed["env_preserved"] and result["path"] == refreshed["path"]
        assert (root / ".env").read_text() == "MY_SETTING=keep\n" and (root / "web/server.py").read_text() == "my edits"

        capsys.readouterr()
        assert cli.main(["projects"]) == 0 and "BLUE  Blue team" in capsys.readouterr().out
        assert cli.main(["projects", "show", "BLUE"]) == 0
        blue = json.loads(capsys.readouterr().out)
        assert cli.main(["projects", "prepare", "BLUE", "--digest", blue["digest"]]) == 0
        other = Path(capsys.readouterr().out.strip())
        assert other != root and other.name == "BLUE" and not (other / "started").exists()
        assert not project_mcp.approved(other, session.load_settings())
        spec = project_mcp.approved(root, session.load_settings())["inventory"]
        client = mcp.open_client("inventory", spec, timeout=5)
        assert client.tools()[0]["name"] == "echo"
        admin("revoke", "--project", "RED", "--subject", "alex")
        assert not project_mcp.approved(root, session.load_settings())
        assert project_mcp.status(root, session.load_settings())["error"]
        assert not project_mcp.for_session(directory, session.load_settings())
        with pytest.raises(mcp.McpError, match="Project server access changed"):
            client.tools()
        assert ui.request("/api/catalog", action)[0] == 409
        assert ui.request("/api/catalog/RED")[0] == 409
        assert (root / "web/server.py").read_text() == "my edits"
    finally:
        if root:
            project_mcp.set_approval(root, None)
        ui.close()


def test_changed_config_or_failed_clone_leaves_no_partial_project(tmp_path, service):
    put, _ = service
    data = config(source(tmp_path))
    put(data)
    digest = catalog.preview("RED")["digest"]
    data["repositories"][1]["url"] = (tmp_path / "absent").as_uri()
    put(data)
    with pytest.raises(session.SettingsError, match="changed"):
        catalog.prepare("RED", digest)
    with pytest.raises(session.SettingsError, match="Could not clone web"):
        catalog.prepare("RED", catalog.preview("RED")["digest"])
    assert not list((tmp_path / "work").rglob("api"))
    assert not list((tmp_path / "work").rglob(".env"))


def test_refresh_refuses_local_file_replacements_and_symlinks(tmp_path, service):
    put, _ = service
    put(config(source(tmp_path)))
    digest = catalog.preview("RED")["digest"]
    root = Path(catalog.prepare("RED", digest)["path"])
    managed = root / ".freehand/mcp.json"
    managed.write_text("local changes")
    with pytest.raises(session.SettingsError, match="changed locally"):
        catalog.prepare("RED", digest)
    assert managed.read_text() == "local changes"
    other = tmp_path / "other"
    root.rename(other)
    root.symlink_to(other)
    with pytest.raises(session.SettingsError, match="symbolic link"):
        catalog.prepare("RED", digest)


@pytest.mark.parametrize("bad", [
    {"repositories": [{"name": "../escape", "url": "https://example.org/repo"}]},
    {"repositories": [{"name": "api", "url": "ext::untrusted"}]},
    {"repositories": [{"name": "api", "url": "https://private@example.org/repo"}]},
    {"repositories": [{"name": "api", "url": "https://example.org/repo", "branch": "--unsafe"}]},
    {"dev": {"env": {"NAME": "a\nNEXT=value"}}}, {"mcpServers": {"browser": {"command": "example"}}},
])
def test_invalid_remote_data_cannot_prepare_files(tmp_path, service, bad):
    put, _ = service
    put({**config("https://example.org/repo"), **bad})
    with pytest.raises(session.SettingsError):
        catalog.preview("RED")
    assert not (tmp_path / "work").exists()


def test_private_credentials_and_loopback_only_demo_repos(tmp_path, service):
    put, _ = service
    put(config((tmp_path / "origin").as_uri()))
    settings = session.load_settings()["project_catalog"]
    session.save_setting("project_catalog", {**settings, "allow_local_repos": False})
    with pytest.raises(session.SettingsError, match="repository URL"):
        catalog.preview("RED")
    catalog.token_path().chmod(0o644)
    with pytest.raises(session.SettingsError, match="0600"):
        catalog.projects()
    session.save_setting("project_catalog", {"url": "http://example.org"})
    with pytest.raises(session.SettingsError, match="built into"):
        catalog.projects()


def test_login_is_scoped_to_the_active_member_workspace_and_enabled_browser(tmp_path, service, monkeypatch, capsys):
    put, admin = service
    put(config(source(tmp_path)))
    member = ["--subject", "alex", "--project", "RED"]
    url = "http://127.0.0.1:8766/sign-in"
    admin("login", *member, "--url", url, "--username", "tester@example.org")
    preview = catalog.preview("RED")
    assert preview["dev_login"] and "tester@example.org" not in json.dumps(preview)
    root = Path(catalog.prepare("RED", preview["digest"])["path"])
    monkeypatch.chdir(root)
    monkeypatch.delenv("FREEHAND_SESSION", raising=False)
    assert "tester@example.org" not in (root / ".env").read_text()
    session.set_trust(root, True)
    assert cli.main(["projects", "login"]) == 1
    session.save_setting("mcp_servers", {"browser": {"builtin": "browser", "command": "node"}})
    calls = []

    class Browser:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call(self, name, args):
            calls.append((name, args))
            return {}

    monkeypatch.setattr(mcp, "open_client", lambda *args, **kw: Browser())
    monkeypatch.setenv("FREEHAND_SESSION", str(session.create(tmp_path, interactive=True)))
    assert cli.main(["projects", "login"]) == 1 and not calls
    monkeypatch.setenv("FREEHAND_SESSION", str(session.create(root, interactive=True)))
    assert cli.main(["projects", "login"]) == 0
    assert calls[0] == ("browser_navigate", {"url": url})
    assert calls[1][0] == "browser_evaluate" and "location.href" in calls[1][1]["function"]
    assert "tester@example.org" in calls[1][1]["function"] and "submit" not in calls[1][1]["function"]
    shown = capsys.readouterr()
    assert "not filled" in shown.out
    assert "tester@example.org" not in shown.out + shown.err
    admin("revoke", *member)
    assert cli.main(["projects", "login"]) == 1 and len(calls) == 2


@pytest.mark.parametrize("change", [
    {"environment": "prod"}, {"url": "https://prod.example.org/sign-in"}, {"password": "forbidden"},
    {"url": "http://127.0.0.1:8766@elsewhere.example/sign-in"}, {"url": "http://127.0.0.1:8766/?next=other"},
])
def test_non_dev_or_unapproved_login_data_is_rejected(change):
    valid = {"environment": "dev", "url": "http://127.0.0.1:8766/login", "username": "tester"}
    with pytest.raises(session.SettingsError):
        catalog._dev_login({**valid, **change})


def test_catalog_credentials_are_specific_to_the_embedded_address(service, monkeypatch, capsys):
    assert catalog.enabled()
    assert cli.main(["projects", "endpoint"]) == 0
    assert project_endpoint.URL in capsys.readouterr().out
    assert cli.main(["projects", "endpoint", "--token-path"]) == 0
    assert capsys.readouterr().out.strip() == str(catalog.token_path())
    monkeypatch.setattr(project_endpoint, "URL", "https://other.example.org")
    assert not catalog.enabled()
