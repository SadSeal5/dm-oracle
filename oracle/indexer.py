"""Index orchestration: parse files, write rows, resolve the call graph."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator

from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)

from . import rank, store
from .config import RepoPaths, iter_dm_files
from .parser import (
    IMPLICIT_TYPE_FLAG, MACRO_BODY_FLAG, ParsedFile, ParsedSymbol, parse_file, parse_source,
)
from .resolve import materialize_macro_procs, resolve_all

console = Console()

MAX_FTS_BODY = 40_000
# Prefix on the stored digest of a file whose parse failed. A real SHA-1 is 40
# hex characters, so a quarantined row never matches an honest digest.
FAILED_DIGEST_PREFIX = "failed:"


@dataclass
class IndexReport:
    files_seen: int = 0
    files_indexed: int = 0
    files_skipped: int = 0
    files_removed: int = 0
    files_failed: int = 0
    symbols: int = 0
    calls: int = 0
    resolutions: dict[str, int] = field(default_factory=dict)
    elapsed: float = 0.0
    errors: list[tuple[str, str]] = field(default_factory=list)
    # Paths whose kept declaration was deleted in this run, and the files this
    # run has already handled. Declarers of a touched path are re-indexed so a
    # surviving declaration can become the kept one.
    touched_types: set[str] = field(default_factory=set)
    visited: set[str] = field(default_factory=set)


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _existing_files(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {row["path"]: row for row in conn.execute("SELECT id, path, sha1, mtime, size FROM files")}


def _stored_defines(conn: sqlite3.Connection) -> dict[str, str] | None:
    """The build defines the index was built with, or None when preprocessing is off."""
    try:
        raw = store.get_meta(conn, "preprocess_defines", "off")
    except sqlite3.OperationalError:  # a brand-new database has no meta table yet
        return None
    if raw in (None, "off"):
        return None
    return {str(k): str(v) for k, v in json.loads(raw).items()}


def _fingerprint_matches(prev: sqlite3.Row, stat: os.stat_result) -> bool:
    """Fast staleness check: an unchanged file is not read at all.

    Residual risk, accepted deliberately: a write that preserves both size and
    mtime (mtime-preserving sync tools, coarse-granularity filesystems) is
    invisible here and the SHA-1 fallback never runs. Hashing every file on
    every walk would defeat the purpose of the fast path, so this is
    documented rather than hidden.
    """
    return prev["size"] == stat.st_size and prev["mtime"] == stat.st_mtime


def _write_parsed(conn: sqlite3.Connection, parsed: ParsedFile, file_id: int) -> tuple[int, int]:
    symbol_rows: list[store.SymbolRow] = []
    for sym in parsed.symbols:
        symbol_rows.append(
            store.SymbolRow(
                file_id=file_id,
                kind=sym.kind,
                path=sym.path,
                name=sym.name,
                parent=sym.parent,
                signature=sym.signature,
                start_line=sym.start_line,
                end_line=sym.end_line,
                start_byte=sym.start_byte,
                end_byte=sym.end_byte,
                flags=sym.flags,
                doc=sym.doc,
                body_hash=sym.body_hash,
            )
        )

    ids = store.insert_symbols(conn, symbol_rows)

    for symbol_id, sym in zip(ids, parsed.symbols):
        body = sym.body[:MAX_FTS_BODY]
        store.insert_fts(conn, symbol_id, sym.path, sym.name, sym.signature, sym.doc, body)
    rank.index_symbols(conn, ids, parsed.symbols, MAX_FTS_BODY)

    # The span is what dedupe compares, so the best declaration can be chosen
    # from this table without parsing the other files.
    conn.executemany(
        "INSERT OR IGNORE INTO type_declarations(path, file_id, span) VALUES (?, ?, ?)",
        [
            (sym.path, file_id, sym.end_byte - sym.start_byte)
            for sym in parsed.symbols
            if sym.kind == "type"
        ],
    )

    path_to_id: dict[str, int] = {}
    for symbol_id, sym in zip(ids, parsed.symbols):
        if sym.kind in ("proc", "verb"):
            path_to_id[sym.path] = symbol_id

    call_rows: list[store.CallRow] = []
    for call in parsed.calls:
        call_rows.append(
            store.CallRow(
                caller_symbol_id=path_to_id.get(call.caller_path or ""),
                file_id=file_id,
                callee_raw=call.callee_raw,
                callee_path=None,
                resolution="unresolved",
                kind=call.kind,
                line=call.line,
                col=call.col,
            )
        )
    store.insert_calls(conn, call_rows)
    store.insert_signals(
        conn,
        [
            store.SignalRow(
                file_id=file_id,
                kind=signal.kind,
                signal=signal.signal,
                target_raw=signal.target_raw,
                handler_raw=signal.handler_raw,
                handler_path=None,
                caller_symbol_id=path_to_id.get(signal.caller_path or ""),
                line=signal.line,
                col=signal.col,
            )
            for signal in parsed.signals
        ],
    )
    store.insert_narrowings(
        conn,
        [
            (file_id, proc_path, name, type_, start_line, end_line)
            for proc_path, name, type_, start_line, end_line in parsed.narrowings
        ],
    )
    store.insert_inherits(conn, file_id, parsed.inherits)
    store.insert_defines(conn, [(file_id, name, value, line) for name, value, line in parsed.defines])
    store.insert_params(conn, file_id, parsed.params)
    store.insert_locals(conn, file_id, parsed.locals)
    store.insert_macro_calls(conn, file_id, parsed.macro_calls)
    return len(ids), len(call_rows)


def _dedupe(conn: sqlite3.Connection) -> None:
    """Collapse repeated type declarations and inheritance edges.

    Every ``/obj/item/foo`` declaration re-declares its intermediate path
    segments (``/obj``, ``/obj/item``), so the raw index contains tens of
    thousands of duplicate type rows. Keep the largest declaration per path.
    """
    conn.execute("DROP TABLE IF EXISTS temp.keep_types")
    conn.execute(
        "CREATE TEMP TABLE keep_types AS "
        "SELECT id FROM ("
        "  SELECT id, ROW_NUMBER() OVER ("
        f"    PARTITION BY path ORDER BY flags = '{IMPLICIT_TYPE_FLAG}', "
        "    (end_byte - start_byte) DESC, id"
        "  ) AS rn FROM symbols WHERE kind = 'type'"
        ") WHERE rn = 1"
    )
    conn.execute(
        "DELETE FROM symbols_fts WHERE rowid IN ("
        "  SELECT id FROM symbols WHERE kind = 'type' AND id NOT IN (SELECT id FROM keep_types)"
        ")"
    )
    conn.execute(
        "DELETE FROM symbols WHERE kind = 'type' AND id NOT IN (SELECT id FROM keep_types)"
    )
    conn.execute("DROP TABLE temp.keep_types")
    conn.execute(
        "DELETE FROM inherits WHERE id NOT IN ("
        "  SELECT MIN(id) FROM inherits GROUP BY file_id, child, parent"
        ")"
    )


def _sync_implicit_types(conn: sqlite3.Connection) -> None:
    """Give a type row to every type that only its procs declare.

    ``/obj/item/pen/sleepy/Initialize()`` declares ``/obj/item/pen/sleepy``, but
    has no line for the type itself, and the parser gives only the levels above
    it a row. Whether any file has such a line is known only over the whole
    index, so this runs after `_dedupe` and once the macro procs have their final
    paths. The row covers the type path in the first proc's header. Rows that
    are still right keep their id.
    """
    declared = {
        row["path"]
        for row in conn.execute(
            "SELECT path FROM symbols WHERE kind = 'type' AND flags != ?", (IMPLICIT_TYPE_FLAG,)
        )
    }
    wanted: dict[str, sqlite3.Row] = {}
    for row in conn.execute(
        """
        SELECT s.parent, s.file_id, s.start_line, s.start_byte, s.flags
        FROM symbols s JOIN files f ON f.id = s.file_id
        WHERE s.kind IN ('proc', 'verb') AND s.parent LIKE '/_%'
        ORDER BY f.path, s.start_line
        """
    ):
        if row["parent"] not in declared:
            wanted.setdefault(row["parent"], row)

    rows: dict[str, store.SymbolRow] = {}
    for path, proc in wanted.items():
        # A macro such as `ADMIN_VERB(...)` does not spell the path out.
        length = len(path.encode()) if proc["flags"] != MACRO_BODY_FLAG else 0
        start = proc["start_byte"] - 1 - length if length else proc["start_byte"]
        parent, _, name = path.rpartition("/")
        rows[path] = store.SymbolRow(
            file_id=proc["file_id"],
            kind="type",
            path=path,
            name=name,
            parent=parent or None,
            signature=None,
            start_line=proc["start_line"],
            end_line=proc["start_line"],
            start_byte=start,
            end_byte=start + length,
            flags=IMPLICIT_TYPE_FLAG,
            doc=None,
            body_hash=None,
        )

    outdated = []
    for old in conn.execute(
        "SELECT id, path, file_id, start_line, start_byte, end_byte FROM symbols "
        "WHERE kind = 'type' AND flags = ?",
        (IMPLICIT_TYPE_FLAG,),
    ).fetchall():
        new = rows.get(old["path"])
        if new is not None and (new.file_id, new.start_line, new.start_byte, new.end_byte) == (
            old["file_id"], old["start_line"], old["start_byte"], old["end_byte"]
        ):
            del rows[old["path"]]
        else:
            outdated.append((old["id"],))
    conn.executemany("DELETE FROM symbols_fts WHERE rowid = ?", outdated)
    conn.executemany("DELETE FROM symbols WHERE id = ?", outdated)

    fresh = list(rows.values())
    ids = store.insert_symbols(conn, fresh)
    for symbol_id, row in zip(ids, fresh):
        store.insert_fts(conn, symbol_id, row.path, row.name, None, None, "")
    rank.index_symbols(
        conn,
        ids,
        [
            ParsedSymbol(
                kind="type", path=row.path, name=row.name, parent=row.parent, signature=None,
                start_line=row.start_line, end_line=row.end_line,
                start_byte=row.start_byte, end_byte=row.end_byte,
            )
            for row in fresh
        ],
        MAX_FTS_BODY,
    )


def _finish_types(
    conn: sqlite3.Connection,
    paths: RepoPaths,
    report: IndexReport,
    defines: dict[str, str] | None = None,
) -> None:
    """Settle macro procs and type rows once every file's rows are written."""
    # First, because a macro such as `SUBSYSTEM_DEF` declares a type as well.
    lost: set[str] = set()
    materialize_macro_procs(conn, lost)
    if lost:
        # An earlier dedupe may have dropped other declarations of these types.
        report.touched_types |= lost
        _reindex_declarers(conn, paths, report, defines=defines)
        materialize_macro_procs(conn)
    _dedupe(conn)
    _sync_implicit_types(conn)
    _refresh_type_hashes(conn)


