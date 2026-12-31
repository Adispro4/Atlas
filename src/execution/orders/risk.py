"""Risk gate — 10-gate sequential validation pipeline for live order submission.

This module defines the data structures, injectable protocols, and the
``RiskGate`` class for the risk gate evaluation pipeline.

Module layout (Feature 4.4):
  - ``BracketPolicy``  — StrEnum controlling Gate 9 bracket requirement.
  - ``GateResult``     — frozen dataclass returned by risk gate evaluation.
  - ``RTHChecker``     — Protocol for Gate 2 (Regular Trading Hours check).
  - ``CapitalReservationChecker`` — Protocol for Gate 7 (capital reservation).
  - ``RiskGate``       — 10-gate sequential validator.

Dependency constraints:
  - No imports from ``src/backtest/`` (enforced by import-linter).
  - No imports from ``src/gateway/`` at module level (rate limiter
    accessed via duck-typed ``pending_count`` property).
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

from src.core.alerts import alert
from src.core.const import KILL_SWITCH_DIR, STOP_ENTRY_TYPES
from src.core.markets import US
from src.core.order_rules import (
    concentration_problem,
    currency_exposure_problem,
    largest_size,
    price_is_acceptable,
    used_up_by,
)
from src.core.precision import to_execution_decimal
from src.core.releases import same_group


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from pathlib import Path

    from src.core.config import SystemConfig
    from src.core.markets import Market
    from src.core.order_rules import StopEntryRule
    from src.core.types import NotifierProtocol, SymbolPriceProvider
    from src.execution.orders.execution import AuditedOrder, ExecutionManager, VirtualLedger
    from src.execution.orders.prices import PriceBook
    from src.execution.state.state import StatePersistence
    from src.gateway.gateway import IBKRGateway


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag for risk gate operations (product_requirements.md §3)."""

_ZERO: Decimal = Decimal("0")
_ONE: Decimal = Decimal("1")
"""Reusable zero constant for Decimal comparisons."""

_LIQUIDATION_TIMEOUT_SECONDS: float = 35.0
"""More than ``liquidate_all()`` can take: 5 s to send the orders and up to 5 steps of 5 s to follow them."""

_ET = ZoneInfo("US/Eastern")
"""US/Eastern timezone for no-fly zone computation (handles DST automatically)."""

_VALID_TIMEFRAMES: frozenset[str] = frozenset({"1 min", "5 mins", "15 mins", "1 hour", "4 hours", "1 day"})
"""Recognized strategy timeframes for freshness window lookup."""

_FRESHNESS_WINDOWS: dict[str, timedelta | None] = {
    "1 min": timedelta(seconds=15),
    "5 mins": timedelta(seconds=30),
    "15 mins": timedelta(seconds=90),
    "1 hour": timedelta(minutes=5),
    "4 hours": timedelta(minutes=10),
    "1 day": None,  # Always fresh at scheduled wake
}
"""Timeframe-proportional signal freshness windows (execution_live.md §4).

``None`` means the signal is always considered fresh (daily strategies
use scheduled-wake and process immediately).
"""

# No-fly zone: 15:55-16:00 US/Eastern (session close).
_NO_FLY_START_HOUR: int = 15
_NO_FLY_START_MINUTE: int = 55
_NO_FLY_END_HOUR: int = 16
_NO_FLY_END_MINUTE: int = 0

# Timeframes subject to session-close no-fly zone (daily exempt).
_NO_FLY_TIMEFRAMES: frozenset[str] = frozenset({"1 min", "5 mins", "15 mins", "1 hour", "4 hours"})


# ── BracketPolicy ────────────────────────────────────────────────────────────


class BracketPolicy(enum.StrEnum):
    """Controls whether Gate 9 requires bracket attachment.

    ``MANDATORY`` — every entry order MUST attach SL + TP brackets
    (the default for ``BaseStrategy`` orders).

    ``EXEMPT`` — bracket attachment is skipped.  Reserved for
    ``BaseUniverseStrategy`` (Phase 8) orders that manage risk at
    portfolio level instead of per-trade SL/TP.

    See ``execution_live.md`` §5 and ``contracts.md`` §2.
    """

    MANDATORY = "mandatory"
    EXEMPT = "exempt"


# ── GateResult ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class GateResult:
    """Immutable result from 10-gate risk evaluation.

    Returned by ``RiskGate.evaluate()`` after processing a signal
    through the sequential gate pipeline.

    Attributes:
        outcome: One of ``"accepted"``, ``"rejected"``, ``"truncated"``.
            - ``"accepted"`` — signal passed all 10 gates unmodified.
            - ``"rejected"`` — a gate blocked the signal.
            - ``"truncated"`` — Gate 5 reduced the quantity to fit within
              static size caps (the order proceeds at reduced size).
        gate_number: The 1-based index (1-10) of the gate that determined
            the outcome.  For ``"accepted"``, this is ``10`` (the last gate
            that was evaluated).
        rejection_reason: Human-readable reason string when ``outcome`` is
            ``"rejected"``.  ``None`` for ``"accepted"`` and ``"truncated"``.
        final_quantity: The post-evaluation order quantity as
            ``decimal.Decimal``.  Equal to the input quantity for
            ``"accepted"``, reduced for ``"truncated"``, and
            ``Decimal("0")`` for ``"rejected"``.
    """

    outcome: str
    gate_number: int
    rejection_reason: str | None = None
    final_quantity: Decimal = Decimal("0")


# ── Injectable Protocols ─────────────────────────────────────────────────────


class RTHChecker(Protocol):
    """Injectable protocol for Gate 2 (RTH check).

    Feature 4.3's ``FeedManager`` or a dedicated RTH service will
    provide the concrete implementation.  Feature 4.4 supplies the
    risk gate with an optional checker — ``None`` means Gate 2 passes
    by default (stub behaviour until the real checker is wired).

    The method receives the instrument symbol and a UTC timestamp,
    returning ``True`` if the timestamp falls within Regular Trading
    Hours for that instrument.
    """

    def is_within_rth(self, symbol: str, now_utc: datetime) -> bool:
        """Return True if *now_utc* is within RTH for *symbol*."""
        ...  # pragma: no cover

    def opens_later_today(self, symbol: str, now_utc: datetime) -> bool:
        """Return True if today is a trading day for *symbol* and it has not opened yet."""
        ...  # pragma: no cover


class CapitalReservationChecker(Protocol):
    """Injectable protocol for Gate 7 (capital reservation).

    Feature 5.2 (Capital Allocation & Weight Binding) will provide the
    concrete implementation.  Feature 4.4 supplies the risk gate with
    an optional checker — ``None`` means Gate 7 passes by default
    (stub behaviour until the real checker is wired).

    The method receives the strategy name and the notional value of
    the proposed order (as ``Decimal``), returning ``True`` if the
    strategy has sufficient allocated capital.
    """

    def check(self, strategy_name: str, notional: Decimal) -> bool:
        """Return True if *strategy_name* has sufficient capital for *notional*."""
        ...  # pragma: no cover


# ── Kill Switch Protocols & State (Feature 5.4, Layer 2) ─────────────────────


class DrawdownMonitor(Protocol):
    """Injectable protocol for mark-to-market equity providers.

    The kill switch monitor accepts any object implementing this
    protocol to obtain the latest account equity for drawdown
    computation.  This decouples the monitor from the specific
    price source — tick-based (Mode A) and historical-wake (Mode B)
    dispatch modes each provide their own implementation.

    See ``design.md`` §1 and ``requirements.md`` Requirement 3.
    """

    async def get_equity(self) -> Decimal:
        """Return the latest mark-to-market account equity as ``Decimal``.

        Implementations MUST return a finite, non-negative ``Decimal``.
        The caller (``KillSwitchMonitor``) handles invalid returns
        (NaN, Inf, negative, exception) by skipping the evaluation
        cycle and retaining the most recent valid equity.
        """
        ...  # pragma: no cover


class KillSwitchTrigger(Protocol):
    """Injectable protocol for external kill switch activation sources.

    Each implementation blocks until its specific mechanism fires
    (lockfile detected, IPC signal received, dashboard button pressed).
    The ``KillSwitchMonitor`` runs one ``asyncio.Task`` per trigger
    and activates the kill switch when ANY trigger returns.

    See ``design.md`` §2 and ``requirements.md`` Requirement 6.
    """

    async def wait_for_trigger(self) -> None:
        """Block until the external trigger fires.

        Returns normally when the trigger is detected.  The caller
        interprets a normal return as "activate the kill switch."
        Exceptions are caught by the monitor and logged — a single
        trigger failure does NOT activate the kill switch.
        """
        ...  # pragma: no cover


@dataclass(frozen=True)
class CircuitBreakerState:
    """Immutable snapshot of the daily circuit breaker's per-session state.

    A new instance is created at each session reset (RTH open boundary).
    The previous session's instance is discarded.

    This is internal state — not a Pydantic trust boundary model.

    Attributes:
        session_start_equity: Account equity captured at the start of
            the trading session (first drawdown evaluation after RTH
            open or process start).
        daily_loss_limit: The configured ``risk.daily_loss_limit``
            converted to ``Decimal`` at construction time.
        triggered: Whether the daily loss limit has been breached
            this session.  Once ``True``, remains ``True`` until
            session reset.
        triggered_at: UTC timestamp of the breach, or ``None`` if
            not yet triggered.
    """

    session_start_equity: Decimal
    daily_loss_limit: Decimal
    triggered: bool = False
    triggered_at: datetime | None = None


# ── Concrete Protocol Implementations (Feature 5.4, Layer 3) ─────────────────


