"""Tests for high_council.server.transcript (formatting and 0600 file permissions)."""
from __future__ import annotations

import os
import stat
from pathlib import Path

from high_council.server.transcript import render_transcript_markdown, write_transcript_file


def test_transcript_render_and_0600_permissions(tmp_path: Path) -> None:
    md = render_transcript_markdown(
        review={
            "review_id": "hc-20261129-abcdef",
            "kind": "plan",
            "status": "CONVERGED",
            "plan_path": "plan.md",
            "canonical_plan_key": "/ws/plan.md",
            "round": 1,
            "requester_model": "claude-fable-5-2",
            "created_at": 1700000000.0,
            "updated_at": 1700000010.0,
        },
        rounds=[{"round": 1, "status": "COMPLETED", "change_summary": None}],
        member_results_by_round={
            1: [
                {
                    "member_id": "gemini-carbon",
                    "attempt": 1,
                    "status": "OK",
                    "verdict": "approve",
                    "duration_s": 5.2,
                    "cost_usd": 0.05,
                }
            ]
        },
        findings=[],
        dispositions=[],
        user_decisions=[],
    )
    assert "hc-20261129-abcdef" in md
    assert "gemini-carbon" in md

    # Summary markdown is prepended right below metadata header when provided
    md_with_sum = render_transcript_markdown(
        review={
            "review_id": "hc-20261129-abcdef",
            "kind": "plan",
            "status": "FINALIZED",
            "plan_path": "plan.md",
            "canonical_plan_key": "/ws/plan.md",
            "round": 1,
            "requester_model": "claude-fable-5-2",
            "created_at": 1700000000.0,
            "updated_at": 1700000010.0,
        },
        rounds=[{"round": 1, "status": "COMPLETED", "change_summary": None}],
        member_results_by_round={1: []},
        findings=[],
        dispositions=[],
        user_decisions=[],
        summary_markdown="## Executive Summary & Impact Scorecard\n\nSummary body.",
    )
    assert "## Executive Summary & Impact Scorecard" in md_with_sum
    assert md_with_sum.index("## Executive Summary & Impact Scorecard") < md_with_sum.index("## Round 1")

    tdir = tmp_path / "transcripts"
    out = write_transcript_file(str(tdir), "hc-20261129-abcdef", md)
    assert Path(out).is_file()
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(tdir).st_mode) == 0o700
