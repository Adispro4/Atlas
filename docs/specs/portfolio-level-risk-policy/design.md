# Design Document

## Feature 8.3: Portfolio-Level Risk Policy

---

## Overview

Feature 8.3 adds a portfolio-level risk validation layer for universe/factor strategies. It introduces a `PortfolioRiskPolicy` class in `src/execution/portfolio_risk.py` that validates an entire `PortfolioTarget` before delta computation — checking weight sum, optional per-position weight caps, optional sector concentration caps, optional turnover limits, and optional max-new-positions constraints.

The class operates as a synchronous validation function: it takes a `PortfolioTarget`, snapshot prices, current ledger positions, and allocated equity, and returns a structured `PortfolioValidationResult` describing the outcome (`"accepted"`, `"rejected"`, or `"truncated"`) along with any violations detected.

All configurable checks (position cap, sector cap, turnover, max new positions) are disabled by default. The weight sum ≤ 1.0 invariant is the sole always-active check. The operator opts in to constraints via `config.yaml → risk.portfolio`.

The validation runs in two layers:
1. **Layer 1 — Portfolio pre-validation** (`PortfolioRiskPolicy`): Validates the full `PortfolioTarget` before delta computation. Runs in `UniverseRebalanceScheduler._run_rebalance_cycle()` between `generate_portfolio()` (step 6) and `_DeltaComputationEngine.compute()` (step 7).
2. **Layer 2 — Per-order gates** (existing `RiskGate`): Individual delta orders still pass through the 10-gate pipeline with universe modifications from Feature 8.2.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified Against Code |
|---|---|---|---|---|
| `src/core/config.py` → `SystemConfig` | Risk config thresholds | Constructor injection | `SystemConfig.risk: RiskConfig` (frozen Pydantic). Fields verified: `concentration_limit_pct: float` (default 30.0, gt=0, le=100), `per_strategy_max_notional_usd: float`, `per_strategy_max_contracts: int`. New `portfolio: PortfolioRiskConfig` field added by this feature. | ✅ Lines 109–120 |
| `src/core/precision.py` → `to_execution_decimal()` | Float→Decimal conversion | Direct function call | `to_execution_decimal(value: float \| np.floating, *, quantize: str \| None = None, epsilon: float = 1e-10) -> Decimal`. Raises `PrecisionError` on NaN, Inf. Returns `Decimal("0")` for negative zero. | ✅ Lines 34–101 |
| `src/core/errors.py` → `PrecisionError` | Exception type | Import | `PrecisionError(msg, *, value)` — raised by `to_execution_decimal()`. | ✅ Verified |
| `src/strategy/models.py` → `PortfolioTarget` | Portfolio to validate | Direct parameter to `validate()` | Frozen Pydantic model (`strict=True, frozen=True`). Fields: `positions: dict[str, float]`, `confidence: float` (0–1), `metadata: dict[str, object]`. Model validator enforces: max 500 entries, non-empty keys, non-negative finite weights, sum ≤ 1.0 + 1e-9. | ✅ Lines 112–172 |
| `src/execution/execution.py` → `VirtualLedger` | Current positions | Constructor injection + method call | `get_positions_for_strategy(strategy_name: str) -> dict[str, VirtualPosition]`. Returns empty dict if strategy has no positions. `VirtualPosition` is a frozen dataclass: `quantity: Decimal`, `avg_entry_price: Decimal`, `side: str` ("LONG"/"SHORT"/"FLAT"). | ✅ Lines 232–244 |
| `src/execution/execution.py` → `VirtualPosition` | Position snapshot | Read from VirtualLedger | Frozen dataclass. Key fields for this feature: `quantity: Decimal` (signed — positive for long, negative for short, zero for flat), `symbol: str`. | ✅ Lines 49–113 |
| `src/execution/capital.py` → `CapitalAllocator` | Allocated equity | Method call by scheduler (not directly by this feature) | `get_capital_summary(strategy_name: str) -> CapitalSummary`. `CapitalSummary.allocated: Decimal`. Raises `KeyError` if strategy not in weights. | ✅ Lines 256–272 |
| `src/execution/universe_scheduler.py` → `UniverseRebalanceScheduler` | Integration point (caller) | Direct method call from `_run_rebalance_cycle()` | Scheduler calls `validate()` between step 6 (`generate_portfolio()`) and step 7 (`_DeltaComputationEngine.compute()`). Passes `portfolio_equity: Decimal` from `CapitalSummary.allocated`. | ✅ Lines 2339–2458 — **NOTE**: No zero-equity abort exists before the delta computation in the current code. The `portfolio_equity` value comes directly from `capital_summary.allocated` (which can be `Decimal("0")` if `_account_equity` is `None`). The requirement EC-10 guard is a defensive check inside `PortfolioRiskPolicy.validate()`, not a scheduler-side precondition. |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/execution/universe_scheduler.py` → `_run_rebalance_cycle()` | Validation result | Return value from `validate()` | `PortfolioValidationResult` (frozen dataclass): `outcome: str` ("accepted"/"rejected"/"truncated"), `portfolio_target: PortfolioTarget`, `violations: list[PortfolioViolation]` | ⚠️ Requires scheduler modification (Feature 8.3 task) |
| `src/execution/state.py` → `StatePersistence.write_risk_event()` | Risk event audit | Method call by scheduler (not by PortfolioRiskPolicy) | `write_risk_event(strategy_name=..., symbol="*", event_type="portfolio_risk_rejection", reason=..., severity="WARNING")`. Requires adding `"portfolio_risk_rejection"` to `_VALID_EVENT_TYPES`. | ⚠️ Requires StatePersistence modification |
| Feature 8.4 (Theoretical Performance Monitor) | Rejection/truncation events | `risk_events` table query | Rows with `event_type="portfolio_risk_rejection"` consumed by monitoring/reporting | PLANNED — not yet implemented |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `live_state.sqlite` | `risk_events` | INSERT | Scheduler calls `write_risk_event()` on rejection or truncation (the caller persists, not the policy class) |
| In-memory | None | None | `PortfolioRiskPolicy` is stateless — no in-memory mutation |

### Signature Mismatches and Required Modifications

1. **`StatePersistence._VALID_EVENT_TYPES`**: Must add `"portfolio_risk_rejection"` to the frozen set. Current set has 7 values; new set has 8.
2. **`UniverseRebalanceScheduler._run_rebalance_cycle()`**: Must insert `PortfolioRiskPolicy.validate()` call between step 6 (portfolio generation) and step 7 (delta computation), wrapped in the existing `PrecisionError`/`ValidationError` error-handling scope.
3. **`src/core/config.py` → `RiskConfig`**: Must add `portfolio: PortfolioRiskConfig` field (default `PortfolioRiskConfig()`).

---

## Architecture

### Module Placement

```
src/execution/portfolio_risk.py   ← NEW: PortfolioRiskPolicy, PortfolioValidationResult, PortfolioViolation
src/execution/__init__.py         ← MODIFIED: add 3 new public names to __all__
src/core/config.py                ← MODIFIED: add PortfolioRiskConfig, PortfolioRiskOverrideConfig to RiskConfig
src/execution/state.py            ← MODIFIED: add "portfolio_risk_rejection" to _VALID_EVENT_TYPES
src/execution/universe_scheduler.py ← MODIFIED: insert validate() call in _run_rebalance_cycle()
```

### Class Hierarchy

```
PortfolioRiskPolicy (standalone — no inheritance)
├── uses: SystemConfig (from constructor)
├── uses: VirtualLedger (from constructor)
├── uses: to_execution_decimal() (from src.core.precision)
└── returns: PortfolioValidationResult (frozen dataclass)
```

No abstract base class. No inheritance. `PortfolioRiskPolicy` is a focused validation class with a single public method.

---

## Components and Interfaces

### 1. PortfolioRiskPolicy

```python
class PortfolioRiskPolicy:
    """Portfolio-level risk validation for universe strategies.

    Validates a PortfolioTarget against configurable constraints before
    delta computation.  Stateless — all state is received as parameters.
    All threshold comparisons use decimal.Decimal arithmetic.
    """

    def __init__(
        self,
        config: SystemConfig,
        virtual_ledger: VirtualLedger,
    ) -> None:
        """Initialize with config thresholds pre-converted to Decimal.

        Parameters
        ----------
        config : SystemConfig
            System configuration.  ``config.risk.portfolio`` provides
            the portfolio risk settings.
        virtual_ledger : VirtualLedger
            Ledger for current position queries.
        """
        ...

    def validate(
        self,
        strategy_name: str,
        portfolio_target: PortfolioTarget,
        snapshot_prices: dict[str, float],
        portfolio_equity: Decimal,
    ) -> PortfolioValidationResult:
        """Validate a PortfolioTarget against portfolio-level constraints.

        Check order (policy-governed):
          1. Weight sum ≤ 1.0 (always active, always rejects)
          2. Per-position weight cap
          3. Sector concentration cap
          4. Turnover limit
          5. Max new positions

        Parameters
        ----------
        strategy_name : str
            Name of the universe strategy.
        portfolio_target : PortfolioTarget
            The target portfolio to validate.
        snapshot_prices : dict[str, float]
            Current market prices per symbol.
        portfolio_equity : Decimal
            Allocated capital for the strategy.

        Returns
        -------
        PortfolioValidationResult
        """
        ...

    # ── Private helpers ──────────────────────────────────────────────

    def _resolve_config(
        self,
        strategy_name: str,
    ) -> _ResolvedPortfolioConfig:
        """Resolve per-strategy config with global fallback."""
        ...

    def _validate_snapshot_prices(
        self,
        snapshot_prices: dict[str, float],
    ) -> dict[str, Decimal]:
        """Convert and validate snapshot prices.

        Drops NaN, Inf, zero, and negative prices with WARNING.
        Returns {symbol: Decimal(price)} for valid entries only.
        """
        ...

    def _compute_current_weights(
        self,
        strategy_name: str,
        validated_prices: dict[str, Decimal],
        portfolio_equity: Decimal,
    ) -> dict[str, Decimal]:
        """Compute current position weights from virtual ledger.

        Symbols without valid prices are excluded with WARNING.
        """
        ...

    def _check_weight_sum(
        self,
        positions: dict[str, float],
        strategy_name: str,
    ) -> PortfolioViolation | None:
        """Always-active weight sum ≤ 1.0 check.  Returns violation or None."""
        ...

    def _check_position_weight_cap(
        self,
        positions: dict[str, float],
        cap: Decimal,
        strategy_name: str,
    ) -> tuple[dict[str, float] | None, PortfolioViolation | None]:
        """Per-position weight cap check.

        Returns (modified_positions_or_None, violation_or_None).
        When policy is "truncate", modified_positions is the capped version.
        """
        ...

    def _check_sector_cap(
        self,
        positions: dict[str, float],
        cap: Decimal,
        metadata: dict[str, object],
        strategy_name: str,
    ) -> tuple[dict[str, float] | None, PortfolioViolation | None]:
        """Sector concentration cap check.

        Returns (modified_positions_or_None, violation_or_None).
        """
        ...

    def _check_turnover(
        self,
        positions: dict[str, float],
        current_weights: dict[str, Decimal],
        limit: Decimal,
        strategy_name: str,
    ) -> tuple[dict[str, float] | None, PortfolioViolation | None]:
        """Turnover limit check.

        Returns (modified_positions_or_None, violation_or_None).
        """
        ...

    def _check_max_new_positions(
        self,
        positions: dict[str, float],
        limit: int,
        strategy_name: str,
    ) -> tuple[dict[str, float] | None, PortfolioViolation | None]:
        """Max new positions per rebalance check.

        Returns (modified_positions_or_None, violation_or_None).
        """
        ...

    def _run_reject_mode(
        self,
        resolved: _ResolvedPortfolioConfig,
        portfolio_target: PortfolioTarget,
        current_weights: dict[str, Decimal],
        strategy_name: str,
    ) -> PortfolioValidationResult:
        """Reject-mode control flow: short-circuit on first violation."""
        ...

    def _run_truncate_mode(
        self,
        resolved: _ResolvedPortfolioConfig,
        portfolio_target: PortfolioTarget,
        current_weights: dict[str, Decimal],
        strategy_name: str,
    ) -> PortfolioValidationResult:
        """Truncate-mode control flow: sequential modification + re-verify."""
        ...

    def _run_warn_mode(
        self,
        resolved: _ResolvedPortfolioConfig,
        portfolio_target: PortfolioTarget,
        current_weights: dict[str, Decimal],
        strategy_name: str,
    ) -> PortfolioValidationResult:
        """Warn-mode control flow: evaluate all, log all, no modifications."""
        ...

    def _build_sector_map(
        self,
        metadata: dict[str, object],
        position_symbols: set[str],
        strategy_name: str,
    ) -> dict[str, str] | None:
        """Extract and validate sector_map from metadata.

        Returns None if sector_map is missing/invalid (with WARNING).
        Reclassifies non-string and empty-string values to '_unclassified'.
        """
        ...

    @staticmethod
    def _rebuild_portfolio_target(
        original: PortfolioTarget,
        new_positions: dict[str, float],
    ) -> PortfolioTarget:
        """Construct a new PortfolioTarget with modified positions.

        Preserves confidence and metadata from the original.
        """
        ...
