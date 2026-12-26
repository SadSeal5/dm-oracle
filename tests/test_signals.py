"""Calls that go through signals, callbacks and timers."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from helpers import add_call, add_symbol, build_index, resolution, rows
from oracle import store
from oracle.config import RepoPaths
from oracle.indexer import run_index
from oracle.parser.calls import _signal_name
from oracle.query import callees, callers, impact
from oracle.resolve import resolve_all

# A small SS13-style codebase exercising the indirect-invocation blind spots.
SIGNALS_SOURCE = """\
#define COMSIG_PARENT_ATTACKBY "atom_attackby"
#define SIGNAL_MOVED "movable_moved"

/obj/item
\tvar/datum/owner_ref

/obj/item/proc/attack_self(mob/user)
\treturn

/obj/item/proc/on_attackby(mob/user)
\treturn

/obj/item/sword
\tvar/force = 10

/obj/item/sword/proc/on_moved(datum/source)
\treturn

/obj/item/sword/proc/register_all()
\tRegisterSignal(src, COMSIG_PARENT_ATTACKBY, PROC_REF(on_attackby))
\tRegisterSignal(src, SIGNAL_MOVED, TYPE_PROC_REF(/obj/item/sword, on_moved))
\tSEND_SIGNAL(src, COMSIG_PARENT_ATTACKBY, user)
\treturn

/proc/global_helper()
\treturn

/proc/run_async()
\treturn

/mob/proc/async_target()
\treturn

/mob/living/carbon/proc/timed_task(mob/user)
\tvar/atom/movable/mover = user
\tmover.on_moved()
\taddtimer(CALLBACK(src, PROC_REF(async_target)), 5)
\tvar/callback/global_cb = GLOBAL_PROC_REF(global_helper)
\tINVOKE_ASYNC(src, PROC_REF(async_target))
\treturn

