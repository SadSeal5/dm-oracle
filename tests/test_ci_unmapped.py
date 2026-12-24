"""`ci` names the changed code that no indexed symbol covers.

A changed `#define` or global list used to produce the same report as a change
that affects nothing.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle import ci, store
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

SOURCE = """\
#define MAX_HEAT 500
/// A note
GLOBAL_LIST_INIT(phobias, list(
\t"dark",
\t"fire",
))

/obj/item/torch
\tname = "torch"

/obj/item/torch/proc/burn(mob/user)
\tvar/heat = MAX_HEAT
\treturn heat

/proc/after()
\treturn 1

#undef MAX_HEAT
"""


def _repo(tmp_path: Path, old: str, new: str = SOURCE) -> RepoPaths:
    """A git repo whose HEAD holds *old* and whose indexed working tree holds *new*."""

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            cwd=tmp_path, check=True, capture_output=True,
        )

    file = tmp_path / "a.dm"
    git("init", "-q")
    file.write_text(old)
    git("add", "a.dm")
    git("commit", "-qm", "old")
    file.write_text(new)
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths


def _unmapped(paths: RepoPaths, base_rev: str | None = None) -> list[tuple[int, int, str, bool]]:
    diffs = ci.parse_unified_diff(ci.git_diff(paths.root))
    conn = store.connect(paths.db_path)
    try:
        report = ci.analyze_diff(conn, paths.root, diffs, base_rev=base_rev)
    finally:
        conn.close()
    return [(u.start_line, u.end_line, u.context, u.removed) for u in report.unmapped]


LIST = "GLOBAL_LIST_INIT(phobias, list("


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ("HEAT 500", "HEAT 400", [(1, 1, "#define MAX_HEAT 500", False)]),
        ('\t"dark",\n\t"fire",\n', '\t"dim",\n\t"ice",\n', [(4, 5, LIST, False)]),
        # Inside a symbol, a comment, an `#undef` and blank lines.
        ("\treturn heat\n", "\treturn 0\n", []),
        ('name = "torch"', 'name = "lamp"', []),
        ("/// A note\n", "/// Other\n", []),
        ("#undef MAX_HEAT\n", "", []),
        ("\treturn heat\n\n", "\treturn heat\n", []),
    ],
)
def test_changed_code(
    tmp_path: Path, before: str, after: str, expected: list[tuple[int, int, str, bool]]
) -> None:
    assert SOURCE.count(before) == 1
    assert _unmapped(_repo(tmp_path, SOURCE.replace(before, after))) == expected


def test_one_change_across_symbols_and_plain_code(tmp_path: Path) -> None:
    paths = _repo(tmp_path, "")

    assert _unmapped(paths) == [
        (1, 1, "#define MAX_HEAT 500", False), (3, 6, LIST, False),
    ]


GONE = "/proc/gone(x)\n\treturn x\n\n"


@pytest.mark.parametrize(
    ("anchor", "extra", "base_rev", "expected"),
    [
        # A removed declaration, seen only from the hunk, then with the old file.
        ("/proc/after()", GONE, None, [(14, 14, "/proc/gone(x)", True)]),
        ("/proc/after()", GONE, "HEAD", []),
        ("/obj/item/torch\n", "#define COLD 1\n", None, [(7, 7, "#define COLD 1", True)]),
        ("/obj/item/torch\n", "#define COLD 1\n", "HEAD", [(7, 7, "#define COLD 1", True)]),
        # Lines out of a proc's body belong to that proc, also its last ones.
        ("\treturn heat\n", "\theat += 1\n", None, []),
        ("\treturn heat\n", "#ifdef HOT\n\theat += 1\n#endif\n", None, []),
        ("\n/proc/after()", "\tuser.wave()\n", None, []),
        ("/proc/after()", "/* old\nnotes */\n", None, []),
        ("/proc/after()", "<<<<<<< HEAD\n", None, []),
    ],
)
def test_removed_code(
    tmp_path: Path, anchor: str, extra: str, base_rev: str | None,
    expected: list[tuple[int, int, str, bool]],
) -> None:
    assert SOURCE.count(anchor) == 1
    paths = _repo(tmp_path, SOURCE.replace(anchor, extra + anchor))

    assert _unmapped(paths, base_rev) == expected


def test_a_stale_file_is_left_to_the_stale_warning(tmp_path: Path) -> None:
    paths = _repo(tmp_path, SOURCE)
    (tmp_path / "a.dm").write_text("#define NEW 1\n" + SOURCE)

    assert _unmapped(paths) == []


def test_output_and_gate(tmp_path: Path) -> None:
    paths = _repo(tmp_path, SOURCE.replace("HEAT 500", "HEAT 400"))
    runner = CliRunner()
    args = ["--repo", str(paths.root), "--db", str(paths.db_path), "ci"]

    plain = runner.invoke(app, args)
    assert plain.exit_code == 0
    assert "unmapped changes" in plain.output
    assert "#define MAX_HEAT 500" in plain.output

    assert "used by" in plain.output
    assert "/obj/item/torch/proc/burn" in plain.output

    gated = runner.invoke(app, [*args, "--json", "--fail-on-unmapped"])
    assert gated.exit_code == 1
    assert json.loads(gated.stdout)["unmapped"] == [
        {
            "file": "a.dm", "line": 1, "end_line": 1, "context": "#define MAX_HEAT 500", "removed": False,
            "users": ["/obj/item/torch/proc/burn"], "users_total": 1, "users_total_exact": True,
        }
    ]
