# Comprehension Report

**Target:** `docs/ARCHITECTURE.md` (1–453)
**Stage:** 6 — Comprehension Test
**Reviewer:** `egm-comprehension`
**Status:** completed

## **What this proposes**

The document is not a forward-looking proposal; it is a design-rationale record for a DreamMaker (BYOND/SS13) code-intelligence tool that indexes a source tree into SQLite and answers symbol, caller and impact questions. It sets out to capture only the "non-obvious" parts: tree-sitter-dm grammar quirks and the parser's workarounds, canonical path normalization, type deduplication, call resolution with receiver inference and virtual dispatch, lexical and vector retrieval, context bundles, storage and schema-evolution rules, an MCP server wrapper, cross-fork diff/port, diff-driven change impact, the test suite, and known gaps.

## **How the existing system works, per this document**

A parser walks tree-sitter-dm output (scanning `#define`s from raw text instead), normalizes every declaration to an absolute DM path, and loads symbols, params, locals, inheritance edges and call edges into one SQLite database per repository, with dedupe and file-attributable rows so a single file can be re-indexed or deleted cleanly. A resolver maps each call site's `callee_raw` to a target by exact path, receiver-type inference, caller type chain, `#define`, builtin, uniqueness, or a virtual common-ancestor rule. Queries fuse path/token/FTS search with a deliberately gated static-embedding vector layer, feed token-budgeted context bundles, and are exposed through a CLI and an MCP server, while separate modules diff two forks and turn a git diff into a blast-radius report with test suggestions.

The document never states this pipeline in one place; the summary above is assembled from §§1–8, and each section assumes the reader already knows the whole.

I was able to write a paraphrase of all twelve sections, so no section is reported as a Blocker on that criterion. The findings below concern what the paraphrase had to *invent* to hold together.

## Findings

### 1. No statement of what the system is, who it is for, or how it is laid out
- **Severity**: Major
- **Affected Scope**: Lines 1–5 (whole-document framing); module references passim (`embed.py` 202, `mcp_server.py` 281, `multi.py` 292, `ci.py` 338, `parse_source` 354, `_extract_locals` 89, `delete_file` 119/271, `_dedupe` 271, `_fts_query` 177, `_infer_receiver` 145, `hybrid_search` 169, `find` 172, `build_query_context` 232, `source_span` 244, `estimate_tokens` 242, `build_symbol_context` 249, `stale_files` 442)
- **Discrepancy Description & Rationale**: The title is "Architecture" and the first sentence says the document records "the parts of DreamMaker that made the design non-obvious" — a design the reader has never been shown, and a sentence that reads as though *DreamMaker* is the thing being designed. There is no statement of the tool's name, purpose, user, install/run path, package layout, or a map from named functions to files. By §5 the reader has met `find`, `hybrid_search`, `_fts_query`, `source_span` and `estimate_tokens` with no idea which layer or file owns them. A fresh reader cannot build a mental model, cannot locate any named component, and cannot tell whether this is a CLI, a library, a server, or all three until §8. An explicit "system in one page" preamble plus a module table would remove the need for the reader to reverse-engineer the architecture from implementation trivia.

### 2. The central data model — "symbol", "kind", "owner", "member", "seed" — is never defined
- **Severity**: Major
- **Affected Scope**: Lines 202–203, 232–238, 347–350, 367–373; schema names at 263–277 (`inherits`, `params`, `locals`, `embeddings`, `meta`), 370 (`calls.callee_path`), 442 (`stale_files`)
- **Discrepancy Description & Rationale**: "Symbol" is the unit everything operates on (one vector per symbol, dedupe by symbol, report symbols, expand symbols), yet the document never says that a symbol is one indexed declaration and never enumerates the declaration kinds. The scoring table depends on `kind == proc` / `kind == type` (190–191), while §4's resolution outcomes include `#define` and `builtin` — so it is unclear whether defines, builtins, global procs and vars are symbols with `kind`s, and whether vars are embedded (202 says "one vector per proc and type", implying vars are symbol rows that are skipped). Likewise `owner`, `member` and `seed` are used as if primitive (238, 333, 367) without definition. The schema itself is only half-described: §7 purports to cover storage but documents versioning, FTS and embeddings, never the `symbols`, `calls` or `files` tables or their columns, so §10's `calls.callee_path` and §12's `stale_files` arrive with no referent. A one-table data-model section (or the schema DDL) is the missing hinge; without it §3, §5, §7 and §10 do not connect.

