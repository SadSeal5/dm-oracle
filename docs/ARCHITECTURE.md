# Architecture

How dm-oracle works, and which properties of DM made it that way. Read it before you change the
parser, the call graph or a check. What a user sees is in [COMMANDS.md](COMMANDS.md), the choices
between alternatives are in [DECISIONS.md](DECISIONS.md).

Numbers come from tgstation or PsychonautStation, each about 1.25 million lines.

## Files

```
oracle/
  config.py      repo discovery, .dm walk, skip rules
  parser/        tree-sitter-dm → symbols, calls, signals, narrowings, params,
                 locals, defines, inherits
    model.py           what the parser finds in a file
    source.py          the text rewritten for the grammar, and the defines
    nodes.py           names, paths, spans and comments of tree nodes
    procs.py           parameters, local vars and narrowings of a proc
    symbols.py         walks the tree and records types, procs and vars
    calls.py           calls, with the callbacks and signals behind them
  preprocess.py  #if evaluation for chosen build defines (optional)
  store.py       SQLite schema and connections
  indexer.py     incremental orchestration, type dedupe, progress
  resolve.py     call-target resolution + receiver/type inference + signal linking
  rank.py        ranking of natural-language questions
  query.py       find / search / hybrid search / callers / impact / overrides
  arguments.py   call arguments and proc parameters, for `ci` and `signal`
  codebase.py    what the checks look at: the index, the code of the files, the touched lines
  findings.py    `Finding`, the one form of a mistake, and the list of kinds
  checks/        one module for each kind of mistake, listed in `__init__.py`
    old_parameters.py  calls and overrides that still fit the old parameters of a changed proc
    extra.py           arguments the callee does not take
    missing.py         arguments left out that the callee needs
    misplaced.py       a delay or type test on the wrong side of a parenthesis
    misordered.py      arguments and overrides that mix up two parameters
    replaced.py        procs that never run because their file defines them again
    slips.py           lines that cannot do what they say, such as `x = x`
    flow.py            whether a value or a line can matter at all; no check of its own
  check.py       the two modes of `oracle check` and of the GitHub Action (`action.yml`)
  github.py      findings as Markdown and as marks on the lines of a pull request
  pr_watch.py    the checks over another repository's open pull requests, reported in an issue
  signal_info.py one signal: definition, senders, handlers
  ci/            diff → changed symbols → impact → test suggestions
    diff.py            the changed lines, and the old text from git
    report.py          `CIReport` and the lists in it
    changed.py         changed symbols and vars, and code that belongs to no symbol
    removed.py         removed symbols, and the calls that still name them
    readers.py         the procs that read a changed var
    impact.py          the callers of what changed, and their callers
    suggest.py         the unit tests that reach the change
    mistakes.py        the checks, run on the diff
  context.py     token-budgeted context bundles
  mcp_server.py  MCP tools over the same query layer
  cli/           Typer + Rich CLI: `setup.py`, `mistakes.py`, `ci.py` and `browse.py` hold the commands
```

## 1. Parser

`tree-sitter-dm` gives a tree that is close to DM, but not close enough to read off. These are the
places where the obvious reading is wrong.

* **Prefix forms.** `mob/Destroy()` is a `type_definition(mob)` with a `proc_override` inside. It
  declares a proc on `/mob`, not a type. The sign is that the member starts on the line of the path.
* **Types without a body.** `/obj/empty` becomes one node with two sibling names, and its `name`
  field gives only the last. The parser joins the siblings.
* **Outer nodes.** The outermost `type_definition` of `/obj/item/foo` holds only `/obj`. It is
  skipped, or every declaration in the code would add an `/obj` row.
* **Typed vars.** In `var/mob/living/target` the last segment is the name and the rest the type. In
  `var/obj/item/item = x` the text before the `=` node is already the type, so nothing is cut off there.
