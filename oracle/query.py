"""Read-side queries over the oracle index."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import rank, store
from .parser import MACRO_BODY_FLAG


@dataclass
class SymbolHit:
    id: int
    kind: str
    path: str
    name: str
    parent: str | None
    signature: str | None
    file: str
    start_line: int
    end_line: int
    doc: str | None = None
    flags: str = ""

    @property
    def location(self) -> str:
        return f"{self.file}:{self.start_line}"


@dataclass
class CallEdge:
    caller_path: str | None
    caller_file: str | None
    caller_line: int | None
    callee_raw: str
    callee_path: str | None
    resolution: str
    line: int
    # Invocation kind (`call`/`new`/`signal`/`callback`) and whether the edge
    # is synthetic (derived from a signal emission, not written in source).
    kind: str = "call"
    synthetic: int = 0


@dataclass
class OverrideInfo:
    """One override of a proc below its base type.

    ``calls_parent`` is whether the override invokes ``..()``; an override that
    does not *breaks the chain* — the parent implementation never runs.
    """

    path: str
    file: str
    line: int
    calls_parent: bool

    @property
    def breaks_chain(self) -> bool:
        return not self.calls_parent


@dataclass
class ImpactNode:
    symbol: SymbolHit
    depth: int
    via: str | None = None
    children: list["ImpactNode"] = field(default_factory=list)
    # Only on the root. `declarations` is every declaration sharing its path
    # (a proc can be declared in several `#if` branches or files). Callers are
    # looked up by path, so they cover all of them. `alternatives` holds the
    # other matches of a fallback lookup, when the name was not an exact path.
    declarations: list[SymbolHit] = field(default_factory=list)
    alternatives: list[SymbolHit] = field(default_factory=list)


def _row_to_hit(row: sqlite3.Row) -> SymbolHit:
    return SymbolHit(
        id=int(row["id"]),
        kind=row["kind"],
        path=row["path"],
        name=row["name"],
        parent=row["parent"],
        signature=row["signature"],
        file=row["file"],
        start_line=int(row["start_line"]),
        end_line=int(row["end_line"]),
        doc=row["doc"],
        flags=row["flags"],
    )


_SYMBOL_SELECT = """
SELECT s.id, s.kind, s.path, s.name, s.parent, s.signature, s.start_line, s.end_line,
       s.doc, s.flags, f.path AS file
FROM symbols s JOIN files f ON f.id = s.file_id
"""


def _like(pattern: str) -> str:
    """Escape LIKE wildcards so user input matches literally."""
    escaped = pattern.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _clamp(limit: int) -> int:
    """SQLite reads a negative LIMIT as "no limit"; never let that through."""
    return max(0, int(limit))


# `type_family` walks the inheritance graph, not the call graph. The `family`
# set already prevents cycles, so the cap only bounds memory. It used to be
# 5,000, which silently truncated `/datum` (18,917 descendants), `/obj`
# (18,192) and `/obj/item` (11,639) on a large SS13 fork — exactly the families
# `port` and `ci` use to filter call sites.
_FAMILY_LIMIT = 200_000


def type_children(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Every type with the types that inherit from it directly."""
    parents = store.parent_map(conn)
    children: dict[str, list[str]] = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)
    for child, parent in store.BUILTIN_PARENTS.items():
        if child not in parents:
            children.setdefault(parent, []).append(child)
    return children


def type_family(
    conn: sqlite3.Connection,
    root: str,
    limit: int = _FAMILY_LIMIT,
    children: dict[str, list[str]] | None = None,
) -> set[str]:
    """*root* plus every type that inherits from it, transitively.

    Used to keep name-based call matching honest: a bare `turn_on()` should only
    be attributed to `/obj/machinery/proc/turn_on` when the caller lives on that
    type or one of its descendants. A caller that asks for many families passes
    *children* from `type_children`, which reads the whole tree.
    """
    if children is None:
        children = type_children(conn)
    family = {root}
    stack = [root]
    while stack and len(family) < limit:
        node = stack.pop()
        for child in children.get(node, ()):
            if child not in family:
                family.add(child)
                stack.append(child)
                if len(family) >= limit:
                    break
    return family


