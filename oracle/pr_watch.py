"""Check the open pull requests of a game repository and keep the result in one issue.

`python -m oracle.pr_watch --game OWNER/REPO --reports OWNER/REPO` is what the
scheduled workflow in `.github/workflows/game-prs.yml` runs. It needs nothing in
the game repository: it reads the pull requests from outside, and writes only to
an issue in the reports repository.

The issue body holds the current result of every open pull request, and in a
hidden comment what was checked and found. A run with nothing new to check ends
before it downloads the game. New findings are also posted as a comment, because
GitHub sends no notification for an edited body.

Code from a pull request is parsed, never run, but its text is still untrusted:
everything taken from it goes into the issue as code spans.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from . import ci, store
from .config import RepoPaths
from .indexer import run_index
from .misplaced import CHECKED

TITLE = "Open game PRs: mistakes the compiler does not show"
BOT = "github-actions[bot]"
# Findings shown for one pull request, and remembered so they are not announced twice.
SHOWN, REMEMBERED = 20, 300
# GitHub refuses a body of more than 65,536 characters.
BODY_LIMIT = 60_000

_STATE = re.compile(r"<!-- dm-oracle-state: (.*) -->")
_SHA = re.compile(r"[0-9a-f]{40}")

OLD_PARAMETERS = "still fits the old parameters"
MISSING = "leaves out an argument"
MISPLACED = "closes a parenthesis in the wrong place"
EXTRA = "passes an argument its callee does not take (often harmless)"
REMOVED = "calls something the PR removes"
REPLACED = "is defined again in the same file"


@dataclass(frozen=True)
class Finding:
    kind: str
    file: str
    line: int
    subject: str
    problem: str

    @property
    def key(self) -> str:
        """The same for the same mistake after an unrelated push moved its line."""
        problem = re.sub(r":\d+|\bline \d+", "", self.problem)
        text = "\0".join((self.kind, self.file, self.subject, problem))
        return hashlib.sha256(text.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    url: str
    head: str
    base: str
    head_repo: str


@dataclass
class Result:
    pull: PullRequest
    findings: list[Finding] = field(default_factory=list)
    error: str = ""


def findings_of(report: ci.CIReport) -> list[Finding]:
    """What a `ci` report says is wrong, without the parts that only describe impact."""
    found = []
    for changed in report.parameters:
        for place in [*changed.calls, *changed.overrides]:
            found.append(Finding(OLD_PARAMETERS, place.file, place.line, changed.path, "; ".join(place.problems)))
    for misfit in report.misfits:
        call = misfit.call
        if misfit.callee in CHECKED:
            kind = MISPLACED
        else:
            kind = MISSING if any(problem.startswith("leaves out") for problem in call.problems) else EXTRA
        found.append(Finding(kind, call.file, call.line, misfit.callee, "; ".join(call.problems)))
    for symbol in report.removed:
        for edge in symbol.callers:
            file = edge.caller_file or symbol.file
            found.append(Finding(REMOVED, file, edge.line, symbol.path, f"called as {edge.callee_raw}"))
    for item in report.replaced:
        found.append(Finding(REPLACED, item.file, item.line, item.path, item.problem))
    order = [MISSING, MISPLACED, OLD_PARAMETERS, REMOVED, REPLACED, EXTRA]
    return sorted(set(found), key=lambda item: (order.index(item.kind), item.file, item.line, item.subject))


def code(text: str) -> str:
    """*text* as a code span: no mentions, links or markup, whatever it contains."""
    return "`" + " ".join(text.replace("`", "'").split()) + "`"


def _lines(pull: PullRequest, findings: Iterable[Finding], limit: int) -> list[str]:
    findings = list(findings)
    out = []
    for item in findings[:limit]:
        where = code(f"{item.file}:{item.line}")
        url = f"https://github.com/{pull.head_repo}/blob/{pull.head}/{quote(item.file)}#L{item.line}"
        out.append(f"- [{where}]({url}) {item.kind}: {code(item.subject)}, {code(item.problem)}")
    if len(findings) > limit:
        out.append(f"- and {len(findings) - limit:,} more")
    return out


def _name(pull: PullRequest) -> str:
    return f"[#{pull.number}]({pull.url}) {code(pull.title)}"


def render(results: list[Result], version: str, shown: int = SHOWN) -> str:
    """The issue body: one section per pull request, and the state for the next run."""
    out = [
        "dm-oracle checks every open pull request of the game for mistakes that compile without an error. "
        "This text is rewritten on each run; a comment is added only when something new is found. "
        "Close the issue to stop the comments.",
        "",
    ]
    if not results:
        out.append("No open pull requests.")
    for result in sorted(results, key=lambda item: -item.pull.number):
        out += [f"### {_name(result.pull)}", ""]
        if result.error:
            out.append(f"Could not be checked: {code(result.error[:300])}")
        elif not result.findings:
            out.append(f"Nothing found in {code(result.pull.head[:9])}.")
        else:
            out += _lines(result.pull, result.findings, shown)
        out.append("")
    body = "\n".join(out)
    text = f"{body}\n<!-- dm-oracle-state: {_dump_state(results, version)} -->\n"
    return text if len(text) <= BODY_LIMIT or not shown else render(results, version, shown // 2)


def _dump_state(results: list[Result], version: str) -> str:
    pulls = {
        str(result.pull.number): {
            "head": result.pull.head,
            "keys": sorted({item.key for item in result.findings})[:REMEMBERED],
        }
        for result in results
    }
    # An escaped `>` cannot end the comment early.
    return json.dumps({"version": version, "pulls": pulls}, separators=(",", ":")).replace(">", "\\u003e")


def read_state(body: str) -> dict:
    match = _STATE.search(body or "")
    try:
        state = json.loads(match.group(1)) if match else {}
    except json.JSONDecodeError:
        state = {}
    return state if isinstance(state.get("pulls"), dict) else {"version": None, "pulls": {}}


def is_current(state: dict, pulls: list[PullRequest], version: str) -> bool:
    heads = {number: item["head"] for number, item in state["pulls"].items()}
    return state["version"] == version and heads == {str(pull.number): pull.head for pull in pulls}


def announce(results: list[Result], state: dict) -> str:
    """A comment with the findings no earlier run has reported, or an empty text."""
    out = []
    for result in results:
        known = set(state["pulls"].get(str(result.pull.number), {}).get("keys", ()))
        new = [item for item in result.findings if item.key not in known]
        if new:
            out += [f"New in {_name(result.pull)}:", "", *_lines(result.pull, new, SHOWN), ""]
    return "\n".join(out)[:BODY_LIMIT]


def _run(*command: str, stdin: str | None = None) -> str:
    result = subprocess.run(command, input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode:
        raise RuntimeError(f"{' '.join(command[:4])}: {result.stderr.strip()[-500:]}")
    return result.stdout


def _api(path: str, method: str = "GET", **body: object):
    command = ["gh", "api", "-X", method, path]
    if not body:
        return json.loads(_run(*command))
    return json.loads(_run(*command, "--input", "-", stdin=json.dumps(body)))


def _pages(path: str) -> Iterable[dict]:
    page = 1
    while items := _api(f"{path}&per_page=100&page={page}"):
        yield from items
        page += 1


def open_pulls(game: str) -> list[PullRequest]:
    return [
        PullRequest(
            number=item["number"],
            title=item["title"],
            url=item["html_url"],
            head=item["head"]["sha"],
            base=item["base"]["sha"],
            # A deleted fork: the commits stay reachable from the game repository.
            head_repo=(item["head"]["repo"] or {}).get("full_name") or game,
        )
        for item in _pages(f"repos/{game}/pulls?state=open")
    ]


def find_issue(reports: str) -> dict | None:
    """The issue an earlier run wrote. Only the bot's own count, since anyone can open one with this title."""
    for item in _pages(f"repos/{reports}/issues?state=all&creator={quote(BOT)}"):
        if "pull_request" not in item and _STATE.search(item["body"] or ""):
            return item
    return None


