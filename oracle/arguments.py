"""The arguments a call writes and the parameters of the proc that reads them.

`ci` compares the two (`signatures.py`), and `signal` shows them side by side
(`signal_info.py`).
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, replace

from . import store
from .parser import _split_args
from .resolve import _matching_paren

_NAMED = re.compile(r"\s*(\w+)\s*=(?!=)")
_CALLBACKS = frozenset({"CALLBACK", "INVOKE_ASYNC"})
# How many arguments stand before the type path, and the procs of that type that
# read the ones behind it, each with the arguments it is given in front of them.
_COMPONENT_CALLS: dict[str, tuple[int, tuple[tuple[str, tuple[str, ...]], ...]]] = {
    "AddComponent": (0, (("Initialize", ()),)),
    "LoadComponent": (0, (("Initialize", ()),)),
    "AddComponentFrom": (1, (("Initialize", ()), ("on_source_add", ("",)))),
    "AddElement": (0, (("Attach", ("",)),)),
    "AddElementTrait": (2, (("Attach", ("",)),)),
}
_PROC_REFERENCE = re.compile(r"\b(?:TYPE_|GLOBAL_)?PROC_REF\s*\((?:[^(),]+,)?\s*(\w+)\s*\)")
# An absolute path literal, not the division in `a/b` or the tail of `foo()/2`.
_PATH_LITERAL = re.compile(r"(?<![\w/.)\]])((?:/[A-Za-z_]\w*)+)")
_INPUT_TYPE = re.compile(r"\s+as\s+[\w|]+(?:\s+in\s.*)?\s*$", re.S)
_LAST_WORD = re.compile(r"(\w+)\s*$")


def _split_member(path: str) -> tuple[str, str] | None:
    """``/obj/item/proc/foo`` → ``("/obj/item", "foo")``; a global proc's owner is ``/``."""
    for marker in ("/proc/", "/verb/"):
        if marker in path:
            owner, name = path.rsplit(marker, 1)
            return owner or "/", name
    return None


def _params(conn: sqlite3.Connection, path: str) -> tuple[str, ...] | None:
    """Parameter names of the proc *path*, or None when its declarations disagree."""
    lists: dict[int, list[str]] = {}
    for row in conn.execute(
        "SELECT file_id, name, position FROM params WHERE proc_path = ? ORDER BY file_id, position, id", (path,)
    ):
        names = lists.setdefault(row["file_id"], [])
        if row["position"] != len(names) + 1:
            return None
        names.append(row["name"])
    distinct = {tuple(names) for names in lists.values()}
    if len(distinct) > 1:
        return None
    return distinct.pop() if distinct else ()


@dataclass(frozen=True)
class _Signature:
    own: tuple[str, ...]
    # `own`, continued by the parameters its ancestors take beyond that. An
    # override with a shorter list still hands every argument on in `..()`.
    reachable: tuple[str, ...]
    open_ended: bool


def _signature(conn: sqlite3.Connection, path: str) -> _Signature | None:
    """The parameters of the proc *path*, or None when they are not clear."""
    member = _split_member(path)
    own = _params(conn, path)
    if member is None or own is None:
        return None
    reachable = own
    open_ended = False
    for ancestor in store.inheritance_chain(conn, member[0]):
        prefix = "" if ancestor == "/" else ancestor
        for segment in ("proc", "verb"):
            row = conn.execute(
                "SELECT path, MAX(signature LIKE '%...%') AS open FROM symbols WHERE path = ? GROUP BY path",
                (f"{prefix}/{segment}/{member[1]}",),
            ).fetchone()
            if row is None:
                continue
            open_ended = open_ended or bool(row["open"]) and row["path"] == path
            reachable += (_params(conn, row["path"]) or ())[len(reachable):]
    return _Signature(own, reachable, open_ended)


def _call_problems(arguments: list[str], old: _Signature, new: _Signature) -> list[str]:
    """Why a call written for the *old* parameters does not fit the *new* ones.

    A parameter that only changed its name is not a problem for a positional
    argument. One that sits at another position is: the value lands elsewhere.
    """
    problems: list[str] = []
    positional = 0
    before, after = old.reachable, new.reachable
    for argument in arguments:
        named = _NAMED.match(argument)
        if named:
            name = named.group(1)
            if name in old.own and name not in new.own:
                problems.append(f"no parameter {name}")
            continue
        if argument not in ("", "null") and positional < len(before) and positional < len(after):
            meant, gets = before[positional], after[positional]
            if meant != gets and (meant in after or gets in before):
                problems.append(f"argument {positional + 1} is {gets}, was {meant}")
        positional += 1
    if len(after) < positional <= len(before) and not new.open_ended:
        problems.append(f"takes {len(after)} arguments, the call passes {positional}")
    return problems


