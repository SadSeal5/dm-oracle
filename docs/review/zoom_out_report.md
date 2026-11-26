# Goldfish Review Report

**Target:** `docs/ARCHITECTURE.md` (1–453)
**Stage:** 5 — Initial Zoom Out
**Reviewers:** `egm-zoom-out`, `egm-inventive-catalyst`
**Context:** `GoldfishContext` empty. No `## Detailed Implementation Plan` (or synonym) exists, so `FeatureRange = 1..453` and `DetailedRange = N/A`. Stage 9 is out of scope for this consolidated review.

## Reviewer Status

| Reviewer | Status |
| --- | --- |
| `egm-zoom-out` | completed |
| `egm-inventive-catalyst` | completed |

## Prioritized Findings (Blockers -> Major -> Nits)

### Missing system context and component overview — Severity: Blocker
* **Reviewer Lens:** `egm-zoom-out`
* **Affected Scope:** Lines 1–5 and the absent overview before §1; §12.
* **Discrepancy Description:** The document opens with tree-sitter node types. It never states the product objective, the users (CLI, CI, MCP agent), the questions the oracle answers, scope and non-goals, or the data flow from `.dm` files through the index to retrieval and context bundles. A fresh reader cannot tell which sections are core or optional, and the Zoom-Out standard's §0 prerequisite fails.
* **Rationale & Recommendation:** README lines 13–29 carry the missing context, but this document neither restates nor links it. Add a one-page overview — problem, users, the questions, a component/data-flow view, deployment and trust boundaries, non-goals — before §1.

### The document is an implementation decision log, not an architecture — Severity: Major
* **Reviewer Lens:** `egm-zoom-out`
* **Affected Scope:** §1 (6–92), §3 (107–125), §5 (183–229), §6 (241–242), §7 (251–278), §9 (325–335), §10 (341–373), §11 (392–428).
* **Discrepancy Description:** Most of the document is node tables, a SQL window function, scoring coefficients, a characters-per-token constant, FTS rowid mechanics, BFS chunk sizes, a hardcoded 200,000 cap, and a test inventory. These are useful notes at the wrong altitude. A ranking tweak or a test rename forces a document edit, and the details rot: the scoring table is already wrong (see the documented-behavior finding below).
* **Rationale & Recommendation:** Keep the architecture to components, interfaces, data flow, the storage model, key decisions and tradeoffs, and known limitations. Move parser quirks to `docs/parser-notes.md` or code docstrings, and the test inventory to `tests/README.md` or the test files themselves.

### An index is identified by a filesystem path, not by (repo, revision, tool, model) — Severity: Major
* **Reviewer Lens:** `egm-inventive-catalyst`
* **Affected Scope:** §7 Storage (251–277), §9 Multi-fork comparison (286–292), §10 Change impact (339–390), §12 (441–448).
* **Discrepancy Description:** The document treats "an index is one mutable snapshot of the working tree at `<repo>/.oracle/oracle.db`" as a law, then pays three separate costs for it: a merged cross-fork database is rejected because paths are repo-global; `ci` cannot see the old side of a surviving file and re-fetches it with one `git show` per file; and a stale index can only be warned about. `files.path` is `UNIQUE`, so one database structurally cannot hold two states of the same file.
* **Rationale & Recommendation:** Make the index a content-addressed artifact, a function of (source tree, `SCHEMA_VERSION`, `embedding_model`), written to a read-only database and published by atomic rename, with a small catalog mapping `(repo, commit) -> artifact`. Then `ci` is a join of `base_index` and `head_index` on canonical path, the `--base-rev` per-file loop disappears, and `stale_files` becomes a definite check instead of a heuristic.
* **Tradeoffs:** Storage grows with retained revisions and needs a GC policy; cold-cache CI must build the base artifact first; publish-by-rename must be atomic; the catalog becomes a new migration and failure point; `index --force` changes meaning; schema-migration tests multiply across artifact generations.

