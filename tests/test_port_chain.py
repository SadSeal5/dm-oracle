"""`port --chain` lists what the missing pieces need in turn."""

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


def _run(tmp_path: Path, source_code: str, target_code: str, *options: str, symbol: str = "/obj/item/gun") -> str:
    """Every target has `/obj/item`, so the parent of the ported type is not part of the chain."""
    roots = []
    for name, text in (("source", source_code), ("target", f"{target_code}/obj/item\n")):
        root = tmp_path / name
        (root / "code").mkdir(parents=True)
        (root / "code" / "a.dm").write_text(text, encoding="utf-8")
        run_index(RepoPaths.discover(root), quiet=True)
        roots.append(root)
    source, target = roots
    res = runner.invoke(app, ["-r", str(target), "port", symbol, "--from", str(source), "--no-source", *options])
    assert res.exit_code == 0, res.output
    return res.stdout


def _chain(tmp_path: Path, source_code: str, target_code: str, *options: str, symbol: str = "/obj/item/gun") -> dict:
    out = _run(tmp_path, source_code, target_code, "--chain", "--json", *options, symbol=symbol)
    return json.loads(out)["chain"]


def _pieces(chain: dict) -> dict[str, dict]:
    return {piece["name"]: piece for file in chain["files"] for piece in file["pieces"]}


STEPS = (
    "#define HEAT 5\n"
    "/obj/item/gun/proc/fire()\n\tnew /obj/bullet(src)\n"
    "/obj/bullet/proc/fly()\n\tburn_up()\n"
    "/proc/burn_up()\n\treturn HEAT\n"
)


def test_every_step_names_the_piece_that_needs_it(tmp_path: Path) -> None:
    pieces = _pieces(_chain(tmp_path, STEPS, ""))

    assert {name: (piece["kind"], piece["needed_by"], piece["depth"]) for name, piece in pieces.items()} == {
        "/obj/bullet": ("type", "/obj/item/gun", 1),
        "/proc/burn_up": ("proc", "/obj/bullet", 2),
        "HEAT": ("define", "/proc/burn_up", 3),
    }


def test_the_report_without_the_option_is_the_same(tmp_path: Path) -> None:
    plain = json.loads(_run(tmp_path / "a", STEPS, "", "--json"))
    full = json.loads(_run(tmp_path / "b", STEPS, "", "--json", "--chain"))

    assert "chain" not in plain
    del full["chain"]
    assert full == plain


def test_pieces_the_target_has_are_not_searched(tmp_path: Path) -> None:
    target = "/obj/bullet/proc/fly()\n"

    assert _chain(tmp_path, STEPS, target)["files"] == []


def test_code_that_needs_itself_ends(tmp_path: Path) -> None:
    source = "/obj/item/gun/proc/fire()\n\tone()\n/proc/one()\n\ttwo()\n/proc/two()\n\tone()\n"

    assert set(_pieces(_chain(tmp_path, source, ""))) == {"/proc/one", "/proc/two"}


@pytest.mark.parametrize("old", ["adjustFireLoss", "Adjust_fire_loss"])
def test_a_renamed_proc_is_named_and_not_followed(tmp_path: Path, old: str) -> None:
    source = (
        "/mob/proc/adjust_fire_loss()\n\tupdate_burns()\n/proc/update_burns()\n"
        "/obj/item/gun/proc/fire(mob/user)\n\tuser.adjust_fire_loss()\n"
    )

    chain = _chain(tmp_path, source, f"/mob/proc/{old}()\n")

    assert chain["files"] == []
    assert chain["renamed"] == [
        {"name": "/mob/proc/adjust_fire_loss", "target": f"/mob/proc/{old}", "needed_by": "/obj/item/gun"}
    ]


def test_a_name_the_source_has_too_is_not_a_rename(tmp_path: Path) -> None:
    source = (
        "/mob/proc/p_they()\n/mob/proc/p_They()\n/obj/item/gun/proc/fire(mob/user)\n\tuser.p_They()\n"
    )

    chain = _chain(tmp_path, source, "/mob/proc/p_they()\n")

    assert chain["renamed"] == []
    assert list(_pieces(chain)) == ["/mob/proc/p_They"]


def test_a_type_with_steps_left_out_of_its_path_is_not_followed(tmp_path: Path) -> None:
    source = (
        "/obj/item/organ/stomach/proc/digest()\n\tacid()\n/proc/acid()\n"
        "/obj/item/gun/proc/fire()\n\tnew /obj/item/organ/stomach\n"
    )

    chain = _chain(tmp_path, source, "/obj/item/organ/internal/stomach\n")

    assert chain["files"] == []
    assert [(item["name"], item["target"]) for item in chain["renamed"]] == [
        ("/obj/item/organ/stomach", "/obj/item/organ/internal/stomach")
    ]


def test_a_type_of_the_same_name_elsewhere_is_another_type(tmp_path: Path) -> None:
    source = "/obj/item/organ/stomach\n/obj/item/gun/proc/fire()\n\tnew /obj/item/organ/stomach\n"

    chain = _chain(tmp_path, source, "/obj/item/bodypart/stomach\n/obj/item/organ\n")

    assert chain["renamed"] == []
    assert list(_pieces(chain)) == ["/obj/item/organ/stomach"]


def test_missing_parent_types_come_along(tmp_path: Path) -> None:
    source = (
        "/obj/round/proc/spin()\n/obj/round/metal/sharp\n"
        "/obj/item/gun/proc/fire()\n\tnew /obj/round/metal/sharp\n/obj/round/metal\n"
    )

    assert set(_pieces(_chain(tmp_path, source, ""))) == {
        "/obj/round", "/obj/round/metal", "/obj/round/metal/sharp",
    }


