import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wf import cli, codemap
from wf.commands import map as map_cmd


FILES = {
    "src/board.py": (
        "import json\n"
        "from pathlib import Path\n\n"
        "class Board:\n"
        "    def items(self):\n"
        "        return [1, 2]\n\n"
        "    def clear(self):\n"
        "        return None\n\n"
        "def helper():\n"
        "    return 42\n"
    ),
    "src/other.py": "def helper():\n    return 99\n",
}


class FakeShowRunner:
    def __init__(self, files=FILES):
        self.files = dict(files)
        self.root = Path(tempfile.mkdtemp()).resolve()
        for rel, text in self.files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        (self.root / ".git").mkdir()
        self.cwd = str(self.root)

    def git(self, *args):
        if args[:2] == ("ls-files", "-z"):
            return "\0".join(self.files) + "\0"
        if args[-1] == "--git-common-dir":
            return str(self.root / ".git") + "\n"
        if args == ("rev-parse", "HEAD"):
            return "abc123\n"
        if args[0] == "status":
            return ""
        raise AssertionError(args)

    def read(self, path):
        return self.files.get(path, "")

    def ast_grep(self, rules, paths):
        out = []
        for f in paths:
            if f == "src/board.py":
                out.extend([
                    {"file": f, "range": {"start": {"line": 3}, "end": {"line": 8}},
                     "ruleId": "python:class", "metaVariables": {"single": {"NAME": {"text": "Board"}}}},
                    {"file": f, "range": {"start": {"line": 4}, "end": {"line": 5}},
                     "ruleId": "python:def", "metaVariables": {"single": {"NAME": {"text": "items"}}}},
                    {"file": f, "range": {"start": {"line": 7}, "end": {"line": 8}},
                     "ruleId": "python:def", "metaVariables": {"single": {"NAME": {"text": "clear"}}}},
                    {"file": f, "range": {"start": {"line": 10}, "end": {"line": 11}},
                     "ruleId": "python:def", "metaVariables": {"single": {"NAME": {"text": "helper"}}}},
                ])
            elif f == "src/other.py":
                out.append({"file": f, "range": {"start": {"line": 0}, "end": {"line": 1}},
                            "ruleId": "python:def", "metaVariables": {"single": {"NAME": {"text": "helper"}}}})
        return out


def run_show(argv, runner):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(codemap, "RUNNER", runner), \
            mock.patch.object(map_cmd, "optional_config", return_value=None), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["show", *argv])
    return code, out.getvalue(), err.getvalue()


class ShowTest(unittest.TestCase):
    def setUp(self):
        self.runner = FakeShowRunner()

    def test_show_line_range_and_imports(self):
        code, out, err = run_show(["src/board.py:4-6", "--imports"], self.runner)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("# src/board.py imports\n   1  import json\n   2  from pathlib import Path", out)
        self.assertIn("# src/board.py:4-6\n   4  class Board:\n   5      def items(self):\n   6          return [1, 2]", out)

    def test_show_path_symbol_and_parent_child(self):
        code, out, err = run_show(["src/board.py:Board.items", "src/board.py:helper"], self.runner)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("# src/board.py:5-6 (def items)", out)
        self.assertIn("   5      def items(self):", out)
        self.assertIn("# src/board.py:11-12 (def helper)", out)
        self.assertNotIn("clear", out)

    def test_show_bare_symbol_across_files_and_json(self):
        code, out, err = run_show(["helper", "--json"], self.runner)
        self.assertEqual((code, err), (0, ""))
        records = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([r["path"] for r in records], ["src/board.py", "src/other.py"])
        self.assertEqual(records[0]["start"], 11)
        self.assertEqual(records[1]["start"], 1)

    def test_show_errors(self):
        code, _, err = run_show(["src/board.py:missing"], self.runner)
        self.assertEqual(code, 1)
        self.assertIn("not found", err)
        code, _, err = run_show(["src/board.py:10-5"], self.runner)
        self.assertEqual(code, 2)
        self.assertIn("bad line range", err)


if __name__ == "__main__":
    unittest.main()