### 3. §§1.1/1.2 contradict each other on whether the outer `type_definition` is indexed
- **Severity**: Major
- **Affected Scope**: Lines 29–35 (Prefix forms) vs 45–47 (Bodyless types); §11 line 396 ("deep bodyless paths")
- **Discrepancy Description & Rationale**: Lines 34–35 state that `/obj/item` parses as `type_definition(obj) → subtype_definition(item)` and "Both are real type declarations." Lines 45–47 state that the outermost `type_definition` of a nested path "only carries the root segment" and "is skipped during indexing: emitting it would add a bogus `/obj` row for every declaration." These cannot both hold for the same node. The actual rule is only inferable by cross-reading the two subsections (outer node with `subtype_definition` children → root-only, skip; outer node with sibling identifiers → the full bodyless path, index), and "nested path" is never defined (depth ≥ 2? any path containing a subtype?). A reader cannot answer the basic question "which rows does `/obj/item` produce?" — which is exactly what §3's dedupe discussion depends on.

### 4. The `#define` safety guarantee names only one of the two comment forms
- **Severity**: Major
- **Affected Scope**: Lines 57–67 (§1 Defines), interacting with line 434 ("`#if` branches are all indexed")
- **Discrepancy Description & Rationale**: The stated intent is that "a commented-out define is not indexed", but the only mechanism described is blanking **block** comments first (64–65). Line comments (`// #define X`) are unmentioned; either they are handled by a step the document omits, or the guarantee is narrower than written. Additionally, "A `#define` is collected wherever it appears, including inside a proc body or a preprocessor conditional" (66–67) is the same fact that §12 lists as a *gap* ("`#if` branches are all indexed", 434) without cross-reference, so the reader meets an unqualified behaviour in §1 and a caveat 370 lines later.

