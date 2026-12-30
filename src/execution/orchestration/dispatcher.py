"""Strategy dispatcher — live strategy orchestration and computation budget enforcement.

Central orchestration class for live strategy execution.  Manages all active
strategies within an ``asyncio.TaskGroup``, wraps every ``generate_signals()``
invocation with timing measurement and Pydantic validation, enforces
computation budgets, implements surgical strategy isolation, and supports
dual dispatch modes (tick-based Mode A and historical-wake Mode B).

Feature 5.1 — Strategy Dispatcher & Computation Budget.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import logging
import math
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar
from zoneinfo import ZoneInfo

from src.core.const import BAR_PERIOD_SECONDS
from src.core.errors import ConfigurationError
from src.core.order_rules import shares_for_capital
from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    import pandas as pd

    from src.core.context import LiveContext
    from src.core.types import NotifierProtocol
    from src.data.live.feed_manager import FeedManager
    from src.execution.orchestration.capital import CapitalAllocator
    from src.execution.orchestration.daily_runner import DailyRunner
    from src.execution.orchestration.instruments import Instrument
    from src.execution.orders.execution import ExecutionManager
    from src.execution.orders.ranking import SignalRanker
    from src.execution.orders.risk import DrawdownMonitor
    from src.execution.state.state import StatePersistence
    from src.execution.theoretical_monitor import TheoreticalPerformanceMonitor
    from src.gateway.gateway import IBKRGateway
    from src.strategy.base import BaseStrategy
    from src.strategy.models import PositionView, SignalOutput


__all__: list[str] = [
    "ComputationBudgetEnforcer",
    "StrategyDispatcher",
]

logger = logging.getLogger(__name__)
_STRATEGY_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}
"""Logging domain tag for strategy dispatch operations (product_requirements.md §3)."""

_DATA_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}
"""Logging domain tag for data-layer operations within the dispatcher."""


_ZERO = Decimal(0)

_ORDER_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag for order management operations within the dispatcher."""


# ── ComputationBudgetEnforcer (Layer 1 — independent leaf class) ──────────────


class ComputationBudgetEnforcer:
    """Dual timing measurement and escalation state machine.

    Uses ``time.perf_counter_ns()`` for precise post-execution measurement
    and tracks consecutive violations per strategy.  Independent instances
    per strategy — no shared mutable state.

    The escalation progression is:

    - Within budget → counter reset to 0, result ``"ok"``.
    - Over budget, counter < ``disable_threshold`` → counter incremented,
      result ``"warn_skip"`` (signal discarded).
    - Over budget, counter >= ``disable_threshold`` → result ``"disable"``
      (strategy isolated).

    A separate hard safety net (``asyncio.wait_for``) at
    ``budget_ms * hard_kill_multiplier`` catches infinite loops — that path
    bypasses the escalation counter entirely and triggers immediate disable.

    Parameters
    ----------
    budget_ms
        Timeframe-proportional budget in milliseconds.  Must be > 0.
    hard_kill_multiplier
        Multiplier applied to *budget_ms* for the ``asyncio.wait_for``
        timeout (safety net).  Defaults to 2.0.
    warn_threshold
        Consecutive over-budget count at which signals start being
        discarded.  Defaults to 1 (first violation discards).
    disable_threshold
        Consecutive over-budget count that triggers strategy isolation.
        Defaults to 3.

    Raises
    ------
    ValueError
        If *budget_ms* <= 0, *hard_kill_multiplier* <= 0,
        *warn_threshold* < 1, or *disable_threshold* < 1.
    """

    __slots__ = (
        "_budget_ms",
        "_consecutive_violations",
        "_disable_threshold",
        "_hard_kill_multiplier",
        "_warn_threshold",
    )

    def __init__(
        self,
        budget_ms: int,
        hard_kill_multiplier: float = 2.0,
        warn_threshold: int = 1,
        disable_threshold: int = 3,
    ) -> None:
        if budget_ms <= 0:
            msg = f"budget_ms must be > 0, got {budget_ms}"
            raise ValueError(msg)
        if hard_kill_multiplier <= 0:
            msg = f"hard_kill_multiplier must be > 0, got {hard_kill_multiplier}"
            raise ValueError(msg)
        if warn_threshold < 1:
            msg = f"warn_threshold must be >= 1, got {warn_threshold}"
            raise ValueError(msg)
        if disable_threshold < 1:
            msg = f"disable_threshold must be >= 1, got {disable_threshold}"
            raise ValueError(msg)

        self._budget_ms: int = budget_ms
        self._hard_kill_multiplier: float = hard_kill_multiplier
        self._warn_threshold: int = warn_threshold
        self._disable_threshold: int = disable_threshold
        self._consecutive_violations: int = 0

    @property
    def consecutive_violations(self) -> int:
        """Current consecutive over-budget count."""
        return self._consecutive_violations

    @property
    def hard_kill_timeout_seconds(self) -> float:
        """Timeout for ``asyncio.wait_for()`` safety net.

        Returns *budget_ms* x *hard_kill_multiplier* converted to seconds.
        """
        return self._budget_ms * self._hard_kill_multiplier / 1000.0

    def check(self, elapsed_ns: int) -> str:
        """Evaluate elapsed time against budget.

        Parameters
        ----------
        elapsed_ns
            Wall-clock nanoseconds measured via ``time.perf_counter_ns()``.

        Returns
        -------
        str
            One of:

            - ``"ok"`` — within budget, counter reset to 0.
            - ``"warn_skip"`` — over budget, counter incremented and
              >= *warn_threshold*.  Signal should be discarded.
            - ``"disable"`` — counter reached *disable_threshold*.
              Strategy must be isolated.
        """
        elapsed_ms = elapsed_ns / 1_000_000

        if elapsed_ms <= self._budget_ms:
            self._consecutive_violations = 0
            return "ok"

        self._consecutive_violations += 1

        if self._consecutive_violations >= self._disable_threshold:
            return "disable"

        # warn_threshold defaults to 1, so any single violation triggers skip
        return "warn_skip"

    def reset(self) -> None:
        """Reset consecutive violation counter to zero.

        Called when a strategy is recovered from isolation.
        """
        self._consecutive_violations = 0


# ── _HistoricalBarFetcher (Layer 2 — independent leaf class) ─────────────────

# 11-second minimum between successive reqHistoricalData calls
# (data_pipeline.md §1).
_PACING_SECONDS: float = 11.0


