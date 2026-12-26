"""`ci` names the calls and overrides that still fit a proc's old parameters."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle import ci, store
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.findings import EXTRA, MISORDERED, MISPLACED, MISSING, OLD_PARAMETERS
from oracle.indexer import run_index

HELPERS = """\
#define PROC_REF(X) (nameof(.proc/##X))
#define CALLBACK new /datum/callback
#define AddComponent(arguments...) _AddComponent(list(##arguments))
#define AddElement(arguments...) _AddElement(list(##arguments))
"""


def _report(root: Path, old: dict[str, str], new: dict[str, str], base_rev: str | None = "HEAD") -> ci.CIReport:
    """The report for changing the files in *old* to those in *new*."""

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=root, check=True, capture_output=True,
        )

    for name, text in {"helpers.dm": HELPERS, **old}.items():
        (root / name).write_text(text)
    (root / ".gitignore").write_text(".oracle\n")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "old")
    for name, text in new.items():
        (root / name).write_text(text)
    paths = RepoPaths.discover(root)
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        return ci.analyze_diff(conn, root, ci.parse_unified_diff(ci.git_diff(root)), base_rev=base_rev)
    finally:
        conn.close()


def _left(report: ci.CIReport, overrides: bool) -> list[tuple[str | None, int, tuple[str, ...]]]:
    return [
        (item.proc, item.line, tuple(item.problem.split("; ")))
        for item in report.findings
        if item.kind == OLD_PARAMETERS and (" reads " in f" {item.problem}") == overrides
    ]


def _calls(report: ci.CIReport) -> list[tuple[str | None, int, tuple[str, ...]]]:
    return _left(report, overrides=False)


def _overrides(report: ci.CIReport) -> list[tuple[str | None, tuple[str, ...]]]:
    return [(proc, problems) for proc, _line, problems in _left(report, overrides=True)]


GUN = "/obj/gun/proc/fire({})\n\treturn\n"


@pytest.mark.parametrize("base_rev", ["HEAD", None])
@pytest.mark.parametrize(
    ("before", "after", "call", "problems"),
    [
        # A parameter in the middle: the second argument lands in it.
        ("target, user", "target, power, user", "fire(1, 2)", ("argument 2 is power, was user",)),
        ("target, user", "user, target", "fire(1, 2)", ("argument 1 is user, was target", "argument 2 is target, was user")),
        ("target, user", "target", "fire(1, 2)", ("takes 1 arguments, the call passes 2",)),
        ("target, user", "target, shooter", "fire(1, user = 2)", ("no parameter user",)),
        ("a, b, c", "a, c", "fire(1, , 3)", ("takes 2 arguments, the call passes 3",)),
        # These calls still mean what they meant.
        ("target, user", "target, user, power", "fire(1, 2)", None),
        ("target, user", "target, power, user", "fire(1)", None),
        ("target, user", "target, power, user", "fire(1, user = 2)", None),
        ("target, user", "goal, user", "fire(1, 2)", None),
        ("target, user", "target, power, user", "fire(arglist(args))", None),
        ("target, user", "target, ...", "fire(1, 2)", None),
        ("target, user", "target, power, user", 'fire("a, b")', None),
    ],
)
def test_calls(tmp_path: Path, before: str, after: str, call: str, problems, base_rev: str | None):
    caller = f"/obj/gun/proc/pull()\n\t{call}\n"
    report = _report(
        tmp_path, {"gun.dm": GUN.format(before), "use.dm": caller}, {"gun.dm": GUN.format(after)}, base_rev
    )
    assert _calls(report) == ([("/obj/gun/proc/pull", 2, problems)] if problems else [])


def test_only_calls_the_diff_left_alone(tmp_path: Path):
    """A call the diff changed was written with the new parameters in view."""
    use = "/obj/gun/proc/pull()\n\tfire(1, 2)\n\n/obj/gun/proc/push()\n\tfire(\n\t\t3,\n\t\t4,\n\t)\n\tfire(5, 6)\n"
    fixed = use.replace("fire(1, 2)", "fire(1, 9, 2)").replace("\t\t4,\n", "\t\t9,\n\t\t4,\n")
    report = _report(
        tmp_path,
        {"gun.dm": GUN.format("target, user"), "use.dm": use},
        {"gun.dm": GUN.format("target, power, user"), "use.dm": fixed},
    )
    assert _calls(report) == [("/obj/gun/proc/push", 10, ("argument 2 is power, was user",))]


def test_deleting_the_next_line_does_not_touch_a_call(tmp_path: Path):
    use = "/obj/gun/proc/pull()\n\tfire(1, 2)\n\tsleep(1)\n\treturn 1\n"
    report = _report(
        tmp_path,
        {"gun.dm": GUN.format("target, user"), "use.dm": use},
        {"gun.dm": GUN.format("target, power, user"), "use.dm": use.replace("\tsleep(1)\n", "")},
    )
    assert _calls(report) == [("/obj/gun/proc/pull", 2, ("argument 2 is power, was user",))]


def test_callback_arguments_follow_the_reference(tmp_path: Path):
    use = "/obj/gun/proc/pull()\n\tvar/x = CALLBACK(src, PROC_REF(fire), 1, 2)\n\treturn x\n"
    report = _report(
        tmp_path,
        {"gun.dm": GUN.format("target, user"), "use.dm": use},
        {"gun.dm": GUN.format("target, power, user")},
    )
    assert _calls(report) == [("/obj/gun/proc/pull", 2, ("argument 2 is power, was user",))]


def test_other_calls_keep_the_arguments_behind_a_reference(tmp_path: Path):
    use = "/obj/gun/proc/pull()\n\tsort_by(list(), PROC_REF(fire), 1, 2)\n\n/proc/sort_by(items, cmp, a, b)\n\treturn\n"
    report = _report(
        tmp_path,
        {"gun.dm": GUN.format("target, user"), "use.dm": use},
        {"gun.dm": GUN.format("target, power, user")},
    )
    assert report.findings == []


def test_new_reaches_the_constructor_of_a_parent_type(tmp_path: Path):
    """`/datum/shot/fast` has no `New` of its own; `/datum/shot/slow` has."""
    types = "/datum/shot/New({})\n\treturn\n"
    more = "/datum/shot/fast\n\tvar/a\n\n/datum/shot/slow/New(target, user)\n\treturn\n"
    use = "/proc/make()\n\tnew /datum/shot/fast(1, 2)\n\tnew /datum/shot/slow(1, 2)\n"
    report = _report(
        tmp_path,
        {"shot.dm": types.format("target, user"), "more.dm": more, "use.dm": use},
        {"shot.dm": types.format("target, power, user")},
    )
    assert _calls(report) == [("/proc/make", 2, ("argument 2 is power, was user",))]


@pytest.mark.parametrize(
    ("header", "before", "after", "call"),
    [
        ("/datum/component/hat/Initialize({})", "size, color", "color, size", "AddComponent(/datum/component/hat, 1)"),
        ("/datum/element/hat/Attach({})", "target, size, color", "target, color, size", "AddElement(/datum/element/hat, 1)"),
    ],
)
def test_component_and_element_calls(tmp_path: Path, header: str, before: str, after: str, call: str):
    text = header + "\n\treturn\n"
    use = f"/obj/proc/wear()\n\t{call}\n\tsrc.{call.replace('hat', 'shoe')}\n"
    report = _report(
        tmp_path, {"hat.dm": text.format(before), "use.dm": use}, {"hat.dm": text.format(after)}
    )
    number = 1 if "component" in header else 2
    assert _calls(report) == [("/obj/proc/wear", 2, (f"argument {number} is color, was size",))]


def test_overrides_that_kept_the_old_parameters(tmp_path: Path):
    old = {
        "gun.dm": GUN.format("target, user, silent"),
        "more.dm": (
            "/obj/gun/laser/fire(target, user)\n\treturn\n\n"
            "/obj/gun/laser/big/fire(target, user)\n\treturn\n\n"
            "/obj/gun/toy/fire(target)\n\treturn\n\n"
            "/obj/gun/quiet/fire(target, power, user, silent)\n\treturn\n"
        ),
    }
    report = _report(tmp_path, old, {"gun.dm": GUN.format("target, power, user")})
    # `big` overrides `laser`, which did not change.
    assert _overrides(report) == [
        ("/obj/gun/laser/proc/fire", ("argument 2 is power, the override reads user",)),
        ("/obj/gun/quiet/proc/fire", ("reads silent, which is no longer passed",)),
    ]


def test_an_override_that_never_matched_is_not_news(tmp_path: Path):
    report = _report(
        tmp_path,
        {"gun.dm": GUN.format("target, user"), "more.dm": "/obj/gun/odd/fire(user, target)\n\treturn\n"},
        {"gun.dm": GUN.format("target, user, power")},
    )
    assert report.findings == []


def test_an_override_changed_on_its_own(tmp_path: Path):
    """The base did not change, so the calls to it pass the old order to the override."""
    text = "/obj/gun/laser/fire({})\n\treturn\n"
    report = _report(
        tmp_path,
        {"gun.dm": GUN.format("target, user"), "laser.dm": text.format("target, user")},
        {"laser.dm": text.format("user, target")},
    )
    assert [(item.subject, item.proc) for item in report.findings] == [
        ("/obj/gun/laser/proc/fire", "/obj/gun/laser/proc/fire")
    ]


def test_json(tmp_path: Path):
    use = "/obj/gun/proc/pull()\n\tfire(1, 2)\n"
    report = _report(
        tmp_path,
        {"gun.dm": GUN.format("target, user"), "use.dm": use},
        {"gun.dm": GUN.format("target, power, user")},
    )
    assert report.to_dict()["findings"] == [
        {
            "kind": OLD_PARAMETERS,
            "file": "use.dm",
            "line": 2,
            "proc": "/obj/gun/proc/pull",
            "subject": "/obj/gun/proc/fire",
            "problem": "argument 2 is power, was user",
        }
    ]


def test_an_override_corrected_to_its_parent(tmp_path: Path):
    """The call passes more than the old override took, so it was written for the parent."""
    text = "/obj/gun/rifle/fire({})\n\treturn\n\n/obj/gun/rifle/proc/pull()\n\tfire(1, 2)\n"
    report = _report(
        tmp_path,
        {"gun.dm": GUN.format("target, user"), "rifle.dm": text.format("user")},
        {"rifle.dm": text.format("target, user")},
    )
    assert report.findings == []


def test_gate(tmp_path: Path):
    old = {"gun.dm": GUN.format("target, user"), "use.dm": "/obj/gun/proc/pull()\n\tfire(1, 2)\n"}
    _report(tmp_path, old, {"gun.dm": GUN.format("target, power, user")})
    args = ["-r", str(tmp_path), "ci"]
    assert CliRunner().invoke(app, args).exit_code == 0
    gated = CliRunner().invoke(app, [*args, "--fail-on-findings"])
    assert gated.exit_code == 1
    assert OLD_PARAMETERS in gated.output


def _misfits(report: ci.CIReport) -> list[tuple[str, str | None, int, tuple[str, ...]]]:
    """The calls whose arguments do not fit, by line."""
    found = [item for item in report.findings if item.kind in (EXTRA, MISSING, MISPLACED, MISORDERED)]
    return [
        (item.subject, item.proc, item.line, tuple(item.problem.split("; ")))
        for item in sorted(found, key=lambda item: item.line)
    ]


@pytest.mark.parametrize(
    ("header", "call", "problems"),
    [
        ("fire(target, user)", "fire(1, 2, 3)", ("takes 2 arguments, the call passes 3",)),
        ("fire(target, user)", "fire(1, shooter = 2)", ("no parameter shooter",)),
        ("fire()", "fire(null)", ("takes 0 arguments, the call passes 1",)),
        ("fire(target)", "var/x = CALLBACK(src, PROC_REF(fire), 1, 2)", ("takes 1 arguments, the call passes 2",)),
        ("fire(target, user)", "fire(1, user = 2)", None),
        ("fire(target, user)", "fire(1, 2,)", None),
        ("fire(target, ...)", "fire(1, 2, 3)", None),
        ("fire(target)", "fire(arglist(args))", None),
    ],
)
def test_a_new_call_that_does_not_fit(tmp_path: Path, header: str, call: str, problems):
    use = "/obj/gun/proc/pull()\n\treturn\n"
    report = _report(
        tmp_path,
        {"gun.dm": f"/obj/gun/proc/{header}\n\treturn\n", "use.dm": use},
        {"use.dm": use.replace("return", call)},
    )
    assert _misfits(report) == ([("/obj/gun/proc/fire", "/obj/gun/proc/pull", 2, problems)] if problems else [])


def test_old_calls_are_not_the_diffs_fault(tmp_path: Path):
    use = "/obj/gun/proc/pull()\n\tfire(1, 2, 3)\n\treturn\n"
    report = _report(
        tmp_path,
        {"gun.dm": GUN.format("target"), "use.dm": use},
        {"use.dm": use.replace("return", "return 1")},
    )
    assert _misfits(report) == []


def test_what_the_callee_can_take(tmp_path: Path):
    """Overrides, `args` in a body and the parent's longer list all count."""
    procs = (
        "/obj/proc/wide(a)\n\treturn\n\n/obj/gun/wide(a, b)\n\treturn\n\n"
        "/obj/proc/loose(a)\n\treturn length(args)\n\n"
        "/obj/proc/handed(a, b)\n\treturn\n\n/obj/gun/handed(a)\n\treturn ..()\n\n"
    )
    use = "/obj/gun/laser/proc/use(obj/thing)\n\treturn\n"
    calls = "thing.wide(1, 2)\n\tthing.wide(1, 2, 3)\n\tthing.loose(1, 2)\n\thanded(1, 2)\n\thanded(1, 2, 3)"
    report = _report(tmp_path, {"procs.dm": procs, "use.dm": use}, {"use.dm": use.replace("return", calls)})
    assert [(callee, line) for callee, _, line, _ in _misfits(report)] == [
        ("/obj/proc/wide", 3), ("/obj/gun/proc/handed", 6)
    ]


