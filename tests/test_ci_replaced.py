"""`ci` names procs that never run, because the same file defines them again."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_ci_params import _report
from typer.testing import CliRunner

from oracle.cli import app
from oracle.findings import REPLACED

WALK = "/obj/walk/proc/go()\n\tslow()\n"


def _replaced(tmp_path: Path, old: str, new: str) -> list[tuple[str, int, str]]:
    report = _report(tmp_path, {"walk.dm": old}, {"walk.dm": new})
    return [(item.subject, item.line, item.problem) for item in report.findings if item.kind == REPLACED]


@pytest.mark.parametrize(
    ("second", "lost"),
    [
        ("/obj/walk/go()\n\tfast()\n", True),
        ("/obj/walk/go()\n\t. = ..()\n\tfast()\n", False),
        ("/obj/run/go()\n\tfast()\n", False),
        # The later one does all of it too.
        ("/obj/walk/go()\n\tslow()\n", False),
        ("/obj/walk/go()\n\tif(TRUE)\n\t\tslow()\n\tfast()\n", False),
        ("/obj/walk/go()\n\tsrc.slow()\n\tfast()\n", False),
    ],
)
def test_a_second_definition(tmp_path: Path, second: str, lost: bool):
    found = _replaced(tmp_path, WALK, f"{WALK}\n{second}")
    assert found == ([("/obj/walk/proc/go", 1, "never runs, replaced by line 4")] if lost else [])


def test_other_strings_are_other_code(tmp_path: Path):
    old, new = ('/obj/walk/proc/go()\n\tsay("one")\n', '/obj/walk/go()\n\tsay("two")\n')
    assert _replaced(tmp_path, old, f"{old}\n{new}") == [("/obj/walk/proc/go", 1, "never runs, replaced by line 4")]


@pytest.mark.parametrize("body", ["return", "return TRUE", "SIGNAL_HANDLER\n\treturn ..()", "// Nothing yet."])
def test_a_first_definition_that_does_nothing(tmp_path: Path, body: str):
    first = f"/obj/walk/proc/go()\n\t{body}\n"
    assert _replaced(tmp_path, first, f"{first}\n/obj/walk/go()\n\tfast()\n") == []


@pytest.mark.parametrize(
    ("first", "hides"),
    [
        ("/obj/walk/fast/go()", True),
        ("/obj/walk/fast/go() // Is the target valid?", True),
        ("/obj/walk/fast/go()\n\tstop()", False),
        ("/obj/walk/fast/go() return 1", False),
        ("/obj/walk/fast/proc/go()", False),
    ],
)
def test_an_empty_header_hides_the_parent(tmp_path: Path, first: str, hides: bool):
    """`..()` reaches the empty definition and gets null, so the parent never runs."""
    report = _report(tmp_path, {"walk.dm": ""}, {"walk.dm": f"{WALK}\n{first}\n/obj/walk/fast/go()\n\treturn ..()\n"})
    found = [(item.line, item.problem.partition(",")[0]) for item in report.findings if item.kind == REPLACED]
    assert found == ([(4, "empty")] if hides else [])


def test_branches_of_an_if(tmp_path: Path):
    """Only one of `#if` and `#else` is compiled; a closed `#if` between two definitions changes nothing."""
    second = "/obj/walk/proc/go()\n\tfast()\n"
    assert _replaced(tmp_path, WALK, f"#ifdef A\n{WALK}#else\n{second}#endif\n") == []


def test_a_closed_if_between_them(tmp_path: Path):
    new = f"{WALK}#ifdef A\n#define B\n#endif\n/obj/walk/go()\n\tfast()\n"
    assert _replaced(tmp_path, WALK, new) == [("/obj/walk/proc/go", 1, "never runs, replaced by line 6")]


def test_old_ones_only_count_when_touched(tmp_path: Path):
    text = f"{WALK}\n/obj/walk/go()\n\tfast()\n\n/obj/walk/proc/stop()\n\treturn\n"
    assert _replaced(tmp_path, text, text.replace("return", "return 1")) == []


def test_editing_code_that_never_runs(tmp_path: Path):
    text = f"{WALK}\n/obj/walk/go()\n\tfast()\n"
    assert _replaced(tmp_path, text, text.replace("slow()", "slower()")) == [("/obj/walk/proc/go", 1, "never runs, replaced by line 4")]
    args = ["-r", str(tmp_path), "ci"]
    assert CliRunner().invoke(app, args).exit_code == 0
    gated = CliRunner().invoke(app, [*args, "--fail-on-findings"])
    assert gated.exit_code == 1 and REPLACED in gated.output
