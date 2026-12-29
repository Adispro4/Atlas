# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| spec_generation_framework.md | PRIMARY | Three-file artifact protocol (§3), build order §9 Phase 3.4, backtesting pipeline §7, anti-overengineering §6 |
| spec_phase_issues.md | PRIMARY | #10 (Zipline compat — resolved by 3.3), #16 (Registry convergence), #17 (OOS data access), #18 (Stop-loss distance) |
| product_requirements (workspace rule) | PRIMARY | BT-03 metrics, BT-07 IS/OOS split, RP-03 discard engine, VG-01–VG-05, SV-01–SV-05 |
| contracts (workspace rule) | PRIMARY | AbstractStrategyEvaluator §8, Discard Protocol, Friction Fidelity §9 |
| tech_constraints (workspace rule) | SECONDARY | float64 for signal/indicator layer, import security, test coverage |
| data_pipeline (workspace rule) | SECONDARY | ParquetStore read patterns (§5 canonical schema) |
| architecture (workspace rule) | SECONDARY | src/backtest/ isolation, no src/live/ imports, dual-process mode |
| execution_live (workspace rule) | NOT APPLICABLE | Live order path — no live execution in evaluation pipeline |

## Spec Phase Issues Cross-Reference

| Issue # | Relevance to Feature 3.4 | Resolution Status |
|---|---|---|
| #10 (Zipline compat) | Resolved by Feature 3.3 existing implementation. No action needed. | RESOLVED (by predecessor) |
| #16 (Registry convergence) | Feature 3.4 writes evaluation status and discard results to `strategy_registry.sqlite`. Sizing columns (`selected_sizing_rule`, `sizing_parameters`, `sizing_adjusted_metrics`) exist in schema but are populated by a future feature. This spec reads `metrics_json`, `oos_split_ratio`, `oos_bar_count` and writes `status` updates. | RESOLVED (in this spec) |
| #17 (OOS data access) | The standalone re-evaluation path reconstructs OOS slice from ParquetStore using stored `oos_split_ratio` + `oos_bar_count` from registry. Data beyond the original screening time is excluded via `oos_bar_count` as the bar-count ceiling. | RESOLVED (in this spec) |
| #18 (Stop-loss distance) | Strategy-provided stop-loss from signal metadata is the primary source; ATR(14) computed by the evaluator as internal fallback. Actual sizing evaluation is deferred to a separate spec — this feature does NOT implement position sizing. | ACKNOWLEDGED (deferred to sizing spec) |
| #19 (Vectorbt visualization) | Not relevant to evaluation/discard. Deferred to Feature 3.5 (Reporting). | NOT APPLICABLE |

---

## Introduction

The Evaluation Pipeline & Discard Engine receives in-sample (IS) and out-of-sample (OOS) performance metrics from the upstream screening/simulation pipeline and makes a binary pass/discard decision per strategy candidate. Discarded strategies are archived with full metadata to `src/strategy/.failed_strategies/`. Passing strategies have their status promoted to `evaluated` in the Strategy Registry DB. The pipeline enforces ALL discard rules through a uniform polymorphic evaluator registry composed via OR-gate (any evaluator returning discard → strategy discarded). There is no separate pre-gate stage — the `ZeroSharpeEvaluator` participates in the same evaluator chain as all other evaluators, ensuring a single uniform decision pathway.

---

## Glossary

