"""Project code review (`kind: "code_review"`, plan §3): scope safety, enumeration, changed set.

Stdlib only. Every git call runs from the workspace root with an argv list, a scrubbed environment
and a timeout, and none of them reads worktree content through git: the only subcommands used are
``rev-parse``, ``config``, ``ls-files``, ``ls-tree``, ``check-attr``, ``cat-file --batch`` and
``log``, none of which runs a filter driver. Worktree bytes are read by Python, and the git blob id
used for the changed-set comparison is computed here from those raw bytes.
"""
from __future__ import annotations

import difflib
import hashlib
import os
import posixpath
import re
import stat as stat_mod
import subprocess
import time
import zlib
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from high_council.core.pathmatch import is_high_risk_path, is_secret_path, is_within_dir

GIT_TIMEOUT_S = 10.0
TEXT_SNIFF_BYTES = 8192

SCOPE_KEYS = frozenset({"paths", "diff_base", "focus", "max_files", "include_unchanged"})
MAX_SCOPE_PATHS = 64
MAX_SCOPE_PATH_CHARS = 1024
MAX_FOCUS_CHARS = 4000
MAX_DIFF_BASE_CHARS = 256

CODE_REVIEW_DEFAULTS: dict[str, Any] = {
    "max_bytes_per_member": 102400,
    "max_manifest_files": 200,
    "max_scope_files": 5000,
    "max_file_bytes": 2097152,
    "git_timeout_s": 30,
}

# Variables that would point git at another repository, index, config or diff program.
_SCRUBBED_GIT_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_EXTERNAL_DIFF",
    "GIT_ATTR_SOURCE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
# Only these subcommands accept diff options; ls-files/ls-tree/cat-file/check-attr reject them
# and rev-parse would echo them back as arguments.
_DIFF_SUBCOMMANDS = frozenset({"log", "diff-tree"})
# Command-line -c wins over repo config, so a repo-level protocol.ext.allow=always is overridden.
_NO_TRANSPORT_ARGS = tuple(
    arg
    for proto in ("ext", "file", "ssh", "git", "http", "https")
    for arg in ("-c", f"protocol.{proto}.allow=never")
) + ("-c", "protocol.allow=never")
_FILTER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")

_CONTROL_RE = re.compile(r"[\x00-\x20\x7f]")

WALK_IGNORED_DIRS = frozenset(
    {
        ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".nox",
        ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build", "target", ".idea",
        ".next", ".cache", ".gradle", ".terraform",
    }
)
DENYLISTED_EXTENSIONS = frozenset(
    {
        # images
        ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".tif", ".tiff", ".psd", ".heic", ".avif",
        # archives
        ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".7z", ".rar", ".jar", ".war", ".whl", ".egg",
        # fonts
        ".ttf", ".otf", ".woff", ".woff2", ".eot",
        # compiled objects
        ".o", ".a", ".so", ".dylib", ".dll", ".exe", ".pyc", ".pyo", ".class", ".wasm", ".obj", ".lib",
        # databases
        ".db", ".sqlite", ".sqlite3", ".mdb", ".parquet",
        # media and documents
        ".mp3", ".mp4", ".mov", ".avi", ".wav", ".flac", ".ogg", ".pdf",
    }
)
LOCKFILE_BASENAMES = frozenset(
    {
        "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
        "poetry.lock", "uv.lock", "Pipfile.lock", "Cargo.lock", "Gemfile.lock", "composer.lock",
        "go.sum", "flake.lock", "mix.lock", "Podfile.lock", "pubspec.lock",
    }
)
_MINIFIED_RE = re.compile(r"\.min\.(?:js|mjs|cjs|css)$|\.js\.map$|\.css\.map$", re.IGNORECASE)


class CodeReviewInputError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class GitError(RuntimeError):
    pass


class GitTimeout(GitError):
    pass


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Scope:
    paths: tuple[str, ...] = (".",)
    diff_base: str | None = None
    focus: str | None = None
    max_files: int | None = None
    include_unchanged: bool = False

    def to_json_obj(self) -> dict[str, Any]:
        return {
            "paths": list(self.paths),
            "diff_base": self.diff_base,
            "focus": self.focus,
            "max_files": self.max_files,
            "include_unchanged": self.include_unchanged,
        }


def _bad(msg: str) -> CodeReviewInputError:
    return CodeReviewInputError("INVALID_INPUT", msg)


