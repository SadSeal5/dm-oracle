# Architecture

This document records the parts of DreamMaker that made the design
non-obvious, and the algorithms that follow from them.

## 1. Grammar shape

`tree-sitter-dm` (SpacemanDMM) is permissive and path-oriented. The important
node types:

| node | meaning |
| --- | --- |
| `type_definition` | first segment of a type path (`/obj/...`) |
| `subtype_definition` | a nested segment (`/obj/item/...`) |
| `proc_definition` | `proc/foo(...)` with a body |
| `proc_override` | `foo(...)` inside a type body — no `proc/` prefix |
| `proc_declaration` | `proc/foo(...)` without a body |
| `var_definition` | `var/...` declaration |
| `var_assignment` | `name = value` (type-level default or var name) |
| `var_type` | declared type of a typed var (`mob/living/target`) |
| `preproc_def` / `preproc_function_def` | `#define` |
| `call_expression` | `foo(...)`, `x.foo(...)`, `..()` |
| `new_expression` | `new /obj/item(...)` |
| `field_expression` | `usr.client.foo` |
| `parent_proc` | `..` |

### Prefix forms

`mob/Destroy()` parses as `type_definition(mob)` containing
`proc_override(Destroy)`, with no `subtype_definition`. It declares a proc on
`/mob`, not a new type. Detection: a member child starts on the same source
line as the type path node.

`/obj/item` parses as `type_definition(obj)` → `subtype_definition(item)`.
Both are real type declarations.

### Bodyless types

A type with no members is flattened by the grammar: `/obj/empty` becomes
`type_definition` with two *sibling* identifiers (`obj`, `empty`) and no
`subtype_definition`. The tree-sitter `name` field points at the last
identifier, so reading only that field would index the type as `/empty`. The
parser joins the sibling identifiers instead.

The outermost `type_definition` of a nested path only carries the root segment.
It is skipped during indexing: emitting it would add a bogus `/obj` row for
every declaration in the repository.

### Typed variables

`var/mob/living/target` has no direct `var_assignment` child; the name lives
inside `var_type` → `var_subtype` → `var_assignment`. The parser searches
descendants for the first `var_assignment` and takes its identifier.

SpacemanDMM's access macros (`VAR_FINAL/mob/living/owner`, `VAR_PRIVATE/...`,
`VAR_PROTECTED/...`) are not `var` to the grammar, which parsed them as a type
path: the var vanished and a bogus `/datum/x/VAR_FINAL/mob/living/owner` type
took its place (766 such types on tgstation, including `owner` on every status
effect). Before parsing, a line-leading `VAR_FINAL/` is rewritten to
`var/final/` (likewise `var/private/`, `var/protected/`). The rewrite is the
same length, so byte offsets and line numbers still match the file on disk;
`private`/`protected` are stripped like `static` when the declared type is read.

### Deep proc headers

A proc header with seven or more type segments loses its body in the grammar.
`/obj/a/b/c/d/e/f/Initialize(mapload)` comes out as a header with an empty
block, and the body lines become siblings of it, `ERROR` nodes or invented procs
(`switch(dir)` read as an override of `switch`). Often the next procs in the file
are lost too. Before parsing, the segments between the root and the proc are
joined with underscores (`/obj/a_b_c_d_e_f/Initialize(mapload)`), again at the
same length. Only the parser sees that text: names, signatures and bodies are
sliced from the real source, where the joined identifier reads `a/b/c/d/e/f`, and
`_add_joined_levels` adds the implicit types of the levels in between.

### Damaged declarations

Some valid DM is a syntax error for the grammar: `4 SECONDS * x`, a multi-line
`#define` inside a proc, a raw string `@@...@`, a local named `final`, a macro
that takes an indented body. The error does not stay where it is. Recovery runs
on, and the procs behind it disappear or keep only their header line. In
`icons.dm`, one `#define` inside `getFlatIcon` hid 20 of the procs after it.

`recover.py` contains that. When a tree has an error, or an indented line at the
top level, a text scan lists the declarations at column 0. The scan knows
strings, embedded expressions, comments and brackets, but not the grammar. A
declaration whose node is absent, ends before its last line of code, runs into
the next one or has an error in its path or parameters is damaged. Damaged
declarations are blanked and the file is parsed again, until the rest is intact.
Each one is then read alone, in the first form that works:

1. as written, which is enough when the error came from another declaration;
2. simplified: comments blanked, and the constructs above replaced by something
   that means the same to the parser (`4 SECONDS` becomes `4.0000000`);
3. without its unreadable statements. The statements go back one by one under
   the header, as long as the result parses.

The third form still gives the symbol its full span and signature, and only the
calls in the dropped statements are missing. Every text has the length and line
breaks of the file, so offsets are valid and text is read from the real source.
A file whose first tree is intact is parsed once, as before.

On PsychonautStation, 173 declarations in 31 files needed this: 141 read as
written, 26 simplified and 5 in part. The last one keeps an error in its
parameters, but was and is indexed whole. The parse time of the whole tree did not change.

### Defines

`#define` is line-oriented, and the grammar is not a reliable source for it:
consecutive defines are nested inside each other, a define inside a mis-parsed
expression becomes an `ERROR` child, and a multi-line macro invocation
(`DEFINE_BITFIELD(...)`, `SUBSYSTEM_DEF(...)`) turns the rest of the file into
one `preproc_call` node. On a 7.5k-file fork that lost 445 of 6,857 defines,
including `IS_EDIBLE`, `MC_AVERAGE` and `QUEUE_SMOOTH`.

The parser therefore scans the source text for `#define` lines, blanking block
comments first so a commented-out define is not indexed, and joining `\`
continuations. A `#define` is collected wherever it appears, including inside a
proc body or a preprocessor conditional.

### Parameters

`mob/user` becomes `proc_parameter` → `inline_var_definition` → `type`. The
last path segment is the parameter name; the rest is its declared type. These
are stored in `params` and are the main source of receiver types.

### Local variables

Inside a proc body, `var/mob/living/target = user` is a `var_definition` whose
`var_type` node holds the declared path; the initializer is cut off at the
`var_assignment`, so the type is `/mob/living`. A `for(var/mob/M in range(3))`
loop produces an `inline_var_definition` instead, and the same
last-segment-is-the-name rule applies.

The name sits inside the `var_assignment`, so the sliced text is already the
type: `var/obj/item/item = x` is an `/obj/item`. (Stripping a trailing segment
equal to the name, as the parser once did, typed it `/obj`, and `var/list/list`
not at all: 1,914 tgstation locals are named after their own type.)

Locals are stored per proc path, so they are only visible inside the proc that
declares them — unlike type-level vars, which are inherited. Lookup order is
parameter, then local, then type-level var.

A `var/...` inside a proc body is therefore *not* also indexed as a type member.
The walker tracks whether it is inside a proc and suppresses `var`, bare
assignment, `verb` and type declarations there; `_extract_locals` owns them.
Without that, every local would appear as `/owner/var/name` and inflate the
owner type's member list (34k bogus rows on a large SS13 fork).

## 2. Canonical paths

Everything is normalized to an absolute DM path:

```
/obj/item                        type
/obj/item/proc/attack_self       proc
/obj/item/var/held               var
/proc/global_helper              global proc
```

A proc declared as `proc/foo()` inside `/obj/item` becomes
`/obj/item/proc/foo`. A top-level `proc/foo()` becomes `/proc/foo`.

## 3. Type dedupe

`/obj/item/foo` re-declares `/obj/item` every time. A 1.25M-line codebase
produces ~212k duplicate type rows for ~41k distinct types. After indexing, a
window function keeps the largest declaration per path (in the same
transaction as the file writes, so readers never see the duplicates):

```sql
ROW_NUMBER() OVER (PARTITION BY path ORDER BY (end_byte - start_byte) DESC, id)
```

and deletes the rest (including their FTS rows). Inheritance declarations are
deduped per file with `MIN(id) GROUP BY file_id, child, parent`: keeping one
edge per file is what lets `delete_file` remove exactly the edges that file
owned without erasing a declaration made elsewhere.

