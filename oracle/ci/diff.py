"""The changed files and lines of a unified diff, and the old text of those files from git."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_DIFF_GIT = re.compile(r"^diff --git a/(.+?) b/(.+)$")


@dataclass
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    # The text of the removed lines.
    removed: list[str] = field(default_factory=list)

    @property
    def new_range(self) -> tuple[int, int]:
        if self.new_count <= 0:
            return self.new_start, self.new_start
        return self.new_start, self.new_start + self.new_count - 1


@dataclass
class FileDiff:
    path: str
    old_path: str | None = None
    hunks: list[Hunk] = field(default_factory=list)
    added: bool = False
    deleted: bool = False
    # (old line number, text) for a deleted file. The index has no rows for it,
    # so this is the only description of what the file used to declare.
    removed_lines: list[tuple[int, str]] = field(default_factory=list)


def _strip_prefix(path: str) -> str:
    path = path.strip().strip('"')
    if path.startswith("a/") or path.startswith("b/"):
        return path[2:]
    return path


def parse_unified_diff(text: str) -> list[FileDiff]:
    """Parse ``git diff`` output into per-file hunks, keeping only ``.dm``.

    For a deleted file the removed lines are kept: they are the old side of the
    diff, and the only way to know which symbols the file used to declare.
    """
    files: list[FileDiff] = []
    current: FileDiff | None = None
    in_hunk = False
    old_line = 0

    for line in text.splitlines():
        match = _DIFF_GIT.match(line)
        if match:
            current = FileDiff(path=match.group(2), old_path=match.group(1))
            files.append(current)
            in_hunk = False
            continue

        # `--- ` and `+++ ` are headers only before the first hunk; inside a
        # hunk they are ordinary removed/added source lines.
        if not in_hunk and line.startswith("--- "):
            if current is None:
                current = FileDiff(path="")
                files.append(current)
            old = line[4:].strip()
            if old == "/dev/null":
                current.added = True
            else:
                current.old_path = _strip_prefix(old)
            continue

        if not in_hunk and line.startswith("+++ "):
            if current is None:
                current = FileDiff(path="")
                files.append(current)
            new = line[4:].strip()
            if new == "/dev/null":
                current.deleted = True
                if current.old_path:
                    current.path = current.old_path
            else:
                current.path = _strip_prefix(new)
            continue

        match = _HUNK.match(line)
        if match and current is not None:
            in_hunk = True
            old_line = int(match.group(1))
            current.hunks.append(
                Hunk(
                    old_start=int(match.group(1)),
                    old_count=int(match.group(2)) if match.group(2) is not None else 1,
                    new_start=int(match.group(3)),
                    new_count=int(match.group(4)) if match.group(4) is not None else 1,
                )
            )
            continue

        if not in_hunk or current is None:
            continue
        if line.startswith("\\"):
            continue  # "\ No newline at end of file"
        if line.startswith("-"):
            current.hunks[-1].removed.append(line[1:])
            if current.deleted:
                current.removed_lines.append((old_line, line[1:]))
            old_line += 1
        elif line.startswith("+"):
            continue
        else:
            old_line += 1  # context line

    return [
        item
        for item in files
        if item.path.endswith(".dm") and (item.hunks or item.deleted)
    ]


def old_text(lines: list[tuple[int, str]]) -> str:
    """Rebuild the old file from removed lines, padding so line numbers match.

    `git diff --unified=0` emits no context lines, so the reconstruction is
    only complete for a whole-file deletion. For anything else use
    :func:`read_old_sources`, which reads the real old file from git.
    """
    if not lines:
        return ""
    first = lines[0][0]
    out: list[str] = [""] * max(0, first - 1)
    expected = first
    for line_number, text in lines:
        while expected < line_number:
            out.append("")
            expected += 1
        out.append(text)
        expected = line_number + 1
    return "\n".join(out)


def _validate_git_ref(ref: str) -> str:
    if not ref or ref.startswith("-") or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ref):
        raise ValueError(f"invalid git ref: {ref!r}")
    return ref


def git_diff(root: Path, base: str | None = "HEAD", staged: bool = False) -> str:
    """Run ``git diff`` in *root* and return unified output."""
    command = [
        "git",
        "-C",
        str(root),
        "diff",
        "--unified=0",
        "--no-color",
        "--no-ext-diff",
        "--find-renames",
    ]
    if staged:
        command.append("--cached")
    if base:
        _validate_git_ref(base)
        command.extend(["--end-of-options", base])
    # The rest is dropped later anyway, and a partial clone would download every changed icon for it.
    command.extend(["--", "*.dm"])
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git diff failed")
    return result.stdout


def git_has_rev(root: Path, rev: str) -> bool:
    """Whether *rev* names a commit in *root*."""
    try:
        _validate_git_ref(rev)
    except ValueError:
        return False
    result = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{rev}^{{commit}}",
        ],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def git_show(root: Path, rev: str, path: str) -> str | None:
    """Return *path* as it was at *rev*, or ``None`` when git cannot produce it.

    A file that did not exist at *rev* (an addition) and a path that is not
    tracked both return ``None``; the caller falls back to the diff text.
    """
    _validate_git_ref(rev)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        raise ValueError(f"invalid git path: {path!r}")
    result = subprocess.run(
        ["git", "-C", str(root), "show", "--end-of-options", f"{rev}:{path}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        return None
    return result.stdout


def read_old_sources(root: Path, diffs: list[FileDiff], rev: str) -> dict[str, str]:
    """Old-side text for every diffed file that still exists at *rev*.

    Keyed by the *new* path, because that is what the rest of the report uses;
    the lookup itself uses ``old_path`` so a file renamed in the same diff is
    read under its old name. Added files are skipped: they have no old side.
    """
    sources: dict[str, str] = {}
    for file_diff in diffs:
        if file_diff.added:
            continue
        # Every hunk is a pure insertion, so nothing can have been removed.
        if file_diff.hunks and all(hunk.old_count == 0 for hunk in file_diff.hunks):
            continue
        path = file_diff.old_path or file_diff.path
        if not path:
            continue
        text = git_show(root, rev, path)
        if text is not None:
            sources[file_diff.path] = text
    return sources
