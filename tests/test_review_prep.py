import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

_path = Path(__file__).resolve().parent.parent / "plugins" / "wf-review" / "scripts" / "review_prep.py"
_spec = importlib.util.spec_from_file_location("review_prep", _path)
prep = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prep)


class ReviewPrepTest(unittest.TestCase):
    def test_linked_issue(self):
        self.assertEqual(prep.linked_issue("Closes #9\n\nbody"), 9)
        self.assertEqual(prep.linked_issue("This fixes #12 and closes #13"), 12)
        self.assertEqual(prep.linked_issue("Resolved #4"), 4)
        self.assertIsNone(prep.linked_issue("Refs #9"))
        self.assertIsNone(prep.linked_issue(None))

    def test_claude_md_paths_are_root_and_ancestors_of_changes_only(self):
        tree = ["CLAUDE.md", "src/CLAUDE.md", "src/wf/CLAUDE.md", "docs/CLAUDE.md", "README.md"]
        self.assertEqual(prep.claude_md_paths(tree, ["src/wf/gh.py"]),
                         ["CLAUDE.md", "src/CLAUDE.md", "src/wf/CLAUDE.md"])
        self.assertEqual(prep.claude_md_paths(["README.md"], ["a.py"]), [])

    def test_stop_reason(self):
        self.assertEqual(prep.stop_reason({"state": "closed", "merged": True}, []), "merged")
        self.assertEqual(prep.stop_reason({"state": "closed", "merged": False}, []), "closed")
        self.assertEqual(prep.stop_reason({"state": "open", "draft": True}, []), "draft")
        self.assertEqual(prep.stop_reason({"state": "open"}, [{"body": "x\n<!-- wf-review -->\n"}]), "already reviewed")
        self.assertIsNone(prep.stop_reason({"state": "open"}, [{"body": "### Code review"}]))

    def test_review_comments_collects_what_a_fix_round_answers(self):
        text = prep.review_comments(
            [{"user": {"login": "bot"}, "state": "COMMENTED", "body": "Two issues."}, {"body": ""}],
            [{"path": "src/a.py", "line": 4, "body": "Off by one."}],
            [{"body": "<!-- wf-review -->\n### Review"}, {"body": "Thanks!"}])
        self.assertIn("## Review by bot (COMMENTED)\n\nTwo issues.", text)
        self.assertIn("## src/a.py:4\n\nOff by one.", text)
        self.assertIn("### Review", text)
        self.assertNotIn("Thanks!", text)
        self.assertEqual(prep.review_comments([], [], []), "none\n")

    def test_split_diff_omits_fixtures_and_lock_files(self):
        diff = ("diff --git a/src/a.py b/src/a.py\n+x\n"
                "diff --git a/tests/fixtures/items.json b/tests/fixtures/items.json\n+{}\n"
                "diff --git a/uv.lock b/uv.lock\n+lock\n"
                "diff --git a/docs/fixtures.md b/docs/fixtures.md\n+doc\n")
        kept, omitted = prep.split_diff(diff)
        self.assertEqual(omitted, ["tests/fixtures/items.json", "uv.lock"])
        self.assertIn("src/a.py", kept)
        self.assertIn("docs/fixtures.md", kept)
        self.assertNotIn("items.json", kept)

    def test_split_diff_keeps_a_rename_out_of_fixtures(self):
        diff = "diff --git a/tests/fixtures/gen.py b/src/gen.py\nsimilarity index 90%\n"
        kept, omitted = prep.split_diff(diff)
        self.assertEqual(omitted, [])
        self.assertIn("src/gen.py", kept)

    def test_history_path_follows_a_rename(self):
        self.assertEqual(prep.history_path({"filename": "src/new.py", "previous_filename": "src/old.py"}), "src/old.py")
        self.assertEqual(prep.history_path({"filename": "src/a.py"}), "src/a.py")

    def test_history_lane(self):
        self.assertTrue(prep.history_lane(["src/a.py"], ""))
        self.assertTrue(prep.history_lane([], "`wf` replaces all three copies of tools/board"))
        self.assertTrue(prep.history_lane([], "Ported from the shell scripts"))
        self.assertFalse(prep.history_lane([], "Add a new command"))

    def test_claude_md_paths_come_from_git_in_a_checkout_of_the_head(self):
        import json
        import tempfile
        from unittest import mock
        head = "abc1234"
        pr = {"title": "t", "state": "open", "body": "", "head": {"sha": head}, "base": {"sha": "base000"},
              "additions": 1, "deletions": 0}
        paths = []

        def gh(path, accept=None, paginate=False, optional=False):
            paths.append(path)
            if path.endswith("/pulls/12") and not accept:
                return pr
            if path.endswith("/pulls/12/files?per_page=100"):
                return [{"filename": "src/wf/a.py", "status": "added"}]
            return "" if accept else []

        def git(argv, **kw):
            out = {"rev-parse": head + "\n", "ls-files": "CLAUDE.md\nsrc/CLAUDE.md\ndocs/CLAUDE.md\n"}[argv[1]]
            return mock.Mock(returncode=0, stdout=out, stderr="")

        out = Path(tempfile.mkdtemp())
        with mock.patch.object(prep, "_gh", side_effect=gh), mock.patch.object(prep.subprocess, "run", side_effect=git), \
                mock.patch.object(prep.shutil, "which", return_value=None), mock.patch("builtins.print"):
            prep.main(["12", "--repo", "o/r", "--dir", str(out)])
        self.assertFalse([p for p in paths if "/git/trees/" in p])
        result = json.loads((out / "prep.json").read_text())
        self.assertEqual((result["claude_md"], result["claude_md_incomplete"]), (["CLAUDE.md", "src/CLAUDE.md"], False))


