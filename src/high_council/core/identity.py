"""Model identity normalization, self-exclusion, and transcript model extraction.

100% Python stdlib, >=3.9 compatible.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

UNRESOLVED_MODEL_SLUGS = frozenset({"", "auto", "default", "none", "inherit", "unknown"})
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def slugify_model(raw: str | None) -> str:
    """Normalize a raw model string into a lowercase hyphenated slug."""
    if not raw or not isinstance(raw, str):
        return ""
    stripped = raw.strip()
    if not stripped:
        return ""
    # Skip synthetic placeholders such as "<synthetic>" or "<unknown>"
    if stripped.startswith("<"):
        return ""
    slug = _NON_ALNUM_RE.sub("-", stripped.lower()).strip("-")
    return slug


def is_unresolved_model(raw: str | None) -> bool:
    slug = slugify_model(raw)
    return slug in UNRESOLVED_MODEL_SLUGS


def member_matches_slug(slug: str, member: Mapping[str, Any]) -> bool:
    """Strict model matching: exact aliases/ids/models, prefix only on family."""
    if not slug or slug in UNRESOLVED_MODEL_SLUGS:
        return False

    exact_set: set[str] = set()
    for key in ("id", "model"):
        val = member.get(key)
        if isinstance(val, str):
            s = slugify_model(val)
            if s:
                exact_set.add(s)
    for alias in member.get("aliases") or []:
        if isinstance(alias, str):
            s = slugify_model(alias)
            if s:
                exact_set.add(s)
    mbe = member.get("model_by_effort")
    if isinstance(mbe, Mapping):
        for val in mbe.values():
            if isinstance(val, str):
                s = slugify_model(val)
                if s:
                    exact_set.add(s)

    if slug in exact_set:
        return True

    family = slugify_model(member.get("family"))
    if family and (slug == family or slug.startswith(family + "-")):
        return True

    return False


def resolve_vendor(
    slug: str,
    members: Sequence[Mapping[str, Any]],
    vendor_prefixes: Mapping[str, str],
) -> str | None:
    """Resolve vendor name for a model slug from roster or vendor_prefixes."""
    if not slug or slug in UNRESOLVED_MODEL_SLUGS:
        return None
    for m in members:
        if member_matches_slug(slug, m):
            vendor = m.get("vendor")
            if isinstance(vendor, str) and vendor.strip():
                return vendor.strip().lower()
    for prefix, vendor in vendor_prefixes.items():
        p = slugify_model(prefix)
        if p and (slug == p or slug.startswith(p + "-")):
            return str(vendor).strip().lower()
    return None


@dataclass
class ExclusionResult:
    participants: list[dict[str, Any]]
    excluded_member_ids: list[str]
    requester_slug: str
    requester_unresolved: bool
    warnings: list[str] = field(default_factory=list)


def select_participants(
    members: Sequence[Mapping[str, Any]],
    requesting_model: str | None,
    self_exclusion_cfg: Mapping[str, Any],
    repo_disabled_members: Sequence[str] | None = None,
) -> ExclusionResult:
    """Apply self-exclusion and post-exclusion repo disabled_members guard."""
    scope = str(self_exclusion_cfg.get("scope") or "model").lower()
    on_unresolved = str(
        self_exclusion_cfg.get("on_unresolved_requester") or "run_all_with_warning"
    )
    vendor_prefixes = self_exclusion_cfg.get("vendor_prefixes") or {}

    enabled_members = [dict(m) for m in members if m.get("enabled", True)]
    slug = slugify_model(requesting_model)
    warnings: list[str] = []
    excluded_ids: list[str] = []
    requester_unresolved = False

    if slug in UNRESOLVED_MODEL_SLUGS:
        requester_unresolved = True
        if on_unresolved == "run_all_with_warning":
            warnings.append(
                "Requesting model could not be resolved; running all enabled council members."
            )
        post_exclusion = list(enabled_members)
    elif scope == "vendor":
        vendor = resolve_vendor(slug, members, vendor_prefixes)
        if vendor is None:
            requester_unresolved = True
            if on_unresolved == "run_all_with_warning":
                warnings.append(
                    f"Requesting model '{slug}' vendor could not be resolved; running all enabled council members."
                )
            post_exclusion = list(enabled_members)
        else:
            post_exclusion = []
            for m in enabled_members:
                if str(m.get("vendor") or "").strip().lower() == vendor:
                    excluded_ids.append(str(m["id"]))
                else:
                    post_exclusion.append(m)
    else:
        # scope == "model" (default)
        post_exclusion = []
        for m in enabled_members:
            if member_matches_slug(slug, m):
                excluded_ids.append(str(m["id"]))
            else:
                post_exclusion.append(m)

    # Apply repo_disabled_members post-exclusion, ignoring if it would leave 0 reviewers
    # when trusted_config still has >= 1 post-exclusion reviewer.
    repo_disabled = set(repo_disabled_members or [])
    if repo_disabled and post_exclusion:
        filtered = [m for m in post_exclusion if m["id"] not in repo_disabled]
        if filtered:
            post_exclusion = filtered
        else:
            warnings.append(
                "Repo overlay disabled_members would leave 0 reviewers after self-exclusion; "
                "ignoring repo disabled_members for this review."
            )

    return ExclusionResult(
        participants=post_exclusion,
        excluded_member_ids=excluded_ids,
        requester_slug=slug,
        requester_unresolved=requester_unresolved,
        warnings=warnings,
    )


def _tail_lines(path: str, max_bytes: int = 131072) -> list[str]:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # discard partial first line
            data = f.read()
        return data.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def extract_model_from_claude_transcript(transcript_path: str | None) -> str | None:
    """Tail-read Claude Code transcript JSONL for the latest non-synthetic assistant model."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return None
    for line in reversed(_tail_lines(transcript_path)):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        # Claude transcript entries have type=="assistant" with message.model
        msg = obj.get("message")
        candidates: list[Any] = []
        if obj.get("type") == "assistant" and isinstance(msg, dict):
            candidates.append(msg.get("model"))
        elif isinstance(msg, dict) and msg.get("role") == "assistant":
            candidates.append(msg.get("model"))
        for cand in candidates:
            if isinstance(cand, str) and not is_unresolved_model(cand):
                return cand.strip()
    return None


def extract_model_from_agy_transcript(transcript_path: str | None) -> str | None:
    """Tail-read Antigravity transcript JSONL when modelName is a placeholder like 'auto'."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return None
    for line in reversed(_tail_lines(transcript_path)):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        candidates: list[Any] = [
            obj.get("model"),
            obj.get("modelName"),
            obj.get("resolvedModel"),
        ]
        for subkey in ("init", "metadata", "message", "assistant", "plannerResponse"):
            sub = obj.get(subkey)
            if isinstance(sub, dict):
                candidates.extend([sub.get("model"), sub.get("modelName"), sub.get("resolvedModel")])
        for cand in candidates:
            if isinstance(cand, str) and not is_unresolved_model(cand):
                return cand.strip()
    return None
