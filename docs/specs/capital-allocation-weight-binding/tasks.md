# Implementation Plan: Capital Allocation & Weight Binding (Feature 5.2)

## Overview

Layered implementation of the `CapitalAllocator` — the per-strategy capital envelope manager for the live execution path — and its supporting `CapitalSummary` frozen dataclass, both in `src/execution/capital.py`. Layer 1 builds `CapitalSummary` as a standalone frozen dataclass with `strategy_name`, `weight`, `allocated`, `exposure`, and `available` fields — all `decimal.Decimal`, no dependencies beyond stdlib. Layer 2 builds the `CapitalAllocator` core: constructor with fail-fast weight validation (pattern matching, range checks, sum ≤ 1.0, Decimal conversion via `to_execution_decimal()`), the `_compute_exposure()` private helper that reads `VirtualLedger.get_all_positions()` and sums `abs(qty) × avg_entry_price` per strategy, and the `update_account_equity()` setter with non-positive/NaN/Inf rejection. Layer 3 builds all public runtime methods: `check()` implementing the `CapitalReservationChecker` protocol for Risk Gate 7 (kill switch guard → zero/negative shortcut → unknown strategy → equity unavailable → available ≥ notional), `validate_activation()` with its three ordered checks (weight exists → equity set → not over-allocated), `get_capital_summary()`, `get_all_summaries()`, and `log_orphaned_weights()`. Layer 4 integrates with the package: adds `CapitalAllocator` and `CapitalSummary` to `src/execution/__init__.py` exports, modifies `StrategyDispatcher.__init__()` to accept an optional `capital_allocator` parameter, replaces Step 6 in `_activate_single_strategy()` with a `validate_activation()` call (falling back to the existing simple weight check when `capital_allocator is None`), and adds the post-activation `log_orphaned_weights()` call at the end of `_activate_strategies()`. Layer 5 implements all 7 correctness property-based tests from the design document using Hypothesis. Layer 6 runs the full verification gate: complete test suite, ruff, lint-imports, and 100% coverage target for `src/execution/capital.py`.

## Tasks

- [x] 1. Layer 1 — CapitalSummary frozen dataclass (independent leaf)
  - [x] 1.1 Implement `CapitalSummary` frozen dataclass and module skeleton in `src/execution/capital.py`
    - Create `src/execution/capital.py` with module docstring describing the capital allocation engine (CA-01 through CA-05).
    - Add imports: `dataclasses`, `decimal.Decimal`, `asyncio`, `logging`, `re`, `src.core.config.SystemConfig`, `src.core.errors.ConfigurationError`, `src.core.precision.to_execution_decimal`, `src.execution.execution.VirtualLedger`.
    - Add module-level `logger = logging.getLogger(__name__)` and domain constants: `_STRATEGY_DOMAIN = {"domain": "[STRATEGY.EXEC]"}`, `_ORDER_DOMAIN = {"domain": "[ORDER.MGMT]"}`, `_SYSTEM_DOMAIN = {"domain": "[SYSTEM.CORE]"}`.
    - Add module-level sentinel constants: `_ZERO = Decimal("0")`, `_ONE = Decimal("1")`.
    - Add name validation constants: `_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")`, `_NAME_MAX_LENGTH = 64`.
    - Implement `CapitalSummary` as a `@dataclass(frozen=True)` with fields: `strategy_name: str`, `weight: Decimal`, `allocated: Decimal`, `exposure: Decimal`, `available: Decimal`.
    - Add `__all__: list[str] = ["CapitalAllocator", "CapitalSummary"]`.
    - _Requirements: 7.1, 7.2, 7.4, NFR-2_
    - **Files Modified**: `src/execution/capital.py`
    - **Dependencies**: None (leaf module, new file)
    - **Testing Criteria**: `ruff check src/execution/capital.py`
    - **Estimated Complexity**: Low

  - [x]* 1.2 Write unit tests for `CapitalSummary`
    - Test construction with valid Decimal fields produces a frozen instance.
    - Test `CapitalSummary` is immutable: assigning to any field raises `FrozenInstanceError`.
    - Test all monetary fields (`weight`, `allocated`, `exposure`, `available`) accept and store `Decimal` values.
    - Test `strategy_name` stores a string matching the BaseStrategy name pattern.
    - Test equality: two `CapitalSummary` instances with identical fields are equal.
    - _Requirements: 7.1, 7.4, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_capital.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital.py -v -k "capital_summary"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 1
  - Ensure all checks pass: `ruff check src/execution/capital.py` (zero violations), `pytest tests/unit/execution/test_capital.py -x --tb=short` (zero failures).

