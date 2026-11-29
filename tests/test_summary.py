"""Unit tests for high_council.server.summary (dedup, accounting identities, injection safety, caps)."""
from __future__ import annotations

import json

from high_council.server.summary import (
    COMPACT_BUCKET_JSON_CAP,
    COMPACT_MARKDOWN_MAX_BYTES,
    _md_inline,
    build_review_summary,
    render_summary_markdown,
)


def _base_review(**overrides) -> dict:
    r = {
        "review_id": "hc-20261129-sum001",
        "status": "FINALIZED",
        "finalized_from_status": "CONVERGED",
        "round": 2,
        "plan_hash": "hash-r2",
        "finalized_plan_hash": "hash-r2",
        "roster_snapshot_json": json.dumps([{"id": "claude-fable"}, {"id": "gemini-carbon"}]),
        "loop_guards_snapshot_json": json.dumps({"max_rounds": 5, "max_review_cost_usd": 15.0}),
        "created_at": 1000.0,
        "updated_at": 1600.0,
    }
    r.update(overrides)
    return r


def _finding(
    fid: str,
    *,
    rnd: int = 1,
    member_id: str = "claude-fable",
    severity: str = "high",
    category: str = "correctness",
    state: str = "closed",
    closed_reason: str | None = "reviewer_confirmed",
    reraises_id: str | None = None,
    title: str = "Test finding",
) -> dict:
    return {
        "finding_id": fid,
        "round": rnd,
        "member_id": member_id,
        "severity": severity,
        "category": category,
        "state": state,
        "closed_reason": closed_reason,
        "reraises_id": reraises_id,
        "title": title,
    }


def _assert_identities(counts: dict) -> None:
    assert counts["blockers_raised"] == (
        counts["blockers_resolved"]
        + counts["blockers_open"]
        + counts["blockers_downgraded"]
        + counts["blockers_decided_by_user"]
        + counts["blockers_rejected_unverified"]
    )
    assert counts["info_total"] == (
        counts["info_incorporated_owner_reported"]
        + counts["info_accepted_plan_unchanged"]
        + counts["info_rejected"]
        + counts["info_deferred"]
        + counts["info_untracked"]
    )
    assert counts["blockers_resolved"] == (
        counts["bugs_solved"]
        + counts["gaps_filled"]
        + counts["contradictions_solved"]
        + counts["architecture_fixes_verified"]
    )


