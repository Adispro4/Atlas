# Design Document — Feature 9.1: Dry Run Mode

## Overview

Dry run mode introduces a third `trading_mode` value (`"dry_run"`) that executes the full signal-to-order pipeline against real market data but replaces the gateway transmission step with an immediate simulated fill. The design intervenes at exactly four points in the existing architecture:

1. **Configuration boundary** — extend `IBKRConfig.trading_mode` Literal, add `client_id_dry_run`, add `active_client_id` property, add path contamination validation.
2. **Order transmission boundary** — in `ExecutionManager.submit_signal()`, replace Steps 13-17 (gateway submission + post-submission audit) with a simulated fill generator when `trading_mode == "dry_run"`.
3. **Kill switch / circuit breaker evaluation** — in `KillSwitchMonitor._evaluate_drawdown()` and `DailyCircuitBreaker.evaluate()`, add monitoring-only branches that log threshold breaches without activating.
4. **Gateway defense-in-depth** — in `IBKRGateway`, block order-mutating methods when `trading_mode == "dry_run"`.

Everything upstream of these four points — strategy dispatch, signal generation, risk gate evaluation (gates 1-9), order construction, bracket assembly, write-ahead audit — runs identically to live/paper mode. No new modules are created. No new classes are created. No new abstractions are introduced.

---

## Architecture

### Modified Files

| File | Change Summary |
|------|---------------|
| `src/core/config.py` | Extend `trading_mode` Literal, add `client_id_dry_run` field, add `active_client_id` property, add path contamination cross-validator |
| `src/execution/execution.py` | Add `_is_dry_run` flag, `_dry_run_perm_id_counter`, `_simulate_dry_run_fill()` method, branch in `submit_signal()` after Step 12, add `_compute_simulated_fill_price()` static method |
| `src/execution/risk.py` | Add `_is_dry_run` flag to `KillSwitchMonitor.__init__()` and `DailyCircuitBreaker.__init__()`, add monitoring-only branches in `_evaluate_drawdown()` and `evaluate()`, add `_dry_run_global_warned` / `_dry_run_daily_warned` flags |
| `src/gateway/gateway.py` | Add `_is_dry_run` flag, add guard in `_check_outbound_preconditions()` for order-mutating methods, add `_ORDER_MUTATING_METHODS` frozenset |
| `live.py` | Use `active_client_id` property for gateway client_id, pass `is_dry_run` to constructors that need it |

### No New Files

This feature modifies 5 existing files. No new modules, no new packages, no new classes.

---

## Components and Interfaces

### 1. Configuration Schema Extension (`src/core/config.py`)

#### IBKRConfig modifications

```python
class IBKRConfig(BaseModel):
    model_config = {"frozen": True}

    # ... existing fields unchanged ...
    trading_mode: Literal["live", "paper", "dry_run"] = "paper"  # Extended
    client_id_dry_run: int = Field(default=3, ge=0)              # New

    @property
    def active_client_id(self) -> int:
        """Return the client_id for the current trading_mode."""
        if self.trading_mode == "dry_run":
            return self.client_id_dry_run
        if self.trading_mode == "paper":
            return self.client_id_paper
        return self.client_id_live

    @model_validator(mode="after")
    def _validate_client_ids_distinct(self) -> "IBKRConfig":
        """Ensure all three client IDs are pairwise distinct."""
        ids = {
            "client_id_live": self.client_id_live,
            "client_id_paper": self.client_id_paper,
            "client_id_dry_run": self.client_id_dry_run,
        }
        seen: dict[int, str] = {}
        for name, val in ids.items():
            if val in seen:
                msg = (
                    f"{name} ({val}) conflicts with {seen[val]} ({val}) — "
                    f"dual/tri-process isolation requires distinct client IDs"
                )
                raise ValueError(msg)
            seen[val] = name
        return self
```

**Note on existing `_validate_client_ids_differ`**: The current validator checks only `client_id_live != client_id_paper`. The new `_validate_client_ids_distinct` replaces it with a pairwise-uniqueness check across all three IDs. The old validator is removed (not left as dead code).

**Verified against real code** (`src/core/config.py` lines 53-72): Current `IBKRConfig` has `trading_mode: Literal["live", "paper"] = "paper"`, `client_id_live: int = Field(default=1, ge=0)`, `client_id_paper: int = Field(default=2, ge=0)`, and `_validate_client_ids_differ` checking only the pair. The extension is additive — existing configs with `"live"` or `"paper"` continue to validate.

#### SystemConfig path contamination validator

```python
class SystemConfig(BaseModel):
    # ... existing fields unchanged ...

    @model_validator(mode="after")
    def _validate_dry_run_path_isolation(self) -> "SystemConfig":
        """Reject dry_run configs whose storage paths match live/paper defaults."""
        if self.ibkr.trading_mode != "dry_run":
            return self
        # Resolved paths for this config
        state_path = Path(self.storage.live_state_db).resolve()
        audit_path = Path(self.storage.audit_db).resolve()
        # Default paths that a live or paper config would use
        default_state = Path("./data/live_state.sqlite").resolve()
        default_audit = Path("./data/audit.sqlite").resolve()
        if state_path == default_state:
            raise ConfigurationError(
                f"Dry run storage.live_state_db resolves to the live/paper default path "
                f"({default_state}). Use a distinct path (e.g., ./data/dry_run_state.sqlite) "
                f"to prevent data contamination."
            )
        if audit_path == default_audit:
            raise ConfigurationError(
                f"Dry run storage.audit_db resolves to the live/paper default path "
                f"({default_audit}). Use a distinct path (e.g., ./data/dry_run_audit.sqlite) "
                f"to prevent data contamination."
            )
        return self
```

**Design decision**: The path contamination check compares resolved absolute paths against the project-default `./data/live_state.sqlite` and `./data/audit.sqlite`. This catches the common mistake of changing `trading_mode` without updating storage paths. It does NOT prevent two distinct dry_run configs from accidentally sharing the same custom path — that's an operator responsibility.

### 2. Order Transmission Gate (`src/execution/execution.py`)

