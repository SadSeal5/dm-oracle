"""Everything about one signal: what it passes, what a handler can return, who sends it, who listens.

`SEND_SIGNAL` and `RegisterSignal` are far apart in the code and the compiler
checks neither against the other. A handler has to know the arguments, and only
the senders and the comment above the `#define` tell.
"""

from __future__ import annotations

import difflib
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from . import untrusted
from .arguments import param_names, signature_of
from .codebase import FileCode

_COMMENT = re.compile(r"^\s*(?://+|/\*+|\*+/?)\s?")
_DEFINE = re.compile(r"^(\s*)#\s*define\s+(\w+)(?:\([^)]*\))?\s*(.*?)\s*(?://.*)?$")
# Which argument of a sending macro names the signal. What follows is passed on.
_SENDERS = {"SEND_SIGNAL": 1, "SEND_GLOBAL_SIGNAL": 0, "SEND_TRANSPORT_SIGNAL": 0}
_DOC_LINES = 20


@dataclass(frozen=True)
class Constant:
    """A value a handler can return, declared indented below the signal."""

    name: str
    value: str
    doc: str


@dataclass(frozen=True)
class Definition:
    file: str
    line: int
    value: str
    doc: str
    returns: tuple[Constant, ...]


@dataclass(frozen=True)
class Sender:
    signal: str
    path: str | None
    file: str
    line: int
    # None when a macro such as `ADD_TRAIT` sends the signal.
    passes: tuple[str, ...] | None


@dataclass
class Handler:
    signal: str
    path: str
    file: str
    line: int
    # None when the index does not know the proc.
    params: str | None
    registered_in: list[str] = field(default_factory=list)
    # Parameters that stay null, because no sender passes that many arguments.
    not_passed: tuple[str, ...] = ()


@dataclass
class SignalInfo:
    name: str
    definition: Definition | None
    senders: list[Sender]
    handlers: list[Handler]
    # Vars whose default is this signal. Code that sends the var sends the signal.
    stored_in: list[str] = field(default_factory=list)

    def to_dict(self, limit: int) -> dict:
        definition = self.definition
        flagged = untrusted.instruction_like_lines(definition.doc) if definition else []
        return {
            "signal": self.name,
            "definition": definition
            and {
                "file": definition.file,
                "line": definition.line,
                "value": definition.value,
                "doc": definition.doc,
                "returns": [vars(item) for item in definition.returns],
                **({"instruction_like_lines": [line for line, _ in flagged]} if flagged else {}),
            },
            "senders_total": len(self.senders),
            "senders": [
                {**vars(item), "passes": None if item.passes is None else list(item.passes)}
                for item in self.senders[:limit]
            ],
            "stored_in": self.stored_in[:limit],
            "handlers_total": len(self.handlers),
            "handlers": [{**vars(item), "not_passed": list(item.not_passed)} for item in self.handlers[:limit]],
        }


def lookup(conn: sqlite3.Connection, root: Path, name: str) -> SignalInfo | None:
    """The signal called *name*: a `#define`, its string value, or one use such as `COMSIG_X(TOOL_WELDER)`."""
    name = name.strip().strip('"')
    macro = name.partition("(")[0]
    defined = conn.execute(
        "SELECT d.name, d.value, d.line, f.path AS file FROM defines d JOIN files f ON f.id = d.file_id "
        "WHERE d.name = ? OR d.value = ? ORDER BY d.name = ? DESC, f.path, d.line LIMIT 1",
        (macro, f'"{name}"', macro),
    ).fetchone()
    if defined is not None and defined["name"] != macro:
        name = macro = defined["name"]
    spellings = {name}
    if defined is not None and (defined["value"] or "").startswith('"'):
        spellings.add(defined["value"].strip('"'))
    marks = ",".join("?" for _ in spellings)
    rows = conn.execute(
        f"""
        SELECT g.kind, g.signal, g.handler_path, g.handler_raw, g.line, f.path AS file, s.path AS caller
        FROM signals g JOIN files f ON f.id = g.file_id LEFT JOIN symbols s ON s.id = g.caller_symbol_id
        WHERE g.signal IN ({marks}) OR (? AND substr(g.signal, 1, ?) = ?)
        ORDER BY f.path, g.line, g.id
        """,
        (*spellings, "(" not in name, len(macro) + 1, f"{macro}("),
    ).fetchall()
    if not rows and (defined is None or not _is_signal(macro)):
        return None

    codes = _Sources(root)
    senders = [
        Sender(row["signal"], row["caller"], row["file"], row["line"], _passes(codes, row))
        for row in rows
        if row["kind"] == "emit"
    ]
    senders += _sent_by_defines(conn, macro)
    return SignalInfo(
        name=name,
        definition=_definition(codes, defined) if defined is not None else None,
        senders=senders,
        handlers=_handlers(conn, [row for row in rows if row["kind"] != "emit"], senders),
        stored_in=[
            row["path"]
            for row in conn.execute(
                "SELECT DISTINCT path, signature FROM symbols WHERE kind = 'var' AND instr(signature, ?) ORDER BY path",
                (macro,),
            )
            if re.search(rf"=.*\b{re.escape(macro)}\b", row["signature"])
        ],
    )


