"""wf review [<pr>...] [--sprint LABEL [--open]] [--range BASE..HEAD] [--base SHA] [--post-to REF]
              [--post-mode consolidated|per-pr] [--no-post] [--budget USD] [--model M] [--level L]
              [--lean] [--engine E] [--lane-model M] [--tier T] [--since SHA|last] [--force].

The review gate as one command: the built-in `/code-review` run by a fresh
`claude -p` session, in a detached worktree at the PR's head commit, so it
sees exactly the PR and none of the author's context or anything written
after it. Spend is capped, wf posts the findings as one PR comment, and
wf prints one line with what it cost. See docs/reviews/comparison.md for why
this recipe and not the code-review plugin.

wf posts the built-in's findings itself: the session is never asked to
(`/code-review --comment` posted in 3 of 69 headless runs: it did not see the
flag, had no inline-comment tool, or was denied the shell function it wrapped
`gh api` in), so it gets read-only tools and its findings are rendered and
posted by wf's own REST call. The wf-review recipe (`--lean`, `--since`) still
posts its own comment, and a headless run that is denied a tool still ends in
"success", so there wf looks for a comment newer than the run's start and
fails if none landed. Every run's result is kept under the repo's git dir
first, so a failed post is re-posted from the file, not re-run.

The review session loads no settings files (user, project or local) and no MCP
servers. wf enables only the wf-review plugin, which must be installed for
`--lean` and `--since`. User-level `env` and `apiKeyHelper` do not apply.

`--engine opencode` is the optional other engine: the wf-review recipe (wf's
own prep, then lanes and scoring) run by `opencode run`, so it can spend an
Anthropic Console key or any other provider opencode has, with a separate
model for the lanes. wf posts its review, since opencode has no budget cap
and no slash command to do it. It needs opencode 2.1 or later, run with
`--standalone`: the shared background service ignores the inline config, and
a private server ends with the run, so lanes must run in the foreground.

Two ways to spend less. `--tier` (or `[review] tiered = true`, which picks the
tier from the linked issue's size label) scales the review to the slice:
light for XS/S, standard for M, deep for L/XL. `--since <sha>|last` is a fix
round: only the commits after the last review are reviewed, and the earlier
findings are checked off. It always runs the wf-review recipe, because the
built-in /code-review cannot be pointed at a range of commits.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import ledger
from ..cache import prune
from ..config import ASSETS, ENGINES, LEVELS, review_prep
from ..gh import common_dir, repo_from_origin, run_git
from ..opencode import MARKER, export_session, house_rules, opencode_result, opencode_version, require_opencode, rules
from . import UsageError, WfError, base_branch, closing_refs, frontmatter_stripped

DEFAULTS = {"level": "high", "model": "opus", "budget_usd": 6, "engine": "claude",
            "opencode_model": "anthropic/claude-sonnet-5-5", "lane_model": None,
            "cadence": "pr", "batch_post": "consolidated", "spec_shard_above": 5}
# No settings file loads (user, project or local), so neither the owner's setup nor the PR author's
# .claude/settings.json (hooks, permissions, plugins) reaches the review. Only wf-review, which --lean and
# --since call, is enabled. No MCP server loads.
ISOLATION = ("--setting-sources", "", "--settings", json.dumps({"enabledPlugins": {"wf-review@agent-workflow": True}}),
             "--strict-mcp-config")
TIMEOUT = 45 * 60  # seconds one `claude -p` run may take
# opencode has no budget cap; these bound each agent's model turns instead.
ORCHESTRATOR_STEPS, LANE_STEPS = 40, 25
# The built-in's effort level per tier. The wf-review recipe's lanes per tier (and a fix round's) are resolved by
# review_prep.py, from [review.tiers] and [review.lanes], and read from its prep.json.
TIERS = {"light": {"level": "medium"}, "standard": {"level": None}, "deep": {"level": "xhigh"},
         "sprint": {"level": "xhigh", "budget_usd": 12}}
# What a review needs and nothing that writes to the checkout.
READ_TOOLS = (
    "Read", "Grep", "Glob", "Agent", "Task",
    "Bash(gh api:*)", "Bash(gh pr view:*)", "Bash(gh pr diff:*)",
    "Bash(gh issue view:*)", "Bash(git log:*)", "Bash(git blame:*)", "Bash(git show:*)", "Bash(git diff:*)",
    "Bash(ast-grep run:*)",
)
# Only a wf-review recipe run that posts its own comment gets these; the built-in's findings are posted by wf.
POST_TOOLS = ("Bash(gh pr comment:*)", "Bash(gh pr review:*)")
ALLOWED_TOOLS = READ_TOOLS + POST_TOOLS
# Deny beats allow, and `*` matches anywhere: the git commands above stay read-only (`--output=<file>` writes
# a file; git accepts no abbreviation of it), and ast-grep cannot rewrite files.
DENIED_TOOLS = ("Bash(git * --output*)", "Bash(ast-grep * -U*)", "Bash(ast-grep * --update-all*)",
                "Bash(ast-grep * -i*)", "Bash(ast-grep * --interactive*)",
                # --web/-w opens a browser on the reviewer's machine
                "Bash(gh pr view *--web*)", "Bash(gh pr view *-w*)",
                "Bash(gh issue view *--web*)", "Bash(gh issue view *-w*)")
# What the session is told, so it does not spend turns on commands the allow-list denies: in the saved runs nearly
# every denial was `ls`/`cat`/`sed`/`grep` or commands joined with `;`, `&&` or a pipe.
TOOL_RULES = ("Apart from a command the slash command itself names, Bash runs only `gh api`, `gh pr view`, "
              "`gh pr diff`, `gh issue view`, `git log`, `git blame`, `git show`, `git diff` and `ast-grep run`, one "
              "command per call: a call that joins commands with `;`, `&&` or `|`, redirects output or starts with "
              "`cd` is denied, and so are `ls`, `cat`, `sed`, `head`, `grep` and `find`. Read files (the checkout's "
              "and any prep file, by absolute path) with Read, search with Grep and list with Glob.")
BUILTIN_HEADING = "### Code review"  # review_prep's review_comments finds the comment by these words
_JSON_BLOCK = re.compile(r"```json\s*\n(.*?)\n```", re.S)


class Runner:
    """The two things this command drives outside GitHub's API: git and `claude`."""

    def git(self, *args, cwd=None):
        return run_git(*args, cwd=cwd)

    def claude(self, argv, cwd, env=None):
        merged = {**os.environ, **env} if env else None
        try:
            proc = subprocess.run(["claude", *argv], capture_output=True, text=True, cwd=cwd, env=merged, timeout=TIMEOUT)
        except FileNotFoundError:
            raise WfError("claude is not installed or not on PATH") from None
        except subprocess.TimeoutExpired:
            raise WfError(f"claude did not finish within {TIMEOUT // 60} minutes") from None
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError:
            raise WfError(f"claude returned no JSON result: {(proc.stderr or proc.stdout).strip()[:300]}") from None

    def prep(self, argv, cwd):
        proc = subprocess.run([sys.executable, str(ASSETS / "review_prep.py"), *argv],
                              capture_output=True, text=True, cwd=cwd)
        if proc.returncode != 0:
            raise WfError(f"review prep failed: {(proc.stderr or proc.stdout).strip()[:300]}")
        lines = proc.stdout.strip().splitlines()
        if not lines:
            raise WfError("review prep printed no prep.json path")
        return lines[-1]

    def opencode(self, argv, cwd, env):
        """The run's JSON events, one per line of `opencode run --format json`."""
        try:
            proc, stdout = self._opencode(argv, cwd=cwd, env={**os.environ, **env})
        except FileNotFoundError:
            raise WfError("opencode is not installed or not on PATH") from None
        events = []
        for line in stdout.splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        if proc.returncode != 0 and not events:
            raise WfError(f"opencode exited {proc.returncode}: {(proc.stderr or stdout).strip()[:300]}")
        return events

    def opencode_export(self, session):
        return export_session(session)

    def opencode_version(self):
        return opencode_version()

    @staticmethod
    def _opencode(argv, cwd=None, env=None):
        """opencode cuts piped stdout off at 64 KB when it exits, so stdout goes to a file."""
        with tempfile.TemporaryFile("w+") as out:
            proc = subprocess.run(["opencode", *argv], stdout=out, stderr=subprocess.PIPE, text=True,
                                  cwd=cwd, env=env, stdin=subprocess.DEVNULL)
            out.seek(0)
            return proc, out.read()

    def tempdir(self):
        return tempfile.mkdtemp(prefix="wf-review-")

    def rmtree(self, path):
        shutil.rmtree(path, ignore_errors=True)


