"""Find values that reach another parameter than the one they are meant for.

DM hands arguments over by position. A call that forgets one in the middle
moves the rest: `neutral_outcome(user, target, tackle_word)` gives the word to
`roll`. An override with its parameters in another order than the proc it
overrides reads the wrong ones whenever a call goes through the parent type.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from typing import Iterator

from . import store
from .arguments import _NAMED, Parameter, _constructor, _params, _split_member, parameters
from .flow import EMPTY, Flow
from .needs import Needs
from .signal_info import _passed_in
from .signatures import Checker, FileCode, Mismatch, Misfit, Params

_NAME = re.compile(r"\s*([A-Za-z_]\w*)\s*")
_LITERAL = re.compile(r"\s*(?:-?\d+(?:\.\d+)?|TRUE|FALSE)\s*")
# Every object has these. As an argument they say nothing about the parameter they are for.
_EVERYWHERE = frozenset({"src", "usr", "type", "null", "TRUE", "FALSE"})
# Types so wide that a parameter declared with one can be meant for anything.
_WIDE = frozenset({"", "/datum", "/atom", "/atom/movable", "/list"})
_CONSTRUCTORS = frozenset({"New", "Initialize"})
# When calls in as many files pass the same var at the same place, they do so on purpose.
_CUSTOM = 3


@dataclass(frozen=True)
class Misread:
    """The override *path* takes its arguments for others than its callers pass."""

    path: str
    file: str
    line: int
    problem: str
    # The proc it overrides, whose parameters the callers go by.
    base: str = ""

    def to_dict(self) -> dict:
        return {"path": self.path, "file": self.file, "line": self.line, "problem": self.problem}


class Order:
    """Compares the names and types of arguments with those of the parameters they reach."""

    def __init__(self, checker: Checker) -> None:
        self.checker = checker
        self.conn = checker.conn
        self._taken: dict[str, list[Parameter] | None] = {}
        self._chains: dict[str, list[str]] = {}
        self._given: dict[str, Counter[tuple[int, str]]] = {}
        self.flow = Flow(checker)
        self.needs = Needs(checker)

    def misfits(self) -> list[Misfit]:
        """Calls the diff wrote or changed that give an argument to the wrong parameter."""
        found: dict[tuple[str, int, str], Misfit] = {}
        for file, ranges in sorted(self.checker.touched.items()):
            code = self.checker._code_of(file) if ranges else None
            if code is None:
                continue
            for row, _name, passed, line, last in self.checker.sites(file, code):
                if not self.checker._is_touched(file, line, last):
                    continue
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
                    problem, base = self._read_wrong(row["path"])
                    if problem:
                        found.append(Misread(row["path"], file, row["start_line"], problem, base))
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
                and not self._is_read_below(row, callee, index, argument)
                and not self._is_custom(callee, index, argument, meant)
                and not self._is_harmless(row, callee, index, argument, meant)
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

    def _is_custom(self, callee: str, index: int, argument: str, meant: int) -> bool:
        """Whether the calls of *callee* pass *argument* at *index* as a rule.

        `key_name(user)` names the user everywhere, though the proc also has a
        parameter `user` for who gets to read it.
        """
        if callee not in self._given:
            calls = [*self.checker._direct(callee), *self.checker._created(callee)]
            self._given[callee] = Counter(
                (place, name)
                for _file, place, name in {
                    (file, place, name.strip())
                    for file, _line, _last, _caller, passed in calls
                    for place, name in enumerate(passed)
                }
            )
        given = self._given[callee]
        return given[index, argument] >= _CUSTOM and given[index, argument] > given[meant, argument]

    def _is_harmless(self, row: sqlite3.Row, callee: str, index: int, argument: str, meant: int) -> bool:
        """Whether *callee* does the same with *argument* at *index* as it would without the mistake."""
        needed = self.needs.of(callee)
        if index in needed and meant not in needed:
            # The call has to give a value here, and can leave out the other.
            return True
        if not self.flow.is_read(callee, {index, meant}):
            return True
        # Nobody has a value for it. A null still takes the place of a default.
        taken = parameters(self.conn, callee) or []
        return (index >= len(taken) or taken[index].default in EMPTY) and not self.flow.is_given(row["caller"], argument)

    def _is_free(self, row: sqlite3.Row, positional: list[str], position: int, params: list[Parameter]) -> bool:
        """Whether the call gives the parameter at *position* nothing that could be meant for it."""
        written = positional[position] if position < len(positional) else ""
        if not written or _LITERAL.fullmatch(written):
            return True
        # A `null` there says that the call leaves it out on purpose.
        if written in ("null", params[position].name) or not _NAME.fullmatch(written):
            return False
        if any(param.name == written for param in params):
            return True
        given, declared_here = self._type_of(row, written)
        wanted = params[position].type
        return declared_here and given not in _WIDE and wanted not in _WIDE and not self._related(given, wanted)

    def _is_read_below(self, row: sqlite3.Row, callee: str, index: int, argument: str) -> bool:
        """Whether an override has a parameter for *argument* there: the call was written for that one."""
        member = _split_member(callee)
        if member is None or member[0] == "/":
            return False
        given, _ = self._type_of(row, argument)
        return any(
            params[index].name == argument or (given not in _WIDE and given == params[index].type)
            for owner, declared in self.checker._definitions(member[1]).items()
            if owner != member[0] and self.checker._is_under(owner, member[0])
            for params in (self._declared(declared["path"]) or [],)
            if len(params) > index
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

    def _read_wrong(self, path: str) -> tuple[str, str]:
        """What the override *path* reads that a call through a parent type means for something else, and that parent."""
        member = _split_member(path)
        own = _params(self.conn, path)
        if member is None or not own or member[1] in _CONSTRUCTORS:
            return "", ""
        used = [position for position, name in enumerate(own) if self._is_used(path, name)]
        between: list[tuple[str, Params]] = []
        defined = self.checker._definitions(member[1])
        for owner in self._chain(member[0])[1:] if used else ():
            above = defined[owner]["path"] if owner in defined else None
            # `parameters` in the report covers a parent whose parameters changed.
            base = _params(self.conn, above) if above and above not in self.checker.before else None
            if not base:
                continue
            wrong = _misread(own, base, used)
            if any(self._is_left_at(wrong, own, base, *closer) for closer in between):
                continue
            between.append((above, base))
            wrong = {
                position: problem
                for position, problem in wrong.items()
                if not self._is_renamed(path, above, position)
            }
            if not wrong or self._has_own_order(path, own, base, wrong):
                continue
            for row, file, line, passed in self._callers(above, member[0]):
                # A call with more arguments, or with a name of the override's own, was written for the override.
                given = [name.strip() for name in passed]
                if len(given) > len(base) or any(map(_NAMED.match, given)) or _fits(given, own, base):
                    continue
                if row is not None and any(self._is_typed_for(row, given, path, above, position) for position in wrong):
                    continue
                problems = [
                    problem
                    for position, problem in wrong.items()
                    if any(
                        place < len(given)
                        and given[place] not in ("", "null")
                        and (row is None or self.flow.is_given(row["caller"], given[place]))
                        for place in (position, *([base.index(own[position])] if own[position] in base else []))
                    )
                ]
                if problems:
                    return f"{'; '.join(problems)}; called at {file}:{line}", above
        return "", ""

    def _is_left_at(self, wrong: dict[int, str], own: Params, base: Params, path: str, params: Params) -> bool:
        """Whether *path*, an override in between, left the order of *base* in the same way already.

        Then that is the one to look at.
        """
        same = [place for place in wrong if params[place : place + 1] == (own[place],)]
        return any(self._is_used(path, own[place]) for place in same) or bool(
            same and self._has_own_order(path, params, base, wrong)
        )

    def _is_typed_for(self, row: sqlite3.Row, given: list[str], path: str, above: str, position: int) -> bool:
        """Whether the var given at *position* is of the type the override declares there, and not of the parent's."""
        own, base = self._declared(path) or [], self._declared(above) or []
        if position >= min(len(given), len(base)) or not _NAME.fullmatch(given[position]) or not base[position].type:
            return False
        passed, _ = self._type_of(row, given[position])
        return self._related(passed, own[position].type) and not self._related(passed, base[position].type)

    def _is_renamed(self, path: str, above: str, position: int) -> bool:
        """Whether the types say that the parameters at *position* are the same under another name.

        `hit(atom/O, obj/shot/P)` over `hit(atom/target, obj/shot/O)`: its `O` is no shot.
        """
        own, base = self._declared(path) or [], self._declared(above) or []
        if position >= len(base) or not own[position].type or own[position].type != base[position].type:
            return False
        namesakes = [
            *(other for other in base if other.name == own[position].name),
            *(other for other in own if other.name == base[position].name),
        ]
        return all(other.type and other.type != own[position].type for other in namesakes)

    def _has_own_order(self, path: str, own: Params, base: Params, wrong: dict[int, str]) -> bool:
        """Whether calls elsewhere that reach the override *path* itself use its order, so that it is meant."""
        calls = [
            [name.strip() for name in passed]
            for *_, caller, passed in self.checker._direct(path)
            if caller != path and len(passed) > min(wrong)
        ]
        return bool(calls) and not any(_fits(given, base, own) for given in calls)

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

    def _callers(self, base: str, owner: str) -> Iterator[tuple[sqlite3.Row | None, str, int, list[str]]]:
        """The calls and signals that run *base*, or the override of the type *owner* in its place."""
        for row in self.conn.execute(
            "SELECT DISTINCT c.kind, c.callee_raw, c.line, f.path AS file, s.path AS caller "
            "FROM calls c JOIN files f ON f.id = c.file_id LEFT JOIN symbols s ON s.id = c.caller_symbol_id "
            "WHERE c.callee_path = ? AND c.synthetic = 0 AND c.kind IN ('call', 'callback') ORDER BY f.path, c.line",
            (base,),
        ).fetchall():
            if (
                row["callee_raw"] in store.PARENT_CALLS
                or not self._can_be(row, owner)
                or self._is_replaced_for(row, owner)
            ):
                continue
            code = self.checker._code_of(row["file"])
            if code and row["kind"] == "callback" and not self._can_be_called_back(row, code, owner):
                continue
            for site, _name, passed, line, _last in self.checker.sites(row["file"], code, row["line"]) if code else ():
                if site["callee_path"] == base:
                    yield row, row["file"], line, passed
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
                yield None, row["file"], row["line"], ["(source)", *sent]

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

    def _can_be_called_back(self, row: sqlite3.Row, code: FileCode, owner: str) -> bool:
        """The same for `INVOKE_ASYNC(dash, TYPE_PROC_REF(/datum/action, Trigger))`, which names the object first."""
        called = re.compile(rf"\b{re.escape(row['callee_raw'])}\b")
        receivers = [
            arguments[0].strip()
            for _name, arguments, _first, _last in code.calls(row["line"])
            if len(arguments) > 1 and called.search(arguments[1])
        ]
        types = [self._type_of(row, receiver)[0] for receiver in receivers if _NAME.fullmatch(receiver)]
        return not types or any(not given or self._related(given, owner) for given in types)

    def _is_replaced_for(self, row: sqlite3.Row, owner: str) -> bool:
        """Whether an object of the type *owner* runs another proc in place of the caller, without this call."""
        receiver, _, name = row["callee_raw"].rpartition(".")
        caller = _split_member(row["caller"] or "")
        if caller is None or caller[0] == "/" or receiver not in ("", "src") or "/" in name:
            return False
        defined = self.checker._definitions(caller[1])
        for above in self._chain(owner):
            if above == caller[0]:
                return False
            if above in defined:
                return not self._calls_parent(defined[above]["path"])
        return False

    def _calls_parent(self, path: str) -> bool:
        return any(
            self.conn.execute(
                "SELECT 1 FROM calls c JOIN symbols s ON s.id = c.caller_symbol_id WHERE s.path = ? AND c.callee_raw = ?",
                (path, raw),
            ).fetchone()
            for raw in store.PARENT_CALLS
        )


def _absolute(type_path: str | None) -> str:
    """`obj/item` from a declaration as `/obj/item`, without words such as `static`."""
    parts = [part for part in (type_path or "").split("/") if part not in ("", "var", "static", "global", "tmp", "const")]
    return "/" + "/".join(parts) if parts else ""


def _fits(given: list[str], own: Params, other: Params) -> bool:
    """Whether a call names a parameter of *own* at its place, where *other* has something else."""
    return any(
        name == mine and other[position : position + 1] != (mine,)
        for position, (name, mine) in enumerate(zip(given, own))
    )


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
