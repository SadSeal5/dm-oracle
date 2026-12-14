"""Impact of an override must include calls that dispatch to it through a base type."""

from __future__ import annotations

from pathlib import Path

from oracle import query, store
from oracle.config import RepoPaths
from oracle.indexer import run_index

SOURCE = (
    "/obj/item/proc/attack_self()\n"
    "\treturn 0\n"
    "\n"
    "/obj/item/sword/proc/attack_self()\n"
    "\treturn 1\n"
    "\n"
    "/mob/proc/use(obj/item/I)\n"
    "\tI.attack_self()\n"
    "\n"
    "/mob/proc/unrelated()\n"
    "\tvar/x = 1\n"
)


def _index(tmp_path: Path) -> RepoPaths:
    (tmp_path / "a.dm").write_text(SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths


def _names(node: query.ImpactNode | None) -> set[str]:
    out: set[str] = set()

    def walk(n: query.ImpactNode) -> None:
        for child in n.children:
            out.add(child.symbol.path)
            walk(child)

    if node is not None:
        walk(node)
    return out


def test_override_impact_includes_calls_through_the_base(tmp_path: Path) -> None:
    paths = _index(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        node = query.impact(conn, "/obj/item/sword/proc/attack_self", max_depth=3)
        assert "/mob/proc/use" in _names(node)
    finally:
        conn.close()


def test_base_impact_still_includes_its_direct_callers(tmp_path: Path) -> None:
    paths = _index(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        node = query.impact(conn, "/obj/item/proc/attack_self", max_depth=3)
        assert "/mob/proc/use" in _names(node)
    finally:
        conn.close()


def test_unrelated_callers_stay_out(tmp_path: Path) -> None:
    paths = _index(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        node = query.impact(conn, "/obj/item/sword/proc/attack_self", max_depth=3)
        assert "/mob/proc/unrelated" not in _names(node)
    finally:
        conn.close()


def test_dispatch_can_be_turned_off(tmp_path: Path) -> None:
    paths = _index(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        edges = query.callers(conn, "/obj/item/sword/proc/attack_self", dispatch=False)
        assert all(e.caller_path != "/mob/proc/use" for e in edges)
    finally:
        conn.close()



def test_ci_expansion_follows_dispatch(tmp_path: Path) -> None:
    from oracle import ci

    paths = _index(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        hits = query.get_symbol(conn, "/obj/item/sword/proc/attack_self")
        assert hits
        affected = ci.expand(conn, [hits[0]], max_depth=3, limit=100)
        assert "/mob/proc/use" in affected
    finally:
        conn.close()
