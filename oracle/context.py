"""Context packing: turn a query into a token-budgeted bundle for an LLM."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import embed, query
from .parser import ALL_CAPS_WORD_RE
from .store import PARENT_CALLS

# Names of macros referenced by a proc body: ALL_CAPS with an underscore,
# e.g. `COMSIG_PARENT_ATTACKBY`. Single-word constants (SECONDS, MINUTES) are
# deliberately not matched — too many false positives in bodies.
_DEFINE_WORD_RE = ALL_CAPS_WORD_RE
_WORD_RE_CACHE: dict[str, re.Pattern[str]] = {}

# Share of the budget reserved for block extras (defines, vars, parent
# implementations). Blocks pack against the remaining 85%: enrichment facts
# are small and dense with meaning, but they must not compete with whole
# source spans for a budget that block packing has already spent.
EXTRA_RESERVE = 0.15


def estimate_tokens(text: str) -> int:
    """Cheap token estimate. Code is denser than prose; ~3.6 chars/token."""
    return max(1, int(len(text) / 3.6))


def _word_bound(name: str) -> re.Pattern[str]:
    pattern = _WORD_RE_CACHE.get(name)
    if pattern is None:
        pattern = re.compile(rf"\b{re.escape(name)}\b")
        _WORD_RE_CACHE[name] = pattern
    return pattern


@dataclass
class ContextBlock:
    title: str
    symbol: query.SymbolHit
    source: str
    reason: str
    # Small supporting snippets packed inside the block: ("Defines used",
    # "#define X 1"), ("Vars of /type used here", "var/force = 10"), ...
    extras: list[tuple[str, str]] = field(default_factory=list)

    @property
    def tokens(self) -> int:
        cost = estimate_tokens(self.source)
        for _title, text in self.extras:
            cost += estimate_tokens(text)
        return cost


@dataclass
class ContextBundle:
    query: str
    blocks: list[ContextBlock] = field(default_factory=list)
    dropped: int = 0
    budget: int = 0

    @property
    def tokens(self) -> int:
        return sum(block.tokens for block in self.blocks)

    def render(self) -> str:
        lines: list[str] = []
        lines.append(f"# Context bundle: {self.query}")
        lines.append("")
        lines.append(
            f"_{len(self.blocks)} symbols, ~{self.tokens:,} tokens "
            f"(budget {self.budget:,}), {self.dropped} dropped_"
        )
        lines.append("")
        lines.append("## Index")
        for i, block in enumerate(self.blocks, 1):
            lines.append(f"{i}. `{block.symbol.path}` — {block.symbol.location} ({block.reason})")
        lines.append("")

        for i, block in enumerate(self.blocks, 1):
            lines.append(f"## {i}. {block.symbol.path}")
            lines.append("")
            lines.append(f"`{block.symbol.file}:{block.symbol.start_line}` · {block.reason}")
            if block.symbol.signature:
                lines.append("")
                lines.append(f"```dm\n{block.symbol.signature}\n```")
            lines.append("")
            lines.append("```dm")
            lines.append(block.source.rstrip())
            lines.append("```")
            for title, text in block.extras:
                lines.append("")
                lines.append(f"**{title}**")
                lines.append("")
                lines.append("```dm")
                lines.append(text.rstrip())
                lines.append("```")
            lines.append("")
        return "\n".join(lines)


def _add(
    bundle: ContextBundle,
    root: Path,
    hit: query.SymbolHit,
    reason: str,
    seen: set[str],
    max_tokens: int,
    cache: dict[str, list[str]],
) -> bool:
    key = f"{hit.path}@{hit.file}:{hit.start_line}"
    if key in seen:
        return False
    if max_tokens <= 0:
        bundle.dropped += 1
        return False
    source = query.source_span(root, hit, cache)
    if not source:
        return False
    cost = estimate_tokens(source)
    if bundle.tokens + cost > max_tokens and bundle.blocks:
        bundle.dropped += 1
        return False
    seen.add(key)
    bundle.blocks.append(ContextBlock(title=hit.path, symbol=hit, source=source, reason=reason))
    return True


def _referenced_defines(conn: sqlite3.Connection, source: str, limit: int = 8) -> list[tuple[str, str]]:
    """``#define`` values for ALL_CAPS macros the proc body references."""
    names = list(dict.fromkeys(_DEFINE_WORD_RE.findall(source)))
    found: dict[str, str] = {}
    for start in range(0, len(names), 400):
        chunk = names[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT name, value FROM defines WHERE name IN ({placeholders})", chunk
        ):
            found.setdefault(row["name"], row["value"] or "")
    out = []
    for name in names:  # keep source order, not table order
        if name in found:
            out.append((name, found[name]))
        if len(out) >= limit:
            break
    return out


