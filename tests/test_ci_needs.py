"""`ci` names the calls that leave out an argument their callee cannot do without."""

from __future__ import annotations

from pathlib import Path

import pytest

from helpers import ci_report, misfits, old_calls

USE = "/obj/gun/proc/pull()\n\treturn\n"
CALLEE = "/obj/gun/proc/fire"


def _problems(tmp_path: Path, procs: str, call: str, **files: str) -> list[tuple[str, ...]]:
    others = {f"{name}.dm": text for name, text in files.items()}
    report = ci_report(tmp_path, {"gun.dm": procs, "use.dm": USE, **others}, {"use.dm": USE.replace("return", call)})
    return [problems for _callee, _caller, _line, problems in misfits(report)]


@pytest.mark.parametrize(
    ("body", "needed"),
    [
        ("user.drop()", True),
        ("var/x = user.loc", True),
        ("for(var/i in 1 to 3)\n\t\tuser.drop()", True),
        ("if(broken)\n\t\tuser.drop()", True),
        ("if(user != target)\n\t\tuser.drop()", True),
        ("return target == user", False),
        ("user?.drop()", False),
        ("if(!user)\n\t\treturn\n\tuser.drop()", False),
        ("if(isnull(user))\n\t\treturn\n\tuser.drop()", False),
        ("if(user)\n\t\tuser.drop()", False),
        ("if(broken && user)\n\t\tuser.drop()", False),
        ("return user && user.drop()", False),
        ("user = user || target\n\tuser.drop()", False),
        ("return length(args) + user.loc", False),
        # Null is no mob, so only the code behind a yes is safe.
        ("if(ismob(user))\n\t\tuser.drop()", False),
        ("if(!ismob(user))\n\t\treturn\n\tuser.drop()", False),
        ("if(ismob(user))\n\t\treturn\n\tuser.drop()", True),
        # Another var remembers the answer.
        ("var/has_user = FALSE\n\tif(istype(user))\n\t\thas_user = TRUE\n\tif(has_user)\n\t\tuser.drop()", False),
        ("var/has_user = ismob(user)\n\tif(has_user && broken)\n\t\tuser.drop()", False),
        ("var/ready = TRUE\n\tif(ready)\n\t\tuser.drop()", True),
        # The caller chose a target for which no user is needed.
        ("if(target == 1)\n\t\tuser.drop()", False),
        ("if(target)\n\t\treturn\n\telse\n\t\tuser.drop()", False),
        ("switch(target)\n\t\tif(1)\n\t\t\tuser.drop()", False),
    ],
)
def test_when_a_parameter_is_needed(tmp_path: Path, body: str, needed: bool):
    found = _problems(tmp_path, f"/obj/gun/var/broken\n\n{CALLEE}(target, mob/user)\n\t{body}\n", "fire(1)")
    assert bool(found) == needed
    if needed:
        assert found[0][0].startswith("leaves out user, needed at gun.dm:")


@pytest.mark.parametrize(
    ("header", "call", "problems"),
    [
        ("fire(target, mob/user)", "fire(1, null)", True),
        ("fire(target, mob/user)", "fire(, )", True),
        ("fire(target, mob/user)", "fire(1, src)", False),
        ("fire(target, mob/user)", "fire(user = src)", False),
        ("fire(target, mob/user = usr)", "fire(1)", False),
        ("fire(target, mob/user)", "fire(arglist(list(1, 2)))", False),
        ("fire(target, mob/user)", "INVOKE_ASYNC(src, PROC_REF(fire), 1)", True),
        ("fire(target, mob/user)", "addtimer(CALLBACK(src, PROC_REF(fire), 1), 5)", True),
        # Whoever runs this one can add the user.
        ("fire(target, mob/user)", "var/later = CALLBACK(src, PROC_REF(fire), 1)", False),
    ],
)
def test_when_a_call_leaves_it_out(tmp_path: Path, header: str, call: str, problems: bool):
    found = _problems(tmp_path, f"/obj/gun/proc/{header}\n\tuser.drop()\n", call)
    assert found == ([("leaves out user, needed at gun.dm:2",)] if problems else [])


def test_a_parameter_that_is_handed_on(tmp_path: Path):
    """To another proc, to the parent with a bare `..()`, and to a macro that reads it."""
    procs = (
        "#define SEND_SIGNAL(target, sig, arguments...) ( !target._listeners?[sig] ? 0 : target.send(sig) )\n"
        "/obj/proc/hold(mob/user)\n\tuser.drop()\n\n"
        "/obj/gun/hold(mob/user)\n\t. = ..()\n\n"
        "/obj/gun/proc/fire(mob/user)\n\treturn hold(user)\n\n"
        "/obj/gun/proc/aim(mob/user)\n\tSEND_SIGNAL(user, 1)\n\n"
        "/obj/gun/proc/safe(mob/user)\n\tif(user)\n\t\thold(user)\n\n"
        "/obj/gun/proc/loop(mob/user)\n\treturn loop(user)\n"
    )
    calls = "hold()\n\tfire()\n\taim()\n\tsafe()\n\tloop()"
    assert _problems(tmp_path, procs, calls) == [
        ("leaves out user, needed at gun.dm:3",),
        ("leaves out user, needed at gun.dm:3",),
        ("leaves out user, needed at gun.dm:12",),
    ]


