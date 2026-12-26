"""`ci` names lines that compile and cannot do what they say."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_ci_params import _report
from typer.testing import CliRunner

from oracle import findings
from oracle.cli import app
from oracle.dm_text import code_only

CODE = "/obj/var/word\n/obj/var/obj/link\n/obj/var/old_link\n/obj/var/amount\n/obj/proc/go(word, obj/other, number, new_amount)\n"


def _slips(tmp_path: Path, body: str) -> list[tuple[int, str]]:
    old = f"{CODE}\treturn\n"
    text = CODE + "".join(f"\t{line}\n" for line in body.split("\n"))
    report = _report(tmp_path, {"a.dm": old}, {"a.dm": text})
    assert [item.kind for item in findings.findings_of(report)] == [findings.SLIP] * len(report.slips)
    assert all(item.path == "/obj/proc/go" for item in report.slips)
    # Counted from the first line of the body.
    return [(item.line - 5, item.problem) for item in report.slips]


@pytest.mark.parametrize(
    ("body", "found"),
    [
        ("word = word", [(1, "assigns word to itself")]),
        ("amount = amount", [(1, "assigns amount to itself")]),
        # No parameter, local or var of the holder that could have been meant.
        ("dir = dir", []),
        ("other.dir = other.dir", [(1, "assigns other.dir to itself")]),
        # No var of the object has that name, so nothing else was meant.
        ("number = number", []),
        ("var/local = 1\n\tlocal = local", []),
        ("other.link = other.link // same", [(1, "assigns other.link to itself")]),
        # Puts the object in its place again.
        ("loc = loc", []),
        ("other.loc = other.loc", []),
        ("src.word = word", []),
        ("word = other.word", []),
        ("word += word", []),
        ("word = word + 1", []),
        # Named arguments pass the var on.
        ("go(\n\tword = word,\n\tnumber = number\n)", []),
        ("return list(\n\tword = word\n)", []),
    ],
)
def test_a_var_assigned_to_itself(tmp_path: Path, body: str, found: list):
    assert _slips(tmp_path, body) == found


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("number = min(rand(1, 5))", "min() of one number, rand(1, 5), is that number"),
        ("number = 2 * max(1 - number)", "max() of one number, 1 - number, is that number"),
        # Works as a sum.
        ("number = max(number + 1)", None),
        ("number = min(2 * number)", None),
        ("number = min(1 - number, 0)", None),
        # A list has many numbers.
        ("number = min(other.values)", None),
        ("number = max(word)", None),
        ("new /obj/max(number - 1)", None),
        ("number = other.max(number - 1)", None),
        ("number = max(-1)", None),
    ],
)
def test_the_smallest_of_one_number(tmp_path: Path, line: str, problem: str | None):
    assert _slips(tmp_path, line) == ([(1, problem)] if problem else [])


@pytest.mark.parametrize(
    ("body", "found"),
    [
        ("switch(word)\n\tif(1, 3)\n\t\tgo()\n\tif(2, 1)\n\t\tgo(1)", [(4, "the case 1 never gets here, line 2 takes it")]),
        ("switch(word)\n\tif(1 to 5)\n\t\tgo()\n\n\tif(1 to 5)\n\t\tgo(1)", [(5, "the case 1 to 5 never gets here, line 2 takes it")]),
        ('switch(word)\n\tif("a, b")\n\t\tgo()\n\tif("a, b") go(1)', [(4, 'the case "a, b" never gets here, line 2 takes it')]),
        ('switch(word)\n\tif(1)\n\t\tgo("a b")\n\tif(1)\n\t\tgo("ab")', [(4, "the case 1 never gets here, line 2 takes it")]),
        ("switch(word)\n\tif(1) go(1, 2)\n\tif(1)\n\t\tgo(\n\t\t\t1,\n\t\t\t2)", []),
        # The same code twice, and one value on its own before the group it is also in.
        ("switch(word)\n\tif(1)\n\t\tgo()\n\tif(1)\n\t\tgo()\n\telse\n\t\treturn", []),
        ("switch(word)\n\tif(1)\n\t\tgo()\n\tif(2, 1)\n\t\tgo(1)", []),
        ('switch(word)\n\tif("a")\n\t\tgo()\n\tif("b")\n\t\tgo()\n\telse\n\t\tgo()', []),
        ("switch(word)\n\tif(1)\n\t\tif(2)\n\t\t\tgo()\n\tif(2)\n\t\tif(2)\n\t\t\tgo()", []),
        ("switch(word)\n\tif(1)\n\t\tgo()\nswitch(word)\n\tif(1)\n\t\tgo()", []),
        ("switch(word)\n#ifdef A\n\tif(1)\n\t\tgo()\n#else\n\tif(1)\n\t\treturn\n#endif", []),
    ],
)
def test_a_case_written_twice(tmp_path: Path, body: str, found: list):
    # The line in the text is one of the file.
    assert _slips(tmp_path, body) == [(line, text.replace("line 2", "line 7")) for line, text in found]


@pytest.mark.parametrize(
    ("body", "found"),
    [
        ('return list("a" = 1, "b" = 2, "a" = 3)', [(1, 'the list has the key "a" twice, only the last value is kept')]),
        ("return list(\n\t/obj/a = 1,\n\t/obj/b = 2,\n\t/obj/a = 3,\n)", [(4, "the list has the key /obj/a twice, only the last value is kept")]),
        # One amount after the other was to be added up. The same value elsewhere changes nothing.
        ("return list(\n\t/obj/a = 1,\n\t/obj/a = 1,\n)", [(3, "the list has the key /obj/a twice, only the last value is kept")]),
        ("return list(\n\t/obj/a = 1,\n\t/obj/b = 2,\n\t/obj/a = 1,\n)", []),
        ("return list(\n\t/obj/a = KEPT,\n\t/obj/a = KEPT,\n)", []),
        ("return list(\n\t'a.ogg' = 1,\n\t'a.ogg' = 1,\n)", [(3, 'the list has the key "a.ogg" twice, only the last value is kept')]),
        # Not a thing to have two of, and a first value that says nothing.
        ("return list(\n\tSKILL = 1,\n\tSKILL = 1,\n)", []),
        ("return list(\n\tSKILL = null,\n\tSKILL = 1,\n)", []),
        # Letters of a file that is not UTF-8.
        ('return list("\ufffd" = 1, "\ufffd" = 2)', []),
        ('return list("a[word]" = 1, "b[word]" = 2)', []),
        # Values, and keys of two lists.
        ("return list(/obj/a, /obj/a)", []),
        ("return list(/obj/a{layer = 1}, /obj/a{layer = 1})", []),
        ('return list(list("a" = 1), list("a" = 1))', []),
        ("return list(rand(1, 5) = 1, rand(1, 5) = 1)", []),
        ("return list(\n#ifdef A\n\t/obj/a = 1,\n#else\n\t/obj/a = 2,\n#endif\n)", []),
    ],
)
def test_a_key_written_twice(tmp_path: Path, body: str, found: list):
    assert _slips(tmp_path, body) == found


@pytest.mark.parametrize(
    ("body", "line"),
    [
        ("if(!link && !link.word)\n\treturn", 1),
        ("if(isnull(link) && link.word)\n\treturn", 1),
        ("if(!link)\n\tlink.go()", 2),
        ('if(isnull(other))\n\tword = 1\n\tgo("no [other.word]")', 3),
        ("if(!other)\n\tgo()\n\tother.go()", 3),
        ("if(!other) other.go()", 1),
        ("if(link && link.word)\n\treturn", None),
        ("if(!isnull(link) && link.word)\n\treturn", None),
        ("if(!link || link.word)\n\treturn", None),
        ("if(!link && other.word)\n\treturn", None),
        ("if(!link)\n\tlink = new\n\tlink.go()", None),
        ("if(!link)\n\treturn\nlink.go()", None),
        ("if(!link)\n\tgo(link)\n\tlink.go()", None),
        ("if(!link)\n\tlink?.go()", None),
        ('if(!link)\n\tCRASH("no link for [link.word]")', None),
        # `go()` can fill a var of the object.
        ("if(!link)\n\tgo()\n\tlink.go()", None),
        ("if(!link)\n\tif(go())\n\t\tlink.go()", None),
    ],
)
def test_a_read_of_what_was_just_found_null(tmp_path: Path, body: str, line: int | None):
    found = _slips(tmp_path, body)
    assert [item[0] for item in found] == ([line] if line else [])
    assert all("which is null there" in item[1] for item in found)


def test_a_static_var_needs_no_object(tmp_path: Path):
    body = "\tif(!lamp)\n\t\treturn lamp.{}\n"
    old = "/obj/lamp/var/static/list/all = list()\n/obj/lamp/var/power\n/obj/proc/go(obj/lamp/lamp)\n\treturn\n"
    for number, (member, count) in enumerate({"all": 0, "power": 1}.items()):
        folder = tmp_path / str(number)
        folder.mkdir()
        report = _report(folder, {"a.dm": old}, {"a.dm": old.replace("\treturn\n", body.format(member))})
        assert len(report.slips) == count


def test_only_touched_lines_and_the_gate(tmp_path: Path):
    old = f"{CODE}\tword = word\n\tnumber = 1\n"
    assert _report(tmp_path, {"a.dm": old}, {"a.dm": old.replace("= 1", "= 2")}).slips == []
    (tmp_path / "a.dm").write_text(old.replace("number = 1", "amount = amount"))
    runner = CliRunner()
    assert runner.invoke(app, ["-r", str(tmp_path), "index"]).exit_code == 0
    args = ["-r", str(tmp_path), "ci", "--base", "HEAD"]
    assert runner.invoke(app, args).exit_code == 0
    gated = runner.invoke(app, [*args, "--fail-on-slips"])
    assert gated.exit_code == 1 and "assigns amount to itself" in gated.output


def test_strings_that_are_kept_stay_apart():
    text = 'a("x, \\"y") + a("x, \\"z") // "b"'
    words = code_only(text, keep_strings=True)
    first, second = words.split("+")
    assert first.strip() != second.strip() and "b" not in words
    assert "," not in words and words.count('"') == 4
