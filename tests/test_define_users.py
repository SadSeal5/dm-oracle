"""`ci` follows a changed `#define` or `GLOB` var to the code that uses it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from oracle import ci, define_users, store
from oracle.config import RepoPaths
from oracle.indexer import run_index

DEFINES = """\
#define MAX_HEAT 500
#define HEAT_LIMIT (MAX_HEAT - 10)
#define MAX_HEAT_LONG 9
GLOBAL_LIST_INIT(phobias, list(
\t"dark",
))
GLOBAL_LIST_INIT(max_heat, list())
"""

CODE = """\
/obj/item
\tvar/heat = 1

/obj/item/torch
\theat = MAX_HEAT

/obj/item/oven
\tvar/list/steps = list(
\t\t1,
\t\tMAX_HEAT,
\t)

/obj/item/proc/glow()
\treturn heat

/obj/item/oven/proc/run()
\treturn steps

/proc/direct()
\treturn MAX_HEAT + 1

/proc/calls_direct()
\treturn direct()

/proc/through_a_define()
\treturn HEAT_LIMIT

/proc/in_an_argument(heat = MAX_HEAT)
\treturn heat

/proc/longer_name()
\treturn MAX_HEAT_LONG

/proc/afraid()
\treturn GLOB.phobias

/proc/not_the_global(phobias)
\treturn phobias
"""

LOCAL = """\
#define MAX_HEAT 3

/proc/local_heat()
\treturn MAX_HEAT

#undef MAX_HEAT
"""

FILES = {"defines.dm": DEFINES, "code.dm": CODE, "local.dm": LOCAL}


def _index(root: Path, files: dict[str, str] = FILES) -> RepoPaths:
    for name, text in files.items():
        (root / name).write_text(text)
    paths = RepoPaths.discover(root)
    run_index(paths, quiet=True)
    return paths


def _users(paths: RepoPaths, name: str, file: str, is_global_var: bool = False) -> define_users.Users:
    conn = store.connect(paths.db_path)
    try:
        return define_users.UserFinder(conn, paths.root).find(name, is_global_var, file)
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("context", "expected"),
    [
        ("#define MAX_HEAT 500", ("MAX_HEAT", False)),
        ("  # define ADD(a, b) \\", ("ADD", False)),
        ("GLOBAL_LIST_INIT(phobias, list(", ("phobias", True)),
        ("GLOBAL_VAR(heat)", ("heat", True)),
        ("GLOBAL_REAL(Master, /datum/controller/master)", ("Master", False)),
        ("GLOBAL_PROTECT(phobias)", None),
        ("SUBSYSTEM_DEF(air)", None),
        ("/obj/item/torch", None),
    ],
)
def test_declared_name(context: str, expected: tuple[str, bool] | None) -> None:
    assert define_users.declared_name(context) == expected


def test_users_of_a_define(tmp_path: Path) -> None:
    users = _users(_index(tmp_path), "MAX_HEAT", "defines.dm")

    assert users.paths() == [
        "/proc/direct",
        "/proc/in_an_argument",
        "/proc/through_a_define",
        "/obj/item/oven/var/steps",
        "/obj/item/torch/var/heat",
    ]
    assert not users.cut


def test_a_define_its_file_undefines_stays_in_that_file(tmp_path: Path) -> None:
    assert _users(_index(tmp_path), "MAX_HEAT", "local.dm").paths() == ["/proc/local_heat"]


def test_users_of_a_global_var_read_it_through_glob(tmp_path: Path) -> None:
    paths = _index(tmp_path)

    assert _users(paths, "phobias", "defines.dm", True).paths() == ["/proc/afraid"]
    assert _users(paths, "max_heat", "defines.dm", True).paths() == []


def test_a_proc_longer_than_the_indexed_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from oracle import indexer

    monkeypatch.setattr(indexer, "MAX_FTS_BODY", 40)
    monkeypatch.setattr(define_users, "MAX_FTS_BODY", 40)
    code = "/proc/long()\n" + "\tvar/x = 1\n" * 20 + "\treturn MAX_HEAT\n"
    paths = _index(tmp_path, {"defines.dm": DEFINES, "code.dm": code})

    assert _users(paths, "MAX_HEAT", "defines.dm").paths() == ["/proc/long"]


@pytest.mark.parametrize("limit", ["MAX_NAMES", "MAX_USERS"])
def test_a_search_that_stops_early_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    monkeypatch.setattr(define_users, limit, 1)

    assert _users(_index(tmp_path), "MAX_HEAT", "defines.dm").cut


def _report(root: Path, old: str, **options) -> ci.CIReport:
    """The report for a change of defines.dm from *old* to `DEFINES`."""

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=root, check=True, capture_output=True,
        )

    git("init", "-q")
    for name, text in {**FILES, "defines.dm": old}.items():
        (root / name).write_text(text)
    git("add", ".")
    git("commit", "-qm", "old")
    paths = _index(root)
    conn = store.connect(paths.db_path)
    try:
        diffs = ci.parse_unified_diff(ci.git_diff(root))
        return ci.analyze_diff(conn, root, diffs, **options)
    finally:
        conn.close()


def test_ci_reports_the_users_and_what_calls_them(tmp_path: Path) -> None:
    report = _report(tmp_path, DEFINES.replace("MAX_HEAT 500", "MAX_HEAT 400"))

    found = {path: (item.depth, item.roots) for path, item in report.affected.items()}
    assert found == {
        "/proc/direct": (1, {"MAX_HEAT"}),
        "/proc/in_an_argument": (1, {"MAX_HEAT"}),
        "/proc/through_a_define": (1, {"MAX_HEAT"}),
        "/proc/calls_direct": (2, {"MAX_HEAT"}),
    }
    assert len(report.unmapped[0].users) == 5
    assert report.notes == []


def test_ci_treats_a_default_built_on_the_define_as_changed(tmp_path: Path) -> None:
    code = CODE + "\n/proc/looks(obj/item/torch/T)\n\treturn T.glow()\n"
    files = {**FILES, "code.dm": code}
    paths = _index(tmp_path, files)
    conn = store.connect(paths.db_path)
    try:
        notes: list[str] = []
        entry = ci.Unmapped("defines.dm", 1, 1, "#define MAX_HEAT 500")
        procs, type_vars = ci.find_users(conn, tmp_path, [entry], notes, ci.Limit(limit=1000))
        assert type_vars == {"/obj/item/oven": {"steps"}, "/obj/item/torch": {"heat"}}
        affected = ci.expand(conn, [], var_changed_types=type_vars, users=procs)
    finally:
        conn.close()
    # `glow` reads the changed default, so its caller is downstream of it.
    assert affected["/proc/looks"].roots == {"/obj/item/torch"}


def test_ci_depth_zero_lists_users_without_a_walk(tmp_path: Path) -> None:
    report = _report(tmp_path, DEFINES.replace("MAX_HEAT 500", "MAX_HEAT 400"), depth=0)

    assert report.affected == {}
    assert len(report.unmapped[0].users) == 5


def test_ci_says_when_it_expands_only_some_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ci.impact, "MEMBER_LIMIT", 2)
    report = _report(tmp_path, DEFINES.replace("MAX_HEAT 500", "MAX_HEAT 400"))

    assert "3 procs use MAX_HEAT; only 2 were expanded" in report.notes
    assert report.limits["seeds"].truncated
