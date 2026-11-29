"""Reviewer process lifecycle: every reviewer CLI is killed on any failure path and never outlives the server.

Covers the supervisor lifeline (server death, including SIGKILL), the hard deadline backstop,
straggler sweeping (grandchildren holding stdout), and kill-on-failure in run_subprocess_with_stdin.
No real model CLIs are used: `sh` and `sleep` stand in for reviewers.
"""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from high_council.server.providers.base import (
    SUPERVISOR_PATH,
    get_proc_start_time,
    run_subprocess_with_stdin,
    safe_killpg,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")


def _live_group_members(pgid: int) -> list[int]:
    """Non-zombie members of a process group (zombies are dead even if not yet reaped)."""
    if sys.platform.startswith("linux"):
        out: list[int] = []
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat", "rb") as f:
                    data = f.read()
            except OSError:
                continue
            fields = data[data.rfind(b")") + 2 :].split()
            if len(fields) > 2 and fields[0] != b"Z" and int(fields[2]) == pgid:
                out.append(int(name))
        return out
    try:
        os.killpg(pgid, 0)
        return [pgid]
    except ProcessLookupError:
        return []


def _wait_group_dead(pgid: int, timeout: float = 8.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not _live_group_members(pgid):
            return True
        time.sleep(0.05)
    return False


def _force_kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


async def test_stdout_stderr_and_exit_code_pass_through(tmp_path: Path) -> None:
    rc, out, err, timed_out = await run_subprocess_with_stdin(
        ["sh", "-c", "cat; echo err-line >&2; exit 3"],
        prompt="hello reviewer",
        cwd=str(tmp_path),
        env=dict(os.environ),
        timeout_seconds=20,
    )
    assert rc == 3
    assert out == "hello reviewer"
    assert err.strip() == "err-line"
    assert timed_out is False


async def test_grandchild_holding_stdout_is_swept_after_reviewer_exits(tmp_path: Path) -> None:
    spawned: dict[str, int] = {}
    t0 = time.monotonic()
    rc, out, _err, timed_out = await run_subprocess_with_stdin(
        ["sh", "-c", "sleep 60 & echo ok"],
        prompt="",
        cwd=str(tmp_path),
        env=dict(os.environ),
        timeout_seconds=30,
        on_spawn=lambda pid, pgid, st: spawned.update(pgid=pgid),
    )
    try:
        assert out.strip() == "ok"
        assert rc == 0
        assert timed_out is False
        # Without the sweep, the backgrounded sleep holds stdout open until the 30s timeout.
        assert time.monotonic() - t0 < 10
        assert _wait_group_dead(spawned["pgid"])
    finally:
        _force_kill_group(spawned["pgid"])


async def test_timeout_kills_whole_process_group(tmp_path: Path) -> None:
    spawned: dict[str, int] = {}
    rc, _out, _err, timed_out = await run_subprocess_with_stdin(
        ["sh", "-c", "sleep 60 & sleep 60"],
        prompt="",
        cwd=str(tmp_path),
        env=dict(os.environ),
        timeout_seconds=1,
        on_spawn=lambda pid, pgid, st: spawned.update(pgid=pgid),
    )
    try:
        assert timed_out is True
        assert rc is None
        assert _wait_group_dead(spawned["pgid"])
    finally:
        _force_kill_group(spawned["pgid"])


async def test_cancellation_kills_whole_process_group(tmp_path: Path) -> None:
    spawned: dict[str, int] = {}
    task = asyncio.create_task(
        run_subprocess_with_stdin(
            ["sh", "-c", "sleep 60 & sleep 60"],
            prompt="",
            cwd=str(tmp_path),
            env=dict(os.environ),
            timeout_seconds=60,
            on_spawn=lambda pid, pgid, st: spawned.update(pgid=pgid),
        )
    )
    await asyncio.sleep(1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    try:
        assert _wait_group_dead(spawned["pgid"])
    finally:
        _force_kill_group(spawned["pgid"])


async def test_on_spawn_failure_kills_the_reviewer(tmp_path: Path) -> None:
    spawned: dict[str, int] = {}

    def _boom(pid: int, pgid: int, st: str) -> None:
        spawned["pgid"] = pgid
        raise RuntimeError("ledger unavailable")

    with pytest.raises(RuntimeError, match="ledger unavailable"):
        await run_subprocess_with_stdin(
            ["sleep", "60"],
            prompt="",
            cwd=str(tmp_path),
            env=dict(os.environ),
            timeout_seconds=60,
            on_spawn=_boom,
        )
    try:
        assert _wait_group_dead(spawned["pgid"])
    finally:
        _force_kill_group(spawned["pgid"])


def _pid_alive(pid: int) -> bool:
    """Alive and not a zombie."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                data = f.read()
            return data[data.rfind(b")") + 2 : data.rfind(b")") + 3] != b"Z"
        except OSError:
            return False
    return True


def _wait_pid_dead(pid: int, timeout: float = 8.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


needs_setsid = pytest.mark.skipif(
    not sys.platform.startswith("linux") or subprocess.run(["sh", "-c", "command -v setsid"], capture_output=True).returncode != 0,
    reason="needs Linux subreaper and setsid(1)",
)


@needs_setsid
async def test_descendant_that_leaves_the_group_is_killed_after_reviewer_exits(tmp_path: Path) -> None:
    t0 = time.monotonic()
    rc, out, _err, timed_out = await run_subprocess_with_stdin(
        ["sh", "-c", "setsid sleep 60 & echo $!"],
        prompt="",
        cwd=str(tmp_path),
        env=dict(os.environ),
        timeout_seconds=30,
    )
    escaped = int(out.strip().splitlines()[0])
    try:
        assert rc == 0 and timed_out is False
        assert time.monotonic() - t0 < 10, "escaped descendant held stdout open"
        assert _wait_pid_dead(escaped), "descendant in its own session survived"
    finally:
        if _pid_alive(escaped):
            os.kill(escaped, signal.SIGKILL)


@needs_setsid
async def test_descendant_that_leaves_the_group_is_killed_on_timeout(tmp_path: Path) -> None:
    pid_file = tmp_path / "escaped.pid"
    rc, _out, _err, timed_out = await run_subprocess_with_stdin(
        ["sh", "-c", f"setsid sleep 60 & echo $! > {pid_file}; sleep 60"],
        prompt="",
        cwd=str(tmp_path),
        env=dict(os.environ),
        timeout_seconds=1,
    )
    escaped = int(pid_file.read_text().strip())
    try:
        assert timed_out is True and rc is None
        assert _wait_pid_dead(escaped), "descendant in its own session survived the timeout kill"
    finally:
        if _pid_alive(escaped):
            os.kill(escaped, signal.SIGKILL)


def test_safe_killpg_kills_group_whose_leader_already_exited() -> None:
    leader = subprocess.Popen(["sh", "-c", "sleep 60 & sleep 0.5"], start_new_session=True)
    start = get_proc_start_time(leader.pid) or ""
    leader.wait(timeout=10)
    try:
        assert _live_group_members(leader.pid), "the backgrounded sleep should outlive its leader"
        # Leader fully reaped: without proof the row is recent, the pgid may have been reissued.
        assert safe_killpg(leader.pid, leader.pid, start, grace_s=0.5) is False
        assert _live_group_members(leader.pid)
        assert safe_killpg(leader.pid, leader.pid, start, grace_s=0.5, orphan_group_ok=True) is True
        assert _wait_group_dead(leader.pid)
    finally:
        _force_kill_group(leader.pid)


def test_reviewer_dies_when_server_is_sigkilled(tmp_path: Path) -> None:
    parent_src = textwrap.dedent(
        """
        import asyncio, os
        from high_council.server.providers.base import run_subprocess_with_stdin

        def on_spawn(pid, pgid, st):
            print(pgid, flush=True)

        asyncio.run(run_subprocess_with_stdin(
            ["sh", "-c", "sleep 60 & sleep 60"], prompt="", cwd=os.getcwd(),
            env=dict(os.environ), timeout_seconds=120, on_spawn=on_spawn))
        """
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_src], stdout=subprocess.PIPE, text=True, cwd=str(tmp_path)
    )
    assert parent.stdout is not None
    pgid = int(parent.stdout.readline().strip())
    try:
        time.sleep(0.5)
        assert _live_group_members(pgid), "reviewer group should be running before the kill"
        os.kill(parent.pid, signal.SIGKILL)
        parent.wait(timeout=10)
        assert _wait_group_dead(pgid), "reviewer outlived a SIGKILLed server"
    finally:
        _force_kill_group(pgid)
        if parent.poll() is None:
            parent.kill()


def test_supervisor_deadline_kills_reviewer_even_with_live_server(tmp_path: Path) -> None:
    r_fd, w_fd = os.pipe()
    try:
        t0 = time.monotonic()
        proc = subprocess.Popen(
            [
                sys.executable, "-I", SUPERVISOR_PATH,
                "--lifeline-fd", str(r_fd),
                "--deadline-seconds", "1",
                "--grace-seconds", "1",
                "--", "sh", "-c", "sleep 60 & sleep 60",
            ],
            pass_fds=(r_fd,),
            start_new_session=True,
            cwd=str(tmp_path),
        )
        try:
            rc = proc.wait(timeout=15)
            assert rc == 124
            assert time.monotonic() - t0 < 10
            assert _wait_group_dead(proc.pid)
        finally:
            _force_kill_group(proc.pid)
    finally:
        os.close(r_fd)
        os.close(w_fd)


def test_supervisor_escalates_to_sigkill_when_reviewer_ignores_sigterm(tmp_path: Path) -> None:
    r_fd, w_fd = os.pipe()
    try:
        proc = subprocess.Popen(
            [
                sys.executable, "-I", SUPERVISOR_PATH,
                "--lifeline-fd", str(r_fd),
                "--deadline-seconds", "120",
                "--grace-seconds", "1",
                "--", "sh", "-c", "trap '' TERM; sleep 60",
            ],
            pass_fds=(r_fd,),
            start_new_session=True,
            cwd=str(tmp_path),
        )
        try:
            time.sleep(0.8)
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=15)
            assert _wait_group_dead(proc.pid, timeout=6.0)
        finally:
            _force_kill_group(proc.pid)
    finally:
        os.close(r_fd)
        os.close(w_fd)


@pytest.mark.parametrize("how", ["sigterm", "stdin_eof"])
def test_mcp_server_exits_promptly(how: str, isolated_env: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "from high_council.server.mcp_server import main; main()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(isolated_env),
    )
    try:
        time.sleep(1.5)
        assert proc.poll() is None, "server should be serving stdio"
        t0 = time.monotonic()
        if how == "sigterm":
            proc.send_signal(signal.SIGTERM)
        else:
            assert proc.stdin is not None
            proc.stdin.close()
        assert proc.wait(timeout=10) == 0
        assert time.monotonic() - t0 < 5
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_safe_killpg_refuses_own_group_and_reserved_ids() -> None:
    me = os.getpid()
    assert safe_killpg(me, os.getpgrp(), get_proc_start_time(me) or "", grace_s=0.1) is False
    assert safe_killpg(0, 0, "x", grace_s=0.1) is False
    assert safe_killpg(1, 1, "x", grace_s=0.1) is False


# ---------------------------------------------------------------------------
# Plan §2.8: Phase 0 polish
# ---------------------------------------------------------------------------


async def test_timeout_kill_does_not_block_the_event_loop(tmp_path: Path) -> None:
    ticks = 0
    stop = asyncio.Event()

    async def ticker() -> None:
        nonlocal ticks
        while not stop.is_set():
            await asyncio.sleep(0.05)
            ticks += 1

    t = asyncio.create_task(ticker())
    try:
        t0 = time.monotonic()
        rc, _out, _err, timed_out = await run_subprocess_with_stdin(
            ["sh", "-c", "trap '' TERM; sleep 30"], prompt="", cwd=str(tmp_path), env=dict(os.environ),
            timeout_seconds=0.5,
        )
        elapsed = time.monotonic() - t0
    finally:
        stop.set()
        await t
    assert timed_out is True
    # The kill waits ~2 s for SIGTERM to escalate; the loop must keep running meanwhile.
    assert elapsed > 1.5
    assert ticks >= int((elapsed - 0.5) / 0.05 * 0.5), f"loop blocked: {ticks} ticks in {elapsed:.1f}s"


async def test_output_wait_is_bounded_after_the_child_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import high_council.server.providers.base as base

    # Bypass the supervisor (which would kill the straggler) to model a pipe held open after exit.
    monkeypatch.setattr(base, "build_supervised_argv", lambda cmd, **kw: list(cmd))
    t0 = time.monotonic()
    rc, out, _err, timed_out = await run_subprocess_with_stdin(
        ["sh", "-c", "sleep 30 & echo early; exit 0"], prompt="", cwd=str(tmp_path), env=dict(os.environ),
        timeout_seconds=20,
    )
    elapsed = time.monotonic() - t0
    try:
        assert timed_out is False and rc == 0
        assert elapsed < 6.0, f"waited {elapsed:.1f}s for a pipe a straggler held open"
    finally:
        subprocess.run(["pkill", "-f", "^sleep 30$"], check=False)


def test_ps_zombie_fallback_detects_an_unreaped_child() -> None:
    from high_council.server.providers.base import _ps_is_zombie

    child = subprocess.Popen(["true"])
    deadline = time.time() + 5
    while time.time() < deadline and not _ps_is_zombie(child.pid):
        time.sleep(0.05)
    assert _ps_is_zombie(child.pid) is True
    child.wait()
    live = subprocess.Popen(["sleep", "5"])
    try:
        assert _ps_is_zombie(live.pid) is False
    finally:
        live.kill()
        live.wait()


async def test_serve_exits_the_process_when_the_stdio_task_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    import high_council.server.mcp_server as ms

    codes: list[int] = []
    monkeypatch.setattr(ms.os, "_exit", lambda code: codes.append(code))

    class _BrokenMcp:
        async def run_stdio_async(self) -> None:
            raise RuntimeError("transport broke")

    class _Rt:
        inert = False

        class orchestrator:  # noqa: N801
            @staticmethod
            async def shutdown() -> None:
                return None

    await ms._serve(_BrokenMcp(), _Rt())  # type: ignore[arg-type]
    assert codes == [1]