- **Evaluation_Pipeline**: The orchestrator class (`EvaluationPipeline`) in `src/backtest/evaluation.py` that coordinates evaluator execution, registry updates, and archival. ALL discard logic is uniform through the polymorphic evaluator registry.
- **Evaluator**: A concrete implementation of `AbstractStrategyEvaluator` that inspects IS/OOS metrics and returns a discard/pass boolean.
- **ZeroSharpeEvaluator**: A standard evaluator implementing `AbstractStrategyEvaluator` that discards any candidate whose post-friction OOS Sharpe ratio is ≤ 0 or NaN. Participates in the evaluator chain like any other evaluator.
- **Discard_Engine**: The subsystem responsible for moving strategy source files to the archive directory and generating companion metadata JSON.
- **Strategy_Registry_DB**: The SQLite database at `research/strategy_registry.sqlite` containing the `strategies` table with per-strategy metrics, parameters, and lifecycle status.
- **SweepOutput**: The Pydantic model (`src/backtest/vectorbt_screener.SweepOutput`) produced by the upstream SweepEngine containing ranked candidates with IS and OOS `MetricsProfile` per candidate.
- **MetricsProfile**: The Pydantic model containing all computed performance metrics (Sharpe, Sortino, max drawdown, etc.) for a given data segment.
- **ParquetStore**: The historical data access layer (`src/data/historical/parquet_store.py`) providing OHLCV DataFrames per symbol/bar size.
- **IS_Metrics**: In-sample performance metrics computed on the training data segment.
- **OOS_Metrics**: Out-of-sample performance metrics computed on the held-out validation segment.
- **Archive_Directory**: `src/strategy/.failed_strategies/` — the destination for discarded strategy files and their metadata.
- **OR_Gate_Composition**: Evaluation logic where ANY single evaluator returning `True` (discard) causes the strategy to be discarded.

---

## Requirements

### Requirement 1: Zero Sharpe Evaluator

**User Story:** As a researcher, I want strategies with non-positive or NaN post-friction OOS Sharpe ratios to be discarded through the standard evaluator chain, so that obviously unprofitable strategies are eliminated via the same uniform decision pathway as all other discard rules.

#### Acceptance Criteria

1. THE ZeroSharpeEvaluator SHALL implement the `AbstractStrategyEvaluator` interface with `metric_name` returning `"zero_sharpe"`.
2. WHEN a candidate's OOS Sharpe ratio is less than or equal to zero, THE ZeroSharpeEvaluator SHALL return `True` (discard).
3. WHEN a candidate's OOS Sharpe ratio is NaN, THE ZeroSharpeEvaluator SHALL return `True` (discard). The pipeline orchestrator SHALL classify the NaN cause by inspecting `oos_metrics["num_trades"]`: if zero → reason code `"ZERO_TRADES"`, if equity curve length < 2 → reason code `"DIV_BY_ZERO"`, otherwise → reason code `"ZERO_VARIANCE"`.
4. WHEN a candidate's OOS Sharpe ratio is greater than zero and finite, THE ZeroSharpeEvaluator SHALL return `False` (pass).
5. THE ZeroSharpeEvaluator SHALL participate in the OR-gate evaluator chain identically to all other evaluators, with no special execution ordering or short-circuit behavior.
6. THE ZeroSharpeEvaluator SHALL expose its classified NaN reason via the evaluator result metadata so the pipeline can include it in the discard reason and archival JSON.

---

### Requirement 2: Polymorphic Evaluator Execution

**User Story:** As a researcher, I want configurable evaluation metrics applied to strategy candidates via OR-gate composition, so that I can tune discard sensitivity through configuration without code changes.

#### Acceptance Criteria

1. THE Evaluation_Pipeline SHALL instantiate evaluators from the list defined in `config.yaml → backtest.evaluation_metrics`.
2. THE Evaluation_Pipeline SHALL map evaluator names to concrete classes via an explicit name-to-class dictionary (no plugin discovery, no dynamic import).
3. WHEN any single evaluator returns `True` (discard), THE Evaluation_Pipeline SHALL discard the candidate (OR-gate composition).
4. WHEN all evaluators return `False` (pass), THE Evaluation_Pipeline SHALL promote the candidate.
5. THE Evaluation_Pipeline SHALL execute all configured evaluators for every candidate, even after a discard decision, to collect complete diagnostic results.
6. THE Evaluation_Pipeline SHALL log each individual evaluator result at INFO (pass) or WARNING (discard) level with domain tag `[SYSTEM.DATA]`.

---

### Requirement 3: Sharpe Ratio Degradation Evaluator

**User Story:** As a researcher, I want to discard strategies where the Sharpe ratio degrades excessively from IS to OOS, so that overfitted strategies are identified and removed.

#### Acceptance Criteria

