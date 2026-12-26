from __future__ import annotations

import sqlite3

from helpers import add_call, add_symbol
from oracle import store
from oracle.config import RepoPaths
from oracle.indexer import run_index
from oracle.parser.calls import _signal_name
from oracle.query import callers, callees, impact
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


def _indexed(tmp_path, files: dict[str, str]) -> RepoPaths:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths


def _rows(paths: RepoPaths, sql: str, params: tuple = ()) -> list[tuple]:
    conn = store.connect(paths.db_path)
    try:
        return [tuple(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def _resolution(paths: RepoPaths, raw: str) -> list[tuple[str | None, str]]:
    return _rows(
        paths,
        "SELECT callee_path, resolution FROM calls WHERE callee_raw = ?",
        (raw,),
    )


def test_register_signal_links_handler_into_the_graph(tmp_path) -> None:
    paths = _indexed(tmp_path, {"code/signals.dm": SIGNALS_SOURCE})

    # The registration edge: the registering proc reaches its handler.
    assert ("/obj/item/proc/on_attackby", "signal") in _resolution(paths, "on_attackby")
    assert ("/obj/item/sword/proc/on_moved", "signal") in _resolution(paths, "/obj/item/sword/proc/on_moved")

    # The emission is linked to the handler through the signal constant.
    synthetic = _rows(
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
    registers = _rows(paths, "SELECT signal, handler_path FROM signals WHERE kind = 'register'")
    assert ("COMSIG_PARENT_ATTACKBY", "/obj/item/proc/on_attackby") in registers
    assert ("SIGNAL_MOVED", "/obj/item/sword/proc/on_moved") in registers
    emits = _rows(paths, "SELECT signal FROM signals WHERE kind = 'emit'")
    assert ("COMSIG_PARENT_ATTACKBY",) in emits


def test_callbacks_and_timers_resolve_with_their_own_kind(tmp_path) -> None:
    paths = _indexed(tmp_path, {"code/callbacks.dm": SIGNALS_SOURCE})

    # CALLBACK(src, PROC_REF(async_target)) resolves on the src chain.
    assert ("/mob/proc/async_target", "callback") in _resolution(paths, "async_target")
    # GLOBAL_PROC_REF points at a global proc.
    assert ("/proc/global_helper", "callback") in _resolution(paths, "/proc/global_helper")
    # The bare macros must no longer stop the graph as plain `macro` edges.
    raws = {row[0] for row in _rows(paths, "SELECT callee_raw FROM calls")}
    assert "CALLBACK" not in raws
    assert "PROC_REF" not in raws
    assert "RegisterSignal" not in raws
    assert "SEND_SIGNAL" not in raws


def test_istype_narrowing_resolves_member_calls(tmp_path) -> None:
    paths = _indexed(tmp_path, {"code/narrow.dm": SIGNALS_SOURCE})

    # `target` is untyped, but the istype blocks narrow it.
    assert ("/obj/item/proc/attack_self", "receiver") in _resolution(paths, "target.attack_self")
    assert ("/mob/living/carbon/proc/timed_task", "receiver") in _resolution(paths, "target.timed_task")

    # The narrowing is recorded with its block scope.
    rows = _rows(paths, "SELECT name, type, start_line, end_line FROM narrowings")
    assert ("target", "/obj/item/sword") in [(r[0], r[1]) for r in rows]
    assert ("target", "/mob/living/carbon") in [(r[0], r[1]) for r in rows]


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
    paths = _indexed(tmp_path, {"code/neg.dm": source})

    assert _rows(paths, "SELECT * FROM narrowings") == []
    # Without a narrowing the call falls back to the ambiguous name pool.
    assert _resolution(paths, "target.attack_self")[0][1] != "receiver"


def test_signal_and_callback_edges_flow_into_callees_and_impact(tmp_path) -> None:
    paths = _indexed(tmp_path, {"code/flow.dm": SIGNALS_SOURCE})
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
    paths = _indexed(tmp_path, {"code/idem.dm": SIGNALS_SOURCE})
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
    rows = _rows(paths, "SELECT COUNT(*) FROM calls WHERE synthetic = 1")
    assert rows == [(1,)]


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
    paths = _indexed(tmp_path, {"code/signals.dm": GLOBAL_SIGNALS})

    assert _rows(
        paths, "SELECT signal, target_raw, line FROM signals WHERE kind = 'emit' ORDER BY line"
    ) == [("COMSIG_GLOB_STORM", "SSdcs", 17), ("COMSIG_TRANSPORT_MOVED", "SStransport", 21)]
    assert _links(paths) == {
        ("/proc/begin_storm", "/obj/lamp/proc/on_storm"),
        ("/proc/move_tram", "/obj/lamp/proc/on_moved"),
    }
    # A signal that is not a constant keeps its call site.
    assert _resolution(paths, "SEND_GLOBAL_SIGNAL") == [(None, "macro")]


def _links(paths: RepoPaths) -> set[tuple]:
    return set(
        _rows(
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
    paths = _indexed(tmp_path, {"code/signals.dm": PARAM_SIGNALS})

    assert set(_rows(paths, "SELECT signal, handler_path FROM signals WHERE kind = 'register'")) == {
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
    paths = _indexed(tmp_path, {"code/traits.dm": TRAITS})

    assert _links(paths) == {
        ("/mob/proc/fall", "/mob/proc/on_floored"),
        ("/mob/proc/stand", "/mob/proc/on_unfloored"),
        ("/mob/proc/faint", "/mob/proc/on_floored"),
    }
    assert set(
        _rows(paths, "SELECT signal, target_raw FROM signals WHERE kind = 'emit' AND line = 26")
    ) == {("SIGNAL_ADDTRAIT(TRAIT_MUTE)", "other"), ("SIGNAL_ADDTRAIT(TRAIT_FLOORED)", "other")}
    # The call to the proc itself stays.
    assert _resolution(paths, "other.add_traits") == [("/datum/proc/add_traits", "receiver")]