class _HistoricalBarFetcher:
    """Lightweight Mode B historical bar collection.

    Allocates a req_id, calls ``gateway.request_historical_data()``,
    listens for events on a dedicated ``asyncio.Queue`` registered with
    the gateway, collects bars with timeout, and enforces 11s pacing.

    This is a private helper — NOT exported via ``__all__``.
    """

    __slots__ = (
        "_consumer_queue",
        "_gateway",
        "_request_id_dispenser",
    )

    def __init__(
        self,
        gateway: Any,
        request_id_dispenser: Any,
        consumer_queue: asyncio.Queue[dict[str, Any]],
    ) -> None:
        self._gateway: Any = gateway
        self._request_id_dispenser: Any = request_id_dispenser
        self._consumer_queue: asyncio.Queue[dict[str, Any]] = consumer_queue

    async def fetch_bars(
        self,
        contract: Any,
        bar_size_setting: str,
        duration_str: str,
        end_date_time: str = "",
        use_rth: int = 1,
        timeout_seconds: float = 60.0,
    ) -> list[dict[str, Any]]:
        """Fetch historical bars and enforce 11s pacing.

        Calls ``gateway.request_historical_data()``, collects
        ``historical_data`` events until ``historical_data_end`` arrives
        for the same *req_id*.  Converts bar timestamps to UTC-aware
        ``datetime`` objects and marks all bars ``synthetic=False``.

        Raises ``asyncio.TimeoutError`` if no ``historical_data_end``
        is received within *timeout_seconds*.

        After the request completes (success or timeout), enforces the
        mandatory 11-second IBKR pacing delay.
        """
        req_id: int = self._request_id_dispenser.next()
        bars: list[dict[str, Any]] = []

        await self._gateway.request_historical_data(
            req_id,
            contract,
            end_date_time,
            duration_str,
            bar_size_setting,
            "TRADES",
            use_rth,
            2,  # formatDate=2 → unix epoch seconds
            False,  # keepUpToDate=False
        )

        try:
            deadline = asyncio.get_event_loop().time() + timeout_seconds
            while True:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    raise TimeoutError

                try:
                    event = await asyncio.wait_for(
                        self._consumer_queue.get(),
                        timeout=remaining,
                    )
                except TimeoutError:
                    logger.warning(
                        "Historical data request %d timed out after %.1fs",
                        req_id,
                        timeout_seconds,
                        extra=_DATA_DOMAIN,
                    )
                    raise

                event_type = event.get("type", "")
                event_req_id = event.get("req_id")

                # Filter by req_id — ignore events for other requests
                if event_req_id != req_id:
                    continue

                if event_type == "historical_data":
                    raw_bar = event.get("bar", {})
                    bars.append(
                        {
                            "timestamp": _parse_bar_timestamp(raw_bar.get("date", "")),
                            "open": float(raw_bar.get("open", 0.0)),
                            "high": float(raw_bar.get("high", 0.0)),
                            "low": float(raw_bar.get("low", 0.0)),
                            "close": float(raw_bar.get("close", 0.0)),
                            "volume": float(raw_bar.get("volume", 0.0)),
                            "synthetic": False,
                        }
                    )
                elif event_type == "historical_data_end":
                    logger.debug(
                        "Historical data complete for req_id=%d (%d bars)",
                        req_id,
                        len(bars),
                        extra=_DATA_DOMAIN,
                    )
                    break
        finally:
            # Enforce 11s pacing (data_pipeline.md §1) after each request
            await asyncio.sleep(_PACING_SECONDS)

        return bars

    async def fetch_snapshot_price(
        self,
        contract: Any,
        timeout_seconds: float = 10.0,
    ) -> float | None:
        """Fetch a single snapshot LAST price.

        Calls ``gateway.request_market_data()`` with ``snapshot=True``,
        listens for a ``tick_price`` event with ``tick_type == 4`` (LAST).
        Returns the price or ``None`` on timeout.  Always cancels the
        snapshot request on completion.
        """
        req_id: int = self._request_id_dispenser.next()

        await self._gateway.request_market_data(
            req_id,
            contract,
            "",  # generic_tick_list
            True,  # snapshot
            False,  # regulatory_snapshot
        )

        try:
            deadline = asyncio.get_event_loop().time() + timeout_seconds
            while True:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    logger.warning(
                        "Snapshot price request %d timed out after %.1fs",
                        req_id,
                        timeout_seconds,
                        extra=_DATA_DOMAIN,
                    )
                    return None

                try:
                    event = await asyncio.wait_for(
                        self._consumer_queue.get(),
                        timeout=remaining,
                    )
                except TimeoutError:
                    logger.warning(
                        "Snapshot price request %d timed out after %.1fs",
                        req_id,
                        timeout_seconds,
                        extra=_DATA_DOMAIN,
                    )
                    return None

                if event.get("req_id") != req_id:
                    continue

                # tickType 4 = LAST (data_pipeline.md §7)
                if event.get("type") == "tick_price" and event.get("tick_type") == 4:  # noqa: PLR2004
                    price = event.get("price")
                    if isinstance(price, int | float) and price > 0:
                        return float(price)
        finally:
            try:
                await self._gateway.cancel_market_data(req_id)
            except Exception:
                logger.debug(
                    "cancel_market_data(%d) failed — ignored for snapshot cleanup",
                    req_id,
                    exc_info=True,
                    extra=_DATA_DOMAIN,
                )

        return None  # pragma: no cover — unreachable but satisfies type checker

    @staticmethod
    def fold_bars(constituents: list[dict[str, Any]]) -> dict[str, Any]:
        """Deterministic OHLCV fold of constituent bars.

        Replicates the fold logic from ``TimeframeAggregator._fold()``
        without importing it — avoids a cross-package dependency between
        ``src/execution/`` and ``src/data/live/``.

        Parameters
        ----------
        constituents
            Non-empty list of bar dicts, each containing at minimum:
            ``timestamp``, ``open``, ``high``, ``low``, ``close``,
            ``volume``, and optionally ``synthetic``.

        Returns
        -------
        dict[str, Any]
            Aggregated bar with OHLCV fold rules from data_pipeline.md §9:
            open = first bar's open, high = max(all highs),
            low = min(all lows), close = last bar's close,
            volume = sum(all volumes), timestamp = first bar's timestamp,
            synthetic = True only if ALL constituents are synthetic.

        Raises
        ------
        ValueError
            If *constituents* is empty.
        """
        if not constituents:
            msg = "fold_bars() requires at least one constituent bar"
            raise ValueError(msg)

        return {
            "timestamp": constituents[0]["timestamp"],
            "open": constituents[0]["open"],
            "high": max(b["high"] for b in constituents),
            "low": min(b["low"] for b in constituents),
            "close": constituents[-1]["close"],
            "volume": sum(b["volume"] for b in constituents),
            "synthetic": all(b.get("synthetic", False) for b in constituents),
        }


def _parse_bar_timestamp(date_str: str) -> datetime:
    """Convert IBKR bar date string to UTC-aware datetime.

    IBKR's ``formatDate=2`` returns Unix epoch seconds as a string.
    Falls back to ISO format parsing if the string is not a pure integer.
    """
    date_str = date_str.strip()
    if date_str.isdigit():
        return datetime.fromtimestamp(int(date_str), tz=UTC)
    # Fallback for non-numeric date strings (e.g., "20260101")
    try:
        return datetime.strptime(date_str, "%Y%m%d").replace(tzinfo=UTC)
    except ValueError:
        return datetime.strptime(date_str, "%Y%m%d %H:%M:%S").replace(tzinfo=UTC)


# ── Layer 3 — _ActiveStrategy dataclass and pure helper functions ────────────

# ── Constants ─────────────────────────────────────────────────────────────────

_FRESHNESS_WINDOWS: dict[str, timedelta | None] = {
    "1 min": timedelta(seconds=15),
    "5 mins": timedelta(seconds=30),
    "15 mins": timedelta(seconds=90),
    "1 hour": timedelta(minutes=5),
    "4 hours": timedelta(minutes=10),
    "1 day": None,  # Always fresh at scheduled wake
}
"""Timeframe-proportional signal freshness windows (execution_live.md §4).

Duplicates ``src/execution/risk.py._FRESHNESS_WINDOWS``.  The dispatcher
performs its own freshness check as a fast-path optimisation before
calling ``submit_signal()``.  The risk gate (Gate 4) is the definitive check.
"""

_WARMUP_DURATION_MAP: dict[str, str] = {
    "1 min": "1 W",
    "5 mins": "1 W",
    "15 mins": "2 W",
    "1 hour": "1 M",
    "4 hours": "1 M",
    "1 day": "1 Y",
}
"""Duration strings for Mode B initial warmup fetch via ``reqHistoricalData``.

Matches ``DURATION_STR_MAP`` in ``src/core/const.py`` for the six standard
timeframes.
"""

_DAILY_TIMEFRAME = "1 day"

_INTRADAY_ENABLED: bool = False
"""Deferred until there is a paid data subscription (docs/backlog.md, "Live path faults")."""

_ET = ZoneInfo("US/Eastern")
"""Eastern Time zone for no-fly zone and daily strategy scheduling."""


# ── _ActiveStrategy dataclass ────────────────────────────────────────────────


@dataclasses.dataclass
class _ActiveStrategy:
    """Mutable runtime state for one activated strategy.

    One instance per activated strategy, owned by the dispatcher.
    """

    name: str
    instance: BaseStrategy
    contract: Any
    timeframe: str
    min_warmup_bars: int
    dispatch_mode: str
    task: asyncio.Task[None] | None = None
    consumer_queue: asyncio.Queue[dict[str, Any]] | None = None
    budget_enforcer: ComputationBudgetEnforcer | None = None
    bars_delivered: int = 0
    data_exception_counter: int = 0
    rolling_window: collections.deque[dict[str, Any]] | None = None
    con_id: int = 0
    instrument: Instrument | None = None


# ── Pure helper functions (no dispatcher dependency) ─────────────────────────


def _check_signal_freshness(
    bar_close_time: datetime,
    signal_time: datetime,
    timeframe: str,
) -> bool:
    """Return ``True`` if the signal is still fresh, ``False`` if expired.

    Daily timeframe is always fresh (``None`` window → unconditional pass).
    For intraday timeframes, the signal is fresh if
    ``signal_time - bar_close_time <= freshness_window``.

    Parameters
    ----------
    bar_close_time
        UTC-aware datetime of the bar close that produced the signal.
    signal_time
        UTC-aware datetime when ``generate_signals()`` returned.
    timeframe
        One of the six standard timeframes.

    Returns
    -------
    bool
        ``True`` if the signal is within the freshness window (or daily).
    """
    window = _FRESHNESS_WINDOWS.get(timeframe)
    if window is None:
        # Daily — always fresh
        return True
    elapsed = signal_time - bar_close_time
    return elapsed <= window


