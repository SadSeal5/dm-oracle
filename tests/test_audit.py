"""`oracle audit` runs the checks over the whole code, without a diff."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from helpers import ci_report, misfits
from oracle import findings
from oracle.cli import app

CODE = """/obj/proc/heat(obj/source)
	source.warm()

/obj/proc/warm()

/obj/pan/warm()
	heat()

/obj/pan/warm()
	warm(1)
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    # Committed and unchanged: `ci` has nothing to say about it.
    assert ci_report(tmp_path, {"pan.dm": CODE, "lid.dm": "/obj/lid/warm()\n\theat()\n"}, {}).findings == []
    return tmp_path


def _audit(repo: Path, *args: str) -> list[tuple[str, str, int]]:
    result = CliRunner().invoke(app, ["-r", str(repo), "audit", *args, "--json"])
    assert result.exit_code == 0, result.output
    return [(item["kind"], item["file"], item["line"]) for item in json.loads(result.output)]


def test_the_likely_ones_come_first(repo: Path):
    likely = [
        (findings.MISSING, "lid.dm", 2),
        (findings.MISSING, "pan.dm", 7),
        (findings.REPLACED, "pan.dm", 6),
    ]
    assert _audit(repo) == [*likely, (findings.EXTRA, "pan.dm", 10)]
    assert _audit(repo, "--likely") == likely
    assert _audit(repo, "./lid.dm") == likely[:1]


def test_the_text_output(repo: Path):
    output = CliRunner().invoke(app, ["-r", str(repo), "audit"]).output
    assert "lid.dm:2  /obj/proc/heat" in output and "4 finding(s)" in output


def test_many_times_the_same_is_one_finding(tmp_path: Path):
    calls = "".join(f"/obj/lid/proc/use{number}()\n\theat()\n\n" for number in range(findings.REPEATED))
    code = f"/obj/proc/heat(obj/source)\n\tsource.warm()\n\n/obj/proc/cool(obj/source)\n\tsource.warm()\n\n{calls}"
    ci_report(tmp_path, {"lid.dm": f"{code}/obj/lid/proc/rest()\n\tcool()\n"}, {})
    result = CliRunner().invoke(app, ["-r", str(tmp_path), "audit", "--json"])
    assert [(item["line"], len(item["also_at"])) for item in json.loads(result.output)] == [(8, 9), (38, 0)]
    text = CliRunner().invoke(app, ["-r", str(tmp_path), "audit"]).output
    assert "the same at 9 more places: lid.dm:11, " in text and "2 finding(s)" in text


@pytest.mark.parametrize(
    ("registered", "extra"),
    [
        ("RegisterSignal(thing, COMSIG_A, PROC_REF(warm))", False),
        ("RegisterSignals(thing, COMSIG_A,PROC_REF(warm))", False),
        ("RegisterSignal(thing, COMSIG_A, PROC_REF(cool))", True),
        ("RegisterSignal(thing, COMSIG_B, PROC_REF(warm))", True),
    ],
)
def test_a_handler_left_in_unregister_signal(tmp_path: Path, registered: str, extra: bool):
    """Harmless when the file registers that pair. Otherwise the call may have been meant to register."""
    code = (
        "/datum/proc/RegisterSignal(target, signal, proctype, override)\n"
        "/datum/proc/RegisterSignals(target, signal, proctype, override)\n"
        "/datum/proc/UnregisterSignal(target, signal)\n"
        f"/obj/proc/on(thing)\n\t{registered}\n"
        "/obj/proc/off(thing)\n\treturn\n"
    )
    new = code.replace("return", "UnregisterSignal(thing, COMSIG_A, PROC_REF(warm))")
    assert len(misfits(ci_report(tmp_path, {"a.dm": code}, {"a.dm": new}))) == extra


