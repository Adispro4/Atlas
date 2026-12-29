# Requirements Document

## Feature 3.8: Research Pipeline Orchestrator

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| spec_generation_framework.md | PRIMARY | §7 backtesting pipeline canonical flow, §9 Feature 3.8 scope, §6 anti-overengineering |
| product_requirements (workspace rule) | PRIMARY | BT-01–BT-08, SV-01–SV-05, config.yaml schema |
| tech_constraints (workspace rule) | PRIMARY | §1 numeric precision (float64 for signal layer), §3 import security, §4 dependency management |
| architecture (workspace rule) | PRIMARY | src/backtest/ module responsibilities, cross-contamination rules, research.py entry point |
| contracts (workspace rule) | SECONDARY | BaseStrategy interface, Pydantic validation boundaries, OOP principles |
| data_pipeline (workspace rule) | SECONDARY | ParquetStore schema, canonical DataFrame format |
| position_sizing_evaluation (workspace rule) | SECONDARY | Strategy Registry DB schema extensions, sizing rule integration |
| execution_live (workspace rule) | NOT APPLICABLE | Feature 3.8 is research-side only; no live execution |

## Spec Phase Issues Cross-Reference

| Issue # | Title | Resolution in This Spec |
|---|---|---|
| #10 | Zipline-Reloaded Python 3.12+ Compat | Design includes `--skip-zipline` fallback path producing `"screened_only"` status. Pipeline does NOT hard-fail if Zipline unavailable. |
| #16 | Registry Convergence | Pipeline writes directly to Strategy Registry DB. `optimized_params.json` consumed only by `--from-sweep` resume path (existing files). |
| #24 | Research Pipeline Orchestrator | THIS feature — primary design source. All decisions from spec_phase_issues #24 codified here. |
| #25 | Agent Review Queue | Pipeline accepts `source` parameter; sets `status="agent_review"` when `source="agent"`. Schema extension (`source` column, `"agent_review"` / `"abandoned"` statuses) implemented by this feature. |
| #26 | Agent Decision Report | Pipeline persists `agent_report_json` column in `pipeline_runs` table. Column is NULL for manual runs; populated by Feature 7.1 caller. |

---

## Introduction

The Research Pipeline Orchestrator (Feature 3.8) creates a `ResearchPipeline` class in `src/backtest/pipeline.py` that chains the existing backtesting engines into a unified composition layer. It provides a single programmatic entry point for autonomous strategy validation (sweep → stress test → Zipline → evaluate) and a CLI interface for operator convenience.

The primary consumer is Feature 7.1 (AI Strategy Generation), which needs one function call to test generated strategies end-to-end. Secondary consumers are the operator via CLI and the future dashboard (Feature 6.2).

---

## Glossary

- **Research_Pipeline**: The `ResearchPipeline` class orchestrating end-to-end backtesting workflows via composition of existing engines.
- **Pipeline_Run**: A single invocation of any `run_*()` method, identified by a UUID `pipeline_id`.
- **Candidate**: A single parameter combination from the sweep's top-N output that proceeds through validation.
- **Candidate_Result**: The per-candidate outcome (approved/discarded/error/abandoned) tracked within a pipeline run.
- **Pipeline_Result**: The frozen Pydantic model (`PipelineResult`) returned by pipeline methods containing all step results and metadata.
- **Sweep_Engine**: The existing `SweepEngine` class in `src/backtest/vectorbt_screener.py` performing parameter grid search.
- **Zipline_Engine**: The existing `ZiplinePortfolioEngine` class in `src/backtest/zipline_portfolio_engine.py` performing event-driven simulation.
- **Evaluation_Pipeline**: The existing `EvaluationPipeline` class in `src/backtest/evaluation.py` applying quality gates.
- **Stress_Test_Runner**: The existing `StressTestRunner` class in `src/backtest/stress_test.py` running regime scenarios.
- **Sensitivity_Analyzer**: The existing `SensitivityAnalyzer` class in `src/backtest/sensitivity.py` computing parameter surface stability.
- **Adhoc_Runner**: The existing `AdhocBacktestRunner` class in `src/backtest/adhoc_builder.py` for single-pass backtests.
- **Strategy_Registry_DB**: The SQLite database at `research/strategy_registry.sqlite` storing strategy metadata, metrics, and pipeline run history.
- **Parquet_Store**: The `ParquetStore` class providing historical OHLCV data access.
- **Bundle_Ingest**: The `ZiplineBundleIngest` class converting Parquet data to Zipline-compatible bundles.
- **Stress_Scenario**: A named date-range period used for stress testing (e.g., "COVID crash").
- **Fail_Action**: Per-scenario configuration flag: `"ABANDON"` (hard block) or `"ADVISORY"` (warning only, continue).

