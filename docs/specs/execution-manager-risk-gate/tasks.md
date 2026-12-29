# Implementation Plan: Execution Manager & Risk Gate (Feature 4.4)

## Overview

Leaf-first implementation of the Execution Manager and Risk Gate — the live execution engine sitting between strategy dispatcher (Feature 5.1, planned) and the TWS gateway (Feature 4.1, built). Layer 0 handles gateway pre-tasks: adding `_check_emergency_preconditions()`, `place_emergency_order()`, and `request_emergency_global_cancel()` to `src/gateway/gateway.py`, plus uncommenting the `import-linter` contract for `src.execution`. Layer 1 creates the leaf data structures in the new `src/execution/` package: `BracketPolicy` enum and `GateResult` frozen dataclass in `risk.py`, `VirtualPosition` and `OrderResult` frozen dataclasses in `execution.py`. Layer 2 implements the `VirtualLedger` class with FIFO cost basis, Decimal arithmetic, and per-strategy position tracking. Layer 3 implements the `RiskGate` with all 10 sequential gates, injectable protocols, and signal freshness/no-fly zone logic. Layer 4 builds the `ExecutionManager` — audit DB initialization, signal validation, bracket order construction, `submit_signal()` orchestration, `on_order_status()` fill processing, TIF/expiry monitor, `liquidate_all()`, and IBKR error handling. Layer 5 finalizes `__init__.py` exports, runs mocked-boundary integration tests for end-to-end flows, defers live connection tests, and performs the final verification gate. Property-based tests (Hypothesis) validate all 12 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Gateway pre-task and import-linter setup
  - [x] 1.1 Add emergency methods to `src/gateway/gateway.py`
    - Add `_check_emergency_preconditions(self, method_name: str) -> None` — identical to `_check_outbound_preconditions()` (line 1135) but omitting the `kill_switch_event.is_set()` check. Only checks `_connection_state == ConnectionState.CONNECTED` and raises `IBKRConnectionError` if not.
    - Add `async def place_emergency_order(self, order_id: int, contract: Any, order: Any) -> None` — identical to `place_order()` (line 1150) but calls `_check_emergency_preconditions()` instead of `_check_outbound_preconditions()`. Still acquires rate limiter token. Logs at CRITICAL instead of INFO.
    - Add `async def request_emergency_global_cancel(self) -> None` — identical to `request_global_cancel()` (line 1240) but calls `_check_emergency_preconditions()` instead of `_check_outbound_preconditions()`.
    - _Requirements: 10.3, 10.4, 10.9_
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Low

  - [x]* 1.2 Write unit tests for gateway emergency methods
    - Test `place_emergency_order()` succeeds when kill switch is set (unlike `place_order()` which raises)
    - Test `place_emergency_order()` raises `IBKRConnectionError` when disconnected
    - Test `request_emergency_global_cancel()` succeeds when kill switch is set
    - Test `request_emergency_global_cancel()` raises `IBKRConnectionError` when disconnected
    - Test that both emergency methods still acquire rate limiter token (mock `_acquire_rate_limit`)
    - _Requirements: 10.9_
    - **Files Modified**: `tests/unit/gateway/test_gateway_emergency.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_emergency.py -v`
    - **Estimated Complexity**: Medium

  - [x] 1.3 Uncomment `import-linter` contract for `src.execution` and create test directories
    - Uncomment the `[[tool.importlinter.contracts]]` block in `pyproject.toml` (lines 210–216): `name = "execution must not import backtest"`, `type = "forbidden"`, `source_modules = ["src.execution"]`, `forbidden_modules = ["src.backtest"]`
    - Add Ruff `per-file-ignores` entry: `"tests/unit/execution/**/*.py" = ["S101", "ARG", "PLR2004"]` (test files)
    - Create `tests/unit/execution/__init__.py`
    - Create `tests/integration/execution/__init__.py`
    - _Requirements: 13.4, NFR-1_
    - **Files Modified**: `pyproject.toml`, `tests/unit/execution/__init__.py`, `tests/integration/execution/__init__.py`
    - **Dependencies**: None (leaf configuration)
    - **Testing Criteria**: `ruff check --config pyproject.toml 2>&1`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/gateway/gateway.py` (zero violations), `pytest tests/unit/gateway/ -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 3. Layer 1 — Leaf data structures (no internal dependencies)
  - [x] 3.1 Create `src/execution/` package scaffold with `BracketPolicy` and `GateResult` in `risk.py`
    - Create `src/execution/__init__.py` with placeholder `__all__` (finalized in Layer 5)
    - Create `src/execution/risk.py` with module docstring, imports
    - Implement `BracketPolicy(enum.StrEnum)` with exactly two members: `MANDATORY = "mandatory"`, `EXEMPT = "exempt"`
    - Implement `GateResult` as `@dataclass(frozen=True)` with fields: `outcome: str` (one of `"accepted"`, `"rejected"`, `"truncated"`), `gate_number: int` (1–10), `rejection_reason: str | None = None`, `final_quantity: Decimal = Decimal("0")`
    - Define `RTHChecker` and `CapitalReservationChecker` as `Protocol` classes (duck-typed, not ABCs) per design
    - Add module-level `logger = logging.getLogger(__name__)` and `_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}`
    - _Requirements: 2.1, 13.1, 13.3_
    - **Files Modified**: `src/execution/__init__.py`, `src/execution/risk.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/execution/risk.py src/execution/__init__.py`
    - **Estimated Complexity**: Low

  - [x] 3.2 Create `VirtualPosition` and `OrderResult` dataclasses in `execution.py`
    - Create `src/execution/execution.py` with module docstring, imports
    - Implement `VirtualPosition` as `@dataclass(frozen=True)` with fields: `strategy_name: str`, `symbol: str`, `side: str` (`"LONG"` / `"SHORT"` / `"FLAT"`), `quantity: Decimal`, `avg_entry_price: Decimal`, `entry_time: datetime`, `last_update_time: datetime`, `perm_id: int | None`, `unrealized_pnl: Decimal`, `realized_pnl: Decimal`
    - Implement `OrderResult` as `@dataclass(frozen=True)` with fields: `status: str` (one of `"submitted"`, `"rejected"`, `"validation_error"`, `"no_action"`, `"no_delta"`, `"aborted_kill_switch"`, `"submit_failed"`, `"audit_write_failed"`), `order_id: int | None = None`, `perm_id: int | None = None`, `rejection_reason: str | None = None`, `gate_result: GateResult | None = None`
    - Add module-level `logger = logging.getLogger(__name__)` and `_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}`
    - _Requirements: 1.1, 7.1, 13.2_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 3.1 must be complete (imports `GateResult`)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x]* 3.3 Write unit tests for data model construction and immutability
    - Test `BracketPolicy.MANDATORY.value == "mandatory"` and `BracketPolicy.EXEMPT.value == "exempt"`
    - Test `GateResult` construction with all fields, verify frozen (raise on attribute assignment)
    - Test `GateResult` default values: `rejection_reason=None`, `final_quantity=Decimal("0")`
    - Test `VirtualPosition` construction with Decimal fields, verify frozen
    - Test `OrderResult` construction with all status variants, verify frozen
    - Test `OrderResult` default values: `order_id=None`, `perm_id=None`, `rejection_reason=None`, `gate_result=None`
    - _Requirements: 13.2, 13.3_
    - **Files Modified**: `tests/unit/execution/test_models.py`
    - **Dependencies**: Tasks 3.1, 3.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_models.py -v`
    - **Estimated Complexity**: Low

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/execution/` (zero violations), `lint-imports` (execution→backtest forbidden contract passes), `pytest tests/unit/execution/ -x --tb=short`.

