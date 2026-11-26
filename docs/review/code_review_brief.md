# Code Change Review Brief

**Target:** the uncommitted change set in this repository (`codebase-oracle`, a DM/BYOND codebase oracle) vs base commit `92d0264`.

**Artifacts:**
- `docs/review/code_changes.diff` — full diff of all modified + new files (4,030 insertions, 58 deletions, 21 files)
- Changed source files under `oracle/`: `parser.py`, `store.py`, `resolve.py`, `indexer.py`, `query.py`, `mcp_server.py`, `cli.py`, `context.py`, `embed.py`, plus `README.md`
- New tests: `tests/test_signals.py`, `tests/test_refresh_and_overrides.py`; modified: `tests/test_context.py`, `tests/test_embed.py`, `tests/test_mcp.py`

**What the change set does (three phases):**

1. **Call-graph blind spots (Phase 1).** Parser extracts `RegisterSignal`/`SEND_SIGNAL` (with `PROC_REF`/`TYPE_PROC_REF`/`GLOBAL_PROC_REF`/`.proc`/string handler forms), `CALLBACK(...)`/`GLOBAL_PROC_REF(...)`/`addtimer(CALLBACK(...))` targets, and `if(istype(x, /type))` narrowing blocks. Store gains schema v6: `files.size`, `calls.synthetic`, new `signals` and `narrowings` tables. Resolver emits synthetic `signal` edges (emission -> every handler of the same signal constant, rebuilt idempotently) and `callback` edges, composes handler targets into forms the existing resolver understands, consults narrowings during receiver inference (line-aware), and falls back to walking owner ancestors for explicit `/x/proc/name` paths. Parser also records implicit inheritance edges for prefix-form chains like `/obj/item/shield/attack_self()` (deduped per file via `declared_types`).
2. **MCP/agent workflow (Phase 2).** `indexer.ensure_fresh()` does a stat-only mtime+size staleness walk (SHA-1 only on fingerprint mismatch) and incrementally re-indexes changed/added/deleted files; `run_index` shares the fast path. MCP `db()` context manager calls `ensure_fresh` before every tool call (opt-out: `--no-auto-refresh` CLI flag, `ORACLE_AUTO_REFRESH=0` env). New MCP tools: `oracle_outline`, `oracle_port`, `oracle_ci`, `oracle_overrides`. New CLI command `overrides <path> [--json]` listing descendant overrides and whether each calls `..()` (`query.overrides()` uses `type_family` + a `calls.callee_raw='..'` check).
3. **Context packing & embeddings (Phase 3).** `context.py` blocks gain budget-aware `extras`: referenced `#define` values, owner `var/` defaults walked through the inheritance chain, and the parent implementation for `..()` calls (deduped when the parent is already packed). Blocks pack against `budget * (1 - EXTRA_RESERVE)` (15% reserve) so extras are not starved. `embed.py` `symbol_text` splits DM path segments into clean tokens (`reagent_containers` -> "reagent containers", SCREAMING_SNAKE lowercased), keeps signature/body raw, and includes doc comments twice.

**Reported verification state (claims to check, not to trust):** `python -m pytest -q` -> 164 passed. Real-index benchmark on SurfShack13 (6,954 files, 292,937 symbols): v5 baseline vs v6 — `macro` 71,245 -> 60,031, `ambiguous` 13,747 -> 12,492, new kinds `signal=7,824`, `callback=2,928`. Eval `evals/ss13.json`: lexical and semantic both recall@5 94%, MRR 0.941, top-1 94%. `ensure_fresh` timings on the real repo: 0.63 s no-op walk, ~5 s for one edited file.

**Review task:** audit the diff and the changed files themselves. Read the actual code, not just the diff. Verify claims against the code. Report findings with Severity [Blocker | Major | Nit], affected file:line scope, and a concrete rationale/recommendation.
