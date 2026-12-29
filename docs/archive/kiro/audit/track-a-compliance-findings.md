# Track A — Compliance Audit Findings

**Initial Date**: 2026-09-02 | **Re-audit Date**: 2026-09-04
**Auditor**: Kiro (automated)
**Scope**: Phases 1–5, 8, 9A, 9B — all code under `src/` (89 files, ~60,878 lines), entry points (`research.py`, `live.py`), config, steering files, and `.kiro/specs/` feature specs (42 specs).
**Completed Phases**: 1 (Foundation), 2 (Data Layer), 3 (Backtesting), 4 (Live Gateway & Execution), 5 (Live Strategy Execution), 8 (Universe/Factor Strategy), 9A (Execution Enhancements), 9B (RealTest-Inspired Research)
**Unbuilt Phases**: 6 (Operator Interface), 7 (AI Generation)
**Prior Findings**: A-001–A-012 (all Done). New findings: A-013–A-041 (29 Open).

---

## Coverage Summary

### Step 1a — Objective Tooling Results (from baseline)

| Tool | Result | Notes |
|------|--------|-------|
| `ruff check .` | **0 violations** | All lint checks pass |
| `ruff format --check .` | **0 files need reformatting** | 346 files already formatted (prior A-003 fixed) |
| `import-linter` (`lint-imports`) | **8 contracts, 0 broken** | Installed and configured (prior A-001 fixed) |
| `mypy src/` | **209 errors in 25 files** (90 checked) | Down from 371 errors in prior audit; strict mode. Dominant: CLI (56), backtest (76), execution (52) |
| `pytest` baseline | **8,220 passed, 0 failed, 118 skipped** | Clean baseline. 113 skips = TWS offline, 5 = Zipline conditional |

### Step 1a — Test Suite Breakdown (from baseline)

| Batch | Passed | Failed | Skipped | Duration |
|-------|--------|--------|---------|----------|
| `tests/unit/core/` | 744 | 0 | 0 | 13s |
| `tests/unit/strategy/` | 584 | 0 | 0 | 12s |
| `tests/unit/indicators/` | 516 | 0 | 0 | 17s |
| `tests/unit/backtest/` | 2,274 | 0 | 5 | 134s |
| `tests/unit/data/` | 1,274 | 0 | 0 | 134s |
| `tests/unit/gateway/` | 455 | 0 | 0 | 193s |
| `tests/unit/execution/` | 2,157 | 0 | 0 | 496s |
| `tests/unit/cli/` | 61 | 0 | 0 | 5s |
| `tests/unit/dashboard/` | 17 | 0 | 0 | 1s |
| `tests/integration/` | 138 | 0 | 113 | 62s |
| **Total** | **8,220** | **0** | **118** | |

### Step 1a — Coverage Numbers

| Scope | Prior Coverage | Required | Status |
|-------|---------------|----------|--------|
| `src/core/` + `src/data/` | 93% | 100% (critical path) | Gap noted (A-004 Done) |
| `src/backtest/` | 85% | 80% (standard path) | ✅ Above threshold |
| `src/strategy/` + `src/indicators/` | 89% | 80% (standard path) | ✅ Above threshold |
| `src/gateway/` + `src/execution/` | Not measured | 100% (live order path) | Not Yet Measured |

### Step 1b — Checklist Pass Summary

| Checklist | Rows Checked | Pass | Fail | N/A |
|-----------|-------------|------|------|-----|
| Prohibition Table (tech_constraints §9) | ~59 | 50 | 2 | 7 |
| Requirement ID Registry (product_requirements §4) | 120 | 96 | 0 | 24 |
| Project Layout (architecture §2) | full tree | 5 | 2 | — |
| Naming Conventions (architecture §8) | all src/ (89 files) | 6/6 | 0 | — |
| `__all__` Exports (architecture §9) | all packages + modules | ~60 | 12 | — |

**Prohibition table failures**: A-034 (print() in CLI modules), A-028 (latent raw MKT order path).
**Prohibition table N/A**: ~7 rows relating to unbuilt Phase 6/7 features or not explicitly verified.
**Layout failures**: A-035 (diagnose_streaming.py at root), A-040 (multiple git-tracked root files/dirs).
**`__all__` failures**: 12 modules missing or incomplete `__all__` — A-015, A-016, A-017, A-019, A-025, A-026, A-030, A-036, A-037.
**Requirement IDs N/A (24)**: NT-01–05 (5, Phase 6), DB-01–10 (10, Phase 6), KS-02 (dashboard), RM-05 (margin monitoring deferred), CA-05 (rebalancing deferred), DR-07 (dashboard), SD-03 (dashboard), SL-03 (dashboard), CT-02 (continuous futures), CT-03 (option expiry), BT-06 (retired).

**Note on A-024**: Scattered `Decimal(str())` conversions (Critical) violate `tech_constraints.md` §1 (Numeric Precision), not §9 (Prohibition Table). Counted separately as a precision boundary finding.

### Step 1b — Requirement ID Registry Status

| ID Range | Total | Correct | Wrong | N/A | Notes |
|----------|-------|---------|-------|-----|-------|
| GW-01–GW-11 | 11 | 11 | 0 | 0 | All gateway requirements verified in D3 |
| KS-01–KS-05 | 5 | 4 | 0 | 1 | KS-02 (dashboard button) deferred to Phase 6 |
| DI-01–DI-08 | 8 | 8 | 0 | 0 | All data ingestion requirements verified in D2 |
| RM-01–RM-06 | 6 | 5 | 0 | 1 | RM-05 (margin monitoring) not yet implemented |
| EM-01–EM-07 | 7 | 7 | 0 | 0 | All execution requirements verified in D3 |
| CA-01–CA-05 | 5 | 4 | 0 | 1 | CA-05 (dynamic rebalancing) correctly deferred |
| SR-01–SR-08 | 8 | 8 | 0 | 0 | All state/reconciliation verified in D3 |
| DR-01–DR-08 | 8 | 7 | 0 | 1 | DR-07 (dashboard integration) deferred to Phase 6 |
| BT-01–BT-08 | 8 | 7 | 0 | 1 | BT-06 (reserved — ID retired). BT-08 now implemented |
| BF-01–BF-02 | 2 | 2 | 0 | 0 | Zipline bundle ingest verified in D4 |
| RP-01–RP-03 | 3 | 3 | 0 | 0 | Evaluation & reporting verified in D4 |
| VG-01–VG-05 | 5 | 5 | 0 | 0 | Validation gate verified in D1 |
| NT-01–NT-05 | 5 | 0 | 0 | 5 | Phase 6 (notifications) — not built |
| SD-01–SD-05 | 5 | 4 | 0 | 1 | SD-03 (dashboard trigger) deferred to Phase 6 |
| DB-01–DB-10 | 10 | 0 | 0 | 10 | Phase 6 (dashboard) — not built |
| CT-01–CT-05 | 5 | 3 | 0 | 2 | CT-02 (continuous futures), CT-03 (option expiry) not yet implemented |
| SL-01–SL-04 | 4 | 3 | 0 | 1 | SL-03 (dashboard state display) deferred to Phase 6 |
| SV-01–SV-05 | 5 | 5 | 0 | 0 | Strategy registry verified in D4 |
| US-01–US-10 | 10 | 10 | 0 | 0 | All universe strategy requirements verified across D1, D3, D4 |
| **Total** | **120** | **96** | **0** | **24** | |

### Step 1c — Hand-off Status

| # | Hand-off | Domain | Status |
|---|----------|--------|--------|
| 1 | ibapi thread bridge (EReader → janus → asyncio → dispatcher) | D3 | ✅ Checked — Clean |
| 2 | Signal → execution pipeline (generate_signals → SignalOutput → risk gate → placeOrder) | D3 | ⚠️ Checked — Flagged (A-024: Decimal boundary violations at float→Decimal conversion) |
| 3 | Universe strategy pipeline (generate_portfolio → PortfolioTarget → delta orders) | D3 | ✅ Checked — Clean |
| 4 | Data ingestion → strategy consumption (BarData → DataFrame → Parquet → indicators) | D2 | ✅ Checked — Clean |
| 5 | Live tick → bar → aggregation → strategy dispatch | D2+D3 | ✅ Checked — Clean |
| 6 | Order lifecycle → audit → virtual ledger | D3 | ✅ Checked — Clean |
| 7 | Config → consuming modules | D5 | ⚠️ Checked — Flagged (A-039: 5 SystemConfig sections missing from product_requirements §2) |
| 8 | Kill switch propagation (drawdown → flag → risk gate → cancel/liquidate) | D3 | ✅ Checked — Clean |
| 9 | Fill events → strategy notification (orderStatus → ledger → on_fill) | D3 | ✅ Checked — Clean |
| 10 | Drift monitor baseline hand-off (Registry DB → drift.py) | D3 | ✅ Checked — Clean |

**Summary**: 10/10 hand-offs checked. 8 clean, 2 flagged (with findings).

### Step 1d — Type Consistency Status

| # | Object Type | Domain | Status |
|---|-------------|--------|--------|
| 1 | Money/quantity values (float64 vs Decimal) | D3 | ⚠️ Checked — Flagged (A-024: scattered `Decimal(str())` bypasses `to_execution_decimal()`) |
| 2 | np.ndarray vs pd.Series/DataFrame at indicator boundary | D1 | ✅ Checked — Consistent (10/10 functions verified) |
| 3 | SignalOutput / PortfolioTarget / SignalMetadata | D1+D3 | ✅ Checked — Consistent (strict=True, correct fields) |
| 4 | Contract model (CT-01) | D1 | ⚠️ Checked — Flagged (A-014: BarRecord + contract models missing `strict=True`) |
| 5 | Event dicts crossing janus queue | D3 | ✅ Checked — Consistent (23 event types, all with `type` + `timestamp` keys) |
| 6 | Config values | D5 | ⚠️ Checked — Flagged (A-039: schema drift between SystemConfig and product_requirements §2) |
| 7 | Timestamps | D2+D4+D5 | ⚠️ Checked — Mostly consistent (A-021: feed_manager silent fallback to `datetime.now()` on parse failure) |

**Summary**: 7/7 type checks completed. 3 consistent, 4 flagged (with findings).

### Areas Not Yet Reviewed

| Area | Reason |
|------|--------|
| `src/notifications/` (Phase 6) | Package not built — 0 files |
| `tests/validation/` (TV-01–TV-04 tiers) | Directory does not exist |
| Coverage measurement for `src/gateway/` + `src/execution/` | Not re-measured in this audit run (100% required for live order path) |
| Phase 6 requirement IDs (NT-01–05, DB-01–10) | Phase unbuilt |
| Phase 7 requirement IDs | Phase unbuilt |
| CT-02 (continuous futures), CT-03 (option expiry) | Features not yet implemented |
| RM-05 (margin monitoring — ExcessLiquidity) | Feature not yet implemented |

### Recurring Patterns

Two systemic patterns account for 14 of 29 new findings:

1. **`architecture.md` §3 file table drift** (5 findings: A-018, A-023, A-027, A-029, A-041): Every package has files added since the last architecture.md update. Total: 24 files / ~17,500 lines of code undocumented in the architecture table. Fix: single batch update to architecture.md §3.

2. **Missing module-level `__all__`** (9 findings: A-015, A-016, A-017, A-019, A-025, A-026, A-030, A-036, A-037): 12 modules across 5 packages lack `__all__` declarations. Fix: mechanical batch addition of `__all__` to each module.

---

## Findings

### Tooling & Infrastructure

### A-001: import-linter not installed and not configured

- **Target**: Code
- **File(s)**: `pyproject.toml`
- **Detected via**: Tooling (`lint-imports`)
- **Rule violated**: `tech_constraints.md` §8 — "lint-imports MUST pass in CI with zero violations"
- **Severity**: High
- **What's wrong**: `import-linter` is not listed in `pyproject.toml` dev dependencies. There is no `[tool.importlinter]` configuration section defining the module boundary contracts (`src/live/` ↛ `src/backtest/`, `src/strategy/` ↛ `src/live/`, etc.). The tool cannot be run at all — `lint-imports` command is not found.
- **Why it matters**: The bidirectional isolation rules from `architecture.md` §4 (e.g. `src/live/` cannot import `src/backtest/` and vice versa) are currently unenforced by tooling. While no violations exist today (verified via grep), nothing prevents a future commit from introducing a cross-contamination import.
- **Proposed fix**: (1) Add `import-linter` to `[project.optional-dependencies] dev`. (2) Add `[tool.importlinter]` section to `pyproject.toml` with contract definitions matching `architecture.md` §4's dependency DAG. Pin exact version per `tech_constraints.md` §4.
- **Downstream impact if spec changes**: N/A
- **What the fix achieves**: Enables CI enforcement of module isolation boundaries.
- **Status**: Done

### A-002: Ruff banned-api denylist missing `importlib.import_module`

- **Target**: Code
- **File(s)**: `pyproject.toml:109-119` (ruff banned-api section)
- **Detected via**: Checklist pass (prohibition table)
- **Rule violated**: `tech_constraints.md` §3 — Strict Denylist enforcement via ruff
- **Severity**: Medium
- **What's wrong**: The `[tool.ruff.lint.flake8-tidy-imports.banned-api]` section in `pyproject.toml` is missing `importlib.import_module` which `tech_constraints.md` §3 lists as banned in strategy code. The validation gate checks this via AST for strategy files, but ruff provides a first line of defense across all code.
- **Why it matters**: A developer could add `from importlib import import_module` in non-strategy code and ruff would not flag it.
- **Proposed fix**: Add to `pyproject.toml` banned-api section: `"importlib.import_module".msg = "BANNED: Dynamic import bypass forbidden in strategy code."`. Notes: (1) `multiprocessing` is intentionally NOT added to ruff — the ban is scoped to strategy/execution code per `tech_constraints.md` §3, and the AST validator in `validation_gate.py` already enforces this at the correct scope. A project-wide ruff ban would be overly broad since `multiprocessing` may be used in future infrastructure code. (2) `compile` in exec mode cannot be enforced via ruff's banned-api (it's a builtin, not an import) — the AST inspection in validation_gate.py is the correct mechanism.
- **Downstream impact if spec changes**: N/A
- **What the fix achieves**: Adds `importlib.import_module` to ruff's import denylist while respecting the scoped nature of the `multiprocessing` ban.
- **Status**: Done — modified from original: dropped `multiprocessing` from ruff addition (scoped ban, AST enforcement sufficient)

### A-003: Ruff format violations in 13 files

- **Target**: Code
- **File(s)**: `src/data/historical/metadata.py` + 12 test files (listed in Step 1a output)
- **Detected via**: Tooling (`ruff format --check .`)
- **Rule violated**: `tech_constraints.md` §8 — "ruff format --check . MUST pass in CI with zero violations"
- **Severity**: Low
- **What's wrong**: 13 files do not pass `ruff format --check .`. 1 is a source file (`src/data/historical/metadata.py`), 12 are test files.
- **Why it matters**: CI would fail if format check is enforced. Cosmetic issue, no behavioral impact.
- **Proposed fix**: Run `ruff format .` to auto-fix all 13 files.
- **Downstream impact if spec changes**: N/A
- **What the fix achieves**: Zero ruff format violations.
- **Status**: Done

### A-004: Data ingestion layer coverage at 93%, required 100%

- **Target**: Code
- **File(s)**: `src/data/` (all modules), `src/core/errors.py` (67% coverage)
- **Detected via**: Tooling (`pytest-cov`)
- **Rule violated**: `tech_constraints.md` §5 — "Data Ingestion Layer: All parsers, pipelines, normalization, corporate action adjusters, gap detection" requires 100% coverage
- **Severity**: Medium
- **What's wrong**: Combined coverage for `src/core/` + `src/data/` is 93%. Key gaps: `src/core/errors.py` at 67% (exception classes with untested `__init__` methods and unused branches), `src/data/historical/metadata.py` at 88%, `src/data/__init__.py` at 71%.
- **Why it matters**: The 100% coverage requirement exists because the data ingestion layer is a critical path — incorrect data parsing or gap handling can propagate silently to strategy decisions.
- **Proposed fix**: This is a medium-priority gap to close incrementally. The finding is recorded; filling test coverage to 100% for these modules is a concrete follow-up. Note: `--cov-fail-under=100` is not currently configured in any CI script — that enforcement should be added when CI is set up.
- **Downstream impact if spec changes**: N/A
- **What the fix achieves**: Would meet the 100% critical-path coverage requirement.
- **Status**: Done

---

### Project Layout

### A-005: Missing mandated files at project root

- **Target**: Code
- **File(s)**: Project root
- **Detected via**: Checklist pass (project layout)
- **Rule violated**: `architecture.md` §2, §7 — mandated project layout
- **Severity**: Low
- **What's wrong**: Several files listed in the mandated layout do not exist: (1) `live.py` — Phase 4 entry point, expected to not exist yet. (2) `uv.lock` — dependency lock file required by `tech_constraints.md` §4 ("uv with locked hashes"). (3) `config/.env.example` — template file mandated by `architecture.md` §7.
- **Why it matters**: `uv.lock` is required for reproducible builds with exact pinned versions and locked hashes. `.env.example` is a documentation artifact that helps new developers set up the project.
- **Proposed fix**: (1) `live.py` — N/A, Phase 4 deliverable. (2) `uv.lock` — generate by running `uv lock` after adopting `uv` as the package manager (conda is being dropped per user decision). (3) `config/.env.example` — create with template entries for `LLM_API_KEY`, `TELEGRAM_BOT_TOKEN`, and any other env-var-based secrets.
- **Downstream impact if spec changes**: N/A
- **What the fix achieves**: Aligns project root with mandated layout for reproducible builds and developer onboarding.
- **Status**: Done

### A-006: Extra directories at project root not in mandated layout

- **Target**: Code
- **File(s)**: `test_output/`, `live_test_output/`, `vectorbt-master/`
- **Detected via**: Checklist pass (project layout)
- **Rule violated**: `architecture.md` §2 — "Follow this layout exactly. New directories require architectural review."
- **Severity**: Low
- **What's wrong**: Three directories exist at the project root that are not in the mandated layout: `test_output/` (integration test artifacts), `live_test_output/` (live connection test artifacts), `vectorbt-master/` (vendored vectorbt source). All three are gitignored.
- **Why it matters**: The rule says new directories require architectural review. These appear to be development artifacts that accumulated without review.
- **Proposed fix**: (1) Add `test_output/` and `live_test_output/` to `.gitignore` (already there for `live_test_output/`; `test_output/` may need adding). (2) Consider moving test output to `data/` or documenting as approved exception. (3) `vectorbt-master/` is already gitignored as vendored source — no action needed beyond documenting.
- **Downstream impact if spec changes**: N/A
- **What the fix achieves**: Documented awareness of root-level directories.
- **Status**: Done

### A-007: src/data/historical/models.py not listed in architecture.md §3

- **Target**: Both — `architecture.md`, `src/data/historical/models.py`
- **File(s)**: `.kiro/steering/architecture.md` §3 → `src/data/` file table, `src/data/historical/models.py`
- **Detected via**: Checklist pass (project layout)
- **Rule violated**: `architecture.md` §3 — Module Responsibilities file table
- **Severity**: Low
- **What's wrong**: `src/data/historical/models.py` exists in the codebase (defines Pydantic contract spec models for download requests) but is not listed in the `src/data/` file table in `architecture.md` §3. The `src/data/` table lists: `downloader.py`, `normalizer.py`, `parquet_store.py`, `metadata.py`, `download_service.py`, `market_hours.py`, `resolver.py`, `progress.py`, `mock_generator.py`, `research_client.py` — but not `models.py`.
- **Why it matters**: Same drift pattern as R-02 (stale file table). A new developer or agent consulting architecture.md won't know this file exists.
- **Proposed fix**: Add `models.py` to the `src/data/` file table in `architecture.md` §3 with description: `| models.py | Pydantic contract specification models for download requests |`.
- **Downstream impact if spec changes**: N/A — documentation update only.
- **What the fix achieves**: Architecture doc matches the actual codebase.
- **Status**: Done

---

### `__all__` Exports

### A-008: Multiple backtest modules missing module-level `__all__`

