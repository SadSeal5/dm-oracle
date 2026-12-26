"""The checks: each one finds one kind of mistake that the DM compiler accepts.

A check is a module with a function `find(codebase)` that yields a `Finding` for each
mistake in the lines the change touched. To add one, write the module, give its
kind a place in `KINDS` in `findings.py`, and list it here. `ci`, `audit`, `check`, the
GitHub Action and the MCP server then have it.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

from ..codebase import Codebase
from ..findings import EXTRA, Finding, in_order
from . import extra, misordered, misplaced, missing, old_parameters, replaced, slips

CHECKS = (missing, misplaced, misordered, old_parameters, replaced, slips, extra)


def find_all(codebase: Codebase) -> list[Finding]:
    """What every check finds in the lines the change touched, or because of them."""
    found = [item for check in CHECKS for item in check.find(codebase)]
    # A delay inside the callback is also one argument too many for it: say it once.
    timers = {(item.file, item.line) for item in found if item.subject == misplaced.TIMER}
    return in_order(item for item in found if item.kind != EXTRA or (item.file, item.line) not in timers)


def audit(conn: sqlite3.Connection, root: Path, prefix: str = "") -> list[Finding]:
    """What the checks find in every indexed file under *prefix*, without a change to compare."""
    files = [row["path"] for row in conn.execute("SELECT path FROM files ORDER BY path")]
    return find_all(Codebase(conn, root, touched={path: [(1, sys.maxsize)] for path in files if path.startswith(prefix)}))
