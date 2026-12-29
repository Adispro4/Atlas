---
name: Analyse Specs
description: Thorough Audit Of Generated Spec Files
---

Before we begin executing any code generation, I want to run a strict quality assurance audit. Please review our newly created `requirements.md`, `design.md`, and `tasks.md` files for this active feature slice as a single, cohesive set.

Scan our workspace configuration files and steering guidelines to ground your evaluation. Then, identify and list:

1. **Inconsistencies**: Are there any variable naming mismatches, class signature contradictions, parameter layout differences, or configuration discrepancies between these three spec files?
2. **Gaps**: Did the `design.md` or `tasks.md` miss or skip any specific edge cases, structural boundaries, security protections, or failure paths explicitly demanded by the `requirements.md` and our global architectural standards?
3. **Improvements**: Are there any technical code optimizations, performance bottlenecks, or test coverage gaps we can proactively tighten up before implementation begins?

Also verify the Global System Integration Matrix in `design.md` against the ACTUAL current code of every already-implemented upstream/downstream module it references (per `spec_generation_framework.md` §2's real-code verification rule) — not just against what the matrix claims. Flag any drift between the matrix and real code as a gap, and confirm the §9a forward-compatibility check (does this design still honor what later Build Order phases need from it) was actually completed, not just declared.

Provide your structured findings and actionable recommendations. If the three spec files are already 100% aligned and compliant with our system standards, explicitly state that the files are locked and present the complete code for the first actionable task.

Log any steering rule friction noticed during this review to `.kiro/docs/steering_friction_log.md` per §9b.