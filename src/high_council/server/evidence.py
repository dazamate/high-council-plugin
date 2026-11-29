"""Structured reviewer output normalization, evidence verification, sorting & capping.

Follows spec.md §8 exact execution order:
1. Normalize non-quote text lengths (do NOT truncate evidence.quote yet).
2. Downgrade invalid user_decision findings.
3. Validate reraises_id against same-review prior rounds (cycle-free).
4. Verify structured evidence (verbatim-first preserving literal `...`, kind-aware normalization).
5. Truncate stored evidence.quote to <= 1000 chars.
6. Sort severity-first (severity_rank, has_valid_reraises_id desc, evidence_verified desc) and cap at 30.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from high_council.core.pathmatch import PathValidationError, validate_evidence_path

SEVERITY_RANK: dict[str, int] = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
}

VALID_VERDICTS = frozenset({"approve", "approve_with_notes", "revise"})
VALID_SEVERITIES = frozenset(SEVERITY_RANK.keys())
VALID_CATEGORIES = frozenset(
    {
        "correctness",
        "contradiction",
        "security",
        "architecture",
        "missing_requirement",
        "performance",
        "maintainability",
        "edge_case",
        "alternative",
    }
)
VALID_RESOLUTION_TYPES = frozenset({"objective_fix", "user_decision"})
VALID_EVIDENCE_KINDS = frozenset({"plan_quote", "section_anchor", "workspace_code"})

_SMART_TRANS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
    }
)
_WHITESPACE_RE = re.compile(r"\s+")
_HEADING_PREFIX_RE = re.compile(r"^#+\s*")
_ELLIPSIS_SPLIT_RE = re.compile(r"(?:\.\.\.|\u2026)+")
_FENCE_RE = re.compile(r"^```[^\n]*\n?(.*?)\n?```$", re.DOTALL)


def normalize_prose(text: str, *, strip_heading_prefix: bool = False) -> str:
    """Normalize plan_quote / section_anchor text (strips markdown emphasis & table pipes)."""
    s = text.translate(_SMART_TRANS)
    if strip_heading_prefix:
        s = _HEADING_PREFIX_RE.sub("", s.strip())
    # Strip markdown emphasis tokens and inline code ticks
    s = s.replace("**", "").replace("__", "").replace("`", "")
    # Strip leading/trailing markdown table pipes on each line
    lines = []
    for line in s.splitlines():
        l = line.strip()
        if l.startswith("|"):
            l = l.lstrip("|")
        if l.endswith("|"):
            l = l.rstrip("|")
        lines.append(l)
    s = " ".join(lines)
    return _WHITESPACE_RE.sub(" ", s).strip()


def normalize_code(text: str) -> str:
    """Normalize workspace_code text WITHOUT stripping __, **, or | inside code."""
    s = text.translate(_SMART_TRANS).strip()
    m = _FENCE_RE.match(s)
    if m:
        s = m.group(1)
    elif len(s) >= 2 and s.startswith("`") and s.endswith("`") and "`" not in s[1:-1]:
        s = s[1:-1]
    return _WHITESPACE_RE.sub(" ", s).strip()


def _extract_headings(text: str) -> list[str]:
    headings: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            norm = normalize_prose(stripped, strip_heading_prefix=True).lower()
            if norm:
                headings.append(norm)
    return headings


def _match_quote_verbatim_or_ellipsis(
    raw_quote: str,
    target_norm: str,
    *,
    normalizer: Any,
    min_chars: int,
    segment_min_chars: int,
) -> bool:
    """Verbatim-first match preserving literal `...`; falls back to ordered ellipsis-split."""
    full_norm = normalizer(raw_quote)
    if len(full_norm) >= min_chars and full_norm in target_norm:
        return True

    # Ellipsis-split fallback ONLY if verbatim match missed
    if "..." not in raw_quote and "\u2026" not in raw_quote:
        return False

    raw_segments = _ELLIPSIS_SPLIT_RE.split(raw_quote)
    segments = [normalizer(seg) for seg in raw_segments]
    segments = [seg for seg in segments if seg]
    if not segments:
        return False
    if any(len(seg) < segment_min_chars for seg in segments):
        return False
    if sum(len(seg) for seg in segments) < min_chars:
        return False

    pos = 0
    for seg in segments:
        idx = target_norm.find(seg, pos)
        if idx < 0:
            return False
        pos = idx + len(seg)
    return True


_GUTTER_RE = re.compile(r"^[+\- ]?\s*(\d+)\s*\|\s?(.*)$")


def strip_line_gutter(quote: str) -> tuple[str, int | None]:
    """Strip a leading ``NNNNN| `` gutter (as the code review prompt renders it) when every
    non-empty quoted line carries one and the numbers are consecutive. Returns (quote, first line)."""
    lines = quote.splitlines()
    parsed = []
    for ln in lines:
        if not ln.strip():
            parsed.append(None)
            continue
        m = _GUTTER_RE.match(ln)
        if not m:
            return quote, None
        parsed.append((int(m.group(1)), m.group(2)))
    nums = [p[0] for p in parsed if p is not None]
    if not nums or any(b != a + 1 for a, b in zip(nums, nums[1:])):
        return quote, None
    return "\n".join("" if p is None else p[1] for p in parsed), nums[0]


def normalize_evidence_path(evidence_path: str, workspace_root: str) -> str:
    """Workspace-relative POSIX display path (``./x`` and absolute in-workspace paths collapse)."""
    p = evidence_path.replace("\\", "/")
    ws = os.path.realpath(workspace_root).replace(os.sep, "/")
    if p.startswith("/") and (p == ws or p.startswith(ws + "/")):
        p = p[len(ws) + 1:]
    norm = posixpath.normpath(p)
    return "" if norm == "." else norm


def _verify_workspace_code(
    quote: str,
    evidence_path: str | None,
    evidence_line: int | None,
    workspace_root: str,
    cfg: Mapping[str, Any],
    *,
    line_window: int,
    min_chars: int,
    segment_min_chars: int,
    snapshot_text: Callable[[str], str | None] | None = None,
) -> tuple[bool, int | None]:
    if not evidence_path or not isinstance(evidence_path, str):
        return False, None
    raw_content: str | None = None
    if snapshot_text is not None:
        # The round snapshot first, so a file deleted mid-round still verifies (plan §3).
        raw_content = snapshot_text(normalize_evidence_path(evidence_path, workspace_root))
    if raw_content is None:
        try:
            vp = validate_evidence_path(evidence_path, workspace_root, cfg)
        except PathValidationError:
            return False, None
        try:
            raw_content = open(vp.real_path, "r", encoding="utf-8", errors="replace").read()
        except OSError:
            return False, None

    lines = raw_content.splitlines()
    quote_lines = max(1, len(quote.splitlines()))

    def _find_first_line(search_lines: list[str], start_1based: int) -> int | None:
        # Try finding line number of the first non-empty normalized line/segment
        first_probe = normalize_code(quote.splitlines()[0]) if quote.splitlines() else normalize_code(quote)
        if "..." in first_probe:
            parts = [p.strip() for p in _ELLIPSIS_SPLIT_RE.split(first_probe) if p.strip()]
            first_probe = parts[0] if parts else first_probe
        if first_probe:
            for offset, ln in enumerate(search_lines):
                if first_probe in normalize_code(ln):
                    return start_1based + offset
        return start_1based

    # 1. If evidence.line is an integer > 0, check ±window first
    if isinstance(evidence_line, int) and not isinstance(evidence_line, bool) and evidence_line > 0:
        start_idx = max(0, evidence_line - 1 - line_window)
        end_idx = min(len(lines), evidence_line - 1 + line_window + quote_lines)
        window_slice = lines[start_idx:end_idx]
        window_norm = normalize_code("\n".join(window_slice))
        if _match_quote_verbatim_or_ellipsis(
            quote,
            window_norm,
            normalizer=normalize_code,
            min_chars=min_chars,
            segment_min_chars=segment_min_chars,
        ):
            matched = _find_first_line(window_slice, start_idx + 1)
            return True, matched

    # 2. Whole-file fallback (or primary when evidence.line is null/<=0)
    full_norm = normalize_code(raw_content)
    if _match_quote_verbatim_or_ellipsis(
        quote,
        full_norm,
        normalizer=normalize_code,
        min_chars=min_chars,
        segment_min_chars=segment_min_chars,
    ):
        matched = _find_first_line(lines, 1)
        return True, matched

    return False, None


@dataclass
class ProcessedFinding:
    finding_id: str
    round: int
    member_id: str
    severity: str
    evidence_verified: bool
    matched_line: int | None
    category: str
    resolution_type: str
    reraises_id: str | None
    state: str
    location: str
    evidence_kind: str
    evidence_quote: str
    evidence_path: str | None
    evidence_line: int | None
    title: str
    details: str
    suggestion: str
    user_question_json: str | None

    def to_db_row(self, review_id: str) -> dict[str, Any]:
        return {
            "review_id": review_id,
            "finding_id": self.finding_id,
            "round": self.round,
            "member_id": self.member_id,
            "severity": self.severity,
            "evidence_verified": 1 if self.evidence_verified else 0,
            "matched_line": self.matched_line,
            "category": self.category,
            "resolution_type": self.resolution_type,
            "reraises_id": self.reraises_id,
            "state": self.state,
            "closed_by_round": None,
            "closed_reason": None,
            "location": self.location,
            "evidence_kind": self.evidence_kind,
            "evidence_quote": self.evidence_quote,
            "evidence_path": self.evidence_path,
            "evidence_line": self.evidence_line,
            "title": self.title,
            "details": self.details,
            "suggestion": self.suggestion,
            "user_question_json": self.user_question_json,
        }


@dataclass
class ProcessFindingsResult:
    findings: list[ProcessedFinding]
    warnings: list[str] = field(default_factory=list)
    dropped_count: int = 0


def process_reviewer_findings(
    raw_findings: Sequence[Mapping[str, Any]],
    *,
    round_num: int,
    member_id: str,
    member_short_id: str,
    plan_text: str,
    context_files: Sequence[Mapping[str, Any]],
    workspace_root: str,
    cfg: Mapping[str, Any],
    loop_guards: Mapping[str, Any],
    existing_prior_findings: Mapping[str, Mapping[str, Any]],
    max_findings: int = 30,
    kind: str | None = None,
    snapshot_text: Callable[[str], str | None] | None = None,
) -> ProcessFindingsResult:
    """Validate, verify evidence, truncate quotes, sort severity-first, cap, and assign IDs."""
    re_review_severities = set(loop_guards.get("re_review_severities") or ("critical", "high"))
    verify_evidence = bool(loop_guards.get("verify_evidence", True))
    line_window = int(loop_guards.get("evidence_line_window", 5))
    min_chars = int(loop_guards.get("evidence_min_chars", 12))
    segment_min_chars = int(loop_guards.get("evidence_segment_min_chars", 8))

    # Pre-normalize plan & context prose targets
    prose_targets = [normalize_prose(plan_text)]
    all_headings = _extract_headings(plan_text)
    for cf in context_files:
        content = str(cf.get("content") or "")
        if content:
            prose_targets.append(normalize_prose(content))
            all_headings.extend(_extract_headings(content))
    heading_set = set(all_headings)

    warnings: list[str] = []
    staged: list[dict[str, Any]] = []

    for raw in raw_findings:
        if not isinstance(raw, Mapping):
            continue
        severity = str(raw.get("severity") or "low").lower()
        if severity not in VALID_SEVERITIES:
            severity = "low"
        category = str(raw.get("category") or "correctness").lower()
        if category not in VALID_CATEGORIES:
            category = "correctness"
        resolution_type = str(raw.get("resolution_type") or "objective_fix").lower()
        if resolution_type not in VALID_RESOLUTION_TYPES:
            resolution_type = "objective_fix"

        # Step 1: Cap non-quote lengths (do NOT truncate evidence.quote yet!)
        title = str(raw.get("title") or "")[:200]
        location = str(raw.get("location") or "")[:200]
        details = str(raw.get("details") or "")[:2000]
        suggestion = str(raw.get("suggestion") or "")[:2000]

        # Step 2: Downgrade invalid user_decision
        user_q_raw = raw.get("user_question")
        user_question_json: str | None = None
        if resolution_type == "user_decision":
            if (
                isinstance(user_q_raw, Mapping)
                and isinstance(user_q_raw.get("question"), str)
                and user_q_raw["question"].strip()
                and isinstance(user_q_raw.get("options"), list)
                and len([o for o in user_q_raw["options"] if isinstance(o, str) and o.strip()]) >= 2
            ):
                clean_q = {
                    "question": user_q_raw["question"].strip()[:500],
                    "options": [o.strip()[:300] for o in user_q_raw["options"] if isinstance(o, str) and o.strip()],
                }
                user_question_json = json.dumps(clean_q)
            else:
                resolution_type = "objective_fix"
                warnings.append(
                    f"Downgraded user_decision finding '{title[:50]}' to objective_fix (missing >=2 options)."
                )

        # Step 3: Validate reraises_id (same review_id, strictly prior round)
        raw_reraises = raw.get("reraises_id")
        reraises_id: str | None = None
        if isinstance(raw_reraises, str) and raw_reraises.strip():
            cand = raw_reraises.strip()
            prior = existing_prior_findings.get(cand)
            if prior is not None and int(prior["round"]) < round_num:
                reraises_id = cand
            else:
                warnings.append(
                    f"Cleared invalid reraises_id '{cand}' on finding '{title[:50]}' (not a prior-round finding)."
                )

        # Step 4: Verify structured evidence BEFORE truncation and sorting!
        ev_raw = raw.get("evidence") if isinstance(raw.get("evidence"), Mapping) else {}
        ev_kind = str(ev_raw.get("kind") or "plan_quote")
        if ev_kind not in VALID_EVIDENCE_KINDS:
            ev_kind = "plan_quote"
        ev_quote = str(ev_raw.get("quote") or "")
        ev_path = ev_raw.get("path") if isinstance(ev_raw.get("path"), str) else None
        ev_line_raw = ev_raw.get("line")
        ev_line = ev_line_raw if (isinstance(ev_line_raw, int) and not isinstance(ev_line_raw, bool)) else None
        if ev_kind == "workspace_code":
            ev_quote, gutter_line = strip_line_gutter(ev_quote)
            if ev_line is None:
                ev_line = gutter_line
            if ev_path:
                ev_path = normalize_evidence_path(ev_path, workspace_root) or ev_path
        elif kind == "code_review" and ev_path:
            ev_path = normalize_evidence_path(ev_path, workspace_root) or ev_path

        is_blocking = severity in re_review_severities
        evidence_verified = True
        matched_line: int | None = None

        if verify_evidence and is_blocking:
            if kind == "code_review" and ev_kind != "workspace_code":
                # A code review accepts only workspace_code evidence (plan §3 Evidence).
                evidence_verified = False
                warnings.append(f"Rejected {ev_kind} evidence on code review finding '{title[:50]}'.")
            elif ev_kind == "section_anchor":
                if category != "missing_requirement":
                    evidence_verified = False
                else:
                    norm_anchor = normalize_prose(ev_quote, strip_heading_prefix=True).lower()
                    evidence_verified = len(norm_anchor) >= 2 and norm_anchor in heading_set
            elif ev_kind == "plan_quote":
                evidence_verified = any(
                    _match_quote_verbatim_or_ellipsis(
                        ev_quote,
                        target,
                        normalizer=normalize_prose,
                        min_chars=min_chars,
                        segment_min_chars=segment_min_chars,
                    )
                    for target in prose_targets
                )
            elif ev_kind == "workspace_code":
                evidence_verified, matched_line = _verify_workspace_code(
                    ev_quote,
                    ev_path,
                    ev_line,
                    workspace_root,
                    cfg,
                    line_window=line_window,
                    min_chars=min_chars,
                    segment_min_chars=segment_min_chars,
                    snapshot_text=snapshot_text,
                )

        # Step 5: Truncate stored evidence.quote to <= 1000 chars AFTER verification
        stored_quote = ev_quote[:1000]

        staged.append(
            {
                "severity": severity,
                "evidence_verified": evidence_verified,
                "matched_line": matched_line,
                "category": category,
                "resolution_type": resolution_type,
                "reraises_id": reraises_id,
                "state": "open" if is_blocking else "info",
                "location": location,
                "evidence_kind": ev_kind,
                "evidence_quote": stored_quote,
                "evidence_path": ev_path,
                "evidence_line": ev_line,
                "title": title,
                "details": details,
                "suggestion": suggestion,
                "user_question_json": user_question_json,
            }
        )

    # Step 6: Sort severity-first, then reraises_id desc, then evidence_verified desc, then cap
    staged.sort(
        key=lambda f: (
            SEVERITY_RANK[f["severity"]],
            0 if f["reraises_id"] else 1,
            0 if f["evidence_verified"] else 1,
        )
    )
    dropped = max(0, len(staged) - max_findings)
    kept = staged[:max_findings]

    processed: list[ProcessedFinding] = []
    for seq, item in enumerate(kept, start=1):
        fid = f"R{round_num}-{member_short_id}-{seq:02d}"
        processed.append(
            ProcessedFinding(
                finding_id=fid,
                round=round_num,
                member_id=member_id,
                **item,
            )
        )

    return ProcessFindingsResult(findings=processed, warnings=warnings, dropped_count=dropped)
