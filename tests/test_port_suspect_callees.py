"""`port` points at calls that fit the target's parameters but may mean something else there."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

runner = CliRunner()

_PORTED = "/mob/living/proc/ported"


def _run(tmp_path: Path, source_code: str, target_code: str, *options: str) -> str:
    roots = []
    for name, text in (("source", source_code), ("target", target_code)):
        root = tmp_path / name
        (root / "code").mkdir(parents=True)
        (root / "code" / "a.dm").write_text(text, encoding="utf-8")
        run_index(RepoPaths.discover(root), quiet=True)
        roots.append(root)
    source, target = roots
    res = runner.invoke(
        app, ["-r", str(target), "port", _PORTED, "--from", str(source), "--no-source", *options]
    )
    assert res.exit_code == 0, res.output
    return res.stdout


def _notes(tmp_path: Path, call: str, source_code: str, target_code: str) -> list[str]:
    """The notes on *call*, written in a ported proc; it never counts as a call that does not fit."""
    ported = f"{_PORTED}()\n\t{call}\n"
    payload = json.loads(_run(tmp_path, f"{source_code}\n{ported}", target_code, "--json"))
    assert payload["changed_callees"] == []
    return [note for callee in payload["suspect_callees"] for note in callee["problems"]]


def test_an_argument_that_lands_in_another_parameter_is_reported(tmp_path: Path) -> None:
    source = "/mob/living/proc/gib(no_brain, no_organs)\n\treturn\n"
    target = "/mob/living/proc/gib(drop_bitflags = NONE)\n\treturn\n"

    assert _notes(tmp_path, "gib(FALSE)", source, target) == ["argument 1 is drop_bitflags, was no_brain"]


@pytest.mark.parametrize("call", ["gib()", "gib(null)"])
def test_an_argument_that_is_not_given_lands_nowhere(tmp_path: Path, call: str) -> None:
    source = "/mob/living/proc/gib(no_brain)\n\treturn\n"
    target = "/mob/living/proc/gib(drop_bitflags = NONE)\n\treturn\n"

    assert _notes(tmp_path, call, source, target) == []


@pytest.mark.parametrize(
    ("before", "after", "suspect"),
    [
        ("D", "to_delete", False),
        ("reagent", "target_reagent", False),
        ("StealFocus", "steal_focus", False),
        ("obj/item/tool", "obj/item/wrench/used", False),
        ("obj/item/tool", "mob/user", True),
        ("proximity_flag", "list/modifiers", True),
    ],
)
def test_a_renamed_parameter_is_not_reported(tmp_path: Path, before: str, after: str, suspect: bool) -> None:
    types = "/obj/item/wrench\n/mob/user_type\n"
    notes = _notes(
        tmp_path,
        "act(src)",
        f"{types}/mob/living/proc/act({before})\n\treturn\n",
        f"{types}/mob/living/proc/act({after})\n\treturn\n",
    )

    assert bool(notes) == suspect


def test_types_are_related_through_the_inheritance_of_the_game(tmp_path: Path) -> None:
    """`/mob` is not below `/atom/movable` by its path, but it inherits from it."""
    notes = _notes(
        tmp_path,
        "act(src)",
        "/mob/living/proc/act(mob/speaker)\n\treturn\n",
        "/mob/living/proc/act(atom/movable/source)\n\treturn\n",
    )

    assert notes == []


@pytest.mark.parametrize("call", ["explode(src, 1)", "explode(src, 1, null)", "explode(src, 1, flames = null)"])
def test_a_changed_default_is_reported_when_the_argument_is_left_out(tmp_path: Path, call: str) -> None:
    source = "/proc/explode(origin, light = 0, flames = 0)\n\treturn\n"
    target = "/proc/explode(origin, light = 0, flames = null)\n\tif(isnull(flames))\n\t\tflames = light\n"

    assert _notes(tmp_path, call, source, target) == ["flames is left out and defaults to null, was 0"]


@pytest.mark.parametrize("call", ["explode(src, 1, 2)", "explode(src, flames = 2)"])
def test_a_changed_default_does_not_matter_for_a_given_argument(tmp_path: Path, call: str) -> None:
    source = "/proc/explode(origin, light = 0, flames = 0)\n\treturn\n"
    target = "/proc/explode(origin, light = 0, flames = null)\n\treturn\n"

    assert _notes(tmp_path, call, source, target) == []


@pytest.mark.parametrize(
    ("before", "after", "same"),
    [
        ("0", "FALSE", True),
        ("null", "FALSE", True),
        ("20", "2 SECONDS", True),
        ("(1<<1)", "FLAG", True),
        ("'sound/a.ogg'", "'sound/effects/a.ogg'", True),
        ("null", "amount", True),
        ("null", "src.amount", True),
        ("TRUE", "FALSE", False),
        ("6 SECONDS", "2 SECONDS", False),
        ("0", "null", False),
        ("null", "FLAG", False),
        ('"a, b"', '"c"', False),
    ],
)
def test_defaults_are_compared_by_value(tmp_path: Path, before: str, after: str, same: bool) -> None:
    macros = "#define SECONDS *10\n#define FLAG (1<<1)\n/mob/living/var/amount = 3\n"
    notes = _notes(
        tmp_path,
        "act()",
        f"{macros}/mob/living/proc/act(value = {before})\n\treturn\n",
        f"{macros}/mob/living/proc/act(value = {after})\n\treturn\n",
    )

    assert notes == ([] if same else [f"value is left out and defaults to {after}, was {before}"])


@pytest.mark.parametrize("swap", [False, True])
def test_a_default_the_body_sets_is_the_same_in_the_header(tmp_path: Path, swap: bool) -> None:
    codes = [
        "/proc/announce(players)\n\tif(!players)\n\t\tplayers = GLOB.player_list\n",
        "/proc/announce(players = GLOB.player_list)\n\treturn\n",
    ]

    assert _notes(tmp_path, "announce()", *(reversed(codes) if swap else codes)) == []


def test_an_override_without_a_default_gets_the_one_of_its_parent(tmp_path: Path) -> None:
    source = "/mob/proc/speak(text, range = 7)\n\treturn\n"
    target = f"{source}/mob/living/speak(text, range)\n\treturn ..()\n"

    assert _notes(tmp_path, "speak(1)", source, target) == []


def test_comments_and_line_breaks_in_a_header_do_not_hide_a_default(tmp_path: Path) -> None:
    source = "/proc/explode(\n\torigin,\n\tlight = 0, // no flames\n\tflames = 0,\n)\n\treturn\n"
    target = "/proc/explode(\n\torigin,\n\tlight = 0, // no flames\n\tflames = 5,\n)\n\treturn\n"

    assert _notes(tmp_path, "explode(src)", source, target) == [
        "flames is left out and defaults to 5, was 0"
    ]


def test_new_of_a_base_type_is_not_compared_with_initialize(tmp_path: Path) -> None:
    """The base `New` keeps the board and hands the rest on to the same `Initialize`."""
    source = (
        "/atom/proc/Initialize(mapload)\n\treturn\n"
        "/obj/machinery/belt/Initialize(mapload, new_direction)\n\treturn\n"
    )
    target = f"{source}/obj/machinery/New(loc, obj/item/board, ...)\n\treturn ..()\n"

    assert _notes(tmp_path, "new /obj/machinery/belt(src, 4)", source, target) == []


def test_the_text_report_keeps_them_apart_from_calls_that_do_not_fit(tmp_path: Path) -> None:
    text = _run(
        tmp_path,
        f"/mob/living/proc/gib(no_brain)\n\treturn\n{_PORTED}()\n\tgib(TRUE)\n",
        "/mob/living/proc/gib(drop_bitflags)\n\treturn\n",
    )

    flat = " ".join(text.split())
    assert "worth checking 1 callee(s) that take the call but may mean something else in target" in flat
    assert "argument 1 is drop_bitflags, was no_brain" in flat
    assert "different parameters" not in flat