def _owner_chain(conn: sqlite3.Connection, owner: str | None) -> list[str]:
    """The owner type and its ancestors, nearest first."""
    if not owner:
        return []
    chain: list[str] = []
    current: str | None = owner
    seen: set[str] = set()
    while current and current not in seen and len(chain) < 16:
        seen.add(current)
        chain.append(current)
        row = conn.execute(
            "SELECT parent FROM inherits WHERE child = ? ORDER BY explicit DESC, id LIMIT 1",
            (current,),
        ).fetchone()
        if row is not None:
            current = row["parent"]
            continue
        current = current.rsplit("/", 1)[0] if current.count("/") > 1 else None
    return chain


def _referenced_vars(
    conn: sqlite3.Connection,
    owner: str | None,
    source: str,
    limit: int = 10,
) -> list[str]:
    """Owner-type ``var/`` declarations whose names the proc body uses.

    Inheritance matters: a proc on ``/obj/item/sword`` reads ``force`` off
    ``/obj/item`` just as well as its own vars.
    """
    out: list[str] = []
    seen_names: set[str] = set()
    for type_path in _owner_chain(conn, owner):
        for member in query.members(conn, type_path, limit=300):
            if member.kind != "var" or not member.signature:
                continue
            # A closer declaration shadows this one; the default the proc
            # actually reads is the nearest one.
            if member.name in seen_names:
                continue
            if _word_bound(member.name).search(source):
                seen_names.add(member.name)
                out.append(member.signature)
                if len(out) >= limit:
                    return out
    return out


def _parent_edge(conn: sqlite3.Connection, block: ContextBlock) -> str | None:
    """The resolved parent-call (``..()``/``.()``) target of a packed proc."""
    placeholders = ",".join("?" for _ in PARENT_CALLS)
    row = conn.execute(
        f"SELECT callee_path FROM calls "
        f"WHERE caller_symbol_id = ? AND callee_raw IN ({placeholders}) "
        f"AND callee_path IS NOT NULL ORDER BY line LIMIT 1",
        (block.symbol.id, *PARENT_CALLS),
    ).fetchone()
    if row is None or not row["callee_path"] or row["callee_path"] == block.symbol.path:
        return None
    return row["callee_path"]


def _parent_implementation(
    conn: sqlite3.Connection,
    root: Path,
    block: ContextBlock,
    cache: dict[str, list[str]],
    parent_path: str,
) -> str | None:
    """The parent's implementation source, when the proc calls ``..()``."""
    targets = query.get_symbol(conn, parent_path)
    if not targets:
        return None
    return query.source_span(root, targets[0], cache)


def _enrich_blocks(
    conn: sqlite3.Connection,
    root: Path,
    bundle: ContextBundle,
    cache: dict[str, list[str]],
) -> None:
    """Give packed procs their supporting facts, within the token budget.

    A proc rarely makes sense alone: its body is full of ``#define`` macros,
    it reads owner-type vars, and when it calls ``..()`` its behaviour is the
    parent's behaviour plus a delta. Those three facts are cheap to state and
    expensive for an LLM to guess, so they are packed alongside the source.
    Blocks are packed against ``budget * (1 - EXTRA_RESERVE)`` so this pass
    has a reserved slice to fill rather than leftovers.
    """
    packed = {block.symbol.path for block in bundle.blocks}
    # Parent sources already emitted as an extra — N overrides of the same
    # base must not each embed the full parent body again.
    packed_extras: set[str] = set()
    for block in bundle.blocks:
        if block.symbol.kind not in ("proc", "verb"):
            continue
        source = block.source

        defines = _referenced_defines(conn, source)
        if defines:
            text = "\n".join(
                f"#define {name} {value}".rstrip() for name, value in defines
            )
            _pack_extra(bundle, block, "Defines used here", text)

        owner = block.symbol.parent
        vars_ = _referenced_vars(conn, owner, source)
        if vars_:
            _pack_extra(
                bundle, block, f"Vars of {owner} used here", "\n".join(vars_)
            )

        # The parent implementation matters most: an override is meaningless
        # without knowing what the base case does.
        parent_path = _parent_edge(conn, block)
        if parent_path and parent_path not in packed and parent_path not in packed_extras:
            parent_source = _parent_implementation(conn, root, block, cache, parent_path)
            if parent_source:
                title = "Parent implementation (called via ..())"
                if parent_path:
                    title += f" — {parent_path}"
                if _pack_extra(bundle, block, title, parent_source):
                    packed_extras.add(parent_path)