def test_constructors_and_components(tmp_path: Path):
    types = (
        "/datum/shot/New(target, user)\n\treturn\n\n"
        "/datum/component/hat/Initialize(size)\n\treturn\n\n"
        "/datum/component/coat/Initialize(size)\n\treturn\n\n"
        "/datum/component/coat/InheritComponent(datum/component/coat/other, original, size, color)\n\treturn\n"
    )
    use = "/obj/proc/wear()\n\treturn\n"
    calls = (
        "new /datum/shot(1, 2)\n\tnew /datum/shot(1, 2, 3)\n\tAddComponent(/datum/component/hat, 1)\n"
        "\tAddComponent(/datum/component/hat, 1, 2)\n\tAddComponent(/datum/component/coat, 1, color = 2)"
    )
    report = _report(tmp_path, {"types.dm": types, "use.dm": use}, {"use.dm": use.replace("return", calls)})
    assert [(callee, line) for callee, _, line, _ in _misfits(report)] == [
        ("/datum/shot", 3), ("/datum/component/hat/proc/Initialize", 5)
    ]
    assert report.to_dict()["findings"][0] == {
        "kind": EXTRA,
        "file": "use.dm",
        "line": 3,
        "proc": "/obj/proc/wear",
        "subject": "/datum/shot",
        "problem": "takes 2 arguments, the call passes 3",
    }
