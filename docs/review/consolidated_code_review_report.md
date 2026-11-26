# Consolidated Code-Change Review Report

**Target:** the uncommitted change set in this repo (`codebase-oracle`, dm-oracle) vs base commit `92d0264` — schema v5 → v6 plus Phases 1–3 (signals/callbacks/narrowings, auto-refresh + new MCP tools + `overrides`, context extras + DM-aware embeddings).
**Inputs:** `docs/review/code_review_brief.md`, `docs/review/code_changes.diff` (UTF-8), all changed files under `oracle/` and `tests/`, `README.md`.
**Mode:** consolidated full-flow review — 8 fresh-context Goldfish reviewers, findings deduplicated below.
**Reviewers:** `egm-zoom-out`, `egm-inventive-catalyst`, `egm-comprehension`, `egm-design`, `egm-structural`, `egm-style`, `egm-implementation-readiness`, `egm-codebase-details`.
**Process note:** the first diff export was UTF-16 and unreadable by the file tools; regenerated as UTF-8 (`code_changes.diff`). Reviewers audited the working-tree files directly, which is authoritative.

**Priority summary:** 2 Blockers · 20 Majors · ~18 Nits — **all Blockers/Majors resolved in the post-fix pass; see the resolution record at the bottom.**

---

## 🔴 Blockers

### B1. `ORACLE_AUTO_REFRESH=0` never fires on the documented entry point
**Sources:** codebase-details B1; implementation-readiness finding 1; comprehension finding 1.
**Scope:** `oracle/cli.py:252`, `oracle/mcp_server.py:34-36, 69-72`; README `mcp` section; module docstring `mcp_server.py:13`.
`cli.py` calls `create_server(paths, auto_refresh=not no_auto_refresh)` — always a concrete bool, so the `auto_refresh is None → _auto_refresh_enabled()` branch never runs for `oracle mcp`. The env var only works for programmatic callers (tests). README and docstring both promise the env opt-out.
**Remedy:** in `cli.py`, pass `auto_refresh=None` when the flag is absent (flag = explicit off, otherwise env decides); add a test that sets the env var and invokes `mcp` without the flag.

### B2. `ensure_fresh` can leave a permanently half-resolved index after a mid-refresh failure
**Sources:** design finding 1.
**Scope:** `oracle/indexer.py:346-360`; fast path at `indexer.py:342-344`; `mcp_server.py:80-86`.
File rows + fingerprints commit in one transaction; `_dedupe` + `resolve_all` commit in a second. A crash/`SQLITE_BUSY` in between leaves updated fingerprints with stale `calls` rows; the next `ensure_fresh` sees matching fingerprints, returns `None`, and the graph is never re-resolved. MCP swallows the error, so answers stay degraded silently.
**Remedy:** write a `needs_resolve=1` row in `meta` before the file-write transaction and clear it only after `resolve_all` commits; the fast path checks the flag and runs resolution when set. Optionally `BEGIN IMMEDIATE` around the whole refresh.

---

## 🟡 Majors

### M1. Cross-fork connections (`diff`/`port`) only warn on schema mismatch — silent incomplete results
**Sources:** zoom-out finding 1. **Scope:** `oracle/cli.py:74-82` (`_other_conn`) vs `store.py:260-262`, `cli.py:48-57`.
Local commands hard-fail with a `--force` hint; `_other_conn` prints a stderr warning and proceeds against a v5 DB, so port call-site lists are quietly missing all signal/callback/synthetic edges.
**Remedy:** make `_other_conn` raise `SchemaMismatch` with the rebuild hint like every other entry point (v6 is unreleased; clean rebuild is the chosen migration strategy — enforce it consistently).

