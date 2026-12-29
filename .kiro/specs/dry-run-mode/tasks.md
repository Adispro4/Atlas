# Implementation Plan: Dry Run Mode (Feature 9.1)

## Overview

Layered implementation of the dry run execution mode that introduces a third `trading_mode` value (`"dry_run"`) running the full signal-to-order pipeline against real market data without transmitting orders to IBKR. Layer 0 extends the config schema with `"dry_run"` Literal support, `client_id_dry_run`, `active_client_id` property, pairwise client ID uniqueness validation, dry run path contamination fail-fast, and the `"dry_run_would_trigger"` risk event type in `StatePersistence`. Layer 1 adds gateway defense-in-depth: `_ORDER_MUTATING_METHODS` frozenset and dry run guards in both `_check_outbound_preconditions()` and `_check_emergency_preconditions()`, plus `active_client_id` derivation replacing the ternary for tri-process isolation. Layer 2 adds monitoring-only branches to `KillSwitchMonitor._evaluate_drawdown()` (global drawdown Steps 4–5 + gap scenario) and `DailyCircuitBreaker.evaluate()` (daily loss), with once-per-transition WARNING emission, `dry_run_would_trigger` risk event persistence, session-reset flag clearing, and the manual lockfile activation path in `_activate()` that skips Steps 2–3 (no real positions to liquidate). Layer 3 implements the simulated fill generator in `ExecutionManager`: `_compute_simulated_fill_price()` static method with Decimal slippage, `_simulate_dry_run_fill()` async method handling the complete audit lifecycle (`PENDING_SUBMIT` → `DRY_RUN_FILLED` / `DRY_RUN_CANCELLED`), virtual ledger update via `on_fill()`, strategy callback with `source: "dry_run_simulated"`, and the dry run gate insertion in `submit_signal()` after Step 12. Layer 4 wires `__all__` exports and runs integration tests covering the end-to-end signal-to-simulated-fill-to-ledger chain. Layer 5 is the final verification pass — full test suite, ruff, lint-imports, and 100% line coverage on modified critical paths. Property-based tests (Hypothesis) validate all 14 correctness properties from the design document (P1–P14).

## Tasks

