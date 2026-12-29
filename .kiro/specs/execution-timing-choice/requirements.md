# Requirements Document

## Introduction

Feature 9.9 adds per-strategy backtest execution timing configuration — choosing between filling at the signal bar's close price (`SAME_CLOSE`) or the next bar's open price (`NEXT_OPEN`). This is a research-only capability: the configuration is stored in the strategy registry alongside each strategy's backtest assumptions, and it governs which simulation engine the research pipeline uses. Live execution always uses next-open fills regardless of this setting. The feature introduces a `BacktestAssumptions` Pydantic model (initially containing only `execution_timing`, extensible for Feature 6.2b), a new `backtest_assumptions` TEXT column in the `strategies` table, engine routing logic in the research pipeline, and an informational warning in the live dispatcher for strategies backtested with same-close timing.

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `contracts.md` | PRIMARY | §2 BaseStrategy interface, §4 Signal contract, §8 Polymorphic evaluation, §9 Friction fidelity (mandatory transaction costs) |
| `architecture.md` | PRIMARY | §1 Entry point isolation (research.py vs live.py), §3 `src/backtest/` responsibilities, §5 Backtest execution (native host), §6 DB isolation (strategy_registry.sqlite) |
| `spec_generation_framework.md` | PRIMARY | §7 Backtesting pipeline canonical flow, §9 Build order (9.9 depends on 3.3 + 9.7), §9B RealTest mandatory pre-spec investigation |
| `data_pipeline.md` | SECONDARY | §5 Canonical DataFrame schema (OHLCV), §12 Lookahead prevention (signals at bar close, applied at next open). **Note**: §12 states "Backtest fills at NEXT bar's open (not same bar's close)." Feature 9.7 introduced `SAME_CLOSE` as a valid research fill model (approved, built). Feature 9.9 makes this configurable per-strategy. `NEXT_OPEN` remains the default; `SAME_CLOSE` is an explicit opt-in. Friction entry logged 2026-11-06. |
| `tech_constraints.md` | SECONDARY | §1 Numeric precision (float64 for indicators, Decimal for money path — research path uses float64 throughout), §5 Test coverage (80% standard path) |
| `execution_live.md` | SECONDARY | §4 Signal freshness (live always next-open), §9 Risk gate matrix (Gate 9 bracket check — not modified by this feature) |
| `product_requirements.md` | SECONDARY | §2 Config schema (`backtest` section), §4 BT-05 (configurable slippage/transaction costs) |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---|---|---|---|
| #10 | Zipline-Reloaded Python 3.12+ Compatibility | Tangential — Zipline is already built and running on Python 3.12+. Feature 9.9 routes SAME_CLOSE strategies AWAY from Zipline, so Zipline compatibility is not a concern for the new timing path. | Already resolved. No action needed. |
| #16 | Position Sizing — Strategy Registry Convergence | Tangential — 9.9 adds a new `backtest_assumptions` TEXT column to the `strategies` table in `strategy_registry.sqlite`. The schema extension pattern follows the same approach used by #16's `selected_sizing_rule` / `sizing_parameters` / `sizing_adjusted_metrics` columns. | Column addition follows established pattern. No conflict. |
| #5 | `synthetic` Flag — Storage and Access Pattern | Not applicable — 9.9 does not modify bar delivery or DataFrame schema. Both engines receive the same OHLCV data regardless of execution timing. | N/A. |

No other `spec_phase_issues` entries intersect with Feature 9.9.

---

## Audit & Backlog Cross-Reference

### audit_notes.md

| Entry | Relevance | Impact |
|---|---|---|
| 2026-09-02 — Steering Rule Review | R-02 updated `architecture.md` §3 `src/backtest/` file table. Feature 9.9 does NOT add new files to `src/backtest/` — it modifies existing modules (`zipline_portfolio_engine.py`, `pipeline.py`) and the Pydantic model layer. No table update needed. | No action. |
| 2026-09-03 — Track B (Enhancement) | B-009 added `SignalDict` TypedDict. Feature 9.9 does not modify the signal contract — `SignalDict` and `SignalOutput` remain unchanged. | No action. |
| 2026-09-03 — Track B (Coverage gaps) | B-004 correlation.py coverage at 83%. Not relevant to 9.9. | No action. |

### review_backlog.md