def find(conn: sqlite3.Connection, pattern: str, kind: str | None = None, limit: int = 50) -> list[SymbolHit]:
    """Substring search over symbol paths, case-insensitive.

    Exact symbol-name matches rank first, then the shortest paths. An empty
    pattern matches nothing: ``LIKE '%%'`` would dump the whole index.
    """
    # SQLite and FTS5 read a NUL as the end of the string: LIKE would match
    # everything before it, and the trigram MATCH fails outright.
    pattern = (pattern or "").replace("\x00", "")
    if not pattern.strip():
        return []
    limit = _clamp(limit)
    if limit == 0:
        return []
    like = _like(pattern)
    if len(pattern) >= 3:
        # The trigram index finds the candidates; LIKE still decides, so the
        # result is the same as a scan. A phrase is quoted, with `"` doubled.
        phrase = '"' + pattern.replace('"', '""') + '"'
        sql = (
            _SYMBOL_SELECT
            + " WHERE s.id IN (SELECT rowid FROM symbols_path_tri WHERE symbols_path_tri MATCH ?)"
            + " AND s.path LIKE ? ESCAPE '\\' COLLATE NOCASE"
        )
        params: list[object] = [phrase, like]
    else:
        sql = _SYMBOL_SELECT + " WHERE s.path LIKE ? ESCAPE '\\' COLLATE NOCASE"
        params = [like]
    if kind:
        sql += " AND s.kind = ?"
        params.append(kind)
    sql += " ORDER BY CASE WHEN s.name = ? COLLATE NOCASE THEN 0 ELSE 1 END, LENGTH(s.path), s.path, s.id LIMIT ?"
    params.extend([pattern, limit])
    return [_row_to_hit(row) for row in conn.execute(sql, params)]


_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does",
    "for", "from", "how", "i", "in", "is", "it", "of", "on", "or", "that",
    "the", "this", "to", "we", "what", "when", "where", "which", "why",
    "with", "work", "works", "working", "you",
}


def _content_tokens(text: str) -> list[str]:
    raw = re.findall(r"\w+", text)
    filtered = [token for token in raw if token.lower() not in _STOPWORDS]
    return filtered or raw


_FTS_SYNTAX = re.compile(r"\b(AND|OR|NOT|NEAR)\b|[\"*:()]")


def is_plain_question(text: str) -> bool:
    """Whether *text* is words to rank, not a full-text lookup.

    One word or identifier is usually a lookup of every place that mentions it
    (`COMSIG_ATOM_EXITED`), and FTS5 syntax asks for full-text search by name.
    """
    return len(text.split()) > 1 and not _FTS_SYNTAX.search(text)


def _fts_query(text: str) -> str:
    """Turn a natural-language query into a forgiving FTS5 expression.

    Explicit FTS syntax is passed through untouched; plain text becomes an OR
    of quoted content tokens so multi-word queries still return something
    useful. FTS5 operators are uppercase-only, so a lowercase "and" in
    "attack and defend" is ordinary prose, not a boolean operator.
    """
    if _FTS_SYNTAX.search(text):
        return text
    tokens = _content_tokens(text)
    if not tokens:
        return text
    return " OR ".join(f'"{token}"' for token in tokens)


# bm25 column weights for path, name, signature, doc, body (see `symbols_fts`).
BM25_WEIGHTS: tuple[float, float, float, float, float] = (4.0, 10.0, 3.0, 8.0, 3.0)


def search_text(
    conn: sqlite3.Connection, query: str, limit: int = 20, promote: bool = True
) -> list[tuple[SymbolHit, str]]:
    """FTS5 search over path/name/signature/doc/body. Returns hit + snippet.

    With *promote* (the default, for people reading the list), hits whose name
    is a query word, then procs and types, move ahead of the bm25 order.
    ``promote=False`` keeps pure bm25 order, which is what `hybrid_search`
    needs for its full-text position bonus.
    """
    # FTS5 reads a NUL as the end of the expression, so even the quoted
    # last-resort phrase fails with "unterminated string".
    query = query.replace("\x00", " ")
    limit = _clamp(limit)
    if limit == 0 or not query.strip():
        return []
    expression = _fts_query(query)
    fetch = max(limit * 4, 40)
    sql = """
        SELECT s.id, s.kind, s.path, s.name, s.parent, s.signature, s.start_line, s.end_line,
               s.doc, s.flags, f.path AS file,
               snippet(symbols_fts, 4, '<<', '>>', ' … ', 12) AS snip
        FROM symbols_fts
        JOIN symbols s ON s.id = symbols_fts.rowid
        JOIN files f ON f.id = s.file_id
        WHERE symbols_fts MATCH ?
        ORDER BY bm25(symbols_fts, {weights})
        LIMIT ?
    """.format(weights=", ".join(repr(w) for w in BM25_WEIGHTS))
    try:
        rows = conn.execute(sql, (expression, fetch)).fetchall()
    except sqlite3.OperationalError:
        content = _content_tokens(query)
        rows = None
        if content:
            fallback_expr = " OR ".join(f'"{t}"' for t in content)
            try:
                rows = conn.execute(sql, (fallback_expr, fetch)).fetchall()
            except sqlite3.OperationalError:
                rows = None
        if rows is None:
            safe = '"' + query.replace('"', '""') + '"'
            rows = conn.execute(sql, (safe, fetch)).fetchall()

    tokens = {token.lower() for token in re.findall(r"\w+", query)}
    results = [(_row_to_hit(row), row["snip"]) for row in rows]

    # Exact name matches are almost always what the user meant.
    if promote:
        results.sort(
            key=lambda item: (
                0 if item[0].name.lower() in tokens else 1,
                0 if item[0].kind in ("proc", "type") else 1,
            )
        )
    return results[:limit]