@pytest.mark.parametrize(
    ("line", "extra", "missing"),
    [
        # The name alone is the caller's own proc, which takes nothing.
        ('world << "[warm(1)] [lid.warm(1)]"', 1, 0),
        ('world << "[lid.warm(1)] [warm(1)]"', 1, 0),
        ('world << "[warm()] [lid.warm(1)]"', 0, 0),
        ('world << "[warm()] [lid.warm(1, 2)]"', 1, 0),
        ("warm(lid.warm(1))", 1, 0),
        ("lid.warm(warm(1))", 1, 0),
        ("warm() || lid.warm()", 0, 1),
        ("new /obj/pan/cup(1, 2, 3); new /obj/lid/cup(1, 2, 3)", 1, 0),
        # A callback does not name its callee in front of the arguments: neither is judged.
        ("CALLBACK(src, PROC_REF(warm), 1); CALLBACK(lid, TYPE_PROC_REF(/obj/lid, warm), 1, 2)", 0, 0),
    ],
)
def test_two_procs_of_one_name_on_a_line(tmp_path: Path, line: str, extra: int, missing: int):
    code = f"""/obj/lid/proc/warm(obj/source)
	source.name = "warm"

/obj/pan/proc/warm()

/obj/pan/cup/New(loc, size)

/obj/lid/cup/New(loc, size, color)

/obj/pan/proc/cook(obj/lid/lid)
	{line}
"""
    ci_report(tmp_path, {"pan.dm": code}, {})
    kinds = [kind for kind, _file, at in _audit(tmp_path) if at == 11]
    assert (kinds.count(findings.EXTRA), kinds.count(findings.MISSING)) == (extra, missing)


VERBS = """#define VERB_FOR(owner, name, args...) \\
/datum/verb_info##owner/##name \\
{ \\
	path = ##owner/verb/##name; \\
}; \\
##owner/verb/##name(##args) \\
{ \\
	__body_##name(arglist(args)); \\
}; \\
##owner/proc/__body_##name(##args)

/datum/sprint/proc/release()

/datum/action/proc/Remove(mob/owner)

VERB_FOR(/mob, release, key as text)
	world << key

/mob/proc/press(datum/unknown)
	{line}
"""


@pytest.mark.parametrize(
    ("line", "extra"),
    [
        # The verb of the macro takes the key, and the proc of that name on another type does not matter.
        ("release(1)", 0),
        ("src.release(1)", 0),
        ("CALLBACK(src, TYPE_VERB_REF(/mob, release), 1)", 0),
        ("CALLBACK(src, /mob/verb/release, 1)", 0),
        # The list of verbs every object has.
        ("verbs.Remove(1, 2, 3)", 0),
        ("unknown.images.Remove(1, 2)", 0),
        ("var/datum/action/action\n\taction.Remove(1, 2)", 1),
        ("var/datum/sprint/sprint\n\tsprint.release(1)", 1),
    ],
)
def test_calls_that_only_share_a_name(tmp_path: Path, line: str, extra: int):
    ci_report(tmp_path, {"verbs.dm": VERBS.replace("{line}", line)}, {})
    assert [kind for kind, _file, _line in _audit(tmp_path)] == [findings.EXTRA] * extra


@pytest.mark.parametrize(
    ("other", "likely"),
    [
        # Nothing names it, or only a comment does.
        ("", 0),
        ("// heat() was called here\n", 0),
        ("/obj/pan/proc/cook()\n\theat(1)\n", 1),
        ('/obj/pan/proc/cook()\n\tcall(src, "heat")(1)\n', 1),
        ("/obj/pan/verb/cook()\n\tset src in view()\n\tverbs += /obj/pan/proc/heat\n", 1),
    ],
)
def test_code_that_nothing_calls(tmp_path: Path, other: str, likely: int):
    code = f"/obj/pan/proc/heat(word)\n\tif(!src && src.name)\n\t\treturn min(1 - word)\n\n{other}"
    ci_report(tmp_path, {"pan.dm": code}, {})
    assert findings.SLIP in [kind for kind, *_ in _audit(tmp_path)]
    assert len({line for _kind, _file, line in _audit(tmp_path, "--likely") if line < 5}) >= likely
    assert likely or _audit(tmp_path, "--likely") == []


def test_files_that_nothing_includes(tmp_path: Path):
    files = {f"{name}.dm": f"/obj/{name}/proc/heat(word)\n\treturn min(1 - word)\n" for name in ("pan", "lid", "cup", "pot")}
    use = "/obj/proc/use(obj/pan/pan)\n\tpan.heat(1)\n"
    ci_report(tmp_path, {**files, "use.dm": use}, {})
    everything = {"pan.dm", "lid.dm", "cup.dm", "pot.dm"}
    assert {file for _kind, file, _line in _audit(tmp_path, "--likely")} == everything
    (tmp_path / "maps").mkdir()
    (tmp_path / "game.dme").write_text('#include "Pan.dm"\n#include "maps\\\\start.dme"\n// #include "cup.dm"\n')
    (tmp_path / "maps" / "start.dme").write_text('#include "../lid.dm"\n')
    assert {file for _kind, file, _line in _audit(tmp_path, "--likely")} == {"pan.dm", "lid.dm"}
    assert {file for _kind, file, _line in _audit(tmp_path)} == everything
