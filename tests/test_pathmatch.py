"""Tests for high_council.core.pathmatch (recursive globs, secrets, containment, CLAUDE_CONFIG_DIR)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from high_council.core.config import load_config
from high_council.core.pathmatch import (
    PathValidationError,
    classify_plan_path,
    compile_glob_regex,
    get_claude_plans_dir,
    is_secret_path,
    is_valid_artifact_dir,
    validate_context_paths,
    validate_evidence_path,
    validate_plan_path,
)


def test_recursive_glob_regex_python39_safe() -> None:
    rx = compile_glob_regex("**/secrets/**")
    assert rx.match("secrets/prod.yaml")
    assert rx.match("a/secrets/b/c/prod.yaml")
    assert rx.match("SECRETS/nested/key.txt")
    assert not rx.match("src/secrets_manager.py")

    git_rx = compile_glob_regex("**/.git/**")
    assert git_rx.match(".git/config")
    assert git_rx.match("sub/.git/HEAD")
    assert not git_rx.match(".gitignore")


def test_secret_matcher_covers_basenames_and_dirs(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    b = cfg["provider_env"]["secret_deny_basenames"]
    d = cfg["provider_env"]["secret_deny_dir_globs"]

    for secret in (
        ".env",
        "subdir/.env.local",
        ".envrc",
        "infra/prod.tfvars",
        "keys/id_ecdsa_prod",
        "secrets/prod.yaml",
        "a/secrets/b/c/prod.yaml",
        ".kube/config",
        ".git/config",
    ):
        assert is_secret_path(secret, b, d, str(isolated_env)), f"Expected secret: {secret}"

    for safe in ("src/secrets_manager.py", "plan.md", "docs/spec.md", "README.md"):
        assert not is_secret_path(safe, b, d, str(isolated_env)), f"Unexpected secret: {safe}"


def test_plan_path_rejects_secrets_and_symlink_escapes(isolated_env: Path, tmp_path: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    (isolated_env / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (isolated_env / "plan.md").write_text("# Plan\nHello\n", encoding="utf-8")

    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")
    os.symlink(str(outside), str(isolated_env / "escape.md"))

    vp = validate_plan_path("plan.md", str(isolated_env), None, cfg)
    assert vp.display_path == "plan.md"

    with pytest.raises(PathValidationError) as ei:
        validate_plan_path(".env", str(isolated_env), None, cfg)
    assert ei.value.code == "SECRET_PATH_DENIED"

    with pytest.raises(PathValidationError) as ei2:
        validate_plan_path("escape.md", str(isolated_env), None, cfg)
    assert ei2.value.code == "PATH_OUTSIDE_WORKSPACE"

    with pytest.raises(PathValidationError) as ei3:
        validate_context_paths([".env"], str(isolated_env), cfg)
    assert ei3.value.code == "SECRET_PATH_DENIED"

    with pytest.raises(PathValidationError) as ei4:
        validate_evidence_path("escape.md", str(isolated_env), cfg)
    assert ei4.value.code == "PATH_OUTSIDE_WORKSPACE"


def test_dynamic_claude_config_dir_and_validated_artifact_dir(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    custom_claude = tmp_path / "custom_claude"
    plans_dir = custom_claude / "plans"
    plans_dir.mkdir(parents=True)
    cplan = plans_dir / "my-plan.md"
    cplan.write_text("# Claude Plan\n", encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(custom_claude))

    assert get_claude_plans_dir() == os.path.realpath(str(plans_dir))
    vp = validate_plan_path(str(cplan), str(isolated_env), None, cfg)
    assert vp.real_path == os.path.realpath(str(cplan))
    assert classify_plan_path(str(cplan), str(isolated_env), None, cfg) is True

    # Broad sensitive artifact_dir rejected
    home = Path(os.environ["HOME"])
    gemini_root = home / ".gemini"
    gemini_root.mkdir(parents=True, exist_ok=True)
    assert is_valid_artifact_dir(str(gemini_root), str(isolated_env)) is None
    assert is_valid_artifact_dir(str(home), str(isolated_env)) is None
    assert is_valid_artifact_dir(str(isolated_env), str(isolated_env)) is None

    # Conversation-scoped artifact subdir accepted
    conv_art = gemini_root / "antigravity-cli" / "brain" / "conv-123"
    conv_art.mkdir(parents=True)
    assert is_valid_artifact_dir(str(conv_art), str(isolated_env)) == os.path.realpath(str(conv_art))
    art_plan = conv_art / "implementation_plan.md"
    art_plan.write_text("# Artifact plan\n", encoding="utf-8")
    assert validate_plan_path(str(art_plan), str(isolated_env), str(conv_art), cfg).real_path == os.path.realpath(str(art_plan))


def test_plan_classification_excludes_non_engineering_docs(isolated_env: Path) -> None:
    cfg = load_config(workspace_root=str(isolated_env)).config
    for p in ("plan.md", "spec.md", "design.md", "docs/designs/auth.md", "specs/api.md"):
        full = isolated_env / p
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text("# doc\n", encoding="utf-8")
        assert classify_plan_path(p, str(isolated_env), None, cfg) is True

    for p in ("pricing_plan.md", "business-plan.md", "design_system.md", "components/foo/design.md"):
        full = isolated_env / p
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text("# doc\n", encoding="utf-8")
        assert classify_plan_path(p, str(isolated_env), None, cfg) is False