- [x] 3. Layer 2 — CapitalAllocator constructor, weight validation, exposure computation, equity injection
  - [x] 3.1 Implement `CapitalAllocator.__init__()` with weight validation in `src/execution/capital.py`
    - Implement `CapitalAllocator.__init__(self, config: SystemConfig, ledger: VirtualLedger, kill_switch_event: asyncio.Event) -> None`:
      - Store `self._config`, `self._ledger`, `self._kill_switch_event` as instance attributes.
      - Initialize `self._account_equity: Decimal | None = None`.
      - Iterate `config.capital.strategy_weights` dict:
        - For each `(key, value)` pair, validate key matches `_NAME_PATTERN` and `len(key) <= _NAME_MAX_LENGTH`. Raise `ConfigurationError` on mismatch, identifying the invalid key.
        - Validate `value` is finite, `> 0.0`, and `≤ 1.0`. Raise `ConfigurationError` on violation, identifying the offending key and value.
        - Convert to `Decimal` via `to_execution_decimal(value)` and store in `self._weights: dict[str, Decimal]`.
      - After all individual validations, validate `sum(self._weights.values()) <= _ONE`. Raise `ConfigurationError` if exceeded.
      - If `self._weights` is empty: log WARNING with `_STRATEGY_DOMAIN` ("No strategies have capital allocated").
      - If `0 < sum < 1`: log INFO with `_STRATEGY_DOMAIN` indicating unallocated fraction (formatted to 4 decimal places).
    - The constructor is pure validation + Decimal conversion. No I/O, no network, no database.
    - `kill_switch_event` is mandatory — no default. Missing it raises `TypeError` automatically.
    - _Requirements: 1.1, 1.2, 1.5, 1.6, 1.7, 2.1, 2.2, 2.3, 2.4, 2.5, 5.4, 8.2, NFR-2_
    - **Files Modified**: `src/execution/capital.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/capital.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Implement `_compute_exposure()` private helper in `src/execution/capital.py`
    - Implement `_compute_exposure(self, strategy_name: str) -> Decimal`:
      - Call `self._ledger.get_all_positions()` → `dict[str, dict[str, VirtualPosition]]`.
      - Get `positions = all_positions.get(strategy_name, {})`.
      - Sum `abs(pos.quantity) * pos.avg_entry_price` for each `pos` in `positions.values()` where `pos.side != "FLAT"`.
      - Return the sum, or `_ZERO` if no non-FLAT positions.
    - Complexity: O(P) where P is the number of positions for the single strategy. Typically P < 10.
    - Uses only `Decimal` arithmetic — `VirtualPosition.quantity` and `VirtualPosition.avg_entry_price` are both `Decimal`.
    - _Requirements: 3.1, 3.2, 3.5, NFR-1, NFR-2_
    - **Files Modified**: `src/execution/capital.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/capital.py`
    - **Estimated Complexity**: Low

  - [x] 3.3 Implement `update_account_equity()` setter in `src/execution/capital.py`
    - Implement `update_account_equity(self, equity: Decimal) -> None`:
      - Validate `equity.is_finite()` and `equity > _ZERO`. If invalid: log WARNING with `_SYSTEM_DOMAIN` including the rejected value, return without modifying state.
      - Log INFO with `_SYSTEM_DOMAIN`: previous equity value (or `None`) and new value.
      - Set `self._account_equity = equity`.
    - Invalid values (non-positive, NaN, sNaN, Infinity) are silently rejected with a WARNING — previous equity is retained.
    - _Requirements: 5.1, 5.2, 5.3, NFR-5_
    - **Files Modified**: `src/execution/capital.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/capital.py`
    - **Estimated Complexity**: Low

  - [x]* 3.4 Write unit tests for `CapitalAllocator` constructor and weight validation
    - Test valid weights: `{"my_sma": 0.4, "my_rsi": 0.3}` → construction succeeds, `_weights` contains Decimal values.
    - Test weight sum exactly 1.0 → construction succeeds.
    - Test weight sum exceeds 1.0 → raises `ConfigurationError`.
    - Test individual weight 0.0 → raises `ConfigurationError` identifying the key.
    - Test individual weight negative → raises `ConfigurationError`.
    - Test individual weight NaN → raises `PrecisionError` (from `to_execution_decimal`).
    - Test individual weight Inf → raises `PrecisionError`.
    - Test individual weight > 1.0 → raises `ConfigurationError`.
    - Test invalid key pattern (uppercase, special chars, empty, >64 chars) → raises `ConfigurationError`.
    - Test empty weights dict → WARNING logged, construction succeeds.
    - Test partial allocation (sum < 1.0) → INFO logged with unallocated fraction.
    - Test `kill_switch_event` is mandatory: constructing without it raises `TypeError`.
    - Test `_account_equity` starts as `None` after construction.
    - Test all `_weights` values are `Decimal` instances (not `float`).
    - _Requirements: 1.1, 1.2, 1.5, 1.6, 1.7, 2.1, 2.2, 2.3, 2.4, 2.5, 5.4, 8.2, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_capital.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital.py -v -k "constructor or weight_validation"`
    - **Estimated Complexity**: Medium

  - [x]* 3.5 Write unit tests for `_compute_exposure()` and `update_account_equity()`
    - Test `_compute_exposure()` with no positions for strategy → returns `Decimal("0")`.
    - Test `_compute_exposure()` with one LONG position → `abs(qty) * avg_price`.
    - Test `_compute_exposure()` with one SHORT position → `abs(qty) * avg_price` (same formula, absolute value).
    - Test `_compute_exposure()` with FLAT position → excluded from sum.
    - Test `_compute_exposure()` with multiple symbols (AAPL + MSFT) → sums both.
    - Test `_compute_exposure()` only counts positions for the requested strategy, not other strategies.
    - Test `update_account_equity()` with valid Decimal → updates stored equity, logs INFO.
    - Test `update_account_equity()` with zero → rejected with WARNING, previous equity retained.
    - Test `update_account_equity()` with negative → rejected with WARNING.
    - Test `update_account_equity()` with `Decimal("NaN")` → rejected with WARNING.
    - Test `update_account_equity()` with `Decimal("Infinity")` → rejected with WARNING.
    - Test `update_account_equity()` first call logs `None` as previous value.
    - Test `update_account_equity()` second call logs the prior equity as previous value.
    - _Requirements: 3.1, 3.2, 3.5, 5.1, 5.2, 5.3, EC-4, EC-6, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_capital.py`
    - **Dependencies**: Tasks 3.2, 3.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital.py -v -k "compute_exposure or update_account_equity"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 2
  - Ensure all checks pass: `ruff check src/execution/capital.py` (zero violations), `pytest tests/unit/execution/test_capital.py -x --tb=short` (zero failures).

- [x] 5. Layer 3 — CapitalAllocator public runtime methods
  - [x] 5.1 Implement `check()` (Gate 7 protocol) in `src/execution/capital.py`
    - Implement `check(self, strategy_name: str, notional: Decimal) -> bool`:
      - Step 1: If `self._kill_switch_event.is_set()` → log WARNING with `_ORDER_DOMAIN` (include strategy name), return `False`.
      - Step 2: If `notional <= _ZERO` → return `True` (zero-notional shortcut).
      - Step 3: If `strategy_name not in self._weights` → log WARNING with `_ORDER_DOMAIN` (unknown strategy), return `False`.
      - Step 4: If `self._account_equity is None` → log WARNING with `_STRATEGY_DOMAIN` (equity unavailable), return `False`.
      - Step 5: Compute `allocated = self._account_equity * self._weights[strategy_name]`, `exposure = self._compute_exposure(strategy_name)`, `available = allocated - exposure`.
      - Step 6: Return `available >= notional`.
    - This method implements the `CapitalReservationChecker` protocol defined in `src/execution/risk.py`.
    - Sub-microsecond: single Decimal multiplication + one position-exposure summation + one subtraction. No I/O, no locks.
    - _Requirements: 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 8.1, 8.3, NFR-1_
    - **Files Modified**: `src/execution/capital.py`
    - **Dependencies**: Tasks 3.1, 3.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/capital.py`
    - **Estimated Complexity**: Medium

  - [x] 5.2 Implement `validate_activation()` in `src/execution/capital.py`
    - Implement `validate_activation(self, strategy_name: str) -> None`:
      - Check (a): If `strategy_name not in self._weights` → raise `ConfigurationError` with message containing "no capital weight".
      - Check (b): If `self._account_equity is None` → raise `ConfigurationError` with message containing "equity not yet available".
      - Check (c): Compute `allocated = self._account_equity * self._weights[strategy_name]`, `exposure = self._compute_exposure(strategy_name)`. If `exposure > allocated` → raise `ConfigurationError` with message containing "over-allocated" plus exposure and allocated values.
    - Checks are ordered: stop at first failure. When multiple conditions hold, the error identifies the first failing check.
    - Synchronous (pure arithmetic, no I/O, no async).
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 9.4, EC-1, EC-2, EC-3_
    - **Files Modified**: `src/execution/capital.py`
    - **Dependencies**: Tasks 3.1, 3.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/capital.py`
    - **Estimated Complexity**: Low

  - [x] 5.3 Implement `get_capital_summary()`, `get_all_summaries()`, and `log_orphaned_weights()` in `src/execution/capital.py`
    - Implement `get_capital_summary(self, strategy_name: str) -> CapitalSummary`:
      - If `strategy_name not in self._weights` → raise `KeyError(strategy_name)`.
      - `weight = self._weights[strategy_name]`.
      - `allocated = self._account_equity * weight` if equity is not `None`, else `_ZERO`.
      - `exposure = self._compute_exposure(strategy_name)`.
      - `available = max(allocated - exposure, _ZERO)`.
      - Return `CapitalSummary(strategy_name=strategy_name, weight=weight, allocated=allocated, exposure=exposure, available=available)`.
    - Implement `get_all_summaries(self) -> dict[str, CapitalSummary]`:
      - Return `{name: self.get_capital_summary(name) for name in self._weights}`.
    - Implement `log_orphaned_weights(self, active_strategies: set[str]) -> None`:
      - For each `name in self._weights`, if `name not in active_strategies`, log WARNING with `_STRATEGY_DOMAIN`: "Capital weight key '{name}' has no matching active strategy".
    - _Requirements: 1.3, 1.8, 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 9.1, 9.5, EC-9_
    - **Files Modified**: `src/execution/capital.py`
    - **Dependencies**: Tasks 3.1, 3.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/capital.py`
    - **Estimated Complexity**: Low

  - [x]* 5.4 Write unit tests for `check()` method
    - Test `check()` returns `True` when available capital exceeds notional.
    - Test `check()` returns `False` when available capital is less than notional.
    - Test `check()` returns `True` for zero notional regardless of capital state.
    - Test `check()` returns `True` for negative notional.
    - Test `check()` returns `False` for unknown strategy with positive notional, logs WARNING at `[ORDER.MGMT]`.
    - Test `check()` returns `False` when equity is `None`, logs WARNING at `[STRATEGY.EXEC]`.
    - Test `check()` returns `False` when kill switch is set (even with ample capital), logs WARNING at `[ORDER.MGMT]`.
    - Test `check()` with kill switch set returns `False` for zero notional (kill switch overrides shortcut).
    - Test `check()` with multiple strategies: strategy A's positions don't affect strategy B's check.
    - Test `check()` at exact boundary: available == notional → returns `True`.
    - Test `check()` correctly computes available as `equity * weight - exposure`.
    - _Requirements: 4.1, 4.2, 4.4, 4.5, 4.6, 4.7, 8.1, 8.3, EC-5, EC-7, NFR-1_
    - **Files Modified**: `tests/unit/execution/test_capital.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital.py -v -k "check"`
    - **Estimated Complexity**: Medium

  - [x]* 5.5 Write unit tests for `validate_activation()`, visibility methods, and orphaned weight logging
    - Test `validate_activation()` succeeds for strategy with weight, equity set, and zero exposure.
    - Test `validate_activation()` raises `ConfigurationError` for missing weight (message contains "no capital weight").
    - Test `validate_activation()` raises `ConfigurationError` when equity is `None` (message contains "equity not yet available").
    - Test `validate_activation()` raises `ConfigurationError` when over-allocated (message contains "over-allocated" plus exposure and allocated values).
    - Test ordered validation: when both weight missing AND equity `None`, error is about missing weight (first check).
    - Test `get_capital_summary()` returns correct `CapitalSummary` with expected field values.
    - Test `get_capital_summary()` when equity is `None` → `allocated=Decimal("0")`, `available=Decimal("0")`.
    - Test `get_capital_summary()` raises `KeyError` for unknown strategy.
    - Test `get_all_summaries()` returns one entry per configured weight key.
    - Test `get_all_summaries()` with empty weights → returns empty dict.
    - Test `log_orphaned_weights()` logs WARNING for weight keys not in active strategies set.
    - Test `log_orphaned_weights()` no warnings when all weight keys have active strategies.
    - Test restart idempotence: construct with rehydrated VirtualLedger positions, set equity → `get_capital_summary()` reflects the rehydrated exposure.
    - _Requirements: 1.3, 6.1, 6.2, 6.3, 6.4, 7.1, 7.2, 7.3, 7.5, 7.6, 7.7, 9.1, 9.3, 9.4, EC-1, EC-2, EC-3, EC-9_
    - **Files Modified**: `tests/unit/execution/test_capital.py`
    - **Dependencies**: Tasks 5.2, 5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital.py -v -k "validate_activation or get_capital_summary or get_all_summaries or orphaned"`
    - **Estimated Complexity**: Medium

  - [x]* 5.6 Write integration test for RiskGate with injected CapitalAllocator (Gate 7 rejection path)
    - Construct a `RiskGate` with `capital_checker` set to a `CapitalAllocator` instance that has insufficient capital for the test strategy.
    - Submit a signal through the risk gate pipeline and verify Gate 7 rejects the order with reason `"insufficient_capital"`.
    - Construct a `RiskGate` with `capital_checker` set to a `CapitalAllocator` with sufficient capital → Gate 7 passes.
    - Verify the `GateResult` includes gate number 7 in the rejection details.
    - _Requirements: 4.3, NFR-3_
    - **Files Modified**: `tests/unit/execution/test_capital.py`
    - **Dependencies**: Tasks 5.1, 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital.py -v -k "risk_gate_integration"`
    - **Estimated Complexity**: Medium