def _refresh_type_hashes(conn: sqlite3.Connection) -> None:
    """Give each kept type a hash over the vars of *every* declaration of it.

    Dedupe keeps one declaration per path, so the kept row's own body hash
    ignores a default that is declared in another file. Var rows are never
    deduped, so they still hold every declaration's vars. The hash is over
    sorted ``(name, text hash)`` pairs, so a changed default anywhere changes it.
    """
    members: dict[str, list[str]] = {}
    for parent, name, body_hash in conn.execute(
        "SELECT parent, name, body_hash FROM symbols WHERE kind = 'var' AND parent IS NOT NULL"
    ):
        members.setdefault(parent, []).append(f"{name}\t{body_hash or ''}")
    updates = []
    for type_id, path in conn.execute("SELECT id, path FROM symbols WHERE kind = 'type'").fetchall():
        digest = hashlib.sha1(
            "\n".join(sorted(members.get(path, ()))).encode("utf-8", "replace")
        ).hexdigest()
        updates.append((digest, type_id))
    conn.executemany("UPDATE symbols SET body_hash = ? WHERE id = ?", updates)


def _forget_file(conn: sqlite3.Connection, file_id: int, rel: str, report: IndexReport) -> None:
    """Delete a file's rows, remembering which type paths it kept."""
    report.visited.add(rel)
    report.touched_types.update(
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT path FROM symbols WHERE file_id = ? AND kind = 'type'", (file_id,)
        )
    )
    store.delete_file(conn, file_id)


