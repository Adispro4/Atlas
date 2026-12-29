# Requirements Document

## Feature 8.3: Portfolio-Level Risk Policy

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `execution_live.md` | PRIMARY | §9 risk gate universe modifications (Gates 3, 4, 9 skipped for universe strategies), §5 bracket exemption (US-08), §1 truncation behavior (strategy-owned sizing, truncation to ceiling + WARNING), §3 kill switch (universal — halts all trading), §9 10-gate sequential validation (first failure = immediate reject) |
| `tech_constraints.md` | PRIMARY | §1 Decimal money path (all weight→notional conversions, concentration calculations via `to_execution_decimal()`), §2 asyncio single event loop, §5 critical path 100% coverage for live order path, §6 error handling (no bare `except Exception` in live path), §9 consolidated prohibition table |
| `contracts.md` | PRIMARY | §2 BaseUniverseStrategy interface (`bracket_policy` property, `PortfolioTarget` output with `metadata` dict), §5 Pydantic validation boundaries, §1 OOP principles (composition over inheritance, DI, max 2-level inheritance, no global singletons) |
| `product_requirements.md` | PRIMARY | US-07 (portfolio-level risk: weight limits, sector caps instead of per-trade SL/TP), US-08 (bracket enforcement exempted for universe strategy orders), RM-01–RM-06 (risk management requirement IDs) |
| `architecture.md` | PRIMARY | §3 `src/execution/` module responsibilities, §4 cross-contamination DAG (execution CANNOT import backtest), §9 `__all__` exports |
| `data_pipeline.md` | SECONDARY | §5 canonical DataFrame schema (OHLCV + synthetic, UTC DatetimeIndex) |
| `spec_generation_framework.md` | GOVERNING | All spec generation rules — EARS patterns, three-file protocol, integration matrix, anti-overengineering, §5a mock-first testing |
| `position_sizing_evaluation.md` | NOT APPLICABLE | Universe strategies use weight-based allocation from `PortfolioTarget`, not per-trade position sizing rules |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Resolution Status | How Resolved |
|---|---|---|---|
| **#20** | Universe/Factor Strategy Support | **PRIMARY BLUEPRINT** | Feature 8.3 implements portfolio-level risk (US-07): configurable per-position weight cap, configurable sector concentration cap, configurable account-level Gate 6 concentration limit. Per-trade SL/TP exemption handled by Feature 8.2. |
| **#9** | Multi-strategy same-symbol netting | **APPLIES** | Gate 6 concentration check applies across all strategy types. Universe strategies share the physical position. The `PortfolioRiskPolicy` pre-validation operates on `PortfolioTarget` weights before delta computation; Gate 6 operates on absolute notional after delta computation. Both layers protect against single-name concentration. |
| **#2** | Capital weight binding | **CONSUMED** | Universe strategies bind into the shared `config.capital.strategy_weights` pool. Portfolio risk validation operates within the strategy's allocated capital, not the total account equity. |
| **#30** | Theoretical performance monitor | **FORWARD-COMPAT** | `PortfolioRiskPolicy` rejections and truncations are logged with sufficient detail (`strategy_name`, `rebalance_id`, violation type, violated limit, actual value) for Feature 8.4 to consume from `risk_events` if desired. No `rebalance_cycles` table is created here — that is Feature 8.4's scope. |
| **#1** | Engine dispatch hooks | **DISTINCT PATH** | Feature 8.3 operates on `PortfolioTarget` before delta computation (in `UniverseRebalanceScheduler._run_rebalance_cycle()`), not on bar-by-bar dispatch hooks. No overlap with single-symbol dispatch. |
| **#13** | Lock in dispensers | **N/A** | No threading concerns. `PortfolioRiskPolicy` runs entirely on the asyncio event loop thread. |

### Issues Evaluated and Not Applicable

| Issue # | Why N/A |
|---|---|
| #3 | Rate limiter params — resolved in Feature 4.2. Universe orders share the same 50 msg/sec limiter. |
| #4 | Strategy state table — resolved in Feature 4.5. |
| #5 | Synthetic flag — resolved in Track C. |
| #7 | `on_fill()` boundary — resolved. Informational only. |
| #8 | Gap-fill ordering — resolved in Feature 4.3. |
| #10 | Zipline compatibility — resolved in Phase 3. |
| #12 | Drawdown config key — resolved in Feature 5.4. |
| #14 | Dual timing mechanism — resolved in Feature 5.1. |
| #15 | LiveContext DI pattern — resolved. Feature 8.3 uses constructor injection. |
| #28 | CLI extraction — completed in Feature 4.1. |
| #29 | Dual dispatch mode — resolved in Feature 5.1. |

---

## Audit & Backlog Cross-Reference

### audit_notes.md Relevant Items

| Entry | Relevance | How Addressed |
|---|---|---|
| Track C (2026-09-03) C-01 | `src/live/` split into `src/gateway/` + `src/execution/` | Feature 8.3 creates all new code in `src/execution/`. |
| Track C (2026-09-03) C-08 | LiveContext adopted for Phase 4 | `PortfolioRiskPolicy` does NOT receive `LiveContext` — it receives only the specific dependencies it needs (`SystemConfig`, `VirtualLedger`) via constructor injection. It is a lightweight validation class, not an infrastructure orchestrator. |
| Track C (2026-09-03) C-09 | Kill switch `call_soon_threadsafe` scoped exception | No impact — `PortfolioRiskPolicy` runs purely on the asyncio thread. |
| Track C (2026-09-03) C-11 | Timeframe-proportional computation budgets | N/A — `PortfolioRiskPolicy` is a synchronous validation step, not a strategy computation. No budget enforcement needed. |
| Track B (2026-09-03) B-001 | 8 execution error codes added to `IBKR_ERROR_CLASSIFICATION` | No new error codes needed. Portfolio risk rejections are application-level (not IBKR error codes). |

