# Goldfish Review Report

**Target:** `docs/ARCHITECTURE.md` (1–453)
**Stage:** 8 — Intermediate Zoom Out
**Reviewer:** `egm-zoom-out`
**Standard:** `zoom-out-standard`
**GoldfishContext:** `docs/review/zoom_out_report.md` (Stage 5 report, read before re-review)
**Status:** completed

## Verdict

The first pass is right on the two things that matter most: the document fails the Zoom-Out context prerequisite, and it is pitched at the wrong altitude. Its findings on lossy type/proc identity, rename hashing, and silent CI truncation also hold. But it missed the mechanism that makes §10's gate unreliable — type-span seeding — and two of its largest remedies would add more architecture than they remove. The priority order should change: establish the invariants and fix the seed policy before adding a content-addressed catalog or a three-valued exit protocol.

## New findings (deltas)

### The type-dedupe survivor can be an implied ancestor, not an authored declaration — Severity: Major
**Affected Scope:** §3 (107–125), §9 (294–300), §12 (451–453); `parser.py:391–417, 680–690`; `indexer.py:107–136`.

**Simplicity Rationale:** §3 says dedupe "keeps the largest declaration per path" as if that preserves the authored declaration. The parser gives an implied ancestor the span of the *entire nested declaration*: for `/obj/item` inside `/obj/item/weapon/sword`, `end_byte` is the end of the whole `item` subtree (`parser.py:406–409`), while `_type_body_text` captures only that node's direct `var` children (`parser.py:680–690`). `_dedupe` orders by `(end_byte - start_byte) DESC` (`indexer.py:113–121`), so an implied ancestor with a huge span can beat the real `/obj/item` block. The survivor's `body_hash` can then be SHA-1 of an empty string, `show` returns the whole nested subtree, and `diff` reports two different forks as unchanged. This turns the prior identity finding from a policy gap into a data-correctness defect. The prior remedy — keep N declaration rows and derive a canonical view — is the right structural fix, but the selection rule must be "authored / direct-member richness," not "largest span," or it repeats the same mistake.

### A changed proc seeds its owner type and every member proc on that type — Severity: Major
**Affected Scope:** §10 steps 2 and 4 (347–373); `ci.py:308–338, 508–537`; `parser.py:406–409`.

**Simplicity Rationale:** `changed_symbols` selects every symbol whose span intersects a hunk; because a type's span covers its member procs, a hunk inside a proc in the type's surviving declaration also selects the type. `expand` then seeds *all* direct member procs for a changed type (`ci.py:535–537`), up to 200, and walks their callers. The document justifies type seeding only by the case where a *var default* changed. The implementation cannot tell a var hunk from a proc hunk: both are inside the type span. The result is an over-approximation that can make `--fail-on-affected` red for edits to unrelated members of the same type, followed by a silent 200-member truncation. This is a local workaround for missing span targeting. The structural fix is simpler: map a hunk to the tightest enclosing symbol, and seed a type only when the hunk intersects one of its direct `var`/`assignment` spans. That also makes the document's step-4 rationale true.

### The index has a committed intermediate state that readers can see — Severity: Major
**Affected Scope:** §7 (251–277), §8 (281–284), §10; `indexer.py:171–222`; `store.py:364–372`.

**Simplicity Rationale:** File writes commit at the end of the `store.transaction` block (`indexer.py:212`). Dedupe and call resolution run afterward and commit later (`indexer.py:213–222, 344–345`). A WAL reader in that window sees the post-file, pre-dedupe, pre-resolution state: duplicate type rows and call edges with null targets. `stale_files` compares file SHA-1s and stays clean, so `ci` can map a diff onto a half-built graph and report a false green. A crash in that window leaves the index there until the next `index` run. The document's claim that overlapping `ci` "waits for the writer" is also the wrong model: WAL readers do not wait; they read the last committed snapshot. The prior report logged this as a Nit about timestamps and `busy_timeout`; it is the load-bearing safety property for the CI gate and should be merged into that Major. The minimal fix is one `meta.index_state`/`generation` written in the data transaction, or one transaction for writes+dedupe+resolve — not a new artifact store.

### The gate's completeness checks are vacuous in `--diff` and `--depth 0` modes — Severity: Major
**Affected Scope:** §10 (381–390), §12 (441–448); `cli.py:556–610, 688–690, 758–759`; `ci.py:271–305`.

