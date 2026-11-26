"""MCP server exposing the oracle to agents.

Run it over stdio:

    python -m oracle -r <repo> mcp

The tools return JSON for structured data and Markdown for context bundles, so
an agent can both reason over the graph and paste a ready-made context window.

Before every tool call the index is checked for staleness against the working
tree (stat-only walk; only changed files are re-parsed and re-resolved), so an
agent that edits code between tool calls is answered from the new state. This
is best effort: if the database is locked or unwritable, the answer may be one
edit behind. Disable the check with ``--no-auto-refresh`` or
``ORACLE_AUTO_REFRESH=0``.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from mcp.server.mcpserver import MCPServer

from . import __version__
from . import ci as ci_mod
from . import context as context_mod
from . import embed, indexer, multi, query, store
from .config import RepoPaths


def _auto_refresh_enabled() -> bool:
    value = os.environ.get("ORACLE_AUTO_REFRESH", "").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _hit(hit: query.SymbolHit) -> dict:
    return {
        "path": hit.path,
        "kind": hit.kind,
        "file": hit.file,
        "line": hit.start_line,
        "signature": hit.signature,
        "doc": hit.doc,
    }


def _edge(edge: query.CallEdge) -> dict:
    return {
        "caller": edge.caller_path,
        "callee": edge.callee_path or edge.callee_raw,
        "resolution": edge.resolution,
        "kind": edge.kind,
        # 1 for derived edges (signal emission → handler): the caller did not
        # write this call, so consumers can filter it out of "real" callers.
        "synthetic": bool(edge.synthetic),
        "line": edge.line,
    }


def _impact(node: query.ImpactNode) -> dict:
    return {
        "path": node.symbol.path,
        "file": node.symbol.file,
        "line": node.symbol.start_line,
        "depth": node.depth,
        "callers": [_impact(child) for child in node.children],
    }


def create_server(paths: RepoPaths, auto_refresh: bool | None = None) -> MCPServer:
    root = paths.root
    if auto_refresh is None:
        auto_refresh = _auto_refresh_enabled()

    @contextmanager
    def db() -> Iterator:
        if not paths.db_path.exists():
            raise RuntimeError(
                f"no index at {paths.db_path}; run `oracle -r {root} index` first"
            )
        if auto_refresh:
            # Best effort: a locked or unwritable database must not break the
            # query itself, it only means the answer may be one edit behind.
            try:
                indexer.ensure_fresh(paths)
            except (store.SchemaMismatch, FileNotFoundError, sqlite3.OperationalError, OSError):
                pass
        conn = store.connect(paths.db_path)
        found = store.is_old_index(conn)
        if found is not None:
            conn.close()
            raise RuntimeError(
                f"index uses schema v{found}, this build needs v{store.SCHEMA_VERSION}; "
                f"rebuild it with `oracle -r {root} index --force`"
            )
        try:
            yield conn
        finally:
            conn.close()

    server = MCPServer(
        name="dm-oracle",
        version=__version__,
        instructions=(
            "DreamMaker (BYOND/SS13) codebase oracle. Use oracle_find or oracle_search "
            "to locate symbols, oracle_show for source, oracle_outline for a file's "
            "skeleton, oracle_callers/callees for the call graph (including signal "
            "and callback edges), oracle_impact for change impact, oracle_overrides "
            "for descendant overrides of a proc, oracle_ci for the current diff's "
            "blast radius, and oracle_context to pack a token-budgeted bundle. "
            "All paths are canonical DM paths such as /obj/item/proc/attack_self."
        ),
    )

    @server.tool(description="Index statistics: files, symbols, call edges, resolution breakdown.")
    def oracle_stats() -> str:
        with db() as conn:
            return json.dumps(query.stats(conn), indent=2)

    @server.tool(description="Find symbols by path substring. Exact name matches rank first.")
    def oracle_find(pattern: str, kind: str | None = None, limit: int = 20) -> str:
        if kind and kind not in {"proc", "type", "var", "verb"}:
            return json.dumps(
                {"error": f"unknown kind: {kind}", "valid": ["proc", "type", "var", "verb"]}
            )
        with db() as conn:
            hits = query.find(conn, pattern, kind=kind, limit=limit)
            return json.dumps([_hit(hit) for hit in hits], indent=2)

    @server.tool(description="Full-text search over paths, signatures, docs and bodies.")
    def oracle_search(query_text: str, limit: int = 10, semantic: bool = False) -> str:
        with db() as conn:
            if semantic and embed.has_embeddings(conn):
                hits = embed.hybrid_semantic_search(conn, query_text, limit=limit)
                return json.dumps([_hit(hit) for hit in hits], indent=2)
            results = query.search_text(conn, query_text, limit=limit)
            return json.dumps(
                [{"path": hit.path, "kind": hit.kind, "file": hit.file,
                  "line": hit.start_line, "snippet": snippet}
                 for hit, snippet in results],
                indent=2,
            )

    @server.tool(description="Show a symbol's metadata and source span.")
    def oracle_show(symbol_path: str, include_source: bool = True) -> str:
        with db() as conn:
            hits = query.get_symbol(conn, symbol_path)
            if not hits:
                return json.dumps({"error": f"not found: {symbol_path}"})
            payload = []
            for hit in hits:
                item = _hit(hit)
                if include_source:
                    item["source"] = query.source_span(root, hit)
                payload.append(item)
            return json.dumps(payload, indent=2)

    @server.tool(description="List procs and vars declared directly on a type path.")
    def oracle_members(type_path: str, limit: int = 300) -> str:
        with db() as conn:
            hits = query.members(conn, type_path, limit=limit)
            return json.dumps([_hit(hit) for hit in hits], indent=2)

    @server.tool(description="Who calls this proc? Returns resolved call edges.")
    def oracle_callers(symbol_path: str, limit: int = 50) -> str:
        with db() as conn:
            edges = query.callers(conn, symbol_path, limit=limit)
            return json.dumps([_edge(edge) for edge in edges], indent=2)

    @server.tool(description="What does this proc call? Returns resolved call edges.")
    def oracle_callees(symbol_path: str, limit: int = 100) -> str:
        with db() as conn:
            hits = query.get_symbol(conn, symbol_path)
            if not hits:
                return json.dumps({"error": f"not found: {symbol_path}"})
            edges = query.callees(conn, hits[0].id, limit=limit)
            return json.dumps([_edge(edge) for edge in edges], indent=2)

    @server.tool(description="Transitive reverse dependencies: what breaks if this symbol changes?")
    def oracle_impact(symbol_path: str, depth: int = 3, limit: int = 200) -> str:
        with db() as conn:
            node = query.impact(conn, symbol_path, max_depth=depth, limit=limit)
            if node is None:
                return json.dumps({"error": f"not found: {symbol_path}"})
            return json.dumps(_impact(node), indent=2)

    @server.tool(
        description=(
            "Pack a token-budgeted Markdown context bundle: seeds from search, "
            "expanded along call edges, with file:line anchors and source."
        )
    )
    def oracle_context(
        query_text: str,
        budget: int = 12_000,
        seeds: int = 6,
        semantic: bool = False,
    ) -> str:
        with db() as conn:
            bundle = context_mod.build_query_context(
                conn,
                root,
                query_text,
                budget=budget,
                seed_limit=seeds,
                semantic=semantic and embed.has_embeddings(conn),
            )
            return bundle.render()

    @server.tool(
        description=(
            "File outline: every symbol the file declares, in source order, "
            "without reading the full source."
        )
    )
    def oracle_outline(file: str) -> str:
        with db() as conn:
            hits = query.outline(conn, file.replace("\\", "/"))
            if not hits:
                return json.dumps({"error": f"no symbols indexed for {file}"})
            return json.dumps(
                [
                    {
                        "path": hit.path,
                        "kind": hit.kind,
                        "line": hit.start_line,
                        "signature": hit.signature,
                        "doc": hit.doc,
                    }
                    for hit in hits
                ],
                indent=2,
            )

    @server.tool(
        description=(
            "What porting a symbol from another indexed fork involves: is it "
            "missing/changed/renamed here, where would it be called from, "
            "and what does its owner type need?"
        )
    )
    def oracle_port(
        symbol_path: str,
        source_root: str,
        include_source: bool = False,
    ) -> str:
        source_paths = RepoPaths.discover(source_root)
        if not source_paths.db_path.exists():
            return json.dumps(
                {"error": f"no index at {source_paths.db_path}; "
                          f"run `oracle -r {source_root} index` first"}
            )
        with db() as conn:
            source_conn = store.connect(source_paths.db_path)
            try:
                report = multi.port(
                    conn,
                    root,
                    source_conn,
                    source_paths.root,
                    symbol_path,
                    source_name=source_paths.root.name,
                    target_name=Path(root).name,
                )
            finally:
                source_conn.close()

        def record(item) -> dict | None:
            if item is None:
                return None
            return {
                "path": item.path,
                "kind": item.kind,
                "signature": item.signature,
                "file": item.file,
                "line": item.start_line,
            }

        return json.dumps(
            {
                "symbol": report.symbol,
                "status": report.status,
                "source": record(report.source),
                "target": record(report.target),
                "renamed_to": record(report.renamed_to),
                "signature_changed": report.signature_changed,
                "body_changed": report.body_changed,
                "owner": report.owner,
                "owner_missing": report.owner_missing,
                "source_members": report.source_members,
                "target_members": report.target_members,
                "target_callers": [
                    {"caller": e.caller_path, "file": e.caller_file,
                     "line": e.caller_line, "resolution": e.resolution}
                    for e in report.target_callers
                ],
                "source_callees": [
                    {"callee": e.callee_path or e.callee_raw, "resolution": e.resolution}
                    for e in report.source_callees
                ],
                "source_code": report.source_code if include_source else "",
            },
            indent=2,
        )

    @server.tool(
        description=(
            "Impact of the current working-tree diff: changed and removed "
            "symbols, affected downstream callers, and unit tests to run."
        )
    )
    def oracle_ci(
        base: str = "HEAD",
        depth: int = 3,
        limit: int = 300,
        include_vars: bool = False,
        test_prefix: str = "/datum/unit_test",
    ) -> str:
        with db() as conn:
            try:
                text = ci_mod.git_diff(root, base=base or None)
            except RuntimeError as exc:
                return json.dumps({"error": str(exc)})
            diffs = ci_mod.parse_unified_diff(text)
            if not diffs:
                return json.dumps(
                    {"files": [], "changed": [], "removed": [], "affected": [], "tests": []}
                )
            changed = ci_mod.changed_symbols(conn, diffs, include_vars=include_vars)
            removed = ci_mod.removed_symbols(conn, diffs)
            # Mirror the CLI `ci`: `--depth 0` means "no expansion", and the
            # removed table stays the only report of a deleted symbol's call
            # sites, so removed_impact is merged only when depth > 0.
            affected = (
                ci_mod.expand(conn, changed, max_depth=depth, limit=limit, test_prefix=test_prefix)
                if depth
                else {}
            )
            if depth:
                for path, entry in ci_mod.removed_impact(
                    conn, removed, test_prefix=test_prefix
                ).items():
                    existing = affected.get(path)
                    if existing is None:
                        affected[path] = entry
                    else:
                        existing.roots |= entry.roots
                        existing.depth = min(existing.depth, entry.depth)
            tests = ci_mod.suggest_tests(
                conn,
                set(affected),
                [item.path for item in diffs],
                test_prefix=test_prefix,
                removed_paths={symbol.path for symbol in removed},
            )
        return json.dumps(
            {
                "files": [{"path": item.path, "added": item.added, "deleted": item.deleted}
                          for item in diffs],
                "changed": [
                    {"path": hit.path, "kind": hit.kind, "file": hit.file, "line": hit.start_line}
                    for hit in changed
                ],
                "removed": [
                    {
                        "path": symbol.path,
                        "kind": symbol.kind,
                        "file": symbol.file,
                        "line": symbol.line,
                        "callers": [
                            {"caller": e.caller_path, "file": e.caller_file,
                             "line": e.caller_line, "raw": e.callee_raw}
                            for e in symbol.callers
                        ],
                    }
                    for symbol in removed
                ],
                "affected": [
                    {
                        "path": item.symbol.path,
                        "kind": item.symbol.kind,
                        "file": item.symbol.file,
                        "line": item.symbol.start_line,
                        "depth": item.depth,
                        "roots": sorted(item.roots),
                    }
                    for item in sorted(affected.values(), key=lambda i: (i.depth, i.symbol.path if i.symbol else ""))
                ],
                "tests": [{"path": item.path, "reason": item.reason} for item in tests],
            },
            indent=2,
        )

    @server.tool(
        description=(
            "List all descendant overrides of a proc path and whether each "
            "one calls ..() (keeps the parent behaviour) or breaks the chain."
        )
    )
    def oracle_overrides(symbol_path: str, limit: int = 300) -> str:
        with db() as conn:
            if not query.get_symbol(conn, symbol_path):
                # Distinct from an empty override list: a typo'd path must
                # not look like "exists but nothing overrides it".
                return json.dumps({"error": f"not found: {symbol_path}"})
            items = query.overrides(conn, symbol_path, limit=limit)
            return json.dumps(
                {
                    "symbol": symbol_path,
                    "overrides": [
                        {
                            "path": item.path,
                            "file": item.file,
                            "line": item.line,
                            "calls_parent": item.calls_parent,
                            "breaks_chain": item.breaks_chain,
                        }
                        for item in items
                    ],
                },
                indent=2,
            )

    return server


def print_config(paths: RepoPaths) -> str:
    """Return an MCP client config snippet for this repository."""
    return json.dumps(
        {
            "mcpServers": {
                "dm-oracle": {
                    "command": "python",
                    "args": ["-m", "oracle", "-r", str(paths.root), "mcp"],
                }
            }
        },
        indent=2,
    )