A type's body is captured from its direct `var_definition` / `var_assignment`
children. There is no `block` node for types, and including nested procs would
duplicate the whole subtree under every ancestor.

## 4. Resolution

Inputs: `callee_raw`, `caller_path`, `file_id`.

```
exact path?           → exact
".." / "."?           → same proc on the nearest ancestor that defines it
                      → engine proc (`New`, `Del`, `Click`, …) → builtin
"/..."?               → type / declared / exact
"receiver.name"?      → infer receiver type, walk ancestors
bare name?            → caller type chain (implicit src)
                      → /proc/name
                      → #define  (macro)
                      → builtin  (builtin)
                      → file-local / unique
                      → common ancestor of candidates (virtual)
                      → ambiguous
```

### Receiver inference

`_infer_receiver` resolves a dot-chain left to right:

1. `src` → caller's owner type.
2. `usr` → `/mob`.
3. parameter of the caller proc → declared type from `params`.
4. local variable in the caller proc → declared type from `locals`.
5. type-level var on the caller's ancestor chain → declared type from `var_type`.
6. global var, including those declared by macros (below); `global.x` skips
   steps 3–5.
7. builtin var (`client`, `loc`, `contents`, …).

Then `name` is looked up on that type and its ancestors.

### Globals declared by macros

tgstation declares its globals through macros. `SUBSYSTEM_DEF(tgui)` expands
to `var/global/datum/controller/subsystem/tgui/SStgui`, and
`GLOBAL_DATUM_INIT(manifest, /datum/manifest, new)` to
`/datum/controller/global_vars/var/global/datum/manifest/manifest`, a var of
the `GLOB` datum. The parser records every top-level macro invocation in
`macro_calls`; the resolver expands each one with the indexed function-like
`#define` bodies (parameter substitution, `##` pasting, nested invocations,
depth 8 — nothing about these macros is hard-coded) and reads the `var/`
declarations out of the result. An expansion that ends in a type path
(`SUBSYSTEM_DEF` ends in `/datum/controller/subsystem/tgui`) owns the macro's
indented body, so the typed vars declared there become vars of that type.
Before this, the 3,000+ `SSfoo.bar()` and `GLOB.x.bar()` calls on tgstation
were name-only guesses (`virtual`/`ambiguous`).

### Procs and types declared by macros

tgstation writes its verbs as a macro call followed by an indented body:

```
ADMIN_VERB(game_panel, R_ADMIN, "Game Panel", "Look at the state of the game.", ADMIN_CATEGORY_GAME)
	user.holder.Game()
```

`ADMIN_VERB` expands (through `_ADMIN_VERB`) to a `/datum/admin_verb/game_panel`
block, a `/client/proc/__avd_game_panel()` verb with a braced body, and finally
the bodiless header `/datum/admin_verb/game_panel/__avd_do_verb(client/user,
list/structured_args)`: the indented lines are that proc's body. `GAME_VERB(/mob,
x, ...)` likewise ends in `/mob/proc/__gvb_x(list/structured_args)`.

The parser cannot know this, because the `#define` usually lives in another
file. It indexes the body of every top-level macro call that has one as a
provisional proc, `/__macro__/NAME/LINE` with flag `macro`
(`parser._record_macro_body`), so the calls, locals and `istype` narrowings
inside it get an owner. Before any resolution, `materialize_macro_procs`
expands each invocation with the indexed `#define` bodies (the same expander
as the globals above, which also takes a variadic last parameter,
`verb_args...`) and keeps what follows the expansion's last top-level `;` or
`}`. When that tail is a proc header with no body, it is run through the parser
so the symbol gets exactly the path, kind, owner and params an ordinary
declaration of that proc would: `/datum/admin_verb/game_panel/proc/__avd_do_verb`,
with `user` a `/client`. The symbol keeps the invocation as its signature
(`ADMIN_VERB(game_panel, R_ADMIN, "Game Panel", …)`) and the comment above the
call as its doc, so the verb's name and description are searchable. A body
whose macro ends in anything else (`GLOBAL_LIST_INIT`, an unknown macro) is
dropped, and its calls go back to having no caller.
Nothing about `ADMIN_VERB` or `GAME_VERB` is hard-coded.

`SUBSYSTEM_DEF(air)` ends in a type path, `/datum/controller/subsystem/air`, and
the indented lines are that type's vars. The parser cannot tell the two apart,
so it also records the vars of every macro body under the provisional path. When
the tail is a type path the row becomes a type with flag `macro` and the vars
become its members; when it is a proc they are dropped, because there they are
locals. The step runs before type dedupe, so the row competes with ordinary
declarations of the type. On PsychonautStation this adds 143 subsystems and their
1,389 vars. A plain text scan finds 1,390; the other one is the block form of
`VAR_PRIVATE`.

This runs over the whole index on every resolve, so editing the `#define`
renames the procs and types on the next refresh. A body that was dropped comes
back only when its own file is parsed again. `ci` names a removed macro body the
same way, from the old file's text.

On tgstation 461 bodies become procs (`ADMIN_VERB` 278, `GAME_VERB` 47,
`GAME_VERB_HIDDEN` 28, `GAME_VERB_DESC` 24, `ADMIN_VERB_ONLY_CONTEXT_MENU` 18,
`GAME_VERB_SRC` 16, `GAME_VERB_PROC` 13, `GAME_VERB_PROC_DESC` 12, and nine
more macros with 25 between them). Their 4,116 calls had no caller and now
have one. Inside those bodies, receivers are typed by the injected params
(`user`) and by the owner type, so the guessed rows there (`virtual`,
`ambiguous`, `unresolved`, `file-local`, `unique`) went from 531 to 62. Over
the whole index they went from 2,258 to 1,786. A full build takes about 1.3 s
longer.

`..()` in a proc that no ancestor in the code defines is the engine's own proc
when the name is one (`/datum/New`, `/atom/Click`, `/atom/movable/Move`, …);
those are `builtin`. The engine set answers `..()` only: a member call
`loc.Enter(x)` on an `/atom` must still reach the code's `/turf/proc/Enter`
through name lookup.

A macro's expansion can also declare procs with a body of their own, besides the
one the indented lines belong to: `GAME_VERB(/client, keyUp, ...)` makes
`/client/verb/keyUp`, which the skin and other procs call. No symbol stands for
these. A call that names one resolves to its path as `declared`, instead of to a
proc of that name on another type, and the argument checks skip it: the index
does not know what it takes.

### Virtual dispatch

When a bare name has multiple candidates and none is on the caller's chain,
the resolver intersects the ancestor sets of every candidate's owner and
picks the deepest common type that defines the proc. That is the static base
of the virtual call, which is what an impact analysis wants.

Example: `attack_hand` is defined on `/atom`, `/turf`, `/obj/item`,
`/mob/living` …; a call from an unrelated type resolves to
`/atom/proc/attack_hand` with resolution `virtual`.

### Indirect invocation

SS13 procs are invoked indirectly through engine macros; the parser recognises
them in `collect_calls` and records the facts in the `signals` table:

* `RegisterSignal(target, SIGNAL, PROC_REF(handler))` (member form
  `target.RegisterSignal(SIGNAL, handler)` also works) — records a
  `register` row and, when the handler is a statically known proc reference,
  a real call edge of kind `signal` to that handler.
* `SEND_SIGNAL(target, SIGNAL)` — records an `emit` row; at resolve time each
  emission gets a *synthetic* call edge (`calls.synthetic = 1`) to every
  handler registered for the same constant, so `callers`/`impact`/`ci` reach
  signal handlers. Macro names and string values are aliased through the
  `#define` table (`#define COMSIG_X "comsig_x"`). Handlers that only resolve
  by guessing (`ambiguous`/`virtual`/…) are deliberately not linked.
  `SEND_GLOBAL_SIGNAL(SIGNAL)` and `SEND_TRANSPORT_SIGNAL(SIGNAL)` are the same
  macro with a fixed target, so their rows carry `SSdcs` and `SStransport`.
