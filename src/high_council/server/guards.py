"""Per-member runaway-cost guards (plan §2.1 circuit breaker).

Everything here is derived from the ledger, so every server and every spawn site reads the same
answer. ``member_bench_events`` holds the user-gated ``unbench`` actions and an audit record of
each ``bench``; the counting over ``round_member_results`` is authoritative.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

# Statuses that count toward the breaker (plan §2 status table).
COUNTED_FAILURE_STATUSES = frozenset(
    {"TIMEOUT", "ERROR", "INVALID_OUTPUT", "CANARY_FAILED", "CONFIG_ERROR", "AUTH_ERROR", "BUDGET_EXCEEDED"}
)
# Rows written for a member that was held back without spawning anything.
SYNTHETIC_MEMBER_STATUSES = frozenset({"BENCHED", "COOLING"})

DEFAULT_MEMBER_FAILURE_BENCH_AFTER = 2
DEFAULT_MEMBER_PROBATION_AFTER = 3
DEFAULT_MAX_MEMBER_WASTED_SECONDS = 1800.0
PROBATION_WINDOW_S = 6 * 3600.0


def _default_config_dir(backend: str) -> str:
    if backend == "claude_cli":
        return os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
    if backend == "agy_cli":
        return os.path.expanduser("~/.gemini")
    return ""


def quota_key(member: Mapping[str, Any]) -> str:
    """``(backend, model, sha256(config dir))``: what a provider's quota is charged to (plan §2.3).
    Two member ids on the same quota share it; the same id on another model does not."""
    backend = str(member.get("backend") or "")
    model = member.get("model")
    if not model:
        model = json.dumps(member.get("model_by_effort") or {}, sort_keys=True)
    cfg_dir = str(member.get("config_dir") or _default_config_dir(backend))
    raw = json.dumps(
        [backend, str(model), hashlib.sha256(cfg_dir.encode("utf-8")).hexdigest()], separators=(",", ":")
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class BenchState:
    benched: bool
    reason: str | None
    counted_failures: int
    threshold: int
    window_start: float
    # Seconds left in the member's wasted-time budget (plan §2.4); None when not computed.
    budget_remaining_s: float | None = None


def bench_threshold(loop_guards: Mapping[str, Any]) -> int:
    """Counted failures that bench a member. Never below 1: the breaker cannot be switched off,
    and a review whose snapshot predates the key uses the default, never "unlimited"."""
    try:
        raw = int(loop_guards.get("member_failure_bench_after", DEFAULT_MEMBER_FAILURE_BENCH_AFTER))
    except (TypeError, ValueError):
        raw = DEFAULT_MEMBER_FAILURE_BENCH_AFTER
    return max(1, raw)


def _scalar(conn: sqlite3.Connection, sql: str, args: Sequence[Any]) -> Any:
    row = conn.execute(sql, tuple(args)).fetchone()
    return None if row is None else row[0]


def member_bench_state(
    conn: sqlite3.Connection,
    *,
    review_id: str,
    member_id: str,
    loop_guards: Mapping[str, Any],
    canary_cleared_at: float | None = None,
    probation: bool = False,
    member_timeout_s: float | None = None,
) -> BenchState:
    """The one bench predicate shared by every spawn site, the early persist and convergence.

    Since the member's latest ``OK`` or ``unbench`` in this review, the member is benched when its
    counted failures reach the threshold. After an ``unbench`` with no ``OK`` since, or on
    probation, the threshold is 1: one attempt. ``CANARY_FAILED`` rows created before the latest
    canary pass for the member's own cache key (``canary_cleared_at``) are not counted.
    """
    last_ok = _scalar(
        conn,
        "SELECT MAX(created_at) FROM round_member_results WHERE review_id = ? AND member_id = ? AND status = 'OK'",
        (review_id, member_id),
    )
    last_unbench = _scalar(
        conn,
        "SELECT MAX(ts) FROM member_bench_events WHERE review_id = ? AND member_id = ? AND action = 'unbench'",
        (review_id, member_id),
    )
    window_start = max(float(last_ok or 0.0), float(last_unbench or 0.0))
    unbenched_since_ok = last_unbench is not None and (last_ok is None or float(last_unbench) > float(last_ok))
    threshold = 1 if (unbenched_since_ok or probation) else bench_threshold(loop_guards)
    placeholders = ",".join("?" for _ in COUNTED_FAILURE_STATUSES)
    cleared = -1.0 if canary_cleared_at is None else float(canary_cleared_at)
    counted = int(
        _scalar(
            conn,
            f"""
            SELECT COUNT(*) FROM round_member_results
            WHERE review_id = ? AND member_id = ? AND created_at > ?
              AND status IN ({placeholders})
              AND NOT (status = 'CANARY_FAILED' AND created_at <= ?)
            """,
            (review_id, member_id, window_start, *sorted(COUNTED_FAILURE_STATUSES), cleared),
        )
        or 0
    )
    remaining: float | None = None
    budget_exhausted = False
    if member_timeout_s is not None:
        remaining, budget_exhausted = _wasted_budget(
            conn,
            review_id=review_id,
            member_id=member_id,
            loop_guards=loop_guards,
            member_timeout_s=float(member_timeout_s),
            since=float(last_unbench or 0.0),
        )
    if counted >= threshold:
        reason = "PROBATION" if (probation and not unbenched_since_ok) else "FAILURES"
        return BenchState(True, reason, counted, threshold, window_start, remaining)
    if budget_exhausted:
        return BenchState(True, "BUDGET", counted, threshold, window_start, remaining)
    return BenchState(False, None, counted, threshold, window_start, remaining)


def _wasted_budget(
    conn: sqlite3.Connection,
    *,
    review_id: str,
    member_id: str,
    loop_guards: Mapping[str, Any],
    member_timeout_s: float,
    since: float,
) -> tuple[float, bool]:
    """(seconds remaining, exhausted) for the member's wasted-time budget (plan §2.4).

    Sums ``duration_s`` of the member's non-``OK`` finished attempts since its latest unbench; an
    unknown duration counts as one member timeout. The budget is exhausted when the remainder is
    below a useful attempt (``min(timeout, max(300, 0.75 x timeout))``) or the optional token cap
    is reached. A truncated attempt is never launched.
    """
    try:
        cap = float(loop_guards.get("max_member_wasted_seconds_per_review", DEFAULT_MAX_MEMBER_WASTED_SECONDS))
    except (TypeError, ValueError):
        cap = DEFAULT_MAX_MEMBER_WASTED_SECONDS
    row = conn.execute(
        """
        SELECT COALESCE(SUM(COALESCE(duration_s, ?)), 0),
               COALESCE(SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0) + COALESCE(thinking_tokens, 0)), 0)
        FROM round_member_results
        WHERE review_id = ? AND member_id = ? AND status NOT IN ('OK', 'RUNNING') AND created_at > ?
        """,
        (member_timeout_s, review_id, member_id, since),
    ).fetchone()
    wasted_s = float(row[0] or 0.0)
    wasted_tokens = int(row[1] or 0)
    remaining = cap - wasted_s
    floor = min(member_timeout_s, max(300.0, 0.75 * member_timeout_s))
    exhausted = remaining < floor
    token_cap = loop_guards.get("max_member_wasted_tokens_per_review")
    if isinstance(token_cap, (int, float)) and not isinstance(token_cap, bool) and token_cap > 0:
        exhausted = exhausted or wasted_tokens >= int(token_cap)
    return remaining, exhausted


def member_on_probation(
    conn: sqlite3.Connection,
    *,
    review: Mapping[str, Any],
    member: Mapping[str, Any],
    loop_guards: Mapping[str, Any],
) -> bool:
    """Cross-review probation (plan §2.1): resubmitting must not reset the breaker.

    A review starts a member on probation (one attempt) when that quota's last
    ``member_probation_after`` spawned attempts across all reviews, within the 6 h before this
    review was created, were all counted failures. An ``OK`` or ``unbench`` in this review, or a
    newer ``doctor --clear-cooldown``, lifts it.
    """
    try:
        n = int(loop_guards.get("member_probation_after", DEFAULT_MEMBER_PROBATION_AFTER))
    except (TypeError, ValueError):
        n = DEFAULT_MEMBER_PROBATION_AFTER
    if n <= 0:
        return False
    review_id = str(review["review_id"])
    member_id = str(member["id"])
    created_at = float(review.get("created_at") or 0.0)
    lifted = _scalar(
        conn,
        """
        SELECT (SELECT COUNT(*) FROM round_member_results WHERE review_id = ? AND member_id = ? AND status = 'OK')
             + (SELECT COUNT(*) FROM member_bench_events WHERE review_id = ? AND member_id = ? AND action = 'unbench')
        """,
        (review_id, member_id, review_id, member_id),
    )
    if int(lifted or 0) > 0:
        return False
    qk = quota_key(member)
    cleared = _scalar(conn, "SELECT probation_cleared_at FROM member_guard_state WHERE quota_key = ?", (qk,))
    lower = created_at - PROBATION_WINDOW_S
    if cleared is not None:
        lower = max(lower, float(cleared))
    statuses = sorted(COUNTED_FAILURE_STATUSES | {"OK"})
    ph = ",".join("?" for _ in statuses)
    rows = conn.execute(
        f"""
        SELECT r.member_id, r.status, r.review_id, v.roster_snapshot_json
        FROM round_member_results r JOIN reviews v ON v.review_id = r.review_id
        WHERE r.created_at > ? AND r.created_at <= ? AND r.review_id != ? AND r.status IN ({ph})
        ORDER BY r.created_at DESC
        """,
        (lower, created_at, review_id, *statuses),
    ).fetchall()
    rosters: dict[str, dict[str, Mapping[str, Any]]] = {}
    recent: list[str] = []
    for row in rows:
        rid = str(row[2])
        if rid not in rosters:
            try:
                rosters[rid] = {str(m.get("id")): m for m in json.loads(row[3] or "[]") if isinstance(m, Mapping)}
            except (TypeError, ValueError):
                rosters[rid] = {}
        entry = rosters[rid].get(str(row[0]))
        if entry is None or quota_key(entry) != qk:
            continue
        recent.append(str(row[1]))
        if len(recent) >= n:
            break
    return len(recent) >= n and all(st in COUNTED_FAILURE_STATUSES for st in recent)


def benched_member_ids(
    conn: sqlite3.Connection,
    *,
    review_id: str,
    member_ids: Sequence[str],
    loop_guards: Mapping[str, Any],
    canary_cleared_at: Mapping[str, float] | None = None,
    probation_ids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Map of currently benched member id -> reason, over ``member_ids``."""
    cleared = canary_cleared_at or {}
    out: dict[str, str] = {}
    for mid in member_ids:
        st = member_bench_state(
            conn,
            review_id=review_id,
            member_id=str(mid),
            loop_guards=loop_guards,
            canary_cleared_at=cleared.get(str(mid)),
            probation=str(mid) in probation_ids,
        )
        if st.benched:
            out[str(mid)] = str(st.reason)
    return out


