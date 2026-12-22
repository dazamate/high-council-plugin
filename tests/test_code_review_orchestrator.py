"""Plan §3 end to end with FakeProvider: `kind: "code_review"` through submit, rounds and finalize."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from high_council.core.ledger import Ledger
from high_council.server.orchestrator import HighCouncilOrchestrator, OrchestratorError
from high_council.server.providers.base import ProviderResult
from high_council.server.providers.fake import FakeProvider


def _git(ws: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=ws, check=True, capture_output=True,
    )


def _lines(prefix: str, n: int) -> str:
    return "".join(f"{prefix}{i} = {i}\n" for i in range(1, n + 1))


def _repo(ws: Path, files: dict[str, str]) -> None:
    _git(ws, "init", "-q")
    for rel, body in files.items():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(body, encoding="utf-8")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "init")


def _make_orch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeProvider, extra: dict | None = None) -> HighCouncilOrchestrator:
    cfg = {
        "members": [{"id": "gemini-carbon", "backend": "fake"}, {"id": "claude-fable", "backend": "fake", "enabled": True}, {"id": "claude-opus", "enabled": False}],
        "storage": {"db_path": str(tmp_path / "ledger.db"), "transcript_dir": str(tmp_path / "transcripts")},
    }
    cfg.update(extra or {})
    # These tests exercise multi-round flows; the shipped default is one round.
    cfg["loop_guards"] = {"max_rounds": 5, **(cfg.get("loop_guards") or {})}
    f = tmp_path / "council.json"
    f.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("HIGH_COUNCIL_CONFIG", str(f))
    return HighCouncilOrchestrator(providers={"fake": fake}, db_path_override=str(tmp_path / "ledger.db"))


def _code_finding(path: str, line: int, quote: str, severity: str = "high", kind: str = "workspace_code") -> dict:
    return {
        "severity": severity, "category": "correctness", "resolution_type": "objective_fix", "reraises_id": None,
        "location": f"{path}:{line}", "evidence": {"kind": kind, "quote": quote, "path": path, "line": line},
        "title": f"Bug in {path}", "details": "Details.", "suggestion": "Fix it.", "user_question": None,
    }


def _ok(findings: list | None = None) -> ProviderResult:
    return ProviderResult(status="OK", verdict="revise" if findings else "approve", summary="s",
                          findings=findings or [], prior_finding_verdicts=[])


async def _submit(orch: HighCouncilOrchestrator, ws: Path, scope: dict | None = None, **kw):  # type: ignore[no-untyped-def]
    return await orch.submit_review(conversation_id="conv-cr", workspace_root=str(ws), kind="code_review",
                                    scope=scope or {}, wait_seconds=10, **kw)


async def test_code_review_inlines_bodies_in_xml_blocks_and_snapshots_round_one(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"src/a.py": "def f():\n    return 1\n", "docs/x.md": "# Doc\n"})
    fake = FakeProvider()
    orch = _make_orch(tmp_path, monkeypatch, fake)
    res = await _submit(orch, isolated_env, {"paths": ["src"], "focus": "security"}, content="Review the API layer.")
    assert res["status"] == "CONVERGED", res
    prompt = fake.calls[0]["prompt"]
    assert 'path="src/a.py"' in prompt and "<code_file_" in prompt
    assert "    2|     return 1" in prompt
    assert "Focus: security" in prompt and "docs/x.md" not in prompt
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(res["review_id"])
        rows = ledger.conn.execute("SELECT path, in_manifest FROM round_file_snapshots WHERE review_id = ?", (res["review_id"],)).fetchall()
        scope_row = ledger.conn.execute("SELECT scope_json, brief_text FROM code_review_scopes WHERE review_id = ?", (res["review_id"],)).fetchone()
    assert rev is not None and str(rev["canonical_plan_key"]).startswith("code_review:")
    assert rev["plan_path"] is None and rev["kind"] == "code_review"
    assert [(r["path"], r["in_manifest"]) for r in rows] == [("src/a.py", 1)]
    assert json.loads(scope_row["scope_json"])["paths"] == ["src"] and "API layer" in scope_row["brief_text"]


async def test_scope_is_only_for_code_review_and_plan_path_is_rejected_for_it(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": "a = 1\n", "plan.md": "# Plan\n"})
    orch = _make_orch(tmp_path, monkeypatch, FakeProvider())
    with pytest.raises(OrchestratorError) as e1:
        await orch.submit_review(conversation_id="c", workspace_root=str(isolated_env), kind="plan",
                                 content="# P\n", scope={"paths": ["."]}, wait_seconds=0)
    assert e1.value.code == "INVALID_INPUT"
    with pytest.raises(OrchestratorError) as e2:
        await orch.submit_review(conversation_id="c", workspace_root=str(isolated_env), kind="code_review",
                                 plan_path="plan.md", wait_seconds=0)
    assert e2.value.code == "INVALID_INPUT"
    with pytest.raises(OrchestratorError) as e3:
        await _submit(orch, isolated_env, {"diff_base": "--output=/tmp/pwn"})
    assert e3.value.code == "INVALID_INPUT"


async def test_workspace_code_evidence_verifies_against_the_snapshot(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": _lines("a", 30), "b.py": _lines("b", 30)})

    def handler(mid: str, prompt: str, call_idx: int) -> ProviderResult:
        if mid == "gemini-carbon":
            # The file is deleted mid-round; the quote also carries the prompt's line-number gutter.
            (isolated_env / "a.py").unlink(missing_ok=True)
            return _ok([_code_finding("a.py", 10, "   10| a10 = 10\n   11| a11 = 11"),
                        _code_finding("./b.py", 5, "b5 = 5 is quoted as plan text", kind="plan_quote")])
        return _ok()

    orch = _make_orch(tmp_path, monkeypatch, FakeProvider(handler=handler))
    res = await _submit(orch, isolated_env)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        fs = {f["evidence_path"]: f for f in ledger.list_findings(res["review_id"])}
    assert bool(fs["a.py"]["evidence_verified"]) is True
    assert bool(fs["b.py"]["evidence_verified"]) is False  # plan_quote is rejected for code_review
    assert "./b.py" not in fs  # stored normalized


async def test_round_two_delivers_hunks_against_round_one_and_pinned_finding_windows(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": _lines("a", 200), "p.py": _lines("p", 200), "u.py": _lines("u", 200)})

    def handler(mid: str, prompt: str, call_idx: int) -> ProviderResult:
        if call_idx == 1 and mid == "claude-fable":
            return _ok([_code_finding("p.py", 100, "p100 = 100")])
        return _ok()

    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake)
    r1 = await _submit(orch, isolated_env)
    assert r1["status"] == "ACTIVE", r1
    (isolated_env / "a.py").write_text(_lines("a", 200).replace("a150 = 150\n", "a150 = 1500\n"), encoding="utf-8")
    r2 = await orch.next_round(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"],
                               expected_round=1, change_summary="fixed a150", wait_seconds=10)
    assert r2["round"] == 2
    p2 = [c["prompt"] for c in fake.calls if c["call_idx"] == 2 and c["member_id"] == "claude-fable"][0]
    assert "+   150| a150 = 1500" in p2
    assert "   60| p60 = 60" in p2 and "  140| p140 = 140" in p2
    assert "  141| p141 = 141" not in p2
    assert "    1| u1 = 1" not in p2  # unchanged, unpinned: manifest-only in re-review mode


async def test_a_member_that_timed_out_in_round_one_gets_full_bodies_in_round_two(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": _lines("a", 20), "u.py": _lines("u", 20)})

    def handler(mid: str, prompt: str, call_idx: int) -> ProviderResult:
        if mid == "gemini-carbon" and call_idx == 1:
            return ProviderResult(status="TIMEOUT", error_text="timed out", duration_s=5.0)
        if mid == "claude-fable" and call_idx == 1:
            return _ok([_code_finding("a.py", 3, "a3 = 3")])
        return _ok()

    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake)
    r1 = await _submit(orch, isolated_env)
    assert r1["status"] == "ACTIVE", r1
    (isolated_env / "a.py").write_text(_lines("a", 20).replace("a3 = 3\n", "a3 = 33\n"), encoding="utf-8")
    await orch.next_round(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"],
                          expected_round=1, wait_seconds=10)
    gem2 = [c["prompt"] for c in fake.calls if c["member_id"] == "gemini-carbon" and c["call_idx"] == 2][0]
    assert "    1| u1 = 1" in gem2  # full mode: the unchanged file's whole body
    fab2 = [c["prompt"] for c in fake.calls if c["member_id"] == "claude-fable" and c["call_idx"] == 2][0]
    assert "    1| u1 = 1" not in fab2


async def test_finalize_counts_source_changes_including_a_cap_evicted_file(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": _lines("a", 40), "b.py": _lines("b", 8)})
    orch = _make_orch(tmp_path, monkeypatch, FakeProvider())
    r1 = await _submit(orch, isolated_env, {"max_files": 1})
    assert r1["status"] == "CONVERGED", r1
    (isolated_env / "a.py").write_text(_lines("a", 40).replace("a7 = 7\n", "a7 = 77\n"), encoding="utf-8")
    (isolated_env / "b.py").write_text(_lines("b", 8).replace("b2 = 2\n", "b2 = 22\n"), encoding="utf-8")
    fin = await orch.finalize_review(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"])
    assert fin["status"] == "FINALIZED"
    assert fin.get("unreviewed_changed_files") == ["b.py"]
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(r1["review_id"])
    assert rev is not None and rev["finalized_plan_hash"] != rev["plan_hash"]
    # 1 changed manifest line + max(8, 8) for the unreviewed file = 9 <= budget(10): no USE_NEXT_ROUND.


async def test_finalize_over_budget_asks_for_another_round(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": _lines("a", 40), "b.py": _lines("b", 30)})
    orch = _make_orch(tmp_path, monkeypatch, FakeProvider())
    r1 = await _submit(orch, isolated_env, {"max_files": 1})
    (isolated_env / "b.py").write_text(_lines("b", 30).replace("b2 = 2\n", "b2 = 22\n"), encoding="utf-8")
    with pytest.raises(OrchestratorError) as ei:
        await orch.finalize_review(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"])
    assert ei.value.code == "USE_NEXT_ROUND"


async def test_a_deleted_file_closes_its_finding_out_of_scope_and_the_summary_buckets_it(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": _lines("a", 20), "gone.py": _lines("g", 20)})

    def handler(mid: str, prompt: str, call_idx: int) -> ProviderResult:
        if mid == "claude-fable" and call_idx == 1:
            return _ok([_code_finding("gone.py", 4, "g4 = 4")])
        return _ok()

    orch = _make_orch(tmp_path, monkeypatch, FakeProvider(handler=handler))
    r1 = await _submit(orch, isolated_env)
    (isolated_env / "gone.py").unlink()
    r2 = await orch.next_round(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"],
                               expected_round=1, wait_seconds=10)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        f = [x for x in ledger.list_findings(r1["review_id"]) if x["evidence_path"] == "gone.py"][0]
    assert f["state"] == "closed" and f["closed_reason"] == "out_of_scope"
    assert r2["status"] == "CONVERGED", r2
    counts = r2["review_summary"]["stats"]["counts"]
    assert counts["blockers_open"] == 0 and counts["blockers_out_of_scope"] == 1
    assert "out_of_scope" in json.dumps(r2.get("code_review") or {})


async def test_an_expired_previous_snapshot_falls_back_to_full_mode(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": _lines("a", 20), "u.py": _lines("u", 20)})

    def handler(mid: str, prompt: str, call_idx: int) -> ProviderResult:
        if mid == "claude-fable" and call_idx == 1:
            return _ok([_code_finding("a.py", 3, "a3 = 3")])
        return _ok()

    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake)
    r1 = await _submit(orch, isolated_env)
    (isolated_env / "a.py").write_text(_lines("a", 20).replace("a3 = 3\n", "a3 = 33\n"), encoding="utf-8")
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        with ledger.transaction() as c:
            c.execute("UPDATE round_file_snapshots SET round = 99 WHERE review_id = ? AND round = 1", (r1["review_id"],))
    r2 = await orch.next_round(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"],
                               expected_round=1, wait_seconds=10)
    fab2 = [c["prompt"] for c in fake.calls if c["member_id"] == "claude-fable" and c["call_idx"] == 2][0]
    assert "    1| u1 = 1" in fab2
    assert "snapshot_expired" in json.dumps(r2.get("code_review") or {})


async def test_snapshots_keep_n_minus_one_and_drop_older_rounds_on_finalize(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": _lines("a", 40), "b.py": _lines("b", 40)})

    def handler(mid: str, prompt: str, call_idx: int) -> ProviderResult:
        if mid == "claude-fable" and call_idx in (1, 2):
            return _ok([_code_finding("a.py", 5 + call_idx, f"a{5 + call_idx} = {5 + call_idx}")])
        if mid == "claude-fable" and call_idx == 3:
            return ProviderResult(status="OK", verdict="approve", summary="s", findings=[], prior_finding_verdicts=[
                {"finding_id": "R1-fable-01", "status": "resolved"}, {"finding_id": "R2-fable-01", "status": "resolved"}])
        return _ok()

    orch = _make_orch(tmp_path, monkeypatch, FakeProvider(handler=handler), {"code_review": {"max_manifest_files": 1}})
    rid = (await _submit(orch, isolated_env))["review_id"]
    for rnd in (1, 2):
        (isolated_env / "a.py").write_text(_lines("a", 40).replace("a1 = 1\n", f"a1 = {rnd}0\n"), encoding="utf-8")
        await orch.next_round(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=rid,
                              expected_round=rnd, wait_seconds=10)
    db = str(tmp_path / "ledger.db")
    with Ledger(db) as ledger:
        rounds = sorted({(r["round"], r["in_manifest"]) for r in ledger.conn.execute(
            "SELECT round, in_manifest FROM round_file_snapshots WHERE review_id = ?", (rid,)).fetchall()})
    assert rounds == [(2, 1), (3, 0), (3, 1)]
    fin = await orch.finalize_review(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=rid)
    assert fin["status"] == "FINALIZED"
    with Ledger(db) as ledger:
        left = {r["round"] for r in ledger.conn.execute("SELECT round FROM round_file_snapshots WHERE review_id = ?", (rid,))}
        orphan = ledger.conn.execute(
            "SELECT COUNT(*) FROM file_blobs WHERE sha256 NOT IN (SELECT sha256 FROM round_file_snapshots)"
            " AND sha256 NOT IN (SELECT COALESCE(base_sha256, '') FROM round_file_snapshots)").fetchone()[0]
    assert left == {3} and orphan == 0


async def test_a_manifest_file_edited_during_the_round_is_disclosed(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": _lines("a", 10)})

    def handler(mid: str, prompt: str, call_idx: int) -> ProviderResult:
        (isolated_env / "a.py").write_text(_lines("a", 11), encoding="utf-8")
        return _ok()

    orch = _make_orch(tmp_path, monkeypatch, FakeProvider(handler=handler))
    res = await _submit(orch, isolated_env)
    assert "files_changed_during_review" in res["code_review"]["disclosures"], res["code_review"]


async def test_cancel_drops_older_round_snapshots(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"a.py": _lines("a", 10)})

    def handler(mid: str, prompt: str, call_idx: int) -> ProviderResult:
        return _ok([_code_finding("a.py", 2, "a2 = 2")]) if (mid == "claude-fable" and call_idx == 1) else _ok()

    orch = _make_orch(tmp_path, monkeypatch, FakeProvider(handler=handler))
    rid = (await _submit(orch, isolated_env))["review_id"]
    (isolated_env / "a.py").write_text(_lines("a", 10).replace("a5 = 5\n", "a5 = 50\n"), encoding="utf-8")
    await orch.next_round(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=rid,
                          expected_round=1, wait_seconds=10)
    await orch.cancel_review(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=rid)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        left = {r["round"] for r in ledger.conn.execute("SELECT round FROM round_file_snapshots WHERE review_id = ?", (rid,))}
    assert left == {2}


def test_ttl_sweep_drops_snapshots_of_reviews_idle_for_14_days(isolated_env: Path, tmp_path: Path) -> None:
    import time

    from high_council.server import code_review as cr

    _repo(isolated_env, {"a.py": _lines("a", 3)})
    rnd = cr.prepare_round(str(isolated_env), cr.validate_scope({}), json.loads(
        (Path(__file__).resolve().parent.parent / "config" / "council.default.json").read_text()), brief_text="")
    with Ledger(str(tmp_path / "l.db")) as ledger:
        now = time.time()
        with ledger.transaction() as c:
            ledger.upsert_conversation("c", workspace_root=str(isolated_env), now=now)
            for rid, age in (("hc-old", 15 * 86400), ("hc-new", 3600)):
                c.execute(
                    "INSERT INTO reviews (review_id, conversation_id, canonical_plan_key, workspace_root, kind, status, round,"
                    " plan_hash, created_at, updated_at) VALUES (?, 'c', ?, ?, 'code_review', 'INTERRUPTED', 1, 'h', ?, ?)",
                    (rid, rid, str(isolated_env), now - age, now - age),
                )
                cr.store_round_snapshot(c, review_id=rid, round_num=1, rnd=rnd)
        with ledger.transaction() as c:
            cr.ttl_sweep(c, now)
        left = {r["review_id"] for r in ledger.conn.execute("SELECT review_id FROM round_file_snapshots")}
        blobs = ledger.conn.execute("SELECT COUNT(*) FROM file_blobs").fetchone()[0]
    assert left == {"hc-new"} and blobs == 1


async def test_hooks_never_gate_a_code_review(isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The strict gate and nudges read conversation_plans; a code review never writes one.
    _repo(isolated_env, {"a.py": _lines("a", 10)})

    def handler(mid: str, prompt: str, call_idx: int) -> ProviderResult:
        return _ok([_code_finding("a.py", 2, "a2 = 2")])

    orch = _make_orch(tmp_path, monkeypatch, FakeProvider(handler=handler))
    res = await _submit(orch, isolated_env)
    assert res["status"] == "ACTIVE"
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        assert ledger.list_conversation_plans("conv-cr") == []


async def test_a_finding_on_a_file_outside_scope_paths_stays_pinned_and_open(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(isolated_env, {"src/a.py": _lines("a", 10), "lib/x.py": _lines("x", 60)})

    def handler(mid: str, prompt: str, call_idx: int) -> ProviderResult:
        if mid == "claude-fable" and call_idx == 1:
            return _ok([_code_finding("lib/x.py", 30, "x30 = 30\nx31 = 31")])
        return _ok()

    fake = FakeProvider(handler=handler)
    orch = _make_orch(tmp_path, monkeypatch, fake)
    r1 = await _submit(orch, isolated_env, {"paths": ["src"]})
    (isolated_env / "src" / "a.py").write_text(_lines("a", 10).replace("a2 = 2\n", "a2 = 20\n"), encoding="utf-8")
    r2 = await orch.next_round(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"],
                               expected_round=1, wait_seconds=10)
    assert "lib/x.py" in r2["code_review"]["manifest_files"]
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        f = [x for x in ledger.list_findings(r1["review_id"]) if x["evidence_path"] == "lib/x.py"][0]
    assert f["state"] == "open" and bool(f["evidence_verified"])
    p2 = [c["prompt"] for c in fake.calls if c["member_id"] == "claude-fable" and c["call_idx"] == 2][0]
    assert "   30| x30 = 30" in p2


# ---------------------------------------------------------------------------
# Final review fixes
# ---------------------------------------------------------------------------


async def test_a_blocker_on_an_unchanged_lockfile_is_never_closed_out_of_scope(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = "".join(f'name = "pkg{i}"\nversion = "1.0.{i}"\n' for i in range(1, 40))
    _repo(isolated_env, {"a.py": _lines("a", 30), "uv.lock": lock, ".gitignore": "local.cfg\n"})
    (isolated_env / "local.cfg").write_text(_lines("c", 20), encoding="utf-8")

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        if idx == 1 and mid == "claude-fable":
            return _ok([_code_finding("uv.lock", 7, 'name = "pkg4"\nversion = "1.0.4"'),
                        _code_finding("local.cfg", 5, "c5 = 5\nc6 = 6")])
        return _ok()

    orch = _make_orch(tmp_path, monkeypatch, FakeProvider(handler=handler))
    r1 = await _submit(orch, isolated_env)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        f1 = {f["evidence_path"]: f for f in ledger.list_findings(r1["review_id"])}
    assert f1["uv.lock"]["state"] == "open" and bool(f1["uv.lock"]["evidence_verified"])
    assert "uv.lock" not in r1["code_review"]["manifest_files"]  # lockfiles are never inlined unpinned
    r2 = await orch.next_round(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"],
                               expected_round=1, wait_seconds=10)
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        f2 = {f["evidence_path"]: f for f in ledger.list_findings(r1["review_id"])}
    assert f2["uv.lock"]["state"] == "open", f2["uv.lock"]
    assert f2["local.cfg"]["state"] == "open", f2["local.cfg"]
    assert r2["status"] != "CONVERGED"


async def test_a_lockfile_edited_after_review_is_listed_unreviewed_at_finalize(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = "".join(f'name = "pkg{i}"\n' for i in range(1, 6))
    _repo(isolated_env, {"a.py": _lines("a", 40), "uv.lock": lock})
    orch = _make_orch(tmp_path, monkeypatch, FakeProvider())
    r1 = await _submit(orch, isolated_env)
    assert r1["status"] == "CONVERGED", r1
    (isolated_env / "uv.lock").write_text(lock.replace("pkg3", "pkg33"), encoding="utf-8")
    fin = await orch.finalize_review(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"])
    assert fin.get("unreviewed_changed_files") == ["uv.lock"]


async def test_a_one_line_bump_in_a_big_lockfile_finalizes_instead_of_forcing_a_round(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A hash-only file is never inlined, so a paid round would not review it: charge 0, list it.
    lock = "".join(f'name = "pkg{i}"\n' for i in range(1, 2001))
    _repo(isolated_env, {"a.py": _lines("a", 40), "uv.lock": lock})
    orch = _make_orch(tmp_path, monkeypatch, FakeProvider())
    r1 = await _submit(orch, isolated_env)
    assert r1["status"] == "CONVERGED", r1
    (isolated_env / "uv.lock").write_text(lock.replace('"pkg3"', '"pkg33"'), encoding="utf-8")
    fin = await orch.finalize_review(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"])
    assert fin["status"] == "FINALIZED", fin
    assert fin.get("unreviewed_changed_files") == ["uv.lock"]


async def test_delivery_and_source_diff_budgets_run_off_the_event_loop_thread(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Final review I3: difflib over a large file can take seconds; it must not stall the loop.
    import threading

    from high_council.server import code_review as cr

    seen: dict[str, list[bool]] = {"plan_delivery": [], "code_changed_lines": []}
    for name in seen:
        real = getattr(cr, name)

        def spy(*a, _real=real, _name=name, **k):  # type: ignore[no-untyped-def]
            seen[_name].append(threading.current_thread() is threading.main_thread())
            return _real(*a, **k)

        monkeypatch.setattr(cr, name, spy)
    _repo(isolated_env, {"a.py": _lines("a", 30)})
    orch = _make_orch(tmp_path, monkeypatch, FakeProvider())
    r1 = await _submit(orch, isolated_env)
    (isolated_env / "a.py").write_text(_lines("a", 30).replace("a4 = 4\n", "a4 = 44\n"), encoding="utf-8")
    await orch.finalize_review(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=r1["review_id"])
    assert seen["plan_delivery"] and not any(seen["plan_delivery"])
    assert seen["code_changed_lines"] and not any(seen["code_changed_lines"])


async def test_slow_git_is_a_retryable_git_timeout_and_the_scan_timeout_is_configurable(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from high_council.server import code_review as cr

    _repo(isolated_env, {"a.py": _lines("a", 5)})
    timeouts: list[float] = []
    real_run = cr.GitRunner.run

    def slow(self, args, **kw):  # type: ignore[no-untyped-def]
        timeouts.append(self.timeout_s)
        if args[0] == "ls-files":
            raise cr.GitTimeout(f"git ls-files timed out after {self.timeout_s:.0f}s")
        return real_run(self, args, **kw)

    monkeypatch.setattr(cr.GitRunner, "run", slow)
    orch = _make_orch(tmp_path, monkeypatch, FakeProvider(), {"code_review": {"git_timeout_s": 45}})
    with pytest.raises(OrchestratorError) as ei:
        await _submit(orch, isolated_env)
    assert ei.value.code == "GIT_TIMEOUT"
    assert 45 in timeouts


@pytest.mark.parametrize("call", ["next_round", "finalize"])
async def test_a_status_change_during_the_rescan_await_is_not_overwritten(
    isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    # Final review: next_round/finalize await the re-scan after their status check; a parallel
    # call that moved the review meanwhile must win, not be overwritten.
    _repo(isolated_env, {"a.py": _lines("a", 20)})

    def handler(mid: str, prompt: str, idx: int) -> ProviderResult:
        return _ok([_code_finding("a.py", 3, "a3 = 3\na4 = 4")]) if (call == "next_round" and idx == 1) else _ok()

    orch = _make_orch(tmp_path, monkeypatch, FakeProvider(handler=handler))
    rid = (await _submit(orch, isolated_env))["review_id"]
    real = orch._prepare_code_review_followup

    async def racing(*a, **k):  # type: ignore[no-untyped-def]
        out = await real(*a, **k)
        with Ledger(str(tmp_path / "ledger.db")) as other:
            with other.transaction() as c:
                c.execute("UPDATE reviews SET status = 'CANCELLED' WHERE review_id = ?", (rid,))
        return out

    monkeypatch.setattr(orch, "_prepare_code_review_followup", racing)
    with pytest.raises(OrchestratorError) as ei:
        if call == "next_round":
            await orch.next_round(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=rid,
                                  expected_round=1, wait_seconds=0)
        else:
            await orch.finalize_review(conversation_id="conv-cr", workspace_root=str(isolated_env), review_id=rid)
    assert ei.value.code == "INVALID_TRANSITION"
    with Ledger(str(tmp_path / "ledger.db")) as ledger:
        rev = ledger.get_review(rid)
        assert rev is not None and rev["status"] == "CANCELLED" and int(rev["round"]) == 1
        assert ledger.get_round(rid, 2) is None
