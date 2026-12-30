"""wf dupes [--base REF] [--range BASE..HEAD] [--files FILE...] [--threshold F] [--include-tests] [--fail] [--refresh].

Deterministic duplicate and near-duplicate symbol detector over `codemap.Graph`.
"""

from pathlib import Path

from .. import codemap, dupes
from ..gh import WfError
from . import UsageError, base_branch
from . import map as map_cmd

NEEDS_CONFIG = False


def add_parser(sub, parents):
    p = sub.add_parser("dupes", parents=parents, help="detect duplicate or near-duplicate added symbols")
    p.add_argument("--base", metavar="REF", help="base branch/commit to diff against (default [map].base or dev)")
    p.add_argument("--range", dest="commit_range", metavar="BASE..HEAD", help="diff a specific commit range")
    p.add_argument("--files", nargs="*", help="restrict scan to these file paths")
    p.add_argument("--threshold", type=float, default=dupes.DEFAULT_THRESHOLD,
                   help=f"near-name Jaccard threshold (default {dupes.DEFAULT_THRESHOLD})")
    p.add_argument("--include-tests", action="store_true", help="include test files in duplicate detection")
    p.add_argument("--fail", action="store_true", help="exit 1 if any duplicate candidates are found")
    p.add_argument("--refresh", action="store_true", help="rebuild the cached codemap graph")


def _diff_text(runner, base, commit_range=None):
    if commit_range:
        return runner.git("diff", "-U0", commit_range)
    for ref in (f"origin/{base}...HEAD", base):
        try:
            text = runner.git("diff", "-U0", ref)
            break
        except WfError:
            text = ""
    try:
        dirty = runner.git("diff", "-U0")
    except WfError:
        dirty = ""
    return (text + "\n" + dirty) if dirty else text


def run(args, cfg, board):
    if not (0.0 < args.threshold <= 1.0):
        raise UsageError("--threshold must be in (0, 1]")
    runner = codemap.RUNNER
    cfg = cfg or map_cmd.optional_config()
    g, s = map_cmd.graph(cfg, refresh=args.refresh, runner=runner)
    base = args.base or base_branch(cfg, s)
    added = dupes.added_lines_by_file(_diff_text(runner, base, args.commit_range))
    if args.files:
        wanted = set(args.files)
        added = {k: v for k, v in added.items() if k in wanted}
        for f in args.files:
            if f not in added and (Path(runner.cwd or ".") / f).is_file():
                text = runner.read(f) or ""
                if text:
                    added[f] = set(range(1, len(text.splitlines()) + 1))
    findings = dupes.find_duplicates(
        g, added, runner.read, threshold=args.threshold, include_tests=args.include_tests)
    if not findings:
        yield "no duplicate symbols found", {"findings": [], "count": 0}
        return
    if args.fail:
        args.exit_code = 1
    for f in findings:
        n, ex = f["new"], f["existing"]
        tag = " [cross-new]" if f["cross_new"] else ""
        line = (f"{n['file']}:{n['line']} {n['name']} duplicates "
                f"{ex['file']}:{ex['line']} {ex['name']} ({f['reason']}, {f['score']:.2f}){tag}")
        yield line, f