class LockfileTrigger:
    """Kill switch trigger that polls for a filesystem lockfile.

    Polls ``lockfile_path`` every 500 ms via ``asyncio.sleep()``.
    Returns (unblocks) immediately when the lockfile is detected.
    Detection latency is at most ~1 second (two poll cycles).

    The lockfile path follows the convention
    ``data/KILLSWITCH_{MODE}`` where ``{MODE}`` is ``LIVE`` or
    ``PAPER`` matching ``config.ibkr.trading_mode``.

    See ``requirements.md`` Requirement 6 (KS-03) and
    ``tech_constraints.md`` §7.
    """

    _POLL_INTERVAL_SECONDS: float = 0.5
    """Time between lockfile existence checks."""

    def __init__(self, lockfile_path: Path) -> None:
        self._lockfile_path = lockfile_path

    async def wait_for_trigger(self) -> None:
        """Block until the lockfile exists on disk.

        Polls ``self._lockfile_path.exists()`` every 500 ms.
        Returns normally when the file is detected — the caller
        interprets this as "activate the kill switch."
        """
        while not self._lockfile_path.exists():
            await asyncio.sleep(self._POLL_INTERVAL_SECONDS)


class BaseRates(Protocol):
    """Converts prices into the account's base currency. ``LiveRates`` implements it."""

    def to_base(self, symbol: str) -> Decimal: ...

    def can_open(self, symbol: str) -> bool: ...


class TickBasedEquityProvider:
    """Account equity from Atlas's own records.

    ``starting equity + realised profit - commissions + unrealised profit``,
    all in the account's base currency, with open positions at today's exchange rate.

    Without *prices*, the unrealised profit is whatever the ledger holds.
    IBKR's net liquidation value is logged beside the result as a check. It
    drives no decision, because deposits and manual trades change it too.
    """

    _FIRST_PRICES_TIMEOUT_SECONDS: float = 60.0
    _CROSS_CHECK_INTERVAL = timedelta(minutes=15)

    def __init__(
        self,
        ledger: VirtualLedger,
        initial_equity: Decimal,
        *,
        currency: str,
        prices: PriceBook | None = None,
        total_commission: Callable[[], Decimal] | None = None,
    ) -> None:
        self._ledger = ledger
        self._initial_equity = initial_equity
        self._currency = currency
        self._prices = prices
        self._total_commission = total_commission
        self._last_cross_check: datetime | None = None

    async def get_equity(self) -> Decimal:
        """Value every position at its newest price and return the equity."""
        if self._prices is not None:
            self._ledger.mark_to_market(self._prices.get_last_price)
        equity = self._initial_equity
        for result in self._ledger.valuations(self._currency).values():
            equity += result.realized.total + result.unrealized.total
        if self._total_commission is not None:
            equity -= self._total_commission()
        self._log_cross_check(equity)
        return equity

    async def wait_for_prices(self) -> None:
        """Wait until every held position has a price, for up to a minute."""
        if self._prices is None:
            return
        missing = await self._prices.wait_for(self._ledger.open_symbols, self._FIRST_PRICES_TIMEOUT_SECONDS)
        if missing:
            logger.critical(
                "No price from IBKR for held positions %s. They count at their entry price until one arrives, "
                "so the loss limits cannot see their profit or loss.",
                sorted(missing),
                extra=_DOMAIN | alert("limits_unchecked"),
            )

    def _log_cross_check(self, equity: Decimal) -> None:
        if self._prices is None or self._prices.broker_net_liquidation is None:
            return
        now = datetime.now(UTC)
        if self._last_cross_check is not None and now - self._last_cross_check < self._CROSS_CHECK_INTERVAL:
            return
        self._last_cross_check = now
        logger.info(
            "Equity: Atlas %s, IBKR net liquidation %s",
            equity,
            self._prices.broker_net_liquidation,
            extra=_DOMAIN,
        )


class DailyCircuitBreaker:
    """Session-scoped daily loss limit state machine.

    Tracks intraday PnL against session-start equity and triggers a
    trading halt when the configured ``risk.daily_loss_limit`` is
    breached.  Preserves bracket children (stops/TPs) on the exchange
    while cancelling non-bracket working orders.

    Independent from ``KillSwitchMonitor`` — the two state machines
    share no mutable state (Property P4).

    All monetary arithmetic uses ``decimal.Decimal`` exclusively.

    See ``requirements.md`` Requirement 5, ``execution_live.md`` §3.
    """

    def __init__(
        self,
        config: SystemConfig,
        gateway: IBKRGateway,
        state_persistence: StatePersistence,
        notifier: NotifierProtocol | None = None,
        first_market: Market = US,
    ) -> None:
        self._config = config
        self._gateway = gateway
        self._state_persistence = state_persistence
        self._notifier = notifier
        self._first_market = first_market
        """Of those that Atlas trades, the one that opens first. Its open begins the day of the limit."""

        self._daily_loss_limit: Decimal = to_execution_decimal(config.risk.daily_loss_limit)
        self._state: CircuitBreakerState | None = None
        self._daily_halt_active: bool = False
        self._halt_date: date | None = None
        self._last_reset_date: date | None = None

        # Dry run monitoring-only mode (Feature 9.1)
        self._is_dry_run: bool = config.ibkr.trading_mode == "dry_run"
        self._dry_run_daily_warned: bool = False

    @property
    def is_halted(self) -> bool:
        """Whether the daily trading halt is currently active.

        A halt covers the rest of its day at the first market. The next
        morning's run, which comes before the reset at the open, may trade.
        """
        return self._daily_halt_active and self._halt_date in (None, self._first_market.today())

    @property
    def state(self) -> CircuitBreakerState | None:
        """Current circuit breaker state, or ``None`` if not yet initialized."""
        return self._state

    def restore(self) -> None:
        """Continue the session that was running before a restart, if it is still the same one."""
        saved = self._state_persistence.load_daily_session()
        if saved is None or saved.session_date != self._first_market.last_open(datetime.now(UTC)):
            return
        self._last_reset_date = saved.session_date
        self._halt_date = saved.halt_date
        self._daily_halt_active = saved.halt_date is not None
        self._state = CircuitBreakerState(
            session_start_equity=saved.start_equity,
            daily_loss_limit=self._daily_loss_limit,
            triggered=self._daily_halt_active,
        )
        logger.log(
            logging.WARNING if self.is_halted else logging.INFO,
            "Daily loss limit continues from before the restart: session_start=%s halted=%s",
            saved.start_equity,
            self.is_halted,
            extra=_DOMAIN,
        )

    def _save_session(self) -> None:
        """Store the session, so that a restart cannot lift a halt or forget a loss."""
        if self._state is None or self._state_persistence is None:
            return
        try:
            self._state_persistence.save_daily_session(
                session_date=self._first_market.last_open(datetime.now(UTC)),
                start_equity=self._state.session_start_equity,
                halt_date=self._halt_date,
            )
        except Exception:
            logger.critical(
                "Could not save the daily loss state. A restart today would forget it.",
                exc_info=True,
                extra=_DOMAIN,
            )

    def evaluate(self, current_equity: Decimal) -> bool:
        """Evaluate whether the daily loss limit has been breached.

        On the first call, captures ``session_start_equity`` from
        *current_equity* and returns ``False``.  On subsequent calls,
        computes ``loss = session_start_equity - current_equity`` and
        triggers a daily halt if ``loss >= daily_loss_limit``.

        Parameters
        ----------
        current_equity : Decimal
            Latest mark-to-market account equity.

        Returns
        -------
        bool
            ``True`` if the daily halt was triggered by THIS call.
            ``False`` if already halted, below threshold, or first call
            (session-start capture).
        """
        # First call: capture session-start equity
        if self._state is None:
            self._state = CircuitBreakerState(
                session_start_equity=current_equity,
                daily_loss_limit=self._daily_loss_limit,
            )
            self._save_session()
            return False

        # Already halted — idempotent
        if self._daily_halt_active:
            return False

        # Compute loss (all Decimal)
        loss = self._state.session_start_equity - current_equity

        if loss >= self._state.daily_loss_limit:
            # Dry run: monitoring-only — log + risk_event, no halt
            if self._is_dry_run:
                if not self._dry_run_daily_warned:
                    self._dry_run_daily_warned = True
                    logger.warning(
                        "DRY RUN: Daily circuit breaker WOULD have triggered: "
                        "session_start=%s current=%s loss=%s limit=%s",
                        self._state.session_start_equity,
                        current_equity,
                        loss,
                        self._state.daily_loss_limit,
                        extra=_DOMAIN,
                    )
                    try:
                        self._state_persistence.write_risk_event(
                            strategy_name="*",
                            symbol="*",
                            event_type="dry_run_would_trigger",
                            severity="WARNING",
                            reason=(
                                f"trigger_source=daily_loss "
                                f"session_start={self._state.session_start_equity} "
                                f"equity={current_equity} loss={loss} "
                                f"limit={self._state.daily_loss_limit}"
                            ),
                        )
                    except Exception:
                        logger.warning(
                            "Dry run daily_loss risk event write failed",
                            exc_info=True,
                            extra=_DOMAIN,
                        )
                return False

            # Trigger daily halt
            self._daily_halt_active = True
            now_utc = datetime.now(UTC)
            self._state = CircuitBreakerState(
                session_start_equity=self._state.session_start_equity,
                daily_loss_limit=self._state.daily_loss_limit,
                triggered=True,
                triggered_at=now_utc,
            )
            self._halt_date = now_utc.astimezone(self._first_market.zone).date()
            self._save_session()

            logger.warning(
                "Daily circuit breaker TRIGGERED: session_start=%s current=%s loss=%s limit=%s",
                self._state.session_start_equity,
                current_equity,
                loss,
                self._state.daily_loss_limit,
                extra=_DOMAIN,
            )

            # Write risk event to audit DB (best-effort)
            if self._state_persistence is not None:
                try:
                    self._state_persistence.write_risk_event(
                        strategy_name="*",
                        symbol="*",
                        event_type="daily_circuit_breaker_activation",
                        reason=(
                            f"Daily loss ${loss} >= limit ${self._state.daily_loss_limit} "
                            f"(session_start={self._state.session_start_equity}, current={current_equity})"
                        ),
                        severity="WARNING",
                    )
                except Exception:
                    logger.warning(
                        "Daily circuit breaker: failed to write risk event",
                        exc_info=True,
                        extra=_DOMAIN,
                    )

            # Send HIGH-priority Telegram alert (best-effort, subject to cooldown)
            if self._notifier is not None:
                try:
                    loop = asyncio.get_running_loop()
                    self._notify_task = loop.create_task(
                        self._notifier.send_alert(
                            severity="HIGH",
                            event_type="daily_loss_limit",
                            message=(
                                f"Nothing opens until the next session. The equity fell by {loss:.2f} {self._config.risk.base_currency}, "
                                f"from {self._state.session_start_equity:.2f} to {current_equity:.2f}, and the limit "
                                f"is {self._state.daily_loss_limit:.2f}. Stops, targets and closing rules go on."
                            ),
                        )
                    )
                except RuntimeError:
                    logger.warning(
                        "Daily circuit breaker: no running event loop — skipping Telegram alert",
                        extra=_DOMAIN,
                    )

            # Cancel non-bracket orders (best-effort, async — fire and forget
            # from the caller's perspective; the halt flag is already set).
            # Only schedule the cancel task if an event loop is running
            # (always true in the live path; may not be in sync test calls).
            try:
                loop = asyncio.get_running_loop()
                self._cancel_task = loop.create_task(self._cancel_non_bracket_orders())
            except RuntimeError:
                # No running event loop — skip async cancel (sync test path).
                # The halt flag is already set; orders remain on the exchange.
                logger.warning(
                    "Daily circuit breaker: no running event loop — skipping async order cancellation",
                    extra=_DOMAIN,
                )

            return True

        return False

    def try_session_reset(self, current_equity: Decimal, now_utc: datetime) -> None:
        """Reset the daily circuit breaker when the first market opens.

        Clears the daily halt flag and discards the previous session's
        ``CircuitBreakerState``.  The next ``evaluate()`` call captures
        fresh ``session_start_equity``.

        Resets when *now_utc* is at or after the opening time of the first
        market AND the date there differs from ``_last_reset_date``.

        Parameters
        ----------
        current_equity : Decimal
            Current mark-to-market equity (used for logging only in
            this method — the actual capture happens in the next
            ``evaluate()`` call).
        now_utc : datetime
            Current UTC timestamp for RTH boundary check.
        """
        today = now_utc.astimezone(self._first_market.zone).date()
        if self._first_market.last_open(now_utc) != today:
            return

        # Already reset today
        if self._last_reset_date is not None and self._last_reset_date == today:
            return

        # Perform reset
        self._last_reset_date = today
        self._daily_halt_active = False
        self._halt_date = None
        self._dry_run_daily_warned = False
        self._state = None  # Next evaluate() captures fresh session-start equity

        logger.info(
            "Daily circuit breaker RESET at RTH open: date=%s equity=%s",
            today,
            current_equity,
            extra=_DOMAIN,
        )

    async def cancel_entries_if_halted(self) -> None:
        """Repeat the halt's cancels, which a lost connection may have swallowed."""
        if self.is_halted:
            await self._cancel_non_bracket_orders()

    async def _cancel_non_bracket_orders(self) -> None:
        """Cancel all working non-bracket orders, preserving bracket children.

        Queries ``order_audit`` via ``StatePersistence.get_cancellable_order_ids()``
        for orders with status ``SUBMITTED`` or ``PARTIAL_FILL`` and
        ``parent_id IS NULL`` (parent entry orders and standalone orders).
        Orders with ``parent_id IS NOT NULL`` (bracket children — stops
        and take-profits) are preserved.

        If gateway is not CONNECTED, skips cancellation with a WARNING
        log — the halt flag is still set regardless.
        """
        if not self._gateway.is_connected:
            logger.warning(
                "Daily circuit breaker: gateway not connected — skipping order cancellation",
                extra=_DOMAIN,
            )
            return

        if self._state_persistence is None:
            logger.warning(
                "Daily circuit breaker: no state_persistence — skipping order cancellation",
                extra=_DOMAIN,
            )
            return

        # Query audit DB for non-bracket working orders via public interface
        order_ids = self._state_persistence.get_cancellable_order_ids()

        for order_id in order_ids:
            try:
                await self._gateway.cancel_order(order_id)
                logger.info(
                    "Daily circuit breaker: cancelled order_id=%d",
                    order_id,
                    extra=_DOMAIN,
                )
            except Exception:
                logger.warning(
                    "Daily circuit breaker: failed to cancel order_id=%d",
                    order_id,
                    exc_info=True,
                    extra=_DOMAIN,
                )


