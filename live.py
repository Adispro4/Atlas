"""Live trading system entry point.

Connects to TWS/IB Gateway via IBKRGateway, runs the async event loop
with dispatcher, heartbeat monitor, and strategy dispatch (Phase 5).

Usage::

    python live.py --config config/config.yaml

Sequence:
  1. Parse --config CLI argument.
  2. Resolve config path via resolve_config_path().
  3. Load and validate config via load_and_validate_config().
  4. Call configure_logging() immediately after validation.
  5. Check for KILLSWITCH_{MODE} lockfile -- exit(1) if present.
  6. Claim the files, port and client ID of the account -- exit(1) if another process has them.
  7. Register SIGINT/SIGTERM handlers for graceful shutdown.
  8. Create LiveContext, IBKRGateway, run via asyncio.run().

``python live.py telegram`` helps to set up the alerts, and starts nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sqlite3
import sys
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.core.alerts import alert
from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.const import FIRST_LIVE_REQUEST_ID, KILL_SWITCH_DIR
from src.core.errors import ConfigurationError, IBKRConnectionError
from src.core.logging import configure_logging
from src.core.markets import MARKETS, US, Market, first_to_open
from src.notifications import AlertLogHandler, create_notifier
from src.notifications.setup import set_up_telegram


if TYPE_CHECKING:
    from src.core.types import NotifierProtocol
    from src.execution.orchestration.release_loader import LoadedReleases
    from src.execution.orders.execution import VirtualLedger
    from src.notifications import TelegramNotifier


logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_KILL_SWITCH_EXIT_TIMEOUT_SECONDS = 45.0
"""Longest wait for the kill switch to finish liquidating before disconnecting."""

_ACCOUNT_CURRENCY_TIMEOUT_SECONDS = 60.0

_COMMAND_TIMEOUT_SECONDS = 40.0
"""Longest wait of a command for the running process, which may itself wait for IBKR."""

_API_CLOSE_TIMEOUT_SECONDS = 3
"""Longest wait at the end for requests that are being answered."""


def _number(text: str) -> Decimal:
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        msg = f"not a number: {text!r}"
        raise argparse.ArgumentTypeError(msg) from exc


def _build_parser() -> argparse.ArgumentParser:
    """Build the live.py argument parser.

    Supports three modes:
      - No subcommand: run the gateway (existing behavior).
      - ``flatten``: send a flatten command to the running API server.
      - ``reduce``: send a reduce command to the running API server.
      - ``resume``: let a strategy trade again.
      - ``price``: list or enter prices that IBKR did not report.
      - ``telegram``: set up the alerts by Telegram, or send a test message.
    """
    parser = argparse.ArgumentParser(
        prog="live",
        description="Live trading system -- TWS Gateway & strategy execution.",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="Path to config.yaml (default: config/config.yaml)",
    )
    parser.add_argument(
        "--wait-for-previous",
        type=int,
        default=0,
        metavar="SECONDS",
        help="Let a trading process of this account that is stopping end first. The dashboard uses it for a restart",
    )
    subparsers = parser.add_subparsers(dest="command")

    # flatten subcommand
    flatten_parser = subparsers.add_parser("flatten", help="Flatten a strategy's position in a symbol")
    flatten_parser.add_argument("--strategy", type=str, required=True, help="Strategy name")
    flatten_parser.add_argument("--symbol", type=str, required=True, help="Instrument symbol (e.g. AAPL)")
    flatten_parser.add_argument("--config", type=str, default=None, dest="config_override", help="Config path override")

    # reduce subcommand
    reduce_parser = subparsers.add_parser("reduce", help="Reduce a strategy's position by quantity")
    reduce_parser.add_argument("--strategy", type=str, required=True, help="Strategy name")
    reduce_parser.add_argument("--symbol", type=str, required=True, help="Instrument symbol (e.g. AAPL)")
    reduce_parser.add_argument("--quantity", type=float, required=True, help="Number of units to reduce")
    reduce_parser.add_argument("--config", type=str, default=None, dest="config_override", help="Config path override")

    # resume subcommand
    resume_parser = subparsers.add_parser("resume", help="Let a strategy trade that is paused or stopped after errors")
    resume_parser.add_argument("--strategy", type=str, required=True, help="Strategy name")
    resume_parser.add_argument(
        "--cause-solved",
        action="store_true",
        help="Confirm that the cause is solved, which a strategy needs that was stopped after errors three times",
    )
    resume_parser.add_argument("--config", type=str, default=None, dest="config_override", help="Config path override")

    # price subcommand
    price_parser = subparsers.add_parser(
        "price", help="List trades whose price IBKR did not report, or enter one from the IBKR statement"
    )
    price_parser.add_argument("--trade", type=int, default=None, help="Number of the trade")
    price_parser.add_argument("--price", type=_number, default=None, help="Its price. Zero for shares from a split")
    price_parser.add_argument("--config", type=str, default=None, dest="config_override", help="Config path override")

    telegram_parser = subparsers.add_parser("telegram", help="Set up the alerts by Telegram, or send a test message")
    telegram_parser.add_argument(
        "--config", type=str, default=None, dest="config_override", help="Config path override"
    )

    return parser


def _wait_for_previous(trading_mode: str, seconds: int) -> None:
    """Return once no process trades *trading_mode*. Exit 1 if one still does after *seconds*."""
    import time

    from src.core.file_lock import is_locked
    from src.core.run_window import trading_lock

    deadline = time.monotonic() + seconds
    while is_locked(trading_lock(trading_mode).path):
        if time.monotonic() >= deadline:
            print(f"Fatal: the {trading_mode} trading before this one still runs after {seconds} s", file=sys.stderr)
            sys.exit(1)
        time.sleep(0.5)


def _check_kill_switch(config: SystemConfig) -> None:
    """Check for KILLSWITCH_{MODE} lockfile. Exit 1 if present (Req 13.3)."""
    mode = config.ibkr.trading_mode.upper()
    lockfile = Path(KILL_SWITCH_DIR) / f"KILLSWITCH_{mode}"
    if lockfile.exists():
        logger.critical(
            "Kill switch lockfile found: %s -- refusing to start. Delete the lockfile manually to re-enable.",
            lockfile,
            extra=_DOMAIN,
        )
        sys.exit(1)


def _resume_strategy(config: SystemConfig, strategy_name: str, *, cause_solved: bool = False) -> int:
    """Let a strategy that Atlas stopped trade again. Returns the exit code.

    A running process does it itself, because only that can start the strategy at once.
    """
    from src.core.errors import StateTransitionError
    from src.core.file_lock import is_locked
    from src.core.run_window import trading_lock
    from src.execution.state.state import resume_strategy

    if is_locked(trading_lock(config.ibkr.trading_mode).path):
        path = f"/api/strategy/{strategy_name}/resume"
        answer = asyncio.run(_ask_live(config, path, {"cause_solved": cause_solved}))
        if answer is None:
            return 1
        print(answer["message"])
        return 0

    state_db = Path(config.storage.live_state_db)
    if not state_db.exists():
        print(f"Error: no state database at {state_db}", file=sys.stderr)
        return 1
    try:
        stopped_because = resume_strategy(
            state_db, Path(config.storage.audit_db), strategy_name, cause_solved=cause_solved
        )
    except StateTransitionError as exc:
        print(f"Error: {exc}: --cause-solved", file=sys.stderr)
        return 1
    if stopped_because is None:
        print(f"Error: '{strategy_name}' is not paused or stopped after errors", file=sys.stderr)
        return 1
    print(f"'{strategy_name}' may trade again (it was {stopped_because}). It runs when live.py starts.")
    return 0


def _trade_prices(config: SystemConfig, trade_id: int | None, price: Decimal | None) -> int:
    """List trades without a price, or enter one. Returns the exit code."""
    from contextlib import closing

    from src.core.errors import StateError
    from src.core.file_lock import is_locked
    from src.core.releases import open_read_only
    from src.core.run_window import trading_lock
    from src.execution.state.trade_prices import enter_price_while_stopped, open_prices

    state_db = Path(config.storage.live_state_db)
    if not state_db.exists():
        print(f"Error: no state database at {state_db}", file=sys.stderr)
        return 1
    if (trade_id is None) != (price is None) or (price is not None and not (price.is_finite() and price >= 0)):
        print("Error: give both --trade and --price, a number that is not negative", file=sys.stderr)
        return 1
    try:
        if trade_id is None or price is None:
            with closing(open_read_only(state_db)) as conn:
                print("\n".join(map(str, open_prices(conn))) or "The price of every trade is known.")
        elif is_locked(trading_lock(config.ibkr.trading_mode).path):
            answer = asyncio.run(_ask_live(config, f"/api/trades/{trade_id}/price", {"price": str(price)}))
            if answer is None:
                return 1
            print(answer["message"])
        else:
            enter_price_while_stopped(state_db, trade_id, price)
            print(f"Trade {trade_id} now counts with a price of {price}")
    except (StateError, sqlite3.Error) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


async def _ask_live(config: SystemConfig, path: str, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Send a command to the running trading process. Returns its answer, or ``None`` with the error printed."""
    import httpx

    from src.core.live_api import TOKEN_HEADER, read_token

    token = read_token(Path(config.storage.live_state_db))
    if token is None:
        print("Error: no token of a running live.py. Is it running, and has it finished starting?", file=sys.stderr)
        return None
    # No proxy from the environment: this goes to this computer only.
    async with httpx.AsyncClient(timeout=_COMMAND_TIMEOUT_SECONDS, trust_env=False) as client:
        try:
            response = await client.post(
                f"http://127.0.0.1:{config.monitoring.api_port}{path}", json=body, headers={TOKEN_HEADER: token}
            )
            answer = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            print(f"Error: live.py did not answer ({exc or type(exc).__name__}). Is it running?", file=sys.stderr)
            return None
    if response.is_error:
        print(f"Error: {answer.get('detail', response.text)}", file=sys.stderr)
        return None
    return dict(answer)


