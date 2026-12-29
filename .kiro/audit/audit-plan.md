# Track A Compliance Audit — Plan (Steps 1b–1e)

**Date**: 2026-09-04
**Scope**: Full repository re-audit. Prior findings A-001–A-012 (all Done). New findings start at A-013.
**Completed Phases**: 1–5, 8, 9A, 9B
**Unbuilt Phases**: 6 (Operator Interface), 7 (AI Generation)

---

## 1. Module Inventory

### Source Code by Package

| Package | Files | Lines | Build Status |
|---------|-------|-------|-------------|
| **core** | 12 | 2,341 | Fully built (Phases 1, 4, 8, 9) |
| **strategy** | 7 | 2,282 | Fully built (Phases 1, 8) |
| **indicators** | 4 | 1,637 | Fully built (Phase 1) |
| **backtest** | 21 | 21,327 | Fully built (Phase 3, 9B) |
| **data** | 19 | 8,975 | Fully built (Phases 2, 4) |
| **gateway** | 4 | 2,052 | Fully built (Phase 4) |
| **execution** | 16 | 17,835 | Fully built (Phases 4–5, 8, 9A) |
| **dashboard** | 2 | 97 | Minimal (position routes, Phase 9A) |
| **cli** | 4 | 4,332 | Built (research commands) |
| **notifications** | 0 | 0 | NOT BUILT (Phase 6) |
| **TOTAL** | **89** | **~60,878** | |

Entry points: `research.py` (49 lines), `live.py` (464 lines)
Root-level extra: `diagnose_streaming.py` (119 lines)

### Detailed File Inventory

#### `src/core/` (12 files, 2,341 lines)
| File | Lines | Purpose |
|------|-------|---------|
| `__init__.py` | 45 | Package exports |
| `bar.py` | 25 | BarRecord frozen Pydantic model |
| `config.py` | 999 | SystemConfig, sub-models, YAML loading |
| `const.py` | 220 | System-wide constants, enums |
| `context.py` | 45 | LiveContext dataclass |
| `contracts.py` | 125 | Unified contract models (CT-01) |
| `errors.py` | 372 | Exception hierarchy, IBKR error classification |
| `logging.py` | 165 | Structured logger setup |
| `precision.py` | 89 | to_execution_decimal, numeric boundary |
| `ranking.py` | 215 | Ranking utilities |
| `request_ids.py` | 28 | Thread-safe request ID dispenser |
| `types.py` | 13 | Shared type aliases |

#### `src/strategy/` (7 files, 2,282 lines)
| File | Lines | Purpose |
|------|-------|---------|
| `__init__.py` | 49 | Package exports |
| `base.py` | 121 | BaseStrategy ABC |
| `base_universe.py` | 245 | BaseUniverseStrategy ABC |
| `implementations/rsi_mean_reversion.py` | 78 | Example strategy |
| `implementations/sma_crossover.py` | 77 | Example strategy |
| `models.py` | 169 | SignalOutput, PortfolioTarget, SignalDict |
| `validation_gate.py` | 1,543 | VG-01–VG-05 validation |

#### `src/indicators/` (4 files, 1,637 lines)
| File | Lines | Purpose |
|------|-------|---------|
| `__init__.py` | 41 | Package exports |
| `adapter.py` | 106 | DataFrameAdapter |
| `core.py` | 1,328 | SMA, EMA, RSI, MACD, BBands, ATR, ADX, etc. |
| `custom.py` | 162 | User-defined indicators |

#### `src/data/` (19 files, 8,975 lines)
| File | Lines | Sub-package |
|------|-------|-------------|
| `__init__.py` | 16 | (root) |
| `research_client.py` | 693 | (root) |
| `historical/__init__.py` | 60 | historical |
| `historical/download_service.py` | 516 | historical |
| `historical/downloader.py` | 1,009 | historical |
| `historical/ingest.py` | 1,179 | historical |
| `historical/market_hours.py` | 299 | historical |
| `historical/metadata.py` | 1,199 | historical |
| `historical/models.py` | 340 | historical |
| `historical/normalizer.py` | 688 | historical |
| `historical/parquet_store.py` | 399 | historical |
| `historical/progress.py` | 58 | historical |
| `historical/reconciliation.py` | 111 | historical |
| `historical/resolver.py` | 455 | historical |
| `live/__init__.py` | 17 | live |
| `live/aggregator.py` | 316 | live |
| `live/bar_accumulator.py` | 301 | live |
| `live/feed_manager.py` | 942 | live |
| `live/gap_fill.py` | 377 | live |

