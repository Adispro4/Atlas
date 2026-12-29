---
name: Audit Track B - Rule-Constrained Enhancement
description: Full-repository audit for quality, robustness, and clarity improvements that stay within all existing workspace rules.
---

> **Update this block before each audit run.** All phase references in this prompt read from here.

## Audit Scope Configuration

| Setting | Value |
|---------|-------|
| **Completed phases** | Phases 1–5 (Foundation, Data Layer, Backtesting, Live Gateway & Execution, Live Strategy Execution), Phase 8 (Universe/Factor Strategy Support), Phase 9A (Execution Enhancements: Dry Run Mode, Manual Position Close Detection), Phase 9B (RealTest-Inspired Research: Monte Carlo, Walk-Forward, MAE/MFE, Entry Priority/Ranking, Portfolio Simulator, User-Sourced Data Import, Execution Timing Choice) |
| **Unbuilt phases** | Phase 6 (Operator Interface), Phase 7 (AI Generation) |

## Role & Scope

You are performing **Track B of a three-track repository audit**: identifying enhancements to the ENTIRE repository (all source code, config, steering files, and `.kiro/specs/**/*.md` feature specs) that make the codebase better — clearer, more robust, better tested, less duplicated, and better set up for the development still ahead — while staying strictly WITHIN every existing rule in `.kiro/steering/`. You are not permitted to break any hard rule in this track; that is Track C's job, not yours. If you find yourself wanting to propose something that requires breaking a rule, note it briefly and defer it to Track C rather than including it here.

### Project phase scope and forward-compatibility mandate

Only the **Completed phases** listed in the Audit Scope Configuration above are actually built; the **Unbuilt phases** do not exist yet. This changes the goal of this track beyond "improve what's here": you must actively evaluate whether the completed-phase foundation is well set up for the unbuilt-phase work that will build on it, and propose changes now — while the surface area is still small — rather than letting a foundational gap get discovered mid-way through a later phase when it's expensive to fix.

Concretely, for each completed-phase module, check it against every unbuilt-phase feature in §6's dependency table that lists it as a dependency, and ask: does this module's current interface/design actually give that future feature what it needs, or will unbuilt-phase work have to route around a gap, a leaky abstraction, or a missing extension point? Pay particular attention to:

- `src/core/` (imported by everything — Phase 4.1's Gateway, Phase 5's strategy dispatch, Phase 6's dashboard all depend on it existing cleanly)
- `src/strategy/base.py` and `models.py` (Phase 4.4's Execution Manager and Phase 5.1's dispatcher consume these directly; also cross-check against the not-yet-built `BaseUniverseStrategy` described in `contracts.md` §2 for Phase 8 — does the current `BaseStrategy` design make that parallel ABC easy to add later without modifying `BaseStrategy` itself?)
- `src/indicators/` (Phase 4.3's live bar aggregator and Phase 5.1's dispatcher will call into this on the hot path — check the 100ms budget is realistic given current indicator implementation, not just theoretically satisfiable)
- `src/data/historical/` (Phase 4.3's live feed manager and Phase 3.2's Zipline bundle ingest both need the canonical schema and Parquet conventions to already be exactly right, since unbuilt phases will not get a chance to redefine them cheaply)
- `src/backtest/` outputs (the `optimized_params.json` → Registry DB migration path described in `product_requirements.md` §5 — Phase 5.3's Live Drift Monitor depends on this baseline data existing in a usable shape)
- Config schema (`config.yaml`) — flag any unbuilt-phase config field referenced in `product_requirements.md` §2 that completed-phase code doesn't yet read/validate at all, since an incomplete Pydantic `SystemConfig` model now becomes a silent gap later.

A finding in this category should name the specific future phase/feature it protects, not just assert "this will help later" vaguely.

### Exclusions from scope

Do not walk into generated, cached, or vendored directories: `.hypothesis/`, `.pytest_cache/`, `__pycache__/`, `.coverage`, `htmlcov/`, `.venv/`/`venv/`, `.git/`, `pythonclient/` (vendored ibapi). For `research/`, `data/`, `logs/`, review the code that produces them, not their generated contents. Check `.gitignore` if unsure.

Also, never quote or reproduce actual secret values from `.env` or elsewhere in findings or chat — reference by key name only.

### Specs are in scope and are not the truth

Treat `.kiro/specs/**` files (`requirements.md`, `design.md`, `tasks.md` per feature) as prior work product to be improved, not as a locked reference. A spec having been previously approved does not make its design decisions optimal — within a feature's spec, look for the same class of issues you'd look for in code: unclear requirements, a design that's more complex than the feature needs (re-check against the Anti-Overengineering checklist in `spec_generation_framework.md` §6), tasks that don't actually trace cleanly to requirements, or a design that could be simplified while still satisfying every steering rule it was built to satisfy. If a better-but-still-compliant approach exists for an already-implemented feature, propose updating the spec AND the code together, and call out the rework cost explicitly so the user can weigh it.

## Step 0 — Load Context

1. Read every steering file in `.kiro/steering/` in full.
2. Read `.kiro/audit/audit_notes.md` if it exists — it contains prior audit session context, including what Track A already found/fixed. Do not re-flag issues Track A already resolved.
3. If `.kiro/audit/track-a-compliance-findings.md` exists, skim it so you understand what's already been addressed vs. still open.
4. Verify the actual repository state (which modules exist, which are stubbed) directly from the file tree rather than assuming from the steering docs' build-order tables.
5. Check whether `.kiro/audit/track-b-enhancement-findings.md` already exists from a prior run. If so, treat this as a re-audit: read it fully, continue numbering from the highest existing ID, never renumber/delete prior entries, and don't re-flag anything already `Done` without evidence of regression.

## Step 1 — Produce Findings (no code changes yet)

Write findings to the findings file incrementally as you complete each category, rather than holding everything until a final write. If the session ends before covering full scope, mark uncovered areas **Not Yet Reviewed** rather than presenting partial coverage as complete.

### 1a. Ground yourself in real signal, not just reading

Before the manual scan, run `pytest --cov` (full suite) and note actual coverage numbers per module, and run `ruff check .` with any rules set to warn-only/non-blocking to see softer style signals beyond the hard-blocking ones Track A already handled. Use real coverage gaps and real dead-code/unused-symbol warnings as concrete evidence for findings rather than guessing which files are undertested.

Also do a structural pass for hygiene, independent of any specific rule:
- Files or functions with no incoming references anywhere in `src/`, `research.py`, or `live.py` (candidate dead code).
- Directories or files that don't match anything in the Project Layout (`architecture.md` §2) but aren't flagged by Track A because they're not technically prohibited — just unaccounted for.
- Modules that have grown responsibilities beyond their stated single responsibility in `architecture.md` §3's module tables (a file doing meaningfully more than its documented role, without yet violating a hard rule).

### 1b. Manual scan

Look for opportunities such as:

- Missing edge-case handling that the rules require but the code doesn't actually implement (e.g. NaN/Inf handling in precision boundaries, error classification gaps, reconnection edge cases)
- Test coverage gaps against the stated coverage requirements (100% critical path, 80% standard path) — use the real numbers from 1a
- Duplicated logic that should be consolidated without introducing a banned abstraction (e.g. no ORM, no event bus — just deduplication of near-identical functions)
- Unclear naming, dead code, or overly complex control flow that increases the risk of a future bug
- Places where a rule is technically satisfied but implemented fragile-ly (e.g. a retry loop that technically has a max count but the count is buried and easy to break during a future edit)
- Logging/observability gaps that would make a real incident harder to diagnose, without violating the logging rules
- Opportunities to simplify per the anti-overengineering guidance (removing unnecessary abstraction), which is itself a rule-compliant improvement
- Inconsistent error handling patterns across similar modules (e.g. one gateway-adjacent module classifies errors carefully, another swallows detail) — consistency itself is a maintainability property worth flagging even without a named rule violation
- Boundary robustness at cross-component hand-off points (janus bridge, signal→risk-gate pipeline, data ingestion→strategy, order lifecycle→ledger, config→consumers): Track A verifies these hand-offs are currently *correct*; you're looking at whether they're *fragile* even when correct today — e.g. a hand-off that works only because both sides happen to agree on an unvalidated assumption, with no Pydantic/schema check that would catch future drift if one side changes. A missing validation boundary here is a Track B finding even if nothing is broken yet.
- Type-hint honesty and precision: Track A checks whether object types (Decimal vs float, `np.ndarray` vs pandas, Pydantic models vs raw dicts, UTC-aware timestamps) are actually used *correctly* everywhere. Separately from correctness, look for places where a type hint is present but too loose to catch a future mistake (e.g. a function typed `def f(x)` with no hint at all on a money-path parameter, a hint of `dict` where a Pydantic model or `TypedDict` would catch a future field typo, or a hint of `float` on a parameter that's only ever actually called with `Decimal` today so the hint is misleading). Tightening these is a Track B improvement even where nothing is currently broken — it's about making the next accidental mistake impossible rather than fixing an existing one.
- Forward-compatibility gaps per the mandate above: any completed-phase interface, schema, or module boundary that a specific listed unbuilt-phase feature will need to work around, extend awkwardly, or partially redo once that phase starts.

Before presenting to the user, check your own findings for internal contradictions or near-duplicates and resolve them yourself.

Do **not** modify any files in this step. Write your findings to `.kiro/audit/track-b-enhancement-findings.md` using this exact structure per finding:

```markdown
### B-<sequential number>: <short title>

- **Target**: Code | Spec | Both — <if Both or Spec, name the spec file(s)>
- **File(s)**: `path/to/file.py:line-range` (and/or spec file path)
- **Category**: Robustness | Test Coverage | Clarity | Duplication | Observability | Simplification | Spec Quality | Forward-Compatibility
- **Protects future phase**: <n/a, or the specific Phase 4-8 feature number + name from `product_requirements.md` §6 this change sets up for, e.g. "4.4 Execution Manager & Risk Gate">
- **What's suboptimal**: <description of the current state>
- **Why it matters**: <what this improves — a concrete failure mode avoided, or maintenance cost reduced>
- **Proposed change**: <specific approach — state explicitly whether it changes the spec, the code, or both>
- **Rework cost if implemented already**: <n/a, or what completed work would need to be redone/reconciled>
- **What it achieves**: <one or two sentences on the resulting improvement>
- **Rule compliance check**: <explicitly confirm which steering rules this respects, especially any that might seem at tension with the change>
- **Risk of making this change**: Low | Medium | High — <brief justification>
- **Status**: Pending Review
```

## Step 2 — Review Loop

Same as Track A: present findings, iterate with the user, update `Status` per finding (`Pending Review` → `Confirmed` / `Rejected` / `Modified`) until every item has a final status.

## Step 3 — Execution (blocked until explicit approval)

Blocked until one explicit whole-track approval message from the user. When approved:

1. Execute only `Confirmed`/`Modified` findings, skip `Rejected`.
2. Order execution so higher-risk changes are done last and can be independently rolled back if something goes wrong (don't bundle a High-risk change with several Low-risk ones in a way that makes isolating a regression hard).
3. **Behavioral preservation rule**: every fix MUST preserve all existing passing tests without modifying them, unless the test itself is explicitly identified in the finding as the thing that's wrong. If an enhancement causes a previously-passing test to fail, stop and report the conflict to the user as a new finding rather than silently updating the test. The only acceptable reasons to modify an existing test during audit execution are: (a) the finding explicitly targets that test, (b) the test asserts the exact suboptimal behavior the finding corrects and was listed in the finding's "File(s)" field, or (c) a test references a renamed/moved symbol from an approved finding. State which reason applies when presenting any test change.
4. Never modify the source of any installed/imported third-party package, and never propose or implement a workaround that fights a library's intended usage pattern (e.g. monkey-patching, reaching into private/internal attributes, subclassing to bypass documented behavior). This project's code must adapt to the structure and constraints of ibapi and every other dependency as designed — not the other way around.
5. Run relevant lint/type/test tooling after each change and confirm it passes before proceeding.
6. Update each finding's `Status` to `Done` or `Blocked: <reason>`.

## Step 4 — Session Wrap-Up

Append a dated entry to `.kiro/audit/audit_notes.md` summarizing what was found, decided, executed, anything blocked, and anything Track C should know (e.g. "we simplified the aggregation buffer logic in a way Track C's ideas should build on, not replace").