def _best_declarer(conn: sqlite3.Connection, type_path: str) -> str | None:
    """The file whose declaration of *type_path* dedupe would keep, if re-parsed.

    Same rule as `_dedupe`: the largest span, then a stable tie-break.
    """
    row = conn.execute(
        """
        SELECT f.path FROM type_declarations td
        JOIN files f ON f.id = td.file_id
        WHERE td.path = ?
        ORDER BY td.span DESC, f.path
        LIMIT 1
        """,
        (type_path,),
    ).fetchone()
    return row[0] if row is not None else None


def _reindex_declarers(
    conn: sqlite3.Connection,
    paths: RepoPaths,
    report: IndexReport,
    defines: dict[str, str] | None = None,
) -> None:
    """Re-parse the best remaining declaration of every type whose kept row was lost.

    Dedupe keeps one declaration per type path. When that declaration is gone
    (its file changed or was removed), the next-largest declaration in an
    unchanged file has no rows, so the type vanishes until a full rebuild. Only
    that one declaration is re-parsed, and only when its file was not already
    handled in this run. Re-parsing can delete more kept rows, so this repeats
    until nothing new is touched.
    """
    done: set[str] = set()
    while True:
        pending = report.touched_types - done
        if not pending:
            return
        done |= pending
        for type_path in sorted(pending):
            rel = _best_declarer(conn, type_path)
            if rel is None or rel in report.visited:
                continue
            path = paths.root / rel
            try:
                stat = path.stat()
                data = path.read_bytes()
            except OSError as exc:
                report.files_failed += 1
                report.errors.append((rel, f"read error: {exc}"))
                continue
            row = conn.execute("SELECT id FROM files WHERE path = ?", (rel,)).fetchone()
            _index_one(conn, paths, path, rel, stat, _sha1(data), row, report, data=data, defines=defines)