#### `src/gateway/` (4 files, 2,052 lines)
| File | Lines | Purpose |
|------|-------|---------|
| `__init__.py` | 21 | Package exports |
| `gateway.py` | 1,612 | IBKRGateway — TWS connection, janus bridge |
| `order_ids.py` | 251 | OrderIdDispenser |
| `rate_limiter.py` | 168 | Token-bucket rate limiter |

#### `src/execution/` (16 files, 17,835 lines)
| File | Lines | Purpose |
|------|-------|---------|
| `__init__.py` | 125 | Package exports |
| `_position_utils.py` | 119 | Position helper utilities |
| `capital.py` | 224 | CapitalAllocator (CA-01–CA-05) |
| `dispatcher.py` | 1,810 | StrategyDispatcher (Phase 5.1) |
| `drift.py` | 1,396 | DriftMonitor (DR-01–DR-08) |
| `execution.py` | 2,268 | ExecutionManager, VirtualLedger |
| `portfolio_risk.py` | 935 | Portfolio-level risk (Phase 8.3) |
| `position_commands.py` | 400 | Position command handler (Phase 9A) |
| `position_monitor.py` | 958 | Position change monitor (Phase 9A) |
| `ranking.py` | 993 | Ranking engine |
| `reconciliation.py` | 1,437 | Boot reconciliation (SR-01–SR-05) |
| `risk.py` | 1,464 | RiskGate, KillSwitch, CircuitBreaker |
| `shutdown.py` | 918 | ShutdownManager (SD-01–SD-05) |
| `state.py` | 2,037 | StatePersistence (SR-06–SR-08) |
| `theoretical_monitor.py` | 538 | Theoretical performance monitor |
| `universe_scheduler.py` | 2,213 | Universe strategy scheduling (US-*) |

#### `src/backtest/` (21 files, 21,327 lines)
| File | Lines | Purpose |
|------|-------|---------|
| `__init__.py` | 248 | Package exports |
| `_numpy_fallback.py` | 313 | NumPy-only portfolio fallback |
| `_types.py` | 40 | Internal type aliases |
| `adhoc_builder.py` | 1,166 | Declarative single-pass backtest |
| `correlation.py` | 1,608 | Benchmark/strategy correlation |
| `evaluation.py` | 914 | Polymorphic evaluation pipeline |
| `metrics.py` | 749 | Sharpe, Sortino, Calmar, etc. |
| `monte_carlo.py` | 1,480 | Monte Carlo simulation |
| `parameter_sweep.py` | 439 | Grid/random search engine |
| `pipeline.py` | 2,373 | Research pipeline orchestrator |
| `portfolio_simulator.py` | 1,920 | RealTest-inspired portfolio simulator |
| `reporting.py` | 967 | Markdown report generation |
| `sensitivity.py` | 1,221 | Parameter sensitivity analysis |
| `sizing_rules.py` | 92 | Position sizing rule models |
| `stress_test.py` | 1,079 | Cross-dataset stress testing |
| `trade_analysis.py` | 1,116 | MAE/MFE trade analysis |
| `universe_adapter.py` | 608 | Universe backtest adapter |
| `vectorbt_screener.py` | 1,179 | Vectorized screening |
| `walk_forward.py` | 1,473 | Walk-forward analysis |
| `zipline_bundle_ingest.py` | 931 | Zipline bundle ingestion |
| `zipline_portfolio_engine.py` | 1,411 | Zipline portfolio simulation |

#### `src/cli/` (4 files, 4,332 lines)
| File | Lines | Purpose |
|------|-------|---------|
| `__init__.py` | 41 | Package exports |
| `shared.py` | 247 | Shared CLI utilities |
| `research/__init__.py` | 39 | Research subpackage |
| `research/commands.py` | 4,005 | All research CLI commands |

#### `src/dashboard/` (2 files, 97 lines)
| File | Lines | Purpose |
|------|-------|---------|
| `__init__.py` | 3 | Package exports |
| `position_routes.py` | 94 | FastAPI position management routes |

---

