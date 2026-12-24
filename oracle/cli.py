"""Command line interface for dm-oracle."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.tree import Tree

from . import ci as ci_mod
from . import context as context_mod
from . import embed as embed_mod
from . import eval as eval_mod
from . import multi
from . import port_chain, query, store
from .config import RepoPaths
from .indexer import print_report, run_index

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Codebase oracle for BYOND/DreamMaker (SS13) repositories.",
)
console = Console()


def _paths(ctx: typer.Context) -> RepoPaths:
    return ctx.obj["paths"]


def _conn(ctx: typer.Context, snapshot: bool = True):
    """Open the index for a command; *snapshot* pins one read snapshot.

    Read commands get one consistent view even if `oracle index` commits
    while they run. `embed` writes, so it opts out.
    """
    paths = _paths(ctx)
    if not paths.db_path.exists():
        console.print(f"[red]no index at {paths.db_path}[/] — run [bold]oracle index[/] first")
        raise typer.Exit(2)
    try:
        conn = store.connect(paths.db_path)
    except sqlite3.OperationalError as exc:
        console.print(f"[red]cannot open {paths.db_path}: {exc}[/]")
        raise typer.Exit(2) from exc
    found = store.is_old_index(conn)
    if found is not None:
        console.print(
            f"[red]index uses schema v{found}, this build needs "
            f"v{store.SCHEMA_VERSION}[/] — rebuild it with "
            f"[bold]oracle -r {paths.root} index --force[/]"
        )
        conn.close()
        raise typer.Exit(2)
    try:
        if snapshot:
            store.begin_read(conn)
        else:
            store.ensure_complete(conn)
    except store.IndexIncomplete as exc:
        conn.close()
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2)
    ctx.call_on_close(conn.close)
    return conn


def _other_conn(
    root: Path,
    ctx: typer.Context | None = None,
) -> tuple[RepoPaths, sqlite3.Connection]:
    """Open another repo's index; refuse one built with a different schema.

    Cross-fork commands must not answer against an old database: a pre-v6
    index lacks the signals/narrowings/synthetic edges, so diff/port results
    would be silently incomplete. v6 is unreleased and a clean rebuild is the
    migration strategy, so fail hard with the rebuild hint — consistently
    with `_conn` — instead of warning and proceeding.
    """
    paths = RepoPaths.discover(root)
    if not paths.db_path.exists():
        console.print(
            f"[red]no index at {paths.db_path}[/] — run "
            f"[bold]oracle -r {root} index[/] first"
        )
        raise typer.Exit(2)
    try:
        conn = store.connect(paths.db_path)
    except sqlite3.OperationalError as exc:
        console.print(f"[red]cannot open {paths.db_path}: {exc}[/]")
        raise typer.Exit(2) from exc
    found = store.is_old_index(conn)
    if found is not None:
        conn.close()
        raise store.SchemaMismatch(found, store.SCHEMA_VERSION)
    try:
        store.begin_read(conn)
    except store.IndexIncomplete:
        conn.close()
        raise
    if ctx is not None:
        ctx.call_on_close(conn.close)
    return paths, conn


def _other_conn_or_exit(
    root: Path,
    ctx: typer.Context | None = None,
) -> tuple[RepoPaths, sqlite3.Connection]:
    """`_other_conn` with the schema mismatch rendered as a clean exit.

    The message goes to stderr so `diff --json` / `port --json` keep stdout
    machine-parseable.
    """
    try:
        return _other_conn(root, ctx=ctx)
    except store.SchemaMismatch as exc:
        Console(stderr=True).print(
            f"[red]{exc}[/] — rebuild it with "
            f"[bold]oracle -r {root} index --force[/]"
        )
        raise typer.Exit(2) from exc
    except store.IndexIncomplete as exc:
        Console(stderr=True).print(f"[red]{root}: {exc}[/]")
        raise typer.Exit(2) from exc


def _record_json(record: multi.SymbolRecord) -> dict:
    return {
        "path": record.path,
        "kind": record.kind,
        "signature": record.signature,
        "file": record.file,
        "line": record.start_line,
    }


def _write_bundle(out: Path, rendered: str) -> None:
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        console.print(f"[red]cannot write {out}: {exc}[/]")
        raise typer.Exit(2)


def _semantic(fn, *args, **kwargs):
    """Run an embedding-backed call, turning a missing extra into a clean exit."""
    try:
        return fn(*args, **kwargs)
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from exc


@app.callback()
def main(
    ctx: typer.Context,
    repo: Path = typer.Option(
        Path("."),
        "--repo",
        "-r",
        help="Repository root to operate on.",
        exists=True,
        file_okay=False,
        resolve_path=True,
    ),
    db: Path | None = typer.Option(None, "--db", help="Override the index database path."),
) -> None:
    try:
        ctx.obj = {"paths": RepoPaths.discover(repo, str(db) if db else None)}
    except OSError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from exc


@app.command()
def index(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="Rebuild the index from scratch."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Disable the progress bar."),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit 1 if any file failed to parse or read (use in CI).",
    ),
    define: Optional[list[str]] = typer.Option(
        None,
        "--define",
        "-D",
        help="Turn on the preprocessor with this build define (NAME or NAME=VALUE). "
        "Repeatable. Inactive #if branches are then left out of the index.",
    ),
    no_preprocess: bool = typer.Option(
        False,
        "--no-preprocess",
        help="Turn the preprocessor off again: every #if branch is indexed.",
    ),
    jobs: Optional[int] = typer.Option(
        None,
        "--jobs",
        "-j",
        min=1,
        help="Parser processes. Default: one per CPU, up to 8. 1 parses in one process.",
    ),
) -> None:
    """Parse every .dm file and (re)build the index."""
    paths = _paths(ctx)
    console.print(f"[bold]indexing[/] {paths.root}")
    if define and no_preprocess:
        console.print("[red]--define and --no-preprocess cannot be combined[/]")
        raise typer.Exit(2)
    mode: dict | None | str = "keep"
    if define:
        from .preprocess import parse_define_args

        try:
            mode = parse_define_args(define)
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(2)
    elif no_preprocess:
        mode = None
    try:
        report = run_index(paths, force=force, quiet=quiet, defines=mode, jobs=jobs)
    except store.SchemaMismatch as exc:
        console.print(
            f"[red]{exc}[/] — the index format changed; rebuild it with "
            f"[bold]oracle -r {paths.root} index --force[/]"
        )
        raise typer.Exit(2)
    except (OSError, sqlite3.OperationalError) as exc:
        console.print(f"[red]cannot use {paths.db_path}: {exc}[/]")
        raise typer.Exit(2) from exc
    print_report(report, paths.db_path)
    if strict and report.files_failed:
        console.print(
            f"[red]{report.files_failed} file(s) failed; their symbols are not indexed "
            "(--strict)[/]"
        )
        raise typer.Exit(1)


@app.command()
def stats(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """Show index statistics."""
    conn = _conn(ctx)
    data = query.stats(conn)
    try:
        embedded = int(conn.execute("SELECT COUNT(*) AS n FROM embeddings").fetchone()["n"])
    except sqlite3.OperationalError:
        embedded = 0
    if as_json:
        import json

        console.print_json(json.dumps({**data, "embeddings": embedded}))
        return
    table = Table(title="oracle index", show_header=False)
    table.add_column("metric", style="cyan")
    table.add_column("value", justify="right")
    table.add_row("files", f"{data['files']:,}")
    table.add_row("lines of DM", f"{data['loc']:,}")
    table.add_row("symbols", f"{data['symbols']:,}")
    table.add_row("call edges", f"{data['calls']:,}")
    table.add_row("defines", f"{data['defines']:,}")
    table.add_row("inheritance edges", f"{data['inherits']:,}")
    table.add_row("embeddings", f"{embedded:,}")
    console.print(table)

    kinds = Table(title="symbols by kind")
    kinds.add_column("kind")
    kinds.add_column("count", justify="right")
    for kind, count in data["by_kind"].items():
        kinds.add_row(kind, f"{count:,}")
    console.print(kinds)

    if data["resolutions"]:
        res = Table(title="call resolution")
        res.add_column("resolution")
        res.add_column("count", justify="right")
        for kind, count in data["resolutions"].items():
            res.add_row(kind, f"{count:,}")
        console.print(res)

    if data["top_types"]:
        top = Table(title="largest types (by proc count)")
        top.add_column("type")
        top.add_column("procs", justify="right")
        for path, count in data["top_types"]:
            top.add_row(path, str(count))
        console.print(top)


@app.command()
def embed(
    ctx: typer.Context,
    model: str = typer.Option(embed_mod.DEFAULT_MODEL, "--model", help="model2vec model name."),
    batch_size: int = typer.Option(256, "--batch-size", min=1, max=4096),
    max_chars: int = typer.Option(embed_mod.DEFAULT_MAX_CHARS, "--max-chars", min=0),
    limit: int | None = typer.Option(None, "--limit", min=0, help="Embed only the first N symbols."),
    quiet: bool = typer.Option(False, "--quiet", "-q"),
) -> None:
    """Build local embeddings for semantic search."""
    conn = _conn(ctx, snapshot=False)
    store.init_schema(conn)
    count = _semantic(
        embed_mod.build_embeddings,
        conn,
        model_name=model,
        batch_size=batch_size,
        max_chars=max_chars,
        limit=limit,
        quiet=quiet,
    )
    if count:
        embed_mod.set_embedding_model(conn, model)
    else:
        console.print("[yellow]no symbols to embed[/]")


@app.command()
def mcp(
    ctx: typer.Context,
    transport: str = typer.Option("stdio", "--transport", help="stdio, sse, or streamable-http."),
    allow_network: bool = typer.Option(
        False,
        "--allow-network",
        help="Required for sse or streamable-http. Those transports have no authentication; "
        "only use them on a trusted local network.",
    ),
    show_config: bool = typer.Option(False, "--print-config", help="Print an MCP client config snippet."),
    no_auto_refresh: bool | None = typer.Option(
        None,
        "--no-auto-refresh",
        help="Do not re-index changed files before answering tool calls. "
        "Without the flag, ORACLE_AUTO_REFRESH decides (default: on).",
    ),
) -> None:
    """Serve the oracle over the Model Context Protocol."""
    paths = _paths(ctx)
    if show_config:
        from .mcp_server import print_config as render_config

        console.print(render_config(paths))
        return
    if transport not in {"stdio", "sse", "streamable-http"}:
        console.print(f"[red]unknown transport: {transport}[/] (use stdio, sse or streamable-http)")
        raise typer.Exit(2)
    if transport != "stdio" and not allow_network:
        console.print(
            f"[red]{transport} exposes the index over the network without authentication.[/] "
            "Use stdio (the default), or pass [bold]--allow-network[/] if you accept that."
        )
        raise typer.Exit(2)
    # Fail fast with a readable message: a stdio server that starts and then
    # errors on every tool call is much harder to debug.
    _conn(ctx).close()
    from .mcp_server import create_server

    # Tri-state flag: an absent flag passes None so the environment variable
    # (ORACLE_AUTO_REFRESH) decides; an explicit --no-auto-refresh forces off.
    server = create_server(
        paths, auto_refresh=None if no_auto_refresh is None else not no_auto_refresh
    )
    server.run(transport=transport)


@app.command()
def diff(
    ctx: typer.Context,
    other: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=False,
        resolve_path=True,
        help="Other indexed repository to compare against.",
    ),
    kind: Optional[list[str]] = typer.Option(
        None, "--kind", "-k", help="Symbol kinds to compare (default: proc, type)."
    ),
    only: str = typer.Option(
        "missing",
        "--only",
        help="missing (in the other fork only) | extra | changed | renamed | all.",
    ),
    limit: int = typer.Option(40, "--limit", "-n", min=0),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """Compare this fork's index with another fork's index."""
    paths = _paths(ctx)
    conn = _conn(ctx)
    other_paths, other_conn = _other_conn_or_exit(other, ctx)
    if only not in {"missing", "extra", "changed", "renamed", "all"}:
        console.print("[red]--only must be one of: missing, extra, changed, renamed, all[/]")
        raise typer.Exit(2)
    if kind:
        unknown = sorted({item for item in kind if item not in {"proc", "type", "var", "verb"}})
        if unknown:
            console.print(
                f"[red]--kind must be one of: proc, type, var, verb[/] (got {', '.join(unknown)})"
            )
            raise typer.Exit(2)
    kinds = tuple(kind) if kind else multi.DEFAULT_KINDS
    report = multi.diff(conn, other_conn, paths.root.name, other_paths.root.name, kinds=kinds)

    if as_json:
        import json

        payload = {
            "left": report.left_name,
            "right": report.right_name,
            "kinds": list(kinds),
            "counts": report.counts,
            "only_left": (
                [_record_json(record) for record in report.only_left[:limit]]
                if only in ("extra", "all")
                else []
            ),
            "only_right": (
                [_record_json(record) for record in report.only_right[:limit]]
                if only in ("missing", "all")
                else []
            ),
            "changed": (
                [
                    {"left": _record_json(left), "right": _record_json(right)}
                    for left, right in report.changed[:limit]
                ]
                if only in ("changed", "all")
                else []
            ),
            "renamed": (
                [
                    {"left": _record_json(pair.left), "right": _record_json(pair.right)}
                    for pair in report.renamed[:limit]
                ]
                if only in ("renamed", "all")
                else []
            ),
        }
        console.print_json(json.dumps(payload))
        return

    summary = Table(title=f"{report.left_name}  vs  {report.right_name}", header_style="bold")
    summary.add_column("kind")
    summary.add_column("here", justify="right")
    summary.add_column("other", justify="right")
    summary.add_column("shared", justify="right")
    summary.add_column("only here", justify="right")
    summary.add_column("only other", justify="right")
    summary.add_column("changed", justify="right")
    summary.add_column("renamed", justify="right")
    for kind_name, row in report.counts.items():
        summary.add_row(
            kind_name,
            f"{row['left']:,}",
            f"{row['right']:,}",
            f"{row['shared']:,}",
            f"{row['only_left']:,}",
            f"{row['only_right']:,}",
            f"{row['changed']:,}",
            f"{row['renamed']:,}",
        )
    console.print(summary)

    def render(records: list[multi.SymbolRecord], title: str, style: str) -> None:
        table = Table(title=title, header_style="bold")
        table.add_column("symbol", overflow="fold")
        table.add_column("kind", style="dim")
        table.add_column("where", style="dim", overflow="fold")
        for record in records[:limit]:
            table.add_row(
                f"[{style}]{record.path}[/]",
                record.kind,
                f"{record.file}:{record.start_line}",
            )
        console.print(table)
        if len(records) > limit:
            console.print(f"[dim]… {len(records) - limit:,} more (use --limit)[/]")

    if only in ("missing", "all"):
        render(
            report.only_right,
            f"only in {report.right_name} — port candidates ({len(report.only_right):,})",
            "cyan",
        )
    if only in ("extra", "all"):
        render(
            report.only_left,
            f"only in {report.left_name} ({len(report.only_left):,})",
            "magenta",
        )
    if only in ("changed", "all"):
        table = Table(title=f"changed in both ({len(report.changed):,})", header_style="bold")
        table.add_column("symbol", overflow="fold")
        table.add_column("what changed")
        table.add_column("where", style="dim", overflow="fold")
        for left, right in report.changed[:limit]:
            what = []
            if left.signature != right.signature:
                what.append("signature")
            if left.body_hash != right.body_hash:
                what.append("body")
            table.add_row(f"[yellow]{left.path}[/]", ", ".join(what), f"{left.file}:{left.start_line}")
        console.print(table)
        if len(report.changed) > limit:
            console.print(f"[dim]… {len(report.changed) - limit:,} more (use --limit)[/]")

    if only in ("renamed", "all"):
        table = Table(
            title=f"renamed / moved — same body, different path ({len(report.renamed):,})",
            header_style="bold",
        )
        table.add_column("here", overflow="fold")
        table.add_column("other", overflow="fold")
        table.add_column("kind", style="dim")
        for pair in report.renamed[:limit]:
            table.add_row(
                f"[magenta]{pair.left.path}[/]",
                f"[cyan]{pair.right.path}[/]",
                pair.left.kind,
            )
        console.print(table)
        if len(report.renamed) > limit:
            console.print(f"[dim]… {len(report.renamed) - limit:,} more (use --limit)[/]")


def _print_chain(report: multi.PortReport, chain: port_chain.Chain) -> None:
    """The full chain by source file, because that is how it gets copied."""
    files = chain.by_file()
    if not files:
        console.print("  [green]full chain[/] nothing is missing")
    else:
        new = sum(file not in report.chain_target_files for file, _pieces in files)
        console.print(
            f"  [yellow]full chain[/] {len(chain.pieces)} missing piece(s) from {len(files)} "
            f"{report.source_name} file(s), {new} of them not in {report.target_name}:"
        )
    for file, pieces in files:
        note = "" if file in report.chain_target_files else " [cyan](new file)[/]"
        console.print(f"    [bold]{escape(file or 'unknown file')}[/]{note}")
        names = ", ".join(piece.name for piece in pieces[:6])
        more = f" [dim]… {len(pieces) - 6} more (use --json)[/]" if len(pieces) > 6 else ""
        console.print(f"      {escape(names)}{more}")
    if chain.not_followed:
        console.print(
            f"    [red]cut off:[/] {chain.not_followed} of these were not searched any further, "
            "raise --chain-limit to go on"
        )
    clashes = [piece for piece in chain.pieces if piece.also_in]
    file_lines = [file.path for file in chain.files]
    for heading, lines in (
        (
            f"other name here[/] {len(chain.renamed)} not followed, use the name {report.target_name} has",
            [f"{item.name} → {item.here}" for item in chain.renamed],
        ),
        (
            f"declared below[/] {len(clashes)} that subtypes in {report.target_name} declare too, "
            "DM allows only one",
            [
                f"{piece.name}: {piece.also_in[0]}"
                + (f" and {len(piece.also_in) - 1} more" if len(piece.also_in) > 1 else "")
                for piece in clashes
            ],
        ),
        (f"files of the chain[/] {len(file_lines)} not in {report.target_name}", file_lines),
        (f"tgui windows of the chain[/] {len(chain.windows)}", [window.name for window in chain.windows]),
    ):
        if not lines:
            continue
        console.print(f"  [yellow]{heading}:")
        for line in lines[:20]:
            console.print(f"    {escape(line)}")
        if len(lines) > 20:
            console.print(f"    [dim]… {len(lines) - 20} more (use --json)[/]")


@app.command()
def port(
    ctx: typer.Context,
    symbol: str = typer.Argument(..., help="Symbol path or name to port."),
    source: Path = typer.Option(
        ...,
        "--from",
        exists=True,
        file_okay=False,
        resolve_path=True,
        help="Indexed repository to port from.",
    ),
    show_source: bool = typer.Option(True, "--source/--no-source", help="Print the source."),
    chain: bool = typer.Option(
        False, "--chain", help="Also list what the missing pieces need in turn, by source file."
    ),
    chain_limit: int = typer.Option(
        port_chain.DEFAULT_LIMIT, "--chain-limit", min=1, help="Missing pieces that --chain searches at most."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """Inspect what porting a symbol from another fork involves."""
    paths = _paths(ctx)
    conn = _conn(ctx)
    source_paths, source_conn = _other_conn_or_exit(source, ctx)
    report = multi.port(
        conn,
        paths.root,
        source_conn,
        source_paths.root,
        symbol,
        source_name=source_paths.root.name,
        target_name=paths.root.name,
        chain_limit=chain_limit if chain else 0,
    )

    if as_json:
        import json

        console.print_json(json.dumps(report.to_dict(include_source=show_source)))
        return

    if report.source is None:
        console.print(f"[red]{symbol}[/] not found in [bold]{report.source_name}[/]")
        raise typer.Exit(1)

    status_style = {
        "identical": "green",
        "changed": "yellow",
        "missing": "cyan",
        "renamed": "magenta",
    }.get(report.status, "red")
    console.print(
        f"[bold]{report.source.path}[/] "
        f"[{status_style}]{report.status}[/] "
        f"[dim]({report.source_name} → {report.target_name})[/]"
    )
    console.print(f"  [dim]source[/] {report.source.file}:{report.source.start_line}")
    if report.renamed_to is not None:
        console.print(
            f"  [magenta]renamed to[/] {report.renamed_to.path} "
            f"[dim]({report.renamed_to.file}:{report.renamed_to.start_line})[/]"
        )
    if report.target is not None:
        console.print(f"  [dim]target[/] {report.target.file}:{report.target.start_line}")
        if report.signature_changed:
            console.print(f"  [yellow]signature[/] {escape(report.source.signature or '')}")
            console.print(f"            {escape(report.target.signature or '')}")
    if report.source.kind == "type":
        console.print(
            f"  [dim]members[/] {report.source_members} upstream, "
            f"{report.target_members} here"
        )
    if report.owner_missing:
        console.print(
            f"  [yellow]owner type[/] {report.owner} does not exist in "
            f"{report.target_name} — port the type first"
        )
    if report.missing_callees:
        shown = report.missing_callees[:20]
        console.print(
            f"  [yellow]missing callees[/] {len(report.missing_callees)} used by the "
            f"upstream {'members' if report.source.kind == 'type' else 'body'}, "
            f"not available in {report.target_name}:"
        )
        for path in shown:
            console.print(f"    {escape(path)}")
        if len(report.missing_callees) > len(shown):
            console.print(f"    [dim]… {len(report.missing_callees) - len(shown)} more (use --json)[/]")
    for heading, meaning, callees in (
        ("different parameters", "that read the call differently", report.changed_callees),
        ("worth checking", "that take the call but may mean something else", report.suspect_callees),
    ):
        if not callees:
            continue
        shown_changed = callees[:20]
        console.print(f"  [yellow]{heading}[/] {len(callees)} callee(s) {meaning} in {report.target_name}:")
        for callee in shown_changed:
            console.print(f"    {escape(callee.target)}({escape(', '.join(callee.target_params))})")
            console.print(f"      [dim]{escape('; '.join(callee.problems))}[/]")
        if len(callees) > len(shown_changed):
            console.print(f"    [dim]… {len(callees) - len(shown_changed)} more (use --json)[/]")
    if report.changed_parents:
        shown_parents = report.changed_parents[:20]
        console.print(
            f"  [yellow]different parent[/] {len(report.changed_parents)} override(s) "
            f"whose parent takes other parameters in {report.target_name}:"
        )
        for override in shown_parents:
            console.print(f"    {escape(override.parent)}({escape(', '.join(override.parent_params))})")
            console.print(f"      [dim]{escape('; '.join(override.problems))}[/]")
        if len(report.changed_parents) > len(shown_parents):
            console.print(
                f"    [dim]… {len(report.changed_parents) - len(shown_parents)} more (use --json)[/]"
            )
    if report.missing_signals:
        shown_signals = report.missing_signals[:20]
        console.print(
            f"  [yellow]missing signals[/] {len(report.missing_signals)} not working in {report.target_name} yet:"
        )
        for signal in shown_signals:
            notes = [] if signal.defined else ["no #define"]
            if signal.senders:
                more = f" and {len(signal.senders) - 1} more" if len(signal.senders) > 1 else ""
                notes.append(f"never sent, upstream sends it from {signal.senders[0]}{more}")
            console.print(f"    {escape(signal.name)}: {escape('; '.join(notes))}")
        if len(report.missing_signals) > len(shown_signals):
            console.print(
                f"    [dim]… {len(report.missing_signals) - len(shown_signals)} more (use --json)[/]"
            )
    if report.missing_defines:
        shown_defines = report.missing_defines[:20]
        console.print(f"  [yellow]missing defines[/] {len(report.missing_defines)} not in {report.target_name}:")
        for define in shown_defines:
            user = f", used by {define.used_by}" if define.used_by else ""
            console.print(f"    {escape(define.name)} [dim]({escape(define.file)}:{define.line}{user})[/]")
            if define.only_in:
                console.print(f"      [dim]{report.target_name} has it only inside {escape(define.only_in)}[/]")
        if len(report.missing_defines) > len(shown_defines):
            console.print(
                f"    [dim]… {len(report.missing_defines) - len(shown_defines)} more (use --json)[/]"
            )
    file_lines = [
        file.path + (f" (same {'content' if file.identical else 'name'}: {file.here})" if file.here else "")
        for file in report.missing_files
    ]
    window_lines = [
        f"{window.name} ({'differs, ' if window.differs else ''}{window.file})" for window in report.tgui_windows
    ]
    for heading, lines in (
        (f"missing types[/] {len(report.missing_types)} not in {report.target_name}", report.missing_types),
        (f"missing vars[/] {len(report.missing_vars)} not in {report.target_name}", report.missing_vars),
        (f"missing files[/] {len(file_lines)} not in {report.target_name}", file_lines),
        (f"tgui windows[/] {len(window_lines)} to bring along or compare", window_lines),
    ):
        if not lines:
            continue
        console.print(f"  [yellow]{heading}:")
        for line in lines[:20]:
            console.print(f"    {escape(line)}")
        if len(lines) > 20:
            console.print(f"    [dim]… {len(lines) - 20} more (use --json)[/]")
    if report.substituted_callees:
        shown_pairs = report.substituted_callees[:10]
        console.print(
            f"  [dim]different definition[/] {len(report.substituted_callees)} upstream callee(s) "
            f"that {report.target_name} answers from elsewhere:"
        )
        for callee, found in shown_pairs:
            console.print(f"    {escape(callee)} → {escape(found)}")
        if len(report.substituted_callees) > len(shown_pairs):
            console.print(
                f"    [dim]… {len(report.substituted_callees) - len(shown_pairs)} more (use --json)[/]"
            )
    if report.chain is not None:
        _print_chain(report, report.chain)

    if report.target_callers:
        table = Table(
            title=f"call sites on the same type family in {report.target_name}",
            header_style="bold",
        )
        table.add_column("caller", overflow="fold")
        table.add_column("where", style="dim", overflow="fold")
        table.add_column("resolution", style="dim")
        for edge in report.target_callers[:20]:
            table.add_row(
                edge.caller_path or "—",
                f"{edge.caller_file}:{edge.caller_line}",
                edge.resolution,
            )
        console.print(table)
    else:
        console.print("[dim]no call sites on the same type family in the target fork[/]")

    if show_source and report.source_code:
        console.print(
            Panel(
                Syntax(
                    report.source_code,
                    "text",
                    line_numbers=True,
                    start_line=report.source.start_line,
                ),
                title=f"{report.source_name}:{report.source.file}",
                border_style="dim",
            )
        )


def _used_by(item: ci_mod.Unmapped) -> str:
    """The users of a changed define or global, as one table cell."""
    if item.users is None:
        return "[yellow]unknown[/]"
    if not item.users:
        return "nothing found"
    more = len(item.users) - 3
    text = escape("\n".join(item.users[:3]))
    if more > 0:
        text += f"\n[dim]… {'' if item.users_exact else 'at least '}{more:,} more[/]"
    return text


@app.command()
def ci(
    ctx: typer.Context,
    base: str = typer.Option(
        "HEAD", "--base", help="Git ref to diff against (working tree vs HEAD by default)."
    ),
    base_rev: str | None = typer.Option(
        None,
        "--base-rev",
        help="Read the old side of each changed file from this git ref. Catches "
        "procs removed from a file that still exists.",
    ),
    diff_file: Path | None = typer.Option(
        None, "--diff", help="Read a unified diff from a file, or '-' for stdin."
    ),
    staged: bool = typer.Option(False, "--staged", help="Diff the index instead of the working tree."),
    depth: int = typer.Option(3, "--depth", min=0, max=10, help="Reverse-dependency depth."),
    limit: int = typer.Option(300, "--limit", min=0, help="Maximum affected symbols to report."),
    include_vars: bool = typer.Option(False, "--include-vars", help="Also report changed vars."),
    include_synthetic: bool = typer.Option(
        True,
        "--synthetic/--no-synthetic",
        help="Include synthetic signal/callback edges when expanding impact.",
    ),
    test_prefix: str = typer.Option(
        "/datum/unit_test", "--test-prefix", help="Type path prefix used by unit tests."
    ),
    fail_on_affected: bool = typer.Option(
        False, "--fail-on-affected", help="Exit with status 1 when anything is affected."
    ),
    fail_on_unmapped: bool = typer.Option(
        False,
        "--fail-on-unmapped",
        help="Exit with status 1 when changed code belongs to no indexed symbol.",
    ),
    fail_on_params: bool = typer.Option(
        False,
        "--fail-on-params",
        help="Exit with status 1 when a call or override still fits a proc's old parameters, "
        "or a call in the diff passes arguments its callee does not take.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """List what a diff affects and which unit tests to run."""
    import json
    import sys

    paths = _paths(ctx)
    conn = _conn(ctx)

    if diff_file is not None:
        if str(diff_file) == "-":
            text = sys.stdin.read()
        else:
            try:
                text = diff_file.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                console.print(f"[red]cannot read {diff_file}: {exc}[/]")
                raise typer.Exit(2)
    else:
        try:
            text = ci_mod.git_diff(paths.root, base=base or None, staged=staged)
        except (RuntimeError, ValueError) as exc:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(2)

    diffs = ci_mod.parse_unified_diff(text)
    try:
        report = ci_mod.analyze_diff(
            conn,
            paths.root,
            diffs,
            base_rev=base_rev,
            depth=depth,
            limit=limit,
            include_vars=include_vars,
            test_prefix=test_prefix,
            include_synthetic=include_synthetic,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2)

    if not report.diffs:
        if as_json:
            # `--json` must always emit JSON, even for an empty diff.
            console.print_json(json.dumps(report.to_dict()))
        else:
            console.print("[yellow]no .dm changes in this diff[/]")
        return

    # `ci` maps hunks to symbols by line number, so it only makes sense against
    # an index of the new side. A stale index silently reports the wrong thing.
    if report.stale_files:
        # In `--json` mode the warning goes to stderr: mixing it into stdout
        # would make the report unparseable. The same data is in `stale_files`.
        sink = Console(stderr=True) if as_json else console
        sink.print(
            f"[yellow]index is stale for {len(report.stale_files)} changed file(s)[/] — "
            f"run [bold]oracle -r {paths.root} index[/] first, or the report "
            "will be wrong"
        )
        for item in report.stale_files[:5]:
            sink.print(f"  [dim]{item}[/]")
        if len(report.stale_files) > 5:
            sink.print(f"  [dim]… {len(report.stale_files) - 5:,} more[/]")

    # A limit cut part of the analysis short. Say so, so a clean-looking report
    # cannot hide an incomplete one.
    if report.notes:
        sink = Console(stderr=True) if as_json else console
        for note in report.notes:
            sink.print(f"[yellow]incomplete:[/] {escape(note)}")

    failed = bool(
        (fail_on_affected and report.affected_total)
        or (fail_on_unmapped and report.unmapped)
        or (fail_on_params and (report.parameters or report.misfits))
    )
    if as_json:
        console.print_json(json.dumps(report.to_dict()))
        if failed:
            raise typer.Exit(1)
        return

    changed = report.changed
    removed = report.removed
    affected = report.affected
    tests = report.tests
    ordered = report.ordered_affected()

    def counted(name: str, shown: int) -> str:
        """``12`` when the list is whole, ``12 of 340`` when a limit cut it."""
        item = report.limits.get(name)
        if item is None or not item.truncated:
            return f"[bold]{shown:,}[/]"
        total = f"{item.total:,}" if item.total_exact else f"{item.total:,}+"
        return f"[bold]{shown:,}[/] of [bold]{total}[/]"

    console.print(
        f"[bold]{len(report.diffs)}[/] changed .dm file(s), "
        f"[bold]{len(changed)}[/] changed symbol(s), "
        f"{counted('removed', len(removed))} removed symbol(s), "
        f"{counted('affected', len(affected))} affected downstream"
    )

    if removed:
        table = Table(title="removed symbols", header_style="bold")
        table.add_column("symbol", overflow="fold")
        table.add_column("kind", style="dim")
        table.add_column("was at", style="dim", overflow="fold")
        table.add_column("call sites", justify="right")
        for symbol in removed[:15]:
            table.add_row(
                f"[red]{escape(symbol.path)}[/]",
                symbol.kind,
                escape(f"{symbol.file}:{symbol.line}"),
                f"{max(symbol.callers_total, len(symbol.callers)):,}"
                + ("" if symbol.callers_total_exact else "+"),
            )
        console.print(table)
        if len(removed) > 15:
            console.print(f"[dim]… {len(removed) - 15:,} more removed symbols[/]")

    if changed:
        table = Table(title="changed symbols", header_style="bold")
        table.add_column("symbol", overflow="fold")
        table.add_column("kind", style="dim")
        table.add_column("where", style="dim", overflow="fold")
        ordered_changed = sorted(changed, key=lambda item: (item.file, item.start_line))
        for hit in ordered_changed[:15]:
            table.add_row(f"[cyan]{hit.path}[/]", hit.kind, f"{hit.file}:{hit.start_line}")
        console.print(table)
        if len(ordered_changed) > 15:
            console.print(f"[dim]… {len(ordered_changed) - 15:,} more changed symbols[/]")
    elif not removed:
        console.print("[dim]no indexed symbols intersect the changed lines[/]")

    if report.unmapped:
        table = Table(title="unmapped changes", header_style="bold")
        table.add_column("in", overflow="fold")
        table.add_column("where", style="dim", overflow="fold")
        table.add_column("used by", overflow="fold")
        for item in report.unmapped[:15]:
            where = f"{item.file}:{item.start_line}"
            if item.end_line > item.start_line:
                where += f"-{item.end_line}"
            table.add_row(
                f"[yellow]{escape(item.context)}[/]" + (" (removed)" if item.removed else ""),
                escape(where),
                _used_by(item),
            )
        console.print(table)
        if len(report.unmapped) > 15:
            console.print(f"[dim]… {len(report.unmapped) - 15:,} more[/]")
        unknown = sum(item.users is None for item in report.unmapped)
        if unknown:
            console.print(
                f"[yellow]not analysed:[/] {unknown:,} of these belong to no indexed symbol and "
                "declare no name to look for, so what they affect is unknown"
            )

    left_behind = [
        (item, kind, place)
        for item in report.parameters
        for kind, places in (("call in", item.calls), ("override", item.overrides))
        for place in places
    ]
    if left_behind:
        table = Table(title="old parameters still in use", header_style="bold")
        table.add_column("proc", overflow="fold")
        table.add_column("used by", overflow="fold")
        table.add_column("where", style="dim", overflow="fold")
        table.add_column("problem", overflow="fold")
        for item, kind, place in left_behind[:15]:
            problems = "; ".join(place.problems[:3])
            if len(place.problems) > 3:
                problems += f"; {len(place.problems) - 3} more"
            table.add_row(
                f"[cyan]{escape(item.path)}[/]",
                escape(f"{kind} {place.path or 'a var or macro'}"),
                escape(f"{place.file}:{place.line}"),
                f"[red]{escape(problems)}[/]",
            )
        console.print(table)
        if len(left_behind) > 15:
            console.print(f"[dim]… {len(left_behind) - 15:,} more (use --json)[/]")

    if report.misfits:
        table = Table(title="arguments the callee does not take", header_style="bold")
        table.add_column("callee", overflow="fold")
        table.add_column("called in", overflow="fold")
        table.add_column("where", style="dim", overflow="fold")
        table.add_column("problem", overflow="fold")
        for misfit in report.misfits[:15]:
            table.add_row(
                f"[cyan]{escape(misfit.callee)}[/]",
                escape(misfit.call.path or "a var or macro"),
                escape(f"{misfit.call.file}:{misfit.call.line}"),
                f"[red]{escape('; '.join(misfit.call.problems))}[/]",
            )
        console.print(table)
        if len(report.misfits) > 15:
            console.print(f"[dim]… {len(report.misfits) - 15:,} more (use --json)[/]")

    if ordered:
        table = Table(title="affected downstream", header_style="bold")
        table.add_column("symbol", overflow="fold")
        table.add_column("depth", justify="right")
        table.add_column("because of", style="dim", overflow="fold")
        table.add_column("where", style="dim", overflow="fold")
        for item in ordered[:limit]:
            roots = ", ".join(sorted(item.roots)) or "—"
            table.add_row(
                f"[yellow]{item.symbol.path}[/]",
                str(item.depth),
                roots,
                f"{item.symbol.file}:{item.symbol.start_line}",
            )
        console.print(table)
        if len(ordered) > limit:
            console.print(f"[dim]… {len(ordered) - limit:,} more (use --limit)[/]")
        elif report.limits.get("affected") and report.limits["affected"].truncated:
            item = report.limits["affected"]
            more = item.total - len(ordered)
            suffix = "+" if not item.total_exact else ""
            console.print(f"[yellow]… {more:,}{suffix} more not shown (raise --limit)[/]")

    if tests:
        table = Table(title="suggested tests", header_style="bold")
        table.add_column("test", overflow="fold")
        table.add_column("why", style="dim")
        for suggestion in tests:
            table.add_row(f"[green]{suggestion.path}[/]", suggestion.reason)
        console.print(table)
        item = report.limits.get("tests")
        if item is not None and item.truncated:
            suffix = "+" if not item.total_exact else ""
            console.print(
                f"[yellow]… {item.total - len(tests):,}{suffix} more suggested tests not shown[/]"
            )
    else:
        console.print("[dim]no unit tests reference the affected symbols[/]")

    if failed:
        raise typer.Exit(1)


@app.command("eval")
def eval_command(
    ctx: typer.Context,
    file: Path = typer.Option(
        Path("evals/ss13.json"),
        "--file",
        "-f",
        help="JSON file with retrieval questions.",
        exists=True,
        dir_okay=False,
    ),
    k: int = typer.Option(5, "--k", min=1, max=50),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
    semantic: bool = typer.Option(False, "--semantic", "-s", help="Use vector search."),
    compare: bool = typer.Option(False, "--compare", help="Compare lexical and semantic side by side."),
    context_budget: int = typer.Option(
        0,
        "--context-budget",
        min=0,
        max=60_000,
        help="Also measure context recall: expected symbols packed into a bundle of this many tokens.",
    ),
) -> None:
    """Measure retrieval quality against a gold set of questions."""
    conn = _conn(ctx)
    try:
        questions = eval_mod.load_questions(file)
    except (OSError, ValueError) as exc:
        console.print(f"[red]invalid eval file {file}: {exc}[/]")
        raise typer.Exit(2)

    gone = eval_mod.missing_expected(conn, questions)
    if gone:
        # Printed before the table so a stale gold set is visible at a glance.
        sink = Console(stderr=True) if as_json else console
        sink.print(
            f"[yellow]{len(gone)} expected symbol(s) are not in this index, so those "
            "questions cannot be answered:[/]"
        )
        for query_text, path in gone[:20]:
            sink.print(f"  [dim]{escape(path)}[/]  (for {escape(query_text)!r})")
        if len(gone) > 20:
            sink.print(f"  [dim]... and {len(gone) - 20} more[/]")

    if (semantic or compare) and not embed_mod.has_embeddings(conn):
        # `--json` must stay parseable; the warning goes to stderr there.
        sink = Console(stderr=True) if as_json else console
        sink.print(
            "[yellow]no embeddings in this index[/] — semantic results will be empty. "
            "Run [bold]oracle embed[/] first."
        )

    def payload(report: eval_mod.EvalReport) -> dict:
        data: dict = {
            "k": k,
            "total": report.total,
            "hits": report.hits,
            "recall_at_k": report.recall_at_k,
            "mrr": report.mrr,
            "top1": report.top1,
            "results": [
                {
                    "query": result.question.query,
                    "mode": result.question.mode,
                    "rank": result.rank,
                    "expect": result.question.expect,
                    "top": result.ranked,
                }
                for result in report.results
            ],
        }
        modes = {result.question.mode for result in report.results}
        if "symbol" in modes and "text" in modes:
            data["by_mode"] = {
                mode: {
                    "total": sub.total,
                    "hits": sub.hits,
                    "recall_at_k": sub.recall_at_k,
                    "mrr": sub.mrr,
                    "top1": sub.top1,
                }
                for mode in ("symbol", "text")
                for sub in (report.by_mode(mode),)
            }
        return data

    def print_mode_breakdown(prefix: str, report: eval_mod.EvalReport) -> None:
        sym = report.by_mode("symbol")
        txt = report.by_mode("text")
        if sym.total and txt.total:
            for mode_name, sub in (("symbol", sym), ("text", txt)):
                console.print(
                    f"  [dim]{prefix}{mode_name:<6}[/] "
                    f"recall@{k} {sub.recall_at_k:.0%} · "
                    f"MRR {sub.mrr:.3f} · top-1 {sub.top1:.0%} ({sub.hits}/{sub.total})"
                )

    if compare:
        import json

        lexical = eval_mod.run_eval(conn, questions, k=k, semantic=False)
        vector = _semantic(eval_mod.run_eval, conn, questions, k=k, semantic=True)
        if as_json:
            console.print_json(json.dumps({"lexical": payload(lexical), "semantic": payload(vector)}))
            return

        table = Table(title=f"retrieval eval · lexical vs semantic · k={k}")
        table.add_column("query", overflow="fold")
        table.add_column("lexical", justify="right")
        table.add_column("semantic", justify="right")
        table.add_column("semantic top hit", overflow="fold", style="dim")
        for lex, sem in zip(lexical.results, vector.results):
            lex_rank = str(lex.rank) if lex.rank else "[red]miss[/]"
            sem_rank = str(sem.rank) if sem.rank else "[red]miss[/]"
            top = sem.ranked[0] if sem.ranked else "—"
            table.add_row(escape(lex.question.query), lex_rank, sem_rank, escape(top))
        console.print(table)
        console.print(
            f"[bold]lexical[/]  recall@{k} {lexical.recall_at_k:.0%} · "
            f"MRR {lexical.mrr:.3f} · top-1 {lexical.top1:.0%}"
        )
        print_mode_breakdown("lexical ", lexical)
        console.print(
            f"[bold]semantic[/] recall@{k} {vector.recall_at_k:.0%} · "
            f"MRR {vector.mrr:.3f} · top-1 {vector.top1:.0%}"
        )
        print_mode_breakdown("semantic ", vector)
        return

    report = (
        _semantic(eval_mod.run_eval, conn, questions, k=k, semantic=True)
        if semantic
        else eval_mod.run_eval(conn, questions, k=k, semantic=False)
    )

    ctx_report = (
        eval_mod.run_context_eval(conn, _paths(ctx).root, questions, context_budget)
        if context_budget
        else None
    )

    if as_json:
        import json

        data = payload(report)
        if ctx_report is not None:
            data["context"] = {
                "budget": ctx_report.budget,
                "expected": ctx_report.expected,
                "found": ctx_report.found,
                "recall": ctx_report.recall,
            }
        console.print_json(json.dumps(data))
        return

    table = Table(title=f"retrieval eval · k={k}", show_header=True, header_style="bold")
    table.add_column("query", overflow="fold")
    table.add_column("mode", style="dim")
    table.add_column("rank", justify="right")
    table.add_column("top hit", overflow="fold", style="dim")
    for result in report.results:
        rank = str(result.rank) if result.rank else "[red]miss[/]"
        top = result.ranked[0] if result.ranked else "—"
        table.add_row(escape(result.question.query), result.question.mode, rank, escape(top))
    console.print(table)

    console.print(
        f"[bold]recall@{k}[/] {report.recall_at_k:.0%}   "
        f"[bold]MRR[/] {report.mrr:.3f}   "
        f"[bold]top-1[/] {report.top1:.0%}   "
        f"({report.hits}/{report.total})"
    )
    print_mode_breakdown("", report)
    if ctx_report is not None:
        console.print(
            f"[bold]context recall[/] at {ctx_report.budget:,} tokens "
            f"{ctx_report.recall:.0%}   ({ctx_report.found}/{ctx_report.expected} expected symbols packed)"
        )


@app.command()
def find(
    ctx: typer.Context,
    pattern: str = typer.Argument(..., help="Substring to look for in symbol paths."),
    kind: str | None = typer.Option(None, "--kind", "-k", help="type, proc, var, verb"),
    limit: int = typer.Option(30, "--limit", "-n", min=0),
) -> None:
    """Find symbols by path substring."""
    conn = _conn(ctx)
    if kind and kind not in {"proc", "type", "var", "verb"}:
        console.print("[red]--kind must be one of: proc, type, var, verb[/]")
        raise typer.Exit(2)
    hits = query.find(conn, pattern, kind=kind, limit=limit)
    if not hits:
        console.print("[yellow]no matches[/]")
        raise typer.Exit(1)
    table = Table(show_header=True, header_style="bold")
    table.add_column("kind", width=6)
    table.add_column("path", overflow="fold")
    table.add_column("location", style="dim")
    for hit in hits:
        table.add_row(hit.kind, hit.path, hit.location)
    console.print(table)


@app.command()
def search(
    ctx: typer.Context,
    text: str = typer.Argument(..., help="A question in plain words, or a full-text query (FTS5 syntax supported)."),
    limit: int = typer.Option(20, "--limit", "-n", min=0),
    semantic: bool = typer.Option(False, "--semantic", "-s", help="Blend lexical and vector search."),
    ranked: bool | None = typer.Option(
        None,
        "--ranked/--full-text",
        help="Rank by how well a symbol answers the question, or list plain full-text matches. "
        "Default: ranked for two or more plain words.",
    ),
) -> None:
    """Search symbols by question, or by text in paths, signatures, docs and bodies."""
    conn = _conn(ctx)
    if semantic:
        hits = _semantic(embed_mod.hybrid_semantic_search, conn, text, limit=limit)
        if not hits:
            console.print("[yellow]no matches (did you run `oracle embed`?)[/]")
            raise typer.Exit(1)
        for hit in hits:
            console.print(f"[bold cyan]{hit.path}[/] [dim]{hit.location}[/]")
        return

    if query.is_plain_question(text) if ranked is None else ranked:
        snippets = {hit.path: snippet for hit, snippet in query.search_text(conn, text, limit=max(limit * 4, 40))}
        results = [(hit, snippets.get(hit.path, "")) for hit in query.hybrid_search(conn, text, limit=limit)]
    else:
        results = query.search_text(conn, text, limit=limit)
    if not results:
        console.print("[yellow]no matches[/]")
        raise typer.Exit(1)
    for hit, snippet in results:
        console.print(f"[bold cyan]{hit.path}[/] [dim]{hit.location}[/]")
        if snippet:
            console.print(f"  [dim]{escape(snippet)}[/]")


@app.command()
def show(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Exact symbol path."),
    no_source: bool = typer.Option(False, "--no-source", help="Only print metadata."),
) -> None:
    """Show a symbol and its source."""
    paths = _paths(ctx)
    conn = _conn(ctx)
    hits = query.get_symbol(conn, path)
    if not hits:
        console.print(f"[red]not found:[/] {path}")
        raise typer.Exit(1)
    if len(hits) > 1:
        same_path = len({hit.path for hit in hits}) == 1
        if same_path:
            console.print(
                f"[yellow]{len(hits)} declarations of {escape(hits[0].path)}[/], all shown"
            )
        else:
            console.print(
                f"[yellow]{len(hits)} matches for {escape(path)}[/], closest first"
            )
    for index, hit in enumerate(hits, 1):
        title = f"symbol {index} of {len(hits)}" if len(hits) > 1 else "symbol"
        console.print(
            Panel(
                f"[bold]{hit.path}[/]\n[dim]{hit.kind} · {hit.location} · {hit.flags or 'no flags'}[/]"
                + (f"\n\n{escape(hit.doc)}" if hit.doc else ""),
                title=title,
            )
        )
        if not no_source:
            source = query.source_span(paths.root, hit)
            console.print(Syntax(source, "dm", line_numbers=True, start_line=hit.start_line))


@app.command()
def members(
    ctx: typer.Context,
    type_path: str = typer.Argument(..., help="Type path, e.g. /obj/item"),
) -> None:
    """List procs and vars declared directly on a type."""
    conn = _conn(ctx)
    hits = query.members(conn, type_path)
    if not hits:
        console.print("[yellow]no members (is the type path exact?)[/]")
        raise typer.Exit(1)
    table = Table(show_header=True, header_style="bold")
    table.add_column("kind", width=6)
    table.add_column("name")
    table.add_column("signature", overflow="fold")
    table.add_column("location", style="dim")
    for hit in hits:
        table.add_row(hit.kind, hit.name, escape(hit.signature or ""), hit.location)
    console.print(table)


@app.command()
def outline(
    ctx: typer.Context,
    file: str = typer.Argument(..., help="File path relative to the repo root."),
) -> None:
    """Show every symbol declared in a file, in source order."""
    conn = _conn(ctx)
    # The index stores POSIX-style relative paths; accept Windows separators.
    hits = query.outline(conn, file.replace("\\", "/"))
    if not hits:
        console.print("[yellow]no symbols (check the path)[/]")
        raise typer.Exit(1)
    for hit in hits:
        console.print(f"{hit.start_line:>6}  [cyan]{hit.kind:<5}[/] {hit.path}")


@app.command()
def callers(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Callee symbol path."),
    limit: int = typer.Option(100, "--limit", "-n", min=0),
) -> None:
    """Who calls this proc?"""
    conn = _conn(ctx)
    edges = query.callers(conn, path, limit=limit)
    if not edges:
        console.print("[yellow]no resolved callers[/]")
        raise typer.Exit(1)
    table = Table(show_header=True, header_style="bold")
    table.add_column("caller", overflow="fold")
    table.add_column("at", style="dim")
    table.add_column("resolution", style="dim")
    for edge in edges:
        table.add_row(edge.caller_path or "<top level>", f"{edge.caller_file}:{edge.line}", edge.resolution)
    console.print(table)


@app.command()
def callees(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Caller symbol path."),
    limit: int = typer.Option(100, "--limit", "-n", min=0),
) -> None:
    """What does this proc call?"""
    conn = _conn(ctx)
    hits = query.get_symbol(conn, path)
    if not hits:
        console.print(f"[red]not found:[/] {path}")
        raise typer.Exit(1)
    edges = query.callees(conn, hits[0].id, limit=limit)
    if not edges:
        console.print("[yellow]no calls recorded[/]")
        raise typer.Exit(1)
    table = Table(show_header=True, header_style="bold")
    table.add_column("callee", overflow="fold")
    table.add_column("line", justify="right")
    table.add_column("resolution", style="dim")
    for edge in edges:
        table.add_row(escape(edge.callee_path or edge.callee_raw), str(edge.line), edge.resolution)
    console.print(table)


@app.command()
def impact(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Symbol to analyse."),
    depth: int = typer.Option(3, "--depth", "-d", min=1, max=8),
    limit: int = typer.Option(300, "--limit", "-n", min=0),
) -> None:
    """Transitive reverse dependencies: what breaks if this changes?"""
    conn = _conn(ctx)
    root = query.impact(conn, path, max_depth=depth, limit=limit)
    if root is None:
        console.print(f"[red]not found:[/] {path}")
        raise typer.Exit(1)

    def render(node: query.ImpactNode, tree: Tree) -> None:
        for child in node.children:
            label = f"[cyan]{child.symbol.path}[/] [dim]{child.symbol.file}:{child.symbol.start_line}[/]"
            branch = tree.add(label)
            render(child, branch)

    tree = Tree(f"[bold]{root.symbol.path}[/] [dim]{root.symbol.file}:{root.symbol.start_line}[/]")
    render(root, tree)
    if len(root.declarations) > 1:
        where = ", ".join(f"{hit.file}:{hit.start_line}" for hit in root.declarations)
        console.print(
            f"[yellow]{len(root.declarations)} declarations[/] [dim]({where})[/]; "
            "callers of all of them are included"
        )
    if root.alternatives:
        others = sorted({hit.path for hit in root.alternatives})
        console.print(
            f"[yellow]also matched[/] {escape(', '.join(others))}; "
            "pass the full path to choose one"
        )
    console.print(tree)


@app.command()
def context(
    ctx: typer.Context,
    text: str = typer.Argument(..., help="Natural-language or symbol query."),
    budget: int = typer.Option(24_000, "--budget", "-b", min=0, help="Approximate token budget."),
    seeds: int = typer.Option(6, "--seeds", min=0, help="Number of search hits to start from."),
    no_expand: bool = typer.Option(False, "--no-expand", help="Do not follow call edges or pack shared base procs."),
    semantic: bool = typer.Option(False, "--semantic", "-s", help="Use vector search for seeds."),
    out: Path | None = typer.Option(None, "--out", "-o", help="Write the bundle to a file."),
) -> None:
    """Pack a token-budgeted context bundle for an LLM."""
    paths = _paths(ctx)
    conn = _conn(ctx)
    bundle = _semantic(
        context_mod.build_query_context,
        conn,
        paths.root,
        text,
        budget=budget,
        seed_limit=seeds,
        expand=not no_expand,
        semantic=semantic,
    )
    rendered = bundle.render()
    if out:
        _write_bundle(out, rendered)
        console.print(
            f"[green]wrote[/] {out} · {len(bundle.blocks)} symbols · ~{bundle.tokens:,} tokens"
        )
    else:
        # The bundle is Markdown and DM source is full of `[/obj/item]` paths,
        # which Rich would try to parse as markup.
        console.print(rendered, markup=False)


@app.command()
def signal(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Signal name, e.g. COMSIG_ATOM_ATTACKBY."),
    limit: int = typer.Option(30, "--limit", "-n", min=1, help="Maximum senders and handlers to list."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """Show what a signal passes, who sends it and who handles it."""
    import json

    from . import signal_info

    conn = _conn(ctx)
    info = signal_info.lookup(conn, _paths(ctx).root, name)
    if info is None:
        similar = signal_info.similar(conn, name)
        if as_json:
            console.print_json(json.dumps({"error": f"no such signal: {name}", "similar": similar}))
        else:
            console.print(f"[red]no such signal:[/] {escape(name)}")
            for item in similar:
                console.print(f"  [dim]similar:[/] {escape(item)}")
        raise typer.Exit(2)
    if as_json:
        console.print_json(json.dumps(info.to_dict(limit)))
        return

    console.print(f"[bold]{escape(info.name)}[/]")
    if info.definition is not None:
        console.print(f"  [dim]{escape(f'{info.definition.file}:{info.definition.line}')}[/]")
        for line in info.definition.doc.splitlines():
            console.print(f"  {escape(line)}")
        for item in info.definition.returns:
            about = f"  [dim]{escape(' '.join(item.doc.split()))}[/]" if item.doc else ""
            console.print(f"  returns [cyan]{escape(item.name)}[/]{about}")

    table = Table(title=f"sent by ({len(info.senders):,})", header_style="bold")
    table.add_column("proc", overflow="fold")
    table.add_column("passes, after the source", overflow="fold")
    table.add_column("where", style="dim", overflow="fold")
    for sender in info.senders[:limit]:
        passes = "not read, see the source" if sender.passes is None else ", ".join(sender.passes) or "nothing"
        table.add_row(escape(sender.path or "—"), escape(passes), escape(f"{sender.file}:{sender.line}"))
    console.print(table)
    if len(info.senders) > limit:
        console.print(f"[dim]… {len(info.senders) - limit:,} more (raise --limit)[/]")

    if info.stored_in:
        console.print(f"[dim]also sent through[/] {escape(', '.join(info.stored_in[:5]))}")

    table = Table(title=f"handled by ({len(info.handlers):,})", header_style="bold")
    table.add_column("proc", overflow="fold")
    table.add_column("parameters", overflow="fold")
    table.add_column("where", style="dim", overflow="fold")
    for handler in info.handlers[:limit]:
        params = "[dim]unknown proc[/]" if handler.params is None else escape(handler.params)
        if handler.not_passed:
            params += f"\n[yellow]never passed: {escape(', '.join(handler.not_passed))}[/]"
        table.add_row(escape(handler.path), params, escape(f"{handler.file}:{handler.line}"))
    console.print(table)
    if len(info.handlers) > limit:
        console.print(f"[dim]… {len(info.handlers) - limit:,} more (raise --limit)[/]")


@app.command()
def overrides(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Proc path, e.g. /obj/item/proc/attack_self."),
    limit: int = typer.Option(300, "--limit", "-n", min=0),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """List descendant overrides of a proc and whether they call ..()."""
    import json

    conn = _conn(ctx)
    if not query.get_symbol(conn, path):
        # Distinct from "exists but no overrides": a typo'd path must not
        # look like an empty override family.
        if as_json:
            console.print_json(json.dumps({"error": f"not found: {path}"}))
        else:
            console.print(f"[red]not found:[/] {path}")
        raise typer.Exit(2)
    items = query.overrides(conn, path, limit=limit)
    if as_json:
        console.print_json(
            json.dumps(
                [
                    {
                        "path": item.path,
                        "file": item.file,
                        "line": item.line,
                        "calls_parent": item.calls_parent,
                        "breaks_chain": item.breaks_chain,
                    }
                    for item in items
                ]
            )
        )
        return
    if not items:
        console.print(f"[yellow]no overrides of[/] {path}")
        raise typer.Exit(1)

    table = Table(title=f"overrides of {path} ({len(items):,})", header_style="bold")
    table.add_column("override", overflow="fold")
    table.add_column("where", style="dim", overflow="fold")
    table.add_column("calls ..()", justify="center")
    for item in items[:limit]:
        if item.breaks_chain:
            marker = "[red]no — breaks chain[/]"
        else:
            marker = "[green]yes[/]"
        table.add_row(item.path, f"{item.file}:{item.line}", marker)
    console.print(table)
    if len(items) > limit:
        console.print(f"[dim]… {len(items) - limit:,} more (use --limit)[/]")


@app.command("symbol-context")
def symbol_context(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Symbol path to build context around."),
    budget: int = typer.Option(24_000, "--budget", "-b", min=0),
    out: Path | None = typer.Option(None, "--out", "-o"),
) -> None:
    """Pack the symbol, its fields, callees and callers into one bundle."""
    paths = _paths(ctx)
    conn = _conn(ctx)
    bundle = context_mod.build_symbol_context(conn, paths.root, path, budget=budget)
    rendered = bundle.render()
    if out:
        _write_bundle(out, rendered)
        console.print(f"[green]wrote[/] {out} · ~{bundle.tokens:,} tokens")
    else:
        console.print(rendered, markup=False)


if __name__ == "__main__":
    app()
