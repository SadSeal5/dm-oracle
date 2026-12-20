from __future__ import annotations

import sqlite3

from helpers import add_symbol
from oracle import query, store


def test_expand_replaces_damage_phrase_with_code_spelling() -> None:
    assert query.expand_query("add suffocation damage to a mob") == "add oxy loss to a mob"
    assert query.expand_query("change toxin damage on a mob") == "change tox loss on a mob"
    assert query.expand_query("burn damage adjustment") == "fire loss adjustment"


def test_expand_keeps_text_without_glossary_terms() -> None:
    text = "machine sits in its area"
    assert query.expand_query(text) == text


def test_suffocation_question_finds_adjust_oxy_loss() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    store.init_schema(conn)
    file_id = store.insert_file(conn, "code/mob.dm", 100, "abc", 0.0)
    add_symbol(conn, file_id, "proc", "/mob/living/proc/adjust_oxy_loss", parent="/mob/living", start_line=1, end_line=3)
    add_symbol(conn, file_id, "proc", "/mob/living/proc/apply_damage", parent="/mob/living", start_line=4, end_line=6)
    add_symbol(conn, file_id, "proc", "/mob/living/proc/on_damage_loss", parent="/mob/living", start_line=7, end_line=9)
    hits = [hit.path for hit in query.hybrid_search(conn, "add suffocation damage to a mob", limit=5)]
    conn.close()
    assert "/mob/living/proc/adjust_oxy_loss" in hits


def test_expand_maps_brute_oxygen_and_stamina_damage() -> None:
    assert query.expand_query("brute damage to a limb") == "brute loss to a limb"
    assert query.expand_query("oxygen damage taken") == "oxy loss taken"
    assert query.expand_query("how much stamina damage") == "how much stamina loss"


def test_add_synonyms_appends_code_words_for_common_verbs() -> None:
    assert query.add_synonyms("combine two gas mixtures") == "combine two gas mixtures merge"
    assert query.add_synonyms("empty all reagents") == "empty all reagents clear"
    assert query.add_synonyms("machine draws power") == "machine draws power"


def test_inflection_bases_cover_common_endings() -> None:
    assert "steal" in query._inflection_bases("steals")
    assert "switch" in query._inflection_bases("switched")
    assert "pick" in query._inflection_bases("picking")


def test_compound_joins_inflected_query_words() -> None:
    # "laws" + "sync" names `lawsync`; "states" + "laws" names `statelaws`.
    assert "lawsync" in query._compounds(["laws", "sync"])
    assert "statelaws" in query._compounds(["states", "laws"])


def test_path_word_prefix_matches_longer_code_word() -> None:
    # "machine" is a prefix of the `machinery` path segment.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    store.init_schema(conn)
    file_id = store.insert_file(conn, "code/machinery.dm", 100, "abc", 0.0)
    add_symbol(conn, file_id, "proc", "/obj/machinery/proc/powered", parent="/obj/machinery", start_line=1, end_line=3)
    add_symbol(conn, file_id, "proc", "/obj/item/proc/powered", parent="/obj/item", start_line=4, end_line=6)
    hits = [hit.path for hit in query.hybrid_search(conn, "is this machine powered", limit=5)]
    conn.close()
    assert hits[0] == "/obj/machinery/proc/powered"


def test_expand_maps_touching_power_and_out_of_phrases() -> None:
    assert query.expand_query("reagent touching a mob") == "reagent expose a mob"
    assert query.expand_query("machine draws power") == "machine use energy"
    assert query.expand_query("take gas out of a mixture") == "take gas remove a mixture"


def test_expand_maps_generic_code_words_for_common_phrases() -> None:
    assert query.expand_query("cut off a limb") == "dismember a limb"
    assert query.expand_query("melee hit") == "attack hit"
    assert query.expand_query("open a tgui window") == "open a ui interact"


def test_joined_name_matches_multi_word_query_exactly() -> None:
    # "attack atom" joined is the name `attack_atom`, so it outranks a proc
    # that only shares both words in its path.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    store.init_schema(conn)
    file_id = store.insert_file(conn, "code/atoms.dm", 100, "abc", 0.0)
    add_symbol(conn, file_id, "proc", "/atom/proc/attack_ai", parent="/atom", start_line=1, end_line=3)
    add_symbol(conn, file_id, "proc", "/obj/item/proc/attack_atom", parent="/obj/item", start_line=4, end_line=6)
    hits = [hit.path for hit in query.hybrid_search(conn, "attack atom", limit=5)]
    conn.close()
    assert hits[0] == "/obj/item/proc/attack_atom"