- **Target**: Code
- **File(s)**: `src/backtest/evaluation.py`, `src/backtest/reporting.py`, `src/backtest/stress_test.py`
- **Detected via**: Checklist pass (`__all__` exports)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Medium
- **What's wrong**: Three modules have no `__all__` declaration at all: (1) `evaluation.py` — 12 public names (AbstractStrategyEvaluator, ZeroSharpeEvaluator, SharpeRatioEvaluator, MaxDrawdownEvaluator, EvaluatorOutcome, EvaluationResult, BatchEvaluationResult, DiscardMetadata, EVALUATOR_REGISTRY, DiscardEngine, EvaluationPipeline, update_strategy_registry). (2) `reporting.py` — 2 public classes (ChartRenderer, ReportGenerator). (3) `stress_test.py` — 7 public names.
- **Why it matters**: Without `__all__`, `from module import *` exports everything including private helpers, and there's no documented public API contract.
- **Proposed fix**: Add `__all__` to each module listing all public names, alphabetically sorted.
- **Downstream impact if spec changes**: N/A
- **What the fix achieves**: Every module has an explicit public API surface per the architecture rule.
- **Status**: Done

### A-009: src/core/config.py `__all__` omits ~17 public sub-model classes

- **Target**: Code
- **File(s)**: `src/core/config.py:23-31`
- **Detected via**: Checklist pass (`__all__` exports)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Medium
- **What's wrong**: `config.py` declares `__all__` with 9 names but defines ~17 additional public classes (IBKRConfig, StorageConfig, RiskConfig, CapitalConfig, TransactionCostConfig, BacktestConfig, LLMConfig, StrategyConfig, DriftConfig, LoggingConfig, NotificationsConfig, ShutdownConfig, ExecutionConfig, DataConfig, StressTestThresholdsConfig, WinnerSelectionConfig, PipelineConfig) that are not listed.
- **Why it matters**: These sub-models are accessed via `SystemConfig.ibkr`, `SystemConfig.risk`, etc. — but they ARE public (no underscore prefix). The rule says module `__all__` MUST list every public name.
- **Proposed fix**: Add all public sub-model classes to `config.py`'s `__all__`. They do NOT need to be re-exported from `src/core/__init__.py` (per the R-03 clarified rule) since they're consumed via the parent `SystemConfig` attribute, not via direct package import.
- **Downstream impact if spec changes**: N/A
- **What the fix achieves**: Module `__all__` accurately reflects the full public API surface.
- **Status**: Done

### A-010: Additional backtest modules missing module-level `__all__`

- **Target**: Code
- **File(s)**: `src/backtest/vectorbt_screener.py`, `src/backtest/zipline_portfolio_engine.py`, `src/backtest/zipline_bundle_ingest.py`, `src/backtest/adhoc_builder.py`, `src/backtest/correlation.py`, `src/backtest/sensitivity.py`, `src/backtest/metrics.py`, `src/backtest/pipeline.py` (`PipelineSource` omitted)
- **Detected via**: Checklist pass (`__all__` exports)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Medium
- **What's wrong**: Beyond the three modules in A-008, several other backtest modules either lack `__all__` entirely or have incomplete declarations. These modules have public classes/functions that are re-exported by `src/backtest/__init__.py` (which has a comprehensive `__all__`) but the individual modules themselves don't declare their own public API. `pipeline.py` has `__all__` but omits the `PipelineSource` Literal type alias.
- **Why it matters**: The architecture rule requires module-level `__all__` on every module, not just the package `__init__.py`.
- **Proposed fix**: Add or complete `__all__` on each module. This is the same mechanical fix as A-008, grouped separately because it affects more files. Best done as a single batch to avoid repetitive commits.
- **Downstream impact if spec changes**: N/A
- **What the fix achieves**: Consistent `__all__` declarations across the entire `src/backtest/` package.
- **Status**: Done

---

### Steering Document Accuracy

### A-011: architecture.md §3 `src/data/` file table lists mock_generator.py which does not exist

- **Target**: Spec — `.kiro/steering/architecture.md`
- **File(s)**: `.kiro/steering/architecture.md` §3 → `src/data/` file table
- **Detected via**: Checklist pass (project layout)
- **Rule violated**: `architecture.md` §3 — file table accuracy
- **Severity**: Low
- **What's wrong**: The `src/data/` file table lists `mock_generator.py | Synthetic OHLCV data for testing (TV-05)` but this file does not exist in the codebase. The validation gate's `_generate_synthetic_ohlcv()` function in `src/strategy/validation_gate.py` serves this purpose instead.
- **Why it matters**: Same drift pattern as R-02. An agent or developer looking for mock data generation would look for a file that doesn't exist.
- **Proposed fix**: Either (a) remove `mock_generator.py` from the table since the functionality is in `validation_gate.py`, or (b) leave it as a planned file for Phase 4+ when a standalone mock generator may be needed for live path testing. Add a note indicating current status.
- **Downstream impact if spec changes**: N/A — documentation accuracy fix.
- **What the fix achieves**: File table reflects reality.
- **Status**: Done

---

### Dependency Management

### A-012: mypy not in dev dependencies despite being configured

- **Target**: Code
- **File(s)**: `pyproject.toml`
- **Detected via**: Tooling (mypy)
- **Rule violated**: `tech_constraints.md` §4 — dependency management (all tooling should be pinned)
- **Severity**: Low
- **What's wrong**: `pyproject.toml` has a `[tool.mypy]` configuration section (strict mode, Python 3.12, per-module overrides) but `mypy` is not listed in `[project.optional-dependencies] dev`. The tool happens to be available in the host conda environment but is not a declared project dependency. 371 errors in 27 files exist but are not blocking CI (no CI enforcement configured).
- **Why it matters**: A fresh environment clone would not have mypy available. Type checking would not be reproducible across developer machines. The 371 errors indicate the type annotations are significantly out of sync with what mypy expects under strict mode.
- **Proposed fix**: (1) Add `mypy` with pinned version to dev dependencies. (2) The 371 type errors are a separate concern — addressing them is a Track B enhancement, not a Track A compliance fix. The finding here is strictly about the missing dependency declaration.
- **Downstream impact if spec changes**: N/A
- **What the fix achieves**: mypy becomes a reproducible project dependency.
- **Status**: Done

---

## Areas Verified Clean

The following areas were systematically checked and found **fully compliant**:

| Area | Rule | Result |
|------|------|--------|
| Raw `print()` statements in `src/` | `tech_constraints.md` §9 | ✅ Zero violations (all in docstrings/comments) |
| `logging.basicConfig()` usage | `product_requirements.md` §3 | ✅ Zero violations |
| Global mutable state | `contracts.md` §1 | ✅ Zero violations |
| Inheritance depth > 2 | `contracts.md` §1 | ✅ Zero violations (Pydantic-exempt chains only) |
| Multiple inheritance | `contracts.md` §1 | ✅ One case (ibapi ResearchClient) — explicitly exempt |
| Module cross-contamination | `architecture.md` §4 | ✅ Zero violations (verified via grep) |
| Decimal boundary discipline | `tech_constraints.md` §1 | ✅ Only in `precision.py` — no scattered conversions |
| Threading primitives | `tech_constraints.md` §2 | ✅ Only in sanctioned places (request_ids.py, research_client.py) |
| Domain logging tags | `product_requirements.md` §3 | ✅ All 235 log calls have `extra={"domain": ...}` |
| Naming conventions | `architecture.md` §8 | ✅ No utils.py/helpers.py, PascalCase/snake_case/UPPER_SNAKE_CASE correct |
| SignalOutput strict validation | `contracts.md` §4, §5 | ✅ `strict=True`, correct fields, Pydantic validation at all usage sites |
| Indicator function signatures | `contracts.md` §3 | ✅ All accept/return `np.ndarray` (1-D float64) |
| DataFrameAdapter boundary | `contracts.md` §3 | ✅ Sole extraction point, returns independent copy |
| Config immutability | `product_requirements.md` §2 | ✅ All sub-models `frozen=True` |
| Config schema completeness | `product_requirements.md` §2 | ✅ All mandated fields present with correct types |
| `config.yaml` matches schema | `product_requirements.md` §2 | ✅ Every section populated, values match defaults |
| `research.py` isolation | `architecture.md` §1 | ✅ No `src.live/` imports, logging setup correct |
| `sys.exit(1)` in config | `contracts.md` §5 | ✅ Fail-fast before socket — compliant |
| Parquet OHLCV schema | `data_pipeline.md` §5 | ✅ 5-column float64, UTC DatetimeIndex, strict validation |
| Banned API in runtime code | `tech_constraints.md` §3 | ✅ No violations in any `src/` executable code |

---

## Findings Summary — Prior Audit (A-001–A-012, Phases 1–3)

| ID | Severity | Category | Short Title |
|----|----------|----------|-------------|
| A-001 | High | Tooling | import-linter not installed/configured |
| A-002 | Medium | Tooling | Ruff banned-api denylist incomplete |
| A-003 | Low | Tooling | Ruff format violations (13 files) |
| A-004 | Medium | Coverage | Data ingestion at 93%, required 100% |
| A-005 | Low | Layout | Missing uv.lock, .env.example at root |
| A-006 | Low | Layout | Extra root directories (test artifacts) |
| A-007 | Low | Steering | models.py not in architecture.md file table |
| A-008 | Medium | Exports | 3 backtest modules missing `__all__` entirely |
| A-009 | Medium | Exports | config.py `__all__` omits 17 sub-models |
| A-010 | Medium | Exports | Additional backtest modules missing/incomplete `__all__` |
| A-011 | Low | Steering | mock_generator.py listed but doesn't exist |
| A-012 | Low | Deps | mypy not in dev dependencies |

**Total: 12 findings** — 0 Critical, 1 High, 5 Medium, 6 Low

---

## Domain 1: Core + Strategy + Indicators

**Date**: 2026-09-04
**Auditor**: Kiro (automated)
**Scope**: `src/core/` (12 files, 2,341 lines), `src/strategy/` (7 files, 2,282 lines), `src/indicators/` (4 files, 1,637 lines)

### Domain 1 — Checklist Pass Summary

#### Prohibition Table (tech_constraints.md §9) — Domain 1 rows

| Prohibition | Scope | Result |
|-------------|-------|--------|
| Raw `print()` statements | core, strategy, indicators | ✅ Pass — zero occurrences |
| Bare `except Exception` in live path | core | ✅ Pass — none in live path (validation_gate broad catches are in research path, intentional) |
| Unvalidated data crossing trust boundaries | core, strategy | ✅ Pass — SignalOutput/PortfolioTarget strict=True; BarRecord frozen but see A-014 |
| Mutable global state | core, strategy, indicators | ✅ Pass — all module-level state is Final/frozenset/frozen |
| Configuration mutation after boot | core (config.py) | ✅ Pass — all sub-models `frozen=True` |
| Strategy I/O in generate_signals() | strategy/implementations | ✅ Pass — no I/O calls in either implementation |
| Inheritance depth > 2 | core, strategy, indicators | ✅ Pass — max depth is 1 (ABC→concrete); Pydantic exempt |
| Multiple inheritance (internal classes) | core, strategy, indicators | ✅ Pass — zero instances |
| Global singletons for stateful services | core, strategy, indicators | ✅ Pass — zero instances (RequestIdDispenser is instantiated, not global singleton) |
| Hardcoded indicator parameters | strategy/implementations | ✅ Pass — all parameters in Pydantic models |
| Non-deterministic generate_signals() | strategy/implementations | ✅ Pass — no random/clock access |
| Hardcoded stop-loss distances | strategy/implementations | ✅ Pass — example strategies return flat signal; SL/TP are placeholder values for validation |
| I/O inside generate_signals() | strategy/implementations | ✅ Pass — zero I/O calls |
| Unseeded RNG in signal logic | strategy/implementations | ✅ Pass — no RNG usage |
| String-based signal values | strategy | ✅ Pass — all signal values are integers |
| Returning None from generate_signals() | strategy/implementations | ✅ Pass — both return dicts |

#### Requirement ID Registry — Domain 1

| ID | Summary | Status |
|----|---------|--------|
| BT-01 | BaseStrategy interface | ✅ Implemented — `src/strategy/base.py` with generate_signals()/on_fill() |
| VG-01 | Pydantic schema for BaseStrategy structure | ✅ Implemented — validation_gate.py Gate 1 (inheritance) + Gate 3 (properties) |
| VG-02 | Disallowed import detection (AST) | ✅ Implemented — `_ASTSecurityVisitor` with BANNED_IMPORTS, BANNED_CALLS, etc. |
| VG-03 | Method/property signature validation | ✅ Implemented — `_check_method_signature()` + `_validate_properties()` |
| VG-04 | Pass/fail with violation list | ✅ Implemented — `ValidationResult` dataclass with `is_valid`, `violations` |
| VG-05 | Called by both entry points | ✅ Implemented — called by research.py (CLI commands) and live.py (strategy loading) |
| CT-01 | Multi-asset contract model | ✅ Implemented — `src/core/contracts.py` with Equity/Future/Option/Forex models |
| US-01 | BaseUniverseStrategy ABC | ✅ Implemented — `src/strategy/base_universe.py` with generate_portfolio()/on_fill() |

#### Type Consistency Check #2 — ndarray vs Series at indicator boundary

| Check Point | Result |
|-------------|--------|
| All indicator functions in `core.py` accept `NDArray[np.float64]` | ✅ 10/10 functions verified |
| All indicator functions return `NDArray[np.float64]` (or tuple thereof) | ✅ Clean |
| `DataFrameAdapter.extract()` returns `NDArray[np.float64]` copy | ✅ Clean |
| No `pd.Series` or `pd.DataFrame` types in `indicators/core.py` | ✅ Clean — pandas not imported |
| `custom.py` `IndicatorProtocol` uses `NDArray[np.float64]` | ✅ Clean |

#### Type Consistency Check #3 — SignalOutput / PortfolioTarget

| Check Point | Result |
|-------------|--------|
| `SignalOutput` has `strict=True` | ✅ Clean |
| `SignalMetadata` has `strict=True, extra="allow"` | ✅ Clean |
| `PortfolioTarget` has `strict=True, frozen=True` | ✅ Clean |
| Example strategies return dicts matching `SignalDict` schema | ✅ Clean |
| Validation gate checks both BaseStrategy and BaseUniverseStrategy | ✅ Clean |

#### Type Consistency Check #4 — Contract model (CT-01)

| Check Point | Result |
|-------------|--------|
| All 4 contract types have `frozen=True` | ✅ Clean |
| All 4 contract types have `to_ibapi_contract()` method | ✅ Clean |
| `ContractModel` union type correctly defined | ✅ Clean |
| ibapi import is deferred (inside method body) | ✅ Clean — no hard dependency at module level |
| Missing `strict=True` on contract models | ⚠️ See A-014 |

---

### Findings

### A-013: `src/core/context.py` imports from `src.gateway` under TYPE_CHECKING — architectural DAG violation

- **Target**: Code
- **File(s)**: `src/core/context.py:23-24`
- **Detected via**: Grep search for cross-boundary imports + architecture.md §4 review
- **Rule violated**: `architecture.md` §4 — "`src/core/` CANNOT Import From: `src/gateway/`, `src/execution/`, `src/backtest/`, `src/dashboard/`"
- **Severity**: Medium
- **What's wrong**: `context.py` lines 23-24 contain `from src.gateway.gateway import RateLimiterProtocol` and `from src.gateway.order_ids import OrderIdDispenser` inside a `TYPE_CHECKING` guard. While `import-linter` ignores `TYPE_CHECKING` blocks (its AST analysis only flags runtime imports, hence the "8 contracts, 0 broken" baseline), the architecture rule makes no TYPE_CHECKING exception — `src/core/` is defined as "dependency-free from `src/gateway/`".
- **Why it matters**: The `LiveContext` dataclass in `src/core/` logically depends on `src/gateway/` types. This inverts the permitted dependency DAG (`src/gateway/` → `src/core/`, never the reverse). If `src/gateway/` types evolve, `src/core/context.py` must be updated — coupling that the architecture explicitly prohibits. Type checkers (mypy) will also follow `TYPE_CHECKING` imports, so the structural dependency exists in the type graph.
- **Proposed fix**: Replace the gateway imports with string annotations or `object` type placeholders: `order_id_dispenser: "OrderIdDispenser | None" = None` → `order_id_dispenser: object | None = None`, with a runtime `isinstance` check at the consumption site. Alternatively, define `RateLimiterProtocol` and `OrderIdDispenser` protocols in `src/core/types.py` and have the gateway classes implement them — this preserves type safety without the reverse import.
- **Downstream impact**: None — the TYPE_CHECKING guard means no runtime behavior changes. The fix is a type-annotation refactoring.
- **What the fix achieves**: Restores the unidirectional dependency DAG that import-linter and the architecture rule intend to enforce.
- **Status**: Done

### A-014: `BarRecord` and contract models missing `strict=True` in model_config

- **Target**: Code
- **File(s)**: `src/core/bar.py:30`, `src/core/contracts.py:42,72,101,135`
- **Detected via**: Checklist pass (Pydantic trust boundary models, contracts.md §5)
- **Rule violated**: `contracts.md` §5 — "`strict=True` mandatory for all live execution path models"
- **Severity**: Medium
- **What's wrong**: `BarRecord` has `model_config = {"frozen": True}` — missing `strict=True`. The four contract models (`EquityContract`, `FutureContract`, `OptionContract`, `ForexContract`) each have `model_config = {"frozen": True}` — also missing `strict=True`. The contracts.md §5 rule requires `strict=True` on all live execution path models. `BarRecord` is documented as crossing the ibapi → storage trust boundary (checkpoint 2 in §5) and will be used in the live bar accumulator. Contract models produce ibapi `Contract` objects for order submission — a live execution path operation.
- **Why it matters**: Without `strict=True`, Pydantic silently coerces types (e.g., an `int` passed for a `float` field is coerced instead of rejected). While this is unlikely to cause bugs for OHLCV data, it violates the fail-fast principle at trust boundaries. `SignalOutput`, `SignalMetadata`, and `PortfolioTarget` all correctly set `strict=True` — `BarRecord` and contract models are the exceptions.
- **Proposed fix**: Change `model_config` to `{"frozen": True, "strict": True}` in all five models. Run existing test suites to confirm no tests rely on silent coercion.
- **Downstream impact**: Tests that pass non-strict types (e.g., `int` for `float` fields) will need explicit casts. Grep for `BarRecord(` and contract model constructors in tests to identify affected call sites.
- **What the fix achieves**: Uniform fail-fast strict validation at all trust boundary models.
- **Status**: Done

### A-015: `validation_gate.py` `__all__` missing `Violation` and `ViolationSeverity` public classes

- **Target**: Code
- **File(s)**: `src/strategy/validation_gate.py:1048-1056`
- **Detected via**: Checklist pass (`__all__` exports, architecture.md §9)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Low
- **What's wrong**: `validation_gate.py` declares `__all__` with 6 names: `ValidationResult`, `load_strategy_class`, `validate_strategy`, `validate_strategy_module`, `verify_strategy_determinism`, `verify_universe_strategy_determinism`. Two public classes are missing: `Violation` (returned inside `ValidationResult.violations`) and `ViolationSeverity` (string constants for severity levels). Both are public (no underscore prefix) and part of the API contract — consumers inspecting validation results need `Violation` to access `.category`, `.description`, `.severity` fields.
- **Why it matters**: Without `__all__` coverage, `from validation_gate import *` would export everything (no `__all__` filtering for these names), and there's no documented public surface for these types.
- **Proposed fix**: Add `"Violation"` and `"ViolationSeverity"` to `validation_gate.py`'s `__all__` list (alphabetically sorted).
- **Downstream impact**: None — adding names to `__all__` is additive.
- **What the fix achieves**: Module `__all__` accurately reflects the full public API surface.
- **Status**: Done

### A-016: Three indicator modules missing module-level `__all__`

- **Target**: Code
- **File(s)**: `src/indicators/core.py`, `src/indicators/adapter.py`, `src/indicators/custom.py`
- **Detected via**: Checklist pass (`__all__` exports, architecture.md §9)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Medium
- **What's wrong**: None of the three indicator sub-modules declare `__all__`. The package `__init__.py` has a correct `__all__`, but the individual modules do not. `core.py` has 10 public functions (`sma`, `ema`, `rsi`, `macd`, `bollinger_bands`, `atr`, `adx`, `stochastic`, `vwap`, `obv`) plus private helpers (prefixed with `_`). `adapter.py` has 1 public class (`DataFrameAdapter`). `custom.py` has 2 public names (`IndicatorProtocol`, `validate_custom_indicator`). All lack the required module-level `__all__`.
- **Why it matters**: Same issue pattern as A-008 and A-010 (backtest modules). Without module-level `__all__`, there's no documented public API surface for each module, and `from module import *` would export internal helpers.
- **Proposed fix**: Add `__all__` to each module: `core.py` → 10 public function names; `adapter.py` → `["DataFrameAdapter"]`; `custom.py` → `["IndicatorProtocol", "validate_custom_indicator"]`. All alphabetically sorted.
- **Downstream impact**: None — additive change.
- **What the fix achieves**: Consistent `__all__` declarations across the entire `src/indicators/` package.
- **Status**: Done