### M2. Synthetic edges are indistinguishable from real edges at the read API
**Sources:** inventive-catalyst finding 1; zoom-out finding 2. **Scope:** `oracle/query.py:33-40` (`CallEdge`), `resolve.py:404-459`, `store.py:69-85`.
`calls.synthetic`/`kind` exist but `CallEdge` carries neither; `oracle_callers`/`oracle_callees` return registration edges and synthetic emission edges both as `resolution: "signal"`. `signals.target_raw` is written but never read; emission→handler linking is repo-global per constant (over-approximation that inflates `impact`/`ci` blast radius).
**Remedy:** add `kind`/`synthetic` to `CallEdge` and the MCP JSON for callers/callees (additive fields). Keep global linking as a documented over-approximation (accepted trade-off), or restrict to the target's type family when `target_raw` is statically a type path.

### M3. Concurrent `ensure_fresh` runs can duplicate rows for the same file
**Sources:** design finding 2. **Scope:** `indexer.py:312, 181`, `store.py:315-325`.
Both processes read `existing` before either writes; no unique constraint catches the second insert of symbols/calls/FTS for the same `file_id`.
**Remedy:** inside the write transaction (`BEGIN IMMEDIATE`), re-read `SELECT sha1 FROM files WHERE path=?` and skip when it equals the freshly computed digest.

### M4. mtime+size fingerprint can miss mtime-preserving same-size writes; SHA-1 never consulted then
**Sources:** design finding 3; inventive-catalyst finding 3. **Scope:** `indexer.py:54-56, 325-338`.
Fast path treats `size == st_size and mtime == st_mtime` as proof of no change. FAT32/network mounts with coarse granularity, or `rsync -a`/`cp -p`-style mtime-preserving writes, are invisible; the SHA-1 check only runs on fingerprint *mismatch*.
**Remedy:** document the residual risk in the indexer docstring + README (hashing every file on every walk would defeat the 0.63 s no-op path). Optional hardening: compare `st_mtime_ns` and, where the FS provides it, `st_ino`.

### M5. Every refresh re-resolves the entire graph under the writer lock
**Sources:** design finding 4; inventive-catalyst finding 5; zoom-out finding 8. **Scope:** `indexer.py:346-360`, `resolve.py:363-401`.
`resolve_all` re-resolves all ~300k call rows and full-scans `DELETE FROM calls WHERE synthetic=1` (no index) on any single-file edit — the ~5 s cost; concurrent writers block up to `busy_timeout` then answer stale.
**Remedy (later):** scope re-resolution to changed files' edges + affected synthetic edges; add partial index `calls(synthetic) WHERE synthetic=1` (in M18) to shrink the delete. Accepted as a deliberate trade-off for now; document it.

### M6. Nested `istype` narrowings resolve to the outer type — false edges
**Sources:** design finding 5. **Scope:** `resolve.py:172-177` (`_narrowed_type` returns the first containing range; DFS pre-order inserts outer blocks first). Verified in code.
`if(istype(x,/a)) { if(istype(x,/b)) { x.foo() } }` attributes the call to `/a/...` instead of `/b/...`. Tests only cover sibling blocks.
**Remedy:** among all containing ranges pick the innermost (max `start_line`). + test with nested blocks.

### M7. `.proc` / `"proc"` handler forms ignore the CALLBACK/INVOKE receiver — false edges that fan into signal edges
**Sources:** design finding 6; readiness finding 7. **Scope:** `parser.py:938-944` (`_DOT_PROC_RE`/`_STR_PROC_RE` return the bare name, never using `receiver`). Verified in code.
`CALLBACK(other, "on_hit")` inside `/obj/proc/foo` edges to `/obj/proc/on_hit` instead of the receiver's handler; for `RegisterSignal` the mis-resolved handler then receives synthetic edges from every `SEND_SIGNAL` of that constant.
**Remedy:** in `_handler_target`, compose `recv.name` (or `/type/proc/name` when recv is a path) for the dot/string forms when a receiver argument is present — same as the `PROC_REF` branch. + test.

### M8. Synthetic signal edges fan out to guessed handlers (`virtual`/`declared`)
**Sources:** design finding 7. **Scope:** `resolve.py:404-458`, `resolve.py:249, 276`.
Handler targets like `get_turf(src).p` fall back to name-only heuristics; a guessed `virtual`/`declared` handler then gets edges from every emission of the signal.
**Remedy:** only create synthetic emission→handler edges for handlers whose registration edge resolved `exact`/`inherited` on the owner chain; skip or mark the rest. + test.

