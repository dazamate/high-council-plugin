"""Static AST and import checks guaranteeing high_council.core.* and hook_cli.py are 100% stdlib & Python >=3.9 safe."""
from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_DIR = REPO_ROOT / "src" / "high_council" / "core"
HOOK_CLI = REPO_ROOT / "src" / "high_council" / "hook_cli.py"
ENSURE_VENV = REPO_ROOT / "scripts" / "_ensure_venv.py"

STDLIB_TOP_LEVEL: set[str] = set(getattr(sys, "stdlib_module_names", ())) | {
    "__future__",
    "abc", "argparse", "ast", "base64", "collections", "contextlib", "copy",
    "dataclasses", "datetime", "difflib", "enum", "errno", "fcntl", "fnmatch",
    "functools", "hashlib", "hmac", "io", "itertools", "json", "logging",
    "math", "os", "pathlib", "re", "secrets", "shlex", "shutil", "signal",
    "socket", "sqlite3", "stat", "string", "subprocess", "sys", "tempfile",
    "textwrap", "threading", "time", "traceback", "typing", "urllib", "uuid",
}


def _target_files() -> list[Path]:
    files = sorted(CORE_DIR.glob("*.py"))
    if HOOK_CLI.is_file():
        files.append(HOOK_CLI)
    if ENSURE_VENV.is_file():
        files.append(ENSURE_VENV)
    return files


def test_core_and_hooks_use_only_stdlib_and_own_core() -> None:
    for path in _target_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in STDLIB_TOP_LEVEL or alias.name.startswith("high_council.core"), (
                        f"Non-stdlib import '{alias.name}' in {path}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                top = mod.split(".")[0]
                if top == "high_council":
                    assert mod == "high_council.core" or mod.startswith("high_council.core."), (
                        f"Forbidden server import '{mod}' in stdlib-only module {path}"
                    )
                else:
                    assert top in STDLIB_TOP_LEVEL, f"Non-stdlib import '{mod}' in {path}"


def test_no_python_310_only_syntax_in_core_and_hooks() -> None:
    """Forbid match/case (3.10+) and ensure runtime annotations use future annotations."""
    match_cls = getattr(ast, "Match", None)
    for path in _target_files():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        if match_cls is not None:
            for node in ast.walk(tree):
                assert not isinstance(node, match_cls), f"Python 3.10+ match statement in {path}"
        # Every core file with type annotations must either have `from __future__ import annotations`
        # or avoid `X | Y` BitOr inside annotations.
        has_future = any(
            isinstance(n, ast.ImportFrom)
            and n.module == "__future__"
            and any(a.name == "annotations" for a in n.names)
            for n in tree.body
        )
        if not has_future:
            for node in ast.walk(tree):
                if isinstance(node, (ast.arg, ast.AnnAssign)):
                    ann = getattr(node, "annotation", None)
                    if ann is not None:
                        for sub in ast.walk(ann):
                            assert not (isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr)), (
                                f"PEP 604 union annotation without future annotations in {path}"
                            )
