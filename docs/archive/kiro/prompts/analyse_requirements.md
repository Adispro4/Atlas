---
name: Analyse Requirements
description: Thorough Audit Of Generated requirements.md
---

Before we generate the Technical Design or Task List, let's run a rigorous, standalone Analysis Phase on the new `requirements.md` file. 

Please scan our active workspace repositories and steering files (such as `system_standards.md` or equivalent project guidelines) to automatically identify our system's performance budgets, security rules, and fail-fast criteria. 

Using that extracted context, audit these new requirements and flag:

1. **Security & Validation Gaps**: Does this requirement set account for malicious workarounds, bypass vectors, or dynamic injection attempts that violate our global security rules?
2. **Performance Hotspots**: Does the specified requirement logic introduce any systemic overhead, heavy loops, or latency threats that threaten our project's (hard) performance budgets or execution constraints?
3. **Fail-Fast Consistency**: Are all edge cases and malformed inputs explicitly configured to trigger an immediate, un-compromised fail-fast error rather than a soft fallback or silent failure according to our system standards?
OR 3. **Fail-Fast Consistency**: Are all edge cases and malformed inputs explicitly configured to trigger an immediate, un-compromised fail-fast error rather than a soft fallback or silent failure according to our system standards?

Provide your structured analysis findings and actionable recommendations based strictly on our workspace context. Once reviewed, we will give the green light to generate the Technical Design.

If any of the applicable steering rules feel ambiguous, contradictory, or stale during this analysis, log it to `.kiro/docs/steering_friction_log.md` per `spec_generation_framework.md` §9b rather than reinterpreting or working around it — continue applying the rule as written for this feature.