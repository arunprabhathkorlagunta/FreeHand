"""Repository MCP declarations, enabled only for the bytes approved for this trusted project."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from freehand import mcp, session

MAX_BYTES = 1024 * 1024


@dataclass(frozen=True)
class Manifest:
    digest: str
    servers: dict[str, dict[str, Any]]


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise mcp.McpError("Duplicate key in .freehand/mcp.json.")
    return obj


def _string(value: Any) -> bool:
    return isinstance(value, str) and not re.search(r"[\x00\ud800-\udfff]", value)


def _server(item: Any, root: Path) -> dict[str, Any]:
    if not isinstance(item, dict) or not isinstance(item.get("disabled", False), bool):
        raise mcp.McpError("Each project MCP server must be an object with an optional boolean disabled flag.")
    fields = item.keys() - {"type", "disabled"}
    kind = item.get("type", "http" if "url" in item else "stdio")
    if kind == "stdio" and fields <= {"command", "args", "env"}:
        command, args, env = item.get("command"), item.get("args", []), item.get("env", {})
        if (not _string(command) or not command.strip() or re.search(r"[\r\n]", command)
                or ("/" not in command and re.search(r"\s", command))):
            raise mcp.McpError("Give a project MCP executable in command and pass its arguments in args.")
        if not isinstance(args, list) or not all(_string(arg) for arg in args):
            raise mcp.McpError("Project MCP args must be a list of strings.")
        if not isinstance(env, dict) or any(not k or "=" in k or not _string(k) or not _string(v)
                                            for k, v in env.items()):
            raise mcp.McpError("Project MCP env must map valid variable names to strings.")
        return {"command": command, "args": args, "env": env, "cwd": str(root), "persistent": True}
    if kind == "http" and fields <= {"url", "headers"}:
        url, headers = item.get("url"), item.get("headers", {})
        try:
            parsed = urlsplit(url) if _string(url) and not re.search(r"[\s\\#]", url) else None
            valid = (parsed and parsed.scheme in ("http", "https") and parsed.hostname
                     and parsed.username is None and parsed.port != 0)
        except ValueError:
            valid = False
        if not valid:
            raise mcp.McpError("Project MCP servers require an HTTP(S) URL without userinfo or a fragment.")
        if (not isinstance(headers, dict) or len(set(map(str.lower, headers))) != len(headers)
                or any(not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", k) or not _string(v) or re.search(r"[\r\n]", v)
                       for k, v in headers.items())):
            raise mcp.McpError("Project MCP headers must map unique HTTP header names to single-line strings.")
        return {"url": url, "headers": headers}
    raise mcp.McpError("Use only stdio (command, args, env) or http (url, headers) fields in .freehand/mcp.json.")


def read(root: Path) -> Manifest | None:
    """Read only this root's manifest. Never follow a link below the project root."""
    try:
        root = root.resolve()
        # Pin the directory while opening the file, so a concurrent link replacement cannot redirect the read.
        folder = os.open(root / ".freehand", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open("mcp.json", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder)
            with os.fdopen(fd, "rb") as f:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise mcp.McpError(".freehand/mcp.json must be a regular file.")
                raw = f.read(MAX_BYTES + 1)
        finally:
            os.close(folder)
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError):
        raise mcp.McpError("Cannot read .freehand/mcp.json. Check permissions and remove symbolic links.") from None
    return parse(raw, root)


def parse(raw: bytes, root: Path) -> Manifest:
    """Validate both local manifests and the MCP portion of a downloaded configuration before installing it."""
    if len(raw) > MAX_BYTES:
        raise mcp.McpError(".freehand/mcp.json exceeds 1 MiB.")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise mcp.McpError(".freehand/mcp.json must contain valid UTF-8 JSON.") from None
    if not isinstance(data, dict) or set(data) not in ({"mcpServers"}, {"mcp_servers"}):
        raise mcp.McpError("Use one mcpServers or mcp_servers object in .freehand/mcp.json.")
    entries = next(iter(data.values()))
    if not isinstance(entries, dict) or len(entries) > 32:
        raise mcp.McpError("Project MCP servers must be a mapping of at most 32 names to servers.")
    servers = {}
    for name, item in entries.items():
        if name in ("browser", "docker-builder") or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name):
            raise mcp.McpError("Invalid project MCP server name. The names browser and docker-builder are reserved.")
        spec = _server(item, root)
        if not item.get("disabled"):
            servers[name] = spec
    return Manifest(hashlib.sha256(raw).hexdigest(), servers)