RUNNER = Runner()


def add_parser(sub, parents):
    p = sub.add_parser("review", parents=parents, help="run the review gate on a PR or sprint from a fresh session")
    p.add_argument("pr", nargs="*", type=int, help="PR number(s) to review")
    p.add_argument("--sprint", metavar="LABEL", help="review a whole sprint by label (e.g. sprint-5)")
    p.add_argument("--range", dest="commit_range", metavar="BASE..HEAD", help="review a local git commit range")
    p.add_argument("--base", metavar="SHA", help="override the base commit for --sprint")
    p.add_argument("--open", dest="open_prs", action="store_true",
                   help="with --sprint, review all open PRs linked to sprint issues")
    p.add_argument("--post-mode", choices=("consolidated", "per-pr"),
                   help="batch PR posting mode (default from [review].batch_post)")
    p.add_argument("--post-to", metavar="REF", help="issue or PR to post a sprint/range review to (default: sprint record)")
    p.add_argument("--no-post", action="store_true", help="print the findings instead of posting them")
    p.add_argument("--budget", type=float, help="API-equivalent dollars the run may spend")
    p.add_argument("--model")
    p.add_argument("--level", choices=LEVELS)
    p.add_argument("--lean", action="store_true", help="also run /wf-review:review (the plugin must be installed)")
    p.add_argument("--engine", choices=ENGINES, help="claude (default) or opencode: the wf-review recipe under opencode")
    p.add_argument("--lane-model", help="opencode engine: provider/model for the lanes (default: the orchestrator's)")
    p.add_argument("--tier", choices=tuple(TIERS), help="review depth; default from the issue's size when tiered")
    p.add_argument("--since", metavar="SHA|last", help="fix round: review only the commits after SHA (last: the last review)")
    p.add_argument("--force", action="store_true",
                   help="override already-reviewed, draft/closed, tier-skip and doc-only stops")


def linked_issues(body):
    seen, out = set(), []
    for repo, n in closing_refs(body):
        if repo is None and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def linked_issue(body):
    nums = linked_issues(body)
    return nums[0] if nums else None


def claude_md_paths(tree, changed):
    """Root CLAUDE.md plus any in a directory above a changed file, as the checkout has them."""
    root = Path(tree)
    wanted = {"CLAUDE.md"}
    for f in changed:
        parts = f.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            wanted.add("/".join(parts[:i]) + "/CLAUDE.md")
    return sorted(p for p in wanted if (root / p).is_file())


def system_prompt(repo, pr, issue, claude_md, *, issues=None, wf_posts=False):
    subject = f"pull request #{pr}" if isinstance(pr, int) else pr
    lines = [f"You are reviewing {subject} of {repo} from a fresh session; you did not write it."]
    if issues and len(issues) > 1:
        refs = ", ".join(f"#{n}" for n in issues)
        lines.append(f"Its specifications are issues {refs}: read each with `gh api repos/{repo}/issues/<n>` "
                     "(or `issues/*.md` in `prep.json` when present) and report where the change contradicts or "
                     "misses what they require.")
    elif issue:
        lines.append(f"Its specification is issue #{issue}: read it with `gh api repos/{repo}/issues/{issue}` "
                     "and report where the change contradicts or misses what it requires.")
    if claude_md:
        lines.append("House rules are in: " + ", ".join(claude_md) + ". A rule broken is a finding; quote the rule.")
    else:
        lines.append("No CLAUDE.md applies to the changed files: do not look for one, here or in the home directory.")
    lines.append(TOOL_RULES)
    if wf_posts:
        lines.append("Do not post to the pull request: end with your findings, and wf posts them as one comment.")
    lines.append("A rare but severe failure is still severe: never drop a finding because it is unlikely.")
    lines.append("Also report new code that duplicates something the codebase already has (a helper, type, constant "
                 "or block it should have reused), naming the existing symbol and its path; find symbols with "
                 "`ast-grep run -p <pattern>` when it is installed.")
    return " ".join(lines)


def settings(cfg, args):
    s = dict(DEFAULTS)
    s.update(cfg.review)
    if args.level:
        s["level"] = args.level
    if args.model:
        s["model"] = args.model
    if args.budget is not None:
        if args.budget <= 0:
            raise UsageError("--budget must be a positive number of dollars")
        s["budget_usd"] = args.budget
    if args.engine:
        s["engine"] = args.engine
    s["api"] = cfg.api
    if s["engine"] == "opencode":
        if args.lean or args.level or args.budget is not None:
            raise UsageError("--lean, --level and --budget apply to the claude engine; opencode runs the wf-review recipe")
        if args.model:
            s["opencode_model"] = args.model
        if args.lane_model:
            s["lane_model"] = args.lane_model
        for key in ("opencode_model", "lane_model"):
            if s[key] and "/" not in s[key]:
                raise UsageError(f"opencode models are provider/model (see `opencode models`), not '{s[key]}'")
    elif args.lane_model:
        raise UsageError("--lane-model applies to the opencode engine")
    if not args.pr and not args.sprint and not args.commit_range:
        raise UsageError("pass a PR number, --sprint LABEL, or --range BASE..HEAD")
    if args.open_prs and not args.sprint:
        raise UsageError("--open requires --sprint LABEL")
    if args.open_prs and args.pr:
        raise UsageError("cannot combine explicit PR numbers with --open")
    if args.open_prs and args.commit_range:
        raise UsageError("cannot combine --open with --range")
    if args.pr and args.commit_range:
        raise UsageError("cannot combine a PR number with --range")
    if (args.sprint or args.commit_range or len(args.pr) > 1) and args.lean:
        raise UsageError("sprint, range, and batch reviews run the wf-review recipe already; --lean does not apply")
    if args.since and args.lean:
        raise UsageError("--since runs the wf-review recipe already; --lean does not apply")
    if args.post_mode:
        s["batch_post"] = args.post_mode
    return s


def _is_doc_path(path):
    """True for documentation/prose files (Markdown, text, reStructuredText, LICENSE, or under docs/)."""
    lower = path.lower()
    name = lower.rsplit("/", 1)[-1]
    return (lower.endswith((".md", ".txt", ".rst"))
            or lower.startswith("docs/")
            or name == "license"
            or name.startswith("license."))


def apply_tier_overrides(s, cfg, args, tier, since):
    """Apply `[review.tier.<tier|fix>]` overrides without clobbering explicit CLI flags."""
    key = "fix" if since else tier
    if not key:
        return s
    over = ((cfg.review.get("tier") or {}).get(key))
    if not over:
        return s
    out = dict(s)
    if "engine" in over and not args.engine:
        out["engine"] = over["engine"]
    if "model" in over and not args.model:
        out["model"] = over["model"]
    if "level" in over and not args.level:
        out["level"] = over["level"]
    if "budget_usd" in over and args.budget is None:
        out["budget_usd"] = over["budget_usd"]
    if "opencode_model" in over and not args.model:
        out["opencode_model"] = over["opencode_model"]
    if "lane_model" in over and not args.lane_model:
        out["lane_model"] = over["lane_model"]
    if over.get("skip") and not (args.force or args.level or args.engine or args.model or args.lean):
        out["skip"] = True
    if out["engine"] == "opencode":
        if args.lean or args.level or args.budget is not None:
            raise UsageError("--lean, --level and --budget apply to the claude engine; opencode runs the wf-review recipe")
        if args.model:
            out["opencode_model"] = args.model
        if args.lane_model:
            out["lane_model"] = args.lane_model
        for k in ("opencode_model", "lane_model"):
            if out[k] and "/" not in out[k]:
                raise UsageError(f"opencode models are provider/model (see `opencode models`), not '{out[k]}'")
    return out