### 5. The resolution ladder is incomplete and uses undefined branch criteria
- **Severity**: Major
- **Affected Scope**: Lines 126–142 (§4 Resolution), with 156 (null target), 400 (`unresolved` as a resolution kind)
- **Discrepancy Description & Rationale**: The ladder never shows `unresolved`, yet §10 (352–356) and §11 (399–400) treat it as a first-class outcome ("re-resolved to `unresolved` with a null target"; "assert every resolution kind, including `ambiguous` and `unresolved`"). The reader cannot tell whether `unresolved` is the implicit fall-through. `file-local / unique` (139) is cryptic: file-local to *what* file (the caller's? `file_id`?), and unique *among which* candidate set? The inputs list (128) names `callee_raw`, `caller_path`, `file_id` without saying what each comes from or why `file_id` matters. And `".." / "."? → same proc on parent type` (132) lumps two different DM constructs together with no explanation, so a reader who knows that `.` is the current proc/return placeholder sees either a wrong rule or a missing explanation.

### 6. Retrieval scoring is not reproducible
- **Severity**: Major
- **Affected Scope**: Lines 183–198 (scoring block), 214–220 (fusion), 214 ("deliberately conservative")
- **Discrepancy Description & Rationale**: `m` in `-25·m²` is never defined (presumably the number of query tokens found as path segments, but the reader must guess); `-20…` gives a range with no formula; the FTS "rank bonus" has no expression at all; and none of the weights (−300, −25, −30, −80, −20, +0.05) are tied to a derivation, an experiment, or a place to change them. The fusion constants (`1.0/(60+rank)`, `0.5/(60+rank)`, 60, 0.5) are likewise bare — 60 is conventional RRF `k`, but the 2:1 weighting is presented as a choice with no stated basis. The reader can describe the ranking in prose but cannot predict its output or safely modify it, which is the practical bar for an architecture document about a ranking system.

### 7. The quality claims rest on an evaluation artifact that is never identified or linked
- **Severity**: Major
- **Affected Scope**: Lines 222–228 (gold set, MRR, top-1), 427–428 (eval harness)
- **Discrepancy Description & Rationale**: "the 17-question gold set", "MRR 0.668 · top-1 53%" and "lexical scored 0.941 · 94%" are the document's central justification for the conservative gate, but MRR is never expanded, the 17 questions are not listed or linked, the scoring procedure is not described, and §11's "eval harness is the end-to-end check" gives no file or command. A reader cannot verify, reproduce, or extend the claim, and cannot tell whether the reported numbers correspond to the same fork or query set discussed elsewhere. For claims this load-bearing, a pointer to the question file and the harness invocation is required.

### 8. Context-bundle functions have no contracts, and three of their knobs are unnamed
- **Severity**: Major
- **Affected Scope**: Lines 232–249 (§6), 234–235 (`--semantic`), 237 ("capped"), 239 ("estimated token budget", "count drops"), 241–242 (3.6 chars/token)
- **Discrepancy Description & Rationale**: `build_query_context` and `build_symbol_context` are introduced by name only: no module, no return type, no statement of how the budget is set (CLI flag? default value?), no number for the caller cap, and no gloss for "count drops" (dropped symbols? dropped budget?). `--semantic` appears as an aside although no CLI surface is documented anywhere in the document. "~3.6 characters per token, which is conservative for dense code" is asserted with no source or calibration note. The bundle's output shape likewise only surfaces obliquely in §8 ("a rendered Markdown bundle for `oracle_context`"), so the reader finishes §6 unsure what a bundle *is*.

### 9. "Test prefix" and the unit-test model are assumed, not defined
- **Severity**: Major
- **Affected Scope**: Lines 372–379 (§10 step 5), 375 (`/datum/unit_test/...`), 386–387
- **Discrepancy Description & Rationale**: "Symbols under the test prefix are skipped" (373) never says what the prefix is, whether it is configurable, or where it is configured; the reader only infers it from the `/datum/unit_test/...` example two lines later. The section also presupposes a datum-based unit-test framework in the target codebase without saying so, so "unit tests that call an affected proc" is opaque to anyone who has not seen SS13's test datums. Since this rule materially changes the blast radius that `--fail-on-affected` gates on, the definition belongs in the document.

### 10. The MCP surface is described by properties, not by interface
- **Severity**: Major
- **Affected Scope**: Lines 279–284 (§8)
- **Discrepancy Description & Rationale**: MCP is neither expanded nor linked, `MCPServer` and "mcp 2.x; `FastMCP` was renamed" are asserted without context, and the registered tools are never listed — only `oracle_context` is named (284), and only in passing. The reader cannot answer: what tools exist, what each takes and returns, whether any mutate the database, or how errors are surfaced. "Safe to run alongside an indexing process" is justified by "short-lived SQLite connection" plus the `busy_timeout` note in §7, but the safety claim's scope (read-only tools only?) is unstated. This is the document's only public interface section and it has no interface in it.

### 11. "Testing strategy" is a coverage inventory with no way to execute it
- **Severity**: Major
- **Affected Scope**: Lines 392–428 (§11), 410 (Typer), 413 (`Embedder.encode`), 415–416 (`server.call_tool`)
- **Discrepancy Description & Rationale**: The section enumerates what is asserted but not how: no test runner, no command, no fixture location, no temporary-repo helper, no CI definition, no pass/coverage criteria, and no mapping from test bullets to test modules. Typer is used without identification or link; `Embedder.encode` and `server.call_tool` are internal symbols with no earlier definition. A new contributor cannot run or extend the suite from this section, and cannot tell how the eval harness (427–428) relates to the unit suite.

### 12. Ecosystem vocabulary is used as if known
- **Severity**: Major
- **Affected Scope**: Lines 3 (DreamMaker), 8 (tree-sitter-dm / SpacemanDMM), 61 and 91 ("fork", "SS13 fork"), 344 (`.dm`), 436 (BYOND); also 202–207 (model2vec, `potion-base-8M`, ANN), 222 (MRR), 281 (MCP)
- **Discrepancy Description & Rationale**: These are domain- and vendor-specific, not general engineering terms, and none is defined inline or linked. "DreamMaker" is used in the opening sentence in a way that implies it is the system being architected, when it is BYOND's language/IDE; BYOND and SS13 first appear as offhand qualifiers ("a large SS13 fork", "BYOND jargon"); `.dm` is never introduced as the source-file extension; SpacemanDMM has no link. "Fork" is used in two senses — a downstream copy of an SS13 codebase (61, 91) and one of the two indexes compared by `multi.py` (286–292) — without disambiguation. A naive reader cannot follow §1 or §9 without external knowledge the document does not supply.

### 13. The "largest declaration wins" rule has no stated rationale
- **Severity**: Nit
- **Affected Scope**: Lines 109–120 (§3 Type dedupe)
- **Discrepancy Description & Rationale**: `ORDER BY (end_byte - start_byte) DESC, id` is given, but why the *largest* declaration is the representative one (most members? superset?) is not explained, and the `id` tiebreak direction is unstated. The following paragraph then calls the inheritance dedupe "deduped per file", which invites confusion with the per-path dedupe just described — the reader must work out that one collapses duplicates globally while the other deliberately keeps one edge per file.

### 14. `busy_timeout`, "external-content-free", and the forward reference to `ci`
- **Severity**: Nit
- **Affected Scope**: Lines 253–271 (§7 Storage)
- **Discrepancy Description & Rationale**: `busy_timeout = 5000` omits the unit (ms). "FTS5 is external-content-free" is a double negative for "does not use FTS5 external-content tables", and the consequence is then explained only indirectly. The rationale paragraph for `busy_timeout` refers to "a `ci` run" (260) before `ci` is introduced in §10, so the justification is unreadable at first encounter.

### 15. The `--base-rev` limitation is stated three times
- **Severity**: Nit
- **Affected Scope**: Lines 360–366, 384–390, 445–448
- **Discrepancy Description & Rationale**: The same limitation (a proc removed from a surviving file is only attributed when the hunk still lands inside it, unless `--base-rev` supplies the old file) appears in step 3, again in "Known blind spots", and a third time in §12. Repetition makes the document longer without adding information and obscures which statement is normative; one canonical statement with cross-references would read better.

### 16. The family-walk bound sentence is self-cancelling
- **Severity**: Nit
- **Affected Scope**: Lines 332–335 (§9)
- **Discrepancy Description & Rationale**: "The family walk is cycle-safe, so its only bound is memory; the cap is 200,000" says the bound is memory and then names a cap. What happens at the cap (silent truncation? error?) is not stated, which matters because the section's own history shows truncation changed results.

### 17. Quantified evidence has no named corpus or method
- **Severity**: Nit
- **Affected Scope**: Lines 61–62, 91, 109–110, 205–207, 222–224, 246–247, 334–335
- **Discrepancy Description & Rationale**: Figures such as "445 of 6,857 defines", "34k bogus rows", "~212k duplicate type rows for ~41k distinct types", "46-block bundle touched 27 files but did 46 reads", "~110 MB and ~10 ms per query" and the 17-question metrics are attributed variously to "a 7.5k-file fork", "a large SS13 fork", "a 1.25M-line codebase" and an unnamed gold set. None is identified, dated, or reproducible, and the measurement method is not given. A short "measurement notes" block naming the corpora and how each number was obtained would let a reader judge whether the load-bearing performance and correctness claims still apply.

### 18. The builtin-var table is referenced but not enumerated
- **Severity**: Nit
- **Affected Scope**: Line 153 (receiver inference step 6)
- **Discrepancy Description & Rationale**: "builtin var (`client`, `loc`, `contents`, …)" is the only place these are introduced; the reader is not told where the list lives, what declared type each maps to, or whether it is extensible. Since receiver inference is the mechanism that makes member-call resolution work at all, the one open-ended branch deserves at least a pointer.