### review_backlog.md Relevant Items

| Entry | Relevance | How Addressed |
|---|---|---|
| T2 (Track A/B) mypy strict mode | 371 errors project-wide. Not blocking. | All new Feature 8.3 code includes complete type annotations. Does not take on the project-wide mypy remediation. |
| Feature 4.4 T3 — Gate 6 uses `last_price` for ALL positions' notional | Gate 6 concentration uses the submitting signal's `last_price` to value ALL positions regardless of symbol. Feature 8.3 makes the concentration limit configurable but does NOT change this valuation simplification — that is a Feature 5.1/6.2 concern when per-symbol live pricing is available. Noted in the design as a known simplification. |
| Feature 8.2 T3 — `_check_isolation()` does not persist `isolation_count` | Not in Feature 8.3 scope. Tracked for awareness only. |
| Feature 8.2 T2 — `_load_universe_data()` freshness gate | Resolved in Feature 8.2 T2 fix. No impact on 8.3. |

No open T2 items from the review backlog require incorporation into Feature 8.3.

---

## Introduction

Feature 8.3 adds a portfolio-level risk validation layer for universe/factor strategies. It introduces a `PortfolioRiskPolicy` class that validates an entire `PortfolioTarget` before delta computation — checking weight sum, optional per-position weight caps, optional sector concentration caps, optional turnover limits, and optional max-new-positions constraints.

The feature also makes the existing Gate 6 concentration limit configurable (currently hardcoded to 30% in `RiskConfig`) and adds per-strategy overrides for portfolio risk settings.

**Key design principle**: All portfolio-level checks except weight sum ≤ 1.0 are DISABLED by default. The operator must explicitly opt in to constraints via `config.yaml → risk.portfolio`. This respects the user's decision that they accept the behavior their portfolio strategies produce and should not be interfered with unless explicitly requested.

The validation operates in two layers:
1. **Layer 1 — Portfolio pre-validation** (`PortfolioRiskPolicy`): Validates the full `PortfolioTarget` before delta computation. Runs in `UniverseRebalanceScheduler._run_rebalance_cycle()` between `generate_portfolio()` and `_DeltaComputationEngine.compute()`.
2. **Layer 2 — Per-order gates** (existing `RiskGate`): Individual delta orders still pass through the 10-gate pipeline with universe modifications from Feature 8.2.

---

## Glossary

- **Portfolio_Risk_Policy**: The `PortfolioRiskPolicy` class in `src/execution/portfolio_risk.py` — validates a `PortfolioTarget` against configurable portfolio-level constraints before delta computation.
- **Portfolio_Validation_Result**: The return type from `PortfolioRiskPolicy.validate()` — contains the outcome (`"accepted"`, `"rejected"`, `"truncated"`), the (possibly modified) `PortfolioTarget`, and a list of violations.
- **Violation_Policy**: A configurable mode governing what happens when a portfolio-level constraint is breached: `"reject"` (reject entire rebalance), `"truncate"` (cap violating positions and redistribute freed weight), or `"warn"` (log only, proceed unchanged).
- **Sector_Map**: An optional `dict[str, str]` mapping symbol → sector label, provided by the strategy via `PortfolioTarget.metadata["sector_map"]`. Used for sector concentration checks.
- **Weight_Cap**: A configurable maximum weight per individual position (e.g., 0.10 = no single position exceeds 10% of portfolio weight).
- **Sector_Cap**: A configurable maximum aggregate weight per sector (e.g., 0.40 = no single sector exceeds 40% of portfolio weight).
- **Turnover_Limit**: A configurable maximum total weight change per rebalance cycle. Computed as `sum(|target_weight - current_weight|) / 2` for all symbols.
- **Max_New_Positions**: A configurable maximum number of symbols newly entering the portfolio in a single rebalance cycle (not previously held in the virtual ledger).

---

## Requirements

### Requirement 1: PortfolioRiskPolicy — Lifecycle and Integration

**User Story:** As a live system operator, I want portfolio-level risk validation to run automatically before every universe rebalance, so that the `PortfolioTarget` is checked against configurable constraints before any orders are computed.

**Traceability:** US-07

#### Acceptance Criteria

