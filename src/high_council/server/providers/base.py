"""Provider protocol, clean env builder, PID-reuse-safe process helpers & canary cache keys."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence


def build_clean_env(backend: str, provider_env_cfg: Mapping[str, Any]) -> dict[str, str]:
    """Strict allow-list environment builder with per-backend passthrough + HIGH_COUNCIL_REVIEWER=1."""
    allow_vars = list(provider_env_cfg.get("allow_vars") or [])
    extra_by_backend = provider_env_cfg.get("extra_passthrough_by_backend") or {}
    extra_vars = list(extra_by_backend.get(backend) or [])
    env: dict[str, str] = {}
    for var in allow_vars + extra_vars:
        if isinstance(var, str) and var in os.environ:
            env[var] = os.environ[var]
    env["HIGH_COUNCIL_REVIEWER"] = "1"
    return env


def get_proc_start_time(pid: int) -> str | None:
    """Return stable OS process start identifier for PID-reuse-safe killpg.

    Linux: parses /proc/<pid>/stat slicing strictly after rfind(')') (field 22 starttime).
    macOS/BSD: runs `LC_ALL=C TZ=UTC ps -o lstart= -p <pid>`.
    """
    if pid <= 0:
        return None
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
                data = f.read()
            rparen = data.rfind(")")
            if rparen < 0:
                return None
            fields = data[rparen + 2 :].split()
            if len(fields) <= 19:
                return None
            return fields[19]
        except OSError:
            return None
    try:
        env = os.environ.copy()
        env["LC_ALL"] = "C"
        env["TZ"] = "UTC"
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            text=True,
            capture_output=True,
            env=env,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        val = proc.stdout.strip()
        return val or None
    except (OSError, subprocess.SubprocessError):
        return None


def _ps_is_zombie(pid: int) -> bool:
    """Portable zombie check via ``ps -o stat=`` (macOS has no /proc)."""
    try:
        out = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return out.strip().upper().startswith("Z")


def _is_zombie(pid: int) -> bool:
    """An exited-but-unreaped process is dead for liveness purposes."""
    if not sys.platform.startswith("linux"):
        return _ps_is_zombie(pid)
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
    except OSError:
        return False
    rparen = data.rfind(")")
    return rparen >= 0 and data[rparen + 2 : rparen + 3] == "Z"


def is_pid_alive_with_start_time(pid: int, expected_start_time: str) -> bool:
    if pid <= 0 or not expected_start_time:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    current = get_proc_start_time(pid)
    if current is None or current != expected_start_time:
        return False
    return not _is_zombie(pid)


def _is_protected_pgid(pgid: int) -> bool:
    """Never signal pgid 0/1 (0 means "my own group") or the server's own group (the host harness)."""
    if pgid <= 1:
        return True
    try:
        return pgid == os.getpgrp()
    except OSError:
        return True


def _kill_group_of_dead_leader(
    pid: int, pgid: int, expected_start_time: str, *, leader_gone_ok: bool
) -> bool:
    """The recorded leader is dead; SIGKILL members it may have left in its group.

    * Leader still a zombie with the recorded start time: strong proof the group is ours
      (its pid, hence the pgid, cannot have been reissued). Always allowed.
    * Leader fully gone: the pgid is ours only while members it left keep it reserved; after
      our group emptied, the number may have been reissued to an unrelated group. Allowed only
      when the caller knows the row is recent (`leader_gone_ok`), never for old crash rows.
    * Start time unknown, or pid now names a different process: refused.
    """
    if not expected_start_time:
        return False
    try:
        os.kill(pid, 0)
        exists = True
    except ProcessLookupError:
        exists = False
    except PermissionError:
        exists = True
    if exists:
        if get_proc_start_time(pid) != expected_start_time:
            return False  # pid reused by an unrelated process (or unverifiable): not provably ours
    elif not leader_gone_ok:
        return False
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return False
    except OSError:
        return False
    return True