if __name__ == "__main__":
    unittest.main()

    def test_map_skips_when_not_at_the_pr_head(self):
        import tempfile
        from unittest import mock
        out = Path(tempfile.mkdtemp())
        with mock.patch.object(prep.shutil, "which", return_value="/usr/bin/wf"), \
                mock.patch.object(prep.subprocess, "run") as run:
            self.assertEqual(prep._map(out, ["README.md"], "2222222"), (None, "no changed code files"))
            run.return_value = mock.Mock(stdout="1111111\n")
            self.assertEqual(prep._map(out, ["a.py"], "2222222"), (None, "checkout is at 1111111, PR head is 2222222"))
            run.side_effect = [mock.Mock(stdout="2222222\n"), mock.Mock(returncode=0, stdout="# wf map: 1\n", stderr="")]
            self.assertEqual(prep._map(out, ["a.py", "README.md"], "2222222"), (str(out / "map.md"), None))
            self.assertEqual(run.call_args.args[0][:3], ["wf", "map", "--budget"])
            self.assertEqual(run.call_args.args[0][-1], "a.py")  # README.md is not a seed
        with mock.patch.object(prep.shutil, "which", return_value=None):
            self.assertEqual(prep._map(out, ["a.py"], "2222222"), (None, "wf is not installed"))


class ApiModeTest(unittest.TestCase):
    def config(self, text):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name) / ".workflow.toml"
        path.write_text(text)
        return str(path)

    def mode(self, flag=None, config=None):
        env = {"WF_CONFIG": config} if config else {}
        with mock.patch.dict(os.environ, env):
            if not config:
                os.environ.pop("WF_CONFIG", None)
            return prep.api_mode(flag)

    def test_api_flag_wins(self):
        self.assertEqual(self.mode("graphql", self.config('api = "rest"\n')), "graphql")

    def test_api_from_config(self):
        self.assertEqual(self.mode(config=self.config('api = "graphql"\n')), "graphql")
        self.assertEqual(self.mode(config=self.config('x = 1\n')), "rest")

    def test_api_no_config_is_rest(self):
        with tempfile.TemporaryDirectory() as d:
            cwd = os.getcwd()
            os.chdir(d)
            try:
                self.assertEqual(self.mode(), "rest")
            finally:
                os.chdir(cwd)

    def test_api_bad_value_exits(self):
        path = self.config('api = "soap"\n')
        with self.assertRaises(SystemExit) as cm:
            self.mode(config=path)
        self.assertIn(path, str(cm.exception))
        self.assertIn("'soap'", str(cm.exception))

    def test_api_unparsable_config_exits(self):
        path = self.config("api = \n")
        with self.assertRaises(SystemExit) as cm:
            self.mode(config=path)
        self.assertIn(path, str(cm.exception))

    def test_api_missing_wf_config_exits(self):
        with self.assertRaises(SystemExit) as cm:
            self.mode(config="/nonexistent/.workflow.toml")
        self.assertIn("/nonexistent/.workflow.toml", str(cm.exception))

    def test_api_in_stop_prep(self):
        with tempfile.TemporaryDirectory() as d:
            pr = {"title": "t", "state": "closed", "merged": False}
            with mock.patch.object(prep, "_gh", side_effect=lambda path, **k: pr if "pulls" in path else []):
                prep.main(["5", "--repo", "o/r", "--dir", d, "--api", "graphql"])
            data = json.loads((Path(d) / "prep.json").read_text())
        self.assertEqual((data["stop"], data["api"]), ("closed", "graphql"))


GATES = {"always": True, "issue_or_claude_md": True, "history": False}


