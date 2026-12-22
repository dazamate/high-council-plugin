"""One review round by default; the agent requests more through max_rounds / extra_rounds."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from high_council.core.config import ConfigError, load_config, round_limit
from high_council.server.orchestrator import HighCouncilOrchestrator, OrchestratorError
from high_council.server.providers.base import ProviderResult
from high_council.server.providers.fake import FakeProvider

PLAN = "# Plan\nAlways divide by zero on empty input.\n"


def _always_blocked(member_id: str, prompt: str, call_idx: int) -> ProviderResult:
    first = call_idx == 1
    finding = {
        "severity": "high",
        "category": "correctness",
        "resolution_type": "objective_fix",
        "reraises_id": None,
        "location": "§1",
        "evidence": {
            "kind": "plan_quote",
            "quote": "Always divide by zero on empty input.",
            "path": None,
            "line": None,
        },
        "title": "Division by zero",
        "details": "Empty input crashes.",
        "suggestion": "Guard empty input.",
        "user_question": None,
    }
    return ProviderResult(
        status="OK",
        verdict="revise",
        summary="Still has blocker",
        duration_s=1.0,
        prior_finding_verdicts=(
            [] if first else [{"finding_id": "R1-carbon-01", "status": "still_open", "note": "still broken"}]
        ),
        findings=[finding] if first else [],
    )


def _orch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loop_guards: dict | None = None) -> HighCouncilOrchestrator:
    cfg = {
        "members": [
            {"id": "gemini-carbon", "backend": "fake"},
            {"id": "claude-opus", "enabled": False},
        ],
        "storage": {"db_path": str(tmp_path / "l.db"), "transcript_dir": str(tmp_path / "t")},
        "loop_guards": loop_guards or {},
    }
    cfg_file = tmp_path / "council.json"
    cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(cfg_file))
    return HighCouncilOrchestrator(
        providers={"fake": FakeProvider(handler=_always_blocked)}, db_path_override=str(tmp_path / "l.db")
    )


async def _submit(orch: HighCouncilOrchestrator, ws: Path, **kw) -> dict:
    return await orch.submit_review(
        conversation_id="c", workspace_root=str(ws), kind="plan", content=PLAN, requesting_model="gpt-5", **kw
    )


async def _next(orch: HighCouncilOrchestrator, ws: Path, rid: str, rnd: int, **kw) -> dict:
    return await orch.next_round(
        conversation_id="c",
        workspace_root=str(ws),
        review_id=rid,
        expected_round=rnd,
        content=PLAN + "Note.\n" * rnd,
        **kw,
    )


async def test_default_is_one_round_and_agent_can_request_more_up_to_the_limit(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _orch(tmp_path, monkeypatch, {"max_rounds_limit": 2})
    r1 = await _submit(orch, isolated_env)
    assert (r1["status"], r1["round"]) == ("MAX_ROUNDS_REACHED", 1)
    assert (r1["rounds_remaining"], r1["extra_rounds_available"]) == (0, 1)

    with pytest.raises(OrchestratorError, match="extra_rounds=1") as e:
        await _next(orch, isolated_env, r1["review_id"], 1)
    assert e.value.code == "MAX_ROUNDS_REACHED"

    # Asking for more than the limit allows grants only what is left.
    r2 = await _next(orch, isolated_env, r1["review_id"], 1, extra_rounds=9)
    assert (r2["status"], r2["round"]) == ("MAX_ROUNDS_REACHED", 2)
    assert r2["extra_rounds_available"] == 0
    assert r2["review_summary"]["stop_reason"] is None  # not misreported as "cost_cap"
    assert r2["review_summary"]["stats"]["max_rounds"] == 2

    with pytest.raises(OrchestratorError, match="max_rounds_limit"):
        await _next(orch, isolated_env, r1["review_id"], 2, extra_rounds=1)


async def test_submit_max_rounds_allows_several_rounds_and_is_clamped(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _orch(tmp_path, monkeypatch, {"max_rounds_limit": 3})
    r1 = await _submit(orch, isolated_env, max_rounds=10)
    assert (r1["status"], r1["rounds_remaining"]) == ("ACTIVE", 2)
    r2 = await _next(orch, isolated_env, r1["review_id"], 1)
    assert r2["round"] == 2


async def test_failed_request_grants_nothing(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _orch(tmp_path, monkeypatch)
    r1 = await _submit(orch, isolated_env)
    rid = r1["review_id"]
    with pytest.raises(OrchestratorError) as e:
        await _next(orch, isolated_env, rid, 7, extra_rounds=1)
    assert e.value.code == "ROUND_MISMATCH"
    st = await orch.get_status(conversation_id="c", workspace_root=str(isolated_env), review_id=rid)
    assert st["extra_rounds_available"] == 4


@pytest.mark.parametrize("kw", [{"extra_rounds": -1}, {"extra_rounds": True}, {"extra_rounds": 1, "retry_failed_only": True}])
async def test_invalid_extra_rounds(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kw: dict
) -> None:
    orch = _orch(tmp_path, monkeypatch)
    with pytest.raises(OrchestratorError) as e:
        await _next(orch, isolated_env, "x", 1, **kw)
    assert e.value.code == "INVALID_INPUT"


def test_round_limit_config(isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert round_limit(load_config(workspace_root=str(isolated_env)).config["loop_guards"]) == 5
    assert round_limit({"max_rounds": 7, "max_rounds_limit": 5}) == 7
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"loop_guards": {"max_rounds_limit": 0}}), encoding="utf-8")
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(bad))
    with pytest.raises(ConfigError, match="max_rounds_limit"):
        load_config(workspace_root=str(isolated_env))