def approved(cwd: Path, settings: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Only the approved revision can supply servers. Existing user registrations always win."""
    projects, approvals = settings.get("projects"), settings.get("project_mcp_approvals")
    if not isinstance(projects, dict) or not isinstance(approvals, dict):
        return {}
    root = session.project_key(cwd)
    if projects.get(root) != "trusted" or not isinstance(approvals.get(root), str):
        return {}
    try:
        manifest = read(Path(root))
    except mcp.McpError:
        return {}
    from freehand import catalog
    if (manifest is None or manifest.digest != approvals[root]
            or not catalog.permits_servers(root, manifest.digest, settings)):
        return {}
    existing = mcp.servers(settings)
    return {name: {**spec, "_project_root": root, "_project_digest": manifest.digest}
            for name, spec in manifest.servers.items() if name not in existing}


def current(name: str, spec: dict[str, Any], *, local_only: bool = False) -> bool:
    """Let an idle server stop on revocation or file replacement, without running git on every poll."""
    root, digest = spec["_project_root"], spec["_project_digest"]
    settings = session.load_settings()
    projects, approvals = settings.get("projects"), settings.get("project_mcp_approvals")
    if not (isinstance(projects, dict) and projects.get(root) == "trusted" and
            isinstance(approvals, dict) and approvals.get(root) == digest and name not in mcp.servers(settings)):
        return False
    try:
        manifest = read(Path(root))
    except mcp.McpError:
        return False
    from freehand import catalog
    return (manifest is not None and manifest.digest == digest
            and (local_only or catalog.permits_servers(root, digest, settings)))


def status(cwd: Path | None, settings: dict[str, Any]) -> dict[str, Any] | None:
    """Show which file the person can approve without exposing commands, headers or environment values."""
    if cwd is None:
        return None
    root = session.project_key(cwd)
    projects, approvals = settings.get("projects"), settings.get("project_mcp_approvals")
    trusted = isinstance(projects, dict) and projects.get(root) == "trusted"
    view = {"path": str(Path(root) / ".freehand/mcp.json"), "names": [], "digest": None,
            "trusted": trusted, "approved": False}
    try:
        manifest = read(Path(root))
    except mcp.McpError as exc:
        return {**view, "error": str(exc)}
    if manifest is None:
        return None
    from freehand import catalog
    if not catalog.permits_servers(root, manifest.digest, settings):
        return {**view, "error": "Check your project access and refresh the configuration from the catalog."}
    return {**view, "names": sorted(manifest.servers), "digest": manifest.digest,
            "approved": trusted and isinstance(approvals, dict) and approvals.get(root) == manifest.digest}


def set_approval(cwd: Path, digest: str | None) -> None:
    """Record only a reviewed file's digest, or revoke even if the file is now missing or invalid."""
    with session._settings_lock():
        data = session.read_settings()
        root = session.project_key(cwd)
        saved = data.get("project_mcp_approvals", {})
        if not isinstance(saved, dict):
            raise session.SettingsError("Fix project_mcp_approvals in config.json. It must be an object.")
        if digest is None:
            saved.pop(root, None)
        else:
            view = status(Path(root), data)
            if not view or not view["names"] or digest != view["digest"]:
                raise session.SettingsError("Review the current .freehand/mcp.json before approving it.")
            if not view["trusted"]:
                raise session.SettingsError("Trust this folder in Freehand before approving project servers.")
            saved[root] = digest
        data["project_mcp_approvals"] = saved
        session.write_settings(data)


def for_session(directory: Path, settings: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Bash can change folders. Keep MCP selection bound to the project the session actually opened."""
    if not settings.get("project_mcp_approvals"):
        return {}
    try:
        info = json.loads((directory / "session.json").read_text(encoding="utf-8"))
        if not isinstance(info, dict):
            return {}
        if not session.project_path(info) or not isinstance(info.get("cwd"), str):
            return {}
        config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
        if not isinstance(config, dict) or config.get("project_instructions") is not True:
            return {}
        return approved(Path(info["cwd"]), settings)
    except (OSError, ValueError, RuntimeError):
        return {}


def start(servers: dict[str, dict[str, Any]]) -> None:
    """Initialize only the selected project servers. A failed connection can be retried by tools or call."""
    pending = [(name, spec) for name, spec in servers.items() if "_project_root" in spec]
    if not pending:
        return

    def connect(entry: tuple[str, dict[str, Any]]) -> None:
        name, spec = entry
        try:
            with mcp.open_client(name, spec, timeout=5):
                pass
        except Exception:
            # The server's error can include credentials. Only show the server name and the retry command.
            print(f"Could not connect to project MCP server {name}. Retry with `freehand mcp tools {name}`.",
                  file=sys.stderr)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(connect, pending))
