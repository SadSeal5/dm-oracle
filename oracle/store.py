"""SQLite storage for the oracle index.

The schema is deliberately boring: one row per file, symbol, call edge and
define. Full-text search uses FTS5 so the index stays useful without any
external service.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

SCHEMA_VERSION = 18

# `..()` invokes the parent implementation of the current proc, while `.()`
# is self-recursion. One definition shared by the resolver, `query.overrides`,
# and the context packer so "calls parent" means the same thing everywhere.
PARENT_CALLS = frozenset({".."})

BUILTIN_PARENTS: dict[str, str] = {
    "/obj": "/atom/movable",
    "/mob": "/atom/movable",
    "/atom/movable": "/atom",
    "/turf": "/atom",
    "/area": "/atom",
    "/atom": "/datum",
    "/image": "/datum",
    "/mutable_appearance": "/image",
}


_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")


def name_words(name: str) -> list[str]:
    """The words of a DM identifier, split at underscores and case changes.

    ``RegisterSignal`` gives ``["Register", "Signal"]``, ``dropItemToGround``
    gives ``["drop", "Item", "To", "Ground"]`` and ``HTMLParser`` gives
    ``["HTML", "Parser"]``. Non-ASCII letters are dropped, so the words are
    only ever an addition to the identifier itself.
    """
    return _WORD.findall(name)


def camel_words(text: str) -> str:
    """The words of every camelCase identifier in *text*, space-separated.

    FTS5's unicode61 tokenizer splits ``adjust_brute_loss`` at the underscores
    but keeps ``RegisterSignal`` as one token, so "register a signal" could not
    reach it. The index stores these words next to the name and path. Parts
    the tokenizer already separates are left out, so a snake_case name gets
    nothing extra and its bm25 weight does not change.
    """
    words: list[str] = []
    for chunk in re.split(r"[^0-9A-Za-z]+", text):
        parts = name_words(chunk)
        if len(parts) > 1:
            words.extend(parts)
    return " ".join(words)


class SchemaMismatch(RuntimeError):
    """The database was built by a different schema version."""

    def __init__(self, found: int, expected: int) -> None:
        super().__init__(f"index uses schema v{found}, this build needs v{expected}")
        self.found = found
        self.expected = expected

# The triggers that keep symbols_path_tri in step with symbols. A full build
# drops them (see suspend_path_trigram) and rebuilds the index once at the end,
# which is much cheaper than one index write per inserted symbol.
PATH_TRIGRAM_TRIGGER_NAMES = ("symbols_path_tri_ai", "symbols_path_tri_ad")
PATH_TRIGRAM_TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS symbols_path_tri_ai AFTER INSERT ON symbols BEGIN
    INSERT INTO symbols_path_tri(rowid, path) VALUES (new.id, new.path);
END""",
    """CREATE TRIGGER IF NOT EXISTS symbols_path_tri_ad AFTER DELETE ON symbols BEGIN
    INSERT INTO symbols_path_tri(symbols_path_tri, rowid, path)
    VALUES ('delete', old.id, old.path);
END""",
)

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id       INTEGER PRIMARY KEY,
    path     TEXT NOT NULL UNIQUE,
    loc      INTEGER NOT NULL DEFAULT 0,
    sha1     TEXT NOT NULL,
    size     INTEGER NOT NULL DEFAULT -1,
    mtime    REAL NOT NULL DEFAULT 0,
    indexed_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS symbols (
    id          INTEGER PRIMARY KEY,
    file_id     INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    path        TEXT NOT NULL,
    name        TEXT NOT NULL,
    parent      TEXT,
    signature   TEXT,
    start_line  INTEGER NOT NULL,
    end_line    INTEGER NOT NULL,
    start_byte  INTEGER NOT NULL,
    end_byte    INTEGER NOT NULL,
    flags       TEXT NOT NULL DEFAULT '',
    doc         TEXT,
    body_hash   TEXT
);

