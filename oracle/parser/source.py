"""The text of a file before and beside the grammar: what is rewritten for it, and the defines."""

from __future__ import annotations

import re

# SpacemanDMM's access-control macros: `VAR_FINAL/mob/living/owner` declares a
# var, but the grammar cannot know that and parses it as a type path, so the
# var vanished and a bogus `/datum/x/VAR_FINAL/mob/living/owner` type took its
# place (766 such types on tgstation). Before parsing, each is rewritten to the
# lower-case form, which is the same length (`VAR_FINAL` -> `var/final`), so
# every byte offset and line number still matches the file on disk.
VAR_ACCESS_MACRO = re.compile(rb"(?m)^([ \t]*)VAR_(FINAL|PRIVATE|PROTECTED)(?=/)")

# A proc header at column 0 whose type path has seven or more segments. The
# grammar loses the body of such a proc: the proc keeps only its header line, or
# disappears, sometimes together with the procs after it. The segments between
# the root and the proc are captured so `shorten_deep_headers` can join them.
_PATH_SEGMENT = rb"(?!(?:proc|verb|var)\b)\w+"
_DEEP_PROC_HEADER = re.compile(
    rb"(?m)^(/" + _PATH_SEGMENT + rb"/)"
    rb"((?:" + _PATH_SEGMENT + rb"/){5,}" + _PATH_SEGMENT + rb")"
    rb"(?=/(?:(?:proc|verb)/)?\w+[ \t]*\()"
)


def shorten_deep_headers(source: bytes) -> bytes:
    """*source* with the inner slashes of deep proc headers replaced by ``_``.

    ``/obj/a/b/c/d/e/f/Destroy()`` is parsed as ``/obj/a_b_c_d_e_f/Destroy()``,
    which the grammar handles. Only the parser sees this text. The length does
    not change, so every node offset is valid in the real source, and names are
    read from there: the joined identifier reads back as ``a/b/c/d/e/f``.
    """
    return _DEEP_PROC_HEADER.sub(lambda m: m.group(1) + m.group(2).replace(b"/", b"_"), source)


# `#define NAME value` and `#define NAME(params) value`. The name is a C-style
# identifier; the parameter list cannot contain parentheses.
_DEFINE_LINE = re.compile(r"^\s*#define\s+([A-Za-z_]\w*)(\(([^()]*)\))?\s*(.*)$")

# The characters that can change what `blank_block_comments` keeps: a quote
# opens a string, `/` may start a comment. Inside a string only a backslash
# or the closing quote matter. Everything between them is copied in one slice.
_COMMENT_SPECIAL = re.compile(r"[\"'/]")
_STRING_SPECIAL = {'"': re.compile(r'[\\"]'), "'": re.compile(r"[\\']")}


def blank_block_comments(text: str) -> list[str]:
    """Return *text* as lines with block comments and line comments removed.

    Line numbering is preserved so a recovered define keeps its real line.
    Quotes are tracked so `/*` or `//` inside a string literal stays intact,
    and `//` stops line scanning so `//***` banners cannot start block comments
    and trailing comments do not pollute `#define` values. A string does not
    continue onto the next line; a block comment does.
    """
    out: list[str] = []
    in_block = False
    for line in text.splitlines():
        pieces: list[str] = []
        index = 0
        size = len(line)
        quote: str | None = None
        while index < size:
            if in_block:
                end = line.find("*/", index)
                if end == -1:
                    break
                in_block = False
                index = end + 2
                continue
            if quote is not None:
                match = _STRING_SPECIAL[quote].search(line, index)
                if match is None:
                    pieces.append(line[index:])
                    break
                stop = match.start()
                if line[stop] == "\\":
                    # The backslash and the character it escapes are copied.
                    pieces.append(line[index:stop + 2])
                    index = stop + 2
                else:
                    pieces.append(line[index:stop + 1])
                    quote = None
                    index = stop + 1
                continue
            match = _COMMENT_SPECIAL.search(line, index)
            if match is None:
                pieces.append(line[index:])
                break
            stop = match.start()
            pieces.append(line[index:stop])
            char = line[stop]
            if char != "/":
                quote = char
                pieces.append(char)
                index = stop + 1
            elif line.startswith("//", stop):
                break
            elif line.startswith("/*", stop):
                in_block = True
                index = stop + 2
            else:
                pieces.append(char)
                index = stop + 1
        out.append("".join(pieces))
    return out


def scan_defines(text: str) -> list[tuple[str, str | None, int]]:
    """Collect `#define` directives from the text.

    The grammar is not a reliable source for these: it nests consecutive
    defines inside each other, drops defines that sit inside a mis-parsed
    expression, and turns some multi-line defines into ERROR nodes. On a 7.5k
    file fork that lost 445 of 6,857 defines, including `IS_EDIBLE`,
    `MC_AVERAGE` and `QUEUE_SMOOTH`. `#define` is line-oriented, so a text scan
    is exact; block comments are blanked first so a commented-out define is not
    indexed, and a trailing `\\` joins the continuation lines.
    """
    lines = blank_block_comments(text)
    defines: list[tuple[str, str | None, int]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = _DEFINE_LINE.match(line)
        if match is None:
            index += 1
            continue
        name = match.group(1)
        params = match.group(3)
        value = match.group(4).rstrip()
        line_number = index + 1
        # A `\` continuation belongs to the same directive, even when the
        # following line starts with `#define`.
        while value.endswith("\\") and index + 1 < len(lines):
            index += 1
            value = value[:-1].rstrip() + " " + lines[index].strip()
        value = value.strip() or None
        if params is not None:
            value = f"({params}) {value or ''}".strip()
        defines.append((name, value, line_number))
        index += 1
    return defines