---

## Requirements

### Requirement 1: Pipeline Composition and Instantiation

**User Story:** As a researcher, I want a single orchestrator class that composes all existing engines, so that I can run end-to-end validation without manually chaining CLI commands.

#### Acceptance Criteria

1. THE Research_Pipeline SHALL compose instances of Sweep_Engine, Zipline_Engine, Evaluation_Pipeline, Stress_Test_Runner, Sensitivity_Analyzer, and Adhoc_Runner via constructor injection.
2. THE Research_Pipeline SHALL accept `system_config`, `parquet_store`, `sweep_config`, and `bundle_ingest` as constructor parameters.
3. THE Research_Pipeline SHALL maintain no mutable state between method invocations — each `run_*()` call is an independent pipeline run.
4. THE Research_Pipeline SHALL reside in `src/backtest/pipeline.py` and NEVER import from `src/live/`, `src/dashboard/`, or `src/notifications/`.
5. THE Research_Pipeline SHALL use composition over inheritance — it owns engine instances and does NOT subclass any of them.

---

### Requirement 2: Full Pipeline Execution (run_full)

**User Story:** As an AI agent, I want to call a single method that runs sweep → stress test → Zipline → evaluate for a strategy class, so that I can determine pass/fail in one programmatic call.

#### Acceptance Criteria

1. BEFORE executing the sweep step, THE Research_Pipeline SHALL invoke `validate_strategy()` from `src/strategy/validation_gate.py` on the provided strategy class. IF validation returns `is_valid=False`, THEN THE Research_Pipeline SHALL raise `PipelineValidationError` immediately with the full violation list — no further processing SHALL occur.
2. WHEN `run_full()` is invoked with a strategy class, symbols, bar size, and optional date range, THE Research_Pipeline SHALL execute the sweep step producing top-N candidates.
3. WHEN the sweep completes, THE Research_Pipeline SHALL run stress test scenarios (if configured) on each candidate BEFORE the Zipline step.
4. WHEN a stress scenario with `fail_action: "ABANDON"` causes a candidate to fail, THE Research_Pipeline SHALL eliminate that candidate from further processing and record `status="abandoned"` for that candidate.
5. WHEN a stress scenario with `fail_action: "ADVISORY"` causes a candidate to underperform, THE Research_Pipeline SHALL log a warning and continue processing that candidate.
6. WHEN surviving candidates remain after stress testing, THE Research_Pipeline SHALL run each through Zipline_Engine independently with `allocation_weights={strategy_name: 1.0}` and full `initial_capital`.
7. WHEN Zipline simulation completes for surviving candidates, THE Research_Pipeline SHALL run Evaluation_Pipeline on each candidate.
8. THE Research_Pipeline SHALL return a frozen `PipelineResult` Pydantic model containing status, per-candidate results, timing, and a human-readable summary.
9. THE Research_Pipeline SHALL accept a `top_n: int | None` parameter that overrides the sweep config default (capped by `max_zipline_candidates` from config).
10. THE Research_Pipeline SHALL accept a `dry_run: bool = False` parameter that validates inputs, checks data availability, and verifies schema without running computation.
11. THE Research_Pipeline SHALL accept a `source: str = "manual"` parameter controlling the status written to the registry (`"manual"` → `"evaluated"`, `"agent"` → `"agent_review"`).
12. IF the sweep step raises an unrecoverable exception (not a zero-candidate result but an actual error), THEN THE Research_Pipeline SHALL catch the exception, log at ERROR level with `[SYSTEM.DATA]` domain tag, and return a `PipelineResult` with `status="error"` and `error_message` populated.

---

### Requirement 3: Multi-Candidate Processing and Error Isolation

**User Story:** As a researcher, I want the pipeline to process multiple candidates independently so that a failure in one candidate does not block others.

#### Acceptance Criteria

