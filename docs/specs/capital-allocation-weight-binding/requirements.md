# Requirements Document

## Introduction

Feature 5.2: Capital Allocation & Weight Binding implements per-strategy capital envelope management for the live execution path. This feature creates `src/execution/capital.py` containing a `CapitalAllocator` class that reads configurable strategy weights from `config.yaml → capital.strategy_weights`, computes each strategy's allocated and available capital using `decimal.Decimal` arithmetic against the IBKR-reported account equity, and implements the `CapitalReservationChecker` protocol consumed by Risk Gate 7 in `src/execution/risk.py`. The module enforces hard capital reservation — no strategy may borrow from another's unused allocation — and provides activation gating, kill switch defense-in-depth, and per-strategy capital visibility summaries. All capital state is derived at runtime from config, account equity, and the Virtual Ledger; no dedicated persistence is required.

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---------------|-----------|--------------------------|
| `tech_constraints.md` | PRIMARY | §1 Decimal money path (all capital arithmetic), §2 asyncio single-thread model, §9 prohibition table (floating-point drawdown arithmetic banned) |
| `execution_live.md` | PRIMARY | §1 strategy-owned sizing / static constraint matrix, §9 Gate 7 capital reservation check, §2 strategy isolation (capital isolation on disable) |
| `contracts.md` | PRIMARY | §1 OOP (composition, DI, no global singletons), §10 virtual ledger per-strategy accounting, §12 boot reconciliation position verification |
| `product_requirements.md` | PRIMARY | §4 CA-01 through CA-05 requirement IDs, §2 config schema (capital section), §4 RM-03/RM-05 boundary |
| `architecture.md` | SECONDARY | §3 `src/execution/` module responsibilities, §4 cross-contamination prevention, §9 `__all__` exports |
| `data_pipeline.md` | NOT APPLICABLE | Capital allocation is pure arithmetic on positions and config — no data pipeline interaction. |
| `spec_generation_framework.md` | GOVERNANCE | §1 steering map, §5 guardrails, §6 anti-overengineering, §9 build order, §9a forward-compatibility |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance | Resolution |
|---------|-------|-----------|------------|
| #2 | Capital Weight Binding Mechanism | **DIRECTLY GOVERNS** — this feature resolves it | Implemented as specified: weights map by `BaseStrategy.name`. Missing weight → reject activation (fail-fast). Orphaned weight key → log WARNING. See Req 1 and Req 3. |
| #9 | Multi-Strategy Same-Symbol — Order Netting | Relevant — capital reservation computed per-strategy independently | Capital is per-strategy. Strategy A's capital envelope is independent of Strategy B's even when they trade the same symbol. The capital check sees only the requesting strategy's weight and exposure. |
| #15 | DI Application Context (LiveContext) | Relevant — capital module receives config via constructor injection | `CapitalAllocator` receives `SystemConfig` and `VirtualLedger` via constructor. Compatible with `LiveContext` pattern — can be added as a field in a future `LiveContext` extension. |
| #20 | Universe Strategy Forward-Guard | Relevant — weight binding uses `BaseStrategy.name` which applies to both strategy types | Weight lookup uses strategy name string only. No assumption about single-symbol or multi-symbol. `BaseUniverseStrategy` (Phase 8) strategies will use the same `capital.strategy_weights` config and the same `CapitalAllocator.check()` interface. |

---

## Audit & Backlog Cross-Reference

### audit_notes.md

| Entry | Relevance | How Addressed |
|-------|-----------|---------------|
| 2026-09-03 — Track C: `LiveContext` adopted for Phase 4 | Relevant — capital module follows the constructor injection pattern from `LiveContext` | `CapitalAllocator` receives dependencies via constructor. When wired into `live.py`, it receives config and ledger from the same `LiveContext`-constructed object graph. No new `LiveContext` field added in this feature — the allocator is a peer object, not an infrastructure dependency. |
| 2026-09-03 — Track C C-11: Timeframe-proportional computation budgets | Not directly relevant | Capital check is sub-microsecond arithmetic — no computation budget interaction. |

### review_backlog.md

