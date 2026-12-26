"""`ci` names values that reach another parameter than the one they are for."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_ci_params import _report

from oracle import findings
from oracle.ci import CIReport

SETUP = """/obj/item
/obj/item/tool
/mob/living
/proc/hit(user, target, roll = 1, word = "hit")
	return list(user, target, roll, word)
/proc/look(atom/source, atom/target)
	return list(source, target)
/proc/implant(mob/living/target, mob/user)
	return list(target, user)
/proc/refuse(mob/living/chef, obj/item/thing)
	return list(chef, thing)
/proc/signal(datum/source, mob/living/patient)
	return list(source, patient)
/obj/proc/open(mob/user, density = TRUE)
/obj/door/open(density, mob/user)
/obj/lamp/Initialize(mapload, colour, power)
	return list(colour, power)
"""


def _check(tmp_path: Path, line: str) -> CIReport:
    old = (
        f"{SETUP}\n/obj/proc/go(mob/living/user, atom/target, obj/item/tool/held, word, roll, power, density)\n"
        "\tvar/mob/living/patient\n\treturn\n"
    )
    return _report(tmp_path, {"a.dm": old}, {"a.dm": old.replace("\treturn\n", f"\t{line}\n")})


@pytest.mark.parametrize(
    ("line", "problems"),
    [
        ("hit(user, target, word)", ["argument 3, word, goes to roll, but word is number 4"]),
        ("hit(user, target, word, 1)", ["argument 3, word, goes to roll, but word is number 4"]),
        ("addtimer(CALLBACK(src, GLOBAL_PROC_REF(hit), user, target, word), 1)", ["argument 3, word, goes to roll, but word is number 4"]),
        (
            "hit(target, user, roll)",
            ["argument 1, target, goes to user, but target is number 2", "argument 2, user, goes to target, but user is number 1"],
        ),
        ("signal(patient)", ["argument 1, patient, goes to source, but patient is number 2"]),
        ("new /obj/lamp(src, power)", ["argument 2, power, goes to colour, but power is number 3"]),
        # The names are others, and the types can only be meant the other way round.
        ("refuse(held, user)", ["argument 1, held, goes to chef, but thing is number 2", "argument 2, user, goes to thing, but chef is number 1"]),
        ("refuse(user, held)", []),
        ("hit(user, target, roll, word)", []),
        ("hit(user, target, word = word)", []),
        ("hit(user, target, word, word)", []),
        ("hit(user, target, word, \"tackle\")", []),
        # Leaves it out on purpose.
        ("hit(user, target, word, null)", []),
        ("hit(user, target, word + 1)", []),
        # Both are atoms: looking back from the target is something one can want.
        ("look(target, src)", []),
        ("look(target)", []),
        # The user as the target of an implant, too.
        ("implant(user)", []),
        ("new /obj/lamp(power)", []),
        # Written for the override.
        ("open(density, user)", []),
    ],
)
def test_an_argument_at_the_place_of_another(tmp_path: Path, line: str, problems: list[str]):
    report = _check(tmp_path, line)
    assert [problem for item in report.misfits for problem in item.call.problems] == problems
    assert [item.kind for item in findings.findings_of(report)] == [findings.MISORDERED] * bool(problems)


@pytest.mark.parametrize(
    ("others", "problems"),
    [
        (["hit(target, 1)", "hit(target, 2)"], 0),
        (["hit(target, 1)"], 1),
        # The usual order is the other one.
        (["hit(target, 1)", "hit(target, 2)", *["hit(user, target)"] * 4], 1),
    ],
)
def test_what_many_files_pass_is_meant(tmp_path: Path, others: list[str], problems: int):
    files = {
        f"other{number}.dm": f"/obj/proc/other{number}(user, target)\n\t{call}\n" for number, call in enumerate(others)
    }
    old = f"{SETUP}\n/obj/proc/go(target)\n\treturn\n"
    new = old.replace("\treturn\n", "\thit(target, 0)\n")
    report = _report(tmp_path, {"a.dm": old, **files}, {"a.dm": new, **files})
    assert sum(len(item.call.problems) for item in report.misfits) == problems


def test_a_type_test_around_the_call_counts(tmp_path: Path):
    assert _check(tmp_path, "if(istype(held, /mob/living))\n\t\trefuse(held)").misfits == []


@pytest.mark.parametrize(
    ("test", "problems"),
    [
        # It takes a reagent holder too, whatever its header says.
        ("istype(target, /datum/reagents)", 0),
        # No other type than the header has.
        ("istype(target, /obj/item/cup)", 1),
        ("istype(giver, /datum/reagents)", 1),
    ],
)
def test_a_parameter_the_proc_itself_tests_for_other_types(tmp_path: Path, test: str, problems: int):
    old = f"""/obj/item/cup
