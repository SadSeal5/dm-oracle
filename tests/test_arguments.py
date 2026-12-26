"""The helpers that `ci` and `signal` share to read calls and parameters."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from oracle import store
from oracle.arguments import arguments_at, call_problems, constructor_of, handed_on, param_names, Signature, signature_of
from oracle.config import RepoPaths
from oracle.indexer import run_index


def _index(root: Path, code: str) -> sqlite3.Connection:
    (root / "a.dm").write_text(code)
    paths = RepoPaths.discover(root)
    run_index(paths, quiet=True)
    return store.connect(paths.db_path)


@pytest.mark.parametrize(
    ("arguments", "old", "new", "problems"),
    [
        (["a", "silent = TRUE"], "user silent", "user", ["no parameter silent"]),
        (["a", "b"], "user tool", "tool user", ["argument 1 is tool, was user", "argument 2 is user, was tool"]),
        (["a", "b"], "user tool", "user amount tool", ["argument 2 is amount, was tool"]),
        (["a", "b"], "user tool", "user", ["takes 1 arguments, the call passes 2"]),
        (["a"], "user silent", "user loud silent", []),
        (["a"], "user", "person", []),
        (["null", "null", "b"], "user tool extra", "tool user extra", []),
        (["tool = b", "user = a"], "user tool", "tool user", []),
    ],
    ids=[
        "named argument gone",
        "swapped",
        "inserted before",
        "dropped",
        "inserted after the used ones",
        "renamed",
        "null fits anywhere",
        "named in any order",
    ],
)
def test_a_call_is_compared_with_both_parameter_lists(
    arguments: list[str], old: str, new: str, problems: list[str]
) -> None:
    before, after = (Signature(tuple(names.split()), tuple(names.split()), False) for names in (old, new))

    assert call_problems(arguments, before, after) == problems


@pytest.mark.parametrize(
    ("call", "arguments"),
    [
        ("(a, list(b, c))", ["a", "list(b, c)"]),
        ("(\n\ta,\n\tb,\n)", ["a", "b"]),
        ("( \\\n\ta, \\\n\tsilent = 1)", ["a", "silent = 1"]),
        ("(a, b", None),
    ],
    ids=["nested", "comma behind the last argument", "joined lines", "never closed"],
)
def test_the_arguments_of_a_call_are_split(call: str, arguments: list[str] | None) -> None:
    assert arguments_at(call, 0) == arguments


def test_a_shorter_override_reaches_the_parameters_of_its_parent(tmp_path: Path) -> None:
    conn = _index(tmp_path, "/obj/proc/use(user, tool)\n\treturn\n/obj/item/use(person)\n\treturn ..()\n")
    try:
        signature = signature_of(conn, "/obj/item/proc/use")
        not_a_proc = signature_of(conn, "/obj/item")
    finally:
        conn.close()

    assert signature == Signature(("person",), ("person", "tool"), False)
    assert not_a_proc is None


def test_declarations_that_disagree_have_no_parameters(tmp_path: Path) -> None:
    (tmp_path / "b.dm").write_text("/proc/twice(user)\n\treturn\n")
    conn = _index(tmp_path, "/proc/twice(tool)\n\treturn\n/proc/none()\n\treturn\n")
    try:
        assert param_names(conn, "/proc/twice") is None
        assert param_names(conn, "/proc/none") == ()
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("type_path", "constructor"),
    [
        ("/datum/thing", "/datum/thing/proc/New"),
        ("/obj/plain", "/obj/plain/proc/Initialize"),
        ("/obj/own", "/obj/own/proc/New"),
        ("/datum/bare", None),
    ],
    ids=["datum", "atom", "atom that reads its own arguments", "no constructor"],
)
def test_new_reaches_the_proc_that_reads_its_arguments(
    tmp_path: Path, type_path: str, constructor: str | None
) -> None:
    conn = _index(
        tmp_path,
        "/atom/New(loc, ...)\n\treturn\n"
        "/datum/thing/New(owner)\n\treturn\n"
        "/datum/bare\n\tvar/x\n"
        "/obj/plain/Initialize(mapload, owner)\n\treturn\n"
        "/obj/own/New(loc, owner)\n\treturn\n/obj/own/Initialize(mapload)\n\treturn\n",
    )
    try:
        assert constructor_of(conn, type_path) == constructor
    finally:
        conn.close()


def test_component_arguments_are_handed_on() -> None:
    thing = "/datum/component/thing"

    assert handed_on("AddComponent", [thing, "a"]) == [(thing, "Initialize", ["a"])]
    assert handed_on("AddComponentFrom", ["src", thing, "a"]) == [
        (thing, "Initialize", ["a"]),
        (thing, "on_source_add", ["", "a"]),
    ]
    assert handed_on("AddElement", [thing, "a"]) == [(thing, "Attach", ["", "a"])]
    assert handed_on("AddComponent", ["held_type", "a"]) == []
    assert handed_on("AddComponent", []) == []
    assert handed_on("RemoveElement", [thing, "a"]) == []
