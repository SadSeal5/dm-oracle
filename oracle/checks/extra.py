"""Find calls that pass more arguments than their callee takes, or a name it does not have.

BYOND drops the extra ones without a word, and stops at an unknown name only
when the call runs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Iterator

from .. import store
from ..arguments import COMPONENT_CALLS, NAMED, handed_on, nearest_proc, signature_of, split_member
from ..codebase import READS_ARGS, Codebase, FileCode, called_name
from ..findings import EXTRA, Finding

# Callee, line, caller, what is wrong with the arguments.
_Written = tuple[str, int, str | None, list[str]]


def find(codebase: Codebase) -> Iterator[Finding]:
    """Calls the diff wrote or changed that pass more, or other, arguments than their callee takes."""
    extra = _Extra(codebase)
    for file, code in codebase.touched_code():
        found = set()
        for callee, line, caller, problems in [*extra.written(file, code), *extra.handed(file, code)]:
            if problems and (line, callee) not in found:
                found.add((line, callee))
                yield Finding(EXTRA, file, line, callee, "; ".join(problems), proc=caller, against=callee)


@dataclass
class _Accepted:
    """What a call can pass: the longest list and all names among the procs it can reach."""

    width: int = 0
    names: set[str] = field(default_factory=set)
    # `...` in the header, or `args` in the body: the proc reads whatever it gets.
    open_ended: bool = False

    def add(self, params: Iterable[str], skipped: int = 0) -> None:
        kept = list(params)[skipped:]
        self.width = max(self.width, len(kept))
        self.names.update(kept)

    def problems(self, passed: list[str]) -> list[str]:
        if self.open_ended or any(item.startswith("arglist(") for item in passed):
            return []
        named = [match.group(1) for item in passed if (match := NAMED.match(item))]
        problems = [f"no parameter {name}" for name in named if name not in self.names]
        count = len(passed) - len(named)
        if count > self.width:
            problems.append(f"takes {self.width} arguments, the call passes {count}")
        return problems


class _Extra:
    def __init__(self, codebase: Codebase) -> None:
        self.codebase = codebase
        self.conn = codebase.conn
        self._known: dict[tuple[str, bool], _Accepted] = {}

    def written(self, file: str, code: FileCode) -> Iterable[_Written]:
        """The calls of *file* the index resolved, with what is wrong with their arguments."""
        for row, called, passed, line, last in self.codebase.sites(file, code):
            if not passed or not self.codebase.is_touched(file, line, last):
                continue
            callee = row["callee_path"]
            if row["kind"] == "new":
                problems = self._constructed(callee).problems(passed)
            else:
                problems = self._accepted(callee).problems(passed)
                if problems and called_name(row["callee_raw"]) == "UnregisterSignal" and _was_registered(code, passed):
                    continue
                if problems and called not in store.PARENT_CALLS:
                    # The receiver can be of a subtype whose override takes more.
                    problems = self._accepted(callee, overrides=True).problems(passed)
            yield callee, line, row["caller"], problems

    def handed(self, file: str, code: FileCode) -> Iterable[_Written]:
        """What `AddComponent` and its relatives in *file* hand on."""
        file_id = self.codebase.file_id(file)
        for name, arguments, line, last in code.calls(names=COMPONENT_CALLS):
            handed = handed_on(name, arguments)
            if file_id is None or not handed or not self.codebase.is_touched(file, line, last):
                continue
            owner, proc, _ = handed[0]
            callee = nearest_proc(self.conn, owner, proc)
            if callee is None:
                continue
            # A second component of the type gets the arguments in
            # `InheritComponent(new_one, is_original, ...)`.
            accepted = _Accepted()
            written = arguments[COMPONENT_CALLS[name][0] + 1 :]
            for reader, skipped in [(proc, len(rest) - len(written)) for _, proc, rest in handed] + [
                ("InheritComponent", 2)
            ]:
                path = nearest_proc(self.conn, owner, reader)
                if path is not None:
                    self._accept(accepted, path, skipped)
            yield callee, line, self.codebase.proc_at(file_id, line), accepted.problems(written)

    def _constructed(self, owner: str) -> _Accepted:
        """What `new` of the type *owner* can pass. An atom's `New` hands on to `Initialize`."""
        accepted = _Accepted()
        for name in ("New", "Initialize"):
            path = nearest_proc(self.conn, owner, name)
            if path is not None:
                self._accept(accepted, path)
        return accepted if accepted.width else _Accepted(open_ended=True)

    def _accepted(self, callee: str, overrides: bool = False) -> _Accepted:
        """What a call to the proc *callee* can pass, also counting its overrides on request."""
        if (callee, overrides) in self._known:
            return self._known[callee, overrides]
        accepted = self._known[callee, overrides] = _Accepted()
        self._accept(accepted, callee)
        member = split_member(callee)
        if overrides and member is not None and member[0] != "/":
            for path in self.codebase.overrides_below(*member):
                if accepted.open_ended:
                    break
                self._accept(accepted, path)
        return accepted

    def _accept(self, accepted: _Accepted, path: str, skipped: int = 0) -> None:
        signature = signature_of(self.conn, path)
        if (
            signature is None
            or signature.open_ended
            # Declared by a macro: nothing tells what it takes.
            or self.codebase.declared(path) is None
            or any(map(self._reads_args, self._upwards(path)))
        ):
            accepted.open_ended = True
        else:
            accepted.add(signature.reachable, skipped)

    def _upwards(self, path: str) -> list[str]:
        """*path* and the definitions it overrides, which get its arguments through `..()`."""
        member = split_member(path)
        if member is None or member[0] == "/":
            return [path]
        defined = self.codebase.definitions(member[1])
        chain = store.inheritance_chain(self.conn, member[0])[1:]
        return [path, *(defined[owner]["path"] for owner in chain if owner in defined)]

    def _reads_args(self, path: str) -> bool:
        for row in self.codebase.places_of(path):
            code = self.codebase.code_of(row["file"])
            if code is None or READS_ARGS.search(code.lines(row["start_line"], row["end_line"])):
                return True
        return False


def _was_registered(code: FileCode, passed: list[str]) -> bool:
    """`UnregisterSignal(x, SIGNAL, PROC_REF(y))` where the file registers that very pair.

    The handler was copied along and does no harm. Without such a line the call
    may well have been meant to register.
    """
    wanted = ["".join(item.split()) for item in passed[1:]]
    return len(wanted) == 2 and any(
        ["".join(item.split()) for item in arguments[1:3]] == wanted
        for _, arguments, _, _ in code.calls(names=("RegisterSignal", "RegisterSignals"))
    )