class LanesTest(unittest.TestCase):
    def run_prep(self, *argv, config="", issue=None, additions=1, deletions=0, history=False, state="open", comments=()):
        """prep.json from main on PR 12 (closing #7 when `issue` is given), with `config` as the --config file."""
        d = Path(tempfile.mkdtemp())
        (d / "c.toml").write_text(config)
        pr = {"title": "t", "state": state, "body": "Closes #7" if issue else "", "head": {"sha": "abc1234"},
              "base": {"sha": "base000"}, "additions": additions, "deletions": deletions}

        def gh(path, accept=None, paginate=False, optional=False):
            if path.endswith("/pulls/12") and not accept:
                return pr
            if path.endswith("/issues/7"):
                return issue
            if "/issues/12/comments" in path:
                return list(comments)
            if path.endswith("/pulls/12/files?per_page=100"):
                return [{"filename": "src/a.py", "status": "modified"}]
            if "/commits?" in path:
                return [{"sha": "old"}] if history else []
            return "" if accept else []

        def git(cmd, **kw):
            return mock.Mock(returncode=0, stdout={"rev-parse": "abc1234\n"}.get(cmd[1], ""), stderr="")

        with mock.patch.object(prep, "_gh", side_effect=gh), mock.patch.object(prep.subprocess, "run", side_effect=git), \
                mock.patch.object(prep.shutil, "which", return_value=None), mock.patch("builtins.print"):
            prep.main(["12", "--repo", "o/r", "--dir", str(d / "out"), "--config", str(d / "c.toml"), *argv])
        return json.loads((d / "out" / "prep.json").read_text())

    def names(self, review, tier, **gates):
        return [x["name"] for x in prep.resolve_lanes(review, tier, {**GATES, **gates})]

    def test_default_lanes_match_today(self):
        today = {"light": ("correctness", "reuse"), "standard": ("correctness", "spec", "reuse", "history?"),
                 "deep": ("correctness", "spec", "reuse", "history"), "fix": ("correctness",)}
        for tier, lanes in today.items():
            for history in (True, False):
                for issue in (True, False):
                    # wf review's old _lanes(), then the recipe's "skip spec if there is no issue and no CLAUDE.md"
                    want = [x.rstrip("?") for x in lanes if not x.endswith("?") or history]
                    want = [x for x in want if x != "spec" or issue]
                    self.assertEqual(self.names({}, tier, issue_or_claude_md=issue, history=history), want,
                                     (tier, history, issue))
        issue = {"title": "T", "body": "", "labels": []}
        data = self.run_prep(issue=issue, history=True)
        self.assertEqual((data["tier"], [x["name"] for x in data["lanes"]]),
                         ("standard", ["correctness", "spec", "reuse", "history"]))
        self.assertEqual(data["lanes"][0], {"name": "correctness", "brief": prep.BUILTIN_LANES["correctness"]["brief"],
                                            "model": None, "opencode_model": None})
        self.assertEqual([x["name"] for x in self.run_prep()["lanes"]], ["correctness", "reuse"])

    def test_custom_lane_added_and_removed(self):
        data = self.run_prep("--tier", "deep", config='[review.lanes.security]\nbrief = "Find injection."\n'
                                                      '[review.tiers]\ndeep = ["correctness", "security"]\n')
        self.assertEqual(data["lanes"], [
            {"name": "correctness", "brief": prep.BUILTIN_LANES["correctness"]["brief"], "model": None,
             "opencode_model": None},
            {"name": "security", "brief": "Find injection.", "model": None, "opencode_model": None}])

    def test_builtin_override_keeps_other_keys(self):
        review = {"lanes": {"reuse": {"model": "haiku"}, "spec": {"opencode_model": "openai/gpt-6"}}}
        lanes = {x["name"]: x for x in prep.resolve_lanes(review, "standard", GATES)}
        self.assertEqual(lanes["reuse"], {"name": "reuse", "brief": prep.BUILTIN_LANES["reuse"]["brief"],
                                          "model": "haiku", "opencode_model": None})
        self.assertEqual(lanes["spec"]["brief"], prep.BUILTIN_LANES["spec"]["brief"])
        # spec keeps its issue_or_claude_md gate
        self.assertNotIn("spec", self.names(review, "standard", issue_or_claude_md=False))

    def test_question_mark_gate(self):
        review = {"tiers": {"standard": ["correctness", "history?"], "deep": ["correctness", "history"]}}
        self.assertEqual(self.names(review, "standard", history=False), ["correctness"])
        self.assertEqual(self.names(review, "standard", history=True), ["correctness", "history"])
        self.assertEqual(self.names(review, "deep", history=False), ["correctness", "history"])

    def test_standalone_tier_from_size_label(self):
        issue = {"title": "T", "body": "", "labels": [{"name": "effort:L"}]}
        self.assertEqual(self.run_prep(issue=issue, config="[review]\ntiered = true\n")["tier"], "deep")
        self.assertEqual(self.run_prep(issue=issue, config='[review]\ntiered = true\n[labels]\nsize_prefix = "size/"\n',
                                       additions=100)["tier"], "light")  # no size/ label: by the diff
        self.assertEqual(self.run_prep("--tier", "light", issue=issue, config="[review]\ntiered = true\n")["tier"],
                         "light")

    def test_standalone_tier_from_diff(self):
        self.assertEqual(self.run_prep(config="[review]\ntiered = true\n", additions=150, deletions=50)["tier"],
                         "standard")
        self.assertEqual(self.run_prep(config="[review]\ntiered = false\n", additions=900)["tier"], "standard")
        self.assertEqual(self.run_prep(additions=900)["tier"], "standard")

    def test_fix_round_uses_fix_list(self):
        data = self.run_prep("--since", "old5678", "--tier", "deep")
        self.assertEqual((data["tier"], [x["name"] for x in data["lanes"]]), ("fix", ["correctness"]))
        data = self.run_prep("--since", "old5678", config='[review.tiers]\nfix = ["correctness", "reuse"]\n')
        self.assertEqual([x["name"] for x in data["lanes"]], ["correctness", "reuse"])

    def test_stopped_prep_has_no_tier_or_lanes(self):
        data = self.run_prep(state="closed")
        self.assertEqual(data["stop"], "closed")
        self.assertNotIn("tier", data)
        self.assertNotIn("lanes", data)

    def test_fix_round_after_a_wf_review_comment_is_not_stopped(self):
        """The recipe stops on a set `stop`, so a fix round (and --force) must leave it null."""
        reviewed = [{"body": prep.MARKER + "\n### Review (wf-review)"}]
        self.assertEqual(self.run_prep(comments=reviewed)["stop"], "already reviewed")
        for flags in (("--since", "old5678"), ("--force",)):
            data = self.run_prep(*flags, comments=reviewed)
            self.assertEqual((data["stop"], data["stop_overridden"]), (None, "already reviewed"), flags)
            self.assertTrue(data["lanes"], flags)

    def test_since_lifts_only_already_reviewed(self):
        data = self.run_prep("--since", "old5678", state="closed")
        self.assertEqual((data["stop"], data["stop_overridden"]), ("closed", None))
        self.assertNotIn("lanes", data)
        data = self.run_prep("--since", "old5678", "--force", state="closed")
        self.assertEqual((data["stop"], data["stop_overridden"]), (None, "closed"))

    def test_lane_config_errors(self):
        review = {"lanes": {"security": {},  # missing_brief
                            "perf": {"brief": "b", "when": "sometimes"},  # bad_when
                            "style": {"brief": "b", "model": "gpt"},  # bad_model
                            "docs": {"brief": "b", "colour": "red"}},  # unknown_key
                  "tiers": {"deep": ["correctness", "secrity"],  # unknown_lane
                            "huge": ["correctness"],  # bad_tier
                            "light": [],  # empty_tier
                            "standard": ["correctness", "reuse?", "reuse"]}}  # duplicate_lane
        errors = prep.lane_config_errors(review)
        self.assertEqual(sorted(e.split(": ")[0] for e in errors),
                         sorted(["missing_brief", "bad_when", "bad_model", "unknown_key", "unknown_lane", "bad_tier",
                                 "empty_tier", "duplicate_lane"]))
        self.assertIn("unknown_lane: [review.tiers].deep: no lane named 'secrity'", errors)
        self.assertEqual(prep.lane_config_errors({}), [])
        self.assertEqual(prep.lane_config_errors({
            "lanes": {"security": {"brief": "Find injection.", "when": "history", "model": "opus",
                                   "opencode_model": "anthropic/claude-opus-5-5"}, "reuse": {"model": "haiku"}},
            "tiers": {"deep": ["correctness", "security?", "reuse"], "fix": ["correctness"]}}), [])
        with self.assertRaises(SystemExit) as cm:
            self.run_prep(config='[review.tiers]\ndeep = ["correctness", "secrity"]\n')
        self.assertIn("unknown_lane: [review.tiers].deep: no lane named 'secrity'", str(cm.exception))

    def test_light_tier_runs_spec_when_issue_has_replaces(self):
        issue_replaces = {"title": "T", "body": "## Replaces\n- `src/old.py` — `old_fn`\n", "labels": []}
        # Clean replaces_check (checked at HEAD, no remaining files/hits, deletions > 0) skips spec on light
        data_clean = self.run_prep("--tier", "light", issue=issue_replaces, deletions=3)
        self.assertEqual([x["name"] for x in data_clean["lanes"]], ["correctness", "reuse"])
        self.assertIsNotNone(data_clean["replaces_check"])
        self.assertFalse(prep.replaces_flagged(data_clean["replaces_check"]))

        # Flagged replaces_check (e.g. zero deletions) includes spec on light
        data_flagged = self.run_prep("--tier", "light", issue=issue_replaces, deletions=0)
        self.assertEqual([x["name"] for x in data_flagged["lanes"]], ["correctness", "spec", "reuse"])
        self.assertTrue(prep.replaces_flagged(data_flagged["replaces_check"]))

        issue_none = {"title": "T", "body": "## Replaces\n\nNone\n", "labels": []}
        data_none = self.run_prep("--tier", "light", issue=issue_none)
        self.assertEqual([x["name"] for x in data_none["lanes"]], ["correctness", "reuse"])
        self.assertIsNone(data_none["replaces_check"])

        data_no_issue = self.run_prep("--tier", "light")
        self.assertEqual([x["name"] for x in data_no_issue["lanes"]], ["correctness", "reuse"])

        # Explicit [review.tiers].light override is respected even when flagged
        data_override = self.run_prep("--tier", "light", issue=issue_replaces, deletions=0,
                                      config='[review.tiers]\nlight = ["correctness", "reuse"]\n')
        self.assertEqual([x["name"] for x in data_override["lanes"]], ["correctness", "reuse"])


