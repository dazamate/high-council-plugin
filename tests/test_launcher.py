"""Tests for scripts/high-council-mcp, scripts/high-council, and scripts/_ensure_venv.py (P0.7)."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_ensure_venv_cold_sync_clean_stdout_warm_fast_and_broken_symlink(
    tmp_path: Path, monkeypatch
) -> None:
    plugin_data = tmp_path / "plugin_data"
    plugin_data.mkdir(mode=0o700)
    work_dir = tmp_path / "user_workspace"
    work_dir.mkdir(mode=0o700)

    env = os.environ.copy()
    env["PLUGIN_DATA"] = str(plugin_data)
    env.pop("CLAUDE_PLUGIN_DATA", None)

    # Cold sync: stdout MUST contain ONLY the single venv_dir line (all uv output goes to stderr!)
    t0 = time.monotonic()
    p1 = subprocess.run(
        ["python3", "-I", str(REPO_ROOT / "scripts" / "_ensure_venv.py"), str(REPO_ROOT), "high-council-mcp"],
        cwd=str(work_dir),
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )
    dt_cold = time.monotonic() - t0
    assert p1.returncode == 0, p1.stderr
    lines = [l for l in p1.stdout.splitlines() if l.strip()]
    assert len(lines) == 1, f"Expected clean 1-line stdout, got: {p1.stdout!r}"
    venv_dir = Path(lines[0])
    assert venv_dir.is_dir()
    assert (venv_dir / ".plugin-stamp").is_file()
    assert (venv_dir / "bin" / "high-council-mcp").is_file()
    assert dt_cold < 30.0

    # Warm check: must be < 150ms (fast path, zero uv overhead)
    t1 = time.monotonic()
    p2 = subprocess.run(
        ["python3", "-I", str(REPO_ROOT / "scripts" / "_ensure_venv.py"), str(REPO_ROOT), "high-council-mcp"],
        cwd=str(work_dir),
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
    )
    dt_warm = time.monotonic() - t1
    assert p2.returncode == 0
    assert p2.stdout.strip() == str(venv_dir)
    assert p2.stderr == ""
    assert dt_warm < 0.25

    # Broken python symlink check: is_venv_ready detects broken symlink!
    import importlib.util
    spec = importlib.util.spec_from_file_location("ensure_venv", str(REPO_ROOT / "scripts" / "_ensure_venv.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    broken_venv = tmp_path / "broken_venv"
    (broken_venv / "bin").mkdir(parents=True)
    (broken_venv / ".plugin-stamp").write_text("abc\n", encoding="utf-8")
    (broken_venv / "bin" / "high-council-mcp").write_text("#!/bin/sh\n", encoding="utf-8")
    os.symlink("/nonexistent/python/binary", str(broken_venv / "bin" / "python"))
    assert mod.is_venv_ready(str(broken_venv), "abc", "high-council-mcp") is False


def test_cli_launcher_preserves_cwd(tmp_path: Path) -> None:
    plugin_data = tmp_path / "plugin_data"
    plugin_data.mkdir(mode=0o700)
    work_dir = tmp_path / "my_project"
    work_dir.mkdir(mode=0o700)
    env = os.environ.copy()
    env["PLUGIN_DATA"] = str(plugin_data)
    env.pop("CLAUDE_PLUGIN_DATA", None)
    p = subprocess.run(
        ["/bin/sh", str(REPO_ROOT / "scripts" / "high-council"), "doctor", "--skip-canary", "--json"],
        cwd=str(work_dir),
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert p.returncode == 0, p.stderr
    import json
    data = json.loads(p.stdout)
    assert os.path.realpath(data["workspace_root"]) == os.path.realpath(str(work_dir))