### A-017: `base.py` `__all__` missing `VALID_TIMEFRAMES` public constant

- **Target**: Code
- **File(s)**: `src/strategy/base.py:26`
- **Detected via**: Checklist pass (`__all__` exports, architecture.md §9)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Low
- **What's wrong**: `base.py` declares `__all__ = ["BaseStrategy", "NAME_MAX_LENGTH", "NAME_PATTERN", "TimeframeLiteral"]` but the module also defines the public constant `VALID_TIMEFRAMES: frozenset[str]` (no underscore prefix) which is used cross-module by `validation_gate.py` (`from src.strategy.base import VALID_TIMEFRAMES`).
- **Why it matters**: `VALID_TIMEFRAMES` is consumed by another module in the same package — it's part of the public API. Omitting it from `__all__` is inconsistent with the architecture rule.
- **Proposed fix**: Add `"VALID_TIMEFRAMES"` to `base.py`'s `__all__` list (alphabetically sorted).
- **Downstream impact**: None — additive.
- **What the fix achieves**: Module `__all__` accurately reflects all public names.
- **Status**: Done

### A-018: `architecture.md` §3 core file table missing `context.py` and `ranking.py`

- **Target**: Spec — `.kiro/steering/architecture.md`
- **File(s)**: `.kiro/steering/architecture.md` §3 → `src/core/` file table
- **Detected via**: Checklist pass (project layout, comparing file inventory to file table)
- **Rule violated**: `architecture.md` §3 — Module Responsibilities file table
- **Severity**: Low
- **What's wrong**: The `src/core/` file table in architecture.md lists 10 entries but the actual `src/core/` package contains 12 files. Two files are missing from the table: (1) `context.py` (45 lines) — `LiveContext` frozen dataclass, shared Phase 4 infrastructure dependency container. Introduced during Track C (Feature 4.1). (2) `ranking.py` (215 lines) — Pure scoring functions for entry priority ranking (`momentum_score`, `strength_score`, `vol_adj_return_score`, `compute_composite_score`). Introduced during Phase 9B (Feature 9.6).
- **Why it matters**: Same drift pattern as A-007 (data/models.py) and A-011 (mock_generator.py). A developer or agent consulting architecture.md won't know these files exist or what their responsibilities are.
- **Proposed fix**: Add both files to the `src/core/` file table: `| context.py | LiveContext frozen dataclass — shared Phase 4 infrastructure dependency container |` and `| ranking.py | Pure scoring functions for entry priority ranking (momentum, strength, vol-adj return) |`.
- **Downstream impact**: None — documentation accuracy fix.
- **What the fix achieves**: Architecture doc matches the actual codebase.
- **Status**: Done

---

### Domain 1 — Areas Verified Clean

The following areas were systematically checked and found **fully compliant** in Domain 1:

| Area | Rule | Result |
|------|------|--------|
| Raw `print()` in core/strategy/indicators | tech_constraints §9 | ✅ Zero violations |
| `logging.basicConfig()` usage | product_requirements §3 | ✅ Zero violations |
| Mutable global state | contracts §1 | ✅ Zero violations — all module-level state is `Final`/frozen |
| Inheritance depth > 2 (internal) | contracts §1 | ✅ Zero violations (Pydantic-exempt chains only) |
| Multiple inheritance (internal) | contracts §1 | ✅ Zero violations |
| Decimal boundary discipline | tech_constraints §1 | ✅ Only in `precision.py` — no scattered conversions |
| `to_execution_decimal()` edge cases | tech_constraints §1 | ✅ NaN, Inf, subnormal, neg-zero all handled |
| Domain logging tags | product_requirements §3 | ✅ All log calls in Domain 1 have `extra={"domain": ...}` |
| Naming conventions | architecture §8 | ✅ snake_case files, PascalCase classes, UPPER_SNAKE_CASE constants |
| Config `frozen=True` on all sub-models | product_requirements §2 | ✅ All 18+ sub-models frozen |
| SignalOutput `strict=True` | contracts §4, §5 | ✅ Correct on all signal-path models |
| PortfolioTarget `strict=True, frozen=True` | contracts §2 | ✅ Correct with weight validation |
| Indicator ndarray boundary | contracts §3 | ✅ All functions accept/return `NDArray[np.float64]` |
| DataFrameAdapter sole extraction point | contracts §3 | ✅ Returns independent contiguous copy |
| BaseStrategy determinism contract | contracts §2, §7 | ✅ Documented, enforced by validation gate |
| BaseUniverseStrategy contract | contracts §2 | ✅ All ABC members, weight validation, bracket_policy |
| AST security scanner | tech_constraints §3 | ✅ Covers all banned imports/calls/attrs/clock/random |
| Strategy isolation boundary check | architecture §4 | ✅ FORBIDDEN_IMPORT_PREFIXES covers gateway/execution/backtest |
| Config `sys.exit(1)` on failure | contracts §5 | ✅ Fail-fast before any socket |
| RequestIdDispenser thread safety | tech_constraints §2 | ✅ `threading.Lock` per sanctioned exception |

---

### Domain 1 — Findings Summary

| ID | Severity | Category | Short Title |
|----|----------|----------|-------------|
| A-013 | Medium | Architecture | context.py TYPE_CHECKING imports from gateway (DAG violation) |
| A-014 | Medium | Pydantic | BarRecord + contract models missing `strict=True` |
| A-015 | Low | Exports | validation_gate.py `__all__` missing Violation, ViolationSeverity |
| A-016 | Medium | Exports | 3 indicator modules missing module-level `__all__` |
| A-017 | Low | Exports | base.py `__all__` missing VALID_TIMEFRAMES |
| A-018 | Low | Steering | architecture.md core file table missing context.py, ranking.py |

**Domain 1 total: 6 findings** — 0 Critical, 3 Medium, 3 Low
**Cumulative total (A-001–A-018): 18 findings** — 0 Critical, 1 High, 8 Medium, 9 Low

---

## Domain 2: Data Pipeline

**Date**: 2026-09-04
**Auditor**: Kiro (automated)
**Scope**: `src/data/` (19 files, 8,975 lines) — `src/data/historical/` (14 files), `src/data/live/` (5 files), `src/data/research_client.py`

### Domain 2 — Checklist Pass Summary

#### Prohibition Table (tech_constraints.md §9) — Domain 2 rows

| Prohibition | Scope | Result |
|-------------|-------|--------|
| Raw `print()` statements | data | ✅ Pass — zero occurrences |
| Timezone-naive or non-UTC timestamps | data | ✅ Pass — all datetime creation uses `tz=UTC`; `ParquetStore._validate_schema()` rejects naive indexes |
| Missing bars in strategy DataFrame | data/live | ✅ Pass — contiguity check in `FeedManager._run_contiguity_check()` inserts placeholders for gaps |
| Fabricating non-zero volume on placeholders | data/live, data/historical | ✅ Pass — placeholder volume always 0.0 in both `BarAccumulator._on_timer_fire()` and `DataNormalizer._insert_placeholders()` |
| Separate IBKR feeds per timeframe | data/live | ✅ Pass — single base feed per contract, all higher timeframes via `TimeframeAggregator.on_base_bar()` fold |
| Exposing partial/unclosed bars to strategies | data/live | ✅ Pass — wall-clock timer chain closes bars; only completed bars emitted via callback |
| Lookahead bias | data/live | ✅ Pass — strategies receive only completed bars; aggregated bars emitted only after final constituent base bar closes |
| Blocking event loop during reconnection | data/live | ✅ Pass — `GapFillCoordinator` uses `await asyncio.sleep()` for pacing, `await` for all I/O |
| Interpolation for gap-fill | data/historical | ✅ Pass — normalizer uses forward-fill previous close ONLY; no averaging or interpolation |
| Hardcoding 5-min as structural constant | data/live | ✅ Pass — `FeedManager` reads `config.data.base_bar_interval`; `TimeframeAggregator` validates dynamically |
| Mutable global state | data | ✅ Pass — all module-level state is immutable (constants, frozensets, compiled regex) |
| Configuration mutation after boot | data | ✅ Pass — config values read once in constructors, stored as private attributes |

#### Requirement ID Registry — Domain 2

| ID | Summary | Status |
|----|---------|--------|
| DI-01 | Equities, options, futures (extensible) | ✅ Implemented — `EquitySpec`, `OptionSpec`, `FutureSpec` in `models.py` |
| DI-02 | Strict IB pacing compliance | ✅ Implemented — 11s `time.sleep()` in `downloader.py`, 11s `asyncio.sleep()` in `gap_fill.py`, `Semaphore(6)` for concurrency |
| DI-03 | Chunked downloads with resumable state | ✅ Implemented — `_generate_chunks()` in downloader, `_compute_download_segments()` with bidirectional gap detection, `MetadataIndex` persistence |
| DI-04 | OHLCV Parquet output with filename metadata | ✅ Implemented — `{symbol}_{barsize}_{start}_{end}.parquet` via `ParquetStore._build_filename()` |
| DI-05 | Configurable storage path | ✅ Implemented — `ParquetStore(storage_root=...)` injected, validated as absolute `Path` |
| DI-06 | Corporate action adjustments | ✅ Implemented — `what_to_show="TRADES"` passed to all `reqHistoricalData` calls |
| DI-07 | Gap detection and logging | ✅ Implemented — `DataNormalizer._classify_gaps()` detects `missing_bar`/`missing_session`, `MetadataIndex.record_data_gaps_batch()` persists |
| DI-08 | Survivorship bias mitigation | ✅ Implemented — `MetadataIndex.set_active_status()` with `active=False` flag; never deletes |
| CT-04 | Market data line budget (100 max) | ✅ Implemented — `_MAX_FEED_CAPACITY = 100` in `feed_manager.py`, `FeedCapacityError` on breach |
| CT-05 | Feed deduplication (reference counting) | ✅ Implemented — `_FeedSubscription.ref_count` incremented/decremented on subscribe/unsubscribe |

#### Hand-off #4 — Data ingestion → strategy consumption

| Hop | Check | Result |
|-----|-------|--------|
| BarData → canonical dict | UTC timestamp, float OHLCV, `float(bar.volume)` for Decimal→float | ✅ `_bar_to_dict()` in `research_client.py` |
| Dict list → DataFrame | UTC `DatetimeIndex`, 5 float64 OHLCV columns, extra fields dropped | ✅ `_build_dataframe()` in `downloader.py` |
| DataFrame → Parquet | Schema validated: UTC DatetimeIndex, 5 float64 cols, optional `synthetic` bool | ✅ `_validate_schema()` in `parquet_store.py` |
| Parquet → DataFrame (read) | Parquet preserves UTC + dtypes; schema round-trips cleanly | ✅ `pd.read_parquet()` in `parquet_store.py` |
| DataFrame → DataFrameAdapter → ndarray | Adapter extracts single OHLCV column as `NDArray[float64]`; ignores `synthetic` | ✅ Verified in Domain 1 |

**Hand-off #4 verdict**: Clean — column names, dtypes, and UTC survive every hop. `synthetic` flag correctly absent in raw data, present after normalization, dropped before indicators.

#### Hand-off #5 — Live tick → bar → aggregation → strategy dispatch (producing side)

| Hop | Check | Result |
|-----|-------|--------|
| reqMktData ticks → BarAccumulator | TICK_TYPE_LAST (4) for price, TICK_TYPE_LAST_SIZE (5) for volume | ✅ `on_tick_price()`, `on_tick_size()` |
| BarAccumulator → completed bar | Wall-clock timer fires at bar boundary; bar dict has UTC timestamp, OHLCV, synthetic flag | ✅ `_on_timer_fire()` → `_emit_bar()` |
| Completed bar → FeedManager | `_on_base_bar_completed()` sets timeframe, appends to window, runs contiguity check | ✅ |
| FeedManager → TimeframeAggregator | `aggregator.on_base_bar(bar)` called after base bar delivery | ✅ |
| Aggregator buffer → fold → verify → emit | Buffer fills to N constituents, folds OHLCV, verifies with `math.isclose(rel_tol=1e-10)` | ✅ |
| Higher-TF bar emitted only after final constituent | `if len(buf) >= needed:` triggers fold; buffer only fills from completed base bars | ✅ |
| Verification failure → CRITICAL + re-aggregate → callback | `_fold_verify_emit()` retries once, then calls `on_verification_failure` | ✅ |

**Hand-off #5 (producing side) verdict**: Clean — higher-timeframe bars are never emitted before the final constituent base bar closes. Cross-timeframe verification runs on every emission.

#### Type Consistency Check #7 — Timestamps (Domain 2 modules)

| Module | Check | Result |
|--------|-------|--------|
| `research_client.py` | `_bar_to_dict()` — daily bars use `datetime(..., tzinfo=UTC)`, intraday use `datetime.fromtimestamp(..., tz=UTC)` | ✅ UTC-aware |
| `downloader.py` | `_build_dataframe()` — `pd.to_datetime(df["timestamp"], utc=True)` | ✅ UTC-aware |
| `parquet_store.py` | `_validate_schema()` — rejects naive DatetimeIndex | ✅ UTC enforcement gate |
| `normalizer.py` | `parse_trading_hours()` — all sessions converted to UTC via `.astimezone(UTC)` | ✅ UTC-aware |
| `metadata.py` | `_to_iso()` / `_from_iso()` — converts to/from UTC; `datetime.now(tz=UTC)` for timestamps | ✅ UTC-aware |
| `bar_accumulator.py` | `_compute_bar_open()` — uses `datetime.now(tz=UTC)` as base | ✅ UTC-aware |
| `feed_manager.py` | `_parse_bar_timestamp()` — `datetime.fromtimestamp(epoch, tz=UTC)` for primary path | ⚠️ See A-021 |
| `gap_fill.py` | `datetime.now(tz=UTC)` for gap boundaries; `_format_end_dt()` appends " UTC" | ✅ UTC-aware |
| `ingest.py` | `_parse_timestamps()` — all paths produce UTC-aware `DatetimeIndex` | ✅ UTC-aware |

---

### Findings

### A-019: `models.py` `__all__` missing `BarSizeLiteral` public type alias

- **Target**: Code
- **File(s)**: `src/data/historical/models.py:33-38`
- **Detected via**: Checklist pass (`__all__` exports, architecture.md §9)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Low
- **What's wrong**: `models.py` declares `__all__` with 7 names but omits `BarSizeLiteral`, a public `Literal` type alias defined at module level (line 58, no underscore prefix). `BarSizeLiteral` is a closed-set type derived from `VALID_BAR_SIZES` used for downstream type annotations (e.g., `ContractResult.bar_size` is validated against the same set).
- **Why it matters**: Without `__all__` coverage, `BarSizeLiteral` isn't part of the documented public API surface for this module, despite being a useful type for downstream type annotations.
- **Proposed fix**: Add `"BarSizeLiteral"` to `models.py`'s `__all__` list (alphabetically sorted).
- **Downstream impact**: None — additive change.
- **What the fix achieves**: Module `__all__` accurately reflects all public names.
- **Status**: Done

### A-020: `gap_fill.py` pacing sleep not logged at DEBUG with `[SYSTEM.DATA]`

- **Target**: Code
- **File(s)**: `src/data/live/gap_fill.py:206`
- **Detected via**: Checklist pass (data_pipeline.md §1 compliance)
- **Rule violated**: `data_pipeline.md` §1 — "Log every pacing sleep at DEBUG with `[SYSTEM.DATA]`"
- **Severity**: Low
- **What's wrong**: In `gap_fill.py`, the 11-second pacing sleep (`await asyncio.sleep(_PACING_SECONDS)` at line 206) is not preceded by a DEBUG log statement. The historical downloader's `_pace()` method in `downloader.py` correctly logs at DEBUG before sleeping, but the async gap-fill path does not.
- **Why it matters**: During reconnection gap-fill debugging, the absence of pacing log entries makes it harder to trace timing behavior. The historical path logs correctly; the live path should be consistent.
- **Proposed fix**: Add a DEBUG log before the `asyncio.sleep` call: `logger.debug("Pacing: sleeping %.1fs for IBKR compliance", _PACING_SECONDS, extra=_DOMAIN)`.
- **Downstream impact**: None — logging-only change.
- **What the fix achieves**: Consistent pacing observability across both sync and async download paths.
- **Status**: Done

### A-021: `feed_manager.py` `_parse_bar_timestamp` silently falls back to `datetime.now()` on unparseable date

- **Target**: Code
- **File(s)**: `src/data/live/feed_manager.py:985-993`
- **Detected via**: Manual review (timestamp integrity check)
- **Rule violated**: `data_pipeline.md` §5 — "Timestamps normalized to UTC at ingestion boundary"; `tech_constraints.md` §9 prohibition: "Timezone-naive or non-UTC timestamps" (spirit: data integrity)
- **Severity**: Medium
- **What's wrong**: The static method `_parse_bar_timestamp()` has three parsing paths: (1) Unix epoch int → UTC datetime (correct), (2) `"%Y%m%d %H:%M:%S"` string → UTC datetime (correct), (3) fallback → `datetime.now(tz=UTC)` (dangerous). If a bar's date string is neither a valid epoch nor a valid datetime string, the method silently returns the current wall-clock time instead of raising an error. This means a corrupted or unexpected date format from the gateway would result in a bar being placed at the wrong timestamp in the live cache — a silent data integrity violation.
- **Why it matters**: This is in the live reconnection gap-fill path. During gap-fill, bars recovered from `reqHistoricalData` are stitched into the live cache and re-aggregated into higher timeframes. A bar with a fabricated timestamp would corrupt the aggregation buffer, potentially causing cross-timeframe verification failures or — worse — passing silently if the fabricated timestamp happens to fall in sequence.
- **Proposed fix**: Replace the final fallback with a `ValueError` raise: `raise ValueError(f"Cannot parse bar date string: {date_str!r}")`. The caller (`_on_gap_fill_bars_recovered`) should catch and log this per-bar, discarding corrupted bars rather than silently fabricating timestamps.
- **Downstream impact**: Bars with unparseable dates would be logged and discarded instead of silently placed at wrong timestamps. This is strictly safer.
- **What the fix achieves**: Fail-fast on corrupted bar data during gap-fill, preventing silent timestamp corruption in the live cache.
- **Status**: Done

### A-022: No regex validation of `end_datetime` parameter before `reqHistoricalData` in `ResearchClient`

- **Target**: Code
- **File(s)**: `src/data/research_client.py:375-385`
- **Detected via**: Checklist pass (data_pipeline.md §2 compliance)
- **Rule violated**: `data_pipeline.md` §2 — "Validate via regex before passing to `reqHistoricalData`: `^\d{8}\s\d{2}:\d{2}:\d{2}\s(?:US/Eastern|UTC)$`"
- **Severity**: Medium
- **What's wrong**: `ResearchClient.fetch_historical_data()` accepts an `end_datetime: str` parameter and passes it directly to `self.reqHistoricalData(endDateTime=end_datetime, ...)` without any format validation. The data_pipeline.md §2 mandates regex validation before every `reqHistoricalData` call. While current callers (`HistoricalDownloader`, `GapFillCoordinator`) always construct valid strings via `strftime` or `_format_end_dt()`, the public API itself does not enforce the constraint. An empty string `""` is valid per §2 ("Empty string ONLY for current-moment queries") but also bypasses the regex.
- **Why it matters**: `ResearchClient.fetch_historical_data()` is the public API consumed by `HistoricalDownloader`, `GapFillCoordinator`, and potentially future consumers. Without validation, a misformatted date string would be sent to IBKR and silently fail or return unexpected data. The steering rule places the validation at the API boundary, not at callers.
- **Proposed fix**: Add validation at the top of `fetch_historical_data()`: accept empty string `""` as a passthrough (current-moment query), otherwise validate against the regex `r"^\d{8}\s\d{2}:\d{2}:\d{2}\s(?:US/Eastern|UTC)$"`. Raise `ValueError` on mismatch.
- **Downstream impact**: May need to verify that all existing callers pass compliant strings (they do, confirmed via review of `downloader.py` `_IBKR_DT_FORMAT` and `gap_fill.py` `_format_end_dt()`).
- **What the fix achieves**: Defensive validation at the API boundary per the steering rule.
- **Status**: Done

### A-023: `architecture.md` §3 `src/data/` file table has stale and missing entries