def choose_tier(s, args, gh, repo, issue, pr, size_prefix):
    """(tier, why) from --tier, else from the linked issue's size label or the diff size when tiered (review_prep's
    tier_by_size, the rule a standalone prep applies); else (None, None)."""
    if args.tier:
        return args.tier, "--tier"
    if not s.get("tiered"):
        return None, None
    labels = []
    if issue:
        try:
            labels = [x.get("name", "") for x in gh.get(f"/repos/{repo}/issues/{issue}").get("labels") or []]
        except WfError:
            pass
    lines = (pr.get("additions") or 0) + (pr.get("deletions") or 0)
    tier, size = review_prep().tier_by_size(labels, size_prefix, lines)
    return tier, f"#{issue} is {size}" if size else f"{lines} changed lines"


def _state_prefix(key):
    return f"pr-{key}" if isinstance(key, int) else key


def _state_label(key):
    return f"#{key}" if isinstance(key, int) else key


def _state_path(keep, key):
    return keep / f"{_state_prefix(key)}-last.json"


def resolve_since(args, keep, key):
    """(sha, previous review file or None) for a fix round, or (None, None)."""
    if not args.since:
        return None, None
    state = {}
    try:
        state = json.loads(_state_path(keep, key).read_text())
    except (OSError, json.JSONDecodeError):
        pass
    if args.since == "last":
        if not state.get("head"):
            raise WfError(f"no earlier review of {_state_label(key)} is recorded in {keep}; pass --since <sha>")
        return state["head"], state.get("review")
    return args.since, state.get("review") if state.get("head", "").startswith(args.since) else None


def _record(keep, key, head, kept, variant):
    """What --since last reads: the head this review saw and where its text is kept."""
    keep.mkdir(parents=True, exist_ok=True)
    _state_path(keep, key).write_text(json.dumps({"head": head, "review": str(kept), "variant": variant}) + "\n")


def usage_tokens(result):
    """(tokens, cache_read) of a run, as the ledger counts them: tokens is input + output + cache creation; cache
    reads, the context re-read each turn, are apart."""
    usage = list((result.get("modelUsage") or {}).values())
    return (sum(m.get(k, 0) for m in usage for k in ("inputTokens", "outputTokens", "cacheCreationInputTokens")),
            sum(m.get("cacheReadInputTokens", 0) for m in usage))


def _usage(result):
    tokens, cache_read = usage_tokens(result)
    return {"cost_usd": round(float(result.get("total_cost_usd") or 0), 2), "tokens": tokens,
            "cache_read": cache_read, "turns": result.get("num_turns", 0)}


def _spent(u):
    """The printed cost of a run, `$C (Nk, +Mk cache)`: the same tokens its ledger line records."""
    return f"${u['cost_usd']:.2f} ({u['tokens'] // 1000}k, +{u['cache_read'] // 1000}k cache)"


def _check(result, what):
    reason = str(result.get("terminal_reason") or "")
    subtype = result.get("subtype", "success")
    if result.get("is_error") or "budget" in reason or subtype != "success":
        raise WfError(f"{what} failed ({reason or (subtype if subtype != 'success' else 'error')}): {str(result.get('result') or '')[:300]}")


REVIEW_DAYS = 30  # kept review files untouched this long are removed, but not the PR under review's


def _keep(keep, key, variant, result, branch=None):
    """Writes the run's result (JSON for diagnosis, Markdown for re-posting) and appends its spend to the ledger
    of the branch, which `wf merged` / `wf spend` sums; returns the Markdown path. A run that failed still spent,
    so it counts."""
    keep.mkdir(parents=True, exist_ok=True)
    if branch:
        tokens, cache_read = usage_tokens(result)
        target_field = {"pr": key} if isinstance(key, int) else {"target": key}
        ledger.append(keep.parent, branch, {
            "kind": "review", **target_field, "variant": variant, "tokens": tokens, "cache_read": cache_read,
            "cost_usd": round(float(result.get("total_cost_usd") or 0), 4), "turns": result.get("num_turns", 0)})
    prefix = _state_prefix(key)
    stem = keep / f"{prefix}-{variant}"
    stem.with_suffix(".json").write_text(json.dumps(result, indent=2) + "\n")
    md = stem.with_suffix(".md")
    md.write_text(str(result.get("result") or "") + "\n")
    prune(keep, older_than_days=REVIEW_DAYS, spare=[p.name for p in keep.glob(f"{prefix}-*")])
    return md


def _permissions(launches, tree, api):
    """Read anything in the checkout, a few read-only git and REST commands, and launch the subagents named in
    `launches`; nothing else. A rule set to `ask` auto-rejects in a headless run and ends it, so everything is
    allow or deny. The last matching rule wins, so each exception follows the rule it narrows."""
    graphql = api == "graphql"  # adds the read-only gh pr/issue views; raw gh api graphql stays denied in both modes
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return [
        *rules("*", ("*", "deny")),
        *rules("read", ("*", "allow")), *rules("grep", ("*", "allow")), *rules("glob", ("*", "allow")),
        *rules("shell", ("*", "deny"), ("gh api *", "allow"),
               *((("gh pr view *", "allow"), ("gh pr diff *", "allow"), ("gh issue view *", "allow")) if graphql else ()),
               ("git log *", "allow"), ("git blame *", "allow"),
               ("git show *", "allow"), ("git diff *", "allow"), ("ast-grep run *", "allow"),
               # gh api writes and raw GraphQL (a glob cannot tell a query from a mutation) are denied after the allow, in both modes
               ("gh api graphql*", "deny"), ("gh api *-X*", "deny"), ("gh api *--method*", "deny"),
               ("gh api * -f*", "deny"), ("gh api * -F*", "deny"), ("gh api *--field*", "deny"),
               ("gh api *--raw-field*", "deny"), ("gh api *--input*", "deny"),
               ("git *--output*", "deny"),  # diff options write a file
               ("ast-grep *-U*", "deny"), ("ast-grep *--update-all*", "deny"), ("ast-grep * -i*", "deny"),
               ("ast-grep *--interactive*", "deny"),
               ("gh pr view *--web*", "deny"), ("gh pr view *-w*", "deny"),
               ("gh issue view *--web*", "deny"), ("gh issue view *-w*", "deny")),
        *rules("subagent", ("*", "deny"), *((agent, "allow") for agent in launches)),
        # opencode's own spill files for long tool output
        *rules("external_directory", ("*", "deny"), (f"{tree}/*", "allow"),
               (f"{data}/opencode/tool-output/*", "allow"), (f"{tempfile.gettempdir()}/opencode/*", "allow")),
    ]


def lane_agents(s, lanes):
    """(lane agent → model or None, [(lane name, agent)]): `wf-review-lane` has the default lane model and runs
    every lane with no opencode_model of its own; each other distinct opencode_model gets `wf-review-lane-1`,
    `wf-review-lane-2`, … in the order the lanes first name it."""
    agents, by_model, assigned = {"wf-review-lane": s["lane_model"]}, {s["lane_model"]: "wf-review-lane"}, []
    for lane in lanes:
        model = lane.get("opencode_model") or s["lane_model"]
        if model not in by_model:
            by_model[model] = f"wf-review-lane-{len(agents)}"
            agents[by_model[model]] = model
        assigned.append((lane["name"], by_model[model]))
    return agents, assigned


def opencode_config(s, tree, lanes):
    """The orchestrator and one lane agent per distinct lane model (lane_agents), passed inline
    (OPENCODE_CONFIG_CONTENT) so nothing is written to the checkout."""
    models, _ = lane_agents(s, lanes)
    lane = {"description": "One lane of a wf-review; returns rated findings.",
            "mode": "subagent", "steps": LANE_STEPS, "permissions": _permissions((), tree=tree, api=s["api"]),
            "system": frontmatter_stripped((ASSETS / "review-lane.md").read_text())}
    return {"$schema": "https://opencode.ai/config.json",
            "instructions": house_rules(tree),
            "agents": {"wf-review": {"description": "Orchestrates a wf-review of one pull request.",
                                     "mode": "primary", "model": s["opencode_model"], "steps": ORCHESTRATOR_STEPS,
                                     "permissions": _permissions(tuple(models), tree=tree, api=s["api"]),
                                     "system": (ASSETS / "opencode-review.md").read_text()},
                       **{agent: {**lane, **({"model": model} if model else {})} for agent, model in models.items()}}}


