import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_cli import invoke
from test_ratchet import RepositoryTest, git

from ub_cli import quality
from ub_cli.cli import run

# Each comment gives what its line adds to the cognitive score: a branch, loop or switch costs 1 plus
# its depth, an if's else and each run of one operator cost 1, and an arm, `?.` and `?` cost 0.
PYTHON = '''\
def f(a, b, c, items, v):
    if a:  # 1
        for x in items:  # 1 + 1
            if x and b and c or a:  # 1 + 2, and 2 for the runs `and and` and `or`
                pass
        else:  # 0, a loop's else
            pass
        match v:  # 1 + 1
            case 1:  # 0
                return 1 if b else 2  # 1 + 2, and 0 for its else
            case _:  # 0
                pass
    elif b:  # 1
        try:
            pass
        except ValueError:  # 1 + 1
            pass
        else:  # 0, a try's else
            pass
    else:  # 1
        return 0
    return [y for y in items if y]  # 1
'''
GO = '''\
package p

func F(a, b bool, xs []int, v interface{}, c chan int) int {
	if a { // 1
		for _, x := range xs { // 1 + 1
			if x > 0 && b && a || b { // 1 + 2, and 2 for the runs && && and ||
				return x
			}
		}
		switch { // 1 + 1
		case b: // 0
			if a { // 1 + 2
				return 3
			}
		default: // 0
			return 4
		}
	} else if b { // 1
		switch v.(type) { // 1 + 1
		case int: // 0
			return 5
		}
		select { // 1 + 1
		case <-c: // 0
			return 6
		}
	} else { // 1
		return 2
	}
	return 0
}
'''
RUST = '''\
fn f(a: bool, b: bool, xs: &[i32]) -> Option<i32> {
    if a { // 1
        for x in xs { // 1 + 1
            if *x > 0 && b && a || b { // 1 + 2, and 2 for the runs && && and ||
                return Some(*x);
            }
        }
        let v = g()?; // 0
        match v { // 1 + 1
            1 => return Some(1), // 0
            _ => if b { return None; } // 0 for the arm, and 1 + 2 for the if
        }
    } else if b { // 1
        return None;
    } else { // 1
        let Some(y) = g() else { return None }; // 0, a let's else
        return Some(y);
    }
    None
}
'''
JAVA = '''\
class A {
  int f(boolean a, boolean b, int[] xs) {
    if (a) { // 1
      for (int x : xs) { // 1 + 1
        if (x > 0 && b && a || b) { // 1 + 2, and 2 for the runs && && and ||
          return x;
        }
      }
      switch (xs.length) { // 1 + 1
        case 0: return 3; // 0
        default: if (b) { return 4; } // 0 for the label, and 1 + 2 for the if
      }
      switch (xs.length) { // 1 + 1
        case 1 -> { if (b) { return 6; } } // 0 for the label, and 1 + 2 for the if
        default -> { return 7; } // 0
      }
    } else if (b) { // 1
      return 1;
    } else { // 1
      return 2;
    }
    if (a) if (b) return 5; // 1, and 1 + 1 for the if it holds
    return 0;
  }
}
'''
TYPESCRIPT = '''\
export function f(a: boolean, b: boolean, xs: number[], o?: {p?: number}, cb?: () => void): number {
  if (a) { // 1
    for (const x of xs) { // 1 + 1
      if (x > 0 && b && a || b) { // 1 + 2, and 2 for the runs && && and ||
        return x;
      }
    }
    const y = o?.p ?? 0; // 0 for ?. and 1 for ??
    cb?.(); // 0
    switch (y) { // 1 + 1
      case 0: return 3; // 0
      default: return b ? 4 : 5; // 0 for the arm, and 1 + 2 for the ternary
    }
  } else if (b) { // 1
    return 1;
  } else { // 1
    return 2;
  }
  return 0;
}
'''
JAVASCRIPT = '''\
function h(a, b, c, cb) {
  if (a) { // 1
    cb?.(); // 0
    return b ? 1 : 2; // 1 + 1
  } else if (b && c && a || b) { // 1, and 2 for the runs && && and ||
    switch (c) { // 1 + 1
      case 1: return b ? 3 : 4; // 0 for the arm, and 1 + 2 for the ternary
      default: return 5; // 0
    }
  } else { // 1
    return 6;
  }
  return 0;
}
'''
CLOJURE = "(ns a)\n\n(defn f [a]\n  (if a 1 2))\n"
SOURCES = {"a.py": PYTHON, "a.go": GO, "a.rs": RUST, "A.java": JAVA, "a.ts": TYPESCRIPT, "h.js": JAVASCRIPT,
           "a.clj": CLOJURE}
