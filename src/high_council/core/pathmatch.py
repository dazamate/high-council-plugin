"""Regex-compiled recursive globs, path containment, secret matching & plan classification.

100% Python stdlib, >=3.9 compatible.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


class PathValidationError(ValueError):
    """Raised when a path fails containment, secret-deny, type, or size checks."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _normalize_posix(path: str) -> str:
    return path.replace("\\", "/")


def compile_glob_regex(glob: str, *, case_insensitive: bool = True) -> re.Pattern[str]:
    """Compile a POSIX / recursive glob (`**`, `*`, `?`) into an anchored regex.

    Handles leading `**/`, middle `/**/`, trailing `/**`, and standalone `**`
    across 0-or-more path segments (Python 3.9 safe).
    """
    pat = _normalize_posix(glob).strip()
    if not pat:
        return re.compile(r"(?!x)x")  # never matches

    i = 0
    n = len(pat)
    parts: list[str] = ["^"]
    while i < n:
        if pat[i : i + 3] == "**/":
            # Zero or more directory segments (matches root files too!)
            parts.append("(?:.*/)?")
            i += 3
        elif pat[i : i + 3] == "/**":
            # Trailing or middle `/**`
            if i + 3 == n:
                parts.append("(?:/.*)?")
                i += 3
            elif pat[i + 3] == "/":
                parts.append("(?:/.*)?/")
                i += 4
            else:
                parts.append("/.*")
                i += 3
        elif pat[i : i + 2] == "**":
            parts.append(".*")
            i += 2
        elif pat[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pat[i]))
            i += 1
    parts.append("$")
    flags = re.IGNORECASE if case_insensitive else 0
    return re.compile("".join(parts), flags)


def get_claude_plans_dir() -> str:
    """Resolve Claude Code's plans directory dynamically via CLAUDE_CONFIG_DIR."""
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return os.path.realpath(os.path.join(os.path.expanduser(cfg_dir), "plans"))


def is_within_dir(target_real: str, base_real: str) -> bool:
    """Return True iff target_real is equal to or strictly inside base_real."""
    try:
        return os.path.commonpath([target_real, base_real]) == base_real
    except ValueError:
        return False


def is_valid_artifact_dir(artifact_dir: str | None, workspace_root: str) -> str | None:
    """Validate an artifact_dir from a verified hook context row.

    Rejects broad sensitive roots (/, $HOME, workspace_root, ~/.gemini, etc.).
    """
    if not artifact_dir or not isinstance(artifact_dir, str):
        return None
    real = os.path.realpath(os.path.expanduser(artifact_dir))
    if not os.path.isdir(real):
        return None

    home = os.path.realpath(os.path.expanduser("~"))
    ws_real = os.path.realpath(workspace_root)
    forbidden = {
        os.path.realpath("/"),
        home,
        ws_real,
        os.path.realpath(os.path.join(home, ".gemini")),
        os.path.realpath(os.path.join(home, ".gemini", "antigravity")),
        os.path.realpath(os.path.join(home, ".gemini", "antigravity-cli")),
        os.path.realpath(os.path.join(home, ".gemini", "antigravity-ide")),
    }
    if real in forbidden:
        return None
    return real


def is_secret_path(
    path_str: str,
    secret_deny_basenames: Sequence[str],
    secret_deny_dir_globs: Sequence[str],
    workspace_root: str | None = None,
) -> bool:
    """Return True if path_str matches any secret basename or secret dir glob."""
    norm_full = _normalize_posix(path_str)
    basename = os.path.basename(norm_full.rstrip("/"))

    for bpat in secret_deny_basenames:
        if compile_glob_regex(bpat, case_insensitive=True).match(basename):
            return True

    candidates = [norm_full.lstrip("/")]
    if workspace_root:
        ws_real = os.path.realpath(workspace_root)
        target_real = os.path.realpath(
            path_str if os.path.isabs(path_str) else os.path.join(ws_real, path_str)
        )
        if is_within_dir(target_real, ws_real):
            rel = _normalize_posix(os.path.relpath(target_real, ws_real))
            if rel not in (".", ""):
                candidates.append(rel)
        candidates.append(_normalize_posix(target_real).lstrip("/"))

    for dglob in secret_deny_dir_globs:
        rx = compile_glob_regex(dglob, case_insensitive=True)
        for cand in candidates:
            if rx.match(cand) or rx.match(cand + "/"):
                return True
    return False


@dataclass(frozen=True)
class ValidatedPath:
    original_path: str
    real_path: str
    display_path: str
    size_bytes: int


