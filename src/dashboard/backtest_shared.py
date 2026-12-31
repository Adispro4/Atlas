"""What the form of a backtest and the pages of its results both use."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException

from src.core import backtest_results as data
from src.core.backtest_compare import FIGURE_NAMES
from src.core.markets import LONDON, US
from src.dashboard.formatting import MINUS, NONE, money, percent


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from fastapi import Request

    from src.dashboard.jobs import JobQueue
    from src.dashboard.rendering import Dashboard


__all__: list[str] = [
    "STATUS_WORDS",
    "backtest_store",
    "cost_lines",
    "count_words",
    "currency_of",
    "day_words",
    "decimal_words",
    "figure_lines",
    "known_run",
    "money_words",
    "period_words",
    "prices_root",
    "reason_words",
    "services",
    "share_words",
    "version_words",
]


STATUS_WORDS = {
    "running": "Running",
    "finished": "Finished",
    "failed": "Failed",
    "stopped": "Stopped",
    "unknown, started outside the dashboard": "Unknown, started outside the dashboard",
}
_REASON_WORDS = {
    "stop_loss": "Stop-loss",
    "take_profit": "Target",
    "target_weight": "Rebalance",
    "reversal": "Turned around",
    "signal": "Signal",
}
_FIGURE_NOTES = {
    "sharpe": "return for each unit of risk",
    "sortino": "the same, counting falls only",
    "max_drawdown": "largest fall from a high",
    "win_rate": "share of trades with a gain",
    "profit_factor": "gains divided by losses",
    "average_trade": "after commission",
    "average_invested": "share of the equity",
}


def day_words(value: date | str | None) -> str:
    if value is None:
        return NONE
    day = date.fromisoformat(value[:10]) if isinstance(value, str) else value
    return f"{day.day} {day:%b %Y}"


def services(request: Request) -> tuple[Dashboard, JobQueue]:
    return request.app.state.dashboard, request.app.state.jobs


def backtest_store(dashboard: Dashboard) -> data.BacktestStore:
    return data.BacktestStore(Path(dashboard.settings.research.storage.strategy_registry_db).resolve())


def prices_root(dashboard: Dashboard) -> Path:
    """The folder whose bars the backtest reads."""
    return Path(dashboard.settings.research.storage.historical_data_path).resolve()


def known_run(dashboard: Dashboard, run_id: str) -> data.Run:
    run = backtest_store(dashboard).run(run_id)
    if run is None:
        raise HTTPException(status_code=404)
    return run


def currency_of(dashboard: Dashboard) -> str:
    """The currency of the switch."""
    return dashboard.database.get_setting("currency") or "GBP"


def decimal_words(value: object, places: int = 2) -> str:
    found = data.number(value)
    if found is None:
        return NONE
    text = f"{abs(found):,.{places}f}"
    return f"{MINUS}{text}" if found < 0 and float(text.replace(",", "")) else text


def count_words(value: object) -> str:
    found = data.number(value)
    return NONE if found is None else f"{found:,.4f}".rstrip("0").rstrip(".")


def share_words(value: object) -> str:
    return percent(data.number(value))


def money_words(value: object, currency: str) -> str:
    return money(data.number(value), currency)


def reason_words(value: object) -> str:
    """Why a position was closed, with a capital letter."""
    text = str(value or "")
    return _REASON_WORDS.get(text, text[:1].upper() + text[1:]) if text else NONE


def period_words(run: data.Run) -> str:
    if run.first_day and run.last_day:
        return f"{day_words(run.first_day)} to {day_words(run.last_day)}"
    start, end = run.request.get("start"), run.request.get("end")
    if not start:
        return NONE
    return f"{day_words(str(start))} to {day_words(str(end)) if end else 'the newest day'}"


def figure_lines(figures: Mapping[str, Any], currency: str) -> list[tuple[str, str, str | None]]:
    """The figures of ``summary_figures()`` in words: label, value and note."""
    longest = figures["longest_drawdown"]
    if longest is None:
        length, span = NONE, None
    else:
        length = f"{longest['days']:,} trading day{'' if longest['days'] == 1 else 's'}"
        span = f"{day_words(longest['first'])} to {day_words(longest['last'])}" if longest["days"] else None
    words: dict[str, str] = {
        "end_equity": money_words(figures["end_equity"], currency),
        "total_return": share_words(figures["total_return"]),
        "cagr": share_words(figures["cagr"]),
        "sharpe": decimal_words(figures["sharpe"]),
        "sortino": decimal_words(figures["sortino"]),
        "max_drawdown": share_words(figures["max_drawdown"]),
        "longest_drawdown": length,
        "trades": f"{figures['trades']:,}",
        "win_rate": share_words(figures["win_rate"]),
        "profit_factor": decimal_words(figures["profit_factor"]),
        "average_trade": money(figures["average_trade"], currency),
        "average_invested": share_words(figures["average_invested"]),
    }
    notes: dict[str, str | None] = {
        **_FIGURE_NOTES,
        "end_equity": f"started with {money_words(figures['start_equity'], currency)}",
        "longest_drawdown": span,
    }
    return [(name, words[key], notes.get(key)) for key, name in FIGURE_NAMES.items()]


def version_words(version: str | None) -> str:
    if version is None:
        return "Unknown"
    commit, plus, _ = version.partition("+")
    return f"{commit[:12]}{', with changes that were not committed' if plus else ''}"


def _commission_words(costs: Mapping[str, Any], currency: str = "") -> str:
    """One commission setting in words. *currency* is that of the minimum, if it is known."""
    rate = data.number(costs.get("rate")) or 0.0
    if costs.get("model") == "basis_points":
        words = f"{rate / 100:g}% of the value of an order"
    else:
        words = f"{rate:g} per share"
    words += f", at least {data.number(costs.get('minimum')) or 0:g}{f' {currency}' if currency else ''}"
    if maximum := data.number(costs.get("maximum_pct")):
        return f"{words}, at most {maximum:g}% of the value"
    return f"{words}, with no maximum"


def cost_lines(
    listings: Iterable[tuple[str, str]],
    us_costs: Mapping[str, Any],
    london_costs: Mapping[str, Mapping[str, Any]],
    slippage_bps: object,
    collar_pct: object,
) -> list[tuple[str, str]]:
    """The costs of the symbols whose market and listing currency are in *listings*.

    The rule of the backtest: London has costs by the currency of the listing,
    every other symbol has the US costs of equities.
    """
    found = set(listings)
    london = sorted({currency for market, currency in found if market == LONDON.name})
    lines: list[tuple[str, str]] = []
    if any(market != LONDON.name for market, _ in found):
        where = f" in {US.city}" if london else ""
        lines.append((f"Commission for each order{where}, in the currency of the price", _commission_words(us_costs)))
    lines += [
        (
            f"Commission for each order in {LONDON.city}, listed in {currency}",
            _commission_words(london_costs.get(currency) or {}, currency),
        )
        for currency in london
    ]
    slippage = data.number(slippage_bps) or 0.0
    collar = data.number(collar_pct) or 0.0
    return [
        *lines,
        ("Slippage", f"{slippage / 100:g}% of the price, against you"),
        ("Entry limit", f"an entry at the open pays at most {collar:g}% worse than the last close"),
    ]