MAX_UNBENCHES_PER_MEMBER_PER_REVIEW = 2


class UnbenchLimitReached(ValueError):
    pass


def unbench_count(conn: sqlite3.Connection, *, review_id: str, member_id: str) -> int:
    return int(
        _scalar(
            conn,
            "SELECT COUNT(*) FROM member_bench_events WHERE review_id = ? AND member_id = ? AND action = 'unbench'",
            (review_id, member_id),
        )
        or 0
    )


def record_unbench(
    conn: sqlite3.Connection,
    *,
    review_id: str,
    member_id: str,
    at_round: int,
    reason: str,
    now: float | None = None,
) -> None:
    """Write a user-approved ``unbench`` event. Callers verify the approval first.

    At most ``MAX_UNBENCHES_PER_MEMBER_PER_REVIEW`` per member per review: each unbench resets the
    member's failure and budget windows, so without a cap a shell-capable agent could loop
    ``doctor --unbench`` → retry → fail and spend a member timeout per cycle forever."""
    if unbench_count(conn, review_id=review_id, member_id=member_id) >= MAX_UNBENCHES_PER_MEMBER_PER_REVIEW:
        raise UnbenchLimitReached(
            f"{member_id} was already unbenched {MAX_UNBENCHES_PER_MEMBER_PER_REVIEW} times in review {review_id}; "
            "submit a new review (force_new=True) or cancel this one."
        )
    conn.execute(
        """
        INSERT INTO member_bench_events (review_id, member_id, action, reason, at_round, ts)
        VALUES (?, ?, 'unbench', ?, ?, ?)
        """,
        (review_id, member_id, reason, int(at_round), time.time() if now is None else float(now)),
    )