def _stem(word: str) -> str:
    """A plural or -ing/-ed ending stripped: "picked" -> "pick", "mixtures" -> "mixture".

    Deliberately small: it only needs to bring a query word and a doc-comment
    word to the same form, and both sides go through it.
    """
    if len(word) <= 4:
        return word
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("sses", "xes", "zes", "ches", "shes")):
        return word[:-2]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    for suffix in ("ing", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)]
            # "stopped" -> "stopp" -> "stop", but "filled" keeps its "ll".
            if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "lsz":
                word = word[:-1]
            return word
    return word


def _doc_words(doc: str) -> set[str]:
    """Lower-case words of a doc comment, with their stems."""
    words = set(re.findall(r"[a-z0-9]+", doc.lower()))
    words.update(word.lower() for word in store.name_words(doc))
    words.update({_stem(word) for word in words})
    return words


_COMPOUND_SPAN = 2  # join query words at most this many content words apart


def _compounds(tokens: list[str]) -> dict[str, tuple[str, str]]:
    """Nearby word pairs written as one word: "knock a mob down" -> knockdown."""
    words = [token.lower() for token in tokens]
    out: dict[str, tuple[str, str]] = {}
    for i, first in enumerate(words):
        for second in words[i + 1 : i + 1 + _COMPOUND_SPAN]:
            # Either word may be an inflection: "laws" + "sync" names `lawsync`.
            for a in dict.fromkeys([first, *_inflection_bases(first)]):
                for b in dict.fromkeys([second, *_inflection_bases(second)]):
                    if a.isalpha() and b.isalpha() and len(a) >= 3 and len(b) >= 2:
                        out.setdefault(a + b, (a, b))
    return out


# Scoring weights for `path_search`. Lower scores rank first. Each one is
# named so the eval sets can be swept without touching the scorer.
RANK_EXACT_NAME = 300.0  # name equals the query (or the joined tokens)
RANK_PATH_TOKEN = 25.0  # per matched path segment, squared
RANK_NAME_TOKEN = 30.0  # name is one of the query tokens
RANK_PROC = 80.0  # procs rank above other kinds
RANK_OTHER_KIND = 20.0  # vars, verbs and macro-declared procs rank below types
RANK_FTS_TOP = 80.0  # best full-text position bonus
RANK_FTS_STEP = 2.0  # bonus lost per full-text position
RANK_LENGTH = 0.05  # per character of path: shorter (more basic) paths first
RANK_DOC_WORD = 0.5  # a query word found only in the doc comment, as a fraction of a path match


# Phrases people use for a thing that the SS13 tree names differently. Each one
# maps to the words the code uses (`adjust_oxy_loss`, `ignite_mob`, `adjust_nutrition`):
# "suffocation damage" is read as "oxy loss". Only common SS13 vocabulary goes
# here, and each entry is tied to a name that exists in the code.
_GLOSSARY: tuple[tuple[str, str], ...] = (
    ("suffocation", "oxy loss"),
    ("suffocate", "oxy loss"),
    ("suffocating", "oxy loss"),
    ("asphyxia", "oxy loss"),
    ("toxins", "tox loss"),
    ("toxin", "tox loss"),
    ("poisoning", "tox loss"),
    ("poison", "tox loss"),
    ("burn damage", "fire loss"),
    ("burns", "fire loss"),
    ("burn", "fire loss"),
    ("physical damage", "brute loss"),
    ("brute damage", "brute loss"),
    ("oxygen damage", "oxy loss"),
    ("stamina damage", "stamina loss"),
    ("bruises", "brute loss"),
    ("set on fire", "ignite"),
    ("set fire", "ignite"),
    ("put out", "extinguish"),
    ("hunger", "nutrition"),
    ("plant", "seeds"),
)
_GLOSSARY_PATTERN = re.compile(
    r"\b(" + "|".join(re.escape(phrase) for phrase, _ in sorted(_GLOSSARY, key=lambda e: -len(e[0]))) + r")(?:\s+damage)?\b",
    re.IGNORECASE,
)
_GLOSSARY_MAP = dict(_GLOSSARY)


