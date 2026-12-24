"""Find the code that uses a `#define` or a `GLOB` var.

Neither has a symbol in the index, so a change to one has no call edges to
follow. The name itself is the link: the procs and var defaults that mention it
as a word are its users, and so are those of every define built on it.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .indexer import MAX_FTS_BODY

# `T0C` is part of 14 other defines and has 267 users; a flag every file uses
# would pull in most of the index, and then the list says nothing.
MAX_NAMES = 200
MAX_USERS = 5000

_DEFINE_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)")
_GLOBAL_RE = re.compile(r"^\s*GLOBAL_([A-Z_]+)\(\s*([A-Za-z_]\w*)")
_UNDEF_RE = re.compile(rb"^[ \t]*#[ \t]*undef[ \t]+(\w+)", re.MULTILINE)
_WORD_RE = re.compile(r"[A-Za-z_]\w*")


@dataclass(frozen=True)
class SharedName:
    """A name other code can use: `T0C`, or `phobia_types` read as `GLOB.phobia_types`.

    *only_in* is the one file that sees the name, for a define that its own file
    undefines again.
    """

    name: str
    is_global_var: bool = False
    only_in: str | None = None

    def pattern(self) -> re.Pattern[str]:
        prefix = r"\bGLOB\s*\.\s*" if self.is_global_var else r"\b"
        return re.compile(prefix + re.escape(self.name) + r"\b")


@dataclass
class Users:
    """What mentions a name. *cut* says the search stopped early, so there are more."""

    procs: set[str] = field(default_factory=set)
    # (type path, var name) of each var whose default mentions the name.
    vars: set[tuple[str, str]] = field(default_factory=set)
    cut: bool = False

    def __len__(self) -> int:
        return len(self.procs) + len(self.vars)

    def paths(self) -> list[str]:
        """Procs first, then vars, each in path order."""
        return sorted(self.procs) + sorted(f"{owner}/var/{name}" for owner, name in self.vars)


def declared_name(context: str) -> tuple[str, bool] | None:
    """The name a top-level line declares, and whether it is read through `GLOB`."""
    match = _DEFINE_RE.match(context)
    if match:
        return match.group(1), False
    match = _GLOBAL_RE.match(context)
    if match and not match.group(1).startswith("PROTECT"):
        # `GLOBAL_REAL(Master, ...)` declares a plain global, not a `GLOB` var.
        return match.group(2), not match.group(1).startswith("REAL")
    return None


class UserFinder:
    """Answers for one index; the define and var tables are read once."""

    def __init__(self, conn: sqlite3.Connection, root: Path) -> None:
        self.conn = conn
        self.root = root
        self._texts: dict[str, bytes] = {}
        self._undefined: dict[str, set[str]] = {}
        # Word in a define's value, or in a default -> the rows that hold it.
        self._define_words: dict[str, list[sqlite3.Row]] | None = None
        self._default_words: dict[str, list[sqlite3.Row]] | None = None
        self._long_vars: dict[str, list[sqlite3.Row]] | None = None
        self._long: list[tuple[sqlite3.Row, str]] | None = None

    def find(self, name: str, is_global_var: bool, file: str) -> Users:
        """Users of *name* as declared in *file*, through other defines too."""
        users = Users()
        first = self._shared(name, is_global_var, file)
        seen = {first}
        queue = [first]
        while queue:
            shared = queue.pop(0)
            self._add_users(shared, users)
            if len(users) >= MAX_USERS:
                users.cut = True
                break
            for item in self._built_on(shared):
                if item in seen:
                    continue
                if len(seen) >= MAX_NAMES:
                    users.cut = True
                    break
                seen.add(item)
                queue.append(item)
        return users

    def _shared(self, name: str, is_global_var: bool, file: str) -> SharedName:
        local = not is_global_var and name in self._undefs(file)
        return SharedName(name, is_global_var, file if local else None)

    def _undefs(self, file: str) -> set[str]:
        if file not in self._undefined:
            self._undefined[file] = {
                match.decode() for match in _UNDEF_RE.findall(self._text(file))
            }
        return self._undefined[file]

    def _built_on(self, shared: SharedName) -> list[SharedName]:
        """The defines whose value mentions *shared*."""
        if self._define_words is None:
            self._define_words = _by_word(
                (row["value"], row)
                for row in self.conn.execute(
                    "SELECT d.name, d.value, f.path AS file FROM defines d "
                    "JOIN files f ON f.id = d.file_id WHERE d.value IS NOT NULL ORDER BY d.id"
                )
            )
        pattern = shared.pattern()
        return [
            self._shared(row["name"], False, row["file"])
            for row in self._define_words.get(shared.name, ())
            if row["name"] != shared.name
            and shared.only_in in (None, row["file"])
            and pattern.search(row["value"])
        ]

    def _add_users(self, shared: SharedName, users: Users) -> None:
        pattern = shared.pattern()
        # Another file that defines the name itself uses its own value.
        elsewhere = {
            row["path"]
            for row in self.conn.execute(
                "SELECT DISTINCT f.path FROM defines d JOIN files f ON f.id = d.file_id WHERE d.name = ?",
                (shared.name,),
            )
            if shared.name in self._undefs(row["path"])
        }

        def in_scope(path: str) -> bool:
            if shared.only_in is not None:
                return path == shared.only_in
            return shared.is_global_var or path not in elsewhere

        phrase = f"GLOB {shared.name}" if shared.is_global_var else shared.name
        for row in self.conn.execute(
            """
            SELECT s.id, s.kind, s.path, f.path AS file, symbols_fts.body AS body
            FROM symbols_fts
            JOIN symbols s ON s.id = symbols_fts.rowid
            JOIN files f ON f.id = s.file_id
            WHERE symbols_fts MATCH ? AND s.kind IN ('proc', 'verb', 'type')
            """,
            (f'body : "{phrase}"',),
        ):
            if not in_scope(row["file"]) or not pattern.search(row["body"] or ""):
                continue
            if row["kind"] == "type":
                self._add_long_vars(row["path"], pattern, users)
            else:
                users.procs.add(row["path"])
        # The body in the index leaves out the header, and with it the defaults
        # of the arguments. A var's signature holds its default.
        for row in self._signatures(shared.name):
            if in_scope(row["file"]) and pattern.search(row["signature"]):
                if row["kind"] == "var":
                    users.vars.add((row["parent"], row["name"]))
                else:
                    users.procs.add(row["path"])
        for row, source in self._long_procs():
            if in_scope(row["file"]) and pattern.search(source):
                users.procs.add(row["path"])

    def _signatures(self, name: str) -> list[sqlite3.Row]:
        """Procs and vars with a default that contains *name* as a word."""
        if self._default_words is None:
            self._default_words = _by_word(
                (row["signature"].split("=", 1)[1], row)
                for row in self.conn.execute(
                    """
                    SELECT s.kind, s.path, s.parent, s.name, s.signature, f.path AS file
                    FROM symbols s JOIN files f ON f.id = s.file_id
                    WHERE s.kind IN ('proc', 'verb', 'var') AND s.signature LIKE '%=%'
                    """
                )
            )
        return self._default_words.get(name, [])

    def _add_long_vars(self, owner: str, pattern: re.Pattern[str], users: Users) -> None:
        """Vars of *owner* whose default runs over several lines, past the signature."""
        if self._long_vars is None:
            self._long_vars = {}
            for row in self.conn.execute(
                """
                SELECT s.parent, s.name, s.start_byte, s.end_byte, f.path AS file
                FROM symbols s JOIN files f ON f.id = s.file_id
                WHERE s.kind = 'var' AND s.end_line > s.start_line
                """
            ):
                self._long_vars.setdefault(row["parent"], []).append(row)
        for row in self._long_vars.get(owner, ()):
            if pattern.search(self._source(row)):
                users.vars.add((owner, row["name"]))

    def _long_procs(self) -> list[tuple[sqlite3.Row, str]]:
        """Procs longer than the body the index stores, with their source."""
        if self._long is None:
            rows = self.conn.execute(
                """
                SELECT s.path, s.start_byte, s.end_byte, f.path AS file
                FROM symbols s JOIN files f ON f.id = s.file_id
                WHERE s.kind IN ('proc', 'verb') AND s.end_byte - s.start_byte > ?
                """,
                (MAX_FTS_BODY,),
            ).fetchall()
            self._long = [(row, self._source(row)) for row in rows]
        return self._long

    def _source(self, row: sqlite3.Row) -> str:
        data = self._text(row["file"])[row["start_byte"] : row["end_byte"]]
        return data.decode("utf-8", errors="replace")

    def _text(self, file: str) -> bytes:
        if file not in self._texts:
            try:
                self._texts[file] = (self.root / file).read_bytes()
            except OSError:
                self._texts[file] = b""
        return self._texts[file]


def _by_word(items: Iterable[tuple[str, sqlite3.Row]]) -> dict[str, list[sqlite3.Row]]:
    found: dict[str, list[sqlite3.Row]] = {}
    for text, row in items:
        for word in set(_WORD_RE.findall(text)):
            found.setdefault(word, []).append(row)
    return found
