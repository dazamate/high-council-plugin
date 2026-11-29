"""Tests for high_council.server.convergence (verdicts, peer fallback, precedence, diff budget)."""
from __future__ import annotations

from high_council.server.convergence import (
    DIMINISHING_RETURNS_CATEGORIES,
    compute_changed_lines,
    compute_finalize_budget,
    detect_pause_triggers,
    evaluate_convergence,
    is_cost_cap_reached,
    resolve_round_verdicts,
)

DEFAULT_LG = {
    "max_rounds": 3,
    "max_user_pauses": 2,
    "max_rate_limit_retries": 3,
    "re_review_severities": ["critical", "high"],
    "min_successful_reviewers": 1,
    "finalize_max_diff_ratio": 0.15,
    "finalize_min_changed_lines": 10,
    "finalize_max_changed_lines": 30,
}


def test_sequence_matcher_changed_lines_no_double_count() -> None:
    old = "line1\nline2\nline3\nline4\n"
    new = "line1\nLINE2_MOD\nline3\nline4\nline5_added\n"
    # 1 replaced line + 1 inserted line = 2 changed lines (NOT 3!)
    assert compute_changed_lines(old, new) == 2
    assert compute_finalize_budget(100, DEFAULT_LG) == 15
    assert compute_finalize_budget(20, DEFAULT_LG) == 10
    assert compute_finalize_budget(500, DEFAULT_LG) == 30


def test_authoritative_owner_verdict_and_unified_peer_fallback() -> None:
    f1 = {"finding_id": "R1-carbon-01", "member_id": "gemini-carbon", "round": 1, "reraises_id": None}
    f2 = {"finding_id": "R1-fable-01", "member_id": "claude-fable", "round": 1, "reraises_id": None}
    all_f = {f1["finding_id"]: f1, f2["finding_id"]: f2}

    # Case 1: Owner (carbon) is OK -> ONLY carbon's verdict applies (even if fable disagrees -> no split-brain)
    r1 = resolve_round_verdicts(
        prior_open_findings=[f1],
        all_findings_by_id=all_f,
        new_findings_this_round=[],
        ok_member_ids={"gemini-carbon", "claude-fable"},
        verdicts_by_member={
            "gemini-carbon": [{"finding_id": "R1-carbon-01", "status": "still_open", "note": "still broken"}],
            "claude-fable": [{"finding_id": "R1-carbon-01", "status": "resolved", "note": "looks fine"}],
        },
        user_decided_finding_ids=set(),
        re_review_severities={"critical", "high"},
    )
    assert r1.closed_updates == []
    assert "R1-carbon-01" in r1.still_open_marked_ids

    # Case 2: Owner (fable) FAILED, OK peers (carbon + opus) unanimously mark resolved -> closed via peer fallback!
    r2 = resolve_round_verdicts(
        prior_open_findings=[f2],
        all_findings_by_id=all_f,
        new_findings_this_round=[],
        ok_member_ids={"gemini-carbon", "claude-opus"},
        verdicts_by_member={
            "gemini-carbon": [{"finding_id": "R1-fable-01", "status": "resolved", "note": "fixed"}],
            "claude-opus": [{"finding_id": "R1-fable-01", "status": "resolved", "note": "fixed"}],
        },
        user_decided_finding_ids=set(),
        re_review_severities={"critical", "high"},
    )
    assert r2.closed_updates == [("R1-fable-01", "closed", "reviewer_confirmed_peer")]

    # Case 3: Closure by silence prevented (omitted finding stays open!)
    r3 = resolve_round_verdicts(
        prior_open_findings=[f1],
        all_findings_by_id=all_f,
        new_findings_this_round=[],
        ok_member_ids={"gemini-carbon"},
        verdicts_by_member={"gemini-carbon": []},
        user_decided_finding_ids=set(),
        re_review_severities={"critical", "high"},
    )
    assert r3.closed_updates == []


def test_rate_limited_retry_after_separate_from_retry_count() -> None:
    out = evaluate_convergence(
        mode="round_complete",
        round_num=1,
        user_pauses=0,
        loop_guards=DEFAULT_LG,
        latest_member_results=[{"member_id": "claude-fable", "status": "RATE_LIMITED", "retry_after_s": 45.0}],
        round_retry_count=1,  # regular retry already spent, but rate_limit_retries is separate!
        round_rate_limit_retries=0,
        open_blockers=[],
        all_findings_by_id={},
        dispositions=[],
        user_decided_finding_ids=set(),
    )
    assert out.status == "NEEDS_RETRY"
    assert out.recommended_action == "RETRY_AFTER"
    assert out.retry_after_seconds == 45.0