async def _run_cli_command(config: SystemConfig, command: str, args: argparse.Namespace) -> int:
    """Send a position command to the running live.py API server.

    Returns exit code: 0 on success, 1 on failure.
    """
    import math

    # Validate symbol format before sending
    if not re.fullmatch(r"[A-Z0-9._\-]{1,20}", args.symbol):
        print(f"Error: invalid symbol format: {args.symbol}", file=sys.stderr)
        return 1

    # Check kill switch lockfile
    mode = config.ibkr.trading_mode.upper()
    lockfile = Path(KILL_SWITCH_DIR) / f"KILLSWITCH_{mode}"
    if lockfile.exists():
        print(f"Error: kill switch lockfile present: {lockfile}", file=sys.stderr)
        return 1

    # Validate reduce-specific inputs
    if command == "reduce" and (not math.isfinite(args.quantity) or args.quantity <= 0):
        print(f"Error: quantity must be positive and finite, got {args.quantity}", file=sys.stderr)
        return 1

    body = {"quantity": args.quantity} if command == "reduce" else None
    data = await _ask_live(config, f"/api/strategy/{args.strategy}/{command}/{args.symbol}", body)
    if data is None:
        return 1

    if data["status"] == "submitted":
        print(f"Order submitted: order_id={data['order_id']}")
        return 0

    print(f"Command {data['status']}: {data.get('reason', 'unknown')}", file=sys.stderr)
    return 1