# Common English verbs and nouns, and the words DM code uses for the same act.
# Unlike the glossary, these are added to the query, not substituted: "empty" can
# still mean something else in the sentence. Each target is a real word in SS13
# code: `merge`, `clear`, `swap`, `qdel`, `new`, `explosion`.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "combine": ("merge",),
    "empty": ("clear",),
    "switch": ("swap",),
    "extract": ("remove",),
    "delete": ("qdel",),
    "create": ("new",),
    "spawn": ("new",),
    "explode": ("explosion",),
}


def add_synonyms(text: str) -> str:
    """Append the code words for common verbs found in *text*."""
    extra: list[str] = []
    for word in re.findall(r"[a-z]+", text.lower()):
        for term in _SYNONYMS.get(word, ()):
            if term not in extra:
                extra.append(term)
    return text if not extra else text + " " + " ".join(extra)


def expand_query(text: str) -> str:
    """Replace each glossary phrase in *text* with the SS13 spelling of it.

    "suffocation damage" becomes "oxy loss": the generic word "damage" would
    otherwise pull in every damage proc (`on_damage_loss`) and push the real
    one out of the top five.
    """
    return _GLOSSARY_PATTERN.sub(lambda match: _GLOSSARY_MAP[match.group(1).lower()], text)


def _inflection_bases(word: str) -> list[str]:
    """Candidate base forms of an English inflection: steals, switched, picking."""
    bases: list[str] = []
    if word.endswith("ies"):
        bases.append(word[:-3] + "y")
    if word.endswith("es"):
        bases.append(word[:-2])
    if word.endswith("s") and not word.endswith("ss"):
        bases.append(word[:-1])
    if word.endswith("ed"):
        bases.extend([word[:-2], word[:-1]])
    if word.endswith("ing"):
        bases.extend([word[:-3], word[:-3] + "e"])
    return [base for base in dict.fromkeys(bases) if len(base) >= 3]


def _inflected_forms(conn: sqlite3.Connection, tokens: list[str]) -> list[str]:
    """Base forms, for query words the index does not contain as they are."""
    extra: list[str] = []
    for token in dict.fromkeys(token.lower() for token in tokens):
        if len(token) < 4 or not token.isalpha():
            continue
        if _path_word_count(conn, token):
            continue
        for base in _inflection_bases(token):
            if base not in extra and _path_word_count(conn, base):
                extra.append(base)
                break
    return extra


def _path_word_count(conn: sqlite3.Connection, word: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM symbols_fts WHERE symbols_fts MATCH ?", (f"path:{word}",)
    ).fetchone()[0]


def hybrid_search(conn: sqlite3.Connection, text: str, limit: int = 20) -> list[SymbolHit]:
    """Find symbols for a question, a few words, or an identifier.

    Natural-language queries ("bullet act") and symbol names ("bullet_act")
    both land on the same symbol without the caller having to guess. A path or
    a single identifier goes to `path_search`. Anything else is ranked by
    `rank.search`, after the symbols whose name is exactly the words given.
    """
    stripped = text.replace("\x00", " ").strip()
    limit = _clamp(limit)
    if limit == 0 or not stripped:
        return []
    if len(stripped.split()) < 2 or "/" in stripped:
        return path_search(conn, stripped, limit)
    ids = _named_exactly(conn, "_".join(_content_tokens(stripped)), limit)
    ids += rank.search(conn, add_synonyms(expand_query(stripped)), limit)
    ids = list(dict.fromkeys(ids))[:limit]
    by_id: dict[int, SymbolHit] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        marks = ",".join("?" for _ in chunk)
        for row in conn.execute(_SYMBOL_SELECT + f" WHERE s.id IN ({marks})", chunk):
            by_id[row["id"]] = _row_to_hit(row)
    hits = [by_id[symbol_id] for symbol_id in ids]
    if len(hits) < limit:
        # Undocumented vars have no search row, so a short list is topped up.
        seen = {hit.path for hit in hits}
        hits += [hit for hit in path_search(conn, stripped, limit) if hit.path not in seen]
    return hits[:limit]


