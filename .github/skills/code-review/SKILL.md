---
name: code-review
description: "Iteratively review the complete codebase for production readiness along two independent axes: Standards and Spec. Record actionable findings in _todo.md, use the implement skill to resolve every finding, and repeat until no findings remain. Run at least two and at most ten review cycles."
---

# Iterative production-grade code review

Review the **complete current codebase**.

The objective is not to review recent changes. The objective is to bring the repository as a whole to a **production-grade state**.

Review the code along two independent axes:

- **Standards**: Does the complete codebase conform to the repository's documented standards and production-quality expectations?
- **Spec**: Does the complete codebase faithfully implement the available specifications and intended system behavior?

The Standards and Spec reviews must run as independent parallel sub-agents.

After each review:

1. Record every actionable finding in `_todo.md`.
2. Use the `implement` skill to resolve all open findings.
3. Run the relevant validation.
4. Repeat the complete two-axis review.

Run at least **two complete review cycles** and no more than **ten**.

Stop when:

- At least two cycles have completed.
- The latest cycle contains no findings.
- All relevant validation passes.

## 1. Establish the review scope

Review the complete repository as it currently exists.

Include:

- Application source code
- Libraries and shared modules
- Tests
- Configuration
- Build and deployment files
- Database migrations and schemas
- API definitions
- Scripts
- Documentation that defines system behavior
- Security-relevant configuration
- Error handling and observability
- Dependency declarations
- Files generated or modified by earlier implementation cycles

Exclude only:

- Dependency directories such as `node_modules`, `.venv`, or `vendor`
- Build outputs such as `dist`, `build`, `target`, or `bin`
- Generated code unless it is committed and maintained directly
- Binary files
- Cache directories
- `_todo.md` itself, unless the specification explicitly requires it

Do not use Git history, commits, branches, tags, merge bases, or diffs to determine the review scope.

## 2. Understand the repository

Before the first review cycle, inspect the repository structure and identify:

- Programming languages
- Frameworks
- Application entry points
- Major modules and architectural boundaries
- Test frameworks
- Build commands
- Linting commands
- Type-checking commands
- Deployment model
- Runtime configuration
- Dependency management
- Existing CI configuration
- Security-sensitive components
- External interfaces and APIs

Use repository evidence rather than assumptions.

Do not modify code during this discovery step.

## 3. Identify specification sources

Look for specifications in this order:

1. A specification path supplied by the user
2. Requirements or design documents under:
   - `docs/`
   - `specs/`
   - `.scratch/`
3. API definitions such as OpenAPI, AsyncAPI, GraphQL schemas, or protocol definitions
4. Architecture decision records
5. Acceptance tests or behavior-driven tests
6. Product or feature documentation
7. Repository README files describing expected behavior

If `docs/agents/issue-tracker.md` exists, it may be used as an additional specification source. It is not required.

Do not require an issue tracker or Git issue reference.

If no specification is available, skip the Spec sub-agent and report:

```text
No explicit spec available. Existing tests, API contracts, configuration,
and user-facing documentation were treated only as supporting evidence,
not as a substitute for an authoritative specification.
```

## 4. Identify standards sources

Find all repository files that document coding and engineering standards, including:

- `CODING_STANDARDS.md`
- `CONTRIBUTING.md`
- `README.md`
- Agent instruction files
- Architecture documentation
- Security documentation
- Testing guidelines
- Language-specific style guides
- Linter and formatter configuration
- Type-checking configuration
- CI quality gates

Repository documentation overrides the general production-readiness baseline.

Skip purely stylistic findings already enforced automatically by configured tooling. However, report failures of that tooling or code that cannot pass it.

## 5. Production-readiness baseline

Apply this baseline where repository standards do not provide a more specific rule.

Every finding must be supported by concrete repository evidence.

### Correctness

Review for:

- Incorrect behavior
- Edge cases
- Invalid assumptions
- Race conditions
- Resource leaks
- Inconsistent state
- Broken error propagation
- Incorrect default behavior
- Missing validation
- Unsafe retries
- Non-idempotent operations where idempotency is required

### Security

Review for:

- Missing authentication or authorization
- Injection vulnerabilities
- Unsafe deserialization
- Path traversal
- Command execution risks
- Secret exposure
- Sensitive data in logs
- Weak cryptographic choices
- Insecure transport assumptions
- Missing input validation
- Overly permissive configuration
- Dependency risks visible from repository metadata

Do not claim that the code is secure merely because no issue was found.

### Reliability

Review for:

- Missing timeouts
- Unbounded retries
- Missing cancellation
- Partial-failure handling
- Transaction boundaries
- Concurrency safety
- Startup and shutdown behavior
- Recovery after failure
- Data corruption risks
- External dependency failure handling

### Maintainability

Review for:

