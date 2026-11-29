"""Manifest JSON validity, version synchronization & MCP config checks (Python >=3.9 safe)."""
from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _pyproject_version() -> str:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    assert m, "Could not find version in pyproject.toml"
    return m.group(1)


def test_versions_are_synchronized_across_all_manifests() -> None:
    expected = _pyproject_version()
    agy_manifest = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    claude_manifest = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    marketplace = json.loads((REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))

    assert agy_manifest["version"] == expected
    assert claude_manifest["version"] == expected
    assert marketplace["plugins"][0]["version"] == expected
    assert claude_manifest.get("author") and claude_manifest.get("description")
    assert marketplace.get("description") and marketplace.get("owner")


def test_mcp_configs_are_valid_and_eager_with_600s_timeout() -> None:
    agy_mcp = json.loads((REPO_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
    srv = agy_mcp["mcpServers"]["high-council"]
    assert srv["timeoutSeconds"] >= 600
    assert srv["command"] == "/bin/sh"
    assert "${PLUGIN_ROOT}/scripts/high-council-mcp" in srv["args"]
    expected_tools = {
        "council_submit_review",
        "council_next_round",
        "council_record_user_decisions",
        "council_finalize",
        "council_cancel",
        "council_skip",
        "council_status",
        "council_roster",
    }
    assert set(srv["tools"].keys()) == expected_tools
    assert all(v.get("eager") is True for v in srv["tools"].values())

    claude_mcp = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))
    csrv = claude_mcp["mcpServers"]["high-council"]
    assert csrv["command"] == "/bin/sh"
    assert "${CLAUDE_PLUGIN_ROOT}/scripts/high-council-mcp" in csrv["args"]
