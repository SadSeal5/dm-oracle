"""Find what still uses the old parameters of a proc whose parameters changed.

DM checks few of these mistakes: an argument that lands in another parameter
compiles, and so does one too many. The proc then runs with the wrong values.
A call the diff did not touch was written for the old parameters, so comparing
the two lists tells which of its arguments now mean something else.
"""

from __future__ import annotations

import bisect
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Container, Iterable, Iterator

from . import query, store
from .dm_text import code_only
from .arguments import (
    _CALLBACKS,
    _COMPONENT_CALLS,
    _NAMED,
    _PROC_REFERENCE,
    _arguments,
    _call_problems,
    _constructor,
    _handed_on,
    _nearest_proc,
    _params,
    _Signature,
    _signature,
    _split_member,
)
from .resolve import _matching_paren

Params = tuple[str, ...]
# File, first line, last line, caller, arguments.
_Site = tuple[str, int, int, str | None, list[str]]
# Callee, line, caller, what is wrong with the arguments.
_Written = tuple[str, int, str | None, list[str]]
# Index row, name as written, arguments, first line, last line.
Site = tuple[sqlite3.Row, str, list[str], int, int]

_ARGS = re.compile(r"\bargs\b")

# These hand what follows a proc reference to that proc.
_STORING = _CALLBACKS | {"VERB_CALLBACK"}

_CALLED = re.compile(r"(?<!\w)([A-Za-z_]\w*|\.\.)\s*\(")

# In front of a callee, these mean that more of it is to the left.
_LONGER_CALLEE = re.compile(r"[\w.:?/)\]]")


@dataclass(frozen=True)
class Mismatch:
    """One place that still fits the old parameters. *path* is the caller or the override."""

    path: str | None
    file: str
    line: int
    problems: tuple[str, ...]


@dataclass
class ChangedParams:
    """A proc whose parameters changed, with the calls and overrides left behind."""

    path: str
    before: Params
    after: Params
    calls: list[Mismatch] = field(default_factory=list)
    overrides: list[Mismatch] = field(default_factory=list)

    def to_dict(self) -> dict:
        def rows(items: list[Mismatch]) -> list[dict]:
            return [
                {"path": item.path, "file": item.file, "line": item.line, "problems": list(item.problems)}
                for item in items
            ]

        return {
            "path": self.path,
            "before": list(self.before),
            "after": list(self.after),
            "calls": rows(self.calls),
            "overrides": rows(self.overrides),
        }


@dataclass(frozen=True)
class Misfit:
    """A call in the diff that passes arguments its callee does not take, or leaves out one it needs."""

    callee: str
    call: Mismatch

    def to_dict(self) -> dict:
        return {
            "callee": self.callee,
            "path": self.call.path,
            "file": self.call.file,
            "line": self.call.line,
            "problems": list(self.call.problems),
        }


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
        named = [match.group(1) for item in passed if (match := _NAMED.match(item))]
        problems = [f"no parameter {name}" for name in named if name not in self.names]
        count = len(passed) - len(named)
        if count > self.width:
            problems.append(f"takes {self.width} arguments, the call passes {count}")
        return problems


def params_by_proc(rows: Iterable[tuple[str, str, str | None, int]]) -> dict[str, Params]:
    """Parameter names per proc from `ParsedFile.params`, without procs whose list is unclear."""
    names: dict[str, list[str]] = {}
    unclear: set[str] = set()
    for path, name, _type, position in rows:
        if position == 1 and path in names:
            unclear.add(path)
        found = names.setdefault(path, [])
        if position != len(found) + 1:
            unclear.add(path)
        found.append(name)
    return {path: tuple(found) for path, found in names.items() if path not in unclear}