1. THE SharpeRatioEvaluator SHALL discard a candidate WHEN `(IS_Sharpe - OOS_Sharpe) / IS_Sharpe` exceeds the configured threshold (`backtest.evaluator_thresholds.sharpe_degradation_limit`, default 0.35).
2. IF the IS_Sharpe is zero or negative, THEN THE SharpeRatioEvaluator SHALL return `False` (pass) to avoid division-by-zero, deferring the discard decision to other evaluators (e.g., ZeroSharpeEvaluator).
3. THE SharpeRatioEvaluator SHALL expose its threshold via a read-only property for logging and metadata generation.
4. THE SharpeRatioEvaluator SHALL implement the `AbstractStrategyEvaluator` interface with `metric_name` returning `"sharpe_degradation"`.

---

### Requirement 4: Max Drawdown Ratio Evaluator

**User Story:** As a researcher, I want to discard strategies where OOS max drawdown exceeds a configurable multiple of IS max drawdown, so that strategies with unstable risk profiles are identified.

#### Acceptance Criteria

1. THE MaxDrawdownEvaluator SHALL discard a candidate WHEN `abs(OOS_MaxDD) > threshold * abs(IS_MaxDD)` where threshold is `backtest.evaluator_thresholds.max_drawdown_ratio_limit` (default 1.5).
2. IF IS_MaxDD is zero (no drawdown in-sample), THEN THE MaxDrawdownEvaluator SHALL return `False` (pass) to avoid division edge cases.
3. THE MaxDrawdownEvaluator SHALL expose its threshold via a read-only property for logging and metadata generation.
4. THE MaxDrawdownEvaluator SHALL implement the `AbstractStrategyEvaluator` interface with `metric_name` returning `"max_drawdown_ratio"`.

---

### Requirement 5: Discard Archival Protocol

**User Story:** As a researcher, I want discarded strategies archived with full metadata to a designated directory, so that I retain forensic records without polluting the active strategy implementations.

#### Acceptance Criteria

1. WHEN a strategy is discarded, THE Discard_Engine SHALL move the strategy `.py` file from `src/strategy/implementations/` to `src/strategy/.failed_strategies/`.
2. WHEN a strategy is discarded, THE Discard_Engine SHALL generate a companion JSON file named `{strategy_name}_metadata.json` in `src/strategy/.failed_strategies/`.
3. THE metadata JSON SHALL contain: `source_hash`, `parameters`, `is_metrics`, `oos_metrics`, `evaluation_results` (per-evaluator pass/fail with computed values and NaN-reason classification where applicable), `discard_reason` (includes NaN-reason code if the discard was triggered by a NaN metric), `discard_timestamp`, `is_period`, and `oos_period`.
4. IF the strategy source file does not exist at the expected path (e.g., quick-path evaluation from SweepOutput without a corresponding `.py` file), THEN THE Discard_Engine SHALL generate the metadata JSON only and log a WARNING.
5. THE Discard_Engine SHALL create the `src/strategy/.failed_strategies/` directory if it does not exist.
6. THE Discard_Engine SHALL validate the metadata JSON via a Pydantic model before writing to disk.
7. THE Discard_Engine SHALL never delete strategy files. File movement is the only permitted operation.
8. IF a `.py` file or `_metadata.json` file with the same name already exists in `src/strategy/.failed_strategies/`, THEN THE Discard_Engine SHALL append a `_{unix_epoch_seconds}` suffix before the file extension to avoid overwriting prior forensic records.
9. IF Pydantic validation of the metadata model fails, THEN THE Discard_Engine SHALL log an ERROR with domain tag `[SYSTEM.DATA]` including the validation error details, skip writing the metadata JSON for that candidate, and continue processing remaining candidates without raising.
10. THE Discard_Engine SHALL handle `FileNotFoundError` during the file move operation gracefully (file already moved by a concurrent process), logging a WARNING and proceeding to metadata generation.

---

### Requirement 6: Strategy Registry DB Status Update

**User Story:** As a researcher, I want the evaluation outcome persisted to the Strategy Registry DB, so that downstream features (drift monitor, reporting, AI generation) can query strategy lifecycle status.

#### Acceptance Criteria

1. WHEN a strategy passes evaluation, THE Evaluation_Pipeline SHALL update the strategy's `status` field to `"evaluated"` in the `strategies` table.
2. WHEN a strategy is discarded, THE Evaluation_Pipeline SHALL update the strategy's `status` field to `"discarded"` in the `strategies` table.
3. THE Evaluation_Pipeline SHALL merge evaluation results into the existing `metrics_json` field by deserializing the current JSON, appending an `"evaluation"` key containing per-evaluator pass/fail outcomes and the final verdict, then re-serializing and writing back. No new columns are added to the `strategies` table schema.
4. IF the strategy does not exist in the registry (quick-path from SweepOutput for a not-yet-registered candidate), THEN THE Evaluation_Pipeline SHALL log a WARNING and skip the DB update without raising an error.

