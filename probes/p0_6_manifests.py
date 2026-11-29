#!/usr/bin/env python3
"""Phase 0 Probe P0.6: Dual-layout manifest validation (agy --json + claude --strict)."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="hc-p06-") as tmp:
        root = Path(tmp)
        (root / "scripts").mkdir()
        launcher = root / "scripts" / "high-council-mcp"
        launcher.write_text("#!/bin/sh\necho ok\n")
        os.chmod(launcher, 0o755)

        (root / "src" / "high_council").mkdir(parents=True)
        hook_cli = root / "src" / "high_council" / "hook_cli.py"
        hook_cli.write_text("import sys; print('{}')\n")

        # Antigravity manifests
        (root / "plugin.json").write_text(json.dumps({
            "name": "high-council",
            "version": "0.1.0",
            "description": "Multi-model peer review plugin for specs, plans, and designs",
            "author": {"name": "High Council"},
        }, indent=2))

        eager_tools = {
            t: {"eager": True}
            for t in [
                "council_submit_review",
                "council_next_round",
                "council_record_user_decisions",
                "council_finalize",
                "council_cancel",
                "council_skip",
                "council_status",
                "council_roster",
            ]
        }
        (root / "mcp_config.json").write_text(json.dumps({
            "mcpServers": {
                "high-council": {
                    "command": "/bin/sh",
                    "args": ["${PLUGIN_ROOT}/scripts/high-council-mcp"],
                    "timeoutSeconds": 600,
                    "tools": eager_tools,
                }
            }
        }, indent=2))

        (root / "hooks.json").write_text(json.dumps({
            "high-council": {
                "PreToolUse": [
                    {
                        "matcher": ".*council_.*|call_mcp_tool",
                        "hooks": [
                            {
                                "command": "python3 -I ./src/high_council/hook_cli.py --harness agy --event PreToolUse",
                            }
                        ],
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "write_file|edit_file",
                        "hooks": [
                            {
                                "command": "python3 -I ./src/high_council/hook_cli.py --harness agy --event PostToolUse",
                            }
                        ],
                    }
                ],
                "PostInvocation": [
                    {
                        "command": "python3 -I ./src/high_council/hook_cli.py --harness agy --event PostInvocation",
                    }
                ],
                "Stop": [
                    {
                        "command": "python3 -I ./src/high_council/hook_cli.py --harness agy --event Stop",
                    }
                ],
            }
        }, indent=2))

        # Claude Code manifests
        (root / ".claude-plugin").mkdir()
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({
            "name": "high-council",
            "version": "0.1.0",
            "description": "Multi-model peer review plugin for specs, plans, and designs",
            "author": {"name": "High Council"},
            "license": "MIT",
        }, indent=2))

        (root / ".claude-plugin" / "marketplace.json").write_text(json.dumps({
            "name": "high-council-marketplace",
            "description": "Official marketplace for the High Council multi-model peer review plugin",
            "owner": {"name": "High Council"},
            "plugins": [
                {
                    "name": "high-council",
                    "source": "./",
                    "description": "Multi-model peer review plugin for specs, plans, and designs",
                    "version": "0.1.0",
                    "author": {"name": "High Council"},
                }
            ],
        }, indent=2))

        (root / ".mcp.json").write_text(json.dumps({
            "mcpServers": {
                "high-council": {
                    "command": "/bin/sh",
                    "args": ["${CLAUDE_PLUGIN_ROOT}/scripts/high-council-mcp"],
                }
            }
        }, indent=2))

        (root / "hooks").mkdir()
        (root / "hooks" / "hooks.json").write_text(json.dumps({
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "mcp__.*high-council.*__council_.*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "python3 -I \"${CLAUDE_PLUGIN_ROOT}/src/high_council/hook_cli.py\" --harness claude --event PreToolUse",
                            }
                        ],
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "Write|Edit|MultiEdit",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "python3 -I \"${CLAUDE_PLUGIN_ROOT}/src/high_council/hook_cli.py\" --harness claude --event PostToolUse",
                            }
                        ],
                    }
                ],
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": "python3 -I \"${CLAUDE_PLUGIN_ROOT}/src/high_council/hook_cli.py\" --harness claude --event Stop",
                            }
                        ],
                    }
                ],
            }
        }, indent=2))

        print("=== agy plugin validate --json ===")
        p1 = subprocess.run(["agy", "plugin", "validate", "--json", str(root)], text=True, capture_output=True)
        print(f"rc={p1.returncode}")
        print(p1.stdout)
        if p1.stderr:
            print("STDERR:", p1.stderr)

        print("=== claude plugin validate --strict ===")
        p2 = subprocess.run(["claude", "plugin", "validate", "--strict", str(root)], text=True, capture_output=True)
        print(f"rc={p2.returncode}")
        print(p2.stdout)
        if p2.stderr:
            print("STDERR:", p2.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
