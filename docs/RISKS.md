# Risks

Ways the tool can give a wrong answer, what limits each of them, and the test that keeps it that way.
Numbers are not reused, so some are missing. Section numbers (§) are those of
[ARCHITECTURE.md](ARCHITECTURE.md).

## Open, or only made smaller

| # | What can go wrong | What limits it | What is left | Test |
| --- | --- | --- | --- | --- |
| R2 | A changed override: callers that reach it through a parent type are missing from `impact` and `ci` | Calls to the parent types count too | Some callers that never reach this override | `test_dispatch_impact.py` |
| R4 | Anyone who reaches the MCP port can read the source | stdio is the default, a network transport needs `--allow-network` | A server opened that way has no login | `test_mcp.py` |
| R5 | A comment in the code gives orders to the agent that reads it | Text of the repository stands between markers it cannot close, and lines that address an AI are pointed out (no false alarm in 10,715 files) | The agent still decides, and the patterns know only plain wordings | `test_untrusted.py` |
| R7 | `#if` branches of other builds are indexed, so one proc appears twice | `index -D NAME` drops the inactive branches | Off by default | `test_preprocess.py` |
| R9 | A changed var line: too many procs count as affected, or a reader is missed | Only procs that name the var count, on the type, its family, or through a typed reference | An untyped read or one behind a call is missed | `test_ci_var_seeds.py`, `test_ci_var_readers.py` |
| R11 | A question does not find the right proc: of 212, it was in the first five for 62% | `rank.py` weighs rare words, in-game names and comments, `query.expand_query` knows SS13 terms | Words that the code does not use | `test_rank.py`, `test_glossary.py` |
| R13 | A context bundle is larger than the agent can take | The whole rendered text is counted, at 3.0 characters per token, or `ORACLE_CHARS_PER_TOKEN` | An estimate: a full bundle takes 0.86 of its budget with cl100k and 1.08 with the old Claude tokenizer | `test_context.py` |
| R14 | `call(target, "name")` or a proc in a var is not followed, so the impact is too small | Stored as `unresolved` and not guessed | Accepted | `test_resolve.py` |
| R15 | A signal is linked to every handler of its name, so the impact is too large | Those edges are marked `synthetic` and `ci --no-synthetic` drops them | Accepted | `test_signals.py` |
| R16 | Two declarations with one path are merged: a wrong span, or a type that vanishes with one of its files | Each declaration's vars are kept, the best remaining one takes over, `show` and `impact` list all procs of a path | A bare name that fits several paths picks the shortest, and says so | `test_type_identity.py`, `test_type_redeclare.py`, `test_multi_definitions.py` |
| R18 | `ci` does not suggest the test that reaches the change | Direct calls, calls through a base proc and created types all count, closest first | A test that takes the type from a var is found only by the file name | `test_ci_direct_tests.py` |
| R20 | One construct the grammar cannot read hides the procs behind it | Damaged declarations are found and read alone (§1) | The calls in the unreadable statement, and a damaged proc inside a type block | `test_recover.py` |
| R21 | A change outside every symbol, such as a `#define`, leaves no trace in the report | Listed as `unmapped`, and the users of the name are followed | A global whose initial value uses the define. A comment that names it counts as a use | `test_ci_unmapped.py`, `test_define_users.py` |

## Closed

| # | What went wrong | What prevents it | Test |
| --- | --- | --- | --- |
| R1 | A file that could not be parsed counted as indexed and empty | It is set aside, tried again on each run, and `index --strict` exits 1 | `test_quarantine.py` |
| R3 | An agent asked for no limit and got everything | Arguments are clamped, answers stop at 200,000 characters | `test_mcp.py` |
| R6 | A query wrote to the index | Queries open it read-only | `test_mcp.py` |
| R8 | A reader saw a half-built index | One transaction for each build, one snapshot for each command (§5) | `test_atomic_refresh.py` |
| R17 | `ci` passed because the index was older than the diff | The hash of each changed file is compared | `test_ci.py` |
| R19 | A proc on a path of seven or more segments lost its body | Its header is shortened for the grammar (§1) | `test_deep_shorthand_procs.py` |