def test_a_named_argument_to_the_parent_hands_on_nothing_else(tmp_path: Path):
    procs = "/obj/proc/fall(mob/faller, flags)\n\tfaller.land()\n"
    old = "/obj/cliff/fall(mob/faller, flags)\n\treturn ..()\n"
    report = ci_report(tmp_path, {"obj.dm": procs, "cliff.dm": old}, {"cliff.dm": old.replace("..()", "..(flags = 1)")})
    assert [problems for *_, problems in misfits(report)] == [("leaves out faller, needed at obj.dm:2",)]


def test_a_type_that_calls_for_its_subtypes(tmp_path: Path):
    """The subtypes take no target, so the inherited definition is not what runs."""
    procs = "/obj/proc/open_fire(atom/target)\n\ttarget.hit()\n\n/obj/gun/laser/open_fire()\n\treturn\n"
    assert _problems(tmp_path, procs, "open_fire()") == []


def test_a_new_needed_parameter_and_an_old_call(tmp_path: Path):
    old = "/obj/gun/proc/fire(target)\n\treturn\n"
    use = "/obj/gun/proc/pull()\n\tfire(1)\n\tfire(1, src)\n"
    new = "/obj/gun/proc/fire(target, mob/user)\n\tuser.drop()\n"
    report = ci_report(tmp_path, {"gun.dm": old, "use.dm": use}, {"gun.dm": new})
    assert old_calls(report) == [("/obj/gun/proc/pull", 2, ("leaves out user, needed at gun.dm:2",))]
    assert misfits(report) == []


def test_an_old_need_is_not_the_diffs_fault(tmp_path: Path):
    old = "/obj/gun/proc/fire(target, mob/user)\n\tuser.drop()\n"
    use = "/obj/gun/proc/pull()\n\tfire(1)\n"
    new = "/obj/gun/proc/fire(target, mob/user, silent)\n\tuser.drop()\n"
    report = ci_report(tmp_path, {"gun.dm": old, "use.dm": use}, {"gun.dm": new})
    assert old_calls(report) == [] and misfits(report) == []


@pytest.mark.parametrize(
    ("body", "call", "needed"),
    [
        # What it needs the user for takes a target, too.
        ("var/place = target?.loc\n\tif(place)\n\t\tuser.drop()", "fire()", False),
        ("var/place = target?.loc\n\tif(place)\n\t\tuser.drop()", "fire(1)", True),
        ("var/place = target?.loc\n\tif(place)\n\t\tuser.drop()", "fire(target = 1)", True),
        ("var/place = target?.loc\n\tuser.drop()", "fire()", True),
        # Another var holds the user where it is tested.
        ("target.owner = user\n\tif(target.owner)\n\t\tuser.drop()", "fire(1)", False),
        ("var/mob/living/owner\n\tif(ismob(target))\n\t\towner = user\n\tif(owner)\n\t\towner.drop()\n\tuser.drop()", "fire(1)", True),
    ],
)
def test_a_need_that_depends_on_other_vars(tmp_path: Path, body: str, call: str, needed: bool):
    assert bool(_problems(tmp_path, f"{CALLEE}(obj/target, mob/user)\n\t{body}\n", call)) == needed


@pytest.mark.parametrize(
    ("body", "call", "needed"),
    [
        ("if(broken)\n\t\tuser.drop()", "if(!broken)\n\t\tfire()", False),
        ("if(broken)\n\t\tuser.drop()", "if(broken)\n\t\tfire()", True),
        ("if(broken)\n\t\tuser.drop()", "if(broken)\n\t\treturn\n\tfire()", False),
        ("if(!broken)\n\t\treturn\n\tuser.drop()", "if(!broken)\n\t\tfire()", False),
        ("if(state == OPEN)\n\t\tuser.drop()", "if(state == SHUT)\n\t\tfire()", False),
        ("if(state == OPEN)\n\t\tuser.drop()", "if(state != OPEN)\n\t\tfire()", False),
        ("if(state == OPEN)\n\t\tuser.drop()", "if(state == OPEN)\n\t\tfire()", True),
        ("if(broken)\n\t\tuser.drop()", "if(state)\n\t\tif(broken)\n\t\t\treturn\n\tfire()", True),
        # Two vars can be equal.
        ("if(state == broken)\n\t\tuser.drop()", "if(state == other)\n\t\tfire()", True),
        # One of two conditions is enough, or the var is another by then.
        ("if(broken)\n\t\tuser.drop()", "if(!broken || state)\n\t\tfire()", True),
        ("if(broken)\n\t\tuser.drop()", "if(!broken)\n\t\tbroken = TRUE\n\t\tfire()", True),
        ("broken = TRUE\n\tif(broken)\n\t\tuser.drop()", "if(!broken)\n\t\tfire()", True),
        # The state of another gun.
        ("if(broken)\n\t\tuser.drop()", "var/obj/gun/other\n\tif(!broken)\n\t\tother.fire()", True),
        ("if(broken)\n\t\tuser.drop()", "var/broken\n\tif(!broken)\n\t\tfire()", True),
    ],
)
def test_a_need_in_another_state_of_the_object(tmp_path: Path, body: str, call: str, needed: bool):
    code = f"/obj/gun/var/broken\n/obj/gun/var/state\n/obj/gun/var/other\n\n{CALLEE}(mob/user)\n\t{body}\n"
    assert bool(_problems(tmp_path, code, call)) == needed
