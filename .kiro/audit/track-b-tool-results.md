# Track B Enhancement Audit — Tool Results & Context

**Date**: 2026-09-05
**Scope**: Full repository re-audit (Phases 1–5, 8, 9A, 9B). Prior B-001–B-013 covered Phases 1–3 only.

---

## 1. Existing Track B Findings State

Confirmed: **B-013 is the highest ID**. All 13 findings (B-001–B-013) are **Done**. New findings in subsequent scan steps will start from **B-014**.

| ID Range | Status | Notes |
|----------|--------|-------|
| B-001–B-003 | Done | Forward-compat + clarity fixes |
| B-004–B-005, B-008 | Done | Coverage gaps partially closed |
| B-006–B-007 | Done | ERA001 investigation + Hypothesis fix |
| B-009–B-011 | Done | SignalDict, NAME_PATTERN, PipelineSource |
| B-012–B-013 | Done | Spec quality — both verified as already correct |

---

## 2. Track A Summary (A-001–A-041, all Done)

Key fixes already applied — scan steps must NOT re-flag these:

- **A-001**: import-linter installed + 8 contracts configured
- **A-002**: `importlib.import_module` added to ruff banned-api
- **A-003**: ruff format applied to 13 files
- **A-008–A-010**: `__all__` added to ~12 backtest modules
- **A-013**: `context.py` TYPE_CHECKING DAG violation fixed (gateway types replaced with protocols/object)
- **A-014**: `strict=True` added to BarRecord + 4 contract models
- **A-015–A-017, A-019, A-025–A-026, A-030, A-036–A-037**: `__all__` additions across 12 modules
- **A-018, A-023, A-027, A-029, A-041**: architecture.md file table updates for core, data, execution, backtest, cli
- **A-020**: gap_fill.py pacing log added
- **A-021**: `_parse_bar_timestamp` silent fallback replaced with ValueError
- **A-022**: Regex validation added to `fetch_historical_data()`
- **A-024**: All scattered `Decimal(str())` conversions replaced with `to_execution_decimal()`
- **A-028**: Latent raw MKT order path fixed
- **A-031**: `data_pipeline.md` §12 updated for SAME_CLOSE fill model
- **A-032**: Domain tag table expanded for backtest modules
- **A-033**: CLI isolation boundary enforced
- **A-034**: print() prohibition scoped for CLI
- **A-035**: `diagnose_streaming.py` moved to `tools/`
- **A-038**: Private attribute access pattern fixed
- **A-039**: 5 missing SystemConfig sections added to product_requirements.md
- **A-040**: Root files/dirs cleaned up
- **A-041**: `src/cli/` file table and isolation rules added to architecture.md

---

## 3. Track C Summary (C-01–C-15, 12 executed)

Key rule changes/additions scan steps need awareness of:

- **C-01**: `src/live/` split into `src/gateway/` + `src/execution/` in architecture.md
- **C-05**: 6 config fields converted from `str` + validator to `Literal` types
- **C-06**: `src/core/bar.py` created (BarRecord Pydantic model) — **not yet consumed by any src/ code**
- **C-09**: `tech_constraints.md` §2 `call_soon_threadsafe` scoped exception for kill switch
- **C-10**: `src/core/contracts.py` created (contract models) — consumed by execution + universe_scheduler
- **C-11**: Timeframe-proportional computation budgets added to contracts.md §11
- **C-12**: `ErrorPolicy` + `IBKR_ERROR_POLICIES` added to errors.py
- **C-13**: `AllOf` AND combinator for parameter sweep rules
- **C-14**: `synthetic` column stored in Parquet + normalizer sets it

---

## 4. Repository File Tree

### Per-Package File Counts (excluding `__pycache__/`, `.pyc`)