1. THE Portfolio_Risk_Policy SHALL be a standalone class in `src/execution/portfolio_risk.py`, separate from `RiskGate` in `src/execution/risk.py` (architecture.md §3).
2. THE Portfolio_Risk_Policy SHALL accept `config: SystemConfig` and `virtual_ledger: VirtualLedger` via constructor injection (contracts.md §1). THE class SHALL NOT receive `LiveContext` — it is a focused validation class with only two dependencies.
3. THE Portfolio_Risk_Policy SHALL expose a synchronous `validate()` method: `validate(strategy_name: str, portfolio_target: PortfolioTarget, snapshot_prices: dict[str, float], portfolio_equity: Decimal) -> PortfolioValidationResult`.
4. WHEN `generate_portfolio()` returns a non-None `PortfolioTarget` (Pydantic validation passed), THE `UniverseRebalanceScheduler._run_rebalance_cycle()` SHALL call `PortfolioRiskPolicy.validate()` BEFORE `_DeltaComputationEngine.compute()`. IF validation returns `outcome="rejected"`, THEN THE scheduler SHALL skip delta computation and order submission for this cycle, log `[STRATEGY.EXEC] WARNING` with the strategy name and the list of violations from the `PortfolioValidationResult`, and increment the `consecutive_failures` counter (same counter used for `generate_portfolio()` failures per Feature 8.2 Requirement 6 AC-4).
5. IF validation returns `outcome="truncated"`, THEN THE scheduler SHALL use the modified `PortfolioTarget` from the `PortfolioValidationResult` for delta computation instead of the original target, log `[STRATEGY.EXEC] INFO` with the strategy name and the list of violations that triggered truncation, and reset the `consecutive_failures` counter to 0.
6. IF validation returns `outcome="accepted"`, THEN THE scheduler SHALL proceed with the original `PortfolioTarget` unchanged and reset the `consecutive_failures` counter to 0.
7. THE Portfolio_Risk_Policy SHALL NOT import from `src/backtest/` (architecture.md §4 cross-contamination prevention).
8. THE Portfolio_Risk_Policy SHALL NOT mutate the input `PortfolioTarget`, the `SystemConfig`, or the `VirtualLedger` — it is a pure validation function with no side effects other than logging.
9. THE Portfolio_Risk_Policy SHALL convert ALL config threshold values (`max_position_weight_pct`, `max_sector_weight_pct`, `max_turnover_pct`) to `decimal.Decimal` via `Decimal(str(value))` at construction time, and convert ALL position weights from `PortfolioTarget.positions` via `to_execution_decimal()` before threshold comparison. This ensures all risk gate threshold comparisons use `decimal.Decimal` arithmetic per `tech_constraints.md` §1, consistent with the existing `RiskGate` Gate 6 pattern in `src/execution/risk.py`.
10. THE `UniverseRebalanceScheduler` SHALL place the `PortfolioRiskPolicy.validate()` call within the same error-handling scope as the `generate_portfolio()` call. IF `validate()` raises `PrecisionError`, THE scheduler SHALL treat it as a portfolio validation failure (same as `outcome="rejected"`): log `[STRATEGY.EXEC] WARNING` with the exception details and increment the `consecutive_failures` counter. THE scheduler SHALL NOT catch bare `Exception` for this call — only specific exception types (`PrecisionError`, `ValidationError`) per `tech_constraints.md` §6.

---

### Requirement 2: Weight Sum Validation (Always Active)

**User Story:** As the system architect, I want the weight sum ≤ 1.0 invariant enforced at the portfolio risk layer as well as the Pydantic model layer, so that invalid portfolios are caught with a descriptive log even if model validation is bypassed via dict input.

**Traceability:** US-07, contracts.md §2

#### Acceptance Criteria

1. THE Portfolio_Risk_Policy SHALL always validate that the sum of all non-zero weights in `PortfolioTarget.positions` does not exceed 1.0 (with epsilon tolerance of 1e-9). This check is NOT configurable and cannot be disabled.
2. IF the weight sum exceeds 1.0 + 1e-9, THEN THE Portfolio_Risk_Policy SHALL reject the entire `PortfolioTarget` regardless of the violation policy setting. The rejection reason SHALL be `"weight_sum_exceeds_one"` and the violation details SHALL include the computed Decimal weight sum and the threshold value (1.0).
3. THE weight sum check SHALL use `decimal.Decimal` arithmetic via `to_execution_decimal()` to avoid floating-point rounding errors in the summation (tech_constraints.md §1).
4. IF `to_execution_decimal()` raises `PrecisionError` for any weight value during the summation, THEN THE Portfolio_Risk_Policy SHALL reject the `PortfolioTarget` with reason `"weight_precision_error"` and include the offending symbol and its raw float value in the violation details.
5. WHEN the Portfolio_Risk_Policy rejects a `PortfolioTarget` due to weight sum violation or weight precision error, THE Portfolio_Risk_Policy SHALL log at `[ORDER.MGMT] WARNING` level with the rejection reason, the strategy name, and the computed weight sum or the offending value.

---

### Requirement 3: Per-Position Weight Cap (Disabled by Default)

**User Story:** As a live system operator, I want to optionally cap the maximum weight assigned to any single position, so that I can prevent excessive single-name concentration at the portfolio construction level.

**Traceability:** US-07

#### Acceptance Criteria

1. WHERE `config.risk.portfolio.max_position_weight_pct` is set to a value less than 100.0, THE Portfolio_Risk_Policy SHALL check each position in `PortfolioTarget.positions` that has a weight strictly greater than 0.0 against the cap (`max_position_weight_pct / 100.0`). A position violates the cap when its weight is strictly greater than the cap value (a weight exactly equal to the cap is not a violation). Positions with weight equal to 0.0 (exit signals) SHALL be skipped.
2. THE `max_position_weight_pct` config value SHALL default to `100.0` (effectively disabled — no position can exceed 100% weight, which is already enforced by the weight sum ≤ 1.0 constraint).
3. WHEN a position weight exceeds the cap AND the violation policy is `"reject"`, THE Portfolio_Risk_Policy SHALL reject the entire `PortfolioTarget` with reason `"position_weight_exceeded"` and include the violating symbol, actual weight, and configured cap in the violation details.
4. WHEN a position weight exceeds the cap AND the violation policy is `"truncate"`, THE Portfolio_Risk_Policy SHALL reduce the violating position's weight to the cap value. The freed weight (original weight − cap) SHALL NOT be redistributed to other positions — it is released as cash (reducing total portfolio weight). THE modified `PortfolioTarget` SHALL be returned with `outcome="truncated"`.
5. WHEN a position weight exceeds the cap AND the violation policy is `"warn"`, THE Portfolio_Risk_Policy SHALL log one `[ORDER.MGMT] WARNING` per violating position, each including the violating symbol, actual weight, and cap, and proceed with the original `PortfolioTarget` unchanged (`outcome="accepted"`).
6. THE Portfolio_Risk_Policy SHALL iterate positions in alphabetical order by symbol for deterministic processing of the weight cap check. WHEN multiple positions exceed the cap, THE `"truncate"` policy SHALL cap each violating position independently in this order. THE `"reject"` policy SHALL reject on the first violation encountered in this order. THE `"warn"` policy SHALL emit one `[ORDER.MGMT] WARNING` per violating position in this order.
7. IF a strategy-specific override exists in `config.risk.portfolio.strategy_overrides.{strategy_name}` with its own `max_position_weight_pct`, THE Portfolio_Risk_Policy SHALL use the strategy-specific value INSTEAD OF the global default (full replacement, not merge).