def pending_unbench_ids(conn: sqlite3.Connection, *, review_id: str, member_ids: Sequence[str]) -> set[str]:
    """Members with an ``unbench`` newer than their latest spawned (non-synthetic) attempt.
    Spawning the recovery attempt consumes the unbench."""
    synth = ",".join("?" for _ in SYNTHETIC_MEMBER_STATUSES)
    out: set[str] = set()
    for mid in member_ids:
        last_unbench = _scalar(
            conn,
            "SELECT MAX(ts) FROM member_bench_events WHERE review_id = ? AND member_id = ? AND action = 'unbench'",
            (review_id, mid),
        )
        if last_unbench is None:
            continue
        last_spawn = _scalar(
            conn,
            f"""
            SELECT MAX(created_at) FROM round_member_results
            WHERE review_id = ? AND member_id = ? AND status NOT IN ({synth})
            """,
            (review_id, mid, *sorted(SYNTHETIC_MEMBER_STATUSES)),
        )
        if last_spawn is None or float(last_unbench) > float(last_spawn):
            out.add(str(mid))
    return out


def canary_cleared_ids(
    conn: sqlite3.Connection,
    *,
    review_id: str,
    member_ids: Sequence[str],
    current_round: int,
    canary_cleared_at: Mapping[str, float],
    benched_ids: set[str] | frozenset[str],
) -> set[str]:
    """Members whose latest current-round row is ``CANARY_FAILED`` (or a synthetic ``BENCHED`` they
    no longer meet the predicate for) and whose own canary cache key passed after that row."""
    out: set[str] = set()
    for mid in member_ids:
        ts = canary_cleared_at.get(str(mid))
        if ts is None or str(mid) in benched_ids:
            continue
        row = conn.execute(
            """
            SELECT status, created_at FROM round_member_results
            WHERE review_id = ? AND round = ? AND member_id = ? ORDER BY attempt DESC LIMIT 1
            """,
            (review_id, int(current_round), mid),
        ).fetchone()
        if row is not None and str(row[0]) in ("CANARY_FAILED", "BENCHED") and float(ts) > float(row[1]):
            out.add(str(mid))
    return out