| Entry | Relevance | How Addressed |
|-------|-----------|---------------|
| Feature 4.4 T3: Gate 6 concentration uses `last_price` for ALL positions | Tangential — Gate 6 and Gate 7 are sequential but independent | Capital check (Gate 7) receives `notional` as `Decimal` from the risk gate call site. It does not reference `last_price` or position prices independently. The Gate 6 simplification does not affect Gate 7. |
| Feature 4.4 T2: `_write_risk_event()` stub | Tangential — risk event writes include Gate 7 rejections | The existing `_write_risk_event()` stub in `execution.py` already covers Gate 7 rejections via `event_type='risk_gate_rejection'`. No additional change needed in this feature. |
| Feature 4.5 T3: `live.py` / `ExecutionManager` not wired to `StatePersistence` | Resolved in Feature 4.6 | Marked resolved in backlog. Capital module wiring in `live.py` follows the same pattern — external construction, injection via constructor. |
| Feature 5.1 T3: `_dispatch_bar()` passes `last_price=0.0` when `None` | Tangential — capital check uses the `notional` value computed by Gate 7, which uses `current_qty * last_price`. A `0.0` last_price produces `0.0` notional, which would pass the capital check (available >= 0). But the signal is already rejected by `ExecutionManager.submit_signal()` validation for invalid `last_price` before reaching the risk gate. | No action needed. |

---

## Glossary

- **Capital_Allocator**: The `CapitalAllocator` class in `src/execution/capital.py`. Computes per-strategy available capital and implements the `CapitalReservationChecker` protocol for Gate 7.
- **Account_Equity**: The total account equity reported by IBKR (`NetLiquidation` value). Injected into the Capital_Allocator as a `Decimal` value via a setter method. Updated periodically from IBKR `reqAccountSummary` callbacks.
- **Strategy_Weight**: A `float` value from `config.yaml → capital.strategy_weights` mapping a strategy name to its fractional allocation (0.0 to 1.0). Converted to `Decimal` at the Capital_Allocator construction boundary.
- **Current_Exposure**: The absolute notional value of a strategy's open positions, computed as `sum(abs(position.quantity) * position.avg_entry_price)` across all symbols for that strategy. All arithmetic in `Decimal`.
- **Available_Capital**: The amount a strategy may still deploy. Formula: `(Account_Equity × Strategy_Weight) - Current_Exposure`. A derived value computed on every read — never cached or persisted.
- **Capital_Summary**: A frozen dataclass providing a read-only view of a strategy's capital state: allocated, exposure, available, weight.
- **Notional**: The `Decimal` value passed to Gate 7 by the risk gate: `current_qty * last_price`. Represents the USD value of the proposed order.

---

## Requirements

### Requirement 1: Weighted Fractional Allocation

**User Story:** As a live system operator, I want each strategy to receive a configurable fraction of total account equity as its capital envelope, so that I can control per-strategy risk exposure and prevent any single strategy from consuming the full account.

#### Acceptance Criteria

