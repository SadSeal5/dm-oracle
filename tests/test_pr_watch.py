"""The scheduled check of a game's pull requests: a real clone, and a stand-in for the GitHub API."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from oracle import findings, pr_watch
from oracle.pr_watch import Finding, PullRequest, Result

GAME, REPORTS = "station/game", "station/reports"
OLD = "/obj/proc/heat(amount)\n\treturn amount\n\n/obj/proc/cook()\n\theat(5)\n"
# Copied without changing the type, so the first one is lost.
TWICE = "/obj/pan/cook()\n\tburn()\n\n/obj/pan/cook()\n\theat(9)\n"


def _git(root: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    return subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True, text=True).stdout


def _commit(root: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (root / name).write_text(text)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "x")
    return _git(root, "rev-parse", "HEAD").strip()


class GitHub:
    """The few API calls the watcher makes, with one game repository on disk."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        _git(root, "init", "-q")
        _git(root, "config", "uploadpack.allowFilter", "true")
        _git(root, "config", "uploadpack.allowAnySHA1InWant", "true")
        self.base = _commit(root, {"a.dm": OLD, "icon.dmi": "not needed"})
        self.pulls: dict[int, str] = {}
        self.issues: list[dict] = []
        self.comments: list[str] = []

    def push(self, number: int, files: dict[str, str]) -> None:
        self.pulls[number] = _commit(self.root, files)

    def __call__(self, path: str, method: str = "GET", **body):
        if path.startswith(f"repos/{GAME}/compare/"):
            return {"merge_base_commit": {"sha": self.base}}
        if path.startswith(f"repos/{GAME}/pulls"):
            return self._page(path, [self._pull(number, head) for number, head in self.pulls.items()])
        if method == "POST" and path == f"repos/{REPORTS}/issues":
            self.issues.append({"number": 1, "state": "open", **body})
        elif method == "POST":
            self.comments.append(body["body"])
        elif method == "PATCH":
            self.issues[0].update(body)
        else:
            return self._page(path, self.issues)

    @staticmethod
    def _page(path: str, items: list) -> list:
        return items if path.endswith("&page=1") else []

    def _pull(self, number: int, head: str) -> dict:
        return {
            "number": number,
            "title": "Better pans, thanks @someone",
            "html_url": f"https://github.com/{GAME}/pull/{number}",
            "head": {"sha": head, "repo": None},
            "base": {"sha": self.base},
        }


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitHub:
    hub = GitHub(tmp_path / "game")
    monkeypatch.setattr(pr_watch, "_api", hub)
    for name, value in (
        ("GIT_ALLOW_PROTOCOL", "file"),
        ("GIT_CONFIG_COUNT", "1"),
        ("GIT_CONFIG_KEY_0", f"url.file://{hub.root}.insteadOf"),
        ("GIT_CONFIG_VALUE_0", f"https://github.com/{GAME}.git"),
    ):
        monkeypatch.setenv(name, value)
    return hub


def _watch(version: str = "1") -> int:
    return pr_watch.main(["--game", GAME, "--reports", REPORTS, "--version", version])


def test_one_issue_follows_the_pull_request(github: GitHub, capsys: pytest.CaptureFixture[str]):
    github.push(7, {"b.dm": "/obj/pan/cook()\n\theat(9)\n"})
    assert _watch() == 0
    assert "Nothing found" in github.issues[0]["body"]

    # A mistake arrives: the body has it, and a comment tells it once.
    github.push(7, {"b.dm": TWICE})
    assert _watch() == 0
    assert len(github.issues) == len(github.comments) == 1
    for text in (github.issues[0]["body"], github.comments[0]):
        assert f"blob/{github.pulls[7]}/b.dm#L1) is defined again in the same file: `/obj/pan/proc/cook`" in text

    # The same mistake three lines lower is not news.
    github.push(7, {"b.dm": f"/obj/pan\n\tname = \"pan\"\n\n{TWICE}"})
    assert _watch() == 0
    assert "b.dm#L4" in github.issues[0]["body"] and len(github.comments) == 1

    # Nothing changed: the game is not even downloaded.
    capsys.readouterr()
    assert _watch() == 0
    assert "nothing new" in capsys.readouterr().out
    # New checks look at everything again.
    assert _watch(version="2") == 0
    assert "#7: 1 finding(s)" in capsys.readouterr().out

    github.pulls.clear()
    assert _watch() == 0
    assert "No open pull requests." in github.issues[0]["body"]


def test_a_closed_issue_gets_no_comments(github: GitHub):
    assert _watch() == 0
    github.issues[0]["state"] = "closed"
    github.push(8, {"b.dm": TWICE})
    assert _watch() == 0
    assert "b.dm#L1" in github.issues[0]["body"] and github.comments == []


def test_each_kind_of_finding(github: GitHub):
    # `heat` gets a new first parameter that it needs, and `cook` is renamed.
    changed = OLD.replace("heat(amount)\n", "heat(source, amount)\n\tsource.warm()\n").replace("cook", "boil")
    extra = "/obj/proc/fry()\n\theat(src, 1, 2)\n\theat()\n\tcook()\n"
    github.push(9, {"a.dm": changed, "b.dm": extra})
    assert _watch() == 0
    body = github.issues[0]["body"]
    found = [line.split("](")[0][3:] + line.split(")", 1)[1].split(":")[0] for line in body.splitlines() if "- [" in line]
    assert found == [
        f"`b.dm:3` {findings.MISSING}",
        f"`a.dm:6` {findings.OLD_PARAMETERS}",
        f"`b.dm:4` {findings.REMOVED}",
        f"`b.dm:2` {findings.EXTRA}",
    ]


def test_one_failure_does_not_hide_the_others(github: GitHub, monkeypatch: pytest.MonkeyPatch):
    github.push(7, {"b.dm": TWICE})
    github.push(8, {"c.dm": "/obj/lid\n"})
    analyze, calls = pr_watch.ci.find_mistakes, []

    def once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("bad `file`")
        return analyze(*args, **kwargs)

    monkeypatch.setattr(pr_watch.ci, "find_mistakes", once)
    assert _watch() == 1
    body = github.issues[0]["body"]
    assert "Could not be checked: `RuntimeError: bad 'file'`" in body and "b.dm#L1" in body


def test_text_of_a_pull_request_is_not_markup():
    title = "`@someone` --> <img src=x>\n# big"
    pull = PullRequest(1, title, "https://github.com/x/y/pull/1", "a" * 40, "b" * 40, "x/y")
    finding = Finding(findings.EXTRA, "a) @b --> `c.dm", 1, "/obj", "x")
    body = pr_watch.render([Result(pull, [finding])], "v -->")
    assert "`'@someone' --> <img src=x> # big`" in body and "a%29%20%40b" in body
    assert pr_watch.read_state(body)["version"] == "v -->"


def test_a_long_report_fits_an_issue():
    many = [Finding(findings.EXTRA, f"{n}{'x' * 900}.dm", n, "/obj", "x") for n in range(400)]
    pulls = [PullRequest(n, "t", "u", "a" * 40, "b" * 40, "x/y") for n in range(5)]
    body = pr_watch.render([Result(pull, many) for pull in pulls], "v")
    assert len(body) <= pr_watch.BODY_LIMIT and "more" in body and len(pr_watch.read_state(body)["pulls"]) == 5


@pytest.mark.parametrize("body", ["", "text", "<!-- dm-oracle-state: {broken -->", "<!-- dm-oracle-state: {} -->"])
def test_an_unreadable_state_is_an_empty_one(body: str):
    assert pr_watch.read_state(body)["pulls"] == {}