---

### Requirement 7: Quick-Path Input (SweepOutput Consumption)

**User Story:** As a researcher, I want the evaluation pipeline to consume `SweepOutput` directly from the SweepEngine, so that evaluation runs automatically after parameter sweeps without manual intervention.

#### Acceptance Criteria

1. THE Evaluation_Pipeline SHALL accept a `SweepOutput` instance as input and iterate over its `results` list of `PerformanceProfile` objects.
2. THE Evaluation_Pipeline SHALL extract `is_metrics` and `oos_metrics` from each `PerformanceProfile` and pass them as dictionaries to the evaluator chain.
3. WHEN invoked via the quick path, THE Evaluation_Pipeline SHALL use `metadata.strategy_name` and `metadata.source_hash` from the `SweepOutput` for registry lookups and metadata generation.
4. THE Evaluation_Pipeline SHALL return a structured result object summarizing pass/discard decisions for all candidates in the sweep.

---

### Requirement 8: Standalone Re-Evaluation Path

**User Story:** As a researcher, I want to re-evaluate previously registered strategies from the Strategy Registry DB, so that I can apply updated evaluation thresholds or new evaluators to existing candidates.

#### Acceptance Criteria

1. WHEN invoked in standalone mode, THE Evaluation_Pipeline SHALL query the Strategy Registry DB for the specified strategy by name.
2. THE Evaluation_Pipeline SHALL reconstruct IS and OOS metrics from the stored `metrics_json` field in the registry.
3. IF stored metrics are insufficient for re-evaluation (missing fields required by the configured evaluator chain), THEN THE Evaluation_Pipeline SHALL raise a structured `EvaluationError` containing: the strategy name, a dict of available metrics (key → value) with the timestamp when they were originally computed, a list of missing metric keys that the evaluator chain requires but cannot find, and an operator-facing instruction to re-run the sweep (`research.py sweep --strategy <name>`). The pipeline SHALL NOT attempt to dynamically import, instantiate, or re-execute the strategy.
4. WHEN reconstructing the OOS slice, THE Evaluation_Pipeline SHALL use `oos_bar_count` as the ceiling to exclude data downloaded after the original screening run.
5. THE Evaluation_Pipeline SHALL apply the same evaluator chain as the quick path.
6. THE Evaluation_Pipeline SHALL validate deserialized `metrics_json` content against the `MetricsProfile` Pydantic model before passing to evaluators. IF validation fails, THEN THE Evaluation_Pipeline SHALL raise a descriptive error for that candidate and skip evaluation.

---

### Requirement 9: Configuration Schema Extension

**User Story:** As a researcher, I want evaluation parameters defined in `config.yaml`, so that I can tune discard thresholds without modifying source code.

#### Acceptance Criteria

1. THE Evaluation_Pipeline SHALL read the active evaluator list from `config.yaml → backtest.evaluation_metrics` (list of strings, e.g., `["zero_sharpe", "sharpe", "max_drawdown"]`).
2. THE Evaluation_Pipeline SHALL read evaluator-specific thresholds from `config.yaml → backtest.evaluator_thresholds`.
3. THE Evaluation_Pipeline SHALL validate the configuration via Pydantic at instantiation, raising a descriptive error if an unknown evaluator name is specified or required thresholds are missing.
4. IF `backtest.evaluation_metrics` is empty or absent from the configuration, THEN THE Evaluation_Pipeline SHALL raise a `ConfigurationError` at instantiation indicating that at least one evaluator must be configured.

---

### Requirement 10: CLI Integration

**User Story:** As a researcher, I want to invoke evaluation from the `research.py` CLI, so that I can evaluate strategies independently of the sweep pipeline.

#### Acceptance Criteria

