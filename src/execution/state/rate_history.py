"""Exchange rates for trades that were recorded without any.

That is every trade from before live_state version 4, and one whose rate was
not known at the time. Their rates and results in the view currencies are
worked out from IBKR's daily rates before the positions are loaded.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from itertools import groupby
from typing import TYPE_CHECKING, Protocol

from src.core.contracts import ForexContract
from src.core.currency import VIEW_CURRENCIES, ExchangeRates, FillInViews, MissingRateError
from src.core.errors import IBKRError
from src.core.precision import to_execution_decimal
from src.execution.orders.rates import POUND_IN_DOLLARS


if TYPE_CHECKING:
    from collections.abc import Mapping
    from decimal import Decimal

    from src.execution.state.state import StatePersistence

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_BEFORE = timedelta(days=10)
"""So that a trade on a holiday finds the rate of the day before it."""


class DailyRates(Protocol):
    """Asks for the rates of past days. ``BrokerRequests`` implements it."""

    async def daily_rates(self, contract: object, since: date) -> dict[date, Decimal]: ...


async def complete_trades(state: StatePersistence, source: DailyRates) -> None:
    """Fill in what is missing. Without rates from IBKR nothing changes, and the next start tries again."""
    conn = state.get_connection()
    row = conn.execute("SELECT MIN(trade_time), COUNT(*) FROM strategy_trades WHERE gbp_rate IS NULL").fetchone()
    if row[0] is None:
        return
    base, quote = POUND_IN_DOLLARS
    contract = ForexContract(symbol=base, currency=quote).to_ibapi_contract()
    try:
        known = await source.daily_rates(contract, datetime.fromisoformat(row[0]).date() - _BEFORE)
        rates = ExchangeRates({POUND_IN_DOLLARS: known})
        changes = _worked_out(state, rates)
    except (IBKRError, TimeoutError, MissingRateError) as exc:
        logger.critical(
            "%d trades have no exchange rate, and IBKR did not send any: %s. Their profit and commission are missing "
            "in the equity until the next start.",
            row[1],
            exc or "no answer",
            extra=_DOMAIN,
        )
        return
    with conn:
        conn.executemany(
            "UPDATE strategy_trades SET commission_currency = ?, gbp_rate = ?, usd_rate = ?, price_pnl_gbp = ?, "
            "currency_pnl_gbp = ?, price_pnl_usd = ?, currency_pnl_usd = ?, commission_gbp = ?, commission_usd = ? "
            "WHERE id = ?",
            [(filled.commission_currency, *filled.values(), trade_id) for trade_id, filled in changes.items()],
        )
    logger.info("Filled in the exchange rates of %d trades", len(changes), extra=_DOMAIN)


class _RatesOfTheDay:
    """Gives a ledger the rates of the day that is set."""

    def __init__(self, rates: ExchangeRates) -> None:
        self._rates = rates
        self.currency = "USD"
        self.day = date.min

    def currency_of(self, _symbol: str) -> str:
        return self.currency

    def in_views(self, currency: str) -> Mapping[str, Decimal]:
        return {view: self._rates.rate(currency, view, self.day).value for view in VIEW_CURRENCIES}


def _worked_out(state: StatePersistence, rates: ExchangeRates) -> dict[int, FillInViews]:
    """Go through every position that has such a trade, from its first trade on."""
    from src.execution.orders.execution import VirtualLedger

    rows = state.get_connection().execute(
        "SELECT strategy_name, symbol, id, trade_time, side, quantity, fill_price, perm_id, currency, "
        "commission, commission_currency, gbp_rate FROM strategy_trades ORDER BY strategy_name, symbol, id"
    )
    changes: dict[int, FillInViews] = {}
    for (strategy, symbol), trades in groupby(rows, key=lambda row: (row[0], row[1])):
        of_day = _RatesOfTheDay(rates)
        ledger = VirtualLedger(of_day)
        for _s, _y, trade_id, when, side, quantity, price, perm_id, currency, commission, paid_in, known in trades:
            of_day.currency, of_day.day = currency, datetime.fromisoformat(when).date()
            before = ledger.realized(strategy, symbol)
            size = to_execution_decimal(quantity)
            ledger.on_fill(
                strategy_name=strategy,
                symbol=symbol,
                fill_qty=size if side == "BUY" else -size,
                fill_price=to_execution_decimal(price),
                perm_id=perm_id,
                timestamp=datetime.fromisoformat(when),
            )
            if known is not None:
                continue
            after = ledger.realized(strategy, symbol)
            amount = to_execution_decimal(commission)
            changes[trade_id] = FillInViews(
                rates=of_day.in_views(currency),
                profit={view: after[view] - taken for view, taken in before.items()},
                commission_currency=paid_in,
                commission={view: amount * rate for view, rate in of_day.in_views(paid_in).items()},
            )
    return changes
