"""`ci` names calls where a parenthesis in the wrong place gives an argument to the wrong call."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_ci_params import _report

from oracle import findings
from oracle.ci import CIReport

SETUP = """#define CALLBACK new /datum/callback
#define SECONDS *10
/datum/callback/New(thing, proctouse, ...)
/proc/_addtimer(datum/callback/callback, wait = 0, flags = 0)
#define addtimer(args...) _addtimer(args)
/obj/proc/stop()
/obj/proc/say(text, volume)
"""


def _check(tmp_path: Path, line: str) -> CIReport:
    old = SETUP + "\n/obj/proc/go(delay, obj/other)\n\treturn\n"
    return _report(tmp_path, {"a.dm": old}, {"a.dm": old.replace("\treturn\n", f"\t{line}\n")})


@pytest.mark.parametrize(
    ("line", "delay"),
    [
        ("addtimer(CALLBACK(src, PROC_REF(stop), 5 SECONDS))", "5 SECONDS"),
        ("addtimer(CALLBACK(src, PROC_REF(stop), 5 SECONDS), TIMER_UNIQUE)", "5 SECONDS"),
        ("addtimer(CALLBACK(src, PROC_REF(say), \"hi (all)\", other.stop_delay))", "other.stop_delay"),
        ("addtimer(\n\t\tCALLBACK(src, PROC_REF(say), \"hi\", 3),\n\t)", "3"),
        ("addtimer(CALLBACK(src, PROC_REF(stop)), 5 SECONDS)", None),
        ("addtimer(CALLBACK(src, PROC_REF(say), \"hi\", 5 SECONDS), 1)", None),
        # Without a delay the timer runs on the next tick, which can be the point.
        ("addtimer(CALLBACK(src, PROC_REF(stop)))", None),
        ("addtimer(CALLBACK(src, PROC_REF(say), \"5 SECONDS\"))", None),
        ("addtimer(CALLBACK(src, PROC_REF(say), \"hi\", world.time))", None),
    ],
)
def test_a_delay_inside_the_callback(tmp_path: Path, line: str, delay: str | None):
    found = [(item.callee, item.call.line, item.call.problems) for item in _check(tmp_path, line).misfits]
    expected = ("addtimer", 10, (f"has no delay: {delay} is inside CALLBACK(...)",))
    # Said once, although the callback also gets one argument too many.
    assert found == ([expected] if delay else [])


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("if(istype(other, /obj/a || /obj/b))", "tests only /obj/a"),
        ("if(!istype(other, /obj/a || !other.name))", "tests only /obj/a"),
        ("if(istype(other, /obj/a && other.name))", "does not test /obj/a"),
        ("if(locate(/obj/a || /obj/b) in src)", "tests only /obj/a"),
        ("if(istype(other, /obj/a) || istype(other, /obj/b))", ""),
        # A default for a type that may be null.
        ("if(istype(other, other.kind || /obj/a))", ""),
        ("if(istype(other || src, /obj/a))", ""),
    ],
)
def test_types_joined_inside_the_parentheses(tmp_path: Path, line: str, problem: str):
    found = [item.call.problems[0] for item in _check(tmp_path, f"{line}\n\t\treturn").misfits]
    assert len(found) == bool(problem) and all(text.startswith(problem) for text in found)


def test_the_watcher_does_not_call_it_harmless(tmp_path: Path):
    report = _check(tmp_path, "addtimer(CALLBACK(src, PROC_REF(stop), 5 SECONDS))")
    assert [item.kind for item in findings.findings_of(report)] == [findings.MISPLACED]


def test_old_ones_only_count_when_touched(tmp_path: Path):
    text = SETUP + "\n/obj/proc/go()\n\taddtimer(CALLBACK(src, PROC_REF(stop), 5 SECONDS))\n\treturn\n"
    assert _report(tmp_path, {"a.dm": text}, {"a.dm": text.replace("return", "return 1")}).misfits == []