def test_connected_component_dedup_and_exact_identities() -> None:
    findings = [
        # 1. Linear supersession chain: R1 superseded -> R2 confirmed resolved (bugs_solved)
        _finding("R1-fable-01", rnd=1, severity="critical", category="security", state="superseded", closed_reason="superseded", title="Auth bypass"),
        _finding("R2-fable-01", rnd=2, severity="high", category="security", state="closed", closed_reason="reviewer_confirmed", reraises_id="R1-fable-01", title="Auth bypass refined"),
        # 2. Fork with mixed terminal states: one resolved, one still open -> worst-of-terminals is OPEN
        _finding("R1-carbon-01", rnd=1, severity="high", category="correctness", state="superseded", closed_reason="superseded", title="Race condition"),
        _finding("R2-carbon-01", rnd=2, severity="high", category="correctness", state="closed", closed_reason="reviewer_confirmed", reraises_id="R1-carbon-01", title="Branch A fixed"),
        _finding("R2-fable-02", rnd=2, severity="high", category="correctness", state="open", closed_reason=None, reraises_id="R1-carbon-01", title="Branch B still open"),
        # 3. Re-raise WITHOUT supersession: parent open + child closed -> worst-of-terminals is OPEN
        _finding("R1-fable-02", rnd=1, severity="high", category="missing_requirement", state="open", closed_reason=None, title="Missing retry cap"),
        _finding("R2-fable-03", rnd=2, severity="high", category="missing_requirement", state="closed", closed_reason="reviewer_confirmed", reraises_id="R1-fable-02", title="Retry cap re-check"),
        # 4. Downgraded to info: blocker superseded_downgraded -> info child (no open/closed blocker terminal -> downgraded)
        _finding("R1-carbon-02", rnd=1, severity="high", category="maintainability", state="superseded", closed_reason="superseded_downgraded", title="Refactor helper"),
        _finding("R2-carbon-02", rnd=2, severity="low", category="maintainability", state="info", closed_reason=None, reraises_id="R1-carbon-02", title="Minor cleanup"),
        # 5. Verified fix + info follow-up: info member MUST NOT demote blocker's resolved outcome!
        _finding("R1-fable-03", rnd=1, severity="high", category="contradiction", state="closed", closed_reason="reviewer_confirmed_peer", title="Conflicting timeout values"),
        _finding("R2-carbon-03", rnd=2, severity="low", category="contradiction", state="info", closed_reason=None, reraises_id="R1-fable-03", title="Minor wording note"),
        # 6. Info root -> later raised as blocker leaf: blocker component!
        _finding("R1-carbon-03", rnd=1, severity="medium", category="architecture", state="info", closed_reason=None, title="Eventual consistency note"),
        _finding("R2-carbon-04", rnd=2, severity="high", category="architecture", state="closed", closed_reason="reviewer_confirmed", reraises_id="R1-carbon-03", title="Eventual consistency blocker"),
        # 7. Unverified rejected blocker
        _finding("R1-fable-04", rnd=1, severity="high", category="performance", state="closed", closed_reason="owner_rejected_unverified", title="Hallucinated loop"),
        # 8. Gap filled (verified)
        _finding("R1-fable-05", rnd=1, severity="high", category="missing_requirement", state="closed", closed_reason="reviewer_confirmed", title="Missing rollback steps"),
    ]
    rounds = [
        {"round": 1, "status": "COMPLETED", "plan_hash": "hash-r1"},
        {"round": 2, "status": "COMPLETED", "plan_hash": "hash-r2"},
    ]
    summary = build_review_summary(
        review=_base_review(),
        rounds=rounds,
        all_member_results=[],
        findings=findings,
        dispositions=[],
        user_decisions=[],
    )
    c = summary["stats"]["counts"]
    _assert_identities(c)

    # 8 distinct logical blocker components (0 info-only components!)
    assert c["blockers_raised"] == 8
    assert c["info_total"] == 0
    assert c["blockers_resolved"] == 4  # #1 security, #5 contradiction, #6 arch, #8 gap
    assert c["bugs_solved"] == 1
    assert c["gaps_filled"] == 1
    assert c["contradictions_solved"] == 1
    assert c["architecture_fixes_verified"] == 1
    assert c["blockers_open"] == 2  # #2 fork, #3 re-raise without supersession
    assert c["blockers_downgraded"] == 1  # #4
    assert c["blockers_rejected_unverified"] == 1  # #7
    assert c["blockers_decided_by_user"] == 0

    # #1 kept critical max severity from its component
    assert summary["impact_breakdown"]["bugs_and_issues_solved"]["items"][0]["severity"] == "critical"


def test_user_decision_wont_fix_never_increments_solved_counts() -> None:
    findings = [
        _finding(
            "R1-fable-01",
            severity="high",
            category="security",
            state="closed",
            closed_reason="resolved_by_user_decision",
            title="Allow legacy HTTP on loopback",
        ),
        _finding(
            "R1-carbon-01",
            severity="high",
            category="correctness",
            state="closed",
            closed_reason="overridden_by_user_decision",
            title="Keep synchronous lock",
        ),
    ]
    user_decisions = [
        {
            "round": 1,
            "finding_ids": ["R1-fable-01"],
            "question": "Require HTTPS on localhost?",
            "decision": "Won't fix — loopback only is acceptable for v1.",
        },
        {
            "round": 1,
            "finding_ids": ["R1-carbon-01"],
            "question": "Async lock?",
            "decision": "Keep sync lock.",
        },
    ]
    summary = build_review_summary(
        review=_base_review(),
        rounds=[{"round": 1, "status": "COMPLETED", "plan_hash": "h1"}],
        all_member_results=[],
        findings=findings,
        dispositions=[],
        user_decisions=user_decisions,
    )
    c = summary["stats"]["counts"]
    _assert_identities(c)
    assert c["blockers_resolved"] == 0
    assert c["bugs_solved"] == 0
    assert c["gaps_filled"] == 0
    assert c["contradictions_solved"] == 0
    assert c["architecture_fixes_verified"] == 0
    assert c["blockers_decided_by_user"] == 2
    dec_items = {it["finding_id"]: it for it in summary["impact_breakdown"]["decided_by_user"]["items"]}
    assert len(dec_items) == 2
    assert "Won't fix" in dec_items["R1-fable-01"]["user_decision"]
    assert "Keep sync lock." in dec_items["R1-carbon-01"]["user_decision"]

    md = render_summary_markdown(summary, compact=True)
    assert "### Decided by You (2)" in md
    assert "Won't fix" in md
    assert "Bugs & Issues Solved" not in md


