"""One flat list of the mistakes a `ci` report names, for `oracle audit` and the PR check."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from .ci import CIReport
from .misplaced import CHECKED

OLD_PARAMETERS = "still fits the old parameters"
MISSING = "leaves out an argument"
MISPLACED = "closes a parenthesis in the wrong place"
MISORDERED = "gives an argument to the wrong parameter"
EXTRA = "passes an argument its callee does not take (often harmless)"
REMOVED = "calls something the PR removes"
REPLACED = "is defined again in the same file"
MISREAD = "has its parameters in another order than its parent"
SLIP = "cannot do what the line says"

# From here on, the same finding is about one habit of the code and not about as many mistakes.
REPEATED = 10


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


def findings_of(report: CIReport) -> list[Finding]:
    """What a `ci` report says is wrong, without the parts that only describe impact."""
    found = []
    for changed in report.parameters:
        for place in [*changed.calls, *changed.overrides]:
            found.append(Finding(OLD_PARAMETERS, place.file, place.line, changed.path, "; ".join(place.problems)))
    for misfit in report.misfits:
        call = misfit.call
        if misfit.callee in CHECKED:
            kind = MISPLACED
        elif any(problem.startswith("leaves out") for problem in call.problems):
            kind = MISSING
        else:
            kind = MISORDERED if any(problem.startswith("argument") for problem in call.problems) else EXTRA
        found.append(Finding(kind, call.file, call.line, misfit.callee, "; ".join(call.problems)))
    for symbol in report.removed:
        for edge in symbol.callers:
            if edge.callee_path:
                # An override is gone, and the call reaches the parent proc now. That works.
                continue
            file = edge.caller_file or symbol.file
            found.append(Finding(REMOVED, file, edge.line, symbol.path, f"called as {edge.callee_raw}"))
    for item in report.replaced:
        found.append(Finding(REPLACED, item.file, item.line, item.path, item.problem))
    found += [Finding(MISREAD, item.file, item.line, item.path, item.problem) for item in report.misread]
    found += [Finding(SLIP, item.file, item.line, item.path, item.problem) for item in report.slips]
    order = [MISSING, MISPLACED, MISORDERED, OLD_PARAMETERS, REMOVED, REPLACED, MISREAD, SLIP, EXTRA]
    return sorted(set(found), key=lambda item: (order.index(item.kind), item.file, item.line, item.subject))


def grouped(found: list[Finding]) -> list[tuple[Finding, list[Finding]]]:
    """Each finding with the others that say the same about the same proc, when there are many.

    47 types can override `ui_interact()` in the same other order, and 500 calls can leave out
    one argument. To judge one of them is to judge them all.
    """
    alike: dict[tuple[str, str, str], list[Finding]] = {}
    for item in found:
        # An override is named after its own type. What it has in common with the others is the name.
        subject = item.subject.rsplit("/", 1)[-1] if item.kind == MISREAD else item.subject
        alike.setdefault((item.kind, subject, item.problem), []).append(item)
    first = {items[0]: items[1:] for items in alike.values() if len(items) >= REPEATED}
    rest = {item for items in first.values() for item in items}
    return [(item, first.get(item, [])) for item in found if item not in rest]
