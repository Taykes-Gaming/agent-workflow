#!/usr/bin/env python3
"""review_prep.py [<pr>] [--range BASE..HEAD] [--issues N,N] [--prs FILE] [--mode pr|range|batch]
                 [--repo owner/name] [--dir DIR] [--force] [--since SHA] [--previous FILE]
                 [--api rest|graphql] [--config PATH] [--tier light|standard|deep|sprint]

Everything a wf-review needs before any agent runs, gathered over `gh api`
REST (no GraphQL: its budget is shared). Writes DIR/prep.json and
DIR/diff.patch and prints the prep.json path. DIR defaults to
$TMPDIR/wf-review/<owner>-<name>-<pr>.

prep.json carries `stop`: a reason not to review (closed, draft, already
reviewed) or null. --force lifts any reason and --since lifts "already reviewed" (a fix round answers that review):
the rest is then gathered and `stop` is null, so a reader never has to know which flags lift it; the reason set aside
is in `stop_overridden`. The lanes read the diff and issue from DIR rather than each
fetching them. When `wf` is installed, DIR/map.md is `wf map` around the
changed files (prep.json `map`), so a lane starts from the definitions the
change touches instead of searching for them.

--since SHA makes it a fix-round prep: diff.patch holds only the commits after
SHA (read from the local checkout, which must be at the PR head), pr.patch
holds the whole PR, and --previous FILE (the review those commits answer) is
copied in as previous-review.md. A closed, merged or draft PR still stops a fix round unless --force is given.

prep.json carries `api`, "rest" or "graphql", which the review prompts read to know whether `gh pr view`,
`gh pr diff` and `gh issue view` are allowed: --api, else `api` in the config file (--config, else $WF_CONFIG,
else the first .workflow.toml up from the current directory), else "rest". Prep itself stays REST in both modes.

prep.json carries `tier` and `lanes`, the lanes the review runs, each {name, brief, model, opencode_model}:
the tier's list from [review.tiers] (else DEFAULT_TIERS), with a `name?` entry kept only when its lane's `when`
gate holds, and each built-in lane's keys overridden by [review.lanes.<name>]. The tier is `fix` with --since,
else --tier, else (with [review] tiered = true) the linked issue's size label or the diff's changed lines, else
`standard`: the rule `wf review` applies. A stopped prep carries neither.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

try:
    import tomllib
except ImportError:  # Python < 3.11: no config reader, so the default mode
    tomllib = None

MARKER = "<!-- wf-review -->"
HISTORY_FILES = 15  # touched files probed for prior history
_LINK = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b", re.I)
_OMIT = re.compile(r"(^|/)(fixtures|__snapshots__|testdata)/|(^|/)(package-lock\.json|Cargo\.lock|Package\.resolved|yarn\.lock|pnpm-lock\.yaml|uv\.lock)$")
_REPLACES = re.compile(r"\breplac(?:e|es|ed|ing)\b|\bport(?:ed|s)?\s+from\b|\bsupersed", re.I)

# Review depth. wf review loads this file for these and lane_config_errors, so the rules live here once.
SIZE_TIERS = {"XS": "light", "S": "light", "M": "standard", "L": "deep", "XL": "deep"}
DIFF_TIERS = ((150, "light"), (800, "standard"))  # changed lines → tier, for a PR with no sized issue
TIER_NAMES = ("light", "standard", "deep", "sprint", "fix")
DEFAULT_MAP_BUDGET = 1500
SPRINT_MAP_BUDGET = 3000
# The lanes each tier runs, in order; [review.tiers] replaces a tier's list. `name?` runs only when the lane's
# `when` gate holds, a bare `name` always.
DEFAULT_TIERS = {
    "light": ["correctness", "reuse"],
    "standard": ["correctness", "spec?", "reuse", "history?"],
    "deep": ["correctness", "spec?", "reuse", "history"],
    "sprint": ["correctness", "spec?", "reuse", "history?"],
    "fix": ["correctness"],
}
WHENS = ("always", "issue_or_claude_md", "history", "dupes")
LANE_MODELS = ("sonnet", "opus", "haiku", "fable")  # the Claude recipe's Agent models
LANE_KEYS = ("brief", "when", "model", "opencode_model")
BUILTIN_LANES = {
    "correctness": {"when": "always", "brief": "read `diff.patch` and the changed functions in full; find bugs the "
                    "change introduces (logic, error paths, state, ordering, resource handling)."},
    "spec": {"when": "issue_or_claude_md", "brief": "read `issue.md` and the CLAUDE.md files listed in prep; find "
             "places where the change contradicts the issue's design, numbers or constraints, misses requirements or "
             "`## Replaces` items (see `replaces_check`), or breaks an explicit CLAUDE.md rule (quote the rule)."},
    "history": {"when": "history", "brief": "read the history of the touched files (`git log -p` on them, the review "
                "comments on PRs that last touched them via `gh api`), plus any code the issue says this change "
                "replaces or ports. Find behaviour the old code or past reviews handled that this change regresses."},
    "reuse": {"when": "always", "brief": "for each function, type, constant, helper or non-trivial block the diff "
              "adds, find an existing equivalent or parallel/shadow implementation in the codebase (ast-grep when "
              "`tools.ast_grep` is true). Report duplication, not defects."},
}


def linked_issues(body):
    """All unique issue numbers matched by _LINK in order of appearance."""
    seen, out = set(), []
    for m in _LINK.finditer(body or ""):
        n = int(m.group(1))
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def linked_issue(body):
    nums = linked_issues(body)
    return nums[0] if nums else None


def claude_md_paths(tree_paths, changed_files):
    """The root CLAUDE.md and any CLAUDE.md in a directory above a changed file."""
    present = {p for p in tree_paths if p == "CLAUDE.md" or p.endswith("/CLAUDE.md")}
    wanted = {"CLAUDE.md"}
    for f in changed_files:
        parts = f.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            wanted.add("/".join(parts[:i]) + "/CLAUDE.md")
    return sorted(present & wanted)


def _claude_md_tree(repo, head):
    """(CLAUDE.md paths at the PR head, whether the list may be incomplete): from `git ls-files` when the checkout is
    at the head, else from the API's recursive tree, which GitHub truncates on a very large repo."""
    local = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if local == head:
        proc = subprocess.run(["git", "ls-files", "--full-name", "--", ":(top)CLAUDE.md", ":(top)*/CLAUDE.md"],
                              capture_output=True, text=True)
        if proc.returncode == 0:
            return proc.stdout.splitlines(), False
    tree = _gh(f"/repos/{repo}/git/trees/{head}?recursive=1")
    return [t["path"] for t in tree.get("tree", [])], bool(tree.get("truncated"))


