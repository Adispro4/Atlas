# Steering Rule Friction Log

Continuous, append-only record of friction observed against `.kiro/steering/` rules during normal spec generation, design, task execution, and code review sessions. This file is NOT a mechanism for deviating from a rule — every entry here records an observation made while a rule was still being followed exactly as written.

**Purpose**: catch rule ambiguity, contradiction, staleness, or over-restriction as it's noticed in the flow of real work, at near-zero cost, so nothing is lost between the periodic dedicated review pass (`.kiro/prompts/audit_steering_rules.md`).

**Rules for this file**:
- Append-only. Never delete or rewrite a prior entry — mark it `Resolved: <date>, <how>` instead once the periodic review or the user addresses it.
- Logging an entry here is never permission to disregard, work around, or reinterpret the rule in the current session. Continue complying with the rule exactly as written.
- Any Kiro session (spec generation, design, task execution, code review) may append to this file the moment friction is noticed — don't wait until the session ends.

---

## Entry template

```markdown
## <YYYY-MM-DD> — <feature/session context>

- **Rule**: `<steering file>` § <section/requirement ID>
- **Friction type**: Ambiguous | Contradicts another rule | Stale vs. actual project usage | Overly restrictive | Missing/undefined
- **Friction observed**: <what's unclear, contradictory, stale, or restrictive — be specific, quote the rule text if helpful>
- **Context**: <what you were doing when you noticed it — which feature/task>
- **Suggested resolution (optional)**: <a lightweight thought, not a mandate — the periodic review decides>
- **Status**: Open
```

---

(No entries yet. The next session that notices friction against a steering rule should add it below this line.)
## 2026-08-06 — Feature 3.8 Research Pipeline Orchestrator, build session scan (Layer 0)

- **Rule**: `spec_phase_issues.md` § #24 "Research Pipeline Orchestrator — Autonomous Agent-Compatible Pipeline Chaining", architecture decision 5 ("Idempotent re-runs")
- **Friction type**: Stale vs. actual project usage (also: contradicts the approved spec artifacts for this feature)
- **Friction observed**: #24 decision 5 states "Idempotent re-runs: Running the pipeline twice on the same strategy overwrites the previous `pipeline_runs` row (same `strategy_name`)." The finalized `.kiro/specs/research-pipeline-orchestrator/design.md` and `tasks.md` mandate the opposite: `_persist_run()` is specified to "`INSERT` a new `pipeline_runs` row (never REPLACE)", and Property 19 ("Run history is insert-only and complete") requires that "for any number of runs `k >= 1` against the same strategy, `pipeline_runs` contains exactly `k` rows with `k` distinct `pipeline_id`s". A reader following #24 alone would build overwrite semantics that the spec's own property test rejects.
  Secondary staleness in the same section: #24's sketched API predates the approved design — it shows `PipelineResult` with a single `sweep_result` field (approved design uses `sweep_results`, plural, plus `candidate_results`), omits the `source` / `dry_run` / `skip_zipline` / `top_n` parameters that Requirements 2.10, 2.11, 8.1 and 14.x require, and its `pipeline_runs` DDL lacks the `source` and `top_n_used` columns the design specifies. #24 also proposes `config.yaml → agent.max_refinement_iterations` (default 5) while the actual `SystemConfig` carries `llm.max_refinement_iterations` (default 3) and has no `agent` section at all.
- **Context**: Pre-implementation workspace scan for Feature 3.8, Layer 0 (Tasks 1.1–1.4). Noticed while cross-referencing the mandatory `spec_phase_issues.md` routing (per `spec_generation_framework.md` §1) against the approved `design.md` / `tasks.md` persistence contract. Complied by following the finalized spec artifacts, which are the later and more specific documents; #24 was left untouched.
- **Suggested resolution (optional)**: The periodic review may want to mark #24's API sketch and decision 5 as superseded by the finalized 3.8 spec, or add a pointer line ("authoritative contract: `.kiro/specs/research-pipeline-orchestrator/`") so the pre-decision block is read as historical intent rather than a live contract. Same treatment may apply to other `spec_phase_issues` entries whose features have since been fully specified (#21 → 3.6, #22 → 3.7, #23 → 3.5b).
- **Status**: Resolved: 2026-09-02, see R-01 and R-09

## 2026-08-06 — Feature 3.8 Research Pipeline Orchestrator, build session scan (Layer 0)

