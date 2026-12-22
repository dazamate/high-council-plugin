"""End-to-end tests for HighCouncilOrchestrator (Status x Tool, async polling, orphans, CAS)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from high_council.core.ledger import Ledger
from high_council.server.orchestrator import HighCouncilOrchestrator, OrchestratorError
from high_council.server.providers.base import ProviderResult, get_proc_start_time
from high_council.server.providers.fake import FakeProvider


def _make_orch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fake_provider: FakeProvider,
    extra_config: dict | None = None,
) -> HighCouncilOrchestrator:
    cfg_override = {
        "members": [
            {"id": "gemini-carbon", "backend": "fake"},
            {"id": "claude-fable", "backend": "fake", "enabled": True}, {"id": "claude-opus", "enabled": False},
        ],
        "storage": {
            "db_path": str(tmp_path / "ledger.db"),
            "transcript_dir": str(tmp_path / "transcripts"),
        },
    }
    if extra_config:
        cfg_override.update(extra_config)
    # These tests exercise multi-round flows; the shipped default is one round.
    cfg_override["loop_guards"] = {"max_rounds": 5, **(cfg_override.get("loop_guards") or {})}
    cfg_file = tmp_path / "council.json"
    cfg_file.write_text(json.dumps(cfg_override), encoding="utf-8")
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(cfg_file))
    return HighCouncilOrchestrator(
        providers={"fake": fake_provider},
        db_path_override=str(tmp_path / "ledger.db"),
    )


async def test_zero_participant_returns_review_unavailable(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Disable carbon globally; fable is requester -> 0 participating reviewers!
    orch = _make_orch(
        tmp_path,
        monkeypatch,
        fake_provider=FakeProvider(),
        extra_config={
            "members": [
                {"id": "gemini-carbon", "backend": "fake", "enabled": False},
                {"id": "claude-fable", "backend": "fake", "enabled": True}, {"id": "claude-opus", "enabled": False},
            ]
        },
    )
    res = await orch.submit_review(
        conversation_id="conv-z",
        workspace_root=str(isolated_env),
        kind="plan",
        content="# Plan\nHello world.\n",
        requesting_model="claude-fable-5-2",
    )
    assert res["status"] == "REVIEW_UNAVAILABLE"
    assert res["reason"] == "NO_ELIGIBLE_REVIEWERS"


async def test_two_round_convergence_file_lock_and_finalize(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan_file = isolated_env / "plan.md"
    plan_file.write_text("# Plan\nUse plain HTTP without TLS for admin API.\n", encoding="utf-8")
    ctx_file = isolated_env / "spec.md"
    ctx_file.write_text("# Spec\nAdmin API must require TLS.\n", encoding="utf-8")

    def handler(member_id: str, prompt: str, call_idx: int) -> ProviderResult:
        if call_idx == 1:
            return ProviderResult(
                status="OK",
                verdict="revise",
                summary="TLS missing",
                findings=[
                    {
                        "severity": "critical",
                        "category": "security",
                        "resolution_type": "objective_fix",
                        "reraises_id": None,
                        "location": "Plan §1",
                        "evidence": {
                            "kind": "plan_quote",
                            "quote": "Use plain HTTP without TLS for admin API.",
                            "path": None,
                            "line": None,
                        },
                        "title": "Missing TLS on admin API",
                        "details": "Contradicts spec.md TLS requirement.",
                        "suggestion": "Require TLS 1.3 for all admin API endpoints.",
                        "user_question": None,
                    }
                ],
            )
        return ProviderResult(
            status="OK",
            verdict="approve",
            summary="TLS added",
            prior_finding_verdicts=[
                {"finding_id": "R1-carbon-01", "status": "resolved", "note": "TLS 1.3 added"}
            ],
            findings=[],
        )

    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(handler=handler))
    r1 = await orch.submit_review(
        conversation_id="conv-1",
        workspace_root=str(isolated_env),
        kind="plan",
        plan_path="plan.md",
        context_paths=["spec.md"],
        requesting_model="claude-fable-5-2",
    )
    assert r1["status"] == "ACTIVE"
    assert len(r1["open_blockers"]) == 1
    assert r1["open_blockers"][0]["finding_id"] == "R1-carbon-01"
    assert r1["open_blockers"][0]["evidence_verified"] is True
    rid = r1["review_id"]

    # File-backed lock forbids inline content & wrong plan_path
    with pytest.raises(OrchestratorError) as e1:
        await orch.next_round(
            conversation_id="conv-1", workspace_root=str(isolated_env),
            review_id=rid, expected_round=1, content="inline override",
        )
    assert e1.value.code == "INVALID_INPUT"

    other_file = isolated_env / "other.md"
    other_file.write_text("# Other\n", encoding="utf-8")
    with pytest.raises(OrchestratorError) as e2:
        await orch.next_round(
            conversation_id="conv-1", workspace_root=str(isolated_env),
            review_id=rid, expected_round=1, plan_path="other.md",
        )
    assert e2.value.code == "PLAN_PATH_MISMATCH"

    # Update plan on disk and submit Round 2
    plan_file.write_text("# Plan\nRequire TLS 1.3 for all admin API endpoints.\n", encoding="utf-8")
    r2 = await orch.next_round(
        conversation_id="conv-1",
        workspace_root=str(isolated_env),
        review_id=rid,
        expected_round=1,
        dispositions=[{"finding_id": "R1-carbon-01", "status": "accepted"}],
        change_summary="Added TLS 1.3 requirement.",
    )
    assert r2["status"] == "CONVERGED"
    assert r2["open_blockers"] == []

    # Calling next_round on CONVERGED within finalize budget -> USE_FINALIZE
    with pytest.raises(OrchestratorError) as e3:
        await orch.next_round(
            conversation_id="conv-1", workspace_root=str(isolated_env),
            review_id=rid, expected_round=2,
        )
    assert e3.value.code == "USE_FINALIZE"

    # Finalize succeeds
    fin = await orch.finalize_review(
        conversation_id="conv-1", workspace_root=str(isolated_env), review_id=rid
    )
    assert fin["status"] == "FINALIZED"
    assert fin["finalized_from_status"] == "CONVERGED"
    assert Path(fin["transcript_path"]).is_file()


async def test_async_running_polling_and_idempotent_replay(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(delay_seconds=0.35))
    r1 = await orch.submit_review(
        conversation_id="conv-async",
        workspace_root=str(isolated_env),
        kind="feature_design",
        content="# Feature\nAsync test\n",
        requesting_model="claude-fable-5-2",
        wait_seconds=0.05,
    )
    assert r1["status"] == "RUNNING"
    assert r1["recommended_action"] == "POLL_STATUS"
    rid = r1["review_id"]

    # Poll with wait_seconds=2 completes cleanly
    done = await orch.get_status(
        conversation_id="conv-async",
        workspace_root=str(isolated_env),
        review_id=rid,
        wait_seconds=2.0,
    )
    assert done["status"] == "CONVERGED"


async def test_user_decision_pause_force_new_and_orphan_cas_reaping(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(member_id: str, prompt: str, call_idx: int) -> ProviderResult:
        return ProviderResult(
            status="OK",
            verdict="revise",
            summary="Need product choice",
            findings=[
                {
                    "severity": "high",
                    "category": "architecture",
                    "resolution_type": "user_decision",
                    "reraises_id": None,
                    "location": "§1",
                    "evidence": {
                        "kind": "plan_quote",
                        "quote": "Choose between SQLite and Postgres storage.",
                        "path": None,
                        "line": None,
                    },
                    "title": "Storage backend choice",
                    "details": "Ambiguous storage target.",
                    "suggestion": "Ask user to pick one.",
                    "user_question": {"question": "Which DB?", "options": ["SQLite", "Postgres"]},
                }
            ],
        )

    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(handler=handler))
    r1 = await orch.submit_review(
        conversation_id="conv-ud",
        workspace_root=str(isolated_env),
        kind="spec",
        content="# Spec\nChoose between SQLite and Postgres storage.\n",
        requesting_model="claude-fable-5-2",
    )
    assert r1["status"] == "AWAITING_USER_INPUT"
    assert r1["pause_reason"] == "user_decision"
    rid = r1["review_id"]

    # Recording user decision closes finding -> CONVERGED
    dec = await orch.record_user_decisions(
        conversation_id="conv-ud",
        workspace_root=str(isolated_env),
        review_id=rid,
        decisions=[
            {"finding_ids": ["R1-carbon-01"], "question": "Which DB?", "decision": "SQLite"}
        ],
        approval_verified=True,
    )
    assert dec["status"] == "CONVERGED"

    # Test force_new=True supersedes stuck review cleanly without UNIQUE index error
    r_stuck = await orch.submit_review(
        conversation_id="conv-fn",
        workspace_root=str(isolated_env),
        kind="spec",
        content="# Spec\nChoose between SQLite and Postgres storage.\n",
        requesting_model="claude-fable-5-2",
    )
    assert r_stuck["status"] == "AWAITING_USER_INPUT"
    r_fresh = await orch.submit_review(
        conversation_id="conv-fn",
        workspace_root=str(isolated_env),
        kind="spec",
        content="# Spec\nChoose between SQLite and Postgres storage.\n",
        requesting_model="claude-fable-5-2",
        force_new=True,
    )
    assert r_fresh["review_id"] != r_stuck["review_id"]

    # Test orphan reaping with real short-lived subprocess & CAS takeover
    dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_proc.wait()
    now = time.time()
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        ledger.upsert_conversation("conv-orp", workspace_root=str(isolated_env), now=now)
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO reviews (
                    review_id, conversation_id, canonical_plan_key, workspace_root,
                    kind, status, round, plan_hash, roster_snapshot_json, loop_guards_snapshot_json,
                    created_at, updated_at
                ) VALUES ('hc-orphan-1', 'conv-orp', 'inline:plan', ?, 'plan', 'RUNNING', 1, 'h1', '[]', '{}', ?, ?)
                """,
                (str(isolated_env), now, now),
            )
            c.execute(
                """
                INSERT INTO review_rounds (
                    review_id, round, plan_hash, plan_text, status, created_at
                ) VALUES ('hc-orphan-1', 1, 'h1', 'body', 'RUNNING', ?)
                """,
                (now,),
            )
        ledger.register_running_job(
            review_id="hc-orphan-1", round_num=1, member_id="gemini-carbon",
            owner_instance_id="dead-instance", owner_pid=dead_proc.pid,
            owner_proc_start_time="old-start", pid=dead_proc.pid, pgid=dead_proc.pid,
            proc_start_time="old-start", now=now - 120,
        )
        reaped = orch.sweep_reapable_orphans(ledger)
        assert reaped == 1
        rev = ledger.get_review("hc-orphan-1")
        assert rev is not None and rev["status"] == "INTERRUPTED"