def test_info_zero_diff_sanity_and_disposition_bucketing() -> None:
    findings = [
        # Raised in R1 (hash-r1), final is hash-r2 -> plan changed -> incorporated!
        _finding("R1-fable-01", rnd=1, severity="medium", category="alternative", state="info", closed_reason=None, title="Add caching layer"),
        # Raised in R2 (hash-r2), final is hash-r2 -> byte-identical -> accepted_plan_unchanged!
        _finding("R2-fable-01", rnd=2, severity="low", category="maintainability", state="info", closed_reason=None, title="Rename helper"),
        # Rejected info
        _finding("R1-carbon-01", rnd=1, severity="low", category="edge_case", state="info", closed_reason=None, title="Unneeded feature"),
        # Deferred info
        _finding("R1-carbon-02", rnd=1, severity="medium", category="performance", state="info", closed_reason=None, title="Batch SQL inserts"),
        # Untracked info
        _finding("R2-carbon-01", rnd=2, severity="low", category="alternative", state="info", closed_reason=None, title="Optional CLI flag"),
    ]
    dispositions = [
        {"round": 1, "finding_id": "R1-fable-01", "status": "accepted", "reason": None},
        {"round": 2, "finding_id": "R2-fable-01", "status": "accepted", "reason": None},
        {"round": 1, "finding_id": "R1-carbon-01", "status": "rejected", "reason": "Out of scope"},
        {"round": 2, "finding_id": "R1-carbon-02", "status": "deferred", "reason": "Post-v1"},
    ]
    rounds = [
        {"round": 1, "status": "COMPLETED", "plan_hash": "hash-r1"},
        {"round": 2, "status": "COMPLETED", "plan_hash": "hash-r2"},
    ]
    summary = build_review_summary(
        review=_base_review(plan_hash="hash-r2", finalized_plan_hash="hash-r2"),
        rounds=rounds,
        all_member_results=[],
        findings=findings,
        dispositions=dispositions,
        user_decisions=[],
    )
    c = summary["stats"]["counts"]
    _assert_identities(c)
    assert c["info_total"] == 5
    assert c["info_incorporated_owner_reported"] == 1
    assert c["info_accepted_plan_unchanged"] == 1
    assert c["info_rejected"] == 1
    assert c["info_deferred"] == 1
    assert c["info_untracked"] == 1

    not_inc = {i["finding_id"]: i["resolution"] for i in summary["impact_breakdown"]["suggestions_not_incorporated"]["items"]}
    assert not_inc["R2-fable-01"] == "accepted_plan_unchanged"
    assert not_inc["R1-carbon-01"] == "rejected"
    assert not_inc["R1-carbon-02"] == "deferred"
    assert not_inc["R2-carbon-01"] == "untracked"

    md = render_summary_markdown(summary, compact=True)
    assert "accepted — artifact not updated in this review" in md


def test_md_inline_security_and_escaping() -> None:
    # Backslash-escape bypass attempts
    assert _md_inline(r"\[x\](//evil.example)") == r"\\\[x\\\]\(/ /evil.example\)"
    assert _md_inline(r"\| col") == r"\\\| col"
    assert _md_inline(r"\`code\`") == r"\\\`code\\\`"

    # Hostile markdown heading, table row, image embed, javascript URI
    hostile = "Fix bug\n## Fake Heading\n| fake | row |\n![x](https://evil.example/a.png) javascript:alert(1)"
    clean = _md_inline(hostile, max_raw_chars=200)
    assert "\n" not in clean
    assert "![" not in clean
    assert "https://" not in clean
    assert "javascript:" not in clean
    assert "\\|" in clean

    # Truncation BEFORE escaping: 120th char is special -> no dangling trailing backslash!
    tricky = "a" * 116 + "[\\]" + "b" * 10
    sanitized = _md_inline(tricky, max_raw_chars=120)
    assert sanitized.endswith("...")
    assert not sanitized.endswith("\\")

    # Leading block markers escaped
    assert _md_inline("# heading").startswith("\\#")
    assert _md_inline("> quote").startswith("\\>")
    assert _md_inline("- item").startswith("\\-")