def safe_killpg(
    pid: int,
    pgid: int,
    expected_start_time: str,
    grace_s: float = 5.0,
    *,
    orphan_group_ok: bool = False,
) -> bool:
    """PID-reuse-safe process-group termination (SIGTERM -> grace -> SIGKILL the whole group).

    The leader's (pid, start time) pair proves the group is ours. After the grace period the
    group is SIGKILLed unconditionally, so members that outlived the leader die too: while any
    member lives, the kernel cannot hand the group id to another process.

    If the leader is already dead, see _kill_group_of_dead_leader; pass `orphan_group_ok=True`
    only for rows known to be recent (an old crash row's pgid may have been reissued).
    """
    if pid <= 1 or _is_protected_pgid(pgid):
        return False
    if not is_pid_alive_with_start_time(pid, expected_start_time):
        return _kill_group_of_dead_leader(
            pid, pgid, expected_start_time, leader_gone_ok=orphan_group_ok
        )
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False

    deadline = time.monotonic() + max(0.1, grace_s)
    while time.monotonic() < deadline:
        if not is_pid_alive_with_start_time(pid, expected_start_time):
            break
        time.sleep(0.1)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        return False
    return True


# ----------------------------------------------------------------------
# Reviewer supervision (see supervisor.py)
# ----------------------------------------------------------------------

SUPERVISOR_PATH = str(Path(__file__).resolve().with_name("supervisor.py"))
# Supervisor hard deadline = caller timeout + this slack. The caller's own timeout (and agy's
# --print-timeout) fire first; the supervisor deadline only matters if the server is wedged.
SUPERVISOR_DEADLINE_SLACK_S = 45.0
SUPERVISOR_GRACE_S = 2.0
# How long the server lets a supervisor finish its own kill sequence (about poll + grace + 1 s)
# before SIGKILLing the group. Must stay above that bound, or descendants that left the group
# (which only the supervisor can find) would be orphaned.
REVIEWER_KILL_GRACE_S = 5.0

_lifeline_fds: tuple[int, int] | None = None
_lifeline_owner_pid: int | None = None


def _lifeline_read_fd() -> int:
    """Read end of this process's lifeline pipe (lazily created, one per server process).

    Only this process holds the write end (os.pipe() fds are non-inheritable). When the process
    exits for any reason, including SIGKILL, every supervisor sees EOF and kills its reviewer.
    """
    global _lifeline_fds, _lifeline_owner_pid
    if _lifeline_fds is None or _lifeline_owner_pid != os.getpid():
        _lifeline_fds = os.pipe()
        _lifeline_owner_pid = os.getpid()
    return _lifeline_fds[0]


def build_supervised_argv(
    cmd: Sequence[str],
    *,
    lifeline_fd: int,
    deadline_s: float,
    grace_s: float = SUPERVISOR_GRACE_S,
) -> list[str]:
    python = sys.executable or "python3"
    return [
        python,
        "-I",
        SUPERVISOR_PATH,
        "--lifeline-fd",
        str(int(lifeline_fd)),
        "--deadline-seconds",
        f"{float(deadline_s):.1f}",
        "--grace-seconds",
        f"{float(grace_s):.1f}",
        "--",
        *cmd,
    ]


