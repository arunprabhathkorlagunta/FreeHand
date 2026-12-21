"""Fetch the current user's project list and prepare a reviewed multi-repository workspace."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from freehand import mcp, project_endpoint, project_mcp, session
from freehand.runtime import auth

Error = session.SettingsError
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def token_path() -> Path:
    """A binary built for another server must never send this server's credential to its endpoint."""
    key = hashlib.sha256(project_endpoint.URL.encode()).hexdigest()[:16]
    return auth.home() / f"project-token-{key}"


def enabled() -> bool:
    """An unenrolled client keeps the normal folder picker."""
    return token_path().is_file()


def _settings() -> tuple[str, Path, bool]:
    config = session.read_settings().get("project_catalog", {})
    if not isinstance(config, dict) or set(config) - {"root", "allow_local_repos"}:
        raise Error("Only root and allow_local_repos are configurable. The catalog URL is built into Freehand.")
    url = project_endpoint.URL.rstrip("/")
    try:
        parsed = urlsplit(url)
        local = parsed.hostname in _LOOPBACK
        if (not parsed.hostname or parsed.username is not None or parsed.port == 0 or parsed.query or parsed.fragment
                or re.search(r"[\s\\]", url) or not (parsed.scheme == "https" or local and parsed.scheme == "http")):
            raise ValueError
        root = Path(config.get("root", "~/FreehandProjects")).expanduser()
        if not root.is_absolute():
            raise ValueError
    except (ValueError, TypeError, RuntimeError):
        raise Error("Use an HTTPS catalog URL (HTTP on loopback only) and an absolute workspace root.") from None
    return url, root, local and config.get("allow_local_repos") is True


def _fetch(url: str) -> dict[str, Any]:
    try:
        path = token_path()
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError
        token = path.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise ValueError
    except (OSError, ValueError):
        raise Error("Provide a private catalog credential (mode 0600). See `freehand projects endpoint`.") from None
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    try:
        with urllib.request.build_opener(mcp._NoRedirect()).open(request, timeout=10) as response:
            raw = response.read(project_mcp.MAX_BYTES + 1)
        if len(raw) > project_mcp.MAX_BYTES:
            raise ValueError
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=project_mcp._unique)
        if not isinstance(data, dict) or not _valid_id(data.get("subject")):
            raise ValueError
        return data
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 404):
            raise Error("Check your project sign-in and membership. The catalog denied access.") from None
        raise Error(f"The project catalog returned HTTP {exc.code}.") from None
    except (OSError, ValueError, RecursionError, mcp.McpError, http.client.HTTPException):
        raise Error("Could not read a valid configuration from the project catalog.") from None


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def _label(entry: Any) -> dict[str, str]:
    if (not isinstance(entry, dict) or not _valid_id(entry.get("id")) or not isinstance(entry.get("name"), str)
            or not entry["name"].strip() or not entry["name"].isprintable() or len(entry["name"]) > 128):
        raise Error("Invalid project ID or name from the catalog.")
    return {"id": entry["id"], "name": entry["name"]}


def projects() -> dict[str, Any]:
    """The server derives membership from the token. The client never sends a username."""
    url, _, _ = _settings()
    data = _fetch(url + "/v1/projects")
    if not isinstance(data.get("projects"), list):
        raise Error("Missing project list from the catalog.")
    return {"subject": data["subject"], "projects": [_label(row) for row in data["projects"]]}


def _repo(repo: Any, local: bool) -> None:
    if (not isinstance(repo, dict) or set(repo) - {"name", "url", "branch"}
            or not _valid_id(repo.get("name")) or not isinstance(repo.get("url"), str)):
        raise Error("Each repository needs a folder name and Git URL.")
    url = repo["url"]
    # Restrict Git transports even when a catalog entry is malformed. Local paths are for an opt-in offline demo.
    remote = re.fullmatch(r"(?:https://|ssh://git@)[A-Za-z0-9.-]+(?::\d+)?/[\w./-]+", url)
    if not remote and not (local and url.startswith("file:///") and re.fullmatch(r"file:///[\w./%-]+", url)):
        raise Error("Use an HTTPS or ssh://git@host/path repository URL without embedded credentials.")
    if "branch" in repo and (not isinstance(repo["branch"], str)
                             or not re.fullmatch(r"[\w][\w./-]{0,200}", repo["branch"]) or ".." in repo["branch"]):
        raise Error("Invalid Git branch in the project configuration.")


