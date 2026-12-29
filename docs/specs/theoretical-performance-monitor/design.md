# Design Document — Feature 8.4: Theoretical Performance Monitor

## Overview

Feature 8.4 introduces a system-wide observational monitor that records every signal/rebalance cycle and measures execution quality by comparing submitted target orders against actual broker fills. The monitor is non-blocking — all SQLite errors are caught and logged, never propagated. It adds one new module (`src/execution/theoretical_monitor.py`), one new SQLite table (`rebalance_cycles` in `live_state.sqlite`), integration hooks in three existing classes, and a CLI `execution-report` subcommand.

The design is strictly additive: the monitor receives data via explicit method calls from the dispatcher, scheduler, and execution manager, with no changes to any data flow paths when the monitor is `None`.

---

## Architecture

### New Module

**`src/execution/theoretical_monitor.py`** — Contains `TheoreticalPerformanceMonitor`, a standalone observational class.

### Integration Points (3 Existing Classes Modified)

1. **`StrategyDispatcher`** — Generates UUID4 `rebalance_id` for non-flat single-symbol signals, calls `register_cycle()` before `submit_signal()`.
2. **`UniverseRebalanceScheduler`** — Calls `register_cycle()` before `_submit_rebalance_orders()`, calls `capture_orders()` after submission completes.
3. **`ExecutionManager`** — Calls `update_fills(rebalance_id)` in `on_order_status()` after audit row update, when `rebalance_id` is non-NULL for the order.

### Table Creation

The `_DDL_REBALANCE_CYCLES` string is added to `StatePersistence._create_tables()` alongside the existing DDL statements. The monitor opens its own independent WAL-mode SQLite connection to `live_state.sqlite`.

```mermaid
flowchart TD
    subgraph Signal Path
        D[StrategyDispatcher._dispatch_bar] -->|uuid4 + register_cycle| M[TheoreticalPerformanceMonitor]
        D -->|submit_signal with rebalance_id| EM[ExecutionManager]
    end
    subgraph Rebalance Path
        US[UniverseRebalanceScheduler._run_rebalance_cycle] -->|register_cycle| M
        US -->|_submit_rebalance_orders| EM
        US -->|capture_orders_from_audit| M
    end
    subgraph Fill Path
        GW[Gateway orderStatus callback] -->|on_order_status| EM
        EM -->|update_fills| M
    end
    subgraph Finalization
        EOD[EOD Data Refresh / CLI --finalize] -->|finalize_batch / finalize_cycle_pnl| M
    end
    M -->|SQLite writes| DB[(live_state.sqlite rebalance_cycles)]
    EM -->|SQLite writes| ADB[(live_state.sqlite order_audit)]
    M -->|SELECT joins| ADB
```

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format | Verified |
|---|---|---|---|---|
| `src/execution/dispatcher.py` — `StrategyDispatcher._dispatch_bar()` Step 16 | Validated `SignalOutput` + strategy name + timeframe | Direct method call to `register_cycle()` | `SignalOutput` Pydantic model (`.model_dump_json()` returns JSON string). Fields: `signal: int`, `confidence: float`, `target_position_size: float`, `metadata: SignalMetadata` | ✅ Verified: `models.py` confirms `SignalOutput(BaseModel)` with `model_config={"strict": True}`. Step 16 currently calls `submit_signal()` without `rebalance_id` — this feature adds it. |
| `src/execution/universe_scheduler.py` — `_run_rebalance_cycle()` step 7 | `PortfolioTarget` + strategy name + `rebalance_id` (UUID4 hex) | Direct method call to `register_cycle()` | `PortfolioTarget` Pydantic model (`.model_dump_json()`). Fields: `positions: dict[str, float]`, `confidence: float`, `metadata: dict[str, object]`. `rebalance_id` generated at line 2488 via `uuid.uuid4().hex` (32 lowercase hex chars). | ✅ Verified: `models.py` confirms `PortfolioTarget(BaseModel)` with `frozen=True`. Scheduler generates `rebalance_id` before delta computation. |
| `src/execution/universe_scheduler.py` — `_submit_rebalance_orders()` | Submitted order details (symbol, action, quantity, limit_price, order_id) | Direct method call to `capture_orders()` after submission loop completes | Individual order fields extracted from `_DeltaOrder` + `SignalOutput` constructed per-order. Each order passed to `submit_signal()` with `rebalance_id`. | ✅ Verified: `_submit_rebalance_orders()` accepts `rebalance_id: str` param, constructs `SignalOutput` per delta order, calls `submit_signal()` with `rebalance_id=rebalance_id`. |
| `src/execution/execution.py` — `on_order_status()` | Order status event with fill data | Direct method call to `update_fills(rebalance_id)` after audit row update | `event: dict[str, object]` with keys: `order_id`, `status`, `filled`, `remaining`, `avg_fill_price`, `last_fill_price`, `perm_id`, `strategy_name`, `symbol`. Monitor queries `order_audit` by `rebalance_id` to get fill state. | ✅ Verified: `on_order_status()` at line 1439. Audit UPDATE at Step 2 writes `filled_qty`, `avg_fill_price`, `status` to `order_audit`. `rebalance_id` column exists in `order_audit` DDL (line 598). Monitor must SELECT from `order_audit WHERE rebalance_id = ?` to derive fills. |
| `src/execution/execution.py` — `_map_ibapi_status()` | Terminal status classification | Static function (called by monitor for status checks) | Returns uppercase strings. Terminal set: `{"FILLED", "CANCELLED", "REJECTED"}`. `CANCELLED_EXPIRED` added by expiry monitor (line 1289). Full terminal set for monitor: `{"FILLED", "CANCELLED", "CANCELLED_EXPIRED", "REJECTED"}`. | ✅ Verified: `_map_ibapi_status()` at line 2103. Maps: Filled→FILLED, Cancelled→CANCELLED, Inactive→REJECTED, ApiCancelled→CANCELLED. |
| `src/execution/state.py` — `StatePersistence.__aenter__()` | Table creation during boot | DDL string appended to creation sequence | `CREATE TABLE IF NOT EXISTS` pattern. Current tables: `strategy_positions`, `strategy_trades`, `strategy_state`, `risk_events`, `session_state` (in `_STATE_DB_DDLS` tuple at line 213). Additional tables created explicitly: `strategy_transitions`, `drift_evaluations`, `shutdown_snapshots`. | ✅ Verified: `_STATE_DB_DDLS` is a 5-element tuple. `_create_tables()` iterates it. Additional DDLs run separately. New DDL follows the same explicit pattern. |
| `src/core/precision.py` — `to_execution_decimal()` | Float→Decimal conversion | Direct function call | Signature: `to_execution_decimal(value: float \| np.floating, *, quantize: str \| None = None, epsilon: float = 1e-10) -> Decimal`. Raises `PrecisionError` on NaN/Inf. | ✅ Verified: at `src/core/precision.py`. |
| `live_state.sqlite` — `order_audit` table | Order lifecycle data for fill derivation | SQL SELECT query | Columns used: `order_id`, `rebalance_id`, `symbol`, `action`, `order_type`, `quantity`, `limit_price`, `aux_price`, `status`, `filled_qty`, `avg_fill_price`, `parent_id`. `parent_id IS NULL` filters entry orders from bracket children. | ✅ Verified: DDL at line 577. `rebalance_id TEXT` column present. `parent_id INTEGER` column present. |
| `live_state.sqlite` — `strategy_positions` table | Position data for close-price symbol detection | SQL SELECT query (finalization path only) | Columns: `strategy_name`, `symbol`, `quantity`. Used to build the union of symbols needing close prices. | ✅ Verified: DDL in `state.py` line 93. |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format | Status |
|---|---|---|---|---|
| `src/cli/research/commands.py` — `_cmd_execution_report()` | `rebalance_cycles` rows | Direct `sqlite3.connect()` in read-only mode | SQL SELECT with `?` parameterized filters. No import from `src/execution/`. | **NEW** — CLI handler created by this feature. |
| Dashboard (Feature 6.2) — Execution Quality panel | `rebalance_cycles` rows | TBD (SSE push or REST endpoint) | TBD — dashboard reads `rebalance_cycles` table. | **PLANNED — not yet implemented.** Feature 6.2 not yet built. |
| Auto-repair path (CLI `update` post-hook) | Stale cycle rows (`price_source="parquet_stale"`) | Direct SQL query after data update | Monitor method `get_stale_cycles()` + `finalize_cycle_pnl()` with fresh prices. | **NEW** — auto-repair logic created by this feature, invoked from existing CLI `update` handler. |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `live_state.sqlite` | `rebalance_cycles` | INSERT | `register_cycle()` — on non-flat signal dispatch or universe rebalance start |
| `live_state.sqlite` | `rebalance_cycles.submitted_orders_json` | UPDATE | `capture_orders()` — after order submission completes |
| `live_state.sqlite` | `rebalance_cycles.actual_fills_json`, `status` | UPDATE | `update_fills()` — after each `on_order_status()` audit update for tagged orders |
| `live_state.sqlite` | `rebalance_cycles.theoretical_pnl`, `actual_pnl`, `slippage_bps`, `end_prices_json`, `price_source`, `first_stale_at` | UPDATE | `finalize_cycle_pnl()` — EOD auto-finalize or CLI `--finalize` |
| `live_state.sqlite` | `rebalance_cycles.status` | UPDATE | `sweep_pending_cycles()` — nightly catch-up for missed transitions |

