---
name: Task
about: A piece of work that an agent or a contributor can pick up
title: ""
labels: ""
assignees: ""
---

<!-- Title: verb first, the outcome in plain words. One issue = one PR-sized piece of work. Write in English. -->

## Outcome
One sentence: who can do what once this is merged.

## Why
Two or three sentences. Link the concept document or the decision if there is one.

## Current state
What exists today, with file paths. Say when you checked it (date). Say what is missing.

## Start here
- `path/to/file.py` — the function or class to change
- `tests/test_<area>.py` — the tests to extend
- PR #NNNN — a merged change that shows the pattern to follow

## Scope
1. Numbered steps, in working order.
2. Each step small enough to review.

## Out of scope
- What a reader might expect here but must not be built in this issue.

## Depends on
- #NNNN (why). Write "Nothing" if it can start now.

## Decision needed
Leave this section out when nothing is open. Otherwise: the question, the options, the recommended option, and who decides. Label the issue `needs-decision`.

## Acceptance
- [ ] Checkable statements. Each one can be shown by a test, a command or a screenshot.
- [ ] The general Definition of Done in `AGENTS.md` applies.

<!-- Labels: one type (enhancement, bug, refactor, documentation, testing), one or more `area:`, one `priority:`, and exactly one status: `agentic-ready`, `needs-design`, `needs-decision` or `blocked`. Milestone is required. -->
