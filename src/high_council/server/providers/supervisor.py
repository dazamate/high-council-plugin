"""Reviewer process supervisor: ties a reviewer CLI's lifetime to the MCP server that started it.

Usage (built by ``base.build_supervised_argv``; never invoked by hand)::

    python3 -I supervisor.py --lifeline-fd N --deadline-seconds S --grace-seconds G -- CMD [ARGS...]

The server starts this script in a new session, so the supervisor leads its own process
group. It runs CMD as a child in that same group and kills the WHOLE group when:

* the server dies by any means, including SIGKILL. The server holds the only write end of
  the lifeline pipe; the kernel closes it on exit, so the read end here reaches EOF;
* the hard wall-clock deadline passes. This is a backstop for a wedged server event loop;
  the server's own timeout normally fires first;
* the supervisor receives SIGTERM, SIGHUP or SIGINT. It stays alive until the group is gone,
  so the server's leader-liveness check never mistakes "supervisor exited" for "group dead".

"Whole group" means every process the supervisor is responsible for: members of its process
group plus, on Linux, every descendant in its process tree. The supervisor is a child
subreaper (PR_SET_CHILD_SUBREAPER), so a descendant that leaves the group (setsid, double fork)
is reparented to it when orphaned and is still found and killed. On other platforms only group
members and still-parented descendants are covered.

When CMD exits on its own, anything it left behind (for example grandchildren that would keep
stdout open and stall the server's read until timeout) is killed, then the supervisor exits
with CMD's exit status (128+N when CMD died from signal N).

The supervisor never writes to stdout or stderr: both belong to the reviewer, and the
providers classify errors by substrings of stderr.

Stdlib-only and Python >= 3.9 compatible.
"""
from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time

POLL_SECONDS = 0.2
EXIT_USAGE = 2
EXIT_DEADLINE = 124
EXIT_SPAWN_FAILED = 127
EXIT_LIFELINE_LOST = 129
EXIT_INTERNAL = 70

_stop_signal = 0


def _on_stop_signal(signum, _frame):  # type: ignore[no-untyped-def]
    global _stop_signal
    _stop_signal = signum


def _parse_args(argv):  # type: ignore[no-untyped-def]
    lifeline_fd = -1
    deadline_s = 0.0
    grace_s = 2.0
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            return lifeline_fd, deadline_s, grace_s, list(argv[i + 1 :])
        if i + 1 >= len(argv):
            break
        if arg == "--lifeline-fd":
            lifeline_fd = int(argv[i + 1])
        elif arg == "--deadline-seconds":
            deadline_s = float(argv[i + 1])
        elif arg == "--grace-seconds":
            grace_s = float(argv[i + 1])
        else:
            break
        i += 2
    return None


def _child_preexec(supervisor_pid):  # type: ignore[no-untyped-def]
    """Linux: SIGKILL the reviewer if the supervisor itself is killed outright."""

    def _preexec():  # type: ignore[no-untyped-def]
        try:
            import ctypes

            libc = ctypes.CDLL(None, use_errno=True)
            pr_set_pdeathsig = 1
            libc.prctl(pr_set_pdeathsig, int(signal.SIGKILL), 0, 0, 0)
        except Exception:
            pass
        if os.getppid() != supervisor_pid:
            os._exit(EXIT_LIFELINE_LOST)

    return _preexec


def _set_child_subreaper():  # type: ignore[no-untyped-def]
    """Linux: orphaned descendants reparent to us, even those that left our process group
    (setsid, double fork), so every process the reviewer starts stays in our tree."""
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        pr_set_child_subreaper = 36
        libc.prctl(pr_set_child_subreaper, 1, 0, 0, 0)
    except Exception:
        pass


def _process_table():  # type: ignore[no-untyped-def]
    """[(pid, ppid, pgid, is_zombie)] for every visible process."""
    rows = []
    if sys.platform.startswith("linux"):
        try:
            names = os.listdir("/proc")
        except OSError:
            return rows
        for name in names:
            if not name.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % name, "rb") as f:
                    data = f.read()
            except OSError:
                continue
            fields = data[data.rfind(b")") + 2 :].split()
            if len(fields) < 3:
                continue
            try:
                rows.append((int(name), int(fields[1]), int(fields[2]), fields[0] == b"Z"))
            except ValueError:
                continue
        return rows
    try:
        out = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid=,pgid=,stat="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return rows
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4 or not (parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit()):
            continue
        rows.append((int(parts[0]), int(parts[1]), int(parts[2]), "Z" in parts[3]))
    return rows


def _kill_targets(pgid):  # type: ignore[no-untyped-def]
    """Every live process we are responsible for, except ourselves: members of our process
    group plus all descendants in our process tree (which, as a subreaper, includes orphans
    that left the group). Zombies are excluded: they are already dead."""
    me = os.getpid()
    table = _process_table()
    children = {}
    for pid, ppid, _pg, _z in table:
        children.setdefault(ppid, []).append(pid)
    descendants = set()
    stack = [me]
    while stack:
        for kid in children.get(stack.pop(), ()):
            if kid not in descendants:
                descendants.add(kid)
                stack.append(kid)
    return [
        pid
        for pid, _ppid, pg, zombie in table
        if pid != me and not zombie and (pg == pgid or pid in descendants)
    ]


