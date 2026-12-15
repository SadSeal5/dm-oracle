"""camelCase names and compound words reach natural-language queries."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from oracle import query, store
from oracle.config import RepoPaths
from oracle.indexer import run_index


def test_name_words_split_at_case_changes_and_underscores() -> None:
    assert store.name_words("RegisterSignal") == ["Register", "Signal"]
    assert store.name_words("dropItemToGround") == ["drop", "Item", "To", "Ground"]
    assert store.name_words("HTMLParser") == ["HTML", "Parser"]
    assert store.name_words("_AddComponent") == ["Add", "Component"]
    assert store.name_words("adjust_brute_loss") == ["adjust", "brute", "loss"]
    assert store.name_words("/datum/proc/GetComponent") == ["datum", "proc", "Get", "Component"]


def test_camel_words_add_only_what_the_tokenizer_keeps_joined() -> None:
    assert store.camel_words("/datum/proc/RegisterSignal") == "Register Signal"
    # unicode61 already splits snake_case, so nothing is added and bm25
    # term counts for those names do not change.
    assert store.camel_words("/mob/living/proc/adjust_brute_loss") == ""
    assert store.camel_words("Knockdown") == ""


def test_compounds_join_nearby_query_words() -> None:
    compounds = query._compounds(["knock", "mob", "down", "floor"])
    assert compounds["knockdown"] == ("knock", "down")
    assert "mobfloor" in compounds
    # Pairs further apart than the span are not joined.
    assert "knockfloor" not in compounds


def _add(conn: sqlite3.Connection, file_id: int, path: str, body: str = "", doc: str = "") -> None:
    name = path.rsplit("/", 1)[-1]
    parent = path.split("/proc/", 1)[0]
    (symbol_id,) = store.insert_symbols(
        conn,
        [store.SymbolRow(file_id, "proc", path, name, parent, f"{name}()", 1, 2, 0, 0, doc=doc)],
    )
    store.insert_fts(conn, symbol_id, path, name, f"{name}()", doc, body)


def test_fts_finds_a_camelcase_name_by_its_words(conn: sqlite3.Connection) -> None:
    file_id = store.insert_file(conn, "code/datum.dm", 10, "abc", 0.0)
    _add(conn, file_id, "/datum/proc/RegisterSignal")
    _add(conn, file_id, "/datum/proc/unrelated", body="return")
    conn.commit()
    results = query.search_text(conn, "register signal")
    assert [hit.path for hit, _snippet in results] == ["/datum/proc/RegisterSignal"]


def test_hybrid_search_ranks_camelcase_and_compound_names(conn: sqlite3.Connection) -> None:
    file_id = store.insert_file(conn, "code/mob.dm", 10, "abc", 0.0)
    _add(conn, file_id, "/datum/proc/RegisterSignal")
    _add(conn, file_id, "/datum/component/signal_relay/proc/relay", body="RegisterSignal(src)")
    _add(conn, file_id, "/mob/living/proc/Knockdown")
    _add(conn, file_id, "/mob/living/proc/fall_over", body="Knockdown(20)")
    conn.commit()
    assert query.hybrid_search(conn, "register a signal")[0].path == "/datum/proc/RegisterSignal"
    assert query.hybrid_search(conn, "knock a mob down")[0].path == "/mob/living/proc/Knockdown"


def test_full_text_evidence_survives_a_single_path_word(conn: sqlite3.Connection) -> None:
    # A path word used to switch the full-text bonus off entirely, so the
    # proc whose doc says exactly what was asked lost to any name sharing
    # one query word. The stronger of the two signals now counts.
    file_id = store.insert_file(conn, "code/shuttle.dm", 10, "abc", 0.0)
    _add(conn, file_id, "/atom/movable/proc/after_shuttle_move",
         doc="Called on atoms after everything has been moved")
    _add(conn, file_id, "/atom/proc/after_attack")
    conn.commit()
    hits = query.hybrid_search(conn, "called on atoms after everything has been moved")
    assert hits[0].path == "/atom/movable/proc/after_shuttle_move"


def test_indexed_camelcase_proc_is_found_by_its_words(tmp_path: Path) -> None:
    (tmp_path / "turf.dm").write_text(
        "/turf/proc/ScrapeAway(amount)\n"
        "\treturn amount\n"
        "\n"
        "/turf/proc/scrub()\n"
        "\treturn\n",
        encoding="utf-8",
    )
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        hits = query.hybrid_search(conn, "scrape away a turf")
        assert hits[0].path == "/turf/proc/ScrapeAway"
        fts = [hit.path for hit, _ in query.search_text(conn, "scrape", promote=False)]
        assert fts == ["/turf/proc/ScrapeAway"]
    finally:
        conn.close()


def test_stem_brings_word_forms_together() -> None:
    assert query._stem("picked") == "pick"
    assert query._stem("mixtures") == "mixture"
    assert query._stem("burning") == "burn"
    assert query._stem("stopped") == "stop"
    assert query._stem("reagents") == "reagent"
    assert query._stem("entries") == "entry"
    assert query._stem("gas") == "gas"
    assert query._stem("class") == "class"


def test_doc_comment_words_count_toward_the_path_match(conn: sqlite3.Connection) -> None:
    # Two path words shared with the question ("holder", "reagents") used to
    # beat the proc whose doc comment says what was asked. Query words found
    # only in the doc comment now count, at a discount, next to path words.
    file_id = store.insert_file(conn, "code/reagents.dm", 10, "abc", 0.0)
    _add(conn, file_id, "/datum/reagents/proc/trans_to",
         doc="Transfer some stuff from this holder to a target object")
    _add(conn, file_id, "/datum/component/ingredients_holder/proc/handle_reagents")
    conn.commit()
    hits = query.hybrid_search(conn, "transfer reagents from one holder to another")
    assert hits[0].path == "/datum/reagents/proc/trans_to"

