"""Universe strategy live execution - scheduler, EOD refresh, and internal models.

Hosts the ``UniverseRebalanceScheduler`` orchestrator (daily/weekly/monthly
wake, data loading, snapshot collection, portfolio signal to delta orders)
and the ``EODRefreshTask`` companion (post-close ParquetStore refresh with
optional morning retry).

Both classes coexist as independent peers within the ``asyncio.TaskGroup``
in ``live.py``, alongside the single-symbol ``StrategyDispatcher``.

Requirements traced: Feature 8.2, Req 1-18.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import numpy as np
from pydantic import ValidationError as _PydanticValidationError

from src.core.errors import ConfigurationError, IBKRConnectionError, PrecisionError, StateTransitionError
from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    import pandas as pd

    from src.core.context import LiveContext
    from src.core.request_ids import RequestIdDispenser
    from src.core.types import NotifierProtocol
    from src.data.historical.parquet_store import ParquetStore
    from src.execution.orchestration.capital import CapitalAllocator
    from src.execution.orders.execution import ExecutionManager, VirtualPosition
    from src.execution.orders.ranking import SignalRanker, UniverseDeltaEntry
    from src.execution.positions.portfolio_risk import PortfolioRiskPolicy
    from src.execution.state.state import StatePersistence
    from src.execution.theoretical_monitor import TheoreticalPerformanceMonitor
    from src.gateway.gateway import IBKRGateway
    from src.strategy.base_universe import BaseUniverseStrategy
    from src.strategy.models import PortfolioTarget


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}
_DATA_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}
_ZERO: Decimal = Decimal("0")
"""Reusable zero constant for Decimal comparisons and defaults."""

_US_EASTERN: ZoneInfo = ZoneInfo("US/Eastern")
"""US/Eastern timezone for wake time calculations."""

# __all__ will be populated as EODRefreshTask and UniverseRebalanceScheduler
# are implemented in Layer 3 and Layer 4 respectively.
# UniverseRebalanceScheduler is listed now per task brief; the class is added in Layer 4.
__all__: list[str] = ["EODRefreshTask", "UniverseRebalanceScheduler"]


# ─── Internal Dataclasses ────────────────────────────────────────────────────


@dataclass(frozen=True)
class _BracketConfig:
    """Resolved ATR-bracket parameters for a universe strategy."""

    atr_period: int = 14
    stop_loss_atr_multiplier: float = 2.0
    take_profit_atr_multiplier: float = 3.0


@dataclass(frozen=True)
class _DeltaOrder:
    """A single rebalance delta to submit through the execution manager."""

    symbol: str
    action: str  # "BUY" or "SELL"
    quantity: Decimal  # absolute unsigned quantity
    limit_price: Decimal  # snapshot price used for limit order
    rebalance_id: str


@dataclass
class _ActiveUniverseStrategy:
    """Mutable runtime state for a single active universe strategy."""

    instance: BaseUniverseStrategy
    name: str
    universe_symbols: list[str]
    rebalance_frequency: str  # "daily", "weekly", "monthly"
    min_warmup_bars: int
    bracket_policy: str  # resolved: "exempt" or "atr_bracket"
    bracket_config: _BracketConfig | None
    next_wake_utc: datetime | None = field(default=None)
    consecutive_failures: int = 0


@dataclass
class _PendingSnapshot:
    """Pending snapshot state for a single req_id in ``_SnapshotCollector``."""

    future: asyncio.Future[float]
    close_fallback: float | None = None


# ─── Layer 2: Delta Computation Engine ───────────────────────────────────────


class _DeltaComputationEngine:
    """Converts a ``PortfolioTarget`` into a list of ``_DeltaOrder`` deltas.

    Pure static computation — no I/O, no side-effects.  All arithmetic uses
    ``decimal.Decimal`` per ``tech_constraints.md`` §1 (Money Path).
    """

    @staticmethod
    def _build_exit_order(
        symbol: str,
        pos: VirtualPosition,
        snapshot_prices: dict[str, float],
        rebalance_id: str,
    ) -> _DeltaOrder | None:
        """Build a full-exit SELL order for *symbol*, or ``None`` to skip."""
        current_qty = pos.quantity
        if current_qty == _ZERO:
            return None

        abs_qty = abs(current_qty)

        if symbol in snapshot_prices:
            price_dec = to_execution_decimal(snapshot_prices[symbol])
        else:
            logger.warning(
                "No snapshot price for exit symbol %s — using avg_entry_price %s",
                symbol,
                pos.avg_entry_price,
                extra=_DOMAIN,
            )
            price_dec = pos.avg_entry_price
            if price_dec <= _ZERO:
                logger.error(
                    "avg_entry_price for %s is non-positive (%s) — skipping exit",
                    symbol,
                    price_dec,
                    extra=_DOMAIN,
                )
                return None

        return _DeltaOrder(
            symbol=symbol,
            action="SELL",
            quantity=abs_qty,
            limit_price=price_dec,
            rebalance_id=rebalance_id,
        )

    @staticmethod
    def _compute_weighted_delta(
        symbol: str,
        weight: float,
        snapshot_prices: dict[str, float],
        portfolio_equity: Decimal,
        current_positions: dict[str, VirtualPosition],
        rebalance_id: str,
    ) -> _DeltaOrder | None:
        """Compute a delta order for *symbol* with a non-zero target weight.

        Returns ``None`` when the symbol should be skipped (missing price,
        non-positive price, zero delta, or floor-zero quantity).
        """
        weight_dec = to_execution_decimal(weight)

        if symbol not in snapshot_prices:
            logger.error("No snapshot price for %s — skipping", symbol, extra=_DOMAIN)
            return None

        price_dec = to_execution_decimal(snapshot_prices[symbol])
        if price_dec <= _ZERO:
            logger.error(
                "Snapshot price for %s is non-positive (%s) — skipping",
                symbol,
                price_dec,
                extra=_DOMAIN,
            )
            return None

        target_shares = to_execution_decimal(float(math.floor(weight_dec * portfolio_equity / price_dec)))
        current_qty = current_positions[symbol].quantity if symbol in current_positions else _ZERO
        delta = target_shares - current_qty

        if delta == _ZERO:
            logger.debug(
                "Zero delta for %s (target=%s, current=%s) — skipping",
                symbol,
                target_shares,
                current_qty,
                extra=_DOMAIN,
            )
            return None

        abs_delta = abs(delta)
        if abs_delta == _ZERO:
            logger.warning("Floor produced zero quantity for %s — skipping", symbol, extra=_DOMAIN)
            return None

        action = "BUY" if delta > _ZERO else "SELL"
        return _DeltaOrder(
            symbol=symbol,
            action=action,
            quantity=abs_delta,
            limit_price=price_dec,
            rebalance_id=rebalance_id,
        )

    @staticmethod
    def compute(
        portfolio_target: PortfolioTarget,
        snapshot_prices: dict[str, float],
        portfolio_equity: Decimal,
        current_positions: dict[str, VirtualPosition],
        rebalance_id: str,
    ) -> list[_DeltaOrder]:
        """Compute rebalance deltas from target weights vs current positions.

        Parameters
        ----------
        portfolio_target:
            Target portfolio output from ``generate_portfolio()``.
        snapshot_prices:
            Symbol → last price mapping from snapshot collector.
        portfolio_equity:
            Current portfolio equity (Decimal, must be > 0).
        current_positions:
            Symbol → ``VirtualPosition`` from virtual ledger.
        rebalance_id:
            UUID linking all orders in this rebalance cycle.

        Returns
        -------
        list[_DeltaOrder]
            SELL orders first, then BUY orders (stable within group).
        """
        if portfolio_equity <= _ZERO:
            logger.error(
                "Portfolio equity is non-positive (%s) — aborting delta computation",
                portfolio_equity,
                extra=_DOMAIN,
            )
            return []

        sells: list[_DeltaOrder] = []
        buys: list[_DeltaOrder] = []
        processed_symbols: set[str] = set()

        for symbol, weight in portfolio_target.positions.items():
            processed_symbols.add(symbol)

            # Skip zero-weight with no current position.
            if weight == 0.0 and symbol not in current_positions:
                continue

            # Full exit for zero-weight with existing position.
            if weight == 0.0:
                order = _DeltaComputationEngine._build_exit_order(
                    symbol,
                    current_positions[symbol],
                    snapshot_prices,
                    rebalance_id,
                )
                if order is not None:
                    sells.append(order)
                continue

            # Normal weighted position delta.
            order = _DeltaComputationEngine._compute_weighted_delta(
                symbol,
                weight,
                snapshot_prices,
                portfolio_equity,
                current_positions,
                rebalance_id,
            )
            if order is not None:
                (sells if order.action == "SELL" else buys).append(order)

        # Full-exit SELLs for symbols in ledger but absent from target.
        for symbol, pos in current_positions.items():
            if symbol in processed_symbols:
                continue
            order = _DeltaComputationEngine._build_exit_order(
                symbol,
                pos,
                snapshot_prices,
                rebalance_id,
            )
            if order is not None:
                sells.append(order)

        return sells + buys


# ─── Layer 2: Snapshot Collector ─────────────────────────────────────────────


class _SnapshotCollector:
    """Two-phase snapshot price collector via ``reqMktData(snapshot=True)``.

    Registers a temporary consumer queue with the gateway to receive
    ``tick_price`` events.  A background dispatcher task routes events
    to per-req_id ``asyncio.Future`` objects, eliminating re-queue churn
    under high fan-out.

    Requirements traced: Req 3.1-3.8.
    """

    _CONSUMER_NAME: str = "universe_snapshot"
    _CONSUMED_EVENTS: frozenset[str] = frozenset({"tick_price"})
    _TICK_LAST: int = 4
    _TICK_CLOSE: int = 9

    def __init__(
        self,
        gateway: Any,
        request_id_dispenser: RequestIdDispenser,
        kill_switch_event: asyncio.Event,
        shutdown_event: asyncio.Event,
        snapshot_timeout_sec: int,
    ) -> None:
        self._gateway = gateway
        self._request_id_dispenser = request_id_dispenser
        self._kill_switch_event = kill_switch_event
        self._shutdown_event = shutdown_event
        self._snapshot_timeout_sec = snapshot_timeout_sec
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._pending: dict[int, _PendingSnapshot] = {}

    @staticmethod
    def _is_valid_price(price: float) -> bool:
        """Return ``True`` if *price* is usable (positive, finite, not sentinel)."""
        if price == -1.0:
            return False
        if price <= 0.0:
            return False
        return not (math.isnan(price) or math.isinf(price))

    def _is_aborted(self) -> bool:
        """Return ``True`` if kill switch or shutdown has been signalled."""
        return self._kill_switch_event.is_set() or self._shutdown_event.is_set()

    async def _issue_requests(
        self,
        symbols: list[str],
        contracts: dict[str, Any],
    ) -> dict[int, str] | None:
        """Issue snapshot requests for *symbols*.

        Returns a ``req_id → symbol`` map, or ``None`` if kill/shutdown
        was detected (already-issued requests are cancelled best-effort).
        """
        req_id_to_symbol: dict[int, str] = {}

        for symbol in symbols:
            if self._is_aborted():
                logger.warning("Kill/shutdown during snapshot issue phase — aborting", extra=_DATA_DOMAIN)
                for rid in req_id_to_symbol:
                    await self._gateway.cancel_market_data(rid)
                return None

            if symbol not in contracts:
                logger.error("No contract for symbol %s — skipping snapshot", symbol, extra=_DATA_DOMAIN)
                continue

            req_id = self._request_id_dispenser.next()
            req_id_to_symbol[req_id] = symbol
            await self._gateway.request_market_data(
                req_id,
                contracts[symbol],
                "",
                snapshot=True,
                regulatory_snapshot=False,
            )

        return req_id_to_symbol

    async def _dispatch_events(self) -> None:
        """Read tick events from the consumer queue and route to pending Futures.

        Runs as a background task; cancelled by ``collect()`` when done.
        """
        while True:
            if self._is_aborted():
                break
            try:
                event = await asyncio.wait_for(self._queue.get(), timeout=0.5)
            except TimeoutError:
                continue

            if event.get("type") != "tick_price":
                continue

            req_id = event.get("req_id")
            pending = self._pending.get(req_id)
            if pending is None:
                continue

            tick_type = event.get("tick_type")
            price = event.get("price", -1.0)

            if tick_type == self._TICK_LAST and self._is_valid_price(price):
                if not pending.future.done():
                    pending.future.set_result(price)
            elif tick_type == self._TICK_CLOSE and self._is_valid_price(price):
                pending.close_fallback = price

    async def _collect_price_for_req(self, req_id: int) -> float | None:
        """Await the Future for *req_id*, returning the best price or ``None``.

        LAST (tickType=4) is preferred — the dispatcher resolves the Future
        immediately when a valid LAST arrives. CLOSE (tickType=9) is stored
        as ``close_fallback`` and returned on timeout if no LAST was received.
        """
        pending = self._pending.get(req_id)
        if pending is None:
            return None
        try:
            return await asyncio.wait_for(
                asyncio.shield(pending.future),
                timeout=self._snapshot_timeout_sec,
            )
        except TimeoutError:
            return pending.close_fallback
        finally:
            self._pending.pop(req_id, None)

    async def collect(
        self,
        symbols: list[str],
        contracts: dict[str, Any],
    ) -> dict[str, float]:
        """Collect snapshot prices for *symbols* via the gateway.

        Parameters
        ----------
        symbols:
            Ordered list of symbols to snapshot.
        contracts:
            Symbol → ibapi ``Contract`` mapping.

        Returns
        -------
        dict[str, float]
            Symbol → last price for successfully collected symbols.
        """
        if not symbols:
            return {}

        self._gateway.register_consumer(
            self._CONSUMER_NAME,
            self._queue,
            self._CONSUMED_EVENTS,
        )

        try:
            req_map = await self._issue_requests(symbols, contracts)
            if req_map is None:
                return {}

            # Create a Future for each req_id and start the dispatcher.
            loop = asyncio.get_event_loop()
            self._pending = {rid: _PendingSnapshot(future=loop.create_future()) for rid in req_map}
            dispatch_task = asyncio.create_task(self._dispatch_events())

            try:
                prices: dict[str, float] = {}
                for req_id, symbol in req_map.items():
                    if self._is_aborted():
                        logger.warning("Kill/shutdown during snapshot collection — aborting", extra=_DATA_DOMAIN)
                        for rid in req_map:
                            await self._gateway.cancel_market_data(rid)
                        return {}

                    try:
                        chosen = await self._collect_price_for_req(req_id)
                    except (TimeoutError, KeyError, ValueError):
                        logger.exception(
                            "Error collecting snapshot for %s (req_id=%d)",
                            symbol,
                            req_id,
                            extra=_DATA_DOMAIN,
                        )
                        chosen = None
                    finally:
                        await self._gateway.cancel_market_data(req_id)

                    if chosen is not None:
                        prices[symbol] = chosen
                    else:
                        logger.error(
                            "Failed to collect snapshot price for %s (req_id=%d)",
                            symbol,
                            req_id,
                            extra=_DATA_DOMAIN,
                        )

                # Final kill/shutdown check — may have been set during the last
                # symbol's collection while _collect_price_for_req was blocking.
                if self._is_aborted():
                    logger.warning(
                        "Kill/shutdown detected after collection — discarding results",
                        extra=_DATA_DOMAIN,
                    )
                    return {}

                return prices

            finally:
                dispatch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatch_task
                self._pending = {}

        finally:
            self._gateway.deregister_consumer(self._CONSUMER_NAME)


# ─── Layer 2: EOD Bar Validator ──────────────────────────────────────────────

_REQUIRED_OHLCV_COLUMNS: frozenset[str] = frozenset({"open", "high", "low", "close", "volume"})


def _validate_bar(df: pd.DataFrame, symbol: str) -> bool:
    """Validate an EOD DataFrame before writing to ParquetStore.

    Checks:
      1. All 5 OHLCV columns present.
      2. No null values in OHLCV columns.
      3. Index is timezone-aware UTC.
      4. OHLC values are positive and finite.
      5. Volume is non-negative and finite.

    Parameters
    ----------
    df:
        DataFrame to validate (expected: OHLCV with DatetimeIndex).
    symbol:
        Symbol name for log messages.

    Returns
    -------
    bool
        ``True`` if all checks pass, ``False`` otherwise.
    """
    # 1. Required columns.
    missing = _REQUIRED_OHLCV_COLUMNS - set(df.columns)
    if missing:
        logger.warning(
            "Bar validation failed for %s: missing columns %s",
            symbol,
            sorted(missing),
            extra=_DATA_DOMAIN,
        )
        return False

    # 2. No nulls in OHLCV.
    ohlcv_cols = ["open", "high", "low", "close", "volume"]
    if df[ohlcv_cols].isnull().any().any():
        logger.warning(
            "Bar validation failed for %s: null values in OHLCV columns",
            symbol,
            extra=_DATA_DOMAIN,
        )
        return False

    # 3. Index timezone-aware UTC.
    if df.index.tz is None or str(df.index.tz) != "UTC":
        logger.warning(
            "Bar validation failed for %s: index is not timezone-aware UTC (tz=%s)",
            symbol,
            df.index.tz,
            extra=_DATA_DOMAIN,
        )
        return False

    # 4. OHLC positive and finite.
    ohlc = df[["open", "high", "low", "close"]].values
    if not (np.all(np.isfinite(ohlc)) and np.all(ohlc > 0)):
        logger.warning(
            "Bar validation failed for %s: non-finite or non-positive values in OHLC",
            symbol,
            extra=_DATA_DOMAIN,
        )
        return False

    # 5. Volume non-negative and finite.
    vol = df["volume"].values
    if not (np.all(np.isfinite(vol)) and np.all(vol >= 0)):
        logger.warning(
            "Bar validation failed for %s: non-finite or negative volume values",
            symbol,
            extra=_DATA_DOMAIN,
        )
        return False

    return True


# ─── Layer 3: EODRefreshTask ────────────────────────────────────────────────


class EODRefreshTask:
    """Daily post-close task that refreshes ParquetStore for universe symbols.

    Runs at configurable post-close time (default 16:30 ET), downloads the
    latest daily bar for every symbol referenced by configured universe
    strategies, and writes them to ``ParquetStore``.  An optional morning
    retry pass (default 08:00 ET) re-fetches only those symbols whose data
    is still stale after the primary refresh.

    The class acquires the shared ``rebalance_lock`` while issuing
    ``reqHistoricalData`` calls so that the scheduler cannot begin a
    rebalance cycle on partially-refreshed data.  The lock is held for
    the entire refresh batch (primary or retry) and released in a
    ``finally`` block.

    Gateway disconnect aborts the remaining batch immediately; error codes
    are handled per ``data_pipeline.md`` §8.

    Requirements traced: Req 10.1-10.15.
    """

    _CONSUMER_NAME: str = "eod_refresh"
    _CONSUMED_EVENTS: frozenset[str] = frozenset({"historical_data", "historical_data_end", "error"})
    _PACING_SECONDS: int = 11
    _RESPONSE_TIMEOUT: float = 30.0
    _LOCK_TIMEOUT: float = 1800.0  # 30 minutes
    _POLL_INTERVAL: float = 60.0

    # IBKR error codes per data_pipeline.md §8.
    _ERR_PACING: int = 162
    _ERR_VALIDATION: int = 321
    _ERR_NO_DATA: int = 366
    _ERR_NOT_SUBSCRIBED: int = 354

    # Weekday constants for weekend detection.
    _SATURDAY: int = 5
    _SUNDAY: int = 6

    def __init__(
        self,
        context: Any,
        gateway: Any,
        parquet_store: Any,
        kill_switch_event: asyncio.Event,
        rebalance_lock: asyncio.Lock,
    ) -> None:
        self._context = context
        self._gateway = gateway
        self._parquet_store = parquet_store
        self._kill_switch_event = kill_switch_event
        self._rebalance_lock = rebalance_lock

    # ── Public entry point ───────────────────────────────────────────────

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Main loop — sleep until refresh time, fetch daily bars, optionally retry.

        The loop runs indefinitely until *shutdown_event* or *kill_switch_event*
        is set, or the task is cancelled via ``asyncio.CancelledError``.
        """
        try:
            while not shutdown_event.is_set() and not self._kill_switch_event.is_set():
                # 1. Compute next primary wake.
                now_utc = datetime.now(UTC)
                wake_utc = self._compute_wake_utc(
                    self._context.config.execution.eod_refresh_time_et,
                    now_utc,
                )
                logger.info(
                    "EOD refresh: next wake at %s UTC",
                    wake_utc.isoformat(),
                    extra=_DATA_DOMAIN,
                )

                # 2. Sleep until wake (60-second polling).
                if not await self._sleep_until(wake_utc, shutdown_event):
                    continue  # interrupted — recompute or exit

                # 3. Pre-flight checks.
                if not self._context.config.execution.eod_refresh_enabled:
                    logger.info("EOD refresh disabled in config — skipping", extra=_DATA_DOMAIN)
                    continue

                symbols = self._get_universe_symbols()
                if not symbols:
                    logger.info("No universe symbols to refresh — skipping", extra=_DATA_DOMAIN)
                    continue

                # 4. Primary refresh under rebalance lock.
                success, total = await self._locked_refresh(symbols, "STK", shutdown_event)
                logger.info(
                    "EOD primary refresh complete: %d/%d symbols succeeded",
                    success,
                    total,
                    extra=_DATA_DOMAIN,
                )

                # 5. Optional morning retry pass.
                if self._context.config.execution.eod_refresh_retry_enabled:
                    await self._run_retry_pass(symbols, "STK", shutdown_event)

        except asyncio.CancelledError:
            logger.info("EOD refresh task cancelled — exiting", extra=_DATA_DOMAIN)

    # ── Lock-guarded refresh ─────────────────────────────────────────────

    async def _locked_refresh(
        self,
        symbols: list[str],
        sec_type: str,
        shutdown_event: asyncio.Event,
    ) -> tuple[int, int]:
        """Acquire rebalance lock and call ``_refresh_symbols``."""
        try:
            await asyncio.wait_for(self._rebalance_lock.acquire(), timeout=self._LOCK_TIMEOUT)
        except TimeoutError:
            logger.warning(
                "EOD refresh: failed to acquire rebalance lock within %ds — skipping",
                int(self._LOCK_TIMEOUT),
                extra=_DATA_DOMAIN,
            )
            return 0, len(symbols)

        try:
            return await self._refresh_symbols(symbols, sec_type, shutdown_event)
        finally:
            self._rebalance_lock.release()

    # ── Morning retry pass ───────────────────────────────────────────────

    async def _run_retry_pass(
        self,
        symbols: list[str],
        sec_type: str,
        shutdown_event: asyncio.Event,
    ) -> None:
        """Sleep until retry time, check freshness, re-fetch stale symbols."""
        now_utc = datetime.now(UTC)
        retry_wake = self._compute_wake_utc(
            self._context.config.execution.eod_refresh_retry_time_et,
            now_utc,
        )
        logger.info(
            "EOD refresh: retry wake at %s UTC",
            retry_wake.isoformat(),
            extra=_DATA_DOMAIN,
        )
        if not await self._sleep_until(retry_wake, shutdown_event):
            return  # interrupted

        # Determine previous trading day for freshness check.
        now_et = datetime.now(_US_EASTERN)
        prev_trading_day = self._compute_previous_trading_day(now_et)

        stale: list[str] = [s for s in symbols if not self._is_symbol_fresh(s, sec_type, prev_trading_day)]

        if not stale:
            logger.info("EOD retry: all symbols fresh — retry not needed", extra=_DATA_DOMAIN)
            return

        logger.info(
            "EOD retry: %d/%d symbols stale — retrying %s",
            len(stale),
            len(symbols),
            stale,
            extra=_DATA_DOMAIN,
        )
        success, total = await self._locked_refresh(stale, sec_type, shutdown_event)
        logger.info(
            "EOD retry complete: %d/%d retried symbols succeeded",
            success,
            total,
            extra=_DATA_DOMAIN,
        )

        still_stale = [s for s in stale if not self._is_symbol_fresh(s, sec_type, prev_trading_day)]
        if still_stale:
            logger.warning(
                "EOD retry: symbols still stale after retry: %s",
                still_stale,
                extra=_DATA_DOMAIN,
            )

    # ── Core refresh loop ────────────────────────────────────────────────

    async def _refresh_symbols(
        self,
        symbols: list[str],
        sec_type: str,
        shutdown_event: asyncio.Event,
    ) -> tuple[int, int]:
        """Fetch and write daily bars for *symbols*.

        Registers a temporary consumer queue with the gateway, iterates
        through each symbol sequentially with 11-second pacing, and writes
        validated bars to ``ParquetStore``.

        Parameters
        ----------
        symbols:
            Ordered list of symbols to refresh.
        sec_type:
            IBKR security type (e.g. ``"STK"``).
        shutdown_event:
            Checked between each symbol for graceful abort.

        Returns
        -------
        tuple[int, int]
            ``(success_count, total_count)``.
        """
        total = len(symbols)
        success = 0
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        self._gateway.register_consumer(self._CONSUMER_NAME, queue, self._CONSUMED_EVENTS)
        try:
            for idx, symbol in enumerate(symbols):
                if self._kill_switch_event.is_set() or shutdown_event.is_set():
                    logger.warning(
                        "EOD refresh aborted (kill/shutdown) after %d/%d symbols",
                        idx,
                        total,
                        extra=_DATA_DOMAIN,
                    )
                    break

                fetched = await self._fetch_single_symbol(symbol, sec_type, queue, shutdown_event)
                if fetched:
                    success += 1

                # 11-second pacing between requests (skip after last symbol).
                if idx < total - 1:
                    await asyncio.sleep(self._PACING_SECONDS)

        except IBKRConnectionError:
            logger.warning(
                "EOD refresh: gateway disconnected after %d/%d symbols — aborting remaining",
                success,
                total,
                extra=_DATA_DOMAIN,
            )
        finally:
            self._gateway.deregister_consumer(self._CONSUMER_NAME)

        return success, total

    async def _fetch_single_symbol(  # noqa: PLR0911, PLR0912
        self,
        symbol: str,
        sec_type: str,
        queue: asyncio.Queue[dict[str, Any]],
        shutdown_event: asyncio.Event,
    ) -> bool:
        """Fetch a single symbol's daily bar with error-code retry logic.

        Returns ``True`` if the bar was successfully fetched, validated, and
        written to ``ParquetStore``; ``False`` otherwise.
        """
        max_retries_162 = 1
        max_retries_321 = 3
        attempt_162 = 0
        attempt_321 = 0

        while True:
            req_id = self._context.request_id_dispenser.next()
            contract = self._build_contract(symbol, sec_type)

            try:
                await self._gateway.request_historical_data(
                    req_id,
                    contract,
                    "",
                    "1 D",
                    "1 day",
                    "TRADES",
                    1,
                    2,
                    False,
                )
            except IBKRConnectionError:
                raise  # propagate to _refresh_symbols
            except (OSError, RuntimeError) as exc:
                logger.warning(
                    "EOD refresh: request failed for %s: %s",
                    symbol,
                    exc,
                    extra=_DATA_DOMAIN,
                )
                return False

            bars, error_code, error_string = await self._collect_response(queue, req_id)

            if error_code is not None:
                # Error 366: no data found — expected gap, skip.
                if error_code == self._ERR_NO_DATA:
                    logger.info(
                        "EOD refresh: no data for %s (error 366) — skipping",
                        symbol,
                        extra=_DATA_DOMAIN,
                    )
                    return False

                # Error 354: not subscribed — permanent skip.
                if error_code == self._ERR_NOT_SUBSCRIBED:
                    logger.warning(
                        "EOD refresh: not subscribed for %s (error 354) — permanent skip",
                        symbol,
                        extra=_DATA_DOMAIN,
                    )
                    return False

                # Error 162: pacing violation — wait 60s, retry once.
                if error_code == self._ERR_PACING:
                    if attempt_162 < max_retries_162:
                        attempt_162 += 1
                        logger.warning(
                            "EOD refresh: pacing violation for %s (error 162) — waiting 60s, retry %d/%d",
                            symbol,
                            attempt_162,
                            max_retries_162,
                            extra=_DATA_DOMAIN,
                        )
                        if shutdown_event.is_set() or self._kill_switch_event.is_set():
                            return False
                        await asyncio.sleep(60)
                        continue
                    logger.warning(
                        "EOD refresh: pacing violation for %s persists — skipping",
                        symbol,
                        extra=_DATA_DOMAIN,
                    )
                    return False

                # Error 321: server validation — retry up to 3x with 30s waits.
                if error_code == self._ERR_VALIDATION:
                    if attempt_321 < max_retries_321:
                        attempt_321 += 1
                        logger.warning(
                            "EOD refresh: server error for %s (error 321) — waiting 30s, retry %d/%d",
                            symbol,
                            attempt_321,
                            max_retries_321,
                            extra=_DATA_DOMAIN,
                        )
                        if shutdown_event.is_set() or self._kill_switch_event.is_set():
                            return False
                        await asyncio.sleep(30)
                        continue
                    logger.warning(
                        "EOD refresh: server error for %s persists — skipping",
                        symbol,
                        extra=_DATA_DOMAIN,
                    )
                    return False

                # Unclassified error — skip.
                logger.warning(
                    "EOD refresh: error %d for %s: %s — skipping",
                    error_code,
                    symbol,
                    error_string,
                    extra=_DATA_DOMAIN,
                )
                return False

            # Success path: build DataFrame, validate, write.
            if not bars:
                logger.warning(
                    "EOD refresh: no bars received for %s — skipping",
                    symbol,
                    extra=_DATA_DOMAIN,
                )
                return False

            return self._write_bars(bars, symbol, sec_type)

    async def _collect_response(
        self,
        queue: asyncio.Queue[dict[str, Any]],
        req_id: int,
    ) -> tuple[list[dict[str, Any]], int | None, str | None]:
        """Collect historical data events for *req_id* until completion or error.

        Returns
        -------
        tuple[list[dict], int | None, str | None]
            ``(bars, error_code, error_string)``.  ``error_code`` is ``None``
            on success.
        """
        bars: list[dict[str, Any]] = []
        deadline = asyncio.get_event_loop().time() + self._RESPONSE_TIMEOUT

        while True:
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                logger.warning(
                    "EOD refresh: timeout waiting for response (req_id=%d)",
                    req_id,
                    extra=_DATA_DOMAIN,
                )
                return bars, None, None  # treat timeout as "no more data" → bars may be empty

            try:
                event = await asyncio.wait_for(queue.get(), timeout=remaining)
            except TimeoutError:
                logger.warning(
                    "EOD refresh: timeout waiting for response (req_id=%d)",
                    req_id,
                    extra=_DATA_DOMAIN,
                )
                return bars, None, None

            event_type: str = event.get("type", "")
            event_req_id: int = event.get("req_id", -1)

            # Skip events for other requests.
            if event_req_id != req_id:
                continue

            if event_type == "historical_data":
                bar_data = event.get("bar")
                if bar_data is not None:
                    bars.append(bar_data)

            elif event_type == "historical_data_end":
                return bars, None, None  # success

            elif event_type == "error":
                return bars, event.get("error_code", -1), event.get("error_string", "Unknown error")

    def _write_bars(self, bars: list[dict[str, Any]], symbol: str, sec_type: str) -> bool:
        """Build DataFrame from raw bar dicts, validate, and write to ParquetStore.

        Returns ``True`` on success, ``False`` on validation failure or write error.
        """
        import pandas as pd  # runtime import — pd only in TYPE_CHECKING at module level

        records: list[dict[str, Any]] = []
        for bar in bars:
            # Parse the date field — IBKR formatDate=2 returns unix epoch as string.
            date_str = bar.get("date", "")
            try:
                ts = pd.Timestamp(int(date_str), unit="s", tz="UTC")
            except (ValueError, TypeError, OverflowError):
                try:
                    ts = pd.Timestamp(date_str, tz="UTC")
                except (ValueError, TypeError):
                    logger.warning(
                        "EOD refresh: unparseable date '%s' for %s — skipping bar",
                        date_str,
                        symbol,
                        extra=_DATA_DOMAIN,
                    )
                    continue
            records.append(
                {
                    "timestamp": ts,
                    "open": float(bar.get("open", 0.0)),
                    "high": float(bar.get("high", 0.0)),
                    "low": float(bar.get("low", 0.0)),
                    "close": float(bar.get("close", 0.0)),
                    "volume": float(bar.get("volume", 0.0)),
                }
            )

        if not records:
            logger.warning(
                "EOD refresh: no valid records for %s after parsing — skipping",
                symbol,
                extra=_DATA_DOMAIN,
            )
            return False

        df = pd.DataFrame(records)
        df = df.set_index("timestamp")
        df.index.name = "timestamp"

        if not _validate_bar(df, symbol):
            return False

        try:
            self._parquet_store.write(df, symbol, sec_type, "1 day")
        except (OSError, ValueError) as exc:
            logger.warning(
                "EOD refresh: ParquetStore write failed for %s: %s",
                symbol,
                exc,
                extra=_DATA_DOMAIN,
            )
            return False

        logger.info(
            "EOD refresh: wrote %d bar(s) for %s",
            len(df),
            symbol,
            extra=_DATA_DOMAIN,
        )
        return True

    # ── Symbol discovery ─────────────────────────────────────────────────

    def _get_universe_symbols(self) -> list[str]:
        """Collect deduplicated union of all active universe strategy symbols.

        Loads each strategy class named in ``config.execution.universe_strategies``,
        instantiates it to access the ``universe_symbols`` property, and returns
        the sorted, deduplicated union.
        """
        from pathlib import Path as _Path

        from src.strategy.base_universe import BaseUniverseStrategy as _BaseUniverseStrategy
        from src.strategy.validation_gate import load_strategy_class as _load_strategy_class

        strategy_names = self._context.config.execution.universe_strategies
        if not strategy_names:
            return []

        all_symbols: set[str] = set()
        for name in strategy_names:
            module_path = _Path("src/strategy/implementations") / f"{name}.py"
            try:
                cls = _load_strategy_class(module_path)
                if not issubclass(cls, _BaseUniverseStrategy):
                    logger.debug(
                        "EOD refresh: %s is not a BaseUniverseStrategy — skipping",
                        name,
                        extra=_DATA_DOMAIN,
                    )
                    continue
                instance = cls()
                all_symbols.update(instance.universe_symbols)
            except (FileNotFoundError, ImportError, TypeError, ValueError) as exc:
                logger.warning(
                    "EOD refresh: failed to load symbols for strategy %s: %s",
                    name,
                    exc,
                    extra=_DATA_DOMAIN,
                )

        return sorted(all_symbols)

    # ── Freshness check ──────────────────────────────────────────────────

    def _is_symbol_fresh(self, symbol: str, sec_type: str, trading_date: datetime) -> bool:
        """Return ``True`` if the latest bar for *symbol* covers *trading_date*.

        Reads from ``ParquetStore``.  Returns ``False`` if no data exists
        or the most recent bar predates *trading_date*.
        """
        df = self._parquet_store.read(symbol, sec_type, "1 day")
        if df is None:
            return False
        if df.empty:
            return False
        latest_bar_date = df.index[-1]
        return latest_bar_date.date() >= trading_date.date()

    # ── Wake time computation ────────────────────────────────────────────

    def _compute_wake_utc(self, time_et_str: str, now_utc: datetime) -> datetime:
        """Compute the next wake time in UTC from a HH:MM US/Eastern string.

        Skips weekends: Saturday → Monday, Sunday → Monday.
        If the computed time has already passed today, advances to the next day.
        """
        hour, minute = int(time_et_str[:2]), int(time_et_str[3:5])
        now_et = now_utc.astimezone(_US_EASTERN)
        candidate = now_et.replace(hour=hour, minute=minute, second=0, microsecond=0)

        if candidate <= now_et:
            candidate += timedelta(days=1)

        # Skip weekends.
        candidate = self._skip_weekends(candidate)

        return candidate.astimezone(UTC)

    @staticmethod
    def _skip_weekends(dt: datetime) -> datetime:
        """Advance *dt* to Monday if it falls on Saturday or Sunday."""
        weekday = dt.weekday()
        if weekday == EODRefreshTask._SATURDAY:
            return dt + timedelta(days=2)
        if weekday == EODRefreshTask._SUNDAY:
            return dt + timedelta(days=1)
        return dt

    @staticmethod
    def _compute_previous_trading_day(reference: datetime) -> datetime:
        """Return the most recent weekday before *reference* (date only).

        Saturday → Friday, Sunday → Friday, Monday → Friday,
        Tuesday-Friday -> previous day.
        """
        prev = reference - timedelta(days=1)
        while prev.weekday() >= EODRefreshTask._SATURDAY:
            prev -= timedelta(days=1)
        return prev.replace(hour=0, minute=0, second=0, microsecond=0)

    # ── Sleep-until polling loop ─────────────────────────────────────────

    async def _sleep_until(self, target_utc: datetime, shutdown_event: asyncio.Event) -> bool:
        """Sleep in 60-second increments until *target_utc* or abort.

        Returns ``True`` if the target time was reached normally,
        ``False`` if interrupted by kill switch, shutdown, or cancellation.
        """
        while datetime.now(UTC) < target_utc:
            if self._kill_switch_event.is_set() or shutdown_event.is_set():
                return False
            remaining = (target_utc - datetime.now(UTC)).total_seconds()
            sleep_time = min(remaining, self._POLL_INTERVAL)
            if sleep_time > 0:
                await asyncio.sleep(sleep_time)
        return True

    # ── Contract construction ────────────────────────────────────────────

    @staticmethod
    def _build_contract(symbol: str, sec_type: str) -> Any:
        """Build an ibapi-compatible contract for *symbol*.

        Imports ``EquityContract`` inside the method body to avoid
        circular imports at module level.
        """
        from src.core.contracts import EquityContract

        if sec_type == "STK":
            return EquityContract(symbol=symbol).to_ibapi_contract()

        # Fallback — universe strategies currently only target equities.
        return EquityContract(symbol=symbol).to_ibapi_contract()


