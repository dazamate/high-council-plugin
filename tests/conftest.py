"""Shared pytest fixtures.

CRITICAL: This file MUST stay 100% Python >=3.9 stdlib + pytest compatible.
NEVER import `mcp` or `high_council.server` at module top level so the real
Python 3.9 runtime gate can run core/hook tests cleanly.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "council.default.json"
SCHEMAS_DIR = REPO_ROOT / "schemas"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def default_config_dict() -> dict:
    return json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide an isolated HOME / XDG_CONFIG_HOME / workspace directory."""
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    ws = tmp_path / "workspace"
    ws.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    for var in ("HIGH_COUNCIL_CONFIG", "CLAUDE_PLUGIN_DATA", "PLUGIN_DATA", "CLAUDE_CONFIG_DIR", "HIGH_COUNCIL_REVIEWER"):
        monkeypatch.delenv(var, raising=False)
    return ws
