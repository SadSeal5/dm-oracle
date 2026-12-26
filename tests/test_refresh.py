"""An edit reaches the index: what a refresh picks up, keeps, retries and leaves alone."""

from __future__ import annotations

from pathlib import Path

import pytest

from helpers import build_index, resolution, write
from oracle import indexer, store
from oracle.config import RepoPaths
from oracle.indexer import ensure_fresh, run_index

SOURCE = (
    "/obj/item/thing\n"
    "\tvar/name = \"thing\"\n"
    "\n"
    "/obj/item/thing/proc/base()\n"
    "\treturn\n"
)


def test_ensure_fresh_is_a_noop_when_nothing_changed(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"code/a.dm": SOURCE})

    assert ensure_fresh(paths) is None


def test_ensure_fresh_picks_up_edits_and_deletions(tmp_path: Path) -> None:
    write(tmp_path, "code/a.dm", SOURCE)
    paths = build_index(tmp_path, {"code/b.dm": "/obj/item/other\n\tvar/x = 1\n"})

    write(tmp_path, "code/a.dm", SOURCE + "/obj/item/thing/proc/added()\n\treturn\n")
    (tmp_path / "code" / "b.dm").unlink()

    report = ensure_fresh(paths)
    assert report is not None
    assert report.files_indexed == 1
    assert report.files_removed == 1

    conn = store.connect(paths.db_path)
    try:
        assert conn.execute(
            "SELECT 1 FROM symbols WHERE path = '/obj/item/thing/proc/added'"
        ).fetchone()
        assert conn.execute(
            "SELECT 1 FROM symbols WHERE path = '/obj/item/other'"
        ).fetchone() is None
    finally:
        conn.close()

    # A second call is a no-op: the refresh is idempotent.
    assert ensure_fresh(paths) is None


def test_ensure_fresh_treats_a_touch_without_change_as_fresh(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"code/a.dm": SOURCE})

    # Rewrite the same content: mtime and size change, the SHA-1 does not.
    write(tmp_path, "code/a.dm", SOURCE)
    assert ensure_fresh(paths) is None

    conn = store.connect(paths.db_path)
    try:
        # The fingerprint was refreshed from the walk, so the stored size
        # matches the file on disk (not the in-memory string).
        size = conn.execute("SELECT size FROM files").fetchone()["size"]
        assert size == (tmp_path / "code" / "a.dm").stat().st_size
    finally:
        conn.close()


def test_ensure_fresh_rejects_an_old_schema(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"code/a.dm": SOURCE})

    conn = store.connect(paths.db_path)
    store.set_meta(conn, "schema_version", "2")
    conn.commit()
    conn.close()

    with pytest.raises(store.SchemaMismatch):
        ensure_fresh(paths)


# Built with TG_DEBUG defined, so the #ifndef branch is inactive and must stay out.
DEBUG_SOURCE = (
    "#ifndef TG_DEBUG\n"
    "/obj/item/proc/release_only()\n"
    "\treturn 1\n"
    "#endif\n"
    "/obj/item/proc/always()\n"
    "\treturn 2\n"
)


def _has(paths: RepoPaths, proc_path: str) -> bool:
    conn = store.connect(paths.db_path)
    try:
        return conn.execute("SELECT 1 FROM symbols WHERE path = ?", (proc_path,)).fetchone() is not None
    finally:
        conn.close()


def test_a_full_build_excludes_the_inactive_branch(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"a.dm": DEBUG_SOURCE}, defines={"TG_DEBUG": "1"})
    assert not _has(paths, "/obj/item/proc/release_only")
    assert _has(paths, "/obj/item/proc/always")


def test_refresh_after_an_edit_keeps_the_branch_excluded(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"a.dm": DEBUG_SOURCE}, defines={"TG_DEBUG": "1"})

    (tmp_path / "a.dm").write_text(DEBUG_SOURCE + "\n// edited\n", encoding="utf-8")
    ensure_fresh(paths, quiet=True)
    assert not _has(paths, "/obj/item/proc/release_only")
    assert _has(paths, "/obj/item/proc/always")


