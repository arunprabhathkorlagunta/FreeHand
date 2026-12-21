"""Per-user browser setup. Local stand-ins for node and npm keep the suite offline."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from freehand import browser_mcp, cli, mcp, session


@pytest.fixture
def tools(tmp_path, monkeypatch):
    tools = tmp_path / "fake bin"
    tools.mkdir()
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    node = tools / "node"
    node.write_text('#!/bin/sh\nif [ "$1" = --version ]; then echo v20.1.0; else test -f "$1"; fi\n')
    node.chmod(0o755)
    npm = tools / "npm"
    npm.write_text("""#!/bin/sh
set -eu
test "$1" = ci
test -s package-lock.json
test -s show-actions.cjs
grep -q '"@playwright/mcp"' package.json
echo "$@" >> "$FREEHAND_HOME/installs"
mkdir -p node_modules/@playwright/mcp
touch node_modules/@playwright/mcp/cli.js
""")
    npm.chmod(0o755)
    return tools


def test_enable_is_idempotent_and_keeps_the_browser_out_of_application_folders(tools, tmp_path, monkeypatch, capsys):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    custom = {"files": {"command": "files"}}
    session.save_setting("mcp_servers", custom)
    assert cli.main(["mcp", "enable", "browser"]) == 0
    spec = session.read_settings()["mcp_servers"]["browser"]
    assert spec["command"] == str(tools / "node") and spec["persistent"]
    assert {"--isolated", "--sandbox", "--init-page"} <= set(spec["args"])
    home = session.settings_path().parent
    assert Path(spec["args"][0]).is_relative_to(home)
    assert "showActions" in Path(spec["args"][-1]).read_text()
    assert not list(project.iterdir())
    assert cli.main(["mcp", "enable", "browser"]) == 0
    installs = (home / "installs").read_text().splitlines()
    assert len(installs) == 1 and "--ignore-scripts" in installs[0]
    assert cli.main(["mcp"]) == 0
    assert "browser  Microsoft Playwright MCP (persistent)" in capsys.readouterr().out
    assert "- browser\n" in session.context_block(project)
    assert cli.main(["mcp", "remove", "browser"]) == 0
    assert session.read_settings()["mcp_servers"] == custom


def test_isolation_tracks_the_actual_directory_and_freehand_session(tools, tmp_path, monkeypatch):
    browser_mcp.enable()
    spec = session.read_settings()["mcp_servers"]["browser"]
    monkeypatch.setenv("FREEHAND_SESSION", "one")
    key = mcp._socket_path("browser", spec)
    assert key == mcp._socket_path("browser", spec)
    monkeypatch.setenv("FREEHAND_SESSION", "two")
    assert key != mcp._socket_path("browser", spec)
    monkeypatch.setenv("FREEHAND_SESSION", "one")
    monkeypatch.chdir(tmp_path)
    assert key != mcp._socket_path("browser", spec)


def test_unmanaged_browser_survives_enable(tools, capsys):
    custom = {"browser": {"command": "my-browser"}}
    session.save_setting("mcp_servers", custom)
    assert cli.main(["mcp", "enable", "browser"]) == 1
    assert "already exists" in capsys.readouterr().err
    assert session.read_settings()["mcp_servers"] == custom
    assert not (session.settings_path().parent / "installs").exists()


def test_registration_merges_changes_made_during_setup(monkeypatch):
    def install():
        session.save_setting("mcp_servers", {"other": {"command": "custom"}})
        return {"command": "node", "builtin": "browser"}

    monkeypatch.setattr(browser_mcp, "_install", install)
    browser_mcp.enable()
    assert set(session.read_settings()["mcp_servers"]) == {"browser", "other"}


def test_invalid_node_and_failed_install_leave_settings_intact(tools, capsys):
    session.save_setting("mcp_servers", {"other": {"command": "custom"}})
    before = session.read_settings()
    (tools / "npm").write_text("#!/bin/sh\necho private-error >&2\nexit 1\n")
    assert cli.main(["mcp", "enable", "browser"]) == 1
    message = capsys.readouterr().err
    assert "npm registry" in message and "private-error" not in message
    assert not list((session.settings_path().parent / "browser-mcp").iterdir())
    (tools / "node").write_text("#!/bin/sh\necho v18.0.1\n")
    assert cli.main(["mcp", "enable", "browser"]) == 1
    assert "20 or newer" in capsys.readouterr().err
    assert session.read_settings() == before
