# Step 0 — Baseline Data Collection

**Date**: 2026-09-04
**Auditor**: Kiro (automated)

---

## Prior Audit State

### audit_notes.md

The file contains **5 prior session entries**:

1. **2026-09-02 — Steering Rule Review**: 10 proposals (R-01 through R-10) across 6 steering files. All accepted and applied. Key changes: superseded banners on spec_phase_issues #21–#24, stale file table fixes in architecture.md, kill switch lockfile naming reconciled to per-mode suffixed, phantom steering file name corrections.

2. **2026-09-02 — Track A (Compliance)**: 12 findings (A-001 through A-012). All implemented. Key fixes: import-linter installed + configured, ruff banned-api expanded, format violations fixed, `__all__` exports added/expanded across multiple modules, mypy added as dev dep, .env.example created. Post-fix: 3907 passed, 8 failed, 47 skipped.

3. **2026-09-03 — Track B (Enhancement)**: 11 findings (B-001 through B-013, B-012/B-013 already resolved). 8 implemented. Key changes: 8 IBKR error codes added, notifications defaults updated, SignalDict TypedDict added, public name renames in base.py, PipelineSource re-export. Post-fix: 3791 passed, 0 failed.

4. **2026-09-03 — Track B Coverage Gap Follow-up**: Targeted coverage tests for sensitivity.py (75%→81%), data/__init__.py (71%→100%), metadata.py (88%→99%), correlation.py (72%→75%). 3822 passed, 0 failed.

5. **2026-09-03 — Track C (Exploration)**: 15 proposals (C-01 through C-15). 12 accepted and implemented. Key changes: `src/live/` split into `src/gateway/` + `src/execution/`, BarRecord model, contract models, timeframe-proportional computation budgets, ErrorPolicy dataclass, AllOf combinator, synthetic column in Parquet. Post-fix: 3832 passed, 0 failed.

### track-a-compliance-findings.md

**Highest finding ID**: A-012

All 12 findings (A-001 through A-012) are marked **Done**. Severity breakdown: 0 Critical, 1 High, 5 Medium, 6 Low.

**Numbering for this audit run**: New findings will start from **A-013**.

---

## Test Suite Results

### Per-Batch Results

| # | Batch | Passed | Failed | Errors | Skipped | Duration |
|---|-------|--------|--------|--------|---------|----------|
| 1 | `tests/unit/core/` | 744 | 0 | 0 | 0 | 13.04s |
| 2 | `tests/unit/strategy/` | 584 | 0 | 0 | 0 | 11.65s |
| 3 | `tests/unit/backtest/` | 2274 | 0 | 0 | 5 | 133.57s |
| 4 | `tests/unit/data/` | 1274 | 0 | 0 | 0 | 133.75s |
| 5 | `tests/unit/gateway/` | 455 | 0 | 0 | 0 | 192.89s |
| 6 | `tests/unit/execution/` | 2157 | 0 | 0 | 0 | 496.46s |
| 7 | `tests/integration/` | 138 | 0 | 0 | 113 | 62.19s |
| 8 | `tests/validation/` | — | — | — | — | Directory does not exist |

### Additional Test Directories Discovered

| Batch | Passed | Failed | Errors | Skipped | Duration |
|-------|--------|--------|--------|---------|----------|
| `tests/unit/cli/` | 61 | 0 | 0 | 0 | 4.62s |
| `tests/unit/indicators/` | 516 | 0 | 0 | 0 | 17.14s |
| `tests/unit/dashboard/` | 17 | 0 | 0 | 0 | 0.75s |
| `tests/strategies/` | 0 collected | — | — | — | 0.08s |

### Aggregate Totals

| Metric | Count |
|--------|-------|
| **Passed** | **8,220** |
| **Failed** | **0** |
| **Errors** | **0** |
| **Skipped** | **118** |
| **Total collected** | **8,338** |

