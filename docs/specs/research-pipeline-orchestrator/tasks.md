# Implementation Plan: Research Pipeline Orchestrator (Feature 3.8)

## Overview

Leaf-first implementation of the Research Pipeline Orchestrator, a composition layer in `src/backtest/pipeline.py` that chains the six existing research engines into an end-to-end `validate → sweep → stress test → Zipline → evaluate → persist` workflow. Layer 0 adds zero-dependency leaf modules (the pipeline exception family, the pipeline config models, `BaseStrategy` parameter support, and the empty test module). Layer 1 creates the pipeline-local frozen result models, the module-level path-confinement helper, and the four additive/default-preserving engine signature extensions. Layer 2 builds the `ResearchPipeline` constructor (all heavy init: DDL ensure, registry probe, six engine instantiations, one-time Zipline compatibility check, winner-weight semantic validation), the registry schema, and the private orchestration helpers. Layer 3 implements the eight public `run_*` methods. Layer 4 wires the `research.py pipeline` subcommand, the `sweep --full-pipeline` alias, and package exports. Layer 5 adds end-to-end integration tests and the final verification gate. Property-based tests (Hypothesis) validate all 40 correctness properties from the design document — one property test per property.

## Tasks

- [x] 1. Layer 0 — Leaf modules (zero internal dependencies)
  - [x] 1.1 Add pipeline exception family to `src/core/errors.py`
    - Add `PipelineError(Exception)` base with `message: str` field and `__init__(self, message: str)` constructor — the single family root so agent callers catch all pipeline failures with one `except`
    - Add `PipelineValidationError(PipelineError)` with `violations: list[str] | None = None` attribute, an `__init__(self, message, violations=None)`, and a custom `__str__` that appends the bullet-formatted violation list when present
    - Add `PipelineExecutionError(PipelineError)` for runtime step failures that abort the whole run
    - Update `__all__` to include `"PipelineError"`, `"PipelineExecutionError"`, `"PipelineValidationError"` (maintain alphabetical order)
    - **Requirement Trace**: Req 15.2, 15.3
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/errors.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add pipeline config models to `src/core/config.py`
    - Add `re` and `math` imports at module top for the structural validators
    - Add `StressTestThresholdsConfig(BaseModel)` (`frozen`): `max_drawdown_floor` (`le=0.0`, default -0.80), `min_trades_per_scenario` (`ge=0`, default 1), `equity_survival_floor` (`gt=0.0, lt=1.0`, default 0.30)
    - Add `WinnerSelectionConfig(BaseModel)` (`frozen`) — STRUCTURAL validation only per Q14, NO `src/backtest/` imports: `mode: Literal["single","weighted","composite_score"]`, `metric: str` with `pattern=r"^[a-z][a-z0-9_]*$"`, `weights: dict[str, float]` with a `@field_validator` enforcing non-empty, key-pattern, finite, non-negative, positive-sum
    - Add `PipelineConfig(BaseModel)` (`frozen`): `max_zipline_candidates` (`ge=1, le=25`, default 5), nested `stress_test_thresholds`, nested `winner_selection`, `sqlite_retry_attempts` (`ge=1, le=10`, default 3), `sqlite_retry_backoff_ms` (`ge=0, le=5000`, default 100)
    - Add `fail_action: Literal["ABANDON","ADVISORY"] = "ADVISORY"` to the existing `StressTestScenarioConfig` (Q6 — default keeps every existing YAML valid)
    - Add `pipeline: PipelineConfig = Field(default_factory=PipelineConfig)` field to `SystemConfig`
    - **Requirement Trace**: Req 2.4, 2.5, 3.4, 5.5, NFR-2.2 (design Q6, Q14)
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Medium

  - [x] 1.3 Add `parameters` support to `src/strategy/base.py`
    - Add `__init__(self, parameters: dict[str, float] | None = None)` storing a defensive copy into `self._parameters` (empty dict when `None`) so every existing zero-arg strategy and determinism check keeps working
    - Add a read-only `@property parameters` returning a defensive copy (Q4 — callers cannot mutate internal state; satisfies `ZiplinePortfolioEngine._validate_strategies()` which requires a JSON-serializable `dict`)
    - No monkey-patching, no runtime attribute injection
    - **Requirement Trace**: Req 2.6 (design Q4)
    - **Files Modified**: `src/strategy/base.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/strategy/base.py`
    - **Estimated Complexity**: Low

  - [x] 1.4 Create empty test module `tests/unit/backtest/test_pipeline.py`
    - Empty test module establishing the unit/property test infrastructure for the pipeline
    - Add module docstring: `"""Unit and property tests for the Research Pipeline Orchestrator (Feature 3.8)."""`
    - **Requirement Trace**: N/A (test infrastructure)
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.backtest.test_pipeline"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/core/errors.py src/core/config.py src/strategy/base.py` (zero violations) and `python -c "import tests.unit.backtest.test_pipeline"`.

