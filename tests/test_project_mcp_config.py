"""Project MCP declarations and exact-file approval, without starting any servers."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from freehand import mcp, project_mcp, session


@pytest.fixture
def path(tmp_path: Path) -> Path:
    directory = tmp_path / ".freehand"
    directory.mkdir()
    return directory / "mcp.json"


def test_read_normalizes_transports_without_expanding_variables(tmp_path, path):
    assert project_mcp.read(tmp_path) is None
    entries = {
        "local": {"type": "stdio", "command": "/My Tools/node", "args": ["run.js"], "env": {"MODE": "${MODE}"}},
        "logs": {"type": "http", "url": "https://example.org/mcp", "headers": {"X-Region": "${REGION}"}},
        "off": {"command": "unused", "disabled": True},
    }
    raw = json.dumps({"mcpServers": entries}).encode() + b"\r\n"
    path.write_bytes(raw)
    manifest = project_mcp.read(tmp_path)
    assert manifest.digest == hashlib.sha256(raw).hexdigest()
    assert manifest.servers == {
        "local": {"command": "/My Tools/node", "args": ["run.js"], "env": {"MODE": "${MODE}"},
                  "cwd": str(tmp_path.resolve()), "persistent": True},
        "logs": {"url": "https://example.org/mcp", "headers": {"X-Region": "${REGION}"}},
    }


@pytest.mark.parametrize("raw", [
    b"\xff", b"{", b"[]", b"{}", b'{"mcpServers":[]}', b'{"mcpServers":{},"mcp_servers":{}}',
    b'{"mcpServers":{},"extra":{}}', b'{"mcpServers":{},"mcpServers":{}}',
    b'{"mcpServers":{"a":{"command":"one","command":"two"}}}',
    b'{"mcpServers":{"a":{"command":"one"},"a":{"command":"two"}}}',
    b" " * (project_mcp.MAX_BYTES + 1),
], ids=["encoding", "syntax", "array", "empty", "list", "aliases", "extra", "root", "field", "server", "size"])
def test_invalid_files_are_rejected(tmp_path, path, raw):
    path.write_bytes(raw)
    with pytest.raises(mcp.McpError):
        project_mcp.read(tmp_path)


@pytest.mark.parametrize("item", [
    None, {}, {"command": ""}, {"command": " "}, {"command": "node run.js"}, {"command": "bad\x00name"},
    {"command": 1}, {"command": "run", "args": [None]}, {"command": "run", "env": {"A=B": "c"}},
    {"command": "run", "disabled": "false"}, {"command": "run", "type": "http"},
    {"command": "run", "url": "https://example.org"}, {"command": "run", "_literal": True},
    {"command": "run", "cwd": ".."}, {"command": "run", "persistent": False}, {"command": "run", "builtin": "browser"},
    {"url": "file:///tmp"}, {"url": "https://example.org:bad"}, {"url": "https://example.org/#part"},
    {"url": "https://private-value@example.org"}, {"url": "https://example.org", "type": "sse"},
    {"url": "https://example.org", "headers": {"X-Info": "private-value\nnext"}},
    {"url": "https://example.org", "headers": {"Name": "first", "name": "second"}},
])
def test_invalid_specs_do_not_echo_their_contents(tmp_path, path, item):
    path.write_text(json.dumps({"mcpServers": {"tools": item}}))
    with pytest.raises(mcp.McpError) as exc:
        project_mcp.read(tmp_path)
    assert "private-value" not in str(exc.value)


@pytest.mark.parametrize("names", [["browser"], ["docker-builder"], ["bad name"], [f"tool{i}" for i in range(33)]])
def test_names_and_server_limit(tmp_path, path, names):
    path.write_text(json.dumps({"mcpServers": dict.fromkeys(names, {"command": "run"})}))
    with pytest.raises(mcp.McpError):
        project_mcp.read(tmp_path)


@pytest.mark.parametrize("directory", [True, False])
def test_links_cannot_redirect_the_manifest(tmp_path, directory):
    root, other = tmp_path / "project", tmp_path / "other"
    root.mkdir()
    other.mkdir()
    (other / "mcp.json").write_text('{"mcpServers":{}}')
    if directory:
        (root / ".freehand").symlink_to(other, target_is_directory=True)
    else:
        (root / ".freehand").mkdir()
        (root / ".freehand/mcp.json").symlink_to(other / "mcp.json")
    with pytest.raises(mcp.McpError):
        project_mcp.read(root)


def test_approval_requires_current_project_trust_and_exact_bytes(tmp_path, path, monkeypatch):
    child = tmp_path / "subfolder"
    child.mkdir()
    monkeypatch.setattr(session, "git_root", lambda cwd: tmp_path.resolve())
    root = str(tmp_path.resolve())
    raw = b'{"mcp_servers":{"local":{"command":"run"},"logs":{"url":"http://localhost:8080"}}}'
    path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    settings = {"projects": {root: "trusted"}, "mcp_servers": {"logs": {"command": "mine"}}}
    assert project_mcp.read(child) is None
    assert project_mcp.approved(child, settings) == {}
    settings["project_mcp_approvals"] = {root: digest}
    assert project_mcp.approved(child, settings) == {
        "local": {"command": "run", "args": [], "env": {}, "cwd": root, "persistent": True,
                  "_project_root": root, "_project_digest": digest},
    }
    settings["projects"][root] = "untrusted"
    assert project_mcp.approved(child, settings) == {}
    settings["projects"][root] = "trusted"
    for changed in (raw + b"\n", b"{"):
        path.write_bytes(changed)
        assert project_mcp.approved(child, settings) == {}
    path.unlink()
    assert project_mcp.approved(child, settings) == {}