def recovery_target_ids(
    conn: sqlite3.Connection,
    *,
    review_id: str,
    member_ids: Sequence[str],
    current_round: int | None = None,
    canary_cleared_at: Mapping[str, float] | None = None,
    benched_ids: set[str] | frozenset[str] = frozenset(),
) -> set[str]:
    """Members a ``retry_failed_only`` call may run outside the round's regular retry budget
    (plan §2.1 recovery paths), derived from persisted ledger state only."""
    out = pending_unbench_ids(conn, review_id=review_id, member_ids=member_ids)
    if current_round is not None and canary_cleared_at:
        out |= canary_cleared_ids(
            conn,
            review_id=review_id,
            member_ids=member_ids,
            current_round=current_round,
            canary_cleared_at=canary_cleared_at,
            benched_ids=benched_ids,
        )
    return out


COOLDOWN_MIN_RESET_S = 120.0
COOLDOWN_MAX_S = 24 * 3600.0


def active_cooldown(conn: sqlite3.Connection, qk: str, now: float | None = None) -> dict[str, Any] | None:
    """The quota's cooldown row while it is still running (plan §2.3)."""
    ts = time.time() if now is None else float(now)
    row = conn.execute(
        "SELECT quota_key, member_id, until_ts, reason FROM member_cooldowns WHERE quota_key = ? AND until_ts > ?",
        (qk, ts),
    ).fetchone()
    return None if row is None else {"quota_key": row[0], "member_id": row[1], "until_ts": float(row[2]), "reason": row[3]}