def _git(root: Path, *args: str) -> str:
    return _run("git", "-C", str(root), *args)


def clone(game: str, root: Path) -> None:
    """An empty clone that downloads only `.dm` files, and only the commits it is asked for."""
    _run("git", "init", "-q", str(root))
    _git(root, "remote", "add", "origin", f"https://github.com/{game}.git")
    for key, value in (
        ("remote.origin.promisor", "true"),
        ("remote.origin.partialclonefilter", "blob:none"),
        ("core.symlinks", "false"),
        ("core.sparseCheckout", "true"),
        ("core.sparseCheckoutCone", "false"),
    ):
        _git(root, "config", key, value)
    (root / ".git/info").mkdir(exist_ok=True)
    (root / ".git/info/sparse-checkout").write_text("*.dm\n", encoding="utf-8")


def check(pull: PullRequest, base: str, paths: RepoPaths) -> Result:
    """Fetch, index and check one pull request against *base*, the commit it branched from."""
    for sha in (pull.head, base):
        if not _SHA.fullmatch(sha):
            raise ValueError(f"not a commit: {sha!r}")
    _git(paths.root, "fetch", "-q", "--depth=1", "--filter=blob:none", "origin", base, pull.head)
    _git(paths.root, "checkout", "-q", "--force", "--detach", pull.head)
    result = Result(pull)
    try:
        run_index(paths, quiet=True)
        conn = store.connect(paths.db_path)
        try:
            diffs = ci.parse_unified_diff(ci.git_diff(paths.root, base=base))
            result.findings = findings_of(ci.analyze_diff(conn, paths.root, diffs, base_rev=base, depth=0))
        finally:
            conn.close()
    except Exception as exc:  # One odd pull request must not hide the results of the others.
        result.error = f"{type(exc).__name__}: {exc}"
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oracle.pr_watch", description=__doc__.split("\n")[0])
    parser.add_argument("--game", required=True, help="Repository whose open pull requests are checked (OWNER/REPO).")
    parser.add_argument("--reports", help="Repository that holds the issue (OWNER/REPO). Without it, only print.")
    parser.add_argument("--version", default="", help="What the checks are; a new value checks everything again.")
    args = parser.parse_args(argv)

    pulls = open_pulls(args.game)
    issue = find_issue(args.reports) if args.reports else None
    state = read_state(issue["body"] if issue else "")
    if issue and is_current(state, pulls, args.version):
        print(f"{len(pulls)} open pull request(s), nothing new")
        return 0

    results = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        paths = RepoPaths(root=Path(folder) / "game", db_path=Path(folder) / "oracle.db")
        clone(args.game, paths.root)
        for pull in pulls:
            base = _api(f"repos/{args.game}/compare/{pull.base}...{pull.head}?per_page=1")["merge_base_commit"]["sha"]
            results.append(check(pull, base, paths))
            print(f"#{pull.number}: {results[-1].error or f'{len(results[-1].findings)} finding(s)'}", flush=True)

    body = render(results, args.version)
    if not args.reports:
        print(body)
    elif issue is None:
        _api(f"repos/{args.reports}/issues", "POST", title=TITLE, body=body)
    else:
        comment = announce(results, state)
        # The comment goes first: if it fails, the next run finds the same things new.
        if comment and issue["state"] == "open":
            _api(f"repos/{args.reports}/issues/{issue['number']}/comments", "POST", body=comment)
        _api(f"repos/{args.reports}/issues/{issue['number']}", "PATCH", body=body)
    return 1 if any(result.error for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
