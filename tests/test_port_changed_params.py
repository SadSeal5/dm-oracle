"""`port` reports callees whose parameters do not fit the ported call in the target."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

runner = CliRunner()


def _run(tmp_path: Path, source_code: str, target_code: str, symbol: str, *options: str) -> str:
    roots = []
    for name, text in (("source", source_code), ("target", target_code)):
        root = tmp_path / name
        (root / "code").mkdir(parents=True)
        (root / "code" / "a.dm").write_text(text, encoding="utf-8")
        run_index(RepoPaths.discover(root), quiet=True)
        roots.append(root)
    source, target = roots
    res = runner.invoke(
        app, ["-r", str(target), "port", symbol, "--from", str(source), "--no-source", *options]
    )
    assert res.exit_code == 0, res.output
    return res.stdout


def _changed(tmp_path: Path, call: str, before: str, after: str) -> list[dict]:
    """Port a proc that makes *call*; its helper has parameters *before* upstream and *after* here."""
    source = f"/proc/helper({before})\n\treturn\n/obj/item/proc/ported(a, b)\n\t{call}\n"
    target = f"/obj/item\n/proc/helper({after})\n\treturn\n"
    return json.loads(_run(tmp_path, source, target, "/obj/item/proc/ported", "--json"))["changed_callees"]


@pytest.mark.parametrize(
    ("call", "before", "after", "problems"),
    [
        ("helper(a, silent = TRUE)", "user, silent", "user", ["no parameter silent"]),
        ("helper(a, b)", "user, tool", "tool, user", ["argument 1 is tool, was user", "argument 2 is user, was tool"]),
        ("helper(a, b)", "user, tool", "user, amount, tool", ["argument 2 is amount, was tool"]),
        ("helper(a, b)", "user, tool", "user", ["takes 1 arguments, the call passes 2"]),
        ('helper(a, "x, (y")', "user, text", "user", ["takes 1 arguments, the call passes 2"]),
        ("helper(\n\t\ta,\n\t\tb)", "user, tool", "user", ["takes 1 arguments, the call passes 2"]),
    ],
    ids=["named argument gone", "swapped", "inserted before", "dropped", "string argument", "several lines"],
)
def test_a_call_that_no_longer_fits_is_reported(
    tmp_path: Path, call: str, before: str, after: str, problems: list[str]
) -> None:
    (changed,) = _changed(tmp_path, call, before, after)

    assert changed == {
        "callee": "/proc/helper",
        "target": "/proc/helper",
        "source_params": before.split(", "),
        "target_params": after.split(", "),
        "problems": problems,
    }


@pytest.mark.parametrize(
    ("call", "before", "after"),
    [
        ("helper(a)", "user", "user, silent"),
        ("helper(a)", "user, silent", "user"),
        ("helper(a)", "user", "person"),
        ("helper(a)", "user, silent", "user, loud, silent"),
        ("helper(a, b)", "user, tool", "user, ..."),
        ("helper(arglist(b))", "user, tool", "user"),
        ("helper(tool = b, user = a)", "user, tool", "tool, user"),
        ("helper(\n\t\ta,\n\t\tb,\n\t)", "user, tool, extra", "user, tool"),
    ],
    ids=[
        "new optional parameter",
        "unused parameter gone",
        "renamed",
        "inserted after the used ones",
        "variadic",
        "arglist",
        "named in any order",
        "comma behind the last argument",
    ],
)
def test_a_call_that_still_fits_is_not_reported(tmp_path: Path, call: str, before: str, after: str) -> None:
    assert _changed(tmp_path, call, before, after) == []


@pytest.mark.parametrize(
    ("call", "problems"),
    [
        ("addtimer(CALLBACK(src, GLOBAL_PROC_REF(helper), a, b), 5)", ["takes 1 arguments, the call passes 2"]),
        ("INVOKE_ASYNC(src, GLOBAL_PROC_REF(helper), a, tool = b)", ["no parameter tool"]),
        ("addtimer(CALLBACK(src, GLOBAL_PROC_REF(helper), a), 5)", []),
    ],
    ids=["callback", "invoke async", "callback that fits"],
)
def test_the_arguments_of_a_callback_are_checked(tmp_path: Path, call: str, problems: list[str]) -> None:
    assert [problem for changed in _changed(tmp_path, call, "user, tool", "user") for problem in changed["problems"]] == problems


def test_a_signal_handler_is_not_checked_as_a_callback(tmp_path: Path) -> None:
    call = "RegisterSignal(a, COMSIG_X, GLOBAL_PROC_REF(helper), TRUE)"
    assert _changed(tmp_path, call, "user, tool, extra", "user") == []


def _changed_new(tmp_path: Path, call: str, before: str, after: str) -> list[tuple[str, list[str]]]:
    source = f"{before}\n\treturn\n/obj/item/proc/ported(a, b)\n\t{call}\n"
    target = f"/obj/item\n{after}\n\treturn\n"
    payload = json.loads(_run(tmp_path, source, target, "/obj/item/proc/ported", "--json"))
    return [(changed["callee"], changed["problems"]) for changed in payload["changed_callees"]]


@pytest.mark.parametrize(
    "call",
    ["new /datum/thing(a, b)", "var/datum/thing/made = new(a, b)", "var/static/datum/thing/made = new (a, b)"],
)
def test_the_arguments_of_new_are_checked(tmp_path: Path, call: str) -> None:
    changed = _changed_new(tmp_path, call, "/datum/thing/New(holder, amount)", "/datum/thing/New(amount, holder)")

    assert changed == [
        ("/datum/thing/proc/New", ["argument 1 is amount, was holder", "argument 2 is holder, was amount"])
    ]


def test_new_without_a_known_type_is_not_checked(tmp_path: Path) -> None:
    before, after = "/datum/thing/New(holder, amount)", "/datum/thing/New(amount, holder)"
    assert _changed_new(tmp_path, "a = new(a, b)", before, after) == []


def test_new_of_an_atom_is_checked_against_initialize(tmp_path: Path) -> None:
    before = "/atom/New(loc, ...)\n\treturn\n/obj/New()\n\treturn ..()\n/obj/thing/Initialize(mapload, owner, amount)"
    after = "/atom/New(loc, ...)\n\treturn\n/obj/New()\n\treturn ..()\n/obj/thing/Initialize(mapload, amount)"

    assert _changed_new(tmp_path, "new /obj/thing(b, a)", before, after) == [
        ("/obj/thing/proc/Initialize", ["argument 2 is amount, was owner"])
    ]


def test_an_argument_initialize_no_longer_takes_is_reported(tmp_path: Path) -> None:
    base = "/atom/New(loc, ...)\n\treturn\n/atom/proc/Initialize(mapload, ...)\n\treturn\n"
    before, after = "/obj/thing/Initialize(mapload, owner)", "/obj/thing/Initialize(mapload)"

    assert _changed_new(tmp_path, "new /obj/thing(b, a)", base + before, base + after) == [
        ("/obj/thing/proc/Initialize", ["takes 1 arguments, the call passes 2"])
    ]


def test_new_of_an_atom_that_reads_its_own_arguments(tmp_path: Path) -> None:
    before = "/obj/thing/New(loc, owner)\n\treturn\n/obj/thing/Initialize(mapload)"
    after = "/obj/thing/New(loc)\n\treturn\n/obj/thing/Initialize(mapload)"

    assert _changed_new(tmp_path, "new /obj/thing(b, a)", before, after) == [
        ("/obj/thing/proc/New", ["takes 1 arguments, the call passes 2"])
    ]


@pytest.mark.parametrize(
    ("call", "problems"),
    [
        ("..()", []),
        ("..(b)", ["argument 1 is amount, was user"]),
        ("..(null, b)", []),
        ("return", []),
    ],
    ids=["bare hands on what the target passes", "with an argument", "argument that still fits", "no parent call"],
)
def test_a_parent_call_is_checked(tmp_path: Path, call: str, problems: list[str]) -> None:
    source = f"/obj/proc/use(user)\n\treturn\n/obj/item/use(user)\n\t{call}\n"
    target = "/obj/item\n/obj/proc/use(amount, user)\n\treturn\n"
    payload = json.loads(_run(tmp_path, source, target, "/obj/item/proc/use", "--json"))

    assert [problem for changed in payload["changed_callees"] for problem in changed["problems"]] == problems


def test_a_bare_parent_call_in_initialize_is_checked(tmp_path: Path) -> None:
    source = "/obj/Initialize(mapload, owner)\n\treturn\n/obj/item/Initialize(mapload, owner)\n\t. = ..()\n"
    target = "/obj/Initialize(mapload, amount, owner)\n\treturn\n/obj/item\n"
    payload = json.loads(_run(tmp_path, source, target, "/obj/item/proc/Initialize", "--json"))

    (changed,) = payload["changed_callees"]
    assert (changed["callee"], changed["problems"]) == (
        "/obj/proc/Initialize",
        ["argument 2 is amount, was owner"],
    )
    assert payload["changed_parents"] == []


COMPONENTS = """/datum/component/thing/Initialize(BEFORE)
\treturn
/datum/component/thing/on_source_add(source, BEFORE)
\treturn
/datum/element/thing/Attach(datum/target, BEFORE)
\treturn
"""


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("AddComponent(/datum/component/thing, a, b)", {"/datum/component/thing/proc/Initialize": 2}),
        ("a.LoadComponent(/datum/component/thing, a, b)", {"/datum/component/thing/proc/Initialize": 2}),
        (
            "AddComponentFrom(REF(a), /datum/component/thing, a, b)",
            {"/datum/component/thing/proc/Initialize": 2, "/datum/component/thing/proc/on_source_add": 3},
        ),
        ("a?.AddElement(/datum/element/thing, a, b)", {"/datum/element/thing/proc/Attach": 3}),
        ("AddElementTrait(TRAIT_X, a, /datum/element/thing, a, b)", {"/datum/element/thing/proc/Attach": 3}),
        ("AddComponent(/datum/component/thing, a)", {}),
        ("AddComponent(/datum/component/thing)", {}),
        ("AddElement(b, a, b)", {}),
        ("RemoveElement(/datum/element/thing, a, b)", {}),
    ],
)
def test_the_arguments_of_components_and_elements_are_checked(
    tmp_path: Path, call: str, expected: dict[str, int]
) -> None:
    source = COMPONENTS.replace("BEFORE", "owner, amount") + f"/obj/item/proc/ported(a, b)\n\t{call}\n"
    target = COMPONENTS.replace("BEFORE", "owner") + "/obj/item\n"
    payload = json.loads(_run(tmp_path, source, target, "/obj/item/proc/ported", "--json"))

    assert {changed["callee"]: changed["problems"] for changed in payload["changed_callees"]} == {
        callee: [f"takes {passed - 1} arguments, the call passes {passed}"] for callee, passed in expected.items()
    }


def test_a_component_argument_the_target_does_not_know_is_reported(tmp_path: Path) -> None:
    source = (
        "/datum/component/thing/Initialize(owner, silent)\n\treturn\n"
        "/obj/item/proc/ported(a)\n\tAddComponent( \\\n\t\t/datum/component/thing, \\\n"
        "\t\towner = a, \\\n\t\tsilent = TRUE, \\\n\t)\n"
    )
    target = "/datum/component/thing/Initialize(owner)\n\treturn\n/obj/item\n"
    payload = json.loads(_run(tmp_path, source, target, "/obj/item/proc/ported", "--json"))

    (changed,) = payload["changed_callees"]
    assert (changed["callee"], changed["problems"]) == (
        "/datum/component/thing/proc/Initialize",
        ["no parameter silent"],
    )


def test_a_shorter_override_still_hands_arguments_to_its_parent(tmp_path: Path) -> None:
    source = (
        "/obj/proc/use(user, tool)\n\treturn\n/obj/item/use(user, tool)\n\treturn ..()\n"
        "/obj/item/proc/ported(a, b)\n\tuse(a, b)\n"
    )
    target = "/obj/proc/use(user, tool)\n\treturn\n/obj/item/use(user)\n\treturn ..()\n"
    payload = json.loads(_run(tmp_path, source, target, "/obj/item/proc/ported", "--json"))

    assert payload["changed_callees"] == []


def test_every_call_to_the_callee_is_checked(tmp_path: Path) -> None:
    (changed,) = _changed(tmp_path, "helper(a)\n\thelper(a, silent = 1)\n\thelper(a, b)", "user, silent", "user")

    assert changed["problems"] == ["no parameter silent", "takes 1 arguments, the call passes 2"]


def test_a_callee_on_a_parent_type_is_compared_too(tmp_path: Path) -> None:
    source = "/obj/item/proc/helper(user, tool)\n\treturn\n/obj/item/proc/ported(a, b)\n\tsrc.helper(a, b)\n"
    target = "/obj/item\n/obj/proc/helper(user)\n\treturn\n"
    payload = json.loads(_run(tmp_path, source, target, "/obj/item/proc/ported", "--json"))

    (changed,) = payload["changed_callees"]
    assert (changed["callee"], changed["target"]) == ("/obj/item/proc/helper", "/obj/proc/helper")


def test_the_text_output_shows_the_target_parameters(tmp_path: Path) -> None:
    source = "/proc/helper(user, tool)\n\treturn\n/obj/item/proc/ported(a, b)\n\thelper(a, b)\n"
    output = _run(tmp_path, source, "/obj/item\n/proc/helper(tool, user)\n\treturn\n", "/obj/item/proc/ported")

    assert "different parameters 1" in output
    assert "/proc/helper(tool, user)" in output
    assert "argument 1 is tool, was user" in output
