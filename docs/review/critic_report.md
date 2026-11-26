# Goldfish Review Report

**Target:** `docs/ARCHITECTURE.md` (1–453)
**Stage:** 7 — Critic Review
**Reviewers:** `egm-design`, `egm-structural`, `egm-style`
**Standards:** `feature-spec-standard` (design, structural); none (style)
**Context:** `GoldfishContext` empty.

## Reviewer Status

| Reviewer | Status |
| --- | --- |
| `egm-design` | completed |
| `egm-structural` | completed |
| `egm-style` | completed |

## Standard Coverage

| Feature-spec requirement | Status | Evidence |
| --- | --- | --- |
| Problem statement | Missing from target; exists only in README | `ARCHITECTURE.md:1-4`; `README.md:13-29` |
| Goals & non-goals | Missing; §12 is a limitations list, not non-goals | `ARCHITECTURE.md:430-453` |
| Proposed architecture & data flows | Partial; algorithm pipelines, no component layout, interfaces, or end-to-end flow | `126-285` |
| Alternatives considered | Fail; two passing rejections, no systematic alternatives evaluation | `200-207`, `286-292` |
| Risks & mitigations | Insufficient; no security, scalability, concurrency, or failure-mode analysis | `430-453` |
| Success metrics | Retrieval only, weak sample; 17 questions, one fork, no impact/port/CI metrics | `220-228` |

## Prioritized Findings (Blockers -> Major -> Nits)

### Missing problem statement, goals/non-goals, users, and success criteria — Severity: Blocker
* **Reviewer Lens:** `egm-design`, `egm-structural`
* **Affected Scope:** Lines 1–4, 430–453; README 13–29, 426–467.
* **Discrepancy Description:** The document opens with a one-sentence note about "the parts of DreamMaker that made the design non-obvious" and then goes to grammar. It never states the user problem, who the users are (CLI, CI, MCP agent), what the feature will and will not deliver, or what "done" means. "Known gaps" lists limitations, not intentional non-goals, so the boundary between a bug and a deliberate exclusion is undefined. Success is represented only by a 17-question retrieval score; there are no targets for index time, query latency, impact precision/recall, port accuracy, test-suggestion quality, or database size.
* **Rationale & Recommendation:** Add a front section — problem, users, goals with measurable targets, non-goals, success criteria — and link the README rather than duplicating it. Explicitly distinguish accepted limitations from unvalidated assumptions.

### No systematic alternatives analysis — Severity: Blocker
* **Reviewer Lens:** `egm-design`, `egm-structural`
* **Affected Scope:** Lines 200–207, 214–228, 286–292; whole document.
* **Discrepancy Description:** The Feature Specification Standard's Alternatives Rule requires viable designs to be considered and rejected for documented reasons. Two alternatives are rejected in passing: a merged multi-fork database and an ANN index. There is no alternatives analysis for the parser (tree-sitter-dm vs. SpacemanDMM's own tooling, the DM compiler, or a custom parser), the storage engine (SQLite vs. DuckDB/Postgres/embedded graph store), the MCP transport, the context packer, path-based diff, or line-based CI mapping. The ANN rejection has no measured alternative, no threshold at which the decision reverses, and no growth plan; the merged-database rejection ignores one-database-with-a-repo-column or `ATTACH`.
* **Rationale & Recommendation:** Add an ADR section for each major decision with options, decision criteria, measured evidence, and a reversal trigger. At minimum cover parser, storage, multi-fork isolation, embeddings/ANN, retrieval fusion, diff strategy, and CI mapping.

### Missing risk register and mitigations — Severity: Blocker
* **Reviewer Lens:** `egm-design`, `egm-structural`
* **Affected Scope:** Lines 430–453; mitigations at 441–448.
* **Discrepancy Description:** §12 is a flat list of ten limitations with almost no mitigation pairing. It omits the highest-risk items: lossy type dedupe, duplicate proc identity, virtual-dispatch impact gaps, silent CI truncation, parse failures, WAL cache invalidation, index-read inconsistency, and MCP resource/security limits. Security implications are absent; scalability limits appear as implementation trivia in §§5 and 9, not as risks with bounds.
* **Rationale & Recommendation:** Convert §12 into a risk register. For each risk state the failure mode, blast radius, current mitigation, residual risk, and the test or benchmark that proves the mitigation. Include the omitted items above.