### M9. Member-form invocations (`X.RegisterSignal(...)`, `X.SEND_SIGNAL(...)`) are not recognized; lowercase string signals dropped
**Sources:** design finding 8. **Scope:** `parser.py:1082-1100` (exact string match on the call target), `parser.py:895` (`_SIGNAL_NAME_RE` is SCREAMING_SNAKE only).
**Remedy:** match on the last path segment of the target (`lowered.rsplit(".", 1)[-1]`); normalize the signal key (uppercase string-literal signals to match macro convention). + test.

### M10. `ensure_fresh` silently invalidates embeddings — semantic search misses edited symbols with no warning
**Sources:** design finding 9. **Scope:** `indexer.py:180-187`, `store.py:161-166`, `embed.py:382-387`.
Re-indexed files get new symbol ids; their embeddings cascade away; `has_embeddings()` still returns true from remaining rows, so `--semantic` fuses a matrix that lacks the just-edited symbols.
**Remedy:** set a `embeddings_dirty` flag in `meta` on any `ensure_fresh` write; `has_embeddings()` returns false while it is set, so semantic falls back to lexical until `oracle embed` is re-run. + test.

### M11. Parent-implementation extra is duplicated across N overrides of the same base
**Sources:** design finding 10. **Scope:** `context.py:237, 265-266`.
`packed` only contains block paths, so N overrides calling `..()` to the same base each embed the full parent source again.
**Remedy:** track a `packed_extras` set of parent paths already emitted and skip duplicates. + test.

### M12. README/docstring overclaim the freshness guarantee
**Sources:** comprehension finding 2; inventive-catalyst finding 3. **Scope:** `mcp_server.py:10-13`, README `mcp` section vs `mcp_server.py:80-86`.
Docs say answers are "never from a stale snapshot"; `db()` wraps `ensure_fresh` in `try/except ... : pass` — best-effort, may be one edit behind on DB errors.
**Remedy:** calibrate both docstrings/README to "best-effort; on a locked/unwritable DB the answer may be one edit behind". (B2 removes the permanent case.)

### M13. README architecture/data-model section is stale against v6; several numeric/wording inconsistencies
**Sources:** structural; style; comprehension; details. **Scope:** `README.md:419-463, 518, 539, 44 vs 83, 73 vs 9, 99-100, 354-355, 178-179`.
- Data model lists only v5 tables; omits `signals`, `narrowings`, `files.size`, `calls.kind`/`synthetic`; "Schema v5 adds…" prose never mentions v6; parser module line omits signals/narrowings.
- Roadmap says "nine tools" (now 13); Development says "130 tests" (now 164); "≈72 s" vs "~81 s"; resolution table keeps v5 counts and shows `signal`/`callback` as "—".
- `_DEFINE_WORD_RE` comment and README example claim `SECONDS`-style names match; the regex requires an underscore (context.py:12-14).
- `*_PROC_REF` handler forms and the tree-sitter node vocabulary are never defined in README; `docs/ARCHITECTURE.md` (which has the grammar table) is never linked.
- mcp section says "read and re-parsed" where the code reads to verify SHA-1 and only re-parses on content change.
**Remedy:** one README pass: v6 data model + schema prose, real counts (v6 measured: macro 60,031; ambiguous 12,492; signal 7,824; callback 2,928), fix the define-regex example/comment, add PROC_REF one-liners + link to `docs/ARCHITECTURE.md`, calibrate the freshness wording, unify the timing numbers, mention `EXTRA_RESERVE` in the context section.