- **Rule**: `architecture.md` § 3 "Module Responsibilities" → `src/backtest/` file table
- **Friction type**: Stale vs. actual project usage
- **Friction observed**: The authoritative `src/backtest/` file table lists four files that do not exist in the repository — `vectorbt_adapter.py`, `zipline_adapter.py`, `walk_forward.py`, and `bundle_ingest.py`. The real, implemented modules are `vectorbt_screener.py`, `zipline_portfolio_engine.py`, and `zipline_bundle_ingest.py` (the file-location map in `spec_generation_framework.md` §7 already uses these correct names, so the two steering files disagree with each other). The table also omits seven modules that exist and are load-bearing: `adhoc_builder.py`, `evaluation.py`, `sensitivity.py`, `sizing_rules.py`, `stress_test.py`, `_numpy_fallback.py`, `_types.py` — and `pipeline.py`, the primary deliverable of the feature being built in this session, which is named in the §9 Build Order (entry 3.8) but absent from the §3 responsibilities table it is supposed to be governed by.
- **Context**: Pre-implementation workspace scan for Feature 3.8, Layer 0. Noticed while verifying that the six engines `ResearchPipeline` composes actually exist at the paths the design's Integration Matrix claims (per `spec_generation_framework.md` §2 "Integration Matrix Verification Against Real Code"). Complied by treating the table as binding on intent — new code still goes only under `src/backtest/` with `snake_case`, single-responsibility names, and `pipeline.py` matches the name locked in §9 and in the approved design.
- **Suggested resolution (optional)**: Refresh the §3 `src/backtest/` table against the real tree in the next periodic review, and consider whether the §3 tables should list responsibilities per implemented module rather than per planned module, so drift between planned and actual filenames stops being a recurring discrepancy for every new backtest feature.
- **Status**: Resolved: 2026-09-02, see R-02

## 2026-08-06 — Feature 3.8 Research Pipeline Orchestrator, Task 1.1 (pipeline exception family)

- **Rule**: `architecture.md` § 9 "`__all__` Exports" — "Required in `__init__.py` of: `src/core/`, `src/strategy/`, `src/indicators/`, `src/live/`, `src/data/`. Keep alphabetically sorted and up-to-date."
- **Friction type**: Ambiguous
- **Friction observed**: "Up-to-date" does not say whether adding a new public name to a module inside the package (here three new exception classes in `src/core/errors.py`) obligates re-exporting it from the package's `__init__.py`. Read strictly, "up-to-date" could mean the package surface must mirror every public name in the package; read loosely, it means only that whatever IS listed must be accurate and sorted. The two readings give opposite answers for this task, and the codebase itself is split: `src/core/__init__.py` re-exports 9 of the 19 names in `src/core/errors.__all__`, omitting `AdhocBacktestError`, `DataNotAvailableError`, `EvaluationError`, `MarketHoursError`, `StressTestError`, `SweepConfigurationError`, and `SweepExecutionError` — all added by earlier features that evidently took the loose reading. Compounding it, `tests/unit/core/test_init.py` hard-locks `src/core/__init__.__all__` at exactly 20 names with an exact-set assertion, so the strict reading cannot be satisfied without editing a test belonging to Feature 1.1 and outside this task's approved file list.
- **Context**: Task 1.1 of Feature 3.8, adding `PipelineError` / `PipelineValidationError` / `PipelineExecutionError` to `src/core/errors.py`. The task's own "Files Modified" field lists only `src/core/errors.py`, and `tasks.md` says "Update `__all__`" for 1.1 while saying nothing about `__all__` for 1.2 (`src/core/config.py`) — implying module-level `__all__` only. Complied by following the loose reading and the established practice of the seven precedent exceptions: updated `src/core/errors.__all__` to 19 entries (sorted, constant first) and left `src/core/__init__.py` untouched. The new exceptions are reachable as `from src.core.errors import PipelineError`, which is how `src/backtest/pipeline.py` will import them.
- **Suggested resolution (optional)**: The periodic review may want to state the intended reading explicitly — e.g. "package `__init__.py` re-exports the names downstream modules actually consume across package boundaries; it is not required to mirror every public name in the package" — and, if the strict reading is in fact intended, schedule a one-off pass to add the seven omitted exception classes plus these three, updating `tests/unit/core/test_init.py` in the same change.
- **Status**: Resolved: 2026-09-02, see R-03

## 2026-09-09 — Feature 4.5 Virtual Ledger & State Persistence, requirements analysis phase

