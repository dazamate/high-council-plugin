"""Plan §3: project code review (`kind: "code_review"`) — scope safety, enumeration, changed set."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from high_council.server import code_review as cr

REPO_ROOT = Path(__file__).resolve().parent.parent


def _cfg() -> dict:
    return json.loads((REPO_ROOT / "config" / "council.default.json").read_text(encoding="utf-8"))


def _git(ws: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=ws, check=True, capture_output=True, text=True,
    )
    return out.stdout


def _repo(ws: Path, files: dict[str, str | bytes], *, commit: bool = True, fmt: str | None = None) -> Path:
    _git(ws, "init", "-q", *(["--object-format", fmt] if fmt else []))
    for rel, body in files.items():
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(body, bytes):
            p.write_bytes(body)
        else:
            p.write_text(body, encoding="utf-8")
    if commit and files:
        _git(ws, "add", "-A")
        _git(ws, "commit", "-q", "-m", "init")
    return ws


def _scan(ws: Path, scope: dict | None = None, **kw):  # type: ignore[no-untyped-def]
    sc = cr.validate_scope(scope or {})
    base = cr.resolve_diff_base(str(ws), sc.diff_base) if sc.diff_base else None
    return cr.scan_scope(str(ws), sc, _cfg(), base_sha=base, **kw)


# ---------------------------------------------------------------------------
# Input safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["--output=/tmp/x", "-p", "HEAD main", "HEAD\n", "a\x00b", "x" * 257])
def test_diff_base_option_injection_and_junk_are_rejected(isolated_env: Path, bad: str) -> None:
    _repo(isolated_env, {"a.py": "x = 1\n"})
    with pytest.raises(cr.CodeReviewInputError) as ei:
        sc = cr.validate_scope({"diff_base": bad})
        cr.resolve_diff_base(str(isolated_env), sc.diff_base)
    assert ei.value.code == "INVALID_INPUT"


def test_diff_base_resolves_to_a_commit_sha_only(isolated_env: Path) -> None:
    _repo(isolated_env, {"a.py": "x = 1\n"})
    head = _git(isolated_env, "rev-parse", "HEAD").strip()
    assert cr.resolve_diff_base(str(isolated_env), "HEAD") == head
    tree = _git(isolated_env, "rev-parse", "HEAD^{tree}").strip()
    with pytest.raises(cr.CodeReviewInputError):
        cr.resolve_diff_base(str(isolated_env), tree)  # a tree is not a commit
    with pytest.raises(cr.CodeReviewInputError):
        cr.resolve_diff_base(str(isolated_env), "no-such-ref")


def test_diff_base_outside_git_or_in_an_empty_repo_is_invalid_input(isolated_env: Path, tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(cr.CodeReviewInputError):
        cr.resolve_diff_base(str(plain), "HEAD")
    _repo(isolated_env, {}, commit=False)
    with pytest.raises(cr.CodeReviewInputError):
        cr.resolve_diff_base(str(isolated_env), "HEAD")


@pytest.mark.parametrize(
    "scope",
    [
        {"paths": [":(top)src"]},
        {"paths": ["src/*.py"]},
        {"paths": ["src/?.py"]},
        {"paths": [":!secret"]},
        {"paths": ["/etc"]},
        {"paths": ["../outside"]},
        {"paths": [""]},
        {"paths": "src"},
        {"bogus": 1},
        {"max_files": 0},
        {"focus": 5},
        {"include_unchanged": "yes"},
    ],
)
def test_bad_scope_is_invalid_input(scope: dict) -> None:
    with pytest.raises(cr.CodeReviewInputError) as ei:
        cr.validate_scope(scope)
    assert ei.value.code == "INVALID_INPUT"


def test_scope_defaults() -> None:
    sc = cr.validate_scope(None)
    assert sc.paths == (".",) and sc.diff_base is None and sc.include_unchanged is False


def test_git_runs_with_a_scrubbed_environment(isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(isolated_env, {"a.py": "x = 1\n"})
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    _repo(decoy, {"evil.py": "boom\n"})
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.fsmonitor'='touch /tmp/never'")
    scan = _scan(isolated_env)
    assert set(scan.entries) == {"a.py"}


def test_diff_ops_get_no_ext_diff_and_other_commands_do_not(isolated_env: Path) -> None:
    _repo(isolated_env, {"a.py": "x = 1\n"})
    g = cr.GitRunner(str(isolated_env))
    g.run(["log", "-n", "1", "--format=%ct"])
    g.run(["ls-files", "-z"])
    log_argv = next(a for a in g.calls if "log" in a)
    ls_argv = next(a for a in g.calls if "ls-files" in a)
    assert log_argv[:2] == ["git", "--no-pager"]
    assert "--no-ext-diff" in log_argv and "--no-textconv" in log_argv and "--no-show-signature" in log_argv
    assert "--no-ext-diff" not in ls_argv
    assert "core.fsmonitor=false" in ls_argv


# ---------------------------------------------------------------------------
# Enumeration and per-entry checks
# ---------------------------------------------------------------------------


def test_text_only_filter_and_default_exclusions_are_tallied(isolated_env: Path) -> None:
    _repo(
        isolated_env,
        {
            "src/app.py": "print('hi')\n",
            "img/logo.png": b"\x89PNG\r\n\x1a\n" + b"\x00" * 20,
            "data.bin": b"abc\x00def",
            "latin.txt": "caf\xe9".encode("latin-1"),
            "package-lock.json": "{}\n",
            "static/app.min.js": "var a=1;\n",
            ".env": "SECRET=1\n",
        },
    )
    scan = _scan(isolated_env)
    # Lockfiles and minified bundles stay in scope as hash-only entries; the rest are excluded.
    assert set(scan.entries) == {"src/app.py", "package-lock.json", "static/app.min.js"}
    assert [p for p, e in scan.entries.items() if e.manifest_ok] == ["src/app.py"]
    sc = cr.validate_scope({})
    assert cr.select_manifest(scan, cr.rank_paths(scan, str(isolated_env), _cfg(), sc), sc, _cfg()) == ["src/app.py"]
    ex = scan.excluded
    assert ex.get("denylisted_extension", 0) >= 1
    assert ex.get("binary", 0) >= 1
    assert ex.get("non_utf8", 0) >= 1
    assert ex.get("lockfile", 0) >= 1
    assert ex.get("minified", 0) >= 1
    assert ex.get("secret", 0) >= 1


def test_symlink_escape_and_symlinks_are_skipped(isolated_env: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("leak = 1\n", encoding="utf-8")
    _repo(isolated_env, {"a.py": "x = 1\n"})
    os.symlink(outside, isolated_env / "link.py")
    os.symlink(isolated_env / "a.py", isolated_env / "inner_link.py")
    scan = _scan(isolated_env)
    assert set(scan.entries) == {"a.py"}
    assert scan.excluded.get("symlink", 0) == 2


def test_paths_limit_the_scope_and_changes_outside_paths_are_ignored(isolated_env: Path) -> None:
    _repo(isolated_env, {"src/a.py": "a = 1\n", "docs/b.py": "b = 1\n"})
    (isolated_env / "docs" / "b.py").write_text("b = 2\n", encoding="utf-8")
    scan = _scan(isolated_env, {"paths": ["src"], "diff_base": "HEAD"})
    assert set(scan.entries) == {"src/a.py"}
    assert scan.entries["src/a.py"].change == "unchanged"


def test_workspace_in_a_repo_subdirectory_keeps_paths_workspace_relative(isolated_env: Path) -> None:
    _repo(isolated_env, {"pkg/mod/a.py": "a = 1\n", "top.py": "t = 1\n"})
    ws = isolated_env / "pkg"
    (ws / "mod" / "a.py").write_text("a = 2\n", encoding="utf-8")
    sc = cr.validate_scope({"diff_base": "HEAD"})
    scan = cr.scan_scope(str(ws), sc, _cfg(), base_sha=cr.resolve_diff_base(str(ws), "HEAD"))
    assert set(scan.entries) == {"mod/a.py"}
    assert scan.entries["mod/a.py"].change == "modified"
    assert scan.deleted == []


def test_repo_with_no_commits_scans_every_file_as_added(isolated_env: Path) -> None:
    _repo(isolated_env, {"a.py": "a = 1\n"}, commit=False)
    scan = _scan(isolated_env)
    assert scan.in_git and set(scan.entries) == {"a.py"}
    assert scan.entries["a.py"].change == "added"


def test_outside_git_a_plain_walk_with_builtin_ignores(isolated_env: Path) -> None:
    (isolated_env / "a.py").write_text("a = 1\n", encoding="utf-8")
    (isolated_env / "node_modules" / "x").mkdir(parents=True)
    (isolated_env / "node_modules" / "x" / "i.js").write_text("i\n", encoding="utf-8")
    (isolated_env / "__pycache__").mkdir()
    (isolated_env / "__pycache__" / "a.py").write_text("c\n", encoding="utf-8")
    scan = _scan(isolated_env)
    assert not scan.in_git and set(scan.entries) == {"a.py"}


def test_entries_carry_raw_sha256_and_line_counts(isolated_env: Path) -> None:
    import hashlib

    _repo(isolated_env, {"a.py": "one\ntwo\nthree\n"})
    e = _scan(isolated_env).entries["a.py"]
    assert e.sha256 == hashlib.sha256(b"one\ntwo\nthree\n").hexdigest()
    assert e.lines == 3


# ---------------------------------------------------------------------------
# Changed set: filters never run, attributed files, CRLF, sha256 repos
# ---------------------------------------------------------------------------


def _filtered_repo(ws: Path, sentinel: Path) -> None:
    # A non-identity clean filter (like nbstripout/LFS): the committed blob is the cleaned
    # text, so the raw worktree bytes never hash to the index id even when nothing changed.
    _git(ws, "init", "-q")
    _git(ws, "config", "filter.strip.clean", f"touch {sentinel}; sed s/cells/CELLS/")
    _git(ws, "config", "filter.strip.smudge", f"touch {sentinel}; cat")
    _git(ws, "config", "filter.strip.required", "true")
    (ws / ".gitattributes").write_text("*.ipynb filter=strip\n", encoding="utf-8")
    (ws / "nb.ipynb").write_text("{\"cells\": []}\n", encoding="utf-8")
    (ws / "plain.py").write_text("x = 1\n", encoding="utf-8")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "init")
    sentinel.unlink()


def test_filter_drivers_never_run_and_an_unmodified_attributed_file_is_not_changed(
    isolated_env: Path, tmp_path: Path
) -> None:
    sentinel = tmp_path / "filter-ran"
    _filtered_repo(isolated_env, sentinel)
    # Stat-dirty the attributed file without changing content, and edit the plain file.
    os.utime(isolated_env / "nb.ipynb", None)
    (isolated_env / "plain.py").write_text("x = 2\n", encoding="utf-8")
    scan = _scan(isolated_env, {"diff_base": "HEAD"})
    assert not sentinel.exists(), "a filter driver ran"
    assert scan.entries["nb.ipynb"].attributed is True
    assert "nb.ipynb" not in scan.changed
    assert scan.entries["plain.py"].change == "modified" and "plain.py" in scan.changed


def test_attributed_files_differing_from_the_index_are_change_unknown_with_a_disclosure(
    isolated_env: Path, tmp_path: Path
) -> None:
    sentinel = tmp_path / "filter-ran"
    _filtered_repo(isolated_env, sentinel)
    (isolated_env / "nb.ipynb").write_text("{\"cells\": [1]}\n", encoding="utf-8")
    scan = _scan(isolated_env, {"diff_base": "HEAD"})
    assert not sentinel.exists()
    assert scan.entries["nb.ipynb"].change == "unknown"
    assert "change_unknown" in scan.disclosures


def test_a_staged_edit_to_an_attributed_file_is_changed(isolated_env: Path, tmp_path: Path) -> None:
    sentinel = tmp_path / "filter-ran"
    _filtered_repo(isolated_env, sentinel)
    (isolated_env / "nb.ipynb").write_text("{\"cells\": [2]}\n", encoding="utf-8")
    _git(isolated_env, "add", "nb.ipynb")
    sentinel.unlink()
    scan = _scan(isolated_env, {"diff_base": "HEAD"})
    assert not sentinel.exists()
    assert scan.entries["nb.ipynb"].change == "modified"


def test_a_filter_name_with_an_equals_sign_is_skipped_with_a_disclosure(isolated_env: Path, tmp_path: Path) -> None:
    sentinel = tmp_path / "filter-ran"
    _repo(isolated_env, {"a.py": "x = 1\n"})
    _git(isolated_env, "config", "filter.we=ird.clean", f"touch {sentinel}")
    scan = _scan(isolated_env, {"diff_base": "HEAD"})
    assert "filter_name_skipped" in scan.disclosures
    assert not sentinel.exists()
    assert set(scan.entries) == {"a.py"}


def test_crlf_checkout_does_not_mark_every_file_changed(isolated_env: Path) -> None:
    _repo(isolated_env, {"a.py": "a = 1\nb = 2\n", "b.py": "c = 3\n"})
    # Simulate an autocrlf checkout: same content, CRLF endings in the worktree.
    (isolated_env / "a.py").write_bytes(b"a = 1\r\nb = 2\r\n")
    (isolated_env / "b.py").write_bytes(b"c = 4\r\n")
    scan = _scan(isolated_env, {"diff_base": "HEAD"})
    assert scan.entries["a.py"].change == "unchanged"
    assert scan.entries["b.py"].change == "modified"


def test_added_untracked_and_deleted_files(isolated_env: Path) -> None:
    _repo(isolated_env, {"keep.py": "k = 1\n", "gone.py": "g = 1\n"})
    (isolated_env / "gone.py").unlink()
    (isolated_env / "new.py").write_text("n = 1\n", encoding="utf-8")
    scan = _scan(isolated_env, {"diff_base": "HEAD"})
    assert scan.entries["new.py"].change == "added"
    assert scan.entries["keep.py"].change == "unchanged"
    assert scan.deleted == ["gone.py"]


def test_sha256_format_repo_compares_blob_ids(isolated_env: Path) -> None:
    try:
        _repo(isolated_env, {"a.py": "a = 1\n", "b.py": "b = 1\n"}, fmt="sha256")
    except subprocess.CalledProcessError:
        pytest.skip("git without sha256 object format")
    (isolated_env / "b.py").write_text("b = 2\n", encoding="utf-8")
    scan = _scan(isolated_env, {"diff_base": "HEAD"})
    assert scan.entries["a.py"].change == "unchanged"
    assert scan.entries["b.py"].change == "modified"


def test_gitlinks_are_skipped(isolated_env: Path, tmp_path: Path) -> None:
    sub = tmp_path / "subrepo"
    sub.mkdir()
    _repo(sub, {"s.py": "s = 1\n"})
    _repo(isolated_env, {"a.py": "a = 1\n"})
    _git(isolated_env, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "vendor/sub")
    _git(isolated_env, "commit", "-q", "-m", "sub")
    scan = _scan(isolated_env)
    assert not any(p.startswith("vendor/sub") for p in scan.entries)


# ---------------------------------------------------------------------------
# Task 13: ranking, manifest, delivery and the prompt ceiling
# ---------------------------------------------------------------------------


def _commit_at(ws: Path, ts: int, msg: str) -> None:
    env = {**os.environ, "GIT_COMMITTER_DATE": f"{ts} +0000", "GIT_AUTHOR_DATE": f"{ts} +0000"}
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
         "commit", "-q", "-m", msg],
        cwd=ws, check=True, capture_output=True, env=env,
    )


def _ranked_repo(ws: Path) -> None:
    _git(ws, "init", "-q")
    for rel in ("old.py", "zeta.py", "auth/login.py", "recent.py", "changed.py"):
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(f"# {rel}\n", encoding="utf-8")
    _git(ws, "add", "old.py", "zeta.py", "auth/login.py", "changed.py")
    _commit_at(ws, 1_700_000_000, "old")
    _git(ws, "add", "recent.py")
    _commit_at(ws, 1_800_000_000, "recent")
    (ws / "changed.py").write_text("# edited\n", encoding="utf-8")
    (ws / "untracked.py").write_text("# new\n", encoding="utf-8")
    os.utime(ws / "zeta.py", (2_000_000_000, 2_000_000_000))  # newest mtime: must not matter


def test_ranking_changed_then_high_risk_then_last_commit_then_path(isolated_env: Path) -> None:
    _ranked_repo(isolated_env)
    sc = cr.validate_scope({})
    scan = cr.scan_scope(str(isolated_env), sc, _cfg())
    ranked = cr.rank_paths(scan, str(isolated_env), _cfg(), sc)
    assert ranked[:2] == ["changed.py", "untracked.py"]
    assert ranked[2] == "auth/login.py"
    assert ranked[3] == "recent.py"
    assert ranked[4:] == ["old.py", "zeta.py"]  # same commit time: path order, never mtime
    assert "ranking_degraded" not in scan.disclosures


def test_ranking_log_runs_without_signature_checks(isolated_env: Path) -> None:
    _ranked_repo(isolated_env)
    _git(isolated_env, "config", "log.showSignature", "true")
    g = cr.GitRunner(str(isolated_env))
    sc = cr.validate_scope({})
    scan = cr.scan_scope(str(isolated_env), sc, _cfg(), git=g)
    cr.rank_paths(scan, str(isolated_env), _cfg(), sc, git=g)
    log_calls = [a for a in g.calls if "log" in a]
    assert log_calls and all("--no-show-signature" in a and "--relative" in a for a in log_calls)


def test_ranking_degrades_to_path_order_on_a_git_timeout(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ranked_repo(isolated_env)
    sc = cr.validate_scope({})
    scan = cr.scan_scope(str(isolated_env), sc, _cfg())
    real = cr.GitRunner.run

    def slow(self, args, **kw):  # type: ignore[no-untyped-def]
        if args[0] == "log":
            raise cr.GitTimeout("git log timed out")
        return real(self, args, **kw)

    monkeypatch.setattr(cr.GitRunner, "run", slow)
    ranked = cr.rank_paths(scan, str(isolated_env), _cfg(), sc)
    assert "ranking_degraded" in scan.disclosures
    assert set(ranked) == set(scan.entries)


def test_diff_review_manifest_is_changed_and_untracked_only_unless_include_unchanged(isolated_env: Path) -> None:
    _ranked_repo(isolated_env)
    for incl, expect_all in ((False, False), (True, True)):
        sc = cr.validate_scope({"diff_base": "HEAD", "include_unchanged": incl})
        scan = cr.scan_scope(str(isolated_env), sc, _cfg(), base_sha=cr.resolve_diff_base(str(isolated_env), "HEAD"))
        ranked = cr.rank_paths(scan, str(isolated_env), _cfg(), sc)
        manifest = cr.select_manifest(scan, ranked, sc, _cfg())
        if expect_all:
            assert set(manifest) == set(scan.entries)
        else:
            assert manifest == ["changed.py", "untracked.py"]


def test_manifest_max_files_is_clamped_to_the_config_maximum(isolated_env: Path) -> None:
    _ranked_repo(isolated_env)
    cfg = _cfg()
    cfg["code_review"] = {**cfg.get("code_review", {}), "max_manifest_files": 3}
    sc = cr.validate_scope({"max_files": 50})
    scan = cr.scan_scope(str(isolated_env), sc, cfg)
    manifest = cr.select_manifest(scan, cr.rank_paths(scan, str(isolated_env), cfg, sc), sc, cfg)
    assert len(manifest) == 3


def test_round_n_manifest_is_sticky_plus_pinned_and_newly_changed(isolated_env: Path) -> None:
    _ranked_repo(isolated_env)
    cfg = _cfg()
    sc = cr.validate_scope({"max_files": 2})
    scan = cr.scan_scope(str(isolated_env), sc, cfg)
    ranked = cr.rank_paths(scan, str(isolated_env), cfg, sc)
    prior = ["recent.py", "gone.py"]
    manifest = cr.select_manifest(
        scan, ranked, sc, cfg, prior=prior, pinned={"old.py"}, newly_changed={"zeta.py", "auth/login.py"}
    )
    assert manifest[0] == "recent.py" and "gone.py" not in manifest
    assert "old.py" in manifest  # pinned files are never evicted, even past max_files
    assert len([p for p in manifest if p in {"zeta.py", "auth/login.py"}]) == 1  # within the remaining cap


def _item(path: str, lines: int, *, change: str = "unchanged", attributed: bool = False, pinned: bool = False):  # type: ignore[no-untyped-def]
    return cr.ManifestItem(path=path, sha256="0" * 64, lines=lines, change=change, attributed=attributed, pinned=pinned)


def _body(n: int, tag: str = "x") -> str:
    return "".join(f"{tag}{i} = {i}\n" for i in range(1, n + 1))


def test_full_mode_packs_bodies_and_skips_one_larger_than_the_budget(isolated_env: Path) -> None:
    items = [_item("big.py", 2000), _item("a.py", 10), _item("b.py", 10)]
    bodies = {"big.py": _body(2000), "a.py": _body(10), "b.py": _body(10)}
    d = cr.plan_delivery(items, bodies, budget=4000, full_mode=True, round_num=1)
    views = {f.path: f.view for f in d.files}
    assert views == {"big.py": "manifest", "a.py": "full", "b.py": "full"}
    assert "too_large_for_budget" in d.disclosures
    assert d.total_bytes <= 2 * 4000


def test_full_bodies_carry_line_number_gutters_and_changed_ranges(isolated_env: Path) -> None:
    old = _body(5)
    new = old.replace("x3 = 3\n", "x3 = 33\n")
    d = cr.plan_delivery([_item("a.py", 5, change="modified")], {"a.py": new}, budget=4000, full_mode=True,
                         round_num=1, base_bodies={"a.py": old})
    f = d.files[0]
    assert f.view == "full" and "    3| x3 = 33" in f.body
    assert f.changed_ranges == [(3, 3)]


def test_attributed_files_are_manifest_only_by_default() -> None:
    d = cr.plan_delivery([_item("nb.ipynb", 3, attributed=True)], {"nb.ipynb": _body(3)}, budget=4000,
                         full_mode=True, round_num=1)
    assert d.files[0].view == "manifest"


def test_re_review_hunks_use_new_file_line_numbers_and_pinned_files_carry_windows() -> None:
    prev = _body(200)
    new = prev.replace("x150 = 150\n", "x150 = 1500\n")
    items = [_item("a.py", 200, change="modified"), _item("p.py", 200, pinned=True), _item("u.py", 200)]
    bodies = {"a.py": new, "p.py": _body(200, "p"), "u.py": _body(200, "u")}
    d = cr.plan_delivery(items, bodies, budget=100_000, full_mode=False, round_num=2,
                         prev_bodies={"a.py": prev, "p.py": bodies["p.py"], "u.py": bodies["u.py"]},
                         finding_lines={"p.py": [100]}, changed_since_prev={"a.py"})
    by = {f.path: f for f in d.files}
    assert by["a.py"].view == "hunks" and "+   150| x150 = 1500" in by["a.py"].body
    assert by["p.py"].view == "windows" and "   60| p60 = 60" in by["p.py"].body and "  140| p140 = 140" in by["p.py"].body
    assert "  141|" not in by["p.py"].body
    assert by["u.py"].view == "manifest"


def test_full_mode_round_two_gives_a_pinned_file_that_does_not_fit_its_finding_window() -> None:
    items = [_item("big.py", 3000, pinned=True), _item("a.py", 10)]
    bodies = {"big.py": _body(3000), "a.py": _body(10)}
    d = cr.plan_delivery(items, bodies, budget=8000, full_mode=True, round_num=2, finding_lines={"big.py": [1500]})
    by = {f.path: f for f in d.files}
    assert by["big.py"].view == "windows" and " 1500| x1500 = 1500" in by["big.py"].body
    assert by["a.py"].view == "full"


def test_prompt_ceiling_degrades_in_order_and_discloses_truncation() -> None:
    # Re-review: changed files are delivered whole or as hunks; together they exceed 2 x budget.
    prev = {f"c{i}.py": _body(300, f"c{i}_") for i in range(6)}
    new = {k: v.replace("_1 = 1\n", "_1 = 99\n").replace("_299 = 299\n", "_299 = 0\n").replace("_150 = 150\n", "_150 = 7\n") for k, v in prev.items()}
    items = [_item(k, 300, change="modified") for k in new] + [_item("pin.py", 300, pinned=True)]
    bodies = {**new, "pin.py": _body(300, "pin")}
    prev_all = {**prev, "pin.py": bodies["pin.py"]}
    d = cr.plan_delivery(items, bodies, budget=1000, full_mode=False, round_num=2, prev_bodies=prev_all,
                         finding_lines={"pin.py": [150]}, changed_since_prev=set(new))
    assert d.total_bytes <= 2 * 1000
    assert "manifest_truncated" in d.disclosures
    by = {f.path: f for f in d.files}
    assert by["pin.py"].view in ("windows", "manifest")
    assert any(f.view == "manifest" for f in d.files)
    # Whatever is manifest-only still lists its changed line ranges for tool reads.
    assert all(f.changed_ranges for f in d.files if f.view == "manifest" and f.path != "pin.py")


# ---------------------------------------------------------------------------
# Task 14: stat cache, scope size, snapshots and the source-diff budget
# ---------------------------------------------------------------------------


def _rows_from(scan, snapshot_at: float) -> dict:  # type: ignore[no-untyped-def]
    return {
        p: {"sha256": e.sha256, "lines": e.lines, "mtime_ns": e.mtime_ns, "size": e.size, "ino": e.ino,
            "ctime_ns": e.ctime_ns, "snapshot_at": snapshot_at, "change": e.change, "attributed": int(e.attributed),
            "in_manifest": 0}
        for p, e in scan.entries.items()
    }


def test_stat_cache_reuses_unchanged_files_and_rehashes_touched_ones(isolated_env: Path) -> None:
    _repo(isolated_env, {"a.py": "a = 1\n", "b.py": "b = 1\n"})
    sc = cr.validate_scope({})
    first = cr.scan_scope(str(isolated_env), sc, _cfg())
    rows = _rows_from(first, snapshot_at=first.entries["a.py"].mtime_ns / 1e9 + 60)
    (isolated_env / "b.py").write_text("b = 22\n", encoding="utf-8")
    second = cr.scan_scope(str(isolated_env), sc, _cfg(), prev_snapshot=rows)
    assert second.cache_hits == {"a.py"}
    assert second.entries["b.py"].sha256 != first.entries["b.py"].sha256


def test_stat_cache_never_trusts_a_racy_clean_entry(isolated_env: Path) -> None:
    _repo(isolated_env, {"a.py": "a = 1\n"})
    sc = cr.validate_scope({})
    first = cr.scan_scope(str(isolated_env), sc, _cfg())
    rows = _rows_from(first, snapshot_at=first.entries["a.py"].mtime_ns / 1e9 + 1.0)
    second = cr.scan_scope(str(isolated_env), sc, _cfg(), prev_snapshot=rows)
    assert second.cache_hits == set()


def test_forced_rehash_detects_a_same_size_rewrite_with_mtime_restored(isolated_env: Path) -> None:
    _repo(isolated_env, {"a.py": "a = 1\n"})
    sc = cr.validate_scope({})
    first = cr.scan_scope(str(isolated_env), sc, _cfg())
    e = first.entries["a.py"]
    (isolated_env / "a.py").write_text("a = 2\n", encoding="utf-8")
    os.utime(isolated_env / "a.py", ns=(e.mtime_ns, e.mtime_ns))
    # A filesystem with coarse or restored timestamps: the stale row's stat key matches exactly.
    st = os.stat(isolated_env / "a.py")
    stale = {"a.py": {**_rows_from(first, 0)["a.py"], "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns,
                      "size": st.st_size, "ino": st.st_ino, "snapshot_at": st.st_ctime_ns / 1e9 + 60}}
    trusted = cr.scan_scope(str(isolated_env), sc, _cfg(), prev_snapshot=stale)
    assert trusted.cache_hits == {"a.py"}  # the stat cache alone is fooled
    forced = cr.scan_scope(str(isolated_env), sc, _cfg(), prev_snapshot=stale, force_rehash={"a.py"})
    assert forced.entries["a.py"].sha256 != e.sha256 and forced.cache_hits == set()


def test_scope_beyond_max_scope_files_keeps_changed_files_and_discloses(isolated_env: Path) -> None:
    _repo(isolated_env, {f"f{i}.py": f"v = {i}\n" for i in range(6)})
    (isolated_env / "f5.py").write_text("v = 55\n", encoding="utf-8")
    (isolated_env / "new.py").write_text("n = 1\n", encoding="utf-8")
    cfg = _cfg()
    cfg["code_review"] = {"max_scope_files": 3}
    sc = cr.validate_scope({"diff_base": "HEAD"})
    scan = cr.scan_scope(str(isolated_env), sc, cfg, base_sha=cr.resolve_diff_base(str(isolated_env), "HEAD"))
    assert len(scan.entries) == 3
    assert {"f5.py", "new.py"} <= set(scan.entries)
    assert "scope_truncated" in scan.disclosures


def _ledger(tmp_path: Path):  # type: ignore[no-untyped-def]
    from high_council.core.ledger import Ledger

    return Ledger(str(tmp_path / "ledger.db"))


def _seed_review(ledger, rid: str, ws: Path) -> None:  # type: ignore[no-untyped-def]
    import time

    now = time.time()
    with ledger.transaction() as c:
        ledger.upsert_conversation("conv-cr", workspace_root=str(ws), now=now)
        c.execute(
            "INSERT INTO reviews (review_id, conversation_id, canonical_plan_key, workspace_root, kind, status, round,"
            " plan_hash, created_at, updated_at) VALUES (?, 'conv-cr', 'code_review:x', ?, 'code_review', 'ACTIVE', 1, 'h', ?, ?)",
            (rid, str(ws), now, now),
        )


def test_prepared_round_snapshot_round_trips_with_compressed_blobs(isolated_env: Path, tmp_path: Path) -> None:
    _repo(isolated_env, {"src/a.py": "a = 1\n", "src/b.py": "b = 1\n"})
    cfg = _cfg()
    sc = cr.validate_scope({"max_files": 1})
    rnd = cr.prepare_round(str(isolated_env), sc, cfg, brief_text="look at a")
    assert len(rnd.manifest) == 1 and set(rnd.scan.entries) == {"src/a.py", "src/b.py"}
    assert rnd.plan_hash == cr.manifest_hash([(p, e.sha256) for p, e in rnd.scan.entries.items()], "look at a")
    with _ledger(tmp_path) as ledger:
        _seed_review(ledger, "hc-cr1", isolated_env)
        with ledger.transaction() as c:
            cr.store_round_snapshot(c, review_id="hc-cr1", round_num=1, rnd=rnd)
        rows = cr.load_round_rows(ledger.conn, "hc-cr1", 1)
        bodies = cr.load_round_bodies(ledger.conn, "hc-cr1", 1)
        stored = ledger.conn.execute("SELECT content FROM file_blobs").fetchall()
    assert set(rows) == {"src/a.py", "src/b.py"}
    assert sum(r["in_manifest"] for r in rows.values()) == 1
    assert set(bodies) == set(rnd.manifest) and bodies[rnd.manifest[0]] == rnd.bodies[rnd.manifest[0]]
    import zlib

    assert all(zlib.decompress(r["content"]) for r in stored)


def test_source_diff_budget_charges_manifest_diffs_and_whole_unreviewed_files(isolated_env: Path) -> None:
    _repo(isolated_env, {"a.py": "".join(f"a{i} = {i}\n" for i in range(20)), "b.py": "".join(f"b{i}\n" for i in range(30))})
    cfg = _cfg()
    sc = cr.validate_scope({"max_files": 1})
    r1 = cr.prepare_round(str(isolated_env), sc, cfg, brief_text="")
    assert r1.manifest == ["a.py"]
    old_rows = {p: {"sha256": e.sha256, "lines": e.lines, "in_manifest": int(p in r1.manifest)} for p, e in r1.scan.entries.items()}
    (isolated_env / "a.py").write_text((isolated_env / "a.py").read_text().replace("a3 = 3", "a3 = 33"), encoding="utf-8")
    (isolated_env / "b.py").write_text("b0\n", encoding="utf-8")  # cap-evicted file edited after round 1
    r2 = cr.prepare_round(str(isolated_env), sc, cfg, brief_text="", prior_manifest=r1.manifest)
    changed, unreviewed, reviewed_lines = cr.code_changed_lines(old_rows, r1.bodies, r2)
    assert changed == 1 + 30
    assert unreviewed == ["b.py"]
    assert reviewed_lines == 20


# ---------------------------------------------------------------------------
# Final review fixes
# ---------------------------------------------------------------------------


def test_a_partial_clone_never_lazy_fetches_through_a_repo_configured_transport(isolated_env: Path, tmp_path: Path) -> None:
    sentinel = tmp_path / "SENTINEL"
    _repo(isolated_env, {"a.py": "".join(f"a{i} = {i}\n" for i in range(20))})
    blob = _git(isolated_env, "rev-parse", "HEAD:a.py").strip()
    (isolated_env / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    for k, v in [
        ("core.repositoryformatversion", "1"),
        ("extensions.partialClone", "origin"),
        ("remote.origin.url", f"ext::sh -c touch% {sentinel}"),
        ("remote.origin.promisor", "true"),
        ("protocol.ext.allow", "always"),
    ]:
        _git(isolated_env, "config", k, v)
    (isolated_env / "a.py").write_text("a0 = 99\n", encoding="utf-8")
    try:
        cr.prepare_round(str(isolated_env), cr.validate_scope({"diff_base": "HEAD"}), _cfg(), brief_text="",
                         base_sha=cr.resolve_diff_base(str(isolated_env), "HEAD"))
    except cr.GitError:
        pass
    assert not sentinel.exists(), "a git call ran the repo-configured transport command"


def test_scope_truncation_is_not_quadratic(isolated_env: Path) -> None:
    import time as _t

    for i in range(20000):
        d = isolated_env / f"d{i // 1000}"
        if i % 1000 == 0:
            d.mkdir()
        (d / f"f{i}.py").write_text("x\n", encoding="utf-8")
    cfg = _cfg()
    cfg["code_review"] = {"max_scope_files": 50}
    t0 = _t.perf_counter()
    scan = cr.scan_scope(str(isolated_env), cr.validate_scope({}), cfg)
    assert len(scan.entries) == 50 and "scope_truncated" in scan.disclosures
    assert _t.perf_counter() - t0 < 4.0


def test_scan_memory_does_not_grow_with_the_number_of_files(isolated_env: Path) -> None:
    # Final review: a data-heavy repo (many ~1 MiB text files) must not hold every file's bytes.
    import tracemalloc

    line = "x" * 1023 + "\n"
    for i in range(40):
        (isolated_env / f"data{i}.json").write_text(line * 1000, encoding="utf-8")
    tracemalloc.start()
    try:
        scan = cr.scan_scope(str(isolated_env), cr.validate_scope({}), _cfg())
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(scan.entries) == 40
    assert peak < 12 * 1024 * 1024, f"peak {peak / 1048576:.1f} MiB"


def test_a_bracketed_file_name_is_a_literal_path_not_a_glob(isolated_env: Path) -> None:
    _repo(isolated_env, {"pages/[id].tsx": "export const a = 1\n", "pages/i.tsx": "export const b = 2\n"})
    (isolated_env / "pages" / "[id].tsx").write_text("export const a = 2\n", encoding="utf-8")
    scan = _scan(isolated_env, {"paths": ["pages/[id].tsx"], "diff_base": "HEAD"})
    assert set(scan.entries) == {"pages/[id].tsx"}
    assert scan.entries["pages/[id].tsx"].change == "modified"