/mob/living/carbon/proc/narrowed(mob/user)
\tvar/target = user
\tif(istype(target, /obj/item/sword))
\t\ttarget.attack_self(user)
\tif(istype(target, /mob/living/carbon))
\t\ttarget.timed_task(user)
\treturn
"""


def test_register_signal_links_handler_into_the_graph(tmp_path) -> None:
    paths = build_index(tmp_path, {"code/signals.dm": SIGNALS_SOURCE})

    # The registration edge: the registering proc reaches its handler.
    assert ("/obj/item/proc/on_attackby", "signal") in resolution(paths, "on_attackby")
    assert ("/obj/item/sword/proc/on_moved", "signal") in resolution(paths, "/obj/item/sword/proc/on_moved")

    # The emission is linked to the handler through the signal constant.
    synthetic = rows(
        paths,
        "SELECT callee_path, resolution, kind, synthetic FROM calls "
        "WHERE synthetic = 1 AND callee_raw = 'COMSIG_PARENT_ATTACKBY'",
    )
    assert ("/obj/item/proc/on_attackby", "signal", "signal", 1) in synthetic

    # `callers` of the handler now includes the emitting proc.
    conn = store.connect(paths.db_path)
    try:
        edges = callers(conn, "/obj/item/proc/on_attackby")
        assert {e.caller_path for e in edges} >= {
            "/obj/item/sword/proc/register_all",
        }
    finally:
        conn.close()

    # The registration itself is stored in the signals table.
    registers = rows(paths, "SELECT signal, handler_path FROM signals WHERE kind = 'register'")
    assert ("COMSIG_PARENT_ATTACKBY", "/obj/item/proc/on_attackby") in registers
    assert ("SIGNAL_MOVED", "/obj/item/sword/proc/on_moved") in registers
    emits = rows(paths, "SELECT signal FROM signals WHERE kind = 'emit'")
    assert ("COMSIG_PARENT_ATTACKBY",) in emits


def test_callbacks_and_timers_resolve_with_their_own_kind(tmp_path) -> None:
    paths = build_index(tmp_path, {"code/callbacks.dm": SIGNALS_SOURCE})

    # CALLBACK(src, PROC_REF(async_target)) resolves on the src chain.
    assert ("/mob/proc/async_target", "callback") in resolution(paths, "async_target")
    # GLOBAL_PROC_REF points at a global proc.
    assert ("/proc/global_helper", "callback") in resolution(paths, "/proc/global_helper")
    # The bare macros must no longer stop the graph as plain `macro` edges.
    raws = {row[0] for row in rows(paths, "SELECT callee_raw FROM calls")}
    assert "CALLBACK" not in raws
    assert "PROC_REF" not in raws
    assert "RegisterSignal" not in raws
    assert "SEND_SIGNAL" not in raws


def test_istype_narrowing_resolves_member_calls(tmp_path) -> None:
    paths = build_index(tmp_path, {"code/narrow.dm": SIGNALS_SOURCE})

    # `target` is untyped, but the istype blocks narrow it.
    assert ("/obj/item/proc/attack_self", "receiver") in resolution(paths, "target.attack_self")
    assert ("/mob/living/carbon/proc/timed_task", "receiver") in resolution(paths, "target.timed_task")

    # The narrowing is recorded with its block scope.
    narrowed = rows(paths, "SELECT name, type FROM narrowings")
    assert ("target", "/obj/item/sword") in narrowed
    assert ("target", "/mob/living/carbon") in narrowed


def test_negated_or_disjunctive_istype_does_not_narrow(tmp_path) -> None:
    source = (
        "/mob/living/carbon/proc/check(mob/user)\n"
        "\tvar/target = user\n"
        "\tif(!istype(target, /obj/item))\n"
        "\t\ttarget.attack_self()\n"
        "\tif(istype(target, /obj/item) || istype(target, /mob))\n"
        "\t\ttarget.attack_self()\n"
        "\treturn\n"
    )
    paths = build_index(tmp_path, {"code/neg.dm": source})

    assert rows(paths, "SELECT * FROM narrowings") == []
    # Without a narrowing the call falls back to the ambiguous name pool.
    assert resolution(paths, "target.attack_self")[0][1] != "receiver"


def test_signal_and_callback_edges_flow_into_callees_and_impact(tmp_path) -> None:
    paths = build_index(tmp_path, {"code/flow.dm": SIGNALS_SOURCE})
    conn = store.connect(paths.db_path)
    try:
        hits = [row for row in conn.execute(
            "SELECT id FROM symbols WHERE path = '/mob/living/carbon/proc/timed_task'"
        )]
        assert hits
        edges = callees(conn, hits[0][0])
        resolved = {edge.callee_path for edge in edges if edge.callee_path}
        assert "/mob/proc/async_target" in resolved
        assert "/proc/global_helper" in resolved

        # impact of the async target reaches the proc that scheduled it.
        node = impact(conn, "/mob/proc/async_target", max_depth=2)
        assert node is not None
        assert "/mob/living/carbon/proc/timed_task" in {
            child.symbol.path for child in node.children
        }
    finally:
        conn.close()


def test_resolve_all_is_idempotent_for_synthetic_edges(tmp_path) -> None:
    paths = build_index(tmp_path, {"code/idem.dm": SIGNALS_SOURCE})
    conn = store.connect(paths.db_path)
    try:
        resolve_all(conn)
        resolve_all(conn)
        count = conn.execute(
            "SELECT COUNT(*) FROM calls WHERE synthetic = 1"
        ).fetchone()[0]
        _once = conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        assert count == 1  # one emission, one handler
    finally:
        conn.close()

    # Re-indexing the same tree must not duplicate anything either.
    run_index(paths, quiet=True)
    assert rows(paths, "SELECT COUNT(*) FROM calls WHERE synthetic = 1") == [(1,)]


def test_explicit_proc_path_resolves_through_ancestors(conn: sqlite3.Connection) -> None:
    file_id = store.insert_file(conn, "code/test.dm", 100, "abc", 0.0)
    add_symbol(conn, file_id, "type", "/datum/thing")
    add_symbol(conn, file_id, "proc", "/datum/proc/on_hit", parent="/datum")
    store.insert_inherits(conn, file_id, [("/datum/thing", "/datum", 0)])

    caller = add_symbol(conn, file_id, "proc", "/datum/other/proc/go", parent="/datum/other")
    add_call(conn, file_id, caller, "/datum/thing/proc/on_hit")

    resolve_all(conn)
    row = conn.execute(
        "SELECT callee_path, resolution FROM calls WHERE callee_raw = '/datum/thing/proc/on_hit'"
    ).fetchone()
    # Only the base declaration exists; the reference still finds it.
    assert tuple(row) == ("/datum/proc/on_hit", "inherited")


GLOBAL_SIGNALS = """\
#define COMSIG_GLOB_STORM "!storm"
#define COMSIG_TRANSPORT_MOVED "!moved"
#define SEND_GLOBAL_SIGNAL(sigtype, arguments...) ( SEND_SIGNAL(SSdcs, sigtype, ##arguments) )
#define SEND_TRANSPORT_SIGNAL(sigtype, arguments...) ( SEND_SIGNAL(SStransport, sigtype, ##arguments) )