- **Rule**: `tech_constraints.md` § 9 consolidated prohibition table — "Bare `except Exception` in live path | `src/live/` | error handling"
- **Friction type**: Overly restrictive (for this specific narrow scope)
- **Friction observed**: Requirement 11 AC3 (audit logging to `audit.sqlite` during strategy lifecycle transitions) needs a `try/except Exception` around the entire audit write block to guarantee the primary `live_state.sqlite` transition proceeds even if the audit write, connection handling, or logging code itself fails unexpectedly. The prohibition applies to `src/live/` which is now `src/execution/` after the Track C C-01 split — so the scope reference is stale, but the intent is clear: no bare except in the live order path. The tension is that the audit write IS in the live path (called from `transition_state()`), but it is a non-critical secondary operation — the primary state transition has already committed to `live_state.sqlite` by the time the audit block runs. Catching only `sqlite3.Error | OSError` in the audit block leaves a gap: if the logging within the except handler itself throws (e.g., string formatting failure on an unexpected exception type), the state transition would fail despite already being committed, causing an inconsistency. The bare except is scoped to a 5-line block and justified in the requirement text. Complied with the rule as written — the requirement includes the justification but the implementation should document this exception explicitly with a code comment referencing this friction entry.
- **Context**: Requirements analysis phase for Feature 4.5, analyzing fail-fast consistency of Requirement 11 (Transition Audit Logging). The analysis question was "should the state transition proceed even if error handling code itself fails?" — user answered yes.
- **Suggested resolution (optional)**: The periodic review may want to add a scoped exception for non-critical secondary writes (audit inserts that run after the primary transaction commits), similar to the existing `call_soon_threadsafe` scoped exception for kill switch (C-09). Alternatively, clarify that the prohibition targets the primary order/position/risk path, not best-effort audit logging that runs after the primary commit.
- **Status**: Open

## 2026-09-22 — Feature 5.2 Capital Allocation & Weight Binding, spec review phase

- **Rule**: `spec_generation_framework.md` § 9 "Feature Build Order" → Phase 5 table
- **Friction type**: Stale vs. actual project usage
- **Friction observed**: The Phase 5 build order table references `src/live/capital.py` (Feature 5.2), `src/live/drift.py` (Feature 5.3), and `src/live/shutdown.py` (Feature 5.5). The `src/live/` package was split into `src/gateway/` + `src/execution/` during the Track C audit (2026-09-03, finding C-01). All three files should reference `src/execution/` instead: `src/execution/capital.py`, `src/execution/drift.py`, `src/execution/shutdown.py`. The actual spec files for Feature 5.2 (requirements.md, design.md, tasks.md) all correctly use `src/execution/capital.py`. The stale references only exist in the §9 build order table — no implementation risk, but a reader following §9 literally would look for a nonexistent package.
- **Context**: Cross-file consistency audit of the Feature 5.2 spec set (requirements.md, design.md, tasks.md) against steering documentation. Discovered by the semantic reviewer while verifying integration matrix claims.
- **Suggested resolution (optional)**: Update the Phase 5 rows in `spec_generation_framework.md` §9 to use `src/execution/` paths. Also check Phase 4 rows — Feature 4.1-4.6 "Key Deliverables" column may still reference `src/live/` in some entries.
- **Status**: Open

## 2026-09-04 — Feature 9.1 Dry Run Mode, pre-merge holistic audit

- **Rule**: `architecture.md` § 1 "Dual-Process Live/Paper Mode"
- **Friction type**: Stale vs. actual project usage
- **Friction observed**: The Dual-Process table heading and content list only `config_live.yaml` / `config_paper.yaml`, `KILLSWITCH_LIVE` / `KILLSWITCH_PAPER`, and `live_state.sqlite` / `paper_state.sqlite`. Feature 9.1 extends this to a tri-process model with `config_dry_run.yaml`, `KILLSWITCH_DRY_RUN`, and `dry_run_state.sqlite`. The table heading ("Dual-Process") and its two-row structure no longer reflect reality. A reader following §1 literally would not know dry_run is a valid third process mode.
- **Context**: Pre-merge audit for Feature 9.1. Noticed while verifying cross-component hand-offs for the kill switch lockfile naming and state DB isolation. Complied by following the implemented tri-process model; §1's table was not modified.
- **Suggested resolution (optional)**: The periodic review should add a `dry_run` row to the table (config file, port, mode, state DB, lockfile) and update the section heading to "Multi-Process" or "Per-Mode Process Isolation". The dual-process contract in R-05 already uses `{MODE}` as a placeholder — extending it to three values requires only documentation, not logic changes.
- **Status**: Open