1. THE CLI SHALL expose an `evaluate` subcommand via `research.py evaluate --strategy <name>` for standalone evaluation of a single registered strategy.
2. THE CLI SHALL expose an `evaluate --all-screened` flag to evaluate all strategies with status `"screened"` in the registry.
3. WHEN the SweepEngine completes `run_sweep()`, THE SweepEngine SHALL invoke the Evaluation_Pipeline on its `SweepOutput` automatically (auto-evaluate behavior).
4. THE CLI SHALL print a summary table to stdout showing each candidate's pass/discard status and the triggering evaluator (if discarded).
5. THE CLI SHALL validate the `--strategy` argument against the canonical `[a-z][a-z0-9_]*` pattern (1-64 chars) and reject non-conforming input with exit code 1 and a descriptive error message before any database or filesystem operation.

---

### Requirement 11: Evaluation Result Model

**User Story:** As a researcher, I want structured evaluation results returned from the pipeline, so that downstream reporting and CLI can present consistent output.

#### Acceptance Criteria

1. THE Evaluation_Pipeline SHALL return an `EvaluationResult` Pydantic model per candidate containing: `strategy_name`, `decision` (pass/discard), `discard_reason` (None if passed; includes NaN-reason classification code when discard was NaN-triggered), `evaluator_results` (dict mapping evaluator metric_name to pass/fail with computed value and optional `nan_reason` field), and `persisted` (bool indicating whether the evaluation result was successfully written to the Strategy Registry DB).
2. THE Evaluation_Pipeline SHALL return a `BatchEvaluationResult` Pydantic model for multi-candidate runs containing: `results` (list of `EvaluationResult`), `total_evaluated`, `total_passed`, `total_discarded`, and `sweep_metadata` (optional, present for quick-path runs).
3. THE `EvaluationResult` model SHALL use `model_config = {"frozen": True}` for immutability.

---

### Requirement 12: Logging and Observability

**User Story:** As a researcher, I want comprehensive logging of all evaluation decisions, so that I can audit why strategies were promoted or discarded.

#### Acceptance Criteria

1. THE Evaluation_Pipeline SHALL log the start of each evaluation run at INFO level with the number of candidates and active evaluators.
2. THE Evaluation_Pipeline SHALL log each candidate's final decision at INFO (pass) or WARNING (discard) level including the strategy name and discard reason.
3. THE Evaluation_Pipeline SHALL log a summary at INFO level at the end of each batch run (N evaluated, M passed, K discarded).
4. THE Evaluation_Pipeline SHALL use `logging.getLogger(__name__)` and include `domain="[SYSTEM.DATA]"` extra field in all log calls.

---

### Requirement 13: Error Handling

**User Story:** As a researcher, I want evaluation errors for individual candidates to be isolated, so that a single failure does not abort evaluation of remaining candidates.

#### Acceptance Criteria

1. IF an evaluator raises an unexpected exception for a candidate, THEN THE Evaluation_Pipeline SHALL log the error at ERROR level, mark that evaluator's result as `"error"` in the evaluation results, and continue processing remaining evaluators and candidates.
2. IF the Strategy Registry DB is unreachable, THEN THE Evaluation_Pipeline SHALL raise a descriptive error at pipeline initialization (fail-fast).
3. IF a strategy source file cannot be moved during archival (e.g., permissions, file lock), THEN THE Discard_Engine SHALL log an ERROR, write the metadata JSON anyway, and continue without raising.
4. THE Evaluation_Pipeline SHALL never leave the Strategy Registry DB in an inconsistent state — status updates use explicit SQLite transactions.

---

### Requirement 14: Anti-Overengineering Constraints

**User Story:** As an architect, I want the evaluation pipeline to remain minimal and explicit, so that complexity stays proportional to the current scope of two evaluators.

#### Acceptance Criteria

1. THE Evaluation_Pipeline SHALL map evaluator names to classes via a simple dictionary literal (no plugin registry, no `importlib`, no metaclass discovery).
2. THE Evaluation_Pipeline SHALL not implement weighted evaluator composition, scoring, or ranking — the decision is binary pass/discard via OR-gate only.
3. THE Evaluation_Pipeline SHALL not implement evaluator ordering or priority — all evaluators run, and any single discard triggers the decision.
4. THE AbstractStrategyEvaluator interface SHALL remain a two-method ABC (`metric_name` property + `evaluate` method) with no additional lifecycle hooks.
