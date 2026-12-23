"""Second chance for declarations that the grammar loses.

One construct the grammar cannot read (`10 SECONDS / x`, a multi-line
``#define`` inside a proc, a raw string) does not only damage the proc that
holds it: the parser's error recovery often runs on, and the procs after it
disappear or keep only their header line. An edit inside such a proc then
belongs to no symbol, and `ci` and `impact` pass over it.

`parse_trees` contains the damage. When a file's tree looks damaged, the
declarations at column 0 are listed by a text scan and compared with the tree.
The ones that are missing, cut short or run into the next one are taken out and
parsed on their own. Every text given to the parser has the length and the line
breaks of the real source, so node offsets are valid there, and names,
signatures and bodies are read from it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# Taking out the damaged declarations can uncover others behind them. After this
# many rounds every remaining declaration is parsed on its own, so that a file
# whose damage moves on one declaration at a time does not cost a parse for each.
_MAX_ROUNDS = 6
_MAX_NESTING = 8
# Parses spent on putting one proc back together. The rest of it stays out.
_MAX_TRIALS = 500

# What matters in each lexical state. A string can hold code in brackets, and
# that code can hold strings, so the states form a stack.
_ESCAPE = rb"\\(?:\r?\n|.)"
_TOKENS = {
    "code": re.compile(_ESCAPE + rb'|//[^\n]*|/\*|@?\{"|["\'\n()\[\]{}]', re.S),
    "comment": re.compile(rb"/\*|\*/|\n"),
    "string": re.compile(_ESCAPE + rb'|["\n\[]', re.S),
    "file": re.compile(_ESCAPE + rb"|['\n]", re.S),
    "document": re.compile(_ESCAPE + rb'|"\}|[\n\[]', re.S),
}
_OPENS = {
    b"/*": "comment", b'"': "string", b"'": "file", b'{"': "document", b'@{"': "document",
    b"(": "code", b"[": "code", b"{": "code",
}
_NOT_NEWLINE = re.compile(rb"[^\r\n]")
_DECLARATION = re.compile(rb"/[A-Za-z_]")
_DIRECTIVE = re.compile(rb"[ \t]*#")
_IF = re.compile(rb"#[ \t]*if")
_ENDIF = re.compile(rb"#[ \t]*endif\b")
_PROC_HEADER = re.compile(rb"/[\w/]*\w[ \t]*\(")

# Nodes that hold top-level declarations without being one.
_CONTAINERS = frozenset(
    {"preproc_if", "preproc_ifdef", "preproc_else", "preproc_elif", "block"}
)

_PROC_TYPES = frozenset(
    {
        "proc_definition", "proc_declaration", "proc_override", "proc_statement",
        "verb_definition", "verb_declaration",
    }
)
_PATH_TYPES = _PROC_TYPES | {"type_definition", "subtype_definition"}


@dataclass(frozen=True)
class Declaration:
    """A declaration at column 0, as byte offsets into the source."""

    start: int
    last_line: int  # where the last line with code on it starts
    end: int  # the end of that line, or of the `#endif` that closes an inner `#if`
    limit: int  # where the next top-level construct starts


def _blank(data: bytes) -> bytes:
    return _NOT_NEWLINE.sub(b" ", data)


def _scan(source: bytes) -> tuple[set[int], set[int], list[tuple[int, int]]]:
    """Lexical facts about *source*: the 0-based lines that begin inside a block
    comment, the ones that continue the line before (an open string or bracket,
    or a backslash), and the offsets of all comments."""
    in_comment: set[int] = set()
    continued: set[int] = set()
    comments: list[tuple[int, int]] = []
    stack: list[str] = []
    line = position = opened = 0
    directive = source.startswith(b"#")
    while match := _TOKENS[stack[-1] if stack else "code"].search(source, position):
        state = stack[-1] if stack else "code"
        token = match.group(0)
        position = match.end()
        if token.endswith(b"\n"):
            line += 1
            if state == "comment":
                in_comment.add(line)
                continue
            if token != b"\n":
                continued.add(line)
                continue
            if "document" not in stack and (
                # A plain string ends with its line, and a bracket that a
                # directive leaves open says nothing about the next line. A path
                # at column 0 starts over after a bracket that was never closed.
                directive or "string" in stack or "file" in stack
                or _DECLARATION.match(source, position)
            ):
                stack.clear()
            if stack:
                continued.add(line)
            else:
                directive = _DIRECTIVE.match(source, position) is not None
        elif state == "comment":
            if token == b"/*":  # block comments nest in DM
                stack.append(state)
            else:
                stack.pop()
                if not stack or stack[-1] != "comment":
                    comments.append((opened, position))
        elif token.startswith(b"\\"):
            continue
        elif token.startswith(b"//"):
            comments.append((match.start(), position))
        elif state != "code" and token != b"[":
            stack.pop()
        elif token in _OPENS:
            stack.append(_OPENS[token])
            if token == b"/*":
                opened = match.start()
        elif stack:
            stack.pop()
    return in_comment, continued, comments


def declarations(source: bytes) -> list[Declaration]:
    """The type, proc and var declarations at column 0, found without the grammar."""
    in_comment, continued, _ = _scan(source)
    found: list[Declaration] = []
    start: int | None = None
    last = (0, 0)
    in_directive = False
    open_ifs = 0
    end = 0
    offset = 0

    def close(limit: int) -> None:
        if start is not None:
            found.append(Declaration(start, last[0], max(last[1], end), limit))

    for number, line in enumerate(source.split(b"\n")):
        here = offset
        offset += len(line) + 1
        code = line.strip()
        if not code or number in in_comment:
            continue
        span = (here, here + len(line.rstrip(b"\r")))
        if number in continued:
            if not in_directive:
                last = span
            continue
        in_directive = code.startswith(b"#")
        if in_directive:
            if _IF.match(code):
                open_ifs += 1
            elif open_ifs and _ENDIF.match(code):
                open_ifs -= 1
                if open_ifs == 0:
                    end = span[1]
            continue
        if code.startswith((b"//", b"/*")):
            continue
        if line[:1] in b" \t})]\"":
            last = span
            continue
        close(here)
        start = here if _DECLARATION.match(line) else None
        open_ifs = end = 0
        last = span
    close(len(source))
    return found


def _nodes_by_line_start(root: Any) -> dict[int, Any]:
    """The top-level declaration nodes, by the offset where their line starts.

    The grammar gives the leading slash of a path a node of its own, so the
    declaration itself starts one byte later.
    """
    nodes: dict[int, Any] = {}
    stack = [root]
    while stack:
        for child in stack.pop().children:
            if child.type in _CONTAINERS:
                stack.append(child)
            elif child.type != "ERROR" and child.is_named and child.start_point[1] <= 1:
                nodes[child.start_byte - child.start_point[1]] = child
    return nodes


def _proc_node(node: Any) -> Any | None:
    """The proc that a path such as ``/obj/item/proc/use()`` leads to.

    None if the path or the parameters hold an error, or if the proc found is
    not on the header's line: it would be indexed under a wrong name.
    """
    line = node.start_point[0] if node is not None else 0
    while node is not None and node.start_point[0] == line:
        if any(child.type == "ERROR" for child in node.children):
            return None
        if node.type in _PROC_TYPES:
            return node
        node = next((c for c in node.children if c.type in _PATH_TYPES), None)
    return None


def _is_suspect(root: Any) -> bool:
    """Whether the tree of a file can miss something.

    Apart from a syntax error, that is an indented line at the top level: the
    body of a declaration that ended too early.
    """
    if root.has_error:
        return True
    slash_end = -1
    for child in root.children:
        if child.type == "/":
            slash_end = child.end_byte
        elif child.start_point[1] > 0 and child.start_byte != slash_end:
            if child.is_named and child.type != "comment":
                return True
    return False


def _damaged(root: Any, source: bytes, wanted: list[Declaration]) -> list[Declaration]:
    """The declarations whose node is absent, stops early or runs into the next."""
    nodes = _nodes_by_line_start(root)
    damaged = []
    for declaration in wanted:
        node = nodes.get(declaration.start)
        if _PROC_HEADER.match(source, declaration.start):
            node = _proc_node(node)
        if node is None or not declaration.last_line < node.end_byte <= declaration.limit:
            damaged.append(declaration)
    return damaged


# Constructs the grammar cannot read, each replaced by one of the same length
# that means the same to it. They are used only on a declaration that is already
# damaged, so a wrong match cannot hurt code that parses.
_UNIT_MACRO = re.compile(
    rb"(?<![\w.])(\d+)(\.\d+)?((?:[ \t]+[A-Z][A-Z_]{2,}\b)+)(?![ \t]*[(\w#])"
)
# `(a / b) SECONDS + c`; without an operator after it the grammar copes.
_UNIT_AFTER_PAREN = re.compile(rb"(?<=\))[ \t]+[A-Z][A-Z_]{2,}(?=[ \t]*[-+*/<>=])")
_MULTILINE_DEFINE = re.compile(rb"(?m)^[ \t]*#[ \t]*define\b(?:[^\n]*\\[ \t]*\r?\n)+[^\n]*")
_RAW_STRING = re.compile(rb"(?<=[(,=])([ \t]*)(@([^\s\w\"'{(/])(?:(?!\3)[^\n])*\3)")
# `final` is also a var modifier, so the grammar takes a local of that name for one.
_VAR_NAMED_FINAL = re.compile(rb"(?m)^[ \t]+var/(?:[\w/]+/)?final[ \t]*(?:=|\r?$)")
_FINAL = re.compile(rb"\bfinal\b(?!/)")
_TRAILING_SLASH = re.compile(rb"^(/[\w/]*\w)/(?=[ \t\r]*$)")
_ABSOLUTE_PARAMETER = re.compile(rb"([(,][ \t]*)/(?=[A-Za-z_])")


def _simplify(text: bytes) -> bytes:
    """*text* without its comments and with the known constructs replaced.

    A comment at column 0 between a proc's header and its body ends the proc for
    the grammar.
    """

    def number(m: re.Match[bytes]) -> bytes:
        # `10 SECONDS` is one value: `10.0000000`.
        width = len(m.group(3))
        zeros = b"0" * width if m.group(2) else b"." + b"0" * (width - 1)
        return m.group(1) + (m.group(2) or b"") + zeros

    for start, end in reversed(_scan(text)[2]):
        text = text[:start] + _blank(text[start:end]) + text[end:]
    text = _UNIT_MACRO.sub(number, text)
    text = _UNIT_AFTER_PAREN.sub(lambda m: _blank(m.group(0)), text)
    text = _MULTILINE_DEFINE.sub(lambda m: _blank(m.group(0)), text)
    text = _RAW_STRING.sub(
        lambda m: m.group(1) + b'"' + b"_" * (len(m.group(2)) - 2) + b'"', text
    )
    if _VAR_NAMED_FINAL.search(text):
        text = _FINAL.sub(b"fina_", text)
    header, newline, body = text.partition(b"\n")
    header = _TRAILING_SLASH.sub(rb"\1 ", header)
    return _ABSOLUTE_PARAMETER.sub(rb"\1 ", header) + newline + body


def _header_end(text: bytes) -> int | None:
    """The offset after a proc header's closing parenthesis."""
    header = _PROC_HEADER.match(text)
    if header is None:
        return None
    depth = 1
    for index in range(header.end(), len(text)):
        depth += {40: 1, 41: -1}.get(text[index], 0)
        if depth == 0:
            return index + 1
    return None