## 2026-09-04 — Feature 9.1 Dry Run Mode, pre-merge holistic audit

- **Rule**: `execution_live.md` § 3 "Kill Switch Mechanisms" table, `tech_constraints.md` § 7 "Kill Switch IPC" table
- **Friction type**: Missing/undefined
- **Friction observed**: The `{MODE}` placeholder in `.kiro/KILLSWITCH_{MODE}` is documented (per R-05 reconciliation) as taking values `LIVE` or `PAPER` only. Feature 9.1 introduces `DRY_RUN` as a third valid mode. The implementation correctly derives the lockfile name via `trading_mode.upper()` which produces `KILLSWITCH_DRY_RUN`, and the `LockfileTrigger` receives its path via constructor injection so it works correctly. But the steering documentation does not list `DRY_RUN` as a valid `{MODE}` value, meaning a new agent reading the rules would not know it's valid.
- **Context**: Pre-merge audit for Feature 9.1, Section 4 (Cross-Component Hand-Offs), hand-off item 1 (lockfile naming convention). Complied by following the existing `trading_mode.upper()` derivation pattern.
- **Suggested resolution (optional)**: Update both tables to list `LIVE`, `PAPER`, or `DRY_RUN` as valid `{MODE}` values, or generalize to "matching `config.yaml → ibkr.trading_mode`, uppercased".
- **Status**: Open

## 2026-09-04 — Feature 9.1 Dry Run Mode, pre-merge holistic audit

- **Rule**: `execution_live.md` § 3 "Account-Level Circuit Breakers & Kill Switch", § 9 "Risk Gate Decision Matrix"
- **Friction type**: Missing/undefined
- **Friction observed**: The circuit breaker section (§3) describes only the blocking/activation behavior: "Halts all trading for the day" (daily breaker) and "Full liquidation + terminate" (kill switch). The risk gate matrix (§9) describes only REJECT, TRUNCATE, and QUEUE actions. Feature 9.1 adds a monitoring-only mode where thresholds are observed and logged but not enforced — the circuit breaker returns `False` without halting, and the kill switch writes a `dry_run_would_trigger` event without calling `_activate()`. This alternative behavior pattern is not reflected anywhere in the steering rules. An agent designing a future feature that needs monitoring-only behavior would not find this pattern documented.
- **Context**: Pre-merge audit for Feature 9.1, Section 6 (Steering Rule Friction). Noticed while analyzing the monitoring-only branches in `risk.py` against the steering rules they implement. Complied by implementing the design spec's monitoring-only behavior, which is more specific than the steering rules.
- **Suggested resolution (optional)**: Add a note to §3 and §9 acknowledging that in dry_run mode, circuit breaker thresholds are monitored (logged + persisted as `dry_run_would_trigger` risk events) but not enforced (no halt, no activation, no liquidation). This could be a single paragraph at the end of each section.
- **Status**: Open

## 2026-10-01 — Feature 9.7 RealTest Portfolio Simulator, code review phase

- **Rule**: `.kiro/specs/realtest-portfolio-simulator/design.md` Property 15 (PnL formula)
- **Friction type**: Ambiguous
- **Friction observed**: The PnL formula says `pnl = (exit_price - entry_price) * quantity - commission - slippage_cost` where prices are described as "post-slippage fill prices." Subtracting `slippage_cost` from already-post-slippage prices implies double-counting. The implementation correctly omits the separate `slippage_cost` deduction (commission only is subtracted from the raw PnL computed on post-slippage prices), but the design wording is ambiguous and led to BUG-01 investigation overhead during code review.
- **Context**: Code review of `src/backtest/portfolio_simulator.py` (`_build_trade_dict`), Feature 9.7 T2 review pass. The `slippage_cost` field is recorded in the trade record for reporting but not double-deducted from PnL. Complied by following the implementation's correct interpretation.
- **Suggested resolution (optional)**: Clarify Property 15 to state that `entry_price` and `exit_price` are post-slippage, and `slippage_cost` is a reporting-only field not deducted from PnL (since slippage is already embedded in the prices). Alternatively, rewrite the formula to `pnl = raw_price_pnl - commission` where `raw_price_pnl` uses post-slippage fill prices.
- **Status**: Open

## 2026-10-01 — Feature 9.7 RealTest Portfolio Simulator, code review phase

