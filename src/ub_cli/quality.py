"""Report how hard each function is to follow. It gates nothing: the exit is 0 unless a path or Git fails.

Each function gets four numbers:
  cognitive  Each branch, loop or switch costs 1 plus the branches, loops and switches open around
             it. A switch counts once, and its arms cost nothing. An `else`, an `else if` and each
             run of one boolean operator cost 1. A run reads left to right through parentheses, not
             into a call or lambda, so `a && b && c || d` and `a && (b && c) || d` cost 2 and
             `a || b && c || d` costs 3. An optional chain and Rust's `?` cost nothing. After
             SonarSource's cognitive complexity.
  CC         Cyclomatic complexity as `ub crap` counts it: decisions plus one.
  deep       The most branches, loops and switches open at once.
  lines      The lines the function spans.

Rows sort worst first by cognitive. A test file is left out unless a path names it.

With --base REF the report holds only the functions that are new, removed or scored differently
than at the merge base of HEAD and REF, uncommitted and untracked files included, and each
number is the change since then. A renamed file reads as one removed and one new. Functions
of one name in a file pair up in order, so one added above another shifts their rows.

Clojure functions have a CC and no cognitive or deep.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from importlib import import_module
from pathlib import Path
from typing import NamedTuple

from tree_sitter_language_pack import Error as ParserError

from ub_cli.engines import LIMIT, _swapped
from ub_cli.project import git
from ub_cli.ratchet import toplevel
from ub_cli.vendor.crapper.discover import SKIP_DIRS, TEST_DIRS, is_test_file, iter_source_files, language_of
from ub_cli.vendor.crapper.languages import functions_in_file

# The language modules that score a function through treesitter.complexity.
TREE_SITTER = ("golang", "java", "python", "rust", "typescript")
# What a node adds to the cognitive score: (its cost, whether it deepens what it holds). A node that
# deepens also costs its depth, the branches, loops and switches open around it.
NEST, FLAT, FREE = (1, True), (1, False), (0, False)
# A switch, match or select. No grammar counts one as a decision; each of its arms is one.
SWITCHES = {"match_statement", "expression_switch_statement", "type_switch_statement", "select_statement",
            "match_expression", "switch_expression", "switch_statement"}
# The decisions that open no block: an arm of a switch, match or select (a case label in Java), an
# optional chain, Rust's `?` and Python's `elif`.
KINDS = {**dict.fromkeys(("case_clause", "expression_case", "type_case", "communication_case", "default_case",
                          "match_arm", "switch_case", "switch_default", "switch_label", "optional_chain", "?.",
                          "try_expression"), FREE),
         "elif_clause": FLAT}
# The nodes of the boolean and null operators, which cost by the run they belong to.
LOGICAL = {"boolean_operator", "binary_expression"}
IFS = {"if_statement", "if_expression"}
METRICS = ("cognitive", "cyclomatic", "nesting", "lines")
LABELS = {"cognitive": "cognitive", "cyclomatic": "CC", "nesting": "deep", "lines": "lines"}


class Score(int):
    """A function's cyclomatic complexity, carrying its cognitive score and deepest nesting."""

    cognitive: int
    nesting: int


class Row(NamedTuple):
    path: str
    line: int
    name: str
    language: str
    cognitive: int | None
    cyclomatic: int
    nesting: int | None
    lines: int


def _else_if(node) -> bool:
    """Whether node is an if in an else's place, which its `else` pays for."""

    if node.type not in IFS:
        return False
    parent = node.parent
    if parent.type == "else_clause":
        return True
    alternative = parent.child_by_field_name("alternative") if parent.type in IFS else None
    return alternative is not None and alternative.id == node.id


def _on_if(node) -> bool:
    """Whether the `else` keyword node belongs to an if, bare or in an else_clause, not to a Python loop
    or try, a conditional expression or a Rust let."""

    holder = node.parent.parent if node.parent.type == "else_clause" else node.parent
    return holder.type in IFS


def _logical(node, is_decision) -> bool:
    return node.type in LOGICAL and is_decision(node)


def _operators(node, is_decision) -> list:
    """The operator tokens of the boolean expression node heads, reached through its operators and
    parentheses only, so a call or lambda among its operands holds an expression of its own."""

    found, stack = [], [node]
    while stack:
        current = stack.pop()
        if _logical(current, is_decision):
            found.append(current.child_by_field_name("operator"))
        elif current.type != "parenthesized_expression":
            continue
        stack.extend(current.children)
    return found


def _runs(node, is_decision) -> int:
    """What the operator node costs. The outermost operator of a boolean expression, seen through
    parentheses, pays for each run of one operator in it, read in source order; the others pay 0."""

    holder = node.parent
    while holder.type == "parenthesized_expression":
        holder = holder.parent
    if _logical(holder, is_decision):
        return 0
    kinds = [operator.type for operator in sorted(_operators(node, is_decision), key=lambda token: token.start_byte)]
    return 1 + sum(kind != after for kind, after in zip(kinds, kinds[1:]))


