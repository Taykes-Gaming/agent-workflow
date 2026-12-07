# Fast Loop Spike: Opt-In Speed Levers

> Design note and prototype for projects that want lower wall-clock latency
> without maintaining a separate workflow contract.

## 1. Why this spike exists

The standard `agent-workflow` loop is tuned for high-trust, low-rework shipping:
fresh-session Opus `high` reviews (7–15 minutes in
[`docs/reviews/comparison.md`](reviews/comparison.md)), strict `needs-ruling`
pauses, and full Slice/PR ceremony. That pays off on `M`/`L` architectural
work, but creates a ~10–15 minute latency floor on `XS`/`S` slices and doc
updates.

The goal is **opt-in speed knobs** on the existing loop—configured in
`.workflow.toml` or adopted selectively per sprint—rather than splitting into
two diverging workflow docs.

---

## 2. Lever 1: Per-tier `[review.tier.<name>]` routing and `skip_doc_only` (prototyped)

**Status:** Implemented in [`src/wf/config.py`](../src/wf/config.py) and
[`src/wf/commands/review.py`](../src/wf/commands/review.py).

Previously, `[review]` had one global `engine` and `model`: turning on
`tiered = true` only adjusted the effort level (`medium` / `high` / `xhigh`)
or lane count. With `[review.tier.<name>]` (`light`, `standard`, `deep`, `fix`)
and `skip_doc_only`, a project can route `XS`/`S` reviews to faster models or
engines while keeping Opus `high` for `M`/`L` work:

```toml
[review]
tiered = true
skip_doc_only = true          # skip review when PR only touches .md/.txt/.rst/LICENSE/docs/

[review.tier.light]           # XS, S (or <= 150 changed lines)
engine = "opencode"           # ~1-2 min instead of 7-15 min Opus
opencode_model = "anthropic/claude-sonnet-5-5"
lane_model = "anthropic/claude-haiku-4-5"
# Or stay on claude with a cheaper/faster model:
# model = "sonnet"
# level = "low"
# Or skip light-tier reviews completely:
# skip = true

[review.tier.fix]             # --since fix rounds
model = "sonnet"
```

### Precedence order

1. Explicit CLI flags (`--engine`, `--model`, `--level`, `--budget`, `--lane-model`, `--tier`, `--lean`) always win.
2. `[review.tier.<tier|fix>]` overrides apply next (for `light`, `standard`, `deep`, or `fix` when `--since` is set).
3. Built-in tier defaults (`TIERS`: `light -> medium`, `standard -> None`, `deep -> xhigh`).
4. `[review]` top-level defaults and `DEFAULTS`.

`skip_doc_only = true` is bypassed when `--tier` or `--since` is explicitly
passed.

### Expected impact

- Routing `light` to Sonnet/Haiku (`opencode` or `claude`) cuts `XS`/`S`
  review wall time from **~7–15 min** down to **~1–3 min**.
- Skipping doc-only PRs removes the entire review wait and ~$2 cost on
  documentation/template updates.

---

## 3. Lever 2: Decoupling `wf review` from the implementer

**Status:** Design / measurement proposal (not yet applied to the contract).

### Current shape (implementer-blocking)

1. Implementer opens PR → runs `wf review <pr>` → **waits 7–15 min** → fixes or
   declines findings → hands back to architect.
2. While `wf review` runs, the implementer subagent sits blocked and cannot
   return, and the architect cannot merge or advance dependent issues.

### Proposed shape (architect-backgrounded)

1. Implementer runs `wf gate`, opens the PR, moves Status to **In review**, and
   hands back immediately.
2. Architect launches `wf review <pr>` in the background (or alongside another
   dispatch) and continues managing other slices.
3. If `wf review` returns 0 findings (or only minor/noted ones), the architect
   merges immediately without waking the implementer.
4. Only if actionable findings land does the architect resume the implementer
   subagent by agent ID to fix them (`--rounds` increments).

### Trade-off to measure

Decoupling saves wall-clock latency on the critical path, **but** shifts review
triggering and finding-triage into the architect's context—adding ~2–3
architect turns per PR (re-reading the architect's full session cache on each
turn) and potentially hitting the 4-merge rollover sooner.

### 3-PR measurement protocol

Before changing `docs/issue-workflow.md` §4 / `docs/sprint-workflow.md` §3:

1. Run 3 comparable `M` slices with architect-triggered background `wf review`.
2. Record via `wf merged` and `wf spend`:
   - Wall-clock time from dispatch to merge.
   - Architect `session` kTokens and cache reads per merged slice.
   - Number of PRs where the implementer did not need to be resumed.
3. Adopt if wall-clock latency drops materially without increasing total
   (implementer + architect) cost per slice.

---

## 4. Lever 3: Opt-in fast ceremony mode for `XS` / low-risk work

When running `XS` chores or rapid iteration, projects often ask which steps
are **hard technical invariants** (required by `wf` commands) vs. **optional
process ceremony**.

### Hard technical invariants (never skip)

- **Branch & PR:** PR must reference the issue (`Closes #<n>`) so `wf merged`
  can locate the merged PR and its head branch.
- **Spend ledger (`wf hook`):** If using `SubagentStop`/`Stop` hooks, keep the
  worktree/branch intact until `wf merged` reads `<git-common-dir>/wf-ledger/<branch>.jsonl`
  (or pass `--model` and `--ktokens` manually from `wf usage`).
- **Issue state / labels:** `wf move ... ready` requires a milestone; `wf rebuild`
  relies on `backlog` and `effort:*` labels; `wf merged` closes the issue and
  sets `Done`.

### Optional ceremony (safe to skip in fast mode)

- **Pickup & PR-opened issue comments:** `wf move <ref> progress` and
  `wf move <ref> review` already track state on the board; the PR body holds
  the diff summary and gate output.
- **Per-phase `wf checkpoint` notes:** Only needed on multi-phase `M`/`L`
  slices or long-running commands where resume recovery matters.
- **Review ledger entries:** `wf merged <ref> --findings 0 --rounds 0` works
  with zero `review` lines in the ledger (e.g., when `skip_doc_only` or
  `[review.tier.light] skip = true` triggers).
- **Duplicate `wf gate` re-run by architect:** Already optional for `XS` PRs
  when pasted gate output or CI is green (`docs/sprint-workflow.md` §3).