```

### 2. PortfolioValidationResult (frozen dataclass)

```python
@dataclasses.dataclass(frozen=True)
class PortfolioValidationResult:
    """Immutable result from PortfolioRiskPolicy.validate().

    Attributes
    ----------
    outcome : str
        One of "accepted", "rejected", "truncated".
    portfolio_target : PortfolioTarget
        The (possibly modified) target.  When outcome is "accepted"
        or "rejected", this is the original unmodified target.
        When "truncated", this is the modified target with adjusted
        weights.
    violations : list[PortfolioViolation]
        Empty when all checks pass.  Contains one entry per failed
        check (reject: exactly 1; truncate: one per adjustment;
        warn: one per failed check).
    """

    outcome: str
    portfolio_target: PortfolioTarget
    violations: list[PortfolioViolation]
```

### 3. PortfolioViolation (frozen dataclass)

```python
@dataclasses.dataclass(frozen=True)
class PortfolioViolation:
    """Single constraint violation detail.

    Attributes
    ----------
    check_name : str
        One of: "weight_sum", "position_weight_cap", "sector_cap",
        "turnover", "max_new_positions".
    detail : str
        Human-readable violation description.
    actual_value : float
        Pre-truncation measured value.
    limit_value : float
        The configured constraint threshold.
    symbols : list[str]
        Affected symbols.  Empty for portfolio-wide checks.
    """

    check_name: str
    detail: str
    actual_value: float
    limit_value: float
    symbols: list[str]