def _group_members(pgid):  # type: ignore[no-untyped-def]
    """Kept for callers/tests: live processes we must kill (group members and descendants)."""
    return _kill_targets(pgid)


def _kill_pids(pids, sig):  # type: ignore[no-untyped-def]
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


def _sigkill_until_gone(pgid, rounds=10):  # type: ignore[no-untyped-def]
    """SIGKILL every target, re-scanning: killing a parent can reparent its children to us."""
    for _ in range(rounds):
        left = _kill_targets(pgid)
        if not left:
            return
        _kill_pids(left, signal.SIGKILL)
        time.sleep(0.05)


def _terminate_group(pgid, child, grace_s):  # type: ignore[no-untyped-def]
    """SIGTERM the group and every descendant, wait up to grace, then SIGKILL survivors.

    Bounded by about POLL_SECONDS + grace_s + 0.5 s; the server waits longer than that
    before SIGKILLing us, so we always get to finish killing out-of-group descendants."""
    try:
        os.killpg(pgid, signal.SIGTERM)  # our own handler only records it
    except OSError:
        pass
    _kill_pids(_kill_targets(pgid), signal.SIGTERM)
    end = time.monotonic() + max(0.1, grace_s)
    while time.monotonic() < end:
        if child.poll() is not None and not _kill_targets(pgid):
            return
        time.sleep(0.05)
    _sigkill_until_gone(pgid)
    if child.poll() is None:
        try:
            child.kill()
        except OSError:
            pass
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def _sweep_stragglers(pgid):  # type: ignore[no-untyped-def]
    """After a normal reviewer exit, kill anything it left behind (group or tree)."""
    left = _kill_targets(pgid)
    if not left:
        return
    _kill_pids(left, signal.SIGTERM)
    end = time.monotonic() + 0.5
    while time.monotonic() < end:
        if not _kill_targets(pgid):
            return
        time.sleep(0.05)
    _sigkill_until_gone(pgid)


def _lifeline_lost(lifeline_fd):  # type: ignore[no-untyped-def]
    """Block up to POLL_SECONDS; True once the server's end of the lifeline has closed."""
    try:
        ready, _, _ = select.select([lifeline_fd], [], [], POLL_SECONDS)
    except (OSError, ValueError):
        return True  # fd unusable: fail safe rather than run unsupervised
    if not ready:
        return False
    try:
        data = os.read(lifeline_fd, 1)
    except OSError:
        return True
    return not data


def _exit_code(returncode):  # type: ignore[no-untyped-def]
    if returncode is None:
        return EXIT_INTERNAL
    if returncode < 0:
        return 128 + (-returncode)
    return returncode


def main(argv):  # type: ignore[no-untyped-def]
    parsed = _parse_args(argv)
    if parsed is None or not parsed[3]:
        return EXIT_USAGE
    lifeline_fd, deadline_s, grace_s, cmd = parsed

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, _on_stop_signal)

    me = os.getpid()
    pgid = os.getpgrp()
    preexec = None
    if sys.platform.startswith("linux"):
        _set_child_subreaper()
        preexec = _child_preexec(me)
    try:
        # stdin/stdout/stderr are inherited; close_fds keeps the lifeline out of the reviewer.
        child = subprocess.Popen(cmd, preexec_fn=preexec)
    except OSError:
        return EXIT_SPAWN_FAILED

    try:
        devnull = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull, 0)
        os.close(devnull)
    except OSError:
        pass

    deadline = time.monotonic() + deadline_s if deadline_s > 0 else None
    parent_pid = os.getppid()
    reason = ""
    try:
        while True:
            if child.poll() is not None:
                break
            if _stop_signal:
                reason = "signal"
                break
            if deadline is not None and time.monotonic() >= deadline:
                reason = "deadline"
                break
            if os.getppid() != parent_pid:
                reason = "lifeline"
                break
            if lifeline_fd >= 0:
                if _lifeline_lost(lifeline_fd):
                    reason = "lifeline"
                    break
            else:
                time.sleep(POLL_SECONDS)
    except BaseException:
        _terminate_group(pgid, child, grace_s)
        return EXIT_INTERNAL

    if reason:
        _terminate_group(pgid, child, grace_s)
        if reason == "deadline":
            return EXIT_DEADLINE
        if reason == "signal":
            return 128 + int(_stop_signal or signal.SIGTERM)
        return EXIT_LIFELINE_LOST

    _sweep_stragglers(pgid)
    return _exit_code(child.returncode)


if __name__ == "__main__":
    try:
        code = main(sys.argv[1:])
    except BaseException:
        code = EXIT_INTERNAL
    os._exit(code)
