"""Universe strategy live execution - scheduler, EOD refresh, and internal models.

Hosts the ``UniverseRebalanceScheduler`` orchestrator, which rebalances before
the open on the closes of the last session, and the ``EODRefreshTask`` companion
(post-close ParquetStore refresh with optional morning retry).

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
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as datetime_time
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import numpy as np
from pydantic import ValidationError as _PydanticValidationError

from src.core.errors import ConfigurationError, IBKRConnectionError, IBKRError, PrecisionError, StateTransitionError
from src.core.precision import to_execution_decimal
from src.core.waiting import sleep_or_stop, sleep_until
from src.execution.orchestration import schedule as schedule_module


if TYPE_CHECKING:
    import pandas as pd

    from src.core.context import LiveContext
    from src.core.types import NotifierProtocol
    from src.data.historical.parquet_store import ParquetStore
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orchestration.capital import CapitalAllocator
    from src.execution.orchestration.schedule import MorningSchedule
    from src.execution.orders.execution import ExecutionManager, OrderResult, VirtualPosition
    from src.execution.orders.prices import PriceBook
    from src.execution.orders.ranking import SignalRanker
    from src.execution.orders.risk import DrawdownMonitor
    from src.execution.positions.portfolio_risk import PortfolioRiskPolicy
    from src.execution.state.state import StatePersistence
    from src.execution.theoretical_monitor import TheoreticalPerformanceMonitor
    from src.strategy.base_universe import BaseUniverseStrategy
    from src.strategy.models import PortfolioTarget, SignalOutput


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}
_DATA_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}
_ZERO: Decimal = Decimal("0")
"""Reusable zero constant for Decimal comparisons and defaults."""

_EXTRA_BARS = 50
"""Bars downloaded for a new symbol beyond the strategy's warm-up."""

_MAX_DOWNLOADS = 2
"""How often missing bars are asked for once enough symbols are complete."""

_NO_BRACKET = 0.01
"""Stands for "no stop or target" in signals, which require a positive price."""

_ACCEPTED = frozenset({"submitted", "no_delta"})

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
    limit_price: Decimal  # last close
    rebalance_id: str
    target: Decimal = _ZERO  # shares to hold afterwards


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
    consecutive_failures: int = 0


@dataclass(frozen=True)
class _WaitingBuys:
    """Buys of a rebalance that need the capital of its sells."""

    strategy: _ActiveUniverseStrategy
    orders: list[_DeltaOrder]
    sold: list[str]
    universe_data: dict[str, Any]
    portfolio_target: PortfolioTarget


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
            target=target_shares,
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


_DAILY_BAR_FINAL_ET = datetime_time(16, 15)
"""From then on, the daily bar of the current day counts as complete."""

_MAX_GAP_DAYS = 365