### Canonical identity is undefined and lossy for both types and procs — Severity: Major
* **Reviewer Lens:** `egm-zoom-out`, `egm-inventive-catalyst`
* **Affected Scope:** §2 (93–106), §3 (107–125), §9 (294–300), §10 (347–350).
* **Discrepancy Description:** The document says everything is normalized to an absolute DM path, as if one path identified one symbol. Types are deduped to one "largest" declaration; procs are not deduped at all: `Resolver.procs_by_path` keeps the last declaration, `multi.load_records` keeps the first via `setdefault`, `query.get_symbol` returns every row, and call edges aggregate by path. `show`, `port`, `diff`, and `impact` can therefore operate on different definitions of the same proc. For types, `body_hash` is computed per declaration, the survivor keeps only its own body, and `changed_symbols` filters on the survivor's `file_id`; a var default changed in a non-winning declaration is invisible to `ci` and `diff`. The claim that a changed default shows up as a changed type is true only for the winning declaration.
* **Rationale & Recommendation:** State an explicit identity policy — definition set versus canonical definition, and how the canonical one is chosen — or add a `canonical` flag. For types, keep N `type_declaration` rows (file, span, body hash) and derive the canonical type as a view; map hunks against declaration spans; compute the comparable type hash by aggregating all declarations' var defaults sorted by `(name, value)` so a change anywhere changes the type.
* **Tradeoffs:** Type-declaration row count returns toward the pre-dedupe figure; read paths gain a join; `delete_file` must invalidate aggregates rather than delete one row; migration to a new schema and a re-index; `show`/`context` must decide which declaration to cite.

### The CI gate answers a safety question with a lossy resolver, and every loss is silent — Severity: Major
* **Reviewer Lens:** `egm-inventive-catalyst`
* **Affected Scope:** §4 Resolution (126–166), §10 Change impact (339–390), §8 MCP server (279–284), §12 (430–453).
* **Discrepancy Description:** Virtual dispatch collapses to one static base, so one call that could dispatch to k types becomes one edge; `call(target, "name")` is unresolved; a new override adds no call edge; and `expand` stops silently at `max_depth=3`, `limit=300`, `_member_procs(limit=200)`, `_callers_by_name(LIMIT 2000)` / 20 edges, and `_FAMILY_LIMIT=200_000`. `--fail-on-affected` exits 1 only when the affected set is non-empty, and a stale index warns on stderr and continues. The composition fails toward a false green: every truncation, unresolved dynamic call, and stale index reads as "nothing affected."
* **Rationale & Recommendation:** Separate report ranking from verdict completeness. Emit a three-valued outcome: exit 0 = clear, 1 = affected, 2 = indeterminate (unresolved call sites in the affected cone, any cap reached, stale index, dynamic `call()` in a dependent). The JSON already carries `stale_files` and `roots`; add `truncated`, `unresolved_callers`, and `caps_hit`. Keep virtual candidates as may-affect edges instead of one collapsed base, and derive new-override impact from an override-set diff between base and head indexes. Under the gate, staleness must be fatal, not advisory.
* **Tradeoffs:** More red/indeterminate builds; teams may disable the gate unless the indeterminate class stays narrow; may-affect edges inflate the blast radius for `/atom`-level procs; per-level count queries add cost; exit-code consumers need migration.

### The parser foundation is an unexamined build-versus-buy decision wrapped in version-specific workarounds — Severity: Major
* **Reviewer Lens:** `egm-zoom-out`
* **Affected Scope:** §1, especially "Prefix forms" (27–35), "Bodyless types" (37–47), and "Defines" (55–67).
* **Discrepancy Description:** The document treats tree-sitter-dm's flattening, prefix forms, lost `#define`s, nested defines, and `ERROR` nodes as fixed facts, then adds a hand-written line scanner and an `ERROR`-descent walk to recover. That is compensation for a dependency, not a design decision. SpacemanDMM also contains a DM preprocessor/parser (the `dreammaker` crate used by its language server), and the document never evaluates it as a sidecar or adopts its preprocessing rules.
* **Rationale & Recommendation:** Pin the grammar to the tested version (`pyproject.toml` currently allows `tree-sitter-dm>=0.26`) and state which behaviors are version-specific and covered by conformance tests. Evaluate the `dreammaker` crate, or at minimum record why it was rejected. Otherwise a grammar update can silently change node shapes and break the indexer.

