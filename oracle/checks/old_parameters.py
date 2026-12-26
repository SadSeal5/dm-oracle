"""Find what still uses the old parameters of a proc whose parameters changed.

DM checks few of these mistakes: an argument that lands in another parameter
compiles, and so does one too many. The proc then runs with the wrong values.
A call the diff did not touch was written for the old parameters, so comparing
the two lists tells which of its arguments now mean something else.
"""

from __future__ import annotations

from typing import Iterator, NamedTuple

from .. import store
from ..arguments import Signature, call_problems, param_names, signature_of, split_member
from ..codebase import Codebase, Params
from ..findings import OLD_PARAMETERS, Finding
from .missing import Needs

# File, line, caller, what is wrong with the arguments.
_Written = tuple[str, int, str | None, list[str]]


class _Place(NamedTuple):
    """One place that still fits the old parameters. *proc* is the caller or the override."""

    proc: str | None
    file: str
    line: int
    problems: list[str]


def find(codebase: Codebase) -> Iterator[Finding]:
    left = _LeftBehind(codebase)
    for path in codebase.before:
        for place in left.places(path):
            yield Finding(
                OLD_PARAMETERS, place.file, place.line, path, "; ".join(place.problems), proc=place.proc, against=path
            )


class _LeftBehind:
    """Compares the old and new parameters of the procs that the diff changed."""

    def __init__(self, codebase: Codebase) -> None:
        self.codebase = codebase
        self.conn = codebase.conn

    def places(self, path: str) -> list[_Place]:
        return [*self._calls(path), *self._against_parent(path), *self._overrides(path)]

    def _calls(self, path: str) -> list[_Place]:
        found: dict[tuple[str, int], tuple[str | None, dict[str, None]]] = {}
        for file, line, caller, problems in [*self._misread_calls(path), *self._short_calls(path)]:
            found.setdefault((file, line), (caller, {}))[1].update(dict.fromkeys(problems))
        return [_Place(caller, file, line, list(problems)) for (file, line), (caller, problems) in found.items()]

    def _misread_calls(self, path: str) -> Iterator[_Written]:
        """Calls whose arguments now reach other parameters, or none."""
        before, after = self._old_signature(path), signature_of(self.conn, path)
        if after is None:
            return
        corrected = self._is_corrected(path)
        code = self.codebase
        for file, line, last, caller, passed in [*code.direct(path), *code.created(path), *code.attached(path)]:
            if code.is_touched(file, line, last) or any(argument.startswith("arglist(") for argument in passed):
                continue
            if corrected and len(passed) > len(before.own):
                # Written for the parent's parameters, which *path* now has too.
                continue
            problems = call_problems(passed, before, after)
            if problems:
                yield file, line, caller, problems

    def _short_calls(self, path: str) -> Iterator[_Written]:
        """Calls that leave out a needed parameter the diff added."""
        needs = self.codebase.shared(Needs)
        for row, passed, line, last in needs.sites("c.callee_path = ?", path):
            if not self.codebase.is_touched(row["file"], line, last):
                problems = needs.left_out(row, passed, line, known=self.codebase.before[path])
                if problems:
                    yield row["file"], line, row["caller"], problems

    def _old_signature(self, path: str) -> Signature:
        """The parameters *path* had, continued by those its ancestors had beyond that."""
        own = reachable = self.codebase.before[path]
        member = split_member(path)
        if member is not None:
            defined = self.codebase.definitions(member[1])
            for ancestor in store.inheritance_chain(self.conn, member[0])[1:]:
                if ancestor in defined:
                    base = defined[ancestor]["path"]
                    params = self.codebase.before.get(base) or param_names(self.conn, base) or ()
                    reachable += params[len(reachable) :]
        return Signature(own, reachable, False)

    def _overrides(self, path: str) -> list[_Place]:
        """Overrides of *path* that read its old parameters."""
        member = split_member(path)
        if member is None or member[0] == "/":
            return []
        owner, name = member
        defined = self.codebase.definitions(name)
        found = []
        queue = list(self.codebase.children_of(owner))
        while queue:
            child = queue.pop()
            row = defined.get(child)
            if row is None:
                queue.extend(self.codebase.children_of(child))
                continue
            after = param_names(self.conn, row["path"])
            if after is None:
                continue
            problems = self._drift(path, row["path"], after)
            if problems:
                found.append(_Place(row["path"], row["file"], row["start_line"], problems))
        return found

    def _parent_params(self, path: str) -> Params | None:
        """Parameters of the definition *path* overrides, unless they changed too."""
        member = split_member(path)
        if member is None or member[0] == "/":
            return None
        defined = self.codebase.definitions(member[1])
        for ancestor in store.inheritance_chain(self.conn, member[0])[1:]:
            if ancestor in defined:
                base = defined[ancestor]["path"]
                return None if base in self.codebase.before else param_names(self.conn, base)
        return None

    def _is_corrected(self, path: str) -> bool:
        """Whether an override went from other parameters than its parent's to the same ones."""
        parent = self._parent_params(path)
        return parent is not None and bool(
            _shifted(parent, self.codebase.before[path]) and not _shifted(parent, self.codebase.after[path])
        )

    def _against_parent(self, path: str) -> list[_Place]:
        """*path* itself, when it moved away from an override above it that did not change."""
        parent, row = self._parent_params(path), self.codebase.declared(path)
        if parent is None or row is None:
            return []
        old = _shifted(parent, self.codebase.before[path])
        problems = [item for item in _shifted(parent, self.codebase.after[path]) if item not in old]
        return [_Place(path, row["file"], row["start_line"], problems)] if problems else []

    def _drift(self, base: str, override: str, after: Params) -> list[str]:
        old_base, new_base = self.codebase.before[base], self.codebase.after[base]
        old_override = self.codebase.before.get(override, after)
        old = _shifted(old_base, old_override)
        problems = [problem for problem in _shifted(new_base, after) if problem not in old]
        problems += [
            f"reads {name}, which is no longer passed"
            for name in after[len(new_base) :]
            if name in old_base and name not in new_base
        ]
        return problems


def _shifted(base: Params, override: Params) -> dict[str, None]:
    """Positions where an override reads another argument than the one it is passed."""
    return {
        f"argument {index + 1} is {theirs}, the override reads {mine}": None
        for index, (theirs, mine) in enumerate(zip(base, override))
        if theirs != mine and (theirs in override or mine in base)
    }