def write_cooldown(
    conn: sqlite3.Connection, *, qk: str, member_id: str, reset_s: float, reason: str, now: float | None = None
) -> float:
    """Record a quota cooldown, clamped to 24 h; a later reset never shortens an existing one."""
    ts = time.time() if now is None else float(now)
    until = ts + min(max(float(reset_s), 0.0), COOLDOWN_MAX_S)
    conn.execute(
        """
        INSERT INTO member_cooldowns (quota_key, member_id, until_ts, reason, created_at) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(quota_key) DO UPDATE SET
            member_id = excluded.member_id,
            until_ts = MAX(member_cooldowns.until_ts, excluded.until_ts),
            reason = excluded.reason,
            created_at = excluded.created_at
        """,
        (qk, member_id, until, reason[:500], ts),
    )
    return until


def clear_cooldown(conn: sqlite3.Connection, *, qk: str, now: float | None = None) -> None:
    """``doctor --clear-cooldown``: drop the cooldown and lift cross-review probation for the quota."""
    ts = time.time() if now is None else float(now)
    conn.execute("DELETE FROM member_cooldowns WHERE quota_key = ?", (qk,))
    conn.execute(
        """
        INSERT INTO member_guard_state (quota_key, probation_cleared_at) VALUES (?, ?)
        ON CONFLICT(quota_key) DO UPDATE SET probation_cleared_at = excluded.probation_cleared_at
        """,
        (qk, ts),
    )


def cooling_ended_ids(
    conn: sqlite3.Connection,
    *,
    review_id: str,
    members: Sequence[Mapping[str, Any]],
    current_round: int,
    now: float | None = None,
) -> set[str]:
    """Members whose latest current-round row is ``COOLING`` and whose quota cooldown has ended
    or was cleared: recovery targets (plan §2.1)."""
    out: set[str] = set()
    for m in members:
        mid = str(m["id"])
        row = conn.execute(
            """
            SELECT status FROM round_member_results
            WHERE review_id = ? AND round = ? AND member_id = ? ORDER BY attempt DESC LIMIT 1
            """,
            (review_id, int(current_round), mid),
        ).fetchone()
        if row is not None and str(row[0]) == "COOLING" and active_cooldown(conn, quota_key(m), now) is None:
            out.add(mid)
    return out


def record_bench_event_if_new(
    conn: sqlite3.Connection,
    *,
    review_id: str,
    member_id: str,
    state: BenchState,
    at_round: int,
    now: float | None = None,
) -> bool:
    """Write the ``bench`` audit event once per bench (none since the window start)."""
    if not state.benched:
        return False
    existing = _scalar(
        conn,
        "SELECT COUNT(*) FROM member_bench_events WHERE review_id = ? AND member_id = ? AND action = 'bench' AND ts > ?",
        (review_id, member_id, state.window_start),
    )
    if int(existing or 0) > 0:
        return False
    conn.execute(
        """
        INSERT INTO member_bench_events (review_id, member_id, action, reason, at_round, ts)
        VALUES (?, ?, 'bench', ?, ?, ?)
        """,
        (review_id, member_id, state.reason, int(at_round), time.time() if now is None else float(now)),
    )
    return True