* A signal macro may take an argument: `COMSIG_ATOM_TOOL_ACT(TOOL_WELDER)`. The
  `signals` row keeps the argument. Emissions and handlers are linked by macro
  name, minus the pairs whose arguments are both fixed and differ: a sender of
  `COMSIG_MOB_EMOTED(key)` reaches the handlers of `"flip"` and `"spin"`, a
  sender of `COMSIG_MOB_EMOTED("flip")` only the first.
* `ADD_TRAIT(x, TRAIT_Y, source)` sends `SIGNAL_ADDTRAIT(TRAIT_Y)`, and
  `REMOVE_TRAIT`, `x.add_traits(list(...), source)` and `x.remove_traits(...)`
  send theirs the same way. The call keeps its own edge next to the `emit` row.
  Only a trait written as a constant is recorded, and trait signals link only on
  the same argument. A trait held in a variable, on either side, gives no edge:
  linking it to every trait would add about 14,000 edges on PsychonautStation,
  against about 1,200 real ones.
* `CALLBACK(obj, PROC_REF(proc))`, `CALLBACK(obj, .proc)`,
  `CALLBACK(obj, "proc")`, `INVOKE_ASYNC`, `addtimer(CALLBACK(...))` — a
  `callback` edge composed with the receiver (`obj.proc`), so the edge
  resolves on the receiver's type instead of the caller's chain.
* `PROC_REF(proc)` / `TYPE_PROC_REF(/type, proc)` / `GLOBAL_PROC_REF(proc)` —
  pure proc references; they never produce an edge of their own, only the
  enclosing `CALLBACK`/`RegisterSignal` does. `TYPE_PROC_REF` points at
  `/type/proc/name` directly, `GLOBAL_PROC_REF` at `/proc/name`.

`if(istype(var, /type))` blocks are recorded in `narrowings` with their line
range; the resolver uses the innermost containing range when resolving a member
call on `var`. `!istype` (with or without a space) and `||` disjuncts are not
narrowings.

## 5. Retrieval

`hybrid_search` has two rankers. A path or a single word goes to `path_search`.
Two or more words go to `rank.search`, after any proc or type whose name is
exactly those words joined ("bullet act" is `bullet_act`). `path_search` also
tops up a list that `rank.search` leaves short.

### Questions: `rank.py`

`search_fts` has one row per proc, verb, type and documented var. The fields are
split at case changes and underscores, stemmed, and stored: name, owner path,
in-game name of the type (`name = "Bluespace harvester"`), arguments, doc
comment, doc comment of the type, body. The type's name and doc come from the
same file only, so re-indexing one file never leaves another file's rows stale.

SQLite's `bm25` picks 400 rows, and `rank.search` scores those with BM25F: each
field is discounted by its own length, the weighted matches of a word are summed
over the fields, that sum saturates, and the result is multiplied by the word's
rarity. Then come the priors: the share of the name's words found in the
question, the number of callers, and penalties for overrides, deep paths, macro
bodies, and symbols that are not procs. The constants are at the top of
`rank.py`.

`path_search` counts matched path words, all worth the same, so "check", "user"
and "item" outvoted the one word that named the thing. That is why it scored 75%
on the older sets, whose questions share words with paths and doc comments, and
43% on questions written without sight of either.

Measured on PsychonautStation, recall@5 (MRR), old and new:

| set | questions | old | new |
| --- | --- | --- | --- |
| ss13_blind_test (frozen) | 212 | 91 (0.311) | 132 (0.465) |
| ss13_blind_dev | 100 | 40 (0.310) | 63 (0.467) |
| ss13 | 40 | 31 (0.729) | 33 (0.701) |
| ss13_dev | 134 | 87 (0.467) | 90 (0.522) |
| ss13_fresh | 39 | 32 (0.644) | 36 (0.798) |
| ss13_fresh2 | 42 | 37 (0.713) | 41 (0.768) |
| ss13_fresh3 | 34 | 29 (0.673) | 29 (0.757) |
| ss13_docs | 60 | 59 (0.971) | 58 (0.967) |
| ss13_docs_heldout | 60 | 60 (0.967) | 60 (0.975) |
| ss13_docs_holdout2 | 60 | 60 (0.970) | 60 (0.989) |

The weights were set on 1,100 doc-derived questions with the answer's own doc
comment hidden, plus every hand-written set except `ss13_blind_test`. That one
was committed before the ranker existed and measured once, after it was
finished. Keep it that way: report its total, do not read its misses.

Tried and left out: translating question words to code words with a table
learned from every doc comment and the name beside it (IBM model 1). It learned
sensible pairs (buy to purchase, money to credit, explosion to `ex`) but gained
nothing on the hand-written sets.

### Identifiers: `path_search`

`path_search` merges five candidate sources:

1. `find(query)` — path substring, exact names first.
2. `find(tokens_joined_by_underscore)` — `"bullet act"` → `bullet_act`.
3. `find(token)` per token (length ≥ 3).
4. Names equal to two nearby query words written as one (`_compounds`):
   "knock a mob down" looks up `knockdown` and finds `Knockdown`. Pairs are
   at most two content words apart, and only whole names are looked up, by
   the case-insensitive name index.
5. FTS5 `"token1" OR "token2" …` over path/name/signature/doc/body.

`_fts_query` passes text through as FTS syntax only when it contains an
uppercase `AND`/`OR`/`NOT`/`NEAR` or a `" * : ( )` character. FTS5 operators
are uppercase-only, so a lowercase "and" in "attack and defend" is prose and
the query becomes `"attack" OR "defend"`; treating it as an operator would
require the literal token "and" to be present.

Scoring (lower is better). Each weight is a `RANK_*` constant in `query.py`:

```
-300          name == query (single token), or name == joined    RANK_EXACT_NAME
-max(25·m²,   the larger of: m tokens present as path words       RANK_PATH_TOKEN
  80 - 2·p)   (plus 0.5 per other token in the doc comment) and   RANK_DOC_WORD
              the FTS bonus at FTS position p (floored at 0,      RANK_FTS_TOP,
              not for an exact name)                              RANK_FTS_STEP
-80           kind == proc                                        RANK_PROC
  0           kind == type
+20           kind is var or verb, or a proc declared by a macro  RANK_OTHER_KIND
-30           name is one of the query tokens (not exact)         RANK_NAME_TOKEN
+0.05·len     per character of path                               RANK_LENGTH
```

A proc declared by a macro (§4, flag `macro`) ranks with the other kinds. Its
name is generated (278 tgstation procs are named `__avd_do_verb`), and the
boilerplate words in its path matched questions about other things: ranked as
a proc, `/mob/dead/observer/proc/__gvb_do_not_resuscitate` came ahead of
`/mob/living/proc/revive` for "resuscitate and revive a dead mob".

`RANK_FTS_TOP` went from 40 to 80 over two changes, measured on the
hand-written sets (`evals/ss13.json`, `evals/ss13_dev.json`) and the three doc
eval sets (`evals/ss13_docs*.json`). `RANK_LENGTH` was briefly 0: that helped
the doc sets but dropped the 134-question developer set from recall@5 38% to
33%, because a short path is a good prior for the basic proc a developer asks
about (`/mob/living/proc/adjust_tox_loss`, not a subtype override). Setting
`RANK_NAME_TOKEN` to 0 likewise cost the hand-written set MRR (0.608 to 0.565).
Doc-derived queries are the symbol's own doc text, which favours full-text
matches; check every change on the hand-written sets too. About 50 settings
have been tried on these sets, so measured gains are optimistic.

Path words are the segments split on `/` and `_`, plus the camelCase words
of three or more letters (`store.name_words`: `RegisterSignal` gives
`register` and `signal`). Path words are not stemmed, so `damages` does not
match a `damage` segment. A compound from step 4 that equals a path word
counts as both of its query words.

