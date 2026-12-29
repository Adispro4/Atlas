# Implementation Plan: Portfolio-Level Risk Policy (Feature 8.3)

## Overview

Leaf-first implementation delivering the `PortfolioRiskPolicy` validation class in `src/execution/portfolio_risk.py`, along with its supporting frozen dataclasses (`PortfolioValidationResult`, `PortfolioViolation`), new Pydantic config models (`PortfolioRiskConfig`, `PortfolioRiskOverrideConfig`), and backward-compatible modifications to `RiskConfig`, `StatePersistence`, `UniverseRebalanceScheduler`, and `src/execution/__init__.py`. Layer 1 builds three independent frozen dataclasses (`PortfolioViolation`, `PortfolioValidationResult`, `_ResolvedPortfolioConfig`) as pure data models with zero dependencies beyond stdlib and `src/strategy/models.py`. Layer 2 adds the Pydantic config models (`PortfolioRiskOverrideConfig`, `PortfolioRiskConfig`) to `src/core/config.py` and extends `RiskConfig` with a `portfolio` field, including the `model_validator` for strategy name pattern enforcement. Layer 3 builds the `PortfolioRiskPolicy` constructor with Decimal threshold pre-conversion and all private helper methods: `_resolve_config()` for strategy override resolution with None-coalescing, `_validate_snapshot_prices()` for NaN/Inf/zero/negative price filtering via `to_execution_decimal()`, `_build_sector_map()` for item-level sector classification with `_unclassified` fallback, and `_compute_current_weights()` from virtual ledger positions. Layer 4 implements the five individual constraint checks as private methods — `_check_weight_sum()` (always-active, always-rejects), `_check_position_weight_cap()` with truncation-to-cap, `_check_sector_cap()` with proportional intra-sector scaling, `_check_turnover()` with alpha blending toward current weights, `_check_max_new_positions()` with smallest-weight-first drop — plus the `_rebuild_portfolio_target()` static helper. Layer 5 assembles the public `validate()` orchestrator with policy-specific control flow: reject short-circuits on first failure, truncate applies all four checks sequentially then re-verifies, warn evaluates all checks without short-circuiting. Layer 6 implements all 14 correctness property-based tests from the design document using Hypothesis. Layer 7 integrates with the package: adds `"portfolio_risk_rejection"` to `StatePersistence._VALID_EVENT_TYPES`, inserts the `PortfolioRiskPolicy.validate()` call into `UniverseRebalanceScheduler._run_rebalance_cycle()` between step 6 and step 7, updates `src/execution/__init__.py` exports, and adds the orphaned override warning validator on `SystemConfig`. Layer 8 runs the full verification gate: complete test suite, ruff, lint-imports, and 100% coverage target for `src/execution/portfolio_risk.py`.

## Tasks

- [x] 1. Layer 1 — Independent frozen dataclasses (zero internal dependencies)
  - [x] 1.1 Create `src/execution/portfolio_risk.py` module with `PortfolioViolation` and `PortfolioValidationResult` frozen dataclasses
    - Create `src/execution/portfolio_risk.py` with module docstring describing the portfolio-level risk validation engine for universe strategies (US-07).
    - Add imports: `dataclasses`, `decimal.Decimal`, `logging`, `re`, `typing.Literal` (for type annotations), `src.strategy.models.PortfolioTarget`.
    - Add module-level `logger = logging.getLogger(__name__)` and domain constant `_ORDER_DOMAIN = {"domain": "[ORDER.MGMT]"}`.
    - Add module-level Decimal sentinels: `_ZERO = Decimal("0")`, `_ONE = Decimal("1")`, `_HUNDRED = Decimal("100")`, `_EPSILON = Decimal("1e-9")`.
    - Implement `PortfolioViolation` as a `@dataclass(frozen=True)` with fields: `check_name: str` (one of `"weight_sum"`, `"position_weight_cap"`, `"sector_cap"`, `"turnover"`, `"max_new_positions"`), `detail: str`, `actual_value: float`, `limit_value: float`, `symbols: list[str]`.
    - Implement `PortfolioValidationResult` as a `@dataclass(frozen=True)` with fields: `outcome: str` (one of `"accepted"`, `"rejected"`, `"truncated"`), `portfolio_target: PortfolioTarget`, `violations: list[PortfolioViolation]`.
    - Add `__all__: list[str]` containing at minimum `"PortfolioRiskPolicy"`, `"PortfolioValidationResult"`, `"PortfolioViolation"`, alphabetically sorted.
    - _Requirements: 10.1, 10.2, 10.3, 13.1, 13.5_
    - **Requirement Trace**: Req 10.1, 10.2, 10.3, 13.1, 13.5
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: None (new leaf module)
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Low

  - [x] 1.2 Add `_ResolvedPortfolioConfig` internal frozen dataclass to `src/execution/portfolio_risk.py`
    - Implement `_ResolvedPortfolioConfig` as a `@dataclass(frozen=True)` with fields: `violation_policy: str` (`"reject"` | `"truncate"` | `"warn"`), `max_position_weight: Decimal` (derived from `max_position_weight_pct / 100`), `max_sector_weight: Decimal`, `max_turnover: Decimal`, `max_new_positions: int`, `position_cap_enabled: bool` (`max_position_weight_pct < 100.0`), `sector_cap_enabled: bool`, `turnover_enabled: bool`, `new_positions_enabled: bool`.
    - This is a private internal dataclass — it merges strategy-specific overrides with global defaults and pre-computes the enabled/disabled flags and the Decimal-converted ratio values. Not included in `__all__`.
    - _Requirements: 9.2, 9.3_
    - **Requirement Trace**: Req 9.2, 9.3
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Task 1.1 must be complete (module exists)
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Low

  - [x]* 1.3 Write unit tests for `PortfolioViolation`, `PortfolioValidationResult`, and `_ResolvedPortfolioConfig`
    - Test `PortfolioViolation` construction with valid fields produces a frozen instance. Test immutability: assigning to any field raises `FrozenInstanceError`. Test all five valid `check_name` values.
    - Test `PortfolioValidationResult` construction with `outcome="accepted"`, empty violations list, and a `PortfolioTarget`. Test immutability. Test all three valid `outcome` values.
    - Test `PortfolioValidationResult` with `outcome="truncated"` stores a modified `PortfolioTarget`.
    - Test `_ResolvedPortfolioConfig` construction with Decimal thresholds. Test `position_cap_enabled` is `True` when `max_position_weight < Decimal("1")` and `False` when equal to `Decimal("1")`. Same for other enabled flags.
    - Test `_ResolvedPortfolioConfig` is frozen.
    - _Requirements: 10.1, 10.2, 10.3, 9.2_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk.py`
    - **Dependencies**: Tasks 1.1, 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk.py -v -k "dataclass"`
    - **Estimated Complexity**: Low

- [x] 2. Checkpoint — Verify Layer 1
  - Ensure all checks pass: `ruff check src/execution/portfolio_risk.py` (zero violations), `pytest tests/unit/execution/test_portfolio_risk.py -x --tb=short` (zero failures).