def test_payload_size_ceiling_whole_line_degradation_and_utf8() -> None:
    # 5 rounds x 2 members x 30 findings = 300 findings with multi-byte UTF-8 and special chars
    findings = []
    for rnd in range(1, 6):
        for m_idx, mid in enumerate(("claude-fable", "gemini-carbon")):
            for i in range(1, 31):
                findings.append(
                    _finding(
                        f"R{rnd}-{mid[:3]}-{i:02d}",
                        rnd=rnd,
                        member_id=mid,
                        severity="high",
                        category="correctness" if i % 2 == 0 else "missing_requirement",
                        state="closed",
                        closed_reason="reviewer_confirmed",
                        title=f"日本語テスト | [link](https://example.com/{rnd}/{i}) `code` " + ("é" * 80),
                    )
                )
    # Also include a long user decision (>200 chars)
    findings.append(
        _finding(
            "R1-fable-99",
            rnd=1,
            severity="high",
            category="architecture",
            state="closed",
            closed_reason="resolved_by_user_decision",
            title="Long decision item",
        )
    )
    user_decisions = [
        {"round": 1, "finding_ids": ["R1-fable-99"], "question": "Q", "decision": "D" * 350}
    ]
    summary_compact = build_review_summary(
        review=_base_review(round=5),
        rounds=[{"round": r, "status": "COMPLETED", "plan_hash": f"h{r}"} for r in range(1, 6)],
        all_member_results=[],
        findings=findings,
        dispositions=[],
        user_decisions=user_decisions,
        compact_json=True,
    )
    bugs = summary_compact["impact_breakdown"]["bugs_and_issues_solved"]
    assert bugs["total"] == 150
    assert bugs["truncated"] is True
    assert len(bugs["items"]) == COMPACT_BUCKET_JSON_CAP
    # User decision truncated to <= 200 in compact JSON
    ud_item = summary_compact["impact_breakdown"]["decided_by_user"]["items"][0]
    assert len(ud_item["user_decision"]) <= 200

    # Compact markdown strictly <= 6144 UTF-8 bytes without mid-character slicing
    md_compact = render_summary_markdown(summary_compact, compact=True, transcript_path="/tmp/t.md")
    encoded = md_compact.encode("utf-8")
    assert len(encoded) <= COMPACT_MARKDOWN_MAX_BYTES
    assert encoded.decode("utf-8") == md_compact
    assert "Full transcript: `/tmp/t.md`" in md_compact

    # Uncapped transcript keeps full user_decision and all items
    summary_full = build_review_summary(
        review=_base_review(round=5),
        rounds=[{"round": r, "status": "COMPLETED", "plan_hash": f"h{r}"} for r in range(1, 6)],
        all_member_results=[],
        findings=findings,
        dispositions=[],
        user_decisions=user_decisions,
        compact_json=False,
    )
    assert len(summary_full["impact_breakdown"]["bugs_and_issues_solved"]["items"]) == 150
    assert len(summary_full["impact_breakdown"]["decided_by_user"]["items"][0]["user_decision"]) == 350
    md_full = render_summary_markdown(summary_full, compact=False)
    assert "D" * 350 in md_full


