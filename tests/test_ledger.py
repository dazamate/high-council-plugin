"""Tests for high_council.core.schema & high_council.core.ledger (Python 3.9 + SQLite >=3.24 safe)."""
from __future__ import annotations

import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from high_council.core.ledger import Ledger
from high_council.core.schema import CODE_SCHEMA_VERSION, MIN_SQLITE_VERSION, SchemaVersionTooNewError

CORE_DIR = Path(__file__).resolve().parent.parent / "src" / "high_council" / "core"


def test_static_no_sqlite_returning_or_strict_clauses() -> None:
    """Enforce stock macOS SQLite compatibility: forbid RETURNING (3.35+) and STRICT (3.37+)."""
    for path in (CORE_DIR / "schema.py", CORE_DIR / "ledger.py"):
        src = path.read_text(encoding="utf-8")
        # Strip comments/docstrings lightly by checking SQL-style tokens
        assert not re.search(r"\bRETURNING\b", src.replace("RETURNING (3.35+)", "")), (
            f"Forbidden SQLite RETURNING clause in {path.name}"
        )
        assert not re.search(r"\)\s*STRICT\b", src), f"Forbidden SQLite STRICT table in {path.name}"
    assert MIN_SQLITE_VERSION == (3, 24, 0)


def test_ledger_permissions_foreign_keys_and_multi_plan_tracking(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "ledger.db"
    with Ledger(str(db_path)) as ledger:
        mode = stat.S_IMODE(os.stat(db_path).st_mode)
        assert mode == 0o600
        dir_mode = stat.S_IMODE(os.stat(db_path.parent).st_mode)
        assert dir_mode == 0o700

        # Auto-upserts conversations before child insert (conversation_plans)
        e1 = ledger.upsert_conversation_plan("conv-1", "/ws/spec.md", "spec.md", "hash-s1", workspace_root="/ws")
        e2 = ledger.upsert_conversation_plan("conv-1", "/ws/plan.md", "plan.md", "hash-p1", workspace_root="/ws")
        assert e1 == 0 and e2 == 0
        plans = ledger.list_conversation_plans("conv-1")
        assert len(plans) == 2

        # Nudge dedupe per (conv, plan, epoch, scope)
        assert ledger.record_nudge_once("conv-1", "/ws/plan.md", 0, "advisory") is True
        assert ledger.record_nudge_once("conv-1", "/ws/plan.md", 0, "advisory") is False
        e2_next = ledger.upsert_conversation_plan(
            "conv-1", "/ws/plan.md", "plan.md", "hash-p2", increment_epoch=True
        )
        assert e2_next == 1
        assert ledger.record_nudge_once("conv-1", "/ws/plan.md", 1, "advisory") is True

        # ON DELETE CASCADE cleans children when conversation is deleted
        with ledger.transaction() as c:
            c.execute("DELETE FROM conversations WHERE conversation_id = 'conv-1'")
        assert ledger.list_conversation_plans("conv-1") == []


def test_partial_unique_index_and_attempt_pk(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    now = time.time()
    with Ledger(str(db_path)) as ledger:
        ledger.upsert_conversation("conv-1", workspace_root="/ws", now=now)
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO reviews (
                    review_id, conversation_id, canonical_plan_key, workspace_root,
                    kind, status, round, plan_hash, created_at, updated_at
                ) VALUES ('hc-1', 'conv-1', '/ws/plan.md', '/ws', 'plan', 'ACTIVE', 1, 'h1', ?, ?)
                """,
                (now, now),
            )
        # Second active review for same (conv-1, /ws/plan.md) violates partial unique index
        with pytest.raises(sqlite3.IntegrityError):
            with ledger.transaction() as c:
                c.execute(
                    """
                    INSERT INTO reviews (
                        review_id, conversation_id, canonical_plan_key, workspace_root,
                        kind, status, round, plan_hash, created_at, updated_at
                    ) VALUES ('hc-2', 'conv-1', '/ws/plan.md', '/ws', 'plan', 'RUNNING', 1, 'h2', ?, ?)
                    """,
                    (now, now),
                )

        # Updating old review to CANCELLED first allows new active review
        with ledger.transaction() as c:
            c.execute("UPDATE reviews SET status = 'CANCELLED' WHERE review_id = 'hc-1'")
            c.execute(
                """
                INSERT INTO reviews (
                    review_id, conversation_id, canonical_plan_key, workspace_root,
                    kind, status, round, plan_hash, created_at, updated_at
                ) VALUES ('hc-2', 'conv-1', '/ws/plan.md', '/ws', 'plan', 'RUNNING', 1, 'h2', ?, ?)
                """,
                (now, now),
            )

        # MAX(attempt) returns attempt 2 (OK) instead of attempt 1 (TIMEOUT)
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO round_member_results (
                    review_id, round, member_id, attempt, status, created_at
                ) VALUES ('hc-2', 1, 'gemini-carbon', 1, 'TIMEOUT', ?),
                         ('hc-2', 1, 'gemini-carbon', 2, 'OK', ?)
                """,
                (now, now + 1),
            )
        latest = ledger.get_latest_member_results("hc-2", 1)
        assert len(latest) == 1
        assert latest[0]["attempt"] == 2
        assert latest[0]["status"] == "OK"


def test_tool_calls_context_single_use_and_ttls(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    t0 = 1_000_000.0
    with Ledger(str(db_path)) as ledger:
        ledger.put_tool_call_context("tok-normal", conversation_id="c1", hook_prompt_requested=False, now=t0)
        ledger.put_tool_call_context("tok-gated", conversation_id="c1", hook_prompt_requested=True, now=t0)
        # Normal expires after 5m (300s)
        assert ledger.consume_tool_call_context("tok-normal", now=t0 + 301.0) is None
        # Gated stays valid up to 30m (1800s) and is single-use
        row = ledger.consume_tool_call_context("tok-gated", now=t0 + 1000.0)
        assert row is not None and row["hook_prompt_requested"] == 1
        assert ledger.consume_tool_call_context("tok-gated", now=t0 + 1001.0) is None


def test_forward_schema_version_raises_error(tmp_path: Path) -> None:
    db_path = tmp_path / "future.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(f"PRAGMA user_version = {CODE_SCHEMA_VERSION + 5}")
    conn.commit()
    conn.close()

    with pytest.raises(SchemaVersionTooNewError) as ei:
        Ledger(str(db_path))
    assert ei.value.db_version == CODE_SCHEMA_VERSION + 5


def test_prune_skips_active_running_jobs(tmp_path: Path) -> None:
    db_path = tmp_path / "prune.db"
    old_ts = time.time() - (45 * 86400)
    with Ledger(str(db_path)) as ledger:
        ledger.upsert_conversation("c-old", workspace_root="/ws", now=old_ts)
        ledger.upsert_conversation("c-busy", workspace_root="/ws", now=old_ts)
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO reviews (
                    review_id, conversation_id, canonical_plan_key, workspace_root,
                    kind, status, round, plan_hash, created_at, updated_at
                ) VALUES ('hc-old', 'c-old', '/ws/a.md', '/ws', 'plan', 'FINALIZED', 1, 'h1', ?, ?),
                         ('hc-busy', 'c-busy', '/ws/b.md', '/ws', 'plan', 'RUNNING', 1, 'h2', ?, ?)
                """,
                (old_ts, old_ts, old_ts, old_ts),
            )
        ledger.register_running_job(
            review_id="hc-busy", round_num=1, member_id="gemini-carbon",
            owner_instance_id="inst-1", owner_pid=100, owner_proc_start_time="1",
            pid=200, pgid=200, proc_start_time="2", now=old_ts,
        )
        res = ledger.prune_old_records(prune_after_days=30)
        assert res["reviews"] == 1
        assert ledger.get_review("hc-old") is None
        assert ledger.get_review("hc-busy") is not None


def test_concurrent_same_process_and_cross_process_wal_integrity(tmp_path: Path) -> None:
    """Regression test: opening new Ledger connections while another connection in the same
    process AND another OS process write concurrently must NEVER drop POSIX fcntl locks
    or corrupt the WAL/SHM index.
    """
    import subprocess
    import sys

    db_path = tmp_path / "concurrent.db"
    src_root = str(Path(__file__).resolve().parent.parent / "src")

    # Hold one connection open in this process while a second OS process + fresh connections write
    with Ledger(str(db_path)) as held:
        held.upsert_conversation("c-main", workspace_root="/ws")
        worker_code = (
            f"import sys\nsys.path.insert(0, {src_root!r})\n"
            "from high_council.core.ledger import Ledger\n"
            f"p = {str(db_path)!r}\n"
            "for i in range(25):\n"
            "    with Ledger(p, busy_timeout_ms=5000) as l:\n"
            "        l.put_tool_call_context(f'ext-{i}', conversation_id='c-main', hook_prompt_requested=False)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", worker_code])
        try:
            for i in range(25):
                with Ledger(str(db_path), busy_timeout_ms=5000) as short:
                    short.put_tool_call_context(f"inproc-{i}", conversation_id="c-main", hook_prompt_requested=True)
                    assert short.consume_tool_call_context(f"inproc-{i}") is not None
                held.upsert_conversation("c-main", workspace_root="/ws")
        finally:
            assert proc.wait(timeout=30) == 0

        chk = held.conn.execute("PRAGMA integrity_check").fetchall()
        assert [tuple(r) for r in chk] == [("ok",)]



def test_second_in_process_open_does_not_let_other_process_delete_wal(tmp_path: Path) -> None:
    """Regression: 'disk I/O error' on every council_status call during a running review.

    POSIX advisory locks are per process and per file: closing ANY descriptor for a file drops
    every lock the process holds on it. If opening a second ledger connection opens and closes
    its own descriptors for the database or its sidecars, the long-lived connection silently
    loses its SQLite locks. The next process to close a connection (a hook) then believes it is
    the last user, deletes `-wal` / `-shm`, and every new connection in the owner fails.
    """
    db_path = str(tmp_path / "ledger.db")
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    other_process = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from high_council.core.ledger import Ledger;"
        "l = Ledger(sys.argv[2], busy_timeout_ms=1000);"
        "l.upsert_conversation('c-hook', workspace_root='/ws');"
        "l.close()"
    )

    owner = Ledger(db_path)  # long-lived connection, like a background review task
    try:
        owner.upsert_conversation("c-owner", workspace_root="/ws")
        with Ledger(db_path) as second:  # short-lived connection in the same process
            second.conn.execute("SELECT count(*) FROM conversations").fetchone()

        subprocess.run([sys.executable, "-c", other_process, src_dir, db_path], check=True, timeout=30)

        assert os.path.exists(db_path + "-wal"), "another process deleted the owner's WAL file"
        assert os.path.exists(db_path + "-shm"), "another process deleted the owner's SHM file"
        with Ledger(db_path) as fresh:
            rows = fresh.conn.execute("SELECT count(*) FROM conversations").fetchone()[0]
        assert rows == 2
    finally:
        owner.close()


# ---------------------------------------------------------------------------
# Additive DDL (plan §2.7): new tables without a user_version bump
# ---------------------------------------------------------------------------

ADDITIVE = ("member_bench_events", "member_cooldowns", "member_guard_state", "canary_passes", "running_canaries")


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_additive_tables_created_on_fresh_ledger_without_version_bump(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    with Ledger(str(db_path)) as ledger:
        assert set(ADDITIVE) <= _tables(ledger.conn)
        assert ledger.conn.execute("PRAGMA user_version").fetchone()[0] == CODE_SCHEMA_VERSION == 1


def test_additive_tables_added_to_existing_v1_ledger(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    with Ledger(str(db_path)) as ledger:
        for name in ADDITIVE:
            ledger.conn.execute(f"DROP TABLE {name}")
        assert not (set(ADDITIVE) & _tables(ledger.conn))
    with Ledger(str(db_path)) as ledger:
        assert set(ADDITIVE) <= _tables(ledger.conn)
        assert ledger.conn.execute("PRAGMA user_version").fetchone()[0] == 1


def test_open_with_additive_tables_present_takes_no_write_lock(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    Ledger(str(db_path)).close()
    holder = sqlite3.connect(str(db_path), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")  # another writer holds the write lock
    try:
        with Ledger(str(db_path), busy_timeout_ms=200) as ledger:
            assert set(ADDITIVE) <= _tables(ledger.conn)
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_bench_events_cascade_with_review(tmp_path: Path) -> None:
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        fks = ledger.conn.execute("PRAGMA foreign_key_list(member_bench_events)").fetchall()
        assert any(fk["table"] == "reviews" and fk["on_delete"] == "CASCADE" for fk in fks)
        for name in ("member_cooldowns", "member_guard_state", "canary_passes", "running_canaries"):
            assert ledger.conn.execute(f"PRAGMA foreign_key_list({name})").fetchall() == []
