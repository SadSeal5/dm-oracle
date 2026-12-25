"""Find values that reach another parameter than the one they are meant for.

DM hands arguments over by position. A call that forgets one in the middle
moves the rest: `neutral_outcome(user, target, tackle_word)` gives the word to
`roll`. An override with its parameters in another order than the proc it
overrides reads the wrong ones whenever a call goes through the parent type.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Iterator

from . import store
from .arguments import _NAMED, Parameter, _constructor, _params, _split_member
from .signal_info import _passed_in
from .signatures import Checker, Mismatch, Misfit, Params

_NAME = re.compile(r"\s*([A-Za-z_]\w*)\s*")
_LITERAL = re.compile(r"\s*(?:-?\d+(?:\.\d+)?|TRUE|FALSE)\s*")
# Every object has these. As an argument they say nothing about the parameter they are for.
_EVERYWHERE = frozenset({"src", "usr", "type", "null", "TRUE", "FALSE"})
# Types so wide that a parameter declared with one can be meant for anything.
_WIDE = frozenset({"", "/datum", "/atom", "/atom/movable", "/list"})
_CONSTRUCTORS = frozenset({"New", "Initialize"})


@dataclass(frozen=True)
class Misread:
    """The override *path* takes its arguments for others than its callers pass."""

    path: str
    file: str
    line: int
    problem: str

    def to_dict(self) -> dict:
        return {"path": self.path, "file": self.file, "line": self.line, "problem": self.problem}


class Order:
    """Compares the names and types of arguments with those of the parameters they reach."""

    def __init__(self, checker: Checker) -> None:
        self.checker = checker
        self.conn = checker.conn
        self._taken: dict[str, list[Parameter] | None] = {}
        self._chains: dict[str, list[str]] = {}

    def misfits(self) -> list[Misfit]:
        """Calls the diff wrote or changed that give an argument to the wrong parameter."""
        found: dict[tuple[str, int, str], Misfit] = {}
        for file, ranges in sorted(self.checker.touched.items()):
            code = self.checker._code_of(file) if ranges else None
            if code is None:
                continue
            for row, _name, passed, line, _last in self.checker.sites(file, code):
                callee = row["callee_path"]
                if row["kind"] == "new":
                    callee = _constructor(self.conn, callee) or callee
                problems = self._misplaced(row, callee, passed)
                if problems:
                    call = Mismatch(row["caller"], file, line, tuple(problems))
                    found.setdefault((file, line, callee), Misfit(callee, call))
        return [found[key] for key in sorted(found)]

    def misread(self) -> list[Misread]:
        """Overrides in the diff that a call through the parent type gives other arguments than they expect."""
        found = []
        for file, ranges in sorted(self.checker.touched.items()):
            if not ranges:
                continue
            rows = self.conn.execute(
                "SELECT s.path, s.start_line, s.end_line FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE f.path = ? AND s.kind IN ('proc', 'verb') AND s.parent IS NOT NULL ORDER BY s.start_line",
                (file,),
            ).fetchall()
            for row in rows:
                if self.checker._is_touched(file, row["start_line"], row["end_line"]):
                    problem = self._read_wrong(row["path"])
                    if problem:
                        found.append(Misread(row["path"], file, row["start_line"], problem))
        return found

    # Calls

    def _misplaced(self, row: sqlite3.Row, callee: str, passed: list[str]) -> list[str]:
        if row["resolution"] in ("ambiguous", "unique", "virtual") or any(
            argument.startswith("arglist(") for argument in passed
        ):
            return []
        named = {match.group(1) for argument in passed if (match := _NAMED.match(argument))}
        positional = [argument.strip() for argument in passed if not _NAMED.match(argument)]
        params = self._parameters(callee) if any(map(_NAME.fullmatch, positional)) else None
        if not params:
            return []
        # The first argument of `new` is the location, and `mapload` stands in its place.
        first = 1 if callee.endswith("/Initialize") and row["kind"] == "new" else 0
        problems = []
        for index, (argument, param) in enumerate(zip(positional, params)):
            if index < first or argument == param.name or not _NAME.fullmatch(argument) or argument in _EVERYWHERE:
                continue
            meant = self._meant(row, callee, argument, param, params)
            if (
                meant is not None
                and params[meant].name not in named
                and self._is_free(row, positional, meant, params)
                and not self._is_read_below(callee, index, argument)
            ):
                problems.append(
                    f"argument {index + 1}, {argument}, goes to {param.name}, but {params[meant].name} is number {meant + 1}"
                )
        return problems

    def _parameters(self, callee: str) -> list[Parameter] | None:
        """The parameters of *callee*, continued by those its ancestors take beyond them."""
        if callee not in self._taken:
            member = _split_member(callee)
            taken: list[Parameter] | None = self._declared(callee)
            if taken is not None and member is not None:
                for owner in self._chain(member[0])[1:]:
                    above = f"{'' if owner == '/' else owner}/proc/{member[1]}"
                    taken += (self._declared(above) or [])[len(taken) :]
            self._taken[callee] = taken
        return self._taken[callee]

    def _declared(self, path: str) -> list[Parameter] | None:
        names = _params(self.conn, path)
        if names is None:
            return None
        types: dict[str, str] = {}
        for row in self.conn.execute("SELECT name, type FROM params WHERE proc_path = ? ORDER BY file_id", (path,)):
            types.setdefault(row["name"], _absolute(row["type"]))
        return [Parameter(name, types[name], "") for name in names]

    def _meant(
        self, row: sqlite3.Row, callee: str, argument: str, param: Parameter, params: list[Parameter]
    ) -> int | None:
        """The position of the parameter that *argument* belongs to, when that is not *param*."""
        given, declared_here = self._type_of(row, argument)
        for position, other in enumerate(params):
            if other.name == argument:
                given = given or other.type
                if param.type in ("", "/datum"):
                    return position
                # `implant(user)` puts the user in the place of a target on purpose, and that works.
                return position if param.type != other.type and not self._related(given, param.type) else None
        if not declared_here or given in _WIDE or param.type in _WIDE or self._related(given, param.type):
            return None
        if self._takes_others(callee, param):
            return None
        fitting = [
            position
            for position, other in enumerate(params)
            if other.type not in _WIDE and other.type in self._chain(given)
        ]
        return fitting[0] if len(fitting) == 1 else None

    def _takes_others(self, callee: str, param: Parameter) -> bool:
        """Whether *callee* itself asks if *param* is of a type its declaration rules out.

        DM does not enforce the type of a parameter. `trans_to(obj/target)` has an
        `istype(target, /datum/reagents)`, so its callers may well pass a mob too.
        """
        return any(
            not self._related(_absolute(row["type"]), param.type)
            for row in self.conn.execute(
                "SELECT type FROM narrowings WHERE proc_path = ? AND name = ?", (callee, param.name)
            )
        )

    def _is_free(self, row: sqlite3.Row, positional: list[str], position: int, params: list[Parameter]) -> bool:
        """Whether the call gives the parameter at *position* nothing that could be meant for it."""
        written = positional[position] if position < len(positional) else ""
        if written in ("", "null") or _LITERAL.fullmatch(written):
            return True
        if written == params[position].name or not _NAME.fullmatch(written):
            return False
        if any(param.name == written for param in params):
            return True
        given, declared_here = self._type_of(row, written)
        wanted = params[position].type
        return declared_here and given not in _WIDE and wanted not in _WIDE and not self._related(given, wanted)

    def _is_read_below(self, callee: str, index: int, argument: str) -> bool:
        """Whether an override has a parameter called *argument* there: the call was written for that one."""
        member = _split_member(callee)
        if member is None or member[0] == "/":
            return False
        return any(
            len(names) > index and names[index] == argument
            for owner, declared in self.checker._definitions(member[1]).items()
            if owner != member[0] and self.checker._is_under(owner, member[0])
            for names in (_params(self.conn, declared["path"]) or (),)
        )

    def _type_of(self, row: sqlite3.Row, name: str) -> tuple[str, bool]:
        """The declared type of the var *name* in the caller, and whether the caller itself declares it.

        Empty where it is unknown, or an `istype` around the call says more.
        """
        caller = row["caller"] or ""
        if self.conn.execute(
            "SELECT 1 FROM narrowings WHERE proc_path = ? AND name = ? AND start_line <= ? AND end_line >= ?",
            (caller, name, row["line"], row["line"]),
        ).fetchone():
            return "", False
        types = {
            _absolute(found["type"])
            for found in self.conn.execute(
                "SELECT type FROM locals WHERE proc_path = ? AND name = ? "
                "UNION SELECT type FROM params WHERE proc_path = ? AND name = ?",
                (caller, name, caller, name),
            )
        }
        if types:
            return (types.pop(), True) if len(types) == 1 else ("", False)
        member = _split_member(caller)
        for owner in self._chain(member[0]) if member and member[0] != "/" else ():
            for var in self.conn.execute(
                "SELECT signature FROM symbols WHERE path = ? AND +kind = 'var' AND signature LIKE 'var/%'",
                (f"{owner}/var/{name}",),
            ):
                declared = var["signature"].partition("=")[0].strip()
                return _absolute(declared.removeprefix("var/").rpartition("/")[0]), False
        return "", False

    def _chain(self, type_path: str) -> list[str]:
        """The type itself and everything it inherits from."""
        if type_path not in self._chains:
            self._chains[type_path] = store.inheritance_chain(self.conn, type_path)
        return self._chains[type_path]

    def _related(self, one: str, other: str) -> bool:
        """Whether a value declared as one of the types can be of the other."""
        if not one or not other:
            return False
        return one in self._chain(other) or other in self._chain(one)

    # Overrides

    def _read_wrong(self, path: str) -> str:
        """What the override *path* reads that a call through a parent type means for something else."""
        member = _split_member(path)
        own = _params(self.conn, path)
        if member is None or not own or member[1] in _CONSTRUCTORS:
            return ""
        used = [position for position, name in enumerate(own) if self._is_used(path, name)]
        defined = self.checker._definitions(member[1])
        for owner in self._chain(member[0])[1:] if used else ():
            above = defined[owner]["path"] if owner in defined else None
            # `parameters` in the report covers a parent whose parameters changed.
            base = _params(self.conn, above) if above and above not in self.checker.before else None
            wrong = _misread(own, base, used) if base else {}
            if not wrong:
                continue
            for file, line, passed in self._callers(above, member[0]):
                # A call with more arguments, or with the very name there, was written for the override.
                given = [name.strip() for name in passed]
                if len(given) > len(base) or any(map(_NAMED.match, given)):
                    continue
                problems = [
                    problem
                    for position, problem in wrong.items()
                    if given[position : position + 1] != [own[position]]
                    and any(
                        place < len(given) and given[place] not in ("", "null")
                        for place in (position, *([base.index(own[position])] if own[position] in base else []))
                    )
                ]
                if problems:
                    return f"{'; '.join(problems)}; called at {file}:{line}"
        return ""

    def _is_used(self, path: str, name: str) -> bool:
        """Whether the proc *path* reads its parameter *name* itself. A bare `..()` only hands it on."""
        for row in self.conn.execute(
            "SELECT s.start_line, s.end_line, f.path AS file FROM symbols s JOIN files f ON f.id = s.file_id "
            "WHERE s.path = ?",
            (path,),
        ).fetchall():
            code = self.checker._code_of(row["file"])
            body = code.lines(row["start_line"] + 1, row["end_line"]) if code else ""
            if re.search(rf"(?<![\w.]){re.escape(name)}\b(?!\s*=(?!=))", body):
                return True
        return False

    def _callers(self, base: str, owner: str) -> Iterator[tuple[str, int, list[str]]]:
        """The calls and signals that run *base*, or the override of the type *owner* in its place."""
        for row in self.conn.execute(
            "SELECT DISTINCT c.callee_raw, c.line, f.path AS file, s.path AS caller "
            "FROM calls c JOIN files f ON f.id = c.file_id LEFT JOIN symbols s ON s.id = c.caller_symbol_id "
            "WHERE c.callee_path = ? AND c.synthetic = 0 AND c.kind IN ('call', 'callback') ORDER BY f.path, c.line",
            (base,),
        ).fetchall():
            if row["callee_raw"] in store.PARENT_CALLS or not self._can_be(row, owner):
                continue
            code = self.checker._code_of(row["file"])
            for site, _name, passed, line, _last in self.checker.sites(row["file"], code, row["line"]) if code else ():
                if site["callee_path"] == base:
                    yield row["file"], line, passed
        for row in self.conn.execute(
            "SELECT DISTINCT sent.signal, sent.line, f.path AS file FROM signals taken "
            "JOIN signals sent ON sent.signal = taken.signal AND sent.kind = 'emit' JOIN files f ON f.id = sent.file_id "
            "WHERE taken.handler_path = ? AND taken.kind = 'register' ORDER BY f.path, sent.line",
            (base,),
        ).fetchall():
            code = self.checker._code_of(row["file"])
            sent = _passed_in(code.calls(row["line"]), row["signal"].partition("(")[0]) if code else None
            if sent is not None:
                # A handler gets the source of the signal first.
                yield row["file"], row["line"], ["(source)", *sent]

    def _can_be(self, row: sqlite3.Row, owner: str) -> bool:
        """Whether the call can run on an object of the type *owner*, as far as the caller tells."""
        receiver, _, name = row["callee_raw"].rpartition(".")
        if receiver and _NAME.fullmatch(receiver) and receiver not in _EVERYWHERE:
            given, _ = self._type_of(row, receiver)
        else:
            # A bare name runs on the caller's own object.
            caller = _split_member(row["caller"] or "")
            given = caller[0] if caller and caller[0] != "/" and receiver in ("", "src") and "/" not in name else ""
        return not given or self._related(given, owner)


def _absolute(type_path: str | None) -> str:
    """`obj/item` from a declaration as `/obj/item`, without words such as `static`."""
    parts = [part for part in (type_path or "").split("/") if part not in ("", "var", "static", "global", "tmp", "const")]
    return "/" + "/".join(parts) if parts else ""


def _misread(own: Params, base: Params, used: list[int]) -> dict[int, str]:
    """By position, the *used* parameters of an override that its parent *base* has elsewhere, or uses for another."""
    found = {}
    for position in used:
        name = own[position]
        if name in base:
            if base.index(name) != position:
                found[position] = f"reads {name} as argument {position + 1}, its parent takes that as {base.index(name) + 1}"
        elif position < len(base) and base[position] in own[: len(base)]:
            found[position] = f"reads {name} as argument {position + 1}, its parent takes {base[position]} there"
    return found