- Unclear module boundaries
- Excessive coupling
- Dead code
- Duplicated behavior
- Unnecessary abstractions
- Large or multi-purpose modules
- Hidden side effects
- Misleading names
- Inconsistent patterns
- Missing documentation for non-obvious behavior

### Testing

Review for:

- Missing tests for critical behavior
- Missing failure-path tests
- Tests that do not verify meaningful outcomes
- Brittle implementation-coupled tests
- Non-deterministic tests
- Missing integration coverage
- Missing regression tests
- Unmocked external dependencies where isolation is required

Do not require tests solely to increase a coverage percentage. Require tests where they reduce a concrete production risk.

### Operability

Review for:

- Inadequate logging
- Missing diagnostics
- Missing health or readiness behavior where relevant
- Lack of actionable error messages
- Missing metrics around critical operations
- Unsafe configuration defaults
- Configuration that cannot be validated
- Deployment-specific assumptions
- Missing migration or rollback considerations

### Performance

Review for:

- Unbounded collections
- Unnecessary repeated I/O
- Obvious N+1 operations
- Blocking operations in asynchronous paths
- Excessive memory retention
- Missing pagination
- Expensive work performed per request
- Missing caching only where repository evidence shows caching is required

Avoid speculative micro-optimization.

## 6. Code-smell baseline

Every smell is a judgement-call heuristic, not a hard violation.

- **Mysterious Name**: A name does not communicate its purpose.
- **Duplicated Code**: The same logic appears in multiple locations.
- **Feature Envy**: A method uses another object's data more than its own.
- **Data Clumps**: The same values repeatedly travel together.
- **Primitive Obsession**: A primitive represents a meaningful domain concept.
- **Repeated Switches**: Equivalent type-based conditionals recur.
- **Shotgun Surgery**: One logical change requires scattered modifications.
- **Divergent Change**: One component changes for unrelated reasons.
- **Speculative Generality**: An abstraction exists without a demonstrated need.
- **Message Chains**: Callers navigate deeply through object structures.
- **Middle Man**: A component mainly delegates without adding useful behavior.
- **Refused Bequest**: An implementation does not meaningfully satisfy its inherited contract.

Repository standards override this baseline.

## 7. Initialize `_todo.md`

Create or reset `_todo.md` before the first review cycle.

```markdown
# Production Code Review Todo

## Iteration 1

### Standards

### Spec

### Verification
```

Preserve the history of all iterations during the run.

Use this format for every actionable finding:

```markdown
- [ ] `path/to/file.ext:line` — Short finding title
  - Axis: Standards | Spec
  - Category: Correctness | Security | Reliability | Maintainability | Testing | Operability | Performance
  - Severity: Critical | High | Medium | Low
  - Evidence: Concrete repository standard, specification requirement, or observed code behavior
  - Risk: Production impact if the finding remains unresolved
  - Required change: Verifiable acceptance condition
```

Only actionable findings belong in `_todo.md`.

Avoid vague findings such as:

```text
Improve error handling.
Refactor this module.
Add more tests.
```

Every finding must identify a concrete problem and a verifiable completion condition.

## 8. Review loop

Run the following loop at least twice and at most ten times.

### 8.1 Inspect the complete current codebase

At the beginning of every iteration:

1. Re-scan the repository structure.
2. Review all relevant source and configuration files.
3. Include code created or modified during previous implementation cycles.
4. Run applicable static analysis where available.
5. Run the relevant test, lint, type-check, and build commands.
6. Inspect validation failures as review evidence.

Do not limit later reviews to files modified during the previous iteration.

Each iteration must reassess the complete repository to identify:

- Remaining findings
- Incomplete fixes
- Regressions
- Newly exposed problems
- Interactions between changes

### 8.2 Run both review axes in parallel

#### Standards sub-agent prompt

Include:

- The repository structure
- The complete current codebase or access to it
- Identified application entry points and architectural boundaries
- Standards-source files
- Tooling configuration
- Validation commands and results
- The production-readiness baseline
- The complete smell baseline
- The current `_todo.md`
- The current iteration number

Use this brief:

> Review the complete current repository for production readiness.
>
> Report:
>
> 1. Every violation of a documented repository standard, citing the file and rule.
> 2. Concrete correctness, security, reliability, maintainability, testing, operability, or performance risks.
> 3. Relevant baseline code smells, identifying them explicitly as judgement calls.
> 4. Previous Standards findings that remain unresolved or partially resolved.
> 5. Regressions introduced by earlier implementation cycles.
> 6. Validation failures whose root cause is in the repository.
>
> Repository standards override the general baseline.
>
> Skip purely stylistic observations already enforced successfully by configured tooling.
>
> Review the code as a complete system, not as a change set.
>
> Return actionable, evidence-based findings suitable for `_todo.md`.
> Do not propose speculative abstractions or unrelated redesigns.
> Stay under 600 words.

#### Spec sub-agent prompt

Include:

