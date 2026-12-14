# Risk register

Each row is a way the oracle can give a wrong or misleading answer, or stop
working. "Status" says whether the risk is closed, mitigated, or still open.
Items marked *review* come from the archived review of ARCHITECTURE.md
([archive](archive/review-2026-12/consolidated_review_report.md)) and were not
all re-checked against the code here. Decisions behind the mitigations are in
[DECISIONS.md](DECISIONS.md).

| # | Failure mode | Blast radius | Mitigation now | Status | Proof |
| --- | --- | --- | --- | --- | --- |
| R1 | A file that fails to parse is recorded as indexed with no symbols, so later runs skip it and `ci` reports "nothing affected" | `ci`, `impact`, every query on that file | Failed files are quarantined, retried on each run, and `index --strict` exits 1 | Closed (PR #2) | `tests/test_quarantine.py` |
| R2 | An override is changed, and callers that reach it through a base type are missing from `impact` and `ci` | Change review in `ci`; agent edits | `callers` and CI expansion match calls through ancestor types | Mitigated: extra callers are possible (PR #5) | `tests/test_dispatch_impact.py` |
| R3 | An agent passes unbounded limits or depth and gets a huge answer or walks the whole graph | Agent context, server time | Clamped arguments, response cap of 200,000 characters | Closed (PR #4) | `tests/test_mcp_hardening.py` |
| R4 | The MCP server is exposed on a network without authentication, and repository source is readable by anyone who can connect | Confidentiality of the repository | Network transports need `--allow-network`; stdio is the default | Mitigated: an opted-in network server has no auth | `test_network_transport_needs_explicit_opt_in` |
| R5 | Repository text returned to an agent contains instructions that the agent follows (prompt injection) | Agent behaviour | None in the tool. Tools return text as data, and the docs say so | Open: documented, not enforced | none |
| R6 | A query tool writes to the index | Index integrity | Query tools open the database read-only | Closed (PR #4) | `test_query_tools_use_a_read_only_connection` |
| R7 | `#if` branches for other builds are indexed, so one proc appears twice | `show`, `impact`, `ci` on procs that do not exist in this build | `index -D` evaluates conditionals for chosen defines | Mitigated: opt-in, default off (PR #8) | `tests/test_preprocess.py` |
| R8 | A reader sees a half-built index: writes are committed before dedupe and call resolution run, so `ci` can report against a graph with duplicate types and null call targets | `ci` and `impact` under concurrent indexing | A `needs_resolve` marker makes an interrupted refresh retry. Readers are not blocked | Open (*review* M9) | none |
| R9 | `ci` seeds every member proc of a type when one var line changed, and the list is truncated at 200 | `ci --fail-on-affected` gives false failures, and some affected procs are dropped silently | Limits are fixed, but the truncation is not shown | Open (*review* M5, M6) | none |
| R10 | Semantic results come from vectors that are stale after a re-index | Semantic search ranking | `embeddings_dirty` pauses semantic search until `oracle embed` runs | Mitigated: semantic search is unavailable until re-embedding | `tests/test_review_fixes.py` (dirty flag) |
| R11 | Natural-language questions miss the right symbol. Measured on the tgstation checkout, doc-derived questions score recall@5 37% | Agent finds the wrong proc first | The confidence gate keeps exact-name hits from being overturned | Open: the main quality gap. Doc sets: baseline recall@5 37% → 43% and held-out 33% → 38% after the bm25 weights were raised for doc and body (`BM25_WEIGHTS`). Still the main gap | `oracle eval --file evals/ss13_docs.json` |
| R12 | A stale gold set makes correct answers count as misses | Eval numbers used to judge changes | Missing expected paths are listed before the results | Closed (PR #10) | `test_missing_expected_reports_only_absent_symbols` |
| R13 | Context bundles exceed the agent's real token limit, because the estimate is about 3.6 characters per token | Agent context overflow | A 15% reserve for extras; the estimate is not checked against a real tokenizer | Open (*review* M16) | none |
| R14 | Calls through `call(target, "name")` or a proc held in a variable are not resolved, so the graph has holes | Impact is understated | Recorded as `unresolved`, not guessed | Accepted limitation | ARCHITECTURE §12 |
| R15 | Signal emissions are linked to every handler of the same signal name in the repository, which over-approximates | Impact is overstated | Such edges carry `synthetic = 1` and can be filtered | Accepted limitation | ARCHITECTURE §12 |
| R16 | Paths are not unique identities for procs and types, so two declarations with the same path merge | Wrong span, wrong body hash, a var default missed by CI, or a type that vanishes after its kept file is deleted | Types: a type's hash and var matching cover every declaration, and when the kept declaration goes away the best remaining one is re-parsed (`type_declarations`, schema v8). Procs: `diff` compares every declaration. Still open: `show` and `impact` display one declaration | Partly fixed (*review* M3, M4) | `tests/test_type_identity.py`, `tests/test_type_redeclare.py`, `tests/test_multi_declarations.py` |
| R17 | The CI gate passes when the index is older than the diff | False green in CI | `ci` compares the SHA-1 of each changed file and reports stale files | Closed for file-level staleness | `test_ci.py` stale-index tests |