* **Access macros.** `VAR_FINAL/mob/living/owner` reads as a type path. A leading `VAR_FINAL/` is
  rewritten to `var/final/` before parsing, and so are `VAR_PRIVATE/` and `VAR_PROTECTED/`.
* **Local vars.** A `var/...` inside a proc goes to `locals` and never becomes a member of the type.
  A name is looked up as parameter, then local, then var of the type.
* **Defines.** The grammar nests or drops `#define` lines, so `scan_defines` reads them from the text,
  after comments are blanked and `\` continuations joined.

Every rewrite before parsing keeps the length and the line breaks, so offsets stay valid, and names,
signatures and bodies are always cut from the real source.

### Deep proc headers

A proc header with seven or more type segments loses its body in the grammar, and often the procs
behind it too. The segments between the root and the proc are joined with underscores before parsing
(`/obj/a_b_c_d_e_f/Initialize(mapload)`), and `_joined_levels` adds the types in between.

### Damaged declarations

Some valid DM is a syntax error for the grammar: `4 SECONDS * x`, a multi-line `#define` in a proc, a
raw string `@@...@`, a local named `final`. The error spreads, and the procs behind it disappear or
keep only their header.

`recover.py` contains that. When a tree has an error, a text scan lists the declarations at column 0.
One whose node is absent, ends too early, runs into the next one or has an error in its header is
damaged. Damaged declarations are blanked and the file is parsed again, until the rest is intact. Each
one is then read alone, in the first form that works:

1. as written;
2. with comments blanked and the known constructs replaced by something equal (`4.0000000`);
3. without the statements that cannot be read. Only the calls in those are missing then.

A file whose first tree is intact is parsed once. Rewriting the whole file by pattern was tried first
and does not work.

## 2. Paths and types

Everything has an absolute path:

```
/obj/item                    type
/obj/item/proc/attack_self   proc, also when it is an override written without proc/
/obj/item/var/held           var
/proc/global_helper          global proc
```

Every `/obj/item/foo` declares `/obj/item` again: 212,000 type rows for 41,000 types. After indexing,
the largest declaration of a path is kept and the others are deleted with their search rows.
Inheritance is kept once per file, so removing a file removes only what that file said.

A type that only its procs declare (`/obj/item/pen/sleepy/Initialize()`) gets a row with the flag
`implicit`, after dedupe, because only the whole index shows that no file declares it.

## 3. Calls

`resolve.py` finds the target of a call from its text, its caller and its file. The first rule that
fits wins:

```
exact path                 exact
"." and ".."               the same proc, or the nearest parent that defines it;
                           an engine proc such as New or Click is builtin
"/..."                     type, declared or exact
"receiver.name"            type of the receiver, then up its parents
bare name                  the caller's type and its parents (src is implicit)
                           /proc/name
                           a #define (macro)
                           a builtin
                           the only one in the file, or in the code (file-local, unique)
                           the common parent of all candidates (virtual)
                           ambiguous
```

`virtual`, `unique`, `file-local` and `ambiguous` are guesses. A check that has to know the callee should
skip `virtual`, `unique` and `ambiguous`, as `missing.py` and `misordered.py` do.

**Receivers** are typed from left to right: `src`, `usr`, a parameter, a local, a var of the type, a
global, a builtin such as `loc`. `if(istype(x, /type))` narrows `x` inside its block, and the
innermost block counts. `!istype` and `||` do not narrow.

**Virtual calls.** `attack_hand` is defined on `/atom`, `/turf` and many more. A call from an unrelated
type goes to the deepest common parent that defines the proc, `/atom/proc/attack_hand`. Queries that
start at an override look for calls to its parents too (`query.dispatch_base_paths`).

### Declared by macros

SS13 code declares globals, verbs and subsystems with macros. None of their names is built in:
`resolve.py` expands each top-level call with the indexed `#define` bodies (parameters, `##`, nested
calls, eight levels) and reads the result.