class KillSwitchMonitor:
    """Orchestrates kill switch monitoring: triggers, drawdown evaluation, and the atomic liquidation protocol.

    Runs as a long-lived ``asyncio.Task`` started after boot reconciliation
    and before strategy dispatch.  Monitors external triggers (lockfile,
    future IPC/dashboard) concurrently with periodic mark-to-market
    drawdown evaluation.

    Two independent state machines compose here:
      1. Global kill switch — lifetime HWM drawdown, triggers full liquidation.
      2. Daily circuit breaker — session-start equity intraday loss, halts signals.

    Both use ``decimal.Decimal`` exclusively for monetary arithmetic.

    See ``requirements.md`` Requirements 1-7 and ``design.md`` sections 3-5.
    """

    _MIN_EVALUATION_INTERVAL: float = 1.0
    """Minimum allowed evaluation interval in seconds."""

    _MAX_CONSECUTIVE_EQUITY_FAILURES: int = 10
    """Escalate to ERROR log after this many consecutive equity provider failures."""

    def __init__(  # noqa: PLR0913 — keyword-only DI constructor per design.md §3
        self,
        *,
        config: SystemConfig,
        kill_switch_event: asyncio.Event,
        equity_provider: DrawdownMonitor,
        triggers: list[KillSwitchTrigger],
        execution_manager: ExecutionManager,
        gateway: IBKRGateway,
        state_persistence: StatePersistence,
        daily_circuit_breaker: DailyCircuitBreaker,
        notifier: NotifierProtocol | None = None,
        initial_hwm: Decimal | None = None,
        evaluation_interval_seconds: float = 10.0,
        before_first_evaluation: Callable[[], Awaitable[None]] | None = None,
        on_equity: Callable[[Decimal], None] | None = None,
    ) -> None:
        """Initialize the kill switch monitor with dependency injection.

        Parameters
        ----------
        config : SystemConfig
            System configuration (provides ``risk.kill_switch_max_drawdown_pct``
            and ``risk.gap_scenario_action``).
        kill_switch_event : asyncio.Event
            Shared event — set on activation, checked by RiskGate Gate 1,
            ExecutionManager, CapitalAllocator, StrategyDispatcher.
        equity_provider : DrawdownMonitor
            Provides ``async get_equity() -> Decimal`` for mark-to-market.
        triggers : list[KillSwitchTrigger]
            One or more external activation sources (lockfile, IPC, dashboard).
            Must not be empty.
        execution_manager : ExecutionManager
            Provides ``liquidate_all()`` for emergency position flattening.
        gateway : IBKRGateway
            Provides ``request_emergency_global_cancel()`` for order cancellation.
        state_persistence : StatePersistence
            Provides ``persist_hwm()`` / ``load_hwm()`` and ``write_risk_event()``.
        daily_circuit_breaker : DailyCircuitBreaker
            Independent daily loss limit state machine.
        notifier : object or None
            Optional Telegram notifier for CRITICAL alerts.
        initial_hwm : Decimal or None
            Persisted HWM from previous session, or None for first run.
        evaluation_interval_seconds : float
            Seconds between periodic drawdown evaluations (minimum 1.0).
        before_first_evaluation : callable or None
            Awaited before equity is first read, so that positions have
            prices by then. The triggers work meanwhile.
        on_equity : callable or None
            Receives every valid equity, before it is evaluated.

        Raises
        ------
        ValueError
            If ``triggers`` is empty or ``evaluation_interval_seconds`` < 1.0.
        """
        if not triggers:
            msg = "At least one KillSwitchTrigger is required"
            raise ValueError(msg)

        if evaluation_interval_seconds < self._MIN_EVALUATION_INTERVAL:
            msg = f"evaluation_interval_seconds must be >= {self._MIN_EVALUATION_INTERVAL}, got {evaluation_interval_seconds}"
            raise ValueError(msg)

        self._config = config
        self._kill_switch_event = kill_switch_event
        self._equity_provider = equity_provider
        self._triggers = triggers
        self._execution_manager = execution_manager
        self._gateway = gateway
        self._state_persistence = state_persistence
        self._daily_circuit_breaker = daily_circuit_breaker
        self._notifier = notifier
        self._evaluation_interval_seconds = evaluation_interval_seconds
        self._before_first_evaluation = before_first_evaluation
        self._on_equity = on_equity
        self.equity_known: asyncio.Event = asyncio.Event()

        self._max_drawdown_pct: Decimal = to_execution_decimal(config.risk.kill_switch_max_drawdown_pct)
        self._gap_scenario_action: str = config.risk.gap_scenario_action

        self._activated: bool = False
        self._activation_over: asyncio.Event = asyncio.Event()

        # HWM tracking
        self._hwm: Decimal | None = initial_hwm
        self._last_valid_equity: Decimal | None = None
        self._consecutive_equity_failures: int = 0
        self._first_rth_check_done: bool = False

        # Dry run monitoring-only mode (Feature 9.1)
        self._is_dry_run: bool = config.ibkr.trading_mode == "dry_run"
        self._dry_run_global_warned: bool = False

        # WARNING for alert_only in live mode
        if config.ibkr.trading_mode == "live" and self._gap_scenario_action == "alert_only":
            logger.warning(
                "gap_scenario_action is 'alert_only' in live mode — operator must monitor gaps manually.",
                extra=_DOMAIN,
            )

    @property
    def is_active(self) -> bool:
        """Whether the kill switch has been activated."""
        return self._kill_switch_event.is_set()

    @property
    def high_water_mark(self) -> Decimal | None:
        """Current high-water mark equity, or None if not yet set."""
        return self._hwm

    async def _evaluate_drawdown(self, current_equity: Decimal) -> None:  # noqa: PLR0912 — explicit try/except for dry run risk events replaced contextlib.suppress
        """Evaluate drawdown against HWM and daily circuit breaker.

        Called on every periodic evaluation tick and on every fill event.
        All arithmetic uses ``decimal.Decimal`` exclusively.

        Steps:
          1. Update HWM if *current_equity* exceeds it (or initial set).
          2. Guard: skip if HWM is zero or negative.
          3. Compute drawdown percentage.
          4. Gap scenario check (first RTH evaluation only).
          5. Normal drawdown threshold check.
          6. Delegate to daily circuit breaker.
        """
        _hundred = Decimal("100")

        # ── Step 1: Update HWM ───────────────────────────────────────
        if self._hwm is None or current_equity > self._hwm:
            self._hwm = current_equity
            self._state_persistence.persist_hwm(current_equity)

        # ── Step 2: HWM zero/negative guard ──────────────────────────
        if self._hwm <= _ZERO:
            logger.warning(
                "Invalid HWM (%s) — skipping drawdown computation",
                self._hwm,
                extra=_DOMAIN,
            )
            return

        # ── Step 3: Compute drawdown percentage ──────────────────────
        drawdown_pct = ((self._hwm - current_equity) / self._hwm) * _hundred

        # ── Step 4: Gap scenario (first RTH check) ──────────────────
        if not self._first_rth_check_done:
            self._first_rth_check_done = True
            if drawdown_pct >= self._max_drawdown_pct:
                # Dry run: monitoring-only — log + risk_event, no activation
                if self._is_dry_run:
                    if not self._dry_run_global_warned:
                        self._dry_run_global_warned = True
                        logger.warning(
                            "DRY RUN: Gap scenario WOULD have triggered: "
                            "HWM=%s equity=%s drawdown=%.2f%% threshold=%.2f%% "
                            "action=%s",
                            self._hwm,
                            current_equity,
                            drawdown_pct,
                            self._max_drawdown_pct,
                            self._gap_scenario_action,
                            extra=_DOMAIN,
                        )
                        try:
                            self._state_persistence.write_risk_event(
                                strategy_name="*",
                                symbol="*",
                                event_type="dry_run_would_trigger",
                                severity="WARNING",
                                reason=(
                                    f"trigger_source=gap_scenario "
                                    f"hwm={self._hwm} equity={current_equity} "
                                    f"drawdown_pct={drawdown_pct:.2f} "
                                    f"threshold_pct={self._max_drawdown_pct} "
                                    f"action={self._gap_scenario_action}"
                                ),
                            )
                        except Exception:
                            logger.warning(
                                "Dry run gap_scenario risk event write failed",
                                exc_info=True,
                                extra=_DOMAIN,
                            )
                    return

                if self._gap_scenario_action == "flatten_and_halt":
                    await self._activate(trigger_source="gap_scenario_breach")
                    return
                # alert_only: log + alert, do NOT activate
                logger.critical(
                    "Gap scenario detected (alert_only): HWM=%s equity=%s drawdown=%.2f%% >= threshold=%.2f%%",
                    self._hwm,
                    current_equity,
                    drawdown_pct,
                    self._max_drawdown_pct,
                    extra=_DOMAIN
                    | alert(
                        "drawdown",
                        text=f"The equity is {drawdown_pct:.2f}% below its highest, and the kill switch level is "
                        f"{self._max_drawdown_pct:g}%. Nothing was closed, because risk.gap_scenario_action is alert_only.",
                    ),
                )
                return

        # ── Step 5: Normal drawdown threshold check ──────────────────
        if drawdown_pct >= self._max_drawdown_pct:
            if self._is_dry_run:
                if not self._dry_run_global_warned:
                    self._dry_run_global_warned = True
                    logger.warning(
                        "DRY RUN: Kill switch WOULD have triggered: HWM=%s equity=%s drawdown=%.2f%% threshold=%.2f%%",
                        self._hwm,
                        current_equity,
                        drawdown_pct,
                        self._max_drawdown_pct,
                        extra=_DOMAIN,
                    )
                    try:
                        self._state_persistence.write_risk_event(
                            strategy_name="*",
                            symbol="*",
                            event_type="dry_run_would_trigger",
                            severity="WARNING",
                            reason=(
                                f"trigger_source=global_drawdown "
                                f"hwm={self._hwm} equity={current_equity} "
                                f"drawdown_pct={drawdown_pct:.2f} "
                                f"threshold_pct={self._max_drawdown_pct}"
                            ),
                        )
                    except Exception:
                        logger.warning(
                            "Dry run global_drawdown risk event write failed",
                            exc_info=True,
                            extra=_DOMAIN,
                        )
                return
            await self._activate(trigger_source="drawdown_breach")
            return

        # Once-per-transition reset: re-arm warning when drawdown recovers
        if self._is_dry_run:
            self._dry_run_global_warned = False

        # ── Step 6: Daily circuit breaker delegation ─────────────────
        now_utc = datetime.now(UTC)
        self._daily_circuit_breaker.try_session_reset(current_equity, now_utc)
        daily_triggered = self._daily_circuit_breaker.evaluate(current_equity)

        if daily_triggered:
            # Write daily breaker incident file (best-effort)
            breaker_state = self._daily_circuit_breaker.state
            session_start = breaker_state.session_start_equity if breaker_state else _ZERO
            loss = session_start - current_equity
            self._write_daily_breaker_incident(
                session_start_equity=session_start,
                current_equity=current_equity,
                loss_amount=loss,
            )

    async def _activate(self, trigger_source: str) -> None:
        """Activate the kill switch. The process ends here."""
        self._activated = True
        try:
            await self._carry_out_activation(trigger_source)
        finally:
            self._activation_over.set()

    async def _carry_out_activation(self, trigger_source: str) -> None:
        """Execute the 6-step atomic liquidation protocol.

        Each step has an individual timeout.  Failure of any step
        (2 through 5) does NOT prevent subsequent steps — the protocol
        always reaches Step 6 (sys.exit).

        Steps:
          1. Set ``kill_switch_event`` and create the lockfile, first of all, so
             that a crash during the liquidation cannot lead to a restart.
          2. Global cancel via gateway (1s timeout).
          3. Emergency liquidation: orders within 5s, then follow their fills.
          4. Persist state + incident journal (0.5s timeout).
          5. Telegram CRITICAL alert (0.5s timeout).
          6. ``sys.exit(1)``.

        If gateway is not CONNECTED, Steps 2-3 are skipped with
        CRITICAL log.
        """
        import sys as _sys

        # ── Step 1: Set kill switch event, create lockfile ───────────
        self._kill_switch_event.set()
        logger.critical(
            "Kill switch ACTIVATED: trigger_source=%s",
            trigger_source,
            extra=_DOMAIN,
        )

        # ── Dry run manual lockfile path: skip Steps 2-5 ────────────
        # No real positions to liquidate — skip gateway calls, telegram,
        # incident journal.  The lockfile already exists (trigger IS the
        # lockfile).  Drawdown-source triggers never reach _activate()
        # in dry run due to the monitoring-only guard.
        if self._is_dry_run:
            with contextlib.suppress(Exception):
                self._state_persistence.write_risk_event(
                    strategy_name="*",
                    symbol="*",
                    event_type="kill_switch_activation",
                    reason=f"Kill switch activated in dry_run mode: trigger_source={trigger_source}",
                    severity="CRITICAL",
                )
            _sys.exit(1)

        try:
            self._create_lockfile()
            logger.critical("Kill switch: lockfile created", extra=_DOMAIN)
        except Exception:
            logger.critical("Kill switch: lockfile creation FAILED — proceeding", exc_info=True, extra=_DOMAIN)

        # Check gateway connection for Steps 2-3
        gateway_connected = self._gateway.is_connected
        self._tell_activation(trigger_source, connected=gateway_connected)

        # ── Step 2: Global cancel (1s timeout) ───────────────────────
        if gateway_connected:
            try:
                await asyncio.wait_for(
                    self._gateway.request_emergency_global_cancel(),
                    timeout=1.0,
                )
                logger.critical("Kill switch Step 2: global cancel sent", extra=_DOMAIN)
            except Exception:
                logger.critical(
                    "Kill switch Step 2: global cancel FAILED — proceeding to Step 3",
                    exc_info=True,
                    extra=_DOMAIN,
                )
        else:
            logger.critical(
                "Kill switch Steps 2-3: gateway not connected — emergency orders skipped, "
                "operator must manage positions via TWS.",
                extra=_DOMAIN,
            )

        # ── Step 3: Emergency liquidation ────────────────────────────
        if gateway_connected:
            try:
                await asyncio.wait_for(
                    self._execution_manager.liquidate_all(),
                    timeout=_LIQUIDATION_TIMEOUT_SECONDS,
                )
                logger.critical("Kill switch Step 3: emergency liquidation complete", extra=_DOMAIN)
            except Exception:
                logger.critical(
                    "Kill switch Step 3: emergency liquidation FAILED or not finished — proceeding to Step 4",
                    exc_info=True,
                    extra=_DOMAIN,
                )

        # ── Step 4: Persist state + incident journal (0.5s timeout) ──
        try:

            async def _persist() -> None:
                self._write_kill_switch_incident(
                    trigger_source=trigger_source,
                    hwm_equity=self._hwm,
                    current_equity=self._last_valid_equity,
                    drawdown_pct=self._max_drawdown_pct,
                    positions=self._execution_manager._ledger.get_all_positions(),
                )
                self._state_persistence.write_risk_event(
                    strategy_name="*",
                    symbol="*",
                    event_type="kill_switch_activation",
                    reason=f"Kill switch activated: trigger_source={trigger_source}",
                    severity="CRITICAL",
                )

            await asyncio.wait_for(_persist(), timeout=0.5)
            logger.critical("Kill switch Step 4: state persisted + incident written", extra=_DOMAIN)
        except Exception:
            logger.critical(
                "Kill switch Step 4: state persistence FAILED — proceeding to Step 5",
                exc_info=True,
                extra=_DOMAIN,
            )

        # ── Step 5: Telegram CRITICAL alert (0.5s timeout) ──────────
        if self._notifier is not None:
            try:

                async def _notify() -> None:
                    await self._notifier.send_alert(
                        severity="CRITICAL",
                        event_type="kill_switch",
                        message=self._result_in_words(),
                    )

                await asyncio.wait_for(_notify(), timeout=0.5)
                logger.critical("Kill switch Step 5: Telegram alert sent", extra=_DOMAIN)
            except Exception:
                logger.warning(
                    "Kill switch Step 5: Telegram alert FAILED — proceeding to Step 6",
                    exc_info=True,
                    extra=_DOMAIN,
                )

        # ── Step 6: sys.exit(1) ──────────────────────────────────────
        _sys.exit(1)

    def _tell_activation(self, trigger_source: str, *, connected: bool) -> None:
        """Tell the operator before the positions are closed, which can take minutes."""
        if self._notifier is None:
            return
        try:
            why = {
                "drawdown_breach": f"The equity fell by {self._max_drawdown_pct:g}% or more from its highest",
                "gap_scenario_breach": f"The equity was {self._max_drawdown_pct:g}% or more below its highest at the start",
                "external": "A grave fault set the kill switch",
            }.get(trigger_source, "The kill switch was set by hand")
            does = (
                "Atlas cancels all orders and closes all positions now."
                if connected
                else "Atlas has no connection to IBKR, so NOTHING IS CLOSED. Close the positions in TWS."
            )
            self._notifier.notify(
                "CRITICAL",
                "kill_switch",
                f"{why}. {does}\nHighest equity {self._hwm}, last {self._last_valid_equity}.",
            )
        except Exception:
            logger.warning("Kill switch: the first alert failed", exc_info=True, extra=_DOMAIN)

    def _result_in_words(self) -> str:
        """What is still open after the liquidation, for the operator."""
        still_open = [
            f"{position.quantity:f} {symbol} ({name})"
            for name, positions in self._execution_manager.ledger.get_all_positions().items()
            for symbol, position in positions.items()
            if position.quantity
        ]
        if not still_open:
            return "All positions are closed. Atlas ends. It starts again only after you delete the kill switch file."
        return (
            f"STILL OPEN: {', '.join(still_open)}. Atlas ends now. Check TWS: closing orders sent outside trading "
            "hours wait there for the next opening. Else close the positions there."
        )

    def _create_lockfile(self) -> None:
        """Create the kill switch lockfile atomically via temp + os.replace().

        Derives the lockfile path from ``config.ibkr.trading_mode``:
        ``data/KILLSWITCH_{MODE}`` where MODE is ``LIVE`` or ``PAPER``.

        The lockfile is zero bytes.  Atomic creation is achieved by
        writing to a temporary file in the same directory, then calling
        ``os.replace()`` to atomically move it into place.

        On any ``OSError``: logs CRITICAL with ``[SYSTEM.CORE]`` and
        the OS error details.  Does NOT raise — the in-memory
        ``asyncio.Event`` is already set and ``sys.exit(1)`` proceeds
        regardless.
        """
        import os
        import tempfile
        from pathlib import Path

        lockfile_path = Path(KILL_SWITCH_DIR) / f"KILLSWITCH_{self._config.ibkr.trading_mode.upper()}"

        try:
            lockfile_path.parent.mkdir(parents=True, exist_ok=True)

            # Write to temp file in same directory, then atomic replace
            fd, temp_path_str = tempfile.mkstemp(
                suffix=".tmp",
                dir=str(lockfile_path.parent),
            )
            try:
                os.close(fd)  # Close the file descriptor — we only need zero bytes
                os.replace(temp_path_str, str(lockfile_path))
            except OSError:
                # Clean up temp file if replace failed
                with contextlib.suppress(OSError):
                    os.unlink(temp_path_str)
                raise

        except OSError:
            logger.critical(
                "Failed to create kill switch lockfile at %s",
                lockfile_path,
                exc_info=True,
                extra={"domain": "[SYSTEM.CORE]"},
            )

    def _write_kill_switch_incident(
        self,
        *,
        trigger_source: str | None,
        hwm_equity: Decimal | None,
        current_equity: Decimal | None,
        drawdown_pct: Decimal | None,
        positions: dict[str, dict[str, object]],
    ) -> None:
        """Write a standalone kill switch incident JSON to ``logs/incidents/``.

        Follows the existing ``StatePersistence._write_incident()`` filename
        pattern: ``{ISO-timestamp-with-colons-replaced}_{event_type}.json``.

        Best-effort: catches ``(OSError, TypeError, ValueError)`` and logs
        CRITICAL — never raises.
        """
        import json
        from pathlib import Path

        try:
            incidents_dir = Path(self._config.storage.log_dir) / "incidents"
            incidents_dir.mkdir(parents=True, exist_ok=True)

            timestamp = datetime.now(UTC).isoformat()
            filename = f"{timestamp.replace(':', '-')}_kill_switch_activation.json"
            incident_path = incidents_dir / filename

            # Serialize positions: convert VirtualPosition objects to dicts
            serialized_positions: dict[str, dict[str, object]] = {}
            for strat, symbols in positions.items():
                serialized_positions[strat] = {}
                for sym, pos in symbols.items():
                    serialized_positions[strat][sym] = {
                        "symbol": getattr(pos, "symbol", sym),
                        "side": getattr(pos, "side", "?"),
                        "quantity": str(getattr(pos, "quantity", "?")),
                        "avg_entry_price": str(getattr(pos, "avg_entry_price", "?")),
                        "sec_type": getattr(pos, "sec_type", "STK"),
                    }

            incident: dict[str, object] = {
                "timestamp": timestamp,
                "event_type": "kill_switch_activation",
                "trigger_source": trigger_source,
                "hwm_equity": str(hwm_equity) if hwm_equity is not None else None,
                "current_equity": str(current_equity) if current_equity is not None else None,
                "drawdown_pct": str(drawdown_pct) if drawdown_pct is not None else None,
                "positions": serialized_positions,
                "config_snapshot": {
                    "kill_switch_max_drawdown_pct": self._config.risk.kill_switch_max_drawdown_pct,
                    "daily_loss_limit": self._config.risk.daily_loss_limit,
                    "gap_scenario_action": self._config.risk.gap_scenario_action,
                    "trading_mode": self._config.ibkr.trading_mode,
                },
            }
            incident_path.write_text(json.dumps(incident, indent=2), encoding="utf-8")
            logger.info("Kill switch incident written: %s", incident_path, extra=_DOMAIN)
        except (OSError, TypeError, ValueError):
            logger.critical(
                "Failed to write kill switch incident journal",
                exc_info=True,
                extra=_DOMAIN,
            )

    def _write_daily_breaker_incident(
        self,
        *,
        session_start_equity: Decimal,
        current_equity: Decimal,
        loss_amount: Decimal,
    ) -> None:
        """Write a standalone daily circuit breaker incident JSON to ``logs/incidents/``.

        Same filename pattern as ``_write_kill_switch_incident()``.
        Best-effort: catches ``(OSError, TypeError, ValueError)`` and logs
        CRITICAL — never raises.
        """
        import json
        from pathlib import Path

        try:
            incidents_dir = Path(self._config.storage.log_dir) / "incidents"
            incidents_dir.mkdir(parents=True, exist_ok=True)

            timestamp = datetime.now(UTC).isoformat()
            filename = f"{timestamp.replace(':', '-')}_daily_circuit_breaker_activation.json"
            incident_path = incidents_dir / filename

            incident: dict[str, object] = {
                "timestamp": timestamp,
                "event_type": "daily_circuit_breaker_activation",
                "session_start_equity": str(session_start_equity),
                "current_equity": str(current_equity),
                "loss_amount": str(loss_amount),
                "daily_loss_limit": str(self._config.risk.daily_loss_limit),
                "trading_mode": self._config.ibkr.trading_mode,
            }
            incident_path.write_text(json.dumps(incident, indent=2), encoding="utf-8")
            logger.info("Daily breaker incident written: %s", incident_path, extra=_DOMAIN)
        except (OSError, TypeError, ValueError):
            logger.critical(
                "Failed to write daily circuit breaker incident journal",
                exc_info=True,
                extra=_DOMAIN,
            )

    async def run(self) -> None:
        """Main monitoring loop: concurrent triggers + periodic drawdown evaluation.

        Starts one ``asyncio.Task`` per registered trigger and a
        periodic evaluation loop.  Activates the kill switch when:
          - Any trigger's ``wait_for_trigger()`` returns normally.
          - Periodic drawdown evaluation detects a threshold breach.

        A trigger raising an exception is logged at ERROR and its task
        is cancelled — single trigger failure does NOT activate the
        kill switch.

        Runs until the kill switch event is set. If other code set it, this
        still activates the kill switch, so that positions are closed
        whoever pulled it.
        """
        await self._watch()
        if not self._activated:
            await self._activate(trigger_source="external")

    async def _watch(self) -> None:
        """Wait for a trigger, a threshold breach or the event, whichever comes first."""
        # ── Start trigger tasks ──────────────────────────────────────
        trigger_tasks: dict[asyncio.Task[None], int] = {}
        for idx, trigger in enumerate(self._triggers):
            task = asyncio.create_task(
                trigger.wait_for_trigger(),
                name=f"ks_trigger_{idx}",
            )
            trigger_tasks[task] = idx

        # ── Start periodic evaluation task ───────────────────────────
        eval_task = asyncio.create_task(
            self._evaluation_loop(),
            name="ks_eval_loop",
        )

        event_task: asyncio.Task[Any] = asyncio.create_task(self._kill_switch_event.wait(), name="ks_event")

        all_tasks: set[asyncio.Task[Any]] = {*trigger_tasks, eval_task, event_task}

        try:
            while not self._kill_switch_event.is_set() and all_tasks:
                done, _pending = await asyncio.wait(
                    all_tasks,
                    return_when=asyncio.FIRST_COMPLETED,
                )

                for completed in done:
                    all_tasks.discard(completed)

                    if completed in {event_task, eval_task}:
                        continue

                    # Trigger task completed
                    exc = completed.exception() if not completed.cancelled() else None
                    if exc is not None:
                        trigger_idx = trigger_tasks.get(completed, -1)
                        logger.error(
                            "Kill switch trigger %d raised %s — continuing with remaining triggers",
                            trigger_idx,
                            type(exc).__name__,
                            exc_info=exc,
                            extra={"domain": "[SYSTEM.CORE]"},
                        )
                        # Single trigger failure does NOT activate kill switch
                        continue

                    # Trigger returned normally → activate
                    if not self._kill_switch_event.is_set():
                        trigger_idx = trigger_tasks.get(completed, -1)
                        logger.critical(
                            "Kill switch trigger %d fired — activating",
                            trigger_idx,
                            extra=_DOMAIN,
                        )
                        await self._activate(trigger_source=f"trigger_{trigger_idx}")

            if self._activated:
                # The evaluation loop may be carrying it out, so do not cancel that yet.
                await self._activation_over.wait()

        finally:
            # Clean up remaining tasks
            for task in all_tasks:
                if not task.done():
                    task.cancel()
            # Await cancellation (suppress CancelledError)
            for task in all_tasks:
                if not task.done():
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task

    async def _evaluation_loop(self) -> None:
        """Periodic drawdown evaluation loop.

        Runs until ``_kill_switch_event`` is set.  On each tick:
          1. Call ``equity_provider.get_equity()``.
          2. Validate the result (finite, non-negative Decimal).
          3. If valid: call ``_evaluate_drawdown()``, reset failure counter.
          4. If invalid/exception: log WARNING, increment counter, skip.
          5. Sleep for ``_evaluation_interval_seconds``.
        """
        if self._before_first_evaluation is not None:
            await self._before_first_evaluation()
        while not self._kill_switch_event.is_set():
            try:
                equity = await self._equity_provider.get_equity()
            except Exception:
                self._consecutive_equity_failures += 1
                if self._consecutive_equity_failures >= self._MAX_CONSECUTIVE_EQUITY_FAILURES:
                    logger.error(
                        "Equity provider: %d consecutive failures — escalating",
                        self._consecutive_equity_failures,
                        extra=_DOMAIN,
                    )
                else:
                    logger.warning(
                        "Equity provider raised exception — skipping evaluation cycle",
                        exc_info=True,
                        extra=_DOMAIN,
                    )
                await asyncio.sleep(self._evaluation_interval_seconds)
                continue

            # Validate equity value
            if not isinstance(equity, Decimal) or not equity.is_finite() or equity < _ZERO:
                self._consecutive_equity_failures += 1
                if self._consecutive_equity_failures >= self._MAX_CONSECUTIVE_EQUITY_FAILURES:
                    logger.error(
                        "Equity provider: %d consecutive invalid values — escalating",
                        self._consecutive_equity_failures,
                        extra=_DOMAIN,
                    )
                else:
                    logger.warning(
                        "Equity provider returned invalid value (%s) — skipping evaluation cycle",
                        equity,
                        extra=_DOMAIN,
                    )
                await asyncio.sleep(self._evaluation_interval_seconds)
                continue

            # Valid equity — evaluate and reset counter
            self._last_valid_equity = equity
            self._consecutive_equity_failures = 0
            if self._on_equity is not None:
                self._on_equity(equity)
            self.equity_known.set()
            try:
                await self._evaluate_drawdown(equity)
            except Exception:
                logger.critical(
                    "The loss limits could not be checked — trying again in %.0f s",
                    self._evaluation_interval_seconds,
                    exc_info=True,
                    extra=_DOMAIN | alert("limits_unchecked"),
                )

            await asyncio.sleep(self._evaluation_interval_seconds)