def split_diff(diff):
    """(kept diff, omitted paths): fixture, snapshot and lock-file hunks are
    left out so every lane does not re-read bulk data. A rename is omitted
    only when both its old and new paths are bulk data."""
    kept, omitted = [], []
    for block in re.split(r"(?m)^(?=diff --git )", diff):
        m = re.match(r"diff --git a/(\S+) b/(\S+)", block)
        if m and _OMIT.search(m.group(1)) and _OMIT.search(m.group(2)):
            omitted.append(m.group(2))
        else:
            kept.append(block)
    return "".join(kept), omitted


def history_path(f):
    """The path a changed file had at the PR's base: its old name if renamed."""
    return f.get("previous_filename") or f["filename"]


def stop_reason(pr, comments):
    if pr.get("state") != "open":
        return "merged" if pr.get("merged") else "closed"
    if pr.get("draft"):
        return "draft"
    if any(MARKER in (c.get("body") or "") for c in comments):
        return "already reviewed"
    return None


_RE_SECTION = re.compile(r"(?im)^##\s+Replaces\b[^\n]*\n(.*?)(?=^##\s+|\Z)", re.DOTALL)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_NONE_LINE = re.compile(r'^(?:"?none"?|n/?a)\.?$', re.I)
_BACKTICK = re.compile(r"`([^`\n]+)`")
_FILE_EXT = re.compile(r"\.(?:py|cs|ts|tsx|js|mjs|cjs|go|md|toml|json|ya?ml|sh|txt|rs|rb|java|kt|swift)$", re.I)


def parse_replaces(issue_body):
    """Items listed under `## Replaces` in an issue body; [] when absent, comment-only, or 'None'."""
    m = _RE_SECTION.search(issue_body or "")
    if not m:
        return []
    section = _HTML_COMMENT.sub("", m.group(1))
    items = []
    for raw in section.splitlines():
        line = re.sub(r"^\s*(?:[-*]|\d+[.)])\s*", "", raw).strip()
        if line:
            items.append(line)
    if not items or all(_NONE_LINE.match(x) for x in items):
        return []
    return items


def replaces_flagged(check):
    """True when `replaces_check` found a potential miss (or could not verify at HEAD)."""
    if not check:
        return False
    return bool(check["still_present_files"] or check["remaining_symbol_hits"]
                or check["zero_deletions"] or not check["checked_at_head"])


def check_replaces(items, head, deletions, local_head=None):
    """Deterministic check of `## Replaces` items against the PR head; None when `items` is empty."""
    if not items:
        return None
    paths, symbols = [], []
    seen_paths, seen_symbols = set(), set()
    for item in items:
        backticked = _BACKTICK.findall(item)
        for tok in backticked:
            t = tok.strip("`.,:;\"'")
            if not t or _NONE_LINE.match(t):
                continue
            if "/" in t or _FILE_EXT.search(t):
                if t not in seen_paths:
                    seen_paths.add(t)
                    paths.append(t)
            elif re.match(r"^[A-Za-z_][A-Za-z0-9_.-]*$", t) and len(t) >= 3:
                if t not in seen_symbols:
                    seen_symbols.add(t)
                    symbols.append(t)
        for tok in re.findall(r"[^\s,;()]+", item):
            t = tok.strip("`.,:;\"'")
            if t and not _NONE_LINE.match(t) and ("/" in t or _FILE_EXT.search(t)):
                if t not in seen_paths:
                    seen_paths.add(t)
                    paths.append(t)
    local = local_head if local_head is not None else subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    checked = local == head
    still_present, symbol_hits = [], {}
    if checked:
        if paths:
            ls = subprocess.run(["git", "ls-files", "--", *paths], capture_output=True, text=True)
            if ls.returncode == 0:
                still_present = sorted(set(ls.stdout.splitlines()) & set(paths))
        if symbols:
            argv = ["git", "grep", "-n", "-F"]
            for sym in symbols:
                argv += ["-e", sym]
            grep = subprocess.run(argv, capture_output=True, text=True)
            if grep.returncode == 0 and grep.stdout:
                for line in grep.stdout.splitlines():
                    parts = line.split(":", 2)
                    if len(parts) < 3:
                        continue
                    loc, text = f"{parts[0]}:{parts[1]}", parts[2]
                    for sym in symbols:
                        if sym in text:
                            hits = symbol_hits.setdefault(sym, [])
                            if len(hits) < 10 and loc not in hits:
                                hits.append(loc)
    return {
        "items": items,
        "still_present_files": still_present,
        "remaining_symbol_hits": symbol_hits,
        "zero_deletions": deletions == 0,
        "checked_at_head": checked,
    }