```

### 4. _ResolvedPortfolioConfig (internal frozen dataclass)

```python
@dataclasses.dataclass(frozen=True)
class _ResolvedPortfolioConfig:
    """Resolved per-strategy portfolio risk config.

    Merges strategy-specific overrides with global defaults.
    All thresholds stored as Decimal for arithmetic.
    """

    violation_policy: str                # "reject" | "truncate" | "warn"
    max_position_weight: Decimal         # max_position_weight_pct / 100
    max_sector_weight: Decimal           # max_sector_weight_pct / 100
    max_turnover: Decimal                # max_turnover_pct / 100
    max_new_positions: int
    position_cap_enabled: bool           # max_position_weight_pct < 100.0
    sector_cap_enabled: bool             # max_sector_weight_pct < 100.0
    turnover_enabled: bool               # max_turnover_pct < 200.0
    new_positions_enabled: bool          # max_new_positions < 500
```

---

## Data Models

### Pydantic Config Models (new, in `src/core/config.py`)

```python
class PortfolioRiskOverrideConfig(BaseModel):
    """Per-strategy portfolio risk override.

    All fields are Optional.  Non-None values replace the global
    default; None values fall back to global.
    """

    model_config = {"frozen": True}

    violation_policy: Literal["reject", "truncate", "warn"] | None = None
    max_position_weight_pct: float | None = Field(default=None, gt=0.0, le=100.0)
    max_sector_weight_pct: float | None = Field(default=None, gt=0.0, le=100.0)
    max_turnover_pct: float | None = Field(default=None, gt=0.0, le=200.0)
    max_new_positions: int | None = Field(default=None, ge=0, le=500)