| Entry | Relevance | Impact |
|---|---|---|
| Feature 9.7 — T3: PnL formula ambiguity (friction log 2026-10-01) | Directly relevant. The PnL formula uses post-slippage fill prices; `slippage_cost` is reporting-only, not double-deducted. Feature 9.9 must respect this interpretation when routing strategies to the Portfolio Simulator. | Design must preserve the existing PnL semantics — no changes to fill price computation. |
| Feature 9.7 — T3: Constructor type annotations | Resolved in code (DEV-01). `SystemConfig` and `Path` annotations now correct. Feature 9.9 will pass the same types. | No action. |
| Track A/B — T2: mypy strict mode (371 errors) | Open, unrelated to 9.9's scope. | Deferred — not in scope. |
| Feature 4.1 — T2: uv migration | Open, unrelated to 9.9. | Deferred — not in scope. |

No open T2 items require incorporation into this feature's task list.

---

## RealTest Reference — Execution Timing Investigation

Per `spec_generation_framework.md` §9B, the following is a structured summary of RealTest's execution timing capabilities, extracted from the [RealTest documentation](https://www.mhptrading.com/docs/topics/idh-topic1065.htm) (content was rephrased for compliance with licensing restrictions).

### Confirmed from Documentation

1. **Per-strategy timing configuration**: RealTest provides `EntryTime` and `ExitTime` as per-strategy settings. Each strategy independently specifies when its orders are executed relative to the signal bar.

2. **Available timing values**: The documentation confirms three primary values for both entry and exit timing:
   - **`NextOpen`** (default when omitted): Orders execute at the next bar's open. This is equivalent to this project's `NEXT_OPEN` fill model.
   - **`ThisClose`**: Orders execute at the current bar's close (market-on-close). This is equivalent to this project's `SAME_CLOSE` fill model.
   - **`NextClose`**: Orders execute at the next bar's close. This project does not implement this variant.
   - **`Intraday`**: Used for stop/limit orders that fill during the next bar based on price action. This is equivalent to this project's `LIMIT` fill model for stop/limit entries.

3. **Entry and exit timing are independent**: A strategy can use `EntryTime: NextOpen` with `ExitTime: ThisClose`, or any other combination. Each direction has its own timing configuration.

