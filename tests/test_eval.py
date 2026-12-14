from __future__ import annotations

import json
from pathlib import Path

import pytest

from oracle import store
from oracle.eval import load_questions


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "questions.json"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_a_valid_file(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        json.dumps([{"query": "explosion", "expect": ["/proc/explosion"]}]),
    )
    questions = load_questions(path)
    assert questions[0].query == "explosion"
    assert questions[0].mode == "text"


def test_invalid_json_is_a_value_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not valid JSON"):
        load_questions(_write(tmp_path, "{not json"))


def test_non_list_payload_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="JSON array"):
        load_questions(_write(tmp_path, '{"query": "x"}'))


def test_missing_keys_are_reported_with_the_index(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="question 1"):
        load_questions(_write(tmp_path, '[{"query": "x"}]'))


def test_expect_must_be_a_list(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be a list"):
        load_questions(_write(tmp_path, '[{"query": "x", "expect": "y"}]'))


def test_unknown_mode_is_rejected(tmp_path: Path) -> None:
    # A typo would silently run as a text query and skew the recall number.
    with pytest.raises(ValueError, match="'mode' must be"):
        load_questions(
            _write(tmp_path, '[{"query": "x", "expect": [], "mode": "symbo"}]')
        )


def test_symbol_mode_is_kept(tmp_path: Path) -> None:
    questions = load_questions(
        _write(tmp_path, '[{"query": "explosion", "expect": [], "mode": "symbol"}]')
    )
    assert questions[0].mode == "symbol"


def test_missing_file_raises_oserror(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        load_questions(tmp_path / "nope.json")


def test_doc_derived_gold_set_loads() -> None:
    root = Path(__file__).resolve().parents[1]
    questions = load_questions(root / "evals" / "ss13_docs.json")
    assert len(questions) >= 50
    assert all(q.mode == "text" and len(q.expect) == 1 for q in questions)


def test_context_recall_counts_expected_symbols_in_the_bundle(tmp_path: Path) -> None:
    from oracle import eval as eval_mod
    from oracle.config import RepoPaths
    from oracle.indexer import run_index

    (tmp_path / "a.dm").write_text(
        "/obj/item/proc/attack_self()\n\treturn 0\n\n/obj/item/proc/other()\n\treturn 1\n",
        encoding="utf-8",
    )
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        questions = [
            eval_mod.Question(query="attack_self", expect=["/obj/item/proc/attack_self"], mode="symbol"),
            eval_mod.Question(query="attack_self", expect=["/nope/proc/missing"], mode="symbol"),
        ]
        report = eval_mod.run_context_eval(conn, tmp_path, questions, budget=6000)
        assert report.expected == 2
        assert report.found == 1
        assert report.recall == 0.5
        assert report.results[1].missed == ["/nope/proc/missing"]
    finally:
        conn.close()


def test_missing_expected_reports_only_absent_symbols(tmp_path: Path) -> None:
    from oracle import eval as eval_mod
    from oracle.config import RepoPaths
    from oracle.indexer import run_index

    (tmp_path / "a.dm").write_text("/obj/item/proc/attack_self()\n\treturn 0\n", encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        questions = [
            eval_mod.Question(query="a", expect=["/obj/item/proc/attack_self"], mode="symbol"),
            eval_mod.Question(query="b", expect=["/gone/proc/old_name"], mode="symbol"),
            eval_mod.Question(query="c", expect=["/gone/proc/old_name"], mode="symbol"),
        ]
        assert eval_mod.missing_expected(conn, questions) == [
            ("b", "/gone/proc/old_name"),
            ("c", "/gone/proc/old_name"),
        ]
    finally:
        conn.close()