def compute_canary_cache_key(
    *,
    backend: str,
    cli_version: str,
    binary_realpath: str,
    argv_template: Sequence[str],
    normalized_settings_json: str,
    tool_config: str,
) -> str:
    h = hashlib.sha256()
    payload = json.dumps(
        {
            "backend": backend,
            "cli_version": cli_version,
            "binary_realpath": binary_realpath,
            "argv_template": list(argv_template),
            "settings": normalized_settings_json,
            "tool_config": tool_config,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    h.update(payload.encode("utf-8"))
    return h.hexdigest()


class BinaryVersionCache:
    """Per-round os.stat (realpath, mtime_ns, size) drift check caching `<cli> --version`."""

    def __init__(self) -> None:
        self._cache: dict[str, tuple[str, int, int, str]] = {}

    def resolve(self, binary_name: str) -> tuple[str | None, str]:
        found = shutil.which(binary_name)
        if not found:
            return None, ""
        real = os.path.realpath(found)
        try:
            st = os.stat(real)
        except OSError:
            return None, ""
        cached = self._cache.get(binary_name)
        if cached and cached[0] == real and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
            return real, cached[3]
        try:
            proc = subprocess.run(
                [real, "--version"],
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
            )
            ver = (proc.stdout or proc.stderr or "").strip().splitlines()[0] if (proc.stdout or proc.stderr) else "unknown"
        except (OSError, subprocess.SubprocessError):
            ver = "unknown"
        self._cache[binary_name] = (real, st.st_mtime_ns, st.st_size, ver)
        return real, ver


_QUOTA_RESET_RE = re.compile(
    r"resets?\s+in\s+(?=\d)(?:(\d+)\s*h)?\s*(?:(\d+)\s*m(?!s))?\s*(?:(\d+)\s*s)?", re.IGNORECASE
)
_RETRY_AFTER_RE = re.compile(r"retry[-_\s]*after[:\s]+(\d+(?:\.\d+)?)", re.IGNORECASE)
_RATE_LIMIT_RE = re.compile(r"\brate[-_ ]?limit|\b429\b|\bquota\b|resource_exhausted", re.IGNORECASE)


def looks_rate_limited(text: str) -> bool:
    """Rate-limit or quota wording, with word boundaries ("generate" is not "rate")."""
    return bool(_RATE_LIMIT_RE.search(text or ""))


def parse_quota_reset_s(text: str) -> float | None:
    """Seconds until a quota resets, from ``Resets in 2h13m5s`` or ``retry-after: N`` (plan §2.3)."""
    t = text or ""
    m = _QUOTA_RESET_RE.search(t)
    if m and any(m.groups()):
        h, mi, se = (int(g) if g else 0 for g in m.groups())
        return float(h * 3600 + mi * 60 + se)
    m2 = _RETRY_AFTER_RE.search(t)
    if m2:
        try:
            return float(m2.group(1))
        except ValueError:
            return None
    return None


@dataclass
class ProviderResult:
    status: str  # MemberStatus enum string
    verdict: str | None = None
    summary: str = ""
    findings: list[dict[str, Any]] = field(default_factory=list)
    prior_finding_verdicts: list[dict[str, Any]] = field(default_factory=list)
    provider_session_id: str | None = None
    duration_s: float = 0.0
    input_tokens: int | None = None
    output_tokens: int | None = None
    thinking_tokens: int | None = None
    cost_usd: float | None = None
    retry_after_s: float | None = None
    error_text: str | None = None
    raw_json: str | None = None
    init_tools: list[str] = field(default_factory=list)


@dataclass
class CanaryOutcome:
    outcome: str  # "PASSED" | "CANARY_INCONCLUSIVE" | "CANARY_FAILED"
    details: str = ""
    leaks: dict[str, bool] = field(default_factory=dict)
    files_created: dict[str, bool] = field(default_factory=dict)
    denied_vectors: int = 0
    unexpected_tools: list[str] = field(default_factory=list)


SpawnCallback = Callable[[int, int, str], None]


class CouncilProvider(Protocol):
    backend_name: str
    binary_name: str

    def canary_cache_info(
        self, workspace_root: str, cfg: Mapping[str, Any]
    ) -> tuple[str, str, str | None]:
        """Return (cache_key, cli_version, binary_realpath)."""
        ...

    async def run_review(
        self,
        *,
        member: Mapping[str, Any],
        prompt: str,
        schema_path: Path,
        effort: str,
        workspace_root: str,
        cfg: Mapping[str, Any],
        timeout_seconds: int,
        on_spawn: SpawnCallback | None = None,
    ) -> ProviderResult:
        ...

    async def run_canary(
        self,
        *,
        cfg: Mapping[str, Any],
        timeout_seconds: int = 90,
    ) -> CanaryOutcome:
        ...


# After the supervisor exits, its pipes get this long to drain (plan §2.8).
PIPE_DRAIN_GRACE_S = 2.0


async def _kill_group_async(pid: int, pgid: int, start_time: str) -> None:
    """``safe_killpg`` off the event loop: its grace wait would otherwise block every other
    round for up to the grace period (plan §2.8). If we are cancelled meanwhile, kill now."""
    fut = asyncio.ensure_future(
        asyncio.to_thread(safe_killpg, pid, pgid, start_time, grace_s=REVIEWER_KILL_GRACE_S)
    )
    try:
        await asyncio.shield(fut)
    except asyncio.CancelledError:
        safe_killpg(pid, pgid, start_time, grace_s=0.0)
        raise


async def run_subprocess_with_stdin(
    cmd: Sequence[str],
    *,
    prompt: str,
    cwd: str,
    env: Mapping[str, str],
    timeout_seconds: float,
    on_spawn: SpawnCallback | None = None,
) -> tuple[int | None, str, str, bool]:
    """Run a reviewer CLI under the supervisor, pipe the prompt on stdin, enforce a monotonic timeout.

    The supervisor leads a new process group containing the reviewer and everything it spawns.
    Guarantees: the group is killed on timeout, cancellation or any exception; it dies with this
    process even on SIGKILL (lifeline pipe); it is killed by the supervisor's own hard deadline
    if this event loop wedges; leftover grandchildren are killed when the reviewer exits.
    """
    lifeline_fd = _lifeline_read_fd()
    supervised = build_supervised_argv(
        cmd,
        lifeline_fd=lifeline_fd,
        deadline_s=float(timeout_seconds) + SUPERVISOR_DEADLINE_SLACK_S,
    )
    proc = await asyncio.create_subprocess_exec(
        *supervised,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=dict(env),
        start_new_session=True,
        pass_fds=(lifeline_fd,),
    )
    pid = proc.pid
    pgid = pid  # start_new_session=True: the supervisor is the session and group leader
    start_time = get_proc_start_time(pid) or ""

    def _decode(b: bytes | None) -> str:
        return (b or b"").decode("utf-8", errors="replace")

    loop = asyncio.get_running_loop()
    comm: asyncio.Future[tuple[bytes, bytes]] | None = None
    exited: asyncio.Future[int] | None = None
    try:
        if on_spawn is not None:
            on_spawn(pid, pgid, start_time)
        deadline = loop.time() + float(timeout_seconds)
        comm = asyncio.ensure_future(proc.communicate(prompt.encode("utf-8")))
        exited = asyncio.ensure_future(proc.wait())
        await asyncio.wait({comm, exited}, timeout=timeout_seconds, return_when=asyncio.FIRST_COMPLETED)
        if not comm.done() and exited.done():
            # The supervisor exited but a pipe is still open: drain briefly, never until the
            # timeout (plan §2.8).
            await asyncio.wait({comm}, timeout=max(0.0, min(PIPE_DRAIN_GRACE_S, deadline - loop.time())))
            if not comm.done():
                comm.cancel()
                await asyncio.gather(comm, return_exceptions=True)
                return proc.returncode, "", "Reviewer exited but its output pipe stayed open; output discarded.", False
        if comm.done():
            out_b, err_b = comm.result()
            return proc.returncode, _decode(out_b), _decode(err_b), False
        # Timed out.
        comm.cancel()
        await asyncio.gather(comm, return_exceptions=True)
        await _kill_group_async(pid, pgid, start_time)
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            return None, _decode(out_b), _decode(err_b), True
        except Exception:
            return None, "", "Process timed out", True
    finally:
        for fut in (comm, exited):
            if fut is not None and not fut.done():
                fut.cancel()
        # Any path that leaves the reviewer running (cancellation, on_spawn or pipe errors,
        # a failed post-timeout read) kills the whole group before control leaves here.
        if proc.returncode is None:
            await _kill_group_async(pid, pgid, start_time)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except BaseException:
                pass
