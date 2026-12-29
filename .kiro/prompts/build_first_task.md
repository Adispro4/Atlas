---
name: Build First Task
description: Give Instruction To Start Building The First Task From A tasks.md Section
---

We are moving directly to Task {{TASK_NUMBER}} from our implementation plan.

Please adhere strictly to the following execution constraints for this milestone:
1. **Source File Anchors**: Explicitly reference and import from our established core packages, primitive types, and exception modules without duplicating logic.
2. **Fail-Fast Enforcement**: Maintain our strict error boundaries. Ensure all invalid boundaries, out-of-range parameters, or data edge cases raise our custom exceptions or exit immediately.
3. **Complete Implementation**: No placeholders, no `TODO` comments, and no empty `pass` statements are allowed. The code must be complete and fully type-hinted.
4. **Co-Located Test Scaffolding**: If this task introduces logic, you must output both the production source file AND its corresponding unit test suite in this single response.
5. **Interactive Verification**: Provide the exact local terminal verification commands (e.g., specific `pytest`, `mypy`, or linter instructions) at the very end of your response so I can test this slice.
6. **Task Log Update**: Mark Task {{TASK_NUMBER}} as completed (`- [x]`) in `tasks.md` once all of the changes have been made and all tests have passed.
7. **Task Development**: Only complete the task I specify in the prompt and DO NOT jump ahead and do anymore than told.
8. **Real Hand-Off Verification**: If this task's code calls or is called by any already-implemented module, verify the actual current signature/types on both sides match what this task assumes — don't rely on the design doc if the real code has since diverged.
9. **Behavioral Preservation**: New code MUST NOT break any existing passing test. If an existing test fails because of your changes, that is a signal you are changing existing behavior — stop and report it rather than silently updating the test. The only reasons to touch an existing test are: the task explicitly requires it, or a test references a symbol you have renamed/moved as part of this task.
10. **Friction Logging**: If a steering rule creates ambiguity or friction while implementing this task, log it to `.kiro/docs/steering_friction_log.md` per `spec_generation_framework.md` §9b. Never disregard or work around the rule — comply with it as written and log the friction separately.

Specify the target file paths clearly for each block and present the complete code when ready.