"""`oracle overrides`: which types replace a proc, and which of them break the `..()` chain."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from typer.testing import CliRunner

from helpers import add_call, add_symbol, build_index, resolution
from oracle import query, store
from oracle.cli import app
from oracle.query import overrides

OVERRIDE_SOURCE = """\
/obj/item
\tvar/force = 0

/obj/item/proc/attack_self(mob/user)
\treturn

/obj/item/sword
\tforce = 10

/obj/item/sword/attack_self(mob/user)
\t..()
\tuser.adjust_stamina(force)

/obj/item/shield/attack_self(mob/user)
\treturn

/obj/item/sword/flaming/attack_self(mob/user)
\t..()

/obj/machinery/proc/attack_self(mob/user)
\treturn
"""


def test_overrides_lists_descendants_with_parent_call_status(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"code/item.dm": OVERRIDE_SOURCE})

    conn = store.connect(paths.db_path)
    try:
        items = overrides(conn, "/obj/item/proc/attack_self")
        assert [item.path for item in items] == [
            "/obj/item/shield/proc/attack_self",
            "/obj/item/sword/flaming/proc/attack_self",
            "/obj/item/sword/proc/attack_self",
        ]
        by_path = {item.path: item for item in items}
        assert by_path["/obj/item/sword/proc/attack_self"].calls_parent is True
        assert by_path["/obj/item/sword/proc/attack_self"].breaks_chain is False
        # The shield override never calls ..(): the chain is broken.
        assert by_path["/obj/item/shield/proc/attack_self"].calls_parent is False
        assert by_path["/obj/item/shield/proc/attack_self"].breaks_chain is True
        # /obj/machinery is not a descendant of /obj/item.
    finally:
        conn.close()


def test_overrides_accepts_a_name_and_rejects_unrelated_families(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"code/item.dm": OVERRIDE_SOURCE})

    conn = store.connect(paths.db_path)
    try:
        # A bare name resolves through get_symbol to the canonical base.
        items = overrides(conn, "attack_self")
        assert {item.path for item in items} >= {"/obj/item/sword/proc/attack_self"}
        assert all("/obj/item" in item.path for item in items)
        assert overrides(conn, "/obj/item/proc/nothing_here") == []
    finally:
        conn.close()


def test_overrides_command_json_round_trips(tmp_path: Path) -> None:
    build_index(tmp_path, {"code/item.dm": OVERRIDE_SOURCE})

    runner = CliRunner()
    result = runner.invoke(
        app, ["-r", str(tmp_path), "overrides", "/obj/item/proc/attack_self", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert {item["path"] for item in payload} == {
        "/obj/item/shield/proc/attack_self",
        "/obj/item/sword/flaming/proc/attack_self",
        "/obj/item/sword/proc/attack_self",
    }
    breaking = [item for item in payload if item["breaks_chain"]]
    assert [item["path"] for item in breaking] == ["/obj/item/shield/proc/attack_self"]
    assert breaking[0]["calls_parent"] is False


def test_overrides_command_exits_nonzero_without_overrides(tmp_path: Path) -> None:
    build_index(tmp_path, {"code/a.dm": "/obj/item/thing/proc/base()\n\treturn\n"})

    runner = CliRunner()
    # /obj/item/thing has no descendant types, so nothing can override it.
    result = runner.invoke(
        app, ["-r", str(tmp_path), "overrides", "/obj/item/thing/proc/base"]
    )
    assert result.exit_code == 1
    assert "no overrides" in result.output


def test_overrides_command_exits_2_for_a_missing_base(tmp_path: Path) -> None:
    build_index(tmp_path, {"code/a.dm": "/obj/item/thing/proc/base()\n\treturn\n"})

    runner = CliRunner()
    result = runner.invoke(app, ["-r", str(tmp_path), "overrides", "/nope/proc/base"])
    assert result.exit_code == 2
    assert "not found" in result.output


DOT_PARENT_SOURCE = (
    "/obj/item/proc/base()\n"
    "\treturn\n"
    "\n"
    "/obj/item/sword/proc/base()\n"
    "\t.()\n"
    "\treturn\n"
)


def test_dot_self_call_resolves_to_self_and_breaks_parent_chain(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"code/dot.dm": DOT_PARENT_SOURCE})
    conn = store.connect(paths.db_path)
    try:
        items = query.overrides(conn, "/obj/item/proc/base")
        assert [item.path for item in items] == ["/obj/item/sword/proc/base"]
        assert items[0].calls_parent is False
        assert items[0].breaks_chain is True
    finally:
        conn.close()
    assert resolution(paths, ".") == [("/obj/item/sword/proc/base", "exact")]


def test_overrides_uses_inline_exists_without_n_plus_1(conn: sqlite3.Connection) -> None:
    fid = store.insert_file(conn, "code/ov.dm", 100, "sha", 0.0)
    add_symbol(conn, fid, "type", "/obj/item")
    add_symbol(conn, fid, "proc", "/obj/item/proc/act", parent="/obj/item", start_line=1)
    add_symbol(conn, fid, "type", "/mob")
    add_symbol(conn, fid, "proc", "/mob/proc/act", parent="/mob", start_line=50)

    inherits = []
    for idx in range(10):
        tpath = f"/obj/item/sub_{idx}"
        add_symbol(conn, fid, "type", tpath, parent="/obj/item")
        inherits.append((tpath, "/obj/item", 0))
        pid = add_symbol(
            conn, fid, "proc", f"{tpath}/proc/act", parent=tpath, start_line=10 + idx
        )
        if idx % 2 == 0:
            add_call(conn, fid, pid, "..", line=10 + idx)
    store.insert_inherits(conn, fid, inherits)
    conn.commit()

    traced: list[str] = []
    conn.set_trace_callback(traced.append)
    try:
        items = query.overrides(conn, "/obj/item/proc/act")
    finally:
        conn.set_trace_callback(None)

    assert len(items) == 10
    assert all(item.path.startswith("/obj/item/sub_") for item in items)
    for idx in range(10):
        item = next(x for x in items if x.path == f"/obj/item/sub_{idx}/proc/act")
        assert item.calls_parent is (idx % 2 == 0)
        assert item.breaks_chain is (idx % 2 != 0)
    assert not any("WHERE caller_symbol_id =" in sql for sql in traced)
    assert len([sql for sql in traced if "FROM calls" in sql]) == 1