class PortfolioRiskConfig(BaseModel):
    """Portfolio-level risk settings for universe strategies.

    All checks disabled by default (maxima set to their natural ceilings).
    """

    model_config = {"frozen": True}

    violation_policy: Literal["reject", "truncate", "warn"] = "warn"
    max_position_weight_pct: float = Field(default=100.0, gt=0.0, le=100.0)
    max_sector_weight_pct: float = Field(default=100.0, gt=0.0, le=100.0)
    max_turnover_pct: float = Field(default=200.0, gt=0.0, le=200.0)
    max_new_positions: int = Field(default=500, ge=0, le=500)
    strategy_overrides: dict[str, PortfolioRiskOverrideConfig] = Field(
        default_factory=dict,
    )

    @model_validator(mode="after")
    def _validate_override_keys(self) -> "PortfolioRiskConfig":
        """Validate strategy names match the name pattern."""
        import re
        _name_re = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
        for key in self.strategy_overrides:
            if not _name_re.match(key):
                msg = (
                    f"strategy_overrides key '{key}' does not match "
                    f"strategy name pattern ^[a-z][a-z0-9_]{{0,63}}$"
                )
                raise ValueError(msg)
        return self
```

### RiskConfig Extension

```python
class RiskConfig(BaseModel):
    # ... existing fields unchanged ...
    portfolio: PortfolioRiskConfig = Field(default_factory=PortfolioRiskConfig)
```

### Config YAML Schema (new keys under `risk:`)

```yaml
risk:
  # ... existing fields ...

  portfolio:
    violation_policy: "warn"           # "reject" | "truncate" | "warn"
    max_position_weight_pct: 100.0     # 0-100, disabled at 100
    max_sector_weight_pct: 100.0       # 0-100, disabled at 100
    max_turnover_pct: 200.0            # 0-200, disabled at 200
    max_new_positions: 500             # 0-500, disabled at 500
    strategy_overrides:
      # my_momentum:
      #   violation_policy: "truncate"
      #   max_position_weight_pct: 10.0
