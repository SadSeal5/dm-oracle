"""The database: its indexes, reset, statistics and the check for an old schema."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from helpers import add_call, add_symbol, build_index
from oracle import store
from oracle.indexer import run_index


def test_the_schema_has_the_indexes_that_lookups_need(conn: sqlite3.Connection) -> None:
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
    paths = build_index(tmp_path, {"big.dm": big})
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
