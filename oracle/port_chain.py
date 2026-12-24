"""Everything a port needs in turn: the missing pieces, what those need, and so on.

`port_deps` lists what one symbol uses. A piece copied from that list brings its
own references, so the code compiles only when the whole chain is there.

The chain stops where the target already has the piece under another name.
Following `adjust_fire_loss` into a target that calls it `adjustFireLoss` would
pull in the source's version of a system the target has.
"""

from __future__ import annotations

import sqlite3
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from . import query, store
from .dm_text import code_only
from .port_deps import (
    _FIRST_ARGUMENT,
    Dependencies,
    _split_member,
    dependencies,
    exists,
    has_type,
    text_dependencies,
)
from .port_files import MissingFile, Window
from .resolve import _declared_type


# Pieces searched when the caller does not say otherwise. Small features end long
# before that. A large one takes about ten seconds and may be cut off.
DEFAULT_LIMIT = 300


@dataclass(frozen=True)
class Piece:
    # A path, a macro name, `GLOB.name` or `SSname`.
    name: str
    # "type" (with its members), "proc", "var", "define" or "signal".
    kind: str
    # Where the source declares it, empty when the index does not know.
    file: str
    line: int
    # The piece that uses it, and how many steps the ported symbol is away.
    needed_by: str
    depth: int
    # Vars or procs of the same name that subtypes in the target declare. DM
    # does not allow both, so those declarations have to become overrides.
    also_in: tuple[str, ...] = ()


@dataclass(frozen=True)
class Renamed:
    name: str
    # What the target has in its place.
    here: str
    needed_by: str


@dataclass
class Chain:
    # In the order they were found, nearest first. The ported symbol is not one of them.
    pieces: list[Piece] = field(default_factory=list)
    renamed: list[Renamed] = field(default_factory=list)
    # Icons, sounds and tgui windows of the ported symbol and all pieces.
    files: list[MissingFile] = field(default_factory=list)
    windows: list[Window] = field(default_factory=list)
    # Pieces in the list that were not searched any more, because of the limit.
    not_followed: int = 0

    def by_file(self) -> list[tuple[str, list[Piece]]]:
        """The pieces of each source file in line order, files by path."""
        files: dict[str, list[Piece]] = {}
        for piece in self.pieces:
            files.setdefault(piece.file, []).append(piece)
        return [(file, sorted(files[file], key=lambda piece: piece.line)) for file in sorted(files)]


def chain(
    target_conn: sqlite3.Connection,
    target_root: Path,
    source_conn: sqlite3.Connection,
    source_root: Path,
    path: str,
    kind: str,
    first: Dependencies,
    limit: int,
) -> Chain:
    """Everything that porting *path* needs, starting from *first*, its own dependencies.

    At most *limit* pieces are searched.
    """
    walk = _Walk(target_conn, source_conn, path, kind)
    walk.add_all(path, first)
    searched = 0
    while walk.queue and searched < limit:
        name = walk.queue.popleft()
        piece = walk.pieces[name]
        if walk.is_covered(piece):
            continue
        searched += 1
        if piece.kind in ("type", "proc"):
            needs = dependencies(target_conn, target_root, source_conn, source_root, name, piece.kind)
        else:
            text = _declaration(source_conn, source_root, piece)
            needs = text_dependencies(target_conn, target_root, source_conn, source_root, text, piece.file)
        walk.add_all(name, needs)
    pieces = [piece for piece in walk.pieces.values() if piece.name != path and not walk.is_covered(piece)]
    open_names = set(walk.queue)
    return Chain(
        pieces,
        list(walk.renamed.values()),
        list(walk.files.values()),
        list(walk.windows.values()),
        sum(piece.name in open_names for piece in pieces),
    )