def _index_one(
    conn: sqlite3.Connection,
    paths: RepoPaths,
    path: Path,
    rel: str,
    stat,
    digest: str,
    prev: sqlite3.Row | None,
    report: IndexReport,
    data: bytes | None = None,
    defines: dict[str, str] | None = None,
    parsed: ParsedFile | None = None,
) -> None:
    """Replace one file's rows in the index with freshly parsed ones.

    *data* is the already-read content (used for the digest); passing it avoids
    a second read, so the hashed bytes and the parsed bytes are the same.
    *parsed* is that content already parsed (by a worker process).
    """
    report.visited.add(rel)
    if prev is not None:
        _forget_file(conn, int(prev["id"]), rel, report)
    if parsed is None:
        parsed = (
            parse_source(data, rel, defines)
            if data is not None
            else parse_file(path, paths.root, defines)
        )
    if parsed.error:
        # Quarantine: a failed parse must not look like a successful one. The
        # stored digest carries a prefix no SHA-1 can equal, and the mtime/size
        # fingerprint is set to values no real file has, so the next run re-reads
        # and re-parses the file instead of trusting it. No partial symbols or
        # calls are written, so `ci` and `impact` cannot report a false "clean".
        report.files_failed += 1
        report.errors.append((rel, parsed.error))
        store.insert_file(conn, rel, parsed.loc, FAILED_DIGEST_PREFIX + digest, -1.0, -1)
        report.files_indexed += 1  # its old rows were removed, so resolution must rerun
        return
    file_id = store.insert_file(conn, rel, parsed.loc, digest, stat.st_mtime, stat.st_size)
    symbols, calls = _write_parsed(conn, parsed, file_id)
    report.symbols += symbols
    report.calls += calls
    report.files_indexed += 1


# Parsing is most of a full build and each file parses on its own, so a build
# with many files to parse hands the parsing to worker processes. Writes stay
# in the main process, in file order, so symbol ids and every row come out the
# same as a serial build.
PARALLEL_MIN_FILES = 64
_PARSE_CHUNK = 8


def _default_jobs() -> int:
    return max(1, min(os.cpu_count() or 1, 8))


def _parse_job(job: tuple[bytes, str, dict[str, str] | None]) -> ParsedFile:
    data, rel, defines = job
    parsed = parse_source(data, rel, defines)
    # tree-sitter nodes cannot cross a process boundary, and nothing reads
    # them once parsing is done.
    for symbol in parsed.symbols:
        symbol.node = None
    return parsed