/obj/lamp/proc/on_storm()
\treturn

/obj/lamp/proc/on_moved()
\treturn

/obj/lamp/proc/listen()
\tRegisterSignal(SSdcs, COMSIG_GLOB_STORM, PROC_REF(on_storm))
\tRegisterSignal(SStransport, COMSIG_TRANSPORT_MOVED, PROC_REF(on_moved))

/proc/begin_storm(signal)
\tSEND_GLOBAL_SIGNAL(COMSIG_GLOB_STORM, 5)
\tSEND_GLOBAL_SIGNAL(get_signal(signal))

/proc/move_tram()
\tSEND_TRANSPORT_SIGNAL(COMSIG_TRANSPORT_MOVED)
"""


def test_global_and_transport_signals_reach_their_handlers(tmp_path) -> None:
    paths = build_index(tmp_path, {"code/signals.dm": GLOBAL_SIGNALS})

    assert rows(
        paths, "SELECT signal, target_raw, line FROM signals WHERE kind = 'emit' ORDER BY line"
    ) == [("COMSIG_GLOB_STORM", "SSdcs", 17), ("COMSIG_TRANSPORT_MOVED", "SStransport", 21)]
    assert _links(paths) == {
        ("/proc/begin_storm", "/obj/lamp/proc/on_storm"),
        ("/proc/move_tram", "/obj/lamp/proc/on_moved"),
    }
    # A signal that is not a constant keeps its call site.
    assert resolution(paths, "SEND_GLOBAL_SIGNAL") == [(None, "macro")]


def _links(paths: RepoPaths) -> set[tuple]:
    return set(
        rows(
            paths,
            "SELECT s.path, c.callee_path FROM calls c JOIN symbols s ON s.id = c.caller_symbol_id "
            "WHERE c.synthetic = 1",
        )
    )


PARAM_SIGNALS = """\
#define EMOTE_SPIN "spin"
#define COMSIG_EMOTED(key) "emoted_[key]"

/mob/proc/on_flip()
\treturn

/mob/proc/on_spin()
\treturn

/mob/proc/on_other()
\treturn

/mob/proc/listen(key)
\tRegisterSignal(src, COMSIG_EMOTED("flip"), PROC_REF(on_flip))
\tRegisterSignals(src, list(COMSIG_EMOTED( EMOTE_SPIN ), COMSIG_DEATH), PROC_REF(on_spin))
\tRegisterSignal(src, COMSIG_EMOTED(key), PROC_REF(on_other))

/mob/proc/emote(key)
\tSEND_SIGNAL(src, COMSIG_EMOTED(key))

/mob/proc/flip()
\tSEND_SIGNAL(src, COMSIG_EMOTED("flip"))