def _named_exactly(conn: sqlite3.Connection, name: str, limit: int) -> list[int]:
    """Procs and types called *name*, the most basic one per name first."""
    rows = conn.execute(
        "SELECT MIN(id) AS id FROM symbols WHERE name = ? COLLATE NOCASE AND kind IN ('proc', 'verb', 'type') "
        "GROUP BY path ORDER BY kind = 'type', LENGTH(path), path LIMIT ?",
        (name, limit),
    ).fetchall()
    return [row["id"] for row in rows]


def path_search(conn: sqlite3.Connection, text: str, limit: int = 20) -> list[SymbolHit]:
    """Combine path search, underscore-joined search and full-text search."""
    stripped = text.replace("\x00", " ").strip()
    limit = _clamp(limit)
    if limit == 0 or not stripped:
        return []
    tokens = _content_tokens(add_synonyms(expand_query(stripped)))
    joined = "_".join(tokens)
    # The base form of an inflected word ("steals" -> "steal") joins the query
    # only when the index has that word as a path word, so an inflection
    # the tree never uses adds nothing.
    tokens = tokens + _inflected_forms(conn, tokens)

    candidates: list[SymbolHit] = []
    seen: set[str] = set()
    fts_positions: dict[str, int] = {}
    pool = max(limit * 6, 60)

    def push(hits: list[SymbolHit]) -> None:
        for hit in hits:
            if hit.path not in seen:
                seen.add(hit.path)
                candidates.append(hit)

    queried_patterns: set[str] = set()

    def find_once(pattern: str) -> None:
        key = pattern.lower()
        if key in queried_patterns:
            return
        queried_patterns.add(key)
        push(find(conn, pattern, limit=pool))

    if "/" in stripped or " " not in stripped:
        find_once(stripped)
    if len(tokens) > 1:
        find_once(joined)
    for token in tokens:
        if len(token) >= 3:
            find_once(token)
    # "knock down" names `Knockdown`: two nearby query words written as one.
    # Only whole names are looked up, by the case-insensitive name index.
    compounds = _compounds(tokens)
    if compounds:
        placeholders = ",".join("?" for _ in compounds)
        rows = conn.execute(
            _SYMBOL_SELECT
            + f" WHERE s.name COLLATE NOCASE IN ({placeholders})"
            + " ORDER BY LENGTH(s.path), s.path, s.id LIMIT ?",
            (*compounds, pool),
        ).fetchall()
        push([_row_to_hit(row) for row in rows])
    # Positions come from pure bm25 order. The promoted order moved any hit
    # whose name is a query word ("mob", "item") ahead of the best text match,
    # and over a pool this size that pushed the real match far down.
    for position, (hit, _snippet) in enumerate(search_text(conn, stripped, limit=pool, promote=False)):
        fts_positions.setdefault(hit.path, position)
        push([hit])

    query_lower = stripped.lower()
    joined_lower = joined.lower()
    token_set = {token.lower() for token in tokens}

    def path_tokens(path: str) -> set[str]:
        # Whole segments and their words: `RegisterSignal` also yields
        # `register` and `signal`, as `adjust_brute_loss` yields its parts.
        parts = {part for part in re.split(r"[/_]", path.lower()) if part}
        parts.update(word.lower() for word in store.name_words(path) if len(word) >= 3)
        return parts

    def score(hit: SymbolHit) -> float:
        name = hit.name.lower()
        value = 0.0
        exact = False
        if name == query_lower:
            value -= RANK_EXACT_NAME
            exact = True
        elif name == joined_lower:
            value -= RANK_EXACT_NAME
            exact = True
        segments = path_tokens(hit.path)
        found = {
            token for token in token_set
            if token in segments or (len(token) >= 5 and any(seg.startswith(token) for seg in segments))
        }
        for segment in segments & compounds.keys():
            found.update(compounds[segment])
        matched = float(len(found))
        # A query word the path lacks but the doc comment has still counts, at
        # a discount: "check if a holder contains a reagent" reaches
        # `/datum/reagents/proc/has_reagent` ("Returns a reagent from this
        # holder if ..."). Without it any path holding three common question
        # words (`check_if_greater_rights_than_holder`) won.
        if RANK_DOC_WORD and hit.doc:
            words = _doc_words(hit.doc)
            matched += RANK_DOC_WORD * sum(
                1 for token in token_set - found
                if len(token) >= 2 and (token in words or _stem(token) in words)
            )
        path_bonus = matched * matched * RANK_PATH_TOKEN
        if not exact and name in token_set:
            value -= RANK_NAME_TOKEN
        if hit.flags == MACRO_BODY_FLAG:
            # A proc declared by a macro (`ADMIN_VERB(...)` bodies) has a
            # generated name: 278 of them are `__avd_do_verb`, and the
            # boilerplate words in their paths match questions about other
            # things. They rank with the other kinds, so a hand-written proc
            # that matches as well goes first.
            value += RANK_OTHER_KIND
        elif hit.kind == "proc":
            value -= RANK_PROC
        elif hit.kind == "type":
            value -= 0
        else:
            value += RANK_OTHER_KIND
        fts_bonus = 0.0
        if not exact:
            fts_position = fts_positions.get(hit.path)
            if fts_position is not None:
                fts_bonus = max(0.0, RANK_FTS_TOP - fts_position * RANK_FTS_STEP)
        value -= max(path_bonus, fts_bonus)
        value += len(hit.path) * RANK_LENGTH
        return value

    candidates.sort(key=score)
    return candidates[:limit]


