"""The code the checks look at: the index, the text of the files, and what a change touched.

Every check in `checks/` gets one `Codebase`. It finds the calls of a proc and the
procs of a type, with the arguments and the text as they are written.
"""

from __future__ import annotations

import bisect
import re
import sqlite3
from pathlib import Path
from typing import Callable, Container, Iterable, Iterator, TypeVar

from . import query, store
from .dm_text import code_only
from .arguments import (
    CALLBACKS,
    COMPONENT_CALLS,
    PROC_REFERENCE,
    arguments_at,
    constructor_of,
    handed_on,
    nearest_proc,
    param_names,
    split_member,
)
from .resolve import matching_paren

Params = tuple[str, ...]
# File, first line, last line, caller, arguments.
Call = tuple[str, int, int, str | None, list[str]]
# Index row, name as written, arguments, first line, last line.
Site = tuple[sqlite3.Row, str, list[str], int, int]

READS_ARGS = re.compile(r"\bargs\b")

# These hand what follows a proc reference to that proc.
_STORING = CALLBACKS | {"VERB_CALLBACK"}

_CALLED = re.compile(r"(?<!\w)([A-Za-z_]\w*|\.\.)\s*\(")

# In front of a callee, these mean that more of it is to the left.
_LONGER_CALLEE = re.compile(r"[\w.:?/)\]]")

_DIRECTIVE = re.compile(r"\s*#\s*(if|ifdef|ifndef|elif|else|endif)\b")

T = TypeVar("T")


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
            close = matching_paren(self.text, match.end() - 1)
            arguments = arguments_at(self.text, match.end() - 1)
            if close is not None and arguments is not None:
                yield match.start(), match.group(1), arguments, self.line_of(match.start()), self.line_of(close)

    def is_written(self, raw: str, name: str, start: int) -> bool:
        """Whether the *name* at the index *start* ends exactly *raw*, such as `user.name`."""
        end = start + len(name)
        before = end - len(raw)
        return (
            before >= 0 and self.text[before:end] == raw and not _LONGER_CALLEE.match(self.text[max(before - 1, 0):before])
        )

    def branches(self) -> list[dict[int, int]]:
        """For each line, the branch it is in of every `#if` around it."""
        stack: list[tuple[int, int]] = []
        out = []
        for number, line in enumerate(self.text.split("\n")):
            match = _DIRECTIVE.match(line)
            if match:
                word = match.group(1)
                if word.startswith("if"):
                    stack.append((number, 0))
                elif stack:
                    start, branch = stack.pop()
                    if word != "endif":
                        stack.append((start, branch + 1))
            out.append(dict(stack))
        return out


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
        match = PROC_REFERENCE.fullmatch(argument.strip())
        if match and match.group(1) == name:
            return arguments[index + 1 :]
    return None