def history_lane(files_with_history, issue_body):
    """Run the domain-history lane when there is history to read or replaced code to compare against."""
    if parse_replaces(issue_body):
        return True
    stripped = _RE_SECTION.sub("", issue_body or "")
    return bool(files_with_history) or bool(_REPLACES.search(stripped))


_GH_HOST = None


def _gh(path, accept=None, paginate=False, optional=False):
    argv = ["gh", "api", path]
    if accept:
        argv += ["-H", f"Accept: {accept}"]
    if paginate:
        argv += ["--paginate", "--slurp"]
    env = {**os.environ, "GH_HOST": _GH_HOST} if _GH_HOST else None
    proc = subprocess.run(argv, capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        if optional:
            return None
        sys.exit(f"review_prep: gh api {path}: {proc.stderr.strip() or proc.stdout.strip()}")
    if accept:
        return proc.stdout
    data = json.loads(proc.stdout)
    return [x for page in data for x in page] if paginate else data


def _repo_from_git(host="github.com"):
    url = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True, text=True).stdout.strip()
    m = re.search(rf"{re.escape(host)}[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
    if not m:
        sys.exit(f"review_prep: cannot read owner/name from `git remote get-url origin` for {host}; pass --repo")
    return m.group(1)


_CODE = (".py", ".cs", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".go")  # what `wf map` extracts


def _map(out, changed, head, budget=DEFAULT_MAP_BUDGET):
    """`wf map` around the changed code files, written to DIR/map.md; None (with the reason in prep.json
    `map_skipped`) when wf is not installed, nothing changed is code, the checkout is not at the PR head
    (the map's lines would belong to another commit), or the map fails or takes over two minutes."""
    files = [f for f in changed if f.endswith(_CODE)]
    if not shutil.which("wf"):
        return None, "wf is not installed"
    if not files:
        return None, "no changed code files"
    local = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if local != head:
        return None, f"checkout is at {local[:7] or 'unknown'}, PR head is {head[:7]}"
    try:
        proc = subprocess.run(["wf", "map", "--budget", str(budget), *files], capture_output=True, text=True,
                              timeout=120)
    except subprocess.TimeoutExpired:
        return None, "wf map took over 120 s"
    if proc.returncode != 0 or not proc.stdout.strip():
        return None, f"wf map failed: {proc.stderr.strip()[:200]}"
    (out / "map.md").write_text(proc.stdout)
    return str(out / "map.md"), None


def _dupes(base, head, changed):
    """`wf dupes` over base..head, returning ({"count": N, "candidates": [...]}, None) or (None, reason)."""
    files = [f for f in changed if f.endswith(_CODE)]
    if not shutil.which("wf"):
        return None, "wf is not installed"
    if not files:
        return None, "no changed code files"
    local = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if local != head:
        return None, f"checkout is at {local[:7] or 'unknown'}, PR head is {head[:7]}"
    try:
        proc = subprocess.run(["wf", "dupes", "--range", f"{base}..{head}", "--json"],
                              capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None, "wf dupes took over 60 s"
    if proc.returncode != 0:
        return None, f"wf dupes failed: {proc.stderr.strip()[:200]}"
    candidates = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "new" in obj and "existing" in obj:
            candidates.append(obj)
    return {"count": len(candidates), "candidates": candidates}, None


def _lint(changed_py, head):
    """ruff on the changed Python files, only when the checkout is at the PR head."""
    if not changed_py or not shutil.which("ruff"):
        return None
    local = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if local != head:
        return f"not run: checkout is at {local[:7] or 'unknown'}, PR head is {head[:7]}"
    proc = subprocess.run(["ruff", "check", "--output-format", "concise", *changed_py], capture_output=True, text=True)
    if proc.returncode not in (0, 1):
        return f"ruff failed: {proc.stderr.strip()[:300]}"
    return proc.stdout.strip()


def review_comments(reviews, inline, comments):
    """Every review, inline comment and wf-review comment on the PR so far: what a fix round answers."""
    out = []
    for r in reviews:
        if (r.get("body") or "").strip():
            out.append(f"## Review by {(r.get('user') or {}).get('login', '?')} ({r.get('state', '')})\n\n{r['body'].strip()}\n")
    for c in inline:
        out.append(f"## {c.get('path')}:{c.get('line') or c.get('original_line') or '?'}\n\n{(c.get('body') or '').strip()}\n")
    for c in comments:
        if MARKER in (c.get("body") or "") or "code review" in (c.get("body") or "").lower()[:200]:
            out.append(f"## Comment\n\n{c['body'].strip()}\n")
    return "\n".join(out) or "none\n"


def _since_diff(since, head):
    """The local diff from SHA to the PR head; exits if SHA is not in the head's history."""
    local = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    if local != head:
        sys.exit(f"review_prep: --since needs the checkout at the PR head {head[:7]}, not {local[:7] or 'unknown'}")
    if subprocess.run(["git", "merge-base", "--is-ancestor", since, head], capture_output=True).returncode != 0:
        sys.exit(f"review_prep: {since[:12]} is not in the PR head's history (force-pushed?); run a full review")
    diff = subprocess.run(["git", "diff", since, head], capture_output=True, text=True, check=True).stdout
    files = subprocess.run(["git", "diff", "--name-only", since, head], capture_output=True, text=True,
                           check=True).stdout.split()
    return diff, files


def _load_config(path_flag=None):
    """(path, parsed table) of the config file: --config, else $WF_CONFIG, else the first .workflow.toml up from the
    current directory; (None, {}) when there is none or no tomllib. Exits when the file named cannot be read or
    parsed. Mirrors wf.config.find, which this standalone script cannot import: change them together."""
    if tomllib is None:
        return None, {}
    if path_flag:
        path = Path(path_flag)
    elif os.environ.get("WF_CONFIG"):
        path = Path(os.environ["WF_CONFIG"])
    else:
        here = Path.cwd().resolve()
        path = next((d / ".workflow.toml" for d in (here, *here.parents) if (d / ".workflow.toml").is_file()), None)
    if path is None:
        return None, {}
    try:
        with open(path, "rb") as f:
            return path, tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        sys.exit(f"review_prep: {path}: {e}")
    except OSError as e:
        sys.exit(f"review_prep: {path}: {e.strerror}")


def api_mode(flag, loaded=None):
    """"rest" or "graphql": the flag, else `api` in the config file (`loaded`, from _load_config, else looked up),
    else "rest". Mirrors wf.config.APIS: change them together."""
    if flag:
        return flag
    path, config = loaded or _load_config()
    value = config.get("api", "rest")
    if value not in ("rest", "graphql"):
        sys.exit(f'review_prep: {path}: api must be "rest" or "graphql", not {value!r}')
    return value


def _lane_name(entry):
    """A tier entry's lane: `name?` and `name` both name `name`."""
    return entry[:-1] if entry.endswith("?") else entry


def lane_config_errors(review):
    """Every error in [review]'s `lanes` and `tiers`, one `<type>: <where>: <message>` line each; [] when valid.
    wf.config.load raises them and prep exits with them."""
    errors = []
    lanes = review.get("lanes", {})
    if not isinstance(lanes, dict):
        errors.append("unknown_key: [review].lanes: must hold [review.lanes.<name>] tables")
        lanes = {}
    for name, lane in lanes.items():
        where = f"[review.lanes.{name}]"
        if not isinstance(lane, dict):
            errors.append(f"unknown_key: [review.lanes].{name}: must be a table, not {type(lane).__name__}")
            continue
        for key in lane:
            if key not in LANE_KEYS:
                errors.append(f"unknown_key: {where}.{key}: not a lane key; lane keys are {', '.join(LANE_KEYS)}")
        if name not in BUILTIN_LANES and "brief" not in lane:
            errors.append(f"missing_brief: {where}: a lane that is not built in needs a brief")
        elif "brief" in lane and not (isinstance(lane["brief"], str) and lane["brief"].strip()):
            errors.append(f"missing_brief: {where}.brief: must be a non-empty string")
        if "when" in lane and lane["when"] not in WHENS:
            errors.append(f"bad_when: {where}.when: must be {', '.join(WHENS)}, not {lane['when']!r}")
        if "model" in lane and lane["model"] not in LANE_MODELS:
            errors.append(f"bad_model: {where}.model: must be {', '.join(LANE_MODELS)}, not {lane['model']!r}")
        if "opencode_model" in lane and not (isinstance(lane["opencode_model"], str) and "/" in lane["opencode_model"]):
            errors.append(f"bad_model: {where}.opencode_model: must be provider/model, not {lane['opencode_model']!r}")
    tiers = review.get("tiers", {})
    if not isinstance(tiers, dict):
        errors.append("bad_tier: [review].tiers: must be a table of tier = [lane names]")
        tiers = {}
    known = set(BUILTIN_LANES) | set(lanes)
    for tier, entries in tiers.items():
        where = f"[review.tiers].{tier}"
        if tier not in TIER_NAMES:
            errors.append(f"bad_tier: {where}: not a tier; tiers are {', '.join(TIER_NAMES)}")
            continue
        if not (isinstance(entries, list) and all(isinstance(e, str) for e in entries)):
            errors.append(f"bad_tier: {where}: must be a list of lane names")
            continue
        if not entries:
            errors.append(f"empty_tier: {where}: names no lanes")
        seen = set()
        for entry in entries:
            name = _lane_name(entry)
            if name not in known:
                errors.append(f"unknown_lane: {where}: no lane named {name!r}")
            elif name in seen:
                errors.append(f"duplicate_lane: {where}: names {name!r} twice")
            seen.add(name)
    return errors


def tier_by_size(labels, size_prefix, lines):
    """(tier, size) for a tiered review: the first size label through SIZE_TIERS, else (size None) the changed
    lines through DIFF_TIERS."""
    size = next((x[len(size_prefix):] for x in labels if x.startswith(size_prefix)), None)
    if size in SIZE_TIERS:
        return SIZE_TIERS[size], size
    return next((t for limit, t in DIFF_TIERS if lines <= limit), "deep"), None


def resolve_tier(tier, since, review, size_prefix, labels, lines):
    """`fix` for a fix round; else the --tier given; else, when [review] tiered is true, the issue's size label or
    the changed lines (tier_by_size); else `standard`. wf review chooses the same way and passes --tier."""
    if since:
        return "fix"
    if tier:
        return tier
    if review.get("tiered"):
        return tier_by_size(labels, size_prefix, lines)[0]
    return "standard"


def needs_history_probe(review, tier):
    """True when `tier` has any `?`-gated lane whose `when` is `history`."""
    lanes = review.get("lanes") or {}
    tiers = review.get("tiers") or {}
    for entry in tiers.get(tier, DEFAULT_TIERS[tier]):
        if not entry.endswith("?"):
            continue
        name = _lane_name(entry)
        when = (lanes.get(name) or {}).get("when") or (BUILTIN_LANES.get(name) or {}).get("when") or "always"
        if when == "history":
            return True
    return False


def _probe_history(repo, base, files):
    """Whether any touched non-added file has commit history at `base`; uses local git when `base` is present."""
    candidates = [f for f in files if f["status"] != "added"][:HISTORY_FILES]
    if not candidates:
        return []
    cat = subprocess.run(["git", "cat-file", "-t", base], capture_output=True, text=True)
    if cat.returncode == 0 and cat.stdout.strip() == "commit":
        log = subprocess.run(
            ["git", "log", "-1", "--format=%H", base, "--", *(history_path(f) for f in candidates)],
            capture_output=True, text=True,
        )
        return [candidates[0]["filename"]] if (log.returncode == 0 and log.stdout.strip()) else []
    for f in candidates:
        if _gh(f"/repos/{repo}/commits?path={quote(history_path(f))}&sha={base}&per_page=1"):
            return [f["filename"]]
    return []


def _parse_range(spec):
    """Split BASE..HEAD or BASE...HEAD into (base_ref, head_ref, sep)."""
    if "..." in spec:
        base_ref, head_ref = spec.split("...", 1)
        sep = "..."
    elif ".." in spec:
        base_ref, head_ref = spec.split("..", 1)
        sep = ".."
    else:
        sys.exit("review_prep: --range must be BASE..HEAD or BASE...HEAD")
    if not base_ref or not head_ref:
        sys.exit("review_prep: --range must be BASE..HEAD or BASE...HEAD")
    return base_ref, head_ref, sep


def _range_diff(base_ref, head_ref, sep=".."):
    """Local diff, file list, and line counts for base_ref..head_ref (or base_ref...head_ref)."""
    base_proc = subprocess.run(["git", "rev-parse", base_ref], capture_output=True, text=True)
    if base_proc.returncode != 0:
        sys.exit(f"review_prep: cannot resolve range base {base_ref}: {base_proc.stderr.strip()}")
    head_proc = subprocess.run(["git", "rev-parse", head_ref], capture_output=True, text=True)
    if head_proc.returncode != 0:
        sys.exit(f"review_prep: cannot resolve range head {head_ref}: {head_proc.stderr.strip()}")
    base, head = base_proc.stdout.strip(), head_proc.stdout.strip()
    range_expr = f"{base}{sep}{head}"
    diff = subprocess.run(["git", "diff", range_expr], capture_output=True, text=True, check=True).stdout
    ns = subprocess.run(["git", "diff", "--name-status", range_expr], capture_output=True, text=True, check=True).stdout
    files = []
    for line in ns.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        code = parts[0]
        if code.startswith("R") and len(parts) >= 3:
            files.append({"filename": parts[2], "status": "renamed", "previous_filename": parts[1]})
        elif code == "A" and len(parts) >= 2:
            files.append({"filename": parts[1], "status": "added"})
        elif code == "D" and len(parts) >= 2:
            files.append({"filename": parts[1], "status": "removed"})
        elif len(parts) >= 2:
            files.append({"filename": parts[1], "status": "modified"})
    numstat = subprocess.run(["git", "diff", "--numstat", range_expr], capture_output=True, text=True, check=True).stdout
    additions = deletions = 0
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0] != "-" and parts[1] != "-":
            additions += int(parts[0])
            deletions += int(parts[1])
    return base, head, diff, files, additions, deletions


def _discover_issues_from_range(base, head):
    """Discover linked issue numbers from commit messages in base..head."""
    log = subprocess.run(["git", "log", "--reverse", "--format=%B", f"{base}..{head}"], capture_output=True, text=True)
    if log.returncode != 0:
        return []
    return linked_issues(log.stdout)


def _prepare_issues(repo, issue_nums, out, head, deletions):
    """Fetch each issue (in parallel when >1), write issues/<n>.md, and compute per-issue replaces_check."""
    unique = list(dict.fromkeys(issue_nums))
    if not unique:
        return []
    if len(unique) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(unique))) as pool:
            fetched = dict(zip(unique, pool.map(lambda n: _gh(f"/repos/{repo}/issues/{n}", optional=True), unique)))
    else:
        fetched = {unique[0]: _gh(f"/repos/{repo}/issues/{unique[0]}", optional=True)}
    issues = []
    for n in unique:
        issue = fetched.get(n)
        if not issue:
            continue
        body = issue.get("body") or ""
        issues_dir = out / "issues"
        issues_dir.mkdir(parents=True, exist_ok=True)
        path = issues_dir / f"{n}.md"
        path.write_text(f"# #{n} {issue['title']}\n\n{body}\n")
        rc = check_replaces(parse_replaces(body), head, deletions)
        issues.append({
            "number": n,
            "title": issue["title"],
            "path": str(path),
            "labels": [x.get("name", "") for x in issue.get("labels") or []],
            "replaces_check": rc,
            "_body": body,
        })
    return issues