def _statements(
    text: bytes, start: int, stop: int, continued: set[int]
) -> list[tuple[int, int, int]]:
    """The statements between two line starts: start, end of first line, end.

    A statement here is a line at the block's own indentation with everything
    that belongs to it: deeper lines, continued lines, closing brackets, `else`.
    """
    found: list[tuple[int, int, int]] = []
    indent: int | None = None
    number = text.count(b"\n", 0, start)
    here = start
    for line in text[start:stop].split(b"\n"):
        end = here + len(line)
        code = line.strip()
        if code:
            width = len(line) - len(line.lstrip())
            if indent is None:
                indent = width
            joins = number in continued or width > indent or code.startswith(
                (b")", b"]", b"}", b"else", b"#")
            )
            if joins and found:
                found[-1] = (found[-1][0], found[-1][1], end)
            else:
                found.append((here, end, end))
        here = end + 1
        number += 1
    return found


def _code_size(text: bytes) -> int:
    return len(text) - text.count(b" ")


def _keep_readable(text: bytes, reads: Callable[[bytes], bool]) -> bytes | None:
    """A proc without its unreadable statements, or None if that fails too.

    Starts from the header with an empty body and puts the statements back one by
    one, as long as the result reads. A statement that does not is entered: its
    first line goes back alone, or `if(1)` when that line is the unreadable part,
    and the statements under it are tried in the same way.
    """
    head = _header_end(text)
    last = text.rfind(b"\n") + 1
    if head is None or last <= head or len(text) < last + 2:
        return None
    continued = _scan(text)[1]
    # The last line keeps a one-word statement, so the proc ends where it ends.
    kept = text[:head] + _blank(text[head:last]) + b"\tx" + _blank(text[last + 2:])
    if not reads(kept):
        return None

    def put_back(start: int, stop: int, depth: int) -> None:
        nonlocal kept
        for begin, line_end, end in _statements(text, start, stop, continued):
            candidate = kept[:begin] + text[begin:end] + kept[end:]
            if reads(candidate):
                kept = candidate
                continue
            nested = _statements(text, line_end + 1, end, continued)
            if not nested or depth == _MAX_NESTING:
                continue
            line = text[begin:line_end]
            code = line.lstrip()
            margin = line[:len(line) - len(code)]
            # The block under the line needs a statement of its own to parse.
            block = nested[0][0]
            body = kept[line_end:block] + margin + b"\tx" + kept[block + len(margin) + 2:]
            before = best = kept
            for first_line in (line, margin + b"if(1)".ljust(len(code))):
                candidate = before[:begin] + first_line + body
                if len(candidate) != len(text) or not reads(candidate):
                    continue
                kept = candidate
                put_back(line_end + 1, end, depth + 1)
                if _code_size(kept) > _code_size(best):
                    best = kept
                if kept[line_end:end].split() == text[line_end:end].split():
                    break
            kept = best

    put_back(text.index(b"\n", head) + 1, len(text), 0)
    return kept