1. THE Capital_Allocator SHALL compute a strategy's allocated capital as `Account_Equity × Strategy_Weight` using `decimal.Decimal` arithmetic exclusively, where Account_Equity is the latest IBKR-reported `NetLiquidation` value converted to `Decimal` via `to_execution_decimal()` (CA-01, `tech_constraints.md` §1).
2. THE Capital_Allocator SHALL read Strategy_Weight values from `config.yaml → capital.strategy_weights` at construction time, converting each `float` weight to `Decimal` via the `to_execution_decimal()` boundary function in `src/core/precision.py` — never via scattered `Decimal(str(weight))` calls (CA-01, `tech_constraints.md` §1 Type Casting Boundary).
3. WHEN a strategy name present in `capital.strategy_weights` does not match any active `BaseStrategy.name`, THE Capital_Allocator SHALL log a WARNING at `[STRATEGY.EXEC]` domain including the orphan key name but continue operation without failure (spec_phase_issues #2 pre-decided resolution).
4. WHEN a strategy whose `BaseStrategy.name` is not present in `capital.strategy_weights` attempts activation, THE Capital_Allocator SHALL raise a `ConfigurationError` that prevents that strategy from activating (spec_phase_issues #2 pre-decided resolution).
5. THE Capital_Allocator SHALL treat all weight-to-Decimal conversions as a single boundary operation during construction — never at call time inside the hot path.
6. IF any individual weight value in `capital.strategy_weights` is less than or equal to `0.0`, is not finite (NaN or Inf), or exceeds `1.0`, THEN THE Capital_Allocator SHALL raise a `ConfigurationError` at construction time before any strategy activates (CA-02).
7. THE Capital_Allocator SHALL validate at construction time that the sum of all `strategy_weights` values does not exceed `Decimal("1.0")` and SHALL raise a `ConfigurationError` if exceeded (CA-02).
8. WHEN Account_Equity has not yet been received from IBKR (value is `None` or no `accountSummary` callback has arrived), THE Capital_Allocator SHALL return `Decimal("0")` as the allocated capital for any strategy and SHALL log a WARNING at `[STRATEGY.EXEC]` domain on EVERY allocation request indicating that equity is unavailable — no deduplication or once-only suppression.

### Requirement 2: Weight Validation

**User Story:** As a live system operator, I want the system to reject invalid weight configurations at startup, so that I am not surprised by capital allocation failures during trading.

#### Acceptance Criteria

1. IF the sum of all `capital.strategy_weights` values exceeds 1.0, THEN THE Capital_Allocator SHALL raise a `ConfigurationError` at construction time (CA-02). Note: `CapitalConfig` already validates `sum ≤ 1.0` at config load — this is a defense-in-depth check at the runtime layer.
2. WHEN the `capital.strategy_weights` dict is empty (no strategies configured), THE Capital_Allocator SHALL log a WARNING at `[STRATEGY.EXEC]` domain indicating no strategies have capital allocated, and THE Capital_Allocator SHALL continue construction without error.
3. WHEN the sum of all weights is less than 1.0 but greater than 0.0, THE Capital_Allocator SHALL log an INFO message at `[STRATEGY.EXEC]` domain indicating the unallocated fraction (formatted to 4 decimal places) is held as cash reserve.
4. THE Capital_Allocator SHALL validate that each individual weight satisfies `0.0 < w ≤ 1.0` and is finite. IF any weight is exactly 0.0, negative, NaN, or Inf, THEN THE Capital_Allocator SHALL raise a `ConfigurationError` identifying the offending strategy name and the invalid value.
5. THE Capital_Allocator SHALL validate that each weight key matches the `^[a-z][a-z0-9_]*$` pattern and is between 1 and 64 characters (consistent with `BaseStrategy.name` rules per `NAME_PATTERN` and `NAME_MAX_LENGTH` in `src/strategy/base.py`). IF any key is malformed, THEN THE Capital_Allocator SHALL raise a `ConfigurationError` identifying the invalid key.

### Requirement 3: Hard Capital Reservation

**User Story:** As a live system operator, I want each strategy's capital to be strictly isolated from other strategies, so that one strategy's losses cannot consume another strategy's capital allocation.

#### Acceptance Criteria

1. THE Capital_Allocator SHALL compute each strategy's Available_Capital as `(Account_Equity × Strategy_Weight) - Current_Exposure`, where Account_Equity is the broker-reported `NetLiquidation` value converted to `decimal.Decimal` via `to_execution_decimal()` before any arithmetic, Strategy_Weight is the `config.yaml → capital.strategy_weights` entry matching the strategy's `name` property, and each strategy's computation is independent with no shared intermediate accumulator across strategies (CA-03, CA-04).
2. THE Capital_Allocator SHALL compute Current_Exposure from `VirtualLedger.get_all_positions()`, summing `abs(position.quantity) × position.avg_entry_price` for only the positions keyed under the requesting strategy's `name` — never including positions belonging to other strategies, and never netting long against short positions within the same strategy (CA-03, spec_phase_issues #9).
3. IF a strategy's computed Available_Capital is zero or negative, THEN THE Capital_Allocator `check()` method SHALL return `False` for any positive notional value for that strategy. The distinction between entry orders (rejected) and exit orders (permitted regardless of capital) is enforced by the caller (execution manager / risk gate pipeline), not by the `check()` method itself — the capital allocator reports available capital, and the execution layer decides whether to apply the capital gate to a given order type (CA-03, `reservation_mode: "hard"`).
4. IF a strategy requests an entry order whose notional value exceeds its Available_Capital but Available_Capital is positive, THEN THE Capital_Allocator SHALL reject the order — never sourcing the shortfall from another strategy's unused allocation, even if that other strategy has zero exposure (CA-03, `reservation_mode: "hard"`).
5. FOR ALL `decimal.Decimal` computations in the Capital_Allocator — including Available_Capital, Current_Exposure, and all comparison operations — THE Capital_Allocator SHALL use `Decimal` operands exclusively, converting any broker-sourced float inputs through `to_execution_decimal()` at the entry boundary, with no intermediate `float` or `numpy.float64` values in the computation path (`tech_constraints.md` §1).

### Requirement 4: Gate 7 — Capital Reservation Check

**User Story:** As a live system operator, I want every order to be validated against its strategy's remaining capital before submission, so that a strategy cannot exceed its allocated budget.

#### Acceptance Criteria

1. THE Capital_Allocator SHALL implement the `CapitalReservationChecker` protocol defined in `src/execution/risk.py`: `check(self, strategy_name: str, notional: Decimal) -> bool`.
2. WHEN `check()` is called with a `strategy_name` present in the weight configuration, THE Capital_Allocator SHALL compute `Available_Capital` as `(Account_Equity × Strategy_Weight) - Current_Exposure` using `decimal.Decimal` arithmetic exclusively, and return `True` if `Available_Capital >= notional`, `False` otherwise.
3. WHEN `check()` returns `False`, THE Risk_Gate SHALL reject the order at Gate 7 with reason `"insufficient_capital"` and log a WARNING at `[ORDER.MGMT]` domain (existing behavior in `risk.py`).
4. THE `check()` method SHALL complete in O(1) time relative to the number of strategies (it reads only the requesting strategy's positions), with total wall-clock time under 1 microsecond (single multiplication + subtraction on `Decimal` values, no I/O, no locks).
5. IF Account_Equity has not been set (is `None`), THEN THE `check()` method SHALL return `False` for all strategies and log a WARNING at `[STRATEGY.EXEC]` domain indicating account equity is unavailable.
6. IF `strategy_name` is not present in the weight configuration, THEN THE `check()` method SHALL return `False` and log a WARNING at `[ORDER.MGMT]` domain indicating the strategy has no capital allocation.
7. WHEN `notional` is zero or negative, THE `check()` method SHALL return `True` (a zero-notional order consumes no capital, and negative values are architecturally unreachable but treated as non-consuming for safety).

### Requirement 5: Account Equity Injection

**User Story:** As a live system operator, I want the capital module to use IBKR's reported account equity for allocation calculations, so that allocations reflect the actual account value.

#### Acceptance Criteria

1. THE Capital_Allocator SHALL provide a `update_account_equity(equity: Decimal) -> None` method that replaces the stored account equity value with the provided value and makes the new value effective for all subsequent `check()`, `get_capital_summary()`, and `validate_activation()` calls within the same event loop turn.
2. WHEN `update_account_equity()` is called with a valid value, THE Capital_Allocator SHALL validate that `equity.is_finite()` returns `True` and `equity > Decimal("0")`. IF the value is non-positive, NaN, sNaN, or Infinity, THEN THE Capital_Allocator SHALL log a WARNING at `[SYSTEM.CORE]` domain including the rejected value and retain the previous account equity value unchanged.
3. WHEN `update_account_equity()` is called with a valid value, THE Capital_Allocator SHALL log an INFO message at `[SYSTEM.CORE]` domain including the new equity value and the previous equity value (or `None` if this is the first successful update).
4. THE Capital_Allocator SHALL initialize with `account_equity = None` (unknown). Equity becomes available after the first successful `reqAccountSummary` → `accountSummary` callback round-trip, which is wired in a later feature (or via manual injection in `live.py` for initial deployment).
5. WHILE Account_Equity is `None`, THE Capital_Allocator SHALL treat all strategies as having zero available capital, causing `check()` to return `False` for any non-zero notional and `get_capital_summary()` to report `allocated=Decimal("0")` and `available=Decimal("0")`.

### Requirement 6: Activation Gate

**User Story:** As a live system operator, I want the system to verify that a strategy has a valid capital allocation before it transitions to the `active` state, so that strategies cannot begin trading without confirmed budget.

#### Acceptance Criteria

1. THE Capital_Allocator SHALL provide a `validate_activation(strategy_name: str) -> None` method that raises a `ConfigurationError` if the strategy cannot be activated.
2. WHEN `validate_activation()` is called, THE Capital_Allocator SHALL verify the following checks in order, stopping at the first failure: (a) the strategy name exists in the weight configuration, (b) Account_Equity is set (not `None`), and (c) `Available_Capital >= Decimal("0")` (the strategy is not already over-allocated from rehydrated positions).
3. IF any validation check fails, THEN THE Capital_Allocator SHALL raise a `ConfigurationError` whose message includes the strategy name and identifies which specific check failed: missing weight for check (a), unavailable equity for check (b), or the negative Available_Capital value for check (c). The strategy SHALL NOT transition to `active` state.
4. THE `validate_activation()` method SHALL be synchronous (pure arithmetic, no I/O, no async). It is called from the dispatcher's `_activate_single_strategy()` after Step 5 (duplicate name check) and before Step 7 (DB state disabled check), replacing the current Step 6 (simple weight-existence check) with a richer validation.

### Requirement 7: Per-Strategy Capital Visibility

**User Story:** As a live system operator, I want to view each strategy's capital allocation, current exposure, and available budget, so that I can monitor capital utilization across my portfolio.

#### Acceptance Criteria

1. THE Capital_Allocator SHALL provide a `get_capital_summary(strategy_name: str) -> Capital_Summary` method returning a frozen dataclass.
2. THE Capital_Summary SHALL contain: `strategy_name: str`, `weight: Decimal`, `allocated: Decimal` (equity × weight), `exposure: Decimal` (sum of `abs(quantity × avg_entry_price)` across all non-FLAT positions for that strategy in the Virtual_Ledger), `available: Decimal` (allocated − exposure, floored at `Decimal("0")`).
3. THE Capital_Allocator SHALL provide a `get_all_summaries() -> dict[str, Capital_Summary]` method returning one Capital_Summary entry per strategy present in `config.yaml → capital.strategy_weights`, keyed by strategy name.
4. THE Capital_Summary SHALL be a frozen dataclass (not Pydantic) to minimize overhead — it is a computed read-only view, not a validation boundary. All monetary fields (`allocated`, `exposure`, `available`) use `Decimal`. The `weight` field SHALL be converted from the `float` value in `CapitalConfig.strategy_weights` via `to_execution_decimal()` before assignment.
5. WHEN Account_Equity is `None` (no `accountSummary` callback received yet), THE Capital_Summary SHALL report `allocated=Decimal("0")`, `available=Decimal("0")`, and `exposure` computed from the Virtual_Ledger using the same formula as criterion 2.
6. IF `strategy_name` passed to `get_capital_summary()` is not present in `config.yaml → capital.strategy_weights`, THEN THE Capital_Allocator SHALL raise a `KeyError` with the unknown strategy name.
7. WHEN `get_all_summaries()` is called and `capital.strategy_weights` is empty, THE Capital_Allocator SHALL return an empty `dict`.

### Requirement 8: Kill Switch Respect

**User Story:** As a live system operator, I want the capital module to reject all orders when the kill switch is active, so that no new capital is deployed during an emergency.

#### Acceptance Criteria

1. WHILE the kill switch is active (`kill_switch_event.is_set()` returns `True`), THE Capital_Allocator `check()` method SHALL return `False` for every strategy name and notional value, regardless of available capital, and SHALL log each rejection at WARNING level with the `[ORDER.MGMT]` domain tag including the strategy name that was rejected.
2. THE Capital_Allocator SHALL require `kill_switch_event: asyncio.Event` as a mandatory constructor parameter (not optional, no default of `None`). IF the Capital_Allocator is constructed without a `kill_switch_event` argument, THEN construction SHALL fail with a `TypeError`. This ensures the kill switch defense-in-depth cannot be accidentally bypassed by omitting the dependency.
3. WHEN the kill switch activates after the Capital_Allocator has already been constructed, THE Capital_Allocator SHALL return `False` from the next `check()` invocation with no reconfiguration, restart, or method call required — the `kill_switch_event.is_set()` state SHALL be read on every `check()` invocation rather than cached at construction time.

Note: Gate 1 in the risk gate already checks the kill switch before Gate 7 is reached. This check is defense-in-depth — if a code path ever calls `check()` outside the risk gate pipeline, the capital module independently enforces the safety invariant.

### Requirement 9: Startup Recomputation

**User Story:** As a live system operator, I want capital allocations to be recomputed from positions and config on every process restart, so that the system recovers correctly without needing persisted capital state.

#### Acceptance Criteria

1. WHEN the Capital_Allocator is constructed, THE Capital_Allocator SHALL compute Current_Exposure for each strategy name present in `config.capital.strategy_weights` by reading that strategy's positions from `VirtualLedger.get_all_positions()` (which has been rehydrated from `live_state.sqlite` by `StatePersistence.rehydrate_positions()` during the boot sequence). IF a configured strategy has no positions in the VirtualLedger, THE Capital_Allocator SHALL treat its Current_Exposure as `Decimal("0")`. Positions present in the VirtualLedger for strategy names NOT in `config.capital.strategy_weights` SHALL NOT be included in the capital computation (they are handled by Requirement 6 `validate_activation()` and EC-2).
2. THE Capital_Allocator SHALL NOT require any dedicated SQLite table for capital state. Available capital is always derived from three inputs: `config.capital.strategy_weights`, `Account_Equity`, and `VirtualLedger` positions.
3. THE Capital_Allocator SHALL NOT persist any capital-specific state to disk. After a process restart, the Capital_Allocator reconstructed with rehydrated `VirtualLedger` positions and a subsequent `update_account_equity()` call SHALL produce identical `get_capital_summary()` results (per-strategy `allocated`, `exposure`, and `available` fields) as the Capital_Allocator instance that was running before the restart, given the same config, equity value, and position state.
4. IF a strategy has rehydrated positions whose Current_Exposure exceeds its allocation (`exposure > Account_Equity × Strategy_Weight`), THEN THE `validate_activation()` method SHALL raise a `ConfigurationError` with a message identifying the strategy name, its Current_Exposure value, and its allocated capital value, to prevent activation until the operator adjusts weights or the equity increases.
5. WHEN Account_Equity is `None` at construction time (before the first `reqAccountSummary` callback), THE Capital_Allocator SHALL still compute Current_Exposure from the VirtualLedger but SHALL treat all strategies as having zero allocated and zero available capital until `update_account_equity()` is called with a valid value.

---

## Non-Functional Requirements

### NFR-1: Latency
THE `check()` method SHALL add less than 1 microsecond of wall-clock latency to the signal-to-order path. The implementation is a single `Decimal` multiplication, one position-exposure summation, and one subtraction — no I/O, no locks, no cache lookups.

### NFR-2: Decimal Precision
ALL monetary values in the Capital_Allocator SHALL use `decimal.Decimal`. No `float` or `numpy.float64` SHALL appear in any capital, exposure, or available-capital computation. Weight values are converted from `float` to `Decimal` exactly once at construction time via `to_execution_decimal()` (`tech_constraints.md` §1 Type Casting Boundary).

### NFR-3: Test Coverage
THE Capital_Allocator module SHALL achieve 100% line coverage per `tech_constraints.md` §5 (critical path — live order path includes Gate 7). All tests SHALL run without TWS connection.

### NFR-4: Thread Safety
THE Capital_Allocator SHALL be accessed exclusively from the asyncio event loop thread. No `threading.Lock` is needed — the single-threaded `asyncio` model provides natural serialization per `tech_constraints.md` §2.

### NFR-5: Logging
ALL Capital_Allocator log messages SHALL use `logging.getLogger(__name__)` with appropriate `extra={"domain": ...}` tags per `product_requirements.md` §3. Capital check rejections at `[ORDER.MGMT]` WARNING. Activation validation at `[STRATEGY.EXEC]` INFO/ERROR. Weight configuration issues at `[STRATEGY.EXEC]` WARNING/INFO.

---

## Edge Cases & Failure Modes

### EC-1: Account Equity Not Yet Available
- Occurs between process start and first `reqAccountSummary` callback.
- Behavior: All `check()` calls return `False`. All `validate_activation()` calls raise `ConfigurationError`. Strategies remain in `promoted` state until equity is injected.
- Recovery: Automatic once `update_account_equity()` is called with a valid value.

### EC-2: Strategy Weight Removed Between Restarts
- Operator removes a strategy from `capital.strategy_weights` but the strategy has rehydrated positions in the virtual ledger.
- Behavior: `validate_activation()` raises `ConfigurationError` for the missing weight. Positions remain tracked in the virtual ledger (not deleted). Operator must either re-add the weight or manually close positions.
- The strategy's positions continue to be risk-monitored (kill switch, drawdown) even though the strategy cannot activate.

### EC-3: Negative Available Capital (Over-Allocated)
- Occurs when rehydrated positions exceed the allocation (e.g., equity dropped overnight, or weights were reduced in config).
- Behavior: `Available_Capital` is negative. `check()` returns `False` for any new order. `validate_activation()` raises `ConfigurationError`.
- Recovery: Operator must either increase the weight, increase equity, or manually reduce positions.

### EC-4: Zero Account Equity
- IBKR reports `NetLiquidation = 0.0` (possible during margin call or account transfer).
- Behavior: `update_account_equity()` rejects the value (not positive). Previous equity retained. If no previous equity exists, all strategies have zero allocation.
- Recovery: Next valid equity update resumes normal operation.

### EC-5: Fill Arrives Between Signal and Order Submission
- Strategy A generates a signal. Before the order is submitted, a fill for Strategy A arrives and changes its exposure.
- Behavior: Acceptable per the eventual consistency decision. The `check()` call uses the exposure at the moment it executes. In the asyncio single-thread model, fills are processed at `await` points between strategy dispatches, so the capital check for a given strategy always sees the latest state at the time of its synchronous execution.

### EC-6: Multiple Symbols per Strategy
- A strategy holds positions in both AAPL and MSFT.
- Behavior: Current_Exposure sums across all symbols for that strategy: `abs(qty_AAPL) × avg_price_AAPL + abs(qty_MSFT) × avg_price_MSFT`. This is per-strategy total notional exposure.

### EC-7: Kill Switch Active During Capital Check
- Kill switch activates while a signal is being processed.
- Behavior: Gate 1 catches the kill switch before Gate 7. But if `check()` is called directly (outside the risk gate), the kill switch defense-in-depth in `check()` returns `False`.

### EC-8: Concurrent Strategy Activation
- Multiple strategies activate during the dispatcher's `_activate_strategies()` loop.
- Behavior: Each `validate_activation()` call is sequential (single-threaded dispatcher loop). No race condition possible. Each activation sees the fully updated state from prior activations.

### EC-9: Orphaned Weight Key Logging
- After all strategies activate, some weight keys may have no matching active strategy.
- Behavior: `log_orphaned_weights(active_strategies: set[str])` logs WARNING for each orphaned key. Called once after the activation loop completes.

---

## Acceptance Criteria Summary (Property-Based Testing Candidates)

| ID | Criterion | PBT Candidate | Rationale |
|----|-----------|---------------|-----------|
| P1 | `allocated = equity × weight` for all Decimal inputs | Yes — property | Verify arithmetic identity with per-strategy isolation across wide range |
| P2 | `available = allocated - exposure` invariant holds | Yes — property | Metamorphic: `available + exposure >= allocated` for any position state (available floored at zero) |
| P3 | `check()` returns `True` iff `available >= notional` | Yes — property | For random (equity, weight, positions, notional), verify boolean correctness |
| P4 | No `float` in any `Decimal` computation path | Yes — property | Generate random inputs, assert all intermediate values are `Decimal` type |
| P5 | Kill switch active → `check()` always returns `False` | Yes — property | For any strategy/notional, if kill_switch is set, result is always False |
| P6 | `validate_activation()` raises iff weight missing or equity `None` or over-allocated | Yes — property | Generate activation scenarios with ordered check semantics |
| P7 | Invalid equity update preserves previous value | Yes — property | For any prior valid equity and invalid update, verify equity unchanged |