- [x] 6. Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/capital.py` (zero violations), `pytest tests/unit/execution/test_capital.py -x --tb=short` (zero failures).

- [x] 7. Layer 4 — Package exports and dispatcher integration
  - [x] 7.1 Update `src/execution/__init__.py` with `CapitalAllocator` and `CapitalSummary` exports
    - Add import: `from src.execution.capital import CapitalAllocator, CapitalSummary`.
    - Add `"CapitalAllocator"` and `"CapitalSummary"` to the `__all__` list (maintain alphabetical sort).
    - _Requirements: NFR-3_
    - **Files Modified**: `src/execution/__init__.py`
    - **Dependencies**: Task 5.3 must be complete (all public names finalized)
    - **Testing Criteria**: `ruff check src/execution/__init__.py`
    - **Estimated Complexity**: Low

  - [x] 7.2 Modify `StrategyDispatcher.__init__()` to accept optional `capital_allocator` parameter
    - Add `capital_allocator: Any | None = None` as a new keyword parameter after `kill_switch_event` and before `notifier` in `StrategyDispatcher.__init__()`.
    - Store as `self._capital_allocator = capital_allocator`.
    - The parameter is optional for backward compatibility — existing tests that don't inject a `CapitalAllocator` continue to work.
    - _Requirements: 6.4_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Low

  - [x] 7.3 Replace Step 6 in `_activate_single_strategy()` with `validate_activation()` call
    - Replace the current Step 6 (`if strat_name not in self._config.capital.strategy_weights`) with:
      - If `self._capital_allocator is not None`: wrap `self._capital_allocator.validate_activation(strat_name)` in a try/except `ConfigurationError`. On exception: log ERROR with `_STRATEGY_DOMAIN` including the exception message, return.
      - If `self._capital_allocator is None`: retain the existing simple weight-existence check as fallback.
    - This preserves backward compatibility: tests constructing `StrategyDispatcher` without `capital_allocator` still use the old path.
    - _Requirements: 6.1, 6.2, 6.3, 6.4_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Low

  - [x] 7.4 Add post-activation `log_orphaned_weights()` call to `_activate_strategies()`
    - At the end of `_activate_strategies()`, after the `for name in strategy_names` loop, add:
      - If `self._capital_allocator is not None`: call `self._capital_allocator.log_orphaned_weights(activated_names)`.
    - `activated_names` is the existing `set[str]` that already tracks which strategies were successfully activated.
    - _Requirements: 1.3, EC-9_
    - **Files Modified**: `src/execution/dispatcher.py`
    - **Dependencies**: Task 7.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/dispatcher.py`
    - **Estimated Complexity**: Low

  - [x]* 7.5 Write unit tests for dispatcher integration
    - Test `StrategyDispatcher` construction with `capital_allocator=None` → works (backward compat).
    - Test `StrategyDispatcher` construction with a `CapitalAllocator` instance → `self._capital_allocator` is set.
    - Test `_activate_single_strategy()` with `capital_allocator` that raises `ConfigurationError` from `validate_activation()` → strategy not activated, ERROR logged.
    - Test `_activate_single_strategy()` with `capital_allocator` that passes `validate_activation()` → strategy proceeds to Step 7 and beyond.
    - Test `_activate_single_strategy()` with `capital_allocator=None` → falls back to simple weight check (existing behavior).
    - Test `_activate_strategies()` calls `log_orphaned_weights()` with `activated_names` set after activation loop.
    - Test `_activate_strategies()` with `capital_allocator=None` → no `log_orphaned_weights()` call.
    - Test existing dispatcher unit tests still pass (no regressions from the optional parameter).
    - _Requirements: 1.3, 6.1, 6.2, 6.3, 6.4, EC-9_
    - **Files Modified**: `tests/unit/execution/test_dispatcher.py`
    - **Dependencies**: Tasks 7.2, 7.3, 7.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dispatcher.py -v -k "capital_allocator or activate_single_strategy_capital"`
    - **Estimated Complexity**: Medium

- [x] 8. Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/capital.py src/execution/__init__.py src/execution/dispatcher.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short` (zero regressions across all execution tests), `lint-imports` (all import contracts pass).

