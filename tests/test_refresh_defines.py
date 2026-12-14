"""An incremental refresh keeps the build defines the index was built with."""

from __future__ import annotations

from pathlib import Path

from oracle import store
from oracle.config import RepoPaths
from oracle.indexer import ensure_fresh, run_index

# Built with TG_DEBUG defined, so the #ifndef branch is inactive and must stay out.
SOURCE = (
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
    (tmp_path / "a.dm").write_text(SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True, defines={"TG_DEBUG": "1"})
    assert not _has(paths, "/obj/item/proc/release_only")
    assert _has(paths, "/obj/item/proc/always")


def test_refresh_after_an_edit_keeps_the_branch_excluded(tmp_path: Path) -> None:
    (tmp_path / "a.dm").write_text(SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True, defines={"TG_DEBUG": "1"})

    (tmp_path / "a.dm").write_text(SOURCE + "\n// edited\n", encoding="utf-8")
    ensure_fresh(paths, quiet=True)
    assert not _has(paths, "/obj/item/proc/release_only")
    assert _has(paths, "/obj/item/proc/always")
