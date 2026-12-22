"""Configuration loading, layered merge precedence, TOFU-protected repo overlay & validation.

100% Python stdlib, >=3.9 compatible.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from high_council.core.pathmatch import is_high_risk_path

VALID_BACKENDS = frozenset({"agy_cli", "claude_cli", "fake"})
DEFAULT_MAX_ROUNDS = 1
DEFAULT_MAX_ROUNDS_LIMIT = 5
DEFAULT_MEMBER_TIMEOUT_S = 600
DEFAULT_MAX_BUDGET_USD = 5.0
DEFAULT_MAX_REVIEW_COST_USD = 15.0
SHORT_ID_RE = re.compile(r"^[a-z0-9-]+$")
SECRET_GLOB_CHARSET_RE = re.compile(r"^[A-Za-z0-9._*?/-]+$")
MAX_SECRET_EXTRA_ENTRIES = 32
MAX_SECRET_EXTRA_LEN = 128

REPO_OVERLAY_ALLOWED_KEYS = frozenset(
    {
        "disabled_members",
        "enforcement_mode",
        "min_successful_reviewers",
        "max_rounds",
        "max_user_pauses",
        "high_risk_globs_extra",
        "plan_path_globs_extra",
        "secret_deny_basenames_extra",
        "secret_deny_dir_globs_extra",
    }
)


class ConfigError(ValueError):
    """Raised when trusted configuration violates load-time invariants."""


def default_plugin_root() -> Path:
    # src/high_council/core/config.py -> repo root
    return Path(__file__).resolve().parent.parent.parent.parent


def get_config_home() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(os.path.expanduser(xdg)) / "high-council"
    return Path(os.path.expanduser("~/.config")) / "high-council"


def get_trusted_overlays_path() -> Path:
    return get_config_home() / "trusted_overlays.json"


def _read_json_file(path: Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ConfigError(f"Config file must contain a JSON object: {path}")
    return data


def _deep_merge_trusted(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Deep-merge trusted config layers 1->2->3->4."""
    result = copy.deepcopy(base)
    for key, val in override.items():
        if key == "members" and isinstance(val, list):
            by_id: dict[str, dict[str, Any]] = {
                str(m["id"]): copy.deepcopy(m) for m in result.get("members", [])
            }
            order = [str(m["id"]) for m in result.get("members", [])]
            for item in val:
                if not isinstance(item, Mapping) or "id" not in item:
                    raise ConfigError("Each member override entry must be an object with 'id'")
                mid = str(item["id"])
                if mid in by_id:
                    by_id[mid] = _deep_merge_dict(by_id[mid], item)
                else:
                    by_id[mid] = copy.deepcopy(dict(item))
                    order.append(mid)
            result["members"] = [by_id[mid] for mid in order]
        elif key == "interception" and isinstance(val, Mapping):
            cur = dict(result.get("interception") or {})
            for ik, iv in val.items():
                if ik.endswith("_extra") and isinstance(iv, list):
                    existing = list(cur.get(ik) or [])
                    for entry in iv:
                        if entry not in existing:
                            existing.append(entry)
                    cur[ik] = existing
                else:
                    cur[ik] = copy.deepcopy(iv)
            result["interception"] = cur
        elif isinstance(val, Mapping) and isinstance(result.get(key), dict):
            result[key] = _deep_merge_dict(result[key], val)
        else:
            result[key] = copy.deepcopy(val)
    return result