1. WHEN a single candidate raises an exception during Zipline simulation, THE Research_Pipeline SHALL mark that candidate as `"error"`, log the stack trace, and continue processing remaining candidates.
2. WHEN at least one candidate succeeds and at least one fails, THE Research_Pipeline SHALL set the overall pipeline status to `"partial_success"`.
3. THE Research_Pipeline SHALL track per-candidate status in a `CandidateResult` model containing: candidate parameters, status, metrics (if available), and error message (if applicable).
4. THE Research_Pipeline SHALL cap the number of candidates sent to Zipline at `max_zipline_candidates` (configurable, default 5).
5. IF `top_n` is specified and is less than or equal to `max_zipline_candidates`, THEN THE Research_Pipeline SHALL process exactly `top_n` candidates without raising an error.

---

### Requirement 4: Pipeline Result Model

**User Story:** As an AI agent, I want a structured, frozen result object so that I can programmatically determine pass/fail and read diagnostic details.

#### Acceptance Criteria

1. THE Pipeline_Result SHALL be a frozen Pydantic model containing: `strategy_name`, `pipeline_id` (UUID), `status`, `sweep_result`, `stress_test_results`, `zipline_metrics`, `evaluation_result`, `sensitivity_result`, `candidate_results`, `started_at`, `completed_at`, `total_duration_seconds`, `top_n_used`, `symbols_processed`, `summary`, and `discard_reason`.
2. THE Pipeline_Result `status` field SHALL be typed as `Literal["approved", "discarded", "screened_only", "partial_success", "error", "abandoned", "dry_run_passed"]` enforced at the Pydantic model level (not just documentation). Invalid status values SHALL raise a Pydantic `ValidationError` at construction time.
3. WHEN all candidates pass evaluation, THE Pipeline_Result SHALL have `status="approved"`.
4. WHEN all candidates are discarded by evaluators, THE Pipeline_Result SHALL have `status="discarded"` with `discard_reason` populated.
5. WHEN all candidates are abandoned by stress tests (ABANDON action), THE Pipeline_Result SHALL have `status="abandoned"`.
6. WHEN the `--skip-zipline` path is used, THE Pipeline_Result SHALL have `status="screened_only"`.
7. THE Pipeline_Result SHALL include a `summary` field with a one-line human-readable verdict.

---

### Requirement 5: Pipeline Runs Persistence

**User Story:** As a researcher, I want every pipeline run recorded in the Strategy Registry DB so that I can query historical runs and review pipeline outcomes.

#### Acceptance Criteria

1. WHEN a pipeline run completes (success or failure), THE Research_Pipeline SHALL INSERT a row into the `pipeline_runs` table in `strategy_registry.sqlite`.
2. THE `pipeline_runs` table SHALL include columns: `pipeline_id`, `strategy_name`, `status`, `source`, `started_at`, `completed_at`, `duration_seconds`, `top_n_used`, `config_snapshot` (JSON), `sweep_metadata` (JSON), `evaluation_json` (JSON), `stress_test_json` (JSON), `sensitivity_json` (JSON), `error_message`, `agent_report_json`.
3. THE `pipeline_runs` table SHALL have a FOREIGN KEY constraint on `strategy_name` referencing the `strategies` table.
4. WHEN the same pipeline is re-run for the same strategy, THE Research_Pipeline SHALL INSERT a new row (preserving history) rather than overwriting.
5. THE `config_snapshot` column SHALL contain a JSON serialization of the evaluation thresholds and sweep configuration used for this run.
6. ALL SQL operations (INSERT, UPDATE, SELECT) on the `pipeline_runs` table SHALL use parameterized queries with `?` placeholders. String interpolation or f-string construction of SQL statements is FORBIDDEN.
7. THE `pipeline_runs.source` column SHALL record the run provenance (`"manual"` | `"agent"`), mirroring the `source` written to the `strategies` table for the same run, so run history is queryable by provenance without a join.

---

### Requirement 6: Screen-Only Quick Path (run_screen_only)

**User Story:** As a researcher, I want to run only the sweep step for fast exploration without committing to the full pipeline.

#### Acceptance Criteria

1. WHEN `run_screen_only()` is invoked, THE Research_Pipeline SHALL execute only the Sweep_Engine and return a `SweepOutput` directly.
2. THE Research_Pipeline SHALL NOT run stress tests, Zipline simulation, or evaluation during a screen-only invocation.
3. THE Research_Pipeline SHALL NOT write a `pipeline_runs` row for screen-only invocations (sweep already persists its own output).

---