- [x] 5. Layer 2 — VirtualLedger implementation
  - [x] 5.1 Implement `VirtualLedger` class in `execution.py`
    - Implement `VirtualLedger.__init__(self) -> None` — initialize `_positions: dict[str, dict[str, VirtualPosition]]` as empty dict
    - Implement `get_position(self, strategy_name: str, symbol: str) -> VirtualPosition` — return position if exists, else return FLAT default with `quantity=Decimal("0")`, `avg_entry_price=Decimal("0")`, `side="FLAT"`
    - Implement `get_all_positions(self) -> dict[str, dict[str, VirtualPosition]]` — return shallow copy of `_positions` dict
    - Implement `on_fill(self, *, strategy_name, symbol, fill_qty: Decimal, fill_price: Decimal, perm_id: int, timestamp: datetime) -> VirtualPosition`:
      - Auto-create FLAT entry if strategy+symbol not in ledger (EC-1), log WARNING
      - Compute new position: add `fill_qty` (signed: positive=buy, negative=sell) to current `quantity`
      - **FIFO cost basis**: when fill reduces/closes position, realize PnL against earliest entry price. When fill reverses direction, realize full existing position, then open new at fill price with remainder
      - All arithmetic uses `decimal.Decimal` via `to_execution_decimal()` at boundaries
      - When resulting `quantity == 0`, set `side="FLAT"`, retain record with accumulated `realized_pnl` (Req 7 AC-9)
      - Return updated `VirtualPosition` snapshot
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.9, 7.10, 12.5, EC-1_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: High

  - [x]* 5.2 Write unit tests for `VirtualLedger`
    - Test `get_position()` for unknown strategy+symbol returns FLAT default
    - Test `on_fill()` creates new LONG position from FLAT
    - Test `on_fill()` creates new SHORT position from FLAT (negative fill_qty)
    - Test partial fill: LONG 100, sell 50 → LONG 50 with correct avg_entry
    - Test full close: LONG 100, sell 100 → FLAT with `quantity=0`, realized PnL computed
    - Test direction reversal: LONG 100 at $50, sell 150 at $55 → SHORT 50 at $55, realized PnL = 100 × ($55 − $50)
    - Test FIFO cost basis: two buys at different prices, partial sell realizes against first buy's price
    - Test `get_all_positions()` returns shallow copy (mutating return value doesn't affect internal state)
    - Test independent per-strategy tracking: Strategy A LONG 100, Strategy B SHORT 50 in same symbol
    - Test all arithmetic uses Decimal (no float comparisons in assertions, use `Decimal` directly)
    - Test record retained after full close (FLAT, quantity=0, realized_pnl accumulated)
    - _Requirements: 7.1, 7.2, 7.3, 7.5, 7.6, 7.9, 12.5_
    - **Files Modified**: `tests/unit/execution/test_virtual_ledger.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_virtual_ledger.py -v`
    - **Estimated Complexity**: Medium

  - [x]* 5.3 Write property test for virtual ledger fill-only mutation (Property 4)
    - **Property 4: Virtual Ledger Fill-Only Mutation** — for any state change in the virtual ledger's position records, the trigger SHALL be a confirmed fill from a broker callback with `filled > 0`. No other event type (submission, acknowledgment, cancellation, rejection) SHALL mutate virtual positions.
    - Generate random sequences of fill events and non-fill events (status="Submitted", "Cancelled", "Rejected"), assert only fill events mutate position state
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 4: Virtual Ledger Fill-Only Mutation`
    - **Validates: Requirements 7.2**
    - _Requirements: 7.2_
    - **Files Modified**: `tests/unit/execution/test_virtual_ledger_properties.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_virtual_ledger_properties.py -v -k "property_4"`
    - **Estimated Complexity**: Medium

  - [x]* 5.4 Write property test for idempotent fill processing (Property 7)
    - **Property 7: Idempotent Fill Processing** — for any fill callback, processing the same callback (identical `perm_id`, `filled`, `remaining`, `avg_fill_price`) twice SHALL produce identical virtual ledger state. No double-counting of fills SHALL occur.
    - Generate random fill events, apply each twice to ledger, assert position state after second application is identical to state after first
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 7: Idempotent Fill Processing`
    - **Validates: Requirements 7.2**
    - _Requirements: 7.2, EC-5_
    - **Files Modified**: `tests/unit/execution/test_virtual_ledger_properties.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_virtual_ledger_properties.py -v -k "property_7"`
    - **Estimated Complexity**: Medium

  - [x]* 5.5 Write property test for FIFO cost basis consistency (Property 11)
    - **Property 11: FIFO Cost Basis Consistency** — for any sequence of fills on the same strategy+symbol, realized PnL SHALL be computed using FIFO cost basis — closing fills realize against the earliest unrealized entry. The sum of realized PnL + unrealized PnL SHALL equal the true economic PnL computed from fill prices and quantities.
    - Generate random entry/exit fill sequences, verify `realized_pnl + unrealized_pnl == total_economic_pnl` at every step
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 11: FIFO Cost Basis Consistency`
    - **Validates: Requirements 7.3**
    - _Requirements: 7.3, 12.5_
    - **Files Modified**: `tests/unit/execution/test_virtual_ledger_properties.py`
    - **Dependencies**: Task 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_virtual_ledger_properties.py -v -k "property_11"`
    - **Estimated Complexity**: High

- [x] 6. Verify Layer 2
  - Ensure all checks pass: `ruff check src/execution/execution.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 7. Layer 3 — RiskGate implementation
  - [x] 7.1 Implement `RiskGate` class with 10 sequential gates in `risk.py`
    - Implement `RiskGate.__init__(self, config, kill_switch_event, rate_limiter=None, rate_limiter_queue_depth_threshold=25, rth_checker=None, capital_checker=None)` — the threshold is passed as a constructor parameter (default 25, matching the limiter's own default) rather than reading the limiter's private `_queue_depth_threshold` attribute. Store config values, build `_FRESHNESS_WINDOWS` lookup dict, compute no-fly zone UTC boundaries per-call using `zoneinfo.ZoneInfo("US/Eastern")` (handles DST automatically, <1μs overhead per call)
    - Implement `evaluate(self, *, strategy_name, symbol, action, quantity, limit_price, last_price, bar_close_time, timeframe, bracket_policy, stop_loss_price, take_profit_price, is_exit_order, virtual_ledger, now_utc=None) -> GateResult` with strict sequential gate evaluation:
      - **Gate 1**: Kill switch check (`kill_switch_event.is_set()`) → reject `"kill_switch_active"`
      - **Gate 2**: RTH check via injectable `RTHChecker` protocol. IF `allow_outside_rth=True`, skip this gate (pass). Otherwise, if RTH checker returns False → reject `"outside_rth"`. If no checker injected and `allow_outside_rth=False`, pass (default — Feature 4.3/5.1 will inject the real checker).
      - **Gate 3**: No-fly zone (15:55–16:00 ET for 1-min through 4-hour entries). Daily exempt. Exit orders exempt. UTC conversion via `zoneinfo`. → reject `"no_fly_zone"`
      - **Gate 4**: Signal freshness (`now_utc - bar_close_time > _FRESHNESS_WINDOWS[timeframe]`) → reject `"signal_stale"`. Daily=always fresh.
      - **Gate 5**: Static size cap — check per-strategy notional (`risk.per_strategy_max_notional_usd`), per-strategy contracts (`risk.per_strategy_max_contracts`), global cap (`risk.max_position_size_usd`). Truncate to most restrictive ceiling. If truncated to zero → reject `"truncated_to_zero"`. All arithmetic in `Decimal`.
      - **Gate 6**: Portfolio concentration — O(N) scan via `virtual_ledger.get_all_positions()`. If symbol notional exceeds `risk.concentration_limit_pct` of total notional → reject `"concentration_limit"`. All arithmetic in `Decimal`.
      - **Gate 7**: Capital reservation via injectable `CapitalReservationChecker` protocol → reject `"insufficient_capital"`. Stub always passes.
      - **Gate 8**: Price cap — entry limit orders within 0.5% of `last_price`. Stop/TP/market exempt. → reject `"price_cap_exceeded"`. Decimal comparison.
      - **Gate 9**: Bracket check — if `bracket_policy == MANDATORY` and missing SL/TP → reject `"missing_brackets"`. If `EXEMPT`, skip.
      - **Gate 10**: Rate limiter advisory check — `rate_limiter.pending_count >= self._rate_limiter_queue_depth_threshold`. Log WARNING if backpressure detected, but always pass (advisory only). The threshold is stored at init from the `rate_limiter_queue_depth_threshold` constructor parameter — never read from the limiter's private attributes.
    - First gate to reject terminates the sequence immediately. Log every rejection at WARNING with `[ORDER.MGMT]`.
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 2.8, 2.9, 2.10, 2.11, 2.12, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 12.4_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Tasks 3.1, 5.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: High

  - [x]* 7.2 Write unit tests for each individual risk gate
    - Test Gate 1: kill switch set → reject, kill switch clear → pass
    - Test Gate 2: RTH checker returns False + `allow_outside_rth=False` → reject. RTH checker returns True → pass. `allow_outside_rth=True` → skip gate (pass regardless of checker). No checker + `allow_outside_rth=False` → pass (default stub).
    - Test Gate 3: time in no-fly zone (15:56 ET) with 5-min timeframe → reject. Daily timeframe → pass (exempt). Exit order → pass. Time outside no-fly zone → pass.
    - Test Gate 4: fresh signal → pass. Stale signal (5-min, 31s after close) → reject. Daily timeframe → always pass.
    - Test Gate 5: quantity within caps → pass (accepted). Quantity exceeds per-strategy cap → truncated. Truncated to zero → reject. Global cap more restrictive than per-strategy → uses global cap.
    - Test Gate 6: concentration within limit → pass. Exceeds 30% → reject. All arithmetic in Decimal.
    - Test Gate 7: stub checker always passes. Custom checker returning False → reject.
    - Test Gate 8: entry limit within 0.5% → pass. Entry limit exceeding 0.5% → reject. Market order → pass (exempt). Stop/TP → pass (exempt).
    - Test Gate 9: MANDATORY with SL+TP → pass. MANDATORY missing SL → reject. EXEMPT → skip (pass).
    - Test Gate 10: rate limiter with capacity → pass. Rate limiter with high backpressure → log WARNING, still pass.
    - _Requirements: 2.1 through 2.12_
    - **Files Modified**: `tests/unit/execution/test_risk_gate.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_risk_gate.py -v`
    - **Estimated Complexity**: High

  - [x]* 7.3 Write property test for gate ordering invariant (Property 1)
    - **Property 1: Gate Ordering Invariant** — for any signal submitted to the risk gate, gates SHALL be evaluated in strict order 1 through 10. If gate N rejects, no gate with number > N SHALL have been evaluated.
    - Use Hypothesis to generate random signal parameters. Inject instrumented checkers for Gate 2 (RTH) and Gate 7 (capital) that record whether they were called. Assert if gate N rejects, no higher-numbered gate's side effects are observed.
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 1: Gate Ordering Invariant`
    - **Validates: Requirements 2.1**
    - _Requirements: 2.1_
    - **Files Modified**: `tests/unit/execution/test_risk_gate_properties.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_risk_gate_properties.py -v -k "property_1"`
    - **Estimated Complexity**: High

  - [x]* 7.4 Write property test for signal freshness permanence (Property 9)
    - **Property 9: Signal Freshness Permanence** — for any signal that exceeds its timeframe-proportional freshness window, the signal SHALL be permanently discarded. No mechanism SHALL queue, retry, or re-evaluate a stale signal.
    - Generate random timeframes and bar_close_times that are stale (exceeding the window). Assert Gate 4 always rejects with `"signal_stale"` and `GateResult.outcome == "rejected"`.
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 9: Signal Freshness Permanence`
    - **Validates: Requirements 6.1, 6.2**
    - _Requirements: 6.1, 6.2_
    - **Files Modified**: `tests/unit/execution/test_risk_gate_properties.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_risk_gate_properties.py -v -k "property_9"`
    - **Estimated Complexity**: Medium

  - [x]* 7.5 Write property test for truncation is Gate 5 exclusive (Property 12)
    - **Property 12: Truncation is Gate 5 Exclusive** — for any signal passing through the 10-gate risk pipeline, only Gate 5 (Static Size Cap) SHALL modify the order quantity. All other gates SHALL either accept (pass-through) or reject (stop pipeline) — never truncate.
    - Generate random valid signals that pass all gates. Assert that if `GateResult.outcome == "truncated"`, then `GateResult.gate_number == 5`. Assert no other gate number is ever associated with `"truncated"` outcome.
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 12: Truncation is Gate 5 Exclusive`
    - **Validates: Requirements 2.6**
    - _Requirements: 2.6_
    - **Files Modified**: `tests/unit/execution/test_risk_gate_properties.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_risk_gate_properties.py -v -k "property_12"`
    - **Estimated Complexity**: Medium

- [x] 8. Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/risk.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 9. Layer 4 — ExecutionManager implementation
  - [x] 9.1 Implement audit DB initialization and burned order marking
    - Implement `ExecutionManager.__init__(self, context: LiveContext, gateway, kill_switch_event: asyncio.Event, risk_gate: RiskGate, notifier=None)` — extract `config`, `order_id_dispenser`, `rate_limiter`, `audit_db_path` from `context`. Store `gateway`, `kill_switch_event`, `risk_gate`, `notifier`. Initialize `VirtualLedger`. Set `_liquidation_in_progress = False`. Initialize `_last_seen_fills: dict[int, tuple]` for idempotent fill detection (EC-5). Initialize `_expiry_tasks: dict[int, asyncio.Task]` for time-bound orders.
    - Implement `initialize_audit_db(self) -> None` — create `order_audit` table using exact DDL from `execution_live.md` §11. Set WAL journal mode and `synchronous=NORMAL` (SR-06). Use `sqlite3.connect()` per write. Parameterized queries only.
    - Implement `mark_burned_orders(self) -> None` — query `order_audit` for rows with `status='PENDING_SUBMIT'` and `perm_id IS NULL`, update to `status='BURNED'`, log WARNING per row.
    - _Requirements: 4.1, 4.4, 4.7, 4.8, 11.1, 11.2, 11.4, NFR-5_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Tasks 3.2, 5.1, 7.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.2 Write unit tests for audit DB initialization and burned orders
    - Test `initialize_audit_db()` creates the `order_audit` table with correct columns
    - Test WAL journal mode and `synchronous=NORMAL` are set
    - Test `mark_burned_orders()` transitions `PENDING_SUBMIT` (with `perm_id IS NULL`) to `BURNED`
    - Test `mark_burned_orders()` leaves rows with `perm_id IS NOT NULL` unchanged
    - Test `mark_burned_orders()` leaves rows with other statuses unchanged
    - Use `tmp_path` for SQLite database in tests
    - _Requirements: 4.1, 4.4, 4.7, 4.8_
    - **Files Modified**: `tests/unit/execution/test_audit_db.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_audit_db.py -v`
    - **Estimated Complexity**: Medium

  - [x] 9.3 Implement signal validation in `submit_signal()`
    - Implement `async def submit_signal(self, strategy_name, signal, contract, last_price, bar_close_time, timeframe, bracket_policy=BracketPolicy.MANDATORY) -> OrderResult`:
    - **Step 1 — Strategy name validation**: Validate against `NAME_PATTERN` from `src/strategy/base.py`. Invalid → return `OrderResult(status="validation_error")`, log ERROR.
    - **Step 2 — Signal validation**: If `signal` is dict, construct `SignalOutput` via `model_validate()`. If already `SignalOutput`, accept as-is. `ValidationError` → return `OrderResult(status="validation_error")`, log ERROR with first error detail.
    - **Step 3 — Contract validation**: Check `contract` is a valid `ContractModel` instance. Invalid → return `OrderResult(status="validation_error")`, log ERROR.
    - **Step 4 — last_price validation**: Check finite, positive float. NaN/Inf/negative/zero → return `OrderResult(status="validation_error")`, log ERROR.
    - **Step 5 — bar_close_time validation**: Check timezone-aware UTC datetime. Naive or non-UTC → return `OrderResult(status="validation_error")`, log ERROR.
    - **Step 6 — timeframe validation**: Check membership in `{"1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day"}`. Invalid → return `OrderResult(status="validation_error")`, log ERROR.
    - Accept `allow_outside_rth: bool = False` parameter. Pass through to `risk_gate.evaluate()` for Gate 2 RTH check. Default False until Feature 5.1 wires per-strategy values.
    - **Step 7 — Flat signal shortcut**: If `signal.signal == 0`, log DEBUG, return `OrderResult(status="no_action")`.
    - **Step 8 — Delta computation**: `signed_target = signal.signal * signal.target_position_size`. Retrieve current virtual position. Delta = `signed_target - current_quantity`. If delta == 0 → return `OrderResult(status="no_delta")`, log DEBUG.
    - All validation errors return immediately with no side effects on ledger, audit, or gateway.
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9, 1.10, 1.11, 1.12, 12.2, 12.6_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: High

  - [x]* 9.4 Write unit tests for signal validation
    - Test valid `SignalOutput` passes validation
    - Test raw dict is validated via `model_validate()`
    - Test invalid dict (bad signal value, missing metadata) → `"validation_error"`
    - Test invalid `strategy_name` (uppercase, special chars, empty, >64 chars) → `"validation_error"`
    - Test invalid `contract` (None, string, wrong type) → `"validation_error"`
    - Test invalid `last_price` (NaN, Inf, -1.0, 0.0) → `"validation_error"`
    - Test naive `bar_close_time` → `"validation_error"`
    - Test non-UTC `bar_close_time` → `"validation_error"`
    - Test invalid `timeframe` ("2 mins", "invalid") → `"validation_error"`
    - Test `signal == 0` → `"no_action"` (no risk gate called, no audit write)
    - Test delta == 0 (target matches current position) → `"no_delta"`
    - Test `allow_outside_rth=True` is passed through to risk gate evaluate (verify mock risk_gate receives the parameter)
    - Test no side effects on validation error (virtual ledger unchanged, no audit rows, no gateway calls)
    - _Requirements: 1.2 through 1.12, EC-12_
    - **Files Modified**: `tests/unit/execution/test_signal_validation.py`
    - **Dependencies**: Task 9.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_signal_validation.py -v`
    - **Estimated Complexity**: Medium

  - [x] 9.5 Implement bracket order construction and single-order submission
    - Implement private `_construct_bracket_order()`:
      - Allocate 3 consecutive order IDs via `OrderIdDispenser.allocate(count=3)` — parent, TP, SL
      - Convert `stop_loss_price` and `take_profit_price` from `signal.metadata` to `Decimal` via `to_execution_decimal()`. Catch `PrecisionError` → abort (EC-12).
      - Validate bracket prices: BUY → `stop_loss_price < last_price < take_profit_price`. SELL → inverse. Invalid → reject `"invalid_bracket_prices"`.
      - Build parent ibapi `Order`: `action`, `totalQuantity`, `orderType="LMT"`, `lmtPrice`, `tif` per lifecycle policy, `transmit=False`
      - Build TP child: `orderType="LMT"`, `lmtPrice=take_profit_price`, `parentId=parent_id`, `tif="GTC"`, `transmit=False`
      - Build SL child: `orderType="STP"`, `auxPrice=stop_loss_price`, `parentId=parent_id`, `tif="GTC"`, `transmit=True`
    - Implement private `_construct_single_order()` for `EXEMPT` policy:
      - Allocate 1 order ID via `OrderIdDispenser.allocate(count=1)`
      - Build single ibapi `Order` with `transmit=True`
    - All prices use `Decimal` via `to_execution_decimal()` (Req 3 AC-10)
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.9, 3.10, 12.2_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 9.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: High

  - [x]* 9.6 Write unit tests for bracket order construction
    - Test MANDATORY: 3 consecutive IDs allocated, parent.transmit=False, TP.transmit=False, SL.transmit=True
    - Test MANDATORY: TP child `orderType="LMT"`, SL child `orderType="STP"`
    - Test MANDATORY: both children `tif="GTC"` regardless of parent TIF
    - Test MANDATORY: both children `parentId == parent_order_id`
    - Test MANDATORY: BUY with `stop_loss_price >= last_price` → reject `"invalid_bracket_prices"`
    - Test MANDATORY: BUY with `take_profit_price <= last_price` → reject `"invalid_bracket_prices"`
    - Test MANDATORY: SELL inverse validation
    - Test EXEMPT: 1 ID allocated, single order, `transmit=True`
    - Test `PrecisionError` from bracket prices (subnormal float) → `"validation_error"` (EC-12)
    - Test all prices are `Decimal` (not float) in the constructed Order objects
    - _Requirements: 3.1 through 3.10_
    - **Files Modified**: `tests/unit/execution/test_bracket_construction.py`
    - **Dependencies**: Task 9.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_bracket_construction.py -v`
    - **Estimated Complexity**: Medium

  - [x] 9.7 Implement `submit_signal()` orchestration — risk gate → audit → gateway → result
    - After delta computation and validation (Task 9.3), continue `submit_signal()`:
    - **Step 9 — Risk gate evaluation**: Call `risk_gate.evaluate()` with all parameters. If rejected → write risk-gate rejection to audit (if audit DB available), log WARNING, return `OrderResult(status="rejected", gate_result=...)`.
    - **Step 10 — Check kill switch + liquidation_in_progress** (EC-7, EC-13): If either flag set, return `OrderResult(status="aborted_kill_switch")`.
    - **Step 11 — Construct order(s)**: Call `_construct_bracket_order()` or `_construct_single_order()` based on `bracket_policy`.
    - **Step 12 — Write-ahead audit**: INSERT all order rows (`PENDING_SUBMIT`) and COMMIT synchronously to disk. If `sqlite3.Error` → log CRITICAL, notify, return `OrderResult(status="audit_write_failed")`, do NOT call gateway (EC-2).
    - **Step 13 — Re-check kill switch** (EC-7): If set between audit write and gateway call, update audit row to `ABORTED_KILL_SWITCH`, return.
    - **Step 14 — Submit to gateway**: Call `gateway.place_order()` for each order in sequence (parent, TP, SL for brackets). If `IBKRConnectionError` → update audit to `SUBMIT_FAILED`, return `OrderResult(status="submit_failed")` (EC-3).
    - **Step 15 — Update audit**: Set `status='SUBMITTED'`, set `submitted_at`.
    - **Step 16 — Return result**: Return `OrderResult(status="submitted", order_id=parent_id)`.
    - Write every status transition to both SQLite AND JSON log (dual-channel, Req 4 AC-6).
    - _Requirements: 1.1, 2.1, 3.8, 4.2, 4.3, 4.5, 4.6, 9.1, EC-2, EC-3, EC-7, EC-13_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Tasks 9.3, 9.5 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: High

  - [x]* 9.8 Write unit tests for `submit_signal()` orchestration flow
    - Test happy path: valid signal → gate accepts → audit written → gateway called → `"submitted"` returned
    - Test risk gate rejection → audit row created with `"REJECTED"`, gateway NOT called
    - Test audit write failure (mock `sqlite3.Error`) → gateway NOT called, `"audit_write_failed"` returned (EC-2)
    - Test gateway `IBKRConnectionError` → audit updated to `"SUBMIT_FAILED"` (EC-3)
    - Test kill switch set between audit and gateway → audit updated to `"ABORTED_KILL_SWITCH"` (EC-7)
    - Test `_liquidation_in_progress` flag → `"aborted_kill_switch"` (EC-13)
    - Test dual-channel: every status transition logged to both SQLite and JSON log
    - Test bracket: all 3 audit rows written before first `place_order()` call
    - Use mock gateway recording calls for assertion
    - _Requirements: 4.2, 4.3, 4.6, 9.1, EC-2, EC-3, EC-7, EC-13_
    - **Files Modified**: `tests/unit/execution/test_submit_signal.py`
    - **Dependencies**: Task 9.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_submit_signal.py -v`
    - **Estimated Complexity**: High

  - [x] 9.9 Implement `on_order_status()` fill processing and strategy callback
    - Implement `async def on_order_status(self, event: dict[str, object]) -> None`:
    - **Step 1 — Idempotent fill detection** (EC-5): Track `(perm_id, filled, remaining)` tuple in `_last_seen_fills`. If duplicate → skip.
    - **Step 2 — Update audit row**: Find `order_audit` row by `order_id`, update `status`, `perm_id` (first callback captures this), `filled_qty`, `remaining_qty`, `avg_fill_price`, `last_fill_price`, `last_updated_at`. Dual-channel: SQLite + JSON log.
    - **Step 3 — Fill processing**: If `filled > 0` (new fill quantity since last callback), compute `fill_delta = current_filled - previously_tracked_filled`. Call `virtual_ledger.on_fill()` with the delta.
    - **Step 4 — Strategy on_fill callback**: Look up strategy by name from `_strategy_registry` (or event metadata). Call `strategy.on_fill(fill_event_dict)` wrapped in try/except — exception → log WARNING, continue (Req 7 AC-8).
    - **Step 5 — Expiry monitor cleanup**: If `remaining == 0` (full fill), cancel expiry monitor task if active (Req 5 AC-5).
    - Handle partial fills proportionally (Req 8 AC-4).
    - _Requirements: 7.2, 7.8, 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, 4.5, 5.5, EC-4, EC-5_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 9.7 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: High

  - [x]* 9.10 Write unit tests for `on_order_status()` fill processing
    - Test first callback captures `perm_id` in audit row
    - Test partial fill: `filled=50, remaining=50` → ledger updated with 50 qty, audit row updated
    - Test full fill: `filled=100, remaining=0` → ledger updated, strategy `on_fill()` called
    - Test duplicate callback (same perm_id, filled, remaining) → skipped (idempotent, EC-5)
    - Test `strategy.on_fill()` raising exception → WARNING logged, processing continues (Req 7 AC-8)
    - Test unknown perm_id (EC-4) → WARNING logged, event stored for reconciliation
    - Test expiry monitor cancelled on full fill (Req 5 AC-5)
    - Test status transitions: Submitted → Acknowledged → PartialFill → Filled
    - Test cancelled status: audit row updated to `"CANCELLED"`
    - Test rejected status: audit row updated to `"REJECTED"`, no ledger mutation
    - _Requirements: 7.2, 7.8, 8.1 through 8.8, EC-4, EC-5_
    - **Files Modified**: `tests/unit/execution/test_order_status.py`
    - **Dependencies**: Task 9.9 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_order_status.py -v`
    - **Estimated Complexity**: High

  - [x] 9.11 Implement TIF policy assignment and expiry monitor
    - Implement private `_assign_tif(self, order)` — read `config.execution.lifecycle_policy`:
      - `"market_close"` → `order.tif = "DAY"`, no expiry monitor
      - `"indefinite"` → `order.tif = "GTC"`, no expiry monitor
      - `"time_bound"` → `order.tif = "DAY"`, register expiry monitor
    - Implement private `_start_expiry_monitor(self, order_id, timeout_seconds)`:
      - Create `asyncio.Task` that sleeps for `timeout_seconds`, then calls `gateway.cancel_order(order_id)` and updates audit row to `"CANCELLED_EXPIRED"`
      - Store task in `_expiry_tasks[order_id]` for cleanup
    - Cancel expiry monitor on full fill (`remaining == 0`) or exchange-side cancellation
    - Do NOT extend/reset timer on partial fills (Req 5 AC-7)
    - Handle exchange-side DAY cancellation before engine timeout (Req 5 AC-8)
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 9.7 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.12 Write unit tests for TIF policy and expiry monitor
    - Test `"market_close"` → parent order `tif="DAY"`, no expiry task created
    - Test `"indefinite"` → parent order `tif="GTC"`, no expiry task created
    - Test `"time_bound"` → parent order `tif="DAY"`, expiry task created with `time_bound_default_seconds`
    - Test expiry monitor fires → `gateway.cancel_order()` called, audit updated
    - Test expiry monitor cancelled on full fill
    - Test partial fill does NOT reset/extend expiry timer
    - Test exchange cancellation before engine timeout → expiry task cancelled, no double-cancel
    - _Requirements: 5.1 through 5.8_
    - **Files Modified**: `tests/unit/execution/test_tif_expiry.py`
    - **Dependencies**: Task 9.11 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_tif_expiry.py -v`
    - **Estimated Complexity**: Medium

  - [x] 9.13 Implement `liquidate_all()` emergency method
    - Implement `async def liquidate_all(self) -> None`:
      - Set `_liquidation_in_progress = True`
      - Wrap entire sequence in `asyncio.wait_for(timeout=5.0)` (Req 10 AC-7)
      - **Step 1**: Call `gateway.request_emergency_global_cancel()`. If exception → log CRITICAL, abort sequence, do NOT submit liquidation orders (Req 10 AC-2).
      - **Step 2**: Read all positions from `virtual_ledger.get_all_positions()`. For each position with non-zero quantity:
        - Determine action: LONG → SELL, SHORT → BUY
        - Order type: `"MKT PRT"` (Market-with-Protection) as primary. Fallback: aggressive limit at 1% from last known price (Req 10 AC-3).
        - Write-ahead audit row (`PENDING_SUBMIT`) before each `gateway.place_emergency_order()` call
        - Log every emergency order at CRITICAL with full context (Req 10 AC-5)
      - **Step 3**: On timeout → log CRITICAL listing submitted vs remaining positions (Req 10 AC-7)
      - **Step 4**: Log CRITICAL summary of total positions processed (Req 10 AC-8)
    - _Requirements: 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8, 10.9_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Tasks 9.7, 1.1 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: High

  - [x]* 9.14 Write unit tests for `liquidate_all()`
    - Test empty ledger → global cancel called, no liquidation orders submitted
    - Test single LONG position → global cancel + one SELL emergency order submitted via `place_emergency_order()`
    - Test multiple positions across strategies → all liquidated
    - Test global cancel failure → CRITICAL logged, no liquidation orders submitted
    - Test 5-second timeout exceeded → CRITICAL with submitted/remaining summary
    - Test write-ahead audit row written before each emergency order
    - Test `_liquidation_in_progress` flag blocks concurrent `submit_signal()` calls
    - Test `"MKT PRT"` order type used for emergency orders
    - Test no raw uncollared `MKT` orders submitted
    - _Requirements: 10.1 through 10.9_
    - **Files Modified**: `tests/unit/execution/test_liquidate.py`
    - **Dependencies**: Task 9.13 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_liquidate.py -v`
    - **Estimated Complexity**: Medium

  - [x] 9.15 Implement IBKR error handling in `on_order_status()`
    - Extend `on_order_status()` to handle IBKR rejection codes from `IBKR_ERROR_POLICIES`:
      - Code 110 (price exceeds cap) → log WARNING, update audit with error_code
      - Code 201 (order rejected) → mark `REJECTED`, call `strategy.on_fill()` with rejection info, notify
      - Code 202 (cancelled by broker) → update `CANCELLED`, alert if unexpected
      - Code 203 (security unavailable) → mark `REJECTED`, flag symbol untradeable, notify
      - Code 399 (order message error) → mark `REJECTED`, log. No auto-retry.
      - Code 404 (shares not available) → mark `REJECTED`, skip
      - Code 434 (size exceeds max) → log WARNING with config cap vs broker cap comparison
      - Code 10147 (OrderId in use) → CRITICAL, halt all submissions, escalate as dispenser failure
    - All rejections written to both `order_audit` table and JSON log (dual-channel)
    - NEVER auto-retry rejected orders (Req 9 AC-7)
    - _Requirements: 9.2, 9.3, 9.4, 9.5, 9.6, 9.7_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 9.9 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.16 Write unit tests for IBKR error handling
    - Test code 110 → WARNING logged, audit updated with error_code, order NOT rejected
    - Test code 201 → audit `REJECTED`, strategy notified, notifier called
    - Test code 202 → audit `CANCELLED`, alert if not in pending-cancel state
    - Test code 203 → audit `REJECTED`, symbol flagged untradeable
    - Test code 399 → audit `REJECTED`, no auto-retry
    - Test code 404 → audit `REJECTED`, skip
    - Test code 434 → WARNING logged with cap comparison
    - Test code 10147 → CRITICAL, all submissions halted
    - Test no auto-retry for any rejected order
    - _Requirements: 9.2 through 9.7_
    - **Files Modified**: `tests/unit/execution/test_ibkr_errors.py`
    - **Dependencies**: Task 9.15 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_ibkr_errors.py -v`
    - **Estimated Complexity**: Medium

  - [x]* 9.17 Write property test for write-ahead guarantee (Property 2)
    - **Property 2: Write-Ahead Guarantee** — for any order that reaches the `place_order()` gateway call, an `order_audit` row with `status='PENDING_SUBMIT'` SHALL have been committed to disk before the call. No exception path SHALL bypass this sequence.
    - Use a mock gateway that records the timestamp of each `place_order()` call. Verify the audit DB commit timestamp precedes the gateway call timestamp for every order.
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 2: Write-Ahead Guarantee`
    - **Validates: Requirements 4.2, 4.3**
    - _Requirements: 4.2, 4.3_
    - **Files Modified**: `tests/unit/execution/test_execution_properties.py`
    - **Dependencies**: Task 9.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution_properties.py -v -k "property_2"`
    - **Estimated Complexity**: High

  - [x]* 9.18 Write property test for Decimal consistency in money path (Property 3)
    - **Property 3: Decimal Consistency in Money Path** — for any monetary value (PnL, position notional, capital check, price comparison, fee computation) flowing through the execution or risk gate path, the computation SHALL use `decimal.Decimal` exclusively. No `float` arithmetic SHALL appear between the `to_execution_decimal()` boundary and the SQLite/display boundary.
    - Instrument the VirtualLedger and RiskGate to assert all intermediate monetary values are `Decimal` instances. Run random valid signals through `submit_signal()` and verify no `float` arithmetic on money values.
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 3: Decimal Consistency in Money Path`
    - **Validates: Requirements 12.1, 12.3, 12.4, 12.5**
    - _Requirements: 12.1, 12.3, 12.4, 12.5_
    - **Files Modified**: `tests/unit/execution/test_execution_properties.py`
    - **Dependencies**: Tasks 9.7, 7.1, 5.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution_properties.py -v -k "property_3"`
    - **Estimated Complexity**: High

  - [x]* 9.19 Write property test for bracket atomicity (Property 5)
    - **Property 5: Bracket Atomicity** — for any bracket order where `bracket_policy == MANDATORY`, exactly 3 consecutive order IDs SHALL be allocated atomically, and all 3 audit rows (parent + TP + SL) SHALL be committed to disk before the first `place_order()` call.
    - Mock `OrderIdDispenser.allocate()` to record allocation calls. Mock gateway to record `place_order()` timing. Verify: exactly one `allocate(3)` call per bracket signal, all 3 audit rows committed before first gateway call.
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 5: Bracket Atomicity`
    - **Validates: Requirements 3.2, 3.3, 3.8**
    - _Requirements: 3.2, 3.3, 3.8_
    - **Files Modified**: `tests/unit/execution/test_execution_properties.py`
    - **Dependencies**: Task 9.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution_properties.py -v -k "property_5"`
    - **Estimated Complexity**: Medium

  - [x]* 9.20 Write property test for kill switch supremacy (Property 6)
    - **Property 6: Kill Switch Supremacy** — while `kill_switch_active` is set, zero non-emergency orders SHALL be submitted to the gateway via `place_order()`, regardless of signal validity or gate evaluation state. Only `place_emergency_order()` (liquidation path) bypasses this guard.
    - Set kill switch event. Generate random valid signals via Hypothesis. Call `submit_signal()` for each. Assert mock gateway `place_order()` is never called. Assert mock gateway `place_emergency_order()` IS callable when `liquidate_all()` is invoked.
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 6: Kill Switch Supremacy`
    - **Validates: Requirements 2.2, 10.9**
    - _Requirements: 2.2, 10.9_
    - **Files Modified**: `tests/unit/execution/test_execution_properties.py`
    - **Dependencies**: Tasks 9.7, 9.13 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution_properties.py -v -k "property_6"`
    - **Estimated Complexity**: Medium

  - [x]* 9.21 Write property test for input validation completeness (Property 10)
    - **Property 10: Input Validation Completeness** — for any call to `submit_signal()`, every parameter (`strategy_name`, `contract`, `last_price`, `bar_close_time`, `timeframe`) SHALL be validated before the signal enters the risk gate pipeline. Invalid inputs SHALL result in an immediate `OrderResult(status="validation_error")` with no side effects on the virtual ledger, audit table, or gateway.
    - Generate random invalid inputs for each parameter via Hypothesis (invalid strategy names, None contracts, NaN prices, naive datetimes, unknown timeframes). Assert every call returns `"validation_error"` and mock gateway, audit DB, and ledger are untouched.
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 10: Input Validation Completeness`
    - **Validates: Requirements 1.7, 1.9, 1.10, 1.11, 1.12**
    - _Requirements: 1.7, 1.9, 1.10, 1.11, 1.12_
    - **Files Modified**: `tests/unit/execution/test_execution_properties.py`
    - **Dependencies**: Task 9.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution_properties.py -v -k "property_10"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/` (zero violations), `pytest tests/unit/execution/ -x --tb=short`, ask the user if questions arise.

- [x] 11. Layer 5 — Package exports, integration tests, and final verification
  - [x] 11.1 Finalize `src/execution/__init__.py` exports
    - Populate `__all__` with all public names, alphabetically sorted: `BracketPolicy`, `CapitalReservationChecker`, `ExecutionManager`, `GateResult`, `OrderResult`, `RTHChecker`, `RiskGate`, `VirtualLedger`, `VirtualPosition`
    - Add corresponding imports from `src/execution/execution` and `src/execution/risk`
    - Verify `lint-imports` passes (execution → backtest forbidden)
    - _Requirements: 13.1, 13.4, 13.5, 13.6_
    - **Files Modified**: `src/execution/__init__.py`
    - **Dependencies**: All Layer 4 tasks must be complete
    - **Testing Criteria**: `ruff check src/execution/__init__.py && lint-imports`
    - **Estimated Complexity**: Low

  - [x]* 11.2 Write property test for rejection dual-channel audit (Property 8)
    - **Property 8: Rejection Dual-Channel Audit** — for any rejected order (risk gate rejection or IBKR broker rejection), exactly one audit row with the rejection reason SHALL exist in `order_audit`, AND exactly one JSON log line SHALL be emitted. The two channels SHALL contain consistent information.
    - Generate random signals that trigger gate rejections (via various gate failures). Capture both the audit DB rows and the log output. Assert 1:1 correspondence between audit rows and log entries for each rejection.
    - Tag test exactly: `# Feature: execution-manager-risk-gate, Property 8: Rejection Dual-Channel Audit`
    - **Validates: Requirements 9.1, 9.2**
    - _Requirements: 9.1, 9.2_
    - **Files Modified**: `tests/unit/execution/test_execution_properties.py`
    - **Dependencies**: Task 9.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution_properties.py -v -k "property_8"`
    - **Estimated Complexity**: Medium

  - [x]* 11.3 Write mocked-boundary integration tests
    - **Full submit_signal() flow**: valid signal → 10-gate accept → bracket construction → audit write → mock gateway receives `place_order()` 3 times → `OrderResult(status="submitted")`
    - **Fill callback → ledger update → strategy.on_fill()**: inject `order_status` event dict → audit updated → ledger updated → mock strategy's `on_fill()` called
    - **Emergency liquidation**: populate ledger with 3 positions → trigger `liquidate_all()` → mock gateway receives `request_emergency_global_cancel()` + 3 `place_emergency_order()` calls
    - **Expiry monitor lifecycle**: submit `time_bound` order → fast-forward time → verify `cancel_order()` called on mock gateway
    - **Sequential signal processing** (EC-6): two signals for same strategy+symbol → second signal uses delta from first's updated virtual position
    - Use `MockGateway` from design's test boundary section
    - _Requirements: NFR-1 (100% coverage path)_
    - **Files Modified**: `tests/integration/execution/test_execution_integration.py`
    - **Dependencies**: All Layer 4 tasks must be complete
    - **Testing Criteria**: `pytest tests/integration/execution/test_execution_integration.py -v`
    - **Estimated Complexity**: High

  - [x]* 11.4 Create deferred live-connection test stubs
    - Create `tests/integration/execution/test_execution_live.py` with test stubs marked `@pytest.mark.requires_tws`
    - Stub tests (body = `pytest.skip("Deferred: requires TWS connection")`):
      - `test_real_order_submission_and_fill_callback`
      - `test_real_bracket_order_atomic_submission`
      - `test_real_ibkr_error_code_handling`
      - `test_real_emergency_liquidation`
    - _Requirements: NFR-1_
    - **Files Modified**: `tests/integration/execution/test_execution_live.py`
    - **Dependencies**: None (stubs only)
    - **Testing Criteria**: `pytest tests/integration/execution/test_execution_live.py --co -q` (collected, 0 run)
    - **Estimated Complexity**: Low

  - [x] 11.5 Final verification gate
    - Run `ruff check src/execution/ src/gateway/gateway.py` — zero violations
    - Run `ruff format --check src/execution/ src/gateway/gateway.py` — zero violations
    - Run `lint-imports` — all import-linter contracts pass
    - Run `pytest tests/unit/execution/ tests/integration/execution/ tests/unit/gateway/test_gateway_emergency.py -x --tb=short` — zero failures
    - Run `pytest tests/ -x --tb=short` — zero regressions in entire test suite
    - Verify 100% line coverage for `src/execution/execution.py` and `src/execution/risk.py` via `pytest --cov=src/execution --cov-report=term-missing tests/unit/execution/ tests/integration/execution/`
    - _Requirements: NFR-1, NFR-2, NFR-3_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: All commands above pass with zero violations/failures
    - **Estimated Complexity**: Low

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints (tasks 2, 4, 6, 8, 10) ensure incremental validation between layers
- Property tests validate universal correctness properties from the design document — all 12 properties are covered
- Unit tests validate specific examples and edge cases
- The mock gateway pattern (`MockGateway`) from the design document is used for all integration tests
- Emergency methods (pre-task) must be added to gateway.py BEFORE the execution package can call `place_emergency_order()`
- The `import-linter` contract for `src.execution` is already commented out in `pyproject.toml` — Task 1.3 uncomments it
- `VirtualLedger` is in-memory only in Feature 4.4 — SQLite persistence is deferred to Feature 4.5

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.3"] },
    { "id": 1, "tasks": ["1.2", "3.1"] },
    { "id": 2, "tasks": ["3.2", "3.3"] },
    { "id": 3, "tasks": ["5.1"] },
    { "id": 4, "tasks": ["5.2", "5.3", "5.4", "5.5", "7.1"] },
    { "id": 5, "tasks": ["7.2", "7.3", "7.4", "7.5"] },
    { "id": 6, "tasks": ["9.1"] },
    { "id": 7, "tasks": ["9.2", "9.3"] },
    { "id": 8, "tasks": ["9.4", "9.5", "9.21"] },
    { "id": 9, "tasks": ["9.6", "9.7", "9.11"] },
    { "id": 10, "tasks": ["9.8", "9.9", "9.12", "9.17", "9.18", "9.19"] },
    { "id": 11, "tasks": ["9.10", "9.13", "9.15", "9.20"] },
    { "id": 12, "tasks": ["9.14", "9.16", "11.1"] },
    { "id": 13, "tasks": ["11.2", "11.3", "11.4"] },
    { "id": 14, "tasks": ["11.5"] }
  ]
}
```