def _normalize_scope_path(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise _bad("scope.paths entries must be non-empty strings.")
    if len(raw) > MAX_SCOPE_PATH_CHARS or "\x00" in raw or any(ord(ch) < 0x20 for ch in raw):
        raise _bad(f"scope.paths entry is too long or has control characters: {raw[:80]!r}")
    if raw.startswith(":"):
        raise _bad(f"scope.paths entry uses pathspec magic, which is not allowed: {raw[:80]!r}")
    if raw.startswith("-"):
        raise _bad(f"scope.paths entry may not start with '-': {raw[:80]!r}")
    if any(ch in raw for ch in "*?"):
        # Pathspecs are literal (GIT_LITERAL_PATHSPECS): ls-tree never expands globs, so a glob
        # would match nothing or misclassify every file.
        raise _bad(f"scope.paths takes directories or files, not glob patterns: {raw[:80]!r}")
    p = raw.replace("\\", "/")
    if p.startswith("/") or re.match(r"^[A-Za-z]:/", p):
        raise _bad(f"scope.paths entries must be workspace-relative: {raw[:80]!r}")
    norm = posixpath.normpath(p)
    if norm == ".." or norm.startswith("../"):
        raise _bad(f"scope.paths entry escapes the workspace: {raw[:80]!r}")
    return norm


def validate_scope(raw: Mapping[str, Any] | None) -> Scope:
    """Validate a ``code_review`` scope object. Raises ``CodeReviewInputError(INVALID_INPUT)``."""
    if raw is None:
        return Scope()
    if not isinstance(raw, Mapping):
        raise _bad("scope must be an object.")
    unknown = sorted(set(raw) - SCOPE_KEYS)
    if unknown:
        raise _bad(f"Unknown scope keys: {unknown}. Allowed: {sorted(SCOPE_KEYS)}.")

    paths_raw = raw.get("paths", ["."])
    if paths_raw is None:
        paths_raw = ["."]
    if not isinstance(paths_raw, list) or not paths_raw:
        raise _bad("scope.paths must be a non-empty list of workspace-relative paths.")
    if len(paths_raw) > MAX_SCOPE_PATHS:
        raise _bad(f"scope.paths has more than {MAX_SCOPE_PATHS} entries.")
    paths = tuple(dict.fromkeys(_normalize_scope_path(p) for p in paths_raw))

    diff_base = raw.get("diff_base")
    if diff_base is not None:
        if not isinstance(diff_base, str) or not diff_base:
            raise _bad("scope.diff_base must be a non-empty string.")
        if diff_base.startswith("-") or _CONTROL_RE.search(diff_base) or len(diff_base) > MAX_DIFF_BASE_CHARS:
            raise _bad("scope.diff_base must not start with '-', contain whitespace or control characters, "
                       f"or exceed {MAX_DIFF_BASE_CHARS} characters.")

    focus = raw.get("focus")
    if focus is not None:
        if not isinstance(focus, str):
            raise _bad("scope.focus must be a string.")
        if len(focus) > MAX_FOCUS_CHARS:
            raise _bad(f"scope.focus exceeds {MAX_FOCUS_CHARS} characters.")
        focus = focus.strip() or None

    max_files = raw.get("max_files")
    if max_files is not None:
        if not isinstance(max_files, int) or isinstance(max_files, bool) or max_files < 1:
            raise _bad("scope.max_files must be an integer >= 1.")

    include_unchanged = raw.get("include_unchanged", False)
    if not isinstance(include_unchanged, bool):
        raise _bad("scope.include_unchanged must be a boolean.")

    return Scope(
        paths=paths,
        diff_base=diff_base,
        focus=focus,
        max_files=max_files,
        include_unchanged=include_unchanged,
    )


def code_review_settings(cfg: Mapping[str, Any]) -> dict[str, Any]:
    """The ``code_review`` config block with defaults filled in and sizes floored at 1."""
    raw = cfg.get("code_review") if isinstance(cfg.get("code_review"), Mapping) else {}
    out = dict(CODE_REVIEW_DEFAULTS)
    for k, default in CODE_REVIEW_DEFAULTS.items():
        v = raw.get(k) if raw else None
        if isinstance(v, int) and not isinstance(v, bool) and v >= 1:
            out[k] = v
        else:
            out[k] = default
    return out


# ---------------------------------------------------------------------------
# Git runner
# ---------------------------------------------------------------------------


def _scrubbed_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_GIT_ENV}
    for k in list(env):
        if k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            env.pop(k, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    # A partial clone would lazily fetch missing blobs through the repo's remote, which can be a
    # repo-configured transport command (ext::). No call here may touch the network.
    env["GIT_NO_LAZY_FETCH"] = "1"
    # scope.paths are literal paths: ls-files must not expand [..] while ls-tree does not.
    env["GIT_LITERAL_PATHSPECS"] = "1"
    env["LC_ALL"] = "C"
    return env


class GitRunner:
    """Runs git with a fixed safe prefix. ``calls`` records each argv (for tests and audits)."""

    def __init__(self, cwd: str, timeout_s: float = GIT_TIMEOUT_S) -> None:
        self.cwd = cwd
        self.timeout_s = timeout_s
        self.calls: list[list[str]] = []
        self.disclosures: dict[str, list[str]] = {}
        self._filter_args: list[str] | None = None

    def _disclose(self, code: str, detail: str) -> None:
        self.disclosures.setdefault(code, []).append(detail)

    def _neutralizers(self) -> list[str]:
        """``-c filter.<n>.clean= ...`` for every configured filter name (defence in depth: no call
        used here runs a filter anyway)."""
        if self._filter_args is not None:
            return self._filter_args
        self._filter_args = []
        try:
            out = self._exec(["config", "--null", "--name-only", "--get-regexp", r"^filter\."], check=False)
        except GitError:
            return self._filter_args
        names: list[str] = []
        for key in out.split(b"\0"):
            k = key.decode("utf-8", "replace").strip()
            if not k.startswith("filter.") or k.count(".") < 2:
                continue
            name = k[len("filter."): k.rfind(".")]
            if name in names:
                continue
            if not _FILTER_NAME_RE.match(name):
                self._disclose("filter_name_skipped", name[:80])
                continue
            names.append(name)
        for n in names:
            self._filter_args += [
                "-c", f"filter.{n}.clean=",
                "-c", f"filter.{n}.smudge=",
                "-c", f"filter.{n}.process=",
                "-c", f"filter.{n}.required=false",
            ]
        return self._filter_args

    def _argv(self, args: Sequence[str], *, neutralize: bool) -> list[str]:
        sub, rest = args[0], list(args[1:])
        extra: list[str] = []
        if sub in _DIFF_SUBCOMMANDS:
            extra = ["--no-ext-diff", "--no-textconv"]
            if sub == "log":
                extra.append("--no-show-signature")
        prefix = ["git", "--no-pager", "-c", "core.fsmonitor=false", *_NO_TRANSPORT_ARGS]
        if neutralize:
            prefix += self._neutralizers()
        return prefix + [sub] + extra + rest

    def _exec(self, args: Sequence[str], *, input: bytes | None = None, check: bool = True,
              neutralize: bool = False) -> bytes:
        argv = self._argv(args, neutralize=neutralize)
        self.calls.append(argv)
        try:
            proc = subprocess.run(
                argv,
                cwd=self.cwd,
                env=_scrubbed_env(),
                input=input if input is not None else b"",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitTimeout(f"git {args[0]} timed out after {self.timeout_s:.0f}s") from exc
        except OSError as exc:
            raise GitError(f"git could not run: {exc}") from exc
        if check and proc.returncode != 0:
            raise GitError(proc.stderr.decode("utf-8", "replace").strip()[:500] or f"git {args[0]} failed")
        return proc.stdout

    def run(self, args: Sequence[str], *, input: bytes | None = None, check: bool = True) -> bytes:
        return self._exec(args, input=input, check=check, neutralize=args[0] != "config")

    def try_run(self, args: Sequence[str], *, input: bytes | None = None) -> bytes | None:
        try:
            return self.run(args, input=input)
        except GitError:
            return None


def git_toplevel(workspace_root: str) -> str | None:
    g = GitRunner(workspace_root)
    out = g.try_run(["rev-parse", "--show-toplevel"])
    if not out:
        return None
    return out.decode("utf-8", "replace").strip() or None


def resolve_diff_base(workspace_root: str, raw: str | None) -> str:
    """Resolve ``diff_base`` to a commit SHA. Only that SHA is ever passed on."""
    if raw is None:
        raise _bad("scope.diff_base is required here.")
    validate_scope({"diff_base": raw})
    if git_toplevel(workspace_root) is None:
        raise _bad("scope.diff_base needs the workspace to be inside a git repository.")
    g = GitRunner(workspace_root)
    out = g.try_run(["rev-parse", "--verify", "--quiet", "--end-of-options", f"{raw}^{{commit}}"])
    sha = (out or b"").decode("ascii", "replace").strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise _bad(f"scope.diff_base does not name a commit in this repository: {raw[:80]!r}")
    return sha


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------


@dataclass
class FileEntry:
    path: str
    sha256: str
    lines: int
    size: int
    mtime_ns: int
    ino: int
    ctime_ns: int
    change: str = "unchanged"  # added | modified | unchanged | unknown
    attributed: bool = False
    tracked: bool = False
    manifest_ok: bool = True  # False for lockfiles and minified bundles: hashed, never inlined unpinned


@dataclass
class ScanResult:
    in_git: bool
    base_sha: str | None
    object_format: str
    entries: dict[str, FileEntry] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    excluded: dict[str, int] = field(default_factory=dict)
    disclosures: dict[str, list[str]] = field(default_factory=dict)
    base_blob_ids: dict[str, str] = field(default_factory=dict)
    cache_hits: set[str] = field(default_factory=set)

    @property
    def changed(self) -> set[str]:
        return {p for p, e in self.entries.items() if e.change in ("added", "modified")}

    def disclose(self, code: str, detail: str = "") -> None:
        self.disclosures.setdefault(code, []).append(detail)

    def exclude(self, reason: str) -> None:
        self.excluded[reason] = self.excluded.get(reason, 0) + 1


def blob_id(data: bytes, object_format: str = "sha1") -> str:
    """The git blob id of raw bytes, computed without git (so no filter can run)."""
    h = hashlib.new("sha256" if object_format == "sha256" else "sha1")
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def count_lines(text: str) -> int:
    return len(text.splitlines())


def _hash_only_reason(rel: str) -> str | None:
    """Lockfiles and minified bundles stay in scope (hashed, listed at finalize) but are kept out
    of the manifest unless a finding pins them."""
    base = posixpath.basename(rel)
    if base in LOCKFILE_BASENAMES:
        return "lockfile"
    if _MINIFIED_RE.search(base):
        return "minified"
    return None


def _exclusion_reason_by_name(rel: str) -> str | None:
    base = posixpath.basename(rel)
    ext = posixpath.splitext(base)[1].lower()
    if ext in DENYLISTED_EXTENSIONS:
        return "denylisted_extension"
    return None


def _under_scope(rel: str, paths: Sequence[str]) -> bool:
    for p in paths:
        if p in (".", "") or rel == p or rel.startswith(p.rstrip("/") + "/"):
            return True
    return False


def _walk(ws_real: str, paths: Sequence[str]) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(ws_real, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in WALK_IGNORED_DIRS)
        for fn in sorted(filenames):
            rel = os.path.relpath(os.path.join(dirpath, fn), ws_real).replace(os.sep, "/")
            if _under_scope(rel, paths):
                out.append(rel)
    return out


def _split_z(out: bytes) -> list[str]:
    return [t.decode("utf-8", "surrogateescape") for t in out.split(b"\0") if t]


def _parse_tree_like(
    out: bytes, *, ls_files_stage: bool, sizes: dict[str, int] | None = None
) -> dict[str, tuple[str, str]]:
    """``ls-tree -r -l -z`` / ``ls-files -s -z`` → path → (mode, object id)."""
    res: dict[str, tuple[str, str]] = {}
    for rec in _split_z(out):
        meta, _, path = rec.partition("\t")
        parts = meta.split()
        if len(parts) < 3:
            continue
        if ls_files_stage:
            mode, oid, stage = parts[0], parts[1], parts[2]
            if stage not in ("0", "2") and path in res:
                continue
        else:
            mode, otype, oid = parts[0], parts[1], parts[2]
            if otype != "blob":
                mode = "160000"
            elif sizes is not None and len(parts) >= 4 and parts[3].isdigit():
                sizes[path] = int(parts[3])
        res[path] = (mode, oid)
    return res


def read_blobs(git: GitRunner, ids: Iterable[str]) -> dict[str, bytes]:
    """Read blobs with ``cat-file --batch`` (no ``--filters``: no driver runs)."""
    wanted = list(dict.fromkeys(i for i in ids if i))
    if not wanted:
        return {}
    out = git.run(["cat-file", "--batch"], input=("\n".join(wanted) + "\n").encode("ascii"))
    res: dict[str, bytes] = {}
    pos = 0
    for oid in wanted:
        nl = out.find(b"\n", pos)
        if nl < 0:
            break
        header = out[pos:nl].decode("ascii", "replace").split()
        pos = nl + 1
        if len(header) < 3 or header[1] != "blob":
            continue
        size = int(header[2])
        res[oid] = out[pos: pos + size]
        pos += size + 1
    return res


def _check_path(
    ws_real: str, rel: str, cfg: Mapping[str, Any], max_file_bytes: int, scan: ScanResult
) -> tuple[str, os.stat_result] | None:
    """Every entry is checked: symlinks and non-regular files are skipped, the real path must stay
    inside the workspace, secret-deny rules apply to the raw and the real path, and the default
    name denylists (lockfiles, minified bundles, binary extensions) apply."""
    raw = os.path.join(ws_real, rel)
    try:
        st = os.lstat(raw)
    except OSError:
        return None
    if stat_mod.S_ISLNK(st.st_mode):
        scan.exclude("symlink")
        return None
    if not stat_mod.S_ISREG(st.st_mode):
        scan.exclude("not_regular")
        return None
    real = os.path.realpath(raw)
    if not is_within_dir(real, ws_real):
        scan.exclude("outside_workspace")
        return None
    prov = cfg.get("provider_env") or {}
    basenames = prov.get("secret_deny_basenames") or []
    dir_globs = prov.get("secret_deny_dir_globs") or []
    if is_secret_path(rel, basenames, dir_globs, ws_real) or is_secret_path(real, basenames, dir_globs, ws_real):
        scan.exclude("secret")
        return None
    reason = _exclusion_reason_by_name(rel)
    if reason:
        scan.exclude(reason)
        return None
    if st.st_size > max_file_bytes:
        scan.exclude("too_large")
        return None
    return real, st


def _read_text_bytes(real: str, max_file_bytes: int) -> tuple[bytes | None, str | None]:
    """(bytes, None) for a strict-UTF-8 text file without NUL in its first 8 KiB, else (None, reason)."""
    try:
        with open(real, "rb") as fh:
            data = fh.read(max_file_bytes + 1)
    except OSError:
        return None, "unreadable"
    if len(data) > max_file_bytes:
        return None, "too_large"
    if b"\0" in data[:TEXT_SNIFF_BYTES]:
        return None, "binary"
    try:
        data.decode("utf-8", "strict")
    except UnicodeDecodeError:
        return None, "non_utf8"
    return data, None


def _check_and_read(
    ws_real: str, rel: str, cfg: Mapping[str, Any], max_file_bytes: int, scan: ScanResult
) -> tuple[bytes, os.stat_result] | None:
    checked = _check_path(ws_real, rel, cfg, max_file_bytes, scan)
    if checked is None:
        return None
    real, st = checked
    data, why = _read_text_bytes(real, max_file_bytes)
    if data is None:
        scan.exclude(why or "unreadable")
        return None
    return data, st


RACY_CLEAN_S = 2.0


def _stat_cache_hit(prev: Mapping[str, Any] | None, st: os.stat_result) -> bool:
    """Reuse a previous round's ``(sha256, lines)`` when ``(mtime_ns, size, ino, ctime_ns)`` match,
    unless the mtime or ctime is within 2 s of that snapshot's time (racy-clean)."""
    if not prev:
        return False
    try:
        same = (
            int(prev["mtime_ns"]) == int(st.st_mtime_ns)
            and int(prev["size"]) == int(st.st_size)
            and int(prev["ino"]) == int(st.st_ino)
            and int(prev["ctime_ns"]) == int(st.st_ctime_ns)
        )
        snap_at = float(prev["snapshot_at"])
    except (KeyError, TypeError, ValueError):
        return False
    if not same:
        return False
    return (snap_at - st.st_mtime_ns / 1e9) >= RACY_CLEAN_S and (snap_at - st.st_ctime_ns / 1e9) >= RACY_CLEAN_S


def _make_entry(rel: str, data: bytes, st: os.stat_result) -> FileEntry:
    return FileEntry(
        path=rel,
        sha256=hashlib.sha256(data).hexdigest(),
        lines=count_lines(data.decode("utf-8")),
        size=len(data),
        mtime_ns=int(st.st_mtime_ns),
        ino=int(st.st_ino),
        ctime_ns=int(st.st_ctime_ns),
    )


def _filter_attrs(git: GitRunner, paths: Sequence[str]) -> dict[str, bool]:
    """path → True when a ``filter`` attribute applies (``check-attr`` never runs a filter)."""
    if not paths:
        return {}
    out = git.run(["check-attr", "-z", "--stdin", "filter"], input=("\0".join(paths) + "\0").encode("utf-8", "surrogateescape"))
    toks = out.split(b"\0")
    res: dict[str, bool] = {}
    for i in range(0, len(toks) - 2, 3):
        path = toks[i].decode("utf-8", "surrogateescape")
        val = toks[i + 2].decode("utf-8", "replace")
        res[path] = val not in ("unspecified", "unset")
    return res


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def scan_scope(
    workspace_root: str,
    scope: Scope,
    cfg: Mapping[str, Any],
    *,
    base_sha: str | None = None,
    git: GitRunner | None = None,
    prev_snapshot: Mapping[str, Mapping[str, Any]] | None = None,
    force_rehash: Iterable[str] = (),
    keep_paths: Iterable[str] = (),
    extra_paths: Iterable[str] = (),
) -> ScanResult:
    """Enumerate, check, read and hash every in-scope file, and classify it against ``base_sha``
    (or ``HEAD`` for ranking when no base is given). Blocking: call it via ``asyncio.to_thread``.

    ``prev_snapshot`` (the previous round's rows) enables the stat cache; ``force_rehash`` paths
    never use it. ``keep_paths`` survive scope truncation; ``extra_paths`` (pinned evidence files
    outside ``scope.paths``) are checked and included like any other entry."""
    ws_real = os.path.realpath(workspace_root)
    settings = code_review_settings(cfg)
    max_file_bytes = int(min(settings["max_file_bytes"], (cfg.get("storage") or {}).get("max_evidence_file_bytes") or settings["max_file_bytes"]))
    in_git = git_toplevel(ws_real) is not None
    g = git or GitRunner(ws_real, timeout_s=float(settings["git_timeout_s"]))
    object_format = "sha1"
    if in_git:
        fmt = g.try_run(["rev-parse", "--show-object-format"])
        if fmt and fmt.strip() == b"sha256":
            object_format = "sha256"
    scan = ScanResult(in_git=in_git, base_sha=base_sha, object_format=object_format)

    pathspecs = list(scope.paths)
    base_sizes: dict[str, int] = {}
    index: dict[str, tuple[str, str]] = {}
    base_tree: dict[str, tuple[str, str]] = {}
    compare_sha = base_sha
    if in_git:
        listed = _split_z(g.run(["ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *pathspecs]))
        index = _parse_tree_like(g.run(["ls-files", "-s", "-z", "--", *pathspecs]), ls_files_stage=True)
        if compare_sha is None:
            head = g.try_run(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"])
            compare_sha = head.decode("ascii").strip() if head and head.strip() else None
        if compare_sha:
            base_tree = _parse_tree_like(
                g.run(["ls-tree", "-r", "-l", "-z", compare_sha, "--", *pathspecs]), ls_files_stage=False, sizes=base_sizes
            )
        gitlinks = {p for p, (mode, _o) in {**index, **base_tree}.items() if mode == "160000"}
        candidates = [p for p in dict.fromkeys(listed) if p not in gitlinks]
    else:
        gitlinks = set()
        candidates = _walk(ws_real, pathspecs)

    for p, (mode, oid) in base_tree.items():
        if mode != "160000":
            scan.base_blob_ids[p] = oid

    for rel in extra_paths:
        if rel not in candidates and rel not in gitlinks:
            candidates.append(rel)

    max_scope = int(settings["max_scope_files"])
    if len(candidates) > max_scope:
        # Scope size: hash the files that matter first (sticky/pinned, untracked, staged against the
        # base, or a size that differs from the base blob), then path order (plan §3, R3-fable-11).
        keep = set(keep_paths) | set(extra_paths)

        def _cheap_changed(rel: str) -> bool:
            if rel not in scan.base_blob_ids:
                return True
            idx = index.get(rel)
            if idx is not None and idx[1] != scan.base_blob_ids[rel]:
                return True
            try:
                return base_sizes.get(rel) is not None and os.lstat(os.path.join(ws_real, rel)).st_size != base_sizes[rel]
            except OSError:
                return False

        first = [p for p in candidates if p in keep]
        second = [p for p in candidates if p not in keep and _cheap_changed(p)]
        second_set = set(second)
        rest = sorted(p for p in candidates if p not in keep and p not in second_set)
        total = len(candidates)
        candidates = list(dict.fromkeys(first + second + rest))[:max_scope]
        scan.disclose("scope_truncated", f"{total} files in scope; only {max_scope} were hashed")

    forced = set(force_rehash)
    # check-attr needs no file content, so ask once up front; then classify each file as it is
    # read and drop its bytes (only CRLF-ambiguous files keep them for the base comparison).
    attrs = (
        _filter_attrs(g, [p for p in candidates if p in scan.base_blob_ids or p in index]) if in_git else {}
    )
    crlf_pending: dict[str, tuple[str, bytes]] = {}

    def _classify(rel: str, data: bytes, st: os.stat_result) -> None:
        e = _make_entry(rel, data, st)
        e.manifest_ok = _hash_only_reason(rel) is None
        e.tracked = rel in index
        e.attributed = bool(attrs.get(rel))
        base_id = scan.base_blob_ids.get(rel)
        if not in_git:
            e.change = "unchanged"
        elif base_id is None:
            e.change = "added"
        elif e.attributed:
            idx = index.get(rel, (None, None))[1]
            if idx is not None and idx != base_id:
                e.change = "modified"
            elif blob_id(data, object_format) != (idx or base_id):
                e.change = "unknown"
                scan.disclose("change_unknown", rel)
            else:
                e.change = "unchanged"
        else:
            wid = blob_id(data, object_format)
            if wid == base_id:
                e.change = "unchanged"
            elif b"\r" in data and blob_id(_lf(data), object_format) == base_id:
                e.change = "unchanged"
            elif b"\r" in data:
                crlf_pending[rel] = (base_id, data)
                e.change = "modified"
            else:
                e.change = "modified"
        scan.entries[rel] = e

    for rel in candidates:
        prev = (prev_snapshot or {}).get(rel)
        if prev is not None and rel not in forced:
            checked = _check_path(ws_real, rel, cfg, max_file_bytes, scan)
            if checked is None:
                continue
            _real, st = checked
            if _stat_cache_hit(prev, st):
                scan.entries[rel] = FileEntry(
                    path=rel,
                    sha256=str(prev["sha256"]),
                    lines=int(prev["lines"]),
                    size=int(st.st_size),
                    mtime_ns=int(st.st_mtime_ns),
                    ino=int(st.st_ino),
                    ctime_ns=int(st.st_ctime_ns),
                    change=str(prev.get("change") or "unchanged"),
                    attributed=bool(prev.get("attributed")),
                    tracked=rel in index,
                    manifest_ok=_hash_only_reason(rel) is None,
                )
                scan.cache_hits.add(rel)
                continue
            data, why = _read_text_bytes(_real, max_file_bytes)
            if data is None:
                scan.exclude(why or "unreadable")
                continue
            _classify(rel, data, st)
            continue
        got = _check_and_read(ws_real, rel, cfg, max_file_bytes, scan)
        if got is not None:
            _classify(rel, got[0], got[1])

    if crlf_pending:
        # Mixed or committed CRLF: compare both sides after LF normalisation.
        try:
            blobs = read_blobs(g, [oid for oid, _d in crlf_pending.values()])
        except GitError:
            blobs = {}
        for rel, (oid, data) in crlf_pending.items():
            base = blobs.get(oid)
            if base is None:
                scan.entries[rel].change = "unknown"
                scan.disclose("change_unknown", rel)
                scan.disclose("ranking_degraded", f"could not read the base of {rel}")
            elif _lf(base) == _lf(data):
                scan.entries[rel].change = "unchanged"
        crlf_pending.clear()

    for p in sorted(scan.base_blob_ids):
        if p in scan.entries or _exclusion_reason_by_name(p):
            continue
        if not os.path.lexists(os.path.join(ws_real, p)):
            scan.deleted.append(p)
    scan.entries = dict(sorted(scan.entries.items()))
    for p, e in scan.entries.items():
        if not e.manifest_ok:
            scan.exclude(_hash_only_reason(p) or "hash_only")

    for code, details in g.disclosures.items():
        for d in details:
            scan.disclose(code, d)
    return scan


# ---------------------------------------------------------------------------
# Ranking and manifest (plan §3 "Manifest, sticky across rounds")
# ---------------------------------------------------------------------------


def _parse_log_times(out: bytes) -> dict[str, int]:
    """``log --name-only -z --format=%x00%ct`` → path → newest commit time touching it."""
    res: dict[str, int] = {}
    expect_ts = True
    cur: int | None = None
    for tok in out.split(b"\0"):
        if tok == b"":
            expect_ts = True
            continue
        if expect_ts:
            try:
                cur = int(tok.strip())
            except ValueError:
                cur = None
            expect_ts = False
            continue
        path = tok.lstrip(b"\n").decode("utf-8", "surrogateescape")
        if path and cur is not None and path not in res:
            res[path] = cur
    return res


def rank_paths(
    scan: ScanResult,
    workspace_root: str,
    cfg: Mapping[str, Any],
    scope: Scope,
    *,
    git: GitRunner | None = None,
) -> list[str]:
    """Round-1 order: changed (vs ``diff_base``, else ``HEAD``) and untracked files, then high-risk
    paths, then last-commit order, then path. Never mtime: a checkout rewrites mtimes. A git
    failure degrades to path order within each tier with a ``ranking_degraded`` disclosure."""
    ws_real = os.path.realpath(workspace_root)
    last_ts: dict[str, int] = {}
    if scan.in_git:
        g = git or GitRunner(ws_real)
        try:
            if g.try_run(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"]):
                out = g.run(
                    ["log", "-n", "1000", "--relative", "--name-only", "-z", "--format=%x00%ct", "--", *scope.paths]
                )
                last_ts = _parse_log_times(out)
        except GitError as exc:
            scan.disclose("ranking_degraded", str(exc)[:200])
            last_ts = {}

    def key(p: str) -> tuple[int, int, str]:
        e = scan.entries[p]
        ts = last_ts.get(p)
        if e.change in ("added", "modified"):
            tier = 0
        elif is_high_risk_path(p, ws_real, cfg):
            tier = 1
        elif ts is not None:
            tier = 2
        else:
            tier = 3
        return (tier, -(ts or 0), p)

    return sorted(scan.entries, key=key)


def select_manifest(
    scan: ScanResult,
    ranked: Sequence[str],
    scope: Scope,
    cfg: Mapping[str, Any],
    *,
    prior: Sequence[str] | None = None,
    pinned: Iterable[str] = (),
    newly_changed: Iterable[str] = (),
) -> list[str]:
    """Round 1: the top ``max_files`` ranked files (a ``diff_base`` review takes changed and
    untracked files only, unless ``include_unchanged``). Round N: the prior set minus deleted or
    newly excluded files, plus newly changed files within the remaining cap. Files with open
    findings are always kept, even past the cap."""
    settings = code_review_settings(cfg)
    cap_max = int(settings["max_manifest_files"])
    cap = min(scope.max_files or cap_max, cap_max)
    present = set(scan.entries)
    eligible = [p for p in ranked if scan.entries[p].manifest_ok]
    if prior is None:
        if scope.diff_base and not scope.include_unchanged:
            cands = [p for p in eligible if p in scan.changed]
        else:
            cands = eligible
        out = cands[:cap]
    else:
        out = [p for p in dict.fromkeys(prior) if p in present]
        fresh = set(newly_changed)
        for p in eligible:
            if len(out) >= cap:
                break
            if p in fresh and p not in out:
                out.append(p)
    pins = set(pinned)
    for p in list(ranked) + sorted(pins):
        if p in pins and p in present and p not in out:
            out.append(p)
    return out


def manifest_hash(entries: Iterable[tuple[str, str]], brief_text: str) -> str:
    """``plan_hash`` for ``code_review``: canonically sorted ``(path, sha256)`` of all in-scope
    files plus the brief."""
    h = hashlib.sha256()
    for path, sha in sorted(entries):
        h.update(path.encode("utf-8", "surrogateescape") + b"\0" + sha.encode("ascii") + b"\n")
    h.update(b"\0brief\0" + brief_text.encode("utf-8"))
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Delivery and the prompt ceiling (plan §3 "Delivery and size ceiling")
# ---------------------------------------------------------------------------

FINDING_WINDOW_LINES = 40
HUNK_CONTEXT_LINES = 3
BASE_HUNKS_INLINE_MAX_BYTES = 4096


@dataclass(frozen=True)
class ManifestItem:
    path: str
    sha256: str
    lines: int
    change: str = "unchanged"
    attributed: bool = False
    pinned: bool = False


@dataclass
class DeliveredFile:
    path: str
    view: str  # full | hunks | windows | manifest
    body: str = ""
    changed_ranges: list[tuple[int, int]] = field(default_factory=list)
    lines: int = 0
    pinned: bool = False
    changed: bool = False
    extra: str = ""  # base hunks for a diff review, or finding windows next to hunks
    finding_lines: tuple[int, ...] = ()

    def size(self) -> int:
        return len(self.body.encode("utf-8")) + len(self.extra.encode("utf-8")) + len(self.path) + 64


@dataclass
class Delivery:
    files: list[DeliveredFile]
    disclosures: dict[str, list[str]]
    total_bytes: int


def _gutter(n: int) -> str:
    return f"{n:>5}| "


def number_lines(text: str, ranges: Sequence[tuple[int, int]] | None = None) -> str:
    lines = text.splitlines()
    if ranges is None:
        return "".join(_gutter(i) + ln + "\n" for i, ln in enumerate(lines, start=1))
    parts: list[str] = []
    for a, b in ranges:
        if parts:
            parts.append("  ...\n")
        for i in range(max(1, a), min(len(lines), b) + 1):
            parts.append(_gutter(i) + lines[i - 1] + "\n")
    return "".join(parts)


def changed_line_ranges(old: str, new: str) -> list[tuple[int, int]]:
    """New-file line ranges that differ from ``old`` (a pure deletion marks the next line)."""
    a, b = old.splitlines(), new.splitlines()
    out: list[tuple[int, int]] = []
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        lo = j1 + 1 if j2 > j1 else max(1, min(j1 + 1, len(b)))
        hi = j2 if j2 > j1 else lo
        if out and lo <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


def render_hunks(old: str, new: str, context: int = HUNK_CONTEXT_LINES) -> tuple[str, list[tuple[int, int]]]:
    """Hunks with explicit new-file line numbers: ``  NNNNN|`` context, ``+ NNNNN|`` added,
    ``-      |`` removed."""
    a, b = old.splitlines(), new.splitlines()
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    parts: list[str] = []
    for group in sm.get_grouped_opcodes(context):
        i1, j1 = group[0][1], group[0][3]
        i2, j2 = group[-1][2], group[-1][4]
        parts.append(f"@@ -{i1 + 1},{i2 - i1} +{j1 + 1},{j2 - j1} @@\n")
        for tag, ai1, ai2, bj1, bj2 in group:
            if tag == "equal":
                for k in range(bj1, bj2):
                    parts.append("  " + _gutter(k + 1) + b[k] + "\n")
                continue
            for k in range(ai1, ai2):
                parts.append("- " + " " * 5 + "| " + a[k] + "\n")
            for k in range(bj1, bj2):
                parts.append("+ " + _gutter(k + 1) + b[k] + "\n")
    return "".join(parts), changed_line_ranges(old, new)


def finding_windows(
    total_lines: int,
    finding_lines: Iterable[int],
    *,
    exclude: Sequence[tuple[int, int]] = (),
    radius: int = FINDING_WINDOW_LINES,
) -> list[tuple[int, int]]:
    """Merged ±``radius`` windows around each finding line, minus ``exclude`` ranges."""
    rngs = sorted((max(1, n - radius), min(total_lines, n + radius)) for n in finding_lines if n >= 1)
    merged: list[tuple[int, int]] = []
    for lo, hi in rngs:
        if lo > hi:
            continue
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    if not exclude:
        return merged
    out: list[tuple[int, int]] = []
    for lo, hi in merged:
        cur = lo
        for elo, ehi in sorted(exclude):
            if ehi < cur or elo > hi:
                continue
            if elo > cur:
                out.append((cur, elo - 1))
            cur = max(cur, ehi + 1)
        if cur <= hi:
            out.append((cur, hi))
    return out


def plan_delivery(
    items: Sequence[ManifestItem],
    bodies: Mapping[str, str],
    *,
    budget: int,
    full_mode: bool,
    round_num: int,
    prev_bodies: Mapping[str, str] | None = None,
    base_bodies: Mapping[str, str] | None = None,
    finding_lines: Mapping[str, Sequence[int]] | None = None,
    changed_since_prev: Iterable[str] = (),
) -> Delivery:
    """Decide, per manifest file, what one member's prompt carries.

    Full mode (round 1, or a member that has not completed a full review): bodies are packed in
    rank order up to ``budget``; a file larger than the budget is skipped and reported while
    smaller ones keep packing; in round 2+ a pinned file whose body did not fit gets its ±40-line
    finding windows. Re-review mode: each file changed since the previous round gets whichever is
    smaller of its hunks or its full body; pinned files carry finding windows. Everything else is
    manifest-only (path and changed line ranges, read via tools).

    The hard ceiling is ``2 x budget``. Degradation order: drop unpinned unchanged files, narrow
    pinned files to their finding windows, then replace the rest with manifest-only metadata,
    disclosing ``manifest_truncated``.
    """
    disc: dict[str, list[str]] = {}
    windows_for = finding_lines or {}
    changed_prev = set(changed_since_prev)
    ceiling = 2 * int(budget)
    files: list[DeliveredFile] = []
    used = 0

    def _windows(path: str, body: str, exclude: Sequence[tuple[int, int]] = ()) -> str:
        rngs = finding_windows(len(body.splitlines()), windows_for.get(path) or (), exclude=exclude)
        return number_lines(body, rngs) if rngs else ""

    for it in items:
        body = bodies.get(it.path)
        is_changed = (it.path in changed_prev) if not full_mode else it.change in ("added", "modified")
        f = DeliveredFile(path=it.path, view="manifest", lines=it.lines, pinned=it.pinned, changed=is_changed,
                          finding_lines=tuple(windows_for.get(it.path) or ()))
        files.append(f)
        if body is None:
            continue
        if not full_mode and prev_bodies is not None and it.path in prev_bodies:
            f.changed_ranges = changed_line_ranges(prev_bodies[it.path], body)
        elif base_bodies is not None and it.path in base_bodies:
            f.changed_ranges = changed_line_ranges(base_bodies[it.path], body)
        if it.attributed:
            disc.setdefault("attributed_manifest_only", []).append(it.path)
            continue
        if full_mode:
            full = number_lines(body)
            size = len(full.encode("utf-8"))
            if used + size <= budget:
                f.view, f.body = "full", full
                used += size
                if base_bodies is not None and it.path in base_bodies and f.changed_ranges:
                    hunks, _ = render_hunks(base_bodies[it.path], body)
                    if len(hunks.encode("utf-8")) <= BASE_HUNKS_INLINE_MAX_BYTES:
                        f.extra = hunks
            else:
                disc.setdefault("too_large_for_budget" if size > budget else "not_inlined", []).append(it.path)
                if round_num >= 2 and it.pinned and windows_for.get(it.path):
                    f.view, f.body = "windows", _windows(it.path, body)
            continue
        prev = (prev_bodies or {}).get(it.path)
        if is_changed:
            full = number_lines(body)
            if prev is None:
                f.view, f.body = "full", full
            else:
                hunks, rngs = render_hunks(prev, body)
                if len(hunks.encode("utf-8")) <= len(full.encode("utf-8")):
                    f.view, f.body = "hunks", hunks
                    if it.pinned:
                        f.extra = _windows(it.path, body, exclude=rngs)
                else:
                    f.view, f.body = "full", full
        elif it.pinned and windows_for.get(it.path):
            f.view, f.body = "windows", _windows(it.path, body)

    def total() -> int:
        return sum(x.size() for x in files)

    truncated = False
    # 1. Drop unpinned unchanged files.
    for f in reversed(files):
        if total() <= ceiling:
            break
        if f.view != "manifest" and not f.pinned and not f.changed:
            f.view, f.body, f.extra = "manifest", "", ""
            truncated = True
    # 2. Narrow pinned files to their finding windows.
    for f in reversed(files):
        if total() <= ceiling:
            break
        if f.pinned and f.view in ("full", "hunks"):
            body = bodies.get(f.path) or ""
            win = _windows(f.path, body)
            f.view, f.body, f.extra = ("windows", win, "") if win else ("manifest", "", "")
            truncated = True
    # 3. Replace the rest with manifest-only metadata.
    for f in reversed(files):
        if total() <= ceiling:
            break
        if f.view != "manifest":
            f.view, f.body, f.extra = "manifest", "", ""
            truncated = True
    if truncated:
        disc.setdefault("manifest_truncated", []).append(f"ceiling {ceiling} bytes")
    return Delivery(files=files, disclosures=disc, total_bytes=total())


# ---------------------------------------------------------------------------
# Rounds, snapshots and the finalize budget (plan §3 "Storage and re-review")
# ---------------------------------------------------------------------------

SNAPSHOT_TTL_S = 14 * 86400.0


@dataclass
class CodeRound:
    scope: Scope
    base_sha: str | None
    brief_text: str
    scan: ScanResult
    manifest: list[str]
    bodies: dict[str, str]
    base_bodies: dict[str, str]
    plan_text: str
    plan_hash: str
    snapshot_at: float

    @property
    def disclosures(self) -> dict[str, list[str]]:
        return self.scan.disclosures

    def items(self, pinned: Iterable[str] = ()) -> list[ManifestItem]:
        pins = set(pinned)
        return [
            ManifestItem(
                path=p,
                sha256=self.scan.entries[p].sha256,
                lines=self.scan.entries[p].lines,
                change=self.scan.entries[p].change,
                attributed=self.scan.entries[p].attributed,
                pinned=p in pins,
            )
            for p in self.manifest
            if p in self.scan.entries
        ]


def canonical_key(scope: Scope) -> str:
    raw = "\0".join(sorted(scope.paths)) + "\0diff_base=" + (scope.diff_base or "")
    return "code_review:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def brief_text_for(scope: Scope, content: str | None) -> str:
    parts = []
    if scope.focus:
        parts.append(f"Focus: {scope.focus}")
    if content and content.strip():
        parts.append(content.strip())
    return "\n\n".join(parts)


def _render_listing(rnd: "CodeRound") -> str:
    sc = rnd.scope
    head = [f"Code review of {', '.join(sc.paths)}"]
    if rnd.base_sha:
        head.append(f"against diff_base {rnd.base_sha}")
    lines = [" ".join(head) + "."]
    if rnd.brief_text:
        lines += ["", rnd.brief_text]
    lines += ["", f"Manifest ({len(rnd.manifest)} of {len(rnd.scan.entries)} in-scope files):"]
    for p in rnd.manifest:
        e = rnd.scan.entries.get(p)
        if e is not None:
            lines.append(f"- {p} ({e.lines} lines, {e.change})")
    others = len(rnd.scan.entries) - len(rnd.manifest)
    if others > 0:
        lines.append(f"Other in-scope files: {others} (read them with your tools when needed).")
    if rnd.scan.deleted:
        lines.append(f"Deleted vs base: {', '.join(rnd.scan.deleted[:50])}")
    if rnd.scan.excluded:
        lines.append("Excluded: " + ", ".join(f"{k}={v}" for k, v in sorted(rnd.scan.excluded.items())))
    return "\n".join(lines) + "\n"


def prepare_round(
    workspace_root: str,
    scope: Scope,
    cfg: Mapping[str, Any],
    *,
    brief_text: str,
    base_sha: str | None = None,
    prior_rows: Mapping[str, Mapping[str, Any]] | None = None,
    prior_manifest: Sequence[str] | None = None,
    pinned: Iterable[str] = (),
    extra_paths: Iterable[str] = (),
    now: float | None = None,
) -> CodeRound:
    """Walk, hash, rank and select one round's manifest, and read its bodies. Blocking."""
    ws_real = os.path.realpath(workspace_root)
    snap_at = time.time() if now is None else float(now)
    pins = [p for p in dict.fromkeys(pinned)]
    sticky = list(prior_manifest or ())
    g = GitRunner(ws_real, timeout_s=float(code_review_settings(cfg)["git_timeout_s"]))
    scan = scan_scope(
        ws_real,
        scope,
        cfg,
        base_sha=base_sha,
        git=g,
        prev_snapshot=prior_rows,
        force_rehash=set(sticky) | set(pins),
        keep_paths=set(sticky) | set(pins),
        extra_paths=extra_paths,
    )
    ranked = rank_paths(scan, ws_real, cfg, scope, git=g)
    newly_changed: set[str] = set()
    if prior_rows is not None:
        newly_changed = {
            p for p, e in scan.entries.items() if p not in prior_rows or str(prior_rows[p]["sha256"]) != e.sha256
        }
    manifest = select_manifest(
        scan, ranked, scope, cfg, prior=prior_manifest, pinned=pins, newly_changed=newly_changed
    )
    settings = code_review_settings(cfg)
    max_file_bytes = int(settings["max_file_bytes"])
    bodies: dict[str, str] = {}
    kept: list[str] = []
    for p in manifest:
        data, _why = _read_text_bytes(os.path.join(ws_real, p), max_file_bytes)
        e = scan.entries.get(p)
        if data is None or e is None:
            scan.disclose("files_changed_during_review", p)
            continue
        sha = hashlib.sha256(data).hexdigest()
        if sha != e.sha256:
            scan.disclose("files_changed_during_review", p)
            e.sha256, e.lines, e.size = sha, count_lines(data.decode("utf-8")), len(data)
        bodies[p] = data.decode("utf-8")
        kept.append(p)
    manifest = kept

    base_bodies: dict[str, str] = {}
    if scan.in_git and (base_sha or scan.base_blob_ids):
        want = {p: scan.base_blob_ids[p] for p in manifest
                if scan.entries[p].change == "modified" and p in scan.base_blob_ids}
        if want:
            try:
                blobs = read_blobs(g, want.values())
            except GitError as exc:
                blobs = {}
                scan.disclose("ranking_degraded", f"base blobs unreadable: {str(exc)[:120]}")
            for p, oid in want.items():
                if oid in blobs:
                    base_bodies[p] = blobs[oid].decode("utf-8", "replace")
    for code, details in g.disclosures.items():
        for d in details:
            if d not in scan.disclosures.get(code, []):
                scan.disclose(code, d)

    rnd = CodeRound(
        scope=scope,
        base_sha=base_sha,
        brief_text=brief_text,
        scan=scan,
        manifest=manifest,
        bodies=bodies,
        base_bodies=base_bodies,
        plan_text="",
        plan_hash=manifest_hash([(p, e.sha256) for p, e in scan.entries.items()], brief_text),
        snapshot_at=snap_at,
    )
    rnd.plan_text = _render_listing(rnd)
    return rnd


def _put_blob(c: Any, text: str) -> str:
    data = text.encode("utf-8")
    sha = hashlib.sha256(data).hexdigest()
    c.execute("INSERT OR IGNORE INTO file_blobs (sha256, content) VALUES (?, ?)", (sha, zlib.compress(data, 6)))
    return sha


def store_round_snapshot(c: Any, *, review_id: str, round_num: int, rnd: CodeRound) -> None:
    """One row per in-scope file; manifest files (and their diff-base versions) also store a
    zlib-compressed blob, once per hash."""
    rank = {p: i for i, p in enumerate(rnd.manifest)}
    c.execute("DELETE FROM round_file_snapshots WHERE review_id = ? AND round = ?", (review_id, int(round_num)))
    for p, e in rnd.scan.entries.items():
        in_manifest = p in rank and p in rnd.bodies
        if in_manifest:
            _put_blob(c, rnd.bodies[p])
        base_sha256 = _put_blob(c, rnd.base_bodies[p]) if p in rnd.base_bodies else None
        c.execute(
            """
            INSERT INTO round_file_snapshots (
                review_id, round, path, sha256, lines, mtime_ns, size, ino, ctime_ns,
                in_manifest, manifest_rank, change, attributed, base_sha256, snapshot_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                review_id, int(round_num), p, e.sha256, e.lines, e.mtime_ns, e.size, e.ino, e.ctime_ns,
                1 if in_manifest else 0, rank.get(p) if in_manifest else None, e.change,
                1 if e.attributed else 0, base_sha256, rnd.snapshot_at,
            ),
        )


def load_round_rows(conn: Any, review_id: str, round_num: int) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM round_file_snapshots WHERE review_id = ? AND round = ? ORDER BY path",
        (review_id, int(round_num)),
    ).fetchall()
    return {str(r["path"]): dict(r) for r in rows}


def manifest_order(rows: Mapping[str, Mapping[str, Any]]) -> list[str]:
    ms = [(int(r["manifest_rank"] or 0), p) for p, r in rows.items() if int(r["in_manifest"] or 0)]
    return [p for _rank, p in sorted(ms)]


def _blob_texts(conn: Any, shas: Iterable[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for sha in dict.fromkeys(s for s in shas if s):
        row = conn.execute("SELECT content FROM file_blobs WHERE sha256 = ?", (sha,)).fetchone()
        if row is not None:
            out[sha] = zlib.decompress(row["content"]).decode("utf-8")
    return out


def load_round_bodies(conn: Any, review_id: str, round_num: int, *, base: bool = False) -> dict[str, str]:
    """Manifest bodies (or, with ``base``, their diff-base versions) of one round's snapshot."""
    rows = load_round_rows(conn, review_id, round_num)
    col = "base_sha256" if base else "sha256"
    picked = {p: str(r[col]) for p, r in rows.items() if int(r["in_manifest"] or 0) and r.get(col)}
    texts = _blob_texts(conn, picked.values())
    return {p: texts[sha] for p, sha in picked.items() if sha in texts}


def prune_round_snapshots(c: Any, review_id: str, *, latest_round: int, terminal: bool = False) -> None:
    """Keep rounds N and N-1 (N only when terminal); hash-only rows only for the latest round."""
    keep_from = int(latest_round) if terminal else int(latest_round) - 1
    c.execute("DELETE FROM round_file_snapshots WHERE review_id = ? AND round < ?", (review_id, keep_from))
    c.execute(
        "DELETE FROM round_file_snapshots WHERE review_id = ? AND round < ? AND in_manifest = 0",
        (review_id, int(latest_round)),
    )
    gc_blobs(c)


def gc_blobs(c: Any) -> None:
    c.execute(
        """
        DELETE FROM file_blobs
        WHERE sha256 NOT IN (SELECT sha256 FROM round_file_snapshots WHERE in_manifest = 1)
          AND sha256 NOT IN (SELECT base_sha256 FROM round_file_snapshots WHERE base_sha256 IS NOT NULL)
        """
    )


def ttl_sweep(c: Any, now: float | None = None, ttl_s: float = SNAPSHOT_TTL_S) -> None:
    """Drop snapshots of reviews not updated for ``ttl_s`` and collect unreferenced blobs."""
    cutoff = (time.time() if now is None else now) - ttl_s
    c.execute(
        "DELETE FROM round_file_snapshots WHERE review_id IN (SELECT review_id FROM reviews WHERE updated_at < ?)",
        (cutoff,),
    )
    gc_blobs(c)


def _changed_line_count(old: str, new: str) -> int:
    a, b = old.splitlines(), new.splitlines()
    return sum(
        max(i2 - i1, j2 - j1)
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
        if tag != "equal"
    )


def code_changed_lines(
    old_rows: Mapping[str, Mapping[str, Any]],
    old_bodies: Mapping[str, str],
    new: CodeRound,
) -> tuple[int, list[str], int]:
    """(changed lines, unreviewed changed files, reviewed line count) against a reviewed round.

    Manifest files are diffed over source; a changed, new or deleted in-scope file outside the
    manifest charges ``max(old lines, new lines)`` and is listed as unreviewed. A hash-only file
    (lockfile, minified bundle) is listed but charges nothing: a further round would not inline
    it, so charging it would only buy a paid round that reviews nothing."""
    changed = 0
    unreviewed: list[str] = []
    reviewed_lines = sum(int(r["lines"] or 0) for r in old_rows.values() if int(r.get("in_manifest") or 0))
    for p in sorted(set(old_rows) | set(new.scan.entries)):
        o = old_rows.get(p)
        n = new.scan.entries.get(p)
        if o is not None and n is not None and str(o["sha256"]) == n.sha256:
            continue
        if o is not None and int(o.get("in_manifest") or 0) and p in old_bodies:
            if n is not None and p in new.bodies:
                changed += _changed_line_count(old_bodies[p], new.bodies[p])
                continue
            if n is None:
                changed += int(o["lines"] or 0)
                continue
        if _hash_only_reason(p) is None:
            changed += max(int(o["lines"] or 0) if o else 0, n.lines if n else 0)
        unreviewed.append(p)
    return changed, unreviewed, reviewed_lines


def manifest_drift(workspace_root: str, items: Iterable[ManifestItem], max_file_bytes: int = 2097152) -> list[str]:
    """Manifest files whose live bytes no longer match the round snapshot (re-hashed at persist)."""
    ws_real = os.path.realpath(workspace_root)
    out: list[str] = []
    for it in items:
        path = os.path.join(ws_real, it.path)
        try:
            with open(path, "rb") as fh:
                data = fh.read(max_file_bytes + 1)
        except OSError:
            out.append(it.path)
            continue
        if hashlib.sha256(data).hexdigest() != it.sha256:
            out.append(it.path)
    return out


def path_still_reviewable(workspace_root: str, rel: str, cfg: Mapping[str, Any]) -> bool:
    """A pinned finding's file still exists as a regular, non-symlink, non-secret file inside the
    workspace. Only when this is False may its finding close as ``out_of_scope``."""
    ws_real = os.path.realpath(workspace_root)
    raw = os.path.join(ws_real, rel)
    try:
        st = os.lstat(raw)
    except OSError:
        return False
    if stat_mod.S_ISLNK(st.st_mode) or not stat_mod.S_ISREG(st.st_mode):
        return False
    real = os.path.realpath(raw)
    if not is_within_dir(real, ws_real):
        return False
    prov = cfg.get("provider_env") or {}
    basenames = prov.get("secret_deny_basenames") or []
    dir_globs = prov.get("secret_deny_dir_globs") or []
    return not (is_secret_path(rel, basenames, dir_globs, ws_real) or is_secret_path(real, basenames, dir_globs, ws_real))
