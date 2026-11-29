"""Tests for the per-member runaway-cost guards (plan §2.1 circuit breaker)."""
from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from high_council.core.ledger import Ledger
from high_council.server.guards import member_bench_state

_clock = itertools.count(1000)


def _review(ledger: Ledger, rid: str = "hc-1") -> str:
    ledger.upsert_conversation("conv", workspace_root="/ws", now=1.0)
    with ledger.transaction() as c:
        c.execute(
            """
            INSERT INTO reviews (
                review_id, conversation_id, canonical_plan_key, workspace_root, kind, status, round,
                plan_hash, roster_snapshot_json, loop_guards_snapshot_json, created_at, updated_at
            ) VALUES (?, 'conv', ?, '/ws', 'plan', 'ACTIVE', 1, 'h', '[]', '{}', 1.0, 1.0)
            """,
            (rid, f"inline:{rid}"),
        )
    return rid


def _row(ledger: Ledger, rid: str, status: str, *, member: str = "m", rnd: int = 1) -> None:
    with ledger.transaction() as c:
        attempt = c.execute(
            "SELECT COALESCE(MAX(attempt), 0) + 1 FROM round_member_results WHERE review_id = ? AND round = ? AND member_id = ?",
            (rid, rnd, member),
        ).fetchone()[0]
        c.execute(
            "INSERT INTO round_member_results (review_id, round, member_id, attempt, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (rid, rnd, member, attempt, status, float(next(_clock))),
        )


def _event(ledger: Ledger, rid: str, action: str, *, member: str = "m") -> None:
    with ledger.transaction() as c:
        c.execute(
            "INSERT INTO member_bench_events (review_id, member_id, action, reason, at_round, ts) VALUES (?, ?, ?, 'test', 1, ?)",
            (rid, member, action, float(next(_clock))),
        )


@pytest.fixture()
def ledger(tmp_path: Path):  # type: ignore[no-untyped-def]
    with Ledger(str(tmp_path / "ledger.db")) as lg:
        yield lg


def _state(ledger: Ledger, rid: str, member: str = "m", **kw):  # type: ignore[no-untyped-def]
    return member_bench_state(ledger.conn, review_id=rid, member_id=member, loop_guards=kw.pop("lg", {}), **kw)


def test_two_counted_failures_bench_a_member(ledger: Ledger) -> None:
    rid = _review(ledger)
    _row(ledger, rid, "TIMEOUT")
    assert _state(ledger, rid).benched is False
    _row(ledger, rid, "ERROR", rnd=2)  # failures count across rounds of one review
    st = _state(ledger, rid)
    assert st.benched is True and st.reason == "FAILURES" and st.counted_failures == 2 and st.threshold == 2


def test_ok_resets_the_count(ledger: Ledger) -> None:
    rid = _review(ledger)
    _row(ledger, rid, "TIMEOUT")
    _row(ledger, rid, "OK", rnd=2)
    _row(ledger, rid, "INVALID_OUTPUT", rnd=3)
    assert _state(ledger, rid).benched is False


def test_neutral_statuses_are_not_counted(ledger: Ledger) -> None:
    rid = _review(ledger)
    for st in ("BUSY", "RATE_LIMITED", "INTERRUPTED", "COOLING", "BENCHED", "RUNNING"):
        _row(ledger, rid, st)
    assert _state(ledger, rid).counted_failures == 0


def test_every_counted_status_counts(ledger: Ledger) -> None:
    rid = _review(ledger)
    for st in ("TIMEOUT", "ERROR", "INVALID_OUTPUT", "CANARY_FAILED", "CONFIG_ERROR", "AUTH_ERROR", "BUDGET_EXCEEDED"):
        _row(ledger, rid, st)
    assert _state(ledger, rid).counted_failures == 7


def test_unbench_grants_exactly_one_attempt(ledger: Ledger) -> None:
    rid = _review(ledger)
    _row(ledger, rid, "TIMEOUT")
    _row(ledger, rid, "TIMEOUT")
    assert _state(ledger, rid).benched is True
    _event(ledger, rid, "unbench")
    st = _state(ledger, rid)
    assert st.benched is False and st.threshold == 1
    _row(ledger, rid, "TIMEOUT")
    assert _state(ledger, rid).benched is True  # the next counted failure re-benches it
    _event(ledger, rid, "unbench")
    _row(ledger, rid, "OK")
    _row(ledger, rid, "TIMEOUT")
    assert _state(ledger, rid).benched is False  # an OK restores the normal allowance


def test_threshold_comes_from_loop_guards_and_never_disables(ledger: Ledger) -> None:
    rid = _review(ledger)
    _row(ledger, rid, "ERROR")
    assert _state(ledger, rid, lg={"member_failure_bench_after": 1}).benched is True
    assert _state(ledger, rid, lg={"member_failure_bench_after": 0}).threshold == 1


