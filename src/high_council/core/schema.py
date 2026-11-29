"""SQLite DDL and safe BEGIN IMMEDIATE schema migrations.

100% Python stdlib, >=3.9 compatible.
Enforces MIN_SQLITE_VERSION = (3, 24, 0) and forbids SQLite RETURNING (3.35+) and STRICT (3.37+).
"""
from __future__ import annotations

import sqlite3

MIN_SQLITE_VERSION = (3, 24, 0)
CODE_SCHEMA_VERSION = 1

ACTIVE_REVIEW_STATUSES = (
    "RUNNING",
    "ACTIVE",
    "AWAITING_USER_INPUT",
    "NEEDS_RETRY",
    "INTERRUPTED",
    "CONVERGED",
    "DIMINISHING_RETURNS",
    "MAX_ROUNDS_REACHED",
)


class SchemaVersionTooNewError(RuntimeError):
    """Raised when the on-disk SQLite schema version exceeds CODE_SCHEMA_VERSION."""

    def __init__(self, db_version: int, code_version: int) -> None:
        super().__init__(
            f"Ledger schema version {db_version} is newer than supported version {code_version}. "
            "Please update the High Council plugin."
        )
        self.db_version = db_version
        self.code_version = code_version


class UnsupportedSqliteError(RuntimeError):
    """Raised when sqlite3 runtime version is older than MIN_SQLITE_VERSION."""


