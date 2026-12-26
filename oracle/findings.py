"""What a check reports: one `Finding` for each mistake, whatever kind it is."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Iterable

OLD_PARAMETERS = "still fits the old parameters"
MISSING = "leaves out an argument"
MISPLACED = "closes a parenthesis in the wrong place"
MISORDERED = "gives an argument to the wrong parameter"
EXTRA = "passes an argument its callee does not take (often harmless)"
REMOVED = "calls something the PR removes"
REPLACED = "is defined again in the same file"
MISREAD = "has its parameters in another order than its parent"
SLIP = "cannot do what the line says"

# The order they are listed in.
KINDS = (MISSING, MISPLACED, MISORDERED, OLD_PARAMETERS, REMOVED, REPLACED, MISREAD, SLIP, EXTRA)
# Old code that a change left behind.
LEFT_BEHIND = (OLD_PARAMETERS, REMOVED)

# From here on, the same finding is about one habit of the code and not about as many mistakes.
REPEATED = 10


@dataclass(frozen=True)
class Finding:
    kind: str
    file: str
    line: int
    # What the mistake is about: the proc that is called, overridden or defined twice.
    subject: str
    problem: str
    # The proc that holds the line.
    proc: str | None = field(default=None, compare=False)
    # The other side, when it takes two: right by itself, the line does not fit this proc.
    against: str | None = field(default=None, compare=False)

    @property
    def key(self) -> str:
        """The same for the same mistake after an unrelated push moved its line."""
        problem = re.sub(r":\d+|\bline \d+", "", self.problem)
        text = "\0".join((self.kind, self.file, self.subject, problem))
        return hashlib.sha256(text.encode()).hexdigest()[:12]

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "file": self.file,
            "line": self.line,
            "proc": self.proc,
            "subject": self.subject,
            "problem": self.problem,
        }


def in_order(found: Iterable[Finding]) -> list[Finding]:
    """Each finding once, the kinds that are most often a real mistake first."""
    return sorted(dict.fromkeys(found), key=lambda item: (KINDS.index(item.kind), item.file, item.line, item.subject))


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
