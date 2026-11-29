"""Tests for high_council.server.evidence (verbatim-first `...`, verify-before-truncate, severity-first sort)."""
from __future__ import annotations

import os
from pathlib import Path

from high_council.core.config import load_config
from high_council.server.evidence import process_reviewer_findings


def _make_finding(**overrides):
    base = {
        "severity": "high",
        "category": "correctness",
        "resolution_type": "objective_fix",
        "reraises_id": None,
        "location": "Plan §1",
        "evidence": {
            "kind": "plan_quote",
            "quote": "Use SQLite WAL mode for ledger persistence",
            "path": None,
            "line": None,
        },
        "title": "Sample finding",
        "details": "Detailed explanation",
        "suggestion": "Concrete suggestion",
        "user_question": None,
    }
    base.update(overrides)
    return base


def test_verbatim_first_preserves_literal_ellipsis_in_code_and_prose(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    code_file = isolated_env / "sample.py"
    code_file.write_text(
        "class Foo:\n"
        "    def __init__(self, **kwargs):\n"
        "        self.flags = a | b\n"
        "    def stub(self): ...\n"
        "    obj = {...spread}\n",
        encoding="utf-8",
    )
    plan_text = "# Goals\nNever read ~/.ssh/... credentials or break SQLite WAL mode.\n"

    raw = [
        # Verbatim literal `...` in Python code
        _make_finding(
            title="Python ellipsis",
            evidence={"kind": "workspace_code", "quote": "def stub(self): ...", "path": "sample.py", "line": 4},
        ),
        # Verbatim literal `{...spread}`
        _make_finding(
            title="JS spread",
            evidence={"kind": "workspace_code", "quote": "obj = {...spread}", "path": "sample.py", "line": None},
        ),
        # Code-safe normalization preserves __init__, **kwargs, and bitwise |
        _make_finding(
            title="Code tokens preserved",
            evidence={
                "kind": "workspace_code",
                "quote": "def __init__(self, **kwargs): self.flags = a | b",
                "path": "sample.py",
                "line": 2,
            },
        ),
        # Verbatim literal `~/.ssh/...` in plan prose
        _make_finding(
            title="Prose literal ellipsis",
            evidence={"kind": "plan_quote", "quote": "Never read ~/.ssh/... credentials", "path": None, "line": None},
        ),
        # section_anchor strips leading `## ` and is exempt from 12-char min
        _make_finding(
            title="Missing req heading",
            category="missing_requirement",
            evidence={"kind": "section_anchor", "quote": "## Goals", "path": None, "line": None},
        ),
    ]

    res = process_reviewer_findings(
        raw,
        round_num=1,
        member_id="gemini-carbon",
        member_short_id="carbon",
        plan_text=plan_text,
        context_files=[],
        workspace_root=str(isolated_env),
        cfg=cfg,
        loop_guards=cfg["loop_guards"],
        existing_prior_findings={},
    )
    assert len(res.findings) == 5
    for f in res.findings:
        assert f.evidence_verified is True, f"Expected verified for {f.title}"
    # Whole-file fallback recorded matched_line for line=None
    spread = next(f for f in res.findings if f.title == "JS spread")
    assert spread.matched_line == 5


def test_verify_before_truncate_and_severity_first_sort(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    long_line = "prefix " + ("alpha_token " * 100) + "unique_tail_marker_999"
    plan_text = f"# Spec\n{long_line}\n"

    # Quote > 1000 chars ending with ellipsis + short tail would fail if truncated BEFORE verify!
    raw = [
        _make_finding(
            severity="low",
            reraises_id="R1-carbon-01",
            title="Low reraised finding",
            evidence={"kind": "plan_quote", "quote": "prefix alpha_token", "path": None, "line": None},
        ),
        _make_finding(
            severity="critical",
            reraises_id=None,
            title="Critical long quote",
            evidence={"kind": "plan_quote", "quote": long_line, "path": None, "line": None},
        ),
    ]
    res = process_reviewer_findings(
        raw,
        round_num=2,
        member_id="gemini-carbon",
        member_short_id="carbon",
        plan_text=plan_text,
        context_files=[],
        workspace_root=str(isolated_env),
        cfg=cfg,
        loop_guards=cfg["loop_guards"],
        existing_prior_findings={"R1-carbon-01": {"round": 1}},
        max_findings=1,
    )
    # Severity-first sort guarantees critical beats low-with-reraises_id under cap!
    assert len(res.findings) == 1
    assert res.findings[0].severity == "critical"
    assert res.findings[0].evidence_verified is True
    assert len(res.findings[0].evidence_quote) == 1000
    assert res.dropped_count == 1


def test_unverified_and_secret_workspace_code_fail_safe(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    (isolated_env / ".env").write_text("SECRET_TOKEN=super_secret_value_12345\n", encoding="utf-8")
    raw = [
        _make_finding(
            severity="high",
            title="Attempt secret evidence",
            evidence={
                "kind": "workspace_code",
                "quote": "SECRET_TOKEN=super_secret_value_12345",
                "path": ".env",
                "line": 1,
            },
        ),
        _make_finding(
            severity="high",
            resolution_type="user_decision",
            user_question={"question": "Pick one?", "options": ["OnlyOne"]},
            title="Invalid user decision downgraded",
        ),
    ]
    res = process_reviewer_findings(
        raw,
        round_num=1,
        member_id="claude-fable",
        member_short_id="fable",
        plan_text="Use SQLite WAL mode for ledger persistence",
        context_files=[],
        workspace_root=str(isolated_env),
        cfg=cfg,
        loop_guards=cfg["loop_guards"],
        existing_prior_findings={},
    )
    secret_f = next(f for f in res.findings if f.title == "Attempt secret evidence")
    assert secret_f.evidence_verified is False
    assert secret_f.severity == "high"

    downgraded = next(f for f in res.findings if f.title == "Invalid user decision downgraded")
    assert downgraded.resolution_type == "objective_fix"
    assert downgraded.user_question_json is None
