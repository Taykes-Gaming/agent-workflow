"""wf show <target>… [--imports]: print only the named symbol bodies or line ranges.

Targets:
- `<path>:<start>-<end>` — exact line range (e.g. `src/wf/board.py:74-83`)
- `<path>:<symbol>` or `<path>:<Parent>.<child>` — exact symbol body via ast-grep
- `<symbol>` or `<Parent>.<child>` — resolved via the repository code map (`wf map`)

Replaces whole-file `Read` calls when an agent only needs one or two functions.
"""

import re
from pathlib import Path

from .. import codemap
from ..gh import WfError
from . import UsageError
from . import map as map_cmd

NEEDS_CONFIG = False
_RANGE = re.compile(r"^(\d+)-(\d+)$")
_IMPORT_LINE = re.compile(r"^(?:import\b|from\s+\S+\s+import\b|using\s+\S+|#include\b)")


def add_parser(sub, parents):
    p = sub.add_parser("show", parents=parents, help="print only the named symbol bodies or line ranges")
    p.add_argument("targets", nargs="+", metavar="TARGET",
                   help="path:symbol, path:Class.method, path:start-end, or symbol")
    p.add_argument("--imports", action="store_true", help="also print top-level import lines once per file")


def _tracked(runner):
    try:
        return [f for f in runner.git("ls-files", "-z").split("\0") if f]
    except WfError:
        return []


def _resolve_path(spec, tracked, runner):
    if (Path(runner.cwd or ".") / spec).is_file():
        return spec
    matches = [f for f in tracked if f == spec or f.endswith("/" + spec)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise WfError(f"ambiguous path '{spec}': {', '.join(matches[:5])}")
    raise WfError(f"file not found: {spec}")


def _find_defs(defs, symbol):
    if "." not in symbol:
        return [d for d in defs if d["name"] == symbol]
    parent_name, child_name = symbol.split(".", 1)
    parents = [d for d in defs if d["name"] == parent_name]
    out = []
    for p in parents:
        p_end = p.get("end_line") or 10**9
        for d in defs:
            if d["name"] == child_name and p["line"] <= d["line"] <= p_end and d is not p:
                out.append(d)
    return out


def _top_imports(lines):
    out = []
    for i, line in enumerate(lines, 1):
        if _IMPORT_LINE.match(line):
            out.append((i, line))
    return out


def _format_block(path, lines, start, end, d=None):
    end = min(end, len(lines))
    if start > len(lines):
        raise WfError(f"{path} has only {len(lines)} lines (requested {start}-{end})")
    label = f" ({d['kind']} {d['name']})" if d else ""
    header = f"# {path}:{start}-{end}{label}"
    body = [f"{ln:>4}  {lines[ln - 1]}" for ln in range(start, end + 1)]
    return header + "\n" + "\n".join(body), "\n".join(lines[start - 1:end]), end


def run(args, cfg, board):
    runner = codemap.RUNNER
    cfg = cfg or map_cmd.optional_config()
    languages = map_cmd.settings(cfg)["languages"]
    tracked = None
    graph_cache = None
    extracted = {}
    shown_imports = set()

    def get_defs(path):
        if path not in extracted:
            extracted[path] = codemap.extract([path], languages, runner=runner).get(path, {}).get("defs", [])
        return extracted[path]

    def emit_imports(path, lines):
        if not args.imports or path in shown_imports:
            return None
        shown_imports.add(path)
        imps = _top_imports(lines)
        if not imps:
            return None
        text = f"# {path} imports\n" + "\n".join(f"{ln:>4}  {line}" for ln, line in imps)
        return text, {"path": path, "imports": [line for _, line in imps]}

    for target in args.targets:
        if ":" in target:
            raw_path, spec = target.split(":", 1)
            if not raw_path or not spec:
                raise UsageError(f"bad target '{target}': want path:symbol or path:start-end")
            if tracked is None:
                tracked = _tracked(runner)
            path = _resolve_path(raw_path, tracked, runner)
            lines = runner.read(path).splitlines()
            m = _RANGE.match(spec)
            if m:
                start, end = int(m.group(1)), int(m.group(2))
                if start < 1 or end < start:
                    raise UsageError(f"bad line range '{spec}' in '{target}'")
                imp = emit_imports(path, lines)
                if imp:
                    yield imp
                block, raw_text, actual_end = _format_block(path, lines, start, end)
                yield block, {"path": path, "start": start, "end": actual_end, "text": raw_text}
                continue
            matches = _find_defs(get_defs(path), spec)
            if not matches:
                raise WfError(f"symbol '{spec}' not found in {path}")
            imp = emit_imports(path, lines)
            if imp:
                yield imp
            for d in matches:
                end = d.get("end_line") or d["line"]
                block, raw_text, actual_end = _format_block(path, lines, d["line"], end, d)
                yield block, {"path": path, "symbol": d["name"], "kind": d["kind"],
                              "start": d["line"], "end": actual_end, "text": raw_text}
        else:
            if graph_cache is None:
                graph_cache, _ = map_cmd.graph(cfg, runner=runner)
            sym = target.split(".")[-1] if "." in target else target
            candidate_files = sorted({graph_cache.defs[i]["file"] for i in graph_cache.by_name.get(sym, ())})
            all_matches = []
            for path in candidate_files:
                for d in _find_defs(get_defs(path), target):
                    all_matches.append((path, d))
            if not all_matches:
                raise WfError(f"symbol '{target}' not found")
            for path, d in all_matches:
                lines = runner.read(path).splitlines()
                imp = emit_imports(path, lines)
                if imp:
                    yield imp
                end = d.get("end_line") or d["line"]
                block, raw_text, actual_end = _format_block(path, lines, d["line"], end, d)
                yield block, {"path": path, "symbol": d["name"], "kind": d["kind"],
                              "start": d["line"], "end": actual_end, "text": raw_text}
