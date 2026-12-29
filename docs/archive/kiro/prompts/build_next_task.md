---
name: Build Following Task
description: Give Instruction To Build The Next Task From A tasks.md Section
---

Task {{PREVIOUS_TASK_NUMBER}} is fully complete, tested, and verified. We are moving directly to Task {{NEXT_TASK_NUMBER}} using the exact same workflow.

Please adhere strictly to the following execution constraints for this milestone:
1. **Context Retention**: Strictly build upon the functions, models, and tests we just verified in the previous step. Maintain absolute naming and import consistency.
2. **Fail-Fast Integrity**: Ensure all newly introduced execution blocks tightly integrate with our strict validation boundaries and error-handling policies. No silent or permissive fail-softs.
3. **Zero Code Stubbing**: All source files and test suites must be written out in full with strict type annotations. Do not truncate the output or use `pass` blocks.
4. **Interactive Verification**: Include the precise local terminal commands at the very end of your response so I can run `pytest`, `mypy`, or linter verification gates immediately.
5. **Task Log Update**: Mark Task {{TASK_NUMBER}} as completed (`- [x]`) once all the code has been generated and passed all of the tests successfully.
6. **Task Development**: Only complete the task I specify in the prompt and DO NOT jump ahead and do anymore than told.
7. **Real Hand-Off Verification**: If this task's code calls or is called by any already-implemented module, verify the actual current signature/types on both sides match — don't rely on the design doc if the real code has since diverged.
8. **Behavioral Preservation**: New code MUST NOT break any existing passing test. If an existing test fails because of your changes, that is a signal you are changing existing behavior — stop and report it rather than silently updating the test. The only reasons to touch an existing test are: the task explicitly requires it, or a test references a symbol you have renamed/moved as part of this task.
9. **Friction Logging**: If a steering rule creates ambiguity or friction while implementing this task, log it to `.kiro/docs/steering_friction_log.md` per `spec_generation_framework.md` §9b. Never disregard or work around the rule — comply with it as written and log the friction separately.

Specify the target file paths clearly for each block and present the code when ready.