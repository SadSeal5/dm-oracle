"""Regression tests for Wave 2 DM semantics and resolution fixes."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from helpers import add_call, add_symbol
from oracle import context, query, store
from oracle.config import RepoPaths
from oracle.indexer import run_index
from oracle.resolve import Resolver, resolve_all


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _indexed(tmp_path: Path, files: dict[str, str]) -> tuple[RepoPaths, sqlite3.Connection]:
    for rel, text in files.items():
        _write(tmp_path, rel, text)
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths, store.connect(paths.db_path)


def _calls_map(conn: sqlite3.Connection, caller_path: str | None = None) -> dict[str, tuple[str | None, str]]:
    if caller_path is None:
        rows = conn.execute("SELECT callee_raw, callee_path, resolution FROM calls").fetchall()
    else:
        rows = conn.execute(
            "SELECT c.callee_raw, c.callee_path, c.resolution "
            "FROM calls c JOIN symbols s ON s.id = c.caller_symbol_id "
            "WHERE s.path = ?",
            (caller_path,),
        ).fetchall()
    return {row["callee_raw"]: (row["callee_path"], row["resolution"]) for row in rows}


def test_builtin_parents_chains_and_explicit_override_precedence(conn: sqlite3.Connection) -> None:
    file_id = store.insert_file(conn, "code/hier.dm", 100, "sha", 0.0)
    store.insert_inherits(
        conn,
        file_id,
        [
            ("/obj/item", "/datum/custom_base", 1),
            ("/obj/item", "/obj", 0),
            ("/datum/custom_base", "/datum", 0),
            ("/obj/item/sword", "/obj/item", 0),
            ("/mob/living", "/mob", 0),
            ("/turf/open", "/turf", 0),
            ("/area/space", "/area", 0),
            ("/mutable_appearance/overlay", "/mutable_appearance", 0),
        ],
    )
    conn.commit()

    parents = store.parent_map(conn)
    assert parents["/obj/item"] == "/datum/custom_base"

    assert store.walk_ancestors("/obj", parents) == ["/obj", "/atom/movable", "/atom", "/datum"]
    assert store.walk_ancestors("/mob/living", parents) == [
        "/mob/living", "/mob", "/atom/movable", "/atom", "/datum",
    ]
    assert store.walk_ancestors("/turf/open", parents) == ["/turf/open", "/turf", "/atom", "/datum"]
    assert store.walk_ancestors("/area/space", parents) == ["/area/space", "/area", "/atom", "/datum"]
    assert store.walk_ancestors("/mutable_appearance/overlay", parents) == [
        "/mutable_appearance/overlay", "/mutable_appearance", "/image", "/datum",
    ]
    assert store.walk_ancestors("/obj/item/sword", parents) == [
        "/obj/item/sword", "/obj/item", "/datum/custom_base", "/datum",
    ]
    assert store.inheritance_chain(conn, "/obj/item/sword") == [
        "/obj/item/sword", "/obj/item", "/datum/custom_base", "/datum",
    ]

    atom_family = query.type_family(conn, "/atom")
    assert {"/atom", "/atom/movable", "/obj", "/mob", "/mob/living", "/turf/open", "/area/space"} <= atom_family
    assert "/obj/item" not in atom_family
    assert "/obj/item/sword" not in atom_family

    datum_family = query.type_family(conn, "/datum")
    assert {"/obj/item", "/obj/item/sword", "/mutable_appearance/overlay"} <= datum_family


def test_builtin_parents_drive_overrides_context_and_common_base(tmp_path: Path) -> None:
    source = (
        "/datum\n"
        "\tvar/datum_flag = 1\n"
        "\n"
        "/datum/proc/cleanup()\n"
        "\treturn\n"
        "\n"
        "/atom\n"
        "\tvar/atom_layer = 2\n"
        "\n"
        "/atom/proc/attack_hand(mob/user)\n"
        "\treturn\n"
        "\n"
        "/atom/movable/proc/Moved()\n"
        "\t..()\n"
        "\treturn\n"
        "\n"
        "/obj/item\n"
        "\tvar/force = 5\n"
        "\n"
        "/obj/item/attack_hand(mob/user)\n"
        "\t..()\n"
        "\tcleanup()\n"
        "\tif(atom_layer && datum_flag)\n"
        "\t\treturn\n"
        "\n"
        "/mob/attack_hand(mob/user)\n"
        "\treturn\n"
        "\n"
        "/turf/attack_hand(mob/user)\n"
        "\treturn\n"
        "\n"
        "/mob/proc/only_mob()\n"
        "\treturn\n"
        "\n"
        "/mob/living/proc/only_mob()\n"
        "\treturn\n"
        "\n"
        "/obj/proc/probe(other)\n"
        "\tother.only_mob()\n"
    )
    paths, conn = _indexed(tmp_path, {"code/hierarchy.dm": source})
    try:
        ov = query.overrides(conn, "/atom/proc/attack_hand")
        assert {item.path: item.calls_parent for item in ov} == {
            "/obj/item/proc/attack_hand": True,
            "/mob/proc/attack_hand": False,
            "/turf/proc/attack_hand": False,
        }

        calls = _calls_map(conn, "/obj/item/proc/attack_hand")
        assert calls[".."] == ("/atom/proc/attack_hand", "inherited")
        assert calls["cleanup"] == ("/datum/proc/cleanup", "inherited")

        probe_calls = _calls_map(conn, "/obj/proc/probe")
        assert probe_calls["other.only_mob"] == ("/mob/proc/only_mob", "virtual")

        bundle = context.build_symbol_context(conn, paths.root, "/obj/item/proc/attack_hand")
        target_block = bundle.blocks[0]
        vars_extra = dict(target_block.extras)["Vars of /obj/item used here"]
        assert "var/atom_layer = 2" in vars_extra
        assert "var/datum_flag = 1" in vars_extra
    finally:
        conn.close()


def test_dot_self_call_dotdot_parent_and_verb_resolution(tmp_path: Path) -> None:
    source = (
        "/proc/recurse_global(n)\n"
        "\tif(n > 0)\n"
        "\t\t.(n - 1)\n"
        "\treturn\n"
        "\n"
        "/atom/proc/act()\n"
        "\treturn\n"
        "\n"
        "/obj/item/proc/act()\n"
        "\t..()\n"
        "\treturn\n"
        "\n"
        "/obj/item/toy/proc/act()\n"
        "\t.()\n"
        "\treturn\n"
        "\n"
        "/mob/verb/examine_self()\n"
        "\treturn\n"
        "\n"
        "/mob/living/verb/examine_self()\n"
        "\t..()\n"
        "\t.()\n"
        "\treturn\n"
        "\n"
        "/mob/living/proc/caller_proc()\n"
        "\texamine_self()\n"
        "\tsrc.examine_self()\n"
        "\tcall(src, /mob/living/verb/examine_self)()\n"
        "\treturn\n"
    )
    _paths, conn = _indexed(tmp_path, {"code/dot_verb.dm": source})
    try:
        assert _calls_map(conn, "/proc/recurse_global")["."] == ("/proc/recurse_global", "exact")
        assert _calls_map(conn, "/obj/item/proc/act")[".."] == ("/atom/proc/act", "inherited")
        assert _calls_map(conn, "/obj/item/toy/proc/act")["."] == ("/obj/item/toy/proc/act", "exact")

        verb_calls = _calls_map(conn, "/mob/living/verb/examine_self")
        assert verb_calls[".."] == ("/mob/verb/examine_self", "inherited")
        assert verb_calls["."] == ("/mob/living/verb/examine_self", "exact")

        caller_calls = _calls_map(conn, "/mob/living/proc/caller_proc")
        assert caller_calls["examine_self"] == ("/mob/living/verb/examine_self", "exact")
        assert caller_calls["src.examine_self"] == ("/mob/living/verb/examine_self", "receiver")

        resolver = Resolver(conn)
        assert resolver.resolve("/mob/living/verb/examine_self", None, None) == (
            "/mob/living/verb/examine_self", "exact",
        )
        assert resolver.resolve("/mob/living/sub/verb/examine_self", None, None) == (
            "/mob/living/verb/examine_self", "inherited",
        )

        ov = query.overrides(conn, "/atom/proc/act")
        by_path = {item.path: item for item in ov}
        assert by_path["/obj/item/proc/act"].calls_parent is True
        assert by_path["/obj/item/toy/proc/act"].calls_parent is False
        assert by_path["/obj/item/toy/proc/act"].breaks_chain is True

        verb_ov = query.overrides(conn, "/mob/verb/examine_self")
        assert [item.path for item in verb_ov] == ["/mob/living/verb/examine_self"]
        assert verb_ov[0].calls_parent is True
    finally:
        conn.close()


def test_istype_narrowing_overrides_declared_param_and_local_types(tmp_path: Path) -> None:
    source = (
        "/mob/proc/basic_step()\n"
        "\treturn\n"
        "\n"
        "/mob/living/carbon/human/proc/human_only()\n"
        "\treturn\n"
        "\n"
        "/mob/living/silicon/proc/human_only()\n"
        "\treturn\n"
        "\n"
        "/obj/item/sword/proc/sword_only()\n"
        "\treturn\n"
        "\n"
        "/proc/inspect(mob/user, atom/item_ref)\n"
        "\tvar/atom/local_target = item_ref\n"
        "\tif(istype(user, /mob/living/carbon/human))\n"
        "\t\tuser.human_only()\n"
        "\tif(istype(local_target, /obj/item/sword))\n"
        "\t\tlocal_target.sword_only()\n"
        "\tuser.basic_step()\n"
        "\treturn\n"
    )
    _paths, conn = _indexed(tmp_path, {"code/narrow_typed.dm": source})
    try:
        calls = _calls_map(conn, "/proc/inspect")
        assert calls["user.human_only"] == ("/mob/living/carbon/human/proc/human_only", "receiver")
        assert calls["local_target.sword_only"] == ("/obj/item/sword/proc/sword_only", "receiver")
        assert calls["user.basic_step"] == ("/mob/proc/basic_step", "receiver")

        resolver = Resolver(conn)
        assert resolver.resolve("user.human_only", "/proc/inspect", 1, line=19) == (None, "ambiguous")
    finally:
        conn.close()


def test_null_conditional_builtins_member_macros_and_dotted_isolation(tmp_path: Path) -> None:
    source = (
        "#define adjust_drowsiness(x) (x)\n"
        "\n"
        "/atom/proc/ping()\n"
        "\treturn\n"
        "\n"
        "/world/proc/file2list()\n"
        "\treturn\n"
        "\n"
        "/obj/machinery/proc/shared_op()\n"
        "\treturn\n"
        "\n"
        "/turf/proc/shared_op()\n"
        "\treturn\n"
        "\n"
        "/mob/living\n"
        "\tvar/mob/partner\n"
        "\n"
        "/mob/living/proc/hud_ping()\n"
        "\treturn\n"
        "\n"
        "/mob/living/proc/demo(mob/living/affected_mob, list/items, matrix/M, icon/I, regex/R, savefile/S, other)\n"
        "\tvar/list/local_items = list()\n"
        "\taffected_mob?.hud_ping()\n"
        "\taffected_mob?.partner?.loc?.ping()\n"
        "\taffected_mob.adjust_drowsiness(5)\n"
        "\tother.adjust_drowsiness(5)\n"
        "\tother.shared_op()\n"
        "\titems.Add(1)\n"
        "\tlocal_items.Join(\",\")\n"
        "\targs.Copy()\n"
        "\t/list.Add(1)\n"
        "\tM.Scale(2)\n"
        "\tmatrix.Scale(2)\n"
        "\tI.Blend(null)\n"
        "\tR.Find(\"a\")\n"
        "\tS.Flush()\n"
        "\tworld.SetConfig(\"x\", \"y\", \"z\")\n"
        "\tworld?.file2list()\n"
        "\tclient.MeasureText(\"hi\")\n"
        "\tvar/a = new /list()\n"
        "\tvar/b = new /regex()\n"
        "\tvar/c = new /savefile()\n"
        "\tvar/d = new /mutable_appearance()\n"
        "\tCRASH(\"boom\")\n"
        "\tTurn()\n"
        "\tvector(1, 2)\n"
        "\toutput(\"x\")\n"
        "\trefcount(a)\n"
        "\tftp(\"x\")\n"
        "\thascall(src, \"ping\")\n"
        "\troll(\"1d6\")\n"
        "\tcall_ext(\"lib\", \"fn\")()\n"
        "\tfindlasttext(\"abc\", \"a\")\n"
        "\tsplicetext(\"abc\", 1, 2, \"z\")\n"
        "\tohearers(src)\n"
        "\twinexists(\"w\")\n"
        "\twinclone(\"w\", \"w2\")\n"
        "\tisloc(src)\n"
        "\tisobj(src)\n"
        "\tbounds(src)\n"
        "\tbounds_dist(src, src)\n"
        "\tobounds(src)\n"
        "\treturn\n"
    )
    file2 = (
        "/mob/living/proc/file_local_only()\n"
        "\treturn\n"
        "\n"
        "/turf/proc/file_local_only()\n"
        "\treturn\n"
    )
    _paths, conn = _indexed(tmp_path, {"code/main.dm": source, "code/other.dm": file2})
    try:
        calls = _calls_map(conn, "/mob/living/proc/demo")
        assert calls["affected_mob?.hud_ping"] == ("/mob/living/proc/hud_ping", "receiver")
        assert calls["affected_mob?.partner?.loc?.ping"] == ("/atom/proc/ping", "receiver")
        assert calls["affected_mob.adjust_drowsiness"] == (None, "macro")
        assert calls["other.adjust_drowsiness"] == (None, "macro")
        assert calls["other.shared_op"] == (None, "ambiguous")
        assert calls["items.Add"] == (None, "builtin")
        assert calls["local_items.Join"] == (None, "builtin")
        assert calls["args.Copy"] == (None, "builtin")
        assert calls["M.Scale"] == (None, "builtin")
        assert calls["matrix.Scale"] == (None, "builtin")
        assert calls["I.Blend"] == (None, "builtin")
        assert calls["R.Find"] == (None, "builtin")
        assert calls["S.Flush"] == (None, "builtin")
        assert calls["world.SetConfig"] == (None, "builtin")
        assert calls["world?.file2list"] == ("/world/proc/file2list", "receiver")
        assert calls["client.MeasureText"] == (None, "builtin")
        assert calls["/list"] == ("/list", "type")
        assert calls["/regex"] == ("/regex", "type")
        assert calls["/savefile"] == ("/savefile", "type")
        assert calls["/mutable_appearance"] == ("/mutable_appearance", "type")
        assert calls["CRASH"] == (None, "builtin")
        assert calls["Turn"] == (None, "unresolved")

        for builtin_name in (
            "vector", "output", "refcount", "ftp", "hascall", "roll",
            "call_ext", "findlasttext", "splicetext", "ohearers",
            "winexists", "winclone", "isloc", "isobj", "bounds",
            "bounds_dist", "obounds",
        ):
            assert calls[builtin_name] == (None, "builtin"), builtin_name

        resolver = Resolver(conn)
        assert resolver.resolve("/list.Add", "/mob/living/proc/demo", 1) == (None, "builtin")
        # Member call must not bind via caller's src chain or file-local uniqueness.
        assert resolver.resolve("other.hud_ping", "/mob/living/proc/demo", 1) == (
            "/mob/living/proc/hud_ping", "virtual",
        )
        assert resolver.resolve("other.file_local_only", "/mob/living/proc/demo", 1) == (
            None, "ambiguous",
        )
    finally:
        conn.close()


def test_resolve_all_uses_procs_by_id_without_symbol_n_plus_1(conn: sqlite3.Connection) -> None:
    file_id = store.insert_file(conn, "code/n1.dm", 50, "sha", 0.0)
    add_symbol(conn, file_id, "proc", "/proc/helper")
    caller = add_symbol(conn, file_id, "proc", "/obj/item/proc/go", parent="/obj/item")
    for idx in range(10):
        add_call(conn, file_id, caller, "helper", line=idx + 1)
    conn.commit()

    seen_sql: list[str] = []
    conn.set_trace_callback(seen_sql.append)
    try:
        resolve_all(conn)
    finally:
        conn.set_trace_callback(None)

    per_id_queries = [sql for sql in seen_sql if "SELECT path FROM symbols WHERE id" in sql]
    assert per_id_queries == []


def test_signal_linking_clears_stale_handlers_and_uses_file_and_line(conn: sqlite3.Connection) -> None:
    file_a = store.insert_file(conn, "code/a.dm", 80, "sha_a", 0.0)
    file_b = store.insert_file(conn, "code/b.dm", 40, "sha_b", 0.0)

    add_symbol(conn, file_a, "proc", "/obj/item/sword/proc/on_hit", parent="/obj/item/sword")
    caller = add_symbol(conn, file_a, "proc", "/mob/proc/register", parent="/mob")
    # Ambiguous in repo overall, but unique inside file_a unless another match enters file_a.
    add_symbol(conn, file_a, "proc", "/datum/a/proc/file_only", parent="/datum/a")
    add_symbol(conn, file_b, "proc", "/datum/b/proc/file_only", parent="/datum/b")

    store.insert_narrowings(conn, [(file_a, "/mob/proc/register", "target", "/obj/item/sword", 5, 10)])
    store.insert_signals(
        conn,
        [
            store.SignalRow(
                file_id=file_a,
                kind="register",
                signal="COMSIG_NARROW",
                target_raw="target",
                handler_raw="target.on_hit",
                handler_path=None,
                caller_symbol_id=caller,
                line=7,
                col=2,
            ),
            store.SignalRow(
                file_id=file_a,
                kind="register",
                signal="COMSIG_LOCAL",
                target_raw="src",
                handler_raw="file_only",
                handler_path=None,
                caller_symbol_id=caller,
                line=12,
                col=2,
            ),
            store.SignalRow(
                file_id=file_a,
                kind="register",
                signal="COMSIG_STALE",
                target_raw="src",
                handler_raw="missing_handler",
                handler_path="/proc/deleted_handler",
                caller_symbol_id=caller,
                line=15,
                col=2,
            ),
        ],
    )
    conn.commit()

    resolve_all(conn)
    rows = {
        row["signal"]: row["handler_path"]
        for row in conn.execute("SELECT signal, handler_path FROM signals WHERE kind = 'register'")
    }
    assert rows["COMSIG_NARROW"] == "/obj/item/sword/proc/on_hit"
    assert rows["COMSIG_LOCAL"] == "/datum/a/proc/file_only"
    assert rows["COMSIG_STALE"] is None

    # Adding a second file_only proc inside file_a makes file_only ambiguous;
    # re-running resolve_all must clear the stale handler_path.
    add_symbol(conn, file_a, "proc", "/datum/c/proc/file_only", parent="/datum/c")
    conn.commit()
    resolve_all(conn)
    rows_after = {
        row["signal"]: row["handler_path"]
        for row in conn.execute("SELECT signal, handler_path FROM signals WHERE kind = 'register'")
    }
    assert rows_after["COMSIG_LOCAL"] is None
