# dm-oracle

dm-oracle finds bugs in BYOND / DreamMaker code that the DM compiler does not show. It is made
for Space Station 13 codebases and works on any DM code, not only on forks of tgstation.

DM accepts a lot of code that cannot work. You change the parameters of a proc, one of its callers
keeps the old ones, and the game still compiles without a warning. Someone notices when it goes
wrong in a round. dm-oracle reads the whole codebase, knows which call reaches which proc, and
lists such places with file and line.

Use it to

* check every pull request before it is merged,
* check your own change before you commit it,
* go through the old code once and clean up what is already broken.

It only reads code. It changes no files, runs nothing from the game, and sends nothing anywhere.

## Example

`open(mob/user, delay)` becomes `open(delay, mob/user)`, and one call is forgotten. The compiler
is silent. dm-oracle says:

```
still fits the old parameters (1)
door.dm:6  /obj/machinery/door/proc/open
    argument 1 is delay, was user; argument 2 is user, was delay

1 possible mistake where this change meets the rest of the code
```

## What it finds

| mistake | example |
|---|---|
| A call or override that still fits the old parameters of a changed proc | the example above |
| A call of a proc that the change removed | `explosion(src)` after `/proc/explosion` is gone |
| A call that leaves out an argument the proc needs | `smash(user)`, and the proc reads `table.loc` of a second parameter |
| An argument that reaches the wrong parameter | `heal(user, amount)` for `heal(amount, user)` |
| An override with its parameters in another order than its parent | `fire(user, target)` over `fire(target, user)` |
| A parenthesis in the wrong place | `addtimer(CALLBACK(src, PROC_REF(stop), 5 SECONDS))` runs at once |
| A proc that never runs, because the same file defines it again | a copied proc that kept its old path |
| A line that cannot do what it says | `x = x`, the same `switch` case twice, a var read where it is null |
| More arguments than the proc takes (often harmless) | BYOND drops the extra ones without a word |

Not every finding is a bug that players notice. In codebases it had not seen before, about three of
four likely findings were real mistakes, and the rest were harmless. So read a finding before
you change code for it. The numbers for each codebase are in
[docs/COMMANDS.md](docs/COMMANDS.md#audit).

## How to use it

### 1. Check every pull request

For a project on GitHub, add this file as `.github/workflows/dm-oracle.yml`:

```yaml
name: dm-oracle
on: pull_request
permissions:
  contents: read
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: SadSeal5/dm-oracle@main
```

That is all: no token, no other step, and it works for pull requests from forks. The findings are
marked on the lines of the pull request, as far as GitHub shows them (it stops after a few), and the
summary of the run lists them all. For a codebase the size of tgstation it takes about two minutes,
with `mode: all` up to four. A pull request without `.dm` files takes a few seconds.

| input | default | |
|---|---|---|
| `mode` | `interaction` | `interaction` lists only mistakes between the changed code and the rest of the code. `all` lists every mistake in the whole code, those of the pull request first. |
| `fail` | `false` | `true` fails the job when the change has a likely mistake. Old code never fails it. |
| `base` | | A branch, tag or commit to compare with instead of the target branch. |

```yaml
      - uses: SadSeal5/dm-oracle@main
        with:
          mode: all
```

To look through the whole code now and then, without a pull request, use `mode: all` in a workflow
with `on: workflow_dispatch`.

### 2. Check code on your computer

You need Python 3.11 or newer, and git.

```bash
pip install git+https://github.com/SadSeal5/dm-oracle
cd path/to/your/game

oracle check                     # what you changed since the last commit
oracle check --base origin/main  # what your branch changed
oracle check --mode all          # every mistake in the whole code
```

If the `oracle` command is not found, write `python -m oracle` instead. The first run reads the whole
code, about a minute for 1.25 million lines. Later runs read only the files that changed. What it
knows is kept in the folder `.oracle` of your game, so add that to `.gitignore`.

To list the mistakes of one folder only:

```bash
oracle index
oracle audit code/modules/mining --likely
```

### 3. Look things up

The index also answers questions about the code that a text search cannot:

```bash
oracle callers /obj/item/proc/attack_self    # who calls this proc, also through a parent type
oracle impact /obj/item/proc/attack_self     # what can break when it changes
oracle overrides /obj/item/proc/attack_self  # which overrides skip ..()
oracle signal COMSIG_ATOM_ATTACKBY           # who sends it, with what, and who handles it
oracle search "set a mob on fire"            # find a proc by what it does
oracle ci --base origin/main                 # what a change affects, and which unit tests to run
```

### 4. Connect an AI agent

dm-oracle can serve the same answers over MCP, so that an agent looks up the right procs instead of
reading whole files:

```bash
pip install "dm-oracle[mcp] @ git+https://github.com/SadSeal5/dm-oracle"
oracle index
oracle mcp --print-config   # prints the lines for the settings of your MCP client
```

All commands and their options are described in [docs/COMMANDS.md](docs/COMMANDS.md).

## What it does not do

* It does not judge what the code is meant to do. A wrong number or a forgotten null check is
  usually not found.
* It does not replace the compiler, the linters of your project or a test in the game.
* It does not follow a call whose name is only known when the game runs, such as
  `call(target, "foo")()`.
* It does not read maps, icons or TGUI.

## Development

```bash
pip install -e ".[all]" ruff
python -m pytest -q
ruff check oracle tests
```

* [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how the parser, the call graph and the checks work,
  and which file does what
* [docs/DECISIONS.md](docs/DECISIONS.md): why it is built this way
* [docs/RISKS.md](docs/RISKS.md): what can go wrong

`.github/workflows/game-prs.yml` also checks the open pull requests of PsychonautStation every hour, see
[docs/COMMANDS.md](docs/COMMANDS.md#checking-a-games-pull-requests-from-here).