---

### Requirement 4: Sector Concentration Cap (Disabled by Default)

**User Story:** As a live system operator, I want to optionally limit the total weight allocated to any single sector, so that I can prevent excessive sector concentration in the portfolio.

**Traceability:** US-07

#### Acceptance Criteria

1. WHERE `config.risk.portfolio.max_sector_weight_pct` is set to a value less than 100.0, THE Portfolio_Risk_Policy SHALL aggregate position weights by sector using the sector mapping from `PortfolioTarget.metadata["sector_map"]` (a `dict[str, str]` mapping symbol → sector label).
2. THE `max_sector_weight_pct` config value SHALL default to `100.0` (effectively disabled).
3. IF `PortfolioTarget.metadata` does not contain a `"sector_map"` key, or the value is not a `dict[str, str]`, or it is empty, AND `max_sector_weight_pct` is less than 100.0, THEN THE Portfolio_Risk_Policy SHALL log `[ORDER.MGMT] WARNING` indicating that sector cap enforcement is skipped because no sector map was provided, and proceed without applying the sector cap for this rebalance cycle.
4. IF a symbol in `PortfolioTarget.positions` does not appear in the `sector_map`, OR the symbol's sector_map value is not a `str`, OR the symbol's sector_map value is an empty string, THE Portfolio_Risk_Policy SHALL classify it under a special sector label `"_unclassified"` for aggregation purposes. THE `"_unclassified"` sector SHALL be subject to the same `max_sector_weight_pct` cap as any named sector. WHEN a symbol is reclassified due to an invalid sector_map value (non-string or empty), THE Portfolio_Risk_Policy SHALL log `[ORDER.MGMT] WARNING` identifying the symbol and the invalid value.
5. WHEN the aggregate weight for any sector exceeds `max_sector_weight_pct / 100.0` AND the violation policy is `"reject"`, THE Portfolio_Risk_Policy SHALL reject the entire `PortfolioTarget` with reason `"sector_weight_exceeded"` and include the violating sector, actual aggregate weight, number of positions in the sector, and the configured cap.
6. WHEN the aggregate weight for any sector exceeds the cap AND the violation policy is `"truncate"`, THE Portfolio_Risk_Policy SHALL proportionally reduce all positions within the violating sector so that the sector's aggregate weight equals the cap. Specifically, each position in the sector is scaled by `cap / actual_sector_weight`, preserving relative intra-sector weights. The freed weight is released as cash. THE Portfolio_Risk_Policy SHALL log `[ORDER.MGMT] WARNING` per truncated sector, including the sector label, original aggregate weight, the post-truncation aggregate weight, the number of positions reduced, and the configured cap.
7. WHEN the aggregate weight for any sector exceeds the cap AND the violation policy is `"warn"`, THE Portfolio_Risk_Policy SHALL log `[ORDER.MGMT] WARNING` per violating sector, including the sector label, actual aggregate weight, number of positions in the sector, and the configured cap, and proceed unchanged.
8. WHEN multiple sectors exceed the cap, THE Portfolio_Risk_Policy SHALL evaluate sectors in alphabetical order of sector label for determinism. THE `"truncate"` policy SHALL apply proportional reduction to each violating sector independently. THE `"reject"` policy SHALL reject on the first violating sector encountered in alphabetical order. THE `"warn"` policy SHALL log a separate warning for each violating sector.
9. IF a strategy-specific override exists with its own `max_sector_weight_pct`, THE Portfolio_Risk_Policy SHALL use the strategy-specific value.

---

### Requirement 5: Turnover Limit (Disabled by Default)

**User Story:** As a live system operator, I want to optionally limit the total weight turnover in a single rebalance cycle, so that I can control how aggressively the portfolio is restructured per rebalance.

**Traceability:** US-07

#### Acceptance Criteria

