"""`port` compares a ported override with the proc it overrides in the target."""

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
    res = runner.invoke(app, ["-r", str(target), "port", symbol, "--from", str(source), "--no-source", *options])
    assert res.exit_code == 0, res.output
    return res.stdout


def _port(tmp_path: Path, own: str, before: str, after: str, body: str = "world.log << args") -> dict:
    """Port ``/obj/item/use(own)``; ``/obj/proc/use`` takes *before* upstream and *after* here."""
    source = f"/obj/proc/use({before})\n\treturn\n/obj/item/use({own})\n\t{body}\n"
    target = f"/obj/proc/use({after})\n\treturn\n/obj/item\n"
    return json.loads(_run(tmp_path, source, target, "/obj/item/proc/use", "--json"))


@pytest.mark.parametrize(
    ("own", "before", "after", "problems"),
    [
        ("user, tool", "user, tool", "tool, user", ["user gets tool", "tool gets user"]),
        ("mob/living/person, tool", "user, tool", "tool, user", ["person gets tool", "tool gets user"]),
        ("user, tool", "user, tool", "user, amount, tool", ["tool gets amount"]),
        ("user, tool", "user, tool", "user", ["the parent has no parameter for tool"]),
    ],
    ids=["swapped", "own name", "inserted before", "dropped"],
)
def test_an_override_that_does_not_fit_its_parent_is_reported(
    tmp_path: Path, own: str, before: str, after: str, problems: list[str]
) -> None:
    (changed,) = _port(tmp_path, own, before, after)["changed_parents"]

    assert changed == {
        "override": "/obj/item/proc/use",
        "parent": "/obj/proc/use",
        "params": [name.rsplit("/", 1)[-1] for name in own.split(", ")],
        "parent_params": after.split(", "),
        "problems": problems,
    }


@pytest.mark.parametrize(
    ("own", "before", "after", "body"),
    [
        ("user, tool", "user, tool", "user, tool, silent", "return tool"),
        ("user, tool", "user, tool", "person, item", "return tool"),
        ("user, tool", "user, tool", "user, ...", "return tool"),
        ("user, tool, extra", "user, tool", "user, tool", "return extra"),
        ("user, tool", "user, tool", "user", "return user"),
        ("user, tool", "user, tool", "tool, user", "return ..()"),
        ("user, tool", "user, tool", "user", "return user.tool"),
        ("tool, user", "user, tool", "tool, user", "return user"),
    ],
    ids=[
        "new parameter at the end",
        "renamed",
        "variadic",
        "parameter of its own",
        "dropped one not read",
        "moved ones only handed on",
        "same name on another object",
        "named the way the target does",
    ],
)
def test_an_override_that_still_works_is_not_reported(
    tmp_path: Path, own: str, before: str, after: str, body: str
) -> None:
    assert _port(tmp_path, own, before, after, body)["changed_parents"] == []


def test_the_nearest_parent_in_the_target_counts(tmp_path: Path) -> None:
    source = "/obj/proc/use(user, tool)\n\treturn\n/obj/item/gun/use(user, tool)\n\treturn tool\n"
    target = (
        "/obj/proc/use(user, tool)\n\treturn\n/obj/item/use(tool, user)\n\treturn\n/obj/item/gun\n"
    )
    payload = json.loads(_run(tmp_path, source, target, "/obj/item/gun/proc/use", "--json"))

    (changed,) = payload["changed_parents"]
    assert changed["parent"] == "/obj/item/proc/use"


def test_an_override_of_nothing_needs_the_parent_proc(tmp_path: Path) -> None:
    source = "/obj/proc/use(user)\n\treturn\n/obj/item/use(user)\n\treturn user\n"
    payload = json.loads(_run(tmp_path, source, "/obj/item\n", "/obj/item/proc/use", "--json"))

    assert payload["missing_callees"] == ["/obj/proc/use"]
    assert payload["changed_parents"] == []


def test_a_proc_the_target_declares_on_the_type_itself_needs_no_parent(tmp_path: Path) -> None:
    source = "/obj/proc/use(user)\n\treturn\n/obj/item/use(user)\n\treturn user\n"
    target = "/obj/item/proc/use(user)\n\treturn\n"
    payload = json.loads(_run(tmp_path, source, target, "/obj/item/proc/use", "--json"))

    assert payload["missing_callees"] == []


def test_every_member_of_a_ported_type_is_compared(tmp_path: Path) -> None:
    source = (
        "/obj/proc/use(user, tool)\n\treturn\n/obj/proc/drop(user)\n\treturn\n"
        "/obj/item\n\tname = \"item\"\n"
        "/obj/item/use(user, tool)\n\treturn tool\n/obj/item/drop(user)\n\treturn user\n"
    )
    target = "/obj/proc/use(user)\n\treturn\n/obj/proc/drop()\n\treturn\n"
    payload = json.loads(_run(tmp_path, source, target, "/obj/item", "--json"))

    assert {changed["override"] for changed in payload["changed_parents"]} == {
        "/obj/item/proc/use",
        "/obj/item/proc/drop",
    }


def test_the_text_output_shows_the_parent(tmp_path: Path) -> None:
    source = "/obj/proc/use(user, tool)\n\treturn\n/obj/item/use(user, tool)\n\treturn tool\n"
    output = _run(tmp_path, source, "/obj/proc/use(user)\n\treturn\n/obj/item\n", "/obj/item/proc/use")

    assert "different parent 1" in output
    assert "/obj/proc/use(user)" in output
    assert "the parent has no parameter for tool" in output
