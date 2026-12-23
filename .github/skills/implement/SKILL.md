---
name: implement
description: "Implement the next unblocked work from _todo, using linked specs and tickets for details."
disable-model-invocation: true
---

1. Read `_todo` on every invocation. Use its `Next Session` list and milestone dependencies to select unblocked work in order. If the user names a narrower task, locate it in `_todo` and use that scope instead. Read linked specs or tickets for acceptance criteria; ask if the selected work is missing, blocked, or contradicts the current code.
2. Implement the selected work; by default, work through unblocked `Next Session` tasks in order until the queue is done or the next task is blocked. Use /tdd where possible, at pre-agreed seams.
3. Run typechecking regularly, single test files regularly, and the full test suite once at the end. Update `_todo` statuses and `Next Session` only for work verified by code and tests or observed behavior.
4. Once done, use /code-review to review the work.
5. Commit only this invocation's changes to the current branch.
