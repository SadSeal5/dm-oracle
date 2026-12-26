"""The unit tests that reach a changed or affected proc."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from .. import query, store
from .readers import LazyResolver
from .removed import calls_of_removed, escape_like, owner_of
from .report import TestSuggestion


def _test_datum(path: str) -> str:
    """``/datum/unit_test/foo/proc/Run`` (or ``/var/x``) -> ``/datum/unit_test/foo``."""
    for marker in ("/proc/", "/verb/", "/var/"):
        if marker in path:
            return path.split(marker, 1)[0]
    return path


_CREATING_PROCS = ("New", "Initialize")

# A type path as the first argument of a call (`allocate(/obj/item/foo, ...)`,
# `AddComponent(/datum/component/x)`) or after `new`. A path in a later
# argument is usually a check (`istype(thing, /obj/item)`), not a creation.
_CREATED_LITERAL = re.compile(r"(?:\w\(\s*|\bnew\s+)(/[A-Za-z_][\w/]*)")


def _created_targets(seed_paths: set[str]) -> dict[str, str]:
    """Types whose creation runs a changed ``New``/``Initialize``: type -> that proc.

    A changed var default is deliberately not here: nearly every test creates
    a human, so "creates a type whose var changed" would suggest them all.
    The procs that read the var are seeds, and their tests are found by call.
    """
    targets: dict[str, str] = {}
    for path in sorted(seed_paths):
        if "/proc/" not in path:
            continue
        owner, name = path.rsplit("/proc/", 1)
        if name in _CREATING_PROCS and owner:
            targets.setdefault(owner, path)
    return targets


def _tests_creating(
    conn: sqlite3.Connection,
    ancestors,
    targets: dict[str, str],
    escaped_prefix: str,
) -> list[tuple[str, str, str]]:
    """(test proc, created type, changed proc) for test procs that create a subtype of a target."""
    rows = conn.execute(
        """
        SELECT s.path, symbols_fts.body AS body
        FROM symbols s JOIN symbols_fts ON symbols_fts.rowid = s.id
        WHERE s.kind IN ('proc', 'verb') AND s.path LIKE ? ESCAPE '\\'
        """,
        (f"{escaped_prefix}%",),
    ).fetchall()
    found: list[tuple[str, str, str]] = []
    for row in rows:
        for literal in sorted(set(_CREATED_LITERAL.findall(row["body"] or ""))):
            literal = literal.rstrip("/")
            target = next((t for t in ancestors(literal) if t in targets), None)
            if target is not None:
                found.append((row["path"], literal, targets[target]))
                break
    return found


def suggest_tests(
    conn: sqlite3.Connection,
    affected_paths: "set[str] | dict[str, int]",
    changed_files: list[str],
    test_prefix: str = "/datum/unit_test",
    limit: int = 10,
    removed_paths: set[str] | None = None,
    seed_paths: set[str] | None = None,
    resolver: "LazyResolver | None" = None,
    changed_paths: set[str] | None = None,
) -> list[TestSuggestion]:
    """Unit tests that call a changed or affected proc, or mention a changed file.

    Suggestions are reported at the test datum level (``/datum/unit_test/foo``)
    rather than the proc that happens to make the call, because that is the
    unit the test runner knows about.

    *seed_paths* are the changed procs themselves (and, for a var change, the
    procs that read the var; *changed_paths*, when given, tells the two apart
    in the reasons). They are not in the affected list — `expand`
    reports only their callers — so without them a test that calls the
    changed proc directly would be missed. *affected_paths* may map each path
    to its depth. A call written against a base proc can dispatch to a changed
    override, so the base paths are matched too, as `expand` does — except
    when the call's receiver is typed and that type cannot hold the override
    (``baton.attack_self()`` does not reach a bible's ``attack_self``). A
    test proc that is itself a seed (changed, or reading a changed var) is
    suggested directly.

    Tests are ranked by how close the proc they call is to the change: a
    direct call of a changed proc first, then depth 1, 2, …; a call that only
    may dispatch to the target sorts after an exact one at the same depth,
    and a creation after both. File mentions come last.

    *removed_paths* are symbols the diff deleted. Their call edges are already
    unresolved, so they are matched by raw name instead of by resolved path.
    """
    # test datum -> (rank, reason)
    best: dict[str, tuple[tuple[int, int, int], str]] = {}

    def add(path: str, rank: tuple[int, int, int], reason: str) -> None:
        test_path = _test_datum(path)
        current = best.get(test_path)
        if current is None or rank < current[0]:
            best[test_path] = (rank, reason)

    # A seed type is not matched by call: its var change already seeded the
    # procs that read it, and a header-only edit has nothing for a test to run.
    depths: dict[str, int] = {
        path: 0 for path in seed_paths or () if "/proc/" in path or "/verb/" in path
    }
    if isinstance(affected_paths, dict):
        for path, depth in affected_paths.items():
            depths.setdefault(path, depth)
    else:
        for path in affected_paths:
            depths.setdefault(path, 1)

    lazy = resolver or LazyResolver(conn)
    parents = store.parent_map(conn)
    ancestor_cache: dict[str, list[str]] = {}

    def ancestors(type_path: str) -> list[str]:
        """*type_path* and its ancestors, nearest first."""
        if type_path not in ancestor_cache:
            ancestor_cache[type_path] = store.walk_ancestors(type_path, parents)
        return ancestor_cache[type_path]

    def may_dispatch(raw: str, caller: str, line: int, target: str) -> bool:
        if "." not in raw:
            return True
        receiver_type = lazy.get().infer_receiver(raw.rsplit(".", 1)[0], caller, line)
        if not receiver_type:
            return True
        owner = owner_of(target)
        return receiver_type in ancestors(owner) or owner in ancestors(receiver_type)

    # Targets by proc name, for the calls that name a base proc: a call of
    # `/obj/item/proc/attack_self` may dispatch to any target override on a
    # subtype of `/obj/item` (what `query.dispatch_base_paths` finds, turned
    # around so the few test calls are walked instead of every target).
    by_name: dict[str, list[tuple[int, str, str]]] = {}
    for path, depth in depths.items():
        for marker in ("/proc/", "/verb/"):
            if marker in path:
                owner, name = path.rsplit(marker, 1)
                by_name.setdefault(name.lower(), []).append((depth, path, owner or "/"))
                break

    def seed_word(path: str) -> str:
        if changed_paths is None or path in changed_paths:
            return f"changed {path}"
        return f"{path}, which reads a changed var"

    for path in sorted(seed_paths or ()):
        if path.startswith(test_prefix) and "/proc/" in path:
            if changed_paths is None or path in changed_paths:
                add(path, (0, 0, 0), "is changed by this diff")
            else:
                add(path, (0, 0, 0), "reads a changed var")

    escaped_prefix = escape_like(test_prefix)
    rows = conn.execute(
        """
        SELECT cs.path AS path, c.callee_path AS callee, c.callee_raw AS raw, c.line AS line
        FROM calls c JOIN symbols cs ON cs.id = c.caller_symbol_id
        WHERE c.callee_path IS NOT NULL AND cs.path LIKE ? ESCAPE '\\'
        ORDER BY c.id
        """,
        (f"{escaped_prefix}%",),
    ).fetchall()
    for row in rows:
        callee = row["callee"]
        options: list[tuple[int, int, str]] = []
        if callee in depths:
            options.append((depths[callee], 0, callee))
        for marker in ("/proc/", "/verb/"):
            if marker in callee:
                base_owner, name = callee.rsplit(marker, 1)
                if not base_owner:
                    break  # a global proc is not inherited by any type
                for depth, target, owner in by_name.get(name.lower(), ()):
                    if target != callee and base_owner in ancestors(owner)[1:]:
                        options.append((depth, 1, target))
                break
        options.sort()
        reached = next(
            (
                option
                for option in options
                if not option[1] or may_dispatch(row["raw"], row["path"], row["line"], option[2])
            ),
            None,
        )
        if reached is None:
            continue
        depth, dispatch, target = reached
        if depth == 0:
            what = f"calls {seed_word(target)}"
        else:
            what = f"calls affected {target} (depth {depth})"
        if dispatch:
            what += f" via {callee}"
        add(row["path"], (depth, dispatch, 0), what)

    created = _created_targets(seed_paths or set())
    if created:
        for path, literal, proc in _tests_creating(conn, ancestors, created, escaped_prefix):
            add(path, (0, 2, 0), f"creates {literal}, which runs {seed_word(proc)}")

    removed_rank = (0, 0, 0)
    for removed in sorted(removed_paths or ()):
        rows, _complete = calls_of_removed(conn, removed, test_prefix)
        for row in rows:
            add(row["caller_path"], removed_rank, f"calls {removed}, which this diff removes")

    mention_rank = (1 << 30, 0, 0)
    for file_path in changed_files:
        stem = Path(file_path).stem
        if len(stem) < 4:
            continue
        # FTS splits on underscores, so search the words rather than the stem.
        for hit, _snippet in query.search_text(conn, stem.replace("_", " "), limit=30):
            if not hit.path.startswith(test_prefix):
                continue
            add(hit.path, mention_rank, f"mentions {stem}")

    ordered = sorted(best.items(), key=lambda item: (item[1][0], item[0]))
    return [
        TestSuggestion(path=path, reason=reason) for path, (_rank, reason) in ordered[:limit]
    ]