#### ExecutionManager modifications

**New instance attributes** (set in `__init__`):

```python
# Dry run state (Feature 9.1)
self._is_dry_run: bool = context.config.ibkr.trading_mode == "dry_run"
self._dry_run_perm_id_counter: int = 0  # Decrements from 0; first synthetic perm_id is -1
self._dry_run_slippage_bps: int = context.config.backtest.default_slippage_bps
```

**Verified against real code** (`src/execution/execution.py` lines 573-625): The `__init__` accepts `context: LiveContext` as the first parameter. `context.config` is `SystemConfig` (frozen). `context.config.ibkr.trading_mode` is the current `Literal["live", "paper"]` that becomes `Literal["live", "paper", "dry_run"]`. `context.config.backtest.default_slippage_bps` is `int` (default 2, `ge=0`).

**New static method**:

```python
@staticmethod
def _compute_simulated_fill_price(
    base_price: Decimal,
    action: str,
    slippage_bps: int,
) -> Decimal:
    """Compute fill price with slippage for dry run simulation.

    Parameters
    ----------
    base_price : Decimal
        The reference price (limit_price for LMT, last_price for MKT/STP).
    action : str
        ``"BUY"`` or ``"SELL"``.
    slippage_bps : int
        Slippage in basis points (from ``backtest.default_slippage_bps``).

    Returns
    -------
    Decimal
        The slippage-adjusted fill price.

    Raises
    ------
    ValueError
        If the computed price is non-positive.
    """
    slippage_factor = Decimal(str(slippage_bps)) / Decimal("10000")
    if action == "BUY":
        fill_price = base_price * (Decimal("1") + slippage_factor)
    else:
        fill_price = base_price * (Decimal("1") - slippage_factor)

    if fill_price <= Decimal("0"):
        msg = (
            f"Simulated fill price non-positive: base_price={base_price}, "
            f"slippage_bps={slippage_bps}, action={action}, computed={fill_price}"
        )
        raise ValueError(msg)

    return fill_price
```

**New instance method**:

```python
async def _simulate_dry_run_fill(
    self,
    *,
    orders: list[tuple[int, Any, Any]],
    parent_id: int,
    strategy_name: str,
    symbol: str,
    action: str,
    final_qty: Decimal,
    limit_price: Decimal,
    last_price: Decimal,
    gate_result: GateResult,
    timeframe: str,
    sec_type: str,
) -> OrderResult:
    """Generate a simulated fill for dry run mode.

    Replaces Steps 13-17 of submit_signal() when is_dry_run is True.
    Steps:
      1. Determine base price (limit_price for LMT, last_price for MKT/STP).
      2. Compute fill price with slippage via _compute_simulated_fill_price().
      3. Allocate synthetic perm_id (monotonically decrementing from -1).
      4. Update parent order audit row to DRY_RUN_FILLED.
      5. Update bracket child audit rows to DRY_RUN_CANCELLED.
      6. Update virtual ledger via on_fill().
      7. Persist fill to state DB via _persist_fill_if_available().
      8. Fire strategy on_fill() callback with source="dry_run_simulated".
      9. Return OrderResult(status="submitted").
    """
```

**Intervention point in `submit_signal()`**: After Step 12 (write-ahead audit), before Step 13 (kill switch re-check):

```python
        # ── Step 12: Write-ahead audit ───────────────────────────────
        # ... existing code unchanged ...

        # ── DRY RUN GATE: simulate fill instead of gateway submission ─
        if self._is_dry_run:
            return await self._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name=strategy_name,
                symbol=symbol,
                action=action,
                final_qty=final_qty,
                limit_price=limit_price_decimal,
                last_price=last_price_decimal,
                gate_result=gate_result,
                timeframe=timeframe,
                sec_type=resolved_sec_type,
            )

        # ── Step 13: Re-check kill switch ────────────────────────────
        # ... existing Steps 13-17 unchanged ...
```

**Verified against real code** (`src/execution/execution.py` lines 1066-1135): Step 12 ends with the `except sqlite3.Error` block returning `OrderResult(status="audit_write_failed")`. Step 13 starts with `if self._kill_switch_event.is_set()`. The dry run gate inserts between these two — after the audit commit succeeds, before any gateway call is attempted.

#### Gate 10 Advisory Mode

The `RiskGate.evaluate()` method's Gate 10 already produces only a log WARNING and always passes — it never rejects or blocks. The current behavior is:

```python
        # ── Gate 10: Rate limiter advisory ──────────────────────────
        if self._rate_limiter is not None:
            pending = getattr(self._rate_limiter, "pending_count", 0)
            if pending >= self._rate_limiter_queue_depth_threshold:
                logger.warning(...)
            # Gate 10 always passes — advisory only
```

**Verified against real code** (`src/execution/risk.py` lines 637-649): Gate 10 never calls `rate_limiter.acquire()` — it only reads `pending_count`. The rate limiter token consumption happens later in `gateway.place_order()` → `_acquire_rate_limit()`. Since dry run never reaches `gateway.place_order()`, no tokens are consumed. No code change is needed for Gate 10.

### 3. Kill Switch Monitoring-Only Mode (`src/execution/risk.py`)

#### KillSwitchMonitor modifications

**New instance attribute** (set in `__init__`):

```python
self._is_dry_run: bool = config.ibkr.trading_mode == "dry_run"
self._dry_run_global_warned: bool = False  # Once-per-transition guard
```

**New parameter in `__init__`**: None needed — `config` is already injected and has `ibkr.trading_mode`.

**Modified `_evaluate_drawdown()`** — Steps 4 and 5 get dry run branches:

```python
        # ── Step 4: Gap scenario (first RTH check) ──────────────────
        if not self._first_rth_check_done:
            self._first_rth_check_done = True
            if drawdown_pct >= self._max_drawdown_pct:
                if self._is_dry_run:
                    if not self._dry_run_global_warned:
                        self._dry_run_global_warned = True
                        logger.warning(
                            "DRY RUN: Gap scenario WOULD have triggered — "
                            "HWM=%s, equity=%s, drawdown=%.2f%%, threshold=%.2f%%, action=%s",
                            self._hwm, current_equity, drawdown_pct,
                            self._max_drawdown_pct, self._gap_scenario_action,
                            extra=_DOMAIN,
                        )
                        self._state_persistence.write_risk_event(
                            strategy_name="*", symbol="*",
                            event_type="dry_run_would_trigger",
                            reason=(
                                f"trigger_source=gap_scenario, "
                                f"equity={current_equity}, hwm={self._hwm}, "
                                f"drawdown_pct={drawdown_pct}, threshold={self._max_drawdown_pct}"
                            ),
                            severity="WARNING",
                        )
                    return  # Do NOT activate
                # ... existing live/paper gap scenario code unchanged ...

        # ── Step 5: Normal drawdown threshold check ──────────────────
        if drawdown_pct >= self._max_drawdown_pct:
            if self._is_dry_run:
                if not self._dry_run_global_warned:
                    self._dry_run_global_warned = True
                    logger.warning(
                        "DRY RUN: Kill switch WOULD have triggered — "
                        "HWM=%s, equity=%s, drawdown=%.2f%%, threshold=%.2f%%",
                        self._hwm, current_equity, drawdown_pct,
                        self._max_drawdown_pct,
                        extra=_DOMAIN,
                    )
                    self._state_persistence.write_risk_event(
                        strategy_name="*", symbol="*",
                        event_type="dry_run_would_trigger",
                        reason=(
                            f"trigger_source=global_drawdown, "
                            f"equity={current_equity}, hwm={self._hwm}, "
                            f"drawdown_pct={drawdown_pct}, threshold={self._max_drawdown_pct}"
                        ),
                        severity="WARNING",
                    )
                return  # Do NOT activate
            # ... existing live/paper drawdown code unchanged ...
```

**Once-per-transition reset**: When equity recovers below the threshold, the `_dry_run_global_warned` flag resets:

```python
        # After Step 5 (drawdown below threshold):
        if self._is_dry_run and drawdown_pct < self._max_drawdown_pct:
            self._dry_run_global_warned = False  # Allow re-emission on next breach
```

**Modified `_activate()`** — Dry run manual lockfile path:

```python
    async def _activate(self, trigger_source: str) -> None:
        if self._is_dry_run and trigger_source.startswith("trigger_"):
            # Manual lockfile trigger — skip Steps 2-3 (no real positions to liquidate)
            import sys as _sys

            self._kill_switch_event.set()
            logger.critical(
                "Kill switch ACTIVATED (dry run, manual lockfile): trigger_source=%s",
                trigger_source, extra=_DOMAIN,
            )
            # Step 4: Persist state (best-effort)
            try:
                self._state_persistence.write_risk_event(
                    strategy_name="*", symbol="*",
                    event_type="kill_switch_activation",
                    reason=f"Kill switch activated (dry run): trigger_source={trigger_source}",
                    severity="CRITICAL",
                )
            except Exception:
                logger.critical("Dry run kill switch: state persistence failed", exc_info=True, extra=_DOMAIN)
            # Step 6: sys.exit(1) — lockfile already exists (the trigger itself IS the lockfile)
            _sys.exit(1)
        # ... existing live/paper _activate() code unchanged for drawdown triggers ...
        # (drawdown triggers never reach _activate() in dry run due to monitoring-only guard)
```

**Verified against real code** (`src/execution/risk.py` lines 706-770, 778-880): `_evaluate_drawdown()` has 6 steps. Steps 4 and 5 call `await self._activate(...)`. The dry run branches must come BEFORE these `_activate()` calls. The `_activate()` method has 6 steps — dry run lockfile path needs Steps 2-3 (global cancel + liquidation) skipped since no real orders exist.

#### DailyCircuitBreaker modifications

**New instance attribute** (set in `__init__`):

```python
self._is_dry_run: bool = config.ibkr.trading_mode == "dry_run"
self._dry_run_daily_warned: bool = False  # Once-per-session guard
```

**Modified `evaluate()`** — monitoring-only branch inside the `loss >= daily_loss_limit` block:

```python
        if loss >= self._state.daily_loss_limit:
            if self._is_dry_run:
                if not self._dry_run_daily_warned:
                    self._dry_run_daily_warned = True
                    logger.warning(
                        "DRY RUN: Daily circuit breaker WOULD have triggered — "
                        "session_start=%s, equity=%s, loss=%s, limit=%s",
                        self._state.session_start_equity, current_equity,
                        loss, self._state.daily_loss_limit,
                        extra=_DOMAIN,
                    )
                    if self._state_persistence is not None:
                        try:
                            self._state_persistence.write_risk_event(
                                strategy_name="*", symbol="*",
                                event_type="dry_run_would_trigger",
                                reason=(
                                    f"trigger_source=daily_loss, "
                                    f"equity={current_equity}, "
                                    f"session_start={self._state.session_start_equity}, "
                                    f"loss={loss}, limit={self._state.daily_loss_limit}"
                                ),
                                severity="WARNING",
                            )
                        except Exception:
                            logger.warning("Dry run daily breaker: risk event write failed",
                                           exc_info=True, extra=_DOMAIN)
                return False  # Do NOT set _daily_halt_active, do NOT cancel orders
            # ... existing live/paper halt code unchanged ...
```

**Session reset clears the daily warning flag** — in `try_session_reset()`:

```python
        self._dry_run_daily_warned = False  # Reset per-session warning flag
```

**Verified against real code** (`src/execution/risk.py` lines 381-485): `evaluate()` sets `_daily_halt_active = True`, writes risk event, sends Telegram, and cancels non-bracket orders. All of these are skipped in dry run mode — only the WARNING log and risk_event write occur.

### 4. Gateway Defense-in-Depth (`src/gateway/gateway.py`)

#### IBKRGateway modifications

**New instance attribute** (set in `__init__`):

```python
self._is_dry_run: bool = self._config.ibkr.trading_mode == "dry_run"
```

**New constant**:

```python
_ORDER_MUTATING_METHODS: frozenset[str] = frozenset({
    "place_order",
    "cancel_order",
    "request_global_cancel",
    "place_emergency_order",
    "request_emergency_global_cancel",
})
"""Methods blocked in dry_run mode. All other gateway methods (market data,
positions, contract details, connection management) remain permitted."""
```

**Modified `_check_outbound_preconditions()`**:

```python
    def _check_outbound_preconditions(self, method_name: str) -> None:
        """Shared guard for all outbound calls."""
        if self._connection_state != ConnectionState.CONNECTED:
            msg = f"Cannot call {method_name}: state is {self._connection_state.value} (must be CONNECTED)"
            raise IBKRConnectionError(message=msg)

        # Dry run gate: block order-mutating methods (Req 7.5)
        if self._is_dry_run and method_name in _ORDER_MUTATING_METHODS:
            logger.warning(
                "DRY RUN: blocked %s — no order transmission in dry_run mode",
                method_name,
                extra=_DOMAIN,
            )
            raise IBKRConnectionError(
                message=f"Cannot call {method_name}: blocked in dry_run mode (no order transmission)"
            )

        if self._kill_switch_event is not None and self._kill_switch_event.is_set():
            msg = f"Cannot call {method_name}: kill switch is active"
            raise IBKRConnectionError(message=msg)
```

**Similarly for `_check_emergency_preconditions()`**:

```python
    def _check_emergency_preconditions(self, method_name: str) -> None:
        if self._connection_state != ConnectionState.CONNECTED:
            msg = f"Cannot call {method_name}: state is {self._connection_state.value} (must be CONNECTED)"
            raise IBKRConnectionError(message=msg)

        # Dry run gate: block emergency methods too (defense-in-depth)
        if self._is_dry_run and method_name in _ORDER_MUTATING_METHODS:
            logger.warning(
                "DRY RUN: blocked %s — no order transmission in dry_run mode",
                method_name,
                extra=_DOMAIN,
            )
            raise IBKRConnectionError(
                message=f"Cannot call {method_name}: blocked in dry_run mode (no order transmission)"
            )
```

