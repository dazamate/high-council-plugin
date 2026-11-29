"""Tests for hook_cli.py (Python 3.9 -I safe, fail-open, call_mcp_tool, live on-disk re-hash, strict Stop/ExitPlanMode)."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from high_council.core.ledger import Ledger
from high_council.core.schema import CODE_SCHEMA_VERSION

HOOK_CLI = Path(__file__).resolve().parent.parent / "src" / "high_council" / "hook_cli.py"


def _run_hook(
    harness: str,
    event: str,
    payload: dict,
    *,
    env_extra: dict[str, str] | None = None,
    cwd: str | None = None,
) -> dict:
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    p = subprocess.run(
        [sys.executable, "-I", str(HOOK_CLI), "--harness", harness, "--event", event],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        cwd=cwd,
        timeout=15,
    )
    assert p.returncode == 0, f"Hook failed: stderr={p.stderr!r} stdout={p.stdout!r}"
    return json.loads(p.stdout)


def test_recursion_guard_emits_event_aware_valid_noop_json() -> None:
    assert _run_hook("agy", "PreToolUse", {}, env_extra={"HIGH_COUNCIL_REVIEWER": "1"}) == {"decision": "allow"}
    assert _run_hook("agy", "Stop", {}, env_extra={"HIGH_COUNCIL_REVIEWER": "1"}) == {"decision": "stop"}
    assert _run_hook("agy", "PostToolUse", {}, env_extra={"HIGH_COUNCIL_REVIEWER": "1"}) == {}
    assert _run_hook("claude", "PreToolUse", {}, env_extra={"HIGH_COUNCIL_REVIEWER": "1"}) == {}


def test_forward_schema_version_fails_open_with_valid_event_json(
    isolated_env: Path, tmp_path: Path
) -> None:
    db_path = tmp_path / "future.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(f"PRAGMA user_version = {CODE_SCHEMA_VERSION + 99}")
    conn.commit()
    conn.close()

    cfg_file = tmp_path / "council.json"
    cfg_file.write_text(json.dumps({"storage": {"db_path": str(db_path)}}), encoding="utf-8")

    out = _run_hook(
        "agy",
        "PreToolUse",
        {
            "conversationId": "c1",
            "workspacePaths": [str(isolated_env)],
            "toolCall": {"id": "tc1", "name": "council_submit_review", "args": {}},
        },
        env_extra={"HIGH_COUNCIL_CONFIG": str(cfg_file)},
    )
    assert out == {"decision": "allow"}


def test_agy_direct_tool_call_always_injects_single_use_hc_token(
    isolated_env: Path, tmp_path: Path
) -> None:
    """Regression: workspace_root resolved to the plugin root under Antigravity.

    Antigravity never forwards `toolCall.id` to the MCP server. Probed on agy 1.5.19, the
    `tools/call` `_meta` carries only `antigravity.google/conversation_id`,
    `.../root_conversation_id`, `.../artifacts_dir` and a progress token. A correlation row keyed
    on `toolCall.id` can therefore never be consumed, and the server falls back to its own cwd.
    The hook must key the row on a nonce and inject it through `overwrite`, which Antigravity
    merges into the tool arguments.
    """
    db_path = tmp_path / "ledger.db"
    cfg_file = tmp_path / "council.json"
    cfg_file.write_text(json.dumps({"storage": {"db_path": str(db_path)}}), encoding="utf-8")
    harness_call_id = "call_4210236230614353389"

    out = _run_hook(
        "agy",
        "PreToolUse",
        {
            "conversationId": "agy-c2",
            "workspacePaths": [str(isolated_env)],
            "modelName": "gemini-4-neon-medium",
            "toolCall": {
                "id": harness_call_id,
                "name": "mcp_high-council_high-council_council_submit_review",
                "args": {"kind": "plan", "toolSummary": "Submit plan"},
            },
        },
        env_extra={"HIGH_COUNCIL_CONFIG": str(cfg_file)},
    )
    assert out["decision"] == "allow"
    token = out["overwrite"]["hc_token"]
    assert isinstance(token, str) and len(token) >= 32
    assert token != harness_call_id

    with Ledger(str(db_path)) as ledger:
        assert ledger.consume_tool_call_context(harness_call_id) is None
        ctx = ledger.consume_tool_call_context(token)
        assert ctx is not None
        assert ctx["workspace_root"] == os.path.realpath(str(isolated_env))
        assert ctx["conversation_id"] == "agy-c2"
        assert ctx["requesting_model"] == "gemini-4-neon-medium"
        assert ledger.consume_tool_call_context(token) is None  # single use

    # Regression: prefixed gated tool name containing "high-council_" before "council_record_user_decisions"
    # MUST match GATED_TOOLS via rfind("council_"), return force_ask, and set hook_prompt_requested=1!
    for gated_full in (
        "mcp_high-council_high-council_council_record_user_decisions",
        "mcp_high-council_high-council_council_skip",
    ):
        out_gated = _run_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "agy-c2",
                "workspacePaths": [str(isolated_env)],
                "modelName": "gemini-4-neon-medium",
                "toolCall": {
                    "id": "call_gated",
                    "name": gated_full,
                    "args": {},
                },
            },
            env_extra={"HIGH_COUNCIL_CONFIG": str(cfg_file)},
        )
        assert out_gated["decision"] == "force_ask", f"Expected force_ask for {gated_full}, got {out_gated}"
        gtok = out_gated["overwrite"]["hc_token"]
        with Ledger(str(db_path)) as ledger:
            gctx = ledger.consume_tool_call_context(gtok)
            assert gctx is not None
            assert gctx["hook_prompt_requested"] == 1


def test_agy_pretooluse_call_mcp_tool_and_posttooluse_postinvocation_flow(
    isolated_env: Path, tmp_path: Path
) -> None:
    db_path = tmp_path / "ledger.db"
    cfg_file = tmp_path / "council.json"
    cfg_file.write_text(json.dumps({"storage": {"db_path": str(db_path)}}), encoding="utf-8")
    env_extra = {"HIGH_COUNCIL_CONFIG": str(cfg_file)}

    # 1. call_mcp_tool non-council -> allow immediately
    out_other = _run_hook(
        "agy",
        "PreToolUse",
        {
            "conversationId": "agy-c1",
            "workspacePaths": [str(isolated_env)],
            "toolCall": {"id": "t-other", "name": "call_mcp_tool", "args": {"ToolName": "some_other_tool"}},
        },
        env_extra=env_extra,
    )
    assert out_other == {"decision": "allow"}

    # 2. call_mcp_tool council_skip -> force_ask + writes tool_calls_context with hook_prompt_requested=1
    out_skip = _run_hook(
        "agy",
        "PreToolUse",
        {
            "conversationId": "agy-c1",
            "workspacePaths": [str(isolated_env)],
            "modelName": "gemini-4-carbon-high",
            "toolCall": {"id": "t-skip", "name": "call_mcp_tool", "args": {"ToolName": "council_skip"}},
        },
        env_extra=env_extra,
    )
    assert out_skip["decision"] == "force_ask"
    with Ledger(str(db_path)) as ledger:
        ctx = ledger.consume_tool_call_context("t-skip")
        assert ctx is not None
        assert ctx["hook_prompt_requested"] == 1
        assert ctx["requesting_model"] == "gemini-4-carbon-high"

    # 3. PostToolUse error -> no-op {}; valid write_file on plan.md -> {} + queues one-shot PostInvocation nudge
    plan_file = isolated_env / "plan.md"
    plan_file.write_text("# Plan v1\n", encoding="utf-8")

    err_out = _run_hook(
        "agy",
        "PostToolUse",
        {
            "conversationId": "agy-c1",
            "workspacePaths": [str(isolated_env)],
            "error": "permission denied",
            "toolCall": {"id": "w1", "name": "write_file", "args": {"Path": str(plan_file)}},
        },
        env_extra=env_extra,
    )
    assert err_out == {}

    ok_out = _run_hook(
        "agy",
        "PostToolUse",
        {
            "conversationId": "agy-c1",
            "workspacePaths": [str(isolated_env)],
            "toolCall": {"id": "w2", "name": "write_file", "args": {"Path": str(plan_file)}},
        },
        env_extra=env_extra,
    )
    assert ok_out == {}

    # PostInvocation emits queued injectSteps once; second edit in same epoch does NOT re-spam
    pi1 = _run_hook(
        "agy",
        "PostInvocation",
        {"conversationId": "agy-c1", "workspacePaths": [str(isolated_env)]},
        env_extra=env_extra,
    )
    assert "injectSteps" in pi1 and len(pi1["injectSteps"]) == 1

    _run_hook(
        "agy",
        "PostToolUse",
        {
            "conversationId": "agy-c1",
            "workspacePaths": [str(isolated_env)],
            "toolCall": {"id": "w3", "name": "edit_file", "args": {"Path": str(plan_file)}},
        },
        env_extra=env_extra,
    )
    pi2 = _run_hook(
        "agy",
        "PostInvocation",
        {"conversationId": "agy-c1", "workspacePaths": [str(isolated_env)]},
        env_extra=env_extra,
    )
    assert pi2 == {}


def test_strict_stop_live_on_disk_rehash_defeats_sed_and_guards_termination_reason(
    isolated_env: Path, tmp_path: Path
) -> None:
    db_path = tmp_path / "strict.db"
    cfg_file = tmp_path / "council.json"
    cfg_file.write_text(
        json.dumps(
            {
                "interception": {"enforcement_mode": "strict"},
                "storage": {"db_path": str(db_path)},
            }
        ),
        encoding="utf-8",
    )
    env_extra = {"HIGH_COUNCIL_CONFIG": str(cfg_file)}

    plan_file = isolated_env / "plan.md"
    plan_file.write_text("# Plan v1\n", encoding="utf-8")
    v1_hash = hashlib.sha256(plan_file.read_bytes()).hexdigest()

    now = time.time()
    with Ledger(str(db_path)) as ledger:
        ledger.upsert_conversation_plan("strict-c1", os.path.realpath(str(plan_file)), os.path.realpath(str(plan_file)), v1_hash, workspace_root=str(isolated_env), now=now)
        with ledger.transaction() as c:
            c.execute(
                """
                INSERT INTO reviews (
                    review_id, conversation_id, canonical_plan_key, workspace_root,
                    kind, status, round, plan_path, plan_hash, finalized_plan_hash,
                    created_at, updated_at
                ) VALUES ('hc-s1', 'strict-c1', ?, ?, 'plan', 'FINALIZED', 1, ?, ?, ?, ?, ?)
                """,
                (os.path.realpath(str(plan_file)), str(isolated_env), os.path.realpath(str(plan_file)), v1_hash, v1_hash, now, now),
            )

    # Clean on disk -> Stop allowed!
    s_clean = _run_hook(
        "agy",
        "Stop",
        {
            "conversationId": "strict-c1",
            "workspacePaths": [str(isolated_env)],
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
        },
        env_extra=env_extra,
    )
    assert s_clean == {"decision": "stop"}

    # Mutate plan on disk bypassing PostToolUse (e.g. `sed -i` via Bash!)
    plan_file.write_text("# Plan v2 silently modified via sed\n", encoding="utf-8")

    # Live on-disk re-hash catches the silent edit -> decision="continue"!
    s_dirty = _run_hook(
        "agy",
        "Stop",
        {
            "conversationId": "strict-c1",
            "workspacePaths": [str(isolated_env)],
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
        },
        env_extra=env_extra,
    )
    assert s_dirty["decision"] == "continue"
    assert "hash mismatch" in s_dirty["reason"]

    # USER_CANCELED / ERROR / continuationActive NEVER force-continue!
    for term in ("USER_CANCELED", "ERROR", "MAX_INVOCATIONS", "MAX_TOKEN_BUDGET_EXCEEDED"):
        s_term = _run_hook(
            "agy",
            "Stop",
            {
                "conversationId": "strict-c1",
                "workspacePaths": [str(isolated_env)],
                "terminationReason": term,
                "continuationActive": False,
            },
            env_extra=env_extra,
        )
        assert s_term == {"decision": "stop"}

    # Claude Stop skips subagents (agent_id set) and blocks main agent on dirty hash
    c_sub = _run_hook(
        "claude",
        "Stop",
        {"session_id": "strict-c1", "cwd": str(isolated_env), "agent_id": "sub-1"},
        env_extra=env_extra,
    )
    assert c_sub == {}

    c_main = _run_hook(
        "claude",
        "Stop",
        {"session_id": "strict-c1", "cwd": str(isolated_env)},
        env_extra=env_extra,
    )
    assert c_main["decision"] == "block"

    # Claude ExitPlanMode denies on dirty hash
    c_exit = _run_hook(
        "claude",
        "PreToolUse",
        {"session_id": "strict-c1", "cwd": str(isolated_env), "tool_name": "ExitPlanMode"},
        env_extra=env_extra,
    )
    assert c_exit["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---------------------------------------------------------------------------
# Plan §2.1: unbench is user-gated and fails closed
# ---------------------------------------------------------------------------


def _hook_cfg(tmp_path: Path) -> dict[str, str]:
    cfg_file = tmp_path / "council.json"
    cfg_file.write_text(json.dumps({"storage": {"db_path": str(tmp_path / "ledger.db")}}), encoding="utf-8")
    return {"HIGH_COUNCIL_CONFIG": str(cfg_file)}


def test_claude_next_round_with_unbench_asks_and_without_does_not(isolated_env: Path, tmp_path: Path) -> None:
    env = _hook_cfg(tmp_path)
    base = {"session_id": "c-unb", "cwd": str(isolated_env), "tool_name": "mcp__high-council__council_next_round"}
    asked = _run_hook(
        "claude", "PreToolUse",
        dict(base, tool_use_id="tu-1", tool_input={"review_id": "hc-x", "expected_round": 1, "unbench": ["gemini-carbon"]}),
        env_extra=env,
    )
    assert asked["hookSpecificOutput"]["permissionDecision"] == "ask"
    plain = _run_hook(
        "claude", "PreToolUse",
        dict(base, tool_use_id="tu-2", tool_input={"review_id": "hc-x", "expected_round": 1, "unbench": []}),
        env_extra=env,
    )
    assert "permissionDecision" not in plain.get("hookSpecificOutput", {})


def test_agy_direct_next_round_with_unbench_force_asks(isolated_env: Path, tmp_path: Path) -> None:
    env = _hook_cfg(tmp_path)
    base = {"conversationId": "a-unb", "workspacePaths": [str(isolated_env)]}
    asked = _run_hook(
        "agy", "PreToolUse",
        dict(base, toolCall={"id": "t1", "name": "mcp_high-council_high-council_council_next_round",
                             "args": {"review_id": "hc-x", "unbench": ["claude-fable"]}}),
        env_extra=env,
    )
    assert asked["decision"] == "force_ask"
    plain = _run_hook(
        "agy", "PreToolUse",
        dict(base, toolCall={"id": "t2", "name": "mcp_high-council_high-council_council_next_round",
                             "args": {"review_id": "hc-x"}}),
        env_extra=env,
    )
    assert plain["decision"] == "allow"


@pytest.mark.parametrize("wrapped", [
    {"review_id": "hc-x", "unbench": ["claude-fable"]},
    json.dumps({"review_id": "hc-x", "unbench": ["claude-fable"]}),
])
def test_agy_wrapped_next_round_with_unbench_is_denied_with_recovery_instructions(
    isolated_env: Path, tmp_path: Path, wrapped: object
) -> None:
    out = _run_hook(
        "agy", "PreToolUse",
        {"conversationId": "a-unb", "workspacePaths": [str(isolated_env)],
         "toolCall": {"id": "t3", "name": "call_mcp_tool", "args": {"ToolName": "council_next_round", "Arguments": wrapped}}},
        env_extra=_hook_cfg(tmp_path),
    )
    assert out["decision"] == "deny"
    assert "council_next_round" in out["reason"] and "high-council doctor --unbench" in out["reason"]