class FileCode:
    """The code of a file without comments and strings, addressed by line."""

    def __init__(self, text: str, keep_strings: bool = False) -> None:
        self.text = code_only(text, keep_strings)
        self.starts = [0, *(match.end() for match in re.finditer("\n", self.text))]

    def line_of(self, index: int) -> int:
        return bisect.bisect_right(self.starts, index)

    def lines(self, first: int, last: int) -> str:
        end = self.starts[last] if last < len(self.starts) else len(self.text)
        return self.text[self.starts[first - 1] : end] if first <= len(self.starts) else ""

    def calls(
        self, line: int | None = None, names: Container[str] = ()
    ) -> Iterable[tuple[str, list[str], int, int]]:
        """(name, arguments, first line, last line) of the calls that start on *line*, or to *names*."""
        for _start, name, arguments, first, last in self.placed_calls(line, names):
            yield name, arguments, first, last

    def placed_calls(
        self, line: int | None = None, names: Container[str] = ()
    ) -> Iterable[tuple[int, str, list[str], int, int]]:
        """`calls`, each with the index in the text where its name starts."""
        first, end = 0, len(self.text)
        if line is not None:
            if line > len(self.starts):
                return
            first = self.starts[line - 1]
            end = self.starts[line] if line < len(self.starts) else end
        for match in _CALLED.finditer(self.text, first, end):
            if names and match.group(1) not in names:
                continue
            close = _matching_paren(self.text, match.end() - 1)
            arguments = _arguments(self.text, match.end() - 1)
            if close is not None and arguments is not None:
                yield match.start(), match.group(1), arguments, self.line_of(match.start()), self.line_of(close)

    def is_written(self, raw: str, name: str, start: int) -> bool:
        """Whether the *name* at the index *start* ends exactly *raw*, such as `user.name`."""
        end = start + len(name)
        before = end - len(raw)
        return (
            before >= 0 and self.text[before:end] == raw and not _LONGER_CALLEE.match(self.text[max(before - 1, 0):before])
        )


def _passed(kind: str, name: str, called: str, arguments: list[str]) -> list[str] | None:
    """The arguments this call hands to the proc *name*, or None when it is another call.

    `CALLBACK(src, PROC_REF(foo), a)` and `INVOKE_ASYNC` hand over what follows
    the reference.
    """
    if kind != "callback":
        return arguments if called == name else None
    if called not in _STORING:
        # `sortTim(list, GLOBAL_PROC_REF(cmp), associative = TRUE)` keeps the rest for itself.
        return None
    for index, argument in enumerate(arguments):
        match = _PROC_REFERENCE.fullmatch(argument.strip())
        if match and match.group(1) == name:
            return arguments[index + 1 :]
    return None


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


def _shifted(base: Params, override: Params) -> dict[str, None]:
    """Positions where an override reads another argument than the one it is passed."""
    return {
        f"argument {index + 1} is {theirs}, the override reads {mine}": None
        for index, (theirs, mine) in enumerate(zip(base, override))
        if theirs != mine and (theirs in override or mine in base)
    }


