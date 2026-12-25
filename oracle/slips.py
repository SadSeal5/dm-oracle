"""Find lines that compile and cannot do what they were written for.

Each of these needs no guess about the intent of the code: a var assigned to
itself, a `switch` value or a list key written twice, `min()` or `max()` of one
number, and a var read where the code has just found it null.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterator

from .arguments import _arguments
from .replaced import _branches
from .resolve import _matching_paren
from .signatures import Checker, FileCode

_SELF = re.compile(r"\s*(\w+(?:\.\w+)*)\s*=\s*(\w+(?:\.\w+)*)\s*;?\s*")
_SWITCH = re.compile(r"(?m)^([ \t]*)switch[ \t]*(?=\()")
_CASE = re.compile(r"\s*if\s*(?=\()")
_LIST = re.compile(r"(?<![\w./])a?list\s*(?=\()")
# Not `/obj/item{layer = 1}`, a changed type and no key.
_KEY = re.compile(r"\s*([^(){}=<>!]+?)\s*=(?!=)")
_EXTREME = re.compile(r"(?<![\w./])(min|max)\s*(?=\()")
# One number, not a list that could hold several.
_NUMBER = re.compile(r"[^()\[\]\"]*(?<!^)[*/%+-][^()\[\]\"]*|(?:rand|round|floor|ceil|abs|sqrt|length|clamp)\s*\(.*\)", re.S)
_NULL = re.compile(r"(?m)^([ \t]*)(?:else\s+)?if\s*\(\s*(?:!\s*(\w+)|isnull\(\s*(\w+)\s*\))\s*\)(.*)$")
_BOTH = re.compile(r"(?:!\s*(\w+)|(?<![\w!])isnull\(\s*(\w+)\s*\))\s*&&\s*!*\s*(\w+)\s*\.\s*\w")
_CALL = re.compile(r"\w\s*\(")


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
        exact = FileCode((checker.root / file).read_text(encoding="utf-8", errors="replace"), keep_strings=True)
        slips = {
            **dict(_one_number(code)),
            **dict(_assigned_to_itself(code)),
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


def _assigned_to_itself(code: FileCode) -> _Found:
    depth, continued = 0, False
    for number, line in enumerate(_lines(code), 1):
        match = _SELF.fullmatch(line)
        # `dir = dir` in the arguments of a call passes the var on.
        if match and match.group(1) == match.group(2) and depth == 0 and not continued:
            yield (number, number), f"assigns {match.group(1)} to itself"
        depth = max(0, depth + line.count("(") - line.count(")"))
        continued = line.rstrip().endswith("\\")


def _one_number(code: FileCode) -> _Found:
    for match in _EXTREME.finditer(code.text):
        arguments = _arguments(code.text, match.end()) or []
        if len(arguments) == 1 and _NUMBER.fullmatch(arguments[0].strip()):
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
        seen: dict[str, int] = {}
        depth = None
        close = _matching_paren(code.text, match.end())
        for number in range(code.line_of(close) + 1 if close else len(lines) + 1, len(lines) + 1):
            line = lines[number - 1]
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            indent = len(line) - len(line.lstrip())
            if indent <= len(match.group(1)):
                break
            depth = depth or indent
            case = _CASE.match(line) if indent == depth else None
            for value in (_arguments(code.text, code.starts[number - 1] + case.end()) or []) if case else ():
                value = " ".join(value.split())
                first = seen.setdefault(value, number)
                if value and first != number:
                    yield first, number, f"the case {_readable(value)} never gets here, line {first} takes it"


def _keys(code: FileCode) -> Iterator[tuple[int, int, str]]:
    for match in _LIST.finditer(code.text):
        seen: dict[str, int] = {}
        position = match.end()
        for argument in _arguments(code.text, match.end()) or []:
            position = max(position, code.text.find(argument[:40], position))
            key = _KEY.match(argument)
            if key is None:
                continue
            name, number = " ".join(key.group(1).split()), code.line_of(position)
            if name in seen:
                yield seen[name], number, f"the list has the key {_readable(name)} twice, only the last value is kept"
            seen[name] = number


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
        read = re.compile(rf"(?<![\w.]){name}\b(\s*\.\s*\w)?")
        for number, line in block:
            mention = read.search(line)
            if mention is None:
                # A call can fill a var of the object, not one of this proc.
                if _CALL.search(line) and not _is_own(checker, file_id, first, name):
                    break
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