A query token of two or more letters that is not a path word but appears in
the hit's doc comment adds `RANK_DOC_WORD` (0.5) to m. Doc words are compared
after a small suffix stemmer (`_stem`: plural, `-ing`, `-ed`), so "picked"
matches "pick" and "mixtures" matches "mixture". Before this, m counted path
words only: a hit whose path held two common question words ("check" and
"holder", "mob" and "up") scored 100 and beat the proc whose doc comment
answered the question, which only got the full-text bonus (at most 80). That
was the largest class of misses on the hand-written sets (28 of 87: the
expected proc was in the full-text top 20 but ranked 6th to 180th). The
weight was swept at 0.3 to 1.0 on `ss13.json` and `ss13_dev.json`; 0.4 to 0.6
all improve both, 1.0 helps `ss13.json` but costs the developer set MRR.
Counting the whole doc comment beat counting its first paragraph or first
200 or 400 characters. The doc-derived sets use the doc comment's first
sentence as the question, so this signal nearly saturates them (recall@5
98 to 100%); they no longer tell doc-matching changes apart, and the
hand-written sets are the check for those.

The path bonus and the FTS bonus do not add up; the larger one counts.
Previously the FTS bonus applied only when no path word matched, so one shared
word (`after` in `afterShuttleMove`, `card` in a type path) switched off the
full-text evidence entirely, and the proc whose doc comment matched the
question lost to any short path sharing one word. Taking the larger bonus
instead raised recall@5 on every eval set; measured on its own, the doc sets
gained 20 to 28 points.

### Vector layer

`embed.py` builds one vector per proc and type from path, doc comment,
signature and the first 1,200 characters of body, using model2vec
`potion-base-8M` (256 dimensions, static embeddings, CPU only). Vectors are
L2-normalized float32 blobs in `embeddings`; a query does a full matrix scan
(`matrix @ q`) and takes the top-k. At 106k symbols that is ~110 MB and ~10 ms
per query, which beats maintaining an ANN index.

The matrix loader checks the stored `dim` and the byte length of every blob
before reshaping. A partial re-embed with a different model would otherwise mix
widths, and `reshape(len(rows), -1)` would silently invent a third dimension
instead of failing.

`hybrid_semantic_search` is deliberately conservative:

1. Run lexical `hybrid_search`.
2. If the top hit is a proc whose name equals the query, or whose path
   segments cover every query token, return the lexical list unchanged.
3. Otherwise fetch semantic neighbours and fuse with weighted reciprocal rank
   fusion: `1.0/(60+rank)` lexical, `0.5/(60+rank)` semantic.

Rationale: on the 17-question gold set, pure semantic ranking scored
`MRR 0.668 · top-1 53%`, while lexical scored `0.941 · 94%`. DreamMaker names
(`attack_self`, `delaminate`) are already strong lexical signals, so vectors
are only worth consulting when the lexical ranker is unsure. The gate keeps
the semantic run at parity with lexical (`0.941 · 94%`) while fixing
natural-language queries such as *"how does the engine handle being hit by a
projectile"* → `/obj/projectile/proc/on_hit`.

## 6. Context bundles

`build_query_context`:

1. Seed from `find` (symbol-like query), `hybrid_search` (natural language), or
   `hybrid_semantic_search` with `--semantic`.
2. Add each seed's source span.
3. Add shared base procs: for each seed proc, its topmost ancestor definition
   (`/turf/proc/break_tile` for `/turf/open/floor/light/proc/break_tile`).
   A base that at least `BASE_MIN_SHARED` (2) seed blocks override is packed,
   as `base of #1, #2`, unless its name has more than `BASE_MAX_DEFINITIONS`
   (50) proc definitions in the index.
4. Expand one hop from seeds and bases: callees first, then callers (capped).
5. Dedupe by `path@file:line`.
6. Stop when the estimated token budget is exhausted; count drops.

Step 3 exists because a query about one behaviour often matches several
overrides and not the base, and the base is neither a callee nor a caller of
an override unless the override calls `..()`. Measured on tgstation (context
recall, 6k / 12k budget): ss13 0.702 / 0.830 → 0.702 / 0.851, ss13_dev
0.596 / 0.676 → 0.603 / 0.684, the three doc-derived sets unchanged at 12k
and 6k. One shared override is not enough: packing the base of every override
(threshold 1) lost a question on a doc set. The definition cap keeps out
framework hooks that two unrelated seeds share by accident: without it,
`/atom/proc/Initialize` (4,338 definitions, 705 tokens) took the place of an
expected caller on a doc set. A cap of 100 measured the same as 50.
Taking the nearest ancestor definition instead of the topmost lost the
`break_tile` gain: the nearest is often an intermediate override.

A block states each fact once: the index line gives the path and why the block
is there (`search hit`, `base of #1, #2`, `callee of #3`), the heading gives
the path and `file:line`, and the source's first line is the signature. Neighbours name their
seed by block number rather than by path. Before this, a block also carried a
separate signature fence and location line, and each neighbour repeated its
seed's path: render overhead averaged 134 estimated tokens a block, more than
the median block's source (116). It is now 70, so a 6,000-token bundle for
"supermatter delaminate" holds 15 symbols instead of 11.

`estimate_tokens` divides by `CHARS_PER_TOKEN` (3.0, overridable with
`ORACLE_CHARS_PER_TOKEN`) and rounds up. A block's cost is its rendered text:
index line, heading, location line, signature, fences and extras, not just the
source span, plus a fixed cost for the bundle header. Because each piece rounds
up, `bundle.tokens` is never below the estimate of `render()`, so a packed
bundle never renders past its budget. The one block that is always kept (the
first) is cut to its leading lines when it alone exceeds the budget.

Measured on 177 tgstation bundles (`evals/measure_tokens.py`): DM code renders
at about 3.4 characters per token with cl100k_base and o200k_base and about 2.7
with the legacy Claude tokenizer. The exact tokenizer of current Claude models
is not public, so 3.0 is a compromise; see R13 in [RISKS.md](RISKS.md).

`source_span` takes an optional line cache. A bundle usually pulls several
symbols from the same file (a type and its procs), and without it every symbol
re-reads and re-splits the whole file: a 46-block bundle touched 27 files but
did 46 reads before the cache.

`build_symbol_context` adds the owner type's vars, then callees and callers.
It packs no base proc: with one target there is no "several overrides" signal,
and an override that calls `..()` already gets its parent as a callee or as a
parent-implementation extra.

## 7. Storage

SQLite, WAL mode, foreign keys on. One database per repo at
`<repo>/.oracle/oracle.db`. The schema version is stored in `meta`; a mismatch
is refused with a `--force` hint instead of being silently accepted. The
version check runs *before* `init_schema`, because `CREATE INDEX` on a column
an older database lacks would otherwise fail with an opaque `OperationalError`.

Connections set `busy_timeout = 5000`, so a second *writer* (an `index` run
overlapping an MCP auto-refresh) waits up to 5 s for the lock instead of
failing immediately with "database is locked". Readers do not wait: in WAL
mode they read the last committed snapshot while a writer runs.

### Index consistency

Readers only ever see a complete index. `run_index` and `ensure_fresh` each
run as one `BEGIN IMMEDIATE` transaction that covers the schema (`create_schema`,
or `reset` for `--force`, both without a commit), every file write, type
dedupe (§3), call resolution (`resolve_all(commit=False)`) and the `meta`
updates. A concurrent `ci`, `impact` or MCP call therefore reads either the
previous index or the new one, never file rows whose duplicate types are not
collapsed yet or whose call edges have a null target. A failure or crash at
any point rolls back to the previous index; the rolled-back files keep their
old fingerprints, so the next refresh retries them. A forced rebuild keeps
serving the old index until it commits, and a first build that has not
committed yet has no tables, which readers report as "the index is still
being built" (exit 2 in the CLI).

Each read command also pins one snapshot (`store.begin_read`: a deferred
`BEGIN` plus the completeness check), so a refresh that commits while `ci` or
an MCP tool call runs cannot mix two index generations into one answer.
`oracle embed` writes and opts out.