- [x] 3. Layer 1 — Pipeline-local models, path helper, and engine signature extensions
  - [x] 3.1 Create `src/backtest/pipeline.py` scaffold with data models and `resolve_sweep_path()`
    - Create the module with `from __future__ import annotations` first, the module docstring stating "no imports from src/live, src/dashboard, src/notifications; no print/sys.exit/input", stdlib imports (`json`, `logging`, `sqlite3`, `time`, `uuid`, `datetime`, `pathlib.Path`), and `TYPE_CHECKING`-guarded engine/model imports so module import stays light (no `vectorbt`/`zipline`)
    - Define `logger = logging.getLogger(__name__)` and `_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}`
    - Define `PipelineStatus`, `CandidateStatus`, `PipelineSource` `Literal` aliases
    - Implement `CandidateResult(BaseModel)` (`frozen`) with the design's fields (symbol, rank, parameters, status, composite_score, winner_score, is_winner, zipline_metrics, evaluation_result, stress_test_results, abandon_reason, advisory_warnings, error_message, duration fields)
    - Implement `PipelineResult(BaseModel)` (`frozen`) with the design's fields (strategy_name, pipeline_id, status, source, sweep_results, stress/zipline/evaluation aggregates, candidate_results, started_at/completed_at ISO 8601 UTC, total_duration_seconds float64, top_n_used, symbols_processed, summary, discard_reason, error_message, winner_symbol, winner_rank)
    - Populate `__all__` with `CandidateResult`, `CandidateStatus`, `PipelineResult`, `PipelineStatus`, `ResearchPipeline` (alphabetical)
    - Implement the module-level `resolve_sweep_path(raw_path, project_root)` helper: `Path.resolve()` to collapse `..`/symlinks/drive-relative segments, then containment via `Path.relative_to(project_root/"research")` (never string-prefix matching), plus an `is_file()` check — raising `PipelineValidationError` on any failure
    - The models are the frozen Pydantic return types for all `run_*` methods (Req 15.1); the module docstring codifies the no-`print`/no-`sys.exit`/no-`input` rule (Req 15.4, 15.5)
    - **Requirement Trace**: Req 1.4, 3.3, 4.1, 4.2, 14.4, 15.1, 15.4, 15.5, 15.6, 20.1, 20.2, NFR-3.1, NFR-3.2, NFR-4.1
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Add `allowed_statuses` and `params_override` to `src/backtest/stress_test.py`
    - Add `allowed_statuses: frozenset[str] | None = None` to `StressTestRunner.__init__`; `None` preserves the existing `frozenset({"evaluated", "agent_review"})` module default so the current CLI stays byte-identical (Q2)
    - Add `params_override: dict[str, float] | None = None` to `run_single()` and `run_scenarios()`; when provided, `run_single()` skips the registry read entirely and uses the passed dict, skipping the bar-size-mismatch WARNING and recording a DEBUG line that params came from the caller (Q3)
    - Both changes strictly additive and default-preserving — no existing caller changes
    - **Requirement Trace**: Req 2.3, 12.2 (design Q2, Q3)
    - **Files Modified**: `src/backtest/stress_test.py`
    - **Dependencies**: None (additive, default-preserving extension)
    - **Testing Criteria**: `ruff check src/backtest/stress_test.py`
    - **Estimated Complexity**: Medium

  - [x] 3.3 Add `persist` flag to `src/backtest/zipline_portfolio_engine.py`
    - Add `persist: bool = True` to `run()`; make Step 12 (`_persist_to_registry`) conditional on `persist` while leaving Step 6 (`_init_registry_db`) unconditional (idempotent DDL, returned metrics unaffected) (Q10)
    - Default `True` keeps every existing caller unchanged; the pipeline passes `persist=False` for per-candidate isolated simulation
    - **Requirement Trace**: Req 2.6, 16.4 (design Q10)
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: None (additive, default-preserving extension)
    - **Testing Criteria**: `ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Low

  - [x] 3.4 Add `parameter_space_override` to `src/backtest/vectorbt_screener.py`
    - Add `parameter_space_override: ParameterSpace | None = None` to `run_sweep()`; one branch in the existing space-resolution block — when not `None`, use it and log at INFO that the grid came from the caller, otherwise resolve `strategy_class.parameter_space` exactly as today (Q13)
    - Everything downstream (grid build, source hash, ranking, serialization) untouched; default preserves current behaviour
    - **Requirement Trace**: Req 10.1 (design Q13)
    - **Files Modified**: `src/backtest/vectorbt_screener.py`
    - **Dependencies**: None (additive, default-preserving extension)
    - **Testing Criteria**: `ruff check src/backtest/vectorbt_screener.py`
    - **Estimated Complexity**: Low

  - [x]* 3.5 Write property test for result-model immutability (Property 8)
    - **Property 8: PipelineResult immutability** — for any validly constructed `PipelineResult` or `CandidateResult` and any of its field names, attribute assignment raises a Pydantic validation error, leaving the instance unchanged
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 8: PipelineResult immutability`
    - **Validates: Requirements 2.8, 4.1**
    - **Requirement Trace**: Req 2.8, 4.1
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_8_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.6 Write property test for invalid-status rejection (Property 17)
    - **Property 17: Invalid status strings are rejected at construction** — for any string, constructing a `PipelineResult` with that value as `status` succeeds iff it is one of the seven `PipelineStatus` literals; the same holds for `CandidateResult.status` over the five `CandidateStatus` literals
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 17: Invalid status strings are rejected at construction`
    - **Validates: Requirements 4.2**
    - **Requirement Trace**: Req 4.2
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_17_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.7 Write property test for `--from-sweep` path confinement (Property 33)
    - **Property 33: --from-sweep path confinement** — for any path string, the resolver accepts it iff `Path.resolve()` yields a path that is `relative_to(project_root/"research")` and refers to a file; every rejection raises `PipelineValidationError` and reads no file. Traversal sequences, absolute escapes, sibling-prefix directories (`research_evil/`), and out-of-boundary symlinks are all rejected
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 33: --from-sweep path confinement`
    - Use the design's `st_traversal_path` adversarial family
    - **Validates: Requirements 14.4**
    - **Requirement Trace**: Req 14.4
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_33_"`
    - **Estimated Complexity**: High

  - [x]* 3.8 Write unit tests for engine signature-extension backward compatibility
    - `StressTestRunner(allowed_statuses=None)` preserves `{evaluated, agent_review}` (Q2)
    - `params_override` supplied → `_load_strategy_params` never called (Q3)
    - `ZiplinePortfolioEngine.run(persist=False)` → zero `strategies` writes; `persist=True` → unchanged behaviour (Q10)
    - `run_sweep(parameter_space_override=None)` resolves `strategy_class.parameter_space` exactly as before (Q13)
    - `BaseStrategy.parameters` returns a copy — mutating it leaves internal state unchanged; zero-arg construction of an existing implementation still works (Q4)
    - **Requirement Trace**: Req 2.3, 2.6, 10.1, 12.2 (design Q2, Q3, Q4, Q10, Q13)
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 1.3, 3.2, 3.3, 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "backward_compat"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all tests pass: `ruff check src/backtest/pipeline.py src/backtest/stress_test.py src/backtest/zipline_portfolio_engine.py src/backtest/vectorbt_screener.py` & `pytest tests/unit/backtest/test_pipeline.py -v` and verify 100% pass rate.

