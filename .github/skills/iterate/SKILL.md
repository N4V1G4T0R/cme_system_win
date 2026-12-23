---
name: iterate
description: |
   Run a named skill repeatedly until a stop condition or goal is met, bounded by a minimum and maximum number of iterations. Use for multi-pass refinement, e.g. /iterate /implement for at least 3 iterations maximum 10 until no findings remain.
disable-model-invocation: true
---

# Iterate

Repeat the named skill until its stop condition is met or the maximum iteration count is reached.

## Parse the invocation

1. Target skill: the first `/skill` in the invocation (e.g. `/implement`). If missing or not installed, ask.
2. Minimum iterations: `at least N` / `min N`; default 1.
3. Maximum iterations: `max N` / `maximum N`; default 5.
4. Stop condition: the clause after `until` / `or until` (e.g. "no findings anymore"); if absent, use the stated goal.
5. Goal: the final state the result must satisfy (e.g. "bugfree production grade code"); if absent, derive it from the stop condition.
6. If minimum > maximum, ask before starting.

## Loop

For each iteration 1..max:

1. Run the target skill fully with the same scope as the first invocation.
2. Evaluate the stop condition objectively against the code — run the relevant checks/tests and inspect remaining findings; do not rely on the target skill's own report alone.
3. Record one line: iteration number, what changed, what remains.
4. Stop when (stop condition met AND at least the minimum iterations completed) or the maximum is reached.

## Exit

- Report iterations run, the final evaluation of the stop condition, and what remains open.
- If the maximum is reached before the goal is met, stop and ask the user whether to continue; never exceed the maximum.

