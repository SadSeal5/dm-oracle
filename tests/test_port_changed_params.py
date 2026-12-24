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
        ("addtimer(CALLBACK(src, GLOBAL_PROC_REF(helper), a, b), 5)", "user, tool", "user"),
    ],
    ids=[
        "new optional parameter",
        "unused parameter gone",
        "renamed",
        "inserted after the used ones",
        "variadic",
        "arglist",
        "named in any order",
        "callback",
    ],
)
def test_a_call_that_still_fits_is_not_reported(tmp_path: Path, call: str, before: str, after: str) -> None:
    assert _changed(tmp_path, call, before, after) == []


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