class _Walk:
    def __init__(self, target_conn: sqlite3.Connection, source_conn: sqlite3.Connection, path: str, kind: str) -> None:
        self.target_conn = target_conn
        self.source_conn = source_conn
        self.pieces = {path: Piece(path, kind, "", 0, "", 0)}
        self.renamed: dict[str, Renamed] = {}
        self.files: dict[str, MissingFile] = {}
        self.windows: dict[str, Window] = {}
        self.queue: deque[str] = deque()

    def is_covered(self, piece: Piece) -> bool:
        """Whether *piece* comes along as a member of a type that is a piece itself."""
        owner = _owner(piece.name)
        return owner is not None and owner in self.pieces and self.pieces[owner].kind == "type"

    def add_all(self, user: str, needs: Dependencies) -> None:
        if self.pieces[user].kind == "type":
            # DM creates a missing parent type without its members.
            for ancestor in store.inheritance_chain(self.source_conn, user)[1:]:
                if not has_type(self.target_conn, ancestor):
                    self.add(user, ancestor, "type")
        for name in needs.types:
            self.add(user, name, "type")
        for name in needs.callees:
            self.add(user, name, "proc")
        for define in needs.defines:
            # The macros a missing macro needs are in the list already.
            self.add(user, define.name, "define", (define.file, define.line))
        for signal in needs.signals:
            if not signal.defined:
                self.add(user, signal.define, "signal")
        for name in needs.vars:
            self.add(user, name, "var")
        for file in needs.files:
            self.files.setdefault(file.path, file)
        for window in needs.windows:
            self.windows.setdefault(window.name, window)

    def add(self, user: str, name: str, kind: str, place: tuple[str, int] | None = None) -> None:
        if name in self.pieces or name in self.renamed:
            return
        if kind == "var" and name.startswith("SS"):
            subsystem = self.source_conn.execute(
                "SELECT path FROM symbols WHERE name = ? AND kind = 'type' "
                "AND path LIKE '/datum/controller/subsystem/%' ORDER BY length(path) LIMIT 1",
                (name[2:],),
            ).fetchone()
            if subsystem is not None:
                name, kind = subsystem["path"], "type"
                if name in self.pieces:
                    return
        here = _under_another_name(self.target_conn, self.source_conn, name, kind)
        if here is not None:
            self.renamed[name] = Renamed(name, here, user)
            return
        file, line = place or _place(self.source_conn, name, kind)
        also_in = _subtype_declarations(self.target_conn, name) if kind in ("proc", "var") else ()
        self.pieces[name] = Piece(name, kind, file, line, user, self.pieces[user].depth + 1, also_in)
        if kind in ("type", "proc", "var"):
            self.queue.append(name)


def _owner(name: str) -> str | None:
    member = _split_member(name)
    if member is not None:
        return member[0]
    return name.rsplit("/var/", 1)[0] if "/var/" in name else None


def _subtype_declarations(target_conn: sqlite3.Connection, name: str) -> tuple[str, ...]:
    """Declarations of the same var or proc below the type that *name* belongs to."""
    owner = _owner(name)
    if owner is None or owner in ("", "/"):
        return ()
    # The end of the path: `/var/icon` or `/proc/heal`.
    member = name[len(owner) :]
    rows = target_conn.execute(
        "SELECT DISTINCT path FROM symbols WHERE name = ? AND flags != 'assignment' AND substr(path, -?) = ? ORDER BY path",
        (name.rsplit("/", 1)[-1], len(member), member),
    ).fetchall()
    below = {}
    for row in rows:
        ancestors = store.inheritance_chain(target_conn, row["path"][: -len(member)])[1:]
        if owner in ancestors:
            below[row["path"]] = {ancestor + member for ancestor in ancestors}
    # An override of another path in the list is not a declaration.
    return tuple(path for path, above in below.items() if not above & below.keys())


