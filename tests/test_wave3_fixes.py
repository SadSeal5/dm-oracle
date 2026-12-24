"""Regression tests for Wave 3 performance, signal gating, CI/context accuracy, and CLI/MCP parity."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import types
from pathlib import Path

import numpy as np
import pytest
from typer.testing import CliRunner

from helpers import add_call, add_symbol
from oracle import ci, context, embed, eval as eval_mod, multi, query, store
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
runner = CliRunner()


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


# --- 1. store.py: indexes and reset() VACUUM/auto_vacuum --------------------


def test_store_adds_wave3_indexes_and_keeps_schema_current(conn: sqlite3.Connection) -> None:
    assert store.SCHEMA_VERSION == 18
    indexes = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert "idx_defines_file" in indexes
    assert "idx_symbols_name_nocase" in indexes


def test_store_reset_is_transactional_and_a_forced_rebuild_frees_pages(tmp_path: Path) -> None:
    # In-memory DB reset must succeed, and roll back like any other write.
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    store.init_schema(mem)
    file_id = store.insert_file(mem, "a.dm", 1, "sha", 0.0)
    add_symbol(mem, file_id, "proc", "/proc/x")
    mem.commit()
    store.reset(mem)
    assert store.schema_version(mem) == store.SCHEMA_VERSION
    assert mem.execute("SELECT COUNT(*) FROM symbols").fetchone()[0] == 0
    mem.rollback()
    assert mem.execute("SELECT COUNT(*) FROM symbols").fetchone()[0] == 1
    mem.close()

    # A new index starts in INCREMENTAL auto_vacuum; a forced rebuild of a
    # smaller tree hands the surplus pages back after it commits.
    big = "".join(f"/proc/p_{idx}()\n\treturn {'x' * 200}\n" for idx in range(500))
    (tmp_path / "big.dm").write_text(big, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    size_before = paths.db_path.stat().st_size
    conn.close()

    (tmp_path / "big.dm").write_text("/proc/p_0()\n\treturn\n", encoding="utf-8")
    run_index(paths, force=True, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2  # INCREMENTAL
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
        assert paths.db_path.stat().st_size < size_before
        assert store.schema_version(conn) == store.SCHEMA_VERSION
    finally:
        conn.close()


# --- 2. query.py: single-query overrides, callers/callees file, FTS, hybrid -


def test_overrides_uses_inline_exists_without_n_plus_1(conn: sqlite3.Connection) -> None:
    fid = store.insert_file(conn, "code/ov.dm", 100, "sha", 0.0)
    add_symbol(conn, fid, "type", "/obj/item")
    add_symbol(conn, fid, "proc", "/obj/item/proc/act", parent="/obj/item", start_line=1)
    add_symbol(conn, fid, "type", "/mob")
    add_symbol(conn, fid, "proc", "/mob/proc/act", parent="/mob", start_line=50)

    inherits = []
    for idx in range(10):
        tpath = f"/obj/item/sub_{idx}"
        add_symbol(conn, fid, "type", tpath, parent="/obj/item")
        inherits.append((tpath, "/obj/item", 0))
        pid = add_symbol(
            conn, fid, "proc", f"{tpath}/proc/act", parent=tpath, start_line=10 + idx
        )
        if idx % 2 == 0:
            add_call(conn, fid, pid, "..", line=10 + idx)
    store.insert_inherits(conn, fid, inherits)
    conn.commit()

    traced: list[str] = []
    conn.set_trace_callback(traced.append)
    try:
        items = query.overrides(conn, "/obj/item/proc/act")
    finally:
        conn.set_trace_callback(None)

    assert len(items) == 10
    assert all(item.path.startswith("/obj/item/sub_") for item in items)
    for idx in range(10):
        item = next(x for x in items if x.path == f"/obj/item/sub_{idx}/proc/act")
        assert item.calls_parent is (idx % 2 == 0)
        assert item.breaks_chain is (idx % 2 != 0)
    assert not any("WHERE caller_symbol_id =" in sql for sql in traced)
    assert len([sql for sql in traced if "FROM calls" in sql]) == 1


def test_callers_and_callees_include_file_for_top_level_calls(conn: sqlite3.Connection) -> None:
    fid_a = store.insert_file(conn, "code/a.dm", 10, "sha_a", 0.0)
    fid_b = store.insert_file(conn, "code/b.dm", 10, "sha_b", 0.0)
    target = add_symbol(conn, fid_a, "proc", "/proc/target", start_line=1)
    caller = add_symbol(conn, fid_b, "proc", "/proc/caller", start_line=5)
    # Top-level call (`caller_symbol_id=None`) in file a.dm at line 9
    add_call(conn, fid_a, None, "target", line=9)
    # Proc call in file b.dm at line 6
    add_call(conn, fid_b, caller, "target", line=6)
    conn.execute("UPDATE calls SET callee_path = '/proc/target'")
    conn.commit()

    edges = query.callers(conn, "/proc/target")
    assert [(e.caller_path, e.caller_file, e.line) for e in edges] == [
        (None, "code/a.dm", 9),
        ("/proc/caller", "code/b.dm", 6),
    ]
    callees = query.callees(conn, caller)
    assert len(callees) == 1
    assert callees[0].caller_file == "code/b.dm"
    assert target > 0


def test_search_text_operational_error_fallback_tries_or_tokens_first(
    conn: sqlite3.Connection,
) -> None:
    fid = store.insert_file(conn, "code/fts.dm", 20, "sha", 0.0)
    sym = add_symbol(conn, fid, "proc", "/proc/plasma_fire", start_line=1)
    store.insert_fts(
        conn, sym, "/proc/plasma_fire", "plasma_fire", "plasma_fire()", None,
        "ignites plasma gas and triggers fire alarm",
    )
    conn.commit()

    # "plasma:alarm" triggers FTS5 OperationalError (no column `plasma`), so
    # fallback joins content tokens with OR instead of quoting the literal string.
    hits = query.search_text(conn, "plasma:alarm")
    assert [hit.path for hit, _snip in hits] == ["/proc/plasma_fire"]

    # Punctuation-only query has no content tokens -> falls back to safe quoting.
    assert query.search_text(conn, "???") == []


def test_hybrid_search_deduplicates_find_patterns(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    fid = store.insert_file(conn, "code/h.dm", 10, "sha", 0.0)
    sym = add_symbol(conn, fid, "proc", "/proc/explosion", start_line=1)
    store.insert_fts(conn, sym, "/proc/explosion", "explosion", "explosion()", None, "boom")
    conn.commit()

    called: list[str] = []
    real_find = query.find

    def spy_find(c, pattern, kind=None, limit=50):
        called.append(pattern)
        return real_find(c, pattern, kind=kind, limit=limit)

    monkeypatch.setattr(query, "find", spy_find)
    hits = query.hybrid_search(conn, "explosion")
    assert [h.path for h in hits] == ["/proc/explosion"]
    assert [p.lower() for p in called] == ["explosion"]


# --- 3. embed.py: model cache & PRAGMA data_version cache key ---------------


def test_embedder_caches_model_across_instances(monkeypatch: pytest.MonkeyPatch) -> None:
    embed._MODEL_CACHE.clear()
    load_calls: list[str] = []

    class FakeStaticModel:
        dim = 2

        @classmethod
        def from_pretrained(cls, name: str):
            load_calls.append(name)
            return cls()

        def encode(self, batch: list[str]):
            return [[1.0, 0.0] for _ in batch]

    fake_mod = types.ModuleType("model2vec")
    fake_mod.StaticModel = FakeStaticModel  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "model2vec", fake_mod)

    try:
        e1 = embed.Embedder("fake/model-a")
        e2 = embed.Embedder("fake/model-a")
        v1 = e1.encode(["hello"])
        v2 = e2.encode(["world"])
        assert v1.shape == (1, 2)
        assert v2.shape == (1, 2)
        assert load_calls == ["fake/model-a"]

        e3 = embed.Embedder("fake/model-b")
        e3.encode(["other"])
        assert load_calls == ["fake/model-a", "fake/model-b"]
    finally:
        embed._MODEL_CACHE.clear()


def test_cache_key_changes_when_external_writer_updates_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "wal.db"
    reader = store.connect(db_path)
    writer = store.connect(db_path)
    try:
        store.init_schema(reader)
        # Keep main db mtime frozen as seen by os.path.getmtime to prove
        # data_version alone invalidates the matrix cache under WAL.
        monkeypatch.setattr(os.path, "getmtime", lambda _p: 1000.0)

        key_before = embed._cache_key(reader, "m1")
        fid = store.insert_file(writer, "code/x.dm", 5, "sha", 0.0)
        add_symbol(writer, fid, "proc", "/proc/x")
        writer.commit()
        key_after = embed._cache_key(reader, "m1")

        assert key_before != key_after
    finally:
        writer.close()
        reader.close()


# --- 4. context.py: LRU cache, synthetic sort, single-word routing ----------


def test_context_word_bound_uses_lru_cache() -> None:
    assert hasattr(context._word_bound, "cache_info")
    assert context._word_bound.cache_info().maxsize == 4096
    assert not hasattr(context, "_WORD_RE_CACHE")
    p1 = context._word_bound("force")
    p2 = context._word_bound("force")
    assert p1 is p2


def test_context_prioritizes_direct_edges_over_synthetic_edges(tmp_path: Path) -> None:
    # Set up a target proc with a synthetic caller/callee at line 1 and a
    # direct caller/callee at line 20 so file-order alone would put synthetic first.
    _write(
        tmp_path,
        "code/a.dm",
        "/proc/syn_caller()\n\treturn\n"
        "/proc/syn_callee()\n\treturn\n"
        "/proc/target()\n\treturn\n"
        "/proc/direct_callee()\n\treturn\n"
        "/proc/direct_caller()\n\treturn\n",
    )
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        fid = conn.execute("SELECT id FROM files LIMIT 1").fetchone()["id"]
        ids = {
            r["path"]: r["id"]
            for r in conn.execute("SELECT id, path FROM symbols WHERE kind = 'proc'")
        }
        store.insert_calls(
            conn,
            [
                store.CallRow(ids["/proc/target"], fid, "SIG_A", "/proc/syn_callee", "signal", "signal", 1, 1, synthetic=1),
                store.CallRow(ids["/proc/target"], fid, "direct_callee", "/proc/direct_callee", "global", "call", 20, 1, synthetic=0),
                store.CallRow(ids["/proc/syn_caller"], fid, "SIG_B", "/proc/target", "signal", "signal", 1, 1, synthetic=1),
                store.CallRow(ids["/proc/direct_caller"], fid, "target", "/proc/target", "global", "call", 20, 1, synthetic=0),
            ],
        )
        conn.commit()

        sym_bundle = context.build_symbol_context(conn, tmp_path, "/proc/target")
        sym_paths = [b.symbol.path for b in sym_bundle.blocks]
        assert sym_paths.index("/proc/direct_callee") < sym_paths.index("/proc/syn_callee")
        assert sym_paths.index("/proc/direct_caller") < sym_paths.index("/proc/syn_caller")

        # Underscore query triggers query.find -> build_query_context expansion.
        _write(tmp_path, "code/b.dm", "/proc/target_proc()\n\treturn\n")
        run_index(paths, quiet=True)
        fid_b = conn.execute("SELECT id FROM files WHERE path = 'code/b.dm'").fetchone()["id"]
        tp_id = conn.execute("SELECT id FROM symbols WHERE path = '/proc/target_proc'").fetchone()["id"]
        store.insert_calls(
            conn,
            [
                store.CallRow(tp_id, fid_b, "SIG_C", "/proc/syn_callee", "signal", "signal", 1, 1, synthetic=1),
                store.CallRow(tp_id, fid_b, "direct_callee", "/proc/direct_callee", "global", "call", 20, 1, synthetic=0),
                store.CallRow(ids["/proc/syn_caller"], fid, "SIG_D", "/proc/target_proc", "signal", "signal", 1, 1, synthetic=1),
                store.CallRow(ids["/proc/direct_caller"], fid, "target_proc", "/proc/target_proc", "global", "call", 20, 1, synthetic=0),
            ],
        )
        conn.commit()

        q_bundle = context.build_query_context(conn, tmp_path, "target_proc", seed_limit=1)
        q_paths = [b.symbol.path for b in q_bundle.blocks]
        assert q_paths.index("/proc/direct_callee") < q_paths.index("/proc/syn_callee")
        assert q_paths.index("/proc/direct_caller") < q_paths.index("/proc/syn_caller")
    finally:
        conn.close()


def test_build_query_context_routes_single_word_nl_to_hybrid_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(
        tmp_path,
        "code/boom.dm",
        "/// Triggers an explosion.\n"
        "/atom/proc/ex_act(severity)\n\treturn\n"
        "/obj/item/proc/attack_hand(mob/user)\n\treturn\n",
    )
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        routes: list[str] = []
        real_find = query.find
        real_hybrid = query.hybrid_search

        def spy_find(*args, **kwargs):
            routes.append("find")
            return real_find(*args, **kwargs)

        def spy_hybrid(*args, **kwargs):
            routes.append("hybrid")
            return real_hybrid(*args, **kwargs)

        monkeypatch.setattr(query, "find", spy_find)
        monkeypatch.setattr(query, "hybrid_search", spy_hybrid)

        routes.clear()
        bundle_nl = context.build_query_context(conn, tmp_path, "explosion", expand=False)
        assert routes[0] == "hybrid"
        assert any(b.symbol.path == "/atom/proc/ex_act" for b in bundle_nl.blocks)

        routes.clear()
        context.build_query_context(conn, tmp_path, "attack_hand", expand=False)
        assert routes == ["find"]

        routes.clear()
        context.build_query_context(conn, tmp_path, "/atom/proc/ex_act", expand=False)
        assert routes == ["find"]
    finally:
        conn.close()


# --- 5. ci.py: enclosing type suppression, expand synthetic/limit, analyze_diff ---


def test_changed_symbols_suppresses_enclosing_type_when_hunk_hits_child(
    conn: sqlite3.Connection,
) -> None:
    fid = store.insert_file(conn, "code/item.dm", 40, "sha", 0.0)
    add_symbol(conn, fid, "type", "/obj/item", start_line=1, end_line=35)
    add_symbol(conn, fid, "var", "/obj/item/var/force", parent="/obj/item", start_line=2, end_line=2)
    add_symbol(conn, fid, "proc", "/obj/item/proc/hit", parent="/obj/item", start_line=10, end_line=20)
    add_symbol(conn, fid, "verb", "/obj/item/verb/inspect", parent="/obj/item", start_line=25, end_line=30)
    conn.commit()

    # Hunk inside /obj/item/proc/hit only -> /obj/item must NOT be added.
    patch_proc = (
        "diff --git a/code/item.dm b/code/item.dm\n"
        "--- a/code/item.dm\n"
        "+++ b/code/item.dm\n"
        "@@ -12,1 +12,1 @@\n"
        "-old\n+new\n"
    )
    assert [h.path for h in ci.changed_symbols(conn, ci.parse_unified_diff(patch_proc))] == [
        "/obj/item/proc/hit"
    ]

    # Hunk inside /obj/item/verb/inspect only -> /obj/item must NOT be added.
    patch_verb = (
        "diff --git a/code/item.dm b/code/item.dm\n"
        "--- a/code/item.dm\n"
        "+++ b/code/item.dm\n"
        "@@ -26,1 +26,1 @@\n"
        "-old\n+new\n"
    )
    assert [h.path for h in ci.changed_symbols(conn, ci.parse_unified_diff(patch_verb))] == [
        "/obj/item/verb/inspect"
    ]

    # Hunk on var/force: with include_vars=True -> var only; with include_vars=False -> /obj/item.
    patch_var = (
        "diff --git a/code/item.dm b/code/item.dm\n"
        "--- a/code/item.dm\n"
        "+++ b/code/item.dm\n"
        "@@ -2,1 +2,1 @@\n"
        "-old\n+new\n"
    )
    assert [
        h.path for h in ci.changed_symbols(conn, ci.parse_unified_diff(patch_var), include_vars=True)
    ] == ["/obj/item/var/force"]
    assert [
        h.path for h in ci.changed_symbols(conn, ci.parse_unified_diff(patch_var), include_vars=False)
    ] == ["/obj/item"]


def test_ci_expand_include_synthetic_and_chunk_limit_break(conn: sqlite3.Connection) -> None:
    fid = store.insert_file(conn, "code/ci.dm", 1000, "sha", 0.0)
    _seed_id = add_symbol(conn, fid, "proc", "/proc/seed")
    real_caller = add_symbol(conn, fid, "proc", "/proc/real_caller")
    syn_caller = add_symbol(conn, fid, "proc", "/proc/syn_caller")
    store.insert_calls(
        conn,
        [
            store.CallRow(real_caller, fid, "seed", "/proc/seed", "global", "call", 1, 1, synthetic=0),
            store.CallRow(syn_caller, fid, "SIG", "/proc/seed", "signal", "signal", 2, 1, synthetic=1),
        ],
    )
    conn.commit()

    seed_hit = query.get_symbol(conn, "/proc/seed")[0]
    with_syn = ci.expand(conn, [seed_hit], max_depth=1, include_synthetic=True)
    without_syn = ci.expand(conn, [seed_hit], max_depth=1, include_synthetic=False)
    assert set(with_syn) == {"/proc/real_caller", "/proc/syn_caller"}
    assert set(without_syn) == {"/proc/real_caller"}

    # Outer chunk loop must stop once limit is reached across >400 frontier items.
    type_id = add_symbol(conn, fid, "type", "/obj/many")
    assert type_id > 0
    big_seeds: list[query.SymbolHit] = []
    for idx in range(450):
        _mid = add_symbol(conn, fid, "proc", f"/obj/many/proc/m_{idx}", parent="/obj/many")
        top = add_symbol(conn, fid, "proc", f"/proc/top_{idx}")
        store.insert_calls(
            conn,
            [store.CallRow(top, fid, f"m_{idx}", f"/obj/many/proc/m_{idx}", "global", "call", idx + 1, 1)],
        )
        big_seeds.append(query.get_symbol(conn, f"/obj/many/proc/m_{idx}")[0])
    conn.commit()

    executed_sql: list[str] = []
    conn.set_trace_callback(executed_sql.append)
    try:
        limited = ci.expand(conn, big_seeds, max_depth=1, limit=5)
    finally:
        conn.set_trace_callback(None)

    assert len(limited) == 5
    expand_queries = [sql for sql in executed_sql if "FROM calls c JOIN symbols cs" in sql]
    assert len(expand_queries) == 1


# --- 6-8. CLI & MCP contract parity + multi.PortReport.to_dict ----------------


def test_multi_port_report_to_dict_respects_include_source(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    _write(tmp_path, "code/src.dm", "/proc/foo()\n\treturn 42\n")
    src = sqlite3.connect(":memory:")
    src.row_factory = sqlite3.Row
    store.init_schema(src)
    fid = store.insert_file(src, "code/src.dm", 2, "sha", 0.0)
    add_symbol(src, fid, "proc", "/proc/foo", signature="foo()", start_line=1, end_line=2, body_hash="h")
    src.commit()
    try:
        report = multi.port(conn, tmp_path, src, tmp_path, "/proc/foo", "upstream", "here")
        full = report.to_dict(include_source=True)
        stripped = report.to_dict(include_source=False)
        assert "return 42" in full["source_code"]
        assert stripped["source_code"] == ""
        assert full["status"] == "missing"
        assert full["source"]["path"] == "/proc/foo"
    finally:
        src.close()


def test_cli_stats_overrides_diff_port_ci_and_connection_cleanup(tmp_path: Path) -> None:
    left = tmp_path / "left"
    right = tmp_path / "right"
    _write(
        left,
        "code/a.dm",
        "/obj/item/proc/base()\n\treturn\n"
        "/obj/item/proc/left_only()\n\treturn\n"
        "/obj/item/proc/changed_proc()\n\treturn 1\n"
        "/obj/item/proc/old_name()\n\tvar/x = 1\n\treturn x\n",
    )
    _write(
        right,
        "code/a.dm",
        "/obj/item/proc/base()\n\treturn\n"
        "/obj/item/proc/right_only()\n\treturn 9\n"
        "/obj/item/proc/changed_proc(a)\n\treturn 2\n"
        "/obj/item/proc/new_name()\n\tvar/x = 1\n\treturn x\n",
    )
    run_index(RepoPaths.discover(left), quiet=True)
    run_index(RepoPaths.discover(right), quiet=True)

    # stats --json
    res_stats = runner.invoke(app, ["-r", str(left), "stats", "--json"])
    assert res_stats.exit_code == 0, res_stats.output
    stats_payload = json.loads(res_stats.stdout)
    assert stats_payload["files"] == 1
    assert stats_payload["embeddings"] == 0
    assert "by_kind" in stats_payload

    # overrides --json: missing -> exit 2 + JSON; empty -> exit 0 + []
    res_ov_missing = runner.invoke(app, ["-r", str(left), "overrides", "/nope/proc/x", "--json"])
    assert res_ov_missing.exit_code == 2
    assert json.loads(res_ov_missing.stdout) == {"error": "not found: /nope/proc/x"}

    res_ov_empty = runner.invoke(app, ["-r", str(left), "overrides", "/obj/item/proc/base", "--json"])
    assert res_ov_empty.exit_code == 0, res_ov_empty.output
    assert json.loads(res_ov_empty.stdout) == []

    # diff --json --only
    res_diff_missing = runner.invoke(
        app, ["-r", str(left), "diff", str(right), "--only", "missing", "--json"]
    )
    assert res_diff_missing.exit_code == 0, res_diff_missing.output
    diff_missing = json.loads(res_diff_missing.stdout)
    assert [r["path"] for r in diff_missing["only_right"]] == ["/obj/item/proc/right_only"]
    assert diff_missing["only_left"] == []
    assert diff_missing["changed"] == []
    assert diff_missing["renamed"] == []

    res_diff_extra = runner.invoke(
        app, ["-r", str(left), "diff", str(right), "--only", "extra", "--json"]
    )
    diff_extra = json.loads(res_diff_extra.stdout)
    assert [r["path"] for r in diff_extra["only_left"]] == ["/obj/item/proc/left_only"]
    assert diff_extra["only_right"] == []

    res_diff_all = runner.invoke(
        app, ["-r", str(left), "diff", str(right), "--only", "all", "--json"]
    )
    diff_all = json.loads(res_diff_all.stdout)
    assert len(diff_all["only_left"]) == 1
    assert len(diff_all["only_right"]) == 1
    assert len(diff_all["changed"]) == 1
    assert len(diff_all["renamed"]) == 1

    # port --json --no-source vs default
    res_port_src = runner.invoke(
        app, ["-r", str(left), "port", "/obj/item/proc/right_only", "--from", str(right), "--json"]
    )
    assert res_port_src.exit_code == 0, res_port_src.output
    assert "return 9" in json.loads(res_port_src.stdout)["source_code"]

    res_port_nosrc = runner.invoke(
        app,
        ["-r", str(left), "port", "/obj/item/proc/right_only", "--from", str(right), "--no-source", "--json"],
    )
    assert res_port_nosrc.exit_code == 0, res_port_nosrc.output
    assert json.loads(res_port_nosrc.stdout)["source_code"] == ""

    # Confirm DB connections were closed cleanly (WAL checkpoint/unlinkable after command)
    db_file = RepoPaths.discover(right).db_path
    wal_file = Path(f"{db_file}-wal")
    if wal_file.exists():
        # If any handle was leaked on Windows, unlink would raise PermissionError.
        assert not wal_file.exists() or os.access(db_file, os.W_OK)


def test_cli_ci_no_synthetic_excludes_signal_edges(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "code/sig.dm",
        "#define COMSIG_PING \"ping\"\n"
        "/datum/proc/target()\n\treturn\n"
        "/datum/proc/direct_caller()\n\ttarget()\n"
        "/datum/proc/signal_emitter()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(target))\n"
        "\tSEND_SIGNAL(src, COMSIG_PING)\n",
    )
    run_index(RepoPaths.discover(tmp_path), quiet=True)
    patch = tmp_path / "change.patch"
    patch.write_text(
        "diff --git a/code/sig.dm b/code/sig.dm\n"
        "--- a/code/sig.dm\n"
        "+++ b/code/sig.dm\n"
        "@@ -2,1 +2,1 @@\n"
        "-/datum/proc/target()\n+/datum/proc/target()\n",
        encoding="utf-8",
    )

    res_with = runner.invoke(app, ["-r", str(tmp_path), "ci", "--diff", str(patch), "--json"])
    assert res_with.exit_code == 0, res_with.output
    affected_with = {item["path"] for item in json.loads(res_with.stdout)["affected"]}
    assert affected_with == {"/datum/proc/direct_caller", "/datum/proc/signal_emitter"}

    # Wait: signal_emitter has BOTH a `signal` registration (synthetic=0) and
    # SEND_SIGNAL (synthetic=1). Test a pure synthetic emitter!
    _write(
        tmp_path,
        "code/sig.dm",
        "#define COMSIG_PING \"ping\"\n"
        "/datum/proc/target()\n\treturn\n"
        "/datum/proc/direct_caller()\n\ttarget()\n"
        "/datum/proc/registrar()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(target))\n"
        "/datum/proc/pure_emitter()\n\tSEND_SIGNAL(src, COMSIG_PING)\n",
    )
    run_index(RepoPaths.discover(tmp_path), quiet=True)

    res_syn = runner.invoke(app, ["-r", str(tmp_path), "ci", "--diff", str(patch), "--json"])
    affected_syn = {item["path"] for item in json.loads(res_syn.stdout)["affected"]}
    assert "/datum/proc/pure_emitter" in affected_syn

    res_nosyn = runner.invoke(
        app, ["-r", str(tmp_path), "ci", "--diff", str(patch), "--no-synthetic", "--json"]
    )
    assert res_nosyn.exit_code == 0, res_nosyn.output
    affected_nosyn = {item["path"] for item in json.loads(res_nosyn.stdout)["affected"]}
    assert "/datum/proc/direct_caller" in affected_nosyn
    assert "/datum/proc/pure_emitter" not in affected_nosyn


@needs_git
def test_mcp_port_ci_and_search_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("mcp")
    from oracle.mcp_server import create_server

    target = tmp_path / "target"
    source = tmp_path / "source"
    _write(
        target,
        "code/a.dm",
        "#define COMSIG_PING \"ping\"\n"
        "/// Base target.\n"
        "/datum/proc/target()\n\treturn\n"
        "/datum/proc/direct_caller()\n\ttarget()\n"
        "/datum/proc/registrar()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(target))\n"
        "/datum/proc/pure_emitter()\n\tSEND_SIGNAL(src, COMSIG_PING)\n",
    )
    _git(target, "init", "-q")
    _git(target, "add", ".")
    _git(
        target,
        "-c", "user.name=oracle", "-c", "user.email=oracle@example.invalid",
        "commit", "-q", "-m", "init",
    )
    target_paths = RepoPaths.discover(target)
    run_index(target_paths, quiet=True)

    # Edit target working tree without re-indexing to test stale_files and base_rev.
    _write(
        target,
        "code/a.dm",
        "#define COMSIG_PING \"ping\"\n"
        "/// Base target.\n"
        "/datum/proc/target()\n\treturn 1\n"
        "/datum/proc/direct_caller()\n\ttarget()\n"
        "/datum/proc/registrar()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(target))\n"
        "/datum/proc/pure_emitter()\n\tSEND_SIGNAL(src, COMSIG_PING)\n",
    )

    _write(source, "code/s.dm", "/datum/proc/upstream_only()\n\treturn 7\n")
    source_paths = RepoPaths.discover(source)
    run_index(source_paths, quiet=True)

    server = create_server(target_paths, auto_refresh=False)

    # 1. oracle_port missing source_root -> JSON error
    res_missing_root = asyncio.run(
        server.call_tool(
            "oracle_port",
            {"symbol_path": "/datum/proc/upstream_only", "source_root": str(tmp_path / "nope")},
        )
    )
    assert "error" in json.loads(res_missing_root.content[0].text)

    # 2. oracle_port old schema -> JSON error
    sconn = store.connect(source_paths.db_path)
    store.set_meta(sconn, "schema_version", "5")
    sconn.commit()
    sconn.close()
    res_old = asyncio.run(
        server.call_tool(
            "oracle_port",
            {"symbol_path": "/datum/proc/upstream_only", "source_root": str(source)},
        )
    )
    assert "schema v5" in json.loads(res_old.content[0].text)["error"]

    # Restore v6 and test happy path
    sconn = store.connect(source_paths.db_path)
    store.set_meta(sconn, "schema_version", str(store.SCHEMA_VERSION))
    sconn.commit()
    sconn.close()
    res_port = asyncio.run(
        server.call_tool(
            "oracle_port",
            {
                "symbol_path": "/datum/proc/upstream_only",
                "source_root": str(source),
                "include_source": True,
            },
        )
    )
    port_payload = json.loads(res_port.content[0].text)
    assert port_payload["status"] == "missing"
    assert "chain" not in port_payload

    # 3. The full chain, on request
    res_chain = asyncio.run(
        server.call_tool(
            "oracle_port",
            {"symbol_path": "/datum/proc/upstream_only", "source_root": str(source), "chain": True},
        )
    )
    assert json.loads(res_chain.content[0].text)["chain"]["not_followed"] == 0
    assert "return 7" in port_payload["source_code"]

    # 3. oracle_ci base_rev, stale_files, include_synthetic, unknown base_rev
    res_ci = asyncio.run(
        server.call_tool(
            "oracle_ci",
            {"base": "HEAD", "base_rev": "HEAD", "include_synthetic": False},
        )
    )
    ci_payload = json.loads(res_ci.content[0].text)
    assert ci_payload["base_rev"] == "HEAD"
    assert ci_payload["stale_files"] == ["code/a.dm"]
    affected_paths = {item["path"] for item in ci_payload["affected"]}
    assert "/datum/proc/direct_caller" in affected_paths
    assert "/datum/proc/pure_emitter" not in affected_paths

    res_ci_bad_rev = asyncio.run(
        server.call_tool("oracle_ci", {"base": "HEAD", "base_rev": "nonexistent-rev"})
    )
    assert "unknown git revision" in json.loads(res_ci_bad_rev.content[0].text)["error"]

    # 4. oracle_search unified schema across lexical and semantic paths
    expected_keys = {"path", "kind", "file", "line", "signature", "doc", "snippet"}
    res_lex = asyncio.run(server.call_tool("oracle_search", {"query_text": "target", "semantic": False}))
    lex_items = json.loads(res_lex.content[0].text)
    assert lex_items and set(lex_items[0]) == expected_keys

    def fake_encode(self, texts: list[str], batch_size: int = 256) -> np.ndarray:
        return np.tile(np.array([[1.0, 0.0]], dtype=np.float32), (len(texts), 1))

    monkeypatch.setattr(embed.Embedder, "encode", fake_encode)
    embed._CACHE.clear()
    tconn = store.connect(target_paths.db_path)
    embed.build_embeddings(tconn, model_name="fake-mcp", quiet=True)
    tconn.close()

    res_sem = asyncio.run(server.call_tool("oracle_search", {"query_text": "Base target", "semantic": True}))
    sem_items = json.loads(res_sem.content[0].text)
    assert sem_items and set(sem_items[0]) == expected_keys
    assert sem_items[0]["snippet"] == ""


# --- 9. eval.py & evals/ss13.json: EvalReport.by_mode and CLI breakdown -----


def test_eval_report_by_mode_and_cli_breakdown(tmp_path: Path) -> None:
    q_sym = eval_mod.Question(query="foo", expect=["/proc/foo"], mode="symbol")
    q_txt1 = eval_mod.Question(query="bar", expect=["/proc/bar"], mode="text")
    q_txt2 = eval_mod.Question(query="baz", expect=["/proc/baz"], mode="text")
    report = eval_mod.EvalReport(
        k=5,
        results=[
            eval_mod.Result(question=q_sym, ranked=["/proc/foo"], rank=1),
            eval_mod.Result(question=q_txt1, ranked=["/proc/other", "/proc/bar"], rank=2),
            eval_mod.Result(question=q_txt2, ranked=["/proc/other"], rank=None),
        ],
    )

    sym_report = report.by_mode("symbol")
    assert sym_report.k == 5
    assert sym_report.total == 1
    assert sym_report.hits == 1
    assert sym_report.recall_at_k == 1.0
    assert sym_report.mrr == 1.0
    assert sym_report.top1 == 1.0

    txt_report = report.by_mode("text")
    assert txt_report.total == 2
    assert txt_report.hits == 1
    assert txt_report.recall_at_k == 0.5
    assert txt_report.mrr == pytest.approx(0.25)
    assert txt_report.top1 == 0.0

    # CLI eval breakdown in text and --json modes
    _write(tmp_path, "code/e.dm", "/proc/foo()\n\treturn\n/proc/bar()\n\treturn\n")
    run_index(RepoPaths.discover(tmp_path), quiet=True)
    qfile = tmp_path / "qs.json"
    qfile.write_text(
        json.dumps([
            {"query": "foo", "expect": ["/proc/foo"], "mode": "symbol"},
            {"query": "bar", "expect": ["/proc/bar"], "mode": "text"},
        ]),
        encoding="utf-8",
    )
    res_text = runner.invoke(app, ["-r", str(tmp_path), "eval", "--file", str(qfile)])
    assert res_text.exit_code == 0, res_text.output
    assert "symbol" in res_text.output
    assert "text" in res_text.output

    res_json = runner.invoke(app, ["-r", str(tmp_path), "eval", "--file", str(qfile), "--json"])
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.stdout)
    assert payload["by_mode"]["symbol"]["total"] == 1
    assert payload["by_mode"]["text"]["total"] == 1


def test_ss13_eval_set_is_valid_and_expanded() -> None:
    ss13_path = Path(__file__).resolve().parent.parent / "evals" / "ss13.json"
    questions = eval_mod.load_questions(ss13_path)
    assert len(questions) == 40
    assert sum(1 for q in questions if q.mode == "symbol") == 6
    assert sum(1 for q in questions if q.mode == "text") == 34
