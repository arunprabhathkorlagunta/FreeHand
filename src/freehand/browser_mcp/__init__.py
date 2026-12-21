"""Explicit, per-user setup for Microsoft's browser MCP. No project checkout is required after setup."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from freehand import mcp, session
from freehand.runtime import auth

FILES = ("package.json", "package-lock.json", "show-actions.cjs")
ENTRY = Path("node_modules/@playwright/mcp/cli.js")


def _install() -> dict[str, Any]:
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not npm:
        raise mcp.McpError("Install Node.js 20 or newer and npm on the Freehand host, then enable Browser again.")
    node = str(Path(node).absolute())
    npm = str(Path(npm).absolute())
    root = auth.home().resolve() / "browser-mcp"
    root.mkdir(mode=0o700, exist_ok=True)
    try:
        version = subprocess.run([node, "--version"], cwd=root, check=True, capture_output=True, timeout=10)
        major = version.stdout.lstrip(b"v").split(b".", 1)[0]
        if not major.isdigit() or int(major) < 20:
            raise mcp.McpError("Browser needs Node.js 20 or newer.")
    except subprocess.SubprocessError:
        raise mcp.McpError("Could not check the Node.js version. Check that node runs on this host.") from None

    files = {name: Path(__file__).with_name(name).read_bytes() for name in FILES}
    revision = hashlib.sha256(b"\0".join(files.values())).hexdigest()[:20]
    target = root / revision
    if not target.is_dir():
        # Keep npm outside the project and publish only a complete install, including on concurrent enables.
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp)
            for name, data in files.items():
                (stage / name).write_bytes(data)
            try:
                subprocess.run([npm, "ci", "--ignore-scripts", "--omit=dev", "--no-audit", "--no-fund"],
                               cwd=stage, check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=180)
                subprocess.run([node, str(ENTRY), "--version"], cwd=stage, check=True, capture_output=True, timeout=20)
            except subprocess.SubprocessError:
                raise mcp.McpError("Could not install Playwright MCP. Check npm registry access and retry.") from None
            try:
                stage.rename(target)
            except OSError:
                if not target.is_dir():
                    raise
    if not (target / ENTRY).is_file() or not (target / "show-actions.cjs").is_file():
        raise mcp.McpError(f"Incomplete browser installation. Move {target} aside and enable Browser again.")
    return {"builtin": "browser", "command": node, "persistent": True,
            "args": [str(target / ENTRY), "--browser", "chrome", "--isolated", "--sandbox", "--no-webmcp",
                     "--codegen", "none", "--snapshot-mode", "none", "--init-page", str(target / "show-actions.cjs")]}


def _servers(settings: dict[str, Any]) -> dict[str, Any]:
    servers = settings.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise mcp.McpError("Fix mcp_servers in config.json before enabling Browser.")
    if "browser" in servers:
        spec = servers["browser"]
        if not isinstance(spec, dict) or spec.get("builtin") != "browser":
            raise mcp.McpError("A custom MCP server named browser already exists. Rename it before enabling Browser.")
    return servers


def enable() -> None:
    """Install once and register for new sessions. Leave existing settings intact on failure."""
    previous = _servers(session.read_settings()).get("browser")
    try:
        spec = _install()
        with session._settings_lock():
            data = session.read_settings()
            servers = _servers(data)
            if servers.get("browser") == spec:
                return
            if servers.get("browser") != previous:
                raise mcp.McpError("Browser settings changed during setup. Review the current settings and retry.")
            data["mcp_servers"] = {**servers, "browser": spec}
            session.write_settings(data)
    except OSError as exc:
        raise mcp.McpError(f"Cannot set up Browser. Check npm and the Freehand home directory ({exc}).") from None
