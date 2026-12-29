---
name: Review Generated Files
description: Thorough Review Of Generated Files From Feature Development
---

We have completed all implementation tasks for feature [XXX]. Before we lock the files and commit this feature to our Git history, please execute a final, holistic alignment audit on the codebase. Especially the feature [XXX].

### 1. Cross-File Integrity Review
Scan the workspace repository to identify our active source files, test suites, and core configuration roots. Analyze the implemented code elements cohesively to verify:

1. **Design Parity**: Does the final written source code perfectly mirror the properties, class structures, method definitions, and error signatures mandated in our approved `design.md`?
2. **Import Cleanliness**: Are all newly implemented modules correctly sourcing their requirements and schemas from our established lower-level leaf files and type definition modules without introducing circular dependencies, code duplication, or structural leaks?
3. **Fail-Fast / Fault-Tolerant Completeness**: Based on our global system standards, are all input validations, mathematical boundary ranges, and runtime connection fallbacks actively triggering our custom exception classes and handling failures exactly as intended?
4. **Code Efficiency & Structural Refinement**: Analyze the runtime logic, loop structures, and data handling loops within the generated modules. Identify any performance bottlenecks, unnecessary object instantiations, code duplication, or structural inconsistencies, and recommend zero-cost optimizations to make the codebase even more efficient and maintainable.
5. Make sure that everything outlined in the specs has been developed and that no shortcuts have been made in order to pass tests.

### 2. Numerical Accuracy, Determinism & Test Defensiveness
This section covers what used to be a separate per-task review — now folded in here since review happens once per feature instead of per task. Analyze the newly implemented modules from this feature to verify:

1. **Mathematical & Numerical Accuracy**: Is the low-level calculation logic completely valid, structurally sound, and free of rounding anomalies, off-by-one index offsets, or data-type degradation?
2. **Deterministic Behavior & Edge-Case Guards**: Does the execution path maintain absolute determinism across identical inputs? Does it gracefully and explicitly handle mathematical boundaries, empty arrays, extreme values, and uncalculated warmup states according to our system standards?
3. **Robust & Realistic Test Coverage**: Are the unit tests written defensively? Verify that they utilize robust input envelopes (including property-based or known-output validations) to aggressively test failure paths and boundary limits, rather than just testing the 'happy path'.
4. **Performance & Memory Efficiency**: Does the execution logic avoid unnecessary loops, memory re-allocations, or heavy object instantiations? Confirm that the code is optimized to fully protect our global performance budget during high-frequency data operations.

Since this now runs once at the end of the feature rather than after each task, pay particular attention to whether an issue introduced in an early task was silently built upon by later tasks — check the feature's task list for exactly this kind of compounding, not just the final state in isolation.

### 3. Tooling-Grounded Verification
Before relying on manual reading alone, actually run `ruff check .`, `ruff format --check .`, `lint-imports`, and `pytest --cov` for the affected paths, and use the real output as evidence in your findings rather than estimating.

### 4. Cross-Component Hand-Off & Type Consistency (against real existing code)
For every upstream/downstream dependency this feature has with ALREADY-IMPLEMENTED neighboring modules (not just what `design.md`'s Integration Matrix declared), open the actual neighboring code and confirm the hand-off still matches in practice: same field names, same types (e.g. `Decimal` vs `float`, `np.ndarray` vs pandas), same units, same nullability. A design doc can be internally consistent while the real neighboring code it now touches has since drifted — flag any such drift explicitly, don't assume the design doc is still accurate just because it was approved.

### 5. Forward-Compatibility Check
Per `spec_generation_framework.md` §9a, confirm this feature's actual implementation (not just its design) still honors what later Build Order phases depend on it for. If implementation deviated from the design in a way that narrows what a later phase will need, flag it now while it's cheap to fix.

### 6. Steering Rule Friction
If anything about this feature's rules felt ambiguous, contradictory, or unnecessarily restrictive during implementation, confirm it was logged to `.kiro/docs/steering_friction_log.md` per §9b — log it now if not.

### 7. Recommended Improvements & Changes
Independently of whether the feature passes all gates, provide a dedicated section listing concrete, actionable improvements the codebase would benefit from. Organize into three tiers:

1. **Should Fix Before Merge** — Issues that are not blocking correctness but represent meaningful quality, maintainability, or robustness gaps that are cheapest to address now (e.g., a missing edge-case test for a realistic input, dead code left behind by a refactor, a duplicated code block that could be extracted, a log message missing its domain tag, a docstring that contradicts the implementation).
2. **Should Fix Soon After Merge** — Improvements that don't justify delaying the commit but should be tracked as near-term follow-ups (e.g., a helper method that could be generalized for reuse by a later feature, a TODO left in code, a config default that works but could be better tuned, test coverage for a low-probability but valid failure path).
3. **Consider for Future** — Architectural observations, potential refactors, or ergonomic improvements that are not urgent but would pay off if the area is revisited (e.g., extracting a shared base class when a third implementation appears, adding a performance benchmark, consolidating two similar config models).

For each item, state: the file and line/method, what the current state is, what the improvement would be, and why it matters. If no items exist for a tier, explicitly state "None identified" rather than omitting the tier.

This section must always be present even when the feature is otherwise clean — a "no improvements needed" verdict with empty tiers is a valid and expected outcome for well-implemented features, but the section itself must never be skipped.

After completing this section, you MUST persist the findings to `.kiro/docs/review_backlog.md` by appending a new feature heading with all three tiers. This file is the persistent record — without it, review findings are lost when the chat session ends. Use the existing entries in that file as a format reference. Mark any items that were already resolved during this session with `[x]` and a resolution note.

Whenever you implement a fix for a backlog item — whether in the same session or a later one — you MUST update `.kiro/docs/review_backlog.md` immediately: change the item's checkbox from `- [ ]` to `- [x]` and append a bold **Resolved** note stating the date and a brief description of the solution deployed (e.g., `**Resolved: 2026-09-01, replaced boundary-expansion logic with GCD-based step refinement; added 6 unit tests.**`). This applies to items at any tier, not just the current feature's items. If a fix addresses a backlog item from an older feature, update that feature's entry in place — do not duplicate it under the current feature.

### 8. Output Requirements
Provide a structured list of any remaining blocking issues: missing edge-case unit tests, mathematical/determinism flaws, signature/type mismatches, tooling failures, hand-off/type drift, or architectural violations. These are items that MUST be resolved before the merge can proceed.

Separately, confirm whether the Section 7 recommended improvements contain any "Should Fix Before Merge" items. If yes, those must also be resolved.

If the codebase satisfies all structural constraints and has no blocking issues or "Should Fix Before Merge" items, explicitly declare the feature slice **Complete and Ready to Merge**.