| Package | .py Files | Notes |
|---------|-----------|-------|
| `src/` (root) | 1 | `__init__.py` |
| `src/backtest/` | 21 | 18 modules + `__init__.py` + 2 internal (`_numpy_fallback`, `_types`) |
| `src/cli/` | 2 | `__init__.py`, `shared.py` |
| `src/cli/research/` | 2 | `__init__.py`, `commands.py` |
| `src/core/` | 12 | 11 modules + `__init__.py` |
| `src/dashboard/` | 2 | `__init__.py`, `position_routes.py` |
| `src/data/` | 2 | `__init__.py`, `research_client.py` |
| `src/data/historical/` | 12 | 11 modules + `__init__.py` |
| `src/data/live/` | 5 | 4 modules + `__init__.py` |
| `src/execution/` | 16 | 14 modules + `__init__.py` + 1 internal (`_position_utils`) |
| `src/gateway/` | 4 | 3 modules + `__init__.py` |
| `src/indicators/` | 4 | 3 modules + `__init__.py` |
| `src/strategy/` | 5 | 4 modules + `__init__.py` |
| `src/strategy/implementations/` | 2 | `rsi_mean_reversion.py`, `sma_crossover.py` |
| **Total** | **90** | |

### Complete File Listing

```
src/__init__.py

src/backtest/__init__.py
src/backtest/_numpy_fallback.py
src/backtest/_types.py
src/backtest/adhoc_builder.py
src/backtest/correlation.py
src/backtest/evaluation.py
src/backtest/metrics.py
src/backtest/monte_carlo.py
src/backtest/parameter_sweep.py
src/backtest/pipeline.py
src/backtest/portfolio_simulator.py
src/backtest/reporting.py
src/backtest/sensitivity.py
src/backtest/sizing_rules.py
src/backtest/stress_test.py
src/backtest/trade_analysis.py
src/backtest/universe_adapter.py
src/backtest/vectorbt_screener.py
src/backtest/walk_forward.py
src/backtest/zipline_bundle_ingest.py
src/backtest/zipline_portfolio_engine.py

src/cli/__init__.py
src/cli/shared.py
src/cli/research/__init__.py
src/cli/research/commands.py

src/core/__init__.py
src/core/bar.py
src/core/config.py
src/core/const.py
src/core/context.py
src/core/contracts.py
src/core/errors.py
src/core/logging.py
src/core/precision.py
src/core/ranking.py
src/core/request_ids.py
src/core/types.py

src/dashboard/__init__.py
src/dashboard/position_routes.py

src/data/__init__.py
src/data/research_client.py
src/data/historical/__init__.py
src/data/historical/download_service.py
src/data/historical/downloader.py
src/data/historical/ingest.py
src/data/historical/market_hours.py
src/data/historical/metadata.py
src/data/historical/models.py
src/data/historical/normalizer.py
src/data/historical/parquet_store.py
src/data/historical/progress.py
src/data/historical/reconciliation.py
src/data/historical/resolver.py
src/data/live/__init__.py
src/data/live/aggregator.py
src/data/live/bar_accumulator.py
src/data/live/feed_manager.py
src/data/live/gap_fill.py

src/execution/__init__.py
src/execution/_position_utils.py
src/execution/capital.py
src/execution/dispatcher.py
src/execution/drift.py
src/execution/execution.py
src/execution/portfolio_risk.py
src/execution/position_commands.py
src/execution/position_monitor.py
src/execution/ranking.py
src/execution/reconciliation.py
src/execution/risk.py
src/execution/shutdown.py
src/execution/state.py
src/execution/theoretical_monitor.py
src/execution/universe_scheduler.py

src/gateway/__init__.py
src/gateway/gateway.py
src/gateway/order_ids.py
src/gateway/rate_limiter.py

src/indicators/__init__.py
src/indicators/adapter.py
src/indicators/core.py
src/indicators/custom.py

src/strategy/__init__.py
src/strategy/base.py
src/strategy/base_universe.py
src/strategy/models.py
src/strategy/validation_gate.py
src/strategy/implementations/rsi_mean_reversion.py
src/strategy/implementations/sma_crossover.py
```

---

## 5. Coverage Results

### Test Suite Totals