def test_other_members_and_reviews_do_not_count(ledger: Ledger) -> None:
    rid = _review(ledger)
    other = _review(ledger, "hc-2")
    _row(ledger, rid, "ERROR", member="other-member")
    _row(ledger, other, "ERROR")
    _row(ledger, other, "ERROR")
    assert _state(ledger, rid).counted_failures == 0


# ---------------------------------------------------------------------------
# Canary clearing and cross-review probation
# ---------------------------------------------------------------------------

import json  # noqa: E402

from high_council.server.guards import member_on_probation, quota_key  # noqa: E402

FABLE = {"id": "claude-fable", "backend": "claude_cli", "model": "fable"}


def test_canary_failures_before_the_latest_pass_are_not_counted(ledger: Ledger) -> None:
    rid = _review(ledger)
    _row(ledger, rid, "CANARY_FAILED")
    _row(ledger, rid, "CANARY_FAILED")
    assert _state(ledger, rid).benched is True
    cleared_at = float(next(_clock))
    _row(ledger, rid, "CANARY_FAILED")
    st = _state(ledger, rid, canary_cleared_at=cleared_at)
    assert st.benched is False and st.counted_failures == 1
    _row(ledger, rid, "TIMEOUT")  # other counted failures are unaffected by a canary pass
    assert _state(ledger, rid, canary_cleared_at=cleared_at).benched is True


def test_probation_threshold_is_one(ledger: Ledger) -> None:
    rid = _review(ledger)
    _row(ledger, rid, "ERROR")
    st = _state(ledger, rid, probation=True)
    assert st.benched is True and st.reason == "PROBATION" and st.threshold == 1


def test_quota_key_ignores_member_id_but_not_model() -> None:
    assert quota_key(FABLE) == quota_key(dict(FABLE, id="claude-fable-2"))
    assert quota_key(FABLE) != quota_key(dict(FABLE, model="opus"))
    assert quota_key(FABLE) != quota_key(dict(FABLE, backend="agy_cli"))


def _history_review(ledger: Ledger, rid: str, created_at: float, roster: list[dict]) -> None:
    ledger.upsert_conversation("conv", workspace_root="/ws", now=1.0)
    with ledger.transaction() as c:
        c.execute(
            """
            INSERT INTO reviews (
                review_id, conversation_id, canonical_plan_key, workspace_root, kind, status, round,
                plan_hash, roster_snapshot_json, loop_guards_snapshot_json, created_at, updated_at
            ) VALUES (?, 'conv', ?, '/ws', 'plan', 'REVIEW_UNAVAILABLE', 1, 'h', ?, '{}', ?, ?)
            """,
            (rid, f"inline:{rid}", json.dumps(roster), created_at, created_at),
        )


def _hist_row(ledger: Ledger, rid: str, member: str, status: str, at: float) -> None:
    with ledger.transaction() as c:
        attempt = c.execute(
            "SELECT COALESCE(MAX(attempt), 0) + 1 FROM round_member_results WHERE review_id = ? AND member_id = ?",
            (rid, member),
        ).fetchone()[0]
        c.execute(
            "INSERT INTO round_member_results (review_id, round, member_id, attempt, status, created_at) VALUES (?, 1, ?, ?, ?, ?)",
            (rid, member, attempt, status, at),
        )


def _probation_setup(ledger: Ledger, statuses: list[str], *, roster_member: dict = FABLE, start: float = 10_000.0) -> dict:
    _history_review(ledger, "hc-old", start, [roster_member])
    for i, st in enumerate(statuses):
        _hist_row(ledger, "hc-old", str(roster_member["id"]), st, start + 10 * (i + 1))
    new_created = start + 1000.0
    _history_review(ledger, "hc-new", new_created, [FABLE])
    return {"review_id": "hc-new", "created_at": new_created}


def test_three_failures_across_reviews_put_a_new_review_on_probation(ledger: Ledger) -> None:
    review = _probation_setup(ledger, ["TIMEOUT", "ERROR", "TIMEOUT", "BUSY"])  # neutral BUSY is skipped
    assert member_on_probation(ledger.conn, review=review, member=FABLE, loop_guards={}) is True
    assert member_on_probation(ledger.conn, review=review, member=FABLE, loop_guards={"member_probation_after": 0}) is False


def test_an_ok_in_the_window_means_no_probation(ledger: Ledger) -> None:
    # The last three spawned attempts are OK, ERROR, TIMEOUT: not all counted failures.
    review = _probation_setup(ledger, ["TIMEOUT", "OK", "ERROR", "TIMEOUT"])
    assert member_on_probation(ledger.conn, review=review, member=FABLE, loop_guards={}) is False


def test_probation_keyed_by_quota_not_member_id(tmp_path: Path) -> None:
    with Ledger(str(tmp_path / "a.db")) as lg:
        review = _probation_setup(lg, ["ERROR"] * 3, roster_member=dict(FABLE, id="fable-alias"))
        assert member_on_probation(lg.conn, review=review, member=FABLE, loop_guards={}) is True
    with Ledger(str(tmp_path / "b.db")) as lg:
        review = _probation_setup(lg, ["ERROR"] * 3, roster_member=dict(FABLE, model="opus"))
        assert member_on_probation(lg.conn, review=review, member=FABLE, loop_guards={}) is False