### The semantic/vector layer is a speculative subsystem, and its evaluation is not apples-to-apples — Severity: Major
* **Reviewer Lens:** `egm-zoom-out`, `egm-inventive-catalyst`
* **Affected Scope:** §5 "Vector layer" (200–228), §7 embeddings (273–277), §11 embedding tests (413–414).
* **Discrepancy Description:** The document's own numbers show lexical at 0.941 MRR / 94% top-1 and gated semantic at the same 0.941 / 94%; pure semantic is 0.668 / 53%. The confidence gate guarantees parity by returning the lexical list when confident. The layer costs a ~110 MB matrix, optional model2vec/numpy dependencies, an `embeddings` table, model and dimension metadata, mtime cache invalidation, a second retrieval path, RRF, and the gate. The evidence is one natural-language query class on a 17-question set, and `eval.py:105–114` routes `mode: "symbol"` questions through `query.find` even in semantic mode, so the headline MRR is mostly lexical. The gate also blocks reranking when lexical is confidently wrong — the failure mode semantic search is meant to fix — and the known gap says the model misses `ex_act` and other domain vocabulary. Separately, O(N) per query is presented as a scale law rather than a scale-dependent choice.
* **Rationale & Recommendation:** Either keep this as a clearly labeled, off-by-default experiment with an NL-focused gold set, or remove it and invest in lexical query expansion or a small alias table, which is much smaller. If it stays, state the scale bound and consider int8 quantization, namespace sharding, or scanning only the owner type family when the lexical pass already identifies one.
* **Tradeoffs:** Quantization costs recall; shard routing can miss cross-namespace hits; family-scoped scans can exclude the answer; more build steps and a shard cache with its own eviction policy.

### One raw hash is forced to serve divergence and rename identity — Severity: Major
* **Reviewer Lens:** `egm-zoom-out`, `egm-inventive-catalyst`
* **Affected Scope:** §9 Rename detection (303–314), §12 (437–440).
* **Discrepancy Description:** `body_hash` is exact text, which is useful for divergence but wrong for identity. Rename pairing keys on `(kind, body_hash)`, so a reformat, comment edit, or line-ending change breaks the pairing. The "whitespace-level edits count as changes; that is intentional" claim presents a limitation as a design goal. The "rename with edits" gap in §12 is a direct consequence.
* **Rationale & Recommendation:** Compute two hashes at parse time: `body_hash` (raw, drives "changed") and `body_norm_hash` (comments stripped, whitespace collapsed, string/number literals preserved, identifiers untouched). Rename pairing uses the normalized key; a pair whose raw hashes differ is reported as "renamed and edited" instead of one missing plus one extra.
* **Tradeoffs:** Canonicalization must stay conservative or distinct procs pair; the span and uniqueness guards remain load-bearing; a re-index is required; two columns can drift semantically; a new near-identical-body class of false pairs appears.

### There are two reverse-dependency engines, and the document does not acknowledge the duplication — Severity: Major
* **Reviewer Lens:** `egm-zoom-out`
* **Affected Scope:** §10 step 4 (367–373); §8 `oracle_impact`.
* **Discrepancy Description:** `query.impact` walks callers with a BFS and returns a tree; `ci.expand` reimplements a reverse BFS with root propagation, 400-path chunking, and test-prefix filtering. Both are presented as the impact algorithm, but neither section says why there are two. A fix to depth, cycle, or test handling must be made twice.
* **Rationale & Recommendation:** Generalize one function with options (roots, test prefix, depth, limit, chunking) and have the CLI, MCP, and CI call it; or document the constraint that forces two implementations. Minimalist data flow wants one owner for this logic.

### Several documented behaviors do not match the implementation — Severity: Major
* **Reviewer Lens:** `egm-zoom-out`
* **Affected Scope:** §4 line 152; §5 scoring table (183–198); §6 (241–242).
* **Discrepancy Description:** The scoring table says `-20` for `kind == type` and an FTS bonus starting at `-20`; `query.hybrid_search` gives type `0`, an FTS bonus up to `-40`, and `+20` for vars and verbs. The receiver-inference section says type-level var types come from `var_type`; `resolve._declared_type` re-parses the stored signature with a regex. `estimate_tokens` is called conservative, but dense code tokenizes at fewer characters per token, so dividing by 3.6 undercounts, and the rendered bundle adds headings, index entries, signatures, and fences that are not counted.
* **Rationale & Recommendation:** Replace the constants with invariants — exact name wins, proc and type outrank vars, path matches dominate FTS — and keep the coefficients in code, or correct the claims. Remove implementation details that cannot be kept true.