- [x] 5. Checkpoint — Models, path helper, and engine extensions complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_pipeline.py -v`

- [x] 6. Layer 2 — ResearchPipeline construction, schema, and private helpers
  - [x] 6.1 Implement DDL constants, `_ensure_schema()`, and `_ensure_source_column()`
    - Define the `CREATE TABLE IF NOT EXISTS` DDL constants for `pipeline_runs` and `pipeline_candidates` (candidate PK is `(pipeline_id, rank, symbol)` because rank restarts per symbol), plus the four indices
    - Implement `_ensure_schema()` running both `CREATE TABLE IF NOT EXISTS`, the indices, applying WAL/`synchronous=NORMAL`/`busy_timeout=5000` PRAGMAs, and calling `_ensure_source_column()`
    - Implement `_ensure_source_column(conn)`: `PRAGMA table_info(strategies)` introspection (table name is a source literal — no injection surface), then a guarded `ALTER TABLE strategies ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'` only when absent; idempotent on re-run
    - Init-time only — never invoked from any `run_*` method
    - **Requirement Trace**: Req 5.2, 5.3, 16.1, 16.2
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: Medium

  - [x] 6.2 Implement `ResearchPipeline.__init__()` with all heavy initialization
    - Constructor signature: `(system_config, parquet_store, sweep_config, bundle_ingest, project_root=None)` — constructor injection only, composition (subclasses nothing, MRO depth 1)
    - Load-bearing order: store immutable config and resolve `project_root`/registry path; call `_ensure_schema()` (creates the DB file if absent — MUST precede engine construction because `StressTestRunner` raises when the file is missing); probe registry reachability (`SELECT 1`); instantiate the six engines (Sweep, StressTest with `allowed_statuses`, Zipline, Evaluation, Sensitivity, Adhoc); call `bundle_ingest.check_compatibility()` EXACTLY ONCE and store the verdict (Q9); call `_build_winner_weights()` semantic validation (Q14)
    - Raise `PipelineValidationError` for unknown winner metric, `PipelineExecutionError` for registry unreachable/DDL failure; let `ZiplineCompatibilityError` propagate unwrapped
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.5, 15.3, 16.1, 16.2 (design Q9, Q14)
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: High

  - [x] 6.3 Implement `_build_evaluator_chain()` and `_build_winner_weights()`
    - `_build_evaluator_chain()`: instantiate evaluators from the public `EVALUATOR_REGISTRY` using `config.backtest.evaluation_metrics` / `evaluator_thresholds`, with zero side effects — no archival, no registry write (Decision E1, Q15)
    - `_build_winner_weights()`: when `mode == "weighted"` verify every `weights` key is a `MetricWeights` field (else `PipelineValidationError` naming unknown keys), and when `mode == "single"` verify `metric` is a `METRIC_REGISTRY` key; merge the config weights over an all-zero base (`dict.fromkeys(MetricWeights.model_fields, 0.0)`) so unspecified metrics carry zero weight, returning a real `MetricWeights` (Q14)
    - Both init-time only
    - **Requirement Trace**: Req 2.7, 4.1 (design Q14, Q15)
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: Medium

  - [x] 6.4 Implement sweep-input helpers `_resolve_top_n()`, `_load_sweep_outputs()`, `_augment_parameter_space()`
    - `_resolve_top_n(top_n)`: `min(top_n or sweep_config.selection.top_n, pipeline.max_zipline_candidates)`, always `>= 1`, never exceeding the cap, no error when `top_n <= max_zipline_candidates`
    - `_load_sweep_outputs(paths)`: read each path and `SweepOutput.model_validate_json()` (strict), keyed by symbol; wrap `pydantic.ValidationError` as `PipelineValidationError` with detail (Q1, Req 7.4)
    - `_augment_parameter_space(strategy_class, reference_params)`: resolve the declared grid, leave on-grid keys untouched (`math.isclose`), widen off-grid axes via an explicit value list preserving all original values, raise `PipelineValidationError` naming un-alignable keys and the declared axis names (Q13, Req 10.1–10.3)
    - **Requirement Trace**: Req 2.9, 3.4, 3.5, 7.4, 10.1, 10.3
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: Medium

  - [x] 6.4b Implement `_parameter_space_to_adhoc_config()`
    - Collapse each `ParamRange` in the `ParameterSpace` to its single scalar via `generate_values()[0]` (only reached after `run_adhoc`'s range-rejection guard has confirmed every axis is single-valued), producing the `AdhocConfig.parameters: dict[str, float]`
    - Map each `IndicatorDef` → `AdhocIndicatorDef`, and carry `entry_rule`, `exit_rule`, `short_entry_rule`, `short_exit_rule` through unchanged
    - `AdhocIndicatorDef` enforces `^[a-z_][a-z0-9_]*$` on `func`/`input_col`/`output_name` (stricter than `IndicatorDef`'s `min_length=1`); wrap any resulting `pydantic.ValidationError` as `PipelineValidationError` naming the offending indicator fields, so `run_adhoc` fails cleanly rather than leaking a raw Pydantic error (G-2, consistent with Property 35)
    - Thread `strategy_label` and `notes` into the returned `AdhocConfig`
    - **Requirement Trace**: Req 9.1, 9.2, 15.2
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: Medium

  - [x] 6.5 Implement per-candidate step helpers `_run_stress_for_candidate()`, `_breaches_thresholds()`, `_run_zipline_for_candidate()`, `_evaluate_candidate()`
    - `_run_stress_for_candidate(...)`: run scenarios with `params_override`, return `(results, abandoned_flag, advisory_warnings)`; skip a scenario whose data is missing (log WARNING, continue)
    - `_breaches_thresholds(result)`: compare against `StressTestThresholdsConfig`, return `(breached, reason)`
    - `_run_zipline_for_candidate(...)`: instantiate the strategy with candidate params, call `run(persist=False, allocation_weights={name: 1.0})` with full unscaled `initial_capital`, extract `per_strategy_metrics[name]` (correction C2)
    - `_evaluate_candidate(...)`: in-memory OR-gate over the evaluator chain (no archival, no registry write)
    - Source the scenarios from `config.stress_test.scenarios` (the only place `fail_action` lives) and build a `name → fail_action` map once; the runtime `StressScenario` objects carry `name` but no `fail_action`
    - After running, correlate each returned `StressTestResult` back to its config scenario by `scenario_name` to look up `fail_action`: `_breaches_thresholds()` decides IF a threshold was breached; the correlated `fail_action` decides the CONSEQUENCE — `ABANDON` → candidate `status="abandoned"`, excluded from Zipline; `ADVISORY` → WARNING + append to `advisory_warnings`, candidate continues
    - A `StressTestResult` whose `scenario_name` matches no config scenario is treated as ADVISORY by default
    - **Requirement Trace**: Req 2.3, 2.4, 2.5, 2.6, 2.7
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Tasks 6.2, 6.3 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: High

  - [x] 6.6 Implement resolution helpers `_compute_winner_scores()`, `_resolve_status()`, `_map_source_to_status()`, `_build_summary()`, `_sanitize_error()`
    - `_compute_winner_scores(eligible)`: mode dispatch — `single` (signed metric), `weighted` (reuse `RankingEngine.rank()` over a throwaway `SweepConfig`), `composite_score` (carry through); ties break composite_score → rank → symbol
      - For `weighted` mode, construct the throwaway `SweepConfig` with `polarity=self._sweep_config.polarity` so negative-polarity metrics (drawdown durations, volatility) rank correctly (IM-1)
      - If `RankingEngine.rank()` returns an empty list (every eligible candidate had all-NaN Zipline metrics and was excluded), select no winner: leave `winner_symbol`/`winner_rank` as `None`, persist every candidate with `is_winner=0`, and let status resolution proceed normally (G-3)
    - `_resolve_status(candidates)`: the exact precedence chain from the design (rows 5–10: `partial_success` when ≥1 approved and ≥1 not; else all-same-kind; else highest of `abandoned > error > discarded`)
    - `_map_source_to_status(source, status)`: `manual→evaluated`, `agent→agent_review`; `abandoned`/`discarded` pass through unmapped
    - `_build_summary(status, candidates)`: one-line, no newline, contains the resolved status string (Req 4.7)
    - `_sanitize_error(exc)`: `f"{type(exc).__name__}: {exc}"` only; full traceback goes to `logger.exception` (tech §7)
    - **Requirement Trace**: Req 2.11, 3.2, 4.3, 4.4, 4.5, 4.7, 15.2, 16.3, 16.4
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: High

  - [x] 6.7 Implement persistence helpers `_persist_candidates()`, `_persist_winner_status()`, `_persist_run()`, `_execute_with_retry()`
    - `_persist_candidates(pipeline_id, candidates)`: parameterized batch `INSERT` into `pipeline_candidates`, one transaction
    - `_persist_winner_status(strategy_name, status, source)`: the single `UPDATE strategies` per run
    - `_persist_run(result)`: build the `config_snapshot` via `json.dumps(..., sort_keys=True)` excluding any `ibkr`/`llm`/`notifications` section, run the FK precondition `SELECT 1 FROM strategies WHERE strategy_name = ?` (raise `PipelineValidationError` if absent), then `INSERT` a new `pipeline_runs` row (never REPLACE), populate the `pipeline_runs.source` column with the run's `source` ("manual"|"agent"), mirroring the `strategies.source` write
    - `_execute_with_retry(operation)`: 3 attempts (configurable) with 100 ms backoff on `SQLITE_BUSY`/`locked` only; other `OperationalError` raised immediately; raise `PipelineExecutionError` on exhaustion
    - ALL SQL parameterized with `?` placeholders — never f-string/`%`/`.format()`/concatenation
    - **Requirement Trace**: Req 5.1, 5.4, 5.5, 5.6, 7.5, 16.4, 16.5, 19.1, 19.2, NFR-2.1, NFR-2.2
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: High

  - [x] 6.8 Implement `_dry_run_checks()`
    - Batch-collect ALL validation failures (strategy class structure, symbol availability in ParquetStore, date-range coverage, sweep-config schema, Zipline bundle accessibility) — no fail-on-first
    - Return the accumulated violation list for the caller to raise as a single `PipelineValidationError`
    - **Requirement Trace**: Req 17.1, 17.3
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/pipeline.py`
    - **Estimated Complexity**: Medium

  - [x]* 6.9 Write property test for candidate-count clamping and capping (Property 9)
    - **Property 9: Candidate count clamping and capping** — for any `top_n`, `sweep_config.selection.top_n`, `max_zipline_candidates`, and available candidate count, the resolved count equals `min(top_n or config_top_n, max_zipline_candidates)`, is `>= 1`, never exceeds the cap, raises no exception when `top_n <= max_zipline_candidates`, and the per-symbol Zipline invocation count equals `min(available, resolved)`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 9: Candidate count clamping and capping`
    - **Validates: Requirements 2.9, 3.4, 3.5**
    - **Requirement Trace**: Req 2.9, 3.4, 3.5
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_9_"`
    - **Estimated Complexity**: Medium

  - [x]* 6.10 Write property test for source-to-status mapping (Property 12)
    - **Property 12: Source-to-status mapping is total and closed** — for any string passed as `source`, the pipeline raises `PipelineError` before any DB access unless it is exactly `"manual"` or `"agent"`; for an approved outcome the written status is `"evaluated"` for `"manual"` and `"agent_review"` for `"agent"`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 12: Source-to-status mapping is total and closed`
    - **Validates: Requirements 2.11, 16.3**
    - **Requirement Trace**: Req 2.11, 16.3
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_12_"`
    - **Estimated Complexity**: Medium

  - [x]* 6.11 Write property test for status resolution over multisets (Property 16)
    - **Property 16: Status resolution over candidate multisets** — for any multiset of candidate outcomes, the resolved status is `"approved"` when all approved; `"partial_success"` when ≥1 approved and ≥1 not; the single non-approved kind when all non-approved share it; else the highest of `abandoned > error > discarded`; and `discard_reason` is non-`None` when resolved to `"discarded"`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 16: Status resolution over candidate multisets`
    - **Validates: Requirements 3.2, 4.3, 4.4, 4.5**
    - **Requirement Trace**: Req 3.2, 4.3, 4.4, 4.5
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_16_"`
    - **Estimated Complexity**: High

  - [x]* 6.12 Write property test for config_snapshot round-trip and secret exclusion (Property 20)
    - **Property 20: config_snapshot round-trips and excludes secrets** — for any `SweepConfig`, `BacktestConfig`, and `PipelineConfig`, deserializing `config_snapshot` reproduces the recorded sweep selection, pruning, metric weights, evaluator thresholds, and pipeline settings exactly, and the snapshot contains no `ibkr`, `llm`, or `notifications` key at any depth
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 20: config_snapshot round-trips and excludes secrets`
    - **Validates: Requirements 5.5**
    - **Requirement Trace**: Req 5.5
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_20_"`
    - **Estimated Complexity**: Medium

  - [x]* 6.13 Write property test for adversarial persisted text (Property 21)
    - **Property 21: Persisted text survives adversarial input** — for any string written to a text column of `pipeline_runs`/`pipeline_candidates` (quotes, semicolons, SQL keywords, NUL bytes, non-ASCII), the value read back equals the input exactly, `PRAGMA integrity_check` returns `"ok"`, and both tables still exist
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 21: Persisted text survives adversarial input`
    - Use the design's `st_adversarial_text` family against a `tmp_path` SQLite file
    - **Validates: Requirements 5.6**
    - **Requirement Trace**: Req 5.6
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_21_"`
    - **Estimated Complexity**: High

  - [x]* 6.14 Write property test for schema-init idempotence (Property 37)
    - **Property 37: Schema initialization is idempotent and preserves rows** — for any number of constructions `k >= 1` against the same registry file and any pre-existing schema state, no exception is raised, the schema after construction `k` equals that after construction 1, exactly one `source` column exists on `strategies`, and every pre-existing `strategies` row retains its original values with `source` reading `'manual'`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 37: Schema initialization is idempotent and preserves rows`
    - **Validates: Requirements 16.1, 16.2**
    - **Requirement Trace**: Req 16.1, 16.2
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_37_"`
    - **Estimated Complexity**: High

  - [x]* 6.15 Write property test for the single strategies write (Property 38)
    - **Property 38: Exactly one strategies write, carrying the mapped status** — for any terminal pipeline status, the run performs exactly one `UPDATE` against `strategies`, and the written value equals the source-mapped terminal status, with `"abandoned"`/`"discarded"` passing through unmapped regardless of `source`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 38: Exactly one strategies write, carrying the mapped status`
    - **Validates: Requirements 16.4**
    - **Requirement Trace**: Req 16.4
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_38_"`
    - **Estimated Complexity**: Medium

  - [x]* 6.16 Write unit tests for private helpers and retry semantics
    - `_execute_with_retry` retries on `SQLITE_BUSY`/`locked` (3 attempts, 100 ms) and raises `PipelineExecutionError` on exhaustion; non-lock `OperationalError` raised immediately (NFR-2.2)
    - `_build_evaluator_chain()` yields the same evaluator classes, order, and thresholds as `EvaluationPipeline`'s internal chain (Q15 drift guard)
    - `_build_winner_weights()` merges over an all-zero base so only the named metrics carry weight; unknown keys raise `PipelineValidationError` (Q14)
    - `_resolve_top_n`, `_map_source_to_status`, `_build_summary`, `_sanitize_error` (no `"Traceback"` substring), `_breaches_thresholds` example cases
    - `__init__` calls `check_compatibility()` exactly once; never during any `run_*` (Q9)
    - `_parameter_space_to_adhoc_config()` collapses single-value ParamRanges to scalars and preserves indicators + entry/exit/short rules (IM-2 conversion fidelity)
    - `_parameter_space_to_adhoc_config()` wraps an `AdhocIndicatorDef` `ValidationError` (indicator name violating `^[a-z_][a-z0-9_]*$`) as `PipelineValidationError` naming the offending field (G-2)
    - **Requirement Trace**: Req 4.7, 15.2, 16.3, NFR-2.2 (design Q9, Q14, Q15)
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 6.2, 6.3, 6.4b, 6.6, 6.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "helpers or retry"`
    - **Estimated Complexity**: High

  - [x]* 6.17 Write schema smoke tests
    - `PRAGMA table_info` column-set for `pipeline_runs` and `pipeline_candidates` matches the DDL exactly (Req 5.2)
    - `sqlite_master` SQL for `pipeline_runs` contains the `FOREIGN KEY (strategy_name)` clause and for `pipeline_candidates` the `FOREIGN KEY (pipeline_id)` clause (Req 5.3)
    - **Requirement Trace**: Req 5.2, 5.3
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "schema_smoke"`
    - **Estimated Complexity**: Medium

- [x] 7. Verify Layer 2
  - Ensure all tests pass: `ruff check src/backtest/pipeline.py` & `pytest tests/unit/backtest/test_pipeline.py -v` and verify 100% pass rate.

- [x] 8. Checkpoint — Construction, schema, and helpers complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_pipeline.py -v`

- [x] 9. Layer 3 — Public run_* orchestration methods
  - [x] 9.1 Implement `run_full()`
    - Primary flow: `dry_run` short-circuit (`_dry_run_checks` → `status="dry_run_passed"`, duration 0.0, zero compute); `source` validation before any DB access; `validate_strategy()` gate FIRST (raise `PipelineValidationError` with full violations); `_resolve_top_n`; `run_sweep(verbose=True)` wrapped so any exception yields `status="error"` with sanitized `error_message`; `_load_sweep_outputs`; zero-candidate → `status="discarded"`; `skip_zipline` → `status="screened_only"`; per-symbol/per-candidate stress gate (ABANDON excludes, ADVISORY warns); sequential per-candidate `_run_zipline_for_candidate` with per-candidate `error` isolation; in-memory evaluation; winner scoring; optional sensitivity; `_persist_candidates` → single `_persist_winner_status` → `_persist_run`; `_resolve_status`; assemble and return the frozen `PipelineResult` with ISO 8601 UTC timestamps and `time.perf_counter()` durations; INFO step-timing logs
    - Raise `PipelineExecutionError` when Zipline unavailable and `skip_zipline` is False, or registry unreachable after retries
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9, 2.10, 2.11, 2.12, 3.1, 3.2, 3.4, 3.5, 4.3, 4.4, 4.5, 4.6, 8.1, 8.2, 8.3, 16.3, 16.4, 16.5, 17.2, 19.1, 19.2, 19.3, 19.4, 20.1, 20.2, 20.3, 20.4, NFR-1.1, NFR-1.2, NFR-4.2
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Tasks 6.4, 6.5, 6.6, 6.7, 6.8 must be complete
    - **Estimated Complexity**: High

  - [x] 9.2 Implement `run_from_sweep()`
    - Skip the sweep step; validate the provided `SweepOutput` is non-empty (raise on zero candidates); when loaded from a JSON file, re-validate via `SweepOutput.model_validate_json()` strict (wrap failures as `PipelineValidationError`); run the FK precondition (`metadata.strategy_name` must exist in `strategies`) BEFORE any stress/Zipline compute; then proceed with the shared stress → Zipline → evaluate → persist flow, honouring `skip_zipline`
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 8.1, 8.2, 8.3
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Estimated Complexity**: Medium

  - [x] 9.3 Implement `run_screen_only()`
    - Execute only the Sweep engine and return `dict[str, SweepOutput]` keyed by symbol (refinement R1); no stress test, no Zipline, no evaluation, no `pipeline_runs` row
    - **Requirement Trace**: Req 6.1, 6.2, 6.3
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.4 must be complete
    - **Estimated Complexity**: Low

  - [x] 9.4 Implement `run_adhoc()`
    - Inspect every `ParamRange`: if any has `len(generate_values()) > 1` (i.e. `step > 0` and `start != stop`), raise `PipelineValidationError` listing exactly the offending keys and directing the caller to `run_screen_only()` for grid searches; otherwise convert to an `AdhocConfig` via `_parameter_space_to_adhoc_config()`, delegate to `AdhocBacktestRunner`, and return `list[AdhocBacktestResult]` (refinement R2); no sweep/Zipline/evaluation
    - **Requirement Trace**: Req 9.1, 9.2, 9.3, 9.4
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Tasks 6.2, 6.4b must be complete
    - **Estimated Complexity**: Medium

  - [x] 9.5 Implement `run_sweep_with_reference()`
    - Build the reference-inclusive grid via `_augment_parameter_space()` and pass it as `parameter_space_override` to `run_sweep()`; return `dict[str, SweepOutput]` (refinement R3) with reference params on-grid and not duplicated
    - **Requirement Trace**: Req 10.1, 10.2, 10.3
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.4 must be complete
    - **Estimated Complexity**: Medium

  - [x] 9.6 Implement `run_sensitivity()`
    - Delegate to `SensitivityAnalyzer.analyze()` forwarding the sweep metadata; raise `PipelineExecutionError` naming the expected grid CSV and the `sweep --verbose` remedy when the CSV is absent
    - **Requirement Trace**: Req 11.1, 11.2
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Estimated Complexity**: Low

  - [x] 9.7 Implement `run_stress_test_scenarios()`
    - Delegate to `StressTestRunner` passing each scenario independently with `params_override`; never abort on individual scenario failure — return the full `list[StressTestResult]`
    - **Requirement Trace**: Req 12.1, 12.2, 12.3
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.5 must be complete
    - **Estimated Complexity**: Low

  - [x] 9.8 Implement `run_evaluate_only()`
    - Full delegation to `EvaluationPipeline.evaluate_strategy()` against current thresholds (unchanged semantics including archival); raise `PipelineValidationError`/exception when the strategy name is absent from the registry
    - **Requirement Trace**: Req 13.1, 13.2, 13.3
    - **Files Modified**: `src/backtest/pipeline.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Estimated Complexity**: Low

  - [x]* 9.9 Write property test for invocation independence (Property 1)
    - **Property 1: Invocation independence** — for any sequence of `run_*` invocations, the instance's attribute state after the sequence equals its state immediately after construction, and two consecutive identical `run_full` invocations produce equal `PipelineResult`s modulo `pipeline_id`, timestamps, and durations
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 1: Invocation independence`
    - **Validates: Requirements 1.3**
    - **Requirement Trace**: Req 1.3
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_1_"`
    - **Estimated Complexity**: High

  - [x]* 9.10 Write property test for validation-gate precedence (Property 2)
    - **Property 2: Validation gate precedes all computation** — for any non-empty violation list from the validation gate, `run_full()` raises `PipelineValidationError` carrying every violation, and the sweep/stress/Zipline/evaluation engines record zero invocations
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 2: Validation gate precedes all computation`
    - **Validates: Requirements 2.1**
    - **Requirement Trace**: Req 2.1
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_2_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.11 Write property test for stage ordering (Property 3)
    - **Property 3: Stage ordering** — for any candidate and scenario counts, every stress-test invocation precedes every Zipline invocation, and for every evaluated candidate its Zipline metrics were already populated when evaluation ran
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 3: Stage ordering`
    - **Validates: Requirements 2.3, 19.2**
    - **Requirement Trace**: Req 2.3, 19.2
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_3_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.12 Write property test for ABANDON elimination (Property 4)
    - **Property 4: ABANDON eliminates the candidate** — for any subset of candidates breaching an `ABANDON` scenario, exactly those carry `status="abandoned"` with a populated `abandon_reason`, and none reach the Zipline engine
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 4: ABANDON eliminates the candidate`
    - **Validates: Requirements 2.4**
    - **Requirement Trace**: Req 2.4
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_4_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.13 Write property test for ADVISORY continuation (Property 5)
    - **Property 5: ADVISORY never eliminates the candidate** — for any subset breaching an `ADVISORY` scenario, every affected candidate still reaches Zipline, carries a non-empty `advisory_warnings` list, has `status != "abandoned"`, and a WARNING record was emitted
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 5: ADVISORY never eliminates the candidate`
    - **Validates: Requirements 2.5**
    - **Requirement Trace**: Req 2.5
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_5_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.14 Write property test for per-candidate Zipline isolation (Property 6)
    - **Property 6: Per-candidate Zipline isolation** — for any surviving candidate set and any `initial_capital`, every Zipline invocation passes exactly one strategy, `allocation_weights == {name: 1.0}`, the full unscaled `initial_capital`, and `persist=False`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 6: Per-candidate Zipline isolation`
    - **Validates: Requirements 2.6**
    - **Requirement Trace**: Req 2.6
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_6_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.15 Write property test for evaluated-set equality (Property 7)
    - **Property 7: Evaluated set equals Zipline-completed set** — for any subset of candidates whose Zipline simulation raises, the set carrying an `evaluation_result` is exactly the set whose Zipline completed
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 7: Evaluated set equals Zipline-completed set`
    - **Validates: Requirements 2.7**
    - **Requirement Trace**: Req 2.7
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_7_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.16 Write property test for dry-run zero computation (Property 10)
    - **Property 10: Dry run performs zero computation** — for any argument combination with `dry_run=True` that passes validation, the sweep/stress/Zipline/evaluation/sensitivity engines record zero invocations, the returned status is `"dry_run_passed"`, and `total_duration_seconds == 0.0`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 10: Dry run performs zero computation`
    - **Validates: Requirements 2.10, 17.2**
    - **Requirement Trace**: Req 2.10, 17.2
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_10_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.17 Write property test for dry-run failure reporting (Property 11)
    - **Property 11: Dry-run failure reporting is exact and complete** — for any non-empty subset of the five dry-run checks made to fail, the raised `PipelineValidationError` reports violations corresponding to exactly that subset — no fail-on-first truncation and no spurious entries
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 11: Dry-run failure reporting is exact and complete`
    - **Validates: Requirements 17.1, 17.3**
    - **Requirement Trace**: Req 17.1, 17.3
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 6.8, 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_11_"`
    - **Estimated Complexity**: High

  - [x]* 9.18 Write property test for sweep-exception sanitization (Property 13)
    - **Property 13: Sweep exception yields a sanitized error result** — for any exception type raised by the sweep step, `run_full()` returns rather than propagates, with `status="error"`, an `error_message` containing the exception type and message, no `"Traceback"` substring anywhere in the model, and an ERROR log record tagged `[SYSTEM.DATA]`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 13: Sweep exception yields a sanitized error result`
    - **Validates: Requirements 2.12**
    - **Requirement Trace**: Req 2.12
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_13_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.19 Write property test for candidate failure isolation (Property 14)
    - **Property 14: Candidate failure isolation** — for any subset of candidates whose Zipline simulation raises, exactly those carry `status="error"` with a sanitized `error_message`, every other candidate carries populated Zipline metrics, and the total Zipline invocation count equals the full candidate count
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 14: Candidate failure isolation`
    - **Validates: Requirements 3.1**
    - **Requirement Trace**: Req 3.1
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_14_"`
    - **Estimated Complexity**: High

  - [x]* 9.20 Write property test for candidate parameter fidelity (Property 15)
    - **Property 15: Candidate parameter fidelity** — for any candidate parameter dict produced by the sweep, the same dict appears unchanged in `CandidateResult.parameters` and round-trips byte-identically through `pipeline_candidates.parameters_json`; `error_message` is non-`None` iff the candidate status is `"error"`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 15: Candidate parameter fidelity`
    - **Validates: Requirements 3.3**
    - **Requirement Trace**: Req 3.3
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 6.7, 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_15_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.21 Write property test for summary rendering (Property 18)
    - **Property 18: Summary is a non-empty single line naming the status** — for any resolved status and candidate multiset, the generated `summary` is non-empty, contains no newline, and contains the resolved status string
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 18: Summary is a non-empty single line naming the status`
    - **Validates: Requirements 4.7**
    - **Requirement Trace**: Req 4.7
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_18_"`
    - **Estimated Complexity**: Low

  - [x]* 9.22 Write property test for insert-only run history (Property 19)
    - **Property 19: Run history is insert-only and complete** — for any number of runs `k >= 1` against the same strategy, `pipeline_runs` contains exactly `k` rows with `k` distinct `pipeline_id`s; and for any terminal status reached (including `"screened_only"`/`"error"`), the persisted row's `status` equals the returned `PipelineResult.status` and its `top_n_used` equals the returned `top_n_used`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 19: Run history is insert-only and complete`
    - **Validates: Requirements 5.1, 5.4, 8.3, 16.5**
    - **Requirement Trace**: Req 5.1, 5.4, 8.3, 16.5
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 9.1, 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_19_"`
    - **Estimated Complexity**: High

  - [x]* 9.23 Write property test for screen-only isolation (Property 22)
    - **Property 22: Screen-only touches nothing but the sweep** — for any symbol list, `run_screen_only()` returns a mapping whose keys equal the sweep engine's output keys, the stress/Zipline/evaluation/sensitivity engines record zero invocations, and `pipeline_runs` gains zero rows
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 22: Screen-only touches nothing but the sweep`
    - **Validates: Requirements 6.1, 6.2, 6.3**
    - **Requirement Trace**: Req 6.1, 6.2, 6.3
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_22_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.24 Write property test for resume honouring provided candidates (Property 23)
    - **Property 23: Resume skips the sweep and honours the provided candidates** — for any `SweepOutput` with at least one candidate, `run_from_sweep()` records zero sweep-engine invocations and processes exactly the top-N ranks present in the provided output
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 23: Resume skips the sweep and honours the provided candidates`
    - **Validates: Requirements 7.1**
    - **Requirement Trace**: Req 7.1
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_23_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.25 Write property test for SweepOutput round-trip (Property 24)
    - **Property 24: SweepOutput serialization round-trip** — for any valid `SweepOutput`, deserializing its JSON produces an equal model — identical metadata and identical ordered candidate list including parameters, both metric profiles, and composite score
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 24: SweepOutput serialization round-trip`
    - **Validates: Requirements 7.4**
    - **Requirement Trace**: Req 7.4
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_24_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.26 Write property test for malformed-SweepOutput rejection (Property 25)
    - **Property 25: Malformed SweepOutput is rejected with detail** — for any mutation of a valid `SweepOutput` JSON (dropped key, wrong type, truncation, non-finite literal, extra nesting), loading raises `PipelineValidationError` carrying the underlying validation detail, and no engine is invoked
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 25: Malformed SweepOutput is rejected with detail`
    - **Validates: Requirements 7.4**
    - **Requirement Trace**: Req 7.4
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_25_"`
    - **Estimated Complexity**: High

  - [x]* 9.27 Write property test for unregistered-strategy resume block (Property 26)
    - **Property 26: Unregistered strategy blocks the resume path before compute** — for any strategy name, `run_from_sweep()` raises `PipelineValidationError` iff the name is absent from `strategies`; on the raising path the stress and Zipline engines record zero invocations and `pipeline_runs` gains zero rows
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 26: Unregistered strategy blocks the resume path before compute`
    - **Validates: Requirements 7.5**
    - **Requirement Trace**: Req 7.5
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_26_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.28 Write property test for skip-zipline short-circuit (Property 27)
    - **Property 27: Skip-zipline short-circuit** — for any argument combination with `skip_zipline=True`, the sweep engine is invoked exactly once, the stress/Zipline/evaluation engines record zero invocations, and the returned status is `"screened_only"`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 27: Skip-zipline short-circuit`
    - **Validates: Requirements 4.6, 8.1, 8.2**
    - **Requirement Trace**: Req 4.6, 8.1, 8.2
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_27_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.29 Write property test for ad-hoc conversion fidelity (Property 28)
    - **Property 28: Ad-hoc conversion fidelity and scope** — for any single-combination `ParameterSpace`, the `AdhocConfig` handed to the runner has `parameters` equal to each axis's single value with indicator definitions and signal rules preserved, every returned element is an `AdhocBacktestResult`, and the sweep/Zipline/evaluation engines record zero invocations
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 28: Ad-hoc conversion fidelity and scope`
    - **Validates: Requirements 9.1, 9.2**
    - **Requirement Trace**: Req 9.1, 9.2
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_28_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.30 Write property test for range-based ParameterSpace rejection (Property 29)
    - **Property 29: Range-based ParameterSpace rejected with exact keys** — for any `ParameterSpace` where a non-empty subset of axes is range-based, `run_adhoc()` raises `PipelineValidationError` whose violations name exactly that subset and whose message directs to `run_screen_only()`; the runner is never invoked; when every axis is scalar, no exception is raised
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 29: Range-based ParameterSpace rejected with exact keys`
    - **Validates: Requirements 9.3, 9.4**
    - **Requirement Trace**: Req 9.3, 9.4
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_29_"`
    - **Estimated Complexity**: High

  - [x]* 9.31 Write property test for reference-grid augmentation (Property 30)
    - **Property 30: Reference parameters land on the grid without duplication** — for an already-on-grid reference set the augmented grid equals the original element-for-element with unchanged length; for an alignable off-grid set it contains a combination within `1e-9` of the reference; for an un-alignable set `PipelineValidationError` names the offending keys with their nearest on-grid values
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 30: Reference parameters land on the grid without duplication`
    - **Validates: Requirements 10.1, 10.3**
    - **Requirement Trace**: Req 10.1, 10.3
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 6.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_30_"`
    - **Estimated Complexity**: High

  - [x]* 9.32 Write property test for sensitivity delegation (Property 31)
    - **Property 31: Sensitivity delegation forwards sweep metadata** — for any `SweepMetadata`, `run_sensitivity()` invokes the analyzer with exactly that metadata's `strategy_name`, `symbol`, `bar_size`, and `sec_type`, and returns the analyzer's result unchanged
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 31: Sensitivity delegation forwards sweep metadata`
    - **Validates: Requirements 11.1**
    - **Requirement Trace**: Req 11.1
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_31_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.33 Write property test for scenario delegation (Property 32)
    - **Property 32: Scenario delegation is independent and complete** — for any scenario list and any subset that fail, every scenario is attempted exactly once in order with `params_override` set to the supplied parameters, no exception escapes, and the returned list contains a result for every non-failing scenario
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 32: Scenario delegation is independent and complete`
    - **Validates: Requirements 12.1, 12.2, 12.3**
    - **Requirement Trace**: Req 12.1, 12.2, 12.3
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_32_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.34 Write property test for exception-family closure (Property 35)
    - **Property 35: Every escaping exception is a PipelineError** — for any failure injected across the `run_*` surface, every escaping exception is a subclass of `PipelineError` with a non-empty message — never a bare `ValueError`, `KeyError`, `sqlite3.Error`, or `pydantic.ValidationError`. `ZiplineCompatibilityError` at construction is the single documented exemption
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 35: Every escaping exception is a PipelineError`
    - **Validates: Requirements 15.2**
    - **Requirement Trace**: Req 15.2
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 9.1, 9.2, 9.4, 9.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_35_"`
    - **Estimated Complexity**: High

  - [x]* 9.35 Write property test for the domain log tag (Property 36)
    - **Property 36: Every log record carries the domain tag** — for any run configuration, every log record emitted by the pipeline logger carries a `domain` attribute equal to `"[SYSTEM.DATA]"`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 36: Every log record carries the domain tag`
    - **Validates: Requirements 15.6**
    - **Requirement Trace**: Req 15.6
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_36_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.36 Write property test for partial-progress survival (Property 39)
    - **Property 39: Earlier step results survive later failures** — for any stage chosen as the failure point (stress, Zipline, evaluation, sensitivity, candidate persistence), the artifacts of all earlier stages remain intact (sweep JSON on disk, `stress_test_results` rows present), a `pipeline_runs` row is still written with the resolved status, and a WARNING names the failed stage plus the completed stages
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 39: Earlier step results survive later failures`
    - **Validates: Requirements 19.3, 19.4**
    - **Requirement Trace**: Req 19.3, 19.4
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_39_"`
    - **Estimated Complexity**: High

  - [x]* 9.37 Write property test for timing/observability invariants (Property 40)
    - **Property 40: Timing and observability invariants** — for any run configuration, `started_at` and `completed_at` both parse as ISO 8601 with UTC offsets, `started_at <= completed_at`, `total_duration_seconds` is finite and non-negative and consistent with the timestamp delta, and an INFO timing record exists for exactly those steps that executed
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 40: Timing and observability invariants`
    - **Validates: Requirements 20.1, 20.2, 20.3**
    - **Requirement Trace**: Req 20.1, 20.2, 20.3
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "property_40_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.38 Write unit tests for run_* example and edge cases
    - Happy-path mocked `run_full` invokes `run_sweep` once with the passed arguments (Req 2.2)
    - `run_evaluate_only` delegates once and returns the result unchanged (Req 13.1, 13.2); unknown strategy name → exception naming the strategy (Req 13.3)
    - `run_from_sweep(SweepOutput(results=[]))` → exception, zero engine calls (Req 7.2, 7.3)
    - `run_sensitivity` with a missing grid CSV → `PipelineExecutionError` naming the CSV and the `--verbose` remedy (Req 11.2)
    - `run_sweep_with_reference` returns the sweep keys with the reference candidate present (Req 10.2)
    - Patched `time.perf_counter` is called and the reported duration matches the stub delta (Req 20.4)
    - **Requirement Trace**: Req 2.2, 7.2, 7.3, 10.2, 11.2, 13.1, 13.2, 13.3, 20.4
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 9.1, 9.2, 9.5, 9.6, 9.8 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "unit_run"`
    - **Estimated Complexity**: High

  - [x]* 9.39 Write import-isolation and AST smoke tests
    - Importing `pipeline.py` loads no `src.live`, `src.dashboard`, or `src.notifications` module (Req 1.4, NFR-4.1, AC-11)
    - Importing `pipeline.py` loads no `asyncio`, `janus`, `threading`, `vectorbt`, or `zipline` module (thread boundary + deferred imports)
    - AST scan: no `print`, `input`, or `sys.exit` call node in `pipeline.py` (Req 15.4, 15.5)
    - AST scan: no SQL string built by f-string, `%`, `.format()`, or `+` concatenation (Req 5.6, AC-24)
    - **Requirement Trace**: Req 1.4, 5.6, 15.4, 15.5, NFR-4.1
    - **Files Modified**: `tests/unit/backtest/test_pipeline.py`
    - **Dependencies**: Tasks 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 9.7, 9.8 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline.py -v -k "import_isolation or ast_scan"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 3
  - Ensure all tests pass: `ruff check src/backtest/pipeline.py` & `pytest tests/unit/backtest/test_pipeline.py -v` and verify 100% pass rate.

- [x] 11. Checkpoint — Public run_* methods complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/backtest/test_pipeline.py -v`

- [x] 12. Layer 4 — CLI integration and package exports
  - [x] 12.1 Add the `pipeline` subcommand to `research.py`
    - Add the `pipeline` subparser with all design flags (`--strategy`, `--symbols`, `--bar-size`, `--sec-type`, `--start`, `--end`, `--top-n`, `--from-sweep`, `--skip-zipline`, `--dry-run`, `--with-sensitivity`, `--source`, `--initial-capital`, `--config-override`)
    - Implement `_cmd_pipeline(args, config) -> int` enforcing "exactly one of (`--strategy` + `--symbols`) or `--from-sweep`" (exit 1 with logged ERROR otherwise); for `--from-sweep` resolve via `resolve_sweep_path()`, load + `SweepOutput.model_validate_json()`, dispatch to `run_from_sweep`; otherwise resolve the strategy class through `validate_strategy_module()` then `importlib.util.spec_from_file_location` (importlib gated to the CLI layer only) and dispatch to `run_full`; return 0 on approved/screened_only/dry_run_passed/partial_success, 1 otherwise
    - Implement `_build_pipeline(args, config)` shared construction and `_print_pipeline_summary(result)` as the ONLY stdout writer (status, duration, per-candidate table, winner metrics, discard reason)
    - **Requirement Trace**: Req 2.1, 14.1, 14.2, 14.3, 14.4, 14.5, 14.6, 14.7, 14.8, 15.4
    - **Files Modified**: `research.py`
    - **Dependencies**: Tasks 9.1, 9.2 must be complete
    - **Estimated Complexity**: High

  - [x] 12.2 Add the `--full-pipeline` mutually-exclusive alias to the `sweep` subcommand
    - Move `--verbose` into a `sweep.add_mutually_exclusive_group()` alongside a new `--full-pipeline` flag (Q8); when `--full-pipeline` is set, dispatch `sweep` to the full pipeline (`run_full`) via `_build_pipeline`; argparse emits its standard "not allowed with argument --verbose" message and exits 2 when both are supplied (refinement R4 — `--export-csv` does not exist on `sweep`)
    - **Requirement Trace**: Req 18.1, 18.2
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 12.1 must be complete
    - **Estimated Complexity**: Medium

  - [x] 12.3 Update `src/backtest/__init__.py` exports
    - Import and add to `__all__` (alphabetical): `CandidateResult`, `CandidateStatus`, `PipelineResult`, `PipelineStatus`, `ResearchPipeline`
    - **Requirement Trace**: Req 1.1, 15.1
    - **Files Modified**: `src/backtest/__init__.py`
    - **Dependencies**: Tasks 3.1, 6.2 must be complete
    - **Testing Criteria**: `python -c "from src.backtest import CandidateResult, CandidateStatus, PipelineResult, PipelineStatus, ResearchPipeline; from src.backtest import __all__; assert __all__ == sorted(__all__)"`
    - **Estimated Complexity**: Low

  - [x]* 12.4 Write property test for CLI summary render completeness (Property 34)
    - **Property 34: CLI summary render completeness** — for any `PipelineResult`, the CLI summary written to stdout contains the resolved status, a formatted duration, and the symbol and rank of every candidate in `candidate_results`
    - Tag test exactly: `# Feature: research-pipeline-orchestrator, Property 34: CLI summary render completeness`
    - **Validates: Requirements 14.8**
    - **Requirement Trace**: Req 14.8
    - **Files Modified**: `tests/unit/backtest/test_pipeline_cli.py`
    - **Dependencies**: Task 12.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline_cli.py -v -k "property_34_"`
    - **Estimated Complexity**: Medium

  - [x]* 12.5 Write CLI unit tests
    - `pipeline --strategy s --symbols AAPL --bar-size "5 mins"` parses and forwards `--top-n`/`--skip-zipline`/`--dry-run`/`--start`/`--end`/`--source` (Req 14.1, 14.2, 14.5, 14.6, 14.7)
    - `pipeline --from-sweep <path inside research/>` dispatches to `run_from_sweep` with the deserialized model; a path outside `research/` exits 1 without reading the file (Req 14.3, 14.4)
    - `sweep --full-pipeline` routes to `run_full` (Req 18.1); `sweep --full-pipeline --verbose` → `SystemExit(2)` with both flags named in stderr (Req 18.2, AC-22)
    - Neither `--strategy`+`--symbols` nor `--from-sweep` supplied → exit 1 usage error
    - **Requirement Trace**: Req 14.1, 14.2, 14.3, 14.4, 14.5, 14.6, 14.7, 18.1, 18.2
    - **Files Modified**: `tests/unit/backtest/test_pipeline_cli.py`
    - **Dependencies**: Tasks 12.1, 12.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_pipeline_cli.py -v -k "not property"`
    - **Estimated Complexity**: Medium

- [x] 13. Verify Layer 4
  - Ensure all tests pass: `ruff check src/backtest/pipeline.py research.py src/backtest/__init__.py` & `pytest tests/unit/backtest/test_pipeline.py tests/unit/backtest/test_pipeline_cli.py -v` and verify 100% pass rate.

- [x] 14. Layer 5 — End-to-end integration tests
  - [x]* 14.1 Write end-to-end integration tests in `tests/integration/backtest_pipeline/test_pipeline_e2e.py`
    - Real `tmp_path` SQLite file and filesystem, mocked Zipline/vectorbt internals (1–3 examples each), covering the 15 design scenarios:
      1. Full pipeline all-pass → one `pipeline_runs` row, N `pipeline_candidates` rows, exactly one `strategies` write, `status="approved"` (AC-1, AC-4)
      2. All-discard + archival to `.failed_strategies/` exactly once (AC-2)
      3. One candidate fails Zipline → remaining complete, `status="partial_success"` (AC-3)
      4. `--skip-zipline` → `status="screened_only"`, row persisted, zero stress/Zipline calls (AC-5)
      5. `source="agent"` all pass → `strategies.status="agent_review"`, `strategies.source="agent"` (AC-6)
      6. ABANDON scenario excludes the candidate before Zipline; `pipeline_candidates.status="abandoned"` (AC-7)
      7. `dry_run=True` → zero rows, zero compute, `status="dry_run_passed"` (AC-8)
      8. Transaction boundaries — inject an evaluation failure after Zipline; sweep JSON + `stress_test_results` survive and `pipeline_runs` still written (AC-10)
      9. CLI `--from-sweep` inside `research/` → `run_from_sweep` invoked with the deserialized model (AC-14)
      10. CLI `--from-sweep` outside `research/` → `PipelineValidationError`, no file read (AC-16)
      11. `run_from_sweep` with an unregistered strategy → `PipelineValidationError`, zero rows (AC-20)
      12. Re-run history — two runs of the same strategy → two rows with distinct `pipeline_id`s (Req 5.4)
      13. `source` column migration — construct against a legacy DB lacking the column; column added, existing rows read `'manual'`, second construction is a no-op (Req 16.2)
      14. `max_zipline_candidates` cap — sweep yields 12, cap 5 → exactly 5 Zipline runs (AC-15)
      15. CLI dispatch — `research.py pipeline` and `sweep --full-pipeline` both route to `run_full` (Req 14.1, 18.1)
    - Also assert deserialized SweepOutput from file is re-validated via strict Pydantic (AC-17) and the validation gate blocks an invalid strategy before the sweep (AC-21)
    - **Requirement Trace**: Req 5.4, 14.1, 16.2, 18.1 (AC-1, AC-2, AC-3, AC-5, AC-6, AC-7, AC-8, AC-10, AC-14, AC-15, AC-16, AC-17, AC-20, AC-21)
    - **Files Modified**: `tests/integration/backtest_pipeline/test_pipeline_e2e.py`
    - **Dependencies**: Tasks 12.1, 12.2, 12.3 must be complete
    - **Testing Criteria**: `pytest tests/integration/backtest_pipeline/test_pipeline_e2e.py -v`
    - **Estimated Complexity**: High

- [x] 15. Final checkpoint — Full lint and test suite
  - Ensure all tests pass: `ruff check src/core/errors.py src/core/config.py src/strategy/base.py src/backtest/pipeline.py src/backtest/stress_test.py src/backtest/zipline_portfolio_engine.py src/backtest/vectorbt_screener.py src/backtest/__init__.py research.py` & `pytest tests/unit/backtest/test_pipeline.py tests/unit/backtest/test_pipeline_cli.py tests/integration/backtest_pipeline/test_pipeline_e2e.py -v`
  - Ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for a faster MVP (all test tasks — unit, property, smoke, integration).
- One property test per design property. The design defines 40 correctness properties, so there are exactly **40 property test tasks** — 3 in Layer 1 (Properties 8, 17, 33), 7 in Layer 2 (Properties 9, 12, 16, 20, 21, 37, 38), 29 in Layer 3 (Properties 1–7, 10, 11, 13–15, 18, 19, 22–32, 35, 36, 39, 40), and 1 in Layer 4 (Property 34).
- Each property test is tagged exactly `# Feature: research-pipeline-orchestrator, Property {n}: {text}` immediately above the test, with a `**Validates: Requirements N.M**` line, using Hypothesis at `@settings(max_examples=100)` minimum.
- Each task references specific requirements for traceability; every requirement (1–20, NFR-1..4) is covered by at least one implementation task.
- Checkpoints ensure incremental validation between layers; each layer ends with an explicit Verify task carrying concrete `ruff check` and `pytest` commands targeting exactly the touched modules.
- All logging uses `logging.getLogger(__name__)` with `extra={"domain": "[SYSTEM.DATA]"}` on every call.
- All heavy initialization happens at construction (DDL ensure, registry probe, six engine instantiations, one `check_compatibility()` per Q9, winner-weight validation per Q14). The `run_*` methods perform zero config parsing and zero table-existence checks — the initialization boundary is strict.
- Composition only — `ResearchPipeline` subclasses nothing (MRO depth 1) and no new ABC is introduced.
- All SQL is parameterized with `?` placeholders (the only literal-interpolated statement is `PRAGMA table_info(strategies)`, whose table name is a source constant); `pipeline.py` never imports `vectorbt`/`zipline`; `src/core/` never imports `src/backtest/` (Q14 — config does structural validation only, semantic validation lives in `ResearchPipeline.__init__`).
- `float64` throughout the research path — no `decimal.Decimal` (justified in the design: the pipeline computes no real-money quantity, submits no order, and reads no account balance; `initial_capital` is a simulation input).
- The five engine changes (`allowed_statuses`, `params_override` ×2, `persist`, `parameter_space_override`) and the `BaseStrategy.__init__` addition are additive and default-preserving — no existing caller changes.
- `src/backtest/pipeline.py` is standard-path per tech §5 (80% coverage target), not 100% critical-path — it is research-side, opens no socket, submits no order, and touches neither the live order path nor the data-ingestion layer.
- Refinements applied from the design: `run_screen_only`/`run_sweep_with_reference` return `dict[str, SweepOutput]` (R1, R3); `run_adhoc` returns `list[AdhocBacktestResult]` (R2); the `sweep` mutual-exclusion covers `--verbose` only (R4).

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3", "1.4"] },
    { "id": 1, "tasks": ["3.1", "3.2", "3.3", "3.4"] },
    { "id": 2, "tasks": ["3.5", "3.6", "3.7", "3.8"] },
    { "id": 3, "tasks": ["6.1"] },
    { "id": 4, "tasks": ["6.2"] },
    { "id": 5, "tasks": ["6.3", "6.4", "6.4b", "6.6", "6.7", "6.8"] },
    { "id": 6, "tasks": ["6.5"] },
    { "id": 7, "tasks": ["6.9", "6.10", "6.11", "6.12", "6.13", "6.14", "6.15", "6.16", "6.17"] },
    { "id": 8, "tasks": ["9.1", "9.3", "9.4", "9.5", "9.6", "9.7", "9.8"] },
    { "id": 9, "tasks": ["9.2"] },
    { "id": 10, "tasks": ["9.9", "9.10", "9.11", "9.12", "9.13", "9.14", "9.15", "9.16", "9.17", "9.18", "9.19", "9.20", "9.21", "9.22", "9.23", "9.24", "9.25", "9.26", "9.27", "9.28", "9.29", "9.30", "9.31", "9.32", "9.33", "9.34", "9.35", "9.36", "9.37", "9.38", "9.39"] },
    { "id": 11, "tasks": ["12.1", "12.3"] },
    { "id": 12, "tasks": ["12.2"] },
    { "id": 13, "tasks": ["12.4", "12.5"] },
    { "id": 14, "tasks": ["14.1"] }
  ]
}
```
