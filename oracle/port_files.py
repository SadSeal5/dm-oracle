"""Files a ported symbol names that the target does not have.

The compiler stops at a missing ``'icons/obj/laser.dmi'``. It says nothing about a
path in a normal string, or about a tgui window: ``new(user, src, "Laser")`` opens
``Laser.tsx`` in the browser, and a target without that file shows an empty window.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

INTERFACES = "tgui/packages/tgui/interfaces"
# What `getRoutedComponent` in tgui's routes file looks for.
_INTERFACE_ENDINGS = (".tsx", ".jsx", ".js", "/index.tsx", "/index.jsx", "/index.js")

# Comments are matched first, so that a quote in one does not open a string.
_LITERAL = re.compile(r"//[^\n]*|/\*.*?\*/|\"((?:\\.|[^\"\\\n])*)\"|'([^'\n]*)'", re.S)
_FILE_PATH = re.compile(r"(?!/)(?!.*\.\.)[^\[\]\\<>:*?|]{1,200}\.\w+")
# A window is named where it is opened, or in a var the base type opens it with:
# `tgui_id` of computer programs, `ui_name` of antagonists.
_OPENS_WINDOW = re.compile(r"\bdatum/tgui\b|\bSStgui\b")
_WINDOW_VAR = re.compile(r"\b(?:ui_name|\w*(?:tgui|interface)\w*)\s*=\s*\"(\w+)\"")
_WORD = re.compile(r"\w+")


@dataclass(frozen=True)
class MissingFile:
    path: str
    # Where the target has it instead, empty when nowhere: a file with the same
    # content, or else the only one with the same name.
    here: str = ""
    identical: bool = False


@dataclass(frozen=True)
class Window:
    """A tgui window the ported code opens and the target has no equal file for."""

    name: str
    # In the source repository. A window split over several files is a folder.
    file: str
    # The target has a window of that name with other content.
    differs: bool


def _strings(code: str) -> Iterator[str]:
    for match in _LITERAL.finditer(code):
        text = match.group(1) if match.group(1) is not None else match.group(2)
        if text:
            yield text


def missing_files(source_root: Path, target_root: Path, codes: Iterable[str]) -> list[MissingFile]:
    """Files named in *codes*, the raw source text, that only the source has.

    A string is a path when the source has a file there. A top folder the target
    does not have at all is left out: that is a partial checkout, or a folder the
    target replaced as a whole.
    """
    paths = dict.fromkeys(
        text
        for code in codes
        for text in _strings(code)
        if _FILE_PATH.fullmatch(text)
        and "/" in text
        and (target_root / text.partition("/")[0]).is_dir()
        and not (target_root / text).is_file()
        and (source_root / text).is_file()
    )
    folders: dict[str, dict[Path, int]] = {}
    out: list[MissingFile] = []
    for path in paths:
        folder = path.partition("/")[0]
        if folder not in folders:
            folders[folder] = _sizes(target_root / folder)
        here, identical = _counterpart(source_root / path, folders[folder])
        out.append(MissingFile(path, here.relative_to(target_root).as_posix() if here else "", identical))
    return out


def _counterpart(file: Path, candidates: dict[Path, int]) -> tuple[Path | None, bool]:
    """The file that took the place of *file*, and whether its content is the same.

    Files get another name or a better encoding when a folder is sorted, but
    rarely both. A name that several files have says nothing.
    """
    content = _content(file)
    same_name = [candidate for candidate in candidates if candidate.name == file.name]
    same_size = [candidate for candidate, size in candidates.items() if size == len(content)]
    for candidate in sorted(same_size, key=lambda other: (other.name != file.name, other.as_posix())):
        if content and _content(candidate) == content:
            return candidate, True
    return (same_name[0] if len(same_name) == 1 else None), False


def _sizes(folder: Path) -> dict[Path, int]:
    sizes: dict[Path, int] = {}
    for directory, _folders, names in os.walk(folder):
        for name in names:
            file = Path(directory, name)
            try:
                sizes[file] = file.stat().st_size
            except OSError:
                continue
    return sizes


def _content(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def windows(source_root: Path, target_root: Path, codes: Iterable[str]) -> list[Window]:
    """The tgui windows *codes* open that have to be copied over or compared."""
    if not (target_root / INTERFACES).is_dir():
        return []
    names: dict[str, None] = {}
    for code in codes:
        found = _strings(code) if _OPENS_WINDOW.search(code) else _WINDOW_VAR.findall(code)
        names.update(dict.fromkeys(name for name in found if _WORD.fullmatch(name)))
    out: list[Window] = []
    for name in names:
        file = _interface(source_root, name)
        if file is None:
            continue
        here = _interface(target_root, name)
        if here is None or _tree(source_root / file) != _tree(target_root / here):
            out.append(Window(name, file, differs=here is not None))
    return out


def _interface(root: Path, name: str) -> str | None:
    for ending in _INTERFACE_ENDINGS:
        if (root / INTERFACES / f"{name}{ending}").is_file():
            return f"{INTERFACES}/{name}{ending if '/' not in ending else ''}"
    return None


def _tree(path: Path) -> dict[str, bytes]:
    """The content of a file, or of every file in a folder, with unix line breaks."""
    files = [path] if path.is_file() else sorted(file for file in path.rglob("*") if file.is_file())
    return {
        file.relative_to(path).as_posix() if file != path else "": _content(file).replace(b"\r\n", b"\n")
        for file in files
    }
