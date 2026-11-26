"""Regression tests for the consolidated code-review fixes (B1-B2, M1-M20, N1-N16).

Each test pins one reviewed defect: the behaviour now guaranteed, so a future
refactor cannot silently reintroduce it.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from helpers import add_call, add_symbol
from oracle import context, embed, indexer, query, store
from oracle.config import RepoPaths
from oracle.indexer import ensure_fresh, run_index
from oracle.resolve import resolve_all


def _write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(tmp_path: Path) -> RepoPaths:
    return RepoPaths.discover(tmp_path)


def _indexed(tmp_path: Path, files: dict[str, str]) -> RepoPaths:
    for name, text in files.items():
        _write(tmp_path, name, text)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)
    return paths


def _rows(paths: RepoPaths, sql: str, params: tuple = ()) -> list[tuple]:
    conn = store.connect(paths.db_path)
    try:
        return [tuple(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def _resolution(paths: RepoPaths, raw: str) -> list[tuple[str | None, str]]:
    return _rows(
        paths,
        "SELECT callee_path, resolution FROM calls WHERE callee_raw = ?",
        (raw,),
    )


# --- B1: ORACLE_AUTO_REFRESH must fire on the documented CLI entry point ----


def test_cli_mcp_passes_none_without_the_flag_and_false_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("mcp")
    from typer.testing import CliRunner

    from oracle import mcp_server
    from oracle.cli import app

    _write(tmp_path, "code/a.dm", "/obj/thing\n\tvar/x = 1\n")
    run_index(_repo(tmp_path), quiet=True)

    captured: list = []

    class _FakeServer:
        def run(self, transport: str) -> None:  # pragma: no cover - stub
            return None

    def fake_create_server(paths, auto_refresh=None):
        captured.append(auto_refresh)
        return _FakeServer()

    monkeypatch.setattr(mcp_server, "create_server", fake_create_server)
    monkeypatch.delenv("ORACLE_AUTO_REFRESH", raising=False)

    runner = CliRunner()
    # No flag: None is passed so the environment variable decides.
    assert runner.invoke(app, ["-r", str(tmp_path), "mcp"]).exit_code == 0
    assert captured[-1] is None
    # Explicit flag: forced off, the env var is not consulted.
    assert runner.invoke(app, ["-r", str(tmp_path), "mcp", "--no-auto-refresh"]).exit_code == 0
    assert captured[-1] is False


def test_env_var_disables_auto_refresh_when_the_flag_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("mcp")
    import asyncio

    from oracle.mcp_server import create_server

    source = "/obj/item/thing\n\tvar/name = \"thing\"\n\n/obj/item/thing/proc/base()\n\treturn\n"
    _write(tmp_path, "code/a.dm", source)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)
    _write(
        tmp_path,
        "code/a.dm",
        source + "/obj/item/thing/proc/added_later()\n\treturn\n",
    )

    def find(server, pattern: str) -> list:
        result = asyncio.run(server.call_tool("oracle_find", {"pattern": pattern}))
        return json.loads(result.content[0].text)

    # Env opt-out, no flag: the stale index is answered as-is.
    monkeypatch.setenv("ORACLE_AUTO_REFRESH", "0")
    assert find(create_server(paths, auto_refresh=None), "added_later") == []

    # Env opt-in: the edit is picked up before answering.
    monkeypatch.setenv("ORACLE_AUTO_REFRESH", "1")
    hits = find(create_server(paths, auto_refresh=None), "added_later")
    assert [hit["path"] for hit in hits] == ["/obj/item/thing/proc/added_later"]


# --- B2: a crash between file writes and resolve_all is retried --------------

RESOLVABLE_SOURCE = (
    "/proc/helper()\n"
    "\treturn\n"
    "\n"
    "/obj/thing/proc/go()\n"
    "\thelper()\n"
)


def test_ensure_fresh_retries_resolution_when_needs_resolve_is_set(tmp_path: Path) -> None:
    paths = _indexed(tmp_path, {"code/a.dm": RESOLVABLE_SOURCE})
    assert _resolution(paths, "helper") == [("/proc/helper", "global")]

    # Simulate a crash after the file-write commit but before resolve_all:
    # the fingerprint matches, yet the flag says the graph is stale.
    conn = store.connect(paths.db_path)
    store.set_meta(conn, "needs_resolve", "1")
    conn.execute("UPDATE calls SET callee_path = NULL, resolution = 'unresolved'")
    conn.commit()
    conn.close()

    report = ensure_fresh(paths)
    # The fast path must NOT return None: the flag forces a re-resolve.
    assert report is not None
    assert _resolution(paths, "helper") == [("/proc/helper", "global")]
    conn = store.connect(paths.db_path)
    try:
        assert store.get_meta(conn, "needs_resolve") == "0"
    finally:
        conn.close()


# --- M3: a concurrent writer's rows are not duplicated ------------------------


def test_ensure_fresh_skips_a_file_a_concurrent_writer_already_indexed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "/obj/item/thing\n\tvar/name = \"thing\"\n"
    _write(tmp_path, "code/a.dm", source)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    new_source = source + "/obj/item/thing/proc/added()\n\treturn\n"
    _write(tmp_path, "code/a.dm", new_source)
    run_index(paths, quiet=True)  # "concurrent writer" already indexed the edit

    conn = store.connect(paths.db_path)
    file_row = conn.execute("SELECT id FROM files WHERE path = 'code/a.dm'").fetchone()
    symbols_before = conn.execute("SELECT COUNT(*) AS n FROM symbols").fetchone()["n"]
    conn.close()

    calls = {"n": 0}
    real_index_one = indexer._index_one

    def spy(*args, **kwargs):
        calls["n"] += 1
        return real_index_one(*args, **kwargs)

    monkeypatch.setattr(indexer, "_index_one", spy)
    # The walk sees a stale fingerprint (as if read before the other writer)...
    monkeypatch.setattr(
        indexer,
        "_existing_files",
        lambda conn: {
            "code/a.dm": {
                "id": file_row["id"],
                "sha1": "stale",
                "mtime": 0.0,
                "size": -1,
            }
        },
    )

    report = ensure_fresh(paths)
    # ...but inside the write lock the sha1 matches, so nothing is rewritten.
    assert calls["n"] == 0
    assert report is not None and report.files_indexed == 0
    conn = store.connect(paths.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) AS n FROM files").fetchone()["n"] == 1
        assert conn.execute("SELECT COUNT(*) AS n FROM symbols").fetchone()["n"] == symbols_before
    finally:
        conn.close()


# --- M6: nested istype narrows to the innermost type --------------------------


def test_nested_istype_uses_the_innermost_narrowing(tmp_path: Path) -> None:
    source = (
        "/obj/item/proc/attack_self(mob/user)\n"
        "\treturn\n"
        "\n"
        "/obj/item/sword\n"
        "\n"
        "/obj/item/sword/proc/force_task(mob/user)\n"
        "\treturn\n"
        "\n"
        "/mob/living/carbon/proc/go(mob/user)\n"
        "\tvar/target = user\n"
        "\tif(istype(target, /obj/item))\n"
        "\t\tif(istype(target, /obj/item/sword))\n"
        "\t\t\ttarget.force_task(user)\n"
        "\treturn\n"
    )
    paths = _indexed(tmp_path, {"code/nested.dm": source})
    # The inner block narrows to /obj/item/sword, which defines force_task;
    # the outer /obj/item narrowing would leave the call unresolved.
    assert ("/obj/item/sword/proc/force_task", "receiver") in _resolution(
        paths, "target.force_task"
    )


# --- N1: `! istype` with a space still invalidates the narrowing ---------------


def test_negated_istype_with_a_space_does_not_narrow(tmp_path: Path) -> None:
    source = (
        "/obj/item/proc/attack_self(mob/user)\n"
        "\treturn\n"
        "\n"
        "/mob/living/carbon/proc/check(mob/user)\n"
        "\tvar/target = user\n"
        "\tif(! istype(target, /obj/item))\n"
        "\t\ttarget.attack_self(user)\n"
        "\treturn\n"
    )
    paths = _indexed(tmp_path, {"code/neg.dm": source})
    assert _rows(paths, "SELECT * FROM narrowings") == []


# --- M7: CALLBACK/INVOKE handlers compose with their receiver -----------------


def test_callback_handler_composes_with_the_receiver(tmp_path: Path) -> None:
    source = (
        "/obj/machinery/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/turf/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/mob/living/proc/schedule()\n"
        "\tvar/obj/machinery/machine\n"
        "\taddtimer(CALLBACK(machine, PROC_REF(handler)), 5)\n"
        "\taddtimer(CALLBACK(machine, .handler), 5)\n"
        "\taddtimer(CALLBACK(machine, \"handler\"), 5)\n"
        "\treturn\n"
    )
    paths = _indexed(tmp_path, {"code/cb.dm": source})

    # Every form composes to `machine.handler`, which resolves through the
    # var's declared type — a bare `handler` would be ambiguous (two procs).
    edges = _resolution(paths, "machine.handler")
    assert len(edges) == 3
    assert all(path == "/obj/machinery/proc/handler" for path, _ in edges)
    # No bare-name edge is created for the handler.
    assert _rows(paths, "SELECT * FROM calls WHERE callee_raw = 'handler'") == []


# --- M8: guessed (ambiguous) handlers are not linked to emissions --------------


def test_ambiguous_signal_handler_is_not_linked(tmp_path: Path) -> None:
    source = (
        "#define COMSIG_AMBIG \"comsig_ambig\"\n"
        "#define COMSIG_SURE \"comsig_sure\"\n"
        "\n"
        "/obj/machinery/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/turf/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/proc/sure_handler()\n"
        "\treturn\n"
        "\n"
        "/datum/proc/register()\n"
        "\tRegisterSignal(src, COMSIG_AMBIG, PROC_REF(handler))\n"
        "\tRegisterSignal(src, COMSIG_SURE, PROC_REF(sure_handler))\n"
        "\tSEND_SIGNAL(src, COMSIG_AMBIG)\n"
        "\tSEND_SIGNAL(src, COMSIG_SURE)\n"
        "\treturn\n"
    )
    paths = _indexed(tmp_path, {"code/amb.dm": source})

    # The ambiguous handler is recorded but not resolved to a path...
    rows = _rows(
        paths, "SELECT signal, handler_path FROM signals WHERE kind = 'register'"
    )
    by_signal = dict(rows)
    assert by_signal["COMSIG_AMBIG"] is None
    assert by_signal["COMSIG_SURE"] == "/proc/sure_handler"

    # ...so its emission gets no synthetic edge, while the confident one does.
    synthetic = _rows(
        paths,
        "SELECT callee_raw, callee_path, synthetic FROM calls WHERE synthetic = 1",
    )
    assert ("COMSIG_AMBIG", None, 1) not in synthetic
    assert ("COMSIG_SURE", "/proc/sure_handler", 1) in synthetic


# --- M9: member-form RegisterSignal + string-literal signal aliasing -----------


def test_member_form_register_and_string_signal_alias(tmp_path: Path) -> None:
    source = (
        "#define COMSIG_HIT \"comsig_hit\"\n"
        "\n"
        "/datum/proc/on_hit()\n"
        "\treturn\n"
        "\n"
        "/datum/proc/register()\n"
        "\tsrc.RegisterSignal(COMSIG_HIT, PROC_REF(on_hit))\n"
        "\tSEND_SIGNAL(src, \"comsig_hit\")\n"
        "\treturn\n"
    )
    paths = _indexed(tmp_path, {"code/member.dm": source})

    # The member-form macro is consumed, not stored as a plain call.
    raws = {row[0] for row in _rows(paths, "SELECT callee_raw FROM calls")}
    assert not any("registersignal" in raw.lower() for raw in raws)

    # The registration edge to the handler exists.
    assert ("/datum/proc/on_hit", "signal") in _resolution(paths, "on_hit")

    # The emission written as the string value reaches the macro-named
    # registration through the #define alias.
    synthetic = _rows(
        paths,
        "SELECT callee_raw, callee_path FROM calls WHERE synthetic = 1",
    )
    assert ("comsig_hit", "/datum/proc/on_hit") in synthetic


# --- M17: `.()` is self-recursion, not a parent call in overrides -----------

DOT_PARENT_SOURCE = (
    "/obj/item/proc/base()\n"
    "\treturn\n"
    "\n"
    "/obj/item/sword/proc/base()\n"
    "\t.()\n"
    "\treturn\n"
)


def test_dot_self_call_resolves_to_self_and_breaks_parent_chain(tmp_path: Path) -> None:
    paths = _indexed(tmp_path, {"code/dot.dm": DOT_PARENT_SOURCE})
    conn = store.connect(paths.db_path)
    try:
        items = query.overrides(conn, "/obj/item/proc/base")
        assert [item.path for item in items] == ["/obj/item/sword/proc/base"]
        assert items[0].calls_parent is False
        assert items[0].breaks_chain is True
    finally:
        conn.close()
    assert _resolution(paths, ".") == [("/obj/item/sword/proc/base", "exact")]


# --- M20: `..()` resolves to the nearest ancestor that defines the proc --------


def test_parent_call_walks_to_the_nearest_defining_ancestor(tmp_path: Path) -> None:
    source = (
        "/obj/proc/foo()\n"
        "\treturn\n"
        "\n"
        "/obj/item\n"
        "\n"
        "/obj/item/sword/proc/foo()\n"
        "\t..()\n"
        "\treturn\n"
    )
    paths = _indexed(tmp_path, {"code/anc.dm": source})
    # /obj/item does not define foo; /obj does — the edge must skip to /obj.
    assert ("/obj/proc/foo", "inherited") in _resolution(paths, "..")


# --- M2: synthetic edges are distinguishable at the read API -------------------


def test_call_edges_carry_kind_and_synthetic(tmp_path: Path) -> None:
    from oracle.query import callers

    source = (
        "#define COMSIG_X \"comsig_x\"\n"
        "\n"
        "/datum/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/datum/proc/register()\n"
        "\tRegisterSignal(src, COMSIG_X, PROC_REF(handler))\n"
        "\tSEND_SIGNAL(src, COMSIG_X)\n"
        "\treturn\n"
    )
    paths = _indexed(tmp_path, {"code/edges.dm": source})
    conn = store.connect(paths.db_path)
    try:
        edges = callers(conn, "/datum/proc/handler")
        by_raw = {e.callee_raw: e for e in edges if e.caller_path == "/datum/proc/register"}
        # The registration edge is a real, written call site.
        reg = by_raw["handler"]
        assert reg.kind == "signal" and reg.synthetic == 0
        # The emission edge is synthetic and still marked as signal kind.
        emit = by_raw["COMSIG_X"]
        assert emit.kind == "signal" and emit.synthetic == 1
    finally:
        conn.close()


# --- M10: re-indexing marks embeddings dirty until `oracle embed` re-runs ------


def test_embeddings_dirty_flag_gates_semantic_search(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    np = pytest.importorskip("numpy")

    def fake_encode(self, texts, batch_size=256):
        return np.tile(np.array([[1.0, 0.0]], dtype=np.float32), (len(texts), 1))

    monkeypatch.setattr(embed.Embedder, "encode", fake_encode)
    embed._CACHE.clear()

    file_id = store.insert_file(conn, "code/test.dm", 10, "abc", 0.0)
    sym = add_symbol(conn, file_id, "proc", "/proc/helper")
    conn.execute(
        "INSERT INTO symbols_fts(rowid, path, name, signature, doc, body) "
        "VALUES(?, '/proc/helper', 'helper', '', '', 'return')",
        (sym,),
    )
    conn.commit()

    assert embed.build_embeddings(conn, model_name="fake", quiet=True) == 1
    assert embed.has_embeddings(conn) is True
    assert store.get_meta(conn, "embeddings_dirty") == "0"

    # A re-index replaces symbol ids: vectors are stale until re-embedded.
    store.set_meta(conn, "embeddings_dirty", "1")
    conn.commit()
    assert embed.has_embeddings(conn) is False

    # Re-embedding clears the flag.
    embed.build_embeddings(conn, model_name="fake", quiet=True)
    assert store.get_meta(conn, "embeddings_dirty") == "0"
    assert embed.has_embeddings(conn) is True
    embed._CACHE.clear()


def test_ensure_fresh_sets_embeddings_dirty_when_files_change(tmp_path: Path) -> None:
    source = "/obj/item/thing\n\tvar/name = \"thing\"\n"
    _write(tmp_path, "code/a.dm", source)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        # The initial index write marks vectors stale (symbol ids are new).
        assert store.get_meta(conn, "embeddings_dirty") == "1"
    finally:
        conn.close()

    _write(tmp_path, "code/a.dm", source + "/obj/item/thing/proc/added()\n\treturn\n")
    ensure_fresh(paths)
    conn = store.connect(paths.db_path)
    try:
        assert store.get_meta(conn, "embeddings_dirty") == "1"
        assert store.get_meta(conn, "needs_resolve") == "0"
    finally:
        conn.close()


# --- M11: the parent implementation is packed once per bundle ------------------

PARENT_DEDUP_SOURCE = (
    "/obj/item/thing\n"
    "\tvar/force = 5\n"
    "\n"
    "/obj/item/thing/proc/base(mob/user)\n"
    "\treturn\n"
    "\n"
    "/obj/item/thing/sword/proc/base(mob/user)\n"
    "\t..()\n"
    "\treturn\n"
    "\n"
    "/obj/item/thing/shield/proc/base(mob/user)\n"
    "\t..()\n"
    "\treturn\n"
)


def test_parent_implementation_extra_is_packed_once_for_a_shared_base(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "code/dedup.dm", PARENT_DEDUP_SOURCE)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    try:
        bundle = context.ContextBundle(query="dedup", budget=24_000)
        for proc_path in (
            "/obj/item/thing/sword/proc/base",
            "/obj/item/thing/shield/proc/base",
        ):
            hit = query.get_symbol(conn, proc_path)[0]
            bundle.blocks.append(
                context.ContextBlock(
                    title=proc_path,
                    symbol=hit,
                    source=query.source_span(paths.root, hit),
                    reason="seed",
                )
            )
        context._enrich_blocks(conn, paths.root, bundle, {})
    finally:
        conn.close()

    with_parent = [
        block
        for block in bundle.blocks
        if any(title.startswith("Parent implementation") for title, _ in block.extras)
    ]
    # Both overrides call ..() on the same base, but the parent body is
    # emitted as an extra only once.
    assert len(with_parent) == 1
    title, text = next(
        extra
        for block in with_parent
        for extra in block.extras
        if extra[0].startswith("Parent implementation")
    )
    assert "/obj/item/thing/proc/base" in title
    assert "return" in text


# --- M14: a missing base proc is a distinct "not found" answer -----------------


def test_overrides_command_exits_2_for_a_missing_base(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from oracle.cli import app

    _write(tmp_path, "code/a.dm", "/obj/item/thing/proc/base()\n\treturn\n")
    run_index(_repo(tmp_path), quiet=True)

    runner = CliRunner()
    result = runner.invoke(app, ["-r", str(tmp_path), "overrides", "/nope/proc/base"])
    assert result.exit_code == 2
    assert "not found" in result.output


def test_mcp_overrides_reports_not_found(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    import asyncio

    from oracle.mcp_server import create_server

    _write(tmp_path, "code/a.dm", "/obj/item/thing/proc/base()\n\treturn\n")
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    server = create_server(paths, auto_refresh=False)
    result = asyncio.run(
        server.call_tool("oracle_overrides", {"symbol_path": "/nope/proc/base"})
    )
    payload = json.loads(result.content[0].text)
    assert payload == {"error": "not found: /nope/proc/base"}


# --- M19: oracle_ci honors depth 0 like the CLI --------------------------------


def test_mcp_ci_with_depth_zero_skips_expansion(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    import asyncio

    from oracle.mcp_server import create_server

    _write(tmp_path, "code/a.dm", "/obj/item/thing/proc/base()\n\treturn\n")
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    server = create_server(paths, auto_refresh=False)
    # tmp_path is not a git repo, so the diff fails and the tool answers with
    # the error object at depth 0 as well — never a traceback.
    result = asyncio.run(server.call_tool("oracle_ci", {"base": "HEAD", "depth": 0}))
    payload = json.loads(result.content[0].text)
    assert "error" in payload


# --- M1: cross-fork connections refuse an old schema ---------------------------


def test_other_conn_raises_schema_mismatch(tmp_path: Path) -> None:
    from oracle.cli import _other_conn

    other = tmp_path / "other"
    _write(other, "code/a.dm", "/obj/thing\n\tvar/x = 1\n")
    run_index(_repo(other), quiet=True)

    conn = store.connect(RepoPaths.discover(other).db_path)
    store.set_meta(conn, "schema_version", "5")
    conn.commit()
    conn.close()

    with pytest.raises(store.SchemaMismatch):
        _other_conn(other)


def test_diff_command_fails_hard_on_an_old_other_index(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from oracle.cli import app

    left = tmp_path / "left"
    right = tmp_path / "right"
    for root in (left, right):
        _write(root, "code/a.dm", "/obj/thing\n\tvar/x = 1\n")
        run_index(_repo(root), quiet=True)

    conn = store.connect(RepoPaths.discover(right).db_path)
    store.set_meta(conn, "schema_version", "5")
    conn.commit()
    conn.close()

    runner = CliRunner()
    result = runner.invoke(app, ["-r", str(left), "diff", str(right), "--json"])
    assert result.exit_code == 2
    # stdout stays machine-parseable (empty); the hint went to stderr.
    assert result.stdout.strip() == ""


# --- M18: stats() reports the v6 tables ----------------------------------------


def test_stats_includes_signals_narrowings_and_synthetic_calls(
    conn: sqlite3.Connection,
) -> None:
    file_id = store.insert_file(conn, "code/test.dm", 10, "abc", 0.0)
    sym = add_symbol(conn, file_id, "proc", "/datum/proc/go", parent="/datum")
    store.insert_signals(
        conn,
        [
            store.SignalRow(
                file_id=file_id,
                kind="register",
                signal="COMSIG_X",
                target_raw="src",
                handler_raw="handler",
                handler_path=None,
                caller_symbol_id=sym,
                line=1,
                col=1,
            )
        ],
    )
    store.insert_narrowings(
        conn, [(file_id, "/datum/proc/go", "target", "/obj/item", 2, 4)]
    )
    add_call(conn, file_id, sym, "helper")
    store.insert_calls(
        conn,
        [
            store.CallRow(
                caller_symbol_id=sym,
                file_id=file_id,
                callee_raw="COMSIG_X",
                callee_path="/datum/proc/handler",
                resolution="signal",
                kind="signal",
                line=2,
                col=1,
                synthetic=1,
            )
        ],
    )
    conn.commit()

    stats = store.stats(conn)
    assert stats["signals"] == 1
    assert stats["narrowings"] == 1
    assert stats["calls"] == 2
    assert stats["calls_synthetic"] == 1


# --- N16: a legacy database without schema_version is reported as v0 ------------


def test_is_old_index_detects_a_legacy_database() -> None:
    fresh = sqlite3.connect(":memory:")
    fresh.row_factory = sqlite3.Row
    try:
        assert store.is_old_index(fresh) is None
        store.init_schema(fresh)
        assert store.is_old_index(fresh) is None
    finally:
        fresh.close()

    legacy = sqlite3.connect(":memory:")
    legacy.row_factory = sqlite3.Row
    try:
        # Tables exist but no schema_version row: a pre-versioning index.
        legacy.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT)")
        assert store.is_old_index(legacy) == 0
    finally:
        legacy.close()


def test_resolve_all_keeps_handler_links_on_rerun(tmp_path: Path) -> None:
    """Idempotence guard for the M8 linking change: confident handlers stay."""
    source = (
        "#define COMSIG_X \"comsig_x\"\n"
        "\n"
        "/datum/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/datum/proc/register()\n"
        "\tRegisterSignal(src, COMSIG_X, PROC_REF(handler))\n"
        "\tSEND_SIGNAL(src, COMSIG_X)\n"
        "\treturn\n"
    )
    paths = _indexed(tmp_path, {"code/idem.dm": source})
    conn = store.connect(paths.db_path)
    try:
        resolve_all(conn)
        resolve_all(conn)
        conn.commit()
    finally:
        conn.close()
    assert _rows(
        paths, "SELECT COUNT(*) FROM calls WHERE synthetic = 1"
    ) == [(1,)]
    assert _rows(
        paths,
        "SELECT handler_path FROM signals WHERE kind = 'register'",
    ) == [("/datum/proc/handler",)]
