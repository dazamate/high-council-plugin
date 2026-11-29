#!/usr/bin/env python3
"""Portable stdlib-only (>=3.9) venv sync helper for High Council POSIX launchers.

Computes a version-keyed stamp from pyproject.toml + uv.lock + PLUGIN_ROOT,
checks the fast path (stamp match + target binary + non-broken python symlink),
and otherwise acquires an exclusive fcntl.flock and runs `uv sync --frozen --no-dev`
with all uv stdout redirected to sys.stderr so MCP JSON-RPC stdout stays 100% clean.
"""
import fcntl
import hashlib
import os
import subprocess
import sys


def resolve_venv_base() -> str:
    claude_data = os.environ.get("CLAUDE_PLUGIN_DATA")
    if claude_data:
        return os.path.join(claude_data, "venvs")
    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data:
        return os.path.join(plugin_data, "venvs")
    xdg_cache = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(xdg_cache, "high-council", "venvs")


def compute_stamp(plugin_root: str) -> str:
    h = hashlib.sha256()
    for rel in ("pyproject.toml", "uv.lock"):
        p = os.path.join(plugin_root, rel)
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        if os.path.isfile(p):
            with open(p, "rb") as f:
                h.update(f.read())
        h.update(b"\x00")
    h.update(os.path.realpath(plugin_root).encode("utf-8"))
    return h.hexdigest()[:16]


def is_venv_ready(venv_dir: str, stamp: str, target_bin: str) -> bool:
    stamp_file = os.path.join(venv_dir, ".plugin-stamp")
    bin_path = os.path.join(venv_dir, "bin", target_bin)
    py_path = os.path.join(venv_dir, "bin", "python")
    try:
        with open(stamp_file, "r", encoding="utf-8") as f:
            if f.read().strip() != stamp:
                return False
    except OSError:
        return False
    # os.path.exists follows symlinks, catching broken Python symlinks after brew upgrade
    if not (os.path.exists(bin_path) and os.path.exists(py_path)):
        return False
    return True


def ensure_venv(plugin_root: str, target_bin: str) -> str:
    venv_base = resolve_venv_base()
    os.makedirs(venv_base, mode=0o700, exist_ok=True)
    stamp = compute_stamp(plugin_root)
    venv_dir = os.path.join(venv_base, "venv-" + stamp)

    if is_venv_ready(venv_dir, stamp, target_bin):
        return venv_dir

    lock_path = os.path.join(venv_base, "sync-" + stamp + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if is_venv_ready(venv_dir, stamp, target_bin):
            return venv_dir

        env = os.environ.copy()
        env["UV_PROJECT_ENVIRONMENT"] = venv_dir
        cmd = [
            "uv",
            "sync",
            "--frozen",
            "--no-dev",
            "--project",
            plugin_root,
        ]
        # CRITICAL: redirect uv stdout to sys.stderr so MCP stdout is never polluted
        proc = subprocess.run(
            cmd,
            env=env,
            stdout=sys.stderr,
            stderr=sys.stderr,
            check=False,
        )
        if proc.returncode != 0:
            sys.stderr.write(
                "high-council: uv sync failed with exit code %d\n" % proc.returncode
            )
            sys.exit(proc.returncode)

        if not (
            os.path.exists(os.path.join(venv_dir, "bin", target_bin))
            and os.path.exists(os.path.join(venv_dir, "bin", "python"))
        ):
            sys.stderr.write(
                "high-council: venv sync completed but %s or python missing in %s\n"
                % (target_bin, venv_dir)
            )
            sys.exit(1)

        stamp_tmp = os.path.join(venv_dir, ".plugin-stamp.tmp")
        stamp_file = os.path.join(venv_dir, ".plugin-stamp")
        with open(stamp_tmp, "w", encoding="utf-8") as f:
            f.write(stamp + "\n")
        os.replace(stamp_tmp, stamp_file)
        return venv_dir
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def main() -> int:
    if len(sys.argv) < 3:
        sys.stderr.write("usage: _ensure_venv.py <plugin_root> <target_bin>\n")
        return 2
    plugin_root = sys.argv[1]
    target_bin = sys.argv[2]
    venv_dir = ensure_venv(plugin_root, target_bin)
    sys.stdout.write(venv_dir + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