Costs: the writer lock is held for the whole refresh, as before (resolution
already held it); the WAL grows to the size of the changed pages until the
commit, which for a full build is about the database size, as before. VACUUM
cannot run inside a transaction, so `reset` no longer vacuums: the rebuild
reuses the dropped tables' pages and `release_free_pages` runs
`incremental_vacuum` after the commit (new indexes are created with
`auto_vacuum = INCREMENTAL`; an older index without it keeps surplus pages on
its freelist). On tgstation (medians of 3 to 5 runs on a loaded 4-core
machine, so noisy) the times did not change beyond noise: full build 60.0 s
before, 57.9 s after; `--force` 66.0 s, 64.6 s; a 40-file refresh 5.5 s,
6.0 s (`index`) and 6.1 s, 6.5 s (`ensure_fresh`). The resulting index is
the same row for row.

Schema v5 added `file_id` to `inherits`, `params` and `locals`, so a re-index
replaces exactly the rows a file used to own instead of appending duplicates.

Schema v6 adds the signal/narrowing layer and durability markers:

* `signals` — `register`/`emit` rows (`kind`, `signal`, `target_raw`,
  `handler_raw`, resolved `handler_path`, caller, position).
* `narrowings` — `istype` narrowings (`proc_path`, `name`, `type`, line range).
* `files.size` — part of the mtime+size staleness fingerprint.
* `calls.kind` (`call`/`new`/`signal`/`callback`) and `calls.synthetic`
  (derived emission→handler edges), with partial indexes for the synthetic
  rows and the new `signals`/`narrowings` lookups.
* `meta.needs_resolve` — legacy. Builds before the one-transaction indexer
  (see "Index consistency") committed file rows with this marker set and
  resolved afterwards; a crash in between left it set. Readers still refuse
  such an index, `ensure_fresh` re-resolves it, and every build writes `0`.
* `meta.embeddings_dirty` — set whenever files are re-indexed (symbol ids
  change); `has_embeddings` returns false while it is set, so semantic search
  pauses until `oracle embed` re-runs and clears it.

The version check (`is_old_index`) runs before `init_schema` and also treats a
database that has tables but no `schema_version` row as a legacy (v0) index,
because `CREATE INDEX` on a column an older database lacks would otherwise fail
with an opaque `OperationalError`. Every entry point (CLI, indexer, MCP,
cross-fork connections) refuses such a database with the `--force` rebuild
hint.

FTS5 is external-content-free: rows are inserted explicitly with the symbol
id as `rowid`, so deleting a symbol requires deleting its FTS row first (the
indexer does this in `delete_file` and `_dedupe`).

Schema v10 stores the words of camelCase identifiers next to the path and
name in `symbols_fts` (`store.camel_words`): the row for
`/datum/proc/RegisterSignal` has path `/datum/proc/RegisterSignal Register
Signal`. FTS5's `unicode61` tokenizer splits `adjust_brute_loss` at the
underscores but keeps `RegisterSignal` as one token, so before v10 "register a
signal" could not reach it through full-text search. snake_case names get
nothing extra, so their bm25 scores are unchanged. Only these two FTS columns
change; `symbols.path` and `symbols.name` hold the identifier as written.

Schema v9 adds `symbols_path_tri`, an FTS5 trigram index over `symbols.path`.
`find` uses it for patterns of three or more characters instead of scanning
every symbol, then applies the same `LIKE` filter, so results match a scan.
Unlike `symbols_fts` it is external-content (`content='symbols'`) and kept in
step by two triggers on `symbols`. A full build (a forced rebuild or a new
index) drops the triggers, writes every symbol, then recreates them and
rebuilds the index in one pass (`suspend_path_trigram`, `resume_path_trigram`).
Incremental runs keep the triggers, so edits and deletes stay in step.

Schema v10 adds `macro_calls`: top-level macro invocations (`name`, argument
text, line, typed vars of the indented body). The resolver expands them with
the indexed `#define` bodies to find the globals they declare (§4).

Schema v11 changes no table. The parser now indexes macro bodies as provisional
procs (§4). A v10 index has none, and a refresh would add them only for the
files it re-parses, so a v10 index is rebuilt.

Schema v12 adds `search_fts` (§5) and `search_vocab`, its word counts. A delete
trigger on `symbols` keeps the rows in step. The table adds about 20% to the
index file (470 to 569 MB on PsychonautStation).

Schema v13 changes no table. The parser now indexes procs on deep type paths
whole (§1). A v12 index holds them cut short or not at all, and a refresh would
fix only the files it re-parses, so a v12 index is rebuilt.

Schema v14 changes no table either. It marks the indexes that hold damaged
declarations whole (§1).

Schema v15 adds type rows with the flag `implicit`. `/obj/item/pen/sleepy/Initialize()`
declares a type that may have no line of its own in any file. The row covers the
type path in the first such proc header, in file order. It is written after
dedupe (`_sync_implicit_types`), because only the whole index shows that no file
declares the type, and it gives way as soon as one does. Without it, `new` on
such a type stayed unresolved. On
PsychonautStation this adds 1,086 types, 310 of them declared by `ADMIN_VERB`
bodies, and resolves the 33 `new` calls that were left.

Schema v16 changes no table. It marks the indexes that hold the signals sent
through `SEND_GLOBAL_SIGNAL` and `SEND_TRANSPORT_SIGNAL` and the signals that
take an argument (§4).

Schema v17 changes no table. It marks the indexes that hold the signals sent by
adding or removing a trait (§4).

Schema v18 changes no table. It marks the indexes that hold the types and vars
declared by macros such as `SUBSYSTEM_DEF` (§4).

`run_index` first decides which files to parse (stat, then read and hash only
what changed). With 64 or more to parse, it parses them in a fork-based
process pool (`index --jobs`, default one per CPU up to 8) and writes the
results in the main process in file order, so ids and rows match a serial
build. `ParsedSymbol.node` is dropped before results cross the process
boundary. Smaller refreshes, and `ensure_fresh`, parse in-process.

`embeddings` holds one row per symbol (`symbol_id` primary key), so switching
models replaces vectors instead of accumulating them. The active model name is
stored in `meta.embedding_model`; queries read it rather than assuming the
default. The in-process matrix cache is keyed by database path, file mtime, the
`embeddings_dirty` marker and model name, so a re-index or re-embed
invalidates it.

## 8. MCP server

`mcp_server.py` wraps the same query layer in `MCPServer` (mcp 2.x; `FastMCP`
was renamed). Each tool opens a short-lived SQLite connection, so the server is
safe to run alongside an indexing process. Tools return JSON strings for
structured data and a rendered Markdown bundle for `oracle_context`.

Repository text reaching the agent is untrusted (R5). `untrusted.py` holds the
three defences: `boundary_id` (the markers around a bundle's repository text
carry a hash of that text, which the text cannot contain), `fence` (a code
fence longer than any backtick run inside the block) and
`instruction_like_lines` (narrow patterns for text addressed to an AI agent:
"ignore previous instructions", chat-template tokens, "system prompt", a fake
`SYSTEM:` turn). The server's MCP instructions say that returned source is
data. The markers, fences and notes are part of the rendered text, so they
count against the bundle's token budget.

## 9. Multi-fork comparison

A merged database across forks was considered and rejected. DM paths are
repo-global identifiers: `/obj/item/proc/attack_self` exists in every fork, so
a merged index would store N rows for the same path and every query would need
a repo qualifier to stay meaningful. Instead each fork keeps its own index and
`multi.py` compares two of them.

`diff` loads `path → (kind, signature, body_hash)` for procs and types from
both indexes and classifies each path as shared, only-left, only-right or
changed. `body_hash` is the SHA-1 of the proc body computed by the parser, so
whitespace-level edits count as changes; that is intentional: the
point is to see divergence, not a semantic diff. For a type, the body is its
direct `var` declarations (including `parent_type`), so a changed default shows
up as a changed type instead of an always-empty body.