/datum/reagents
/mob/living
/obj/proc/pour(obj/target, amount, mob/giver)
	if({test})
		return

/obj/proc/go(mob/living/drinker)
	return
"""
    new = old.replace("drinker)\n\treturn", "drinker)\n\tpour(drinker, 5)")
    assert len(_report(tmp_path, {"a.dm": old}, {"a.dm": new}).misfits) == problems


BASE = """/obj/proc/move(obj/vehicle, mob/user, direction)
	return

/obj/proc/drive(mob/user)
	move(src, user, NORTH)
"""


def _misread(tmp_path: Path, old: str, override: str) -> list[tuple[str, int, str]]:
    report = _report(tmp_path, {"a.dm": old}, {"a.dm": f"{old}\n{override}\n"})
    kinds = [item.kind for item in findings.findings_of(report)]
    assert kinds == [findings.MISREAD] * len(report.misread)
    return [(item.path, item.line, item.problem) for item in report.misread]


def test_an_override_with_its_parameters_elsewhere(tmp_path: Path):
    line = BASE.count("\n") + 2
    assert _misread(tmp_path, BASE, "/obj/car/move(mob/user, direction)\n\tuser.sit(direction)") == [
        (
            "/obj/car/proc/move",
            line,
            "reads user as argument 1, its parent takes that as 2; "
            "reads direction as argument 2, its parent takes that as 3; called at a.dm:5",
        )
    ]


@pytest.mark.parametrize(
    "override",
    [
        # Other names for the same thing.
        "/obj/car/move(obj/car, mob/driver, way)\n\tdriver.sit(way)",
        # The wrong ones are never read.
        "/obj/car/move(mob/user, direction)\n\treturn ..()",
        "/obj/car/move(mob/user, direction)\n\tuser = null\n\tstop(user = 1)\n\tsrc.user()",
        # One more behind the others.
        "/obj/car/move(obj/vehicle, mob/user, direction, speed)\n\tuser.sit(speed)",
        # Its constructor is only called for the type itself.
        "/obj/car/New(user, vehicle)\n\tuser.sit()",
    ],
)
def test_overrides_that_do_no_harm(tmp_path: Path, override: str):
    assert _misread(tmp_path, BASE + "\n/obj/New(vehicle, user)\n", override) == []


@pytest.mark.parametrize(
    ("call", "found"),
    [
        ("move(src, user, NORTH)", 1),
        ("other.move(src, user, NORTH)", 1),
        # Nothing reaches the wrong parameter.
        ("move(null, null)", 0),
        ("move(vehicle = src, user = user)", 0),
        # Written for the override, or for more than the parent takes.
        ("move(user, direction)", 0),
        ("move(src, user, NORTH, 4)", 0),
        ("stop()", 0),
    ],
)
def test_the_parent_has_to_be_called(tmp_path: Path, call: str, found: int):
    old = BASE.replace("move(src, user, NORTH)", call).replace("drive(mob/user)", "drive(mob/user, direction, obj/other)")
    assert len(_misread(tmp_path, old, "/obj/car/move(mob/user, direction)\n\tuser.sit(direction)")) == found


@pytest.mark.parametrize(
    ("header", "call", "found"),
    [
        ("/obj/boat/proc/drive(mob/user)", "move", 0),
        ("/obj/boat/proc/drive(mob/user)", "src.move", 0),
        ("/obj/proc/drive(mob/user, obj/boat/boat)", "boat.move", 0),
        ("/obj/proc/drive(mob/user, obj/thing)", "thing.move", 1),
        ("/obj/proc/drive(mob/user, obj/boat/boat)", "boat.towed.move", 1),
    ],
)
def test_a_call_on_another_type_does_not_reach_it(tmp_path: Path, header: str, call: str, found: int):
    old = "/obj/boat/var/obj/towed\n" + BASE.replace("/obj/proc/drive(mob/user)", header).replace("\tmove(", f"\t{call}(")
    assert len(_misread(tmp_path, old, "/obj/car/move(mob/user, direction)\n\tuser.sit(direction)")) == found


@pytest.mark.parametrize(("sent", "found"), [("rod, slot", 1), ("rod, slot, user", 0)])
def test_a_signal_handler(tmp_path: Path, sent: str, found: int):
    """The source comes first. A signal with more than the parent takes was not written for the parent."""
    old = (
        '#define COMSIG_SLOTTED "slotted"\n'
        "/obj/lure/proc/on()\n\tRegisterSignal(src, COMSIG_SLOTTED, PROC_REF(slotted))\n"
        "/obj/lure/proc/slotted(datum/source, obj/rod, slot)\n\treturn\n"
        f"/obj/proc/put(obj/lure/lure, obj/rod, slot, user)\n\tSEND_SIGNAL(lure, COMSIG_SLOTTED, {sent})\n"
    )
    assert len(_misread(tmp_path, old, "/obj/lure/led/slotted(obj/rod, slot)\n\trod.glow()")) == found


def test_calls_that_use_the_order_of_the_override(tmp_path: Path):
    """The override is meant to differ when others call it its own way. Its own recursion says nothing."""
    header = "/obj/car/move(mob/user, direction)\n\tuser.sit(direction)"
    assert _misread(tmp_path, BASE, f"{header}\n/mob/proc/ride(obj/car/car)\n\tcar.move(src, 4)") == []
    (tmp_path / "again").mkdir()
    assert len(_misread(tmp_path / "again", BASE, f"{header}\n\tmove(user, direction)")) == 1


def test_an_override_that_follows_another(tmp_path: Path):
    """What the first one changed is reported there, not at each one below it."""
    header = "/obj/car/move(mob/user, direction)\n\tuser.sit(direction)"
    found = _misread(tmp_path, BASE, f"{header}\n/obj/car/fast{header.removeprefix('/obj/car')}")
    assert [path for path, *_ in found] == ["/obj/car/proc/move"]


def test_an_override_that_follows_an_empty_one(tmp_path: Path):
    """`process(mob, delta)` of one kind of object is called its own way, though its first definition does nothing."""
    first = "/obj/car/move(mob/user, direction)\n\treturn"
    second = "/obj/car/fast/move(mob/user, direction)\n\tuser.sit(direction)"
    call = "/mob/proc/ride(obj/car/car)\n\tcar.move(src, 4)"
    assert _misread(tmp_path, BASE, f"{first}\n{second}\n{call}") == []
    (tmp_path / "again").mkdir()
    assert len(_misread(tmp_path / "again", BASE, f"{first}\n{second}")) == 1


def test_a_call_that_gives_the_type_of_the_override(tmp_path: Path):
    old = (
        "/obj/card\n/obj/desk/proc/scan(mob/user, obj/card/card)\n\treturn\n"
        "/obj/desk/proc/use(obj/card/held, mob/user)\n\tscan({})\n"
    )
    override = "/obj/desk/till/scan(obj/card/card)\n\tcard.pay()"
    assert _misread(tmp_path, old.format("held"), override) == []
    (tmp_path / "again").mkdir()
    assert len(_misread(tmp_path / "again", old.format("user"), override)) == 1


def test_an_override_with_the_names_swapped(tmp_path: Path):
    """The types say that its `P` is the parent's `O`."""
    old = (
        "/obj/shot\n/datum/ammo/proc/hit(atom/target, angle, obj/shot/O)\n\treturn\n"
        "/obj/shot/proc/land(datum/ammo/ammo, atom/A)\n\tammo.hit(A, 90, src)\n"
    )
    assert _misread(tmp_path, old, "/datum/ammo/hot/hit(atom/O, angle, obj/shot/P)\n\tburn(O, P)") == []
    (tmp_path / "again").mkdir()
    assert len(_misread(tmp_path / "again", old, "/datum/ammo/hot/hit(obj/shot/O, angle)\n\tburn(O)")) == 1