class ReplacesTest(unittest.TestCase):
    def test_parse_replaces(self):
        self.assertEqual(prep.parse_replaces(None), [])
        self.assertEqual(prep.parse_replaces("## Why\nAdd feature.\n"), [])
        self.assertEqual(prep.parse_replaces("## Replaces\n<!-- comment -->\n\n"), [])
        self.assertEqual(prep.parse_replaces("## Replaces\nNone\n"), [])
        self.assertEqual(prep.parse_replaces("## Replaces\n- None.\n"), [])
        self.assertEqual(prep.parse_replaces('## Replaces\n"None"\n## Tests\n- t1\n'), [])
        body = "## Replaces\n<!-- note -->\n- `src/old.py` — `old_fn`\n* Legacy config key `old_key`\n## Tests\n- `test_new`\n"
        self.assertEqual(prep.parse_replaces(body), ["`src/old.py` — `old_fn`", "Legacy config key `old_key`"])

    def test_history_lane_replaces_section(self):
        self.assertFalse(prep.history_lane([], "## Replaces\n<!-- comment -->\n\nNone\n"))
        self.assertTrue(prep.history_lane([], "## Replaces\n- `src/old.py` — `old_fn`\n"))

    def test_check_replaces(self):
        self.assertIsNone(prep.check_replaces([], "abc1234", 0))

        calls = []

        def git_at_head(cmd, **kw):
            calls.append(cmd)
            if cmd[1] == "rev-parse":
                return mock.Mock(returncode=0, stdout="abc1234\n", stderr="")
            if cmd[1] == "ls-files":
                return mock.Mock(returncode=0, stdout="src/old.py\n", stderr="")
            if cmd[1] == "grep":
                return mock.Mock(returncode=0, stdout="src/caller.py:12:old_fn()\nsrc/other.py:5:legacy_fn()\n", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(prep.subprocess, "run", side_effect=git_at_head):
            res = prep.check_replaces(["`src/old.py` — `old_fn` and `legacy_fn`", "Output: legacy JSON format", "Remove docs/old.md"], "abc1234", 0)
        self.assertEqual(res, {
            "items": ["`src/old.py` — `old_fn` and `legacy_fn`", "Output: legacy JSON format", "Remove docs/old.md"],
            "still_present_files": ["src/old.py"],
            "remaining_symbol_hits": {"old_fn": ["src/caller.py:12"], "legacy_fn": ["src/other.py:5"]},
            "zero_deletions": True,
            "checked_at_head": True,
        })
        # Single batched grep and scoped ls-files; prose words ("Output", "legacy", "JSON", "format") are not grepped
        grep_cmds = [c for c in calls if c[1] == "grep"]
        self.assertEqual(len(grep_cmds), 1)
        self.assertEqual(grep_cmds[0], ["git", "grep", "-n", "-F", "-e", "old_fn", "-e", "legacy_fn"])
        ls_cmds = [c for c in calls if c[1] == "ls-files"]
        self.assertEqual(ls_cmds[0], ["git", "ls-files", "--", "src/old.py", "docs/old.md"])

        with mock.patch.object(prep.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="deadbeef\n", stderr="")):
            off = prep.check_replaces(["`src/old.py` — `old_fn`"], "abc1234", 5)
        self.assertEqual(off, {
            "items": ["`src/old.py` — `old_fn`"],
            "still_present_files": [],
            "remaining_symbol_hits": {},
            "zero_deletions": False,
            "checked_at_head": False,
        })

    def test_needs_history_probe_and_local_git(self):
        self.assertFalse(prep.needs_history_probe({}, "light"))
        self.assertTrue(prep.needs_history_probe({}, "standard"))
        self.assertFalse(prep.needs_history_probe({}, "deep"))
        self.assertFalse(prep.needs_history_probe({}, "fix"))
        self.assertTrue(prep.needs_history_probe({"tiers": {"light": ["correctness", "history?"]}}, "light"))

        # Local base commit uses a single git log -1 and 0 REST calls
        def git_local(cmd, **kw):
            if cmd[1] == "cat-file":
                return mock.Mock(returncode=0, stdout="commit\n", stderr="")
            if cmd[1] == "log":
                return mock.Mock(returncode=0, stdout="abc1234\n", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(prep.subprocess, "run", side_effect=git_local), \
                mock.patch.object(prep, "_gh", side_effect=AssertionError("REST should not be called")):
            self.assertEqual(prep._probe_history("o/r", "base000", [{"filename": "a.py", "status": "modified"}]),
                             ["a.py"])

        # Non-local base falls back to REST and stops on first hit
        gh_calls = []

        def gh_first_hit(path, **kw):
            gh_calls.append(path)
            return [{"sha": "1"}]

        with mock.patch.object(prep.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="", stderr="")), \
                mock.patch.object(prep, "_gh", side_effect=gh_first_hit):
            res = prep._probe_history("o/r", "base000", [
                {"filename": "a.py", "status": "modified"},
                {"filename": "b.py", "status": "modified"},
            ])
        self.assertEqual(res, ["a.py"])
        self.assertEqual(len(gh_calls), 1)

    def test_skips_history_probe_and_scopes_since_map(self):
        pr = {"title": "t", "state": "open", "body": "", "head": {"sha": "abc1234"},
              "base": {"sha": "base000"}, "additions": 10, "deletions": 2}
        for argv in (["--tier", "light"], ["--tier", "deep"], ["--since", "old5678"]):
            gh_paths = []

            def gh(path, accept=None, paginate=False, optional=False):
                gh_paths.append(path)
                if path.endswith("/pulls/12") and not accept:
                    return pr
                if path.endswith("/pulls/12/files?per_page=100"):
                    return [{"filename": "src/pr_only.py", "status": "modified"}]
                return "" if accept else []

            def git(cmd, **kw):
                if cmd[1] == "rev-parse":
                    return mock.Mock(returncode=0, stdout="abc1234\n", stderr="")
                if cmd[1] == "diff" and "--name-only" in cmd:
                    return mock.Mock(returncode=0, stdout="src/fix_only.py\n", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")

            d = Path(tempfile.mkdtemp())
            with mock.patch.object(prep, "_gh", side_effect=gh), \
                    mock.patch.object(prep.subprocess, "run", side_effect=git), \
                    mock.patch.object(prep, "_map", return_value=(None, "skip")) as map_mock, \
                    mock.patch.object(prep.shutil, "which", return_value=None), \
                    mock.patch("builtins.print"):
                prep.main(["12", "--repo", "o/r", "--dir", str(d), *argv])
            self.assertFalse([p for p in gh_paths if "/commits?" in p], argv)
            if "--since" in argv:
                self.assertEqual(map_mock.call_args.args[1], ["src/fix_only.py"])

    def test_sprint_tier_lanes_and_map_budget(self):
        self.assertEqual(prep.lane_config_errors({"tiers": {"sprint": ["correctness", "spec?", "reuse"]}}), [])
        lanes = prep.resolve_lanes({}, "sprint", {"always": True, "issue_or_claude_md": True, "history": True})
        self.assertEqual([x["name"] for x in lanes], ["correctness", "spec", "reuse", "history"])

        pr = {"title": "t", "state": "open", "body": "", "head": {"sha": "abc1234"},
              "base": {"sha": "base000"}, "additions": 10, "deletions": 2}

        def gh(path, accept=None, paginate=False, optional=False):
            if path.endswith("/pulls/12") and not accept:
                return pr
            if path.endswith("/pulls/12/files?per_page=100"):
                return [{"filename": "src/a.py", "status": "modified"}]
            return "" if accept else []

        def git(cmd, **kw):
            if cmd[1] == "rev-parse":
                return mock.Mock(returncode=0, stdout="abc1234\n", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        d = Path(tempfile.mkdtemp())
        with mock.patch.object(prep, "_gh", side_effect=gh), \
                mock.patch.object(prep.subprocess, "run", side_effect=git), \
                mock.patch.object(prep, "_map", return_value=(None, "skip")) as map_mock, \
                mock.patch.object(prep.shutil, "which", return_value=None), \
                mock.patch("builtins.print"):
            prep.main(["12", "--repo", "o/r", "--dir", str(d), "--tier", "sprint"])
        self.assertEqual(map_mock.call_args.kwargs["budget"], 3000)

    def test_linked_issues_returns_all_unique_in_order(self):
        body = "Closes #10, fixes #11, resolves #10, and closes #12.\nRefs #99."
        self.assertEqual(prep.linked_issues(body), [10, 11, 12])
        self.assertEqual(prep.linked_issue(body), 10)
        self.assertEqual(prep.linked_issues(None), [])

    def test_multi_issue_prep_writes_issues_dir_and_per_issue_replaces(self):
        pr = {"title": "Sprint 5", "state": "open", "body": "Closes #10\nFixes #11\n",
              "head": {"sha": "abc1234"}, "base": {"sha": "base000"}, "additions": 20, "deletions": 5}
        issues_data = {
            10: {"title": "First", "body": "## Replaces\n- `src/old10.py`\n", "labels": [{"name": "effort:S"}]},
            11: {"title": "Second", "body": "## Why\nAdd thing.\n", "labels": [{"name": "effort:M"}]},
        }

        def gh(path, accept=None, paginate=False, optional=False):
            if path.endswith("/pulls/12") and not accept:
                return pr
            if path.endswith("/pulls/12/files?per_page=100"):
                return [{"filename": "src/a.py", "status": "modified"}]
            for n, data in issues_data.items():
                if path.endswith(f"/issues/{n}"):
                    return data
            return "" if accept else []

        def git(cmd, **kw):
            if cmd[1] == "rev-parse":
                return mock.Mock(returncode=0, stdout="abc1234\n", stderr="")
            if cmd[1] == "ls-files" and "src/old10.py" in cmd:
                return mock.Mock(returncode=0, stdout="src/old10.py\n", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        d = Path(tempfile.mkdtemp())
        with mock.patch.object(prep, "_gh", side_effect=gh), \
                mock.patch.object(prep.subprocess, "run", side_effect=git), \
                mock.patch.object(prep, "_map", return_value=(None, "skip")), \
                mock.patch.object(prep.shutil, "which", return_value=None), \
                mock.patch("builtins.print"):
            prep.main(["12", "--repo", "o/r", "--dir", str(d)])
        data = json.loads((d / "prep.json").read_text())
        self.assertIsNone(data["issue"])
        self.assertIsNone(data["replaces_check"])
        self.assertEqual([i["number"] for i in data["issues"]], [10, 11])
        self.assertTrue((d / "issues" / "10.md").is_file())
        self.assertTrue((d / "issues" / "11.md").is_file())
        self.assertFalse((d / "issue.md").exists())
        self.assertEqual(data["issues"][0]["replaces_check"]["still_present_files"], ["src/old10.py"])
        self.assertIsNone(data["issues"][1]["replaces_check"])

    def test_spec_lane_sharding_above_threshold(self):
        issues = [{"number": n, "title": f"Issue {n}", "path": f"/tmp/issues/{n}.md"} for n in (10, 11, 12, 13, 14, 15)]
        gates = {"always": True, "issue_or_claude_md": True, "history": False}
        unsharded = prep.resolve_lanes({}, "sprint", gates, issues=issues[:5])
        self.assertEqual([x["name"] for x in unsharded], ["correctness", "spec", "reuse"])
        self.assertIn("issues/*.md", unsharded[1]["brief"])

        prs = [{"number": 100 + n, "issues": [n], "patch": f"/tmp/prs/{100 + n}.patch"} for n in (10, 11, 12, 13, 14, 15)]
        sharded = prep.resolve_lanes({}, "sprint", gates, issues=issues, prs=prs)
        self.assertEqual([x["name"] for x in sharded],
                         ["correctness", "spec-#10", "spec-#11", "spec-#12", "spec-#13", "spec-#14", "spec-#15", "reuse"])
        self.assertIn("/tmp/issues/10.md", sharded[1]["brief"])
        self.assertIn("/tmp/prs/110.patch", sharded[1]["brief"])

    def test_range_mode_builds_local_diff_and_discovers_issues(self):
        import subprocess
        repo_dir = Path(tempfile.mkdtemp())
        out_dir = Path(tempfile.mkdtemp())
        old_cwd = Path.cwd()
        try:
            subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
            (repo_dir / "a.py").write_text("x = 1\n")
            subprocess.run(["git", "add", "a.py"], cwd=repo_dir, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)
            base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, capture_output=True, text=True, check=True).stdout.strip()
            (repo_dir / "a.py").write_text("x = 2\ny = 3\n")
            subprocess.run(["git", "commit", "-qam", "feat: one\n\nCloses #10"], cwd=repo_dir, check=True)
            (repo_dir / "b.py").write_text("z = 4\n")
            subprocess.run(["git", "add", "b.py"], cwd=repo_dir, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "feat: two\n\nFixes #11"], cwd=repo_dir, check=True)
            head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, capture_output=True, text=True, check=True).stdout.strip()

            def gh(path, accept=None, paginate=False, optional=False):
                if path.endswith("/issues/10"):
                    return {"title": "One", "body": "Body 10", "labels": []}
                if path.endswith("/issues/11"):
                    return {"title": "Two", "body": "Body 11", "labels": []}
                return []

            os.chdir(repo_dir)
            with mock.patch.object(prep, "_gh", side_effect=gh), \
                    mock.patch.object(prep, "_map", return_value=(None, "skip")), \
                    mock.patch.object(prep.shutil, "which", return_value=None), \
                    mock.patch("builtins.print"):
                prep.main(["--range", f"{base_sha}..{head_sha}", "--repo", "o/r", "--dir", str(out_dir)])
            data = json.loads((out_dir / "prep.json").read_text())
            self.assertEqual(data["mode"], "range")
            self.assertEqual(data["tier"], "sprint")
            self.assertEqual([i["number"] for i in data["issues"]], [10, 11])
            self.assertEqual(data["changed_files"], ["a.py", "b.py"])
            self.assertIn("b.py", (out_dir / "diff.patch").read_text())
        finally:
            os.chdir(old_cwd)

    def test_prs_manifest_populates_prs_and_copies_patches(self):
        d = Path(tempfile.mkdtemp())
        src_patch = d / "src-101.patch"
        src_patch.write_text("diff --git a/a.py b/a.py\n+1\n")
        manifest = d / "prs.json"
        manifest.write_text(json.dumps([
            {"number": 101, "title": "PR 101", "head": "h1", "base": "main", "issue": 10,
             "files": ["a.py"], "patch": str(src_patch)},
            {"number": 102, "title": "PR 102", "head": "h2", "base": "main", "issue": 11,
             "files": ["b.py"], "patch_text": "diff --git a/b.py b/b.py\n+2\n"},
        ]))
        out = d / "out"
        out.mkdir()
        prs = prep._prepare_prs(manifest, out)
        self.assertEqual([p["number"] for p in prs], [101, 102])
        self.assertEqual(Path(prs[0]["patch"]).read_text(), "diff --git a/a.py b/a.py\n+1\n")
        self.assertEqual(Path(prs[1]["patch"]).read_text(), "diff --git a/b.py b/b.py\n+2\n")

    def test_range_since_comments_issue_populates_review_comments(self):
        import subprocess
        repo_dir = Path(tempfile.mkdtemp())
        out_dir = Path(tempfile.mkdtemp())
        old_cwd = Path.cwd()
        try:
            subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
            (repo_dir / "a.py").write_text("x = 1\n")
            subprocess.run(["git", "add", "a.py"], cwd=repo_dir, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)
            s0 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, capture_output=True, text=True, check=True).stdout.strip()
            (repo_dir / "a.py").write_text("x = 2\n")
            subprocess.run(["git", "commit", "-qam", "one"], cwd=repo_dir, check=True)
            s1 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, capture_output=True, text=True, check=True).stdout.strip()
            (repo_dir / "a.py").write_text("x = 3\n")
            subprocess.run(["git", "commit", "-qam", "two"], cwd=repo_dir, check=True)
            s2 = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo_dir, capture_output=True, text=True, check=True).stdout.strip()

            def gh(path, accept=None, paginate=False, optional=False):
                if path.endswith("/issues/50/comments?per_page=100"):
                    return [{"user": {"login": "arch"}, "body": "Declined finding #1: intended."}]
                return []

            os.chdir(repo_dir)
            with mock.patch.object(prep, "_gh", side_effect=gh), \
                    mock.patch.object(prep, "_map", return_value=(None, "skip")), \
                    mock.patch.object(prep.shutil, "which", return_value=None), \
                    mock.patch("builtins.print"):
                prep.main(["--range", f"{s0}..{s2}", "--since", s1, "--comments-issue", "50",
                           "--repo", "o/r", "--dir", str(out_dir)])
            self.assertIn("Declined finding #1: intended.", (out_dir / "review-comments.md").read_text())
        finally:
            os.chdir(old_cwd)

    def test_dupes_gate_and_dupes_check_in_prep(self):
        cfg = {"lanes": {"reuse": {"when": "dupes"}}, "tiers": {"light": ["correctness", "reuse?"]}}
        self.assertEqual([x["name"] for x in prep.resolve_lanes(
            cfg, "light", {"always": True, "dupes": False})], ["correctness"])
        self.assertEqual([x["name"] for x in prep.resolve_lanes(
            cfg, "light", {"always": True, "dupes": True})], ["correctness", "reuse"])

        out = Path(tempfile.mkdtemp())
        cand = {"new": {"name": "foo", "file": "src/b.py", "line": 10},
                "existing": {"name": "foo", "file": "src/a.py", "line": 5},
                "reason": "exact-name", "score": 1.0, "cross_new": False}
        with mock.patch.object(prep.shutil, "which", return_value="/usr/bin/wf"), \
                mock.patch.object(prep.subprocess, "run", side_effect=[
                    mock.Mock(returncode=0, stdout="abc1234\n", stderr=""),
                    mock.Mock(returncode=0, stdout=json.dumps(cand) + "\n", stderr=""),
                ]):
            res, skipped = prep._dupes("base000", "abc1234", ["src/b.py"])
        self.assertIsNone(skipped)
        self.assertEqual(res, {"count": 1, "candidates": [cand]})
