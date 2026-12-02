---
name: Slice
about: One dispatch-ready unit of work for an implementer. The issue is the specification.
title: "<imperative sentence>"
labels: ""
---

<!--
An issue is dispatch-ready when an implementer could follow it without choosing
how to read any sentence. Fields stay in this order. If a field cannot be
written, the issue is not ready: the missing piece is a question for the owner
(product) or the architect (architecture), asked before dispatch, never left
for the implementer. Trivial XS chores may omit empty Numbers, Constraints,
Docs owed, and Spend sections. See docs/sprint-workflow.md §1.
-->

## Why
<!-- The request, ruling or symptom that created this issue, with the date. One paragraph. -->

## Design (decided — do not re-open)
<!-- Every judgement call, already made. Numbered. A reader who disagrees comments; the implementer does not re-open it. -->
1.

## Symbols
<!-- Every file and symbol to touch, by name, against a named commit of the base branch. -->
- `path/to/file` — `Symbol`

## Numbers
<!-- Every constant, default, threshold and limit used, assigned here. "None" is a valid answer. -->

## Tests
<!-- Each test by name: what it proves, and how you know it would fail without the change. -->
-

## Constraints
<!-- The house rules (CLAUDE.md) this change touches, named, plus any specific to this issue. -->
-

## Docs owed
<!-- Which doc or section gains an "as built" amendment, by heading. "None" is a valid answer. -->

## Spend
<!-- The budget for anything that costs money or minutes beyond the gate (CU, $, wall-clock), and which steps need a diagnosis checkpoint first. "None" is a valid answer. -->

## Size · Model · Depends on
<!-- Size XS/S/M/L (XL is split before dispatch), set with `wf size`. Model per docs/sprint-workflow.md §1a. Depends on: issues that must merge first, or "None". -->
- Size:
- Model:
- Depends on:
