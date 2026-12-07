import contextlib
import importlib.metadata
import io
import json
import unittest
from unittest import mock

from wf import cli


class VersionTest(unittest.TestCase):
    def test_version_without_vcs_info(self):
        dist = mock.Mock(version="0.2.0")
        dist.read_text.return_value = json.dumps({"url": "file:///tmp/wf"})
        with mock.patch("importlib.metadata.distribution", return_value=dist):
            self.assertEqual(cli._version(), "wf 0.2.0")

    def test_version_with_vcs_commit(self):
        dist = mock.Mock(version="0.2.0")
        dist.read_text.return_value = json.dumps({"vcs_info": {"vcs": "git", "commit_id": "abcdef1234567890"}})
        with mock.patch("importlib.metadata.distribution", return_value=dist):
            self.assertEqual(cli._version(), "wf 0.2.0 (abcdef1)")

    def test_version_package_not_found(self):
        with mock.patch("importlib.metadata.distribution", side_effect=importlib.metadata.PackageNotFoundError):
            self.assertEqual(cli._version(), "wf 0.0.0")

    def test_cli_version_flag(self):
        out = io.StringIO()
        with mock.patch.object(cli, "_version", return_value="wf 0.2.0 (abc1234)"), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            cli.main(["--version"])
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(out.getvalue(), "wf 0.2.0 (abc1234)\n")


if __name__ == "__main__":
    unittest.main()
