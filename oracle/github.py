"""Findings as GitHub shows them: Markdown lists, the summary of a run, and marks on the lines of a pull request.

File names and code can come from a stranger's pull request. In Markdown they stand
in code spans, and in a workflow command every character that could end it is escaped.
"""

from __future__ import annotations

from urllib.parse import quote

from .check import Checked
from .findings import Finding

Groups = list[tuple[Finding, list[Finding]]]

# Findings listed under one heading, and the largest summary GitHub takes from one step (1 MiB).
SHOWN, SUMMARY_LIMIT = 500, 1_000_000


def code(text: str) -> str:
    """*text* as a code span: no mentions, links or markup, whatever it contains."""
    return "`" + " ".join(text.replace("`", "'").split()) + "`"


def finding_lines(groups: Groups, source: str, limit: int = SHOWN) -> list[str]:
    """One list item for each finding. *source* is the address of the files, up to their path."""
    out = []
    for item, others in groups[:limit]:
        place = f"[{code(f'{item.file}:{item.line}')}]({source}/{quote(item.file)}#L{item.line})"
        more = f" (and {len(others):,} more places)" if others else ""
        out.append(f"- {place} {item.kind}: {code(item.subject)}, {code(item.problem)}{more}")
    if len(groups) > limit:
        out.append(f"- and {len(groups) - limit:,} more")
    return out


def _folded(title: str, lines: list[str]) -> list[str]:
    return ["<details>", f"<summary>{title}</summary>", "", *lines, "", "</details>", ""] if lines else []


def summary(checked: Checked, source: str, shown: int = SHOWN) -> str:
    """The report of one run in Markdown."""
    out = [f"### dm-oracle: {checked.headline}", ""]
    if checked.change:
        out += [*finding_lines(checked.change, source, shown), ""]
    out += _folded(f"{len(checked.harmless):,} in this change that are often harmless", finding_lines(checked.harmless, source, shown))
    if checked.old:
        out += [f"#### Already in the code: {len(checked.old):,}", "", *finding_lines(checked.old, source, shown), ""]
    out += _folded(f"{len(checked.old_harmless):,} in the old code that are often harmless", finding_lines(checked.old_harmless, source, shown))
    out += [f"{note}\n" for note in checked.notes]
    text = "\n".join(out)
    return text if len(text.encode()) <= SUMMARY_LIMIT or not shown else summary(checked, source, shown // 2)


def _escaped(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def annotations(checked: Checked) -> list[str]:
    """Workflow commands that mark the findings of the change in the pull request.

    GitHub shows only the first few of each level, so the summary has to hold them all.
    """
    out = []
    for level, groups in (("warning", checked.change), ("notice", checked.harmless)):
        for item in (one for first, others in groups for one in (first, *others)):
            file = _escaped(item.file).replace(":", "%3A").replace(",", "%2C")
            message = _escaped(f"{item.file}:{item.line} {item.kind}: {item.subject}, {item.problem}")
            out.append(f"::{level} file={file},line={item.line},title=dm-oracle::{message}")
    return out