- [x] 3. Layer 2 — Pydantic config models and RiskConfig extension
  - [x] 3.1 Add `PortfolioRiskOverrideConfig` and `PortfolioRiskConfig` Pydantic models to `src/core/config.py`
    - Add `PortfolioRiskOverrideConfig(BaseModel)` with `model_config = {"frozen": True}` and all fields `Optional` (default `None`): `violation_policy: Literal["reject", "truncate", "warn"] | None = None`, `max_position_weight_pct: float | None = Field(default=None, gt=0.0, le=100.0)`, `max_sector_weight_pct: float | None = Field(default=None, gt=0.0, le=100.0)`, `max_turnover_pct: float | None = Field(default=None, gt=0.0, le=200.0)`, `max_new_positions: int | None = Field(default=None, ge=0, le=500)`.
    - Add `PortfolioRiskConfig(BaseModel)` with `model_config = {"frozen": True}` and fields: `violation_policy: Literal["reject", "truncate", "warn"]` (default `"warn"`), `max_position_weight_pct: float = Field(default=100.0, gt=0.0, le=100.0)`, `max_sector_weight_pct: float = Field(default=100.0, gt=0.0, le=100.0)`, `max_turnover_pct: float = Field(default=200.0, gt=0.0, le=200.0)`, `max_new_positions: int = Field(default=500, ge=0, le=500)`, `strategy_overrides: dict[str, PortfolioRiskOverrideConfig] = Field(default_factory=dict)`.
    - Add a `@model_validator(mode="after")` named `_validate_override_keys` on `PortfolioRiskConfig` that validates every key in `strategy_overrides` matches the strategy name pattern `^[a-z][a-z0-9_]{0,63}$`. Raise `ValueError` on mismatch, identifying the invalid key.
    - _Requirements: 11.1, 11.2, 9.4_
    - **Requirement Trace**: Req 11.1, 11.2, 9.4
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (leaf addition to existing module)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Extend `RiskConfig` with `portfolio: PortfolioRiskConfig` field in `src/core/config.py`
    - Add `portfolio: PortfolioRiskConfig = Field(default_factory=PortfolioRiskConfig)` to the existing `RiskConfig` model.
    - This ensures backward compatibility: when `risk.portfolio` is absent from the YAML file, all portfolio checks default to disabled (position cap 100%, sector cap 100%, turnover 200%, max new positions 500, violation policy `"warn"`).
    - The existing `concentration_limit_pct: float = Field(default=30.0, gt=0, le=100)` field remains unchanged — it already serves as the configurable Gate 6 threshold per Requirement 7.
    - _Requirements: 11.3, 11.5, 7.1, 7.2, NFR-2.2, NFR-2.3_
    - **Requirement Trace**: Req 11.3, 11.5, 7.1, 7.2, NFR-2.2, NFR-2.3
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x]* 3.3 Write unit tests for config models and backward compatibility
    - Test `PortfolioRiskConfig()` with no arguments produces all-disabled defaults: `violation_policy="warn"`, `max_position_weight_pct=100.0`, `max_sector_weight_pct=100.0`, `max_turnover_pct=200.0`, `max_new_positions=500`, `strategy_overrides={}`.
    - Test `PortfolioRiskConfig` with custom values: `violation_policy="reject"`, `max_position_weight_pct=10.0`.
    - Test `PortfolioRiskConfig` validation rejects out-of-range values: `max_position_weight_pct=0.0` (gt=0), `max_position_weight_pct=101.0` (le=100), `max_turnover_pct=-1.0`, `max_new_positions=-1`.
    - Test `PortfolioRiskConfig` validation rejects invalid `violation_policy` value (e.g. `"ignore"`).
    - Test `PortfolioRiskOverrideConfig` with all `None` fields → construction succeeds.
    - Test `PortfolioRiskOverrideConfig` with partial overrides (e.g. `max_position_weight_pct=5.0`, rest `None`).
    - Test `PortfolioRiskOverrideConfig` validation rejects out-of-range values for non-None fields.
    - Test `strategy_overrides` model validator: valid key `"my_momentum"` passes, invalid key `"My-Strategy"` raises `ValueError`, empty string raises, key exceeding 64 chars raises.
    - Test `RiskConfig` with no `portfolio` key → defaults to `PortfolioRiskConfig()` (backward compatibility).
    - Test full `SystemConfig` YAML loading with and without `risk.portfolio` section → both load successfully.
    - Test `PortfolioRiskConfig` is frozen (immutable).
    - _Requirements: 11.1, 11.2, 11.3, 11.5, 9.4, NFR-2.2, NFR-2.3_
    - **Files Modified**: `tests/unit/core/test_config_portfolio_risk.py`
    - **Dependencies**: Tasks 3.1, 3.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_config_portfolio_risk.py -v --tb=short`
    - **Estimated Complexity**: Medium

- [x] 4. Checkpoint — Verify Layer 2
  - Ensure all checks pass: `ruff check src/core/config.py` (zero violations), `pytest tests/unit/core/test_config_portfolio_risk.py tests/unit/core/test_config.py -x --tb=short` (zero failures, including all pre-existing config tests — zero regressions).

- [x] 5. Layer 3 — PortfolioRiskPolicy constructor and private helpers
  - [x] 5.1 Implement `PortfolioRiskPolicy.__init__()` with Decimal threshold pre-conversion in `src/execution/portfolio_risk.py`
    - Add imports for `SystemConfig`, `to_execution_decimal`, `PrecisionError`, `VirtualLedger`, `VirtualPosition`.
    - Implement `__init__(self, config: SystemConfig, virtual_ledger: VirtualLedger) -> None` per design.md §Components:
      - Store `self._config = config` and `self._virtual_ledger = virtual_ledger`.
      - Pre-convert global thresholds from `config.risk.portfolio` to `Decimal` at construction time: `self._global_max_position_weight = Decimal(str(pc.max_position_weight_pct)) / _HUNDRED`, and likewise for sector weight, turnover. Store `self._global_violation_policy`, `self._global_max_new_positions`, and four `_enabled` boolean flags.
    - The constructor receives only `SystemConfig` and `VirtualLedger` via constructor injection — no `LiveContext`, per Requirement 1 AC 2.
    - The constructor is pure validation and Decimal conversion — no I/O, no network, no database access.
    - _Requirements: 1.1, 1.2, 1.9, 13.4_
    - **Requirement Trace**: Req 1.1, 1.2, 1.9, 13.4
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Tasks 1.1, 1.2, 3.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Medium

  - [x] 5.2 Implement `_resolve_config()` private helper in `src/execution/portfolio_risk.py`
    - Implement `_resolve_config(self, strategy_name: str) -> _ResolvedPortfolioConfig`:
      - Look up `strategy_name` in `self._config.risk.portfolio.strategy_overrides`.
      - For each field in the override that is not `None`, use the override value. For each `None` field, fall back to the global default stored at construction time.
      - Convert any override pct values to `Decimal` via `Decimal(str(value)) / _HUNDRED` at resolution time.
      - Return a `_ResolvedPortfolioConfig` with all thresholds as Decimal and all enabled flags computed.
    - When the strategy name is not in `strategy_overrides`, return a `_ResolvedPortfolioConfig` built entirely from global defaults (pre-computed in constructor — no re-conversion needed).
    - _Requirements: 9.1, 9.2, 9.3, 3.7, 4.9, 5.7, 6.6, 8.6_
    - **Requirement Trace**: Req 9.1, 9.2, 9.3, 3.7, 4.9, 5.7, 6.6, 8.6
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Low

  - [x] 5.3 Implement `_validate_snapshot_prices()` private helper in `src/execution/portfolio_risk.py`
    - Implement `_validate_snapshot_prices(self, snapshot_prices: dict[str, float]) -> dict[str, Decimal]`:
      - Iterate each `(symbol, price)` pair in `snapshot_prices`.
      - Attempt `to_execution_decimal(price)`. If `PrecisionError` is raised (NaN, Inf), log `[ORDER.MGMT] WARNING` identifying the symbol and raw value, skip the symbol.
      - If the converted Decimal price is zero or negative, log `[ORDER.MGMT] WARNING` identifying the symbol and value, skip the symbol.
      - Return a dict of only valid `{symbol: Decimal(price)}` entries.
    - This guard applies to ALL snapshot prices used by `validate()`, not just the turnover check, per Requirement 5 AC 10.
    - _Requirements: 5.10, EC-14_
    - **Requirement Trace**: Req 5.10, EC-14
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Low

  - [x] 5.4 Implement `_build_sector_map()` private helper in `src/execution/portfolio_risk.py`
    - Implement `_build_sector_map(self, metadata: dict[str, object], position_symbols: set[str], strategy_name: str) -> dict[str, str] | None`:
      - Extract `raw = metadata.get("sector_map")`.
      - If `raw` is `None`, not a `dict`, or empty, log `[ORDER.MGMT] WARNING` indicating sector cap enforcement is skipped because no sector map was provided. Return `None`.
      - For each symbol in `position_symbols` (positions with weight > 0.0): look up `sector = raw.get(sym)`. If `sector` is `None` (missing key), classify as `"_unclassified"`. If `sector` is not a `str` or is an empty string, log `[ORDER.MGMT] WARNING` identifying the symbol and invalid value, classify as `"_unclassified"`. Otherwise store the sector label.
      - Return the validated `{symbol: sector_label}` dict.
    - _Requirements: 4.3, 4.4, EC-7, EC-8, EC-15_
    - **Requirement Trace**: Req 4.3, 4.4, EC-7, EC-8, EC-15
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Low

  - [x] 5.5 Implement `_compute_current_weights()` private helper in `src/execution/portfolio_risk.py`
    - Implement `_compute_current_weights(self, strategy_name: str, validated_prices: dict[str, Decimal], portfolio_equity: Decimal) -> dict[str, Decimal]`:
      - If `portfolio_equity <= _ZERO`, return empty dict (current weights all zero — caller handles the zero-equity edge case).
      - Call `self._virtual_ledger.get_positions_for_strategy(strategy_name)` to get current positions.
      - For each position with `quantity != 0` (non-FLAT): look up the symbol in `validated_prices`. If missing, log `[ORDER.MGMT] WARNING` and skip. Compute `weight = (abs(quantity) * price) / portfolio_equity`. Store in result dict.
      - Return `{symbol: Decimal(weight)}` for symbols with valid prices.
    - _Requirements: 5.3, 5.9_
    - **Requirement Trace**: Req 5.3, 5.9
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Low

  - [x]* 5.6 Write unit tests for constructor and all private helpers
    - Test `PortfolioRiskPolicy` construction with default config → global thresholds are Decimal, enabled flags all `False`.
    - Test construction with custom config (`max_position_weight_pct=10.0`) → `_global_max_position_weight` is `Decimal("0.10")`, `_global_position_cap_enabled` is `True`.
    - Test `_resolve_config()` with no override → returns global defaults.
    - Test `_resolve_config()` with partial override (only `max_position_weight_pct=20.0`, rest `None`) → position weight from override, all other fields from global.
    - Test `_resolve_config()` with full override → all fields from override.
    - Test `_validate_snapshot_prices()` with all valid prices → all retained.
    - Test `_validate_snapshot_prices()` with NaN → excluded with WARNING.
    - Test `_validate_snapshot_prices()` with Inf → excluded.
    - Test `_validate_snapshot_prices()` with zero → excluded.
    - Test `_validate_snapshot_prices()` with negative → excluded.
    - Test `_validate_snapshot_prices()` with mix of valid and invalid → only valid retained.
    - Test `_build_sector_map()` with valid `sector_map` → correct mapping.
    - Test `_build_sector_map()` with missing `sector_map` key → returns `None`, WARNING logged.
    - Test `_build_sector_map()` with empty dict → returns `None`.
    - Test `_build_sector_map()` with non-dict value → returns `None`.
    - Test `_build_sector_map()` with symbol not in sector_map → classified as `"_unclassified"`.
    - Test `_build_sector_map()` with non-string sector value (int, None, empty string) → reclassified to `"_unclassified"` with WARNING.
    - Test `_compute_current_weights()` with no positions → empty dict.
    - Test `_compute_current_weights()` with one LONG position → correct weight.
    - Test `_compute_current_weights()` with FLAT position → excluded.
    - Test `_compute_current_weights()` with symbol missing from validated_prices → excluded with WARNING.
    - Test `_compute_current_weights()` with zero equity → empty dict.
    - _Requirements: 1.2, 1.9, 4.3, 4.4, 5.3, 5.9, 5.10, 9.2, EC-7, EC-8, EC-10, EC-14, EC-15_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk.py`
    - **Dependencies**: Tasks 5.1, 5.2, 5.3, 5.4, 5.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk.py -v -k "constructor or resolve_config or validate_snapshot or build_sector or compute_current"`
    - **Estimated Complexity**: Medium

- [x] 6. Checkpoint — Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/portfolio_risk.py` (zero violations), `pytest tests/unit/execution/test_portfolio_risk.py -x --tb=short` (zero failures).

