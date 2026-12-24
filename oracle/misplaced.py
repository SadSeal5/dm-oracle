"""Find arguments that a parenthesis in the wrong place gives to the wrong call.

`addtimer(CALLBACK(src, PROC_REF(stop), 5 SECONDS))` gives the delay to the
callback, so the timer runs at once. In `istype(thing, /obj/a || /obj/b)` the
`||` is worked out first, so only `/obj/a` is tested. Both compile.
"""

from __future__ import annotations

import re

from .arguments import _arguments
from .signatures import Checker, Mismatch, Misfit

TIMER = "addtimer"
_TYPE_TESTS = ("istype", "ispath", "locate")
CHECKED = frozenset((TIMER, *_TYPE_TESTS))

_CALLBACK = re.compile(r"\s*CALLBACK\s*(?=\()")
_TYPE = re.compile(r"\s*(/\w+(?:/\w+)*)\s*")
# What a delay looks like. Any other last argument may well belong to the callback,
# since a timer without a delay is a way to wait for the next tick.
_DELAY = re.compile(
    r".*\b(?:DECISECONDS?|SECONDS?|MINUTES?|HOURS?|TICKS?)\b.*"
    r"|\s*\d+(?:\.\d+)?\s*"
    r"|\s*(?:\w+\.)*\w*(?:delay|time|period|duration|cooldown|interval)s?\s*",
    re.IGNORECASE | re.DOTALL,
)


def find_misplaced(checker: Checker) -> list[Misfit]:
    """The calls the diff wrote or changed that close a parenthesis too late."""
    found = []
    for file, ranges in sorted(checker.touched.items()):
        code = checker._code_of(file) if ranges else None
        if code is None:
            continue
        row = checker.conn.execute("SELECT id FROM files WHERE path = ?", (file,)).fetchone()
        for name, arguments, line, last in code.calls(names=CHECKED):
            if row is None or not checker._is_touched(file, line, last):
                continue
            problem = _timer_problem(arguments) if name == TIMER else _type_problem(arguments)
            if problem:
                found.append(Misfit(name, Mismatch(checker._proc_at(row["id"], line), file, line, (problem,))))
    return found


def _timer_problem(arguments: list[str]) -> str:
    match = _CALLBACK.match(arguments[0]) if arguments else None
    if match is None or (len(arguments) > 1 and not arguments[1].lstrip(" (").startswith("TIMER_")):
        return ""
    passed = _arguments(arguments[0], match.end()) or []
    # The first two are the object and its proc.
    if len(passed) < 3 or not _DELAY.fullmatch(passed[-1]) or passed[-1].strip() == "world.time":
        return ""
    return f"has no delay: {' '.join(passed[-1].split())} is inside CALLBACK(...)"


def _type_problem(arguments: list[str]) -> str:
    """A path before a top-level `||` or `&&` decides the result: it is never null."""
    tested = arguments[-1] if arguments else ""
    match = _TYPE.match(tested)
    operator = tested[match.end() : match.end() + 2] if match else ""
    if operator == "||":
        return f"tests only {match.group(1)}: || is inside the parentheses, so the rest is ignored"
    if operator == "&&":
        return f"does not test {match.group(1)}: && is inside the parentheses, so only its right side counts"
    return ""