1. WHERE `config.risk.portfolio.max_turnover_pct` is set to a value less than 200.0, THE Portfolio_Risk_Policy SHALL compute the one-way turnover for the rebalance cycle: `turnover = sum(|target_weight_i - current_weight_i|) / 2` for all symbols in the union of current positions and target positions. A symbol not in the target has `target_weight_i = 0.0`. A symbol not in the current portfolio has `current_weight_i = 0.0`.
2. THE `max_turnover_pct` config value SHALL default to `200.0` (effectively disabled — a full portfolio turnover from 100% invested in one set of symbols to 100% invested in a completely different set equals 100% one-way turnover, so 200.0% one-way threshold is unreachable).
3. THE current portfolio weights SHALL be computed from the virtual ledger: `current_weight_i = (abs(current_qty_i) × snapshot_price_i) / portfolio_equity` for each symbol with a non-zero position in the virtual ledger under `strategy_name` that has a corresponding entry in the `snapshot_prices` dict passed to `validate()`. `portfolio_equity` is the `CapitalAllocator.get_capital_summary(strategy_name).allocated` value passed to `validate()`.
4. WHEN the computed turnover exceeds `max_turnover_pct / 100.0` AND the violation policy is `"reject"`, THE Portfolio_Risk_Policy SHALL reject the `PortfolioTarget` with reason `"turnover_exceeded"` and include the computed turnover and the configured limit in the violation details.
5. WHEN the computed turnover exceeds the limit AND the violation policy is `"truncate"`, THE Portfolio_Risk_Policy SHALL scale all target weights toward the current weights by a factor `alpha` such that the resulting turnover equals the limit. Specifically: `adjusted_weight_i = current_weight_i + alpha × (target_weight_i - current_weight_i)` where `alpha = max_turnover / actual_turnover`, applied to every symbol in the union of current and target positions. This preserves the direction of every weight change while reducing the magnitude uniformly.
6. WHEN the computed turnover exceeds the limit AND the violation policy is `"warn"`, THE Portfolio_Risk_Policy SHALL log `[ORDER.MGMT] WARNING` with the computed turnover and the limit, and proceed unchanged.
7. IF a strategy-specific override exists with its own `max_turnover_pct`, THE Portfolio_Risk_Policy SHALL use the strategy-specific value.
8. IF `portfolio_equity` passed to `validate()` is zero or negative, THEN THE Portfolio_Risk_Policy SHALL skip the turnover check, log `[ORDER.MGMT] WARNING` indicating that turnover validation was skipped due to non-positive equity, and proceed with no turnover violation reported.
9. IF a symbol with a non-zero position in the virtual ledger under `strategy_name` does not have a corresponding entry in the `snapshot_prices` dict, THEN THE Portfolio_Risk_Policy SHALL exclude that symbol from the current weight computation and log `[ORDER.MGMT] WARNING` identifying the symbol with missing price data.
10. WHEN converting snapshot prices for current weight computation, THE Portfolio_Risk_Policy SHALL convert each snapshot price via `to_execution_decimal()`. IF `to_execution_decimal()` raises `PrecisionError` (NaN or Inf price) OR the converted price is zero or negative, THEN THE Portfolio_Risk_Policy SHALL exclude that symbol from the current weight computation and log `[ORDER.MGMT] WARNING` identifying the symbol and the invalid price value. This guard applies to ALL snapshot prices used by `validate()`, not just the turnover check.

---

### Requirement 6: Max New Positions Per Rebalance (Disabled by Default)

**User Story:** As a live system operator, I want to optionally limit how many new positions are introduced in a single rebalance, so that I can control the pace of portfolio expansion.

**Traceability:** US-07

#### Acceptance Criteria

1. WHERE `config.risk.portfolio.max_new_positions` is set to a value less than 500, THE Portfolio_Risk_Policy SHALL count the number of symbols in `PortfolioTarget.positions` (with weight > 0.0) that do NOT have an existing position with quantity strictly greater than zero in the virtual ledger under `strategy_name`. A symbol absent from the virtual ledger, or present with quantity equal to zero (side `'FLAT'`), SHALL be counted as a new position.
2. THE `max_new_positions` config value SHALL default to `500` (effectively disabled — equal to the `PortfolioTarget` max entries, so the constraint never binds).
3. WHEN the count of new positions exceeds `max_new_positions` AND the violation policy is `"reject"`, THE Portfolio_Risk_Policy SHALL reject the `PortfolioTarget` with reason `"too_many_new_positions"` and include the new position count and the configured limit.
4. WHEN the count of new positions exceeds the limit AND the violation policy is `"truncate"`, THE Portfolio_Risk_Policy SHALL remove the excess new positions from the `PortfolioTarget` by dropping the new positions with the smallest weights first (sorted ascending by weight, ties broken by alphabetical symbol order). The weight freed by dropped positions is released as cash. The resulting `PortfolioViolation` SHALL list the dropped symbols in the `symbols` field.
5. WHEN the count of new positions exceeds the limit AND the violation policy is `"warn"`, THE Portfolio_Risk_Policy SHALL log `[ORDER.MGMT] WARNING` including the new position count and the configured limit, and proceed unchanged.
6. IF a strategy-specific override exists with its own `max_new_positions`, THE Portfolio_Risk_Policy SHALL use the strategy-specific value.

---

### Requirement 7: Configurable Gate 6 Concentration Limit

**User Story:** As a live system operator, I want the account-level portfolio concentration limit to be configurable rather than hardcoded at 30%, so that I can adjust the single-name exposure threshold for different account sizes and risk appetites.

**Traceability:** RM-04, execution_live.md §9

#### Acceptance Criteria

1. THE `risk.concentration_limit_pct` field in `RiskConfig` SHALL be the sole configuration key controlling the Gate 6 portfolio concentration threshold, with type `float`, default `30.0`, and Pydantic validation constraint `gt=0, le=100`.
2. THE operator SHALL be able to set `risk.concentration_limit_pct` in `config.yaml` to any `float` value in the range (0, 100] to control the maximum allowable single-symbol portfolio concentration across all strategy types.
3. WHEN a universe strategy order reaches Gate 6, THE RiskGate SHALL apply the portfolio concentration check using the configured `risk.concentration_limit_pct` threshold — Gate 6 SHALL NOT be skipped or exempted based on strategy type.

---

### Requirement 8: Violation Policy Configuration

**User Story:** As a live system operator, I want to configure how the system responds to portfolio-level violations — reject the entire rebalance, truncate violating positions, or just warn and proceed — so that I can tune the risk policy to my operational preferences.

**Traceability:** US-07

#### Acceptance Criteria

