"""A broker that answers requests with events, and Atlas around it with real ledger and databases."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager, VirtualLedger
from src.execution.orders.risk import RiskGate
from src.execution.positions.position_monitor import PositionMonitor
from src.execution.state.outside_changes import OutsideChanges
from src.execution.state.state import StatePersistence
from src.gateway.order_ids import OrderIdDispenser
from tests.unit.execution.state.test_currency_state import Rates


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Collection, Mapping
    from decimal import Decimal
    from pathlib import Path


def position_event(symbol: str, quantity: float, *, cost: float = 100.0, currency: str = "USD") -> dict[str, Any]:
    return {
        "type": "position",
        "account": "DU1",
        "contract": {"symbol": symbol, "secType": "STK", "exchange": "SMART", "currency": currency},
        "position": float(quantity),
        "avg_cost": float(cost),
    }


def execution_event(
    symbol: str,
    quantity: float,
    price: float,
    *,
    exec_id: str = "out1.01",
    perm_id: int = 900,
    order_id: int = 0,
    currency: str = "USD",
    time: str = "20261229-10:00:00",
) -> dict[str, Any]:
    """*quantity* is signed, negative for a sale."""
    return {
        "type": "exec_details",
        "timestamp": datetime.now(UTC),
        "req_id": 1,
        "perm_id": perm_id,
        "order_id": order_id,
        "exec_id": exec_id,
        "side": "BOT" if quantity > 0 else "SLD",
        "shares": float(abs(quantity)),
        "price": float(price),
        "time": time,
        "contract": {"symbol": symbol, "secType": "STK", "exchange": "SMART", "currency": currency},
    }


class FakeGateway:
    """Puts its answers into the queue of the registered consumer."""

    def __init__(self) -> None:
        self.is_connected = True
        self.calls: list[str] = []
        self.positions: list[list[dict[str, Any]]] = [[]]
        """One answer for each request; the last one repeats."""
        self.executions: list[dict[str, Any]] = []
        self.silent: set[str] = set()
        self.error: Exception | None = None
        self.on_positions: Callable[[], Any] | None = None
        self.on_executions: Callable[[], Any] | None = None
        self.consumers: dict[str, asyncio.Queue[dict[str, Any]]] = {}

    def register_consumer(self, name: str, queue: asyncio.Queue[dict[str, Any]], event_types: frozenset[str]) -> None:
        assert name not in self.consumers, f"{name} is registered twice"
        self.consumers[name] = queue
        self.calls.append("register")

    def deregister_consumer(self, name: str) -> None:
        del self.consumers[name]
        self.calls.append("deregister")

    def _send(self, events: list[dict[str, Any]], end: str) -> None:
        for queue in self.consumers.values():
            for event in [*events, {"type": end, "timestamp": datetime.now(UTC)}]:
                queue.put_nowait(dict(event))

    async def request_positions(self) -> None:
        self.calls.append("positions")
        if self.error is not None:
            raise self.error
        if self.on_positions is not None:
            await self.on_positions()
        if "positions" not in self.silent:
            answer = self.positions.pop(0) if len(self.positions) > 1 else self.positions[0]
            self._send(answer, "position_end")

    async def request_executions(self, req_id: int, exec_filter: object) -> None:
        self.calls.append("executions")
        if self.on_executions is not None:
            self.on_executions()
        if "executions" not in self.silent:
            self._send(self.executions, "exec_details_end")

    async def request_open_orders(self) -> None:
        self._send([], "open_order_end")


@dataclass
class World:
    folder: Path
    context: LiveContext
    state: StatePersistence
    ledger: VirtualLedger
    rates: Rates
    execution: ExecutionManager
    gateway: FakeGateway
    changes: OutsideChanges
    monitor: PositionMonitor
    notifier: AsyncMock
    kill: asyncio.Event
    shutdown: asyncio.Event
    locks: dict[str, asyncio.Event]
    steps: list[str] = field(default_factory=list)
    """What the monitor did after a check, in order."""

    def fill(self, quantity: int, price: int, *, symbol: str = "AAPL", strategy: str = "s") -> None:
        """A fill of an order of ours, as it is booked."""
        from tests.unit.execution.state.test_currency_state import _fill

        _fill(self.execution, quantity, price, symbol=symbol, strategy=strategy)

    def order(
        self,
        *,
        strategy: str = "s",
        symbol: str = "AAPL",
        action: str = "BUY",
        quantity: int = 100,
        perm_id: int = 7,
        order_id: int = 100,
    ) -> None:
        """A working order of ours in the audit database."""
        now = datetime.now(UTC).isoformat()
        with sqlite3.connect(self.folder / "audit.sqlite") as conn:
            conn.execute(
                "INSERT INTO order_audit (order_id, perm_id, strategy_name, symbol, action, order_type, quantity, "
                "status, remaining_qty, timeframe, created_at, last_updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'LMT', ?, 'SUBMITTED', ?, '1 day', ?, ?)",
                (order_id, perm_id, strategy, symbol, action, quantity, quantity, now, now),
            )

    def held(self, symbol: str = "AAPL", strategy: str = "s") -> Decimal:
        return self.ledger.get_position(strategy, symbol).quantity

    def rows(self, sql: str) -> list[tuple[Any, ...]]:
        return self.state.get_connection().execute(sql).fetchall()

    def outside_trades(self) -> list[tuple[Any, ...]]:
        return self.rows(
            "SELECT strategy_name, symbol, side, quantity, fill_price, price_unknown "
            "FROM strategy_trades WHERE exit_reason = 'outside' ORDER BY id"
        )

    def stored_position(self, symbol: str = "AAPL", strategy: str = "s") -> float | None:
        sql = "SELECT quantity FROM strategy_positions WHERE strategy_name = ? AND symbol = ?"
        rows = self.state.get_connection().execute(sql, (strategy, symbol)).fetchall()
        return rows[0][0] if rows else None

    def status(self, strategy: str = "s") -> tuple[str, str | None]:
        record = self.state.strategy_records()[strategy]
        return record.state, record.reason

    def alerts(self) -> list[str]:
        return [call.args[2] for call in self.notifier.send_alert.await_args_list]

    def incidents(self) -> list[Path]:
        return sorted((self.folder / "logs" / "incidents").glob("*position_difference*"))


@asynccontextmanager
async def opened(
    folder: Path,
    *,
    policy: str = "auto_adopt",
    mode: str = "paper",
    strategies: Collection[str] = ("s",),
    symbols: Mapping[str, Collection[str]] | None = None,
    last_price: Callable[[str], Decimal | None] = lambda _symbol: None,
    booting: bool = False,
) -> AsyncIterator[World]:
    """*booting* leaves the session as it is before the check at a start."""
    config = SystemConfig.model_validate(
        {
            "ibkr": {"trading_mode": mode},
            "storage": {
                "log_dir": str(folder / "logs"),
                "live_state_db": str(folder / "live_state.sqlite"),
                "audit_db": str(folder / "audit.sqlite"),
            },
            "risk": {"reconciliation_policy": policy},
        }
    )
    queue: Any = MagicMock()
    queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty
    dispenser = OrderIdDispenser(db_path=folder / "order_ids.sqlite", start_id=100)
    context = LiveContext(
        config=config,
        janus_queue=queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        order_id_dispenser=dispenser,
        state_db_path=folder / "live_state.sqlite",
        audit_db_path=folder / "audit.sqlite",
    )
    rates = Rates()
    ledger = VirtualLedger(rates)
    async with StatePersistence(context, ledger) as state:
        kill, shutdown = asyncio.Event(), asyncio.Event()
        gateway = FakeGateway()
        execution = ExecutionManager(
            context=context,
            gateway=MagicMock(),
            kill_switch_event=kill,
            risk_gate=RiskGate(config=config, kill_switch_event=kill),
            ledger=ledger,
            state_persistence=state,
        )
        execution.initialize_audit_db()
        execution.set_shutdown_event(shutdown)
        for name in strategies:
            state.activate_strategy(name)
        if not booting:
            state.update_phase("reconciling")
            state.update_phase("operational")
        notifier = AsyncMock()
        changes = OutsideChanges(
            ledger=ledger,
            state=state,
            execution_manager=execution,
            notifier=notifier,
            last_price=last_price,
            symbols=symbols,
        )
        steps: list[str] = []

        async def learn(symbol: str) -> None:
            steps.append(f"learn {symbol}")

        async def withdraw(name: str) -> list[str]:
            steps.append(f"withdraw {name}")
            return []

        async def restore() -> None:
            steps.append("restore")

        execution.withdraw_entries = withdraw  # type: ignore[method-assign]
        execution.restore_protection = restore  # type: ignore[method-assign]
        locks: dict[str, asyncio.Event] = {}

        async def drain() -> None:
            return None

        monitor = PositionMonitor(
            context=context,
            gateway=gateway,
            ledger=ledger,
            state_persistence=state,
            execution_manager=execution,
            outside_changes=changes,
            kill_switch_event=kill,
            shutdown_event=shutdown,
            symbol_adjustment_locks=locks,
            apply_broker_events=drain,
            learn_symbol=learn,
        )
        try:
            yield World(
                folder=folder,
                context=context,
                state=state,
                ledger=ledger,
                rates=rates,
                execution=execution,
                gateway=gateway,
                changes=changes,
                monitor=monitor,
                notifier=notifier,
                kill=kill,
                shutdown=shutdown,
                locks=locks,
                steps=steps,
            )
        finally:
            execution.close_audit_connection()


def run(folder: Path, body: Callable[[World], Any], **kwargs: Any) -> None:
    async def whole() -> None:
        async with opened(folder, **kwargs) as world:
            await body(world)

    asyncio.run(whole())