**Simplicity Rationale:** `--diff` accepts an arbitrary patch or stdin, but `stale_files` reads the working tree and compares it to the index (`ci.py:295–305`). If the working tree and index agree, the check is silent even when the patch describes a different revision; hunk line numbers are then mapped onto unrelated symbols. Separately, `--fail-on-affected` checks only the `affected` dict, so `--depth 0` and a removal-only diff exit 0 even when symbols were removed. The prior report's three-valued exit 2 would not fire in either case because `stale_files` is clean and the affected set is empty. The simple invariant is "the input's new side is the indexed side," checked at the boundary for normal, staged, patch, and stdin modes. That is smaller than the proposed `truncated`/`unresolved_callers`/`caps_hit` protocol, and it is a prerequisite for trusting that protocol.

### Parse failures are persisted as successful empty files — Severity: Major
**Affected Scope:** §11 (392–428), §12; `indexer.py:195–204, 229–243`.

**Simplicity Rationale:** When `parse_file` returns an error, the indexer still inserts the file, writes an empty symbol set, stores the new SHA-1, and counts it as indexed. The next incremental run sees the matching SHA-1 and skips the file forever. Search, impact, and `ci` then see a file with no symbols and can report "nothing affected." The document's testing strategy lists parser cases but no error budget, quarantine, or fail-closed behavior. Treating a parse failure as a successful empty file is a local workaround that turns an input-integrity failure into a permanent blind spot. The simpler rule is: a file with no parsed symbols is either genuinely empty (allowed) or failed (quarantined/retried, and the gate is indeterminate).

### The MCP surface has no stated trust boundary and exposes a network transport — Severity: Major
**Affected Scope:** §8 (279–284); README 62–63, 153–163; `cli.py:229–248`; `mcp_server.py`.

**Simplicity Rationale:** `mcp` accepts `--transport sse` and `--transport streamable-http`, but §8 only says each tool opens a short-lived SQLite connection and is "safe to run alongside an indexing process." It does not state the default binding, authentication, origin control, read-only access, or that repository content returned to an agent is untrusted and can carry prompt-injection. The README says "Nothing leaves the machine," which is true for stdio but not necessarily for a network transport. The prior blocker names "deployment and trust boundaries" generically; the concrete defect is the network transport and the false local-only claim. This is not a request to build an auth subsystem now — one paragraph and a stdio/localhost default are cheaper than retrofitting a boundary later.

### The vector layer's evidence is weaker than the first pass assumed — Severity: Major
**Affected Scope:** §5 (200–228), §11 (413–414), §12 (435–436); `eval.py:98–122`; `evals/ss13.json`.

**Simplicity Rationale:** Six of the seventeen gold questions are `mode: "symbol"`, and `run_eval` routes them through `query.find` even when `semantic=True` (`eval.py:106–107`). So 35% of the reported semantic score is lexical by construction. The "pure semantic 0.668 / 53%" baseline also has no code path in the shipped harness: `run_eval` only calls `hybrid_semantic_search`, which is the gated path; `semantic_hits` is not exposed by `eval` or the CLI. `recall_at_k` is a hit rate (any expected path in the top k), not recall. The document's "parity" is therefore not evidence that the layer helps, and the one natural-language example is not in the gold set. The first pass's "speculative subsystem" framing is slightly overstated — the layer is optional, lazy-imported, and already off by default — but its remedy is right in spirit. The simpler immediate action is to delete the unsupported numbers and label the layer experimental until a held-out NL-only set and a pure-vector eval mode exist; that mode is a few lines, not a new subsystem.

### Call-site-by-name matching is capped before the family filter, and duplicated — Severity: Major
**Affected Scope:** §9 step 5 (327–335), §10 step 3 (354–358); `ci.py:356–409`; `multi.py:261–313`; `ci.py:348–353` and `multi.py:252–258`.

**Simplicity Rationale:** `ci._callers_by_name` and `multi._call_sites` are near-identical: match a raw name, restrict to the owner's type family, cap the result. Both apply `LIMIT 2000`/`LIMIT 4000` in SQL *before* the family filter, so a common name like `process` can fill the candidate window with other families and drop real family callers even when fewer than 20/50 remain. They also carry separate `_owner_of`/`_owner` and LIKE-escaping helpers. The document presents the family restriction as what makes name matching honest; the limit placement undermines that claim. Extract one `call_sites_by_name(conn, path, name, family, limit)` helper and one `owner_of`, and apply the family filter in SQL. This is an internal-reuse finding the first pass missed entirely, and it is a stronger reason to change the code than the document's prose suggests.

### The reverse-dependency findings are right, but the proposed single function is an options-bag — Severity: Nit
**Affected Scope:** Prior report, "two reverse-dependency engines" (70–74); `query.py:405–445`; `ci.py:516–579`.