### Virtual dispatch is stored only as a static base, so impact analysis under-reports overrides — Severity: Blocker
* **Reviewer Lens:** `egm-design`
* **Affected Scope:** Lines 157–166, 337–390; `oracle/resolve.py:282-297`, `oracle/query.py:343-359`, `oracle/ci.py:516-579`.
* **Discrepancy Description:** A virtual call stores one `callee_path`, the deepest common ancestor that defines the proc. `impact` and CI expansion query `callee_path = ?`, so changing a specific override does not traverse call sites that resolved to the base. The document asserts the static base is "what an impact analysis wants" without evidence. With virtual dispatch as a first-class resolution kind, this is a systematic false-negative source for the headline "what breaks if I change this?" feature.
* **Rationale & Recommendation:** Store the candidate override set (or materialize edges to each override with a `virtual` marker), make `impact` expand both the base and overrides, expose the approximation in reports, and measure false negatives on a real fork. If the approximation is intentional, put it in the risk/non-goal sections and qualify the claims.

### The document describes algorithms, not a complete architecture — Severity: Major
* **Reviewer Lens:** `egm-design`
* **Affected Scope:** Whole document, especially 251–285 and 392–428.
* **Discrepancy Description:** There is no component diagram, interface contract, data-ownership model, end-to-end indexing sequence, transaction boundary, error taxonomy, configuration model, deployment/packaging description, or observability plan. The storage section describes behavior in prose but gives no schema DDL, field semantics, constraints, or index strategy. The testing section is a list of test categories, not a verification plan with coverage, acceptance criteria, or CI enforcement.
* **Rationale & Recommendation:** Add a top-level architecture section with component boundaries, sequence diagrams for index/query/CI/port, data ownership, schema, failure handling, configuration, deployment, and observability. Keep the current algorithm notes as appendices.

### Canonical identity and dedupe are lossy and non-deterministic for types and procs — Severity: Major
* **Reviewer Lens:** `egm-design`, `egm-zoom-out`
* **Affected Scope:** Lines 93–124, 294–300, 347–350; `oracle/parser.py:391-417`, `oracle/indexer.py:107-136, 186-213`, `oracle/query.py:279-292, 405-416`, `oracle/multi.py:80-107, 222-249`.
* **Discrepancy Description:** "Keep the largest declaration per path" is not proven to keep the authored declaration. The parser emits implied type symbols for every intermediate path segment whose span covers the entire nested declaration, so an implied `/obj/item` row from a long `/obj/item/weapon/...` block can outrank the authored `/obj/item` block. The kept row's body is only its direct `var` children; for an implied row that is often empty, so the type's FTS body, `body_hash`, `show` source span, and cross-fork diff can come from the wrong declaration. If the winning file is later deleted, unchanged files are skipped and a discarded declaration is not re-promoted; the type can vanish while other files still declare it. Procs are not deduped at all: `get_symbol` returns every row, `multi.load_records` uses `setdefault` by id, `port._record_for` uses `ORDER BY id LIMIT 1`, and `impact` uses `hits[0]`, so results depend on insertion and discovery order.
* **Rationale & Recommendation:** Keep declarations with `file_id` as first-class rows, derive a per-path type view with explicit precedence, compute body/hash over the union of var declarations with provenance, and re-materialize on deletion. Define whether same-path proc rows are overrides or duplicates, expose all declarations, and select an effective symbol deterministically or report ambiguity. Add tests for implied-vs-authored spans and deleting the largest declaration.

