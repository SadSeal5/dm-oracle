"""`find` uses a trigram index over paths. It must return what a LIKE scan returns."""

from __future__ import annotations

import sqlite3

from helpers import add_symbol
from oracle import query, store

PATHS = [
    "/obj/item/proc/attack_self",
    "/obj/item/proc/use",
    "/obj/item/sword/proc/hit",
    "/mob/living/proc/Life",
    "/mob/living/carbon/human/proc/Life_slow",
    "/datum/proc/x_y%z",
    "/proc/get_dist",
    "/obj/item/var/_hidden",
    'x/"quoted"/proc/Q',
    "/a/b",
]
PATTERNS = [
    "item", "ITEM", "Item", "attack", "life", "LIFE_", "_", "%", "x_y%", "x_y", "%z", "ab",
    "a/b", "/a", 'quoted"', '"q', "get_dist", "nomatch_at_all", "", " ", "ee", "/obj/item/",
]


def _build(conn: sqlite3.Connection) -> None:
    file_id = store.insert_file(conn, "code/t.dm", 100, "abc", 0.0)
    for index, path in enumerate(PATHS):
        add_symbol(conn, file_id, "proc", path, start_line=index + 1, end_line=index + 1)
    conn.commit()


def _brute_force(conn: sqlite3.Connection, pattern: str) -> list[str]:
    """What `find` should return: every path containing the pattern, case-insensitively."""
    if not pattern.strip():
        return []
    rows = conn.execute("SELECT path FROM symbols").fetchall()
    return sorted(row[0] for row in rows if pattern.lower() in row[0].lower())


def test_find_matches_a_scan_for_every_pattern(conn: sqlite3.Connection) -> None:
    _build(conn)
    for pattern in PATTERNS:
        got = sorted(hit.path for hit in query.find(conn, pattern, limit=1000))
        assert got == _brute_force(conn, pattern), pattern


def test_the_path_index_stays_in_step_with_inserts_and_deletes(conn: sqlite3.Connection) -> None:
    _build(conn)
    file_id = store.insert_file(conn, "code/u.dm", 100, "def", 0.0)
    add_symbol(conn, file_id, "proc", "/obj/item/proc/transient_probe", start_line=1, end_line=2)
    conn.commit()
    assert [hit.path for hit in query.find(conn, "transient_probe")] == ["/obj/item/proc/transient_probe"]

    store.delete_file(conn, file_id)
    conn.commit()
    assert query.find(conn, "transient_probe") == []
    # The index itself must agree with the table, not only the query results.
    conn.execute("INSERT INTO symbols_path_tri(symbols_path_tri) VALUES ('integrity-check')")
