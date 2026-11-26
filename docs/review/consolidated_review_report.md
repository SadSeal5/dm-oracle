# Consolidated Review Report

**Target:** `docs/ARCHITECTURE.md` — 453 lines, sections 1–12
**Mode:** Consolidated full-flow review, all rubrics, no intermediate approval gates
**Stages executed:** 5 (Initial Zoom Out), 6 (Comprehension), 7 (Critic), 8 (Intermediate Zoom Out)
**Stage 9 (Implementation Readiness):** skipped — the document contains no `## Detailed Implementation Plan` section or synonym, so `FeatureRange = 1..453` and `DetailedRange = N/A`.

## Verdict

The document is a technically strong, unusually honest design record. Its numbers usually trace to measurements, its known-gaps section names real limitations, and its mechanism-level reasoning is sound. It is **not** an architecture document, and it fails the Feature Specification Standard's mandatory requirements: there is no problem statement, no goals/non-goals, no success criteria, no systematic alternatives analysis, and no risk register.

Stage 8 found the deeper pattern. The document is not primarily too detailed; **it records the wrong invariants**. It assumes a path identifies one symbol, a span identifies one declaration, and a database file identifies one consistent index. The first two are false for procs and types, and the third is false during the index's post-commit window. Several of the most severe findings are consequences of those three assumptions rather than independent defects.

## Review Coverage

| Stage | Reviewer(s) | Standard | Report | Status |
| --- | --- | --- | --- | --- |
| 5 | `egm-zoom-out`, `egm-inventive-catalyst` | `zoom-out-standard` | `zoom_out_report.md` | completed |
| 6 | `egm-comprehension` | persona only | `comprehension_report.md` | completed |
| 7 | `egm-design`, `egm-structural`, `egm-style` | `feature-spec-standard` | `critic_report.md` | completed |
| 8 | `egm-zoom-out` | `zoom-out-standard` | `intermediate_zoom_out_report.md` | completed |

Stage 6 could paraphrase all twelve sections, so no section was reported as a comprehension Blocker. Its findings concern what the paraphrase had to *invent* to hold together.

**Priority summary:** 4 Blockers · 23 Majors · 12 Nits.

---

## 🔴 Blockers

### B1. No purpose, users, scope, or success criteria — the context prerequisite fails
**Sources:** Stage 5 Blocker 1; Stage 7 Blocker 2; Stage 6 finding 1.
**Scope:** lines 1–5, 430–453.

The document opens with tree-sitter node types after one sentence about "the parts of DreamMaker that made the design non-obvious." It never states the product objective, the users (CLI, CI, MCP agent), what is in or out of scope, how data flows from source files to retrieval and context bundles, or what "done" means. "Known gaps" is a list of limitations, not intentional non-goals, so the boundary between a bug and a deliberate exclusion is undefined for every item in it. Success is represented only by a 17-question retrieval score; there are no targets for index time, query latency, impact precision/recall, port accuracy, test-suggestion quality, or database size.

**Remedy (corrected by Stage 8):** Add a short purpose/scope/trust-boundary section and **link** the README rather than restating its overview. Stage 8 showed the Stage 5 remedy ("add a one-page overview including users and component flow") contradicts the separate finding that the two documents already duplicate each other; README carries that material at lines 1–10, 67–106, 375–393, 395–423, and 426–467. The genuinely missing items are the stated invariants and the trust boundary.

### B2. No systematic alternatives analysis — the mandatory Alternatives Rule fails
**Sources:** Stage 7 Blocker 1; structural Blocker 3.
**Scope:** 200–207, 214–228, 286–292; whole document.

