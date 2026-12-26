"""Tell whether a value that reaches a proc can matter there.

An argument in the wrong place does no harm when no caller ever has a value for
it, or when the proc reads neither of the two parameters. And no line does harm
in a proc that nothing ever calls, or in a file that is not compiled.
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter

from . import store
from .arguments import _NAMED, _params, _split_member, parameters
from .signatures import _ARGS, Checker

# `/obj/proc/fire(` and `proc/fire(`, not the override `/obj/fire(`.
_DECLARATION = re.compile(r"(?:^|/|\s)proc/\w+\s*\(")
_PARENT_CALL = re.compile(r"(?<!\.)\.\.\s*\(")
# `PROC_REF(name)`, `TYPE_PROC_REF(/obj, name)` and the older `/obj/proc/name` or `.proc/name`.
_REFERENCE = re.compile(r"(?:_REF\s*\((?:[^(),\n]*,)?\s*|\bproc/)(\w+)\b(?!\s*\()")
EMPTY = frozenset({"", "null", "0", "FALSE", '""'})


# `byond://` starts no comment.
_COMMENT = re.compile(r"(?<!:)//")
_INCLUDE = re.compile(r"^[ \t]*#[ \t]*include[ \t]*\"([^\"\n]+)\"", re.MULTILINE)


def never_run(checker: Checker, places: set[tuple[str, int]]) -> set[tuple[str, int]]:
    """Those of the *places* (file, line) in a file that nothing includes, or in a proc that nothing names."""
    included = _included(checker)
    outside = {(file, line) for file, line in places if included and file.lower() not in included}
    return outside | _never_named(checker, places - outside)


def _included(checker: Checker) -> set[str]:
    """Every file that another one includes, in lower case. Empty for code without a `.dme`.

    Not only what the `.dme` in the root leads to: some games swap in the map they build.
    """
    projects = [path.relative_to(checker.root).as_posix() for path in checker.root.rglob("*.dme")]
    if not projects:
        return set()
    found = set()
    for file in [*projects, *(row["path"] for row in checker.conn.execute("SELECT path FROM files"))]:
        for written in _INCLUDE.findall((checker.root / file).read_text("utf-8", "replace")):
            path = written.replace("\\", "/")
            # Written from the folder of the file, or from the root.
            places = (posixpath.join(posixpath.dirname(file), path), path)
            found.update(posixpath.normpath(place).lower() for place in places)
    return found


def _never_named(checker: Checker, places: set[tuple[str, int]]) -> set[tuple[str, int]]:
    """Those of the *places* in a proc whose name stands nowhere but in its own header."""
    procs: dict[str, set[tuple[str, int]]] = {}
    for file, line in places:
        row = checker.conn.execute(
            "SELECT s.name, s.start_line FROM symbols s JOIN files f ON f.id = s.file_id "
            "WHERE f.path = ? AND s.kind = 'proc' AND s.start_line <= ? AND s.end_line >= ? ORDER BY s.start_line DESC",
            (file, line, line),
        ).fetchone()
        code = checker._code_of(file) if row else None
        if code and _DECLARATION.search(code.lines(row["start_line"], row["start_line"])):
            procs.setdefault(row["name"], set()).add((file, line))
    for row in checker.conn.execute("SELECT DISTINCT callee_raw FROM calls"):
        procs.pop(row["callee_raw"].rpartition(".")[2], None)
    named: Counter[str] = Counter()
    for row in checker.conn.execute("SELECT path FROM files") if procs else ():
        text = (checker.root / row["path"]).read_text("utf-8", "replace")
        for name in procs:
            if name in text:
                # A string counts too, as in `call(src, "name")()`.
                named[name] += sum(
                    not _COMMENT.search(text, text.rfind("\n", 0, match.start()) + 1, match.start())
                    for match in re.finditer(rf"\b{re.escape(name)}\b", text)
                )
    return {place for name, held in procs.items() if named[name] <= 1 for place in held}


class Flow:
    """What the calls of a proc give its parameters, and which of them it reads."""

    def __init__(self, checker: Checker) -> None:
        self.checker = checker
        self.conn = checker.conn
        self._given: dict[tuple[str, str], bool] = {}
        self._references: Counter[str] | None = None

    def is_read(self, path: str, positions: set[int]) -> bool:
        """Whether the proc *path*, or one that runs in its place or after it, reads a parameter at *positions*."""
        member = _split_member(path)
        if member is None:
            return True
        defined = self.checker._definitions(member[1])
        owners = [owner for owner in defined if owner == member[0] or self.checker._is_under(owner, member[0])]
        above = store.inheritance_chain(self.conn, member[0]) if member[0] != "/" else []
        for owner in above:
            # What `..()` reaches gets the same arguments.
            if owner in defined:
                owners.append(owner)
                if not self._body_has(defined[owner]["path"], _PARENT_CALL.pattern):
                    break
        return any(self._reads(defined[owner]["path"], positions) for owner in owners)

    def _reads(self, path: str, positions: set[int]) -> bool:
        params = _params(self.conn, path)
        if params is None:
            return True
        names = [params[position] for position in positions if position < len(params)]
        return self._body_has(path, "|".join([_ARGS.pattern, *(rf"(?<![\w.]){re.escape(name)}\b" for name in names)]))

    def _body_has(self, path: str, pattern: str) -> bool:
        for row in self.conn.execute(
            "SELECT s.start_line, s.end_line, f.path AS file FROM symbols s JOIN files f ON f.id = s.file_id "
            "WHERE s.path = ?",
            (path,),
        ).fetchall():
            code = self.checker._code_of(row["file"])
            if code is None or re.search(pattern, _body(code.lines(row["start_line"], row["end_line"]))):
                return True
        return False

    def is_given(self, path: str | None, name: str) -> bool:
        """Whether some call gives the parameter *name* of the proc *path* a value.

        True as well for a var that is no parameter, and where the calls are not all known.
        """
        first = (path or "", name)
        if first not in self._given:
            # A parameter that only gets other parameters is followed to where those come from.
            seen, queue, given = {first}, [first], False
            while queue and not given:
                sources = self._sources(*queue.pop())
                given = sources is None or any(self._given.get(source) for source in sources)
                queue += [source for source in sources or () if source not in seen]
                seen.update(sources or ())
            self._given[first] = given
            if not given:
                self._given.update(dict.fromkeys(seen, False))
        return self._given[first]

    def _sources(self, path: str, name: str) -> set[tuple[str, str]] | None:
        """The parameters of callers that are all the parameter *name* ever gets, or None when it gets more."""
        member = _split_member(path)
        params = parameters(self.conn, path) or []
        position = next((index for index, param in enumerate(params) if param.name == name), None)
        if member is None or position is None or params[position].default not in EMPTY:
            return None
        if self._body_has(path, rf"(?<![\w.]){re.escape(name)}\s*(?:\|\||\?\?|[+-])?=(?!=)"):
            return None
        paths = [
            row["path"]
            for owner, row in self.checker._definitions(member[1]).items()
            if self.checker._is_under(owner, member[0]) or self.checker._is_under(member[0], owner)
        ]
        if not any(map(self._is_declaration, paths)):
            # BYOND itself calls `Click()`, and gives it everything.
            return None
        if self.conn.execute(
            f"SELECT 1 FROM signals WHERE handler_path IN ({','.join('?' for _ in paths)}) "
            "UNION ALL SELECT 1 FROM calls WHERE callee_path IS NULL AND (callee_raw = ? OR callee_raw LIKE ?)",
            (*paths, member[1], f"%.{member[1]}"),
        ).fetchone():
            return None
        if self._is_handed_out(member[1], paths):
            return None
        found = set()
        called = False
        for proc in paths:
            names = _params(self.conn, proc) or ()
            place = names.index(name) if name in names else position
            for _file, _line, _last, caller, passed in self.checker._direct(proc):
                called = True
                value = _value(passed, name, place)
                if value in EMPTY:
                    continue
                if not value.isidentifier() or value not in (_params(self.conn, caller or "") or ()):
                    return None
                found.add((caller, value))
        # A proc without a call can be new, or be called in a way the index doesn't show.
        return found if called else None

    def _is_handed_out(self, name: str, paths: list[str]) -> bool:
        """Whether something keeps a reference to a proc called *name*, and can call it with whatever it has.

        `list(COMSIG_ATOM_ENTERED = PROC_REF(on_entered))` does, `INVOKE_ASYNC` runs it with what is written there.
        """
        if self._references is None:
            self._references = Counter(
                match.group(1)
                for row in self.conn.execute("SELECT path FROM files")
                for match in _REFERENCE.finditer((self.checker.root / row["path"]).read_text("utf-8", "replace"))
            )
        known = 0
        for row in self.conn.execute(
            "SELECT DISTINCT c.file_id, c.kind, c.line, c.callee_raw, f.path AS file FROM calls c "
            f"JOIN files f ON f.id = c.file_id WHERE c.callee_path IN ({','.join('?' for _ in paths)}) "
            "AND c.kind = 'callback'",
            paths,
        ).fetchall():
            code = self.checker._code_of(row["file"])
            known += sum(called == "INVOKE_ASYNC" for called, *_ in self.checker.passed_by(row, code)) if code else 0
        return self._references[name] > known

    def _is_declaration(self, path: str) -> bool:
        return any(
            (code := self.checker._code_of(row["file"])) and _DECLARATION.search(code.lines(row["start_line"], row["start_line"]))
            for row in self.conn.execute(
                "SELECT s.start_line, f.path AS file FROM symbols s JOIN files f ON f.id = s.file_id "
                "WHERE s.path = ? AND s.kind = 'proc'",
                (path,),
            ).fetchall()
        )


def _value(passed: list[str], name: str, position: int) -> str:
    """What the arguments *passed* give the parameter *name* at *position*."""
    if any(argument.startswith("arglist(") for argument in passed):
        return "arglist()"
    ordered = []
    for argument in passed:
        match = _NAMED.match(argument)
        if match is None:
            ordered.append(argument.strip())
        elif match.group(1) == name:
            return argument[match.end() :].strip()
    return ordered[position] if position < len(ordered) else ""


def _body(text: str) -> str:
    """The lines under the header, which can go over several."""
    depth = 0
    lines = text.split("\n")
    for index, line in enumerate(lines):
        depth += line.count("(") - line.count(")")
        if depth <= 0:
            return "\n".join([line.rpartition(")")[2], *lines[index + 1 :]])
    return ""