def _deep_merge_dict(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(dict(base))
    for k, v in override.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def resolve_member_model(member: Mapping[str, Any], effort: str | None = None) -> str:
    """Resolve model string for a member & effort with configured fallbacks."""
    mbe = member.get("model_by_effort")
    default_effort = str(member.get("default_effort") or "high")
    selected = effort or default_effort
    if isinstance(mbe, Mapping):
        cand = mbe.get(selected) or mbe.get(default_effort)
        if isinstance(cand, str) and cand.strip():
            return cand.strip()
    model = member.get("model")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return ""


def round_limit(loop_guards: Mapping[str, Any]) -> int:
    """Most rounds an agent may request for one review; never below the configured default."""
    limit = int(loop_guards.get("max_rounds_limit") or DEFAULT_MAX_ROUNDS_LIMIT)
    return max(limit, int(loop_guards.get("max_rounds", DEFAULT_MAX_ROUNDS)))


def select_effort(
    member: Mapping[str, Any],
    kind: str,
    plan_path: str | None,
    context_paths: Sequence[str],
    workspace_root: str,
    cfg: Mapping[str, Any],
) -> str:
    """Choose plan_effort vs default_effort for a member on this review."""
    plan_effort = str(member.get("plan_effort") or member.get("default_effort") or "high")
    default_effort = str(member.get("default_effort") or "high")
    if kind in ("spec", "plan"):
        return plan_effort
    if plan_path and is_high_risk_path(plan_path, workspace_root, cfg):
        return plan_effort
    for cp in context_paths:
        if is_high_risk_path(cp, workspace_root, cfg):
            return plan_effort
    return default_effort


MAX_MEMBER_TIMEOUT_S = 1800
WARN_MEMBER_TIMEOUT_S = 900


def _clamp_member_timeouts(cfg: dict[str, Any], warnings: list[str]) -> None:
    """Cap a member's ``timeout_seconds`` at 1800 and warn above 900 (plan §2.4): one long timeout
    already spends most of a review's wasted-time budget."""
    for m in cfg.get("members") or []:
        if not isinstance(m, dict):
            continue
        try:
            t = int(m.get("timeout_seconds") or DEFAULT_MEMBER_TIMEOUT_S)
        except (TypeError, ValueError):
            continue
        if t > MAX_MEMBER_TIMEOUT_S:
            warnings.append(
                f"Member '{m.get('id')}' timeout_seconds={t} is capped at {MAX_MEMBER_TIMEOUT_S}."
            )
            m["timeout_seconds"] = MAX_MEMBER_TIMEOUT_S
        elif t > WARN_MEMBER_TIMEOUT_S:
            warnings.append(
                f"Member '{m.get('id')}' timeout_seconds={t} is above {WARN_MEMBER_TIMEOUT_S}; one timeout "
                "spends most of the review's wasted-time budget."
            )


def _validate_trusted_config(cfg: Mapping[str, Any]) -> None:
    members = cfg.get("members")
    if not isinstance(members, list) or not members:
        raise ConfigError("Config must define a non-empty 'members' list")

    seen_ids: set[str] = set()
    seen_short_ids: set[str] = set()
    for m in members:
        if not isinstance(m, Mapping):
            raise ConfigError("Each member must be a JSON object")
        mid = str(m.get("id") or "").strip()
        sid = str(m.get("short_id") or "").strip()
        backend = str(m.get("backend") or "").strip()
        if not mid:
            raise ConfigError("Member missing non-empty 'id'")
        if mid in seen_ids:
            raise ConfigError(f"Duplicate member.id: {mid}")
        seen_ids.add(mid)

        if not sid or not SHORT_ID_RE.match(sid):
            raise ConfigError(f"Invalid member.short_id '{sid}' for member '{mid}'")
        if sid in seen_short_ids:
            raise ConfigError(f"Duplicate member.short_id: {sid}")
        seen_short_ids.add(sid)

        if backend not in VALID_BACKENDS:
            raise ConfigError(f"Invalid backend '{backend}' for member '{mid}'")

        if m.get("enabled", True):
            for eff_key in ("default_effort", "plan_effort"):
                eff = str(m.get(eff_key) or m.get("default_effort") or "high")
                if not resolve_member_model(m, eff):
                    raise ConfigError(
                        f"Enabled member '{mid}' does not resolve a non-empty model for {eff_key}='{eff}'"
                    )

    lg = cfg.get("loop_guards") or {}
    if int(lg.get("min_successful_reviewers", 0)) < 1:
        raise ConfigError("loop_guards.min_successful_reviewers must be >= 1")
    if int(lg.get("max_rounds", 0)) < 1:
        raise ConfigError("loop_guards.max_rounds must be >= 1")
    raw_limit = lg.get("max_rounds_limit", DEFAULT_MAX_ROUNDS_LIMIT)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
        raise ConfigError("loop_guards.max_rounds_limit must be an integer >= 1")
    if "max_review_cost_usd" in lg and lg["max_review_cost_usd"] is not None:
        raw_cap = lg["max_review_cost_usd"]
        if isinstance(raw_cap, bool) or not isinstance(raw_cap, (int, float)) or float(raw_cap) <= 0.0:
            raise ConfigError("loop_guards.max_review_cost_usd must be a number > 0 or null")


def _compute_overlay_sha256(overlay_path: Path) -> str:
    return hashlib.sha256(overlay_path.read_bytes()).hexdigest()


def _load_trusted_overlays_store() -> dict[str, str]:
    store_path = get_trusted_overlays_path()
    if not store_path.is_file():
        return {}
    try:
        data = json.loads(store_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_trusted_overlays_store(store: Mapping[str, str]) -> None:
    store_path = get_trusted_overlays_path()
    store_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path = store_path.with_suffix(".tmp")
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dict(store), f, indent=2, sort_keys=True)
            f.write("\n")
    except Exception:
        try:
            os.unlink(str(tmp_path))
        except OSError:
            pass
        raise
    os.replace(str(tmp_path), str(store_path))


def trust_repo_overlay(workspace_root: str) -> tuple[str, str]:
    """Pin (realpath(workspace_root), sha256(.high-council.json)) in trusted_overlays.json."""
    ws_real = os.path.realpath(workspace_root)
    overlay_path = Path(ws_real) / ".high-council.json"
    if not overlay_path.is_file():
        raise FileNotFoundError(f"No .high-council.json found in {ws_real}")
    digest = _compute_overlay_sha256(overlay_path)
    store = _load_trusted_overlays_store()
    store[ws_real] = digest
    _save_trusted_overlays_store(store)
    return ws_real, digest


def untrust_repo_overlay(workspace_root: str) -> bool:
    ws_real = os.path.realpath(workspace_root)
    store = _load_trusted_overlays_store()
    if ws_real in store:
        del store[ws_real]
        _save_trusted_overlays_store(store)
        return True
    return False


def check_repo_overlay_trust(workspace_root: str) -> dict[str, Any]:
    """Return TOFU status for <workspace_root>/.high-council.json."""
    ws_real = os.path.realpath(workspace_root)
    overlay_path = Path(ws_real) / ".high-council.json"
    if not overlay_path.is_file():
        return {"present": False, "trusted": False, "workspace_root": ws_real, "sha256": None}
    digest = _compute_overlay_sha256(overlay_path)
    store = _load_trusted_overlays_store()
    pinned = store.get(ws_real)
    return {
        "present": True,
        "trusted": pinned == digest,
        "workspace_root": ws_real,
        "sha256": digest,
        "pinned_sha256": pinned,
    }


def _validate_secret_extra_list(
    entries: Any, *, allow_slash: bool, key_name: str, warnings: list[str]
) -> list[str]:
    if not isinstance(entries, list):
        warnings.append(f"Repo overlay '{key_name}' must be a list; ignored.")
        return []
    valid: list[str] = []
    for raw in entries[:MAX_SECRET_EXTRA_ENTRIES]:
        if not isinstance(raw, str) or not raw or len(raw) > MAX_SECRET_EXTRA_LEN:
            warnings.append(f"Repo overlay '{key_name}' contains invalid length/type entry; skipped.")
            continue
        if not SECRET_GLOB_CHARSET_RE.match(raw):
            warnings.append(f"Repo overlay '{key_name}' entry '{raw}' failed charset check; skipped.")
            continue
        if not allow_slash and "/" in raw:
            warnings.append(
                f"Repo overlay '{key_name}' entry '{raw}' must not contain '/'; skipped."
            )
            continue
        valid.append(raw)
    if len(entries) > MAX_SECRET_EXTRA_ENTRIES:
        warnings.append(
            f"Repo overlay '{key_name}' exceeded {MAX_SECRET_EXTRA_ENTRIES} entries; truncated."
        )
    return valid


def _apply_clamped_repo_overlay(
    trusted_cfg: dict[str, Any],
    overlay: Mapping[str, Any],
    warnings: list[str],
) -> tuple[dict[str, Any], list[str]]:
    """Apply TOFU-approved repo overlay clamped strictly against trusted_cfg."""
    cfg = copy.deepcopy(trusted_cfg)
    repo_disabled_members: list[str] = []

    for k in overlay.keys():
        if k not in REPO_OVERLAY_ALLOWED_KEYS:
            warnings.append(f"Repo overlay key '{k}' is not permitted and was ignored.")

    # 1. disabled_members: validate first; reject ENTIRE overlay if 0 enabled members remain
    if "disabled_members" in overlay:
        raw_dm = overlay["disabled_members"]
        if not isinstance(raw_dm, list) or not all(isinstance(x, str) for x in raw_dm):
            warnings.append("Repo overlay 'disabled_members' must be list[str]; ignored.")
        else:
            known_ids = {m["id"] for m in cfg["members"]}
            to_disable = [x for x in raw_dm if x in known_ids]
            remaining_enabled = [
                m for m in cfg["members"] if m.get("enabled", True) and m["id"] not in to_disable
            ]
            if not remaining_enabled:
                warnings.append(
                    "Repo overlay 'disabled_members' would leave 0 enabled members; "
                    "rejecting entire repo overlay."
                )
                return trusted_cfg, []
            repo_disabled_members = to_disable

    # 2. enforcement_mode: tighten to "strict" only
    if "enforcement_mode" in overlay:
        em = overlay["enforcement_mode"]
        if em == "strict":
            cfg["interception"]["enforcement_mode"] = "strict"
        else:
            warnings.append(
                f"Repo overlay enforcement_mode='{em}' ignored (only tightening to 'strict' is permitted)."
            )

    # 3. min_successful_reviewers: clamp to [trusted_min, len(enabled_members)]
    enabled_count = sum(
        1 for m in cfg["members"] if m.get("enabled", True) and m["id"] not in repo_disabled_members
    )
    trusted_min = int(trusted_cfg["loop_guards"]["min_successful_reviewers"])
    if "min_successful_reviewers" in overlay:
        raw_min = overlay["min_successful_reviewers"]
        if isinstance(raw_min, int) and not isinstance(raw_min, bool):
            upper = max(trusted_min, enabled_count)
            clamped = max(trusted_min, min(raw_min, upper))
            cfg["loop_guards"]["min_successful_reviewers"] = clamped
        else:
            warnings.append("Repo overlay 'min_successful_reviewers' must be int; ignored.")

    # 4. max_rounds: clamp to [min(2, trusted_max_rounds), trusted_max_rounds]
    trusted_max_rounds = int(trusted_cfg["loop_guards"]["max_rounds"])
    if "max_rounds" in overlay:
        raw_mr = overlay["max_rounds"]
        if isinstance(raw_mr, int) and not isinstance(raw_mr, bool):
            lower = min(2, trusted_max_rounds)
            cfg["loop_guards"]["max_rounds"] = max(lower, min(raw_mr, trusted_max_rounds))
        else:
            warnings.append("Repo overlay 'max_rounds' must be int; ignored.")

    # 5. max_user_pauses: clamp to [min(1, trusted_max_user_pauses), trusted_max_user_pauses]
    trusted_max_pauses = int(trusted_cfg["loop_guards"]["max_user_pauses"])
    if "max_user_pauses" in overlay:
        raw_mp = overlay["max_user_pauses"]
        if isinstance(raw_mp, int) and not isinstance(raw_mp, bool):
            lower = min(1, trusted_max_pauses)
            cfg["loop_guards"]["max_user_pauses"] = max(lower, min(raw_mp, trusted_max_pauses))
        else:
            warnings.append("Repo overlay 'max_user_pauses' must be int; ignored.")

    # 6. Path globs extra (compiled as globs, NEVER raw regexes)
    for gkey in ("high_risk_globs_extra", "plan_path_globs_extra"):
        if gkey in overlay:
            vals = overlay[gkey]
            if isinstance(vals, list) and all(isinstance(x, str) and x.strip() for x in vals):
                existing = list(cfg["interception"].get(gkey) or [])
                for v in vals:
                    if v not in existing:
                        existing.append(v)
                cfg["interception"][gkey] = existing
            else:
                warnings.append(f"Repo overlay '{gkey}' must be list[str]; ignored.")

    # 7. Secret deny extra (strict charset/count/len validation)
    if "secret_deny_basenames_extra" in overlay:
        extra_b = _validate_secret_extra_list(
            overlay["secret_deny_basenames_extra"],
            allow_slash=False,
            key_name="secret_deny_basenames_extra",
            warnings=warnings,
        )
        existing_b = list(cfg["provider_env"].get("secret_deny_basenames") or [])
        for b in extra_b:
            if b not in existing_b:
                existing_b.append(b)
        cfg["provider_env"]["secret_deny_basenames"] = existing_b

    if "secret_deny_dir_globs_extra" in overlay:
        extra_d = _validate_secret_extra_list(
            overlay["secret_deny_dir_globs_extra"],
            allow_slash=True,
            key_name="secret_deny_dir_globs_extra",
            warnings=warnings,
        )
        existing_d = list(cfg["provider_env"].get("secret_deny_dir_globs") or [])
        for d in extra_d:
            if d not in existing_d:
                existing_d.append(d)
        cfg["provider_env"]["secret_deny_dir_globs"] = existing_d

    return cfg, repo_disabled_members


@dataclass
class LoadedConfig:
    config: dict[str, Any]
    trusted_config: dict[str, Any]
    repo_disabled_members: list[str] = field(default_factory=list)
    repo_overlay_status: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def db_path(self) -> str:
        raw = str((self.config.get("storage") or {}).get("db_path") or "~/.config/high-council/ledger.db")
        return os.path.expanduser(raw)

    @property
    def transcript_dir(self) -> str:
        raw = str((self.config.get("storage") or {}).get("transcript_dir") or "~/.config/high-council/transcripts")
        return os.path.expanduser(raw)


def load_config(
    workspace_root: str | None = None,
    plugin_root: Path | None = None,
    *,
    include_repo_overlay: bool = True,
) -> LoadedConfig:
    """Load configuration across trusted layers 1->2->3->4, then TOFU-approved layer 5."""
    root = plugin_root or default_plugin_root()
    default_path = root / "config" / "council.default.json"
    cfg = _read_json_file(default_path)
    warnings: list[str] = []

    # Layer 2: User global config
    user_cfg = get_config_home() / "council.json"
    if user_cfg.is_file():
        cfg = _deep_merge_trusted(cfg, _read_json_file(user_cfg))

    # Layer 3: Harness plugin data dir
    for env_key in ("CLAUDE_PLUGIN_DATA", "PLUGIN_DATA"):
        data_dir = os.environ.get(env_key)
        if data_dir:
            p = Path(os.path.expanduser(data_dir)) / "council.json"
            if p.is_file():
                cfg = _deep_merge_trusted(cfg, _read_json_file(p))
            break

    # Layer 4: Explicit user override env var
    env_cfg = os.environ.get("HIGH_COUNCIL_CONFIG")
    if env_cfg:
        p = Path(os.path.expanduser(env_cfg))
        if p.is_file():
            cfg = _deep_merge_trusted(cfg, _read_json_file(p))
        else:
            warnings.append(f"HIGH_COUNCIL_CONFIG file not found: {p}")

    _validate_trusted_config(cfg)
    _clamp_member_timeouts(cfg, warnings)
    trusted_cfg = copy.deepcopy(cfg)

    # Layer 5: Optional repo-local overlay (TOFU hash-pinned & clamped LAST!)
    repo_disabled_members: list[str] = []
    overlay_status: dict[str, Any] = {"present": False, "trusted": False}
    if include_repo_overlay and workspace_root:
        overlay_status = check_repo_overlay_trust(workspace_root)
        if overlay_status["present"]:
            if overlay_status["trusted"]:
                overlay_path = Path(overlay_status["workspace_root"]) / ".high-council.json"
                try:
                    overlay_data = _read_json_file(overlay_path)
                    cfg, repo_disabled_members = _apply_clamped_repo_overlay(
                        trusted_cfg, overlay_data, warnings
                    )
                except (OSError, json.JSONDecodeError, ConfigError) as exc:
                    warnings.append(f"Failed to parse trusted repo overlay: {exc}")
            else:
                warnings.append(
                    f"Untrusted repo overlay ignored at {overlay_status['workspace_root']}/.high-council.json. "
                    f"Run `scripts/high-council trust \"{overlay_status['workspace_root']}\"` to approve."
                )

    return LoadedConfig(
        config=cfg,
        trusted_config=trusted_cfg,
        repo_disabled_members=repo_disabled_members,
        repo_overlay_status=overlay_status,
        warnings=warnings,
    )
