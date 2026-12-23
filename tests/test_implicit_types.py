"""A type that only its procs declare has a type row.

`/obj/item/pen/sleepy/Initialize()` declares `/obj/item/pen/sleepy`. Without a
row, `new /obj/item/pen/sleepy` stayed unresolved, `port` reported a missing
owner, and the type could not be shown or searched.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from oracle import multi, query, store
from oracle.config import RepoPaths
from oracle.indexer import ensure_fresh, run_index

PEN = """\
/obj/item/pen
\tname = "pen"

/obj/item/pen/sleepy/deep/proc/doze(mob/user)
\treturn 1

/obj/item/pen/sleepy/deep/Initialize(mapload)
\treturn ..()

/proc/make()
\treturn new /obj/item/pen/sleepy/deep(null)
"""


def _index(root: Path, files: dict[str, str]) -> RepoPaths:
    root.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (root / name).write_text(text)
    paths = RepoPaths.discover(root)
    run_index(paths, quiet=True, force=True)
    return paths


def _types(paths: RepoPaths) -> dict[str, tuple[str, int, str]]:
    conn = store.connect(paths.db_path)
    try:
        rows = conn.execute(
            "SELECT s.path, s.flags, s.start_line, f.path AS file FROM symbols s "
            "JOIN files f ON f.id = s.file_id WHERE s.kind = 'type'"
        ).fetchall()
    finally:
        conn.close()
    assert len({row["path"] for row in rows}) == len(rows)
    return {row["path"]: (row["file"], row["start_line"], row["flags"]) for row in rows}


def _dump(paths: RepoPaths) -> set[tuple]:
    """Every type row with what hangs off it, without ids."""
    conn = store.connect(paths.db_path)
    try:
        return {
            tuple(row)
            for row in conn.execute(
                "SELECT s.path, s.flags, f.path, s.start_line, s.start_byte, s.end_byte, "
                "s.parent, s.body_hash, (SELECT COUNT(*) FROM symbols_fts x WHERE x.rowid = s.id), "
                "(SELECT COUNT(*) FROM search_fts x WHERE x.rowid = s.id) "
                "FROM symbols s JOIN files f ON f.id = s.file_id WHERE s.kind = 'type'"
            )
        }
    finally:
        conn.close()


def test_the_row_points_at_the_first_header(tmp_path: Path) -> None:
    paths = _index(tmp_path, {"a.dm": PEN})

    types = _types(paths)
    assert types["/obj/item/pen/sleepy/deep"] == ("a.dm", 4, "implicit")
    assert types["/obj/item/pen/sleepy"] == ("a.dm", 4, "")
    assert types["/obj/item/pen"] == ("a.dm", 1, "")

    conn = store.connect(paths.db_path)
    try:
        row = conn.execute(
            "SELECT start_byte, end_byte, parent FROM symbols WHERE path = '/obj/item/pen/sleepy/deep'"
        ).fetchone()
        new = conn.execute("SELECT callee_path, resolution FROM calls WHERE kind = 'new'").fetchone()
        hits = [hit.path for hit in query.path_search(conn, "/obj/item/pen/sleepy/deep")]
    finally:
        conn.close()
    assert PEN[row["start_byte"]:row["end_byte"]] == "/obj/item/pen/sleepy/deep"
    assert row["parent"] == "/obj/item/pen/sleepy"
    assert tuple(new) == ("/obj/item/pen/sleepy/deep", "type")
    assert "/obj/item/pen/sleepy/deep" in hits


def test_a_real_declaration_elsewhere_wins(tmp_path: Path) -> None:
    paths = _index(
        tmp_path, {"a.dm": PEN, "z.dm": "/obj/item/pen/sleepy/deep\n\tname = \"deep\"\n"}
    )

    assert _types(paths)["/obj/item/pen/sleepy/deep"] == ("z.dm", 1, "")


def _write(name: str, text: str) -> Callable[[Path], None]:
    return lambda root: (root / name).write_text(text) and None


DEEP = "/obj/item/pen/sleepy/deep\n\tvar/power = 2\n"


@pytest.mark.parametrize(
    "edit",
    [
        _write("b.dm", DEEP),
        _write("a.dm", "// moved\n\n" + PEN),
        _write("a.dm", PEN.replace("deep/", "light/")),
        _write("a.dm", "/proc/make()\n\treturn 1\n"),
        lambda root: (root / "c.dm").unlink(),
        lambda root: (root / "a.dm").unlink(),
    ],
    ids=["declared", "shifted", "renamed", "gone", "declaration deleted", "file deleted"],
)
def test_a_refresh_gives_the_same_rows_as_a_rebuild(
    tmp_path: Path, edit: Callable[[Path], None]
) -> None:
    files = {"a.dm": PEN, "b.dm": "/obj/item/cap/red/proc/wear()\n\treturn\n", "c.dm": "/obj/item/cap/red\n"}
    paths = _index(tmp_path, files)
    edit(tmp_path)

    assert ensure_fresh(paths) is not None
    refreshed = _dump(paths)
    run_index(paths, quiet=True, force=True)

    assert refreshed == _dump(paths)


def test_an_unchanged_row_keeps_its_id(tmp_path: Path) -> None:
    paths = _index(tmp_path, {"a.dm": PEN, "b.dm": "/proc/b()\n\treturn 1\n"})

    def row_id() -> int:
        conn: sqlite3.Connection = store.connect(paths.db_path)
        try:
            return conn.execute(
                "SELECT id FROM symbols WHERE path = '/obj/item/pen/sleepy/deep'"
            ).fetchone()[0]
        finally:
            conn.close()

    before = row_id()
    (tmp_path / "b.dm").write_text("/proc/b()\n\treturn 22\n")
    assert ensure_fresh(paths) is not None
    assert row_id() == before


def test_port_does_not_call_the_owner_missing(tmp_path: Path) -> None:
    source = _index(tmp_path / "source", {"a.dm": PEN})
    target = _index(
        tmp_path / "target",
        {"a.dm": "/obj/item/pen\n\n/obj/item/pen/sleepy/deep/proc/other()\n\treturn 1\n"},
    )
    path = "/obj/item/pen/sleepy/deep/proc/doze"
    connections = [store.connect(p.db_path) for p in (source, target)]
    try:
        report = multi.port(
            connections[1], target.root, connections[0], source.root, path, "source", "target"
        )
    finally:
        for conn in connections:
            conn.close()

    assert report.owner == "/obj/item/pen/sleepy/deep"
    assert report.owner_missing is False
