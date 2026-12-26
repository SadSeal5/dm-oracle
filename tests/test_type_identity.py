"""A type declared in several files keeps every declaration's vars.

Dedupe keeps one row per type path (the largest declaration). Vars in the
other declarations must still reach CI.
"""

from __future__ import annotations

from pathlib import Path

from oracle import ci, store
from oracle.config import RepoPaths
from oracle.indexer import run_index

# Winner (larger span): b.dm. The var that changes lives in the smaller a.dm.
A_SOURCE = "/obj/item\n\tvar/force = 1\n"
B_SOURCE = (
    "/obj/item\n"
    '\tvar/name = "item"\n'
    "\tvar/weight = 3\n"
    "\tvar/desc = \"x\"\n"
    "\n"
    "/obj/item/proc/a()\n"
    "\treturn 1\n"
    "\n"
    "/obj/item/sword/proc/hit(mob/M)\n"
    "\treturn M.take_damage(force)\n"
    "\n"
    "/mob/proc/use(obj/item/sword/S)\n"
    "\treturn S.hit(src)\n"
)
FORCE_HUNK = "diff --git a/a.dm b/a.dm\n--- a/a.dm\n+++ b/a.dm\n@@ -2 +2 @@\n-\tvar/force = 1\n+\tvar/force = 10\n"


def _repo(tmp_path: Path) -> RepoPaths:
    (tmp_path / "a.dm").write_text(A_SOURCE, encoding="utf-8")
    (tmp_path / "b.dm").write_text(B_SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths


def test_var_in_a_non_winning_declaration_reaches_ci(tmp_path: Path) -> None:
    paths = _repo(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        diffs = ci.parse_unified_diff(FORCE_HUNK)
        assert ci.type_var_names(conn, diffs) == {"/obj/item": {"force"}}
        affected = ci.expand(
            conn,
            ci.changed_symbols(conn, diffs),
            max_depth=3,
            var_changed_types=ci.type_var_names(conn, diffs),
        )
        # `affected` holds callers of the seeds. The subtype reader is a seed,
        # so its caller is reached and rooted at the type that changed.
        assert "/mob/proc/use" in affected
        assert affected["/mob/proc/use"].roots == {"/obj/item"}
    finally:
        conn.close()