RESOLVABLE_SOURCE = (
    "/proc/helper()\n"
    "\treturn\n"
    "\n"
    "/obj/thing/proc/go()\n"
    "\thelper()\n"
)


def test_ensure_fresh_retries_resolution_when_needs_resolve_is_set(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"code/a.dm": RESOLVABLE_SOURCE})
    assert resolution(paths, "helper") == [("/proc/helper", "global")]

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
    assert resolution(paths, "helper") == [("/proc/helper", "global")]
    conn = store.connect(paths.db_path)
    try:
        assert store.get_meta(conn, "needs_resolve") == "0"
    finally:
        conn.close()


def test_ensure_fresh_skips_a_file_a_concurrent_writer_already_indexed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "/obj/item/thing\n\tvar/name = \"thing\"\n"
    paths = build_index(tmp_path, {"code/a.dm": source})

    new_source = source + "/obj/item/thing/proc/added()\n\treturn\n"
    write(tmp_path, "code/a.dm", new_source)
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


def test_run_index_rolls_back_a_crash_in_resolve_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = build_index(tmp_path, {"code/a.dm": "/proc/helper()\n\treturn\n"})
    write(tmp_path, "code/b.dm", "/mob/proc/go()\n\thelper()\n")

    def boom(_conn, **_kwargs):
        raise RuntimeError("simulated crash before resolve_all")

    monkeypatch.setattr(indexer, "resolve_all", boom)
    with pytest.raises(RuntimeError, match="simulated crash"):
        run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    try:
        # Nothing of the failed run is visible: no marker, no unresolved edge.
        assert store.get_meta(conn, "needs_resolve", "0") == "0"
        assert conn.execute("SELECT COUNT(*) FROM files WHERE path = 'code/b.dm'").fetchone()[0] == 0
    finally:
        conn.close()

    monkeypatch.undo()
    report = ensure_fresh(paths)
    assert report is not None
    conn = store.connect(paths.db_path)
    try:
        assert store.get_meta(conn, "needs_resolve") == "0"
        row = conn.execute(
            "SELECT callee_path, resolution FROM calls WHERE callee_raw = 'helper'"
        ).fetchone()
        assert tuple(row) == ("/proc/helper", "global")
    finally:
        conn.close()


def test_ensure_fresh_uses_live_prev_for_concurrently_inserted_new_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = build_index(tmp_path, {"code/a.dm": "/obj/base\n\tvar/x = 1\n"})

    # Writer 1 indexes code/new.dm with version 1; writer 2's walk predated it.
    write(tmp_path, "code/new.dm", "/obj/new_one\n\tvar/v = 1\n")
    run_index(paths, quiet=True)
    write(tmp_path, "code/new.dm", "/obj/new_one\n\tvar/v = 2\n/obj/new_one/proc/added()\n\treturn\n")

    real_existing = indexer._existing_files
    monkeypatch.setattr(
        indexer,
        "_existing_files",
        lambda conn: {k: v for k, v in real_existing(conn).items() if k != "code/new.dm"},
    )

    report = ensure_fresh(paths)
    assert report is not None
    assert report.files_indexed == 1

    conn = store.connect(paths.db_path)
    try:
        file_rows = conn.execute("SELECT id FROM files WHERE path = 'code/new.dm'").fetchall()
        assert len(file_rows) == 1
        sym_paths = [
            r["path"]
            for r in conn.execute("SELECT path FROM symbols WHERE file_id = ?", (file_rows[0]["id"],))
        ]
        assert sym_paths.count("/obj/new_one") == 1
        assert sym_paths.count("/obj/new_one/var/v") == 1
        assert sym_paths.count("/obj/new_one/proc/added") == 1
    finally:
        conn.close()
