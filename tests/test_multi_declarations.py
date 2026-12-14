"""A proc declared more than once at one path is compared as a whole.

`diff` used to keep the first declaration per path, so a second declaration
that differed (another `#if` branch, or a copy in another file) was never
compared. Each record now covers all declarations of its path.
"""

from __future__ import annotations

import sqlite3

from helpers import add_symbol
from oracle import multi, store

PATH = "/obj/item/proc/shared"


def _memory_db() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    store.init_schema(connection)
    return connection


def _index(conn: sqlite3.Connection, declarations: list[tuple[str, str]]) -> None:
    """Add one proc row per (file, body_hash) declaration at PATH."""
    for index, (file_path, body_hash) in enumerate(declarations):
        file_id = store.insert_file(conn, file_path, 100, f"sha{index}", 0.0)
        add_symbol(
            conn, file_id, "proc", PATH, parent="/obj/item",
            signature="shared()", body_hash=body_hash,
        )
    add_symbol(conn, store.insert_file(conn, "type.dm", 1, "t", 0.0), "type", "/obj/item")


def test_a_second_differing_declaration_marks_the_path_changed(conn: sqlite3.Connection) -> None:
    other = _memory_db()
    try:
        _index(conn, [("a.dm", "h1"), ("b.dm", "h2")])
        _index(other, [("a.dm", "h1")])
        report = multi.diff(conn, other, "left", "right", kinds=("proc",))
        assert [record.path for record, _ in report.changed] == [PATH]
    finally:
        other.close()


def test_identical_declarations_are_not_changed(conn: sqlite3.Connection) -> None:
    other = _memory_db()
    try:
        _index(conn, [("a.dm", "h1"), ("b.dm", "h2")])
        _index(other, [("a.dm", "h2"), ("b.dm", "h1")])
        report = multi.diff(conn, other, "left", "right", kinds=("proc",))
        assert report.changed == []
    finally:
        other.close()


def test_the_record_counts_its_declarations(conn: sqlite3.Connection) -> None:
    _index(conn, [("a.dm", "h1"), ("b.dm", "h2")])
    records = multi.load_records(conn, kinds=("proc",))
    assert records[PATH].declarations == 2
