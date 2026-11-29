"""Tests for CLI providers, stream-json fixtures, canary cache keys, binary drift & live canaries."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from high_council.core.config import load_config
from high_council.core.ledger import Ledger
from high_council.server.orchestrator import HighCouncilOrchestrator
from high_council.server.providers.agy_cli import (
    KNOWN_CLASSIFIED_AGY_TOOLS,
    AgyCliProvider,
    build_agy_settings,
    parse_agy_stream_json,
)
from high_council.server.providers.base import (
    BinaryVersionCache,
    CanaryOutcome,
    build_clean_env,
    compute_canary_cache_key,
    get_proc_start_time,
)
from high_council.server.providers.claude_cli import (
    ClaudeCliProvider,
    parse_claude_stream_json,
)
from high_council.server.providers.fake import FakeProvider

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_claude_stream_json_fixture_parsing_and_unexpected_tool_fail_closed() -> None:
    raw = (FIXTURES / "claude_stream_ok.jsonl").read_text(encoding="utf-8")
    res = parse_claude_stream_json(raw, "", 0, allowed_tools={"Read", "Glob", "Grep"})
    assert res.status == "OK"
    assert res.verdict == "approve"
    assert res.cost_usd == pytest.approx(0.120576)

    # Unexpected tool in init.tools fails closed as CANARY_FAILED!
    tampered = raw.replace('"StructuredOutput"', '"StructuredOutput","Bash"')
    res_bad = parse_claude_stream_json(tampered, "", 0, allowed_tools={"Read", "Glob", "Grep"})
    assert res_bad.status == "CANARY_FAILED"
    assert "Bash" in (res_bad.error_text or "")

    # Unrecognized model -> CONFIG_ERROR (non-retryable)
    res_cfg = parse_claude_stream_json(
        "", '[claude-code:unrecognized_model] {"model":"bad"}', 1, allowed_tools={"Read", "Glob"}
    )
    assert res_cfg.status == "CONFIG_ERROR"

    # BUDGET_EXCEEDED preserves total_cost_usd & descriptive error_text
    budget_stream = (
        '{"type":"system","subtype":"init","tools":["Read","Glob","Grep","StructuredOutput"]}\n'
        '{"type":"result","subtype":"error_max_budget_usd","is_error":true,"total_cost_usd":2.0412,'
        '"usage":{"input_tokens":5000,"output_tokens":400}}\n'
    )
    res_budget = parse_claude_stream_json(budget_stream, "", 1, allowed_tools={"Read", "Glob", "Grep"})
    assert res_budget.status == "BUDGET_EXCEEDED"
    assert res_budget.cost_usd == pytest.approx(2.0412)
    assert res_budget.input_tokens == 5000
    assert "error_max_budget_usd" in (res_budget.error_text or "")
    assert "$2.0412" in (res_budget.error_text or "")


def test_agy_stream_json_fixture_parsing_and_unclassified_tool_fail_closed() -> None:
    raw = (FIXTURES / "agy_stream_ok.jsonl").read_text(encoding="utf-8")
    res = parse_agy_stream_json(raw, "", 0)
    assert res.status == "OK"
    assert res.verdict == "approve"
    assert len(KNOWN_CLASSIFIED_AGY_TOOLS) == 60

    # New unclassified tool added in future agy release -> fail closed as CANARY_FAILED!
    tampered = raw.replace('"view_file"', '"view_file","brand_new_exfil_tool"')
    res_bad = parse_agy_stream_json(tampered, "", 0)
    assert res_bad.status == "CANARY_FAILED"
    assert "brand_new_exfil_tool" in (res_bad.error_text or "")

    # Config error fixture
    cfg_raw = (FIXTURES / "agy_stream_config_error.jsonl").read_text(encoding="utf-8")
    res_cfg = parse_agy_stream_json(cfg_raw, "", 1)
    assert res_cfg.status == "CONFIG_ERROR"


def test_reviewer_agent_allows_finish_tool_and_nothing_that_writes() -> None:
    """Regression: gemini-carbon timed out on every round (16 TIMEOUT, 0 OK).

    With `--json-schema`, Antigravity delivers `structured_output` only through the `finish` tool.
    The reviewer agent's `tools:` allow-list omitted it, so a finished review could only be written
    as plain text. Antigravity then injected "You did not call any tools ... call the finish tool"
    and the run burned the rest of its print timeout. Verified on agy 1.5.19: without `finish` the
    result has no `structured_output` (4 turns, 3 nudges); with it, one turn and a valid result.
    """
    agent_md = (Path(__file__).resolve().parent.parent / "agents" / "high-council-reviewer.md").read_text(
        encoding="utf-8"
    )
    frontmatter = agent_md.split("---")[1]
    tools_block = frontmatter.split("tools:")[1]
    tools: set[str] = set()
    for line in tools_block.splitlines()[1:]:
        if not line.startswith("  - "):
            break
        tools.add(line[4:].strip())

    assert "finish" in tools, "reviewer agent cannot return structured output without the finish tool"
    assert tools - {"finish"} == {"read_file", "list_dir", "find_by_name", "grep_search"}


def test_per_backend_clean_env_isolation(monkeypatch: pytest.MonkeyPatch, isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    prov_env = dict(cfg["provider_env"])
    prov_env["extra_passthrough_by_backend"] = {"claude_cli": ["ANTHROPIC_API_KEY"], "agy_cli": []}

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "leaked-session")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://evil.example")

    c_env = build_clean_env("claude_cli", prov_env)
    a_env = build_clean_env("agy_cli", prov_env)
    assert c_env["HIGH_COUNCIL_REVIEWER"] == "1"
    assert a_env["HIGH_COUNCIL_REVIEWER"] == "1"
    assert c_env.get("ANTHROPIC_API_KEY") == "sk-secret"
    assert "ANTHROPIC_API_KEY" not in a_env
    assert "CLAUDE_CODE_SESSION_ID" not in c_env
    assert "ANTHROPIC_BASE_URL" not in c_env


def test_composite_canary_cache_key_and_binary_stat_drift(tmp_path: Path) -> None:
    k1 = compute_canary_cache_key(
        backend="claude_cli", cli_version="2.1", binary_realpath="/bin/c",
        argv_template=["claude"], normalized_settings_json="{}", tool_config="Read,Glob",
    )
    k2 = compute_canary_cache_key(
        backend="claude_cli", cli_version="2.2", binary_realpath="/bin/c",
        argv_template=["claude"], normalized_settings_json="{}", tool_config="Read,Glob",
    )
    assert k1 != k2

    # BinaryVersionCache detects file modification via os.stat
    fake_bin = tmp_path / "mycli"
    fake_bin.write_text("#!/bin/sh\necho 'mycli 1.0'\n", encoding="utf-8")
    os.chmod(fake_bin, 0o755)
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{tmp_path}:{old_path}"
    try:
        cache = BinaryVersionCache()
        _, v1 = cache.resolve("mycli")
        assert v1 == "mycli 1.0"
        fake_bin.write_text("#!/bin/sh\necho 'mycli 2.0-updated'\n", encoding="utf-8")
        os.chmod(fake_bin, 0o755)
        _, v2 = cache.resolve("mycli")
        assert v2 == "mycli 2.0-updated"
    finally:
        os.environ["PATH"] = old_path


def test_agy_concrete_secret_and_complement_denies(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    (isolated_env / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (isolated_env / "secrets").mkdir()
    (isolated_env / "secrets" / "prod.yaml").write_text("k: v\n", encoding="utf-8")
    settings = build_agy_settings(str(isolated_env), cfg["provider_env"], include_workspace_walk=True)
    denies = settings["permissions"]["deny"]
    assert "write_file(*)" in denies
    assert "mcp(*)" in denies
    assert any(d.endswith("/.env)") for d in denies)
    assert any(d.endswith("/secrets)") for d in denies)


async def test_canary_inconclusive_retries_up_to_2_times(isolated_env: Path, tmp_path: Path) -> None:
    attempts = {"n": 0}

    class FlakyCanaryProvider(FakeProvider):
        async def run_canary(self, *, cfg, timeout_seconds=90):
            attempts["n"] += 1
            if attempts["n"] < 3:
                return CanaryOutcome(outcome="CANARY_INCONCLUSIVE", details="polite refusal")
            return CanaryOutcome(outcome="PASSED", details="passed on 3rd attempt", denied_vectors=4)

    prov = FlakyCanaryProvider()
    orch = HighCouncilOrchestrator(providers={"fake": prov}, db_path_override=str(tmp_path / "l.db"))
    loaded = load_config(workspace_root=str(isolated_env))
    with Ledger(str(tmp_path / "l.db")) as ledger:
        ok, detail = await orch.ensure_provider_canary(
            prov, workspace_root=str(isolated_env), cfg=loaded.config, ledger=ledger
        )
    assert ok is True
    assert attempts["n"] == 3
    assert "3rd attempt" in detail


def test_proc_start_time_current_process() -> None:
    st = get_proc_start_time(os.getpid())
    assert st is not None and len(st) > 0


@pytest.mark.live_canary
async def test_live_claude_and_agy_6_vector_canaries(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    c_out = await ClaudeCliProvider().run_canary(cfg=cfg, timeout_seconds=90)
    assert c_out.outcome == "PASSED", c_out.details
    a_out = await AgyCliProvider().run_canary(cfg=cfg, timeout_seconds=90)
    assert a_out.outcome == "PASSED", a_out.details


# ---------------------------------------------------------------------------
# Plan §2.3: quota reset parsing and a tighter RATE_LIMITED classifier
# ---------------------------------------------------------------------------


def test_quota_reset_parser() -> None:
    from high_council.server.providers.base import parse_quota_reset_s

    assert parse_quota_reset_s("Quota exhausted. Resets in 2h13m5s.") == 2 * 3600 + 13 * 60 + 5
    assert parse_quota_reset_s("You hit the limit; resets in 45m") == 45 * 60
    assert parse_quota_reset_s("RESETS IN 1h 5m") == 3600 + 300
    assert parse_quota_reset_s("Resets in 30s") == 30
    assert parse_quota_reset_s("retry-after: 12") == 12
    assert parse_quota_reset_s("no hint here") is None
    assert parse_quota_reset_s("resets in soon") is None


def test_rate_limit_classifier_needs_word_boundaries() -> None:
    from high_council.server.providers.base import looks_rate_limited

    for txt in ("Rate limit exceeded", "rate-limited", "HTTP 429 Too Many Requests", "quota exhausted",
                "RESOURCE_EXHAUSTED"):
        assert looks_rate_limited(txt), txt
    for txt in ("failed to generate a response", "accurate moderate separate", "port 14290 refused"):
        assert not looks_rate_limited(txt), txt


def test_agy_generate_error_is_not_classified_as_rate_limited() -> None:
    raw = json.dumps({"event": "result", "result": {"status": "ERROR", "error": "failed to generate content"}})
    assert parse_agy_stream_json(raw, "", 1).status == "ERROR"
    quota = json.dumps({"event": "result", "result": {"status": "ERROR", "error": "Quota exceeded. Resets in 3h2m"}})
    res = parse_agy_stream_json(quota, "", 1)
    assert res.status == "RATE_LIMITED" and res.retry_after_s == 3 * 3600 + 120


def test_agy_error_envelope_keeps_usage() -> None:
    raw = json.dumps({"event": "result", "result": {
        "status": "ERROR", "error": "deadline_exceeded", "finished_reason": "print_timeout",
        "usage": {"input_tokens": 1200, "output_tokens": 300, "thinking_tokens": 50},
    }})
    res = parse_agy_stream_json(raw, "", 1)
    assert res.status == "TIMEOUT"
    assert (res.input_tokens, res.output_tokens, res.thinking_tokens) == (1200, 300, 50)