## 2. Specs Inventory

42 feature spec directories under `.kiro/specs/`, ALL with complete triplets (requirements.md, design.md, tasks.md):

### Phase 1 — Foundation
- `core-configuration-logging`
- `base-strategy-validation-gate`
- `technical-indicator-library`

### Phase 2 — Data Layer
- `research-connection-client`
- `historical-data-downloader`
- `data-download-standalone`
- `data-normalization-gap-detection`

### Phase 3 — Backtesting
- `vectorbt-screener`
- `zipline-bundle-ingest`
- `zipline-portfolio-engine`
- `evaluation-pipeline-discard-engine`
- `backtest-reporting`
- `parameter-sensitivity-analysis`
- `cross-dataset-stress-testing`
- `adhoc-strategy-builder`
- `research-pipeline-orchestrator`
- `correlation-portfolio-fit`
- `structured-metrics-migration`

### Phase 4 — Live Gateway & Execution
- `tws-gateway-janus-bridge`
- `order-id-dispenser-rate-limiter`
- `live-market-data-feed-bar-aggregator`
- `execution-manager-risk-gate`
- `virtual-ledger-state-persistence`
- `boot-reconciliation`

### Phase 5 — Live Strategy Execution
- `strategy-dispatcher-computation-budget`
- `capital-allocation-weight-binding`
- `live-drift-monitor`
- `kill-switch-circuit-breakers`
- `graceful-shutdown`

### Phase 8 — Universe/Factor Strategy Support
- `universe-strategy-backtest-adapter`
- `universe-live-execution-path`
- `portfolio-level-risk-policy`

### Phase 9A — Execution Enhancements
- `dry-run-mode`
- `manual-position-close-detection`

### Phase 9B — RealTest-Inspired Research
- `monte-carlo-simulation`
- `walk-forward-analysis`
- `mae-mfe-trade-analysis`
- `entry-priority-ranking-system`
- `realtest-portfolio-simulator`
- `user-sourced-data-import`
- `execution-timing-choice`
- `theoretical-performance-monitor`

---

## 3. Hand-off Applicability Matrix (Step 1c)

| # | Hand-off | Status | Domain |
|---|----------|--------|--------|
| 1 | ibapi thread bridge (EReader → janus → asyncio → dispatcher) | **APPLICABLE** — gateway.py + dispatcher.py built | Gateway+Execution |
| 2 | Signal → execution pipeline (generate_signals → SignalOutput → risk gate → placeOrder) | **APPLICABLE** — execution.py + risk.py built | Gateway+Execution |
| 3 | Universe strategy pipeline (generate_portfolio → PortfolioTarget → delta orders) | **APPLICABLE** — universe_scheduler.py + portfolio_risk.py built | Gateway+Execution |
| 4 | Data ingestion → strategy consumption (BarData → DataFrame → Parquet → indicators) | **APPLICABLE** — full pipeline built | Data Pipeline |
| 5 | Live tick → bar → aggregation → strategy dispatch | **APPLICABLE** — bar_accumulator + aggregator + feed_manager + dispatcher built | Data + Gateway+Execution |
| 6 | Order lifecycle → audit → virtual ledger | **APPLICABLE** — order_ids + execution + state built | Gateway+Execution |
| 7 | Config → consuming modules | **APPLICABLE** — config grown significantly, many consumers | Cross-Cutting |
| 8 | Kill switch propagation (drawdown → flag → risk gate → cancel/liquidate) | **APPLICABLE** — risk.py kill switch built | Gateway+Execution |
| 9 | Fill events → strategy notification (orderStatus → ledger → on_fill) | **APPLICABLE** — execution + dispatcher built | Gateway+Execution |
| 10 | Drift monitor baseline hand-off (Registry DB → drift.py) | **APPLICABLE** — drift.py built | Gateway+Execution |

**All 10 hand-offs are now applicable** (was 2/10 in prior audit).

---

## 4. Type Consistency Check Scope (Step 1d)