def _resolve_sprint(gh, repo, cfg, label):
    """(story_issues, record_issue) for a sprint label."""
    rec_label = cfg.labels.get("record", "sprint-record")
    items = gh.get_all(f"/repos/{repo}/issues?labels={label}&state=all&per_page=100") or []
    stories, record = [], None
    for it in items:
        if "pull_request" in it:
            continue
        labels = {x.get("name", "") for x in it.get("labels") or []}
        if rec_label in labels:
            if record is None:
                record = it["number"]
        else:
            stories.append(it["number"])
    return stories, record


def _parse_post_to(cfg, repo, text):
    if text.isdigit():
        return repo, int(text)
    ref = cfg.parse_ref(text)
    return ref.repo, ref.number


def _apply_tier_budget(s, cfg, args, tier):
    tier_budget = (TIERS.get(tier) or {}).get("budget_usd")
    if (tier_budget is not None and args.budget is None
            and "budget_usd" not in ((cfg.review.get("tier") or {}).get(tier or "") or {})
            and "budget_usd" not in cfg.review):
        s["budget_usd"] = tier_budget


def _parse_commit_range(runner, spec):
    if "..." in spec:
        base_ref, head_ref = spec.split("...", 1)
        sep = "..."
    elif ".." in spec:
        base_ref, head_ref = spec.split("..", 1)
        sep = ".."
    else:
        raise UsageError("--range must be BASE..HEAD or BASE...HEAD")
    if not base_ref or not head_ref:
        raise UsageError("--range must be BASE..HEAD or BASE...HEAD")
    return runner.git("rev-parse", base_ref), runner.git("rev-parse", head_ref), sep


def _derive_sprint_range(gh, repo, runner, cfg, label, story_issues, base_override):
    base_br = base_branch(cfg, cfg.gate)
    try:
        head = runner.git("rev-parse", f"origin/{base_br}")
    except WfError:
        head = runner.git("rev-parse", "HEAD")
    if base_override:
        base = runner.git("rev-parse", base_override)
        return base, head
    story_set = set(story_issues)
    merged, found_issues = [], set()
    for page in range(1, 6):
        pulls = gh.get(f"/repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=100&page={page}") or []
        for pr in pulls:
            if not pr.get("merged_at"):
                continue
            hit = set(linked_issues(pr.get("body"))) & story_set
            if hit:
                merged.append(pr)
                found_issues |= hit
        if found_issues >= story_set or len(pulls) < 100:
            break
    if not merged:
        raise WfError(f"no merged PRs found for {label}; pass --base <sha> or --range <base>..<head>")
    merged.sort(key=lambda pr: pr["merged_at"])
    return merged[0]["base"]["sha"], head


def _post_comment(gh, target_repo, target_num, text, kept):
    try:
        gh.post(f"/repos/{target_repo}/issues/{target_num}/comments", {"body": text})
    except WfError as e:
        raise WfError(f"posting the review on #{target_num} failed ({e}). The review is in {kept}: "
                      f"post it with `gh issue comment {target_num} --body-file {kept}`") from None


def _discover_open_prs(gh, repo, label, story_issues, force=False):
    story_set = set(story_issues)
    pulls = gh.get_all(f"/repos/{repo}/pulls?state=open&per_page=100") or []
    found = [pr for pr in pulls
             if (set(linked_issues(pr.get("body"))) & story_set) and (force or not pr.get("draft"))]
    found.sort(key=lambda pr: pr["number"])
    if not found:
        raise WfError(f"no open PRs found for {label}")
    return found


def _record_batch(keep, key, combined_head, pr_heads, kept, variant):
    keep.mkdir(parents=True, exist_ok=True)
    _state_path(keep, key).write_text(json.dumps({
        "head": combined_head, "pr_heads": pr_heads, "review": str(kept), "variant": variant}) + "\n")


def _resolve_batch_since(args, keep, key):
    if not args.since:
        return None, None
    if args.since != "last":
        raise UsageError("batch PR review supports --since last (not a single SHA)")
    state = {}
    try:
        state = json.loads(_state_path(keep, key).read_text())
    except (OSError, json.JSONDecodeError):
        pass
    if not state.get("pr_heads"):
        raise WfError(f"no earlier batch review of {key} is recorded in {keep}")
    return state["pr_heads"], state.get("review")


def _merge_batch_worktree(runner, scratch, tree, base_sha, pr_entries, prev_heads=None):
    """Build a detached worktree at base_sha and merge each PR head in order; fail fast on any conflict."""
    for entry in pr_entries:
        diff_range = f"{base_sha}...{entry['head']}"
        entry["files"] = runner.git("diff", "--name-only", diff_range).splitlines()
        entry["patch_text"] = runner.git("diff", diff_range)

    runner.git("worktree", "add", "-q", "--detach", tree, base_sha)
    merged_prs = []

    def merge_one(n, sha, stage):
        try:
            runner.git("-c", "user.name=wf-review", "-c", "user.email=wf-review@local",
                       "merge", "--no-ff", "-m", f"wf-review {stage} PR #{n}", sha, cwd=tree)
        except WfError:
            try:
                conflicts = runner.git("diff", "--name-only", "--diff-filter=U", cwd=tree).splitlines()
            except WfError:
                conflicts = []
            try:
                runner.git("merge", "--abort", cwd=tree)
            except WfError:
                pass
            prior = ", ".join(f"#{p}" for p in merged_prs) if merged_prs else "base"
            files_str = ", ".join(conflicts) if conflicts else "unknown files"
            raise WfError(f"merge conflict integrating PR #{n} onto {prior}: {files_str}; "
                          "resolve conflicts before running batch review") from None
        merged_prs.append(n)

    since_sha = None
    if prev_heads:
        for entry in pr_entries:
            n = entry["number"]
            prev = prev_heads.get(str(n))
            if prev:
                merge_one(n, prev, "since-base")
        since_sha = runner.git("rev-parse", "HEAD", cwd=tree)
        for entry in pr_entries:
            n = entry["number"]
            if entry["head"] != prev_heads.get(str(n)):
                merge_one(n, entry["head"], "since-head")
    else:
        for entry in pr_entries:
            merge_one(entry["number"], entry["head"], "batch")

    combined_head = runner.git("rev-parse", "HEAD", cwd=tree)
    manifest_path = Path(scratch) / "prs-manifest.json"
    manifest = [{
        "number": e["number"],
        "title": e["title"],
        "head": e["head"],
        "base": base_sha,
        "issue": e["issues"][0] if e["issues"] else None,
        "issues": e["issues"],
        "files": e["files"],
        "patch_text": e["patch_text"],
    } for e in pr_entries]
    manifest_path.write_text(json.dumps(manifest, indent=2))
    pr_heads = {str(e["number"]): e["head"] for e in pr_entries}
    return combined_head, since_sha, manifest_path, pr_heads


_PR_TAG_RE = re.compile(r"\[PR\s*#?(\d+)\]\s*", re.I)
_BLOB_PATH_RE = re.compile(r"/blob/[0-9a-fA-F]+/([^#\s)]+)")
_SECTION_RE = re.compile(r"^\*\*(Previous findings|Report|Reuse|Noted)\*\*")