| Batch | Passed | Failed | Skipped | Duration |
|-------|--------|--------|---------|----------|
| `tests/unit/core/` | 744 | 0 | 0 | 21s |
| `tests/unit/strategy/` | 584 | 0 | 0 | 21s |
| `tests/unit/indicators/` | 516 | 0 | 0 | 29s |
| `tests/unit/data/` | 1,274 | 0 | 0 | 151s |
| `tests/unit/backtest/` | 2,274 | 0 | 5 | 168s |
| `tests/unit/gateway/` | 455 | 0 | 0 | 172s |
| `tests/unit/execution/` | 2,157 | 0 | 0 | 502s |
| `tests/unit/cli/` | 61 | 0 | 0 | 5s |
| `tests/unit/dashboard/` | 17 | 0 | 0 | 1s |
| `tests/integration/` | 138 | 0 | 113 | 134s |
| **Total** | **8,220** | **0** | **118** | **~1,204s** |

**All tests pass.** 113 integration skips are TWS-offline, 5 backtest skips are Zipline-conditional.

### Per-Module Coverage — Critical Path (100% Required)

**Threshold**: `src/core/`, `src/data/`, `src/gateway/`, `src/execution/` per `tech_constraints.md` §5.

#### src/core/ — 84% total (from core tests only)

| Module | Stmts | Miss | Cover | Status |
|--------|-------|------|-------|--------|
| `__init__.py` | 9 | 0 | 100% | ✅ |
| `bar.py` | 11 | 11 | **0%** | ❌ Not imported by any src/ code |
| `config.py` | 561 | 30 | 95% | ⚠️ Missing: validator edge cases |
| `const.py` | 27 | 0 | 100% | ✅ |
| `context.py` | 22 | 0 | 100% | ✅ |
| `contracts.py` | 84 | 84 | **0%** | ❌ No core-specific tests (covered via execution tests) |
| `errors.py` | 142 | 42 | **70%** | ❌ Missing: exception __init__ methods, error policy branches |
| `logging.py` | 68 | 4 | 94% | ⚠️ |
| `precision.py` | 31 | 1 | 97% | ⚠️ |
| `ranking.py` | 78 | 1 | 99% | ✅ |
| `request_ids.py` | 15 | 0 | 100% | ✅ |
| `types.py` | 14 | 0 | 100% | ✅ |

Key gaps: `bar.py` (0%, unused), `contracts.py` (0% from core tests, 62% from integration), `errors.py` (70%).

#### src/data/ — 95% total

| Module | Stmts | Miss | Cover | Status |
|--------|-------|------|-------|--------|
| `__init__.py` | 7 | 0 | 100% | ✅ |
| `research_client.py` | 268 | 15 | 94% | ⚠️ |
| `historical/__init__.py` | 23 | 2 | 91% | ⚠️ |
| `historical/download_service.py` | 143 | 4 | 97% | ✅ |
| `historical/downloader.py` | 291 | 10 | 97% | ✅ |
| `historical/ingest.py` | 541 | 22 | 96% | ✅ |
| `historical/market_hours.py` | 101 | 6 | 94% | ⚠️ |
| `historical/metadata.py` | 233 | 13 | 94% | ⚠️ |
| `historical/models.py` | 121 | 4 | 97% | ✅ |
| `historical/normalizer.py` | 249 | 12 | 95% | ✅ |
| `historical/parquet_store.py` | 136 | 2 | 99% | ✅ |
| `historical/progress.py` | 20 | 0 | 100% | ✅ |
| `historical/reconciliation.py` | 31 | 31 | **0%** | ❌ Only used via CLI lazy import |
| `historical/resolver.py` | 121 | 6 | 95% | ✅ |
| `live/__init__.py` | 5 | 0 | 100% | ✅ |
| `live/aggregator.py` | 126 | 7 | 94% | ⚠️ |
| `live/bar_accumulator.py` | 146 | 4 | 97% | ✅ |
| `live/feed_manager.py` | 458 | 4 | 99% | ✅ |
| `live/gap_fill.py` | 171 | 9 | 95% | ✅ |

Key gaps: `reconciliation.py` (0%), `research_client.py` (94%), `metadata.py` (94%).

#### src/gateway/ — 84% total