**Verified against real code** (`src/gateway/gateway.py` lines 1289-1296, 1327-1337): Both precondition methods are simple guards. The dry run check inserts between the connection state check and the kill switch check. The order of checks matters: connection state first (can't call anything if disconnected), then dry run gate (block orders even if connected), then kill switch (block non-emergency calls if kill switch active).

**Design decision**: The gateway block is defense-in-depth. The primary gate is in `ExecutionManager.submit_signal()` (which never reaches `place_order()` in dry run). The gateway block catches any code path that bypasses `submit_signal()` — such as `liquidate_all()` during manual lockfile kill switch activation. In that scenario, the gateway block prevents emergency orders from transmitting, which is correct since no real positions exist in dry run.

### 5. Entry Point Wiring (`live.py`)

**Modified client_id derivation** (line ~174):

```python
# Before (Feature 4.1):
self._client_id: int = ibkr.client_id_live if ibkr.trading_mode == "live" else ibkr.client_id_paper

# After (Feature 9.1):
self._client_id: int = ibkr.active_client_id
```

**Verified against real code** (`src/gateway/gateway.py` line 262): The `IBKRGateway.__init__()` derives `self._client_id` from `self._config.ibkr`. The property `active_client_id` replaces the ternary. No `live.py` change is needed here — the change is in `gateway.py.__init__()`.

**Verified against real code** (`live.py` lines 214-216): The lockfile path derivation `Path(".kiro") / f"KILLSWITCH_{config.ibkr.trading_mode.upper()}"` already works for `"dry_run"` → `.kiro/KILLSWITCH_DRY_RUN`. No change needed.

---

## Data Models

### Existing Models — No Changes

- `SignalOutput` (`src/strategy/models.py`) — unchanged, mode-agnostic
- `GateResult` (`src/execution/risk.py`) — unchanged, mode-agnostic
- `OrderResult` (`src/execution/execution.py`) — unchanged, the `status` field already accepts arbitrary strings; `"submitted"` is used for dry run fills (the fill is immediate so the caller gets a success status)
- `VirtualPosition` (`src/execution/execution.py`) — unchanged, receives simulated fills via the same `on_fill()` path
- `CircuitBreakerState` (`src/execution/risk.py`) — unchanged, dry run reads the state for threshold evaluation but never sets `triggered=True`

### `risk_events` Table — New `event_type` Value

The existing `StatePersistence.write_risk_event()` method (verified at `src/execution/state.py` lines 1285-1340) validates `event_type` against `_VALID_EVENT_TYPES`. A new value must be added:

```python
_VALID_EVENT_TYPES: frozenset[str] = frozenset({
    "daily_circuit_breaker_activation",
    "drift_escalation",
    "dry_run_would_trigger",      # NEW — Feature 9.1
    "graceful_pause",
    "graceful_shutdown",
    "ibkr_rejection",
    "kill_switch_activation",
    "portfolio_risk_rejection",
    "portfolio_risk_truncation",
    "risk_gate_rejection",
})
```

### `order_audit` Table — New Status Values

The existing `_map_ibapi_status()` function (verified at `src/execution/execution.py` lines 1645-1660) maps ibapi statuses. The dry run statuses `DRY_RUN_FILLED` and `DRY_RUN_CANCELLED` are written directly by `_simulate_dry_run_fill()` via SQL UPDATE — they do not pass through `_map_ibapi_status()` and do not need to be added there.

No DDL changes are required — the `status TEXT NOT NULL` column accepts arbitrary strings.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Client ID pairwise uniqueness

*For any* triple of non-negative integers `(client_id_live, client_id_paper, client_id_dry_run)`, `IBKRConfig` validation succeeds if and only if all three values are pairwise distinct.

**Validates: Requirements 1.4, 2.6**

### Property 2: Active client ID routing

*For any* valid `IBKRConfig` instance, `active_client_id` returns `client_id_dry_run` when `trading_mode == "dry_run"`, `client_id_paper` when `trading_mode == "paper"`, and `client_id_live` when `trading_mode == "live"`.

**Validates: Requirements 1.5, 2.2**

### Property 3: No gateway transmission in dry run

*For any* valid signal that passes all 10 risk gates while `trading_mode == "dry_run"`, the `gateway.place_order()` method is never called, AND the resulting `OrderResult.status` is `"submitted"`.

**Validates: Requirements 3.4, 7.5**

### Property 4: Risk gate parity across modes

*For any* valid signal input and identical `SystemConfig` (differing only in `trading_mode`), risk gates 1-9 produce identical `GateResult` outcomes (same `outcome`, same `gate_number`, same `rejection_reason`, same `final_quantity`) in dry run mode versus live/paper mode.

**Validates: Requirements 3.1, 8.4**

### Property 5: Simulated fill price computation

*For any* positive `base_price` (Decimal) and non-negative `slippage_bps` (int) where the computed result is positive, the simulated fill price equals `base_price * (1 + slippage_bps/10000)` for BUY and `base_price * (1 - slippage_bps/10000)` for SELL. All intermediate and final values are `decimal.Decimal`.

**Validates: Requirements 4.1, 4.2, 4.9**

### Property 6: Simulated fill round-trip

*For any* signal that passes all risk gates in dry run mode, the virtual ledger position after the simulated fill reflects the expected delta: `new_quantity == old_quantity + signed_delta`, where `signed_delta` is the post-truncation quantity signed by direction.

**Validates: Requirements 3.5, 3.8, 4.3**

### Property 7: Dry run audit lifecycle

*For any* signal that passes all risk gates in dry run mode, the parent order's `order_audit` row transitions from `PENDING_SUBMIT` to `DRY_RUN_FILLED`, AND every bracket child order's row transitions from `PENDING_SUBMIT` to `DRY_RUN_CANCELLED`, AND all transitions occur within a single database transaction.

**Validates: Requirements 3.7, 4.7, 4.8**

### Property 8: Synthetic perm_id monotonicity

*For any* sequence of `N` simulated fills in a single process lifetime, the synthetic `perm_id` values are `-1, -2, -3, ..., -N` — strictly monotonically decrementing, always negative, and never repeating.

**Validates: Requirements 4.5**

### Property 9: Monitoring-only non-activation

*For any* equity sequence that breaches the global drawdown threshold or daily loss limit while `trading_mode == "dry_run"`, `kill_switch_event.is_set()` remains `False` AND `daily_circuit_breaker.is_halted` remains `False`.

**Validates: Requirements 5.3, 5.4, 5.5**

### Property 10: Would-trigger risk event persistence

*For any* threshold breach (global drawdown, daily loss, or gap scenario) in dry run mode, exactly one `risk_events` row is written with `event_type = "dry_run_would_trigger"` containing: a `trigger_source` from `{"global_drawdown", "daily_loss", "gap_scenario"}` AND non-null numeric values for equity, reference equity, breach value, and threshold.

**Validates: Requirements 5.7**

### Property 11: Once-per-transition warning emission

*For any* equity sequence in dry run mode where the global drawdown breaches the threshold, recovers below it, and re-breaches, exactly two WARNING messages are emitted (one per crossing transition). While the drawdown remains at or above the threshold, no additional warnings are emitted.

**Validates: Requirements 5.8**

### Property 12: Path contamination fail-fast

*For any* `SystemConfig` with `trading_mode == "dry_run"` where `storage.live_state_db` resolves to `./data/live_state.sqlite` OR `storage.audit_db` resolves to `./data/audit.sqlite`, a `ConfigurationError` is raised during validation.

**Validates: Requirements 2.4, 10.1**

### Property 13: Non-positive fill price rejection

*For any* `(base_price, slippage_bps, action)` where `base_price * (1 - slippage_bps/10000) <= 0` (for SELL), the simulated fill is rejected with reason `simulated_fill_price_invalid` and no ledger update occurs.

**Validates: Requirements 4.1, 4.2**

### Property 14: Gateway order method blocking

*For any* call to `place_order()`, `cancel_order()`, `request_global_cancel()`, `place_emergency_order()`, or `request_emergency_global_cancel()` while `trading_mode == "dry_run"`, the call raises `IBKRConnectionError` without transmitting to TWS, regardless of whether logging succeeds or fails.

**Validates: Requirements 7.5, 7.6**

---

## Error Handling

### Error Handling Matrix

| Error Condition | Source | Classification | Recovery Action |
|---|---|---|---|
| Simulated fill price ≤ 0 | `_compute_simulated_fill_price()` | Validation error | Reject order with `simulated_fill_price_invalid`, update audit to `REJECTED`, log ERROR |
| Audit DB write failure during simulated fill | `_simulate_dry_run_fill()` Step 4-5 | Transient | Log CRITICAL, return `audit_write_failed` OrderResult. Ledger NOT updated (write-ahead guarantee) |
| `on_fill()` callback raises during dry run | `_simulate_dry_run_fill()` Step 8 | Informational | Log WARNING, continue. Strategy callback failure never blocks the fill |
| Gateway method blocked in dry run | `_check_outbound_preconditions()` | Defense-in-depth | Raise `IBKRConnectionError`. Caller handles per existing patterns |
| Manual lockfile detected in dry run | `LockfileTrigger.wait_for_trigger()` | Operator action | Activate kill switch, skip Steps 2-3 (no real orders), persist state, `sys.exit(1)` |
| Dry run config with live/paper paths | `_validate_dry_run_path_isolation()` | Configuration error | `ConfigurationError` at startup, `sys.exit(1)` before any socket |
| `write_risk_event()` fails for would-trigger event | `_evaluate_drawdown()` dry run branch | Best-effort | Log WARNING, continue monitoring. Risk event persistence is non-critical |
| State persistence fails during simulated fill | `_persist_fill_if_available()` | Non-critical | Log CRITICAL, continue. In-memory ledger remains authoritative (existing pattern) |

---

## Testing Strategy

### PBT Applicability Assessment

Property-based testing IS applicable to this feature:
- **Pure computation**: Simulated fill price computation is a pure function with clear input/output.
- **Universal properties**: Client ID uniqueness, risk gate parity, ledger round-trips hold across all inputs.
- **Large input space**: Price values, slippage values, equity sequences are continuous.
- **Algorithms**: Threshold crossing detection, monotonic counter, path comparison.

### Property-Based Testing Configuration

- Library: **Hypothesis** (already in project dependencies)
- Minimum iterations: 100 per property test
- Each property test MUST reference its design document property via tag comment:
  ```python
  # Feature: dry-run-mode, Property 1: Client ID pairwise uniqueness
  ```

### Dual Testing Approach

**Unit tests** (specific examples, edge cases):
- Config validation with exact values (dry_run accepted, unknown rejected)
- Simulated fill for a specific signal (AAPL, BUY 100, limit $150.00, 2bps slippage → fill $150.03)
- Bracket children DRY_RUN_CANCELLED in audit after parent fill
- Manual lockfile triggers sys.exit in dry run
- Gateway blocks place_order in dry run with correct log message
- Rate limiter acquire() never called in dry run
- Expiry monitor not started for dry run fills
- EC-4: slippage_bps=20000 on $0.01 stock → rejection
- EC-6: config with default state path → ConfigurationError

**Property tests** (universal properties across random inputs):
- Property 1: Client ID uniqueness (random int triples)
- Property 2: Active client ID routing (random configs × 3 modes)
- Property 3: No gateway transmission (random valid signals)
- Property 5: Fill price computation (random prices × slippage × action)
- Property 6: Ledger round-trip (random signals → fill → position check)
- Property 8: Perm ID monotonicity (random N fills → verify sequence)
- Property 9: Monitoring-only non-activation (random equity sequences crossing threshold)
- Property 11: Once-per-transition warning (random equity sequences with crossings)
- Property 12: Path contamination (random path combinations)
- Property 13: Non-positive fill rejection (random extreme slippage × low prices)

### Test Boundary Design (§5a)

**External boundary**: `IBKRGateway` methods that transmit to TWS.

**What the mock replaces**: `gateway.place_order()`, `gateway.cancel_order()`, `gateway.request_global_cancel()` — all replaced with `AsyncMock` that asserts zero calls in dry run mode.

**Test tier classification**:

| Tier | Scope | Tests |
|------|-------|-------|
| **Unit** | Config validation, fill price computation, perm_id counter, audit status updates, monitoring-only flag logic, path contamination | All Properties 1-2, 5, 8, 11-14 |
| **Integration (mocked)** | Full submit_signal → simulated fill → ledger update chain, KillSwitchMonitor evaluation loop with monitoring-only, boot reconciliation with dry_run state DB | Properties 3-4, 6-7, 9-10 |
| **Integration (live)** | Deferred — real TWS connection + dry run mode end-to-end | `@pytest.mark.requires_tws` |

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/execution/dispatcher.py` `_dispatch_bar()` (line 891) | Signal + bar close time + last price | Method call: `execution_manager.submit_signal(strategy_name, signal, contract, last_price, bar_close_time, timeframe, rebalance_id=rebalance_id)` | `signal: SignalOutput`, `contract: EquityContract|...`, `last_price: float`, `bar_close_time: datetime`, `timeframe: str`, `rebalance_id: str|None` | ✅ Real signature matches. `strategy_type` defaults to `"single_symbol"`. |
| `src/core/config.py` `IBKRConfig` (line 53) | Trading mode | Attribute read: `config.ibkr.trading_mode` | `Literal["live", "paper"]` → extended to `Literal["live", "paper", "dry_run"]` | ✅ Current Literal confirmed. |
| `src/core/config.py` `BacktestConfig` (line 182) | Slippage BPS | Attribute read: `config.backtest.default_slippage_bps` | `int` (default 2, `ge=0`) | ✅ Confirmed field and type. |
| `src/execution/risk.py` `RiskGate.evaluate()` (line 491) | Gate evaluation result | Return value | `GateResult` frozen dataclass: `outcome: str`, `gate_number: int`, `rejection_reason: str|None`, `final_quantity: Decimal` | ✅ Confirmed exact fields and types. |
| `src/execution/state.py` `StatePersistence.write_risk_event()` (line 1285) | Risk event persistence | Method call | Keyword args: `strategy_name: str`, `symbol: str`, `event_type: str`, `reason: str`, `error_code: int|None`, `gate_number: int|None`, `severity: str|None` | ✅ Confirmed signature. `event_type` validated against `_VALID_EVENT_TYPES` frozenset. |
| `src/gateway/gateway.py` `IBKRGateway._check_outbound_preconditions()` (line 1289) | Connection state + kill switch check | Sync method | Raises `IBKRConnectionError` on failure | ✅ Confirmed exact guard logic. |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/execution/execution.py` `VirtualLedger.on_fill()` (line 422) | Simulated fill | Method call: `on_fill(strategy_name=..., symbol=..., fill_qty=Decimal, fill_price=Decimal, perm_id=int, timestamp=datetime, sec_type=str)` | Returns `VirtualPosition` (frozen dataclass). `fill_qty` is signed Decimal (positive for BUY, negative for SELL). `perm_id` is synthetic negative int. | ✅ Confirmed exact signature. `close_reason` defaults to `None`. |
| `src/execution/state.py` `StatePersistence.persist_fill()` (line 1435) | Fill persistence | Method call: `persist_fill(position, trade_time=..., side=..., fill_qty=..., fill_price=..., perm_id=..., commission=..., realized_pnl_delta=...)` | `position: VirtualPosition`, `fill_qty: Decimal`, `fill_price: Decimal`, `perm_id: int`, `commission: Decimal`, `realized_pnl_delta: Decimal` | ✅ Confirmed. `commission` defaults to `Decimal("0")`. |
| Strategy's `on_fill()` callback | Fill event notification | Method call: `strategy.on_fill(fill_event_dict)` | `dict` with keys: `order_id`, `perm_id`, `strategy_name`, `symbol`, `action`, `filled`, `remaining`, `avg_fill_price`, `last_fill_price`, `status`, `source`, `timestamp`, `sec_type` | ✅ Existing pattern from `on_order_status()` line 1318. Dry run adds `source: "dry_run_simulated"`. |
| Feature 6.2 (Dashboard) | Trading mode for banner | `GET /health` endpoint reads `config.ibkr.trading_mode` | `str` — `"dry_run"` triggers banner rendering | PLANNED — Dashboard not yet built. |
| Feature 8.4 `TheoreticalPerformanceMonitor` | Rebalance cycle tagging | `rebalance_id` passed through `submit_signal()` → written to `order_audit.rebalance_id` | `str` (UUID4 hex) or `None` | ✅ Confirmed column exists in `order_audit` DDL. Dry run orders carry the same `rebalance_id`. |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `audit.sqlite` | `order_audit` | UPDATE status → `DRY_RUN_FILLED` (parent) | Simulated fill generated |
| `audit.sqlite` | `order_audit` | UPDATE status → `DRY_RUN_CANCELLED` (children) | Simulated fill generated |
| `live_state.sqlite` | `strategy_positions` | INSERT OR REPLACE (via `persist_fill()`) | Simulated fill updates ledger |
| `live_state.sqlite` | `strategy_trades` | INSERT (via `persist_fill()`) | Simulated fill recorded |
| `live_state.sqlite` | `risk_events` | INSERT | Monitoring-only threshold breach |
| In-memory | `VirtualLedger._positions` | UPDATE via `on_fill()` | Simulated fill |
| In-memory | `ExecutionManager._dry_run_perm_id_counter` | DECREMENT | Each simulated fill |

---

## Thread Boundary Compliance

| Check | Status |
|---|---|
| Janus inbound / direct outbound | ✅ No changes to the janus bridge. All dry run modifications are in the asyncio thread. |
| No shared mutable state across threads | ✅ `_is_dry_run` is set once in `__init__` (immutable). `_dry_run_perm_id_counter` is only accessed from the asyncio thread (via `_simulate_dry_run_fill()`, called from `submit_signal()`, called from the dispatcher's asyncio task). |
| No `asyncio.Queue.put()` from ibapi thread | ✅ No new cross-thread operations introduced. |
| No `loop.call_soon_threadsafe()` except kill switch | ✅ The existing `_enqueue_kill_signal()` is unchanged. |
| Rate limiter tokens not consumed in dry run | ✅ Gateway `_acquire_rate_limit()` is never reached in dry run (submit_signal exits before gateway call). The gateway guard blocks any bypass path. |

---

## Database/Ledger Schemas

### No DDL Changes

All tables already exist with TEXT status columns that accept arbitrary values. The new status values `DRY_RUN_FILLED` and `DRY_RUN_CANCELLED` are string literals written via SQL UPDATE. The new `event_type` value `dry_run_would_trigger` is added to the Python-side validation set `_VALID_EVENT_TYPES` in `src/execution/state.py`.

No `ALTER TABLE` statements. No new tables. No schema migration.

---

## Configuration Schema

### New config.yaml keys

```yaml
ibkr:
  # ... existing keys unchanged ...
  trading_mode: "dry_run"     # Extended: "live" | "paper" | "dry_run"
  client_id_dry_run: 3        # New: TWS client ID for dry run process (default: 3, ge=0)
```

### Example dry run config file (`config/config_dry_run.yaml`)

```yaml
ibkr:
  host: "127.0.0.1"
  port: 7497
  trading_mode: "dry_run"
  client_id_dry_run: 3
  # client_id_live and client_id_paper keep defaults (1, 2) — all three distinct

storage:
  live_state_db: "./data/dry_run_state.sqlite"   # MUST differ from live/paper
  audit_db: "./data/dry_run_audit.sqlite"         # MUST differ from live/paper
  log_dir: "./logs/dry_run"                        # Recommended: separate log dir

# All other sections (risk, capital, strategy, execution, etc.) can be
# identical to the live/paper config — dry run runs the same pipeline.
```

---

## Timeline & Data Integrity Verification Checklist

| Check | Rule | Status |
|---|---|---|
| ☑ Closed Bars Only | Strategies receive ONLY completely closed bars. | ✅ PASS — No change. Dispatcher delivers bars identically in dry run. |
| ☑ 1-Minute Atomic Baseline | Configurable base bar interval with cascading fold. | ✅ PASS — No change. Aggregation pipeline is mode-agnostic. |
| ☑ UTC Normalization | All timestamps normalized to UTC at ingestion boundary. | ✅ PASS — No change. Simulated fill timestamps use `datetime.now(UTC)`. |
| ☑ Contiguous Index | No gaps in DataFrame index. | ✅ PASS — No change. Bar delivery is mode-agnostic. |
| ☑ Parquet Filename Metadata | Historical files use canonical naming. | ✅ N/A — Dry run does not write to Parquet. Historical data is read-only and shared across processes. |
| ☑ Cross-Timeframe Verification | Aggregated bars verified against constituents. | ✅ PASS — No change. Verification runs in the aggregation pipeline. |
| ☑ Staleness Guard | 2× base interval threshold. | ✅ PASS — No change. Staleness detection is mode-agnostic. |

## Risk & Execution Safety Verification Checklist

| Check | Rule | Status |
|---|---|---|
| ☑ Janus Inbound / Direct Outbound | Broker data via janus. Outbound calls direct from asyncio. | ✅ PASS — No change to janus bridge. |
| ☑ 3-Policy Order Lifecycle | Configurable TIF: market_close, indefinite, time_bound. | ✅ PASS — Order construction uses the same TIF policy. Expiry monitor is NOT started for dry run fills (fill is immediate, `remaining_qty == 0`). |
| ☑ GTC Bracket Children | Bracket children always `tif="GTC"`. | ✅ PASS — Bracket construction is identical. Children are constructed and audited, then immediately marked `DRY_RUN_CANCELLED`. |
| ☑ 10-Gate Risk Matrix | All orders through 10-gate flow. | ✅ PASS — All 10 gates run. Gate 10 advisory-only (no token consumption). |
| ☑ Signal Freshness Windows | Stale signals rejected. | ✅ PASS — No change. Dispatcher applies freshness check before `submit_signal()`. |
| ☑ No-Fly Zone (Close) | Intraday entries blocked 15:55-16:00 ET. | ✅ PASS — No change. Risk gate and dispatcher enforce no-fly zone. |
| ☑ Daily Strategy Wake | Daily strategies wake at 15:50 ET. | ✅ PASS — No change. Dispatcher handles daily wake scheduling. |
| ☑ Write-Ahead Order Audit | Order ID persisted BEFORE transmission. | ✅ PASS — Write-ahead audit (Step 12) runs before the dry run gate. `PENDING_SUBMIT` is written to disk before the simulated fill is generated. |
| ☑ PermId Tracking | Post-submission references use PermId. | ✅ PASS with modification — Synthetic `perm_id` (negative int) is used. All downstream consumers (ledger, state persistence, audit) receive the synthetic perm_id. No collision with real positive IBKR perm_ids. |
| ☑ Decimal Money Path | All PnL/drawdown/capital use `decimal.Decimal`. | ✅ PASS — Simulated fill price computed as `Decimal`. `VirtualLedger.on_fill()` receives `Decimal` fill_qty and fill_price. HWM tracking, drawdown computation, daily loss evaluation all use `Decimal` in monitoring-only mode. |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring)
- Maximum concurrent strategies: 10 (same scalability principle applies)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code without `sys.platform` guards.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency (no Celery, no RabbitMQ, no distributed queues)
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications (no PagerDuty, no Opsgenie, no multi-channel orchestration)
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct asyncio.Queue fan-out only
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — ibapi is the sole broker interface

### Feature-Specific Anti-Overengineering Notes
- **No new module**: All changes are conditional branches in existing files. No `dry_run_engine.py`, no `simulated_fill_generator.py`, no abstraction layer.
- **No interface for fill simulation**: `_simulate_dry_run_fill()` is a private method on `ExecutionManager`, not a pluggable strategy. There is exactly one implementation.
- **No mode enumeration class**: `trading_mode` is a `Literal` string checked via `== "dry_run"`. No enum, no polymorphic dispatch.
- **No dry-run-specific config section**: Slippage comes from `backtest.default_slippage_bps` (already exists). No `dry_run:` config block.

---

## Forward-Compatibility Check (§9a)

### Features that depend on Feature 9.1

Per `spec_generation_framework.md` §9, Feature 9.1 is listed as a dependency for:

| Feature | Dependency | How this design accommodates it |
|---|---|---|
| **Feature 6.2** (FastAPI + HTMX Dashboard) | Dashboard needs to display dry run banner and mode-specific panels. | `config.ibkr.trading_mode` is readable from config at any time. The `GET /health` endpoint (DB-10) already exposes config state. Dry run fills produce standard `order_audit` rows with distinct status values (`DRY_RUN_FILLED`, `DRY_RUN_CANCELLED`) that the blotter template can style distinctly. `risk_events` rows with `event_type="dry_run_would_trigger"` are queryable for the risk panel counters. No additional interface needed from this feature — the dashboard reads from SQLite and config. |
| **Feature 9.2** (Manual Position Close Detection) | Feature 9.2 monitors `reqPositions()` during live operation. In dry run mode, `reqPositions()` returns real broker positions (which are empty for the dry run process since no orders are transmitted). | The virtual ledger contains simulated positions. `reqPositions()` returns zero positions. Feature 9.2's reconciliation logic (comparing virtual vs physical) will detect a discrepancy between virtual positions (from simulated fills) and physical zero. The design of 9.2 must handle this by treating dry run mode differently (suppress discrepancy alerts for simulated positions). This feature does NOT need to handle this — it's 9.2's responsibility. The virtual ledger, audit trail, and config mode flag are all available for 9.2 to consume. |

### No foreclose risks identified

The design adds no new abstractions, no new interfaces, and no schema changes that would constrain future features. The `_is_dry_run` boolean flag pattern is the simplest possible approach — any future feature can read `config.ibkr.trading_mode` to determine the mode.

---

## Mermaid Diagrams

### Dry Run Order Flow

```mermaid
flowchart TD
    A[Signal from Dispatcher] --> B[submit_signal Steps 1-8: Validation + Delta]
    B --> C[Step 9: Risk Gate Evaluation Gates 1-10]
    C -->|Rejected| D[Return OrderResult rejected]
    C -->|Accepted/Truncated| E[Step 10: Kill switch re-check]
    E --> F[Step 11: Construct bracket orders]
    F --> G[Step 12: Write-ahead audit PENDING_SUBMIT]
    G --> H{is_dry_run?}
    H -->|No| I[Steps 13-17: Gateway submission live/paper]
    H -->|Yes| J[_simulate_dry_run_fill]
    J --> K[Compute fill price with slippage]
    K --> L{fill_price > 0?}
    L -->|No| M[Reject: simulated_fill_price_invalid]
    L -->|Yes| N[Allocate synthetic perm_id -1, -2, ...]
    N --> O[Update audit: parent → DRY_RUN_FILLED, children → DRY_RUN_CANCELLED]
    O --> P[Update VirtualLedger via on_fill]
    P --> Q[Persist fill to state DB]
    Q --> R[Fire strategy on_fill callback]
    R --> S[Return OrderResult submitted]
```

### Kill Switch Monitoring-Only Flow

```mermaid
flowchart TD
    A[Periodic Equity Evaluation] --> B[Update HWM]
    B --> C[Compute drawdown %]
    C --> D{drawdown >= threshold?}
    D -->|No| E[Reset _dry_run_global_warned if set]
    E --> F[Delegate to Daily Circuit Breaker]
    D -->|Yes| G{is_dry_run?}
    G -->|No| H[_activate: kill switch protocol]
    G -->|Yes| I{_dry_run_global_warned?}
    I -->|Yes| J[Skip: already warned this crossing]
    I -->|No| K[Set _dry_run_global_warned = True]
    K --> L[Log WARNING: WOULD have triggered]
    L --> M[Write risk_event: dry_run_would_trigger]
    M --> N[Return: do NOT activate]
```