def _prepare_prs(prs_path, out):
    """Read PR manifest JSON and copy/write per-PR patches into prs/<n>.patch."""
    try:
        raw = json.loads(Path(prs_path).read_text())
    except (OSError, json.JSONDecodeError) as e:
        sys.exit(f"review_prep: cannot read --prs {prs_path}: {e}")
    if not isinstance(raw, list):
        sys.exit(f"review_prep: --prs {prs_path} must contain a JSON list")
    prs_dir = out / "prs"
    prs_dir.mkdir(parents=True, exist_ok=True)
    out_prs = []
    for entry in raw:
        n = entry["number"]
        patch_dest = None
        src_patch = entry.get("patch")
        if src_patch and Path(src_patch).is_file():
            patch_dest = prs_dir / f"{n}.patch"
            shutil.copyfile(src_patch, patch_dest)
        elif entry.get("patch_text") is not None:
            patch_dest = prs_dir / f"{n}.patch"
            patch_dest.write_text(entry["patch_text"])
        issues = entry.get("issues") or ([entry["issue"]] if entry.get("issue") else [])
        out_prs.append({
            "number": n,
            "title": entry.get("title", ""),
            "head": entry.get("head"),
            "base": entry.get("base"),
            "issue": entry.get("issue"),
            "issues": issues,
            "files": entry.get("files") or [],
            "patch": str(patch_dest) if patch_dest else None,
        })
    return out_prs