- [x] 1. Layer 0 — Configuration schema extension and StatePersistence event type (leaf, no dependencies)
  - [x] 1.1 Extend `IBKRConfig` with `"dry_run"` trading_mode, `client_id_dry_run`, pairwise validator, and `active_client_id` property
    - In `src/core/config.py`, change the `trading_mode` field on `IBKRConfig` from `Literal["live", "paper"]` to `Literal["live", "paper", "dry_run"]`.
    - Add `client_id_dry_run: int = Field(default=3, ge=0)` to `IBKRConfig`, placed after `client_id_paper`.
    - **Replace** (not extend) the existing `_validate_client_ids_differ` model_validator with a new `_validate_client_ids_distinct` method that checks pairwise uniqueness across all three client IDs (`client_id_live`, `client_id_paper`, `client_id_dry_run`). Use a seen-dict pattern that identifies which specific pair conflicts in the error message. The error message must reference the process-isolation requirement. Remove the old `_validate_client_ids_differ` method entirely — dead code is prohibited.
    - Add an `active_client_id` computed `@property` on `IBKRConfig`: returns `client_id_dry_run` when `trading_mode == "dry_run"`, `client_id_paper` when `"paper"`, `client_id_live` when `"live"`.
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 2.2, 2.6, NFR-5_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (leaf config model)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Medium

  - [x] 1.2 Add `_validate_dry_run_path_isolation` cross-validator to `SystemConfig`
    - In `src/core/config.py`, add a new `@model_validator(mode="after")` method `_validate_dry_run_path_isolation` on `SystemConfig`.
    - The validator short-circuits with `return self` when `self.ibkr.trading_mode != "dry_run"` — non-dry-run configs are unaffected.
    - When dry run: resolve `self.storage.live_state_db` and `self.storage.audit_db` to absolute paths via `Path(...).resolve()`. Compare each against the project-default live/paper paths (`Path("./data/live_state.sqlite").resolve()` and `Path("./data/audit.sqlite").resolve()`).
    - If either dry run storage path matches a default path, raise `ConfigurationError` with a message identifying the conflicting path and suggesting a distinct alternative (e.g., `./data/dry_run_state.sqlite`).
    - This is a hard fail-fast guard — accidental path contamination (writing simulated fills into a live state DB) is a data integrity violation per Requirement 2.4.
    - _Requirements: 2.4, 10.1, EC-6_
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: Task 1.1 must be complete (trading_mode must accept `"dry_run"`)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x] 1.3 Add `"dry_run_would_trigger"` to `_VALID_EVENT_TYPES` in `StatePersistence`
    - In `src/execution/state.py`, add `"dry_run_would_trigger"` to the `_VALID_EVENT_TYPES` frozenset on `StatePersistence`. The resulting set includes all existing entries plus this new value, alphabetically sorted in the source.
    - This event type is used by `KillSwitchMonitor` and `DailyCircuitBreaker` (Layer 2) when writing monitoring-only `risk_events` rows in dry run mode.
    - _Requirements: 5.7, 10.5_
    - **Files Modified**: `src/execution/state.py`
    - **Dependencies**: None (extends existing frozenset)
    - **Testing Criteria**: `ruff check src/execution/state.py`
    - **Estimated Complexity**: Low

  - [x]* 1.4 Write unit tests for config changes and event type extension
    - Test `IBKRConfig` accepts `trading_mode="dry_run"` — validation succeeds, field value matches.
    - Test `IBKRConfig` still accepts `"live"` and `"paper"` — backward compatibility (NFR-5).
    - Test `IBKRConfig` rejects invalid `trading_mode` values (`"dry"`, `"DRY_RUN"`, `""`, `"test"`).
    - Test `client_id_dry_run` default is `3`. Test custom values accepted (e.g., `10`).
    - Test pairwise validator rejects: `live==paper` (existing behavior preserved), `live==dry_run`, `paper==dry_run`, all three equal.
    - Test pairwise validator accepts: all three distinct (e.g., `1, 2, 3`).
    - Test error message from pairwise validator identifies which pair conflicts.
    - Test `active_client_id` returns `client_id_dry_run` for `"dry_run"`, `client_id_paper` for `"paper"`, `client_id_live` for `"live"`.
    - Test `_validate_dry_run_path_isolation`: config with `trading_mode="dry_run"` and default `./data/live_state.sqlite` raises `ConfigurationError`.
    - Test path isolation: config with `trading_mode="dry_run"` and default `./data/audit.sqlite` raises `ConfigurationError`.
    - Test path isolation: config with `trading_mode="dry_run"` and distinct paths (`./data/dry_run_state.sqlite`) passes validation.
    - Test path isolation: config with `trading_mode="live"` skips the dry run path check entirely.
    - Test `write_risk_event(event_type="dry_run_would_trigger", ...)` succeeds without `ValueError`. Verify row inserted.
    - Test that previously valid event types still work after adding the new one.
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 2.4, 2.6, 5.7, NFR-5_
    - **Files Modified**: `tests/unit/core/test_config.py`, `tests/unit/execution/test_state.py`
    - **Dependencies**: Tasks 1.1, 1.2, 1.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_config.py tests/unit/execution/test_state.py -v -k "dry_run or client_id_distinct or active_client_id or path_isolation or would_trigger"`
    - **Estimated Complexity**: Medium

  - [x]* 1.5 Write property tests — P1 (client ID uniqueness), P2 (active client ID routing), P12 (path contamination)
    - **Property 1: Client ID pairwise uniqueness** — for any triple of non-negative integers `(client_id_live, client_id_paper, client_id_dry_run)`, `IBKRConfig` validation succeeds if and only if all three values are pairwise distinct. Generate random non-negative integer triples via Hypothesis. Assert validation result matches the pairwise-distinctness predicate.
    - Tag test: `# Feature: dry-run-mode, Property 1: Client ID pairwise uniqueness`
    - **Validates: Requirements 1.4, 2.6**
    - **Property 2: Active client ID routing** — for any valid `IBKRConfig` instance across all three trading modes, `active_client_id` returns `client_id_dry_run` when mode is `"dry_run"`, `client_id_paper` when `"paper"`, `client_id_live` when `"live"`. Generate random valid configs (distinct IDs) via Hypothesis. Assert routing correctness for each mode.
    - Tag test: `# Feature: dry-run-mode, Property 2: Active client ID routing`
    - **Validates: Requirements 1.5, 2.2**
    - **Property 12: Path contamination fail-fast** — for any `SystemConfig` with `trading_mode == "dry_run"` where `storage.live_state_db` resolves to `./data/live_state.sqlite` OR `storage.audit_db` resolves to `./data/audit.sqlite`, a `ConfigurationError` is raised during validation. Generate dry run configs with path variations via Hypothesis.
    - Tag test: `# Feature: dry-run-mode, Property 12: Path contamination fail-fast`
    - **Validates: Requirements 2.4, 10.1**
    - _Requirements: 1.4, 1.5, 2.2, 2.4, 2.6, 10.1_
    - **Files Modified**: `tests/unit/execution/test_dry_run_properties.py`
    - **Dependencies**: Tasks 1.1, 1.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dry_run_properties.py -v -k "property_1 or property_2 or property_12"`
    - **Estimated Complexity**: Medium

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/core/config.py src/execution/state.py` (zero violations), `pytest tests/unit/core/test_config.py tests/unit/execution/test_state.py tests/unit/execution/test_dry_run_properties.py -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 3. Layer 1 — Gateway defense-in-depth (depends on Layer 0)
  - [x] 3.1 Add `_is_dry_run` flag, `_ORDER_MUTATING_METHODS` frozenset, and dry run guards to `IBKRGateway`
    - In `src/gateway/gateway.py`, add `self._is_dry_run: bool = self._config.ibkr.trading_mode == "dry_run"` to `IBKRGateway.__init__()`, placed after the existing `self._heartbeat_timeout_sec` line.
    - Add a module-level constant `_ORDER_MUTATING_METHODS: frozenset[str]` containing `{"place_order", "cancel_order", "request_global_cancel", "place_emergency_order", "request_emergency_global_cancel"}`. All other gateway methods (market data, positions, contract details, connection management) remain permitted.
    - Modify `_check_outbound_preconditions(self, method_name: str)`: insert a dry run guard BETWEEN the connection state check and the kill switch check. If `self._is_dry_run and method_name in _ORDER_MUTATING_METHODS`: log a `[SYSTEM.CORE] WARNING` identifying the blocked method name, then raise `IBKRConnectionError` with message indicating the method is blocked in dry_run mode. The rejection guarantee takes precedence over logging — if the WARNING log fails, the `IBKRConnectionError` must still be raised.
    - Modify `_check_emergency_preconditions(self, method_name: str)` with the identical dry run guard. Defense-in-depth: even emergency methods are blocked since no real positions exist in dry run.
    - Order of checks matters: connection state first (can't call anything if disconnected) → dry run gate (block orders even if connected) → kill switch (block non-emergency calls if active).
    - _Requirements: 7.5, 7.6_
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 1.1 must be complete (trading_mode accepts `"dry_run"`)
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Update gateway client_id derivation to use `active_client_id` property
    - In `src/gateway/gateway.py`, replace the `__init__()` line `self._client_id: int = ibkr.client_id_live if ibkr.trading_mode == "live" else ibkr.client_id_paper` with `self._client_id: int = ibkr.active_client_id`.
    - This single-line change supports tri-process isolation — `active_client_id` handles live, paper, and dry_run routing via the property added in Task 1.1.
    - _Requirements: 1.5, 2.2, 7.1_
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 1.1 must be complete (active_client_id property exists)
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Low

  - [x]* 3.3 Write unit tests for gateway dry run blocking
    - Test `place_order()` raises `IBKRConnectionError` when `trading_mode == "dry_run"` and gateway is CONNECTED. Verify WARNING logged with blocked method name.
    - Test `cancel_order()` raises `IBKRConnectionError` in dry run mode.
    - Test `request_global_cancel()` raises `IBKRConnectionError` in dry run mode.
    - Test `place_emergency_order()` raises `IBKRConnectionError` in dry run mode (defense-in-depth).
    - Test `request_emergency_global_cancel()` raises `IBKRConnectionError` in dry run mode.
    - Test non-order methods remain permitted in dry run: `request_market_data()`, `request_positions()`, `request_open_orders()`, `request_current_time()`, `request_historical_data()`, `request_contract_details()` — all succeed when CONNECTED (mock the underlying EClient calls).
    - Test gateway client_id derivation: `trading_mode="dry_run"` → `_client_id == client_id_dry_run`. `"paper"` → `client_id_paper`. `"live"` → `client_id_live`.
    - Test blocking works even when kill switch is not active (the dry run guard fires before kill switch check).
    - Test blocking when gateway is DISCONNECTED: connection state check fires first, `IBKRConnectionError` with connection state message (not dry run message).
    - Use mock ibapi `EClient` methods and mock janus queue.
    - _Requirements: 7.5, 7.6, 1.5, 2.2, NFR-2_
    - **Files Modified**: `tests/unit/gateway/test_gateway.py`
    - **Dependencies**: Tasks 3.1, 3.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway.py -v -k "dry_run"`
    - **Estimated Complexity**: Medium

  - [x]* 3.4 Write property test — P14 (gateway order method blocking)
    - **Property 14: Gateway order method blocking** — for any call to `place_order()`, `cancel_order()`, `request_global_cancel()`, `place_emergency_order()`, or `request_emergency_global_cancel()` while `trading_mode == "dry_run"` and gateway is CONNECTED, the call raises `IBKRConnectionError` without transmitting to TWS, regardless of whether logging succeeds or fails. Generate random (method_name, order_id, contract, order) tuples via Hypothesis from the 5 blocked methods. Assert `IBKRConnectionError` raised for each.
    - Tag test: `# Feature: dry-run-mode, Property 14: Gateway order method blocking`
    - **Validates: Requirements 7.5, 7.6**
    - _Requirements: 7.5, 7.6_
    - **Files Modified**: `tests/unit/execution/test_dry_run_properties.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dry_run_properties.py -v -k "property_14"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/gateway/gateway.py` (zero violations), `pytest tests/unit/gateway/test_gateway.py tests/unit/execution/test_dry_run_properties.py -x --tb=short` (zero regressions), `lint-imports` (all contracts pass).

