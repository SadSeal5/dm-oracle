"""The commands that look things up in the index."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.markup import escape
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.tree import Tree

from .. import context as context_mod
from .. import query
from .common import app, connect, console, paths_of


def _write_bundle(out: Path, rendered: str) -> None:
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        console.print(f"[red]cannot write {out}: {exc}[/]")
        raise typer.Exit(2)


@app.command()
def find(
    ctx: typer.Context,
    pattern: str = typer.Argument(..., help="Substring to look for in symbol paths."),
    kind: str | None = typer.Option(None, "--kind", "-k", help="type, proc, var, verb"),
    limit: int = typer.Option(30, "--limit", "-n", min=0),
) -> None:
    """Find symbols by path substring."""
    conn = connect(ctx)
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
    ranked: bool | None = typer.Option(
        None,
        "--ranked/--full-text",
        help="Rank by how well a symbol answers the question, or list plain full-text matches. "
        "Default: ranked for two or more plain words.",
    ),
) -> None:
    """Search symbols by question, or by text in paths, signatures, docs and bodies."""
    conn = connect(ctx)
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
    paths = paths_of(ctx)
    conn = connect(ctx)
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
    conn = connect(ctx)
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
    conn = connect(ctx)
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
    conn = connect(ctx)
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
    conn = connect(ctx)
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
    conn = connect(ctx)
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
    out: Path | None = typer.Option(None, "--out", "-o", help="Write the bundle to a file."),
) -> None:
    """Pack a token-budgeted context bundle for an LLM."""
    paths = paths_of(ctx)
    conn = connect(ctx)
    bundle = context_mod.build_query_context(
        conn,
        paths.root,
        text,
        budget=budget,
        seed_limit=seeds,
        expand=not no_expand,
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

    from .. import signal_info

    conn = connect(ctx)
    info = signal_info.lookup(conn, paths_of(ctx).root, name)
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

    conn = connect(ctx)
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
    paths = paths_of(ctx)
    conn = connect(ctx)
    bundle = context_mod.build_symbol_context(conn, paths.root, path, budget=budget)
    rendered = bundle.render()
    if out:
        _write_bundle(out, rendered)
        console.print(f"[green]wrote[/] {out} · ~{bundle.tokens:,} tokens")
    else:
        console.print(rendered, markup=False)