```

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Weight sum invariant always enforced

*For any* `PortfolioTarget` where the Decimal-precision sum of non-zero weights exceeds `1.0 + 1e-9`, `validate()` SHALL return `outcome="rejected"` with `check_name="weight_sum"`, regardless of the configured `violation_policy`.

**Validates: Requirements 2.1, 2.2, 8.5**

### Property 2: Non-mutation of inputs

*For any* inputs to `validate()`, the original `PortfolioTarget.positions` dict, the `SystemConfig`, and the `VirtualLedger` SHALL be byte-identical before and after the call. When `outcome="truncated"`, the modified target is a NEW `PortfolioTarget` instance.

**Validates: Requirements 1.8**

### Property 3: Truncated output weight invariants

*For any* `PortfolioValidationResult` with `outcome="truncated"`, the returned `portfolio_target` SHALL have: all position weights ≥ 0.0, all position weights finite, and weight sum ≤ 1.0 + 1e-9.

**Validates: Requirements 10.3**

### Property 4: Position cap truncation correctness

*For any* portfolio with positions exceeding `max_position_weight_pct / 100` under `"truncate"` policy, every violating position's weight in the returned target SHALL equal the cap value, and the total weight SHALL decrease (freed weight released as cash).

**Validates: Requirements 3.4**

### Property 5: Sector cap proportional reduction

*For any* sector whose aggregate weight exceeds `max_sector_weight_pct / 100` under `"truncate"` policy, each position in that sector SHALL be scaled by `cap / actual_sector_weight`, preserving relative intra-sector weights.

**Validates: Requirements 4.6**

### Property 6: Turnover alpha scaling

*For any* rebalance where one-way turnover exceeds `max_turnover_pct / 100` under `"truncate"` policy, every adjusted weight SHALL equal `current_weight + alpha × (target_weight - current_weight)` where `alpha = max_turnover / actual_turnover`.

**Validates: Requirements 5.5**

### Property 7: Max new positions drop order

*For any* rebalance where new position count exceeds `max_new_positions` under `"truncate"` policy, the dropped positions SHALL be the ones with the smallest weights (ties broken alphabetically), and the remaining new positions SHALL have the largest weights.

**Validates: Requirements 6.4**

### Property 8: Reject policy short-circuits on first violation

*For any* portfolio with multiple constraint violations under `"reject"` policy, the `violations` list SHALL contain exactly 1 entry, and it SHALL correspond to the first failing check in the evaluation order (position cap → sector cap → turnover → max new positions).

**Validates: Requirements 8.2, 10.4**

### Property 9: Warn policy reports all violations

*For any* portfolio with multiple constraint violations under `"warn"` policy, the `violations` list SHALL contain one entry per failed check, and the returned `portfolio_target` SHALL be the original unmodified target.

**Validates: Requirements 8.4, 10.4**

### Property 10: Strategy override resolution

*For any* strategy name present in `strategy_overrides`, the resolved config SHALL use the override's value for each non-None field, and the global default for each None field. A strategy NOT in overrides SHALL use all global defaults.

**Validates: Requirements 3.7, 4.9, 5.7, 6.6, 8.6, 9.2**

### Property 11: Deterministic processing order

*For any* portfolio, position cap violations SHALL be processed in alphabetical symbol order, sector cap violations in alphabetical sector order, and new position drops in ascending weight order (ties broken alphabetically).

**Validates: Requirements 3.6, 4.8**

### Property 12: Post-truncation re-verification

*For any* portfolio processed under `"truncate"` policy, if after all four truncation steps any constraint remains violated, the outcome SHALL be `"rejected"` (not `"truncated"`).

**Validates: Requirements 8.7**

### Property 13: Snapshot price validation

*For any* snapshot price that is NaN, Inf, zero, or negative, `validate()` SHALL exclude that symbol from current weight computation and the `_validate_snapshot_prices()` return dict.

**Validates: Requirements 5.10**

### Property 14: Unclassified sector handling

*For any* symbol in `PortfolioTarget.positions` whose `sector_map` entry is missing, a non-string, or an empty string, the symbol SHALL be classified under the `"_unclassified"` sector for aggregation purposes.

**Validates: Requirements 4.4**

---

## Error Handling

### Error Handling Matrix

| Error Source | Error Type | Classification | Recovery Action | Alert |
|---|---|---|---|---|
| `to_execution_decimal()` for weight | `PrecisionError` | Transient | Reject portfolio with `"weight_precision_error"` | `[ORDER.MGMT] WARNING` |
| `to_execution_decimal()` for snapshot price | `PrecisionError` | Transient | Exclude symbol from current weight computation | `[ORDER.MGMT] WARNING` |
| Snapshot price ≤ 0.0 | Validation | Transient | Exclude symbol from current weight computation | `[ORDER.MGMT] WARNING` |
| Missing `sector_map` when sector cap enabled | Validation | Transient | Skip sector cap check for this cycle | `[ORDER.MGMT] WARNING` |
| Invalid sector_map value (non-str, empty) | Validation | Transient | Reclassify symbol to `"_unclassified"` | `[ORDER.MGMT] WARNING` |
| Zero/negative `portfolio_equity` | Runtime | Transient | Skip turnover check | `[ORDER.MGMT] WARNING` |
| `PortfolioTarget` weight sum > 1.0 | Invariant | Blocking | Reject portfolio regardless of policy | `[ORDER.MGMT] WARNING` |
| Post-truncation constraint still violated | Truncation failure | Blocking | Return `outcome="rejected"` | `[ORDER.MGMT] WARNING` |

### Scoped Exceptions

None. `PortfolioRiskPolicy` does not catch bare `Exception`. All error paths handle specific types: `PrecisionError`, `ValidationError`, `KeyError` (from `VirtualLedger`).

---

## Testing Strategy

### Test Tier Classification

| Tier | Scope | Examples |
|---|---|---|
| **Unit** | All validation logic, weight sum check, position cap, sector cap, turnover, max new positions, config resolution, snapshot price validation, sector map validation | No external dependencies — all inputs injected directly |
| **Integration (mocked boundary)** | Full `validate()` call with real `SystemConfig`, real `VirtualLedger` (in-memory), real `to_execution_decimal()` | Multi-check flows: position cap + sector cap + turnover in one call |
| **Integration (live connection)** | N/A — `PortfolioRiskPolicy` has no external dependencies | Not applicable |

### Test Boundary Design

**External boundary**: None. `PortfolioRiskPolicy` is a pure validation function with no I/O.

**Mock replacement**: Not needed for unit tests. All dependencies are injected:
- `SystemConfig` — real instance with test-specific `risk.portfolio` values.
- `VirtualLedger` — real instance with pre-populated positions via `restore_position()`.
- `PortfolioTarget` — constructed directly with test data.
- `snapshot_prices` — plain `dict[str, float]`.

### Property-Based Testing

Property tests use `hypothesis` with minimum 100 iterations per test.

- **Property 1** (weight sum invariant): Generate random `PortfolioTarget` positions with weight sums both above and below 1.0 + 1e-9. All policies. Verify reject/accept decision.
- **Property 2** (non-mutation): Generate random inputs, deep-copy before `validate()`, assert equality after.
- **Property 3** (truncated output invariants): Generate random portfolios requiring truncation. Verify weight constraints on output.
- **Property 4** (position cap truncation): Generate random portfolios with 1–20 positions and caps between 1%–50%. Verify truncated weights equal cap.
- **Property 5** (sector cap proportional reduction): Generate random sector maps with 1–5 sectors. Verify proportional scaling preserves relative weights within each sector.
- **Property 6** (turnover alpha scaling): Generate random current and target positions. Verify alpha formula.
- **Property 7** (max new positions drop order): Generate random portfolios with variable new position counts. Verify drop order.
- **Property 8** (reject short-circuit): Generate portfolios violating multiple checks. Verify exactly 1 violation.
- **Property 9** (warn reports all): Same generator as Property 8 but with `"warn"` policy. Verify all violations reported.
- **Property 10** (override resolution): Generate random override configs with mix of None/non-None fields. Verify resolution.
- **Property 11** (deterministic order): Generate random portfolios, run `validate()` twice with same inputs. Verify identical results.
- **Property 12** (post-truncation re-verify): Generate pathological portfolios where truncation can't resolve. Verify `"rejected"`.
- **Property 13** (snapshot price validation): Generate random price dicts including NaN, Inf, 0.0, -5.0. Verify exclusion.
- **Property 14** (unclassified sector): Generate sector maps with missing keys, int values, empty strings. Verify `"_unclassified"`.

### Unit Test Coverage

Example-based tests for:
- Default config (all checks disabled) → always accepted (EC-2).
- Empty `PortfolioTarget` (all cash) → accepted (EC-1).
- Zero equity → turnover skipped (EC-10 / Req 5.8).
- Missing sector_map with cap enabled → skip with WARNING (EC-7 / Req 4.3).
- Multiple truncation steps interacting (EC-13).
- Config validation: invalid strategy name pattern, orphaned override names.
- Logging: correct domain tags, severity levels, violation details.

---

## Implementation Details

### Decimal Arithmetic Pattern (Following RiskGate Gate 6)

The `PortfolioRiskPolicy.__init__()` pre-converts all config thresholds to `Decimal`:

```python
def __init__(self, config: SystemConfig, virtual_ledger: VirtualLedger) -> None:
    self._config = config
    self._virtual_ledger = virtual_ledger
    # Pre-convert global thresholds to Decimal at construction time
    pc = config.risk.portfolio
    self._global_violation_policy = pc.violation_policy
    self._global_max_position_weight = Decimal(str(pc.max_position_weight_pct)) / _HUNDRED
    self._global_max_sector_weight = Decimal(str(pc.max_sector_weight_pct)) / _HUNDRED
    self._global_max_turnover = Decimal(str(pc.max_turnover_pct)) / _HUNDRED
    self._global_max_new_positions = pc.max_new_positions
    self._global_position_cap_enabled = pc.max_position_weight_pct < 100.0
    self._global_sector_cap_enabled = pc.max_sector_weight_pct < 100.0
    self._global_turnover_enabled = pc.max_turnover_pct < 200.0
    self._global_new_positions_enabled = pc.max_new_positions < 500