class Codebase:
    """One index with its files, and what a change did to them.

    *touched* has the changed lines of each file, and *before* the parameters that the procs in
    those files had. Of these, `before` and `after` keep the procs whose parameters are different now.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        root: Path,
        before: dict[str, Params] | None = None,
        touched: dict[str, list[tuple[int, int]]] | None = None,
    ) -> None:
        self.conn = conn
        self.root = root
        self.touched = touched or {}
        self._children: dict[str, list[str]] | None = None
        self._defined: dict[str, dict[str, sqlite3.Row]] = {}
        self._code: dict[str, FileCode | None] = {}
        self._sites: dict[str, list[Site]] = {}
        self._shared: dict[Callable, object] = {}
        self.before: dict[str, Params] = {}
        self.after: dict[str, Params] = {}
        for path, old in sorted((before or {}).items()):
            if self.declared(path) is None:
                continue
            new = param_names(conn, path)
            if new is not None and new != old:
                self.before[path], self.after[path] = old, new

    def shared(self, make: Callable[[Codebase], T]) -> T:
        """*make*(self), made once for all checks that ask for it."""
        if make not in self._shared:
            self._shared[make] = make(self)
        return self._shared[make]

    def touched_code(self) -> Iterator[tuple[str, FileCode]]:
        """The files with touched lines, by path, and their code."""
        for file, ranges in sorted(self.touched.items()):
            code = self.code_of(file) if ranges else None
            if code is not None:
                yield file, code

    def is_touched(self, file: str, first: int, last: int) -> bool:
        return any(start <= last and end >= first for start, end in self.touched.get(file, ()))

    def code_of(self, file: str) -> FileCode | None:
        if file not in self._code:
            try:
                text = (self.root / file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                self._code[file] = None
            else:
                self._code[file] = FileCode(text)
        return self._code[file]

    def exact_code_of(self, file: str) -> FileCode:
        """The code of *file* with its strings, which `code_of` leaves out."""
        return FileCode((self.root / file).read_text(encoding="utf-8", errors="replace"), keep_strings=True)

    def file_id(self, file: str) -> int | None:
        row = self.conn.execute("SELECT id FROM files WHERE path = ?", (file,)).fetchone()
        return row["id"] if row else None

    def proc_at(self, file_id: int, line: int) -> str | None:
        row = self.conn.execute(
            "SELECT path FROM symbols WHERE file_id = ? AND start_line <= ? AND end_line >= ? "
            "AND +kind IN ('proc', 'verb') ORDER BY start_line DESC LIMIT 1",
            (file_id, line, line),
        ).fetchone()
        return row["path"] if row else None

    # Calls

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
        name = called_name(row["callee_raw"])
        for start, called, arguments, first, last in code.placed_calls(row["line"]):
            passed = _passed(row["kind"], name, called, arguments)
            if passed is not None and self._is_callee(row, name, code, start):
                yield called, passed, first, last

    def direct(self, path: str) -> Iterable[Call]:
        """Calls and callbacks the index resolved to *path*."""
        yield from self._indexed(path, ("call", "callback"))

    def created(self, path: str) -> Iterable[Call]:
        """`new` of the types whose constructor is *path*."""
        member = split_member(path)
        if member is None or member[1] not in ("New", "Initialize"):
            return
        for owner in self._inheriting(*member):
            for file, line, last, caller, passed in self._indexed(owner, ("new",)):
                if passed and member[1] == "Initialize":
                    # The location; `Initialize` gets `mapload` in its place.
                    passed[0] = ""
                if constructor_of(self.conn, owner) == path:
                    yield file, line, last, caller, passed

    def _indexed(self, callee: str, kinds: tuple[str, ...]) -> Iterable[Call]:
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
            code = self.code_of(row["file"])
            for _called, passed, line, last in self.passed_by(row, code) if code else ():
                yield row["file"], line, last, row["caller"], passed

    def attached(self, path: str) -> Iterable[Call]:
        """`AddComponent(/datum/component/x, ...)` and its relatives, which have no edge to *path*."""
        member = split_member(path)
        if member is None or not member[0].startswith(("/datum/component", "/datum/element")):
            return
        names = [
            name for name, (_skipped, procs) in COMPONENT_CALLS.items() if any(proc == member[1] for proc, _ in procs)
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
            code = self.code_of(row["file"])
            for name, arguments, line, last in code.calls(names=names) if code else ():
                for owner, proc, passed in handed_on(name, arguments):
                    if proc == member[1] and self.is_under(owner, member[0]) and (
                        nearest_proc(self.conn, owner, proc) == path
                    ):
                        yield row["file"], line, last, self.proc_at(row["id"], line), passed

    # Types and procs

    def declared(self, path: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT s.signature, s.start_line, f.path AS file FROM symbols s JOIN files f ON f.id = s.file_id "
            "WHERE s.path = ? ORDER BY f.path, s.start_line LIMIT 1",
            (path,),
        ).fetchone()

    def places_of(self, path: str) -> list[sqlite3.Row]:
        """Where the proc *path* is defined: id, start_line, end_line and file."""
        return self.conn.execute(
            "SELECT s.id, s.start_line, s.end_line, f.path AS file FROM symbols s JOIN files f ON f.id = s.file_id "
            "WHERE s.path = ?",
            (path,),
        ).fetchall()

    def is_under(self, owner: str, ancestor: str) -> bool:
        return ancestor in store.inheritance_chain(self.conn, owner)

    def _inheriting(self, owner: str, name: str) -> list[str]:
        """*owner* and the subtypes that use its proc *name* because they have none of their own."""
        own = self.definitions(name)
        found, queue = [owner], [owner]
        while queue:
            for child in self.children_of(queue.pop()):
                if child not in own:
                    found.append(child)
                    queue.append(child)
        return found

    def children_of(self, owner: str) -> list[str]:
        if self._children is None:
            self._children = query.type_children(self.conn)
        return self._children.get(owner, [])

    def definitions(self, name: str) -> dict[str, sqlite3.Row]:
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

    def overrides_below(self, owner: str, name: str) -> Iterator[str]:
        """The definitions of the proc *name* on the subtypes of *owner*."""
        defined = self.definitions(name)
        queue = list(self.children_of(owner)) if len(defined) > 1 else []
        while queue:
            child = queue.pop()
            queue.extend(self.children_of(child))
            if child in defined:
                yield defined[child]["path"]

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
            if called_name(other["callee_raw"]) == name
        ]
        if len({other["callee_path"] for other in others}) == 1:
            return True
        raw = row["callee_raw"]
        same = {other["callee_path"] for other in others if other["callee_raw"] == raw}
        return len(same) == 1 and row["kind"] != "callback" and code.is_written(raw, name, start)


def called_name(raw: str) -> str:
    return raw if raw in store.PARENT_CALLS else raw.rsplit("/", 1)[-1].rsplit(".", 1)[-1]

