"""Human-readable markdown transcript writer (0700 dir, 0600 file permissions)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence


def _iso_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def render_transcript_markdown(
    *,
    review: Mapping[str, Any],
    rounds: Sequence[Mapping[str, Any]],
    member_results_by_round: Mapping[int, Sequence[Mapping[str, Any]]],
    findings: Sequence[Mapping[str, Any]],
    dispositions: Sequence[Mapping[str, Any]],
    user_decisions: Sequence[Mapping[str, Any]],
    verdict_mismatch_notes: Sequence[str] = (),
    summary_markdown: str | None = None,
) -> str:
    lines: list[str] = []
    lines.append(f"# High Council Review: `{review['review_id']}`")
    lines.append("")
    lines.append(f"- **Kind:** `{review['kind']}`")
    lines.append(f"- **Status:** `{review['status']}`")
    if review.get("finalized_from_status"):
        lines.append(f"- **Finalized From:** `{review['finalized_from_status']}`")
    if review.get("pause_reason"):
        lines.append(f"- **Pause Reason:** `{review['pause_reason']}`")
    if review.get("skip_reason"):
        lines.append(f"- **Skip Reason:** {review['skip_reason']}")
    lines.append(f"- **Plan:** `{review.get('plan_path') or review['canonical_plan_key']}`")
    lines.append(f"- **Round:** {review['round']}")
    lines.append(f"- **Requester Model:** `{review.get('requester_model') or 'unresolved'}`")
    lines.append(f"- **Created:** {_iso_ts(review.get('created_at'))}")
    lines.append(f"- **Updated:** {_iso_ts(review.get('updated_at'))}")
    lines.append("")

    if summary_markdown and summary_markdown.strip():
        lines.append(summary_markdown.strip())
        lines.append("")

    if verdict_mismatch_notes:
        lines.append("## Verdict Notes")
        for note in verdict_mismatch_notes:
            lines.append(f"- {note}")
        lines.append("")

    for rnd in rounds:
        rnum = int(rnd["round"])
        lines.append(f"## Round {rnum} (`{rnd['status']}`)")
        if rnd.get("change_summary"):
            lines.append(f"> Owner change summary: {rnd['change_summary']}")
        lines.append("")
        mres = member_results_by_round.get(rnum) or []
        if mres:
            lines.append("| Member | Attempt | Status | Verdict | Duration (s) | Cost ($) |")
            lines.append("| :--- | :---: | :--- | :--- | ---: | ---: |")
            for m in mres:
                dur = f"{m['duration_s']:.2f}" if m.get("duration_s") is not None else "-"
                cost = f"{m['cost_usd']:.4f}" if m.get("cost_usd") is not None else "-"
                lines.append(
                    f"| `{m['member_id']}` | {m['attempt']} | `{m['status']}` | `{m.get('verdict') or '-'}` | {dur} | {cost} |"
                )
            lines.append("")

        r_findings = [f for f in findings if int(f["round"]) == rnum]
        if r_findings:
            lines.append(f"### Findings (Round {rnum})")
            for f in r_findings:
                ev_flag = "verified" if f.get("evidence_verified") else "UNVERIFIED"
                lines.append(
                    f"- **`{f['finding_id']}`** [{f['severity']}/{f['category']}] "
                    f"({f['state']}; {ev_flag}; by `{f['member_id']}`): **{f['title']}**"
                )
                lines.append(f"  - Location: `{f['location']}`")
                if f.get("evidence_quote"):
                    lines.append(f"  - Evidence (`{f['evidence_kind']}`): `{f['evidence_quote'][:240]}`")
                lines.append(f"  - Details: {f['details']}")
                lines.append(f"  - Suggestion: {f['suggestion']}")
                if f.get("closed_reason"):
                    lines.append(
                        f"  - Closed: `{f['closed_reason']}` (round {f.get('closed_by_round')})"
                    )
            lines.append("")

    if dispositions:
        lines.append("## Owner Dispositions")
        for d in dispositions:
            lines.append(
                f"- Round {d['round']} `{d['finding_id']}`: **{d['status']}**"
                + (f" — {d['reason']}" if d.get("reason") else "")
            )
        lines.append("")

    if user_decisions:
        lines.append("## Locked User Decisions")
        for ud in user_decisions:
            fids = ", ".join(f"`{x}`" for x in (ud.get("finding_ids") or []))
            verified = "verified" if ud.get("approval_verified") else "unverified-advisory"
            lines.append(
                f"- Round {ud['round']} ({verified}; {fids}): **{ud['question']}** -> {ud['decision']}"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_transcript_file(transcript_dir: str, review_id: str, markdown: str) -> str:
    """Atomically write markdown transcript with 0700 dir and 0600 file permissions."""
    base = Path(os.path.expanduser(transcript_dir))
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(str(base), 0o700)
    except OSError:
        pass
    out_path = base / f"{review_id}.md"
    tmp_path = base / f".{review_id}.md.tmp"
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(markdown)
    except Exception:
        try:
            os.unlink(str(tmp_path))
        except OSError:
            pass
        raise
    os.replace(str(tmp_path), str(out_path))
    try:
        os.chmod(str(out_path), 0o600)
    except OSError:
        pass
    return str(out_path)