def _users_of(symbol: str, pending: Mapping[tuple[str, str], Decimal], ledger: VirtualLedger | None) -> set[str]:
    """The strategies that hold *symbol*, or have an entry into it at the broker."""
    users = {name for (name, sym), value in pending.items() if sym == symbol and value}
    if ledger is not None:
        users |= {
            name
            for name, positions in ledger.get_all_positions().items()
            if symbol in positions and positions[symbol].quantity
        }
    return users


def _pending_changes(
    orders: Sequence[AuditedOrder],
    ledger: VirtualLedger | None,
    prices: SymbolPriceProvider | None,
    rates: BaseRates | None,
    stop_entries: StopEntryRule,
) -> dict[tuple[str, str], Decimal]:
    """The largest value that working orders could still add to each strategy's position in each symbol.

    It is in the base currency, and negative if they would make the position shorter.

    Exits add nothing. Stops and targets are left out while attached to their
    entry, because they can only close what it opens.
    """
    buys: dict[tuple[str, str], Decimal] = {}
    sells: dict[tuple[str, str], Decimal] = {}
    price_of: dict[tuple[str, str], Decimal] = {}
    for order in orders:
        remaining = to_execution_decimal(order.quantity - order.filled_qty)
        if order.parent_id or remaining <= _ZERO:
            continue
        key = (order.strategy_name, order.symbol)
        side = buys if order.action == "BUY" else sells
        side[key] = side.get(key, _ZERO) + remaining
        price = prices.get_last_price(order.symbol) if prices is not None else None
        limit = to_execution_decimal(order.limit_price) if order.limit_price else None
        if order.order_type in STOP_ENTRY_TYPES and order.aux_price:
            price = stop_entries.cost(order.action, to_execution_decimal(order.aux_price), limit)
        elif price is None:
            price = limit
        price_of[key] = max(price or _ZERO, price_of.get(key, _ZERO))
    exposure: dict[tuple[str, str], Decimal] = {}
    for key, price in price_of.items():
        held = ledger.get_position(*key).quantity if ledger is not None else _ZERO
        longest, shortest = held + buys.get(key, _ZERO), held - sells.get(key, _ZERO)
        sign = 1 if abs(longest) >= abs(shortest) else -1
        largest = max(abs(longest), abs(shortest))
        rate = rates.to_base(key[1]) if rates is not None else _ONE
        exposure[key] = sign * max(largest - abs(held), _ZERO) * price * rate
    return exposure


