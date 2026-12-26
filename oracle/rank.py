"""Ranking for natural-language questions.

`query.hybrid_search` was built for identifiers: it counts how many question
words a path holds, each word worth the same. In a real question most words are
common ones ("check", "user", "item"), and one or two rare words name the thing
("jaunter"). This module scores with BM25F instead: a rare word outweighs
several common ones, a match in the name outweighs one in the body, and long
bodies are discounted.

Each proc, verb and type, and each documented var, has one row in `search_fts`.
Next to its own text the row holds the in-game name and the doc comment of its
type ("Bluespace harvester" for `/obj/machinery/power/bluespace_tap`), because
people ask about things by the name the game shows. That context comes from the
same file only, so re-indexing one file never leaves another file's rows stale.

The weights were set on questions of their own, never on the test set they were judged with.
The score is flat around them: halving or doubling any one of them moves recall
by a few questions at most, so they are kept as round numbers.
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Sequence
from functools import lru_cache

from .parser import MACRO_BODY_FLAG, ParsedSymbol

FIELDS = ("name", "owner", "label", "args", "doc", "type_doc", "body")

# BM25F, in FIELDS order: the weight of a match, how strongly a long field is
# discounted (0 = not at all, 1 = fully), and the length that counts as normal.
WEIGHTS = (2.5, 3.0, 2.0, 1.0, 3.0, 1.0, 0.4)
LENGTH_DISCOUNT = (0.3, 0.5, 0.3, 0.3, 0.6, 0.8, 0.8)
NORMAL_LENGTH = (2.0, 4.0, 1.5, 2.5, 5.0, 5.5, 40.0)
SATURATION = 1.0

NAME_PRECISION = 1.5  # times the share of the name's words that the question has
CALLERS = 0.3  # per log(1 + callers): widely called procs are asked about more
OVERRIDE_PENALTY = 2.0  # the proc that introduces a name goes before its overrides
DEPTH_PENALTY = 0.25  # per path segment: basic types go before their subtypes
KIND_PENALTY = 3.0  # types and vars rank below procs
MACRO_PENALTY = 2.0  # a macro-declared proc has a generated name

POOL = 400  # rows that full-text search hands to the scorer
MAX_TERMS = 24
TYPE_DOC_CHARS = 600
_CHUNK = 500  # SQLite builds before 3.32 cap a statement at 999 variables

_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_STRING = re.compile(r'"((?:\\.|[^"\\])*)"')

STOPWORDS = frozenset(
    "a about all an and any are as at be but by can do does for from had has have he her his how "
    "i if in into is it its just no not of on or out she should so than that the their them then "
    "there they this to was we were what when where which who why will with work working works "
    "would you your".split()
)

_SUFFIXES = (
    ("ization", "ize"), ("ational", "ate"), ("ation", "ate"), ("ness", ""), ("ment", ""),
    ("ally", "al"), ("ly", ""), ("able", ""), ("ible", ""), ("er", ""), ("or", ""), ("ion", ""),
)


@lru_cache(maxsize=65536)
def stem(word: str) -> str:
    """A rough common form: "explodes", "exploded" and "exploding" give "explod".

    The result is only compared with other stems, so it need not be a word.
    """
    if len(word) <= 3 or not word.isalpha():
        return word
    if word.endswith("ies") and len(word) > 4:
        word = word[:-3] + "y"
    elif word.endswith(("sses", "xes", "zes", "ches", "shes")):
        word = word[:-2]
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    for suffix in ("ing", "ed"):
        base = word[: -len(suffix)]
        if word.endswith(suffix) and len(base) >= 3 and re.search("[aeiouy]", base):
            # "stopped" -> "stopp" -> "stop", but "filled" keeps its "ll".
            if len(base) > 3 and base[-1] == base[-2] and base[-1] not in "lsz":
                base = base[:-1]
            word = base
            break
    for suffix, replacement in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            word = word[: -len(suffix)] + replacement
            break
    if len(word) > 4 and word.endswith("e"):
        word = word[:-1]
    if len(word) > 3 and word[-1] == "y" and word[-2] not in "aeiou":
        word = word[:-1] + "i"
    return word


def stems(text: str | None) -> list[str]:
    """The stemmed words of prose or identifiers: `dropItem` -> drop, item."""
    return [stem(word.lower()) for word in _WORD.findall(text or "")]


def question_terms(text: str) -> list[str]:
    """The distinct stems of a question, without filler words."""
    words = [word.lower() for word in _WORD.findall(text)]
    content = [word for word in words if len(word) > 1 and word not in STOPWORDS]
    return list(dict.fromkeys(stem(word) for word in content or words))[:MAX_TERMS]


# --- index side -----------------------------------------------------------


def _nearest(path: str, values: dict[str, str]) -> str:
    """The value of *path* or of its closest ancestor that has one."""
    while path and path != "/":
        if path in values:
            return values[path]
        path = path.rsplit("/", 1)[0]
    return ""


def index_symbols(
    conn: sqlite3.Connection, ids: Sequence[int], symbols: Sequence[ParsedSymbol], max_body: int
) -> None:
    """Add the search rows for the symbols of one file."""
    labels: dict[str, str] = {}
    type_docs: dict[str, str] = {}
    for sym in symbols:
        if sym.kind == "var" and sym.name == "name" and sym.parent:
            literal = _STRING.search(sym.signature or "")
            if literal:
                labels.setdefault(sym.parent, literal.group(1))
        elif sym.kind == "type" and sym.doc:
            type_docs.setdefault(sym.path, sym.doc)
    rows = []
    for symbol_id, sym in zip(ids, symbols):
        is_type = sym.kind == "type"
        if not is_type and sym.kind not in ("proc", "verb") and not (sym.kind == "var" and sym.doc):
            continue
        parent = sym.parent or ""
        owner = sym.path if is_type else parent
        fields = (
            sym.name,
            parent,
            _nearest(owner, labels),
            "" if is_type else (sym.signature or "").split("(", 1)[-1],
            sym.doc,
            # A type's own doc is already in the doc field.
            "" if is_type else _nearest(owner, type_docs)[:TYPE_DOC_CHARS],
            sym.body[:max_body],
        )
        rows.append((symbol_id, *(" ".join(stems(field)) for field in fields)))
    conn.executemany(
        f"INSERT INTO search_fts(rowid, {', '.join(FIELDS)}) VALUES(?, ?, ?, ?, ?, ?, ?, ?)", rows
    )


def reindex_file(conn: sqlite3.Connection, file_id: int) -> None:
    """Write the search rows of one file again, from its stored symbols."""
    rows = conn.execute(
        """
        SELECT s.*, symbols_fts.body AS body
        FROM symbols s LEFT JOIN symbols_fts ON symbols_fts.rowid = s.id
        WHERE s.file_id = ? ORDER BY s.id
        """,
        (file_id,),
    ).fetchall()
    ids = [int(row["id"]) for row in rows]
    conn.executemany("DELETE FROM search_fts WHERE rowid = ?", [(symbol_id,) for symbol_id in ids])
    symbols = [
        ParsedSymbol(
            kind=row["kind"], path=row["path"], name=row["name"], parent=row["parent"],
            signature=row["signature"], start_line=row["start_line"], end_line=row["end_line"],
            start_byte=row["start_byte"], end_byte=row["end_byte"], doc=row["doc"],
            body=row["body"] or "",
        )
        for row in rows
    ]
    # The stored bodies are already cut to the length the index keeps.
    index_symbols(conn, ids, symbols, max((len(sym.body) for sym in symbols), default=0))


def rename_symbol(conn: sqlite3.Connection, symbol_id: int, name: str, parent: str | None) -> None:
    """Follow a symbol that got its final path after its file was written."""
    conn.execute(
        "UPDATE search_fts SET name = ?, owner = ? WHERE rowid = ?",
        (" ".join(stems(name)), " ".join(stems(parent)), symbol_id),
    )


# --- query side -----------------------------------------------------------


def _chunks(values: Iterable[str]) -> Iterable[list[str]]:
    items = list(values)
    for start in range(0, len(items), _CHUNK):
        yield items[start : start + _CHUNK]


def _introduced_above(path: str, name: str) -> list[str]:
    """Paths that would make the proc at *path* an override."""
    owner = path.rsplit("/proc/", 1)[0]
    out = []
    while "/" in owner[1:]:
        owner = owner.rsplit("/", 1)[0]
        out.append(f"{owner}/proc/{name}")
    return out


def search(conn: sqlite3.Connection, text: str, limit: int) -> list[int]:
    """Ids of the symbols that best answer *text*, best first, one per path."""
    terms = question_terms(text)
    if not terms or limit <= 0:
        return []
    total = conn.execute("SELECT COUNT(*) FROM search_fts_docsize").fetchone()[0]
    rarity: dict[str, float] = {}
    for term in terms:
        row = conn.execute("SELECT doc FROM search_vocab WHERE term = ?", (term,)).fetchone()
        if row is not None:
            rarity[term] = math.log(1 + (total - row[0] + 0.5) / (row[0] + 0.5))
    if not rarity:
        return []

    match = " OR ".join(f'"{term}"' for term in rarity)
    weights = ", ".join(map(str, WEIGHTS))
    columns = ", ".join(f"r.{field}" for field in FIELDS)
    rows = conn.execute(
        f"""
        SELECT s.id, s.kind, s.path, s.name AS symbol_name, s.flags, {columns}
        FROM (
            SELECT search_fts.rowid AS id, bm25(search_fts, {weights})
                + CASE WHEN o.kind IN ('proc', 'verb') THEN 0 ELSE {KIND_PENALTY} END
                + {DEPTH_PENALTY} * (LENGTH(o.path) - LENGTH(REPLACE(o.path, '/', ''))) AS cost
            FROM search_fts JOIN symbols o ON o.id = search_fts.rowid
            WHERE search_fts MATCH ? ORDER BY cost LIMIT ?
        ) best
        JOIN symbols s ON s.id = best.id
        JOIN search_fts r ON r.rowid = best.id
        """,
        (match, max(POOL, limit)),
    ).fetchall()

    callers: dict[str, int] = {}
    for chunk in _chunks(dict.fromkeys(row["path"] for row in rows)):
        marks = ",".join("?" for _ in chunk)
        callers.update(
            conn.execute(
                f"SELECT callee_path, COUNT(*) FROM calls WHERE callee_path IN ({marks}) GROUP BY callee_path",
                chunk,
            ).fetchall()
        )
    above = {row["path"]: _introduced_above(row["path"], row["symbol_name"]) for row in rows if row["kind"] == "proc"}
    introduced: set[str] = set()
    for chunk in _chunks(dict.fromkeys(path for paths in above.values() for path in paths)):
        marks = ",".join("?" for _ in chunk)
        introduced.update(row[0] for row in conn.execute(f"SELECT path FROM symbols WHERE path IN ({marks})", chunk))

    scored: list[tuple[float, str, int]] = []
    for row in rows:
        strength = dict.fromkeys(rarity, 0.0)
        name_share = 0.0
        for field, weight, discount, normal in zip(FIELDS, WEIGHTS, LENGTH_DISCOUNT, NORMAL_LENGTH):
            words = row[field].split()
            if not words:
                continue
            counts = Counter(words)
            scale = weight / (1 - discount + discount * len(words) / normal)
            for term in rarity:
                if term in counts:
                    strength[term] += scale * counts[term]
            if field == "name":
                name_share = sum(1 for term in rarity if term in counts) / len(words)
        score = sum(rarity[term] * x / (SATURATION + x) for term, x in strength.items())
        score += NAME_PRECISION * name_share + CALLERS * math.log1p(callers.get(row["path"], 0))
        score -= DEPTH_PENALTY * row["path"].count("/")
        if row["kind"] not in ("proc", "verb"):
            score -= KIND_PENALTY
        elif row["flags"] == MACRO_BODY_FLAG:
            score -= MACRO_PENALTY
        if any(path in introduced for path in above.get(row["path"], ())):
            score -= OVERRIDE_PENALTY
        scored.append((-score, row["path"], row["id"]))
    best: dict[str, int] = {}
    for _cost, path, symbol_id in sorted(scored):
        best.setdefault(path, symbol_id)
    return list(best.values())[:limit]