def _split_findings_by_pr(text, pr_nums, pr_files=None):
    """Split a consolidated batch review into per-PR markdown comments and an optional cross-PR comment."""
    pr_set = set(pr_nums)
    per_pr_sections = {n: {} for n in pr_nums}
    cross_sections = {}
    current_section = None
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(("<details", "</details>", "Lanes:")):
            current_section = None
            continue
        sec_m = _SECTION_RE.match(stripped)
        if sec_m:
            current_section = sec_m.group(1)
            continue
        if current_section is None:
            continue
        if not (stripped.startswith("- ") or re.match(r"^\d+\.\s+", stripped)):
            continue
        if stripped.lower() == "none":
            continue
        m = _PR_TAG_RE.search(line)
        if m and int(m.group(1)) in pr_set:
            pr_n = int(m.group(1))
            cleaned = _PR_TAG_RE.sub("", line, count=1)
            per_pr_sections[pr_n].setdefault(current_section, []).append(cleaned)
        elif pr_files and "[cross-pr]" not in line.lower():
            paths = _BLOB_PATH_RE.findall(line)
            matches = [p for p in pr_nums if any(path in pr_files.get(p, ()) for path in paths)]
            if len(matches) == 1:
                per_pr_sections[matches[0]].setdefault(current_section, []).append(line)
            else:
                cross_sections.setdefault(current_section, []).append(line)
        else:
            cross_sections.setdefault(current_section, []).append(line)

    def render(header, sections, empty_msg):
        lines = ["<!-- wf-review -->", header, ""]
        if not sections:
            lines.append(empty_msg)
            return "\n".join(lines) + "\n"
        for sec in ("Previous findings", "Report", "Reuse", "Noted"):
            items = sections.get(sec)
            if items:
                lines.append(f"**{sec}** ({len(items)})")
                lines.extend(items)
                lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    per_pr = {
        n: render(f"### Review (wf-review — PR #{n} from batch)", per_pr_sections[n],
                  f"No findings for PR #{n} in batch review.")
        for n in pr_nums
    }
    cross_pr = (render("### Review (wf-review — cross-PR findings)", cross_sections, "")
                if cross_sections else None)
    return per_pr, cross_pr


def _deliver_review(gh, repo, body, kept, post, target, post_mode="consolidated", batch_prs=None, pr_files=None):
    """Post review to target(s) and return (did_post, extra_cross_pr_text_or_None)."""
    if post_mode == "per-pr" and batch_prs:
        if not post:
            return False, None
        per_pr, cross_pr = _split_findings_by_pr(body, batch_prs, pr_files=pr_files)
        for p_num in batch_prs:
            _post_comment(gh, repo, p_num, per_pr[p_num], kept)
        if cross_pr and target:
            _post_comment(gh, target[0], target[1], cross_pr, kept)
            return True, None
        return True, cross_pr
    if post and target:
        _post_comment(gh, target[0], target[1], body, kept)
        return True, None
    return False, None


def _run_opencode(s, runner, gh, repo, n, tree, head, post, keep, config, tier=None, why=None, since=None,
                  previous=None, branch=None, host="github.com", *, commit_range=None, issues=None,
                  post_target=None, state_key=None, display=None, prs_manifest=None, pr_heads=None,
                  post_mode="consolidated", batch_prs=None, pr_files=None):
    # opencode resolves symlinks (macOS /var → /private/var); an unresolved path reads as outside the project
    tree = str(Path(tree).resolve())
    key = state_key if state_key is not None else n
    label = display or f"#{n}"
    target = post_target if post_target is not None else ((repo, n) if n is not None else None)
    if commit_range:
        argv = ["--range", commit_range, "--repo", repo, "--dir", str(Path(tree) / ".wf-review"), "--force"]
    else:
        argv = [str(n), "--repo", repo, "--dir", str(Path(tree) / ".wf-review"), "--force"]
    if issues:
        argv += ["--issues", ",".join(map(str, issues))]
    if prs_manifest:
        argv += ["--prs", str(prs_manifest)]
    if since:
        argv += ["--since", since] + (["--previous", previous] if previous and Path(previous).is_file() else [])
        if commit_range and target and target[0] == repo:
            argv += ["--comments-issue", str(target[1])]
    elif tier:
        argv += ["--tier", tier]
    argv += ["--config", config, "--api", s["api"]]
    prep = runner.prep(argv, cwd=tree)
    try:
        lanes = json.loads(Path(prep).read_text())["lanes"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        raise WfError(f"review prep wrote no lanes to {prep}") from None
    _, assigned = lane_agents(s, lanes)
    env = {"OPENCODE_CONFIG_CONTENT": json.dumps(opencode_config(s, tree, lanes)),
           # the repo's AGENTS.md, or its CLAUDE.md (see house_rules), loads; the user's Claude skills do not
           "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1",
           **({"GH_HOST": host} if host and host != "github.com" else {})}
    # --standalone: the shared background service would ignore OPENCODE_CONFIG_CONTENT
    subject = f"range {commit_range} of {repo}" if commit_range else f"pull request #{n} of {repo}"
    argv = ["run", "--standalone", "--format", "json", "--agent", "wf-review", "-m", s["opencode_model"],
            "--title", f"wf-review {repo} {label}",
            f"Review {subject}. The prep file is {prep}. "
            f"Lanes: {', '.join(f'{name} ({agent})' for name, agent in assigned)}."
            + (f" This is a fix round: the commits since {since[:12]}." if since else "")]
    start = time.monotonic()
    events = runner.opencode(argv, cwd=tree, env=env)
    result = opencode_result(events, s["opencode_model"], runner.opencode_export, time.monotonic() - start)
    result["events"] = events
    variant = "opencode-fix" if since else "opencode"
    kept = _keep(keep, key, variant, result, branch)
    _check(result, "opencode review")
    backgrounded = result["subagent_stats"]["background"]
    if backgrounded:
        raise WfError(f"opencode review launched {len(backgrounded)} lane(s) in the background, which end with the "
                      f"run, so its review is missing their findings; nothing was posted. Run it again. Its output "
                      f"is in {kept}")
    if MARKER not in str(result["result"]):
        raise WfError(f"opencode review ended without a review (no {MARKER} marker); its output is in {kept}")
    did_post, extra_cross = _deliver_review(gh, repo, result["result"], kept, post, target, post_mode, batch_prs,
                                            pr_files=pr_files)
    if pr_heads is not None:
        _record_batch(keep, key, head, pr_heads, kept, variant)
    else:
        _record(keep, key, head, kept, variant)
    u = _usage(result)
    lane_model = s["lane_model"] or s["opencode_model"]
    rec = {"variant": variant, "tier": tier, "since": since, "lanes": [x["name"] for x in lanes],
           "posted": did_post, "head": head, **u, "kept": str(kept)}
    if batch_prs:
        rec["post_mode"] = post_mode
    rec["pr" if isinstance(key, int) else "target"] = key
    yield (f"{label}: {'wf-review posted' if did_post else 'findings below'} ({_shape(tier, why, since)}"
           f"opencode {s['opencode_model']}, lanes {lane_model}), {_spent(u)}"
           + (f"; {len(result['subagent_stats']['unpriced'])} lane(s) unpriced" if result["subagent_stats"]["unpriced"] else ""),
           rec)
    if not did_post:
        yield result["result"], {"variant": variant, "text": result["result"],
                                 **({"pr": key} if isinstance(key, int) else {"target": key})}
    elif extra_cross:
        yield extra_cross.rstrip(), {"variant": variant, "text": extra_cross, "target": key, "cross_pr": True}


def _shape(tier, why, since):
    if since:
        return f"fix round since {since[:7]}; "
    return f"{tier}: {why}; " if tier else ""


def _now():
    """The start of a run, in the form GitHub's `since` and `submitted_at` use (UTC, ISO 8601, whole seconds). It is
    rounded up, so a comment posted in the same second just before the run starts (by the run that just ended)
    is not counted as this run's."""
    t = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=1)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _posted_since(gh, repo, n, started, *, marker=None):
    """Whether a conversation comment, inline comment or review landed on the PR at or after `started`: at most
    three single-page GETs, stopping at the first hit. When `marker` is set (a wf-review run beside the built-in,
    whose comment wf posts), only a conversation comment carrying it counts."""
    if marker is not None:
        comments = gh.get(f"/repos/{repo}/issues/{n}/comments?since={started}&per_page=100") or []
        return any(marker in (c.get("body") or "") for c in comments)
    for path in (f"issues/{n}/comments", f"pulls/{n}/comments"):
        if gh.get(f"/repos/{repo}/{path}?since={started}&per_page=1"):
            return True
    return any((r.get("submitted_at") or "") >= started
               for r in gh.get(f"/repos/{repo}/pulls/{n}/reviews?per_page=100") or [])