### CI mapping over-selects ancestors, under-selects inherited var readers, and loses type-level calls — Severity: Major
* **Reviewer Lens:** `egm-design`
* **Affected Scope:** Lines 337–379; `oracle/parser.py:406-409, 817-862`, `oracle/ci.py:308-338, 516-579`.
* **Discrepancy Description:** `changed_symbols` selects every symbol whose span intersects a hunk. Because implied ancestor type spans cover nested declarations, a change inside `/obj/item/weapon/sword` also selects `/obj/item` and `/obj/item/weapon`; `expand` then seeds each type's direct member procs, inflating the affected set. Conversely, `_member_procs` selects only `parent = type_path`, so a var default on `/obj/item` does not seed procs on `/obj/item/weapon` that read it, despite the document saying the default is read by "everything defined on that type." Calls in type-level var initializers have no enclosing proc, so `caller_symbol_id` is NULL and they never appear in expansion.
* **Rationale & Recommendation:** Map to the tightest enclosing symbol; suppress ancestor type seeds unless the hunk touches direct var declarations; add descendant var-read expansion; attribute type-body calls to the type; add tests for nested types and inherited defaults.

### CI and port correctness is silently bounded by undocumented caps, and the gate can pass on an incomplete or stale report — Severity: Major
* **Reviewer Lens:** `egm-design`, `egm-inventive-catalyst`, `egm-zoom-out`
* **Affected Scope:** Lines 327–390; `oracle/ci.py:361, 381, 415, 508, 602-669`, `oracle/cli.py:540, 597-610, 758-759`, `oracle/multi.py:266, 287`.
* **Discrepancy Description:** Only the 200,000 family cap is documented. The implementation also caps removed symbols at 200, callers at 20 per removed symbol after scanning 2,000 rows, member procs at 200 per type, affected symbols at 300 by CLI default, port call sites at 50 after 4,000 rows, and test suggestions at 10. None is exposed as a `truncated` flag in JSON. A stale index produces only a warning; `--fail-on-affected` checks only the downstream `affected` set, so it can exit 0 when only changed/removed symbols exist or when the index is stale.
* **Rationale & Recommendation:** Document every cap and expose truncation/limit-hit metadata. Make a stale index fatal under the gate, and define whether the gate covers changed, removed, and downstream symbols. A three-valued outcome (clear / affected / indeterminate) is the honest shape; add `truncated`, `unresolved_callers`, and `caps_hit` to the JSON.

### Parse failures are swallowed and indexed as empty files — Severity: Major
* **Reviewer Lens:** `egm-design`
* **Affected Scope:** Lines 392–428; `oracle/indexer.py:195-204, 229-243`.
* **Discrepancy Description:** If `parse_file` returns `parsed.error`, the indexer still inserts the file, writes an empty symbol set, counts it as indexed, prints a warning, and exits 0. The stored SHA-1 now matches, so subsequent incremental runs skip the file and never retry it. Search, impact, and context silently miss the whole file. The testing section does not mention parse-failure behavior or an error budget.
* **Rationale & Recommendation:** Fail closed in strict/CI mode, quarantine failed files, never replace a good index entry with an empty one, report a nonzero exit above a configurable error threshold, and test it.

### Define recovery does not model `#undef`, redefinition order, or active conditional scope — Severity: Major
* **Reviewer Lens:** `egm-design`, `egm-inventive-catalyst`
* **Affected Scope:** Lines 55–67, 130–141, 430–434; `oracle/parser.py:643-677`, `oracle/resolve.py:122-124, 235-251`.
* **Discrepancy Description:** The text scan collects every `#define` but stores only `(name, value, line)`. There is no `#undef`, no directive order, no redefinition semantics, and no active-conditional tracking; all `#if` branches are indexed. The resolver checks the caller chain and global proc before `defines`, so a function-like macro can be shadowed by a proc even though preprocessing expands it first. With tens of thousands of macro resolutions, these assumptions can materially misclassify call edges.
* **Rationale & Recommendation:** Store ordered directives with `#undef` and active scope, define macro-vs-proc precedence explicitly, and test redefinition, undef, and conditional branches. If the current behavior is accepted, quantify the misclassification rate.

