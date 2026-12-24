"""Calls that fit the target's parameters but may mean something else there.

The compiler accepts such a call and nothing fails at runtime. ``gib(FALSE)``
answers "no brain?" upstream and "drop what?" in a target whose proc is
``gib(drop_bitflags)``. ``explosion(src, 1)`` gets flames when the target's default
for ``flame_range`` is no longer ``0``.

Both are suspicions, not errors: a parameter with another name can still be the
same one. The filters below drop the renames that the index can recognise.
"""

from __future__ import annotations

import ast
import operator
import re
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace

from . import store
from .parser import _split_args
from .resolve import _matching_paren

_NAMED = re.compile(r"\s*(\w+)\s*=(?!=)")
_INPUT_TYPE = re.compile(r"\s+as\s+[\w|]+(?:\s+in\s.*)?\s*$", re.S)
_LAST_WORD = re.compile(r"(\w+)\s*$")
# A quoted string or file, or a macro name that is not called like a function.
_QUOTED_OR_WORD = re.compile(r"\"(?:\\.|[^\"\\])*\"|'[^'\n]*'|[A-Za-z_]\w*(?!\w|\s*\()")
_FILE_FOLDER = re.compile(r"'[^'\n]*/([^'/\n]*)'")
# How `null` is written for a switch or a set of flags. A number is different:
# `isnull` tells `0` and `null` apart, and procs use that for "not given".
_LIKE_NULL = frozenset({"null", "FALSE", "NONE"})
_OWN_VAR = re.compile(r"(?:src\.)?[A-Za-z_]\w*")
_MAX_MACRO_DEPTH = 8

_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.BitOr: operator.or_,
    ast.BitAnd: operator.and_,
    ast.BitXor: operator.xor,
    ast.LShift: operator.lshift,
    ast.RShift: operator.rshift,
}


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


@dataclass(frozen=True)
class Callee:
    """One proc in one index: its parameters and how to read its body."""

    conn: sqlite3.Connection
    params: list[Parameter]
    body: Callable[[], str]


def suspicions(arguments: list[str], source: Callee, target: Callee) -> Iterator[str]:
    """What may differ for a call written for *source* that now reaches *target*.

    A parameter that gets `null` takes its default, as if it was left out.
    """
    named = {
        match.group(1)
        for argument in arguments
        if (match := _NAMED.match(argument)) and argument[match.end():].strip() != "null"
    }
    positional = [argument for argument in arguments if not _NAMED.match(argument)]
    old_names, new_names = {param.name for param in source.params}, {param.name for param in target.params}

    # A name both lists have at different places is an error, not a suspicion.
    for position, (argument, meant, gets) in enumerate(
        zip(positional, source.params, target.params, strict=False), 1
    ):
        if argument in ("", "null") or meant.name in new_names or gets.name in old_names:
            continue
        if not _is_rename(source.conn, target.conn, meant, gets):
            yield f"argument {position} is {_described(gets)}, was {_described(meant)}"

    def left_out(params: list[Parameter]) -> dict[str, Parameter]:
        given = {
            param.name
            for param, argument in zip(params, positional, strict=False)
            if argument not in ("", "null")
        }
        return {param.name: param for param in params if param.name not in given | named}

    now = left_out(target.params)
    for name, param in left_out(source.params).items():
        if name in now and not _same_default(name, source, param.default, target, now[name].default):
            yield f"{name} is left out and defaults to {now[name].default}, was {param.default}"


def _described(param: Parameter) -> str:
    return f"{param.type}/{param.name}" if param.type else param.name


def _is_rename(
    source_conn: sqlite3.Connection, target_conn: sqlite3.Connection, meant: Parameter, gets: Parameter
) -> bool:
    """Whether the two are probably one parameter under a new name.

    Declared types decide when both have one. Otherwise the names do: one is part
    of the other (`reagent`, `target_reagent`), or the old one is a mere letter.
    """
    if meant.type and gets.type:
        return any(
            meant.type in store.inheritance_chain(conn, gets.type)
            or gets.type in store.inheritance_chain(conn, meant.type)
            for conn in (source_conn, target_conn)
        )
    old, new = (param.name.replace("_", "").lower() for param in (meant, gets))
    return len(old) < 3 or old in new or len(new) > 2 and new in old


def _same_default(name: str, source: Callee, old: str, target: Callee, new: str) -> bool:
    if old == new:
        return True
    if old == "null":
        return _stands_for_null(name, target, new, source)
    if new == "null":
        return _stands_for_null(name, source, old, target)
    before, after = _expanded(source.conn, old), _expanded(target.conn, new)
    if before == after:
        return True
    number = _number(before)
    return number is not None and number == _number(after)


def _stands_for_null(name: str, callee: Callee, default: str, other: Callee) -> bool:
    """Whether *default* in the header of *callee* does what `null` does in *other*.

    It does when *other* assigns the same value in its body, and when the default
    is a var of the owner: `new_amount = amount` leaves `amount` as it is.
    """
    if default in _LIKE_NULL:
        return True
    if _OWN_VAR.fullmatch(default) and _expanded(callee.conn, default) == default:
        return True
    return re.search(rf"(?<![\w.]){name}\s*(?:\|\|)?=\s*{re.escape(default)}(?![\w.(])", other.body()) is not None


def _expanded(conn: sqlite3.Connection, value: str, depth: int = 0) -> str:
    """*value* with its macros replaced, without spaces and the folders of files."""

    def expand(match: re.Match[str]) -> str:
        word = match.group()
        if word[0] in "\"'":
            return word
        if word in ("TRUE", "FALSE"):
            return str(int(word == "TRUE"))
        rows = conn.execute("SELECT DISTINCT value FROM defines WHERE name = ? LIMIT 2", (word,)).fetchall()
        if len(rows) != 1 or not rows[0]["value"] or depth >= _MAX_MACRO_DEPTH:
            return word
        return _expanded(conn, rows[0]["value"], depth + 1)

    text = _QUOTED_OR_WORD.sub(expand, value)
    return re.sub(r"\s+", "", _FILE_FOLDER.sub(r"'\1'", text))


def _number(text: str) -> float | None:
    """The value of an arithmetic expression, None for anything else."""

    def value(node: ast.expr) -> float:
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -value(node.operand)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
            return _OPERATORS[type(node.op)](value(node.left), value(node.right))
        raise ValueError(text)

    try:
        return value(ast.parse(text, mode="eval").body)
    except (SyntaxError, ValueError, TypeError, ArithmeticError, RecursionError, MemoryError):
        return None