### Requirement 7: Resume from Existing Sweep (run_from_sweep)

**User Story:** As a researcher, I want to skip re-sweeping and resume the pipeline from existing sweep results, so that I save computation time.

#### Acceptance Criteria

1. WHEN `run_from_sweep()` is invoked with a `SweepOutput` object, THE Research_Pipeline SHALL skip the sweep step and proceed with stress test → Zipline → evaluate on the provided candidates.
2. THE Research_Pipeline SHALL validate that the provided `SweepOutput` contains at least one candidate before proceeding.
3. IF the `SweepOutput` contains zero candidates, THEN THE Research_Pipeline SHALL raise an exception with a descriptive error message.
4. WHEN loading a `SweepOutput` from a JSON file (via `--from-sweep`), THE Research_Pipeline SHALL re-validate the deserialized object via `SweepOutput.model_validate()` with strict mode. IF validation fails, THEN THE Research_Pipeline SHALL raise `PipelineValidationError` with the Pydantic validation error details.
5. BEFORE proceeding with stress test → Zipline → evaluate, THE Research_Pipeline SHALL verify that the strategy_name referenced in the provided `SweepOutput` exists in the `strategies` table of the Registry DB. IF the strategy does not exist, THEN THE Research_Pipeline SHALL raise `PipelineValidationError` indicating the strategy must be registered (e.g., via a prior sweep) before pipeline runs can be recorded.

---

### Requirement 8: Skip-Zipline Quick Path

**User Story:** As a researcher, I want a fast validation path that skips expensive Zipline simulation, so that I can quickly screen strategies without full portfolio simulation.

#### Acceptance Criteria

1. WHERE `skip_zipline=True` is specified, THE Research_Pipeline SHALL skip both stress testing and Zipline simulation, returning results based on sweep metrics only.
2. WHEN the skip-zipline path is used, THE Pipeline_Result SHALL have `status="screened_only"` to distinguish from fully-validated strategies.
3. THE Research_Pipeline SHALL still persist a `pipeline_runs` row with `status="screened_only"` for audit purposes.

---

### Requirement 9: Ad-Hoc Single-Pass Execution (run_adhoc)

**User Story:** As an AI agent, I want to run a single-parameter-set backtest quickly for iterative refinement before committing to a full sweep.

#### Acceptance Criteria

1. WHEN `run_adhoc()` is invoked with a `ParameterSpace` and dataset parameters, THE Research_Pipeline SHALL delegate to `AdhocBacktestRunner` and return a `list[AdhocBacktestResult]` (one per symbol). Each `AdhocBacktestResult` exposes its metrics via its `.metrics` field. (Per design refinement R2, this supersedes any "metrics dictionary" phrasing to satisfy Req 15.1, which forbids returning raw dicts.)
2. THE Research_Pipeline SHALL NOT run sweep, Zipline, or evaluation for ad-hoc invocations.
3. THE `run_adhoc()` method SHALL be strictly single-combination — no range-based sweeps permitted.
4. IF the provided `ParameterSpace` contains any `ParamRange` that expands to more than one value (`len(generate_values()) > 1`, i.e. `step > 0` and `start != stop`), THEN THE Research_Pipeline SHALL raise `PipelineValidationError` with a message listing the offending parameter keys and instructing the caller to use `run_screen_only()` for grid searches.

---

### Requirement 10: Sweep with Reference Parameters (run_sweep_with_reference)

**User Story:** As an AI agent, I want to run a sweep that guarantees my reference parameters are included in the grid, so that I can compare the optimum against my baseline.

#### Acceptance Criteria

1. WHEN `run_sweep_with_reference()` is invoked, THE Research_Pipeline SHALL inject the `reference_params` into the sweep grid before execution.
2. THE Research_Pipeline SHALL return a full `SweepOutput` with the reference params identifiable in the results.
3. IF the reference params are already within the grid, THE Research_Pipeline SHALL NOT duplicate them.

---

### Requirement 11: Sensitivity Analysis Delegation (run_sensitivity)

**User Story:** As a researcher, I want to run parameter sensitivity analysis on completed sweep results through the pipeline interface.

#### Acceptance Criteria

1. WHEN `run_sensitivity()` is invoked with a `SweepOutput` and target metric, THE Research_Pipeline SHALL delegate to `SensitivityAnalyzer` and return a `SensitivityResult`.
2. IF the `SweepOutput` does not contain sufficient grid data for analysis, THEN THE Research_Pipeline SHALL raise an exception with a descriptive error.

