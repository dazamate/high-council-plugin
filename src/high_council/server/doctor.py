"""CLI diagnostics & TOFU trust manager (`scripts/high-council doctor` & `trust`)."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from high_council.core.config import (
    check_repo_overlay_trust,
    load_config,
    trust_repo_overlay,
    untrust_repo_overlay,
)
from high_council.core.ledger import Ledger
from high_council.core.schema import MIN_SQLITE_VERSION
from high_council.server.events_log import log_reviewer_event
from high_council.server.guards import UnbenchLimitReached, clear_cooldown, quota_key, record_unbench
from high_council.server.providers.base import REVIEWER_KILL_GRACE_S, safe_killpg
from high_council.server.orchestrator import HighCouncilOrchestrator

AUTH_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
)


async def run_doctor(
    *,
    workspace_root: str | None = None,
    skip_canary: bool = False,
    orchestrator: HighCouncilOrchestrator | None = None,
) -> dict[str, Any]:
    ws = os.path.realpath(workspace_root or os.getcwd())
    loaded = load_config(workspace_root=ws)
    cfg = loaded.config
    orch = orchestrator or HighCouncilOrchestrator()

    warnings: list[str] = list(loaded.warnings)
    errors: list[str] = []

    # Check stripped auth env vars
    prov_env = cfg.get("provider_env") or {}
    allow_set = set(prov_env.get("allow_vars") or [])
    extra_by_backend = prov_env.get("extra_passthrough_by_backend") or {}
    for var in AUTH_ENV_VARS:
        if var in os.environ and var not in allow_set:
            passed_anywhere = any(var in (extra_by_backend.get(b) or []) for b in ("claude_cli", "agy_cli"))
            if not passed_anywhere:
                warnings.append(
                    f"Shell auth variable '{var}' is set in your environment but stripped by provider_env.allow_vars. "
                    "If you rely on API-key auth instead of local CLI OAuth, add it to "
                    "provider_env.extra_passthrough_by_backend.<backend> in ~/.config/high-council/council.json."
                )

    enabled_backends: list[str] = []
    for m in cfg["members"]:
        if m.get("enabled", True) and m["id"] not in loaded.repo_disabled_members:
            b = str(m["backend"])
            if b not in enabled_backends:
                enabled_backends.append(b)

    providers_report: dict[str, Any] = {}
    with Ledger(orch._db_path_override or loaded.db_path, busy_timeout_ms=5000) as ledger:
        for backend in enabled_backends:
            prov = orch._get_provider(backend)
            if prov is None:
                errors.append(f"Unknown backend configured: {backend}")
                continue
            cache_key, cli_ver, binary_real = prov.canary_cache_info(ws, cfg)
            entry: dict[str, Any] = {
                "binary": binary_real,
                "cli_version": cli_ver or None,
                "cache_key": cache_key,
            }
            if not binary_real:
                entry["canary"] = "binary_missing"
                errors.append(f"CLI binary '{prov.binary_name}' for backend '{backend}' not found on PATH.")
            elif skip_canary:
                rec = ledger.get_canary_state(cache_key)
                entry["canary"] = (
                    ("passed_cached" if int(rec["passed"]) == 1 else "failed_cached")
                    if rec
                    else "unverified"
                )
            else:
                ok, detail = await orch.ensure_provider_canary(
                    prov, workspace_root=ws, cfg=cfg, ledger=ledger, force_run=True
                )
                entry["canary"] = "passed" if ok else "failed"
                entry["canary_detail"] = detail
                if not ok:
                    errors.append(f"Canary FAILED for {backend}: {detail}")
            providers_report[backend] = entry

    return {
        "ok": len(errors) == 0,
        "python_version": sys.version.split()[0],
        "sqlite_version": sqlite3.sqlite_version,
        "sqlite_ok": sqlite3.sqlite_version_info >= MIN_SQLITE_VERSION,
        "workspace_root": ws,
        "db_path": loaded.db_path,
        "transcript_dir": loaded.transcript_dir,
        "enforcement_mode": cfg["interception"]["enforcement_mode"],
        "canary_policy": cfg["provider_env"]["canary_policy"],
        "repo_overlay": check_repo_overlay_trust(ws),
        "providers": providers_report,
        "warnings": warnings,
        "errors": errors,
    }


def _unbench(workspace: str | None, review_id: str, member_id: str) -> int:
    """Write a user-approved unbench event (plan §2.1). The user running this command is the approval."""
    loaded = load_config(workspace_root=os.path.realpath(workspace or os.getcwd()))
    with Ledger(loaded.db_path) as ledger:
        review = ledger.get_review(review_id)
        if review is None:
            sys.stderr.write(f"Error: review not found: {review_id}\n")
            return 1
        roster_ids = [str(m["id"]) for m in json.loads(review.get("roster_snapshot_json") or "[]")]
        if member_id not in roster_ids:
            sys.stderr.write(f"Error: {member_id} is not in review {review_id}'s roster {roster_ids}\n")
            return 1
        # The server's own predicate, with every input (budget, probation, canary clearing), so
        # doctor never disagrees with the spawn sites (plan §2.1 "one predicate").
        orch = HighCouncilOrchestrator(db_path_override=loaded.db_path)
        _ids, benched = orch._bench_view(ledger, review, loaded.config)
        if member_id not in benched:
            sys.stderr.write(f"Error: {member_id} is not benched in review {review_id}\n")
            return 1
        try:
            with ledger.transaction() as c:
                record_unbench(c, review_id=review_id, member_id=member_id, at_round=int(review["round"]), reason="doctor")
        except UnbenchLimitReached as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
    print(
        f"Unbenched {member_id} on {review_id}: it gets one more attempt. "
        "Call council_next_round with retry_failed_only=True to run it."
    )
    return 0


def _list_jobs(workspace: str | None) -> int:
    loaded = load_config(workspace_root=os.path.realpath(workspace or os.getcwd()))
    now = time.time()
    with Ledger(loaded.db_path) as ledger:
        jobs = ledger.list_running_jobs()
    if not jobs:
        print("No live or starting reviewer processes.")
        return 0
    print("review_id\tround\tmember\tpid\tage_s\towner_pid")
    for j in jobs:
        print(
            f"{j['review_id']}\t{j['round']}\t{j['member_id']}\t{j['pid']}\t"
            f"{max(0.0, now - float(j['started_at'])):.0f}\t{j['owner_pid']}"
        )
    return 0


def _kill_review(workspace: str | None, review_id: str) -> int:
    """Atomically cancel a review (no auto-retry can follow), then kill its reviewer groups."""
    loaded = load_config(workspace_root=os.path.realpath(workspace or os.getcwd()))
    now = time.time()
    with Ledger(loaded.db_path) as ledger:
        if ledger.get_review(review_id) is None:
            sys.stderr.write(f"Error: review not found: {review_id}\n")
            return 1
        with ledger.transaction() as c:
            jobs = [dict(r) for r in c.execute("SELECT * FROM running_jobs WHERE review_id = ?", (review_id,))]
            c.execute(
                "UPDATE reviews SET status = 'CANCELLED', updated_at = ? WHERE review_id = ? "
                "AND status NOT IN ('FINALIZED', 'CANCELLED', 'SKIPPED')",
                (now, review_id),
            )
            c.execute(
                "UPDATE round_member_results SET status = 'INTERRUPTED', error_text = COALESCE(error_text, ?) "
                "WHERE review_id = ? AND status = 'RUNNING'",
                ("Killed by high-council doctor --kill", review_id),
            )
            c.execute(
                "UPDATE review_rounds SET status = 'INTERRUPTED' WHERE review_id = ? AND status = 'RUNNING'",
                (review_id,),
            )
            c.execute("DELETE FROM running_jobs WHERE review_id = ?", (review_id,))
    killed = 0
    for j in jobs:
        pid = int(j["pid"])
        if pid <= 0:
            continue
        log_reviewer_event(
            "kill", reason="doctor --kill", review_id=review_id, round=int(j["round"]),
            member_id=str(j["member_id"]), pid=pid,
        )
        recent = (now - float(j["heartbeat_at"])) < 600.0
        if safe_killpg(pid, int(j["pgid"]), str(j["proc_start_time"]), grace_s=REVIEWER_KILL_GRACE_S, orphan_group_ok=recent):
            killed += 1
    print(f"Cancelled {review_id}; killed {killed} reviewer process group(s).")
    return 0


def _clear_cooldown(workspace: str | None, member_id: str) -> int:
    """Clear a member's quota cooldown and probation (plan §2.3, §2.1)."""
    loaded = load_config(workspace_root=os.path.realpath(workspace or os.getcwd()))
    member = next((m for m in loaded.config.get("members") or [] if str(m.get("id")) == member_id), None)
    if member is None:
        sys.stderr.write(f"Error: no configured member {member_id}\n")
        return 1
    with Ledger(loaded.db_path) as ledger:
        with ledger.transaction() as c:
            clear_cooldown(c, qk=quota_key(member))
    print(f"Cleared the quota cooldown and probation for {member_id}.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="high-council", description="High Council CLI utilities")
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Verify CLI binaries, environment hygiene, and 6-vector isolation canaries")
    p_doc.add_argument("--workspace", default=None, help="Workspace path to inspect (defaults to cwd)")
    p_doc.add_argument("--skip-canary", action="store_true", help="Skip live CLI canary execution")
    p_doc.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    p_doc.add_argument(
        "--unbench",
        nargs=2,
        metavar=("REVIEW_ID", "MEMBER_ID"),
        default=None,
        help="Give a benched member one more attempt (user-run recovery path; spends quota on the next retry)",
    )
    p_doc.add_argument("--jobs", action="store_true", help="List live and starting reviewer processes")
    p_doc.add_argument(
        "--kill",
        metavar="REVIEW_ID",
        default=None,
        help="Cancel a review and kill its reviewer processes, so nothing retries it",
    )
    p_doc.add_argument(
        "--clear-cooldown",
        metavar="MEMBER_ID",
        default=None,
        help="Lift a member's quota cooldown and cross-review probation",
    )

    p_trust = sub.add_parser("trust", help="Pin (TOFU) or revoke a repository's .high-council.json overlay")
    p_trust.add_argument("workspace", nargs="?", default=".", help="Workspace directory containing .high-council.json")
    p_trust.add_argument("--revoke", action="store_true", help="Revoke previously pinned trust")

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "trust":
        if args.revoke:
            removed = untrust_repo_overlay(args.workspace)
            print(f"Revoked trust for {os.path.realpath(args.workspace)} (existed={removed}).")
            return 0
        try:
            ws_real, digest = trust_repo_overlay(args.workspace)
        except FileNotFoundError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
        print(f"Trusted repo overlay: {ws_real}/.high-council.json (sha256={digest})")
        return 0

    # These short-circuit before any canary runs (plan §2.6).
    if args.command == "doctor" and args.jobs:
        return _list_jobs(args.workspace)
    if args.command == "doctor" and args.kill:
        return _kill_review(args.workspace, args.kill)
    if args.command == "doctor" and args.unbench:
        return _unbench(args.workspace, args.unbench[0], args.unbench[1])
    if args.command == "doctor" and args.clear_cooldown:
        return _clear_cooldown(args.workspace, args.clear_cooldown)

    if args.command == "doctor":
        report = asyncio.run(run_doctor(workspace_root=args.workspace, skip_canary=args.skip_canary))
        if args.as_json:
            print(json.dumps(report, indent=2))
        else:
            print(f"High Council Doctor — {'PASS' if report['ok'] else 'FAIL'}")
            print(f"  Python: {report['python_version']} | SQLite: {report['sqlite_version']}")
            print(f"  DB: {report['db_path']}")
            print(f"  Mode: {report['enforcement_mode']} | Canary policy: {report['canary_policy']}")
            for backend, info in report["providers"].items():
                print(
                    f"  Provider [{backend}]: binary={info['binary']} "
                    f"version={info['cli_version']} canary={info['canary']}"
                )
                if info.get("canary_detail"):
                    print(f"    detail: {info['canary_detail']}")
            for w in report["warnings"]:
                print(f"  WARNING: {w}")
            for e in report["errors"]:
                print(f"  ERROR: {e}")
        return 0 if report["ok"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