- **Target**: Spec — `.kiro/steering/architecture.md`
- **File(s)**: `.kiro/steering/architecture.md` §3 → `src/data/` file table
- **Detected via**: Checklist pass (project layout, comparing actual files to file table)
- **Rule violated**: `architecture.md` §3 — Module Responsibilities file table
- **Severity**: Low
- **What's wrong**: The `src/data/` file table in architecture.md has two categories of drift:

  **Stale entry (file does not exist)**:
  - `live/deduplication.py` — listed as "Reference-counted feed sharing" but this file was never created. Deduplication is built into `feed_manager.py` via `_FeedSubscription.ref_count`.

  **Missing entries (files exist but unlisted)**:
  - `historical/ingest.py` (1,179 lines) — User-sourced OHLCV data import (Feature 9B)
  - `historical/reconciliation.py` (111 lines) — Metadata reconciliation for orphaned entries
  - `live/aggregator.py` (316 lines) — `TimeframeAggregator` OHLCV fold with cross-timeframe verification
  - `live/bar_accumulator.py` (301 lines) — `BarAccumulator` tick-to-bar construction with wall-clock timers
  - `live/gap_fill.py` (377 lines) — `GapFillCoordinator` reconnection gap-fill with pacing

  Total: 1 stale entry, 5 missing entries (~2,284 lines of code undocumented in the architecture table).

- **Why it matters**: Same drift pattern as A-007, A-011, A-018. A developer or agent consulting architecture.md's `src/data/` table won't know these five files exist or that `deduplication.py` is phantom. The live data sub-package is particularly impacted — 3 of its 4 real source files (excluding `__init__.py`) are missing from the table.
- **Proposed fix**: Remove `live/deduplication.py`. Add the 5 missing files with descriptions:
  ```
  | historical/ingest.py       | User-sourced OHLCV data import — CSV/TSV/Excel parsing, validation, Parquet storage |
  | historical/reconciliation.py | Metadata reconciliation — detect and purge orphaned metadata entries |
  | live/aggregator.py         | TimeframeAggregator — multi-timeframe OHLCV fold with cross-timeframe verification |
  | live/bar_accumulator.py    | BarAccumulator — tick-to-bar construction with wall-clock aligned timers |
  | live/gap_fill.py           | GapFillCoordinator — reconnection gap-fill with 11s pacing and chunking |
  ```
- **Downstream impact**: None — documentation accuracy fix.
- **What the fix achieves**: Architecture doc matches the actual codebase for the data package.
- **Status**: Done

---

### Domain 2 — Areas Verified Clean

The following areas were systematically checked and found **fully compliant** in Domain 2:

| Area | Rule | Result |
|------|------|--------|
| Raw `print()` in data modules | tech_constraints §9 | ✅ Zero violations (grep confirmed) |
| `logging.basicConfig()` usage | product_requirements §3 | ✅ Zero violations |
| Domain logging tags | product_requirements §3 | ✅ All log calls use `extra={"domain": "[SYSTEM.DATA]"}` |
| Mutable global state | contracts §1 | ✅ All module-level state is immutable constants |
| Config `frozen=True` on data models | contracts §5 | ✅ `models.py` specs all have `strict=True` |
| Parquet schema enforcement | data_pipeline §5 | ✅ UTC DatetimeIndex, 5 float64 OHLCV cols, optional bool `synthetic` |
| 11-second pacing (historical) | data_pipeline §1 | ✅ `downloader.py` `_pace()` sleeps 11s with DEBUG log |
| 11-second pacing (live gap-fill) | data_pipeline §1 | ✅ `gap_fill.py` `asyncio.sleep(11)` (log missing, see A-020) |
| Max 6 concurrent historical requests | data_pipeline §1 | ✅ `Semaphore(6)` in `gap_fill.py` |
| Date format construction | data_pipeline §2 | ✅ `_IBKR_DT_FORMAT = "%Y%m%d %H:%M:%S UTC"` in downloader; `_format_end_dt()` in gap_fill |
| Chunking per bar size | data_pipeline §3 | ✅ `MAX_DURATION_MAP` / `DURATION_STR_MAP` used in both downloader and gap_fill |
| Gap detection and persistence | data_pipeline §4 | ✅ `data_gaps` table with `missing_bar`/`missing_session` types; gaps logged at INFO summary |
| Canonical DataFrame schema | data_pipeline §5 | ✅ 5 OHLCV float64 columns + UTC DatetimeIndex enforced at write time |
| Synthetic column handling | data_pipeline §5 | ✅ Optional, bool, absent in raw data, present after normalization |
| RequestIdDispenser usage | data_pipeline §6 | ✅ Used in `research_client.py`, `feed_manager.py`, `gap_fill.py` — no hardcoded IDs |
| LAST tick (4) for bar construction | data_pipeline §7 | ✅ `TICK_TYPE_LAST = 4` in `bar_accumulator.py` |
| Wall-clock timer bar closure | data_pipeline §10 | ✅ `call_later()` aligned to bar boundaries in `BarAccumulator` |
| Zero-volume placeholder bars | data_pipeline §10 | ✅ OHLC = prev close, volume = 0.0, `synthetic = True` |
| Cross-timeframe verification | data_pipeline §11 | ✅ `math.isclose(rel_tol=1e-10)` in `TimeframeAggregator._verify()` |
| Staleness guard (2× base interval) | data_pipeline §13 | ✅ `_staleness_check_loop()` with configurable multiplier |
| Disconnect recovery gap-fill | data_pipeline §14 | ✅ `GapFillCoordinator.fill_gaps()` with sequential processing and pacing |
| 100-feed capacity limit (CT-04) | product_requirements §4 | ✅ `_MAX_FEED_CAPACITY = 100` with `FeedCapacityError` |
| Reference-counted dedup (CT-05) | product_requirements §4 | ✅ `_FeedSubscription.ref_count` in `feed_manager.py` |
| ibapi callback signatures | data_pipeline §16 | ✅ `error()`, `historicalData()`, `historicalDataEnd()` match mandated signatures |
| No imports from gateway/execution | architecture §4 | ✅ Gateway duck-typed as `Any`; no `src.gateway` or `src.execution` imports |
| Parameterised SQL (no injection) | metadata.py | ✅ All SQL uses `?`-placeholders; zero string interpolation |
| WAL journal mode + NORMAL sync | metadata.py | ✅ Applied in `_initialise_schema()` |
| `pathlib.Path` for all paths | tech_constraints §7 | ✅ No string concatenation with separators |
| Naming conventions | architecture §8 | ✅ snake_case files, PascalCase classes, UPPER_SNAKE_CASE constants |
| Composition over inheritance | contracts §1 | ✅ All classes use constructor injection; `ResearchClient` multiple-inheritance exempted for ibapi |

---

### Domain 2 — Findings Summary

| ID | Severity | Category | Short Title |
|----|----------|----------|-------------|
| A-019 | Low | Exports | `models.py` `__all__` missing `BarSizeLiteral` |
| A-020 | Low | Logging | `gap_fill.py` pacing sleep not logged at DEBUG |
| A-021 | Medium | Data Integrity | `_parse_bar_timestamp` silent fallback to `datetime.now()` |
| A-022 | Medium | Validation | No regex validation of `end_datetime` before `reqHistoricalData` |
| A-023 | Low | Steering | architecture.md data file table: 1 stale, 5 missing entries |

**Domain 2 total: 5 findings** — 0 Critical, 2 Medium, 3 Low
**Cumulative total (A-001–A-023): 23 findings** — 0 Critical, 1 High, 10 Medium, 12 Low

---

## Domain 3: Gateway + Execution

**Date**: 2026-09-04
**Auditor**: Kiro (automated)
**Scope**: `src/gateway/` (4 files, 2,052 lines), `src/execution/` (16 files, 17,835 lines) — the SAFETY-CRITICAL live trading domain

### Domain 3 — Checklist Pass Summary

#### Prohibition Table (tech_constraints.md §9) — Domain 3 rows

| Prohibition | Scope | Result |
|-------------|-------|--------|
| Bare `except Exception` in live path | gateway, execution | ✅ Pass — all broad catches wrap best-effort logging, notification, or isolation steps with specific exception handling at the safety boundary (e.g. kill switch always proceeds regardless) |
| Naked entry orders (no brackets) | execution | ✅ Pass — `submit_signal()` routes `BracketPolicy.MANDATORY` to `_construct_bracket_order()` (SL+TP attached); `EXEMPT` only for universe strategies per §5 exemption |
| Raw uncollared MKT orders for emergencies | execution | ✅ Pass — `_build_emergency_order()` uses `MKT PRT` for STK/CASH, `LMT` with 1-2% collar for FUT/OPT. No raw `MKT` in emergency path |
| Halting entire process for single strategy failure | execution/dispatcher | ✅ Pass — `_isolate_strategy()` is surgical: pause, cancel, unsubscribe, log. Other strategies continue unaffected |
| Floating-point drawdown arithmetic | execution/risk | ✅ Pass — `DailyCircuitBreaker.evaluate()` and `KillSwitchMonitor._evaluate_drawdown()` use `Decimal` exclusively |
| Submitting orders after kill switch activation | execution, gateway | ✅ Pass — Gate 1 check, Step 10 re-check, Step 13 re-check, `_check_outbound_preconditions()` all reject when event is set |
| Auto-restarting with KILLSWITCH_{MODE} file present | live.py | Deferred to Domain 5 (entry point audit) |
| Forwarding late signals (budget violated) | execution/dispatcher | ✅ Pass — budget-exceeded signals are skipped (not forwarded to submit_signal), consecutive counter tracks violations |
| Transmitting order before audit DB persist | execution | ✅ Pass — Step 12 (write-ahead INSERT) committed before Step 14 (gateway.place_order). Crash between 12 and 14 = ID burned, no orphan |
| Reusing/recycling order IDs | gateway/order_ids | ✅ Pass — monotonic counter, `_next_id += count`, never decremented. SQLite persistence on every allocation |
| Submitting orders before boot reconciliation | execution/reconciliation | ✅ Pass — `BootReconciler` runs before dispatcher activation; kill switch checked at entry |
| Ignoring unmatched PermIds during reconciliation | execution/reconciliation | ✅ Pass — unmatched open orders → CRITICAL alert + HALT per halt_and_alert policy |
| Updating virtual ledger without broker callback | execution | ✅ Pass — `on_fill()` called only from `on_order_status()` when `fill_delta > 0` (confirmed fill) |
| Silently dropping execution events | execution | ✅ Pass — all event processing paths log on discard (queue full → WARNING, unknown order → WARNING) |
| Auto-retrying rejected orders | execution | ✅ Pass — no retry logic found; rejections logged and returned to strategy |
| Using session-scoped OrderId for cross-restart tracking | execution | ✅ Pass — `perm_id` used for all cross-restart references (virtual ledger, reconciliation, audit) |
| Shared mutable state between strategies | execution | ✅ Pass — VirtualLedger positions keyed by `(strategy_name, symbol)`, per-strategy isolation maintained |
| Skipping boot reconciliation | live.py | Deferred to Domain 5 |
| Ignoring position discrepancies | execution/reconciliation | ✅ Pass — discrepancy → CRITICAL + halt_and_alert or auto_adopt per config |
| Mutating app state from ibapi callback thread | gateway | ✅ Pass — EWrapper overrides only call `_push_event()` (janus sync_q.put), no asyncio primitives |
| Calling asyncio primitives from ibapi thread | gateway | ✅ Pass — no `asyncio.Queue.put()` or `loop.call_soon_threadsafe()` in callbacks (except kill switch scoped exception, which is not in the ibapi callback path) |
| Mutable global state | gateway, execution | ✅ Pass — all module-level state is Final/frozen (frozensets, dicts of constants, compiled regex) |
| Configuration mutation after boot | gateway, execution | ✅ Pass — config values extracted once in constructors |
| Synchronous HTTP in async context | execution | ✅ Pass — no `requests` or synchronous HTTP calls found |

#### Requirement ID Registry — Domain 3

**Gateway (GW-01–GW-11)**

| ID | Summary | Status |
|----|---------|--------|
| GW-01 | Single persistent asyncio connection | ✅ IBKRGateway manages one EClient connection with lifecycle states |
| GW-02 | Two-stage pipeline (ibapi → janus → asyncio) | ✅ `_push_event()` → `sync_q.put()` → `run_dispatcher()` → `async_q.get()` → per-consumer fan-out |
| GW-03 | Outbound: market, limit, stop orders | ✅ `_construct_bracket_order()` builds LMT parent + LMT TP + STP SL |
| GW-04 | Dual-process live/paper mode | ✅ `trading_mode` config, distinct `client_id_live`/`client_id_paper` |
| GW-05 | Auto reconnection with backoff | ✅ `_reconnection_loop()` triggered from `run_dispatcher()` |
| GW-06 | Consumer registration/deregistration | ✅ `register_consumer()`/`deregister_consumer()` with event type filtering |
| GW-07 | 50 msg/sec outbound rate limiter | ✅ `AsyncTokenBucketRateLimiter(capacity=50, refill_rate=50)` |
| GW-08 | Centralised order ID dispenser | ✅ `OrderIdDispenser` with SQLite persistence, `threading.Lock`, `seed()` from TWS |
| GW-09 | TWS daily restart survival | ✅ Reconnection loop handles `connectionClosed` callback |
| GW-10 | IBKR error code classification | ✅ `IBKR_ERROR_POLICIES` lookup table + fallback (code < 2000 → fatal, ≥ 2000 → info) |
| GW-11 | Dead-man's switch (heartbeat) | ✅ `_heartbeat_loop()` with `heartbeat_timeout_sec` from config |

**Kill Switch (KS-01–KS-05)**

| ID | Summary | Status |
|----|---------|--------|
| KS-01 | Cancel all + liquidate | ✅ `_activate()` → global cancel + `liquidate_all()` |
| KS-02 | Dashboard button trigger | ⏳ Deferred (Phase 6 dashboard not built) |
| KS-03 | Platform-conditional IPC + lockfile | ✅ `LockfileTrigger` with `.kiro/KILLSWITCH_{MODE}` per-mode naming |
| KS-04 | Auto-trigger on drawdown | ✅ `_evaluate_drawdown()` HWM comparison → `_activate()` |
| KS-05 | Gap scenario: first tick breaches | ✅ `_first_rth_check_done` flag — first evaluation triggers immediate flatten |

**Risk Management (RM-01–RM-06)**

| ID | Summary | Status |
|----|---------|--------|
| RM-01 | HWM drawdown reference | ✅ `_hwm` updated on each evaluation tick |
| RM-02 | Pre-market gap evaluation | ✅ Gap scenario check in first `_evaluate_drawdown()` call |
| RM-03 | Per-strategy position limits | ✅ Gate 5 — per-strategy notional, per-strategy contracts, global caps |
| RM-04 | Portfolio concentration (30%) | ✅ Gate 6 — symbol notional / total notional |
| RM-05 | Margin monitoring | ⏳ Not yet implemented (ExcessLiquidity monitoring deferred) |
| RM-06 | Computation budget (100ms) | ✅ `ComputationBudgetEnforcer` in dispatcher with timeframe-proportional budgets |

**Execution Manager (EM-01–EM-07)**

| ID | Summary | Status |
|----|---------|--------|
| EM-01 | Strategy-owned sizing | ✅ `target_position_size` from `SignalOutput` |
| EM-02 | Risk gate interception (truncate) | ✅ Gate 5 truncates to ceiling; other gates reject |
| EM-03 | Delta-based execution | ✅ `signed_target - current_pos.quantity` in Step 8 |
| EM-04 | Independent strategy accounting | ✅ `VirtualLedger` per `(strategy_name, symbol)` keys |
| EM-05 | Conflicting signals permitted | ✅ No cross-strategy blocking or veto logic |
| EM-06 | Order type construction | ✅ LMT, STP, MKT PRT supported |
| EM-07 | Capital reservation | ✅ Gate 7 via `CapitalReservationChecker` protocol |

**Capital Allocation (CA-01–CA-05)**

| ID | Summary | Status |
|----|---------|--------|
| CA-01 | Weighted fractional allocation | ✅ `CapitalAllocator` with per-strategy weights |
| CA-02 | Weight sum ≤ 1.0 validation | ✅ Validated in constructor with `ConfigurationError` on breach |
| CA-03 | Hard reservation (no borrowing) | ✅ `check()` method compares against allocated envelope |
| CA-04 | Available = equity × weight - exposure | ✅ Formula implemented in `get_summary()` |
| CA-05 | Dynamic rebalancing deferred | ✅ Not implemented (correctly deferred) |

**State & Reconciliation (SR-01–SR-08)**

| ID | Summary | Status |
|----|---------|--------|
| SR-01 | Position reconciliation on startup | ✅ `BootReconciler` — positions + orders |
| SR-02 | Order dedup via PermId | ✅ PermId matching in reconciliation |
| SR-03 | Discrepancy handling | ✅ `halt_and_alert` / `auto_adopt` configurable policy |
| SR-04 | PermId tracking | ✅ PermId used throughout virtual ledger and audit |
| SR-05 | Order lifecycle state machine | ✅ `on_order_status()` handles all transitions |
| SR-06 | WAL + synchronous=NORMAL | ✅ Both state.py and order_ids.py configure these pragmas |
| SR-07 | Periodic backup (5 min + on fill) | ✅ `persist_all_positions()` called on fill + periodic heartbeat |
| SR-08 | Corruption recovery | ✅ `PRAGMA integrity_check` in StatePersistence startup |

**Drift (DR-01–DR-08)**

| ID | Summary | Status |
|----|---------|--------|
| DR-01 | Dual-window tracking (30d rolling + since-inception) | ✅ Both windows implemented in `DriftMonitor` |
| DR-02 | Automated baseline retrieval from Registry DB | ✅ Reads from `strategy_registry.sqlite` |
| DR-03 | Slippage aggregate tracking | ✅ `SlippageStats` dataclass tracked per strategy |
| DR-04 | Multi-tier escalation (1.5σ→warn, 2σ→pause, 3σ→flatten) | ✅ `_SEVERITY_MAP` + sigma thresholds from config |
| DR-05 | End-of-session evaluation frequency | ✅ Configurable evaluation frequency |
| DR-06 | Drift events logged to risk_events table | ✅ `write_risk_event()` called on each escalation |
| DR-07 | Dashboard integration | ⏳ Deferred (Phase 6 dashboard not built) |
| DR-08 | `regime_context` placeholder | ✅ Documented as future use |

**Shutdown (SD-01–SD-05)**

| ID | Summary | Status |
|----|---------|--------|
| SD-01 | Pause mode | ✅ `ShutdownManager` supports pause mode |
| SD-02 | Full shutdown | ✅ Full shutdown with state persistence |
| SD-03 | Dashboard + CLI triggers | ⏳ Dashboard deferred (Phase 6) |
| SD-04 | Startup recovery via reconciliation | ✅ `BootReconciler` handles startup recovery |
| SD-05 | Timestamped state snapshot | ✅ `mark_clean_shutdown()` writes to audit DB |

**Universe Strategy (US-01–US-10)** — execution-side only

| ID | Summary | Status |
|----|---------|--------|
| US-06 | Batch delta order submission | ✅ `_submit_rebalance_orders()` with sequential submission |
| US-07 | Portfolio-level risk | ✅ `PortfolioRiskPolicy` with weight/sector limits |
| US-08 | Bracket enforcement exempted | ✅ `BracketPolicy.EXEMPT` + Gate 9 skip for universe strategies |
| US-09 | Coexists with BaseStrategy | ✅ `UniverseRebalanceScheduler` runs alongside `StrategyDispatcher` |
| US-10 | UniverseBacktestAdapter | Deferred to Domain 4 (backtest audit) |

**Strategy Lifecycle (SL-01–SL-04)**

| ID | Summary | Status |
|----|---------|--------|
| SL-01 | State persisted in live_state.sqlite | ✅ `strategy_state` table in `StatePersistence` |
| SL-02 | Transitions logged to audit DB | ✅ `strategy_transitions` table in audit.sqlite |
| SL-03 | Dashboard displays current state | ⏳ Deferred (Phase 6) |
| SL-04 | Invalid transitions rejected | ✅ `transition_state()` validates allowed transitions |

#### Hand-off Traces — Domain 3

**Hand-off #1: ibapi thread bridge (EReader → janus → asyncio → dispatcher)**