def _check_posted(gh, repo, n, started, result, what, kept, *, marker=None):
    if _posted_since(gh, repo, n, started, marker=marker):
        return
    denied = sorted({str((d.get("tool_input") or {}).get("command") or d.get("tool_name") or "?")[:80]
                     for d in result.get("permission_denials") or []})
    raise WfError(f"{what} reported success but posted nothing on #{n}"
                  + (f"; denied: {', '.join(denied)}" if denied else "")
                  + f". The review is in {kept}: post it with `gh pr comment {n} --body-file {kept}`")


def builtin_comment(text, repo, head, level, host="github.com"):
    """The built-in's result as the one comment wf posts: its prose, then its findings (the last ```json block, a
    list of {file, line, summary, failure_scenario}) as a numbered list linked to the head commit. A result with no
    such block is posted as it is."""
    text = str(text or "").strip()
    if not text:
        raise WfError("review ended with no findings text")
    prose, findings = text, None
    for m in reversed(list(_JSON_BLOCK.finditer(text))):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(data, list) and all(isinstance(x, dict) and x.get("summary") for x in data):
            prose, findings = (text[:m.start()] + text[m.end():]).strip(), data
            break
    lines = [f"{BUILTIN_HEADING} (wf review, /code-review {level})", ""]
    if prose:
        lines += [prose, ""]
    if findings is not None:
        lines += [f"**Findings** ({len(findings)})"]
        for i, f in enumerate(findings, 1):
            where = str(f.get("file") or "")
            line = f.get("line")
            if where:
                anchor = f"#L{line}" if isinstance(line, int) and line > 0 else ""
                label = f"{where}:{line}" if anchor else where
                where = f"[`{label}`](https://{host}/{repo}/blob/{head}/{where}{anchor}) — "
            lines.append(f"{i}. {where}{str(f['summary']).strip()}")
            if f.get("failure_scenario"):
                lines.append(f"   {str(f['failure_scenario']).strip()}")
        if not findings:
            lines.append("none")
        lines.append("")
    lines.append(f"Reviewed at {head[:12]} from a fresh session.")
    return "\n".join(lines) + "\n"


def _deliver_builtin(gh, repo, n, result, kept, head, level, post, host):
    """Renders the built-in's result into `kept` and, when posting, posts it on the PR: wf's own call, so a failure
    is an error naming the file to re-post, never a silent success."""
    try:
        body = builtin_comment(result.get("result"), repo, head, level, host)
    except WfError as e:
        raise WfError(f"{e}; nothing was posted on #{n}. Its output is in {kept.with_suffix('.json')}") from None
    kept.write_text(body)
    if post:
        _post_comment(gh, repo, n, body, kept)
    return body


def _run_fix_round(s, runner, gh, repo, n, tree, head, post, keep, since, previous, common, config, branch=None,
                   force=False, claude_kw=None):
    """The Claude engine's fix round: the wf-review plugin with --since (the built-in takes no commit range)."""
    out = ".wf-review-fix.md"
    slash = (f"/wf-review:review {n} --since {since}"
             + (f" --previous {previous}" if previous and Path(previous).is_file() else "")
             + ("" if post else f" --no-post --out {out}") + f" --config {shlex.quote(config)} --api {s['api']}"
             + (" --force" if force else ""))
    started = _now()
    result = runner.claude(["-p", slash, *common, "Write"], cwd=tree, **(claude_kw or {}))
    kept = _keep(keep, n, "lean-fix", result, branch)
    _check(result, "fix-round review")
    if post:
        _check_posted(gh, repo, n, started, result, "fix-round review", kept)
    text = Path(tree) / out
    if not post and text.is_file():
        kept.write_text(text.read_text())
    _record(keep, n, head, kept, "lean-fix")
    u = _usage(result)
    yield (f"#{n}: fix-round review {'posted' if post else 'below'} (since {since[:7]}), "
           f"{_spent(u)}",
           {"pr": n, "variant": "lean-fix", "since": since, "posted": post, "head": head, **u, "kept": str(kept)})
    if not post:
        yield kept.read_text().rstrip(), {"pr": n, "variant": "lean-fix", "text": kept.read_text()}


def _run_wf_review_claude(s, runner, gh, repo, target_key, display, tree, head, post, post_target, keep, config,
                          tier, why, since, previous, common, *, commit_range=None, issues=None, pr_num=None,
                          branch=None, force=False, claude_kw=None, prs_manifest=None, pr_heads=None,
                          post_mode="consolidated", batch_prs=None, pr_files=None):
    """Run /wf-review:review via `claude -p` for sprint/range/batch reviews and multi-issue PRs."""
    out = ".wf-review-out.md"
    target_arg = f"--range {commit_range}" if commit_range else str(pr_num)
    slash = (f"/wf-review:review {target_arg}"
             + (f" --issues {','.join(map(str, issues))}" if issues else "")
             + (f" --prs {shlex.quote(str(prs_manifest))}" if prs_manifest else "")
             + (f" --since {since}" if since else "")
             + (f" --previous {previous}" if since and previous and Path(previous).is_file() else "")
             + (f" --comments-issue {post_target[1]}" if since and commit_range and post_target and post_target[0] == repo else "")
             + f" --no-post --out {out} --config {shlex.quote(config)}"
             + (f" --tier {tier}" if tier and not since else "")
             + f" --api {s['api']}"
             + (" --force" if force or commit_range else ""))
    result = runner.claude(["-p", slash, *common, "Write"], cwd=tree, **(claude_kw or {}))
    variant = "lean-fix" if since else "lean"
    kept = _keep(keep, target_key, variant, result, branch)
    _check(result, "wf-review")
    text_file = Path(tree) / out
    body = text_file.read_text() if text_file.is_file() else str(result.get("result") or "")
    if text_file.is_file():
        kept.write_text(body)
    if MARKER not in body:
        raise WfError(f"wf-review ended without a review (no {MARKER} marker); its output is in {kept}")
    did_post, extra_cross = _deliver_review(gh, repo, body, kept, post, post_target, post_mode, batch_prs,
                                            pr_files=pr_files)
    if pr_heads is not None:
        _record_batch(keep, target_key, head, pr_heads, kept, variant)
    else:
        _record(keep, target_key, head, kept, variant)
    u = _usage(result)
    rec = {"variant": variant, "tier": tier, "since": since, "posted": did_post, "head": head, **u, "kept": str(kept)}
    if batch_prs:
        rec["post_mode"] = post_mode
    rec["pr" if isinstance(target_key, int) else "target"] = target_key
    shape = f" ({_shape(tier, why, since).rstrip('; ')})" if (tier or since) else ""
    yield f"{display}: wf-review {'posted' if did_post else 'below'}{shape}, {_spent(u)}", rec
    if not did_post:
        yield body.rstrip(), {"variant": variant, "text": body,
                              **({"pr": target_key} if isinstance(target_key, int) else {"target": target_key})}
    elif extra_cross:
        yield extra_cross.rstrip(), {"variant": variant, "text": extra_cross, "target": target_key, "cross_pr": True}


