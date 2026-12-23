# TODO Format

Plain Markdown. Sections in this order. Omit a section only when it is genuinely empty.

```markdown
# Implementation TODO

Source of truth: <paths to the contract documents>

## Decisions

- One line per settled decision that constrains the work.

## Open Questions

- Question, options seen, recommendation. Remove once answered and fold the answer into Decisions.

## Milestones

### M<n>. <Milestone name> - <complete | partial | not started>

Blocked by: M<n-1>            # omit when nothing blocks it

- [ ] Task stated as a verifiable outcome.
- [x] Completed task - `path/to/evidence.py`

## Current Status

- One line per area: status plus the evidence (module, test, or command output) that proves it.

## Key Constraints

- Rules that must not be violated by future work.

## Next Session

1. Ordered, immediately actionable steps.
```

Rules:

- Every `[x]` carries its evidence path. No evidence, no checkmark.
- Every `partial` milestone names what is missing.
- `Next Session` lists only work that is unblocked or whose blocker is the first item.