| Module | Stmts | Miss | Cover | Status |
|--------|-------|------|-------|--------|
| `__init__.py` | 4 | 0 | 100% | ✅ |
| `gateway.py` | 697 | 141 | **80%** | ❌ Below 100% threshold |
| `order_ids.py` | 100 | 0 | 100% | ✅ |
| `rate_limiter.py` | 78 | 0 | 100% | ✅ |

Key gap: `gateway.py` at 80% — missing lines in EWrapper callback stubs, reconnection edge cases, debug-mode validation.

#### src/execution/ — ~90% total

| Module | Stmts | Miss | Cover | Status |
|--------|-------|------|-------|--------|
| `__init__.py` | 16 | 0 | 100% | ✅ |
| `_position_utils.py` | 41 | 0 | 100% | ✅ |
| `capital.py` | 100 | 0 | 100% | ✅ |
| `dispatcher.py` | 754 | 70 | 91% | ⚠️ |
| `drift.py` | 620 | 81 | 87% | ⚠️ |
| `execution.py` | 785 | 64 | 92% | ⚠️ |
| `portfolio_risk.py` | 326 | 0 | 100% | ✅ |
| `position_commands.py` | 130 | 7 | 95% | ⚠️ |
| `position_monitor.py` | 400 | 40 | 90% | ⚠️ |
| `ranking.py` | 416 | 2 | 99% | ✅ |
| `reconciliation.py` | 620 | 5 | 99% | ✅ |
| `risk.py` | 488 | 32 | 93% | ⚠️ |
| `shutdown.py` | 451 | 151 | **67%** | ❌ Significant gaps in shutdown sequences |
| `state.py` | 743 | 38 | 95% | ⚠️ |
| `theoretical_monitor.py` | 166 | 0 | 100% | ✅ |
| `universe_scheduler.py` | 1076 | 257 | **76%** | ❌ Below 80%, well below 100% |

Key gaps: `shutdown.py` (67%), `universe_scheduler.py` (76%), `drift.py` (87%).

### Per-Module Coverage — Standard Path (80% Required)

#### src/backtest/ — 89% total

| Module | Stmts | Miss | Cover | Status |
|--------|-------|------|-------|--------|
| `__init__.py` | 19 | 0 | 100% | ✅ |
| `_numpy_fallback.py` | 112 | 0 | 100% | ✅ |
| `_types.py` | 12 | 12 | 0% | N/A (type-only module) |
| `adhoc_builder.py` | 520 | 55 | 89% | ✅ |
| `correlation.py` | 652 | 119 | 82% | ✅ |
| `evaluation.py` | 383 | 31 | 92% | ✅ |
| `metrics.py` | 346 | 56 | 84% | ✅ |
| `monte_carlo.py` | 707 | 84 | 88% | ✅ |
| `parameter_sweep.py` | 256 | 7 | 97% | ✅ |
| `pipeline.py` | 880 | 176 | 80% | ✅ (exactly at threshold) |
| `portfolio_simulator.py` | 876 | 85 | 90% | ✅ |
| `reporting.py` | 523 | 58 | 89% | ✅ |
| `sensitivity.py` | 480 | 90 | 81% | ✅ |
| `sizing_rules.py` | 45 | 0 | 100% | ✅ |
| `stress_test.py` | 354 | 34 | 90% | ✅ |
| `trade_analysis.py` | 538 | 42 | 92% | ✅ |
| `universe_adapter.py` | 343 | 62 | 82% | ✅ |
| `vectorbt_screener.py` | 532 | 153 | **71%** | ❌ Below 80% threshold |
| `walk_forward.py` | 636 | 44 | 93% | ✅ |
| `zipline_bundle_ingest.py` | 330 | 10 | 97% | ✅ |
| `zipline_portfolio_engine.py` | 569 | 90 | 84% | ✅ |

Key gap: `vectorbt_screener.py` at 71% — below the 80% standard-path threshold.

#### src/strategy/ + src/indicators/

