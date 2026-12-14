"""Retrieval evaluation harness.

A small gold set of questions with expected symbol paths. It is intentionally
cheap to extend: add a JSON file with ``{"query", "expect", "mode"}`` entries
and point ``oracle eval`` at it.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import embed, query
from .context import build_query_context


@dataclass
class Question:
    query: str
    expect: list[str]
    mode: str = "text"


@dataclass
class Result:
    question: Question
    ranked: list[str]
    rank: int | None

    @property
    def hit(self) -> bool:
        return self.rank is not None


@dataclass
class EvalReport:
    results: list[Result] = field(default_factory=list)
    k: int = 5

    def by_mode(self, mode: str) -> "EvalReport":
        return EvalReport(
            results=[result for result in self.results if result.question.mode == mode],
            k=self.k,
        )

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def hits(self) -> int:
        return sum(1 for result in self.results if result.hit)

    @property
    def recall_at_k(self) -> float:
        return self.hits / self.total if self.total else 0.0

    @property
    def mrr(self) -> float:
        if not self.total:
            return 0.0
        return sum(1.0 / result.rank for result in self.results if result.rank) / self.total

    @property
    def top1(self) -> float:
        if not self.total:
            return 0.0
        return sum(1 for result in self.results if result.rank == 1) / self.total


def load_questions(path: str | Path) -> list[Question]:
    """Load the gold set, turning malformed input into a readable error."""
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON ({exc.msg} at line {exc.lineno})") from exc
    if not isinstance(data, list):
        raise ValueError("expected a JSON array of questions")
    questions: list[Question] = []
    for index, item in enumerate(data, 1):
        if not isinstance(item, dict) or "query" not in item or "expect" not in item:
            raise ValueError(f"question {index} needs 'query' and 'expect'")
        if not isinstance(item["expect"], list):
            raise ValueError(f"question {index}: 'expect' must be a list")
        mode = str(item.get("mode", "text"))
        if mode not in {"text", "symbol"}:
            # A typo like "symbo" would silently run as a text query and make
            # the recall number meaningless.
            raise ValueError(
                f"question {index}: 'mode' must be 'text' or 'symbol' (got {mode!r})"
            )
        questions.append(
            Question(
                query=str(item["query"]),
                expect=[str(path) for path in item["expect"]],
                mode=mode,
            )
        )
    return questions


def run_eval(
    conn: sqlite3.Connection,
    questions: list[Question],
    k: int = 5,
    semantic: bool = False,
) -> EvalReport:
    report = EvalReport(k=k)
    for question in questions:
        if question.mode == "symbol":
            ranked = [hit.path for hit in query.find(conn, question.query, limit=k * 4)]
        elif semantic:
            ranked = [
                hit.path
                for hit in embed.hybrid_semantic_search(conn, question.query, limit=k * 4)
            ]
        else:
            ranked = [hit.path for hit in query.hybrid_search(conn, question.query, limit=k * 4)]

        top_k = ranked[:k]
        rank = None
        for index, path in enumerate(top_k, 1):
            if path in question.expect:
                rank = index
                break
        report.results.append(Result(question=question, ranked=top_k, rank=rank))
    return report


@dataclass
class ContextResult:
    question: Question
    found: list[str]
    blocks: int
    tokens: int

    @property
    def missed(self) -> list[str]:
        return [path for path in self.question.expect if path not in self.found]


@dataclass
class ContextReport:
    budget: int
    results: list[ContextResult] = field(default_factory=list)

    @property
    def expected(self) -> int:
        return sum(len(result.question.expect) for result in self.results)

    @property
    def found(self) -> int:
        return sum(len(result.found) for result in self.results)

    @property
    def recall(self) -> float:
        return self.found / self.expected if self.expected else 0.0


def run_context_eval(
    conn: sqlite3.Connection,
    root: Path,
    questions: list[Question],
    budget: int,
) -> ContextReport:
    """Context recall: how many expected symbols land inside the packed bundle.

    Retrieval (``run_eval``) asks whether the right symbol ranks high. This asks
    the question an agent actually has: is it inside the token budget it gets?
    A bundle is packed per question with the same budget ``oracle context``
    would use.
    """
    report = ContextReport(budget=budget)
    for question in questions:
        bundle = build_query_context(conn, root, question.query, budget=budget)
        packed = {block.symbol.path for block in bundle.blocks}
        found = [path for path in question.expect if path in packed]
        report.results.append(
            ContextResult(
                question=question,
                found=found,
                blocks=len(bundle.blocks),
                tokens=bundle.tokens,
            )
        )
    return report


def missing_expected(
    conn: sqlite3.Connection,
    questions: list[Question],
) -> list[tuple[str, str]]:
    """(query, path) pairs whose expected symbol is not in the index at all.

    Such a question can never score, so a low recall on it says nothing about
    retrieval. Reporting them keeps a stale gold set from looking like a
    ranking problem.
    """
    present: dict[str, bool] = {}
    missing: list[tuple[str, str]] = []
    for question in questions:
        for path in question.expect:
            if path not in present:
                present[path] = conn.execute(
                    "SELECT 1 FROM symbols WHERE path = ? LIMIT 1", (path,)
                ).fetchone() is not None
            if not present[path]:
                missing.append((question.query, path))
    return missing
