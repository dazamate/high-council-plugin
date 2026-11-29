#!/usr/bin/env python3
"""Phase 0 Probes P0.4 & P0.5: Parallel agy runs + Error envelopes."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ALLOW_VARS = [
    "PATH", "HOME", "USER", "LOGNAME", "SHELL",
    "LANG", "LC_ALL", "LC_CTYPE", "TERM",
    "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS", "CLAUDE_CONFIG_DIR",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
]


def clean_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in ALLOW_VARS if k in os.environ}
    env["HIGH_COUNCIL_REVIEWER"] = "1"
    return env


def probe_claude_errors(ws: str) -> dict:
    results = {}
    # Bad model -> CONFIG_ERROR
    p1 = subprocess.run(
        [
            "claude", "-p", "--safe-mode", "--restricted", "--strict-mcp-config",
            "--no-session-persistence", "--model", "nonexistent-model-xyz-999",
            "--effort", "low", "--tools", "Read,Glob", "--permission-prompts", "none",
            "--output-format", "stream-json", "--verbose", "--disable-slash-commands",
        ],
        input="Hi", text=True, capture_output=True, cwd=ws, env=clean_env(), timeout=45,
    )
    results["bad_model"] = {"rc": p1.returncode, "stdout": p1.stdout[:500], "stderr": p1.stderr[:500]}

    # Tiny budget -> BUDGET_EXCEEDED
    p2 = subprocess.run(
        [
            "claude", "-p", "--safe-mode", "--restricted", "--strict-mcp-config",
            "--no-session-persistence", "--model", "fable",
            "--effort", "low", "--tools", "Read,Glob", "--permission-prompts", "none",
            "--max-budget-usd", "0.0001",
            "--output-format", "stream-json", "--verbose", "--disable-slash-commands",
        ],
        input="Write a 500 word essay about testing.", text=True, capture_output=True, cwd=ws, env=clean_env(), timeout=45,
    )
    results["budget_exceeded"] = {"rc": p2.returncode, "stdout": p2.stdout[-600:], "stderr": p2.stderr[:500]}
    return results


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="hc-p05-") as tmp:
        os.chmod(tmp, 0o700)
        print("=== P0.5: Claude Error Envelopes ===")
        print(json.dumps(probe_claude_errors(tmp), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