- **Rule**: `.kiro/specs/realtest-portfolio-simulator/design.md` constructor specification (PortfolioSimulator.__init__)
- **Friction type**: Implementation deviation
- **Friction observed**: The design specifies `system_config: SystemConfig` and `registry_db_path: Path | None` as constructor parameter types. The implementation used `system_config: object` and `registry_db_path: object | None` to avoid import complexity, diverging from the design's type annotations. This deviation went unrecorded until the T2 review pass caught it (DEV-01).
- **Context**: Code review of `src/backtest/portfolio_simulator.py` constructor, Feature 9.7 T2 review pass. Fixed by adding `SystemConfig` under `TYPE_CHECKING` (following the existing `ParquetStore` pattern) and using `Path` directly (already imported). Complied by correcting the annotations to match the design.
- **Suggested resolution (optional)**: No rule change needed — the design was correct. This entry records the friction of the initial implementation deviating from the spec without documentation.
- **Status**: Open

## 2026-11-01 — Feature 9.8 User-Sourced Data Import, holistic audit

- **Rule**: `contracts.md` § 1 "Encapsulation" — "NEVER access private attributes (`_`-prefixed) from outside the owning class."
- **Friction type**: Overly restrictive (for this specific narrow scope)
- **Friction observed**: `DataIngester._overwrite_with_backup()` (ingest.py lines 1137–1138) must locate the existing Parquet file path in order to rename it to `.bak` before calling the public `ParquetStore.write()`. The only way to obtain this path is via two private methods: `self._store._resolve_dir(sec_type, symbol, bar_size)` and `self._store._find_existing_file(target_dir, symbol, bar_size)`. No public method on `ParquetStore` returns file paths — `read()` returns DataFrames, `exists()` returns booleans, `get_existing_range()` returns timestamps. The design document explicitly describes the backup-rename behavior, which inherently requires knowing the file location. Complied with the design's intent, accepting the §1 violation as the only available path.
- **Context**: Holistic audit of Feature 9.8 (Section 1.2 Import Cleanliness). The finding was identified during the cross-file integrity review but not logged to this friction file during implementation.
- **Suggested resolution (optional)**: Add a public `get_file_path(symbol: str, sec_type: str, bar_size: str) -> Path | None` method to `ParquetStore` that returns the resolved file path without exposing directory-resolution internals. This would let `DataIngester` (and the future Feature 6.2b dashboard import path) locate Parquet files without private access.
- **Status**: Open

## 2026-11-06 — Feature 9.9 Execution Timing Choice, requirements analysis phase

- **Rule**: `data_pipeline.md` § 12 "Lookahead Prevention" — "Backtest fills at NEXT bar's open (not same bar's close)."
- **Friction type**: Stale vs. actual project usage
- **Friction observed**: §12 states a hard rule: "Backtest fills at NEXT bar's open (not same bar's close)." Feature 9.7 (RealTest Portfolio Simulator, approved and built 2026-10) introduced `SAME_CLOSE` as a first-class fill model via `SimulationConfig.fill_model`, with its own property test (Property 12 is scoped explicitly to `NEXT_OPEN` only: "for any entry with fill_model == 'NEXT_OPEN', the entry_bar … SHALL be strictly greater than the bar at which the signal fired"). Feature 9.9 now makes this fill model configurable per-strategy via the registry and routes SAME_CLOSE strategies to the Portfolio Simulator. The §12 rule as written prohibits same-bar-close fills universally, but the project has been operating with SAME_CLOSE as a valid research fill model since Feature 9.7. The rule text has not been updated to reflect this accepted deviation.
- **Context**: Requirements analysis phase for Feature 9.9 (Execution Timing Choice). Noticed while auditing the requirements against the §5 Data Integrity checklist in `spec_generation_framework.md`. Complied by continuing to treat §12's next-open-only rule as the default (NEXT_OPEN is the default execution_timing), while Feature 9.9 makes SAME_CLOSE an explicit opt-in alternative — consistent with the user-approved 9.7 design.
- **Suggested resolution (optional)**: The periodic review should update §12 to acknowledge that SAME_CLOSE is a valid research-only fill model when explicitly configured. Suggested wording: "Backtest fills at NEXT bar's open by default. The Portfolio Simulator (Feature 9.7) additionally supports SAME_CLOSE fills as a research option — this is an optimistic assumption and is NOT used in live execution."
- **Status**: Open