---

## Components and Interfaces

### `TheoreticalPerformanceMonitor`

```python
class TheoreticalPerformanceMonitor:
    """System-wide execution quality observer.

    Non-blocking: all SQLite errors caught, logged [ORDER.MGMT] WARNING,
    never propagated. Runs in the asyncio thread — all methods synchronous,
    completing within 5ms.

    Requirements traced: Req 1-5, 10-12, 17-18.
    """

    def __init__(self, state_db_path: Path) -> None:
        """Open own WAL-mode SQLite connection to live_state.sqlite.

        Parameters
        ----------
        state_db_path : Path
            Absolute path to live_state.sqlite. For tests: pass a tmp
            file path or use sqlite3.connect(":memory:") via a test
            helper that pre-creates the schema.
        """

    def register_cycle(
        self,
        rebalance_id: str,
        strategy_name: str,
        strategy_type: str,
        target_json: str,
    ) -> None:
        """INSERT a new pending row into rebalance_cycles.

        Parameters
        ----------
        rebalance_id : str
            UUID4 hex (32 chars). Primary key.
        strategy_name : str
            Strategy name matching [a-z][a-z0-9_]*.
        strategy_type : str
            "single_symbol" or "universe".
        target_json : str
            JSON string from SignalOutput.model_dump_json() or
            PortfolioTarget.model_dump_json().

        Req 1 AC-2, AC-3, AC-5. Req 11 AC-1.
        """

    def capture_orders(
        self,
        rebalance_id: str,
        orders: list[dict[str, object]],
    ) -> None:
        """UPDATE submitted_orders_json for a cycle.

        Parameters
        ----------
        rebalance_id : str
            Existing cycle primary key.
        orders : list[dict[str, object]]
            Each dict: {"symbol": str, "action": str, "quantity": float,
            "limit_price": float | None, "aux_price": float | None,
            "order_id": int, "parent_id": int | None}.
            limit_price is None for STP orders; aux_price is the stop
            trigger price for STP orders, None for LMT orders.

        Req 2 AC-1, AC-2, AC-3, AC-4.
        """

    def update_fills(self, rebalance_id: str) -> None:
        """Re-derive actual_fills_json from order_audit + check status transition.

        Queries order_audit WHERE rebalance_id = ? to get current fill
        state. Rebuilds actual_fills_json and evaluates whether all
        orders have reached a terminal state for status transition.

        Req 3 AC-1, AC-2, AC-3. Req 4 AC-1-6.
        """

    def sweep_pending_cycles(self) -> int:
        """Batch-evaluate all pending cycles for terminal readiness.

        Returns the count of cycles transitioned.

        Req 4 AC-5, AC-6. Req 17 AC-1-4.
        """

    def finalize_cycle_pnl(
        self,
        rebalance_id: str,
        close_prices: dict[str, float],
        price_source: str,
    ) -> None:
        """Compute and persist PnL + slippage for one cycle.

        All arithmetic in decimal.Decimal via to_execution_decimal().
        Float conversion only at SQLite storage boundary.

        Req 5 AC-1-11. Req 12 AC-1-4.
        """

    def finalize_batch(
        self,
        trading_date: str,
        close_prices: dict[str, float],
        price_source: str,
    ) -> int:
        """Finalize all pending/complete/partial cycles for a trading date.

        Parameters
        ----------
        trading_date : str
            ISO date string (YYYY-MM-DD) to filter cycles by timestamp
            date portion.
        close_prices : dict[str, float]
            Symbol → close price mapping.
        price_source : str
            One of "tws", "bar_cache", "parquet", "parquet_stale".

        Returns count of cycles finalized. Req 6 AC-1-3.
        """

    def get_stale_cycles(self) -> list[dict[str, object]]:
        """Query rebalance_cycles WHERE price_source = 'parquet_stale'.

        Returns list of dicts with rebalance_id, strategy_name,
        timestamp, submitted_orders_json (for symbol extraction),
        first_stale_at. Req 8 AC-1.
        """

    def close(self) -> None:
        """Close the monitor's SQLite connection."""
```