def _check_no_fly_zone(timeframe: str, now_utc: datetime) -> bool:
    """Return ``True`` if order submission is allowed (not in no-fly zone).

    The session-close no-fly zone blocks entries from 15:55 to 16:00
    US/Eastern for 1-min through 4-hour timeframes.  Daily strategies
    are exempt (they wake before the no-fly zone).

    Parameters
    ----------
    timeframe
        One of the six standard timeframes.
    now_utc
        Current UTC-aware datetime.

    Returns
    -------
    bool
        ``True`` = submission allowed.  ``False`` = blocked by no-fly zone.
    """
    if timeframe == "1 day":
        return True  # Daily exempt per execution_live.md §4

    # Convert UTC to Eastern Time
    now_et = now_utc.astimezone(_ET)
    # No-fly zone: 15:55:00 - 16:00:00 ET (inclusive start, exclusive end)
    nfz_start = now_et.replace(hour=15, minute=55, second=0, microsecond=0)
    nfz_end = now_et.replace(hour=16, minute=0, second=0, microsecond=0)

    return not (nfz_start <= now_et < nfz_end)


def _compute_next_bar_boundary(timeframe: str, now_utc: datetime) -> datetime:
    """Compute the next bar boundary aligned to the bar period.

    For a 5-min bar, the boundary is at minutes 0/5/10/15/20/25/30/35/40/45/50/55
    with seconds and microseconds zeroed.  The returned timestamp is
    strictly in the future relative to *now_utc*.

    Parameters
    ----------
    timeframe
        One of the six standard timeframes.
    now_utc
        Current UTC-aware datetime.

    Returns
    -------
    datetime
        The next bar boundary, UTC-aware, strictly after *now_utc*.

    Raises
    ------
    ValueError
        If *timeframe* is not in ``BAR_PERIOD_SECONDS``.
    """
    period_sec = BAR_PERIOD_SECONDS.get(timeframe)
    if period_sec is None:
        msg = f"Unknown timeframe '{timeframe}' for bar boundary computation"
        raise ValueError(msg)

    period = timedelta(seconds=period_sec)

    # Epoch-aligned boundary computation
    epoch = datetime(2000, 1, 1, tzinfo=UTC)
    elapsed = now_utc - epoch
    elapsed_seconds = elapsed.total_seconds()

    # Number of complete periods since epoch
    complete_periods = int(elapsed_seconds // period_sec)

    # Next boundary
    next_boundary = epoch + period * (complete_periods + 1)

    # Guarantee strictly in the future (handle exact boundary case)
    if next_boundary <= now_utc:
        next_boundary += period

    return next_boundary


def _resolve_dispatch_mode(
    strategy_name: str,
    timeframe: str,
    config_execution: Any,
) -> str:
    """Determine the effective dispatch mode for a strategy.

    Resolution priority (highest to lowest):
    1. Per-strategy override from ``config_execution.strategy_dispatch_modes``.
    2. Daily timeframe auto-fallback to ``"historical_wake"``.
    3. Global default from ``config_execution.dispatch_mode``.

    Parameters
    ----------
    strategy_name
        The strategy's ``name`` property.
    timeframe
        The strategy's ``timeframe`` property.
    config_execution
        The ``ExecutionConfig`` instance from system config.

    Returns
    -------
    str
        ``"tick"`` or ``"historical_wake"``.
    """
    # Priority 1: per-strategy override
    per_strategy = config_execution.strategy_dispatch_modes.get(strategy_name)
    if per_strategy is not None:
        return per_strategy

    # Priority 2: daily auto-fallback
    if timeframe == "1 day":
        return "historical_wake"

    # Priority 3: global default
    return config_execution.dispatch_mode


# ── StrategyDispatcher (Layer 4+ — orchestration class) ──────────────────────


class StrategyDispatcher:
    """Central orchestration class for live strategy execution.

    Manages all active strategies within an ``asyncio.TaskGroup``, wraps
    every ``generate_signals()`` invocation with timing measurement and
    Pydantic validation, enforces computation budgets, implements
    surgical strategy isolation, and supports dual dispatch modes.

    All dependencies are constructor-injected via ``LiveContext`` and
    explicit parameters — no global singletons.
    """

    def __init__(  # noqa: PLR0913
        self,
        context: LiveContext,
        feed_manager: FeedManager,
        execution_manager: ExecutionManager,
        state_persistence: StatePersistence,
        gateway: IBKRGateway,
        kill_switch_event: asyncio.Event,
        capital_allocator: CapitalAllocator | None = None,
        equity_provider: DrawdownMonitor | None = None,
        notifier: NotifierProtocol | None = None,
        theoretical_monitor: TheoreticalPerformanceMonitor | None = None,
        signal_ranker: SignalRanker | None = None,
        daily_runner: DailyRunner | None = None,
    ) -> None:
        self._daily_runner = daily_runner
        self._daily_task: asyncio.Task[None] | None = None
        self._config = context.config
        self._context = context
        self._feed_manager = feed_manager
        self._execution_manager = execution_manager
        self._state_persistence = state_persistence
        self._gateway = gateway
        self._kill_switch_event = kill_switch_event
        self._capital_allocator = capital_allocator
        self._equity_provider = equity_provider
        self._notifier = notifier
        self._theoretical_monitor = theoretical_monitor
        self._signal_ranker = signal_ranker

        if theoretical_monitor is None:
            logger.debug("Theoretical monitor not injected — monitoring disabled", extra=_STRATEGY_DOMAIN)

        # Active strategy tracking (populated during activation, Layer 5)
        self._active_strategies: dict[str, _ActiveStrategy] = {}

        # Dedicated consumer queue for Mode B historical/snapshot events.
        # Registered with the gateway during activation (Layer 5).
        self._gateway_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        # Shutdown event — set externally by the run() orchestrator (Layer 9)
        self._shutdown_event: asyncio.Event | None = None

        # Monotonically increasing arrival counter for ranking (Feature 9.6)
        self._arrival_counter: int = 0

    # ── Core dispatch path (Layer 4) ─────────────────────────────────

    def _next_arrival_order(self) -> int:
        """Return a monotonically increasing arrival counter value.

        Used by the ranking system (Feature 9.6) to preserve FIFO ordering
        as a tiebreaker when composite scores are equal.
        """
        self._arrival_counter += 1
        return self._arrival_counter

    async def _dispatch_bar(  # noqa: PLR0911, PLR0912, PLR0915
        self,
        active: _ActiveStrategy,
        bar_close_time: datetime,
        df: pd.DataFrame,
        last_price: float | None,
        position: PositionView | None = None,
    ) -> None:
        """Ask the strategy what it wants, with full gating, timing, and validation.

        A held *position* is put to the strategy's closing rule first
        (``ask_strategy()``). A closing takes the same steps as a signal
        and ends in ``ExecutionManager.close_position()``.

        Steps (executed in strict order):
          1. Strategy state check (must be ``"active"``).
          2. Kill switch check.
          3. Warmup gating.
          4-5. Call ``generate_signals()`` with ``asyncio.wait_for`` + perf timing.
          6-7. Handle TimeoutError / Exception → isolation.
          8-10. Budget escalation check.
          11. ``SignalOutput`` Pydantic validation.
          12. Flat signal shortcut.
          13. Kill switch re-check (race condition guard).
          14. Signal freshness check.
          15. No-fly zone check.
          16. Turn a share of the capital into shares, and submit to the
              execution manager.

        On successful completion, ``bars_delivered`` is incremented and
        ``data_exception_counter`` is reset to zero.
        """
        from pydantic import ValidationError

        from src.strategy.decision import CloseRequest, ask_strategy
        from src.strategy.models import SignalOutput

        record = partial(
            self._state_persistence.history.record_signal,
            active.name,
            symbol=getattr(active.contract, "symbol", None),
            last_price=last_price,
            bar_time=bar_close_time,
        )

        # ── Step 1: Strategy state check ─────────────────────────────
        try:
            state = self._state_persistence.get_state(active.name)
        except KeyError:
            logger.error(
                "Strategy '%s' not registered in state DB — skipping dispatch",
                active.name,
                extra=_STRATEGY_DOMAIN,
            )
            record("skipped", reason="strategy is not registered")
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return
        if state != "active":
            logger.debug(
                "Strategy '%s' state is '%s' (not active) — skipping dispatch",
                active.name,
                state,
                extra=_STRATEGY_DOMAIN,
            )
            record("skipped", reason=f"strategy is {state}")
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        # ── Step 2: Kill switch check ────────────────────────────────
        if self._kill_switch_event.is_set():
            record("skipped", reason="kill switch")
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        # ── Step 3: Warmup gating ────────────────────────────────────
        if active.bars_delivered < active.min_warmup_bars:
            active.bars_delivered += 1
            logger.debug(
                "Strategy '%s' warmup: %d / %d bars",
                active.name,
                active.bars_delivered,
                active.min_warmup_bars,
                extra=_STRATEGY_DOMAIN,
            )
            record("skipped", reason=f"warm-up: {active.bars_delivered} of {active.min_warmup_bars} bars")
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        # ── Steps 4-7: generate_signals() with timing + error handling ─
        assert active.budget_enforcer is not None
        hard_timeout = active.budget_enforcer.hard_kill_timeout_seconds

        start_ns = time.perf_counter_ns()
        try:
            # run_in_executor dispatches generate_signals() to a thread pool,
            # allowing asyncio.wait_for() to enforce the hard timeout via
            # Future cancellation.  A thin coroutine wrapper would NOT work
            # because generate_signals() is synchronous — it would block the
            # event loop with no cancellation points.
            #
            # This is an intentional deviation from the design.md suggestion
            # of a thin coroutine wrapper.  tech_constraints.md §2 restricts
            # asyncio.to_thread() "ONLY for initial EClient.connect()", but
            # run_in_executor is functionally required here for timeout
            # enforcement.  The executor call does NOT cross the janus thread
            # boundary — it uses the asyncio default ThreadPoolExecutor, not
            # the ibapi thread.
            result = await asyncio.wait_for(
                asyncio.get_event_loop().run_in_executor(None, ask_strategy, active.instance, df, position),
                timeout=hard_timeout,
            )
            elapsed_ns = time.perf_counter_ns() - start_ns
        except TimeoutError:
            # Step 6: Hard timeout → immediate disable
            logger.critical(
                "Strategy '%s' hard timeout (%.1fs) — immediate disable",
                active.name,
                hard_timeout,
                extra=_STRATEGY_DOMAIN,
            )
            record("failed", reason=f"took longer than {hard_timeout:.1f} s")
            await self._isolate_strategy(active, "hard_timeout_kill")
            if self._signal_ranker is not None:
                active_count = sum(1 for a in self._active_strategies.values() if a.timeframe == active.timeframe)
                self._signal_ranker.set_active_count(active.timeframe, active_count)
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return
        except Exception as exc:
            # Step 7: Scoped exception — isolation boundary
            # This is the ONE acceptable bare 'except Exception' in the live
            # path per execution_live.md §2 and friction log entry 2026-09-09.
            elapsed_ns = time.perf_counter_ns() - start_ns
            logger.critical(
                "Strategy '%s' generate_signals() raised — isolating",
                active.name,
                exc_info=True,
                extra=_STRATEGY_DOMAIN,
            )
            record("failed", reason=f"{type(exc).__name__}: {exc}")
            await self._isolate_strategy(active, "unhandled_signal_exception")
            if self._signal_ranker is not None:
                active_count = sum(1 for a in self._active_strategies.values() if a.timeframe == active.timeframe)
                self._signal_ranker.set_active_count(active.timeframe, active_count)
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        # ── Steps 8-10: Budget escalation ────────────────────────────
        verdict = active.budget_enforcer.check(elapsed_ns)
        if verdict == "disable":
            logger.critical(
                "Strategy '%s' disabled — %d consecutive budget violations",
                active.name,
                active.budget_enforcer.consecutive_violations,
                extra=_STRATEGY_DOMAIN,
            )
            record("failed", reason="too slow too often, strategy stopped")
            await self._isolate_strategy(active, "consecutive_budget_violations")
            if self._signal_ranker is not None:
                active_count = sum(1 for a in self._active_strategies.values() if a.timeframe == active.timeframe)
                self._signal_ranker.set_active_count(active.timeframe, active_count)
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return
        if verdict == "warn_skip" and not isinstance(result, CloseRequest):  # a late closing is still wanted
            logger.warning(
                "Strategy '%s' over budget (%.1fms > %dms) — signal discarded",
                active.name,
                elapsed_ns / 1_000_000,
                self._config.strategy.computation_time_budgets_ms.get(
                    active.timeframe,
                    self._config.strategy.computation_time_budget_ms,
                ),
                extra=_STRATEGY_DOMAIN,
            )
            record("failed", reason=f"too slow: {elapsed_ns / 1_000_000:.0f} ms")
            active.bars_delivered += 1
            active.data_exception_counter = 0
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        # ── Step 11: SignalOutput Pydantic validation ────────────────
        close = result if isinstance(result, CloseRequest) else None
        if close is not None:
            record = partial(record, target_quantity=0.0)
        try:
            validated = SignalOutput.model_validate(result) if close is None else None
        except ValidationError as exc:
            logger.error(
                "Strategy '%s' returned invalid signal — discarded (no isolation)",
                active.name,
                exc_info=True,
                extra=_STRATEGY_DOMAIN,
            )
            record("failed", reason=f"invalid signal: {exc.errors()[0]['msg']}")
            active.bars_delivered += 1
            active.data_exception_counter = 0
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        # ── Step 12: Flat signal shortcut ────────────────────────────
        if validated is not None and validated.signal == 0:
            record("no_signal", signal=validated)
            active.bars_delivered += 1
            active.data_exception_counter = 0
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        # ── Step 13: Kill switch re-check (race condition guard) ─────
        if self._kill_switch_event.is_set():
            record("skipped", reason="kill switch", signal=validated)
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        # ── Step 14: Signal freshness check ──────────────────────────
        now_utc = datetime.now(UTC)
        if not _check_signal_freshness(bar_close_time, now_utc, active.timeframe):
            logger.warning(
                "Strategy '%s' signal stale for timeframe '%s' — discarded",
                active.name,
                active.timeframe,
                extra=_STRATEGY_DOMAIN,
            )
            record("skipped", reason="signal too old", signal=validated)
            active.bars_delivered += 1
            active.data_exception_counter = 0
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        # ── Step 15: No-fly zone check ───────────────────────────────
        if not _check_no_fly_zone(active.timeframe, now_utc):
            logger.info(
                "Strategy '%s' blocked by no-fly zone (timeframe '%s') — signal held",
                active.name,
                active.timeframe,
                extra=_STRATEGY_DOMAIN,
            )
            record("skipped", reason="no orders at this time of day", signal=validated)
            active.bars_delivered += 1
            active.data_exception_counter = 0
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        # ── Step 16: Submit to execution manager ─────────────────────
        rebalance_id = uuid.uuid4().hex
        if close is not None:
            order_result = await self._execution_manager.close_position(
                strategy_name=active.name,
                contract=active.contract,
                last_price=last_price if last_price is not None else 0.0,
                bar_close_time=bar_close_time,
                timeframe=active.timeframe,
                reason=close.reason,
                rebalance_id=rebalance_id,
            )
            record(
                order_result.status,
                reason=order_result.rejection_reason or close.reason,
                order_id=order_result.order_id,
                rebalance_id=rebalance_id,
            )
            active.bars_delivered += 1
            active.data_exception_counter = 0
            if self._signal_ranker is not None:
                await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
            return

        assert validated is not None
        if validated.capital_share is not None:
            validated, problem = await self._with_shares(active, validated, last_price, position)
            if problem is not None:
                logger.warning("Strategy '%s' sends no order: %s", active.name, problem, extra=_STRATEGY_DOMAIN)
                record("skipped", reason=problem, signal=validated)
                active.bars_delivered += 1
                active.data_exception_counter = 0
                if self._signal_ranker is not None:
                    await self._signal_ranker.notify_skip(active.timeframe, bar_close_time)
                return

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
                    "Theoretical monitor register_cycle failed for strategy '%s'",
                    active.name,
                    exc_info=True,
                    extra=_STRATEGY_DOMAIN,
                )

        if self._signal_ranker is not None:
            from src.execution.orders.ranking import BatchEntry as _BatchEntry

            entry = _BatchEntry(
                strategy_name=active.name,
                signal=validated,
                contract=active.contract,
                last_price=last_price if last_price is not None else 0.0,
                bar_close_time=bar_close_time,
                timeframe=active.timeframe,
                close=df["close"].values,
                high=df["high"].values,
                low=df["low"].values,
                arrival_order=self._next_arrival_order(),
                rebalance_id=rebalance_id,
            )
            await self._signal_ranker.enqueue(entry)
            record("queued", signal=validated, rebalance_id=rebalance_id)
        else:
            order_result = await self._execution_manager.submit_signal(
                strategy_name=active.name,
                signal=validated,
                contract=active.contract,
                last_price=last_price if last_price is not None else 0.0,
                bar_close_time=bar_close_time,
                timeframe=active.timeframe,
                rebalance_id=rebalance_id,
            )
            record(
                order_result.status,
                reason=order_result.rejection_reason,
                signal=validated,
                order_id=order_result.order_id,
                rebalance_id=rebalance_id,
            )

        if self._theoretical_monitor is not None:
            try:
                self._theoretical_monitor.capture_orders_from_audit(rebalance_id)
            except Exception:
                logger.error(
                    "Theoretical monitor capture_orders failed for strategy '%s'",
                    active.name,
                    exc_info=True,
                    extra=_STRATEGY_DOMAIN,
                )

        active.bars_delivered += 1
        active.data_exception_counter = 0

    async def _with_shares(
        self, active: _ActiveStrategy, signal: SignalOutput, last_price: float | None, position: PositionView | None
    ) -> tuple[SignalOutput, str | None]:
        """The signal with its share of the capital as whole shares, and why it cannot be sent, if so."""
        from src.strategy.decision import LESS_THAN_ONE_SHARE

        shares, problem = _ZERO, None
        if signal.target_position_size > 0:
            held = _ZERO
            if position is not None:
                held = to_execution_decimal(position.quantity if position.side == "long" else -position.quantity)
            if self._capital_allocator is None or not last_price:
                problem = "the capital or the last price is not known"
            else:
                if self._equity_provider is not None:
                    self._capital_allocator.update_account_equity(await self._equity_provider.get_equity())
                shares = shares_for_capital(
                    signal.signal,
                    to_execution_decimal(signal.capital_share or 0.0),
                    self._capital_allocator.get_capital_summary(active.name).allocated,
                    to_execution_decimal(last_price),
                    held=held,
                )
                if not shares and not held:
                    problem = LESS_THAN_ONE_SHARE
        size = float(abs(shares))
        return signal.model_copy(update={"target_position_size": size, "capital_share": None}), problem

    # ── Strategy activation lifecycle (Layer 5) ────────────────────────

    async def _activate_strategies(self, task_group: asyncio.TaskGroup) -> None:
        """Load, validate, and activate all configured strategies.

        Reads ``config.execution.strategies``, validates each via VG-02,
        checks capital weights, reconciles DB state, and starts dispatch
        tasks.
        """
        strategy_names: list[str] = self._config.execution.strategies
        if not strategy_names:
            logger.warning(
                "No strategies configured — dispatcher will idle",
                extra=_STRATEGY_DOMAIN,
            )
            return

        # Log orphan dispatch overrides
        orphans: frozenset[str] = self._config.execution._orphan_dispatch_keys  # type: ignore[attr-defined]
        for orphan in sorted(orphans):
            logger.warning(
                "Dispatch mode override for '%s' has no matching entry in strategies list",
                orphan,
                extra=_STRATEGY_DOMAIN,
            )

        activated_names: set[str] = set()
        for name in strategy_names:
            await self._activate_single_strategy(name, task_group, activated_names)

        # Log orphaned capital weight keys (have weight but no matching active strategy)
        if self._capital_allocator is not None:
            # Universe strategies are activated by their own scheduler.
            configured = set(self._config.execution.universe_strategies)
            self._capital_allocator.log_orphaned_weights(activated_names | configured)

        # Set active strategy counts per timeframe for SignalRanker batch triggering (T1-3 fix).
        # Without this, expected_count defaults to 0 on first startup and batch triggering is broken.
        if self._signal_ranker is not None:
            timeframe_counts: dict[str, int] = {}
            for active in self._active_strategies.values():
                timeframe_counts[active.timeframe] = timeframe_counts.get(active.timeframe, 0) + 1
            for tf, count in timeframe_counts.items():
                self._signal_ranker.set_active_count(tf, count)

    def _check_backtest_timing_warning(self, strategy_name: str) -> None:
        """Log a WARNING if a strategy was backtested with SAME_CLOSE timing.

        Live execution always fills at next-open. This is an informational
        advisory — it MUST NOT block activation and MUST NOT raise on any
        failure (FileNotFoundError, DB busy, malformed JSON, missing row).

        Parameters
        ----------
        strategy_name:
            Strategy name to look up in the registry.
        """
        import sqlite3

        from src.strategy.models import BacktestAssumptions

        try:
            db_path = self._config.storage.strategy_registry_db
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("PRAGMA busy_timeout=1000;")
                row = conn.execute(
                    "SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?",
                    (strategy_name,),
                ).fetchone()
            finally:
                conn.close()

            if row is None or row[0] is None:
                return

            assumptions = BacktestAssumptions.model_validate_json(row[0])
            if assumptions.execution_timing == "SAME_CLOSE":
                logger.warning(
                    "Strategy '%s' was backtested with execution_timing='SAME_CLOSE' "
                    "-- live execution uses next-open fills regardless. "
                    "Backtest metrics may not reflect live fill behavior.",
                    strategy_name,
                    extra=_STRATEGY_DOMAIN,
                )
        except Exception:  # Informational advisory — silent on ALL failures (AC-8.4)
            logger.debug(
                "Backtest timing check skipped for '%s'",
                strategy_name,
                exc_info=True,
                extra=_STRATEGY_DOMAIN,
            )

    async def _activate_single_strategy(  # noqa: PLR0911, PLR0912, PLR0915
        self,
        strategy_name: str,
        task_group: asyncio.TaskGroup,
        activated_names: set[str],
    ) -> None:
        """Validate, instantiate, and activate a single strategy."""
        from src.strategy.parameters import build_strategy
        from src.strategy.validation_gate import load_strategy_class, validate_strategy_module

        # ── Step 1: Resolve and validate module ──────────────────────
        module_path = Path("src/strategy/implementations") / f"{strategy_name}.py"
        vr = validate_strategy_module(module_path)
        if vr.has_errors:
            logger.error(
                "Strategy '%s' VG-02 validation failed: %s",
                strategy_name,
                [v.description for v in vr.violations],
                extra=_STRATEGY_DOMAIN,
            )
            return

        # ── Step 2: Load strategy class ──────────────────────────────
        try:
            strategy_class = load_strategy_class(module_path)
        except FileNotFoundError:
            logger.error(
                "Strategy file not found: %s",
                module_path,
                extra=_STRATEGY_DOMAIN,
            )
            return
        except ImportError:
            logger.error(
                "Strategy '%s' import failed",
                strategy_name,
                exc_info=True,
                extra=_STRATEGY_DOMAIN,
            )
            return
        except TypeError:
            logger.error(
                "No BaseStrategy subclass found in '%s'",
                strategy_name,
                extra=_STRATEGY_DOMAIN,
            )
            return

        # ── Step 3: Instantiate ──────────────────────────────────────
        try:
            strategy_instance: BaseStrategy = build_strategy(strategy_class)
        except Exception:
            logger.error(
                "Strategy '%s' instantiation failed",
                strategy_name,
                exc_info=True,
                extra=_STRATEGY_DOMAIN,
            )
            return

        # ── Step 4: Validate basic properties ────────────────────────
        strat_name = strategy_instance.name
        strat_timeframe = strategy_instance.timeframe
        strat_warmup = strategy_instance.min_warmup_bars
        if strategy_instance.extra_symbols:
            logger.error(
                "Strategy '%s' is not activated: it reads bars of %s, which live trading does not supply yet",
                strat_name,
                ", ".join(strategy_instance.extra_symbols),
                extra=_STRATEGY_DOMAIN,
            )
            return

        # ── Step 5: Duplicate name check ─────────────────────────────
        if strat_name in activated_names:
            logger.error(
                "Duplicate strategy name '%s' — skipping",
                strat_name,
                extra=_STRATEGY_DOMAIN,
            )
            return

        # ── Step 6: Capital allocation gate ──────────────────────────
        if self._capital_allocator is not None:
            try:
                self._capital_allocator.validate_activation(strat_name)
            except ConfigurationError as e:
                logger.error(
                    "Strategy '%s' capital activation failed: %s",
                    strat_name,
                    str(e),
                    extra=_STRATEGY_DOMAIN,
                )
                return
        elif strat_name not in self._config.capital.strategy_weights:
            logger.error(
                "Strategy '%s' has no capital weight configured — skipping (no DB entry created)",
                strat_name,
                extra=_STRATEGY_DOMAIN,
            )
            return

        # ── Step 7: Timeframe and instrument ─────────────────────────
        instrument: Instrument | None = None
        if strat_timeframe == _DAILY_TIMEFRAME:
            if self._daily_runner is None:
                logger.error("Strategy '%s' has no daily runner", strat_name, extra=_STRATEGY_DOMAIN)
                return
            stop = [event for event in (self._kill_switch_event, self._shutdown_event) if event is not None]
            instrument = await self._daily_runner.find_instrument(strat_name, *stop)
            if instrument is None:
                return
        elif not _INTRADAY_ENABLED:
            logger.error(
                "Strategy '%s' is not activated: intraday trading ('%s') is deferred. Only '%s' strategies run live.",
                strat_name,
                strat_timeframe,
                _DAILY_TIMEFRAME,
                extra=_STRATEGY_DOMAIN,
            )
            return

        # ── Step 7b: Backtest timing advisory (informational, non-blocking) ──
        self._check_backtest_timing_warning(strat_name)

        # ── Step 8: Register + transition to active ──────────────────
        if not self._state_persistence.activate_strategy(strat_name):
            return

        # ── Step 9: Register in execution manager ────────────────────
        self._execution_manager.register_strategy(strat_name, strategy_instance)

        # ── Step 10: Resolve and persist dispatch mode ───────────────
        dispatch_mode = (
            "historical_wake"  # daily strategies never need live quotes
            if instrument is not None
            else _resolve_dispatch_mode(strat_name, strat_timeframe, self._config.execution)
        )
        self._state_persistence.update_dispatch_mode(strat_name, dispatch_mode)

        # ── Step 11: Build budget enforcer ───────────────────────────
        budget_ms = self._config.strategy.computation_time_budgets_ms.get(
            strat_timeframe,
            self._config.strategy.computation_time_budget_ms,
        )
        enforcer = ComputationBudgetEnforcer(
            budget_ms=budget_ms,
            warn_threshold=self._config.strategy.budget_violation_warn_threshold,
            disable_threshold=self._config.strategy.budget_violation_disable_threshold,
        )

        # ── Step 12: Create _ActiveStrategy ──────────────────────────
        consumer_queue: asyncio.Queue[dict[str, Any]] | None = None
        if dispatch_mode == "tick":
            consumer_queue = asyncio.Queue()

        contract = instrument.model if instrument is not None else getattr(strategy_instance, "contract", None)

        active = _ActiveStrategy(
            name=strat_name,
            instance=strategy_instance,
            contract=contract,
            timeframe=strat_timeframe,
            min_warmup_bars=strat_warmup,
            dispatch_mode=dispatch_mode,
            budget_enforcer=enforcer,
            consumer_queue=consumer_queue,
            con_id=getattr(contract, "conId", 0) if contract else 0,
            instrument=instrument,
        )

        # ── Step 13: Subscribe to FeedManager (Mode A) ───────────────
        if dispatch_mode == "tick" and consumer_queue is not None and contract is not None:
            try:
                await self._feed_manager.subscribe(
                    contract=contract,
                    consumer_name=strat_name,
                    consumer_queue=consumer_queue,
                    timeframe=strat_timeframe,
                    min_warmup_bars=strat_warmup,
                )
            except Exception:
                logger.error(
                    "FeedManager subscription failed for '%s' — skipping",
                    strat_name,
                    exc_info=True,
                    extra=_STRATEGY_DOMAIN,
                )
                return

        # ── Step 13b: Pacing feasibility check (Mode B) ──────────────
        if (
            dispatch_mode == "historical_wake"
            and strat_timeframe != _DAILY_TIMEFRAME
            and not self.check_pacing_feasibility(strat_timeframe)
        ):
            logger.error(
                "Strategy '%s' rejected — Mode B pacing infeasible for timeframe '%s'",
                strat_name,
                strat_timeframe,
                extra=_STRATEGY_DOMAIN,
            )
            return

        # ── Step 14: Start dispatch task in TaskGroup ────────────────
        if dispatch_mode == "tick":
            active.task = task_group.create_task(self._dispatch_mode_a_loop(active))
        elif strat_timeframe != _DAILY_TIMEFRAME:
            active.task = task_group.create_task(self._dispatch_mode_b_loop(active))

        self._active_strategies[strat_name] = active
        activated_names.add(strat_name)

        logger.info(
            "Strategy '%s' activated: timeframe=%s mode=%s warmup=%d budget=%dms",
            strat_name,
            strat_timeframe,
            dispatch_mode,
            strat_warmup,
            budget_ms,
            extra=_STRATEGY_DOMAIN,
        )

    async def _deactivate_strategy(self, active: _ActiveStrategy, reason: str) -> None:
        """Cleanly deactivate a running strategy.

        Cancels the dispatch task, unsubscribes from FeedManager (Mode A),
        deregisters from the execution manager, and transitions DB state.
        """
        # Cancel dispatch task
        if active.task is not None:
            active.task.cancel()
            try:
                await active.task
            except asyncio.CancelledError:
                logger.debug(
                    "Strategy '%s' dispatch task cancelled",
                    active.name,
                    extra=_STRATEGY_DOMAIN,
                )

        # Unsubscribe from FeedManager (Mode A)
        if active.dispatch_mode == "tick" and active.contract is not None:
            try:
                await self._feed_manager.unsubscribe(
                    contract=active.contract,
                    consumer_name=active.name,
                    timeframe=active.timeframe,
                )
            except Exception:
                logger.error(
                    "FeedManager unsubscribe failed for '%s'",
                    active.name,
                    exc_info=True,
                    extra=_STRATEGY_DOMAIN,
                )

        # Deregister from execution manager
        self._execution_manager.deregister_strategy(active.name)

        # Transition state
        try:
            self._state_persistence.transition_state(active.name, "paused", reason=reason)
        except Exception:
            logger.error(
                "State transition to 'paused' failed for '%s'",
                active.name,
                exc_info=True,
                extra=_STRATEGY_DOMAIN,
            )

        self._active_strategies.pop(active.name, None)

        logger.info(
            "Strategy '%s' deactivated: reason='%s'",
            active.name,
            reason,
            extra=_STRATEGY_DOMAIN,
        )

    # ── Isolation protocol (Layer 6) ────────────────────────────────────

    async def _isolate_strategy(self, active: _ActiveStrategy, reason: str) -> None:
        """Execute the 6-step atomic isolation protocol (execution_live.md section 2).

        Each step is wrapped in its own try/except so that a failure in
        any step does not prevent subsequent steps from executing.
        Virtual ledger positions are intentionally NOT touched — they
        remain for risk monitoring.

        Steps:
          (a) Transition DB state to ``"isolated"``.
          (b) Cancel the strategy's working entries. Stops and targets stay.
          (c) Unsubscribe from FeedManager (Mode A) / no-op (Mode B).
          (d) Deregister from execution manager.
          (e) Log CRITICAL with reason and strategy name.
          (f) Send HIGH-priority alert via notifier (if available).

        Finally, remove the strategy from ``_active_strategies``.
        """
        from src.core.errors import StateTransitionError

        # ── Step (a): Transition to "isolated" ───────────────────────
        try:
            self._state_persistence.transition_state(active.name, "isolated", reason=reason)
        except (StateTransitionError, KeyError):
            logger.error(
                "Isolation step (a) failed: state transition for '%s'",
                active.name,
                exc_info=True,
                extra=_STRATEGY_DOMAIN,
            )

        # ── Step (b): Cancel all open orders ─────────────────────────
        try:
            await self.cancel_strategy_orders(active.name)
        except Exception:
            logger.error(
                "Isolation step (b) failed: cancel orders for '%s'",
                active.name,
                exc_info=True,
                extra=_STRATEGY_DOMAIN,
            )

        # ── Step (c): Unsubscribe from FeedManager (Mode A) ─────────
        if active.dispatch_mode == "tick" and active.contract is not None:
            try:
                await self._feed_manager.unsubscribe(
                    contract=active.contract,
                    consumer_name=active.name,
                    timeframe=active.timeframe,
                )
            except Exception:
                logger.error(
                    "Isolation step (c) failed: FeedManager unsubscribe for '%s'",
                    active.name,
                    exc_info=True,
                    extra=_STRATEGY_DOMAIN,
                )

        # ── Step (d): Deregister from execution manager ──────────────
        try:
            self._execution_manager.deregister_strategy(active.name)
        except Exception:
            logger.error(
                "Isolation step (d) failed: EM deregister for '%s'",
                active.name,
                exc_info=True,
                extra=_STRATEGY_DOMAIN,
            )

        # ── Step (e): CRITICAL log ───────────────────────────────────
        logger.critical(
            "Strategy '%s' ISOLATED: reason='%s'",
            active.name,
            reason,
            extra=_STRATEGY_DOMAIN,
        )

        # ── Step (f): HIGH-priority alert ────────────────────────────
        if self._notifier is not None:
            try:
                await self._notifier.send_alert(
                    severity="HIGH",
                    message=f"Strategy '{active.name}' isolated: {reason}",
                )
            except Exception:
                logger.error(
                    "Isolation step (f) failed: notifier alert for '%s'",
                    active.name,
                    exc_info=True,
                    extra=_STRATEGY_DOMAIN,
                )

        # ── Remove from active dict ──────────────────────────────────
        self._active_strategies.pop(active.name, None)

    async def cancel_strategy_orders(self, strategy_name: str) -> None:
        """Cancel a strategy's working orders, except the stops and targets of its positions.

        An isolated strategy keeps its positions, so they must keep their
        protection. Orders are read from ``audit.sqlite``.
        """
        import sqlite3

        from src.core.db import open_audit_connection

        audit_path = self._context.audit_db_path
        if audit_path is None:
            logger.debug(
                "No audit_db_path configured — cannot cancel orders for '%s'",
                strategy_name,
                extra=_ORDER_DOMAIN,
            )
            return

        try:
            conn = open_audit_connection(audit_path)
            try:
                rows = conn.execute(
                    "SELECT order_id FROM order_audit "
                    "WHERE strategy_name = ? AND status IN ('SUBMITTED', 'PARTIAL_FILL') "
                    "AND COALESCE(parent_id, 0) = 0",
                    (strategy_name,),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            logger.error(
                "Failed to query open orders for '%s'",
                strategy_name,
                exc_info=True,
                extra=_ORDER_DOMAIN,
            )
            return

        for (order_id,) in rows:
            try:
                await self._gateway.cancel_order(order_id)
                logger.info(
                    "Cancelled order %d for isolated strategy '%s'",
                    order_id,
                    strategy_name,
                    extra=_ORDER_DOMAIN,
                )
            except Exception:
                logger.error(
                    "Failed to cancel order %d for '%s'",
                    order_id,
                    strategy_name,
                    exc_info=True,
                    extra=_ORDER_DOMAIN,
                )

    # ── Mode A dispatch loop (Layer 7) ───────────────────────────────

    _DATA_EXCEPTION_THRESHOLD: ClassVar[int] = 5
    """Consecutive data exception count that triggers strategy isolation."""

    async def _dispatch_mode_a_loop(self, active: _ActiveStrategy) -> None:
        """Consume completed bars from FeedManager via per-strategy queue.

        Runs as an independent ``asyncio.Task`` per strategy.  Exits
        on kill switch activation or task cancellation.

        Steps per iteration:
          1. Await bar event from ``active.consumer_queue`` with timeout.
          2. Get rolling DataFrame from ``FeedManager.get_bar_window()``.
          3. Check for empty DataFrame (data exception path).
          4. Get last price from ``FeedManager.get_last_price()``.
          5. Extract ``bar_close_time`` from bar event.
          6. Call ``_dispatch_bar()`` with all collected data.

        A timeout waiting for the next bar is treated as a staleness
        indicator — logged at WARNING and the iteration is skipped.
        """
        assert active.consumer_queue is not None

        # Compute bar period timeout with generous margin (2x bar period)
        bar_period = BAR_PERIOD_SECONDS.get(active.timeframe, 300)
        queue_timeout = float(bar_period * 2)

        try:
            while not self._kill_switch_event.is_set():
                # ── Step 1: Await bar event ──────────────────────────
                try:
                    event = await asyncio.wait_for(
                        active.consumer_queue.get(),
                        timeout=queue_timeout,
                    )
                except TimeoutError:
                    # No bar received within 2x bar period — likely stale feed
                    logger.warning(
                        "Strategy '%s' Mode A: no bar received within %.0fs — feed may be stale",
                        active.name,
                        queue_timeout,
                        extra=_DATA_DOMAIN,
                    )
                    continue

                # Kill switch re-check after queue wait
                if self._kill_switch_event.is_set():
                    break

                # ── Step 2: Get rolling DataFrame ────────────────────
                df = self._feed_manager.get_bar_window(active.con_id, active.timeframe)

                # ── Step 3: Empty DataFrame check ────────────────────
                if df.empty and active.bars_delivered >= active.min_warmup_bars:
                    active.data_exception_counter += 1
                    logger.warning(
                        "Strategy '%s' Mode A: empty DataFrame (exception %d/%d)",
                        active.name,
                        active.data_exception_counter,
                        self._DATA_EXCEPTION_THRESHOLD,
                        extra=_DATA_DOMAIN,
                    )
                    if active.data_exception_counter >= self._DATA_EXCEPTION_THRESHOLD:
                        await self._isolate_strategy(active, "consecutive_data_exceptions")
                        return
                    continue

                # ── Step 4: Get last price ───────────────────────────
                last_price = self._feed_manager.get_last_price(active.con_id)

                # ── Step 5: Extract bar_close_time ───────────────────
                bar_close_time = event.get("timestamp")
                if bar_close_time is None:
                    bar_close_time = datetime.now(UTC)

                # ── Step 6: Dispatch ─────────────────────────────────
                await self._dispatch_bar(active, bar_close_time, df, last_price)

        except asyncio.CancelledError:
            logger.debug(
                "Strategy '%s' Mode A dispatch loop cancelled",
                active.name,
                extra=_STRATEGY_DOMAIN,
            )

    # ── Mode B dispatch loops (Layer 8) ──────────────────────────────

    # Duration strings for fetching a single bar period's worth of data.
    # Used in the Mode B polling cycle (not the initial warmup fill).
    _SINGLE_BAR_DURATION: ClassVar[dict[str, str]] = {
        "1 min": "120 S",
        "5 mins": "600 S",
        "15 mins": "1800 S",
        "1 hour": "7200 S",
        "4 hours": "28800 S",
        "1 day": "2 D",
    }

    async def _initial_warmup_fill(self, active: _ActiveStrategy) -> None:
        """Fetch historical bars to populate the rolling window before dispatch.

        Requests enough bars for ``min_warmup_bars + 50`` via
        ``_HistoricalBarFetcher.fetch_bars()`` and populates the
        ``active.rolling_window`` deque.
        """
        required = active.min_warmup_bars + 50
        duration_str = _WARMUP_DURATION_MAP.get(active.timeframe, "1 W")

        fetcher = _HistoricalBarFetcher(
            self._gateway,
            self._context.request_id_dispenser,
            self._gateway_queue,
        )

        try:
            bars = await fetcher.fetch_bars(
                contract=active.contract,
                bar_size_setting=active.timeframe,
                duration_str=duration_str,
            )
        except (TimeoutError, Exception):
            logger.warning(
                "Strategy '%s' Mode B: initial warmup fill failed",
                active.name,
                exc_info=True,
                extra=_DATA_DOMAIN,
            )
            bars = []

        # Initialize rolling window
        active.rolling_window = collections.deque(maxlen=required)
        for bar in bars:
            if _validate_bar(bar):
                active.rolling_window.append(bar)

        active.bars_delivered = len(active.rolling_window)
        logger.info(
            "Strategy '%s' Mode B: warmup filled %d / %d bars",
            active.name,
            active.bars_delivered,
            required,
            extra=_DATA_DOMAIN,
        )

    async def _dispatch_mode_b_loop(self, active: _ActiveStrategy) -> None:  # noqa: PLR0912, PLR0915
        """Poll ``reqHistoricalData`` at bar boundaries for Mode B strategies.

        Runs as an independent ``asyncio.Task``.  Performs initial warmup
        fill, then enters a polling cycle aligned to bar boundaries.
        """
        # Initial warmup fill
        await self._initial_warmup_fill(active)

        fetcher = _HistoricalBarFetcher(
            self._gateway,
            self._context.request_id_dispenser,
            self._gateway_queue,
        )

        duration_str = self._SINGLE_BAR_DURATION.get(active.timeframe, "600 S")

        try:
            while not self._kill_switch_event.is_set():
                # Compute next bar boundary and sleep until then
                now_utc = datetime.now(UTC)
                next_boundary = _compute_next_bar_boundary(active.timeframe, now_utc)
                sleep_seconds = (next_boundary - now_utc).total_seconds()
                if sleep_seconds > 0:
                    await asyncio.sleep(sleep_seconds)

                if self._kill_switch_event.is_set():
                    break

                # Fetch latest bar(s)
                try:
                    bars = await fetcher.fetch_bars(
                        contract=active.contract,
                        bar_size_setting=active.timeframe,
                        duration_str=duration_str,
                    )
                except (TimeoutError, Exception):
                    active.data_exception_counter += 1
                    logger.warning(
                        "Strategy '%s' Mode B: fetch failed (exception %d/%d)",
                        active.name,
                        active.data_exception_counter,
                        self._DATA_EXCEPTION_THRESHOLD,
                        extra=_DATA_DOMAIN,
                    )
                    if active.data_exception_counter >= self._DATA_EXCEPTION_THRESHOLD:
                        await self._isolate_strategy(active, "consecutive_data_exceptions")
                        return
                    continue

                # Validate and deduplicate bars into rolling window
                if active.rolling_window is None:
                    active.rolling_window = collections.deque(
                        maxlen=active.min_warmup_bars + 50,
                    )

                existing_timestamps: set[object] = set()
                # Build set from last N entries for dedup
                for existing_bar in active.rolling_window:
                    existing_timestamps.add(existing_bar.get("timestamp"))

                for bar in bars:
                    if not _validate_bar(bar):
                        logger.warning(
                            "Strategy '%s' Mode B: invalid bar discarded",
                            active.name,
                            extra=_DATA_DOMAIN,
                        )
                        continue
                    if bar.get("timestamp") in existing_timestamps:
                        continue  # Deduplicate
                    active.rolling_window.append(bar)
                    existing_timestamps.add(bar.get("timestamp"))

                # Build DataFrame from rolling window
                import pandas as pd

                if active.rolling_window:
                    records = list(active.rolling_window)
                    df = pd.DataFrame(records)
                    if "timestamp" in df.columns:
                        df = df.set_index("timestamp")
                        df.index = pd.DatetimeIndex(df.index, tz=UTC)
                else:
                    df = pd.DataFrame(
                        columns=["open", "high", "low", "close", "volume", "synthetic"],
                    )

                # Fetch snapshot price for MtM (if enabled)
                last_price: float | None = None
                if self._config.execution.mode_b_mtm_snapshots:
                    try:
                        last_price = await fetcher.fetch_snapshot_price(active.contract)
                    except Exception:
                        logger.warning(
                            "Strategy '%s' Mode B: snapshot price failed — using bar close",
                            active.name,
                            extra=_DATA_DOMAIN,
                        )

                # Fall back to last bar's close if no snapshot
                if last_price is None and active.rolling_window:
                    last_bar = active.rolling_window[-1]
                    last_price = last_bar.get("close")

                # Extract bar_close_time
                bar_close_time = next_boundary

                # Dispatch
                await self._dispatch_bar(active, bar_close_time, df, last_price)

        except asyncio.CancelledError:
            logger.debug(
                "Strategy '%s' Mode B dispatch loop cancelled",
                active.name,
                extra=_STRATEGY_DOMAIN,
            )

    def check_pacing_feasibility(self, timeframe: str) -> bool:
        """Check if adding another Mode B strategy at this timeframe is feasible.

        Counts existing Mode B strategies at the same timeframe, computes
        total pacing cost (count x 11s), and checks against the bar period.

        Returns ``True`` if feasible, ``False`` if rejected.
        Logs WARNING if > 80% of bar period, ERROR if > bar period.
        """
        period_sec = BAR_PERIOD_SECONDS.get(timeframe)
        if period_sec is None:
            return True  # Unknown timeframe — let it through

        # Count existing Mode B strategies at this timeframe
        mode_b_count = sum(
            1
            for a in self._active_strategies.values()
            if a.dispatch_mode == "historical_wake" and a.timeframe == timeframe
        )
        # Include the new one being activated
        total_count = mode_b_count + 1
        total_pacing = total_count * _PACING_SECONDS

        if total_pacing > period_sec:
            logger.error(
                "Mode B pacing infeasible: %d strategies x %.0fs = %.0fs > bar period %ds for '%s'",
                total_count,
                _PACING_SECONDS,
                total_pacing,
                period_sec,
                timeframe,
                extra=_STRATEGY_DOMAIN,
            )
            return False

        threshold_80 = period_sec * 0.8
        if total_pacing > threshold_80:
            logger.warning(
                "Mode B pacing high: %d strategies x %.0fs = %.0fs > 80%% of bar period %ds for '%s'",
                total_count,
                _PACING_SECONDS,
                total_pacing,
                period_sec,
                timeframe,
                extra=_STRATEGY_DOMAIN,
            )

        return True

    # ── Orchestration: run() and _wait_for_operational() (Layer 9) ───

    async def _wait_for_operational(self) -> None:
        """Block until session phase becomes ``"operational"``.

        Polls ``StatePersistence.get_session_state()`` every 0.5s.
        Returns immediately if the kill switch or shutdown event is set.
        """
        while True:
            if self._kill_switch_event.is_set():
                return
            if self._shutdown_event is not None and self._shutdown_event.is_set():
                return

            state = self._state_persistence.get_session_state()
            if state is not None and state.get("phase") == "operational":
                return

            await asyncio.sleep(0.5)

    async def run(self, shutdown_event: asyncio.Event) -> None:
        """Main orchestration entry point.

        Waits for the session to become operational, activates all
        configured strategies within a ``TaskGroup``, then awaits
        shutdown or kill switch.  On exit, cancels all strategy tasks
        and cleans up.
        """
        self._shutdown_event = shutdown_event

        # Wait for boot reconciliation to complete
        await self._wait_for_operational()

        # Check if we should exit before activating
        if self._kill_switch_event.is_set():
            logger.critical(
                "Kill switch active — dispatcher exiting without activation",
                extra=_STRATEGY_DOMAIN,
            )
            return
        if shutdown_event.is_set():
            logger.info(
                "Shutdown event set — dispatcher exiting without activation",
                extra=_STRATEGY_DOMAIN,
            )
            return

        logger.info("StrategyDispatcher starting strategy activation", extra=_STRATEGY_DOMAIN)

        try:
            async with asyncio.TaskGroup() as tg:
                await self._activate_strategies(tg)

                if self._daily_runner is not None:
                    self._daily_task = tg.create_task(
                        self._daily_runner.run(
                            self._active_strategies, self._dispatch_bar, self._kill_switch_event, shutdown_event
                        )
                    )

                if not self._active_strategies:
                    logger.info(
                        "No strategies activated — dispatcher will await shutdown",
                        extra=_STRATEGY_DOMAIN,
                    )

                # Wait for shutdown or kill switch
                shutdown_waiter = asyncio.create_task(self._wait_for_event(shutdown_event))
                kill_waiter = asyncio.create_task(self._wait_for_event(self._kill_switch_event))

                done, pending = await asyncio.wait(
                    {shutdown_waiter, kill_waiter},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                # Cancel the pending waiter
                for task in pending:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        logger.debug("Waiter task cancelled", extra=_STRATEGY_DOMAIN)

                # Determine exit reason
                if self._kill_switch_event.is_set():
                    logger.critical(
                        "Kill switch activated — dispatcher shutting down all strategies",
                        extra=_STRATEGY_DOMAIN,
                    )
                else:
                    logger.info(
                        "Shutdown event received — dispatcher shutting down cleanly",
                        extra=_STRATEGY_DOMAIN,
                    )

                await self._cancel_tasks()

        except* Exception as eg:
            # TaskGroup collects exceptions from child tasks
            for exc in eg.exceptions:
                logger.critical(
                    "Unhandled exception in TaskGroup: %s",
                    exc,
                    exc_info=exc,
                    extra=_STRATEGY_DOMAIN,
                )

        self._active_strategies.clear()
        logger.info("StrategyDispatcher stopped", extra=_STRATEGY_DOMAIN)

    async def _cancel_tasks(self) -> None:
        """Stop every strategy, and the runner of daily strategies."""
        if self._daily_task is not None:
            self._daily_task.cancel()
        for name, active in list(self._active_strategies.items()):
            if active.task is not None:
                active.task.cancel()
                try:
                    await active.task
                except asyncio.CancelledError:
                    logger.debug("Strategy '%s' task cancelled during shutdown", name, extra=_STRATEGY_DOMAIN)

    @staticmethod
    async def _wait_for_event(event: asyncio.Event) -> None:
        """Await an asyncio.Event — used as a waiter task for asyncio.wait()."""
        await event.wait()


def _validate_bar(bar: dict[str, Any]) -> bool:
    """Return True if the bar has valid OHLCV values.

    Checks for finite, non-NaN floats and non-negative volume.
    """
    for field in ("open", "high", "low", "close"):
        val = bar.get(field)
        if not isinstance(val, int | float) or math.isnan(val) or math.isinf(val):
            return False
    vol = bar.get("volume")
    return isinstance(vol, int | float) and not math.isnan(vol) and not math.isinf(vol) and vol >= 0
