"""Reading DM source as text: what is code, and what is a comment or a string."""

from __future__ import annotations

import re

_CODE_STOP = re.compile(r"//|/\*|\{\"|[\"'\[\]]")
_COMMENT_STOP = re.compile(r"/\*|\*/")
_STRING_STOPS = {
    '"': re.compile(r'\\|"|\[|\n'),
    "'": re.compile(r"\\|'|\n"),
    '"}': re.compile(r'\\|"\}|\['),
}


def _as_word(text: str) -> str:
    """*text* with everything but letters, digits and line breaks spelled as a number."""
    return re.sub(r"[^A-Za-z0-9\n]", lambda match: f"_{ord(match.group()):x}_", text)


def code_only(text: str, keep_strings: bool = False) -> str:
    """*text* without comments and string contents, line breaks kept.

    A string leaves ``""`` behind, so it still counts as an argument. Code
    inside its ``[...]`` stays in front of that, because it is compiled. With
    *keep_strings*, the contents stay there as well, as words that no reader of
    code trips over: two strings then look the same only when they are.
    """
    out: list[str] = []
    # Open strings, outermost first, each with the count of unclosed `[` in the
    # code embedded in it, or None while the string text itself is being read.
    strings: list[tuple[str, int | None]] = []
    index, size = 0, len(text)
    while index < size:
        closing, depth = strings[-1] if strings else ("", 0)
        if depth is None:
            match = _STRING_STOPS[closing].search(text, index)
            stop = match.start() if match else size
            out.append(_as_word(text[index:stop]) if keep_strings else "\n" * text.count("\n", index, stop))
            if match is None:
                break
            token, index = match.group(), match.end()
            if token == "\\":
                if text[index:index + 1] == "\n":
                    out.append("\n")
                elif keep_strings:
                    out.append(_as_word(text[index - 1:index + 1]))
                index += 1
            elif token == "[":
                strings[-1] = (closing, 0)
                out.append(" ")
            else:
                # The closing quote, or a line break: an unbalanced quote
                # never spans lines.
                strings.pop()
                out.append("\n" if token == "\n" else ' ""')
            continue
        match = _CODE_STOP.search(text, index)
        out.append(text[index:match.start() if match else size])
        if match is None:
            break
        token, index = match.group(), match.end()
        if token == "//":
            index = text.find("\n", index)
            if index < 0:
                break
        elif token == "/*":
            level, start = 1, index
            while level:
                inner = _COMMENT_STOP.search(text, index)
                if inner is None:
                    index = size
                    break
                level += 1 if inner.group() == "/*" else -1
                index = inner.end()
            out.append("\n" * text.count("\n", start, index))
        elif token in ('"', "'", '{"'):
            strings.append(('"}' if token == '{"' else token, None))
        elif token == "[":
            if strings:
                strings[-1] = (closing, depth + 1)
            out.append(token)
        elif strings and depth == 0:
            strings[-1] = (closing, None)
            out.append(" ")
        else:
            if strings:
                strings[-1] = (closing, depth - 1)
            out.append(token)
    return "".join(out)