def resolve_lanes(review, tier, gates, issues=None, prs=None):
    """The lanes a tier runs, in its list's order: a `name?` entry only when `gates[<the lane's when>]` holds; each
    lane its built-in keys overridden by [review.lanes.<name>]; models unset are None. When `gates.get('replaces')`
    holds on an un-overridden `light` tier, `spec` is inserted after `correctness`. When `spec` runs with more than
    `spec_shard_above` issues, it shards into `spec-#<n>` per issue (scoped to `prs/<p>.patch` when available)."""
    lanes = review.get("lanes") or {}
    tiers = review.get("tiers") or {}
    shard_above = review.get("spec_shard_above", 5)
    out = []
    for entry in tiers.get(tier, DEFAULT_TIERS[tier]):
        name = _lane_name(entry)
        lane = {"when": "always", "model": None, "opencode_model": None, **BUILTIN_LANES.get(name, {}),
                **lanes.get(name, {})}
        if entry.endswith("?") and not gates[lane["when"]]:
            continue
        if name == "spec" and issues and len(issues) > shard_above:
            for iss in issues:
                patches = [p["patch"] for p in (prs or [])
                           if p.get("patch") and (iss["number"] in (p.get("issues") or []) or iss["number"] == p.get("issue"))]
                scope_hint = f", its patch `{', '.join(patches)}`" if patches else ""
                out.append({
                    "name": f"spec-#{iss['number']}",
                    "brief": (f"read `{iss['path']}` (issue #{iss['number']}: {iss['title']}){scope_hint} and the "
                              "CLAUDE.md files listed in prep; find places where the change contradicts this issue's "
                              "design, numbers or constraints, misses requirements or `## Replaces` items (see this "
                              "issue's `replaces_check` in prep.json), or breaks an explicit CLAUDE.md rule (quote the "
                              "rule)."),
                    "model": lane["model"],
                    "opencode_model": lane["opencode_model"],
                })
        elif name == "spec" and issues and len(issues) > 1 and "brief" not in lanes.get("spec", {}):
            out.append({
                "name": name,
                "brief": ("read all `issues/*.md` files listed in `prep.json` (`issues`) and the CLAUDE.md files "
                          "listed in prep; find places where the change contradicts any issue's design, numbers or "
                          "constraints, misses requirements or `## Replaces` items (see each issue's `replaces_check` "
                          "in prep.json), or breaks an explicit CLAUDE.md rule (quote the rule)."),
                "model": lane["model"],
                "opencode_model": lane["opencode_model"],
            })
        else:
            out.append({"name": name, "brief": lane["brief"], "model": lane["model"],
                        "opencode_model": lane["opencode_model"]})
    if gates.get("replaces") and tier == "light" and "light" not in tiers and not any(x["name"] == "spec" for x in out):
        spec_lane = {"when": "always", "model": None, "opencode_model": None, **BUILTIN_LANES["spec"],
                     **lanes.get("spec", {})}
        idx = next((i + 1 for i, x in enumerate(out) if x["name"] == "correctness"), 0)
        out.insert(idx, {"name": "spec", "brief": spec_lane["brief"], "model": spec_lane["model"],
                         "opencode_model": spec_lane["opencode_model"]})
    return out