| Hop | Check | Result |
|-----|-------|--------|
| EWrapper callback → `_push_event()` | Event dict has `type` + `timestamp` keys; assertion guards | ✅ |
| `_push_event()` → `janus_queue.sync_q.put()` | Called from ibapi thread (Thread 2), thread-safe for janus sync_q | ✅ |
| `run_dispatcher()` → `janus_queue.async_q.get()` | Called from asyncio thread (Thread 3), awaits correctly | ✅ |
| Dispatcher → per-consumer `asyncio.Queue.put_nowait()` | Fans out to matching consumers by event type | ✅ |
| No `asyncio.Queue.put()` from ibapi thread | Verified: no asyncio primitives in EWrapper overrides | ✅ |
| No `loop.call_soon_threadsafe()` except kill switch | Verified: not present in normal data flow | ✅ |

**Verdict**: Clean — janus bridge pattern fully compliant with tech_constraints.md §2.

**Hand-off #2: Signal → execution pipeline**

| Hop | Check | Result |
|-----|-------|--------|
| Strategy `generate_signals()` → dict | Returns dict matching `SignalDict` schema | ✅ (Domain 1) |
| Dict → `SignalOutput.model_validate()` | Strict Pydantic validation in `submit_signal()` Step 2 | ✅ |
| `SignalOutput` → `to_execution_decimal()` for SL/TP prices | Converted at gate evaluation boundary | ✅ |
| `RiskGate.evaluate()` receives all Decimal quantities | `abs_delta`, `last_price_decimal`, `limit_price_decimal` | ⚠️ See A-024 for `limit_price_decimal` |
| `GateResult.final_quantity` as Decimal | Returned from evaluate(), used for order construction | ✅ |
| Write-ahead audit → gateway.place_order() | Step 12 commit before Step 14 transmission | ✅ |

**Verdict**: Functional but with precision boundary violation (A-024).

**Hand-off #3: Universe pipeline**

| Hop | Check | Result |
|-----|-------|--------|
| `generate_portfolio()` → `PortfolioTarget` | Validated in `UniverseRebalanceScheduler` | ✅ |
| `PortfolioTarget` → `PortfolioRiskPolicy.validate()` | Weight/sector/turnover limits enforced | ✅ |
| Delta computation → `_DeltaComputationEngine` | Current vs target position deltas computed | ✅ |
| `submit_signal()` with `bracket_policy=EXEMPT` | Gate 9 skipped, single order (no bracket) | ✅ |
| Gate 3 (no-fly) and Gate 4 (freshness) skipped | `strategy_type="universe"` triggers skip | ✅ |

**Verdict**: Clean.

**Hand-off #6: Order lifecycle → audit → virtual ledger**

| Hop | Check | Result |
|-----|-------|--------|
| `OrderIdDispenser.allocate()` → `_persist()` | ID persisted to SQLite after allocation | ✅ |
| Audit INSERT `PENDING_SUBMIT` → SQLite commit | Synchronous commit before gateway call | ✅ |
| `gateway.place_order()` → `orderStatus` callback | Callback pushes to janus → dispatcher → `on_order_status()` | ✅ |
| `on_order_status()` → audit UPDATE + `VirtualLedger.on_fill()` | Only on confirmed fill (fill_delta > 0) | ✅ |
| PermId captured on first callback | `perm_id` extracted from event and stored in audit + ledger | ✅ |

**Verdict**: Clean — write-ahead guarantee maintained.

**Hand-off #8: Kill switch propagation**

| Hop | Check | Result |
|-----|-------|--------|
| `KillSwitchMonitor._activate()` → `kill_switch_event.set()` | In-memory flag set immediately (Step 1) | ✅ |
| Risk Gate 1 checks `kill_switch_event.is_set()` | First gate in 10-gate sequence | ✅ |
| `submit_signal()` Step 10 re-checks | After risk gate, before order construction | ✅ |
| `submit_signal()` Step 13 re-checks | Between audit write and gateway call | ✅ |
| `gateway._check_outbound_preconditions()` checks | `place_order()` rejects if kill switch set | ✅ |
| `gateway.place_emergency_order()` bypasses kill switch | `_check_emergency_preconditions()` omits kill switch check | ✅ |
| `CapitalAllocator.check()` rejects if kill switch | Step 1 guard in capital check | ✅ |
| Dispatcher loops check `kill_switch_event.is_set()` | Multiple check points in all 3 dispatch modes | ✅ |
| Lockfile created → prevents auto-restart | `_create_lockfile()` → `.kiro/KILLSWITCH_{MODE}` | ✅ |

**Verdict**: Clean — kill switch flag checked at every order submission point and all major control loops.

**Hand-off #9: Fill events**

| Hop | Check | Result |
|-----|-------|--------|
| `orderStatus` callback → janus → dispatcher → `on_order_status()` | Standard event path | ✅ |
| Idempotent fill detection | `(perm_id → (filled, remaining))` tracking prevents duplicate processing | ✅ |
| Fill delta computed: `new_filled - last_known_filled` | Only positive delta triggers `VirtualLedger.on_fill()` | ✅ |
| Partial fill: updates filled portion only | `remaining_qty > 0` preserved in audit | ✅ |
| `strategy.on_fill()` called (exception-safe) | Wrapped in `except Exception` with WARNING log | ✅ |

**Verdict**: Clean.

**Hand-off #10: Drift baseline**

| Hop | Check | Result |
|-----|-------|--------|
| `DriftMonitor` reads from `strategy_registry.sqlite` | Baseline metrics loaded at initialization | ✅ |
| Metric definitions: Sharpe, Sortino, max_drawdown, etc. | Uses numpy float64 arrays (signal layer — permitted) | ✅ |
| Same metric formulas as backtest `metrics.py` | Drift module re-implements formulas locally (verified) | ✅ |
| Sigma computation uses `ddof=1` | Correct sample standard deviation | ✅ |

**Verdict**: Clean — metric definitions consistent between registry and live monitor.

#### Type Consistency Check #1 — Money/quantity (float64 vs Decimal)

| Check Point | Result |
|-------------|--------|
| `VirtualPosition` monetary fields all Decimal | ✅ `quantity`, `avg_entry_price`, `unrealized_pnl`, `realized_pnl` |
| `VirtualLedger.on_fill()` arithmetic all Decimal | ✅ FIFO cost basis, realized PnL — no float |
| `RiskGate.evaluate()` gate computations all Decimal | ✅ Gates 5-8 use Decimal throughout |
| `KillSwitchMonitor._evaluate_drawdown()` all Decimal | ✅ HWM, drawdown_pct, threshold — no float |
| `DailyCircuitBreaker.evaluate()` all Decimal | ✅ session_start - current_equity, daily_loss_limit |
| `CapitalAllocator` computations all Decimal | ✅ weight, allocated, exposure, available |
| `TickBasedEquityProvider.get_equity()` all Decimal | ✅ Sums positions using Decimal exclusively |
| `StatePersistence` converts Decimal→float for SQLite only | ✅ `float(position.unrealized_pnl)` at storage boundary |
| `StatePersistence.rehydrate_positions()` uses `to_execution_decimal()` | ✅ Converts REAL columns back via precision.py |
| `submit_signal()` boundary: float→Decimal conversion | ⚠️ See A-024 — some conversions bypass `to_execution_decimal()` |

#### Type Consistency Check #5 — Event dicts crossing janus queue

| Check Point | Result |
|-------------|--------|
| All events have `type` + `timestamp` keys | ✅ Assertion in `_push_event()` |
| `orderStatus` event: all keys match `OrderStatusEvent` model | ✅ `order_id`, `status`, `filled`, `remaining`, `avg_fill_price`, `perm_id`, `parent_id`, etc. |
| `tickPrice`/`tickSize` events: Decimal→float at boundary | ✅ `float(size)` for tickSize, `price` already float |
| `historicalData` event: `float(bar.volume)` at boundary | ✅ ibapi Decimal→float at ingestion |
| `position` event: `float(pos)` for ibapi Decimal | ✅ Consistent with other numeric conversions |
| DEBUG-mode Pydantic validation catches schema drift | ✅ `_EVENT_TYPE_TO_MODEL` dispatch table with `strict=True` models |
| `KNOWN_EVENT_TYPES` frozenset covers all pushed event types | ✅ 23 types, registration rejects unknown types |

---

### Findings

### A-024: Scattered `Decimal(str(...))` conversions on live money path bypass `to_execution_decimal()`

- **Target**: Code
- **File(s)**: `src/execution/execution.py:1026,1065,1853`, `src/execution/risk.py:1375-1378`, `src/execution/portfolio_risk.py:157-159,205-219`, `src/execution/universe_scheduler.py:188`
- **Detected via**: Grep search for `Decimal(str(` across execution modules
- **Rule violated**: `tech_constraints.md` §1 — "ALL float64→Decimal transitions route through `to_execution_decimal()` in `src/core/precision.py`" and "NEVER scatter `Decimal(str(float_val))` conversions across the codebase"
- **Severity**: Critical
- **What's wrong**: Multiple execution modules convert float values to `Decimal` via raw `Decimal(str(...))` instead of routing through `to_execution_decimal()`. Key instances on the live money path:
  - `execution.py:1026` — `Decimal(str(validated_signal.signal * validated_signal.target_position_size))` (signal→delta computation)
  - `execution.py:1065` — `Decimal(str(last_price))` (limit price default) — while line 1070 correctly uses `to_execution_decimal(last_price)` for the same value
  - `execution.py:1853` — `Decimal(str(slippage_bps))` (dry-run slippage)
  - `risk.py:1375-1378` — 4 instances converting `config.risk.*` floats to Decimal (per-strategy caps, concentration limit)
  - `portfolio_risk.py:157-159,205-219` — 6+ instances converting config floats to Decimal (weight/sector/turnover limits)
  - `universe_scheduler.py:188` — `Decimal(str(math.floor(...)))` (target share computation)
- **Why it matters**: `to_execution_decimal()` provides safety checks that raw `Decimal(str(...))` bypasses: NaN/Inf detection, subnormal float handling, negative-zero normalization, configurable rounding, and precision-loss warnings. On the live money path, a NaN or Inf value slipping through as a Decimal would produce a nonsensical order quantity or price. The steering rule exists specifically to prevent this. The fact that `execution.py` uses BOTH patterns in the same function (line 1065 raw, line 1070 compliant) indicates an inconsistency rather than a deliberate design choice.
- **Proposed fix**: Replace all `Decimal(str(value))` with `to_execution_decimal(value)` in execution modules. For config-derived values in `risk.py` and `portfolio_risk.py` constructors, convert once at construction time via `to_execution_decimal()`. The function is already imported in several of these files.
- **Downstream impact**: Potential test failures if any test passes NaN/Inf values that are currently silently converted — those tests would correctly fail under the stricter `to_execution_decimal()` checks.
- **What the fix achieves**: All float→Decimal transitions on the live money path route through the single audited function with safety checks, as the steering rule requires.
- **Status**: Done

### A-025: `gateway.py` missing module-level `__all__`

- **Target**: Code
- **File(s)**: `src/gateway/gateway.py`
- **Detected via**: Checklist pass (`__all__` exports, architecture.md §9)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Medium
- **What's wrong**: `gateway.py` (1,612 lines) defines numerous public names — `ConnectionState`, `RateLimiterProtocol`, `KNOWN_EVENT_TYPES`, `IBKRGateway`, plus 13 Pydantic event models (`BaseGatewayEvent`, `ConnectionEvent`, `ErrorEvent`, `TickPriceEvent`, `TickSizeEvent`, `OrderStatusEvent`, `OpenOrderEvent`, `PositionEvent`, `HeartbeatTimeoutEvent`, `KillSwitchEvent`, `ReconnectionEvent`, `FatalDisconnectEvent`, `ContractDetailsEvent`, `HistoricalDataEvent`, `HistoricalDataEndEvent`, `CurrentTimeEvent`, `ExecDetailsEvent`, `ExecDetailsEndEvent`, `CommissionReportEvent`) and the internal dispatch dict `_EVENT_TYPE_TO_MODEL` — but declares no `__all__`. The package `__init__.py` correctly re-exports a curated subset (4 names), but the module itself has no documented public API surface.
- **Why it matters**: Without `__all__`, `from gateway import *` would export everything including internal classes (`_ConsumerEntry`, `_SubscriptionRecord`). This is the main gateway module — its public surface should be explicitly declared.
- **Proposed fix**: Add `__all__` listing all public names (those without underscore prefix) alphabetically sorted.
- **Downstream impact**: None — additive change.
- **What the fix achieves**: Module-level `__all__` accurately reflects the full public API surface.
- **Status**: Done

### A-026: `reconciliation.py` and `state.py` missing module-level `__all__`

- **Target**: Code
- **File(s)**: `src/execution/reconciliation.py`, `src/execution/state.py`
- **Detected via**: Checklist pass (`__all__` exports, architecture.md §9)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Medium
- **What's wrong**: Two large execution modules lack `__all__`:
  - `reconciliation.py` (1,437 lines): public names include `BootReconciler`, `ReconciliationResult`, plus helper dataclasses.
  - `state.py` (2,037 lines): public name is `StatePersistence`, plus potentially `VirtualPosition`-related persistence API.
  The package `__init__.py` correctly re-exports `BootReconciler`, `ReconciliationResult`, and `StatePersistence`, but the individual modules need their own `__all__` per the architecture rule.
- **Why it matters**: Same pattern as A-008 (backtest), A-016 (indicators), A-025 (gateway). Every module needs explicit public API declaration.
- **Proposed fix**: Add `__all__` to both modules listing all public names alphabetically sorted.
- **Downstream impact**: None — additive change.
- **What the fix achieves**: Consistent `__all__` declarations across the entire `src/execution/` package.
- **Status**: Done

### A-027: `architecture.md` §3 execution file table missing 9 files (9,403 lines undocumented)

- **Target**: Spec — `.kiro/steering/architecture.md`
- **File(s)**: `.kiro/steering/architecture.md` §3 → `src/execution/` file table
- **Detected via**: Checklist pass (project layout, comparing actual files to file table)
- **Rule violated**: `architecture.md` §3 — Module Responsibilities file table
- **Severity**: Medium
- **What's wrong**: The `src/execution/` file table lists 7 entries (6 source files + `__init__.py`) but the actual package contains 16 files. Nine files are missing:

  | Missing File | Lines | Purpose |
  |-------------|-------|---------|
  | `reconciliation.py` | 1,437 | Boot reconciliation gate (SR-01–SR-05) |
  | `dispatcher.py` | 1,810 | Strategy dispatcher & computation budget (Phase 5.1) |
  | `universe_scheduler.py` | 2,213 | Universe strategy scheduling (US-*) |
  | `portfolio_risk.py` | 935 | Portfolio-level risk (Phase 8.3, US-07) |
  | `position_monitor.py` | 958 | Runtime position change monitor (Phase 9A) |
  | `position_commands.py` | 400 | Operator position management commands (Phase 9A) |
  | `ranking.py` | 993 | Entry priority ranking engine (Phase 9B) |
  | `theoretical_monitor.py` | 538 | Theoretical performance observer (Phase 9B) |
  | `_position_utils.py` | 119 | Position helper utilities |

  The table also attributes "reconciliation (SR-01–SR-05)" to `state.py`, but reconciliation is in a separate `reconciliation.py` file.

- **Why it matters**: Same drift pattern as A-007, A-018, A-023. With 9,403 lines of safety-critical execution code absent from the architecture table, a developer or agent consulting the table would miss more than half the package's actual surface area. The reconciliation misattribution could lead a reader to look for boot reconciliation logic in the wrong file.
- **Proposed fix**: Replace the execution file table with the full 16-file inventory from `audit-plan.md` §1 (which already has the correct file list with descriptions). Update the `state.py` row to remove "(SR-01–SR-05)" since reconciliation is now its own module.
- **Downstream impact**: None — documentation accuracy fix.
- **What the fix achieves**: Architecture doc matches the actual codebase for the safety-critical execution package.
- **Status**: Done

### A-028: `_construct_single_order` can produce raw uncollared MKT order when `limit_price` is None

- **Target**: Code
- **File(s)**: `src/execution/execution.py:1597`
- **Detected via**: Manual review (prohibition table check: "Raw uncollared MKT orders")
- **Rule violated**: `tech_constraints.md` §9 — "Raw uncollared `MKT` orders for emergencies" (prohibition); `execution_live.md` §5 — "Tiered Slippage Collar" (emergency orders use `MKT PRT` or aggressive LMT, never raw MKT)
- **Severity**: Low
- **What's wrong**: `_construct_single_order()` has a fallback `order.orderType = "MKT"` when `limit_price is None`. This produces a raw, uncollared market order. In current code flow, this path is **not actively triggered** — all callers (`submit_signal()`, `_submit_rebalance_orders()`) always pass a non-None `limit_price`. However, the function signature accepts `limit_price: Decimal | None`, making the raw MKT path reachable by future callers without any warning or defense.
- **Why it matters**: The prohibition table bans raw uncollared `MKT` orders. The emergency path correctly uses `MKT PRT`. A future caller of `_construct_single_order(limit_price=None)` would silently create a prohibited order type. This is a latent risk, not an active violation.
- **Proposed fix**: Either (a) change the signature to `limit_price: Decimal` (non-optional), raising `ValueError` if a caller tries to pass None, or (b) change the fallback to `MKT PRT` instead of `MKT` to match the emergency order pattern for non-limit orders.
- **Downstream impact**: None for current code (dead path). Option (a) would catch any future misuse at call time.
- **What the fix achieves**: Eliminates the latent possibility of producing a prohibited order type.
- **Status**: Done

---

### Domain 3 — Areas Verified Clean

The following areas were systematically checked and found **fully compliant** in Domain 3:

| Area | Rule | Result |
|------|------|--------|
| Janus bridge thread safety | tech_constraints §2 | ✅ `sync_q.put()` from ibapi thread, `async_q.get()` from asyncio thread; no cross-thread asyncio primitives |
| `asyncio.to_thread()` only for `EClient.connect()` | tech_constraints §2 | ✅ Single usage in `gateway.connect()` for blocking TCP handshake |
| EClient methods called from asyncio thread | tech_constraints §2 | ✅ All outbound wrappers are `async def`, called from event loop |
| No `threading.Lock` between ibapi and asyncio | tech_constraints §2 | ✅ `OrderIdDispenser` Lock is for atomic counter only (sanctioned exception) |
| No `asyncio.run_coroutine_threadsafe()` | tech_constraints §2 | ✅ Not present anywhere in gateway |
| 10-gate sequential ordering | execution_live §9 | ✅ Gates 1→10 in strict order; first failure returns immediately |
| Gate 5 is ONLY truncating gate | execution_live §9 | ✅ All other gates reject or pass |
| Gate 10 is advisory (always passes) | execution_live §9 | ✅ Logs warning but never rejects |
| Bracket children use `tif="GTC"` | execution_live §5 | ✅ `tp_order.tif = "GTC"`, `sl_order.tif = "GTC"` |
| `transmit=False` on parent + first child | execution_live §5 | ✅ `parent.transmit = False`, `tp_order.transmit = False`, `sl_order.transmit = True` |
| Emergency liquidation tiered collar | execution_live §5 | ✅ `MKT PRT` for STK/CASH, `LMT` 1-2% collar for FUT/OPT, never raw `MKT` |
| Global cancel BEFORE emergency liquidation | execution_live §3 | ✅ `liquidate_all()`: Step 1 = global cancel, Step 2 = per-position orders |
| Kill switch lockfile per-mode naming | execution_live §3 | ✅ `.kiro/KILLSWITCH_{MODE}` where MODE = trading_mode.upper() |
| Lockfile atomic creation | tech_constraints §7 | ✅ `tempfile.mkstemp()` + `os.replace()` pattern |
| Write-ahead guarantee | execution_live §6 | ✅ audit INSERT committed before gateway.place_order() |
| `threading.Lock` for OrderIdDispenser | execution_live §6 | ✅ Atomic counter with lock, persist outside lock |
| `seed()` uses `max(current, nextValidId)` | execution_live §6 | ✅ Never decrements counter |
| Freshness windows match steering | execution_live §4 | ✅ 15s/30s/90s/5m/10m/None for 1m/5m/15m/1h/4h/1d |
| No-fly zone 15:55-16:00 ET (daily exempt) | execution_live §4 | ✅ `_NO_FLY_TIMEFRAMES` excludes `"1 day"` |
| Exit orders exempt from no-fly zone | execution_live §4 | ✅ `if not is_exit_order` guard |
| Price cap 0.5% for entry limit orders | execution_live §4 | ✅ Gate 8 with `_PRICE_CAP_PCT = Decimal("0.005")` |
| WAL + synchronous=NORMAL on all SQLite DBs | tech_constraints §5 | ✅ state.py, order_ids.py, audit connections all configure these |
| `pathlib.Path` for all path construction | tech_constraints §7 | ✅ No string concatenation with separators |
| `127.0.0.1` binding | tech_constraints §7 | Dashboard deferred, but config default is `127.0.0.1` |
| Domain logging tags on all log calls | product_requirements §3 | ✅ `[SYSTEM.CORE]` for gateway, `[ORDER.MGMT]` for execution, `[STRATEGY.EXEC]` for dispatcher |
| Naming conventions | architecture §8 | ✅ snake_case files, PascalCase classes, UPPER_SNAKE_CASE constants |
| No imports from src/backtest/ | architecture §4 | ✅ lint-imports contract "execution must not import backtest" passes |
| Decimal money path integrity | tech_constraints §1 | ✅ All monetary arithmetic in VirtualLedger, RiskGate, KillSwitch, CircuitBreaker, CapitalAllocator uses Decimal (boundary violations in A-024 are at float→Decimal conversion, not in arithmetic) |
| Parameterised SQL (no injection) | state.py, order_ids.py | ✅ All SQL uses `?`-placeholders for value parameters; table names are class constants |
| Config sub-models frozen | product_requirements §2 | ✅ Config values read once, not mutated |
| `server_version` check on connect | tech_constraints §4 | ✅ `MIN_SUPPORTED_SERVER_VERSION` check in `gateway.connect()` |

