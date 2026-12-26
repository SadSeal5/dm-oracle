"""What the parser finds in a file."""

from __future__ import annotations

from dataclasses import dataclass, field

from tree_sitter import Node

PROC_SEGMENT = "proc"
VAR_SEGMENT = "var"
VERB_SEGMENT = "verb"

# The body of a top-level macro call (`ADMIN_VERB(...)` and its indented
# lines) is indexed as a provisional proc under this prefix and flag until the
# resolver knows which proc the macro declares (see `SymbolWalker` in `symbols.py`).
MACRO_BODY_PREFIX = "/__macro__/"
MACRO_BODY_FLAG = "macro"

# A type that no file declares on a line of its own, only through its procs
# (see `indexer._sync_implicit_types`).
IMPLICIT_TYPE_FLAG = "implicit"


@dataclass
class ParsedSymbol:
    kind: str
    path: str
    name: str
    parent: str | None
    signature: str | None
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    flags: str = ""
    doc: str | None = None
    body: str = ""
    node: Node | None = field(default=None, repr=False)


@dataclass
class ParsedCall:
    callee_raw: str
    kind: str
    line: int
    col: int
    caller_path: str | None


@dataclass
class ParsedSignal:
    """A signal registration or emission inside a proc body."""

    kind: str  # 'register' | 'emit'
    signal: str
    target_raw: str | None
    handler_raw: str | None  # a resolvable callee target, when the handler is static
    line: int
    col: int
    caller_path: str | None


@dataclass
class ParsedFile:
    path: str
    source: bytes
    symbols: list[ParsedSymbol] = field(default_factory=list)
    calls: list[ParsedCall] = field(default_factory=list)
    defines: list[tuple[str, str | None, int]] = field(default_factory=list)
    includes: list[str] = field(default_factory=list)
    params: list[tuple[str, str, str | None, int]] = field(default_factory=list)
    locals: list[tuple[str, str, str | None, int]] = field(default_factory=list)
    inherits: list[tuple[str, str, int]] = field(default_factory=list)
    signals: list[ParsedSignal] = field(default_factory=list)
    narrowings: list[tuple[str, str, str, int, int]] = field(default_factory=list)
    # Top-level macro invocations: (name, argument text, line, body vars).
    # `SUBSYSTEM_DEF(tgui)` and `GLOBAL_DATUM_INIT(x, /type, ...)` declare
    # globals only once expanded with defines from other files, so the
    # resolver expands them; body vars are `name:/type` pairs, comma-joined,
    # for the typed `var/` lines of the macro's indented body.
    macro_calls: list[tuple[str, str, int, str]] = field(default_factory=list)
    error: str | None = None
    # Parser-internal: type paths already declared in this file, so an
    # implicit re-declaration (a prefix-form proc on the same type) does not
    # add a competing inheritance edge. Not stored in the index.
    declared_types: set[str] = field(default_factory=set, repr=False)

    @property
    def loc(self) -> int:
        return self.source.count(b"\n") + 1


def macro_body_path(name: str, line: int) -> str:
    """The provisional path of the macro body that starts on *line*."""
    return f"{MACRO_BODY_PREFIX}{name}/{line}"