- [x] 7. Layer 4 — Individual constraint check implementations
  - [x] 7.1 Implement `_check_weight_sum()` in `src/execution/portfolio_risk.py`
    - Implement `_check_weight_sum(self, positions: dict[str, float], strategy_name: str) -> PortfolioViolation | None`:
      - Convert each non-zero weight in `positions` to Decimal via `to_execution_decimal()`. If any conversion raises `PrecisionError`, return a `PortfolioViolation` with `check_name="weight_sum"`, reason `"weight_precision_error"`, including the offending symbol and raw value per Requirement 2 AC 4.
      - Sum the converted Decimal weights. If `total > _ONE + _EPSILON`, return a `PortfolioViolation` with `check_name="weight_sum"`, `actual_value=float(total)`, `limit_value=1.0`. Log `[ORDER.MGMT] WARNING` per Requirement 2 AC 5.
      - Otherwise return `None` (check passed).
    - This check is NOT governed by the violation policy — it always rejects, per Requirement 8 AC 5.
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5_
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Low

  - [x] 7.2 Implement `_check_position_weight_cap()` in `src/execution/portfolio_risk.py`
    - Implement `_check_position_weight_cap(self, positions: dict[str, float], cap: Decimal, policy: str, strategy_name: str) -> tuple[dict[str, float] | None, PortfolioViolation | None]`:
      - Iterate positions in alphabetical order by symbol (Requirement 3 AC 6).
      - For each position with weight > 0.0, convert to Decimal and compare against `cap`. A position violates when its weight is strictly greater than the cap.
      - Under `"reject"` policy: return `(None, violation)` on first violating symbol.
      - Under `"truncate"` policy: for each violating position, set weight to `float(cap)`. Freed weight is released as cash (not redistributed). Return `(modified_positions, violation)`.
      - Under `"warn"` policy: log `[ORDER.MGMT] WARNING` per violating position, return `(None, violation)` or `(None, None)` depending on whether any violations found.
    - When no positions violate the cap, return `(None, None)`.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6_
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.6
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Medium

  - [x] 7.3 Implement `_check_sector_cap()` in `src/execution/portfolio_risk.py`
    - Implement `_check_sector_cap(self, positions: dict[str, float], cap: Decimal, metadata: dict[str, object], strategy_name: str, policy: str) -> tuple[dict[str, float] | None, PortfolioViolation | None]`:
      - Call `_build_sector_map()`. If it returns `None` (missing/invalid sector map), return `(None, None)` — sector check skipped.
      - Aggregate position weights by sector using the validated sector map. Only include positions with weight > 0.0.
      - Evaluate sectors in alphabetical order of sector label (Requirement 4 AC 8).
      - Under `"reject"` policy: reject on first sector whose aggregate exceeds `cap`.
      - Under `"truncate"` policy: for each violating sector, scale every position in that sector by `cap / actual_sector_weight`, preserving relative intra-sector weights. Freed weight released as cash. Log `[ORDER.MGMT] WARNING` per truncated sector with sector label, original aggregate, post-truncation aggregate, position count, and cap.
      - Under `"warn"` policy: log `[ORDER.MGMT] WARNING` per violating sector, return unchanged.
    - _Requirements: 4.1, 4.2, 4.5, 4.6, 4.7, 4.8_
    - **Requirement Trace**: Req 4.1, 4.2, 4.5, 4.6, 4.7, 4.8
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Tasks 5.4, 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: High

  - [x] 7.4 Implement `_check_turnover()` in `src/execution/portfolio_risk.py`
    - Implement `_check_turnover(self, positions: dict[str, float], current_weights: dict[str, Decimal], limit: Decimal, policy: str, strategy_name: str, portfolio_equity: Decimal) -> tuple[dict[str, float] | None, PortfolioViolation | None]`:
      - If `portfolio_equity <= _ZERO`, log `[ORDER.MGMT] WARNING` and return `(None, None)` — turnover skipped per Requirement 5 AC 8.
      - Compute the union of all symbols in `positions` and `current_weights`.
      - For each symbol: `target_w = to_execution_decimal(positions.get(sym, 0.0))`, `current_w = current_weights.get(sym, _ZERO)`. Sum `abs(target_w - current_w)`.
      - One-way turnover = `total_abs_delta / Decimal("2")`.
      - If turnover exceeds `limit`:
        - Under `"reject"` policy: return violation with `"turnover_exceeded"`.
        - Under `"truncate"` policy: compute `alpha = limit / actual_turnover`. For every symbol in the union: `adjusted_weight = current_w + alpha * (target_w - current_w)`. Return modified positions.
        - Under `"warn"` policy: log WARNING, return unchanged.
    - _Requirements: 5.1, 5.2, 5.4, 5.5, 5.6, 5.8_
    - **Requirement Trace**: Req 5.1, 5.2, 5.4, 5.5, 5.6, 5.8
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: High

  - [x] 7.5 Implement `_check_max_new_positions()` in `src/execution/portfolio_risk.py`
    - Implement `_check_max_new_positions(self, positions: dict[str, float], limit: int, strategy_name: str, policy: str) -> tuple[dict[str, float] | None, PortfolioViolation | None]`:
      - Get current positions from virtual ledger via `self._virtual_ledger.get_positions_for_strategy(strategy_name)`.
      - Count new positions: symbols in `positions` with weight > 0.0 that do NOT have an existing position with `quantity > 0` (non-zero, non-FLAT) in the virtual ledger. Symbols absent from the ledger or present with quantity zero count as new.
      - If count exceeds `limit`:
        - Under `"reject"` policy: return violation with `"too_many_new_positions"`.
        - Under `"truncate"` policy: sort new positions ascending by weight (ties broken alphabetically by symbol). Drop the excess (smallest-weight-first) by setting their weight to 0.0 in the modified positions dict. Record dropped symbols in the violation's `symbols` field. Freed weight released as cash.
        - Under `"warn"` policy: log WARNING, return unchanged.
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5_
    - **Requirement Trace**: Req 6.1, 6.2, 6.3, 6.4, 6.5
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Medium

  - [x] 7.6 Implement `_rebuild_portfolio_target()` static helper in `src/execution/portfolio_risk.py`
    - Implement `@staticmethod _rebuild_portfolio_target(original: PortfolioTarget, new_positions: dict[str, float]) -> PortfolioTarget`:
      - Construct a new `PortfolioTarget` with `positions=new_positions`, preserving `confidence` and `metadata` from the original.
      - The new `PortfolioTarget` is a separate instance — the original is never mutated (Requirement 1 AC 8).
    - _Requirements: 1.8, 10.3_
    - **Requirement Trace**: Req 1.8, 10.3
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: Low

  - [x]* 7.7 Write unit tests for `_check_weight_sum()`
    - Test weight sum exactly 1.0 → passes (no violation).
    - Test weight sum 1.0 + 1e-10 (within epsilon) → passes.
    - Test weight sum 1.0 + 2e-9 (exceeds epsilon) → rejected with `check_name="weight_sum"`.
    - Test weight sum 0.5 → passes.
    - Test empty positions → passes (sum is 0).
    - Test positions with 0.0 weights (exit signals) → excluded from sum.
    - Test NaN weight → rejected with `"weight_precision_error"`.
    - Test rejection logs `[ORDER.MGMT] WARNING`.
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk.py -v -k "check_weight_sum"`
    - **Estimated Complexity**: Low

  - [x]* 7.8 Write unit tests for `_check_position_weight_cap()` (all three policies)
    - Test all positions within cap → no violation.
    - Test one position exceeds cap, `"reject"` policy → violation with `"position_weight_exceeded"`, violating symbol in details.
    - Test one position exceeds cap, `"truncate"` policy → modified positions with that position capped, total weight decreased.
    - Test one position exceeds cap, `"warn"` policy → WARNING logged, positions unchanged.
    - Test multiple positions exceed cap, `"reject"` → rejects on first in alphabetical order.
    - Test multiple positions exceed cap, `"truncate"` → each capped independently, weight freed as cash.
    - Test position weight exactly equal to cap → NOT a violation.
    - Test positions with weight 0.0 → skipped.
    - Test alphabetical processing order verified via log order.
    - _Requirements: 3.1, 3.3, 3.4, 3.5, 3.6_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk.py -v -k "check_position_weight_cap"`
    - **Estimated Complexity**: Medium

  - [x]* 7.9 Write unit tests for `_check_sector_cap()` (all three policies)
    - Test single sector within cap → no violation.
    - Test single sector exceeds cap, `"reject"` → violation with `"sector_weight_exceeded"`, sector label and aggregate weight in details.
    - Test single sector exceeds cap, `"truncate"` → all positions in sector scaled by `cap / actual_sector_weight`. Relative intra-sector weights preserved. Example: sector at 60%, cap at 40%, two positions at 25% and 35% → scaled to 16.67% and 23.33%.
    - Test `"warn"` policy → WARNING per sector, unchanged.
    - Test multiple sectors exceed cap, `"reject"` → rejects on first in alphabetical sector order.
    - Test multiple sectors exceed cap, `"truncate"` → each sector truncated independently.
    - Test `_unclassified` sector subject to same cap.
    - Test missing sector_map → check skipped with WARNING, no violation.
    - _Requirements: 4.1, 4.5, 4.6, 4.7, 4.8, EC-4, EC-7_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk.py`
    - **Dependencies**: Task 7.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk.py -v -k "check_sector_cap"`
    - **Estimated Complexity**: Medium

  - [x]* 7.10 Write unit tests for `_check_turnover()` (all three policies)
    - Test turnover within limit → no violation.
    - Test turnover exceeds limit, `"reject"` → violation with `"turnover_exceeded"`.
    - Test turnover exceeds limit, `"truncate"` → all weights blended toward current via alpha. Example: current `{A: 0.3}`, target `{A: 0.0, B: 0.5}`, limit 25% → `alpha = 0.25 / actual_turnover`, adjusted weights computed per formula.
    - Test `"warn"` policy → WARNING logged, unchanged.
    - Test complete portfolio rotation (sell all, buy all new) → 100% turnover.
    - Test zero equity → turnover check skipped with WARNING.
    - Test symbol in virtual ledger without snapshot price → excluded from current weights with WARNING.
    - _Requirements: 5.1, 5.4, 5.5, 5.6, 5.8, 5.9, EC-5, EC-10_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk.py`
    - **Dependencies**: Task 7.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk.py -v -k "check_turnover"`
    - **Estimated Complexity**: Medium

  - [x]* 7.11 Write unit tests for `_check_max_new_positions()` (all three policies)
    - Test new position count within limit → no violation.
    - Test new position count exceeds limit, `"reject"` → violation with `"too_many_new_positions"`.
    - Test new position count exceeds limit, `"truncate"` → smallest-weight new positions dropped. Verify drop order: ascending weight, ties alphabetical.
    - Test `"warn"` policy → WARNING logged, unchanged.
    - Test symbol absent from ledger → counted as new.
    - Test symbol in ledger with quantity 0 (FLAT) → counted as new.
    - Test symbol in ledger with non-zero quantity → NOT counted as new.
    - Test dropped symbols appear in violation's `symbols` field.
    - _Requirements: 6.1, 6.3, 6.4, 6.5_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk.py`
    - **Dependencies**: Task 7.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk.py -v -k "check_max_new_positions"`
    - **Estimated Complexity**: Medium

  - [x]* 7.12 Write unit tests for `_rebuild_portfolio_target()`
    - Test modified positions produce a new `PortfolioTarget` with the given positions, same confidence and metadata.
    - Test original `PortfolioTarget` is NOT mutated after rebuild.
    - Test rebuilt target passes Pydantic validation (non-negative weights, sum ≤ 1.0).
    - _Requirements: 1.8, 10.3_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk.py`
    - **Dependencies**: Task 7.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk.py -v -k "rebuild_portfolio_target"`
    - **Estimated Complexity**: Low

