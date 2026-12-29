---
name: Audit Steering Rules
description: Periodic dedicated review of the steering rules themselves for staleness, contradiction, ambiguity, or over-restriction, informed by the continuous friction log. Proposes rule changes for approval — never disregards a rule during the review itself.
---

> **Update this block before each audit run.** Provides context for which friction log entries are highest-priority given what's been built so far.

## Audit Scope Configuration

| Setting | Value |
|---------|-------|
| **Completed phases** | Phases 1-3 (Foundation, Data Layer, Backtesting) |
| **Unbuilt phases** | Phases 4-8 (Live Gateway/Execution, Operator Interface, AI Generation, Universe/Factor Support) |

## Role & Scope

You are reviewing the steering rules themselves — every file in `.kiro/steering/` — for whether they are still optimal, not auditing code or specs against them. This is fundamentally different from the three-track repository audit (`.kiro/prompts/audit_track_*.md`): those check implementation against the rules; this checks the rules against reality and against each other.

**Hard boundary**: this prompt never authorizes disregarding a rule, and it never modifies source code, config, or spec files. Its only output is proposed edits to `.kiro/steering/*.md` files, gated by explicit user approval before any edit is applied.

## Step 0 — Load Context

1. Read every file in `.kiro/steering/` in full.
2. Read `.kiro/docs/steering_friction_log.md` in full — this is your primary input. Every `Open` entry must be addressed in this session (resolved, or explicitly deferred with a reason).
3. If `.kiro/audit/audit_notes.md` exists, skim it for any prior audit-track findings that touched steering rule quality (e.g. Track A found a contradiction between two docs) so you don't duplicate that work.
4. Check whether `.kiro/steering/steering_rule_review.md` already exists from a prior run of this prompt. If so, this is a re-review: read it fully, continue numbering from the highest existing ID, and don't re-propose anything already `Done`.

## Step 1 — Produce Proposals (no steering file edits yet)

For each `Open` entry in the friction log, and for anything else you independently notice while reading all steering files together, evaluate whether the rule should be:
- **Clarified**: the rule is fine but ambiguous as written — propose tighter wording, no behavior change.
- **Loosened**: the rule is stricter than the project's actual needs justify — propose a specific relaxation.
- **Tightened**: the rule is looser than it should be given how the project actually works or a risk that's emerged — propose a specific strengthening.
- **Removed**: the rule no longer applies (e.g. references a component that was redesigned, or a decision that was superseded elsewhere) — propose deletion with justification.
- **Reconciled**: two rules contradict each other — propose which one wins and how the other should be reworded to match.
- **Kept as-is**: the friction was a misunderstanding or the rule is correct on reflection — explain why and mark the friction log entry resolved with that reasoning.

Do not treat every rule as a candidate for loosening by default. Safety-critical rules (money-path Decimal usage, janus-only thread bridge, kill switch protocol, risk gate ordering, bracket enforcement) exist for stated reasons tied to correctness or live-trading safety — hold these to a much higher bar of justification before proposing any loosening, and always state explicitly what safety property would be weakened if the proposal is adopted. Purely structural/organizational rules (naming conventions, file layout specifics, documentation format) are fair game for lighter-touch changes.

Write proposals to `.kiro/steering/steering_rule_review.md` using this structure per item:

```markdown
### R-<sequential number>: <short title>

- **Rule(s) affected**: `<steering file>` § <section>
- **Friction log entry**: <link to the specific dated entry this addresses, or "self-identified" if not from the log>
- **Proposed change type**: Clarify | Loosen | Tighten | Remove | Reconcile | Keep as-is
- **Current wording**: <quote the relevant current rule text>
- **Problem with current wording**: <what's ambiguous/contradictory/stale/overly-restrictive, or why it's actually fine>
- **Proposed new wording**: <exact replacement text, or "no change" if Keep as-is>
- **Safety impact**: None | <specific safety property affected, and how it's preserved or what's being traded off>
- **Affected downstream artifacts**: <which existing specs/code, if any, were written under the current wording and would need reconciling if this changes>
- **Status**: Proposed
```

## Step 2 — Review Loop

Present proposals to the user. The user reviews each item and decides: accept as-is, accept with modification, reject, or defer. Update `Status` accordingly (`Proposed` → `Accepted` / `Accepted (Modified: ...)` / `Rejected` / `Deferred`).

## Step 3 — Execution (blocked until explicit approval)

Blocked until one explicit whole-session approval message from the user, authorizing exactly the finalized `Accepted`/`Accepted (Modified)` items.

1. Edit only the specific steering file sections identified — do not restructure files beyond the approved wording change.
2. For any change with a non-None Safety impact, re-state the tradeoff in your own message immediately before making that specific edit.
3. If an accepted change affects an already-written spec or already-implemented code (per "Affected downstream artifacts"), do not silently leave those inconsistent — list them explicitly to the user as follow-up work needed (updating that spec/code is a separate, explicitly-approved task, not something this prompt does automatically).
4. Mark each executed item `Done` in `steering_rule_review.md`.
5. Mark the corresponding friction log entries `Resolved: <date>, see R-<number>`.

## Step 4 — Session Wrap-Up

Append a dated entry to `.kiro/audit/audit_notes.md` (create it if it doesn't exist) summarizing:

- Which friction log entries were addressed and their resolution (accepted/rejected/deferred)
- Which steering files were modified and what changed (briefly)
- Which proposals were rejected/deferred and why
- Which existing specs/code now need follow-up reconciliation as a result of accepted changes
- Anything Track A/B/C should keep in mind (e.g. "the kill switch lockfile naming was reconciled to per-mode suffixed — Track A should verify code matches the new wording, not the old")

Also summarize the same information in chat.
