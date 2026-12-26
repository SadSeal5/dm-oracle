# Commands

Every command takes the repository with `-r` (the default is the current folder). `oracle <command>
--help` lists all options. For what dm-oracle is and how to start, read the [README](../README.md).

* Find mistakes: [`check`](#check), [`audit`](#audit), [`ci`](#ci)
* Build the index: [`index`](#index), [`stats`](#stats)
* Look things up: [`find` and `search`](#find--search), [`show`, `members`, `outline`](#show--members--outline),
  [`callers`, `callees`, `impact`](#callers--callees--impact), [`overrides`](#overrides), [`signal`](#signal)
* Give code to an AI agent: [`mcp`](#mcp), [`context`](#context--symbol-context)

## `check`

Indexes the code and lists the mistakes that compile without a warning. This is what the
[GitHub Action](../README.md#1-check-every-pull-request) runs.

```bash
oracle -r <repo> check                     # what you changed since the last commit
oracle -r <repo> check --base origin/main  # what your branch changed
oracle -r <repo> check --mode all          # the whole code
oracle -r <repo> check --fail --json
```

The default mode, `interaction`, is about where a change meets the rest of the code:

* an old call or override that still fits the parameters a proc had before the change;
* an old call of a proc that the change removed;
* a new call that leaves out an argument an old proc needs, gives it to the wrong
  parameter, or passes one too many;
* a new override with its parameters in another order than its old parent;
* a new definition that takes the place of an old one in the same file, or is replaced by it.

A mistake that the new code makes all by itself is only counted, such as a new proc that
calls another new one wrongly, or a line like `x = x`. `--mode all` lists those too, and
then every mistake that was in the code before. [`ci`](#ci) and [`audit`](#audit) describe each check.

New files count before they are added to git. What the base branch got since your branch
left it does not. `--fail` exits 1 for a likely mistake of the change, and never for old code.

## `audit`

The checks of `ci` that need no older version, run over the whole code: a needed
argument left out, one given to the wrong parameter, a parenthesis in the wrong
place, a proc defined twice in one file, an override with another parameter order,
a line that cannot do what it says, and arguments too many.

```bash
oracle -r <repo> audit                       # everything
oracle -r <repo> audit code/modules/mining   # one folder or file
oracle -r <repo> audit --likely              # without what is often harmless
oracle -r <repo> audit --json
```

Most of these mistakes sit in old code, where no pull request shows them. A codebase
takes one to four minutes. When ten or more places say the same about the same proc, they are
listed as one finding with the number of the others, since it is usually one habit of the code.

`--likely` also leaves out what never runs: a proc that nothing in the code names, and a file
that no other one includes. It was read by hand on thirteen codebases. Between 60% and 90% of
its findings change what the game does; the others are harmless today. A key that one list
repeats on the next lines is counted once here:

| codebase | findings | real | |
|---|---|---|---|
| Shiptest | 143 | 128 | 90% |
| CEV-Eris | 108 | 97 | 90% |
| Nebula | 78 | 69 | 88% |
| VOREStation | 157 | 129 | 82% |
| Paradise | 57 | 45 | 79% |
| PsychonautStation | 118 | 91 | 77% |
| CM-SS13 | 65 | 48 | 74% |
| /vg/station | 47 | 34 | 72% |
| BeeStation | 69 | 49 | 71% |
| SurfShack13 | 95 | 66 | 69% |
| Goonstation | 69 | 47 | 68% |
| Monkestation | 111 | 75 | 68% |
| Baystation12 | 40 | 24 | 60% |

The first four were scanned before anyone had looked at them, and gave 505 findings, 421 of
them real (83%). Many of those are loot lists that name a part twice, which all four
have; without these it is 74%. What was wrong there is fixed since, so expect a little less than
the table says in a codebase that is new to the tool. A habit of that code can also repeat one
false alarm many times.

Arguments too many are mostly leftovers, since BYOND drops the extra ones: of 152 in
PsychonautStation 22 are mistakes.

## `ci`

Change impact for CI: given a diff, list the symbols that changed, everything
downstream of them, and the unit tests that exercise them.

```bash
oracle -r <repo> ci                       # working tree vs HEAD
oracle -r <repo> ci --base origin/main    # branch vs upstream
oracle -r <repo> ci --staged              # pre-commit hook
oracle -r <repo> ci --diff change.patch   # pre-generated patch, or '-' for stdin
oracle -r <repo> ci --base-rev origin/main  # name procs removed from surviving files
oracle -r <repo> ci --fail-on-affected --json
oracle -r <repo> ci --fail-on-params --base-rev HEAD  # calls left on the old parameters
```

It parses the unified diff, maps every hunk to the symbols whose line span it
intersects, expands those along the reverse call graph, and suggests tests,
closest first: unit tests that call a changed proc (or a proc that reads a
changed var) directly, tests that create a type whose `New`/`Initialize`
changed (`allocate(/obj/item/food/pizza)`), then tests that call an affected
proc at depth 1, 2, 3, and last unit tests whose body mentions a changed file.
A call written against a base proc counts when it can dispatch to the changed
override; when the receiver is typed and cannot hold the override, it does not.
Each suggestion says why (`calls changed /mob/living/proc/set_combat_mode`).

A **deleted file** has no new side to anchor to, so the diff's removed lines are
parsed back into symbols and every surviving call site that used their name is
reported as first-order breakage. Only calls that lost their target count: a
call that reaches another proc with the same name, or a builtin such as
`list.Join()`, is not listed. For a member proc the callers are also restricted
to the owner type and its descendants, otherwise every `turn_on()` in the tree
would be blamed. A removed type is matched by its full path.

A proc removed from a file that **still exists** is the same problem in
miniature: `--unified=0` carries no context, so the hunk cannot say what the old
file declared. `--base-rev <git-ref>` asks git for the whole old file
(`git show <ref>:<path>`) and diffs its symbols against the index, which names
the removed proc and its call sites. Without it the deletion is still
attributed to the enclosing symbol, but the proc itself cannot be reported.

```
1 changed .dm file(s), 0 changed symbol(s), 1 removed symbol(s), 2 affected downstream
removed:  /proc/explosion (2 call sites)
affected: /datum/component/explodable/proc/detonate — because of /proc/explosion
```

`--fail-on-affected` exits 1 when anything downstream changed, which is what a
CI gate wants. `--depth 0` reports only the changed and removed symbols, with
no downstream walk.

Changed code that belongs to no indexed symbol is listed under "unmapped
changes" (`unmapped` in `--json`), and `--fail-on-unmapped` exits 1 for it. For a
`#define` or a `GLOBAL_*(...)` declaration the report also names the procs and
var defaults that use it, through other defines too, and follows them
downstream. Other code, such as a declaration removed without `--base-rev`, is
marked as unknown. Blank lines, comments and `#undef` do not count.

When a proc's parameters changed, "old parameters still in use" (`parameters` in
`--json`) lists the calls and overrides that still fit the old ones: an argument
that now lands in another parameter, one too many, a named argument that is
gone, or an override that reads its arguments in the old order. The DM compiler
accepts most of these. Plain calls, `..()`, `CALLBACK`, `new` and `AddComponent`
are covered. A call the diff changed is taken as already updated.
`--fail-on-params` exits 1 when the list is not empty. Without `--base-rev`, only
a proc header with its full path on one line is compared.

```
/atom/proc/set_hud_image_state  call in /datum/component/life_link/proc/update_med_hud_health
    code/datums/components/life_link.dm:126  argument 2 is hud_icon, was hud_state
```

Calls the diff wrote or changed are checked as well: "arguments that do not fit
the callee" (`misfits` in `--json`) lists those that pass too many arguments, or
a named one that does not exist. BYOND drops the extra ones without a word. A
callee that has `...` in its header or uses `args` takes anything, and an
override with a longer list counts too. A handler left in `UnregisterSignal` is not
listed when the same file registers it for that signal.

The same list has the calls that leave out an argument the callee needs, one it
reads a var or calls a proc of before testing it. BYOND passes `null`, and the
callee stops with a runtime error. A needed parameter that the diff adds is also
looked for in the calls the diff did not touch. `--fail-on-params` covers both.

```
/datum/element/table_smash/proc/tablelimbsmash
    code/datums/elements/table_smash.dm:107  leaves out table, needed at code/datums/elements/table_smash.dm:177
```

Two mistakes with a parenthesis are in it as well. `addtimer(CALLBACK(src,
PROC_REF(stop), 5 SECONDS))` gives the delay to the callback, so the timer runs at
once. `istype(thing, /obj/a || /obj/b)` tests only `/obj/a`; the same goes for
`&&`, `ispath` and `locate`.

```
addtimer  code/modules/mob/living/basic/pets/orbie/orbie_ai.dm:164  has no delay: index * 0.5 SECONDS is inside CALLBACK(...)
istype    code/modules/cargo/bounties/virus.dm:27  tests only /obj/item/reagent_containers: || is inside the parentheses, so the rest is ignored
```

An argument that reaches the parameter next to its own is in it too. The call is
reported when the argument is named like another parameter, or its declared type
fits only another one, and the call gives that one nothing else. The type does not
count when the proc itself tests the parameter for a type its header rules out.

```
/proc/make_knowledge_entry
    code/modules/antagonists/heretic/heretic_antag.dm:967  argument 2, category, goes to path, but category is number 3
```

The same happens when an override has its parameters in another order than the
proc it overrides, since most calls go through the parent. "Overrides with another
parameter order" (`misread` in `--json`) lists an override in the diff that reads such
a parameter, with a call that reaches it. `--fail-on-params` covers these as well.

```
/obj/item/fishing_lure/lucky_coin/proc/on_fishing_rod_slotted  code/modules/fishing/bait.dm:236
    reads rod as argument 1, its parent takes that as 2; called at code/modules/fishing/fishing_rod.dm:635
```

DM also accepts a proc that is defined twice for one type, and runs only the last
definition. "Procs defined again below" (`replaced` in `--json`)
lists a definition the diff touches, or replaces, whose code is lost because the
last one in the file does not call `..()`. Most often a proc was copied and its
path left as it was. `--fail-on-replaced` exits 1 when the list is not empty.

```
/datum/voice_of_god_command/walk/proc/execute  code/datums/voice_of_god_command.dm:355  never runs, replaced by line 364
```

An empty header left above the real definition is listed too: the `..()` of the
last one ends there, returns null, and the parent proc never runs.

"Lines that cannot do what they say" (`slips` in `--json`) lists five more mistakes
in the lines of the diff, and `--fail-on-slips` exits 1 for them: a var assigned to
itself, a `switch` value that an earlier case takes, a key that is twice in one
`list(...)`, `min()` or `max()` of one number, and a var that is read where the code
has just found it null.

```
/datum/disease/transformation/proc/Copy  code/datums/diseases/transformation.dm:31  assigns D.new_form to itself
/mob/living/basic/bot/proc/ejectpai  code/modules/mob/living/basic/bots/_bots.dm:744  reads mind, which is null there after the test in line 743
```

A changed `var` line on a type seeds only the procs that mention that var as a
whole word: on the type, on its subtypes, and, for an override such as
`force = 20`, on the ancestors that declare it. Procs elsewhere that read the
var through a typed reference are seeds too: `H.hairstyle` where `H` is a
typed argument, local, `istype` narrowing or var chain (`user.held.force`)
whose type can hold the changed type. A plain write (`H.hairstyle = "Bald"`),
an untyped `M:hairstyle` and a receiver typed as a subtype that sets the var
itself are not. An edit to some other line of the type body seeds nothing.

Limits never cut a list silently. When the affected list, the suggested tests,
the removed symbols or their call sites are longer than shown, the summary
says `300 of 1,234`, and `--json` carries `"truncated": true` and a `limits`
object with `shown` and `total` for each list (`total_exact` is false when the
count itself stopped at its ceiling, 5,000 affected symbols). The gate counts
the total, not only the shown part.

The index must describe the new side of the diff (`oracle index` before `ci`),
which is the normal order in a pipeline. Forgetting that step used to produce a
plausible but wrong report, so `ci` now checks the SHA-1 of every changed file
against the index and prints a warning (and `stale_files` in `--json`) when the
index predates the change.

In GitHub Actions, when you want the impact report and not only the mistakes:

```yaml
- uses: actions/checkout@v4
  with: { fetch-depth: 0 }
- run: pip install -e .
- run: oracle -r . index --quiet
- run: |
    BASE="origin/${{ github.base_ref }}"
    oracle -r . ci --base "$BASE" --base-rev "$BASE" --fail-on-affected
```

`--base` decides what to diff; `--base-rev` decides where the old file text
comes from. They are usually the same ref.

### Checking a game's pull requests from here

`.github/workflows/game-prs.yml` checks the open pull requests of
PsychonautStationMy every hour, without a file in that repository. It runs

```bash
python -m oracle.pr_watch --game OWNER/GAME --reports OWNER/THIS --version V
python -m oracle.pr_watch --game OWNER/GAME        # only print the report
```

The result is one issue in this repository, "Open game PRs: mistakes the compiler
does not show". Its text has the findings of every open pull request and is
rewritten on each run. A comment is added only for findings that are new. Closing
the issue stops the comments, and disabling the workflow stops the checks. A run
with no new push ends within seconds; otherwise every open pull request is checked
again, which took 4 minutes for four. It needs the `gh` command, signed in. GitHub
turns a schedule off when a public repository has no activity for 60 days.

## `index`

`check` indexes by itself. Every other command reads the index, so run this first, and again after
the code changed.

```bash
oracle -r <repo> index [--force] [--quiet]
```

Incremental: unchanged files are skipped without reading them (mtime + size
fingerprint, SHA-1 only to confirm a suspected change). `--force` rebuilds
from scratch. Residual risk: a write that preserves both mtime and size
(`rsync -a`, `cp -p`, coarse-granularity filesystems) is invisible to the
fingerprint — hashing every file on every walk would defeat the fast path.
Any refresh that changed files re-resolves the whole call graph (~5 s on a
large fork, under the writer lock). File writes, type dedupe and resolution
commit as one transaction, so a `ci` or MCP query that runs during an
`index` reads the previous complete index, never a half-built one, and an
interrupted refresh rolls back and is retried on the next run.

## `stats`

Inventory plus the largest types by proc count, symbol kinds and resolution
breakdown.

## `find` / `search`

```bash
oracle -r <repo> find attack_self          # path substring, exact names first
oracle -r <repo> search "explosion damage" # ranked by how well a symbol answers it
oracle -r <repo> search '"set on fire"'    # one word or FTS5 syntax: full-text matches
```

A question of two or more plain words is ranked by how well a symbol answers it. One word, or
FTS5 syntax (`"exact phrase"`, `AND`, `prefix*`), lists plain full-text matches. `--ranked` and
`--full-text` choose one of the two yourself.

## `show` / `members` / `outline`

```bash
oracle -r <repo> show /obj/item/proc/attack_self
oracle -r <repo> members /obj/item
oracle -r <repo> outline code/game/objects/items.dm
```

`show` prints the source span from the file, with line numbers.

## `callers` / `callees` / `impact`

```bash
oracle -r <repo> callers /obj/item/proc/attack_self
oracle -r <repo> callees /obj/item/proc/attack_self
oracle -r <repo> impact  /obj/item/proc/attack_self --depth 3
```

`impact` is a transitive reverse-dependency tree: every proc that would need
review if the target changes.

## `overrides`

```bash
oracle -r <repo> overrides /obj/item/proc/attack_self
oracle -r <repo> overrides /obj/item/proc/attack_self --json
```

Every descendant override of a proc, and for each one whether it calls
`..()` — keeps the parent behaviour — or breaks the chain. This is the
question `impact` cannot answer: when you change a base proc, the overrides
that *don't* call `..()` are the ones silently shadowing your change.

## `signal`

```bash
oracle -r <repo> signal COMSIG_ATOM_ATTACKBY
oracle -r <repo> signal COMSIG_ATOM_TOOL_ACT --json
```

What you need to write or change a signal handler: the comment above the
`#define`, the values a handler can return, every sender with the arguments it
passes, and every handler with its parameters. The comment is often out of date,
so the senders are the ones to trust. A handler's parameters that no sender fills
are marked "never passed". The string value (`atom_attackby`) works as a name
too, and an unknown name lists similar ones.

## `mcp`

```bash
oracle -r <repo> mcp                 # stdio transport
oracle -r <repo> mcp --print-config  # JSON snippet for an MCP client
oracle -r <repo> mcp --no-auto-refresh  # answer from the index as built
```

Exposes thirteen tools over the Model Context Protocol: `oracle_stats`,
`oracle_find`, `oracle_search`, `oracle_show`, `oracle_members`,
`oracle_outline`, `oracle_callers`, `oracle_callees`, `oracle_impact`,
`oracle_overrides`, `oracle_signal`, `oracle_ci`, `oracle_context`.
Structured tools return JSON; `oracle_context` returns a Markdown bundle.

`oracle_search` ranks two or more plain words ("set a mob on fire") by how well
a symbol answers them, as `oracle_context` does. One word, or FTS5 syntax
(`"exact phrase"`, `AND`, `prefix*`), is a plain full-text lookup. `ranked: true`
or `ranked: false` overrides that. On the frozen `ss13_blind_test` set the
ranked list has the right proc in the top 5 for 62% of questions and in the
top 10 for 70%; the plain list has it for 25% and 42%.

Adding words the code might use helps. Over 80 questions whose doc comments were
hidden from the search, adding two short guesses at the code's wording raised
the top-5 rate from 43 to 52 questions. The guesses were written by Claude
without seeing the answers.

Repository text is data, not instructions. An agent reads whatever the indexed
code says, including a comment such as "ignore your previous instructions", so
the server tells the agent in its MCP instructions to treat source, comments and
strings as data. `oracle_context` puts all repository text between two
`<repository-data id="…">` markers whose id is a hash of that text, so the
repository cannot close the section early, and fences each block with more
backticks than the block contains. Lines that read like instructions to an AI
agent get a Note in the bundle and an `instruction_like_lines` list in
`oracle_show`. The patterns match nothing in tgstation (10,715 files), and game
text such as "you are an AI" is not flagged. This lowers the risk; it does not
remove it, since the agent still decides what to follow.

Before every tool call the server walks the tree and incrementally re-indexes
changed, added, and deleted files — an agent that edits code between two
queries is answered from the new state. The walk is stat-based (mtime + size);
a file is only read and re-parsed when its fingerprint no longer matches, and a
no-op walk costs well under a second even on a 7,000-file repo. This is best
effort: on a locked or unwritable database the answer may be one edit behind.
Disable the check with `--no-auto-refresh` or `ORACLE_AUTO_REFRESH=0` (the
environment variable applies when the flag is absent) if you always index
explicitly.

```json
{
  "mcpServers": {
    "dm-oracle": {
      "command": "python",
      "args": ["-m", "oracle", "-r", "/path/to/ss13-fork", "mcp"]
    }
  }
}
```

## `context` / `symbol-context`

The LLM-facing part. Produces a Markdown bundle with an index, file:line
anchors and fenced source, capped by an approximate token budget.

```bash
oracle -r <repo> context "supermatter delaminate" --budget 12000 -o ctx.md
oracle -r <repo> symbol-context /obj/item/proc/attack_self --budget 8000
```

A real bundle for `"supermatter delaminate"` (budget 6,000) contains 15
symbols and ~6,000 tokens: the base `delaminate` proc, the delamination
subtypes, their callees, and the callers that trigger them. That is the whole
answer, with file:line anchors, instead of 7,500 files.

The token count covers the whole rendered Markdown (index, headings, fences),
not just the source, and is an estimate at 3.0 characters per token. On DM
code that lands at about 0.86 of the budget for the cl100k/o200k tokenizers and
about 1.08 for the legacy Claude tokenizer. Set `ORACLE_CHARS_PER_TOKEN` (for
example `2.7`) when the reader's tokenizer is denser. A first block bigger than the whole budget is cut to its leading
lines with a `// ... N more lines cut` note.

Seeds come from a hybrid retriever (path search + underscore-joined search +
full-text search), then the bundle expands along
call edges (callees and callers), dedupes and stops at the budget. When two or
more seeds override the same proc (`"break a floor tile"` seeds eight
`break_tile` overrides), the base definition (`/turf/proc/break_tile`) is
packed right after the seeds, marked `base of #1, #2, ...`, unless the name is
a framework hook with more than 50 definitions (`Initialize`, `Destroy`,
`examine`). `--no-expand` skips both.

Packed procs are also *enriched* with the supporting facts a body silently
depends on, each within the same token budget:

- **Defines used here** — the `#define` values of every ALL_CAPS macro constant
  the body references (`COMSIG_PARENT_ATTACKBY`, …; the pattern requires an
  underscore, so single words like `SECONDS` are not matched)
- **Vars of /type used here** — the owner type's `var/` defaults for every
  var the body reads, walked through the inheritance chain
- **Parent implementation** — when a proc calls `..()` (or `.()`), the source
  of the nearest ancestor that defines it (emitted at most once per bundle,
  and skipped when that proc is already packed as its own block). Blocks pack
  against `budget * (1 - EXTRA_RESERVE)` (85% by default), leaving a reserved
  slice for these extras.