- [x] 9. Layer 5 — Property-based tests (Hypothesis)
  - [x]* 9.1 Write property test for capital arithmetic invariant with per-strategy isolation (Property 1)
    - **Property 1: Capital Arithmetic Invariant with Per-Strategy Isolation** — for any valid configuration of N strategies (N ≥ 1) with valid weights summing to ≤ 1.0, any positive account equity, and any set of VirtualLedger positions distributed across those strategies, the `CapitalSummary` for each strategy SHALL satisfy: `summary.allocated == account_equity * summary.weight`, `summary.exposure == sum(abs(pos.quantity) * pos.avg_entry_price)` for only that strategy's own positions, `summary.available == max(summary.allocated - summary.exposure, Decimal("0"))`.
    - Use Hypothesis to generate: random positive Decimal equity values, random valid weight dicts (1-5 strategies, values in (0, 1], sum ≤ 1.0), random VirtualPosition sets (multi-strategy, multi-symbol, with LONG/SHORT/FLAT sides). Inject positions via `VirtualLedger.restore_position()`. Verify arithmetic identities for each strategy independently.
    - Tag: `# Feature: capital-allocation-weight-binding, Property 1: Capital Arithmetic Invariant with Per-Strategy Isolation`
    - **Validates: Requirements 1.1, 3.1, 3.2, 7.2**
    - _Requirements: 1.1, 3.1, 3.2, 7.2_
    - **Files Modified**: `tests/unit/execution/test_capital_properties.py`
    - **Dependencies**: Tasks 5.1, 5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital_properties.py -v -k "property_1"`
    - **Estimated Complexity**: Medium

  - [x]* 9.2 Write property test for Gate 7 boolean correctness (Property 2)
    - **Property 2: Gate 7 Boolean Correctness** — for any valid CapitalAllocator with equity set and kill switch not active, for any strategy present in weight config and for any positive notional: `check()` returns `True` iff `(equity × weight) - exposure >= notional`. Corollary: zero/negative notional → always `True`. Unknown strategy or `None` equity → always `False`.
    - Use Hypothesis to generate random (equity, weight, positions, notional) tuples. Compute expected boolean independently and assert match.
    - Tag: `# Feature: capital-allocation-weight-binding, Property 2: Gate 7 Boolean Correctness`
    - **Validates: Requirements 4.2, 4.5, 4.6, 4.7, 3.3, 3.4**
    - _Requirements: 4.2, 4.5, 4.6, 4.7, 3.3, 3.4_
    - **Files Modified**: `tests/unit/execution/test_capital_properties.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital_properties.py -v -k "property_2"`
    - **Estimated Complexity**: Medium

  - [x]* 9.3 Write property test for weight validation rejects invalid configurations (Property 3)
    - **Property 3: Weight Validation Rejects Invalid Configurations** — for any `strategy_weights` dict where at least one of: (a) any value ≤ 0.0, NaN, or Inf, (b) any value > 1.0, (c) sum > 1.0, (d) any key not matching `^[a-z][a-z0-9_]*$` or exceeding 64 chars — construction raises `ConfigurationError` or `PrecisionError`. Conversely, valid dicts (all values in (0.0, 1.0], finite, sum ≤ 1.0, keys match pattern) → construction succeeds.
    - Use Hypothesis to generate both valid and invalid weight dicts. Assert construction outcome matches expected.
    - Tag: `# Feature: capital-allocation-weight-binding, Property 3: Weight Validation Rejects Invalid Configurations`
    - **Validates: Requirements 1.6, 1.7, 2.1, 2.4, 2.5**
    - _Requirements: 1.6, 1.7, 2.1, 2.4, 2.5_
    - **Files Modified**: `tests/unit/execution/test_capital_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital_properties.py -v -k "property_3"`
    - **Estimated Complexity**: Medium

  - [x]* 9.4 Write property test for Decimal type invariant (Property 4)
    - **Property 4: Decimal Type Invariant** — for any valid CapitalAllocator and any strategy in the weight config, every monetary field in the returned `CapitalSummary` (`weight`, `allocated`, `exposure`, `available`) SHALL be an instance of `decimal.Decimal`. No `float` or `numpy.float64` appears.
    - Use Hypothesis to generate random valid configurations with positions. Assert `isinstance(field, Decimal)` for all four monetary fields.
    - Tag: `# Feature: capital-allocation-weight-binding, Property 4: Decimal Type Invariant`
    - **Validates: Requirements 3.5, NFR-2**
    - _Requirements: 3.5, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_capital_properties.py`
    - **Dependencies**: Task 5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital_properties.py -v -k "property_4"`
    - **Estimated Complexity**: Low

  - [x]* 9.5 Write property test for kill switch overrides all capital checks (Property 5)
    - **Property 5: Kill Switch Overrides All Capital Checks** — for any CapitalAllocator where `kill_switch_event.is_set()` is `True`, and for any strategy name (in config or not) and any notional (positive, zero, or negative): `check()` returns `False`.
    - Use Hypothesis to generate arbitrary strategy names and notional values with kill switch set. Assert all return `False`.
    - Tag: `# Feature: capital-allocation-weight-binding, Property 5: Kill Switch Overrides All Capital Checks`
    - **Validates: Requirements 8.1, 8.3**
    - _Requirements: 8.1, 8.3_
    - **Files Modified**: `tests/unit/execution/test_capital_properties.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital_properties.py -v -k "property_5"`
    - **Estimated Complexity**: Low

  - [x]* 9.6 Write property test for activation gate ordered validation (Property 6)
    - **Property 6: Activation Gate Ordered Validation** — for any strategy name and CapitalAllocator state, `validate_activation()` raises `ConfigurationError` iff at least one condition holds (checked in order): (a) name not in weights → message contains "no capital weight", (b) equity is `None` → message contains "equity not yet available", (c) exposure > allocated → message contains "over-allocated". When multiple conditions hold, the message identifies the first failing check.
    - Use Hypothesis to generate (strategy_name, weight_presence, equity_state, exposure_level) combinations. Verify raise/no-raise and message content match the ordered check semantics.
    - Tag: `# Feature: capital-allocation-weight-binding, Property 6: Activation Gate Ordered Validation`
    - **Validates: Requirements 6.1, 6.2, 6.3, 9.4**
    - _Requirements: 6.1, 6.2, 6.3, 9.4_
    - **Files Modified**: `tests/unit/execution/test_capital_properties.py`
    - **Dependencies**: Task 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital_properties.py -v -k "property_6"`
    - **Estimated Complexity**: Medium

  - [x]* 9.7 Write property test for invalid equity update preserves previous value (Property 7)
    - **Property 7: Invalid Equity Update Preserves Previous Value** — for any CapitalAllocator with a previously set valid equity E, and for any invalid equity input (non-positive, NaN, sNaN, Infinity), calling `update_account_equity()` leaves internal equity unchanged at E, such that subsequent `get_capital_summary()` calls still use E.
    - Use Hypothesis to generate valid equity values and invalid update attempts. Verify summary `allocated` field is unchanged after invalid update.
    - Tag: `# Feature: capital-allocation-weight-binding, Property 7: Invalid Equity Update Preserves Previous Value`
    - **Validates: Requirements 5.2**
    - _Requirements: 5.2_
    - **Files Modified**: `tests/unit/execution/test_capital_properties.py`
    - **Dependencies**: Tasks 3.3, 5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_capital_properties.py -v -k "property_7"`
    - **Estimated Complexity**: Low

- [x] 10. Checkpoint — Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

- [x] 11. Layer 6 — Final verification
  - [x] 11.1 Full test suite, ruff, lint-imports, coverage verification
    - Run `ruff check src/execution/capital.py src/execution/__init__.py src/execution/dispatcher.py` — zero violations.
    - Run `ruff format --check src/execution/capital.py` — already formatted.
    - Run `pytest tests/unit/execution/test_capital.py tests/unit/execution/test_capital_properties.py -x --tb=short` — zero failures.
    - Run `pytest tests/unit/execution/ -x --tb=short` — zero regressions across all execution package tests.
    - Run `lint-imports` — all import contracts pass.
    - Run `pytest tests/unit/execution/test_capital.py tests/unit/execution/test_capital_properties.py --cov=src/execution/capital --cov-report=term-missing --cov-fail-under=100` — 100% line coverage for `src/execution/capital.py`.
    - _Requirements: NFR-3_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All prior tasks must be complete
    - **Testing Criteria**: All commands above must pass with zero failures and zero uncovered lines
    - **Estimated Complexity**: Low

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation
- Property tests validate universal correctness properties from design.md
- Unit tests validate specific examples and edge cases
- Coverage target is 100% for `src/execution/capital.py` (critical path — live order path includes Gate 7)
- No TWS connection required for any test — all tests use injected `VirtualLedger` and `SystemConfig` instances
- The `capital_allocator` parameter on `StrategyDispatcher` is optional to preserve backward compatibility with existing tests

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "3.1"] },
    { "id": 2, "tasks": ["3.2", "3.3", "3.4"] },
    { "id": 3, "tasks": ["3.5", "5.1", "5.2", "5.3"] },
    { "id": 4, "tasks": ["5.4", "5.5", "5.6", "7.1", "9.3"] },
    { "id": 5, "tasks": ["7.2", "9.1", "9.2", "9.4", "9.5", "9.7"] },
    { "id": 6, "tasks": ["7.3", "9.6"] },
    { "id": 7, "tasks": ["7.4"] },
    { "id": 8, "tasks": ["7.5"] },
    { "id": 9, "tasks": ["11.1"] }
  ]
}
```