| # | Object Type | Status | Domain |
|---|-------------|--------|--------|
| 1 | Money/quantity values (float64 vs Decimal) | **APPLICABLE** — execution money path exists | Gateway+Execution + Core |
| 2 | np.ndarray vs pd.Series/DataFrame at indicator boundary | **APPLICABLE** — recheck with new consumers | Core+Strategy+Indicators |
| 3 | SignalOutput / PortfolioTarget / SignalMetadata | **APPLICABLE** — universe path exists | Core+Strategy + Execution |
| 4 | Contract model (CT-01) | **APPLICABLE** — contracts.py built | Core + all consumers |
| 5 | Event dicts crossing janus queue | **APPLICABLE** — gateway + dispatcher built | Gateway+Execution |
| 6 | Config values | **APPLICABLE** — expanded config, many consumers | Cross-Cutting |
| 7 | Timestamps | **APPLICABLE** — recheck across all new modules | Cross-Cutting |

**All 7 type checks are now applicable** (was 4/7 in prior audit).

---

## 5. Checklist Scope Mapping (Step 1b)

### Prohibition Table (tech_constraints.md §9, ~50+ rows)

Rows that apply to specific packages:

| Prohibition | Primary Packages to Check |
|-------------|--------------------------|
| Raw print() statements | ALL src/ |
| Bare except Exception in live path | gateway/, execution/ |
| Unvalidated data crossing trust boundaries | ALL |
| Direct socket construction | Check all (gateway.py exempt for socket.error catching) |
| Mutable global state | ALL |
| Configuration mutation after boot | ALL config consumers |
| Synchronous HTTP in async context | execution/, gateway/ |
| Strategy I/O in generate_signals() | strategy/ |
| Cross-boundary imports | ALL (via import-linter) |
| Mutating app state from ibapi callback thread | gateway/ |
| Calling asyncio primitives from ibapi thread | gateway/ |
| Inheritance depth > 2 | ALL |
| Multiple inheritance | ALL |
| Global singletons for stateful services | ALL |
| Hardcoded indicator parameters | strategy/implementations/ |
| Non-deterministic generate_signals() | strategy/ |
| Hardcoded stop-loss distances | strategy/ |
| Naked entry orders (no brackets) | execution/ |
| Raw uncollared MKT orders | execution/risk.py |
| Halting entire process for single strategy failure | execution/ |
| Floating-point drawdown arithmetic | execution/risk.py |
| Submitting orders after kill switch activation | execution/ |
| Auto-restarting with KILLSWITCH_{MODE} file present | live.py |
| Forwarding late signals (budget violated) | execution/dispatcher.py |
| I/O inside generate_signals() | strategy/ |
| Unseeded RNG in signal logic | strategy/ |
| Friction-free backtest evaluation | backtest/ |
| Strategy generating own order IDs | strategy/ (should use dispenser) |
| Transmitting order before audit DB persist | execution/ |
| Reusing/recycling order IDs | gateway/order_ids.py |
| Submitting orders before boot reconciliation | execution/reconciliation.py |
| Ignoring unmatched PermIds during reconciliation | execution/reconciliation.py |
| Updating virtual ledger without broker callback | execution/ |
| Silently dropping execution events | execution/ |
| Auto-retrying rejected orders | execution/ |
| Using session-scoped OrderId for cross-restart tracking | execution/ |
| Exposing partial/unclosed bars to strategies | data/live/ |
| Lookahead bias | backtest/, data/live/ |
| Timezone-naive or non-UTC timestamps | ALL data paths |
| Missing bars in strategy DataFrame | data/live/ |
| Fabricating non-zero volume on placeholders | data/live/, data/historical/ |
| Separate IBKR feeds per timeframe | data/live/ |
| Strategies trading on stale data | execution/dispatcher.py |
| Blocking event loop during reconnection | gateway/ |
| Deleting failed strategies | backtest/evaluation.py |
| String-based signal values in code | strategy/ |
| Returning None from generate_signals() | strategy/ |
| Shared mutable state between strategies | execution/ |
| Skipping boot reconciliation | live.py |
| Ignoring position discrepancies | execution/reconciliation.py |

### Requirement ID Registry (product_requirements.md §4)

