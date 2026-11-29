"""Deterministic FakeProvider for unit and integration tests."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable, Mapping

from high_council.server.providers.base import (
    CanaryOutcome,
    ProviderResult,
    SpawnCallback,
    compute_canary_cache_key,
)


class FakeProvider:
    backend_name = "fake"
    binary_name = "fake-cli"

    def __init__(
        self,
        *,
        responses: dict[tuple[str, int], ProviderResult] | None = None,
        handler: Callable[[str, str, int], ProviderResult] | None = None,
        delay_seconds: float = 0.0,
        canary_outcome: CanaryOutcome | None = None,
        cli_version: str = "fake-1.0.0",
    ) -> None:
        self.responses = responses or {}
        self.handler = handler
        self.delay_seconds = delay_seconds
        self.canary_outcome = canary_outcome or CanaryOutcome(outcome="PASSED", details="fake ok", denied_vectors=6)
        self.cli_version = cli_version
        self.calls: list[dict[str, Any]] = []
        self._call_counts: dict[str, int] = {}

    def canary_cache_info(
        self, workspace_root: str, cfg: Mapping[str, Any]
    ) -> tuple[str, str, str | None]:
        key = compute_canary_cache_key(
            backend=self.backend_name,
            cli_version=self.cli_version,
            binary_realpath="/usr/bin/fake-cli",
            argv_template=["fake-cli"],
            normalized_settings_json="{}",
            tool_config="Read,Glob",
        )
        return key, self.cli_version, "/usr/bin/fake-cli"

    async def run_review(
        self,
        *,
        member: Mapping[str, Any],
        prompt: str,
        schema_path: Path,
        effort: str,
        workspace_root: str,
        cfg: Mapping[str, Any],
        timeout_seconds: int,
        on_spawn: SpawnCallback | None = None,
    ) -> ProviderResult:
        mid = str(member["id"])
        call_idx = self._call_counts.get(mid, 0) + 1
        self._call_counts[mid] = call_idx
        self.calls.append(
            {
                "member_id": mid,
                "call_idx": call_idx,
                "effort": effort,
                "schema": schema_path.name,
                "prompt": prompt,
                "workspace_root": workspace_root,
            }
        )
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)

        if self.handler is not None:
            return self.handler(mid, prompt, call_idx)
        if (mid, call_idx) in self.responses:
            return self.responses[(mid, call_idx)]
        return ProviderResult(
            status="OK",
            verdict="approve",
            summary="Fake review approved.",
            findings=[],
            prior_finding_verdicts=[],
            duration_s=self.delay_seconds or 0.01,
        )

    async def run_canary(
        self,
        *,
        cfg: Mapping[str, Any],
        timeout_seconds: int = 90,
    ) -> CanaryOutcome:
        return self.canary_outcome
