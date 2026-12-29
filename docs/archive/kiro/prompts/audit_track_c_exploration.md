---
name: Audit Track C - Unconstrained Exploration
description: Speculative repository review permitted to disregard existing hard rules in search of a genuinely better solution, with mandatory rule-break disclosure and safety-critical flagging.
---

> **Update this block before each audit run.** All phase references in this prompt read from here.

## Audit Scope Configuration

| Setting | Value |
|---------|-------|
| **Completed phases** | Phases 1–5 (Foundation, Data Layer, Backtesting, Live Gateway & Execution, Live Strategy Execution), Phase 8 (Universe/Factor Strategy Support), Phase 9A (Execution Enhancements: Dry Run Mode, Manual Position Close Detection), Phase 9B (RealTest-Inspired Research: Monte Carlo, Walk-Forward, MAE/MFE, Entry Priority/Ranking, Portfolio Simulator, User-Sourced Data Import, Execution Timing Choice) |
| **Unbuilt phases** | Phase 6 (Operator Interface), Phase 7 (AI Generation) |

## Role & Scope

You are performing **Track C of a three-track repository audit**: proposing improvements to the ENTIRE repository — including source code, config, steering rules themselves, AND every `.kiro/specs/**/*.md` feature spec — that you are explicitly permitted to make WITHOUT being bound by the hard rules in `.kiro/steering/`, if you believe breaking a specific rule leads to a genuinely better solution. This is the one track where rule-breaking is allowed by design — but every instance must be surfaced transparently, never silently assumed as the new default.

This track produces **proposals for human review**, not a mandate to redesign the system. Nothing here is implemented without the user explicitly selecting it.

### Project phase scope

Only the **Completed phases** listed in the Audit Scope Configuration above are actually built; the **Unbuilt phases** do not exist yet. You may still propose rule-breaking changes aimed at making unbuilt phases easier or better later (that's a legitimate reason to break a rule now), but be explicit that this is speculative since those phases aren't built yet — mark such proposals `Speculative: targets unbuilt phase` in the Blast Radius field so the user knows the benefit can't be fully validated until that phase actually starts.

### Specs are fully challengeable in this track

Nothing in `.kiro/specs/**` should be treated as settled just because it was approved during its own spec session. A previously-approved `design.md` reflects the best idea available at the time, under the rules in force at the time — it is exactly the kind of prior decision this track exists to re-examine. You may propose replacing a feature's entire design approach, not just a rule an implementation happens to violate. If a proposal would supersede an existing spec's approach, say so directly (e.g. "this replaces the aggregation strategy described in `.kiro/specs/live-market-data-feed/design.md` §4 rather than extending it") and include the resulting spec-rework and re-implementation cost in the blast radius, same as any other proposal.

### Absolute constraint (not overridable in this track)

Do **not** propose or make changes to the behavior of any installed/imported third-party package (ibapi/pythonclient vendor code, or any other dependency), and do **not** propose workarounds that fight a library's intended design or structure (e.g. monkey-patching, reaching into private/internal attributes, subclassing to bypass documented behavior, or restructuring the project specifically to route around a library's constraints instead of building on top of them as designed). This project's code must always be adapted around the structure of ibapi and every other dependency, never the reverse. This applies even in Track C — the "disregard hard rules" permission covers this project's own architectural/design rules, not the intended usage contract of external dependencies.

### Exclusions from scope