# path: (cognitive, cyclomatic, nesting, lines)
SCORES = {"a.py": (18, 13, 3, 22), "a.go": (19, 13, 3, 29), "a.rs": (15, 12, 3, 20), "A.java": (23, 16, 3, 23),
          "a.ts": (16, 14, 3, 20), "h.js": (12, 11, 3, 14), "a.clj": (None, 2, None, 2)}
# The shapes baml codequality (baml-cli 0.27.0) scored in BAML, with the cognitive score and nesting it gave.
BAML_SHAPES = '''\
function nest(a: boolean, b: boolean, xs: number[]): number {
  if (a) {
    if (b) {
      for (const x of xs) {
        if (x > 1 && b) return 1;
      }
    } else if (a || b) return 2;
    else return 3;
  }
  return 0;
}

function sw(v: number): number {
  switch (v) {
    case 1: return 1;
    case 2: return 2;
    default: return 0;
  }
}

function chain(a: boolean, b: boolean, c: boolean, d: boolean): boolean {
  return a && b && c || d;
}

function mixed(a: boolean, b: boolean, c: boolean, d: boolean): boolean {
  return a || b && c || d;
}

function grouped(a: boolean, b: boolean, c: boolean): boolean {
  return a && (b && c);
}

function nested(xs: number[], a: boolean): number {
  for (const x of xs) {
    switch (x) {
      case 1: { if (a) return 1; return 2; }
      default: return 3;
    }
  }
  return 0;
}
'''
# The white paper's run example costs 3, for `and and`, `or or` and `and`. Each of the others reads `and and`
# left to right: one run through parentheses, two when a call or lambda holds the second. `and (or)` is two
# runs, read through its parentheses.
RUNS = '''\
def paper(a, b, c, d, e, f):
    return a and b and c or d or e and f


def grouped(a, b, c):
    return a and (b and c)


def switched(a, b, c):
    return a and (b or c)


def called(a, b, c, g):
    return a and g(b and c)


def lambda_(a, b, c, g):
    return a and g(lambda: b and c)
'''


def project(test, sources):
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    root = Path(directory.name).resolve()
    for name, text in sources.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return root


def ub(*arguments):
    return invoke(run, ["quality", *map(str, arguments)])


class ScoreTests(unittest.TestCase):
    def test_each_language_scores_a_function_as_its_comments_add_up(self):
        rows = quality.measure(project(self, {}), SOURCES)
        self.assertEqual(SCORES, {row.path: (row.cognitive, row.cyclomatic, row.nesting, row.lines) for row in rows})
        self.assertEqual({"a.py": 1, "a.go": 3, "a.rs": 1, "A.java": 2, "a.ts": 1, "h.js": 1, "a.clj": 3},
                         {row.path: row.line for row in rows})

    def test_cognitive_and_deep_match_baml_codequality_on_the_same_shapes(self):
        rows = quality.measure(project(self, {}), {"b.ts": BAML_SHAPES})
        # name: (cognitive, CC, deep); CC is ub's own count.
        self.assertEqual({"b/nest": (14, 8, 4), "b/sw": (1, 4, 1), "b/chain": (2, 4, 0), "b/mixed": (3, 4, 0),
                          "b/grouped": (1, 3, 0), "b/nested": (6, 5, 3)},
                         {row.name: (row.cognitive, row.cyclomatic, row.nesting) for row in rows})

    def test_a_run_reads_left_to_right_through_parentheses_and_stops_at_a_call_or_lambda(self):
        rows = quality.measure(project(self, {}), {"r.py": RUNS})
        self.assertEqual({"r/paper": 3, "r/grouped": 1, "r/switched": 2, "r/called": 2, "r/lambda_": 2},
                         {row.name: row.cognitive for row in rows})

    def test_the_engines_keep_their_own_complexity_once_a_report_ends(self):
        from ub_cli.vendor.crapper.languages import python, treesitter

        quality.measure(project(self, {}), {"a.py": PYTHON})
        self.assertIs(treesitter.complexity, python.complexity)