**Simplicity Rationale:** The first pass is correct that `query.impact` and `ci.expand` duplicate reverse traversal. But its remedy — "generalize one function with options (roots, test prefix, depth, limit, chunking)" — would produce a function with two output shapes (a tree vs. a flat dict), per-node queries vs. chunked queries, root propagation, test-prefix filtering, and symbol filling. That is a god-function, not a simplification. The actual shared primitive is the batched reverse-edge query by path set; extract that, and keep the two policies thin. This is a correction to the remedy, not to the diagnosis.

### `type_family`'s 200,000 cap is a constant standing in for a bounded query — Severity: Nit
**Affected Scope:** §9 (327–335); `query.py:85–111`.

**Simplicity Rationale:** The document justifies the 200,000 cap by the real families that the old 5,000 cap truncated. The code comment concedes the cap "only bounds memory" and loads the whole `inherits` table to build the descendant set. The family is only used to filter candidate callers, so a join or recursive CTE could filter without materializing the set, eliminating both the cap and the truncation risk. At current scale this is not urgent, but it is the same "constant as design" pattern the first pass criticized elsewhere, applied to a section it treated only as a cap.

## Corrections to the prior report

### The content-addressed index remedy is a YAGNI violation — Severity: Major (over-reach)
**Affected Scope:** Prior report, "An index is identified by a filesystem path…" (29–34).

**Simplicity Rationale:** The diagnosis is sound: the index has no recorded identity, `ci` cannot prove it describes the new side, and `stale_files` is a heuristic. But the remedy — a content-addressed artifact keyed by tree/schema/model, a read-only database published by atomic rename, and a catalog mapping `(repo, commit) -> artifact` — adds a catalog, GC policy, cold-cache base build, atomic-publish failure mode, a new migration, changed `--force` semantics, and a test matrix across artifact generations. The report itself lists those costs. At this scale, the simpler fix is to record the described tree/commit and an `index_state` in `meta`, written in the same transaction as the data; have `ci` refuse or return indeterminate when the diff's new side is not the described side; and keep `--base-rev` for the old side. The "one `git show` per file" cost is also overstated: `read_old_sources` skips added files and all-insertion files, so only files with deletions are fetched (`ci.py:248–268`). If two snapshots are ever needed, `git worktree` plus a second `.oracle` database is a smaller operational step than a content-addressed store.

### The Blocker remedy contradicts the duplication finding — Severity: Major (over-reach)
**Affected Scope:** Prior report, Blocker (17–21) and "README and ARCHITECTURE duplicate" (82–86).

**Simplicity Rationale:** The Blocker recommends adding a one-page overview — problem, users, questions, component/data-flow view, deployment and trust boundaries, non-goals — before §1. The later finding says README owns the overview and ARCHITECTURE should not duplicate it. Following both recommendations recreates the duplication the report condemns. The citation is also wrong: README 13–29 is "Why this exists" (motivation), not the users/component-flow/non-goals. Those are at README 1–10 (product and scale), 67–106 (what it indexes), 375–393 (module map), 395–423 (data model), and 426–467 (limitations/non-goals). The context failure itself stands as a Blocker; the remedy should be a short purpose/scope paragraph plus links, plus the genuinely missing trust boundary and invariants — not a restated overview.

### The "implementation decision log" finding is right in substance but over-broad in scope — Severity: Nit (over-reach)
**Affected Scope:** Prior report (23–27); ARCHITECTURE §1, §5, §10, §11.

**Simplicity Rationale:** The document opens by declaring that it records "the parts of DreamMaker that made the design non-obvious, and the algorithms that follow from them." §1's grammar notes are on that charter; moving them to a new `docs/parser-notes.md` would gut the one section the document promises and create a second owner. The genuinely wrong-altitude material is the numeric ranking table in §5, the step-by-step diff mechanics in §10 that restate code, and the test inventory in §11. The right fix is to state the charter and move or derive only the volatile sections, not to exile the parser notes.

### "README and ARCHITECTURE duplicate" is overstated as a Major — Severity: Nit (over-prioritized)
**Affected Scope:** Prior report (82–86).

**Simplicity Rationale:** A README and a design record will overlap on resolution order and limitations; that is normal and not automatically a defect. The actionable problem is drift — the scoring table is already wrong — and the absence of links between the two documents. The prior report has a separate finding for the drift, so the duplication finding should be downgraded and narrowed to "link the documents and delete the duplicated volatile tables," not "move the data model and limitations to one place."