@pytest.mark.parametrize(("parent_call", "found"), [("", 0), ("\t..()\n", 1)])
def test_a_caller_the_type_replaces(tmp_path: Path, parent_call: str, found: int):
    override = "/obj/car/move(mob/user, direction)\n\tuser.sit(direction)\n"
    assert len(_misread(tmp_path, BASE, f"{override}/obj/car/drive(mob/user)\n\tuser.sit()\n{parent_call}")) == found


@pytest.mark.parametrize(
    ("body", "problems"),
    [
        ("return second", 1),
        # Neither of the two is read, here or below.
        ("return third", 0),
        ("return ..()", 0),
        ("return length(args)", 1),
        # The call has to give the first one, and can leave out the second.
        ("return first.name", 0),
    ],
)
def test_a_value_the_callee_does_not_read(tmp_path: Path, body: str, problems: int):
    old = f"/proc/hit(obj/first, second, third)\n\t{body}\n\n/obj/proc/go(second)\n\treturn\n"
    report = _report(tmp_path, {"a.dm": old}, {"a.dm": old.replace("\treturn\n", "\thit(second)\n")})
    assert len(report.misfits) == problems


@pytest.mark.parametrize(
    ("use", "problems"),
    [
        # Nobody calls it yet, or somebody has a value.
        ("return", 1),
        ("go(1)", 1),
        ("go(number)", 1),
        ("go(second = 1)", 1),
        # What every call leaves empty is empty wherever it goes.
        ("pass()\n\tgo()", 0),
        ("pass()\n\tgo(null)", 0),
        ("pass()", 0),
        ("pass()\n\tpass(1)", 1),
        # Whoever holds the reference can call it with anything.
        ("pass()\n\treturn PROC_REF(go)", 1),
        ("pass()\n\tINVOKE_ASYNC(src, PROC_REF(go))", 0),
        ("pass()\n\tINVOKE_ASYNC(src, PROC_REF(go), 1)", 1),
    ],
)
def test_a_value_that_no_caller_has(tmp_path: Path, use: str, problems: int):
    old = f"""/proc/hit(first, second)
	return list(first, second)

/obj/proc/go(second)
	return

/obj/proc/pass(value)
	go(value)

/obj/proc/use()
	var/number = 1
	{use}
"""
    report = _report(tmp_path, {"a.dm": old}, {"a.dm": old.replace("\treturn\n\n/obj/proc/pass", "\thit(second)\n\n/obj/proc/pass")})
    assert len(report.misfits) == problems


def test_a_null_in_the_place_of_a_default_counts(tmp_path: Path):
    old = """/proc/hit(first = 5, second)
	return list(first, second)

/obj/proc/go(second)
	return

/obj/proc/use()
	go()
"""
    report = _report(tmp_path, {"a.dm": old}, {"a.dm": old.replace("\treturn\n", "\thit(second)\n")})
    assert len(report.misfits) == 1