def get_symbol(conn: sqlite3.Connection, path: str) -> list[SymbolHit]:
    path = path.replace("\x00", "")
    if not path.strip():
        # The suffix fallback below would be LIKE '%/', matching unrelated rows.
        return []
    rows = conn.execute(
        _SYMBOL_SELECT + " WHERE s.path = ? ORDER BY f.path, s.start_line",
        (path,),
    ).fetchall()
    if rows:
        return [_row_to_hit(row) for row in rows]
    # Allow a proc name without the /proc/ segment.
    escaped = path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = conn.execute(
        _SYMBOL_SELECT + " WHERE s.path LIKE ? ESCAPE '\\' ORDER BY LENGTH(s.path) LIMIT 10",
        (f"%/{escaped}",),
    ).fetchall()
    return [_row_to_hit(row) for row in rows]


def symbol_by_id(conn: sqlite3.Connection, symbol_id: int) -> SymbolHit | None:
    row = conn.execute(_SYMBOL_SELECT + " WHERE s.id = ?", (symbol_id,)).fetchone()
    return _row_to_hit(row) if row else None


def source_span(
    root: Path,
    hit: SymbolHit,
    cache: dict[str, list[str]] | None = None,
) -> str:
    """Source text of *hit*, optionally reusing decoded files via *cache*.

    A context bundle usually pulls several symbols from the same file; without
    the cache each one re-reads and re-splits the whole file.
    """
    path = root / hit.file
    lines = cache.get(hit.file) if cache is not None else None
    if lines is None:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        if cache is not None:
            cache[hit.file] = lines
    start = max(0, hit.start_line - 1)
    end = min(len(lines), hit.end_line)
    return "\n".join(lines[start:end])


def members(conn: sqlite3.Connection, type_path: str, limit: int = 500) -> list[SymbolHit]:
    limit = _clamp(limit)
    if limit == 0 or not type_path:
        return []
    rows = conn.execute(
        _SYMBOL_SELECT + " WHERE s.parent = ? ORDER BY s.kind, s.start_line LIMIT ?",
        (type_path, limit),
    ).fetchall()
    return [_row_to_hit(row) for row in rows]


def outline(conn: sqlite3.Connection, file: str) -> list[SymbolHit]:
    rows = conn.execute(
        _SYMBOL_SELECT + " WHERE f.path = ? ORDER BY s.start_line",
        (file,),
    ).fetchall()
    return [_row_to_hit(row) for row in rows]


