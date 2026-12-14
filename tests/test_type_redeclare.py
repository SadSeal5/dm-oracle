"""A type survives when the file holding its kept declaration goes away.

Dedupe keeps the largest declaration of a type path. When that file is
deleted or stops declaring the type, another file's declaration must take its
place without a full rebuild.
"""

from __future__ import annotations

from pathlib import Path

from oracle import store
from oracle.config import RepoPaths
from oracle.indexer import ensure_fresh, run_index

WINNER = "/obj/item\n\tvar/force = 1\n\tvar/name = \"sword\"\n\tvar/weight = 3\n"
OTHER = "/obj/item\n\tvar/desc = \"small\"\n"
UNRELATED = "/mob/proc/unrelated()\n\treturn 1\n"


def _repo(tmp_path: Path) -> RepoPaths:
    (tmp_path / "a.dm").write_text(WINNER, encoding="utf-8")
    (tmp_path / "b.dm").write_text(OTHER, encoding="utf-8")
    (tmp_path / "c.dm").write_text(UNRELATED, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths


def _type_files(paths: RepoPaths, type_path: str) -> list[str]:
    conn = store.connect(paths.db_path)
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT f.path FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE s.kind = 'type' AND s.path = ? ORDER BY f.path",
                (type_path,),
            )
        ]
    finally:
        conn.close()


def test_the_kept_declaration_is_the_largest(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    assert _type_files(paths, "/obj/item") == ["a.dm"]


def test_deleting_the_winning_file_promotes_the_other_declaration(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    (tmp_path / "a.dm").unlink()
    ensure_fresh(paths, quiet=True)
    assert _type_files(paths, "/obj/item") == ["b.dm"]


def test_a_winner_that_stops_declaring_the_type_is_replaced(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    (tmp_path / "a.dm").write_text("/obj/other\n\tvar/z = 1\n", encoding="utf-8")
    report = ensure_fresh(paths, quiet=True)
    assert _type_files(paths, "/obj/item") == ["b.dm"]
    # Only the changed file and the one declarer of the lost type are re-read.
    assert report is not None and report.files_indexed == 2


def test_a_full_incremental_run_also_promotes_it(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    (tmp_path / "a.dm").unlink()
    run_index(paths, quiet=True)
    assert _type_files(paths, "/obj/item") == ["b.dm"]


def test_every_declaration_is_recorded(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        files = {row[0] for row in conn.execute(
            "SELECT f.path FROM type_declarations td JOIN files f ON f.id = td.file_id "
            "WHERE td.path = '/obj/item'"
        )}
    finally:
        conn.close()
    assert files == {"a.dm", "b.dm"}


def test_a_shrunken_winner_loses_to_a_larger_unchanged_declaration(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    # a.dm is still the file that declares /obj/item, but its declaration is now
    # smaller than the unchanged b.dm, so dedupe must keep b.dm's.
    (tmp_path / "a.dm").write_text("/obj/item\n", encoding="utf-8")
    ensure_fresh(paths, quiet=True)
    assert _type_files(paths, "/obj/item") == ["b.dm"]
