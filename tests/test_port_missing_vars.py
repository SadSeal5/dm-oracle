"""`port` reports the vars a ported symbol uses that the target does not declare."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

runner = CliRunner()

GLOBALS = (
    "#define GLOBAL_VAR_INIT(X, V) /datum/controller/global_vars/var/global/##X = V\n"
    "#define SUBSYSTEM_DEF(X) var/global/datum/controller/subsystem/##X/SS##X\n"
)


def _missing(tmp_path: Path, source_code: str, target_code: str, symbol: str = "/obj/item/proc/ported") -> list[str]:
    roots = []
    for name, text in (("source", source_code), ("target", target_code)):
        root = tmp_path / name
        (root / "code").mkdir(parents=True)
        (root / "code" / "a.dm").write_text(text, encoding="utf-8")
        run_index(RepoPaths.discover(root), quiet=True)
        roots.append(root)
    source, target = roots
    res = runner.invoke(
        app, ["-r", str(target), "port", symbol, "--from", str(source), "--no-source", "--json"]
    )
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)["missing_vars"]


ITEM = "/obj/item\n\tvar/charge = 1\n"


@pytest.mark.parametrize(
    "body",
    ["return charge", "return src.charge", "charge = 5", 'return "at [charge]"', "return src?.charge"],
    ids=["bare", "src", "assigned", "embedded", "null-safe"],
)
def test_a_var_of_src_is_reported(tmp_path: Path, body: str) -> None:
    source = f"{ITEM}/obj/item/proc/ported()\n\t{body}\n"

    assert _missing(tmp_path, source, "/obj/item\n") == ["/obj/item/var/charge"]


def test_a_var_the_target_declares_on_a_parent_type_is_there(tmp_path: Path) -> None:
    source = f"{ITEM}/obj/item/proc/ported()\n\treturn charge\n"

    assert _missing(tmp_path, source, "/obj\n\tvar/charge\n/obj/item\n") == []


def test_a_var_is_looked_up_on_the_type_of_its_receiver(tmp_path: Path) -> None:
    """`/turf` has a `charge` in the target, but the receiver is a `/obj/cell`."""
    source = (
        "/obj/cell\n\tvar/charge = 1\n/obj/item\n\tvar/obj/cell/cell\n"
        "/obj/item/proc/ported()\n\treturn cell.charge\n"
    )
    target = "/obj/cell\n\tname = \"cell\"\n/obj/item\n\tvar/obj/cell/cell\n/turf\n\tvar/charge\n"

    assert _missing(tmp_path, source, target) == ["/obj/cell/var/charge"]


def test_an_untyped_receiver_counts_only_when_no_type_has_the_var(tmp_path: Path) -> None:
    source = "/obj/cell\n\tvar/charge = 1\n/obj/item\n/obj/item/proc/ported(thing)\n\treturn thing.charge\n"

    assert _missing(tmp_path / "a", source, "/obj/item\n") == ["/obj/cell/var/charge"]
    assert _missing(tmp_path / "b", source, "/obj/item\n/turf\n\tvar/charge\n") == []


@pytest.mark.parametrize(
    "body",
    [
        "/obj/item/proc/ported(charge)\n\treturn charge\n",
        "/obj/item/proc/ported()\n\tvar/charge = 2\n\treturn charge\n",
        "/obj/item/proc/ported()\n\treturn list(charge = 2)\n",
        "/obj/item/proc/ported()\n\treturn name\n",
        "/obj/item/proc/ported()\n\t// charge\n\treturn \"charge\"\n",
    ],
    ids=["param", "local", "named argument", "engine var", "comment and string"],
)
def test_a_word_that_is_not_the_var_is_not_reported(tmp_path: Path, body: str) -> None:
    assert _missing(tmp_path, ITEM + body, "/obj/item\n") == []


def test_globals_and_subsystems_declared_by_macros_are_reported(tmp_path: Path) -> None:
    source = (
        GLOBALS + "GLOBAL_VAR_INIT(shared, 1)\nGLOBAL_VAR_INIT(fresh, 1)\nSUBSYSTEM_DEF(old)\nSUBSYSTEM_DEF(brand)\n"
        "/obj/item/proc/ported()\n\treturn GLOB.shared + GLOB.fresh + SSold.name + SSbrand.name\n"
    )
    target = GLOBALS + "GLOBAL_VAR_INIT(shared, 1)\nSUBSYSTEM_DEF(old)\n/obj/item\n"

    assert _missing(tmp_path, source, target) == ["GLOB.fresh", "SSbrand"]


def test_a_type_port_reports_the_inherited_vars_it_sets(tmp_path: Path) -> None:
    source = f"{ITEM}/obj/item/widget\n\tvar/own = 1\n\tcharge = 5\n/obj/item/widget/proc/go()\n\treturn own\n"

    assert _missing(tmp_path, source, "/obj/item\n", "/obj/item/widget") == ["/obj/item/var/charge"]


@pytest.mark.parametrize(
    ("body", "found"),
    [
        ("var/obj/cell/kind = /obj/cell\n\treturn kind::charge", True),
        ("return /obj/cell::charge", True),
        ('return "holds [/obj/cell::charge]"', True),
        ("return /obj/cell::size", False),
        ("return /obj/cell::charge()", False),
    ],
    ids=["typed-var", "path", "embedded", "both-have-it", "proc"],
)
def test_a_var_read_with_two_colons_is_looked_up_on_that_type(tmp_path: Path, body: str, found: bool) -> None:
    source = f"/obj/cell\n\tvar/charge = 1\n\tvar/size = 1\n/obj/item/proc/ported()\n\t{body}\n"
    target = "/obj/cell\n\tvar/size = 1\n/obj/item\n"

    assert _missing(tmp_path, source, target) == (["/obj/cell/var/charge"] if found else [])


def test_a_var_of_another_type_is_not_taken_for_one_of_src(tmp_path: Path) -> None:
    """`/obj/cell::charge` reads the cell's var, which the target has."""
    source = f"{ITEM}/obj/cell\n\tvar/charge = 1\n/obj/item/proc/ported()\n\treturn /obj/cell::charge\n"

    assert _missing(tmp_path, source, "/obj/cell\n\tvar/charge = 1\n/obj/item\n") == []