async def test_finalize_dispositions_summary_stages_and_idempotent_replay(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan_file = isolated_env / "plan.md"
    plan_file.write_text("# Plan\nUse plain HTTP without TLS for admin API.\n", encoding="utf-8")
    seen_prompts: list[str] = []

    def handler(member_id: str, prompt: str, call_idx: int) -> ProviderResult:
        seen_prompts.append(prompt)
        if call_idx == 1:
            return ProviderResult(
                status="OK",
                verdict="revise",
                summary="One security blocker and two suggestions",
                duration_s=12.5,
                cost_usd=1.25,
                findings=[
                    {
                        "severity": "high",
                        "category": "security",
                        "resolution_type": "objective_fix",
                        "reraises_id": None,
                        "location": "Plan §1",
                        "evidence": {
                            "kind": "plan_quote",
                            "quote": "Use plain HTTP without TLS for admin API.",
                            "path": None,
                            "line": None,
                        },
                        "title": "Missing TLS",
                        "details": "Admin API must require TLS.",
                        "suggestion": "Enable TLS 1.3.",
                        "user_question": None,
                    },
                    {
                        "severity": "medium",
                        "category": "alternative",
                        "resolution_type": "objective_fix",
                        "reraises_id": None,
                        "location": "Plan §1",
                        "evidence": {
                            "kind": "plan_quote",
                            "quote": "Use plain HTTP without TLS for admin API.",
                            "path": None,
                            "line": None,
                        },
                        "title": "Add rate limiting",
                        "details": "Helpful safeguard.",
                        "suggestion": "Add token-bucket rate limiter.",
                        "user_question": None,
                    },
                    {
                        "severity": "low",
                        "category": "maintainability",
                        "resolution_type": "objective_fix",
                        "reraises_id": None,
                        "location": "Plan §1",
                        "evidence": {
                            "kind": "plan_quote",
                            "quote": "Use plain HTTP without TLS for admin API.",
                            "path": None,
                            "line": None,
                        },
                        "title": "Rename section heading",
                        "details": "Minor polish.",
                        "suggestion": "Use clearer heading.",
                        "user_question": None,
                    },
                ],
            )
        return ProviderResult(
            status="OK",
            verdict="approve",
            summary="TLS added",
            duration_s=8.0,
            cost_usd=0.75,
            prior_finding_verdicts=[
                {"finding_id": "R1-carbon-01", "status": "resolved", "note": "TLS added"}
            ],
            findings=[],
        )

    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(handler=handler))
    r1 = await orch.submit_review(
        conversation_id="conv-sum",
        workspace_root=str(isolated_env),
        kind="plan",
        plan_path="plan.md",
        requesting_model="claude-fable-5-2",
    )
    rid = r1["review_id"]
    assert r1["status"] == "ACTIVE"
    assert r1["rounds_remaining"] == 4
    assert r1["cumulative_cost_usd_reported"] == pytest.approx(1.25)
    assert len(r1["info_findings"]) == 2
    assert all(f["disposition"] is None for f in r1["info_findings"])

    # Unknown finding_id on next_round -> atomic INVALID_INPUT (zero writes)
    with pytest.raises(OrchestratorError) as e_unk:
        await orch.next_round(
            conversation_id="conv-sum",
            workspace_root=str(isolated_env),
            review_id=rid,
            expected_round=1,
            dispositions=[
                {"finding_id": "R1-carbon-01", "status": "accepted"},
                {"finding_id": "R1-bogus-99", "status": "accepted"},
            ],
        )
    assert e_unk.value.code == "INVALID_INPUT"
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        assert ledger.list_dispositions(rid) == []

    # Round 2 fixes blocker & rejects R1-carbon-03 info
    plan_file.write_text("# Plan\nRequire TLS 1.3 and rate limiting for admin API.\n", encoding="utf-8")
    r2 = await orch.next_round(
        conversation_id="conv-sum",
        workspace_root=str(isolated_env),
        review_id=rid,
        expected_round=1,
        dispositions=[
            {"finding_id": "R1-carbon-01", "status": "accepted"},
            {"finding_id": "R1-carbon-03", "status": "rejected", "reason": "Keep existing heading"},
        ],
        change_summary="Added TLS 1.3 and rate limiting.",
    )
    assert r2["status"] == "CONVERGED"
    assert "info_dispositions_" in seen_prompts[1]
    assert "R1-carbon-03" in seen_prompts[1]
    # Pre-finalize: preliminary review_summary present, summary_markdown OMITTED!
    assert r2["review_summary"]["summary_stage"] == "preliminary"
    assert "summary_markdown" not in r2
    info_by_id = {f["finding_id"]: f for f in r2["info_findings"]}
    assert info_by_id["R1-carbon-03"]["disposition"] == {"status": "rejected", "reason": "Keep existing heading"}
    assert info_by_id["R1-carbon-02"]["disposition"] is None

    # Finalize with unknown finding_id -> INVALID_INPUT, zero writes
    with pytest.raises(OrchestratorError) as e_fin_unk:
        await orch.finalize_review(
            conversation_id="conv-sum",
            workspace_root=str(isolated_env),
            review_id=rid,
            dispositions=[{"finding_id": "R1-nope-01", "status": "accepted"}],
        )
    assert e_fin_unk.value.code == "INVALID_INPUT"

    # Finalize over budget -> USE_NEXT_ROUND, zero writes of new disposition!
    plan_file.write_text("# Plan\n" + "\n".join(f"Extra line {i}" for i in range(40)) + "\n", encoding="utf-8")
    with pytest.raises(OrchestratorError) as e_budget:
        await orch.finalize_review(
            conversation_id="conv-sum",
            workspace_root=str(isolated_env),
            review_id=rid,
            dispositions=[{"finding_id": "R1-carbon-02", "status": "accepted"}],
        )
    assert e_budget.value.code == "USE_NEXT_ROUND"
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        disp_ids = {d["finding_id"] for d in ledger.list_dispositions(rid)}
        assert "R1-carbon-02" not in disp_ids

    # Restore within-budget plan and finalize with mixed info + blocker dispositions
    plan_file.write_text("# Plan\nRequire TLS 1.3 and rate limiting for admin API.\n", encoding="utf-8")
    fin = await orch.finalize_review(
        conversation_id="conv-sum",
        workspace_root=str(isolated_env),
        review_id=rid,
        dispositions=[
            {"finding_id": "R1-carbon-02", "status": "accepted"},
            {"finding_id": "R1-carbon-01", "status": "rejected", "reason": "Should be ignored"},
        ],
    )
    assert fin["status"] == "FINALIZED"
    assert fin["rounds_remaining"] == 0
    assert fin["review_summary"]["summary_stage"] == "final"
    assert "summary_markdown" in fin
    assert "Bugs & Issues Solved" in fin["summary_markdown"]
    assert "Improvements & Features Incorporated" in fin["summary_markdown"]
    assert len(fin["ignored_dispositions"]) == 1
    assert fin["ignored_dispositions"][0]["finding_id"] == "R1-carbon-01"

    counts = fin["review_summary"]["stats"]["counts"]
    assert counts["bugs_solved"] == 1
    assert counts["info_incorporated_owner_reported"] == 1
    assert counts["info_rejected"] == 1
    assert counts["info_untracked"] == 0

    # Blocker disposition was NOT overwritten!
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        b_disps = [d for d in ledger.list_dispositions(rid) if d["finding_id"] == "R1-carbon-01"]
        assert len(b_disps) == 1 and b_disps[0]["status"] == "accepted"

    # Transcript has Executive Summary without preliminary banner
    transcript_txt = Path(fin["transcript_path"]).read_text(encoding="utf-8")
    assert "## Executive Summary & Impact Scorecard" in transcript_txt
    assert "Preliminary summary" not in transcript_txt

    # Idempotent FINALIZED replay accepts updated info disposition and refreshes transcript
    fin_replay = await orch.finalize_review(
        conversation_id="conv-sum",
        workspace_root=str(isolated_env),
        review_id=rid,
        dispositions=[{"finding_id": "R1-carbon-02", "status": "deferred", "reason": "Moved to phase 2"}],
    )
    assert fin_replay["status"] == "FINALIZED"
    assert fin_replay["review_summary"]["stats"]["counts"]["info_deferred"] == 1
    assert fin_replay["review_summary"]["stats"]["counts"]["info_incorporated_owner_reported"] == 0