CREATE INDEX IF NOT EXISTS idx_symbols_path   ON symbols(path);
CREATE INDEX IF NOT EXISTS idx_symbols_parent ON symbols(parent);
CREATE INDEX IF NOT EXISTS idx_symbols_name   ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_name_nocase ON symbols(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_symbols_kind   ON symbols(kind);
CREATE INDEX IF NOT EXISTS idx_symbols_file   ON symbols(file_id);

CREATE TABLE IF NOT EXISTS calls (
    id               INTEGER PRIMARY KEY,
    caller_symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    file_id          INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    callee_raw       TEXT NOT NULL,
    callee_path      TEXT,
    resolution       TEXT NOT NULL DEFAULT 'unresolved',
    kind             TEXT NOT NULL DEFAULT 'call',
    line             INTEGER NOT NULL,
    col              INTEGER NOT NULL,
    synthetic        INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_calls_caller   ON calls(caller_symbol_id);
CREATE INDEX IF NOT EXISTS idx_calls_callee   ON calls(callee_path);
CREATE INDEX IF NOT EXISTS idx_calls_raw      ON calls(callee_raw);
CREATE INDEX IF NOT EXISTS idx_calls_file     ON calls(file_id);
CREATE INDEX IF NOT EXISTS idx_calls_synthetic ON calls(synthetic) WHERE synthetic = 1;

CREATE TABLE IF NOT EXISTS inherits (
    id        INTEGER PRIMARY KEY,
    file_id   INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    child     TEXT NOT NULL,
    parent    TEXT NOT NULL,
    explicit  INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_inherits_child  ON inherits(child);
CREATE INDEX IF NOT EXISTS idx_inherits_parent ON inherits(parent);
CREATE INDEX IF NOT EXISTS idx_inherits_file   ON inherits(file_id);

-- Every declaration of every type path, including the ones dedupe removes.
-- When the kept declaration is deleted, these say which files must be
-- re-indexed so another declaration can take its place.
CREATE TABLE IF NOT EXISTS type_declarations (
    path     TEXT NOT NULL,
    file_id  INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    span     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (path, file_id)
);

CREATE INDEX IF NOT EXISTS idx_type_decl_file ON type_declarations(file_id);

CREATE TABLE IF NOT EXISTS defines (
    id      INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    name    TEXT NOT NULL,
    value   TEXT,
    line    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_defines_name ON defines(name);
CREATE INDEX IF NOT EXISTS idx_defines_file ON defines(file_id);

CREATE TABLE IF NOT EXISTS signals (
    id               INTEGER PRIMARY KEY,
    file_id          INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    kind             TEXT NOT NULL,
    signal           TEXT NOT NULL,
    target_raw       TEXT,
    handler_raw      TEXT,
    handler_path     TEXT,
    caller_symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    line             INTEGER NOT NULL,
    col              INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_signals_signal ON signals(signal);
CREATE INDEX IF NOT EXISTS idx_signals_kind   ON signals(kind);
CREATE INDEX IF NOT EXISTS idx_signals_file   ON signals(file_id);
CREATE INDEX IF NOT EXISTS idx_signals_caller ON signals(caller_symbol_id);

CREATE TABLE IF NOT EXISTS narrowings (
    id         INTEGER PRIMARY KEY,
    file_id    INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    proc_path  TEXT NOT NULL,
    name       TEXT NOT NULL,
    type       TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_narrowings_proc ON narrowings(proc_path);
CREATE INDEX IF NOT EXISTS idx_narrowings_file ON narrowings(file_id);

CREATE TABLE IF NOT EXISTS macro_calls (
    id        INTEGER PRIMARY KEY,
    file_id   INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    name      TEXT NOT NULL,
    args      TEXT NOT NULL,
    line      INTEGER NOT NULL,
    body_vars TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_macro_calls_file ON macro_calls(file_id);

CREATE TABLE IF NOT EXISTS params (
    id        INTEGER PRIMARY KEY,
    file_id   INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    proc_path TEXT NOT NULL,
    name      TEXT NOT NULL,
    type      TEXT,
    position  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_params_proc ON params(proc_path);
CREATE INDEX IF NOT EXISTS idx_params_file ON params(file_id);

CREATE TABLE IF NOT EXISTS locals (
    id        INTEGER PRIMARY KEY,
    file_id   INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    proc_path TEXT NOT NULL,
    name      TEXT NOT NULL,
    type      TEXT,
    line      INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_locals_proc ON locals(proc_path);
CREATE INDEX IF NOT EXISTS idx_locals_file ON locals(file_id);

CREATE TABLE IF NOT EXISTS embeddings (
    symbol_id INTEGER PRIMARY KEY REFERENCES symbols(id) ON DELETE CASCADE,
    model     TEXT NOT NULL,
    dim       INTEGER NOT NULL,
    vector    BLOB NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_embeddings_model ON embeddings(model);

-- Substring search over paths. A trigram index answers `LIKE '%text%'` for
-- patterns of three or more characters without scanning every symbol. It is
-- an external-content index over symbols.path, kept in step by the triggers
-- in PATH_TRIGRAM_TRIGGERS, so every insert and delete path maintains it.
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_path_tri USING fts5(
    path, content='symbols', content_rowid='id', tokenize='trigram'
);

CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
    path,
    name,
    signature,
    doc,
    body,
    tokenize = 'unicode61'
);

-- Stemmed words of every proc, verb, type and documented var, for ranking
-- natural-language questions (see rank.py, which writes the rows). The trigger
-- covers every way a symbol goes away, including the cascade from `files`.
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    name, owner, label, args, doc, type_doc, body, tokenize = 'unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS search_vocab USING fts5vocab(search_fts, row);

CREATE TRIGGER IF NOT EXISTS search_fts_delete AFTER DELETE ON symbols BEGIN
    DELETE FROM search_fts WHERE rowid = old.id;
END;
"""


@dataclass
class SymbolRow:
    file_id: int
    kind: str
    path: str
    name: str
    parent: str | None
    signature: str | None
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    flags: str = ""
    doc: str | None = None
    body_hash: str | None = None


@dataclass
class CallRow:
    caller_symbol_id: int | None
    file_id: int
    callee_raw: str
    callee_path: str | None
    resolution: str
    kind: str
    line: int
    col: int
    synthetic: int = 0


@dataclass
class SignalRow:
    """A signal registration or emission found in a proc body."""

    file_id: int
    kind: str  # 'register' | 'emit'
    signal: str
    target_raw: str | None
    handler_raw: str | None
    handler_path: str | None
    caller_symbol_id: int | None
    line: int
    col: int


def connect(db_path: str | Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    # A `ci` run and an `index` run can overlap in a pipeline; without a
    # timeout the second writer fails immediately with "database is locked".
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def connect_readonly(db_path: str | Path) -> sqlite3.Connection:
    """Open an existing index for reading only; any write raises OperationalError."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    """Stored schema version, or 0 for a fresh/legacy database."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.OperationalError:
        return 0
    if row is None:
        return 0
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return 0


class IndexIncomplete(RuntimeError):
    """The index was caught mid-refresh, or a refresh was interrupted."""


def ensure_complete(conn: sqlite3.Connection) -> None:
    """Refuse to answer from an index that is not complete.

    The indexer writes files, dedupes types and resolves calls in one
    transaction, so a reader only ever sees a complete index. Two states still
    reach this check: a database whose first build has not committed yet (no
    tables), and an index left by an older build of dm-oracle, which committed
    the file rows and a `needs_resolve` marker before resolving and could be
    interrupted in between. Both refuse instead of answering from a partial graph.
    """
    try:
        flag = get_meta(conn, "needs_resolve", "0")
    except sqlite3.OperationalError as exc:
        raise IndexIncomplete(
            "the index is still being built; retry when `oracle index` finishes"
        ) from exc
    if flag == "1":
        raise IndexIncomplete(
            "the index is being refreshed or an earlier refresh was interrupted; "
            "retry, or run `oracle index` to finish it"
        )


def begin_read(conn: sqlite3.Connection) -> None:
    """Pin one snapshot for every later read on *conn*, then check it is complete.

    In WAL mode each statement outside a transaction reads the latest commit,
    so a command that runs many queries could mix two refreshes (symbol ids
    change on re-index). A deferred BEGIN plus the first read fixes the
    snapshot until the connection commits or closes; writers are not blocked.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN")
    ensure_complete(conn)


def is_old_index(conn: sqlite3.Connection) -> int | None:
    """Version of an existing index that must be rebuilt, else ``None``.

    A brand-new database has no tables yet and returns ``None``. A database
    that has tables but no ``schema_version`` row is a pre-versioning index:
    report it as version 0 so callers show the rebuild hint instead of dying
    later with a bare ``OperationalError`` on a missing column.
    """
    version = schema_version(conn)
    if version == SCHEMA_VERSION:
        return None
    has_files = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'files'"
    ).fetchone()
    if version == 0 and not has_files:
        return None
    return version


def init_schema(conn: sqlite3.Connection) -> None:
    """Create missing tables without hiding an older schema.

    ``CREATE TABLE IF NOT EXISTS`` cannot add columns, so an old database would
    look fine and then fail on insert. If the stored version differs, leave the
    database untouched; callers decide whether to rebuild. The check runs before
    the script because ``CREATE INDEX`` on a missing column would fail first.
    """
    previous = is_old_index(conn)
    if previous is not None:
        return
    conn.executescript(SCHEMA)
    for statement in PATH_TRIGRAM_TRIGGERS:
        conn.execute(statement)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


def _schema_statements() -> tuple[str, ...]:
    """SCHEMA split into single statements, without its PRAGMAs."""
    statements: list[str] = []
    pending = ""
    for line in SCHEMA.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            statement = pending.strip()
            pending = ""
            if not statement.upper().startswith("PRAGMA"):
                statements.append(statement)
    return tuple(statements)


_SCHEMA_STATEMENTS = _schema_statements()


def create_schema(conn: sqlite3.Connection) -> None:
    """`init_schema` without the commit, for use inside a write transaction.

    ``executescript`` commits before it runs, so the indexer creates the
    tables statement by statement instead: a reader never sees the new, empty
    tables of an index that is still being built.
    """
    for statement in _SCHEMA_STATEMENTS:
        conn.execute(statement)
    for statement in PATH_TRIGRAM_TRIGGERS:
        conn.execute(statement)
    set_meta(conn, "schema_version", str(SCHEMA_VERSION))


def suspend_path_trigram(conn: sqlite3.Connection) -> None:
    """Drop the path-trigram triggers for a full build.

    Each symbol insert otherwise writes a trigram entry as it happens. The
    indexer calls resume_path_trigram once the build is done, which rebuilds
    the index from symbols in one pass. Both must run in the same transaction
    as the symbol writes: DDL does not open one on its own, so this begins it,
    and a rollback then restores the triggers along with the rows.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN")
    for name in PATH_TRIGRAM_TRIGGER_NAMES:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")


def resume_path_trigram(conn: sqlite3.Connection) -> None:
    """Refill symbols_path_tri from symbols and recreate its triggers.

    The fill reads symbols in rowid order on purpose. FTS5's own 'rebuild'
    reads the content table with a plain SELECT, which SQLite answers from the
    covering path index, so rows arrive in path order; out-of-order rowids made
    the build about four times slower (6.9 s against 1.8 s on tgstation).
    """
    conn.execute("INSERT INTO symbols_path_tri(symbols_path_tri) VALUES ('delete-all')")
    conn.execute("INSERT INTO symbols_path_tri(rowid, path) SELECT id, path FROM symbols ORDER BY id")
    for statement in PATH_TRIGRAM_TRIGGERS:
        conn.execute(statement)


def reset(conn: sqlite3.Connection) -> None:
    """Drop and recreate every table inside the caller's write transaction.

    Nothing is committed here: a forced rebuild drops, refills and resolves in
    one transaction, so readers keep the previous complete index until the
    rebuild commits, and a failed rebuild rolls back to it. VACUUM cannot run
    inside a transaction; the rebuild reuses the freed pages instead, and the
    indexer returns any left over with `release_free_pages` after the commit.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    tables = [
        "symbols_path_tri",
        "symbols_fts",
        "search_vocab",
        "search_fts",
        "embeddings",
        "calls",
        "inherits",
        "type_declarations",
        "defines",
        "params",
        "locals",
        "signals",
        "narrowings",
        "macro_calls",
        "symbols",
        "files",
        "meta",
    ]
    for table in tables:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    create_schema(conn)


def prepare_writer(conn: sqlite3.Connection) -> None:
    """Settings a writer needs before its transaction opens.

    Both PRAGMAs are refused or ignored inside a transaction. ``auto_vacuum``
    only takes effect on a database that has no tables yet, so a new index
    starts in INCREMENTAL mode and `release_free_pages` can shrink it later.
    """
    if conn.in_transaction:
        conn.commit()
    conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
    conn.execute("PRAGMA journal_mode = WAL")


def release_free_pages(conn: sqlite3.Connection) -> None:
    """Return free pages to the file system (INCREMENTAL auto_vacuum only).

    Best effort: the index is already committed, so a busy database only
    means the file stays larger until the next forced rebuild.
    """
    try:
        if conn.execute("PRAGMA freelist_count").fetchone()[0]:
            # executescript steps the pragma to completion. With execute(),
            # older SQLite (3.45, as bundled with Python 3.11 on CI) frees
            # only one page per statement.
            conn.executescript("PRAGMA incremental_vacuum;")
            conn.commit()
    except sqlite3.OperationalError:
        conn.rollback()


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def insert_file(
    conn: sqlite3.Connection,
    path: str,
    loc: int,
    sha1: str,
    mtime: float,
    size: int = -1,
) -> int:
    conn.execute(
        "INSERT INTO files(path, loc, sha1, size, mtime, indexed_at) "
        "VALUES(?, ?, ?, ?, ?, strftime('%s','now')) "
        "ON CONFLICT(path) DO UPDATE SET loc=excluded.loc, sha1=excluded.sha1, "
        "size=excluded.size, mtime=excluded.mtime, indexed_at=excluded.indexed_at",
        (path, loc, sha1, size, mtime),
    )
    # `lastrowid` is not reliable after an upsert that took the UPDATE branch,
    # so read the id back explicitly.
    row = conn.execute("SELECT id FROM files WHERE path = ?", (path,)).fetchone()
    return int(row["id"])


def insert_symbols(conn: sqlite3.Connection, rows: Sequence[SymbolRow]) -> list[int]:
    ids: list[int] = []
    for row in rows:
        cur = conn.execute(
            "INSERT INTO symbols(file_id, kind, path, name, parent, signature, start_line, "
            "end_line, start_byte, end_byte, flags, doc, body_hash) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.file_id,
                row.kind,
                row.path,
                row.name,
                row.parent,
                row.signature,
                row.start_line,
                row.end_line,
                row.start_byte,
                row.end_byte,
                row.flags,
                row.doc,
                row.body_hash,
            ),
        )
        ids.append(int(cur.lastrowid))
    return ids


def _with_words(text: str) -> str:
    words = camel_words(text)
    return f"{text} {words}" if words else text


def insert_fts(conn: sqlite3.Connection, symbol_id: int, path: str, name: str,
               signature: str | None, doc: str | None, body: str) -> None:
    conn.execute(
        "INSERT INTO symbols_fts(rowid, path, name, signature, doc, body) VALUES(?, ?, ?, ?, ?, ?)",
        (symbol_id, _with_words(path), _with_words(name), signature or "", doc or "", body),
    )


def insert_calls(conn: sqlite3.Connection, rows: Iterable[CallRow]) -> None:
    conn.executemany(
        "INSERT INTO calls(caller_symbol_id, file_id, callee_raw, callee_path, resolution, kind, line, col, synthetic) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                r.caller_symbol_id,
                r.file_id,
                r.callee_raw,
                r.callee_path,
                r.resolution,
                r.kind,
                r.line,
                r.col,
                r.synthetic,
            )
            for r in rows
        ],
    )


def insert_signals(conn: sqlite3.Connection, rows: Iterable[SignalRow]) -> None:
    conn.executemany(
        "INSERT INTO signals(file_id, kind, signal, target_raw, handler_raw, handler_path, "
        "caller_symbol_id, line, col) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                r.file_id,
                r.kind,
                r.signal,
                r.target_raw,
                r.handler_raw,
                r.handler_path,
                r.caller_symbol_id,
                r.line,
                r.col,
            )
            for r in rows
        ],
    )


def insert_narrowings(
    conn: sqlite3.Connection, rows: Iterable[tuple[int, str, str, str, int, int]]
) -> None:
    conn.executemany(
        "INSERT INTO narrowings(file_id, proc_path, name, type, start_line, end_line) "
        "VALUES(?, ?, ?, ?, ?, ?)",
        list(rows),
    )


def insert_inherits(conn: sqlite3.Connection, file_id: int, rows: Iterable[tuple[str, str, int]]) -> None:
    conn.executemany(
        "INSERT INTO inherits(file_id, child, parent, explicit) VALUES(?, ?, ?, ?)",
        [(file_id, child, parent, explicit) for child, parent, explicit in rows],
    )


def parent_map(conn: sqlite3.Connection) -> dict[str, str]:
    """Return ``{child: parent}`` from ``inherits``, with ``explicit=1`` winning."""
    parents: dict[str, str] = {}
    for row in conn.execute("SELECT child, parent FROM inherits ORDER BY explicit, child, parent"):
        parents[row["child"]] = row["parent"]
    return parents


def walk_ancestors(
    type_path: str | None,
    parents: Mapping[str, str],
    max_depth: int = 32,
) -> list[str]:
    """Return *type_path* and its ancestors, nearest first."""
    if not type_path or max_depth <= 0:
        return []
    chain: list[str] = []
    seen: set[str] = set()
    current: str | None = type_path
    while current and current not in seen and len(chain) < max_depth:
        seen.add(current)
        chain.append(current)
        nxt = parents.get(current)
        if nxt is None:
            stripped = current.rstrip("/")
            if stripped.count("/") > 1:
                nxt = stripped.rsplit("/", 1)[0] or None
            if nxt is None:
                nxt = BUILTIN_PARENTS.get(stripped or current)
        current = nxt
    return chain


def inheritance_chain(
    conn: sqlite3.Connection,
    type_path: str | None,
    max_depth: int = 32,
    parents: Mapping[str, str] | None = None,
) -> list[str]:
    """Return *type_path* and its ancestors, nearest first."""
    if not type_path or max_depth <= 0:
        return []
    if parents is not None:
        return walk_ancestors(type_path, parents, max_depth=max_depth)
    chain: list[str] = []
    seen: set[str] = set()
    current: str | None = type_path
    while current and current not in seen and len(chain) < max_depth:
        seen.add(current)
        chain.append(current)
        row = conn.execute(
            "SELECT parent FROM inherits WHERE child = ? "
            "ORDER BY explicit DESC, parent DESC LIMIT 1",
            (current,),
        ).fetchone()
        if row is not None:
            current = row["parent"]
            continue
        stripped = current.rstrip("/")
        if stripped.count("/") > 1:
            current = stripped.rsplit("/", 1)[0] or None
        else:
            current = BUILTIN_PARENTS.get(stripped or current)
    return chain


def insert_defines(conn: sqlite3.Connection, rows: Iterable[tuple[int, str, str | None, int]]) -> None:
    conn.executemany(
        "INSERT INTO defines(file_id, name, value, line) VALUES(?, ?, ?, ?)",
        list(rows),
    )


def insert_params(conn: sqlite3.Connection, file_id: int, rows: Iterable[tuple[str, str, str | None, int]]) -> None:
    conn.executemany(
        "INSERT INTO params(file_id, proc_path, name, type, position) VALUES(?, ?, ?, ?, ?)",
        [(file_id, proc_path, name, type_, position) for proc_path, name, type_, position in rows],
    )


def insert_macro_calls(
    conn: sqlite3.Connection, file_id: int, rows: Iterable[tuple[str, str, int, str]]
) -> None:
    conn.executemany(
        "INSERT INTO macro_calls(file_id, name, args, line, body_vars) VALUES(?, ?, ?, ?, ?)",
        [(file_id, name, args, line, body_vars) for name, args, line, body_vars in rows],
    )


def insert_locals(conn: sqlite3.Connection, file_id: int, rows: Iterable[tuple[str, str, str | None, int]]) -> None:
    conn.executemany(
        "INSERT INTO locals(file_id, proc_path, name, type, line) VALUES(?, ?, ?, ?, ?)",
        [(file_id, proc_path, name, type_, line) for proc_path, name, type_, line in rows],
    )


def delete_file(conn: sqlite3.Connection, file_id: int) -> None:
    """Remove a file and everything derived from it."""
    conn.execute(
        "DELETE FROM symbols_fts WHERE rowid IN (SELECT id FROM symbols WHERE file_id = ?)",
        (file_id,),
    )
    conn.execute("DELETE FROM files WHERE id = ?", (file_id,))


def stats(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in (
        "files", "symbols", "calls", "defines", "inherits",
        "params", "locals", "signals", "narrowings",
    ):
        out[table] = int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
    out["calls_synthetic"] = int(
        conn.execute("SELECT COUNT(*) AS n FROM calls WHERE synthetic = 1").fetchone()["n"]
    )
    out["loc"] = int(conn.execute("SELECT COALESCE(SUM(loc), 0) AS n FROM files").fetchone()["n"])
    return out
