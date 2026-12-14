"""Check the context bundle token estimate against real tokenizers.

Packs a bundle per eval question at a few budgets and counts the rendered
Markdown with each tokenizer given:

    python evals/measure_tokens.py --repo /path/to/tgstation \
        --tiktoken cl100k_base --hf-tokenizer path/to/tokenizer.json

``--tiktoken`` needs the ``tiktoken`` package and ``--hf-tokenizer`` needs
``tokenizers``; neither is a dm-oracle dependency. Each line reports the median
characters per token and how far the real count lands from the budget. Use it
to choose ``ORACLE_CHARS_PER_TOKEN`` for the model that reads the bundles: a
value at or below the measured median keeps most bundles within budget.
"""

from __future__ import annotations

import argparse
import statistics
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from oracle import context, store  # noqa: E402
from oracle import eval as eval_mod  # noqa: E402
from oracle.config import RepoPaths  # noqa: E402


def _counters(args: argparse.Namespace) -> dict[str, Callable[[str], int]]:
    counters: dict[str, Callable[[str], int]] = {}
    for name in args.tiktoken:
        import tiktoken

        encoding = tiktoken.get_encoding(name)
        counters[name] = lambda text, enc=encoding: len(enc.encode(text, disallowed_special=()))
    for path in args.hf_tokenizer:
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_file(path)
        counters[Path(path).stem] = lambda text, tok=tokenizer: len(tok.encode(text).ids)
    return counters


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, required=True, help="An indexed repository.")
    parser.add_argument(
        "--questions",
        type=Path,
        nargs="+",
        default=[ROOT / "evals" / "ss13_dev.json", ROOT / "evals" / "ss13.json"],
    )
    parser.add_argument("--every", type=int, default=3, help="Use every Nth question.")
    parser.add_argument("--budgets", type=int, nargs="+", default=[2000, 6000, 12000])
    parser.add_argument("--tiktoken", nargs="*", default=[], help="tiktoken encoding names.")
    parser.add_argument("--hf-tokenizer", nargs="*", default=[], help="tokenizer.json files.")
    args = parser.parse_args()

    counters = _counters(args)
    if not counters:
        parser.error("give at least one --tiktoken encoding or --hf-tokenizer file")

    paths = RepoPaths.discover(args.repo)
    questions = []
    for path in args.questions:
        questions.extend(eval_mod.load_questions(path)[:: max(1, args.every)])

    bundles: list[tuple[int, str]] = []
    conn = store.connect(paths.db_path)
    try:
        for budget in args.budgets:
            for question in questions:
                bundle = context.build_query_context(conn, paths.root, question.query, budget=budget)
                bundles.append((budget, bundle.render()))
    finally:
        conn.close()

    print(
        f"{len(bundles)} bundles, estimate {context.chars_per_token():.2f} chars/token "
        f"(ORACLE_CHARS_PER_TOKEN overrides)"
    )
    for name, count in counters.items():
        tokens = [(budget, text, count(text)) for budget, text in bundles]
        per_token = statistics.median(len(text) / n for _, text, n in tokens)
        cells = [f"{name}: {per_token:.2f} chars/token"]
        for budget in args.budgets:
            ratios = [n / b for b, _, n in tokens if b == budget]
            cells.append(f"{budget}: real/budget median {statistics.median(ratios):.2f} max {max(ratios):.2f}")
        over = sum(n > budget for budget, _, n in tokens)
        cells.append(f"over budget {over}/{len(tokens)}")
        print(" | ".join(cells))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