### Integration Hook Signatures

#### StrategyDispatcher (modified `_dispatch_bar` Step 16)

```python
# Before submit_signal, AFTER all pre-submission gates pass:
import uuid

rebalance_id = uuid.uuid4().hex

# Call monitor (if injected)
if self._theoretical_monitor is not None:
    try:
        self._theoretical_monitor.register_cycle(
            rebalance_id=rebalance_id,
            strategy_name=active.name,
            strategy_type="single_symbol",
            target_json=validated.model_dump_json(),
        )
    except Exception:
        logger.error(
            "Monitor register_cycle failed for %s — proceeding with submission",
            active.name,
            exc_info=True,
            extra={"domain": "[STRATEGY.EXEC]"},
        )

# Modified submit_signal call:
await self._execution_manager.submit_signal(
    strategy_name=active.name,
    signal=validated,
    contract=active.contract,
    last_price=last_price if last_price is not None else 0.0,
    bar_close_time=bar_close_time,
    timeframe=active.timeframe,
    rebalance_id=rebalance_id,
)
```

Constructor addition:
```python
def __init__(
    self,
    context: Any,
    feed_manager: Any,
    execution_manager: Any,
    state_persistence: Any,
    gateway: Any,
    kill_switch_event: asyncio.Event,
    capital_allocator: Any | None = None,
    notifier: Any | None = None,
    theoretical_monitor: TheoreticalPerformanceMonitor | None = None,  # NEW
) -> None:
```

#### UniverseRebalanceScheduler (modified `_run_rebalance_cycle`)

Constructor addition:
```python
def __init__(
    self,
    *,
    context: Any,
    execution_manager: Any,
    state_persistence: Any,
    capital_allocator: Any,
    parquet_store: Any,
    gateway: Any,
    kill_switch_event: asyncio.Event,
    notifier: Any = None,
    portfolio_risk_policy: Any = None,
    theoretical_monitor: TheoreticalPerformanceMonitor | None = None,  # NEW
) -> None:
```

Integration in `_run_rebalance_cycle()` — between step 7 (delta computation) and step 8 (`_submit_rebalance_orders`):

```python
# After delta_orders computed and non-empty, BEFORE submission:
if self._theoretical_monitor is not None and delta_orders:
    try:
        self._theoretical_monitor.register_cycle(
            rebalance_id=rebalance_id,
            strategy_name=name,
            strategy_type="universe",
            target_json=portfolio_target.model_dump_json(),
        )
    except Exception:
        logger.error(
            "Monitor register_cycle failed for %s — proceeding with submission",
            name,
            exc_info=True,
            extra={"domain": "[ORDER.MGMT]"},
        )
```

After `_submit_rebalance_orders()` returns:

```python
if self._theoretical_monitor is not None:
    try:
        # Build order list from order_audit for this rebalance_id
        self._theoretical_monitor.capture_orders_from_audit(rebalance_id)
    except Exception:
        logger.error(
            "Monitor capture_orders failed for %s — continuing",
            name,
            exc_info=True,
            extra={"domain": "[ORDER.MGMT]"},
        )
```

#### ExecutionManager (modified `on_order_status`)

Constructor addition:
```python
def __init__(
    self,
    context: LiveContext,
    gateway: Any,
    kill_switch_event: asyncio.Event,
    risk_gate: RiskGate,
    notifier: Any | None = None,
    state_persistence: Any | None = None,
    ledger: VirtualLedger | None = None,
    shutdown_event: asyncio.Event | None = None,
    theoretical_monitor: TheoreticalPerformanceMonitor | None = None,  # NEW
) -> None:
```

Fill tracking hook inserted after Step 2 (audit row UPDATE), before Step 3 (fill processing):