---

### Domain 3 — Findings Summary

| ID | Severity | Category | Short Title |
|----|----------|----------|-------------|
| A-024 | Critical | Precision | Scattered `Decimal(str(...))` on live money path bypasses `to_execution_decimal()` |
| A-025 | Medium | Exports | `gateway.py` missing module-level `__all__` |
| A-026 | Medium | Exports | `reconciliation.py` and `state.py` missing module-level `__all__` |
| A-027 | Medium | Steering | architecture.md execution file table missing 9 files |
| A-028 | Low | Safety | `_construct_single_order` latent raw MKT order path |

**Domain 3 total: 5 findings** — 1 Critical, 3 Medium, 1 Low
**Cumulative total (A-001–A-028): 28 findings** — 1 Critical, 1 High, 13 Medium, 13 Low

---

## Domain 4: Backtest

**Date**: 2026-09-04
**Auditor**: Kiro (automated)
**Scope**: `src/backtest/` (21 files, 21,327 lines) — parameter sweep, metrics, evaluation pipeline, reporting, Monte Carlo, walk-forward, portfolio simulator, trade analysis, correlation, sensitivity, stress testing, adhoc builder, universe adapter, Zipline bundle/engine, research pipeline orchestrator

### Domain 4 — Checklist Pass Summary

#### Prohibition Table (tech_constraints.md §9) — Domain 4 rows

| Prohibition | Scope | Result |
|-------------|-------|--------|
| Raw `print()` statements | backtest | ✅ Pass — zero occurrences |
| Friction-free backtest evaluation | backtest | ✅ Pass — all engines apply slippage+commission from config; `ZeroSharpeEvaluator` pre-gates post-friction Sharpe ≤ 0 |
| Deleting failed strategies | backtest/evaluation.py | ✅ Pass — `DiscardEngine.archive_strategy()` uses `shutil.move()` to `.failed_strategies/`, never deletes. Companion `_metadata.json` written with full audit trail |
| Lookahead bias | backtest | ✅ Pass for default `NEXT_OPEN` fill model — signals at bar close, fills at next bar's open. `SAME_CLOSE` fill model is opt-in and documented (see A-031 for steering gap) |
| Mutable global state | backtest | ✅ Pass — all module-level state is immutable (`dict` type annotations on `_DOMAIN` dicts are const at runtime; `EVALUATOR_REGISTRY`, `METRIC_REGISTRY`, `METRIC_POLARITY` are populated once at import time and never mutated) |
| Configuration mutation after boot | backtest | ✅ Pass — config values read once in constructors, stored as private attributes |
| Cross-boundary imports (live↔backtest) | backtest | ✅ Pass — zero imports from `src.gateway` or `src.execution` (grep confirmed); lint-imports contract "backtest must not import gateway or execution" passes |
| Inheritance depth > 2 | backtest | ✅ Pass — max depth 1 (ABC→concrete for evaluators; Pydantic BaseModel→subclass exempt) |
| Multiple inheritance (internal classes) | backtest | ✅ Pass — zero instances |
| Global singletons for stateful services | backtest | ✅ Pass — all engines instantiated via constructor injection |
| Unseeded RNG in signal logic | backtest (monte_carlo) | ✅ Pass — `np.random.default_rng(random_seed)` with explicit seed parameter (line 1188) |
| Banned API usage (eval, exec, subprocess) | backtest | ✅ Pass — zero violations (reference in `trade_analysis.py` docstring is documentation only, not usage) |

#### Requirement ID Registry — Domain 4

| ID | Summary | Status |
|----|---------|--------|
| BT-02 | Parameter sweep (grid/random) | ✅ Implemented — `parameter_sweep.py` (`SweepConfig`, `ParameterSpace`, `build_param_grid`) + `vectorbt_screener.py` (`SweepEngine`) |
| BT-03 | Metrics: Sharpe, Sortino, max DD, Calmar, win rate, profit factor | ✅ Implemented — `metrics.py` `METRIC_REGISTRY` with 20 functions + `MetricsCalculator` |
| BT-04 | Multi-asset portfolio backtests | ✅ Implemented — `zipline_portfolio_engine.py` (`ZiplinePortfolioEngine`) + `portfolio_simulator.py` (`PortfolioSimulator`) |
| BT-05 | Configurable slippage/transaction costs | ✅ Implemented — `VectorbtAdapter` reads `config.backtest.transaction_costs` and `default_slippage_bps`; `PortfolioSimulator._compute_commission()` and `._apply_slippage()` per config |
| BT-06 | (Reserved — ID retired) | ✅ Documented |
| BT-07 | Mandatory IS/OOS temporal split (70/30) | ✅ Implemented — `vectorbt_screener.py` temporal split; `oos_split_ratio` configurable (default 0.3) |
| BT-08 | Walk-forward optimisation | ✅ Implemented — `walk_forward.py` `WalkForwardAnalyzer` with sliding IS/OOS windows, parameter drift tracking, stability scoring |
| BF-01 | Zipline bundle ingest from Parquet | ✅ Implemented — `zipline_bundle_ingest.py` `ZiplineBundleIngest.ingest()` with atomic staging |
| BF-02 | Bundle refresh on new data | ✅ Implemented — `ZiplineBundleIngest.ingest()` rebuilds bundle from current Parquet data |
| RP-01 | Sensitivity analysis | ✅ Implemented — `sensitivity.py` `SensitivityAnalyzer` with cliff detection, stability scoring, parameter corridors |
| RP-02 | Markdown report output | ✅ Implemented — `reporting.py` `ReportGenerator` produces Markdown with equity curves and underwater charts |
| RP-03 | Action conclusion: Test Further vs Discard | ✅ Implemented — `evaluation.py` `EvaluationPipeline` with OR-gate composition, `DiscardEngine` archival protocol |
| SV-01 | Dedicated SQLite at strategy_registry_db | ✅ Implemented — used by `evaluation.py`, `pipeline.py`, `zipline_portfolio_engine.py` |
| SV-02 | Fields: name, source hash, timestamp, LLM, metrics, status | ✅ Implemented — `_init_registry_db()` in `zipline_portfolio_engine.py` creates table with all fields |
| SV-03 | Duplicate detection by source hash | ✅ Implemented — `_persist_strategy()` checks existing hash |
| SV-04 | CLI query interface | Deferred to Domain 5 (CLI audit — `src/cli/research/commands.py`) |
| SV-05 | Promotion flag for live approval | ✅ Implemented — `update_strategy_registry()` sets status to `evaluated`/`discarded` |
| US-10 | UniverseBacktestAdapter | ✅ Implemented — `universe_adapter.py` with IS/OOS split, turnover computation, portfolio simulation |

#### Evaluation Framework — contracts.md §8 Compliance

| Check | Result |
|-------|--------|
| `AbstractStrategyEvaluator` ABC with `metric_name` property + `evaluate()` method | ✅ Exact interface match |
| `SharpeRatioEvaluator`: IS→OOS degradation ratio > threshold (default 0.35) | ✅ Compliant — configurable threshold via constructor |
| `MaxDrawdownEvaluator`: OOS DD > threshold × IS DD (default 1.5) | ✅ Compliant — configurable threshold via constructor |
| OR-gate composition: ANY evaluator True → discard | ✅ `_run_evaluator_chain()` uses `first_discard_metric is not None` |
| Active evaluators from `config.yaml → backtest.evaluation_metrics` | ✅ Pipeline reads config, validates against `EVALUATOR_REGISTRY` |
| Per-evaluator results logged (WARNING fail, INFO pass) | ✅ Compliant |
| All evaluation results included in discard metadata | ✅ `DiscardMetadata` model captures full evaluator results dict |
| Discard protocol: move `.py` to `.failed_strategies/` (NEVER delete) | ✅ `DiscardEngine.archive_strategy()` uses `shutil.move()` |
| Companion `{name}_metadata.json` with audit trail | ✅ Written via `DiscardMetadata.model_dump_json()` |
| `.failed_strategies/` in `.gitignore` | ✅ Not checked here (Domain 5 config audit scope) |

#### Friction Fidelity — contracts.md §9 Compliance

| Check | Result |
|-------|--------|
| Commission applied to EVERY simulated trade (IS and OOS) | ✅ All engines apply commission: `VectorbtAdapter` via `fees=commission_rate`, `PortfolioSimulator._compute_commission()`, `_numpy_fallback.simulate_portfolio()` via `commission_per_share` param |
| Slippage as adverse price movement (BUY at price + slippage, SELL at price - slippage) | ✅ All engines: `VectorbtAdapter` via `slippage=bps/10000`, `PortfolioSimulator._apply_slippage()`, `_numpy_fallback._apply_slippage()`, `universe_adapter.apply_slippage()` |
| Minimum commission floor enforced | ✅ `VectorbtAdapter(commission_minimum=...)` passed from config; `PortfolioSimulator._compute_commission()` reads `tc.minimum` |
| All metrics computed AFTER friction | ✅ Equity curves and trade PnLs include friction costs before metrics computation |
| Pre-evaluation gate: post-friction Sharpe ≤ 0 → immediate discard | ✅ `ZeroSharpeEvaluator` discards when `oos_sharpe <= 0`, NaN, or None — runs first in evaluator chain |
| Total friction cost logged in backtest reports | ✅ `PortfolioSimulator` records per-trade `commission` and `slippage_cost` in `SIMULATION_TRADE_DTYPE` |
| Default costs from config.yaml | ✅ All engines read `config.backtest.transaction_costs` and `default_slippage_bps` |

#### Import Isolation — architecture.md §4

| Check | Result |
|-------|--------|
| No imports from `src.gateway` | ✅ Zero matches (grep confirmed) |
| No imports from `src.execution` | ✅ Zero matches (grep confirmed) |
| No imports from `src.live` (legacy path) | ✅ Zero matches (grep confirmed) |
| lint-imports contract "backtest must not import gateway or execution" | ✅ KEPT (baseline result) |

#### `__all__` Exports — architecture.md §9

| Module | `__all__` present? | Complete? |
|--------|--------------------|-----------|
| `__init__.py` | ✅ Yes (99 names) | ✅ Matches all imports |
| `_numpy_fallback.py` | ✅ Yes (2 names) | ✅ Complete |
| `_types.py` | N/A (internal module, `_` prefix) | N/A |
| `adhoc_builder.py` | ✅ Yes (10 names) | ✅ Complete |
| `correlation.py` | ✅ Yes (6 names) | ✅ Complete |
| `evaluation.py` | ✅ Yes (13 names) | ✅ Complete |
| `metrics.py` | ✅ Yes (26 names) | ✅ Complete |
| `monte_carlo.py` | ✅ Yes (4 names) | ✅ Complete |
| `parameter_sweep.py` | ✅ Yes (19 names) | ✅ Complete |
| `pipeline.py` | ✅ Yes (7 names) | ✅ Complete |
| `portfolio_simulator.py` | ✅ Yes (17 names) | ⚠️ Missing 2 — see A-030 |
| `reporting.py` | ✅ Yes (2 names) | ✅ Complete |
| `sensitivity.py` | ✅ Yes (7 names) | ✅ Complete |
| `sizing_rules.py` | ✅ Yes (7 names) | ✅ Complete |
| `stress_test.py` | ✅ Yes (7 names) | ✅ Complete |
| `trade_analysis.py` | ✅ Yes (10 names) | ✅ Complete |
| `universe_adapter.py` | ✅ Yes (7 names) | ✅ Complete |
| `vectorbt_screener.py` | ✅ Yes (7 names) | ✅ Complete |
| `walk_forward.py` | ✅ Yes (4 names) | ✅ Complete |
| `zipline_bundle_ingest.py` | ✅ Yes (1 name) | ✅ Complete |
| `zipline_portfolio_engine.py` | ✅ Yes (8 names) | ✅ Complete |

**20/20 applicable modules have `__all__`** (up from ~8/20 in prior audit; A-008/A-010 fixes applied). 1 module has incomplete `__all__` (A-030).

#### Type Consistency Check #7 — Timestamps (Domain 4 modules)

| Module | Check | Result |
|--------|-------|--------|
| `vectorbt_screener.py` | `datetime.now(tz=UTC)` for timestamps | ✅ UTC-aware |
| `zipline_portfolio_engine.py` | Registry timestamps use `datetime.now(tz=UTC).isoformat()` | ✅ UTC-aware |
| `evaluation.py` | `discard_timestamp` passed as ISO string from callers | ✅ UTC-aware (callers use `datetime.now(tz=UTC)`) |
| `pipeline.py` | `datetime.now(tz=UTC)` for run timestamps | ✅ UTC-aware |
| `monte_carlo.py` | `datetime.now(tz=UTC).isoformat()` for started/completed timestamps | ✅ UTC-aware |
| `walk_forward.py` | `datetime.now(tz=UTC).isoformat()` for timestamps | ✅ UTC-aware |
| `portfolio_simulator.py` | `datetime.now(tz=UTC).isoformat()` for run timestamps | ✅ UTC-aware |
| `trade_analysis.py` | `datetime.now(tz=UTC).isoformat()` for timestamps | ✅ UTC-aware |
| `stress_test.py` | `datetime.now(tz=UTC).isoformat()` for timestamps | ✅ UTC-aware |
| `correlation.py` | No timestamps in output models — correlations are atemporal | ✅ N/A |
| `sensitivity.py` | No timestamps in output models | ✅ N/A |

---

### Findings

### A-029: `architecture.md` §3 backtest file table missing 5 Phase 9B files (5,597 lines undocumented)

- **Target**: Spec — `.kiro/steering/architecture.md`
- **File(s)**: `.kiro/steering/architecture.md` §3 → `src/backtest/` file table
- **Detected via**: Checklist pass (project layout, comparing actual 21-file inventory to file table)
- **Rule violated**: `architecture.md` §3 — Module Responsibilities file table
- **Severity**: Low
- **What's wrong**: The `src/backtest/` file table in architecture.md lists 16 entries but the actual package contains 21 files. Five files added during Phase 9B are missing:

  | Missing File | Lines | Purpose |
  |-------------|-------|---------|
  | `monte_carlo.py` | 1,480 | Monte Carlo trade/equity simulation with ruin probability |
  | `walk_forward.py` | 1,473 | Walk-forward optimization with sliding IS/OOS windows (BT-08) |
  | `portfolio_simulator.py` | 1,920 | RealTest-inspired bar-by-bar portfolio simulation with ranking |
  | `trade_analysis.py` | 1,116 | MAE/MFE trade excursion analysis with entry-factor tagging |
  | `universe_adapter.py` | 608 | Universe strategy backtest adapter with turnover tracking (US-10) |

  Total: 5,597 lines of code undocumented in the architecture table.

- **Why it matters**: Same drift pattern as A-007, A-018, A-023, A-027. A developer or agent consulting architecture.md's backtest table won't know these five files exist. The walk-forward and portfolio simulator are major engines referenced by `pipeline.py` and CLI commands.
- **Proposed fix**: Add the 5 missing files to the `src/backtest/` table with descriptions matching the module docstrings.
- **Downstream impact**: None — documentation accuracy fix.
- **What the fix achieves**: Architecture doc matches the actual codebase for the backtest package.
- **Status**: Done

### A-030: `portfolio_simulator.py` `__all__` missing `compute_stop_price` and `compute_target_price` public functions

- **Target**: Code
- **File(s)**: `src/backtest/portfolio_simulator.py:1832,1854`
- **Detected via**: Checklist pass (`__all__` exports, architecture.md §9)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Low
- **What's wrong**: `portfolio_simulator.py` declares `__all__` with 17 names but omits two public module-level functions: `compute_stop_price(side, entry_price, exit_stop, atr_value)` (line 1832) and `compute_target_price(side, entry_price, exit_limit, atr_value)` (line 1854). Both are public (no underscore prefix) and serve as documented entry-point utilities for computing stop-loss and profit-target prices from `ExitStopConfig`/`ExitLimitConfig` models.
- **Why it matters**: Without `__all__` coverage, these functions aren't part of the documented public API surface. Consumers discovering the module via `__all__` wouldn't know they exist.
- **Proposed fix**: Add `"compute_stop_price"` and `"compute_target_price"` to `portfolio_simulator.py`'s `__all__` list (alphabetically sorted).
- **Downstream impact**: None — additive change.
- **What the fix achieves**: Module `__all__` accurately reflects all public names.
- **Status**: Done

### A-031: `data_pipeline.md` §12 lookahead prevention rule not updated for `SAME_CLOSE` fill model

