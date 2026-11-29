---
trigger: always_on
---
# High Council Peer Review Policy

When you author or substantially revise an engineering specification, implementation plan, architecture design, or non-trivial feature/fix design, submit it for multi-model peer review using the `council_submit_review` MCP tool before starting broad implementation.

- Do not force target repositories to create `spec.md` or `plan.md`; pass the existing plan file path via `plan_path` or pass inline `content`.
- Follow the `recommended_action` returned by High Council (`POLL_STATUS`, `TRIAGE_AND_REVISE`, `ASK_USER`, `RETRY_FAILED_MEMBERS`, `RETRY_AFTER`, `FINALIZE`).
- When calling `council_next_round` or `council_finalize`, include `dispositions` (`accepted`, or `rejected`/`deferred` with a brief reason) for non-blocking `info_findings` improvements you incorporated or skipped; for inline reviews whose content changed, pass the updated `content` on `council_finalize`.
- Present the returned `summary_markdown` impact scorecard to the user from the `FINALIZED` response (not from preliminary pre-finalize responses).
- Always disclose open blockers, partial reviewer failures, or unverified rejected findings to the user when flagged in the High Council response.
- Never call `council_skip` or `council_record_user_decisions` without the user's explicit direction.