def overrides(conn: sqlite3.Connection, proc_path: str, limit: int = 500) -> list[OverrideInfo]:
    """Every descendant override of *proc_path*, with its ``..()`` status.

    A proc is identified by ``/owner/type/proc/name``; the overrides are the
    procs with the same name declared on the owner type's descendants. Whether
    an override calls ``..()`` comes from the call table, so conditional or
    indirect parent calls count too.
    """
    limit = _clamp(limit)
    if limit == 0 or not proc_path:
        return []

    marker = "/proc/" if "/proc/" in proc_path else ("/verb/" if "/verb/" in proc_path else None)
    if marker is not None:
        owner = proc_path.split(marker, 1)[0] or "/"
        name = proc_path.rsplit(marker, 1)[1]
    else:
        hits = get_symbol(conn, proc_path)
        if not hits or not hits[0].parent:
            return []
        name = hits[0].name
        owner = hits[0].parent
    name = name.split("(", 1)[0].strip()
    if not name or owner == "/":
        return []

    family = type_family(conn, owner)
    parent_placeholders = ",".join("?" for _ in store.PARENT_CALLS)
    rows = conn.execute(
        f"""
        SELECT s.id, s.path, s.parent, f.path AS file, s.start_line,
               EXISTS (
                   SELECT 1 FROM calls c
                   WHERE c.caller_symbol_id = s.id
                     AND c.callee_raw IN ({parent_placeholders})
               ) AS calls_parent
        FROM symbols s JOIN files f ON f.id = s.file_id
        WHERE s.kind IN ('proc', 'verb') AND s.name = ? COLLATE NOCASE
        ORDER BY s.path
        """,
        (*store.PARENT_CALLS, name),
    ).fetchall()

    out: list[OverrideInfo] = []
    for row in rows:
        parent = row["parent"]
        # Only descendants of the base owner type count: the same name on an
        # unrelated type is a different proc, not an override.
        if parent not in family or parent == owner:
            continue
        out.append(
            OverrideInfo(
                path=row["path"],
                file=row["file"],
                line=int(row["start_line"]),
                calls_parent=bool(row["calls_parent"]),
            )
        )
        if len(out) >= limit:
            break
    return out


_ANCESTOR_LIMIT = 64


def _ancestor_types(conn: sqlite3.Connection, owner: str) -> list[str]:
    """Types *owner* inherits from, nearest first. A short walk, one indexed lookup per level."""
    out: list[str] = []
    node = owner
    while len(out) < _ANCESTOR_LIMIT:
        row = conn.execute("SELECT parent FROM inherits WHERE child = ? LIMIT 1", (node,)).fetchone()
        parent = row[0] if row else store.BUILTIN_PARENTS.get(node)
        if not parent or parent == node or parent in out:
            break
        out.append(parent)
        node = parent
    return out


def dispatch_base_paths(conn: sqlite3.Connection, proc_path: str) -> list[str]:
    """Same-named procs declared on the ancestors of *proc_path*'s owner.

    A call written against a base type (`/obj/item/proc/attack_self`) reaches
    an override (`/obj/item/sword/proc/attack_self`) at runtime, but the call
    edge records only the base. Those base paths are how a caller of an
    override is found.
    """
    marker = "/proc/" if "/proc/" in proc_path else ("/verb/" if "/verb/" in proc_path else None)
    if marker is None:
        return []
    owner, name = proc_path.split(marker, 1)[0], proc_path.rsplit(marker, 1)[1]
    name = name.split("(", 1)[0].strip()
    ancestors = _ancestor_types(conn, owner or "/")
    if not name or not ancestors:
        return []
    placeholders = ",".join("?" for _ in ancestors)
    rows = conn.execute(
        f"SELECT path FROM symbols WHERE kind IN ('proc', 'verb') AND name = ? COLLATE NOCASE "
        f"AND parent IN ({placeholders})",
        (name, *ancestors),
    ).fetchall()
    return [row[0] for row in rows if row[0] != proc_path]


def callers(
    conn: sqlite3.Connection,
    callee_path: str,
    limit: int = 200,
    dispatch: bool = True,
) -> list[CallEdge]:
    """Call edges whose target is *callee_path*.

    With *dispatch* (the default), calls recorded against a base proc of the same
    name are included too, because they can dispatch to *callee_path* when it is
    an override. This is conservative: some of those calls may reach a sibling
    override instead. Missing a caller is worse than listing one extra.
    """
    limit = _clamp(limit)
    if limit == 0 or not callee_path:
        return []
    targets = [callee_path]
    if dispatch:
        targets += dispatch_base_paths(conn, callee_path)
    placeholders = ",".join("?" for _ in targets)
    rows = conn.execute(
        f"""
        SELECT cs.path AS caller_path, COALESCE(cf.path, f.path) AS caller_file, cs.start_line AS caller_line,
               c.callee_raw, c.callee_path, c.resolution, c.line, c.kind, c.synthetic
        FROM calls c
        LEFT JOIN symbols cs ON cs.id = c.caller_symbol_id
        LEFT JOIN files cf ON cf.id = cs.file_id
        LEFT JOIN files f ON f.id = c.file_id
        WHERE c.callee_path IN ({placeholders})
        ORDER BY COALESCE(cf.path, f.path), c.line
        LIMIT ?
        """,
        (*targets, limit),
    ).fetchall()
    return [
        CallEdge(
            caller_path=row["caller_path"],
            caller_file=row["caller_file"],
            caller_line=row["caller_line"],
            callee_raw=row["callee_raw"],
            callee_path=row["callee_path"],
            resolution=row["resolution"],
            line=int(row["line"]),
            kind=row["kind"],
            synthetic=int(row["synthetic"]),
        )
        for row in rows
    ]