def test_config_error_is_non_retryable() -> None:
    out = evaluate_convergence(
        mode="round_complete",
        round_num=1,
        user_pauses=0,
        loop_guards=DEFAULT_LG,
        latest_member_results=[{"member_id": "claude-fable", "status": "CONFIG_ERROR"}],
        round_retry_count=0,
        round_rate_limit_retries=0,
        open_blockers=[],
        all_findings_by_id={},
        dispositions=[],
        user_decided_finding_ids=set(),
    )
    assert out.status == "REVIEW_UNAVAILABLE"


def test_needs_retry_runs_before_diminishing_returns_and_converged() -> None:
    edge_blocker = {
        "finding_id": "R2-carbon-01",
        "severity": "high",
        "category": "edge_case",
        "resolution_type": "objective_fix",
        "evidence_verified": 1,
        "reraises_id": None,
    }
    out = evaluate_convergence(
        mode="round_complete",
        round_num=2,
        user_pauses=0,
        loop_guards=DEFAULT_LG,
        latest_member_results=[
            {"member_id": "gemini-carbon", "status": "OK"},
            # ERROR (cheap, often transient) still earns the single retry; TIMEOUT no longer does
            # once enough reviewers succeeded (see test_timeout_does_not_force_retry_...).
            {"member_id": "claude-fable", "status": "ERROR"},
        ],
        round_retry_count=0,
        round_rate_limit_retries=0,
        open_blockers=[edge_blocker],
        all_findings_by_id={"R2-carbon-01": edge_blocker},
        dispositions=[],
        user_decided_finding_ids=set(),
    )
    assert out.status == "NEEDS_RETRY"
    assert out.recommended_action == "RETRY_FAILED_MEMBERS"

    # Once retry_count == 1, falls through to DIMINISHING_RETURNS with disclosures
    out2 = evaluate_convergence(
        mode="round_complete",
        round_num=2,
        user_pauses=0,
        loop_guards=DEFAULT_LG,
        latest_member_results=[
            {"member_id": "gemini-carbon", "status": "OK"},
            {"member_id": "claude-fable", "status": "TIMEOUT"},
        ],
        round_retry_count=1,
        round_rate_limit_retries=0,
        open_blockers=[edge_blocker],
        all_findings_by_id={"R2-carbon-01": edge_blocker},
        dispositions=[],
        user_decided_finding_ids=set(),
    )
    assert out2.status == "DIMINISHING_RETURNS"
    assert out2.open_blockers_require_user_disclosure is True
    assert out2.partial_failure_requires_user_disclosure is True


def test_deferred_verified_blocker_triggers_pause_and_fastpath_finalize() -> None:
    verified_b = {
        "finding_id": "R1-carbon-01",
        "severity": "high",
        "category": "security",
        "resolution_type": "objective_fix",
        "evidence_verified": 1,
        "reraises_id": None,
    }
    out = evaluate_convergence(
        mode="disposition_fastpath",
        round_num=1,
        user_pauses=0,
        loop_guards=DEFAULT_LG,
        latest_member_results=[{"member_id": "gemini-carbon", "status": "OK"}],
        round_retry_count=0,
        round_rate_limit_retries=0,
        open_blockers=[verified_b],
        all_findings_by_id={"R1-carbon-01": verified_b},
        dispositions=[{"finding_id": "R1-carbon-01", "status": "deferred", "reason": "Will do in v2"}],
        user_decided_finding_ids=set(),
    )
    assert out.status == "AWAITING_USER_INPUT"
    assert out.pause_reason == "deferred_blocker"
    assert out.increment_user_pauses is True

    # Fast-path converged with modified plan hash emits FINALIZE
    out_fp = evaluate_convergence(
        mode="disposition_fastpath",
        round_num=1,
        user_pauses=0,
        loop_guards=DEFAULT_LG,
        latest_member_results=[{"member_id": "gemini-carbon", "status": "OK"}],
        round_retry_count=0,
        round_rate_limit_retries=0,
        open_blockers=[],
        all_findings_by_id={},
        dispositions=[],
        user_decided_finding_ids=set(),
        fastpath_plan_modified=True,
    )
    assert out_fp.status == "CONVERGED"
    assert out_fp.recommended_action == "FINALIZE"


