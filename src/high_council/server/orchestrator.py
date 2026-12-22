"""Async parallel High Council review orchestrator, canary coordinator & orphan reaper.

Implements spec.md §6F, §6G, §7, §8, §9, §10.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import time
import uuid
from dataclasses import replace as dc_replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from high_council.core.config import (
    DEFAULT_MAX_ROUNDS,
    round_limit,
    DEFAULT_MEMBER_TIMEOUT_S,
    LoadedConfig,
    default_plugin_root,
    load_config,
    resolve_member_model,
    select_effort,
)
from high_council.core.identity import select_participants, slugify_model
from high_council.core.ledger import Ledger
from high_council.core.schema import ACTIVE_REVIEW_STATUSES
from high_council.core.pathmatch import (
    PathValidationError,
    validate_context_paths,
    validate_plan_path,
)
from high_council.server.convergence import (
    DEFERRED_MEMBER_STATUSES,
    OTHER_RETRYABLE_MEMBER_STATUSES,
    classify_retry_targets,
    compute_changed_lines,
    effective_min_ok,
    compute_finalize_budget,
    compute_unified_diff,
    detect_pause_triggers,
    evaluate_convergence,
    is_cost_cap_reached,
    resolve_round_verdicts,
)
from high_council.server.events_log import log_reviewer_event
from high_council.server.evidence import process_reviewer_findings
from high_council.server.guards import (
    MAX_UNBENCHES_PER_MEMBER_PER_REVIEW,
    COUNTED_FAILURE_STATUSES,
    COOLDOWN_MAX_S,
    COOLDOWN_MIN_RESET_S,
    active_cooldown,
    benched_member_ids,
    cooling_ended_ids,
    member_bench_state,
    member_on_probation,
    quota_key,
    write_cooldown,
    record_bench_event_if_new,
    record_unbench,
    recovery_target_ids,
    unbench_count,
)
from high_council.server import code_review as cr
from high_council.server.prompts import build_review_prompt
from high_council.server.providers.agy_cli import AgyCliProvider
from high_council.server.providers.base import (
    BinaryVersionCache,
    CanaryOutcome,
    CouncilProvider,
    REVIEWER_KILL_GRACE_S,
    ProviderResult,
    get_proc_start_time,
    is_pid_alive_with_start_time,
    looks_rate_limited,
    parse_quota_reset_s,
    safe_killpg,
)
from high_council.server.providers.claude_cli import ClaudeCliProvider
from high_council.server.summary import build_review_summary, render_summary_markdown
from high_council.server.transcript import render_transcript_markdown, write_transcript_file

logger = logging.getLogger(__name__)

# Cross-server canary contention (plan §2.1): one canary per backend across servers. A member
# waiting on another server's canary polls for at most the canary's own worst case (3 x 90 s),
# then returns BUSY. Contention never yields CANARY_FAILED.
CANARY_CONTENTION_WAIT_S = 3 * 90.0 + 15.0
CANARY_POLL_S = 2.0
CANARY_SLOT_STALE_S = 300.0

# A RUNNING review with no running_jobs rows is only declared lost after this long: covers the
# moment between a round being marked RUNNING and its members claiming placeholder rows.
STALE_RUNNING_REVIEW_GRACE_S = 120.0
# How often a status wait re-reads the shared ledger when the round runs in another server.
LEDGER_POLL_INTERVAL_S = 2.0
# A spawn claim (running_jobs.pid = -1) blocks other spawns of the member for this long while
# its owner is alive. Covers settings build + binary checks between claim and on_spawn.
SPAWN_CLAIM_TTL_S = 120.0
# Floor (x0.5) for the retry hint given when a member was refused to avoid stacking (BUSY);
# the hint itself follows the blocking run's remaining time.
BUSY_RETRY_AFTER_S = 60.0
# A dead leader's lingering process group is only killed for rows touched this recently
# (beyond the member timeout); older crash rows are just deleted.
ORPHAN_GROUP_KILL_WINDOW_S = 600.0


class SpawnInvalidated(Exception):
    """The review stopped running between the spawn claim and the reviewer starting."""


class CanaryBusy(Exception):
    """Another server is running this backend's canary; nothing was spawned."""


class OrchestratorError(Exception):
    """Structured error returned to MCP tool callers."""

    def __init__(self, code: str, message: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"ok": False, "error_code": self.code, "error": self.message}
        d.update(self.extra)
        return d


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _generate_review_id() -> str:
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"hc-{day}-{secrets.token_hex(3)}"


def _canonical_inline_key(kind: str, topic_key: str | None) -> str:
    if topic_key and topic_key.strip():
        slug = slugify_model(topic_key)
        if slug:
            return f"inline:{kind}:{slug}"
    return f"inline:{kind}"