### Type rename detection can pair semantically different types — Severity: Major
* **Reviewer Lens:** `egm-design`, `egm-zoom-out`
* **Affected Scope:** Lines 302–314; `oracle/multi.py:122-170`, `oracle/parser.py:680-690`.
* **Discrepancy Description:** Rename detection keys on `(kind, body_hash)` and uniqueness of the pair. For a type, `body_hash` covers only direct var declarations. Two unique type paths with identical var bodies but entirely different member procs can be reported as a rename, and `port` will follow the wrong target instead of reporting the symbol as missing. The uniqueness argument only rejects duplicate bodies, not semantically different types.
* **Rationale & Recommendation:** Restrict rename detection to procs, or include a member-proc signature multiset plus owner/path similarity for types. Add negative tests for same-vars/different-procs.

### Retrieval evidence is too small, not reproducible, and overgeneralized — Severity: Major
* **Reviewer Lens:** `egm-design`, `egm-style`, `egm-zoom-out`
* **Affected Scope:** Lines 61–62, 91, 109–111, 220–228, 427–428; `oracle/eval.py:98-122`.
* **Discrepancy Description:** The gold set is 17 questions on one fork. The confidence gate and fusion weights are evaluated on the same small set used to choose them; there is no held-out set, confidence interval, per-mode breakdown, or multi-fork validation. `eval --semantic` calls `hybrid_semantic_search`, so the quoted "pure semantic MRR 0.668" baseline is not reproducible from the shipped harness. One question moves top-1 by 5.9 percentage points, so "parity" at 16/17 is not statistically meaningful. The corpora behind the numbers are unnamed and do not reconcile: 6,857 defines in the text vs. 20,539 in the README for the 7,586-file fork. "Queries such as" generalizes from one example; the metric labels are ambiguous (94% is both recall@5 and top-1).
* **Rationale & Recommendation:** Split dev/test, report bootstrap confidence intervals, add a pure-vector baseline mode, test on multiple forks, pre-register thresholds, and publish the per-question failure log. Name each corpus and `evals/ss13.json` at first use, state what the 6,857 figure counts, and label recall@5, MRR, and top-1 consistently.

### Performance and capacity claims are unbacked and the memory figure is understated — Severity: Major
* **Reviewer Lens:** `egm-design`, `egm-style`
* **Affected Scope:** Lines 200–207, 244–247, 327–335; `oracle/embed.py:168-203`.
* **Discrepancy Description:** "~110 MB and ~10 ms per query" has no hardware, dataset snapshot, warm/cold distinction, percentile, or peak-RSS measurement. The matrix alone is about 104 MiB at 106k × 256 float32; `_load_matrix` additionally fetches all rows, joins every blob into a buffer, copies into a new matrix, and keeps it in an unbounded per-process cache. Each semantic query also constructs a new `Embedder` and may reload the static model, so the 10 ms figure likely covers only the matrix multiply. The 200,000-node family walk has no time or memory budget. There is no 2×/5× scale envelope, multi-fork memory analysis, or disk-growth estimate.
* **Rationale & Recommendation:** Add a reproducible benchmark appendix (hardware, dataset SHA, warm/cold p50/p95/p99, peak RSS, DB size), define the supported scale envelope and degradation behavior, and scope "beats maintaining an ANN index" to the measured size with a stated reversal threshold.

### WAL cache invalidation and partial-embed semantics are unproven — Severity: Major
* **Reviewer Lens:** `egm-design`, `egm-inventive-catalyst`, `egm-zoom-out`
* **Affected Scope:** Lines 273–277; `oracle/embed.py:154-203`.
* **Discrepancy Description:** The matrix cache is keyed by database path, main-file mtime, and model name, and the document says a re-index or re-embed invalidates it. In WAL mode, writes go to `oracle.db-wal`; the main database file's mtime is not reliably updated until a checkpoint. A long-lived MCP server can serve stale vectors after another process re-embeds. The cache has no eviction or size bound. Separately, `embed --limit` can leave old-model vectors in place for unembedded symbols while `meta.embedding_model` points at the new model, so semantic search silently omits symbols.
* **Rationale & Recommendation:** Add a transactional `embeddings_generation` counter in `meta`, include it in the cache key, bound and evict the cache, and define partial-embed semantics (clear, per-symbol model tracking, or reject). Test cross-process invalidation with the server running.

