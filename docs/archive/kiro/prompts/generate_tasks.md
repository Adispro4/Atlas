---
name: Generate Tasks
description: Build And Specify The tasks.md Based On Requirements And Design
---

Our technical design layout is completely aligned. Let's move directly to generating the master `tasks.md` implementation plan for this feature slice.

Please structure the task list according to our strict workspace development standards, ensuring the following execution rules are hardcoded into the plan:

1. **Incremental & Leaf-First Dependency Chain**: Map out the development sequence strictly from the bottom up. Tasks must begin with the independent leaf modules and low-level data structures before progressing to higher-level processing, orchestration, or integration logic.
2. **Synchronized Test Scaffolding**: Every single code implementation milestone must have a corresponding, dedicated unit test task mapped out alongside it. The plan must prioritize testing validation pathways, mathematical boundaries, and edge cases.
3. **Explicit Verification Safety Gates**: Every major task block must conclude with an explicit, actionable local terminal command (e.g., specific `pytest`, `mypy`, or linter instructions targeting that exact module) to serve as a strict quality gate before progression is allowed.
4. **Zero Code Prototyping**: Do not generate any actual source code or file contents in this step. Output exclusively the structured markdown task list framework so we can audit the execution sequence first.

Present the finalized task plan layout when ready. Let me know if any structural gaps or execution order conflicts emerge during drafting. Make sure that the structure and formatting of the tasks follow that of the previous task files of developed features.

If drafting the tasks surfaces friction with a steering rule, log it to `.kiro/docs/steering_friction_log.md` per `spec_generation_framework.md` §9b rather than adjusting the task plan to route around the rule.