def _resolve_input_path(path_str: str, workspace_root: str) -> str:
    expanded = os.path.expanduser(path_str)
    if os.path.isabs(expanded):
        return os.path.realpath(expanded)
    return os.path.realpath(os.path.join(os.path.realpath(workspace_root), expanded))


def _check_regular_file(real_path: str, original_path: str) -> int:
    if not os.path.exists(real_path):
        raise PathValidationError("FILE_NOT_FOUND", f"File does not exist: {original_path}")
    if not os.path.isfile(real_path):
        raise PathValidationError("NOT_A_REGULAR_FILE", f"Path is not a regular file: {original_path}")
    return os.path.getsize(real_path)


def validate_plan_path(
    plan_path: str,
    workspace_root: str,
    artifact_dir: str | None,
    cfg: Mapping[str, Any],
) -> ValidatedPath:
    """Validate plan_path: containment, secret-deny, regular file, and max_plan_bytes."""
    ws_real = os.path.realpath(workspace_root)
    real_path = _resolve_input_path(plan_path, ws_real)

    prov_env = cfg.get("provider_env") or {}
    basenames = prov_env.get("secret_deny_basenames") or []
    dir_globs = prov_env.get("secret_deny_dir_globs") or []

    # Check secret-deny on both original path and resolved realpath (catches symlinks!)
    if is_secret_path(plan_path, basenames, dir_globs, ws_real) or is_secret_path(
        real_path, basenames, dir_globs, ws_real
    ):
        raise PathValidationError("SECRET_PATH_DENIED", f"Path matches secret deny rules: {plan_path}")

    allowed_roots = [ws_real, get_claude_plans_dir()]
    valid_art = is_valid_artifact_dir(artifact_dir, ws_real)
    if valid_art:
        allowed_roots.append(valid_art)

    if not any(is_within_dir(real_path, root) for root in allowed_roots):
        raise PathValidationError(
            "PATH_OUTSIDE_WORKSPACE",
            f"plan_path is outside allowed workspace/plan directories: {plan_path}",
        )

    size_bytes = _check_regular_file(real_path, plan_path)
    max_plan_bytes = int((cfg.get("storage") or {}).get("max_plan_bytes", 131072))
    if size_bytes > max_plan_bytes:
        raise PathValidationError(
            "PAYLOAD_TOO_LARGE",
            f"Plan file exceeds max_plan_bytes ({size_bytes} > {max_plan_bytes}): {plan_path}",
        )

    display = (
        _normalize_posix(os.path.relpath(real_path, ws_real))
        if is_within_dir(real_path, ws_real)
        else real_path
    )
    return ValidatedPath(
        original_path=plan_path,
        real_path=real_path,
        display_path=display,
        size_bytes=size_bytes,
    )


def validate_context_paths(
    context_paths: Sequence[str],
    workspace_root: str,
    cfg: Mapping[str, Any],
) -> list[ValidatedPath]:
    """Validate context_paths strictly inside workspace_root with secret-deny and size cap."""
    ws_real = os.path.realpath(workspace_root)
    prov_env = cfg.get("provider_env") or {}
    basenames = prov_env.get("secret_deny_basenames") or []
    dir_globs = prov_env.get("secret_deny_dir_globs") or []
    max_total = int((cfg.get("storage") or {}).get("max_context_total_bytes", 131072))

    validated: list[ValidatedPath] = []
    seen_real: set[str] = set()
    total_bytes = 0

    for raw in context_paths:
        real_path = _resolve_input_path(raw, ws_real)
        if is_secret_path(raw, basenames, dir_globs, ws_real) or is_secret_path(
            real_path, basenames, dir_globs, ws_real
        ):
            raise PathValidationError(
                "SECRET_PATH_DENIED", f"context_path matches secret deny rules: {raw}"
            )
        if not is_within_dir(real_path, ws_real):
            raise PathValidationError(
                "PATH_OUTSIDE_WORKSPACE", f"context_path is outside workspace_root: {raw}"
            )
        size_bytes = _check_regular_file(real_path, raw)
        if real_path in seen_real:
            continue
        seen_real.add(real_path)
        total_bytes += size_bytes
        if total_bytes > max_total:
            raise PathValidationError(
                "PAYLOAD_TOO_LARGE",
                f"context_paths exceed max_context_total_bytes ({total_bytes} > {max_total})",
            )
        rel = _normalize_posix(os.path.relpath(real_path, ws_real))
        validated.append(
            ValidatedPath(
                original_path=raw,
                real_path=real_path,
                display_path=rel,
                size_bytes=size_bytes,
            )
        )

    return validated