# ── RiskGate ──────────────────────────────────────────────────────────────────


class RiskGate:
    """10-gate sequential risk validation pipeline.

    Every order passes through gates 1-10 in strict sequential order.
    The first gate to reject terminates evaluation immediately; no
    subsequent gates are evaluated.

    Gate 5 is the ONLY gate that truncates (reduces quantity).
    Gate 10 is the ONLY gate that is advisory (always passes).
    All other gates either pass or reject.

    Orders that only reduce or close a position skip the gates that limit
    new risk (3, 5, 6, 7, 8 and 9) and the daily halt.

    All monetary arithmetic uses ``decimal.Decimal`` exclusively
    (``tech_constraints.md`` §1, Property 3).
    """

    def __init__(  # noqa: PLR0913 — every source is optional, so that each gate can be tested alone
        self,
        config: object,
        kill_switch_event: asyncio.Event,
        rate_limiter: object | None = None,
        rate_limiter_queue_depth_threshold: int = 25,
        rth_checker: RTHChecker | None = None,
        capital_checker: CapitalReservationChecker | None = None,
        price_provider: SymbolPriceProvider | None = None,
        equity_provider: Callable[[], Decimal | None] | None = None,
        halt_checker: Callable[[], bool] | None = None,
        entry_block: Callable[[str], str | None] | None = None,
        rates: BaseRates | None = None,
        knows_price_steps: Callable[[str], bool] | None = None,
    ) -> None:
        from src.core.config import SystemConfig

        if not isinstance(config, SystemConfig):
            msg = f"config must be a SystemConfig instance, got {type(config).__name__}"
            raise TypeError(msg)

        self._config: SystemConfig = config
        self._kill_switch_event: asyncio.Event = kill_switch_event
        self._rate_limiter: object | None = rate_limiter
        self._rate_limiter_queue_depth_threshold: int = rate_limiter_queue_depth_threshold
        self._rth_checker: RTHChecker | None = rth_checker
        self._capital_checker: CapitalReservationChecker | None = capital_checker
        self._price_provider: SymbolPriceProvider | None = price_provider
        self._equity_provider = equity_provider
        self._halt_checker = halt_checker
        self._rates = rates
        """Without rates, every price counts as an amount in the base currency."""
        self._knows_price_steps = knows_price_steps
        self._entry_block = entry_block
        """Why a strategy may not open positions now, by its name. ``None`` if it may."""

        # Pre-extract risk config values as Decimal for gate computations
        self._per_strategy_max_notional: Decimal = to_execution_decimal(config.risk.per_strategy_max_notional)
        self._per_strategy_max_contracts: Decimal = to_execution_decimal(float(config.risk.per_strategy_max_contracts))
        self._max_position_size: Decimal = to_execution_decimal(config.risk.max_position_size)
        self._concentration_limit_pct: Decimal = to_execution_decimal(config.risk.concentration_limit_pct)
        max_currency = config.risk.max_currency_exposure_pct
        self._max_currency_exposure_pct = to_execution_decimal(max_currency) if max_currency is not None else None
        self._price_cap_ratio: Decimal = to_execution_decimal(config.risk.price_cap_pct) / Decimal("100")
        self._stop_entries = config.risk.stop_entries
        self._entry_collar_ratio: Decimal = to_execution_decimal(config.risk.entry_collar_pct) / Decimal("100")

    def pending_exposure(
        self, working_orders: Sequence[AuditedOrder], ledger: VirtualLedger | None
    ) -> dict[tuple[str, str], Decimal]:
        """What working orders could still add in the base currency, for each strategy and symbol."""
        changes = _pending_changes(working_orders, ledger, self._price_provider, self._rates, self._stop_entries)
        return {key: abs(value) for key, value in changes.items()}

    def evaluate(  # noqa: PLR0911, PLR0912, PLR0913, PLR0915
        self,
        *,
        strategy_name: str,
        symbol: str,
        action: str,
        quantity: Decimal,
        limit_price: Decimal | None,
        last_price: Decimal,
        bar_close_time: datetime,
        timeframe: str,
        bracket_policy: BracketPolicy,
        stop_loss_price: Decimal | None,
        take_profit_price: Decimal | None,
        is_exit_order: bool,
        allow_outside_rth: bool = False,
        virtual_ledger: VirtualLedger | None = None,
        now_utc: datetime | None = None,
        strategy_type: str = "single_symbol",
        working_orders: Sequence[AuditedOrder] = (),
        for_todays_open: bool = False,
        entry_stop: Decimal | None = None,
    ) -> GateResult:
        """Evaluate a signal through the 10-gate sequential pipeline.

        Parameters
        ----------
        strategy_name
            Name of the strategy submitting the signal.
        symbol
            Instrument ticker.
        action
            ``"BUY"`` or ``"SELL"``.
        quantity
            Absolute delta quantity (unsigned ``Decimal``).
        limit_price
            Limit price for limit orders.  ``None`` for market orders.
        last_price
            Current market reference price for Gate 8 (price cap).
        bar_close_time
            UTC timestamp of the bar close that generated this signal.
        timeframe
            Strategy timeframe (e.g. ``"5 mins"``).
        bracket_policy
            ``MANDATORY`` or ``EXEMPT`` — controls Gate 9.
        stop_loss_price
            SL price from signal metadata.  ``None`` if not provided.
        take_profit_price
            TP price from signal metadata.  ``None`` if not provided.
        is_exit_order
            ``True`` for orders that only reduce or close a position.
            They skip the daily halt, the entry block and Gates 3, 5, 6, 7, 8 and 9.
        allow_outside_rth
            ``True`` to bypass Gate 2 (RTH check).
        virtual_ledger
            The ``VirtualLedger`` instance for Gate 6 (concentration).
        now_utc
            Injectable UTC timestamp for testing.  Defaults to
            ``datetime.now(UTC)``.
        strategy_type
            ``"single_symbol"`` (default) or ``"universe"``.  Universe
            strategies skip Gates 3 (no-fly zone), 4 (signal freshness),
            and conditionally Gate 9 (bracket check when EXEMPT).
        working_orders
            Orders the broker is working. What they could still add to
            positions counts in Gates 6 and 7.
        for_todays_open
            ``True`` for an order sent before the open, to trade from the
            opening auction. Gate 2 allows it on a trading day, and Gate 8
            uses ``risk.entry_collar_pct``.
        entry_stop
            The level that the price must reach before an entry fills. Gates
            5 to 7 then count the most that it can cost, and Gate 8 compares
            the limit with this level by ``risk.entry_stop_limit_pct``.

        Returns
        -------
        GateResult
            Outcome of the evaluation.
        """
        if now_utc is None:
            now_utc = datetime.now(UTC)

        current_qty = quantity

        # ── Gate 1: Kill switch ──────────────────────────────────────
        if self._kill_switch_event.is_set():
            logger.warning(
                "Gate 1 REJECT: kill switch active — strategy=%s symbol=%s",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
            return GateResult(
                outcome="rejected",
                gate_number=1,
                rejection_reason="kill_switch_active",
            )

        # Beside Gate 1: the daily loss limit stops new risk until the next day
        if not is_exit_order and self._halt_checker is not None and self._halt_checker():
            logger.warning(
                "Gate 1 REJECT: daily loss limit reached — strategy=%s symbol=%s",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
            return GateResult(
                outcome="rejected",
                gate_number=1,
                rejection_reason="daily_halt_active",
            )

        # Beside Gate 1: a strategy that is paused, or no longer the one that was tested, only closes
        blocked = None if is_exit_order or self._entry_block is None else self._entry_block(strategy_name)
        if blocked is not None:
            logger.warning(
                "Gate 1 REJECT: %s opens no positions: %s — symbol=%s", strategy_name, blocked, symbol, extra=_DOMAIN
            )
            return GateResult(outcome="rejected", gate_number=1, rejection_reason=blocked)

        # Beside Gate 1: limits need the value in the base currency, and an old rate gives a wrong one
        if not is_exit_order and self._rates is not None and not self._rates.can_open(symbol):
            logger.critical(
                "Gate 1 REJECT: the exchange rate is too old — strategy=%s symbol=%s",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
            return GateResult(outcome="rejected", gate_number=1, rejection_reason="exchange_rate_too_old")

        # Beside Gate 1: IBKR refuses a price between two steps
        if not is_exit_order and self._knows_price_steps is not None and not self._knows_price_steps(symbol):
            logger.critical(
                "Gate 1 REJECT: IBKR did not say in which steps %s is priced — strategy=%s",
                symbol,
                strategy_name,
                extra=_DOMAIN,
            )
            return GateResult(outcome="rejected", gate_number=1, rejection_reason="price_steps_unknown")

        # ── Gate 2: RTH check ───────────────────────────────────────
        if (
            not allow_outside_rth
            and self._rth_checker is not None
            and not self._rth_checker.is_within_rth(symbol, now_utc)
            and not (for_todays_open and self._rth_checker.opens_later_today(symbol, now_utc))
        ):
            logger.warning(
                "Gate 2 REJECT: outside RTH — strategy=%s symbol=%s",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
            return GateResult(
                outcome="rejected",
                gate_number=2,
                rejection_reason="outside_rth",
            )

        # ── Gate 3: No-fly zone ─────────────────────────────────────
        if strategy_type == "universe":
            logger.debug(
                "Gate 3 SKIP: no-fly zone skipped for universe strategy — strategy=%s symbol=%s",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
        elif not is_exit_order and timeframe in _NO_FLY_TIMEFRAMES:
            et_now = now_utc.astimezone(_ET)
            et_time = et_now.hour * 60 + et_now.minute
            no_fly_start = _NO_FLY_START_HOUR * 60 + _NO_FLY_START_MINUTE  # 955
            no_fly_end = _NO_FLY_END_HOUR * 60 + _NO_FLY_END_MINUTE  # 960
            if no_fly_start <= et_time < no_fly_end:
                logger.warning(
                    "Gate 3 REJECT: no-fly zone (15:55-16:00 ET) — strategy=%s symbol=%s timeframe=%s",
                    strategy_name,
                    symbol,
                    timeframe,
                    extra=_DOMAIN,
                )
                return GateResult(
                    outcome="rejected",
                    gate_number=3,
                    rejection_reason="no_fly_zone",
                )

        # ── Gate 4: Signal freshness ────────────────────────────────
        if strategy_type == "universe":
            logger.debug(
                "Gate 4 SKIP: signal freshness skipped for universe strategy — strategy=%s symbol=%s",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
        else:
            freshness_window = _FRESHNESS_WINDOWS.get(timeframe)
            if freshness_window is not None:
                elapsed = now_utc - bar_close_time
                if elapsed > freshness_window:
                    logger.warning(
                        "Gate 4 REJECT: signal stale — strategy=%s symbol=%s timeframe=%s elapsed=%s window=%s",
                        strategy_name,
                        symbol,
                        timeframe,
                        elapsed,
                        freshness_window,
                        extra=_DOMAIN,
                    )
                    return GateResult(
                        outcome="rejected",
                        gate_number=4,
                        rejection_reason="signal_stale",
                    )

        # ── Gate 5: Static size cap ─────────────────────────────────
        # Limits, equity and capital are in the base currency. Gate 8 compares prices as they are quoted.
        rate = self._rates.to_base(symbol) if self._rates is not None else _ONE
        base_price = last_price * rate
        order_price = base_price
        if entry_stop is not None:
            order_price = self._stop_entries.cost(action, entry_stop, limit_price) * rate
        notional = current_qty * order_price

        ceiling = largest_size(
            order_price,
            max_shares=self._per_strategy_max_contracts,
            max_amounts=(self._per_strategy_max_notional, self._max_position_size),
        )

        if not is_exit_order and current_qty > ceiling:
            current_qty = ceiling
            if current_qty <= _ZERO:
                logger.warning(
                    "Gate 5 REJECT: truncated to zero — strategy=%s symbol=%s notional=%s ceiling=%s",
                    strategy_name,
                    symbol,
                    notional,
                    ceiling,
                    extra=_DOMAIN,
                )
                return GateResult(
                    outcome="rejected",
                    gate_number=5,
                    rejection_reason="truncated_to_zero",
                )
            logger.warning(
                "Gate 5 TRUNCATED: strategy=%s symbol=%s requested=%s truncated_to=%s ceiling=%s",
                strategy_name,
                symbol,
                quantity,
                current_qty,
                ceiling,
                extra=_DOMAIN,
            )

        # ── Gate 6: Portfolio concentration ──────────────────────────
        pending = self.pending_exposure(working_orders, virtual_ledger)
        if not is_exit_order:
            taken = {sym for (_, sym), value in pending.items() if value > _ZERO}
            if virtual_ledger is not None:
                taken |= virtual_ledger.open_symbols()
            if pair := same_group([symbol], sorted(taken), self._config.execution):
                logger.warning(
                    "Gate 6 REJECT: %s holds the same as %s, which the account already has — strategy=%s",
                    *pair,
                    strategy_name,
                    extra=_DOMAIN,
                )
                users = _users_of(pair[1], pending, virtual_ledger)
                return GateResult(
                    outcome="rejected",
                    gate_number=6,
                    rejection_reason=used_up_by("other_fund_of_the_group", users, but=strategy_name),
                )
        order_notional = current_qty * order_price
        if not is_exit_order and self._equity_provider is not None:
            equity = self._equity_provider()
            exposure = order_notional + sum((n for (_, sym), n in pending.items() if sym == symbol), _ZERO)
            if virtual_ledger is not None:
                for strat_positions in virtual_ledger.get_all_positions().values():
                    if symbol in strat_positions:
                        exposure += abs(strat_positions[symbol].quantity) * base_price
            reason = concentration_problem(exposure, equity, self._concentration_limit_pct)
            if reason is not None:
                reason = used_up_by(reason, _users_of(symbol, pending, virtual_ledger), but=strategy_name)
                logger.warning(
                    "Gate 6 REJECT: %s — strategy=%s symbol=%s exposure=%s equity=%s limit=%s%%",
                    reason,
                    strategy_name,
                    symbol,
                    exposure,
                    equity,
                    self._concentration_limit_pct,
                    extra=_DOMAIN,
                )
                return GateResult(outcome="rejected", gate_number=6, rejection_reason=reason)

        # Beside Gate 6: exposure to one foreign currency, if there is a limit
        if not is_exit_order and self._max_currency_exposure_pct is not None and virtual_ledger is not None:
            exposure_of = {
                sym: self._config.execution.listing(sym).exposure_currency
                for sym in {symbol, *(sym for _, sym in pending), *virtual_ledger.open_symbols()}
            }
            currency = exposure_of[symbol]
            base = self._config.risk.base_currency
            held = [(name, v) for (name, sym), v in virtual_ledger.values(base).items() if exposure_of[sym] == currency]
            waiting = [
                (name, value)
                for (name, sym), value in _pending_changes(
                    working_orders, virtual_ledger, self._price_provider, self._rates, self._stop_entries
                ).items()
                if exposure_of[sym] == currency
            ]
            side = 1 if action == "BUY" else -1
            reason = None
            if currency != base:
                reason = currency_exposure_problem(
                    sum((value for _, value in held), _ZERO),
                    side * order_notional,
                    [value for _, value in waiting],
                    self._equity_provider() if self._equity_provider is not None else None,
                    self._max_currency_exposure_pct,
                )
            if reason is not None:
                same_side = (name for name, value in (*held, *waiting) if side * value > _ZERO)
                reason = used_up_by(reason, same_side, but=strategy_name)
                logger.warning(
                    "Gate 6 REJECT: %s — strategy=%s symbol=%s currency=%s held=%s order=%s limit=%s%%",
                    reason,
                    strategy_name,
                    symbol,
                    currency,
                    sum((value for _, value in held), _ZERO),
                    order_notional,
                    self._max_currency_exposure_pct,
                    extra=_DOMAIN,
                )
                return GateResult(outcome="rejected", gate_number=6, rejection_reason=reason)

        # ── Gate 7: Capital reservation ─────────────────────────────
        if not is_exit_order and self._capital_checker is not None:
            # Working entries have a claim on the capital already.
            reserved = sum((n for (strat, _), n in pending.items() if strat == strategy_name), _ZERO)
            if not self._capital_checker.check(strategy_name, order_notional + reserved):
                logger.warning(
                    "Gate 7 REJECT: insufficient capital — strategy=%s notional=%s working_entries=%s",
                    strategy_name,
                    order_notional,
                    reserved,
                    extra=_DOMAIN,
                )
                return GateResult(
                    outcome="rejected",
                    gate_number=7,
                    rejection_reason="insufficient_capital",
                )

        # ── Gate 8: Price cap ───────────────────────────────────────
        if entry_stop is not None and not is_exit_order:
            if not self._stop_entries.allows(action, entry_stop, limit_price):
                logger.warning(
                    "Gate 8 REJECT: the limit %s is too far from the entry stop %s — strategy=%s symbol=%s max=%s%%",
                    limit_price,
                    entry_stop,
                    strategy_name,
                    symbol,
                    self._stop_entries.limit_pct,
                    extra=_DOMAIN,
                )
                return GateResult(outcome="rejected", gate_number=8, rejection_reason="price_cap_exceeded")
        elif limit_price is not None and not is_exit_order:
            max_ratio = self._entry_collar_ratio if for_todays_open else self._price_cap_ratio
            if not price_is_acceptable(action, limit_price, last_price, max_ratio, at_the_open=for_todays_open):
                logger.warning(
                    "Gate 8 REJECT: price cap exceeded — strategy=%s symbol=%s limit_price=%s last_price=%s max=%s",
                    strategy_name,
                    symbol,
                    limit_price,
                    last_price,
                    last_price * max_ratio,
                    extra=_DOMAIN,
                )
                return GateResult(
                    outcome="rejected",
                    gate_number=8,
                    rejection_reason="price_cap_exceeded",
                )

        # ── Gate 9: Bracket check ───────────────────────────────────
        if strategy_type == "universe" and bracket_policy == BracketPolicy.EXEMPT:
            logger.debug(
                "Gate 9 SKIP: bracket check skipped for universe strategy (EXEMPT) — strategy=%s symbol=%s",
                strategy_name,
                symbol,
                extra=_DOMAIN,
            )
        elif (
            not is_exit_order
            and bracket_policy == BracketPolicy.MANDATORY
            and (stop_loss_price is None or take_profit_price is None)
        ):
            logger.warning(
                "Gate 9 REJECT: missing brackets — strategy=%s symbol=%s sl=%s tp=%s",
                strategy_name,
                symbol,
                stop_loss_price,
                take_profit_price,
                extra=_DOMAIN,
            )
            return GateResult(
                outcome="rejected",
                gate_number=9,
                rejection_reason="missing_brackets",
            )

        # ── Gate 10: Rate limiter advisory ──────────────────────────
        if self._rate_limiter is not None:
            queued = getattr(self._rate_limiter, "pending_count", 0)
            if queued >= self._rate_limiter_queue_depth_threshold:
                logger.warning(
                    "Gate 10 ADVISORY: rate limiter backpressure — pending=%d threshold=%d strategy=%s symbol=%s",
                    queued,
                    self._rate_limiter_queue_depth_threshold,
                    strategy_name,
                    symbol,
                    extra=_DOMAIN,
                )
            # Gate 10 always passes — advisory only

        # ── All gates passed ────────────────────────────────────────
        if current_qty != quantity:
            return GateResult(
                outcome="truncated",
                gate_number=5,
                final_quantity=current_qty,
            )

        return GateResult(
            outcome="accepted",
            gate_number=10,
            final_quantity=current_qty,
        )


# ── Module __all__ ───────────────────────────────────────────────────────────

__all__: list[str] = [
    "BracketPolicy",
    "CapitalReservationChecker",
    "CircuitBreakerState",
    "DailyCircuitBreaker",
    "DrawdownMonitor",
    "GateResult",
    "KillSwitchMonitor",
    "KillSwitchTrigger",
    "LockfileTrigger",
    "RTHChecker",
    "RiskGate",
    "TickBasedEquityProvider",
]
