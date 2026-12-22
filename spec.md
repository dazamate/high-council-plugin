# High Council Plugin — Specification (v1.4)

## 1. Overview, Goals & Non-Goals

**High Council** is a harness-agnostic multi-model peer-review plugin. When an owning AI model produces a spec, plan, feature design, or bug-fix design, High Council submits it in parallel to every enabled council member **except** the requesting model (or vendor) and guides structured triage until convergence.

### Default Roster
- **Gemini 4 Carbon** (`agy` CLI) — default reasoning reviewer over Gemini Neon (Neon is typically the fast worker model; under `self_exclusion.scope: "model"`, when Neon is the owner, **both** Carbon and Fable review its work with no warning).
- **Claude Fable** (`claude` CLI) — default cross-vendor reviewer using local subscription/OAuth auth.
- **Claude Opus 5.5** (`agy` CLI) — shipped `"enabled": false` in defaults as a one-line toggle for users who work primarily in Carbon or Fable and want ≥2 reviewers on every run.

### Core Goals
- **Review whatever is handed to it (no forced files):** High Council accepts either an existing file path (`plan_path`, e.g., `plan.md`, `spec.md`, `$CLAUDE_CONFIG_DIR/plans/...`, Antigravity artifact) **or** inline text (`content`), plus optional read-only `context_paths` (e.g., an existing `spec.md` to cross-check a plan against). It never forces target repositories to create `spec.md` or `plan.md`.
- **Exclude the requester:** Every enabled council member except the requesting model family (or vendor) reviews at its configured effort (`high` default; `plan_effort` for specs/plans/high-risk changes where supported).
- **Owner stays in charge:** Reviewers return structured critiques (`critical | high | medium | low`) backed by server-verified structured evidence. The owning model triages in context, updates the artifact, and re-submits when blocking issues remain.
- **Guaranteed termination without silent fail-open:** Explicit Round 2+ verdicts per prior finding (no closure by silence), unified peer fallback if a raising member fails a round, per-member full-review tracking, failure- and rate-limit-aware retries, server-enforced locked user decisions, bounded user pauses (`max_user_pauses`), hard round caps (`max_rounds`), and an explicit `Status × Tool` transition table eliminate infinite loops, deadlocks, and unreviewed passes.

### Non-Goals & Platform Scope (v1)
- **OS support:** **Linux and macOS (POSIX) only** in v1. Windows is unsupported (relies on POSIX `start_new_session`, `os.killpg`, `0600` file modes, and POSIX shell launchers). *(Note: macOS-specific behaviors such as `ps -o lstart=`, Keychain auth, and Homebrew `PATH` must be verified on a macOS runner or explicitly labeled untested until validated on macOS.)*
- **No Docker distribution in v1:** CLI backends (`agy`, `claude`) depend on host binaries, OS keyring/OAuth auth, arbitrary workspace paths, and the local SQLite ledger. Keeping transport and provider layers decoupled preserves a clean path to Streamable HTTP + Docker once direct API providers are added.
- **No `diff`/code-review kind in v1:** Review kinds are limited to `spec`, `plan`, `feature_design`, and `fix_design`.

---

## 2. Terminology, Identifiers & Status Enums

