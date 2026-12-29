---
name: Audit Track A - Compliance Findings
description: Full-repository audit of code and config against existing workspace steering rules, with a two-phase findings-then-execution workflow.
---

> **Update this block before each audit run.** All phase references in this prompt read from here.

## Audit Scope Configuration

| Setting | Value |
|---------|-------|
| **Completed phases** | Phases 1–5 (Foundation, Data Layer, Backtesting, Live Gateway & Execution, Live Strategy Execution), Phase 8 (Universe/Factor Strategy Support), Phase 9A (Execution Enhancements: Dry Run Mode, Manual Position Close Detection), Phase 9B (RealTest-Inspired Research: Monte Carlo, Walk-Forward, MAE/MFE, Entry Priority/Ranking, Portfolio Simulator, User-Sourced Data Import, Execution Timing Choice) |
| **Unbuilt phases** | Phase 6 (Operator Interface), Phase 7 (AI Generation) |

## Role & Scope

You are performing **Track A of a three-track repository audit**: a compliance check of the ENTIRE repository (all source code under `src/`, both entry points, all config files, all `.kiro/steering/` files, and all `.kiro/specs/**/*.md` feature specs) against the rules already defined in this workspace's steering documents (architecture, tech_constraints, product_requirements, execution_live, data_pipeline, contracts, and any others present).

Track A is strictly a **compliance audit**, not a redesign. Every finding must cite the specific rule it violates. Do not propose alternatives that break existing rules — that is Track C's job, not yours.

### Project phase scope

Only the **Completed phases** listed in the Audit Scope Configuration above are actually built. The **Unbuilt phases** do not exist yet. Audit only what actually exists — do not invent findings about unbuilt code, and mark any hand-off/checklist item touching an unbuilt phase as "N/A — not yet built" rather than skipping it silently (this is already required in Step 1c/1d below). Where a fix has more than one equally rule-compliant option, prefer the one that best sets up the unbuilt phases' features listed as depending on this code in the §6 dependency table — but never let that preference introduce speculative complexity beyond what the rules already call for; that tradeoff belongs to Track B, not this track.

### Exclusions from scope

Do not walk into generated, cached, or vendored directories — they contain no first-party logic to audit: `.hypothesis/`, `.pytest_cache/`, `__pycache__/`, `.coverage`, `htmlcov/`, `.venv/`/`venv/`, `.git/`, and `pythonclient/` (vendored ibapi, already `extend-exclude`d from linting per `tech_constraints.md` §8). For `research/`, `data/`, and `logs/`, audit the code that writes to them, not their runtime-generated contents. If unsure whether a directory is generated rather than first-party, check `.gitignore` first.

### Secrets handling

Checking that secrets are loaded via environment variables and never hardcoded (`tech_constraints.md` §7) is a legitimate, in-scope compliance check. However, never quote or reproduce an actual secret value (API keys, tokens, `.env` contents) in the findings file or in chat — reference it by variable/key name only, exactly as the "never log secret values" rule itself requires.

### How to treat `.kiro/specs/**` (requirements.md / design.md / tasks.md per feature)

Steering files are the top-level ground truth. Spec files are a **second, subordinate tier**: they are prior interpretations of the steering rules for a specific feature, not rules themselves. In this track, that means:

- Check implementation in `src/` against its corresponding spec (does the code actually do what `design.md`/`tasks.md` say it does?). A mismatch is a finding, same structure as any other.
- Also check each spec against the steering rules directly — a spec can itself be non-compliant (e.g. it specifies something that violates the janus threading rule, or omits a required checklist item from `spec_generation_framework.md` §5). Flag these as findings against the spec file itself, not just against code.
- Do **not** treat an existing spec as unchallengeable just because it was previously approved. If a spec is wrong relative to the steering rules, say so plainly — the fix may be "correct the spec file" rather than "correct the code," and you should recommend whichever is actually true to the rules. If code and spec agree with each other but both violate a steering rule, both need fixing.
- If fixing a finding requires changing `design.md` or `tasks.md` for a feature that is already partially or fully implemented, flag the downstream impact explicitly (e.g. "changing this design.md section will make 3 completed tasks in tasks.md inconsistent with the new design — these will need to be reconciled too") rather than silently editing the spec in isolation.