### The parser build-vs-buy remedy is disproportionate — Severity: Nit (over-reach)
**Affected Scope:** Prior report (50–54); `pyproject.toml:6–8`.

**Simplicity Rationale:** The finding is fair: the document treats grammar quirks as fixed facts, and `tree-sitter-dm>=0.26` has no upper bound, so a grammar update can silently change node shapes. But "evaluate the `dreammaker` crate" implies a Rust sidecar and a second parser — the opposite of simplicity for a Python CLI. The actionable, small part is to pin the grammar (`>=0.26,<0.27` or a tested exact version) and add conformance tests for the documented node shapes. Lead with that; record the crate rejection in one sentence.

### The vector layer is not a "speculative subsystem" in architectural terms — Severity: Nit (overstatement)
**Affected Scope:** Prior report (56–61); `embed.py`; `context.py:112–119`.

**Simplicity Rationale:** The layer is isolated in `embed.py`, optional at install time, lazy-loaded, and off by default; it adds one branch in `context` and one in `search`. The prior report's cost list is accurate, but "subsystem" overstates the architectural footprint. The real defect is the unverifiable evaluation and the cache/partial-embed edges, not a sprawling second architecture. The remedy should be "delete the unsupported numbers and label it experimental" before "remove the layer"; removal remains a valid option, but it is not the only simple one.

## Confirmations with new evidence

- **Scoring-table drift is broader than reported.** Besides the `-20` vs `0` type score and the FTS bonus range, `hybrid_search` skips `find(query)` for multi-word queries without `/` (`query.py:227–228`), suppresses the FTS bonus on exact-name matches as well as path-token matches (`query.py:268`), and gives `+20` to vars and verbs (`query.py:262–267`). The document's table has no else branch and no exact-match suppression. `search_text` also truncates the body at 40,000 characters (`indexer.py:28`), so "FTS over body" is not full-body.
- **`_declared_type` re-parses the stored signature.** Confirmed (`resolve.py:300–317`). The parser already extracts declared types for locals via `_type_from_var_type` (`parser.py:737–756`); storing the declared type on the `var` row would remove the regex and make §4's claim true. This is an internal-reuse opportunity, not just a documentation error.
- **`estimate_tokens` is optimistic, and the first block can exceed the budget.** Confirmed (`context.py:13–15`). `_add` admits the first block even when it alone exceeds `max_tokens` because the drop is guarded by `and bundle.blocks` (`context.py:89–91`). The rendered headings, index, signatures, and fences are not counted, so the reported token count is lower than the artifact the caller receives.
- **Rename hashing is raw, but a normalized hash will not fix type renames.** Confirmed for procs (`multi.py:122–170`). For types, the hash may be empty for an implied survivor (see the first finding), so "add `body_norm_hash`" is necessary but not sufficient; the type body itself must first be computed from the right declaration.
- **`--fail-on-affected` ignores changed and removed symbols.** Confirmed (`cli.py:688–690, 758–759`). `--depth 0` makes the affected set empty by construction, so a removal-only run with the gate exits 0. This is a concrete case the prior report's "exits 1 only when affected is non-empty" implies but does not spell out.
- **Stale-index detection warns and continues.** Confirmed (`cli.py:597–610`). It is also vacuous for `--diff` (see the gate-mode finding), so the prior report's proposed exit 2 would not cover the patch-input workflow.
- **There are more than two duplicated graph helpers.** The two reverse-dependency engines are real, but `ci._callers_by_name` / `multi._call_sites`, `ci._owner_of` / `multi._owner`, and the two LIKE-escaping helpers are additional duplication the first pass did not reach.
- **The two documents are orphaned.** ARCHITECTURE has no link to README, and README has no link to ARCHITECTURE. The document's zero-link state means the missing context cannot be recovered by following a reference, which strengthens the Blocker while changing its remedy from "add an overview" to "link the owner."

## Bottom line

The document is not primarily too detailed; it is a detailed record of the wrong invariants. It assumes a path identifies one symbol, a span identifies one declaration, and a database file identifies one consistent index. The first two are false for procs/types, and the third is false during the index's post-commit window. The prior report attacked the symptoms — identity policy, stale checks, truncation — but its two largest remedies would add a catalog and a restated overview rather than state those invariants. The simplest path is: add a short purpose/scope/trust-boundary section with links; state the identity, span, and index-state invariants; fix the type-span seed policy and the post-transaction index state; and delete or derive the volatile tables and test inventory. The vector layer can stay as an optional experiment once its numbers are removed or made reproducible.