class HighCouncilOrchestrator:
    """Stateful multi-round parallel peer review orchestrator."""

    def __init__(
        self,
        *,
        plugin_root: Path | None = None,
        providers: Mapping[str, CouncilProvider] | None = None,
        server_instance_id: str | None = None,
        db_path_override: str | None = None,
    ) -> None:
        self.plugin_root = plugin_root or default_plugin_root()
        self.schemas_dir = self.plugin_root / "schemas"
        self.server_instance_id = server_instance_id or str(uuid.uuid4())
        self.owner_pid = os.getpid()
        self.owner_proc_start_time = get_proc_start_time(self.owner_pid) or "0"
        self._db_path_override = db_path_override
        self._version_cache = BinaryVersionCache()
        self._providers: dict[str, CouncilProvider] = (
            dict(providers)
            if providers is not None
            else {
                "claude_cli": ClaudeCliProvider(version_cache=self._version_cache),
                "agy_cli": AgyCliProvider(version_cache=self._version_cache),
            }
        )
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._canary_locks: dict[str, asyncio.Lock] = {}

    def _load_cfg(self, workspace_root: str | None) -> LoadedConfig:
        return load_config(workspace_root=workspace_root, plugin_root=self.plugin_root)

    def _open_ledger(self, loaded: LoadedConfig) -> Ledger:
        return Ledger(self._db_path_override or loaded.db_path, busy_timeout_ms=5000)

    def _get_provider(self, backend: str) -> CouncilProvider | None:
        return self._providers.get(backend)

    # ------------------------------------------------------------------
    # Review access scoping & orphan reaping
    # ------------------------------------------------------------------

    def _assert_review_scope(
        self,
        review: Mapping[str, Any],
        conversation_id: str,
        workspace_root: str,
    ) -> None:
        ws_real = os.path.realpath(workspace_root)
        rev_ws = os.path.realpath(str(review["workspace_root"]))
        if rev_ws != ws_real:
            raise OrchestratorError(
                "FORBIDDEN_REVIEW_SCOPE",
                f"Review '{review['review_id']}' belongs to a different workspace.",
            )
        rev_conv = str(review["conversation_id"])
        if conversation_id.startswith("instance:"):
            # M1 pre-hook restart continuity: allow instance:* reviews in same workspace
            if not rev_conv.startswith("instance:"):
                raise OrchestratorError(
                    "FORBIDDEN_REVIEW_SCOPE",
                    f"Review '{review['review_id']}' belongs to a different conversation.",
                )
        else:
            if rev_conv != conversation_id:
                raise OrchestratorError(
                    "FORBIDDEN_REVIEW_SCOPE",
                    f"Review '{review['review_id']}' belongs to a different conversation.",
                )

    def sweep_reapable_orphans(
        self, ledger: Ledger, *, default_timeout_s: int = DEFAULT_MEMBER_TIMEOUT_S
    ) -> int:
        """Suspend-safe orphan & stale job reaping with atomic CAS reaper takeover (spec.md §6G)."""
        now = time.time()
        reaped = 0
        jobs = ledger.list_running_jobs()
        for job in jobs:
            rev_id = str(job["review_id"])
            rnum = int(job["round"])
            mid = str(job["member_id"])
            owner_inst = str(job["owner_instance_id"])

            # Skip jobs actively managed in-memory by this live process
            if owner_inst == self.server_instance_id and rev_id in self._active_tasks and not self._active_tasks[rev_id].done():
                continue

            job_pid = int(job["pid"])
            is_placeholder = job_pid <= 0
            rev_alive = (not is_placeholder) and is_pid_alive_with_start_time(
                job_pid, str(job["proc_start_time"])
            )
            owner_alive = is_pid_alive_with_start_time(
                int(job["owner_pid"]), str(job["owner_proc_start_time"])
            )
            wall_age = now - float(job["started_at"])

            # Check member-specific timeout from snapshot if available
            timeout_s = default_timeout_s
            rev = ledger.get_review(rev_id)
            if rev:
                try:
                    roster = json.loads(rev["roster_snapshot_json"] or "[]")
                    for m in roster:
                        if m.get("id") == mid and m.get("timeout_seconds"):
                            timeout_s = int(m["timeout_seconds"])
                            break
                except (ValueError, TypeError):
                    pass

            if is_placeholder:
                # Placeholder (pid 0) or spawn claim (pid -1): the owner holds this member but has
                # no reviewer process right now (canary, settings build, waiting on siblings).
                # Only the owner's death makes it lost.
                is_reapable = not owner_alive
            else:
                # A live owner releases its own finished rows; reaping them here could strand a
                # completed round as INTERRUPTED. Dead owners, and runaways past their timeout
                # (even with a live owner), are reaped.
                is_reapable = (not owner_alive) or (wall_age > float(timeout_s) + 60.0)
            if not is_reapable:
                continue

            # Atomic CAS reaper takeover
            if owner_inst != self.server_instance_id:
                claimed = ledger.claim_running_job_for_reap(
                    review_id=rev_id,
                    round_num=rnum,
                    member_id=mid,
                    expected_owner_instance_id=owner_inst,
                    reaper_instance_id=self.server_instance_id,
                    reaper_pid=self.owner_pid,
                    reaper_proc_start_time=self.owner_proc_start_time,
                    now=now,
                )
                if not claimed:
                    continue

            # Winning reaper kills process group safely and cleans up ledger state
            if job_pid > 0:
                # A dead leader's lingering group is killed only for recent rows: by the time an
                # old crash row is swept, the lifeline has long killed our group and its pgid
                # may belong to an unrelated process group.
                log_reviewer_event(
                    "kill", reason="reaped orphan (dead owner or past its timeout)", review_id=rev_id,
                    round=rnum, member_id=mid, pid=job_pid,
                )
                safe_killpg(
                    job_pid,
                    int(job["pgid"]),
                    str(job["proc_start_time"]),
                    grace_s=REVIEWER_KILL_GRACE_S,
                    orphan_group_ok=self._row_is_recent(job, now, timeout_s),
                )
            ledger.delete_running_job(rev_id, rnum, mid, self.server_instance_id)
            # Wasted-time charge (plan §2.4): a reaped live reviewer costs its heartbeat time.
            reap_dur = (
                min(float(timeout_s), max(0.0, float(job["heartbeat_at"]) - float(job["started_at"])))
                if job_pid > 0
                else 0.0
            )

            with ledger.transaction() as c:
                # Mark latest attempt for this member INTERRUPTED if still RUNNING
                latest_att = c.execute(
                    """
                    SELECT attempt, status FROM round_member_results
                    WHERE review_id = ? AND round = ? AND member_id = ?
                    ORDER BY attempt DESC LIMIT 1
                    """,
                    (rev_id, rnum, mid),
                ).fetchone()
                if latest_att is None:
                    c.execute(
                        """
                        INSERT INTO round_member_results (
                            review_id, round, member_id, attempt, status, error_text, duration_s, created_at
                        ) VALUES (?, ?, ?, 1, 'INTERRUPTED', 'Reaped orphaned reviewer process', ?, ?)
                        """,
                        (rev_id, rnum, mid, reap_dur, now),
                    )
                elif str(latest_att["status"]) == "RUNNING":
                    c.execute(
                        """
                        UPDATE round_member_results
                        SET status = 'INTERRUPTED', error_text = 'Reaped orphaned reviewer process',
                            duration_s = COALESCE(duration_s, ?)
                        WHERE review_id = ? AND round = ? AND member_id = ? AND attempt = ?
                        """,
                        (reap_dur, rev_id, rnum, mid, int(latest_att["attempt"])),
                    )
                # If no remaining running_jobs for this review, transition round/review to INTERRUPTED
                rem = c.execute(
                    "SELECT COUNT(*) AS cnt FROM running_jobs WHERE review_id = ?",
                    (rev_id,),
                ).fetchone()
                if rem and int(rem["cnt"]) == 0:
                    c.execute(
                        """
                        UPDATE review_rounds SET status = 'INTERRUPTED'
                        WHERE review_id = ? AND round = ? AND status = 'RUNNING'
                        """,
                        (rev_id, rnum),
                    )
                    c.execute(
                        """
                        UPDATE reviews SET status = 'INTERRUPTED', updated_at = ?
                        WHERE review_id = ? AND status = 'RUNNING'
                        """,
                        (now, rev_id),
                    )
            reaped += 1

        # Heal: an INTERRUPTED review whose current round is still held by a live owner is in
        # fact running (e.g. a pre-fix server's sweep interrupted it). Put it back to RUNNING so
        # status waits poll it and a resume becomes an idempotent wait, not a second run.
        held = ledger.conn.execute(
            """
            SELECT DISTINCT r.review_id, r.round, j.owner_instance_id, j.owner_pid, j.owner_proc_start_time
            FROM reviews r
            JOIN running_jobs j ON j.review_id = r.review_id AND j.round = r.round
            WHERE r.status = 'INTERRUPTED'
            """
        ).fetchall()
        for row in held:
            rid = str(row["review_id"])
            if str(row["owner_instance_id"]) == self.server_instance_id:
                task = self._active_tasks.get(rid)
                live = task is not None and not task.done()
            else:
                live = is_pid_alive_with_start_time(int(row["owner_pid"]), str(row["owner_proc_start_time"]))
            if not live:
                continue
            with ledger.transaction() as c:
                c.execute(
                    "UPDATE reviews SET status = 'RUNNING', updated_at = ? "
                    "WHERE review_id = ? AND status = 'INTERRUPTED' AND round = ?",
                    (now, rid, int(row["round"])),
                )
                c.execute(
                    "UPDATE review_rounds SET status = 'RUNNING' "
                    "WHERE review_id = ? AND round = ? AND status = 'INTERRUPTED'",
                    (rid, int(row["round"])),
                )

        # RUNNING reviews nobody claims (no running_jobs rows): e.g. a round whose server was
        # stopped before this fix, or one that crashed before any member claimed a row. Without
        # this they stay RUNNING forever and every status call answers POLL_STATUS instantly.
        for rev in ledger.list_stale_running_reviews(updated_before=now - STALE_RUNNING_REVIEW_GRACE_S):
            rid = str(rev["review_id"])
            task = self._active_tasks.get(rid)
            if task is not None and not task.done():
                continue
            with ledger.transaction() as c:
                self._interrupt_round_tx(
                    c, rid, None, "Round lost: no live reviewer or owning server remained", now
                )
            reaped += 1
        return reaped

    @staticmethod
    def _charge_interrupted_durations(
        c: Any, review_id: str, round_clause: str, round_args: tuple[Any, ...], now: float
    ) -> None:
        """Wasted-time charge for attempts cut short (plan §2.4): a live reviewer (pid > 0) is
        charged ``min(timeout, heartbeat_at - started_at)``; anything that never spawned, 0."""
        rev = c.execute("SELECT roster_snapshot_json FROM reviews WHERE review_id = ?", (review_id,)).fetchone()
        timeouts: dict[str, float] = {}
        if rev is not None:
            try:
                for m in json.loads(rev[0] or "[]"):
                    timeouts[str(m.get("id"))] = float(m.get("timeout_seconds") or DEFAULT_MEMBER_TIMEOUT_S)
            except (TypeError, ValueError):
                pass
        rows = c.execute(
            """
            SELECT r.round AS round, r.member_id AS member_id, r.attempt AS attempt,
                   j.pid AS pid, j.started_at AS started_at, j.heartbeat_at AS heartbeat_at
            FROM round_member_results r
            LEFT JOIN running_jobs j
              ON j.review_id = r.review_id AND j.round = r.round AND j.member_id = r.member_id
            WHERE r.review_id = ? AND r.status = 'RUNNING' AND r.duration_s IS NULL"""
            + round_clause.replace("round", "r.round"),
            (review_id, *round_args),
        ).fetchall()
        for row in rows:
            dur = 0.0
            if row["pid"] is not None and int(row["pid"]) > 0:
                tmo = timeouts.get(str(row["member_id"]), float(DEFAULT_MEMBER_TIMEOUT_S))
                dur = min(tmo, max(0.0, float(row["heartbeat_at"]) - float(row["started_at"])))
            c.execute(
                "UPDATE round_member_results SET duration_s = ? WHERE review_id = ? AND round = ? AND member_id = ? AND attempt = ?",
                (round(dur, 2), review_id, int(row["round"]), str(row["member_id"]), int(row["attempt"])),
            )

    @staticmethod
    def _interrupt_round_tx(
        c: Any, review_id: str, round_num: int | None, reason: str, now: float
    ) -> None:
        """Move RUNNING member attempts, round(s) and review to INTERRUPTED (never overrides CANCELLED etc.)."""
        round_clause = "" if round_num is None else " AND round = ?"
        round_args: tuple[Any, ...] = () if round_num is None else (int(round_num),)
        HighCouncilOrchestrator._charge_interrupted_durations(c, review_id, round_clause, round_args, now)
        c.execute(
            "UPDATE round_member_results SET status = 'INTERRUPTED', "
            "error_text = COALESCE(error_text, ?) "
            "WHERE review_id = ? AND status = 'RUNNING'" + round_clause,
            (reason, review_id, *round_args),
        )
        c.execute(
            "UPDATE review_rounds SET status = 'INTERRUPTED' WHERE review_id = ? AND status = 'RUNNING'"
            + round_clause,
            (review_id, *round_args),
        )
        c.execute(
            "UPDATE reviews SET status = 'INTERRUPTED', updated_at = ? WHERE review_id = ? AND status = 'RUNNING'",
            (now, review_id),
        )

    def _interrupt_round(self, loaded: LoadedConfig, review_id: str, round_num: int, reason: str) -> None:
        """Drop this server's rows for the round and mark it INTERRUPTED in one transaction, so no
        other server ever sees "INTERRUPTED but still held by a live owner" (which it would heal)."""
        try:
            with self._open_ledger(loaded) as ledger:
                with ledger.transaction() as c:
                    # Interrupt first so the live rows still say what each attempt cost.
                    self._interrupt_round_tx(c, review_id, round_num, reason, time.time())
                    c.execute(
                        "DELETE FROM running_jobs WHERE review_id = ? AND round = ? AND owner_instance_id = ?",
                        (review_id, int(round_num), self.server_instance_id),
                    )
        except Exception:
            pass

    async def _kill_stale_member_processes(self, ledger: Ledger, review_id: str, member_id: str) -> int:
        """Kill any still-live reviewer of this review+member (any round) and drop its rows.

        Rounds of one review are serialized, so a live process here is a leftover that would
        otherwise run (and bill) alongside the new attempt.
        """
        killed = 0
        for job in ledger.list_running_jobs(review_id=review_id):
            if str(job["member_id"]) != member_id:
                continue
            pid = int(job["pid"])
            pst = str(job["proc_start_time"])
            if pid > 0 and is_pid_alive_with_start_time(pid, pst):
                log_reviewer_event(
                    "kill", reason="stale reviewer of the same review and member before a new attempt",
                    review_id=review_id, round=int(job["round"]), member_id=member_id, pid=pid,
                )
                if await asyncio.to_thread(safe_killpg, pid, int(job["pgid"]), pst, grace_s=REVIEWER_KILL_GRACE_S):
                    killed += 1
            with ledger.transaction() as c:
                c.execute(
                    "DELETE FROM running_jobs WHERE review_id = ? AND round = ? AND member_id = ?",
                    (job["review_id"], int(job["round"]), job["member_id"]),
                )
        return killed

    @staticmethod
    def _row_is_recent(job: Mapping[str, Any], now: float, timeout_s: float) -> bool:
        """Touched within the member timeout + ORPHAN_GROUP_KILL_WINDOW_S."""
        last = max(float(job.get("started_at") or 0.0), float(job.get("heartbeat_at") or 0.0))
        return (now - last) <= float(timeout_s) + ORPHAN_GROUP_KILL_WINDOW_S

    @staticmethod
    def _job_holds_member(job: Mapping[str, Any], now: float) -> bool:
        """True while a running_jobs row occupies its member: a live reviewer (pid > 0), or a
        fresh spawn claim (pid = -1) whose owner server is alive. Placeholders (pid = 0) don't."""
        pid = int(job["pid"])
        if pid > 0:
            return is_pid_alive_with_start_time(pid, str(job["proc_start_time"]))
        if pid == -1:
            owner_alive = is_pid_alive_with_start_time(
                int(job["owner_pid"]), str(job["owner_proc_start_time"])
            )
            return owner_alive and (now - float(job["heartbeat_at"])) < SPAWN_CLAIM_TTL_S
        return False

    def _backend_live_jobs(
        self, c: Any, backend: str, member_id: str, now: float, *, exclude: tuple[str, int, str] | None = None
    ) -> list[dict[str, Any]]:
        """Live reviewers and fresh spawn claims on ``backend``, plus live canaries for it (plan §2.5).
        Each row's backend comes from that row's own review roster; a row that cannot be resolved
        counts against ``backend`` when its member id matches."""
        rosters: dict[str, dict[str, str]] = {}
        out: list[dict[str, Any]] = []
        for row in c.execute("SELECT * FROM running_jobs").fetchall():
            job = dict(row)
            if exclude is not None and (job["review_id"], int(job["round"]), job["member_id"]) == exclude:
                continue
            if not self._job_holds_member(job, now):
                continue
            rid = str(job["review_id"])
            if rid not in rosters:
                rev = c.execute("SELECT roster_snapshot_json FROM reviews WHERE review_id = ?", (rid,)).fetchone()
                try:
                    rosters[rid] = {
                        str(m.get("id")): str(m.get("backend") or "") for m in json.loads((rev[0] if rev else None) or "[]")
                    }
                except (TypeError, ValueError):
                    rosters[rid] = {}
            row_backend = rosters[rid].get(str(job["member_id"]))
            if row_backend == backend or (row_backend is None and str(job["member_id"]) == member_id):
                out.append(job)
        for row in c.execute("SELECT * FROM running_canaries WHERE backend = ?", (backend,)).fetchall():
            if self._canary_slot_live(dict(row), now):
                out.append(
                    {
                        "pid": -1,
                        "review_id": "(canary)",
                        "round": 0,
                        "member_id": "",
                        "started_at": float(row["started_at"]),
                    }
                )
        return out

    @staticmethod
    def _busy_blocker_still_live(row: Mapping[str, Any] | None) -> bool:
        if row is None or str(row.get("status")) != "BUSY" or not row.get("raw_json"):
            return False
        try:
            blocker = json.loads(str(row["raw_json"])).get("blocker") or {}
        except (TypeError, ValueError, AttributeError):
            return False
        pid = int(blocker.get("pid") or 0)
        return pid > 0 and is_pid_alive_with_start_time(pid, str(blocker.get("proc_start_time") or ""))

    def _claim_member_spawn(
        self,
        ledger: Ledger,
        review_id: str,
        round_num: int,
        member_id: str,
        *,
        backend: str | None = None,
        loop_guards: Mapping[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Atomically (one BEGIN IMMEDIATE transaction, so across servers too) decide whether
        this member may spawn a reviewer now. Returns:

        * ("ok", None): our placeholder became a spawn claim (pid = -1);
        * ("busy", job): the member is held by another review/round or server; don't stack;
        * ("gone", None): the review or round stopped RUNNING, or our claim row was removed
          (cancel/skip from any server); nothing may be spawned.
        """
        now = time.time()
        with ledger.transaction() as c:
            rev = c.execute("SELECT status FROM reviews WHERE review_id = ?", (review_id,)).fetchone()
            rnd = c.execute(
                "SELECT status FROM review_rounds WHERE review_id = ? AND round = ?",
                (review_id, int(round_num)),
            ).fetchone()
            own = c.execute(
                """
                SELECT pid FROM running_jobs
                WHERE review_id = ? AND round = ? AND member_id = ? AND owner_instance_id = ?
                """,
                (review_id, int(round_num), member_id, self.server_instance_id),
            ).fetchone()
            if (
                rev is None
                or str(rev["status"]) != "RUNNING"
                or rnd is None
                or str(rnd["status"]) != "RUNNING"
                or own is None
            ):
                return "gone", None
            others = c.execute(
                """
                SELECT * FROM running_jobs
                WHERE member_id = ? AND NOT (review_id = ? AND round = ?)
                """,
                (member_id, review_id, int(round_num)),
            ).fetchall()
            lg = loop_guards or {}
            per_member = max(1, int(lg.get("max_live_reviewers_per_member", 1) or 1))
            holders = [dict(row) for row in others if self._job_holds_member(dict(row), now)]
            if len(holders) >= per_member:
                return "busy", holders[0]
            if backend:
                # Concurrency caps (plan §2.5), counted in this same transaction.
                per_backend = max(1, int(lg.get("max_live_reviewers_per_backend", 2) or 2))
                on_backend = self._backend_live_jobs(
                    c, backend, member_id, now, exclude=(review_id, int(round_num), member_id)
                )
                if len(on_backend) >= per_backend:
                    blocker = dict(on_backend[0])
                    blocker["backend_cap"] = per_backend
                    return "busy", blocker
            c.execute(
                """
                UPDATE running_jobs SET pid = -1, pgid = 0, proc_start_time = '', heartbeat_at = ?
                WHERE review_id = ? AND round = ? AND member_id = ? AND owner_instance_id = ?
                """,
                (now, review_id, int(round_num), member_id, self.server_instance_id),
            )
        return "ok", None

    def _promote_spawn_claim(
        self,
        ledger: Ledger,
        review_id: str,
        round_num: int,
        member_id: str,
        pid: int,
        pgid: int,
        proc_start_time: str,
    ) -> bool:
        """Record the live reviewer pid on our spawn claim. False if the claim was removed or
        the review stopped RUNNING in the meantime: the caller must kill the reviewer."""
        now = time.time()
        with ledger.transaction() as c:
            cur = c.execute(
                """
                UPDATE running_jobs
                SET pid = ?, pgid = ?, proc_start_time = ?, started_at = ?, heartbeat_at = ?
                WHERE review_id = ? AND round = ? AND member_id = ? AND owner_instance_id = ? AND pid = -1
                """,
                (int(pid), int(pgid), proc_start_time, now, now,
                 review_id, int(round_num), member_id, self.server_instance_id),
            )
            if cur.rowcount != 1:
                return False
            rev = c.execute("SELECT status FROM reviews WHERE review_id = ?", (review_id,)).fetchone()
            return rev is not None and str(rev["status"]) == "RUNNING"

    async def shutdown(self) -> None:
        """Gracefully cancel in-memory tasks and kill any processes owned by this instance."""
        tasks = list(self._active_tasks.values())
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            # Cancelled rounds kill their reviewer groups and mark themselves INTERRUPTED.
            # Bounded: each member's kill path is itself bounded (grace + reap timeouts).
            await asyncio.wait(tasks, timeout=30.0)
        self._active_tasks.clear()
        try:
            loaded = self._load_cfg(None)
            with self._open_ledger(loaded) as ledger:
                owned = ledger.list_running_jobs(owner_instance_id=self.server_instance_id)
            rounds: dict[tuple[str, int], list[dict[str, Any]]] = {}
            for job in owned:
                rounds.setdefault((str(job["review_id"]), int(job["round"])), []).append(job)
            for (review_id, round_num), jobs in rounds.items():
                for job in jobs:
                    if int(job["pid"]) > 0:
                        log_reviewer_event(
                            "kill", reason="server shutdown", review_id=review_id,
                            round=round_num, member_id=str(job["member_id"]), pid=int(job["pid"]),
                        )
                        await asyncio.to_thread(
                            safe_killpg, int(job["pid"]), int(job["pgid"]), str(job["proc_start_time"]),
                            grace_s=REVIEWER_KILL_GRACE_S,
                        )
                # One transaction per round: interrupt and release together (plan §2.8).
                self._interrupt_round(loaded, review_id, round_num, "Server shut down mid-round")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Canary verification with CANARY_INCONCLUSIVE retries
    # ------------------------------------------------------------------

    async def ensure_provider_canary(
        self,
        provider: CouncilProvider,
        *,
        workspace_root: str,
        cfg: Mapping[str, Any],
        ledger: Ledger,
        force_run: bool = False,
    ) -> tuple[bool, str]:
        """Verify composite canary cache key; run isolated canary with up to 2 inconclusive retries."""
        cache_key, cli_ver, binary_real = provider.canary_cache_info(workspace_root, cfg)
        if not binary_real:
            return False, f"{provider.binary_name} binary not found on PATH"

        if not force_run:
            cached = ledger.get_canary_state(cache_key)
            if cached and int(cached["passed"]) == 1:
                return True, f"cached canary pass ({cli_ver})"

        policy = str((cfg.get("provider_env") or {}).get("canary_policy") or "auto_reverify")
        if not force_run and policy == "block":
            return (
                False,
                f"Canary not verified for {provider.backend_name} ({cli_ver}) and canary_policy='block'. "
                "Run `./scripts/high-council doctor` to verify.",
            )

        lock = self._canary_locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            if not force_run:
                cached = ledger.get_canary_state(cache_key)
                if cached and int(cached["passed"]) == 1:
                    return True, f"cached canary pass ({cli_ver})"

            slot = await self._claim_canary_slot(
                ledger,
                provider.backend_name,
                cache_key,
                force_run=force_run,
                backend_cap=int(((cfg.get("loop_guards") or {}).get("max_live_reviewers_per_backend")) or 2),
            )
            if slot == "passed":
                return True, f"canary verified by another server ({cli_ver})"
            if slot == "busy":
                raise CanaryBusy(
                    f"Another server is still running the {provider.backend_name} canary; nothing was spawned. "
                    "Retry after it finishes."
                )
            if slot == "full":
                raise CanaryBusy(
                    f"Backend '{provider.backend_name}' already runs its max_live_reviewers_per_backend live "
                    "reviewer(s); the canary was not started and nothing was spawned. Retry after one finishes."
                )
            try:
                last_outcome = CanaryOutcome(outcome="CANARY_FAILED", details="not executed")
                # Up to 3 attempts total (1 initial + 2 CANARY_INCONCLUSIVE retries)
                for _attempt in range(3):
                    last_outcome = await provider.run_canary(cfg=cfg, timeout_seconds=90)
                    if last_outcome.outcome == "PASSED":
                        ledger.put_canary_state(cache_key, provider.backend_name, cli_ver, True)
                        ledger.record_canary_pass(cache_key)
                        return True, last_outcome.details
                    if last_outcome.outcome == "CANARY_FAILED":
                        ledger.put_canary_state(cache_key, provider.backend_name, cli_ver, False)
                        return False, last_outcome.details
                    # CANARY_INCONCLUSIVE -> retry up to 2 times

                ledger.put_canary_state(cache_key, provider.backend_name, cli_ver, False)
                return (
                    False,
                    f"Canary remained inconclusive after 3 attempts (fail closed): {last_outcome.details}",
                )
            finally:
                try:
                    with ledger.transaction() as c:
                        c.execute(
                            "DELETE FROM running_canaries WHERE backend = ? AND owner_instance_id = ? AND cache_key = ?",
                            (provider.backend_name, self.server_instance_id, cache_key),
                        )
                except Exception:
                    logger.exception("could not release the %s canary slot", provider.backend_name)

    def _canary_slot_live(self, row: Mapping[str, Any], now: float) -> bool:
        if now - float(row["started_at"]) > CANARY_SLOT_STALE_S:
            return False
        if str(row["owner_instance_id"]) == self.server_instance_id:
            return True  # another member of this server, on a different cache key
        return is_pid_alive_with_start_time(int(row["owner_pid"]), str(row["owner_proc_start_time"]))

    async def _claim_canary_slot(
        self, ledger: Ledger, backend: str, cache_key: str, *, force_run: bool = False, backend_cap: int = 2
    ) -> str:
        """Claim the one-per-backend canary slot. Returns ``claimed``, ``passed`` (another server's
        canary verified this cache key meanwhile), ``busy`` (still held when the wait ran out) or
        ``full`` (the backend already runs its cap of live reviewers)."""
        deadline = time.monotonic() + CANARY_CONTENTION_WAIT_S
        while True:
            now = time.time()
            with ledger.transaction() as c:
                row = c.execute("SELECT * FROM running_canaries WHERE backend = ?", (backend,)).fetchone()
                slot_free = row is None or not self._canary_slot_live(row, now)
                # A canary is a CLI run too: it counts against the backend cap (plan §2.5). Live
                # reviewers run far longer than a canary, so a full backend is BUSY at once.
                if slot_free and len(self._backend_live_jobs(c, backend, "", now)) >= max(1, backend_cap):
                    return "full"
                if slot_free:
                    c.execute(
                        """
                        INSERT OR REPLACE INTO running_canaries (
                            backend, cache_key, owner_instance_id, owner_pid, owner_proc_start_time, started_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (backend, cache_key, self.server_instance_id, self.owner_pid, self.owner_proc_start_time, now),
                    )
                    return "claimed"
            if not force_run:
                cached = ledger.get_canary_state(cache_key)
                if cached and int(cached["passed"]) == 1:
                    return "passed"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "busy"
            await asyncio.sleep(min(CANARY_POLL_S, remaining))

    # ------------------------------------------------------------------
    # Input loading, validation & payload sizing
    # ------------------------------------------------------------------

    def _load_plan_and_contexts(
        self,
        *,
        plan_path: str | None,
        content: str | None,
        context_paths: Sequence[str] | None,
        workspace_root: str,
        artifact_dir: str | None,
        cfg: Mapping[str, Any],
    ) -> tuple[str | None, str, str, list[dict[str, str]], list[str]]:
        """Validate and read plan + context files, enforcing size limits and secret denies."""
        if bool(plan_path) == bool(content is not None):
            raise OrchestratorError(
                "INVALID_INPUT",
                "Provide exactly one of 'plan_path' or 'content'.",
            )

        storage = cfg.get("storage") or {}
        max_plan = int(storage.get("max_plan_bytes", 131072))
        max_combined = int(storage.get("max_combined_input_bytes", 204800))

        stored_plan_path: str | None = None
        if plan_path is not None:
            try:
                vp = validate_plan_path(plan_path, workspace_root, artifact_dir, cfg)
            except PathValidationError as exc:
                raise OrchestratorError(exc.code, exc.message)
            plan_text = Path(vp.real_path).read_text(encoding="utf-8", errors="replace")
            plan_bytes = vp.size_bytes
            stored_plan_path = vp.real_path
        else:
            assert content is not None
            plan_text = content
            plan_bytes = len(plan_text.encode("utf-8"))
            if plan_bytes > max_plan:
                raise OrchestratorError(
                    "PAYLOAD_TOO_LARGE",
                    f"Inline content exceeds max_plan_bytes ({plan_bytes} > {max_plan}).",
                )

        context_files: list[dict[str, str]] = []
        norm_context_paths: list[str] = []
        context_bytes = 0
        if context_paths:
            try:
                vps = validate_context_paths(context_paths, workspace_root, cfg)
            except PathValidationError as exc:
                raise OrchestratorError(exc.code, exc.message)
            for vp in vps:
                txt = Path(vp.real_path).read_text(encoding="utf-8", errors="replace")
                context_bytes += vp.size_bytes
                context_files.append({"path": vp.display_path, "content": txt})
                norm_context_paths.append(vp.display_path)

        if plan_bytes + context_bytes > max_combined:
            raise OrchestratorError(
                "PAYLOAD_TOO_LARGE",
                f"Combined plan + context size exceeds max_combined_input_bytes "
                f"({plan_bytes + context_bytes} > {max_combined}).",
            )

        return stored_plan_path, plan_text, _sha256_text(plan_text), context_files, norm_context_paths

    # ------------------------------------------------------------------
    # Project code review (kind "code_review", plan §3)
    # ------------------------------------------------------------------

    async def _prepare_code_review_submit(
        self,
        ws_real: str,
        cfg: Mapping[str, Any],
        *,
        scope: Mapping[str, Any] | None,
        content: str | None,
        plan_path: str | None,
        context_paths: Sequence[str] | None,
    ) -> cr.CodeRound:
        if plan_path is not None:
            raise OrchestratorError(
                "INVALID_INPUT", "kind='code_review' takes no plan_path; pass scope.paths and an optional brief as content."
            )
        if context_paths:
            raise OrchestratorError("INVALID_INPUT", "kind='code_review' takes no context_paths; widen scope.paths instead.")
        try:
            sc = cr.validate_scope(scope)
        except cr.CodeReviewInputError as exc:
            raise OrchestratorError(exc.code, exc.message) from exc
        max_plan = int((cfg.get("storage") or {}).get("max_plan_bytes", 131072))
        if content is not None and len(content.encode("utf-8")) > max_plan:
            raise OrchestratorError("PAYLOAD_TOO_LARGE", f"Code review brief exceeds max_plan_bytes ({max_plan}).")
        brief = cr.brief_text_for(sc, content)

        def _work() -> cr.CodeRound:
            base = cr.resolve_diff_base(ws_real, sc.diff_base) if sc.diff_base else None
            return cr.prepare_round(ws_real, sc, cfg, brief_text=brief, base_sha=base)

        try:
            rnd = await asyncio.to_thread(_work)
        except cr.CodeReviewInputError as exc:
            raise OrchestratorError(exc.code, exc.message) from exc
        except cr.GitTimeout as exc:
            raise OrchestratorError("GIT_TIMEOUT", self._git_timeout_hint(exc)) from exc
        except cr.GitError as exc:
            raise OrchestratorError("INVALID_INPUT", f"git failed while scanning the scope: {exc}") from exc
        if not rnd.manifest:
            tally = ", ".join(f"{k}={v}" for k, v in sorted(rnd.scan.excluded.items())) or "none"
            raise OrchestratorError(
                "INVALID_INPUT",
                f"No reviewable text files in scope {list(sc.paths)}"
                + (" changed against diff_base" if sc.diff_base and not sc.include_unchanged else "")
                + f" (excluded: {tally}).",
            )
        return rnd

    @staticmethod
    def _git_timeout_hint(exc: BaseException) -> str:
        return (
            f"{exc}. Nothing was submitted; retry, narrow scope.paths, or raise code_review.git_timeout_s "
            "in the user config (a slow filesystem such as a Windows drive under WSL makes git slow)."
        )

    @staticmethod
    def _merge_code_review_disclosures(c: Any, review_id: str, disclosures: Mapping[str, Sequence[str]]) -> None:
        if not disclosures:
            return
        row = c.execute("SELECT disclosures_json FROM code_review_scopes WHERE review_id = ?", (review_id,)).fetchone()
        if row is None:
            return
        cur: dict[str, list[str]] = json.loads(row["disclosures_json"] or "{}")
        for code, details in disclosures.items():
            lst = cur.setdefault(str(code), [])
            for d in details:
                if d not in lst and len(lst) < 50:
                    lst.append(str(d)[:300])
        c.execute(
            "UPDATE code_review_scopes SET disclosures_json = ? WHERE review_id = ?",
            (json.dumps(cur, sort_keys=True), review_id),
        )

    def _store_code_review_round(
        self, c: Any, review_id: str, round_num: int, rnd: cr.CodeRound, *, first: bool = False
    ) -> None:
        if first:
            c.execute(
                """
                INSERT OR REPLACE INTO code_review_scopes (review_id, scope_json, brief_text, base_sha, disclosures_json)
                VALUES (?, ?, ?, ?, '{}')
                """,
                (review_id, json.dumps(rnd.scope.to_json_obj(), sort_keys=True), rnd.brief_text, rnd.base_sha),
            )
        cr.store_round_snapshot(c, review_id=review_id, round_num=round_num, rnd=rnd)
        self._merge_code_review_disclosures(c, review_id, rnd.disclosures)

    @staticmethod
    def _code_review_scope(ledger: Ledger, review_id: str) -> tuple[cr.Scope, str, str | None]:
        row = ledger.conn.execute(
            "SELECT scope_json, brief_text, base_sha FROM code_review_scopes WHERE review_id = ?", (review_id,)
        ).fetchone()
        if row is None:
            raise OrchestratorError("INVALID_TRANSITION", f"Code review '{review_id}' has no stored scope.")
        return cr.validate_scope(json.loads(row["scope_json"])), str(row["brief_text"] or ""), row["base_sha"]

    @staticmethod
    def _open_finding_paths(findings: Sequence[Mapping[str, Any]]) -> dict[str, list[int]]:
        out: dict[str, list[int]] = {}
        for f in findings:
            if f.get("state") != "open" or not f.get("evidence_path"):
                continue
            line = f.get("matched_line") or f.get("evidence_line")
            lst = out.setdefault(str(f["evidence_path"]), [])
            if isinstance(line, int) and line >= 1:
                lst.append(int(line))
        return out

    def _code_review_round_context(
        self, ledger: Ledger, review_id: str, round_num: int, open_findings: Sequence[Mapping[str, Any]],
        cfg: Mapping[str, Any],
    ) -> dict[str, Any]:
        conn = ledger.conn
        rows = cr.load_round_rows(conn, review_id, round_num)
        order = cr.manifest_order(rows)
        prev_rows = cr.load_round_rows(conn, review_id, round_num - 1) if round_num >= 2 else {}
        expired = round_num >= 2 and not prev_rows
        finding_lines = {p: ls for p, ls in self._open_finding_paths(open_findings).items() if p in rows and ls}
        if expired:
            with ledger.transaction() as c:
                self._merge_code_review_disclosures(
                    c, review_id, {"snapshot_expired": [f"round {round_num - 1} snapshot is gone; full mode"]}
                )
        return {
            "manifest": order,
            "items": [
                cr.ManifestItem(
                    path=p,
                    sha256=str(rows[p]["sha256"]),
                    lines=int(rows[p]["lines"] or 0),
                    change=str(rows[p]["change"] or "unchanged"),
                    attributed=bool(rows[p]["attributed"]),
                    pinned=p in finding_lines,
                )
                for p in order
            ],
            "bodies": cr.load_round_bodies(conn, review_id, round_num),
            "base_bodies": cr.load_round_bodies(conn, review_id, round_num, base=True),
            "prev_bodies": cr.load_round_bodies(conn, review_id, round_num - 1) if prev_rows else None,
            "changed_prev": (
                {p for p in order if p not in prev_rows or str(prev_rows[p]["sha256"]) != str(rows[p]["sha256"])}
                if round_num >= 2
                else set()
            ),
            "finding_lines": finding_lines,
            "expired": expired,
            "budget": int(cr.code_review_settings(cfg)["max_bytes_per_member"]),
        }

    async def _change_budget(
        self,
        ledger: Ledger,
        review: Mapping[str, Any],
        last_comp: Mapping[str, Any],
        new_text: str,
        cr_round: cr.CodeRound | None,
        lg_snap: Mapping[str, Any],
    ) -> tuple[int, int, list[str]]:
        """(changed lines, finalize budget, unreviewed changed files) against the last reviewed
        round. A code review counts source diffs, never manifest-listing lines (plan §3)."""
        if cr_round is not None:
            rid, rnum = str(review["review_id"]), int(last_comp["round"])
            rows = cr.load_round_rows(ledger.conn, rid, rnum)
            bodies = cr.load_round_bodies(ledger.conn, rid, rnum)
            # difflib over large files can take seconds: never on the event loop.
            changed, unreviewed, reviewed_lines = await asyncio.to_thread(cr.code_changed_lines, rows, bodies, cr_round)
            return changed, compute_finalize_budget(reviewed_lines, lg_snap), unreviewed
        old_text = str(last_comp["plan_text"])
        return (
            await asyncio.to_thread(compute_changed_lines, old_text, new_text),
            compute_finalize_budget(len(old_text.splitlines()), lg_snap),
            [],
        )

    async def _prepare_code_review_followup(
        self, ledger: Ledger, loaded: LoadedConfig, review: Mapping[str, Any], cur_round: int
    ) -> cr.CodeRound:
        """Re-walk the scope for round N+1 or finalize: sticky manifest, pinned finding files
        (even outside scope.paths) and the previous round's stat cache."""
        review_id = str(review["review_id"])
        sc, brief, base_sha = self._code_review_scope(ledger, review_id)
        prev_rows = cr.load_round_rows(ledger.conn, review_id, cur_round)
        # An expired snapshot rebuilds the manifest like round 1 (plan §3 snapshot_expired).
        prior_manifest = cr.manifest_order(prev_rows) if prev_rows else None
        pinned = list(self._open_finding_paths(ledger.list_findings(review_id)))
        ws_real = str(review["workspace_root"])
        # Every pin goes through extra_paths: ls-files may not list it (gitignored, or outside
        # scope.paths), and a pinned file is always kept and snapshotted (plan §3).
        extra = list(pinned)
        try:
            return await asyncio.to_thread(
                cr.prepare_round,
                ws_real,
                sc,
                loaded.config,
                brief_text=brief,
                base_sha=base_sha,
                prior_rows=prev_rows or None,
                prior_manifest=prior_manifest,
                pinned=pinned,
                extra_paths=extra,
            )
        except cr.GitTimeout as exc:
            raise OrchestratorError("GIT_TIMEOUT", self._git_timeout_hint(exc)) from exc
        except cr.GitError as exc:
            raise OrchestratorError("INVALID_INPUT", f"git failed while re-scanning the scope: {exc}") from exc

    def _close_out_of_scope_findings(
        self, c: Any, review_id: str, cur_round: int, rnd: cr.CodeRound, *, workspace_root: str,
        cfg: Mapping[str, Any],
    ) -> None:
        """A finding closes as out_of_scope only when its file no longer exists as a non-secret
        regular file in the workspace (deleted or renamed). Cap eviction, lockfile/binary
        exclusion or a gitignore never closes one."""
        gone: list[str] = []
        for f in c.execute(
            "SELECT finding_id, evidence_path FROM findings WHERE review_id = ? AND state = 'open' AND evidence_path IS NOT NULL",
            (review_id,),
        ).fetchall():
            ev = str(f["evidence_path"])
            if ev in rnd.scan.entries or cr.path_still_reviewable(workspace_root, ev, cfg):
                continue
            c.execute(
                "UPDATE findings SET state = 'closed', closed_by_round = ?, closed_reason = 'out_of_scope' "
                "WHERE review_id = ? AND finding_id = ?",
                (int(cur_round), review_id, f["finding_id"]),
            )
            gone.append(f"{f['finding_id']}: {f['evidence_path']}")
        if gone:
            self._merge_code_review_disclosures(c, review_id, {"out_of_scope": gone})

    def _code_review_payload(self, ledger: Ledger, review: Mapping[str, Any]) -> dict[str, Any] | None:
        if str(review.get("kind")) != "code_review":
            return None
        rid = str(review["review_id"])
        row = ledger.conn.execute(
            "SELECT scope_json, base_sha, disclosures_json FROM code_review_scopes WHERE review_id = ?", (rid,)
        ).fetchone()
        if row is None:
            return None
        rows = cr.load_round_rows(ledger.conn, rid, int(review["round"]))
        return {
            "scope": json.loads(row["scope_json"]),
            "diff_base_sha": row["base_sha"],
            "manifest_files": cr.manifest_order(rows),
            "in_scope_files": len(rows),
            "disclosures": json.loads(row["disclosures_json"] or "{}"),
        }

    # ------------------------------------------------------------------
    # Shared cost-cap, disposition validation, summary & transcript helpers
    # ------------------------------------------------------------------

    def _cumulative_cost_usd(self, ledger: Ledger, review_id: str) -> float:
        row = ledger.conn.execute(
            """
            SELECT COALESCE(SUM(cost_usd), 0.0) AS total_cost
            FROM round_member_results
            WHERE review_id = ? AND cost_usd IS NOT NULL
            """,
            (review_id,),
        ).fetchone()
        return round(float(row["total_cost"] or 0.0), 6) if row else 0.0

    def _is_cost_capped(self, ledger: Ledger, review: Mapping[str, Any]) -> bool:
        lg_snap = json.loads(review.get("loop_guards_snapshot_json") or "{}")
        cum_cost = self._cumulative_cost_usd(ledger, str(review["review_id"]))
        return is_cost_cap_reached(cum_cost, lg_snap)

    def _validate_dispositions(
        self,
        dispositions: Sequence[Mapping[str, Any]] | None,
        all_findings_by_id: Mapping[str, Mapping[str, Any]],
        *,
        info_only: bool,
    ) -> tuple[list[tuple[str, str, str | None]], list[dict[str, str]]]:
        """Validate ALL disposition entries upfront before any DB write.

        Returns (valid_entries, ignored_entries) where valid_entries is a list of
        (finding_id, status, reason_or_none). When info_only=True, entries targeting
        non-'info' findings are placed in ignored_entries and never mutate blockers.
        """
        if not dispositions:
            return [], []
        valid: list[tuple[str, str, str | None]] = []
        ignored: list[dict[str, str]] = []
        for raw in dispositions:
            if not isinstance(raw, Mapping):
                raise OrchestratorError("INVALID_INPUT", "Each disposition must be an object.")
            fid = str(raw.get("finding_id") or "").strip()
            if not fid or fid not in all_findings_by_id:
                raise OrchestratorError(
                    "INVALID_INPUT",
                    f"Unknown finding_id in dispositions: '{fid}'.",
                )
            dst = str(raw.get("status") or "").strip().lower()
            reason = str(raw.get("reason") or "").strip()
            if dst not in ("accepted", "rejected", "deferred"):
                raise OrchestratorError("INVALID_INPUT", f"Invalid disposition status: {dst}")
            if dst in ("rejected", "deferred") and not reason:
                raise OrchestratorError(
                    "INVALID_INPUT",
                    f"Disposition '{dst}' for finding '{fid}' requires a non-empty reason.",
                )
            f_row = all_findings_by_id[fid]
            if info_only and str(f_row["state"]) != "info":
                ignored.append(
                    {
                        "finding_id": fid,
                        "reason": f"Finding '{fid}' has state '{f_row['state']}', not 'info'; skipped on finalize.",
                    }
                )
                continue
            valid.append((fid, dst, reason or None))
        return valid, ignored

    def _build_disclosure_messages(
        self,
        review: Mapping[str, Any],
        status: str,
        max_rounds: int,
        cur_round: int,
    ) -> list[str]:
        msgs: list[str] = []
        if bool(review.get("partial_failure")):
            msgs.append(
                "Partial reviewer failure occurred in one or more rounds; not all configured reviewers completed."
            )
        unver_cnt = int(review.get("unverified_rejected_count") or 0)
        if unver_cnt > 0:
            msgs.append(
                f"{unver_cnt} unverified finding(s) were rejected by the owner without reviewer re-verification."
            )
        fin_from = str(review.get("finalized_from_status") or "")
        if status == "MAX_ROUNDS_REACHED" or fin_from == "MAX_ROUNDS_REACHED":
            if cur_round < max_rounds:
                msgs.append(
                    "Review stopped at the cumulative cost cap (`max_review_cost_usd`); any remaining open blockers are listed below."
                )
            else:
                msgs.append(
                    f"Review reached `max_rounds` ({max_rounds}); any remaining open blockers are listed below."
                )
        elif status == "DIMINISHING_RETURNS" or fin_from == "DIMINISHING_RETURNS":
            msgs.append(
                "Review stopped due to diminishing returns (only edge-case/alternative findings remained)."
            )
        delta = int(review.get("unreviewed_delta_lines") or 0)
        if delta > 0:
            msgs.append(
                f"{delta} line(s) changed after the last completed review round were finalized without re-review."
            )
        return msgs

    def _refresh_transcript(self, ledger: Ledger, review_id: str, transcript_dir: str, verdict_notes: Sequence[str] = ()) -> str:
        review = ledger.get_review(review_id)
        assert review is not None
        rounds = [
            dict(r)
            for r in ledger.conn.execute(
                "SELECT * FROM review_rounds WHERE review_id = ? ORDER BY round ASC",
                (review_id,),
            ).fetchall()
        ]
        mres_by_round: dict[int, list[dict[str, Any]]] = {}
        all_mres: list[dict[str, Any]] = []
        for rnd in rounds:
            rnum = int(rnd["round"])
            rows = [
                dict(m)
                for m in ledger.conn.execute(
                    "SELECT * FROM round_member_results WHERE review_id = ? AND round = ? ORDER BY member_id ASC, attempt ASC",
                    (review_id, rnum),
                ).fetchall()
            ]
            mres_by_round[rnum] = rows
            all_mres.extend(rows)
        findings = ledger.list_findings(review_id)
        dispositions = ledger.list_dispositions(review_id)
        user_decisions = ledger.list_user_decisions(review_id)

        summary_md: str | None = None
        st = str(review["status"])
        if st in ("CONVERGED", "DIMINISHING_RETURNS", "MAX_ROUNDS_REACHED", "FINALIZED"):
            lg_snap = json.loads(review.get("loop_guards_snapshot_json") or "{}")
            max_rounds = int(lg_snap.get("max_rounds", DEFAULT_MAX_ROUNDS))
            summary_obj = build_review_summary(
                review=review,
                rounds=rounds,
                all_member_results=all_mres,
                findings=findings,
                dispositions=dispositions,
                user_decisions=user_decisions,
                compact_json=False,
            )
            disclosures = self._build_disclosure_messages(review, st, max_rounds, int(review["round"]))
            summary_md = render_summary_markdown(
                summary_obj,
                compact=False,
                heading="## Executive Summary & Impact Scorecard",
                transcript_path=None,
                disclosures=disclosures,
            )

        md = render_transcript_markdown(
            review=review,
            rounds=rounds,
            member_results_by_round=mres_by_round,
            findings=findings,
            dispositions=dispositions,
            user_decisions=user_decisions,
            verdict_mismatch_notes=verdict_notes,
            summary_markdown=summary_md,
        )
        tpath = write_transcript_file(transcript_dir, review_id, md)
        with ledger.transaction() as c:
            c.execute("UPDATE reviews SET transcript_path = ? WHERE review_id = ?", (tpath, review_id))
        return tpath

    def _build_review_response(
        self,
        ledger: Ledger,
        review_id: str,
        *,
        recommended_action: str | None = None,
        retry_after_seconds: float | None = None,
        warnings: Sequence[str] = (),
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        review = ledger.get_review(review_id)
        assert review is not None
        rnum = int(review["round"])
        latest_members = ledger.get_latest_member_results(review_id, rnum)
        all_findings = ledger.list_findings(review_id)
        dispositions = ledger.list_dispositions(review_id)
        open_blockers = [f for f in all_findings if f["state"] == "open"]
        info_findings = [f for f in all_findings if f["state"] == "info"]

        latest_disp_by_fid: dict[str, dict[str, Any]] = {}
        for d in sorted(dispositions, key=lambda x: int(x.get("round") or 0)):
            latest_disp_by_fid[str(d["finding_id"])] = d

        # Verdict mismatch display note (verdict=="revise" with 0 blocking findings from that member)
        verdict_notes: list[str] = []
        for m in latest_members:
            if m.get("status") == "OK" and m.get("verdict") == "revise":
                m_blockers = [
                    f for f in open_blockers if f["member_id"] == m["member_id"] and int(f["round"]) == rnum
                ]
                if not m_blockers:
                    verdict_notes.append(
                        f"Member '{m['member_id']}' returned verdict='revise' with 0 blocking findings; "
                        "convergence is governed strictly by structured blocking findings."
                    )

        status = str(review["status"])
        action = recommended_action or self._default_recommended_action(status, ledger, review)

        rnd = ledger.get_round(review_id, rnum)
        if retry_after_seconds is None and rnd and rnd.get("retry_after_at"):
            rem = float(rnd["retry_after_at"]) - time.time()
            if rem > 0:
                retry_after_seconds = round(rem, 1)

        elapsed_s = round(max(0.0, time.time() - float(rnd["created_at"])), 1) if rnd else 0.0

        compact_info = []
        for f in info_findings:
            ld = latest_disp_by_fid.get(str(f["finding_id"]))
            compact_info.append(
                {
                    "finding_id": f["finding_id"],
                    "severity": f["severity"],
                    "category": f["category"],
                    "location": f["location"],
                    "title": f["title"],
                    "suggestion": f["suggestion"],
                    "disposition": (
                        {"status": ld["status"], "reason": ld.get("reason")}
                        if ld is not None
                        else None
                    ),
                }
            )

        open_blockers_out = []
        for f in open_blockers:
            item = {
                "finding_id": f["finding_id"],
                "round": f["round"],
                "member_id": f["member_id"],
                "severity": f["severity"],
                "evidence_verified": bool(f["evidence_verified"]),
                "matched_line": f["matched_line"],
                "category": f["category"],
                "resolution_type": f["resolution_type"],
                "reraises_id": f["reraises_id"],
                "location": f["location"],
                "evidence": {
                    "kind": f["evidence_kind"],
                    "quote": f["evidence_quote"],
                    "path": f["evidence_path"],
                    "line": f["evidence_line"],
                },
                "title": f["title"],
                "details": f["details"],
                "suggestion": f["suggestion"],
                "user_question": json.loads(f["user_question_json"]) if f.get("user_question_json") else None,
            }
            open_blockers_out.append(item)

        partial_failure = bool(review.get("partial_failure"))
        unverified_rejected = int(review.get("unverified_rejected_count") or 0) > 0
        open_blockers_disclosure = status in ("MAX_ROUNDS_REACHED", "DIMINISHING_RETURNS") or (
            status == "FINALIZED" and str(review.get("finalized_from_status") or "") in ("MAX_ROUNDS_REACHED", "DIMINISHING_RETURNS")
        ) or int(review.get("unreviewed_delta_lines") or 0) > 0

        resp: dict[str, Any] = {
            "ok": True,
            "review_id": review_id,
            "status": status,
            "round": rnum,
            "recommended_action": action,
            "canonical_plan_key": review["canonical_plan_key"],
            "plan_path": review["plan_path"],
            "plan_hash": review["plan_hash"],
            "finalized_plan_hash": review.get("finalized_plan_hash"),
            "finalized_from_status": review.get("finalized_from_status"),
            "pause_reason": review.get("pause_reason"),
            "skip_reason": review.get("skip_reason"),
            "requester_model": review.get("requester_model"),
            "requester_unresolved": bool(review.get("requester_unresolved")),
            "transcript_path": review.get("transcript_path"),
            "members": [
                {
                    "member_id": m["member_id"],
                    "attempt": m["attempt"],
                    "status": m["status"],
                    "verdict": m.get("verdict"),
                    "duration_s": m.get("duration_s"),
                    "error_text": m.get("error_text"),
                }
                for m in latest_members
            ],
            "open_blockers": open_blockers_out,
            "info_findings": compact_info,
            "partial_failure_requires_user_disclosure": partial_failure,
            "unverified_findings_rejected_requires_user_disclosure": unverified_rejected,
            "open_blockers_require_user_disclosure": open_blockers_disclosure,
            "unreviewed_delta_lines": int(review.get("unreviewed_delta_lines") or 0),
        }
        cr_payload = self._code_review_payload(ledger, review)
        if cr_payload is not None:
            resp["code_review"] = cr_payload
        _roster_ids, benched = self._bench_view(ledger, review)
        if benched:
            resp["benched_members"] = [{"member_id": mid, "reason": why} for mid, why in sorted(benched.items())]
        now_c = time.time()
        cooling_out = []
        for m in json.loads(review.get("roster_snapshot_json") or "[]"):
            cool = active_cooldown(ledger.conn, quota_key(m), now_c)
            if cool is not None:
                cooling_out.append(
                    {
                        "member_id": str(m["id"]),
                        "until_ts": cool["until_ts"],
                        "retry_after_seconds": round(cool["until_ts"] - now_c, 1),
                    }
                )
        if cooling_out:
            resp["cooling_members"] = cooling_out
        jobs_now = ledger.list_running_jobs(review_id=review_id)
        if jobs_now:
            resp["live_jobs"] = [
                {
                    "member_id": str(j["member_id"]),
                    "round": int(j["round"]),
                    "pid": int(j["pid"]),
                    "age_s": round(max(0.0, now_c - float(j["started_at"])), 1),
                }
                for j in jobs_now
            ]
        if status == "RUNNING":
            resp["elapsed_s"] = elapsed_s
            resp["poll_after_seconds"] = 15
        else:
            lg_snap = json.loads(review.get("loop_guards_snapshot_json") or "{}")
            max_rounds = int(lg_snap.get("max_rounds", DEFAULT_MAX_ROUNDS))
            cum_cost = round(self._cumulative_cost_usd(ledger, review_id), 4)
            cost_capped = is_cost_cap_reached(cum_cost, lg_snap)
            terminal_no_more = ("FINALIZED", "CANCELLED", "SKIPPED", "REVIEW_UNAVAILABLE", "MAX_ROUNDS_REACHED")
            resp["cumulative_cost_usd_reported"] = cum_cost
            resp["rounds_remaining"] = (
                0 if (status in terminal_no_more or cost_capped) else max(0, max_rounds - rnum)
            )
            if status in ("ACTIVE", "CONVERGED", "DIMINISHING_RETURNS", "MAX_ROUNDS_REACHED") and not cost_capped:
                # Rounds the agent can still add with council_next_round(extra_rounds=N).
                resp["extra_rounds_available"] = max(0, round_limit(lg_snap) - max(max_rounds, rnum))
            if status in ("CONVERGED", "DIMINISHING_RETURNS", "MAX_ROUNDS_REACHED", "FINALIZED"):
                all_rounds = [
                    dict(r)
                    for r in ledger.conn.execute(
                        "SELECT * FROM review_rounds WHERE review_id = ? ORDER BY round ASC",
                        (review_id,),
                    ).fetchall()
                ]
                all_mres = [
                    dict(m)
                    for m in ledger.conn.execute(
                        "SELECT * FROM round_member_results WHERE review_id = ? ORDER BY round ASC, member_id ASC, attempt ASC",
                        (review_id,),
                    ).fetchall()
                ]
                user_decisions = ledger.list_user_decisions(review_id)
                review_summary = build_review_summary(
                    review=review,
                    rounds=all_rounds,
                    all_member_results=all_mres,
                    findings=all_findings,
                    dispositions=dispositions,
                    user_decisions=user_decisions,
                    compact_json=True,
                )
                resp["review_summary"] = review_summary
                if status == "FINALIZED":
                    disclosures = self._build_disclosure_messages(review, status, max_rounds, rnum)
                    resp["summary_markdown"] = render_summary_markdown(
                        review_summary,
                        compact=True,
                        transcript_path=review.get("transcript_path"),
                        disclosures=disclosures,
                    )
        if retry_after_seconds is not None:
            resp["retry_after_seconds"] = retry_after_seconds
        if verdict_notes:
            resp["verdict_mismatch_notes"] = verdict_notes
        if warnings:
            resp["warnings"] = list(warnings)
        if extra:
            resp.update(extra)
        return resp

    def _default_recommended_action(self, status: str, ledger: Ledger, review: Mapping[str, Any]) -> str:
        if status == "RUNNING":
            return "POLL_STATUS"
        if status == "ACTIVE":
            return "TRIAGE_AND_REVISE"
        if status == "AWAITING_USER_INPUT":
            return "ASK_USER"
        if status == "NEEDS_RETRY":
            rnum = int(review["round"])
            latest = ledger.get_latest_member_results(str(review["review_id"]), rnum)
            if any(m["status"] in DEFERRED_MEMBER_STATUSES for m in latest):
                return "RETRY_AFTER"
            return "RETRY_FAILED_MEMBERS"
        if status == "INTERRUPTED":
            return "RESUME_OR_CANCEL"
        return status

    # ------------------------------------------------------------------
    # Background round execution (canary + parallel providers + convergence)
    # ------------------------------------------------------------------

    def _start_round_task(
        self,
        *,
        loaded: LoadedConfig,
        review_id: str,
        round_num: int,
        target_member_ids: list[str],
        is_retry: bool,
        is_resume: bool,
    ) -> asyncio.Task[None]:
        async def _runner() -> None:
            await self._execute_round(
                loaded=loaded,
                review_id=review_id,
                round_num=round_num,
                target_member_ids=target_member_ids,
                is_retry=is_retry,
                is_resume=is_resume,
            )

        task = asyncio.create_task(_runner())
        self._active_tasks[review_id] = task

        def _cleanup(_t: asyncio.Task[None]) -> None:
            if self._active_tasks.get(review_id) is _t:
                self._active_tasks.pop(review_id, None)

        task.add_done_callback(_cleanup)
        return task

    async def _execute_round(
        self,
        *,
        loaded: LoadedConfig,
        review_id: str,
        round_num: int,
        target_member_ids: list[str],
        is_retry: bool,
        is_resume: bool,
    ) -> None:
        # Short-lived connection for initial snapshot read (never hold one SQLite conn across 7m awaits!)
        with self._open_ledger(loaded) as ledger:
            review = ledger.get_review(review_id)
            rnd = ledger.get_round(review_id, round_num)
            if not review or not rnd:
                return
            all_prior_findings = ledger.list_findings(review_id)
            dispositions = ledger.list_dispositions(review_id)
            user_decisions = ledger.list_user_decisions(review_id)

        workspace_root = str(review["workspace_root"])
        roster: list[dict[str, Any]] = json.loads(review["roster_snapshot_json"] or "[]")
        loop_guards: dict[str, Any] = json.loads(review["loop_guards_snapshot_json"] or "{}")
        context_files: list[dict[str, Any]] = json.loads(rnd["context_files_json"] or "[]")
        context_paths: list[str] = json.loads(review["context_paths_json"] or "[]")
        plan_text = str(rnd["plan_text"])
        plan_label = str(review["plan_path"] or review["canonical_plan_key"])
        kind = str(review["kind"])

        # Earlier rounds only: a resumed round already holds findings its finished members
        # persisted early (plan §2.10), and those are this round's, not prior ones.
        all_prior_findings = [f for f in all_prior_findings if int(f["round"]) < round_num]
        prior_by_id = {f["finding_id"]: f for f in all_prior_findings}
        open_prior_findings = [f for f in all_prior_findings if f["state"] == "open"]
        info_prior_findings = [f for f in all_prior_findings if f["state"] == "info"]

        members_to_run = [m for m in roster if m["id"] in set(target_member_ids)]

        cr_ctx: dict[str, Any] | None = None
        if kind == "code_review":
            with self._open_ledger(loaded) as cr_ledger:
                cr_ctx = self._code_review_round_context(
                    cr_ledger, review_id, round_num, open_prior_findings, loaded.config
                )

        async def _run_one(
            member: dict[str, Any], state: dict[str, int]
        ) -> tuple[dict[str, Any], int, ProviderResult]:
            mid = str(member["id"])
            backend = str(member["backend"])
            with self._open_ledger(loaded) as m_ledger:
                attempt = m_ledger.get_next_member_attempt(review_id, round_num, mid)
                now = time.time()
                bench_note: str | None = None
                held_status = "BENCHED"
                held_retry_after: float | None = None
                budget_remaining: float | None = None
                with m_ledger.transaction() as c:
                    # Guards run before anything else, canary included (plan §2.1, §2.3).
                    cool = active_cooldown(c, quota_key(member), now)
                    bench = self._member_bench(c, review, member, loaded.config)
                    if cool is not None:
                        held_status = "COOLING"
                        held_retry_after = round(cool["until_ts"] - now, 1)
                        bench_note = (
                            f"Member '{mid}' is cooling for {held_retry_after:.0f}s more after a quota limit "
                            f"({str(cool.get('reason') or '')[:160]}); it was not run. The review continues "
                            "without it; `high-council doctor --clear-cooldown` lifts it early."
                        )
                        c.execute(
                            """
                            INSERT INTO round_member_results (
                                review_id, round, member_id, attempt, status, duration_s, retry_after_s,
                                error_text, created_at
                            ) VALUES (?, ?, ?, ?, 'COOLING', 0, ?, ?, ?)
                            """,
                            (review_id, round_num, mid, attempt, held_retry_after, bench_note, now),
                        )
                    elif bench.benched:
                        if bench.reason == "BUDGET":
                            bench_note = (
                                f"Member '{mid}' is benched: its wasted-time budget for this review has "
                                f"{max(0.0, bench.budget_remaining_s or 0.0):.0f}s left, too little for a useful "
                                "attempt; it was not run. A user-gated unbench opens a fresh budget."
                            )
                        else:
                            why = (
                                "it is on probation after failing in earlier reviews, so one failure benches it"
                                if bench.reason == "PROBATION"
                                else f"threshold {bench.threshold}"
                            )
                            bench_note = (
                                f"Member '{mid}' is benched after {bench.counted_failures} counted failure(s) "
                                f"in this review ({why}); it was not run. A user-gated unbench restores one attempt."
                            )
                        c.execute(
                            """
                            INSERT INTO round_member_results (
                                review_id, round, member_id, attempt, status, duration_s, error_text, created_at
                            ) VALUES (?, ?, ?, ?, 'BENCHED', 0, ?, ?)
                            """,
                            (review_id, round_num, mid, attempt, bench_note, now),
                        )
                        record_bench_event_if_new(
                            c, review_id=review_id, member_id=mid, state=bench, at_round=round_num, now=now
                        )
                    else:
                        budget_remaining = bench.budget_remaining_s
                        c.execute(
                            """
                            INSERT INTO round_member_results (
                                review_id, round, member_id, attempt, status, created_at
                            ) VALUES (?, ?, ?, ?, 'RUNNING', ?)
                            """,
                            (review_id, round_num, mid, attempt, now),
                        )
                if bench_note is not None:
                    state["attempt"] = attempt
                    return member, attempt, ProviderResult(
                        status=held_status, error_text=bench_note, duration_s=0.0, retry_after_s=held_retry_after
                    )
                full_done = m_ledger.has_full_review_completed(review_id, mid)
                state["attempt"] = attempt
                # Never stack: kill any surviving reviewer of this review+member first, then
                # claim the member with a placeholder row (pid=0). The row marks this server as
                # the round's owner (canary phase included) until _execute_round ends.
                await self._kill_stale_member_processes(m_ledger, review_id, mid)
                m_ledger.register_running_job(
                    review_id=review_id,
                    round_num=round_num,
                    member_id=mid,
                    owner_instance_id=self.server_instance_id,
                    owner_pid=self.owner_pid,
                    owner_proc_start_time=self.owner_proc_start_time,
                    pid=0,
                    pgid=0,
                    proc_start_time="",
                )

            provider = self._get_provider(backend)
            if provider is None:
                res = ProviderResult(status="CONFIG_ERROR", error_text=f"Unknown provider backend: {backend}")
                return member, attempt, res

            # Step A: Canary check inside shared wait_seconds budget
            try:
                with self._open_ledger(loaded) as c_ledger:
                    canary_ok, canary_detail = await self.ensure_provider_canary(
                        provider, workspace_root=workspace_root, cfg=loaded.config, ledger=c_ledger
                    )
            except CanaryBusy as exc:
                # Contention is deferral, never a counted CANARY_FAILED (plan §2.1).
                return member, attempt, ProviderResult(status="BUSY", retry_after_s=BUSY_RETRY_AFTER_S, error_text=str(exc))
            if not canary_ok:
                res = ProviderResult(status="CANARY_FAILED", error_text=canary_detail)
                return member, attempt, res

            # Step B: Choose full vs scoped prompt & schema
            full_mode = (round_num == 1) or (not full_done)
            schema_file = (
                self.schemas_dir / "reviewer_output.schema.json"
                if round_num == 1
                else self.schemas_dir / "re_review_output.schema.json"
            )
            effort = select_effort(
                member, kind, review.get("plan_path"),
                cr_ctx["manifest"] if cr_ctx is not None else context_paths, workspace_root, loaded.config,
            )
            code_files = None
            if cr_ctx is not None:
                # Delivery follows the member's own full_mode, not the round (plan §3).
                delivery = await asyncio.to_thread(
                    cr.plan_delivery,
                    cr_ctx["items"],
                    cr_ctx["bodies"],
                    budget=cr_ctx["budget"],
                    full_mode=full_mode or cr_ctx["expired"],
                    round_num=round_num,
                    prev_bodies=cr_ctx["prev_bodies"],
                    base_bodies=cr_ctx["base_bodies"],
                    finding_lines=cr_ctx["finding_lines"],
                    changed_since_prev=cr_ctx["changed_prev"],
                )
                code_files = delivery.files
                if delivery.disclosures:
                    with self._open_ledger(loaded) as d_ledger:
                        with d_ledger.transaction() as c:
                            self._merge_code_review_disclosures(c, review_id, delivery.disclosures)
            member_timeout_s = int(member.get("timeout_seconds") or DEFAULT_MEMBER_TIMEOUT_S)
            if budget_remaining is not None:
                # One clamped value feeds the prompt's pacing note, the provider timeout and the
                # supervisor deadline (plan §2.4). The predicate already refused a too-short one.
                member_timeout_s = max(1, min(member_timeout_s, int(budget_remaining)))
            member_max_budget = member.get("max_budget_usd")
            prompt, _tok = build_review_prompt(
                kind=kind,
                round_num=round_num,
                full_review_mode=full_mode,
                plan_text=plan_text,
                plan_label=plan_label,
                context_files=context_files,
                context_summary=review.get("context_summary"),
                diff_text=rnd.get("diff_text"),
                change_summary=rnd.get("change_summary"),
                open_findings=open_prior_findings,
                info_findings=info_prior_findings,
                dispositions=dispositions,
                user_decisions=user_decisions,
                current_member_id=mid,
                timeout_seconds=member_timeout_s,
                max_budget_usd=float(member_max_budget) if isinstance(member_max_budget, (int, float)) else None,
                code_files=code_files,
            )

            heartbeat_task: asyncio.Task[None] | None = None
            def _on_spawn(pid: int, pgid: int, proc_start: str) -> None:
                nonlocal heartbeat_task
                # Promote our spawn claim (pid=-1) to the live pid, but only while the claim
                # still stands and the review is still RUNNING. Otherwise raise: the spawner's
                # finally kills the just-started group before it can bill anything.
                with self._open_ledger(loaded) as s_ledger:
                    if not self._promote_spawn_claim(s_ledger, review_id, round_num, mid, pid, pgid, proc_start):
                        raise SpawnInvalidated(
                            "Review was cancelled, skipped or lost while the reviewer was starting; "
                            "the reviewer was killed."
                        )

                async def _hb() -> None:
                    while True:
                        await asyncio.sleep(10.0)
                        with self._open_ledger(loaded) as hb_ledger:
                            hb_ledger.heartbeat_running_job(
                                review_id, round_num, mid, self.server_instance_id
                            )

                heartbeat_task = asyncio.create_task(_hb())

            try:
                with self._open_ledger(loaded) as b_ledger:
                    claim, busy = self._claim_member_spawn(
                        b_ledger, review_id, round_num, mid, backend=backend, loop_guards=loop_guards
                    )
                if claim == "gone":
                    res = ProviderResult(
                        status="INTERRUPTED",
                        error_text="Review was cancelled, skipped or lost before this reviewer started; nothing was spawned.",
                    )
                elif claim == "busy":
                    assert busy is not None
                    if int(busy["pid"]) == -1:
                        hint = SPAWN_CLAIM_TTL_S
                    else:
                        # Same member id, so the blocker runs under the same timeout as ours.
                        hint = float(busy["started_at"]) + member_timeout_s + 15.0 - time.time()
                    hint = min(max(hint, BUSY_RETRY_AFTER_S / 2), float(member_timeout_s))
                    if busy.get("backend_cap"):
                        busy_text = (
                            f"Backend '{backend}' already runs {busy['backend_cap']} live reviewer(s) or canaries "
                            f"(max_live_reviewers_per_backend); '{mid}' was not started. Retry after one finishes."
                        )
                    else:
                        busy_text = (
                            f"Member '{mid}' already has a live or starting reviewer "
                            f"(review {busy['review_id']} round {busy['round']}); refusing to stack "
                            "a second one. Retry after it finishes, or cancel that review."
                        )
                    res = ProviderResult(
                        status="BUSY",
                        retry_after_s=round(hint, 1),
                        error_text=busy_text,
                        # Blocker identity: a retry against the same live blocker is not charged.
                        raw_json=json.dumps(
                            {
                                "blocker": {
                                    "pid": int(busy.get("pid") or 0),
                                    "proc_start_time": str(busy.get("proc_start_time") or ""),
                                    "review_id": str(busy.get("review_id") or ""),
                                    "round": int(busy.get("round") or 0),
                                }
                            }
                        ),
                    )
                else:
                    try:
                        res = await provider.run_review(
                            member=member,
                            prompt=prompt,
                            schema_path=schema_file,
                            effort=effort,
                            workspace_root=workspace_root,
                            cfg=loaded.config,
                            timeout_seconds=member_timeout_s,
                            on_spawn=_on_spawn,
                        )
                    except asyncio.CancelledError:
                        raise
                    except SpawnInvalidated as exc:
                        res = ProviderResult(status="INTERRUPTED", error_text=str(exc))
                    except Exception as exc:
                        res = ProviderResult(status="ERROR", error_text=f"Provider exception: {exc}")
            finally:
                if heartbeat_task is not None and not heartbeat_task.done():
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass
                # Process gone; keep the placeholder so the round stays claimed until it ends.
                try:
                    with self._open_ledger(loaded) as f_ledger:
                        f_ledger.release_running_job_process(review_id, round_num, mid, self.server_instance_id)
                except Exception:
                    pass

            return member, attempt, res

        async def _run_one_isolated(member: dict[str, Any]) -> tuple[dict[str, Any], int, ProviderResult]:
            # A bookkeeping failure in one member becomes that member's ERROR; it must not
            # cancel healthy siblings and throw away their paid results.
            state: dict[str, int] = {}
            try:
                out = await _run_one(member, state)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if "attempt" not in state:
                    raise
                out = member, state["attempt"], ProviderResult(
                    status="ERROR", error_text=f"Internal error: {type(exc).__name__}: {exc}"[:500]
                )
            try:
                out = (out[0], out[1], self._apply_quota_cooldown(loaded, out[0], out[2]))
            except Exception:
                logger.exception("could not record a quota cooldown for %s/%s", review_id, out[0]["id"])
            # Persist this member's paid result now, so an interruption of the rest of the round
            # never throws it away (plan §2.10). The round persist retries it if this fails.
            try:
                with self._open_ledger(loaded) as p_ledger:
                    self._persist_member_result(
                        p_ledger,
                        review_id=review_id,
                        round_num=round_num,
                        member=out[0],
                        attempt=out[1],
                        res=out[2],
                        plan_text=plan_text,
                        context_files=context_files,
                        workspace_root=workspace_root,
                        cfg=loaded.config,
                        loop_guards=loop_guards,
                        prior_by_id=prior_by_id,
                    )
            except Exception:
                logger.exception("early persist failed for %s/%s; the round persist will retry", review_id, out[0]["id"])
            return out

        member_tasks = [asyncio.create_task(_run_one_isolated(m)) for m in members_to_run]
        try:
            results = await asyncio.gather(*member_tasks)
            if cr_ctx is not None:
                # At persist, manifest files are re-hashed; drift is disclosed (plan §3).
                drift = await asyncio.to_thread(cr.manifest_drift, workspace_root, cr_ctx["items"])
                if drift:
                    with self._open_ledger(loaded) as d_ledger:
                        with d_ledger.transaction() as c:
                            self._merge_code_review_disclosures(c, review_id, {"files_changed_during_review": drift})
            # Persist results & process findings atomically with a fresh short-lived connection
            with self._open_ledger(loaded) as ledger:
                self._persist_round_completion(
                    ledger=ledger,
                    loaded=loaded,
                    review_id=review_id,
                    round_num=round_num,
                    workspace_root=workspace_root,
                    plan_text=plan_text,
                    context_files=context_files,
                    loop_guards=loop_guards,
                    prior_by_id=prior_by_id,
                    open_prior_findings=open_prior_findings,
                    dispositions=dispositions,
                    results=results,
                )
        except BaseException as exc:
            # Cancellation (shutdown / council_cancel) or any failure: stop every sibling member
            # (each kills its own reviewer group on the way out), then leave an actionable state
            # instead of a review stuck in RUNNING.
            for t in member_tasks:
                if not t.done():
                    t.cancel()
            await self._drain_member_tasks(member_tasks)
            if isinstance(exc, asyncio.CancelledError):
                reason = "Round interrupted (server shutdown or cancel)"
            else:
                reason = f"Round failed: {type(exc).__name__}: {exc}"[:500]
            self._interrupt_round(loaded, review_id, round_num, reason)
            if not isinstance(exc, (asyncio.CancelledError, Exception)):
                raise
        finally:
            try:
                with self._open_ledger(loaded) as ledger:
                    ledger.delete_round_running_jobs(review_id, round_num, self.server_instance_id)
            except Exception:
                pass

    @staticmethod
    async def _await_killed_task(task: asyncio.Task[None] | None, timeout_s: float = 20.0) -> None:
        """Bounded wait for a cancelled round task to finish killing its reviewers."""
        if task is None or task.done():
            return
        try:
            await asyncio.wait({task}, timeout=timeout_s)
        except asyncio.CancelledError:
            pass

    @staticmethod
    async def _drain_member_tasks(tasks: Sequence[asyncio.Task[Any]]) -> None:
        """Wait for member tasks to finish their kill paths, even if we are cancelled again."""
        pending = [t for t in tasks if not t.done()]
        while pending:
            try:
                await asyncio.wait(pending)
            except asyncio.CancelledError:
                for t in pending:
                    t.cancel()
            pending = [t for t in pending if not t.done()]
        for t in tasks:
            if not t.cancelled():
                t.exception()  # mark retrieved; avoids "exception was never retrieved" noise

    def _apply_quota_cooldown(self, loaded: LoadedConfig, member: Mapping[str, Any], res: ProviderResult) -> ProviderResult:
        """A quota reset of at least 120 s cools the member's quota instead of retrying into it
        (plan §2.3). Canary error text goes through the same parser, so a quota hit during the
        canary is never a counted CANARY_FAILED."""
        if res.status not in ("RATE_LIMITED", "CANARY_FAILED"):
            return res
        text = res.error_text or ""
        if res.status == "CANARY_FAILED" and not looks_rate_limited(text):
            return res
        reset = res.retry_after_s if res.retry_after_s is not None else parse_quota_reset_s(text)
        if reset is None or reset < COOLDOWN_MIN_RESET_S:
            if res.status == "CANARY_FAILED":
                return dc_replace(res, status="RATE_LIMITED", retry_after_s=reset)
            return res
        with self._open_ledger(loaded) as ledger:
            with ledger.transaction() as c:
                until = write_cooldown(c, qk=quota_key(member), member_id=str(member["id"]), reset_s=reset, reason=text)
        until_iso = datetime.fromtimestamp(until, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return dc_replace(
            res,
            status="COOLING",
            retry_after_s=round(min(float(reset), COOLDOWN_MAX_S), 1),
            error_text=f"{text[:800]} [quota cooling until {until_iso}; the review continues without this member]",
        )

    def _canary_cleared_at(
        self, conn: sqlite3.Connection, review: Mapping[str, Any], member: Mapping[str, Any], cfg: Mapping[str, Any] | None
    ) -> float | None:
        """Latest canary pass for the member's own cache key (plan §2.1). Cheap: spawns no reviewer."""
        provider = self._get_provider(str(member.get("backend") or ""))
        if provider is None:
            return None
        try:
            if cfg is None:
                cfg = self._load_cfg(str(review.get("workspace_root") or "") or None).config
            key = provider.canary_cache_info(str(review.get("workspace_root") or ""), cfg)[0]
        except Exception:
            return None
        row = conn.execute("SELECT last_passed_at FROM canary_passes WHERE cache_key = ?", (key,)).fetchone()
        return float(row[0]) if row is not None else None

    def _member_guard_inputs(
        self, conn: sqlite3.Connection, review: Mapping[str, Any], member: Mapping[str, Any], cfg: Mapping[str, Any] | None
    ) -> tuple[float | None, bool]:
        """(canary_cleared_at, on_probation) for the bench predicate."""
        lg = json.loads(review.get("loop_guards_snapshot_json") or "{}")
        return (
            self._canary_cleared_at(conn, review, member, cfg),
            member_on_probation(conn, review=review, member=member, loop_guards=lg),
        )

    def _member_bench(
        self, conn: sqlite3.Connection, review: Mapping[str, Any], member: Mapping[str, Any], cfg: Mapping[str, Any] | None
    ) -> Any:
        cleared, probation = self._member_guard_inputs(conn, review, member, cfg)
        return member_bench_state(
            conn,
            review_id=str(review["review_id"]),
            member_id=str(member["id"]),
            loop_guards=json.loads(review.get("loop_guards_snapshot_json") or "{}"),
            canary_cleared_at=cleared,
            probation=probation,
            member_timeout_s=float(member.get("timeout_seconds") or DEFAULT_MEMBER_TIMEOUT_S),
        )

    def _bench_view(
        self, ledger: Ledger, review: Mapping[str, Any], cfg: Mapping[str, Any] | None = None
    ) -> tuple[list[str], dict[str, str]]:
        """Roster member ids and the currently benched ones (id -> reason) for a review."""
        roster = json.loads(review.get("roster_snapshot_json") or "[]")
        if cfg is None:
            try:
                cfg = self._load_cfg(str(review.get("workspace_root") or "") or None).config
            except Exception:
                cfg = {}
        benched: dict[str, str] = {}
        for m in roster:
            st = self._member_bench(ledger.conn, review, m, cfg)
            if st.benched:
                benched[str(m["id"])] = str(st.reason)
        return [str(m["id"]) for m in roster], benched

    def _recovery_ids(
        self, ledger: Ledger, review: Mapping[str, Any], cur_round: int, benched: Mapping[str, str]
    ) -> list[str]:
        roster = json.loads(review.get("roster_snapshot_json") or "[]")
        try:
            cfg = self._load_cfg(str(review.get("workspace_root") or "") or None).config
        except Exception:
            cfg = {}
        cleared = {str(m["id"]): self._canary_cleared_at(ledger.conn, review, m, cfg) for m in roster}
        cooled = cooling_ended_ids(
            ledger.conn, review_id=str(review["review_id"]), members=roster, current_round=cur_round
        )
        return sorted(
            cooled
            | recovery_target_ids(
                ledger.conn,
                review_id=str(review["review_id"]),
                member_ids=[str(m["id"]) for m in roster],
                current_round=cur_round,
                canary_cleared_at={k: v for k, v in cleared.items() if v is not None},
                benched_ids=set(benched),
            )
        )

    def _persist_member_result(
        self,
        ledger: Ledger,
        *,
        review_id: str,
        round_num: int,
        member: Mapping[str, Any],
        attempt: int,
        res: ProviderResult,
        plan_text: str,
        context_files: Sequence[Mapping[str, Any]],
        workspace_root: str,
        cfg: Mapping[str, Any],
        loop_guards: Mapping[str, Any],
        prior_by_id: Mapping[str, Mapping[str, Any]],
    ) -> bool:
        """Write one member's terminal result, with its findings, in one guarded transaction
        (plan §2.10). Lands only when this attempt is the member's newest, the review is not
        CANCELLED/SKIPPED, and the row is still RUNNING or INTERRUPTED (a foreign sweep's
        INTERRUPTED still lands). Returns whether it landed; a second call is a no-op."""
        mid = str(member["id"])
        raw_json = res.raw_json
        if res.status == "OK" and not raw_json:
            # Kept so a later round persist can rebuild this member's verdicts.
            raw_json = json.dumps(
                {
                    "verdict": res.verdict,
                    "summary": res.summary,
                    "prior_finding_verdicts": list(res.prior_finding_verdicts or []),
                }
            )
        finding_rows: list[dict[str, Any]] = []
        if res.status == "OK":
            # Processed once, here, against the workspace the reviewer saw. A code review
            # verifies against this round's snapshot first (plan §3 Evidence).
            rev_kind = None
            snapshot_text = None
            kind_row = ledger.conn.execute("SELECT kind FROM reviews WHERE review_id = ?", (review_id,)).fetchone()
            if kind_row is not None and str(kind_row["kind"]) == "code_review":
                rev_kind = "code_review"
                snap_bodies = cr.load_round_bodies(ledger.conn, review_id, round_num)
                snapshot_text = snap_bodies.get
            proc_f = process_reviewer_findings(
                res.findings,
                round_num=round_num,
                member_id=mid,
                member_short_id=str(member["short_id"]),
                plan_text=plan_text,
                context_files=context_files,
                workspace_root=workspace_root,
                cfg=cfg,
                loop_guards=loop_guards,
                existing_prior_findings=prior_by_id,
                kind=rev_kind,
                snapshot_text=snapshot_text,
            )
            finding_rows = [pf.to_db_row(review_id) for pf in proc_f.findings]
        with ledger.transaction() as c:
            newest = c.execute(
                "SELECT MAX(attempt) AS a FROM round_member_results WHERE review_id = ? AND round = ? AND member_id = ?",
                (review_id, round_num, mid),
            ).fetchone()
            if newest is None or newest["a"] is None or int(newest["a"]) != int(attempt):
                return False
            rev = c.execute("SELECT status FROM reviews WHERE review_id = ?", (review_id,)).fetchone()
            if rev is None or str(rev["status"]) in ("CANCELLED", "SKIPPED"):
                return False
            cur = c.execute(
                """
                UPDATE round_member_results
                SET status = ?, verdict = ?, provider_session_id = ?, duration_s = ?,
                    input_tokens = ?, output_tokens = ?, thinking_tokens = ?,
                    cost_usd = ?, retry_after_s = ?, error_text = ?, raw_json = ?
                WHERE review_id = ? AND round = ? AND member_id = ? AND attempt = ?
                  AND status IN ('RUNNING', 'INTERRUPTED')
                """,
                (
                    res.status,
                    res.verdict,
                    res.provider_session_id,
                    res.duration_s,
                    res.input_tokens,
                    res.output_tokens,
                    res.thinking_tokens,
                    res.cost_usd,
                    res.retry_after_s,
                    res.error_text,
                    raw_json,
                    review_id,
                    round_num,
                    mid,
                    attempt,
                ),
            )
            if cur.rowcount != 1:
                return False
            if res.status in COUNTED_FAILURE_STATUSES:
                # Audit record of the bench this result caused; the counting stays authoritative.
                rev_row = c.execute("SELECT * FROM reviews WHERE review_id = ?", (review_id,)).fetchone()
                if rev_row is not None:
                    record_bench_event_if_new(
                        c,
                        review_id=review_id,
                        member_id=mid,
                        state=self._member_bench(c, dict(rev_row), member, cfg),
                        at_round=round_num,
                    )
            for row in finding_rows:
                c.execute(
                    """
                    INSERT OR IGNORE INTO findings (
                        review_id, finding_id, round, member_id, severity, evidence_verified,
                        matched_line, category, resolution_type, reraises_id, state,
                        closed_by_round, closed_reason, location, evidence_kind,
                        evidence_quote, evidence_path, evidence_line, title, details,
                        suggestion, user_question_json
                    ) VALUES (
                        :review_id, :finding_id, :round, :member_id, :severity, :evidence_verified,
                        :matched_line, :category, :resolution_type, :reraises_id, :state,
                        :closed_by_round, :closed_reason, :location, :evidence_kind,
                        :evidence_quote, :evidence_path, :evidence_line, :title, :details,
                        :suggestion, :user_question_json
                    )
                    """,
                    row,
                )
        return True

    def _apply_unbench(
        self,
        ledger: Ledger,
        review: Mapping[str, Any],
        cur_round: int,
        unbench: Sequence[str],
        *,
        approved: bool,
    ) -> None:
        """Write user-approved unbench events (plan §2.1). Fails closed without approval."""
        review_id = str(review["review_id"])
        roster_ids, benched = self._bench_view(ledger, review)
        wanted = list(dict.fromkeys(str(m) for m in unbench))
        unknown = [m for m in wanted if m not in roster_ids]
        if unknown:
            raise OrchestratorError("INVALID_INPUT", f"unbench names members not in this review's roster: {unknown}.")
        not_benched = [m for m in wanted if m not in benched]
        if not_benched:
            raise OrchestratorError("INVALID_INPUT", f"unbench names members that are not benched: {not_benched}.")
        capped = [
            m for m in wanted
            if unbench_count(ledger.conn, review_id=review_id, member_id=m) >= MAX_UNBENCHES_PER_MEMBER_PER_REVIEW
        ]
        if capped:
            raise OrchestratorError(
                "INVALID_INPUT",
                f"unbench limit ({MAX_UNBENCHES_PER_MEMBER_PER_REVIEW} per member per review) reached for {capped}; "
                "submit a new review (force_new=True) or cancel this one.",
            )
        if not approved:
            raise OrchestratorError(
                "USER_APPROVAL_REQUIRED",
                "Unbench needs verified user approval, and none was available. Ask the user to run "
                f"`high-council doctor --unbench {review_id} <member>`, then call council_next_round "
                "with retry_failed_only=True.",
            )
        now = time.time()
        with ledger.transaction() as c:
            for mid in wanted:
                record_unbench(c, review_id=review_id, member_id=mid, at_round=cur_round, reason="user", now=now)

    @staticmethod
    def _reopen_unavailable_review(ledger: Ledger, review: Mapping[str, Any], cur_round: int) -> None:
        """Atomically move a REVIEW_UNAVAILABLE review back to RUNNING for a recovery attempt,
        only while no other review is active for its key (plan §2.1)."""
        review_id = str(review["review_id"])
        ph = ",".join("?" for _ in ACTIVE_REVIEW_STATUSES)
        now = time.time()
        try:
            with ledger.transaction() as c:
                other = c.execute(
                    f"""
                    SELECT review_id FROM reviews
                    WHERE conversation_id = ? AND canonical_plan_key = ? AND review_id != ? AND status IN ({ph})
                    LIMIT 1
                    """,
                    (review["conversation_id"], review["canonical_plan_key"], review_id, *ACTIVE_REVIEW_STATUSES),
                ).fetchone()
                if other is not None:
                    raise OrchestratorError(
                        "ACTIVE_REVIEW_EXISTS",
                        f"Review '{other['review_id']}' is already active for this plan; it cannot be reopened.",
                    )
                cur = c.execute(
                    "UPDATE reviews SET status = 'RUNNING', updated_at = ? WHERE review_id = ? AND status = 'REVIEW_UNAVAILABLE'",
                    (now, review_id),
                )
                if cur.rowcount != 1:
                    raise OrchestratorError(
                        "INVALID_TRANSITION", f"Review '{review_id}' changed concurrently; read its status again."
                    )
                c.execute(
                    "UPDATE review_rounds SET status = 'RUNNING' WHERE review_id = ? AND round = ?",
                    (review_id, cur_round),
                )
                if review.get("plan_path"):
                    c.execute(
                        """
                        UPDATE conversation_plans SET active_review_id = ?, updated_at = ?
                        WHERE conversation_id = ? AND canonical_plan_key = ?
                        """,
                        (review_id, now, review["conversation_id"], review["canonical_plan_key"]),
                    )
        except sqlite3.IntegrityError as exc:
            raise OrchestratorError(
                "ACTIVE_REVIEW_EXISTS", f"Another review is already active for this plan: {exc}"
            ) from exc

    def _run_persist_only_completion(
        self, loaded: LoadedConfig, ledger: Ledger, review_id: str, round_num: int, from_status: str
    ) -> None:
        """Entry transition for a persist-only completion: re-check the status in one
        transaction, move round and review to RUNNING (retry_count untouched) so the round
        persist's guard accepts the landing, then land it. On failure the review returns to
        INTERRUPTED rather than sitting in RUNNING with no owner."""
        now = time.time()
        with ledger.transaction() as c:
            row = c.execute("SELECT status, round FROM reviews WHERE review_id = ?", (review_id,)).fetchone()
            if row is None or str(row["status"]) != from_status or int(row["round"]) != int(round_num):
                raise OrchestratorError(
                    "INVALID_TRANSITION", f"Review '{review_id}' changed concurrently; read its status again."
                )
            c.execute(
                "UPDATE review_rounds SET status = 'RUNNING' WHERE review_id = ? AND round = ?",
                (review_id, round_num),
            )
            c.execute(
                "UPDATE reviews SET status = 'RUNNING', updated_at = ? WHERE review_id = ?",
                (now, review_id),
            )
        try:
            self._persist_only_completion(loaded, ledger, review_id, round_num)
        except Exception as exc:
            with ledger.transaction() as c:
                self._interrupt_round_tx(
                    c, review_id, round_num, f"Persist-only completion failed: {type(exc).__name__}: {exc}"[:500], time.time()
                )
            raise

    def _persist_only_completion(self, loaded: LoadedConfig, ledger: Ledger, review_id: str, round_num: int) -> None:
        """Land a round from its stored member rows, spawning nothing (plan §2.10)."""
        review = ledger.get_review(review_id)
        rnd = ledger.get_round(review_id, round_num)
        if review is None or rnd is None:
            return
        prior = [f for f in ledger.list_findings(review_id) if int(f["round"]) < round_num]
        self._persist_round_completion(
            ledger=ledger,
            loaded=loaded,
            review_id=review_id,
            round_num=round_num,
            workspace_root=str(review["workspace_root"]),
            plan_text=str(rnd["plan_text"]),
            context_files=json.loads(rnd["context_files_json"] or "[]"),
            loop_guards=json.loads(review["loop_guards_snapshot_json"] or "{}"),
            prior_by_id={f["finding_id"]: f for f in prior},
            open_prior_findings=[f for f in prior if f["state"] == "open"],
            dispositions=ledger.list_dispositions(review_id),
            results=[],
        )

    @staticmethod
    def _round_persist_superseded(
        c: sqlite3.Connection,
        *,
        review_id: str,
        round_num: int,
        results: Sequence[tuple[dict[str, Any], int, ProviderResult]],
    ) -> bool:
        """True when a cancel, a skip or a newer attempt means this owner must not persist."""
        rev = c.execute("SELECT status FROM reviews WHERE review_id = ?", (review_id,)).fetchone()
        if rev is None or str(rev["status"]) in ("CANCELLED", "SKIPPED"):
            return True
        for member, attempt, _res in results:
            newest = c.execute(
                "SELECT MAX(attempt) AS a FROM round_member_results WHERE review_id = ? AND round = ? AND member_id = ?",
                (review_id, round_num, str(member["id"])),
            ).fetchone()
            if newest is not None and newest["a"] is not None and int(newest["a"]) > int(attempt):
                return True
        return False

    def _persist_round_completion(
        self,
        *,
        ledger: Ledger,
        loaded: LoadedConfig,
        review_id: str,
        round_num: int,
        workspace_root: str,
        plan_text: str,
        context_files: list[dict[str, Any]],
        loop_guards: dict[str, Any],
        prior_by_id: dict[str, dict[str, Any]],
        open_prior_findings: list[dict[str, Any]],
        dispositions: list[dict[str, Any]],
        results: Sequence[tuple[dict[str, Any], int, ProviderResult]],
    ) -> None:
        now = time.time()
        current_review = ledger.get_review(review_id)
        if not current_review or current_review["status"] in ("CANCELLED", "SKIPPED"):
            return

        verdicts_by_member: dict[str, list[dict[str, Any]]] = {}
        verdict_notes: list[str] = []

        for member, attempt, res in results:
            # Normally already landed by the early persist; this is the fallback. It is guarded
            # and idempotent, so a row that already landed is never written twice.
            self._persist_member_result(
                ledger,
                review_id=review_id,
                round_num=round_num,
                member=member,
                attempt=attempt,
                res=res,
                plan_text=plan_text,
                context_files=context_files,
                workspace_root=workspace_root,
                cfg=loaded.config,
                loop_guards=loop_guards,
                prior_by_id=prior_by_id,
            )
            if res.status == "OK":
                verdicts_by_member[str(member["id"])] = list(res.prior_finding_verdicts or [])

        # A newer attempt for any of this round's members means another server resumed the round
        # while this owner was still running it. Keep this owner's member rows (paid results stay
        # visible); the newer attempt decides findings and the round/review status.
        if self._round_persist_superseded(ledger.conn, review_id=review_id, round_num=round_num, results=results):
            return

        # Evaluate verdicts (for Round >= 2, OR locked user decisions on any round)
        latest_results = ledger.get_latest_member_results(review_id, round_num)
        ok_member_ids = {str(r["member_id"]) for r in latest_results if str(r["status"]) == "OK"}
        # This round's findings, as stored by each member's early persist. That includes members
        # that finished before an interruption, so a resumed round 2+ still applies their
        # supersedes and user-decision closures (plan §2.10). They are never re-processed.
        new_findings_rows = [
            f
            for f in ledger.list_findings(review_id)
            if int(f["round"]) == int(round_num) and str(f["member_id"]) in ok_member_ids
        ]
        user_decided_ids = ledger.list_user_decided_finding_ids(review_id)
        re_review_sev = set(loop_guards.get("re_review_severities") or ("critical", "high"))

        # Include verdicts from members who already succeeded earlier in this round (e.g. during retry)
        for r in latest_results:
            mid = str(r["member_id"])
            if r["status"] == "OK" and mid not in verdicts_by_member and r.get("raw_json"):
                try:
                    raw_obj = json.loads(r["raw_json"])
                    if isinstance(raw_obj, dict) and isinstance(raw_obj.get("prior_finding_verdicts"), list):
                        verdicts_by_member[mid] = raw_obj["prior_finding_verdicts"]
                except json.JSONDecodeError:
                    pass

        still_open_marked: set[str] = set()
        closed_updates: list[tuple[str, str, str]] = []
        if round_num >= 2 or user_decided_ids:
            vres = resolve_round_verdicts(
                prior_open_findings=open_prior_findings if round_num >= 2 else [],
                all_findings_by_id=prior_by_id,
                new_findings_this_round=new_findings_rows,
                ok_member_ids=ok_member_ids,
                verdicts_by_member=verdicts_by_member,
                user_decided_finding_ids=user_decided_ids,
                re_review_severities=re_review_sev,
            )
            still_open_marked = vres.still_open_marked_ids
            closed_updates = list(vres.closed_updates)

        # Evaluate convergence on the findings as they will stand once the closures land. The
        # closures are written in the final transaction below, with the round and review status,
        # so a cancel or a newer attempt that lands first leaves the findings untouched (§2.8).
        closure_by_id = {fid: (state, reason) for fid, state, reason in closed_updates}
        all_findings_now = []
        for f in ledger.list_findings(review_id):
            if f["finding_id"] in closure_by_id:
                state, reason = closure_by_id[f["finding_id"]]
                f = {**f, "state": state, "closed_by_round": round_num, "closed_reason": reason}
            all_findings_now.append(f)
        all_by_id_now = {f["finding_id"]: f for f in all_findings_now}
        open_blockers_now = [f for f in all_findings_now if f["state"] == "open"]
        rnd_now = ledger.get_round(review_id, round_num)
        assert rnd_now is not None
        rev_now = ledger.get_review(review_id)
        assert rev_now is not None

        roster_ids, benched = self._bench_view(ledger, rev_now)
        outcome = evaluate_convergence(
            mode="round_complete",
            round_num=round_num,
            user_pauses=int(rev_now["user_pauses"]),
            loop_guards=loop_guards,
            benched_ids=frozenset(benched),
            roster_ids=roster_ids,
            latest_member_results=latest_results,
            round_retry_count=int(rnd_now["retry_count"]),
            round_rate_limit_retries=int(rnd_now["rate_limit_retries"]),
            open_blockers=open_blockers_now,
            all_findings_by_id=all_by_id_now,
            dispositions=dispositions,
            user_decided_finding_ids=user_decided_ids,
            still_open_marked_ids=still_open_marked,
            cumulative_cost_usd=self._cumulative_cost_usd(ledger, review_id),
        )

        round_status = "FAILED" if outcome.status == "REVIEW_UNAVAILABLE" else "COMPLETED"
        retry_after_at = (now + outcome.retry_after_seconds) if outcome.retry_after_seconds else None
        new_user_pauses = int(rev_now["user_pauses"]) + (1 if outcome.increment_user_pauses else 0)

        with ledger.transaction() as c:
            # Re-check inside the write lock: a cancel, skip or newer attempt may have landed
            # since the checks above. Any of them means this owner no longer decides the round.
            if self._round_persist_superseded(c, review_id=review_id, round_num=round_num, results=results):
                return
            for fid, new_state, closed_reason in closed_updates:
                c.execute(
                    """
                    UPDATE findings
                    SET state = ?, closed_by_round = ?, closed_reason = ?
                    WHERE review_id = ? AND finding_id = ?
                    """,
                    (new_state, round_num, closed_reason, review_id, fid),
                )
            c.execute(
                """
                UPDATE review_rounds
                SET status = ?, retry_after_at = ?
                WHERE review_id = ? AND round = ? AND status IN ('RUNNING', 'INTERRUPTED')
                """,
                (round_status, retry_after_at, review_id, round_num),
            )
            c.execute(
                """
                UPDATE reviews
                SET status = ?, pause_reason = ?, user_pauses = ?,
                    partial_failure = ?, updated_at = ?
                WHERE review_id = ?
                  AND (status = 'RUNNING' OR (status = 'INTERRUPTED' AND round = ?))
                """,
                (
                    outcome.status,
                    outcome.pause_reason,
                    new_user_pauses,
                    1 if outcome.partial_failure else 0,
                    now,
                    review_id,
                    # A sweep (e.g. from a pre-fix server) may have marked this live round
                    # INTERRUPTED; the round really finished, so its outcome still lands.
                    int(round_num),
                ),
            )
            # Update conversation_plans active_review_id + user notice if REVIEW_UNAVAILABLE
            if rev_now.get("plan_path"):
                user_md = (
                    f"**High Council:** Review `{review_id}` ended with `REVIEW_UNAVAILABLE`."
                    if outcome.status == "REVIEW_UNAVAILABLE"
                    else None
                )
                c.execute(
                    """
                    UPDATE conversation_plans
                    SET active_review_id = ?, last_seen_hash = ?,
                        pending_user_markdown = COALESCE(?, pending_user_markdown),
                        updated_at = ?
                    WHERE conversation_id = ? AND canonical_plan_key = ?
                    """,
                    (
                        review_id,
                        rev_now["plan_hash"],
                        user_md,
                        now,
                        rev_now["conversation_id"],
                        rev_now["canonical_plan_key"],
                    ),
                )

        self._refresh_transcript(ledger, review_id, loaded.transcript_dir, verdict_notes)

    async def _wait_for_task(
        self, review_id: str, wait_seconds: float, ledger: Ledger | None = None
    ) -> None:
        if wait_seconds <= 0:
            return
        task = self._active_tasks.get(review_id)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=wait_seconds)
            except asyncio.TimeoutError:
                pass
            return
        if ledger is None:
            return
        # The round runs in another server (or nowhere): poll the shared ledger, sweeping lost
        # rounds, instead of returning at once so callers cannot spin on POLL_STATUS.
        deadline = time.monotonic() + wait_seconds
        while True:
            await self._sweep_off_loop(ledger)
            rev = ledger.get_review(review_id)
            if rev is None or rev["status"] != "RUNNING":
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(LEDGER_POLL_INTERVAL_S, remaining))

    async def _sweep_off_loop(self, ledger: Ledger) -> int:
        """Run the orphan sweep in a worker thread on its own connection: each kill may wait
        REVIEWER_KILL_GRACE_S, which must never stall the event loop (plan §2.8)."""

        def _work() -> int:
            with Ledger(ledger.db_path, busy_timeout_ms=ledger.busy_timeout_ms) as own:
                return self.sweep_reapable_orphans(own)

        return await asyncio.to_thread(_work)

    def _clamp_wait(self, wait_seconds: float | None, default_s: float, max_s: float) -> float:
        val = default_s if wait_seconds is None else float(wait_seconds)
        return max(0.0, min(val, max_s))

    # ------------------------------------------------------------------
    # Tool 1: council_submit_review
    # ------------------------------------------------------------------

    async def submit_review(
        self,
        *,
        conversation_id: str,
        workspace_root: str,
        artifact_dir: str | None = None,
        harness: str | None = None,
        kind: str,
        plan_path: str | None = None,
        content: str | None = None,
        topic_key: str | None = None,
        context_paths: Sequence[str] | None = None,
        requesting_model: str | None = None,
        context_summary: str | None = None,
        force_new: bool = False,
        wait_seconds: float | None = None,
        scope: Mapping[str, Any] | None = None,
        max_rounds: int | None = None,
    ) -> dict[str, Any]:
        if kind not in ("spec", "plan", "feature_design", "fix_design", "code_review"):
            raise OrchestratorError("INVALID_INPUT", f"Unsupported kind: {kind}")

        ws_real = os.path.realpath(workspace_root)
        loaded = self._load_cfg(ws_real)
        cfg = loaded.config
        lg = cfg["loop_guards"]
        round_warnings: list[str] = []
        if max_rounds is not None:
            if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1:
                raise OrchestratorError("INVALID_INPUT", "'max_rounds' must be an integer >= 1.")
            limit = round_limit(lg)
            if max_rounds > limit:
                round_warnings.append(
                    f"max_rounds={max_rounds} is above the configured max_rounds_limit; using {limit}."
                )
            lg = {**lg, "max_rounds": min(max_rounds, limit)}
        wait_s = self._clamp_wait(wait_seconds, float(lg["default_wait_seconds"]), float(lg["max_wait_seconds"]))

        cr_round: cr.CodeRound | None = None
        if kind == "code_review":
            cr_round = await self._prepare_code_review_submit(
                ws_real, cfg, scope=scope, content=content, plan_path=plan_path, context_paths=context_paths
            )
            stored_plan_path, plan_text, plan_hash = None, cr_round.plan_text, cr_round.plan_hash
            context_files, norm_ctx_paths = [], []
            canonical_key = (
                _canonical_inline_key(kind, topic_key) if topic_key else cr.canonical_key(cr_round.scope)
            )
        else:
            if scope is not None:
                raise OrchestratorError("INVALID_INPUT", "'scope' is only accepted for kind='code_review'.")
            stored_plan_path, plan_text, plan_hash, context_files, norm_ctx_paths = (
                self._load_plan_and_contexts(
                    plan_path=plan_path,
                    content=content,
                    context_paths=context_paths,
                    workspace_root=ws_real,
                    artifact_dir=artifact_dir,
                    cfg=cfg,
                )
            )
            canonical_key = stored_plan_path if stored_plan_path else _canonical_inline_key(kind, topic_key)

        with self._open_ledger(loaded) as ledger:
            await self._sweep_off_loop(ledger)
            now = time.time()

            # Check existing active or latest review for (conversation_id, canonical_key)
            existing = ledger.get_active_review_for_key(conversation_id, canonical_key)
            if existing is None:
                latest_any = ledger.get_latest_review_for_key(conversation_id, canonical_key)
                if latest_any and latest_any["status"] in ("FINALIZED", "SKIPPED"):
                    existing = latest_any

            supersede_id: str | None = None
            if existing is not None:
                st = str(existing["status"])
                eid = str(existing["review_id"])
                ehash = str(existing["plan_hash"])
                fhash = str(existing.get("finalized_plan_hash") or ehash)
                eround = int(existing["round"])
                e_lg = json.loads(existing["loop_guards_snapshot_json"] or "{}")
                e_max_rounds = int(e_lg.get("max_rounds", lg["max_rounds"]))
                more_rounds_hint = (
                    "Call council_finalize, or council_next_round with extra_rounds=1 for another round."
                    if eround < round_limit(e_lg)
                    else "Call council_finalize."
                )

                if st == "RUNNING":
                    if ehash == plan_hash and not force_new:
                        await self._wait_for_task(eid, wait_s, ledger)
                        return self._build_review_response(ledger, eid, warnings=loaded.warnings)
                    raise OrchestratorError(
                        "ROUND_IN_PROGRESS",
                        f"Review '{eid}' is currently RUNNING. Wait/poll status or cancel first.",
                        {"review_id": eid},
                    )
                elif st in ("ACTIVE", "NEEDS_RETRY", "AWAITING_USER_INPUT", "INTERRUPTED"):
                    if ehash == plan_hash and not force_new:
                        return self._build_review_response(ledger, eid, warnings=loaded.warnings)
                    if force_new:
                        supersede_id = eid
                    else:
                        raise OrchestratorError(
                            "ACTIVE_REVIEW_EXISTS",
                            f"Active review '{eid}' (status={st}) already exists for this plan. "
                            "Use council_next_round to continue, or pass force_new=true.",
                            {"review_id": eid, "status": st},
                        )
                elif st in ("CONVERGED", "DIMINISHING_RETURNS"):
                    if ehash == plan_hash and not force_new:
                        return self._build_review_response(ledger, eid, warnings=loaded.warnings)
                    if force_new:
                        supersede_id = eid
                    elif eround < e_max_rounds and not self._is_cost_capped(ledger, existing):
                        raise OrchestratorError(
                            "USE_NEXT_ROUND",
                            f"Review '{eid}' is {st} at round {eround}/{e_max_rounds}. "
                            "Call council_next_round or council_finalize.",
                            {"review_id": eid},
                        )
                    else:
                        if self._is_cost_capped(ledger, existing):
                            msg = (
                                f"Review '{eid}' is {st} and reached the cumulative cost cap "
                                "(max_review_cost_usd). Call council_finalize."
                            )
                        else:
                            msg = f"Review '{eid}' is {st} at max round {eround}. " + more_rounds_hint
                        raise OrchestratorError("USE_FINALIZE", msg, {"review_id": eid})
                elif st == "MAX_ROUNDS_REACHED":
                    if ehash == plan_hash and not force_new:
                        return self._build_review_response(ledger, eid, warnings=loaded.warnings)
                    if force_new:
                        supersede_id = eid
                    else:
                        if eround < e_max_rounds:
                            msg = (
                                f"Review '{eid}' stopped at the cumulative cost cap "
                                "(max_review_cost_usd). Call council_finalize."
                            )
                        else:
                            msg = f"Review '{eid}' reached max rounds. " + more_rounds_hint
                        raise OrchestratorError("USE_FINALIZE", msg, {"review_id": eid})
                elif st == "FINALIZED":
                    if fhash == plan_hash and not force_new:
                        return self._build_review_response(ledger, eid, warnings=loaded.warnings)
                    # Different hash or force_new starts fresh review
                elif st == "SKIPPED":
                    if ehash == plan_hash and not force_new:
                        return self._build_review_response(ledger, eid, warnings=loaded.warnings)
                    # Different hash or force_new starts fresh review

            # Resolve post-exclusion participants
            excl = select_participants(
                cfg["members"],
                requesting_model,
                cfg["self_exclusion"],
                repo_disabled_members=loaded.repo_disabled_members,
            )
            all_warnings = list(loaded.warnings) + round_warnings + list(excl.warnings)

            review_id = _generate_review_id()
            # Zero-participant guard: NEVER clamp min_successful_reviewers to 0!
            if len(excl.participants) == 0:
                with ledger.transaction() as c:
                    ledger.upsert_conversation(
                        conversation_id,
                        harness=harness,
                        workspace_root=ws_real,
                        active_model=requesting_model,
                        now=now,
                    )
                    if supersede_id:
                        c.execute(
                            "UPDATE reviews SET status = 'CANCELLED', updated_at = ? WHERE review_id = ?",
                            (now, supersede_id),
                        )
                    c.execute(
                        """
                        INSERT INTO reviews (
                            review_id, conversation_id, canonical_plan_key, workspace_root,
                            kind, status, round, plan_path, plan_hash,
                            context_paths_json, context_summary,
                            requester_model, requester_unresolved,
                            roster_snapshot_json, loop_guards_snapshot_json,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'REVIEW_UNAVAILABLE', 1, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?)
                        """,
                        (
                            review_id,
                            conversation_id,
                            canonical_key,
                            ws_real,
                            kind,
                            stored_plan_path,
                            plan_hash,
                            json.dumps(norm_ctx_paths),
                            context_summary,
                            excl.requester_slug or requesting_model,
                            1 if excl.requester_unresolved else 0,
                            json.dumps(lg),
                            now,
                            now,
                        ),
                    )
                self._refresh_transcript(ledger, review_id, loaded.transcript_dir)
                return self._build_review_response(
                    ledger,
                    review_id,
                    recommended_action="REVIEW_UNAVAILABLE",
                    warnings=all_warnings,
                    extra={"reason": "NO_ELIGIBLE_REVIEWERS"},
                )

            # Freeze post-exclusion snapshot and re-clamp min_successful_reviewers >= 1
            lg_snapshot = dict(lg)
            lg_snapshot["min_successful_reviewers"] = max(
                1, min(int(lg["min_successful_reviewers"]), len(excl.participants))
            )

            with ledger.transaction() as c:
                ledger.upsert_conversation(
                    conversation_id,
                    harness=harness,
                    workspace_root=ws_real,
                    active_model=requesting_model,
                    now=now,
                )
                if supersede_id:
                    c.execute(
                        "UPDATE reviews SET status = 'CANCELLED', updated_at = ? WHERE review_id = ?",
                        (now, supersede_id),
                    )
                c.execute(
                    """
                    INSERT INTO reviews (
                        review_id, conversation_id, canonical_plan_key, workspace_root,
                        kind, status, round, plan_path, plan_hash,
                        context_paths_json, context_summary,
                        requester_model, requester_unresolved,
                        roster_snapshot_json, loop_guards_snapshot_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'RUNNING', 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        review_id,
                        conversation_id,
                        canonical_key,
                        ws_real,
                        kind,
                        stored_plan_path,
                        plan_hash,
                        json.dumps(norm_ctx_paths),
                        context_summary,
                        excl.requester_slug or requesting_model,
                        1 if excl.requester_unresolved else 0,
                        json.dumps(excl.participants),
                        json.dumps(lg_snapshot),
                        now,
                        now,
                    ),
                )
                c.execute(
                    """
                    INSERT INTO review_rounds (
                        review_id, round, plan_hash, plan_text, context_files_json,
                        status, retry_count, rate_limit_retries, created_at
                    ) VALUES (?, 1, ?, ?, ?, 'RUNNING', 0, 0, ?)
                    """,
                    (review_id, plan_hash, plan_text, json.dumps(context_files), now),
                )
                if cr_round is not None:
                    self._store_code_review_round(c, review_id, 1, cr_round, first=True)
                if stored_plan_path:
                    ledger.upsert_conversation_plan(
                        conversation_id,
                        canonical_key,
                        stored_plan_path,
                        plan_hash,
                        workspace_root=ws_real,
                        harness=harness,
                        active_review_id=review_id,
                        increment_epoch=True,
                        now=now,
                    )

            target_ids = [str(m["id"]) for m in excl.participants]
            self._start_round_task(
                loaded=loaded,
                review_id=review_id,
                round_num=1,
                target_member_ids=target_ids,
                is_retry=False,
                is_resume=False,
            )

            await self._wait_for_task(review_id, wait_s, ledger)
            return self._build_review_response(ledger, review_id, warnings=all_warnings)

    # ------------------------------------------------------------------
    # Tool 2: council_next_round
    # ------------------------------------------------------------------

    async def next_round(
        self,
        *,
        conversation_id: str,
        workspace_root: str,
        artifact_dir: str | None = None,
        review_id: str,
        expected_round: int,
        retry_failed_only: bool = False,
        include_timeouts: bool = False,
        unbench: Sequence[str] | None = None,
        unbench_approved: bool = False,
        plan_path: str | None = None,
        content: str | None = None,
        context_paths: Sequence[str] | None = None,
        dispositions: Sequence[Mapping[str, Any]] | None = None,
        change_summary: str | None = None,
        wait_seconds: float | None = None,
        extra_rounds: int = 0,
    ) -> dict[str, Any]:
        if isinstance(extra_rounds, bool) or not isinstance(extra_rounds, int) or extra_rounds < 0:
            raise OrchestratorError("INVALID_INPUT", "'extra_rounds' must be an integer >= 0.")
        if extra_rounds and retry_failed_only:
            raise OrchestratorError(
                "INVALID_INPUT", "'extra_rounds' starts a new round; it cannot be combined with retry_failed_only."
            )
        ws_real = os.path.realpath(workspace_root)
        loaded = self._load_cfg(ws_real)
        cfg = loaded.config

        with self._open_ledger(loaded) as ledger:
            await self._sweep_off_loop(ledger)
            review = ledger.get_review(review_id)
            if review is None:
                raise OrchestratorError("NOT_FOUND", f"Review not found: {review_id}")
            self._assert_review_scope(review, conversation_id, ws_real)

            st = str(review["status"])
            cur_round = int(review["round"])
            lg_snap = json.loads(review["loop_guards_snapshot_json"] or "{}")
            roster = json.loads(review["roster_snapshot_json"] or "[]")
            max_rounds = int(lg_snap.get("max_rounds", DEFAULT_MAX_ROUNDS))
            wait_s = self._clamp_wait(
                wait_seconds,
                float(lg_snap.get("default_wait_seconds", 120)),
                float(lg_snap.get("max_wait_seconds", 480)),
            )

            # Status x Tool checks
            if st == "RUNNING":
                # Idempotent replay check
                if retry_failed_only and cur_round == expected_round:
                    await self._wait_for_task(review_id, wait_s, ledger)
                    return self._build_review_response(ledger, review_id)
                if not retry_failed_only and cur_round == expected_round + 1:
                    # Check same plan hash if provided
                    cand_hash = None
                    if content is not None:
                        cand_hash = _sha256_text(content)
                    elif review.get("plan_path") and os.path.isfile(str(review["plan_path"])):
                        cand_hash = _sha256_text(Path(str(review["plan_path"])).read_text(encoding="utf-8", errors="replace"))
                    if cand_hash is None or cand_hash == review["plan_hash"]:
                        await self._wait_for_task(review_id, wait_s, ledger)
                        return self._build_review_response(ledger, review_id)
                raise OrchestratorError("ROUND_IN_PROGRESS", f"Review '{review_id}' is currently RUNNING.")

            if st in ("FINALIZED",):
                raise OrchestratorError("ALREADY_FINALIZED", f"Review '{review_id}' is already FINALIZED.")
            if st == "CANCELLED":
                raise OrchestratorError("CANCELLED", f"Review '{review_id}' was CANCELLED.")
            if st == "SKIPPED":
                raise OrchestratorError("SKIPPED", f"Review '{review_id}' was SKIPPED.")
            if st == "REVIEW_UNAVAILABLE" and not retry_failed_only:
                raise OrchestratorError("REVIEW_UNAVAILABLE", f"Review '{review_id}' is REVIEW_UNAVAILABLE.")
            if st == "AWAITING_USER_INPUT":
                raise OrchestratorError(
                    "USER_DECISION_REQUIRED",
                    f"Review '{review_id}' is AWAITING_USER_INPUT; call council_record_user_decisions first.",
                )
            if st == "MAX_ROUNDS_REACHED" and (cur_round < max_rounds or self._is_cost_capped(ledger, review)):
                raise OrchestratorError(
                    "MAX_ROUNDS_REACHED",
                    f"Review '{review_id}' reached the cumulative cost cap (max_review_cost_usd); call council_finalize.",
                )
            limit = round_limit(lg_snap)
            if extra_rounds:
                # Persisted with the new round below, so a call that fails validation grants nothing.
                max_rounds = min(limit, max_rounds + extra_rounds)
                lg_snap["max_rounds"] = max_rounds
            max_rounds_msg = f"Review '{review_id}' reached max_rounds ({max_rounds}). " + (
                "Pass extra_rounds=1 to run another round, or call council_finalize."
                if cur_round < limit
                else "That is the configured max_rounds_limit; call council_finalize."
            )
            if st == "MAX_ROUNDS_REACHED" and cur_round >= max_rounds:
                raise OrchestratorError("MAX_ROUNDS_REACHED", max_rounds_msg)

            if expected_round != cur_round:
                raise OrchestratorError(
                    "ROUND_MISMATCH",
                    f"expected_round={expected_round} does not match current review round={cur_round}.",
                )

            if unbench:
                self._apply_unbench(ledger, review, cur_round, unbench, approved=unbench_approved)

            now = time.time()
            cur_rnd = ledger.get_round(review_id, cur_round)
            assert cur_rnd is not None

            # --- Path A: retry_failed_only=True ---
            if retry_failed_only:
                if plan_path is not None or content is not None or context_paths is not None or dispositions:
                    raise OrchestratorError(
                        "INVALID_INPUT",
                        "retry_failed_only=True rejects new plan_path, content, context_paths, or dispositions.",
                    )
                if st == "CONVERGED":
                    raise OrchestratorError("ALREADY_CONVERGED", f"Review '{review_id}' is already CONVERGED.")
                if st == "DIMINISHING_RETURNS":
                    raise OrchestratorError("ALREADY_TERMINAL", f"Review '{review_id}' is DIMINISHING_RETURNS.")
                if st == "REVIEW_UNAVAILABLE":
                    _r_ids, benched_u = self._bench_view(ledger, review, cfg)
                    recovery_u = self._recovery_ids(ledger, review, cur_round, benched_u)
                    if not recovery_u:
                        raise OrchestratorError(
                            "RETRY_EXHAUSTED",
                            f"Review '{review_id}' is REVIEW_UNAVAILABLE and no member has a recovery path "
                            "(a user-approved unbench, an ended cooldown, or a cleared canary).",
                        )
                    self._reopen_unavailable_review(ledger, review, cur_round)
                    self._start_round_task(
                        loaded=loaded,
                        review_id=review_id,
                        round_num=cur_round,
                        target_member_ids=recovery_u,
                        is_retry=True,
                        is_resume=False,
                    )
                    await self._wait_for_task(review_id, wait_s, ledger)
                    return self._build_review_response(ledger, review_id)
                if st not in ("ACTIVE", "NEEDS_RETRY", "INTERRUPTED"):
                    raise OrchestratorError("INVALID_TRANSITION", f"Cannot retry from status {st}.")

                latest_mres = {m["member_id"]: m for m in ledger.get_latest_member_results(review_id, cur_round)}
                is_resume = st == "INTERRUPTED"

                # One predicate with convergence (plan §2.2): a missing row, or on resume a row
                # still RUNNING, counts as INTERRUPTED.
                roster_view: list[dict[str, Any]] = []
                for m in roster:
                    mid = str(m["id"])
                    mr = latest_mres.get(mid)
                    mst = str(mr["status"]) if mr else "INTERRUPTED"
                    if is_resume and mst == "RUNNING":
                        mst = "INTERRUPTED"
                    roster_view.append({"member_id": mid, "status": mst})
                roster_ids, benched = self._bench_view(ledger, review, cfg)
                if is_resume:
                    # Resume finishes only what the interruption cut short. Early-persisted
                    # terminal results (OK, TIMEOUT, ERROR, BUSY, ...) are not re-run: an
                    # interruption never grants a free re-run (plan §2.10).
                    failed_rl = []
                    failed_other = [
                        r["member_id"]
                        for r in roster_view
                        if r["status"] == "INTERRUPTED" and r["member_id"] not in benched
                    ]
                else:
                    cooling_ids = {r["member_id"] for r in roster_view if r["status"] == "COOLING"}
                    targets = classify_retry_targets(
                        roster_view,
                        min_ok=effective_min_ok(
                            max(1, int(lg_snap.get("min_successful_reviewers", 1))),
                            roster_ids,
                            benched_ids=set(benched),
                            cooling_ids=cooling_ids,
                        ),
                        include_timeouts=include_timeouts,
                        benched_ids=frozenset(benched),
                    )
                    failed_rl = targets.deferred
                    failed_other = targets.other

                # Recovery targets (plan §2.1) run outside the round's regular retry budget and
                # are never charged to it. When one exists, regular targets whose budget is spent
                # are dropped rather than failing the call.
                recovery = self._recovery_ids(ledger, review, cur_round, benched)
                failed_rl = [m for m in failed_rl if m not in recovery]
                failed_other = [m for m in failed_other if m not in recovery]
                if recovery:
                    max_rl_r = int(lg_snap.get("max_rate_limit_retries", 3))
                    rl_blocked = int(cur_rnd["rate_limit_retries"]) >= max_rl_r or bool(
                        cur_rnd.get("retry_after_at") and float(cur_rnd["retry_after_at"]) > now
                    )
                    if is_resume:
                        failed_other = [
                            m for m in failed_other if ledger.get_next_member_attempt(review_id, cur_round, m) <= 3
                        ]
                    else:
                        if rl_blocked:
                            failed_rl = []
                        if int(cur_rnd["retry_count"]) >= 1:
                            failed_other = []

                target_ids = failed_rl + failed_other + recovery
                if not target_ids and st in ("INTERRUPTED", "NEEDS_RETRY"):
                    # Nothing left to run: land the round from its stored rows instead of
                    # leaving it stuck (plan §2.10, §2.2).
                    self._run_persist_only_completion(loaded, ledger, review_id, cur_round, st)
                    return self._build_review_response(ledger, review_id)
                if not target_ids:
                    timed_out = [r["member_id"] for r in roster_view if r["status"] == "TIMEOUT"]
                    hint = (
                        f" Timed-out members {timed_out} are skipped because enough reviewers succeeded;"
                        " pass include_timeouts=True to retry them."
                        if timed_out
                        else ""
                    )
                    raise OrchestratorError(
                        "RETRY_EXHAUSTED", "No retryable failed or unfinished members remain." + hint
                    )

                # Cooldown check on RATE_LIMITED
                if failed_rl and cur_rnd.get("retry_after_at") and float(cur_rnd["retry_after_at"]) > now:
                    rem = round(float(cur_rnd["retry_after_at"]) - now, 1)
                    raise OrchestratorError(
                        "RETRY_TOO_EARLY",
                        f"Rate-limit cooldown active; retry after {rem}s.",
                        {"retry_after_seconds": rem},
                    )

                if is_resume:
                    # Preserve retry_count; cap attempts <= 3 (recovery attempts are exempt)
                    for mid in failed_rl + failed_other:
                        if ledger.get_next_member_attempt(review_id, cur_round, mid) > 3:
                            raise OrchestratorError(
                                "RETRY_EXHAUSTED",
                                f"Member '{mid}' exceeded maximum resume attempts (3) on round {cur_round}.",
                            )
                else:
                    max_rl = int(lg_snap.get("max_rate_limit_retries", 3))
                    if failed_rl and int(cur_rnd["rate_limit_retries"]) >= max_rl and not failed_other:
                        raise OrchestratorError("RETRY_EXHAUSTED", "Rate-limit retry budget exhausted.")
                    if failed_other and int(cur_rnd["retry_count"]) >= 1 and not failed_rl:
                        raise OrchestratorError("RETRY_EXHAUSTED", "Regular retry budget exhausted.")

                with ledger.transaction() as c:
                    new_rc = int(cur_rnd["retry_count"]) + (0 if is_resume else (1 if failed_other else 0))
                    # A BUSY whose blocker is still the same live process is not charged (plan §2.5):
                    # the retry spawns nothing and costs no quota.
                    charged_rl = [m for m in failed_rl if not self._busy_blocker_still_live(latest_mres.get(m))]
                    new_rlc = int(cur_rnd["rate_limit_retries"]) + (0 if is_resume else (1 if charged_rl else 0))
                    c.execute(
                        """
                        UPDATE review_rounds
                        SET status = 'RUNNING', retry_count = ?, rate_limit_retries = ?, retry_after_at = NULL
                        WHERE review_id = ? AND round = ?
                        """,
                        (new_rc, new_rlc, review_id, cur_round),
                    )
                    c.execute(
                        "UPDATE reviews SET status = 'RUNNING', updated_at = ? WHERE review_id = ?",
                        (now, review_id),
                    )

                self._start_round_task(
                    loaded=loaded,
                    review_id=review_id,
                    round_num=cur_round,
                    target_member_ids=target_ids,
                    is_retry=not is_resume,
                    is_resume=is_resume,
                )
                await self._wait_for_task(review_id, wait_s, ledger)
                return self._build_review_response(ledger, review_id)

            # --- Path B: retry_failed_only=False ---
            if st == "NEEDS_RETRY":
                raise OrchestratorError(
                    "RETRY_REQUIRED",
                    f"Review '{review_id}' is NEEDS_RETRY; call council_next_round(..., retry_failed_only=True).",
                )
            if st == "INTERRUPTED":
                raise OrchestratorError(
                    "RESUME_OR_CANCEL",
                    f"Review '{review_id}' is INTERRUPTED; resume with retry_failed_only=True or council_cancel.",
                )

            cr_round: cr.CodeRound | None = None
            if str(review["kind"]) == "code_review":
                if plan_path is not None or content is not None or context_paths is not None:
                    raise OrchestratorError(
                        "INVALID_INPUT",
                        "A code review re-walks its stored scope; plan_path, content and context_paths are not accepted.",
                    )
                cr_round = await self._prepare_code_review_followup(ledger, loaded, review, cur_round)
                new_plan_text, new_plan_hash = cr_round.plan_text, cr_round.plan_hash
                new_ctx_files, norm_ctx_paths = [], []
            else:
                # Enforce file-backed vs inline lock uniformly
                if review.get("plan_path"):
                    if content is not None:
                        raise OrchestratorError(
                            "INVALID_INPUT",
                            "File-backed review forbids inline 'content'; update the file on disk.",
                        )
                    if plan_path is not None:
                        if os.path.realpath(
                            plan_path if os.path.isabs(plan_path) else os.path.join(ws_real, plan_path)
                        ) != str(review["canonical_plan_key"]):
                            raise OrchestratorError(
                                "PLAN_PATH_MISMATCH",
                                f"plan_path '{plan_path}' does not match locked review file '{review['plan_path']}'.",
                            )
                    effective_plan_path = str(review["plan_path"])
                    effective_content = None
                else:
                    if plan_path is not None:
                        raise OrchestratorError(
                            "INVALID_INPUT",
                            "Inline review forbids 'plan_path'; pass updated inline 'content'.",
                        )
                    if content is None:
                        # Allow disposition-only call without changing inline content
                        effective_content = str(cur_rnd["plan_text"])
                    else:
                        effective_content = content
                    effective_plan_path = None

                eff_ctx_paths = (
                    list(context_paths)
                    if context_paths is not None
                    else json.loads(review["context_paths_json"] or "[]")
                )
                _sp, new_plan_text, new_plan_hash, new_ctx_files, norm_ctx_paths = (
                    self._load_plan_and_contexts(
                        plan_path=effective_plan_path,
                        content=effective_content,
                        context_paths=eff_ctx_paths,
                        workspace_root=ws_real,
                        artifact_dir=artifact_dir,
                        cfg=cfg,
                    )
                )

            # If CONVERGED or DIMINISHING_RETURNS: re-open only if round < max_rounds, under cost cap & diff > finalize budget!
            if st in ("CONVERGED", "DIMINISHING_RETURNS"):
                if cur_round >= max_rounds:
                    raise OrchestratorError("MAX_ROUNDS_REACHED", max_rounds_msg)
                if self._is_cost_capped(ledger, review):
                    raise OrchestratorError(
                        "MAX_ROUNDS_REACHED",
                        f"Review '{review_id}' reached the cumulative cost cap (max_review_cost_usd); call council_finalize.",
                    )
                last_comp = ledger.get_last_completed_round(review_id) or cur_rnd
                changed, budget, _unrev = await self._change_budget(ledger, review, last_comp, new_plan_text, cr_round, lg_snap)
                if changed <= budget:
                    raise OrchestratorError(
                        "USE_FINALIZE",
                        f"Changes ({changed} lines) are within finalize budget ({budget} lines); call council_finalize.",
                    )

            # Validate ALL owner dispositions upfront (atomic — zero partial writes on error)
            unverified_closed = 0
            if dispositions:
                all_f = {f["finding_id"]: f for f in ledger.list_findings(review_id)}
                valid_disps, _ignored = self._validate_dispositions(dispositions, all_f, info_only=False)
                with ledger.transaction() as c:
                    for fid, dst, reason in valid_disps:
                        c.execute(
                            """
                            INSERT INTO dispositions (review_id, round, finding_id, status, reason)
                            VALUES (?, ?, ?, ?, ?)
                            ON CONFLICT(review_id, round, finding_id) DO UPDATE SET
                                status = excluded.status,
                                reason = excluded.reason
                            """,
                            (review_id, cur_round, fid, dst, reason),
                        )
                        f_row = all_f[fid]
                        if (
                            f_row["state"] == "open"
                            and not bool(f_row["evidence_verified"])
                            and dst in ("rejected", "deferred")
                        ):
                            c.execute(
                                """
                                UPDATE findings
                                SET state = 'closed', closed_by_round = ?, closed_reason = 'owner_rejected_unverified'
                                WHERE review_id = ? AND finding_id = ?
                                """,
                                (cur_round, review_id, fid),
                            )
                            unverified_closed += 1
                    if unverified_closed:
                        c.execute(
                            """
                            UPDATE reviews
                            SET unverified_rejected_count = unverified_rejected_count + ?, updated_at = ?
                            WHERE review_id = ?
                            """,
                            (unverified_closed, now, review_id),
                        )

            # Check disposition-only fast-path (spec.md §9)
            all_findings_now = ledger.list_findings(review_id)
            all_by_id_now = {f["finding_id"]: f for f in all_findings_now}
            open_blockers_now = [f for f in all_findings_now if f["state"] == "open"]
            all_disps = ledger.list_dispositions(review_id)
            user_decided_ids = ledger.list_user_decided_finding_ids(review_id)

            # Also check if a verified deferred blocker triggers immediate pause before spending a round
            if st == "ACTIVE" and dispositions:
                last_comp = ledger.get_last_completed_round(review_id) or cur_rnd
                changed, budget, _unrev = await self._change_budget(ledger, review, last_comp, new_plan_text, cr_round, lg_snap)
                plan_modified = new_plan_hash != str(last_comp["plan_hash"])

                if (len(open_blockers_now) == 0 and (not plan_modified or changed <= budget)) or (
                    len(open_blockers_now) > 0
                    and not plan_modified
                    and detect_pause_triggers(
                        open_blockers=open_blockers_now,
                        all_findings_by_id=all_by_id_now,
                        dispositions=all_disps,
                        user_decided_finding_ids=user_decided_ids,
                        still_open_marked_ids=set(),
                        round_num=cur_round,
                    )[0]
                    == "deferred_blocker"
                ):
                    latest_results = ledger.get_latest_member_results(review_id, cur_round)
                    rev_fresh = ledger.get_review(review_id)
                    assert rev_fresh is not None
                    fp_roster, fp_benched = self._bench_view(ledger, rev_fresh)
                    fp_out = evaluate_convergence(
                        mode="disposition_fastpath",
                        round_num=cur_round,
                        user_pauses=int(rev_fresh["user_pauses"]),
                        loop_guards=lg_snap,
                        benched_ids=frozenset(fp_benched),
                        roster_ids=fp_roster,
                        latest_member_results=latest_results,
                        round_retry_count=int(cur_rnd["retry_count"]),
                        round_rate_limit_retries=int(cur_rnd["rate_limit_retries"]),
                        open_blockers=open_blockers_now,
                        all_findings_by_id=all_by_id_now,
                        dispositions=all_disps,
                        user_decided_finding_ids=user_decided_ids,
                        fastpath_plan_modified=plan_modified,
                        cumulative_cost_usd=self._cumulative_cost_usd(ledger, review_id),
                    )
                    if fp_out.status != "ACTIVE":
                        new_pauses = int(rev_fresh["user_pauses"]) + (1 if fp_out.increment_user_pauses else 0)
                        retry_after_at = (now + fp_out.retry_after_seconds) if fp_out.retry_after_seconds else None
                        with ledger.transaction() as c:
                            c.execute(
                                """
                                UPDATE reviews
                                SET status = ?, pause_reason = ?, user_pauses = ?,
                                    partial_failure = ?, updated_at = ?
                                WHERE review_id = ?
                                """,
                                (
                                    fp_out.status,
                                    fp_out.pause_reason,
                                    new_pauses,
                                    1 if fp_out.partial_failure else 0,
                                    now,
                                    review_id,
                                ),
                            )
                            if retry_after_at is not None:
                                c.execute(
                                    "UPDATE review_rounds SET retry_after_at = ? WHERE review_id = ? AND round = ?",
                                    (retry_after_at, review_id, cur_round),
                                )
                        self._refresh_transcript(ledger, review_id, loaded.transcript_dir)
                        return self._build_review_response(
                            ledger,
                            review_id,
                            recommended_action=fp_out.recommended_action,
                            retry_after_seconds=fp_out.retry_after_seconds,
                        )

            # Spawn next round (expected_round + 1)
            next_rnum = cur_round + 1
            if next_rnum > max_rounds:
                raise OrchestratorError("MAX_ROUNDS_REACHED", max_rounds_msg)
            if self._is_cost_capped(ledger, review):
                raise OrchestratorError(
                    "MAX_ROUNDS_REACHED",
                    f"Review '{review_id}' reached the cumulative cost cap (max_review_cost_usd); call council_finalize.",
                )

            diff_text = (
                None
                if cr_round is not None
                else compute_unified_diff(
                    str(cur_rnd["plan_text"]),
                    new_plan_text,
                    label=str(review.get("plan_path") or review["canonical_plan_key"]),
                )
            )
            with ledger.transaction() as c:
                if cr_round is not None:
                    self._close_out_of_scope_findings(
                        c, review_id, cur_round, cr_round, workspace_root=ws_real, cfg=cfg
                    )
                    self._store_code_review_round(c, review_id, next_rnum, cr_round)
                    cr.prune_round_snapshots(c, review_id, latest_round=next_rnum)
                moved = c.execute(
                    """
                    UPDATE reviews
                    SET status = 'RUNNING', round = ?, plan_hash = ?,
                        context_paths_json = ?, loop_guards_snapshot_json = ?,
                        pause_reason = NULL, updated_at = ?
                    WHERE review_id = ? AND status = ? AND round = ?
                    """,
                    (
                        next_rnum, new_plan_hash, json.dumps(norm_ctx_paths), json.dumps(lg_snap),
                        now, review_id, st, cur_round,
                    ),
                )
                if moved.rowcount != 1:
                    # A parallel call moved the review while this one awaited (re-scan, waits).
                    raise OrchestratorError(
                        "INVALID_TRANSITION", f"Review '{review_id}' changed concurrently; read its status again."
                    )
                c.execute(
                    """
                    INSERT INTO review_rounds (
                        review_id, round, plan_hash, plan_text, context_files_json,
                        diff_text, change_summary, status, retry_count, rate_limit_retries, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'RUNNING', 0, 0, ?)
                    """,
                    (
                        review_id,
                        next_rnum,
                        new_plan_hash,
                        new_plan_text,
                        json.dumps(new_ctx_files),
                        diff_text,
                        change_summary,
                        now,
                    ),
                )

            target_ids = [str(m["id"]) for m in roster]
            self._start_round_task(
                loaded=loaded,
                review_id=review_id,
                round_num=next_rnum,
                target_member_ids=target_ids,
                is_retry=False,
                is_resume=False,
            )
            await self._wait_for_task(review_id, wait_s, ledger)
            return self._build_review_response(ledger, review_id)

    # ------------------------------------------------------------------
    # Tool 3: council_record_user_decisions
    # ------------------------------------------------------------------

    async def record_user_decisions(
        self,
        *,
        conversation_id: str,
        workspace_root: str,
        review_id: str,
        decisions: Sequence[Mapping[str, Any]],
        approval_verified: bool = False,
    ) -> dict[str, Any]:
        ws_real = os.path.realpath(workspace_root)
        loaded = self._load_cfg(ws_real)

        with self._open_ledger(loaded) as ledger:
            review = ledger.get_review(review_id)
            if review is None:
                raise OrchestratorError("NOT_FOUND", f"Review not found: {review_id}")
            self._assert_review_scope(review, conversation_id, ws_real)

            st = str(review["status"])
            if st == "RUNNING":
                raise OrchestratorError("ROUND_IN_PROGRESS", f"Review '{review_id}' is RUNNING.")
            if st == "FINALIZED":
                raise OrchestratorError("ALREADY_FINALIZED", f"Review '{review_id}' is FINALIZED.")
            if st == "CANCELLED":
                raise OrchestratorError("CANCELLED", f"Review '{review_id}' is CANCELLED.")
            if st == "SKIPPED":
                raise OrchestratorError("SKIPPED", f"Review '{review_id}' is SKIPPED.")
            if st != "AWAITING_USER_INPUT":
                raise OrchestratorError(
                    "NOT_AWAITING_USER",
                    f"Review '{review_id}' is in status '{st}', not AWAITING_USER_INPUT.",
                )

            cur_round = int(review["round"])
            all_findings = ledger.list_findings(review_id)
            all_by_id = {f["finding_id"]: f for f in all_findings}
            open_blockers = [f for f in all_findings if f["state"] == "open"]
            dispositions = ledger.list_dispositions(review_id)
            existing_decided = ledger.list_user_decided_finding_ids(review_id)

            # Determine all required pause-triggering findings
            _pr, required_findings = detect_pause_triggers(
                open_blockers=open_blockers,
                all_findings_by_id=all_by_id,
                dispositions=dispositions,
                user_decided_finding_ids=existing_decided,
                still_open_marked_ids={f["finding_id"] for f in open_blockers},
                round_num=cur_round,
            )
            required_ids = {str(f["finding_id"]) for f in required_findings}

            covered_ids: set[str] = set()
            for dec in decisions:
                fids = dec.get("finding_ids") or []
                if not isinstance(fids, list) or not fids:
                    raise OrchestratorError("INVALID_INPUT", "Each decision must specify non-empty finding_ids.")
                if not str(dec.get("decision") or "").strip():
                    raise OrchestratorError("INVALID_INPUT", "Each decision must specify a non-empty decision.")
                for fid in fids:
                    if str(fid) not in all_by_id:
                        raise OrchestratorError("INVALID_INPUT", f"Unknown finding_id: {fid}")
                    covered_ids.add(str(fid))

            missing = sorted(required_ids - covered_ids)
            if missing:
                raise OrchestratorError(
                    "INCOMPLETE_USER_DECISIONS",
                    f"Decisions must cover all open pause-triggering findings; missing: {missing}",
                    {"missing_finding_ids": missing},
                )

            now = time.time()
            with ledger.transaction() as c:
                for dec in decisions:
                    cur = c.execute(
                        """
                        INSERT INTO user_decisions (
                            review_id, round, question, decision, approval_verified, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            review_id,
                            cur_round,
                            str(dec.get("question") or ""),
                            str(dec.get("decision") or ""),
                            1 if approval_verified else 0,
                            now,
                        ),
                    )
                    decision_id = int(cur.lastrowid)
                    for fid in dec["finding_ids"]:
                        c.execute(
                            """
                            INSERT OR IGNORE INTO user_decision_findings (decision_id, review_id, finding_id)
                            VALUES (?, ?, ?)
                            """,
                            (decision_id, review_id, str(fid)),
                        )
                        c.execute(
                            """
                            UPDATE findings
                            SET state = 'closed', closed_by_round = ?, closed_reason = 'resolved_by_user_decision'
                            WHERE review_id = ? AND finding_id = ? AND state = 'open'
                            """,
                            (cur_round, review_id, str(fid)),
                        )

            # Re-run convergence Steps 2 -> 3 -> 5 -> 6 -> 7
            all_findings_after = ledger.list_findings(review_id)
            all_by_id_after = {f["finding_id"]: f for f in all_findings_after}
            open_after = [f for f in all_findings_after if f["state"] == "open"]
            latest_results = ledger.get_latest_member_results(review_id, cur_round)
            cur_rnd = ledger.get_round(review_id, cur_round)
            assert cur_rnd is not None
            lg_snap = json.loads(review["loop_guards_snapshot_json"] or "{}")

            pd_roster, pd_benched = self._bench_view(ledger, review)
            out = evaluate_convergence(
                mode="post_decision",
                round_num=cur_round,
                user_pauses=int(review["user_pauses"]),
                loop_guards=lg_snap,
                benched_ids=frozenset(pd_benched),
                roster_ids=pd_roster,
                latest_member_results=latest_results,
                round_retry_count=int(cur_rnd["retry_count"]),
                round_rate_limit_retries=int(cur_rnd["rate_limit_retries"]),
                open_blockers=open_after,
                all_findings_by_id=all_by_id_after,
                dispositions=dispositions,
                user_decided_finding_ids=ledger.list_user_decided_finding_ids(review_id),
                cumulative_cost_usd=self._cumulative_cost_usd(ledger, review_id),
            )
            retry_after_at = (now + out.retry_after_seconds) if out.retry_after_seconds else None
            with ledger.transaction() as c:
                c.execute(
                    """
                    UPDATE reviews
                    SET status = ?, pause_reason = NULL, partial_failure = ?, updated_at = ?
                    WHERE review_id = ?
                    """,
                    (out.status, 1 if out.partial_failure else 0, now, review_id),
                )
                if retry_after_at is not None:
                    c.execute(
                        "UPDATE review_rounds SET retry_after_at = ? WHERE review_id = ? AND round = ?",
                        (retry_after_at, review_id, cur_round),
                    )
            self._refresh_transcript(ledger, review_id, loaded.transcript_dir)
            return self._build_review_response(
                ledger,
                review_id,
                recommended_action=out.recommended_action,
                retry_after_seconds=out.retry_after_seconds,
                extra={"unverified_user_decisions_require_disclosure": not approval_verified},
            )

    # ------------------------------------------------------------------
    # Tool 4: council_finalize
    # ------------------------------------------------------------------

    async def finalize_review(
        self,
        *,
        conversation_id: str,
        workspace_root: str,
        artifact_dir: str | None = None,
        review_id: str,
        plan_path: str | None = None,
        content: str | None = None,
        dispositions: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        ws_real = os.path.realpath(workspace_root)
        loaded = self._load_cfg(ws_real)
        cfg = loaded.config

        with self._open_ledger(loaded) as ledger:
            review = ledger.get_review(review_id)
            if review is None:
                raise OrchestratorError("NOT_FOUND", f"Review not found: {review_id}")
            self._assert_review_scope(review, conversation_id, ws_real)

            st = str(review["status"])
            if st == "RUNNING":
                raise OrchestratorError("ROUND_IN_PROGRESS", f"Review '{review_id}' is RUNNING.")
            if st in ("ACTIVE", "NEEDS_RETRY", "AWAITING_USER_INPUT", "INTERRUPTED"):
                raise OrchestratorError("NOT_READY", f"Review '{review_id}' is in status '{st}' and not ready to finalize.")
            if st == "REVIEW_UNAVAILABLE":
                raise OrchestratorError("REVIEW_UNAVAILABLE", f"Review '{review_id}' is REVIEW_UNAVAILABLE.")
            if st == "CANCELLED":
                raise OrchestratorError("CANCELLED", f"Review '{review_id}' is CANCELLED.")
            if st == "SKIPPED":
                raise OrchestratorError("SKIPPED", f"Review '{review_id}' is SKIPPED.")

            cr_final: cr.CodeRound | None = None
            # Enforce file-backed vs inline lock + re-validate on disk
            if str(review["kind"]) == "code_review":
                if plan_path is not None or content is not None:
                    raise OrchestratorError(
                        "INVALID_INPUT", "A code review finalizes against its stored scope; plan_path and content are not accepted."
                    )
                last_cr = ledger.get_last_completed_round(review_id) or ledger.get_round(review_id, int(review["round"]))
                assert last_cr is not None
                cr_final = await self._prepare_code_review_followup(ledger, loaded, review, int(last_cr["round"]))
                final_text, final_hash = cr_final.plan_text, cr_final.plan_hash
            elif review.get("plan_path"):
                if content is not None:
                    raise OrchestratorError("INVALID_INPUT", "File-backed review forbids inline 'content'.")
                if plan_path is not None:
                    if os.path.realpath(
                        plan_path if os.path.isabs(plan_path) else os.path.join(ws_real, plan_path)
                    ) != str(review["canonical_plan_key"]):
                        raise OrchestratorError("PLAN_PATH_MISMATCH", "plan_path does not match locked review file.")
                _sp, final_text, final_hash, _, _ = self._load_plan_and_contexts(
                    plan_path=str(review["plan_path"]),
                    content=None,
                    context_paths=None,
                    workspace_root=ws_real,
                    artifact_dir=artifact_dir,
                    cfg=cfg,
                )
            else:
                if plan_path is not None:
                    raise OrchestratorError("INVALID_INPUT", "Inline review forbids 'plan_path'.")
                if content is None:
                    last_rnd = ledger.get_last_completed_round(review_id) or ledger.get_round(review_id, int(review["round"]))
                    assert last_rnd is not None
                    final_text = str(last_rnd["plan_text"])
                    final_hash = str(last_rnd["plan_hash"])
                else:
                    _sp, final_text, final_hash, _, _ = self._load_plan_and_contexts(
                        plan_path=None,
                        content=content,
                        context_paths=None,
                        workspace_root=ws_real,
                        artifact_dir=artifact_dir,
                        cfg=cfg,
                    )

            # Validate ALL dispositions upfront before any DB writes (atomic, info-only on finalize)
            all_f = {f["finding_id"]: f for f in ledger.list_findings(review_id)}
            valid_info_disps, ignored_disps = self._validate_dispositions(
                dispositions, all_f, info_only=True
            )
            cur_round = int(review["round"])
            extra_out = {"ignored_dispositions": ignored_disps} if ignored_disps else None

            if st == "FINALIZED":
                if final_hash == str(review.get("finalized_plan_hash") or review["plan_hash"]):
                    if valid_info_disps:
                        with ledger.transaction() as c:
                            for fid, dst, reason in valid_info_disps:
                                c.execute(
                                    """
                                    INSERT INTO dispositions (review_id, round, finding_id, status, reason)
                                    VALUES (?, ?, ?, ?, ?)
                                    ON CONFLICT(review_id, round, finding_id) DO UPDATE SET
                                        status = excluded.status,
                                        reason = excluded.reason
                                    """,
                                    (review_id, cur_round, fid, dst, reason),
                                )
                        self._refresh_transcript(ledger, review_id, loaded.transcript_dir)
                    return self._build_review_response(ledger, review_id, extra=extra_out)
                raise OrchestratorError(
                    "SUBMIT_NEW_REVIEW",
                    "Plan has changed after finalization; call council_submit_review for a new review.",
                )

            # Must be CONVERGED, DIMINISHING_RETURNS, or MAX_ROUNDS_REACHED
            last_comp = ledger.get_last_completed_round(review_id) or ledger.get_round(review_id, cur_round)
            assert last_comp is not None
            lg_snap = json.loads(review["loop_guards_snapshot_json"] or "{}")
            changed, budget, unreviewed_files = await self._change_budget(
                ledger, review, last_comp, final_text, cr_final, lg_snap
            )
            max_rounds = int(lg_snap.get("max_rounds", DEFAULT_MAX_ROUNDS))
            cost_capped = self._is_cost_capped(ledger, review)
            if unreviewed_files:
                extra_out = {**(extra_out or {}), "unreviewed_changed_files": unreviewed_files}

            unreviewed_delta = 0
            if st in ("CONVERGED", "DIMINISHING_RETURNS"):
                if changed > budget:
                    if cur_round < max_rounds and not cost_capped:
                        raise OrchestratorError(
                            "USE_NEXT_ROUND",
                            f"Changes ({changed} lines) exceed finalize budget ({budget} lines) and "
                            f"round {cur_round} < max_rounds {max_rounds}; call council_next_round.",
                            {"changed_lines": changed, "budget_lines": budget},
                        )
                    unreviewed_delta = changed
            elif st == "MAX_ROUNDS_REACHED":
                unreviewed_delta = changed

            now = time.time()
            with ledger.transaction() as c:
                for fid, dst, reason in valid_info_disps:
                    c.execute(
                        """
                        INSERT INTO dispositions (review_id, round, finding_id, status, reason)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(review_id, round, finding_id) DO UPDATE SET
                            status = excluded.status,
                            reason = excluded.reason
                        """,
                        (review_id, cur_round, fid, dst, reason),
                    )
                c.execute(
                    """
                    UPDATE reviews
                    SET status = 'FINALIZED', finalized_from_status = ?,
                        finalized_plan_hash = ?, unreviewed_delta_lines = ?, updated_at = ?
                    WHERE review_id = ? AND status = ? AND round = ?
                    """,
                    (st, final_hash, unreviewed_delta, now, review_id, st, cur_round),
                )
                if c.execute("SELECT changes()").fetchone()[0] != 1:
                    raise OrchestratorError(
                        "INVALID_TRANSITION", f"Review '{review_id}' changed concurrently; read its status again."
                    )
                if cr_final is not None:
                    # Retention: a finalized review keeps only its latest round's snapshot.
                    cr.prune_round_snapshots(c, review_id, latest_round=cur_round, terminal=True)
                if review.get("plan_path"):
                    c.execute(
                        """
                        UPDATE conversation_plans
                        SET last_seen_hash = ?, active_review_id = ?, updated_at = ?
                        WHERE conversation_id = ? AND canonical_plan_key = ?
                        """,
                        (final_hash, review_id, now, review["conversation_id"], review["canonical_plan_key"]),
                    )
            self._refresh_transcript(ledger, review_id, loaded.transcript_dir)
            return self._build_review_response(
                ledger, review_id, recommended_action="FINALIZED", extra=extra_out
            )

    # ------------------------------------------------------------------
    # Tool 5: council_cancel
    # ------------------------------------------------------------------

    async def cancel_review(
        self,
        *,
        conversation_id: str,
        workspace_root: str,
        review_id: str,
    ) -> dict[str, Any]:
        ws_real = os.path.realpath(workspace_root)
        loaded = self._load_cfg(ws_real)

        with self._open_ledger(loaded) as ledger:
            review = ledger.get_review(review_id)
            if review is None:
                raise OrchestratorError("NOT_FOUND", f"Review not found: {review_id}")
            self._assert_review_scope(review, conversation_id, ws_real)

            st = str(review["status"])
            if st == "CANCELLED":
                return self._build_review_response(ledger, review_id)
            if st == "FINALIZED":
                raise OrchestratorError("ALREADY_FINALIZED", f"Review '{review_id}' is FINALIZED.")
            if st == "SKIPPED":
                raise OrchestratorError("SKIPPED", f"Review '{review_id}' is SKIPPED.")
            if st in ("CONVERGED", "DIMINISHING_RETURNS", "MAX_ROUNDS_REACHED"):
                raise OrchestratorError("ALREADY_TERMINAL", f"Review '{review_id}' is {st}.")

            now = time.time()
            with ledger.transaction() as c:
                c.execute(
                    "UPDATE review_rounds SET status = 'INTERRUPTED' WHERE review_id = ? AND status = 'RUNNING'",
                    (review_id,),
                )
                c.execute(
                    "UPDATE round_member_results SET status = 'INTERRUPTED', error_text = COALESCE(error_text, ?) "
                    "WHERE review_id = ? AND status = 'RUNNING'",
                    ("Review cancelled", review_id),
                )
                c.execute(
                    "UPDATE reviews SET status = 'CANCELLED', updated_at = ? WHERE review_id = ?",
                    (now, review_id),
                )
                if str(review["kind"]) == "code_review":
                    cr.prune_round_snapshots(c, review_id, latest_round=int(review["round"]), terminal=True)
            # Commit the terminal status first, then kill off the loop: no resume can slip in
            # while the kills wait their grace period (the unwinding round never overrides it).
            killed_task = await self._kill_review_jobs(ledger, review_id)
            await self._await_killed_task(killed_task)
            self._refresh_transcript(ledger, review_id, loaded.transcript_dir)
            return self._build_review_response(ledger, review_id, recommended_action="CANCELLED")

    async def _kill_review_jobs(self, ledger: Ledger, review_id: str) -> asyncio.Task[None] | None:
        """Cancel the local round task and kill every recorded reviewer of the review.

        Returns the cancelled local task (if any) so the caller can await its kill path.
        Rows of rounds running in another server are removed too, which makes that server's
        spawn claim fail ("gone"), so it never starts a reviewer for this review."""
        task = self._active_tasks.pop(review_id, None)
        if task is not None and not task.done():
            task.cancel()
        now = time.time()
        for job in ledger.list_running_jobs(review_id=review_id):
            if int(job["pid"]) > 0:
                log_reviewer_event(
                    "kill", reason="review cancelled or skipped", review_id=review_id,
                    round=int(job["round"]), member_id=str(job["member_id"]), pid=int(job["pid"]),
                )
            # Off the event loop: a kill may wait REVIEWER_KILL_GRACE_S (plan §2.8).
            await asyncio.to_thread(
                safe_killpg,
                int(job["pid"]),
                int(job["pgid"]),
                str(job["proc_start_time"]),
                grace_s=REVIEWER_KILL_GRACE_S,
                orphan_group_ok=self._row_is_recent(job, now, DEFAULT_MEMBER_TIMEOUT_S),
            )
            with ledger.transaction() as c:
                c.execute(
                    "DELETE FROM running_jobs WHERE review_id = ? AND round = ? AND member_id = ?",
                    (job["review_id"], int(job["round"]), job["member_id"]),
                )
        return task

    # ------------------------------------------------------------------
    # Tool 6: council_skip
    # ------------------------------------------------------------------

    async def skip_review(
        self,
        *,
        conversation_id: str,
        workspace_root: str,
        artifact_dir: str | None = None,
        reason: str,
        review_id: str | None = None,
        plan_path: str | None = None,
        approval_verified: bool = False,
    ) -> dict[str, Any]:
        if not reason or not reason.strip():
            raise OrchestratorError("INVALID_INPUT", "council_skip requires a non-empty reason.")
        ws_real = os.path.realpath(workspace_root)
        loaded = self._load_cfg(ws_real)
        cfg = loaded.config
        now = time.time()

        with self._open_ledger(loaded) as ledger:
            if review_id is not None:
                review = ledger.get_review(review_id)
                if review is None:
                    raise OrchestratorError("NOT_FOUND", f"Review not found: {review_id}")
                self._assert_review_scope(review, conversation_id, ws_real)
                st = str(review["status"])
                if st == "SKIPPED":
                    return self._build_review_response(ledger, review_id)
                if st == "FINALIZED":
                    # Allowed ONLY if plan changed on disk!
                    live_hash = None
                    if review.get("plan_path") and os.path.isfile(str(review["plan_path"])):
                        live_hash = _sha256_text(Path(str(review["plan_path"])).read_text(encoding="utf-8", errors="replace"))
                    fhash = str(review.get("finalized_plan_hash") or review["plan_hash"])
                    if live_hash is None or live_hash == fhash:
                        raise OrchestratorError(
                            "ALREADY_FINALIZED",
                            "Review is FINALIZED and plan is unchanged on disk.",
                        )
                    ledger.record_conversation_skip(
                        conversation_id,
                        str(review["canonical_plan_key"]),
                        reason.strip(),
                        plan_hash=live_hash,
                        approval_verified=approval_verified,
                        workspace_root=ws_real,
                        now=now,
                    )
                    return {
                        "ok": True,
                        "status": "SKIPPED",
                        "canonical_plan_key": review["canonical_plan_key"],
                        "plan_hash": live_hash,
                        "approval_verified": approval_verified,
                        "reason": reason.strip(),
                    }

                live_hash = str(review["plan_hash"])
                if review.get("plan_path") and os.path.isfile(str(review["plan_path"])):
                    live_hash = _sha256_text(Path(str(review["plan_path"])).read_text(encoding="utf-8", errors="replace"))
                with ledger.transaction() as c:
                    c.execute(
                        "UPDATE review_rounds SET status = 'INTERRUPTED' WHERE review_id = ? AND status = 'RUNNING'",
                        (review_id,),
                    )
                    c.execute(
                        "UPDATE round_member_results SET status = 'INTERRUPTED', error_text = COALESCE(error_text, ?) "
                        "WHERE review_id = ? AND status = 'RUNNING'",
                        ("Review skipped", review_id),
                    )
                    c.execute(
                        "UPDATE reviews SET status = 'SKIPPED', skip_reason = ?, plan_hash = ?, updated_at = ? WHERE review_id = ?",
                        (reason.strip(), live_hash, now, review_id),
                    )
                    if str(review["kind"]) == "code_review":
                        cr.prune_round_snapshots(c, review_id, latest_round=int(review["round"]), terminal=True)
                # Commit SKIPPED first, then kill off the loop: no resume can slip in while
                # the kills wait their grace period.
                killed_task = await self._kill_review_jobs(ledger, review_id)
                await self._await_killed_task(killed_task)
                ledger.record_conversation_skip(
                    conversation_id,
                    str(review["canonical_plan_key"]),
                    reason.strip(),
                    plan_hash=live_hash,
                    approval_verified=approval_verified,
                    workspace_root=ws_real,
                    now=now,
                )
                self._refresh_transcript(ledger, review_id, loaded.transcript_dir)
                return self._build_review_response(
                    ledger,
                    review_id,
                    recommended_action="SKIPPED",
                    extra={"approval_verified": approval_verified},
                )

            # No review_id: skip specific plan_path or conversation-wide '*'
            if plan_path is not None:
                try:
                    vp = validate_plan_path(plan_path, ws_real, artifact_dir, cfg)
                except PathValidationError as exc:
                    raise OrchestratorError(exc.code, exc.message)
                live_hash = _sha256_text(Path(vp.real_path).read_text(encoding="utf-8", errors="replace"))
                key = vp.real_path
            else:
                key = "*"
                live_hash = None

            ledger.record_conversation_skip(
                conversation_id,
                key,
                reason.strip(),
                plan_hash=live_hash,
                approval_verified=approval_verified,
                workspace_root=ws_real,
                now=now,
            )
            return {
                "ok": True,
                "status": "SKIPPED",
                "canonical_plan_key": key,
                "plan_hash": live_hash,
                "approval_verified": approval_verified,
                "reason": reason.strip(),
            }

    # ------------------------------------------------------------------
    # Tool 7: council_status
    # ------------------------------------------------------------------

    async def get_status(
        self,
        *,
        conversation_id: str,
        workspace_root: str,
        review_id: str | None = None,
        wait_seconds: float | None = None,
    ) -> dict[str, Any]:
        ws_real = os.path.realpath(workspace_root)
        loaded = self._load_cfg(ws_real)
        max_wait = float(loaded.config["loop_guards"]["max_wait_seconds"])
        wait_s = self._clamp_wait(wait_seconds, 0.0, max_wait)

        with self._open_ledger(loaded) as ledger:
            await self._sweep_off_loop(ledger)
            if review_id is not None:
                review = ledger.get_review(review_id)
                if review is None:
                    raise OrchestratorError("NOT_FOUND", f"Review not found: {review_id}")
                self._assert_review_scope(review, conversation_id, ws_real)
            else:
                review = ledger.get_latest_review_for_conversation(conversation_id)
                if review is None:
                    return {
                        "ok": True,
                        "status": "NONE",
                        "message": "No High Council reviews found for this conversation.",
                    }
            rid = str(review["review_id"])
            if review["status"] == "RUNNING" and wait_s > 0:
                await self._wait_for_task(rid, wait_s, ledger)
                await self._sweep_off_loop(ledger)
            return self._build_review_response(ledger, rid)

    # ------------------------------------------------------------------
    # Tool 8: council_roster
    # ------------------------------------------------------------------

    async def get_roster(self, *, workspace_root: str) -> dict[str, Any]:
        ws_real = os.path.realpath(workspace_root)
        loaded = self._load_cfg(ws_real)
        cfg = loaded.config
        members_out = []
        with self._open_ledger(loaded) as ledger:
            for m in cfg["members"]:
                backend = str(m["backend"])
                prov = self._get_provider(backend)
                canary_status = "unknown"
                cli_version = None
                if prov is not None:
                    ckey, cver, breal = prov.canary_cache_info(ws_real, cfg)
                    cli_version = cver or None
                    if not breal:
                        canary_status = "binary_missing"
                    else:
                        rec = ledger.get_canary_state(ckey)
                        if rec is None:
                            canary_status = "unverified"
                        else:
                            canary_status = "passed" if int(rec["passed"]) == 1 else "failed"
                members_out.append(
                    {
                        "id": m["id"],
                        "short_id": m["short_id"],
                        "display_name": m.get("display_name", m["id"]),
                        "vendor": m.get("vendor"),
                        "family": m.get("family"),
                        "backend": backend,
                        "enabled": bool(m.get("enabled", True)) and m["id"] not in loaded.repo_disabled_members,
                        "default_effort": m.get("default_effort"),
                        "plan_effort": m.get("plan_effort"),
                        "default_model": resolve_member_model(m, m.get("default_effort")),
                        "plan_model": resolve_member_model(m, m.get("plan_effort")),
                        "cli_version": cli_version,
                        "canary_status": canary_status,
                    }
                )
        return {
            "ok": True,
            "members": members_out,
            "self_exclusion": cfg["self_exclusion"],
            "enforcement_mode": cfg["interception"]["enforcement_mode"],
            "canary_policy": cfg["provider_env"]["canary_policy"],
            "repo_overlay": loaded.repo_overlay_status,
            "warnings": loaded.warnings,
        }
