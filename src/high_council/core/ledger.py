"""SQLite WAL ledger with 0600 pre-creation, auto-upsert conversations, CAS & TTL pruning.

100% Python stdlib, >=3.9 compatible.
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from high_council.core.schema import (
    ACTIVE_REVIEW_STATUSES,
    check_sqlite_version,
    migrate_connection,
)


def _secure_precreate_db(db_path: str) -> None:
    """Create the ledger directory (0700) and database file (0600) if they do not exist yet.

    NEVER open a descriptor for a database file or sidecar that may already be open in this
    process. POSIX advisory locks belong to the (process, file) pair, so closing ANY descriptor
    for the file drops every lock SQLite holds on it. Another process then believes it is the
    last user, deletes the live `-wal` / `-shm` files when it closes, and every new connection
    here fails with "disk I/O error". So the database file is opened only when this call creates
    it (O_EXCL: no connection can exist yet), and existing files are only chmod-ed by path.
    SQLite creates the sidecars with the database file's own mode, so they start out 0600.
    """
    path = Path(db_path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(str(path.parent), 0o700)
    except OSError:
        pass
    try:
        fd = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    for suffix in ("", "-wal", "-shm"):
        try:
            os.chmod(db_path + suffix, 0o600)
        except OSError:
            pass


def open_ledger_connection(db_path: str, *, busy_timeout_ms: int = 5000) -> sqlite3.Connection:
    """Open and migrate a WAL-mode SQLite connection with foreign_keys=ON."""
    check_sqlite_version()
    _secure_precreate_db(db_path)
    # isolation_level=None gives explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK control
    conn = sqlite3.connect(db_path, timeout=max(1.0, busy_timeout_ms / 1000.0), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA foreign_keys = ON")
    # Only switch journal_mode when not already WAL (avoids unnecessary write lock on every open)
    jm_row = conn.execute("PRAGMA journal_mode").fetchone()
    if not jm_row or str(jm_row[0]).lower() != "wal":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    # Ensure WAL/SHM sidecars created by journal_mode=WAL are also 0600 (chmod by path only!)
    for suffix in ("-wal", "-shm"):
        sidecar = db_path + suffix
        try:
            st = os.stat(sidecar)
            if (st.st_mode & 0o777) != 0o600:
                os.chmod(sidecar, 0o600)
        except OSError:
            pass
    migrate_connection(conn)
    return conn


class Ledger:
    """Thin, explicit-transaction SQLite WAL ledger for hooks and MCP server."""

    def __init__(self, db_path: str, *, busy_timeout_ms: int = 5000) -> None:
        self.db_path = os.path.expanduser(db_path)
        self.busy_timeout_ms = busy_timeout_ms
        self._conn = open_ledger_connection(self.db_path, busy_timeout_ms=busy_timeout_ms)

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if self._conn.in_transaction:
            yield self._conn
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except Exception:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    # ------------------------------------------------------------------
    # Conversations (auto-upserted before every child insert!)
    # ------------------------------------------------------------------

    def upsert_conversation(
        self,
        conversation_id: str,
        *,
        root_conversation_id: str | None = None,
        harness: str | None = None,
        workspace_root: str | None = None,
        active_model: str | None = None,
        last_prompt_id: str | None = None,
        now: float | None = None,
    ) -> None:
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            c.execute(
                """
                INSERT INTO conversations (
                    conversation_id, root_conversation_id, harness,
                    workspace_root, active_model, last_prompt_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    root_conversation_id = COALESCE(excluded.root_conversation_id, conversations.root_conversation_id),
                    harness = COALESCE(excluded.harness, conversations.harness),
                    workspace_root = COALESCE(excluded.workspace_root, conversations.workspace_root),
                    active_model = COALESCE(excluded.active_model, conversations.active_model),
                    last_prompt_id = COALESCE(excluded.last_prompt_id, conversations.last_prompt_id),
                    updated_at = excluded.updated_at
                """,
                (
                    conversation_id,
                    root_conversation_id,
                    harness,
                    workspace_root,
                    active_model,
                    last_prompt_id,
                    ts,
                ),
            )

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)
        ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Multi-plan tracking (`conversation_plans`) & nudges
    # ------------------------------------------------------------------

    def upsert_conversation_plan(
        self,
        conversation_id: str,
        canonical_plan_key: str,
        plan_path: str,
        last_seen_hash: str,
        *,
        workspace_root: str | None = None,
        harness: str | None = None,
        active_review_id: str | None = None,
        increment_epoch: bool = False,
        pending_nudge: str | None = None,
        pending_user_markdown: str | None = None,
        now: float | None = None,
    ) -> int:
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            self.upsert_conversation(
                conversation_id, workspace_root=workspace_root, harness=harness, now=ts
            )
            existing = c.execute(
                """
                SELECT review_epoch, active_review_id, pending_nudge, pending_user_markdown
                FROM conversation_plans
                WHERE conversation_id = ? AND canonical_plan_key = ?
                """,
                (conversation_id, canonical_plan_key),
            ).fetchone()
            if existing is None:
                epoch = 1 if increment_epoch else 0
                c.execute(
                    """
                    INSERT INTO conversation_plans (
                        conversation_id, canonical_plan_key, plan_path, last_seen_hash,
                        active_review_id, review_epoch, pending_nudge, pending_user_markdown, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        conversation_id,
                        canonical_plan_key,
                        plan_path,
                        last_seen_hash,
                        active_review_id,
                        epoch,
                        pending_nudge,
                        pending_user_markdown,
                        ts,
                    ),
                )
                return epoch
            epoch = int(existing["review_epoch"]) + (1 if increment_epoch else 0)
            new_review_id = (
                active_review_id if active_review_id is not None else existing["active_review_id"]
            )
            new_nudge = pending_nudge if pending_nudge is not None else existing["pending_nudge"]
            new_md = (
                pending_user_markdown
                if pending_user_markdown is not None
                else existing["pending_user_markdown"]
            )
            c.execute(
                """
                UPDATE conversation_plans
                SET plan_path = ?, last_seen_hash = ?, active_review_id = ?,
                    review_epoch = ?, pending_nudge = ?, pending_user_markdown = ?, updated_at = ?
                WHERE conversation_id = ? AND canonical_plan_key = ?
                """,
                (
                    plan_path,
                    last_seen_hash,
                    new_review_id,
                    epoch,
                    new_nudge,
                    new_md,
                    ts,
                    conversation_id,
                    canonical_plan_key,
                ),
            )
            return epoch

    def list_conversation_plans(self, conversation_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM conversation_plans WHERE conversation_id = ? ORDER BY updated_at DESC",
            (conversation_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def consume_pending_plan_notices(self, conversation_id: str) -> list[dict[str, Any]]:
        """Atomically fetch and clear pending_nudge / pending_user_markdown for PostInvocation."""
        with self.transaction() as c:
            rows = c.execute(
                """
                SELECT canonical_plan_key, plan_path, review_epoch, pending_nudge, pending_user_markdown
                FROM conversation_plans
                WHERE conversation_id = ?
                  AND (pending_nudge IS NOT NULL OR pending_user_markdown IS NOT NULL)
                ORDER BY updated_at ASC
                """,
                (conversation_id,),
            ).fetchall()
            if rows:
                c.execute(
                    """
                    UPDATE conversation_plans
                    SET pending_nudge = NULL, pending_user_markdown = NULL
                    WHERE conversation_id = ?
                    """,
                    (conversation_id,),
                )
            return [dict(r) for r in rows]

    def record_nudge_once(
        self,
        conversation_id: str,
        canonical_plan_key: str,
        review_epoch: int,
        scope: str,
        *,
        now: float | None = None,
    ) -> bool:
        """Insert a nudge record; returns True iff this (conv, plan, epoch, scope) was NOT yet nudged."""
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            self.upsert_conversation(conversation_id, now=ts)
            cur = c.execute(
                """
                INSERT OR IGNORE INTO conversation_nudges (
                    conversation_id, canonical_plan_key, review_epoch, scope, nudged_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (conversation_id, canonical_plan_key, int(review_epoch), scope, ts),
            )
            return cur.rowcount == 1

    # ------------------------------------------------------------------
    # Conversation skips (`conversation_skips`)
    # ------------------------------------------------------------------

    def record_conversation_skip(
        self,
        conversation_id: str,
        canonical_plan_key: str,
        reason: str,
        *,
        plan_hash: str | None = None,
        approval_verified: bool = False,
        workspace_root: str | None = None,
        now: float | None = None,
    ) -> None:
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            self.upsert_conversation(conversation_id, workspace_root=workspace_root, now=ts)
            c.execute(
                """
                INSERT INTO conversation_skips (
                    conversation_id, canonical_plan_key, reason, plan_hash, approval_verified, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id, canonical_plan_key) DO UPDATE SET
                    reason = excluded.reason,
                    plan_hash = excluded.plan_hash,
                    approval_verified = excluded.approval_verified,
                    created_at = excluded.created_at
                """,
                (
                    conversation_id,
                    canonical_plan_key,
                    reason,
                    plan_hash,
                    1 if approval_verified else 0,
                    ts,
                ),
            )

    def get_conversation_skip(
        self, conversation_id: str, canonical_plan_key: str
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT * FROM conversation_skips
            WHERE conversation_id = ? AND canonical_plan_key IN (?, '*')
            ORDER BY CASE WHEN canonical_plan_key = ? THEN 0 ELSE 1 END
            LIMIT 1
            """,
            (conversation_id, canonical_plan_key, canonical_plan_key),
        ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Hook-to-MCP correlation (`tool_calls_context`)
    # ------------------------------------------------------------------

    def put_tool_call_context(
        self,
        tool_use_id: str,
        *,
        conversation_id: str | None,
        root_conversation_id: str | None = None,
        harness: str | None = None,
        workspace_root: str | None = None,
        requesting_model: str | None = None,
        artifact_dir: str | None = None,
        hook_prompt_requested: bool = False,
        permission_mode: str | None = None,
        now: float | None = None,
    ) -> None:
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            c.execute(
                """
                INSERT INTO tool_calls_context (
                    tool_use_id, conversation_id, root_conversation_id, harness,
                    workspace_root, requesting_model, artifact_dir,
                    hook_prompt_requested, permission_mode, consumed_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                ON CONFLICT(tool_use_id) DO UPDATE SET
                    conversation_id = excluded.conversation_id,
                    root_conversation_id = excluded.root_conversation_id,
                    harness = excluded.harness,
                    workspace_root = excluded.workspace_root,
                    requesting_model = excluded.requesting_model,
                    artifact_dir = excluded.artifact_dir,
                    hook_prompt_requested = excluded.hook_prompt_requested,
                    permission_mode = excluded.permission_mode,
                    consumed_at = NULL,
                    created_at = excluded.created_at
                """,
                (
                    tool_use_id,
                    conversation_id,
                    root_conversation_id,
                    harness,
                    workspace_root,
                    requesting_model,
                    artifact_dir,
                    1 if hook_prompt_requested else 0,
                    permission_mode,
                    ts,
                ),
            )

    def consume_tool_call_context(
        self,
        tool_use_id: str,
        *,
        normal_ttl_seconds: float = 300.0,
        gated_ttl_seconds: float = 1800.0,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically consume a single-use correlation row inside BEGIN IMMEDIATE."""
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            row = c.execute(
                "SELECT * FROM tool_calls_context WHERE tool_use_id = ?", (tool_use_id,)
            ).fetchone()
            if row is None:
                return None
            if row["consumed_at"] is not None:
                return None
            ttl = gated_ttl_seconds if int(row["hook_prompt_requested"]) == 1 else normal_ttl_seconds
            if ts - float(row["created_at"]) > ttl:
                return None
            cur = c.execute(
                """
                UPDATE tool_calls_context
                SET consumed_at = ?
                WHERE tool_use_id = ? AND consumed_at IS NULL
                """,
                (ts, tool_use_id),
            )
            if cur.rowcount != 1:
                return None
            return dict(row)

    # ------------------------------------------------------------------
    # Edits tracking (M3 blast radius)
    # ------------------------------------------------------------------

    def record_conversation_edit(
        self,
        conversation_id: str,
        prompt_id: str,
        file_path: str,
        *,
        workspace_root: str | None = None,
        now: float | None = None,
    ) -> int:
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            self.upsert_conversation(
                conversation_id,
                workspace_root=workspace_root,
                last_prompt_id=prompt_id,
                now=ts,
            )
            c.execute(
                """
                INSERT OR IGNORE INTO conversation_edits (
                    conversation_id, prompt_id, file_path, first_seen_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (conversation_id, prompt_id, file_path, ts),
            )
            row = c.execute(
                """
                SELECT COUNT(*) AS cnt FROM conversation_edits
                WHERE conversation_id = ? AND prompt_id = ?
                """,
                (conversation_id, prompt_id),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    # ------------------------------------------------------------------
    # Reviews, rounds, member results, findings, dispositions, user decisions
    # ------------------------------------------------------------------

    def get_active_review_for_key(
        self, conversation_id: str, canonical_plan_key: str
    ) -> dict[str, Any] | None:
        placeholders = ",".join("?" for _ in ACTIVE_REVIEW_STATUSES)
        row = self._conn.execute(
            f"""
            SELECT * FROM reviews
            WHERE conversation_id = ? AND canonical_plan_key = ?
              AND status IN ({placeholders})
            LIMIT 1
            """,
            (conversation_id, canonical_plan_key, *ACTIVE_REVIEW_STATUSES),
        ).fetchone()
        return dict(row) if row else None

    def get_latest_review_for_key(
        self, conversation_id: str, canonical_plan_key: str
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT * FROM reviews
            WHERE conversation_id = ? AND canonical_plan_key = ?
            ORDER BY updated_at DESC, created_at DESC
            LIMIT 1
            """,
            (conversation_id, canonical_plan_key),
        ).fetchone()
        return dict(row) if row else None

    def get_review(self, review_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (review_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_latest_review_for_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT * FROM reviews
            WHERE conversation_id = ?
            ORDER BY updated_at DESC, created_at DESC
            LIMIT 1
            """,
            (conversation_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_round(self, review_id: str, round_num: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM review_rounds WHERE review_id = ? AND round = ?",
            (review_id, int(round_num)),
        ).fetchone()
        return dict(row) if row else None

    def get_last_completed_round(self, review_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT * FROM review_rounds
            WHERE review_id = ? AND status = 'COMPLETED'
            ORDER BY round DESC
            LIMIT 1
            """,
            (review_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_latest_member_results(self, review_id: str, round_num: int) -> list[dict[str, Any]]:
        """Always evaluate only MAX(attempt) per (review_id, round, member_id)."""
        rows = self._conn.execute(
            """
            SELECT r.*
            FROM round_member_results r
            INNER JOIN (
                SELECT member_id, MAX(attempt) AS max_attempt
                FROM round_member_results
                WHERE review_id = ? AND round = ?
                GROUP BY member_id
            ) latest
              ON r.member_id = latest.member_id AND r.attempt = latest.max_attempt
            WHERE r.review_id = ? AND r.round = ?
            ORDER BY r.member_id ASC
            """,
            (review_id, int(round_num), review_id, int(round_num)),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_next_member_attempt(self, review_id: str, round_num: int, member_id: str) -> int:
        row = self._conn.execute(
            """
            SELECT COALESCE(MAX(attempt), 0) + 1 AS next_attempt
            FROM round_member_results
            WHERE review_id = ? AND round = ? AND member_id = ?
            """,
            (review_id, int(round_num), member_id),
        ).fetchone()
        return int(row["next_attempt"]) if row else 1

    def has_full_review_completed(self, review_id: str, member_id: str) -> bool:
        row = self._conn.execute(
            """
            SELECT 1 FROM round_member_results
            WHERE review_id = ? AND member_id = ? AND status = 'OK'
            LIMIT 1
            """,
            (review_id, member_id),
        ).fetchone()
        return row is not None

    def list_findings(
        self, review_id: str, *, states: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        if states:
            placeholders = ",".join("?" for _ in states)
            rows = self._conn.execute(
                f"SELECT * FROM findings WHERE review_id = ? AND state IN ({placeholders}) ORDER BY round ASC, finding_id ASC",
                (review_id, *states),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM findings WHERE review_id = ? ORDER BY round ASC, finding_id ASC",
                (review_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_dispositions(self, review_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM dispositions WHERE review_id = ? ORDER BY round ASC, finding_id ASC",
            (review_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_user_decided_finding_ids(self, review_id: str) -> set[str]:
        rows = self._conn.execute(
            "SELECT finding_id FROM user_decision_findings WHERE review_id = ?",
            (review_id,),
        ).fetchall()
        return {str(r["finding_id"]) for r in rows}

    def list_user_decisions(self, review_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM user_decisions WHERE review_id = ? ORDER BY id ASC",
            (review_id,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            fids = self._conn.execute(
                "SELECT finding_id FROM user_decision_findings WHERE decision_id = ?",
                (d["id"],),
            ).fetchall()
            d["finding_ids"] = [str(x["finding_id"]) for x in fids]
            out.append(d)
        return out

    # ------------------------------------------------------------------
    # Running jobs & CAS ownership
    # ------------------------------------------------------------------

    def register_running_job(
        self,
        *,
        review_id: str,
        round_num: int,
        member_id: str,
        owner_instance_id: str,
        owner_pid: int,
        owner_proc_start_time: str,
        pid: int,
        pgid: int,
        proc_start_time: str,
        now: float | None = None,
    ) -> None:
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            c.execute(
                """
                INSERT INTO running_jobs (
                    review_id, round, member_id, owner_instance_id,
                    owner_pid, owner_proc_start_time, pid, pgid, proc_start_time,
                    started_at, heartbeat_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(review_id, round, member_id) DO UPDATE SET
                    owner_instance_id = excluded.owner_instance_id,
                    owner_pid = excluded.owner_pid,
                    owner_proc_start_time = excluded.owner_proc_start_time,
                    pid = excluded.pid,
                    pgid = excluded.pgid,
                    proc_start_time = excluded.proc_start_time,
                    started_at = excluded.started_at,
                    heartbeat_at = excluded.heartbeat_at
                """,
                (
                    review_id,
                    int(round_num),
                    member_id,
                    owner_instance_id,
                    int(owner_pid),
                    owner_proc_start_time,
                    int(pid),
                    int(pgid),
                    proc_start_time,
                    ts,
                    ts,
                ),
            )

    def heartbeat_running_job(
        self,
        review_id: str,
        round_num: int,
        member_id: str,
        owner_instance_id: str,
        *,
        now: float | None = None,
    ) -> bool:
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            cur = c.execute(
                """
                UPDATE running_jobs
                SET heartbeat_at = ?
                WHERE review_id = ? AND round = ? AND member_id = ? AND owner_instance_id = ?
                """,
                (ts, review_id, int(round_num), member_id, owner_instance_id),
            )
            return cur.rowcount == 1

    def delete_running_job(
        self,
        review_id: str,
        round_num: int,
        member_id: str,
        owner_instance_id: str,
    ) -> bool:
        with self.transaction() as c:
            cur = c.execute(
                """
                DELETE FROM running_jobs
                WHERE review_id = ? AND round = ? AND member_id = ? AND owner_instance_id = ?
                """,
                (review_id, int(round_num), member_id, owner_instance_id),
            )
            return cur.rowcount == 1

    def release_running_job_process(
        self,
        review_id: str,
        round_num: int,
        member_id: str,
        owner_instance_id: str,
        *,
        now: float | None = None,
    ) -> bool:
        """Reviewer process exited: keep the row as an owner placeholder (pid=0) until the round ends."""
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            cur = c.execute(
                """
                UPDATE running_jobs
                SET pid = 0, pgid = 0, proc_start_time = '', heartbeat_at = ?
                WHERE review_id = ? AND round = ? AND member_id = ? AND owner_instance_id = ?
                """,
                (ts, review_id, int(round_num), member_id, owner_instance_id),
            )
            return cur.rowcount == 1

    def delete_round_running_jobs(
        self,
        review_id: str,
        round_num: int,
        owner_instance_id: str,
    ) -> int:
        with self.transaction() as c:
            cur = c.execute(
                """
                DELETE FROM running_jobs
                WHERE review_id = ? AND round = ? AND owner_instance_id = ?
                """,
                (review_id, int(round_num), owner_instance_id),
            )
            return int(cur.rowcount or 0)

    def list_stale_running_reviews(self, *, updated_before: float) -> list[dict[str, Any]]:
        """RUNNING reviews untouched since `updated_before` that no server claims in running_jobs."""
        rows = self._conn.execute(
            """
            SELECT * FROM reviews r
            WHERE r.status = 'RUNNING' AND r.updated_at < ?
              AND NOT EXISTS (SELECT 1 FROM running_jobs j WHERE j.review_id = r.review_id)
            ORDER BY r.updated_at ASC
            """,
            (float(updated_before),),
        ).fetchall()
        return [dict(r) for r in rows]

    def claim_running_job_for_reap(
        self,
        *,
        review_id: str,
        round_num: int,
        member_id: str,
        expected_owner_instance_id: str,
        reaper_instance_id: str,
        reaper_pid: int,
        reaper_proc_start_time: str,
        now: float | None = None,
    ) -> bool:
        """Atomic CAS takeover of a reapable job by a non-owner reaper."""
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            cur = c.execute(
                """
                UPDATE running_jobs
                SET owner_instance_id = ?, owner_pid = ?, owner_proc_start_time = ?, heartbeat_at = ?
                WHERE review_id = ? AND round = ? AND member_id = ? AND owner_instance_id = ?
                """,
                (
                    reaper_instance_id,
                    int(reaper_pid),
                    reaper_proc_start_time,
                    ts,
                    review_id,
                    int(round_num),
                    member_id,
                    expected_owner_instance_id,
                ),
            )
            return cur.rowcount == 1

    def list_running_jobs(
        self,
        *,
        review_id: str | None = None,
        owner_instance_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if review_id is not None:
            clauses.append("review_id = ?")
            params.append(review_id)
        if owner_instance_id is not None:
            clauses.append("owner_instance_id = ?")
            params.append(owner_instance_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"SELECT * FROM running_jobs {where} ORDER BY started_at ASC", params
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Canary state (`canary_state`)
    # ------------------------------------------------------------------

    def get_canary_state(self, cache_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM canary_state WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        return dict(row) if row else None

    def record_canary_pass(self, cache_key: str, *, now: float | None = None) -> None:
        """Clearing point for canary benches (plan §2.1). Failures never touch this row."""
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            c.execute(
                """
                INSERT INTO canary_passes (cache_key, last_passed_at) VALUES (?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET last_passed_at = MAX(last_passed_at, excluded.last_passed_at)
                """,
                (cache_key, ts),
            )

    def get_canary_last_pass(self, cache_key: str) -> float | None:
        row = self._conn.execute(
            "SELECT last_passed_at FROM canary_passes WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        return float(row[0]) if row is not None else None

    def put_canary_state(
        self,
        cache_key: str,
        backend: str,
        cli_version: str,
        passed: bool,
        *,
        now: float | None = None,
    ) -> None:
        ts = now if now is not None else time.time()
        with self.transaction() as c:
            c.execute(
                """
                INSERT INTO canary_state (cache_key, backend, cli_version, passed, verified_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    backend = excluded.backend,
                    cli_version = excluded.cli_version,
                    passed = excluded.passed,
                    verified_at = excluded.verified_at
                """,
                (cache_key, backend, cli_version, 1 if passed else 0, ts),
            )

    # ------------------------------------------------------------------
    # TTL pruning (skips active running_jobs!)
    # ------------------------------------------------------------------

    def prune_old_records(
        self,
        *,
        prune_after_days: int = 30,
        tool_ctx_max_age_seconds: float = 3600.0,
        transcript_dir: str | None = None,
        now: float | None = None,
    ) -> dict[str, int]:
        ts = now if now is not None else time.time()
        cutoff = ts - (max(1, int(prune_after_days)) * 86400.0)
        ctx_cutoff = ts - tool_ctx_max_age_seconds
        deleted_transcripts = 0

        with self.transaction() as c:
            # Find transcripts belonging to prunable reviews first
            old_reviews = c.execute(
                """
                SELECT review_id, transcript_path FROM reviews
                WHERE updated_at < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM running_jobs j WHERE j.review_id = reviews.review_id
                  )
                """,
                (cutoff,),
            ).fetchall()
            pruned_reviews = 0
            for r in old_reviews:
                c.execute("DELETE FROM reviews WHERE review_id = ?", (r["review_id"],))
                pruned_reviews += 1
                tp = r["transcript_path"]
                if tp and os.path.isfile(tp):
                    try:
                        os.unlink(tp)
                        deleted_transcripts += 1
                    except OSError:
                        pass

            # Prune old conversations without remaining reviews or running jobs
            cur_conv = c.execute(
                """
                DELETE FROM conversations
                WHERE updated_at < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM reviews r WHERE r.conversation_id = conversations.conversation_id
                  )
                """,
                (cutoff,),
            )
            cur_skips = c.execute(
                "DELETE FROM conversation_skips WHERE created_at < ?", (cutoff,)
            )
            cur_ctx = c.execute(
                "DELETE FROM tool_calls_context WHERE created_at < ?", (ctx_cutoff,)
            )
            cur_canary = c.execute(
                "DELETE FROM canary_state WHERE verified_at < ?", (cutoff,)
            )

        # Clean orphaned transcript files older than cutoff
        if transcript_dir and os.path.isdir(transcript_dir):
            known_paths = {
                str(r["transcript_path"])
                for r in self._conn.execute(
                    "SELECT transcript_path FROM reviews WHERE transcript_path IS NOT NULL"
                ).fetchall()
            }
            for entry in os.scandir(transcript_dir):
                if not entry.is_file():
                    continue
                if entry.path in known_paths:
                    continue
                try:
                    if entry.stat().st_mtime < cutoff:
                        os.unlink(entry.path)
                        deleted_transcripts += 1
                except OSError:
                    pass

        return {
            "reviews": pruned_reviews,
            "conversations": cur_conv.rowcount,
            "skips": cur_skips.rowcount,
            "tool_calls_context": cur_ctx.rowcount,
            "canary_state": cur_canary.rowcount,
            "transcripts": deleted_transcripts,
        }