- [x] 8. Checkpoint — Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/portfolio_risk.py` (zero violations), `pytest tests/unit/execution/test_portfolio_risk.py -x --tb=short` (zero failures).

- [x] 9. Layer 5 — `validate()` orchestrator with policy-specific control flow
  - [x] 9.1 Implement `validate()` public method in `src/execution/portfolio_risk.py`
    - Implement `validate(self, strategy_name: str, portfolio_target: PortfolioTarget, snapshot_prices: dict[str, float], portfolio_equity: Decimal) -> PortfolioValidationResult` per design.md §Components:
      - Step 1: Resolve config via `_resolve_config(strategy_name)`.
      - Step 2: Always-active weight sum check via `_check_weight_sum()`. If violation returned, immediately return `PortfolioValidationResult(outcome="rejected", portfolio_target=portfolio_target, violations=[violation])` regardless of policy.
      - Step 3: Validate snapshot prices via `_validate_snapshot_prices()`.
      - Step 4: Compute current weights via `_compute_current_weights()`.
      - Step 5: Dispatch to policy-specific control flow based on `resolved.violation_policy`:
        - `"reject"` mode: evaluate policy-governed checks in order (position cap → sector cap → turnover → max new positions). Return `"rejected"` on the first violation with exactly 1 violation entry.
        - `"truncate"` mode: apply all four checks sequentially, where each step operates on the modified positions from the preceding step. After all four steps, run post-truncation re-verification: re-check all constraints on the resulting positions. If all pass, return `"truncated"` with the modified target. If any constraint remains violated, return `"rejected"` per Requirement 8 AC 7.
        - `"warn"` mode: evaluate ALL four checks without short-circuiting. Return `"accepted"` with the original target and all violations in the list.
      - Step 6: Log the validation outcome at `[ORDER.MGMT] INFO` per Requirement 12 AC 1.
    - The `validate()` method does NOT mutate the input `PortfolioTarget`, `SystemConfig`, or `VirtualLedger` per Requirement 1 AC 8.
    - Only enabled checks are evaluated: if `position_cap_enabled` is `False`, the position cap check is skipped entirely (default config → no check fires).
    - _Requirements: 1.3, 1.7, 1.8, 8.1, 8.2, 8.3, 8.4, 8.5, 8.7, 10.4, 10.5, 12.1, 12.2, 12.3, NFR-1.1, NFR-4.1_
    - **Requirement Trace**: Req 1.3, 1.7, 1.8, 8.1, 8.2, 8.3, 8.4, 8.5, 8.7, 10.4, 10.5, 12.1, 12.2, 12.3
    - **Files Modified**: `src/execution/portfolio_risk.py`
    - **Dependencies**: Tasks 7.1, 7.2, 7.3, 7.4, 7.5, 7.6 must be complete
    - **Testing Criteria**: `ruff check src/execution/portfolio_risk.py`
    - **Estimated Complexity**: High

  - [x]* 9.2 Write unit tests for `validate()` end-to-end flows
    - Test default config (all disabled) with valid portfolio → `"accepted"`, empty violations (EC-2).
    - Test empty `PortfolioTarget.positions` (all cash) → `"accepted"` (EC-1).
    - Test weight sum exceeds 1.0 → always rejected regardless of policy.
    - Test `"reject"` policy with multiple violations → exactly 1 violation, first in check order.
    - Test `"truncate"` policy → modified positions returned, all constraints satisfied on output.
    - Test `"truncate"` with post-truncation re-verify failure → `"rejected"` (EC-13 variant).
    - Test `"warn"` policy with multiple violations → all violations reported, original target unchanged.
    - Test strategy override applied correctly in full flow.
    - Test weight precision error on any position → rejected with `"weight_precision_error"`.
    - Test validation with zero portfolio equity → turnover skipped (EC-10).
    - Test multiple truncation steps interacting: position cap then sector cap (EC-13).
    - Test logging: outcome logged at `[ORDER.MGMT] INFO`, violations at WARNING.
    - Test non-mutation: original `PortfolioTarget.positions` dict is unchanged after `validate()`.
    - Test `"truncated"` output has all weights ≥ 0 and sum ≤ 1.0.
    - _Requirements: 1.3, 1.4, 1.5, 1.6, 1.8, 8.1, 8.2, 8.3, 8.4, 8.5, 8.7, 10.1, 10.3, 10.4, 10.5, 12.1, 12.2, 12.3, EC-1, EC-2, EC-10, EC-13, NFR-2.1_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk.py -v -k "validate"`
    - **Estimated Complexity**: High