def _under_another_name(
    target_conn: sqlite3.Connection, source_conn: sqlite3.Connection, name: str, kind: str
) -> str | None:
    """What the target has instead of *name*, a type or a member of a type.

    Only names that the source does not have any more count: a fork with both
    `p_they` and `p_They` did not rename one into the other.
    """
    if kind == "type":
        return _moved_type(target_conn, source_conn, name)
    owner = _owner(name)
    if owner is None:
        return None
    if owner != "/" and not has_type(target_conn, owner):
        moved = _moved_type(target_conn, source_conn, owner)
        if moved is None:
            return None
        owner = moved
    wanted = name.rsplit("/", 1)[-1]
    kinds = "('var')" if kind == "var" else "('proc', 'verb')"
    for ancestor in [*store.inheritance_chain(target_conn, owner), "/"]:
        rows = target_conn.execute(
            f"SELECT DISTINCT path, name FROM symbols WHERE parent = ? AND +kind IN {kinds} ORDER BY path", (ancestor,)
        ).fetchall()
        for row in rows:
            if _plain(row["name"]) == _plain(wanted) and not exists(source_conn, "symbols WHERE path = ?", row["path"]):
                return row["path"]
    return None


def _plain(name: str) -> str:
    return name.replace("_", "").lower()


def _moved_type(target_conn: sqlite3.Connection, source_conn: sqlite3.Connection, path: str) -> str | None:
    """The same type with steps added to its path or taken out of it.

    `/obj/item/organ/stomach` is `/obj/item/organ/internal/stomach` in older code.
    """
    segments = path.strip("/").split("/")
    rows = target_conn.execute(
        "SELECT DISTINCT path FROM symbols WHERE name = ? AND kind = 'type'", (segments[-1],)
    ).fetchall()
    found = [
        row["path"]
        for row in rows
        if _is_shortened(segments, row["path"].strip("/").split("/")) and not has_type(source_conn, row["path"])
    ]
    return found[0] if len(found) == 1 else None


def _is_shortened(one: list[str], other: list[str]) -> bool:
    """Whether the shorter path is the longer one with steps left out, the first two kept."""
    short, long = sorted((one, other), key=len)
    if len(short) < 2 or short[:2] != long[:2]:
        return False
    steps = iter(long)
    return all(segment in steps for segment in short)


def _place(conn: sqlite3.Connection, name: str, kind: str) -> tuple[str, int]:
    """File and line of the declaration in the source."""
    if kind in ("define", "signal"):
        row = conn.execute(
            "SELECT f.path, d.line FROM defines d JOIN files f ON f.id = d.file_id WHERE d.name = ? ORDER BY d.id LIMIT 1",
            (name,),
        ).fetchone()
    elif name.startswith("GLOB."):
        row = _global(conn, name)
    else:
        row = conn.execute(
            "SELECT f.path, s.start_line AS line FROM symbols s JOIN files f ON f.id = s.file_id "
            "WHERE s.path = ? ORDER BY s.flags LIKE '%assignment%', s.id LIMIT 1",
            (name,),
        ).fetchone()
    return (row["path"], int(row["line"])) if row is not None else ("", 0)


def _global(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    """The macro call that declares ``GLOB.name``."""
    bare = name.partition(".")[2]
    for row in conn.execute(
        "SELECT f.path, m.name, m.line, m.args FROM macro_calls m JOIN files f ON f.id = m.file_id "
        "WHERE m.name LIKE 'GLOBAL%' AND instr(m.args, ?) > 0 ORDER BY m.id",
        (bare,),
    ):
        match = _FIRST_ARGUMENT.match(row["args"])
        if match and match.group(1) == bare:
            return row
    return None


def _declaration(conn: sqlite3.Connection, root: Path, piece: Piece) -> str:
    """The declaration of a var or a global: its type and its first value."""
    if piece.name.startswith("GLOB."):
        row = _global(conn, piece.name)
        # The macro itself may be missing: older code has no GLOBAL_ALIST_EMPTY.
        return f"{row['name']}\n{code_only(row['args'])}" if row is not None else ""
    row = conn.execute(
        "SELECT id, name, signature FROM symbols WHERE path = ? ORDER BY flags LIKE '%assignment%', id LIMIT 1",
        (piece.name,),
    ).fetchone()
    hit = query.symbol_by_id(conn, int(row["id"])) if row is not None else None
    if row is None or hit is None:
        return ""
    # The type in `var/datum/team/mine` does not look like a path of its own.
    declared = _declared_type(row["signature"], row["name"]) or ""
    return f"{declared}\n{code_only(query.source_span(root, hit))}"