class Checker:
    """Compares old and new parameters against one index."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        root: Path,
        before: dict[str, Params],
        touched: dict[str, list[tuple[int, int]]],
    ) -> None:
        self.conn = conn
        self.root = root
        self.touched = touched
        self._children: dict[str, list[str]] | None = None
        self._defined: dict[str, dict[str, sqlite3.Row]] = {}
        self._known: dict[tuple[str, bool], _Accepted] = {}
        self._code: dict[str, FileCode | None] = {}
        self._sites: dict[str, list[Site]] = {}
        self.before: dict[str, Params] = {}
        self.after: dict[str, Params] = {}
        for path, old in sorted(before.items()):
            if self._declared(path) is None:
                continue
            new = _params(conn, path)
            if new is not None and new != old:
                self.before[path], self.after[path] = old, new

    def run(self) -> list[ChangedParams]:
        found = []
        for path in self.before:
            item = ChangedParams(path, self.before[path], self.after[path])
            item.calls = self._calls(path)
            item.overrides = self._against_parent(path) + self._overrides(path)
            if item.calls or item.overrides:
                found.append(item)
        return found

    def misfits(self) -> list[Misfit]:
        """Calls the diff wrote or changed that pass more, or other, arguments than their callee takes.

        BYOND drops the extra ones without a word, and stops at an unknown name
        only when the call runs.
        """
        found: dict[tuple[str, int, str], Misfit] = {}
        for file, ranges in sorted(self.touched.items()):
            code = self._code_of(file) if ranges else None
            if code is None:
                continue
            for callee, line, caller, problems in [*self._written(file, code), *self._handed(file, code)]:
                if problems:
                    call = Mismatch(caller, file, line, tuple(problems))
                    found.setdefault((file, line, callee), Misfit(callee, call))
        return [found[key] for key in sorted(found)]

    def _written(self, file: str, code: FileCode) -> Iterable[_Written]:
        """The calls of *file* the index resolved, with what is wrong with their arguments."""
        for row, called, passed, line, last in self.sites(file, code):
            if not passed or not self._is_touched(file, line, last):
                continue
            callee = row["callee_path"]
            if row["kind"] == "new":
                problems = self._constructed(callee).problems(passed)
            else:
                problems = self._accepted(callee).problems(passed)
                if problems and _called_name(row["callee_raw"]) == "UnregisterSignal" and _was_registered(code, passed):
                    continue
                if problems and called not in store.PARENT_CALLS:
                    # The receiver can be of a subtype whose override takes more.
                    problems = self._accepted(callee, overrides=True).problems(passed)
            yield callee, line, row["caller"], problems

    def sites(
        self, file: str, code: FileCode, line: int | None = None
    ) -> Iterable[Site]:
        """The resolved calls in *file*, or on its *line*."""
        if line is not None:
            return self._read_sites(file, code, line)
        if file not in self._sites:
            self._sites[file] = list(self._read_sites(file, code))
        return self._sites[file]

    def _read_sites(self, file: str, code: FileCode, line: int | None = None) -> Iterator[Site]:
        for row in self.conn.execute(
            f"""
            SELECT DISTINCT c.file_id, c.kind, c.line, c.callee_raw, c.callee_path, c.resolution, s.path AS caller
            FROM calls c JOIN files f ON f.id = c.file_id
            LEFT JOIN symbols s ON s.id = c.caller_symbol_id
            WHERE f.path = ? AND c.callee_path IS NOT NULL AND c.synthetic = 0
              AND c.kind IN ('call', 'callback', 'new') {"" if line is None else "AND c.line = ?"}
            ORDER BY c.line
            """,
            (file,) if line is None else (file, line),
        ).fetchall():
            for called, passed, first, last in self.passed_by(row, code):
                yield row, called, passed, first, last

    def passed_by(self, row: sqlite3.Row, code: FileCode) -> Iterator[tuple[str, list[str], int, int]]:
        """(name as written, arguments, first line, last line) of the calls *row* of the index stands for."""
        name = _called_name(row["callee_raw"])
        for start, called, arguments, first, last in code.placed_calls(row["line"]):
            passed = _passed(row["kind"], name, called, arguments)
            if passed is not None and self._is_callee(row, name, code, start):
                yield called, passed, first, last

    def _handed(self, file: str, code: FileCode) -> Iterable[_Written]:
        """What `AddComponent` and its relatives in *file* hand on."""
        row = self.conn.execute("SELECT id FROM files WHERE path = ?", (file,)).fetchone()
        for name, arguments, line, last in code.calls(names=_COMPONENT_CALLS):
            handed = _handed_on(name, arguments)
            if row is None or not handed or not self._is_touched(file, line, last):
                continue
            owner, proc, _ = handed[0]
            callee = _nearest_proc(self.conn, owner, proc)
            if callee is None:
                continue
            # A second component of the type gets the arguments in
            # `InheritComponent(new_one, is_original, ...)`.
            accepted = _Accepted()
            written = arguments[_COMPONENT_CALLS[name][0] + 1 :]
            for reader, skipped in [(proc, len(rest) - len(written)) for _, proc, rest in handed] + [
                ("InheritComponent", 2)
            ]:
                path = _nearest_proc(self.conn, owner, reader)
                if path is not None:
                    self._accept(accepted, path, skipped)
            yield callee, line, self._proc_at(row["id"], line), accepted.problems(written)

    def _constructed(self, owner: str) -> _Accepted:
        """What `new` of the type *owner* can pass. An atom's `New` hands on to `Initialize`."""
        accepted = _Accepted()
        for name in ("New", "Initialize"):
            path = _nearest_proc(self.conn, owner, name)
            if path is not None:
                self._accept(accepted, path)
        return accepted if accepted.width else _Accepted(open_ended=True)

    def _accepted(self, callee: str, overrides: bool = False) -> _Accepted:
        """What a call to the proc *callee* can pass, also counting its overrides on request."""
        if (callee, overrides) in self._known:
            return self._known[callee, overrides]
        accepted = self._known[callee, overrides] = _Accepted()
        self._accept(accepted, callee)
        member = _split_member(callee)
        if overrides and member is not None and member[0] != "/":
            defined = self._definitions(member[1])
            queue = list(self._children_of(member[0])) if len(defined) > 1 else []
            while queue and not accepted.open_ended:
                owner = queue.pop()
                queue.extend(self._children_of(owner))
                if owner in defined:
                    self._accept(accepted, defined[owner]["path"])
        return accepted

    def _accept(self, accepted: _Accepted, path: str, skipped: int = 0) -> None:
        signature = _signature(self.conn, path)
        if (
            signature is None
            or signature.open_ended
            # Declared by a macro: nothing tells what it takes.
            or self._declared(path) is None
            or any(map(self._reads_args, self._upwards(path)))
        ):
            accepted.open_ended = True
        else:
            accepted.add(signature.reachable, skipped)

    def _upwards(self, path: str) -> list[str]:
        """*path* and the definitions it overrides, which get its arguments through `..()`."""
        member = _split_member(path)
        if member is None or member[0] == "/":
            return [path]
        defined = self._definitions(member[1])
        chain = store.inheritance_chain(self.conn, member[0])[1:]
        return [path, *(defined[owner]["path"] for owner in chain if owner in defined)]

    def _reads_args(self, path: str) -> bool:
        for row in self.conn.execute(
            "SELECT s.start_line, s.end_line, f.path AS file FROM symbols s JOIN files f ON f.id = s.file_id "
            "WHERE s.path = ?",
            (path,),
        ).fetchall():
            code = self._code_of(row["file"])
            if code is None or _ARGS.search(code.lines(row["start_line"], row["end_line"])):
                return True
        return False

    def _declared(self, path: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT s.signature, s.start_line, f.path AS file FROM symbols s JOIN files f ON f.id = s.file_id "
            "WHERE s.path = ? ORDER BY f.path, s.start_line LIMIT 1",
            (path,),
        ).fetchone()

    def _code_of(self, file: str) -> FileCode | None:
        if file not in self._code:
            try:
                text = (self.root / file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                self._code[file] = None
            else:
                self._code[file] = FileCode(text)
        return self._code[file]

    def _is_touched(self, file: str, first: int, last: int) -> bool:
        return any(start <= last and end >= first for start, end in self.touched.get(file, ()))

    def _calls(self, path: str) -> list[Mismatch]:
        before, after = self._old_signature(path), _signature(self.conn, path)
        if after is None:
            return []
        corrected = self._is_corrected(path)
        found: dict[tuple[str, int], tuple[str | None, dict[str, None]]] = {}
        for file, line, last, caller, passed in [*self._direct(path), *self._created(path), *self._attached(path)]:
            if self._is_touched(file, line, last) or any(argument.startswith("arglist(") for argument in passed):
                continue
            if corrected and len(passed) > len(before.own):
                # Written for the parent's parameters, which *path* now has too.
                continue
            problems = _call_problems(passed, before, after)
            if problems:
                found.setdefault((file, line), (caller, {}))[1].update(dict.fromkeys(problems))
        return [
            Mismatch(caller, file, line, tuple(problems))
            for (file, line), (caller, problems) in sorted(found.items(), key=lambda item: item[0])
        ]

    def _old_signature(self, path: str) -> _Signature:
        """The parameters *path* had, continued by those its ancestors had beyond that."""
        own = reachable = self.before[path]
        member = _split_member(path)
        if member is not None:
            defined = self._definitions(member[1])
            for ancestor in store.inheritance_chain(self.conn, member[0])[1:]:
                if ancestor in defined:
                    base = defined[ancestor]["path"]
                    params = self.before.get(base) or _params(self.conn, base) or ()
                    reachable += params[len(reachable) :]
        return _Signature(own, reachable, False)

    def _direct(self, path: str) -> Iterable[_Site]:
        """Calls and callbacks the index resolved to *path*."""
        yield from self._indexed(path, ("call", "callback"))

    def _created(self, path: str) -> Iterable[_Site]:
        """`new` of the types whose constructor is *path*."""
        member = _split_member(path)
        if member is None or member[1] not in ("New", "Initialize"):
            return
        for owner in self._inheriting(*member):
            for file, line, last, caller, passed in self._indexed(owner, ("new",)):
                if passed and member[1] == "Initialize":
                    # The location; `Initialize` gets `mapload` in its place.
                    passed[0] = ""
                if _constructor(self.conn, owner) == path:
                    yield file, line, last, caller, passed

    def _indexed(self, callee: str, kinds: tuple[str, ...]) -> Iterable[_Site]:
        for row in self.conn.execute(
            f"""
            SELECT DISTINCT c.file_id, c.kind, c.line, c.callee_raw, f.path AS file, s.path AS caller
            FROM calls c JOIN files f ON f.id = c.file_id
            LEFT JOIN symbols s ON s.id = c.caller_symbol_id
            WHERE c.callee_path = ? AND c.synthetic = 0 AND c.kind IN ({",".join("?" for _ in kinds)})
            ORDER BY f.path, c.line
            """,
            (callee, *kinds),
        ).fetchall():
            code = self._code_of(row["file"])
            for _called, passed, line, last in self.passed_by(row, code) if code else ():
                yield row["file"], line, last, row["caller"], passed

    def _attached(self, path: str) -> Iterable[_Site]:
        """`AddComponent(/datum/component/x, ...)` and its relatives, which have no edge to *path*."""
        member = _split_member(path)
        if member is None or not member[0].startswith(("/datum/component", "/datum/element")):
            return
        names = [
            name for name, (_skipped, procs) in _COMPONENT_CALLS.items() if any(proc == member[1] for proc, _ in procs)
        ]
        if not names:
            return
        for row in self.conn.execute(
            f"""
            SELECT DISTINCT f.id, f.path AS file FROM calls c JOIN files f ON f.id = c.file_id
            WHERE c.callee_path IS NULL AND ({" OR ".join("c.callee_raw LIKE ?" for _ in names)})
            ORDER BY f.path
            """,
            [f"%{name}" for name in names],
        ).fetchall():
            code = self._code_of(row["file"])
            for name, arguments, line, last in code.calls(names=names) if code else ():
                for owner, proc, passed in _handed_on(name, arguments):
                    if proc == member[1] and self._is_under(owner, member[0]) and (
                        _nearest_proc(self.conn, owner, proc) == path
                    ):
                        yield row["file"], line, last, self._proc_at(row["id"], line), passed

    def _is_under(self, owner: str, ancestor: str) -> bool:
        return ancestor in store.inheritance_chain(self.conn, owner)

    def _proc_at(self, file_id: int, line: int) -> str | None:
        row = self.conn.execute(
            "SELECT path FROM symbols WHERE file_id = ? AND start_line <= ? AND end_line >= ? "
            "AND +kind IN ('proc', 'verb') ORDER BY start_line DESC LIMIT 1",
            (file_id, line, line),
        ).fetchone()
        return row["path"] if row else None

    def _inheriting(self, owner: str, name: str) -> list[str]:
        """*owner* and the subtypes that use its proc *name* because they have none of their own."""
        own = self._definitions(name)
        found, queue = [owner], [owner]
        while queue:
            for child in self._children_of(queue.pop()):
                if child not in own:
                    found.append(child)
                    queue.append(child)
        return found

    def _children_of(self, owner: str) -> list[str]:
        if self._children is None:
            self._children = query.type_children(self.conn)
        return self._children.get(owner, [])

    def _definitions(self, name: str) -> dict[str, sqlite3.Row]:
        """The types that define a proc called *name*, each with its declaration."""
        if name not in self._defined:
            rows: dict[str, sqlite3.Row] = {}
            for row in self.conn.execute(
                "SELECT s.path, s.parent, s.start_line, f.path AS file FROM symbols s "
                "JOIN files f ON f.id = s.file_id WHERE s.name = ? AND +s.kind IN ('proc', 'verb') "
                "ORDER BY s.path, f.path, s.start_line",
                (name,),
            ):
                rows.setdefault(row["parent"] or "/", row)
            self._defined[name] = rows
        return self._defined[name]

    def _is_callee(self, row: sqlite3.Row, name: str, code: FileCode, start: int) -> bool:
        """Whether the call written at the index *start* is the one *row* stands for.

        Calls of one name on a line can reach different procs, as in
        `"[name()] [user.name()]"`. What is written in front of the name tells
        them apart. When it does not, the call belongs to none of them.
        """
        others = [
            other
            for other in self.conn.execute(
                "SELECT callee_raw, callee_path FROM calls WHERE file_id = ? AND line = ? AND kind = ?",
                (row["file_id"], row["line"], row["kind"]),
            )
            if _called_name(other["callee_raw"]) == name
        ]
        if len({other["callee_path"] for other in others}) == 1:
            return True
        raw = row["callee_raw"]
        same = {other["callee_path"] for other in others if other["callee_raw"] == raw}
        return len(same) == 1 and row["kind"] != "callback" and code.is_written(raw, name, start)

    def _overrides(self, path: str) -> list[Mismatch]:
        """Overrides of *path* that read its old parameters."""
        member = _split_member(path)
        if member is None or member[0] == "/":
            return []
        owner, name = member
        defined = self._definitions(name)
        found = []
        queue = list(self._children_of(owner))
        while queue:
            child = queue.pop()
            row = defined.get(child)
            if row is None:
                queue.extend(self._children_of(child))
                continue
            after = _params(self.conn, row["path"])
            if after is None:
                continue
            problems = self._drift(path, row["path"], after)
            if problems:
                found.append(Mismatch(row["path"], row["file"], row["start_line"], tuple(problems)))
        return sorted(found, key=lambda item: (item.path or "", item.file))

    def _parent_params(self, path: str) -> Params | None:
        """Parameters of the definition *path* overrides, unless they changed too."""
        member = _split_member(path)
        if member is None or member[0] == "/":
            return None
        defined = self._definitions(member[1])
        for ancestor in store.inheritance_chain(self.conn, member[0])[1:]:
            if ancestor in defined:
                base = defined[ancestor]["path"]
                return None if base in self.before else _params(self.conn, base)
        return None

    def _is_corrected(self, path: str) -> bool:
        """Whether an override went from other parameters than its parent's to the same ones."""
        parent = self._parent_params(path)
        return parent is not None and bool(
            _shifted(parent, self.before[path]) and not _shifted(parent, self.after[path])
        )

    def _against_parent(self, path: str) -> list[Mismatch]:
        """*path* itself, when it moved away from an override above it that did not change."""
        parent, row = self._parent_params(path), self._declared(path)
        if parent is None or row is None:
            return []
        old = _shifted(parent, self.before[path])
        problems = tuple(item for item in _shifted(parent, self.after[path]) if item not in old)
        return [Mismatch(path, row["file"], row["start_line"], problems)] if problems else []

    def _drift(self, base: str, override: str, after: Params) -> list[str]:
        old_base, new_base = self.before[base], self.after[base]
        old_override = self.before.get(override, after)
        old = _shifted(old_base, old_override)
        problems = [problem for problem in _shifted(new_base, after) if problem not in old]
        problems += [
            f"reads {name}, which is no longer passed"
            for name in after[len(new_base) :]
            if name in old_base and name not in new_base
        ]
        return problems


def _called_name(raw: str) -> str:
    return raw if raw in store.PARENT_CALLS else raw.rsplit("/", 1)[-1].rsplit(".", 1)[-1]