Two alternatives are rejected in passing: a merged multi-fork database and an ANN index. There is no alternatives analysis for the parser (tree-sitter-dm vs. SpacemanDMM's own tooling, the DM compiler, or a custom parser), the storage engine (SQLite vs. DuckDB/Postgres/embedded graph store), the MCP transport, the context packer, path-based diff, or line-based CI mapping. The ANN rejection has no measured alternative, no threshold at which the decision reverses, and no growth plan. The merged-database rejection ignores one-database-with-a-repo-column or `ATTACH`.

**Remedy:** Add a decision record per major choice with options, criteria, measured evidence, and a reversal trigger. Minimum coverage: parser, storage, multi-fork isolation, embeddings/ANN, retrieval fusion, diff strategy, CI mapping.

### B3. No risk register, and no security or scalability analysis
**Sources:** Stage 7 Blocker 3; structural Blocker 4.
**Scope:** 430–453.

§12 is a flat list of ten limitations; only two carry a mitigation, and both are buried inside other items' prose. It omits the highest-risk items found in this review: lossy type dedupe, duplicate proc identity, virtual-dispatch impact gaps, silent CI truncation, parse failures, WAL cache invalidation, index-read inconsistency, and MCP resource/security limits. Security implications are absent. Scalability limits appear as implementation trivia inside §§5 and 9 rather than as risks with bounds.

**Remedy:** Convert §12 into a risk register — failure mode, blast radius, current mitigation, residual risk, and the test or benchmark that proves the mitigation.

### B4. Virtual dispatch is stored only as a static base, so impact analysis under-reports overrides
**Source:** Stage 7 Blocker 4.
**Scope:** 157–166, 337–390; `oracle/resolve.py:282-297`, `oracle/query.py:343-359`, `oracle/ci.py:516-579`.

A virtual call stores one `callee_path`, the deepest common ancestor that defines the proc. `impact` and CI expansion both query `callee_path = ?`, so changing a specific override does not traverse call sites that resolved to the base. The document asserts the static base is "what an impact analysis wants" without evidence. For the headline feature — "what breaks if I change this?" — this is a systematic false-negative source.

**Remedy:** Store the candidate override set (or materialize edges to each override with a `virtual` marker), expand both base and overrides, expose the approximation in reports, and measure false negatives on a real fork. If the approximation is deliberate, state it as a non-goal and qualify the claims.

---

## 🟡 Major

### M1. Wrong altitude — algorithms, not an architecture
**Sources:** Stage 5 Major 2; Stage 7 Major 4; Stage 6 finding 1. **Corrected by Stage 8.**
**Scope:** §1 (6–92), §3 (107–125), §5 (183–229), §6 (241–242), §7 (251–278), §9 (325–335), §10 (341–373), §11 (392–428).

Most of the document is node tables, a SQL window function, scoring coefficients, a characters-per-token constant, FTS rowid mechanics, BFS chunk sizes, a hardcoded 200,000 cap, and a test inventory. There is no component diagram, interface contract, data-ownership model, end-to-end indexing sequence, transaction boundary, error taxonomy, configuration model, deployment/packaging description, or observability plan. The storage section gives no schema DDL, field semantics, constraints, or index strategy. The testing section is a category list, not a verification plan.

**Remedy (narrowed by Stage 8):** The document's own charter — "the parts of DreamMaker that made the design non-obvious, and the algorithms that follow from them" — licenses §1's grammar notes. Do **not** exile them to a new `docs/parser-notes.md`; that would gut the one section the document promises. The genuinely wrong-altitude material is the numeric ranking table in §5, the diff mechanics in §10 that restate code, and the test inventory in §11. Add a component/interface/data-flow section and move or derive only the volatile parts.

### M2. The data model is never defined and the schema is half-described
**Source:** Stage 6 finding 2.
**Scope:** 202–203, 232–238, 263–277, 347–350, 367–373.

"Symbol" is the unit everything operates on (one vector per symbol, dedupe by symbol, report symbols, expand symbols), yet a symbol is never defined and its kinds are never enumerated. The scoring table depends on `kind == proc` / `kind == type`, while resolution outcomes include `#define` and `builtin`, so it is unclear whether defines, builtins, global procs and vars are symbol rows, and whether vars are embedded. `owner`, `member`, and `seed` are used as primitives without definition. §7 documents versioning, FTS, and embeddings but never the `symbols`, `calls`, or `files` tables or their columns, so §10's `calls.callee_path` and §12's `stale_files` arrive with no referent.

**Remedy:** One data-model section (or the DDL) defining the entity, its kinds, identity, and ownership. Without it §§3, 5, 7 and 10 do not connect.

### M3. Type identity is lossy, and the dedupe survivor can be an implied ancestor
**Sources:** Stage 5 Major 5; Stage 7 Major 8; **Stage 8 finding 1 (escalation)**.
**Scope:** 107–125, 294–300, 451–453; `oracle/parser.py:391-417, 406-409, 680-690`, `oracle/indexer.py:107-136, 186-213`.

§3 says dedupe "keeps the largest declaration per path" as if that preserves the authored declaration. It does not. The parser gives an implied ancestor the span of the *entire* nested declaration: for `/obj/item` inside `/obj/item/weapon/sword`, `end_byte` is the end of the whole `item` subtree, while `_type_body_text` captures only that node's direct `var` children. Because `_dedupe` orders by span length descending, an implied ancestor with a huge span can beat the real `/obj/item` block. Consequences:

- The survivor's `body_hash` can be the SHA-1 of an empty string.
- `show` returns the whole nested subtree.
- `diff` reports two different forks as unchanged.
- A var default changed in a non-winning declaration is invisible to `ci` and `diff`; the claim that a changed default shows up as a changed type is true only for the winning declaration.
- If the winning file is deleted, unchanged files are skipped and a discarded declaration is never re-promoted; the type can vanish while other files still declare it.

**Remedy (corrected by Stage 8):** Keep N declaration rows as first-class rows and derive a canonical view — but the selection rule must be "authored / direct-member richness," **not** "largest span," or it repeats the mistake. Map hunks against declaration spans. Compute the comparable type hash over the union of var defaults sorted by `(name, value)` so a change anywhere changes the type. Re-materialize on deletion. Add tests for implied-vs-authored spans and for deleting the largest declaration.

### M4. Canonical paths are not unique identities for procs
**Sources:** Stage 5 Major 5; Stage 7 Major 9.
**Scope:** 93–105, 107–124; `oracle/query.py:279-292, 405-416`, `oracle/multi.py:80-107, 222-249`.

Only type rows are deduped. Multiple proc declarations at the same canonical path are all retained: `get_symbol` returns every row, `multi.load_records` uses `setdefault` by id, `port._record_for` uses `ORDER BY id LIMIT 1`, and `impact` uses `hits[0]`. The "canonical path" has no authoritative declaration, so `show`, `diff`, `port`, and `impact` can operate on different definitions and results depend on insertion and file-discovery order.

**Remedy:** State an explicit identity policy — definition set vs. canonical definition and how the canonical one is chosen — or add a `canonical` flag. Expose all declarations and select the effective symbol deterministically, or report ambiguity.

### M5. CI hunk-to-symbol mapping over-selects ancestors, under-selects inherited var readers, and loses type-level calls
**Sources:** Stage 7 Major 10; **Stage 8 finding 2**.
**Scope:** 337–379; `oracle/parser.py:406-409, 817-862`, `oracle/ci.py:308-338, 508-537, 516-579`.

`changed_symbols` selects every symbol whose span intersects a hunk. Because a type's span covers its member procs, a hunk inside a proc also selects the type; `expand` then seeds **all** direct member procs for a changed type (up to 200) and walks their callers. The document justifies type seeding only by the case where a *var default* changed, but the implementation cannot distinguish a var hunk from a proc hunk — both are inside the type span. Consequences:

- Over-approximation: edits to unrelated members of the same type can make `--fail-on-affected` red, followed by a silent 200-member truncation.
- Under-selection: `_member_procs` selects only `parent = type_path`, so a var default on `/obj/item` does not seed procs on `/obj/item/weapon` that read it, despite the document saying the default is read by "everything defined on that type."
- Lost edges: calls in type-level var initializers have no enclosing proc, so `caller_symbol_id` is NULL and they never appear in expansion.

**Remedy:** Map a hunk to the tightest enclosing symbol; seed a type only when the hunk intersects one of its direct `var`/`assignment` spans; add descendant var-read expansion; attribute type-body calls to the type. This also makes the document's step-4 rationale true.

### M6. CI and port correctness is silently bounded by undocumented caps, and the gate can pass on an incomplete report
**Sources:** Stage 5 Major 4; Stage 7 Major 11; Stage 8 confirmations.
**Scope:** 327–390; `oracle/ci.py:361, 381, 415, 508, 602-669`, `oracle/cli.py:540, 597-610, 688-690, 758-759`, `oracle/multi.py:266, 287`.

Only the 200,000 family cap is documented. The implementation also caps removed symbols at 200, callers at 20 per removed symbol after scanning 2,000 rows, member procs at 200 per type, affected symbols at 300 by CLI default, port call sites at 50 after 4,000 rows, and test suggestions at 10. None is exposed as a `truncated` flag. A stale index produces only a warning. `--fail-on-affected` checks only the downstream `affected` set, so it exits 0 when only changed or removed symbols exist.

**Remedy:** Document every cap and expose truncation/limit-hit metadata. Make a stale index fatal under the gate. Define whether the gate covers changed, removed, and downstream symbols. A three-valued outcome (clear / affected / indeterminate) is the honest shape.

### M7. The gate's completeness checks are vacuous in `--diff` and `--depth 0` modes
**Source:** **Stage 8 finding 4 (new).**
**Scope:** 381–390, 441–448; `oracle/cli.py:556-610, 688-690, 758-759`, `oracle/ci.py:271-305`.

`--diff` accepts an arbitrary patch or stdin, but `stale_files` reads the working tree and compares it to the index. If the working tree and index agree, the check stays silent even when the patch describes a different revision; hunk line numbers are then mapped onto unrelated symbols. Separately, `--depth 0` constructs an empty affected set by definition, so a removal-only run with the gate exits 0.

Notably, the Stage 5 remedy (exit 2 for indeterminate) would also not fire here, because `stale_files` is clean and the affected set is empty. This makes M7 a prerequisite for trusting any completeness protocol.

**Remedy:** Enforce one invariant at the boundary — "the input's new side is the indexed side" — for normal, staged, patch, and stdin modes.

### M8. Parse failures are persisted as successful empty files
**Sources:** Stage 7 Major 12; **Stage 8 finding 5 (confirmed escalation)**.
**Scope:** 392–428; `oracle/indexer.py:195-204, 229-243`.

When `parse_file` returns an error, the indexer still inserts the file, writes an empty symbol set, stores the new SHA-1, and counts it as indexed. The next incremental run sees the matching SHA-1 and skips the file permanently. Search, impact, and `ci` then see a file with no symbols and can report "nothing affected." This converts an input-integrity failure into a permanent blind spot.

**Remedy:** A file with no parsed symbols is either genuinely empty (allowed) or failed (quarantined/retried, and the gate is indeterminate). Never replace a good index entry with an empty one; fail closed in strict/CI mode; nonzero exit above a configurable error threshold.

### M9. The index has a committed intermediate state that readers can see
**Sources:** **Stage 8 finding 3 (new)**; escalates Stage 5 Nit 12 and Stage 7 Major 18.
**Scope:** 251–277, 281–284; `oracle/indexer.py:171-222, 213-222, 344-345`, `oracle/store.py:364-372`.

File writes commit at the end of the `store.transaction` block. Dedupe and call resolution run afterward and commit later. A WAL reader in that window sees the post-file, pre-dedupe, pre-resolution state: duplicate type rows and call edges with null targets. `stale_files` compares file SHA-1s and stays clean, so `ci` can map a diff onto a half-built graph and report a false green. A crash in that window leaves the index there until the next `index` run.

The document's claim that an overlapping `ci` "waits for the writer" is the wrong model: WAL readers do not wait; they read the last committed snapshot.

**Remedy:** One `meta.index_state` / `generation` written inside the data transaction, or one transaction covering writes, dedupe, and resolution. State the consistency readers actually get.

### M10. Embedding cache invalidation and partial-embed semantics are unsound
**Sources:** Stage 5 Nit 13; Stage 7 Major 7.
**Scope:** 273–277; `oracle/embed.py:154-203, 168-203`.

The matrix cache is keyed by database path, main-file mtime, and model name. Under WAL, writes go to `oracle.db-wal`; the main file's mtime is not reliably updated until a checkpoint, so a long-lived MCP server can serve stale vectors after another process re-embeds. SQLite reuses rowids after the highest symbol is deleted, so a stale matrix can map a vector to a *different* symbol rather than to none. The cache has no eviction or size bound. Separately, `embed --limit` can leave old-model vectors in place for unembedded symbols while `meta.embedding_model` points at the new model, so semantic search silently omits symbols.

**Remedy:** A transactional `embeddings_generation` counter in `meta`, included in the cache key; a bounded/evicting cache; defined partial-embed semantics (clear, per-symbol model tracking, or reject). Test cross-process invalidation with the server running.

### M11. The preprocessor model is incomplete (`#define`, `#undef`, directive order, `#if` scope)
**Sources:** Stage 5 Nit 14; Stage 7 Major 13; Stage 6 findings 4 and 12.
**Scope:** 55–67, 130–141, 430–434; `oracle/parser.py:643-677`, `oracle/resolve.py:122-124, 235-251`.

The text scan collects every `#define` but stores only `(name, value, line)`. There is no `#undef`, no directive order, no redefinition semantics, and no active-conditional tracking; all `#if` branches are indexed. The index therefore models the union of mutually exclusive configurations: duplicate symbols in exclusive branches produce `ambiguous` resolutions and impact sets that include code absent from the configuration being tested. The resolver also checks the caller chain and global proc before `defines`, so a function-like macro can be shadowed by a proc even though preprocessing expands it first.

The document also states that a commented-out define is not indexed but describes only block-comment blanking; line comments are unmentioned.

**Remedy:** Store ordered directives with `#undef` and active scope; tag each symbol with its enclosing conditional guard and allow a configuration filter; define macro-vs-proc precedence explicitly. The guard tag is advisory — preprocessor evaluation is undecidable in general — but "we cannot decide, here is the guard" is strictly better than "all branches are real." If the current behavior is accepted, quantify the misclassification rate.

### M12. Rename detection is unsound for both procs and types
**Sources:** Stage 5 Major 9; Stage 7 Major 14; Stage 8 confirmation.
**Scope:** 302–314; `oracle/multi.py:122-170`, `oracle/parser.py:680-690`.

Rename pairing keys on `(kind, body_hash)` plus uniqueness of the pair. For procs, `body_hash` is raw text, so any reformat, comment edit, or line-ending change breaks the pairing; the "rename with edits" gap is a direct consequence, not an unrelated limitation. The document's "whitespace-level edits count as changes; that is intentional" presents a limitation as a design goal.

For types, `body_hash` covers only direct var declarations, so two unique type paths with identical var bodies but entirely different member procs can be reported as a rename, and `port` will follow the wrong target instead of reporting the symbol as missing. Stage 8 adds that for an implied survivor the hash may be empty, so a normalized hash alone is insufficient — the type body must first come from the right declaration (M3).

**Remedy:** Compute `body_hash` (raw, drives "changed") and `body_norm_hash` (comments stripped, whitespace collapsed, literals and identifiers preserved); pair on the normalized key and report "renamed and edited" when raw hashes differ. Restrict type rename detection to a member-proc signature multiset plus owner/path similarity, or report types as missing. Add negative tests for same-vars/different-procs.

### M13. Retrieval and vector evidence is too small, partly lexical, and not reproducible
**Sources:** Stage 5 Major 4 (vector layer); Stage 7 Major 15; Stage 6 finding 7; **Stage 8 finding 7**.
**Scope:** 200–228, 413–414, 427–428, 435–436; `oracle/eval.py:98-122`, `evals/ss13.json`.

- The gold set is 17 questions on one fork. The gate and fusion weights are evaluated on the same set used to choose them; there is no held-out set, confidence interval, per-mode breakdown, or multi-fork validation.
- Six of the seventeen questions are `mode: "symbol"`, and `run_eval` routes them through `query.find` even when `semantic=True`. 35% of the reported semantic score is lexical by construction.
- The "pure semantic 0.668 / 53%" baseline has no code path in the shipped harness: `run_eval` only calls `hybrid_semantic_search`, the gated path. `semantic_hits` is not exposed by `eval` or the CLI.
- `recall_at_k` is a hit rate (any expected path in the top k), not recall.
- One question moves top-1 by 5.9 percentage points, so "parity" at 16/17 is not statistically meaningful.
- The gate keeps parity partly by returning the lexical list whenever lexical is confident, which also blocks reranking in exactly the case semantic search is meant to fix.
- The corpora behind the numbers are unnamed and do not reconcile: 6,857 defines in the text vs. 20,539 in the README for the 7,586-file fork.
- "Queries such as" generalizes from one example (`"how does the engine handle being hit by a projectile"`), which is not in the gold set.
- Metric labels drift: 94% is both recall@5 and top-1.

Stage 8 also corrects Stage 5's framing: the layer is isolated in `embed.py`, optional at install time, lazy-loaded, and off by default. "Speculative subsystem" overstates its architectural footprint. The real defect is unverifiable evidence plus the cache/partial-embed edges (M10).

**Remedy:** Delete the unsupported numbers and label the layer experimental. Then, in order: add a pure-vector eval mode (a few lines), split dev/test, report bootstrap confidence intervals, test on multiple forks with a held-out NL-only set, and name each corpus and the gold-set file. Removal of the layer remains a valid option but is not the only simple one.

### M14. Performance and capacity claims are unbacked, and the memory figure is understated
**Sources:** Stage 5 Nit 5; Stage 7 Major 6; Stage 7 Major 7; Stage 6 finding 17; Stage 7 Nit.
**Scope:** 200–207, 244–247, 327–335; `oracle/embed.py:168-203`.

"~110 MB and ~10 ms per query" has no hardware, dataset snapshot, warm/cold distinction, percentile, or peak-RSS measurement. The matrix alone is about 104 MiB at 106k × 256 float32; `_load_matrix` fetches all rows, joins every blob into a buffer, copies into a new matrix, and keeps it in an unbounded per-process cache. Each semantic query also constructs a new `Embedder` and may reload the static model, so 10 ms likely covers only the matrix multiply. The 200,000-node family walk has no time or memory budget. There is no 2×/5× scale envelope, multi-fork memory analysis, or disk-growth estimate.

"Beats maintaining an ANN index" is an architectural judgment, not a measurement.

**Remedy:** Add a reproducible benchmark appendix (hardware, dataset SHA, warm/cold p50/p95/p99, peak RSS, DB size), define the scale envelope and degradation behavior, and scope the ANN claim to the measured size with a stated reversal threshold.

### M15. MCP has no trust boundary, no interface, and no resource limits
**Sources:** Stage 7 Major 17; **Stage 8 finding 6**; Stage 6 finding 10.
**Scope:** 279–285; `oracle/mcp_server.py:94-182`, `oracle/context.py:97-157`, `oracle/query.py:114-133`, `oracle/embed.py:206-225`, `oracle/cli.py:229-248`.

- **Interface:** MCP is never expanded or linked, `MCPServer` is asserted without context, and the registered tools are never listed — only `oracle_context` is named, in passing. What tools exist, what each takes and returns, whether any mutate the database, and how errors surface are all undocumented.
- **Trust boundary:** `mcp` accepts `--transport sse` and `--transport streamable-http`, but no default binding, authentication, origin control, or read-only access is stated. The README's "Nothing leaves the machine" is true for stdio, not necessarily for a network transport. Repository content returned to an LLM is untrusted and can carry prompt injection; this is never stated.
- **Resources:** tools accept caller-controlled `limit`, `budget`, `seeds`, `depth`, and query text without server-side upper bounds. `semantic_scores` accepts an arbitrary limit, FTS syntax is passed through, and no response-size or symbol-count cap exists.

"Safe to run alongside an indexing process" addresses SQLite locking, not resources or security.

**Remedy:** Clamp every input; cap response bytes and symbol counts; default to stdio/localhost; require auth for network transports; use a read-only connection; add rate limits; document the trust boundary for untrusted repository content. Document the tool surface.

### M16. The context token budget is optimistic and can be exceeded
**Sources:** Stage 5 Major 8; Stage 7 Major 19; Stage 6 finding 8; Stage 8 confirmation.
**Scope:** 230–249; `oracle/context.py:13-15, 70-94, 89-91, 112-119`.

`estimate_tokens` divides characters by 3.6 and calls this "conservative for dense code." Dense code commonly tokenizes at *fewer* than 3.6 characters per token, so this undercounts and can overflow the caller's context window. `_add` also always includes the first block even when it alone exceeds the budget (the drop is guarded by `and bundle.blocks`). The reported token count excludes Markdown scaffolding, headings, index entries, signatures, and fences.

The bundle functions are also introduced by name only: no module, no return type, no statement of how the budget is set, no number for the caller cap, and no gloss for "count drops."

**Remedy:** Measure chars/token on representative source files with the target tokenizer; use a conservative ratio; count rendered overhead; enforce a hard cap; drop or truncate the first block when it cannot fit.

### M17. Duplicated graph helpers, with the cap applied before the family filter
**Sources:** Stage 5 Major 6; **Stage 8 finding 8 (new)**; Stage 8 Nit 1.
**Scope:** 327–335, 354–358, 367–373; `oracle/query.py:405-445, 85-111`, `oracle/ci.py:348-353, 356-409, 516-579`, `oracle/multi.py:252-258, 261-313`.

`query.impact` and `ci.expand` duplicate reverse traversal; neither section says why there are two. Stage 8 found more: `ci._callers_by_name` and `multi._call_sites` are near-identical, as are `ci._owner_of` / `multi._owner` and the two LIKE-escaping helpers.

More seriously, both name-matching helpers apply `LIMIT 2000` / `LIMIT 4000` in SQL **before** the family filter, so a common name like `process` can fill the candidate window with other families and drop real family callers even when fewer than 20/50 remain. The document presents the family restriction as what makes name matching honest; the limit placement undermines that claim.

`type_family`'s 200,000 cap is a constant standing in for a bounded query: the whole `inherits` table is loaded to build the descendant set, which is then used only to filter candidates. A join or recursive CTE would filter without materializing the set.

**Remedy (corrected by Stage 8):** Do **not** generalize one function with options for roots, test prefix, depth, limit, and chunking — that produces a god-function with two output shapes. Extract the shared primitive (the batched reverse-edge query by path set) and the shared `call_sites_by_name` / `owner_of` helpers, apply the family filter in SQL, and keep the two policies thin.

### M18. The parser dependency is unpinned and the build-vs-buy decision is unrecorded
**Sources:** Stage 5 Major 3; **corrected by Stage 8**.
**Scope:** §1, especially 27–35, 37–47, 55–67; `pyproject.toml:6-8`.

The document treats tree-sitter-dm's flattening, prefix forms, lost `#define`s, nested defines, and `ERROR` nodes as fixed facts, then compensates with a hand-written line scanner and an `ERROR`-descent walk. That is compensation for a dependency, not a stated design decision. `tree-sitter-dm>=0.26` has no upper bound, so a grammar update can silently change node shapes and break the indexer.

**Remedy (narrowed by Stage 8):** Pinning the grammar and adding conformance tests for the documented node shapes is the actionable part. Evaluating SpacemanDMM's `dreammaker` crate implies a Rust sidecar and a second parser — the opposite of simplicity for a Python CLI. Record the crate rejection in one sentence and lead with the pin plus conformance tests.

### M19. Resolution and ranking are not reproducible from the text
**Sources:** Stage 6 findings 5 and 6.
**Scope:** 126–142, 183–198, 214–220.

- The resolution ladder never shows `unresolved`, yet §10 and §11 treat it as a first-class outcome. The reader cannot tell whether it is the implicit fall-through. `file-local / unique` is cryptic (file-local to which file? unique among which candidate set?). The inputs list names `callee_raw`, `caller_path`, and `file_id` without saying where each comes from or why `file_id` matters. `".." / "."? → same proc on parent type` lumps two different DM constructs together.
- In the scoring block, `m` in `-25·m²` is never defined, `-20…` gives a range with no formula, and the FTS "rank bonus" has no expression at all. None of the weights is tied to a derivation, experiment, or change point. The fusion constants are bare: 60 is conventional RRF `k`, but the 2:1 weighting has no stated basis.

**Remedy:** Complete the ladder, define every symbol and input, and either replace the coefficients with invariants ("exact name wins, proc and type outrank vars, path matches dominate FTS") or cite the implementing function beside each table.

### M20. Testing strategy is a coverage inventory, and test suggestions are unmeasured
**Sources:** Stage 6 finding 11; Stage 7 Major 16.
**Scope:** 374–379, 392–428; `oracle/ci.py:602-669`.

§11 enumerates what is asserted but not how: no test runner, command, fixture location, temporary-repo helper, CI definition, pass/coverage criteria, or mapping from bullets to test modules. `Typer`, `Embedder.encode`, and `server.call_tool` appear without identification. A new contributor cannot run or extend the suite, and cannot tell how the eval harness relates to the unit suite.

Suggestions come from exact call edges plus a **global** FTS search whose top 30 hits are then filtered to the test prefix. If no test is in that global top 30, the relevant test is missed. The final list is capped at 10 with no precision/recall evaluation.

**Remedy:** Document the runner, fixtures, and CI gate; map test bullets to modules. Restrict the FTS query to the test prefix, rank by call-edge evidence, evaluate recall@k on historical changes, and state that suggestions are heuristic.

### M21. Domain vocabulary is undefined and "fork" is overloaded
**Source:** Stage 6 finding 12.
**Scope:** 3, 8, 61, 91, 202–207, 222, 281, 344, 436.

DreamMaker, BYOND, SS13, `.dm`, SpacemanDMM, model2vec, `potion-base-8M`, ANN, MRR, and MCP are all used as if known, with no definition or link. "DreamMaker" appears in the opening sentence in a way that implies it is the system being architected, when it is BYOND's language/IDE. "Fork" means both a downstream copy of an SS13 codebase (61, 91) and one of the two indexes compared by `multi.py` (286–292), without disambiguation.

**Remedy:** A short glossary plus first-use expansions, or link the README section that defines them. Disambiguate "fork" as "codebase fork" vs. "index pair."

### M22. Documented behaviors drift from the implementation, including a self-contradiction in §1
**Sources:** Stage 5 Major 8; Stage 7 Nit 20; Stage 6 finding 3; Stage 8 confirmations.
**Scope:** 29–47, 152, 172, 183–198, 241–242; `oracle/query.py:227-233, 246-272`, `oracle/resolve.py:300-317`, `oracle/indexer.py:28`, `oracle/context.py:14`.

- **§1.1 vs §1.2 contradiction (Major):** lines 34–35 say `/obj/item` produces two real declarations (`type_definition(obj)` and `subtype_definition(item)`, "both are real"); lines 45–47 say the outermost `type_definition` of a nested path "only carries the root segment" and "is skipped during indexing." These cannot both hold for the same node. The actual rule is only inferable by cross-reading both subsections. "Nested path" is never defined.
- The scoring table says `-20` for `kind == type` and an FTS bonus starting at `-20`; the code gives type `0`, an FTS bonus up to `-40`, `+20` for vars and verbs, and an additional `+20` for verbs. There is no else branch and no exact-match suppression.
- The text says `find(query)` is always a candidate source; the code runs it only when the query contains `/` or has no spaces.
- The FTS bonus is described as suppressed only on a path-token match; the code also suppresses it on an exact-name match.
- The 40,000-character FTS body truncation is unmentioned, so "FTS over body" is not full-body.
- §4 says type-level var types come from `var_type`; `resolve._declared_type` re-parses the stored signature with a regex. The parser already extracts declared types for locals, so storing the declared type on the `var` row would remove the regex.

**Remedy:** Cite the implementing module and function beside each algorithm, or generate the tables from code. For §1, state one rule that covers both cases. Fix the "conservative" wording.

### M23. Structure and single-source-of-truth problems
**Sources:** Stage 5 Major 7; structural Major 5, Major 6, Nit 9; style Major 4; **Stage 8 Nit corrections**.
**Scope:** whole document; README 13–29, 352–371, 375–423, 426–467.

- **Section order (Major):** the standard's sequence is Problem → Goals/Non-Goals → Architecture → Alternatives → Risks. The actual order is Architecture (1–8) → Alternatives (embedded at 9) → Change impact (10) → Testing (11) → Risks (12). Testing asserts confidence before risks declare the blind spots.
- **Duplicated risk statements (Major):** the "proc removed from a surviving file / `--unified=0`" limitation appears as a step-3 sub-paragraph, again in "Known blind spots," and again as two §12 bullets. "Call sites of a deleted symbol at depth 1" appears twice. Because §12 is a list and the earlier statements are prose, a reader cannot tell whether these are one risk or three, and edits silently desync.
- **No links (Major for recoverability):** zero links in 453 lines. `tree-sitter-dm`, `potion-base-8M`, and four source modules are named with no path or anchor. Neither document links the other, so the missing context cannot be recovered by following a reference. No table of contents exists for a 12-section document.
- **README/ARCHITECTURE duplication (downgraded by Stage 8):** a README and a design record will legitimately overlap on resolution order and limitations. The actionable defect is **drift** (the scoring table is already wrong) and the absence of links, not duplication per se. Narrow the remedy to "link the documents and delete the duplicated volatile tables"; do not move the data model and limitations wholesale.

**Remedy:** Reorder or add front matter that supplies the missing sections; keep one canonical statement of each `ci` limitation next to `--base-rev`; add links and a TOC; delete duplicated volatile tables and link the owner.

---

## 🟢 Nits

1. **Code fences lack language tags** — 97–102, 130–142, 185–194. Four of five fences have no info string; only the SQL block at 113 is tagged. Use `text`, `pseudo`, or `diagram`. *(structural)*
2. **Code spans depend on a trailing space that CommonMark strips** — 344–346. `` `--- ` `` and `` `+++ ` `` render without the space the text depends on. Express as `` `---` + space ``. *(structural)*
3. **Hand-maintained numeric headings** — H2 headings at 6, 93, 107, 125, 168, 230, 251, 279, 286, 337, 392, 430. Insertion forces a full renumber. Remove or generate them. *(structural)*
4. **No document metadata** — no status, version, owning component, or last-validated date, so staleness against the code cannot be checked. *(structural)*
5. **Missing units and coined terms** — `busy_timeout = 5000` omits "ms" (259); "FTS5 is external-content-free" is a coined term for contentless or non-external-content; `m` in `-25·m²` is undefined (188); "count drops" does not say what is counted (239); "test prefix" appears before `/datum/unit_test/` is named (373). *(style, comprehension)*
6. **Absolute quantifiers and subjective adjectives** — "every declaration in the repository" (47), "Everything is normalized" (95), "the signature is useless as a key" (305), "bogus" (47, 91), "the interesting one" (327), "a readable `ValueError`" (409), "permissive" (8), "the main source of receiver types" (73). Calibrate or drop. *(style)*
7. **First/second-person drift** — 162, 297–298, 316. The document is otherwise impersonal. *(style)*
8. **Library changelog note in a design document** — 281–282, "mcp 2.x; `FastMCP` was renamed." No reader decision depends on it; the floor belongs in `pyproject.toml`. Drop. *(style)*
9. **`port` scope caveat filed under the wrong heading** — 440, "`port` copies nothing; it reports." This is the most load-bearing expectation-setter for `port`; move it to the `port` paragraph in §9. *(style)*
10. **"Largest declaration wins" has no stated rationale** — 109–120. Why the largest (most members? superset?), and which direction does the `id` tiebreak run? The paragraph then calls the inheritance dedupe "deduped per file," which invites confusion with the per-path dedupe. *(comprehension)*
11. **The builtin-var table is not enumerated** — 153. `client`, `loc`, `contents`, … — where the list lives, what each maps to, and whether it is extensible are unstated, yet this branch makes member-call resolution possible. *(comprehension)*
12. **The family-walk bound sentence is self-cancelling** — 332–335. "Its only bound is memory; the cap is 200,000" names a bound and then a cap, without saying what happens at the cap. *(comprehension)*

---

## Cross-Cutting Themes

1. **Identity is the root abstraction defect.** A path is treated as a symbol, a span as a declaration, and a database file as a consistent index. M3, M4, M5, M7, M9, and M12 are all instances. Fixing identity at the model level is cheaper than fixing its six symptoms.
2. **Every silent limit becomes a false green.** Caps, truncation, unresolved calls, stale indexes, parse failures, and the post-commit window all fail in the same direction: "nothing affected." M6, M7, M8, and M9 should be designed together as one confidence model, not five patches.
3. **The document's honesty is its strength and its trap.** It names its limitations accurately, but a limitation listed as a limitation reads as understood and bounded. Several are not: lossy dedupe is data loss, the virtual base is a systematic miss, and parse failure is a permanent blind spot.
4. **Evidence must be reproducible or removed.** The 17-question set, the unnamed corpora, the 10 ms figure, and the "beats ANN" claim are load-bearing but not checkable. Either name and publish the method or delete the number.
5. **Two of the first-pass remedies were over-engineered.** Stage 8 corrected the content-addressed index catalog (replace with a recorded `index_state` in `meta`), the restated overview (replace with a purpose paragraph plus links), the exile of §1 to a separate notes file, and the single options-bag impact function (replace with a shared primitive plus thin policies). The diagnoses survived; the remedies were reduced.

## Recommended Order of Work

1. **State the invariants and the trust boundary** in a short front section with links (B1). This is the cheapest change with the largest comprehension payoff.
2. **Fix identity at the model level** (M2, M3, M4): define symbol kinds, keep declaration rows, derive a canonical view, choose "authored / direct-member richness" over span length, re-materialize on deletion.
3. **Fix the index state and the gate** (M6, M7, M8, M9): one `index_state` written transactionally; "the input's new side is the indexed side"; quarantine parse failures; expose truncation; three-valued exit.
4. **Fix hunk targeting** (M5): tightest enclosing symbol, seed types only on direct var spans, expand descendant var readers, attribute type-body calls.
5. **Fix dispatch and rename** (B4, M12): store override sets; separate raw and normalized hashes; restrict type pairing.
6. **Stabilize the evidence** (M13, M14, M20): pure-vector eval mode, held-out NL set, named corpora, benchmark appendix, test-suggestion recall.
7. **Remove or derive the volatile sections** (M1, M19, M22, M23): ranking tables, diff mechanics, test inventory, duplicated risk statements.
8. **Add the missing standard sections** (B2, B3): alternatives decision records and a risk register.

## Traceability Matrix

| ID | Finding | Stage sources |
| --- | --- | --- |
| B1 | No purpose/users/scope/success criteria | 5-B1, 6-#1, 7-B2 |
| B2 | No alternatives analysis | 7-B1, structural-B3 |
| B3 | No risk register or security/scalability analysis | 7-B3, structural-B4 |
| B4 | Virtual dispatch collapsed to static base | 7-B4 |
| M1 | Wrong altitude — algorithms not architecture | 5-M2, 6-#1, 7-M4, 8-correction |
| M2 | Data model undefined; schema half-described | 6-#2 |
| M3 | Type identity lossy; implied-ancestor survivor | 5-M5, 7-M8, 8-#1 |
| M4 | Proc identity non-deterministic | 5-M5, 7-M9 |
| M5 | CI hunk mapping wrong in three ways | 7-M10, 8-#2 |
| M6 | Undocumented caps; gate false green | 5-M4, 7-M11, 8-confirm |
| M7 | Gate vacuous in `--diff` / `--depth 0` | 8-#4 |
| M8 | Parse failures persisted as empty successes | 7-M12, 8-#5 |
| M9 | Committed intermediate index state visible | 8-#3, 5-N12, 7-M18 |
| M10 | Embedding cache invalidation; partial embed | 5-N13, 7-M7 |
| M11 | Preprocessor model incomplete | 5-N14, 6-#4, 7-M13 |
| M12 | Rename detection unsound | 5-M9, 7-M14, 8-confirm |
| M13 | Retrieval/vector evidence not reproducible | 5-M4, 6-#7, 7-M15, 8-#7 |
| M14 | Performance/capacity claims unbacked | 5-N5, 6-#17, 7-M6, 7-M7 |
| M15 | MCP: no trust boundary, interface, or limits | 6-#10, 7-M17, 8-#6 |
| M16 | Context budget optimistic; first block can exceed | 5-M8, 6-#8, 7-M19, 8-confirm |
| M17 | Duplicated graph helpers; cap before family filter | 5-M6, 8-#8, 8-N1 |
| M18 | Parser dependency unpinned; build-vs-buy unrecorded | 5-M3, 8-correction |
| M19 | Resolution ladder and scoring not reproducible | 6-#5, 6-#6 |
| M20 | Testing strategy not executable; suggestions unmeasured | 6-#11, 7-M16 |
| M21 | Domain vocabulary undefined; "fork" overloaded | 6-#12 |
| M22 | Doc-vs-code drift; §1.1/§1.2 contradiction | 5-M8, 6-#3, 7-N20, 8-confirm |
| M23 | Section order, duplicated risks, zero links, README drift | 5-M7, structural-M5, structural-M6, style-M4, 8-correction |
| N1–N4 | Markdown/structure nits | structural-N7, N8, N10, N11 |
| N5–N9 | Style nits | style-N6…N20 |
| N10–N12 | Comprehension nits | 6-#13, #16, #18 |

## Reviewer Notes (not findings)

Carried forward from Stage 5 and confirmed as correct decisions:

- Rejecting a merged cross-fork database is justified by the path-collision argument; the identity findings propose a different route to the same join without merging paths.
- Brute-force vector scanning instead of an ANN index is the right call at the current scale. The finding is about scope, evidence, and the stated threshold — not about the scan itself.
- The source-line cache is justified by measurement (46 reads to 27 files, then one read per file).
- §12's entries are unusually well-calibrated; each constrains an operator decision. The problem is the missing risk framing, not the individual statements.
- The `--base-rev` tradeoff is stated at the step where the flag is chosen, with its cost. Stage 8 adds that `read_old_sources` skips added and all-insertion files, so the per-file `git show` cost applies only to files with deletions.