def _pack_extra(
    bundle: ContextBundle,
    block: ContextBlock,
    title: str,
    text: str,
) -> bool:
    """Append an extra to a block if it still fits the budget."""
    if not text.strip():
        return False
    cost = estimate_tokens(text)
    if bundle.tokens + cost > bundle.budget:
        return False
    block.extras.append((title, text))
    return True


def build_query_context(
    conn: sqlite3.Connection,
    root: Path,
    text: str,
    budget: int = 24_000,
    seed_limit: int = 6,
    expand: bool = True,
    semantic: bool = False,
) -> ContextBundle:
    bundle = ContextBundle(query=text, budget=budget)
    seen: set[str] = set()
    cache: dict[str, list[str]] = {}
    # The reserve never starves the very first block: a tiny budget still
    # packs the seed, just without extras.
    pack_cap = int(budget * (1 - EXTRA_RESERVE)) or budget
    seed_limit = max(0, int(seed_limit))

    stripped = text.strip()
    if semantic:
        ranked = embed.hybrid_semantic_search(conn, stripped, limit=max(seed_limit * 4, 12))
    elif "/" in stripped or " " not in stripped:
        # Looks like a symbol name or path: path search ranks the canonical
        # definition first, which is usually what the caller wants.
        ranked = query.find(conn, stripped, limit=max(seed_limit * 4, 12))
    else:
        ranked = query.hybrid_search(conn, stripped, limit=max(seed_limit * 4, 12))

    seeds = [(hit, "") for hit in ranked[:seed_limit]]
    # Vars make poor anchors: make sure a few procs from the ranked list are
    # represented even when the top hits are fields. `--seeds 0` means no seeds.
    extra_procs = (
        [hit for hit in ranked[seed_limit:] if hit.kind in ("proc", "verb")][:3]
        if seed_limit
        else []
    )
    seeds.extend((hit, "") for hit in extra_procs)

    if not seeds and seed_limit:
        seeds = query.search_text(conn, stripped, limit=seed_limit)
    if not seeds and seed_limit:
        seeds = [(hit, "") for hit in query.find(conn, stripped, limit=seed_limit)]

    for hit, _snippet in seeds:
        _add(bundle, root, hit, "search hit", seen, pack_cap, cache)

    if expand:
        for block in list(bundle.blocks):
            hit = block.symbol
            if hit.kind not in ("proc", "verb"):
                continue
            for edge in query.callees(conn, hit.id, limit=20):
                if not edge.callee_path:
                    continue
                targets = query.get_symbol(conn, edge.callee_path)
                if targets:
                    _add(bundle, root, targets[0], f"callee of {hit.path}", seen, pack_cap, cache)
            for edge in query.callers(conn, hit.path, limit=10):
                if not edge.caller_path:
                    continue
                targets = query.get_symbol(conn, edge.caller_path)
                if targets:
                    _add(bundle, root, targets[0], f"caller of {hit.path}", seen, pack_cap, cache)

    _enrich_blocks(conn, root, bundle, cache)
    return bundle


def build_symbol_context(
    conn: sqlite3.Connection,
    root: Path,
    symbol_path: str,
    budget: int = 24_000,
    depth: int = 1,
) -> ContextBundle:
    bundle = ContextBundle(query=symbol_path, budget=budget)
    seen: set[str] = set()
    cache: dict[str, list[str]] = {}
    # The reserve never starves the very first block: a tiny budget still
    # packs the target, just without extras.
    pack_cap = int(budget * (1 - EXTRA_RESERVE)) or budget
    hits = query.get_symbol(conn, symbol_path)
    if not hits:
        return bundle

    root_hit = hits[0]
    _add(bundle, root, root_hit, "target", seen, pack_cap, cache)

    # For a type, its fields are its own members; for a proc, they live on the
    # owner type.
    owner = root_hit.path if root_hit.kind == "type" else root_hit.parent
    if owner:
        for member in query.members(conn, owner, limit=40):
            if member.kind == "var":
                _add(bundle, root, member, f"field of {owner}", seen, pack_cap, cache)

    if depth >= 1:
        for edge in query.callees(conn, root_hit.id, limit=30):
            if edge.callee_path:
                targets = query.get_symbol(conn, edge.callee_path)
                if targets:
                    _add(bundle, root, targets[0], f"callee of {root_hit.path}", seen, pack_cap, cache)
        for edge in query.callers(conn, root_hit.path, limit=15):
            if edge.caller_path:
                targets = query.get_symbol(conn, edge.caller_path)
                if targets:
                    _add(bundle, root, targets[0], f"caller of {root_hit.path}", seen, pack_cap, cache)

    _enrich_blocks(conn, root, bundle, cache)
    return bundle