def test_contradiction_never_in_diminishing_returns_and_cost_cap_step5() -> None:
    assert "contradiction" not in DIMINISHING_RETURNS_CATEGORIES
    assert DIMINISHING_RETURNS_CATEGORIES == frozenset({"edge_case", "alternative"})

    # Absent key in pre-upgrade snapshot or None -> no cap!
    assert is_cost_cap_reached(99.0, {}) is False
    assert is_cost_cap_reached(99.0, {"max_review_cost_usd": None}) is False
    assert is_cost_cap_reached(14.99, {"max_review_cost_usd": 15.0}) is False
    assert is_cost_cap_reached(15.0, {"max_review_cost_usd": 15.0}) is True

    contradiction_blocker = {
        "finding_id": "R2-fable-01",
        "severity": "high",
        "category": "contradiction",
        "resolution_type": "objective_fix",
        "evidence_verified": 1,
        "reraises_id": None,
    }
    lg_with_cap = dict(DEFAULT_LG, max_rounds=5, max_review_cost_usd=15.0)
    # Under cost cap on round 2 -> stays ACTIVE (not DIMINISHING_RETURNS!)
    out_active = evaluate_convergence(
        mode="round_complete",
        round_num=2,
        user_pauses=0,
        loop_guards=lg_with_cap,
        latest_member_results=[{"member_id": "claude-fable", "status": "OK"}],
        round_retry_count=0,
        round_rate_limit_retries=0,
        open_blockers=[contradiction_blocker],
        all_findings_by_id={"R2-fable-01": contradiction_blocker},
        dispositions=[],
        user_decided_finding_ids=set(),
        cumulative_cost_usd=5.0,
    )
    assert out_active.status == "ACTIVE"

    # At cost cap on round 2 (< max_rounds=5) -> MAX_ROUNDS_REACHED with disclosure
    out_capped = evaluate_convergence(
        mode="round_complete",
        round_num=2,
        user_pauses=0,
        loop_guards=lg_with_cap,
        latest_member_results=[{"member_id": "claude-fable", "status": "OK"}],
        round_retry_count=0,
        round_rate_limit_retries=0,
        open_blockers=[contradiction_blocker],
        all_findings_by_id={"R2-fable-01": contradiction_blocker},
        dispositions=[],
        user_decided_finding_ids=set(),
        cumulative_cost_usd=15.0,
    )
    assert out_capped.status == "MAX_ROUNDS_REACHED"
    assert out_capped.open_blockers_require_user_disclosure is True


def test_rejected_info_ancestor_triggers_disputed_blocker() -> None:
    info_root = {
        "finding_id": "R1-fable-01",
        "severity": "medium",
        "category": "architecture",
        "state": "info",
        "evidence_verified": 1,
        "reraises_id": None,
    }
    blocker_child = {
        "finding_id": "R2-fable-01",
        "severity": "high",
        "category": "architecture",
        "state": "open",
        "resolution_type": "objective_fix",
        "evidence_verified": 1,
        "reraises_id": "R1-fable-01",
    }
    reason, triggers = detect_pause_triggers(
        open_blockers=[blocker_child],
        all_findings_by_id={"R1-fable-01": info_root, "R2-fable-01": blocker_child},
        dispositions=[{"finding_id": "R1-fable-01", "status": "rejected", "reason": "Not needed"}],
        user_decided_finding_ids=set(),
        still_open_marked_ids=set(),
        round_num=2,
    )
    assert reason == "disputed_blocker"
    assert [f["finding_id"] for f in triggers] == ["R2-fable-01"]


def _eval(results: list[dict], *, round_num: int = 1, blockers: list[dict] | None = None, retry_count: int = 0):  # type: ignore[no-untyped-def]
    blockers = blockers or []
    return evaluate_convergence(
        mode="round_complete",
        round_num=round_num,
        user_pauses=0,
        loop_guards=DEFAULT_LG,
        latest_member_results=results,
        round_retry_count=retry_count,
        round_rate_limit_retries=0,
        open_blockers=blockers,
        all_findings_by_id={b["finding_id"]: b for b in blockers},
        dispositions=[],
        user_decided_finding_ids=set(),
    )


def test_timeout_does_not_force_retry_when_enough_reviewers_succeeded() -> None:
    ok_plus_timeout = [
        {"member_id": "claude-fable", "status": "OK"},
        {"member_id": "gemini-carbon", "status": "TIMEOUT"},
    ]
    # Zero blockers: converge (with disclosure) instead of forcing another full-length run.
    out = _eval(ok_plus_timeout)
    assert out.status == "CONVERGED"
    assert out.partial_failure is True
    assert out.partial_failure_requires_user_disclosure is True

    # Round 2 with only diminishing-returns blockers: no forced retry either.
    edge = {
        "finding_id": "R2-fable-01", "severity": "high", "category": "edge_case",
        "resolution_type": "objective_fix", "evidence_verified": 1, "reraises_id": None,
    }
    out_dr = _eval(ok_plus_timeout, round_num=2, blockers=[edge])
    assert out_dr.status == "DIMINISHING_RETURNS"
    assert out_dr.partial_failure_requires_user_disclosure is True

    # Too few successes: the single retry is still offered (the breaker will cap repeats).
    out_alone = _eval([{"member_id": "gemini-carbon", "status": "TIMEOUT"}])
    assert out_alone.status == "NEEDS_RETRY"
    assert out_alone.recommended_action == "RETRY_FAILED_MEMBERS"


