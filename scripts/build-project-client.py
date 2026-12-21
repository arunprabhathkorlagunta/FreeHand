#!/usr/bin/env python3
"""Build a standalone Freehand client with a public project catalog URL and allowed development origins."""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DATA = ("prompt.md", "project_schema.sql", "model-icons.json", "model-icons.LICENSE", "model-metadata.json",
        "runtime/run.sh", "browser_mcp/package.json", "browser_mcp/package-lock.json", "browser_mcp/show-actions.cjs")


def endpoint(value: str, *, origin: bool = False) -> str:
    """Only the catalog may have a path. Never include a rejected URL in a diagnostic."""
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        local = host in {"localhost", "127.0.0.1", "::1"}
        if (not host or parsed.username is not None or parsed.port == 0 or parsed.netloc.endswith(":")
                or re.search(r"[\s\\?#\x00-\x1f\x7f]", value) or "%" in parsed.netloc
                or not (parsed.scheme == "https" or local and parsed.scheme == "http")
                or origin and parsed.path not in ("", "/")):
            raise ValueError
        authority = f"[{host}]" if ":" in host else host
        if parsed.netloc.lower() != authority + (f":{parsed.port}" if parsed.port is not None else ""):
            raise ValueError
        if ":" not in host and not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                                      for part in host.split(".")):
            raise ValueError
    except ValueError:
        kind = "bare development origin" if origin else "catalog URL"
        raise argparse.ArgumentTypeError(f"Use a valid HTTPS {kind} without credentials, query or fragment. "
                                         "HTTP is allowed only on loopback.") from None
    return f"{parsed.scheme}://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"


def stage(directory: Path, url: str, origins: list[str]) -> None:
    """Copy only shipped code and assets, leaving the checkout and local settings untouched."""
    source = ROOT / "src/freehand"
    package = directory / "freehand"
    paths = [source / name for name in DATA]
    for folder in ("", "runtime", "integrations", "browser_mcp"):
        paths.extend((source / folder).glob("*.py"))
    assets = {".js", ".css", ".svg", ".html", ".LICENSE"}
    paths.extend(path for path in (source / "web").iterdir() if path.suffix in assets)
    for path in paths:
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"Expected a regular package file at {path}")
        target = package / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(path, target)
    (package / "project_endpoint.py").write_text(f"URL = {url!r}\nDEV_ORIGINS = {tuple(origins)!r}\n", encoding="utf-8")
    shutil.copyfile(ROOT / "desktop/bundle_entry.py", directory / "bundle_entry.py")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, type=endpoint, help="Public catalog base URL")
    parser.add_argument("--dev-origin", action="append", type=lambda value: endpoint(value, origin=True),
                        default=[], help="Allowed development origin without a path (repeat as needed)")
    parser.add_argument("--out", type=Path, required=True, help="Absolute output directory")
    args = parser.parse_args(argv)
    if not args.out.is_absolute():
        parser.error("--out must be an absolute directory")
    if (args.out / "freehand").exists():
        parser.error("The output already contains freehand. Choose a fresh --out directory.")
    with tempfile.TemporaryDirectory(prefix="freehand-build-") as tmp:
        directory = Path(tmp)
        stage(directory, args.url, args.dev_origin)
        # Prefer the staged package even when the checkout is installed in editable mode.
        command = [
            sys.executable, "-m", "PyInstaller", "--clean", "--onedir", "--name", "freehand",
            "--distpath", str(args.out), "--paths", tmp, "--collect-submodules", "freehand",
            "--add-data", f"freehand{os.pathsep}freehand", "--collect-all", "anthropic",
            "--collect-all", "prompt_toolkit", "--collect-all", "rich",
            "--hidden-import", "freehand.terminal_child", "--hidden-import", "freehand.__main__", "bundle_entry.py",
        ]
        env = {**os.environ, "PYTHONPATH": tmp, "PYTHONDONTWRITEBYTECODE": "1"}
        subprocess.run(command, cwd=directory, env=env, check=True)


if __name__ == "__main__":
    main()