| Module | Stmts | Miss | Cover | Status |
|--------|-------|------|-------|--------|
| `strategy/base.py` | 31 | 0 | 100% | ✅ |
| `strategy/base_universe.py` | 121 | 5 | 96% | ✅ |
| `strategy/models.py` | 55 | 2 | 96% | ✅ |
| `strategy/validation_gate.py` | 447 | 93 | **79%** | ❌ Below 80% threshold |
| `indicators/adapter.py` | 17 | 0 | 100% | ✅ |
| `indicators/core.py` | 295 | 6 | 98% | ✅ |
| `indicators/custom.py` | 28 | 0 | 100% | ✅ |

Key gap: `validation_gate.py` at 79% — marginally below 80%.

#### src/cli/ + src/dashboard/

| Module | Stmts | Miss | Cover | Status |
|--------|-------|------|-------|--------|
| `cli/research/commands.py` | 2188 | 1495 | **32%** | ❌ Below 80% threshold |
| `cli/shared.py` | 125 | 88 | **30%** | ❌ Below 80% threshold |
| `dashboard/position_routes.py` | 54 | 3 | 94% | ✅ |

Key gap: CLI modules at 30-32% — well below the 80% standard-path threshold.

### Coverage Summary — Modules Below Threshold

| Module | Coverage | Required | Gap | Category |
|--------|----------|----------|-----|----------|
| `core/bar.py` | 0% | 100% | -100% | Critical (unused module) |
| `core/contracts.py` | 0% (core tests) | 100% | -100% | Critical (no dedicated tests) |
| `core/errors.py` | 70% | 100% | -30% | Critical |
| `data/historical/reconciliation.py` | 0% | 100% | -100% | Critical (CLI-only usage) |
| `gateway/gateway.py` | 80% | 100% | -20% | Critical |
| `execution/shutdown.py` | 67% | 100% | -33% | Critical |
| `execution/universe_scheduler.py` | 76% | 100% | -24% | Critical |
| `backtest/vectorbt_screener.py` | 71% | 80% | -9% | Standard |
| `strategy/validation_gate.py` | 79% | 80% | -1% | Standard |
| `cli/research/commands.py` | 32% | 80% | -48% | Standard |
| `cli/shared.py` | 30% | 80% | -50% | Standard |

---

## 6. Ruff Results

```
$ uv run ruff check .
All checks passed!
```

**0 violations.** Ruff check and format are clean.

---

## 7. Structural Observations

### 7a. Dead Code / Unused Module Candidates

| File | Evidence | Assessment |
|------|----------|------------|
| `src/core/bar.py` | 0 imports in all of src/, research.py, live.py. Created by Track C (C-06) as forward-compat for Phase 4. | **Unused** — exists as a placeholder. No consumer code references `BarRecord`. Track C noted this: "exists but is not yet consumed by `ResearchClient._bar_to_dict()`." |
| `src/backtest/_types.py` | Only imported under `TYPE_CHECKING` in `metrics.py`. | **Type-only** — 0% coverage is expected. Not dead code, just a static typing support module. |
| `src/data/historical/reconciliation.py` | Imported only via lazy `from` inside two CLI command functions. | **Not dead** — functional code used by `research.py reconcile-metadata` and `research.py detect-orphans` commands. 0% coverage from data tests because no dedicated unit tests exist. |

### 7b. Architecture.md File Table Drift (NOT caught by Track A)

**Strategy package** — `architecture.md` §3 `src/strategy/` file table:

| Issue | Detail |
|-------|--------|
| **Stale entry**: `registry.py` | Listed as "Strategy discovery, loading, validation dispatch" — **file does not exist**. This functionality is split across `validation_gate.py` (validation/loading) and CLI commands (discovery). |
| **Missing entry**: `base_universe.py` | Phase 8 deliverable (US-01). 121 lines implementing `BaseUniverseStrategy` ABC. Already consumed by `validation_gate.py`, `dispatcher.py`, `universe_scheduler.py`, `universe_adapter.py`. |

Note: Track A's file-table-drift batch (A-018, A-023, A-027, A-029, A-041) covered core, data, execution, backtest, and cli — but **missed strategy**. The strategy table was last correct for Phase 1.2 (before Phase 8 added `base_universe.py`).