### M14. `oracle_overrides` has no not-found error — empty list is ambiguous
**Sources:** comprehension finding 6. **Scope:** `mcp_server.py:387-411`, `query.py:361-419`, `cli.py:1102-1147`.
A typo'd path returns `{"overrides": []}`, indistinguishable from "exists but no overrides"; other tools return `{"error": "not found: …"}`.
**Remedy:** MCP tool checks `query.get_symbol` first and returns the standard error JSON; CLI prints a distinct "not found" message with exit 2 for a missing base symbol (keep exit 1 + "no overrides" for a real empty family).

### M15. `collect_calls` grew into a multi-concern ~110-line function
**Sources:** structural. **Scope:** `parser.py:1013-1122`.
Plain calls, `new`, proc-refs, RegisterSignal, SEND_SIGNAL, CALLBACK/INVOKE in one pass with four nested closures.
**Remedy:** extract the indirect-macro handling into a module-level helper; keep `collect_calls` as the walk.

### M16. Dead code: `dm_expand_identifiers` (+ regex) has no production caller; unused `Path` import
**Sources:** style 3.1/3.2; readiness 6; zoom-out 3; details N3. **Scope:** `embed.py:142-157, 15`; only `test_embed.py` references it.
**Remedy:** delete the function, its regex, and its test (the raw-signature/body decision is deliberate and documented); drop the unused import.

### M17. Two definitions of "parent call": resolver accepts `..` and `.`, `overrides`/context check only `'..'`
**Sources:** inventive-catalyst finding 6; comprehension finding 7; design finding 18. **Scope:** `resolve.py:63` vs `query.py:405-408`, `context.py:195-198`. Verified in code.
An override calling `.()` is reported `breaks_chain` and gets no parent extra.
**Remedy:** one shared `PARENT_CALLS = {"..", "."}` constant (in `store.py`) consumed by resolve, `query.overrides`, and `context._parent_edge`.

### M18. New tables lack `file_id` indexes; no `calls(synthetic)` index; `stats()` omits the new tables
**Sources:** structural; design finding 14. **Scope:** `store.py:109-135, 82-85, 463-468`.
`DELETE FROM calls WHERE synthetic=1` and per-file cascades full-scan; `oracle stats` never shows `signals`/`narrowings`.
**Remedy:** add `idx_signals_file`, `idx_narrowings_file`, partial `idx_calls_synthetic` (`WHERE synthetic=1`), and count both tables in `stats()`.

### M19. `oracle_ci` (MCP) and CLI `ci` disagree at `--depth 0`
**Sources:** structural. **Scope:** `mcp_server.py:333-341` vs `cli.py:626-643` — MCP always merges `removed_impact`, CLI guards with `if depth:`.
**Remedy:** mirror the CLI guard in the MCP tool.

### M20. `..()` resolves only against the direct parent, not the nearest ancestor defining the proc
**Sources:** design finding 13. **Scope:** `resolve.py:226-234`.
Also starves `context._parent_edge`, so the parent-implementation extra is skipped exactly when the parent is inherited further up.
**Remedy:** walk `chain[1:]` and use the first ancestor that defines the proc.

---

## 🟢 Nits (selected; full detail in per-reviewer notes)

