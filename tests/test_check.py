"""`oracle check`, the command behind the GitHub Action: its two modes and what GitHub gets to see."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle import check, findings, github
from oracle.check import Checked
from oracle.cli import app
from oracle.findings import Finding

STOVE = """/obj/proc/heat(obj/source)
	source.warm()

/obj/proc/warm()

/obj/proc/cook()
	heat(src)

/obj/lid/cook()
	heat()
"""
# A new proc that calls itself wrongly has no part of the old code in it.
ALONE = """/obj/pan/proc/fry(obj/source)
	source.warm()

/obj/pan/proc/stir()
	fry()

/obj/pan/proc/turn_over(side)
	side = min(1 - side)
	stir(1)
"""


def _git(root: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    return subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True, text=True).stdout


def _commit(root: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (root / name).write_text(text)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "x")
    return _git(root, "rev-parse", "HEAD").strip()


@pytest.fixture
def game(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _commit(tmp_path, {"stove.dm": STOVE, ".gitignore": ".oracle\n"})
    return tmp_path


def _check(root: Path, *args: str, code: int = 0) -> dict:
    result = CliRunner().invoke(app, ["-r", str(root), "check", "--json", *args])
    assert result.exit_code == code, result.output
    return json.loads(result.output)


def _places(rows: list[dict]) -> list[tuple[str, str, int]]:
    return [(row["kind"], row["file"], row["line"]) for row in rows]


def test_only_where_the_change_meets_the_old_code(game: Path):
    (game / "stove.dm").write_text(STOVE)
    (game / "pan.dm").write_text(ALONE + "\n/obj/pan/proc/use()\n\theat()\n\theat(src, 1)\n")
    found = _check(game)
    assert _places(found["change"]) == [(findings.MISSING, "pan.dm", 12)]
    assert _places(found["harmless"]) == [(findings.EXTRA, "pan.dm", 13)]
    # `fry()` without its argument and `min(1 - side)`. `stir(1)` is harmless, and
    # the mistake that was there before is not of this change.
    assert found["inside_new_code"] == 2 and found["old"] == []


def test_all_lists_the_change_first_and_then_the_old_code(game: Path):
    (game / "pan.dm").write_text(ALONE)
    found = _check(game, "--mode", "all")
    assert _places(found["change"]) == [(findings.MISSING, "pan.dm", 5), (findings.SLIP, "pan.dm", 8)]
    assert _places(found["old"]) == [(findings.MISSING, "stove.dm", 10)]
    assert found["inside_new_code"] == 0


@pytest.mark.parametrize("mode", check.MODES)
def test_an_old_call_left_behind_is_named_once(game: Path, mode: str):
    """The old code did not change, but what it calls did."""
    old = STOVE.replace("\theat()", "\theat(src)") + "\n/obj/proc/boil()\n\n/obj/lid/warm()\n\tboil()\n"
    base = _commit(game, {"stove.dm": old})
    new = old.replace("heat(obj/source)", "heat(mob/user, obj/source)").replace("/boil", "/simmer")
    _commit(game, {"stove.dm": new})
    found = _check(game, "--mode", mode, "--base", base)
    assert _places(found["change"]) == [
        (findings.OLD_PARAMETERS, "stove.dm", 7),
        (findings.OLD_PARAMETERS, "stove.dm", 10),
        (findings.REMOVED, "stove.dm", 15),
    ]
    assert found["old"] == found["harmless"] == []


def test_old_mistakes_in_a_changed_file_are_not_the_change(game: Path):
    """One of each kind, and a new proc between them."""
    old = f"""/obj/proc/slot(rod, user)

/obj/proc/pay(mob/winner, amount)
	winner << amount

/obj/proc/use(rod, user, amount)
	slot(rod, user)
	slot(rod, user, 1)
	pay(amount)
	addtimer(CALLBACK(src, PROC_REF(warm), 5 SECONDS))