- The repository structure
- The complete current codebase or access to it
- The authoritative specification sources
- Supporting API contracts and behavioral documentation
- Relevant test results
- The current `_todo.md`
- The current iteration number

Use this brief:

> Review the complete current repository against the supplied specification.
>
> Report:
>
> 1. Requirements that are missing.
> 2. Requirements that are only partially implemented.
> 3. Implemented behavior that contradicts the specification.
> 4. Unrequested behavior that creates material scope, security, compatibility, or maintenance risk.
> 5. Requirements that appear implemented but are behaviorally incorrect.
> 6. Previous Spec findings that remain unresolved or partially resolved.
> 7. Regressions introduced during earlier implementation cycles.
>
> Quote the relevant specification passage for every finding.
>
> Review the code as a complete system, not as a change set.
>
> Return actionable findings suitable for `_todo.md`.
> Stay under 600 words.

If no authoritative specification exists, skip the Spec sub-agent.

### 8.3 Aggregate without cross-axis reranking

Present the reports separately:

```markdown
## Standards

<Standards report>

## Spec

<Spec report or no-spec statement>
```

Do not merge or rerank findings across the two axes.

If one problem violates both a standard and the specification, preserve both findings because they represent different review dimensions.

### 8.4 Update `_todo.md`

Append the current iteration to `_todo.md`.

Add every new actionable finding as an unchecked item.

For repeated findings:

- Keep the original item.
- Leave it unchecked.
- Add a note that it remains unresolved.
- Do not create duplicate todo items.

For a clean axis, write:

```markdown
No findings.
```

### 8.5 Implement all open findings

When `_todo.md` contains unchecked findings, invoke the `implement` skill.

Provide it with:

- The complete repository
- The specification sources
- The standards sources
- Validation commands
- The complete `_todo.md`

Use this brief:

> Resolve every unchecked finding in `_todo.md`.
>
> For each finding:
>
> 1. Inspect the referenced code and surrounding system behavior.
> 2. Implement the smallest complete production-grade fix.
> 3. Preserve compatibility unless the specification requires a breaking change.
> 4. Add or update tests for changed behavior and regressions.
> 5. Run the narrowest relevant validation first.
> 6. Run broader validation after related findings are complete.
> 7. Mark the finding complete only when its acceptance condition is satisfied.
> 8. Add concise implementation and verification notes beneath the item.
>
> Do not skip findings.
> Do not hide failures by weakening or deleting tests.
> Do not suppress diagnostics without resolving their cause.
> Do not replace required behavior with a workaround.
> Avoid unrelated redesigns or speculative abstractions.
> Do not create Git commits unless explicitly requested by the user.

Completed items use this format:

```markdown
- [x] `src/parser.ts:42` — Reject empty identifiers
  - Axis: Spec
  - Category: Correctness
  - Severity: High
  - Evidence: The specification requires identifiers to be non-empty.
  - Risk: Invalid records can enter persistent storage.
  - Required change: Empty identifiers return a validation error.
  - Implemented: Added explicit validation at the input boundary.
  - Verified: Parser unit and integration tests pass.
```

### 8.6 Verify the implementation cycle

After implementation:

1. Confirm there are no unchecked findings.
2. Run the repository's relevant:
   - Tests
   - Linting
   - Formatting checks
   - Type-checking
   - Build
   - Security checks already configured in the repository
3. Record each command and result under `### Verification`.
4. If validation fails, create a new unchecked finding.
5. Invoke the `implement` skill again.
6. Continue until all findings are checked and relevant validation passes.

Do not begin the next review iteration while unchecked items remain.

## 9. Stop conditions

Stop successfully only when:

1. At least two complete review cycles have run.
2. The latest complete review found no Standards findings.
3. The latest complete review found no Spec findings, or no explicit spec exists.
4. `_todo.md` contains no unchecked findings.
5. All relevant validation passes.

Stop after iteration ten even if findings remain.

If findings remain after iteration ten:

- Preserve them in `_todo.md`.
- Do not claim that the repository is production-ready.
- Report that the maximum iteration limit was reached.
- List unresolved findings and failed validation commands.

A clean review means only that no issue was found within the performed review. Do not claim that the software is defect-free or perfectly secure.

## 10. Final report

Return:

```markdown
# Production Code Review Complete

Iterations completed: `<count>`
Result: Production review passed | Maximum iterations reached | Blocked

## Standards

Final Standards report.

## Spec

Final Spec report, or:

No explicit spec available.

## Implementation

- Findings created: `<count>`
- Findings resolved: `<count>`
- Findings remaining: `<count>`

## Verification

- `<command>` — passed/failed
- `<command>` — passed/failed

## Summary

Standards: `<finding count>` findings in the final cycle; worst remaining issue: `<issue or none>`.
Spec: `<finding count>` findings in the final cycle; worst remaining issue: `<issue, none, or no explicit spec available>`.
```

Keep Standards and Spec separate. Do not select a single overall worst finding across both axes.