* `SUBSYSTEM_DEF(air)` and `GLOBAL_DATUM_INIT(...)` expand to `var/` declarations: typed globals.
* `ADMIN_VERB(...)` and `GAME_VERB(...)` end in a proc header without a body. The indented lines below
  the call are its body.
* `SUBSYSTEM_DEF(air)` ends in a type path. The indented lines are vars of that type.

The parser cannot tell the last two apart, because the `#define` is usually in another file. It stores
the body as `/__macro__/NAME/LINE`, and `materialize_macro_procs` gives it its real path before calls are
resolved, on every refresh. A body whose macro ends in anything else is dropped.

What an expansion declares inside its own braces gets no symbol. A call to such a proc resolves to its
path as `declared`, and the argument checks skip it.

### Signals and callbacks

These calls do not name their target directly. The parser records them in `signals`, or as an edge:

| code | what is stored |
| --- | --- |
| `RegisterSignal(target, SIGNAL, PROC_REF(handler))` | a `register` row and an edge to the handler |
| `SEND_SIGNAL(target, SIGNAL)`, `SEND_GLOBAL_SIGNAL`, `SEND_TRANSPORT_SIGNAL` | an `emit` row |
| `ADD_TRAIT(x, TRAIT_Y, source)` and its relatives | an `emit` row for `SIGNAL_ADDTRAIT(TRAIT_Y)` |
| `CALLBACK(obj, PROC_REF(proc))`, `addtimer`, `INVOKE_ASYNC` | an edge to `obj.proc` |

Each `emit` row gets an edge to every handler of the same signal, marked `synthetic = 1`. Two signals
with different fixed arguments, `COMSIG_X("flip")` and `COMSIG_X("spin")`, are not linked. A handler that
is only a guess is not linked either, and neither is a trait held in a variable: that would add 14,000
edges, against 1,200 real ones.

## 4. Search and context

**A question** of two or more words goes to `rank.py`. `search_fts` has one row per symbol with these
fields: name, owner path, in-game name of the type, arguments, doc comment, doc comment of the type,
body. SQLite's `bm25` picks 400 rows, and `rank.search` scores them with BM25F, so a rare word counts more
than "check" or "user". Priors for the name, the number of callers, overrides, depth and kind follow.

**A name or a path** goes to `path_search` in `query.py`: exact names, parts of paths, words joined with
an underscore, two words written as one (`knock down`, `Knockdown`), and full text. `symbols_path_tri` is
a trigram index that gives the same result as a `LIKE` scan. `store.camel_words` adds the words of
`RegisterSignal`, since FTS5 keeps such a name in one piece.

The weights are constants at the top of `rank.py` and in `query.py`. They were set on question sets that
left with the `eval` command. The last commit that has them, and the measurements, is 9eb9401. Bring them
back before changing a weight: most ideas that looked good lowered the result.

**A context bundle** (`context.py`) starts with the hits, then adds the base proc that two or more of them
override, then callees and callers of one step, and stops at the token budget. A base with more than
50 definitions is a framework hook such as `Initialize` and is left out. The cost of a block is its
rendered text at 3.0 characters per token, rounded up for each part, so a bundle never goes past its
budget. The tokenizer of current Claude models is not public, so the ratio is an estimate.

## 5. Storage

One SQLite file per repository, `<repo>/.oracle/oracle.db`, in WAL mode. `store.py` has the schema.
`SCHEMA_VERSION` goes up when a table changes, and also when the parser reads the same file differently:
a refresh would correct only the files it parses again. An index of another version is refused with the
advice to run `index --force`.

A file is unchanged when its time and size are, and its hash decides when they are not. With 64 or
more files to parse, a process pool does it, and the main process writes the results in file order,
so ids are the same as in a serial build.

### Index consistency

Readers only ever see a complete index. `run_index` and `ensure_fresh` are each one `BEGIN IMMEDIATE`
transaction over the schema, the files, dedupe, call resolution and the `meta` rows. A concurrent `ci`
reads the previous index until the commit, and a failure rolls back to it. Every read command holds one
snapshot (`store.begin_read`), so a refresh in the middle cannot mix two indexes. While a first build
has not committed yet, readers say so and exit 2.