FLAT = "def one(a):\n    return a\n"
NESTED = "def two(a, b):\n    if a:\n        if b:\n            return 1\n    return 2\n"
LOOP = "def three(a):\n    for x in a:\n        pass\n"


class ReportTests(unittest.TestCase):
    def test_rows_sort_worst_first_under_a_summary(self):
        root = project(self, {"pkg/m.py": FLAT + "\n\n" + NESTED + "\n\n" + LOOP, "tests/test_m.py": NESTED})
        self.assertEqual((0, "Quality: 3 functions, 4 cognitive, 6 CC, 10 lines\n"
                             "  3 cognitive, 3 CC, 2 deep, 5 lines: pkg/m.py:5 pkg.m/two\n"
                             "  1 cognitive, 2 CC, 1 deep, 3 lines: pkg/m.py:12 pkg.m/three\n"
                             "  0 cognitive, 1 CC, 0 deep, 2 lines: pkg/m.py:1 pkg.m/one\n", ""), ub("--root", root))

    def test_a_function_without_a_cognitive_score_shows_a_dash(self):
        root = project(self, {"a.clj": CLOJURE})
        self.assertEqual("Quality: 1 function, 0 cognitive, 2 CC, 2 lines\n"
                         "  - cognitive, 2 CC, - deep, 2 lines: a.clj:3 a/f\n", ub("--root", root)[1])

    def test_ten_rows_show_unless_all_is_asked(self):
        root = project(self, {"m.py": "\n\n".join(FLAT.replace("one", f"f{n}") for n in range(12))})
        lines = ub("--root", root)[1].splitlines()
        self.assertEqual(["Quality: 12 functions, 0 cognitive, 12 CC, 24 lines",
                          "  0 cognitive, 1 CC, 0 deep, 2 lines: m.py:1 m/f0"], lines[:2])
        self.assertEqual(["  0 cognitive, 1 CC, 0 deep, 2 lines: m.py:37 m/f9", "  ... and 2 more; --all for all"],
                         lines[10:])
        self.assertEqual("  0 cognitive, 1 CC, 0 deep, 2 lines: m.py:45 m/f11", ub("--root", root, "--all")[1].splitlines()[12])
        self.assertEqual(11, len(ub("--root", project(self, {"m.py": "\n\n".join([FLAT] * 10)}))[1].splitlines()))

    def test_paths_narrow_the_report(self):
        root = project(self, {"pkg/m.py": NESTED, "lib/n.py": LOOP, "docs/readme.md": "x\n"})
        self.assertEqual("Quality: 1 function, 1 cognitive, 2 CC, 3 lines\n"
                         "  1 cognitive, 2 CC, 1 deep, 3 lines: lib/n.py:1 lib.n/three\n", ub("--root", root, "lib")[1])
        for path in ("missing", "docs", "docs/readme.md"):
            self.assertEqual((2, "", f"ub quality: no source file under {path}\n"), ub("--root", root, "lib", path))

    def test_a_test_file_is_reported_only_when_a_path_names_it(self):
        root = project(self, {"pkg/m.py": NESTED, "tests/test_m.py": LOOP})
        self.assertEqual("Quality: 1 function, 3 cognitive, 3 CC, 5 lines\n"
                         "  3 cognitive, 3 CC, 2 deep, 5 lines: pkg/m.py:1 pkg.m/two\n", ub("--root", root)[1])
        self.assertEqual("Quality: 1 function, 1 cognitive, 2 CC, 3 lines\n"
                         "  1 cognitive, 2 CC, 1 deep, 3 lines: tests/test_m.py:1 tests.test_m/three\n",
                         ub("--root", root, "tests/test_m.py")[1])

    def test_a_root_that_is_no_directory_stops_the_report(self):
        root = project(self, {"m.py": FLAT})
        for missing in (root / "nope", root / "m.py"):
            self.assertEqual((2, "", f"ub quality: no such directory: {missing}\n"), ub("--root", missing))

    def test_a_grammar_that_fails_to_load_stops_the_report_with_the_cause(self):
        from ub_cli.vendor.crapper.languages import treesitter

        root = project(self, {"m.py": FLAT})
        with patch.object(treesitter, "parser_for", side_effect=quality.ParserError("no grammar for python")):
            self.assertEqual((2, "", "ub quality: no grammar for python\n"), ub("--root", root))

    def test_a_project_without_source_files_reports_none(self):
        self.assertEqual((0, "Quality: 0 functions, 0 cognitive, 0 CC, 0 lines\n", ""), ub("--root", project(self, {})))

    def test_json_holds_every_row(self):
        root = project(self, {"m.py": "\n\n".join(FLAT.replace("one", f"f{n}") for n in range(11)) + "\n\n" + NESTED})
        status, out, _ = ub("--root", root, "--json")
        report = json.loads(out)
        self.assertEqual((0, None, {"cognitive": 3, "cyclomatic": 14, "lines": 27}, 12),
                         (status, report["base"], report["total"], len(report["functions"])))
        self.assertEqual({"path": "m.py", "line": 45, "name": "m/two", "language": "python", "cognitive": 3,
                          "cyclomatic": 3, "nesting": 2, "lines": 5}, report["functions"][0])

    @unittest.skipIf(os.geteuid() == 0, "root reads any file")
    def test_a_file_it_cannot_read_stops_the_report_with_the_cause(self):
        root = project(self, {"m.py": FLAT})
        (root / "m.py").chmod(0)
        status, out, err = ub("--root", root)
        self.assertEqual((2, ""), (status, out))
        self.assertRegex(err, r"^ub quality: \[Errno 13\] Permission denied: '.*m\.py'\n$")

    def test_usage(self):
        self.assertEqual(2, ub("--bogus")[0])
        status, out, _ = ub("--help")
        self.assertEqual(0, status)
        self.assertTrue(out.startswith("usage: ub quality [-h]"), out)
        self.assertIn("Report how hard each function is to follow.", out)
        self.assertIn("  quality  Report how hard each function is to follow, or the change since a base\n",
                      invoke(run, ["--help"])[1])