1. THE Config_System SHALL add a `violation_policy` field to `PortfolioRiskConfig` with type `Literal["reject", "truncate", "warn"]` and default `"warn"`.
2. WHEN `violation_policy` is `"reject"`, THE Portfolio_Risk_Policy SHALL evaluate the policy-governed checks in order (position weight cap → sector cap → turnover → max new positions), reject the entire `PortfolioTarget` on the first constraint violation detected, and return `outcome="rejected"` identifying the failed check and violation details.
3. WHEN `violation_policy` is `"truncate"`, THE Portfolio_Risk_Policy SHALL apply the truncation steps sequentially in order (position cap → sector cap → turnover → max new positions), where each step operates on the `PortfolioTarget` produced by the preceding step. Per-step truncation behaviors are defined in Requirements 3 through 6 respectively.
4. WHEN `violation_policy` is `"warn"`, THE Portfolio_Risk_Policy SHALL evaluate ALL policy-governed checks without short-circuiting, log each violation at `[ORDER.MGMT] WARNING` level, and return `outcome="accepted"` with the original `PortfolioTarget` unchanged.
5. THE weight sum ≤ 1.0 check (Requirement 2) is exempt from the violation policy — it always rejects regardless of the policy setting, because it is a correctness invariant (not a risk preference).
6. IF a strategy-specific override exists with its own `violation_policy`, THE Portfolio_Risk_Policy SHALL use the strategy-specific value.
7. WHEN `violation_policy` is `"truncate"` AND all four truncation steps have completed, THE Portfolio_Risk_Policy SHALL re-verify all policy-governed constraints on the resulting `PortfolioTarget`. IF all constraints are satisfied, THE Portfolio_Risk_Policy SHALL return `outcome="truncated"` with the modified target. IF any constraint remains violated after truncation, THEN THE Portfolio_Risk_Policy SHALL return `outcome="rejected"` with the remaining violations logged at `[ORDER.MGMT] WARNING` level.

---

### Requirement 9: Strategy-Specific Overrides

**User Story:** As a live system operator running multiple universe strategies with different risk profiles, I want per-strategy portfolio risk configuration that fully replaces the global defaults, so that each strategy can have its own constraints.

**Traceability:** US-07

#### Acceptance Criteria

1. THE Config_System SHALL support `config.risk.portfolio.strategy_overrides: dict[str, PortfolioRiskOverrideConfig]` where each key is a strategy name and each value contains optional overrides for: `violation_policy`, `max_position_weight_pct`, `max_sector_weight_pct`, `max_turnover_pct`, `max_new_positions`.
2. WHEN a strategy name appears in `strategy_overrides`, THE Portfolio_Risk_Policy SHALL use the override's value for each field that is not `None`. For each override field that is `None` (absent from YAML or explicitly null), THE Portfolio_Risk_Policy SHALL fall back to the corresponding global `risk.portfolio` default.
3. THE override config is a FULL REPLACEMENT for the fields it specifies — no partial merging within a field.
4. THE Config_System SHALL validate that all strategy names in `strategy_overrides` match the strategy name pattern `^[a-z][a-z0-9_]{0,63}$`. Invalid names SHALL raise `ConfigurationError` at startup.
5. IF a strategy name in `strategy_overrides` does not match any name in `config.execution.universe_strategies`, THEN THE Config_System SHALL log a `[SYSTEM.CORE] WARNING` at config load time identifying the unmatched strategy name as a potential misconfiguration.

---

### Requirement 10: Portfolio Validation Result Model

**User Story:** As the execution engine, I want a structured result from portfolio validation, so that the scheduler can act on the outcome programmatically.

**Traceability:** US-07

#### Acceptance Criteria

1. THE Portfolio_Risk_Policy SHALL return a `PortfolioValidationResult` frozen dataclass from `validate()` containing: `outcome: str` (one of `"accepted"`, `"rejected"`, `"truncated"`), `portfolio_target: PortfolioTarget` (the possibly modified target), `violations: list[PortfolioViolation]` (empty list if no violations). WHEN all checks pass, `outcome` SHALL be `"accepted"` and `violations` SHALL be an empty list.
2. THE `PortfolioViolation` frozen dataclass SHALL contain: `check_name: str` (one of: `"position_weight_cap"`, `"sector_cap"`, `"turnover"`, `"max_new_positions"`, `"weight_sum"`), `detail: str` (non-empty string), `actual_value: float`, `limit_value: float`, `symbols: list[str]` (affected symbols; empty if check is portfolio-wide).
3. WHEN `outcome` is `"truncated"`, THE `portfolio_target` field SHALL contain a modified `PortfolioTarget` with adjusted weights where all position weights remain non-negative and the sum does not exceed 1.0. WHEN `outcome` is `"accepted"` or `"rejected"`, THE `portfolio_target` field SHALL contain the original unmodified `PortfolioTarget`.
4. WHEN policy is `"reject"` and a check fails, the `violations` list SHALL contain exactly 1 entry. WHEN policy is `"truncate"`, `violations` SHALL contain one entry per check that required adjustment. WHEN policy is `"warn"`, `violations` SHALL contain one entry per failed check.
5. WHEN `outcome` is `"truncated"`, the `violations` list SHALL contain one entry per truncation applied, with `actual_value` reflecting the pre-truncation state and `limit_value` reflecting the constraint.

---

### Requirement 11: Config Schema Extensions

**User Story:** As a live system operator, I want new config keys for portfolio-level risk settings, so that I can configure portfolio risk validation via `config.yaml`.

**Traceability:** US-07

#### Acceptance Criteria

1. THE Config_System SHALL add a new `PortfolioRiskConfig` Pydantic model with `model_config = {"frozen": True}` and fields:
   - `violation_policy: Literal["reject", "truncate", "warn"]` (default: `"warn"`)
   - `max_position_weight_pct: float` (default: `100.0`, gt: 0.0, le: 100.0)
   - `max_sector_weight_pct: float` (default: `100.0`, gt: 0.0, le: 100.0)
   - `max_turnover_pct: float` (default: `200.0`, gt: 0.0, le: 200.0)
   - `max_new_positions: int` (default: `500`, ge: 0, le: 500)
   - `strategy_overrides: dict[str, PortfolioRiskOverrideConfig]` (default: `{}`)
