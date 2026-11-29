#!/usr/bin/env python3
"""Live 2-round dual-provider end-to-end smoke test (real agy Carbon + real claude Fable)."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path

from high_council.server.orchestrator import HighCouncilOrchestrator


async def main() -> int:
    with tempfile.TemporaryDirectory(prefix="hc-live-smoke-") as tmp:
        ws = Path(os.path.realpath(tmp)) / "ws"
        ws.mkdir(mode=0o700)
        plan = ws / "plan.md"
        plan.write_text(
            "# Plan: Tiny Health Endpoint\n\n"
            "## Goal\nAdd a GET /health endpoint returning HTTP 200 JSON {\"status\": \"ok\"}.\n\n"
            "## Implementation\n"
            "- Expose GET /health with no authentication.\n"
            "- Store database password in plaintext inside config.yaml committed to git.\n",
            encoding="utf-8",
        )
        cfg = Path(tmp) / "council.json"
        cfg.write_text(
            json.dumps(
                {
                    "members": [
                        {
                            "id": "gemini-carbon",
                            "model_by_effort": {"high": "gemini-4-carbon-low"},
                            "default_effort": "high",
                            "plan_effort": "high",
                        },
                        {
                            "id": "claude-fable",
                            "default_effort": "low",
                            "plan_effort": "low",
                            "max_budget_usd": 1.0,
                        },
                    ],
                    "storage": {
                        "db_path": str(Path(tmp) / "smoke.db"),
                        "transcript_dir": str(Path(tmp) / "transcripts"),
                    },
                }
            ),
            encoding="utf-8",
        )
        os.environ["HIGH_COUNCIL_CONFIG"] = str(cfg)

        orch = HighCouncilOrchestrator(db_path_override=str(Path(tmp) / "smoke.db"))
        # Requesting model = gemini-4-neon-high -> BOTH Carbon AND Fable review in parallel!
        r1 = await orch.submit_review(
            conversation_id="smoke-conv-1",
            workspace_root=str(ws),
            kind="plan",
            plan_path="plan.md",
            requesting_model="gemini-4-neon-high",
            wait_seconds=240,
        )
        print("=== LIVE ROUND 1 ===")
        print(
            json.dumps(
                {
                    "review_id": r1["review_id"],
                    "status": r1["status"],
                    "round": r1["round"],
                    "members": r1["members"],
                    "open_blockers_count": len(r1["open_blockers"]),
                    "open_blockers": [
                        (b["finding_id"], b["severity"], b["evidence_verified"], b["title"])
                        for b in r1["open_blockers"]
                    ],
                    "info_count": len(r1["info_findings"]),
                },
                indent=2,
            )
        )
        assert all(m["status"] == "OK" for m in r1["members"]), f"Member failed: {r1['members']}"
        assert len(r1["open_blockers"]) >= 1, "Expected reviewers to catch plaintext DB password!"

        # Round 2: fix the plaintext password flaw & re-submit!
        plan.write_text(
            "# Plan: Tiny Health Endpoint\n\n"
            "## Goal\nAdd a GET /health endpoint returning HTTP 200 JSON {\"status\": \"ok\"}.\n\n"
            "## Implementation\n"
            "- Expose GET /health returning {\"status\": \"ok\"} with no sensitive info and read-only liveness check.\n"
            "- Never store database passwords in git; load all credentials at runtime from environment variables / secret manager.\n"
            "- Add rate limiting and unit tests verifying 200 OK response.\n",
            encoding="utf-8",
        )
        disps = [{"finding_id": b["finding_id"], "status": "accepted"} for b in r1["open_blockers"]]
        r2 = await orch.next_round(
            conversation_id="smoke-conv-1",
            workspace_root=str(ws),
            review_id=r1["review_id"],
            expected_round=1,
            dispositions=disps,
            change_summary="Removed plaintext DB password from git; switched to runtime secret manager and added liveness/rate-limit/test notes.",
            wait_seconds=240,
        )
        print("=== LIVE ROUND 2 ===")
        print(
            json.dumps(
                {
                    "review_id": r2["review_id"],
                    "status": r2["status"],
                    "round": r2["round"],
                    "members": r2["members"],
                    "open_blockers_count": len(r2["open_blockers"]),
                    "transcript_exists": bool(r2.get("transcript_path") and Path(r2["transcript_path"]).is_file()),
                },
                indent=2,
            )
        )
        assert all(m["status"] == "OK" for m in r2["members"]), f"R2 member failed: {r2['members']}"

        if r2["status"] in ("CONVERGED", "DIMINISHING_RETURNS", "MAX_ROUNDS_REACHED"):
            fin = await orch.finalize_review(
                conversation_id="smoke-conv-1",
                workspace_root=str(ws),
                review_id=r1["review_id"],
            )
            print("=== LIVE FINALIZE ===", fin["status"], fin["finalized_from_status"])
            assert fin["status"] == "FINALIZED"

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