### Test suggestions are unmeasured and the fallback can miss the relevant test — Severity: Major
* **Reviewer Lens:** `egm-design`
* **Affected Scope:** Lines 374–379; `oracle/ci.py:602-669`.
* **Discrepancy Description:** Suggestions come from exact call edges and from a global FTS search whose top 30 hits are then filtered to the test prefix; if no test is in that global top 30, the relevant test is missed. The final list is capped at 10, with no ranking beyond reason and no precision/recall evaluation. A CI report that recommends the wrong tests is a correctness risk for the gate.
* **Rationale & Recommendation:** Restrict the FTS query to the test prefix, rank by call-edge evidence and confidence, evaluate recall@k and precision on historical changes, and optionally use coverage data. State that this is heuristic and not a substitute for the test suite.

### No security or resource-exhaustion model for MCP and query surfaces — Severity: Major
* **Reviewer Lens:** `egm-design`
* **Affected Scope:** Lines 279–285; `oracle/mcp_server.py:94-182`, `oracle/context.py:97-157`, `oracle/query.py:114-133`, `oracle/embed.py:206-225`.
* **Discrepancy Description:** MCP tools accept caller-controlled `limit`, `budget`, `seeds`, `depth`, and query text without server-side upper bounds. `semantic_scores` accepts an arbitrary limit, FTS syntax is passed through, and the CLI exposes `--transport sse/streamable-http` with no mention of authentication, origin control, or rate limiting. Source code and doc comments are returned to an LLM and can carry prompt-injection content. The claim that short-lived connections make the server "safe" addresses locking, not resources or security.
* **Rationale & Recommendation:** Clamp every MCP input, cap response bytes and symbol counts, default to localhost/stdio, require auth for network transports, use a read-only connection, add rate limits, and document the trust boundary for untrusted repository content.

### Index-read consistency during a concurrent index is not guaranteed — Severity: Major
* **Reviewer Lens:** `egm-design`
* **Affected Scope:** Lines 251–285; `oracle/indexer.py:171-222`, `oracle/store.py:355-372`.
* **Discrepancy Description:** File writes commit at the end of the `store.transaction` block. Dedupe and call resolution run afterward, in a later transaction (or autocommit range). A WAL reader during that window can observe post-write, pre-dedupe duplicate type rows and unresolved call edges. A crash in that window leaves the index in that state. The 5,000 ms busy timeout is not analyzed against a long indexing write, and there is no `index_state` marker, checkpoint/vacuum policy, disk-size estimate, or migration path beyond refusing the schema and forcing a full rebuild.
* **Rationale & Recommendation:** Perform writes, dedupe, and resolution in one transaction, or build a new database/generation and atomically swap it. Add an `index_state` marker, retry/backoff for writers, checkpoint/vacuum policy, disk sizing, and crash-recovery tests. Correct the "safe to run alongside an indexing process" claim to state what consistency readers actually get.

### The context token budget is based on an optimistic ratio and can be exceeded — Severity: Major
* **Reviewer Lens:** `egm-design`, `egm-style`
* **Affected Scope:** Lines 230–249; `oracle/context.py:13-15, 70-94`.
* **Discrepancy Description:** `estimate_tokens` divides characters by 3.6 and calls this "conservative for dense code." For code, tokenizers commonly produce fewer than 3.6 characters per token, so this undercounts tokens and can overflow the caller's context window. `_add` also always includes the first block even when it alone exceeds the budget (`and bundle.blocks`), and the reported token count excludes Markdown scaffolding, signatures, and anchors. There is no validation against the tokenizer actually used by the target model.
* **Rationale & Recommendation:** Measure chars/token on representative DM files with the target tokenizer, use a conservative ratio, count rendered overhead, enforce a hard byte/token cap, and drop or truncate the first block when the budget cannot fit it.