- [x] 5. Layer 2 — Kill switch and circuit breaker monitoring-only mode (depends on Layer 0)
  - [x] 5.1 Add monitoring-only branches to `KillSwitchMonitor` and manual lockfile activation path
    - In `src/execution/risk.py`, add `self._is_dry_run: bool = config.ibkr.trading_mode == "dry_run"` and `self._dry_run_global_warned: bool = False` to `KillSwitchMonitor.__init__()`.
    - Modify `_evaluate_drawdown()` Step 4 (gap scenario, first RTH check): when `self._is_dry_run` and drawdown breaches threshold, check `self._dry_run_global_warned`. If not yet warned: set flag to `True`, log WARNING with `"DRY RUN: Gap scenario WOULD have triggered"` including HWM, equity, drawdown%, threshold%, and gap_scenario_action. Write a `risk_event` with `event_type="dry_run_would_trigger"`, `reason` containing `trigger_source=gap_scenario` plus all numeric values. Return without activating. If already warned: return silently.
    - Modify `_evaluate_drawdown()` Step 5 (normal drawdown threshold): same pattern — when `self._is_dry_run` and drawdown breaches: check `_dry_run_global_warned`. If not warned: set flag, log WARNING `"DRY RUN: Kill switch WOULD have triggered"`, write `risk_event`, return. If warned: return silently.
    - Add once-per-transition reset: after Step 5 (drawdown below threshold), if `self._is_dry_run and drawdown_pct < self._max_drawdown_pct`: set `self._dry_run_global_warned = False`. This allows re-emission on the next breach crossing.
    - Modify `_activate()` method: when `self._is_dry_run and trigger_source.startswith("trigger_")` (manual lockfile trigger): set `kill_switch_event`, log CRITICAL, write risk_event with `event_type="kill_switch_activation"` (best-effort), then `sys.exit(1)`. Skip Steps 2 (global cancel) and 3 (liquidate_all) — no real positions exist. The lockfile already exists (the trigger itself IS the lockfile). Drawdown-source triggers never reach `_activate()` in dry run due to the monitoring-only guard.
    - _Requirements: 5.1, 5.3, 5.5, 5.6, 5.7, 5.8, 5.9, 11.3_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Task 1.1 (config accepts dry_run), Task 1.3 (event type registered)
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: High

  - [x] 5.2 Add monitoring-only branch to `DailyCircuitBreaker`
    - In `src/execution/risk.py`, add `self._is_dry_run: bool = config.ibkr.trading_mode == "dry_run"` and `self._dry_run_daily_warned: bool = False` to `DailyCircuitBreaker.__init__()`.
    - Modify `evaluate()`: inside the `loss >= self._state.daily_loss_limit` block, add a dry run branch BEFORE the existing halt activation logic. When `self._is_dry_run`: check `self._dry_run_daily_warned`. If not warned: set flag, log WARNING `"DRY RUN: Daily circuit breaker WOULD have triggered"` with session_start, equity, loss, limit. Write `risk_event` with `event_type="dry_run_would_trigger"`, `reason` containing `trigger_source=daily_loss` plus numeric values (best-effort — catch Exception on write failure). Return `False` — do NOT set `_daily_halt_active`, do NOT cancel orders, do NOT write incident, do NOT send Telegram. If already warned: return `False` silently.
    - Modify `try_session_reset()`: add `self._dry_run_daily_warned = False` alongside the existing session-clearing logic. This resets the per-session warning flag so the next session can emit a fresh WARNING if the limit is breached again.
    - _Requirements: 5.2, 5.4, 5.7, 5.8_
    - **Files Modified**: `src/execution/risk.py`
    - **Dependencies**: Task 1.1 (config accepts dry_run), Task 1.3 (event type registered)
    - **Testing Criteria**: `ruff check src/execution/risk.py`
    - **Estimated Complexity**: Medium

  - [x]* 5.3 Write unit tests for monitoring-only mode
    - Test KillSwitchMonitor in dry run — global drawdown breach: `kill_switch_event.is_set()` remains `False`. Verify WARNING logged. Verify `_activate()` NOT called.
    - Test KillSwitchMonitor in dry run — gap scenario breach on first RTH check: WARNING logged, no activation, no lockfile, no `sys.exit()`.
    - Test KillSwitchMonitor in dry run — gap scenario with `alert_only` action: behaves identically to non-dry-run `alert_only` (no activation in either case).
    - Test KillSwitchMonitor in dry run — once-per-transition: drawdown exceeds threshold → WARNING emitted once. Stays above threshold for 5 more evaluations → no additional WARNING. Recovers below threshold → `_dry_run_global_warned` reset. Re-breaches → second WARNING emitted.
    - Test KillSwitchMonitor in dry run — manual lockfile trigger: triggers `sys.exit(1)`. Steps 2-3 skipped. `kill_switch_event` set. Use `pytest.raises(SystemExit)`.
    - Test KillSwitchMonitor in dry run — HWM tracking continues: `persist_hwm()` called, `high_water_mark` property returns correct value.
    - Test DailyCircuitBreaker in dry run — daily loss breach: `is_halted` remains `False`. WARNING logged. `_cancel_non_bracket_orders()` NOT called.
    - Test DailyCircuitBreaker in dry run — once-per-session: loss breach → WARNING. Second breach same session → no WARNING. Session reset → flag cleared. Next session breach → WARNING again.
    - Test DailyCircuitBreaker in dry run — `try_session_reset()` clears `_dry_run_daily_warned`.
    - Test DailyCircuitBreaker in live mode — existing behavior unchanged (halt activates, orders cancelled).
    - Test `risk_event` rows written with `event_type="dry_run_would_trigger"` for both kill switch and daily breaker monitoring-only events. Verify `reason` field contains trigger_source and all numeric values.
    - Use mock equity provider, mock gateway, mock state_persistence.
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 5.8, 5.9, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_kill_switch.py`
    - **Dependencies**: Tasks 5.1, 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_kill_switch.py -v -k "dry_run"`
    - **Estimated Complexity**: High

  - [x]* 5.4 Write property tests — P9 (monitoring-only non-activation), P10 (would-trigger persistence), P11 (once-per-transition)
    - **Property 9: Monitoring-only non-activation** — for any equity sequence that breaches the global drawdown threshold or daily loss limit while `trading_mode == "dry_run"`, `kill_switch_event.is_set()` remains `False` AND `daily_circuit_breaker.is_halted` remains `False`. Generate random equity sequences via Hypothesis that cross thresholds. Assert no activation.
    - Tag test: `# Feature: dry-run-mode, Property 9: Monitoring-only non-activation`
    - **Validates: Requirements 5.3, 5.4, 5.5**
    - **Property 10: Would-trigger risk event persistence** — for any threshold breach (global drawdown, daily loss, or gap scenario) in dry run mode, exactly one `risk_events` row is written with `event_type = "dry_run_would_trigger"` containing a `trigger_source` from `{"global_drawdown", "daily_loss", "gap_scenario"}` AND non-null numeric values for equity, reference equity, breach value, and threshold. Generate breach scenarios via Hypothesis. Assert row content.
    - Tag test: `# Feature: dry-run-mode, Property 10: Would-trigger risk event persistence`
    - **Validates: Requirements 5.7**
    - **Property 11: Once-per-transition warning emission** — for any equity sequence where the global drawdown breaches the threshold, recovers below it, and re-breaches, exactly two WARNING messages are emitted (one per crossing transition). While drawdown remains at or above threshold, no additional warnings emitted. Generate random equity sequences with multiple crossings via Hypothesis. Count WARNING emissions per crossing.
    - Tag test: `# Feature: dry-run-mode, Property 11: Once-per-transition warning emission`
    - **Validates: Requirements 5.8**
    - _Requirements: 5.3, 5.4, 5.5, 5.7, 5.8_
    - **Files Modified**: `tests/unit/execution/test_dry_run_properties.py`
    - **Dependencies**: Tasks 5.1, 5.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dry_run_properties.py -v -k "property_9 or property_10 or property_11"`
    - **Estimated Complexity**: High

- [x] 6. Verify Layer 2
  - Ensure all checks pass: `ruff check src/execution/risk.py` (zero violations), `pytest tests/unit/execution/test_kill_switch.py tests/unit/execution/test_dry_run_properties.py -x --tb=short` (zero regressions), ask the user if questions arise.

- [x] 7. Layer 3 — Simulated fill generator (depends on Layers 0–2)
  - [x] 7.1 Add dry run state attributes to `ExecutionManager.__init__()`
    - In `src/execution/execution.py`, add three new instance attributes to `ExecutionManager.__init__()`, placed after the existing `_order_sec_types` dict:
      - `self._is_dry_run: bool = context.config.ibkr.trading_mode == "dry_run"` — derived from config once at construction time.
      - `self._dry_run_perm_id_counter: int = 0` — monotonically decrementing counter for synthetic perm_ids. First synthetic perm_id will be `-1`.
      - `self._dry_run_slippage_bps: int = context.config.backtest.default_slippage_bps` — slippage in basis points sourced from existing `backtest.default_slippage_bps` config (default 2).
    - No new config section — slippage reuses the existing `backtest.default_slippage_bps` field (anti-overengineering compliance).
    - _Requirements: 3.4, 4.5, 4.6_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Task 1.1 (config accepts dry_run, backtest.default_slippage_bps exists)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x] 7.2 Add `_compute_simulated_fill_price()` static method to `ExecutionManager`
    - In `src/execution/execution.py`, add a `@staticmethod` method `_compute_simulated_fill_price(base_price: Decimal, action: str, slippage_bps: int) -> Decimal`.
    - Compute slippage factor as `Decimal(str(slippage_bps)) / Decimal("10000")`.
    - For `action == "BUY"`: `fill_price = base_price * (Decimal("1") + slippage_factor)`.
    - For `action == "SELL"`: `fill_price = base_price * (Decimal("1") - slippage_factor)`.
    - If `fill_price <= Decimal("0")`: raise `ValueError` with diagnostic message including `base_price`, `slippage_bps`, `action`, and `computed` value.
    - All intermediate and final values use `decimal.Decimal` exclusively — no `float` in the computation chain (tech_constraints.md §1).
    - _Requirements: 4.1, 4.2, 4.6, 4.9_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: None (pure static method)
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x] 7.3 Add `_simulate_dry_run_fill()` async method to `ExecutionManager`
    - In `src/execution/execution.py`, add an `async def _simulate_dry_run_fill(self, *, orders, parent_id, strategy_name, symbol, action, final_qty, limit_price, last_price, gate_result, timeframe, sec_type) -> OrderResult` method.
    - This method replaces Steps 13–17 of `submit_signal()` when `_is_dry_run` is True. Execution steps:
      1. **Determine base price**: `limit_price` for LMT orders, `last_price` for MKT/STP orders.
      2. **Compute fill price**: call `_compute_simulated_fill_price(base_price, action, self._dry_run_slippage_bps)`. On `ValueError` (non-positive result): update parent audit row to `REJECTED` with `rejection_reason="simulated_fill_price_invalid"`, log ERROR with `"DRY RUN:"` prefix, return `OrderResult(status="rejected", ...)`.
      3. **Allocate synthetic perm_id**: decrement `self._dry_run_perm_id_counter` (first call produces `-1`). Always negative — never collides with real positive IBKR perm_ids.
      4. **Update parent audit row**: `UPDATE order_audit SET status='DRY_RUN_FILLED', filled_qty=quantity, remaining_qty=0, avg_fill_price=fill_price, last_fill_price=fill_price, perm_id=synthetic_perm_id, last_updated_at=now WHERE order_id=parent_id`.
      5. **Update bracket children**: for each order after the parent in `orders`, `UPDATE order_audit SET status='DRY_RUN_CANCELLED', last_updated_at=now WHERE order_id=child_id`. Steps 4 and 5 execute in a single database transaction via `BEGIN`/`COMMIT`.
      6. **Update virtual ledger**: call `self._ledger.on_fill(strategy_name=..., symbol=..., fill_qty=signed_delta, fill_price=fill_price, perm_id=synthetic_perm_id, timestamp=now_utc, sec_type=sec_type)`. Where `signed_delta` is `+final_qty` for BUY, `-final_qty` for SELL.
      7. **Persist fill**: call `self._persist_fill_if_available(...)` with the updated position.
      8. **Fire strategy on_fill callback**: build fill event dict with standard fields plus `"source": "dry_run_simulated"`. Call `strategy.on_fill(fill_event)` if strategy is registered. Catch and log Exception (strategy callback failure never blocks).
      9. **Log**: INFO with `[ORDER.MGMT]` domain: `"DRY RUN fill: strategy={name} symbol={sym} action={action} qty={qty} fill_price={price} (slippage={bps}bps)"`. Second INFO: `"DRY RUN: order_id={id} simulated (not transmitted) — strategy={name} symbol={sym}"`.
      10. **Return**: `OrderResult(status="submitted", order_id=parent_id, gate_result=gate_result)`.
    - Expiry monitor is NOT started since `remaining_qty == 0` (fill is immediate).
    - _Requirements: 3.5, 3.7, 3.8, 4.1, 4.2, 4.3, 4.4, 4.5, 4.7, 4.8, 4.9, 10.3, 10.6, 11.1, 11.2_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Tasks 7.1, 7.2 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: High

  - [x] 7.4 Insert dry run gate in `submit_signal()` after Step 12
    - In `src/execution/execution.py`, insert a conditional block after Step 12 (write-ahead audit commit) and before Step 13 (kill switch re-check).
    - The block checks `if self._is_dry_run:` and returns `await self._simulate_dry_run_fill(...)` passing all relevant local variables: `orders`, `parent_id`, `strategy_name`, `symbol`, `action`, `final_qty`, `limit_price_decimal`, `last_price_decimal`, `gate_result`, `timeframe`, `resolved_sec_type`.
    - This is the primary gate — everything upstream (validation Steps 1–8, risk gate Step 9, order construction Steps 10–11, write-ahead audit Step 12) runs identically to live/paper. Only the transmission step diverges.
    - Steps 13–17 (kill switch re-check, gateway submission, audit-to-SUBMITTED, expiry monitor, result) are skipped entirely in dry run.
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 8.4_
    - **Files Modified**: `src/execution/execution.py`
    - **Dependencies**: Tasks 7.1, 7.3 must be complete
    - **Testing Criteria**: `ruff check src/execution/execution.py`
    - **Estimated Complexity**: Low

  - [x]* 7.5 Write unit tests for fill price computation, simulated fill, and edge cases
    - Test `_compute_simulated_fill_price` with BUY action: `base_price=Decimal("150.00")`, `slippage_bps=2` → expected `Decimal("150.03")`.
    - Test `_compute_simulated_fill_price` with SELL action: `base_price=Decimal("150.00")`, `slippage_bps=2` → expected `Decimal("149.97")`.
    - Test `_compute_simulated_fill_price` with zero slippage: fill price equals base price.
    - Test `_compute_simulated_fill_price` non-positive result: high slippage on low-priced stock → `ValueError` raised (EC-4).
    - Test return type is always `Decimal` — no `float` leakage.
    - Test `_simulate_dry_run_fill` happy path: signal passes risk gates, simulated fill generated. Verify: `OrderResult.status == "submitted"`, parent audit `DRY_RUN_FILLED`, children audit `DRY_RUN_CANCELLED`, ledger position updated, `on_fill()` callback fired with `source="dry_run_simulated"`.
    - Test `_simulate_dry_run_fill` with BUY signal: ledger quantity increases by `final_qty`.
    - Test `_simulate_dry_run_fill` with SELL signal: ledger quantity decreases by `final_qty`.
    - Test bracket children: for MANDATORY bracket policy, parent + TP + SL created. Parent becomes `DRY_RUN_FILLED`, both children become `DRY_RUN_CANCELLED`. All in single transaction.
    - Test EXEMPT bracket policy (universe strategy): single order, no children to cancel.
    - Test synthetic perm_id sequence: first fill gets `-1`, second gets `-2`, third gets `-3`.
    - Test stop order fill price uses `last_price` (not stop price) per Requirement 4.9.
    - Test market order fill price uses `last_price` per Requirement 4.2.
    - Test non-positive fill price rejection: `simulated_fill_price_invalid` reason, audit row becomes `REJECTED`, ledger NOT updated.
    - Test `on_fill()` callback receives correct fields: `order_id`, `perm_id` (negative), `source="dry_run_simulated"`, `remaining=0`, `status="Filled"`, `sec_type`.
    - Test `on_fill()` exception does not block fill processing (WARNING logged, fill completes).
    - Test expiry monitor NOT started for dry run fills.
    - Test submit_signal gate: signal in dry run mode → `gateway.place_order()` never called (assert mock call count is zero).
    - Test submit_signal gate: signal in live mode → existing behavior unchanged (gateway called).
    - Use mock gateway, mock state_persistence, mock strategy.
    - _Requirements: 3.4, 3.5, 3.7, 3.8, 4.1, 4.2, 4.3, 4.5, 4.7, 4.8, 4.9, 11.1, 11.2, EC-4, EC-9, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_execution.py`
    - **Dependencies**: Tasks 7.2, 7.3, 7.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_execution.py -v -k "dry_run or simulated_fill or compute_simulated"`
    - **Estimated Complexity**: High

  - [x]* 7.6 Write property tests — P5 (fill price), P6 (ledger round-trip), P7 (audit lifecycle), P8 (perm_id monotonicity), P13 (non-positive rejection)
    - **Property 5: Simulated fill price computation** — for any positive `base_price` (Decimal) and non-negative `slippage_bps` (int) where the computed result is positive, the fill price equals `base_price * (1 + slippage_bps/10000)` for BUY and `base_price * (1 - slippage_bps/10000)` for SELL. All values are `decimal.Decimal`. Generate random (base_price, slippage_bps, action) tuples via Hypothesis. Assert formula correctness and Decimal type.
    - Tag test: `# Feature: dry-run-mode, Property 5: Simulated fill price computation`
    - **Validates: Requirements 4.1, 4.2, 4.9**
    - **Property 6: Simulated fill round-trip** — for any signal that passes all risk gates in dry run mode, the virtual ledger position after the simulated fill reflects the expected delta: `new_quantity == old_quantity + signed_delta`. Generate random signals (direction, quantity, existing position) via Hypothesis. Assert ledger position after fill.
    - Tag test: `# Feature: dry-run-mode, Property 6: Simulated fill round-trip`
    - **Validates: Requirements 3.5, 3.8, 4.3**
    - **Property 7: Dry run audit lifecycle** — for any signal passing risk gates in dry run, the parent `order_audit` row transitions `PENDING_SUBMIT → DRY_RUN_FILLED`, and every bracket child transitions `PENDING_SUBMIT → DRY_RUN_CANCELLED`, all within a single database transaction. Generate random signals (with/without brackets) via Hypothesis. Assert terminal statuses and transaction atomicity.
    - Tag test: `# Feature: dry-run-mode, Property 7: Dry run audit lifecycle`
    - **Validates: Requirements 3.7, 4.7, 4.8**
    - **Property 8: Synthetic perm_id monotonicity** — for any sequence of N simulated fills in a single process lifetime, synthetic perm_ids are `-1, -2, -3, ..., -N` — strictly monotonically decrementing, always negative, never repeating. Generate random N (1 to 50) via Hypothesis. Assert sequence properties.
    - Tag test: `# Feature: dry-run-mode, Property 8: Synthetic perm_id monotonicity`
    - **Validates: Requirements 4.5**
    - **Property 13: Non-positive fill price rejection** — for any `(base_price, slippage_bps, action)` where `base_price * (1 - slippage_bps/10000) <= 0` (for SELL), the simulated fill is rejected with reason `simulated_fill_price_invalid` and no ledger update occurs. Generate edge cases via Hypothesis (extremely high slippage, very low prices). Assert rejection and ledger unchanged.
    - Tag test: `# Feature: dry-run-mode, Property 13: Non-positive fill price rejection`
    - **Validates: Requirements 4.1, 4.2**
    - _Requirements: 3.5, 3.7, 3.8, 4.1, 4.2, 4.3, 4.5, 4.7, 4.8, 4.9_
    - **Files Modified**: `tests/unit/execution/test_dry_run_properties.py`
    - **Dependencies**: Tasks 7.2, 7.3, 7.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dry_run_properties.py -v -k "property_5 or property_6 or property_7 or property_8 or property_13"`
    - **Estimated Complexity**: High

- [x] 8. Verify Layer 3
  - Ensure all checks pass: `ruff check src/execution/execution.py` (zero violations), `pytest tests/unit/execution/ -x --tb=short` (zero regressions), ask the user if questions arise.

- [x] 9. Layer 4 — Integration wiring and end-to-end tests (depends on all previous layers)
  - [x] 9.1 Update `__all__` exports if needed
    - Check `src/execution/risk.py` `__all__` — no new public names introduced (all changes are to private methods and instance attributes on existing public classes). Verify existing `__all__` is still accurate and alphabetically sorted.
    - Check `src/execution/execution.py` `__all__` — no new public names introduced (`_compute_simulated_fill_price` and `_simulate_dry_run_fill` are private methods). Verify existing `__all__` is still accurate.
    - Check `src/gateway/gateway.py` — `_ORDER_MUTATING_METHODS` is a module-level private constant. No `__all__` change needed.
    - Check `src/core/config.py` `__all__` — no new exported names (the `active_client_id` property is on `IBKRConfig` which is already exported). Verify existing `__all__`.
    - Run `lint-imports` to verify all import-linter contracts pass.
    - _Requirements: NFR-2_
    - **Files Modified**: Verification only (or minor `__all__` corrections if needed)
    - **Dependencies**: All implementation tasks must be complete
    - **Testing Criteria**: `lint-imports`
    - **Estimated Complexity**: Low

  - [x]* 9.2 Write integration tests — full dry run signal-to-fill chain (P3, P4)
    - **Property 3: No gateway transmission in dry run** — for any valid signal that passes all 10 risk gates while `trading_mode == "dry_run"`, `gateway.place_order()` is never called, AND the resulting `OrderResult.status` is `"submitted"`. Wire `ExecutionManager` with mock gateway, mock `RiskGate` that accepts, real `VirtualLedger`. Submit signals with varying parameters. Assert `gateway.place_order.call_count == 0` for all. Assert `OrderResult.status == "submitted"`.
    - Tag test: `# Feature: dry-run-mode, Property 3: No gateway transmission in dry run`
    - **Validates: Requirements 3.4, 7.5**
    - **Property 4: Risk gate parity across modes** — for any valid signal input and identical `SystemConfig` (differing only in `trading_mode`), risk gates 1–9 produce identical `GateResult` outcomes in dry run versus live/paper mode. Create two `RiskGate` instances with identical config except `trading_mode`. Evaluate the same signal through both. Assert `GateResult` fields match (outcome, gate_number, rejection_reason, final_quantity).
    - Tag test: `# Feature: dry-run-mode, Property 4: Risk gate parity across modes`
    - **Validates: Requirements 3.1, 8.4**
    - Test full end-to-end: mock LiveContext with dry run config, create real `ExecutionManager`, `VirtualLedger`, mock gateway. Submit a valid BUY signal → verify: audit row transitions `PENDING_SUBMIT → DRY_RUN_FILLED`, bracket children `DRY_RUN_CANCELLED`, ledger shows correct position, strategy `on_fill()` fired with `source="dry_run_simulated"`, gateway never called.
    - Test sequential signals: submit BUY signal → ledger +100 shares. Submit SELL signal → ledger -100 shares (flat). Verify delta-based execution works across multiple dry run fills.
    - Test risk gate rejection in dry run: submit signal with kill_switch_event set → rejected. Verify same rejection behavior as live mode.
    - Test rate limiter not consumed: verify `rate_limiter.acquire()` never called in the submit_signal path for dry run (it's only called by `gateway.place_order()` which is never reached).
    - Test shutdown guard works in dry run: set shutdown_event → signal rejected with `"shutdown_in_progress"`.
    - Test Req 11 AC-5 (standard log format preserved): submit a signal in dry run mode that triggers a risk gate rejection (e.g., Gate 1 with kill_switch_event set). Capture the log output. Verify the rejection log message does NOT contain the prefix `"DRY RUN"` — it uses the standard live/paper format. This confirms that only dry-run-specific events (simulated fills, monitoring-only threshold breaches) carry the `"DRY RUN:"` prefix.
    - Use real `VirtualLedger`, mock gateway, real or mock `RiskGate`, mock state_persistence, in-memory audit DB.
    - _Requirements: 3.1, 3.4, 7.5, 8.4, 11.5, NFR-2_
    - **Files Modified**: `tests/unit/execution/test_dry_run_integration.py`
    - **Dependencies**: All implementation tasks (1.1, 1.2, 1.3, 3.1, 3.2, 5.1, 5.2, 7.1, 7.2, 7.3, 7.4) must be complete
    - **Testing Criteria**: `pytest tests/unit/execution/test_dry_run_integration.py -v`
    - **Estimated Complexity**: High

  - [x] 9.3 Create `config/config_dry_run.yaml.example` template file
    - Create a template config file at `config/config_dry_run.yaml.example` with the same structure as `config/config.yaml` but with dry-run-specific values pre-filled: `trading_mode: "dry_run"`, `client_id_dry_run: 3`, `storage.live_state_db: "./data/dry_run_state.sqlite"`, `storage.audit_db: "./data/dry_run_audit.sqlite"`, `storage.log_dir: "./logs/dry_run"`.
    - Include YAML comments explaining: (a) this is a template — copy to `config_dry_run.yaml` before use, (b) storage paths MUST differ from live/paper or startup will fail with `ConfigurationError`, (c) all other config sections can be identical to the live config.
    - _Requirements: 2.1, NFR-5_
    - **Files Modified**: `config/config_dry_run.yaml.example`
    - **Dependencies**: None
    - **Testing Criteria**: File exists, valid YAML syntax
    - **Estimated Complexity**: Low

- [x] 10. Verify Layer 4
  - Ensure all checks pass: `ruff check src/execution/ src/gateway/ src/core/config.py` (zero violations), `ruff format --check src/execution/ src/gateway/ src/core/config.py` (all formatted), `lint-imports` (all contracts pass), `pytest tests/unit/execution/ tests/unit/gateway/ tests/unit/core/test_config.py -x --tb=short` (zero regressions).

- [x] 11. Layer 5 — Final verification and full coverage check
  - [x] 11.1 Run full project test suite
    - `pytest tests/ -x --tb=short` — zero regressions from existing tests across the entire project.
    - _Requirements: NFR-2_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: Zero failures
    - **Estimated Complexity**: Low

  - [x] 11.2 Run ruff lint and format checks
    - `ruff check src/core/config.py src/execution/execution.py src/execution/risk.py src/execution/state.py src/gateway/gateway.py` — zero violations.
    - `ruff format --check src/core/ src/execution/ src/gateway/` — all formatted.
    - _Requirements: NFR-2_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: Zero violations
    - **Estimated Complexity**: Low

  - [x] 11.3 Run lint-imports
    - `lint-imports` — all import-linter contracts pass. No cross-contamination between `src/execution/` and `src/backtest/`, or `src/gateway/` and `src/execution/`.
    - _Requirements: NFR-2_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: All contracts pass
    - **Estimated Complexity**: Low

  - [x] 11.4 Verify 100% line coverage on modified critical paths
    - `pytest --cov=src/execution/execution --cov=src/execution/risk --cov-report=term-missing tests/unit/execution/ -x` — verify 100% line coverage on the dry run branches added by this feature in `src/execution/execution.py` and `src/execution/risk.py`.
    - Per `tech_constraints.md` §5: the live order path (gateway → execution → risk → order) requires 100% coverage. The dry run branches are part of this critical path.
    - Additionally, add a timing assertion to one integration test in `test_dry_run_integration.py`: measure `time.perf_counter_ns()` around the `_simulate_dry_run_fill()` call path (from after Step 12 write-ahead audit to OrderResult return). Assert the elapsed time is under 5ms (generous margin over NFR-1's 1ms target, accounting for test environment SQLite variance). This provides a regression guard against future performance degradation in the simulated fill path.
    - _Requirements: NFR-6_
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: 100% line coverage on new code
    - **Estimated Complexity**: Low

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints (tasks 2, 4, 6, 8, 10) ensure incremental validation between layers
- Property tests validate all 14 correctness properties from the design document: P1–P14
- Unit tests validate specific examples and edge cases
- All tests use `tmp_path` fixtures for SQLite databases and lockfile directories — no test writes to the project's `.kiro/`, `data/`, or `logs/` directories
- This feature modifies 5 existing files and creates NO new modules, NO new classes, and NO new abstractions (anti-overengineering compliance per design.md §Anti-Overengineering)
- All changes are conditional branches (`if self._is_dry_run:`) on existing classes — the primary code path for live and paper modes is untouched
- The existing `_validate_client_ids_differ` validator on `IBKRConfig` is **replaced** by `_validate_client_ids_distinct` (pairwise check across all three IDs). The old method is removed entirely.
- `active_client_id` is a computed property, not a stored field — it delegates to the correct client_id based on `trading_mode` and avoids duplication in the frozen model
- The primary gate is in `ExecutionManager.submit_signal()` (Layer 3). The gateway `_ORDER_MUTATING_METHODS` block (Layer 1) is defense-in-depth — it catches any code path that bypasses `submit_signal()` (such as `liquidate_all()` during manual lockfile kill switch activation)
- Dashboard requirements (Req 6) are forward-compatible declarations — Feature 6.2 has not been built yet. The `GET /health` endpoint will read `config.ibkr.trading_mode` to determine banner rendering. No dashboard code is produced by this feature.
- Signal pipeline fidelity (Req 8) and boot sequence (Req 9) are satisfied by running existing code paths unchanged — the dry run gate intervenes only at the transmission boundary, after all upstream processing completes identically to live/paper
- `_simulate_dry_run_fill()` uses the same `on_fill()` path as real fills — this ensures delta-based execution, PnL tracking, and strategy lifecycle all function correctly with simulated data
- Gate 10 (rate limiter) already runs in advisory-only mode in the existing code — no change needed for dry run. Rate limiter tokens are only consumed by `gateway.place_order()` → `_acquire_rate_limit()`, which is never reached in dry run
- The lockfile path derivation `Path(".kiro") / f"KILLSWITCH_{config.ibkr.trading_mode.upper()}"` already works for `"dry_run"` → `.kiro/KILLSWITCH_DRY_RUN` — no change needed in `live.py` or `KillSwitchMonitor._create_lockfile()`

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.3"] },
    { "id": 1, "tasks": ["1.2", "3.1", "5.1", "7.1"] },
    { "id": 2, "tasks": ["1.4", "1.5", "3.2", "5.2", "7.2"] },
    { "id": 3, "tasks": ["3.3", "3.4", "5.3", "5.4", "7.3"] },
    { "id": 4, "tasks": ["7.4"] },
    { "id": 5, "tasks": ["7.5", "7.6", "9.1"] },
    { "id": 6, "tasks": ["9.2", "9.3"] },
    { "id": 7, "tasks": ["11.1", "11.2", "11.3", "11.4"] }
  ]
}
```