/mob/proc/spin()
\tSEND_SIGNAL(src, COMSIG_EMOTED("spin"))
"""


def test_signals_with_an_argument_link_when_the_arguments_can_match(tmp_path) -> None:
    paths = build_index(tmp_path, {"code/signals.dm": PARAM_SIGNALS})

    assert set(rows(paths, "SELECT signal, handler_path FROM signals WHERE kind = 'register'")) == {
        ('COMSIG_EMOTED("flip")', "/mob/proc/on_flip"),
        ("COMSIG_EMOTED(EMOTE_SPIN)", "/mob/proc/on_spin"),
        ("COMSIG_DEATH", "/mob/proc/on_spin"),
        ("COMSIG_EMOTED(key)", "/mob/proc/on_other"),
    }
    assert _links(paths) == {
        ("/mob/proc/emote", "/mob/proc/on_flip"),
        ("/mob/proc/emote", "/mob/proc/on_spin"),
        ("/mob/proc/emote", "/mob/proc/on_other"),
        ("/mob/proc/flip", "/mob/proc/on_flip"),
        ("/mob/proc/flip", "/mob/proc/on_other"),
        ("/mob/proc/spin", "/mob/proc/on_spin"),
        ("/mob/proc/spin", "/mob/proc/on_other"),
    }


def test_an_expression_is_not_a_signal_with_an_argument() -> None:
    assert _signal_name("COMSIG_A(x) + COMSIG_B(y)") is None
    assert _signal_name("get_signal(x)") is None
    assert _signal_name('COMSIG_A(")", f(x))') == 'COMSIG_A(")", f(x))'
    assert _signal_name("COMSIG_A(\n\tx,\n\ty)") == "COMSIG_A(x, y)"


TRAITS = """\
/mob/proc/on_floored()
\treturn

/mob/proc/on_unfloored()
\treturn

/mob/proc/on_any()
\treturn

/mob/proc/listen(trait)
\tRegisterSignal(src, SIGNAL_ADDTRAIT(TRAIT_FLOORED), PROC_REF(on_floored))
\tRegisterSignal(src, SIGNAL_REMOVETRAIT(TRAIT_FLOORED), PROC_REF(on_unfloored))
\tRegisterSignal(src, SIGNAL_ADDTRAIT(trait), PROC_REF(on_any))

/datum/proc/add_traits(list/traits, source)
\tfor(var/trait in traits)
\t\tADD_TRAIT(src, trait, source)

/mob/proc/fall()
\tADD_TRAIT(src, TRAIT_FLOORED, "fall")

/mob/proc/stand()
\tREMOVE_TRAIT(src, TRAIT_FLOORED, "fall")

/mob/proc/faint(mob/other)
\tother.add_traits(list(TRAIT_MUTE, TRAIT_FLOORED), "faint")