def main(argv):
    p = argparse.ArgumentParser(prog="review_prep.py")
    p.add_argument("pr", nargs="?", type=int)
    p.add_argument("--range", dest="commit_range", metavar="BASE..HEAD")
    p.add_argument("--issues", help="comma-separated issue numbers")
    p.add_argument("--prs", help="JSON manifest of PRs in batch mode")
    p.add_argument("--mode", choices=("pr", "range", "batch"))
    p.add_argument("--repo")
    p.add_argument("--dir")
    p.add_argument("--force", action="store_true")
    p.add_argument("--since")
    p.add_argument("--previous")
    p.add_argument("--comments-issue", type=int, help="issue number whose comments answer a range/batch fix round")
    p.add_argument("--api", choices=("rest", "graphql"))
    p.add_argument("--config")
    p.add_argument("--tier", choices=tuple(t for t in TIER_NAMES if t != "fix"))
    a = p.parse_args(argv)
    if a.pr is None and not a.commit_range:
        sys.exit("review_prep: pass a PR number or --range BASE..HEAD")
    loaded = _load_config(a.config)
    path, config = loaded
    review = config.get("review", {})
    if not isinstance(review, dict):
        sys.exit(f"review_prep: {path}: [review] must be a table")
    errors = lane_config_errors(review)
    if errors:
        sys.exit("\n".join(f"review_prep: {path}: {e}" for e in errors))
    mode = a.mode or ("batch" if a.prs else "range" if a.commit_range else "pr")
    explicit_issues = []
    if a.issues:
        try:
            explicit_issues = [int(x.strip()) for x in a.issues.split(",") if x.strip()]
        except ValueError:
            sys.exit(f"review_prep: --issues must be comma-separated integers, not {a.issues!r}")
    out_dir = a.dir
    board = config.get("board") if isinstance(config.get("board"), dict) else {}
    host = board.get("host") or os.environ.get("GH_HOST") or "github.com"
    global _GH_HOST
    _GH_HOST = host if host != "github.com" else None
    repo = a.repo or _repo_from_git(host)
    api = api_mode(a.api, loaded)

    if a.commit_range:
        base, head, raw_diff, files, additions, deletions = _range_diff(*_parse_range(a.commit_range))
        out = Path(out_dir or Path(tempfile.gettempdir()) / "wf-review" / f"{repo.replace('/', '-')}-{mode}-{head[:7]}")
        out.mkdir(parents=True, exist_ok=True)
        prs_list = _prepare_prs(a.prs, out) if a.prs else []
        changed = [f["filename"] for f in files]
        diff, omitted = split_diff(raw_diff)
        since = None
        if a.since:
            (out / "pr.patch").write_text(diff)
            delta, delta_files = _since_diff(a.since, head)
            diff, omitted = split_diff(delta)
            since = {"sha": a.since, "files": delta_files, "pr_diff": str(out / "pr.patch")}
            if a.previous:
                shutil.copyfile(a.previous, out / "previous-review.md")
                since["previous_review"] = str(out / "previous-review.md")
            if a.comments_issue:
                ic = _gh(f"/repos/{repo}/issues/{a.comments_issue}/comments?per_page=100", paginate=True) or []
                rendered = "\n".join(
                    f"## Comment by {(c.get('user') or {}).get('login', '?')}\n\n{c['body'].strip()}\n"
                    for c in ic if (c.get("body") or "").strip()
                )
                (out / "review-comments.md").write_text(rendered or "none\n")
            else:
                (out / "review-comments.md").write_text("none\n")
            since["review_comments"] = str(out / "review-comments.md")
        (out / "diff.patch").write_text(diff)
        issue_nums = []
        for x in [*explicit_issues, *(p["issue"] for p in prs_list if p.get("issue"))]:
            if x not in issue_nums:
                issue_nums.append(x)
        if not issue_nums:
            issue_nums = _discover_issues_from_range(base, head)
        title = f"{mode.title()} review ({base[:7]}..{head[:7]})"
        prep = {"repo": repo, "pr": None, "mode": mode, "title": title, "stop": None, "stop_overridden": None,
                "dir": str(out), "api": api}
        tier_override = a.tier or ("sprint" if mode in ("range", "batch") else None)
    else:
        n = a.pr
        out = Path(out_dir or Path(tempfile.gettempdir()) / "wf-review" / f"{repo.replace('/', '-')}-{n}")
        out.mkdir(parents=True, exist_ok=True)
        pr = _gh(f"/repos/{repo}/pulls/{n}")
        comments = _gh(f"/repos/{repo}/issues/{n}/comments?per_page=100", paginate=True)
        stop = stop_reason(pr, comments)
        force = a.force or (bool(a.since) and stop == "already reviewed")
        prep = {"repo": repo, "pr": n, "mode": mode, "title": pr["title"], "stop": None if force else stop,
                "stop_overridden": stop if force else None, "dir": str(out), "api": api}
        if prep["stop"]:
            (out / "prep.json").write_text(json.dumps(prep, indent=2))
            print(out / "prep.json")
            return
        prs_list = _prepare_prs(a.prs, out) if a.prs else []
        files = _gh(f"/repos/{repo}/pulls/{n}/files?per_page=100", paginate=True)
        changed = [f["filename"] for f in files]
        diff, omitted = split_diff(_gh(f"/repos/{repo}/pulls/{n}", accept="application/vnd.github.diff"))
        base, head = pr["base"]["sha"], pr["head"]["sha"]
        additions, deletions = pr.get("additions") or 0, pr.get("deletions") or 0
        since = None
        if a.since:
            (out / "pr.patch").write_text(diff)
            delta, delta_files = _since_diff(a.since, head)
            diff, omitted = split_diff(delta)
            since = {"sha": a.since, "files": delta_files, "pr_diff": str(out / "pr.patch")}
            if a.previous:
                shutil.copyfile(a.previous, out / "previous-review.md")
                since["previous_review"] = str(out / "previous-review.md")
            (out / "review-comments.md").write_text(review_comments(
                _gh(f"/repos/{repo}/pulls/{n}/reviews?per_page=100", paginate=True),
                _gh(f"/repos/{repo}/pulls/{n}/comments?per_page=100", paginate=True), comments))
            since["review_comments"] = str(out / "review-comments.md")
        (out / "diff.patch").write_text(diff)
        issue_nums = explicit_issues or linked_issues(pr.get("body"))
        tier_override = a.tier

    raw_issues = _prepare_issues(repo, issue_nums, out, head, deletions)
    issue_bodies = [i.pop("_body") for i in raw_issues]
    all_issue_labels = [lbl for i in raw_issues for lbl in i.get("labels", [])]
    single_issue = None
    single_replaces = None
    if len(raw_issues) == 1:
        first = raw_issues[0]
        (out / "issue.md").write_text(Path(first["path"]).read_text())
        single_issue = {"number": first["number"], "title": first["title"], "path": str(out / "issue.md")}
        single_replaces = first["replaces_check"]

    tree_paths, tree_truncated = _claude_md_tree(repo, head)
    labels_cfg = config.get("labels")
    size_prefix = labels_cfg.get("size_prefix", "effort:") if isinstance(labels_cfg, dict) else "effort:"
    tier = resolve_tier(tier_override, a.since, review, size_prefix, all_issue_labels, additions + deletions)
    has_replaces_kw = any(history_lane([], b) for b in issue_bodies)
    with_history = (
        _probe_history(repo, base, files)
        if not since and needs_history_probe(review, tier) and not has_replaces_kw
        else []
    )

    scope_files = since["files"] if since else changed
    map_budget = SPRINT_MAP_BUDGET if tier == "sprint" else DEFAULT_MAP_BUDGET
    map_path, map_skipped = _map(out, scope_files, head, budget=map_budget)
    dupes_check, dupes_skipped = _dupes(base, head, scope_files)
    claude_md = claude_md_paths(tree_paths, changed)
    history = not since and (bool(with_history) or has_replaces_kw)
    replaces_flag = any(replaces_flagged(i["replaces_check"]) for i in raw_issues)
    prep.update({
        "base": base,
        "head": head,
        "additions": additions,
        "deletions": deletions,
        "changed_files": changed,
        "diff": str(out / "diff.patch"),
        "omitted_from_diff": omitted,
        "issue": single_issue,
        "issues": raw_issues,
        "prs": prs_list,
        "replaces_check": single_replaces,
        "dupes_check": dupes_check,
        "dupes_skipped": dupes_skipped,
        "claude_md": claude_md,
        "claude_md_incomplete": tree_truncated,
        "files_with_history": with_history,
        "history_lane": history,
        "since": since,
        "tools": {"ast_grep": bool(shutil.which("ast-grep"))},
        "map": map_path,
        "map_skipped": map_skipped,
        "lint": _lint([f for f in scope_files if f.endswith(".py") and os.path.exists(f)], head),
        "tier": tier,
        "lanes": resolve_lanes(review, tier, {"always": True, "issue_or_claude_md": bool(raw_issues or claude_md),
                                              "history": history, "replaces": replaces_flag,
                                              "dupes": dupes_check is None or dupes_check["count"] > 0},
                               issues=raw_issues, prs=prs_list),
    })
    (out / "prep.json").write_text(json.dumps(prep, indent=2))
    print(out / "prep.json")


if __name__ == "__main__":
    main(sys.argv[1:])
