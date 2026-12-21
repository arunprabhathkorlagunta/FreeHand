"""Validate project client build inputs and staging without installing or invoking PyInstaller."""
from __future__ import annotations

import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
build = runpy.run_path(str(ROOT / "scripts/build-project-client.py"))["main"]


@pytest.mark.parametrize(("flag", "value"), [
    ("--url", "http://catalog.example.org"),
    ("--url", "https://user@example.org"),
    ("--url", "https://example.org:65536"),
    ("--url", "https://example.org?private"),
    ("--url", "https://example.org#private"),
    ("--url", "http://[::1]elsewhere"),
    ("--dev-origin", "http://localhost.example.org"),
    ("--dev-origin", "https://dev.example.org/api"),
    ("--dev-origin", "file:///tmp"),
    ("--dev-origin", "https://example.org\\@localhost"),
    ("--out", "relative"),
])
def test_invalid_build_options_stop_before_packaging(flag, value, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: pytest.fail("Unexpected build"))
    args = ["--url", "https://catalog.example.org", "--out", str(tmp_path)]
    with pytest.raises(SystemExit) as stopped:
        build(args + [flag, value])
    assert stopped.value.code == 2
    assert value not in capsys.readouterr().err


def test_build_stages_the_selected_endpoint_and_required_data_only(tmp_path, monkeypatch):
    original = ROOT / "src/freehand/project_endpoint.py"
    before = original.read_bytes()
    staged = []

    def inspect(command, *, cwd, env, check):
        staged.append(cwd)
        assert check and "PyInstaller" in command and "--onedir" in command
        assert command[command.index("--distpath") + 1] == str(tmp_path)
        assert Path(env["PYTHONPATH"]) == cwd
        assert (cwd / "bundle_entry.py").is_file()
        package = cwd / "freehand"
        constants = runpy.run_path(str(package / "project_endpoint.py"))
        assert constants["URL"] == "https://catalog.example.org/service"
        assert constants["DEV_ORIGINS"] == ("https://dev.example.org", "http://[::1]:8766")
        for name in ("prompt.md", "web/index.html", "model-icons.json", "model-metadata.json", "project_schema.sql",
                     "browser_mcp/show-actions.cjs", "browser_mcp/package-lock.json", "runtime/run.sh", "cli.py"):
            assert (package / name).is_file()
        assert not any(package.rglob("__pycache__"))
        assert not any(package.rglob("auth.json"))

    monkeypatch.setattr("subprocess.run", inspect)
    build(["--url", "https://catalog.example.org/service/", "--out", str(tmp_path),
           "--dev-origin", "https://dev.example.org", "--dev-origin", "http://[::1]:8766"])
    assert len(staged) == 1 and not staged[0].exists()
    assert original.read_bytes() == before
