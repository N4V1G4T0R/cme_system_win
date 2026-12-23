# Issue Tracker Convention

**This project has no issue tracker** (decision, 2026-10-26). GitHub Issues are
unused; no Jira/Linear/etc.
Do not open, fetch, or reference `#N` issues in this repo.

## Source of truth for findings and action items

`_todo.md` at the repo root, in the format prescribed by the code-review
skill (`.github/skills/code-review/SKILL.md`): `# Production Code Review
Todo` with one `## Iteration N` section per review cycle, each holding
`### Standards`, `### Spec`, and `### Verification`. Every finding is a
checkbox item headed by `` `file:line` — title`` with `Axis`, `Category`,
`Severity`, `Evidence`, `Risk`, and `Required change` sub-bullets; completed
items gain `Implemented` and `Verified` sub-bullets.

The historical `R<review>-<n>` / P0-P2 scheme used by the previous
code-review skill (Reviews 1-4, preserved in git history, e.g. commit
b6a4b7b) is retired; new findings do not use it.

Implementation TODOs, when present, follow the format in
`.github/skills/whats-next/TODO-FORMAT.md` (every `[x]` carries evidence).

## How the code-review skill maps to this repo

| Skill step | What to do here |
|---|---|
| Search existing findings | Read the current `_todo.md` (open and closed iterations). |
| Create a finding | Add it to the current `## Iteration N` section under `### Standards` or `### Spec` using the skill's finding format. |
| Reference a finding | Quote its `file:line — title` heading in review text, commit bodies, and code comments. Never `#N`. |
| Fetch the originating spec | Skip the "issue references in commit messages" step — commits carry no issue refs. Use, in order: the OFFLINE EDITION md doc (spec), `.github/AGENTS.md` (standards), `_todo.md` (decisions), then the code itself. |

## Commit convention

Short descriptive subjects (`v3 +api key` style); findings referenced in the
body by their `file:line` heading when useful. No `Closes #…` / `Fixes #…` lines.

## If a tracker is adopted later

Update this file first (tracker, how to search/create/reference, and the commit
reference syntax), then adjust the table above.