```

During `validate()`, every position weight from `PortfolioTarget.positions` is converted via `to_execution_decimal(weight)` before any threshold comparison. This matches the `RiskGate` pattern where `last_price` and `quantity` are `Decimal` parameters.

### validate() Control Flow

```python
def validate(self, strategy_name, portfolio_target, snapshot_prices, portfolio_equity):
    # 1. Resolve config (global + strategy override)
    resolved = self._resolve_config(strategy_name)

    # 2. Always-active: weight sum check
    weight_violation = self._check_weight_sum(portfolio_target.positions, strategy_name)
    if weight_violation is not None:
        # Always reject, regardless of policy
        return PortfolioValidationResult(
            outcome="rejected",
            portfolio_target=portfolio_target,
            violations=[weight_violation],
        )

    # 3. Validate snapshot prices for turnover computation
    validated_prices = self._validate_snapshot_prices(snapshot_prices)

    # 4. Compute current weights (for turnover check)
    current_weights = self._compute_current_weights(
        strategy_name, validated_prices, portfolio_equity,
    )

    # 5. Run policy-governed checks based on violation_policy
    if resolved.violation_policy == "reject":
        return self._run_reject_mode(resolved, portfolio_target, current_weights, strategy_name)
    elif resolved.violation_policy == "truncate":
        return self._run_truncate_mode(resolved, portfolio_target, current_weights, strategy_name)
    else:  # "warn"
        return self._run_warn_mode(resolved, portfolio_target, current_weights, strategy_name)
