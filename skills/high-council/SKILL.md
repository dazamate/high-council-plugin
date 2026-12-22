---
name: high-council
description: Run multi-model peer review on specs, implementation plans, feature designs, fix designs, or project source code (code_review) via the High Council MCP tools until convergence.
---

# High Council Peer Review Runbook

Use the High Council MCP tools whenever you finish drafting a specification (`spec`), implementation plan (`plan`), non-trivial feature design (`feature_design`), or complex bug-fix design (`fix_design`).

## Standard Workflow

1. **Submit for review:** Call `council_submit_review` with `kind` and either `plan_path` (for a file on disk) OR inline `content` (plus optional `topic_key` and read-only `context_paths`).
2. **Handle async polling:** If the response returns `status: "RUNNING"` (`recommended_action: "POLL_STATUS"`), call `council_status(review_id=..., wait_seconds=120)` until the round finishes.
3. **Triage findings:**
   - **Blocking (`critical` / `high`):** Fix objective bugs/gaps/contradictions in the artifact and record `dispositions` (`accepted`, `rejected` with reason, or `deferred` with reason).
   - **Advisory (`medium` / `low` `info_findings`):** Review suggested improvements and enhancements; incorporate high-value suggestions without triggering unnecessary extra rounds, and include `dispositions` (`accepted`, or `rejected`/`deferred` with a brief reason) on `council_next_round` or `council_finalize` so the final impact scorecard accurately tracks incorporated vs. skipped improvements.
4. **Re-submit or retry:**
   - If `recommended_action` is `TRIAGE_AND_REVISE`: update the artifact and call `council_next_round(review_id=..., expected_round=<current_round>, dispositions=..., change_summary=...)`.
   - If `recommended_action` is `RETRY_FAILED_MEMBERS` or `RETRY_AFTER`: wait any `retry_after_seconds` and call `council_next_round(review_id=..., expected_round=<current_round>, retry_failed_only=True)`.
   - If `recommended_action` is `ASK_USER` (`status: "AWAITING_USER_INPUT"`): ask the user for decisions on every pause-triggering finding, then call `council_record_user_decisions(review_id=..., decisions=...)`.
   - **Rounds:** a review runs one round by default, so open blockers normally end it as `MAX_ROUNDS_REACHED`. Fix them, then finalize. Request another round only when the user asks for one, or when the fixes for `critical`/`high` findings are large enough to need checking: call `council_next_round(..., extra_rounds=1)`. `extra_rounds_available` in the response says how many are left. To allow several rounds from the start, pass `max_rounds` to `council_submit_review`.
5. **Finalize & present scorecard:** Once `CONVERGED`, `DIMINISHING_RETURNS`, or `MAX_ROUNDS_REACHED` is reached (or `recommended_action: "FINALIZE"`), call `council_finalize(review_id=..., dispositions=...)` (passing updated inline `content` if an inline artifact was edited) to lock `finalized_plan_hash`. Present the `summary_markdown` impact scorecard from the **`FINALIZED`** response to the user (never from preliminary pre-finalize responses), and always surface any `*_requires_user_disclosure` flags honestly.

## Project Code Review (`kind: "code_review"`)

Use it when the user asks for a review of existing code, for example "run a High Council code review of src/ focusing on security".

1. **Submit:** `council_submit_review(kind="code_review", scope={"paths": ["src"], "focus": "security"}, content=<optional brief>)`. Never pass `plan_path` or `context_paths`.
   - `scope.paths`: workspace-relative paths (default `["."]`). Pathspec magic (`:`), absolute paths and `..` escapes are rejected.
   - `scope.diff_base`: a git ref such as `"main"` or `"HEAD~3"`. The review then covers only files changed against it, plus untracked files. Add `include_unchanged: true` to fill the manifest with unchanged files too.
   - `scope.max_files`: caps the manifest (clamped to the configured maximum).
2. **What reviewers get:** a ranked manifest of text files, inlined with line numbers up to `code_review.max_bytes_per_member` (default 100 KiB). Files that do not fit, plus lockfiles and minified bundles, are listed rather than inlined; binaries and secret files are excluded. Paths are literal, so globs such as `src/*.py` are rejected. A `GIT_TIMEOUT` error is retryable: retry, or narrow `scope.paths`. Reviewers can still read other workspace files with their read-only tools.
3. **Triage:** fix the code, then call `council_next_round(review_id=..., expected_round=..., dispositions=..., change_summary=...)` with no `content`: the server re-walks the stored scope and sends each reviewer the diffs since the last round. Each reviewer also gets ±40-line windows around every open finding.
4. **Finalize:** `council_finalize(review_id=...)` with no `content`. Changed lines are counted over source diffs. A changed file outside the manifest charges its whole size and is listed in `unreviewed_changed_files` (lockfiles and minified bundles are listed but charge nothing): tell the user about these files.
5. **Disclose:** report every entry in the response's `code_review.disclosures`, such as `manifest_truncated`, `scope_truncated`, `ranking_degraded`, `change_unknown`, `files_changed_during_review`, `snapshot_expired` and `out_of_scope`.

Code reviews never trigger the plan gate or plan nudges. Findings must cite `workspace_code` evidence; plan-quote evidence is rejected.