| ID Range | Count | Primary Audit Domain |
|----------|-------|---------------------|
| GW-01–GW-11 | 11 | Gateway+Execution |
| KS-01–KS-05 | 5 | Gateway+Execution |
| DI-01–DI-08 | 8 | Data Pipeline |
| RM-01–RM-06 | 6 | Gateway+Execution |
| EM-01–EM-07 | 7 | Gateway+Execution |
| CA-01–CA-05 | 5 | Gateway+Execution |
| SR-01–SR-08 | 8 | Gateway+Execution |
| DR-01–DR-08 | 8 | Gateway+Execution |
| BT-01–BT-08, BF-01–BF-02, RP-01–RP-03 | 13 | Backtest + Core/Strategy |
| VG-01–VG-05 | 5 | Core+Strategy |
| NT-01–NT-05 | 5 | N/A (Phase 6 unbuilt) |
| SD-01–SD-05 | 5 | Gateway+Execution |
| DB-01–DB-10 | 10 | N/A (Phase 6 unbuilt, except DB-10 maybe) |
| CT-01–CT-05 | 5 | Core + Data + Gateway |
| SL-01–SL-04 | 4 | Gateway+Execution |
| SV-01–SV-05 | 5 | Backtest + CLI |
| US-01–US-10 | 10 | Strategy + Execution + Backtest |

**Total IDs**: ~125 (many N/A for unbuilt phases)

---

## 6. Recommended Audit Order (Dependency-Safe)

### Rationale
Audit shared/foundational modules first, then their consumers. This ensures findings in foundation modules don't cascade into redundant findings in consumer modules.

1. **Core + Strategy + Indicators** — foundation; no upstream dependencies
2. **Data Pipeline** — depends on core; data contracts feed strategy and backtest
3. **Gateway + Execution** — depends on core, strategy, data; safety-critical path
4. **Backtest** — depends on core, strategy, indicators, data; isolated from live
5. **CLI + Dashboard + Entry Points + Cross-Cutting** — depends on everything; includes project layout, prohibition table sweep, cross-domain hand-off verification

---

## 7. Decomposition Recommendation

### Assessment

| Factor | Value | Impact |
|--------|-------|--------|
| Source lines to audit | ~61K | Far exceeds single-session capacity |
| Files to read | 89 src + 2 entry points + 3 config | ~95 files minimum |
| Hand-offs to trace | 10 (all applicable) | Each requires reading 2+ files side-by-side |
| Type consistency checks | 7 (all applicable) | Each requires scanning every consumer |
| Prohibition table rows | ~50 | Must check each against full codebase |
| Requirement IDs | ~125 | ~85 applicable (40 N/A for unbuilt) |
| Specs to cross-check | 42 | Each has 3 files to skim |

### Verdict: **MUST DECOMPOSE**

A single agent session cannot hold ~61K lines of source plus steering rules plus spec files plus analysis in context. The prior Track A audit covered ~10K lines (Phases 1-3 only) and produced 12 findings in one session. This audit covers 6x more code with 10x more hand-offs to verify.

### Recommended Domain Split

