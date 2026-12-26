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
oracle -r <repo> ci --fail-on-findings --base-rev HEAD  # mistakes in the change, or left behind
```

**What changed.** The report lists the changed symbols, everything that calls them directly or through
other procs, and removed symbols with the calls that still name them. A changed `var` line counts
for the procs that read that var. A changed `#define` or `GLOBAL_*(...)` counts for the procs and
vars that use it. Other changed code that belongs to no symbol is listed under "unmapped changes".

```
1 changed .dm file(s), 0 changed symbol(s), 1 removed symbol(s), 2 affected downstream
removed:  /proc/explosion (2 call sites)
affected: /datum/component/explodable/proc/detonate — because of /proc/explosion
```

**Which tests to run.** Closest first, each with its reason: tests that call a changed proc, tests that
create a type whose `New` or `Initialize` changed, tests that call an affected proc, and last tests whose
body names a changed file.

| Option | |
| --- | --- |
| `--base-rev <git-ref>` | Where the old text of the files comes from, usually the same as `--base`. Without it, a proc removed from a file that still exists is not named, and old parameters are known only for a header with its full path on one line. |
| `--depth N` | How many calls to follow. `0` lists only what changed. |
| `--fail-on-affected` | Exit 1 when anything downstream is affected. |
| `--fail-on-unmapped` | Exit 1 for changed code that belongs to no symbol. |
| `--fail-on-findings` | Exit 1 for a possible mistake. |

"Possible mistakes" (`findings` in `--json`) lists what the DM compiler accepts and still
goes wrong, in the lines of the diff or left behind by them. `audit` and `check` list the same kinds.

| Kind | Example |
| --- | --- |
| leaves out an argument the callee needs | BYOND passes `null`, and the callee reads a var of it before testing it |
| closes a parenthesis in the wrong place | `addtimer(CALLBACK(src, PROC_REF(stop), 5 SECONDS))` runs at once; `istype(thing, /obj/a \|\| /obj/b)` tests only `/obj/a` |
| gives an argument to the wrong parameter | `hit(user, word)` where `word` is the third parameter |
| still fits the old parameters | the diff changed the parameters of a proc, and this call or override was left as it was |
| calls something the PR removes | the proc is gone, and no parent has it |
| is defined again in the same file | only the last definition runs, so the code of the first is lost; or an empty header stops the `..()` of the last |
| has its parameters in another order than its parent | a call through the parent gives the override the wrong values |
| cannot do what the line says | `x = x`, a `switch` value or list key written twice, `min()` or `max()` of one number, a var read where it was just found null |
| passes an argument its callee does not take | BYOND drops it without a word; often harmless |

```
still fits the old parameters (1)
code/datums/components/life_link.dm:126  /atom/proc/set_hud_image_state
    argument 2 is hud_icon, was hud_state
```

Plain calls, `..()`, `CALLBACK`, `new` and `AddComponent` are covered. [ARCHITECTURE.md](ARCHITECTURE.md#8-the-checks)
says what each check leaves out, and why.

A list that is cut says so (`300 of 1,234`), and `--json` has `shown` and `total` for each under
`limits`. The gates count the total.

Run `oracle index` before `ci`, since the index has to describe the new code. When a changed file is
newer than the index, `ci` warns and lists it under `stale_files`.

In GitHub Actions, when you want the impact report and not only the mistakes:

```yaml
- uses: actions/checkout@v4
  with: { fetch-depth: 0 }
- run: pip install git+https://github.com/SadSeal5/dm-oracle
- run: oracle -r . index --quiet
- run: |
    BASE="origin/${{ github.base_ref }}"
    oracle -r . ci --base "$BASE" --base-rev "$BASE" --fail-on-affected
```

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

Files that did not change are skipped by their time and size, and by their hash when those differ. A tool
that keeps both on a changed file (`rsync -a`, `cp -p`) hides the change; `--force` reads everything
again. After a change the call graph is resolved anew, about 5 seconds for a large game. Other commands
can run meanwhile and see the previous index until the new one is complete.

`-D NAME[=VALUE]` evaluates `#if` blocks for a build and leaves out the inactive ones. `--strict` exits 1
when a file could not be parsed.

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

`impact` follows the callers of the callers: every proc to look at when this one changes.

## `overrides`

```bash
oracle -r <repo> overrides /obj/item/proc/attack_self
oracle -r <repo> overrides /obj/item/proc/attack_self --json
```

Every override of a proc, and whether it calls `..()`. The ones that do not are the types your change
to the base proc never reaches.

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

`oracle_search` works like [`search`](#find--search), and `ranked: true` or `false` chooses the kind. Of 212
questions written without sight of the code, 62% had the right proc in the first five. An agent
gets further when it adds words the code might use.

Before each call the server indexes the files that changed, so an agent that edits code gets answers
about the new state. This takes well under a second when nothing changed. `--no-auto-refresh` or
`ORACLE_AUTO_REFRESH=0` turns it off.

The code can hold a comment that gives orders to an agent. The server marks all text from the
repository as data and points out lines that read like instructions to an AI (`instruction_like_lines`).
That lowers the risk and does not remove it.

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

A Markdown bundle for a language model: an index, places and source, within a token budget.

```bash
oracle -r <repo> context "supermatter delaminate" --budget 12000 -o ctx.md
oracle -r <repo> symbol-context /obj/item/proc/attack_self --budget 8000
```

`context` starts from the best hits of a search, `symbol-context` from one symbol. Callees and callers of
these follow, and the base proc when several hits override it. `--no-expand` keeps only the hits. Each
proc comes with what its body depends on: the `#define` values it uses, the defaults of the vars it
reads, and the parent proc behind `..()`.

"supermatter delaminate" with a budget of 6,000 gives 15 symbols. The budget covers the whole text at an
estimated 3.0 characters per token. Set `ORACLE_CHARS_PER_TOKEN` lower, for example `2.7`, when your
model counts more tokens.