---

### Requirement 12: Stress Test Scenario Execution (run_stress_test_scenarios)

**User Story:** As an AI agent, I want to run stress tests for a single parameter set across predefined scenarios, so that I can characterize regime behaviour.

#### Acceptance Criteria

1. WHEN `run_stress_test_scenarios()` is invoked with a strategy class, parameters, and scenario list, THE Research_Pipeline SHALL delegate to `StressTestRunner` and return a list of `StressTestResult`.
2. THE Research_Pipeline SHALL pass each scenario independently to the stress test runner.
3. THE Research_Pipeline SHALL NOT abort on individual scenario failures — all scenarios complete and results are returned.

---

### Requirement 13: Re-Evaluation (run_evaluate_only)

**User Story:** As a researcher, I want to re-evaluate a registered strategy with current config thresholds without re-running the full pipeline.

#### Acceptance Criteria

1. WHEN `run_evaluate_only()` is invoked with a strategy name, THE Research_Pipeline SHALL load the strategy's metrics from the Registry DB and run the Evaluation_Pipeline against current thresholds.
2. THE Research_Pipeline SHALL return an `EvaluationResult` reflecting the current evaluation configuration.
3. IF the strategy name does not exist in the registry, THEN THE Research_Pipeline SHALL raise an exception.

---

### Requirement 14: CLI Entry Point

**User Story:** As an operator, I want CLI commands to invoke the pipeline, so that I can run end-to-end validation from the terminal.

#### Acceptance Criteria

1. WHEN `research.py pipeline --strategy <name> --symbols <syms> --bar-size <size>` is invoked, THE Research_Pipeline SHALL execute `run_full()` with the specified parameters.
2. WHEN `--top-n <N>` is specified, THE Research_Pipeline SHALL override the default top-N from sweep config.
3. WHEN `--from-sweep <path>` is specified, THE Research_Pipeline SHALL load the `SweepOutput` from the JSON file and invoke `run_from_sweep()`.
4. WHEN `--from-sweep <path>` is specified, THE CLI SHALL validate that the resolved absolute path is located within the project's `research/` directory (via `Path.resolve()` prefix check). IF the path resolves outside this boundary, THEN THE CLI SHALL raise `PipelineValidationError` with a message indicating the path must be within the research directory.
5. WHEN `--skip-zipline` is specified, THE Research_Pipeline SHALL invoke the skip-zipline quick path.
6. WHEN `--dry-run` is specified, THE Research_Pipeline SHALL validate inputs and report data availability without running computation.
7. WHEN `--start <date>` and `--end <date>` are specified, THE Research_Pipeline SHALL constrain the date range for the pipeline run.
8. THE CLI SHALL print a structured summary to stdout upon completion including status, duration, and key metrics.

---

### Requirement 15: Agent-Compatible Interface

**User Story:** As an AI agent, I want the pipeline to return structured results, raise clean exceptions, and never prompt for input, so that I can operate autonomously.

#### Acceptance Criteria

1. THE Research_Pipeline SHALL return Pydantic models from all `run_*()` methods — never raw dicts or unstructured data.
2. THE Research_Pipeline SHALL raise typed exceptions (subclasses of a `PipelineError` base) with diagnostic context on failures.
3. THE Research_Pipeline SHALL define `PipelineError` as a new exception class in `src/core/errors.py` with subclasses `PipelineValidationError` (for input/config failures) and `PipelineExecutionError` (for runtime step failures). All pipeline exceptions SHALL be subclasses of `PipelineError`.
4. THE Research_Pipeline SHALL NEVER call `sys.exit()`, `input()`, `print()`, or write to stdout directly.
5. THE Research_Pipeline SHALL NEVER import or invoke interactive prompts.
6. THE Research_Pipeline SHALL use `logging.getLogger(__name__)` for all diagnostic output with the `[SYSTEM.DATA]` domain tag.

---

### Requirement 16: Strategy Registry Schema Extension

**User Story:** As a system architect, I want the pipeline to extend the registry schema with source tracking and agent-specific statuses, so that agent-generated strategies are distinguishable from manual ones.

#### Acceptance Criteria