- **Target**: Spec — `.kiro/steering/data_pipeline.md`
- **File(s)**: `.kiro/steering/data_pipeline.md` §12, `src/backtest/portfolio_simulator.py:1444-1448`, `src/backtest/pipeline.py:1145-1150`
- **Detected via**: Cross-reference between steering rule and Feature 9.9 (execution-timing-choice) implementation
- **Rule violated**: `data_pipeline.md` §12 — "Backtest fills at NEXT bar's open (not same bar's close)" (blanket prohibition)
- **Severity**: Medium
- **What's wrong**: `data_pipeline.md` §12 states "Backtest fills at NEXT bar's open (not same bar's close)" as a hard rule under "Lookahead Prevention." However, Feature 9.9 (execution-timing-choice) deliberately introduced a `SAME_CLOSE` fill model as an opt-in alternative in `portfolio_simulator.py` (`fill_model: Literal["NEXT_OPEN", "SAME_CLOSE", "LIMIT"] = "NEXT_OPEN"`) and in `pipeline.py` (close-fill simulation path for SAME_CLOSE candidates). The default remains `NEXT_OPEN` and the `SAME_CLOSE` mode is clearly documented as producing close-price fills. The `zipline_portfolio_engine.py` even warns when a strategy has `SAME_CLOSE` timing since Zipline always fills at next-open. The steering rule has not been updated to acknowledge this deliberate extension.
- **Why it matters**: A reader following `data_pipeline.md` §12 literally would conclude that the `SAME_CLOSE` code path is a violation. The steering file is ground truth for agents, and this discrepancy creates friction when working on features that interact with fill models. The code is correct per its own spec; the steering rule is stale.
- **Proposed fix**: Update `data_pipeline.md` §12 to acknowledge the configurable fill model:
  ```
  Default: fills at NEXT bar's open (not same bar's close).
  Exception: `SAME_CLOSE` fill model (opt-in via SimulationConfig.fill_model
  or pipeline --execution-timing) fills at the signal bar's close price with
  slippage. Users should be aware this introduces look-ahead when signals are
  computed from the same bar's close. NEXT_OPEN remains the recommended default
  for unbiased backtesting.
  ```
- **Downstream impact**: None — documentation accuracy fix. No code changes needed.
- **What the fix achieves**: Steering rule reflects the actual configurable fill model architecture introduced in Feature 9.9.
- **Status**: Done

### A-032: `product_requirements.md` §3 domain tag table incomplete for backtest modules

- **Target**: Spec — `.kiro/steering/product_requirements.md`
- **File(s)**: `.kiro/steering/product_requirements.md` §3 → Domain Tags table
- **Detected via**: Cross-reference between domain tag table and actual `_DOMAIN` usage across 13 backtest modules
- **Rule violated**: `product_requirements.md` §3 — Domain Tags table should be exhaustive
- **Severity**: Low
- **What's wrong**: The `[SYSTEM.DATA]` row in the domain tags table lists only `src/data/*`, `src/backtest/zipline_bundle_ingest.py`, and `src/backtest/metrics.py` as source modules. However, 13 backtest modules use `[SYSTEM.DATA]` as their domain tag: `adhoc_builder.py`, `correlation.py`, `evaluation.py`, `monte_carlo.py`, `pipeline.py`, `reporting.py`, `sensitivity.py`, `stress_test.py`, `trade_analysis.py`, `universe_adapter.py`, `vectorbt_screener.py`, `walk_forward.py`, and `zipline_bundle_ingest.py` (already listed). Only 2 of 13 are documented in the table.
- **Why it matters**: The domain tag table is the authoritative map for log filtering and monitoring. An operator setting up log routing based on this table would not know that `[SYSTEM.DATA]` captures evaluation pipeline events, Monte Carlo runs, or correlation analysis output. The table was written when only 2 backtest modules existed and has not been expanded as the package grew to 21 files.
- **Proposed fix**: Replace the `[SYSTEM.DATA]` row's source modules with: `| [SYSTEM.DATA] | src/data/*, src/backtest/* |` — covering the entire backtest package. Alternatively, list each file explicitly if fine-grained routing is desired.
- **Downstream impact**: None — documentation accuracy fix. No code changes needed (code already uses the correct tag).
- **What the fix achieves**: Domain tag table matches actual log emission sources.
- **Status**: Done

---

### Domain 4 — Areas Verified Clean

The following areas were systematically checked and found **fully compliant** in Domain 4:

| Area | Rule | Result |
|------|------|--------|
| Raw `print()` in backtest modules | tech_constraints §9 | ✅ Zero violations (grep confirmed) |
| Import isolation (no gateway/execution imports) | architecture §4 | ✅ Zero violations (grep + lint-imports confirmed) |
| No imports from `src.live` (legacy path) | architecture §4 | ✅ Zero violations |
| Mutable global state | contracts §1 | ✅ All module-level state is immutable constants |
| Inheritance depth > 2 (internal) | contracts §1 | ✅ Max depth 1; Pydantic exempt |
| Multiple inheritance (internal) | contracts §1 | ✅ Zero instances |
| Global singletons for stateful services | contracts §1 | ✅ All engines use constructor injection |
| Banned API (eval, exec, subprocess, os.system) | tech_constraints §3 | ✅ Zero violations in executable code |
| Random seeding | contracts §7 | ✅ Monte Carlo uses `np.random.default_rng(random_seed)` |
| AbstractStrategyEvaluator interface | contracts §8 | ✅ Exact ABC match with `metric_name` + `evaluate()` |
| OR-gate evaluation composition | contracts §8 | ✅ Any evaluator True → discard |
| Discard protocol (move, never delete) | contracts §8 | ✅ `shutil.move()` + metadata JSON |
| Pre-evaluation Sharpe gate (≤0 → discard) | contracts §9 | ✅ `ZeroSharpeEvaluator` runs first |
| Commission + slippage on ALL simulated trades | contracts §9 | ✅ Applied in all 4 simulation engines |
| Minimum commission floor | contracts §9 | ✅ Enforced via config `tc.minimum` |
| All metrics computed AFTER friction | contracts §9 | ✅ Equity curves include friction before metrics |
| Default fill model is NEXT_OPEN | data_pipeline §12 | ✅ Default is `"NEXT_OPEN"` in all engines |
| UTC-aware timestamps throughout | data_pipeline §5 | ✅ All `datetime.now(tz=UTC)` — no naive timestamps |
| Domain logging tags on all log calls | product_requirements §3 | ✅ All 13 modules with loggers use `[SYSTEM.DATA]` |
| Naming conventions | architecture §8 | ✅ snake_case files, PascalCase classes, UPPER_SNAKE_CASE constants |
| `pathlib.Path` for all path construction | tech_constraints §7 | ✅ No string concatenation with path separators |
| Parameterised SQL (no injection) | evaluation.py, pipeline.py | ✅ All SQL uses `?`-placeholders |
| WAL journal mode on registry DB access | evaluation.py | ✅ `PRAGMA journal_mode=WAL` in `update_strategy_registry()` |
| Config sub-models read once, not mutated | product_requirements §2 | ✅ Config extracted in constructors |
| Walk-forward optimization (BT-08) | product_requirements §4 | ✅ Now implemented via `walk_forward.py` (was deferred in prior audit) |
| Pydantic frozen models for result objects | contracts §5 | ✅ All result models have `frozen=True` |
| No `except Exception` in live path | tech_constraints §9 | N/A — backtest is research path; broad catches acceptable for resilience |

---

### Domain 4 — Findings Summary

| ID | Severity | Category | Short Title |
|----|----------|----------|-------------|
| A-029 | Low | Steering | architecture.md backtest file table missing 5 Phase 9B files |
| A-030 | Low | Exports | `portfolio_simulator.py` `__all__` missing 2 public functions |
| A-031 | Medium | Steering | `data_pipeline.md` §12 not updated for `SAME_CLOSE` fill model |
| A-032 | Low | Steering | `product_requirements.md` §3 domain tag table incomplete for backtest |

**Domain 4 total: 4 findings** — 0 Critical, 1 Medium, 3 Low
**Cumulative total (A-001–A-032): 32 findings** — 1 Critical, 1 High, 14 Medium, 16 Low

---

## Domain 5: CLI + Dashboard + Entry Points + Cross-Cutting

**Date**: 2026-09-04
**Auditor**: Kiro (automated)
**Scope**: `src/cli/` (4 files, 4,332 lines), `src/dashboard/` (2 files, 97 lines), `research.py` (49 lines), `live.py` (464 lines), `diagnose_streaming.py` (119 lines), `config/` directory (3 files). Project layout verification (architecture.md §2), naming conventions (§8), entry point isolation (§1), config hand-off #7, prohibition table residual sweep.

### Domain 5 — Checklist Pass Summary

#### Prohibition Table (tech_constraints.md §9) — Domain 5 rows

| Prohibition | Scope | Result |
|-------------|-------|--------|
| Raw `print()` statements | cli, dashboard, entry points | ⚠️ Fail — see A-034 |
| Bare `except Exception` in live path | live.py | ✅ Pass — broad catches in `_run_gateway()` are best-effort teardown/logging wrapping unrelated to order flow |
| Mutable global state | cli, dashboard | ✅ Pass — all module-level state is immutable (dicts used as constants, compiled regex) |
| Configuration mutation after boot | cli, dashboard | ✅ Pass — config read once via `load_and_validate_config()`, never mutated |
| Synchronous HTTP in async context | live.py | ✅ Pass — `httpx.AsyncClient` used for CLI subcommands; no `requests` module |
| Unvalidated data crossing trust boundaries | dashboard | ✅ Pass — `ReduceRequestBody` uses `strict=True` Pydantic; path params validated via regex |
| Auto-restarting with KILLSWITCH_{MODE} file present | live.py | ✅ Pass — `_check_kill_switch()` checks lockfile before `_run_gateway()`; CLI subcommands also check |
| Skipping boot reconciliation | live.py | ✅ Pass — `BootReconciler.run()` called before dispatcher activation; FAILED result → `sys.exit(1)` |
| Cross-boundary imports (live↔backtest) | live.py, research.py | ⚠️ Partial — see A-033 |
| Direct socket construction | cli, dashboard | ✅ Pass — no socket imports or construction |
| Inheritance depth > 2 | cli, dashboard | ✅ Pass — no deep hierarchies |
| Multiple inheritance (internal classes) | cli, dashboard | ✅ Pass — zero instances |
| Global singletons for stateful services | cli, dashboard | ✅ Pass — zero instances |
| Blocking event loop during reconnection | live.py | ✅ Pass — reconnection handled by gateway's own async backoff loop |

#### Entry Point Isolation (architecture.md §1)

| Rule | Entry Point | Result |
|------|-------------|--------|
| research.py MUST NOT import from `src/gateway/` | research.py | ✅ Pass — delegates to `src.cli.research.commands.main()`, no gateway imports |
| research.py MUST NOT import from `src/execution/` | research.py → commands.py | ⚠️ Fail — see A-033 |
| live.py MUST NOT import from `src/backtest/` | live.py | ✅ Pass — zero backtest imports (grep confirmed) |
| live.py MUST NOT run parameter sweeps | live.py | ✅ Pass — no sweep invocations |

#### Project Layout (architecture.md §2)

| Check | Result |
|-------|--------|
| `src/` packages match mandated layout | ✅ 9 packages present: core, strategy, indicators, backtest, data, gateway, execution, dashboard, cli. `notifications` missing (Phase 6 unbuilt — correct). |
| `tests/` mirrors `src/` | ✅ `tests/unit/` has dirs for all 9 packages |
| `config/` directory | ✅ Contains `config.yaml`, `.env.example`, plus `config_dry_run.yaml.example` (not in layout but legitimate) |
| Entry points at root only | ⚠️ Fail — see A-035 for `diagnose_streaming.py` |
| No ad-hoc utility files at root | ⚠️ Fail — see A-035, A-040 |
| `uv.lock` present | ✅ Present |
| `pyproject.toml` present | ✅ Present |

#### Naming Conventions (architecture.md §8) — Full `src/` sweep

| Convention | Result |
|------------|--------|
| Files/modules: `snake_case` | ✅ All 89 src files use snake_case |
| Classes: `PascalCase` | ✅ All classes use PascalCase |
| Functions/methods: `snake_case` | ✅ Compliant |
| Constants: `UPPER_SNAKE_CASE` | ✅ Compliant (module-level constants, enums, frozen sets) |
| No `utils.py` or `helpers.py` | ✅ None found |
| Abstract bases prefixed with `Base` | ✅ `BaseStrategy`, `BaseUniverseStrategy` |

#### `__all__` Exports (architecture.md §9) — Domain 5 modules

| Module | `__all__` present? | Complete? |
|--------|--------------------|-----------|
| `src/cli/__init__.py` | ✅ Yes (16 names) | ✅ Matches imports |
| `src/cli/shared.py` | ❌ No | ⚠️ See A-036 |
| `src/cli/research/__init__.py` | ✅ Yes (15 names) | ✅ Matches imports |
| `src/cli/research/commands.py` | ❌ No | ⚠️ See A-036 |
| `src/dashboard/__init__.py` | ❌ No | ⚠️ See A-037 |
| `src/dashboard/position_routes.py` | ❌ No | ⚠️ See A-036 |

#### Hand-off #7 — Config → consuming modules

| Check | Result |
|-------|--------|
| `config.yaml` sections match `SystemConfig` fields | ⚠️ 5 sections in SystemConfig not in config.yaml — see A-039 |
| All config.yaml values parseable by `SystemConfig` | ✅ All mandated §2 sections present with correct types |
| Config values read with same type everywhere consumed | ✅ Spot-checked: `risk.*` read as float/str consistently; `ibkr.*` read as int/str consistently |
| Decimal-sensitive risk thresholds not loaded as float | ✅ Risk thresholds converted at consumption via `to_execution_decimal()` (A-024 notwithstanding) |
| `config.yaml` matches `product_requirements.md` §2 schema | ⚠️ Schema drift — see A-039 |
| `config_dry_run.yaml.example` has all mandated sections | ✅ All sections present, `trading_mode: "dry_run"`, distinct DB paths |

#### Type Consistency Check #6 — Config values

| Config Path | Consumed By | Type Consistency |
|-------------|-------------|-----------------|
| `ibkr.trading_mode` | gateway, risk, live.py | ✅ str everywhere |
| `ibkr.port` / `ibkr.host` | gateway, live.py | ✅ int / str everywhere |
| `risk.kill_switch_max_drawdown_pct` | risk.py | ✅ float → Decimal via `to_execution_decimal()` |
| `risk.daily_loss_limit_usd` | risk.py | ✅ float → Decimal at consumption |
| `storage.live_state_db` | live.py, state.py, order_ids.py | ✅ str → `Path()` at each site |
| `monitoring.api_port` | live.py | ✅ int used directly for uvicorn port |
| `strategy.computation_time_budget_ms` | dispatcher.py | ✅ int → float (ms÷1000) for timeout |
| `data.base_bar_interval` | feed_manager.py, aggregator.py | ✅ str parsed consistently |

#### Type Consistency Check #7 — Timestamps (Domain 5 modules)

| Module | Check | Result |
|--------|-------|--------|
| `src/cli/shared.py` | `_parse_date()` returns `datetime(tzinfo=UTC)` | ✅ UTC-aware |
| `src/cli/research/commands.py` | `datetime.now(tz=UTC)` for all timestamps | ✅ UTC-aware |
| `src/dashboard/position_routes.py` | No timestamps in request/response models | ✅ N/A |
| `live.py` | No timestamp construction in entry point code | ✅ N/A |

---

### Findings

### A-033: `src/cli/research/commands.py` imports from `src.execution` — research entry point isolation violation

- **Target**: Code
- **File(s)**: `src/cli/research/commands.py:2967,3167`
- **Detected via**: Grep search for cross-boundary imports + architecture.md §1 review
- **Rule violated**: `architecture.md` §1 — "`research.py` MUST NOT … import from `src/gateway/` or `src/execution/`"
- **Severity**: Medium
- **What's wrong**: `commands.py` contains two runtime imports of `from src.execution.theoretical_monitor import TheoreticalPerformanceMonitor` — one in the `--finalize` codepath (line 2967) and one in `_auto_repair_stale_cycles()` (line 3167). Since `research.py` delegates all logic to `src.cli.research.commands`, these imports are functionally equivalent to `research.py` importing from `src.execution/`. Both are inside function bodies (deferred, not module-level) and the code comments describe them as "Architectural exception: documented in Feature 8.4 design". However, no "Feature 8.4" exists in the build order, the architecture.md rule makes no exception, and no `import-linter` contract enforces `src/cli/` isolation from `src/execution/`.
- **Why it matters**: The isolation rule prevents the research entry point from coupling to live execution infrastructure. `TheoreticalPerformanceMonitor` reads from `live_state.sqlite` — the same DB the live process owns. While the access is read-only and offline, the import creates a structural dependency that the architecture explicitly prohibits. A future change to `TheoreticalPerformanceMonitor` could break the research CLI.
- **Proposed fix**: Either (a) move `finalize_cycle_pnl()` and stale-cycle detection into a shared module (e.g., `src/core/` or `src/data/`) that both entry points can import, or (b) formally document the exception in `architecture.md` §1 and add an `import-linter` contract for `src/cli/` with a scoped exclusion. Option (a) is architecturally cleaner.
- **Downstream impact**: None for current behavior — the import already works. The fix is a refactoring.
- **What the fix achieves**: Restores compliance with the entry point isolation rule or formally documents the exception.
- **Status**: Done

### A-034: Extensive `print()` usage across CLI modules and `live.py` violates prohibition table

- **Target**: Code
- **File(s)**: `src/cli/shared.py` (11 calls in `_print_pipeline_summary`), `src/cli/research/commands.py` (80+ calls in display functions and error paths), `live.py` (8 calls in `_run_cli_command` and pre-logging bootstrap)
- **Detected via**: Grep search for `print(` across Domain 5 files
- **Rule violated**: `product_requirements.md` §3 — "No `print()`. All output via `logging` framework"; `tech_constraints.md` §9 — "Raw `print()` statements — All code"
- **Severity**: Low
- **What's wrong**: The CLI modules use `print()` extensively for user-facing terminal output: formatted result tables, progress summaries, error messages, and backtest results. These were moved from `research.py` (project root, outside `src/`) into `src/cli/` during Feature 4.1, bringing them under the prohibition scope. In `live.py`, `_run_cli_command()` uses `print()` for flatten/reduce CLI feedback, and `main()` uses it for a pre-logging-setup fatal error message.
- **Why it matters**: The prohibition is stated as applying to "All code" with no CLI exception. However, the intent conflicts with practical CLI requirements — structured JSON logging to a file is not a substitute for formatted terminal tables in a user-facing CLI tool. The `live.py` pre-logging bootstrap `print()` is a genuine necessity (logging isn't configured yet at that point).
- **Proposed fix**: Two options: (a) Update `product_requirements.md` §3 and `tech_constraints.md` §9 to add a scoped exception: "CLI display functions in `src/cli/` and entry point pre-logging bootstrap messages are exempt from the print() prohibition." (b) Replace all `print()` in `src/cli/` with a thin wrapper that writes to a `cli_output` logger configured with a `StreamHandler(sys.stdout)` using a `%(message)s` format — this satisfies the letter of the rule while preserving terminal output. The `live.py` pre-logging print should be documented as an accepted bootstrap exception.
- **Downstream impact**: Option (b) would require updating ~100 call sites. Option (a) is a steering rule update only.
- **What the fix achieves**: Resolves the tension between the blanket prohibition and CLI requirements.
- **Status**: Done

### A-035: `diagnose_streaming.py` at project root violates layout rules and multiple prohibitions

- **Target**: Code
- **File(s)**: `diagnose_streaming.py` (119 lines, git-tracked)
- **Detected via**: Checklist pass (project layout, architecture.md §2)
- **Rule violated**: `architecture.md` §2 — "No ad-hoc utility files at project root. All code lives under `src/`." Also: multiple inheritance (line 34: `class DiagApp(EWrapper, EClient)` — non-exempt internal class), global mutable state (`_log_file = None` + `global _log_file`), raw `print()` throughout, no logging framework usage, no domain tags.
- **Severity**: Low
- **What's wrong**: `diagnose_streaming.py` is a standalone diagnostic script that connects directly to TWS, subscribes to AAPL market data for 60 seconds, and logs all callbacks. It uses `print()` for all output, uses multiple inheritance for its ibapi wrapper, uses `global` for a mutable file handle, and is git-tracked at the project root. Its output file `streaming_diagnosis.txt` is also tracked.
- **Why it matters**: As a development/debugging tool it has value, but its placement at root and coding style violate several steering rules. It sets a precedent for ad-hoc scripts bypassing the project structure.
- **Proposed fix**: Either (a) move to a `tools/` or `scripts/` directory (requires adding that directory to the layout as an approved exception), or (b) add it to `.gitignore` and document it as an untracked development utility. The prohibition violations (print, global, multiple inheritance) are acceptable in a diagnostic tool not part of the production system — but it should not be in the git-tracked root.
- **Downstream impact**: None — the script is standalone and not imported by any production code.
- **What the fix achieves**: Project root conforms to the mandated layout.
- **Status**: Done

### A-036: CLI and dashboard modules missing module-level `__all__`

- **Target**: Code
- **File(s)**: `src/cli/shared.py`, `src/cli/research/commands.py`, `src/dashboard/position_routes.py`
- **Detected via**: Checklist pass (`__all__` exports, architecture.md §9)
- **Rule violated**: `architecture.md` §9 — "Module-level `__all__` MUST list every public name in that module"
- **Severity**: Medium
- **What's wrong**: Three modules lack `__all__` entirely:
  - `shared.py` (247 lines): 16 public names (constants + utility functions). The package `__init__.py` re-exports them, but the module itself has no `__all__`.
  - `commands.py` (4,005 lines): The largest source file in the project. Contains `main`, `_build_parser`, 15+ `_cmd_*` handlers, 10+ `_print_*` display helpers, and several utility functions. No `__all__` declares which are public.
  - `position_routes.py` (94 lines): 4 public names (`ReduceRequestBody`, `PositionCommandResponse`, `create_position_app`, plus constants). No `__all__`.
- **Why it matters**: Same pattern as A-008, A-016, A-025, A-026. Every module needs explicit public API declaration per the architecture rule.
- **Proposed fix**: Add `__all__` to each module listing all public names (non-underscore-prefixed) alphabetically sorted. For `commands.py`, the underscore-prefixed names that are re-exported by the package `__init__.py` should be evaluated — if they are part of the package's intended API, they should be listed.
- **Downstream impact**: None — additive change.
- **What the fix achieves**: Consistent `__all__` declarations across the entire `src/cli/` and `src/dashboard/` packages.
- **Status**: Done

### A-037: `src/dashboard/__init__.py` missing `__all__` — required package export declaration

- **Target**: Code
- **File(s)**: `src/dashboard/__init__.py` (3 lines — docstring only, no imports, no `__all__`)
- **Detected via**: Checklist pass (`__all__` exports, architecture.md §9)
- **Rule violated**: `architecture.md` §9 — "Required in `__init__.py` of: `src/core/`, `src/strategy/`, `src/indicators/`, `src/gateway/`, `src/execution/`, `src/data/`"
- **Severity**: Low
- **What's wrong**: `src/dashboard/__init__.py` contains only a docstring — no imports and no `__all__`. The architecture.md §9 rule lists 6 specific packages requiring `__init__.py` `__all__`. Dashboard is NOT in this list (neither is `src/cli/`). However, the dashboard package does have a public API (`create_position_app` from `position_routes.py`) that `live.py` consumes. The `__init__.py` doesn't re-export it, forcing `live.py` to import directly from the submodule.
- **Why it matters**: Minor — the direct submodule import in `live.py` works fine. The finding is flagged for completeness since all other packages with public APIs have `__init__.py` re-exports.
- **Proposed fix**: Add `from src.dashboard.position_routes import create_position_app` and `__all__ = ["create_position_app"]` to `dashboard/__init__.py`. Update the architecture.md §9 list to include `src/dashboard/` and `src/cli/`.
- **Downstream impact**: None — existing direct imports continue to work; the re-export is additive.
- **What the fix achieves**: Dashboard package follows the same pattern as all other packages.
- **Status**: Done

### A-038: `live.py` accesses private attributes of `IBKRGateway` and `ShutdownManager`

- **Target**: Code
- **File(s)**: `live.py:219-220,451`
- **Detected via**: Manual review (contracts.md §1 encapsulation check)
- **Rule violated**: `contracts.md` §1 — "NEVER access private attributes (`_`-prefixed) from outside the owning class"
- **Severity**: Medium
- **What's wrong**: `live.py` accesses two private attributes from outside their owning classes:
  1. `gateway._next_valid_order_id` (line 219) — reads the private int to seed the `OrderIdDispenser`. `IBKRGateway` has no public property exposing this value.
  2. `shutdown_manager._dispatcher_task = sd_task` (line 451) — **mutates** a private attribute of `ShutdownManager`. The constructor accepts `dispatcher_task=None` and the boot sequence overwrites it after the `TaskGroup` creates the actual task.
  The second case is especially concerning: external mutation of a private attribute bypasses any invariant checks the owning class might enforce.
- **Why it matters**: Both patterns create tight coupling between `live.py` and the internal implementation of these classes. If either class renames or restructures its private state, `live.py` breaks silently. The mutation case could also introduce subtle bugs if `ShutdownManager` ever adds logic to its `_dispatcher_task` setter.
- **Proposed fix**: (1) Add a public `@property` to `IBKRGateway`: `def next_valid_order_id(self) -> int | None: return self._next_valid_order_id`. (2) Add a public setter method to `ShutdownManager`: `def set_dispatcher_task(self, task: asyncio.Task[None]) -> None: self._dispatcher_task = task`. Both are minimal, preserve encapsulation, and document the public API contract.
- **Downstream impact**: None — the proposed additions are purely additive.
- **What the fix achieves**: All private attribute access goes through public API, per the encapsulation rule.
- **Status**: Done

### A-039: `product_requirements.md` §2 config schema missing 5 sections present in `SystemConfig`

- **Target**: Spec — `.kiro/steering/product_requirements.md`
- **File(s)**: `.kiro/steering/product_requirements.md` §2, `src/core/config.py:1022-1049`
- **Detected via**: Hand-off #7 trace (config → consuming modules)
- **Rule violated**: `product_requirements.md` §2 — Configuration Schema (should document all config sections)
- **Severity**: Medium
- **What's wrong**: `SystemConfig` in `config.py` has 18 top-level config sections, but `product_requirements.md` §2 documents only 13. Five sections added in Phases 3, 8, and 9 are missing from the mandated schema:
  - `stress_test` (StressTestConfig) — Phase 3, cross-dataset stress testing thresholds and scenarios
  - `pipeline` (PipelineConfig) — Phase 3, research pipeline orchestration settings
  - `correlation` (CorrelationConfig) — Phase 3, correlation & portfolio fit analysis
  - `monitoring` (MonitoringConfig) — Phase 9A, position monitoring and API port
  - `ranking` (RankingConfig) — Phase 9B, entry priority ranking configuration

  Additionally, `config.yaml` does not include any of these 5 sections — they rely entirely on Pydantic defaults. This means a developer reading `config.yaml` wouldn't know these features are configurable.

  Two individual fields are also missing from the §2 schema:
  - `risk.initial_equity_usd` (float, default 100,000) — used by `TickBasedEquityProvider` in live.py
  - `ibkr.client_id_dry_run` (int, default 3) — used by dry-run mode config
- **Why it matters**: `product_requirements.md` §2 is the authoritative config schema. When agents or developers add new config consumers, they consult this schema to understand available fields. Missing sections create discovery friction and risk duplicate or conflicting implementations.
- **Proposed fix**: Add the 5 missing sections to `product_requirements.md` §2 with their fields and defaults. Add `risk.initial_equity_usd` and `ibkr.client_id_dry_run` to their respective sections. Optionally add commented-out stubs for these 5 sections to `config.yaml` to make the full configuration surface visible.
- **Downstream impact**: None — documentation accuracy fix. All defaults work correctly in code.
- **What the fix achieves**: Config schema matches the actual `SystemConfig` model.
- **Status**: Done

### A-040: Multiple git-tracked files and directories at project root violate mandated layout

- **Target**: Code
- **File(s)**: `diagnose_streaming.py`, `streaming_diagnosis.txt`, `live_test_results_v8.txt`, `live_test_results_v9.txt`, `Project Thoughts.txt`, `fake_output/`, `semantic-review/`
- **Detected via**: Checklist pass (project layout, architecture.md §2 + `git ls-files`)
- **Rule violated**: `architecture.md` §2 — "No ad-hoc utility files at project root. All code lives under `src/`." and "Follow this layout exactly. New directories require architectural review."
- **Severity**: Low
- **What's wrong**: Seven git-tracked items at the project root are not in the mandated layout:
  - `diagnose_streaming.py` — ad-hoc diagnostic script (also see A-035)
  - `streaming_diagnosis.txt` — output of the diagnostic script
  - `live_test_results_v8.txt`, `live_test_results_v9.txt` — transient TWS test output
  - `Project Thoughts.txt` — development notes
  - `fake_output/` — directory with mock report artifacts
  - `semantic-review/` — directory with code review documents

  The `.gitignore` has commented-out entries for `live_test_results*.txt` and `streaming_diagnosis.txt` (suggesting intent to ignore them but not followed through).
- **Why it matters**: Clutters the project root and sets precedent for ad-hoc file placement. Prior finding A-006 flagged `test_output/`, `live_test_output/`, and `vectorbt-master/` as extra directories — those are gitignored. These new items are **git-tracked**, making the violation more significant.
- **Proposed fix**: (1) Add all transient output files to `.gitignore` (uncomment the existing entries, add new ones). (2) Move `semantic-review/` contents to `.kiro/` or a docs directory. (3) Remove `Project Thoughts.txt` from tracking (personal notes). (4) Remove `fake_output/` from tracking (test artifacts). (5) Handle `diagnose_streaming.py` per A-035.
- **Downstream impact**: None — these files are not imported or consumed by production code.
- **What the fix achieves**: Project root conforms to the mandated layout with only approved files tracked.
- **Status**: Done

### A-041: `architecture.md` §3 missing `src/cli/` file table and `src/cli/` absent from §4 isolation rules

- **Target**: Spec — `.kiro/steering/architecture.md`
- **File(s)**: `.kiro/steering/architecture.md` §3, §4
- **Detected via**: Checklist pass (project layout, comparing actual packages to file tables)
- **Rule violated**: `architecture.md` §3 — Module Responsibilities file table completeness; §4 — Cross-Contamination Prevention table completeness
- **Severity**: Medium
- **What's wrong**: Three issues:
  1. **§3 — No file table for `src/cli/`**: The `src/cli/` package (4 files, 4,332 lines) has no entry in the Module Responsibilities section. It is the 3rd-largest CLI-facing codebase and the extraction target of Feature 4.1 (Layer 0).
  2. **§4 — `src/cli/` absent from Cross-Contamination table**: The table lists isolation rules for 6 packages (core, strategy, indicators, gateway, execution, backtest) but does not mention `src/cli/`. Since `research.py` delegates to `src/cli/research/`, the research entry point's isolation rule ("MUST NOT import from src/gateway/ or src/execution/") should logically extend to `src/cli/research/`. Without this, the violation in A-033 has no formal enforcement.
  3. **§2 — Layout tree shows `cli/` as "(planned)"**: The `src/cli/` line in the layout tree says "CLI command handlers shared by research.py and live.py (planned)" — but the package is fully built (4 files, 4,332 lines).

- **Why it matters**: Same drift pattern as A-018, A-023, A-027, A-029. Without a file table, developers and agents don't know the CLI module structure. Without an isolation rule, the research CLI can silently accumulate execution imports (as demonstrated by A-033). The `import-linter` baseline confirms no contract exists for `src/cli/`.
- **Proposed fix**:
  (a) Add `src/cli/` file table:
  ```
  | File | Responsibility |
  |------|---------------|
  | `__init__.py` | Package exports — re-exports shared utilities |
  | `shared.py` | Shared CLI utilities — date parsing, validation, pipeline construction |
  | `research/__init__.py` | Research subpackage exports |
  | `research/commands.py` | All research CLI command handlers, display helpers, argument parser |
  ```
  (b) Add `src/cli/research/` to the Cross-Contamination table: "`src/cli/research/` CANNOT Import From: `src/gateway/`, `src/execution/`".
  (c) Add an `import-linter` contract: `cli.research must not import gateway or execution`.
  (d) Remove "(planned)" from the layout tree entry.
- **Downstream impact**: The new import-linter contract would catch A-033 in CI.
- **What the fix achieves**: Architecture doc and CI enforcement cover the CLI package.
- **Status**: Done

---

### Domain 5 — Areas Verified Clean

The following areas were systematically checked and found **fully compliant** in Domain 5:

| Area | Rule | Result |
|------|------|--------|
| Dashboard bound to `127.0.0.1` | tech_constraints §7 | ✅ `uvicorn.Config(host="127.0.0.1")` in live.py |
| Dashboard no direct order submission | architecture §3 | ✅ Delegates to `PositionCommandHandler` (execution layer) via DI |
| Dashboard no backtest imports | architecture §4 | ✅ lint-imports contract "dashboard must not import backtest" passes |
| Dashboard Pydantic validation | contracts §5 | ✅ `ReduceRequestBody(strict=True)` + path param regex validation |
| research.py no gateway imports | architecture §1 | ✅ Zero `src.gateway` imports in research.py or commands.py |
| live.py no backtest imports | architecture §1 | ✅ Zero `src.backtest` imports (grep confirmed) |
| live.py kill switch lockfile check | tech_constraints §9 | ✅ `_check_kill_switch()` before `_run_gateway()` |
| live.py boot reconciliation | execution_live §8 | ✅ `BootReconciler.run()` called; FAILED → `sys.exit(1)` |
| live.py signal handlers | execution_live §3 | ✅ `shutdown_manager.register_signal_handlers()` for SIGINT/SIGTERM |
| live.py structured concurrency | tech_constraints §2 | ✅ `asyncio.TaskGroup` for all background tasks |
| live.py rate limiter from config | tech_constraints §2 | ✅ `capacity=config.ibkr.outbound_msg_rate_limit` |
| config.yaml all §2 mandated sections | product_requirements §2 | ✅ All 13 original sections present with correct types/defaults |
| config.yaml secrets not in source | tech_constraints §7 | ✅ Env vars via `python-dotenv`; `LLM_API_KEY` and `TELEGRAM_BOT_TOKEN` in .env only |
| `.env.example` template | architecture §7 | ✅ Contains `DATA_DIR`, `LLM_API_KEY`, `TELEGRAM_BOT_TOKEN` |
| `config_dry_run.yaml.example` | Feature 9A spec | ✅ Distinct `trading_mode`, DB paths, and client_id |
| CLI domain logging tags | product_requirements §3 | ✅ All logger calls use `extra=_DOMAIN` with `[SYSTEM.DATA]` |
| Dashboard domain logging tag | product_requirements §3 | ✅ Uses `[ORDER.MGMT]` per domain tag table |
| CLI `pathlib.Path` usage | tech_constraints §7 | ✅ All path construction via `Path()` |
| Config `frozen=True` on all sub-models | product_requirements §2 | ✅ All 18 config sub-models have `frozen=True` |
| Naming conventions | architecture §8 | ✅ snake_case files, PascalCase classes, UPPER_SNAKE_CASE constants throughout |
| No `utils.py` / `helpers.py` | architecture §8 | ✅ None found in any `src/` package |
| `uv.lock` present | tech_constraints §4 | ✅ Present at project root |
| Platform-portable paths | tech_constraints §7 | ✅ `pathlib.Path` throughout, no hardcoded OS separators |
| Dual-process config support | architecture §1 | ✅ `config_dry_run.yaml.example` with distinct client_id and DB paths |
| `sys.exit(1)` on config failure | contracts §5 | ✅ Both entry points fail-fast before any socket |

---

### Domain 5 — Findings Summary

| ID | Severity | Category | Short Title |
|----|----------|----------|-------------|
| A-033 | Medium | Architecture | `commands.py` imports from `src.execution` (research isolation violation) |
| A-034 | Low | Prohibition | Extensive `print()` usage in CLI modules and `live.py` |
| A-035 | Low | Layout | `diagnose_streaming.py` at root violates layout + multiple rules |
| A-036 | Medium | Exports | 3 CLI/dashboard modules missing module-level `__all__` |
| A-037 | Low | Exports | `dashboard/__init__.py` missing `__all__` |
| A-038 | Medium | Encapsulation | `live.py` accesses private attributes of gateway and shutdown manager |
| A-039 | Medium | Steering | `product_requirements.md` §2 config schema missing 5 sections |
| A-040 | Low | Layout | Multiple git-tracked root files/dirs not in mandated layout |
| A-041 | Medium | Steering | `architecture.md` §3-4 missing `src/cli/` file table and isolation rules |

**Domain 5 total: 9 findings** — 0 Critical, 5 Medium, 4 Low
**Cumulative total (A-001–A-041): 41 findings** — 1 Critical, 1 High, 19 Medium, 20 Low

---

## Findings Summary — All Findings (A-001–A-041)

| ID | Severity | Category | Short Title | Domain | Status |
|----|----------|----------|-------------|--------|--------|
| A-001 | High | Tooling | import-linter not installed/configured | Infra | Done |
| A-002 | Medium | Tooling | Ruff banned-api denylist incomplete | Infra | Done |
| A-003 | Low | Tooling | Ruff format violations (13 files) | Infra | Done |
| A-004 | Medium | Coverage | Data ingestion at 93%, required 100% | Infra | Done |
| A-005 | Low | Layout | Missing uv.lock, .env.example at root | Infra | Done |
| A-006 | Low | Layout | Extra root directories (test artifacts) | Infra | Done |
| A-007 | Low | Steering | models.py not in architecture.md file table | D2 | Done |
| A-008 | Medium | Exports | 3 backtest modules missing `__all__` entirely | D4 | Done |
| A-009 | Medium | Exports | config.py `__all__` omits 17 sub-models | D1 | Done |
| A-010 | Medium | Exports | Additional backtest modules missing/incomplete `__all__` | D4 | Done |
| A-011 | Low | Steering | mock_generator.py listed but doesn't exist | D2 | Done |
| A-012 | Low | Deps | mypy not in dev dependencies | Infra | Done |
| A-013 | Medium | Architecture | context.py TYPE_CHECKING imports from gateway (DAG violation) | D1 | Open |
| A-014 | Medium | Pydantic | BarRecord + contract models missing `strict=True` | D1 | Open |
| A-015 | Low | Exports | validation_gate.py `__all__` missing Violation, ViolationSeverity | D1 | Open |
| A-016 | Medium | Exports | 3 indicator modules missing module-level `__all__` | D1 | Open |
| A-017 | Low | Exports | base.py `__all__` missing VALID_TIMEFRAMES | D1 | Open |
| A-018 | Low | Steering | architecture.md core file table missing context.py, ranking.py | D1 | Open |
| A-019 | Low | Exports | models.py `__all__` missing BarSizeLiteral | D2 | Open |
| A-020 | Low | Logging | gap_fill.py pacing sleep not logged at DEBUG | D2 | Open |
| A-021 | Medium | Data Integrity | `_parse_bar_timestamp` silent fallback to `datetime.now()` | D2 | Open |
| A-022 | Medium | Validation | No regex validation of `end_datetime` before `reqHistoricalData` | D2 | Open |
| A-023 | Low | Steering | architecture.md data file table: 1 stale, 5 missing entries | D2 | Open |
| A-024 | Critical | Precision | Scattered `Decimal(str(...))` on live money path bypasses `to_execution_decimal()` | D3 | Open |
| A-025 | Medium | Exports | gateway.py missing module-level `__all__` | D3 | Open |
| A-026 | Medium | Exports | reconciliation.py and state.py missing module-level `__all__` | D3 | Open |
| A-027 | Medium | Steering | architecture.md execution file table missing 9 files | D3 | Open |
| A-028 | Low | Safety | `_construct_single_order` latent raw MKT order path | D3 | Open |
| A-029 | Low | Steering | architecture.md backtest file table missing 5 Phase 9B files | D4 | Open |
| A-030 | Low | Exports | portfolio_simulator.py `__all__` missing 2 public functions | D4 | Open |
| A-031 | Medium | Steering | data_pipeline.md §12 not updated for SAME_CLOSE fill model | D4 | Open |
| A-032 | Low | Steering | product_requirements.md §3 domain tag table incomplete | D4 | Open |
| A-033 | Medium | Architecture | commands.py imports from src.execution (research isolation violation) | D5 | Open |
| A-034 | Low | Prohibition | Extensive print() usage in CLI modules and live.py | D5 | Open |
| A-035 | Low | Layout | diagnose_streaming.py at root violates layout + multiple rules | D5 | Open |
| A-036 | Medium | Exports | 3 CLI/dashboard modules missing module-level `__all__` | D5 | Open |
| A-037 | Low | Exports | dashboard/__init__.py missing `__all__` | D5 | Open |
| A-038 | Medium | Encapsulation | live.py accesses private attributes of gateway and shutdown manager | D5 | Open |
| A-039 | Medium | Steering | product_requirements.md §2 config schema missing 5 sections | D5 | Open |
| A-040 | Low | Layout | Multiple git-tracked root files/dirs not in mandated layout | D5 | Open |
| A-041 | Medium | Steering | architecture.md §3-4 missing src/cli/ file table and isolation rules | D5 | Open |

### Severity Breakdown

| Severity | Done | Open | Total |
|----------|------|------|-------|
| Critical | 0 | 1 | 1 |
| High | 1 | 0 | 1 |
| Medium | 5 | 14 | 19 |
| Low | 6 | 14 | 20 |
| **Total** | **12** | **29** | **41** |

### Category Breakdown

| Category | Count | Key Findings |
|----------|-------|-------------|
| Exports (`__all__`) | 12 | A-008–A-010 (Done), A-015–A-017, A-019, A-025–A-026, A-030, A-036–A-037 |
| Steering (doc accuracy) | 10 | A-007, A-011 (Done), A-018, A-023, A-027, A-029, A-031–A-032, A-039, A-041 |
| Architecture (isolation) | 2 | A-013, A-033 |
| Layout (project root) | 4 | A-005–A-006 (Done), A-035, A-040 |
| Tooling | 3 | A-001–A-003 (Done) |
| Precision | 1 | A-024 (Critical) |
| Data Integrity | 1 | A-021 |
| Validation | 1 | A-022 |
| Pydantic | 1 | A-014 |
| Encapsulation | 1 | A-038 |
| Safety | 1 | A-028 |
| Prohibition | 1 | A-034 |
| Logging | 1 | A-020 |
| Coverage | 1 | A-004 (Done) |
| Dependencies | 1 | A-012 (Done) |

### Priority Recommendations

1. **Fix immediately (Critical)**: A-024 — Scattered `Decimal(str())` on live money path. Replace all with `to_execution_decimal()`. Safety-critical.
2. **Fix before live deployment (Medium — safety-adjacent)**: A-014 (strict=True on trust boundary models), A-021 (silent timestamp fallback), A-022 (date format validation), A-038 (private attribute access).
3. **Fix in batch (Medium — exports)**: A-016, A-025, A-026, A-036 — mechanical `__all__` additions. Single PR.
4. **Fix in batch (Low–Medium — steering docs)**: A-018, A-023, A-027, A-029, A-041 — architecture.md file table updates. Single PR.
5. **Architectural decisions needed**: A-013 (context.py DAG), A-033 (research CLI isolation), A-034 (print prohibition vs CLI needs), A-031 (SAME_CLOSE steering update).
6. **Housekeeping**: A-035, A-040 (project root cleanup), A-015, A-017, A-019, A-020, A-028, A-029, A-030, A-032, A-037.