- **N1.** `! istype(...)` with a space after `!` is treated as a positive narrowing (design 11) — false narrowing; fix by rejecting `!\s*istype` in the condition. (`parser.py:818-820`)
- **N2.** Narrowings keyed by `proc_path` only — line ranges from different files of the same proc (`#include`) can collide (zoom-out 7). Key by `(file_id, proc_path)` or check the call's `file_id`.
- **N3.** Changed files are read twice (hash walk, then parse) — can index different bytes than hashed (design 20). Pass the read bytes into the parser.
- **N4.** Test hygiene: "Phase 1/2" jargon in test names/comments; mid-function imports; a no-op `insert_narrowings(conn, [])`; a disjunctive `assert "error" in payload or (...)` (style 4.x, comprehension 12). Tighten/clean.
- **N5.** `EXTRA_RESERVE` defined below its first use (structural) — move to module top.
- **N6.** Staleness walk duplicated between `run_index` and `ensure_fresh` (structural) — extract a shared `_plan_changes`.
- **N7.** ALL_CAPS regex duplicated in `context.py:14` and `parser.py:895` (zoom-out 5) — share one definition.
- **N8.** `_owner_chain` (context) duplicates `Resolver.ancestors` semantics with different details (zoom-out 4) — extract a light shared `inheritance_chain(conn, path)` helper.
- **N9.** `_parent_edge` called twice per block (style 3.3) — reuse the result.
- **N10.** `embed.symbol_text` docstring overclaims CamelCase splitting (only `_` is split) and path terms are effectively double-weighted via the signature (design 15) — fix docstring.
- **N11.** `overrides()` lists `kind='proc'` only — verb overrides missed; `type_family` reloads `inherits` per call and silently truncates at 200k (design 18, query.py:392, 111-129).
- **N12.** First packed block can exceed the budget (context.py:115 `and bundle.blocks` exemption); `estimate_tokens` excludes rendered Markdown scaffolding (design 16) — document.
- **N13.** Extras caps are silent (owner chain 16, members 300/type, first define value wins on redefinition) (design 17) — document.
- **N14.** Top-level `SEND_SIGNAL` (no caller symbol) gets no synthetic edges; repeated emissions in one proc collapse to one edge (readiness 5) — document as intentional in `_link_signal_emissions`.
- **N15.** `store.py` diff drops the trailing newline (design 19).
- **N16.** Pre-v6 DBs without a `schema_version` row get a raw `OperationalError` instead of the rebuild hint (readiness 8) — treat missing version as mismatch.
- **N17.** `cli.py` still uses `typing.Optional` while the rest of the change set uses `X | None` (style 3.5) — pre-existing; align opportunistically.
- **N18.** `EXTRA_RESERVE` is a flat 15% tax even when no block has extras (zoom-out 6, TRIZ 4) — accepted; could compute the cap after a cheap candidate pass.

## Areas verified clean (no action)

- Layering/import graph acyclic; parser stays leaf; new logic landed in the right modules (structural).
- Migration enforcement consistent locally (single `SCHEMA_VERSION`, refuse-before-DDL, `--force` hints in CLI/MCP/ensure_fresh, `size=-1`/`synthetic=0` safe defaults, old-DB tests) (readiness, design).
- Backward compat: all pre-existing CLI commands/flags/JSON shapes unchanged; `insert_file`/`create_server` signatures backward compatible; 9 original MCP tools intact and pinned by tests (readiness, details).
- All 13 MCP tool names, all CLI commands, `ci_mod.*` functions, `multi.port` signature, `evals/ss13.json` references exist as documented — no non-existent references (details).
- New MCP tools are thin wrappers over existing `query`/`ci_mod`/`multi` functions — no duplication (zoom-out).
- Synthetic-edge rebuild idempotent (`DELETE WHERE synthetic=1` + re-insert, tested across reruns and full re-index) (design, readiness).
- Deleted-file cascade handling correct and tested (design).
- Prefix-form implicit inheritance with per-file `declared_types` dedupe feeds `type_family` correctly (zoom-out).
- `istype` extraction excludes `!istype`/`||` and is block-scoped; consulted only as last resort in receiver inference (zoom-out).
- Benchmark arithmetic internally consistent (macro −11,214 ≈ signal 7,824 + callback 2,928 + remainder; recall 16/17 = 94.1%) (design).
- 164 test functions counted across 12 files; new tests genuinely fail without their feature (readiness spot-checks).
- Embedding design (path split once, doc ×2, raw signature/body) is reasoned and eval-backed: lexical and semantic both 94% recall@5, MRR 0.941 (TRIZ cleared it: "no false compromise detected").

## Proposed resolution status

Pending author decision (EGM gate): apply fixes for B1–B2 and M1–M20 with tests, then re-run the suite and re-benchmark on SurfShack13; Nits either fixed in the same pass or recorded as accepted trade-offs above.

---

## ✅ Resolution record (post-fix pass)