class SinceTests(RepositoryTest):
    def setUp(self):
        super().setUp()
        for name, text in (("pkg/m.py", FLAT + "\n\n" + LOOP), ("pkg/gone.py", NESTED), ("lib/n.py", FLAT),
                           ("lib/old.py", LOOP), ("tests/test_m.py", NESTED)):
            self.write(name, text)
        self.commit()
        git(self.root, "branch", "topic")
        # Main moves on after the fork: none of this is the topic's change.
        self.write("lib/n.py", NESTED)
        self.commit()
        git(self.root, "checkout", "-q", "topic")
        self.fork = git(self.root, "rev-parse", "main~1")[:7]

    def change(self):
        self.write("pkg/m.py", FLAT + "\n\n" + LOOP.replace("pass", "if x:\n            pass"))
        (self.root / "pkg/gone.py").unlink()
        (self.root / "tests/test_m.py").unlink()
        (self.root / "lib/old.py").rename(self.root / "lib/renamed.py")
        self.commit()
        self.write("pkg/new.py", NESTED)

    def test_only_what_differs_from_the_merge_base_is_reported_with_its_change(self):
        self.change()
        self.assertEqual((0, f"Quality since {self.fork}: 5 functions changed score, +2 cognitive, +1 CC, +1 lines\n"
                             "  +3 cognitive, +3 CC, +2 deep, +5 lines: pkg/new.py:1 pkg.new/two (new)\n"
                             "  +2 cognitive, +1 CC, +1 deep, +1 lines: pkg/m.py:5 pkg.m/three (was 1 cognitive)\n"
                             "  +1 cognitive, +2 CC, +1 deep, +3 lines: lib/renamed.py:1 lib.renamed/three (new)\n"
                             "  -1 cognitive, -2 CC, -1 deep, -3 lines: lib/old.py:1 lib.old/three (removed)\n"
                             "  -3 cognitive, -3 CC, -2 deep, -5 lines: pkg/gone.py:1 pkg.gone/two (removed)\n", ""),
                         ub("--root", self.root, "--base", "main"))

    def test_paths_narrow_the_change_and_keep_a_removed_file_under_them(self):
        self.change()
        self.assertEqual(f"Quality since {self.fork}: 2 functions changed score, +0 cognitive, +0 CC, +0 lines\n"
                         "  +1 cognitive, +2 CC, +1 deep, +3 lines: lib/renamed.py:1 lib.renamed/three (new)\n"
                         "  -1 cognitive, -2 CC, -1 deep, -3 lines: lib/old.py:1 lib.old/three (removed)\n",
                         ub("--root", self.root, "--base", "main", "lib")[1])

    def test_nothing_changed_reports_no_function(self):
        self.assertEqual((0, f"Quality since {self.fork}: 0 functions changed score, +0 cognitive, +0 CC, +0 lines\n", ""),
                         ub("--root", self.root, "--base", "main"))

    def test_json_gives_each_function_then_and_now(self):
        self.change()
        report = json.loads(ub("--root", self.root, "--base", "main", "--json", "pkg")[1])
        self.assertEqual((git(self.root, "rev-parse", "main~1"), {"cognitive": 2, "cyclomatic": 1, "lines": 1}),
                         (report["base"], report["total"]))
        new, changed, removed = report["functions"]
        self.assertEqual((None, "pkg.new/two", 3), (new["was"], new["now"]["name"], new["change"]["cognitive"]))
        self.assertEqual((1, 3, {"cognitive": 2, "cyclomatic": 1, "nesting": 1, "lines": 1}),
                         (changed["was"]["cognitive"], changed["now"]["cognitive"], changed["change"]))
        self.assertEqual((None, "pkg.gone/two", -5), (removed["now"], removed["was"]["name"], removed["change"]["lines"]))

    def test_two_functions_of_one_name_keep_their_own_rows(self):
        self.write("pkg/m.py", LOOP + "\n\n" + LOOP)
        self.commit()
        git(self.root, "branch", "twins")
        self.write("pkg/m.py", LOOP.replace("pass", "if x:\n            pass") + "\n\n" + LOOP)
        self.assertEqual(f"Quality since {git(self.root, 'rev-parse', 'twins')[:7]}: 1 function changed score, "
                         "+2 cognitive, +1 CC, +1 lines\n"
                         "  +2 cognitive, +1 CC, +1 deep, +1 lines: pkg/m.py:1 pkg.m/three (was 1 cognitive)\n",
                         ub("--root", self.root, "--base", "twins")[1])

    def test_a_source_that_is_no_utf8_at_the_base_is_read_as_one_on_disk_is(self):
        (self.root / "pkg/m.py").write_bytes(b"def latin(a):\n    return '\xff'\n")
        self.commit()
        git(self.root, "branch", "bytes")
        (self.root / "pkg/m.py").write_bytes(b"def latin(a):\n    if a:\n        return '\xff'\n")
        self.assertEqual(f"Quality since {git(self.root, 'rev-parse', 'bytes')[:7]}: 1 function changed score, "
                         "+1 cognitive, +1 CC, +1 lines\n"
                         "  +1 cognitive, +1 CC, +1 deep, +1 lines: pkg/m.py:1 pkg.m/latin (was 0 cognitive)\n",
                         ub("--root", self.root, "--base", "bytes")[1])

    def test_a_path_may_name_what_is_gone_and_must_name_a_source_on_one_side(self):
        self.change()
        self.assertEqual(f"Quality since {self.fork}: 1 function changed score, -3 cognitive, -3 CC, -5 lines\n"
                         "  -3 cognitive, -3 CC, -2 deep, -5 lines: pkg/gone.py:1 pkg.gone/two (removed)\n",
                         ub("--root", self.root, "--base", "main", "pkg/gone.py")[1])
        self.assertEqual((2, "", "ub quality: no source file under nowhere\n"),
                         ub("--root", self.root, "--base", "main", "pkg", "nowhere"))

    def test_a_file_removed_where_no_report_looks_is_no_change(self):
        for name in ("vendor/v.py", "pkg/build/gen.py", "tests/helper.py"):
            self.write(name, NESTED)
        self.commit()
        git(self.root, "branch", "kept")
        for name in ("vendor/v.py", "pkg/build/gen.py", "tests/helper.py", "pkg/gone.py"):
            (self.root / name).unlink()
        self.assertEqual(f"Quality since {git(self.root, 'rev-parse', 'kept')[:7]}: 1 function changed score, "
                         "-3 cognitive, -3 CC, -5 lines\n"
                         "  -3 cognitive, -3 CC, -2 deep, -5 lines: pkg/gone.py:1 pkg.gone/two (removed)\n",
                         ub("--root", self.root, "--base", "kept")[1])

    def test_a_file_dropped_from_the_index_and_kept_on_disk_is_no_change(self):
        git(self.root, "rm", "--cached", "-q", "lib/n.py")
        self.assertEqual(f"Quality since {self.fork}: 0 functions changed score, +0 cognitive, +0 CC, +0 lines\n",
                         ub("--root", self.root, "--base", "main")[1])

    def test_a_change_in_score_ranks_above_a_change_in_lines_alone(self):
        self.write("lib/n.py", FLAT.replace("return a", "return a or a"))
        self.write("pkg/m.py", FLAT.replace("return a", "b = a\n    c = b\n    return c") + "\n\n" + LOOP)
        self.assertEqual(f"Quality since {self.fork}: 2 functions changed score, +1 cognitive, +1 CC, +2 lines\n"
                         "  +1 cognitive, +1 CC, +0 deep, +0 lines: lib/n.py:1 lib.n/one (was 0 cognitive)\n"
                         "  +0 cognitive, +0 CC, +0 deep, +2 lines: pkg/m.py:1 pkg.m/one (was 0 cognitive)\n",
                         ub("--root", self.root, "--base", "main")[1])

    def test_a_score_a_language_lacks_stays_a_dash_in_a_change(self):
        self.write("a.clj", CLOJURE)
        self.commit()
        git(self.root, "branch", "clojure")
        self.write("a.clj", CLOJURE.replace("(if a 1 2)", "(if a (if a 1 3) 2)"))
        self.assertEqual(f"Quality since {git(self.root, 'rev-parse', 'clojure')[:7]}: 1 function changed score, "
                         "+0 cognitive, +1 CC, +0 lines\n"
                         "  - cognitive, +1 CC, - deep, +0 lines: a.clj:3 a/f (was - cognitive)\n",
                         ub("--root", self.root, "--base", "clojure")[1])

    def test_a_base_blob_git_cannot_read_stops_the_report_with_the_cause(self):
        self.change()
        blob = git(self.root, "rev-parse", "main~1:pkg/m.py")
        (self.root / ".git/objects" / blob[:2] / blob[2:]).unlink()
        status, out, err = ub("--root", self.root, "--base", "main")
        self.assertEqual((2, ""), (status, out))
        self.assertRegex(err, r"^ub quality: fatal: .+\n\Z")

    def test_a_base_git_cannot_resolve_stops_the_report_with_the_cause(self):
        status, out, err = ub("--root", self.root, "--base", "nope")
        self.assertEqual((2, ""), (status, out))
        self.assertRegex(err, r"^ub quality: fatal: Not a valid object name nope\n$")

    def test_a_base_outside_a_repository_stops_the_report(self):
        root = project(self, {"m.py": FLAT})
        self.assertEqual((2, "", f"ub quality: {root} is not in a Git repository\n"), ub("--root", root, "--base", "main"))