```python
# ── Step 2b: Monitor fill tracking (Feature 8.4) ────────────
if self._theoretical_monitor is not None and self._audit_db_path is not None:
    # Look up rebalance_id for this order from audit DB
    try:
        conn = self._get_audit_conn()
        try:
            row = conn.execute(
                "SELECT rebalance_id FROM order_audit WHERE order_id = ?",
                (order_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is not None and row[0] is not None:
            try:
                self._theoretical_monitor.update_fills(row[0])
            except Exception:
                logger.warning(
                    "Monitor update_fills failed for rebalance_id=%s — continuing",
                    row[0],
                    extra=_DOMAIN,
                )
    except sqlite3.Error:
        pass  # Audit DB read failure — non-blocking
```

### Order Capture Design

Two paths for `submitted_orders_json` population:

**Path A — Single-symbol strategies (via StrategyDispatcher):**
The monitor's `capture_orders_from_audit(rebalance_id)` method queries `order_audit WHERE rebalance_id = ?` to extract submitted order details. Called after `submit_signal()` returns in the dispatcher. This avoids the dispatcher needing to know internal order construction details.

**Path B — Universe strategies (via Scheduler):**
Same `capture_orders_from_audit(rebalance_id)` call after the `_submit_rebalance_orders()` loop completes. All orders for the rebalance are already tagged with the `rebalance_id` in `order_audit`.

```python
def capture_orders_from_audit(self, rebalance_id: str) -> None:
    """Derive submitted_orders_json from order_audit rows.

    Queries order_audit WHERE rebalance_id = ? and builds the
    JSON array from the persisted order data. This is the canonical
    capture path — no separate order-detail handoff needed.
    """
```

This single method replaces the earlier `capture_orders(rebalance_id, orders)` design for both paths, simplifying the integration: callers just pass the `rebalance_id`, and the monitor reads order details from the source of truth (`order_audit`).

---

## Data Models

### rebalance_cycles DDL

```sql
CREATE TABLE IF NOT EXISTS rebalance_cycles (
    rebalance_id TEXT PRIMARY KEY,
    strategy_name TEXT NOT NULL,
    strategy_type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    target_portfolio_json TEXT,
    submitted_orders_json TEXT,
    actual_fills_json TEXT,
    end_prices_json TEXT,
    theoretical_pnl REAL,
    actual_pnl REAL,
    slippage_bps REAL,
    price_source TEXT,
    first_stale_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
)
```

### Supporting Indexes

```sql
CREATE INDEX IF NOT EXISTS idx_order_audit_rebalance_id ON order_audit(rebalance_id);
```

Added by Feature 8.4 to optimize the monitor's fill-tracking and status-classification queries which join on `rebalance_id`. Created alongside the `rebalance_cycles` table in `StatePersistence.__aenter__()`.

```sql
CREATE INDEX IF NOT EXISTS idx_rebalance_cycles_status ON rebalance_cycles(status);
```

Optimizes `sweep_pending_cycles()` which queries `WHERE status = 'pending'`.

### JSON Field Schemas

**`submitted_orders_json`** — JSON array:
```json
[
  {
    "symbol": "AAPL",
    "action": "BUY",
    "quantity": 100.0,
    "limit_price": 150.25,
    "aux_price": null,
    "order_id": 1001,
    "parent_id": null
  },
  {
    "symbol": "AAPL",
    "action": "SELL",
    "quantity": 100.0,
    "limit_price": 155.00,
    "aux_price": null,
    "order_id": 1002,
    "parent_id": 1001
  },
  {
    "symbol": "AAPL",
    "action": "SELL",
    "quantity": 100.0,
    "limit_price": null,
    "aux_price": 148.00,
    "order_id": 1003,
    "parent_id": 1001
  }
]
```

- `parent_id: null` → entry order (used in PnL). `parent_id: <int>` → bracket child (excluded from PnL).
- `limit_price: null` for STP orders. `aux_price: null` for LMT orders.
- Numeric values serialized as numbers, not strings (Req 2 AC-2).

**`actual_fills_json`** — JSON array:
```json
[
  {
    "symbol": "AAPL",
    "action": "BUY",
    "filled_qty": 100.0,
    "avg_fill_price": 150.30,
    "perm_id": 98765
  }
]
```

**`end_prices_json`** — JSON dict:
```json
{"AAPL": 152.50, "MSFT": 310.00}
```

**`target_portfolio_json`** — For single-symbol, the `SignalOutput.model_dump_json()` output:
```json
{"signal": 1, "confidence": 0.85, "target_position_size": 100.0, "metadata": {"stop_loss_price": 148.0, "take_profit_price": 155.0}}
```

For universe, the `PortfolioTarget.model_dump_json()` output:
```json
{"positions": {"AAPL": 0.05, "MSFT": 0.04}, "confidence": 0.7, "metadata": {}}
```

### Terminal Status Set (Constant)

```python
_TERMINAL_STATUSES: frozenset[str] = frozenset({
    "FILLED", "CANCELLED", "CANCELLED_EXPIRED", "REJECTED",
    "BURNED", "ABORTED_KILL_SWITCH", "SUBMIT_FAILED",
})
```

Verified against `_map_ibapi_status()` (line 2103) and internal status assignments: Filled→FILLED, Cancelled→CANCELLED, Inactive→REJECTED, ApiCancelled→CANCELLED, plus `CANCELLED_EXPIRED` (expiry monitor, line 1289), `BURNED` (boot reconciliation, line 824), `ABORTED_KILL_SWITCH` (kill switch guard, line 1158), `SUBMIT_FAILED` (gateway error, line 1188).

---

## PnL Computation (Decimal Arithmetic)

### Theoretical PnL (Req 5 AC-2, AC-11)

For each **entry order** (`parent_id IS NULL`) in the cycle's `order_audit` rows:

