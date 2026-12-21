"""Exercise project MCP discovery, startup and revocation with local servers only."""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import time

import pytest
from test_acp_mcp import http_server
from test_mcp import STDIO_SERVER

from freehand import cli, mcp, project_mcp, session


def project(root, servers):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".freehand").mkdir()
    (root / ".freehand/mcp.json").write_text(json.dumps({"mcpServers": servers}))
    folder = root / "src"
    folder.mkdir()
    return folder


def wait_for_shutdown(paths):
    deadline = time.monotonic() + 5
    while any(path.exists() for path in paths) and time.monotonic() < deadline:
        time.sleep(.05)
    assert not any(path.exists() for path in paths)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="persistent servers use Unix sockets")
def test_sessions_keep_their_own_project_server_until_revocation_or_edit(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("FREEHAND_SESSION", raising=False)
    roots = [tmp_path / "north", tmp_path / "south"]
    sessions, sockets = {}, []
    try:
        for root in roots:
            # Identical manifests in different checkouts must never share an approval or a process.
            folder = project(root, {"tracker": {"command": sys.executable, "args": ["server.py"]}})
            (root / "server.py").write_text(
                "from pathlib import Path\n"
                "with Path('starts').open('a') as f: f.write('1')\n"
                + STDIO_SERVER.replace("token: {os.environ.get('FAKE_TOKEN')}", "project: {Path.cwd().name}")
            )
            monkeypatch.chdir(folder)
            assert cli.main(["mcp", "approve"]) == 1
            session.set_trust(folder, True)
            assert cli.main(["mcp", "list"]) == 0
            assert "freehand mcp approve" in capsys.readouterr().out
            pending = session.create(folder, interactive=False)
            assert "- tracker\n" not in session.initial_context(pending, folder, True)
            assert cli.main(["mcp", "approve"]) == 0
            assert cli.main(["mcp", "list"]) == 0
            assert "tracker  project command" in capsys.readouterr().out
            directory = sessions[root] = session.create(folder, interactive=False)
            assert not (root / "starts").exists()

            spec = project_mcp.approved(folder, session.load_settings())["tracker"]
            sockets.append(mcp._socket_path("tracker", spec))
            assert "- tracker\n" in session.initial_context(directory, folder, True)
            assert capsys.readouterr().err == ""
            assert (root / "starts").read_text() == "1"
            assert sockets[-1].is_socket()

        assert sockets[0] != sockets[1]
        for root, other in zip(roots, reversed(roots)):
            monkeypatch.chdir(other)
            monkeypatch.setenv("FREEHAND_SESSION", str(sessions[root]))
            assert cli.main(["mcp", "revoke"]) == 1
            assert cli.main(["mcp", "approve"]) == 1
            assert cli.main(["mcp", "tools", "tracker"]) == 0
            assert "echo  Say it back." in capsys.readouterr().out
            assert cli.main(["mcp", "call", "tracker", "echo", '{"text":"hello"}']) == 0
            assert capsys.readouterr().out == f"hello | roots: -32601 | project: {root.name}\n"
            assert (root / "starts").read_text() == "1"

        monkeypatch.delenv("FREEHAND_SESSION")
        revoked, edited = roots
        monkeypatch.chdir(revoked)
        assert cli.main(["mcp", "revoke"]) == 0
        manifest = edited / ".freehand/mcp.json"
        manifest.write_bytes(manifest.read_bytes() + b"\n")
        wait_for_shutdown(sockets)

        for root in roots:
            fresh = session.create(root, interactive=False)
            assert "- tracker\n" not in session.initial_context(fresh, root, True)
            monkeypatch.setenv("FREEHAND_SESSION", str(sessions[root]))
            assert cli.main(["mcp", "tools", "tracker"]) == 2
            assert (root / "starts").read_text() == "1"
    finally:
        for root in sessions:
            project_mcp.set_approval(root, None)
        wait_for_shutdown(sockets)


def test_http_initialization_expands_headers_and_reports_an_unreachable_peer_safely(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("FREEHAND_SESSION", raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with http_server("online") as (remote, seen, _, value), socket.socket() as offline:
        # Reserve an unused port without listening so startup fails locally and predictably.
        offline.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{offline.getsockname()[1]}/mcp"
        monkeypatch.setenv("TEST_HEADER", value)
        headers = {"Authorization": "${TEST_HEADER}"}
        folder = project(tmp_path / "app", {
            "online": {"url": remote["url"], "headers": headers},
            "offline": {"url": address, "headers": headers},
        })
        monkeypatch.chdir(folder)
        session.set_trust(folder, True)
        assert cli.main(["mcp", "approve"]) == 0
        assert cli.main(["mcp", "list"]) == 0
        directory = session.create(folder, interactive=False)
        assert not seen
        context = session.initial_context(directory, folder, True)
        captured = capsys.readouterr()
        visible = context + captured.out + captured.err + (directory / "config.json").read_text()
        if value in visible:
            pytest.fail("A project HTTP header leaked into session data or terminal output")
        assert remote["url"] not in visible and address not in visible
        assert captured.err == ("Could not connect to project MCP server offline. "
                                "Retry with `freehand mcp tools offline`.\n")
        assert "- online\n" in context and "- offline\n" in context
        assert [msg["method"] for msg, _ in seen] == ["initialize", "notifications/initialized"]
        assert all(fields["Authorization"] == value for _, fields in seen)