4. **Generated order types depend on timing**: The [Generated Order Types](https://www.mhptrading.com/docs/topics/idh-topic1151.htm) page shows that `NextOpen` produces MKT DAY orders, `NextClose` produces MOC or MKT orders with a 15:58 good-after-time, and `ThisClose` is flagged as "generally not compatible with in-advance order generation" (because it requires knowledge of the nearly-completed bar).

5. **Trade list context**: The [Trades Section](https://www.mhptrading.com/docs/topics/idh-topic580.htm) documentation notes that when referencing bar data relative to a trade's entry, the offset is `T.Bars+1` unless `EntryTime` was `ThisClose`, confirming that `ThisClose` changes the bar-alignment semantics.

6. **Research vs live distinction**: RealTest handles this implicitly — in backtest mode, `ThisClose` fills at the bar's close price. For live order generation, `ThisClose` is noted as "impractical" (cannot submit orders for a price that hasn't been established yet). RealTest's `OrderClerk` integration generates advance orders only for `NextOpen` and `NextClose` timing, not `ThisClose`.

### Ambiguous / Undocumented

- The exact slippage model applied to `ThisClose` fills vs `NextOpen` fills is not separately configurable in RealTest's documentation — the same slippage settings apply regardless of timing. This project already handles this via `SimulationConfig.fill_model` in the Portfolio Simulator.
- Whether `ThisClose` fills include any implicit penalty for market-on-close execution (wider spreads near close) is not documented. This project does not add such a penalty — the standard `slippage_bps` applies uniformly.

### Mapping to This Project

| RealTest | This Project | Engine |
|---|---|---|
| `EntryTime: NextOpen` (default) | `execution_timing: "NEXT_OPEN"` | Zipline (default) OR Portfolio Simulator |
| `EntryTime: ThisClose` | `execution_timing: "SAME_CLOSE"` | Portfolio Simulator only (Zipline cannot do same-bar close fills) |
| `EntryTime: Intraday` + `EntryLimit`/`EntryStop` | `fill_model: "LIMIT"` | Portfolio Simulator only |
| `NextClose` | Not implemented | — |

### Deviation from RealTest

RealTest allows per-strategy `EntryTime` AND `ExitTime` independently. This project simplifies to a single `execution_timing` field that governs the primary fill timing for both entries and exits. The `LIMIT` fill model (for intraday stop/limit fills) is already separately configurable via `SimulationConfig.fill_model` in the Portfolio Simulator. This simplification is justified because:

1. The Portfolio Simulator's `fill_model` field already covers the entry-vs-exit timing distinction for limit orders.
2. Independent entry/exit timing adds combinatorial complexity with limited practical benefit in the current research workflow.
3. The `BacktestAssumptions` model is extensible — separate `entry_timing` / `exit_timing` fields can be added in a future iteration if needed.

---

## Glossary

- **Execution_Timing**: The point in time at which a simulated order fills relative to the signal bar. Values: `NEXT_OPEN` (fill at next bar's open price) or `SAME_CLOSE` (fill at the signal bar's close price).
- **BacktestAssumptions**: A Pydantic model stored as JSON in the `strategies` table, holding per-strategy research configuration. Initially contains `execution_timing`. Future fields (transaction costs, slippage, fill model) deferred to Feature 6.2b.
- **Strategy_Registry**: The `strategy_registry.sqlite` database containing the `strategies` table with strategy metadata, optimized parameters, and metrics.
- **Portfolio_Simulator**: The bar-by-bar simulation engine in `src/backtest/portfolio_simulator.py` (Feature 9.7) that supports `NEXT_OPEN`, `SAME_CLOSE`, and `LIMIT` fill models via `SimulationConfig.fill_model`.
- **Zipline_Engine**: The event-driven portfolio simulation engine in `src/backtest/zipline_portfolio_engine.py` (Feature 3.3) that uses `FixedBasisPointsSlippage` and always fills at next-open.
- **Research_Pipeline**: The `ResearchPipeline` class in `src/backtest/pipeline.py` (Feature 3.8) that orchestrates sweep → zipline → evaluate chaining.
- **Strategy_Dispatcher**: The `StrategyDispatcher` class in `src/execution/dispatcher.py` (Feature 5.1) that activates strategies for live execution.

---

## Requirements

### Requirement 1: BacktestAssumptions Pydantic Model

**User Story:** As a researcher, I want a structured, validated model for per-strategy backtest configuration, so that execution timing and future research settings are enforced consistently across all engines.

#### Acceptance Criteria

1. THE BacktestAssumptions model SHALL be a Pydantic `BaseModel` with `strict=True` and `frozen=True` in `src/strategy/models.py`.
2. THE BacktestAssumptions model SHALL contain an `execution_timing` field of type `Literal["NEXT_OPEN", "SAME_CLOSE"]` with a default value of `"NEXT_OPEN"`, such that `BacktestAssumptions()` with no arguments produces a valid instance with `execution_timing == "NEXT_OPEN"`.
3. IF the BacktestAssumptions model is instantiated with an `execution_timing` value that is not one of the accepted literals — including wrong-type values (integer, `None`, boolean) and string values outside the Literal set — THEN THE model SHALL raise a Pydantic `ValidationError`.
4. THE BacktestAssumptions model SHALL be serializable to JSON via `model_dump_json()` and deserializable via `model_validate_json()`, such that for any valid instance `model_validate_json(instance.model_dump_json()) == instance` holds.
5. WHEN `model_validate_json()` receives a JSON blob that is missing fields present on the model or that contains unrecognized fields, THE BacktestAssumptions model SHALL deserialize successfully — filling missing fields with their declared defaults and ignoring unrecognized fields — so that neither forward nor backward version skew causes a `ValidationError`.
6. IF an attribute of a BacktestAssumptions instance is assigned after construction, THEN THE model SHALL raise an error preventing the mutation.

---

### Requirement 2: Strategy Registry Schema Extension

**User Story:** As a researcher, I want execution timing preferences stored alongside each strategy in the registry, so that pipelines and dashboards can retrieve per-strategy backtest assumptions without external configuration files.

#### Acceptance Criteria

1. THE Registry_Schema SHALL include a `backtest_assumptions` column of type `TEXT DEFAULT NULL` (JSON-serialized) in the `strategies` table of `strategy_registry.sqlite`.
2. WHEN the `backtest_assumptions` column does not exist in the `strategies` table of an existing database, THE system SHALL add it via `ALTER TABLE strategies ADD COLUMN backtest_assumptions TEXT DEFAULT NULL` during registry database initialization, preserving all existing rows and column values.
3. THE `backtest_assumptions` column SHALL accept `NULL` values for strategies created before this feature.
4. WHEN `backtest_assumptions` is `NULL` for a strategy row, THE system SHALL treat the strategy as having default assumptions equivalent to `BacktestAssumptions()` with all fields at their model-defined defaults (initially `execution_timing: "NEXT_OPEN"`).
5. WHEN a non-NULL `backtest_assumptions` value is read from the database, THE system SHALL deserialize and validate it via the BacktestAssumptions model. IF deserialization or validation fails — whether from malformed JSON or schema-invalid content — THEN THE system SHALL log a `WARNING` with `[SYSTEM.DATA]` domain tag including the strategy name and the validation error, and return `BacktestAssumptions()` (model defaults).
6. IF the `backtest_assumptions` column already exists in the `strategies` table when migration runs, THEN THE system SHALL skip the column addition without error or schema change.
7. IF the schema migration for `backtest_assumptions` fails due to a database error, THEN THE system SHALL propagate the error to the caller without suppression, preventing further registry operations on the affected database.

---

### Requirement 3: Registry Read/Write API

**User Story:** As a pipeline component, I want a clean API to read and write backtest assumptions for a strategy, so that multiple callers (CLI, pipeline, future dashboard) use the same validated path.

#### Acceptance Criteria

1. WHEN `_persist_to_registry()` executes for a strategy, THE Zipline_Engine SHALL write the strategy's `backtest_assumptions` JSON into the `backtest_assumptions` column of that strategy's row in the `strategies` table.
2. THE Research_Pipeline SHALL expose a method that accepts a `strategy_name` string and returns that strategy's `backtest_assumptions` from the `strategies` table as a validated `BacktestAssumptions` instance.
3. WHEN writing `backtest_assumptions`, THE system SHALL serialize it via `BacktestAssumptions.model_dump_json()`.
4. IF the `backtest_assumptions` column is `NULL` for the requested strategy, THEN THE system SHALL return a `BacktestAssumptions` instance populated with default field values.
5. IF a stored `backtest_assumptions` blob fails validation, THEN THE system SHALL log a `WARNING` with the strategy name and validation error, and return `BacktestAssumptions()` (defaults).
6. IF the requested `strategy_name` does not exist in the `strategies` table, THEN THE system SHALL raise an error indicating the strategy was not found.

---

### Requirement 4: Engine Routing Based on Execution Timing

**User Story:** As a researcher, I want strategies with `SAME_CLOSE` timing to automatically route to the Portfolio Simulator instead of Zipline, so that I get accurate close-price fills without manual engine selection.

#### Acceptance Criteria

1. WHEN the Research_Pipeline processes a candidate with `execution_timing == "SAME_CLOSE"`, THE pipeline SHALL route that candidate to the close-fill simulation path (`_run_close_fill_for_candidate()`) instead of the Zipline_Engine.
2. WHEN the Research_Pipeline processes a candidate whose `execution_timing` is `"NEXT_OPEN"`, absent, or `None`, THE pipeline SHALL route that candidate to the Zipline_Engine.
3. THE engine routing decision SHALL be logged at `INFO` level with the strategy name, execution timing value, and selected engine name.
4. WHEN a candidate with `execution_timing == "SAME_CLOSE"` is routed to the close-fill simulation path, THE pipeline SHALL use close prices as fill prices in `vbt.Portfolio.from_signals()` by passing the close array as the open parameter.
5. WHEN a `SAME_CLOSE` candidate is routed to the Portfolio_Simulator, THE pipeline SHALL compute metrics via `MetricsCalculator` using the IS/OOS split ratio from the sweep configuration, and persist results to the Strategy_Registry using the same metrics column (`zipline_metrics_json`) and the same metric field set (all keys from `METRIC_REGISTRY`) as Zipline-routed candidates.
6. IF the Research_Pipeline encounters a candidate whose `execution_timing` value is not one of `"SAME_CLOSE"`, `"NEXT_OPEN"`, or `None`, THEN THE pipeline SHALL set that candidate's status to `"error"`, log at `ERROR` level with the strategy name and the unrecognized value, and continue processing remaining candidates.
7. IF the Portfolio_Simulator raises an error during simulation of a `SAME_CLOSE` candidate, THEN THE pipeline SHALL set that candidate's status to `"error"`, log the failure at `ERROR` level with the strategy name, and continue processing remaining candidates without halting the pipeline run.

---

### Requirement 5: Zipline Engine Guard for SAME_CLOSE

**User Story:** As a researcher, I want clear feedback when a strategy's configured timing is incompatible with the Zipline engine, so that I don't accidentally run a SAME_CLOSE strategy through an engine that only supports next-open fills.

#### Acceptance Criteria

1. WHEN `ZiplinePortfolioEngine.run()` is called with one or more strategies whose registry entry has `execution_timing == "SAME_CLOSE"`, THE engine SHALL log one `WARNING` per SAME_CLOSE strategy stating that Zipline applies next-open fill semantics and that the Portfolio Simulator should be used for same-close execution timing.
2. WHEN a SAME_CLOSE strategy is included in a `ZiplinePortfolioEngine.run()` call, THE engine SHALL complete the run and return backtest results using next-open fill semantics, without rejecting or aborting the run.
3. THE warning message SHALL include the strategy name and reference both `research.py simulate` and the `--execution-timing NEXT_OPEN` override as alternatives.
4. WHEN `ZiplinePortfolioEngine.run()` is called and no strategy in the batch has `execution_timing == "SAME_CLOSE"`, THE engine SHALL NOT log the timing compatibility warning.

---

### Requirement 6: CLI Override for Execution Timing

**User Story:** As a researcher, I want to override a strategy's stored execution timing for a single pipeline run, so that I can compare results across timing modes without modifying the registry.

#### Acceptance Criteria

1. THE `research.py pipeline` command SHALL accept a `--execution-timing` argument with accepted values `NEXT_OPEN` and `SAME_CLOSE`, matched case-insensitively.
2. WHEN `--execution-timing` is provided, THE pipeline SHALL use the CLI value instead of the strategy's registry value for all strategies processed in that invocation.
3. WHEN `--execution-timing` is not provided, THE pipeline SHALL read the strategy's `backtest_assumptions.execution_timing` from the registry.
4. IF `--execution-timing` is not provided AND the strategy's registry record has no `backtest_assumptions.execution_timing` value, THEN THE pipeline SHALL default to `NEXT_OPEN`.
5. THE CLI override SHALL NOT modify the strategy's stored `backtest_assumptions` in the registry.
6. IF a value other than `NEXT_OPEN` or `SAME_CLOSE` (case-insensitive) is provided to `--execution-timing`, THEN THE CLI SHALL print an error message indicating the valid values and exit with code 1.
7. WHEN the pipeline resolves the effective execution timing, THE pipeline SHALL log the resolved value and its source (CLI override or registry default) at INFO level.

---

### Requirement 7: CLI for Setting Execution Timing

**User Story:** As a researcher, I want a CLI command to set or update a strategy's execution timing preference, so that I can configure strategies without directly editing the database.

#### Acceptance Criteria

1. THE `research.py set-timing` command SHALL accept `--strategy <name>` and `--timing <NEXT_OPEN|SAME_CLOSE>` as required arguments.
2. WHEN invoked with valid arguments, THE command SHALL read the strategy's existing `backtest_assumptions` JSON from the registry (treating `NULL` as `{}`), merge the new `execution_timing` value into the parsed dict, construct a `BacktestAssumptions` instance from the merged dict via `model_validate()`, and write back the result via `model_dump_json()` — ensuring only model-recognized fields survive the round-trip and any unrecognized keys from prior manual edits are dropped.
3. IF the strategy does not exist in the registry, THEN THE command SHALL print an error message indicating the strategy name was not found and exit with code 1.
4. WHEN the update succeeds, THE command SHALL print a confirmation message including the strategy name and the new timing value, and exit with code 0.
5. THE command SHALL validate the timing value via the BacktestAssumptions model before writing.
6. IF the provided `--timing` value fails BacktestAssumptions model validation, THEN THE command SHALL print an error message indicating the accepted values (`NEXT_OPEN`, `SAME_CLOSE`) and exit with code 1.
7. IF the registry database is unreachable or the write operation fails, THEN THE command SHALL print an error message indicating the database failure and exit with code 1.

---

### Requirement 8: Live Path Informational Warning

**User Story:** As an operator, I want to be warned when activating a strategy that was backtested with SAME_CLOSE timing, so that I understand live execution will use next-open fills regardless.

#### Acceptance Criteria

1. WHEN `live.py` activates a strategy via `StrategyDispatcher._activate_single_strategy()`, THE dispatcher SHALL query the strategy's `backtest_assumptions.execution_timing` from the Strategy_Registry by matching on the strategy's `name` property.
2. IF `execution_timing == "SAME_CLOSE"`, THEN THE dispatcher SHALL log a `WARNING` with domain `[STRATEGY.EXEC]` that includes the strategy name and indicates the strategy was backtested with same-close timing but live execution uses next-open fills.
3. THE warning SHALL NOT block strategy activation — it is informational only.
4. IF the Strategy_Registry database file is missing, the connection times out, the strategy has no registry entry, the `backtest_assumptions` column is `NULL`, or the JSON blob fails `BacktestAssumptions` validation, THEN THE dispatcher SHALL skip the check without logging an error or warning and proceed with activation unchanged.
5. THE registry lookup SHALL use a read-only connection to `strategy_registry.sqlite` with a timeout of 1 second to avoid blocking the activation flow.

---

### Requirement 9: Portfolio Simulator Metrics Persistence Parity

**User Story:** As a researcher, I want strategies routed through the Portfolio Simulator to have their metrics stored in the same structured format as Zipline-routed strategies, so that evaluation, reporting, and downstream consumers work identically regardless of engine.

#### Acceptance Criteria

1. WHEN the Research_Pipeline routes a candidate to the Portfolio_Simulator, THE pipeline SHALL split the resulting equity curve temporally using the sweep's configured OOS split ratio (default 0.3), invoke `MetricsCalculator.compute_all()` independently on the IS and OOS slices, and pass the simulation's bar size as `bar_duration_minutes` so that annualized metrics use the correct scaling factor.
2. THE pipeline SHALL persist the Portfolio_Simulator candidate's metrics to the `strategies.metrics_json` column using the same 5-key structured JSON format as the Zipline path — keys: `is_metrics`, `oos_metrics`, `bar_size`, `data_start_date`, `data_end_date` — with NaN and Inf values replaced by null, keys sorted alphabetically, and the metric sub-dicts containing the full key set produced by `MetricsCalculator.compute_all()`.
3. WHEN the EvaluationPipeline processes a Portfolio_Simulator-produced strategy, THE evaluation pipeline SHALL parse the `strategies.metrics_json` column, extract `is_metrics` and `oos_metrics`, and pass them to the evaluator chain using the same code path as Zipline-produced strategies, with no engine-conditional branching in the evaluation logic.
4. THE `source` field in `pipeline_runs` SHALL record invocation origin (`"manual"` or `"agent"`) and SHALL NOT vary based on which simulation engine executed the candidate.
5. IF `MetricsCalculator.compute_all()` raises an exception or the Portfolio_Simulator produces an equity curve with fewer than 2 data points for either the IS or OOS slice after temporal splitting, THEN THE pipeline SHALL set the candidate status to `"error"`, log the failure at WARNING with the candidate's symbol and rank, and proceed to the next candidate without halting the pipeline run.

---

## Non-Functional Requirements

### NFR-1: Backward Compatibility

THE system SHALL maintain full backward compatibility with existing strategies that have no `backtest_assumptions` column or a `NULL` value. All existing pipeline, evaluation, stress test, and reporting workflows SHALL continue to function identically without modification.

### NFR-2: Performance

THE registry schema migration (adding the `backtest_assumptions` column) SHALL complete in under 1 second for databases with up to 10,000 strategy rows. The migration SHALL use `ALTER TABLE ADD COLUMN` which is O(1) in SQLite.

### NFR-3: Test Coverage

All new code paths SHALL achieve 80% line coverage per `tech_constraints.md` §5 (standard path). Round-trip property tests SHALL verify `BacktestAssumptions` serialization/deserialization and schema forward-compatibility.

### NFR-4: Forward Compatibility

THE `BacktestAssumptions` model SHALL be designed so that Feature 6.2b can add fields (`transaction_cost_model`, `slippage_bps`, `fill_model`) without breaking existing serialized blobs. New fields MUST have defaults. The JSON schema is additive-only.

### NFR-5: Research Path Only

THE execution timing choice SHALL NOT affect any live execution behaviour. THE live path's only interaction is the informational warning in the dispatcher (Requirement 8), which reads the registry as a one-way lookup. THE dispatcher MAY import `BacktestAssumptions` from `src.strategy.models` for validated parsing of the registry column — this import direction is permitted by `architecture.md` §4 (`src/strategy/` is in the allowed import set for `src/execution/`).

### NFR-6: SQL Parameterization

All SQL statements that include user-provided or externally-sourced values (including `strategy_name` from CLI arguments) SHALL use parameterized queries (`?` placeholders) rather than string interpolation. This applies to all registry reads, writes, and migrations in this feature.

---

## Edge Cases & Failure Modes

### EC-1: Strategy With No Registry Entry

A strategy may exist as a `.py` file in `src/strategy/implementations/` but have no row in `strategy_registry.sqlite` (never been through a sweep). The pipeline and dispatcher SHALL treat this as `execution_timing == "NEXT_OPEN"` (default). No error, no warning.

### EC-2: Corrupted backtest_assumptions JSON

A manually edited or corrupted JSON blob in the `backtest_assumptions` column SHALL NOT crash any consumer. The `BacktestAssumptions` model validation catches malformed JSON; consumers fall back to defaults with a `WARNING` log.

### EC-3: CLI Override With Registry Read Failure

If the registry database is locked or unavailable when the pipeline attempts to read `backtest_assumptions`, and no CLI override was provided, the pipeline SHALL fall back to `NEXT_OPEN` with a `WARNING` log. The pipeline run SHALL NOT abort for a registry read failure on an optional field.

### EC-4: SAME_CLOSE With Zipline Direct Invocation

If a user bypasses the pipeline and calls `ZiplinePortfolioEngine.run()` directly for a strategy with `SAME_CLOSE` timing, the Zipline engine logs a warning but proceeds with next-open fills. This is by design — Zipline always fills at next-open. The user gets the warning and can switch to the Portfolio Simulator.

### EC-5: Strategy With LIMIT Fill Model in Registry

The `BacktestAssumptions.execution_timing` field covers `NEXT_OPEN` and `SAME_CLOSE` only. The `LIMIT` fill model is a Portfolio Simulator-specific configuration set via `SimulationConfig.fill_model`, not via registry assumptions. The two concerns are orthogonal — `execution_timing` governs the pipeline's engine routing, while `fill_model` is set at simulation time.

### EC-6: Mixed Timing in Multi-Strategy Pipeline Run

If a pipeline run processes multiple candidates (top-N from a sweep), each candidate's timing is resolved independently. Candidate A may route to Zipline (NEXT_OPEN) while Candidate B routes to Portfolio Simulator (SAME_CLOSE) within the same `run_full()` invocation. Each candidate's engine routing and metrics computation are isolated.

### EC-7: Concurrent Registry Writes

Multiple pipeline runs writing `backtest_assumptions` for the same strategy simultaneously could produce a race condition. SQLite's WAL journal mode (already configured project-wide per SR-06) handles this via row-level locking. The last writer wins, which is acceptable — the most recent pipeline run's timing choice is the authoritative one.

### EC-8: Live Dispatcher Registry Timeout

The dispatcher's registry lookup (Requirement 8) uses a 1-second timeout. If the registry database is on a slow disk or locked by a research.py process, the timeout fires and the dispatcher skips the check. This prevents the live activation path from being blocked by the research database.

---

## Acceptance Criteria Summary

| ID | Requirement | Criterion | Pattern |
|---|---|---|---|
| AC-1.1 | Req 1 | BacktestAssumptions model in `src/strategy/models.py` with `strict=True`, `frozen=True` | Ubiquitous |
| AC-1.2 | Req 1 | `execution_timing` field: `Literal["NEXT_OPEN", "SAME_CLOSE"]`, default `"NEXT_OPEN"`, no-arg construction valid | Ubiquitous |
| AC-1.3 | Req 1 | Invalid value (wrong type or out-of-set string) raises `ValidationError` | Unwanted |
| AC-1.4 | Req 1 | Round-trip: `model_validate_json(model_dump_json()) == original` | Ubiquitous |
| AC-1.5 | Req 1 | Forward/backward compatible: missing fields default, unrecognized fields ignored | Ubiquitous |
| AC-1.6 | Req 1 | Frozen: attribute assignment after construction raises error | Ubiquitous |
| AC-2.1 | Req 2 | `backtest_assumptions TEXT DEFAULT NULL` column in `strategies` table | Ubiquitous |
| AC-2.2 | Req 2 | Auto-migration via `ALTER TABLE ADD COLUMN` during registry initialization | Event-driven |
| AC-2.3 | Req 2 | `NULL` values accepted for pre-existing strategies | Ubiquitous |
| AC-2.4 | Req 2 | `NULL` treated as default assumptions (`execution_timing: "NEXT_OPEN"`) | Ubiquitous |
| AC-2.5 | Req 2 | Malformed/invalid JSON falls back to defaults with `[SYSTEM.DATA]` WARNING | Unwanted |
| AC-2.6 | Req 2 | Column already exists — migration skips without error | Unwanted |
| AC-2.7 | Req 2 | Migration DB error propagated to caller | Unwanted |
| AC-3.1 | Req 3 | `_persist_to_registry()` writes `backtest_assumptions` JSON column | Ubiquitous |
| AC-3.2 | Req 3 | Pipeline read method returns validated `BacktestAssumptions` instance | Ubiquitous |
| AC-3.3 | Req 3 | Write via `model_dump_json()` | Ubiquitous |
| AC-3.4 | Req 3 | Read NULL returns default `BacktestAssumptions` | Ubiquitous |
| AC-3.5 | Req 3 | Read corrupt JSON returns defaults with WARNING | Unwanted |
| AC-3.6 | Req 3 | Non-existent strategy raises error | Unwanted |
| AC-4.1 | Req 4 | SAME_CLOSE routes to close-fill simulation path | Event-driven |
| AC-4.2 | Req 4 | NEXT_OPEN / absent / None routes to Zipline | Event-driven |
| AC-4.3 | Req 4 | Routing decision logged at INFO with strategy, timing, engine | Ubiquitous |
| AC-4.4 | Req 4 | Close-fill path uses close prices as fill prices via vbt.Portfolio.from_signals(open=close) | Event-driven |
| AC-4.5 | Req 4 | Metrics computed with same IS/OOS split and persisted in same format as Zipline | Ubiquitous |
| AC-4.6 | Req 4 | Unrecognized timing value sets candidate status to error, logs, continues | Unwanted |
| AC-4.7 | Req 4 | Portfolio Simulator error sets candidate status to error, logs, continues | Unwanted |
| AC-5.1 | Req 5 | Zipline logs one WARNING per SAME_CLOSE strategy | Event-driven |
| AC-5.2 | Req 5 | Warning is informational — run completes with next-open fills | Ubiquitous |
| AC-5.3 | Req 5 | Warning includes strategy name and alternative suggestions | Ubiquitous |
| AC-5.4 | Req 5 | No SAME_CLOSE strategies — no timing warning logged | Ubiquitous |
| AC-6.1 | Req 6 | `--execution-timing` CLI arg on `research.py pipeline`, case-insensitive | Optional |
| AC-6.2 | Req 6 | CLI value overrides registry value for all strategies in invocation | Event-driven |
| AC-6.3 | Req 6 | No CLI arg reads from registry | Event-driven |
| AC-6.4 | Req 6 | No CLI arg and no registry value defaults to NEXT_OPEN | Event-driven |
| AC-6.5 | Req 6 | CLI override does not modify registry | Ubiquitous |
| AC-6.6 | Req 6 | Invalid CLI value prints error with valid values, exits code 1 | Unwanted |
| AC-6.7 | Req 6 | Resolved timing and source logged at INFO | Ubiquitous |
| AC-7.1 | Req 7 | `research.py set-timing` with required `--strategy` and `--timing` args | Ubiquitous |
| AC-7.2 | Req 7 | Merge via model_validate() + model_dump_json() round-trip — drops unrecognized keys | Event-driven |
| AC-7.3 | Req 7 | Non-existent strategy prints error, exits code 1 | Unwanted |
| AC-7.4 | Req 7 | Success prints confirmation with strategy name and timing, exits code 0 | Event-driven |
| AC-7.5 | Req 7 | Validates via BacktestAssumptions before writing | Ubiquitous |
| AC-7.6 | Req 7 | Invalid timing value prints accepted values, exits code 1 | Unwanted |
| AC-7.7 | Req 7 | DB unreachable or write failure prints error, exits code 1 | Unwanted |
| AC-8.1 | Req 8 | Dispatcher queries registry on activation by strategy name | Event-driven |
| AC-8.2 | Req 8 | SAME_CLOSE logs WARNING with `[STRATEGY.EXEC]` domain and strategy name | Event-driven |
| AC-8.3 | Req 8 | Warning does not block activation | Ubiquitous |
| AC-8.4 | Req 8 | Any registry failure (missing DB, timeout, no entry, NULL, invalid JSON) — skip silently | Unwanted |
| AC-8.5 | Req 8 | Read-only connection with 1-second timeout | Ubiquitous |
| AC-9.1 | Req 9 | IS/OOS split, MetricsCalculator with bar_duration_minutes for correct annualization | Ubiquitous |
| AC-9.2 | Req 9 | 5-key structured JSON format identical to Zipline path with NaN→null, sorted keys | Ubiquitous |
| AC-9.3 | Req 9 | Evaluation pipeline reads metrics via same code path — no engine branching | Ubiquitous |
| AC-9.4 | Req 9 | `source` field records invocation origin, not engine type | Ubiquitous |
| AC-9.5 | Req 9 | Metrics error or insufficient data — candidate status error, log, continue | Unwanted |
