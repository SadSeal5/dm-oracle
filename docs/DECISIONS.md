# Decision records

Each record gives the choice, the options that were considered, what was
measured, and what would make us reverse the decision. Numbers come from the
tgstation checkout (7,531 files, 1.25M lines of DM) unless noted. For how the
system works, read [ARCHITECTURE.md](ARCHITECTURE.md). For what can go wrong,
read [RISKS.md](RISKS.md).

## D1. Parser: tree-sitter-dm, not the DM compiler or a hand-written parser

- **Chosen:** tree-sitter-dm, the SpacemanDMM grammar, through the Python
  binding.
- **Considered:** the DM compiler (needs a BYOND install and the full build
  define set, and does not give a syntax tree); SpacemanDMM's own Rust
  parser (faster, but a second language to build and ship); a regex scanner
  (fast to write, and the reason this project exists is that regexes fail on
  DM).
- **Evidence:** a plain index of the tgstation checkout (7,531 files) finished
  with 0 files failed. Known grammar gaps are handled in code:
  `#define` is scanned from the text because the grammar drops some (see
  `_scan_defines` in `parser.py`).
- **Reverse if:** the grammar stops tracking DM syntax changes upstream, or a
  build needs the compiler's exact define handling.

## D2. Storage: one SQLite file per repository, WAL, FTS5

- **Chosen:** SQLite in `<repo>/.oracle/oracle.db`, WAL mode, FTS5 for text,
  and a brute-force cosine scan for vectors (`embed.py`).
- **Considered:** an embedded graph store; Postgres; an ANN index for the
  vectors.
- **Evidence:** a full index of the tgstation checkout took 50 s here (the
  original fork took about 81 s, per the README). The README measures the
  brute-force vector scan at about 10 ms over 106k vectors, so an ANN index
  would add a dependency for no measured speed-up at this size.
- **Reverse if:** the vector count passes about 1M, or queries need graph
  traversal beyond what the SQL joins handle in well under a second.

## D3. One database per fork

- **Chosen:** each fork keeps its own database. `diff` opens two databases.
- **Considered:** one database with a repository column; `ATTACH`.
- **Why:** DM paths collide across forks (the same `/obj/item/proc/attack_self`
  can mean different things in two forks), so one merged namespace would make
  every cross-fork answer ambiguous. A per-fork file also keeps `index --force`
  local to one fork.
- **Reverse if:** cross-fork queries need to join many forks at once, which
  would need a shared namespace with a fork key on every row.

## D4. Retrieval: lexical first, vectors only to break ties

- **Chosen:** FTS5 plus path and name matching, with the vector model used
  only when the lexical ranker is unsure (the confidence gate in
  `hybrid_search`).
- **Considered:** pure vector ranking; a fixed-weight fusion of both.
- **Evidence:** the README reports that, on the original fork's hand-written
  gold set, pure vector ranking scored top-1 53% and MRR 0.668 against lexical
  and gated hybrid results that were higher. On the tgstation checkout, the
  doc-derived set (`evals/ss13_docs.json`) scores lexical recall@5 37%,
  MRR 0.249. That is the number to beat.
- **Reverse if:** a better local model is found that handles DM vocabulary
  (`ex_act`, `delaminate`) without losing the exact-name matches.

## D5. Context packing: greedy expansion, not PageRank

- **Chosen:** seed with search hits, then add callees and callers in line order
  until the token budget is full.
- **Considered:** PageRank over the resolved call graph, with expansion
  candidates sorted by score.
- **Evidence:** expected-symbol recall in the bundle at 3k, 6k and 12k tokens
  was 68.1%, 72.3% and 76.6% in line order, and 68.1%, 72.3% and 78.7% with
  PageRank. One extra symbol at 12k and nothing at smaller budgets, on 47
  expected symbols. Not enough to justify it. The measurement is available as
  `oracle eval --context-budget N`.
- **Reverse if:** a larger gold set shows a gain at the small budgets, which
  is where agents actually work.

## D6. Multi-type calls: keep the static base, and find overrides through it

- **Chosen:** a call on a base type records the base as its target, as before.
  `callers` also matches calls to same-named procs on the override's ancestor
  types (`query.dispatch_base_paths`), and CI expansion does the same.
- **Considered:** storing the full override set on each call edge; leaving
  callers exact and reporting that overrides under-report.
- **Why:** storing override sets would make every virtual call row large, and
  it would go stale whenever a subtype is added. The lookup at query time stays
  correct without a reindex. The cost is some extra callers, because a call to
  a base can reach a sibling override instead.
- **Reverse if:** the extra callers make `ci --fail-on-affected` unusable on
  real pull requests.

## D7. Cross-fork rename detection: body hash, unique match only

- **Chosen:** a rename is claimed only when a symbol's body is byte-identical
  on the other side, the match is unique on both sides, and the body is at
  least three lines.
- **Considered:** fuzzy body matching; name similarity.
- **Why:** a wrong rename pairing points at the wrong proc. A missed
  rename costs only one extra missing entry.
- **Reverse if:** renames with small edits are common enough that they
  dominate the list of missing symbols.

## D8. Build defines: opt-in preprocessing, stored in the index

- **Chosen:** `index -D NAME[=VALUE]` evaluates `#if` conditionals and blanks
  inactive branches. The mode is stored, and changing it forces a rebuild. The
  default is off.
- **Considered:** always evaluating with no defines (changes the default
  output without asking); a per-query define set (would make every answer
  depend on a flag the caller might forget).
- **Why:** the build define set is a property of the build, so it belongs to
  the index. An unparsable condition keeps its branch, so nothing is dropped by
  mistake.
- **Reverse if:** a codebase depends on the `#if` semantics that this
  evaluator does not model, and the parse results disagree with the compiler.

## D9. MCP transport: stdio by default, network only with an explicit flag

- **Chosen:** `oracle mcp` serves over stdio. `sse` and `streamable-http` need
  `--allow-network`, because neither has authentication. Inputs are clamped,
  responses are capped, and query tools open the index read-only.
- **Considered:** network by default, with a token; no network transport at
  all.
- **Why:** the index holds the repository's source, and an agent that can
  reach an unauthenticated port can read all of it.
- **Reverse if:** authenticated transport support lands in the MCP library we
  depend on, and users ask for it routinely.

## D10. No `port` command: this is a tool that finds bugs

- **Chosen:** `port`, which listed what a symbol from another fork needs here,
  is removed. `diff` stays, because comparing two forks is useful without it.
- **Considered:** keeping it as it was; extending it to follow whole chains of
  missing symbols.
- **Why:** the project's aim is to find the bugs that the DM compiler does not
  show. One feature (3,489 lines) was ported twice, with `port` and without it,
  and `port` did not make it faster. The compiler names most of what it listed.
- **Reverse if:** porting becomes a goal again. The last version is in commit
  7fd3436.