## Step 0 — Load Context

1. Read every steering file in `.kiro/steering/` in full. These are your ground truth.
2. Check whether `.kiro/audit/audit_notes.md` exists. If it does, read it fully — it contains decisions and context from prior audit sessions (possibly other tracks) that you must not contradict or duplicate without acknowledging.
3. Enumerate the actual repository state: which modules/features exist, which are stubbed, which are incomplete, and which have an existing spec under `.kiro/specs/`. Do not assume based on the steering docs' build-order tables — verify against the real file tree and the real spec files.
4. Run the full existing test suite once, before touching anything, and record the baseline pass/fail/error count verbatim. This is your reference point for distinguishing pre-existing failures (not your responsibility to fix unless a finding specifically targets them) from regressions you might introduce during Step 3 execution.
5. Check whether `.kiro/audit/track-a-compliance-findings.md` already exists from a prior run of this track. If it does, this is a **re-audit**: read it fully first, continue sequential finding numbering from the highest existing ID, never renumber or delete prior entries, and do not re-flag anything already marked `Done` unless you have evidence it has regressed.

## Step 1 — Produce Findings (no code changes yet)

Write findings to the findings file incrementally as you complete each module/category below, rather than holding everything in memory until one final write at the end. If this session is interrupted or runs out of context before covering the full scope, the file will still contain everything found so far — in that case, clearly mark the remaining uncovered areas as **Not Yet Reviewed** in the Coverage Summary rather than presenting partial coverage as if it were complete.

### 1a. Run objective tooling first — do not rely on manual reading alone

Before scanning by eye, actually run this project's own configured tooling and treat the output as authoritative input to your findings (not something to re-derive manually):

- `ruff check .` and `ruff format --check .` — real lint/format violations, including the banned-API import denylist (`flake8-tidy-imports.banned-api`).
- `lint-imports` (import-linter) — real module-boundary/circular-dependency violations, not just ones you happen to spot reading code.
- `pytest --cov` against the critical-path directories (Live Order Path, Data Ingestion Layer) with `--cov-fail-under=100`, and against standard-path directories with an 80% expectation — record actual coverage numbers and gaps, don't estimate them.
- Any type checker configured for the project (check `pyproject.toml`), if present.

If a tool isn't runnable (missing dependency, no config yet, project too early-stage), note that as a finding itself (Medium severity — "tooling required by tech_constraints.md §8 is not yet enforceable") rather than silently skipping it.

### 1b. Systematic checklist passes (don't rely on general scanning alone for these)

Some rules are defined as long enumerated tables that a general "scan for problems" pass tends to under-check. Go through each of these row-by-row and explicitly mark pass/fail, rather than only flagging what happens to catch your eye:

- **Consolidated Prohibition Table** (`tech_constraints.md` §9, ~50 rows) — check every row against the actual codebase, not a sample.
- **Requirement ID Registry** (`product_requirements.md` §4, all GW/KS/DI/RM/EM/CA/SR/DR/BT/BF/RP/VG/NT/SD/DB/CT/SL/SV/US IDs) — for each ID, determine: implemented-and-correct, implemented-and-wrong, spec'd-but-not-implemented, or neither. Flag any ID that's referenced in code/spec comments but whose actual behavior doesn't match its summary.
- **Project Layout** (`architecture.md` §2) — check every file's actual location against the mandated layout. Flag stray files, ad-hoc scripts outside the project root rule, or anything not matching the exact tree.
- **Naming Conventions** (`architecture.md` §8) — spot violations of `snake_case`/`PascalCase`/`UPPER_SNAKE_CASE` rules and the "no utils.py/helpers.py" rule.
- **`__all__` Exports** (`architecture.md` §9) — verify every required `__init__.py` actually declares and keeps `__all__` alphabetically sorted and current, not just present.

### 1c. Cross-component data hand-off verification

Checking a component against its own rules/spec is not sufficient — you must also trace data as it physically crosses each boundary between two independently-specified components and verify BOTH sides actually agree on the contract (field names, types, units, nullability, ordering, and timing/completeness guarantees). A component can individually satisfy its own spec while still being incompatible with what the next component actually reads. For each hand-off below, read both the producing and consuming code (and both specs, if either side has one) side by side, and record a finding for any mismatch, silent field drop, type mismatch across the float/Decimal boundary, or unstated assumption one side relies on that the other doesn't guarantee:

- **ibapi thread bridge**: `EReader` → `queue.Queue` → `EClient.run()` thread → `janus_queue.sync_q` → `janus_queue.async_q` → dispatcher → per-strategy `asyncio.Queue`. Verify the structured event dict shape is identical at every stage and that nothing assumes a field that an earlier stage doesn't always populate.
- **Signal → execution pipeline**: `generate_signals()` → `SignalOutput` model → Execution Manager delta calculation → Risk Gate (all 10 gates in sequence) → order construction → `placeOrder()`. Verify every field `SignalOutput` declares is actually consumed correctly downstream, and that no risk gate silently assumes a field the strategy layer doesn't always populate (e.g. `metadata.stop_loss_price`/`take_profit_price` for bracket attachment).
- **Universe strategy pipeline**: `generate_portfolio()` → `PortfolioTarget` → universe execution layer → batch delta order submission. Verify weight-sum validation, bracket-exemption handling, and gate-skipping (Gates 4 and 9) are actually applied consistently on this path vs. the single-symbol path.
- **Data ingestion → strategy consumption**: raw `BarData` (ibapi) → canonical DataFrame schema (`src/data/historical/normalizer.py` conventions) → Parquet storage → `DataFrameAdapter.extract()` → indicator functions (`np.ndarray`) → back into `generate_signals()`. Verify column names/dtypes/UTC-tz-awareness survive every hop, and that the `synthetic` flag is dropped before reaching indicators as required.
- **Live tick → bar → aggregation → strategy dispatch**: `reqMktData` ticks → `BarAccumulator` → completed base bar → aggregation buffer (per `data.aggregation_targets`) → higher-timeframe bar → per-strategy queue. Verify a higher-timeframe bar is genuinely never fanned out before its final constituent base bar closes, and that the cross-timeframe integrity check (§11 of `data_pipeline.md`) is actually wired into this path, not just described.
- **Order lifecycle → audit → virtual ledger**: `OrderIdDispenser.allocate()` → `order_audit` INSERT (PENDING_SUBMIT) → `placeOrder()` → `orderStatus()`/`openOrder()` callbacks → `perm_id` update → `strategy_positions`/`strategy_trades` tables. Verify the virtual ledger is only ever updated from confirmed broker callbacks (never from submission), and that PermId (not OrderId) is what's used for any cross-restart matching.
- **Config → consuming modules**: every `config.yaml` field referenced in the steering docs' schema (§2 of `product_requirements.md`) → verify each field is actually read by the module that's supposed to read it, using the correct type (e.g. Decimal-sensitive risk thresholds not silently loaded as float), and that no module reads a config key that isn't in the schema.
- **Kill switch propagation**: drawdown/lockfile/IPC trigger → `kill_switch_active` flag → Risk Gate 1 → Execution Manager → Gateway cancel/liquidation → audit + incident journal write. Verify the flag is checked at every order-submission entry point, not just the primary one.
- **Fill events → strategy notification**: `orderStatus`/`execDetails` callback → virtual ledger update → `on_fill()` delivery to strategy. Verify partial fills propagate `remaining_qty` correctly and that `on_fill()` never receives stale or duplicate fill data.
- **Drift monitor baseline hand-off**: Strategy Registry DB backtest metrics → `src/live/drift.py` baseline retrieval → live comparison. Verify the live side is actually reading the same metric definitions the backtest side wrote (e.g. same Sharpe calculation convention), not a divergent recomputation.

If any of these components don't exist yet given the project's current phase, note the hand-off as "N/A — not yet built" rather than skipping it silently, so the coverage summary in Step 1 stays honest about what was actually checked vs. not yet applicable.

### 1d. Object type & function signature consistency pass

This is distinct from 1c: 1c traces data through *named integration points*. This pass instead picks each recurring object type/concept in the system and checks EVERY place it appears anywhere in the codebase — not just at the boundaries already listed — for consistent type, shape, units, and operations. A type can be handled correctly at the two or three hand-offs already checked above and still be handled inconsistently somewhere else entirely (a third module, a helper function, a test fixture generator).

