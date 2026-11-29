#!/usr/bin/env python3
"""Unified stdlib-only (>=3.9) lifecycle hook engine for Antigravity and Claude Code.

CRITICAL BOOTSTRAP ORDER (spec.md §3 — Python 3.8+-valid top-level syntax):
1. Import ONLY `os` and `sys` at module top level + zero-import `_noop_json(argv)`.
2. Immediately emit `_noop_json(sys.argv)` and exit 0 when HIGH_COUNCIL_REVIEWER == "1".
3. Check sys.version_info < (3, 9) -> emit `_noop_json(sys.argv)` + stderr warning, exit 0.
4. Enter top-level fail-open `try:` wrapping ALL remaining imports and `main()`,
   logging tracebacks to ~/.config/high-council/hook-errors.log (0600) and emitting
   event-aware valid `_noop_json(sys.argv)` on any error.
"""
import os
import sys


def _parse_flag(argv, flag):
    for i in range(1, len(argv)):
        arg = argv[i]
        if arg == flag and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return ""


def _noop_json(argv):
    harness = _parse_flag(argv, "--harness").lower()
    event = _parse_flag(argv, "--event")
    if harness == "agy":
        if event == "PreToolUse":
            return '{"decision": "allow"}'
        if event == "Stop":
            return '{"decision": "stop"}'
    return "{}"