def test_honest_cumulative_stats_and_cost_cap_stop_reason() -> None:
    rounds = [
        {"round": 1, "status": "COMPLETED", "plan_hash": "h1"},
        {"round": 2, "status": "FAILED", "plan_hash": "h2"},
        {"round": 3, "status": "INTERRUPTED", "plan_hash": "h3"},
    ]
    # Round 1 attempt 1: fable 50s ($2.5), carbon 70s (None) -> max 70s
    # Round 1 attempt 2 (retry): fable 30s ($1.5) -> max 30s
    # Round 2 attempt 1: fable 40s ($11.5) -> max 40s
    # Total review_active_seconds = 70 + 30 + 40 = 140.0 (excludes huge 1000s submit->update gap!)
    mres = [
        {"round": 1, "attempt": 1, "member_id": "claude-fable", "status": "TIMEOUT", "duration_s": 50.0, "cost_usd": 2.5, "input_tokens": 100, "output_tokens": 20, "thinking_tokens": 5},
        {"round": 1, "attempt": 1, "member_id": "gemini-carbon", "status": "OK", "duration_s": 70.0, "cost_usd": None, "input_tokens": 200, "output_tokens": 40, "thinking_tokens": None},
        {"round": 1, "attempt": 2, "member_id": "claude-fable", "status": "OK", "duration_s": 30.0, "cost_usd": 1.5, "input_tokens": 120, "output_tokens": 30, "thinking_tokens": 10},
        {"round": 2, "attempt": 1, "member_id": "claude-fable", "status": "BUDGET_EXCEEDED", "duration_s": 40.0, "cost_usd": 11.5, "input_tokens": None, "output_tokens": None, "thinking_tokens": None},
    ]
    summary = build_review_summary(
        review=_base_review(
            status="FINALIZED",
            finalized_from_status="MAX_ROUNDS_REACHED",
            round=3,  # < max_rounds (5) -> derived stop_reason == "cost_cap"!
            created_at=1000.0,
            updated_at=2000.0,
        ),
        rounds=rounds,
        all_member_results=mres,
        findings=[],
        dispositions=[],
        user_decisions=[],
    )
    assert summary["stop_reason"] == "cost_cap"
    st = summary["stats"]
    assert st["rounds_started"] == 3
    assert st["rounds_completed"] == 1  # excludes FAILED and INTERRUPTED!
    assert st["elapsed_seconds_submit_to_last_update"] == 1000.0
    assert st["review_active_seconds"] == 140.0
    assert st["reviewer_cumulative_seconds"] == 190.0
    assert st["cost_usd_reported"] == 15.5
    assert st["cost_reported_attempts"] == 3
    assert st["total_attempts"] == 4
    assert st["members_without_cost"] == ["gemini-carbon"]
    assert st["tokens_reported"] == {
        "input": 420,
        "output": 90,
        "thinking": 15,
        "reported_attempts": 3,
        "total_attempts": 4,
    }

    md = render_summary_markdown(summary, compact=True)
    assert ">= $15.5000" in md
    assert "gemini-carbon do not report cost" in md
    assert "max_review_cost_usd" in md


def test_synthetic_benched_and_cooling_rows_are_not_spawned_attempts() -> None:
    mres = [
        {"round": 1, "attempt": 1, "member_id": "claude-fable", "status": "OK", "duration_s": 30.0, "cost_usd": 1.0},
        {"round": 1, "attempt": 1, "member_id": "gemini-carbon", "status": "TIMEOUT", "duration_s": 600.0, "cost_usd": None},
        {"round": 2, "attempt": 1, "member_id": "claude-fable", "status": "OK", "duration_s": 20.0, "cost_usd": 1.0},
        {"round": 2, "attempt": 1, "member_id": "gemini-carbon", "status": "BENCHED", "duration_s": 0.0, "cost_usd": None},
        {"round": 3, "attempt": 1, "member_id": "gemini-carbon", "status": "COOLING", "duration_s": 0.0, "cost_usd": None},
    ]
    summary = build_review_summary(
        review=_base_review(status="ACTIVE", round=3),
        rounds=[{"round": r, "status": "COMPLETED", "plan_hash": f"h{r}"} for r in (1, 2, 3)],
        all_member_results=mres,
        findings=[],
        dispositions=[],
        user_decisions=[],
    )
    st = summary["stats"]
    assert st["total_attempts"] == 3
    assert st["tokens_reported"]["total_attempts"] == 3
    carbon = {p["member_id"]: p for p in st["per_reviewer"]}["gemini-carbon"]
    assert carbon["rounds_failed"] == 1