### There are two reverse-dependency engines, and the document does not acknowledge the duplication — Severity: Major
* **Reviewer Lens:** `egm-zoom-out`
* **Affected Scope:** Lines 367–373; §8 `oracle-impact`.
* **Discrepancy Description:** `query.impact` walks callers with a BFS and returns a tree; `ci.expand` reimplements a reverse BFS with root propagation, 400-path chunking, and test-prefix filtering. Both are presented as the impact algorithm, but neither section says why there are two. A fix to depth, cycle, or test handling must be made twice.
* **Rationale & Recommendation:** Generalize one function with options (roots, test prefix, depth, limit, chunking) and have the CLI, MCP, and CI call it; or document the constraint that forces two implementations.

### README and ARCHITECTURE duplicate the architecture and have already drifted — Severity: Major
* **Reviewer Lens:** `egm-zoom-out`
* **Affected Scope:** README 13–29, 352–371, 375–423, 426–467; ARCHITECTURE §2–§3, §7, §10, §12.
* **Discrepancy Description:** README carries the only module and data-flow overview, while ARCHITECTURE omits that overview but repeats the data model, resolution order, schema v5 story, and limitations in different words. Some sentences are near-verbatim. The two sources are already inconsistent — the §5 scoring table does not match `query.py`.
* **Rationale & Recommendation:** Choose one owner: README for overview and usage, ARCHITECTURE for the decision record, with links between them. Move the duplicated data model and limitations to one place.

### Section order does not follow the standard, and testing precedes risks — Severity: Major
* **Reviewer Lens:** `egm-structural`
* **Affected Scope:** Lines 1–453.
* **Discrepancy Description:** The mandated sequence is Problem → Goals/Non-Goals → Proposed Architecture → Alternatives → Risks. The actual order is Architecture (1–8) → Alternatives (embedded at 9) → Change impact (10) → Testing (11) → Risks (12). The sole alternative is placed after seven sections of architecture delivery, and `## 11. Testing strategy` asserts confidence before §12 declares the blind spots.
* **Rationale & Recommendation:** Reorder to the standard's sequence, or add a front matter that supplies the missing sections and cross-references the algorithm appendices.

### The same `ci` limitation is stated three times, with wording drift — Severity: Major
* **Reviewer Lens:** `egm-structural`, `egm-style`
* **Affected Scope:** Lines 355–358, 361–366, 384–390, 445–450.
* **Discrepancy Description:** The "proc removed from a surviving file / `--unified=0` carries no context" limitation appears as a step-3 sub-paragraph, again in "Known blind spots," and again as two §12 bullets. "Call sites of a deleted symbol reported at depth 1" appears twice. Because §12 is a list while the earlier statements are prose, the reader cannot tell whether these are one risk or three, and edits to one copy silently desync the others.
* **Rationale & Recommendation:** Keep the step-3 statement next to `--base-rev`, drop the "Known blind spots" paragraph, and collapse the §12 bullets into one or replace them with a cross-reference.

### Several algorithm descriptions drift from the implementation — Severity: Nit
* **Reviewer Lens:** `egm-design`
* **Affected Scope:** Lines 172, 183–198; `oracle/query.py:227-233, 246-272`, `oracle/context.py:14`.
* **Discrepancy Description:** The scoring table says `-20 kind == type`; the code gives `0` for type and `+20` for other kinds. The retrieval text says `find(query)` is always a candidate source; the code runs it only when the query contains `/` or has no spaces. The FTS bonus is described as suppressed only when a path token matched; the code also suppresses it on an exact-name match. The 40,000-character FTS body truncation is not mentioned, so "FTS over body" is not full-body.
* **Rationale & Recommendation:** Cite the implementing module/function beside each algorithm, or generate the scoring/candidate tables from code. Correct the "conservative" wording for the 3.6 ratio.

### Code fences lack language tags — Severity: Nit
* **Reviewer Lens:** `egm-structural`
* **Affected Scope:** Lines 97–102, 130–142, 185–194.
* **Discrepancy Description:** Four of five code fences carry no language/info string; only the SQL block at 113 is tagged. The path/normalization table, resolution ladder, scoring table, and dispatch diagram render unhighlighted.
* **Rationale & Recommendation:** Tag them `text`, `pseudo`, or `diagram` so they are machine-distinguishable from real SQL.