### Rename detection

A renamed symbol keeps its body and changes its name, so the signature is
useless as a key — only `body_hash` survives. `_detect_renames` therefore keys
the leftover `only_left`/`only_right` records by `(kind, body_hash)` and pairs
them when the match is unique on both sides and the body spans at least three
lines. The span guard matters: without it, every `return` proc in the tree
shares a hash and the pairing would be arbitrary. A pair is moved out of the
only-left and only-right lists, so a refactor shows up once instead of twice.

The same body in two places is not a rename, and the uniqueness requirement is
what rejects it: two candidates on either side means the body is not
distinctive enough to claim one.

## 10. Change impact

`ci.py` turns a unified diff into an impact report in five steps.

1. **Parse.** `git diff --unified=0` (or a patch file / stdin) is split into
   per-file hunks; only `.dm` files survive. A hunk's new-side range is
   `[new_start, new_start + new_count - 1]`; when `new_count` is 0 (pure
   deletion) the range collapses to the insertion point. `--- `/`+++ ` are only
   treated as headers before the first hunk, so a removed source line that
   happens to start with `-- ` is not mistaken for one.
2. **Map to symbols.** For each changed file, symbols whose line span
   intersects a hunk are selected. Deletions anchor at the new-side position,
   which still falls inside the enclosing proc, so a removed line attributes to
   the proc that contained it.
   Changed code that no symbol covers is collected as `unmapped`, one entry per
   run of lines, with the first line of its top-level construct
   (`GLOBAL_LIST_INIT(phobia_types, list(`). Without the entry the report would
   read as "affects nothing". A pure deletion counts when
   a removed line at column 0 sat between two symbols, or when the old file from
   `--base-rev` shows that no symbol held it. Stale files are skipped: their
   line numbers do not match. In 322 recent commits of PsychonautStation's
   history, 25% change such code, mostly defines and global lists.

   A `#define` or `GLOBAL_*` entry declares a name, and `define_users.py` finds
   the code that uses it: procs that mention it as a word (`GLOB.name` for a
   global), including in an argument default, var defaults, and the users of
   every define whose value mentions it. A define that its own file undefines
   again is looked up in that file only. The procs are reported at depth 1 with
   the name as their root, and the vars count as changed defaults (step 4). The
   search stops at 200 names or 5,000 users and says so in a note. Not covered:
   a global whose initial value uses the changed define, and arguments of a
   declaring macro such as `ADMIN_VERB(...)`. Checked against a plain text scan
   for 400 defines of PsychonautStation, it found 2,939 of 2,960 mentions inside
   procs and vars; the other 21 were such macro arguments.
3. **Recover removed symbols.** A deleted file has no new side and no index
   rows, so the removed lines are rebuilt into text (padded so line numbers
   match the old file) and parsed with `parse_source`. Every path the index no
   longer defines is a removed symbol. The index no longer knows who called it,
   so a proc's callers are matched by raw name, and only among calls that lost
   their target: they are unresolved, or fell back to the definition the removed
   proc overrode. A call that reaches another proc, or a builtin such as
   `list.Join()`, only shares the name. For a member proc the callers are also
   restricted to the owner's type family, or every `turn_on()` in the tree would
   be blamed. A removed type is matched by its full path. Those call sites enter
   the report at depth 1: they are broken now, not downstream.

   A proc removed from a *surviving* file is the same problem, but the hunk
   cannot describe the old file: `--unified=0` carries no context. With
   `--base-rev <ref>`, `git show <ref>:<path>` supplies the whole old file for
   every non-added diff entry (under `old_path`, so a rename in the same diff is
   read correctly), and its parsed symbols are checked against the index the
   same way. Without the flag, a surviving file contributes nothing and the
   deletion is only attributed to the enclosing symbol by step 2.
4. **Expand.** Seeds are changed procs, plus — for a type whose own `var`
   lines changed — the procs that read those vars: every proc whose body
   mentions a changed var name as a whole word (`\bname\b`, the match
   `context._referenced_vars` uses) and that runs with `src` of that type. That
   is its own procs, its subtypes' procs, and, when the line overrides an
   inherited var (`force = 20` on `/obj/item/hammer`), the procs of the
   ancestors up to the one that declares it. An edit elsewhere in the type body
   (a comment, the header) seeds nothing; a type whose var names cannot be
   determined falls back to all its member procs. A var read from outside the
   type (`I.force` in a `/mob` proc) is a seed when the receiver's type can
   hold the changed type: candidates come from FTS on the var name, each
   `x.name` / `a.b.name` match (not followed by `(` or a plain `=`) is typed
   with the call resolver's `_infer_receiver` (typed params, locals, `istype`
   narrowings, typed var chains, globals), and the type `U` must be the
   changed type or a subtype that does not set the var itself on the way down,
   or an ancestor within the override scope above. Untyped receivers, `:`
   accesses and chains through a call or index are skipped, so this can miss
   a read but does not guess one. The resolver is built once per run (about
   2 s on tgstation) and only when needed.
   A BFS over `calls.callee_path` walks callers outward, one SQL
   query per level and per chunk of 400 paths. Roots propagate outward with the
   frontier (`roots[caller] |= roots[callee]`), so each affected symbol can say
   which change it is downstream of. A call to a base proc can reach any changed
   override, so it takes the roots of all of them. Each level is walked in path
   order, so the same diff gives the same report. Symbols under the test prefix are skipped:
   tests are the verification step, not the blast radius.
5. **Suggest tests.** Every call edge out of a test proc is matched against
   the seeds (depth 0) and the affected symbols (their depth). The seeds
   matter most: `expand` reports only their callers, so before they were
   matched a test that called the changed proc directly was missed. A call
   recorded against a base proc matches an override target on a subtype of
   its owner (the reverse of `dispatch_base_paths`, walked over the few test
   calls instead of every target), unless the call's receiver is typed and
   that type is neither an ancestor nor a descendant of the override's owner.
   A test proc that is itself a seed (it reads the changed var) is suggested
   directly. Tests also reach code by creating objects through a helper
   (`allocate(/obj/item/sword)` runs `Initialize` through a dynamic `new`,
   which has no edge), so a type path passed as a call's first argument or to
   `new` counts as a creation of that type: it reaches a changed `New` or
   `Initialize` on the type or an ancestor. Tests that call a removed symbol
   (matched as in step 3) come with the direct ones; then, as a fallback, unit tests
   whose body mentions a changed file's stem, searched per word because FTS
   splits on underscores. Suggestions are ranked by depth, an exact call
   before a dispatch before a creation, and reported at the datum level
   (`/datum/unit_test/mob_damage`, not its `Run` proc), each with its reason.

**Old parameters still in use.** `signatures.py` compares the parameters of each
proc in the changed files with those the index has now. The old ones come from
the old file (`--base-rev`) or from the removed lines. For a proc whose list
changed it reads the arguments of every call that reaches it, with the same
helpers in `arguments.py` (`_call_problems`), and reports those that fitted
the old list and do not fit the new one. A call inside a hunk is skipped: its
author had the new list in view. Overrides are compared with the definition they
override, by position, and only a mismatch that the diff introduced is reported.
An override that is brought in line with its parent is not blamed for calls that
pass more than it used to take.

Measured on the 60 commits in PsychonautStation's recent history (of 1,024) that
moved, renamed or dropped a parameter, each on an index of its own tree. The check reported 8 places,
all of them leftovers when read by hand; four are still in the code. With the
other files of each commit put back to their old version, as if the call sites
had been forgotten, it found every broken call but one, which sits in the body
of a `#define`. The rule about corrected overrides was added after one false
report in that set. Not covered: calls written in a `#define`, `arglist()`, a bare
`new(...)`, a handler whose signal sends other arguments, and calls the index
does not resolve.