2. THE `PortfolioRiskOverrideConfig` Pydantic model SHALL contain the same fields (except `strategy_overrides`) with `model_config = {"frozen": True}` and all fields `Optional` (default=None). Non-None values SHALL satisfy the same Pydantic constraints as the parent model.
3. THE `RiskConfig` model SHALL gain a new field: `portfolio: PortfolioRiskConfig` (default: `PortfolioRiskConfig()`).
4. WHEN `strategy_overrides` contains a key not matching any name in `execution.universe_strategies`, THE Config_System SHALL log `[SYSTEM.CORE] WARNING` identifying the orphan key.
5. IF `config.risk.portfolio` is absent from YAML, THE Config_System SHALL use all defaults (all checks disabled, violation policy `"warn"`), ensuring backward compatibility.

---

### Requirement 12: Logging and Auditability

**User Story:** As a live system operator, I want all portfolio risk validation decisions logged with sufficient detail, so that I can audit why a rebalance was accepted, rejected, or truncated.

**Traceability:** product_requirements.md §3

#### Acceptance Criteria

1. THE Portfolio_Risk_Policy SHALL log the outcome of every `validate()` call at `[ORDER.MGMT] INFO` level, including: strategy name, outcome, number of violations, and the input weight sum.
2. FOR each violation detected, THE Portfolio_Risk_Policy SHALL log at `[ORDER.MGMT] WARNING` level with: check name, actual value, limit value, and affected symbols (capped at 10 with `"... and N more"` suffix).
3. WHEN the outcome is `"truncated"`, THE Portfolio_Risk_Policy SHALL log at `[ORDER.MGMT] INFO` level: number of positions modified, total weight reduction, and final weight sum.
4. WHEN sector cap enforcement is skipped due to missing `sector_map`, log at `[ORDER.MGMT] WARNING`.
5. THE `rebalance_id` SHALL be included in log entries by the caller (`UniverseRebalanceScheduler`), not by `PortfolioRiskPolicy` itself.
6. WHEN `validate()` returns `"rejected"` or `"truncated"`, THE caller SHALL persist the event to the `risk_events` table with a portfolio-risk-specific event type, strategy name, and reason summary.

---

### Requirement 13: Package Structure and Exports

**User Story:** As the system architect, I want the new portfolio risk module registered with proper `__init__.py` exports, so that downstream features can import portfolio risk components cleanly.

**Traceability:** architecture.md §9

#### Acceptance Criteria

1. THE Feature SHALL create `src/execution/portfolio_risk.py` containing three public classes: `PortfolioRiskPolicy`, `PortfolioValidationResult`, `PortfolioViolation`. Internal helpers SHALL be private (underscore-prefixed).
2. THE `src/execution/__init__.py` SHALL add import statements and include all three names in its alphabetically sorted `__all__` list. Existing entries SHALL remain unchanged.
3. THE new module SHALL NOT import from `src/backtest/` (architecture.md §4).
4. THE new module's imports SHALL be restricted to: `src/core/` (for `to_execution_decimal()`, `SystemConfig`), `src/strategy/` (for `PortfolioTarget`), and `src/execution/` (for `VirtualLedger`, `VirtualPosition`) per the dependency DAG.
5. THE `portfolio_risk.py` SHALL define a module-level `__all__` containing at minimum `PortfolioRiskPolicy`, `PortfolioValidationResult`, `PortfolioViolation`, alphabetically sorted.

---

## Non-Functional Requirements

### NFR-1: Performance

1. THE `PortfolioRiskPolicy.validate()` call for a 500-symbol `PortfolioTarget` SHALL complete within 5 milliseconds. All computations are pure `Decimal` arithmetic with no I/O.
2. THE Gate 6 concentration check in `RiskGate.evaluate()` is unchanged and continues to operate per-order within its existing latency budget.

### NFR-2: Backward Compatibility

1. THE existing `RiskGate` 10-gate pipeline SHALL remain unchanged in behavior for single-symbol strategies. No existing test SHALL break.
2. THE existing `RiskConfig.concentration_limit_pct` field SHALL retain its current type, default, and validation constraints. No migration or schema change needed.
3. WHEN `config.risk.portfolio` is absent from the YAML file, THE system SHALL behave identically to pre-Feature-8.3 (all portfolio checks effectively disabled).

### NFR-3: Test Coverage

1. THE `src/execution/portfolio_risk.py` module SHALL achieve 100% line coverage via `pytest-cov` as part of the live order path critical path (tech_constraints.md §5).
2. ALL tests SHALL use `tmp_path` fixtures for any SQLite databases — no test SHALL write to the project's `data/` directory.
3. ALL validation logic SHALL be testable with synthetic `PortfolioTarget` instances — no live TWS connection needed (spec_generation_framework.md §5a).

### NFR-4: Thread Safety

1. THE `PortfolioRiskPolicy` SHALL be safe for concurrent use from the asyncio event loop thread. Since `validate()` is synchronous and takes all data as parameters (no shared mutable state), it is inherently thread-safe.

### NFR-5: Cross-Platform

1. All file paths SHALL use `pathlib.Path` (tech_constraints.md §7).
2. No OS-specific code SHALL be introduced.

---

## Edge Cases & Failure Modes

### EC-1: Empty PortfolioTarget (All Cash)
- `PortfolioTarget.positions` is empty (strategy goes to 100% cash).
- Behavior: Weight sum is 0.0, which is ≤ 1.0. No per-position cap, no sector cap, no new positions (zero new). Turnover check computes exits for all current positions. All checks pass. `outcome="accepted"`.