`VACUUM` cannot run in a transaction, so `release_free_pages` gives back pages after the commit. A
second writer waits up to five seconds. `meta.needs_resolve` is set only by builds from before this
rule, and readers refuse such an index.

## 6. MCP server

`mcp_server.py` offers the same queries as tools. Each call opens its own read-only connection. Arguments
are clamped and answers capped.

Text from the repository can hold orders to an agent. `untrusted.py` puts it between markers whose id is
a hash of the text, so the text cannot close them, uses code fences longer than any in the text, and
lists lines that read like instructions to an AI.

## 7. Change impact: `ci/`

1. **Read the diff** (`diff.py`). `git diff --unified=0`, a file or stdin. Only `.dm` files count.
2. **Find what changed** (`changed.py`). Symbols whose lines a hunk touches. A deletion belongs to the
   proc around it. Changed code outside every symbol is listed as `unmapped`, which was the case in 25% of
   322 commits. For a `#define` or a `GLOBAL_*` entry, `define_users.py` finds the procs and vars that use
   the name, through other defines too.
3. **Find what is gone** (`removed.py`). The old text comes from the removed lines of a deleted file, or
   from git with `--base-rev`. Callers are found by name, but only among calls that lost their target, and
   for a member proc only in the type's family.
4. **Follow the callers** (`impact.py`). Seeds are the changed procs and the procs that read a changed var
   (`readers.py`): on the type, its subtypes, the parents that declare the var, and elsewhere through a
   typed reference. A walk over the calls goes outward level by level, in path order, so the same diff gives
   the same report. A call to a base proc counts for every changed override.
5. **Suggest tests** (`suggest.py`). A test that calls a seed comes first, then one that creates a type
   whose `New` or `Initialize` changed, then calls to affected procs by depth, then tests that name the
   changed file.

The index has to describe the new side of the diff. `stale_files` names files whose hash differs.

No list is cut silently: `limits` gives `shown`, `total` and `total_exact` for each, and the gates count
the total.

## 8. The checks

`ci`, `audit`, `check` and the MCP server list the same mistakes. Each kind has a module in `checks/`
with a function `find(codebase)` that yields a `Finding`: kind, place, subject and the problem in words.
`against` names the other side, such as the callee, when the line is right by itself. `Codebase` gives a
check the calls of a proc with their arguments, the definitions of a proc, and whether the diff
touched a line. In `audit` every line counts as touched.

**A new check** needs three things: the module, its kind in `KINDS` in `findings.py`, and its line in
`checks/__init__.py`.

What matters more than a sharper pattern is whether the wrong value can do harm: is the parameter
read, does any caller have a value, is the proc ever run. Any doubt counts as harm. Below is what each
check leaves out, and why. The numbers are from reading every finding in PsychonautStation.

**Old parameters** (`old_parameters.py`). Calls that fitted the parameters a changed proc had and do not
fit the new ones, and overrides that no longer match their parent. Calls inside the diff are skipped,
since their author had the new list in view. In 60 commits that moved a parameter it reported 8 places,
all real.

**Too many arguments** (`extra.py`). A call fits when the callee, a parent or an override below has a
parameter for each argument. 22 of 152 are mistakes and the rest are leftovers, so `--likely` leaves
them out. A handler given to `UnregisterSignal` is never listed when
the file registers it for that signal.

**Missing arguments** (`missing.py`). BYOND passes `null`, and the callee fails when it reads a member of
it. A parameter is needed when the callee does so before any test of it, or hands it to a proc that
does. It is not needed when it has a default, when the read stands under a condition on another
parameter, or when the conditions of caller and callee contradict each other. 21 of 26 were real.

**Misplaced parentheses** (`misplaced.py`). An `addtimer` without a delay whose `CALLBACK` ends in
something like one, and a type path before `||` or `&&` inside `istype`, `ispath` or `locate`. 7 of 7
were real. A timer without a delay is otherwise normal: it waits for the next tick.

