from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle import query, rank, store
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import ensure_fresh, run_index

JAUNTER = """\
/obj/machinery/power/bluespace_tap
\tname = "Bluespace harvester"

/// Hands out a reward and takes its price from the stored points
/obj/machinery/power/bluespace_tap/proc/produce(key)
\treturn key

/obj/item/checker
\tname = "checker"

/obj/item/checker/proc/check_user_item(mob/user, obj/item/item)
\treturn user

/obj/item/checker/proc/check_item_for_user(mob/user, obj/item/item)
\treturn item

/obj/item/jaunter/proc/activate(mob/user)
\treturn user
"""

OVERRIDES = """\
/mob/living/proc/ignite_mob()
\treturn

/mob/living/carbon/ignite_mob()
\treturn

/mob/living/carbon/human/ignite_mob()
\treturn
"""


def _index(root: Path, **files: str) -> RepoPaths:
    for name, text in files.items():
        (root / f"{name}.dm").write_text(text, encoding="utf-8")
    paths = RepoPaths.discover(root)
    run_index(paths, quiet=True)
    return paths


def _search(paths: RepoPaths, text: str, limit: int = 5) -> list[str]:
    conn = store.connect_readonly(paths.db_path)
    try:
        return [hit.path for hit in query.hybrid_search(conn, text, limit=limit)]
    finally:
        conn.close()


@pytest.mark.parametrize(
    "words",
    [("explodes", "exploded", "exploding"), ("stop", "stopped", "stopping"), ("body", "bodies"), ("charge", "charging")],
)
def test_stem_brings_inflections_together(words: tuple[str, ...]) -> None:
    assert len({rank.stem(word) for word in words}) == 1


def test_stem_leaves_short_words_and_numbers_alone() -> None:
    assert [rank.stem(word) for word in ("gas", "bus", "2048")] == ["gas", "bus", "2048"]


def test_question_terms_split_identifiers_and_drop_filler() -> None:
    assert rank.question_terms("how does dropItemToGround work") == ["drop", "item", "ground"]
    # A question of filler words only still searches for something.
    assert rank.question_terms("what is it") == ["what", "is", "it"]


def test_one_rare_word_beats_several_common_ones(tmp_path: Path) -> None:
    # Rarity needs a corpus: 40 procs share the common words, one has the rare one.
    common = "".join(f"/obj/item/tool{n}/proc/check_user(mob/user)\n\treturn user\n\n" for n in range(40))
    paths = _index(tmp_path, a=JAUNTER, b=common)
    assert _search(paths, "check if a user has the jaunter")[0] == "/obj/item/jaunter/proc/activate"


def test_in_game_name_of_the_type_finds_its_proc(tmp_path: Path) -> None:
    paths = _index(tmp_path, a=JAUNTER)
    assert _search(paths, "buy something from the harvester")[0] == "/obj/machinery/power/bluespace_tap/proc/produce"


def test_proc_that_introduces_a_name_goes_before_its_overrides(tmp_path: Path) -> None:
    paths = _index(tmp_path, a=OVERRIDES)
    assert _search(paths, "ignite a carbon human mob")[0] == "/mob/living/proc/ignite_mob"


def test_search_rows_follow_edits_and_deletions(tmp_path: Path) -> None:
    paths = _index(tmp_path, a=JAUNTER, b=OVERRIDES)
    (tmp_path / "a.dm").write_text(JAUNTER.replace("harvester", "siphoner"), encoding="utf-8")
    (tmp_path / "b.dm").unlink()
    ensure_fresh(paths)
    assert "/obj/machinery/power/bluespace_tap/proc/produce" in _search(paths, "buy from siphoner")
    conn = store.connect_readonly(paths.db_path)
    try:
        assert rank.search(conn, "harvester", 5) == []
        assert rank.search(conn, "ignite", 5) == []
        orphans = conn.execute(
            "SELECT COUNT(*) FROM search_fts WHERE rowid NOT IN (SELECT id FROM symbols)"
        ).fetchone()[0]
        assert orphans == 0
    finally:
        conn.close()


def test_cli_search_ranks_questions_unless_told_otherwise(tmp_path: Path) -> None:
    paths = _index(tmp_path, a=JAUNTER)
    question = "buy something from the harvester"

    def run(*args: str) -> str:
        return CliRunner().invoke(app, ["-r", str(paths.root), "search", *args]).output

    assert "bluespace_tap/proc/produce" in run(question)
    # Only the type and its var hold the word itself.
    assert "bluespace_tap/proc/produce" not in run(question, "--full-text")


def test_search_handles_empty_and_unknown_text(tmp_path: Path) -> None:
    paths = _index(tmp_path, a=JAUNTER)
    conn = store.connect_readonly(paths.db_path)
    try:
        assert rank.search(conn, "?!", 5) == []
        assert rank.search(conn, "zzyzx quux", 5) == []
        assert rank.search(conn, "jaunter", 0) == []
        # Quotes and FTS operators are plain words here.
        assert rank.search(conn, 'jaunter" OR NEAR(', 5)
    finally:
        conn.close()