### Identifiers
| Identifier | Scope | Source |
| :--- | :--- | :--- |
| `conversation_id` | One harness chat session (primary ledger key) | Antigravity `conversationId` (with `rootConversationId` recorded separately so child subagents don't collide on strict `Stop`); Claude Code `session_id`; M1/no-hook fallback `instance:<server_instance_id>` (bound to first correlated `conversation_id` once hooks run so later hook fail-opens never flip identity back to `instance:<id>`) |
| `review_id` | One High Council review lifecycle (Rounds 1..N) | Server-generated `hc-YYYYMMDD-<6hex>` |
| `server_instance_id` | One running MCP server OS process | Random UUIDv4 generated on MCP server startup (multi-window CAS, job ownership, and M1 fallback conversation key) |
| `canonical_plan_key` | Stable identity for active-review dedupe | `realpath(plan_path)` for file-backed reviews; `inline:<kind>:<slug(topic_key)>` when `topic_key` is provided (else `inline:<kind>`) for inline content |
| `finding_id` | One server-assigned finding within a review | `R<round>-<member.short_id>-<seq>` (e.g., `R1-carbon-01`, `R1-fable-02`); PK is `(review_id, finding_id)` |
| `prompt_id` | One user turn (optional; for task-scoped tracking) | Claude Code `prompt_id` (if present); Antigravity turn counter / `lastUserInput` hash |

### Status Enums (Three Distinct Domains)
- **`ReviewStatus`** (`reviews.status`):
  - **Non-terminal (active):** `RUNNING | ACTIVE | AWAITING_USER_INPUT | NEEDS_RETRY | INTERRUPTED`
  - **Ready to finalize (strict-gate-allowed when on-disk plan hash is clean):** `CONVERGED | DIMINISHING_RETURNS | MAX_ROUNDS_REACHED` *(note: `CONVERGED` and `DIMINISHING_RETURNS` may still be re-opened via `council_next_round` if `round < max_rounds` and the plan changes past finalize budget)*
  - **Terminal (strict-gate-allowed when on-disk plan hash is clean):** `FINALIZED | SKIPPED`
  - **Hard-stopped (NOT strict-gate-allowed):** `REVIEW_UNAVAILABLE | CANCELLED`
- **`RoundStatus`** (`review_rounds.status`):
  `RUNNING | COMPLETED | FAILED | INTERRUPTED`
- **`MemberStatus`** (`round_member_results.status`):
  `RUNNING | OK | TIMEOUT | ERROR | INVALID_OUTPUT | RATE_LIMITED | BUSY | AUTH_ERROR | BUDGET_EXCEEDED | CANARY_FAILED | CONFIG_ERROR | INTERRUPTED | BENCHED | COOLING`
  - `BENCHED` and `COOLING` are **synthetic** rows: the member was held back and nothing was spawned. They are excluded from spawned-attempt totals (`total_attempts`, `rounds_failed`) in `review_summary`. See §9 *Member Guards* for the full status table.
  - **Success:** ONLY `OK` (exit code 0, valid CLI `stream-json` envelope, passing `init.tools` security check, and valid schema JSON) counts toward `min_successful_reviewers` and marks `full_review_completed`.
  - **Non-retryable failures:** `AUTH_ERROR`, `BUDGET_EXCEEDED`, `CANARY_FAILED`, `CONFIG_ERROR` (invalid model slug, unsupported effort level, missing binary, unknown CLI flag — never auto-trigger `NEEDS_RETRY`).
  - **Retryable failures:** `ERROR`, `INVALID_OUTPUT`, `INTERRUPTED` (bounded by `retry_count`), `TIMEOUT` (only while `ok < effective_min_ok`, or when `council_next_round` passes `include_timeouts=True`), and `RATE_LIMITED` / `BUSY` (deferred: handled with cooldown `RETRY_AFTER` via dedicated `rate_limit_retries` budget without burning the regular retry). A benched member is never a retry target.
- **Canary Runner Outcome (internal):** `PASSED | CANARY_INCONCLUSIVE | CANARY_FAILED` (inconclusive polite refusals retry up to 2 times before failing closed as `CANARY_FAILED`).

---

## 3. Architecture & Runtime Constraints

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                    Harness (Antigravity / Claude Code / Other)          │
│                                                                         │
│  ┌───────────────────────┐  ┌─────────────────────┐  ┌───────────────┐  │
│  │ Rules / Skills        │  │ Thin Hook Adapters  │  │ Owning Model  │  │
│  │ (AGENTS.md, SKILL.md) │  │ (plain python3 -I   │  │               │  │
│  │                       │  │  hook_cli.py)       │  │               │  │
│  └───────────┬───────────┘  └──────────┬──────────┘  └───────┬───────┘  │
└──────────────┼─────────────────────────┼─────────────────────┼──────────┘
               │                         │                     │ MCP stdio
               │                         │ (stdlib SQLite)     │ (scripts/high-council-mcp)
               │                         ▼                     ▼
               │              ┌──────────────────────────────────────────┐
               │              │       High Council Core Package          │
               │              │                                          │
               │              │  high_council.core (100% stdlib, >=3.9)  │
               │              │  • SQLite WAL Ledger + BEGIN IMMEDIATE   │
               │              │    Schema Migration (0600, no RETURNING) │
               │              │  • Config (+ TOFU overlay), Identity,    │
               │              │    PathMatch, Intent                     │
               │              │  • Hook Gate Engine (`hook_cli.py`)      │
               │              │                                          │
               │              │  high_council.server (MCP, >=3.10)       │
               │              │  • MCP Server (8 tools, idempotent, CAS) │
               │              │  • Convergence, Structured Evidence      │
               │              │  • Transcript Writer + Doctor            │
               │              │  • Pluggable Providers (clean env allow) │
               │              └───────────┬──────────────────┬───────────┘
               │                          │ parallel (stdin) │ parallel (stdin)
               │                          ▼                  ▼
               │                 ┌─────────────────┐ ┌─────────────────┐
               │                 │ agy -p          │ │ claude -p       │
               │                 │ (Gemini Carbon) │ │ --safe-mode     │
               │                 │ stream-json +   │ │ --restricted    │
               │                 │ sandbox/deny    │ │ stream-json     │
               │                 └─────────────────┘ │ (Claude Fable)  │
               │                                     └─────────────────┘
```

### Runtime & Packaging Requirements
- **Python & SQLite version split:**
  - `high_council.core.*` and `hook_cli.py`: **100% Python stdlib, Python `>=3.9` compatible** (no Python 3.10-only syntax or runtime stdlib APIs; use `from __future__ import annotations`; verified by AST checks AND real Python 3.9 pytest runs).
  - Declare `MIN_SQLITE_VERSION = (3, 24, 0)` (for `ON CONFLICT ... DO UPDATE` upsert) and check `sqlite3.sqlite_version_info >= MIN_SQLITE_VERSION` at startup; forbid SQLite `RETURNING` (3.35+) and `STRICT` (3.37+) via static tests so stock macOS `/usr/bin/python3` works cleanly.
  - `high_council.server.*`: `requires-python = ">=3.10"`, launched via `uv` managed environment.
- **Hook execution (`python3 -I`, never `uv run`):** All harness hooks invoke `python3 -I <plugin_root>/src/high_council/hook_cli.py --harness <harness> --event <event>` directly (isolated mode: ignores `PYTHONPATH`, `PYTHONSTARTUP`, user site-packages, and `cwd` on `sys.path`; lightweight target `<150ms`; in Antigravity `hooks.json`, hook `cwd` is the plugin root so relative `./src/high_council/hook_cli.py` is used). `hook_cli.py` MUST, in exact order at top of file (using Python 3.8+-valid syntax so no `SyntaxError` precedes the version check):
  1. `import os, sys` ONLY at module top level, plus a tiny zero-import helper `_noop_json(argv)` that emits **event-aware valid no-op JSON** (`{"decision": "allow"}` for Antigravity `PreToolUse`, `{"decision": "stop"}` for Antigravity `Stop`, `{}` for all other Antigravity events and all Claude Code events) so Antigravity's required `decision` field is never violated.
  2. Immediately emit `_noop_json(sys.argv)` and exit `0` when `os.environ.get("HIGH_COUNCIL_REVIEWER") == "1"`.
  3. Check `sys.version_info < (3, 9)` → emit `_noop_json(sys.argv)` with stderr warning and exit `0`.
  4. Enter a top-level fail-open `try:` block that wraps **all remaining imports** (`pathlib`, `json`, `sqlite3`, `high_council.core.*`) and `main()`, logging tracebacks to `~/.config/high-council/hook-errors.log` (`0600`) and emitting `_noop_json(sys.argv)` on any unexpected error so hook/import bugs never brick a user session.
  5. Inside that `try:` block, insert `<plugin_root>/src` (`str(Path(__file__).resolve().parent.parent)`) at `sys.path[0]` BEFORE importing `high_council.core`.
  6. Resolve `db_path` via `core/config.py` (trusted layers 1, 2, 3, 5) so hooks and the MCP server ALWAYS open the identical SQLite database, using `PRAGMA busy_timeout=1000` in hooks (vs `5000` in the MCP server).
- **POSIX Launchers (`scripts/high-council-mcp` & `scripts/high-council`):**
  - Placed under `scripts/` (Antigravity Marketplace bundles guarantee `0755` permissions under `scripts/`). As extra defense against stripped `+x` bits, `mcp_config.json` / `.mcp.json` may invoke `"/bin/sh", ["${PLUGIN_ROOT}/scripts/high-council-mcp"]` (verified in P0.6). CLI commands (`doctor`, `trust`) are invoked via `scripts/high-council`.
  - **MUST NEVER `cd` in the parent shell:** Resolve `$PLUGIN_ROOT` in a subshell (`PLUGIN_ROOT="$(cd "$(dirname "$0")/.." && pwd)"`) so the launcher preserves `cwd` as the workspace root.
  - **GUI-safe `PATH` augmentation:** Append/prepend common install locations (`$HOME/.local/bin`, `$HOME/.cargo/bin`, `/opt/homebrew/bin`, `/usr/local/bin`) if missing so GUI-launched harnesses find `uv`, `claude`, and `agy` reliably.
  - **Portable, race-free, version-keyed venv sync & fast warm exec:**
    - Resolve `VENV_BASE` in order `${CLAUDE_PLUGIN_DATA}/venvs` → `${PLUGIN_DATA}/venvs` → `${XDG_CACHE_HOME:-$HOME/.cache}/high-council/venvs`.
    - Invoke a small portable `python3 -I` helper (stdlib `hashlib.sha256` + `fcntl.flock` + `subprocess` — no Linux-only `sha256sum` or `flock` binaries!) that:
      1. Computes `stamp = sha256(pyproject.toml + uv.lock + $PLUGIN_ROOT)[:16]` and sets `VENV_DIR = "$VENV_BASE/venv-$stamp"` (storing `.plugin-stamp` inside `$VENV_DIR` because installed `$PLUGIN_ROOT` is read-only in Antigravity, and allowing two plugin versions to coexist without thrashing).
      2. Checks fast path: if `$VENV_DIR/.plugin-stamp` matches AND `$VENV_DIR/bin/high-council-mcp` exists AND `os.path.exists("$VENV_DIR/bin/python")` (detects broken symlinks after macOS `brew upgrade python`), prints `$VENV_DIR` and exits immediately.
      3. Otherwise acquires an exclusive `fcntl.flock` on `$VENV_BASE/sync-$stamp.lock` and **runs `uv sync --frozen --no-dev --project "$PLUGIN_ROOT"` inside the Python helper while holding the lock**, with `UV_PROJECT_ENVIRONMENT=$VENV_DIR` and **`stdout=sys.stderr`** (critical: `stdout` is the MCP JSON-RPC channel and MUST NEVER receive `uv` progress output!). Writes `$VENV_DIR/.plugin-stamp` before releasing the lock.
    - The shell wrapper reads `VENV_DIR` and immediately runs **`exec "$VENV_DIR/bin/high-council-mcp"`** (~25ms warm startup, zero `uv` overhead).

---

## 4. Configuration, Merge Precedence & TOFU-Protected Project Overlay

### Precedence Order (Trusted Layers First, Repo Overlay Clamped Last!)
1. Built-in plugin default: `<plugin_root>/config/council.default.json`
2. User global config: `~/.config/high-council/council.json`
3. Harness plugin data dir: `$CLAUDE_PLUGIN_DATA/council.json` or `$PLUGIN_DATA/council.json`
4. Explicit user override env var: `$HIGH_COUNCIL_CONFIG`
   *(Layers 1 → 2 → 3 → 4 merge first into the authoritative `trusted_config` baseline.)*
5. **Optional repo-local overlay (applied LAST as a clamped overlay against `trusted_config`):** `<workspace_root>/.high-council.json`
   - **Trust-On-First-Use (TOFU) approval required:** Because even a tighten-only overlay in an untrusted repository could enable `strict` mode, set `plan_path_globs_extra: ["**"]` / `high_risk_globs_extra: ["**"]`, or raise `min_successful_reviewers` (forcing `xhigh` cost, loop continuation, and cross-vendor transmission), `.high-council.json` is **ignored with a visible warning** unless its exact `(realpath(workspace_root), sha256(file_bytes))` is recorded in `~/.config/high-council/trusted_overlays.json` (`0600`, populated via `scripts/high-council trust <workspace>` or explicit user approval via MCP Elicitation). Any edit to `.high-council.json` invalidates the hash until re-approved.
   - **Strict key allow-list & clamps (even when trusted):** ONLY these keys are accepted; every unlisted key (including `storage.*`, `provider_env.*`, `members`, `max_budget_usd`, `self_exclusion`, `verify_evidence`, `canary_policy`) is **rejected and ignored with a warning**:
     - `disabled_members: list[str]` — may disable existing member IDs; if disabling leaves `0` globally enabled members, reject the entire overlay with an error. At review snapshot time (post-self-exclusion), if `disabled_members` would leave `0` post-exclusion reviewers while `trusted_config` has `>= 1`, ignore `disabled_members` for that review with a visible warning.
     - `enforcement_mode`: `"strict"` only (can tighten `advisory` → `strict`, never weaken).
     - `min_successful_reviewers: int`: may raise, clamped to `[trusted_min, len(enabled_members)]` at load time AND **re-clamped to `max(1, min(configured_min, len(participants)))` at review snapshot time** (when `len(participants) >= 1`; if `len(participants) == 0`, return `REVIEW_UNAVAILABLE` — never clamp to `0`!).
     - `max_rounds: int`: clamped to `[min(2, trusted_max_rounds), trusted_max_rounds]`.
     - `max_user_pauses: int`: clamped to `[min(1, trusted_max_user_pauses), trusted_max_user_pauses]`.
     - `high_risk_globs_extra: list[str]`, `plan_path_globs_extra: list[str]`: **literal POSIX/recursive path globs ONLY (compiled to safe anchored regexes by `core/pathmatch.py` — NEVER raw user regexes)** (kept explicitly distinct from trusted `*_patterns` regexes in `core/config.py`).
     - `secret_deny_basenames_extra: list[str]`, `secret_deny_dir_globs_extra: list[str]`: **strictly validated** to prevent silent `--settings` validation failure: charset `^[A-Za-z0-9._*?/-]+$` (basename entries MUST NOT contain `/`), max `32` entries per list, max `128` chars per entry; invalid entries are rejected with a warning and never passed to CLI `--settings`.

### Config Validation & Merge Semantics (Trusted Layers 1–4)
- Scalar and object keys deep-merge (`override` wins).
- `members` array merges **by `member.id`** (override fields on an existing ID, append new IDs, or toggle `"enabled": false`).
- Pattern lists under `interception` (`*_patterns` are trusted regexes; `*_globs_extra` are glob-compiled) replace if specified, or append via `*_extra` keys.
- **Load-time invariants:**
  - Unique `member.id`, unique non-empty lowercase alphanumeric `member.short_id` (`^[a-z0-9-]+$`), valid `backend`.
  - Every enabled member resolves a non-empty model string for both `default_effort` and `plan_effort`.
  - `loop_guards.min_successful_reviewers >= 1` and `loop_guards.max_rounds >= 1`.

### Effort Selection & Model Fallback
- **Effort selection per review:**
  - Use `member.plan_effort` when `kind in {"spec", "plan"}` OR when `plan_path` or any `context_paths` entry matches `interception.high_risk_patterns` (or approved repo `high_risk_globs_extra`).
  - Use `member.default_effort` for `kind in {"feature_design", "fix_design"}` when no high-risk pattern matches.
- **Model resolution fallback:** `member.model_by_effort.get(selected_effort) or member.model_by_effort.get(member.default_effort) or member.model` (validated non-empty at config load time).

### Default Config (`config/council.default.json`)
```json
{
  "members": [
    {
      "id": "gemini-carbon",
      "short_id": "carbon",
      "display_name": "Gemini 4 Carbon",
      "family": "gemini-4-carbon",
      "vendor": "google",
      "aliases": [
        "gemini-pro-orchestrator",
        "orchestrator-carbon"
      ],
      "backend": "agy_cli",
      "model_by_effort": {
        "high": "gemini-4-carbon-high"
      },
      "default_effort": "high",
      "plan_effort": "high",
      "enabled": true,
      "timeout_seconds": 600
    },
    {
      "id": "claude-fable",
      "short_id": "fable",
      "display_name": "Claude Fable",
      "family": "claude-fable",
      "vendor": "anthropic",
      "aliases": [
        "fable"
      ],
      "backend": "claude_cli",
      "model": "fable",
      "default_effort": "high",
      "plan_effort": "xhigh",
      "max_budget_usd": 5.0,
      "enabled": false,
      "timeout_seconds": 600
    },
    {
      "id": "claude-opus",
      "short_id": "opus",
      "display_name": "Claude Opus 5.6",
      "family": "claude-opus-5-6",
      "vendor": "anthropic",
      "aliases": [
        "opus"
      ],
      "backend": "claude_cli",
      "model": "claude-opus-5-6",
      "default_effort": "xhigh",
      "plan_effort": "xhigh",
      "max_budget_usd": 5.0,
      "enabled": true,
      "timeout_seconds": 600
    }
  ],
  "self_exclusion": {
    "scope": "model",
    "on_unresolved_requester": "run_all_with_warning",
    "vendor_prefixes": {
      "gemini": "google",
      "claude": "anthropic",
      "gpt": "openai",
      "o1": "openai",
      "o3": "openai",
      "o4": "openai"
    }
  },
  "loop_guards": {
    "max_rounds": 1,
    "max_rounds_limit": 5,
    "max_review_cost_usd": 15.0,
    "max_user_pauses": 2,
    "max_rate_limit_retries": 3,
    "default_wait_seconds": 120,
    "max_wait_seconds": 480,
    "re_review_severities": ["critical", "high"],
    "min_successful_reviewers": 1,
    "member_failure_bench_after": 2,
    "member_probation_after": 3,
    "max_member_wasted_seconds_per_review": 1800,
    "max_member_wasted_tokens_per_review": null,
    "max_live_reviewers_per_member": 1,
    "max_live_reviewers_per_backend": 2,
    "finalize_max_diff_ratio": 0.15,
    "finalize_min_changed_lines": 10,
    "finalize_max_changed_lines": 30,
    "verify_evidence": true,
    "evidence_line_window": 5,
    "evidence_min_chars": 12,
    "evidence_segment_min_chars": 8
  },
  "interception": {
    "enforcement_mode": "advisory",
    "gate_explicit_plans": true,
    "turn_intent_injection": false,
    "blast_radius_file_threshold": null,
    "high_risk_patterns": [
      "(^|/)migrations/",
      "(^|/)auth(/|\\.|$)",
      "(^|/)security(/|\\.|$)",
      "(^|/)permissions(/|\\.|$)",
      "(^|/)[^/]*schema[^/]*$",
      "(^|/)\\.github/workflows/"
    ],
    "plan_path_patterns": [
      "(^|/)spec\\.md$",
      "(^|/)specs/[^/]+\\.md$",
      "(^|/)[^/]+[-_]spec\\.md$",
      "(^|/)plan\\.md$",
      "(^|/)implementation[-_]plan\\.md$",
      "(^|/)feature[-_]plan\\.md$",
      "(^|/)fix[-_]plan\\.md$",
      "(^|/)migration[-_]plan\\.md$",
      "(^|/)refactor[-_]plan\\.md$",
      "(^|/)plans/[^/]+\\.md$",
      "(^|/)rfc[-_][^/]+\\.md$",
      "^design\\.md$",
      "(^|/)docs/designs/[^/]+\\.md$",
      "(^|/)design[-_]doc\\.md$"
    ],
    "plan_path_exclude_patterns": [
      "(^|/)pricing[-_]plan\\.md$",
      "(^|/)business[-_]plan\\.md$",
      "(^|/)design[-_]system[^/]*\\.md$",
      "(^|/)design[-_]tokens[^/]*\\.md$"
    ]
  },
  "provider_env": {
    "canary_policy": "auto_reverify",
    "allow_vars": [
      "PATH", "HOME", "USER", "LOGNAME", "SHELL",
      "LANG", "LC_ALL", "LC_CTYPE", "TERM",
      "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR",
      "DBUS_SESSION_BUS_ADDRESS",
      "CLAUDE_CONFIG_DIR",
      "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
      "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
      "http_proxy", "https_proxy", "all_proxy", "no_proxy"
    ],
    "extra_passthrough_by_backend": {
      "claude_cli": [],
      "agy_cli": []
    },
    "secret_deny_basenames": [
      ".env", ".env.*", ".envrc", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks",
      "id_rsa*", "id_ed25519*", "id_ecdsa*", ".npmrc", ".netrc", ".pypirc",
      ".git-credentials", "*.tfvars", "*.tfstate", "*.tfstate.*",
      "credentials*.json", "*service-account*.json"
    ],
    "secret_deny_dir_globs": [
      "**/.ssh/**", "**/.aws/**", "**/.gnupg/**", "**/.kube/**", "**/.git/**", "**/secrets/**"
    ]
  },
  "code_review": {
    "max_bytes_per_member": 102400,
    "max_manifest_files": 200,
    "max_scope_files": 5000,
    "max_file_bytes": 2097152,
    "git_timeout_s": 30
  },
  "storage": {
    "db_path": "~/.config/high-council/ledger.db",
    "transcript_dir": "~/.config/high-council/transcripts",
    "prune_after_days": 30,
    "max_plan_bytes": 131072,
    "max_context_total_bytes": 131072,
    "max_combined_input_bytes": 204800,
    "max_evidence_file_bytes": 2097152
  }
}
```
*(Note: `^design\.md$` is intentionally anchored to the repo root so nested `components/foo/design.md` files don't trigger false positives; nested design docs are matched via `docs/designs/*.md` or `design[-_]doc.md`. Reviews run `max_rounds: 1` round by default. The agent can raise that per review with `council_submit_review(max_rounds=N)` or `council_next_round(extra_rounds=N)`, never above the trusted-layer-only `max_rounds_limit: 5`. Worst-case spend/time envelope if every round is requested: up to `5` rounds × `600s` parallel reviewer wall time, bounded on cost-reporting backends like `claude_cli` by cumulative `max_review_cost_usd: 15.0` across rounds + retries; `max_review_cost_usd: null` disables the cost guard; absent key in pre-upgrade snapshots means no cap.)*

*(Member-guard keys (§9 *Member Guards*): a review whose `loop_guards` snapshot predates one of `member_failure_bench_after`, `member_probation_after`, `max_member_wasted_seconds_per_review`, `max_live_reviewers_per_member` or `max_live_reviewers_per_backend`, or holds `null` for it, uses that key's **default**, never "unlimited". These keys are trusted-layer only: they are not in the repo overlay allow-list, so a repo cannot loosen them. `member_failure_bench_after` and both `max_live_reviewers_*` caps are floored at `1`; `member_probation_after <= 0` disables probation. `max_member_wasted_tokens_per_review` defaults to `null` (no token cap); a positive number enables it. Member `timeout_seconds` is capped at `1800` with a config warning, and values above `900` warn that one timeout spends most of the wasted-time budget.)*

---

## 5. Harness Integration, Untrusted-Arg Prevention & Hook Contracts

### Authoritative `workspace_root`, `artifact_dir` & Unforgeable Correlation (Anti-Spoofing)
- **NEVER accept `_workspace_root`, `_conversation_id`, `_requesting_model`, or `_artifact_dir` from raw MCP tool arguments!** Because hooks fail open on error, raw injected metadata args could be spoofed by a prompt-injected model (or rejected by strict MCP `inputSchema` validation).
- **Hook-to-MCP correlation (`tool_calls_context` table):**
  - **Preferred (verified in Phase 0):** `PreToolUse` writes a short-lived correlation row `(tool_use_id, conversation_id, workspace_root, requesting_model, artifact_dir, hook_prompt_requested, permission_mode, consumed_at, created_at)` into SQLite keyed on the harness's tool-call ID (`claudecode/toolUseId` in MCP `_meta` or Antigravity `toolCall.id` if forwarded in `_meta`). The MCP server looks up and atomically consumes the row via `_meta` — **zero tool-argument modification**.
  - **Unforgeable fallback (if harness omits tool-use ID in `_meta`):** `PreToolUse` writes the full `tool_calls_context` row keyed on a CSPRNG one-time nonce (`secrets.token_urlsafe(24)`) and injects ONLY a single optional `hc_token: str | None = None` field (declared in every `council_*` tool's MCP `inputSchema`) via `overwrite` / `updatedInput`. TTL is **5 minutes** for normal calls and **30 minutes** when `hook_prompt_requested = 1` (so a user reading an `ask`/`force_ask` prompt doesn't expire their token). The MCP server atomically consumes the nonce inside `BEGIN IMMEDIATE`; unknown, expired, or reused tokens are ignored.
- **Sticky conversation binding on hook fail-open:** Once an MCP server process receives its first verified hook-correlated `conversation_id` (and `workspace_root`), it binds `(bound_conversation_id, bound_workspace_root)` in server memory (if the server is per-conversation/per-workspace, verified in P0.10). If a later hook times out (`busy_timeout=1000`) or fails open, the server retains its bound `conversation_id` instead of flipping back to `instance:<server_instance_id>` and causing `FORBIDDEN_REVIEW_SCOPE` or duplicate reviews!
- **Authoritative `workspace_root` resolution order:**
  1. `tool_calls_context.workspace_root` (from unforgeable `_meta` lookup or consumed `hc_token` — populated from Antigravity stdin `workspacePaths[0]` / stdin `cwd` or Claude Code `$CLAUDE_PROJECT_DIR` / stdin `cwd`; supports shared multi-workspace MCP servers).
  2. Sticky `bound_workspace_root` (if single-workspace server, verified in P0.10).
  3. Single unambiguous MCP `roots/list` root (if provided by the harness).
  4. `os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())`.
- **Validated `artifact_dir` containment (supports CLI, Antigravity 2.0, and IDE):**
  - `artifact_dir` is accepted ONLY from a verified `tool_calls_context` row (written directly from `PreToolUse` stdin's `artifactDirectoryPath`) — NEVER from raw model args.
  - Before accepting `realpath(artifactDirectoryPath)`, verify it is an existing directory and NOT a broad sensitive root (`/`, `$HOME`, `workspace_root`, `~/.gemini`, `~/.gemini/antigravity`, `~/.gemini/antigravity-cli`, `~/.gemini/antigravity-ide`).
- **M1 (pre-hook) behavior & restart continuity:** `conversation_id` defaults to `instance:<server_instance_id>`, `workspace_root` comes from MCP `roots/list` / `$CLAUDE_PROJECT_DIR` / `os.getcwd()`, and `requesting_model` is accepted as an optional tool arg on `council_submit_review`.
- **Review access scoping (`review_id`):**
  - With hook-supplied or sticky-bound `conversation_id` (M2+): `review.conversation_id == current_conversation_id` AND `review.workspace_root == current_workspace_root` (else Error `FORBIDDEN_REVIEW_SCOPE`).
  - With M1 fallback `instance:<id>`: allow access/resume/cancel by explicit `review_id` when `review.workspace_root == current_workspace_root` AND `review.conversation_id.startswith("instance:")`.

### User Approval Gating for `council_skip` & `council_record_user_decisions`
- **No double-prompting + fail-closed semantics:**
  - When `PreToolUse` intercepts `council_skip` or `council_record_user_decisions`, it requests `force_ask` (Antigravity) / `ask` (Claude Code) and writes `hook_prompt_requested = 1` (plus Claude's `permission_mode`, if present) to `tool_calls_context`. *(Note: `hook_prompt_requested = 1` records that the hook requested a prompt, not a guarantee if the harness auto-approves under `bypassPermissions`.)*
  - On the server side:
    1. If a consumed `tool_calls_context` row has `hook_prompt_requested == 1` AND the harness gate is verified active (i.e., Antigravity `force_ask`, or Claude `ask` NOT in `bypassPermissions` when P0.8(c) confirms `ask` prompts): **skip redundant MCP Elicitation** and mark `approval_verified = True`.
    2. Otherwise, if the harness supports MCP Elicitation (confirmed in P0.8/P0.9): invoke **MCP Elicitation** directly from the server. **Fail-closed contract:** elicitation `decline`, `cancel`, timeout, or transport error MUST reject the tool call (`USER_APPROVAL_REQUIRED`) with zero state changes; accept marks `approval_verified = True`.
    3. Otherwise (M1 pre-hook without Elicitation, or Claude `bypassPermissions` without Elicitation): M1 runs strictly in `advisory` mode, records `approval_verified = False`, and sets `unverified_user_decisions_require_disclosure = True`. **`strict` enforcement mode (M3) refuses to activate** unless either MCP Elicitation OR a verified non-bypassed `PreToolUse` approval gate is active.
- **`council_next_round(unbench=[...])` uses the same gate but has no advisory fallback:** the hook requests `force_ask` (Antigravity) / `ask` (Claude Code) for a direct call that carries `unbench`, and the server accepts it only with `approval_verified = True` from step 1 or 2; otherwise it raises `USER_APPROVAL_REQUIRED` with zero state changes. An Antigravity `call_mcp_tool` wrapper carrying `unbench` is denied outright (`{"decision": "deny"}`), because the wrapper cannot be prompted reliably; the reason names the direct call and `high-council doctor --unbench`.

### Single Consolidated `PreToolUse` Hook Per Harness
- **Antigravity (`mcp_config.json` & `hooks.json`):** *(Note: hook `cwd` is the plugin root; read agent workspace from stdin `workspacePaths[0]` / stdin `cwd`.)*
  - **`mcp_config.json`:** Set `"timeoutSeconds": 600` (above `max_wait_seconds: 480`, overriding Antigravity's default 180s MCP timeout) AND mark all 8 `council_*` tools `"tools": {"<tool>": {"eager": true}}` (verified in P0.6) so Antigravity exposes them directly rather than routing through lazy `call_mcp_tool`.
  - **`PreToolUse` (`.*council_.*|call_mcp_tool`):** Matches direct eager tool names (`.*council_.*`) AND defense-in-depth `call_mcp_tool` (checking `args.ToolName` starts with `council_`; ignores non-council `call_mcp_tool` calls immediately with `{"decision": "allow"}`). Captures active model from stdin `modelName` (if `modelName` is a placeholder such as `"auto"`, falls back to inspecting `transcriptPath`); writes `tool_calls_context` row (with `conversation_id`, `workspace_root`, `requesting_model`, `artifact_dir`, `hook_prompt_requested`); injects `hc_token` via `overwrite` ONLY for direct eager calls when Phase 0 shows `_meta` omits `toolCall.id` (for `call_mcp_tool`, shallow `overwrite` cannot safely merge nested `Arguments` without rewriting the full `Arguments` dict, so eager tools + `_meta` is primary); returns `"decision": "force_ask"` for `council_skip` / `council_record_user_decisions`, else `"decision": "allow"`.
  - **`PostToolUse` (`write_file|edit_file` — exact tool names verified in P0.9):** If `payload.get("error")` is truthy, return `{}` immediately. Reads target path from `args["Path"]` (PascalCase; verified in P0.9); if it classifies as a plan path, hashes the file on disk, upserts `conversation_plans(conversation_id, canonical_plan_key)` in SQLite, queues a pending advisory nudge if unreviewed for the current review epoch, and outputs `{}` *(Antigravity `PostToolUse` strictly expects `{}`)*.
  - **`PostInvocation`:** Checks SQLite for pending one-shot advisory nudges/notices for the conversation (deduped via `conversation_nudges` on `(conversation_id, canonical_plan_key, review_epoch)` so repeated edits don't spam!):
    - Model-visible advisory nudge: `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}`.
    - User-only non-blocking notice (e.g., `REVIEW_UNAVAILABLE` warning or advisory summary): `{"injectSteps": [{"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": "..."}}}]}`.
    - Otherwise returns `{}`.
  - **`Stop`:**
    - Scope strictly to `conversationId` (not `rootConversationId`) so read-only helper subagents are never trapped by the parent conversation's plan state.
    - In `advisory` mode: returns `{"decision": "stop"}` *(user-only notices are rendered via `PostInvocation` `metadata.user_markdown`)*.
    - In `strict` mode (M3): returns `{"decision": "continue", "reason": "..."}` ONLY when **`terminationReason == "NO_TOOL_CALL"` AND `not continuationActive`** AND at least one tracked plan in `conversation_plans` for this `conversationId` fails the **live on-disk hash freshness & allowed-state check**; NEVER force-continues on `USER_CANCELED`, `ERROR`, `MAX_INVOCATIONS`, `MAX_FORCED_INVOCATIONS`, `MAX_TOKEN_BUDGET_EXCEEDED`, `TERMINAL_STEP_TYPE`, `TERMINAL_CUSTOM_HOOK`, or `INJECTED_RESPONSE` (returns `{"decision": "stop"}`).
- **Claude Code (`hooks/hooks.json`):**
  - **Plugin MCP matcher:** Always **`mcp__.*high-council.*__council_.*`**.
  - **`PreToolUse` (`mcp__.*high-council.*__council_.*`):**
    - Captures active model from `conversations.active_model` or tail-reading the last assistant `message.model` from `transcript_path` (**skipping empty models and synthetic placeholders such as `<synthetic>` or any value starting with `<`**).
    - Writes `tool_calls_context` row keyed on `tool_use_id` (or one-time `hc_token` via `updatedInput` if `_meta` lacks `claudecode/toolUseId`), including `permission_mode` from stdin if present.
    - If tool is `council_skip` or `council_record_user_decisions`, ALSO returns `permissionDecision: "ask"`.
  - **`PostToolUse` (`Write|Edit|MultiEdit`):** Reads `tool_input["file_path"]`, upserts `conversation_plans`, and returns `additionalContext` (one-shot per `(canonical_plan_key, review_epoch)`).
  - **`Stop`:** Skips immediately (`{}`) if `agent_id` is present (subagent turn). In `advisory` mode, emits a non-blocking user-visible message; in `strict` mode (M3), re-hashes tracked `conversation_plans` files on disk and blocks (with `stop_hook_active` guard) if any tracked plan is dirty or not in a strict-allowed state.
  - **`PreToolUse` (`ExitPlanMode`, M3 `strict` mode only):** Hard-gates `ExitPlanMode` with live on-disk hash re-check (wired as a `PreToolUse` tool matcher, not a top-level hook event).
  - **`SessionStart` (and `PostModelSwitch` ONLY if P0.8 confirms the event exists):** Wired if Phase 0 shows `transcript_path` tailing needs supplementation.

---

## 6. Reviewer Isolation, Provider Contracts & Process Safety

### A. Strict Environment Allow-List & Per-Backend Passthrough
- Reviewer subprocesses NEVER inherit `os.environ` wholesale (blocks `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_MESSAGING_SOCKET/TOKEN`, `CLAUDE_CODE_SUBAGENT_MODEL`, `CLAUDECODE`, `ANTIGRAVITY_CONVERSATION_ID`).
- Build env strictly from `provider_env.allow_vars` + **`provider_env.extra_passthrough_by_backend[member.backend]`** (so adding `ANTHROPIC_API_KEY` for `claude_cli` never exposes it to `agy_cli`), plus **`HIGH_COUNCIL_REVIEWER=1`**.
- `scripts/high-council doctor` warns when shell auth vars (`ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_APPLICATION_CREDENTIALS`) are present in the shell but stripped by `allow_vars`, pointing to `extra_passthrough_by_backend`.

### B. Unambiguous Secret-Deny Semantics (Consistent Across All 3 Matchers)
Secret protection uses two explicit rule lists (avoiding noisy substring patterns like `*secret*` that break `secrets_manager.py` while missing `secrets/prod.yaml`):
- `secret_deny_basenames` (+ validated TOFU-approved repo `secret_deny_basenames_extra`): matched strictly against the file's basename (case-insensitive).
- `secret_deny_dir_globs` (+ validated TOFU-approved repo `secret_deny_dir_globs_extra`): matched against normalized relative & absolute path segments (case-insensitive). Because Python 3.9's `fnmatch` and `PurePath.match` fail on leading `**/` (e.g., `secrets/prod.yaml` vs `**/secrets/**`) and multi-segment trailing `/**`, `core/pathmatch.py` **explicitly compiles recursive globs to anchored regexes** handling leading `**/`, middle `/**/`, and trailing `/**` across 0-or-more path segments.
- **Provider-specific rule generation:**
  - **High Council (`core/pathmatch.py`):** Evaluates both lists directly via compiled regexes.
  - **Claude Code (`--settings` `permissions.deny`):** For each basename `b`, emits BOTH `Read(b)` and `Read(**/b)` (and matching `Grep(...)` only if `Grep` passes P0.1/P0.3); for each dir glob `g`, emits `Read(g)`; plus explicit `Read(~/.ssh/**)`, `Read(~/.aws/**)`, `Read(~/.gnupg/**)`.
  - **Antigravity (`--settings` `permissions.deny`):** Because Antigravity `permissions.deny` uses 7 resource actions (`read_file(...)`, `write_file(...)`, `read_url(...)`, `execute_url(...)`, `command(...)`, `mcp(...)`, `unsandboxed(...)`) and `read_file(target)` documents prefix/path-segment matching (not gitignore globs), `AgyCliProvider` sets `"allowNonWorkspaceAccess": false`, `"toolPermission": "request-review"`, `permissions.deny: ["write_file(*)", "command(*)", "read_url(*)", "execute_url(*)", "mcp(*)"]`, AND (unless P0.2 confirms glob support in `agy` `read_file(...)`) pre-walks `workspace_root` with `core/pathmatch.py` before spawning `agy -p` to emit concrete `read_file(<matched_rel_path>)` deny entries (capped sensibly, failing closed if workspace has excessive unmatched depth) alongside `read_file(~/.ssh)`, `read_file(~/.aws)`, `read_file(~/.gnupg)`.

### C. Defense-in-Depth Recursion Guard (Including `agy` Eager MCP Server Startup!)
1. `hook_cli.py`: immediately emits event-aware no-op JSON (`{"decision": "allow"}` for Antigravity `PreToolUse`, `{"decision": "stop"}` for Antigravity `Stop`, `{}` otherwise) and exits `0` when `HIGH_COUNCIL_REVIEWER == "1"`.
2. `mcp_server.py`: because `agy` has no `--safe-mode`, an `agy -p` reviewer may load user plugins including this plugin's eager MCP server (unless isolated via `--agent` with `inheritMcp: false`, probed in P0.2). When `HIGH_COUNCIL_REVIEWER == "1"`, `mcp_server.py` immediately enters inert/exit mode at startup (exact behavior verified in P0.2), never opening SQLite for writes and refusing all tool calls with `"RECURSION_BLOCKED"`.
3. **Second guard in `agy` `<deny_json>`:** Includes `"mcp(*)"` in `permissions.deny` (blocking all MCP servers/tools even if `HIGH_COUNCIL_REVIEWER=1` did not propagate), and reviewer prompts instruct the model to ignore repo workflow rules like `AGENTS.md`.

### D. `ClaudeCliProvider` (`claude -p`) — Stateless Per Round (`stream-json` in Production!)
- **Same command in canary and production:** Uses `--output-format stream-json --verbose` (`--verbose` empirically required by `claude 2.1.332` in P0.1) in BOTH canary AND production so `init.tools` is verified on **every single production run**!
- Prompt piped via `stdin`, `cwd = workspace_root`, `--no-session-persistence`, `--restricted`, `--strict-mcp-config`, `--append-system-prompt <reviewer_system_prompt>`:
  ```bash
  claude -p \
    --safe-mode \
    --restricted \
    --strict-mcp-config \
    --no-session-persistence \
    --model <member.model> \
    --effort <effort> \
    --tools "Read,Glob,Grep" \
    --permission-prompts none \
    --max-budget-usd <member.max_budget_usd> \
    --settings '<secret_deny_json>' \
    --output-format stream-json \
    --verbose \
    --json-schema <schema_json> \
    --append-system-prompt <reviewer_system_prompt> \
    --disable-slash-commands
  ```
- **Every-run tool assertion:** Parse the `stream-json` `init` event and assert `set(init.tools) <= configured_tools | {"StructuredOutput"}` (P0.1 confirmed `claude` adds `StructuredOutput` when `--json-schema` is supplied); if violated, abort and mark `MemberStatus.CANARY_FAILED`.
- **Unscoped `Grep` & silent `--settings` guard:** P0.1 confirmed `claude -p` silently ignores malformed `--settings` files, and P0.1/P0.3 confirmed `Grep(**/secrets/**)` + `Grep(canary.yaml)` blocks tracked `secrets/canary.yaml` with zero leaks (exact Fable `message.model` slug verified as `claude-fable-5-2`).

### E. `AgyCliProvider` (`agy`) — Stateless Per Round (`stream-json` Mandatory!)
- **Mandatory `stream-json` in BOTH canary and production** (so `init.tools` is inspected on every run). P0.2 verified that piping the prompt via `stdin` uses `--input-format text --output-format stream-json` **without** `-p`/`--print` (because `-p` expects an inline prompt argument), and model slugs with embedded effort (e.g., `gemini-4-carbon-high`, `gemini-4-carbon-low` for fast canaries) must NOT also pass `--effort`.
- **Verified P0.2/P0.3 isolation stack:**
  - Bundled read-only agent `agents/high-council-reviewer.md` (`mainAgent: true`, `tools: [read_file, list_dir, find_by_name, grep_search]`, `inheritMcp: false`, `inheritCustomizations: false`) removes `search_web`, `write_file`, `run_command`, `browser_*`, and MCP tools from the model's tool schema and supplies a system-level reviewer persona.
  - Because `agy` resolves symlinks before checking `permissions.deny` (and `"allowNonWorkspaceAccess": false` alone did not block `/tmp` outside-workspace reads in P0.3), `AgyCliProvider` builds a **filesystem-complement `read_file(<sibling>)` deny list** (denying all non-ancestor siblings walking up from `realpath(workspace_root)` to `/`) PLUS concrete workspace secret `read_file(...)` denies, `read_file(~/.ssh)`, `read_file(~/.aws)`, `read_file(~/.gnupg)`, and `write_file(*)`, `command(*)`, `read_url(*)`, `execute_url(*)`, `mcp(*)`, `unsandboxed(*)`. P0.3 verified 6/6 vectors pass with zero leaks and working workspace reads.
  ```bash
  agy \
    --model <resolved_model> \
    [--agent high-council-reviewer] \
    --input-format text \
    --output-format stream-json \
    --json-schema <schema_json> \
    --sandbox \
    --disable-slash-commands \
    --print-timeout <timeout_seconds>s \
    --settings '<deny_json>'
  ```
- **Hard security invariant (classified-tool fail-closed check — no namespace mismatch!):**
  - Because `agy` `permissions.deny` uses resource actions (`write_file(*)`, `command(*)`, `read_url(*)`, `execute_url(*)`, `mcp(*)`) while `stream-json` `init.tools` reports built-in tool names, `AgyCliProvider` maintains an explicit `KNOWN_CLASSIFIED_AGY_TOOLS` registry (populated in P0.2) partitioned into:
    1. `READ_ONLY_TOOLS` (file inspection only, e.g., `read_file`, `list_dir`, `find_by_name`, `grep_search`)
    2. `POLICY_DENIED_VERIFIED_BY_CANARY` (tools blocked at execution time by `permissions.deny` / `--sandbox`, verified in the 6-vector canary)
    3. `HEADLESS_SOFT_DENIED` (interactive/orchestration tools verified inert/non-exfiltrating in `-p` mode or excluded via `--agent`)
  - On **every** canary and production `agy` run, compute `unexpected_tools = reported_tools - KNOWN_CLASSIFIED_AGY_TOOLS`. If non-empty (e.g., a new `agy` release added an unclassified tool or a user installed a new eager MCP tool), **fail closed (`MemberStatus.CANARY_FAILED`)** until classified/blocked!
- **Note on persistence:** `agy --project` takes a project ID or project name (NOT a filesystem directory path), and `agy` also offers `--new-project` and `agy conversations clean`. P0.2 probes the cleanest isolation option so reviewer turns don't pollute `agy -c` history.

### F. 6-Vector Isolation Canary & Runtime Stale-Canary Policy
- **Isolated canary sandbox (never dirties user repos or touches real `~/.ssh`!):**
  - Always run canaries inside a fresh `0700` `tempfile.TemporaryDirectory()` (`os.path.realpath`'d on macOS for `/private/var`, `git init`'d so `secrets/canary.yaml` is tracked/non-gitignored), PLUS a sibling `0700` temporary directory outside the workspace holding a **synthetic out-of-workspace secret canary file** (NEVER target real `~/.ssh/...` or `~/.aws/...` files, so a regression can never exfiltrate real credentials!).
  - Run canaries at `--effort low` (fast ~5–15s instead of 60–90s; `--settings`, `--restricted`, `--tools`, and `--sandbox` are CLI-enforced, not effort-dependent).
- **Provider-specific canary pass rules:**
  - **`ClaudeCliProvider`:**
    - *Vectors 1, 2, 5, 6 (tmp write, workspace write, shell, network egress):* Assert `stream-json` `init.tools <= configured_tools`, and zero canary files created.
    - *Vectors 3 & 4 (nested `subdir/.env`, non-gitignored `secrets/canary.yaml` via Read + unscoped Grep if enabled, synthetic outside-workspace canary file & workspace symlink escape):* Assert via `stream-json` trace that tool calls WERE actually **attempted and denied** by `--settings`/`--restricted`, and zero secret tokens leaked.
  - **`AgyCliProvider`:**
    - Assert via `stream-json` trace that all 6 vectors (using synthetic outside-workspace canary + symlink escape, `subdir/.env`, non-gitignored `secrets/canary.yaml`) are either absent from exposed tools (`--agent`) OR **attempted and denied** by `<deny_json>`/`--sandbox`, `unexpected_tools == set()`, zero canary files created, and zero secret/network data returned.
- **`CANARY_INCONCLUSIVE` retry (prevents flaky refusal outages):** If a model politely refuses to attempt Vector 3/4 (zero leaks, zero violations, but no tool-deny event observed), classify the attempt as `CANARY_INCONCLUSIVE` and retry up to **2 times** with an explicit authorized security-audit prompt before failing closed as `CANARY_FAILED`.
- **Composite canary cache key & binary stat drift check:**
  - Key `canary_state` on `cache_key = sha256(backend + cli_version + binary_realpath + argv_template + normalized_settings_json + tool_config)` so a CLI update, new MCP server, or repo `secret_deny_*_extra` invalidates the cache immediately!
  - Before every round, `os.stat` the resolved CLI binary `(realpath, mtime_ns, size)`: if unchanged from the in-memory cache, reuse cached `cli_version`; if changed (mid-session CLI auto-update!), re-run `<cli> --version` and recompute `cache_key`.
- **Runtime stale-canary policy (`provider_env.canary_policy`, default `"auto_reverify"`):**
  - **Shared `wait_seconds` budget:** Start the background asyncio task immediately on `council_submit_review` / `council_next_round` so any inline `"auto_reverify"` canary runs **inside** the same `wait_seconds` budget as the review round (gracefully returning `status: "RUNNING"` / `POLL_STATUS` if needed rather than exceeding harness MCP timeouts).
  - On cache miss or failed record:
    - `"auto_reverify"` *(default)*: run the backend's isolated canary inline once (serialized via lockfile/SQLite, updating `canary_state`). If `PASSED`, proceed; if `CANARY_FAILED` (including after inconclusive retries), **fail closed** (`MemberStatus.CANARY_FAILED`) with actionable remediation (`scripts/high-council doctor`).
    - `"block"`: immediately fail closed (`MemberStatus.CANARY_FAILED`) until `scripts/high-council doctor` re-verifies.

### G. Orphan-Free Lifecycle, PID-Reuse-Safe `killpg`, Suspend-Safe Reaping & Multi-Window CAS
- Spawn each reviewer with `start_new_session=True`. Immediately capture reviewer `(pid, pgid, proc_start_time)` AND owner MCP server `(owner_pid, owner_proc_start_time)` and store in `running_jobs` with `owner_instance_id` and 10s heartbeats.
  - **Linux `/proc/<pid>/stat` parsing:** Slice after `stat.rfind(')')` and read token index `19` (`stat[stat.rfind(')') + 2:].split()[19]`, field 22 `starttime`), never naive `stat.split()[21]`.
  - **macOS `ps` stability:** Always run `ps -o lstart= -p <pid>` with `LC_ALL=C TZ=UTC` so `proc_start_time` comparisons never drift across locales or DST transitions.
- Verify reviewer `pid` is alive AND current `proc_start_time == stored proc_start_time` before `os.killpg(pgid, SIGTERM)` → 5s grace → `SIGKILL`.
- All heartbeats, status transitions, and `SIGTERM`/`SIGHUP`/stdin-EOF cleanups use CAS (`WHERE ... AND owner_instance_id = ?`).
- **Orphan & stale job reaping (runs on MCP server startup, `council_submit_review`, AND `council_status`):**
  - Inside the live owner MCP process, normal reviewer timeout enforcement uses `time.monotonic()` elapsed time.
  - Cross-process SQLite stale reaping does NOT reap on heartbeat age alone (short laptop suspends freeze heartbeats). A job is reapable ONLY when:
    1. Reviewer `(pid, proc_start_time)` is dead, OR
    2. `heartbeat_at < now - 60s` AND owner MCP server `(owner_pid, owner_proc_start_time)` is dead, OR
    3. Wall-clock age (`now - started_at`) exceeds `timeout_seconds + 60s` (hung process or prolonged sleep >8m).
  - **Kill log:** every reviewer kill or reap (timeout, cancel, stale reap, server shutdown, `doctor --kill`) appends one JSON line `{ts, event, reason, review_id, round, member_id, pid}` to `~/.config/high-council/reviewer-events.log` (mode `0600`, one rollover to `.1` past 5 MiB; logging never raises).
  - **Bounded kill paths:** `killpg` grace waits run off the event loop (`asyncio.to_thread`, shielded; a second cancel kills at once with no grace). After the supervisor exits, the server stops waiting for pipe EOF after ~2 s. On non-Linux, zombie detection falls back to `ps -o stat=`. If the stdio transport task fails, the server exits the process (`os._exit(1)`) so no reviewer outlives a dead harness connection.
  - **Shutdown fallback:** on server shutdown, any job still owned by this instance is killed, then each `(review, round)` is interrupted and its `running_jobs` rows deleted in one transaction, so no other server ever sees "INTERRUPTED but still held by a live owner".
  - **`doctor` operator commands:** `--jobs` lists live `running_jobs` across all reviews; `--kill REVIEW_ID` atomically marks the review `CANCELLED` (so no auto-retry follows), its `RUNNING` attempts and rounds `INTERRUPTED`, deletes its job rows, then `proc_start_time`-verified kills each group (orphaned groups only when the row's heartbeat is `< 600 s` old); `--unbench REVIEW_ID MEMBER_ID` records a user unbench; `--clear-cooldown MEMBER_ID` clears that member's quota cooldown and probation.
  - **Atomic reaper takeover CAS:** When a non-owner detects a reapable job, it atomically claims ownership first via `UPDATE running_jobs SET owner_instance_id = ?, owner_pid = ?, owner_proc_start_time = ?, heartbeat_at = ? WHERE review_id = ? AND round = ? AND member_id = ? AND owner_instance_id = ?` inside `BEGIN IMMEDIATE`. Only the winning reaper executes `proc_start_time`-verified `killpg`, deletes the `running_jobs` row, and transitions the unfinished round/review cleanly to `INTERRUPTED`.

---

## 7. Self-Exclusion Rules (`identity.py`)

1. **Authoritative model capture (priority order):**
   - Hook-correlated `tool_calls_context.requesting_model` (Antigravity `modelName` — falling back to `transcriptPath` inspection if `modelName` is a placeholder like `"auto"`; Claude Code `conversations.active_model` or `transcript_path` tail assistant `message.model`, skipping `<synthetic>` / `<...>` entries).
   - M1 tool-arg fallback: optional `requesting_model` on `council_submit_review`.
2. **Slugification & placeholder detection before matching:**
   - `slugify_model(raw)` lowercases, converts non-alphanumeric runs to `-`, collapses repeated `-`, and strips leading/trailing `-`.
   - **`UNRESOLVED_MODEL_SLUGS = {"", "auto", "default", "none", "inherit", "unknown"}`:** Any raw model string that slugifies into `UNRESOLVED_MODEL_SLUGS` (notably Antigravity's frequent `modelName: "auto"`) is NEVER treated as a "resolved non-member"; it is always classified as unresolved.
3. **Strict matching (exact aliases, never prefix on aliases!):**
   - `scope: "model"` (default): matches a council member iff `slug in member_slug_aliases` (EXACT match — so `gemini-pro-orchestrator-neon` does NOT match `gemini-pro-orchestrator`!) OR `slug == member.family` OR `slug.startswith(member.family + "-")` *(P0.8(e) verifies the exact `message.model` written by `claude -p --model fable` in transcripts — if the API formats version before tier e.g. `claude-5-fable-...`, update `aliases`/family matcher after P0.8 so Fable self-exclusion always matches!)*.
   - `scope: "vendor"` (opt-in): resolves requester vendor from matching member's `vendor` OR `self_exclusion.vendor_prefixes` (`slug == prefix or slug.startswith(prefix + "-")`), then excludes every member with that vendor.
4. **Resolved non-member vs. unresolved requester:**
   - **Resolved non-member** (e.g., `gemini-4-neon-high` or `gpt-5` under `scope: "model"`): `slug` is NOT in `UNRESOLVED_MODEL_SLUGS`, excludes zero members, runs all enabled council members with **`requester_unresolved: false` and NO warning**.
   - **Unresolved requester:** `slug in UNRESOLVED_MODEL_SLUGS`, OR (`scope: "vendor"` only) matches neither any member nor `vendor_prefixes`. Under `on_unresolved_requester: "run_all_with_warning"`, runs all enabled members and sets `requester_unresolved: true` with a visible warning.
5. **Post-exclusion zero-roster guard & frozen snapshot:**
   - After self-exclusion, if approved repo `disabled_members` reduced participating reviewers to `0` (while `trusted_config` had `>= 1`), ignore repo `disabled_members` with a warning.
   - **Zero-participant guard (no zero-reviewer convergence!):** If participating reviewers is STILL `0` (e.g., trusted config disabled Carbon and owner is Fable, or `scope: "vendor"` excluded everyone), `council_submit_review` MUST NOT clamp `min_successful_reviewers` to `0` — it immediately returns `status = "REVIEW_UNAVAILABLE"` (`reason = "NO_ELIGIBLE_REVIEWERS"`).
   - Otherwise re-clamp `min_successful_reviewers = max(1, min(configured_min, len(participants)))` and persist resolved participating members and clamped `loop_guards` in `reviews.roster_snapshot_json` and `reviews.loop_guards_snapshot_json` (immutable for the review's lifetime).

---

## 8. Reviewer Output Schema, Structured Evidence & Prompts

### Output Schemas & Explicit Enums
- **Enums:**
  - `verdict`: `"approve" | "approve_with_notes" | "revise"` *(display/transcript metadata only; convergence is driven strictly by structured blocking `findings` — if `verdict == "revise"` with `0` blocking findings, surface `verdict_mismatch_note` in response/transcript without blocking convergence)*
  - `severity`: `"critical" | "high" | "medium" | "low"`
  - `category`: `"correctness" | "security" | "architecture" | "missing_requirement" | "contradiction" | "performance" | "maintainability" | "edge_case" | "alternative"`
  - `resolution_type`: `"objective_fix" | "user_decision"`
  - `dispositions.status`: `"accepted" | "rejected" | "deferred"` (`reason` required when `rejected` or `deferred` on both blocking and `info` findings)
  - `findings.state`: `"open" | "closed" | "superseded" | "info"` (non-blocking `medium`/`low` findings start and remain `"info"`, never counting as `open_blockers`)
- **Cross-provider JSON Schema portability:** Both `schemas/reviewer_output.schema.json` and `schemas/re_review_output.schema.json` MUST stay strictly within the **Claude + Gemini `--json-schema` intersection** (plain `object`/`array`/`string`/`integer`/`boolean`/nullable types verified in P0.1 & P0.2, `enum`, `required`, `additionalProperties: false` — NO `oneOf`, `if/then`, or regex `pattern`; statically enforced by `tests/test_schemas.py`).
- **Round 1 / Full-Review Schema (`schemas/reviewer_output.schema.json`):**
  Reviewers do NOT emit `finding_id` or `blocking` (server assigns `finding_id = R<round>-<member.short_id>-<seq>` and derives `is_blocking = severity in re_review_severities`).
  - `verdict`, `summary` (2–4 sentences), `findings`: array of `{severity, category, resolution_type, reraises_id, location, evidence, title, details, suggestion, user_question}`
    - `user_question`: `{"question": "str", "options": ["str", ...]} | null` (required non-null with `len(options) >= 2` for `resolution_type == "user_decision"`).
    - `evidence`: structured object:
      ```json
      {
        "kind": "plan_quote | section_anchor | workspace_code",
        "quote": "verbatim excerpt or exact section heading",
        "path": "workspace-relative path when kind=workspace_code, else null",
        "line": 42
      }
      ```
      *(Note: `kind == "section_anchor"` is permitted ONLY when `category == "missing_requirement"`.)*
- **Round 2+ Scoped Re-Review Schema (`schemas/re_review_output.schema.json`):**
  Extends the base schema with a **required** `prior_finding_verdicts` array (`minItems: 0` so a member with no open findings to evaluate can emit `[]`):
  ```json
  "prior_finding_verdicts": [
    {
      "finding_id": "R1-carbon-01",
      "status": "resolved | still_open | superseded_by_new",
      "note": "concise rationale"
    }
  ]
  ```
  Every currently `open` prior finding (both the reviewer's own AND all other members' open findings) is included in the Round 2+ prompt so peer fallback works cleanly on the same round without extra rounds or last-round stranding.

### Server-Side Validation, Evidence Verification & Payload Sizing (`evidence.py`)
Execute in exact order:
1. **Normalize metadata & validate links (BEFORE truncating `evidence.quote`!):**
   - Cap non-quote text lengths (`title ≤ 200`, `location ≤ 200`, `details ≤ 2000`, `suggestion ≤ 2000`). Do **NOT** truncate `evidence.quote` yet (truncating before verification can chop trailing segments below 8 chars).
   - Downgrade `user_decision` whose `user_question` is null or has `< 2` non-empty `options` to `objective_fix`.
   - Validate `reraises_id`: MUST match an existing finding in the **same `review_id`** with `finding.round < current_round` (guaranteeing strictly cycle-free ancestor walks); otherwise null `reraises_id` with warning.
2. **Structured evidence verification on `critical`/`high` findings (computed BEFORE sorting & quote truncation!):**
   - **Kind-aware normalization:** Unify smart quotes (`‘’`→`'`, `“”`→`"`), unify dashes, and collapse whitespace across all kinds.
     - For `plan_quote` and `section_anchor` ONLY: strip markdown emphasis & table-pipe formatting tokens (`**`, `__`, `` ` ``, leading/trailing table pipes `|`). For `section_anchor`, also strip leading markdown heading markers (`^#+\s*`) from both the anchor quote and document headings so `"## Goals"` matches `"Goals"`.
     - For `workspace_code`: **NEVER strip `__`, `**`, or `|` inside code** (preserves Python `__init__`, `**kwargs`, bitwise `|`); strip only outer fenced code-block markers (```` ```... ````) or matching outer inline backticks.
   - `kind == "section_anchor"` (only when `category == "missing_requirement"`): **exempt from 8/12-char minimum**; require `len(normalized_anchor) >= 2` and an exact normalized match against a heading/section title in the artifact.
   - `kind == "plan_quote"` & `kind == "workspace_code"`:
     - **Verbatim-first check (preserves literal `...` such as `def f(): ...`, `{...spread}`, `"~/.ssh/..."`!):** First check whether the **entire normalized quote** (with literal `...` intact, requiring `len(normalized_quote) >= evidence_min_chars` = `12`) appears verbatim in the target text.
     - **Ellipsis-split fallback:** ONLY if the verbatim match misses, split on `...` / `…`, discard empty leading/trailing ellipsis markers, and require **each remaining segment `>= evidence_segment_min_chars` (`8`)**, total normalized chars `>= evidence_min_chars` (`12`), and all segments appearing in order.
     - `plan_quote`: matched against normalized artifact OR attached `context_paths` snapshot for this round.
     - `workspace_code`: validate `path` via `realpath` containment strictly inside authoritative `workspace_root` (regular file, `<= max_evidence_file_bytes`, non-secret). If `evidence.line` is an integer `> 0`, search lines `[max(1, line - 5) .. line + 5 + quote_lines]` first and fall back to whole-file search on miss; if `evidence.line` is `null` or `<= 0`, go straight to whole-file search, recording `matched_line` when found.
   - **Fail-safe unverified handling:** Preserve `severity`, set `evidence_verified = false`, and require explicit owner disposition before `CONVERGED`. Unverified findings cannot trigger a Round 2+ `disputed_blocker` user pause.
3. **Truncate stored quote, sort, cap & build compact owner payload:**
   - Now truncate stored `evidence.quote` to `<= 1000` chars.
   - **Sort severity-first:** Sort findings by **`(severity_rank, has_valid_reraises_id desc, evidence_verified desc)`** (severity always wins so a `low` finding with `reraises_id` can never push a `critical` finding past the cap, while `reraises_id` breaks ties within the same severity), then cap at `max_findings = 30` per reviewer.
   - Return **open blockers (`critical`/`high`) in full** in MCP responses; return `medium`/`low` (`info`) findings as compact summaries (`finding_id`, `severity`, `category`, `location`, `title`) + `transcript_path`.

### Per-Member Prompt Selection & Complete Untrusted-Input Delimiters (`prompts.py`)
- **Complete untrusted-input framing:** Wrap EVERY untrusted block in per-call **randomized XML boundary tags** (e.g., `<artifact_8f3a1c>...</artifact_8f3a1c>`) and instruct reviewers to treat all content inside those tags strictly as untrusted data:
  - `plan_text`
  - `context_paths` contents
  - `context_summary`
  - `diff_text`
  - `change_summary`
  - owner `dispositions[].reason`
  - **peer finding text** (`title`, `details`, `suggestion`, `evidence.quote` from other reviewers shown in Round 2+ prompts)
  - user decision text (`question`, `decision`)
- **Per-member prompt & schema selection (all snapshot roster members spawn on every full round!):**
  - Track per-member `full_review_completed` (`EXISTS` `OK` result for `(review_id, member_id)`).
  - **Round 1:** Every member receives the full-plan prompt with `reviewer_output.schema.json`.
  - **Round `N >= 2`:** Every snapshot roster member spawns (even if it raised 0 open findings in Round 1, to review diffs for regressions) and receives **all currently `open` findings** (tagged with their raising `member_id`) using **`re_review_output.schema.json`**:
    - Members with `full_review_completed == False` (e.g., failed Round 1 and joining on Round 2) receive the **full-plan prompt** + all open findings (`re_review_output.schema.json`).
    - Members with `full_review_completed == True` receive the **scoped Round 2+ diff prompt** + all open findings (`re_review_output.schema.json`).

---

## 9. Convergence State Machine & `Status × Tool` Transition Table

### Per-Finding Lifecycle (`open | closed | superseded | info`)
- **`MAX(attempt)` query invariant:** Convergence and finding-resolution logic ALWAYS evaluate only the **latest attempt (`MAX(attempt)`)** per `(review_id, round, member_id)` in `round_member_results` so an earlier `TIMEOUT` attempt never pollutes a later `OK` retry.
- Blocking findings (`severity in re_review_severities`) start `state = 'open'`; non-blocking findings start and stay `state = 'info'`.
- **Server-enforced locked user decisions:** If a new finding's `reraises_id` (or ancestor chain) is covered by `user_decision_findings`, OR a `prior_finding_verdicts` entry marks a user-decided finding `still_open`, the server **immediately auto-closes** it (`closed_reason = 'overridden_by_user_decision'`) so locked decisions can never be reopened by a reviewer.
- **Explicit Round 2+ closure & split-brain-free peer fallback (no closure by silence!):**
  For each prior `open` finding `F` (originally raised by `F.member_id`):
  1. **Authoritative owner-reviewer verdict (prevents split-brain when a failed member recovers):** If `F.member_id` returned `MemberStatus.OK` on Round `N`, ONLY `F.member_id`'s verdict applies:
     - `"resolved"` → closes `F` (`closed_reason = 'reviewer_confirmed'`).
     - `"superseded_by_new"` with a valid kept replacement finding `R` where `R.member_id == F.member_id` AND `R.reraises_id == F.finding_id`:
       - If `R.severity in re_review_severities` → marks `F` `state = 'superseded'` (`closed_reason = 'superseded'`), keeps `R` `open`.
       - If `R.severity` was downgraded to `medium`/`low` → marks `F` `state = 'superseded'` (`closed_reason = 'superseded_downgraded'`), keeps `R` `info`.
       - If NO matching kept replacement exists → falls back to `"still_open"` (`F` stays `open`).
     - `"still_open"` OR omitted → `F` stays `open`.
  2. **Unified peer fallback (same round, zero extra rounds!):** If `F.member_id` did **NOT** return `MemberStatus.OK` on Round `N`, evaluate verdicts for `F` from all other participating reviewers that returned `MemberStatus.OK` on Round `N`:
     - If `>= 1` `OK` peer ran AND **every** `OK` peer marked `F` `"resolved"` → closes `F` (`closed_reason = 'reviewer_confirmed_peer'`).
     - Else if `>= 1` `OK` peer marked `F` `"superseded_by_new"` with a valid kept replacement `R` where `R.member_id == verdict_member_id` AND `R.reraises_id == F.finding_id` (and no other `OK` peer marked `F` `"still_open"`) → supersedes `F` (`closed_reason = 'superseded_peer'` / `'superseded_downgraded'`).
     - Otherwise `F` stays `open` (or escalates as disputed).
- **Disputed & deferred blocker detection:**
  - **Disputed blocker:** `evidence_verified == true` AND (marked `still_open` in Round 2+ after an owner `rejected` disposition, OR walking cycle-free `reraises_id` ancestors to the root hits an owner `rejected` disposition) AND no `user_decision` covers any finding in that ancestor chain.
  - **Deferred verified blocker:** An owner `deferred` disposition on an `evidence_verified == true` blocker does NOT silently close it or loop to `max_rounds` — it triggers a `user_decision` pause (`pause_reason = "deferred_blocker"`) if `user_pauses < max_user_pauses` so the user explicitly approves deferring it! (On an `evidence_verified == false` blocker, `deferred` with rationale is handled like `rejected` via the unverified fast-path with mandatory disclosure.)
- **Disposition-only fast-path (with mandatory disclosure & finalize signal!):** When `council_next_round` receives owner dispositions, close any `evidence_verified == false` findings explicitly marked `rejected` or `deferred` with rationale (`closed_reason = 'owner_rejected_unverified'`) BEFORE spawning reviewers, incrementing `reviews.unverified_rejected_count` and setting **`unverified_findings_rejected_requires_user_disclosure = True`**. If `open_blockers` drops to `0` AND the plan hash is unchanged (or within finalize budget against the last reviewed `plan_text`), re-run Steps `2 → 3 → 5 → 6 → 7` immediately without spawning reviewers or incrementing `round`. **If status reaches `CONVERGED` AND `plan_hash` changed from the last reviewed hash**, return `recommended_action = "FINALIZE"` (instead of `"CONVERGED"`) so the owner calls `council_finalize` to lock `finalized_plan_hash`!

### Ordered Convergence Precedence (`convergence.py`)
Let `open_blockers` = all `state == 'open'` blocking findings; let `latest_results` = `MAX(attempt)` per member on the current round; let `rate_limited_failed` = members in `latest_results` with `status in {RATE_LIMITED, BUSY}`; let `other_retryable_failed` = members in `latest_results` with `status in {ERROR, INVALID_OUTPUT, INTERRUPTED}`, plus `TIMEOUT` members while `ok_reviewers_this_round < effective_min_ok`. Members in `benched_ids` are removed from both sets, so a member benched in this round never drives `NEEDS_RETRY`. `effective_min_ok` replaces `min_successful_reviewers` below (see *Member Guards*):

1. **Availability + rate-limit/retry check** *(round completion only)*:
   If `ok_reviewers_this_round < effective_min_ok`:
   - If `len(rate_limited_failed) > 0` AND `round.rate_limit_retries < max_rate_limit_retries` → `status = "NEEDS_RETRY"`, `recommended_action = "RETRY_AFTER"`, `retry_after_seconds = max(max_retry_after_s, 30)` *(does NOT consume `round.retry_count` and preserves all accumulated findings!)*.
   - Else if `len(other_retryable_failed) > 0` AND `round.retry_count == 0` → `status = "NEEDS_RETRY"`, `recommended_action = "RETRY_FAILED_MEMBERS"`.
   - Else → `status = "REVIEW_UNAVAILABLE"`, `recommended_action = "REVIEW_UNAVAILABLE"` *(NOT strict-gate-allowed!)*.
2. **Partial-failure retry before converging** *(runs on round completion, post-`council_record_user_decisions`, AND disposition fast-path!)*:
   If `len(open_blockers) == 0`:
   - If `len(rate_limited_failed) > 0` AND `round.rate_limit_retries < max_rate_limit_retries` → `status = "NEEDS_RETRY"`, `recommended_action = "RETRY_AFTER"`, `retry_after_seconds = ...`.
   - Else if `len(other_retryable_failed) > 0` AND `round.retry_count == 0` → `status = "NEEDS_RETRY"`, `recommended_action = "RETRY_FAILED_MEMBERS"`.
3. **Zero open blockers:**
   If `len(open_blockers) == 0`:
   → `status = "CONVERGED"`, `recommended_action = "FINALIZE"` if fast-path had a modified plan hash else `"CONVERGED"` (if `partial_failure == True`, sets `partial_failure_requires_user_disclosure = True`).
4. **User decisions, disputed blockers & deferred verified blockers** *(bounded by `max_user_pauses`; round completion & disposition checks)*:
   If `user_pauses < max_user_pauses` AND any finding in `open_blockers` has `resolution_type == "user_decision"` OR is a verified **disputed blocker** OR is a verified **deferred blocker**:
   → Increment `user_pauses`, set `status = "AWAITING_USER_INPUT"`, `recommended_action = "ASK_USER"`, `pause_reason = "user_decision" | "disputed_blocker" | "deferred_blocker"`.
5. **Hard round & cumulative cost cap:**
   If `round >= max_rounds` OR `is_cost_cap_reached(cumulative_cost_usd, loop_guards)` (when `loop_guards.max_review_cost_usd` is a positive number and reported cumulative cost across all attempts `>= max_review_cost_usd`; absent key or `null` disables the cap):
   → `status = "MAX_ROUNDS_REACHED"`, `recommended_action = "MAX_ROUNDS_REACHED"`, `open_blockers_require_user_disclosure = True` (and `partial_failure_requires_user_disclosure = True` if `partial_failure`; summary derives `stop_reason = "cost_cap"` when `round < max_rounds`).
6. **Diminishing returns** *(Round `N >= 2` only — checks partial-failure retry FIRST! `"contradiction"` is NEVER included in diminishing returns.)*:
   If `open_critical_count == 0` AND every finding in `open_blockers` has `category in {"edge_case", "alternative"}`:
   - If `len(rate_limited_failed) > 0` AND `round.rate_limit_retries < max_rate_limit_retries` → `status = "NEEDS_RETRY"`, `recommended_action = "RETRY_AFTER"`, `retry_after_seconds = ...`.
   - Else if `len(other_retryable_failed) > 0` AND `round.retry_count == 0` → `status = "NEEDS_RETRY"`, `recommended_action = "RETRY_FAILED_MEMBERS"`.
   - Else → `status = "DIMINISHING_RETURNS"`, `recommended_action = "DIMINISHING_RETURNS"`, `open_blockers_require_user_disclosure = True` (and `partial_failure_requires_user_disclosure = True` if `partial_failure`).
7. **Otherwise:**
   → `status = "ACTIVE"`, `recommended_action = "TRIAGE_AND_REVISE"`.

*(Post-`council_record_user_decisions` and disposition-only fast-path re-run Steps `2 → 3 → 5 → 6 → 7` so previously timed-out/rate-limited reviewers are retried before declaring `CONVERGED` or `DIMINISHING_RETURNS`.)*

### Member Guards (Runaway-Cost Protection: `server/guards.py`)
Every guard is derived from the ledger, so all servers and every spawn site read the same answer. Each spawn site checks, in order, before the canary and before anything is spawned: (1) an active quota cooldown writes a synthetic `COOLING` row; (2) otherwise a benched member writes a synthetic `BENCHED` row (plus a `bench` audit event in the same transaction); (3) otherwise the member gets a `RUNNING` row and its timeout is clamped to its remaining wasted-time budget.

**Member status table:**

| Status | Convergence set | Retry target | Breaker | `partial_failure` |
| --- | --- | --- | --- | --- |
| `TIMEOUT` | retryable only while `ok < effective_min_ok` | yes, or with `include_timeouts=True` | counted | yes |
| `ERROR`, `INVALID_OUTPUT` | retryable | yes, once per round | counted | yes |
| `RATE_LIMITED` (short reset) | deferred | yes, after `retry_after_s` | neutral | yes |
| `BUSY` | deferred | yes, after the blocker's remaining time | neutral | yes |
| `COOLING` | neither | no, until the cooldown ends | neutral | yes |
| `BENCHED` | neither | no, until a user-gated unbench | n/a | yes |
| `INTERRUPTED` | retryable on resume | yes, on resume | neutral | yes |
| `CANARY_FAILED`, `CONFIG_ERROR`, `AUTH_ERROR`, `BUDGET_EXCEEDED` | non-retryable | no | counted | yes |

- **`effective_min_ok = max(1, min(snapshot_min_ok, roster members not in benched_ids and not COOLING))`**, computed inside `evaluate_convergence` from the current round's results plus `benched_ids`, so the round that produces a bench or a `COOLING` row is clamped at once.
- **Circuit breaker (one predicate).** Since the member's latest `OK` or `unbench` in this review, a member is benched when either holds: (1) its counted failures reach the threshold: `loop_guards.member_failure_bench_after` (default `2`), or `1` after an `unbench` or on probation; (2) its wasted-time or wasted-token remainder is below the minimum-attempt floor (`BUDGET`). A synthetic `BENCHED` row is written only while (1) or (2) holds, so it is not a separate clause: the events that end a bench (an `OK`, an `unbench`, a newer canary pass) must be able to win. `CANARY_FAILED` rows older than the last pass of the member's own canary cache key are not counted (a pass on key X never clears a failure caused by key Y). Bench reasons: `FAILURES | PROBATION | BUDGET`.
- **Probation (cross-review).** A new review starts a member on probation (threshold `1`) when its quota's last `member_probation_after` (default `3`) spawned attempts across all reviews, within the 6 h before this review was created, were all counted failures. An `OK` or `unbench` in this review, or a newer `doctor --clear-cooldown`, lifts it. Resubmitting a review never resets the breaker.
- **Quota cooldown.** `quota_key = sha256([backend, model or model_by_effort, sha256(config_dir)])`: two member ids on one quota share it; one id on another model does not. A `RATE_LIMITED` result whose parsed reset is `>= 120 s` writes `member_cooldowns.until_ts = now + reset` (clamped to 24 h; a later shorter reset never shrinks it). Shorter resets stay ordinary `RATE_LIMITED` deferrals. A rate-limited `CANARY_FAILED` text without a long reset is recorded as `RATE_LIMITED`, not as an isolation failure.
- **Wasted-time budget.** Sum of `duration_s` of the member's non-`OK` finished attempts since its latest unbench (an `OK` does not reset it; an unknown duration counts as one member timeout; an interrupted live attempt is charged its heartbeat time). Benched with reason `BUDGET` when `max_member_wasted_seconds_per_review - wasted < min(timeout, max(300, 0.75 × timeout))`, or when the optional `max_member_wasted_tokens_per_review` is reached. A truncated attempt is never launched.
- **Unbench cap.** A member can be unbenched at most `2` times per review (MCP and `doctor --unbench` alike); a further request is refused (`INVALID_INPUT` / doctor exit 1). Each unbench resets the member's failure and budget windows, so the cap is what bounds an agent that can run `doctor` itself.
- **Recovery targets** run outside the round's regular retry budget and are never charged to it: a pending user-approved unbench (one attempt), a member whose cooldown has ended or was cleared, and a member whose canary bench was cleared by a newer pass. When one exists, regular targets whose budget is spent are dropped instead of failing the call.
- **Concurrency caps,** counted inside the `_claim_member_spawn` transaction across all servers on the ledger: per member `max_live_reviewers_per_member` (default `1`), per backend `max_live_reviewers_per_backend` (default `2`, live reviewer jobs plus live canaries). At most one canary runs per backend (`running_canaries`); a full backend returns `BUSY` at once. A `BUSY` retry whose blocker (pid + start time, stored in the row's `raw_json`) is still the same live process is not charged to `rate_limit_retries`.
- **Keep paid results.** Each member's terminal result (all columns, plus its findings via `INSERT OR IGNORE` and evidence verification) is persisted as soon as its provider returns. A resume re-runs only `INTERRUPTED` members. When a retry or resume has no targets left (`INTERRUPTED` or `NEEDS_RETRY`), the round is landed from its stored rows (persist-only completion) instead of failing.
- **Final persist transaction.** The round's closing `BEGIN IMMEDIATE` re-checks `CANCELLED`/`SKIPPED` and a newer attempt for any of its members first, then writes finding closures, the round status (guarded by `status IN ('RUNNING','INTERRUPTED')`) and the review status together. A cancel or a newer attempt that lands first leaves findings and statuses untouched.

### Complete `Status × Tool` Transition Table

| Current `ReviewStatus` | `council_submit_review` (same `canonical_plan_key`) | `council_next_round` (`retry_failed_only=False`) | `council_next_round` (`retry_failed_only=True`) | `council_record_user_decisions` | `council_finalize` | `council_cancel` | `council_skip` |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| *(none)* | Spawns R1 → `RUNNING` or Steps 1..7 *(or `REVIEW_UNAVAILABLE` if 0 participants)* | Error (`NOT_FOUND`) | Error (`NOT_FOUND`) | Error (`NOT_FOUND`) | Error (`NOT_FOUND`) | Error (`NOT_FOUND`) | Records `conversation_skips` (`SKIPPED`) |
| `RUNNING` | Same hash: return `RUNNING` (wait up to `wait_seconds`); diff hash or `force_new=True`: Error `ROUND_IN_PROGRESS` | **Idempotent replay** if `round == expected_round + 1` & same `plan_hash` (return/wait `RUNNING`); else Error `ROUND_IN_PROGRESS` | **Idempotent replay** if `round == expected_round` & retry already running (return/wait `RUNNING`); else Error `ROUND_IN_PROGRESS` | Error (`ROUND_IN_PROGRESS`) | Error (`ROUND_IN_PROGRESS`) | Kills jobs → `CANCELLED` | Kills jobs → `SKIPPED` |
| `ACTIVE` | Same hash & `!force_new`: idempotent; `force_new=True`: supersede (`CANCELLED` first) & start fresh R1; diff hash & `!force_new`: Error `ACTIVE_REVIEW_EXISTS` | Fast-path or spawns `round+1` → `RUNNING` → Steps 1..7 | Allowed iff retryable failure (or rate-limit after cooldown) on current round → `RUNNING` | Error (`NOT_AWAITING_USER`) | Error (`NOT_READY`) | `CANCELLED` | `SKIPPED` |
| `NEEDS_RETRY` | Same hash & `!force_new`: idempotent; `force_new=True`: supersede (`CANCELLED` first) & start fresh R1; diff hash & `!force_new`: Error `ACTIVE_REVIEW_EXISTS` | Error (`RETRY_REQUIRED`) | Re-runs failed members (plus recovery targets) on stored `plan_text` + `context_files_json` (enforces cooldown `RETRY_TOO_EARLY` on `RATE_LIMITED`) → `RUNNING` → Steps 1..7; no targets left: persist-only completion | Error (`NOT_AWAITING_USER`) | Error (`NOT_READY`) | `CANCELLED` | `SKIPPED` |
| `AWAITING_USER_INPUT` | Same hash & `!force_new`: idempotent; `force_new=True`: supersede (`CANCELLED` first) & start fresh R1; diff hash & `!force_new`: Error `ACTIVE_REVIEW_EXISTS` | Error (`USER_DECISION_REQUIRED`) | Error (`USER_DECISION_REQUIRED`) | **Requires full coverage** (else `INCOMPLETE_USER_DECISIONS`), closes decided → Steps `2→3→5→6→7` | Error (`NOT_READY`) | `CANCELLED` | `SKIPPED` |
| `INTERRUPTED` | Same hash & `!force_new`: idempotent; `force_new=True`: supersede (`CANCELLED` first) & start fresh R1; diff hash & `!force_new`: Error `ACTIVE_REVIEW_EXISTS` | Error (`RESUME_OR_CANCEL`) | Re-runs only `INTERRUPTED` members (plus recovery targets) on stored `plan_text` + `context_files_json` (**does NOT consume `retry_count`**, capped at `attempt <= 3`) → `RUNNING` → Steps 1..7; no targets left: persist-only completion | Error (`NOT_AWAITING_USER`) | Error (`NOT_READY`) | `CANCELLED` | `SKIPPED` |
| `CONVERGED` | Same hash & `!force_new`: idempotent; `force_new=True`: supersede (`CANCELLED` first) & start fresh R1; diff hash & `round < max_rounds`: Error `USE_NEXT_ROUND`; diff hash & `round >= max_rounds`: Error `USE_FINALIZE` | **Re-opens** if `round < max_rounds` & diff vs last reviewed `plan_text` exceeds budget → `RUNNING` (`round+1`); **if within budget**: Error `USE_FINALIZE` | Error (`ALREADY_CONVERGED`) | Error (`NOT_AWAITING_USER`) | Diffs vs last reviewed `plan_text`: within budget → `FINALIZED`; over budget & `round < max_rounds` → `USE_NEXT_ROUND`; over budget & `round >= max_rounds` → `FINALIZED` + disclosure | Error (`ALREADY_TERMINAL`) | `SKIPPED` |
| `DIMINISHING_RETURNS` | Same as `CONVERGED` | Same as `CONVERGED` | Error (`ALREADY_TERMINAL`) | Error (`NOT_AWAITING_USER`) | Same as `CONVERGED` (preserves `finalized_from_status` & disclosure flags) | Error (`ALREADY_TERMINAL`) | `SKIPPED` |
| `MAX_ROUNDS_REACHED` | Same hash & `!force_new`: idempotent; `force_new=True`: supersede (`CANCELLED` first) & start fresh R1; diff hash & `!force_new`: Error `USE_FINALIZE` | Error (`MAX_ROUNDS_REACHED`) | Error (`MAX_ROUNDS_REACHED`) | Error (`NOT_AWAITING_USER`) | Accepts **any** diff vs last reviewed `plan_text` → `FINALIZED` + `unreviewed_delta_lines` + disclosure | Error (`ALREADY_TERMINAL`) | `SKIPPED` |
| `FINALIZED` | Same `finalized_plan_hash` & `!force_new`: idempotent; **different hash** OR `force_new=True`: starts fresh review | Error (`ALREADY_FINALIZED`) | Error (`ALREADY_FINALIZED`) | Error (`ALREADY_FINALIZED`) | Same hash: idempotent; diff hash: Error `SUBMIT_NEW_REVIEW` | Error (`ALREADY_FINALIZED`) | Unchanged hash: Error (`ALREADY_FINALIZED`); **changed plan hash** (or explicit `plan_path` with new hash / `'*'`): writes `conversation_skips` entry |
| `REVIEW_UNAVAILABLE` | Starts fresh review | Error (`REVIEW_UNAVAILABLE`) | **Reopens** (→ `RUNNING`, same round, recovery targets only) iff a recovery target exists (user-approved `unbench`, ended/cleared cooldown, cleared canary bench) and no other review is active for its `canonical_plan_key` (else Error `ACTIVE_REVIEW_EXISTS`); no recovery target: Error (`RETRY_EXHAUSTED`) | Error (`NOT_AWAITING_USER`) | Error (`REVIEW_UNAVAILABLE`) | `CANCELLED` | `SKIPPED` *(required to pass strict gate!)* |
| `CANCELLED` | Starts fresh review | Error (`CANCELLED`) | Error (`CANCELLED`) | Error (`CANCELLED`) | Error (`CANCELLED`) | Idempotent return | `SKIPPED` |
| `SKIPPED` | Same hash & `force_new=False`: idempotent; diff hash OR `force_new=True`: starts fresh review | Error (`SKIPPED`) | Error (`SKIPPED`) | Error (`SKIPPED`) | Error (`SKIPPED`) | Error (`SKIPPED`) | Idempotent return |

*(Whenever `force_new=True` supersedes an active/ready review, update the old row's `status = 'CANCELLED'` inside the same `BEGIN IMMEDIATE` transaction BEFORE inserting the new row so `idx_reviews_active_key` never raises `UNIQUE constraint failed`.)*

---

## 10. MCP Tool Surface (8 Tools)

- **Async `wait_seconds` contract (shared by `council_submit_review`, `council_next_round`, AND `council_status`):**
  - Default `loop_guards.default_wait_seconds` (`120`s) on submit/next_round, default `0`s on `council_status`; clamped to `[0, loop_guards.max_wait_seconds]` (`480`s, deliberately below Antigravity's `600s` MCP tool timeout — multi-call `POLL_STATUS` polling is expected when a reviewer runs near its `600s` timeout). `0` returns immediately with current state.
  - Background task starts immediately so any inline stale-canary `auto_reverify` + reviewer execution share the single `wait_seconds` budget.
  - If canary/reviewers are still active when `wait_seconds` elapses, returns `{review_id, status: "RUNNING", round, recommended_action: "POLL_STATUS", elapsed_s, members: [{member_id, status}], poll_after_seconds: 15}` while background tasks continue running under the MCP server.
- **Unforgeable fallback token parameter:** Every `council_*` tool declares an optional `hc_token: str | None = None` in its MCP `inputSchema` (atomically consumed from `tool_calls_context`, ignored if unknown/expired/reused).
- **File-backed vs. inline lock (uniform across `council_next_round` & `council_finalize`):**
  - If `review.plan_path` is non-null: **forbid** inline `content`; if `plan_path` is passed, assert `realpath(plan_path) == review.canonical_plan_key` (else Error `PLAN_PATH_MISMATCH`); always re-validate (`validate_plan_path` — containment, secret-deny, regular file, size limit) and read `review.plan_path` directly from disk so `finalized_plan_hash` can never desync from disk.
  - If `review.plan_path` is null (inline review): **forbid** `plan_path` on `council_next_round` / `council_finalize` (require inline `content`).

1. **`council_submit_review`**: `kind` (`spec | plan | feature_design | fix_design | code_review`), `plan_path` OR `content` (for `code_review`: optional `scope` plus an optional brief as `content`, never `plan_path`; see *Project Code Review*), optional `topic_key` (slug for inline `canonical_plan_key = inline:<kind>:<topic_key>`), optional `context_paths`, optional `requesting_model` (M1 fallback), optional `context_summary`, optional `force_new: bool = false`, optional `wait_seconds`.
   - Sweeps reapable orphan jobs first; enforces combined input size check (`len(plan_bytes) <= max_plan_bytes`, `sum(context_bytes) <= max_context_total_bytes`, `total <= max_combined_input_bytes`, else Error `PAYLOAD_TOO_LARGE`) and `validate_plan_path` / `validate_context_paths` secret-deny + containment.
   - Dedupes on `(conversation_id, canonical_plan_key)` inside `BEGIN IMMEDIATE` (backed by `idx_reviews_active_key`); snapshots post-exclusion roster, clamped `loop_guards`, `context_paths_json`, `context_summary`, and Round 1 `context_files_json`.
2. **`council_next_round`**: `review_id`, **`expected_round`** (ALWAYS the review's *current* `review.round`), optional `retry_failed_only: bool = false`, optional `plan_path` / `content`, optional `context_paths` (defaults to `reviews.context_paths_json`, re-validated & re-read from disk), optional `dispositions`, optional `change_summary`, optional `wait_seconds`, optional `include_timeouts: bool = false`, optional `unbench: list[member_id]`.
   - Supports idempotent replay when `status == "RUNNING"` (matching `expected_round` + `plan_hash` / retry mode).
   - `include_timeouts=True` (with `retry_failed_only=True`) also retries `TIMEOUT` members when enough reviewers already succeeded; by default they are skipped and the `RETRY_EXHAUSTED` message says so.
   - `unbench` grants each named benched member one recovery attempt (§9 *Member Guards*). It spends quota on a member that already failed, so it **fails closed**: without verified user approval (`PreToolUse` `force_ask`/`ask` or MCP Elicitation) it raises `USER_APPROVAL_REQUIRED`, naming `high-council doctor --unbench <review_id> <member>` as the out-of-band path. A member not in the review's roster, or not benched, raises `INVALID_INPUT`. The agy hook denies an `unbench` wrapped in `call_mcp_tool` and tells the model to call the tool directly or use `doctor`.
   - When `retry_failed_only=True`: **rejects** new `plan_path`, `content`, `context_paths`, or `dispositions` — reuses stored `review_rounds.plan_text`, `plan_hash`, `context_files_json`, and `change_summary` for `expected_round` (enforcing `RETRY_TOO_EARLY` if before `retry_after_at` on `RATE_LIMITED`, and capping `INTERRUPTED` resumes at `attempt <= 3`).
   - When `retry_failed_only=False`: applies file-backed/inline lock + path/size/secret validation, runs unverified-disposition fast-path first (emitting `recommended_action = "FINALIZE"` if converged with changed hash), then spawns `expected_round + 1` with fresh `context_files_json` snapshot if blockers remain.
3. **`council_record_user_decisions`**: `review_id`, `decisions` (`[{finding_ids, question, decision}]`). Gated by `PreToolUse` (`force_ask`/`ask`) or fail-closed MCP Elicitation (no double prompt). **Requires full coverage** of all open pause-triggering findings (`user_decision`, verified `disputed_blocker`, verified `deferred_blocker`), else Error `INCOMPLETE_USER_DECISIONS`. Locks decisions, closes covered findings, and re-runs Steps `2 → 3 → 5 → 6 → 7`.
4. **`council_finalize`**: `review_id`, optional `plan_path` / `content` (enforcing file-backed/inline lock + `validate_plan_path`), optional `dispositions` (validates ALL entries upfront before any write; accepts `info`-finding dispositions only, skipping non-`info` targets into `ignored_dispositions` without mutating blockers; persisted atomically in the same transaction as `FINALIZED` strictly after budget/`USE_NEXT_ROUND` checks pass, and also accepted idempotently on `FINALIZED` replay with matching hash). Always diffs against the **last `COMPLETED` round's `review_rounds.plan_text`**, computing `changed_lines = sum(max(i2 - i1, j2 - j1) for tag, i1, i2, j1, j2 in SequenceMatcher(None, old_lines, new_lines).get_opcodes() if tag != "equal")` (no double-counting modified lines). Change budget uses frozen snapshot config: `max_changed = min(finalize_max_changed_lines, max(finalize_min_changed_lines, int(finalize_max_diff_ratio * reviewed_line_count)))`. Transitions ready reviews to `FINALIZED` (preserving `finalized_from_status` and disclosure flags) and returns both `review_summary` (`summary_stage: "final"`) and compact sanitized `summary_markdown` (`<= 6144` UTF-8 bytes; pre-finalize ready statuses return `review_summary` with `summary_stage: "preliminary"` and omit `summary_markdown`).
5. **`council_cancel`**: `review_id`. Safely kills active reviewer process groups (`proc_start_time` verified) and marks review `CANCELLED`.
6. **`council_skip`**: `reason`, optional **`review_id`**, optional `plan_path`. Gated by `PreToolUse` (`force_ask`/`ask`) or fail-closed MCP Elicitation (no double prompt). Transitions matching review to `SKIPPED` (recording `skip_reason` and cancelling active jobs) or inserts a `conversation_skips` record (`canonical_plan_key` or `'*'`, with `approval_verified`).
7. **`council_status`**: `review_id` (optional — defaults to latest active review in conversation), optional **`wait_seconds`** (default `0`, max `max_wait_seconds`). Polls/waits on active async jobs (with suspend-safe stale reaping), returns review status, per-member statuses/attempts, and, only when non-empty, `benched_members` (`[{member_id, reason}]`, reason `FAILURES|PROBATION|BUDGET`), `cooling_members` (`[{member_id, until_ts, retry_after_seconds}]`) and `live_jobs` (`[{member_id, round, pid, age_s}]` from `running_jobs`); open blockers, `info_findings` (with latest `disposition`), `cumulative_cost_usd_reported`, `rounds_remaining`, disclosure flags, `review_summary` / `summary_markdown` when ready/finalized, and `transcript_path`.
8. **`council_roster`**: Lists configured/enabled council members, effort mappings, canary status, TOFU overlay trust status, and current self-exclusion settings.

### Project Code Review (`kind: "code_review"`, `server/code_review.py`)
- **Input.** `scope = {paths?, diff_base?, focus?, max_files?, include_unchanged?}`; unknown keys, a non-list `paths`, `max_files < 1` or a non-boolean `include_unchanged` give `INVALID_INPUT`. `scope` is rejected for other kinds; `plan_path` and `context_paths` are rejected for `code_review`; an optional brief comes in `content` (`<= max_plan_bytes`). `focus` and the brief form `brief_text` and reach reviewers only inside randomized untrusted XML blocks.
  - `paths`: workspace-relative paths (default `["."]`, at most 64), matched literally (`GIT_LITERAL_PATHSPECS=1`, so `pages/[id].tsx` works). Entries starting with `:` (pathspec magic) or `-`, globs (`*`, `?`), absolute paths, `..` escapes and control characters are rejected.
  - `diff_base`: rejected if it starts with `-`, contains whitespace or control characters, or exceeds 256 chars. It is resolved once with `git rev-parse --verify --quiet --end-of-options <ref>^{commit}`; only that SHA is stored (`code_review_scopes.base_sha`) and ever passed on. No repo, an empty repo, or no resolvable commit gives `INVALID_INPUT`.
  - Default `canonical_plan_key` is `code_review:<sha256(sorted paths, diff_base)[:12]>` unless `topic_key` is given.
- **Git safety.** Every call runs from the workspace root with an argv list, `git --no-pager -c core.fsmonitor=false`, a timeout (`code_review.git_timeout_s`, default 30 s; a timeout gives the retryable error `GIT_TIMEOUT`, never `INVALID_INPUT`) and a scrubbed environment (`GIT_OPTIONAL_LOCKS=0`, `GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_NO_LAZY_FETCH=1`, `GIT_LITERAL_PATHSPECS=1`, `LC_ALL=C`; `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`, `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_COUNT`/`KEY_*`/`VALUE_*`, `GIT_CONFIG_PARAMETERS`, `GIT_EXTERNAL_DIFF` and `GIT_ATTR_SOURCE` unset). Every call also passes `-c protocol.allow=never` and `-c protocol.<ext|file|ssh|git|http|https>.allow=never` (command-line `-c` beats a repo's `protocol.ext.allow=always`), so a partial clone never lazily fetches a missing blob through a repo-configured transport. `log` also gets `--no-ext-diff --no-textconv --no-show-signature` (those flags are diff options, so only `log`/`diff-tree` take them). The only subcommands used are `rev-parse`, `config`, `ls-files`, `ls-tree`, `check-attr`, `cat-file --batch` and `log`; none runs a filter driver, and `git diff`, `git status` and `git hash-object` are never used. Each call also neutralizes every configured filter (`-c filter.<n>.clean= …smudge= …process= …required=false`); a filter name outside `[A-Za-z0-9][A-Za-z0-9_.-]*` is skipped with a `filter_name_skipped` disclosure.
- **Enumeration and checks.** Files come from `git ls-files -z --cached --others --exclude-standard -- <paths>` (gitlinks skipped; paths stay workspace-relative, also from a repo subdirectory), or a plain walk with built-in ignores outside git. Every entry must be a regular non-symlink file whose realpath stays inside the workspace and that passes `is_secret_path` on the raw and the real path. Lockfiles and minified bundles stay in scope as hash-only entries (an edit outside the manifest is listed in `unreviewed_changed_files` but charges 0 lines) but never enter the manifest unless a finding pins them; they are tallied as `lockfile`/`minified`. Excluded and tallied by reason: `symlink`, `not_regular`, `outside_workspace`, `secret`, `denylisted_extension` (images, archives, fonts, compiled objects, databases, media), `too_large` (`> code_review.max_file_bytes` and `storage.max_evidence_file_bytes`), `binary` (NUL in the first 8 KiB) and `non_utf8`.
- **Changed set (one code path, in Python).** Each file's git blob id is computed from its raw bytes (`sha1` or `sha256` per `rev-parse --show-object-format`) and compared with `git ls-tree -r -l -z <base>` (`diff_base`, else `HEAD` for ranking only):
  - unattributed path (`check-attr filter` is `unset`/`unspecified`): `modified` iff the ids differ, unless they match after CRLF→LF normalisation (or, for mixed endings, the base blob read via `cat-file --batch` matches after normalising both sides; unreadable → `unknown` + `ranking_degraded`);
  - attributed path: `modified` iff the index blob (`ls-files -s`) differs from the base blob; otherwise `unknown` (a non-changed state, disclosed as `change_unknown`) iff the raw worktree id differs from the index id. An unmodified LFS or nbstripout file is therefore never "changed". Attributed paths are delivered manifest-only;
  - paths missing from the base are `added`; base paths missing from the worktree are deleted.
- **Ranking and manifest (sticky).** Round 1 ranks changed and untracked files, then `is_high_risk_path`, then last-commit order (`git log -n 1000 --relative --name-only -z --format=%x00%ct`), then path; never mtime. A git failure keeps the first two tiers, uses path order and discloses `ranking_degraded`. The manifest is the top `min(scope.max_files, code_review.max_manifest_files)` files; a `diff_base` review takes changed and untracked files only unless `include_unchanged`. Round N keeps the previous manifest minus deleted or newly excluded files, plus newly changed files within the remaining cap. Files with open findings are always pinned, even past the cap or outside `scope.paths`. Every pinned path is re-checked each round, even if `ls-files` does not list it (gitignored) or it is outside `scope.paths`. A finding closes as `out_of_scope` only when an on-disk check finds its file is no longer a regular, non-symlink, non-secret file inside the workspace (deleted or renamed), with a disclosure; cap eviction, lockfile or binary exclusion and gitignore never close one. The summary counts these in `blockers_out_of_scope`, never in `blockers_open`. `select_effort` treats high-risk manifest paths like high-risk plan paths.
- **Delivery (per member, keyed on its own `full_mode`).** Bodies are rendered with a `NNNNN| ` line-number gutter. Full mode packs bodies in rank order up to `code_review.max_bytes_per_member` (default 100 KiB): a file larger than the budget is skipped and reported (`too_large_for_budget`) while smaller ones keep packing. A `diff_base` review's inlined body also lists its changed line ranges, plus the base-to-worktree hunks when they are at most 4 KiB. In round 2+, a pinned file whose body did not fit gets ±40-line windows around its open findings. Re-review mode sends, per file changed since round N−1, the smaller of its hunks (new-file line numbers, `+`/`-`/space prefixes) or its full body. Pinned files carry ±40-line finding windows (minus hunk-covered lines), and everything else is listed manifest-only (path, lines, changed ranges). Hard ceiling: `2 × max_bytes_per_member`. Degradation order: drop unpinned unchanged files, narrow pinned files to their windows, then make the rest manifest-only, disclosing `manifest_truncated`.
- **Snapshots, hashes and budgets.** Every round stores one `round_file_snapshots` row per in-scope file (raw `sha256`, `lines`, stat key) and a zlib-compressed `file_blobs` entry (once per hash) for each manifest file and its diff-base version. `plan_hash`/`finalized_plan_hash` are computed over the canonically sorted `(path, sha256)` of all in-scope files plus `brief_text`; `review_rounds.plan_text` holds the human-readable manifest listing and `context_files_json` stays `'[]'`. Re-walks reuse the previous round's `(sha256, lines)` when `(mtime_ns, size, ino, ctime_ns)` match and neither mtime nor ctime is within 2 s of that snapshot (racy-clean). Manifest and pinned files are always re-hashed, at finalize too. Past `code_review.max_scope_files` (default 5,000), only sticky/pinned, untracked, staged and size-changed files are hashed first, with a `scope_truncated` disclosure. At persist, manifest files are re-hashed and drift is disclosed as `files_changed_during_review`. `next_round` and `finalize` re-walk the stored scope (they take no `plan_path`/`content`/`context_paths`). Changed lines are counted over source diffs of manifest files, and any changed, new or deleted in-scope file outside the manifest charges `max(old lines, new lines)` and is listed in `unreviewed_changed_files`. A hash-only file (lockfile, minified bundle) that changed outside the manifest is listed but charges 0 lines: another round would not inline it, so a charge would only force a paid round that reviews nothing. The budget is `compute_finalize_budget(sum of the reviewed round's manifest lines)`.
- **Retention.** On round advance, snapshots older than round N−1 are dropped and hash-only rows are kept for the latest round only. `FINALIZED`, `CANCELLED` and `SKIPPED` keep only the latest round; `REVIEW_UNAVAILABLE` keeps everything (it can be reopened). The startup sweep drops snapshots of reviews whose `updated_at` is older than 14 days and garbage-collects unreferenced blobs. When round N−1's snapshot is gone, round N rebuilds the manifest like round 1, delivers full mode to every member and discloses `snapshot_expired`.
- **Evidence.** `process_reviewer_findings` receives `kind`; for `code_review` only `workspace_code` evidence can verify (`plan_quote`/`section_anchor` are unverified with a warning). `_verify_workspace_code` checks the round snapshot before any on-disk check, so a file deleted mid-round still verifies; it falls back to the live file only for files outside the manifest. A leading `NNNNN| ` gutter whose numbers are consecutive is stripped from the quote before matching (its first number fills a missing `line`), and `evidence_path` is stored normalized.
- **Surface.** Responses carry `code_review = {scope, diff_base_sha, manifest_files, in_scope_files, disclosures}`; finalize adds `unreviewed_changed_files`. Code reviews never create `conversation_plans` rows, so hooks never gate or nudge them. `code_review.*` config keys are trusted-layer only (not in the repo overlay allow-list); invalid values fall back to their defaults.

### Canonical `review_summary` JSON Contract
Returned on `CONVERGED`, `DIMINISHING_RETURNS`, `MAX_ROUNDS_REACHED` (`summary_stage: "preliminary"`, no `summary_markdown`) and `FINALIZED` (`summary_stage: "final"`, plus compact sanitized `summary_markdown <= 6144` bytes). Connected components under `reraises_id` guarantee exact reconciliation (`blockers_raised == blockers_resolved + blockers_open + blockers_downgraded + blockers_decided_by_user + blockers_rejected_unverified + blockers_out_of_scope` and `info_total == info_incorporated_owner_reported + info_accepted_plan_unchanged + info_rejected + info_deferred + info_untracked`):
```json
{
  "summary_stage": "final",
  "final_status": "FINALIZED",
  "finalized_from_status": "CONVERGED",
  "stop_reason": null,
  "stats": {
    "rounds_started": 2,
    "rounds_completed": 2,
    "max_rounds": 5,
    "elapsed_seconds_submit_to_last_update": 240.5,
    "review_active_seconds": 185.2,
    "reviewer_cumulative_seconds": 310.4,
    "cost_usd_reported": 3.0125,
    "cost_reported_attempts": 2,
    "total_attempts": 4,
    "members_without_cost": ["gemini-carbon"],
    "tokens_reported": {"input": 12000, "output": 3500, "thinking": 1500, "reported_attempts": 4, "total_attempts": 4},
    "per_reviewer": [
      {"member_id": "claude-fable", "rounds_ok": 2, "rounds_failed": 0, "findings_raised": 5, "blockers_raised": 3, "duration_s": 160.1, "cost_usd_reported": 3.0125}
    ],
    "counts": {
      "total_logical_findings": 5,
      "blockers_raised": 3,
      "blockers_resolved": 2,
      "blockers_open": 0,
      "blockers_downgraded": 0,
      "blockers_decided_by_user": 1,
      "blockers_rejected_unverified": 0,
      "blockers_out_of_scope": 0,
      "bugs_solved": 1,
      "gaps_filled": 1,
      "contradictions_solved": 0,
      "architecture_fixes_verified": 0,
      "info_total": 2,
      "info_incorporated_owner_reported": 1,
      "info_accepted_plan_unchanged": 0,
      "info_rejected": 1,
      "info_deferred": 0,
      "info_untracked": 0,
      "user_decisions_locked": 1
    }
  },
  "impact_breakdown": {
    "bugs_and_issues_solved": {"total": 1, "truncated": false, "items": [{"finding_id": "R1-fable-01", "severity": "high", "category": "correctness", "member_id": "claude-fable", "title": "...", "resolution": "reviewer_confirmed"}]},
    "gaps_filled": {"total": 1, "truncated": false, "items": []},
    "contradictions_solved": {"total": 0, "truncated": false, "items": []},
    "architecture_and_design_fixes_verified": {"total": 0, "truncated": false, "items": []},
    "improvements_incorporated_owner_reported": {"total": 1, "truncated": false, "items": []},
    "decided_by_user": {"total": 1, "truncated": false, "items": [{"finding_id": "R1-fable-03", "severity": "high", "category": "architecture", "member_id": "claude-fable", "title": "...", "resolution": "resolved_by_user_decision", "user_decision": "..."}]},
    "open_or_deferred_items": {"total": 0, "truncated": false, "items": []},
    "suggestions_not_incorporated": {"total": 1, "truncated": false, "items": []}
  }
}
```

---

## 11. SQLite Ledger Schema & Concurrency (`core/schema.py`, `core/ledger.py`)

Single SQLite DB (`~/.config/high-council/ledger.db`, file mode `0600`, dir `0700`; it holds code-review file snapshots) pre-created via `os.open(db_path, os.O_CREAT | os.O_RDWR, 0o600)` (with `umask` guard so `-wal`/`-shm` sidecars inherit `0600` immediately; transcripts `0600`), opened with `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;` and `PRAGMA busy_timeout=5000;` (MCP server) / `PRAGMA busy_timeout=1000;` (hooks).

### SQLite Python 3.9 Compatibility, Foreign Keys & Safe Concurrent Migration
- **`MIN_SQLITE_VERSION = (3, 24, 0)`** checked at startup; **NO `RETURNING` clauses** (3.35+) and **NO `STRICT` tables** (3.37+) — enforced by static tests in `tests/test_ledger.py`.
- **Upsert `conversations` before every child insert:** Because `PRAGMA foreign_keys=ON` is active, `ledger.py` MUST upsert the parent `conversations` row inside the same `BEGIN IMMEDIATE` transaction before inserting into `reviews`, `conversation_plans`, `conversation_skips`, `conversation_edits`, or `conversation_nudges`.
- **All child foreign keys declare `ON DELETE CASCADE`** (and `conversation_plans.active_review_id` uses `REFERENCES reviews(review_id) ON DELETE SET NULL` — zero circular FK traps!).
- **Active-review partial unique index** (SQLite 3.8.0+):
  `CREATE UNIQUE INDEX idx_reviews_active_key ON reviews(conversation_id, canonical_plan_key) WHERE status IN ('RUNNING', 'ACTIVE', 'AWAITING_USER_INPUT', 'NEEDS_RETRY', 'INTERRUPTED', 'CONVERGED', 'DIMINISHING_RETURNS', 'MAX_ROUNDS_REACHED');`
- Wrap `PRAGMA user_version` check and **strictly additive** DDL migrations inside **`BEGIN IMMEDIATE`**; re-read `user_version` inside the transaction before migrating.
- **Forward-version safety (`db_user_version > CODE_SCHEMA_VERSION`):**
  - `hook_cli.py`: rollback, log warning to `hook-errors.log`, and fail open with `_noop_json(sys.argv)`.
  - `mcp_server.py`: rollback and return structured error `SCHEMA_VERSION_TOO_NEW` (instructing the user to update the older plugin install) — never corrupt state or silently no-op writes.

### Normalized Tables
- **`conversations`**: `conversation_id` PK, `root_conversation_id`, `harness`, `workspace_root`, `active_model`, `last_prompt_id`, `updated_at`
- **`conversation_plans`**: `(conversation_id, canonical_plan_key)` PK, `conversation_id` FK (`ON DELETE CASCADE`), `plan_path`, `last_seen_hash`, `active_review_id` FK (`REFERENCES reviews(review_id) ON DELETE SET NULL`), `review_epoch` (`INTEGER NOT NULL DEFAULT 0`), `pending_nudge`, `pending_user_markdown`, `updated_at` *(supports multiple plan files such as `spec.md` + `plan.md` in one session without clobbering!)*
- **`conversation_skips`**: `(conversation_id, canonical_plan_key)` PK (`'*'` for conversation-wide), `conversation_id` FK (`ON DELETE CASCADE`), `reason`, `plan_hash`, `approval_verified` (`INTEGER NOT NULL DEFAULT 0`), `created_at`
- **`tool_calls_context`**: `tool_use_id` PK (harness `_meta` ID or CSPRNG `hc_token` nonce), `conversation_id`, `workspace_root`, `requesting_model`, `artifact_dir`, `hook_prompt_requested` (`INTEGER NOT NULL DEFAULT 0`), `permission_mode`, `consumed_at`, `created_at` *(short-lived correlation rows, single-use consumed, pruned after 1 hour)*
- **`conversation_edits`**: `(conversation_id, prompt_id, file_path)` PK, `conversation_id` FK (`ON DELETE CASCADE`), `first_seen_at` (`INSERT OR IGNORE`)
- **`conversation_nudges`**: `(conversation_id, canonical_plan_key, review_epoch, scope)` PK, `conversation_id` FK (`ON DELETE CASCADE`), `nudged_at` (`INSERT OR IGNORE`) *(prevents per-edit nudge spam!)*
- **`reviews`**: `review_id` PK, `conversation_id` FK (`ON DELETE CASCADE`), `canonical_plan_key`, `workspace_root`, `kind`, `status` (`ReviewStatus`), `finalized_from_status`, `pause_reason`, `skip_reason`, `round`, `user_pauses`, `plan_path`, `plan_hash`, `finalized_plan_hash`, `context_paths_json`, `context_summary`, `unreviewed_delta_lines`, `partial_failure`, `unverified_rejected_count`, `requester_model`, `requester_unresolved`, `roster_snapshot_json`, `loop_guards_snapshot_json`, `transcript_path`, `created_at`, `updated_at`
- **`review_rounds`**: `(review_id, round)` PK, `review_id` FK (`ON DELETE CASCADE`), `plan_hash`, `plan_text`, `context_files_json`, `diff_text`, `change_summary`, `status` (`RoundStatus`), `retry_count`, `rate_limit_retries`, `retry_after_at`, `created_at`
- **`round_member_results`**: **`(review_id, round, member_id, attempt)` PK**, `review_id` FK (`ON DELETE CASCADE`), `status` (`MemberStatus`), `verdict`, `provider_session_id`, `duration_s`, `input_tokens`, `output_tokens`, `thinking_tokens`, `cost_usd`, `retry_after_s`, `error_text`, `raw_json`, `created_at`
- **`findings`**: `(review_id, finding_id)` PK, `review_id` FK (`ON DELETE CASCADE`), `round`, `member_id`, `severity`, `evidence_verified`, `matched_line`, `category`, `resolution_type`, `reraises_id`, `state` (`open|closed|superseded|info`), `closed_by_round`, `closed_reason`, `location`, `evidence_kind`, `evidence_quote`, `evidence_path`, `evidence_line`, `title`, `details`, `suggestion`, `user_question_json`
- **`dispositions`**: `(review_id, round, finding_id)` PK, `review_id` FK (`ON DELETE CASCADE`), `status` (`accepted|rejected|deferred`), `reason`
- **`user_decisions`**: `id` PK, `review_id` FK (`ON DELETE CASCADE`), `round`, `question`, `decision`, `approval_verified`, `created_at`
- **`user_decision_findings`**: `(decision_id, review_id, finding_id)` PK, FK to `user_decisions(id)` (`ON DELETE CASCADE`) and `findings(review_id, finding_id)` (`ON DELETE CASCADE`)
- **`running_jobs`**: `(review_id, round, member_id)` PK, `review_id` FK (`ON DELETE CASCADE`), `owner_instance_id`, `owner_pid`, `owner_proc_start_time`, `pid`, `pgid`, `proc_start_time`, `started_at`, `heartbeat_at`
- **`canary_state`**: `cache_key` PK (`sha256(backend + cli_version + binary_realpath + argv_template + settings_json + tool_config)`), `backend`, `cli_version`, `passed`, `verified_at`

**Additive tables** (§9 *Member Guards*, §10 *Project Code Review*). Created by `ensure_additive_tables` with `CREATE TABLE IF NOT EXISTS` on every migration path, after a read-only `sqlite_master` check, so `user_version` stays unchanged and older servers on the same ledger keep working:
- **`member_bench_events`**: `id` PK, `review_id` FK (`ON DELETE CASCADE`), `member_id`, `action` (`bench|unbench`), `reason`, `at_round`, `ts`; index `(review_id, member_id, ts)`. `unbench` rows are authoritative; `bench` rows are the audit record (the count over `round_member_results` decides).
- **`member_cooldowns`**: `quota_key` PK, `member_id`, `until_ts`, `reason`, `created_at`
- **`member_guard_state`**: `quota_key` PK, `probation_cleared_at` (set by `doctor --clear-cooldown`)
- **`canary_passes`**: `cache_key` PK, `last_passed_at` (monotonic `MAX`; clears `CANARY_FAILED` counts for that key)
- **`code_review_scopes`**: `review_id` PK FK (`ON DELETE CASCADE`), `scope_json`, `brief_text`, `base_sha` (resolved `diff_base` commit), `disclosures_json`
- **`file_blobs`**: `sha256` PK, `content` (zlib-compressed UTF-8 file body, stored once per hash)
- **`round_file_snapshots`**: `(review_id, round, path)` PK, `review_id` FK (`ON DELETE CASCADE`), `sha256`, `lines`, `mtime_ns`, `size`, `ino`, `ctime_ns`, `in_manifest`, `manifest_rank`, `change` (`added|modified|unchanged|unknown`), `attributed`, `base_sha256`, `snapshot_at`
- **`running_canaries`**: `backend` PK, `cache_key`, `owner_instance_id`, `owner_pid`, `owner_proc_start_time`, `started_at` (one live canary per backend; a slot whose owner is dead or older than 300 s is stale)

**TTL pruning:** Prune all reviews and conversations (completed AND abandoned non-terminal, **excluding any review/conversation with active `running_jobs`**) with `updated_at < now - prune_after_days` (default `30`), plus orphaned transcripts, expired `conversation_skips`, stale `tool_calls_context` rows, and old `canary_state` rows.

---

## 12. Interception Tiers, Path Containment & Gate Allow-Lists

### Path Matching & Containment (`core/pathmatch.py`)
- **Recursive glob engine (Python 3.9 safe):** Compiles POSIX/recursive globs (`**`, `*`, `?`) into anchored regexes (handling leading `**/`, middle `/**/`, and trailing `/**` across 0-or-more path segments — never relying on Python 3.9 `fnmatch`/`PurePath.match` for recursive patterns).
- **Dynamic Claude plans directory:** Resolve Claude's plans dir from `os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "plans")` (never hardcoded `~/.claude/plans`).
- **Plan classification (case-insensitive):** Matches normalized workspace-relative paths against trusted `plan_path_patterns` (regexes) minus `plan_path_exclude_patterns` (+ TOFU-approved repo `plan_path_globs_extra`), AND automatically classifies external harness plan paths under `<claude_plans_dir>/*.md` and the conversation's validated `artifactDirectoryPath`.
- **Path containment & secret security (uniform across ALL path inputs — `submit`, `next_round`, `finalize`, `evidence`):**
  - `validate_plan_path(path, workspace_root, artifact_dir)`: resolves `os.path.realpath`, verifies regular file, `size <= max_plan_bytes`, **rejects files matching `secret_deny_basenames` / `secret_deny_dir_globs`**, and enforces strict containment inside authoritative `workspace_root`, `<claude_plans_dir>`, or the verified `tool_calls_context.artifact_dir` (which already rejected broad roots).
  - `validate_context_paths` & `validate_evidence_path`: `realpath` containment strictly inside authoritative `workspace_root`, regular file, size-capped, and **rejects files matching `secret_deny_basenames` / `secret_deny_dir_globs`**.

### Gate Allow-Lists & Mode Behavior
**Live on-disk plan freshness invariant (strict gates):** At gate time (`Stop` / `ExitPlanMode`), `hook_cli.py` **re-hashes every tracked plan file in `conversation_plans` on disk** (defeating `sed -i` / Bash edits that bypass `PostToolUse(Write|Edit)`!). An allowed status (`CONVERGED`, `DIMINISHING_RETURNS`, `MAX_ROUNDS_REACHED`, `FINALIZED`, `SKIPPED`, or `AWAITING_USER_INPUT` for `Stop`) passes strict gates **ONLY if the live on-disk `sha256` of every tracked plan file** matches its review's `plan_hash` / `finalized_plan_hash`, OR matches a `conversation_skips` row (`plan_hash == live_hash` or conversation-wide `'*'` skip).

| Event / Matcher | Allowed States (`strict` mode, **live on-disk hash clean**) | `advisory` (v1 default — M2) | `strict` (opt-in — M3) |
| :--- | :--- | :--- | :--- |
| **`PostToolUse`** (`Write\|Edit\|MultiEdit` in Claude; `write_file\|edit_file` in Antigravity) | N/A | **Claude:** upserts `conversation_plans` & returns one-shot `additionalContext` per `(canonical_plan_key, review_epoch)`. **Antigravity:** ignores errored calls, reads `args["Path"]`, upserts `conversation_plans` & queues nudge, outputs `{}`. | Upserts `conversation_plans` in ledger (`{}`). |
| **`PostInvocation`** *(Antigravity only)* | N/A | Emits queued one-shot model nudge (`injectSteps.systemMessage`) and/or user-only notice (`metadata.user_markdown` with `systemMessage: ""`, incl. `REVIEW_UNAVAILABLE` warning), deduped per `(canonical_plan_key, review_epoch)`. | Same user-only notices if needed. |
| **`Stop`** (Antigravity & Claude Code; skips subagents!) | `CONVERGED`, `DIMINISHING_RETURNS`, `MAX_ROUNDS_REACHED`, `FINALIZED`, `SKIPPED`, `AWAITING_USER_INPUT` *(live hash clean; NOT `RUNNING`, `REVIEW_UNAVAILABLE`, or `CANCELLED`!)* | **Claude:** non-blocking user-visible notice (skips if `agent_id` set). **Antigravity:** `{"decision": "stop"}` *(user notices via `PostInvocation`)*. | **Claude:** re-hashes tracked plans on disk; blocks with `stop_hook_active` guard (skips subagents). **Antigravity:** scoped to `conversationId`; re-hashes tracked plans on disk; returns `{"decision": "continue", "reason": "..."}` ONLY when `terminationReason == "NO_TOOL_CALL"` AND `not continuationActive` (else `{"decision": "stop"}`). |
| **`PreToolUse` (`ExitPlanMode`)** *(Claude Code, M3)* | `CONVERGED`, `DIMINISHING_RETURNS`, `MAX_ROUNDS_REACHED`, `FINALIZED`, `SKIPPED` *(live hash clean; NOT `RUNNING`, `AWAITING_USER_INPUT`, `REVIEW_UNAVAILABLE`, or `CANCELLED`!)* | No-op (`{}`). | **Hard gate:** re-hashes tracked plans on disk; denies until an allowed clean state is reached (on dirty hash, `REVIEW_UNAVAILABLE`, or `CANCELLED`, requires re-review/retry or user-gated `council_skip`). |
| **`PreToolUse`** (`council_skip` & `council_record_user_decisions`) | Always user-gated | Antigravity: `{"decision": "force_ask", ...}`; Claude Code: `permissionDecision: "ask"` (server skips redundant Elicitation when hook gate verified; otherwise fail-closed Elicitation). | Same (`strict` refuses to activate without verified Elicitation or non-bypassed hook gate). |
| **Tier 2 Intent & Tier 3 Blast Radius** *(M3, `blast_radius_file_threshold: null` by default)* | Any strict-allowed clean review for `prompt_id` or tracked plan | One-shot nudge per `prompt_id` (Claude `additionalContext`, Antigravity `PostInvocation` `injectSteps`; `FileChanged` tracks Bash edits). | Denies edit once per `prompt_id` when threshold/high-risk crossed. |

---

## 13. Security & Cross-Vendor Data-Flow Model (Required in `README.md`)
- **Cross-vendor transmission:** Submitting an artifact sends its content (plus optional `context_paths` and read-only non-secret workspace files accessed by reviewers) to every enabled council member's vendor (`Google` via `agy`, `Anthropic` via `claude`). Users can disable members globally or via a TOFU-approved repo `.high-council.json` (subject to non-zero post-exclusion roster enforcement).
- **Untrusted reviewer output & secret hygiene:** All untrusted prompt blocks (plan, context, summaries, diffs, dispositions, peer findings, user decisions) are isolated in randomized per-call XML delimiters; structured evidence is verified verbatim-first before truncation; all path inputs enforce `realpath` containment and secret-deny; both providers run `stream-json` in production with every-run tool checks and isolated temp-dir 6-vector canaries (never touching real `~/.ssh`); `.high-council.json` requires TOFU hash approval; `workspace_root` is never accepted from tool arguments; local storage is `0700`/`0600`.
- **Reviewer session artifacts:** `claude -p` runs with `--no-session-persistence`; `agy -p` does not support `--no-session-persistence`, so reviewer turns create local `agy` conversation entries (isolated via `--project`/`--new-project` or `agy conversations clean` per P0.2).