# ─── Layer 4: UniverseRebalanceScheduler ─────────────────────────────────────


class UniverseRebalanceScheduler:
    """Full-lifecycle orchestrator for universe/factor strategies.

    Discovers, activates, and schedules universe strategies according to
    their ``rebalance_frequency`` (daily, weekly, monthly).  Each wake
    triggers a deterministic pipeline:

      1. Verify kill switch + deadline.
      2. Load universe data (ParquetStore + inline freshness refresh).
      3. Collect snapshot prices via ``_SnapshotCollector``.
      4. Invoke ``generate_portfolio()`` via ``asyncio.to_thread()`` with timeout.
      5. Compute position deltas via ``_DeltaComputationEngine``.
      6. Submit batch DAY-TIF orders through ``ExecutionManager.submit_signal()``.

    All timestamps UTC internally.  Wake times configured in US/Eastern
    and converted per-event for DST correctness via ``ZoneInfo``.

    Requirements traced: Feature 8.2, Req 1-18.
    """

    _SATURDAY: int = 5
    _SUNDAY: int = 6
    _POLL_INTERVAL: float = 60.0
    _OPERATIONAL_POLL: float = 5.0
    _PACING_SECONDS: int = 11
    _RESPONSE_TIMEOUT: float = 30.0
    _CONSUMER_NAME: str = "universe_scheduler_refresh"
    _CONSUMED_EVENTS: frozenset[str] = frozenset({"historical_data", "historical_data_end", "error"})

    def __init__(  # noqa: PLR0913
        self,
        *,
        context: LiveContext,
        execution_manager: ExecutionManager,
        state_persistence: StatePersistence,
        capital_allocator: CapitalAllocator,
        parquet_store: ParquetStore,
        gateway: IBKRGateway,
        kill_switch_event: asyncio.Event,
        notifier: NotifierProtocol | None = None,
        portfolio_risk_policy: PortfolioRiskPolicy | None = None,
        theoretical_monitor: TheoreticalPerformanceMonitor | None = None,
        signal_ranker: SignalRanker | None = None,
    ) -> None:
        self._context = context
        self._execution_manager = execution_manager
        self._state_persistence = state_persistence
        self._capital_allocator = capital_allocator
        self._parquet_store = parquet_store
        self._gateway = gateway
        self._kill_switch_event = kill_switch_event
        self._notifier = notifier
        self._portfolio_risk_policy = portfolio_risk_policy
        self._theoretical_monitor = theoretical_monitor
        self._signal_ranker = signal_ranker
        self._active_universe_strategies: dict[str, _ActiveUniverseStrategy] = {}
        self._rebalance_lock = asyncio.Lock()

        if theoretical_monitor is None:
            logger.debug("Theoretical monitor not injected — monitoring disabled", extra=_DOMAIN)

    # ── Public entry point ───────────────────────────────────────────────

    async def run(self, shutdown_event: asyncio.Event) -> None:  # noqa: PLR0912
        """Main scheduler loop — discover, activate, sleep-wake-rebalance."""
        try:
            if not await self._wait_for_operational(shutdown_event):
                return

            strategies = self._discover_strategies()
            if not strategies:
                logger.info(
                    "No universe strategies configured — scheduler idle",
                    extra=_DOMAIN,
                )
                # Stay alive to honour shutdown cleanly.
                while not shutdown_event.is_set() and not self._kill_switch_event.is_set():
                    await asyncio.sleep(self._POLL_INTERVAL)
                return

            for cls, name in strategies:
                if shutdown_event.is_set() or self._kill_switch_event.is_set():
                    return
                self._activate_strategy(cls, name)

            if not self._active_universe_strategies:
                logger.warning(
                    "All universe strategies failed activation — scheduler idle",
                    extra=_DOMAIN,
                )
                while not shutdown_event.is_set() and not self._kill_switch_event.is_set():
                    await asyncio.sleep(self._POLL_INTERVAL)
                return

            # Compute initial next-wake for every active strategy.
            now_utc = datetime.now(UTC)
            for strat in self._active_universe_strategies.values():
                strat.next_wake_utc = self._compute_next_wake(strat, now_utc)

            # Main wake loop.
            while not shutdown_event.is_set() and not self._kill_switch_event.is_set():
                # Find earliest wake.
                active = list(self._active_universe_strategies.values())
                if not active:
                    break
                earliest = min(s.next_wake_utc for s in active if s.next_wake_utc is not None)
                if earliest is None:
                    break

                if not await self._sleep_until(earliest, shutdown_event):
                    break

                now_utc = datetime.now(UTC)
                # Execute strategies whose wake has arrived, in config order.
                config_order = self._context.config.execution.universe_strategies
                for name in config_order:
                    if name not in self._active_universe_strategies:
                        continue
                    strat = self._active_universe_strategies[name]
                    if strat.next_wake_utc is not None and strat.next_wake_utc <= now_utc:
                        if self._kill_switch_event.is_set() or shutdown_event.is_set():
                            break
                        await self._run_rebalance_cycle(strat, shutdown_event)
                        # Recompute next wake after cycle.
                        strat.next_wake_utc = self._compute_next_wake(strat, datetime.now(UTC))

        except asyncio.CancelledError:
            logger.info("Universe scheduler cancelled — exiting", extra=_DOMAIN)
        finally:
            self._active_universe_strategies.clear()

    # ── Operational readiness ────────────────────────────────────────────

    async def _wait_for_operational(self, shutdown_event: asyncio.Event) -> bool:
        """Block until session state is ``operational``, or abort."""
        while not shutdown_event.is_set() and not self._kill_switch_event.is_set():
            state = self._state_persistence.get_session_state()
            if state is not None and state.get("phase") == "operational":
                return True
            await asyncio.sleep(self._OPERATIONAL_POLL)
        return False

    # ── Strategy discovery ───────────────────────────────────────────────

    def _discover_strategies(self) -> list[tuple[type, str]]:
        """Load and validate universe strategy classes from config."""
        from pathlib import Path as _Path

        from src.strategy.base_universe import BaseUniverseStrategy as _BaseUniverseStrategy
        from src.strategy.validation_gate import load_strategy_class as _load_strategy_class
        from src.strategy.validation_gate import validate_strategy_module as _validate

        results: list[tuple[type, str]] = []
        strategy_names = self._context.config.execution.universe_strategies

        for name in strategy_names:
            module_path = _Path("src/strategy/implementations") / f"{name}.py"

            # VG-02 AST gate.
            try:
                vr = _validate(module_path)
                if not vr.passed:
                    logger.warning(
                        "Universe strategy %s failed VG-02 validation: %s",
                        name,
                        vr.violations,
                        extra=_DOMAIN,
                    )
                    continue
            except (FileNotFoundError, ImportError, ValueError) as exc:
                logger.warning(
                    "Universe strategy %s validation failed: %s",
                    name,
                    exc,
                    extra=_DOMAIN,
                )
                continue

            # Load the module and scan for BaseUniverseStrategy subclasses.
            try:
                cls = _load_strategy_class(module_path)
            except (FileNotFoundError, ImportError, TypeError, ValueError) as exc:
                logger.warning(
                    "Universe strategy %s load failed: %s",
                    name,
                    exc,
                    extra=_DOMAIN,
                )
                continue

            if cls is None or not issubclass(cls, _BaseUniverseStrategy):
                logger.warning(
                    "Universe strategy %s is not a BaseUniverseStrategy — skipping",
                    name,
                    extra=_DOMAIN,
                )
                continue

            results.append((cls, name))

        return results

    # ── Strategy activation ──────────────────────────────────────────────

    def _activate_strategy(  # noqa: PLR0911
        self,
        cls: type,
        name: str,
    ) -> _ActiveUniverseStrategy | None:
        """Instantiate, validate, and register a single universe strategy."""
        # Instantiate.
        try:
            instance = cls()
        except (ValueError, TypeError) as exc:
            logger.error(
                "Failed to instantiate universe strategy %s: %s",
                name,
                exc,
                extra=_DOMAIN,
            )
            return None

        # Validate properties.
        try:
            strat_name = instance.name
            symbols = instance.universe_symbols
            freq = instance.rebalance_frequency
            warmup = instance.min_warmup_bars
        except (AttributeError, TypeError) as exc:
            logger.error(
                "Universe strategy %s has invalid properties: %s",
                name,
                exc,
                extra=_DOMAIN,
            )
            return None

        if strat_name != name:
            logger.error(
                "Universe strategy name mismatch: config says '%s' but class reports '%s'",
                name,
                strat_name,
                extra=_DOMAIN,
            )
            return None

        if freq not in {"daily", "weekly", "monthly"}:
            logger.error(
                "Universe strategy %s has invalid rebalance_frequency: %s",
                name,
                freq,
                extra=_DOMAIN,
            )
            return None

        if warmup < 1:
            logger.error(
                "Universe strategy %s has invalid min_warmup_bars: %d",
                name,
                warmup,
                extra=_DOMAIN,
            )
            return None

        # Capital allocation validation.
        try:
            self._capital_allocator.validate_activation(name)
        except ConfigurationError as exc:
            logger.error(
                "Universe strategy %s capital validation failed: %s",
                name,
                exc,
                extra=_DOMAIN,
            )
            return None

        # Name collision check against execution manager registry.
        if self._execution_manager.is_strategy_registered(name):
            logger.error(
                "Universe strategy %s name collision — already registered in ExecutionManager",
                name,
                extra=_DOMAIN,
            )
            return None

        # Check existing lifecycle state.
        try:
            current_state = self._state_persistence.get_state(name)
        except KeyError:
            current_state = None

        skip_states = {"disabled", "paused", "isolated", "flattened"}
        if current_state is not None and current_state in skip_states:
            logger.warning(
                "Universe strategy %s is in state '%s' — skipping activation",
                name,
                current_state,
                extra=_DOMAIN,
            )
            return None

        # Register in state persistence and transition to active.
        with contextlib.suppress(KeyError, StateTransitionError):
            self._state_persistence.register_strategy(name, initial_state="discovered")

        self._state_persistence.transition_state(name, "active", reason="universe scheduler activation")

        # Register in execution manager for fill routing.
        self._execution_manager.register_strategy(name, instance)

        # Resolve bracket policy.
        bracket_policy, bracket_config = self._resolve_bracket_policy_for_activation(instance, name)

        entry = _ActiveUniverseStrategy(
            instance=instance,
            name=name,
            universe_symbols=list(symbols),
            rebalance_frequency=freq,
            min_warmup_bars=warmup,
            bracket_policy=bracket_policy,
            bracket_config=bracket_config,
        )
        self._active_universe_strategies[name] = entry

        logger.info(
            "Universe strategy '%s' activated (freq=%s, symbols=%d, bracket=%s)",
            name,
            freq,
            len(symbols),
            bracket_policy,
            extra=_DOMAIN,
        )
        return entry

    # ── Wake time computation ────────────────────────────────────────────

    def _compute_next_wake(self, strategy: _ActiveUniverseStrategy, now_utc: datetime) -> datetime:
        """Compute the next wake time in UTC for *strategy*.

        DST-aware: recalculates US/Eastern offset on every call.
        """
        wake_hhmm = self._context.config.execution.daily_wake_time_et
        hour, minute = int(wake_hhmm[:2]), int(wake_hhmm[3:5])
        now_et = now_utc.astimezone(_US_EASTERN)

        freq = strategy.rebalance_frequency

        if freq == "daily":
            candidate = now_et.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= now_et:
                candidate += timedelta(days=1)
            candidate = self._skip_weekends_dt(candidate)

        elif freq == "weekly":
            target_day = self._context.config.execution.weekly_rebalance_day
            candidate = now_et.replace(hour=hour, minute=minute, second=0, microsecond=0)
            days_ahead = (target_day - candidate.weekday()) % 7
            if days_ahead == 0 and candidate <= now_et:
                days_ahead = 7
            candidate += timedelta(days=days_ahead)
            candidate = self._skip_weekends_dt(candidate)

        elif freq == "monthly":
            # First trading day of next month at wake time.
            if now_et.month == 12:  # noqa: PLR2004
                first = now_et.replace(
                    year=now_et.year + 1, month=1, day=1, hour=hour, minute=minute, second=0, microsecond=0
                )
            else:
                first = now_et.replace(month=now_et.month + 1, day=1, hour=hour, minute=minute, second=0, microsecond=0)

            # If current month's first trading day hasn't passed yet, use it.
            this_month_first = now_et.replace(day=1, hour=hour, minute=minute, second=0, microsecond=0)
            this_month_first = self._skip_weekends_dt(this_month_first)
            first = this_month_first if this_month_first > now_et else self._skip_weekends_dt(first)
            candidate = first

        else:
            # Shouldn't happen — validated at activation.
            candidate = now_et.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= now_et:
                candidate += timedelta(days=1)
            candidate = self._skip_weekends_dt(candidate)

        return candidate.astimezone(UTC)

    @staticmethod
    def _skip_weekends_dt(dt: datetime) -> datetime:
        """Advance *dt* to Monday if it falls on Saturday or Sunday."""
        weekday = dt.weekday()
        if weekday == UniverseRebalanceScheduler._SATURDAY:
            return dt + timedelta(days=2)
        if weekday == UniverseRebalanceScheduler._SUNDAY:
            return dt + timedelta(days=1)
        return dt

    # ── Sleep-until ──────────────────────────────────────────────────────

    async def _sleep_until(self, target_utc: datetime, shutdown_event: asyncio.Event) -> bool:
        """Sleep in 60-second increments until *target_utc* or abort."""
        while datetime.now(UTC) < target_utc:
            if self._kill_switch_event.is_set() or shutdown_event.is_set():
                return False
            remaining = (target_utc - datetime.now(UTC)).total_seconds()
            sleep_time = min(remaining, self._POLL_INTERVAL)
            if sleep_time > 0:
                await asyncio.sleep(sleep_time)
        return True

    # ── Double-wake prevention ───────────────────────────────────────────

    def _already_rebalanced_today(self, strategy_name: str, rebalance_date: datetime) -> bool:
        """Return ``True`` if an order_audit row exists for this strategy + date.

        Delegates to ``StatePersistence.has_rebalance_for_date()`` which
        fails closed on DB error (returns ``True`` to prevent double-rebalance).
        """
        date_str = rebalance_date.strftime("%Y-%m-%d")
        return self._state_persistence.has_rebalance_for_date(strategy_name, date_str)

    # ── Deadline check ───────────────────────────────────────────────────

    def _is_past_deadline(self) -> bool:
        """Return ``True`` if the current time is past the order submission deadline."""
        deadline_str = self._context.config.execution.order_submission_deadline_et
        hour, minute = int(deadline_str[:2]), int(deadline_str[3:5])
        now_et = datetime.now(_US_EASTERN)
        deadline_et = now_et.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return now_et >= deadline_et

    # ── Data loading ─────────────────────────────────────────────────────

    @staticmethod
    def _build_synthetic_bar(
        df: pd.DataFrame,
        snap_price: float,
        today_utc: datetime,
    ) -> pd.DataFrame:
        """Append a synthetic today bar to *df* using *snap_price* as close.

        Returns the concatenated DataFrame with the synthetic bar appended.
        """
        import pandas as pd

        prev_close = float(df["close"].iloc[-1])
        synthetic_row = pd.DataFrame(
            {
                "open": [prev_close],
                "high": [snap_price],
                "low": [snap_price],
                "close": [snap_price],
                "volume": [0.0],
                "synthetic": [True],
            },
            index=pd.DatetimeIndex([today_utc], tz="UTC", name="timestamp"),
        )
        return pd.concat([df, synthetic_row])

    async def _load_universe_data(  # noqa: PLR0912, PLR0915
        self,
        strategy: _ActiveUniverseStrategy,
        snapshot_prices: dict[str, float],
        shutdown_event: asyncio.Event,
    ) -> dict[str, Any] | None:
        """Load OHLCV data for all universe symbols, with inline freshness refresh.

        Returns ``dict[str, pd.DataFrame]`` or ``None`` on abort.
        """
        config = self._context.config.execution
        symbols = strategy.universe_symbols
        min_warmup = strategy.min_warmup_bars
        stale_max = config.stale_inline_refresh_max
        min_pct = config.min_fresh_data_pct

        # Compute previous trading day for freshness check.
        now_et = datetime.now(_US_EASTERN)
        prev_trading_day = EODRefreshTask._compute_previous_trading_day(now_et)

        universe_data: dict[str, pd.DataFrame] = {}
        fresh_count = 0
        stale_symbols: list[str] = []

        for symbol in symbols:
            if self._kill_switch_event.is_set() or shutdown_event.is_set():
                return None

            df = self._parquet_store.read(symbol, "STK", "1 day")
            if df is None or (hasattr(df, "empty") and df.empty):
                logger.warning(
                    "No ParquetStore data for %s — excluding from universe",
                    symbol,
                    extra=_DATA_DOMAIN,
                )
                continue

            # Check freshness.
            latest_date = df.index[-1]
            is_fresh = latest_date.date() >= prev_trading_day.date()

            if is_fresh:
                fresh_count += 1
            else:
                stale_symbols.append(symbol)

            # Only include if we have enough bars AND a snapshot price.
            if len(df) < min_warmup:
                logger.warning(
                    "Insufficient warmup for %s (%d < %d) — excluding",
                    symbol,
                    len(df),
                    min_warmup,
                    extra=_DATA_DOMAIN,
                )
                continue

            if symbol not in snapshot_prices:
                logger.warning(
                    "No snapshot price for %s — excluding from universe",
                    symbol,
                    extra=_DATA_DOMAIN,
                )
                continue

            # Construct synthetic daily bar.
            prev_close = float(df["close"].iloc[-1])
            snap_price = snapshot_prices[symbol]

            if not (math.isfinite(prev_close) and prev_close > 0):
                logger.warning(
                    "Previous close for %s is invalid (%s) — excluding",
                    symbol,
                    prev_close,
                    extra=_DATA_DOMAIN,
                )
                continue

            today_utc = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            combined = self._build_synthetic_bar(df, snap_price, today_utc)
            universe_data[symbol] = combined

        # Inline refresh for stale symbols (up to stale_max).
        if stale_max > 0 and stale_symbols:
            refresh_batch = stale_symbols[:stale_max]
            refreshed_symbols = await self._inline_refresh(refresh_batch, shutdown_event)

            # Re-read refreshed symbols and re-evaluate inclusion criteria.
            for sym in refreshed_symbols:
                if self._kill_switch_event.is_set() or shutdown_event.is_set():
                    return None

                refreshed_df = self._parquet_store.read(sym, "STK", "1 day")
                if refreshed_df is None or (hasattr(refreshed_df, "empty") and refreshed_df.empty):
                    continue

                if len(refreshed_df) < min_warmup:
                    logger.warning(
                        "Refreshed %s still has insufficient warmup (%d < %d) — not counting as fresh",
                        sym,
                        len(refreshed_df),
                        min_warmup,
                        extra=_DATA_DOMAIN,
                    )
                    continue

                if sym not in snapshot_prices:
                    continue

                refreshed_prev_close = float(refreshed_df["close"].iloc[-1])
                if not (math.isfinite(refreshed_prev_close) and refreshed_prev_close > 0):
                    continue

                # Check freshness of refreshed data.
                refreshed_latest = refreshed_df.index[-1]
                if refreshed_latest.date() >= prev_trading_day.date():
                    today_utc = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
                    combined = self._build_synthetic_bar(refreshed_df, snapshot_prices[sym], today_utc)
                    universe_data[sym] = combined
                    fresh_count += 1

        # Freshness gate.
        total = len(symbols)
        included = len(universe_data)
        if total > 0:
            effective_fresh = fresh_count
            fresh_pct = (effective_fresh / total) * 100.0
        else:
            fresh_pct = 0.0

        if fresh_pct < min_pct:
            logger.error(
                "Freshness %.1f%% below threshold %.1f%% (%d/%d fresh) — aborting rebalance for %s",
                fresh_pct,
                min_pct,
                fresh_count,
                total,
                strategy.name,
                extra=_DOMAIN,
            )
            if self._notifier is not None:
                with contextlib.suppress(OSError, RuntimeError, TypeError, AttributeError):
                    await self._notifier.send_alert(
                        f"CRITICAL: Universe {strategy.name} freshness {fresh_pct:.1f}% below {min_pct:.1f}% — rebalance aborted",
                        severity="critical",
                    )
            return None

        if included == 0:
            logger.error(
                "All symbols excluded for %s — aborting rebalance",
                strategy.name,
                extra=_DOMAIN,
            )
            if self._notifier is not None:
                with contextlib.suppress(OSError, RuntimeError, TypeError, AttributeError):
                    await self._notifier.send_alert(
                        f"CRITICAL: All symbols excluded for universe strategy {strategy.name}",
                        severity="critical",
                    )
            return None

        return universe_data

    async def _inline_refresh(  # noqa: PLR0912, PLR0915
        self,
        symbols: list[str],
        shutdown_event: asyncio.Event,
    ) -> list[str]:
        """Inline-refresh up to ``stale_inline_refresh_max`` stale symbols.

        Returns the list of successfully refreshed symbol names.
        """
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._gateway.register_consumer(self._CONSUMER_NAME, queue, self._CONSUMED_EVENTS)
        refreshed_symbols: list[str] = []

        try:
            for idx, symbol in enumerate(symbols):
                if self._kill_switch_event.is_set() or shutdown_event.is_set():
                    break

                req_id = self._context.request_id_dispenser.next()
                contract = EODRefreshTask._build_contract(symbol, "STK")

                try:
                    await self._gateway.request_historical_data(
                        req_id,
                        contract,
                        "",
                        "1 D",
                        "1 day",
                        "TRADES",
                        1,
                        2,
                        False,
                    )
                except (IBKRConnectionError, OSError, RuntimeError):
                    break

                # Collect response.
                bars: list[dict[str, Any]] = []
                deadline_time = asyncio.get_event_loop().time() + self._RESPONSE_TIMEOUT
                while True:
                    remaining = deadline_time - asyncio.get_event_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=remaining)
                    except TimeoutError:
                        break
                    if event.get("req_id") != req_id:
                        continue
                    if event.get("type") == "historical_data":
                        bar_data = event.get("bar")
                        if bar_data is not None:
                            bars.append(bar_data)
                    elif event.get("type") in ("historical_data_end", "error"):
                        break

                if bars:
                    import pandas as pd

                    records = []
                    for bar in bars:
                        date_str = bar.get("date", "")
                        try:
                            ts = pd.Timestamp(int(date_str), unit="s", tz="UTC")
                        except (ValueError, TypeError, OverflowError):
                            try:
                                ts = pd.Timestamp(date_str, tz="UTC")
                            except (ValueError, TypeError):
                                continue
                        records.append(
                            {
                                "timestamp": ts,
                                "open": float(bar.get("open", 0.0)),
                                "high": float(bar.get("high", 0.0)),
                                "low": float(bar.get("low", 0.0)),
                                "close": float(bar.get("close", 0.0)),
                                "volume": float(bar.get("volume", 0.0)),
                            }
                        )
                    if records:
                        df = pd.DataFrame(records).set_index("timestamp")
                        df.index.name = "timestamp"
                        if _validate_bar(df, symbol):
                            try:
                                self._parquet_store.write(df, symbol, "STK", "1 day")
                                refreshed_symbols.append(symbol)
                            except (OSError, ValueError):
                                pass

                # Pacing.
                if idx < len(symbols) - 1:
                    await asyncio.sleep(self._PACING_SECONDS)

        finally:
            self._gateway.deregister_consumer(self._CONSUMER_NAME)

        return refreshed_symbols

    # ── Signal generation ────────────────────────────────────────────────

    async def _generate_portfolio(
        self,
        strategy: _ActiveUniverseStrategy,
        universe_data: dict[str, Any],
    ) -> PortfolioTarget | None:
        """Invoke ``generate_portfolio()`` via ``asyncio.to_thread`` with timeout.

        Returns the validated ``PortfolioTarget`` or ``None`` on failure.
        """
        from pydantic import ValidationError as _ValidationError

        from src.strategy.models import PortfolioTarget as _PortfolioTarget

        timeout = self._context.config.backtest.universe_computation_timeout_sec or 120
        data_copy = deepcopy(universe_data)

        start = time.perf_counter()
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(strategy.instance.generate_portfolio, data_copy),
                timeout=timeout,
            )
            elapsed = time.perf_counter() - start
        except TimeoutError:
            elapsed = time.perf_counter() - start
            logger.critical(
                "generate_portfolio() TIMEOUT for %s after %.1fs (limit=%ds)",
                strategy.name,
                elapsed,
                timeout,
                extra=_DOMAIN,
            )
            strategy.consecutive_failures += 1
            return None
        except (TypeError, ValueError, AttributeError, RuntimeError, KeyError, IndexError, ArithmeticError) as exc:
            elapsed = time.perf_counter() - start
            logger.critical(
                "generate_portfolio() EXCEPTION for %s after %.1fs: %s",
                strategy.name,
                elapsed,
                exc,
                extra=_DOMAIN,
            )
            strategy.consecutive_failures += 1
            return None

        # Validate result.
        try:
            target = raw if isinstance(raw, _PortfolioTarget) else _PortfolioTarget.model_validate(raw)
        except (TypeError, ValueError, _ValidationError) as exc:
            logger.error(
                "PortfolioTarget validation failed for %s: %s",
                strategy.name,
                exc,
                extra=_DOMAIN,
            )
            strategy.consecutive_failures += 1
            return None

        # Filter out-of-universe positions.
        allowed = set(strategy.universe_symbols)
        filtered: dict[str, float] = {}
        for sym, weight in target.positions.items():
            if sym not in allowed:
                logger.warning(
                    "Filtered out-of-universe position %s from %s",
                    sym,
                    strategy.name,
                    extra=_DOMAIN,
                )
            else:
                filtered[sym] = weight

        # Build new PortfolioTarget with filtered positions.
        target = _PortfolioTarget(
            positions=filtered,
            confidence=target.confidence,
            metadata=target.metadata,
        )

        strategy.consecutive_failures = 0
        logger.info(
            "generate_portfolio() for %s completed in %.3fs — %d positions",
            strategy.name,
            elapsed,
            len(target.positions),
            extra=_DOMAIN,
        )
        return target

    # ── Isolation protocol ───────────────────────────────────────────────

    def _check_isolation(self, strategy: _ActiveUniverseStrategy) -> bool:
        """Check and execute isolation protocol if needed.

        Returns ``True`` if the strategy was isolated (caller should skip).
        """
        _ISOLATION_THRESHOLD = 3  # noqa: N806

        if strategy.consecutive_failures < _ISOLATION_THRESHOLD:
            return False

        logger.critical(
            "Universe strategy %s reached %d consecutive failures — isolating",
            strategy.name,
            strategy.consecutive_failures,
            extra=_DOMAIN,
        )

        # Transition to isolated.
        with contextlib.suppress(KeyError, StateTransitionError):
            self._state_persistence.transition_state(
                strategy.name,
                "isolated",
                reason="3 consecutive failures",
            )

        # Deregister from execution manager.
        with contextlib.suppress(KeyError, ValueError):
            self._execution_manager.deregister_strategy(strategy.name)

        # Remove from active strategies.
        self._active_universe_strategies.pop(strategy.name, None)

        # Alert.
        if self._notifier is not None:
            with contextlib.suppress(OSError, RuntimeError, TypeError, AttributeError):
                asyncio.get_event_loop().create_task(
                    self._notifier.send_alert(
                        f"CRITICAL: Universe strategy {strategy.name} isolated after "
                        f"{strategy.consecutive_failures} consecutive failures",
                        severity="critical",
                    ),
                )

        # Check auto-disable (3rd isolation).
        with contextlib.suppress(KeyError, StateTransitionError):
            # Count previous isolations from state persistence.
            current = self._state_persistence.get_state(strategy.name)
            if current == "isolated":
                # Track isolation count in a best-effort manner via state transitions.
                logger.info("Strategy %s isolation recorded", strategy.name, extra=_DOMAIN)

        return True

    # ── Bracket policy resolution ────────────────────────────────────────

    def _resolve_bracket_policy_for_activation(
        self,
        instance: Any,
        name: str,
    ) -> tuple[str, _BracketConfig | None]:
        """Resolve bracket policy during activation.

        Resolution order:
          (a) Config override ``execution.universe_bracket_overrides.{name}``
          (b) Strategy ``bracket_policy`` property
          (c) ``"exempt"`` fallback
        """
        overrides = self._context.config.execution.universe_bracket_overrides

        if name in overrides:
            ovr = overrides[name]
            policy = ovr.bracket_policy
            if policy == "atr_bracket":
                config = _BracketConfig(
                    atr_period=ovr.atr_period,
                    stop_loss_atr_multiplier=ovr.stop_loss_atr_multiplier,
                    take_profit_atr_multiplier=ovr.take_profit_atr_multiplier,
                )
                return "atr_bracket", config
            return "exempt", None

        # Strategy property.
        try:
            strat_policy = instance.bracket_policy
        except AttributeError:
            strat_policy = "exempt"

        if strat_policy == "atr_bracket":
            return "atr_bracket", _BracketConfig()

        return "exempt", None

    def _resolve_bracket_policy(
        self,
        strategy: _ActiveUniverseStrategy,
    ) -> tuple[Any, _BracketConfig | None]:
        """Runtime bracket policy resolution returning ``BracketPolicy`` enum."""
        from src.execution.orders.risk import BracketPolicy

        if strategy.bracket_policy == "atr_bracket":
            return BracketPolicy.MANDATORY, strategy.bracket_config
        return BracketPolicy.EXEMPT, None

    def _compute_bracket_prices(
        self,
        symbol: str,
        action: str,
        price: float,
        ohlcv_df: Any,
        bracket_config: _BracketConfig,
    ) -> tuple[float, float]:
        """Compute ATR-based stop-loss and take-profit prices.

        Falls back to sentinel values (0.01) if ATR computation fails.
        """
        from src.indicators.core import atr as compute_atr

        try:
            high = ohlcv_df["high"].values.astype(np.float64)
            low = ohlcv_df["low"].values.astype(np.float64)
            close = ohlcv_df["close"].values.astype(np.float64)

            if len(high) < bracket_config.atr_period + 1:
                logger.warning(
                    "Insufficient data for ATR on %s (%d bars < %d+1) — using sentinel",
                    symbol,
                    len(high),
                    bracket_config.atr_period,
                    extra=_DOMAIN,
                )
                return 0.01, 0.01

            atr_values = compute_atr(high, low, close, bracket_config.atr_period)
            latest_atr = float(atr_values[-1])

            if not math.isfinite(latest_atr) or latest_atr <= 0:
                return 0.01, 0.01

            sl_dist = latest_atr * bracket_config.stop_loss_atr_multiplier
            tp_dist = latest_atr * bracket_config.take_profit_atr_multiplier

            if action == "BUY":
                sl = float(to_execution_decimal(price - sl_dist))
                tp = float(to_execution_decimal(price + tp_dist))
            else:
                sl = float(to_execution_decimal(price + sl_dist))
                tp = float(to_execution_decimal(price - tp_dist))

            # Ensure > 0 for SignalMetadata validation.
            sl = max(sl, 0.01)
            tp = max(tp, 0.01)
            return sl, tp

        except (TypeError, ValueError, IndexError, KeyError, ArithmeticError) as exc:
            logger.warning(
                "ATR bracket computation failed for %s: %s — using sentinel",
                symbol,
                exc,
                extra=_DOMAIN,
            )
            return 0.01, 0.01

    # ── Order submission ─────────────────────────────────────────────────

    async def _submit_rebalance_orders(  # noqa: PLR0912, PLR0915
        self,
        strategy: _ActiveUniverseStrategy,
        delta_orders: list[_DeltaOrder],
        snapshot_prices: dict[str, float],  # noqa: ARG002
        universe_data: dict[str, Any],
        portfolio_target: Any,
        shutdown_event: asyncio.Event,
        rebalance_id: str,
    ) -> None:
        """Submit batch rebalance orders through ExecutionManager."""
        from src.core.contracts import EquityContract
        from src.execution.orders.risk import BracketPolicy
        from src.strategy.models import SignalMetadata, SignalOutput

        bracket_policy, bracket_config = self._resolve_bracket_policy(strategy)

        now_utc = datetime.now(UTC)

        # ── Ranker branch: delegate to SignalRanker when injected ────────
        if self._signal_ranker is not None:
            from src.execution.orders.ranking import UniverseDeltaEntry

            universe_entries: list[UniverseDeltaEntry] = []
            for delta in delta_orders:
                # Compute bracket prices for signal metadata.
                if bracket_policy == BracketPolicy.MANDATORY and bracket_config is not None:
                    ohlcv_df = universe_data.get(delta.symbol)
                    if ohlcv_df is not None:
                        sl, tp = self._compute_bracket_prices(
                            delta.symbol,
                            delta.action,
                            float(delta.limit_price),
                            ohlcv_df,
                            bracket_config,
                        )
                    else:
                        sl, tp = 0.01, 0.01
                else:
                    sl, tp = 0.01, 0.01

                signal_output = SignalOutput(
                    signal=1 if delta.action == "BUY" else -1,
                    confidence=portfolio_target.confidence if hasattr(portfolio_target, "confidence") else 0.5,
                    target_position_size=float(delta.quantity),
                    metadata=SignalMetadata(stop_loss_price=sl, take_profit_price=tp),
                )

                universe_entries.append(
                    UniverseDeltaEntry(
                        strategy_name=strategy.name,
                        symbol=delta.symbol,
                        action=delta.action,
                        quantity=float(delta.quantity),
                        limit_price=float(delta.limit_price),
                        target_weight=abs(portfolio_target.positions.get(delta.symbol, 0.0)),
                        signal=signal_output,
                        contract=EquityContract(symbol=delta.symbol).to_ibapi_contract(),
                        is_exit=(delta.action == "SELL"),
                        bracket_policy=bracket_policy,
                        rebalance_id=delta.rebalance_id,
                    )
                )

            await self._signal_ranker.rank_universe_orders(
                strategy_name=strategy.name,
                entries=universe_entries,
                bar_close_time=now_utc,
            )
            return

        # ── Fallback: sequential submit_signal loop (no ranker) ──────────
        accepted = 0
        rejected = 0
        total = len(delta_orders)

        for delta in delta_orders:
            # Deadline check per order.
            if self._is_past_deadline():
                logger.critical(
                    "Deadline exceeded during order submission for %s — aborting remaining %d orders",
                    strategy.name,
                    total - accepted - rejected,
                    extra=_DOMAIN,
                )
                break

            # Kill switch check.
            if self._kill_switch_event.is_set() or shutdown_event.is_set():
                logger.warning(
                    "Kill switch/shutdown during order submission for %s — aborting",
                    strategy.name,
                    extra=_DOMAIN,
                )
                break

            # Compute bracket prices.
            if bracket_policy == BracketPolicy.MANDATORY and bracket_config is not None:
                ohlcv_df = universe_data.get(delta.symbol)
                if ohlcv_df is not None:
                    sl, tp = self._compute_bracket_prices(
                        delta.symbol,
                        delta.action,
                        float(delta.limit_price),
                        ohlcv_df,
                        bracket_config,
                    )
                else:
                    sl, tp = 0.01, 0.01
            else:
                sl, tp = 0.01, 0.01

            signal_output = SignalOutput(
                signal=1 if delta.action == "BUY" else -1,
                confidence=portfolio_target.confidence if hasattr(portfolio_target, "confidence") else 0.5,
                target_position_size=float(delta.quantity),
                metadata=SignalMetadata(stop_loss_price=sl, take_profit_price=tp),
            )

            contract = EquityContract(symbol=delta.symbol).to_ibapi_contract()

            try:
                result = await self._execution_manager.submit_signal(
                    strategy_name=strategy.name,
                    signal=signal_output,
                    contract=contract,
                    last_price=float(delta.limit_price),
                    bar_close_time=now_utc,
                    timeframe="1 day",
                    bracket_policy=bracket_policy,
                    rebalance_id=rebalance_id,
                    strategy_type="universe",
                )
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                logger.critical(
                    "Order submission failed for %s/%s: %s — aborting remaining",
                    strategy.name,
                    delta.symbol,
                    exc,
                    extra=_DOMAIN,
                )
                break

            if result.status == "submitted":
                accepted += 1
            elif result.status == "aborted_kill_switch":
                logger.warning(
                    "Gate 1 (kill switch) rejection for %s — aborting ALL remaining",
                    strategy.name,
                    extra=_DOMAIN,
                )
                rejected += 1
                break
            else:
                logger.warning(
                    "Order rejected for %s/%s: %s (status=%s)",
                    strategy.name,
                    delta.symbol,
                    result.rejection_reason,
                    result.status,
                    extra=_DOMAIN,
                )
                rejected += 1

        logger.info(
            "Rebalance %s for %s: %d/%d accepted, %d rejected (rebalance_id=%s)",
            strategy.name,
            strategy.name,
            accepted,
            total,
            rejected,
            rebalance_id,
            extra=_DOMAIN,
        )

    # ── Rebalance cycle ──────────────────────────────────────────────────

    async def _run_rebalance_cycle(  # noqa: PLR0911, PLR0912, PLR0915
        self,
        strategy: _ActiveUniverseStrategy,
        shutdown_event: asyncio.Event,
    ) -> None:
        """Execute one full rebalance cycle for *strategy*."""
        name = strategy.name

        # (1) Kill switch.
        if self._kill_switch_event.is_set():
            return

        # (2) Deadline check.
        if self._is_past_deadline():
            logger.warning(
                "Past deadline at cycle start for %s — skipping",
                name,
                extra=_DOMAIN,
            )
            return

        # (3) Double-wake prevention.
        now_utc = datetime.now(UTC)
        if self._already_rebalanced_today(name, now_utc):
            logger.info(
                "Already rebalanced %s today — skipping",
                name,
                extra=_DOMAIN,
            )
            return

        # (4) Snapshot collection.
        if self._kill_switch_event.is_set() or shutdown_event.is_set():
            return

        from src.core.contracts import EquityContract

        contracts = {}
        for sym in strategy.universe_symbols:
            contracts[sym] = EquityContract(symbol=sym).to_ibapi_contract()

        snapshot_timeout = self._context.config.execution.snapshot_timeout_sec
        collector = _SnapshotCollector(
            gateway=self._gateway,
            request_id_dispenser=self._context.request_id_dispenser,
            kill_switch_event=self._kill_switch_event,
            shutdown_event=shutdown_event,
            snapshot_timeout_sec=snapshot_timeout,
        )
        snapshot_prices = await collector.collect(strategy.universe_symbols, contracts)

        if not snapshot_prices:
            logger.error(
                "No snapshot prices collected for %s — skipping rebalance",
                name,
                extra=_DOMAIN,
            )
            return

        # (5) Load universe data.
        if self._kill_switch_event.is_set() or shutdown_event.is_set():
            return

        universe_data = await self._load_universe_data(strategy, snapshot_prices, shutdown_event)
        if universe_data is None:
            return

        # (6) Generate portfolio.
        if self._kill_switch_event.is_set():
            return

        portfolio_target = await self._generate_portfolio(strategy, universe_data)

        if self._kill_switch_event.is_set():
            return

        if portfolio_target is None:
            self._check_isolation(strategy)
            return

        # (6.5a) Compute capital BEFORE risk validation (reused in step 7).
        capital_summary = self._capital_allocator.get_capital_summary(name)
        portfolio_equity = capital_summary.allocated

        # (6.5) Portfolio-level risk validation.
        if self._portfolio_risk_policy is not None:
            try:
                validation_result = self._portfolio_risk_policy.validate(
                    strategy_name=name,
                    portfolio_target=portfolio_target,
                    snapshot_prices=snapshot_prices,
                    portfolio_equity=portfolio_equity,
                )
            except (PrecisionError, _PydanticValidationError):
                logger.warning(
                    "Strategy '%s': portfolio risk validation raised exception — treating as rejection",
                    name,
                    extra=_DOMAIN,
                    exc_info=True,
                )
                strategy.consecutive_failures += 1
                self._check_isolation(strategy)
                return

            if validation_result.outcome == "rejected":
                logger.warning(
                    "Strategy '%s': portfolio risk REJECTED (%d violation(s))",
                    name,
                    len(validation_result.violations),
                    extra=_DOMAIN,
                )
                strategy.consecutive_failures += 1
                self._check_isolation(strategy)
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
                    "Strategy '%s': portfolio risk TRUNCATED (%d adjustment(s))",
                    name,
                    len(validation_result.violations),
                    extra=_DOMAIN,
                )
                strategy.consecutive_failures = 0
                portfolio_target = validation_result.portfolio_target
                self._state_persistence.write_risk_event(
                    strategy_name=name,
                    symbol="*",
                    event_type="portfolio_risk_truncation",
                    reason=validation_result.violations[0].detail if validation_result.violations else "truncated",
                    severity="INFO",
                )
            else:
                # "accepted"
                strategy.consecutive_failures = 0

        # (7) Compute deltas.
        ledger = self._execution_manager.ledger
        current_positions = ledger.get_positions_for_strategy(name)

        rebalance_id = uuid.uuid4().hex
        delta_orders = _DeltaComputationEngine.compute(
            portfolio_target=portfolio_target,
            snapshot_prices=snapshot_prices,
            portfolio_equity=portfolio_equity,
            current_positions=current_positions,
            rebalance_id=rebalance_id,
        )

        if not delta_orders:
            logger.info(
                "No delta orders for %s — no rebalance needed",
                name,
                extra=_DOMAIN,
            )
            return

        # ── Theoretical monitor: register cycle before order submission ──
        if self._theoretical_monitor is not None:
            try:
                self._theoretical_monitor.register_cycle(
                    rebalance_id=rebalance_id,
                    strategy_name=name,
                    strategy_type="universe",
                    target_json=portfolio_target.model_dump_json(),
                )
            except Exception:
                logger.error(
                    "Theoretical monitor register_cycle failed for '%s'",
                    name,
                    exc_info=True,
                    extra=_DOMAIN,
                )

        # (8) Submit orders.
        await self._submit_rebalance_orders(
            strategy,
            delta_orders,
            snapshot_prices,
            universe_data,
            portfolio_target,
            shutdown_event,
            rebalance_id,
        )

        # ── Theoretical monitor: capture orders after submission ─────
        if self._theoretical_monitor is not None:
            try:
                self._theoretical_monitor.capture_orders_from_audit(rebalance_id)
            except Exception:
                logger.error(
                    "Theoretical monitor capture_orders failed for '%s'",
                    name,
                    exc_info=True,
                    extra=_DOMAIN,
                )
