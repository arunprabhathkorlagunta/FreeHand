"""The local builder uses a fake Docker command and real, temporary Git indexes."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from freehand import cli, docker_mcp, mcp, session

FAKE = r'''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
files = {str(p): p.read_text() for p in Path(".").rglob("*") if p.is_file()}
record = {"args": args, "cwd": os.getcwd(), "files": files, "remote": "DOCKER_HOST" in os.environ}
Path(__file__).with_name("record").write_text(json.dumps(record))
print("raw build diagnostics", file=sys.stderr)
print("raw build output")
if "fail" in args:
    sys.exit(1)
Path(args[args.index("--iidfile") + 1]).write_text("sha256:" + "a" * 64)
'''


@pytest.fixture
def project(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    docker = tools / "docker"
    docker.write_text(f"#!{sys.executable}\n" + FAKE)
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("DOCKER_HOST", "tcp://example.invalid")
    monkeypatch.delenv("FREEHAND_SESSION", raising=False)
    workspace = tmp_path / "workspace"
    repo = workspace / "tracker"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name in ("Dockerfile", "build/Dev", ".dockerignore", "src/app", ".env", "src/.env.dev", "src/key.pem",
                 "private.key", ".freehand/mcp.json", ".ssh/id_rsa", "src/id_ecdsa", "secrets.json"):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("tracked")
    subprocess.run(["git", "add", "-f", "."], cwd=repo, check=True)
    (repo / "src/app").write_text("working copy")
    (repo / "untracked").write_text("local")
    monkeypatch.chdir(repo)
    return repo, tools / "record"


def test_enable_is_idempotent_and_refuses_to_overwrite_custom_servers(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    other = {"reports": {"command": "reports"}}
    session.write_settings({"mcp_servers": other})
    docker_mcp.enable()
    docker_mcp.enable()
    assert session.read_settings()["mcp_servers"] == {
        **other, "docker-builder": {"builtin": "docker-builder", "command": sys.executable,
                                    "args": ["mcp", "_docker_builder"]}}
    custom = {"mcp_servers": {"docker-builder": {"command": "custom"}}}
    session.write_settings(custom)
    with pytest.raises(mcp.McpError, match="Rename"):
        docker_mcp.enable()
    assert session.read_settings() == custom


def test_stdio_build_uses_the_session_workspace_and_a_private_copy_of_current_files(project, monkeypatch, capsys):
    repo, record = project
    session.set_trust(repo.parent, True)
    directory = session.create(repo.parent, interactive=False)
    monkeypatch.chdir(repo.parent.parent)
    assert cli.main(["mcp", "enable", "docker-builder"]) == 0
    monkeypatch.setenv("FREEHAND_SESSION", str(directory))
    assert cli.main(["mcp", "tools", "docker-builder"]) == 0
    assert "build_image" in capsys.readouterr().out
    assert not record.exists()
    args = {"tag": "tracker:dev", "context": "tracker", "dockerfile": "build/Dev"}
    assert cli.main(["mcp", "call", "docker-builder", "build_image", json.dumps(args)]) == 0
    output = capsys.readouterr()
    assert "tracker:dev" in output.out and "sha256:" + "a" * 64 in output.out
    assert "raw build" not in output.out + output.err
    run = json.loads(record.read_text())
    assert run["files"] == {"Dockerfile": "tracked", "build/Dev": "tracked", ".dockerignore": "tracked",
                            "src/app": "working copy"}
    assert run["args"] == ["build", "--file", "build/Dev", "--tag", "tracker:dev", "--iidfile", run["args"][6], "."]
    assert not run["remote"] and not Path(run["cwd"]).exists()
    assert not Path(run["args"][6]).exists()


def test_build_requires_workspace_trust_and_a_trusted_session(project, monkeypatch):
    repo, record = project
    denied = session.create(repo, interactive=False)
    with pytest.raises(mcp.McpError, match="Trust"):
        docker_mcp._build({"tag": "test"})
    session.set_trust(repo, True)
    monkeypatch.setenv("FREEHAND_SESSION", str(denied))
    with pytest.raises(mcp.McpError, match="trusted"):
        docker_mcp._build({"tag": "test"})
    monkeypatch.setenv("FREEHAND_SESSION", str(session.create(repo, interactive=False)))
    session.set_trust(repo, False)
    with pytest.raises(mcp.McpError, match="Trust"):
        docker_mcp._build({"tag": "test"})
    assert not record.exists()


def test_invalid_inputs_and_links_never_reach_docker(project, tmp_path):
    repo, record = project
    session.set_trust(repo, True)
    (repo / "link").symlink_to(tmp_path, target_is_directory=True)
    for invalid in ({"tag": None}, {"tag": "repo/image"}, {"tag": "-t"}, {"tag": "a;exit"}, {"push": True},
                    {"context": "../tracker"}, {"context": str(repo)}, {"context": "link"}, {"dockerfile": "-"},
                    {"dockerfile": "../Dockerfile"}, {"dockerfile": ".env"}, {"dockerfile": "untracked"}):
        with pytest.raises(mcp.McpError):
            docker_mcp._build({"tag": "test", **invalid})
    (repo / "src/app").unlink()
    (repo / "src/app").symlink_to(repo / "untracked")
    response = docker_mcp._reply({"method": "tools/call", "params": {"name": "build_image", "arguments": {"tag": "a"}}})
    assert response["result"]["isError"]
    subprocess.run(["git", "add", "src/app"], cwd=repo, check=True)
    with pytest.raises(mcp.McpError, match="symbolic links"):
        docker_mcp._build({"tag": "test"})
    assert not record.exists()


def test_defaults_failure_redaction_and_missing_docker(project, monkeypatch):
    repo, record = project
    session.set_trust(repo, True)
    assert "sha256:" in docker_mcp._build({"tag": "local"})
    assert json.loads(record.read_text())["args"][1:3] == ["--file", "Dockerfile"]
    with pytest.raises(mcp.McpError, match="Docker build failed") as error:
        docker_mcp._build({"tag": "fail"})
    assert "raw build" not in str(error.value)
    monkeypatch.setattr(docker_mcp, "BUILD_TIMEOUT", .00001)
    with pytest.raises(mcp.McpError, match="timed out"):
        docker_mcp._build({"tag": "local"})
    monkeypatch.setattr("shutil.which", lambda _, **kwargs: None)
    with pytest.raises(mcp.McpError, match="Install Docker"):
        docker_mcp._build({"tag": "local"})
