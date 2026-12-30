"""Deterministic duplicate and near-duplicate symbol detection over `codemap.Graph`."""

import re

DEFAULT_THRESHOLD = 0.65
BODY_THRESHOLD = 0.70
MIN_BODY_LINES = 4

BOILERPLATE_NAMES = frozenset({
    "__init__", "__repr__", "__str__", "__eq__", "__hash__",
    "setUp", "tearDown", "main", "run", "add_parser",
    "to_json", "from_json", "close", "dispose", "reset", "update", "render",
})

GENERIC_VERBS = frozenset({
    "get", "set", "parse", "build", "make", "create", "resolve", "format",
    "load", "read", "write", "check", "find", "fetch", "compute",
    "is", "has", "to", "from", "run", "do", "handle", "process",
})

_TEST_SUFFIXES = ("_test.py", ".test.ts", ".test.js", ".spec.ts", ".spec.js", "Tests.cs", "_test.go")
_DIFF_FILE = re.compile(r"^\+\+\+ b/(.+)$")
_DIFF_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_STR_LIT = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
_NUM_LIT = re.compile(r"\b\d+(?:\.\d+)?\b")
_COMMENT = re.compile(r"(?:#|//).*$")


def is_test_path(path):
    """True for test files (excluded by default so test helpers aren't flagged as prod dupes)."""
    norm = path.replace("\\", "/")
    name = norm.rsplit("/", 1)[-1]
    return (norm.startswith(("tests/", "test/"))
            or "/tests/" in norm
            or "/__tests__/" in norm
            or name.startswith("test_")
            or name.endswith(_TEST_SUFFIXES))


def name_tokens(name):
    """Normalize a symbol name into lowercase semantic tokens, dropping generic verb prefixes."""
    stripped = name.strip("_")
    if not stripped:
        return set()
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", stripped)
    raw = [t.lower() for t in re.split(r"[_\W]+", snake) if t]
    filtered = [t for t in raw if t not in GENERIC_VERBS]
    return set(filtered or raw)


def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def body_shingles(lines, start_line, end_line):
    """3-line normalized shingles of a definition's body (excluding header line), or empty set if too short."""
    if not lines or not start_line or not end_line or end_line <= start_line:
        return set()
    normed = []
    for raw in lines[start_line:end_line]:
        s = _COMMENT.sub("", raw)
        s = _STR_LIT.sub('""', s)
        s = _NUM_LIT.sub("0", s)
        s = " ".join(s.split())
        if s:
            normed.append(s)
    if len(normed) < MIN_BODY_LINES:
        return set()
    return {tuple(normed[i:i + 3]) for i in range(len(normed) - 2)}


def added_lines_by_file(diff_text):
    """Map {path: set of added 1-based line numbers} from `git diff -U0` output."""
    added = {}
    current = None
    for line in (diff_text or "").splitlines():
        m = _DIFF_FILE.match(line)
        if m:
            current = m.group(1)
            continue
        if line.startswith("--- ") or current is None:
            continue
        h = _DIFF_HUNK.match(line)
        if h:
            start = int(h.group(1))
            count = int(h.group(2)) if h.group(2) is not None else 1
            if count > 0:
                added.setdefault(current, set()).update(range(start, start + count))
    return added


def _short_def(d):
    return {"name": d["name"], "kind": d["kind"], "file": d["file"], "line": d["line"]}


def find_duplicates(graph, added_lines, read_fn, *, threshold=DEFAULT_THRESHOLD,
                    body_threshold=BODY_THRESHOLD, include_tests=False):
    """Compare newly added definitions against all definitions in `graph` (including each other)."""
    candidates = [
        d for d in graph.defs
        if d["file"] in added_lines
        and d["line"] in added_lines[d["file"]]
        and (include_tests or not is_test_path(d["file"]))
    ]
    if not candidates:
        return []
    candidate_ids = {(d["file"], d["line"], d["name"]) for d in candidates}
    pool = [d for d in graph.defs if include_tests or not is_test_path(d["file"])]

    file_lines_cache = {}
    shingles_cache = {}

    def get_shingles(d):
        key = (d["file"], d["line"], d.get("end_line"))
        if key not in shingles_cache:
            if d["file"] not in file_lines_cache:
                text = read_fn(d["file"]) or ""
                file_lines_cache[d["file"]] = text.splitlines()
            shingles_cache[key] = body_shingles(file_lines_cache[d["file"]], d["line"], d.get("end_line"))
        return shingles_cache[key]

    seen_cross = set()
    findings = []
    for new_def in candidates:
        new_id = (new_def["file"], new_def["line"], new_def["name"])
        t1 = name_tokens(new_def["name"])
        for other in pool:
            other_id = (other["file"], other["line"], other["name"])
            if other_id == new_id:
                continue
            cross_new = other_id in candidate_ids
            if cross_new:
                pair_key = tuple(sorted((new_id, other_id)))
                if pair_key in seen_cross:
                    continue
                seen_cross.add(pair_key)

            best = None
            # 1. Exact name in another file
            if (new_def["name"] == other["name"]
                    and new_def["file"] != other["file"]
                    and len(new_def["name"]) >= 4
                    and new_def["name"] not in BOILERPLATE_NAMES):
                best = ("exact-name", 1.0)

            # 2. Near-name token overlap
            if best is None and (new_def["file"] != other["file"] or new_def["name"] != other["name"]):
                t2 = name_tokens(other["name"])
                ok_len = ((len(t1) >= 2 and len(t2) >= 2)
                          or (len(t1) == 1 and t1 == t2 and len(next(iter(t1))) >= 5))
                if ok_len:
                    sim = jaccard(t1, t2)
                    if sim >= threshold:
                        best = ("near-name", round(sim, 2))

            # 3. Structural body clone
            if best is None:
                s1 = get_shingles(new_def)
                if s1:
                    s2 = get_shingles(other)
                    sim = jaccard(s1, s2)
                    if sim >= body_threshold:
                        best = ("similar-body", round(sim, 2))

            if best is not None:
                reason, score = best
                findings.append({
                    "new": _short_def(new_def),
                    "existing": _short_def(other),
                    "reason": reason,
                    "score": score,
                    "cross_new": cross_new,
                })

    findings.sort(key=lambda f: (-f["score"], f["new"]["file"], f["new"]["line"],
                                 f["existing"]["file"], f["existing"]["line"]))
    return findings
