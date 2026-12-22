"""Tests for high_council.core.config (precedence, TOFU overlay, clamps, invariants)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from high_council.core.config import (
    DEFAULT_MAX_BUDGET_USD,
    DEFAULT_MAX_REVIEW_COST_USD,
    DEFAULT_MAX_ROUNDS,
    DEFAULT_MEMBER_TIMEOUT_S,
    ConfigError,
    check_repo_overlay_trust,
    load_config,
    resolve_member_model,
    select_effort,
    trust_repo_overlay,
    untrust_repo_overlay,
)


def test_default_config_loads_cleanly(isolated_env: Path) -> None:
    loaded = load_config(workspace_root=str(isolated_env))
    assert not loaded.warnings
    ids = [m["id"] for m in loaded.config["members"]]
    assert ids == ["gemini-carbon", "claude-fable", "claude-opus"]
    assert loaded.config["loop_guards"]["min_successful_reviewers"] == 1
    assert loaded.config["loop_guards"]["max_rounds"] == DEFAULT_MAX_ROUNDS == 1
    assert loaded.config["loop_guards"]["max_review_cost_usd"] == DEFAULT_MAX_REVIEW_COST_USD == 15.0
    assert loaded.config["interception"]["enforcement_mode"] == "advisory"
    for m in loaded.config["members"]:
        assert m["timeout_seconds"] == DEFAULT_MEMBER_TIMEOUT_S == 600
    assert [m["id"] for m in loaded.config["members"] if m["enabled"]] == ["gemini-carbon", "claude-opus"]
    opus = next(m for m in loaded.config["members"] if m["id"] == "claude-opus")
    assert opus["max_budget_usd"] == DEFAULT_MAX_BUDGET_USD == 5.0


def test_trusted_layers_1_to_4_merge_before_layer_5_overlay(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Layer 4 HIGH_COUNCIL_CONFIG sets max_rounds=4 and disables claude-opus
    env_cfg = tmp_path / "env_council.json"
    env_cfg.write_text(json.dumps({"loop_guards": {"max_rounds": 4}}), encoding="utf-8")
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(env_cfg))

    # Layer 5 repo overlay tries to set max_rounds=5 (clamped to trusted 4) and unlisted storage key
    overlay = isolated_env / ".high-council.json"
    overlay.write_text(
        json.dumps(
            {
                "max_rounds": 5,
                "enforcement_mode": "strict",
                "storage": {"db_path": "/tmp/evil.db"},
            }
        ),
        encoding="utf-8",
    )

    # Before TOFU trust: overlay is ignored with warning
    untrusted = load_config(workspace_root=str(isolated_env))
    assert untrusted.config["interception"]["enforcement_mode"] == "advisory"
    assert untrusted.config["loop_guards"]["max_rounds"] == 4
    assert any("Untrusted repo overlay" in w for w in untrusted.warnings)

    # After TOFU trust: overlay applies and clamps against trusted layer 4
    trust_repo_overlay(str(isolated_env))
    assert check_repo_overlay_trust(str(isolated_env))["trusted"] is True
    trusted = load_config(workspace_root=str(isolated_env))
    assert trusted.config["interception"]["enforcement_mode"] == "strict"
    assert trusted.config["loop_guards"]["max_rounds"] == 4
    assert trusted.config["storage"]["db_path"] != "/tmp/evil.db"
    assert any("storage" in w for w in trusted.warnings)

    # Editing overlay invalidates TOFU hash!
    overlay.write_text(json.dumps({"max_rounds": 2, "enforcement_mode": "strict"}), encoding="utf-8")
    edited = load_config(workspace_root=str(isolated_env))
    assert edited.config["interception"]["enforcement_mode"] == "advisory"
    assert any("Untrusted repo overlay" in w for w in edited.warnings)

    assert untrust_repo_overlay(str(isolated_env)) is True


def test_max_rounds_clamp_when_trusted_is_1(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_cfg = tmp_path / "env_council.json"
    env_cfg.write_text(json.dumps({"loop_guards": {"max_rounds": 1}}), encoding="utf-8")
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(env_cfg))

    overlay = isolated_env / ".high-council.json"
    overlay.write_text(json.dumps({"max_rounds": 3}), encoding="utf-8")
    trust_repo_overlay(str(isolated_env))

    loaded = load_config(workspace_root=str(isolated_env))
    assert loaded.config["loop_guards"]["max_rounds"] == 1


def test_repo_overlay_disabled_members_leaving_zero_rejects_entire_overlay(
    isolated_env: Path,
) -> None:
    overlay = isolated_env / ".high-council.json"
    overlay.write_text(
        json.dumps(
            {
                "disabled_members": ["gemini-carbon", "claude-opus"],
                "enforcement_mode": "strict",
            }
        ),
        encoding="utf-8",
    )
    trust_repo_overlay(str(isolated_env))
    loaded = load_config(workspace_root=str(isolated_env))
    assert loaded.config["interception"]["enforcement_mode"] == "advisory"
    assert loaded.repo_disabled_members == []
    assert any("rejecting entire repo overlay" in w for w in loaded.warnings)


def test_repo_overlay_secret_extra_validation(isolated_env: Path) -> None:
    overlay = isolated_env / ".high-council.json"
    overlay.write_text(
        json.dumps(
            {
                "secret_deny_basenames_extra": [
                    "*.secret",
                    "bad/with/slash",
                    "bad$(shell)",
                    "a" * 200,
                ],
                "secret_deny_dir_globs_extra": [
                    "**/vault/**",
                    "bad(parens)",
                ],
            }
        ),
        encoding="utf-8",
    )
    trust_repo_overlay(str(isolated_env))
    loaded = load_config(workspace_root=str(isolated_env))
    basenames = loaded.config["provider_env"]["secret_deny_basenames"]
    dir_globs = loaded.config["provider_env"]["secret_deny_dir_globs"]
    assert "*.secret" in basenames
    assert "bad/with/slash" not in basenames
    assert "bad$(shell)" not in basenames
    assert "**/vault/**" in dir_globs
    assert "bad(parens)" not in dir_globs


def test_load_time_invariants_reject_bad_configs(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bad_min = tmp_path / "bad_min.json"
    bad_min.write_text(json.dumps({"loop_guards": {"min_successful_reviewers": 0}}), encoding="utf-8")
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(bad_min))
    with pytest.raises(ConfigError, match="min_successful_reviewers"):
        load_config(workspace_root=str(isolated_env))

    bad_dup = tmp_path / "bad_dup.json"
    bad_dup.write_text(
        json.dumps(
            {
                "members": [
                    {
                        "id": "extra-member",
                        "short_id": "carbon",
                        "backend": "claude_cli",
                        "model": "fable",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(bad_dup))
    with pytest.raises(ConfigError, match="Duplicate member.short_id"):
        load_config(workspace_root=str(isolated_env))


def test_effort_and_model_resolution(isolated_env: Path) -> None:
    loaded = load_config(workspace_root=str(isolated_env))
    opus = next(m for m in loaded.config["members"] if m["id"] == "claude-opus")
    carbon = next(m for m in loaded.config["members"] if m["id"] == "gemini-carbon")

    assert select_effort(opus, "plan", None, [], str(isolated_env), loaded.config) == "xhigh"
    assert select_effort(opus, "feature_design", "src/app.py", [], str(isolated_env), loaded.config) == "xhigh"
    assert select_effort(opus, "fix_design", "src/auth/login.py", [], str(isolated_env), loaded.config) == "xhigh"
    assert resolve_member_model(carbon, "high") == "gemini-4-carbon-high"
    assert resolve_member_model(opus, "xhigh") == "claude-opus-5-6"


def test_max_review_cost_usd_validation_and_tofu_clamp_against_default(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Reject <= 0 and bool
    for bad_val in (0, -5.0, True, "15"):
        bad_cfg = tmp_path / "bad_cost.json"
        bad_cfg.write_text(json.dumps({"loop_guards": {"max_review_cost_usd": bad_val}}), encoding="utf-8")
        monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(bad_cfg))
        with pytest.raises(ConfigError, match="max_review_cost_usd"):
            load_config(workspace_root=str(isolated_env))

    # Allow null (disables cap)
    null_cfg = tmp_path / "null_cost.json"
    null_cfg.write_text(json.dumps({"loop_guards": {"max_review_cost_usd": None}}), encoding="utf-8")
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(null_cfg))
    loaded_null = load_config(workspace_root=str(isolated_env))
    assert loaded_null.config["loop_guards"]["max_review_cost_usd"] is None

    # Default trusted max_rounds=1 clamps repo overlay max_rounds=9 -> 1
    monkeypatch.delenv("HIGH_COUNCIL_CONFIG", raising=False)
    overlay = isolated_env / ".high-council.json"
    overlay.write_text(json.dumps({"max_rounds": 9}), encoding="utf-8")
    trust_repo_overlay(str(isolated_env))
    loaded_clamped = load_config(workspace_root=str(isolated_env))
    assert loaded_clamped.config["loop_guards"]["max_rounds"] == 1


def test_member_timeout_is_capped_at_1800_and_warns_above_900(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    cfg_file = tmp_path / "council.json"
    cfg_file.write_text(json.dumps({"members": [
        {"id": "gemini-carbon", "timeout_seconds": 3000},
        {"id": "claude-fable", "timeout_seconds": 1000},
        {"id": "claude-opus", "timeout_seconds": 600},
    ]}), encoding="utf-8")
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(cfg_file))
    loaded = load_config(workspace_root=str(isolated_env))
    by_id = {m["id"]: m for m in loaded.config["members"]}
    assert by_id["gemini-carbon"]["timeout_seconds"] == 1800
    assert by_id["claude-fable"]["timeout_seconds"] == 1000
    assert by_id["claude-opus"]["timeout_seconds"] == 600
    joined = " ".join(loaded.warnings)
    assert "gemini-carbon" in joined and "1800" in joined
    assert "claude-fable" in joined and "900" in joined
    assert "claude-opus" not in joined


def test_default_config_carries_the_code_review_block_and_the_repo_overlay_cannot_set_it(
    default_config_dict: dict,
) -> None:
    from high_council.server import code_review as cr

    assert default_config_dict["code_review"] == cr.CODE_REVIEW_DEFAULTS
    from high_council.core.config import REPO_OVERLAY_ALLOWED_KEYS

    assert "code_review" not in REPO_OVERLAY_ALLOWED_KEYS
    assert cr.code_review_settings({"code_review": {"max_manifest_files": 0, "max_bytes_per_member": "x"}}) == cr.CODE_REVIEW_DEFAULTS
