"""Convergence state machine, diff budgeting, Round 2+ verdict resolution & dispute detection.

Implements spec.md §9 exact precedence and invariants.
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from high_council.core.config import DEFAULT_MAX_ROUNDS

NON_RETRYABLE_MEMBER_STATUSES = frozenset(
    {"AUTH_ERROR", "BUDGET_EXCEEDED", "CANARY_FAILED", "CONFIG_ERROR"}
)
# Members that did not fail but were held back (quota, or refused to avoid stacking a second
# live reviewer). They retry after a cooldown on the rate-limit budget, never on the round's
# single regular retry.
DEFERRED_MEMBER_STATUSES = frozenset({"RATE_LIMITED", "BUSY"})
OTHER_RETRYABLE_MEMBER_STATUSES = frozenset(
    {"TIMEOUT", "ERROR", "INVALID_OUTPUT", "INTERRUPTED"}
)
DIMINISHING_RETURNS_CATEGORIES = frozenset({"edge_case", "alternative"})

STRICT_GATE_ALLOWED_STOP = frozenset(
    {
        "CONVERGED",
        "DIMINISHING_RETURNS",
        "MAX_ROUNDS_REACHED",
        "FINALIZED",
        "SKIPPED",
        "AWAITING_USER_INPUT",
    }
)
STRICT_GATE_ALLOWED_EXIT_PLAN = frozenset(
    {
        "CONVERGED",
        "DIMINISHING_RETURNS",
        "MAX_ROUNDS_REACHED",
        "FINALIZED",
        "SKIPPED",
    }
)


def compute_changed_lines(old_text: str, new_text: str) -> int:
    """Compute changed lines without double-counting replaced lines (spec.md §10 tool 4)."""
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    sm = difflib.SequenceMatcher(None, old_lines, new_lines)
    return sum(
        max(i2 - i1, j2 - j1)
        for tag, i1, i2, j1, j2 in sm.get_opcodes()
        if tag != "equal"
    )


def compute_unified_diff(old_text: str, new_text: str, label: str = "plan") -> str:
    return "".join(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
            n=3,
        )
    )


def compute_finalize_budget(reviewed_line_count: int, loop_guards: Mapping[str, Any]) -> int:
    ratio = float(loop_guards.get("finalize_max_diff_ratio", 0.15))
    min_lines = int(loop_guards.get("finalize_min_changed_lines", 10))
    max_lines = int(loop_guards.get("finalize_max_changed_lines", 30))
    return min(max_lines, max(min_lines, int(ratio * max(0, reviewed_line_count))))


def ancestor_chain(
    finding_id: str, findings_by_id: Mapping[str, Mapping[str, Any]]
) -> list[str]:
    """Walk cycle-free reraises_id chain starting at finding_id."""
    chain: list[str] = []
    visited: set[str] = set()
    cur: str | None = finding_id
    while cur and cur not in visited:
        visited.add(cur)
        chain.append(cur)
        row = findings_by_id.get(cur)
        if not row:
            break
        nxt = row.get("reraises_id")
        cur = str(nxt) if isinstance(nxt, str) and nxt else None
    return chain


@dataclass
class VerdictResolutionResult:
    closed_updates: list[tuple[str, str, str]] = field(default_factory=list)
    # list of (finding_id, new_state, closed_reason)
    still_open_marked_ids: set[str] = field(default_factory=set)
    auto_closed_new_ids: set[str] = field(default_factory=set)


def resolve_round_verdicts(
    *,
    prior_open_findings: Sequence[Mapping[str, Any]],
    all_findings_by_id: Mapping[str, Mapping[str, Any]],
    new_findings_this_round: Sequence[Mapping[str, Any]],
    ok_member_ids: set[str],
    verdicts_by_member: Mapping[str, Sequence[Mapping[str, Any]]],
    user_decided_finding_ids: set[str],
    re_review_severities: set[str],
) -> VerdictResolutionResult:
    """Resolve Round 2+ prior_finding_verdicts with authoritative owner-reviewer precedence
    and split-brain-free unified peer fallback (spec.md §9).
    """
    res = VerdictResolutionResult()

    # Build combined map for ancestor walks including new findings from this round
    combined_by_id: dict[str, Mapping[str, Any]] = dict(all_findings_by_id)
    for nf in new_findings_this_round:
        combined_by_id[str(nf["finding_id"])] = nf

    # 1. Server-enforced locked user decisions on newly raised findings
    for nf in new_findings_this_round:
        fid = str(nf["finding_id"])
        chain = ancestor_chain(fid, combined_by_id)
        if any(anc in user_decided_finding_ids for anc in chain):
            res.closed_updates.append((fid, "closed", "overridden_by_user_decision"))
            res.auto_closed_new_ids.add(fid)

    # Index kept non-auto-closed new findings by (member_id, reraises_id)
    replacements: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for nf in new_findings_this_round:
        fid = str(nf["finding_id"])
        if fid in res.auto_closed_new_ids:
            continue
        rid = nf.get("reraises_id")
        if isinstance(rid, str) and rid:
            replacements.setdefault((str(nf["member_id"]), rid), []).append(nf)

    # Index verdicts: member_id -> finding_id -> verdict status
    vmap: dict[str, dict[str, str]] = {}
    for mid, vlist in verdicts_by_member.items():
        if mid not in ok_member_ids:
            continue
        m_dict: dict[str, str] = {}
        for v in vlist:
            if isinstance(v, Mapping) and isinstance(v.get("finding_id"), str):
                m_dict[v["finding_id"]] = str(v.get("status") or "")
        vmap[mid] = m_dict

    # 2. Evaluate each prior open finding
    for pf in prior_open_findings:
        fid = str(pf["finding_id"])
        owner_mid = str(pf["member_id"])

        # Locked user decision always wins
        if any(anc in user_decided_finding_ids for anc in ancestor_chain(fid, combined_by_id)):
            res.closed_updates.append((fid, "closed", "overridden_by_user_decision"))
            continue

        if owner_mid in ok_member_ids:
            # Authoritative owner-reviewer verdict (prevents split-brain!)
            vstatus = vmap.get(owner_mid, {}).get(fid)
            if vstatus == "resolved":
                res.closed_updates.append((fid, "closed", "reviewer_confirmed"))
            elif vstatus == "superseded_by_new":
                reps = replacements.get((owner_mid, fid)) or []
                if reps:
                    has_blocking = any(str(r["severity"]) in re_review_severities for r in reps)
                    reason = "superseded" if has_blocking else "superseded_downgraded"
                    res.closed_updates.append((fid, "superseded", reason))
                else:
                    # Missing replacement falls back to still_open
                    res.still_open_marked_ids.add(fid)
            elif vstatus == "still_open":
                res.still_open_marked_ids.add(fid)
            else:
                # Omitted -> stays open (no closure by silence!)
                pass
        else:
            # Unified peer fallback on same round when owner_mid did NOT return OK
            ok_peers = sorted(m for m in ok_member_ids if m != owner_mid)
            if not ok_peers:
                continue
            peer_statuses = [vmap.get(p, {}).get(fid) for p in ok_peers]
            if all(st == "resolved" for st in peer_statuses):
                res.closed_updates.append((fid, "closed", "reviewer_confirmed_peer"))
            elif any(st == "still_open" for st in peer_statuses):
                res.still_open_marked_ids.add(fid)
            else:
                # Check if >= 1 OK peer marked superseded_by_new with a valid kept replacement
                valid_peer_reps: list[Mapping[str, Any]] = []
                for p in ok_peers:
                    if vmap.get(p, {}).get(fid) == "superseded_by_new":
                        valid_peer_reps.extend(replacements.get((p, fid)) or [])
                if valid_peer_reps:
                    has_blocking = any(
                        str(r["severity"]) in re_review_severities for r in valid_peer_reps
                    )
                    reason = "superseded_peer" if has_blocking else "superseded_downgraded"
                    res.closed_updates.append((fid, "superseded", reason))

    return res


def detect_pause_triggers(
    *,
    open_blockers: Sequence[Mapping[str, Any]],
    all_findings_by_id: Mapping[str, Mapping[str, Any]],
    dispositions: Sequence[Mapping[str, Any]],
    user_decided_finding_ids: set[str],
    still_open_marked_ids: set[str],
    round_num: int,
) -> tuple[str | None, list[dict[str, Any]]]:
    """Detect user_decision, verified disputed_blocker, and verified deferred_blocker pause triggers."""
    latest_disp: dict[str, Mapping[str, Any]] = {}
    rejected_ever: set[str] = set()
    for d in dispositions:
        fid = str(d["finding_id"])
        latest_disp[fid] = d
        if str(d["status"]) == "rejected":
            rejected_ever.add(fid)

    user_decision_hits: list[dict[str, Any]] = []
    disputed_hits: list[dict[str, Any]] = []
    deferred_hits: list[dict[str, Any]] = []

    for f in open_blockers:
        fid = str(f["finding_id"])
        chain = ancestor_chain(fid, all_findings_by_id)
        if any(anc in user_decided_finding_ids for anc in chain):
            continue

        verified = bool(f.get("evidence_verified"))
        if str(f.get("resolution_type")) == "user_decision":
            user_decision_hits.append(dict(f))
            continue

        if not verified:
            # Unverified findings cannot trigger disputed_blocker or deferred_blocker pauses
            continue

        # Disputed blocker check
        is_disputed = False
        if round_num >= 2 and fid in still_open_marked_ids and fid in rejected_ever:
            is_disputed = True
        elif any(anc in rejected_ever for anc in chain[1:]):
            # Walking cycle-free reraises_id ancestors to root hits an owner rejected disposition
            is_disputed = True
        if is_disputed:
            disputed_hits.append(dict(f))
            continue

        # Deferred verified blocker check
        ld = latest_disp.get(fid)
        if ld and str(ld.get("status")) == "deferred":
            deferred_hits.append(dict(f))

    combined = user_decision_hits + disputed_hits + deferred_hits
    if not combined:
        return None, []
    if user_decision_hits:
        reason = "user_decision"
    elif disputed_hits:
        reason = "disputed_blocker"
    else:
        reason = "deferred_blocker"
    return reason, combined


@dataclass
class ConvergenceOutcome:
    status: str
    recommended_action: str
    pause_reason: str | None = None
    retry_after_seconds: float | None = None
    increment_user_pauses: bool = False
    partial_failure: bool = False
    partial_failure_requires_user_disclosure: bool = False
    open_blockers_require_user_disclosure: bool = False
    pause_findings: list[dict[str, Any]] = field(default_factory=list)


def is_cost_cap_reached(
    cumulative_cost_usd: float, loop_guards: Mapping[str, Any]
) -> bool:
    """Return True iff loop_guards defines a positive max_review_cost_usd and reported cost reached it.

    Absent key (e.g., pre-upgrade snapshots) or null disables the cost cap.
    """
    cap = loop_guards.get("max_review_cost_usd")
    if cap is None or isinstance(cap, bool):
        return False
    try:
        cap_f = float(cap)
    except (TypeError, ValueError):
        return False
    return cap_f > 0.0 and float(cumulative_cost_usd) >= cap_f


@dataclass
class RetryTargets:
    """Members a retry may spawn, split by budget: deferred (rate-limit budget) and other
    (the round's single regular retry)."""

    deferred: list[str] = field(default_factory=list)
    other: list[str] = field(default_factory=list)


def effective_min_ok(
    snapshot_min_ok: int,
    roster_ids: Sequence[str],
    *,
    benched_ids: set[str] | frozenset[str],
    cooling_ids: set[str] | frozenset[str],
) -> int:
    """``max(1, min(snapshot_min_ok, roster members not benched and not COOLING))`` (plan §2)."""
    available = sum(1 for m in roster_ids if m not in benched_ids and m not in cooling_ids)
    return max(1, min(int(snapshot_min_ok), available))


def classify_retry_targets(
    latest_member_results: Sequence[Mapping[str, Any]],
    *,
    min_ok: int,
    include_timeouts: bool = False,
    benched_ids: set[str] | frozenset[str] = frozenset(),
) -> RetryTargets:
    """The one retry-target predicate shared by convergence and the retry path (plan §2.2).

    A ``TIMEOUT`` is a target iff ``include_timeouts`` or fewer than ``min_ok`` reviewers
    succeeded: a timeout that caused ``NEEDS_RETRY`` is always retried, and once enough
    reviewers succeeded, retrying one costs a whole timeout of quota only when asked for.
    Benched members are never targets, so they never drive ``NEEDS_RETRY``.
    """
    ok = sum(1 for r in latest_member_results if str(r.get("status")) == "OK")
    timeouts_count = include_timeouts or ok < min_ok
    out = RetryTargets()
    for r in latest_member_results:
        st = str(r.get("status"))
        mid = str(r.get("member_id"))
        if mid in benched_ids:
            continue
        if st in DEFERRED_MEMBER_STATUSES:
            out.deferred.append(mid)
        elif st in OTHER_RETRYABLE_MEMBER_STATUSES and (st != "TIMEOUT" or timeouts_count):
            out.other.append(mid)
    return out


def evaluate_convergence(
    *,
    mode: str,  # "round_complete" | "post_decision" | "disposition_fastpath"
    round_num: int,
    user_pauses: int,
    loop_guards: Mapping[str, Any],
    latest_member_results: Sequence[Mapping[str, Any]],
    round_retry_count: int,
    round_rate_limit_retries: int,
    open_blockers: Sequence[Mapping[str, Any]],
    all_findings_by_id: Mapping[str, Mapping[str, Any]],
    dispositions: Sequence[Mapping[str, Any]],
    user_decided_finding_ids: set[str],
    still_open_marked_ids: set[str] | None = None,
    fastpath_plan_modified: bool = False,
    cumulative_cost_usd: float = 0.0,
    benched_ids: set[str] | frozenset[str] = frozenset(),
    roster_ids: Sequence[str] | None = None,
) -> ConvergenceOutcome:
    """Evaluate exact spec.md §9 ordered convergence precedence.

    ``min_ok`` is the effective minimum (plan §2): benched and COOLING members are excluded, so
    the round that benches a member or puts it in cooldown is clamped too.
    """
    roster = list(roster_ids) if roster_ids is not None else [str(r.get("member_id")) for r in latest_member_results]
    cooling_ids = {str(r.get("member_id")) for r in latest_member_results if str(r.get("status")) == "COOLING"}
    min_ok = effective_min_ok(
        max(1, int(loop_guards.get("min_successful_reviewers", 1))),
        roster,
        benched_ids=benched_ids,
        cooling_ids=cooling_ids,
    )
    max_rounds = max(1, int(loop_guards.get("max_rounds", DEFAULT_MAX_ROUNDS)))
    max_user_pauses = int(loop_guards.get("max_user_pauses", 2))
    max_rl_retries = int(loop_guards.get("max_rate_limit_retries", 3))

    ok_results = [r for r in latest_member_results if str(r.get("status")) == "OK"]
    # A full-length TIMEOUT is likely to repeat and costs a whole timeout of quota each time.
    # Once enough reviewers succeeded, it no longer forces NEEDS_RETRY: the round proceeds
    # with partial_failure disclosed, and the caller may still retry it explicitly.
    targets = classify_retry_targets(latest_member_results, min_ok=min_ok, benched_ids=benched_ids)
    deferred_ids, other_ids = set(targets.deferred), set(targets.other)
    rl_failed = [r for r in latest_member_results if str(r.get("member_id")) in deferred_ids]
    other_retryable = [r for r in latest_member_results if str(r.get("member_id")) in other_ids]
    failed_any = [r for r in latest_member_results if str(r.get("status")) != "OK"]
    partial_failure = len(failed_any) > 0 and len(ok_results) > 0

    def _retry_outcome_if_available() -> ConvergenceOutcome | None:
        if rl_failed and round_rate_limit_retries < max_rl_retries:
            max_ra = max(
                (float(r.get("retry_after_s") or 0.0) for r in rl_failed),
                default=0.0,
            )
            return ConvergenceOutcome(
                status="NEEDS_RETRY",
                recommended_action="RETRY_AFTER",
                retry_after_seconds=max(max_ra, 30.0),
                partial_failure=partial_failure,
            )
        if other_retryable and round_retry_count == 0:
            return ConvergenceOutcome(
                status="NEEDS_RETRY",
                recommended_action="RETRY_FAILED_MEMBERS",
                partial_failure=partial_failure,
            )
        return None

    # Step 1: Availability + rate-limit/retry check (round completion only)
    if mode == "round_complete":
        if len(ok_results) < min_ok:
            retry_out = _retry_outcome_if_available()
            if retry_out is not None:
                return retry_out
            return ConvergenceOutcome(
                status="REVIEW_UNAVAILABLE",
                recommended_action="REVIEW_UNAVAILABLE",
                partial_failure=partial_failure,
            )

    # Step 2: Partial-failure retry BEFORE converging (all modes)
    if len(open_blockers) == 0:
        retry_out = _retry_outcome_if_available()
        if retry_out is not None:
            return retry_out

        # Step 3: Zero open blockers -> CONVERGED (or FINALIZE on modified fast-path)
        action = "FINALIZE" if (mode == "disposition_fastpath" and fastpath_plan_modified) else "CONVERGED"
        return ConvergenceOutcome(
            status="CONVERGED",
            recommended_action=action,
            partial_failure=partial_failure,
            partial_failure_requires_user_disclosure=partial_failure,
        )

    # Step 4: User decisions, disputed blockers & deferred verified blockers
    # (runs on round completion and disposition fastpath; post_decision skips straight to 5->6->7
    # unless a new pause trigger remains? Spec says post_decision runs 2->3->5->6->7!)
    if mode in ("round_complete", "disposition_fastpath") and user_pauses < max_user_pauses:
        pause_reason, pause_findings = detect_pause_triggers(
            open_blockers=open_blockers,
            all_findings_by_id=all_findings_by_id,
            dispositions=dispositions,
            user_decided_finding_ids=user_decided_finding_ids,
            still_open_marked_ids=still_open_marked_ids or set(),
            round_num=round_num,
        )
        if pause_reason is not None:
            return ConvergenceOutcome(
                status="AWAITING_USER_INPUT",
                recommended_action="ASK_USER",
                pause_reason=pause_reason,
                increment_user_pauses=True,
                partial_failure=partial_failure,
                pause_findings=pause_findings,
            )

    # Step 5: Hard round cap OR cumulative cost cap
    if round_num >= max_rounds or is_cost_cap_reached(cumulative_cost_usd, loop_guards):
        return ConvergenceOutcome(
            status="MAX_ROUNDS_REACHED",
            recommended_action="MAX_ROUNDS_REACHED",
            partial_failure=partial_failure,
            partial_failure_requires_user_disclosure=partial_failure,
            open_blockers_require_user_disclosure=True,
        )

    # Step 6: Diminishing returns (Round N >= 2 only; checks partial-failure retry FIRST!)
    if round_num >= 2:
        open_critical = sum(1 for f in open_blockers if str(f.get("severity")) == "critical")
        if open_critical == 0 and all(
            str(f.get("category")) in DIMINISHING_RETURNS_CATEGORIES for f in open_blockers
        ):
            retry_out = _retry_outcome_if_available()
            if retry_out is not None:
                return retry_out
            return ConvergenceOutcome(
                status="DIMINISHING_RETURNS",
                recommended_action="DIMINISHING_RETURNS",
                partial_failure=partial_failure,
                partial_failure_requires_user_disclosure=partial_failure,
                open_blockers_require_user_disclosure=True,
            )

    # Step 7: Otherwise ACTIVE
    return ConvergenceOutcome(
        status="ACTIVE",
        recommended_action="TRIAGE_AND_REVISE",
        partial_failure=partial_failure,
    )