```python
from decimal import Decimal
from src.core.precision import to_execution_decimal

theo_pnl = Decimal("0")
theo_notional = Decimal("0")

for order in entry_orders:  # WHERE parent_id IS NULL AND rebalance_id = ?
    qty = to_execution_decimal(order["quantity"])
    limit = to_execution_decimal(order["limit_price"])
    close = to_execution_decimal(close_prices[order["symbol"]])
    theo_notional += qty * limit

    if order["action"] == "BUY":
        theo_pnl += qty * (close - limit)
    else:  # SELL
        theo_pnl += qty * (limit - close)
```

### Actual PnL (Req 5 AC-3, AC-11)

```python
actual_pnl = Decimal("0")

for order in entry_orders:  # WHERE parent_id IS NULL AND rebalance_id = ?
    filled_qty_raw = order["filled_qty"]
    if filled_qty_raw is None or filled_qty_raw == 0:
        continue
    fill_qty = to_execution_decimal(filled_qty_raw)
    fill_price = to_execution_decimal(order["avg_fill_price"])
    close = to_execution_decimal(close_prices[order["symbol"]])

    if order["action"] == "BUY":
        actual_pnl += fill_qty * (close - fill_price)
    else:
        actual_pnl += fill_qty * (fill_price - close)
```

### Slippage BPS (Req 5 AC-4, AC-5)

```python
if theo_notional != Decimal("0"):
    slippage_bps = (theo_pnl - actual_pnl) / abs(theo_notional) * Decimal("10000")
else:
    slippage_bps = Decimal("0")

# Convert to float only at storage boundary:
row_update = {
    "theoretical_pnl": float(theo_pnl),
    "actual_pnl": float(actual_pnl),
    "slippage_bps": float(slippage_bps),
}
```

### Edge Cases

- **Missing close price**: If any symbol in the cycle's entry orders is absent from `close_prices`, log WARNING per symbol, do NOT update PnL fields (Req 5 AC-8).
- **Non-existent rebalance_id**: Log WARNING, no DB modification (Req 5 AC-9).
- **Re-finalization**: Overwrite existing PnL values, log WARNING (Req 5 AC-10).
- **PrecisionError**: If `to_execution_decimal()` raises (NaN/Inf input), log WARNING, skip PnL for entire cycle (Req 12 AC-4).

---

## Cycle Status Transition Logic

```python
def _classify_cycle_status(
    self, rebalance_id: str
) -> str | None:
    """Determine terminal status from order_audit state.

    Returns "complete", "partial", "aborted", or None (not yet terminal).
    """
    rows = conn.execute(
        "SELECT status, filled_qty FROM order_audit "
        "WHERE rebalance_id = ? AND parent_id IS NULL",
        (rebalance_id,),
    ).fetchall()

    if not rows:
        return None  # No orders yet — stay pending

    statuses = {row[0] for row in rows}
    if not statuses.issubset(_TERMINAL_STATUSES):
        return None  # Some orders still in-flight

    has_filled = any(row[0] == "FILLED" for row in rows)
    all_filled = all(
        row[0] == "FILLED" and (row[1] or 0) > 0
        for row in rows
    )

    if all_filled:
        return "complete"
    elif has_filled:
        return "partial"
    else:
        return "aborted"
```

Note: Status classification considers ONLY entry orders (`parent_id IS NULL`). Bracket children (TP/SL) reaching terminal state is irrelevant — they are structurally dependent on the parent entry order. Terminal statuses include broker-side (FILLED, CANCELLED, CANCELLED_EXPIRED, REJECTED) and internal (BURNED, ABORTED_KILL_SWITCH, SUBMIT_FAILED) — the latter count as "not filled" for classification. This aligns with the PnL computation scope (Req 5 AC-11).

---

## CLI Design — `execution-report` Subcommand

### Parser Additions (in `_build_parser()`)

```python
er = subparsers.add_parser(
    "execution-report",
    help="Execution quality report and PnL finalization",
)
er.add_argument("--strategy", type=str, default=None, help="Filter by strategy name")
er.add_argument("--start", type=str, default=None, help="Start date YYYYMMDD")
er.add_argument("--end", type=str, default=None, help="End date YYYYMMDD")
er.add_argument("--summary", action="store_true", default=False, help="Show aggregate statistics")
er.add_argument("--finalize", action="store_true", default=False, help="Finalize PnL for a date")
er.add_argument("--date", type=str, default=None, help="Date for finalization YYYYMMDD (required with --finalize)")
```

### Handler: `_cmd_execution_report(args, config) -> int`

**Import constraint**: Does NOT import from `src/execution/`. Opens `live_state.sqlite` directly.

**Report mode** (default, Req 9):
1. Open `live_state.sqlite` via `sqlite3.connect(str(db_path), uri=True)` in read-only mode (connection string with `?mode=ro` or `PRAGMA query_only = ON`).
2. Build parameterized SELECT:
   ```sql
   SELECT rebalance_id, strategy_name, strategy_type, timestamp,
          submitted_orders_json, actual_fills_json,
          theoretical_pnl, actual_pnl, slippage_bps, status
   FROM rebalance_cycles
   WHERE 1=1
     [AND strategy_name = ?]
     [AND timestamp >= ?]
     [AND timestamp < ?]
   ORDER BY timestamp ASC, strategy_name ASC
   ```
3. Parse JSON fields to derive order count and fill count per row. On `json.JSONDecodeError`, log WARNING with rebalance_id and display placeholders (Req 9 AC-11).
4. Format as aligned table to stdout (Req 9 AC-2).

**Summary mode** (`--summary`, Req 9 AC-3):
- Aggregate: total cycles, pending/complete/partial/aborted counts.
- Total theoretical PnL, total actual PnL (summed from non-NULL rows only).
- Mean slippage BPS, median slippage BPS (computed in Python from non-NULL `slippage_bps` values).
- Fill rate = count(complete) / count(complete + partial + aborted).
- Count of unfinalized cycles excluded from slippage stats.