/mob/proc/mute()
\tADD_TRAIT(src, TRAIT_MUTE, "mute")
"""


def test_trait_changes_reach_the_handlers_of_that_trait(tmp_path) -> None:
    paths = build_index(tmp_path, {"code/traits.dm": TRAITS})

    assert _links(paths) == {
        ("/mob/proc/fall", "/mob/proc/on_floored"),
        ("/mob/proc/stand", "/mob/proc/on_unfloored"),
        ("/mob/proc/faint", "/mob/proc/on_floored"),
    }
    assert set(
        rows(paths, "SELECT signal, target_raw FROM signals WHERE kind = 'emit' AND line = 26")
    ) == {("SIGNAL_ADDTRAIT(TRAIT_MUTE)", "other"), ("SIGNAL_ADDTRAIT(TRAIT_FLOORED)", "other")}
    # The call to the proc itself stays.
    assert resolution(paths, "other.add_traits") == [("/datum/proc/add_traits", "receiver")]


def test_multi_signal_list_and_global_proc_ref_deduplication(tmp_path: Path) -> None:
    source = (
        "#define COMSIG_A \"a\"\n"
        "#define COMSIG_B \"b\"\n"
        "#define COMSIG_C \"c\"\n"
        "#define COMSIG_D \"d\"\n"
        "\n"
        "/proc/global_helper()\n"
        "\treturn\n"
        "\n"
        "/proc/arg_cb()\n"
        "\treturn\n"
        "\n"
        "/datum/thing/proc/on_sig()\n"
        "\treturn\n"
        "\n"
        "/datum/thing/proc/setup()\n"
        "\tRegisterSignal(src, list(COMSIG_A, COMSIG_B), PROC_REF(on_sig))\n"
        "\tRegisterSignals(src, list(COMSIG_C, COMSIG_D), GLOBAL_PROC_REF(global_helper))\n"
        "\taddtimer(CALLBACK(GLOBAL_PROC, GLOBAL_PROC_REF(global_helper)), 5)\n"
        "\taddtimer(CALLBACK(src, PROC_REF(on_sig), GLOBAL_PROC_REF(arg_cb)), 5)\n"
        "\tvar/cb = GLOBAL_PROC_REF(global_helper)\n"
        "\tSEND_SIGNAL(src, COMSIG_B)\n"
        "\tSEND_SIGNAL(src, COMSIG_D)\n"
    )
    paths = build_index(tmp_path, {"code/sigs.dm": source})

    conn = store.connect(paths.db_path)
    try:
        reg_signals = {
            (r["signal"], r["handler_path"])
            for r in conn.execute("SELECT signal, handler_path FROM signals WHERE kind = 'register'")
        }
        assert reg_signals == {
            ("COMSIG_A", "/datum/thing/proc/on_sig"),
            ("COMSIG_B", "/datum/thing/proc/on_sig"),
            ("COMSIG_C", "/proc/global_helper"),
            ("COMSIG_D", "/proc/global_helper"),
        }
        synthetic = {
            (r["callee_raw"], r["callee_path"])
            for r in conn.execute("SELECT callee_raw, callee_path FROM calls WHERE synthetic = 1")
        }
        assert ("COMSIG_B", "/datum/thing/proc/on_sig") in synthetic
        assert ("COMSIG_D", "/proc/global_helper") in synthetic

        # RegisterSignals line has only 1 'signal' edge (no duplicate 'callback' edge).
        reg_line_calls = conn.execute(
            "SELECT kind, callee_path FROM calls WHERE line = 17 AND synthetic = 0 AND kind != 'call'"
        ).fetchall()
        assert [(r["kind"], r["callee_path"]) for r in reg_line_calls] == [
            ("signal", "/proc/global_helper")
        ]

        # CALLBACK(GLOBAL_PROC, GLOBAL_PROC_REF(global_helper)) emits 1 callback edge, not 2.
        cb_line_calls = conn.execute(
            "SELECT kind, callee_path FROM calls WHERE line = 18 AND kind = 'callback'"
        ).fetchall()
        assert [(r["kind"], r["callee_path"]) for r in cb_line_calls] == [
            ("callback", "/proc/global_helper")
        ]

        # GLOBAL_PROC_REF as a non-handler argument and standalone var both remain indexed.
        arg_cb_calls = conn.execute(
            "SELECT kind, callee_path FROM calls WHERE line = 19 AND kind = 'callback' ORDER BY col"
        ).fetchall()
        assert [(r["kind"], r["callee_path"]) for r in arg_cb_calls] == [
            ("callback", "/datum/thing/proc/on_sig"),
            ("callback", "/proc/arg_cb"),
        ]
        standalone = conn.execute(
            "SELECT kind, callee_path FROM calls WHERE line = 20"
        ).fetchall()
        assert [(r["kind"], r["callee_path"]) for r in standalone] == [
            ("callback", "/proc/global_helper")
        ]
    finally:
        conn.close()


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
    handlers = {
        row["signal"]: row["handler_path"]
        for row in conn.execute("SELECT signal, handler_path FROM signals WHERE kind = 'register'")
    }
    assert handlers["COMSIG_NARROW"] == "/obj/item/sword/proc/on_hit"
    assert handlers["COMSIG_LOCAL"] == "/datum/a/proc/file_only"
    assert handlers["COMSIG_STALE"] is None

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


def test_callback_handler_composes_with_the_receiver(tmp_path: Path) -> None:
    source = (
        "/obj/machinery/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/turf/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/mob/living/proc/schedule()\n"
        "\tvar/obj/machinery/machine\n"
        "\taddtimer(CALLBACK(machine, PROC_REF(handler)), 5)\n"
        "\taddtimer(CALLBACK(machine, .handler), 5)\n"
        "\taddtimer(CALLBACK(machine, \"handler\"), 5)\n"
        "\treturn\n"
    )
    paths = build_index(tmp_path, {"code/cb.dm": source})

    # Every form composes to `machine.handler`, which resolves through the
    # var's declared type — a bare `handler` would be ambiguous (two procs).
    edges = resolution(paths, "machine.handler")
    assert len(edges) == 3
    assert all(path == "/obj/machinery/proc/handler" for path, _ in edges)
    # No bare-name edge is created for the handler.
    assert rows(paths, "SELECT * FROM calls WHERE callee_raw = 'handler'") == []


def test_ambiguous_signal_handler_is_not_linked(tmp_path: Path) -> None:
    source = (
        "#define COMSIG_AMBIG \"comsig_ambig\"\n"
        "#define COMSIG_SURE \"comsig_sure\"\n"
        "\n"
        "/obj/machinery/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/turf/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/proc/sure_handler()\n"
        "\treturn\n"
        "\n"
        "/datum/proc/register()\n"
        "\tRegisterSignal(src, COMSIG_AMBIG, PROC_REF(handler))\n"
        "\tRegisterSignal(src, COMSIG_SURE, PROC_REF(sure_handler))\n"
        "\tSEND_SIGNAL(src, COMSIG_AMBIG)\n"
        "\tSEND_SIGNAL(src, COMSIG_SURE)\n"
        "\treturn\n"
    )
    paths = build_index(tmp_path, {"code/amb.dm": source})

    # The ambiguous handler is recorded but not resolved to a path...
    registered = rows(
        paths, "SELECT signal, handler_path FROM signals WHERE kind = 'register'"
    )
    by_signal = dict(registered)
    assert by_signal["COMSIG_AMBIG"] is None
    assert by_signal["COMSIG_SURE"] == "/proc/sure_handler"

    # ...so its emission gets no synthetic edge, while the confident one does.
    synthetic = rows(
        paths,
        "SELECT callee_raw, callee_path, synthetic FROM calls WHERE synthetic = 1",
    )
    assert ("COMSIG_AMBIG", None, 1) not in synthetic
    assert ("COMSIG_SURE", "/proc/sure_handler", 1) in synthetic


def test_member_form_register_and_string_signal_alias(tmp_path: Path) -> None:
    source = (
        "#define COMSIG_HIT \"comsig_hit\"\n"
        "\n"
        "/datum/proc/on_hit()\n"
        "\treturn\n"
        "\n"
        "/datum/proc/register()\n"
        "\tsrc.RegisterSignal(COMSIG_HIT, PROC_REF(on_hit))\n"
        "\tSEND_SIGNAL(src, \"comsig_hit\")\n"
        "\treturn\n"
    )
    paths = build_index(tmp_path, {"code/member.dm": source})

    # The member-form macro is consumed, not stored as a plain call.
    raws = {row[0] for row in rows(paths, "SELECT callee_raw FROM calls")}
    assert not any("registersignal" in raw.lower() for raw in raws)

    # The registration edge to the handler exists.
    assert ("/datum/proc/on_hit", "signal") in resolution(paths, "on_hit")

    # The emission written as the string value reaches the macro-named
    # registration through the #define alias.
    synthetic = rows(
        paths,
        "SELECT callee_raw, callee_path FROM calls WHERE synthetic = 1",
    )
    assert ("comsig_hit", "/datum/proc/on_hit") in synthetic


def test_resolve_all_keeps_handler_links_on_rerun(tmp_path: Path) -> None:
    """Resolving twice changes nothing: handlers found with certainty stay."""
    source = (
        "#define COMSIG_X \"comsig_x\"\n"
        "\n"
        "/datum/proc/handler()\n"
        "\treturn\n"
        "\n"
        "/datum/proc/register()\n"
        "\tRegisterSignal(src, COMSIG_X, PROC_REF(handler))\n"
        "\tSEND_SIGNAL(src, COMSIG_X)\n"
        "\treturn\n"
    )
    paths = build_index(tmp_path, {"code/idem.dm": source})
    conn = store.connect(paths.db_path)
    try:
        resolve_all(conn)
        resolve_all(conn)
        conn.commit()
    finally:
        conn.close()
    assert rows(
        paths, "SELECT COUNT(*) FROM calls WHERE synthetic = 1"
    ) == [(1,)]
    assert rows(
        paths,
        "SELECT handler_path FROM signals WHERE kind = 'register'",
    ) == [("/datum/proc/handler",)]
