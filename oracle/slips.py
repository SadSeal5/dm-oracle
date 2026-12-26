"""Find lines that compile and cannot do what they were written for.

Each of these needs no guess about the intent of the code: a var assigned to
itself, a `switch` value or a list key written twice, `min()` or `max()` of one
number, and a var read where the code has just found it null.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterator

from . import store
from .arguments import _arguments, _split_member
from .replaced import _branches, _exact
from .resolve import _matching_paren
from .signatures import Checker, FileCode

_SELF = re.compile(r"\s*(\w+(?:\.\w+)*)\s*=\s*(\w+(?:\.\w+)*)\s*;?\s*")
_SWITCH = re.compile(r"(?m)^([ \t]*)switch[ \t]*(?=\()")
_CASE = re.compile(r"\s*if\s*(?=\()")
_LIST = re.compile(r"(?<![\w./])a?list\s*(?=\()")
# Not `/obj/item{layer = 1}`, a changed type and no key.
_KEY = re.compile(r"\s*([^(){}=<>!]+?)\s*=(?!=)")
_EXTREME = re.compile(r"(?<![\w./])(min|max)\s*(?=\()")
_SUM = re.compile(r"[\w\s.]+(?:[+*/][\w\s.]+)+")
# One number, not a list that could hold several.
_NUMBER = re.compile(r"[^()\[\]\"]*(?<!^)[*/%+-][^()\[\]\"]*|(?:rand|round|floor|ceil|abs|sqrt|length|clamp)\s*\(.*\)", re.S)
_NULL = re.compile(r"(?m)^([ \t]*)(?:else\s+)?if\s*\(\s*(?:!\s*(\w+)|isnull\(\s*(\w+)\s*\))\s*\)(.*)$")
_BOTH = re.compile(r"(?:!\s*(\w+)|(?<![\w!])isnull\(\s*(\w+)\s*\))\s*&&\s*!*\s*(\w+)\s*\.\s*\w")
_CALL = re.compile(r"\w\s*\(")
# The proc ends there anyway.
_REPORT = re.compile(r"\s*(?:CRASH|stack_trace)\s*\(")
_STATIC = re.compile(r"var/(?:\w+/)*(?:static|global)/")
_AMOUNT = re.compile(r"\d+(?:\.\d+)?")
# Something a list can hold more of, a type or a file. A second `SKILL_PILOT = 1` adds no skill.
_THING = re.compile(r'/\w[\w/]*|\w+_2e_\w{2,4} ""')
# What letters become in a file that is not UTF-8, all of them the same.
_LOST = "_fffd_"
_NOTHING = re.compile(r"null|a?list\(\s*\)|\"\"|")
# Vars that BYOND gives every atom. No file declares them.
_BUILT_IN = frozenset({
    "alpha", "appearance_flags", "blend_mode", "color", "contents", "density", "desc", "dir", "gender", "icon",
    "icon_state", "invisibility", "layer", "loc", "maptext", "mouse_opacity", "name", "opacity", "overlays", "pixel_x",
    "pixel_y", "plane", "suffix", "tag", "text", "transform", "underlays", "verbs", "vis_contents", "x", "y", "z",
})


@dataclass(frozen=True)
class Slip:
    """The line in the proc or type *path* that cannot do what it says."""

    path: str
    file: str
    line: int
    problem: str

    def to_dict(self) -> dict:
        return {"path": self.path, "file": self.file, "line": self.line, "problem": self.problem}


def find_slips(checker: Checker) -> list[Slip]:
    """The slips on lines the diff wrote or changed. A pair counts when either line did."""
    found = []
    for file, ranges in sorted(checker.touched.items()):
        code = checker._code_of(file) if ranges else None
        row = checker.conn.execute("SELECT id FROM files WHERE path = ?", (file,)).fetchone()
        if code is None or row is None:
            continue
        # A duplicate is only one when the strings are the same too.
        exact = _exact(checker, file)
        slips = {
            **dict(_one_number(code)),
            **dict(_assigned_to_itself(checker, row["id"], code)),
            **dict(_twice(exact)),
            **dict(_read_of_null(checker, row["id"], code)),
        }
        for (line, other), problem in sorted(slips.items()):
            if checker._is_touched(file, line, line) or checker._is_touched(file, other, other):
                found.append(Slip(checker._proc_at(row["id"], line) or file, file, line, problem))
    return found


_Found = Iterator[tuple[tuple[int, int], str]]


def _lines(code: FileCode) -> list[str]:
    return code.text.split("\n")


def _assigned_to_itself(checker: Checker, file_id: int, code: FileCode) -> _Found:
    depth, continued = 0, False
    for number, line in enumerate(_lines(code), 1):
        match = _SELF.fullmatch(line)
        # `dir = dir` in the arguments of a call passes the var on. `loc = loc` places the object again.
        if (
            match
            and match.group(1).rpartition(".")[2] != "loc"
            and match.group(1) == match.group(2)
            and depth == 0
            and not continued
            and _has_namesake(checker, file_id, number, match.group(1), code)
        ):
            yield (number, number), f"assigns {match.group(1)} to itself"
        depth = max(0, depth + line.count("(") - line.count(")"))
        continued = line.rstrip().endswith("\\")


def _one_number(code: FileCode) -> _Found:
    for match in _EXTREME.finditer(code.text):
        arguments = _arguments(code.text, match.end()) or []
        # `max(burn + brute)` works as a sum. A difference needs the bound that is missing.
        if (
            len(arguments) == 1
            and _NUMBER.fullmatch(arguments[0].strip())
            and ("-" in arguments[0] or not _SUM.fullmatch(arguments[0]))
        ):
            line = code.line_of(match.start())
            yield (line, line), f"{match.group(1)}() of one number, {' '.join(arguments[0].split())}, is that number"


def _twice(code: FileCode) -> _Found:
    """Cases of a `switch` that an earlier one takes, and list keys a later one overwrites."""
    pairs = [*_cases(code), *_keys(code)]
    branches = _branches(code.text) if pairs else []
    for first, last, problem in pairs:
        one, other = branches[first - 1], branches[last - 1]
        # `#if` and its `#else`: only one of them is compiled.
        if all(other.get(group, branch) == branch for group, branch in one.items()):
            yield (last, first), problem


def _cases(code: FileCode) -> Iterator[tuple[int, int, str]]:
    lines = _lines(code)
    for match in _SWITCH.finditer(code.text):
        close = _matching_paren(code.text, match.end())
        if close is None:
            continue
        seen: dict[str, tuple[int, int, str]] = {}
        for number, values, body in _written_cases(code, lines, code.line_of(close) + 1, len(match.group(1))):
            taken = [seen[value] for value in values if value in seen and seen[value][0] != number]
            for value in values:
                first, count, earlier = seen.setdefault(value, (number, len(values), body))
                # One value set apart from the group it also stands in is meant to be.
                same = "".join(body.split()) == "".join(earlier.split())
                if first != number and not same and (count > 1 or len(taken) == len(values)):
                    yield first, number, f"the case {_readable(value)} never gets here, line {first} takes it"


def _written_cases(code: FileCode, lines: list[str], start: int, outside: int) -> Iterator[tuple[int, list[str], str]]:
    """(line, values, body) of the cases from the line *start* on, down to a line only *outside* deep."""
    depth = None
    case: tuple[int, list[str]] | None = None
    body: list[str] = []
    for number in range(start, len(lines) + 1):
        line = lines[number - 1]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= outside:
            break
        depth = depth or indent
        header = _CASE.match(line) if indent == depth else None
        if case and indent <= depth and (header or line.lstrip().startswith("else")):
            yield *case, "\n".join(body)
            case = None
        if header:
            opening = code.starts[number - 1] + header.end()
            values = [" ".join(value.split()) for value in _arguments(code.text, opening) or []]
            close = _matching_paren(code.text, opening)
            case = number, [value for value in values if value]
            body = [code.text[close + 1 :].partition("\n")[0].strip()] if close else []
        else:
            body.append(line.strip())
    if case:
        yield *case, "\n".join(body)


def _keys(code: FileCode) -> Iterator[tuple[int, int, str]]:
    for match in _LIST.finditer(code.text):
        seen: dict[str, tuple[int, str]] = {}
        position = match.end()
        for argument in _arguments(code.text, match.end()) or []:
            position = max(position, code.text.find(argument[:40], position))
            number = code.line_of(position)
            position += len(argument[:40])
            key = _KEY.match(argument)
            if key is None or _LOST in key.group(1):
                continue
            name = " ".join(key.group(1).split())
            value = " ".join(argument[key.end() :].split())
            first, earlier = seen.get(name, (0, ""))
            # The same value twice loses nothing. The same amount on the next line was to be added.
            more = _AMOUNT.fullmatch(value) and number - first <= 1 and _THING.fullmatch(name)
            if first and not _NOTHING.fullmatch(earlier) and (value != earlier or more):
                yield first, number, f"the list has the key {_readable(name)} twice, only the last value is kept"
            seen[name] = number, value


def _readable(text: str) -> str:
    """*text* with the strings that `code_only` spelled out as they were written."""
    return re.sub(
        r'(\w+) ""', lambda string: '"' + re.sub(r"_([0-9a-f]+)_", lambda char: chr(int(char[1], 16)), string[1]) + '"', text
    )


def _read_of_null(checker: Checker, file_id: int, code: FileCode) -> _Found:
    for match in _BOTH.finditer(code.text):
        name = match.group(1) or match.group(2)
        if name == match.group(3):
            line = code.line_of(match.start())
            yield (line, line), f"reads {name}, which is null there"
    lines = _lines(code)
    for match in _NULL.finditer(code.text):
        name = match.group(2) or match.group(3)
        first = code.line_of(match.start())
        same = match.group(4).strip()
        block = [(first, same)] if same else _block(lines, first, len(match.group(1)))
        read = re.compile(rf"(?<![\w.]){name}\b(?:\s*\.\s*(\w+))?")
        for number, line in block:
            mention = read.search(line)
            if mention is None:
                # A call can fill a var of the object, not one of this proc.
                if _CALL.search(line) and not _is_own(checker, file_id, first, name):
                    break
                continue
            if _REPORT.match(line):
                break
            if _is_shared(checker, file_id, first, name, mention.group(1)):
                continue
            if mention.group(1) and (
                not _CALL.search(line[: mention.start()].partition("(")[2]) or _is_own(checker, file_id, first, name)
            ):
                yield (number, first), f"reads {name}, which is null there after the test in line {first}"
            break


def _block(lines: list[str], header: int, indent: int) -> list[tuple[int, str]]:
    """The numbered lines under the one numbered *header*, which stands *indent* deep."""
    found = []
    for number in range(header + 1, len(lines) + 1):
        line = lines[number - 1]
        if line.strip():
            if len(line) - len(line.lstrip()) <= indent:
                break
            found.append((number, line))
    return found


def _is_own(checker: Checker, file_id: int, line: int, name: str) -> bool:
    """Whether *name* is a parameter or a local var of the proc at *line*."""
    path = checker._proc_at(file_id, line)
    return bool(
        checker.conn.execute(
            "SELECT 1 FROM locals WHERE proc_path = ? AND name = ? UNION SELECT 1 FROM params WHERE proc_path = ? AND name = ?",
            (path, name, path, name),
        ).fetchone()
    )


def _has_namesake(checker: Checker, file_id: int, line: int, name: str, code: FileCode) -> bool:
    """Whether the proc at *line* has another var that was meant, called like *name* or nearly so.

    A parameter hides the var of the object, so `price = price` in `New(price)` keeps nothing.
    `ringtone = ringtone` was to take the `new_ringtone`.
    """
    holder, _, last = name.rpartition(".")
    if _is_own(checker, file_id, line, last):
        return bool(holder) or _is_var_of(checker, file_id, line, last)
    if holder not in ("", "src") and _is_var_of(checker, file_id, line, last):
        return True
    path = checker._proc_at(file_id, line)
    near = [
        row["name"]
        for row in checker.conn.execute(
            "SELECT name FROM locals WHERE proc_path = ? UNION SELECT name FROM params WHERE proc_path = ?", (path, path)
        )
    ]
    if holder:
        near += re.findall(rf"(?<![\w.]){re.escape(holder)}\.(\w+)", "\n".join(_around(code, line)))
    return any(other != last and (last in other or (len(other) > 3 and other in last)) for other in near)


def _around(code: FileCode, line: int) -> list[str]:
    """The lines of the block that the one numbered *line* stands in."""
    lines = _lines(code)
    first = last = line - 1
    while first > 0 and lines[first - 1][:1] in (" ", "\t"):
        first -= 1
    while last + 1 < len(lines) and lines[last + 1][:1] in (" ", "\t"):
        last += 1
    return lines[first : last + 1]


def _is_var_of(checker: Checker, file_id: int, line: int, name: str) -> bool:
    """Whether the object that runs the proc at *line* has a var *name*."""
    member = _split_member(checker._proc_at(file_id, line) or "")
    if member is None or member[0] == "/":
        return False
    return name in _BUILT_IN or any(
        checker.conn.execute(
            "SELECT 1 FROM symbols WHERE path = ? AND +kind = 'var'", (f"{owner}/var/{name}",)
        ).fetchone()
        for owner in store.inheritance_chain(checker.conn, member[0])
        if owner != "/"
    )


def _is_shared(checker: Checker, file_id: int, line: int, name: str, member: str | None) -> bool:
    """Whether *member* of the var *name* is a static one, which can be read without an object."""
    path = checker._proc_at(file_id, line)
    types = checker.conn.execute(
        "SELECT type FROM locals WHERE proc_path = ? AND name = ? UNION SELECT type FROM params WHERE proc_path = ? AND name = ?",
        (path, name, path, name),
    ).fetchall()
    return any(
        _STATIC.match(var["signature"])
        for row in types
        if member and row["type"]
        for owner in store.inheritance_chain(checker.conn, "/" + row["type"].strip("/"))
        for var in checker.conn.execute(
            "SELECT signature FROM symbols WHERE path = ? AND +kind = 'var'", (f"{owner}/var/{member}",)
        )
    )
