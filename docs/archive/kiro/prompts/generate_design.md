---
name: Generate Design
description: Build And Specify The design.md Based On Requirements
---

Based on our approved `requirements.md` and the structural alignments we have finalized, please generate the Technical Design (`design.md`) for the current feature slice. 

To ensure the architecture strictly satisfies our workspace engineering standards, scan the repository files and explicitly incorporate the following structures:

1. **Concrete Interface & Component Signatures**: Map out the exact class layouts, method declarations, and functional type signatures required to implement the finalized requirements.
2. **Modular File Layout & Path Segregation**: Define the precise repository file paths where this logic must live. Isolate domain-specific models from our core primitives to keep our lower-level leaf modules completely un-bloated and free of circular dependencies.
3. **Adversarial Error & Validation Mechanics**: Detail the exact structural mechanics of any validation rules, mathematical handling, or data parsers required. Explicitly outline any security boundaries, boundary edge-case logic, or early-exit failure paths.
4. **Performance & Initialization Boundaries**: Scan our `system_standards.md` to identify active resource and performance budgets. Ensure the design forces heavy configuration, file reading, or parsing logic to execute EXACTLY ONCE at initialization, leaving the active runtime loop entirely clear of evaluation overhead to protect our processing thresholds.

Populate the Global System Integration Matrix by reading the ACTUAL current code of every already-implemented upstream/downstream module, not from memory or the steering docs' description of what it should do (per `spec_generation_framework.md` §2). Also complete the §9a forward-compatibility check against the Build Order table, and log any steering rule friction encountered to `.kiro/docs/steering_friction_log.md` per §9b rather than working around it.

Do not start writing the final markdown file yet. If any technical trade-offs emerge or if there are structural improvements to suggest, present your clarifying questions for my review first.

For every trade-off or design decision that has multiple viable approaches, you MUST present each option in a structured format with:
- **The options** (labeled A, B, C, etc.)
- **Pros and cons** of each option (concise, grounded in our architecture, existing code patterns, and steering rules)
- **Your recommended solution** with a clear rationale explaining why it's the best fit

Do not present bare trade-offs expecting me to evaluate them from scratch. You have full context of the codebase — use it to give an informed recommendation. I will confirm, override, or adjust.