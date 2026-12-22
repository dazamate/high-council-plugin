"""High Council stdio MCP server (8 tools, sticky conversation binding, fail-closed elicitation).

Implements spec.md §5, §6C, §10.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import unquote, urlparse

from mcp.server.mcpserver import AcceptedElicitation, Context, MCPServer
from mcp.shared.exceptions import NoBackChannelError
from pydantic import BaseModel, Field

from high_council.core.config import default_plugin_root, load_config
from high_council.core.ledger import Ledger
from high_council.core.schema import SchemaVersionTooNewError
from high_council.server import code_review
from high_council.server.orchestrator import HighCouncilOrchestrator, OrchestratorError


class ApprovalConfirmation(BaseModel):
    confirm: bool = Field(
        default=False,
        description="Set to true to explicitly approve this High Council action.",
    )


class HighCouncilServerRuntime:
    """Server state holding orchestrator, sticky conversation binding, and correlation logic."""

    def __init__(
        self,
        *,
        orchestrator: HighCouncilOrchestrator | None = None,
        inert: bool | None = None,
    ) -> None:
        self.inert = (
            inert if inert is not None else (os.environ.get("HIGH_COUNCIL_REVIEWER") == "1")
        )
        self.orchestrator = orchestrator or HighCouncilOrchestrator()
        self.bound_conversation_id: str | None = None
        self.bound_workspace_root: str | None = None
        self._startup_swept = False

    def startup_sweep_once(self) -> None:
        if self.inert or self._startup_swept:
            return
        self._startup_swept = True
        try:
            loaded = load_config(workspace_root=None, plugin_root=self.orchestrator.plugin_root)
            with Ledger(self.orchestrator._db_path_override or loaded.db_path, busy_timeout_ms=5000) as ledger:
                self.orchestrator.sweep_reapable_orphans(ledger)
                ledger.prune_old_records(
                    prune_after_days=int(loaded.config["storage"].get("prune_after_days", 30)),
                    transcript_dir=loaded.transcript_dir,
                )
                with ledger.transaction() as c:
                    code_review.ttl_sweep(c)  # plan §3: 14-day snapshot TTL + blob GC
        except Exception:
            pass

    def _extract_meta_tool_use_id(self, ctx: Context | None) -> str | None:
        if ctx is None:
            return None
        try:
            rc = ctx.request_context
            meta = getattr(rc, "meta", None)
            if meta is None:
                return None
            # Handle both dict and pydantic model_extra
            data: dict[str, Any] = {}
            if isinstance(meta, Mapping):
                data = dict(meta)
            else:
                if hasattr(meta, "model_dump"):
                    data = meta.model_dump()
                extra = getattr(meta, "model_extra", None)
                if isinstance(extra, Mapping):
                    data.update(extra)
            for key in ("claudecode/toolUseId", "toolUseId", "toolCallId", "tool_use_id", "toolCall.id"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        except Exception:
            return None
        return None

    async def _resolve_single_mcp_root(self, ctx: Context | None) -> str | None:
        if ctx is None:
            return None
        try:
            caps = getattr(ctx, "client_capabilities", None)
            if not caps or not getattr(caps, "roots", None):
                return None
            roots_res = await ctx.session.list_roots()
            roots = getattr(roots_res, "roots", None) or []
            if len(roots) != 1:
                return None
            uri = str(roots[0].uri)
            parsed = urlparse(uri)
            if parsed.scheme == "file":
                p = unquote(parsed.path)
                if os.path.isdir(p):
                    return os.path.realpath(p)
        except Exception:
            return None
        return None

    async def resolve_call_context(
        self,
        ctx: Context | None,
        hc_token: str | None = None,
    ) -> dict[str, Any]:
        """Resolve authoritative conversation_id, workspace_root, requesting_model, artifact_dir & hook gate."""
        loaded = load_config(workspace_root=None, plugin_root=self.orchestrator.plugin_root)
        db_path = self.orchestrator._db_path_override or loaded.db_path

        hook_row: dict[str, Any] | None = None
        meta_id = self._extract_meta_tool_use_id(ctx)
        lookup_ids = [x for x in (meta_id, hc_token) if isinstance(x, str) and x.strip()]

        if lookup_ids:
            with Ledger(db_path, busy_timeout_ms=5000) as ledger:
                for tid in lookup_ids:
                    row = ledger.consume_tool_call_context(tid)
                    if row is not None:
                        hook_row = row
                        break

        # Sticky conversation & workspace binding on first verified hook correlation
        if hook_row:
            if hook_row.get("conversation_id") and not self.bound_conversation_id:
                self.bound_conversation_id = str(hook_row["conversation_id"])
            if hook_row.get("workspace_root") and not self.bound_workspace_root:
                self.bound_workspace_root = os.path.realpath(str(hook_row["workspace_root"]))

        conversation_id = (
            (str(hook_row["conversation_id"]) if hook_row and hook_row.get("conversation_id") else None)
            or self.bound_conversation_id
            or f"instance:{self.orchestrator.server_instance_id}"
        )

        # Authoritative workspace_root chain (spec.md §5)
        workspace_root: str | None = None
        if hook_row and hook_row.get("workspace_root") and os.path.isdir(str(hook_row["workspace_root"])):
            workspace_root = os.path.realpath(str(hook_row["workspace_root"]))
        elif self.bound_workspace_root and os.path.isdir(self.bound_workspace_root):
            workspace_root = self.bound_workspace_root
        else:
            workspace_root = await self._resolve_single_mcp_root(ctx)
        if not workspace_root:
            workspace_root = os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())

        return {
            "conversation_id": conversation_id,
            "workspace_root": workspace_root,
            "requesting_model": hook_row.get("requesting_model") if hook_row else None,
            "artifact_dir": hook_row.get("artifact_dir") if hook_row else None,
            "harness": hook_row.get("harness") if hook_row else None,
            "hook_prompt_requested": bool(hook_row and int(hook_row.get("hook_prompt_requested") or 0) == 1),
            "permission_mode": hook_row.get("permission_mode") if hook_row else None,
        }

    async def verify_user_approval(
        self,
        ctx: Context | None,
        call_ctx: Mapping[str, Any],
        prompt_message: str,
    ) -> bool:
        """No-double-prompt approval gate with fail-closed MCP Elicitation (spec.md §5)."""
        # 1. Verified non-bypassed PreToolUse hook prompt -> skip redundant Elicitation
        if call_ctx.get("hook_prompt_requested"):
            harness = str(call_ctx.get("harness") or "")
            perm_mode = str(call_ctx.get("permission_mode") or "")
            if harness == "agy" or perm_mode != "bypassPermissions":
                return True

        # 2. Server-side MCP Elicitation (strictly fail-closed on decline/cancel/error!)
        if ctx is not None:
            caps = getattr(ctx, "client_capabilities", None)
            if caps is not None and getattr(caps, "elicitation", None) is not None:
                try:
                    res = await ctx.elicit(prompt_message, ApprovalConfirmation)
                except NoBackChannelError:
                    # Transport cannot deliver server-initiated requests; treat as elicitation
                    # unavailable and fall through to Step 3 advisory fallback (with disclosure).
                    return False
                except Exception as exc:
                    raise OrchestratorError(
                        "USER_APPROVAL_REQUIRED",
                        f"MCP Elicitation failed; refusing state change: {exc}",
                    )
                if isinstance(res, AcceptedElicitation) and bool(res.data.confirm):
                    return True
                raise OrchestratorError(
                    "USER_APPROVAL_REQUIRED",
                    "User declined or cancelled approval; no state was changed.",
                )

        # 3. M1 advisory fallback (strict mode refuses to activate without verified gate)
        return False

    async def approve_unbench(
        self,
        ctx: Context | None,
        call_ctx: Mapping[str, Any],
        review_id: str,
        unbench: Sequence[str] | None,
    ) -> bool:
        """Unbench spends quota on a member that already failed, so it is user-gated and fails
        closed: no verified approval means no unbench (plan §2.1), unlike council_skip."""
        if not unbench:
            return False
        approved = await self.verify_user_approval(
            ctx,
            call_ctx,
            f"Approve unbenching {', '.join(unbench)} on High Council review {review_id}? "
            "Each gets one more attempt, which spends reviewer quota.",
        )
        if not approved:
            raise OrchestratorError(
                "USER_APPROVAL_REQUIRED",
                "Unbench needs verified user approval, and none was available. Ask the user to run "
                f"`high-council doctor --unbench {review_id} <member>`, then call council_next_round "
                "with retry_failed_only=True.",
            )
        return True

    async def call_guarded(self, coro_factory: Any) -> str:
        if self.inert:
            return json.dumps(
                {
                    "ok": False,
                    "error_code": "RECURSION_BLOCKED",
                    "error": "High Council MCP server is inert inside reviewer subprocesses (HIGH_COUNCIL_REVIEWER=1).",
                }
            )
        try:
            self.startup_sweep_once()
            result = await coro_factory()
            return json.dumps(result)
        except OrchestratorError as exc:
            return json.dumps(exc.to_dict())
        except SchemaVersionTooNewError as exc:
            return json.dumps(
                {
                    "ok": False,
                    "error_code": "SCHEMA_VERSION_TOO_NEW",
                    "error": str(exc),
                    "db_version": exc.db_version,
                    "code_version": exc.code_version,
                }
            )
        except Exception as exc:
            return json.dumps(
                {
                    "ok": False,
                    "error_code": "INTERNAL_ERROR",
                    "error": f"Unexpected server error: {exc}",
                }
            )


def create_mcp_server(runtime: HighCouncilServerRuntime | None = None) -> tuple[MCPServer, HighCouncilServerRuntime]:
    rt = runtime or HighCouncilServerRuntime()
    mcp = MCPServer("high-council")

    @mcp.tool(
        name="council_submit_review",
        description=(
            "Submit a spec, plan, feature_design, or fix_design to the High Council for parallel "
            "peer review by all enabled models except the requester. kind='code_review' reviews "
            "project source instead: pass scope={paths?: [workspace-relative paths, default ['.']], "
            "diff_base?: git ref (review only changes against it), focus?: text, max_files?: int, "
            "include_unchanged?: bool} and optionally a brief as content (no plan_path). A review runs "
            "one round by default; pass max_rounds to allow more from the start."
        ),
    )
    async def council_submit_review(
        kind: str,
        plan_path: str | None = None,
        content: str | None = None,
        topic_key: str | None = None,
        context_paths: list[str] | None = None,
        requesting_model: str | None = None,
        context_summary: str | None = None,
        force_new: bool = False,
        wait_seconds: float | None = None,
        scope: dict[str, Any] | None = None,
        max_rounds: int | None = None,
        hc_token: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        async def _run() -> dict[str, Any]:
            cctx = await rt.resolve_call_context(ctx, hc_token)
            eff_model = cctx["requesting_model"] or requesting_model
            return await rt.orchestrator.submit_review(
                conversation_id=cctx["conversation_id"],
                workspace_root=cctx["workspace_root"],
                artifact_dir=cctx["artifact_dir"],
                harness=cctx["harness"],
                kind=kind,
                plan_path=plan_path,
                content=content,
                topic_key=topic_key,
                context_paths=context_paths,
                requesting_model=eff_model,
                context_summary=context_summary,
                force_new=force_new,
                wait_seconds=wait_seconds,
                scope=scope,
                max_rounds=max_rounds,
            )

        return await rt.call_guarded(_run)

    @mcp.tool(
        name="council_next_round",
        description=(
            "Submit revised artifact and owner dispositions for the next review round, or retry "
            "failed/interrupted members with retry_failed_only=True. Timed-out members are retried "
            "only when too few reviewers succeeded, or with include_timeouts=True. unbench=[member] "
            "gives a benched member one more attempt and needs the user's approval. When the review is "
            "out of rounds (MAX_ROUNDS_REACHED), pass extra_rounds=1 to request another round; the "
            "response field extra_rounds_available says how many are left."
        ),
    )
    async def council_next_round(
        review_id: str,
        expected_round: int,
        retry_failed_only: bool = False,
        include_timeouts: bool = False,
        unbench: list[str] | None = None,
        plan_path: str | None = None,
        content: str | None = None,
        context_paths: list[str] | None = None,
        dispositions: list[dict[str, Any]] | None = None,
        change_summary: str | None = None,
        extra_rounds: int = 0,
        wait_seconds: float | None = None,
        hc_token: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        async def _run() -> dict[str, Any]:
            cctx = await rt.resolve_call_context(ctx, hc_token)
            unbench_approved = await rt.approve_unbench(ctx, cctx, review_id, unbench)
            return await rt.orchestrator.next_round(
                conversation_id=cctx["conversation_id"],
                workspace_root=cctx["workspace_root"],
                artifact_dir=cctx["artifact_dir"],
                review_id=review_id,
                expected_round=expected_round,
                retry_failed_only=retry_failed_only,
                include_timeouts=include_timeouts,
                unbench=unbench,
                unbench_approved=unbench_approved,
                plan_path=plan_path,
                content=content,
                context_paths=context_paths,
                dispositions=dispositions,
                change_summary=change_summary,
                extra_rounds=extra_rounds,
                wait_seconds=wait_seconds,
            )

        return await rt.call_guarded(_run)

    @mcp.tool(
        name="council_record_user_decisions",
        description=(
            "Record authoritative human user decisions for open pause-triggering findings "
            "(user_decision, disputed_blocker, or deferred_blocker) when status is AWAITING_USER_INPUT."
        ),
    )
    async def council_record_user_decisions(
        review_id: str,
        decisions: list[dict[str, Any]],
        hc_token: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        async def _run() -> dict[str, Any]:
            cctx = await rt.resolve_call_context(ctx, hc_token)
            approved = await rt.verify_user_approval(
                ctx,
                cctx,
                f"Approve locking {len(decisions)} user decision(s) on High Council review {review_id}?",
            )
            return await rt.orchestrator.record_user_decisions(
                conversation_id=cctx["conversation_id"],
                workspace_root=cctx["workspace_root"],
                review_id=review_id,
                decisions=decisions,
                approval_verified=approved,
            )

        return await rt.call_guarded(_run)

    @mcp.tool(
        name="council_finalize",
        description=(
            "Finalize a CONVERGED, DIMINISHING_RETURNS, or MAX_ROUNDS_REACHED review, locking "
            "finalized_plan_hash after checking the post-review change budget. Optionally record "
            "dispositions for non-blocking info_findings suggestions incorporated or skipped."
        ),
    )
    async def council_finalize(
        review_id: str,
        plan_path: str | None = None,
        content: str | None = None,
        dispositions: list[dict[str, Any]] | None = None,
        hc_token: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        async def _run() -> dict[str, Any]:
            cctx = await rt.resolve_call_context(ctx, hc_token)
            return await rt.orchestrator.finalize_review(
                conversation_id=cctx["conversation_id"],
                workspace_root=cctx["workspace_root"],
                artifact_dir=cctx["artifact_dir"],
                review_id=review_id,
                plan_path=plan_path,
                content=content,
                dispositions=dispositions,
            )

        return await rt.call_guarded(_run)

    @mcp.tool(
        name="council_cancel",
        description="Cancel an active or running High Council review and cleanly terminate any reviewer subprocesses.",
    )
    async def council_cancel(
        review_id: str,
        hc_token: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        async def _run() -> dict[str, Any]:
            cctx = await rt.resolve_call_context(ctx, hc_token)
            return await rt.orchestrator.cancel_review(
                conversation_id=cctx["conversation_id"],
                workspace_root=cctx["workspace_root"],
                review_id=review_id,
            )

        return await rt.call_guarded(_run)

    @mcp.tool(
        name="council_skip",
        description="Explicitly skip High Council review for a review_id, plan_path, or the current conversation (user-gated).",
    )
    async def council_skip(
        reason: str,
        review_id: str | None = None,
        plan_path: str | None = None,
        hc_token: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        async def _run() -> dict[str, Any]:
            cctx = await rt.resolve_call_context(ctx, hc_token)
            target = review_id or plan_path or "current conversation"
            approved = await rt.verify_user_approval(
                ctx,
                cctx,
                f"Approve skipping High Council review for {target}? Reason: {reason}",
            )
            return await rt.orchestrator.skip_review(
                conversation_id=cctx["conversation_id"],
                workspace_root=cctx["workspace_root"],
                artifact_dir=cctx["artifact_dir"],
                reason=reason,
                review_id=review_id,
                plan_path=plan_path,
                approval_verified=approved,
            )

        return await rt.call_guarded(_run)

    @mcp.tool(
        name="council_status",
        description=(
            "Check status of a High Council review (or latest review in this conversation), "
            "optionally waiting up to wait_seconds for RUNNING reviewers to complete."
        ),
    )
    async def council_status(
        review_id: str | None = None,
        wait_seconds: float | None = None,
        hc_token: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        async def _run() -> dict[str, Any]:
            cctx = await rt.resolve_call_context(ctx, hc_token)
            return await rt.orchestrator.get_status(
                conversation_id=cctx["conversation_id"],
                workspace_root=cctx["workspace_root"],
                review_id=review_id,
                wait_seconds=wait_seconds,
            )

        return await rt.call_guarded(_run)

    @mcp.tool(
        name="council_roster",
        description="List configured High Council members, effort mappings, canary status, and self-exclusion settings.",
    )
    async def council_roster(
        hc_token: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        async def _run() -> dict[str, Any]:
            cctx = await rt.resolve_call_context(ctx, hc_token)
            return await rt.orchestrator.get_roster(workspace_root=cctx["workspace_root"])

        return await rt.call_guarded(_run)

    return mcp, rt


async def _serve(mcp: MCPServer, rt: HighCouncilServerRuntime) -> None:
    """Serve stdio until EOF or SIGTERM/SIGHUP/SIGINT, then shut down on the SAME event loop.

    Running shutdown on the loop that owns the round tasks is what lets cancellation reach
    them: each round kills its reviewer groups and records INTERRUPTED before the process exits.
    (Reviewers die with this process regardless, via the supervisor lifeline.)
    """
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError, ValueError, OSError):
            pass

    server_task = asyncio.create_task(mcp.run_stdio_async())
    stop_task = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({server_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (server_task, stop_task):
            if not t.done():
                t.cancel()
        # Reviewers first: the harness may follow SIGTERM with SIGKILL within seconds.
        if not rt.inert:
            try:
                await rt.orchestrator.shutdown()
            except Exception:
                pass
        await asyncio.wait({server_task, stop_task}, timeout=1.0)
        failed = server_task.done() and not server_task.cancelled() and server_task.exception() is not None
        if stop.is_set() or failed:
            # stdin is read by a worker thread that cannot be cancelled, and asyncio.run() would
            # wait for it at teardown. Reviewers are already dead and the ledger is consistent.
            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.flush()
                except Exception:
                    pass
            # A failed stdio task (not EOF) exits non-zero instead of hanging on the reader thread.
            os._exit(1 if failed and not stop.is_set() else 0)


def main() -> None:
    mcp, rt = create_mcp_server()
    if not rt.inert:
        rt.startup_sweep_once()
    try:
        asyncio.run(_serve(mcp, rt))
    except KeyboardInterrupt:
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
