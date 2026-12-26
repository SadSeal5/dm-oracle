"""Find calls that leave out an argument their callee cannot do without.

DM passes null for an argument the call leaves out, and says nothing. The proc
stops with a runtime error where it reads a var or calls a proc of that null.
A parameter is needed when the proc does so before it tests the parameter, or
hands it to a proc that does.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, replace
from typing import Iterator

from . import store
from .arguments import _NAMED, _split_member, parameters
from .resolve import _MacroTable
from .signatures import _ARGS, ChangedParams, Checker, FileCode, Mismatch, Misfit, Params

# The index only guesses where an ambiguous, unique or virtual call goes.
_CALLS = """
    SELECT DISTINCT c.file_id, c.kind, c.line, c.callee_raw, c.callee_path, f.path AS file, s.path AS caller
    FROM calls c JOIN files f ON f.id = c.file_id
    LEFT JOIN symbols s ON s.id = c.caller_symbol_id
"""
_RESOLVED = """
    c.callee_path IS NOT NULL AND c.synthetic = 0 AND c.kind IN ('call', 'callback')
    AND c.resolution NOT IN ('ambiguous', 'unique', 'virtual')
"""

_TIMER = re.compile(r"\baddtimer\s*\(\s*CALLBACK\b")

_CONDITION = re.compile(r"(?:else\s+)?(?:if|while|switch)\b|else\b")
_ASKS_NULL = r"isnull|QDELETED|QDELING|ASSERT|length|LAZYLEN"
# These are false for null, so they only guard the code that runs when they are true.
_ASKS_KIND = r"is\w+|IS_\w+|HAS_\w+"
_WORD = re.compile(r"(?<![\w.])[A-Za-z_]\w*")
_DEPENDS = re.compile(r"&&|\|\||\?")
_EXIT = re.compile(r"(?:return|CRASH|qdel\(src\))\b")
_STATE = re.compile(r"(!?)\s*([a-z_]\w*)|([a-z_]\w*)\s*([!=]=)\s*(\w+)")


@dataclass(frozen=True)
class Need:
    """The parameter *name* is read at *file*:*line*, in the proc itself or in one it hands it to.

    That happens when the call gives the parameters *given*, and the vars of the object are in the *state*.
    """

    name: str
    file: str
    line: int
    given: frozenset[str] = frozenset()
    state: frozenset[tuple[str, str]] = frozenset()


def _without_differences(name: str, code: str) -> str:
    """*code* without `user != target`, which holds when one of them is null."""
    name = re.escape(name)
    return re.sub(rf"(?<![\w.])(?:{name}\s*!=\s*(?!null\b)\w+|(?!null\b)\w+\s*!=\s*{name})\b(?!\s*[.\[(])", "", code)


def _tested(name: str, code: str, holds: bool = False) -> bool:
    """Whether *code* looks at the parameter *name* as a whole, or gives it a value.

    With *holds*, *code* is a condition that is true where the parameter is read.
    """
    code = _without_differences(name, code)
    name = re.escape(name)
    whole = rf"{name}\b(?!\s*[.\[(])"
    kind = f"(?:{_ASKS_KIND})" if holds else rf"!\s*(?:{_ASKS_KIND})"
    return bool(
        re.search(
            rf"(?<![\w.])(?:!\s*{whole}|(?:{_ASKS_NULL}|{kind})\(\s*{name}\s*[,)]"
            rf"|{name}\s*(?:&&|\|\||\?|=|!=|\bin\b|\bas\b))"
            rf"|(?:&&|\|\||\b(?:if|while|switch)\s*\(|\bin\b|\breturn\b)\s*{whole}",
            code,
        )
    )


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _conditions(lines: list[str], index: int, column: int) -> str:
    """The conditions under which the code at *column* of *lines*[*index*] runs."""
    before = lines[index][:column]
    found = [before] if _DEPENDS.search(before) else []
    depth, in_else = _indent(lines[index]), False
    for line in reversed(lines[:index]):
        if not line.strip():
            continue
        indent, code = _indent(line), line.strip()
        if indent < depth or (in_else and indent == depth):
            if _CONDITION.match(code):
                found.append(code)
                in_else = code.startswith("else")
            else:
                in_else = False
            depth = min(depth, indent)
    return "\n".join(found)


def _runs(name: str, others: list[str], lines: list[str], index: int, column: int) -> bool:
    """Whether the code at that place runs when *name* is left out.

    A condition on another parameter lets the caller choose, so the call can be right.
    """
    conditions = _without_differences(name, _conditions(lines, index, column))
    return (
        not _tested(name, conditions, holds=True)
        and not any(re.search(rf"(?<![\w.]){re.escape(other)}\b", conditions) for other in others)
        and not _knows(name, lines[:index], conditions)
        and not _is_tested_as_other(name, lines[:index], conditions)
    )


def _is_tested_as_other(name: str, before: list[str], conditions: str) -> bool:
    """Whether a var that got the value of *name* has one there, as in `child.parent = new_parent; if(child.parent)`."""
    copied = re.compile(rf"\s*(?:var/(?:\w+/)*)?([\w.]+)\s*=\s*{re.escape(name)}\s*;?\s*")
    return any(
        _tested(match.group(1), conditions, holds=True) for line in before if (match := copied.fullmatch(line))
    )


def _needed_with(others: list[str], lines: list[str], index: int, column: int) -> frozenset[str]:
    """Those of the parameters *others* without which a condition on the place fails, as with `gang = user?.get_gang()`."""
    conditions = _conditions(lines, index, column)
    return frozenset(
        other
        for other in others
        for var in set(_WORD.findall(conditions))
        if _tested(var, conditions, holds=True)
        and any(re.search(rf"(?<![\w.]){var}\s*=\s*{re.escape(other)}\s*\?\s*\.", line) for line in lines[:index])
    )


def _state(lines: list[str], index: int, column: int, own: set[str]) -> frozenset[tuple[str, str]]:
    """What holds for vars of the object where that code runs, as (var, "true" | "false" | "== X" | "!= X").

    Vars in *own* belong to the proc, and those it changes before can have any value.
    """
    parts = [
        (part, False)
        for line in _conditions(lines, index, column).split("\n")
        if not line.lstrip().startswith("else") and "||" not in line and "?" not in line
        for part in line.split("&&")
    ]
    for number, line in enumerate(lines[:index]):
        match = re.fullmatch(r"\s*if\s*\((.*)\)\s*(\S.*)?", line)
        after = match and (match.group(2) or (lines[number + 1].strip() if number + 1 < index else ""))
        # Not one in a block that has ended.
        around = all(_indent(later) >= _indent(line) for later in lines[number : index + 1] if later.strip())
        if match and around and _EXIT.match(after or "") and "&&" not in line:
            parts += [(part, True) for part in match.group(1).split("||")]
    found = set()
    for part, denied in parts:
        # Both `if(!boosted)` and the left side of `boosted && user.ckey`.
        text = re.sub(r"^\s*(?:else\s+)?(?:if|while)\s*\(|^\s*", "", part).strip()
        match = _STATE.fullmatch(text) or _STATE.fullmatch(text.removesuffix(")"))
        if match is None:
            continue
        var = match.group(2) or match.group(3)
        if match.group(2):
            fact = "false" if bool(match.group(1)) != denied else "true"
        else:
            fact = f"{match.group(4) if not denied else {'==': '!=', '!=': '=='}[match.group(4)]} {match.group(5)}"
        if var not in own and not any(re.search(rf"\b{var}\s*[+|-]?=(?!=)", line) for line in lines[:index]):
            found.add((var, fact))
    return frozenset(found)


def _contradict(one: frozenset[tuple[str, str]], other: frozenset[tuple[str, str]]) -> bool:
    """Whether the two states of an object cannot be the same."""
    for var, fact in one:
        for same, second in other:
            if var != same or fact == second:
                continue
            if {fact, second} == {"true", "false"} or fact[2:] == second[2:]:
                return True
            values = fact.partition(" ")[2], second.partition(" ")[2]
            # Two different constants. Two vars could be equal.
            if fact.startswith("==") and second.startswith("==") and all(re.fullmatch(r"[A-Z\d_]+", value) for value in values):
                return True
    return False


def _knows(name: str, before: list[str], conditions: str) -> bool:
    """Whether the *conditions* look at a var that got its value from a test of *name*, such as `has_target`."""
    for var in set(_WORD.findall(conditions)):
        given = re.compile(rf"(?<![\w.]){var}\s*=(?!=)")
        for index, line in enumerate(before):
            if given.search(line) and _tested(name, f"{line}\n{_conditions(before, index, 0)}", holds=True):
                return True
    return False


def _first_read(name: str, others: list[str], lines: list[str]) -> tuple[int, int] | None:
    """Index of the first line that reads a member of *name*, and the column, unless it was tested before."""
    read = re.compile(rf"(?<![\w.]){re.escape(name)}\s*(?:\.\s*\w|\[)")
    for index, line in enumerate(lines):
        match = read.search(line)
        if match:
            before = "\n".join([*lines[:index], line[: match.start()]])
            runs = not _tested(name, before) and _runs(name, others, lines, index, match.start())
            return (index, match.start()) if runs else None
    return None


def _macro_needs(params: list[str], body: str) -> set[int]:
    """Positions of the arguments a macro reads a member of, whatever they are."""
    found = set()
    for position, param in enumerate(params):
        read = re.search(rf"(?<![\w.]){re.escape(param)}\s*\.\s*\w", body)
        if read and not _DEPENDS.search(body, 0, read.start()) and not _tested(param, body[: read.start()]):
            found.add(position)
    return found


def _position_of(name: str, passed: list[str]) -> int | None:
    """Where a call hands on the parameter *name*."""
    return next((index for index, argument in enumerate(passed) if argument.strip() == name), None)


def _is_absent(argument: str) -> bool:
    return argument.strip() in ("", "null")


def merge_changes(changes: list[ChangedParams], more: list[ChangedParams]) -> list[ChangedParams]:
    """Both lists, with one entry per proc and one mismatch per call."""
    merged = {item.path: item for item in changes}
    for item in more:
        known = merged.setdefault(item.path, item)
        if known is item:
            continue
        calls = {(call.file, call.line): call for call in known.calls}
        for call in item.calls:
            same = calls.get((call.file, call.line))
            problems = (*same.problems, *call.problems) if same else call.problems
            calls[call.file, call.line] = replace(call, problems=problems)
        known.calls = [calls[key] for key in sorted(calls)]
    return [merged[path] for path in sorted(merged)]


class Needs:
    """The needed parameters of procs, by position, and the calls that leave them out."""

    def __init__(self, checker: Checker) -> None:
        self.checker = checker
        self.conn = checker.conn
        self._known: dict[str, dict[int, Need]] = {}
        self._macros: dict[str, set[int]] | None = None

    def misfits(self) -> list[Misfit]:
        """Calls the diff wrote or changed that leave out a needed argument."""
        found: dict[tuple[str, int, str], Misfit] = {}
        for file, ranges in sorted(self.checker.touched.items()):
            if not ranges:
                continue
            for row, passed, line, last in self._sites("f.path = ?", file):
                if self.checker._is_touched(file, line, last):
                    problems = self._left_out(row, passed, line)
                    if problems:
                        call = Mismatch(row["caller"], file, line, tuple(problems))
                        found.setdefault((file, line, row["callee_path"]), Misfit(row["callee_path"], call))
        return [found[key] for key in sorted(found)]

    def left_behind(self) -> list[ChangedParams]:
        """Calls the diff did not touch that leave out a needed parameter it added."""
        changes = []
        for path, before in self.checker.before.items():
            after = self.checker.after[path]
            calls = {}
            for row, passed, line, last in self._sites("c.callee_path = ?", path):
                if not self.checker._is_touched(row["file"], line, last):
                    problems = self._left_out(row, passed, line, known=before)
                    if problems:
                        calls[row["file"], line] = Mismatch(row["caller"], row["file"], line, tuple(problems))
            if calls:
                changes.append(ChangedParams(path, before, after, [calls[key] for key in sorted(calls)]))
        return changes

    def of(self, path: str) -> dict[int, Need]:
        if path not in self._known:
            # A proc that reaches itself adds nothing.
            self._known[path] = {}
            self._known[path] = self._find(path)
        return self._known[path]

    @property
    def macros(self) -> dict[str, set[int]]:
        """What `SEND_SIGNAL(target, ...)` and other macros need, by name."""
        if self._macros is None:
            rows = self.conn.execute("SELECT name, value FROM defines WHERE value LIKE '(%' ORDER BY id").fetchall()
            self._macros = {
                name: needs
                for name, (params, body, _variadic) in _MacroTable(rows).functions.items()
                if (needs := _macro_needs(params, body))
            }
        return self._macros

    def _left_out(self, row: sqlite3.Row, passed: list[str], line: int, known: Params = ()) -> list[str]:
        """The needed parameters the call on *line* does not give, except those in *known*."""
        if row["callee_raw"] in store.PARENT_CALLS and not passed:
            # `..()` hands on everything.
            return []
        needs = self.of(row["callee_path"])
        if not needs or any(argument.startswith("arglist(") for argument in passed):
            return []
        named = {match.group(1) for argument in passed if (match := _NAMED.match(argument))}
        positional = [argument for argument in passed if not _NAMED.match(argument)]
        return [
            f"leaves out {need.name}, needed at {need.file}:{need.line}"
            for position, need in sorted(needs.items())
            if need.name not in named
            and need.name not in known
            and (position >= len(positional) or _is_absent(positional[position]))
            and self._is_met(need, row["callee_path"], passed)
            and not self._is_ruled_out(need, row, line)
            and not self._is_dropped_below(row, position)
        ]

    def _is_dropped_below(self, row: sqlite3.Row, position: int) -> bool:
        """Whether a subtype of the caller's type overrides the callee without this parameter.

        A type that only calls `OpenFire()` for its subtypes, which take nothing,
        never runs the definition it inherits.
        """
        caller, callee = _split_member(row["caller"] or ""), _split_member(row["callee_path"])
        if row["callee_raw"] in store.PARENT_CALLS or "." in row["callee_raw"] or not caller or not callee:
            return False
        defined = self.checker._definitions(callee[1])
        queue = list(self.checker._children_of(caller[0])) if len(defined) > 1 else []
        while queue:
            owner = queue.pop()
            queue.extend(self.checker._children_of(owner))
            if owner in defined and len(parameters(self.conn, defined[owner]["path"]) or ()) <= position:
                return True
        return False

    def _sites(self, where: str, value: str | int) -> Iterator[tuple[sqlite3.Row, list[str], int, int]]:
        """The calls that run their callee with known arguments, which are empty for `..()`."""
        rows = self.conn.execute(f"{_CALLS} WHERE {where} AND {_RESOLVED} ORDER BY f.path, c.line", (value,))
        for row in rows.fetchall():
            code = self.checker._code_of(row["file"])
            for called, passed, line, last in self.checker.passed_by(row, code) if code else ():
                if row["kind"] == "callback" and called != "INVOKE_ASYNC" and not _TIMER.search(code.lines(line, line)):
                    # Whoever runs the callback can add arguments.
                    continue
                yield row, passed, line, last

    def _find(self, path: str) -> dict[int, Need]:
        params = parameters(self.conn, path)
        rows = self.conn.execute(
            "SELECT s.id, s.start_line, s.end_line, f.path AS file FROM symbols s JOIN files f ON f.id = s.file_id "
            "WHERE s.path = ?",
            (path,),
        ).fetchall()
        code = self.checker._code_of(rows[0]["file"]) if params and len(rows) == 1 else None
        if not params or code is None:
            return {}
        proc = rows[0]
        lines = code.lines(proc["start_line"], proc["end_line"]).split("\n")
        if any(map(_ARGS.search, lines)):
            return {}
        # The header can only name them.
        lines[0] = ""
        found, handed = {}, None
        for position, param in enumerate(params):
            if param.default != "null":
                continue
            others = [other.name for other in params if other.name != param.name]
            place = _first_read(param.name, others, lines) or self._macro_read(
                param.name, others, lines, code, proc["start_line"]
            )
            if place is not None:
                found[position] = Need(
                    param.name,
                    proc["file"],
                    proc["start_line"] + place[0],
                    _needed_with(others, lines, *place),
                    _state(lines, *place, self._own(path)),
                )
                continue
            if handed is None:
                handed = list(self._sites("c.caller_symbol_id = ?", proc["id"]))
            for row, passed, line, _last in handed:
                callee = row["callee_path"]
                index = line - proc["start_line"]
                everything = row["callee_raw"] in store.PARENT_CALLS and not passed
                target = position if everything else _position_of(param.name, passed)
                need = self.of(callee).get(target) if target is not None else None
                if need is None or not everything and not self._is_met(need, callee, passed):
                    continue
                call = re.search(rf"\b{re.escape(callee.rsplit('/', 1)[-1])}\b|\.\.", lines[index])
                column = call.start() if call else 0
                before = "\n".join([*lines[:index], lines[index][:column]])
                if not _tested(param.name, before) and _runs(param.name, others, lines, index, column):
                    found[position] = Need(
                        param.name,
                        need.file,
                        need.line,
                        _needed_with(others, lines, index, column),
                        _state(lines, index, column, self._own(path)),
                    )
                    break
        return found

    def _own(self, path: str) -> set[str]:
        """The names of the parameters and local vars of the proc *path*."""
        return {
            row["name"]
            for row in self.conn.execute(
                "SELECT name FROM locals WHERE proc_path = ? UNION SELECT name FROM params WHERE proc_path = ?", (path, path)
            )
        }

    def _is_met(self, need: Need, callee: str, passed: list[str]) -> bool:
        """Whether the call gives *callee* all that it takes to come to the place of *need*."""
        names = [param.name for param in parameters(self.conn, callee) or []]
        named = {match.group(1) for argument in passed if (match := _NAMED.match(argument))}
        positional = [argument for argument in passed if not _NAMED.match(argument)]
        given = named.union(name for name, argument in zip(names, positional) if not _is_absent(argument))
        return need.given <= given

    def _is_ruled_out(self, need: Need, row: sqlite3.Row, line: int) -> bool:
        """Whether the caller has just made sure that its object is in another state than *need* takes."""
        if not need.state or "." in row["callee_raw"].removeprefix("src."):
            return False
        code = self.checker._code_of(row["file"])
        caller = self.conn.execute(
            "SELECT start_line, end_line FROM symbols WHERE path = ? AND file_id = ? AND start_line <= ? AND end_line >= ?",
            (row["caller"], row["file_id"], line, line),
        ).fetchone()
        if code is None or caller is None:
            return False
        lines = code.lines(caller["start_line"], line).rstrip("\n").split("\n")
        column = max(lines[-1].find(row["callee_raw"].rpartition(".")[2]), 0)
        return _contradict(need.state, _state(lines, len(lines) - 1, column, self._own(row["caller"])))

    def _macro_read(
        self, name: str, others: list[str], lines: list[str], code: FileCode, start: int
    ) -> tuple[int, int] | None:
        """Index and column of the first line that gives *name* to a macro that needs it."""
        for index, line in enumerate(lines):
            if name not in line:
                continue
            for macro, arguments, _first, _last in code.calls(start + index, self.macros):
                needed = self.macros.get(macro, set())
                if not any(argument.strip() == name for place, argument in enumerate(arguments) if place in needed):
                    continue
                column = line.index(macro)
                before = "\n".join([*lines[:index], line[:column]])
                runs = not _tested(name, before) and _runs(name, others, lines, index, column)
                return (index, column) if runs else None
        return None
