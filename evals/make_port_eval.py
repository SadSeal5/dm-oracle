"""Build a labelled porting set from two snapshots of one repository.

    python evals/make_port_eval.py --source NEW_TREE --target OLD_TREE evals/port_dev.json

The labels do not come from the index: they are read from the source text, so
the score can show what the parser and resolver miss. The one thing shared with
``port`` is ``oracle.dm_text``, which tells code from comments and strings.

A *port case* is a proc of the newer tree. What it needs is every name its body
uses that the newer tree defines and that **does not occur as a word anywhere**
in the older tree's code. Such a name is certainly missing: the older tree
cannot provide it under any path. Names that occur somewhere in the older tree
are left out, because text alone cannot say whether the right thing has them. So
the labels are a lower bound, and recall is measured on them, not precision.

A *control case* is a proc whose text is the same in both trees. The older tree
compiles with that exact body, so anything ``port`` reports for it is suspect.

The output is deterministic for two given trees, a seed and a version of ``dm_text``. ``--exclude`` keeps a
second set apart from a first one.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from oracle.dm_text import code_only, without_directives  # noqa: E402

SEED = 7
CASES = 200
CONTROLS = 200

_HEADER = re.compile(r"^((?:/\w+)*?)(?:/(proc|verb))?/(\w+)\s*\(")
_TYPE = re.compile(r"^((?:/\w+)+)\s*$")
_DEFINE = re.compile(r"^\s*#\s*define\s+(\w+)", re.M)
_NESTED_PROC = re.compile(r"^\s+(?:proc|verb)/(\w+)\s*\(", re.M)
# A var declared on a type: indented under the type header, or with a full path.
_TYPE_VAR = re.compile(r"^(?:\s+|(?:/\w+)+/)var/(?:\w+/)*(\w+)")
_GLOBAL = re.compile(r"^GLOBAL_\w+\(\s*(\w+)", re.M)
_SUBSYSTEM = re.compile(r"^\w*SUBSYSTEM_DEF\(\s*(\w+)", re.M)
_LOCAL = re.compile(r"\bvar/(?:\w+/)*(\w+)")
_MEMBER = re.compile(r"\.(\w+)\b(?!\s*\()")
_BARE = re.compile(r"(?<![\w./])([A-Za-z_]\w*)\b(?!\s*(?:\(|/|=(?!=)))")
_WORD = re.compile(r"\w+")
_CALL = re.compile(r"(?<![\w/])(\w+)\s*\(")
_REF = re.compile(r"\b(?:GLOBAL_|TYPE_)?PROC_REF\((?:[^(),]*,)?\s*(\w+)\s*\)")
_PATH = re.compile(r"(?<![\w/.])((?:/\w+)+)")


class Tree:
    def __init__(self, root: Path) -> None:
        self.words: set[str] = set()
        self.type_paths: set[str] = set()
        self.proc_names: set[str] = set()
        self.defines: set[str] = set()
        self.var_names: set[str] = set()
        # canonical path -> code of each declaration, header included
        self.procs: dict[str, list[str]] = defaultdict(list)
        for path in sorted(root.rglob("*.dm")):
            self._read(code_only(path.read_text(encoding="utf-8", errors="replace")))

    def _read(self, code: str) -> None:
        self.words.update(_WORD.findall(code))
        self.defines.update(_DEFINE.findall(code))
        self.proc_names.update(_NESTED_PROC.findall(code))
        self.var_names.update(_GLOBAL.findall(code))
        self.var_names.update(f"SS{name}" for name in _SUBSYSTEM.findall(code))
        header: str | None = None
        body: list[str] = []
        for line in code.split("\n"):
            if not line or line[0] in " \t)}#":
                if header:
                    body.append(line)
                else:
                    self.var_names.update(_TYPE_VAR.findall(line))
                continue
            self._close(header, body)
            self.var_names.update(_TYPE_VAR.findall(line))
            match = _HEADER.match(line)
            header, body = None, []
            if match:
                owner, segment, name = match.groups()
                self.proc_names.add(name)
                header, body = f"{owner}/{segment or 'proc'}/{name}", [line]
                if owner:
                    self.type_paths.add(owner)
            else:
                declared = _TYPE.match(line)
                if declared:
                    self.type_paths.add(declared.group(1))
        self._close(header, body)

    def _close(self, header: str | None, body: list[str]) -> None:
        if header:
            self.procs[header].append("\n".join(line.rstrip() for line in body).rstrip())


class Added:
    """Names the source tree defines and the target tree's code never mentions."""

    def __init__(self, source: Tree, target: Tree) -> None:
        self.procs = source.proc_names - source.defines - target.words
        self.defines = source.defines - target.words
        self.vars = source.var_names - source.defines - source.proc_names - target.words
        self.types = {path for path in source.type_paths if path.rsplit("/", 1)[-1] not in target.words}


def needs(code: str, path: str, added: Added) -> dict[str, list[str]]:
    own = path.rsplit("/", 1)[-1]
    code = without_directives(code)
    header, _, body = code.partition("\n")
    local = set(_LOCAL.findall(code)) | set(_WORD.findall(header))
    # `foo(name = 1)` names a parameter, so a bare name before `=` does not count.
    used = set(_MEMBER.findall(body)) | (set(_BARE.findall(body)) - local)
    called = set(_CALL.findall(code)) | set(_REF.findall(code))
    return {
        "procs": sorted((called & added.procs) - {own}),
        "defines": sorted(added.defines.intersection(_WORD.findall(code))),
        "vars": sorted(used & added.vars),
        # The header line names the owner; a type is needed when the body does.
        "types": sorted(added.types.intersection(_PATH.findall(body))),
    }


def build(source: Tree, target: Tree, seed: int, exclude: set[str]) -> dict[str, list]:
    cases, controls = [], []
    added = Added(source, target)
    for path, bodies in sorted(source.procs.items()):
        if path in exclude or len(bodies) != 1:
            continue
        if target.procs.get(path) == bodies:
            if "\n" in bodies[0]:
                controls.append(path)
            continue
        wanted = needs(bodies[0], path, added)
        if any(wanted.values()):
            cases.append({"symbol": path, "needs": wanted})
    rng = random.Random(seed)
    print(f"{len(cases)} port cases and {len(controls)} controls to pick from")
    return {
        "cases": sorted(rng.sample(cases, min(CASES, len(cases))), key=lambda case: case["symbol"]),
        "controls": sorted(rng.sample(controls, min(CONTROLS, len(controls)))),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("out", type=Path)
    parser.add_argument("--source", type=Path, required=True, help="Newer tree, ported from.")
    parser.add_argument("--target", type=Path, required=True, help="Older tree, ported into.")
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--exclude", type=Path, help="A set whose symbols must not appear again.")
    args = parser.parse_args()
    exclude: set[str] = set()
    if args.exclude:
        other = json.loads(args.exclude.read_text(encoding="utf-8"))
        exclude = {case["symbol"] for case in other["cases"]} | set(other["controls"])
    data = build(Tree(args.source), Tree(args.target), args.seed, exclude)
    args.out.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {len(data['cases'])} cases and {len(data['controls'])} controls to {args.out}")


if __name__ == "__main__":
    main()