**Finalize mode** (`--finalize --date YYYYMMDD`, Req 7):
1. Validate `--date` present, matches `YYYYMMDD`, not in the future (Req 7 AC-1).
2. Auto-detect symbols: union of (a) non-zero `strategy_positions.quantity` and (b) symbols from `submitted_orders_json` in pending/partial cycles for that date (Req 7 AC-2, Req 15 AC-1).
3. If union is empty, log INFO, return 0 (Req 7 AC-2).
4. Attempt TWS via `ResearchClient.connect()`. On success: `reqHistoricalData("1 day")` per symbol with 11s pacing (Req 7 AC-3). On per-symbol IBKR error: fall back to ParquetStore for that symbol (Req 7 AC-3).
5. If `connect()` fails: all symbols from ParquetStore (Req 7 AC-4).
6. ParquetStore staleness: compare most recent bar timestamp against finalize date. If older than one trading day → `price_source = "parquet_stale"`, set `first_stale_at` (Req 7 AC-5).
7. Call `finalize_cycle_pnl()` for each pending cycle. Note: handler instantiates `TheoreticalPerformanceMonitor(state_db_path)` locally in finalize mode (this is the ONE exception to the "no src/execution imports" rule — `TheoreticalPerformanceMonitor` is imported only in finalize mode). Alternative: duplicate the finalization SQL in the CLI. **Decision**: Import the monitor class in finalize mode only. The CLI read-only report mode has no such import. The `--finalize` path needs Decimal PnL computation which MUST use `to_execution_decimal()` — duplicating this logic would violate DRY and risk divergence. The handler docstring documents this architectural choice.
8. Log summary: finalization date, total symbols, counts per price_source tag (Req 7 AC-8).

### Auto-Repair (Req 8)

After `research.py update` completes (the existing `_cmd_update` handler), add a call to an auto-repair function:

```python
def _auto_repair_stale_cycles(config: SystemConfig) -> None:
    """Re-finalize parquet_stale cycles with now-current ParquetStore data."""
```

This function:
1. Opens `live_state.sqlite`, queries `rebalance_cycles WHERE price_source = 'parquet_stale'`.
2. For each stale row: extracts symbols from `submitted_orders_json`, fetches close prices from ParquetStore for the cycle's original `timestamp` date.
3. If fresh data available: re-compute PnL, update row, set `price_source = "parquet"`. `first_stale_at` is NEVER cleared — it is a permanent forensic record preserved across all re-finalizations and auto-repairs (Req 8 AC-3).
4. If not available: leave unchanged, log INFO (Req 8 AC-4, AC-6).
5. Log INFO per corrected row (Req 8 AC-5).

This function resides in `src/cli/research/commands.py` alongside other command handlers. It imports `TheoreticalPerformanceMonitor` (same rationale as finalize mode) and `ParquetStore`.

---

## Error Handling

### Error Handling Matrix

| Error | Source | Classification | Recovery Action | Log Level |
|---|---|---|---|---|
| `sqlite3.OperationalError` | Any monitor write | Transient | Log WARNING + return normally. Do not propagate. | WARNING |
| `sqlite3.IntegrityError` | `register_cycle()` duplicate PK | Transient | Log WARNING (duplicate cycle ID). Return normally. | WARNING |
| `sqlite3.DatabaseError` (any subclass) | Any monitor write | Transient | Log WARNING + return normally. | WARNING |
| `PrecisionError` (NaN/Inf) | `finalize_cycle_pnl()` | Data quality | Log WARNING with offending value. Skip PnL for cycle. | WARNING |
| `json.JSONDecodeError` | CLI report parsing | Data quality | Log WARNING with rebalance_id. Display placeholder values. | WARNING |
| `ConnectionRefusedError` | CLI finalize TWS connect | Transient | Fall back to ParquetStore for all symbols. | WARNING |
| `Exception` in monitor call from Dispatcher | `register_cycle()` | Unknown | Log ERROR with traceback. Proceed with order submission unchanged. | ERROR |
| `Exception` in monitor call from Scheduler | `register_cycle()` / `capture_orders_from_audit()` | Unknown | Log ERROR with traceback. Continue rebalance cycle. | ERROR |
| `Exception` in monitor call from ExecutionManager | `update_fills()` | Unknown | Log WARNING. Continue fill processing. | WARNING |
| Missing close price for symbol | `finalize_cycle_pnl()` | Data gap | Log WARNING per symbol. Do NOT update PnL fields. | WARNING |
| `rebalance_id` not found in DB | `finalize_cycle_pnl()` | Logic error | Log WARNING. No DB modification. | WARNING |
| DB file missing / unopenable | CLI `execution-report` | Fatal (CLI) | Exit code 1 with error message. | ERROR |
| Invalid `--date` format | CLI `--finalize` | Validation | Exit code 1 with error message. | ERROR |
| Future date in `--date` | CLI `--finalize` | Validation | Exit code 1 with error message. | ERROR |

### Non-Blocking Contract (Req 11)

Every public method on `TheoreticalPerformanceMonitor` wraps its body in:

```python
try:
    # ... actual logic ...
except sqlite3.DatabaseError as exc:
    logger.warning(
        "Monitor %s failed: %s — continuing",
        method_name,
        exc,
        extra={"domain": "[ORDER.MGMT]"},
    )
```

The monitor acquires no application-level locks. It owns its own SQLite connection (WAL mode allows concurrent readers) and does not share any synchronization primitives with the signal-to-order chain.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Cycle registration creates exactly one row per rebalance_id

*For any* valid rebalance_id, strategy_name, strategy_type, and target_json, calling `register_cycle()` SHALL result in exactly one row in `rebalance_cycles` with that `rebalance_id` as primary key, `status="pending"`, and all PnL columns NULL.

**Validates: Requirements 1.2, 1.3, 10.1**

### Property 2: Order capture serializes all orders with correct numeric types