**Decision applied:** all Blockers + Majors fixed with regression tests; the full suite and the SurfShack13 re-benchmark were re-run. 186 tests pass (`python -m pytest -q`). New regression tests live in `tests/test_review_fixes.py` (23 tests, one per fix).

| # | Status | Implementation |
| --- | --- | --- |
| B1 | ✅ fixed | `cli.py` `mcp` now passes `auto_refresh=None` when `--no-auto-refresh` is absent (tri-state flag), so `ORACLE_AUTO_REFRESH=0` fires on the documented entry point. Tests: CLI arg capture + env-var integration. |
| B2 | ✅ fixed | `indexer.ensure_fresh` writes `meta.needs_resolve=1` (committed) before the file-write transaction and clears it only after `resolve_all` commits; the fast path re-resolves when the flag is set. The write phase runs under `BEGIN IMMEDIATE`. Test: simulated crash mid-refresh is retried. |
| M1 | ✅ fixed | `_other_conn` now raises `store.SchemaMismatch` (callers render it on stderr + exit 2, keeping `--json` stdout clean). `_conn`/MCP/indexer use the shared `store.is_old_index`. Tests: `_other_conn` raises; `diff --json` exits 2 with clean stdout. |
| M2 | ✅ fixed | `query.CallEdge` gained `kind`/`synthetic`; `callers`/`callees` SQL selects them; MCP `_edge` JSON exposes both (additive). Test: registration edge `synthetic=0`, emission edge `synthetic=1`, both `kind="signal"`. |
| M3 | ✅ fixed | inside `BEGIN IMMEDIATE`, the sha1 is re-read per file and the write is skipped when another writer already indexed the same content. Test: monkeypatched stale `_existing_files` + spy on `_index_one` → zero rewrites, zero duplicate rows. |
| M4 | ✅ documented | residual risk stated in `_fingerprint_matches` docstring + README `index` section (mtime-preserving same-size writes are invisible; hashing every file would defeat the no-op walk). |
| M5 | ✅ accepted trade-off + partial mitigation | `idx_calls_synthetic` partial index added (M18); global `resolve_all` on refresh (~5 s) documented as deliberate in README. Scoped re-resolution left as future work. |
| M6 | ✅ fixed | `_narrowed_type` picks the innermost containing range (max `start_line`). Test: nested `istype` resolves to the inner type. |
| M7 | ✅ fixed | `_handler_target` composes `recv.name` / `/type/proc/name` / `/proc/name` for dot, string and `PROC_REF` forms via shared `_with_receiver`. Test: three CALLBACK forms on a typed receiver all resolve to the receiver's handler; no bare-name edge. |
| M8 | ✅ fixed | `_link_signal_emissions` only links handlers resolved `exact`/`inherited`/`global`/`receiver`/`unique`/`file-local` (`_CONFIDENT_RESOLUTIONS`); guessed ones stay unlinked and keep `handler_path NULL`. Test: ambiguous handler gets no synthetic edge; confident one does. |
| M9 | ✅ fixed | `_indirect` matches the last path segment (member form `src.RegisterSignal(sig, handler)` with shifted args) and `_signal_name` accepts string literals, aliased to macro names through the `defines` table both directions. Tests: member-form register + string-literal emission link. |
| M10 | ✅ fixed | any write in `run_index`/`ensure_fresh` sets `meta.embeddings_dirty=1`; `embed.has_embeddings` returns false while set; `_cache_key` includes the flag; `build_embeddings` clears it. Tests: flag set on re-index, gates `has_embeddings`, cleared by re-embed. |
| M11 | ✅ fixed | `_enrich_blocks` tracks `packed_extras` (parent paths already emitted) and packs the parent implementation once per bundle. Test: two overrides of one base → exactly one parent extra. |
| M12 | ✅ fixed | `mcp_server.py` docstring + README `mcp` section now say best-effort ("may be one edit behind on a locked/unwritable DB"). |
| M13 | ✅ fixed | README pass: v6 data model + schema-v6 prose, fresh resolution counts, 13 tools, 186 tests, unified ~81 s, `SECONDS` define-regex example fixed, `PROC_REF` one-liners + link to `docs/ARCHITECTURE.md` (which gained the indirect-invocation section), `EXTRA_RESERVE` documented, calibrated freshness wording. |
| M14 | ✅ fixed | CLI `overrides` exits 2 with "not found" for a missing base (exit 1 + "no overrides" kept for an empty family); MCP `oracle_overrides` returns `{"error": "not found: …"}`. Tests for both. |
| M15 | ✅ fixed | `collect_calls` is now just the walk; indirect-macro handling extracted to module-level `_indirect` + `_add_call` + `_record_signal` + `_args_of`. |
| M16 | ✅ fixed | `dm_expand_identifiers` + `_UNDERSCORE_IDENT_RE` deleted along with its test; unused `Path` import removed. |
| M17 | ✅ fixed | single `store.PARENT_CALLS = {"..", "."}` shared by resolver, `query.overrides` and `context._parent_edge`. Test: `.()` override counts as `calls_parent`. |
| M18 | ✅ fixed | added `idx_signals_file`, `idx_narrowings_file`, partial `idx_calls_synthetic … WHERE synthetic = 1`; `stats()` now reports `signals`, `narrowings`, `calls_synthetic`. Test included. |
| M19 | ✅ fixed | `oracle_ci` mirrors the CLI `if depth:` guard for both `expand` and `removed_impact`. Test: depth 0 answers JSON error/shape, no traceback. |
| M20 | ✅ fixed | `..()`/`.()` walks `chain[1:]` to the nearest ancestor that actually defines the proc. Test: grandparent-defined proc resolves `inherited`. Benchmark effect: `inherited` 26,946 → 33,136, `unresolved` 13,682 → 7,492 on SurfShack13. |