def _log_hook_error(message):
    try:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = os.path.join(os.path.expanduser(xdg), "high-council") if xdg else os.path.expanduser("~/.config/high-council")
        os.makedirs(base, mode=0o700, exist_ok=True)
        log_path = os.path.join(base, "hook-errors.log")
        fd = os.open(log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            os.write(fd, (message + "\n").encode("utf-8", errors="replace"))
        finally:
            os.close(fd)
    except Exception:
        pass


def _run_guarded(argv):
    if os.environ.get("HIGH_COUNCIL_REVIEWER") == "1":
        sys.stdout.write(_noop_json(argv) + "\n")
        return 0

    if sys.version_info < (3, 9):
        sys.stderr.write("high-council hook requires Python >= 3.9; failing open.\n")
        sys.stdout.write(_noop_json(argv) + "\n")
        return 0

    try:
        import hashlib
        import json
        import secrets
        import time
        import traceback
        from pathlib import Path

        src_dir = str(Path(__file__).resolve().parent.parent)
        if src_dir not in sys.path:
            sys.path.insert(0, src_dir)

        from high_council.core.config import load_config
        from high_council.core.identity import (
            extract_model_from_agy_transcript,
            extract_model_from_claude_transcript,
            is_unresolved_model,
        )
        from high_council.core.intent import classify_turn_intent
        from high_council.core.ledger import Ledger
        from high_council.core.pathmatch import (
            classify_plan_path,
            is_high_risk_path,
            is_valid_artifact_dir,
        )
        from high_council.core.schema import SchemaVersionTooNewError

        GATED_TOOLS = frozenset({"council_skip", "council_record_user_decisions"})
        UNBENCH_DENY_REASON = (
            "High Council: unbench needs explicit user approval, which cannot be verified through "
            "call_mcp_tool. Call council_next_round directly (not via call_mcp_tool) so the approval "
            "prompt applies, or ask the user to run `high-council doctor --unbench <review_id> <member>`."
        )

        def requests_unbench(target_tool, tool_args):
            """council_next_round with a non-empty unbench list is user-gated (plan §2.1)."""
            if target_tool != "council_next_round":
                return False
            if isinstance(tool_args, str):
                try:
                    tool_args = json.loads(tool_args)
                except ValueError:
                    # Unparseable wrapped arguments: treat as gated, never as a free pass.
                    return "unbench" in tool_args
            if not isinstance(tool_args, dict):
                return False
            return bool(tool_args.get("unbench"))
        ALLOWED_STOP = frozenset(
            {
                "CONVERGED",
                "DIMINISHING_RETURNS",
                "MAX_ROUNDS_REACHED",
                "FINALIZED",
                "SKIPPED",
                "AWAITING_USER_INPUT",
            }
        )
        ALLOWED_EXIT_PLAN = frozenset(
            {
                "CONVERGED",
                "DIMINISHING_RETURNS",
                "MAX_ROUNDS_REACHED",
                "FINALIZED",
                "SKIPPED",
            }
        )

        def sha256_file(path_str):
            h = hashlib.sha256()
            with open(path_str, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
            return h.hexdigest()

        def short_tool_name(raw_name):
            if not raw_name:
                return ""
            for prefix in ("council_",):
                # Use rfind so prefixed names like
                # "mcp_high-council_high-council_council_record_user_decisions"
                # resolve to "council_record_user_decisions" instead of matching
                # the "council_" substring inside "high-council_".
                idx = raw_name.rfind(prefix)
                if idx >= 0:
                    return raw_name[idx:]
            return raw_name

        def check_tracked_plans_clean(ledger, conv_id, allowed_statuses):
            """Live on-disk SHA-256 re-hash check of every tracked plan in conversation_plans."""
            plans = ledger.list_conversation_plans(conv_id)
            unclean = []
            for p in plans:
                plan_path = p.get("plan_path")
                ckey = p.get("canonical_plan_key")
                if not plan_path or not os.path.isfile(plan_path):
                    continue
                try:
                    live_hash = sha256_file(plan_path)
                except OSError:
                    continue

                # Check conversation_skips first (exact plan_hash match or conversation-wide '*')
                skip = ledger.get_conversation_skip(conv_id, ckey)
                if skip is not None:
                    if skip.get("canonical_plan_key") == "*" or skip.get("plan_hash") == live_hash:
                        continue

                rev = ledger.get_latest_review_for_key(conv_id, ckey)
                if rev is None:
                    unclean.append((plan_path, "no review submitted"))
                    continue

                st = str(rev["status"])
                if st not in allowed_statuses:
                    unclean.append((plan_path, "status is %s" % st))
                    continue

                expected_hash = (
                    str(rev["finalized_plan_hash"])
                    if st == "FINALIZED" and rev.get("finalized_plan_hash")
                    else str(rev["plan_hash"])
                )
                if live_hash != expected_hash:
                    unclean.append((plan_path, "plan modified on disk since review (hash mismatch)"))
            return unclean

        def handle_agy(event, payload):
            conv_id = str(payload.get("conversationId") or "").strip()
            root_conv_id = str(payload.get("rootConversationId") or conv_id).strip() or None
            ws_paths = payload.get("workspacePaths") or []
            ws_raw = (ws_paths[0] if isinstance(ws_paths, list) and ws_paths else None) or payload.get("cwd") or os.getcwd()
            ws_real = os.path.realpath(str(ws_raw))
            loaded = load_config(workspace_root=ws_real)
            cfg = loaded.config
            mode = str((cfg.get("interception") or {}).get("enforcement_mode") or "advisory")
            art_dir = is_valid_artifact_dir(payload.get("artifactDirectoryPath"), ws_real)

            model_raw = payload.get("modelName")
            if is_unresolved_model(model_raw):
                model_raw = extract_model_from_agy_transcript(payload.get("transcriptPath"))

            if event == "PreToolUse":
                tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
                raw_name = str(tc.get("name") or "")
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                is_wrapper = raw_name == "call_mcp_tool"
                if is_wrapper:
                    inner = str(args.get("ToolName") or "")
                    if not inner.startswith("council_"):
                        return {"decision": "allow"}
                    target_tool = inner
                else:
                    target_tool = short_tool_name(raw_name)
                    if not target_tool.startswith("council_"):
                        return {"decision": "allow"}

                wrapped_args = args.get("Arguments") if is_wrapper else args
                unbench = requests_unbench(target_tool, wrapped_args)
                if is_wrapper and unbench:
                    # The wrapper cannot carry the hook's approval to the server, so asking would
                    # be prompt-then-refuse. Deny with the two paths that do work.
                    return {"decision": "deny", "reason": UNBENCH_DENY_REASON}
                is_gated = target_tool in GATED_TOOLS or unbench
                tc_id = str(tc.get("id") or "").strip()
                overwrite = None
                if is_wrapper:
                    # Lazy `call_mcp_tool` wrapper: its argument shape is not ours to rewrite, so no
                    # token is injected and the server falls back to its own workspace resolution.
                    key_id = tc_id or secrets.token_urlsafe(24)
                else:
                    # Antigravity never forwards `toolCall.id` to the MCP server: the `tools/call`
                    # `_meta` carries only conversation/artifact ids and a progress token (probed on
                    # agy 1.5.19). A row keyed on that id can never be consumed, so always key on a
                    # single-use nonce and inject it via `overwrite`, which is merged into the args.
                    key_id = secrets.token_urlsafe(24)
                    overwrite = {"hc_token": key_id}

                with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                    if conv_id:
                        ledger.upsert_conversation(
                            conv_id,
                            root_conversation_id=root_conv_id,
                            harness="agy",
                            workspace_root=ws_real,
                            active_model=model_raw,
                        )
                    ledger.put_tool_call_context(
                        key_id,
                        conversation_id=conv_id or None,
                        root_conversation_id=root_conv_id,
                        harness="agy",
                        workspace_root=ws_real,
                        requesting_model=model_raw,
                        artifact_dir=art_dir,
                        hook_prompt_requested=is_gated,
                    )

                out = {
                    "decision": "force_ask" if is_gated else "allow",
                }
                if is_gated:
                    out["reason"] = "High Council requires explicit user approval for %s." % target_tool
                if overwrite:
                    out["overwrite"] = overwrite
                return out

            if event == "PostToolUse":
                if payload.get("error"):
                    return {}
                tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
                args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                target_path = args.get("Path") or args.get("path") or args.get("TargetFile")
                if not isinstance(target_path, str) or not target_path.strip() or not conv_id:
                    return {}

                full_path = (
                    os.path.realpath(target_path)
                    if os.path.isabs(target_path)
                    else os.path.realpath(os.path.join(ws_real, target_path))
                )
                with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                    interception = cfg.get("interception") or {}
                    threshold = interception.get("blast_radius_file_threshold")
                    prompt_id = str(payload.get("promptId") or payload.get("lastUserInput") or "turn")[:64]
                    if threshold is not None:
                        ledger.record_conversation_edit(conv_id, prompt_id, full_path, workspace_root=ws_real)

                    if interception.get("gate_explicit_plans", True) and classify_plan_path(
                        full_path, ws_real, art_dir, cfg
                    ) and os.path.isfile(full_path):
                        live_hash = sha256_file(full_path)
                        epoch = ledger.upsert_conversation_plan(
                            conv_id,
                            full_path,
                            full_path,
                            live_hash,
                            workspace_root=ws_real,
                            harness="agy",
                        )
                        rev = ledger.get_latest_review_for_key(conv_id, full_path)
                        already_clean = rev is not None and (
                            str(rev.get("finalized_plan_hash") or rev["plan_hash"]) == live_hash
                        )
                        if not already_clean and mode == "advisory":
                            if ledger.record_nudge_once(conv_id, full_path, epoch, "advisory"):
                                nudge = (
                                    "High Council advisory: Plan artifact `%s` was updated. "
                                    "Consider running `council_submit_review` (or `council_next_round`) before implementation."
                                    % os.path.basename(full_path)
                                )
                                ledger.upsert_conversation_plan(
                                    conv_id,
                                    full_path,
                                    full_path,
                                    live_hash,
                                    workspace_root=ws_real,
                                    harness="agy",
                                    pending_nudge=nudge,
                                )
                return {}

            if event == "PostInvocation":
                if not conv_id:
                    return {}
                steps = []
                with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                    notices = ledger.consume_pending_plan_notices(conv_id)
                    for n in notices:
                        if n.get("pending_nudge"):
                            steps.append({"systemMessage": {"systemMessage": str(n["pending_nudge"])}})
                        if n.get("pending_user_markdown"):
                            steps.append(
                                {
                                    "systemMessage": {
                                        "systemMessage": "",
                                        "metadata": {"user_markdown": str(n["pending_user_markdown"])},
                                    }
                                }
                            )
                return {"injectSteps": steps} if steps else {}

            if event == "Stop":
                if mode != "strict" or not conv_id:
                    return {"decision": "stop"}
                # NEVER force-continue on USER_CANCELED, ERROR, MAX_INVOCATIONS, etc.
                if payload.get("terminationReason") != "NO_TOOL_CALL" or bool(payload.get("continuationActive")):
                    return {"decision": "stop"}
                with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                    unclean = check_tracked_plans_clean(ledger, conv_id, ALLOWED_STOP)
                if unclean:
                    summary = "; ".join("%s (%s)" % (os.path.basename(p), r) for p, r in unclean)
                    return {
                        "decision": "continue",
                        "reason": "High Council strict mode: tracked plan(s) need review or skip before stopping: %s" % summary,
                    }
                return {"decision": "stop"}

            return {}

        def handle_claude(event, payload):
            conv_id = str(payload.get("session_id") or "").strip()
            ws_raw = os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd()
            ws_real = os.path.realpath(str(ws_raw))
            loaded = load_config(workspace_root=ws_real)
            cfg = loaded.config
            interception = cfg.get("interception") or {}
            mode = str(interception.get("enforcement_mode") or "advisory")
            perm_mode = payload.get("permission_mode")
            transcript_path = payload.get("transcript_path")

            def resolve_claude_model(ledger):
                m = extract_model_from_claude_transcript(transcript_path)
                if m:
                    return m
                if conv_id:
                    row = ledger.get_conversation(conv_id)
                    if row and row.get("active_model") and not is_unresolved_model(row["active_model"]):
                        return str(row["active_model"])
                return None

            if event == "PreToolUse":
                tool_name = str(payload.get("tool_name") or "")
                tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}

                # 1. ExitPlanMode gate (M3 strict mode)
                if tool_name == "ExitPlanMode":
                    if mode != "strict" or not conv_id:
                        return {}
                    if perm_mode == "bypassPermissions":
                        return {}  # strict refuses activation without verified approval gate
                    with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                        unclean = check_tracked_plans_clean(ledger, conv_id, ALLOWED_EXIT_PLAN)
                    if unclean:
                        summary = "; ".join("%s (%s)" % (os.path.basename(p), r) for p, r in unclean)
                        return {
                            "hookSpecificOutput": {
                                "hookEventName": "PreToolUse",
                                "permissionDecision": "deny",
                                "permissionDecisionReason": "High Council strict gate: %s" % summary,
                            }
                        }
                    return {}

                # 2. Tier 3 blast-radius edit guard (opt-in when blast_radius_file_threshold is non-null)
                if tool_name in ("Write", "Edit", "MultiEdit"):
                    threshold = interception.get("blast_radius_file_threshold")
                    fpath = tool_input.get("file_path")
                    if threshold is None or not isinstance(fpath, str) or not conv_id:
                        return {}
                    full_p = os.path.realpath(fpath if os.path.isabs(fpath) else os.path.join(ws_real, fpath))
                    if classify_plan_path(full_p, ws_real, None, cfg):
                        return {}
                    prompt_id = str(payload.get("prompt_id") or "turn")
                    with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                        cnt = ledger.record_conversation_edit(conv_id, prompt_id, full_p, workspace_root=ws_real)
                        high_risk = is_high_risk_path(full_p, ws_real, cfg)
                        if cnt >= int(threshold) or high_risk:
                            # Skip if conversation already has a clean review or skip
                            skip = ledger.get_conversation_skip(conv_id, "*")
                            rev = ledger.get_latest_review_for_conversation(conv_id)
                            has_review = (skip is not None) or (rev is not None and rev["status"] in ALLOWED_STOP)
                            if not has_review and ledger.record_nudge_once(conv_id, "blast:" + prompt_id, 0, mode):
                                if mode == "strict":
                                    return {
                                        "hookSpecificOutput": {
                                            "hookEventName": "PreToolUse",
                                            "permissionDecision": "deny",
                                            "permissionDecisionReason": (
                                                "High Council Tier 3 guard: high-risk or multi-file edit (%d files). "
                                                "Submit a feature_design/fix_design review or council_skip first." % cnt
                                            ),
                                        }
                                    }
                                return {
                                    "hookSpecificOutput": {
                                        "hookEventName": "PreToolUse",
                                        "additionalContext": (
                                            "High Council advisory (Tier 3): %d files touched or high-risk path edited. "
                                            "Consider running council_submit_review for your design." % cnt
                                        ),
                                    }
                                }
                    return {}

                # 3. Consolidated council_* PreToolUse hook
                target_tool = short_tool_name(tool_name)
                if not target_tool.startswith("council_"):
                    return {}
                is_gated = target_tool in GATED_TOOLS or requests_unbench(target_tool, tool_input)
                tu_id = str(payload.get("tool_use_id") or "").strip()
                updated_input = None
                if tu_id:
                    key_id = tu_id
                else:
                    key_id = secrets.token_urlsafe(24)
                    updated_input = dict(tool_input)
                    updated_input["hc_token"] = key_id

                with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                    active_model = resolve_claude_model(ledger)
                    if conv_id:
                        ledger.upsert_conversation(
                            conv_id,
                            harness="claude",
                            workspace_root=ws_real,
                            active_model=active_model,
                        )
                    ledger.put_tool_call_context(
                        key_id,
                        conversation_id=conv_id or None,
                        harness="claude",
                        workspace_root=ws_real,
                        requesting_model=active_model,
                        hook_prompt_requested=is_gated,
                        permission_mode=str(perm_mode) if perm_mode else None,
                    )

                hso = {"hookEventName": "PreToolUse"}
                if is_gated:
                    hso["permissionDecision"] = "ask"
                    hso["permissionDecisionReason"] = (
                        "High Council requires explicit user approval for %s." % target_tool
                    )
                if updated_input is not None:
                    hso["updatedInput"] = updated_input
                return {"hookSpecificOutput": hso} if len(hso) > 1 else {}

            if event == "PostToolUse":
                tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
                fpath = tool_input.get("file_path")
                if not isinstance(fpath, str) or not fpath.strip() or not conv_id:
                    return {}
                full_p = os.path.realpath(fpath if os.path.isabs(fpath) else os.path.join(ws_real, fpath))
                if not (interception.get("gate_explicit_plans", True) and classify_plan_path(full_p, ws_real, None, cfg) and os.path.isfile(full_p)):
                    return {}
                live_hash = sha256_file(full_p)
                with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                    epoch = ledger.upsert_conversation_plan(
                        conv_id,
                        full_p,
                        full_p,
                        live_hash,
                        workspace_root=ws_real,
                        harness="claude",
                    )
                    rev = ledger.get_latest_review_for_key(conv_id, full_p)
                    already_clean = rev is not None and (
                        str(rev.get("finalized_plan_hash") or rev["plan_hash"]) == live_hash
                    )
                    if not already_clean and mode == "advisory":
                        if ledger.record_nudge_once(conv_id, full_p, epoch, "advisory"):
                            return {
                                "hookSpecificOutput": {
                                    "hookEventName": "PostToolUse",
                                    "additionalContext": (
                                        "High Council advisory: Plan artifact `%s` was updated. "
                                        "Consider running `council_submit_review` (or `council_next_round`) before implementation."
                                        % os.path.basename(full_p)
                                    ),
                                }
                            }
                return {}

            if event == "FileChanged":
                fpath = payload.get("file_path") or payload.get("path")
                if isinstance(fpath, str) and fpath.strip() and conv_id and interception.get("blast_radius_file_threshold") is not None:
                    full_p = os.path.realpath(fpath if os.path.isabs(fpath) else os.path.join(ws_real, fpath))
                    prompt_id = str(payload.get("prompt_id") or "turn")
                    with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                        ledger.record_conversation_edit(conv_id, prompt_id, full_p, workspace_root=ws_real)
                return {}

            if event == "UserPromptSubmit":
                if not interception.get("turn_intent_injection", False) or not conv_id:
                    return {}
                prompt_text = payload.get("prompt") or ""
                res = classify_turn_intent(prompt_text)
                if res["is_design_intent"]:
                    prompt_id = str(payload.get("prompt_id") or hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()[:16])
                    with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                        if ledger.record_nudge_once(conv_id, "intent:" + prompt_id, 0, "tier2"):
                            return {
                                "hookSpecificOutput": {
                                    "hookEventName": "UserPromptSubmit",
                                    "additionalContext": (
                                        "High Council advisory (Tier 2): Detected %s intent. "
                                        "Consider running `council_submit_review(kind='%s', ...)` before implementing."
                                        % (res["kind"], res["kind"])
                                    ),
                                }
                            }
                return {}

            if event == "Stop":
                # Skip subagent turns immediately!
                if payload.get("agent_id"):
                    return {}
                if not conv_id:
                    return {}
                with Ledger(loaded.db_path, busy_timeout_ms=1000) as ledger:
                    unclean = check_tracked_plans_clean(ledger, conv_id, ALLOWED_STOP)
                if not unclean:
                    return {}
                summary = "; ".join("%s (%s)" % (os.path.basename(p), r) for p, r in unclean)
                if mode == "strict":
                    if bool(payload.get("stop_hook_active")) or perm_mode == "bypassPermissions":
                        return {}
                    return {
                        "decision": "block",
                        "reason": "High Council strict mode: tracked plan(s) need review or skip before stopping: %s" % summary,
                    }
                return {
                    "systemMessage": "High Council advisory notice: unreviewed plan artifact(s): %s" % summary,
                }

            return {}

        harness = _parse_flag(argv, "--harness").lower()
        event = _parse_flag(argv, "--event")
        raw_stdin = sys.stdin.read().strip()
        payload = json.loads(raw_stdin) if raw_stdin else {}
        if not isinstance(payload, dict):
            payload = {}

        if harness == "agy":
            result = handle_agy(event, payload)
        elif harness == "claude":
            result = handle_claude(event, payload)
        else:
            result = {}

        sys.stdout.write(json.dumps(result) + "\n")
        return 0
    except Exception:
        import traceback
        _log_hook_error(traceback.format_exc())
        sys.stdout.write(_noop_json(argv) + "\n")
        return 0


if __name__ == "__main__":
    raise SystemExit(_run_guarded(sys.argv))