### README and ARCHITECTURE duplicate the architecture and have already drifted — Severity: Major
* **Reviewer Lens:** `egm-zoom-out`
* **Affected Scope:** README lines 13–29, 352–371, 375–423, 426–467; ARCHITECTURE §2–§3, §7, §10, §12.
* **Discrepancy Description:** README carries the only module and data-flow overview, while ARCHITECTURE omits that overview but repeats the data model, resolution order, schema v5 story, and limitations in different words. Some sentences are near-verbatim. The two sources are already inconsistent — the §5 scoring table does not match `query.py`.
* **Rationale & Recommendation:** Choose one owner: README for overview and usage, ARCHITECTURE for the decision record, with links between them. Move the duplicated data model and limitations to one place.

### `#if` union-modeling is declared, not examined — Severity: Nit
* **Reviewer Lens:** `egm-inventive-catalyst`
* **Affected Scope:** §1 Defines (55–67), §12 (434).
* **Discrepancy Description:** "`#if` branches are all indexed" is listed as a flat gap with no cost estimate and no mitigation, even though the index therefore models the union of mutually exclusive configurations. Duplicate symbols in exclusive branches produce `ambiguous` resolutions and impact sets that include code absent from the configuration being tested. Defines are already extracted by a line scan, so the conditional stack is nearly free to record.
* **Rationale & Recommendation:** Tag each symbol with its enclosing conditional guard and let resolution and impact take a configuration filter. The tag is advisory — preprocessor evaluation is undecidable in general — but "we cannot decide, here is the guard" is better than "all branches are real."
* **Tradeoffs:** More columns and rows; configuration-matrix explosion if users expect per-config indexes; the advisory tag may be read as authoritative; guard parsing must tolerate the malformed constructs that motivated the line scanner.

### Cache invalidation and concurrency safety are asserted through timestamps and constants — Severity: Nit
* **Reviewer Lens:** `egm-inventive-catalyst`
* **Affected Scope:** §5 (206–212), §7 (259–261), §8 (281–284).
* **Discrepancy Description:** "Keyed by database path, file mtime and model name" — a timestamp is not an identity. Under WAL, the main database file's mtime lags committed writes until checkpoint, and SQLite reuses rowids after the highest symbol is deleted, so a stale matrix can map a vector to a different symbol rather than to none. Separately, `busy_timeout = 5000` turns writer contention into a hard failure after five seconds; "safe to run alongside an indexing process" is a claim about SQLite locking, not about this system's consistency.
* **Rationale & Recommendation:** Add a monotonically increasing `generation` value in `meta`, bumped at commit, and key the cache on generation and model. For contention, add jittered backoff on the retry path and a writer lease in `meta` so readers can report "indexing in progress" instead of blocking blindly.
* **Tradeoffs:** An extra write in the indexing hot path; a lease can go stale on crash (needs a TTL); readers must retry when the generation changes mid-query; unjittered retries can storm.

### The storage lifecycle is insert-then-delete and carries a manual FTS invariant — Severity: Nit
* **Reviewer Lens:** `egm-zoom-out`
* **Affected Scope:** §3 (107–125), §7 (269–271).
* **Discrepancy Description:** Every index run inserts all implied type rows and FTS rows, then a global `ROW_NUMBER`/`DELETE` pass removes roughly 212,000 duplicates — even when every file was skipped (`oracle/indexer.py:107–136`). The document presents this as necessary without saying why an upsert was rejected. Separately, deleting a symbol requires deleting its FTS row first; there are two such call sites and no shared helper.
* **Rationale & Recommendation:** Skip the pass when no files changed and document the tradeoff. Centralize the FTS invariant in one `delete_symbols` helper, or use SQLite's external-content FTS5 pattern with triggers.

### The unified-diff parser is a hand-rolled wheel — Severity: Nit
* **Reviewer Lens:** `egm-zoom-out`
* **Affected Scope:** §10 step 1 (341–346).
* **Discrepancy Description:** Header heuristics, hunk ranges, deletion and rename flags, and old-line tracking are already solved by small, maintained pure-Python libraries such as `unidiff` or `whatthepatch`. The module is contained and tested, so this is not urgent, but every new diff edge case becomes bespoke code.
* **Rationale & Recommendation:** Evaluate the dependency before extending the parser. If it is rejected, keep the parser behind a narrow adapter so it can be replaced.

## Reviewer Notes (Not Findings)

* Rejecting a merged cross-fork database is justified by the path-collision argument; the index-identity finding proposes a different way to obtain the same cross-fork join without merging paths.
* Brute-force vector scanning instead of an ANN index is the right call at the current scale; the vector-layer finding is about scope and evaluation, not about the scan itself.
* The source-line cache is justified by measurement (46 reads to 27 files, then one read per file).