def _arguments(text: str, opening: int) -> list[str] | None:
    """The arguments between the parenthesis at *opening* and its partner."""
    close = _matching_paren(text, opening)
    if close is None:
        return None
    # A backslash joins two lines. Left in, it hides the name of a named argument.
    arguments = _split_args(text[opening:close + 1].replace("\\\n", " "))
    if arguments and not arguments[-1]:
        # A comma behind the last argument.
        arguments.pop()
    return arguments


def _nearest_proc(conn: sqlite3.Connection, type_path: str, name: str) -> str | None:
    """The definition of the proc *name* that an instance of *type_path* runs."""
    for ancestor in store.inheritance_chain(conn, type_path):
        path = f"{ancestor}/proc/{name}"
        if conn.execute("SELECT 1 FROM symbols WHERE path = ? LIMIT 1", (path,)).fetchone():
            return path
    return None


def _constructor(conn: sqlite3.Connection, type_path: str) -> str | None:
    """The proc that reads the arguments of ``new type_path(...)``.

    That is ``New``. An atom's ``New`` seldom names more than the location, and
    ``/atom/New`` hands the rest on to ``Initialize(mapload, ...)`` in SS13 code.
    """
    new = _nearest_proc(conn, type_path, "New")
    if new is None or len(_params(conn, new) or ()) <= 1:
        if "/atom" in store.inheritance_chain(conn, type_path):
            return _nearest_proc(conn, type_path, "Initialize") or new
    return new


def _handed_on(name: str, arguments: list[str]) -> list[tuple[str, str, list[str]]]:
    """``(type, proc name, arguments)`` for what ``AddComponent`` and its relatives call.

    They hand the arguments behind the type path on to a proc of that type.
    Empty for any other *name*, and when the type is not written as a path.
    """
    skipped, procs = _COMPONENT_CALLS.get(name, (0, ()))
    if len(arguments) <= skipped or not _PATH_LITERAL.fullmatch(arguments[skipped]):
        return []
    # `first` stands for what is put in front: the element's target.
    return [(arguments[skipped], proc, [*first, *arguments[skipped + 1:]]) for proc, first in procs]


@dataclass(frozen=True)
class Parameter:
    name: str
    type: str
    default: str


def parameters(conn: sqlite3.Connection, path: str) -> list[Parameter] | None:
    """The parameters of the proc *path* with the defaults that take effect.

    An override that declares no default hands `null` to its parent proc, and
    the parent replaces `null` with its own default. None when *path* has no
    clear declaration.
    """
    params = _declared(conn, path)
    if params is None or "/proc/" not in path:
        return params
    owner, name = path.rsplit("/proc/", 1)
    for ancestor in store.inheritance_chain(conn, owner)[1:]:
        if all(param.default != "null" for param in params):
            break
        inherited = _declared(conn, f"{'' if ancestor == '/' else ancestor}/proc/{name}") or []
        for position, (param, above) in enumerate(zip(params, inherited, strict=False)):
            if param.default == "null":
                params[position] = replace(param, default=above.default)
    return params


def _declared(conn: sqlite3.Connection, path: str) -> list[Parameter] | None:
    """The parameters as the header of *path* writes them, or None when they are not clear.

    Names and types come from ``params``. Defaults are only in the signature text,
    which joins the lines of a declaration and keeps the comments between them.
    """
    signatures = conn.execute("SELECT DISTINCT signature FROM symbols WHERE path = ?", (path,)).fetchall()
    if len(signatures) != 1 or not signatures[0]["signature"]:
        return None
    signature = signatures[0]["signature"].replace("\\", " ")
    opening = signature.find("(")
    closing = _matching_paren(signature, opening) if opening >= 0 else None
    if closing is None:
        return None
    types: dict[str, str] = {}
    for row in conn.execute("SELECT name, type FROM params WHERE proc_path = ? ORDER BY file_id, position", (path,)):
        types.setdefault(row["name"], row["type"] or "")
    out: list[Parameter] = []
    for written in _split_args(signature[opening:closing + 1]):
        if written in ("", "..."):
            continue
        declared, _, default = written.partition("=")
        name = _LAST_WORD.search(_INPUT_TYPE.sub("", declared))
        if name is None or name.group(1) not in types or "//" in default or "/*" in default:
            return None
        value = _INPUT_TYPE.sub("", default.strip()) or "null"
        out.append(Parameter(name.group(1), types[name.group(1)], value))
    # A comma in a comment would add or hide a parameter.
    return out if [param.name for param in out] == list(types) else None