async def test_cumulative_cost_cap_halts_loop_and_preupgrade_snapshot_uncapped(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(member_id: str, prompt: str, call_idx: int) -> ProviderResult:
        return ProviderResult(
            status="OK",
            verdict="revise",
            summary="Still has blocker",
            duration_s=10.0,
            cost_usd=6.0,
            prior_finding_verdicts=(
                [{"finding_id": "R1-carbon-01", "status": "still_open", "note": "still broken"}]
                if call_idx > 1
                else []
            ),
            findings=(
                [
                    {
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
                ]
                if call_idx == 1
                else []
            ),
        )

    orch = _make_orch(
        tmp_path,
        monkeypatch,
        fake_provider=FakeProvider(handler=handler),
        extra_config={"loop_guards": {"max_rounds": 5, "max_review_cost_usd": 10.0}},
    )
    r1 = await orch.submit_review(
        conversation_id="conv-cost",
        workspace_root=str(isolated_env),
        kind="plan",
        content="# Plan\nAlways divide by zero on empty input.\n",
        requesting_model="claude-fable-5-2",
    )
    rid = r1["review_id"]
    assert r1["status"] == "ACTIVE"
    assert r1["cumulative_cost_usd_reported"] == pytest.approx(6.0)
    assert r1["rounds_remaining"] == 4

    # Round 2 adds another $6.0 -> $12.0 >= $10.0 -> MAX_ROUNDS_REACHED with stop_reason="cost_cap"
    r2 = await orch.next_round(
        conversation_id="conv-cost",
        workspace_root=str(isolated_env),
        review_id=rid,
        expected_round=1,
        content="# Plan\nAlways divide by zero on empty input.\nExtra note.\n",
    )
    assert r2["status"] == "MAX_ROUNDS_REACHED"
    assert r2["round"] == 2
    assert r2["rounds_remaining"] == 0
    assert r2["cumulative_cost_usd_reported"] == pytest.approx(12.0)
    assert r2["review_summary"]["stop_reason"] == "cost_cap"
    assert r2["open_blockers_require_user_disclosure"] is True

    with pytest.raises(OrchestratorError) as e_cap:
        await orch.next_round(
            conversation_id="conv-cost",
            workspace_root=str(isolated_env),
            review_id=rid,
            expected_round=2,
            content="# Plan\nAnother edit\n",
        )
    assert e_cap.value.code == "MAX_ROUNDS_REACHED"
    assert "max_review_cost_usd" in e_cap.value.message

    # Pre-upgrade snapshot without max_review_cost_usd key is NOT cost-capped
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(rid)
        assert rev is not None
        snap = json.loads(rev["loop_guards_snapshot_json"])
        snap.pop("max_review_cost_usd", None)
        with ledger.transaction() as c:
            c.execute(
                "UPDATE reviews SET loop_guards_snapshot_json = ? WHERE review_id = ?",
                (json.dumps(snap), rid),
            )
        rev_old = ledger.get_review(rid)
        assert rev_old is not None
        assert orch._is_cost_capped(ledger, rev_old) is False



# ----------------------------------------------------------------------
# Reviewer lifecycle: interrupted rounds, placeholders, and no stacking
# ----------------------------------------------------------------------


def _insert_running_review(ledger: Ledger, review_id: str, conv: str, ws: str, *, updated_at: float) -> None:
    ledger.upsert_conversation(conv, workspace_root=ws, now=updated_at)
    with ledger.transaction() as c:
        c.execute(
            """
            INSERT INTO reviews (
                review_id, conversation_id, canonical_plan_key, workspace_root,
                kind, status, round, plan_hash, roster_snapshot_json, loop_guards_snapshot_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'plan', 'RUNNING', 1, 'h1', '[]', '{}', ?, ?)
            """,
            (review_id, conv, f"inline:{review_id}", ws, updated_at, updated_at),
        )
        c.execute(
            """
            INSERT INTO review_rounds (review_id, round, plan_hash, plan_text, status, created_at)
            VALUES (?, 1, 'h1', 'body', 'RUNNING', ?)
            """,
            (review_id, updated_at),
        )
        c.execute(
            """
            INSERT INTO round_member_results (review_id, round, member_id, attempt, status, created_at)
            VALUES (?, 1, 'gemini-carbon', 1, 'RUNNING', ?)
            """,
            (review_id, updated_at),
        )


async def test_shutdown_mid_round_marks_review_interrupted_not_stuck_running(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(delay_seconds=30))
    res = await orch.submit_review(
        conversation_id="conv-sd",
        workspace_root=str(isolated_env),
        kind="plan",
        content="# Plan\nShut down mid-round.\n",
        wait_seconds=0,
    )
    assert res["status"] == "RUNNING"
    rid = res["review_id"]
    await asyncio.sleep(0.3)
    await orch.shutdown()

    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(rid)
        assert rev is not None and rev["status"] == "INTERRUPTED"
        assert ledger.list_running_jobs() == []
        assert {m["status"] for m in ledger.get_latest_member_results(rid, 1)} == {"INTERRUPTED"}

    # A restarted server sees an actionable state instead of an eternal POLL_STATUS.
    orch2 = HighCouncilOrchestrator(
        providers={"fake": FakeProvider()}, db_path_override=str(tmp_path / "ledger.db")
    )
    st = await orch2.get_status(
        conversation_id="conv-sd", workspace_root=str(isolated_env), review_id=rid, wait_seconds=0
    )
    assert st["status"] == "INTERRUPTED"
    assert st["recommended_action"] == "RESUME_OR_CANCEL"


async def test_sweep_reaps_placeholder_job_of_dead_server(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    now = time.time()
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        _insert_running_review(ledger, "hc-ph-dead", "conv-ph", str(isolated_env), updated_at=now)
        # Server died during the canary phase: placeholder row (pid=0), no reviewer spawned yet.
        ledger.register_running_job(
            review_id="hc-ph-dead", round_num=1, member_id="gemini-carbon",
            owner_instance_id="dead-instance", owner_pid=dead.pid, owner_proc_start_time="old-start",
            pid=0, pgid=0, proc_start_time="", now=now,
        )
        assert orch.sweep_reapable_orphans(ledger) == 1
        rev = ledger.get_review("hc-ph-dead")
        assert rev is not None and rev["status"] == "INTERRUPTED"
        assert ledger.list_running_jobs() == []
        assert {m["status"] for m in ledger.get_latest_member_results("hc-ph-dead", 1)} == {"INTERRUPTED"}


async def test_sweep_keeps_placeholder_job_of_live_server(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    now = time.time()
    me = os.getpid()
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        _insert_running_review(ledger, "hc-ph-live", "conv-ph2", str(isolated_env), updated_at=now - 3600)
        ledger.register_running_job(
            review_id="hc-ph-live", round_num=1, member_id="gemini-carbon",
            owner_instance_id="other-live-instance", owner_pid=me,
            owner_proc_start_time=get_proc_start_time(me) or "", pid=0, pgid=0, proc_start_time="",
            now=now - 3600,
        )
        assert orch.sweep_reapable_orphans(ledger) == 0
        rev = ledger.get_review("hc-ph-live")
        assert rev is not None and rev["status"] == "RUNNING"
        assert len(ledger.list_running_jobs()) == 1


async def test_sweep_interrupts_stale_running_review_with_no_jobs(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    now = time.time()
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        _insert_running_review(ledger, "hc-stale", "conv-st", str(isolated_env), updated_at=now - 600)
        _insert_running_review(ledger, "hc-fresh", "conv-st2", str(isolated_env), updated_at=now)
        orch.sweep_reapable_orphans(ledger)
        stale = ledger.get_review("hc-stale")
        fresh = ledger.get_review("hc-fresh")
        assert stale is not None and stale["status"] == "INTERRUPTED"
        assert {m["status"] for m in ledger.get_latest_member_results("hc-stale", 1)} == {"INTERRUPTED"}
        # Inside the grace window a round may be starting in another server: leave it alone.
        assert fresh is not None and fresh["status"] == "RUNNING"


async def test_get_status_waits_on_ledger_when_round_runs_in_another_server(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    now = time.time()
    me = os.getpid()
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        _insert_running_review(ledger, "hc-remote", "conv-rm", str(isolated_env), updated_at=now)
        ledger.register_running_job(
            review_id="hc-remote", round_num=1, member_id="gemini-carbon",
            owner_instance_id="other-live-instance", owner_pid=me,
            owner_proc_start_time=get_proc_start_time(me) or "", pid=0, pgid=0, proc_start_time="",
            now=now,
        )
    t0 = time.monotonic()
    st = await orch.get_status(
        conversation_id="conv-rm", workspace_root=str(isolated_env), review_id="hc-remote", wait_seconds=2
    )
    assert st["status"] == "RUNNING"
    # Previously returned instantly, so callers spun on POLL_STATUS.
    assert time.monotonic() - t0 >= 1.5


async def test_member_with_live_reviewer_elsewhere_is_never_stacked(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProvider()
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    live = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        now = time.time()
        me = os.getpid()
        with Ledger(str(tmp_path / "ledger.db")) as ledger:
            _insert_running_review(ledger, "hc-busy", "conv-busy", str(isolated_env), updated_at=now)
            ledger.register_running_job(
                review_id="hc-busy", round_num=1, member_id="gemini-carbon",
                owner_instance_id="other-live-instance", owner_pid=me,
                owner_proc_start_time=get_proc_start_time(me) or "",
                pid=live.pid, pgid=live.pid, proc_start_time=get_proc_start_time(live.pid) or "",
                now=now,
            )
        res = await orch.submit_review(
            conversation_id="conv-new",
            workspace_root=str(isolated_env),
            kind="plan",
            content="# Plan\nSecond review while gemini is busy.\n",
            wait_seconds=10,
        )
        assert res["status"] != "RUNNING"
        with Ledger(str(tmp_path / "ledger.db")) as ledger:
            by_member = {m["member_id"]: m for m in ledger.get_latest_member_results(res["review_id"], 1)}
        # Deferred, not failed: must not consume the round's single regular retry.
        assert by_member["gemini-carbon"]["status"] == "BUSY"
        assert "refusing to stack" in (by_member["gemini-carbon"]["error_text"] or "")
        # Retry hint follows the blocker's remaining time, not a fixed 60 s [R2-fable-12].
        assert float(by_member["gemini-carbon"]["retry_after_s"] or 0) > 60.0
        assert by_member["claude-fable"]["status"] == "OK"
        assert [c["member_id"] for c in fake.calls] == ["claude-fable"]
        assert live.poll() is None, "another server's live reviewer must not be killed"
    finally:
        live.kill()
        live.wait()


async def test_stale_live_reviewer_for_same_review_member_is_killed_before_respawn(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    stale = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        now = time.time()
        me = os.getpid()
        with Ledger(str(tmp_path / "ledger.db")) as ledger:
            _insert_running_review(ledger, "hc-respawn", "conv-rs", str(isolated_env), updated_at=now)
            ledger.register_running_job(
                review_id="hc-respawn", round_num=1, member_id="gemini-carbon",
                owner_instance_id=orch.server_instance_id, owner_pid=me,
                owner_proc_start_time=get_proc_start_time(me) or "",
                pid=stale.pid, pgid=stale.pid, proc_start_time=get_proc_start_time(stale.pid) or "",
                now=now,
            )
            killed = await orch._kill_stale_member_processes(ledger, "hc-respawn", "gemini-carbon")
        assert killed == 1
        assert stale.wait(timeout=10) is not None
    finally:
        if stale.poll() is None:
            stale.kill()
            stale.wait()



class _SlowCanaryFake(FakeProvider):
    def __init__(self, canary_delay: float, **kw: object) -> None:
        super().__init__(**kw)  # type: ignore[arg-type]
        self.canary_delay = canary_delay

    async def run_canary(self, *, cfg, timeout_seconds: int = 90):  # type: ignore[no-untyped-def]
        await asyncio.sleep(self.canary_delay)
        return self.canary_outcome


def _second_orch(tmp_path: Path, fake: FakeProvider) -> HighCouncilOrchestrator:
    return HighCouncilOrchestrator(providers={"fake": fake}, db_path_override=str(tmp_path / "ledger.db"))


async def test_cancel_from_another_server_during_canary_spawns_nothing(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_a = _SlowCanaryFake(canary_delay=1.5)
    orch_a = _make_orch(tmp_path, monkeypatch, fake_provider=fake_a)
    orch_b = _second_orch(tmp_path, FakeProvider())
    res = await orch_a.submit_review(
        conversation_id="conv-cx", workspace_root=str(isolated_env), kind="plan",
        content="# Plan\nCancel me during canary.\n", wait_seconds=0,
    )
    rid = res["review_id"]
    await asyncio.sleep(0.3)
    cancelled = await orch_b.cancel_review(conversation_id="conv-cx", workspace_root=str(isolated_env), review_id=rid)
    assert cancelled["status"] == "CANCELLED"
    await orch_a._wait_for_task(rid, 10)
    assert fake_a.calls == [], "a reviewer was spawned for a cancelled review"
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(rid)
        assert rev is not None and rev["status"] == "CANCELLED"
        assert "RUNNING" not in {m["status"] for m in ledger.get_latest_member_results(rid, 1)}
        assert ledger.list_running_jobs() == []


async def test_two_servers_on_one_ledger_never_run_the_same_member_twice(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_a = FakeProvider(delay_seconds=3.0)
    fake_b = FakeProvider()
    orch_a = _make_orch(tmp_path, monkeypatch, fake_provider=fake_a)
    orch_b = _second_orch(tmp_path, fake_b)
    res_a = await orch_a.submit_review(
        conversation_id="conv-a", workspace_root=str(isolated_env), kind="plan",
        content="# Plan\nServer A review.\n", wait_seconds=0,
    )
    await asyncio.sleep(0.5)  # A's members now hold their spawn claims
    res_b = await orch_b.submit_review(
        conversation_id="conv-b", workspace_root=str(isolated_env), kind="plan",
        content="# Plan\nServer B review.\n", wait_seconds=10,
    )
    assert fake_b.calls == [], "server B stacked a second reviewer on a busy member"
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        statuses = {m["member_id"]: m["status"] for m in ledger.get_latest_member_results(res_b["review_id"], 1)}
        rnd = ledger.get_round(res_b["review_id"], 1)
    assert statuses == {"gemini-carbon": "BUSY", "claude-fable": "BUSY"}
    assert rnd is not None and int(rnd["retry_count"]) == 0
    assert res_b["status"] == "NEEDS_RETRY" and res_b["recommended_action"] == "RETRY_AFTER"
    await orch_a._wait_for_task(res_a["review_id"], 15)
    assert sorted(c["member_id"] for c in fake_a.calls) == ["claude-fable", "gemini-carbon"]


async def test_round_interrupted_by_foreign_sweep_still_lands_when_owner_persists(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(
        tmp_path, monkeypatch, fake_provider=FakeProvider(delay_seconds=1.5),
        extra_config={"members": [
            {"id": "gemini-carbon", "backend": "fake", "enabled": True},
            {"id": "claude-fable", "backend": "fake", "enabled": False}, {"id": "claude-opus", "enabled": False},
        ]},
    )
    res = await orch.submit_review(
        conversation_id="conv-fs", workspace_root=str(isolated_env), kind="plan",
        content="# Plan\nSingle member round.\n", wait_seconds=0,
    )
    rid = res["review_id"]
    await asyncio.sleep(0.4)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        with ledger.transaction() as c:  # what a pre-fix server's sweep does to a live round
            c.execute("UPDATE reviews SET status = 'INTERRUPTED' WHERE review_id = ?", (rid,))
    await orch._wait_for_task(rid, 10)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(rid)
    assert rev is not None and rev["status"] in ("CONVERGED", "ACTIVE")


async def test_sweep_leaves_finished_process_row_to_its_live_owner(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_start = get_proc_start_time(dead.pid) or "x"
    dead.wait()
    now = time.time()
    me = os.getpid()
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        _insert_running_review(ledger, "hc-owner-live", "conv-ol", str(isolated_env), updated_at=now)
        ledger.register_running_job(
            review_id="hc-owner-live", round_num=1, member_id="gemini-carbon",
            owner_instance_id="other-live-instance", owner_pid=me,
            owner_proc_start_time=get_proc_start_time(me) or "",
            pid=dead.pid, pgid=dead.pid, proc_start_time=dead_start, now=now,
        )
        assert orch.sweep_reapable_orphans(ledger) == 0
        rev = ledger.get_review("hc-owner-live")
        assert rev is not None and rev["status"] == "RUNNING"
        assert len(ledger.list_running_jobs()) == 1


async def test_sweep_never_group_kills_for_an_old_crash_row(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import high_council.server.providers.base as base_mod

    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    dead = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    dead_start = get_proc_start_time(dead.pid) or "x"
    dead.wait()
    week_ago = time.time() - 7 * 86400
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(base_mod.os, "killpg", lambda pg, sig: calls.append((pg, sig)))
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        _insert_running_review(ledger, "hc-old-crash", "conv-oc", str(isolated_env), updated_at=week_ago)
        ledger.register_running_job(
            review_id="hc-old-crash", round_num=1, member_id="gemini-carbon",
            owner_instance_id="dead-instance", owner_pid=dead.pid, owner_proc_start_time=dead_start,
            pid=dead.pid, pgid=dead.pid, proc_start_time=dead_start, now=week_ago,
        )
        assert orch.sweep_reapable_orphans(ledger) >= 1
        rev = ledger.get_review("hc-old-crash")
    assert rev is not None and rev["status"] == "INTERRUPTED"
    assert calls == [], "a week-old row's pgid may belong to an unrelated process group now"


async def test_sweep_heals_interrupted_review_whose_round_is_still_owned(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    now = time.time()
    me = os.getpid()
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        _insert_running_review(ledger, "hc-heal", "conv-heal", str(isolated_env), updated_at=now)
        ledger.register_running_job(
            review_id="hc-heal", round_num=1, member_id="gemini-carbon",
            owner_instance_id="other-live-instance", owner_pid=me,
            owner_proc_start_time=get_proc_start_time(me) or "", pid=0, pgid=0, proc_start_time="",
            now=now,
        )
        with ledger.transaction() as c:  # a pre-fix server's sweep wrongly interrupted the live round
            c.execute("UPDATE reviews SET status = 'INTERRUPTED' WHERE review_id = 'hc-heal'")
            c.execute("UPDATE review_rounds SET status = 'INTERRUPTED' WHERE review_id = 'hc-heal'")
        orch.sweep_reapable_orphans(ledger)
        rev = ledger.get_review("hc-heal")
        rnd = ledger.get_round("hc-heal", 1)
    # Back to RUNNING: waits poll it, and a resume becomes an idempotent wait, not a second run.
    assert rev is not None and rev["status"] == "RUNNING"
    assert rnd is not None and rnd["status"] == "RUNNING"


async def test_stale_owner_does_not_overwrite_a_resumed_round(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orch = _make_orch(
        tmp_path, monkeypatch, fake_provider=FakeProvider(delay_seconds=1.5),
        extra_config={"members": [
            {"id": "gemini-carbon", "backend": "fake", "enabled": True},
            {"id": "claude-fable", "backend": "fake", "enabled": False}, {"id": "claude-opus", "enabled": False},
        ]},
    )
    res = await orch.submit_review(
        conversation_id="conv-st", workspace_root=str(isolated_env), kind="plan",
        content="# Plan\nStale owner.\n", wait_seconds=0,
    )
    rid = res["review_id"]
    await asyncio.sleep(0.4)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        with ledger.transaction() as c:  # another server resumed the round with attempt 2
            c.execute(
                """
                INSERT INTO round_member_results (review_id, round, member_id, attempt, status, created_at)
                VALUES (?, 1, 'gemini-carbon', 2, 'RUNNING', ?)
                """,
                (rid, time.time()),
            )
    await orch._wait_for_task(rid, 10)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(rid)
        latest = {m["member_id"]: m for m in ledger.get_latest_member_results(rid, 1)}
    # The late owner's outcome must not decide the round the newer attempt is running.
    assert rev is not None and rev["status"] == "RUNNING"
    assert latest["gemini-carbon"]["attempt"] == 2


def _blocker_finding(quote: str) -> dict:
    return {
        "severity": "high", "category": "correctness", "resolution_type": "objective_fix",
        "reraises_id": None, "location": "Plan §1",
        "evidence": {"kind": "plan_quote", "quote": quote, "path": None, "line": None},
        "title": "A real blocker", "details": "Details.", "suggestion": "Fix it.", "user_question": None,
    }


async def test_retry_from_active_skips_timeouts_unless_include_timeouts(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote = "Store passwords in plain text for now."

    def handler(member_id: str, prompt: str, call_idx: int) -> ProviderResult:
        if member_id == "gemini-carbon":
            return ProviderResult(status="TIMEOUT", error_text="timed out", duration_s=5.0)
        return ProviderResult(status="OK", verdict="revise", summary="s", findings=[_blocker_finding(quote)])

    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    r1 = await orch.submit_review(
        conversation_id="conv-it", workspace_root=str(isolated_env), kind="plan",
        content=f"# Plan\n{quote}\n", wait_seconds=10,
    )
    assert r1["status"] == "ACTIVE"
    rid = r1["review_id"]
    with pytest.raises(OrchestratorError) as ei:
        await orch.next_round(
            conversation_id="conv-it", workspace_root=str(isolated_env), review_id=rid,
            expected_round=1, retry_failed_only=True, wait_seconds=10,
        )
    assert ei.value.code == "RETRY_EXHAUSTED"
    assert "include_timeouts" in str(ei.value)
    assert [c["member_id"] for c in fake.calls].count("gemini-carbon") == 1

    await orch.next_round(
        conversation_id="conv-it", workspace_root=str(isolated_env), review_id=rid,
        expected_round=1, retry_failed_only=True, include_timeouts=True, wait_seconds=10,
    )
    assert [c["member_id"] for c in fake.calls].count("gemini-carbon") == 2
    assert [c["member_id"] for c in fake.calls].count("claude-fable") == 1


# ---------------------------------------------------------------------------
# Plan §2.10: keep paid results across interruptions
# ---------------------------------------------------------------------------


class _DelayFake(FakeProvider):
    """FakeProvider with a per-(member, call) delay before answering."""

    def __init__(self, delay_for, **kw: object) -> None:  # type: ignore[no-untyped-def]
        super().__init__(**kw)  # type: ignore[arg-type]
        self.delay_for = delay_for
        self._seen: dict[str, int] = {}

    async def run_review(self, *, member, **kw):  # type: ignore[no-untyped-def]
        mid = str(member["id"])
        idx = self._seen.get(mid, 0) + 1
        self._seen[mid] = idx
        d = self.delay_for(mid, idx)
        if d:
            await asyncio.sleep(d)
        return await super().run_review(member=member, **kw)


async def _wait_member_status(db: str, rid: str, rnd: int, mid: str, status: str, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    seen = None
    while time.time() < deadline:
        with Ledger(db) as ledger:
            rows = {m["member_id"]: m for m in ledger.get_latest_member_results(rid, rnd)}
        seen = rows.get(mid, {}).get("status")
        if seen == status:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{mid} never reached {status} (last seen {seen})")


async def test_resume_after_interrupt_keeps_finished_member_and_spawns_only_the_rest(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote = "Ship without any backups."

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "gemini-carbon":
            return ProviderResult(status="OK", verdict="revise", summary="s", findings=[_blocker_finding(quote)])
        return ProviderResult(status="OK", verdict="approve", summary="ok", findings=[])

    db = str(tmp_path / "ledger.db")
    fake1 = _DelayFake(lambda mid, idx: 30.0 if mid == "claude-fable" else 0.0, handler=handler)
    orch1 = _make_orch(tmp_path, monkeypatch, fake_provider=fake1)
    res = await orch1.submit_review(
        conversation_id="conv-keep", workspace_root=str(isolated_env), kind="plan",
        content=f"# Plan\n{quote}\n", wait_seconds=0,
    )
    rid = res["review_id"]
    await _wait_member_status(db, rid, 1, "gemini-carbon", "OK")  # paid result landed early
    await orch1.shutdown()
    with Ledger(db) as ledger:
        rev = ledger.get_review(rid)
        rows = {m["member_id"]: m for m in ledger.get_latest_member_results(rid, 1)}
        assert rev is not None and rev["status"] == "INTERRUPTED"
        assert rows["gemini-carbon"]["status"] == "OK"
        assert rows["claude-fable"]["status"] == "INTERRUPTED"
        assert [f["finding_id"] for f in ledger.list_findings(rid)] == ["R1-carbon-01"]

    fake2 = FakeProvider(handler=handler)
    out = await _second_orch(tmp_path, fake2).next_round(
        conversation_id="conv-keep", workspace_root=str(isolated_env), review_id=rid,
        expected_round=1, retry_failed_only=True, wait_seconds=10,
    )
    assert [c["member_id"] for c in fake2.calls] == ["claude-fable"]
    assert out["status"] == "ACTIVE"
    assert [b["finding_id"] for b in out["open_blockers"]] == ["R1-carbon-01"]


def _flaky_persist(orch: HighCouncilOrchestrator, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    real = orch._persist_round_completion
    calls = {"n": 0}

    def flaky(**kw):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("disk hiccup")
        return real(**kw)

    monkeypatch.setattr(orch, "_persist_round_completion", flaky)
    return calls


async def test_resume_with_every_member_finished_spawns_nothing_and_lands(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProvider()
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    _flaky_persist(orch, monkeypatch)
    res = await orch.submit_review(
        conversation_id="conv-zs", workspace_root=str(isolated_env), kind="plan",
        content="# Plan\nAll good.\n", wait_seconds=10,
    )
    assert res["status"] == "INTERRUPTED"
    assert len(fake.calls) == 2
    out = await orch.next_round(
        conversation_id="conv-zs", workspace_root=str(isolated_env), review_id=res["review_id"],
        expected_round=1, retry_failed_only=True, wait_seconds=10,
    )
    assert len(fake.calls) == 2, "a resume re-ran members whose paid results were already stored"
    assert out["status"] == "CONVERGED"


async def test_resume_does_not_rerun_an_early_persisted_timeout(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "gemini-carbon":
            return ProviderResult(status="TIMEOUT", error_text="timed out", duration_s=5.0)
        return ProviderResult(status="OK", verdict="approve", summary="ok", findings=[])

    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    _flaky_persist(orch, monkeypatch)
    res = await orch.submit_review(
        conversation_id="conv-to", workspace_root=str(isolated_env), kind="plan",
        content="# Plan\nTimeout then interrupt.\n", wait_seconds=10,
    )
    assert res["status"] == "INTERRUPTED"
    out = await orch.next_round(
        conversation_id="conv-to", workspace_root=str(isolated_env), review_id=res["review_id"],
        expected_round=1, retry_failed_only=True, wait_seconds=10,
    )
    assert [c["member_id"] for c in fake.calls].count("gemini-carbon") == 1
    assert out["status"] == "CONVERGED"
    assert out["partial_failure_requires_user_disclosure"] is True


async def test_member_result_lands_early_even_after_a_foreign_sweep_marked_it_interrupted(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "ledger.db")
    fake = _DelayFake(lambda mid, idx: 0.6 if mid == "gemini-carbon" else 30.0)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    res = await orch.submit_review(
        conversation_id="conv-fx", workspace_root=str(isolated_env), kind="plan",
        content="# Plan\nForeign sweep.\n", wait_seconds=0,
    )
    rid = res["review_id"]
    await asyncio.sleep(0.2)
    with Ledger(db) as ledger:
        with ledger.transaction() as c:  # what a pre-fix server's sweep does to a live round
            c.execute("UPDATE round_member_results SET status = 'INTERRUPTED' WHERE review_id = ?", (rid,))
    await _wait_member_status(db, rid, 1, "gemini-carbon", "OK")
    await orch.shutdown()


async def test_interrupted_round_two_keeps_a_finished_members_supersede(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q1, q2 = "Ship without any backups.", "Ship with nightly backups only."

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "gemini-carbon" and idx == 1:
            return ProviderResult(status="OK", verdict="revise", summary="s", findings=[_blocker_finding(q1)])
        if mid == "gemini-carbon" and idx == 2:
            newer = dict(_blocker_finding(q2), reraises_id="R1-carbon-01", title="Backups still too rare")
            return ProviderResult(
                status="OK", verdict="revise", summary="s", findings=[newer],
                prior_finding_verdicts=[{"finding_id": "R1-carbon-01", "status": "superseded_by_new", "note": "n"}],
            )
        return ProviderResult(status="OK", verdict="approve", summary="ok", findings=[])

    db = str(tmp_path / "ledger.db")
    fake1 = _DelayFake(lambda mid, idx: 30.0 if (mid, idx) == ("claude-fable", 2) else 0.0, handler=handler)
    orch1 = _make_orch(tmp_path, monkeypatch, fake_provider=fake1)
    r1 = await orch1.submit_review(
        conversation_id="conv-r2", workspace_root=str(isolated_env), kind="plan",
        content=f"# Plan\n{q1}\n", wait_seconds=10,
    )
    rid = r1["review_id"]
    assert r1["status"] == "ACTIVE"
    await orch1.next_round(
        conversation_id="conv-r2", workspace_root=str(isolated_env), review_id=rid, expected_round=1,
        content=f"# Plan\n{q2}\n", dispositions=[{"finding_id": "R1-carbon-01", "status": "accepted"}],
        wait_seconds=0,
    )
    await _wait_member_status(db, rid, 2, "gemini-carbon", "OK")
    await orch1.shutdown()

    def handler2(mid: str, prompt: str, idx: int) -> ProviderResult:
        return ProviderResult(status="OK", verdict="approve", summary="ok", findings=[])

    fake2 = FakeProvider(handler=handler2)
    out = await _second_orch(tmp_path, fake2).next_round(
        conversation_id="conv-r2", workspace_root=str(isolated_env), review_id=rid,
        expected_round=2, retry_failed_only=True, wait_seconds=10,
    )
    assert [c["member_id"] for c in fake2.calls] == ["claude-fable"]
    with Ledger(db) as ledger:
        by_id = {f["finding_id"]: f for f in ledger.list_findings(rid)}
    assert by_id["R1-carbon-01"]["state"] == "superseded"
    assert by_id["R2-carbon-01"]["state"] == "open"
    assert [b["finding_id"] for b in out["open_blockers"]] == ["R2-carbon-01"]


async def test_persist_only_completion_moves_a_needs_retry_review_with_no_targets(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "gemini-carbon":
            return ProviderResult(status="ERROR", error_text="boom")
        return ProviderResult(status="OK", verdict="approve", summary="ok", findings=[])

    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    res = await orch.submit_review(
        conversation_id="conv-nr", workspace_root=str(isolated_env), kind="plan",
        content="# Plan\nNeeds retry.\n", wait_seconds=10,
    )
    rid = res["review_id"]
    assert res["status"] == "NEEDS_RETRY"
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        with ledger.transaction() as c:  # the failure turns out to be non-retryable
            c.execute(
                "UPDATE round_member_results SET status = 'CONFIG_ERROR' WHERE review_id = ? AND member_id = 'gemini-carbon'",
                (rid,),
            )
    out = await orch.next_round(
        conversation_id="conv-nr", workspace_root=str(isolated_env), review_id=rid,
        expected_round=1, retry_failed_only=True, wait_seconds=10,
    )
    assert len(fake.calls) == 2
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(rid)
    assert rev is not None and rev["status"] == "CONVERGED"
    assert out["status"] == "CONVERGED"


async def test_regular_retry_never_resets_an_already_persisted_members_findings(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote = "Log every request body."

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "gemini-carbon":
            info = dict(_blocker_finding(quote), severity="medium")
            return ProviderResult(status="OK", verdict="approve_with_notes", summary="s", findings=[info])
        if idx == 1:
            return ProviderResult(status="ERROR", error_text="boom")
        return ProviderResult(status="OK", verdict="approve", summary="ok", findings=[])

    db = str(tmp_path / "ledger.db")
    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    res = await orch.submit_review(
        conversation_id="conv-rs", workspace_root=str(isolated_env), kind="plan",
        content=f"# Plan\n{quote}\n", wait_seconds=10,
    )
    rid = res["review_id"]
    assert res["status"] == "NEEDS_RETRY"
    with Ledger(db) as ledger:
        with ledger.transaction() as c:  # the owner already handled it
            c.execute("UPDATE findings SET state = 'closed', closed_reason = 'owner' WHERE review_id = ?", (rid,))
    await orch.next_round(
        conversation_id="conv-rs", workspace_root=str(isolated_env), review_id=rid,
        expected_round=1, retry_failed_only=True, wait_seconds=10,
    )
    assert [c["member_id"] for c in fake.calls].count("gemini-carbon") == 1
    with Ledger(db) as ledger:
        rows = ledger.list_findings(rid)
    assert [(f["finding_id"], f["state"], f["closed_reason"]) for f in rows] == [("R1-carbon-01", "closed", "owner")]


# ---------------------------------------------------------------------------
# Plan §2.1: per-member circuit breaker
# ---------------------------------------------------------------------------


async def test_threshold_round_is_clamped_and_a_benched_member_is_never_spawned_again(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q1, q2 = "Ship without any backups.", "Ship with nightly backups."

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "claude-fable":
            return ProviderResult(status="ERROR", error_text="boom")
        if idx == 1:
            return ProviderResult(status="OK", verdict="revise", summary="s", findings=[_blocker_finding(q1)])
        return ProviderResult(
            status="OK", verdict="approve", summary="ok", findings=[],
            prior_finding_verdicts=[{"finding_id": "R1-carbon-01", "status": "resolved", "note": "n"}],
        )

    fake = FakeProvider(handler=handler)
    orch = _make_orch(
        tmp_path, monkeypatch, fake_provider=fake, extra_config={"loop_guards": {"min_successful_reviewers": 2}}
    )
    r1 = await orch.submit_review(
        conversation_id="conv-bt", workspace_root=str(isolated_env), kind="plan",
        content=f"# Plan\n{q1}\n", wait_seconds=10,
    )
    rid = r1["review_id"]
    assert r1["status"] == "NEEDS_RETRY"  # 1 OK < 2 and fable has one counted failure
    r1b = await orch.next_round(
        conversation_id="conv-bt", workspace_root=str(isolated_env), review_id=rid,
        expected_round=1, retry_failed_only=True, wait_seconds=10,
    )
    # The second failure benches fable, and that same round is clamped to effective_min_ok = 1.
    assert r1b["status"] == "ACTIVE"
    assert r1b["benched_members"] == [{"member_id": "claude-fable", "reason": "FAILURES"}]
    r2 = await orch.next_round(
        conversation_id="conv-bt", workspace_root=str(isolated_env), review_id=rid, expected_round=1,
        content=f"# Plan\n{q2}\n", dispositions=[{"finding_id": "R1-carbon-01", "status": "accepted"}],
        wait_seconds=10,
    )
    assert [c["member_id"] for c in fake.calls].count("claude-fable") == 2
    assert r2["status"] == "CONVERGED" and r2["partial_failure_requires_user_disclosure"] is True
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        row = {m["member_id"]: m for m in ledger.get_latest_member_results(rid, 2)}["claude-fable"]
        events = ledger.conn.execute(
            "SELECT action, reason, at_round FROM member_bench_events WHERE review_id = ?", (rid,)
        ).fetchall()
    assert row["status"] == "BENCHED" and float(row["duration_s"]) == 0.0
    assert [tuple(e) for e in events] == [("bench", "FAILURES", 1)]


async def test_second_failure_in_a_later_round_benches_without_needs_retry(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q1, q2 = "Ship without any backups.", "Ship with nightly backups."

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "claude-fable":
            return ProviderResult(status="ERROR", error_text="boom")
        if idx == 1:
            return ProviderResult(status="OK", verdict="revise", summary="s", findings=[_blocker_finding(q1)])
        return ProviderResult(
            status="OK", verdict="approve", summary="ok", findings=[],
            prior_finding_verdicts=[{"finding_id": "R1-carbon-01", "status": "resolved", "note": "n"}],
        )

    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    r1 = await orch.submit_review(
        conversation_id="conv-b2", workspace_root=str(isolated_env), kind="plan",
        content=f"# Plan\n{q1}\n", wait_seconds=10,
    )
    assert r1["status"] == "ACTIVE"
    r2 = await orch.next_round(
        conversation_id="conv-b2", workspace_root=str(isolated_env), review_id=r1["review_id"], expected_round=1,
        content=f"# Plan\n{q2}\n", dispositions=[{"finding_id": "R1-carbon-01", "status": "accepted"}],
        wait_seconds=10,
    )
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rnd = ledger.get_round(r1["review_id"], 2)
    assert rnd is not None and int(rnd["retry_count"]) == 0
    assert r2["status"] == "CONVERGED", "a member benched this round must not force NEEDS_RETRY"


async def test_always_timing_out_member_runs_at_most_the_bench_threshold(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = "Ship without any backups."

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "gemini-carbon":
            return ProviderResult(status="TIMEOUT", error_text="timed out", duration_s=5.0)
        return ProviderResult(status="OK", verdict="revise", summary="s", findings=[_blocker_finding(q)])

    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    res = await orch.submit_review(
        conversation_id="conv-at", workspace_root=str(isolated_env), kind="plan",
        content=f"# Plan\n{q}\n", wait_seconds=10,
    )
    rid = res["review_id"]
    # The caller keeps asking for timeout retries; the breaker caps the spend anyway.
    await orch.next_round(
        conversation_id="conv-at", workspace_root=str(isolated_env), review_id=rid,
        expected_round=1, retry_failed_only=True, include_timeouts=True, wait_seconds=10,
    )
    with pytest.raises(OrchestratorError):
        await orch.next_round(
            conversation_id="conv-at", workspace_root=str(isolated_env), review_id=rid,
            expected_round=1, retry_failed_only=True, include_timeouts=True, wait_seconds=10,
        )
    st = await orch.get_status(conversation_id="conv-at", workspace_root=str(isolated_env), review_id=rid, wait_seconds=0)
    for rnd in (1, 2):
        disps = [{"finding_id": b["finding_id"], "status": "rejected", "reason": "no"} for b in st["open_blockers"]]
        st = await orch.next_round(
            conversation_id="conv-at", workspace_root=str(isolated_env), review_id=rid, expected_round=rnd,
            content=f"# Plan\n{q}\nRound {rnd + 1}.\n", dispositions=disps, wait_seconds=10,
        )
        assert st["round"] == rnd + 1
    assert [c["member_id"] for c in fake.calls].count("gemini-carbon") == 2


# ---------------------------------------------------------------------------
# Plan §2.1: user-gated unbench, recovery targets, reopen
# ---------------------------------------------------------------------------


def _bench_fable_handler(quote: str, fable_ok_from: int):  # type: ignore[no-untyped-def]
    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "claude-fable":
            if idx >= fable_ok_from:
                return ProviderResult(status="OK", verdict="approve", summary="ok", findings=[])
            return ProviderResult(status="ERROR", error_text="boom")
        return ProviderResult(status="OK", verdict="revise", summary="s", findings=[_blocker_finding(quote)])
    return handler


async def _active_review_with_benched_fable(orch, ws: Path, conv: str, quote: str) -> str:  # type: ignore[no-untyped-def]
    r1 = await orch.submit_review(conversation_id=conv, workspace_root=str(ws), kind="plan",
                                  content=f"# Plan\n{quote}\n", wait_seconds=10)
    assert r1["status"] == "ACTIVE"
    r = await orch.next_round(conversation_id=conv, workspace_root=str(ws), review_id=r1["review_id"],
                              expected_round=1, retry_failed_only=True, wait_seconds=10)
    assert r["benched_members"] == [{"member_id": "claude-fable", "reason": "FAILURES"}]
    return r1["review_id"]


async def test_unbench_needs_approval_and_grants_one_uncharged_attempt(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = "Ship without any backups."
    fake = FakeProvider(handler=_bench_fable_handler(q, fable_ok_from=3))
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    rid = await _active_review_with_benched_fable(orch, isolated_env, "conv-ub", q)
    with pytest.raises(OrchestratorError) as ei:
        await orch.next_round(conversation_id="conv-ub", workspace_root=str(isolated_env), review_id=rid,
                              expected_round=1, retry_failed_only=True, unbench=["claude-fable"], wait_seconds=10)
    assert ei.value.code == "USER_APPROVAL_REQUIRED"
    with pytest.raises(OrchestratorError) as ei2:
        await orch.next_round(conversation_id="conv-ub", workspace_root=str(isolated_env), review_id=rid,
                              expected_round=1, retry_failed_only=True, unbench=["nobody"], unbench_approved=True)
    assert ei2.value.code == "INVALID_INPUT"
    out = await orch.next_round(conversation_id="conv-ub", workspace_root=str(isolated_env), review_id=rid,
                                expected_round=1, retry_failed_only=True, unbench=["claude-fable"],
                                unbench_approved=True, wait_seconds=10)
    assert [c["member_id"] for c in fake.calls].count("claude-fable") == 3
    assert "benched_members" not in out
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rnd = ledger.get_round(rid, 1)
        actions = [r[0] for r in ledger.conn.execute(
            "SELECT action FROM member_bench_events WHERE review_id = ? ORDER BY id", (rid,))]
    assert rnd is not None and int(rnd["retry_count"]) == 1, "a recovery attempt must not charge the regular retry"
    assert actions == ["bench", "unbench"]


async def test_unbenched_member_that_fails_again_is_rebenched_and_not_rerun(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = "Ship without any backups."
    fake = FakeProvider(handler=_bench_fable_handler(q, fable_ok_from=99))
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    rid = await _active_review_with_benched_fable(orch, isolated_env, "conv-ub2", q)
    out = await orch.next_round(conversation_id="conv-ub2", workspace_root=str(isolated_env), review_id=rid,
                                expected_round=1, retry_failed_only=True, unbench=["claude-fable"],
                                unbench_approved=True, wait_seconds=10)
    assert out["benched_members"] == [{"member_id": "claude-fable", "reason": "FAILURES"}]
    with pytest.raises(OrchestratorError):
        await orch.next_round(conversation_id="conv-ub2", workspace_root=str(isolated_env), review_id=rid,
                              expected_round=1, retry_failed_only=True, wait_seconds=10)
    assert [c["member_id"] for c in fake.calls].count("claude-fable") == 3


async def test_recovery_target_drops_cap_exhausted_regular_targets(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = "Ship without any backups."
    fake = FakeProvider(handler=_bench_fable_handler(q, fable_ok_from=3))
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    rid = await _active_review_with_benched_fable(orch, isolated_env, "conv-ub3", q)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        with ledger.transaction() as c:  # gemini now has a regular failure but the round's retry is spent
            c.execute("UPDATE round_member_results SET status = 'ERROR' WHERE review_id = ? AND member_id = 'gemini-carbon'", (rid,))
    await orch.next_round(conversation_id="conv-ub3", workspace_root=str(isolated_env), review_id=rid,
                          expected_round=1, retry_failed_only=True, unbench=["claude-fable"],
                          unbench_approved=True, wait_seconds=10)
    assert [c["member_id"] for c in fake.calls] == ["gemini-carbon", "claude-fable", "claude-fable", "claude-fable"]


def _single_member_cfg() -> dict:
    return {"members": [
        {"id": "gemini-carbon", "backend": "fake", "enabled": True},
        {"id": "claude-fable", "backend": "fake", "enabled": False}, {"id": "claude-opus", "enabled": False},
    ]}


async def _unavailable_review(orch, ws: Path, conv: str) -> str:  # type: ignore[no-untyped-def]
    r1 = await orch.submit_review(conversation_id=conv, workspace_root=str(ws), kind="plan",
                                  content="# Plan\nAll members fail.\n", wait_seconds=10)
    assert r1["status"] == "NEEDS_RETRY"
    r = await orch.next_round(conversation_id=conv, workspace_root=str(ws), review_id=r1["review_id"],
                              expected_round=1, retry_failed_only=True, wait_seconds=10)
    assert r["status"] == "REVIEW_UNAVAILABLE"
    return r1["review_id"]


async def test_doctor_unbench_then_retry_reopens_an_unavailable_review(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from high_council.server.doctor import main as doctor_main

    healthy = {"on": False}

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if healthy["on"]:
            return ProviderResult(status="OK", verdict="approve", summary="ok", findings=[])
        return ProviderResult(status="ERROR", error_text="boom")

    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=_single_member_cfg())
    rid = await _unavailable_review(orch, isolated_env, "conv-dr")
    with pytest.raises(OrchestratorError) as ei:
        await orch.next_round(conversation_id="conv-dr", workspace_root=str(isolated_env), review_id=rid,
                              expected_round=1, retry_failed_only=True, wait_seconds=10)
    assert ei.value.code == "RETRY_EXHAUSTED"
    assert doctor_main(["doctor", "--unbench", rid, "gemini-carbon", "--workspace", str(isolated_env)]) == 0
    healthy["on"] = True
    out = await orch.next_round(conversation_id="conv-dr", workspace_root=str(isolated_env), review_id=rid,
                                expected_round=1, retry_failed_only=True, wait_seconds=10)
    assert out["status"] == "CONVERGED"
    assert len(fake.calls) == 3


async def test_reopen_refuses_when_another_review_is_active_for_the_key(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProvider(handler=lambda mid, prompt, idx: ProviderResult(status="ERROR", error_text="boom"))
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=_single_member_cfg())
    rid = await _unavailable_review(orch, isolated_env, "conv-ra")
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(rid)
        assert rev is not None
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO reviews (review_id, conversation_id, canonical_plan_key, workspace_root, kind, status,
                    round, plan_hash, roster_snapshot_json, loop_guards_snapshot_json, created_at, updated_at)
                VALUES ('hc-other', ?, ?, ?, 'plan', 'ACTIVE', 1, 'h', '[]', '{}', 1.0, 1.0)
                """,
                (rev["conversation_id"], rev["canonical_plan_key"], rev["workspace_root"]),
            )
    with pytest.raises(OrchestratorError) as ei:
        await orch.next_round(conversation_id="conv-ra", workspace_root=str(isolated_env), review_id=rid,
                              expected_round=1, retry_failed_only=True, unbench=["gemini-carbon"],
                              unbench_approved=True, wait_seconds=10)
    assert ei.value.code == "ACTIVE_REVIEW_EXISTS"
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev2 = ledger.get_review(rid)
    assert rev2 is not None and rev2["status"] == "REVIEW_UNAVAILABLE"
    assert len(fake.calls) == 2


# ---------------------------------------------------------------------------
# Plan §2.1: canary clearing, canary contention, cross-review probation
# ---------------------------------------------------------------------------

from high_council.server.providers.base import CanaryOutcome  # noqa: E402


class _CountingCanaryFake(FakeProvider):
    def __init__(self, **kw: object) -> None:
        super().__init__(**kw)  # type: ignore[arg-type]
        self.canary_runs = 0

    async def run_canary(self, *, cfg, timeout_seconds: int = 90):  # type: ignore[no-untyped-def]
        self.canary_runs += 1
        return self.canary_outcome


async def test_canary_pass_is_recorded_where_failures_cannot_overwrite_it(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProvider()
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=_single_member_cfg())
    await orch.submit_review(conversation_id="conv-cp", workspace_root=str(isolated_env), kind="plan",
                             content="# Plan\nCanary pass.\n", wait_seconds=10)
    key = fake.canary_cache_info(str(isolated_env), {})[0]
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        row = ledger.conn.execute("SELECT last_passed_at FROM canary_passes WHERE cache_key = ?", (key,)).fetchone()
    assert row is not None and float(row[0]) > 0


async def test_canary_cleared_member_is_a_recovery_target_and_reopens_the_review(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _CountingCanaryFake(canary_outcome=CanaryOutcome(outcome="CANARY_FAILED", details="leak"))
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=_single_member_cfg())
    r1 = await orch.submit_review(conversation_id="conv-cc", workspace_root=str(isolated_env), kind="plan",
                                  content="# Plan\nCanary fails.\n", wait_seconds=10)
    rid = r1["review_id"]
    assert r1["status"] == "REVIEW_UNAVAILABLE" and fake.calls == []
    # A pass on some other cache key clears nothing.
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        with ledger.transaction() as c:
            c.execute("INSERT INTO canary_passes (cache_key, last_passed_at) VALUES ('other-key', ?)", (time.time(),))
    with pytest.raises(OrchestratorError) as ei:
        await orch.next_round(conversation_id="conv-cc", workspace_root=str(isolated_env), review_id=rid,
                              expected_round=1, retry_failed_only=True, wait_seconds=10)
    assert ei.value.code == "RETRY_EXHAUSTED"
    # The member's own canary passes later (for example via `high-council doctor`).
    fake.canary_outcome = CanaryOutcome(outcome="PASSED", details="ok", denied_vectors=6)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        ok, _ = await orch.ensure_provider_canary(fake, workspace_root=str(isolated_env), cfg={}, ledger=ledger, force_run=True)
    assert ok
    out = await orch.next_round(conversation_id="conv-cc", workspace_root=str(isolated_env), review_id=rid,
                                expected_round=1, retry_failed_only=True, wait_seconds=10)
    assert out["status"] == "CONVERGED"
    assert [c["member_id"] for c in fake.calls] == ["gemini-carbon"]


def _foreign_canary_row(db: str) -> None:
    me = os.getpid()
    with Ledger(db) as ledger:
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO running_canaries (backend, cache_key, owner_instance_id, owner_pid, owner_proc_start_time, started_at)
                VALUES ('fake', 'k', 'other-server', ?, ?, ?)
                """,
                (me, get_proc_start_time(me) or "", time.time()),
            )


async def test_cross_server_canary_contention_waits_for_the_other_servers_pass(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "ledger.db")
    fake = _CountingCanaryFake()
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=_single_member_cfg())
    Ledger(db).close()
    _foreign_canary_row(db)
    res = await orch.submit_review(conversation_id="conv-ct", workspace_root=str(isolated_env), kind="plan",
                                   content="# Plan\nContention.\n", wait_seconds=0)
    await asyncio.sleep(0.5)
    assert fake.calls == [] and fake.canary_runs == 0
    key = fake.canary_cache_info(str(isolated_env), {})[0]
    with Ledger(db) as ledger:  # the other server's canary passes
        ledger.put_canary_state(key, "fake", fake.cli_version, True)
    out = await orch._wait_for_task(res["review_id"], 15) or None
    with Ledger(db) as ledger:
        rev = ledger.get_review(res["review_id"])
    assert rev is not None and rev["status"] == "CONVERGED"
    assert fake.canary_runs == 0 and len(fake.calls) == 1
    assert out is None


async def test_cross_server_canary_contention_yields_busy_never_canary_failed(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import high_council.server.orchestrator as orch_mod

    monkeypatch.setattr(orch_mod, "CANARY_CONTENTION_WAIT_S", 0.5)
    db = str(tmp_path / "ledger.db")
    fake = _CountingCanaryFake()
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=_single_member_cfg())
    Ledger(db).close()
    _foreign_canary_row(db)
    res = await orch.submit_review(conversation_id="conv-cb", workspace_root=str(isolated_env), kind="plan",
                                   content="# Plan\nContention timeout.\n", wait_seconds=10)
    with Ledger(db) as ledger:
        row = {m["member_id"]: m for m in ledger.get_latest_member_results(res["review_id"], 1)}["gemini-carbon"]
    assert row["status"] == "BUSY"
    assert fake.canary_runs == 0 and fake.calls == []


async def test_a_member_failing_across_reviews_starts_the_next_review_on_probation(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProvider(handler=lambda mid, prompt, idx: ProviderResult(status="ERROR", error_text="boom"))
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=_single_member_cfg())
    r1 = await orch.submit_review(conversation_id="conv-pb1", workspace_root=str(isolated_env), kind="plan",
                                  content="# Plan\nFirst.\n", wait_seconds=10)
    await orch.next_round(conversation_id="conv-pb1", workspace_root=str(isolated_env), review_id=r1["review_id"],
                          expected_round=1, retry_failed_only=True, wait_seconds=10)
    r2 = await orch.submit_review(conversation_id="conv-pb2", workspace_root=str(isolated_env), kind="plan",
                                  content="# Plan\nSecond.\n", wait_seconds=10)
    assert r2["status"] == "NEEDS_RETRY"  # 2 + 1 = 3 failures in a row, but this review started clean
    await orch.next_round(conversation_id="conv-pb2", workspace_root=str(isolated_env), review_id=r2["review_id"],
                          expected_round=1, retry_failed_only=True, wait_seconds=10)
    calls_before = len(fake.calls)
    r3 = await orch.submit_review(conversation_id="conv-pb3", workspace_root=str(isolated_env), kind="plan",
                                  content="# Plan\nThird.\n", wait_seconds=10)
    assert len(fake.calls) == calls_before + 1
    assert r3["status"] == "REVIEW_UNAVAILABLE"
    assert r3["benched_members"] == [{"member_id": "gemini-carbon", "reason": "PROBATION"}]


# ---------------------------------------------------------------------------
# Plan §2.3: quota cooldown that does not freeze reviews
# ---------------------------------------------------------------------------


def _quota_handler(quote: str, state: dict):  # type: ignore[no-untyped-def]
    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "gemini-carbon":
            if state.get("healthy"):
                return ProviderResult(status="OK", verdict="approve", summary="ok", findings=[])
            return ProviderResult(status="RATE_LIMITED", error_text=state.get("msg", "Quota exhausted. Resets in 3h"),
                                  retry_after_s=state.get("ra", 3 * 3600.0))
        return ProviderResult(status="OK", verdict="revise", summary="s", findings=[_blocker_finding(quote)])
    return handler


async def test_long_quota_reset_cools_the_member_and_the_review_continues(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from high_council.server.doctor import main as doctor_main

    q = "Ship without any backups."
    state: dict = {}
    db = str(tmp_path / "ledger.db")
    fake = FakeProvider(handler=_quota_handler(q, state))
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    t0 = time.time()
    r1 = await orch.submit_review(conversation_id="conv-cool", workspace_root=str(isolated_env), kind="plan",
                                  content=f"# Plan\n{q}\n", wait_seconds=10)
    assert r1["status"] == "ACTIVE", "a cooling member must not hold the review in NEEDS_RETRY"
    assert [m["member_id"] for m in r1["cooling_members"]] == ["gemini-carbon"]
    with Ledger(db) as ledger:
        row = {m["member_id"]: m for m in ledger.get_latest_member_results(r1["review_id"], 1)}["gemini-carbon"]
        cd = ledger.conn.execute("SELECT member_id, until_ts FROM member_cooldowns").fetchall()
    assert row["status"] == "COOLING"
    assert len(cd) == 1 and cd[0][0] == "gemini-carbon" and abs(float(cd[0][1]) - (t0 + 3 * 3600)) < 60

    # A new review while the quota is still cooling never spawns the member.
    r2 = await orch.submit_review(conversation_id="conv-cool2", workspace_root=str(isolated_env), kind="plan",
                                  content=f"# Plan\n{q}\nAgain.\n", wait_seconds=10)
    assert [c["member_id"] for c in fake.calls].count("gemini-carbon") == 1
    with Ledger(db) as ledger:
        row2 = {m["member_id"]: m for m in ledger.get_latest_member_results(r2["review_id"], 1)}["gemini-carbon"]
    assert row2["status"] == "COOLING" and float(row2["duration_s"]) == 0.0

    # Clearing the cooldown makes the member a recovery target, charged to no retry budget.
    assert doctor_main(["doctor", "--clear-cooldown", "gemini-carbon", "--workspace", str(isolated_env)]) == 0
    state["healthy"] = True
    out = await orch.next_round(conversation_id="conv-cool2", workspace_root=str(isolated_env),
                                review_id=r2["review_id"], expected_round=1, retry_failed_only=True, wait_seconds=10)
    assert [c["member_id"] for c in fake.calls].count("gemini-carbon") == 2
    assert "cooling_members" not in out
    with Ledger(db) as ledger:
        rnd = ledger.get_round(r2["review_id"], 1)
        guard = ledger.conn.execute("SELECT probation_cleared_at FROM member_guard_state").fetchall()
    assert rnd is not None and int(rnd["retry_count"]) == 0
    assert len(guard) == 1 and guard[0][0] is not None


async def test_short_quota_reset_stays_rate_limited_and_long_ones_clamp_to_a_day(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = "Ship without any backups."
    state: dict = {"msg": "rate limit, retry-after: 60", "ra": 60.0}
    db = str(tmp_path / "ledger.db")
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(handler=_quota_handler(q, state)))
    r1 = await orch.submit_review(conversation_id="conv-sh", workspace_root=str(isolated_env), kind="plan",
                                  content=f"# Plan\n{q}\n", wait_seconds=10)
    with Ledger(db) as ledger:
        row = {m["member_id"]: m for m in ledger.get_latest_member_results(r1["review_id"], 1)}["gemini-carbon"]
        assert row["status"] == "RATE_LIMITED"
        assert ledger.conn.execute("SELECT COUNT(*) FROM member_cooldowns").fetchone()[0] == 0
    state.update(msg="Quota exhausted. Resets in 100h", ra=None)
    t0 = time.time()
    await orch.submit_review(conversation_id="conv-sh2", workspace_root=str(isolated_env), kind="plan",
                             content=f"# Plan\n{q}\nTwo.\n", wait_seconds=10)
    with Ledger(db) as ledger:
        until = float(ledger.conn.execute("SELECT until_ts FROM member_cooldowns").fetchone()[0])
    assert until <= t0 + 24 * 3600 + 5


async def test_canary_quota_error_cools_instead_of_counting_as_canary_failed(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeProvider(canary_outcome=CanaryOutcome(outcome="CANARY_FAILED", details="429 quota exhausted. Resets in 2h"))
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=_single_member_cfg())
    r1 = await orch.submit_review(conversation_id="conv-cq", workspace_root=str(isolated_env), kind="plan",
                                  content="# Plan\nCanary quota.\n", wait_seconds=10)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        row = {m["member_id"]: m for m in ledger.get_latest_member_results(r1["review_id"], 1)}["gemini-carbon"]
    assert row["status"] == "COOLING"
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Plan §2.4: wasted-time budget as a hard cap
# ---------------------------------------------------------------------------


class _TimeoutRecordingFake(FakeProvider):
    def __init__(self, **kw: object) -> None:
        super().__init__(**kw)  # type: ignore[arg-type]
        self.timeouts: list[tuple[str, int]] = []

    async def run_review(self, *, member, timeout_seconds, **kw):  # type: ignore[no-untyped-def]
        self.timeouts.append((str(member["id"]), int(timeout_seconds)))
        return await super().run_review(member=member, timeout_seconds=timeout_seconds, **kw)


async def test_one_full_timeout_benches_on_budget_and_clamps_min_ok_in_round_one(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = "Ship without any backups."

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "claude-fable":
            return ProviderResult(status="TIMEOUT", error_text="timed out", duration_s=1200.0)
        return ProviderResult(status="OK", verdict="revise", summary="s", findings=[_blocker_finding(q)])

    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(handler=handler), extra_config={
        "members": [{"id": "gemini-carbon", "backend": "fake"},
                    {"id": "claude-fable", "backend": "fake", "timeout_seconds": 1200, "enabled": True}, {"id": "claude-opus", "enabled": False}],
        "loop_guards": {"min_successful_reviewers": 2, "max_member_wasted_seconds_per_review": 1800},
    })
    r1 = await orch.submit_review(conversation_id="conv-bud", workspace_root=str(isolated_env), kind="plan",
                                  content=f"# Plan\n{q}\n", wait_seconds=10)
    assert r1["status"] == "ACTIVE"
    assert r1["benched_members"] == [{"member_id": "claude-fable", "reason": "BUDGET"}]


async def test_budget_remainder_shortens_the_next_attempts_timeout(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    q = "Ship without any backups."

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "gemini-carbon":
            return ProviderResult(status="TIMEOUT", error_text="timed out", duration_s=1000.0)
        return ProviderResult(status="OK", verdict="revise", summary="s", findings=[_blocker_finding(q)])

    fake = _TimeoutRecordingFake(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config={
        "members": [{"id": "gemini-carbon", "backend": "fake", "timeout_seconds": 1000},
                    {"id": "claude-fable", "backend": "fake", "enabled": True}, {"id": "claude-opus", "enabled": False}],
    })
    r1 = await orch.submit_review(conversation_id="conv-short", workspace_root=str(isolated_env), kind="plan",
                                  content=f"# Plan\n{q}\n", wait_seconds=10)
    await orch.next_round(conversation_id="conv-short", workspace_root=str(isolated_env), review_id=r1["review_id"],
                          expected_round=1, retry_failed_only=True, include_timeouts=True, wait_seconds=10)
    assert [t for m, t in fake.timeouts if m == "gemini-carbon"] == [1000, 800]
    gem_prompts = [c["prompt"] for c in fake.calls if c["member_id"] == "gemini-carbon"]
    assert "800" in gem_prompts[1]


async def test_interrupting_a_live_reviewer_charges_its_heartbeat_time(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "ledger.db")
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    now = time.time()
    with Ledger(db) as ledger:
        _insert_running_review(ledger, "hc-chg", "conv-chg", str(isolated_env), updated_at=now)
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO running_jobs (review_id, round, member_id, owner_instance_id, owner_pid, owner_proc_start_time,
                    pid, pgid, proc_start_time, started_at, heartbeat_at)
                VALUES ('hc-chg', 1, 'gemini-carbon', 'x', 1, 's', 4242, 4242, 's', ?, ?)
                """,
                (now - 100.0, now - 10.0),
            )
            orch._interrupt_round_tx(c, "hc-chg", 1, "test", now)
        row = ledger.get_latest_member_results("hc-chg", 1)[0]
    assert row["status"] == "INTERRUPTED" and abs(float(row["duration_s"]) - 90.0) < 0.5


# ---------------------------------------------------------------------------
# Plan §2.5: concurrency caps
# ---------------------------------------------------------------------------


def _foreign_live_review(db: str, ws: str, rid: str, members: list[str]) -> list[subprocess.Popen]:
    now = time.time()
    me = os.getpid()
    procs = []
    with Ledger(db) as ledger:
        ledger.upsert_conversation("conv-foreign", workspace_root=ws, now=now)
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO reviews (review_id, conversation_id, canonical_plan_key, workspace_root, kind, status,
                    round, plan_hash, roster_snapshot_json, loop_guards_snapshot_json, created_at, updated_at)
                VALUES (?, 'conv-foreign', ?, ?, 'plan', 'RUNNING', 1, 'h', ?, '{}', ?, ?)
                """,
                (rid, f"inline:{rid}", ws, json.dumps([{"id": m, "backend": "fake"} for m in members]), now, now),
            )
            c.execute(
                "INSERT INTO review_rounds (review_id, round, plan_hash, plan_text, status, created_at) VALUES (?, 1, 'h', 'b', 'RUNNING', ?)",
                (rid, now),
            )
        for m in members:
            p = subprocess.Popen(["sleep", "30"], start_new_session=True)
            procs.append(p)
            ledger.register_running_job(
                review_id=rid, round_num=1, member_id=m, owner_instance_id="other-live-instance", owner_pid=me,
                owner_proc_start_time=get_proc_start_time(me) or "", pid=p.pid, pgid=p.pid,
                proc_start_time=get_proc_start_time(p.pid) or "", now=now,
            )
    return procs


async def test_backend_cap_refuses_a_third_live_reviewer_on_one_backend(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "ledger.db")
    fake = FakeProvider()
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=_single_member_cfg())
    procs = _foreign_live_review(db, str(isolated_env), "hc-full", ["x1", "x2"])
    try:
        res = await orch.submit_review(conversation_id="conv-cap", workspace_root=str(isolated_env), kind="plan",
                                       content="# Plan\nBackend full.\n", wait_seconds=10)
        with Ledger(db) as ledger:
            row = ledger.get_latest_member_results(res["review_id"], 1)[0]
        assert row["status"] == "BUSY" and "max_live_reviewers_per_backend" in row["error_text"]
        assert fake.calls == []
        assert all(p.poll() is None for p in procs)
    finally:
        for p in procs:
            p.kill()
            p.wait()


async def test_per_member_cap_is_configurable(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "ledger.db")
    fake = FakeProvider()
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=dict(
        _single_member_cfg(), loop_guards={"max_live_reviewers_per_member": 2, "max_live_reviewers_per_backend": 3}))
    procs = _foreign_live_review(db, str(isolated_env), "hc-one", ["gemini-carbon"])
    try:
        await orch.submit_review(conversation_id="conv-pm", workspace_root=str(isolated_env), kind="plan",
                                 content="# Plan\nTwo per member.\n", wait_seconds=10)
        assert [c["member_id"] for c in fake.calls] == ["gemini-carbon"]
    finally:
        for p in procs:
            p.kill()
            p.wait()


async def test_live_canary_counts_against_the_backend_cap(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "ledger.db")
    fake = FakeProvider()
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake, extra_config=_single_member_cfg())
    procs = _foreign_live_review(db, str(isolated_env), "hc-half", ["x1"])
    try:
        key = fake.canary_cache_info(str(isolated_env), {})[0]
        with Ledger(db) as ledger:
            ledger.put_canary_state(key, "fake", fake.cli_version, True)  # no canary needed for us
        _foreign_canary_row(db)
        res = await orch.submit_review(conversation_id="conv-cn", workspace_root=str(isolated_env), kind="plan",
                                       content="# Plan\nCanary plus one.\n", wait_seconds=10)
        with Ledger(db) as ledger:
            row = ledger.get_latest_member_results(res["review_id"], 1)[0]
        assert row["status"] == "BUSY" and fake.calls == []
    finally:
        for p in procs:
            p.kill()
            p.wait()


async def test_busy_retry_against_the_same_live_blocker_is_not_charged(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "ledger.db")
    fake = FakeProvider()
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=fake)
    procs = _foreign_live_review(db, str(isolated_env), "hc-blk", ["gemini-carbon"])
    try:
        res = await orch.submit_review(conversation_id="conv-blk", workspace_root=str(isolated_env), kind="plan",
                                       content="# Plan\nSame blocker.\n", wait_seconds=10)
        rid = res["review_id"]
        assert res["status"] == "NEEDS_RETRY"
        for _ in range(2):
            with Ledger(db) as ledger:
                with ledger.transaction() as c:
                    c.execute("UPDATE review_rounds SET retry_after_at = NULL WHERE review_id = ?", (rid,))
            out = await orch.next_round(conversation_id="conv-blk", workspace_root=str(isolated_env), review_id=rid,
                                        expected_round=1, retry_failed_only=True, wait_seconds=10)
            assert out["status"] == "NEEDS_RETRY"
        with Ledger(db) as ledger:
            rnd = ledger.get_round(rid, 1)
        assert rnd is not None and int(rnd["rate_limit_retries"]) == 0
        assert [c["member_id"] for c in fake.calls] == ["claude-fable"]
    finally:
        for p in procs:
            p.kill()
            p.wait()


# ---------------------------------------------------------------------------
# Plan §2.6: observability
# ---------------------------------------------------------------------------


def test_reviewer_events_log_is_private_and_rolls_over(isolated_env: Path) -> None:
    from high_council.core.config import get_config_home
    from high_council.server.events_log import EVENTS_LOG_MAX_BYTES, log_reviewer_event

    log_reviewer_event("kill", review_id="hc-1", pid=42)
    path = get_config_home() / "reviewer-events.log"
    assert (path.stat().st_mode & 0o777) == 0o600
    line = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert line["event"] == "kill" and line["review_id"] == "hc-1" and line["pid"] == 42 and line["ts"] > 0
    path.write_bytes(b"x" * (EVENTS_LOG_MAX_BYTES + 1))
    log_reviewer_event("kill", review_id="hc-2", pid=43)
    assert (path.parent / "reviewer-events.log.1").stat().st_size > EVENTS_LOG_MAX_BYTES
    assert path.stat().st_size < 1000


async def test_status_lists_live_jobs(isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = str(tmp_path / "ledger.db")
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(delay_seconds=2.0))
    res = await orch.submit_review(conversation_id="conv-lj", workspace_root=str(isolated_env), kind="plan",
                                   content="# Plan\nLive jobs.\n", wait_seconds=0)
    await asyncio.sleep(0.3)
    st = await orch.get_status(conversation_id="conv-lj", workspace_root=str(isolated_env),
                               review_id=res["review_id"], wait_seconds=0)
    assert st["status"] == "RUNNING"
    assert sorted(j["member_id"] for j in st["live_jobs"]) == ["claude-fable", "gemini-carbon"]
    assert all({"pid", "age_s", "round"} <= set(j) for j in st["live_jobs"])
    await orch._wait_for_task(res["review_id"], 10)
    with Ledger(db) as ledger:
        assert ledger.list_running_jobs() == []


def test_doctor_jobs_and_kill_stop_a_foreign_review_without_a_canary(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from high_council.core.config import get_config_home
    from high_council.server.doctor import main as doctor_main

    db = str(tmp_path / "ledger.db")
    _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    Ledger(db).close()
    procs = _foreign_live_review(db, str(isolated_env), "hc-kill", ["gemini-carbon"])
    try:
        with Ledger(db) as ledger:
            with ledger.transaction() as c:
                c.execute(
                    "INSERT INTO round_member_results (review_id, round, member_id, attempt, status, created_at) VALUES ('hc-kill', 1, 'gemini-carbon', 1, 'RUNNING', ?)",
                    (time.time(),),
                )
        assert doctor_main(["doctor", "--jobs", "--workspace", str(isolated_env)]) == 0
        out = capsys.readouterr().out
        assert "hc-kill" in out and "gemini-carbon" in out and str(procs[0].pid) in out
        assert doctor_main(["doctor", "--kill", "hc-kill", "--workspace", str(isolated_env)]) == 0
        procs[0].wait(timeout=10)
        with Ledger(db) as ledger:
            rev = ledger.get_review("hc-kill")
            rnd = ledger.get_round("hc-kill", 1)
            rows = ledger.get_latest_member_results("hc-kill", 1)
            assert ledger.list_running_jobs() == []
        assert rev is not None and rev["status"] == "CANCELLED"
        assert rnd is not None and rnd["status"] == "INTERRUPTED"
        assert rows[0]["status"] == "INTERRUPTED"
        log = (get_config_home() / "reviewer-events.log").read_text(encoding="utf-8")
        assert "hc-kill" in log
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait()


async def test_round_persist_rechecks_cancel_inside_its_final_transaction(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = str(tmp_path / "ledger.db")
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    real_cost = orch._cumulative_cost_usd
    rid_box: dict[str, str] = {}

    def cancel_then_cost(ledger, review_id):  # type: ignore[no-untyped-def]
        if "rid" in rid_box:
            return real_cost(ledger, review_id)
        # A cancel from another server lands between the persist's first checks and its last write.
        with Ledger(db) as other:
            with other.transaction() as c:
                c.execute("UPDATE reviews SET status = 'CANCELLED' WHERE review_id = ?", (review_id,))
                c.execute("UPDATE review_rounds SET status = 'INTERRUPTED' WHERE review_id = ?", (review_id,))
        rid_box["rid"] = review_id
        return real_cost(ledger, review_id)

    monkeypatch.setattr(orch, "_cumulative_cost_usd", cancel_then_cost)
    await orch.submit_review(conversation_id="conv-pt", workspace_root=str(isolated_env), kind="plan",
                             content="# Plan\nCancel mid persist.\n", wait_seconds=10)
    with Ledger(db) as ledger:
        rev = ledger.get_review(rid_box["rid"])
        rnd = ledger.get_round(rid_box["rid"], 1)
    assert rev is not None and rev["status"] == "CANCELLED"
    assert rnd is not None and rnd["status"] == "INTERRUPTED", "persist overwrote a cancelled round"


async def test_shutdown_fallback_interrupts_and_releases_a_round_in_one_transaction(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Plan §2.8: the fallback must never commit "INTERRUPTED but still held by this owner".
    db = str(tmp_path / "ledger.db")
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider())
    now = time.time()
    with Ledger(db) as ledger:
        _insert_running_review(ledger, "hc-sdf", "conv-sdf", str(isolated_env), updated_at=now)
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO running_jobs (review_id, round, member_id, owner_instance_id, owner_pid, owner_proc_start_time,
                    pid, pgid, proc_start_time, started_at, heartbeat_at)
                VALUES ('hc-sdf', 1, 'gemini-carbon', ?, 1, 's', 0, 0, 's', ?, ?)
                """,
                (orch.server_instance_id, now, now),
            )

    def boom(self: Ledger, *a: object, **k: object) -> None:
        raise OSError("disk I/O error")

    monkeypatch.setattr(Ledger, "delete_running_job", boom)
    await orch.shutdown()

    with Ledger(db) as ledger:
        rnd = ledger.get_round("hc-sdf", 1)
        jobs = ledger.list_running_jobs()
    assert rnd is not None
    assert rnd["status"] == "INTERRUPTED" and jobs == [], (rnd["status"], jobs)


async def test_a_null_backend_cap_means_the_default_not_a_crash(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Plan §2.9: a missing or null loop_guards key uses its default.
    orch = _make_orch(
        tmp_path, monkeypatch, fake_provider=FakeProvider(),
        extra_config={"loop_guards": {"max_live_reviewers_per_backend": None, "max_live_reviewers_per_member": None}},
    )
    res = await orch.submit_review(
        conversation_id="conv-nullcap", workspace_root=str(isolated_env), kind="plan",
        content="# Plan\nNull caps.\n", wait_seconds=10,
    )
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rows = ledger.get_latest_member_results(res["review_id"], 1)
    assert {r["status"] for r in rows} == {"OK"}, [(r["member_id"], r["status"], r["error_text"]) for r in rows]


async def test_doctor_unbench_uses_the_same_bench_predicate_as_the_server(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Final review I2: a BUDGET bench (one 1200 s timeout against an 1800 s budget) must be
    # visible to doctor --unbench, which USER_APPROVAL_REQUIRED points the user at.
    from high_council.server.doctor import main as doctor_main

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if mid == "claude-fable":
            return ProviderResult(status="TIMEOUT", error_text="timed out", duration_s=1200.0)
        return ProviderResult(status="OK", verdict="approve", summary="s", findings=[])

    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(handler=handler), extra_config={
        "members": [{"id": "gemini-carbon", "backend": "fake"},
                    {"id": "claude-fable", "backend": "fake", "timeout_seconds": 1200, "enabled": True}, {"id": "claude-opus", "enabled": False}],
        "loop_guards": {"min_successful_reviewers": 2, "max_member_wasted_seconds_per_review": 1800},
    })
    r1 = await orch.submit_review(conversation_id="conv-dub", workspace_root=str(isolated_env), kind="plan",
                                  content="# Plan\nShip without any backups.\n", wait_seconds=10)
    assert r1["benched_members"] == [{"member_id": "claude-fable", "reason": "BUDGET"}]
    rc = doctor_main(["doctor", "--unbench", r1["review_id"], "claude-fable", "--workspace", str(isolated_env)])
    assert rc == 0


async def test_kills_from_cancel_and_the_sweep_run_off_the_event_loop_thread(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Final review I4 / plan §2.8: each kill may wait REVIEWER_KILL_GRACE_S; never on the loop.
    import threading

    import high_council.server.orchestrator as orch_mod

    on_loop: list[bool] = []
    real_kill = orch_mod.safe_killpg

    def spy(*a, **k):  # type: ignore[no-untyped-def]
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real_kill(*a, **k)

    monkeypatch.setattr(orch_mod, "safe_killpg", spy)
    db = str(tmp_path / "ledger.db")
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(delay_seconds=30))
    res = await orch.submit_review(conversation_id="conv-kl", workspace_root=str(isolated_env), kind="plan",
                                   content="# Plan\nKill me.\n", wait_seconds=0)
    await asyncio.sleep(0.2)
    await orch.cancel_review(conversation_id="conv-kl", workspace_root=str(isolated_env), review_id=res["review_id"])
    now = time.time()
    with Ledger(db) as ledger:
        _insert_running_review(ledger, "hc-swp", "conv-swp", str(isolated_env), updated_at=now)
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO running_jobs (review_id, round, member_id, owner_instance_id, owner_pid, owner_proc_start_time,
                    pid, pgid, proc_start_time, started_at, heartbeat_at)
                VALUES ('hc-swp', 1, 'gemini-carbon', 'dead-owner', 999999, 'x', 999998, 999998, 'x', ?, ?)
                """,
                (now - 5000.0, now - 5000.0),
            )
    await orch.get_status(conversation_id="conv-swp", workspace_root=str(isolated_env), review_id="hc-swp", wait_seconds=0)
    assert len(on_loop) >= 2 and not any(on_loop), on_loop


async def test_cancel_commits_cancelled_before_its_slow_kills_so_no_resume_slips_in(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Off-loop kills open a window: the cancelled round can unwind to INTERRUPTED while cancel
    # still waits on kills. A concurrent resume in that window must be refused (CANCELLED).
    import high_council.server.orchestrator as orch_mod

    real_kill = orch_mod.safe_killpg

    def slow_kill(*a, **k):  # type: ignore[no-untyped-def]
        time.sleep(0.8)
        return real_kill(*a, **k)

    monkeypatch.setattr(orch_mod, "safe_killpg", slow_kill)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(delay_seconds=30))
    res = await orch.submit_review(conversation_id="conv-cx", workspace_root=str(isolated_env), kind="plan",
                                   content="# Plan\nCancel race.\n", wait_seconds=0)
    rid = res["review_id"]
    await asyncio.sleep(0.2)
    cancel = asyncio.create_task(orch.cancel_review(conversation_id="conv-cx", workspace_root=str(isolated_env), review_id=rid))
    await asyncio.sleep(0.3)
    with pytest.raises(OrchestratorError) as ei:
        await orch.next_round(conversation_id="conv-cx", workspace_root=str(isolated_env), review_id=rid,
                              expected_round=1, retry_failed_only=True, wait_seconds=0)
    assert ei.value.code == "CANCELLED"
    await cancel
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(rid)
        assert rev is not None and rev["status"] == "CANCELLED"
        assert ledger.list_running_jobs(review_id=rid) == []


async def test_skip_commits_skipped_before_its_slow_kills_so_no_resume_slips_in(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same window as cancel: a resume while skip waits on off-loop kills must be refused (SKIPPED).
    import high_council.server.orchestrator as orch_mod

    real_kill = orch_mod.safe_killpg

    def slow_kill(*a, **k):  # type: ignore[no-untyped-def]
        time.sleep(0.8)
        return real_kill(*a, **k)

    monkeypatch.setattr(orch_mod, "safe_killpg", slow_kill)
    orch = _make_orch(tmp_path, monkeypatch, fake_provider=FakeProvider(delay_seconds=30))
    res = await orch.submit_review(conversation_id="conv-sx", workspace_root=str(isolated_env), kind="plan",
                                   content="# Plan\nSkip race.\n", wait_seconds=0)
    rid = res["review_id"]
    await asyncio.sleep(0.2)
    skip = asyncio.create_task(orch.skip_review(conversation_id="conv-sx", workspace_root=str(isolated_env),
                                                review_id=rid, reason="user said skip"))
    await asyncio.sleep(0.3)
    with pytest.raises(OrchestratorError) as ei:
        await orch.next_round(conversation_id="conv-sx", workspace_root=str(isolated_env), review_id=rid,
                              expected_round=1, retry_failed_only=True, wait_seconds=0)
    assert ei.value.code == "SKIPPED"
    await skip
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(rid)
        assert rev is not None and rev["status"] == "SKIPPED"
        assert ledger.list_running_jobs(review_id=rid) == []