def parse_trees(source: bytes, parse: Callable[[bytes], Any]) -> list[Any]:
    """Syntax trees that together cover *source*.

    The first tree is the file, without the declarations that its first parse
    damaged. The others hold those.
    """
    tree = parse(source)
    if not _is_suspect(tree.root_node):
        return [tree]
    intact = declarations(source)
    taken: list[Declaration] = []
    text = bytearray(source)
    rounds = 0
    while damaged := _damaged(tree.root_node, source, intact):
        rounds += 1
        if rounds > _MAX_ROUNDS:
            damaged = intact
        taken += damaged
        out = set(damaged)
        intact = [d for d in intact if d not in out]
        for d in damaged:
            text[d.start:d.end] = _blank(source[d.start:d.end])
        tree = parse(bytes(text))
    if not taken:
        return [tree]

    empty = _blank(source)
    clean = bytearray(empty)
    trees = [tree]
    for d in taken:
        readable, has_error = _read_alone(source[d.start:d.end], d, parse)
        if has_error:
            trees.append(parse(empty[:d.start] + readable + empty[d.end:]))
        else:
            # Without errors there is nothing to spill over: one tree for all.
            clean[d.start:d.end] = readable
    trees.append(parse(bytes(clean)))
    return trees


def _read_alone(
    text: bytes, declaration: Declaration, parse: Callable[[bytes], Any]
) -> tuple[bytes, bool]:
    """The best readable form of one declaration, and whether errors remain.

    In order: as written, simplified, and without its unreadable statements.
    """
    here = Declaration(0, declaration.last_line - declaration.start, len(text), len(text) + 1)
    trials = 0

    def reads(candidate: bytes, errors_allowed: bool = False) -> bool:
        nonlocal trials
        trials += 1
        if trials > _MAX_TRIALS:
            return False
        root = parse(candidate + b"\n").root_node
        return (errors_allowed or not root.has_error) and not _damaged(root, text, [here])

    if reads(text):
        return text, False
    simple = _simplify(text)
    if reads(simple):
        return simple, False
    if reads(simple, errors_allowed=True):
        return simple, True
    partial = _keep_readable(simple, reads)
    return (text, True) if partial is None else (partial, False)