*For any* list of submitted orders containing mixed LMT and STP order types, the `submitted_orders_json` stored in the database SHALL deserialize to a JSON array where each element has numeric `quantity` values (not strings), `limit_price` is numeric or null, `aux_price` is numeric or null, and `parent_id` is integer or null.

**Validates: Requirements 2.1, 2.2, 2.4**

### Property 3: PnL computation uses only entry orders

*For any* cycle with both entry orders (`parent_id IS NULL`) and bracket children (`parent_id IS NOT NULL`), the computed `theoretical_pnl`, `actual_pnl`, and `slippage_bps` SHALL be identical regardless of the bracket children's fill state — because bracket children are excluded from the computation.

**Validates: Requirements 5.2, 5.3, 5.11**

### Property 4: Decimal round-trip preserves PnL precision

*For any* set of order quantities, limit prices, fill prices, and close prices (all finite, non-NaN floats), computing PnL via `to_execution_decimal()` and converting the final result to `float` for storage SHALL produce a value within `1e-8` of the same computation done entirely in `decimal.Decimal`.

**Validates: Requirements 12.1, 12.2, 12.3**

### Property 5: Slippage BPS is zero when theoretical notional is zero

*For any* cycle where all entry orders have `quantity * limit_price == 0`, the computed `slippage_bps` SHALL be exactly `0.0`.

**Validates: Requirements 5.5**

### Property 6: Cycle status transitions are idempotent for terminal states

*For any* cycle with `status` in `{"complete", "partial", "aborted"}`, calling `update_fills()` or `sweep_pending_cycles()` SHALL NOT modify the `status` field.

**Validates: Requirements 4.6**

### Property 7: Status classification is deterministic given order_audit state

*For any* set of order_audit rows tagged with a rebalance_id where all rows have terminal statuses, the classification function SHALL produce the same status ("complete", "partial", or "aborted") regardless of the order in which fills arrived.

**Validates: Requirements 4.1, 4.2, 4.3, 4.4**

### Property 8: Missing close prices prevent PnL update

*For any* cycle and close_prices dict that is missing one or more symbols from the cycle's entry orders, `finalize_cycle_pnl()` SHALL NOT update the `theoretical_pnl`, `actual_pnl`, or `slippage_bps` fields in the database.

**Validates: Requirements 5.8**

### Property 9: Monitor SQLite errors never propagate

*For any* `sqlite3.DatabaseError` raised during a monitor write operation, the exception SHALL be caught and logged, and the calling code (dispatcher, scheduler, or execution manager) SHALL continue executing without interruption.

**Validates: Requirements 11.1**

### Property 10: Theoretical PnL for BUY and SELL orders is directionally correct

*For any* BUY entry order where close_price > limit_price, the theoretical PnL contribution SHALL be positive. *For any* SELL entry order where limit_price > close_price, the theoretical PnL contribution SHALL be positive.

**Validates: Requirements 5.2**

### Property 11: Auto-repair preserves first_stale_at timestamp

*For any* stale cycle that is successfully repaired with fresh data, the `first_stale_at` field SHALL retain its original value (not NULL, not overwritten), while `price_source` changes from `"parquet_stale"` to `"parquet"`.

**Validates: Requirements 8.3**

### Property 12: Sweep pending cycles transitions count matches actual transitions

*For any* invocation of `sweep_pending_cycles()`, the returned integer SHALL equal the number of rows whose `status` changed from `"pending"` to a terminal status during that invocation.

**Validates: Requirements 4.5, 17.3, 17.4**

### Property 13: CLI parameterized queries prevent SQL injection

*For any* `--strategy`, `--start`, or `--end` argument containing SQL metacharacters (quotes, semicolons, comment markers), the CLI query SHALL execute safely without SQL injection, producing either valid filtered results or zero rows.

**Validates: Requirements 9.10, 16.6**

---

## Testing Strategy

### PBT Applicability Assessment

This feature is well-suited for property-based testing. The core logic consists of:
- Pure PnL computation functions (Decimal arithmetic on structured inputs)
- Status classification (deterministic function of order states)
- JSON serialization round-trips
- SQL query correctness (parameterized filter logic)

These are all pure functions or functions with clear input/output behavior where input variation reveals edge cases.

### Property-Based Testing Library

**Hypothesis** (already installed — `.hypothesis/` directory exists in project root).

Each correctness property maps to one Hypothesis test with `@settings(max_examples=100)`.

Tag format: `# Feature: theoretical-performance-monitor, Property N: <property_text>`

### Test Tier Classification

| Tier | Scope | Runs In | Marker |
|---|---|---|---|
| **Unit** | Monitor methods with in-memory SQLite, PnL computation, status classification, JSON serialization, CLI query building | Default `pytest` | None |
| **Integration (mocked)** | Full dispatcher→monitor→finalization flow with mock gateway, mock order_audit data | Default `pytest` | None |
| **Integration (live)** | Round-trip with real TWS for CLI finalize path | `--run-tws` only | `@pytest.mark.requires_tws` |

### Test Boundary Design

**External boundary**: The monitor has NO external boundaries (no TWS calls, no network I/O). All monitor methods operate on local SQLite. The CLI `--finalize` path uses `ResearchClient` (already tested in Phase 2) — mock the client for unit tests.

**Mock strategy**:
- Monitor tests: use `sqlite3.connect(":memory:")` with schema pre-created.
- Dispatcher/Scheduler integration: inject a real `TheoreticalPerformanceMonitor` with in-memory DB.
- ExecutionManager integration: pre-populate `order_audit` rows in the in-memory DB, call `update_fills()`, assert `rebalance_cycles` state.
- CLI tests: pre-populate `live_state.sqlite` temp file with known data, invoke handler, assert stdout output.

### Unit Test Inventory