def test_probation_window_is_six_hours_and_clearable(tmp_path: Path) -> None:
    with Ledger(str(tmp_path / "a.db")) as lg:
        review = _probation_setup(lg, ["ERROR"] * 3, start=0.0)
        review["created_at"] = 0.0 + 7 * 3600  # history is older than 6 h
        assert member_on_probation(lg.conn, review=review, member=FABLE, loop_guards={}) is False
    with Ledger(str(tmp_path / "b.db")) as lg:
        review = _probation_setup(lg, ["ERROR"] * 3)
        with lg.transaction() as c:
            c.execute(
                "INSERT INTO member_guard_state (quota_key, probation_cleared_at) VALUES (?, ?)",
                (quota_key(FABLE), review["created_at"] - 1),
            )
        assert member_on_probation(lg.conn, review=review, member=FABLE, loop_guards={}) is False


def test_fewer_than_n_attempts_is_no_probation(ledger: Ledger) -> None:
    review = _probation_setup(ledger, ["ERROR", "ERROR"])
    assert member_on_probation(ledger.conn, review=review, member=FABLE, loop_guards={}) is False


# ---------------------------------------------------------------------------
# Plan §2.4: wasted-time budget
# ---------------------------------------------------------------------------


def _timed_row(ledger: Ledger, rid: str, status: str, duration: float | None, *, tokens: int | None = None) -> None:
    _row(ledger, rid, status)
    with ledger.transaction() as c:
        c.execute(
            """
            UPDATE round_member_results SET duration_s = ?, input_tokens = ?
            WHERE review_id = ? AND member_id = 'm' AND created_at = (SELECT MAX(created_at) FROM round_member_results WHERE review_id = ?)
            """,
            (duration, tokens, rid, rid),
        )


def test_one_full_timeout_exhausts_a_1800s_budget_at_a_1200s_timeout(ledger: Ledger) -> None:
    rid = _review(ledger)
    _timed_row(ledger, rid, "TIMEOUT", 1200.0)
    st = _state(ledger, rid, lg={"max_member_wasted_seconds_per_review": 1800}, member_timeout_s=1200)
    assert st.benched is True and st.reason == "BUDGET"


def test_budget_remainder_shortens_the_next_attempt_but_never_below_the_floor(ledger: Ledger) -> None:
    rid = _review(ledger)
    _timed_row(ledger, rid, "TIMEOUT", 1000.0)
    st = _state(ledger, rid, lg={}, member_timeout_s=1000)  # default cap 1800, floor 750
    assert st.benched is False and st.budget_remaining_s == 800.0
    _timed_row(ledger, rid, "OK", 500.0)  # OK attempts are never charged
    assert _state(ledger, rid, lg={}, member_timeout_s=1000).budget_remaining_s == 800.0


def test_unknown_duration_counts_as_one_member_timeout(ledger: Ledger) -> None:
    rid = _review(ledger)
    _timed_row(ledger, rid, "INTERRUPTED", None)
    st = _state(ledger, rid, lg={}, member_timeout_s=600)
    assert st.budget_remaining_s == 1200.0


def test_unbench_opens_a_fresh_budget(ledger: Ledger) -> None:
    rid = _review(ledger)
    _timed_row(ledger, rid, "TIMEOUT", 1200.0)
    _event(ledger, rid, "unbench")
    st = _state(ledger, rid, lg={}, member_timeout_s=1200)
    assert st.benched is False and st.budget_remaining_s == 1800.0


def test_optional_token_cap_benches(ledger: Ledger) -> None:
    rid = _review(ledger)
    _timed_row(ledger, rid, "ERROR", 10.0, tokens=50_000)
    assert _state(ledger, rid, lg={}, member_timeout_s=600).benched is False
    st = _state(ledger, rid, lg={"max_member_wasted_tokens_per_review": 40_000}, member_timeout_s=600)
    assert st.benched is True and st.reason == "BUDGET"


def test_a_member_can_be_unbenched_at_most_twice_per_review(ledger: Ledger) -> None:
    # Final review: doctor --unbench is model-visible, so an agent with a shell could otherwise
    # loop unbench -> retry -> fail forever. The cap bounds that spend.
    from high_council.server import guards

    rid = _review(ledger)
    with ledger.transaction() as c:
        guards.record_unbench(c, review_id=rid, member_id="m", at_round=1, reason="user")
        guards.record_unbench(c, review_id=rid, member_id="m", at_round=1, reason="doctor")
    with pytest.raises(guards.UnbenchLimitReached):
        with ledger.transaction() as c:
            guards.record_unbench(c, review_id=rid, member_id="m", at_round=1, reason="doctor")
    assert guards.unbench_count(ledger.conn, review_id=rid, member_id="m") == 2
    with ledger.transaction() as c:
        guards.record_unbench(c, review_id=rid, member_id="other", at_round=1, reason="user")
