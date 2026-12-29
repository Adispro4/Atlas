---
name: Start Task Building Session
description: Give Context To Session And Define Scope Of Task Development
---

We are initiating a fresh development session to implement the next sequential phase of our project. Do not rely on memory from past chat sessions. Instead, execute a full scan of the workspace repository to ingest our current architecture.

### 1. Active Scope
Our target for this session is to identify, implement, and verify the next uncompleted section of our master `tasks.md` plan. Scan the `tasks.md` file to locate the exact milestone section we are starting.

### 2. Workspace Anchors (Source of Truth)
Before generating any new text or code, scan the repository and thoroughly analyze these specific areas to perfectly align with our project's exact state:
- All global steering guidelines and code standards repositories (e.g., your `.kiro/steering/` directory or equivalent standards files). Pay close attention to our strict architectural boundaries, pattern rules, and performance budgets.
- All core package foundations, established semantic type modules, leaf units, and centralized exception hierarchies that have already been implemented in the codebase.
- The finalized spec files (`requirements.md` and `design.md`) tied to this active feature scope.

### 3. Execution Constraints
To preserve our established development standards, you must adhere strictly to these three rules during this session:
1. **Strict Core Error & Flow Logic**: All system initializations, parameter validations, and structural checks must tightly integrate with our established exception models. If boundaries or configurations are violated, the system must crash instantly or abort operations according to our project's architectural error policies. No soft defaults or silent failures.
2. **Micro-Slice Workflow**: Do not write the code for the entire section at once. Provide the complete source code for ONE task file at a time, followed immediately by its corresponding unit test suite.
3. **Verification Gates**: Every code generation task must be accompanied by explicit verification parameters (such as the precise local terminal testing, type-checking, or linting commands) to run locally before moving forward.

Please confirm that you have successfully scanned the workspace, located the next segment of the task list, and are ready to present the requirements or design adjustments for our next step. Do not start making changes until you have confirmed with me that you have understood the task. Only output a summary of what you have found and do not start developing any of the tasks until I say which one to do.

As part of this scan, also check `.kiro/docs/steering_friction_log.md` for any open entries relevant to this feature's scope, and note them in your summary rather than silently ignoring them.