def _kind(node, decision: bool, is_decision) -> tuple[int, bool]:
    """How node adds to the cognitive score. A switch nests, and so does a decision KINDS does not list.
    An if's `else` is flat and pays for an if right after it. An operator is flat and costs its runs."""

    if node.type in SWITCHES:
        return NEST
    if node.type == "else":
        return FLAT if _on_if(node) else FREE
    if not decision or _else_if(node):
        return FREE
    if node.type in LOGICAL:
        return _runs(node, is_decision), False
    return KINDS.get(node.type, NEST)


def score(node, is_decision, skip) -> Score:
    """Stands in for treesitter.complexity: the same count, with the cognitive score and nesting."""

    cyclomatic, cognitive, deepest = 1, 0, 0
    stack = [(node, 0)]
    while stack:
        current, depth = stack.pop()
        if skip(current):
            continue
        decision = is_decision(current)
        cost, deepens = _kind(current, decision, is_decision)
        cyclomatic += decision
        cognitive += cost + depth * deepens
        inner = depth + deepens
        deepest = max(deepest, inner)
        stack.extend((child, inner) for child in reversed(current.children))
    scored = Score(cyclomatic)
    scored.cognitive, scored.nesting = cognitive, deepest
    return scored


def measure(root: Path, sources: dict[str, str]) -> list[Row]:
    """A row for each function in sources, {path relative to root: its text}."""

    modules = [import_module(f"ub_cli.vendor.crapper.languages.{name}") for name in TREE_SITTER]
    rows = []
    with _swapped([(module, "complexity", score) for module in modules]):
        for path, text in sources.items():
            language = language_of(path)
            for function in functions_in_file(language, text, path, str(root)):
                scored = function.complexity
                rows.append(Row(path, function.start_line, f"{function.namespace}/{function.name}", language,
                                getattr(scored, "cognitive", None), int(scored),
                                getattr(scored, "nesting", None), function.end_line - function.start_line + 1))
    return rows


def _relative(file: Path, root: Path) -> str:
    return file.relative_to(root).as_posix() if file.is_relative_to(root) else file.as_posix()


def _read(files, root: Path) -> dict[str, str]:
    return {_relative(file, root): file.read_text(encoding="utf-8", errors="replace") for file in sorted(files)}


def selected(root: Path, paths: list[str]) -> tuple[list[Path], set[Path]]:
    """What paths name under root, root itself for none, and the source files found there."""

    if not root.is_dir():
        raise ValueError(f"no such directory: {root}")
    targets = [(root / path).resolve() for path in paths] or [root]
    return targets, {file for file in iter_source_files(targets) if language_of(file)}


def require(paths: list[str], targets: list[Path], matched: set[Path]) -> None:
    """Raise for the first path that names no file in matched."""

    for path, target in zip(paths, targets):
        if not any(file.is_relative_to(target) for file in matched):
            raise ValueError(f"no source file under {path}")


def _source(file: Path, target: Path) -> bool:
    """Whether the files found under target would hold file, were it on disk."""

    if file == target:
        return language_of(file) is not None
    return (file.is_relative_to(target) and language_of(file) is not None and not is_test_file(file)
            and not (SKIP_DIRS | TEST_DIRS).intersection(file.relative_to(target).parts[:-1]))


def _show(top: Path, fork: str, name: str) -> str:
    """The text of name at fork, read as a source file on disk is: bytes that are no UTF-8 replaced."""

    result = subprocess.run(["git", "-C", str(top), "show", f"{fork}:{name}"], capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip())
    return result.stdout.decode(errors="replace")


def differing(top: Path, fork: str, targets: list[Path], files: set[Path]) -> dict[Path, str]:
    """Each source file under targets that differs from fork, with Git's status letter: A for one
    Git does not track, D for one gone from disk or from the index."""

    fields = git(top, "diff", "--name-status", "-z", "--no-renames", fork).split("\0")
    untracked = git(top, "ls-files", "-z", "-o", "--exclude-standard").split("\0")
    status = {**{name: "A" for name in untracked if name}, **dict(zip(fields[1::2], fields[::2]))}
    return {top / name: letter for name, letter in status.items()
            if top / name in files or any(_source(top / name, target) for target in targets)}


def since(root: Path, targets: list[Path], files: set[Path], base: str) -> tuple[str, dict, dict, set[Path]]:
    """The merge base of HEAD and base, the sources that differ from it, then and now, and their files."""

    top = toplevel(root)
    if top is None:
        raise ValueError(f"{root} is not in a Git repository")
    fork = git(top, "merge-base", "HEAD", base)
    differ = differing(top, fork, targets, files)
    tracked = [file for file, letter in differ.items() if letter != "A"]
    then = {_relative(file, root): _show(top, fork, file.relative_to(top).as_posix()) for file in tracked}
    return fork, then, _read(files.intersection(differ), root), set(differ)


def _keyed(rows: list[Row]) -> dict:
    """Rows by path and name; the nth function of one name in a file keeps its own row."""

    seen, keyed = Counter(), {}
    for row in rows:
        keyed[row.path, row.name, seen[row.path, row.name]] = row
        seen[row.path, row.name] += 1
    return keyed


