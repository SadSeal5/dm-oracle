"""Evaluate DM preprocessor conditionals for a chosen set of build defines.

Without this, the indexer parses every `#if` branch, so a proc defined twice
(once under `#ifdef TESTING`, once under `#else`) appears as two procs with
the same path. With build defines supplied, inactive branches are blanked
before parsing. Lines are blanked rather than removed, so line numbers still
match the file on disk and `show` and `ci` keep working.

Only the conditions the codebase actually uses are supported: `#if`,
`#ifdef`, `#ifndef`, `#elif`, `#else`, `#endif`, with integer literals,
identifiers (a defined identifier with an integer value is that integer, a
defined identifier without one is 1, an undefined one is 0), `defined(X)`,
`!`, `&&`, `||`, comparisons, `+`, `-`, and parentheses. Anything the
evaluator cannot parse is treated as true, so the branch stays indexed: the
conservative choice, since a missing symbol is worse than an extra one.
"""

from __future__ import annotations

import re

_DIRECTIVE = re.compile(r"^\s*#\s*(if|ifdef|ifndef|elif|else|endif)\b(.*)$")
_TOKEN = re.compile(r"\s*(defined|0x[0-9a-fA-F]+|\d+|[A-Za-z_]\w*|&&|\|\||==|!=|<=|>=|[()!<>+\-])")
_MAX_MACRO_DEPTH = 8


class _Unparsable(Exception):
    pass


def _tokenize(expr: str) -> list[str]:
    tokens: list[str] = []
    pos = 0
    expr = expr.split("//", 1)[0].split("/*", 1)[0]
    while pos < len(expr):
        if expr[pos].isspace():
            pos += 1
            continue
        match = _TOKEN.match(expr, pos)
        if not match:
            raise _Unparsable(expr)
        tokens.append(match.group(1))
        pos = match.end()
    return tokens


class _Evaluator:
    """Recursive descent over the token list. Precedence: ||, &&, cmp, +-, unary."""

    def __init__(self, tokens: list[str], defines: dict[str, str], depth: int = 0) -> None:
        self.tokens = tokens
        self.pos = 0
        self.defines = defines
        self.depth = depth

    def peek(self) -> str | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self, expected: str | None = None) -> str:
        token = self.peek()
        if token is None or (expected is not None and token != expected):
            raise _Unparsable(expected or "token")
        self.pos += 1
        return token

    def parse(self) -> int:
        value = self.or_expr()
        if self.peek() is not None:
            raise _Unparsable("trailing tokens")
        return value

    def or_expr(self) -> int:
        value = self.and_expr()
        while self.peek() == "||":
            self.take()
            rhs = self.and_expr()
            value = 1 if (value or rhs) else 0
        return value

    def and_expr(self) -> int:
        value = self.cmp_expr()
        while self.peek() == "&&":
            self.take()
            rhs = self.cmp_expr()
            value = 1 if (value and rhs) else 0
        return value

    def cmp_expr(self) -> int:
        value = self.add_expr()
        while self.peek() in {"==", "!=", "<", ">", "<=", ">="}:
            op = self.take()
            rhs = self.add_expr()
            value = int(
                {
                    "==": value == rhs,
                    "!=": value != rhs,
                    "<": value < rhs,
                    ">": value > rhs,
                    "<=": value <= rhs,
                    ">=": value >= rhs,
                }[op]
            )
        return value

    def add_expr(self) -> int:
        value = self.unary()
        while self.peek() in {"+", "-"}:
            op = self.take()
            rhs = self.unary()
            value = value + rhs if op == "+" else value - rhs
        return value

    def unary(self) -> int:
        token = self.peek()
        if token == "!":
            self.take()
            return 0 if self.unary() else 1
        if token == "-":
            self.take()
            return -self.unary()
        return self.primary()

    def primary(self) -> int:
        token = self.take()
        if token == "(":
            value = self.or_expr()
            self.take(")")
            return value
        if token == "defined":
            if self.peek() == "(":
                self.take("(")
                name = self.take()
                self.take(")")
            else:
                name = self.take()
            return 1 if name in self.defines else 0
        if re.fullmatch(r"0x[0-9a-fA-F]+", token):
            return int(token, 16)
        if token.isdigit():
            return int(token)
        if re.fullmatch(r"[A-Za-z_]\w*", token):
            return self.identifier(token)
        raise _Unparsable(token)

    def identifier(self, name: str) -> int:
        if name not in self.defines:
            return 0
        value = self.defines[name].strip()
        if value == "":
            return 1
        if self.depth >= _MAX_MACRO_DEPTH:
            raise _Unparsable(name)
        # A define's value can itself be an expression; evaluate it one level down.
        nested = _Evaluator(_tokenize(value), self.defines, self.depth + 1)
        return nested.parse()


def evaluate(expr: str, defines: dict[str, str]) -> bool:
    """True when the condition holds. Unparsable conditions count as true."""
    try:
        return bool(_Evaluator(_tokenize(expr), defines).parse())
    except (_Unparsable, ValueError, ZeroDivisionError):
        return True


def blank_inactive(text: str, defines: dict[str, str]) -> str:
    """Return *text* with inactive preprocessor branches replaced by empty lines.

    Directive lines are blanked as well, so nothing inside an inactive branch
    (including its `#define`s) reaches the parser. Blanked lines keep their byte
    length, so line numbers and byte offsets still match the file on disk.
    """
    out: list[str] = []
    # Each frame: [parent_active, branch_taken, active]
    stack: list[list[bool]] = []

    def active() -> bool:
        return all(frame[2] for frame in stack)

    def blank(line: str) -> str:
        # Spaces, one per byte: the parser's byte offsets stay exact.
        return " " * len(line.encode("utf-8", "surrogateescape"))

    for line in text.split("\n"):
        match = _DIRECTIVE.match(line)
        if not match:
            out.append(line if active() else blank(line))
            continue

        keyword, rest = match.group(1), match.group(2)
        if keyword in ("if", "ifdef", "ifndef"):
            parent_active = active()
            if not parent_active:
                cond = False
            elif keyword == "if":
                cond = evaluate(rest, defines)
            elif keyword == "ifdef":
                cond = rest.strip().split()[0] in defines if rest.strip() else True
            else:
                cond = not (rest.strip().split()[0] in defines if rest.strip() else False)
            stack.append([parent_active, cond, parent_active and cond])
        elif keyword == "elif" and stack:
            frame = stack[-1]
            if frame[0] and not frame[1]:
                cond = evaluate(rest, defines)
                frame[1] = cond
                frame[2] = cond
            else:
                frame[2] = False
        elif keyword == "else" and stack:
            frame = stack[-1]
            frame[2] = frame[0] and not frame[1]
            frame[1] = True
        elif keyword == "endif" and stack:
            stack.pop()
        out.append(blank(line))

    return "\n".join(out)


def parse_define_args(items: list[str]) -> dict[str, str]:
    """Turn ``NAME`` or ``NAME=VALUE`` command-line items into a define map."""
    defines: dict[str, str] = {}
    for item in items:
        name, sep, value = item.partition("=")
        name = name.strip()
        if not re.fullmatch(r"[A-Za-z_]\w*", name):
            raise ValueError(f"not a valid macro name: {item!r}")
        defines[name] = value if sep else ""
    return defines
