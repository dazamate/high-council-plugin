# High Council

An MCP plugin for Claude Code and Antigravity (`agy`). It sends a plan, spec, design or code to other AI models for peer review, then guides the requesting agent through triage until the review converges.

The requesting model never reviews its own work. By default the council is Gemini (via `agy`) and Claude (via `claude`).

## Requirements

- Linux or WSL2. macOS should work but is untested. Windows is not supported.
- Python 3.10+ and [`uv`](https://docs.astral.sh/uv/). The plugin builds its own venv on first start.
- The `claude` and/or `agy` CLI, installed and signed in.

## Install

Claude Code:

```bash
claude plugin marketplace add dazamate/high-council-plugin
claude plugin install high-council@high-council-marketplace
```

Antigravity:

```bash
git clone https://github.com/dazamate/high-council-plugin
agy plugin install ./high-council-plugin
```

Check the setup. This runs a short isolation canary against each CLI and uses a little quota; add `--skip-canary` to skip it.

```bash
./scripts/high-council doctor
```

## Use

Ask your agent, for example:

- "Get High Council to review plan.md". This calls `council_submit_review(kind="plan", plan_path="plan.md")`.
- "Run a High Council code review of src/, focusing on security". This calls `council_submit_review(kind="code_review", scope={"paths": ["src"], "focus": "security"})`.

The agent then works through the rounds with `council_next_round`, `council_status` and `council_finalize`. The bundled skill (`skills/high-council/SKILL.md`) teaches it the workflow.

## Configure

- Global config: `~/.config/high-council/council.json`. Defaults are in `config/council.default.json`.
- A repo-local `.high-council.json` is ignored until you trust it: `./scripts/high-council trust /path/to/repo`.
- Default limits: 1 round (the agent can request more, up to `max_rounds_limit`, 5 by default), a $15 cost cap on cost-reporting backends, and a 10-minute timeout per reviewer. A member that keeps failing is benched instead of retried.

The full contract is in [`spec.md`](spec.md).

## Data flow

The text under review is sent to every enabled member's vendor: Google through `agy` and Anthropic through `claude`. For a code review, that includes the inlined files and any workspace files the reviewers read. Binaries, secret-like paths and files outside the workspace are never sent. Disable a member in your config to keep content away from its vendor.

## License

MIT