def similar(conn: sqlite3.Connection, name: str, limit: int = 8) -> list[str]:
    """Signals whose name contains *name* or looks like it, for a name that does not exist."""
    names = {
        row["name"]
        for row in conn.execute(
            "SELECT signal AS name FROM signals UNION SELECT name FROM defines WHERE name LIKE 'COMSIG%'"
        )
    }
    macros = sorted({item.partition("(")[0] for item in names if _is_signal(item)})
    wanted = name.strip().strip('"').partition("(")[0].upper()
    inside = [item for item in macros if wanted in item]
    close = difflib.get_close_matches(wanted, macros, n=limit, cutoff=0.6)
    return list(dict.fromkeys([*sorted(inside, key=len), *close]))[:limit]


def _is_signal(name: str) -> bool:
    return name.startswith(("COMSIG", "SIGNAL_"))


class _Sources:
    """Files read once, as lines and as code without comments."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._texts: dict[str, str] = {}
        self._codes: dict[str, FileCode] = {}

    def text(self, file: str) -> str:
        if file not in self._texts:
            try:
                self._texts[file] = (self.root / file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                self._texts[file] = ""
        return self._texts[file]

    def code(self, file: str) -> FileCode:
        if file not in self._codes:
            self._codes[file] = FileCode(self.text(file))
        return self._codes[file]


def _sent_by_defines(conn: sqlite3.Connection, macro: str) -> list[Sender]:
    """Macros such as `EX_ACT` that send the signal from their own body. The index has no edge for these."""
    return [
        Sender(macro, f"#define {row['name']}", row["file"], row["line"], passes)
        for row in conn.execute(
            "SELECT d.name, d.value, d.line, f.path AS file FROM defines d JOIN files f ON f.id = d.file_id "
            "WHERE instr(d.value, ?) AND instr(d.value, 'SEND_') ORDER BY f.path, d.line",
            (macro,),
        )
        if (passes := passed_in(FileCode(row["value"]).calls(), macro)) is not None
    ]


def _passes(codes: _Sources, row: sqlite3.Row) -> tuple[str, ...] | None:
    """The arguments behind the signal in the `SEND_SIGNAL` on this line."""
    return passed_in(codes.code(row["file"]).calls(row["line"]), row["signal"].partition("(")[0])


def passed_in(calls: Iterable[tuple[str, list[str], int, int]], macro: str) -> tuple[str, ...] | None:
    found = {
        tuple(" ".join(argument.split()) for argument in arguments[index + 1 :])
        for name, arguments, _first, _last in calls
        if (index := _SENDERS.get(name)) is not None
        and len(arguments) > index
        and arguments[index].partition("(")[0].strip() == macro
    }
    return found.pop() if len(found) == 1 else None


def _handlers(conn: sqlite3.Connection, rows: list[sqlite3.Row], senders: list[Sender]) -> list[Handler]:
    found: dict[tuple[str, str], Handler] = {}
    for row in rows:
        # A handler the index could not find is listed by its written name, at the registration.
        path = row["handler_path"] or row["handler_raw"] or "?"
        key = row["signal"], path
        if key not in found:
            declared = conn.execute(
                "SELECT s.signature, s.start_line, f.path AS file FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE s.path = ? ORDER BY f.path, s.start_line LIMIT 1",
                (path,),
            ).fetchone()
            header = (declared["signature"] or "") if declared else ""
            found[key] = Handler(
                signal=row["signal"],
                path=path,
                file=declared["file"] if declared else row["file"],
                line=declared["start_line"] if declared else row["line"],
                params=header.partition("(")[2].rpartition(")")[0] if declared else None,
                not_passed=_not_passed(conn, path, row["signal"], senders) if declared else (),
            )
        where = row["caller"] or f"{row['file']}:{row['line']}"
        if where not in found[key].registered_in:
            found[key].registered_in.append(where)
    return sorted(found.values(), key=lambda item: (item.path, item.signal))


def _not_passed(
    conn: sqlite3.Connection, handler: str, signal: str, senders: list[Sender]
) -> tuple[str, ...]:
    passed = [sender.passes for sender in senders if sender.signal == signal]
    params, signature = param_names(conn, handler), signature_of(conn, handler)
    if not passed or None in passed or any("##" in item for sent in passed for item in sent or ()) or params is None or signature is None or signature.open_ended:
        return ()
    # The source of the signal comes first.
    widest = 1 + max(len(arguments) for arguments in passed if arguments is not None)
    return params[widest:]


def _definition(codes: _Sources, row: sqlite3.Row) -> Definition:
    lines = codes.text(row["file"]).splitlines()
    above: list[str] = []
    index = row["line"] - 2
    while 0 <= index < len(lines) and len(above) < _DOC_LINES and _COMMENT.match(lines[index]):
        above.append(lines[index])
        index -= 1
    return Definition(
        file=row["file"],
        line=row["line"],
        value=row["value"] or "",
        doc=_plain(above[::-1]),
        returns=_returns(lines[row["line"] :]),
    )


def _returns(lines: list[str]) -> tuple[Constant, ...]:
    """The indented defines right below a signal."""
    found: list[Constant] = []
    doc: list[str] = []
    for line in lines:
        define = _DEFINE.match(line)
        if define and define.group(1):
            found.append(Constant(define.group(2), define.group(3), _plain(doc)))
            doc = []
        elif _COMMENT.match(line) and not (found and line[:1] == "/"):
            doc.append(line)
        else:
            # A blank line, the next signal, or the comment that starts it.
            break
    return tuple(found)


def _plain(lines: list[str]) -> str:
    """Comment text without its markers."""
    return "\n".join(_COMMENT.sub("", line).removesuffix("*/").rstrip() for line in lines).strip()