For each of the following, build a mental (or literal, in your findings notes) list of every function that accepts, returns, or operates on it, and confirm they all agree:

- **Money/quantity values** (`target_position_size`, order quantities, prices, PnL, fees, thresholds): confirm every function signature that touches one of these is unambiguous about float64 vs `Decimal` at every single call site, not just the ones on the critical execution path. A helper used by both backtest (float-tolerant) and live (Decimal-strict) code is a common place for this to quietly break.
- **`np.ndarray` vs `pd.Series`/`pd.DataFrame`** at the indicator boundary: confirm every indicator function's actual signature (not just its docstring) takes and returns 1-D `float64` `np.ndarray`, and that nothing upstream or downstream passes a pandas type directly instead of routing through `DataFrameAdapter.extract()`. Check indicator composition too — if one indicator calls another internally, does the internal call preserve the same type contract?
- **`SignalOutput` / `PortfolioTarget` / `SignalMetadata`**: confirm every function that constructs or consumes one of these Pydantic models does so via the actual model (not an ad-hoc dict with matching keys), and that `strict=True` behavior isn't silently bypassed anywhere (e.g. a `model_construct()` call that skips validation).
- **Contract model** (`CT-01`, Equity/Future/Option/FX): confirm every module that builds or reads a contract uses the unified model consistently, not a raw ibapi `Contract` object in some places and the unified wrapper in others.
- **Event dicts crossing the janus queue**: confirm every EWrapper override that pushes an event, and every dispatcher/consumer that reads one, agree on the same key names and value types for a given event type — check this across ALL event types (order status, fills, market data, errors), not just one example.
- **Config values**: confirm a given config field (e.g. a risk threshold) is read with the same type everywhere it's consumed — flag any function whose parameter type hint doesn't match how the corresponding config value is actually loaded/validated by the Pydantic `SystemConfig` model.
- **Timestamps**: confirm every function that accepts or returns a timestamp is consistently UTC-aware `datetime`/`datetime64[ns, UTC]` and never silently accepts a naive datetime or a different tz — check helper/utility functions especially, since these are the most likely place a naive datetime sneaks in unnoticed.

For any inconsistency found, record which specific functions/files disagree with each other (not just "type X is used inconsistently" — name the exact call sites), and state which one is correct per the steering rules so the fix direction is unambiguous.

### 1e. General deviation scan

In addition to the above, scan for every other instance where implementation (or a steering/config file) deviates from an established rule. This includes but is not limited to:

- Violations of the numeric precision split (float64 vs Decimal boundary)
- Violations of the janus-only thread-bridge pattern or forbidden threading primitives
- Risk gate ordering, bracket enforcement, or kill switch protocol deviations
- Logging rule violations (print statements, missing domain tags, basicConfig usage)
- OOP rule violations (inheritance depth, multiple inheritance, global singletons/mutable state)
- Contradictions BETWEEN steering documents themselves (e.g. two docs specifying different values for the same constant)
- Any place code claims to implement a requirement ID but does not actually satisfy it

Before presenting the findings file to the user, do one pass over your own findings list to check for internal contradictions (e.g. two findings proposing incompatible fixes to the same function) or near-duplicates, and merge/resolve them yourself — don't leave the user to discover the conflict during review.

Do **not** modify any files in this step. Write your findings to `.kiro/audit/track-a-compliance-findings.md` using this exact structure per finding:

```markdown
### A-<sequential number>: <short title>

- **Target**: Code | Spec | Both — <if Both or Spec, name the spec file(s), e.g. `.kiro/specs/live-drift-monitor/design.md`>
- **File(s)**: `path/to/file.py:line-range` (and/or spec file path)
- **Detected via**: Tooling (`ruff` | `lint-imports` | `pytest-cov` | other) | Checklist pass | Hand-off trace | Type/signature consistency pass | Manual review
- **Rule violated**: `<steering file>` § <section/requirement ID, e.g. GW-02, RM-06>
- **Severity**: Critical | High | Medium | Low
- **What's wrong**: <precise description of the deviation, quoting the offending code/config/spec text>
- **Why it matters**: <concrete consequence — what breaks, when, and how badly>
- **Proposed fix**: <specific, minimal change that restores compliance — state explicitly whether the fix is to the code, the spec, or both>
- **Downstream impact if spec changes**: <n/a, or which completed tasks/code would become inconsistent with the corrected spec and need reconciling>
- **What the fix achieves**: <one or two sentences on the resulting correct behavior>
- **Status**: Pending Review
```