def _change(new: Row | None, old: Row | None, metric: str) -> int | None:
    """How far metric moved from old to new, an absent row counting 0; None when a row has no such score."""

    values = [(getattr(row, metric), sign) for row, sign in ((new, 1), (old, -1)) if row is not None]
    return None if any(value is None for value, _ in values) else sum(value * sign for value, sign in values)


def changes(then: list[Row], now: list[Row]) -> list[tuple[Row | None, Row | None, dict]]:
    """Each function whose numbers moved, as (its row now, its row then, each metric's change); a new
    one has no row then, a removed one none now."""

    before, after = _keyed(then), _keyed(now)
    found = []
    for key in {**before, **after}:
        old, new = before.get(key), after.get(key)
        delta = {metric: _change(new, old, metric) for metric in METRICS}
        if any(delta.values()):
            found.append((new, old, delta))
    return found


def _worst(numbers) -> tuple:
    return tuple(-(numbers[metric] or 0) for metric in METRICS)


def _shown(value: int | None, sign: str = "") -> str:
    return "-" if value is None else format(value, sign + "d")


def _numbers(numbers, sign: str) -> str:
    return ", ".join(f"{_shown(numbers[metric], sign)} {LABELS[metric]}" for metric in METRICS)


def _capped(lines: list[str], every: bool) -> list[str]:
    if every or len(lines) <= LIMIT:
        return lines
    return lines[:LIMIT] + [f"  ... and {len(lines) - LIMIT} more; --all for all"]


def _total(numbers: list) -> dict[str, int]:
    return {metric: sum(each[metric] or 0 for each in numbers) for metric in METRICS if metric != "nesting"}


def _functions(count: int) -> str:
    return f"{count} function" + "s" * (count != 1)


def report(rows: list[Row], every: bool) -> str:
    total = _total([row._asdict() for row in rows])
    summary = (f"Quality: {_functions(len(rows))}, {total['cognitive']} cognitive, "
               f"{total['cyclomatic']} CC, {total['lines']} lines")
    lines = [f"  {_numbers(row._asdict(), '')}: {row.path}:{row.line} {row.name}" for row in rows]
    return "\n".join([summary, *_capped(lines, every)]) + "\n"


def _change_line(new: Row | None, old: Row | None, delta: dict) -> str:
    row = new or old
    note = "new" if old is None else "removed" if new is None else f"was {_shown(old.cognitive)} cognitive"
    return f"  {_numbers(delta, '+')}: {row.path}:{row.line} {row.name} ({note})"


def change_report(fork: str, found: list, every: bool) -> str:
    total = _total([delta for _, _, delta in found])
    summary = (f"Quality since {fork[:7]}: {_functions(len(found))} changed score, {total['cognitive']:+d} cognitive, "
               f"{total['cyclomatic']:+d} CC, {total['lines']:+d} lines")
    return "\n".join([summary, *_capped([_change_line(*item) for item in found], every)]) + "\n"


def as_json(fork: str | None, rows: list[Row], found: list | None) -> str:
    if found is None:
        functions = [row._asdict() for row in rows]
        total = _total(functions)
    else:
        functions = [{"now": new and new._asdict(), "was": old and old._asdict(), "change": delta}
                     for new, old, delta in found]
        total = _total([delta for _, _, delta in found])
    return json.dumps({"base": fork, "total": total, "functions": functions}, indent=2) + "\n"


def arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="ub quality", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", metavar="path",
                        help="Files and directories under --root to report (default: all of it)")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Project root (default: the current directory)")
    parser.add_argument("--base", metavar="REF", help="Report the change since the merge base of HEAD and REF")
    parser.add_argument("--all", action="store_true", help=f"Print every row instead of the worst {LIMIT}")
    parser.add_argument("--json", action="store_true", help="Print every row as JSON")
    return parser.parse_args(argv)


def gather(root: Path, paths: list[str], base: str | None) -> tuple[str | None, list[Row], list | None]:
    """The merge base, the rows worst first, and the changes when base is given."""

    targets, files = selected(root, paths)
    if not base:
        require(paths, targets, files)
        return None, sorted(measure(root, _read(files, root)), key=lambda row: (_worst(row._asdict()), row[:2])), None
    fork, then, now, differ = since(root, targets, files, base)
    require(paths, targets, files | differ)
    found = changes(measure(root, then), measure(root, now))
    return fork, [], sorted(found, key=lambda item: (_worst(item[2]), (item[0] or item[1])[:2]))


def run(argv: list[str]) -> int:
    try:
        options = arguments(argv)
    except SystemExit as exc:
        return int(exc.code)
    try:
        fork, rows, found = gather(options.root.resolve(), options.paths, options.base)
    except (OSError, ValueError, ParserError) as exc:
        print(f"ub quality: {exc}", file=sys.stderr)
        return 2
    if options.json:
        text = as_json(fork, rows, found)
    else:
        text = report(rows, options.all) if found is None else change_report(fork, found, options.all)
    print(text, end="")
    return 0