def callees(conn: sqlite3.Connection, symbol_id: int, limit: int = 500) -> list[CallEdge]:
    limit = _clamp(limit)
    if limit == 0:
        return []
    rows = conn.execute(
        """
        SELECT cs.path AS caller_path, COALESCE(cf.path, f.path) AS caller_file, cs.start_line AS caller_line,
               c.callee_raw, c.callee_path, c.resolution, c.line, c.kind, c.synthetic
        FROM calls c
        LEFT JOIN symbols cs ON cs.id = c.caller_symbol_id
        LEFT JOIN files cf ON cf.id = cs.file_id
        LEFT JOIN files f ON f.id = c.file_id
        WHERE c.caller_symbol_id = ?
        ORDER BY c.line
        LIMIT ?
        """,
        (symbol_id, limit),
    ).fetchall()
    return [
        CallEdge(
            caller_path=row["caller_path"],
            caller_file=row["caller_file"],
            caller_line=row["caller_line"],
            callee_raw=row["callee_raw"],
            callee_path=row["callee_path"],
            resolution=row["resolution"],
            line=int(row["line"]),
            kind=row["kind"],
            synthetic=int(row["synthetic"]),
        )
        for row in rows
    ]


def impact(conn: sqlite3.Connection, callee_path: str, max_depth: int = 3, limit: int = 400) -> ImpactNode | None:
    """Transitive reverse dependency tree (who breaks if this changes?)."""
    # An MCP client can send any depth; a huge value would walk the graph until
    # the limit is hit, which is slow and pointless. The CLI caps at 8.
    max_depth = min(max(0, max_depth), 32)
    limit = _clamp(limit)
    if not callee_path:
        return None
    root_hits = get_symbol(conn, callee_path)
    if not root_hits:
        return None
    root = root_hits[0]
    seen: set[str] = {root.path}
    node = ImpactNode(symbol=root, depth=0)
    node.declarations = [hit for hit in root_hits if hit.path == root.path]
    node.alternatives = [hit for hit in root_hits if hit.path != root.path]
    if limit == 0:
        return node

    frontier: list[ImpactNode] = [node]
    total = 0
    for depth in range(1, max_depth + 1):
        next_frontier: list[ImpactNode] = []
        for parent in frontier:
            for edge in callers(conn, parent.symbol.path, limit=limit):
                if not edge.caller_path or edge.caller_path in seen:
                    continue
                seen.add(edge.caller_path)
                hit = get_symbol(conn, edge.caller_path)
                if not hit:
                    continue
                child = ImpactNode(symbol=hit[0], depth=depth, via=edge.caller_path)
                parent.children.append(child)
                next_frontier.append(child)
                total += 1
                if total >= limit:
                    break
            if total >= limit:
                break
        frontier = next_frontier
        if not frontier:
            break
    return node


def stats(conn: sqlite3.Connection) -> dict[str, object]:
    base = store.stats(conn)
    by_kind = {
        row["kind"]: int(row["n"])
        for row in conn.execute("SELECT kind, COUNT(*) AS n FROM symbols GROUP BY kind ORDER BY n DESC")
    }
    resolutions = {
        row["resolution"]: int(row["n"])
        for row in conn.execute("SELECT resolution, COUNT(*) AS n FROM calls GROUP BY resolution ORDER BY n DESC")
    }
    top_types = [
        (row["path"], int(row["n"]))
        for row in conn.execute(
            "SELECT parent AS path, COUNT(*) AS n FROM symbols WHERE kind = 'proc' AND parent IS NOT NULL "
            "GROUP BY parent ORDER BY n DESC LIMIT 15"
        )
    ]
    return {**base, "by_kind": by_kind, "resolutions": resolutions, "top_types": top_types}