def run(args, cfg, board):
    s = settings(cfg, args)
    runner = RUNNER
    opencode_checked = s["engine"] == "opencode"
    if opencode_checked:
        require_opencode(runner.opencode_version())
    host = getattr(cfg, "host", "github.com")
    repo = repo_from_origin(runner.git("remote", "get-url", "origin"), host=host)
    keep = Path(common_dir(git=runner.git)) / "wf-review"
    config = os.path.abspath(cfg.path)
    claude_kw = {"env": {"GH_HOST": host}} if host != "github.com" else {}

    # Mode 3: batch of open PRs (explicit list or --sprint --open)
    if len(args.pr) > 1 or args.open_prs:
        if args.open_prs:
            story_issues, record_issue = _resolve_sprint(board.gh, repo, cfg, args.sprint)
            prs = _discover_open_prs(board.gh, repo, args.sprint, story_issues, force=args.force)
        else:
            prs = [board.gh.get(f"/repos/{repo}/pulls/{n}") for n in args.pr]
            story_issues, record_issue = (_resolve_sprint(board.gh, repo, cfg, args.sprint)
                                          if args.sprint else ([], None))
        all_issues = list(dict.fromkeys([*(n for p in prs for n in linked_issues(p.get("body"))), *story_issues]))
        post_mode = s["batch_post"]
        post_target = (_parse_post_to(cfg, repo, args.post_to) if args.post_to
                       else ((repo, record_issue) if record_issue else None))
        post = (not args.no_post) and (post_mode == "per-pr" or post_target is not None)
        pr_nums = [p["number"] for p in prs]
        key = f"batch-{args.sprint}" if args.sprint else f"batch-{'-'.join(map(str, pr_nums))}"
        display = (f"{args.sprint} (PRs {', '.join(f'#{n}' for n in pr_nums)})"
                   if args.sprint else f"PRs {', '.join(f'#{n}' for n in pr_nums)}")
        prev_heads, previous = _resolve_batch_since(args, keep, key)
        if args.base:
            base_sha = runner.git("rev-parse", args.base)
        else:
            base_br = base_branch(cfg, cfg.gate)
            try:
                base_sha = runner.git("rev-parse", f"origin/{base_br}")
            except WfError:
                base_sha = runner.git("rev-parse", "HEAD")
        runner.git("fetch", "-q", "origin", *(f"+pull/{p['number']}/head:refs/wf-review/pr-{p['number']}" for p in prs))
        pr_entries = []
        for p in prs:
            pn = p["number"]
            p_head = runner.git("rev-parse", f"refs/wf-review/pr-{pn}")
            pr_entries.append({
                "number": pn,
                "title": p.get("title", ""),
                "head": p_head,
                "issues": linked_issues(p.get("body")),
            })
        cur_heads = {str(e["number"]): e["head"] for e in pr_entries}
        if prev_heads and cur_heads == prev_heads:
            yield (f"{display}: no new commits since last review; nothing to review",
                   {"target": key, "prs": pr_nums, "pr_heads": cur_heads})
            return
        tier = None if prev_heads else (args.tier or "sprint")
        why = args.sprint or f"{len(pr_nums)} PRs"
        s = apply_tier_overrides(s, cfg, args, tier, prev_heads)
        if s.get("skip"):
            label = f"{tier}: {why}" if tier else "fix round"
            yield f"{display}: skipped ({label})", {"target": key, "tier": tier, "skipped": "tier", "prs": pr_nums}
            return
        _apply_tier_budget(s, cfg, args, tier)
        if s["engine"] == "opencode" and not opencode_checked:
            require_opencode(runner.opencode_version())
        scratch = runner.tempdir()
        tree = str(Path(scratch) / key)
        worktree_added = False
        try:
            worktree_added = True
            combined_head, since_sha, manifest_path, pr_heads = _merge_batch_worktree(
                runner, scratch, tree, base_sha, pr_entries, prev_heads=prev_heads)
            pr_files = {e["number"]: set(e["files"]) for e in pr_entries}
            commit_range = f"{base_sha}..{combined_head}"
            ledger_branch = base_branch(cfg, cfg.gate)
            if s["engine"] == "opencode":
                yield from _run_opencode(
                    s, runner, board.gh, repo, None, tree, combined_head, post, keep, config, tier, why,
                    since_sha, previous, ledger_branch, host=host, commit_range=commit_range,
                    issues=all_issues or None, post_target=post_target, state_key=key, display=display,
                    prs_manifest=manifest_path, pr_heads=pr_heads, post_mode=post_mode, batch_prs=pr_nums,
                    pr_files=pr_files)
                return
            changed = runner.git("diff", "--name-only", commit_range, cwd=tree).splitlines()
            prompt = system_prompt(repo, display, None, claude_md_paths(tree, changed), issues=all_issues)
            common = ["--output-format", "json", "--no-session-persistence", "--model", s["model"],
                      "--max-budget-usd", str(s["budget_usd"]), "--append-system-prompt", prompt,
                      *ISOLATION, "--disallowedTools", *DENIED_TOOLS, "--allowedTools", *READ_TOOLS]
            yield from _run_wf_review_claude(
                s, runner, board.gh, repo, key, display, tree, combined_head, post, post_target, keep, config,
                tier, why, since_sha, previous, common, commit_range=commit_range, issues=all_issues or None,
                branch=ledger_branch, force=args.force, claude_kw=claude_kw, prs_manifest=manifest_path,
                pr_heads=pr_heads, post_mode=post_mode, batch_prs=pr_nums, pr_files=pr_files)
        finally:
            if worktree_added:
                try:
                    runner.git("worktree", "remove", "--force", tree)
                except WfError:
                    pass
            runner.rmtree(scratch)
        return

    # Mode 1: post-merge range or --sprint without a PR number
    if not args.pr:
        story_issues, record_issue = _resolve_sprint(board.gh, repo, cfg, args.sprint) if args.sprint else ([], None)
        post_target = (_parse_post_to(cfg, repo, args.post_to) if args.post_to
                       else ((repo, record_issue) if record_issue else None))
        post = (not args.no_post) and (post_target is not None)
        base, head, sep = (_parse_commit_range(runner, args.commit_range) if args.commit_range
                           else (*_derive_sprint_range(board.gh, repo, runner, cfg, args.sprint, story_issues, args.base), ".."))
        key = f"sprint-{args.sprint}" if args.sprint else f"range-{base[:7]}"
        display = args.sprint or f"{base[:7]}{sep}{head[:7]}"
        since, previous = resolve_since(args, keep, key)
        if since and head.startswith(since):
            yield f"{display}: no commits since {since[:7]}; nothing to review", {"target": display, "since": since, "head": head}
            return
        tier = None if since else (args.tier or "sprint")
        why = args.sprint or "range"
        s = apply_tier_overrides(s, cfg, args, tier, since)
        if s.get("skip"):
            label = f"{tier}: {why}" if tier else "fix round"
            yield f"{display}: skipped ({label})", {"target": key, "tier": tier, "skipped": "tier", "head": head}
            return
        _apply_tier_budget(s, cfg, args, tier)
        if s["engine"] == "opencode" and not opencode_checked:
            require_opencode(runner.opencode_version())
        scratch = runner.tempdir()
        tree = str(Path(scratch) / key)
        worktree_added = False
        try:
            runner.git("worktree", "add", "-q", "--detach", tree, head)
            worktree_added = True
            commit_range = f"{base}{sep}{head}"
            ledger_branch = base_branch(cfg, cfg.gate)
            if s["engine"] == "opencode":
                yield from _run_opencode(s, runner, board.gh, repo, None, tree, head, post, keep, config, tier, why,
                                         since, previous, ledger_branch, host=host, commit_range=commit_range,
                                         issues=story_issues or None, post_target=post_target, state_key=key,
                                         display=display)
                return
            changed = runner.git("diff", "--name-only", commit_range, cwd=tree).splitlines()
            prompt = system_prompt(repo, display, None, claude_md_paths(tree, changed), issues=story_issues)
            common = ["--output-format", "json", "--no-session-persistence", "--model", s["model"],
                      "--max-budget-usd", str(s["budget_usd"]), "--append-system-prompt", prompt,
                      *ISOLATION, "--disallowedTools", *DENIED_TOOLS, "--allowedTools", *READ_TOOLS]
            yield from _run_wf_review_claude(
                s, runner, board.gh, repo, key, display, tree, head, post, post_target, keep, config,
                tier, why, since, previous, common, commit_range=commit_range, issues=story_issues or None,
                branch=ledger_branch, force=args.force, claude_kw=claude_kw)
        finally:
            if worktree_added:
                try:
                    runner.git("worktree", "remove", "--force", tree)
                except WfError:
                    pass
            runner.rmtree(scratch)
        return

    n = args.pr[0]
    pr = board.gh.get(f"/repos/{repo}/pulls/{n}")
    pr_issues = linked_issues(pr.get("body"))
    issue = pr_issues[0] if pr_issues else None
    is_sprint_pr = len(pr_issues) > 1 or bool(args.sprint)
    branch = (pr.get("head") or {}).get("ref")  # the ledger the runs' spend goes to
    post = not args.no_post
    since, previous = resolve_since(args, keep, n)
    if is_sprint_pr:
        story_issues = _resolve_sprint(board.gh, repo, cfg, args.sprint)[0] if args.sprint else []
        all_issues = list(dict.fromkeys([*pr_issues, *story_issues]))
        tier, why = (None, None) if since else (args.tier or "sprint", args.sprint or f"{len(all_issues)} issues")
    else:
        all_issues = pr_issues
        tier, why = (None, None) if since else choose_tier(s, args, board.gh, repo, issue, pr, cfg.labels["size_prefix"])
    s = apply_tier_overrides(s, cfg, args, tier, since)
    if s.get("skip"):
        label = f"{tier}: {why}" if tier else ("fix round" if since else "configured skip")
        yield (f"#{n}: skipped ({label})",
               {"pr": n, "tier": tier, "skipped": "tier", "head": (pr.get("head") or {}).get("sha")})
        return
    if not is_sprint_pr and s.get("cadence") == "sprint" and not (args.force or args.tier or since):
        yield (f"#{n}: skipped (sprint review cadence)",
               {"pr": n, "skipped": "cadence", "head": (pr.get("head") or {}).get("sha")})
        return
    _apply_tier_budget(s, cfg, args, tier)
    if s["engine"] == "opencode" and not opencode_checked:
        require_opencode(runner.opencode_version())
    tier_level = ((cfg.review.get("tier") or {}).get(tier or "", {}).get("level"))
    level = args.level or tier_level or (TIERS[tier]["level"] if tier else None) or s["level"]

    scratch = runner.tempdir()
    tree = str(Path(scratch) / f"pr-{n}")
    worktree_added = False
    try:
        # A per-PR ref, not FETCH_HEAD: that file is shared by every process using the
        # checkout, so concurrent reviews of different PRs would read each other's head.
        ref = f"refs/wf-review/pr-{n}"
        runner.git("fetch", "-q", "origin", f"+pull/{n}/head:{ref}")
        head = runner.git("rev-parse", ref)
        if since and head.startswith(since):
            yield f"#{n}: no commits since {since[:7]}; nothing to review", {"pr": n, "since": since, "head": head}
            return
        changed = None
        check_doc_only = not is_sprint_pr and s.get("skip_doc_only") and not args.tier and not since and not args.force
        if check_doc_only:
            try:
                changed = runner.git("diff", "--name-only", f"{pr['base']['sha']}...{head}").splitlines()
            except WfError:
                changed = None
            if changed and all(_is_doc_path(f) for f in changed):
                yield f"#{n}: skipped (doc-only PR)", {"pr": n, "skipped": "doc_only", "head": head}
                return
        runner.git("worktree", "add", "-q", "--detach", tree, head)
        worktree_added = True
        if check_doc_only and changed is None:
            changed = runner.git("diff", "--name-only", f"{pr['base']['sha']}...{head}", cwd=tree).splitlines()
            if changed and all(_is_doc_path(f) for f in changed):
                yield f"#{n}: skipped (doc-only PR)", {"pr": n, "skipped": "doc_only", "head": head}
                return
        mode2_target = (_parse_post_to(cfg, repo, args.post_to) if args.post_to else (repo, n)) if is_sprint_pr else None
        if s["engine"] == "opencode":
            yield from _run_opencode(s, runner, board.gh, repo, n, tree, head, post, keep, config, tier, why, since,
                                     previous, branch, host=host, issues=all_issues if is_sprint_pr else None,
                                     post_target=mode2_target)
            return
        if changed is None:
            changed = runner.git("diff", "--name-only", f"{pr['base']['sha']}...{head}", cwd=tree).splitlines()
        use_wf_claude = is_sprint_pr and (bool(since) or bool(args.post_to))

        def session(allowed, wf_posts):
            prompt = system_prompt(repo, n, issue, claude_md_paths(tree, changed),
                                   issues=all_issues if is_sprint_pr else None, wf_posts=wf_posts)
            return ["--output-format", "json", "--no-session-persistence", "--model", s["model"],
                    "--max-budget-usd", str(s["budget_usd"]), "--append-system-prompt", prompt,
                    *ISOLATION, "--disallowedTools", *DENIED_TOOLS, "--allowedTools", *allowed]

        # The wf-review recipe posts its own comment unless wf does it (use_wf_claude, --no-post).
        common = session(ALLOWED_TOOLS if post and not use_wf_claude else READ_TOOLS, wf_posts=False)
        if use_wf_claude:
            yield from _run_wf_review_claude(
                s, runner, board.gh, repo, n, f"#{n}", tree, head, post, mode2_target, keep, config,
                tier, why, since, previous, common, pr_num=n, issues=all_issues or None, branch=branch,
                force=args.force, claude_kw=claude_kw)
            return
        if since:
            yield from _run_fix_round(s, runner, board.gh, repo, n, tree, head, post, keep, since, previous, common,
                                      config, branch, force=args.force, claude_kw=claude_kw)
            return
        # Never `--comment`: wf posts the findings (see the module docstring), so the session only reads.
        builtin_argv = ["-p", f"/code-review {n} {level}", *session(READ_TOOLS, wf_posts=True)]
        started = _now()
        if not args.lean:
            result = runner.claude(builtin_argv, cwd=tree, **claude_kw)
            kept = _keep(keep, n, "builtin", result, branch)
            _check(result, "review")
            body = _deliver_builtin(board.gh, repo, n, result, kept, head, level, post, host)
            _record(keep, n, head, kept, "builtin")
            u = _usage(result)
            verb = "review posted" if post else "findings below"
            shape = f" ({tier}: {why}; level {level})" if tier else ""
            yield (f"#{n}: {verb}{shape}, {_spent(u)}",
                   {"pr": n, "variant": "builtin", "tier": tier, "level": level, "posted": post, "head": head, **u,
                    "kept": str(kept)})
            if args.no_post:
                yield body.rstrip(), {"pr": n, "variant": "builtin", "text": body}
            return

        lean_slash = (f"/wf-review:review {n}"
                      + (f" --issues {','.join(map(str, all_issues))}" if is_sprint_pr and all_issues else "")
                      + (" --no-post --out .wf-review-lean.md" if args.no_post else "")
                      + f" --config {shlex.quote(config)}" + (f" --tier {tier}" if tier else "") + f" --api {s['api']}"
                      + (" --force" if args.force else ""))
        lean_argv = ["-p", lean_slash, *common, "Write"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_builtin = pool.submit(runner.claude, builtin_argv, cwd=tree, **claude_kw)
            f_lean = pool.submit(runner.claude, lean_argv, cwd=tree, **claude_kw)
            builtin_err = lean_err = None
            builtin_res = lean_res = None
            try:
                builtin_res = f_builtin.result()
            except WfError as e:
                builtin_err = e
            try:
                lean_res = f_lean.result()
            except WfError as e:
                lean_err = e

        kept = _keep(keep, n, "builtin", builtin_res, branch) if builtin_res is not None else None
        lean_kept = _keep(keep, n, "lean", lean_res, branch) if lean_res is not None else None
        if builtin_err is not None:
            raise builtin_err
        _check(builtin_res, "review")
        body = _deliver_builtin(board.gh, repo, n, builtin_res, kept, head, level, post, host)
        _record(keep, n, head, kept, "builtin")
        u = _usage(builtin_res)
        verb = "review posted" if post else "findings below"
        shape = f" ({tier}: {why}; level {level})" if tier else ""
        yield (f"#{n}: {verb}{shape}, {_spent(u)}",
               {"pr": n, "variant": "builtin", "tier": tier, "level": level, "posted": post, "head": head, **u,
                "kept": str(kept)})
        if args.no_post:
            yield body.rstrip(), {"pr": n, "variant": "builtin", "text": body}

        if lean_err is not None:
            raise lean_err
        _check(lean_res, "wf-review")
        if post:
            _check_posted(board.gh, repo, n, started, lean_res, "wf-review", lean_kept, marker=MARKER)
        u = _usage(lean_res)
        yield (f"#{n}: wf-review {'posted' if post else 'written'}, "
               f"{_spent(u)}",
               {"pr": n, "variant": "lean", "posted": post, "head": head, **u, "kept": str(lean_kept)})
        if args.no_post:
            out = Path(tree) / ".wf-review-lean.md"
            if out.is_file():
                yield out.read_text().rstrip(), {"pr": n, "variant": "lean", "text": out.read_text()}
    finally:
        if worktree_added:
            try:
                runner.git("worktree", "remove", "--force", tree)
            except WfError:
                pass
        runner.rmtree(scratch)