def test_a_member_of_a_type_in_the_list_is_not_listed(tmp_path: Path) -> None:
    source = (
        "/obj/bullet\n\tvar/speed = 1\n/obj/bullet/proc/fly()\n"
        "/obj/item/gun/proc/fire(obj/bullet/shot)\n\tshot.fly()\n\treturn shot.speed\n"
    )

    assert list(_pieces(_chain(tmp_path, source, ""))) == ["/obj/bullet"]


def test_the_first_value_of_a_var_is_searched(tmp_path: Path) -> None:
    source = (
        "#define FULL 5\n/datum/ammo\n/mob\n\tvar/datum/ammo/spare = /datum/ammo/big\n\tvar/shots = FULL\n"
        "/datum/ammo/big\n/obj/item/gun/proc/fire(mob/user)\n\treturn user.shots + user.spare\n"
    )

    pieces = _pieces(_chain(tmp_path, source, "/mob\n"))

    assert set(pieces) == {"/mob/var/spare", "/mob/var/shots", "FULL", "/datum/ammo", "/datum/ammo/big"}


def test_globals_and_subsystems_are_followed(tmp_path: Path) -> None:
    source = GLOBALS + (
        "GLOBAL_VAR_INIT(shots, new /datum/ammo)\n/datum/ammo\n"
        "SUBSYSTEM_DEF(guns)\n\tname = \"Guns\"\n/datum/controller/subsystem/guns/proc/count()\n\ttally()\n/proc/tally()\n"
        "/obj/item/gun/proc/fire()\n\tSSguns.count()\n\treturn GLOB.shots\n"
    )

    pieces = _pieces(_chain(tmp_path, source, GLOBALS))

    assert {"GLOB.shots", "/datum/ammo", "/datum/controller/subsystem/guns", "/proc/tally"} <= set(pieces)
    assert pieces["GLOB.shots"]["line"] == 3
    assert "SSguns" not in pieces


def test_the_macro_that_declares_a_missing_global_is_listed(tmp_path: Path) -> None:
    source = (
        f"{GLOBALS}#define GLOBAL_ZERO(X) GLOBAL_VAR_INIT(X, 0)\nGLOBAL_ZERO(shots)\n"
        "/obj/item/gun/proc/fire()\n\treturn GLOB.shots\n"
    )

    assert set(_pieces(_chain(tmp_path, source, GLOBALS))) == {"GLOB.shots", "GLOBAL_ZERO"}


def test_a_var_that_a_subtype_declares_in_the_target_is_noted(tmp_path: Path) -> None:
    source = "/mob\n\tvar/skin = 1\n/obj/item/gun/proc/fire(mob/user)\n\treturn user.skin\n"
    target = "/mob/living\n\tvar/skin = 2\n/mob/living/cat\n\tskin = 3\n"

    pieces = _pieces(_chain(tmp_path, source, target))

    assert pieces["/mob/var/skin"]["also_in"] == ["/mob/living/var/skin"]


def test_a_proc_is_noted_where_the_target_declares_it_first(tmp_path: Path) -> None:
    source = "/mob/proc/bleed()\n/obj/item/gun/proc/fire(mob/user)\n\tuser.bleed()\n"
    target = "/mob/living/proc/bleed()\n/mob/living/cat/bleed()\n/obj/proc/bleed()\n"

    pieces = _pieces(_chain(tmp_path, source, target))

    assert pieces["/mob/proc/bleed"]["also_in"] == ["/mob/living/proc/bleed"]


def test_the_limit_says_what_was_left_out(tmp_path: Path) -> None:
    chain = _chain(tmp_path, STEPS, "", "--chain-limit", "1")

    assert set(_pieces(chain)) == {"/obj/bullet", "/proc/burn_up"}
    assert chain["not_followed"] == 1


def test_files_of_the_pieces_are_listed(tmp_path: Path) -> None:
    for name in ("source", "target"):
        (tmp_path / name / "icons").mkdir(parents=True)
        (tmp_path / name / "icons" / "old.dmi").write_bytes(b"old")
    (tmp_path / "source" / "icons" / "bullet.dmi").write_bytes(b"new")
    source = "/obj/item/gun/proc/fire()\n\tnew /obj/bullet\n/obj/bullet\n\ticon = 'icons/bullet.dmi'\n"
    roots = [tmp_path / "source", tmp_path / "target"]
    for root, text in zip(roots, (source, "/obj/item\n"), strict=True):
        (root / "code").mkdir()
        (root / "code" / "a.dm").write_text(text, encoding="utf-8")
        run_index(RepoPaths.discover(root), quiet=True)

    res = runner.invoke(
        app, ["-r", str(roots[1]), "port", "/obj/item/gun", "--from", str(roots[0]), "--json", "--chain"]
    )

    report = json.loads(res.stdout)
    assert report["missing_files"] == []
    assert [file["path"] for file in report["chain"]["missing_files"]] == ["icons/bullet.dmi"]


def test_the_text_output_groups_the_chain_by_file(tmp_path: Path) -> None:
    source = f"{STEPS}/mob/proc/adjust_loss()\n/obj/bullet/proc/hit(mob/victim)\n\tvictim.adjust_loss()\n"

    out = _run(tmp_path, source, "/mob/proc/adjustLoss()\n", "--chain", "--chain-limit", "1")

    text = " ".join(out.split())
    assert "2 missing piece(s) from 1 source file(s), 0 of them not in target" in text
    assert "code/a.dm /obj/bullet, /proc/burn_up" in text
    assert "1 of these were not searched any further" in text
    assert "/mob/proc/adjust_loss → /mob/proc/adjustLoss" in text
