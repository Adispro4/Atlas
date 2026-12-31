"""Loads the releases that the configuration names. Nothing else can trade.

The configuration gives only names and capital weights. Symbols, schedule,
parameters, brackets and the code itself come from each release, see
``src/core/releases.py``.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from src.core.config import ExecutionConfig
from src.core.errors import ConfigurationError
from src.core.markets import MARKETS
from src.core.releases import ReleaseError, ReleaseStore, same_group, why_no_entries
from src.strategy.base_universe import BaseUniverseStrategy
from src.strategy.parameters import ParameterError, build_strategy
from src.strategy.validation_gate import load_strategy_source, validate_strategy_source


if TYPE_CHECKING:
    from collections.abc import Collection

    from src.core.config import SystemConfig
    from src.core.markets import Market
    from src.core.releases import Release
    from src.core.types import NotifierProtocol
    from src.execution.state.state import StatePersistence
    from src.strategy.base import BaseStrategy


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}


@dataclass(frozen=True)
class TradingRelease:
    """A release that is ready to trade under its name."""

    release: Release
    strategy: BaseStrategy | BaseUniverseStrategy
    no_entries: str | None = None
    """Why it opens no positions. Its stop-loss, target and closing rule still work."""


@dataclass(frozen=True)
class LoadedReleases:
    """The releases that trade, and what the rest of Atlas needs to know about them."""

    config: SystemConfig
    """With the symbols, schedules and brackets of the releases filled in, and the weights that they trade."""
    trading: dict[str, TradingRelease]
    refused: dict[str, str]
    """Names in the configuration that do not trade, and why."""

    @property
    def markets(self) -> list[Market]:
        """Where the releases trade."""
        return self._markets_of({symbol for item in self.trading.values() for symbol in item.release.form.symbols})

    @property
    def markets_read(self) -> list[Market]:
        """Where the symbols are listed that the releases read without trading them."""
        return self._markets_of(
            {symbol for item in self.trading.values() for symbol in item.release.form.extra_symbols}
        )

    @property
    def ids(self) -> dict[str, str]:
        """Release ID by strategy name."""
        return {name: item.release.release_id for name, item in self.trading.items()}

    def why_no_entry(self, name: str, state: StatePersistence) -> str | None:
        """Why the strategy must not open or enlarge a position now. ``None`` if it may."""
        if name not in self.trading:
            return self.refused.get(name, "it is not one of the releases in execution.strategies")
        if (reason := self.trading[name].no_entries) is not None:
            return reason
        try:
            current = state.get_state(name)
        except KeyError:
            return "the strategy has not started"
        return None if current == "active" else f"the strategy is {current}"

    def _markets_of(self, symbols: Collection[str]) -> list[Market]:
        used = {self.config.execution.market_of(symbol).name for symbol in symbols}
        return [market for name, market in MARKETS.items() if name in used]

    async def alert(self, notifier: NotifierProtocol | None) -> None:
        """Tell the operator about strategies that do not trade, or only close."""
        if notifier is None:
            return
        blocked = {name: item.no_entries for name, item in self.trading.items() if item.no_entries is not None}
        for problems, says in ((self.refused, "does not trade"), (blocked, "opens no positions")):
            for name, reason in problems.items():
                with contextlib.suppress(OSError, RuntimeError):
                    await notifier.send_alert("CRITICAL", "release_problem", f"'{name}' {says}: {reason}", name)


def load_releases(config: SystemConfig) -> LoadedReleases:
    """Load every release that ``execution.strategies`` names.

    One that is missing, damaged or not meant for this account is refused,
    and the others trade. Raises ``ConfigurationError`` if the configuration
    itself says what a strategy trades, because then there would be two answers.
    """
    execution = config.execution
    not_empty = [
        f"execution.{name}"
        for name in ("instruments", "universe_strategies", "strategy_dispatch_modes")
        if getattr(execution, name)
    ]
    if not_empty:
        msg = (
            f"remove {' and '.join(not_empty)} from the configuration. What a strategy trades comes from its release. "
            "List all releases in execution.strategies, and their weights in capital.strategy_weights"
        )
        raise ConfigurationError(msg)

    store = ReleaseStore.of(config)
    trading: dict[str, TradingRelease] = {}
    refused: dict[str, str] = {}
    exchanges: dict[str, str] = {}
    """Listing exchange of each symbol, as the releases before name it."""
    single: list[str] = []
    universe: list[str] = []
    values: dict[str, Any] = {"instruments": {}, "universe_bracket_overrides": {}}
    for name in dict.fromkeys(execution.strategies):
        try:
            release = store.get(name)
            form = release.form
            if form.kind == "universe":
                # Also if it is refused below, because its positions have no stop-loss that could be missing.
                universe.append(name)
            _check_listings(release, config, exchanges)
            _check_groups(release, config, trading)
            trading[name] = _load(release, store, config)
        except Exception as exc:  # code of a strategy can raise anything, and must not stop the others
            expected = isinstance(exc, ReleaseError | ParameterError)
            refused[name] = str(exc) if expected else f"{type(exc).__name__}: {exc}"
            logger.critical(
                "Strategy '%s' does not trade: %s", name, refused[name], exc_info=not expected, extra=_DOMAIN
            )
            continue
        if form.kind == "universe":
            if form.brackets is not None:
                values["universe_bracket_overrides"][name] = form.brackets
        else:
            single.append(name)
            symbol = form.symbols[0]
            exchanges[symbol] = release.primary_exchange or exchanges.get(symbol, "")
            values["instruments"][name] = {
                "symbol": symbol,
                "schedule": form.schedule,
                "primary_exchange": release.primary_exchange,
            }
    values |= {"strategies": single, "universe_strategies": universe}
    resolved = ExecutionConfig.model_validate(execution.model_dump() | values)
    # The rest of Atlas knows only the weight that counts, so the smaller one at a live start is recorded like any.
    traded = {
        name: weight
        for name, item in trading.items()
        if (weight := config.traded_weight(name, item.release.release_id)) is not None
    }
    for name, weight in traded.items():
        if weight != config.capital.strategy_weights[name]:
            logger.info(
                "Strategy '%s' starts with %.4g of its weight of %.4g",
                name,
                weight,
                config.capital.strategy_weights[name],
                extra=_DOMAIN,
            )
    capital = config.capital.model_copy(update={"strategy_weights": config.capital.strategy_weights | traded})
    return LoadedReleases(config.model_copy(update={"execution": resolved, "capital": capital}), trading, refused)


def rebuilt(item: TradingRelease) -> TradingRelease:
    """The same release with its strategy made anew, for one that failed and starts again.

    Raises ``ReleaseError`` or ``ParameterError``, or whatever the code of the strategy raises.
    """
    release = item.release
    origin = f"release {release.release_id} of {release.name}"
    strategy = build_strategy(load_strategy_source(release.form.source, origin), release.form.parameters)
    return replace(item, strategy=strategy)


def _check_listings(release: Release, config: SystemConfig, exchanges: dict[str, str]) -> None:
    """Refuse symbols that do not trade together, or that would mean two different contracts."""
    markets = {config.execution.market_of(symbol).city for symbol in release.form.symbols}
    if len(markets) > 1:
        msg = f"it trades symbols from {' and '.join(sorted(markets))}, which open at different times"
        raise ReleaseError(msg)
    if release.form.kind == "universe" or not release.primary_exchange:
        return
    symbol = release.form.symbols[0]
    known = config.execution.listing(symbol).primary_exchange or exchanges.get(symbol)
    if known and known != release.primary_exchange:
        msg = f"it trades {symbol} on {release.primary_exchange}, but execution.listings or a strategy before it says {known}"
        raise ReleaseError(msg)


def _check_groups(release: Release, config: SystemConfig, trading: dict[str, TradingRelease]) -> None:
    """Refuse a second fund that holds the same thing. The risk gate looks at the positions."""
    for name, symbols in {
        "it": release.form.symbols,
        **{name: item.release.form.symbols for name, item in trading.items()},
    }.items():
        if pair := same_group(release.form.symbols, symbols, config.execution):
            msg = f"{pair[0]} holds the same as {pair[1]}, which {name} trades. An account trades only one of them"
            raise ReleaseError(msg)


def _load(release: Release, store: ReleaseStore, config: SystemConfig) -> TradingRelease:
    form, mode = release.form, config.ibkr.trading_mode
    if mode == "live" and release.level != "live":
        msg = f"release {release.release_id} is for paper trading only"
        raise ReleaseError(msg)
    origin = f"release {release.release_id} of {release.name}"
    checked = validate_strategy_source(form.source, origin, form.parameters)
    if not checked.is_valid:
        errors = "; ".join(violation.description for violation in checked.violations if violation.severity == "ERROR")
        msg = f"its code does not pass the checks: {errors}"
        raise ReleaseError(msg)
    strategy: BaseStrategy | BaseUniverseStrategy = build_strategy(
        load_strategy_source(form.source, origin), form.parameters
    )
    told: tuple[str, list[str], list[str], str]
    if isinstance(strategy, BaseUniverseStrategy):
        told = ("universe", list(strategy.universe_symbols), [], str(strategy.rebalance_frequency))
    else:
        told = ("single", list(form.symbols), list(strategy.extra_symbols), form.schedule)
    if told != (form.kind, list(form.symbols), list(form.extra_symbols), form.schedule):
        msg = "its code names other symbols or another schedule than were tested"
        raise ReleaseError(msg)
    if strategy.parameters != form.parameters:
        msg = "its parameters are not those that were tested"
        raise ReleaseError(msg)
    no_entries = why_no_entries(store, release, config)
    logger.info(
        "Strategy '%s': release %s of %s, fingerprint %s, backtest %s",
        release.name,
        release.release_id,
        release.created_at,
        form.fingerprint[:12],
        release.run_id,
        extra=_DOMAIN,
    )
    if no_entries is not None:
        logger.critical(
            "Strategy '%s' opens no positions until the next start after this is solved: %s. Its stop-loss, target and closing rule go on",
            release.name,
            no_entries,
            extra=_DOMAIN,
        )
    return TradingRelease(release, strategy, no_entries)