Severity guidance: Critical = safety-critical path (money, kill switch, risk gates, thread bridge) or would cause incorrect live trading behavior. High = correctness bug elsewhere. Medium = maintainability/consistency issue with no immediate behavioral impact. Low = cosmetic/style.

Group findings by module/domain (Core, Strategy, Live/Execution, Data, Dashboard, Steering docs themselves) so they're easy to review in batches.

At the top of the findings file, before the individual findings, include a short **Coverage Summary**: raw tool output/pass-fail counts from Step 1a, a row-count summary of the Step 1b checklist passes (e.g. "Requirement ID Registry: 61 IDs checked, 9 not implemented, 4 implemented-but-incorrect, 48 pass"), a status line per Step 1c hand-off (checked-and-clean / checked-and-flagged / N/A-not-yet-built) for all ten listed hand-off points, and a status line per Step 1d object type (checked-and-consistent / checked-and-flagged / N/A-not-yet-built) for all seven listed types. This gives the user a way to sanity-check that the audit was actually systematic, not just a sample of what looked obviously wrong.

## Step 2 — Review Loop

Present the findings file to the user for review. Expect iterative back-and-forth: the user may ask you to explain, merge, split, downgrade, drop, or modify individual findings. Update each finding's `Status` field as you go (`Pending Review` → `Confirmed` / `Rejected` / `Modified` — record what changed if modified). Do not proceed to execution while any finding is still `Pending Review`.

## Step 3 — Execution (blocked until explicit approval)

You are **strictly blocked** from modifying any source, config, or steering file for a fix until the user gives one explicit, whole-track approval message (e.g. "TRACK A APPROVED") after all findings have a final status. When approved:

1. Execute only the `Confirmed` (and `Modified`, as modified) findings. Skip anything `Rejected`.
2. Fix in dependency-safe order (e.g. shared utilities before their consumers) to avoid breaking intermediate states.
3. **Behavioral preservation rule**: every fix MUST preserve all existing passing tests without modifying them, unless the test itself is explicitly identified in the finding as the thing that's wrong (e.g. a test that asserts a non-compliant behavior). If a fix causes a previously-passing test to fail, that is a signal you are changing behavior, not just fixing a deviation — stop, report the conflict to the user as a new finding rather than silently updating the test to match your change. The only acceptable reasons to modify an existing test during audit execution are: (a) the finding explicitly targets that test as incorrect, (b) the test was asserting the exact non-compliant behavior the finding corrects and was listed in the finding's "File(s)" field, or (c) a test references a renamed/moved symbol and the rename was part of an approved finding. In all three cases, state which reason applies when presenting the test change.
4. Never modify the source of any installed/imported third-party package (including vendored ibapi code), and never propose or implement a workaround that fights a library's intended usage pattern (e.g. monkey-patching, reaching into private/internal attributes, subclassing to bypass documented behavior). This project's code must adapt to the structure and constraints of ibapi and every other dependency as designed — not the other way around. If a finding would require working around a library's design rather than adapting to it, flag it back to the user instead of executing it.
5. After each fix, run the project's existing lint/type/test tooling relevant to the changed file(s) and confirm it passes before moving to the next finding.
6. Update the `Status` of each executed finding to `Done` (or `Blocked: <reason>` if it couldn't be completed) in `track-a-compliance-findings.md`.

## Step 4 — Session Wrap-Up

Before ending the session, append a dated entry to `.kiro/audit/audit_notes.md` (create it if it doesn't exist) summarizing:

- What was found (counts by severity)
- What was approved/rejected and why (briefly)
- What was executed and verified
- Anything left `Blocked` and why
- Anything the next track (B or C) should keep in mind (e.g. "the risk gate ordering in risk.py was already fixed here, don't re-flag it")