### Code spans depend on a trailing space that Markdown strips — Severity: Nit
* **Reviewer Lens:** `egm-structural`
* **Affected Scope:** Lines 344–346.
* **Discrepancy Description:** `` `--- ` `` and `` `+++ ` `` carry an intentional trailing space inside the backticks, but CommonMark strips one leading/trailing space from a span. The parser rule being described is precisely about the `--- ` prefix including its space; the distinction is invisible when rendered.
* **Rationale & Recommendation:** Express it as `` `---` + space `` or explain the space explicitly.

### No links, table of contents, or module map — Severity: Nit
* **Reviewer Lens:** `egm-structural`
* **Affected Scope:** Document-wide; `tree-sitter-dm` (8), `potion-base-8M` (204), `embed.py` (202), `mcp_server.py` (281), `multi.py` (292), `ci.py` (339).
* **Discrepancy Description:** The document has zero links in 453 lines. External artifacts and four source modules are referenced by name only, with no path or anchor. There is no table of contents or intra-document anchor links.
* **Rationale & Recommendation:** Link the upstream repositories and module paths, and add a TOC for a 12-section document.

### Hand-maintained numeric headings and no metadata block — Severity: Nit
* **Reviewer Lens:** `egm-structural`
* **Affected Scope:** H2 headings at 6, 93, 107, 125, 168, 230, 251, 279, 286, 337, 392, 430; lines 1–4.
* **Discrepancy Description:** H2 headings carry hand-maintained numeric prefixes. Insertion of a section forces a full renumber and rewrite of every prose cross-reference. There is no status, version, owning component, or last-validated date, so a document whose authority is "the non-obvious parts" cannot be checked for staleness against the code.
* **Rationale & Recommendation:** Remove the numbers or generate them, and add a small metadata block.

### Imprecise terms and missing units — Severity: Nit
* **Reviewer Lens:** `egm-style`
* **Affected Scope:** Lines 8, 188, 239, 259, 269, 373.
* **Discrepancy Description:** "Permissive" carries no operational meaning. `m` in `-25·m²` is undefined. "Count drops" does not say what is counted or where it surfaces. `busy_timeout = 5000` omits the unit. "FTS5 is external-content-free" is a coined term for "contentless" or "does not use external-content tables." "Test prefix" is used before it is defined two paragraphs later.
* **Rationale & Recommendation:** Drop "permissive"; define `m`; say what is dropped; add "ms"; name the FTS5 mode; name `/datum/unit_test/` at first use.

### Overclaims and subjective adjectives — Severity: Nit
* **Reviewer Lens:** `egm-style`
* **Affected Scope:** Lines 3–4, 47, 73, 91, 95, 241–242, 282–284, 297–298, 305, 316, 327, 409.
* **Discrepancy Description:** "The parts that made the design non-obvious" is a subjective filter with no stated audience. "Every declaration in the repository," "Everything is normalized," and "the signature is useless as a key" overreach their actual scope. "Bogus," "useless," and "the interesting one" are judgments. "The main source of receiver types" is a frequency claim with no measurement. "Conservative for dense code" is asserted, not shown. "Safe to run alongside an indexing process" implies isolation guarantees the section does not establish. First/second person appears in three spots.
* **Rationale & Recommendation:** Calibrate each claim to its verified scope, drop "interesting," cite the receiver share or drop "main," state the concurrency claim as "reads do not fail while an index run holds the writer," and use third person.

### Editorial relocation and drop — Severity: Nit
* **Reviewer Lens:** `egm-style`
* **Affected Scope:** Lines 281–282, 440.
* **Discrepancy Description:** The `mcp 2.x; FastMCP was renamed` changelog note is not a design constraint and no reader decision depends on it; the dependency floor belongs in `pyproject.toml`. "`port` copies nothing; it reports. Applying the patch is still manual." is the most load-bearing expectation-setter for `port`, but it sits in "Known gaps" after 400 lines of description.
* **Rationale & Recommendation:** Drop the changelog note. Move the `port` scope statement to the `port` paragraph in §9.