```

### Turnover Computation

One-way turnover = `sum(|target_weight_i - current_weight_i|) / 2` across the union of target and current symbols:

```python
def _compute_turnover(self, target_positions, current_weights):
    all_symbols = set(target_positions.keys()) | set(current_weights.keys())
    total_abs_delta = Decimal("0")
    for sym in all_symbols:
        target_w = to_execution_decimal(target_positions.get(sym, 0.0))
        current_w = current_weights.get(sym, Decimal("0"))
        total_abs_delta += abs(target_w - current_w)
    return total_abs_delta / Decimal("2")
```

### Sector Map Validation

```python
def _build_sector_map(self, metadata, position_symbols, strategy_name):
    raw = metadata.get("sector_map")
    if raw is None or not isinstance(raw, dict) or not raw:
        logger.warning("sector_map missing/empty — skipping sector cap", ...)
        return None

    validated = {}
    for sym in position_symbols:
        sector = raw.get(sym)
        if sector is None:
            validated[sym] = "_unclassified"
        elif not isinstance(sector, str) or not sector:
            logger.warning("Invalid sector_map value for %s", sym, ...)
            validated[sym] = "_unclassified"
        else:
            validated[sym] = sector
    return validated
```

### Scheduler Integration Point

In `_run_rebalance_cycle()`, between step 6 and step 7:

```python
# (6) Generate portfolio.
portfolio_target = await self._generate_portfolio(strategy, universe_data)
if portfolio_target is None:
    self._check_isolation(strategy)
    return

# (6.5) Portfolio-level risk validation (Feature 8.3).
try:
    validation_result = self._portfolio_risk_policy.validate(
        strategy_name=name,
        portfolio_target=portfolio_target,
        snapshot_prices=snapshot_prices,
        portfolio_equity=portfolio_equity,
    )
except (PrecisionError, ValidationError) as exc:
    logger.warning(
        "Portfolio validation error for %s: %s",
        name, exc, extra=_DOMAIN,
    )
    strategy.consecutive_failures += 1
    self._check_isolation(strategy)
    return

if validation_result.outcome == "rejected":
    logger.warning(
        "Portfolio rejected for %s: %d violations",
        name, len(validation_result.violations), extra=_DOMAIN,
    )
    strategy.consecutive_failures += 1
    self._check_isolation(strategy)
    # Persist to risk_events
    self._state_persistence.write_risk_event(
        strategy_name=name,
        symbol="*",
        event_type="portfolio_risk_rejection",
        reason=validation_result.violations[0].detail if validation_result.violations else "unknown",
        severity="WARNING",
    )
    return

if validation_result.outcome == "truncated":
    logger.info(
        "Portfolio truncated for %s: %d adjustments",
        name, len(validation_result.violations), extra=_DOMAIN,
    )
    portfolio_target = validation_result.portfolio_target
    strategy.consecutive_failures = 0
    # Persist truncation event
    self._state_persistence.write_risk_event(
        strategy_name=name,
        symbol="*",
        event_type="portfolio_risk_truncation",
        reason=f"truncated: {len(validation_result.violations)} adjustments",
        severity="INFO",
    )
else:
    # accepted
    strategy.consecutive_failures = 0