### EC-2: All Checks Disabled (Default Config)
- `config.risk.portfolio` uses all defaults.
- Behavior: Weight sum check always runs (passes for any valid `PortfolioTarget`). Position weight cap = 100% → never triggers. Sector cap = 100% → never triggers. Turnover = 200% → never triggers. Max new positions = 500 → never triggers. `outcome="accepted"` for all valid portfolios.

### EC-3: Truncation Reduces Weight Sum Below Zero Positions
- Position cap of 5% on a portfolio with 25 positions each at 4% weight.
- Behavior: All positions are within the 5% cap. No truncation needed.

### EC-4: Sector Cap Truncation Creates New Weight Sum
- A sector has 3 positions totaling 60% weight, cap is 40%.
- Behavior: Each position in the sector is scaled by `40/60 = 0.667`. A position at 25% becomes 16.7%. Total portfolio weight decreases. No redistribution — freed weight is cash.

### EC-5: Turnover Limit With Complete Portfolio Rotation
- Strategy wants to sell all 20 current positions and buy 20 completely new ones. One-way turnover = 100%.
- Behavior: If `max_turnover_pct = 50.0`, the `"truncate"` policy scales all weight changes by `alpha = 0.5`. Each position moves 50% toward its target. The rebalance proceeds partially; the next cycle continues the transition.

### EC-6: Strategy Override Fully Replaces Global
- Global config has `max_position_weight_pct: 10.0, violation_policy: "reject"`. Strategy override has `max_position_weight_pct: 20.0`.
- Behavior: Strategy uses `max_position_weight_pct: 20.0` (from override) and `violation_policy: "reject"` (from global — the override did not specify a different policy, so it falls back to global).

### EC-7: Missing Sector Map with Sector Cap Enabled
- `max_sector_weight_pct: 40.0` is set, but the strategy's `PortfolioTarget.metadata` has no `"sector_map"` key.
- Behavior: Sector cap check is skipped for this cycle with a WARNING log. Other checks still apply.

### EC-8: Sector Map with Unknown Symbols
- `sector_map` has `{"AAPL": "Tech", "MSFT": "Tech"}` but `PortfolioTarget.positions` contains `{"AAPL": 0.1, "MSFT": 0.1, "GOOG": 0.1}`.
- Behavior: `GOOG` classified under `"_unclassified"` sector. If `_unclassified` sector exceeds the cap, it is treated the same as any named sector.

### EC-9: Truncation Creates Zero-Weight Positions
- Position cap is 1% and a position has 0.8% weight (within cap) — no truncation. But if max new positions drops a position, its weight becomes 0.0.
- Behavior: Positions with weight 0.0 after truncation are retained in the modified `PortfolioTarget` — the delta engine already handles zero-weight entries as full exits.

### EC-10: Validation with Zero Portfolio Equity
- `portfolio_equity` is zero (e.g., no capital allocated).
- Behavior: Turnover computation requires current weights from the virtual ledger. With zero equity, current weights are all 0.0. Only new-position and weight-cap checks apply. The scheduler already aborts on zero equity before reaching portfolio validation (Feature 8.2 Requirement 7 AC-1), so this is a defensive edge case.
- **Design verification required**: The Integration Matrix in `design.md` MUST verify against the actual `UniverseRebalanceScheduler._run_rebalance_cycle()` code that the zero-equity abort precedes the `validate()` call, per `spec_generation_framework.md` §2.

### EC-11: Concurrent Rebalance and Validation
- Two universe strategies validate simultaneously.
- Behavior: Each `validate()` call is independent — it reads from the virtual ledger (shallow copy) and the `PortfolioTarget` passed to it. No shared mutable state. No concurrency issue (and Feature 8.2 already schedules rebalances sequentially).

### EC-12: Kill Switch During Validation
- Kill switch fires while `validate()` is running.
- Behavior: `validate()` is synchronous and runs in microseconds (pure arithmetic). The kill switch check happens in the scheduler before and after the validation call. No mid-validation kill switch check is needed.

### EC-13: Multiple Truncation Steps Interact
- Portfolio has a position at 15% weight, cap is 10%. Also, the sector containing that position is at 50%, cap is 40%.
- Behavior: Position cap truncation runs first (15% → 10%). Then sector cap truncation runs on the already-reduced portfolio. If the sector is still above 40% after position truncation, proportional sector reduction applies. Sequential application ensures all constraints are satisfied.

### EC-14: Invalid Snapshot Prices (NaN, Inf, Zero, Negative)
- `snapshot_prices` contains `{"AAPL": float("nan"), "MSFT": 0.0, "GOOG": -5.0, "AMZN": 150.0}`.
- Behavior: `AAPL` excluded (NaN fails `to_execution_decimal()`), `MSFT` excluded (zero price), `GOOG` excluded (negative price), `AMZN` retained. Each excluded symbol logged at `[ORDER.MGMT] WARNING`. Turnover current weights computed using only symbols with valid positive prices. If all snapshot prices are invalid, current weights are all 0.0 (treated as if no current positions exist for turnover purposes).

### EC-15: Sector Map with Invalid Value Types
- `sector_map` contains `{"AAPL": "Tech", "MSFT": 42, "GOOG": "", "AMZN": None}`.
- Behavior: `AAPL` classified under `"Tech"`. `MSFT` (non-string value 42), `GOOG` (empty string), and `AMZN` (None) classified under `"_unclassified"`. Each reclassification logged at `[ORDER.MGMT] WARNING`. Sector cap check proceeds with two sectors: `"Tech"` (AAPL) and `"_unclassified"` (MSFT + GOOG + AMZN).

