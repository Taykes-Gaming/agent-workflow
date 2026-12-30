import json
import unittest
from unittest import mock

from wf import cli, codemap, dupes


def _graph(defs, files=None):
    files = files or sorted({d["file"] for d in defs})
    return codemap.Graph(defs, files, {}, "ast-grep")


class DupesUnitTest(unittest.TestCase):
    def test_exact_name_and_boilerplate_exclusion(self):
        g = _graph([
            {"name": "parse_range", "kind": "def", "file": "src/a.py", "line": 10, "end_line": 12, "sig": ""},
            {"name": "parse_range", "kind": "def", "file": "src/b.py", "line": 20, "end_line": 22, "sig": ""},
            {"name": "__init__", "kind": "def", "file": "src/a.py", "line": 30, "end_line": 32, "sig": ""},
            {"name": "__init__", "kind": "def", "file": "src/b.py", "line": 40, "end_line": 42, "sig": ""},
        ])
        res = dupes.find_duplicates(g, {"src/b.py": {20, 40}}, lambda p: "")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["reason"], "exact-name")
        self.assertEqual(res[0]["score"], 1.0)
        self.assertEqual(res[0]["new"]["name"], "parse_range")

    def test_near_name_jaccard_strips_generic_verbs_and_splits_camel_case(self):
        self.assertEqual(dupes.name_tokens("parseCommitRange"), {"commit", "range"})
        self.assertEqual(dupes.name_tokens("_get_commit_range"), {"commit", "range"})
        g = _graph([
            {"name": "parseCommitRange", "kind": "function", "file": "src/a.ts", "line": 5, "end_line": 8, "sig": ""},
            {"name": "_get_commit_range", "kind": "def", "file": "src/b.py", "line": 10, "end_line": 13, "sig": ""},
        ])
        res = dupes.find_duplicates(g, {"src/b.py": {10}}, lambda p: "")
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["reason"], "near-name")
        self.assertEqual(res[0]["score"], 1.0)

    def test_similar_body_detects_renamed_variables_and_literals(self):
        src_a = "\n".join([
            "def alpha(items):",
            "    out = []",
            "    for x in items:",
            "        if x > 10:",
            '            out.append(f"v:{x}")',
            "    return out",
        ])
        src_b = "\n".join([
            "def completely_other_name(items):",
            "    out = []",
            "    for x in items:",
            "        if x > 99:",
            '            out.append(f"k:{x}")',
            "    return out",
        ])
        g = _graph([
            {"name": "alpha", "kind": "def", "file": "src/a.py", "line": 1, "end_line": 6, "sig": ""},
            {"name": "completely_other_name", "kind": "def", "file": "src/b.py", "line": 1, "end_line": 6, "sig": ""},
        ])
        files = {"src/a.py": src_a, "src/b.py": src_b}
        res = dupes.find_duplicates(g, {"src/b.py": {1}}, lambda p: files[p])
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["reason"], "similar-body")
        self.assertGreaterEqual(res[0]["score"], 0.7)

    def test_cross_new_sprint_collision_reported_once(self):
        g = _graph([
            {"name": "format_spend_row", "kind": "def", "file": "src/a.py", "line": 1, "end_line": 3, "sig": ""},
            {"name": "format_spend_row", "kind": "def", "file": "src/b.py", "line": 1, "end_line": 3, "sig": ""},
        ])
        res = dupes.find_duplicates(g, {"src/a.py": {1}, "src/b.py": {1}}, lambda p: "")
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0]["cross_new"])

    def test_excludes_test_files_unless_include_tests(self):
        g = _graph([
            {"name": "helper_thing", "kind": "def", "file": "tests/test_a.py", "line": 1, "end_line": 3, "sig": ""},
            {"name": "helper_thing", "kind": "def", "file": "tests/test_b.py", "line": 1, "end_line": 3, "sig": ""},
        ])
        self.assertEqual(dupes.find_duplicates(g, {"tests/test_b.py": {1}}, lambda p: ""), [])
        self.assertEqual(len(dupes.find_duplicates(g, {"tests/test_b.py": {1}}, lambda p: "", include_tests=True)), 1)

    def test_added_lines_by_file(self):
        diff = (
            "diff --git a/src/b.py b/src/b.py\n"
            "--- a/src/b.py\n"
            "+++ b/src/b.py\n"
            "@@ -0,0 +10,3 @@\n"
            "@@ -20,2 +25 @@\n"
        )
        self.assertEqual(dupes.added_lines_by_file(diff), {"src/b.py": {10, 11, 12, 25}})


class DupesCliTest(unittest.TestCase):
    def test_cli_json_and_fail_flag(self):
        g = _graph([
            {"name": "parse_range", "kind": "def", "file": "src/a.py", "line": 10, "end_line": 12, "sig": ""},
            {"name": "parse_range", "kind": "def", "file": "src/b.py", "line": 20, "end_line": 22, "sig": ""},
        ])
        runner = mock.Mock()
        runner.cwd = None
        runner.git.return_value = "+++ b/src/b.py\n@@ -0,0 +20,2 @@\n"
        runner.read.return_value = ""
        with mock.patch.object(codemap, "RUNNER", runner), \
                mock.patch("wf.commands.map.optional_config", return_value=None), \
                mock.patch("wf.commands.map.graph", return_value=(g, {"base": "dev"})):
            import contextlib
            import io
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["dupes", "--range", "a..b", "--json", "--fail"])
            self.assertEqual((code, err.getvalue()), (1, ""))
            rec = json.loads(out.getvalue().strip())
            self.assertEqual(rec["reason"], "exact-name")
            self.assertEqual(rec["new"]["file"], "src/b.py")
