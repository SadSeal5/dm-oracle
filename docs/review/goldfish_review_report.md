# Goldfish Annotated Review Report

**Target:** `docs/ARCHITECTURE.md` (`1-453`, full file)
**Findings source:** `docs/review/consolidated_review_report.md` (Stages 5–8)
**Resolution scope:** textual repair of the target document. Code-level defects are recorded as stated limitations and risks; changing the implementation is out of scope for this pass.

## Resolution Summary

| Category | Count |
| --- | --- |
| PROPOSE FIX | 36 |
| CONTEST | 0 (one sub-claim contested inside M11) |
| ESCALATE | 1 |
| DECLINE | 3 |

**Read this first:** one finding needs your knowledge rather than approval — M13-E, the measurement provenance of the evaluation numbers. It is listed first below.

**Edit blocks:** to keep 40 findings readable, precise replacement text lives in **Appendix A**, keyed E1–E15. Each finding's *Proposed Edit* names the block and the exact anchor lines. Nothing in the target has been modified yet.

---

## Escalations

### M13-E. The measurement corpora are not identifiable from the repository — Severity: Major
*   **Affected Scope:** [Lines 61-62](docs/ARCHITECTURE.md#L61-L62), [91](docs/ARCHITECTURE.md#L91), [109-111](docs/ARCHITECTURE.md#L109-L111), [206-207](docs/ARCHITECTURE.md#L206-L207), [222-228](docs/ARCHITECTURE.md#L222-L228), [427-428](docs/ARCHITECTURE.md#L427-L428)
*   **Discrepancy Description:** The document reports five measurements against implicitly different corpora ("a 7.5k-file fork", "a large SS13 fork", "a 1.25M-line codebase", "17 questions against a real fork") without naming any of them. The 6,857-define denominator does not reconcile with the 7,586-file / 20,539-define figure in `README.md`, so a reader cannot tell whether these are two forks or two metrics on one.
*   **Rationale:** No file in the repository identifies which fork, commit, or snapshot produced 6,857 defines, 34k bogus rows, 212k duplicate rows, 106k vectors, or the 17-question scores. `evals/ss13.json` identifies the question set, but not the corpus it was run against. The reviewer could not resolve this from anything readable; neither can the code.
*   **AI Suggestion:** **ESCALATE**
*   **Justification:** This is measurement provenance, not a documentation wording problem. Only you know which snapshot was measured and what the 6,857 figure counts (directives? unique names? one file set?). Guessing would put a false citation in the document, which is worse than the current unnamed corpus.
*   **Proposed Edit:** None until you answer. Three options:
    *   **Add the fact:** reply with the corpus identities (files/lines/commit) and what 6,857 counts; I add a "Measurement notes" block naming each.
    *   **Confirm no change:** I leave the numbers unqualified and record in §13 that the corpora are unidentified.
    *   **Discuss:** talk through which numbers are worth keeping at all.

---

## Prioritized Findings & AI Suggestions

### B1. No purpose, users, scope, or success criteria — Severity: Blocker
*   **Affected Scope:** [Lines 1-5](docs/ARCHITECTURE.md#L1-L5) and the absent front matter; [430-453](docs/ARCHITECTURE.md#L430-L453)
*   **Discrepancy Description:** The document opens with tree-sitter node types. It never states the product objective, the users (CLI, CI, MCP agent), what is in or out of scope, the data flow, or what "done" means. "Known gaps" lists limitations, not intentional non-goals. Success is a 17-question retrieval score only.
*   **Rationale:** The Zoom-Out Standard's §0 prerequisite fails: a fresh reader cannot determine what the system is for. `README.md` carries the motivation but the document neither restates nor links it.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** A human reader needs the purpose and the scope boundary before the grammar notes; this is not reviewer-satisfying padding. Following Stage 8, the fix does **not** restate the README — it states purpose, scope, invariants, components, and the trust boundary, and links the README for usage.
*   **Proposed Edit:**
    *   Location: after line 4, before `## 1. Grammar shape`.
    *   Change: insert **E1** (scope, readers, in/out of scope, component and data-flow table, the three invariants, trust boundary). Add a README link line to **E15**.

### B2. No systematic alternatives analysis — Severity: Blocker
*   **Affected Scope:** [200-207](docs/ARCHITECTURE.md#L200-L207), [286-292](docs/ARCHITECTURE.md#L286-L292); whole document
*   **Discrepancy Description:** Two alternatives are rejected in passing (merged multi-fork database, ANN index). There is no analysis for the parser, storage engine, MCP transport, context packer, diff strategy, or CI mapping. The ANN rejection has no measured alternative and no reversal threshold.
*   **Rationale:** The Feature Specification Standard's Alternatives Rule requires viable designs to be considered and rejected for documented reasons. Only the merged-database rejection meets it, and only in substance.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Each of these decisions is load-bearing and each has a real rejected counterpart. The section can be written from what the code and the existing prose already establish; no new measurement is claimed.
*   **Proposed Edit:**
    *   Location: new `## 12. Alternatives considered` before the current `## 12. Known gaps`; renumber the last section to `## 13`.
    *   Change: insert **E14** (seven decisions, each with options, chosen reason, and reversal trigger).

### B3. No risk register, and no security or scalability analysis — Severity: Blocker
*   **Affected Scope:** [Lines 430-453](docs/ARCHITECTURE.md#L430-L453)
*   **Discrepancy Description:** §12 is a flat list of ten limitations. Only two carry a mitigation; both are buried in other items' prose. It omits lossy type dedupe, duplicate proc identity, virtual-dispatch impact gaps, silent truncation, parse failures, WAL cache invalidation, index-read inconsistency, and MCP resource and security limits. Security is absent.
*   **Rationale:** The standard requires failure modes, security implications, scalability limits, and how each is mitigated. A limitation list without blast radius or residual risk cannot be acted on.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Converting the list to a table is mechanical; adding the omitted risks is the substance, and each is grounded in the code references already collected.
*   **Proposed Edit:**
    *   Location: replace lines 430-453 (the section retitled by E14).
    *   Change: **E13** — risk register with trigger, impact, mitigation, residual risk, and the test that would prove the mitigation; plus the security/scalability rows.

### B4. Virtual dispatch is stored only as a static base, so impact under-reports overrides — Severity: Blocker
*   **Affected Scope:** [Lines 157-166](docs/ARCHITECTURE.md#L157-L166), [337-390](docs/ARCHITECTURE.md#L337-L390)
*   **Discrepancy Description:** A virtual call stores one `callee_path` — the deepest common ancestor that defines the proc. `impact` and CI expansion query `callee_path = ?`, so changing a specific override does not traverse call sites that resolved to the base. The document asserts this is "what an impact analysis wants" with no evidence.
*   **Rationale:** For the headline feature this is a systematic false negative, not a rounding error.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** The code change (store the candidate override set) is out of scope here, and pretending otherwise would be dishonest. The document must stop claiming the static base is sufficient, state the approximation where the resolver is described, and carry it in the risk register with a measurement requirement.
*   **Proposed Edit:**
    *   Location: [162](docs/ARCHITECTURE.md#L162) and §10 step 4; plus a row in E13.
    *   Change: **E4b** replaces "which is what an impact analysis wants" with the approximation and its consequence; **E13** row "virtual dispatch".

### M1. Wrong altitude — algorithms, not an architecture — Severity: Major
*   **Affected Scope:** [§1](docs/ARCHITECTURE.md#L6-L92), [§5](docs/ARCHITECTURE.md#L183-L229), [§10](docs/ARCHITECTURE.md#L341-L373), [§11](docs/ARCHITECTURE.md#L392-L428)
*   **Discrepancy Description:** Node tables, a window function, scoring coefficients, a chars-per-token constant, BFS chunk sizes, and a test inventory carry the document. There is no component view, interface contract, data-ownership model, transaction boundary, error taxonomy, configuration or observability description.
*   **Rationale:** Details at this altitude rot and force document edits for ranking tweaks; the scoring table already drifted.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Stage 8 is right that §1 is inside the document's declared charter and must not be exiled. The fix is additive (component/data-flow view in E1) plus removal of the three volatile artefacts: the numeric scoring table (E5), the diff mechanics that restate code (E11 trims), and the test inventory (E12).
*   **Proposed Edit:**
    *   Location: E1 (insert), E5 (replace 183-198), E11, E12.
    *   Change: see blocks.

### M2. The data model is never defined and the schema is half-described — Severity: Major
*   **Affected Scope:** [Lines 202-203](docs/ARCHITECTURE.md#L202-L203), [232-238](docs/ARCHITECTURE.md#L232-L238), [263-277](docs/ARCHITECTURE.md#L263-L277), [347-350](docs/ARCHITECTURE.md#L347-L350), [367-373](docs/ARCHITECTURE.md#L367-L373)
*   **Discrepancy Description:** "Symbol" is never defined and its kinds are never enumerated. The scoring table uses `kind == proc` / `kind == type` while resolution outcomes include `#define` and `builtin`. `owner`, `member`, and `seed` are undefined. §7 documents versioning, FTS, and embeddings but never `symbols`, `calls`, or `files`.
*   **Rationale:** Without the entity and its identity rule, §§3, 5, 7, and 10 do not connect; `calls.callee_path` and `stale_files` arrive with no referent.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** The schema exists and is stable (`SCHEMA_VERSION = 5`); a compact table is cheap and removes the missing hinge. Symbol kinds are exactly four (`type`, `proc`, `var`, `verb`); defines and builtins are resolution outcomes, not symbol kinds.
*   **Proposed Edit:**
    *   Location: after line 105 (end of §2).
    *   Change: insert **E2** (entity definition, kinds, identity rules, table map).

### M3. Type identity is lossy, and the dedupe survivor can be an implied ancestor — Severity: Major
*   **Affected Scope:** [Lines 107-125](docs/ARCHITECTURE.md#L107-L125), [294-300](docs/ARCHITECTURE.md#L294-L300), [451-453](docs/ARCHITECTURE.md#L451-L453)
*   **Discrepancy Description:** §3 presents "keeps the largest declaration per path" as preserving the authored declaration. An implied ancestor carries the span of the entire nested declaration while its body is only direct `var` children, so a huge-span implied row can win; the survivor's `body_hash` can then be the SHA-1 of an empty string, `show` returns the whole subtree, and `diff` reports two forks as unchanged. A var default changed in a non-winning declaration is invisible; deleting the winner does not re-promote another declaration.
*   **Rationale:** This is a data-correctness defect, not a policy gap — the reason Stage 8 escalated it.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Rewriting §3 to describe the rule the code actually applies, plus naming the failure mode, is the only honest textual resolution. The structural fix (declaration rows + authored/direct-member-richness precedence) belongs to the code and is listed as a follow-up, not claimed as done.
*   **Proposed Edit:**
    *   Location: replace lines 107-124.
    *   Change: **E3**.

### M4. Canonical paths are not unique identities for procs — Severity: Major
*   **Affected Scope:** [Lines 93-105](docs/ARCHITECTURE.md#L93-L105), [107-124](docs/ARCHITECTURE.md#L107-L124)
*   **Discrepancy Description:** Only type rows are deduped. Multiple proc declarations at the same path are all retained: `get_symbol` returns every row, `multi.load_records` uses `setdefault` by id, `port` takes `ORDER BY id LIMIT 1`, and `impact` takes `hits[0]`. Results depend on insertion and discovery order.
*   **Rationale:** `show`, `diff`, `port`, and `impact` can operate on different definitions of the same proc.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** The document claims path normalization is total ("Everything is normalized to an absolute DM path"), which is true, and implies it yields identity, which is false. State the multiplicity and the selection order.
*   **Proposed Edit:**
    *   Location: [95-105](docs/ARCHITECTURE.md#L95-L105).
    *   Change: **E4c** — qualify "Everything is normalized", add the multiplicity paragraph.

### M5. CI hunk-to-symbol mapping is wrong in three directions — Severity: Major
*   **Affected Scope:** [Lines 337-379](docs/ARCHITECTURE.md#L337-L379)
*   **Discrepancy Description:** A hunk inside a member proc also selects the owner type (the type span covers its members), so `expand` seeds every member proc — up to 200 — and the 200-member cap then truncates silently. Conversely `_member_procs` selects only direct children, so a var default on `/obj/item` does not seed procs on `/obj/item/weapon` that read it. Calls in type-level var initializers have no enclosing proc and never enter expansion.
*   **Rationale:** Step 4's own rationale ("a var default is read by everything defined on that type") is false as implemented, and the over-selection can make the gate red for unrelated edits.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Replace the false rationale with the actual mapping rule and its two blind spots; both go into the risk register with tests.
*   **Proposed Edit:**
    *   Location: lines 347-350 and 367-373.
    *   Change: **E11a** (mapping rule) and **E11b** (expansion rule).

### M6. Correctness is silently bounded by undocumented caps, and the gate can pass on an incomplete report — Severity: Major
*   **Affected Scope:** [Lines 327-390](docs/ARCHITECTURE.md#L327-L390)
*   **Discrepancy Description:** Only the 200,000 family cap is documented. Removed symbols cap at 200, callers at 20 per removed symbol after scanning 2,000 rows, member procs at 200, affected symbols at 300 by default, port call sites at 50 after 4,000 rows, test suggestions at 10. None is exposed as a `truncated` flag. `--fail-on-affected` checks only the downstream `affected` set, so a removal-only change exits 0.
*   **Rationale:** A cap that is not reported reads as "nothing else was affected".
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** The caps are verifiable constants; put them in one table and state the gate's coverage. Exposing a `truncated` flag is a code change and is listed as follow-up.
*   **Proposed Edit:**
    *   Location: after line 382; plus E13 rows.
    *   Change: **E11c** (caps table + gate coverage).

### M7. The gate's completeness checks are vacuous in `--diff` and `--depth 0` modes — Severity: Major
*   **Affected Scope:** [Lines 381-390](docs/ARCHITECTURE.md#L381-L390), [441-448](docs/ARCHITECTURE.md#L441-L448)
*   **Discrepancy Description:** `--diff`/stdin accepts an arbitrary patch, but staleness compares the working tree to the index; if they agree, the check is silent even when the patch describes another revision. `--depth 0` makes the affected set empty by construction, so a removal-only run exits 0.
*   **Rationale:** Any completeness protocol added later inherits these holes; the input contract must come first.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** State the contract the tool actually needs — "the diff's new side must be the indexed side" — and say that it is not enforced for patch input.
*   **Proposed Edit:**
    *   Location: replace lines 381-382 and 441-444.
    *   Change: **E11d**.

### M8. Parse failures are persisted as successful empty files — Severity: Major
*   **Affected Scope:** [Lines 392-428](docs/ARCHITECTURE.md#L392-L428)
*   **Discrepancy Description:** On `parsed.error` the indexer still inserts the file, writes an empty symbol set, stores the new SHA-1, and counts it as indexed. Incremental runs then skip it forever; search, impact, and CI see a file with no symbols.
*   **Rationale:** An input-integrity failure becomes a permanent blind spot with exit code 0.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** The behavior is real and absent from the document. Record it as a known behavior and a high risk with the required fix (quarantine, never replace a good entry), without claiming it is already handled.
*   **Proposed Edit:**
    *   Location: **E13** row "parse failure"; **E12** adds the missing test obligation.
    *   Change: see blocks.

### M9. The index has a committed intermediate state that readers can see — Severity: Major
*   **Affected Scope:** [Lines 251-277](docs/ARCHITECTURE.md#L251-L277), [281-284](docs/ARCHITECTURE.md#L281-L284)
*   **Discrepancy Description:** File writes commit at the end of one transaction; dedupe and call resolution commit later. A WAL reader in that window sees duplicate type rows and null-target call edges. `stale_files` compares SHA-1s and stays clean, so `ci` can map a diff onto a half-built graph.
*   **Rationale:** This is the load-bearing safety property behind "safe to run alongside an indexing process".
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** The document's mechanism claim ("waits for the writer") is factually wrong for WAL readers, and the consistency claim is false. Replace both with what the system actually guarantees.
*   **Proposed Edit:**
    *   Location: lines 259-261 and 281-284.
    *   Change: **E8b** and **E9**.

### M10. Embedding cache invalidation and partial-embed semantics are unsound — Severity: Major
*   **Affected Scope:** [Lines 273-277](docs/ARCHITECTURE.md#L273-L277)
*   **Discrepancy Description:** The matrix cache is keyed by database path, main-file mtime, and model name. Under WAL the main file's mtime lags commits until checkpoint, so a long-lived server can serve stale vectors; rowid reuse can map a vector to a different symbol. The cache is unbounded. `embed --limit` can leave old-model vectors in place while `meta.embedding_model` names the new model.
*   **Rationale:** "A re-index or re-embed invalidates it" is not true across processes.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Replace the invalidation claim with the actual key and its failure mode; state the partial-embed consequence. A generation counter is the code fix, listed as follow-up.
*   **Proposed Edit:**
    *   Location: lines 276-277.
    *   Change: **E8c**.

### M11. The preprocessor model is incomplete (`#define`, `#undef`, order, `#if` scope) — Severity: Major
*   **Affected Scope:** [Lines 55-67](docs/ARCHITECTURE.md#L55-L67), [430-434](docs/ARCHITECTURE.md#L430-L434)
*   **Discrepancy Description:** Defines are stored as `(name, value, line)`. There is no `#undef`, no directive order, no redefinition semantics, and no active-conditional tracking; all `#if` branches are indexed. The resolver checks the caller chain and global proc before defines, so a function-like macro can be shadowed by a proc.
*   **Rationale:** The index models the union of mutually exclusive configurations, producing `ambiguous` resolutions and impact sets that include code absent from the configuration under test.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** State the model and its cost. **One sub-claim is contested, not fixed:** the reviewer's reading that the commented-out-define guarantee may not cover line comments. It does — `_DEFINE_LINE` is anchored at line start and a directive cannot begin after `//`; `_blank_block_comments` documents exactly that (`oracle/parser.py:594-601`). I add one clause making that reasoning explicit rather than changing behavior.
*   **Proposed Edit:**
    *   Location: lines 64-67; **E13** row "conditional union".
    *   Change: **E11e** clarifies the line-comment case; risk row added.

### M12. Rename detection is unsound for both procs and types — Severity: Major
*   **Affected Scope:** [Lines 302-314](docs/ARCHITECTURE.md#L302-L314)
*   **Discrepancy Description:** Pairing keys on `(kind, body_hash)` with uniqueness. For procs the hash is raw text, so any reformat breaks the pair; the document calls this intentional. For types the hash covers only direct vars, so two types with identical var bodies but different member procs can be paired as a rename, and `port` follows the wrong target.
*   **Rationale:** "Intentional for porting" is true for divergence reporting and false for identity; the two jobs need different values.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Reframe the raw hash as a cost with a stated failure, not a design goal, and state the type-pairing hazard.
*   **Proposed Edit:**
    *   Location: lines 296-300 and 312-314.
    *   Change: **E10a**.

### M13. Retrieval and vector evidence is too small, partly lexical, and not reproducible — Severity: Major
*   **Affected Scope:** [Lines 200-228](docs/ARCHITECTURE.md#L200-L228), [413-414](docs/ARCHITECTURE.md#L413-L414), [427-428](docs/ARCHITECTURE.md#L427-L428)
*   **Discrepancy Description:** 17 questions on one fork, used to choose the gate and to report its score. Six are `mode: "symbol"` and route through `find` even when semantic is requested. The pure-semantic baseline has no code path in the shipped harness. `recall_at_k` is a hit rate, not recall. One question moves top-1 by 5.9 points. Metric labels drift (94% is both recall@5 and top-1).
*   **Rationale:** The gate's justification is not reproducible from the repository.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Label the metrics, drop the unreproducible baseline claim, state the symbol-mode leak and the missing pure-vector mode, and label the layer experimental. Do not delete the layer — Stage 8 showed it is isolated, optional, and already off by default.
*   **Proposed Edit:**
    *   Location: replace lines 202-228.
    *   Change: **E6**. Corpus identity handled separately as **M13-E**.

### M14. Performance and capacity claims are unbacked — Severity: Major
*   **Affected Scope:** [Lines 200-207](docs/ARCHITECTURE.md#L200-L207), [244-247](docs/ARCHITECTURE.md#L244-L247), [327-335](docs/ARCHITECTURE.md#L327-L335)
*   **Discrepancy Description:** "~110 MB and ~10 ms per query" has no hardware, snapshot, warm/cold distinction, percentile, or peak RSS. The matrix alone is ~104 MiB; the loader also keeps an unbounded copy. A semantic query constructs an `Embedder`, so 10 ms likely covers only the matmul. The family walk has no time or memory budget.
*   **Rationale:** "Beats maintaining an ANN index" is an architectural judgment, not a measurement, and it has a reversal point.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Keep the decision, scope it to the measured size, and state the reversal trigger. A benchmark appendix is a follow-up, not something I can invent.
*   **Proposed Edit:**
    *   Location: lines 206-207 and 333-335.
    *   Change: **E6** and **E10b**.

### M15. MCP has no trust boundary, no interface, and no resource limits — Severity: Major
*   **Affected Scope:** [Lines 279-285](docs/ARCHITECTURE.md#L279-L285)
*   **Discrepancy Description:** The registered tools are never listed; only `oracle_context` is named. `--transport sse` and `--transport streamable-http` expose the read API with no stated binding, authentication, origin control, or read-only guarantee. Tool inputs (`limit`, `budget`, `depth`, FTS text) have no server-side bounds. Returned source is untrusted content sent to an LLM.
*   **Rationale:** This is the document's only public interface section and it contains no interface.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** The tool list, defaults, and transports are all facts in `mcp_server.py` / `cli.py`. Document them, state the trust boundary, and stop claiming "safe" on the strength of SQLite locking alone.
*   **Proposed Edit:**
    *   Location: replace lines 279-284.
    *   Change: **E9**.

### M16. The context token budget is optimistic and can be exceeded — Severity: Major
*   **Affected Scope:** [Lines 230-249](docs/ARCHITECTURE.md#L230-L249)
*   **Discrepancy Description:** `estimate_tokens` divides by 3.6 and calls this conservative; dense code commonly tokenizes below 3.6 chars/token, so it undercounts. The first block is emitted even when it alone exceeds the budget. The count excludes headings, index entries, signatures, and fences.
*   **Rationale:** Callers size their context window from this number.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** State the ratio as an uncalibrated estimate with its direction of error, and state the first-block exception so callers can compensate.
*   **Proposed Edit:**
    *   Location: replace lines 230-249.
    *   Change: **E7**.

### M17. Duplicated graph helpers, with the cap applied before the family filter — Severity: Major
*   **Affected Scope:** [Lines 327-335](docs/ARCHITECTURE.md#L327-L335), [354-358](docs/ARCHITECTURE.md#L354-L358), [367-373](docs/ARCHITECTURE.md#L367-L373)
*   **Discrepancy Description:** `query.impact` and `ci.expand` both implement reverse traversal; `ci._callers_by_name` and `multi._call_sites` are near-identical, as are the owner and LIKE-escaping helpers. Both name matchers apply `LIMIT` in SQL before the family filter, so a common name can fill the window with other families and drop real callers. `type_family` materializes the whole descendant set under a 200,000 cap.
*   **Rationale:** The family restriction is presented as what makes name matching honest; the limit placement undermines it.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Correct the claim ("the family filter is applied after a 2,000/4,000-row candidate cap") and record the duplication as a maintenance risk. Stage 8 rejected the god-function remedy; the document says "shared primitive, thin policies" instead of promising one unified function.
*   **Proposed Edit:**
    *   Location: lines 329-335.
    *   Change: **E10b**.

### M18. The parser dependency is unpinned and the build-vs-buy decision is unrecorded — Severity: Major
*   **Affected Scope:** [Lines 27-47](docs/ARCHITECTURE.md#L27-L47), [55-67](docs/ARCHITECTURE.md#L55-L67)
*   **Discrepancy Description:** Grammar quirks are treated as fixed facts and compensated for, but `tree-sitter-dm>=0.26` has no upper bound, so a grammar update can silently change node shapes. SpacemanDMM's own `dreammaker` crate is never evaluated.
*   **Rationale:** The compensation code is a contract with a specific grammar version, and the contract is not stated.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** State the tested version and what is version-dependent; record the crate as not adopted because it would add a Rust sidecar to a Python CLI. Pinning is an accompanying `pyproject.toml` change, not a text edit.
*   **Proposed Edit:**
    *   Location: line 8; plus **E14** parser entry.
    *   Change: **E15b** adds the pin sentence; E14 records the rejection.

### M19. Resolution and ranking are not reproducible from the text — Severity: Major
*   **Affected Scope:** [Lines 126-142](docs/ARCHITECTURE.md#L126-L142), [183-220](docs/ARCHITECTURE.md#L183-L220)
*   **Discrepancy Description:** The ladder omits `unresolved` though it is a first-class outcome; `file-local / unique` is undefined; inputs are unglossed; `".." / "."` are lumped. In the scoring block `m` is undefined, the FTS bonus is a range with no formula, and no weight is tied to anything.
*   **Rationale:** A reader can describe the ranking but cannot predict or safely change it.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Complete the ladder and replace the coefficient table with the ordered preferences plus a pointer to the implementing function.
*   **Proposed Edit:**
    *   Location: replace lines 126-142 and 183-198.
    *   Change: **E4a** and **E5**.

### M20. Testing strategy is a coverage inventory; test suggestions are unmeasured — Severity: Major
*   **Affected Scope:** [Lines 374-379](docs/ARCHITECTURE.md#L374-L379), [392-428](docs/ARCHITECTURE.md#L392-L428)
*   **Discrepancy Description:** No runner, command, fixture location, or CI definition, and no mapping from bullets to modules. Suggestions come from a global FTS search whosetop 30 hits are filtered to the test prefix, so a relevant test outside that window is missed; no precision/recall is reported.
*   **Rationale:** A new contributor cannot run the suite; a CI report can recommend the wrong tests.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Collapse the inventory into what a reader needs (how to run, where fixtures live, what the eval checks) and state the suggestion heuristic's limits.
*   **Proposed Edit:**
    *   Location: replace lines 392-428.
    *   Change: **E12**.

### M21. Domain vocabulary is undefined and "fork" is overloaded — Severity: Major
*   **Affected Scope:** [Lines 3](docs/ARCHITECTURE.md#L3), [8](docs/ARCHITECTURE.md#L8), [61](docs/ARCHITECTURE.md#L61), [91](docs/ARCHITECTURE.md#L91), [202-207](docs/ARCHITECTURE.md#L202-L207), [281](docs/ARCHITECTURE.md#L281), [344](docs/ARCHITECTURE.md#L344), [436](docs/ARCHITECTURE.md#L436)
*   **Discrepancy Description:** DreamMaker, BYOND, SS13, `.dm`, SpacemanDMM, model2vec, ANN, MRR, and MCP are used as if known. "DreamMaker" in the opening implies it is the system being designed. "Fork" means both a codebase copy and one of two indexes.
*   **Rationale:** A naive reader cannot follow §1 or §9 without external knowledge the document does not supply.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** A short glossary in front matter plus disambiguating "fork" costs six lines and removes a class of confusion.
*   **Proposed Edit:**
    *   Location: **E1** glossary block; line 286 for "fork".
    *   Change: see E1; **E10c** disambiguates `fork` at first use in §9.

### M22. Documented behaviors drift from the implementation, including a §1 self-contradiction — Severity: Major
*   **Affected Scope:** [Lines 29-47](docs/ARCHITECTURE.md#L29-L47), [152](docs/ARCHITECTURE.md#L152), [172](docs/ARCHITECTURE.md#L172), [183-198](docs/ARCHITECTURE.md#L183-L198), [241-242](docs/ARCHITECTURE.md#L241-L242)
*   **Discrepancy Description:** §1 says both nodes of `/obj/item` are real declarations (34-35) and that the outer node is skipped (45-47) — they cannot both hold. The scoring table gives type `-20` where code gives `0`; the FTS bonus is `-max(0, 40 − 2·rank)`; vars and verbs get `+20`; the bonus is suppressed on exact names too; `find(query)` only runs when the query has `/` or has no spaces; the FTS body is truncated at 40,000 characters. §4 says type-level var types come from `var_type`; the resolver re-parses the signature.
*   **Rationale:** A design record that is the authority for a fresh session cannot silently disagree with the code.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Every correction is verifiable against the files cited. The §1 contradiction is resolved by the rule the code applies.
*   **Proposed Edit:**
    *   Location: lines 34-35, 45-47, 152, 172, 183-198.
    *   Change: **E3b**, **E4b**, **E5**.

### M23. Structure and single-source-of-truth problems — Severity: Major
*   **Affected Scope:** whole document; [355-358](docs/ARCHITECTURE.md#L355-L358), [361-366](docs/ARCHITECTURE.md#L361-L366), [384-390](docs/ARCHITECTURE.md#L384-L390), [445-450](docs/ARCHITECTURE.md#L445-L450)
*   **Discrepancy Description:** Alternatives sit inside §9; testing precedes risks. The surviving-file limitation is stated three times in different wording, and the depth-1 rule twice. There are zero links in 453 lines: no README link, no upstream repository, no module path, no TOC. The README and this document duplicate the data model and limitations, and have drifted.
*   **Rationale:** Repetition desyncs; zero links means the missing context cannot be recovered by following a reference.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Deduplicate to one canonical statement next to `--base-rev`, add links and a TOC, and place alternatives before risks (E14). Following Stage 8, duplication with the README is treated as a linking problem, not as a reason to move the data model.
*   **Proposed Edit:**
    *   Location: delete 384-390; collapse 445-450; add TOC and links.
    *   Change: **E15** (TOC, links, metadata), **E11d** (keep one statement), **E14** (order).

---

## Nits

### N1. Code fences lack language tags — Severity: Nit
*   **Affected Scope:** [97-102](docs/ARCHITECTURE.md#L97-L102), [130-142](docs/ARCHITECTURE.md#L130-L142), [185-194](docs/ARCHITECTURE.md#L185-L194)
*   **Discrepancy Description:** Only the SQL block at 113 is tagged; the path table, ladder, and scoring block render unhighlighted. *(structural)*
*   **Rationale:** `text`/`diagram` tags make these distinguishable from real SQL.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Zero-risk, improves machine handling.
*   **Proposed Edit:** Location: the three openers. Change: **E15c**.

### N2. Code spans depend on a trailing space that Markdown strips — Severity: Nit
*   **Affected Scope:** [Lines 344-346](docs/ARCHITECTURE.md#L344-L346)
*   **Discrepancy Description:** `` `--- ` `` and `` `+++ ` `` rely on a space CommonMark strips, so the distinction the text describes is invisible. *(structural)*
*   **Rationale:** The rule is about the prefix including its space.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Reword to `---` plus one space, which cannot be stripped.
*   **Proposed Edit:** Location: line 344. Change: **E11d** includes the rewording.

### N3. Hand-maintained numeric headings — Severity: Nit
*   **Affected Scope:** [6](docs/ARCHITECTURE.md#L6), [93](docs/ARCHITECTURE.md#L93), [107](docs/ARCHITECTURE.md#L107), [125](docs/ARCHITECTURE.md#L125), [168](docs/ARCHITECTURE.md#L168), [230](docs/ARCHITECTURE.md#L230), [251](docs/ARCHITECTURE.md#L251), [279](docs/ARCHITECTURE.md#L279), [286](docs/ARCHITECTURE.md#L286), [337](docs/ARCHITECTURE.md#L337), [392](docs/ARCHITECTURE.md#L392), [430](docs/ARCHITECTURE.md#L430)
*   **Discrepancy Description:** Numbers are manual and unlinked from any generator; a new section forces a renumber. *(structural)*
*   **Rationale:** Latent hazard, no live defect today.
*   *****AI Suggestion:*** **DECLINE**
*   **Justification:** The numbers aid navigation and the document has no intra-document references to break. Renumbering churns every heading for no reader benefit, and E14 already requires one renumber. Keep the numbers.

### N4. No document metadata — Severity: Nit
*   **Affected Scope:** [Lines 1-4](docs/ARCHITECTURE.md#L1-L4)
*   **Discrepancy Description:** No status, version, owning component, or last-validated date, so staleness against the code cannot be checked. *(structural)*
*   **Rationale:** The document's authority is "the non-obvious parts", which ages.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Two lines, and it creates the place where M22-style drift gets caught.
*   **Proposed Edit:** Location: after line 1. Change: **E15a**.

### N5. Missing units and coined terms — Severity: Nit
*   **Affected Scope:** [188](docs/ARCHITECTURE.md#L188), [239](docs/ARCHITECTURE.md#L239), [259](docs/ARCHITECTURE.md#L259), [269](docs/ARCHITECTURE.md#L269), [373](docs/ARCHITECTURE.md#L373)
*   **Discrepancy Description:** `busy_timeout = 5000` omits ms; "external-content-free" is a coined term; `m` is undefined; "count drops" is vague; "test prefix" appears before it is named. *(style, comprehension)*
*   **Rationale:** Each is a one-clause fix in a sentence that is already being rewritten.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Folded into the section rewrites; no separate edit needed.
*   **Proposed Edit:** Location: lines as listed. Change: **E5**, **E7**, **E8a**, **E11b** cover all five.

### N6. Absolute quantifiers and subjective adjectives — Severity: Nit
*   **Affected Scope:** [8](docs/ARCHITECTURE.md#L8), [47](docs/ARCHITECTURE.md#L47), [73](docs/ARCHITECTURE.md#L73), [91](docs/ARCHITECTURE.md#L91), [95](docs/ARCHITECTURE.md#L95), [305](docs/ARCHITECTURE.md#L305), [327](docs/ARCHITECTURE.md#L327), [409](docs/ARCHITECTURE.md#L409)
*   **Discrepancy Description:** "permissive", "every declaration", "the main source", "bogus", "Everything is normalized", "useless", "the interesting one", "a readable ValueError" overreach or editorialize. *(style)*
*   **Rationale:** These are the claims a skeptical reader tests first.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Each is a word-level replacement already inside an edit block; no new structure.
*   **Proposed Edit:** Location: lines as listed. Change: **E4c**, **E10c**, **E15b**, **E15d**.

### N7. First/second-person drift — Severity: Nit
*   **Affected Scope:** [162](docs/ARCHITECTURE.md#L162), [297-298](docs/ARCHITECTURE.md#L297-L298), [316](docs/ARCHITECTURE.md#L316)
*   **Discrepancy Description:** "where you want to see divergence", "what happens if I copy this symbol over?", "what an impact analysis wants" in otherwise impersonal prose. *(style)*
*   **Rationale:** Reads as commentary rather than specification.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Converted inside the rewrites.
*   **Proposed Edit:** Location: lines as listed. Change: **E4b**, **E10a**, **E10c**.

### N8. Library changelog note in a design document — Severity: Nit
*   **Affected Scope:** [Lines 281-282](docs/ARCHITECTURE.md#L281-L282)
*   **Discrepancy Description:** "(mcp 2.x; `FastMCP` was renamed)" is upstream release trivia; no reader decision depends on it. *(style)*
*   **Rationale:** The dependency floor belongs in `pyproject.toml` (already `mcp>=2`).
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Deleted as part of the §8 rewrite.
*   **Proposed Edit:** Location: line 281. Change: **E9**.

### N9. `port` scope caveat filed under the wrong heading — Severity: Nit
*   **Affected Scope:** [Lines 316](docs/ARCHITECTURE.md#L316), [440](docs/ARCHITECTURE.md#L440)
*   **Discrepancy Description:** "`port` copies nothing; it reports" is the most load-bearing expectation-setter for the feature and sits in Known gaps, 120 lines after the feature. *(style)*
*   **Rationale:** A reader deciding whether to use `port` needs it where `port` is described.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Move the sentence into the `port` paragraph; leave a pointer in the risk register.
*   **Proposed Edit:** Location: line 316. Change: **E10c**; §13 row keeps "manual application".

### N10. "Largest declaration wins" has no stated rationale — Severity: Nit
*   **Affected Scope:** [Lines 109-120](docs/ARCHITECTURE.md#L109-L120)
*   **Discrepancy Description:** Why the largest, and which direction the `id` tiebreak runs, is unstated; the next paragraph's "deduped per file" invites confusion with per-path dedupe. *(comprehension)*
*   **Rationale:** The rule is being replaced anyway.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** E3 states the comparison key and its failure mode explicitly.
*   **Proposed Edit:** Location: lines 109-120. Change: **E3**.

### N11. The builtin-var table is not enumerated — Severity: Nit
*   **Affected Scope:** [Line 153](docs/ARCHITECTURE.md#L153)
*   **Discrepancy Description:** Where the builtin list lives, what each name maps to, and whether it is extensible are unstated, though the branch makes member resolution possible. *(comprehension)*
*   **Rationale:** The list is a small internal table; naming its location is enough.
*   *****AI Suggestion:*** **DECLINE**
*   **Justification:** The full table belongs in code, and a partial enumeration in prose would drift. E4a adds the pointer ("the builtin table in `oracle/resolve.py`") which resolves the comprehension gap without duplicating data.

### N12. The family-walk bound sentence is self-cancelling — Severity: Nit
*   **Affected Scope:** [Lines 332-335](docs/ARCHITECTURE.md#L332-L335)
*   **Discrepancy Description:** "its only bound is memory; the cap is 200,000" names a bound and then a cap, and never says what happens at the cap. *(comprehension)*
*   **Rationale:** Truncation at the cap changed real results before.
*   *****AI Suggestion:*** **PROPOSE FIX**
*   **Justification:** Say the family is materialized, the cap exists, and hitting it is silent today.
*   **Proposed Edit:** Location: lines 332-335. Change: **E10b**.

---

## Appendix A — Proposed Edit Blocks

Anchors are exact strings from the current file. Each block is independent except where noted.

### E1 — insert a front section after line 4

```markdown
## 0. Scope, components, invariants

`dm-oracle` indexes a BYOND/DreamMaker repository into a local SQLite database
and answers four questions: where is a symbol, who calls it, what breaks if it
changes, and what does an agent need to read to change it safely. It ships as a
CLI, a CI gate and an MCP server.

**Readers.** Maintainers of the indexer and of the three consumers above.
Installation and command usage live in [README.md](../README.md); this document
records the design decisions and the invariants the code depends on.

**In scope.** Parsing, path normalization, resolution, retrieval, context
packing, storage, the MCP surface, cross-fork comparison, diff-driven impact.

**Out of scope.** Executing or type-checking DM, compiling the game,
semantic refactoring, and applying patches (`port` reports; it does not write).

**Vocabulary.** *DM* / *DreamMaker* is BYOND's language; `.dm` is its source
file. An *SS13 fork* is a downstream copy of a Space Station 13 codebase.
*tree-sitter-dm* is SpacemanDMM's grammar. *MCP* is the Model Context
Protocol. *MRR* is mean reciprocal rank. *ANN* is approximate nearest
neighbour.

### Components and data flow

| module | role |
| --- | --- |
| `parser.py` | source → `ParsedSymbol` / `ParsedCall` / inherit / defines |
| `indexer.py` | walk files, parse, write rows, dedupe, resolve calls |
| `resolve.py` | `callee_raw` + caller context → target path and resolution kind |
| `store.py` | schema, transactions, FTS, deletion |
| `query.py` | find / search / hybrid ranking / callers / impact |
| `context.py` | seeds → token-budgeted bundle |
| `embed.py` | optional static embeddings and the gated semantic path |
| `ci.py` | diff → changed / removed / affected / suggested tests |
| `multi.py` | two indexes → diff, rename pairing, port report |
| `mcp_server.py` | the same query layer over MCP |
| `cli.py` | Typer surface for all of the above |

```
.dm files ──parse──> symbols, calls, inherits, defines
                          │
                          ├─resolve──> calls.callee_path + resolution kind
                          └─index───> SQLite (<repo>/.oracle/oracle.db)
                                          │
             query / context / ci / multi / mcp
```

### Invariants

Three assumptions carry most of the design. Each has a known failure mode,
recorded as a risk in §13:

1. **Identity is by path.** Every declaration normalizes to one absolute DM
   path. A path can map to more than one row: type declarations are collapsed
   to one representative (§4) and proc declarations are not collapsed at all.
2. **A span may cover more than one declaration.** A type's span includes its
   member procs, so a hunk inside a member also selects the type (§11).
3. **An index is one mutable database.** No (repo, revision) identity is
   recorded, so the change-impact gate can only warn when the index does not
   describe the diff's new side (§11).

### Trust boundary

The index contains untrusted repository content. Source text, doc comments and
signatures are returned verbatim, including to a language model through
`oracle_context`: treat every returned string as data, never as an instruction.
The default MCP transport is stdio on the local machine. `--transport sse` and
`--transport streamable-http` expose the same read API over the network with no
authentication; use them only inside a trusted network.
```

### E2 — insert after line 105 (end of §2)

```markdown
### Data model

A **symbol** is one indexed declaration. There are four kinds: `type`, `proc`,
`var`, `verb`. Defines are rows in `defines`, not symbols; `define` and
`builtin` appear only as call *resolution* outcomes. `owner` means the type a
symbol is declared on (`symbols.parent`); `member` means a symbol whose owner
is the type in question; `seed` means a symbol the impact walk starts from.

| table | holds | deleted with |
| --- | --- | --- |
| `files` | path (unique), LOC, SHA-1, mtime | — |
| `symbols` | kind, path, name, parent, signature, span, flags, doc, `body_hash` | `file_id` cascade |
| `calls` | caller id, file, `callee_raw`, `callee_path`, resolution, kind, line, col | caller or file cascade |
| `inherits` | child, parent, explicit flag | `file_id` cascade |
| `defines` | name, value, line | `file_id` cascade |
| `params` / `locals` | proc path, name, type, position/line | `file_id` cascade |
| `embeddings` | symbol id, model, dim, vector | symbol cascade |
| `symbols_fts` | path, name, signature, doc, body | explicit rowid delete |

`symbols.path` is **not** unique; `files.path` is. That asymmetry is the root
of the identity findings below.
```

### E3 — replace lines 109-124

```markdown
`/obj/item/foo` re-declares `/obj/item` every time. A 1.25M-line codebase
produces ~212k duplicate type rows for ~41k distinct types. After indexing, a
window function keeps one declaration per path:

```sql
ROW_NUMBER() OVER (PARTITION BY path ORDER BY (end_byte - start_byte) DESC, id)
```

and deletes the rest, including their FTS rows. The comparison key is span
length, then ascending row id.

Span length is a proxy for "the declaration that contains the most", and it is
not the same as "the declaration someone wrote". The parser also emits an
implied symbol for each intermediate segment of a nested path, and that
symbol's span is the whole nested declaration. A long `/obj/item/weapon/sword`
block therefore gives its `/obj/item` ancestor a larger span than a real
`/obj/item` block. When that happens the survivor's `body_hash` is the SHA-1 of
an empty body, `show` returns the nested subtree, and a cross-fork diff sees the
type as unchanged. Deleting the winning file does not re-promote a discarded
declaration, because unchanged files are skipped. Choosing the authored
declaration (direct-member count, then explicit `parent_type`, then span) is
the fix; it is not implemented.

Inheritance declarations are deduped per file with `MIN(id) GROUP BY file_id,
child, parent`: keeping one edge per file lets `delete_file` remove exactly the
edges that file owned without erasing a declaration made elsewhere.

A type's body is captured from its direct `var_definition` / `var_assignment`
children. There is no `block` node for types, and including nested procs would
duplicate the whole subtree under every ancestor.
```

### E4 — §2, §4

**E4a** — replace lines 126-142:

```markdown
## 4. Resolution

Inputs: `callee_raw` (the source text of the callee), `caller_path` (the path
of the enclosing proc), `file_id` (the file the call was written in; `from .`
imports and file-local procs depend on it).

```text
exact path?           → exact
".."                  → same proc on parent type
"."                   → current proc
"/..."?               → type / declared / exact
"receiver.name"?      → infer receiver type, walk ancestors
bare name?            → caller type chain (implicit src)
                      → /proc/name
                      → #define  (macro)
                      → builtin
                      → file-local to the caller's file
                      → unique across the index
                      → common ancestor of candidates (virtual)
                      → ambiguous
                      → unresolved (null target)
```

`ambiguous` means several equally good candidates remain; `unresolved` means
none was found. Both are stored, and both are counted in `oracle stats`.

### Receiver inference

`_infer_receiver` resolves a dot-chain left to right:

1. `src` → caller's owner type.
2. `usr` → `/mob`.
3. parameter of the caller proc → declared type from `params`.
4. local variable in the caller proc → declared type from `locals`.
5. type-level var on the caller's ancestor chain. The declared type is re-read
   from the stored signature; it is not a separate column.
6. builtin var (`client`, `loc`, `contents`, …) — the table in
   `oracle/resolve.py`.

Then `name` is looked up on that type and its ancestors.
```

**E4b** — replace lines 162 and 152:

- line 162 `of the virtual call, which is what an impact analysis wants.` →
  `of the virtual call. The override set is not stored, so a change to a
  specific override does not traverse call sites that resolved to the base;
  impact analysis therefore under-reports virtual overrides (see §13).`
- line 152 `5. type-level var on the caller's ancestor chain → declared type from `var_type`.` is
  already handled by E4a.

**E4c** — replace line 95:

`Everything is normalized to an absolute DM path:` →
`Every declaration is normalized to one absolute DM path. That normalization is
total; it is not an identity guarantee — see the data model above and §13.`

### E5 — replace lines 183-198

```text
Ranking is four ordered preferences, lower is better:

1. an exact name match beats everything else;
2. matching more path segments beats matching fewer;
3. a proc beats a type, and both beat a var or verb;
4. with no path match, an FTS hit competes by rank.

The weights live in `query.hybrid_search` and are deliberately not restated
here: they changed twice while this document was being written. Behavior that is
easy to get wrong and is not obvious from the ordering: the FTS bonus is
suppressed on an exact-name match as well as on a path match; the body indexed
for FTS is truncated at 40,000 characters per symbol; and `find(query)` is only
a candidate source when the query contains `/` or has no spaces.
```

### E6 — replace lines 202-228

```markdown
### Vector layer

`embed.py` builds one vector per proc and type from path, doc comment,
signature and the first 1,200 characters of body, using model2vec
`potion-base-8M` (256 dimensions, static embeddings, CPU only). Vectors are
L2-normalized float32 blobs in `embeddings`; a query does a full matrix scan
(`matrix @ q`) and takes the top-k. At 106k symbols the matrix is ~104 MiB and
the scan is one matmul. The process also pays a one-off read of every row, a
join into a contiguous buffer, and a copy into the matrix, and the matrix cache
is unbounded.

A linear scan is the right trade at this corpus size: below a few hundred
thousand symbols it is cheaper to operate than maintaining an ANN index. The
trade reverses above that size, or if the per-query cost comes to include a
model load. The figure formerly quoted here (~10 ms) covered the multiply only,
with no hardware or percentile, and is not restated.

The layer is optional (`pip install .[embeddings]`), imported lazily, and off by
default. It is **experimental**: the evidence below is one 17-question set on
one fork.

`hybrid_semantic_search` is deliberately conservative:

1. Run lexical `hybrid_search`.
2. If the top hit is a proc whose name equals the query, or whose path
   segments cover every query token, return the lexical list unchanged.
3. Otherwise fetch semantic neighbours and fuse with weighted reciprocal rank
   fusion: `1.0/(60+rank)` lexical, `0.5/(60+rank)` semantic.

Rationale: on the shipped gold set (`evals/ss13.json`), lexical ranking scores
`recall@5 0.941 · MRR 0.941 · top-1 94%` (16 of 17). The gated semantic path
scores the same, because the gate returns the lexical list whenever the top hit
is confidently lexical. Six of the seventeen questions are `mode: "symbol"` and
route through `find` in both modes, so 35% of the reported semantic score is
lexical by construction; the harness has no pure-vector mode, and the 0.668
baseline formerly quoted here has no code path in it. The demonstrated gain is
one natural-language question (*"how does the engine handle being hit by a
projectile"* → `/obj/projectile/proc/on_hit`); the known misses are in §13.

Treat the layer as a candidate reranker whose benefit is not yet measured, not
as a proven improvement.
```

### E7 — replace lines 230-249

```markdown
## 6. Context bundles

`build_query_context(conn, text, *, budget=24_000, seed_limit=6)` and
`build_symbol_context(conn, path, *, budget=24_000)` return a `ContextBundle`:
ordered `(path, source)` blocks plus the estimated token count of the sources.
`--budget`/`-b` sets the ceiling; the default is 24,000 tokens.

1. Seed from `find` (symbol-like query), `hybrid_search` (natural language), or
   `hybrid_semantic_search` with `--semantic`; up to 6 seeds.
2. Add each seed's source span.
3. Expand one hop: a seed's callees (20), then its callers (10); for a symbol
   bundle, the owner's members (40), then callees (30) and callers (15).
4. Dedupe by `path@file:line`.
5. Stop when the estimated budget is exhausted. Symbols that do not fit are
   dropped and counted; the count is exposed on the bundle.

The first block is always emitted even when it alone exceeds the budget: a
bundle that returns nothing is worse than one that overshoots by one symbol.
Callers must therefore treat `budget` as a target, not a guarantee.

`estimate_tokens` divides characters by 3.6. That ratio is not calibrated
against a DM tokenizer and it excludes the rendered Markdown around each block
(headings, index entries, fences), so the reported count is a lower bound on
what the caller receives.

`source_span` takes an optional line cache. A bundle usually pulls several
symbols from the same file (a type and its procs), and without the cache every
symbol re-reads and re-splits the whole file: a 46-block bundle touched 27 files
but did 46 reads before the cache.
```

### E8 — §7

**E8a** — replace lines 259-261:

```markdown
Connections set `busy_timeout = 5000` ms, so a writer that finds another writer
retries for five seconds before failing with "database is locked". Readers do
not wait: under WAL they read the last committed snapshot.
```

**E8b** — after line 261, insert:

```markdown
Writes are not atomic end to end. File rows commit at the end of one
transaction; dedupe and call resolution commit afterwards. A reader in that
window sees duplicate type rows and call edges with a null target, and a crash
there leaves the index in that state until the next `index` run. `stale_files`
compares file SHA-1s and does not detect it.
```

**E8c** — replace lines 273-277:

```markdown
`embeddings` holds one row per symbol (`symbol_id` primary key), so switching
models replaces vectors instead of accumulating them. The active model name is
stored in `meta.embedding_model`; queries read it rather than assuming the
default. The in-process matrix cache is keyed by database path, the main
database file's mtime, and model name. Under WAL the mtime lags committed
writes until checkpoint, so a long-lived process can keep serving a stale
matrix after another process re-embeds; the cache is also unbounded. A
transactional generation counter is the fix; it is not implemented.
`embed --limit` embeds a subset, so symbols left on the old model are silently
absent from semantic search while `meta.embedding_model` already names the new
one.
```

### E9 — replace lines 279-284

```markdown
## 8. MCP server

`mcp_server.py` wraps the query layer in an `MCPServer` (package `mcp>=2`). The
tools are read-only and each opens a short-lived SQLite connection:

| tool | arguments | returns |
| --- | --- | --- |
| `oracle_stats` | — | files, symbols, edges, resolution counts |
| `oracle_find` | `pattern`, `kind`, `limit=20` | symbol list |
| `oracle_search` | `query`, `limit=10`, `semantic` | ranked hits |
| `oracle_show` | `symbol_path`, `include_source` | metadata + span |
| `oracle_members` | `type_path`, `limit=300` | members |
| `oracle_callers` / `oracle_callees` | `symbol_path`, `limit` | call edges |
| `oracle_impact` | `symbol_path`, `depth=3`, `limit=200` | reverse tree |
| `oracle_context` | query or path, budget | Markdown bundle |

Structured results are JSON strings; `oracle_context` returns rendered
Markdown. The default transport is stdio. `--transport sse` and
`--transport streamable-http` serve the same read API over the network; they
add no authentication, origin control, or rate limiting, and tool inputs are
not clamped server-side. The tools are safe to run **while an index run holds
the writer** in the SQLite sense — reads take the last committed snapshot — but
not against the intermediate state described in §7.
```

### E10 — §9

**E10a** — replace lines 294-300 and 312-314:

```markdown
`diff` loads `path → (kind, signature, body_hash)` for procs and types from
both indexes and classifies each path as shared, only-left, only-right or
changed. `body_hash` is the SHA-1 of the proc body computed by the parser, so
raw text: reformatting, a comment edit, or a line-ending change counts as a
change, and a rename that also edits the body is not paired. That is a cost of
using one hash for two jobs — divergence reporting wants exact text, identity
wants a normalized body — not a design goal. A normalized second hash is the
fix; it is not implemented. For a type, the body is its direct `var`
declarations (including `parent_type`), so a changed default shows up as a
changed type — subject to the representative-declaration problem in §3.
```

```markdown
The same body in two places is not a rename, and the uniqueness requirement is
what rejects it. The uniqueness test is also all that separates a type rename
from a false pair: two type paths with identical var bodies and unrelated member
procs hash the same, and `port` will follow the wrong target. Restricting type
pairing to a member-proc signature multiset, or disabling it for types, is the
fix; it is not implemented.
```

**E10b** — replace lines 327-335:

```markdown
Matching `callee_raw` by name alone is not discriminating: every `turn_on()`
in the tree matches. The search is restricted to callers whose owner type is
the symbol's owner or one of its descendants, using the `inherits` table to
expand the family. The candidate rows are fetched with a `LIMIT` (2,000 for the
port path, 4,000 for the impact path) **before** the family filter, so a very
common name can fill the window with unrelated families and drop real callers.
Applying the filter in SQL is the fix; it is not implemented.

The family walk is cycle-safe. It materializes the descendant set, so its only
bound is memory; the cap is 200,000 rather than the 5,000 that used to truncate
`/datum` (18,917 descendants), `/obj` (18,192) and `/obj/item` (11,639) on a
large fork. Reaching the cap truncates silently.
```

**E10c** — line 316 and line 286:

- line 316 `\`port\` answers a narrower question: what happens if I copy this symbol over?`
  → `\`port\` answers a narrower question: what would happen if this symbol were
  copied over? It copies nothing and applies nothing; it reports.`
- line 286 `A merged database across forks was considered` → `A merged database
  across codebase forks was considered` (disambiguates from "index pair").

### E11 — §10

**E11a** — replace lines 347-350:

```markdown
2. **Map to symbols.** For each changed file, symbols whose line span
   intersects a hunk are selected. A type's span covers its member procs, so a
   hunk inside a member selects the type as well; the type is then a seed and
   pulls in every member proc (step 4). Mapping to the tightest enclosing
   symbol is the fix; it is not implemented. Deletions anchor at the new-side
   position, which still falls inside the enclosing proc, so a removed line
   attributes to the proc that contained it.
```

**E11b** — replace lines 367-373:

```markdown
4. **Expand.** Seeds are changed procs, plus — for a changed type — its direct
   member procs. Only direct members are expanded, so a var default on
   `/obj/item` does not seed procs on `/obj/item/weapon` that read it; calls in
   type-level var initializers have no enclosing proc and never enter the walk.
   A BFS over `calls.callee_path` walks callers outward, one SQL query per level
   and per chunk of 400 paths. Roots propagate outward with the frontier
   (`roots[caller] |= roots[callee]`), so each affected symbol can say which
   change it is downstream of. Symbols under `/datum/unit_test/` are skipped:
   tests are the verification step, not the blast radius.
```

**E11c** — replace lines 381-382:

```markdown
`--fail-on-affected` turns the report into a gate: exit 1 if the downstream
`affected` set is non-empty. It does not cover `changed` or `removed`, and
`--depth 0` makes `affected` empty by construction, so a removal-only run
exits 0. Every limit is silent:

| stage | cap |
| --- | --- |
| removed symbols | 200 |
| callers per removed symbol | 20 (after scanning 2,000 rows) |
| member procs per type | 200 |
| affected symbols | 300 (`--limit`) |
| port call sites | 50 (after scanning 4,000 rows) |
| test suggestions | 10 |
| type-family descendants | 200,000 |

A cap being reached is not reported in the JSON; adding a `truncated` flag is
the fix, and it is not implemented.
```

**E11d** — delete lines 384-390 (the "Known blind spots" paragraph) and replace lines 341-346:

```markdown
1. **Parse.** `git diff --unified=0` (or a patch file / stdin) is split into
   per-file hunks; only `.dm` files survive. A hunk's new-side range is
   `[new_start, new_start + new_count - 1]`; when `new_count` is 0 (pure
   deletion) the range collapses to the insertion point. Header detection
   requires the `---` marker plus one space, and only before the first hunk, so
   a removed line that begins with `--` is not mistaken for a header.
```

**E11e** — keep one canonical statement of the surviving-file limit; replace
lines 360-366 with:

```markdown
   A proc removed from a *surviving* file is the same problem, and the hunk
   cannot describe the old file: `--unified=0` carries no context. With
   `--base-rev <ref>`, `git show <ref>:<path>` supplies the whole old file for
   every diff entry that contains a deletion (added files are skipped), under
   `old_path`, so a rename in the same diff is read correctly; its parsed
   symbols are checked against the index the same way. Without the flag the
   deletion is only attributed to the enclosing symbol by step 2. This is the
   only statement of the limitation in this document; §13 records it as a risk.
```

**E11f** — after line 382 (with E11c), add the input contract:

```markdown
The gate assumes the diff's new side is the indexed side. That holds for
`git diff` and `--staged` against the working tree, and it is checked there by
`stale_files` (§13). It does **not** hold for `--diff` or stdin, where an
arbitrary patch can describe another revision: `stale_files` compares the
working tree, which can match the index while the patch does not. Nothing
enforces the contract in that mode today.
```

### E12 — replace lines 392-428

```markdown
## 11. Testing strategy

Run `pytest` (configured with `testpaths = ["tests"]` in `pyproject.toml`).
Fixtures build temporary repos and in-memory databases; no network and no real
fork is required.

| suite | asserts |
| --- | --- |
| parser | prefix forms, typed vars, params, locals, defines, call attribution, flattened bodyless types, `parent_type` precedence, doc-comment attachment, proc-locals excluded from members |
| resolver | every resolution kind including `ambiguous` and `unresolved`, modifier stripping |
| query | ordering, FTS snippets, callers/callees, transitive impact, LIKE escaping, empty patterns, negative limits |
| indexer | re-index replaces params/locals/inheritance instead of duplicating; deletion removes derived rows; old schema refused until `--force` |
| context | zero and tiny budgets, missing symbol |
| CLI | markup-heavy source, zero budget emits no source, unwritable `-o` exits 2 |
| embeddings | stubbed encode, cosine ranking, RRF order, both gate branches |
| MCP | tool registry, a few calls through `server.call_tool` |
| multi | diff buckets, rename pairing and its guards, owner-type detection, type-scoped call sites, `port` following a rename |
| ci | hunk mapping, deletion anchoring, expansion with roots, both suggestion paths, deleted-file end to end, `--base-rev` leaning a surviving-file removal |

Not covered today, and therefore candidates for the risk register in §13:
parse-failure handling, truncation flags, implied-ancestor dedupe, same-path
proc ordering, concurrent index/read, and cross-process cache invalidation.

The eval harness (`oracle eval`) is the only end-to-end check: 17 questions
against an indexed fork, in lexical and `--semantic` mode.
```

### E13 — replace lines 430-453 (retitled by E14)

```markdown
## 13. Risks and known gaps

Each row is a failure mode, not a wish list. "Residual" is what remains after
the current mitigation. The last column names the test or measurement that
would close the row.

| risk | trigger | impact | mitigation | residual | proof |
| --- | --- | --- | --- | --- | --- |
| Representative type is an implied ancestor | nested path longer than the authored block | empty `body_hash`; `show` and `diff` wrong for that type | none | **full** | parser test, implied vs authored span |
| Same-path procs are not collapsed | a proc declared in several files | `show`/`port`/`impact` depend on discovery order | none | **high** | reverse file order, same result |
| Virtual call stores only its static base | impact on an override | override call sites missed | none | **full** | false-negative count on a real change |
| Type-span seeding pulls every member proc | any edit inside a member | inflated blast radius, silent 200-member cut | per-stage caps | high | `--depth 0` and nested-type tests |
| Inherited var readers are not seeded | var default on an ancestor | descendant readers missed | none | **full** | descendant-read test |
| Caps are silent | large change set | gate reports a false green | none | high | `truncated` flag |
| Stale index only warns | index behind the tree | hunk mapped to the wrong symbol | warning on stderr | high | exit 2 under the gate |
| Patch/stdin input is not checked | `--diff` from another revision | unrelated symbols mapped | none | **full** | input-contract test |
| Parse failure stored as an empty file | grammar error | file invisible forever, exit 0 | warning | **full** | quarantine test |
| Index has a visible intermediate state | `ci` during `index` | duplicate rows, null call targets | none | medium | generation marker |
| Embedding cache keyed on mtime | re-embed, WAL, long-lived server | stale matrix, rowid-collision vectors | model name in key | medium | cross-process re-embed test |
| Partial embed leaves mixed models | `embed --limit` | symbols missing from semantic search | `meta.embedding_model` | high | per-symbol model, or reject |
| Define model ignores `#undef` and order | conditional code | ambiguous resolution, union impact | none | medium | guard tag on each symbol |
| One raw hash serves divergence and identity | reformat, rename with edits | missed or wrong rename pair | span ≥ 3, uniqueness | medium | normalized second hash |
| Type pairing ignores member procs | same vars, different procs | `port` follows the wrong target | uniqueness | medium | negative pair test |
| Name matching caps before the family filter | common proc name | real callers dropped | none | high | filter in SQL |
| Network MCP transport is unauthenticated | `--transport sse/streamable-http` | read API exposed; untrusted content to an LLM | stdio default | high | localhost default + auth |
| Tool inputs are unbounded | large `limit`/`depth` | memory or response blowup | none | medium | server-side clamp |
| Type family is materialized | very large family | memory, silent truncation at 200k | cap | low | recursive CTE |
| Old schema is refused | upgrade | full rebuild | `--force` | low | documented |

Behavioural gaps that are not risks to the gate:

* `call(target, "name")` and `call(src, proc_ref)` are dynamic and unresolved.
* Locals without an explicit type (`var/x = f()`) are not inferred.
* `#if` branches are all indexed; guards are not recorded.
* The embedding model is general English; `ex_apply`-class jargon such as
  `ex_act` is outside its vocabulary, so `"explosion damage"` still misses.
* `port` applies nothing; the patch is still manual.
* Type bodies contain var declarations only; a member proc's edit changes the
  proc's hash, not the owner's.
* Call sites of a deleted symbol are reported at depth 1 and not expanded
  further: the removed node is no longer in the graph to walk from.
```

### E14 — insert `## 12. Alternatives considered` before line 430; retitle line 430

```markdown
## 12. Alternatives considered

| decision | alternatives | chosen because | reverses when |
| --- | --- | --- | --- |
| Parser | tree-sitter-dm + text-scan recovery; SpacemanDMM's `dreammaker` crate; custom parser | Python-native, no Rust sidecar; the grammar is already a dependency of the editor ecosystem | the grammar breaks node shapes faster than recovery can track, or a Python binding to `dreammaker` appears |
| Define recovery | grammar only; text scan | the grammar loses 445 of 6,857 defines on a real fork and nests consecutive ones | the grammar exposes directives as line-oriented nodes |
| Storage | SQLite file; DuckDB; Postgres | one file per repo, no server, WAL readers, FTS5 in the same engine | multi-writer access, or cross-repo joins become a requirement |
| Multi-fork | one index per fork; merged index with a repo column; `ATTACH` | merged paths collide and every query would need a qualifier | repo-qualified queries become the normal case |
| Vector index | brute-force scan; ANN | at 106k symbols a scan is one matmul and needs no maintenance | corpus grows past a few hundred thousand symbols |
| Diff parser | hand-rolled; `unidiff` / `whatthepatch` | no dependency, and the module is small and tested | diff edge cases outgrow the module |
| CI mapping | line spans; AST-level node identity | spans are cheap and work on a diff with no parse of the old side | the tightest-symbol rule needs node identity across revisions |

The merged-index rejection and the ANN trade were already argued in prose
(§§9–10 and §5); this table is the rest of the decision record.
```

### E15 — links, metadata, TOC, wording

**E15a** — after line 1:

```markdown
*Status: current · Schema v5 · Validated against the pinned grammar version.*
```

**E15b** — line 8:

`\`tree-sitter-dm\` (SpacemanDMM) is permissive and path-oriented.`
→ `` `tree-sitter-dm` ([SpacemanDMM](https://github.com/SpacemanDMM/tree-sitter-dm))
is path-oriented and relies on name-field heuristics. This document describes
grammar version 0.26; node shapes are version-dependent, and the tests in
`tests/test_parser.py` pin the ones that matter. ``

**E15c** — fence openers: line 97 → ```` ```text ````, line 130 → ```` ```text ````,
line 185 → ```` ```text ````.

**E15d** — word-level replacements:

- line 47 `every declaration in the repository` → `every nested declaration`
- line 73 `are the main source of receiver types` → `are the largest source of
  receiver types in the reference fork`
- line 91 `34k bogus rows` → `34k spurious rows`
- line 305 `the signature is useless as a key` → `the signature cannot serve as
  the key`
- line 327 `Step 5 is the interesting one.` → delete
- line 409 `assert a readable \`ValueError\`` → `assert that the error names the
  failing question index`

**E15e** — after line 4, a TOC line:

```markdown
Sections: [Scope](#0-scope-components-invariants) · ...
```

(Generate from the final headings; links use the standard GitHub slugs.)

---

## Open follow-ups (not applied by this report)

These are code or dependency changes the document now points at; they are
deliberately outside a text pass.

1. `pyproject.toml`: pin `tree-sitter-dm` (`>=0.26,<0.27`) and add a conformance
   test for the documented node shapes.
2. `ci`/`multi`: merge `_callers_by_name` / `_call_sites` and the owner
   helpers; apply the family filter in SQL.
3. `indexer`: quarantine parse failures; one transaction for write + dedupe +
   resolve, or a `meta.generation` marker.
4. `ci`/`cli`: `truncated` flag; fatal staleness under the gate; input-contract
   check for `--diff`/stdin; gate covers `changed`/`removed`.
5. `embed`: generation-keyed, bounded cache; partial-embed rejection.
6. `parser`/`indexer`: authored-declaration precedence for type dedupe;
   `body_norm_hash` for rename pairing.
7. `eval`: pure-vector mode; dev/test split; label recall@5, MRR, top-1.
8. `mcp_server`: clamp inputs; localhost default; auth for network transports.
