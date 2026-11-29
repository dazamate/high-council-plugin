"""Tests for high_council.core.identity (slugify, auto unresolved, exact aliases, Fable slug)."""
from __future__ import annotations

import json
from pathlib import Path

from high_council.core.config import load_config
from high_council.core.identity import (
    extract_model_from_agy_transcript,
    extract_model_from_claude_transcript,
    select_participants,
    slugify_model,
)


def test_slugify_and_synthetic_placeholders() -> None:
    assert slugify_model("Gemini 4 Carbon (High)") == "gemini-4-carbon-high"
    assert slugify_model("claude-fable-5-2") == "claude-fable-5-2"
    assert slugify_model("<synthetic>") == ""
    assert slugify_model("  AUTO ") == "auto"


def test_exact_alias_does_not_prefix_match_neon(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    res = select_participants(
        cfg["members"],
        "gemini-pro-orchestrator-neon",
        cfg["self_exclusion"],
    )
    # Neon is a resolved non-member under scope="model": runs BOTH Carbon and Fable with NO warning
    assert res.requester_unresolved is False
    assert res.warnings == []
    assert res.excluded_member_ids == []
    assert [m["id"] for m in res.participants] == ["gemini-carbon", "claude-fable"]


def test_auto_is_unresolved_not_resolved_non_member(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    res = select_participants(cfg["members"], "auto", cfg["self_exclusion"])
    assert res.requester_unresolved is True
    assert len(res.warnings) == 1
    assert [m["id"] for m in res.participants] == ["gemini-carbon", "claude-fable"]


def test_fable_real_transcript_slug_self_excludes(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    res = select_participants(cfg["members"], "claude-fable-5-2", cfg["self_exclusion"])
    assert res.requester_unresolved is False
    assert res.excluded_member_ids == ["claude-fable"]
    assert [m["id"] for m in res.participants] == ["gemini-carbon"]


def test_vendor_scope_self_exclusion(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    se = dict(cfg["self_exclusion"], scope="vendor")
    res = select_participants(cfg["members"], "gemini-4-neon-high", se)
    assert res.requester_unresolved is False
    assert res.excluded_member_ids == ["gemini-carbon"]
    assert [m["id"] for m in res.participants] == ["claude-fable"]


def test_repo_disabled_members_ignored_if_post_exclusion_becomes_zero(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    # Fable is owner -> only Carbon remains; repo overlay disabled Carbon -> ignore repo disabled_members
    res = select_participants(
        cfg["members"],
        "claude-fable-5-2",
        cfg["self_exclusion"],
        repo_disabled_members=["gemini-carbon"],
    )
    assert [m["id"] for m in res.participants] == ["gemini-carbon"]
    assert any("ignoring repo disabled_members" in w for w in res.warnings)


def test_transcript_model_extraction_skips_synthetic_and_auto(tmp_path: Path) -> None:
    claude_t = tmp_path / "claude.jsonl"
    claude_t.write_text(
        "\n".join(
            [
                json.dumps({"type": "assistant", "message": {"model": "claude-fable-5-2"}}),
                json.dumps({"type": "assistant", "message": {"model": "<synthetic>"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert extract_model_from_claude_transcript(str(claude_t)) == "claude-fable-5-2"

    agy_t = tmp_path / "agy.jsonl"
    agy_t.write_text(
        "\n".join(
            [
                json.dumps({"init": {"model": "gemini-4-carbon-high"}}),
                json.dumps({"modelName": "auto"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert extract_model_from_agy_transcript(str(agy_t)) == "gemini-4-carbon-high"