### Notes
- `pytest-timeout` is not installed; `--timeout=600` flag was dropped (unrecognized argument). Shell-level timeouts used instead.
- All 113 integration skips are TWS/live connection tests (expected offline — no TWS running).
- 5 backtest skips are Zipline-related (conditional on Zipline availability).
- `tests/strategies/` has no test files (0 collected).
- `tests/validation/` directory does not exist.
- Zero failures across all batches — clean baseline.

---

## Ruff Check Output

```
All checks passed!
```

**Status**: Clean — 0 violations.

---

## Ruff Format Output

```
346 files already formatted
```

**Status**: Clean — 0 format violations.

---

## lint-imports Output

```
Import Linter
Contracts
Analyzed 88 files, 361 dependencies.
core must not import gateway, execution, backtest, or dashboard KEPT
strategy must not import gateway, execution, or backtest KEPT
indicators must not import gateway, execution, backtest, or data KEPT
gateway must not import backtest or execution KEPT
execution must not import backtest KEPT
backtest must not import gateway or execution KEPT
dashboard must not import backtest KEPT
data.live must not import gateway or execution KEPT
Contracts: 8 kept, 0 broken.
```

**Status**: Clean — 8 contracts, 0 broken.

---

## Type Checker (mypy) Output

**Summary**: `Found 209 errors in 25 files (checked 90 source files)`

### Errors by File (descending)

| File | Errors |
|------|--------|
| `src/cli/research/commands.py` | 56 |
| `src/backtest/monte_carlo.py` | 17 |
| `src/backtest/pipeline.py` | 15 |
| `src/execution/state.py` | 13 |
| `src/backtest/walk_forward.py` | 12 |
| `src/backtest/zipline_bundle_ingest.py` | 12 |
| `src/execution/drift.py` | 12 |
| `src/execution/execution.py` | 11 |
| `src/backtest/portfolio_simulator.py` | 11 |
| `src/backtest/zipline_portfolio_engine.py` | 8 |
| `src/backtest/trade_analysis.py` | 6 |
| `src/execution/universe_scheduler.py` | 6 |
| `src/data/historical/ingest.py` | 5 |
| `src/execution/dispatcher.py` | 5 |
| `src/backtest/metrics.py` | 4 |
| `src/execution/reconciliation.py` | 3 |
| `src/core/config.py` | 2 |
| `src/data/live/feed_manager.py` | 2 |
| `src/execution/risk.py` | 2 |
| `src/backtest/universe_adapter.py` | 2 |
| `src/backtest/parameter_sweep.py` | 1 |
| `src/strategy/base_universe.py` | 1 |
| `src/backtest/correlation.py` | 1 |
| `src/backtest/adhoc_builder.py` | 1 |
| `src/execution/position_monitor.py` | 1 |

### Notes
- mypy is configured in `pyproject.toml` with `strict = true`, `python_version = "3.12"`.
- Prior audit (Track A) added mypy as a dev dependency (A-012). Error count has decreased from 371 (prior baseline) to 209 (this run) — 162 fewer errors since Track C changes.
- Dominant error sources: `commands.py` (CLI layer, 56 errors), backtest modules (76 errors across 10 files), execution modules (52 errors across 8 files).
- `src/core/` is nearly clean (2 errors in config.py only).

---

## Comparison with Prior Audit Baseline

| Metric | Prior (Track A, 2026-09-02) | Current | Delta |
|--------|----------------------------|---------|-------|
| Tests passed | 3,907 | 8,220 | +4,313 |
| Tests failed | 8 | 0 | -8 (all fixed) |
| Tests skipped | 47 | 118 | +71 (more integration tests added) |
| Ruff check | 0 violations | 0 violations | No change |
| Ruff format | 13 files failing | 0 files failing | All fixed |
| lint-imports | Not installed | 8 contracts, 0 broken | Installed and clean |
| mypy errors | 371 in 27 files | 209 in 25 files | -162 errors, -2 files |