V1_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS conversations (
        conversation_id TEXT PRIMARY KEY,
        root_conversation_id TEXT,
        harness TEXT,
        workspace_root TEXT,
        active_model TEXT,
        last_prompt_id TEXT,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reviews (
        review_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
        canonical_plan_key TEXT NOT NULL,
        workspace_root TEXT NOT NULL,
        kind TEXT NOT NULL,
        status TEXT NOT NULL,
        finalized_from_status TEXT,
        pause_reason TEXT,
        skip_reason TEXT,
        round INTEGER NOT NULL DEFAULT 1,
        user_pauses INTEGER NOT NULL DEFAULT 0,
        plan_path TEXT,
        plan_hash TEXT NOT NULL,
        finalized_plan_hash TEXT,
        context_paths_json TEXT NOT NULL DEFAULT '[]',
        context_summary TEXT,
        unreviewed_delta_lines INTEGER NOT NULL DEFAULT 0,
        partial_failure INTEGER NOT NULL DEFAULT 0,
        unverified_rejected_count INTEGER NOT NULL DEFAULT 0,
        requester_model TEXT,
        requester_unresolved INTEGER NOT NULL DEFAULT 0,
        roster_snapshot_json TEXT NOT NULL DEFAULT '[]',
        loop_guards_snapshot_json TEXT NOT NULL DEFAULT '{}',
        transcript_path TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_reviews_active_key
    ON reviews(conversation_id, canonical_plan_key)
    WHERE status IN (
        'RUNNING', 'ACTIVE', 'AWAITING_USER_INPUT', 'NEEDS_RETRY',
        'INTERRUPTED', 'CONVERGED', 'DIMINISHING_RETURNS', 'MAX_ROUNDS_REACHED'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_reviews_conv_updated
    ON reviews(conversation_id, updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_plans (
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
        canonical_plan_key TEXT NOT NULL,
        plan_path TEXT NOT NULL,
        last_seen_hash TEXT NOT NULL,
        active_review_id TEXT REFERENCES reviews(review_id) ON DELETE SET NULL,
        review_epoch INTEGER NOT NULL DEFAULT 0,
        pending_nudge TEXT,
        pending_user_markdown TEXT,
        updated_at REAL NOT NULL,
        PRIMARY KEY (conversation_id, canonical_plan_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_skips (
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
        canonical_plan_key TEXT NOT NULL,
        reason TEXT NOT NULL,
        plan_hash TEXT,
        approval_verified INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        PRIMARY KEY (conversation_id, canonical_plan_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tool_calls_context (
        tool_use_id TEXT PRIMARY KEY,
        conversation_id TEXT,
        root_conversation_id TEXT,
        harness TEXT,
        workspace_root TEXT,
        requesting_model TEXT,
        artifact_dir TEXT,
        hook_prompt_requested INTEGER NOT NULL DEFAULT 0,
        permission_mode TEXT,
        consumed_at REAL,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_edits (
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
        prompt_id TEXT NOT NULL,
        file_path TEXT NOT NULL,
        first_seen_at REAL NOT NULL,
        PRIMARY KEY (conversation_id, prompt_id, file_path)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_nudges (
        conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id) ON DELETE CASCADE,
        canonical_plan_key TEXT NOT NULL,
        review_epoch INTEGER NOT NULL,
        scope TEXT NOT NULL,
        nudged_at REAL NOT NULL,
        PRIMARY KEY (conversation_id, canonical_plan_key, review_epoch, scope)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS review_rounds (
        review_id TEXT NOT NULL REFERENCES reviews(review_id) ON DELETE CASCADE,
        round INTEGER NOT NULL,
        plan_hash TEXT NOT NULL,
        plan_text TEXT NOT NULL,
        context_files_json TEXT NOT NULL DEFAULT '[]',
        diff_text TEXT,
        change_summary TEXT,
        status TEXT NOT NULL,
        retry_count INTEGER NOT NULL DEFAULT 0,
        rate_limit_retries INTEGER NOT NULL DEFAULT 0,
        retry_after_at REAL,
        created_at REAL NOT NULL,
        PRIMARY KEY (review_id, round)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS round_member_results (
        review_id TEXT NOT NULL REFERENCES reviews(review_id) ON DELETE CASCADE,
        round INTEGER NOT NULL,
        member_id TEXT NOT NULL,
        attempt INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL,
        verdict TEXT,
        provider_session_id TEXT,
        duration_s REAL,
        input_tokens INTEGER,
        output_tokens INTEGER,
        thinking_tokens INTEGER,
        cost_usd REAL,
        retry_after_s REAL,
        error_text TEXT,
        raw_json TEXT,
        created_at REAL NOT NULL,
        PRIMARY KEY (review_id, round, member_id, attempt)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS findings (
        review_id TEXT NOT NULL REFERENCES reviews(review_id) ON DELETE CASCADE,
        finding_id TEXT NOT NULL,
        round INTEGER NOT NULL,
        member_id TEXT NOT NULL,
        severity TEXT NOT NULL,
        evidence_verified INTEGER NOT NULL DEFAULT 1,
        matched_line INTEGER,
        category TEXT NOT NULL,
        resolution_type TEXT NOT NULL,
        reraises_id TEXT,
        state TEXT NOT NULL,
        closed_by_round INTEGER,
        closed_reason TEXT,
        location TEXT NOT NULL,
        evidence_kind TEXT NOT NULL,
        evidence_quote TEXT NOT NULL,
        evidence_path TEXT,
        evidence_line INTEGER,
        title TEXT NOT NULL,
        details TEXT NOT NULL,
        suggestion TEXT NOT NULL,
        user_question_json TEXT,
        PRIMARY KEY (review_id, finding_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dispositions (
        review_id TEXT NOT NULL REFERENCES reviews(review_id) ON DELETE CASCADE,
        round INTEGER NOT NULL,
        finding_id TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT,
        PRIMARY KEY (review_id, round, finding_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        review_id TEXT NOT NULL REFERENCES reviews(review_id) ON DELETE CASCADE,
        round INTEGER NOT NULL,
        question TEXT NOT NULL,
        decision TEXT NOT NULL,
        approval_verified INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_decision_findings (
        decision_id INTEGER NOT NULL REFERENCES user_decisions(id) ON DELETE CASCADE,
        review_id TEXT NOT NULL,
        finding_id TEXT NOT NULL,
        PRIMARY KEY (decision_id, review_id, finding_id),
        FOREIGN KEY (review_id, finding_id) REFERENCES findings(review_id, finding_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS running_jobs (
        review_id TEXT NOT NULL REFERENCES reviews(review_id) ON DELETE CASCADE,
        round INTEGER NOT NULL,
        member_id TEXT NOT NULL,
        owner_instance_id TEXT NOT NULL,
        owner_pid INTEGER NOT NULL,
        owner_proc_start_time TEXT NOT NULL,
        pid INTEGER NOT NULL,
        pgid INTEGER NOT NULL,
        proc_start_time TEXT NOT NULL,
        started_at REAL NOT NULL,
        heartbeat_at REAL NOT NULL,
        PRIMARY KEY (review_id, round, member_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS canary_state (
        cache_key TEXT PRIMARY KEY,
        backend TEXT NOT NULL,
        cli_version TEXT NOT NULL,
        passed INTEGER NOT NULL,
        verified_at REAL NOT NULL
    )
    """,
)

# Additive tables (plan §2.7). They are created on open when missing, without bumping
# ``user_version``: code that predates them simply ignores them. Each entry is
# ``(table_name, statements)``; the first statement creates the table, the rest index it.
# Per-review tables cascade with ``reviews``; cross-review guard tables do not.
ADDITIVE_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "member_bench_events",
        (
            """
            CREATE TABLE IF NOT EXISTS member_bench_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                review_id TEXT NOT NULL REFERENCES reviews(review_id) ON DELETE CASCADE,
                member_id TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT,
                at_round INTEGER NOT NULL,
                ts REAL NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_member_bench_events_member
                ON member_bench_events(review_id, member_id, ts)
            """,
        ),
    ),
    (
        "member_cooldowns",
        (
            """
            CREATE TABLE IF NOT EXISTS member_cooldowns (
                quota_key TEXT PRIMARY KEY,
                member_id TEXT NOT NULL,
                until_ts REAL NOT NULL,
                reason TEXT,
                created_at REAL NOT NULL
            )
            """,
        ),
    ),
    (
        "member_guard_state",
        (
            """
            CREATE TABLE IF NOT EXISTS member_guard_state (
                quota_key TEXT PRIMARY KEY,
                probation_cleared_at REAL
            )
            """,
        ),
    ),
    (
        "canary_passes",
        (
            """
            CREATE TABLE IF NOT EXISTS canary_passes (
                cache_key TEXT PRIMARY KEY,
                last_passed_at REAL NOT NULL
            )
            """,
        ),
    ),
    (
        "running_canaries",
        (
            """
            CREATE TABLE IF NOT EXISTS running_canaries (
                backend TEXT PRIMARY KEY,
                cache_key TEXT NOT NULL,
                owner_instance_id TEXT NOT NULL,
                owner_pid INTEGER NOT NULL,
                owner_proc_start_time TEXT NOT NULL,
                started_at REAL NOT NULL
            )
            """,
        ),
    ),
    (
        "code_review_scopes",
        (
            """
            CREATE TABLE IF NOT EXISTS code_review_scopes (
                review_id TEXT PRIMARY KEY REFERENCES reviews(review_id) ON DELETE CASCADE,
                scope_json TEXT NOT NULL,
                brief_text TEXT NOT NULL DEFAULT '',
                base_sha TEXT,
                disclosures_json TEXT NOT NULL DEFAULT '{}'
            )
            """,
        ),
    ),
    (
        "file_blobs",
        (
            """
            CREATE TABLE IF NOT EXISTS file_blobs (
                sha256 TEXT PRIMARY KEY,
                content BLOB NOT NULL
            )
            """,
        ),
    ),
    (
        "round_file_snapshots",
        (
            """
            CREATE TABLE IF NOT EXISTS round_file_snapshots (
                review_id TEXT NOT NULL REFERENCES reviews(review_id) ON DELETE CASCADE,
                round INTEGER NOT NULL,
                path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                lines INTEGER NOT NULL,
                mtime_ns INTEGER,
                size INTEGER,
                ino INTEGER,
                ctime_ns INTEGER,
                in_manifest INTEGER NOT NULL DEFAULT 0,
                manifest_rank INTEGER,
                change TEXT,
                attributed INTEGER NOT NULL DEFAULT 0,
                base_sha256 TEXT,
                snapshot_at REAL NOT NULL,
                PRIMARY KEY (review_id, round, path)
            )
            """,
        ),
    ),
)


def ensure_additive_tables(conn: sqlite3.Connection) -> None:
    """Create any missing additive table. A read-only check first, so opens never take a write lock
    once every table exists."""
    names = [name for name, _ in ADDITIVE_TABLES]
    placeholders = ",".join("?" for _ in names)
    present = {
        r[0]
        for r in conn.execute(
            f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})", names
        )
    }
    missing = [(name, stmts) for name, stmts in ADDITIVE_TABLES if name not in present]
    if not missing:
        return
    own_tx = not conn.in_transaction
    if own_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for _name, stmts in missing:
            for stmt in stmts:
                conn.execute(stmt)
        if own_tx:
            conn.execute("COMMIT")
    except Exception:
        if own_tx and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def check_sqlite_version() -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        raise UnsupportedSqliteError(
            f"SQLite {sqlite3.sqlite_version} is below minimum required "
            f"{'.'.join(str(x) for x in MIN_SQLITE_VERSION)}"
        )


def migrate_connection(conn: sqlite3.Connection) -> int:
    """Safely migrate schema inside BEGIN IMMEDIATE, rejecting forward versions."""
    check_sqlite_version()
    # Fast read-only check avoids taking a write lock on every connection open
    row = conn.execute("PRAGMA user_version").fetchone()
    db_version = int(row[0]) if row else 0
    if db_version == CODE_SCHEMA_VERSION:
        ensure_additive_tables(conn)
        return db_version
    if db_version > CODE_SCHEMA_VERSION:
        raise SchemaVersionTooNewError(db_version, CODE_SCHEMA_VERSION)

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("PRAGMA user_version").fetchone()
        db_version = int(row[0]) if row else 0
        if db_version > CODE_SCHEMA_VERSION:
            conn.execute("ROLLBACK")
            raise SchemaVersionTooNewError(db_version, CODE_SCHEMA_VERSION)
        if db_version < 1:
            for stmt in V1_DDL_STATEMENTS:
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version = {CODE_SCHEMA_VERSION}")
            db_version = CODE_SCHEMA_VERSION
        ensure_additive_tables(conn)
        conn.execute("COMMIT")
        return db_version
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
