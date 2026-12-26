"""A changed var default reaches the procs on subtypes that read it."""

from __future__ import annotations

from pathlib import Path


from oracle import ci, store
from oracle.config import RepoPaths
from oracle.indexer import run_index

SOURCE = (
    "/obj/item\n"                           # 1
    "\tvar/force = 1\n"                     # 2
    "\n"                                    # 3
    "/obj/item/proc/a()\n"                  # 4
    "\treturn 1\n"                          # 5
    "\n"                                    # 6
    "/obj/item/sword/proc/hit(mob/M)\n"    # 7
    "\treturn M.take_damage(force)\n"       # 8
    "\n"                                    # 9
    "/mob/proc/use(obj/item/sword/S)\n"    # 10
    "\treturn S.hit(src)\n"                 # 11
    "\n"                                    # 12
    "/mob/proc/unrelated()\n"              # 13
    "\treturn 2\n"                          # 14
)

VAR_HUNK = "@@ -2 +2 @@\n-\tvar/force = 1\n+\tvar/force = 2\n"


def _setup(tmp_path: Path):
    (tmp_path / "a.dm").write_text(SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return store.connect(paths.db_path)


def _diffs(hunk: str):
    return ci.parse_unified_diff("diff --git a/a.dm b/a.dm\n--- a/a.dm\n+++ b/a.dm\n" + hunk)


def test_var_change_reaches_a_subtype_reader(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        diffs = _diffs(VAR_HUNK)
        hits = ci.changed_symbols(conn, diffs)
        affected = ci.expand(conn, hits, max_depth=3, var_changed_types=ci.type_var_names(conn, diffs))
        assert "/mob/proc/use" in affected
        assert "/mob/proc/unrelated" not in affected
    finally:
        conn.close()


def test_without_names_the_subtype_reader_is_not_reached(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        diffs = _diffs(VAR_HUNK)
        hits = ci.changed_symbols(conn, diffs)
        affected = ci.expand(conn, hits, max_depth=3, var_changed_types={"/obj/item"})
        assert "/mob/proc/use" not in affected
    finally:
        conn.close()


def test_var_names_are_recorded_per_type(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        assert ci.type_var_names(conn, _diffs(VAR_HUNK)) == {"/obj/item": {"force"}}
    finally:
        conn.close()


def test_a_cut_list_is_reported_not_silent(tmp_path: Path, monkeypatch) -> None:
    conn = _setup(tmp_path)
    try:
        monkeypatch.setattr(ci.impact, "MEMBER_LIMIT", 0)
        notes: list[str] = []
        diffs = _diffs(VAR_HUNK)
        hits = ci.changed_symbols(conn, diffs)
        ci.expand(
            conn, hits, max_depth=3,
            var_changed_types=ci.type_var_names(conn, diffs),
            notes=notes,
        )
        assert any("/obj/item" in note and "were expanded" in note for note in notes)
    finally:
        conn.close()


def test_analysis_report_carries_the_notes(tmp_path: Path, monkeypatch) -> None:
    conn = _setup(tmp_path)
    try:
        monkeypatch.setattr(ci.impact, "MEMBER_LIMIT", 0)
        diffs = _diffs(VAR_HUNK)
        report = ci.analyze_diff(conn, tmp_path, diffs)
        assert report.notes
        assert report.to_dict()["notes"] == report.notes
    finally:
        conn.close()
