"""A full build rebuilds the path trigram index once instead of per symbol.

The triggers are dropped during the build and recreated at the end. Later
incremental runs must still keep the index in step with symbols.
"""

from __future__ import annotations

from pathlib import Path

from oracle import query, store
from oracle.config import RepoPaths
from oracle.indexer import run_index

SOURCE = (
    "/obj/item/proc/attack_self()\n"
    "\treturn 1\n"
    "/obj/item/proc/use_probe()\n"
    "\treturn 2\n"
    "/mob/living/proc/life()\n"
    "\treturn 3\n"
)


def _trigger_names(conn) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall()
    return {row[0] for row in rows}


def test_a_full_build_leaves_the_triggers_and_a_consistent_index(tmp_path: Path) -> None:
    (tmp_path / "a.dm").write_text(SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    try:
        assert {"symbols_path_tri_ai", "symbols_path_tri_ad"} <= _trigger_names(conn)
        assert [hit.path for hit in query.find(conn, "use_probe")] == ["/obj/item/proc/use_probe"]
    finally:
        conn.close()


def test_incremental_edits_after_a_full_build_keep_the_index_in_step(tmp_path: Path) -> None:
    (tmp_path / "a.dm").write_text(SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)

    (tmp_path / "b.dm").write_text("/datum/proc/after_build()\n\treturn 4\n", encoding="utf-8")
    run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    try:
        assert [hit.path for hit in query.find(conn, "after_build")] == ["/datum/proc/after_build"]
    finally:
        conn.close()