**Backtest package** — `architecture.md` §3 `src/backtest/` file table:

| Issue | Detail |
|-------|--------|
| **Duplicate entry**: `__init__.py` | Listed twice in the table (copy-paste artifact from Track A's A-029 update). |

### 7c. Responsibility Drift / Modules Exceeding Documented Scope

| Module | Documented Scope | Actual Scope | Delta |
|--------|-----------------|--------------|-------|
| `src/cli/research/commands.py` | "All research CLI command handlers, display helpers, argument parser" | 4,681 lines, 50+ command handlers including finalize-cycle, stale-cycle-repair, Monte Carlo, walk-forward, portfolio-sim, trade-analysis, correlation, sensitivity, stress-test, sizing, ingest, reconcile-metadata, detect-orphans. | Scope description is accurate but the file is extremely large. Single-file for all CLI commands is a maintainability concern as it grows. Not a rule violation — architecture.md explicitly shows a single `commands.py` — but worth noting. |
| `src/execution/universe_scheduler.py` | "Universe strategy scheduling, rebalance wake, delta orders (US-*)" | 2,576 lines covering scheduling, delta computation, order submission, market data refresh, EOD data loading, contract resolution, position tracking, audit logging. | The module handles the full universe rebalance lifecycle end-to-end. This is by-design (all US-* requirements in one module) but the scope is wide. |
| `src/execution/dispatcher.py` | "Strategy dispatcher & computation budget enforcement (Phase 5.1)" | 2,124 lines covering bar dispatch, universe strategy dispatch, lifecycle management, strategy isolation, recovery, data delivery, event routing, and computation timing. | Documented scope is accurate but undersells the breadth. Dispatcher is the control center for all strategy execution. |

### 7d. Test Warnings

Two categories of test warnings observed:

1. **RuntimeWarning: divide by zero in `metrics.py`** — triggered by `test_limit_order_unfilled_capital_released` when equity curve is all-zero. The `metrics.py` functions handle the NaN result downstream, but the warning noise could mask real issues. 5 instances in backtest tests.

2. **RuntimeWarning: coroutine 'Event.wait' was never awaited** — triggered by `test_blocks_then_proceeds_when_event_set` in execution tests. Mock setup creates an unawaited coroutine. 1 instance.

### 7e. Integration Test Coverage

The integration test suite has 138 tests, of which 113 are skipped (TWS offline). Only 25 integration tests actually run. The running tests cover:
- Backtest pipeline integration
- Phase 4 high-priority integration (execution + gateway stubs)
- Execution integration (risk gate, order lifecycle)

The 113 skipped tests require a live TWS/IB Gateway connection and cover:
- Historical data download with real pacing
- Live market data subscription
- Order submission and fill processing
- Reconnection scenarios

---

## Summary for Scan Steps

**Test suite**: 8,220 passed, 0 failed, 118 skipped. Clean baseline.

**Ruff**: 0 violations. Format clean.

**Coverage highlights — critical path modules below 100%**:
- `shutdown.py` (67%), `universe_scheduler.py` (76%), `gateway.py` (80%), `drift.py` (87%), `execution.py` (92%), `risk.py` (93%) — all in the live order path
- `errors.py` (70%), `reconciliation.py` in data (0%), `bar.py` (0%, unused), `contracts.py` (0% from core tests)

**Coverage highlights — standard path modules below 80%**:
- `vectorbt_screener.py` (71%), `validation_gate.py` (79%), `cli/commands.py` (32%), `cli/shared.py` (30%)

**Structural issues for scan steps to investigate**:
1. Strategy file table in `architecture.md` has stale `registry.py` entry + missing `base_universe.py`
2. Backtest file table has duplicate `__init__.py` entry
3. `core/bar.py` exists but is consumed by nothing — forward-compat placeholder from Track C
4. `data/historical/reconciliation.py` at 0% coverage (functional, but only CLI-exercised)
5. `metrics.py` divide-by-zero warnings in tests (functional but noisy)
6. `cli/research/commands.py` at 4,681 lines — largest single file in the codebase