def _dev_login(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"environment", "url", "username"}:
        raise Error("Use only environment, url and username for DEV sign-in.")
    url, user = value["url"], value["username"]
    if (value["environment"] != "dev" or not isinstance(user, str) or not user.strip() or len(user) > 128
            or not user.isprintable() or not isinstance(url, str) or re.search(r"[\s\\?#]", url)):
        raise Error("Invalid DEV sign-in details.")
    try:
        parsed = urlsplit(url)
        if (parsed.username is not None or not parsed.hostname or parsed.port == 0
                or not (parsed.scheme == "https" or parsed.scheme == "http" and parsed.hostname in _LOOPBACK)
                or f"{parsed.scheme}://{parsed.netloc}" not in project_endpoint.DEV_ORIGINS):
            raise ValueError
    except ValueError:
        raise Error("The sign-in site is outside this build's allowed DEV origins.") from None
    return value


def _config(project_id: str) -> tuple[dict[str, Any], Path, str, bytes, dict[str, str] | None]:
    if not _valid_id(project_id):
        raise Error("Choose a valid project ID.")
    url, base, local = _settings()
    data = _fetch(f"{url}/v1/projects/{project_id}/config")
    label = _label(data)
    repos, dev = data.get("repositories"), data.get("dev")
    if label["id"] != project_id or not isinstance(repos, list) or not 1 <= len(repos) <= 32:
        raise Error("The project configuration must match the selection and list 1 to 32 repositories.")
    for repo in repos:
        _repo(repo, local)
    if len({r["name"].casefold() for r in repos}) != len(repos):
        raise Error("Repository folder names must be unique.")
    env = dev.get("env") if isinstance(dev, dict) else None
    if not isinstance(dev, dict) or set(dev) - {"env", "login"}:
        raise Error("Use only env and an optional DEV login in development settings.")
    login = _dev_login(dev["login"]) if "login" in dev else None
    if not isinstance(env, dict) or any(not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key)
                                       or not isinstance(value, str) or not re.fullmatch(r"[\w.:/@%+,=-]*", value)
                                       for key, value in env.items()):
        raise Error("Use simple single-line development values in dev.env. Keep secrets outside this file.")
    namespace = hashlib.sha256(url.encode()).hexdigest()[:12]
    folder = base / namespace / data["subject"] / project_id
    raw = (json.dumps({"mcpServers": data.get("mcpServers")}, indent=2, sort_keys=True) + "\n").encode()
    try:
        manifest = project_mcp.parse(raw, folder)
    except mcp.McpError as exc:
        raise Error(str(exc)) from None
    digest = hashlib.sha256(json.dumps([str(folder), data], sort_keys=True).encode()).hexdigest()
    view = {**label, "repositories": repos, "environment": sorted(env), "servers": sorted(manifest.servers),
            "dev_login": login is not None, "digest": digest}
    return view, folder, "".join(f"{key}={value}\n" for key, value in sorted(env.items())), raw, login


def preview(project_id: str) -> dict[str, Any]:
    """Expose only review fields. Environment values and MCP arguments stay out of the UI."""
    return _config(project_id)[0]


def permits_servers(root: str, digest: str, settings: dict[str, Any]) -> bool:
    """A saved local approval cannot restore a revoked membership or superseded server list."""
    workspaces = settings.get("catalog_workspaces", {})
    if not isinstance(workspaces, dict):
        return False
    if root not in workspaces:
        return True
    try:
        _, expected, _, raw, _ = _config(workspaces[root])
        return expected.resolve() == Path(root) and hashlib.sha256(raw).hexdigest() == digest
    except (Error, OSError, RuntimeError):
        return False


def login() -> bool:
    """Prefill the DEV username in this workspace's visible browser. Sign-in stays with the person."""
    root = Path.cwd().resolve()
    active = os.environ.get("FREEHAND_SESSION")
    if active:
        info = session.info(Path(active))
        if not session.project_path(info) or info.get("cwd") != str(root):
            raise Error("Run DEV sign-in in the active project's workspace root.")
    if not (root / ".freehand/catalog.json").is_file() or session.trust(root) is not True:
        raise Error("Open and trust a prepared project before starting DEV sign-in.")
    _, expected, _, _, account = _config(root.name)
    if expected.resolve() != root or not account:
        raise Error("No DEV sign-in is assigned to this workspace.")
    browser = mcp.servers(session.read_settings()).get("browser", {})
    if browser.get("builtin") != "browser":
        raise Error("Enable the built-in Browser in Settings → MCP servers first.")
    # A redirect to an identity provider must never receive the project's DEV username.
    script = """() => {
        if (location.href !== new URL(%s).href) return false;
        const selector = 'input[autocomplete="username"],input[type="email"],input[name="username"]';
        const field = document.querySelector(selector);
        if (!field || !['text','email'].includes(field.type) || field.disabled || field.readOnly
            || field.value || !field.getClientRects().length) return false;
        field.value = %s;
        field.dispatchEvent(new Event('input', {bubbles: true}));
        return 'DEV_USERNAME_FILLED';
    }""" % (json.dumps(account["url"]), json.dumps(account["username"]))
    try:
        with mcp.open_client("browser", browser, timeout=30) as client:
            if client.call("browser_navigate", {"url": account["url"]}).get("isError"):
                raise mcp.McpError("Navigation failed.")
            reply = client.call("browser_evaluate", {"function": script})
            return not reply.get("isError") and "DEV_USERNAME_FILLED" in mcp.result_text(reply)
    except (mcp.McpError, OSError, ValueError):
        raise Error("Could not open the DEV sign-in form. Check Browser and the configured DEV site.") from None


