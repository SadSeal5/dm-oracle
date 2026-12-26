"""Which proc a call leads to: inheritance, narrowed types, builtins and guesses."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from helpers import add_call, add_symbol, build_index, resolution, rows
from oracle import context, query, store
from oracle.resolve import Resolver, _declared_type, resolve_all


def _build(conn: sqlite3.Connection) -> dict[str, int]:
    file_id = store.insert_file(conn, "code/test.dm", 100, "abc", 0.0)
    ids: dict[str, int] = {}

    for path in ("/obj", "/obj/item", "/obj/item/weapon", "/mob", "/turf"):
        ids[path] = add_symbol(conn, file_id, "type", path)

    procs = [
        ("/obj/item/proc/attack_self", "/obj/item"),
        ("/obj/item/proc/swing", "/obj/item"),
        ("/obj/item/proc/foo", "/obj/item"),
        ("/obj/item/weapon/proc/swing", "/obj/item/weapon"),
        ("/obj/item/weapon/proc/foo", "/obj/item/weapon"),
        ("/mob/proc/zzz", "/mob"),
        ("/turf/proc/zzz", "/turf"),
        ("/proc/global_helper", None),
    ]
    for path, parent in procs:
        ids[path] = add_symbol(conn, file_id, "proc", path, parent=parent)

    store.insert_inherits(
        conn,
        file_id,
        [
            ("/obj/item", "/obj", 0),
            ("/obj/item/weapon", "/obj/item", 0),
        ],
    )
    store.insert_params(
        conn,
        file_id,
        [("/obj/item/weapon/proc/swing", "M", "/obj/item", 1)],
    )
    store.insert_defines(conn, [(file_id, "SHOULD_CALL_PARENT", "1", 1)])

    caller = ids["/obj/item/weapon/proc/swing"]
    for raw in (
        "attack_self",
        "global_helper",
        "M.attack_self",
        "SHOULD_CALL_PARENT",
        "istype",
        "foo",
        "..",
        "zzz",
        "nonexistent_proc",
    ):
        add_call(conn, file_id, caller, raw)

    return ids


def _resolved(conn: sqlite3.Connection) -> dict[str, tuple[str | None, str]]:
    rows = conn.execute("SELECT callee_raw, callee_path, resolution FROM calls").fetchall()
    return {row["callee_raw"]: (row["callee_path"], row["resolution"]) for row in rows}


def test_resolution_strategies(conn: sqlite3.Connection) -> None:
    _build(conn)
    resolve_all(conn)
    resolved = _resolved(conn)

    assert resolved["attack_self"] == ("/obj/item/proc/attack_self", "inherited")
    assert resolved["global_helper"] == ("/proc/global_helper", "global")
    assert resolved["M.attack_self"] == ("/obj/item/proc/attack_self", "receiver")
    assert resolved["SHOULD_CALL_PARENT"] == (None, "macro")
    assert resolved["istype"] == (None, "builtin")
    assert resolved["foo"] == ("/obj/item/weapon/proc/foo", "exact")
    assert resolved[".."] == ("/obj/item/proc/swing", "inherited")
    assert resolved["zzz"] == (None, "ambiguous")
    assert resolved["nonexistent_proc"] == (None, "unresolved")


def test_resolution_counts(conn: sqlite3.Connection) -> None:
    _build(conn)
    counts = resolve_all(conn)
    assert counts["inherited"] >= 2
    assert counts["macro"] == 1
    assert counts["builtin"] == 1
    assert counts["ambiguous"] == 1
    assert counts["unresolved"] == 1


def test_builtin_calls_are_not_reported_as_unresolved(conn: sqlite3.Connection) -> None:
    file_id = store.insert_file(conn, "code/builtins.dm", 100, "sha", 0.0)
    caller = add_symbol(conn, file_id, "proc", "/obj/item/proc/go", parent="/obj/item")
    # These are engine builtins that look like ordinary proc calls; leaving
    # them out of BUILTINS made `initial` the most common unresolved name.
    for raw in (
        "initial",
        "ispath",
        "ceil",
        "floor",
        "arglist",
        "astype",
        "copytext_char",
        "alist",
        "call",
        "isarea",
        "icon_states",
        "block",
        "isfile",
        "sign",
        "text2ascii",
        "fcopy_rsc",
        "hearers",
        "isicon",
    ):
        add_call(conn, file_id, caller, raw)

    counts = resolve_all(conn)
    assert counts["builtin"] == 18
    assert counts.get("unresolved", 0) == 0


def test_builtin_matching_is_case_sensitive_and_covers_common_builtins(
    conn: sqlite3.Connection,
) -> None:
    file_id = store.insert_file(conn, "code/builtins.dm", 100, "sha2", 0.0)
    caller = add_symbol(conn, file_id, "proc", "/obj/item/proc/go2", parent="/obj/item")
    for raw in (
        "CRASH",
        "ismovable",
        "isturf",
        "english_list",
        "defined",
        "get_turf",
        "icon2base64",
        "vector",
        "output",
        "refcount",
    ):
        add_call(conn, file_id, caller, raw)
    for raw in ("Crash", "ISMOVABLE"):
        add_call(conn, file_id, caller, raw)

    counts = resolve_all(conn)
    assert counts["builtin"] == 10
    assert counts.get("unresolved", 0) == 2

    # A repo proc still wins over a same-named builtin (chain is checked first).
    add_symbol(conn, file_id, "proc", "/obj/item/proc/matrix", parent="/obj/item")
    add_call(conn, file_id, caller, "matrix")
    resolve_all(conn)
    resolved = _resolved(conn)
    assert resolved["matrix"] == ("/obj/item/proc/matrix", "exact")
    assert resolved["Crash"] == (None, "unresolved")
    assert resolved["ISMOVABLE"] == (None, "unresolved")


def test_declared_type_ignores_var_modifiers() -> None:
    # `var/static/list/things` used to yield `/static/list`, which never
    # resolves; the modifier is not part of the type path.
    assert _declared_type("var/static/list/things = list()", "things") == "/list"
    assert _declared_type("var/static/mob/living/target", "target") == "/mob/living"
    assert _declared_type("var/const/name = 1", "name") is None
    assert _declared_type("var/tmp/counter = 0", "counter") is None
    assert _declared_type("var/atomic/x", "x") is None
    # An unmodified declaration keeps working.
    assert _declared_type("var/mob/living/target = null", "target") == "/mob/living"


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
    paths = build_index(tmp_path, {"code/hierarchy.dm": source})
    conn = store.connect(paths.db_path)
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
    paths = build_index(tmp_path, {"code/dot_verb.dm": source})
    conn = store.connect(paths.db_path)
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
    paths = build_index(tmp_path, {"code/main.dm": source, "code/other.dm": file2})
    conn = store.connect(paths.db_path)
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
    paths = build_index(tmp_path, {"code/narrow_typed.dm": source})
    conn = store.connect(paths.db_path)
    try:
        calls = _calls_map(conn, "/proc/inspect")
        assert calls["user.human_only"] == ("/mob/living/carbon/human/proc/human_only", "receiver")
        assert calls["local_target.sword_only"] == ("/obj/item/sword/proc/sword_only", "receiver")
        assert calls["user.basic_step"] == ("/mob/proc/basic_step", "receiver")

        resolver = Resolver(conn)
        assert resolver.resolve("user.human_only", "/proc/inspect", 1, line=19) == (None, "ambiguous")
    finally:
        conn.close()


def test_nested_istype_uses_the_innermost_narrowing(tmp_path: Path) -> None:
    source = (
        "/obj/item/proc/attack_self(mob/user)\n"
        "\treturn\n"
        "\n"
        "/obj/item/sword\n"
        "\n"
        "/obj/item/sword/proc/force_task(mob/user)\n"
        "\treturn\n"
        "\n"
        "/mob/living/carbon/proc/go(mob/user)\n"
        "\tvar/target = user\n"
        "\tif(istype(target, /obj/item))\n"
        "\t\tif(istype(target, /obj/item/sword))\n"
        "\t\t\ttarget.force_task(user)\n"
        "\treturn\n"
    )
    paths = build_index(tmp_path, {"code/nested.dm": source})
    # The inner block narrows to /obj/item/sword, which defines force_task;
    # the outer /obj/item narrowing would leave the call unresolved.
    assert ("/obj/item/sword/proc/force_task", "receiver") in resolution(
        paths, "target.force_task"
    )


def test_negated_istype_with_a_space_does_not_narrow(tmp_path: Path) -> None:
    source = (
        "/obj/item/proc/attack_self(mob/user)\n"
        "\treturn\n"
        "\n"
        "/mob/living/carbon/proc/check(mob/user)\n"
        "\tvar/target = user\n"
        "\tif(! istype(target, /obj/item))\n"
        "\t\ttarget.attack_self(user)\n"
        "\treturn\n"
    )
    paths = build_index(tmp_path, {"code/neg.dm": source})
    assert rows(paths, "SELECT * FROM narrowings") == []


def test_parent_call_walks_to_the_nearest_defining_ancestor(tmp_path: Path) -> None:
    source = (
        "/obj/proc/foo()\n"
        "\treturn\n"
        "\n"
        "/obj/item\n"
        "\n"
        "/obj/item/sword/proc/foo()\n"
        "\t..()\n"
        "\treturn\n"
    )
    paths = build_index(tmp_path, {"code/anc.dm": source})
    # /obj/item does not define foo; /obj does — the edge must skip to /obj.
    assert ("/obj/proc/foo", "inherited") in resolution(paths, "..")