@contextmanager
def _parser(
    count: int, jobs: int, defines: dict[str, str] | None
) -> Iterator[Callable[[Iterable[tuple[bytes, str]]], Iterable[ParsedFile]]]:
    """Yield a function that parses (data, rel) pairs in order.

    Uses a fork-based process pool when there are enough files and more than
    one job; otherwise parses in this process. The pool is created before any
    progress display starts, so no thread is running when it forks.
    """
    use_pool = (
        jobs > 1
        and count >= PARALLEL_MIN_FILES
        and "fork" in multiprocessing.get_all_start_methods()
    )
    if not use_pool:
        yield lambda items: (parse_source(data, rel, defines) for data, rel in items)
        return
    pool = multiprocessing.get_context("fork").Pool(min(jobs, count))
    try:
        yield lambda items: pool.imap(
            _parse_job, ((data, rel, defines) for data, rel in items), chunksize=_PARSE_CHUNK
        )
    finally:
        pool.terminate()
        pool.join()


def run_index(
    paths: RepoPaths,
    force: bool = False,
    quiet: bool = False,
    defines: dict[str, str] | None | str = "keep",
    jobs: int | None = None,
) -> IndexReport:
    """Index the repository.

    *jobs* is the number of parser processes; ``None`` picks one per CPU (up to
    8), and 1 parses in this process.

    *defines* selects the preprocessor mode. ``"keep"`` (the default) reuses what
    the index was built with, so refreshes stay consistent. ``None`` turns the
    preprocessor off, and a dict turns it on with those build defines. A change
    of mode forces a full rebuild, because unchanged files would otherwise keep
    their old parse.
    """
    started = time.perf_counter()
    report = IndexReport()
    conn = store.connect(paths.db_path)
    try:
        previous = store.is_old_index(conn)

        # Check the version *before* touching the schema: `CREATE INDEX` on a
        # column the old database lacks would fail with a confusing OperationalError.
        if previous is not None and not force:
            raise store.SchemaMismatch(previous, store.SCHEMA_VERSION)

        # One write transaction covers the schema, every file write, dedupe and
        # call resolution (see ARCHITECTURE "Index consistency"): WAL readers
        # keep the last complete index until it commits, and a failure rolls
        # back to that index. BEGIN IMMEDIATE takes the writer lock up front.
        store.prepare_writer(conn)
        conn.execute("BEGIN IMMEDIATE")
    except BaseException:
        conn.close()
        raise
    try:
        stored = _stored_defines(conn)
        if isinstance(defines, str):  # "keep"
            defines = stored
        elif defines != stored:
            force = True

        if force:
            store.reset(conn)
        else:
            store.create_schema(conn)
        store.set_meta(conn, "preprocess_defines", json.dumps(defines) if defines is not None else "off")

        existing = _existing_files(conn)
        seen_paths: set[str] = set()
        files = list(iter_dm_files(paths.root))
        report.files_seen = len(files)

        progress = Progress(
            SpinnerColumn(),
            TextColumn("[bold cyan]indexing[/]"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=console,
            disable=quiet,
        )

        # A full build starts from empty tables (a forced rebuild, or a new index).
        full_build = force or conn.execute("SELECT 1 FROM files LIMIT 1").fetchone() is None

        if jobs is None:
            jobs = _default_jobs()

        if full_build:
            # Skip per-symbol trigram writes; the index is rebuilt once at the
            # end of this transaction, after dedupe dropped repeated types.
            store.suspend_path_trigram(conn)

        # Decide what to parse: stat every file, read and hash only those
        # whose fingerprint changed.
        todo: list[tuple[Path, str, os.stat_result, str, sqlite3.Row | None, bytes]] = []
        for path in files:
            rel = path.relative_to(paths.root).as_posix()
            seen_paths.add(rel)
            prev = existing.get(rel)

            try:
                stat = path.stat()
            except OSError as exc:
                report.files_failed += 1
                report.errors.append((rel, f"read error: {exc}"))
                continue

            # Fast path: the mtime+size fingerprint matches, so the content
            # cannot have changed since it was indexed — no read, no parse.
            if prev is not None and not force and _fingerprint_matches(prev, stat):
                report.files_skipped += 1
                continue

            try:
                data = path.read_bytes()
                digest = _sha1(data)
            except OSError as exc:
                report.files_failed += 1
                report.errors.append((rel, f"read error: {exc}"))
                continue

            if prev is not None and not force and prev["sha1"] == digest:
                # Touched but not modified (git checkout, branch switch):
                # refresh the fingerprint so the fast path hits next time.
                conn.execute(
                    "UPDATE files SET mtime = ?, size = ? WHERE id = ?",
                    (stat.st_mtime, stat.st_size, int(prev["id"])),
                )
                report.files_skipped += 1
                continue

            todo.append((path, rel, stat, digest, prev, data))

        # The parser pool (if any) forks before the progress display starts
        # its refresh thread.
        with _parser(len(todo), jobs, defines) as parse, progress:
            task = progress.add_task("files", total=len(todo))
            parsed_files = parse((data, rel) for _path, rel, _stat, _digest, _prev, data in todo)
            for (path, rel, stat, digest, prev, data), parsed in zip(todo, parsed_files):
                _index_one(
                    conn, paths, path, rel, stat, digest, prev, report,
                    data=data, defines=defines, parsed=parsed,
                )
                progress.advance(task)

        # Drop files that disappeared from disk.
        for rel, row in existing.items():
            if rel not in seen_paths:
                _forget_file(conn, int(row["id"]), rel, report)
                report.files_removed += 1
        _reindex_declarers(conn, paths, report, defines=defines)

        if report.files_indexed or report.files_removed or force:
            store.set_meta(conn, "embeddings_dirty", "1")
        # Before the totals: provisional macro bodies become procs or go away.
        _finish_types(conn, paths, report, defines)
        if full_build:
            # Same transaction as the suspend and the symbol writes: a failed
            # build rolls the dropped triggers back with the rows. After the
            # macro procs, so the trigram rebuild covers them.
            store.resume_path_trigram(conn)
        # `report.symbols`/`report.calls` counted rows written this run, before
        # dedupe collapsed repeated type declarations. Report index totals instead.
        totals = store.stats(conn)
        report.symbols = totals["symbols"]
        report.calls = totals["calls"]
        report.resolutions = resolve_all(conn, commit=False)
        # Clears a marker left by an older build that resolved after its commit.
        store.set_meta(conn, "needs_resolve", "0")
        store.set_meta(conn, "indexed_at", str(int(time.time())))
        store.set_meta(conn, "root", str(paths.root))
        conn.commit()
        if force:
            # A rebuild of a smaller tree leaves the dropped tables' surplus
            # pages free; the old reset VACUUMed them away before the build.
            store.release_free_pages(conn)
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()

    report.elapsed = time.perf_counter() - started
    return report


def ensure_fresh(paths: RepoPaths, quiet: bool = True) -> IndexReport | None:
    """Incrementally re-index what changed on disk; ``None`` when already fresh.

    This is the staleness guard for the MCP server: an agent that edits code
    between two tool calls must not be answered from the old index. The check
    is a stat-only walk (mtime + size against the index); only files whose
    fingerprint differs are read and verified by SHA-1, so a no-op call over a
    large tree costs one directory walk and no file reads. (A write that
    preserves both mtime and size is invisible to the fingerprint — see
    `_fingerprint_matches`.)

    Consistency: the file writes, dedupe and call resolution commit as one
    transaction, so a concurrent reader never sees duplicate type rows or
    unresolved call edges, and a crash rolls back to the previous index (whose
    stale fingerprints make the next call retry). A ``needs_resolve`` marker
    left by an older build that committed before resolving is honoured and
    cleared. Re-indexed files get new symbol ids, so `embeddings_dirty` is set
    as well and semantic search pauses until `oracle embed` re-runs.
    """
    if not paths.db_path.exists():
        raise FileNotFoundError(f"no index at {paths.db_path}; run `oracle index` first")

    started = time.perf_counter()
    report = IndexReport()
    conn = store.connect(paths.db_path)
    previous = store.is_old_index(conn)
    if previous is not None:
        conn.close()
        raise store.SchemaMismatch(previous, store.SCHEMA_VERSION)
    try:
        needs_resolve = store.get_meta(conn, "needs_resolve") == "1"
        # Re-parse with the same build defines the index was built with, or an
        # `#ifndef` branch the build excluded would come back on refresh.
        defines = _stored_defines(conn)
        existing = _existing_files(conn)
        changed: list[tuple[Path, str, object, str, bytes]] = []
        fingerprint_updates: list[tuple[float, int, str, str]] = []
        seen: set[str] = set()
        for path in iter_dm_files(paths.root):
            rel = path.relative_to(paths.root).as_posix()
            seen.add(rel)
            prev = existing.get(rel)
            try:
                stat = path.stat()
            except OSError as exc:
                report.files_failed += 1
                report.errors.append((rel, f"read error: {exc}"))
                continue
            if prev is not None and _fingerprint_matches(prev, stat):
                continue
            try:
                data = path.read_bytes()
                digest = _sha1(data)
            except OSError as exc:
                report.files_failed += 1
                report.errors.append((rel, f"read error: {exc}"))
                continue
            if prev is not None and prev["sha1"] == digest:
                fingerprint_updates.append((stat.st_mtime, stat.st_size, rel, digest))
                continue
            changed.append((path, rel, stat, digest, data))

        removed = [rel for rel in existing if rel not in seen]
        if not changed and not removed and not report.errors and not needs_resolve:
            conn.commit()
            if fingerprint_updates:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for mtime, size, rel, digest in fingerprint_updates:
                        conn.execute(
                            "UPDATE files SET mtime = ?, size = ? WHERE path = ? AND sha1 = ?",
                            (mtime, size, rel, digest),
                        )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            return None

        # Close any implicit read transaction before acquiring the writer lock.
        conn.commit()

        # Take the writer lock up front so the re-check below and the write
        # are atomic against a concurrent ensure_fresh. File writes, dedupe and
        # resolution share this one transaction: a reader sees the old index
        # or the new one, never the rows in between, and a failure rolls back.
        conn.execute("BEGIN IMMEDIATE")
        try:
            for mtime, size, rel, digest in fingerprint_updates:
                conn.execute(
                    "UPDATE files SET mtime = ?, size = ? WHERE path = ? AND sha1 = ?",
                    (mtime, size, rel, digest),
                )
            for path, rel, stat, digest, data in changed:
                row = conn.execute(
                    "SELECT id, sha1 FROM files WHERE path = ?", (rel,)
                ).fetchone()
                if row is not None and row["sha1"] == digest:
                    # Another process indexed this exact content between
                    # our walk and the lock; keep its rows.
                    continue
                _index_one(
                    conn, paths, path, rel, stat, digest, row, report, data=data, defines=defines
                )
            for rel in removed:
                row = conn.execute(
                    "SELECT id FROM files WHERE path = ?", (rel,)
                ).fetchone()
                if row is not None:
                    _forget_file(conn, int(row["id"]), rel, report)
                    report.files_removed += 1
            _reindex_declarers(conn, paths, report)
            if report.files_indexed or report.files_removed:
                store.set_meta(conn, "embeddings_dirty", "1")

            _finish_types(conn, paths, report)
            totals = store.stats(conn)
            report.symbols = totals["symbols"]
            report.calls = totals["calls"]
            report.files_seen = len(seen) + len(removed)
            report.resolutions = resolve_all(conn, commit=False)
            # Clears a marker left by an older build that resolved after its commit.
            store.set_meta(conn, "needs_resolve", "0")
            store.set_meta(conn, "indexed_at", str(int(time.time())))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()

    report.elapsed = time.perf_counter() - started
    return report


def print_report(report: IndexReport, db_path: Path) -> None:
    console.print()
    console.print(f"[bold green]index complete[/] in {report.elapsed:.1f}s -> [dim]{db_path}[/]")
    console.print(
        f"  files: {report.files_indexed} indexed, {report.files_skipped} unchanged, "
        f"{report.files_removed} removed, {report.files_failed} failed"
    )
    console.print(f"  symbols: {report.symbols:,}   calls: {report.calls:,}")
    if report.resolutions:
        parts = ", ".join(f"{k}={v:,}" for k, v in sorted(report.resolutions.items(), key=lambda kv: -kv[1]))
        console.print(f"  resolved: {parts}")
    if report.errors:
        console.print(f"  [yellow]{len(report.errors)} file(s) had parse errors[/]")
        for rel, err in report.errors[:5]:
            console.print(f"    [dim]{rel}: {err}[/]")