async def _run_gateway(config: SystemConfig, config_path: Path, notifier: NotifierProtocol | None = None) -> None:  # noqa: PLR0912, PLR0915 — boot sequence grows with each feature phase
    """Create LiveContext + IBKRGateway and run the async lifecycle.

    This is the coroutine passed to asyncio.run(). Feature 5.x will
    extend it with strategy dispatch, capital allocation, etc.

    Boot sequence (Feature 4.2):
      1. Create janus queue + RequestIdDispenser (Feature 4.1).
      2. Create OrderIdDispenser with SQLite persistence (Feature 4.2).
      3. Create AsyncTokenBucketRateLimiter from config (Feature 4.2).
      4. Bundle into LiveContext.
      5. Create IBKRGateway with rate_limiter.
      6. After connection handshake, seed OrderIdDispenser from TWS nextValidId.
      7. On shutdown, close rate limiter before janus queue.
    """
    import contextlib
    import time

    import janus

    from src.core.bar_checks import BarChecker
    from src.core.context import LiveContext
    from src.core.currency import MissingRateError
    from src.core.errors import IBKRError
    from src.core.position_sizes import PositionSizes
    from src.core.precision import to_execution_decimal
    from src.core.request_ids import RequestIdDispenser
    from src.data.historical.accepted_jumps import read_accepted_jumps
    from src.data.historical.parquet_store import ParquetStore
    from src.data.live.feed_manager import FeedManager
    from src.execution.orchestration.bar_keeper import BarKeeper
    from src.execution.orchestration.broker_requests import BrokerRequests
    from src.execution.orchestration.capital import CapitalAllocator
    from src.execution.orchestration.daily_runner import DailyRunner
    from src.execution.orchestration.dispatcher import StrategyDispatcher
    from src.execution.orchestration.drift_check import DriftCheck
    from src.execution.orchestration.instruments import InstrumentFinder
    from src.execution.orchestration.release_loader import load_releases
    from src.execution.orchestration.run_window import hold_run_windows
    from src.execution.orchestration.schedule import MorningSchedule
    from src.execution.orchestration.summaries import Summaries
    from src.execution.orchestration.turns import MorningTurns
    from src.execution.orders.broker_events import BrokerEventProcessor
    from src.execution.orders.execution import ExecutionManager, VirtualLedger
    from src.execution.orders.price_steps import PriceRules
    from src.execution.orders.prices import PriceBook
    from src.execution.orders.rates import LiveRates
    from src.execution.orders.risk import (
        DailyCircuitBreaker,
        KillSwitchMonitor,
        LockfileTrigger,
        RiskGate,
        TickBasedEquityProvider,
    )
    from src.execution.orders.trading_hours import TradingHours
    from src.execution.shutdown import ShutdownManager
    from src.execution.state.changed_terms import pause_after_changes
    from src.execution.state.connection import ConnectionWatch
    from src.execution.state.drift_records import DriftRecords
    from src.execution.state.history import EquityRecorder, TradingTerms, report_failure
    from src.execution.state.outside_changes import OutsideChanges
    from src.execution.state.rate_history import complete_trades
    from src.execution.state.reconciliation import BootReconciler, ReconciliationResult
    from src.execution.state.reconnection import watch_reconnections
    from src.execution.state.state import StatePersistence
    from src.execution.universe.universe_scheduler import EODRefreshTask, UniverseRebalanceScheduler
    from src.gateway.gateway import IBKRGateway
    from src.gateway.order_ids import OrderIdDispenser
    from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter

    if left_out := config.risk.amounts_left_out:
        logger.critical(
            "Refusing to start: the config does not say risk.%s. Amounts are in %s.",
            ", risk.".join(left_out),
            config.risk.base_currency,
            extra=_DOMAIN,
        )
        sys.exit(1)
    try:
        releases = load_releases(config)
    except ConfigurationError as exc:
        logger.critical("Refusing to start: %s", exc, extra=_DOMAIN)
        sys.exit(1)
    config = releases.config

    janus_queue: janus.Queue[dict] = janus.Queue()
    dispenser = RequestIdDispenser(start_id=FIRST_LIVE_REQUEST_ID)

    # Order ID dispenser: persists to live_state.sqlite (Feature 4.2)
    db_path = Path(config.storage.live_state_db).resolve()
    order_id_dispenser = OrderIdDispenser(db_path=db_path, start_id=1)

    # Rate limiter: reads capacity from config (Feature 4.2)
    rate_limiter = AsyncTokenBucketRateLimiter(
        capacity=config.ibkr.outbound_msg_rate_limit,
        refill_rate=float(config.ibkr.outbound_msg_rate_limit),
    )

    context = LiveContext(
        config=config,
        janus_queue=janus_queue,
        request_id_dispenser=dispenser,
        order_id_dispenser=order_id_dispenser,
        rate_limiter=rate_limiter,
        state_db_path=Path(config.storage.live_state_db).resolve(),
        audit_db_path=Path(config.storage.audit_db).resolve(),
        notifier=notifier,
    )

    gateway = IBKRGateway(context, rate_limiter=rate_limiter)

    async with gateway:
        # Seed dispenser from TWS after connection handshake (Feature 4.2)
        if gateway.next_valid_order_id is not None:
            order_id_dispenser.seed(gateway.next_valid_order_id)

        # Broker replies reach their consumers only while this task runs, so it
        # starts before reconciliation and ends after teardown.
        connection_events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        gateway.register_consumer("connection_watch", connection_events, frozenset({"tws_fatal_disconnect"}))
        connection = ConnectionWatch(gateway, context.notifier)
        connection_task = asyncio.create_task(connection.run(), name="connection_status")
        broker_events_task = asyncio.create_task(gateway.run_dispatcher(), name="gateway_dispatcher")

        # ── Feature 4.3/8.2: ParquetStore + FeedManager ─────────
        parquet_store = ParquetStore(storage_root=Path(config.storage.historical_data_path).resolve())
        feed_manager = FeedManager(gateway=gateway, context=context)

        # ── Feature 4.5: State persistence lifecycle ─────────────────
        base_currency = config.risk.base_currency
        requests = BrokerRequests(gateway, context.request_id_dispenser)
        rates = LiveRates(base_currency, lambda symbol: config.execution.listing(symbol).currency, requests)
        ledger = VirtualLedger(rates)
        async with StatePersistence(context, ledger, release_ids=releases.ids) as state_persistence:
            state_persistence.use_base_currency(base_currency)
            try:
                await rates.start(state_persistence)
            except MissingRateError as exc:
                logger.critical("Refusing to start: %s", exc, extra=_DOMAIN)
                sys.exit(1)
            await complete_trades(state_persistence, requests)

            # Rehydrate positions from live_state.sqlite (Feature 4.5)
            loaded = state_persistence.rehydrate_positions(ledger)
            logger.info("Rehydrated %d positions from state DB", loaded, extra=_DOMAIN)

            await pause_after_changes(state_persistence, config, releases.trading, context.notifier)

            # ── Feature 4.6: Boot reconciliation gate ────────────────
            kill_switch_event = asyncio.Event()
            shutdown_event = asyncio.Event()
            gateway.set_kill_switch_event(kill_switch_event)

            daily_breaker = DailyCircuitBreaker(
                config=config,
                first_market=first_to_open(market.name for market in _markets_in_use(config, releases, ledger)),
                gateway=gateway,
                state_persistence=state_persistence,
                notifier=context.notifier,
            )
            daily_breaker.restore()
            prices = PriceBook(gateway=gateway, currency_of=ledger.currency_of)
            prices_task = asyncio.create_task(prices.run(), name="prices")
            account_currency = await prices.wait_for_account_currency(_ACCOUNT_CURRENCY_TIMEOUT_SECONDS)
            if account_currency != base_currency:
                logger.critical(
                    "Refusing to start: risk.base_currency is %s, and %s",
                    base_currency,
                    f"the base currency of the IBKR account is {account_currency}"
                    if account_currency is not None
                    else "IBKR did not say what the base currency of the account is",
                    extra=_DOMAIN,
                )
                sys.exit(1)

            # ── Feature 5.2: Capital Allocator ──────────────────────
            capital_allocator = CapitalAllocator(
                config=config,
                ledger=ledger,
                kill_switch_event=kill_switch_event,
            )

            state_persistence.terms_of = lambda name: TradingTerms(
                capital=capital_allocator.get_capital_summary(name).allocated,
                account_equity=capital_allocator.account_equity,
                entry_block=releases.why_no_entry(name, state_persistence),
                base_currency=base_currency,
            )

            # ── Feature 4.4: Risk Gate (wired into ExecutionManager) ─
            trading_hours = TradingHours(config.execution.market_of)
            price_rules = PriceRules(config.execution.listing)
            registry = Path(config.storage.strategy_registry_db)
            bar_checker = BarChecker(config.data, lambda: read_accepted_jumps(registry))
            risk_gate = RiskGate(
                config=config,
                rth_checker=trading_hours,
                kill_switch_event=kill_switch_event,
                rate_limiter=rate_limiter,
                capital_checker=capital_allocator,
                price_provider=prices,
                equity_provider=lambda: capital_allocator.account_equity,
                halt_checker=lambda: daily_breaker.is_halted,
                entry_block=lambda name: releases.why_no_entry(name, state_persistence),
                rates=rates,
                knows_price_steps=price_rules.knows,
            )

            # ── Feature 9.2: Shared symbol adjustment locks ────────────
            # Created once here, injected into both ExecutionManager and
            # PositionMonitor via constructor injection (contracts.md §1).
            symbol_adjustment_locks: dict[str, asyncio.Event] = {}

            sizes = PositionSizes(DriftRecords(state_persistence.get_connection()))
            execution_manager = ExecutionManager(
                sizes=sizes,
                context=context,
                gateway=gateway,
                kill_switch_event=kill_switch_event,
                risk_gate=risk_gate,
                ledger=ledger,
                state_persistence=state_persistence,
                shutdown_event=shutdown_event,
                symbol_adjustment_locks=symbol_adjustment_locks,
                price_provider=prices,
                trading_hours=trading_hours,
                price_rules=price_rules,
                release_ids=releases.ids,
            )
            execution_manager.initialize_audit_db()
            order_events = BrokerEventProcessor(gateway=gateway, execution_manager=execution_manager)
            order_events_task = asyncio.create_task(order_events.run(), name="order_events")

            outside_changes = OutsideChanges(
                ledger=ledger,
                state=state_persistence,
                execution_manager=execution_manager,
                notifier=context.notifier,
                last_price=prices.get_last_price,
                symbols={name: item.release.form.symbols for name, item in releases.trading.items()},
            )
            reconciler = BootReconciler(
                context=context,
                gateway=gateway,
                ledger=ledger,
                state_persistence=state_persistence,
                execution_manager=execution_manager,
                kill_switch_event=kill_switch_event,
                apply_broker_events=order_events.drain,
                outside_changes=outside_changes,
                notifier=context.notifier,
            )
            recon_result = await reconciler.run()
            if recon_result == ReconciliationResult.FAILED:
                logger.critical(
                    "Boot reconciliation FAILED — process cannot continue",
                    extra=_DOMAIN,
                )
                sys.exit(1)
            logger.info(
                "Boot reconciliation completed: %s",
                recon_result.value,
                extra=_DOMAIN,
            )
            finder = InstrumentFinder(config.execution, requests, trading_hours, price_rules)
            await finder.look_up(symbol for symbol in sorted(ledger.open_symbols()) if not price_rules.knows(symbol))
            await execution_manager.restore_protection()
            await execution_manager.withdraw_entries_of_paused()

            # Orders outside trading hours are refused, so the hours must be known from the start.
            markets = _markets_in_use(config, releases, ledger)
            schedules: dict[str, MorningSchedule] = {
                market.name: MorningSchedule(requests, trading_hours, config.execution, rates, market)
                for market in markets
            }
            # Of the symbols that strategies only read. A market without trades needs no morning run.
            calendars = schedules | {
                market.name: MorningSchedule(requests, trading_hours, config.execution, market=market)
                for market in releases.markets_read
                if market.name not in schedules
            }
            for schedule in schedules.values():
                try:
                    await schedule.refresh()
                except (IBKRError, TimeoutError):
                    logger.critical(
                        "IBKR did not send the trading hours of %s. No position there can be opened or closed until it does.",
                        schedule.market.city,
                        exc_info=True,
                        extra=_DOMAIN,
                    )

            # ── Feature 5.4: Kill Switch & Circuit Breakers ──────────
            # Load persisted HWM from previous session (if available)
            starting_equity = to_execution_decimal(config.risk.initial_equity)
            state_persistence.align_hwm_with_capital(starting_equity)
            persisted_hwm = state_persistence.load_hwm()
            initial_hwm = persisted_hwm if persisted_hwm is not None and persisted_hwm > 0 else None

            # Create equity provider (reads initial equity from config)
            equity_provider = TickBasedEquityProvider(
                ledger=ledger,
                initial_equity=starting_equity,
                currency=base_currency,
                prices=prices,
                total_commission=lambda: sum(state_persistence.get_commissions(base_currency).values(), Decimal(0)),
            )

            # Create lockfile trigger for this trading mode
            lockfile_trigger = LockfileTrigger(
                lockfile_path=Path(KILL_SWITCH_DIR) / f"KILLSWITCH_{config.ibkr.trading_mode.upper()}",
            )

            # Create and start KillSwitchMonitor
            kill_switch_monitor = KillSwitchMonitor(
                config=config,
                kill_switch_event=kill_switch_event,
                equity_provider=equity_provider,
                triggers=[lockfile_trigger],
                execution_manager=execution_manager,
                gateway=gateway,
                state_persistence=state_persistence,
                daily_circuit_breaker=daily_breaker,
                notifier=context.notifier,
                initial_hwm=initial_hwm,
                # In dry run IBKR holds none of the positions, so it sends no prices for them.
                before_first_evaluation=(
                    None if config.ibkr.trading_mode == "dry_run" else equity_provider.wait_for_prices
                ),
                on_equity=capital_allocator.update_account_equity,
            )
            monitor_task = asyncio.create_task(kill_switch_monitor.run())
            logger.info("Kill switch monitor started", extra=_DOMAIN)

            # ── Feature 9.2: Position management — command handler + monitor + API ──
            import uvicorn

            from src.core.live_api import create_token, remove_token
            from src.dashboard.live_api import create_live_api
            from src.execution.operator_control import OperatorControl
            from src.execution.positions.position_commands import PositionCommandHandler
            from src.execution.positions.position_monitor import PositionMonitor

            trading_mode = config.ibkr.trading_mode

            command_handler = PositionCommandHandler(
                execution_manager=execution_manager,
                ledger=ledger,
                state_persistence=state_persistence,
                audit_db_path=context.audit_db_path,
            )

            position_monitor: PositionMonitor | None = None
            if trading_mode == "dry_run":
                logger.info("Position monitor disabled: dry_run mode", extra=_DOMAIN)
            else:

                async def learn_symbol(symbol: str) -> None:
                    if not price_rules.knows(symbol):
                        await finder.look_up([symbol])

                position_monitor = PositionMonitor(
                    context=context,
                    gateway=gateway,
                    ledger=ledger,
                    state_persistence=state_persistence,
                    execution_manager=execution_manager,
                    outside_changes=outside_changes,
                    kill_switch_event=kill_switch_event,
                    shutdown_event=shutdown_event,
                    symbol_adjustment_locks=symbol_adjustment_locks,
                    apply_broker_events=order_events.drain,
                    learn_symbol=learn_symbol,
                )

            drift_check = DriftCheck(
                config=config,
                releases=releases,
                schedules=schedules,
                state=state_persistence,
                execution_manager=execution_manager,
                allocator=capital_allocator,
                equity_provider=equity_provider,
                requests=requests,
                notifier=context.notifier,
            )
            await drift_check.prepare()

            # ── Feature 8.2: Universe Rebalance Scheduler + EOD Refresh ──
            turns = MorningTurns(releases.trading, config)
            universe_schedulers = [
                UniverseRebalanceScheduler(
                    context=context,
                    execution_manager=execution_manager,
                    state_persistence=state_persistence,
                    capital_allocator=capital_allocator,
                    parquet_store=parquet_store,
                    schedule=schedule,
                    market=schedule.market,
                    requests=requests,
                    finder=finder,
                    prices=prices,
                    rates=rates,
                    equity_provider=equity_provider,
                    kill_switch_event=kill_switch_event,
                    checker=bar_checker,
                    releases=releases.trading,
                    notifier=context.notifier,
                    turns=turns,
                    drift=drift_check,
                )
                for schedule in schedules.values()
            ]
            eod_refresh_task = EODRefreshTask(
                context=context,
                gateway=gateway,
                parquet_store=parquet_store,
                kill_switch_event=kill_switch_event,
                releases=releases.trading,
            )

            # ── Feature 5.1: Strategy Dispatcher ─────────────────────
            daily_runner = DailyRunner(
                schedules=schedules,
                calendars=calendars,
                requests=requests,
                finder=finder,
                prices=prices,
                state_persistence=state_persistence,
                execution_manager=execution_manager,
                checker=bar_checker,
                notifier=context.notifier,
                turns=turns,
                sizes=sizes,
                drift=drift_check,
                keeper=BarKeeper(parquet_store, requests),
            )
            dispatcher = StrategyDispatcher(
                daily_runner=daily_runner,
                context=context,
                feed_manager=feed_manager,
                execution_manager=execution_manager,
                state_persistence=state_persistence,
                gateway=gateway,
                kill_switch_event=kill_switch_event,
                releases=releases.trading,
                capital_allocator=capital_allocator,
                equity_provider=equity_provider,
                rates=rates,
                notifier=context.notifier,
            )
            await releases.alert(context.notifier)

            # ── Feature 5.5: ShutdownManager creation ────────────────
            process_start_time = time.monotonic()
            shutdown_manager = ShutdownManager(
                config=config,
                shutdown_event=shutdown_event,
                kill_switch_event=kill_switch_event,
                gateway=gateway,
                state_persistence=state_persistence,
                ledger=ledger,
                execution_manager=execution_manager,
                kill_switch_monitor=kill_switch_monitor,
                capital_allocator=capital_allocator,
                equity_provider=equity_provider,
                dispatcher_task=None,  # Updated below when TaskGroup starts
                dispatcher=dispatcher,
                notifier=context.notifier,
                process_start_time=process_start_time,
                config_path=config_path,
            )

            # ── API for the dashboard and the commands (dashboard plan R41) ──
            control = OperatorControl(
                config=config,
                releases=releases,
                runners=[dispatcher, *universe_schedulers],
                state=state_persistence,
                execution_manager=execution_manager,
                shutdown_manager=shutdown_manager,
                daily_breaker=daily_breaker,
                connection=connection,
                schedules=schedules.values(),
                outside_changes=outside_changes,
                prices=prices,
            )
            api_server = uvicorn.Server(
                uvicorn.Config(
                    create_live_api(command_handler, control, create_token(db_path)),
                    host="127.0.0.1",
                    port=config.monitoring.api_port,
                    log_level="warning",
                    timeout_graceful_shutdown=_API_CLOSE_TIMEOUT_SECONDS,
                )
            )

            # Register signal handlers (replaces the old sys.exit(0) handler)
            shutdown_manager.register_signal_handlers(asyncio.get_running_loop())

            # Start heartbeat timer (Feature 4.5)
            await state_persistence.start_heartbeat()

            # Its own task, so that a fault in it cannot stop the loss checks or trading.
            equity_recorder = EquityRecorder(
                history=state_persistence.history,
                equity_provider=equity_provider,
                ledger=ledger,
                allocator=capital_allocator,
                initial_equity=_in_views(
                    starting_equity, base_currency, state_persistence.first_rate(rates.rate("GBP", "USD"))
                ),
                commissions=state_persistence.get_commissions,
                prices=prices,
                rates=rates,
                exposure_currency=lambda symbol: config.execution.listing(symbol).exposure_currency,
            )
            equity_history_task = asyncio.create_task(
                equity_recorder.run(kill_switch_monitor.equity_known), name="equity_history"
            )
            equity_history_task.add_done_callback(report_failure)

            # Strategies need to know the account's equity before they activate.
            waits = {
                asyncio.create_task(event.wait())
                for event in (kill_switch_monitor.equity_known, kill_switch_event, shutdown_event)
            }
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            for wait in waits:
                wait.cancel()

            logger.info("Live system running. Press Ctrl+C to shut down.", extra=_DOMAIN)

            # ── TaskGroup: host all background tasks (tech_constraints.md §2) ──
            broker_lost = task_failed = False
            try:
                async with asyncio.TaskGroup() as tg:
                    fm_task = tg.create_task(feed_manager.run())  # noqa: F841 — managed by TaskGroup
                    sd_task = tg.create_task(dispatcher.run(shutdown_event))
                    shutdown_manager.set_dispatcher_task(sd_task)
                    for universe_scheduler in universe_schedulers:
                        tg.create_task(universe_scheduler.run(shutdown_event))
                    eod_task = tg.create_task(eod_refresh_task.run(shutdown_event))  # noqa: F841
                    tg.create_task(rates.run(shutdown_event, kill_switch_event))
                    tg.create_task(drift_check.run(shutdown_event, kill_switch_event))
                    tg.create_task(hold_run_windows(config, releases.markets, shutdown_event, kill_switch_event))

                    if context.notifier is not None:
                        summaries = Summaries(
                            schedules=schedules,
                            releases=releases.trading,
                            market_of=config.execution.market_of,
                            audit_db=Path(config.storage.audit_db).resolve(),
                            state_db=db_path,
                            base_currency=base_currency,
                            high_water_mark=lambda: kill_switch_monitor.high_water_mark,
                            notifier=context.notifier,
                        )
                        tg.create_task(summaries.run(shutdown_event, kill_switch_event))

                    # Feature 9.2: API server + position monitor
                    api_task = tg.create_task(api_server.serve())  # noqa: F841
                    if position_monitor is not None and config.monitoring.position_monitor_enabled:
                        tg.create_task(position_monitor.run())
                    elif position_monitor is not None:
                        logger.info("Positions are compared only at starts and reconnections (config)", extra=_DOMAIN)

                    async def _lifecycle_coordinator() -> None:
                        """Cancel infrastructure tasks when shutdown or kill switch fires."""
                        shutdown_w = asyncio.create_task(shutdown_event.wait())
                        kill_w = asyncio.create_task(kill_switch_event.wait())
                        _done, pending = await asyncio.wait(
                            {shutdown_w, kill_w},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for t in pending:
                            t.cancel()
                        # Allow StrategyDispatcher time to exit cleanly
                        if not sd_task.done():
                            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                                await asyncio.wait_for(asyncio.shield(sd_task), timeout=5.0)
                        await feed_manager.stop()
                        api_server.should_exit = True
                        reconnection_task.cancel()

                    async def _watch_broker_connection() -> None:
                        """Shut down when broker events can no longer arrive."""
                        nonlocal broker_lost
                        fatal_w = asyncio.create_task(connection_events.get())
                        shutdown_w = asyncio.create_task(shutdown_event.wait())
                        kill_w = asyncio.create_task(kill_switch_event.wait())
                        own_waits = {fatal_w, shutdown_w, kill_w}
                        done, _pending = await asyncio.wait(
                            {broker_events_task, *own_waits},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for t in own_waits - done:
                            t.cancel()
                        if done & {shutdown_w, kill_w}:
                            return
                        broker_lost = True
                        reason = _why_broker_lost(fatal_w.result() if fatal_w in done else None)
                        logger.critical(
                            "Broker events lost: %s. Shutting down; stops and targets stay at the broker.",
                            reason,
                            extra=_DOMAIN,
                        )
                        if missed := control.next_run_in_words(datetime.now(UTC)):
                            reason += f". Unless Atlas is started again before, it misses the run {missed}"
                        await shutdown_manager.initiate("full", trigger="connection", reason=reason)

                    reconnection_task = tg.create_task(
                        watch_reconnections(
                            gateway=gateway,
                            reconciler=reconciler,
                            position_monitor=position_monitor,
                            execution_manager=execution_manager,
                            daily_breaker=daily_breaker,
                        )
                    )
                    tg.create_task(_lifecycle_coordinator())
                    tg.create_task(_watch_broker_connection())
            except* asyncio.CancelledError:
                logger.info("TaskGroup tasks cancelled -- shutting down", extra=_DOMAIN)
            except* Exception as eg:
                task_failed = True
                for exc in eg.exceptions:
                    logger.critical(
                        "Unhandled TaskGroup exception: %s",
                        exc,
                        exc_info=exc,
                        extra=_DOMAIN
                        | alert("trading_ended", text=f"A part of Atlas failed: {exc or type(exc).__name__}"),
                    )

            remove_token(db_path)

            # The kill switch liquidates and then exits the process itself.
            # Stay connected until it has, or its orders would never be sent.
            if kill_switch_event.is_set():
                await asyncio.wait({monitor_task}, timeout=_KILL_SWITCH_EXIT_TIMEOUT_SECONDS)

            # ── Feature 5.5: Orderly teardown via ShutdownManager ────
            exit_code = await shutdown_manager.run_teardown()
            if broker_lost or task_failed or kill_switch_event.is_set():
                exit_code = 1

            broker_events_task.cancel()
            connection_task.cancel()
            await order_events.drain()
            order_events_task.cancel()
            prices_task.cancel()
            equity_history_task.cancel()
            await asyncio.wait(
                {broker_events_task, connection_task, order_events_task, prices_task, equity_history_task}
            )
            if kill_switch_monitor.equity_known.is_set():
                last_record = asyncio.create_task(equity_recorder.record())
                last_record.add_done_callback(report_failure)
                await asyncio.wait({last_record})

    rate_limiter.close()
    janus_queue.close()
    await janus_queue.wait_closed()
    if exit_code != 0:
        logger.info("Live system ended after a failure (exit code %d)", exit_code, extra=_DOMAIN)
        sys.exit(exit_code)
    logger.info("Live system stopped", extra=_DOMAIN)


def _markets_in_use(config: SystemConfig, releases: LoadedReleases, ledger: VirtualLedger) -> list[Market]:
    """Where Atlas trades or still holds something. The US if there is nothing."""
    held = {
        config.execution.market_of(symbol).name
        for positions in ledger.get_all_positions().values()
        for symbol, position in positions.items()
        if position.quantity
    }
    used = held | {market.name for market in releases.markets}
    return [market for name, market in MARKETS.items() if name in used] or [US]


def _why_broker_lost(event: dict[str, Any] | None) -> str:
    """Why orders and fills can no longer arrive, for the operator."""
    if event is None:
        return "the part of Atlas that receives broker events failed. The log has the details"
    if event.get("wrong_account"):
        return "TWS came back with another account than this process may trade"
    seconds = event["budget_seconds"]
    waited = f"{seconds / 60:.0f} minutes" if seconds >= 120 else f"{seconds:.0f} seconds"  # noqa: PLR2004
    return f"TWS was not back after {waited}"


def _in_views(amount: Decimal, currency: str, pound_in_dollars: Decimal) -> dict[str, Decimal]:
    """An amount in pounds and in dollars."""
    pounds = amount if currency == "GBP" else amount / pound_in_dollars
    return {"GBP": pounds, "USD": amount if currency == "USD" else amount * pound_in_dollars}


def main() -> None:  # noqa: PLR0912 — one branch per command
    """Entry point: parse args, validate config, dispatch gateway lifecycle."""
    parser = _build_parser()
    args = parser.parse_args()

    # 1-2. Resolve and load config (Req 13.1)
    try:
        # Subcommands use config_override; main parser uses config
        config_arg = getattr(args, "config_override", None) or args.config
        config_path = resolve_config_path(config_arg)
        config = load_and_validate_config(config_path)
        if args.command is None and args.wait_for_previous > 0:
            _wait_for_previous(config.ibkr.trading_mode, args.wait_for_previous)
            config = load_and_validate_config(config_path)  # the files may have changed meanwhile
    except SystemExit:
        raise
    except Exception as exc:
        print(f"Fatal: config loading failed: {exc}", file=sys.stderr)
        sys.exit(1)

    # 3. Configure logging immediately after config validation (Req 13.2)
    log_dir = Path(config.storage.log_dir).resolve()
    mode = config.ibkr.trading_mode
    try:
        configure_logging(
            log_dir=log_dir,
            level=config.logging.level,
            max_mb=config.logging.rotate_max_mb,
            retention_days=config.logging.retention_days,
            # A command such as "flatten" runs beside the trading process, so it has a log of its own.
            name=f"live_{mode}" if args.command is None else f"live_{mode}_command",
            shared_name=args.command is not None,
        )
    except ConfigurationError as exc:
        print(f"Fatal: {exc}", file=sys.stderr)
        sys.exit(1)

    # 4. Dispatch: CLI command or gateway lifecycle
    if args.command in ("flatten", "reduce"):
        # CLI commands check the kill switch internally before sending the HTTP request
        sys.exit(asyncio.run(_run_cli_command(config, args.command, args)))

    if args.command == "price":
        sys.exit(_trade_prices(config, args.trade, args.price))

    if args.command == "resume":
        sys.exit(_resume_strategy(config, args.strategy, cause_solved=args.cause_solved))

    label = mode.replace("_", " ").upper()
    if args.command == "telegram":
        sys.exit(set_up_telegram(config.notifications, label))

    notifier = create_notifier(config.notifications, label)
    alerts = None if notifier is None else AlertLogHandler(notifier)
    if alerts is not None:
        logging.getLogger().addHandler(alerts)
    try:
        _trade(config, config_path, notifier)
    except BaseException as exc:
        orderly = isinstance(exc, KeyboardInterrupt) or (isinstance(exc, SystemExit) and not exc.code)
        if notifier is not None and alerts is not None and not orderly:
            _tell_failed_start(notifier, alerts, exc)
        raise
    finally:
        logger.info("The trading process ends", extra=_DOMAIN)
        if notifier is not None:
            notifier.close()


def _tell_failed_start(notifier: TelegramNotifier, alerts: AlertLogHandler, exc: BaseException) -> None:
    """Report a failed start. A failure after the start has been reported where it happened."""
    if notifier.was_told("kill_switch", "start_failed", "trading_ended", "shutdown"):
        return
    notifier.notify("CRITICAL", "start_failed", alerts.last_reasons or f"{type(exc).__name__}. See the log.")


def _trade(config: SystemConfig, config_path: Path, notifier: NotifierProtocol | None) -> None:
    """Claim the files of the account and trade until the end."""
    # Check kill switch lockfile for gateway mode (Req 13.3)
    _check_kill_switch(config)

    from src.core.live_api import remove_token
    from src.execution.account_files import AccountFiles

    account_files = AccountFiles(config)
    try:
        account_files.claim()
        remove_token(Path(config.storage.live_state_db).resolve())  # left by a crash
    except ConfigurationError as exc:
        logger.critical("Refusing to start: %s", exc, extra=_DOMAIN)
        print(f"Fatal: {exc}", file=sys.stderr)
        sys.exit(1)

    # Run the async gateway lifecycle (Req 13.4)
    # Signal handlers are now registered inside _run_gateway() via ShutdownManager
    logger.info(
        "Starting live system (mode=%s, host=%s, port=%d)",
        config.ibkr.trading_mode,
        config.ibkr.host,
        config.ibkr.port,
        extra=_DOMAIN,
    )
    try:
        _run_until_stopped(config, config_path, notifier)
    finally:
        account_files.release()


def _run_until_stopped(config: SystemConfig, config_path: Path, notifier: NotifierProtocol | None) -> None:
    """Run the gateway lifecycle, and say in the log why it failed if it does."""
    try:
        asyncio.run(_run_gateway(config, config_path, notifier))
    except IBKRConnectionError as exc:
        logger.critical(
            "Trading did not start: TWS does not answer at %s:%d. Start TWS, log in to the %s account, and try again. "
            "TWS must allow connections of other programs, and nothing else may use client ID %d. (%s)",
            config.ibkr.host,
            config.ibkr.port,
            config.ibkr.trading_mode,
            config.ibkr.active_client_id,
            exc,
            extra=_DOMAIN,
        )
        sys.exit(1)
    except Exception as exc:
        logger.critical("Trading ended because of an error: %s: %s", type(exc).__name__, exc, extra=_DOMAIN)
        raise


if __name__ == "__main__":
    main()