def test_retry_targets_share_the_convergence_predicate() -> None:
    from high_council.server.convergence import classify_retry_targets

    ok_plus_timeout = [
        {"member_id": "claude-fable", "status": "OK"},
        {"member_id": "gemini-carbon", "status": "TIMEOUT"},
    ]
    # Enough reviewers succeeded: a TIMEOUT is a target only when explicitly requested.
    t = classify_retry_targets(ok_plus_timeout, min_ok=1)
    assert t.deferred == [] and t.other == []
    t = classify_retry_targets(ok_plus_timeout, min_ok=1, include_timeouts=True)
    assert t.other == ["gemini-carbon"]
    # Not enough successes: the TIMEOUT caused NEEDS_RETRY, so it is always a target.
    t = classify_retry_targets(ok_plus_timeout, min_ok=2)
    assert t.other == ["gemini-carbon"]
    # Deferred and other retryable statuses are split the same way convergence splits them.
    mixed = [
        {"member_id": "a", "status": "BUSY"},
        {"member_id": "b", "status": "ERROR"},
        {"member_id": "c", "status": "AUTH_ERROR"},
    ]
    t = classify_retry_targets(mixed, min_ok=1)
    assert t.deferred == ["a"] and t.other == ["b"]
    # Whenever convergence says NEEDS_RETRY, the shared predicate yields at least one target.
    for results in (ok_plus_timeout, mixed, [{"member_id": "g", "status": "TIMEOUT"}]):
        out = _eval(results)
        if out.status == "NEEDS_RETRY":
            t = classify_retry_targets(results, min_ok=int(DEFAULT_LG.get("min_successful_reviewers", 1)))
            assert t.deferred or t.other


def _eval_lg(results: list[dict], lg: dict, **kw):  # type: ignore[no-untyped-def]
    blockers = kw.pop("blockers", [])
    return evaluate_convergence(
        mode="round_complete", round_num=kw.pop("round_num", 1), user_pauses=0, loop_guards=lg,
        latest_member_results=results, round_retry_count=kw.pop("retry_count", 0), round_rate_limit_retries=0,
        open_blockers=blockers, all_findings_by_id={b["finding_id"]: b for b in blockers},
        dispositions=[], user_decided_finding_ids=set(), **kw,
    )


def test_benched_member_clamps_effective_min_ok_in_the_same_round() -> None:
    lg = dict(DEFAULT_LG, min_successful_reviewers=2)
    results = [{"member_id": "a", "status": "OK"}, {"member_id": "b", "status": "ERROR"}]
    blocker = {"finding_id": "R1-a-01", "severity": "high", "category": "correctness", "state": "open"}
    # Without the bench, 1 < 2 OK forces a retry of b.
    assert _eval_lg(results, lg, retry_count=1).status == "REVIEW_UNAVAILABLE"
    out = _eval_lg(results, lg, retry_count=1, blockers=[blocker], benched_ids=frozenset({"b"}), roster_ids=["a", "b"])
    assert out.status == "ACTIVE"
    assert out.partial_failure is True


def test_benched_member_never_drives_needs_retry() -> None:
    results = [{"member_id": "a", "status": "OK"}, {"member_id": "b", "status": "ERROR"}]
    assert _eval_lg(results, DEFAULT_LG).status == "NEEDS_RETRY"
    out = _eval_lg(results, DEFAULT_LG, benched_ids=frozenset({"b"}), roster_ids=["a", "b"])
    assert out.status == "CONVERGED" and out.partial_failure is True
    rl = [{"member_id": "a", "status": "OK"}, {"member_id": "b", "status": "RATE_LIMITED"}]
    assert _eval_lg(rl, DEFAULT_LG, benched_ids=frozenset({"b"})).status == "CONVERGED"


def test_cooling_member_clamps_effective_min_ok() -> None:
    lg = dict(DEFAULT_LG, min_successful_reviewers=2)
    results = [{"member_id": "a", "status": "OK"}, {"member_id": "b", "status": "COOLING"}]
    out = _eval_lg(results, lg, roster_ids=["a", "b"])
    assert out.status == "CONVERGED" and out.partial_failure is True


def test_effective_min_ok_formula() -> None:
    from high_council.server.convergence import effective_min_ok

    assert effective_min_ok(3, ["a", "b", "c"], benched_ids={"a"}, cooling_ids={"b"}) == 1
    assert effective_min_ok(2, ["a", "b", "c"], benched_ids=set(), cooling_ids=set()) == 2
    assert effective_min_ok(2, ["a", "b"], benched_ids={"a", "b"}, cooling_ids=set()) == 1
