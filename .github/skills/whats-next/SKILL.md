---
name: whats-next
description: 'Derive project status from the code and produce a structured TODO with milestones and tasks. Use when the user asks what has been done and what is next, wants a todo list, work plan, roadmap, milestone breakdown, next steps, or wants an existing TODO file refreshed against the current code.'
argument-hint: 'Optional: scope (milestone, folder, or feature) to plan'
---

# TODO Plan

Produce one file: a TODO that states what is already implemented (evidence from code) and what remains, grouped into milestones with concrete tasks. Never infer status from documents alone — documents lie, code does not.

## Procedure

### 1. Locate the plan artifacts

Find the existing TODO file (default `_todo` at repo root) plus whatever the repo names as source of truth (`CONTEXT.md`, `CONCEPT.md`, specs under `docs/`, ADRs under `docs/adr/`). Read them for intent only.

If no TODO file exists, ask the user for the target path before writing.

### 2. Verify status against the code

For every claimed-complete item, confirm it in the source: the module, class, function, config entry, or test that implements it. Use a read-only subagent for exploration when the search is wide.

Record for each item exactly one status:

| Status | Meaning |
|---|---|
| `complete` | Implemented and covered by a test or verified behavior |
| `partial` | Implemented in part; name precisely what is missing |
| `not started` | No implementing code exists |
| `removed` | Deliberately dropped; record why so it is not restored |

Downgrade any claim you cannot find in code. Do not mark anything complete on the strength of a document, a commit message, or a prior TODO entry.

### 3. Capture decisions and constraints

Carry forward the decisions and constraints that already hold, and flag any TODO entry that contradicts current code.

### 4. Ask before planning unresolved choices

Stop and ask the user whenever the next step depends on a decision you cannot derive from the code — for example: competing designs, scope of a milestone, ordering of dependent work, whether a gap is a bug or an accepted limitation, or which of several unfinished threads to pursue.

Ask them together, numbered, each with the options you see and your recommendation. Do not guess and do not write speculative tasks in their place. Park anything still unanswered under `Open Questions`.

### 5. Write the TODO

Write the file following [TODO-FORMAT.md](./TODO-FORMAT.md). Rewrite the whole file rather than appending a new layer, but preserve still-valid decisions, constraints, and history.

### 6. Report

State in chat: what changed in status since the previous TODO, the immediate next task, and any open question blocking it.

### 7. Proceed

Depending on the analysis, recommend to continue grilling, start with hygiene or start implementing the next tasks.

## Rules

- Tasks are outcomes, not narration: each is independently verifiable and small enough to finish in one session.
- Milestones are ordered by dependency; name the blocker for each one that has one.
- Reference files and symbols by path instead of restating their content.
- No time or effort estimates.
