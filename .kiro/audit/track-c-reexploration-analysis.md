# Track C Re-Exploration Analysis — Step 0

**Date**: 2026-09-05
**Scope**: Full repository, Phases 1-5, 8, 9A, 9B built. Re-exploration continuing from C-15.
**Prior Track C**: C-01 through C-15 (2026-09-03), 12 accepted and executed, 2 rejected, 1 self-withdrawn.
**Prior Track A**: A-001 through A-041, all Done. Re-audit completed 2026-09-04.
**Prior Track B**: B-001 through B-040+, all Done. Coverage gaps addressed.

## Repository State Summary

| Package | Files | Lines | Description |
|---------|-------|-------|-------------|
| `src/core/` | 13 | 2,439 | Config, precision, contracts, errors, logging, types, context, ranking, bar, const, request_ids |
| `src/gateway/` | 4 | 2,095 | TWS connection, janus bridge, rate limiter, order IDs |
| `src/execution/` | 16 | 17,897 | Execution manager, risk gate, state, reconciliation, capital, drift, shutdown, dispatcher, universe scheduler, portfolio risk, position monitor/commands, ranking, theoretical monitor |
| `src/backtest/` | 21 | 21,321 | Vectorbt, Zipline, parameter sweep, metrics, evaluation, reporting, sensitivity, stress test, adhoc, pipeline, correlation, sizing, monte carlo, walk-forward, portfolio simulator, trade analysis, universe adapter |
| `src/data/historical/` | 12 | 6,314 | Downloader, normalizer, parquet store, metadata, models, ingest, reconciliation, market hours, resolver, progress, download service |
| `src/data/live/` | 5 | 2,001 | Feed manager, aggregator, bar accumulator, gap fill |
| `src/data/` (root) | 2 | 719 | Research client, `__init__` |
| `src/strategy/` | 7 | 2,287 | BaseStrategy, BaseUniverseStrategy, models, validation gate, implementations |
| `src/indicators/` | 4 | 1,651 | Core (10 indicators), adapter, custom, `__init__` |
| `src/cli/` | 4 | 4,337 | Shared utilities, research commands |
| `src/dashboard/` | 2 | 97 | Position routes (minimal FastAPI skeleton) |
| **Total src/** | **91** | **~61,158** | |

**Tests**: ~140+ test files, ~140,000+ lines. 8,220 passing, 0 failures, 118 skipped.
**Specs**: 42 spec directories covering all built features.
**Steering files**: 10 files, ~3,548 lines total.

---

## Per-Area Analysis

### 1. Architecture and Module Boundaries

- **Observations**: The C-01 split (`src/live/` → `src/gateway/` + `src/execution/`) has worked extremely well in practice. The one-way dependency direction (`execution → gateway`, never reverse) is clean — verified by import-linter (8 contracts, 0 broken). No `src/gateway/` imports appear in `src/execution/` at runtime level. Gateway knows nothing about trading logic; execution knows nothing about wire protocols.

- **Working well**:
  - Import-linter enforcement is real and working (8 contracts configured in pyproject.toml).
  - `LiveContext` pattern (C-08) successfully reduces constructor boilerplate across all Phase 4-5 classes.
  - `_position_utils.py` was a smart extraction to share reconciliation helpers between `BootReconciler` and `PositionMonitor` without coupling.
  - `src/data/live/` correctly avoids importing from `src/gateway/` and `src/execution/` — it uses duck-typed `Any` for the gateway dependency at runtime.

- **Improvement opportunities**:

  1. **`src/execution/` is the new monolith**: 16 files, 17,897 lines — it's the single largest package by far and still growing. `execution.py` alone is 2,289 lines containing both `VirtualLedger` (in-memory position tracker with FIFO cost basis, complex fill processing) and `ExecutionManager` (signal validation, order construction, audit persistence, emergency liquidation). These are two distinct responsibilities with different change frequencies. The `state.py` module is 2,041 lines handling 6+ tables. `dispatcher.py` is 1,818 lines. `universe_scheduler.py` is 2,220 lines. Five modules exceed 1,400 lines — a high concentration of complexity. The package has clear internal cohesion groups that could be subpackages: (a) order lifecycle (`execution.py`, `risk.py`, `ranking.py`), (b) state management (`state.py`, `reconciliation.py`, `_position_utils.py`), (c) strategy orchestration (`dispatcher.py`, `capital.py`, `drift.py`), (d) position management (`position_monitor.py`, `position_commands.py`, `portfolio_risk.py`), (e) universe (`universe_scheduler.py`), (f) infrastructure (`shutdown.py`, `theoretical_monitor.py`).

  2. **`src/cli/research/commands.py` at 4,010 lines**: The C-02 refactor moved code from `research.py` into `src/cli/`, but the monolith just moved — `commands.py` is now the largest single file in the codebase. It contains 18+ `_cmd_*` handler functions, display helpers, argument parser construction, and universe symbol resolution. Each command handler is 50-200 lines of inline dependency wiring + execution + display formatting. The `_build_parser()` function alone is likely 300+ lines. This file would benefit from decomposition into per-subcommand modules or at least functional groupings.

  3. **`research.py` backward-compat re-exports**: `research.py` is now a thin entry point that re-exports ~30 private names (`_cmd_sweep`, `_build_parser`, `_parse_date`, etc.) from `src/cli/` for backward compatibility with test imports. These re-exports of private (`_`-prefixed) names across module boundaries violate the spirit of `contracts.md` §1 ("NEVER access private attributes from outside the owning class" — extends to module-level privates by B-010's reasoning). Tests should import directly from `src/cli/research/commands` or `src/cli/shared`.

  4. **`src/core/bar.py` and `src/core/contracts.py` at 0% coverage**: Both were created during Track C (C-06 and C-10) as forward-compatibility assets. `BarRecord` is consumed by `FeedManager` (data/live), but neither module has dedicated core-level tests. `contracts.py` is consumed by the gateway and research client but similarly has no `tests/unit/core/` tests. Track A flagged this but it remains unresolved.

- **Rules that would be broken**: Splitting `src/execution/` into subpackages would modify `architecture.md` §2 (project layout), §3 (module responsibilities), §4 (cross-contamination DAG). None of these changes would weaken safety — they'd increase module focus.
- **Safety-critical**: NO — structural reorganization of an existing package.

---

### 2. Threading Model

- **Observations**: The janus bridge is built and working. The EWrapper → janus → asyncio flow in `gateway.py` is clean: every EWrapper callback wraps its work in `try/except Exception` (scoped exception per `tech_constraints.md` §3), pushes structured event dicts to `janus_queue.sync_q`, and the `run_dispatcher()` coroutine consumes from the async side. The C-09 scoped exception for kill switch `loop.call_soon_threadsafe()` is implemented but its usage is carefully confined to `_activate_kill_switch_from_callback()`.

- **Working well**:
  - The 3-thread model (EReader, EClient.run, asyncio main) is correctly implemented.
  - `_push_event()` does runtime validation when DEBUG schema validation is enabled, with explicit `if "type" not in event` / `if "timestamp" not in event` guards (hardened by B-015 from assertions to explicit checks).
  - The `KNOWN_EVENT_TYPES` frozenset provides a closed set of event types — consumers can't register for unknown types.
  - Gateway reconnection with exponential backoff (1s → 2s → 4s → 8s → 15s, 30s budget) is implemented.

- **Improvement opportunities**:

  1. **Pydantic event models are DEBUG-only**: The 20+ Pydantic event models (`TickPriceEvent`, `OrderStatusEvent`, etc.) are only validated during DEBUG schema checking (inside `_push_event` with a try/except that catches all exceptions and logs a warning). In production, events flow as raw `dict[str, Any]` through the entire pipeline. The execution layer defines its own `_OrderStatusEventModel` and `_ErrorEventModel` for validation at its trust boundary, and reconciliation defines `_PositionEventModel`, `_OpenOrderEventModel`, `_OrderStatusEventModel` — three separate Pydantic model hierarchies for what are essentially the same event types. This triple-definition of event schemas (gateway DEBUG models, execution models, reconciliation models) is a maintenance risk. A single shared event model library would reduce duplication while maintaining the trust-boundary validation principle.

  2. **No consumer-side event type exhaustiveness check**: Consumers register for specific event types, but there's no mechanism to detect when a consumer receives an event type it didn't expect. The dispatcher fans out based on registered types, which is correct, but downstream processing (e.g., in `FeedManager._process_event()` or `ExecutionManager.on_gateway_event()`) typically uses `if event["type"] == "tick_price": ...` chains without an `else` branch that would log unexpected types. This is not a bug today, but as event types grow, silent drops are possible.

- **Rules that would be broken**: None for observation 1 (could be done within existing rules by creating shared models in `src/core/`). None for observation 2 (defensive coding enhancement).
- **Safety-critical**: Observation 1 touches the live data path indirectly (event validation). YES — but the change would be safety-positive (stronger validation).

---

### 3. Numeric Precision

- **Observations**: The float64/Decimal hybrid split is implemented consistently. `to_execution_decimal()` in `src/core/precision.py` is the sole `Decimal(str())` conversion point in production code — confirmed by grep (all other `Decimal(str())` occurrences are in test files). The Track A audit (A-024) found scattered `Decimal(str())` conversions in the live path and those were fixed.

- **Working well**:
  - `to_execution_decimal()` handles all edge cases: NaN, Inf, subnormals, negative zero.
  - Every monetary class (`VirtualPosition`, `CapitalSummary`, `GateResult.final_quantity`, etc.) uses `Decimal`.
  - `_ZERO: Decimal = Decimal("0")` constants are used consistently across execution modules.
  - The `PrecisionError` exception is raised for invalid inputs, never silently coerced.

- **Improvement opportunities**:

  1. **`_OrderStatusEventModel` in execution.py uses `strict=False`**: The event validation models at the execution trust boundary have `model_config = {"strict": False}`, which means Pydantic silently coerces types. This is at odds with `contracts.md` §5 ("`strict=True` mandatory for all live execution path models"). The comment explains this is intentional because gateway events arrive as raw dicts with potentially mixed types, but this is exactly the case where strict validation should catch type mismatches early. The fill processing downstream creates `Decimal` values from these float fields — any silent coercion at this stage propagates.

  2. **`BarRecord` model consumed but not fully leveraged**: `BarRecord` (C-06) is used by `FeedManager` for bar validation, but the bar accumulator and aggregator still construct and pass raw dicts internally. The trust boundary validation happens at the FeedManager level, but the internal bar representation remains untyped dicts until that point.

- **Rules that would be broken**: Changing event models to `strict=True` would enforce `contracts.md` §5 more fully — no rule broken.
- **Safety-critical**: YES — precision at the execution boundary is safety-critical.

---

### 4. Risk Gate Implementation

- **Observations**: The 10-gate sequential model in `risk.py` is well-implemented. `RiskGate.evaluate()` processes gates 1-10 in strict order. First failure rejects (except Gate 5 which truncates and Gate 10 which queues). Universe strategy gate modifications (Gates 3, 4, 9 skipped; others modified) are handled via the `BracketPolicy` enum and explicit `is_universe` checks.

- **Working well**:
  - Gate ordering is logical: kill switch → RTH → no-fly → freshness → size cap → concentration → capital → price cap → bracket → rate limiter.
  - `GateResult` frozen dataclass provides clean outcome reporting with gate number and rejection reason.
  - Freshness windows are timeframe-proportional (C-11 implementation).
  - No-fly zone computation uses `zoneinfo.ZoneInfo("US/Eastern")` with DST handling.
  - `CapitalReservationChecker` and `RTHChecker` are injectable protocols — clean dependency injection for testing.

- **Improvement opportunities**:

  1. **Gate 6 (portfolio concentration) uses `last_price` from injected provider, but the provider interface is loosely typed**: The `SymbolPriceProvider` protocol in `src/core/types.py` requires `async def get_last_price(symbol: str) -> float | None`. When price is `None` (no tick data yet), Gate 6 falls back to zero notional — which would never trigger the concentration check. This means a strategy could accumulate a concentrated position in a symbol before any tick data arrives. The fallback behavior should log a warning and possibly use the entry price from the virtual ledger as a conservative estimate.

  2. **Gate 8 (price cap) applies to entry limit orders only but the 0.5% threshold is hardcoded as `_PRICE_CAP_PCT = Decimal("0.005")`**: This is a magic number that should be configurable via `config.yaml → risk.price_cap_pct`. Currently it's a module constant — changing it requires a code change rather than a config change. This contradicts the general principle of configurability for risk parameters.

- **Rules that would be broken**: Making `_PRICE_CAP_PCT` configurable would require adding a field to `RiskConfig` in `product_requirements.md` §2 — a schema addition, not a rule break.
- **Safety-critical**: YES — observation 1 (concentration check bypass on missing price data) is a genuine risk gap.

---

### 5. Config Schema

- **Observations**: `config.py` is well-structured with 28+ frozen Pydantic sub-models covering all configuration sections. The `model_validator` on `StrategyConfig` enforces the C-11 safety check (budget_ms < 10% of timeframe interval). The `IBKRConfig.active_client_id` computed property derives the correct client ID from `trading_mode`. All sub-models use `frozen=True`.

- **Working well**:
  - Literal types (C-05) working well for `trading_mode`, `drawdown_reference`, etc.
  - `${ENV_VAR}` resolution in YAML values via `_ENV_VAR_PATTERN` regex.
  - `resolve_config_path()` handles default config path discovery cleanly.
  - `PerStrategyDriftOverride`, `UniverseBracketOverrideConfig`, `PortfolioRiskOverrideConfig` — good use of nested override models.

- **Improvement opportunities**:

  1. **Config schema has grown substantially without documentation sync**: `config.py` now defines 28+ sub-model classes. Track A (A-039) found 5 sections missing from `product_requirements.md` §2. The config schema in the steering file and the actual Pydantic models are drifting — the steering file shows a YAML example but doesn't document `monitoring`, `ranking`, `portfolio_risk`, `execution.universe_strategies`, `execution.universe_bracket_overrides`, etc. This drift means a human reading only the steering file would miss ~30% of the actual configuration surface.

  2. **No config file versioning**: The config file has no version field. As the schema grows across phases, there's no way to detect when a config file was written for an older schema version and is missing required fields. Pydantic defaults mask this — a config file from Phase 3 would load fine in Phase 5 because all new fields have defaults, but the operator wouldn't know they're running with Phase 5 defaults they didn't intentionally choose.

  3. **`execution` section mixes single-symbol and universe strategy config**: `ExecutionConfig` contains both `lifecycle_policy` (single-symbol TIF model) and `universe_strategies` (universe strategy list) + `universe_bracket_overrides` + `universe_eod_refresh_*`. These are conceptually separate concerns — mixing them in one section makes the config file harder to reason about.

- **Rules that would be broken**: Adding a version field would modify `product_requirements.md` §2 config schema.
- **Safety-critical**: Observation 1 (schema drift) — NO (documentation). Observation 2 (versioning) — MEDIUM (operator could unknowingly run with wrong defaults).

---

### 6. Phase 6/7 Readiness

- **Observations**: Phase 6 (Dashboard) has a minimal skeleton in `src/dashboard/position_routes.py` (97 lines, 2 routes for flatten/reduce commands). Phase 7 (AI Generation) has no code. The `src/notifications/` package doesn't exist yet.

- **Improvement opportunities**:

  1. **Dashboard skeleton lacks health endpoint**: `product_requirements.md` §4 DB-10 requires `GET /health`. The current `position_routes.py` doesn't define it. When Phase 6 builds the full dashboard, the `create_position_app()` factory pattern works well and can be extended cleanly.

  2. **Notification delivery is structurally stubbed but not wired**: `ShutdownManager`, `KillSwitchMonitor`, `StrategyDispatcher` all accept `notifier: object | None = None`. The interface is completely untyped (`object`) — there's no protocol or ABC defining what a notifier must implement. When Phase 6.1 builds the Telegram notifier, every consumer will need updating to call the actual methods. A `NotifierProtocol` in `src/core/types.py` would allow the execution layer to call notification methods now (with no-op when `None`) and have them automatically work when the real notifier is wired.

  3. **LiveContext has `notifier: object | None = None`**: Same typing issue — the notifier slot is typed as `object`, providing no IDE or type-checker guidance on what methods will be available.

- **Rules that would be broken**: Adding a `NotifierProtocol` to `src/core/types.py` is additive — no rule broken.
- **Safety-critical**: YES — notification delivery for critical events (kill switch, strategy disabled) is safety-relevant. A well-typed protocol ensures the notifier interface is correct before production.

---

### 7. Track A/B Friction Areas — Recurring Themes

- **Observations**: Across Track A (41 findings) and Track B (40+ findings), three systemic patterns dominate:

  1. **`architecture.md` §3 file table drift** (Track A: A-007, A-018, A-023, A-027, A-029, A-041): Every single package had files added that weren't reflected in the architecture table. This happened repeatedly despite the steering rule review (R-02) fixing it once. The root cause: the file table is a manual synchronization point with no tooling enforcement. Files are added during feature implementation; the architecture table is updated separately (or forgotten).

  2. **Missing `__all__`** (Track A: 9+ findings across multiple passes): Every newly-created module risks omitting `__all__`. This is a recurring mechanical issue that could be caught by a pre-commit hook or ruff custom rule.

  3. **Strategy name pattern duplication** (Track B: B-016): 7+ modules define their own copy of the strategy name regex. The canonical `NAME_PATTERN` in `src/core/const.py` exists but isn't consistently used. This was flagged but not fully resolved — some modules still define private copies.

- **Rules that would be broken**: None — these are enforcement gaps in existing rules, not rule problems.
- **Safety-critical**: NO — mechanical hygiene issues.

---

### 8. Data Pipeline

- **Observations**: The historical download, normalization, and Parquet storage pipeline is mature and well-tested. The C-14 synthetic column is implemented. The live data pipeline (`feed_manager.py`, `bar_accumulator.py`, `aggregator.py`, `gap_fill.py`) is clean and follows steering rules closely.

- **Working well**:
  - `ParquetStore._validate_schema()` correctly handles the optional `synthetic` column.
  - `DataNormalizer._insert_placeholders()` sets `synthetic=True` on generated bars.
  - `BarAccumulator` uses wall-clock timers for bar closure — not reliant on tick arrival.
  - `TimeframeAggregator` verifies cross-timeframe alignment with `math.isclose(rel_tol=1e-10)`.
  - `GapFillCoordinator` uses 11s pacing for IBKR compliance.
  - User-sourced data import (`ingest.py`) with `IngestConfig` strict Pydantic validation is well-structured.

- **Improvement opportunities**:

  1. **`FeedManager` at 957 lines is manageable, but its responsibilities are broad**: Subscription lifecycle, tick routing, staleness detection, bar delivery, last-price caching, contiguity checking, RTH parsing, reconnection gap-fill orchestration, and contract details resolution. It's a coordinator, so breadth is expected, but the contract details resolution (caching trading hours from `reqContractDetails`) feels separable.

  2. **`MetadataIndex` reconciliation is a separate module (`src/data/historical/reconciliation.py`)**: This was added to detect and purge orphaned metadata entries. It's clean and correctly isolated but not listed in `architecture.md` §3 file table (caught by Track A).

  3. **`data_pipeline.md` §16 (reqHistoricalData reference) doesn't mention `formatDate=2` producing Unix epoch strings for intraday but YYYYMMDD strings for daily bars**: The research client's `_bar_to_dict()` handles both formats, but the steering file's reference section doesn't warn about this format divergence. A developer consulting only the steering file might assume uniform format.

- **Rules that would be broken**: None.
- **Safety-critical**: Observation 3 — NO (documentation accuracy).

---

### 9. Backtest Pipeline Complexity

- **Observations**: The backtest package has grown to 21 files, 21,321 lines — the second-largest package after execution. `pipeline.py` (2,373 lines) chains sweep → stress test → Zipline → evaluate → persist. Phase 9B added `monte_carlo.py`, `walk_forward.py`, `portfolio_simulator.py`, `trade_analysis.py` — four substantial modules (1,500-2,000 lines each). The `__init__.py` re-exports 80+ names.

- **Working well**:
  - The pipeline's `run_full()` orchestration is well-structured with clear error handling and retry logic.
  - Each Phase 9B module is self-contained — no cross-dependencies between monte carlo, walk-forward, and trade analysis.
  - `_numpy_fallback.py` provides a clean NumPy-only simulation path when Zipline is unavailable.
  - The `TRADE_RECORD_DTYPE` shared NumPy structured array type ensures consistent trade data format across modules.

- **Improvement opportunities**:

  1. **`src/backtest/__init__.py` exports 80+ names**: This is the largest `__all__` in the codebase. When consumers do `from src.backtest import X`, they face a massive namespace. The package has natural subgroups: (a) screening/sweep (`vectorbt_screener`, `parameter_sweep`), (b) simulation engines (`zipline_portfolio_engine`, `zipline_bundle_ingest`, `portfolio_simulator`, `_numpy_fallback`), (c) analysis tools (`metrics`, `evaluation`, `reporting`, `sensitivity`, `stress_test`, `correlation`, `monte_carlo`, `walk_forward`, `trade_analysis`), (d) pipeline orchestration (`pipeline`, `adhoc_builder`), (e) universe (`universe_adapter`), (f) shared types (`sizing_rules`, `_types`). Subpackages could reduce the flat namespace explosion.

  2. **`portfolio_simulator.py` (1,922 lines) contains both `SimulationConfig` (a 200+ line Pydantic model with nested models) and `PortfolioSimulator` (the engine)**: The config model is complex enough to warrant its own module, similar to how `parameter_sweep.py` separates `SweepConfig` from the sweep engine.

  3. **Multiple strategy name validation patterns still exist**: `monte_carlo.py:49`, `trade_analysis.py:68`, `stress_test.py:44`, `walk_forward.py:58` each import `NAME_PATTERN` from `src/core/const` but some still define `_SYMBOL_PATTERN` locally. The symbol validation pattern (`^[A-Z0-9._]+$`) is duplicated across 5+ modules without a canonical definition in `src/core/const.py`.

- **Rules that would be broken**: Subpackages would modify `architecture.md` §3 file table.
- **Safety-critical**: NO — research path only.

---

### 10. Strategy Interfaces

- **Observations**: `BaseStrategy` (C-04 updated to return `SignalDict | SignalOutput`) and `BaseUniverseStrategy` serve both research and live paths correctly. The validation gate (`validation_gate.py`) handles both strategy types with AST security scanning, method signature validation, and determinism verification.

- **Working well**:
  - `SignalDict` TypedDict (B-009) gives static type checking without requiring Pydantic construction in `generate_signals()`.
  - `PortfolioTarget` is a frozen dataclass with `positions: dict[str, float]` — clean interface.
  - `BracketPolicy` enum cleanly separates bracket requirements for single-symbol vs universe strategies.
  - The validation gate's `_ASTSecurityVisitor` covers all banned imports, calls, and attributes from `tech_constraints.md` §3.

- **Improvement opportunities**:

  1. **`generate_signals()` return type annotation is `SignalDict | SignalOutput` but `on_fill()` return is `None`**: The `on_fill()` method is specified as "informational only, no I/O" but there's no enforcement mechanism. Unlike `generate_signals()` which is validated via `SignalOutput`, `on_fill()` can silently perform I/O or mutate state without detection. The validation gate doesn't inspect `on_fill()` for I/O calls.

  2. **Two strategy implementations exist in `src/strategy/implementations/`**: `example_sma_crossover.py` and `example_universe_factor.py`. These are useful as reference implementations but they're extremely minimal (155 lines total). A more realistic example strategy that exercises the full signal contract (dynamic SL/TP, confidence scoring, multiple indicators) would better serve as a development reference.

- **Rules that would be broken**: None.
- **Safety-critical**: Observation 1 — MEDIUM (`on_fill()` I/O could affect live execution if a strategy performs unexpected actions).

---

### 11. Test Patterns

- **Observations**: The test suite is extensive (8,220+ tests, ~140K lines). The execution tests alone have 70 files and 46K lines. Hypothesis property testing is used extensively in core, strategy, gateway, and execution packages.

- **Working well**:
  - Property tests for kill switch (`test_kill_switch_properties.py`, 892 lines) and dry run (`test_dry_run_properties.py`, 867 lines) are thorough.
  - Test file naming mirrors source structure cleanly (`tests/unit/execution/test_state.py` → `src/execution/state.py`).
  - `conftest.py` provides shared fixtures without excessive global state.

- **Improvement opportunities**:

  1. **Heavy mocking in execution tests**: The execution test files heavily mock `IBKRGateway`, `StatePersistence`, `VirtualLedger`, and other dependencies. This is expected for unit tests, but some tests mock so deeply that they test the mock setup rather than production behavior. For example, `test_dispatcher.py` (3,058 lines) mocks `asyncio.TaskGroup.create_task()`, which produces warnings about unawaited coroutines that are suppressed via `filterwarnings` in `pyproject.toml`. This suggests the tests are fighting asyncio's concurrency model rather than working with it. Integration tests that spin up real (but isolated) asyncio tasks would provide higher confidence.

  2. **`filterwarnings` in `pyproject.toml` suppresses 9 RuntimeWarning patterns**: These include unawaited coroutines from mocked `disconnect`, `_run_gateway`, `_staleness_check_loop`, `_staleness_recovery_timeout`, and `_dispatch_mode_a_loop`. Each suppression is documented with a rationale, but the sheer number suggests that the test mocking approach generates many false-alarm warnings. A refactored mock strategy that properly closes or cancels coroutines would eliminate these suppressions.

  3. **`tests/validation/` directory does not exist**: `architecture.md` §10 mandates `tests/validation/` with `tier1_smoke.py` through `tier4_performance.py`. This was noted by Track A but remains unbuilt. The validation gate (`src/strategy/validation_gate.py`) performs the validation logic, but there are no dedicated tier-structured validation test files.

  4. **Hypothesis `example_id` workaround**: Track B (B-007) fixed a Hypothesis flake by adding `example_id` to prevent metadata accumulation. This is a workaround for Hypothesis's internal example database behavior. The root issue — shared mutable state in fixture-level mocks across Hypothesis examples — may surface again in other property tests.

- **Rules that would be broken**: None.
- **Safety-critical**: NO — test quality issues don't directly affect production.

---

### 12. Error Handling

- **Observations**: The `ErrorPolicy` system (C-12) is built and working. `IBKR_ERROR_POLICIES` maps 16 error codes to structured `ErrorPolicy` frozen dataclasses with severity, max_retries, backoff_seconds, action, and alert_level. `IBKR_ERROR_CLASSIFICATION` is derived from it for backward compatibility.

- **Working well**:
  - Gateway `error()` callback classifies every error via `IBKR_ERROR_POLICIES` before taking action.
  - Fatal errors trigger reconnection; transient errors trigger backoff+retry; informational errors are logged.
  - Execution layer rejections (codes 110, 201, 202, etc.) are correctly classified.
  - Scoped `except Exception` in gateway callbacks is well-documented and justified.

- **Improvement opportunities**:

  1. **`ErrorPolicy.action` field is a string (`"log"`, `"raise"`, `"retry"`, etc.) — not a callable or enum**: The consuming code still needs to interpret these strings with `if/elif` chains. An `ErrorAction` enum would provide exhaustiveness checking and prevent typos. This was partially noted in C-12's design but not implemented.

  2. **No structured error handling for SQLite failures in `StatePersistence`**: `state.py` catches `sqlite3.Error` in many places but the handling is inconsistent — some methods log and re-raise, others log and swallow, others convert to `StateError`. A consistent pattern (e.g., always convert `sqlite3.Error` to `StateError` with the original as `__cause__`) would improve debuggability.

  3. **`theoretical_monitor.py` catches all `sqlite3` errors silently**: The docstring says "Non-blocking: all sqlite3 errors are caught and logged at WARNING, never propagated." This is correct for a monitoring tool, but the monitor opens its own SQLite connection independently of `StatePersistence` — so there are two independent connection management patterns for the same database file.

- **Rules that would be broken**: Making `ErrorPolicy.action` an enum is additive — no rule broken.
- **Safety-critical**: Observation 2 — MEDIUM (inconsistent SQLite error handling could mask state corruption).

---

### 13. State Management and Persistence

- **Observations**: `StatePersistence` manages 6 tables in `live_state.sqlite` and 1 table in `audit.sqlite`. WAL journal mode + `synchronous=NORMAL` (SR-06) is correctly configured. State snapshots with SHA-256 integrity are implemented in `ShutdownManager`.

- **Working well**:
  - `VALID_TRANSITIONS` dict enforces the strategy lifecycle state machine.
  - Session phase tracking (`booting → reconciling → gap_filling → operational → shutting_down`) with a "crashed" escape hatch.
  - Backup rotation with `_rotate_backups()` in `state.py` for SR-07 compliance.
  - Write-ahead guarantee for order audit (`INSERT → COMMIT → placeOrder`).

- **Improvement opportunities**:

  1. **Schema evolution is implicit**: Tables are created with `CREATE TABLE IF NOT EXISTS`. New columns added by later features (e.g., `rebalance_cycles` added by theoretical monitor, `sec_type` field considerations) require manual `ALTER TABLE` statements wrapped in version-detection logic. There's no schema migration framework. As the project adds more features, this becomes increasingly fragile. A simple version table + sequential migration functions would prevent "column already exists" errors.

  2. **Two independent SQLite connections to `live_state.sqlite`**: `StatePersistence` owns the primary connection, and `TheoreticalPerformanceMonitor` opens its own independent connection. Both use WAL mode, which supports concurrent readers, but having two writers to the same database can cause `SQLITE_BUSY` under write contention. The monitor defensively catches all errors, but the dual-connection pattern is an architectural smell.

  3. **`session_state` table tracks session metadata but there's no session ID concept**: Each `live.py` run creates rows but there's no unique session identifier linking a complete boot → operational → shutdown cycle. When debugging incidents, correlating events across tables requires timestamp-based joins rather than a shared session ID.

- **Rules that would be broken**: Adding a migration framework would add a new pattern not covered by current steering rules, but wouldn't break any.
- **Safety-critical**: Observation 1 — MEDIUM (schema evolution risk). Observation 2 — LOW (WAL mode mitigates).

---

### 14. Spec Coherence

- **Observations**: 42 spec directories exist. Phases 4-5 specs (13 specs) are comprehensive, with detailed design documents, task breakdowns, and requirement traces. Phase 8 specs (3 specs) and Phase 9A/9B specs (6 specs) follow the same quality pattern established by Feature 3.8.

- **Improvement opportunities**:

  1. **Steering file `spec_phase_issues.md` has grown to 1,004 lines with 27 entries**: Entries #21-#24 are marked "Superseded" (per R-01/R-10), entries #25-#27 remain active. The file serves dual purposes: (a) deferred architectural decisions, and (b) pre-spec planning notes. With most early entries now superseded, the file is mostly historical. A split into "active deferred decisions" (short, focused) and "historical planning archive" would improve navigability.

  2. **`spec_generation_framework.md` at 513 lines references procedures for spec creation, but several references are still based on Phase 1-3 context**: The checklists were corrected by R-04 (phantom file names), but the overall framework hasn't been updated to reflect lessons learned from building Phases 4-9. For example, the spec creation process for Phase 4 features proved that the "2-3 spec sessions per feature" estimate in the framework was too low for complex features (gateway spec took 6+ sessions due to threading complexity).

- **Rules that would be broken**: None — documentation improvements.
- **Safety-critical**: NO.

---

### 15. Dependency and Tooling

- **Observations**: Dependencies are pinned in `pyproject.toml`. Ruff is extensively configured with 20+ lint rule categories. Import-linter has 8 contracts. The ibapi vendoring approach (pythonclient directory, excluded from ruff via `extend-exclude`) is working.

- **Working well**:
  - `ruff check .` produces 0 violations across 346 files.
  - `ruff format --check .` passes cleanly.
  - Import-linter contracts match the `architecture.md` §4 dependency DAG.
  - `pywin32` conditional dependency is correctly configured (`pywin32; sys_platform == "win32"`).
  - `pythonclient/` is correctly excluded from linting and formatting.

- **Improvement opportunities**:

  1. **`pandas` is in `dev` dependencies but used by production code**: `src/data/`, `src/backtest/`, `src/cli/`, and `src/strategy/` all import pandas at runtime. It should be in `dependencies`, not `[project.optional-dependencies] dev`. Currently, installing the project without `dev` extras would fail at runtime when any data or backtest module is imported. The `research` optional dependency group lists `pandas>=2.0.0` but the `dev` group pins `pandas==2.3.3`. This means `pip install ibkr-strategy-factory[research]` gets a potentially different pandas version than `pip install ibkr-strategy-factory[dev]`.

  2. **`httpx` is in `dev` dependencies but will be needed for Phase 6 Telegram notifications**: `product_requirements.md` §7 lists `httpx` as a required dependency for "Async HTTP (Telegram)". It's currently in `dev` — moving it to the main `dependencies` or a `notifications` optional group would be more accurate.

  3. **No `ruff check .` rule for missing `__all__`**: The `__all__` requirement (`architecture.md` §9) is manually enforced. A custom ruff rule or pre-commit hook that verifies every `src/**/*.py` module has `__all__` would prevent the recurring finding pattern.

  4. **Import-linter `data.live` contract has `ignore_imports` entries for TYPE_CHECKING chains**: The `src.data.live → src.core.context` import is TYPE_CHECKING-only and correctly suppressed, but this exception pattern could grow. A comment in the contract explaining the rationale helps future auditors.

  5. **`src/live/gateway.py` still in per-file-ignores**: The ruff config has `"src/live/gateway.py" = ["TID252"]` — referencing the old pre-C-01 path that no longer exists. This is dead config.

- **Rules that would be broken**: Moving `pandas` to main dependencies follows `tech_constraints.md` §4 (pin exact versions for ALL production dependencies).
- **Safety-critical**: Observation 1 — MEDIUM (production code depending on a dev-only dependency means deployment could fail).

---

## Areas Not Deeply Explored

1. **Individual Phase 4-9 spec design documents**: I listed the specs but didn't read each spec's design.md in full. The spec-to-code alignment was verified at a high level (requirement IDs, module responsibilities), not line-by-line.

2. **Zipline bundle ingest internals** (`zipline_bundle_ingest.py`): Complex and Zipline-version-specific. Didn't trace the full bundle compilation pipeline.

3. **`walk_forward.py` window partitioning logic**: Read the interface and structure but didn't verify the IS/OOS window sliding math in detail.

4. **Integration tests**: Read the structure (138 tests, 113 TWS-connection skips) but didn't examine individual integration test patterns for anti-patterns.

5. **`live.py` full boot sequence**: Read the entry point structure and argument parsing, but the full `_run_gateway()` coroutine orchestration wasn't traced step-by-step.

6. **Stress test scenarios config interaction**: Didn't verify that the config schema for `stress_test.scenarios` (list of `{name, start, end, fail_action}`) is correctly consumed by the stress test runner.

---

## Summary of Key Findings

Ranked by estimated impact (highest first):

1. **`src/execution/` package is 16 files / 17,900 lines with 5 modules exceeding 1,400 lines** — a strong candidate for subpackage decomposition into natural cohesion groups (order lifecycle, state management, strategy orchestration, position management, universe). This is the highest-complexity area of the codebase and would benefit from tighter module boundaries.

2. **`pandas` listed as dev dependency but used by production code** — deployment without dev extras would crash at runtime. Should be in main `dependencies`.

3. **Triple-duplicated event schema definitions** (gateway DEBUG models, execution trust-boundary models, reconciliation trust-boundary models) — maintenance risk and potential for schema drift between the three definitions.

4. **Risk Gate 6 (concentration) silently returns zero notional when `SymbolPriceProvider` returns `None`** — a strategy could accumulate concentrated positions before tick data arrives.

5. **`src/cli/research/commands.py` at 4,010 lines** — the C-02 refactor moved the monolith from `research.py` to `commands.py` without decomposition.

6. **No schema migration framework for SQLite state tables** — tables use `CREATE TABLE IF NOT EXISTS` with no version tracking. New columns in future features require manual `ALTER TABLE` logic.

7. **Config schema drift**: `product_requirements.md` §2 is missing ~30% of actual config sections (`monitoring`, `ranking`, `portfolio_risk`, universe-related execution fields).

8. **`_PRICE_CAP_PCT` hardcoded at 0.5%** in risk gate — should be configurable per `config.yaml`.

9. **Notifier interface is `object | None`** everywhere — no protocol defining what a notifier must implement, making Phase 6.1 integration fragile.

10. **`research.py` backward-compat re-exports of 30 private names** — tests should import from `src/cli/` directly.

11. **`tests/validation/` directory doesn't exist** per `architecture.md` §10 mandate.

12. **Dead ruff config entry** for `src/live/gateway.py` (pre-C-01 path).

13. **No canonical `SYMBOL_PATTERN` in `src/core/const.py`** — duplicated across 5+ modules.

14. **`spec_phase_issues.md` at 1,004 lines** — mostly historical superseded entries; would benefit from active/archive split.

15. **Two independent SQLite connections to `live_state.sqlite`** (`StatePersistence` + `TheoreticalPerformanceMonitor`) — potential write contention.