Nits: N1, N3, N5, N7, N9, N10, N11 (verb overrides), N14, N15, N16 fixed; N4 test hygiene cleaned ("Phase 1" jargon, mid-function imports, no-op `insert_narrowings`, disjunctive asserts, `Optional` → `| None` where Typer allows); N2, N6, N8, N11 (200k family cap), N12, N13, N17 (list options keep `Optional` — Typer rejects `list[str] | None`), N18 recorded as accepted trade-offs (documented in README/ARCHITECTURE where relevant).

### Re-benchmark on SurfShack13 (post-fix, `index --force` + `embed` + `eval --compare`)

- Index: 6,954 files, 292,937 symbols, 304,650 calls in ~58 s (`--force`).
- Resolutions after the builtin follow-up fix: builtin=76,734 (matched case-insensitively, DM-style), macro=60,031, receiver=35,415, inherited=33,136, global=31,976, exact=20,851, ambiguous=12,492, virtual=9,379, signal=7,824, unresolved=6,247, type=5,477, callback=2,928, unique=1,454, file-local=690, declared=16.
- vs pre-fix v6: macro 60,031 (unchanged), ambiguous 12,492 (unchanged), signal 7,824 / callback 2,928 (unchanged); `unresolved` dropped 13,682 → 7,492 via M20 (ancestor parent-call walking) → 6,247 after the builtin fix (case-insensitive builtin matching + missing DM builtins added: `CRASH`, `ismovable`, `english_list`, `get_turf`, …). vs v5 baseline macro 71,245 → 60,031 and ambiguous 13,747 → 12,492 still hold.
- **Unresolved+ambiguous share of all call edges: 26,174/304,650 = 8.59% (pre-fix) → 18,739/304,650 = 6.15% (now).** The remainder is deliberate: `ambiguous` stays an honest first-class outcome, and most remaining `unresolved` are parent calls in global procs (no parent exists) or receiver calls on untyped vars.
- Retrieval eval (`evals/ss13.json`, k=5): lexical **recall@5 94% · MRR 0.941 · top-1 94%**, semantic **recall@5 94% · MRR 0.941 · top-1 94%** — identical across all runs; no regression from any fix.