| Test Area | Count | Key Assertions |
|---|---|---|
| `register_cycle()` | ~5 | Row inserted, status=pending, PnL columns NULL, duplicate PK logged |
| `capture_orders_from_audit()` | ~4 | JSON array matches order_audit rows, numeric types, parent_id preserved |
| `update_fills()` + status transitions | ~8 | Fills derived from order_audit, status transitions correct per classification logic, idempotent on terminal states |
| `sweep_pending_cycles()` | ~4 | Batch transitions, count returned matches, pending-with-no-orders stays pending |
| `finalize_cycle_pnl()` | ~10 | BUY/SELL PnL correct, slippage formula, missing close prices, re-finalization, PrecisionError handling |
| `finalize_batch()` | ~3 | Date filtering, multiple cycles finalized, stale tagging |
| Non-blocking contract | ~3 | DatabaseError caught, method returns normally, calling code continues |
| CLI report mode | ~5 | Table output, filters, summary stats, malformed JSON handling, zero rows |
| CLI finalize mode | ~5 | Date validation, symbol detection, ParquetStore fallback, stale tagging |
| Auto-repair | ~4 | Stale→parquet transition, first_stale_at preserved, missing data leaves row unchanged |

### Property Test Inventory (Hypothesis)

| Property | Generator Strategy |
|---|---|
| 1 (registration) | Random rebalance_id (uuid4), strategy names, types |
| 2 (order serialization) | Lists of order dicts with mixed LMT/STP types |
| 3 (entry-only PnL) | Cycles with entry + bracket orders, vary bracket fill states |
| 4 (Decimal round-trip) | Random finite floats for prices and quantities |
| 5 (zero notional) | Orders with zero quantity or zero limit price |
| 6 (terminal idempotence) | Cycles in terminal states, repeated update_fills calls |
| 7 (classification determinism) | Permutations of terminal order statuses |
| 8 (missing close prices) | Subset of required symbols in close_prices dict |
| 9 (error non-propagation) | Injected SQLite errors via mock connection |
| 10 (directional correctness) | Random BUY/SELL orders with close > or < limit |
| 11 (first_stale_at preserved) | Stale cycles repaired with fresh data |
| 12 (sweep count) | Multiple pending cycles with varying order states |
| 13 (SQL injection safety) | Strategy names with SQL metacharacters |

---

## Thread Boundary Compliance

- **Monitor runs in asyncio thread only**. All methods are synchronous (SQLite single-statement commits within 5ms budget). No cross-thread access.
- **Monitor's SQLite connection** is independent of `StatePersistence`'s connection. Both use WAL mode, which permits concurrent readers + one writer without blocking.
- **No janus queue involvement**. The monitor is called directly from asyncio-thread code (dispatcher, scheduler, execution manager).
- **No `threading.Lock`**. The monitor has no shared mutable state accessed from multiple threads.
- **Fill tracking hook** in `on_order_status()`: the `rebalance_id` lookup SELECT and `update_fills()` call happen in the same asyncio thread after the audit UPDATE.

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

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Closed Bars Only | N/A | Monitor does not consume bar data. It operates on order lifecycle events and end-of-day close prices. |
| ☐ 1-Minute Atomic Baseline | N/A | Monitor does not perform bar aggregation. |
| ☐ UTC Normalization | ✅ PASS | All `timestamp` values in `rebalance_cycles` are ISO 8601 UTC (from `datetime.now(UTC).isoformat()`). |
| ☐ Contiguous Index | N/A | Monitor does not produce DataFrames or time-series indices. |
| ☐ Parquet Filename Metadata | N/A | Monitor does not write Parquet files. |
| ☐ Cross-Timeframe Verification | N/A | Monitor does not aggregate timeframes. |
| ☐ Staleness Guard | N/A | Monitor does not consume live market data feeds. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | N/A | Monitor makes no TWS API calls from the hot path. CLI finalize mode uses `ResearchClient` (existing synchronous pattern). |
| ☐ 3-Policy Order Lifecycle | N/A | Monitor observes orders but does not construct or submit them. |
| ☐ GTC Bracket Children | N/A | Monitor records bracket children in `submitted_orders_json` but does not create or modify them. |
| ☐ 10-Gate Risk Matrix | N/A | Monitor is invoked after risk gate evaluation, not before. |
| ☐ Signal Freshness Windows | N/A | Monitor records signals post-validation. |
| ☐ No-Fly Zone (Close) | N/A | Monitor is observational. |
| ☐ Daily Strategy Wake | N/A | Monitor does not participate in scheduling. |
| ☐ Write-Ahead Order Audit | ✅ PASS | `register_cycle()` INSERT happens BEFORE `submit_signal()` is called (same write-ahead principle). |
| ☐ PermId Tracking | ✅ PASS | `actual_fills_json` includes `perm_id` per fill entry for cross-reference. |
| ☐ Decimal Money Path | ✅ PASS | All PnL/slippage computation uses `decimal.Decimal` via `to_execution_decimal()`. Float conversion only at SQLite REAL boundary. |

---

## Forward-Compatibility Check (§9a)

Feature 8.4 is the last entry in Phase 8 of the Build Order table (spec_generation_framework §9). **No later feature depends on Feature 8.4.**

- Feature 6.2 (Dashboard) will consume `rebalance_cycles` data but does not list 8.4 as a dependency — it depends on 4.5, 5.1, 5.3, 2.3. Dashboard can query the table if it exists and gracefully skip if not.
- Feature 7.1 (AI Strategy Generation) does not depend on 8.4.

No forward-compatibility accommodations are required.

---

## Configuration Schema

No new `config.yaml` keys introduced. The monitor uses existing configuration:

| Config Path | Usage |
|---|---|
| `storage.live_state_db` | Path to `live_state.sqlite` (monitor's DB) |
| `storage.historical_data_path` | ParquetStore path for CLI finalize fallback |
| `ibkr.host`, `ibkr.port` | ResearchClient connection for CLI finalize mode |
