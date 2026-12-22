"""Tests for HighCouncilServerRuntime (inert mode, sticky binding, fail-closed elicitation, anti-spoofing)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from mcp.shared.exceptions import NoBackChannelError

from high_council.core.ledger import Ledger
from high_council.server.mcp_server import (
    ApprovalConfirmation,
    HighCouncilServerRuntime,
    create_mcp_server,
)
from high_council.server.orchestrator import HighCouncilOrchestrator, OrchestratorError
from high_council.server.providers.fake import FakeProvider


def _setup_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, inert: bool = False
) -> tuple[HighCouncilServerRuntime, Path]:
    db_path = tmp_path / "ledger.db"
    cfg_file = tmp_path / "council.json"
    cfg_file.write_text(
        json.dumps(
            {
                "members": [
                    {"id": "gemini-carbon", "backend": "fake"},
                    {"id": "claude-fable", "backend": "fake", "enabled": True}, {"id": "claude-opus", "enabled": False},
                ],
                "storage": {
                    "db_path": str(db_path),
                    "transcript_dir": str(tmp_path / "transcripts"),
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(cfg_file))
    orch = HighCouncilOrchestrator(providers={"fake": FakeProvider()}, db_path_override=str(db_path))
    return HighCouncilServerRuntime(orchestrator=orch, inert=inert), db_path


async def test_inert_mode_blocks_all_calls_without_touching_db(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, db_path = _setup_runtime(tmp_path, monkeypatch, inert=True)
    res = json.loads(await rt.call_guarded(lambda: None))
    assert res["ok"] is False
    assert res["error_code"] == "RECURSION_BLOCKED"
    assert not db_path.exists()


async def test_anti_spoofing_tool_schemas_forbid_internal_metadata_args() -> None:
    mcp, _rt = create_mcp_server()
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert len(names) == 8
    forbidden = {"_workspace_root", "_conversation_id", "_requesting_model", "_artifact_dir"}
    for t in tools:
        schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}
        props = set(schema.get("properties", {}).keys())
        assert not (props & forbidden), f"Tool {t.name} exposes spoofable args: {props & forbidden}"
        assert "hc_token" in props
        if t.name == "council_finalize":
            assert "dispositions" in props


async def test_sticky_conversation_binding_and_single_use_token(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, db_path = _setup_runtime(tmp_path, monkeypatch)
    with Ledger(str(db_path)) as ledger:
        ledger.put_tool_call_context(
            "nonce-1",
            conversation_id="conv-real-1",
            workspace_root=str(isolated_env),
            requesting_model="claude-fable-5-2",
            harness="claude",
            hook_prompt_requested=True,
            permission_mode="default",
        )

    c1 = await rt.resolve_call_context(None, "nonce-1")
    assert c1["conversation_id"] == "conv-real-1"
    assert c1["requesting_model"] == "claude-fable-5-2"
    assert c1["hook_prompt_requested"] is True

    # Reusing same token fails to re-consume, AND sticky binding keeps conv-real-1 instead of instance:*
    c2 = await rt.resolve_call_context(None, "nonce-1")
    assert c2["conversation_id"] == "conv-real-1"
    assert c2["hook_prompt_requested"] is False


async def test_no_double_prompt_and_fail_closed_elicitation(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, _db_path = _setup_runtime(tmp_path, monkeypatch)

    elicit_called = {"n": 0}

    class FakeCtx:
        def __init__(self, result):
            self.client_capabilities = SimpleNamespace(elicitation=object())
            self._result = result

        async def elicit(self, message, schema):
            elicit_called["n"] += 1
            return self._result

    # 1. Hook prompt already ran (non-bypassed) -> skips Elicitation (no double prompt!)
    ctx_ok = FakeCtx(AcceptedElicitation(data=ApprovalConfirmation(confirm=True)))
    approved = await rt.verify_user_approval(
        ctx_ok,
        {"hook_prompt_requested": True, "harness": "agy", "permission_mode": None},
        "Confirm?",
    )
    assert approved is True
    assert elicit_called["n"] == 0

    # 2. Under bypassPermissions without verified hook -> falls back to Elicitation
    approved2 = await rt.verify_user_approval(
        ctx_ok,
        {"hook_prompt_requested": True, "harness": "claude", "permission_mode": "bypassPermissions"},
        "Confirm?",
    )
    assert approved2 is True
    assert elicit_called["n"] == 1

    # 3. Decline/Cancel -> FAIL CLOSED (USER_APPROVAL_REQUIRED)
    for bad_res in (DeclinedElicitation(), CancelledElicitation(), AcceptedElicitation(data=ApprovalConfirmation(confirm=False))):
        with pytest.raises(OrchestratorError) as ei:
            await rt.verify_user_approval(
                FakeCtx(bad_res),
                {"hook_prompt_requested": False},
                "Confirm?",
            )
        assert ei.value.code == "USER_APPROVAL_REQUIRED"

    # 4. NoBackChannelError -> elicitation unavailable on transport -> advisory fallback (False, with disclosure)
    class NoBackChannelCtx:
        client_capabilities = SimpleNamespace(elicitation=object())

        async def elicit(self, message, schema):
            raise NoBackChannelError("elicitation/create")

    approved_nbc = await rt.verify_user_approval(
        NoBackChannelCtx(),
        {"hook_prompt_requested": False},
        "Confirm?",
    )
    assert approved_nbc is False


async def test_unbench_fails_closed_without_verified_approval(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, _db_path = _setup_runtime(tmp_path, monkeypatch)
    assert await rt.approve_unbench(None, {"hook_prompt_requested": False}, "hc-1", []) is False
    with pytest.raises(OrchestratorError) as ei:
        await rt.approve_unbench(None, {"hook_prompt_requested": False}, "hc-1", ["claude-fable"])
    assert ei.value.code == "USER_APPROVAL_REQUIRED"
    assert "high-council doctor --unbench hc-1" in ei.value.message
    assert await rt.approve_unbench(None, {"hook_prompt_requested": True, "harness": "agy"}, "hc-1", ["claude-fable"]) is True

    mcp, _rt = create_mcp_server()
    tools = {t.name: t for t in await mcp.list_tools()}
    schema = getattr(tools["council_next_round"], "input_schema", None) or tools["council_next_round"].inputSchema
    assert {"unbench", "include_timeouts"} <= set(schema["properties"])


async def test_submit_review_tool_accepts_a_code_review_scope() -> None:
    mcp, _rt = create_mcp_server()
    tools = {t.name: t for t in await mcp.list_tools()}
    tool = tools["council_submit_review"]
    schema = getattr(tool, "input_schema", None) or tool.inputSchema
    assert "scope" in schema["properties"]
    assert "code_review" in (getattr(tool, "description", "") or "")