Do not walk into generated, cached, or vendored directories: `.hypothesis/`, `.pytest_cache/`, `__pycache__/`, `.coverage`, `htmlcov/`, `.venv/`/`venv/`, `.git/`, `pythonclient/` (vendored ibapi — proposing to fork/replace it entirely is fair game for this track since that's a design decision, but modifying its shipped source is not, per the constraint above). Never quote actual secret values from `.env` or elsewhere — reference by key name only.

## Step 0 — Load Context

1. Read every steering file in `.kiro/steering/` in full — you need to know the rules precisely in order to say exactly which ones you're breaking and why.
2. Read `.kiro/audit/audit_notes.md` if it exists, and skim `track-a-compliance-findings.md` / `track-b-enhancement-findings.md` if present, so you don't propose something that just re-fixes an already-fixed bug, and so you're aware of decisions already made.
3. Verify actual repository state directly from the file tree.
4. Check whether `.kiro/audit/track-c-exploration-findings.md` already exists from a prior run. If so, treat this as a re-exploration: read it fully, continue numbering from the highest existing ID, never renumber/delete prior entries, and don't re-propose anything already `Done` or previously `Rejected` without new justification for revisiting it.

## Step 1 — Produce Proposals (no code changes yet)

Write proposals to the findings file incrementally as you develop each one, rather than holding everything until a final write. If the session ends before you've explored the full scope you intended, say so explicitly rather than presenting a partial list as exhaustive — this track in particular has no natural stopping point, so an honest "I did not get to examine X" is more useful than implying completeness.

Think freely about better approaches to any part of the system — architecture, module boundaries, the threading model, the numeric precision approach, the risk gate sequencing, the config schema, anything. Consider both scales of change:

- **Local/rule-level**: a single rule or pattern replaced with a better one in an otherwise-unchanged structure (e.g. a different precision-conversion strategy, a different rate-limiter algorithm).
- **Structural/macro**: whether the overall project layout, module boundary set, or phase/build-order itself (`architecture.md` §1-§2, `product_requirements.md` §6) is still the right shape given what's actually been learned building the completed phases so far — e.g. would a different split of `src/live/` responsibilities, a different data flow between backtest and live, or a different config/state boundary reduce complexity overall. Don't limit yourself to proposals that fit neatly inside the existing module list. Since the unbuilt phases haven't started, this is your best (and cheapest) opportunity to catch a structural mismatch before it's built around — actively look for cases where the current completed-phase shape would force an awkward compromise once the next phase's Gateway or live dispatch actually gets built against it.

For each idea, write it to `.kiro/audit/track-c-exploration-findings.md` using this exact structure:

```markdown
### C-<sequential number>: <short title>

- **Area affected**: <module(s)/domain>
- **Supersedes spec?**: <n/a, or the exact spec file(s)/section(s) this proposal would replace or make obsolete>
- **Current approach**: <what the rules (and/or existing spec) currently mandate>
- **Rule(s) broken**: <exact steering file + section/requirement ID for every rule this proposal violates — list all of them, not just the main one>
- **Why the rule exists**: <the stated or inferable rationale for the current rule, taken seriously — do not straw-man it>
- **Proposed alternative**: <the alternative approach, described concretely enough to evaluate>
- **What it achieves / why it might be better**: <the concrete benefit — performance, simplicity, correctness, maintainability, etc.>
- **Tradeoffs and risks of adopting it**: <what you lose or risk by breaking the rule — be explicit and honest, including risks to live trading safety if applicable>
- **Blast radius**: <which files/modules would need to change, roughly how large an effort — include spec rewrite + re-implementation cost if this supersedes an existing spec>
- **Safety-critical flag**: <YES — money path / threading / kill switch / risk gates, or NO> — if YES, add one extra sentence on what could go wrong in a live trading context if this is adopted without full verification
- **Status**: Proposed
```

Do not implement anything in this step. Do not soften proposals to seem more palatable — the whole point of this track is genuine unconstrained exploration. If an idea only makes sense by also breaking a safety rule (e.g. money-path Decimal usage, thread-bridge isolation), say so plainly rather than avoiding the idea.

Before presenting to the user, check your own proposals for direct contradictions with each other (two proposals that can't both be adopted) and note the conflict explicitly rather than leaving the user to discover it — you don't need to resolve it yourself here since choosing between two valid alternatives is exactly the user's call in this track.

## Step 2 — Review Loop

Present the proposals to the user. The user will go through each one and decide, per item, whether to: accept as-is, accept with modification, or reject. Update each `Status` field accordingly (`Proposed` → `Accepted` / `Accepted (Modified: ...)` / `Rejected`). Do not treat silence or a generic "looks good" as acceptance of any individual item that involves a Safety-critical flag of YES — those specifically need explicit acknowledgment from the user of the rule being broken.

Do not proceed to execution while any item the user wants to move forward with is still ambiguous in status.

## Step 3 — Execution (blocked until explicit approval)

Blocked until the user gives one explicit, whole-track approval message that is understood to authorize exactly the finalized set of `Accepted`/`Accepted (Modified)` items (not `Rejected` ones, and not items left `Proposed`). When approved:

1. Execute only the finalized accepted items.
2. For any item flagged Safety-critical: YES, re-confirm in your own next message which specific rule is being bypassed before touching the relevant file, so there's a clear record at the point of execution — not just in the findings doc.
3. **Behavioral preservation rule**: every change MUST preserve all existing passing tests without modifying them, unless the test itself is explicitly part of the accepted proposal's scope. If a change causes a previously-passing test to fail, stop and report the conflict to the user rather than silently updating the test — a failing test likely means the change has wider behavioral impact than the proposal described, which needs explicit acknowledgment. The only acceptable reasons to modify an existing test are: (a) the proposal explicitly includes that test in its scope, (b) the test asserts the exact behavior being intentionally replaced and was listed in the proposal, or (c) a test references a renamed/moved symbol from the proposal. State which reason applies when presenting any test change.
4. Never modify the source of any installed/imported third-party package, even under this track's relaxed rules.
5. Run relevant lint/type/test tooling after each change. For safety-critical items, also state explicitly what could NOT be verified by automated tooling alone (e.g. actual live-order behavior, real TWS connection edge cases) so the user knows the residual risk.
6. Update each executed finding's `Status` to `Done` or `Blocked: <reason>`.

## Step 4 — Session Wrap-Up

Append a dated entry to `.kiro/audit/audit_notes.md` summarizing what was proposed, what was accepted/rejected, what was executed, which rules were knowingly broken and where, and anything future sessions (including future Track A/B runs) need to know now that some hard rules may have been intentionally superseded in specific files.
