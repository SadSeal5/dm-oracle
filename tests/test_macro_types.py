"""`SUBSYSTEM_DEF(air)` declares a type, and the lines below it are that type's vars."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable

import pytest

from oracle import ci, query, store
from oracle.config import RepoPaths
from oracle.indexer import ensure_fresh, run_index

DEFINES = """\
#define SUBSYSTEM_DEF(X) GLOBAL_REAL(SS##X, /datum/controller/subsystem/##X);\\
/datum/controller/subsystem/##X/New(){\\
\tPreInit();\\
}\\
/datum/controller/subsystem/##X
#define GLOBAL_REAL(X, Typepath) var/global##Typepath/##X
#define VERB(owner, name) ##owner/proc/name()
"""

AIR = """\
/// Moves gas around.
SUBSYSTEM_DEF(air)
\tname = "Atmospherics"
\tdependencies = list(
\t\t/datum/controller/subsystem/mapping,
\t)
\t/// Cost of the turfs
\tvar/cost_turfs = 0
\tvar/datum/gas/mix

/datum/controller/subsystem/air/proc/total()
\treturn cost_turfs

/proc/read_cost()
\treturn SSair.cost_turfs

/proc/ask_total()
\treturn SSair.total()

VERB(/mob, wave)
\tvar/count = 1
\tcount = 2
\treturn count
"""

FILES = {
    "defines.dm": DEFINES,
    "air.dm": AIR,
    "other.dm": "/datum/controller/subsystem/air/fast\n\tcost_turfs = 1\n",
}
OWNER = "/datum/controller/subsystem/air"


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).write_text(text)


def _index(root: Path, files: dict[str, str] = FILES) -> RepoPaths:
    _write(root, files)
    paths = RepoPaths.discover(root)
    run_index(paths, quiet=True)
    return paths


def _rows(paths: RepoPaths, sql: str) -> list[tuple]:
    conn = store.connect(paths.db_path)
    try:
        return [tuple(row) for row in conn.execute(sql)]
    finally:
        conn.close()


def _dump(paths: RepoPaths) -> list[tuple]:
    """Every symbol with its text and search rows, and the tables a type also writes to."""
    return sorted(
        _rows(
            paths,
            """
            SELECT s.kind, s.path, s.parent, s.name, s.flags, s.start_line, s.end_line,
                   s.start_byte, s.end_byte, s.body_hash, f.path, t.path, t.body,
                   r.name, r.owner, r.label, r.type_doc
            FROM symbols s JOIN files f ON f.id = s.file_id
            LEFT JOIN symbols_fts t ON t.rowid = s.id LEFT JOIN search_fts r ON r.rowid = s.id
            """,
        )
        + _rows(
            paths,
            "SELECT 'declared', d.path, f.path, d.span FROM type_declarations d "
            "JOIN files f ON f.id = d.file_id",
        )
        + _rows(paths, "SELECT DISTINCT 'inherits', child, parent FROM inherits")
        + _rows(paths, "SELECT 'local', proc_path, name FROM locals"),
        key=repr,
    )


def test_the_type_and_its_vars(tmp_path: Path) -> None:
    paths = _index(tmp_path)

    assert _rows(
        paths,
        "SELECT kind, path, start_line, end_line, flags, doc FROM symbols "
        f"WHERE path = '{OWNER}' OR parent = '{OWNER}' ORDER BY file_id, start_line",
    ) == [
        ("type", OWNER, 2, 9, "macro", "Moves gas around."),
        ("var", f"{OWNER}/var/name", 3, 3, "assignment", None),
        ("var", f"{OWNER}/var/dependencies", 4, 6, "assignment", None),
        ("var", f"{OWNER}/var/cost_turfs", 8, 8, "", "Cost of the turfs"),
        ("var", f"{OWNER}/var/mix", 9, 9, "", None),
        ("proc", f"{OWNER}/proc/total", 11, 12, "", None),
        ("type", f"{OWNER}/fast", 1, 2, "", None),
    ]
    # The path index follows the rename.
    conn = store.connect(paths.db_path)
    try:
        assert [hit.path for hit in query.find(conn, "air/var/cost")] == [f"{OWNER}/var/cost_turfs"]
        assert query.find(conn, "__macro__") == []
    finally:
        conn.close()


def test_a_body_that_is_a_proc_keeps_its_vars_as_locals(tmp_path: Path) -> None:
    paths = _index(tmp_path)

    assert _rows(paths, "SELECT kind, path FROM symbols WHERE path LIKE '/mob/%'") == [
        ("proc", "/mob/proc/wave")
    ]
    assert _rows(paths, "SELECT proc_path, name FROM locals") == [("/mob/proc/wave", "count")]


def test_procs_of_the_type_are_found_by_its_name(tmp_path: Path) -> None:
    paths = _index(tmp_path)

    assert _rows(
        paths,
        "SELECT r.label, r.type_doc FROM search_fts r JOIN symbols s ON s.id = r.rowid "
        "WHERE s.name = 'total'",
    ) == [("atmospheric", "move gas around")]


def _edit(name: str, old: str, new: str) -> Callable[[Path], None]:
    def edit(root: Path) -> None:
        text = (root / name).read_text()
        assert old in text
        (root / name).write_text(text.replace(old, new))

    return edit


@pytest.mark.parametrize(
    "edit",
    [
        _edit("air.dm", "cost_turfs = 0", "cost_turfs = 5"),
        _edit("air.dm", "SUBSYSTEM_DEF(air)", "SUBSYSTEM_DEF(water)"),
        _edit("defines.dm", "/subsystem/", "/system/"),
        _edit("air.dm", "SUBSYSTEM_DEF(air)\n", "/datum/controller/subsystem/air\n"),
        _edit("other.dm", "/fast", ""),
        lambda root: (root / "air.dm").unlink(),
        lambda root: (root / "other.dm").unlink(),
    ],
    ids=[
        "var changed", "renamed", "define changed", "written out", "declared twice",
        "file deleted", "other file deleted",
    ],
)
def test_a_refresh_gives_the_same_rows_as_a_rebuild(
    tmp_path: Path, edit: Callable[[Path], None]
) -> None:
    paths = _index(tmp_path)
    edit(tmp_path)

    assert ensure_fresh(paths) is not None
    refreshed = _dump(paths)
    run_index(paths, quiet=True, force=True)

    assert refreshed == _dump(paths)


def test_the_type_survives_the_loss_of_another_declaration(tmp_path: Path) -> None:
    """Dedupe drops the smaller declaration; when the larger one goes, it must come back."""
    big = OWNER + "\n" + "".join(f"\tvar/filler_{n} = {n}\n" for n in range(40))
    paths = _index(tmp_path, {**FILES, "other.dm": big})
    assert _rows(paths, f"SELECT flags FROM symbols WHERE path = '{OWNER}'") == [("",)]

    (tmp_path / "other.dm").write_text("/proc/nothing()\n\treturn\n")
    assert ensure_fresh(paths) is not None

    assert _rows(paths, f"SELECT flags FROM symbols WHERE path = '{OWNER}'") == [("macro",)]


def _report(root: Path, new: str) -> ci.CIReport:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=root, check=True, capture_output=True,
        )

    git("init", "-q")
    _write(root, FILES)
    git("add", ".")
    git("commit", "-qm", "old")
    paths = _index(root, {**FILES, "air.dm": new})
    conn = store.connect(paths.db_path)
    try:
        diffs = ci.parse_unified_diff(ci.git_diff(root))
        return ci.analyze_diff(conn, root, diffs, base_rev="HEAD")
    finally:
        conn.close()


def test_ci_follows_a_changed_subsystem_var(tmp_path: Path) -> None:
    report = _report(tmp_path, AIR.replace("cost_turfs = 0", "cost_turfs = 7"))

    assert [hit.path for hit in report.changed] == [OWNER]
    assert report.unmapped == []
    # `total` reads the var, and `ask_total` calls it.
    assert set(report.affected) == {"/proc/ask_total"}


def test_ci_names_a_removed_subsystem(tmp_path: Path) -> None:
    start, end = AIR.index("/// Moves"), AIR.index("/datum/controller/subsystem/air/proc")
    report = _report(tmp_path, AIR[:start] + AIR[end:].replace(OWNER + "/proc/total", "/proc/total"))

    removed = {symbol.path for symbol in report.removed}
    assert f"{OWNER}/proc/total" in removed
    assert not any("__macro__" in path for path in removed)