**Mixed-up arguments** (`misordered.py`). An argument named like another parameter that the call gives
nothing or a bare number. When both have a type, the types have to be unrelated. Not listed:

* a call with an explicit `null` at the place of the like-named parameter;
* a habit: calls in three or more files pass that name at that place;
* a value that nothing reads, or that no caller ever gives (`flow.py`).

**Overrides in another order** (`misordered.py`). Listed when the body reads a parameter that the parent
has elsewhere and some call through the parent passes a value there. Not listed when the type is called
directly in its own order. `New` and `Initialize` are skipped, since they are called for the type itself.

**Procs that never run** (`replaced.py`). DM runs the last definition of a proc, and the one before it
through `..()`. A definition that a later one in the same file replaces is listed, unless it only returns a
constant, stands in the other branch of an `#if`, or has nothing the later one lacks. Two files are not
compared, since a fork may replace a proc on purpose. The opposite is listed too: an empty header above a
definition with `..()`, which ends that call there.

**Lines that cannot work** (`slips.py`). `x = x`, a `switch` value or list key twice, `min()` or `max()` of
one number, a var read where it was just found null. Left out is what does the same anyway: equal
values, equal bodies, `loc = loc`.

**Tried and dropped**, because it found nothing or too much: the same condition twice in an `else if`
chain, equal branches, comparing declared types alone (982 calls, most of them fine), hiding extra
arguments that are constants (some are real), and signal arguments in `ci`.

BYOND 516 confirms the rules above: extra arguments are dropped without a word, the last definition
wins, the first of two equal cases wins, and the last of two equal keys.

### Lists for people: `audit` and `check`

`grouped` in `findings.py` turns ten or more findings with the same words about the same proc into one.
`--likely` leaves out too many arguments and code that never runs (`never_run` in `flow.py`): a proc whose
name stands nowhere else, or a file that no `#include` in any `.dme` names.

`check.py` runs the checks without the impact walk (`find_mistakes` in `ci/mistakes.py`), in a third of
the time. Its default mode, `interaction`, keeps a finding when old code has a part in it: something a
changed proc left behind, or a line whose `against` was there before the diff. A proc that only moved
is not new (`_Before`). What is left out is counted, so a short list does not look like a clean one.

The action checks out the merge of the pull request with the target branch and compares it with its first
parent. That finds a call that fits the code the branch was made from, but not what the target has now.
Findings are workflow commands and a run summary, since both work with the read-only token a fork's pull
request gets. A comment would need `pull_request_target`.

### One signal: `signal_info.py`

`oracle signal` reads the comment and the return values around the `#define`, and the arguments of each
`SEND_SIGNAL`, from the source. `not_passed` names the parameters of a handler that no sender fills. It
stays empty when one sender could not be read.

## 9. Tests

`tests/helpers.py` writes DM files, indexes them, commits them and runs `ci` on a change. Most tests are a
few lines of DM and what the tool should say about them. A file is named after its subject, not after the
change that added it.

For a change that should not change results, index a real codebase before and after and compare
`audit --json`, `check --mode all --json` and `ci --json`.

## 10. Known gaps

* Calls whose name is only known at runtime: `call(target, "name")`, `new type_var(loc)`.
* A receiver without a type (`var/x = f()`), or one behind a call (`get_mob()?.foo()`).
* Calls in the body of a `#define`, and what a macro declares inside its own braces.
* The arguments of `GLOBAL_LIST_INIT(...)` have no caller. A global whose initial value uses a changed
  define is not followed.
* A `var` block with the names indented below it gives only its first var.
* Every `#if` branch is indexed, unless the index was built with `-D`.
* A new override adds no call, so `ci` lists it as changed and not what it affects.
* A proc removed from a file that still exists is named only with `--base-rev`.
* A damaged declaration inside a type block is not recovered on its own.