- [x] 10. Checkpoint — Verify Layer 5
  - Ensure all checks pass: `ruff check src/execution/portfolio_risk.py` (zero violations), `pytest tests/unit/execution/test_portfolio_risk.py -x --tb=short` (zero failures).

- [x] 11. Layer 6 — Property-based tests (Hypothesis)
  - [x]* 11.1 Write property test for weight sum invariant always enforced (Property 1)
    - **Property 1: Weight sum invariant always enforced**
    - For any `PortfolioTarget` where the Decimal-precision sum of non-zero weights exceeds `1.0 + 1e-9`, `validate()` SHALL return `outcome="rejected"` with `check_name="weight_sum"`, regardless of the configured `violation_policy`. Generate random positions dicts with sums both above and below threshold, test with all three policies.
    - Minimum 100 iterations.
    - Use `@settings(deadline=timedelta(milliseconds=100))` to catch unexpected O(n²) performance regressions. Generate portfolios with up to 500 symbols to exercise the full NFR-1 budget path.
    - **Validates: Requirements 2.1, 2.2, 8.5**
    - _Requirements: 2.1, 2.2, 8.5_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_1"`
    - **Estimated Complexity**: Medium

  - [x]* 11.2 Write property test for non-mutation of inputs (Property 2)
    - **Property 2: Non-mutation of inputs**
    - For any inputs to `validate()`, the original `PortfolioTarget.positions` dict, the `SystemConfig`, and the `VirtualLedger` SHALL be byte-identical before and after the call. Deep-copy inputs before calling `validate()`, assert equality after.
    - Minimum 100 iterations.
    - **Validates: Requirements 1.8**
    - _Requirements: 1.8_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_2"`
    - **Estimated Complexity**: Medium

  - [x]* 11.3 Write property test for truncated output weight invariants (Property 3)
    - **Property 3: Truncated output weight invariants**
    - For any `PortfolioValidationResult` with `outcome="truncated"`, the returned `portfolio_target` SHALL have: all position weights ≥ 0.0, all weights finite, and weight sum ≤ 1.0 + 1e-9. Generate random portfolios requiring truncation under various constraint combinations.
    - Minimum 100 iterations.
    - Use `@settings(deadline=timedelta(milliseconds=100))` to catch unexpected O(n²) performance regressions. Generate portfolios with up to 500 symbols to exercise the full NFR-1 budget path.
    - This property test serves as the implicit NFR-1 (5ms budget) regression guard — if any 500-symbol validation exceeds 100ms, Hypothesis will flag the deadline violation.
    - **Validates: Requirements 10.3**
    - _Requirements: 10.3_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_3"`
    - **Estimated Complexity**: Medium

  - [x]* 11.4 Write property test for position cap truncation correctness (Property 4)
    - **Property 4: Position cap truncation correctness**
    - For any portfolio with positions exceeding `max_position_weight_pct / 100` under `"truncate"` policy, every violating position's weight in the returned target SHALL equal the cap value, and the total weight SHALL decrease. Generate random portfolios with 1-20 positions and caps between 1%-50%.
    - Minimum 100 iterations.
    - Use `@settings(deadline=timedelta(milliseconds=100))` to catch unexpected O(n²) performance regressions. Generate portfolios with up to 500 symbols to exercise the full NFR-1 budget path.
    - **Validates: Requirements 3.4**
    - _Requirements: 3.4_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_4"`
    - **Estimated Complexity**: Medium

  - [x]* 11.5 Write property test for sector cap proportional reduction (Property 5)
    - **Property 5: Sector cap proportional reduction**
    - For any sector whose aggregate weight exceeds `max_sector_weight_pct / 100` under `"truncate"` policy, each position in that sector SHALL be scaled by `cap / actual_sector_weight`, preserving relative intra-sector weights. Generate random sector maps with 1-5 sectors.
    - Minimum 100 iterations.
    - Use `@settings(deadline=timedelta(milliseconds=100))` to catch unexpected O(n²) performance regressions. Generate portfolios with up to 500 symbols to exercise the full NFR-1 budget path.
    - **Validates: Requirements 4.6**
    - _Requirements: 4.6_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_5"`
    - **Estimated Complexity**: Medium

  - [x]* 11.6 Write property test for turnover alpha scaling (Property 6)
    - **Property 6: Turnover alpha scaling**
    - For any rebalance where one-way turnover exceeds `max_turnover_pct / 100` under `"truncate"` policy, every adjusted weight SHALL equal `current_weight + alpha × (target_weight - current_weight)` where `alpha = max_turnover / actual_turnover`. Generate random current and target positions.
    - Minimum 100 iterations.
    - Use `@settings(deadline=timedelta(milliseconds=100))` to catch unexpected O(n²) performance regressions. Generate portfolios with up to 500 symbols to exercise the full NFR-1 budget path.
    - **Validates: Requirements 5.5**
    - _Requirements: 5.5_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_6"`
    - **Estimated Complexity**: Medium

  - [x]* 11.7 Write property test for max new positions drop order (Property 7)
    - **Property 7: Max new positions drop order**
    - For any rebalance where new position count exceeds `max_new_positions` under `"truncate"` policy, the dropped positions SHALL be the ones with the smallest weights (ties broken alphabetically), and the remaining new positions SHALL have the largest weights. Generate random portfolios with variable new position counts.
    - Minimum 100 iterations.
    - **Validates: Requirements 6.4**
    - _Requirements: 6.4_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_7"`
    - **Estimated Complexity**: Medium

  - [x]* 11.8 Write property test for reject policy short-circuits on first violation (Property 8)
    - **Property 8: Reject policy short-circuits on first violation**
    - For any portfolio with multiple constraint violations under `"reject"` policy, the `violations` list SHALL contain exactly 1 entry, and it SHALL correspond to the first failing check in evaluation order (position cap → sector cap → turnover → max new positions). Generate portfolios violating multiple checks.
    - Minimum 100 iterations.
    - **Validates: Requirements 8.2, 10.4**
    - _Requirements: 8.2, 10.4_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_8"`
    - **Estimated Complexity**: Medium

  - [x]* 11.9 Write property test for warn policy reports all violations (Property 9)
    - **Property 9: Warn policy reports all violations**
    - For any portfolio with multiple constraint violations under `"warn"` policy, the `violations` list SHALL contain one entry per failed check, and the returned `portfolio_target` SHALL be the original unmodified target. Same generator as Property 8 but with `"warn"` policy.
    - Minimum 100 iterations.
    - **Validates: Requirements 8.4, 10.4**
    - _Requirements: 8.4, 10.4_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_9"`
    - **Estimated Complexity**: Medium

  - [x]* 11.10 Write property test for strategy override resolution (Property 10)
    - **Property 10: Strategy override resolution**
    - For any strategy name present in `strategy_overrides`, the resolved config SHALL use the override's value for each non-None field, and the global default for each None field. A strategy NOT in overrides SHALL use all global defaults. Generate random override configs with mix of None/non-None fields.
    - Minimum 100 iterations.
    - **Validates: Requirements 3.7, 4.9, 5.7, 6.6, 8.6, 9.2**
    - _Requirements: 3.7, 4.9, 5.7, 6.6, 8.6, 9.2_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_10"`
    - **Estimated Complexity**: Medium

  - [x]* 11.11 Write property test for deterministic processing order (Property 11)
    - **Property 11: Deterministic processing order**
    - For any portfolio, position cap violations SHALL be processed in alphabetical symbol order, sector cap violations in alphabetical sector order, and new position drops in ascending weight order (ties broken alphabetically). Run `validate()` twice with same inputs, verify identical results.
    - Minimum 100 iterations.
    - **Validates: Requirements 3.6, 4.8**
    - _Requirements: 3.6, 4.8_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_11"`
    - **Estimated Complexity**: Low

  - [x]* 11.12 Write property test for post-truncation re-verification (Property 12)
    - **Property 12: Post-truncation re-verification**
    - For any portfolio processed under `"truncate"` policy, if after all four truncation steps any constraint remains violated, the outcome SHALL be `"rejected"` (not `"truncated"`). Generate pathological portfolios where truncation can't fully resolve constraints.
    - Minimum 100 iterations.
    - **Validates: Requirements 8.7**
    - _Requirements: 8.7_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_12"`
    - **Estimated Complexity**: Medium

  - [x]* 11.13 Write property test for snapshot price validation (Property 13)
    - **Property 13: Snapshot price validation**
    - For any snapshot price that is NaN, Inf, zero, or negative, `validate()` SHALL exclude that symbol from current weight computation and the `_validate_snapshot_prices()` return dict. Generate random price dicts including NaN, Inf, 0.0, -5.0.
    - Minimum 100 iterations.
    - **Validates: Requirements 5.10**
    - _Requirements: 5.10_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_13"`
    - **Estimated Complexity**: Low

  - [x]* 11.14 Write property test for unclassified sector handling (Property 14)
    - **Property 14: Unclassified sector handling**
    - For any symbol in `PortfolioTarget.positions` whose `sector_map` entry is missing, a non-string, or an empty string, the symbol SHALL be classified under the `"_unclassified"` sector for aggregation purposes. Generate sector maps with missing keys, int values, empty strings.
    - Minimum 100 iterations.
    - **Validates: Requirements 4.4**
    - _Requirements: 4.4_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_properties.py -v -k "property_14"`
    - **Estimated Complexity**: Low

- [x] 12. Checkpoint — Verify all unit and property tests
  - Ensure all checks pass: `pytest tests/unit/execution/test_portfolio_risk.py tests/unit/execution/test_portfolio_risk_properties.py -x --tb=short` (zero failures), `ruff check src/execution/portfolio_risk.py` (zero violations).

- [x] 13. Layer 7 — Integration: scheduler modification, state extension, package exports
  - [x] 13.1 Add `"portfolio_risk_rejection"` to `StatePersistence._VALID_EVENT_TYPES` in `src/execution/state.py`
    - Add `"portfolio_risk_rejection"` and `"portfolio_risk_truncation"` to the `_VALID_EVENT_TYPES` frozenset (currently 7 values, becomes 9). Maintain alphabetical sort.
    - No DDL change needed — the existing `risk_events` table already supports free-form `event_type TEXT`. This is a validation-only change.
    - _Requirements: 12.6_
    - **Requirement Trace**: Req 12.6
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: None (standalone modification)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x] 13.2 Insert `PortfolioRiskPolicy.validate()` call into `UniverseRebalanceScheduler._run_rebalance_cycle()` in `src/execution/universe_scheduler.py`
    - Modify `UniverseRebalanceScheduler.__init__()` to accept an optional `portfolio_risk_policy: PortfolioRiskPolicy | None = None` parameter and store as `self._portfolio_risk_policy`.
    - In `_run_rebalance_cycle()`, between step 6 (after `generate_portfolio()` returns non-None and kill switch check) and step 7 (before delta computation), insert a new step 6.5:
      - If `self._portfolio_risk_policy is not None`: wrap `self._portfolio_risk_policy.validate(strategy_name=name, portfolio_target=portfolio_target, snapshot_prices=snapshot_prices, portfolio_equity=portfolio_equity)` in a try/except for `PrecisionError` and `ValidationError` (imported from `pydantic`).
      - On exception: log `[STRATEGY.EXEC] WARNING`, increment `strategy.consecutive_failures`, call `self._check_isolation(strategy)`, return.
      - On `outcome="rejected"`: log `[STRATEGY.EXEC] WARNING` with strategy name and violation count, increment `strategy.consecutive_failures`, call `self._check_isolation(strategy)`, persist risk event via `self._state_persistence.write_risk_event(strategy_name=name, symbol="*", event_type="portfolio_risk_rejection", reason=..., severity="WARNING")`, return.
      - On `outcome="truncated"`: log `[STRATEGY.EXEC] INFO` with strategy name and adjustment count, reset `strategy.consecutive_failures = 0`, replace `portfolio_target` with the modified target from the result, persist risk event via `self._state_persistence.write_risk_event(strategy_name=name, symbol="*", event_type="portfolio_risk_truncation", reason=..., severity="INFO")`, continue to step 7.
      - On `outcome="accepted"`: reset `strategy.consecutive_failures = 0`, continue to step 7 unchanged.
    - When `self._portfolio_risk_policy is None`, step 6.5 is skipped entirely (backward compatibility with existing tests).
    - _Requirements: 1.4, 1.5, 1.6, 1.10, 12.5, 12.6_
    - **Requirement Trace**: Req 1.4, 1.5, 1.6, 1.10, 12.5, 12.6
    - **Files Modified**: `src/execution/universe_scheduler.py`
    - **Dependencies**: Tasks 9.1, 13.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/universe_scheduler.py`
    - **Estimated Complexity**: High

  - [x] 13.3 Add orphaned override warning validator to `SystemConfig` in `src/core/config.py`
    - Add a `@model_validator(mode="after")` on `SystemConfig` (or extend the existing validator if one exists) that checks each key in `config.risk.portfolio.strategy_overrides` against the `config.execution.universe_strategies` list. For keys not matching any universe strategy name, log `[SYSTEM.CORE] WARNING` identifying the orphan key.
    - This is a soft warning, not a validation failure — construction proceeds regardless. The warning helps operators catch typos.
    - _Requirements: 9.5, 11.4_
    - **Requirement Trace**: Req 9.5, 11.4
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x] 13.4 Update `src/execution/__init__.py` with portfolio risk exports
    - Add import: `from src.execution.portfolio_risk import PortfolioRiskPolicy, PortfolioValidationResult, PortfolioViolation`.
    - Add `"PortfolioRiskPolicy"`, `"PortfolioValidationResult"`, `"PortfolioViolation"` to the `__all__` list (maintain alphabetical sort). Existing entries remain unchanged.
    - _Requirements: 13.1, 13.2, 13.3_
    - **Requirement Trace**: Req 13.1, 13.2, 13.3
    - **Files Modified**: `src/execution/__init__.py`
    - **Dependencies**: Task 9.1 must be complete (all public names finalized)
    - **Testing Criteria**: `ruff check src/execution/__init__.py`
    - **Estimated Complexity**: Low

  - [x]* 13.5 Write integration tests for scheduler outcome routing
    - Test `_run_rebalance_cycle()` with `portfolio_risk_policy=None` → step 6.5 skipped, existing behavior preserved (backward compatibility).
    - Test `_run_rebalance_cycle()` where `validate()` returns `"accepted"` → `consecutive_failures` reset, delta computation proceeds with original target.
    - Test `_run_rebalance_cycle()` where `validate()` returns `"rejected"` → `consecutive_failures` incremented, `_check_isolation()` called, `write_risk_event()` called with `event_type="portfolio_risk_rejection"` and `severity="WARNING"`, delta computation NOT reached.
    - Test `_run_rebalance_cycle()` where `validate()` returns `"truncated"` → `consecutive_failures` reset, delta computation receives modified target, `write_risk_event()` called with `event_type="portfolio_risk_truncation"` and `severity="INFO"` (distinct from rejection).
    - Test `_run_rebalance_cycle()` where `validate()` raises `PrecisionError` → treated as rejection, `consecutive_failures` incremented.
    - Test `StatePersistence.write_risk_event()` accepts both `event_type="portfolio_risk_rejection"` and `event_type="portfolio_risk_truncation"` without `ValueError`.
    - Test existing `_run_rebalance_cycle()` tests still pass (zero regressions).
    - _Requirements: 1.4, 1.5, 1.6, 1.10, 12.6_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_integration.py`
    - **Dependencies**: Tasks 13.1, 13.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_integration.py -v --tb=short`
    - **Estimated Complexity**: High

  - [x]* 13.6 Write unit test for orphaned override warning and Gate 6 configurability verification
    - Test `SystemConfig` with `strategy_overrides` key `"my_unknown"` not in `execution.universe_strategies` → `[SYSTEM.CORE] WARNING` logged.
    - Test `SystemConfig` with `strategy_overrides` key matching a universe strategy name → no warning.
    - Test Gate 6 uses the configured `risk.concentration_limit_pct` value (not hardcoded 30%) for universe strategy orders — verify via a `RiskGate.evaluate()` call with `strategy_type="universe"` and a custom concentration limit.
    - _Requirements: 7.3, 9.5, 11.4_
    - **Files Modified**: `tests/unit/execution/test_portfolio_risk_integration.py`
    - **Dependencies**: Task 13.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_portfolio_risk_integration.py -v -k "orphan or gate_6"`
    - **Estimated Complexity**: Low

- [x] 14. Checkpoint — Verify full integration
  - Ensure all checks pass: `ruff check src/execution/portfolio_risk.py src/execution/universe_scheduler.py src/execution/state.py src/execution/__init__.py src/core/config.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short` (zero regressions across all execution tests), `lint-imports` (all import contracts pass).

- [x] 15. Layer 8 — Full verification gate
  - [x] 15.1 Full test suite, ruff, lint-imports, coverage verification
    - Run `ruff check src/execution/portfolio_risk.py src/execution/__init__.py src/execution/universe_scheduler.py src/execution/state.py src/core/config.py` — zero violations.
    - Run `ruff format --check src/execution/portfolio_risk.py` — already formatted.
    - Run `pytest tests/unit/execution/test_portfolio_risk.py tests/unit/execution/test_portfolio_risk_properties.py tests/unit/execution/test_portfolio_risk_integration.py -x --tb=short` — zero failures.
    - Run `pytest tests/unit/execution/ -x --tb=short` — zero regressions across all execution package tests.
    - Run `pytest tests/unit/core/test_config_portfolio_risk.py tests/unit/core/test_config.py -x --tb=short` — zero regressions across config tests.
    - Run `lint-imports` — all import contracts pass.
    - Run `pytest tests/unit/execution/test_portfolio_risk.py tests/unit/execution/test_portfolio_risk_properties.py tests/unit/execution/test_portfolio_risk_integration.py --cov=src/execution/portfolio_risk --cov-report=term-missing --cov-fail-under=100` — 100% line coverage for `src/execution/portfolio_risk.py`.
    - _Requirements: NFR-3.1_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All prior tasks must be complete
    - **Testing Criteria**: All commands above must pass with zero failures and zero uncovered lines
    - **Estimated Complexity**: Low

- [x] 16. Final checkpoint — Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from design.md (14 properties total)
- Unit tests validate specific examples and edge cases (all three violation policies per check)
- Coverage target is 100% for `src/execution/portfolio_risk.py` (critical path — live order path includes portfolio validation)
- No TWS connection required for any test — all tests use injected `VirtualLedger`, `SystemConfig`, and synthetic `PortfolioTarget` instances (spec_generation_framework.md §5a)
- The `portfolio_risk_policy` parameter on `UniverseRebalanceScheduler` is optional to preserve backward compatibility with existing tests
- Requirement 7 (Configurable Gate 6 concentration limit) is already satisfied by the existing `RiskConfig.concentration_limit_pct` field and Feature 8.2's `RiskGate.evaluate()` universe pass-through — Task 13.6 verifies this
- All monetary threshold comparisons use `decimal.Decimal` arithmetic via `to_execution_decimal()` and `Decimal(str(value))` patterns, consistent with the existing `RiskGate` Gate 6 and `CapitalAllocator` patterns

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "3.1"] },
    { "id": 2, "tasks": ["1.3", "3.2"] },
    { "id": 3, "tasks": ["3.3", "5.1"] },
    { "id": 4, "tasks": ["5.2", "5.3", "5.4", "5.5", "13.1", "13.3"] },
    { "id": 5, "tasks": ["5.6", "7.1"] },
    { "id": 6, "tasks": ["7.2", "7.3", "7.4", "7.5", "7.6", "7.7"] },
    { "id": 7, "tasks": ["7.8", "7.9", "7.10", "7.11", "7.12"] },
    { "id": 8, "tasks": ["9.1"] },
    { "id": 9, "tasks": ["9.2", "13.2", "13.4"] },
    { "id": 10, "tasks": ["11.1", "11.2", "11.3", "11.4", "11.5", "11.6", "11.7", "11.8", "11.9", "11.10", "11.11", "11.12", "11.13", "11.14", "13.5", "13.6"] },
    { "id": 11, "tasks": ["15.1"] }
  ]
}
```
