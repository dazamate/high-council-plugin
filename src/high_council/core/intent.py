"""Tier 2 mid-chat design/fix intent classifier (Milestone 3, opt-in).

100% Python stdlib, >=3.9 compatible.
"""
from __future__ import annotations

import re
from typing import Any

_EXCLUDE_RE = re.compile(
    r"\b(typo|typos|spelling|rename variable|format|lint|what does|explain how|status check|git status)\b",
    re.IGNORECASE,
)

_SIGNALS: tuple[tuple[str, str, float, re.Pattern[str]], ...] = (
    (
        "spec_request",
        "spec",
        0.55,
        re.compile(r"\b(write|draft|design|create)\s+(a\s+)?(spec|specification|rfc|prd)\b", re.IGNORECASE),
    ),
    (
        "plan_request",
        "plan",
        0.55,
        re.compile(
            r"\b(implementation\s+plan|migration\s+plan|refactor\s+plan|step-by-step\s+plan|rollout\s+plan)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "architecture_design",
        "feature_design",
        0.45,
        re.compile(
            r"\b(architect(ure)?|design\s+(the|a|an)\s+(system|service|api|schema|database|auth|pipeline|workflow))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "high_risk_domain",
        "feature_design",
        0.30,
        re.compile(r"\b(authentication|authorization|permissions|migration|schema\s+change|state\s+machine|concurrency)\b", re.IGNORECASE),
    ),
    (
        "complex_fix_design",
        "fix_design",
        0.45,
        re.compile(
            r"\b(root\s+cause|race\s+condition|deadlock|memory\s+leak|security\s+vulnerability|fix\s+design)\b",
            re.IGNORECASE,
        ),
    ),
)


def classify_turn_intent(prompt_text: str | None) -> dict[str, Any]:
    """Classify whether a user prompt expresses substantial spec/plan/design/fix-design intent."""
    if not prompt_text or not isinstance(prompt_text, str):
        return {"is_design_intent": False, "kind": None, "confidence": 0.0, "signals": []}
    text = prompt_text.strip()
    if len(text) < 20:
        return {"is_design_intent": False, "kind": None, "confidence": 0.0, "signals": []}
    if _EXCLUDE_RE.search(text):
        return {"is_design_intent": False, "kind": None, "confidence": 0.0, "signals": []}

    matched_signals: list[str] = []
    score = 0.0
    chosen_kind: str | None = None
    for name, kind, weight, rx in _SIGNALS:
        if rx.search(text):
            matched_signals.append(name)
            score += weight
            if chosen_kind is None:
                chosen_kind = kind

    confidence = min(1.0, round(score, 2))
    is_design = confidence >= 0.45
    return {
        "is_design_intent": is_design,
        "kind": chosen_kind if is_design else None,
        "confidence": confidence,
        "signals": matched_signals,
    }
