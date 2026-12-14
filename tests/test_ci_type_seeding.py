"""A type pulls in its member procs only when one of its own var lines changed."""

from __future__ import annotations

from pathlib import Path

from oracle import ci, store
from oracle.config import RepoPaths
from oracle.indexer import run_index

SOURCE = (
    "/obj/item\n"
    "\tvar/cached = 1\n"
    "\n"
    "/obj/item/proc/a()\n"
    "\treturn 1\n"
    "\n"
    "/mob/proc/use(obj/item/I)\n"
    "\tI.a()\n"
)


def _setup(tmp_path: Path):
    (tmp_path / "a.dm").write_text(SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return store.connect(paths.db_path)


def _diff(hunk: str):
    return ci.parse_unified_diff(
        "diff --git a/a.dm b/a.dm\n--- a/a.dm\n+++ b/a.dm\n" + hunk
    )


def _affected(conn, diffs, scoped: bool) -> set[str]:
    hits = ci.changed_symbols(conn, diffs)
    var_types = ci.type_var_changes(conn, diffs) if scoped else None
    return set(ci.expand(conn, hits, max_depth=3, var_changed_types=var_types))


def test_header_edit_does_not_pull_in_member_procs(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        diffs = _diff("@@ -1 +1 @@\n-/obj/item\n+/obj/item  // note\n")
        assert "/mob/proc/use" in _affected(conn, diffs, scoped=False)
        assert "/mob/proc/use" not in _affected(conn, diffs, scoped=True)
    finally:
        conn.close()


def test_var_edit_still_pulls_in_member_procs(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        diffs = _diff("@@ -2 +2 @@\n-\tvar/cached = 1\n+\tvar/cached = 2\n")
        assert ci.type_var_changes(conn, diffs) == {"/obj/item"}
        assert "/mob/proc/use" in _affected(conn, diffs, scoped=True)
    finally:
        conn.close()


def test_proc_edit_does_not_mark_its_type_as_var_changed(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        diffs = _diff("@@ -5 +5 @@\n-\treturn 1\n+\treturn 2\n")
        assert ci.type_var_changes(conn, diffs) == set()
    finally:
        conn.close()