/obj/lure/slot(user, rod)
	rod << user

/obj/lure/warm()
	use(src, usr, 5)

/obj/lure/warm()
	return max(1 - 5)
{STOVE}"""
    _commit(game, {"stove.dm": "/obj/tin\n", "all.dm": old})
    before = _check(game, "--mode", "all")
    kinds = {row["kind"] for row in before["old"] + before["old_harmless"]}
    assert kinds == {
        findings.MISSING, findings.MISPLACED, findings.MISORDERED, findings.REPLACED,
        findings.MISREAD, findings.SLIP, findings.EXTRA,
    }  # fmt: skip
    (game / "all.dm").write_text(old.replace("/obj/lure/warm()", "/obj/tin/warm()\n\n/obj/lure/warm()", 1))
    after = _check(game, "--mode", "all")
    assert after["changed_files"] == 1 and after["change"] == after["harmless"] == []
    assert len(after["old"]) == len(before["old"])


def test_a_call_that_reaches_the_parent_of_a_removed_override_works(game: Path):
    _commit(game, {"pan.dm": "/obj/pan/warm()\n\t..()\n\n/obj/pan/cook()\n\twarm()\n"})
    (game / "pan.dm").write_text("/obj/pan/cook()\n\twarm()\n")
    found = _check(game)
    assert found["changed_files"] == 1 and found["change"] == found["harmless"] == []


@pytest.mark.parametrize(
    ("old", "listed"),
    [
        # The new definition takes the place of one that was there.
        ("/obj/pan/cook()\n\theat(src)\n", 1),
        # Both are new, and so is the mistake: a proc was copied and not renamed.
        ("/obj/pan\n", 0),
    ],
)
def test_a_proc_that_replaces_another(game: Path, old: str, listed: int):
    _commit(game, {"pan.dm": old})
    new = "/obj/pan/cook()\n\theat(src)\n\n/obj/pan/cook()\n\twarm()\n"
    (game / "pan.dm").write_text(new)
    found = _check(game)
    assert (len(found["change"]), found["inside_new_code"]) == (listed, 1 - listed)


def test_an_override_in_another_order_than_its_parent(game: Path):
    parent = "/obj/proc/slot(rod, user)\n\n/obj/proc/use(rod, user)\n\tslot(rod, user)\n"
    override = "/obj/lure/slot(user, rod)\n\trod << user\n"
    together = game / "both.dm"
    together.write_text(f"{parent}\n{override}")
    assert _check(game)["inside_new_code"] == 1
    together.unlink()
    _commit(game, {"parent.dm": parent})
    (game / "lure.dm").write_text(override)
    assert _places(_check(game)["change"]) == [(findings.MISREAD, "lure.dm", 1)]


def test_a_proc_that_moved_is_not_new(game: Path):
    """Moved to a new file and called wrongly there: the proc itself is old."""
    first, rest = STOVE.split("\n\n", 1)
    (game / "stove.dm").write_text(rest)
    (game / "heat.dm").write_text(f"{first}\n\n/obj/proc/reheat()\n\theat()\n")
    assert _places(_check(game)["change"]) == [(findings.MISSING, "heat.dm", 5)]


def test_what_the_base_branch_got_since_is_not_the_change(game: Path):
    _git(game, "checkout", "-q", "-b", "work")
    _commit(game, {"pan.dm": "/obj/pan/proc/use()\n\theat()\n"})
    _git(game, "checkout", "-q", "main")
    _commit(game, {"stove.dm": STOVE + "\n/obj/proc/later()\n"})
    _git(game, "checkout", "-q", "work")
    found = _check(game, "--base", "main")
    assert found["changed_files"] == 1 and _places(found["change"]) == [(findings.MISSING, "pan.dm", 2)]


def test_fail_is_for_mistakes_of_the_change_only(game: Path):
    assert _check(game, "--mode", "all", "--fail")["old"]
    (game / "pan.dm").write_text("/obj/pan/proc/use()\n\theat(src, 1)\n")
    assert _check(game, "--fail")["harmless"]
    (game / "pan.dm").write_text("/obj/pan/proc/use()\n\theat()\n")
    assert _check(game, "--fail", code=1)["change"]


def test_without_a_change_nothing_is_indexed(game: Path):
    assert _check(game)["changed_files"] == 0
    assert not (game / ".oracle").exists()


def test_all_works_without_git(tmp_path: Path):
    (tmp_path / "stove.dm").write_text(STOVE)
    assert _places(_check(tmp_path, "--mode", "all")["old"]) == [(findings.MISSING, "stove.dm", 10)]


@pytest.mark.parametrize("args", [("--mode", "some"), ("--base", "nowhere"), ("--base", "--output=x")])
def test_a_wrong_option_is_an_error(game: Path, args: tuple[str, str]):
    assert CliRunner().invoke(app, ["-r", str(game), "check", *args]).exit_code == 2


def test_a_folder_inside_a_repository_is_an_error(game: Path):
    (game / "code").mkdir()
    result = CliRunner().invoke(app, ["-r", str(game / "code"), "check"])
    assert result.exit_code == 2 and "top folder" in result.output


def test_the_text_output(game: Path):
    (game / "pan.dm").write_text(ALONE + "\n/obj/pan/proc/use()\n\theat()\n")
    output = " ".join(CliRunner().invoke(app, ["-r", str(game), "check"]).output.split())
    assert "pan.dm:12 /obj/proc/heat" in output
    assert "1 possible mistake where this change meets the rest of the code 2 more possible mistakes are inside" in output


def test_what_github_gets(game: Path, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory):
    target = tmp_path_factory.mktemp("run") / "summary.md"
    for name, value in (
        ("GITHUB_STEP_SUMMARY", str(target)),
        ("GITHUB_SERVER_URL", "https://github.com"),
        ("GITHUB_REPOSITORY", "station/game"),
        ("GITHUB_SHA", "a" * 40),
    ):
        monkeypatch.setenv(name, value)
    (game / "pan.dm").write_text("/obj/pan/proc/use()\n\theat()\n\theat(src, 1)\n")
    result = CliRunner().invoke(app, ["-r", str(game), "check", "--github"])
    marks = [line.split("::")[1] for line in result.output.splitlines() if line.startswith("::")]
    assert marks == ["warning file=pan.dm,line=2,title=dm-oracle", "notice file=pan.dm,line=3,title=dm-oracle"]
    text = target.read_text()
    assert f"- [`pan.dm:2`](https://github.com/station/game/blob/{'a' * 40}/pan.dm#L2) {findings.MISSING}" in text
    assert "<summary>1 in this change that are often harmless</summary>" in text


def test_text_of_a_pull_request_is_not_a_command_or_markup():
    odd = Finding(findings.MISSING, "a,b:c\n::error::x.dm", 1, "`@someone`", "100%\r\n::stop-commands::x")
    checked = Checked(check.INTERACTION, files=1, change=[(odd, [])])
    (mark,) = github.annotations(checked)
    assert "\n" not in mark and "\r" not in mark and "100%25%0D%0A" in mark
    assert mark.startswith("::warning file=a%2Cb%3Ac%0A%3A%3Aerror%3A%3Ax.dm,line=1,title=dm-oracle::")
    assert "`'@someone'`" in github.summary(checked, "https://github.com/x/y/blob/z")


def test_a_long_summary_fits():
    many = [(Finding(findings.MISSING, f"{n}{'x' * 3000}.dm", n, "/obj", "x"), []) for n in range(400)]
    text = github.summary(Checked(check.ALL, files=1, change=many, old=many), "https://github.com/x/y/blob/z")
    assert len(text.encode()) <= github.SUMMARY_LIMIT and "more" in text