def _clone(repo: dict[str, str], target: Path) -> None:
    protocol = urlsplit(repo["url"]).scheme
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never",
           "-c", f"protocol.{protocol}.allow=always", "-c", "http.followRedirects=false", "clone",
           "--no-recurse-submodules", *(["--branch", repo["branch"]] if "branch" in repo else []),
           "--", repo["url"], repo["name"]]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        subprocess.run(cmd, cwd=target, env={**env, "GIT_TERMINAL_PROMPT": "0"}, timeout=180, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise Error(f"Could not clone {repo['name']}. Check Git credentials, branch and network access.") from None


def _install(folder: Path, repos: list[dict[str, str]], env: str, raw: bytes) -> bool:
    # A previous checkout is user work. Never clean, pull, reset, or replace it on re-selection.
    private = folder / ".freehand"
    marker = private / "catalog.json"
    managed = private / "mcp.json"
    dotenv = folder / ".env"
    previous = {}
    if folder.exists():
        if any(p.is_symlink() for p in (private, marker, managed, dotenv)) or not marker.is_file():
            raise Error("Choose a new workspace root. This project path is already in use or has symbolic links.")
        saved = json.loads(marker.read_text(encoding="utf-8"))
        if (not isinstance(saved, dict) or saved.get("path") != str(folder) or not managed.is_file()
                or saved.get("mcp") != hashlib.sha256(managed.read_bytes()).hexdigest()):
            raise Error("The managed workspace configuration changed locally. Review it before refreshing.")
        previous = saved["repositories"]
    kept = dotenv.exists()
    if kept and not dotenv.is_file():
        raise Error("The project's .env path must be a regular file.")
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".setup-") as temp:
        stage = Path(temp)
        for repo in repos:
            target = folder / repo["name"]
            if target.is_symlink() or (target.exists() and (previous.get(repo["name"]) != repo
                                       or not (target / ".git").is_dir())):
                raise Error(f"Cannot replace {repo['name']}. Check the existing checkout and configured branch.")
            if not target.exists():
                _clone(repo, stage)
        work = folder if folder.exists() else stage
        if work == folder:
            for clone in stage.iterdir():
                clone.rename(folder / clone.name)
        else:
            (work / ".gitignore").write_text(".env\n", encoding="utf-8")
        if not kept:
            with open(work / ".env", "x", encoding="utf-8", opener=lambda p, f: os.open(p, f, 0o600)) as out:
                out.write(env)
        meta = work / ".freehand"
        meta.mkdir(exist_ok=True, mode=0o700)
        # Install via a new inode so a local hard link can never direct a write to another file.
        with tempfile.NamedTemporaryFile(dir=meta, delete=False) as out:
            out.write(raw)
        os.replace(out.name, meta / "mcp.json")
        session._atomic_write_json(meta / "catalog.json", {"path": str(folder), "mcp": hashlib.sha256(raw).hexdigest(),
                                   "repositories": {**previous, **{r["name"]: r for r in repos}}})
        if work == stage:
            stage.rename(folder)
    return kept


def prepare(project_id: str, digest: str) -> dict[str, Any]:
    """Recheck membership and exact reviewed configuration before touching the file system."""
    view, folder, env, raw, _ = _config(project_id)
    if digest != view["digest"]:
        raise Error("The project configuration changed. Review it again before setup.")
    try:
        for part in (folder.parent.parent, folder.parent, folder):
            if part.is_symlink():
                raise Error("The workspace must not be a symbolic link.")
        folder.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if session.git_root(folder.parent):
            raise Error("Choose a workspace root outside any Git repository.")
        kept = _install(folder, view["repositories"], env, raw)
    except Error:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise Error("Could not prepare the workspace. Check its path, permissions and managed files.") from None
    resolved = str(folder.resolve())
    with session._settings_lock():
        settings = session.read_settings()
        workspaces = settings.setdefault("catalog_workspaces", {})
        if not isinstance(workspaces, dict):
            raise Error("Fix catalog_workspaces in config.json. It must be an object.")
        workspaces[resolved] = project_id
        session.write_settings(settings)
    return {"path": resolved, "env_preserved": kept}