# (7) Compute deltas — using possibly modified portfolio_target.
```

---

## Thread Boundary Compliance

| Concern | Status | Notes |
|---|---|---|
| `PortfolioRiskPolicy.validate()` is synchronous | ✅ PASS | Pure computation. No I/O, no awaits, no threads. Runs on the asyncio event loop thread. |
| No shared mutable state | ✅ PASS | `validate()` receives all data as parameters. Constructor stores only immutable config references. |
| No cross-thread calls | ✅ PASS | No threading.Lock, no janus, no call_soon_threadsafe. |
| VirtualLedger access | ✅ PASS | `get_positions_for_strategy()` returns a shallow copy. Read-only. |

---

## Database/Ledger Schemas

### `risk_events` table — event type extension

No DDL change. The existing `risk_events` table in `live_state.sqlite` (managed by `StatePersistence`) already supports free-form `event_type TEXT`. The modification is to `_VALID_EVENT_TYPES`:

```python
# In src/execution/state.py
_VALID_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "daily_circuit_breaker_activation",
        "drift_escalation",
        "graceful_pause",
        "graceful_shutdown",
        "ibkr_rejection",
        "kill_switch_activation",
        "portfolio_risk_rejection",   # ← NEW (Feature 8.3)
        "portfolio_risk_truncation",  # ← NEW (Feature 8.3)
        "risk_gate_rejection",
    }
)
```

The `symbol` field is set to `"*"` for portfolio-wide events (no single symbol).

---

## Configuration Schema

See the Pydantic models in the Data Models section. The new YAML keys live under `risk.portfolio:`.

### Backward Compatibility

When `config.risk.portfolio` is absent from the YAML file, `PortfolioRiskConfig()` defaults apply: all checks disabled, violation policy `"warn"`. The system behaves identically to pre-Feature-8.3. No migration needed.

### Orphaned Override Warning

At config load time, if a `strategy_overrides` key does not match any name in `config.execution.universe_strategies`, a `[SYSTEM.CORE] WARNING` is logged. This is implemented as a `model_validator` on `SystemConfig` (not on `PortfolioRiskConfig` itself, since cross-field validation requires access to `execution.universe_strategies`).

---

## Anti-Overengineering Compliance

### Scope Confirmation

- Initial target scope: up to 500 symbols per universe, typical output ~20 positions.
- Maximum concurrent universe strategies: constrained by capital weights (sum ≤ 1.0).
- Single operator, single broker (IBKR only).
- Deployment: Windows local host AND headless Linux VPS.

### Technology Constraints Verified

- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code.
- [x] All paths use `pathlib.Path` (no path operations in this feature)
- [x] SQLite for all persistence (risk_events table via StatePersistence)
- [x] YAML for configuration (new keys under existing `risk:` section)
- [x] asyncio for concurrency (validate() is synchronous — called from asyncio context)
- [x] Single-process architecture (no microservices)
- [x] Direct Python imports for module communication (no RPC)
- [x] File-based logging (standard `logging` module with domain tags)
- [x] Telegram for notifications (not touched by this feature)
- [x] Headless-capable (no GUI dependencies)

### Complexity Budget

- [x] No abstract factory patterns — direct class instantiation
- [x] No plugin discovery mechanisms — four checks hardcoded in sequence
- [x] No generic middleware chains — explicit check functions called in order
- [x] No event bus abstractions — direct method call from scheduler
- [x] No ORM layers — StatePersistence handles all SQLite via raw SQL
- [x] No multi-broker abstractions — ibapi is the sole broker interface

### Design Simplicity Notes

- `PortfolioRiskPolicy` is one class with one public method. No inheritance hierarchy.
- The four constraint checks are private methods, not a chain-of-responsibility pattern.
- `_ResolvedPortfolioConfig` is a private internal dataclass, not a public abstraction.
- Config override resolution is a simple None-coalescing loop, not a strategy pattern.

---

## Forward-Compatibility Check (§9a)

| Later Feature | Depends on 8.3 | How Current Design Accommodates |
|---|---|---|
| **8.4 — Theoretical Performance Monitor** | `risk_events` rows with `event_type="portfolio_risk_rejection"` | Every rejection and truncation persists a `risk_events` row via the scheduler. The `reason` field contains enough detail for Feature 8.4 to attribute the event. The `"portfolio_risk_rejection"` event type is distinct from other event types. |

No other features in the §9 build order list Feature 8.3 as a dependency. The design does not over-build for hypothetical future needs.

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Notes |
|---|---|---|
| ☑ Closed Bars Only | N/A — justified | `PortfolioRiskPolicy` does not consume bars. It validates `PortfolioTarget` weights. |
| ☑ 1-Minute Atomic Baseline | N/A — justified | No bar aggregation. Weight-based validation only. |
| ☑ UTC Normalization | N/A — justified | No timestamps in the validation path. Logging uses `datetime.now(UTC)` via `StatePersistence`. |
| ☑ Contiguous Index | N/A — justified | No DataFrame operations. |
| ☑ Parquet Filename Metadata | N/A — justified | No Parquet I/O. |
| ☑ Cross-Timeframe Verification | N/A — justified | No timeframe aggregation. |
| ☑ Staleness Guard | N/A — justified | No market data consumption. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Notes |
|---|---|---|
| ☑ Janus Inbound / Direct Outbound | N/A — justified | `PortfolioRiskPolicy` has no broker interaction. |
| ☑ 3-Policy Order Lifecycle | N/A — justified | Not in the order submission path. |
| ☑ GTC Bracket Children | N/A — justified | Bracket policy handled by `RiskGate`, not this feature. |
| ☑ 10-Gate Risk Matrix | PASS | Individual delta orders still pass through the full 10-gate pipeline after portfolio-level validation. This feature operates BEFORE the per-order gates. |
| ☑ Signal Freshness Windows | N/A — justified | Universe signals are fresh-by-definition (generated at wake time). |
| ☑ No-Fly Zone (Close) | N/A — justified | Universe strategies exempt from session-close no-fly zone. |
| ☑ Daily Strategy Wake | N/A — justified | Wake scheduling managed by `UniverseRebalanceScheduler`, not by this feature. |
| ☑ Write-Ahead Order Audit | N/A — justified | Write-ahead audit handled by `ExecutionManager.submit_signal()`, downstream of this feature. |
| ☑ PermId Tracking | N/A — justified | PermId tracking is post-submission. |
| ☑ Decimal Money Path | PASS | All threshold comparisons use `decimal.Decimal`. Config values converted at construction via `Decimal(str(value))`. Position weights converted via `to_execution_decimal()`. Matches the `RiskGate` Gate 6 pattern. |