**Arguments the callee does not take.** For the calls inside the hunks the
question is not what changed but whether they fit at all, so they are compared
with the callee's parameters alone. A call fits when its callee, a parent (which
gets every argument through `..()`) or an override on a subtype has a parameter
for each argument. Run over all of PsychonautStation instead of a diff, it
reports 173 of about 170,000 calls. A separate text scan of the proc headers, which
does not use the index, contradicted none of them. Most are harmless leftovers,
such as a third argument to `UnregisterSignal`. On the 60 commits above it
reports 8 calls in 3 commits.

**Arguments the callee needs.** `needs.py` looks for the opposite mistake. BYOND
passes `null` for an argument a call leaves out, and the callee stops with a
runtime error where it reads a member of it. A parameter counts as needed when
the callee does that before any test of the parameter, or hands it to a proc,
to `..()` or to a macro such as `SEND_SIGNAL(user, ...)` that does. It does not
count when it has a default, or when the read sits under a condition on another
parameter: there the caller has chosen the branch. A condition on a var that got its
value from a test of the parameter, such as `has_target`, is a test as well. So is one on a var
that the parameter was copied to. Two things about the call itself count, too. When the read sits under
a condition on `gang` and `gang` is `user?.get_gang()`, a call without a user never gets there. And when
a proc calls another one of its own object, the two can contradict each other: `if(!boosted) spawn_elite()`
does not reach what `spawn_elite` does under `if(boosted)`. Only plain tests of one var are
compared, and only while neither proc has assigned it. Calls whose target the index
only guesses are skipped, and so is a `CALLBACK` outside `addtimer`, whose
runner can add arguments. Calls in the hunks are checked against all needed
parameters, and the other calls against those the diff added.

Run over all of PsychonautStation it reports 26 calls. Read by hand, 21 are
mistakes. The other five are fine: the branch that reads the parameter is not
reached, or a signal handler ends the callee first. Seven commits that fixed
such a call were found among 120 random small fixes; run on the code before
each of them, it names the call in five.

**Parentheses in the wrong place.** `misplaced.py` looks at the text of two kinds
of calls. An `addtimer` with no delay is reported when the last argument of its
`CALLBACK` looks like one: a number, a unit such as `SECONDS`, or a name that ends
in `time`, `delay` and the like. A timer without a delay is otherwise left alone,
since it is how DM code waits for the next tick. In `istype`, `ispath` and
`locate`, a type path followed by `||` or `&&` inside the parentheses is reported:
a path is never null, so `/obj/a || /obj/b` is `/obj/a`. All of PsychonautStation
has 7 such calls, and all 7 are mistakes. An eighth was fixed by its developers in
d5d8abb2a. Four of the seven are not found by the argument count, because the
callee takes the extra argument or is a builtin.

**Arguments at the place of another.** `order.py` compares names. An argument that is a
plain var with the name of another parameter is reported when the call gives that
parameter nothing, a bare number, or another misplaced argument. Many calls do this
on purpose: `implant(user)` puts the user in the place of a target. So when both the
var and the parameter it reaches have a type, the two have to be unrelated, and two
parameters of the same type never count. Without a matching name, the declared types
decide, if the var fits exactly one other parameter. In all of PsychonautStation this
names 28 calls. In 15 the game does something else than the call says. The other 13 do no
harm today, for example because two swaps cancel out, or because no caller sets the value. Before the two rules about types and free
places it was 238 calls, most of them right.

Two signs say that a call is meant that way. One is an explicit `null` at the place of
the like-named parameter, as in `close_machine(null, user)`. The other is habit: when the calls
in three or more files pass the same name at the same place, and more than pass it to the
like-named parameter, it is how the proc is used. `key_name(user)` alone was 82 findings in
Goonstation. Counting files and not calls keeps the mistake that one file repeats. A
call is also right when an override below takes a var of that name or type there.

**Values that cannot matter.** The names say that two parameters are mixed up, not that it
does anything. `flow.py` follows the value to find out. A mix-up is left out when the callee, its
overrides and what they reach through `..()` read neither of the two parameters. It is left out
as well when the value is a parameter of the caller that no call ever gives, directly or through
other procs that only hand on theirs. Any doubt counts as a value: a proc without
a known call, a signal handler, an unresolved call of that name, a `PROC_REF` that is kept
somewhere, a default that is not empty. An empty value at a parameter with a default still counts, since
an explicit null replaces the default. For an override in another order the same test applies to each call.

**Overrides in another order.** A call through the parent type passes the parent's
parameters. An override is reported when its body reads a parameter that the parent has
at another position, and some call or signal really passes a value there. A parameter
that only a bare `..()` hands on does no harm. Of 70 overrides with a different order,
21 are left. Ten of them change what the game does; the other eleven read a value that
nothing passes or uses today, so they wait for the next change to become a bug. `New` and `Initialize` are skipped,
since they are called for the type itself.

Most differences are deliberate: a type that has its own order, and is called with it. So an
override is left out when calls elsewhere reach it directly and none of them uses the
parent's order (its own recursion does not count), when an override between the two already
has the same order, and when the types show that a parameter was only renamed. A call through the parent does
not count when it gives a name or a type that only the override has there, or when it stands
in a proc that the type replaces without `..()`.

**Lines that cannot work.** `slips.py` has five patterns that need no guess about the
intent. What compiles to the same is left out: a key with the same value twice (except an amount
of a type or file on the next line, which was to be added up), a key whose first value is empty, a case with
the same body as the first, a single case before the group that repeats it, `loc = loc`, which places
the object again, and a static var read through null. `x = x` counts only when another var could have
been meant: a parameter that hides a var of the object, or one with `x` in its name. `max()` of a plain sum works as a
sum, so only a difference counts there. In a file that is not UTF-8 different letters look the same,
so keys with such letters are skipped. BYOND
516 confirms them: the first of two equal cases wins, and the last of two equal
keys. Tried and dropped, since they found nothing or nothing wrong: the same condition
twice in an `else if` chain (always a second `prob()`), equal branches, and a named
argument that is also given by position (the named one wins). Comparing the declared types
of arguments and parameters alone was dropped too: 982 calls differ, and most of
them work, because DM checks no types.

All three were also run on the code of August 2025. In the 16 months since, about 27
findings were added. Three of the old ones were fixed by the developers in just the way the
report suggests: `ChangeTurf(type, flags)`, `receive_damage(..., damage_source)` and
the order of `transition_filter`.

**The whole tree.** `audit` hands the same checks every line as touched. Ten or more findings
with the same words about the same proc become one, with the other places listed (`grouped`
in `findings.py`); `ci` lists each, since a diff rarely has that many. Arguments
too many come last, since most are harmless: 22 of 152 are mistakes. `--likely` leaves them out, and
also findings that cannot run (`never_run` in `flow.py`): in a proc whose name stands nowhere but in its
own header, comments aside, and in a file that no `#include` names. The include test needs a `.dme`, and looks at all
of them and not only at what the main one reaches, since some games swap in the map they build. Only one
harmless group is left out, a handler in `UnregisterSignal` that the file registers
for that signal (18 calls, none a mistake). Other rules were looked at and dropped.
Extra arguments that are only constants look harmless, for example, but they
include real ones, such as `gib(TRUE, FALSE, TRUE)` in rites.dm.

**Procs that never run.** DM runs only the last definition of a proc, and the one
before it when that calls `..()`. `replaced.py` lists a definition that a later
one in the same file replaces without `..()`, when the diff touches either.
Bodies that only return a constant are left out, and so are the two branches of
an `#if`. Definitions in two files are left out as well: which one is last
depends on the `.dme`, and a fork can replace a proc from another file on
purpose. So is a definition whose lines the later one all has, in the same order, with or without
`src.`: nothing is lost. PsychonautStation had 13 such definitions; in 11 of them working code was lost.

The opposite case is listed too: a header with no body above a definition that
calls `..()`. That call ends in the empty one and returns null, so the parent
never runs. BYOND 516 confirms it. PsychonautStation has none; a ported vampire
spell had one, and refused every target. An earlier definition that has a body
but no `..()` is not listed, since leaving the parent out can be meant.