1. WHEN Feature 3.8 is initialized, THE Research_Pipeline SHALL ensure the `pipeline_runs` table exists in `strategy_registry.sqlite` (CREATE TABLE IF NOT EXISTS).
2. THE Research_Pipeline SHALL add a `source` column to the `strategies` table (`TEXT NOT NULL DEFAULT 'manual'`) if not already present.
3. WHEN `source="agent"` is specified, THE Research_Pipeline SHALL write `status="agent_review"` for passing strategies instead of `"evaluated"`.
4. WHEN all candidates are abandoned via stress test ABANDON scenarios, THE Research_Pipeline SHALL write `status="abandoned"` to the registry.
5. THE Research_Pipeline SHALL write the `top_n_used` integer to the `pipeline_runs` table for historical queryability.

---

### Requirement 17: Dry-Run Validation

**User Story:** As a researcher, I want to validate pipeline inputs and data availability before committing to a long computation, so that I catch configuration errors early.

#### Acceptance Criteria

1. WHEN `dry_run=True` is specified on `run_full()`, THE Research_Pipeline SHALL validate: strategy class structure, symbol availability in ParquetStore, date range coverage, sweep configuration schema, and Zipline bundle accessibility.
2. WHEN dry-run validation succeeds, THE Research_Pipeline SHALL return a `PipelineResult` with `status="dry_run_passed"` and zero duration.
3. IF dry-run validation detects missing data or invalid configuration, THEN THE Research_Pipeline SHALL raise an exception listing all validation failures.

---

### Requirement 18: Convenience Alias on Sweep Command

**User Story:** As an operator, I want a `--full-pipeline` flag on the existing `research.py sweep` command as a convenience alias, so that I can trigger the full pipeline from a familiar command.

#### Acceptance Criteria

1. WHEN `research.py sweep --strategy <name> --symbols <syms> --full-pipeline` is invoked, THE CLI SHALL execute the full pipeline (`run_full()`) instead of a standalone sweep.
2. IF both `--full-pipeline` and `--verbose` are specified simultaneously, THEN THE CLI SHALL raise an argparse error and terminate with exit code 2 (argparse emits its standard "argument --full-pipeline: not allowed with argument --verbose" message). Per design refinement R4, `--verbose` is the only sweep-only flag in the mutually exclusive group — `--export-csv` does not exist on the `sweep` subcommand.

---

### Requirement 19: Transaction Boundary per Step

**User Story:** As a system architect, I want each pipeline step to commit its results independently, so that partial progress is preserved on failure.

#### Acceptance Criteria

1. WHEN the sweep step completes, THE Research_Pipeline SHALL ensure sweep results are persisted before proceeding to stress tests.
2. WHEN the Zipline step completes for a candidate, THE Research_Pipeline SHALL ensure that candidate's registry entry is updated before proceeding to evaluation.
3. IF a later step fails, THE Research_Pipeline SHALL NOT rollback results from earlier completed steps.
4. THE Research_Pipeline SHALL log a WARNING when a step fails, noting which prior steps completed successfully.

---

### Requirement 20: Timing and Observability

**User Story:** As a researcher, I want pipeline execution times and step durations recorded, so that I can identify performance bottlenecks.

#### Acceptance Criteria

1. THE Research_Pipeline SHALL record `started_at` and `completed_at` as ISO 8601 UTC timestamps in every `PipelineResult`.
2. THE Research_Pipeline SHALL compute `total_duration_seconds` as a float64 value.
3. THE Research_Pipeline SHALL log step-level timing at INFO level: sweep duration, stress test duration, Zipline duration per candidate, evaluation duration.
4. THE Research_Pipeline SHALL use `time.perf_counter()` for timing measurements (research path, not money path — float64 acceptable).

---

## Non-Functional Requirements

### NFR-1: Performance

1. THE Research_Pipeline SHALL impose no measurable overhead beyond the sum of its constituent engine runtimes (orchestration logic is pure coordination, not computation).
2. THE Research_Pipeline SHALL execute Zipline candidates sequentially (not parallel) — acceptable for research path.

### NFR-2: Reliability

1. IF the Python process crashes mid-pipeline, partial results already committed to the Registry DB SHALL remain intact and queryable.
2. THE Research_Pipeline SHALL handle SQLite `BUSY` errors with a configurable retry (3 attempts, 100ms backoff).

### NFR-3: Portability

1. THE Research_Pipeline SHALL use `pathlib.Path` for all filesystem operations.
2. THE Research_Pipeline SHALL function identically on Windows and Linux without platform-specific code.