| Domain | Packages | Source Lines | Key Checks |
|--------|----------|-------------|------------|
| **D1: Core + Strategy + Indicators** | core/, strategy/, indicators/ | ~6,260 | VG-01–05, BT-01, CT-01, SignalOutput/PortfolioTarget, indicator boundary, __all__, config model |
| **D2: Data Pipeline** | data/historical/*, data/live/*, data/research_client.py | ~8,975 | DI-01–08, CT-04–05, schema compliance, pacing, timestamps, hand-off #4 (data→strategy), hand-off #5 (tick→bar→dispatch) |
| **D3: Gateway + Execution** | gateway/*, execution/* | ~19,887 | GW-01–11, KS-01–05, RM-01–06, EM-01–07, CA-01–05, SR-01–08, DR-01–08, SD-01–05, US-01–10, SL-01–04; hand-offs #1,2,3,6,8,9,10; Decimal money path; thread bridge; kill switch |
| **D4: Backtest** | backtest/* | ~21,327 | BT-02–08, BF-01–02, RP-01–03, SV-01–05; evaluation pipeline; friction fidelity; no live imports |
| **D5: CLI + Dashboard + Entry Points + Cross-Cutting** | cli/*, dashboard/*, research.py, live.py, config/* | ~4,942 + config | Project layout, prohibition table sweep residuals, naming conventions, entry point isolation, config hand-off #7, cross-domain timestamp consistency |
| **Assembly** | — | — | Coverage summary, sequential IDs, dedup, format check |

---

## 8. Domain Audit Instructions

Each domain audit session MUST:

1. Read this plan (`audit-plan.md`) and the baseline (`step0-baseline.md`)
2. Read the prior findings file (`track-a-compliance-findings.md`) — do NOT modify existing Done entries
3. Read the relevant steering rules for its domain
4. Read the relevant spec files for features in its domain
5. Write findings incrementally to `track-a-compliance-findings.md` using the exact format from the audit prompt (A-NNN sequential IDs)
6. Mark uncovered areas as "Not Yet Reviewed" rather than presenting partial coverage as complete
7. Do NOT modify any source, config, or steering files

### Finding ID Coordination

- Prior findings: A-001 through A-012 (all Done)
- Domain 1 starts at: **A-013**
- Each subsequent domain continues numbering from the last ID written by the prior domain
- The assembly step assigns final sequential IDs if gaps exist

### Per-Domain Steering File Focus

| Domain | Primary Steering Files | Key Sections |
|--------|----------------------|-------------|
| D1 | contracts.md, tech_constraints.md, architecture.md | §1 OOP, §2 BaseStrategy, §3 DataFrame boundary, §4 Signal, §5 Pydantic, §8 Naming, §9 __all__ |
| D2 | data_pipeline.md, tech_constraints.md | §1-16 (all sections), §3 Import Security |
| D3 | execution_live.md, tech_constraints.md, architecture.md | §1-14 (all sections), §2 Threading, §1 Precision |
| D4 | contracts.md, tech_constraints.md, architecture.md | §7 Determinism, §8 Evaluation, §9 Friction, §3 Import Security, §5 Coverage |
| D5 | architecture.md, product_requirements.md, tech_constraints.md | §1-2 Layout, §3 Logging, §7 Security, §8 Ruff |

### Per-Domain Hand-off Assignments

| Hand-off | Primary Domain | Secondary (verify other side) |
|----------|---------------|-------------------------------|
| #1 ibapi thread bridge | D3 | — |
| #2 Signal → execution | D3 | D1 (SignalOutput producing side) |
| #3 Universe pipeline | D3 | D1 (PortfolioTarget producing side) |
| #4 Data → strategy | D2 | D1 (consuming side) |
| #5 Tick → bar → dispatch | D2 + D3 | split at feed_manager/dispatcher boundary |
| #6 Order lifecycle | D3 | — |
| #7 Config → consumers | D5 | all domains check their own config reads |
| #8 Kill switch propagation | D3 | — |
| #9 Fill events | D3 | — |
| #10 Drift baseline | D3 | D4 (registry DB producing side) |

### Per-Domain Type Consistency Assignments

| Type Check | Primary Domain | Secondary |
|------------|---------------|-----------|
| #1 Money/quantity (float vs Decimal) | D3 | D1 (precision.py) |
| #2 ndarray vs Series | D1 | — |
| #3 SignalOutput / PortfolioTarget | D1 + D3 | split at producing/consuming boundary |
| #4 Contract model | D1 + D2 + D3 | all must use unified model consistently |
| #5 Event dicts (janus) | D3 | — |
| #6 Config values | D5 | all domains check their own reads |
| #7 Timestamps | D2 | D3, D4 check their own modules |

---

## 9. Coverage Summary Template

The assembly step must produce this Coverage Summary at the top of the findings file:

```
### Step 1a — Objective Tooling Results (from baseline)
[Copy from step0-baseline.md]

### Step 1b — Checklist Pass Summary
| Checklist | Rows Checked | Pass | Fail | N/A |
|-----------|-------------|------|------|-----|
| Prohibition Table | ~50 | ? | ? | ? |
| Requirement ID Registry | ~125 | ? | ? | ? |
| Project Layout | full tree | ? | ? | — |
| Naming Conventions | all src/ | ? | ? | — |
| __all__ Exports | all packages + modules | ? | ? | — |

### Step 1c — Hand-off Status
[10 rows: checked-and-clean / checked-and-flagged / N/A]

### Step 1d — Type Consistency Status
[7 rows: checked-and-consistent / checked-and-flagged / N/A]
```

---

## 10. Severity Guidance (from audit prompt)

- **Critical**: Safety-critical path (money, kill switch, risk gates, thread bridge) or incorrect live trading behavior
- **High**: Correctness bug elsewhere
- **Medium**: Maintainability/consistency with no immediate behavioral impact
- **Low**: Cosmetic/style
