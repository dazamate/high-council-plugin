"""Tests for scripts/high-council doctor & trust CLI."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from high_council.core.config import check_repo_overlay_trust
from high_council.server.doctor import main as doctor_main, run_doctor
from high_council.server.orchestrator import HighCouncilOrchestrator
from high_council.server.providers.base import CanaryOutcome
from high_council.server.providers.fake import FakeProvider


async def test_doctor_warns_on_stripped_auth_env_and_respects_canary(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "council.json"
    cfg_file.write_text(
        json.dumps(
            {
                "members": [{"id": "gemini-carbon", "backend": "fake"}, {"id": "claude-fable", "enabled": False}, {"id": "claude-opus", "enabled": False}],
                "storage": {"db_path": str(tmp_path / "l.db"), "transcript_dir": str(tmp_path / "t")},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(cfg_file))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-stripped-test")

    orch_pass = HighCouncilOrchestrator(
        providers={"fake": FakeProvider(canary_outcome=CanaryOutcome(outcome="PASSED", details="ok"))},
        db_path_override=str(tmp_path / "l.db"),
    )
    rep = await run_doctor(workspace_root=str(isolated_env), orchestrator=orch_pass)
    assert rep["ok"] is True
    assert any("ANTHROPIC_API_KEY" in w for w in rep["warnings"])

    # Failing canary fails doctor
    orch_fail = HighCouncilOrchestrator(
        providers={"fake": FakeProvider(canary_outcome=CanaryOutcome(outcome="CANARY_FAILED", details="leak"))},
        db_path_override=str(tmp_path / "l2.db"),
    )
    rep_fail = await run_doctor(workspace_root=str(isolated_env), orchestrator=orch_fail)
    assert rep_fail["ok"] is False
    assert any("Canary FAILED" in e for e in rep_fail["errors"])


def test_cli_trust_and_revoke(isolated_env: Path) -> None:
    overlay = isolated_env / ".high-council.json"
    overlay.write_text('{"max_rounds": 2}\n', encoding="utf-8")
    assert check_repo_overlay_trust(str(isolated_env))["trusted"] is False
    assert doctor_main(["trust", str(isolated_env)]) == 0
    assert check_repo_overlay_trust(str(isolated_env))["trusted"] is True
    assert doctor_main(["trust", str(isolated_env), "--revoke"]) == 0
    assert check_repo_overlay_trust(str(isolated_env))["trusted"] is False
