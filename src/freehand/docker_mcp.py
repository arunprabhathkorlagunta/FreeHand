"""A stdio MCP server for local Docker builds from a trusted workspace's tracked working files."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

from freehand import __version__, mcp, session
from freehand.runtime import pylaunch

NAME = "docker-builder"
BUILD_TIMEOUT = 600
TAG = r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?"
TOOL = {
    "name": "build_image",
    "description": "Build a local Docker image from tracked working files. Review the Dockerfile first. "
                   "For a multi-repository workspace, set context to the repository folder. No push or run.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["tag"], "properties": {
        "tag": {"type": "string", "description": "Local name such as tracker:dev", "pattern": f"^{TAG}$"},
        "context": {"type": "string", "default": ".", "description": "Folder relative to the workspace"},
        "dockerfile": {"type": "string", "default": "Dockerfile", "description": "File relative to the context"},
    }},
}


def enable() -> None:
    """Register the built-in server without installing or contacting Docker."""
    args = ["mcp", "_docker_builder"]
    if not getattr(sys, "frozen", False):
        args = pylaunch.module_command("freehand", *args)[1:]
    spec = {"builtin": NAME, "command": sys.executable, "args": args}
    with session._settings_lock():
        settings = session.read_settings()
        servers = settings.get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise mcp.McpError("Fix mcp_servers in config.json before enabling Docker Image Builder.")
        current = servers.get(NAME)
        if current == spec:
            return
        if NAME in servers and (not isinstance(current, dict) or current.get("builtin") != NAME):
            raise mcp.McpError("Rename the existing docker-builder MCP server before enabling Docker Image Builder.")
        settings["mcp_servers"] = {**servers, NAME: spec}
        session.write_settings(settings)


def _workspace() -> Path:
    active = os.environ.get("FREEHAND_SESSION")
    if active is None:
        root = Path.cwd()
    else:
        directory = Path(active)
        if (not directory.is_absolute() or directory.is_symlink()
                or directory.parent.resolve() != session.sessions_dir().resolve()
                or any((directory / name).is_symlink() for name in ("session.json", "config.json"))):
            raise mcp.McpError("Open a trusted Freehand project session before building.")
        info = session.info(directory)
        config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
        if (not isinstance(config, dict) or config.get("project_instructions") is not True
                or not session.project_path(info) or not isinstance(info.get("cwd"), str)):
            raise mcp.McpError("Docker builds require a trusted project session.")
        root = Path(info["cwd"])
    if not root.is_absolute() or root.resolve() != root or session.trust(root) is not True:
        raise mcp.McpError("Trust this workspace in Freehand before building an image.")
    return root


def _private(path: Path) -> bool:
    excluded = {".git", ".freehand", ".ssh", ".aws", ".docker", ".npmrc", ".netrc", ".git-credentials",
                "auth.json", "credentials", "credentials.json", "secrets", "secrets.json"}
    return any(part in excluded or part.startswith((".env", "id_rsa", "id_ed25519", "id_dsa", "id_ecdsa"))
               or part.endswith((".pem", ".key", ".p12", ".pfx", ".ppk", ".jks", ".p8"))
               for part in path.as_posix().lower().split("/"))


def _relative(value: str) -> Path:
    if not isinstance(value, str) or not value or re.search(r"[\x00-\x1f\\:]", value):
        raise mcp.McpError("Use a relative path inside the workspace.")
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or _private(path) or str(path).startswith("-"):
        raise mcp.McpError("Use a relative, non-private path inside the workspace without '..'.")
    return path


def _copy(root: Path, relative: Path, target: Path) -> None:
    # Pin every directory so a concurrent checkout cannot redirect reads through a symlink.
    with ExitStack() as stack:
        directory = None
        try:
            for part in (root, *relative.parts[:-1]):
                directory = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return  # Tracked but deleted in this working tree.
        stack.callback(os.close, fd)
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise mcp.McpError("The build context must contain only regular files.")
        target.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(fd, "rb", closefd=False) as source, target.open("xb") as out:
            shutil.copyfileobj(source, out)
        target.chmod(mode & 0o777)


def _stage(root: Path, context: Path, stage: Path, env: dict[str, str]) -> None:
    folder = root / context
    if folder.resolve() != folder or not folder.is_dir():
        raise mcp.McpError("Choose a real build context directory in this workspace without symbolic links.")
    try:
        listing = subprocess.run([*session.GIT, "ls-files", "--stage", "-z", "--", "."], cwd=folder, env=env,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 check=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        raise mcp.McpError("Choose a Git checkout as the build context and check that Git is installed.") from None
    for entry in listing.stdout.split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        path = Path(os.fsdecode(name))
        if _private(path):
            continue
        if (path.is_absolute() or ".." in path.parts or meta.split()[0] not in {b"100644", b"100755"}
                or not meta.endswith(b" 0")):
            raise mcp.McpError("Remove symbolic links, submodules and merge conflicts from the build context.")
        _copy(root, context / path, stage / path)


def _build(args: dict) -> str:
    if not isinstance(args, dict) or set(args) - {"tag", "context", "dockerfile"}:
        raise mcp.McpError("Use only tag, context and dockerfile.")
    tag = args.get("tag")
    if not isinstance(tag, str) or len(tag) > 255 or not re.fullmatch(TAG, tag):
        raise mcp.McpError("Supply a local image tag such as tracker:dev without a registry or path.")
    context = _relative(args.get("context", "."))
    dockerfile = _relative(args.get("dockerfile", "Dockerfile"))
    root = _workspace()
    path = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    docker = shutil.which("docker", path=path)
    if not docker:
        raise mcp.McpError("Install Docker and start its local engine on the Freehand host before building.")
    with tempfile.TemporaryDirectory(prefix="freehand-docker-") as tmp:
        stage = Path(tmp) / "context"
        stage.mkdir()
        iid = Path(tmp) / "image-id"
        # Keep personal Docker settings, proxy credentials and remote engine selection out of the build.
        env = {"PATH": path, "HOME": tmp, "DOCKER_CONFIG": str(Path(tmp) / ".docker")}
        _stage(root, context, stage, env)
        if not (stage / dockerfile).is_file():
            raise mcp.McpError("Choose a tracked Dockerfile inside the build context.")
        try:
            subprocess.run([docker, "build", "--file", str(dockerfile), "--tag", tag, "--iidfile", str(iid), "."],
                           cwd=stage, env=env, timeout=BUILD_TIMEOUT, check=True, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise mcp.McpError("Docker build timed out. Check the local engine before retrying.") from None
        except (OSError, subprocess.CalledProcessError):
            raise mcp.McpError("Docker build failed. Check the local engine, Dockerfile and tracked inputs.") from None
        image = iid.read_text().strip() if iid.is_file() else ""
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise mcp.McpError("Docker did not report a valid image ID. Verify the local image before retrying.")
        return f"Built local image {tag} ({image})."


def _reply(request: dict) -> dict:
    method = request.get("method")
    if method == "initialize":
        return {"result": {"protocolVersion": mcp.PROTOCOL, "capabilities": {"tools": {}},
                           "serverInfo": {"name": NAME, "version": __version__}}}
    if method == "tools/list":
        return {"result": {"tools": [TOOL]}}
    if method != "tools/call":
        return {"error": {"code": -32601, "message": "Unknown method."}}
    params = request.get("params")
    if not isinstance(params, dict) or params.get("name") != TOOL["name"]:
        return {"error": {"code": -32602, "message": "Use build_image."}}
    try:
        text, failed = _build(params.get("arguments", {})), False
    except mcp.McpError as exc:
        text, failed = str(exc), True
    except (OSError, ValueError, RuntimeError):
        text, failed = "Cannot prepare the build. Check project access and remove symbolic links.", True
    return {"result": {"isError": failed, "content": [{"type": "text", "text": text}]}}


def main() -> int:
    """Handle newline-delimited MCP requests. Notifications have no response."""
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            request = None
        if not isinstance(request, dict):
            reply = {"id": None, "error": {"code": -32600, "message": "Invalid request."}}
        elif "id" not in request:
            continue
        else:
            reply = {"id": request["id"], **_reply(request)}
        print(json.dumps({"jsonrpc": "2.0", **reply}), flush=True)
    return 0