def validate_evidence_path(
    evidence_path: str,
    workspace_root: str,
    cfg: Mapping[str, Any],
) -> ValidatedPath:
    """Validate workspace_code evidence.path strictly inside workspace_root."""
    ws_real = os.path.realpath(workspace_root)
    real_path = _resolve_input_path(evidence_path, ws_real)
    prov_env = cfg.get("provider_env") or {}
    basenames = prov_env.get("secret_deny_basenames") or []
    dir_globs = prov_env.get("secret_deny_dir_globs") or []

    if is_secret_path(evidence_path, basenames, dir_globs, ws_real) or is_secret_path(
        real_path, basenames, dir_globs, ws_real
    ):
        raise PathValidationError(
            "SECRET_PATH_DENIED", f"evidence.path matches secret deny rules: {evidence_path}"
        )
    if not is_within_dir(real_path, ws_real):
        raise PathValidationError(
            "PATH_OUTSIDE_WORKSPACE", f"evidence.path is outside workspace_root: {evidence_path}"
        )
    size_bytes = _check_regular_file(real_path, evidence_path)
    max_bytes = int((cfg.get("storage") or {}).get("max_evidence_file_bytes", 2097152))
    if size_bytes > max_bytes:
        raise PathValidationError(
            "EVIDENCE_FILE_TOO_LARGE",
            f"evidence.path exceeds max_evidence_file_bytes ({size_bytes} > {max_bytes})",
        )
    rel = _normalize_posix(os.path.relpath(real_path, ws_real))
    return ValidatedPath(
        original_path=evidence_path,
        real_path=real_path,
        display_path=rel,
        size_bytes=size_bytes,
    )


def classify_plan_path(
    file_path: str,
    workspace_root: str,
    artifact_dir: str | None,
    cfg: Mapping[str, Any],
) -> bool:
    """Return True if file_path classifies as an explicit spec/plan/design artifact."""
    if not file_path:
        return False
    ws_real = os.path.realpath(workspace_root)
    real_path = _resolve_input_path(file_path, ws_real)

    # Reject secret paths immediately
    prov_env = cfg.get("provider_env") or {}
    if is_secret_path(
        file_path,
        prov_env.get("secret_deny_basenames") or [],
        prov_env.get("secret_deny_dir_globs") or [],
        ws_real,
    ) or is_secret_path(
        real_path,
        prov_env.get("secret_deny_basenames") or [],
        prov_env.get("secret_deny_dir_globs") or [],
        ws_real,
    ):
        return False

    # External harness plan directories
    claude_plans = get_claude_plans_dir()
    if is_within_dir(real_path, claude_plans) and real_path.lower().endswith(".md"):
        return True

    valid_art = is_valid_artifact_dir(artifact_dir, ws_real)
    if valid_art and is_within_dir(real_path, valid_art) and real_path.lower().endswith(".md"):
        return True

    if not is_within_dir(real_path, ws_real):
        return False

    rel = _normalize_posix(os.path.relpath(real_path, ws_real))
    interception = cfg.get("interception") or {}

    for exc in interception.get("plan_path_exclude_patterns") or []:
        if re.search(exc, rel, re.IGNORECASE):
            return False

    for pat in interception.get("plan_path_patterns") or []:
        if re.search(pat, rel, re.IGNORECASE):
            return True

    for glob in interception.get("plan_path_globs_extra") or []:
        if compile_glob_regex(glob, case_insensitive=True).match(rel):
            return True

    return False


def is_high_risk_path(
    file_path: str | None,
    workspace_root: str,
    cfg: Mapping[str, Any],
) -> bool:
    """Return True if file_path matches high_risk_patterns or approved high_risk_globs_extra."""
    if not file_path:
        return False
    ws_real = os.path.realpath(workspace_root)
    real_path = _resolve_input_path(file_path, ws_real)
    if is_within_dir(real_path, ws_real):
        rel = _normalize_posix(os.path.relpath(real_path, ws_real))
    else:
        rel = _normalize_posix(file_path)

    interception = cfg.get("interception") or {}
    for pat in interception.get("high_risk_patterns") or []:
        if re.search(pat, rel, re.IGNORECASE):
            return True
    for glob in interception.get("high_risk_globs_extra") or []:
        if compile_glob_regex(glob, case_insensitive=True).match(rel):
            return True
    return False