def _parse_bar_date(text: str) -> datetime | None:
    """Midnight UTC of a daily bar's day. IBKR sends ``20261228``, or epoch seconds."""
    try:
        if len(text) == len("20261228"):
            return datetime.strptime(text, "%Y%m%d").replace(tzinfo=UTC)
        return datetime.fromtimestamp(int(text), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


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

    It only saves time in the morning: the scheduler checks every symbol
    itself and downloads what is still missing.

    Gateway disconnect aborts the remaining batch immediately; error codes
    are handled per ``data_pipeline.md`` §8.

    Requirements traced: Req 10.1-10.15.
    """

    _CONSUMER_NAME: str = "eod_refresh"
    _CONSUMED_EVENTS: frozenset[str] = frozenset({"historical_data", "historical_data_end", "error"})
    _PACING_SECONDS: int = 11
    _RESPONSE_TIMEOUT: float = 30.0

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
    ) -> None:
        self._context = context
        self._gateway = gateway
        self._parquet_store = parquet_store
        self._kill_switch_event = kill_switch_event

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

                # 2. Sleep until wake.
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

                # 4. Primary refresh.
                success, total = await self._refresh_symbols(symbols, "STK", shutdown_event)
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
        success, total = await self._refresh_symbols(stale, sec_type, shutdown_event)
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
                    self._missing_duration(symbol, sec_type),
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

    def _missing_duration(self, symbol: str, sec_type: str) -> str:
        """How far back to ask, so that days without a refresh leave no gap."""
        stored = self._parquet_store.read(symbol, sec_type, "1 day")
        if stored is None or stored.empty:
            return "1 D"
        days = (datetime.now(UTC).date() - stored.index[-1].date()).days
        return f"{min(max(days, 1), _MAX_GAP_DAYS)} D"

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

        now_et = datetime.now(_US_EASTERN)
        records: list[dict[str, Any]] = []
        for bar in bars:
            ts = _parse_bar_date(str(bar.get("date", "")))
            if ts is None:
                logger.warning(
                    "EOD refresh: unparseable date '%s' for %s — skipping bar",
                    bar.get("date"),
                    symbol,
                    extra=_DATA_DOMAIN,
                )
                continue
            if ts.date() == now_et.date() and now_et.time() < _DAILY_BAR_FINAL_ET:
                continue  # still changing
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
        """Sleep until *target_utc* or abort.

        Returns ``True`` if the target time was reached normally,
        ``False`` if interrupted by kill switch, shutdown, or cancellation.
        """
        return await sleep_until(target_utc, self._kill_switch_event, shutdown_event)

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
    their ``rebalance_frequency`` (daily, weekly, monthly). ``MorningSchedule``
    says when. Each run, before the open:

      1. Loads daily bars up to the last session, downloading missing ones.
      2. Invokes ``generate_portfolio()`` via ``asyncio.to_thread()`` with timeout.
      3. Turns weights into share targets at the last closes.
      4. Sends the sells, and the buys that the free capital covers.
      5. Sends the other buys once the sells have filled.

    Requirements traced: Feature 8.2, Req 1-18.
    """

    _POLL_INTERVAL: float = 60.0
    _OPERATIONAL_POLL: float = 5.0

    def __init__(  # noqa: PLR0913
        self,
        *,
        context: LiveContext,
        execution_manager: ExecutionManager,
        state_persistence: StatePersistence,
        capital_allocator: CapitalAllocator,
        parquet_store: ParquetStore,
        schedule: MorningSchedule,
        requests: BrokerRequests,
        prices: PriceBook,
        equity_provider: DrawdownMonitor,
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
        self._schedule = schedule
        self._requests = requests
        self._prices = prices
        self._equity_provider = equity_provider
        self._kill_switch_event = kill_switch_event
        self._notifier = notifier
        self._portfolio_risk_policy = portfolio_risk_policy
        self._theoretical_monitor = theoretical_monitor
        self._signal_ranker = signal_ranker
        self._active_universe_strategies: dict[str, _ActiveUniverseStrategy] = {}

        if theoretical_monitor is None:
            logger.debug("Theoretical monitor not injected — monitoring disabled", extra=_DOMAIN)

    # ── Public entry point ───────────────────────────────────────────────

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Activate the strategies, then rebalance each on every morning it is due."""
        stop = (self._kill_switch_event, shutdown_event)
        try:
            if not await self._wait_for_operational(shutdown_event):
                return
            strategies = self._discover_strategies()
            for cls, name in strategies:
                self._activate_strategy(cls, name)
            if not self._active_universe_strategies:
                logger.log(
                    logging.WARNING if strategies else logging.INFO,
                    "No universe strategy is active — scheduler idle",
                    extra=_DOMAIN,
                )
                while await sleep_or_stop(self._POLL_INTERVAL, *stop):
                    pass
                return

            day: date | None = None
            while (day := await self._schedule.next_run(day, self._already_ran, *stop)) is not None:
                await self._run_morning(day, shutdown_event)
        except asyncio.CancelledError:
            logger.info("Universe scheduler cancelled — exiting", extra=_DOMAIN)
        finally:
            self._active_universe_strategies.clear()

    def _due(self, day: date) -> list[_ActiveUniverseStrategy]:
        """Strategies that rebalance on *day*, in config order."""
        active = self._active_universe_strategies
        return [
            active[name]
            for name in self._context.config.execution.universe_strategies
            if name in active
            and self._state_persistence.get_state(name) == "active"
            and self._schedule.is_due(active[name].rebalance_frequency, day)
        ]

    def _already_ran(self, day: date) -> bool:
        return all(self._state_persistence.last_run(strategy.name) == day for strategy in self._due(day))

    async def _run_morning(self, day: date, shutdown_event: asyncio.Event) -> None:
        """Rebalance every strategy that is due, then send the buys that had to wait for sells."""
        waiting: list[tuple[str, _WaitingBuys | None]] = []
        for strategy in self._due(day):
            if self._kill_switch_event.is_set() or shutdown_event.is_set():
                return
            done, buys = await self._run_rebalance_cycle(strategy, day, shutdown_event)
            if done:
                waiting.append((strategy.name, buys))
        await asyncio.gather(*(self._finish(name, buys, day, shutdown_event) for name, buys in waiting))

    async def _finish(self, name: str, buys: _WaitingBuys | None, day: date, shutdown_event: asyncio.Event) -> None:
        if buys is None or await self._buy_after_sells(buys, shutdown_event):
            self._state_persistence.record_run(name, day)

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
                if not vr.is_valid:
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

        if not self._state_persistence.activate_strategy(name):
            return None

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

    # ── Data loading ─────────────────────────────────────────────────────

    async def _load_universe_data(
        self, strategy: _ActiveUniverseStrategy, day: date, shutdown_event: asyncio.Event
    ) -> dict[str, pd.DataFrame] | None:
        """Daily bars up to the last session, for every symbol that has them.

        Downloads what is missing and asks again for bars that are late.
        Returns ``None`` if too few symbols have the last close, because the
        strategy would then rank an incomplete universe.
        """
        symbols, warmup = strategy.universe_symbols, strategy.min_warmup_bars
        needed_pct = self._context.config.execution.min_fresh_data_pct
        data: dict[str, pd.DataFrame] = {}
        downloads = 0
        while True:
            for symbol in symbols:
                if symbol not in data and (bars := self._completed_bars(symbol, warmup, day)) is not None:
                    data[symbol] = bars
            missing = [symbol for symbol in symbols if symbol not in data]
            enough = 100.0 * len(data) / len(symbols) >= needed_pct
            if not missing or not self._schedule.can_retry() or (enough and downloads >= _MAX_DOWNLOADS):
                break
            if downloads and not await sleep_or_stop(
                schedule_module.RETRY_SECONDS, self._kill_switch_event, shutdown_event
            ):
                return None
            await self._download(missing, warmup, day, shutdown_event)
            downloads += 1
            if self._kill_switch_event.is_set() or shutdown_event.is_set():
                return None

        if missing:
            logger.warning(
                "%s: these symbols have no complete data up to %s, so they are not traded today: %s",
                strategy.name,
                self._schedule.last_session,
                missing,
                extra=_DOMAIN,
            )
        if enough:
            return data
        message = (
            f"Universe strategy {strategy.name} does not rebalance on {day}: only {len(data)} of {len(symbols)} "
            f"symbols have the close of {self._schedule.last_session}, and it needs {needed_pct:.0f}%"
        )
        logger.critical(message, extra=_DOMAIN)
        self._record(strategy, "missed", reason=message)
        if self._notifier is not None:
            with contextlib.suppress(OSError, RuntimeError, TypeError, AttributeError):
                await self._notifier.send_alert("CRITICAL", "rebalance_skipped", message, strategy.name)
        return None

    def _completed_bars(self, symbol: str, warmup: int, day: date) -> pd.DataFrame | None:
        """Stored bars before *day*, or ``None`` if they are too few or lack the last session."""
        stored = self._parquet_store.read(symbol, "STK", "1 day")
        if stored is None or stored.empty:
            return None
        bars = stored[stored.index < datetime(day.year, day.month, day.day, tzinfo=UTC)]
        if len(bars) < warmup or bars.index[-1].date() != self._schedule.last_session:
            return None
        close = float(bars["close"].iloc[-1])
        if not (math.isfinite(close) and close > 0):
            return None
        if "synthetic" in bars.columns:  # downloads after the first have no such column
            bars = bars.assign(synthetic=bars["synthetic"].eq(True))
        return bars

    async def _download(self, symbols: list[str], warmup: int, day: date, shutdown_event: asyncio.Event) -> None:
        """Bring the stored daily bars of *symbols* up to date, while there is time before the deadline."""
        import pandas as pd

        from src.core.contracts import EquityContract

        for symbol in symbols:
            if not self._schedule.can_retry() or self._kill_switch_event.is_set() or shutdown_event.is_set():
                return
            stored = self._parquet_store.read(symbol, "STK", "1 day")
            sessions = warmup + _EXTRA_BARS
            if stored is not None and len(stored) >= warmup:
                sessions = max((day - stored.index[-1].date()).days, 1)
            try:
                bars = await self._requests.daily_bars(EquityContract(symbol=symbol).to_ibapi_contract(), sessions)
            except (IBKRError, TimeoutError) as exc:
                logger.warning("No daily bars of %s yet: %s", symbol, exc or "no answer", extra=_DATA_DOMAIN)
                continue
            frame = pd.DataFrame([bar for bar in bars if bar["timestamp"].date() < day])
            if frame.empty:
                continue
            frame = frame.set_index("timestamp")[["open", "high", "low", "close", "volume"]]
            if _validate_bar(frame, symbol):
                try:
                    self._parquet_store.write(frame, symbol, "STK", "1 day")
                except (OSError, ValueError):
                    logger.exception("Could not store the daily bars of %s", symbol, extra=_DATA_DOMAIN)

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
            self._record(strategy, "failed", reason=f"took longer than {timeout} s")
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
            self._record(strategy, "failed", reason=f"{type(exc).__name__}: {exc}")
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
            self._record(strategy, "failed", reason=f"invalid portfolio: {exc}")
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
            limit_prices=target.limit_prices,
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
                        "CRITICAL",
                        "strategy_isolated",
                        f"Universe strategy {strategy.name} isolated after "
                        f"{strategy.consecutive_failures} consecutive failures",
                        strategy.name,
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

    async def _submit_rebalance_orders(
        self,
        strategy: _ActiveUniverseStrategy,
        delta_orders: list[_DeltaOrder],
        universe_data: dict[str, Any],
        portfolio_target: PortfolioTarget,
        shutdown_event: asyncio.Event,
    ) -> _WaitingBuys | None:
        """Send the sells and every buy that fits the free capital. Returns the buys that must wait for the sells."""
        if self._signal_ranker is not None:
            await self._submit_ranked(strategy, delta_orders, universe_data, portfolio_target)
            for delta in delta_orders:
                self._record(strategy, "queued", delta)
            return None

        sells = [delta for delta in delta_orders if delta.action == "SELL"]
        waiting: list[_DeltaOrder] = []
        accepted = 0
        for sent, delta in enumerate(delta_orders):
            if self._schedule.is_past_deadline():
                logger.critical(
                    "%s: the deadline passed during the rebalance, %d of %d orders are not sent",
                    strategy.name,
                    len(delta_orders) - sent,
                    len(delta_orders),
                    extra=_DOMAIN,
                )
                self._record_unsent(strategy, delta_orders[sent:], "the deadline for orders has passed")
                break
            if self._kill_switch_event.is_set() or shutdown_event.is_set():
                logger.warning("%s: stopping, the rest of the rebalance is not sent", strategy.name, extra=_DOMAIN)
                self._record_unsent(strategy, delta_orders[sent:], "Atlas was stopping")
                break
            order: _DeltaOrder | None = delta
            if delta.action == "BUY":
                order = self._shrink_to_free_capital(strategy.name, delta)
                if sells and order != delta:
                    waiting.append(delta)
                    self._record(strategy, "waiting", delta, reason="needs the money from the sells")
                    continue
            if order is None:
                self._record(strategy, "skipped", delta, reason="not enough free capital for one share")
                continue
            try:
                result = await self._submit_delta(strategy, order, universe_data, portfolio_target)
            except (OSError, RuntimeError, ValueError, KeyError) as exc:
                self._record(strategy, "failed", delta, reason=f"{type(exc).__name__}: {exc}")
                self._record_unsent(strategy, delta_orders[sent + 1 :], "an earlier order could not be sent")
                logger.critical(
                    "%s: could not send the order for %s, the rest of the rebalance is not sent",
                    strategy.name,
                    delta.symbol,
                    exc_info=True,
                    extra=_DOMAIN,
                )
                break
            accepted += result.status in _ACCEPTED
            if result.status == "aborted_kill_switch":
                self._record_unsent(strategy, delta_orders[sent + 1 :], "kill switch")
                break
            if result.status not in _ACCEPTED:
                logger.warning(
                    "%s: order for %s not sent: %s",
                    strategy.name,
                    delta.symbol,
                    result.rejection_reason or result.status,
                    extra=_DOMAIN,
                )
        logger.info(
            "Rebalance of %s: %d of %d orders accepted, %d buys wait for the sells",
            strategy.name,
            accepted,
            len(delta_orders),
            len(waiting),
            extra=_DOMAIN,
        )
        if not waiting:
            return None
        return _WaitingBuys(strategy, waiting, [sell.symbol for sell in sells], universe_data, portfolio_target)

    async def _buy_after_sells(self, buys: _WaitingBuys, shutdown_event: asyncio.Event) -> bool:
        """Send buys once the sells that pay for them are done. Returns whether that happened."""
        name = buys.strategy.name
        await self._execution_manager.wait_for_exits(name, buys.sold)
        await self._refresh_equity()
        for sent, delta in enumerate(buys.orders):
            stopping = self._kill_switch_event.is_set() or shutdown_event.is_set()
            if stopping or self._state_persistence.get_state(name) != "active":
                logger.warning(
                    "%s: stopped or paused before these buys of the rebalance: %s",
                    name,
                    [order.symbol for order in buys.orders[sent:]],
                    extra=_DOMAIN,
                )
                self._record_unsent(buys.strategy, buys.orders[sent:], "stopped or paused before the sells were done")
                return False
            order = self._shrink_to_free_capital(name, delta)
            if order is None:
                self._record(buys.strategy, "skipped", delta, reason="not enough free capital for one share")
                continue
            result = await self._submit_delta(buys.strategy, order, buys.universe_data, buys.portfolio_target)
            if result.status not in _ACCEPTED:
                logger.warning(
                    "%s: buy of %s after the sells not sent: %s",
                    name,
                    delta.symbol,
                    result.rejection_reason or result.status,
                    extra=_DOMAIN,
                )
        return True

    async def _refresh_equity(self) -> None:
        """Size orders by the equity of this moment, not of the last regular check."""
        self._capital_allocator.update_account_equity(await self._equity_provider.get_equity())

    def _shrink_to_free_capital(self, strategy_name: str, buy: _DeltaOrder) -> _DeltaOrder | None:
        """The part of a buy that the strategy's capital covers now, or ``None`` if that is not one share.

        Prices move between the close and the open, so a fully invested
        portfolio rarely fits to the dollar.
        """
        free = self._capital_allocator.get_capital_summary(
            strategy_name
        ).available - self._execution_manager.reserved_capital(strategy_name, except_symbol=buy.symbol)
        affordable = Decimal(math.floor(max(free, _ZERO) / buy.limit_price))
        if affordable >= buy.quantity:
            return buy
        logger.info(
            "%s: capital for %s of %s %s",
            strategy_name,
            affordable,
            buy.quantity,
            buy.symbol,
            extra=_DOMAIN,
        )
        if affordable <= _ZERO:
            return None
        return replace(buy, quantity=affordable, target=buy.target - buy.quantity + affordable)

    async def _submit_delta(
        self,
        strategy: _ActiveUniverseStrategy,
        delta: _DeltaOrder,
        universe_data: dict[str, Any],
        portfolio_target: PortfolioTarget,
    ) -> OrderResult:
        from src.core.contracts import EquityContract

        bracket_policy, _config = self._resolve_bracket_policy(strategy)
        signal = self._build_signal(strategy, delta, universe_data, portfolio_target)
        result = await self._execution_manager.submit_signal(
            strategy_name=strategy.name,
            signal=signal,
            contract=EquityContract(symbol=delta.symbol),
            last_price=float(delta.limit_price),
            bar_close_time=datetime.now(UTC),
            timeframe="1 day",
            bracket_policy=bracket_policy,
            rebalance_id=delta.rebalance_id,
            strategy_type="universe",
            is_exit_order=delta.action == "SELL",
            before_open=True,
        )
        self._record(
            strategy, result.status, delta, reason=result.rejection_reason, signal=signal, order_id=result.order_id
        )
        return result

    def _record(
        self,
        strategy: _ActiveUniverseStrategy,
        outcome: str,
        delta: _DeltaOrder | None = None,
        *,
        reason: str | None = None,
        signal: SignalOutput | None = None,
        order_id: int | None = None,
    ) -> None:
        """Record what became of one wanted change, or of the whole run if *delta* is not given."""
        self._state_persistence.history.record_signal(
            strategy.name,
            outcome,
            reason=reason,
            strategy_type="universe",
            symbol=delta.symbol if delta is not None else None,
            signal=signal,
            target_quantity=float(delta.target) if delta is not None else None,
            last_price=float(delta.limit_price) if delta is not None else None,
            order_id=order_id,
            rebalance_id=delta.rebalance_id if delta is not None else None,
        )

    def _record_unsent(self, strategy: _ActiveUniverseStrategy, deltas: list[_DeltaOrder], reason: str) -> None:
        for delta in deltas:
            self._record(strategy, "skipped", delta, reason=reason)

    def _build_signal(
        self,
        strategy: _ActiveUniverseStrategy,
        delta: _DeltaOrder,
        universe_data: dict[str, Any],
        portfolio_target: PortfolioTarget,
    ) -> SignalOutput:
        """The wanted position as a signal. Universe strategies hold long positions or none."""
        from src.strategy.models import SignalMetadata, SignalOutput

        stop = target = _NO_BRACKET
        bracket_config = strategy.bracket_config
        if strategy.bracket_policy == "atr_bracket" and bracket_config is not None and delta.symbol in universe_data:
            stop, target = self._compute_bracket_prices(
                delta.symbol, "BUY", float(delta.limit_price), universe_data[delta.symbol], bracket_config
            )
        return SignalOutput(
            signal=1,
            confidence=portfolio_target.confidence,
            target_position_size=float(delta.target),
            metadata=SignalMetadata(
                stop_loss_price=stop,
                take_profit_price=target,
                limit_price=portfolio_target.limit_prices.get(delta.symbol) if delta.action == "BUY" else None,
            ),
        )

    async def _submit_ranked(
        self,
        strategy: _ActiveUniverseStrategy,
        delta_orders: list[_DeltaOrder],
        universe_data: dict[str, Any],
        portfolio_target: PortfolioTarget,
    ) -> None:
        """Hand the orders to the ranker, which skips buys that lack capital instead of waiting for the sells."""
        from src.core.contracts import EquityContract
        from src.execution.orders.ranking import UniverseDeltaEntry

        assert self._signal_ranker is not None
        bracket_policy, _config = self._resolve_bracket_policy(strategy)
        entries = [
            UniverseDeltaEntry(
                strategy_name=strategy.name,
                symbol=delta.symbol,
                action=delta.action,
                quantity=float(delta.quantity),
                limit_price=float(delta.limit_price),
                target_weight=abs(portfolio_target.positions.get(delta.symbol, 0.0)),
                signal=self._build_signal(strategy, delta, universe_data, portfolio_target),
                contract=EquityContract(symbol=delta.symbol),
                is_exit=(delta.action == "SELL"),
                bracket_policy=bracket_policy,
                rebalance_id=delta.rebalance_id,
            )
            for delta in delta_orders
        ]
        await self._signal_ranker.rank_universe_orders(
            strategy_name=strategy.name, entries=entries, bar_close_time=datetime.now(UTC)
        )

    # ── Rebalance cycle ──────────────────────────────────────────────────

    def _apply_risk_policy(
        self,
        strategy: _ActiveUniverseStrategy,
        portfolio_target: PortfolioTarget,
        closes: dict[str, float],
        portfolio_equity: Decimal,
    ) -> PortfolioTarget | None:
        """The target within the portfolio risk limits, or ``None`` if they reject it."""
        if self._portfolio_risk_policy is None:
            return portfolio_target
        name = strategy.name
        try:
            validation_result = self._portfolio_risk_policy.validate(
                strategy_name=name,
                portfolio_target=portfolio_target,
                snapshot_prices=closes,
                portfolio_equity=portfolio_equity,
            )
        except (PrecisionError, _PydanticValidationError):
            logger.warning(
                "Strategy '%s': portfolio risk validation raised exception — treating as rejection",
                name,
                extra=_DOMAIN,
                exc_info=True,
            )
            self._record(strategy, "rejected", reason="the portfolio risk check failed")
            strategy.consecutive_failures += 1
            self._check_isolation(strategy)
            return None

        if validation_result.outcome == "rejected":
            logger.warning(
                "Strategy '%s': portfolio risk REJECTED (%d violation(s))",
                name,
                len(validation_result.violations),
                extra=_DOMAIN,
            )
            strategy.consecutive_failures += 1
            self._check_isolation(strategy)
            reason = validation_result.violations[0].detail if validation_result.violations else "unknown"
            self._record(strategy, "rejected", reason=f"portfolio risk: {reason}")
            self._state_persistence.write_risk_event(
                strategy_name=name,
                symbol="*",
                event_type="portfolio_risk_rejection",
                reason=reason,
                severity="WARNING",
            )
            return None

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
        return portfolio_target

    async def _run_rebalance_cycle(  # noqa: PLR0911
        self, strategy: _ActiveUniverseStrategy, day: date, shutdown_event: asyncio.Event
    ) -> tuple[bool, _WaitingBuys | None]:
        """Rebalance *strategy* before the open of *day*.

        Returns whether it was carried out, and the buys that wait for sells.
        """
        name = strategy.name
        if self._kill_switch_event.is_set() or shutdown_event.is_set():
            return False, None

        universe_data = await self._load_universe_data(strategy, day, shutdown_event)
        if universe_data is None:
            return False, None
        closes: dict[str, float] = {}
        for symbol, bars in universe_data.items():
            closes[symbol] = float(bars["close"].iloc[-1])
            self._prices.update(symbol, closes[symbol], bars.index[-1].to_pydatetime())
        await self._refresh_equity()

        # (6) Generate portfolio.
        portfolio_target = await self._generate_portfolio(strategy, universe_data)

        if self._kill_switch_event.is_set():
            return False, None

        if portfolio_target is None:
            self._check_isolation(strategy)
            return False, None

        # (6.5a) Compute capital BEFORE risk validation (reused in step 7).
        capital_summary = self._capital_allocator.get_capital_summary(name)
        portfolio_equity = capital_summary.allocated

        portfolio_target = self._apply_risk_policy(strategy, portfolio_target, closes, portfolio_equity)
        if portfolio_target is None:
            return False, None

        # (7) Compute deltas.
        ledger = self._execution_manager.ledger
        without_data = set(strategy.universe_symbols) - closes.keys()
        current_positions = {
            symbol: position
            for symbol, position in ledger.get_positions_for_strategy(name).items()
            if symbol not in without_data  # missing data is no reason to sell
        }

        rebalance_id = uuid.uuid4().hex
        delta_orders = _DeltaComputationEngine.compute(
            portfolio_target=portfolio_target,
            snapshot_prices=closes,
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
            self._record(strategy, "no_signal", reason="the portfolio already matches the target")
            return True, None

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
        waiting = await self._submit_rebalance_orders(
            strategy, delta_orders, universe_data, portfolio_target, shutdown_event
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
        return True, waiting