`--fail-on-affected` turns the report into a gate: exit 1 if the affected set
is non-empty, counted before `--limit` cuts it. `--fail-on-unmapped` does the
same for unmapped changes, and `--fail-on-params` for the argument checks,
`--fail-on-replaced` for procs that never run and `--fail-on-slips` for lines that
cannot work.

No list is cut silently. The walk goes on past `--limit` (up to 5,000
affected symbols), test suggestions past their 10 (up to 200), removed symbols
are capped at 200 and their call sites at 20 each (counted over at most 2,000
candidate rows), and the seeds of one type at 1,000. The report's `limits`
object gives `shown`, `total` and `total_exact` for each list, `truncated` is
true when any of them was cut, and `notes` says the same in words, which the
human output prints.

Known blind spots: a *new* override adds no call edges, so it cannot appear in
the affected set even though behaviour changed (the changed symbol itself is
still reported); and a proc removed from a *surviving* file is only attributed
when the hunk still lands inside it, because `--unified=0` carries no context
lines to reconstruct the old side. `--base-rev` removes the second limitation
by reading the old file from git, at the cost of one `git show` per changed
file.

### One check for any project: `check.py`

`oracle check` and the GitHub Action (`action.yml`) run the checks above without the walk
that finds what a diff affects: `find_mistakes` in `ci.py`. On a merge of 1,192 files that
takes 112 seconds instead of 338.

**The two modes.** `interaction`, the default, keeps a finding when old code has a part in
it. What a changed or removed proc left behind always counts. For a wrong call, an override
or a proc defined twice the other side decides: the callee, the parent or the path itself.
It is old when a file outside the diff defines it, or when the old text of a changed file did
(`_Before`), so a proc that only moved is not new. A misplaced parenthesis and a slip have no
other side. What is left out is counted in the report, so a short list does not look like a
clean one. `all` adds the findings of `audit`, without those the change already has in other words.

**Often harmless.** As in `audit --likely`, arguments too many and code that never runs are
listed apart. New code counts even when nothing calls it yet, since it was written to be called.

**A removed override.** Its calls reach the parent proc now, and that works. They are in the
impact report but not a finding. In the merge above they were 5 of 14 findings. The other nine
were old calls in changed files, which `order.py` did not tell apart from changed lines. Now that
merge has one finding, an argument too many.

**On GitHub.** The action checks out the merge of the pull request with the target branch and
compares it with its first parent, so a call that fits the code the branch was made from, but not
what the target has now, is found too. It downloads only `.dm` and `.dme` files. The findings are
workflow commands and a run summary, since both work with the read-only token that a
pull request from a fork gets; a comment would need `pull_request_target`.

### One signal: `signal_info.py`

`oracle signal` reads the `signals` and `defines` tables for one name, and the
source for what they do not hold: the comment above the `#define`, the indented
defines below it (the values a handler can return), and the arguments of each
`SEND_SIGNAL`. A signal sent by another macro, such as `ADD_TRAIT`, has no
readable arguments (`passes` is null). A macro that sends the signal in its own
body (`EX_ACT`) is listed as `#define EX_ACT`, and a var whose default is the
signal (`keybind_signal`) under `stored_in`: the index has no edge for either. `not_passed` names the parameters of a
handler behind the longest list any sender passes. It stays empty when one
sender could not be read. Over PsychonautStation's 1,664 signals, 823 have a
comment that lists the arguments and senders that can all be read. In 136 of
those the comment gives another number than the code passes.

## 11. Testing strategy

* Parser tests use a small synthetic `.dm` file that exercises prefix forms,
  typed vars, params, locals, defines and call attribution, plus the flattened
  bodyless-type shape, explicit `parent_type` precedence, deep bodyless paths,
  doc-comment attachment and the rule that a proc-local is not a type member.
* Resolver tests build a tiny in-memory graph and assert every resolution
  kind, including `ambiguous` and `unresolved`, plus modifier stripping in
  `var/static/list/x`.
* Query tests cover ordering, FTS snippets, callers/callees, transitive
  impact, LIKE-wildcard escaping, empty patterns and negative limits.
* Indexer tests re-index a temporary repo and assert that parameters, locals
  and inheritance edges are replaced rather than duplicated, that deleting a
  file removes its derived rows, and that an old schema is refused until
  `--force`.
* Context tests assert the zero-budget and tiny-budget paths, and that a
  missing symbol produces an empty bundle.
* Eval tests feed malformed JSON and assert a readable `ValueError`.
* CLI tests drive Typer's runner over an indexed temp repo: markup-heavy
  source must not crash `context`, `search` or `show`, a zero budget must not
  emit source, and an unwritable `-o` path exits 2.
* Embedding tests stub `Embedder.encode` with a deterministic 4-d vector, then
  assert cosine ranking, RRF ordering and both branches of the confidence gate.
* MCP tests list the registered tools and call a few through
  `server.call_tool`.
* Multi-repo tests build two in-memory indexes and assert the diff buckets,
  signature-only changes, rename pairing (and its trivial-body and
  ambiguous-body guards).
* CI tests feed a synthetic patch through the parser, assert hunk-to-symbol
  mapping (including deletion anchoring), transitive expansion with roots, both
  test-suggestion paths, and the deleted-file path end to end: index, remove the
  file, re-index, then check that the surviving caller is reported as broken.
  A git-backed test removes a proc from a surviving file and asserts that
  `--base-rev` names it while the plain run cannot.
* The eval harness is the end-to-end check: 17 questions against a real fork,
  in lexical and semantic mode.

## 12. Known gaps

* `call(target, "name")` and `call(src, proc_ref)` are dynamic and unresolved.
* Locals without an explicit type (`var/x = f()`) are not inferred, and a
  receiver chain through a proc call (`owner.get_bloodtype()?.foo()`) stops at
  the call.
* Call sites in the body of a top-level macro that declares no proc have
  no caller symbol. On tgstation these are mostly the initializers of
  `GLOBAL_LIST_INIT(...)` (2,036 calls, 54 of them guessed) and the bodies of
  `SUBSYSTEM_DEF`/`DEFINE_BITFIELD`. `GLOBAL_LIST_INIT` does declare a proc
  (`InitGlobalX`), but the macro puts its argument inside that proc's braced
  body, and only a bodiless trailing header is matched. Inside `ADMIN_VERB` and
  `GAME_VERB` bodies (§4), locals declared by in-body macros
  (`VERB_ARG_TYPED(target, ..., /mob)`) are not typed.
* The braced parts of an expansion have no symbols: the verb of an `ADMIN_VERB`
  (`/client/proc/__avd_x`), the vars of its `/datum/admin_verb/x` block, or the
  `New()` of a `SUBSYSTEM_DEF`.
* A `var` block (`var` on its own line, names indented below) yields only its
  first var.
* `new mat.sheet_type(loc)` with a type held in a var is recorded as an
  unresolved call (121 rows on tgstation).
* `#if` branches are all indexed.
* The embedding model is general English; `ex_act` and other BYOND jargon are
  outside its vocabulary, so `"explosion damage"` still misses.
* Cross-fork diff is path-based: a rename is only detected when the body is
  byte-identical and the pairing is unique; a rename *with* edits still appears
  as one missing plus one extra.
* `ci` maps hunks by line number, so the index must describe the new side of
  the diff. `stale_files` compares the SHA-1 of each changed file with the
  index and reports a mismatch (or a deleted file still indexed) instead of
  silently attributing changes to the wrong proc.
* `ci` reconstructs only a fully deleted file from the diff alone. With
  `--unified=0` there is no context to rebuild the old side of a partial
  deletion, so a proc removed from a surviving file is only attributed when the
  hunk still lands inside it — unless `--base-rev` supplies the old file.
* Call sites of a deleted symbol are reported at depth 1 and not expanded
  further: the removed node is no longer in the graph to walk from.
* Type bodies contain var declarations only; a member proc's edit changes the
  proc's hash, not the owner type's.
* An index from an older schema is rejected until `index --force` rebuilds it.
