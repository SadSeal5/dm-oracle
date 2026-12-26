"""The unit tests that reach a changed or affected proc."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from .. import query, store
from ..arguments import split_member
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


class _Tests:
    """The tests found so far, each with the closest way it reaches the change."""

    def __init__(
        self, conn: sqlite3.Connection, test_prefix: str, resolver: LazyResolver, changed_paths: set[str] | None
    ) -> None:
        self.conn = conn
        self.prefix = test_prefix
        self.like = f"{escape_like(test_prefix)}%"
        self.resolver = resolver
        self.changed_paths = changed_paths
        # test datum -> (rank, reason)
        self.best: dict[str, tuple[tuple[int, int, int], str]] = {}
        self._parents = store.parent_map(conn)
        self._ancestors: dict[str, list[str]] = {}

    def add(self, path: str, rank: tuple[int, int, int], reason: str) -> None:
        test_path = _test_datum(path)
        current = self.best.get(test_path)
        if current is None or rank < current[0]:
            self.best[test_path] = (rank, reason)

    def _is_changed(self, path: str) -> bool:
        return self.changed_paths is None or path in self.changed_paths

    def _seed_word(self, path: str) -> str:
        return f"changed {path}" if self._is_changed(path) else f"{path}, which reads a changed var"

    def ancestors(self, type_path: str) -> list[str]:
        """*type_path* and its ancestors, nearest first."""
        if type_path not in self._ancestors:
            self._ancestors[type_path] = store.walk_ancestors(type_path, self._parents)
        return self._ancestors[type_path]

    def _may_dispatch(self, raw: str, caller: str, line: int, target: str) -> bool:
        if "." not in raw:
            return True
        receiver_type = self.resolver.get().infer_receiver(raw.rsplit(".", 1)[0], caller, line)
        if not receiver_type:
            return True
        owner = owner_of(target)
        return receiver_type in self.ancestors(owner) or owner in self.ancestors(receiver_type)

    def add_seeds(self, seeds: set[str]) -> None:
        """Tests that the diff itself changed, or that read a changed var."""
        for path in sorted(seeds):
            if path.startswith(self.prefix) and "/proc/" in path:
                self.add(path, (0, 0, 0), "is changed by this diff" if self._is_changed(path) else "reads a changed var")

    def add_callers(self, depths: dict[str, int]) -> None:
        """Tests that call a proc in *depths*, which has the distance of each from the change."""
        # Targets by proc name, for the calls that name a base proc: a call of
        # `/obj/item/proc/attack_self` may dispatch to any target override on a
        # subtype of `/obj/item` (what `query.dispatch_base_paths` finds, turned
        # around so the few test calls are walked instead of every target).
        by_name: dict[str, list[tuple[int, str, str]]] = {}
        for path, depth in depths.items():
            member = split_member(path)
            if member:
                by_name.setdefault(member[1].lower(), []).append((depth, path, member[0]))
        for row in self.conn.execute(
            """
            SELECT cs.path AS path, c.callee_path AS callee, c.callee_raw AS raw, c.line AS line
            FROM calls c JOIN symbols cs ON cs.id = c.caller_symbol_id
            WHERE c.callee_path IS NOT NULL AND cs.path LIKE ? ESCAPE '\\'
            ORDER BY c.id
            """,
            (self.like,),
        ).fetchall():
            callee = row["callee"]
            options: list[tuple[int, int, str]] = []
            if callee in depths:
                options.append((depths[callee], 0, callee))
            base = split_member(callee)
            # A global proc is not inherited by any type.
            if base and base[0] != "/":
                for depth, target, owner in by_name.get(base[1].lower(), ()):
                    if target != callee and base[0] in self.ancestors(owner)[1:]:
                        options.append((depth, 1, target))
            for depth, dispatch, target in sorted(options):
                if not dispatch or self._may_dispatch(row["raw"], row["path"], row["line"], target):
                    what = f"calls affected {target} (depth {depth})" if depth else f"calls {self._seed_word(target)}"
                    self.add(row["path"], (depth, dispatch, 0), f"{what} via {callee}" if dispatch else what)
                    break

    def add_creators(self, targets: dict[str, str]) -> None:
        """Tests that create a subtype of one of the types *targets*, whose changed constructor it names."""
        for row in self.conn.execute(
            """
            SELECT s.path, symbols_fts.body AS body
            FROM symbols s JOIN symbols_fts ON symbols_fts.rowid = s.id
            WHERE s.kind IN ('proc', 'verb') AND s.path LIKE ? ESCAPE '\\'
            """,
            (self.like,),
        ).fetchall() if targets else ():
            for literal in sorted(set(_CREATED_LITERAL.findall(row["body"] or ""))):
                literal = literal.rstrip("/")
                target = next((t for t in self.ancestors(literal) if t in targets), None)
                if target is not None:
                    self.add(
                        row["path"], (0, 2, 0), f"creates {literal}, which runs {self._seed_word(targets[target])}"
                    )
                    break

    def add_broken(self, removed_paths: set[str]) -> None:
        """Tests that call something the diff removed."""
        for removed in sorted(removed_paths):
            rows, _complete = calls_of_removed(self.conn, removed, self.prefix)
            for row in rows:
                self.add(row["caller_path"], (0, 0, 0), f"calls {removed}, which this diff removes")

    def add_mentions(self, changed_files: list[str]) -> None:
        """Tests whose text has the name of a changed file."""
        for file_path in changed_files:
            stem = Path(file_path).stem
            if len(stem) < 4:
                continue
            # FTS splits on underscores, so search the words rather than the stem.
            for hit, _snippet in query.search_text(self.conn, stem.replace("_", " "), limit=30):
                if hit.path.startswith(self.prefix):
                    self.add(hit.path, (1 << 30, 0, 0), f"mentions {stem}")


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
    seeds = seed_paths or set()
    # A seed type is not matched by call: its var change already seeded the
    # procs that read it, and a header-only edit has nothing for a test to run.
    depths = {path: 0 for path in seeds if split_member(path)}
    if not isinstance(affected_paths, dict):
        affected_paths = dict.fromkeys(affected_paths, 1)
    for path, depth in affected_paths.items():
        depths.setdefault(path, depth)

    tests = _Tests(conn, test_prefix, resolver or LazyResolver(conn), changed_paths)
    tests.add_seeds(seeds)
    tests.add_callers(depths)
    tests.add_creators(_created_targets(seeds))
    tests.add_broken(removed_paths or set())
    tests.add_mentions(changed_files)
    ordered = sorted(tests.best.items(), key=lambda item: (item[1][0], item[0]))
    return [TestSuggestion(path=path, reason=reason) for path, (_rank, reason) in ordered[:limit]]