### NFR-4: Security

1. THE Research_Pipeline SHALL NEVER import from `src/live/`, `src/dashboard/`, or `src/notifications/`.
2. THE Research_Pipeline SHALL validate all inputs via Pydantic before delegating to engines.

---

## Edge Cases & Failure Modes

| Edge Case | Expected Behavior |
|---|---|
| Strategy class fails validation gate | Raise `PipelineError` before sweep starts; no DB writes |
| ParquetStore has no data for requested symbols | Raise `PipelineError` listing missing symbols |
| Sweep produces zero viable candidates (all pruned) | Return `PipelineResult` with `status="discarded"`, `summary="No viable candidates found in sweep"` |
| Zipline unavailable (import error) and `skip_zipline=False` | Raise `PipelineError` suggesting `--skip-zipline` |
| All top-N candidates fail Zipline with exceptions | Return `PipelineResult` with `status="error"` |
| Database locked by another process | Retry 3 times with 100ms backoff; raise on exhaustion |
| `top_n` exceeds available candidates from sweep | Use all available candidates (no error); `top_n_used` reflects actual count |
| Date range has zero trading days | Raise `PipelineError` during validation |
| Strategy has been previously evaluated (re-run) | Insert new `pipeline_runs` row; update strategy status per latest evaluation |
| Stress test scenario data not available in ParquetStore | Log WARNING, skip that scenario, continue with remaining |
| Sweep step raises an exception (data error, computation failure) | Return `PipelineResult` with `status="error"`, `error_message` populated with the exception details, `sweep_result=None`. Distinguish from zero-candidate discard (which returns `status="discarded"`). |
| Bundle ingest fails for a symbol | Raise `PipelineError` for that symbol; log which symbols succeeded |
| Dry run on strategy with all data available | Return success result with no computation performed |
| `source="agent"` with all candidates discarded | Write `status="discarded"` (not `"agent_review"`) — only passing strategies get `"agent_review"` |

---

## Acceptance Criteria Summary

| ID | Criterion | Testable As |
|---|---|---|
| AC-1 | `run_full()` returns `PipelineResult` with correct status for all-pass scenario | Property test |
| AC-2 | `run_full()` returns `PipelineResult` with `status="discarded"` when all evaluators reject | Example test |
| AC-3 | Single candidate Zipline failure does not block remaining candidates | Example test |
| AC-4 | `pipeline_runs` row written for every completed pipeline run | Example test |
| AC-5 | `--skip-zipline` produces `status="screened_only"` | Example test |
| AC-6 | `source="agent"` produces `status="agent_review"` for passing strategies | Example test |
| AC-7 | Stress test ABANDON scenario eliminates candidate before Zipline | Example test |
| AC-8 | `dry_run=True` validates without computation | Example test |
| AC-9 | `run_adhoc()` rejects range-based ParameterSpace | Edge case test |
| AC-10 | Per-step transaction boundaries preserve partial results on later failure | Integration test |
| AC-11 | Pipeline composes engines without circular imports | Static analysis |
| AC-12 | `PipelineResult` is frozen (immutable after creation) | Property test |
| AC-13 | `run_from_sweep()` skips sweep and processes provided candidates | Example test |
| AC-14 | CLI `--from-sweep` loads JSON and invokes correct pipeline path | Integration test |
| AC-15 | `max_zipline_candidates` caps the number of Zipline runs | Example test |
| AC-16 | `--from-sweep` path outside `research/` directory raises `PipelineValidationError` | Security test |
| AC-17 | Deserialized SweepOutput from file re-validated via strict Pydantic model | Security test |
| AC-18 | Sweep exception produces `status="error"` (not `"discarded"`) | Error isolation test |
| AC-19 | `run_adhoc()` with multi-value ParamRange raises `PipelineValidationError` with parameter names | Edge case test |
| AC-20 | `run_from_sweep()` with unregistered strategy raises `PipelineValidationError` | Integration test |
| AC-21 | Validation gate invoked BEFORE sweep — invalid strategy blocked immediately | Security test |
| AC-22 | `--full-pipeline` combined with `--verbose` produces argparse error (exit code 2) | CLI test |
| AC-23 | `PipelineResult` rejects invalid status string at construction time via Literal type | Property test |
| AC-24 | All pipeline_runs SQL uses parameterized queries (no string interpolation) | Code review |
