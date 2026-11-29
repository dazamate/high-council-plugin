"""Post-review impact summary aggregation & sanitized markdown scorecard renderer.

Implements the post-review impact scorecard (originally planned in the completed, since-removed
review-summary-and-max-rounds plan, §2.4):
- Connected-component deduplication under `reraises_id` (terminal blocker precedence + info-only components).
- Exact reconciled blocker & info accounting identities.
- Strict separation of reviewer-verified fixes, owner-reported incorporated improvements (with zero-diff sanity check),
  locked human user decisions (`decided_by_user`), and open/deferred/not-incorporated items.
- Honest reported-vs-unknown cost/token attribution and per-(round, attempt) active review seconds.
- Backslash-first `_md_inline` markdown-injection sanitizer and whole-line UTF-8 byte capping.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from typing import Any, Mapping, Sequence

from high_council.core.config import DEFAULT_MAX_ROUNDS
from high_council.server.evidence import SEVERITY_RANK
from high_council.server.guards import SYNTHETIC_MEMBER_STATUSES

BUG_ISSUE_CATEGORIES = frozenset({"correctness", "security", "performance", "edge_case"})
GAP_CATEGORIES = frozenset({"missing_requirement"})
CONTRADICTION_CATEGORIES = frozenset({"contradiction"})
ARCH_DESIGN_CATEGORIES = frozenset({"architecture", "maintainability", "alternative"})

REVIEWER_CONFIRMED_REASONS = frozenset({"reviewer_confirmed", "reviewer_confirmed_peer"})
USER_DECISION_REASONS = frozenset({"resolved_by_user_decision", "overridden_by_user_decision"})

_WS_RE = re.compile(r"\s+")
_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*):(?=//|\S)")

_MD_ESCAPE_CHARS = (
    ("\\", "\\\\"),  # MUST be first so user backslashes cannot cancel subsequent escapes!
    ("|", "\\|"),
    ("`", "\\`"),
    ("[", "\\["),
    ("]", "\\]"),
    ("(", "\\("),
    (")", "\\)"),
    ("*", "\\*"),
    ("_", "\\_"),
    ("~", "\\~"),
    ("<", "\\<"),
    (">", "\\>"),
)

COMPACT_BUCKET_JSON_CAP = 20
COMPACT_MARKDOWN_MAX_BYTES = 6144


def _md_inline(text: Any, *, max_raw_chars: int = 120) -> str:
    """Sanitize untrusted reviewer/owner text into safe single-line inline markdown.

    Truncates raw string BEFORE escaping so output never ends with a dangling backslash.
    """
    if text is None:
        return ""
    s = _WS_RE.sub(" ", str(text)).strip()
    if not s:
        return ""
    if max_raw_chars > 3 and len(s) > max_raw_chars:
        s = s[: max_raw_chars - 3].rstrip() + "..."
    elif max_raw_chars > 0 and len(s) > max_raw_chars:
        s = s[:max_raw_chars]

    # Neutralize image embed syntax, scheme: URIs, and protocol-relative // targets
    s = s.replace("![", "! [")
    s = _SCHEME_RE.sub(r"\1 :", s)
    s = s.replace("//", "/ /")

    # Escape backslash FIRST, then all markdown inline control chars
    for ch, rep in _MD_ESCAPE_CHARS:
        s = s.replace(ch, rep)

    # Escape leading block-level markers (#, >, -)
    if s.startswith("#"):
        s = "\\" + s
    elif s.startswith("-"):
        s = "\\" + s
    # Note: leading '>' was already escaped to '\>' above
    return s


def _connected_components(findings: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    by_id: dict[str, Mapping[str, Any]] = {str(f["finding_id"]): f for f in findings}
    adj: dict[str, set[str]] = {fid: set() for fid in by_id}
    for f in findings:
        fid = str(f["finding_id"])
        rid = f.get("reraises_id")
        if isinstance(rid, str) and rid in by_id and rid != fid:
            adj[fid].add(rid)
            adj[rid].add(fid)

    visited: set[str] = set()
    components: list[list[Mapping[str, Any]]] = []
    # Deterministic iteration order by (round, finding_id)
    ordered_ids = sorted(by_id.keys(), key=lambda x: (int(by_id[x]["round"]), x))
    for start in ordered_ids:
        if start in visited:
            continue
        stack = [start]
        comp_ids: list[str] = []
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            comp_ids.append(cur)
            for nb in adj[cur]:
                if nb not in visited:
                    stack.append(nb)
        comp = sorted((by_id[cid] for cid in comp_ids), key=lambda f: (int(f["round"]), str(f["finding_id"])))
        components.append(comp)
    return components


def _pack_bucket(
    items: list[dict[str, Any]], *, json_cap: int | None
) -> dict[str, Any]:
    total = len(items)
    if json_cap is not None and total > json_cap:
        return {"total": total, "truncated": True, "items": items[:json_cap]}
    return {"total": total, "truncated": False, "items": list(items)}


def build_review_summary(
    *,
    review: Mapping[str, Any],
    rounds: Sequence[Mapping[str, Any]],
    all_member_results: Sequence[Mapping[str, Any]],
    findings: Sequence[Mapping[str, Any]],
    dispositions: Sequence[Mapping[str, Any]],
    user_decisions: Sequence[Mapping[str, Any]],
    compact_json: bool = True,
) -> dict[str, Any]:
    """Build reconciled structured `review_summary` dictionary."""
    status = str(review["status"])
    summary_stage = "final" if status == "FINALIZED" else "preliminary"
    lg_snap = json.loads(review.get("loop_guards_snapshot_json") or "{}")
    max_rounds = int(lg_snap.get("max_rounds", DEFAULT_MAX_ROUNDS))
    cur_round = int(review.get("round") or 1)
    fin_from = review.get("finalized_from_status")

    stop_reason: str | None = None
    if (status == "MAX_ROUNDS_REACHED" or fin_from == "MAX_ROUNDS_REACHED") and cur_round < max_rounds:
        stop_reason = "cost_cap"

    # Latest disposition per finding_id (highest round wins)
    latest_disp: dict[str, Mapping[str, Any]] = {}
    for d in sorted(dispositions, key=lambda x: int(x.get("round") or 0)):
        latest_disp[str(d["finding_id"])] = d

    # Map finding_id -> locked user decision text
    decision_text_by_fid: dict[str, str] = {}
    for ud in user_decisions:
        txt = str(ud.get("decision") or "").strip()
        for fid in ud.get("finding_ids") or []:
            decision_text_by_fid[str(fid)] = txt

    # Round plan_hash lookup for zero-diff sanity check on accepted info findings
    round_hash_by_num: dict[int, str] = {
        int(r["round"]): str(r.get("plan_hash") or "") for r in rounds
    }
    final_plan_hash = str(review.get("finalized_plan_hash") or review.get("plan_hash") or "")

    # Connected-component analysis
    components = _connected_components(findings)

    bugs_solved: list[dict[str, Any]] = []
    gaps_filled: list[dict[str, Any]] = []
    contradictions_solved: list[dict[str, Any]] = []
    arch_fixes_verified: list[dict[str, Any]] = []
    improvements_incorporated: list[dict[str, Any]] = []
    decided_by_user_items: list[dict[str, Any]] = []
    open_or_deferred_items: list[dict[str, Any]] = []
    suggestions_not_incorporated: list[dict[str, Any]] = []

    blockers_raised = 0
    blockers_resolved = 0
    blockers_open = 0
    blockers_downgraded = 0
    blockers_decided_by_user = 0
    blockers_rejected_unverified = 0
    blockers_out_of_scope = 0

    info_total = 0
    info_incorporated = 0
    info_accepted_unchanged = 0
    info_rejected = 0
    info_deferred = 0
    info_untracked = 0

    for comp in components:
        blocker_members = [m for m in comp if str(m["state"]) != "info"]
        if blocker_members:
            blockers_raised += 1
            rep = blocker_members[0]  # earliest blocking member
            max_sev = min(
                (str(m["severity"]) for m in blocker_members),
                key=lambda sv: SEVERITY_RANK.get(sv, 99),
            )
            cat = str(rep["category"])
            terminals = [m for m in blocker_members if str(m["state"]) in ("open", "closed")]

            if not terminals:
                outcome = "downgraded_to_info"
                resolution_label = "superseded_downgraded"
            else:
                # Worst-of-terminals precedence:
                # 0: open, 1: rejected_unverified, 2: out_of_scope (code review file deleted or
                # renamed), 3: decided_by_user, 4: resolved
                rank_outcome: list[tuple[int, str, str, Mapping[str, Any]]] = []
                for t in terminals:
                    tst = str(t["state"])
                    cr = str(t.get("closed_reason") or "")
                    if tst == "open":
                        ld = latest_disp.get(str(t["finding_id"]))
                        res_lbl = "deferred" if (ld and str(ld.get("status")) == "deferred") else "open"
                        rank_outcome.append((0, "open", res_lbl, t))
                    elif cr == "owner_rejected_unverified":
                        rank_outcome.append((1, "rejected_unverified", cr, t))
                    elif cr == "out_of_scope":
                        rank_outcome.append((2, "out_of_scope", cr, t))
                    elif cr in USER_DECISION_REASONS:
                        rank_outcome.append((3, "decided_by_user", cr, t))
                    elif cr in REVIEWER_CONFIRMED_REASONS:
                        rank_outcome.append((4, "resolved", cr, t))
                    else:
                        rank_outcome.append((0, "open", cr or "open", t))
                rank_outcome.sort(key=lambda x: x[0])
                _, outcome, resolution_label, _win = rank_outcome[0]

            entry: dict[str, Any] = {
                "finding_id": str(rep["finding_id"]),
                "severity": max_sev,
                "category": cat,
                "member_id": str(rep["member_id"]),
                "title": str(rep["title"]),
                "resolution": resolution_label,
            }

            if outcome == "resolved":
                blockers_resolved += 1
                if cat in BUG_ISSUE_CATEGORIES:
                    bugs_solved.append(entry)
                elif cat in GAP_CATEGORIES:
                    gaps_filled.append(entry)
                elif cat in CONTRADICTION_CATEGORIES:
                    contradictions_solved.append(entry)
                else:
                    arch_fixes_verified.append(entry)
            elif outcome == "decided_by_user":
                blockers_decided_by_user += 1
                dec_txt = ""
                for m in reversed(comp):
                    if str(m["finding_id"]) in decision_text_by_fid:
                        dec_txt = decision_text_by_fid[str(m["finding_id"])]
                        break
                entry["user_decision"] = (
                    (dec_txt[:197].rstrip() + "...")
                    if (compact_json and len(dec_txt) > 200)
                    else dec_txt
                )
                decided_by_user_items.append(entry)
            elif outcome == "open":
                blockers_open += 1
                open_or_deferred_items.append(entry)
            elif outcome == "rejected_unverified":
                blockers_rejected_unverified += 1
                open_or_deferred_items.append(entry)
            elif outcome == "out_of_scope":
                blockers_out_of_scope += 1
                open_or_deferred_items.append(entry)
            elif outcome == "downgraded_to_info":
                blockers_downgraded += 1
                open_or_deferred_items.append(entry)
        else:
            # Info-only component: count once using latest-round member's latest disposition
            info_total += 1
            rep = comp[-1]
            fid = str(rep["finding_id"])
            # Find latest disposition across members in component
            disp: Mapping[str, Any] | None = None
            for m in reversed(comp):
                d_cand = latest_disp.get(str(m["finding_id"]))
                if d_cand is not None:
                    disp = d_cand
                    break

            entry_info: dict[str, Any] = {
                "finding_id": fid,
                "severity": str(rep["severity"]),
                "category": str(rep["category"]),
                "member_id": str(rep["member_id"]),
                "title": str(rep["title"]),
                "resolution": "untracked",
            }
            if disp is None:
                info_untracked += 1
                entry_info["resolution"] = "untracked"
                suggestions_not_incorporated.append(entry_info)
            else:
                dst = str(disp.get("status") or "").lower()
                if dst == "accepted":
                    raised_hash = round_hash_by_num.get(int(rep["round"]), "")
                    if raised_hash and final_plan_hash and raised_hash == final_plan_hash:
                        info_accepted_unchanged += 1
                        entry_info["resolution"] = "accepted_plan_unchanged"
                        suggestions_not_incorporated.append(entry_info)
                    else:
                        info_incorporated += 1
                        entry_info["resolution"] = "incorporated_owner_reported"
                        improvements_incorporated.append(entry_info)
                elif dst == "rejected":
                    info_rejected += 1
                    entry_info["resolution"] = "rejected"
                    suggestions_not_incorporated.append(entry_info)
                elif dst == "deferred":
                    info_deferred += 1
                    entry_info["resolution"] = "deferred"
                    suggestions_not_incorporated.append(entry_info)
                else:
                    info_untracked += 1
                    entry_info["resolution"] = "untracked"
                    suggestions_not_incorporated.append(entry_info)

    # Cumulative stats across ALL attempts in round_member_results
    rounds_started = len(rounds)
    rounds_completed = sum(1 for r in rounds if str(r.get("status")) == "COMPLETED")
    created_at = float(review.get("created_at") or 0.0)
    updated_at = float(review.get("updated_at") or created_at)
    elapsed_submit_to_update = round(max(0.0, updated_at - created_at), 1)

    # Per-(round, attempt) max duration -> active parallel review time (includes retries!)
    attempt_max_dur: dict[tuple[int, int], float] = {}
    reviewer_cum_s = 0.0
    cost_usd_reported = 0.0
    cost_reported_attempts = 0
    # Synthetic BENCHED/COOLING rows record a member that was held back; nothing was spawned.
    spawned_results = [mr for mr in all_member_results if str(mr.get("status")) not in SYNTHETIC_MEMBER_STATUSES]
    total_attempts = len(spawned_results)

    tok_in = 0
    tok_out = 0
    tok_think = 0
    tok_reported_attempts = 0

    per_rev_map: dict[str, dict[str, Any]] = {}
    members_seen_cost: set[str] = set()
    all_members_seen: set[str] = set()

    # Pre-seed from roster snapshot so silent members appear too
    try:
        for m in json.loads(review.get("roster_snapshot_json") or "[]"):
            mid = str(m["id"])
            all_members_seen.add(mid)
            per_rev_map[mid] = {
                "member_id": mid,
                "rounds_ok": 0,
                "rounds_failed": 0,
                "findings_raised": 0,
                "blockers_raised": 0,
                "duration_s": 0.0,
                "cost_usd_reported": None,
            }
    except (ValueError, TypeError):
        pass

    for mr in all_member_results:
        mid = str(mr["member_id"])
        all_members_seen.add(mid)
        slot = per_rev_map.setdefault(
            mid,
            {
                "member_id": mid,
                "rounds_ok": 0,
                "rounds_failed": 0,
                "findings_raised": 0,
                "blockers_raised": 0,
                "duration_s": 0.0,
                "cost_usd_reported": None,
            },
        )
        if str(mr.get("status")) == "OK":
            slot["rounds_ok"] += 1
        elif str(mr.get("status")) not in ("RUNNING", *SYNTHETIC_MEMBER_STATUSES):
            slot["rounds_failed"] += 1

        dur = mr.get("duration_s")
        if isinstance(dur, (int, float)):
            dval = float(dur)
            reviewer_cum_s += dval
            slot["duration_s"] = round(slot["duration_s"] + dval, 2)
            key = (int(mr["round"]), int(mr["attempt"]))
            if dval > attempt_max_dur.get(key, 0.0):
                attempt_max_dur[key] = dval

        cost = mr.get("cost_usd")
        if isinstance(cost, (int, float)):
            cval = float(cost)
            cost_usd_reported += cval
            cost_reported_attempts += 1
            members_seen_cost.add(mid)
            prev_c = slot["cost_usd_reported"] or 0.0
            slot["cost_usd_reported"] = round(prev_c + cval, 4)

        has_tok = False
        if isinstance(mr.get("input_tokens"), int):
            tok_in += int(mr["input_tokens"])
            has_tok = True
        if isinstance(mr.get("output_tokens"), int):
            tok_out += int(mr["output_tokens"])
            has_tok = True
        if isinstance(mr.get("thinking_tokens"), int):
            tok_think += int(mr["thinking_tokens"])
            has_tok = True
        if has_tok:
            tok_reported_attempts += 1

    # Count raw findings raised per reviewer
    for f in findings:
        mid = str(f["member_id"])
        slot = per_rev_map.setdefault(
            mid,
            {
                "member_id": mid,
                "rounds_ok": 0,
                "rounds_failed": 0,
                "findings_raised": 0,
                "blockers_raised": 0,
                "duration_s": 0.0,
                "cost_usd_reported": None,
            },
        )
        slot["findings_raised"] += 1
        if str(f["state"]) != "info":
            slot["blockers_raised"] += 1

    members_without_cost = sorted(all_members_seen - members_seen_cost)
    review_active_seconds = round(sum(attempt_max_dur.values()), 1)

    jcap = COMPACT_BUCKET_JSON_CAP if compact_json else None
    return {
        "summary_stage": summary_stage,
        "final_status": status,
        "finalized_from_status": fin_from,
        "stop_reason": stop_reason,
        "stats": {
            "rounds_started": rounds_started,
            "rounds_completed": rounds_completed,
            "max_rounds": max_rounds,
            "elapsed_seconds_submit_to_last_update": elapsed_submit_to_update,
            "review_active_seconds": review_active_seconds,
            "reviewer_cumulative_seconds": round(reviewer_cum_s, 1),
            "cost_usd_reported": round(cost_usd_reported, 4),
            "cost_reported_attempts": cost_reported_attempts,
            "total_attempts": total_attempts,
            "members_without_cost": members_without_cost,
            "tokens_reported": {
                "input": tok_in,
                "output": tok_out,
                "thinking": tok_think,
                "reported_attempts": tok_reported_attempts,
                "total_attempts": total_attempts,
            },
            "per_reviewer": [per_rev_map[k] for k in sorted(per_rev_map.keys())],
            "counts": {
                "total_logical_findings": blockers_raised + info_total,
                "blockers_raised": blockers_raised,
                "blockers_resolved": blockers_resolved,
                "blockers_open": blockers_open,
                "blockers_downgraded": blockers_downgraded,
                "blockers_decided_by_user": blockers_decided_by_user,
                "blockers_rejected_unverified": blockers_rejected_unverified,
                "blockers_out_of_scope": blockers_out_of_scope,
                "bugs_solved": len(bugs_solved),
                "gaps_filled": len(gaps_filled),
                "contradictions_solved": len(contradictions_solved),
                "architecture_fixes_verified": len(arch_fixes_verified),
                "info_total": info_total,
                "info_incorporated_owner_reported": info_incorporated,
                "info_accepted_plan_unchanged": info_accepted_unchanged,
                "info_rejected": info_rejected,
                "info_deferred": info_deferred,
                "info_untracked": info_untracked,
                "user_decisions_locked": len(user_decisions),
            },
        },
        "impact_breakdown": {
            "bugs_and_issues_solved": _pack_bucket(bugs_solved, json_cap=jcap),
            "gaps_filled": _pack_bucket(gaps_filled, json_cap=jcap),
            "contradictions_solved": _pack_bucket(contradictions_solved, json_cap=jcap),
            "architecture_and_design_fixes_verified": _pack_bucket(arch_fixes_verified, json_cap=jcap),
            "improvements_incorporated_owner_reported": _pack_bucket(improvements_incorporated, json_cap=jcap),
            "decided_by_user": _pack_bucket(decided_by_user_items, json_cap=jcap),
            "open_or_deferred_items": _pack_bucket(open_or_deferred_items, json_cap=jcap),
            "suggestions_not_incorporated": _pack_bucket(suggestions_not_incorporated, json_cap=jcap),
        },
    }


def _format_cost_line(stats: Mapping[str, Any]) -> str:
    reported = float(stats.get("cost_usd_reported") or 0.0)
    rep_att = int(stats.get("cost_reported_attempts") or 0)
    tot_att = int(stats.get("total_attempts") or 0)
    without = list(stats.get("members_without_cost") or [])
    if rep_att == 0:
        return "not reported by participating providers"
    if without or rep_att < tot_att:
        missing_str = ", ".join(without) if without else "some attempts"
        return f">= ${reported:.4f} ({rep_att}/{tot_att} attempts reported; {missing_str} do not report cost)"
    return f"${reported:.4f}"


def _render_card_with_limit(
    summary: Mapping[str, Any],
    *,
    bullets_per_bucket: int | None,
    heading: str,
    transcript_path: str | None,
    disclosures: Sequence[str],
) -> str:
    stats = summary["stats"]
    counts = stats["counts"]
    impact = summary["impact_breakdown"]
    stage = summary.get("summary_stage", "final")
    final_status = summary.get("final_status", "")
    fin_from = summary.get("finalized_from_status")
    stop_reason = summary.get("stop_reason")

    lines: list[str] = []
    lines.append(heading)
    if stage == "preliminary":
        lines.append("> Preliminary summary (pending `council_finalize`).")
    status_line = f"`{final_status}`"
    if fin_from:
        status_line += f" (from `{fin_from}`)"
    if stop_reason == "cost_cap":
        status_line += " — stopped by `max_review_cost_usd` cap"
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("| :--- | :--- |")
    lines.append(f"| **Outcome** | {status_line} |")
    lines.append(
        f"| **Rounds** | {int(stats['rounds_completed'])} completed / {int(stats['rounds_started'])} started (cap {int(stats['max_rounds'])}) |"
    )
    lines.append(
        f"| **Blockers (verified solved / raised)** | {int(counts['blockers_resolved'])} / {int(counts['blockers_raised'])} "
        f"(open: {int(counts['blockers_open'])}, decided by you: {int(counts['blockers_decided_by_user'])}, "
        f"downgraded: {int(counts['blockers_downgraded'])}, unverified rejected: {int(counts['blockers_rejected_unverified'])}"
        + (f", out of scope: {int(counts.get('blockers_out_of_scope', 0))}" if counts.get("blockers_out_of_scope") else "")
        + ") |"
    )
    lines.append(
        f"| **Verified Fixes Breakdown** | Bugs/issues: {int(counts['bugs_solved'])} · "
        f"Gaps filled: {int(counts['gaps_filled'])} · "
        f"Contradictions: {int(counts['contradictions_solved'])} · "
        f"Architecture/design: {int(counts['architecture_fixes_verified'])} |"
    )
    lines.append(
        f"| **Improvements Incorporated (owner-reported)** | {int(counts['info_incorporated_owner_reported'])} / {int(counts['info_total'])} "
        f"(rejected: {int(counts['info_rejected'])}, deferred: {int(counts['info_deferred'])}, "
        f"artifact unchanged: {int(counts['info_accepted_plan_unchanged'])}, untracked: {int(counts['info_untracked'])}) |"
    )
    lines.append(
        f"| **Active Review Time** | {float(stats['review_active_seconds']):.1f}s "
        f"(cumulative reviewer: {float(stats['reviewer_cumulative_seconds']):.1f}s; "
        f"elapsed submit→final: {float(stats['elapsed_seconds_submit_to_last_update']):.1f}s) |"
    )
    lines.append(f"| **Reported Cost** | {_format_cost_line(stats)} |")
    lines.append("")

    if disclosures:
        for disc in disclosures:
            lines.append(f"> **Disclosure:** {disc}")
        lines.append("")

    bucket_specs = (
        ("bugs_and_issues_solved", "Bugs & Issues Solved (Reviewer-Verified)"),
        ("gaps_filled", "Gaps Filled (Reviewer-Verified)"),
        ("contradictions_solved", "Contradictions Solved (Reviewer-Verified)"),
        ("architecture_and_design_fixes_verified", "Architecture & Design Fixes (Reviewer-Verified)"),
        (
            "improvements_incorporated_owner_reported",
            "Improvements & Features Incorporated (Owner-Reported, Not Reviewer-Verified)",
        ),
        ("decided_by_user", "Decided by You"),
        ("open_or_deferred_items", "Open, Deferred, or Unverified Blockers"),
        ("suggestions_not_incorporated", "Suggestions Not Incorporated"),
    )

    if bullets_per_bucket is None or bullets_per_bucket > 0:
        for bkey, heading in bucket_specs:
            b = impact.get(bkey) or {}
            total = int(b.get("total") or 0)
            items = list(b.get("items") or [])
            if total == 0:
                continue
            lines.append(f"### {heading} ({total})")
            shown = items if bullets_per_bucket is None else items[:bullets_per_bucket]
            for it in shown:
                fid = _md_inline(it.get("finding_id"), max_raw_chars=40)
                sev = _md_inline(it.get("severity"), max_raw_chars=16)
                cat = _md_inline(it.get("category"), max_raw_chars=32)
                title = _md_inline(it.get("title"), max_raw_chars=120)
                if bkey == "decided_by_user":
                    dec_max = 200 if bullets_per_bucket is not None else 0
                    dec = _md_inline(it.get("user_decision"), max_raw_chars=dec_max)
                    suffix = f" — Decision: {dec}" if dec else ""
                    lines.append(f"- `{fid}` [{sev}/{cat}]: {title}{suffix}")
                elif bkey == "suggestions_not_incorporated":
                    res = str(it.get("resolution") or "untracked")
                    lbl = "accepted — artifact not updated in this review" if res == "accepted_plan_unchanged" else res
                    lines.append(f"- `{fid}` [{sev}/{cat}; {lbl}]: {title}")
                elif bkey == "open_or_deferred_items":
                    res = _md_inline(it.get("resolution"), max_raw_chars=32)
                    lines.append(f"- `{fid}` [{sev}/{cat}; {res}]: {title}")
                else:
                    lines.append(f"- `{fid}` [{sev}/{cat}]: {title}")
            rem = total - len(shown)
            if rem > 0:
                lines.append(f"- *+{rem} more — see full transcript*")
            lines.append("")

    if transcript_path:
        lines.append(f"Full transcript: `{transcript_path}`")
    return "\n".join(lines).rstrip() + "\n"


def render_summary_markdown(
    summary: Mapping[str, Any],
    *,
    compact: bool = True,
    max_bytes: int = COMPACT_MARKDOWN_MAX_BYTES,
    heading: str = "## High Council Review Summary",
    transcript_path: str | None = None,
    disclosures: Sequence[str] = (),
) -> str:
    """Render sanitized summary markdown.

    When compact=True, enforces max_bytes (UTF-8) via whole-line degradation
    (8 -> 4 -> 2 -> 0 bullets per bucket), never slicing text mid-escape or mid-character.
    """
    if not compact:
        return _render_card_with_limit(
            summary,
            bullets_per_bucket=None,
            heading=heading,
            transcript_path=transcript_path,
            disclosures=disclosures,
        )

    for limit in (8, 4, 2, 0):
        rendered = _render_card_with_limit(
            summary,
            bullets_per_bucket=limit,
            heading=heading,
            transcript_path=transcript_path,
            disclosures=disclosures,
        )
        if len(rendered.encode("utf-8")) <= max_bytes:
            return rendered

    # Even counts-only exceeded a tiny custom max_bytes; return counts-only without mid-char slicing
    return rendered
