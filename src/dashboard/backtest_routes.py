"""The list of backtests and the page of one result (R11, R67, R68).

The dashboard computes no signals and runs no backtest: these pages read the stored
tables only. The form of a new backtest is in ``backtest_form_routes``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from src.core.config import TransactionCostConfig
from src.core.const import SYMBOL_PATTERN
from src.core.releases import open_read_only
from src.dashboard import backtest_data as data
from src.dashboard.backtest_shared import (
    BUILT_FILES,
    backtest_store,
    cost_lines,
    day_words,
    known_run,
    prices_root,
    services,
)
from src.dashboard.formatting import MINUS, NONE, money, percent
from src.dashboard.jobs import STRATEGY_BACKTEST, Job
from src.dashboard.navigation import Page, Section
from src.dashboard.price_data import READ_ERRORS, chart_time, real_bars
from src.dashboard.store import backtest_run_status
from src.data.historical.parquet_store import ParquetStore
from src.strategy.building import check_draft


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    import pandas as pd
    from starlette.responses import HTMLResponse

    from src.dashboard.jobs import JobQueue
    from src.dashboard.rendering import Dashboard


__all__: list[str] = ["PAGES", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

PAGES: tuple[Page, ...] = (Page("Backtests", "/backtests", Section.RESEARCH),)

router = APIRouter()

_RUNS_PER_PAGE = 25
_TRADES_PER_PAGE = 25
_SIGNALS_PER_PAGE = 50
_DAYS_PER_PAGE = 50
_MAX_POINTS = 5000
_REFRESH_SECONDS = 2
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_STATUS_WORDS = {
    "running": "Running",
    "finished": "Finished",
    "failed": "Failed",
    "stopped": "Stopped",
    "unknown, started outside the dashboard": "Unknown, started outside the dashboard",
}
_OUTCOME_WORDS = {
    "missed": "Not run",
    "no_signal": "No signal",
    "no_delta": "No change needed",
    "skipped": "Skipped",
    "waiting": "Waiting for sales to fill",
    "submitted": "Order sent",
    "rejected": "Refused",
}
_REASON_WORDS = {
    "stop_loss": "Stop-loss",
    "take_profit": "Target",
    "target_weight": "Rebalance",
    "reversal": "Turned around",
    "signal": "Signal",
}
_READ_PROBLEMS = (sqlite3.Error, ValueError, KeyError, TypeError, OSError)


# ── Words ────────────────────────────────────────────────────────────────


def _decimal(value: object, places: int = 2) -> str:
    found = data.number(value)
    if found is None:
        return NONE
    text = f"{abs(found):,.{places}f}"
    return f"{MINUS}{text}" if found < 0 and float(text.replace(",", "")) else text


def _count(value: object) -> str:
    found = data.number(value)
    return NONE if found is None else f"{found:,.4f}".rstrip("0").rstrip(".")


def _share(value: object) -> str:
    return percent(data.number(value))


def _signed(value: float | None) -> str:
    """A percentage that says with its sign whether it is a gain or a loss."""
    if value is None:
        return NONE
    text = percent(value)
    return f"+{text}" if value > 0 and text != "0.00%" else text


def _money(value: object, currency: str) -> str:
    return money(data.number(value), currency)


def _reason(value: object) -> str:
    text = str(value or "")
    return _REASON_WORDS.get(text, text[:1].upper() + text[1:]) if text else NONE


def _page_number(text: str) -> int:
    return int(text) if text.isascii() and text.isdigit() and 0 < int(text) < 10**6 else 1


def _pages_of(total: int, per_page: int) -> int:
    return max(math.ceil(total / per_page), 1)


# ── What the routes use ──────────────────────────────────────────────────


def _currency(dashboard: Dashboard) -> str:
    return dashboard.database.get_setting("currency") or "GBP"


def _status(queue: JobQueue, run: data.Run) -> str:
    return backtest_run_status(run.status, queue.status_of_run(run.run_id) if run.status == "running" else None)


def _job_of_run(queue: JobQueue, run_id: str) -> Job | None:
    """The newest job that made the run."""
    found = [job for job in (*queue.active(), *queue.queued()) if job.run_id == run_id]
    if not found:
        ended, _ = queue.ended(status=None, kind=STRATEGY_BACKTEST.name, page=1, per_page=1000)
        found = [job for job in ended if job.run_id == run_id]
    return max(found, key=lambda job: job.id) if found else None


# ── The list ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _ListRow:
    run: data.Run
    status: str
    words: str
    period: str
    figures: tuple[str, str, str, str, str]
    """Return, yearly return, Sharpe, largest drawdown, trades."""


def _period(run: data.Run) -> str:
    if run.first_day and run.last_day:
        return f"{day_words(run.first_day)} to {day_words(run.last_day)}"
    start, end = run.request.get("start"), run.request.get("end")
    if not start:
        return NONE
    return f"{day_words(str(start))} to {day_words(str(end)) if end else 'the newest day'}"


def _list_row(run: data.Run, status: str, currency: str) -> _ListRow:
    view = run.metrics.get(currency) if status == "finished" else None
    figures = (NONE,) * 5
    if isinstance(view, dict):
        figures = (
            _share(view.get("total_return")),
            _share(view.get("cagr")),
            _decimal(view.get("sharpe")),
            _share(view.get("max_drawdown")),
            _count(view.get("num_trades")),
        )
    return _ListRow(run, status, _STATUS_WORDS.get(status, status), _period(run), figures)


@router.get("/backtests")
def backtests(
    request: Request, strategy: str = "", by: str = "", batch: str = "", status: str = "", page: str = "1"
) -> HTMLResponse:
    """The backtests, newest first."""
    dashboard, queue = services(request)
    currency = _currency(dashboard)
    problem = None
    try:
        runs = backtest_store(dashboard).runs()
    except _READ_PROBLEMS as exc:
        logger.warning("Saved backtests cannot be read: %s", exc, extra=_DOMAIN)
        runs, problem = [], f"The saved backtests cannot be read: {exc}"
    found = [(run, _status(queue, run)) for run in runs]
    filters = {"strategy": strategy, "by": by, "batch": batch, "status": status}
    shown = [
        (run, state)
        for run, state in found
        if (not strategy or strategy in run.names)
        and (not by or run.created_by == by)
        and (not batch or run.batch == batch)
        and (not status or state == status)
    ]
    pages = _pages_of(len(shown), _RUNS_PER_PAGE)
    number = min(_page_number(page), pages)
    query = {name: value for name, value in filters.items() if value}

    def link(target: int) -> str:
        return "/backtests?" + urlencode({**query, "page": target})

    return dashboard.page(
        "backtests.html",
        "/backtests",
        200,
        rows=[
            _list_row(run, state, currency)
            for run, state in shown[(number - 1) * _RUNS_PER_PAGE : number * _RUNS_PER_PAGE]
        ],
        problem=problem,
        total=len(shown),
        any_runs=bool(found),
        number=number,
        pages=pages,
        previous=link(number - 1) if number > 1 else None,
        following=link(number + 1) if number < pages else None,
        filters=filters,
        strategies=sorted({name for run, _ in found for name in run.names}),
        creators=sorted({run.created_by for run, _ in found}),
        batches=sorted({run.batch for run, _ in found if run.batch}),
        run_statuses=sorted({(state, _STATUS_WORDS.get(state, state)) for _, state in found}),
        money_in=currency,
    )


# ── One result ───────────────────────────────────────────────────────────


def _price_currencies(root: Path, symbols: Sequence[str]) -> dict[str, str]:
    """The currency of the prices of each symbol, by the rule of the backtest: USD if nothing else is recorded."""
    found = dict.fromkeys(symbols, "USD")
    database = root / "metadata.sqlite"
    if not database.exists():
        return found
    try:
        with closing(open_read_only(database)) as connection:
            rows = connection.execute(
                "SELECT symbol, currency FROM download_state WHERE sec_type = 'STK' AND bar_size = '1 day'"
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Currencies of the prices cannot be read: %s", exc, extra=_DOMAIN)
        return found
    found.update({str(symbol): str(currency) for symbol, currency in rows if symbol in found and currency})
    return found


def _bars(root: Path, symbol: str) -> pd.DataFrame | None:
    """The stored daily bars that the backtest reads, without placeholders."""
    try:
        bars = ParquetStore(root).read(symbol, "STK", "1 day")
        return None if bars is None else real_bars(bars)
    except READ_ERRORS as exc:
        logger.warning("Prices of %s cannot be read: %s", symbol, exc, extra=_DOMAIN)
        return None


def _bar_cache(root: Path) -> Callable[[str], pd.DataFrame | None]:
    """Reads the bars of each symbol once."""
    found: dict[str, pd.DataFrame | None] = {}

    def read(symbol: str) -> pd.DataFrame | None:
        if symbol not in found:
            found[symbol] = _bars(root, symbol)
        return found[symbol]

    return read


def _excursion_of(trade: Mapping[str, Any], read: Callable[[str], pd.DataFrame | None]) -> data.Excursion | None:
    bars = read(str(trade["symbol"]))
    return None if bars is None else data.excursion(trade, bars)


def _average_exposure(rows: Sequence[Mapping[str, Any]]) -> float | None:
    shares = []
    for row in rows:
        exposure, equity = data.number(row["exposure"]), data.number(row["equity"])
        if exposure is not None and equity is not None and equity > 0:
            shares.append(exposure / equity)
    return sum(shares) / len(shares) if shares else None


def _figures(
    view: Mapping[str, Any], equity: Sequence[Mapping[str, Any]], trades: Sequence[Mapping[str, Any]], currency: str
) -> list[tuple[str, str, str | None]]:
    start = data.number(view.get("start_equity"))
    days = [str(row["day"]) for row in equity]
    values = [float(row["equity"]) for row in equity]
    longest = data.longest_drawdown(days, start, values) if start is not None else None
    if longest is None:
        length, span = (NONE, None) if start is None else ("0 trading days", None)
    else:
        length = f"{longest[0]:,} trading day{'' if longest[0] == 1 else 's'}"
        span = f"{day_words(longest[1])} to {day_words(longest[2])}"
    results = [result for trade in trades if (result := data.trade_result(trade, currency)) is not None]
    average = sum(results) / len(results) if results else None
    return [
        ("Final equity", _money(view.get("end_equity"), currency), f"started with {_money(start, currency)}"),
        ("Return", _share(view.get("total_return")), None),
        ("Yearly return", _share(view.get("cagr")), None),
        ("Sharpe", _decimal(view.get("sharpe")), "return for each unit of risk"),
        ("Sortino", _decimal(view.get("sortino")), "the same, counting falls only"),
        ("Largest drawdown", _share(view.get("max_drawdown")), "largest fall from a high"),
        ("Longest drawdown", length, span),
        ("Trades", f"{len(trades):,}", None),
        ("Winners", _share(view.get("win_rate")) if trades else NONE, "share of trades with a gain"),
        ("Profit factor", _decimal(view.get("profit_factor")), "gains divided by losses"),
        ("Average trade", money(average, currency), "after commission"),
        ("Average invested", _share(_average_exposure(equity)), "share of the equity"),
    ]


def _month_cell(value: float | None) -> tuple[str, str]:
    if value is None:
        return NONE, ""
    text = _signed(value)
    if text == "0.00%":
        return text, ""
    strength = 1 if abs(value) < 0.02 else 2 if abs(value) < 0.05 else 3  # noqa: PLR2004
    return text, f"{'gain' if value > 0 else 'loss'}-{strength}"


def _months(view: Mapping[str, Any], equity: Sequence[Mapping[str, Any]]) -> list[tuple[int, list[tuple[str, str]]]]:
    start = data.number(view.get("start_equity"))
    if start is None:
        return []
    found = data.monthly_returns([str(r["day"]) for r in equity], start, [float(r["equity"]) for r in equity])
    return [
        (year, [*(_month_cell(value) for value in months), _month_cell(total)])
        for year, (months, total) in sorted(found.items(), reverse=True)
    ]


def _strategy_line(entry: Mapping[str, Any]) -> str:
    version, file = entry.get("version"), entry.get("file")
    if version is not None:
        which = f"version {version}"
    elif file in BUILT_FILES:
        which = "numbers that are not a saved version"
    else:
        which = "written as code"
    weight = data.number(entry.get("weight"))
    return f"{entry.get('name')}, {which}, weight {weight * 100:g}%" if weight is not None else str(entry.get("name"))


def _repeat(run: data.Run, strategies: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Each strategy as it was: in words if it was built, and its numbers."""
    entries = run.entries
    saved = {str(item["strategy"]): item for item in strategies}
    found = []
    for entry in entries:
        name = str(entry.get("name"))
        item = saved.get(name)
        parameters = item["parameters"] if item else entry.get("parameters") or {}
        words: list[str] = []
        if entry.get("file") in BUILT_FILES and parameters:
            symbols = item["symbols"] if item else [entry.get("symbol", "")]
            single = entry.get("file") == "built_single"
            draft, _ = check_draft(
                {
                    "definition": dict(parameters),
                    "symbol": symbols[0] if single and symbols else "",
                    "schedule": (item["schedule"] if item else entry.get("schedule", "daily")) if single else "daily",
                }
            )
            words = [] if draft is None else draft.describe()
        found.append(
            {
                "title": _strategy_line(entry),
                "words": words,
                "parameters": json.dumps(parameters, indent=2, sort_keys=True),
            }
        )
    return found


def _settings_lines(run: data.Run) -> list[tuple[str, str]]:
    backtest = run.settings.get("backtest") or {}
    risk = run.settings.get("risk") or {}
    costs = (backtest.get("transaction_costs") or {}).get("equities") or TransactionCostConfig().model_dump()
    lines = cost_lines(costs, backtest.get("default_slippage_bps"), risk.get("entry_collar_pct"))
    limits = [
        ("Daily loss limit (USD)", risk.get("daily_loss_limit_usd")),
        ("Largest position (USD)", risk.get("max_position_size_usd")),
        ("Kill switch at a fall of (%)", risk.get("kill_switch_max_drawdown_pct")),
        ("One symbol at most (% of equity)", risk.get("concentration_limit_pct")),
    ]
    return lines + [(name, f"{number:,g}") for name, value in limits if (number := data.number(value)) is not None]


def _progress_context(queue: JobQueue, run: data.Run) -> dict[str, object]:
    job = _job_of_run(queue, run.run_id)
    share = job.share if job else None
    return {
        "run": run,
        "percent": None if share is None else math.floor(share * 100),
        "progress_day": day_words(run.progress_day),
        "interval": _REFRESH_SECONDS,
    }


@router.get("/backtests/{run_id}")
def result(request: Request, run_id: str) -> HTMLResponse:
    """A run, from what is stored."""
    dashboard, queue = services(request)
    run = known_run(dashboard, run_id)
    currency = _currency(dashboard)
    store = backtest_store(dashboard)
    status = _status(queue, run)
    job = _job_of_run(queue, run_id)
    context: dict[str, object] = {
        "run": run,
        "run_id": run_id,
        "status": status,
        "status_words": _STATUS_WORDS.get(status, status),
        "period": _period(run),
        "strategies": [_strategy_line(entry) for entry in run.entries],
        "job": job,
        "money_in": currency,
        "running": run.status == "running" and status != "failed",
        "finished": status == "finished",
        "repeat_of_release": run.release_id is not None,
    }
    if context["running"]:
        context.update(_progress_context(queue, run))
    strategies = store.strategies(run_id)
    symbols = store.symbols(run_id)
    context.update(
        repeat=_repeat(run, strategies),
        settings_lines=_settings_lines(run),
        symbol_rows=[
            [
                row["symbol"],
                "Not recorded" if row["provider"] == "unknown" else row["provider"],
                day_words(row["first_bar"]),
                day_words(row["last_bar"]),
            ]
            for row in symbols
        ],
        code_version=_version_words(run.code_version),
        request_text=json.dumps(run.request, indent=2, sort_keys=True),
    )
    view = run.metrics.get(currency)
    if status == "finished" and isinstance(view, dict):
        equity = store.equity(run_id, currency).get("", [])
        trades = store.trades(run_id)
        chart_symbols = [str(row["symbol"]) for row in symbols]
        first = str(trades[0]["symbol"]) if trades else (chart_symbols[0] if chart_symbols else "")
        context.update(
            figures=_figures(view, equity, trades, currency),
            months=_months(view, equity),
            month_names=[*_MONTHS, "Year"],
            trades=_trades_context(dashboard, run_id, "", "", "", "1", trades),
            signals=_signals_context(dashboard, run_id, "", "1"),
            chart_symbols=chart_symbols,
            chart_symbol=first,
            has_trades=bool(trades),
        )
    elif status == "finished":
        context["finished"] = False
        context["no_figures"] = f"This run holds no figures in {currency}."
    return dashboard.page("backtest.html", "/backtests", 200, **context)


def _version_words(version: str | None) -> str:
    if version is None:
        return "Unknown"
    commit, plus, _ = version.partition("+")
    return f"{commit[:12]}{', with changes that were not committed' if plus else ''}"


@router.get("/parts/backtests/{run_id}/progress")
def progress_part(request: Request, run_id: str) -> Response:
    """How far a running backtest is. When it has ended, the page is loaded again."""
    dashboard, queue = services(request)
    run = known_run(dashboard, run_id)
    if run.status != "running" or _status(queue, run) == "failed":
        return Response(status_code=204, headers={"HX-Refresh": "true"})
    return dashboard.render("parts/backtest_progress.html", 200, **_progress_context(queue, run))


def _finished(dashboard: Dashboard, run_id: str) -> data.Run:
    run = known_run(dashboard, run_id)
    if run.status != "finished":
        raise HTTPException(status_code=404)
    return run


# ── Trades ───────────────────────────────────────────────────────────────


def _trades_context(
    dashboard: Dashboard,
    run_id: str,
    strategy: str,
    symbol: str,
    reason: str,
    page: str,
    trades: Sequence[Mapping[str, Any]],
) -> dict[str, object]:
    currency = _currency(dashboard)
    root = prices_root(dashboard)
    read = _bar_cache(root)
    shown = [
        trade
        for trade in trades
        if strategy in ("", trade["strategy"])
        and symbol in ("", trade["symbol"])
        and reason in ("", trade["exit_reason"])
    ]
    pages = _pages_of(len(shown), _TRADES_PER_PAGE)
    number = min(_page_number(page), pages)
    rows = []
    for trade in shown[(number - 1) * _TRADES_PER_PAGE : number * _TRADES_PER_PAGE]:
        found = _excursion_of(trade, read)
        result = data.trade_result(trade, currency)
        price = str(trade["price_currency"])
        rows.append(
            {
                "strategy": trade["strategy"],
                "symbol": trade["symbol"],
                "side": "Short" if trade["side"] == "short" else "Long",
                "quantity": _count(trade["quantity"]),
                "entry": f"{day_words(trade['entry_day'])} at {_money(trade['entry_price'], price)}",
                "exit": f"{day_words(trade['exit_day'])} at {_money(trade['exit_price'], price)}",
                "reason": _reason(trade["exit_reason"]),
                "commission": _money(trade[f"commission_{currency.lower()}"], currency),
                "result": money(result, currency),
                "tone": "" if not result else "gain" if result > 0 else "loss",
                "best": NONE if found is None else percent(found.best),
                "worst": NONE if found is None else percent(found.worst),
            }
        )

    def address(target: int) -> str:
        query = {"strategy": strategy, "symbol": symbol, "reason": reason, "page": target}
        return f"/parts/backtests/{run_id}/trades?{urlencode(query)}"

    return {
        "run_id": run_id,
        "rows": rows,
        "total": len(shown),
        "number": number,
        "pages": pages,
        "previous": address(number - 1) if number > 1 else None,
        "following": address(number + 1) if number < pages else None,
        "filtered": bool(strategy or symbol or reason),
        "strategy": strategy,
        "symbol": symbol,
        "reason": reason,
        "strategies": sorted({str(t["strategy"]) for t in trades}),
        "symbols": sorted({str(t["symbol"]) for t in trades}),
        "reasons": sorted({(str(t["exit_reason"]), _reason(t["exit_reason"])) for t in trades}),
        "money_in": currency,
    }


@router.get("/parts/backtests/{run_id}/trades")
def trades_part(
    request: Request, run_id: str, strategy: str = "", symbol: str = "", reason: str = "", page: str = "1"
) -> HTMLResponse:
    """The table of trades, filtered and cut into pages."""
    dashboard, _ = services(request)
    _finished(dashboard, run_id)
    trades = backtest_store(dashboard).trades(run_id)
    return dashboard.render(
        "parts/backtest_trades.html",
        trades=_trades_context(dashboard, run_id, strategy, symbol, reason, page, trades),
    )


# ── Signals ──────────────────────────────────────────────────────────────


def _order_words(order: Mapping[str, Any], currency: str) -> str:
    action = "Buy" if order["action"] == "BUY" else "Sell"
    text = f"{action} {_count(order['quantity'])}"
    if order["limit_price"] is not None:
        text += f", limit {_money(order['limit_price'], currency)}"
    if order["refused"] is not None:
        return f"{text}: refused, {order['refused']}"
    if data.number(order["filled_quantity"]):
        return f"{text}: {_count(order['filled_quantity'])} filled at {_money(order['fill_price'], currency)}"
    return f"{text}: not filled"


def _signals_context(dashboard: Dashboard, run_id: str, outcome: str, page: str) -> dict[str, object]:
    store = backtest_store(dashboard)
    outcomes = store.outcomes(run_id)
    outcome = outcome if outcome in outcomes else ""
    number = _page_number(page)
    found, total = store.signals(run_id, outcome, number, _SIGNALS_PER_PAGE)
    pages = _pages_of(total, _SIGNALS_PER_PAGE)
    if number > pages:
        number = pages
        found, total = store.signals(run_id, outcome, number, _SIGNALS_PER_PAGE)
    currencies = _price_currencies(prices_root(dashboard), [str(row["symbol"]) for row in found if row["symbol"]])
    rows = []
    for row in found:
        currency = currencies.get(str(row["symbol"]), "USD")
        wanted = data.number(row["wanted"])
        rows.append(
            {
                "day": day_words(row["day"]),
                "strategy": row["strategy"],
                "symbol": row["symbol"] or "The whole list",
                "wanted": NONE if wanted is None else f"{_count(wanted)} shares",
                "close": NONE if row["last_close"] is None else _money(row["last_close"], currency),
                "outcome": _OUTCOME_WORDS.get(str(row["outcome"]), str(row["outcome"])),
                "why": row["reason"] or "",
                "orders": [_order_words(order, currency) for order in row["orders"]],
            }
        )

    def address(target: int) -> str:
        return f"/parts/backtests/{run_id}/signals?{urlencode({'outcome': outcome, 'page': target})}"

    return {
        "run_id": run_id,
        "rows": rows,
        "total": total,
        "number": number,
        "pages": pages,
        "previous": address(number - 1) if number > 1 else None,
        "following": address(number + 1) if number < pages else None,
        "outcome": outcome,
        "outcomes": [(value, _OUTCOME_WORDS.get(value, value)) for value in outcomes],
    }


@router.get("/parts/backtests/{run_id}/signals")
def signals_part(request: Request, run_id: str, outcome: str = "", page: str = "1") -> HTMLResponse:
    """The table of signals, filtered and cut into pages."""
    dashboard, _ = services(request)
    _finished(dashboard, run_id)
    return dashboard.render("parts/backtest_signals.html", signals=_signals_context(dashboard, run_id, outcome, page))


# ── Data of the charts ───────────────────────────────────────────────────


@router.get("/parts/backtests/{run_id}/equity")
def equity_part(request: Request, run_id: str, page: str = "1") -> HTMLResponse:
    """The values of the equity chart as a table."""
    dashboard, _ = services(request)
    _finished(dashboard, run_id)
    currency = _currency(dashboard)
    equity = backtest_store(dashboard).equity(run_id, currency)
    portfolio = equity.pop("", [])
    pages = _pages_of(len(portfolio), _DAYS_PER_PAGE)
    number = min(_page_number(page), pages)
    part = slice((number - 1) * _DAYS_PER_PAGE, number * _DAYS_PER_PAGE)
    falls: list[float] = []
    if portfolio:
        run = known_run(dashboard, run_id)
        start = data.number((run.metrics.get(currency) or {}).get("start_equity"))
        falls = data.drawdowns(start or float(portfolio[0]["equity"]), [float(r["equity"]) for r in portfolio])
    names = list(equity) if len(equity) > 1 else []
    by_day = {name: {row["day"]: row["equity"] for row in equity[name]} for name in names}
    rows = [
        [
            day_words(row["day"]),
            _money(row["equity"], currency),
            percent(fall),
            *(_money(by_day[name].get(row["day"]), currency) for name in names),
        ]
        for row, fall in zip(portfolio[part], falls[part], strict=True)
    ]
    address = f"/parts/backtests/{run_id}/equity?page="
    return dashboard.render(
        "parts/backtest_equity.html",
        columns=["Day", "Portfolio", "Drawdown", *names],
        rows=rows,
        number=number,
        pages=pages,
        previous=f"{address}{number - 1}" if number > 1 else None,
        following=f"{address}{number + 1}" if number < pages else None,
    )


@router.get("/backtests/{run_id}/curves")
def curves(request: Request, run_id: str) -> JSONResponse:
    """The equity curves in the currency of the switch: return and profit since the start, and drawdown."""
    dashboard, _ = services(request)
    run = _finished(dashboard, run_id)
    currency = _currency(dashboard)
    store = backtest_store(dashboard)
    equity = store.equity(run_id, currency)
    portfolio = equity.pop("", [])
    strategies = store.strategies(run_id)
    days = [str(row["day"]) for row in portfolio]

    def series(name: str, rows: Sequence[Mapping[str, Any]], start: float) -> dict[str, object]:
        values = {str(row["day"]): float(row["equity"]) for row in rows}
        found = [values.get(day) for day in days]
        known = [value for value in found if value is not None]
        falls = iter(data.drawdowns(start, known))
        return {
            "name": name,
            "return": [None if v is None else round((v / start - 1) * 100, 6) for v in found],
            "profit": [None if v is None else round(v - start, 2) for v in found],
            "drawdown": [None if v is None else round(next(falls) * 100, 6) for v in found],
        }

    start = data.number((run.metrics.get(currency) or {}).get("start_equity"))
    lines = []
    if len(strategies) > 1:
        for item in strategies:
            own = data.number((item["metrics"].get(currency) or {}).get("start_equity"))
            if own:
                lines.append(series(str(item["strategy"]), equity.get(str(item["strategy"]), []), own))
    return JSONResponse(
        {
            "currency": currency,
            "days": days,
            "portfolio": series("Portfolio", portfolio, start) if start else None,
            "strategies": lines,
        }
    )


@router.get("/backtests/{run_id}/excursions")
def excursions(request: Request, run_id: str) -> JSONResponse:
    """The best and worst point of each trade, in percent of its entry price."""
    dashboard, _ = services(request)
    _finished(dashboard, run_id)
    currency = _currency(dashboard)
    read = _bar_cache(prices_root(dashboard))
    points, missing = [], 0
    trades = backtest_store(dashboard).trades(run_id)
    for trade in trades[-_MAX_POINTS:]:
        found = _excursion_of(trade, read)
        result = data.trade_result(trade, currency)
        if found is None or result is None:
            missing += 1
            continue
        points.append(
            {
                "best": round(found.best * 100, 4),
                "worst": round(found.worst * 100, 4),
                "winner": result > 0,
                "text": f"{trade['symbol']}, {day_words(trade['entry_day'])} to {day_words(trade['exit_day'])}, "
                f"{money(result, currency)}",
            }
        )
    notes = []
    if missing:
        notes.append(f"{missing} trades have no stored prices for their days and are not shown.")
    if len(trades) > _MAX_POINTS:
        notes.append(f"The newest {_MAX_POINTS:,} of {len(trades):,} trades are shown.")
    return JSONResponse({"points": points, "note": " ".join(notes)})


def _data_hash(bars: pd.DataFrame) -> str:
    """As ``strategy_runs`` computes it for the bars of a run."""
    return hashlib.sha256(bars.to_csv(lineterminator="\n").encode()).hexdigest()


@router.get("/parts/backtests/{run_id}/chart")
def chart_part(request: Request, run_id: str, symbol: str = "") -> HTMLResponse:
    """The price chart of another symbol of the run."""
    dashboard, _ = services(request)
    _finished(dashboard, run_id)
    known = [str(row["symbol"]) for row in backtest_store(dashboard).symbols(run_id)]
    if symbol not in known:
        raise HTTPException(status_code=404)
    return dashboard.render("parts/backtest_chart.html", run_id=run_id, chart_symbol=symbol)


@router.get("/backtests/{run_id}/bars")
def bars_of_run(request: Request, run_id: str, symbol: str = "") -> Response:
    """The daily bars of one symbol over the days of the run, with its trades."""
    dashboard, _ = services(request)
    run = _finished(dashboard, run_id)
    store = backtest_store(dashboard)
    saved = next((row for row in store.symbols(run_id) if row["symbol"] == symbol), None)
    if saved is None or not SYMBOL_PATTERN.fullmatch(symbol):
        raise HTTPException(status_code=404)
    try:
        # The bars that the run read, whatever provider they came from.
        stored = ParquetStore(prices_root(dashboard)).read(symbol, "STK", "1 day")
    except READ_ERRORS as exc:
        return JSONResponse({"error": f"The stored prices of {symbol} cannot be read: {exc}"}, status_code=422)
    if stored is None or not saved["first_bar"] or not run.last_day:
        return JSONResponse({"error": f"There are no stored prices of {symbol} any more."}, status_code=422)
    first, last = date.fromisoformat(saved["first_bar"]), date.fromisoformat(run.last_day)
    window = stored[[first <= stamp.date() <= last for stamp in stored.index]]
    provider = "" if saved["provider"] == "unknown" else f" from {saved['provider']}"
    note = f"Daily prices{provider}, over the days of the run."
    if _data_hash(window) != saved["data_hash"]:
        note += " The stored prices have changed since this run, so the chart can differ from what it used."
    currency = _currency(dashboard)
    points = []
    for stamp, o, h, low, c, volume in real_bars(window)[["open", "high", "low", "close", "volume"]].itertuples(
        name=None
    ):
        point = {"time": chart_time(stamp, True), "open": o, "high": h, "low": low, "close": c}
        if math.isfinite(volume):
            point["volume"] = volume
        points.append(point)
    marks = []
    for trade in store.trades(run_id):
        if trade["symbol"] != symbol:
            continue
        long = trade["side"] != "short"
        price = str(trade["price_currency"])
        result = data.trade_result(trade, currency)
        outcome = NONE if result is None else f"{'gain' if result > 0 else 'loss'} {money(result, currency)}"
        marks.append(
            {
                "time": trade["entry_day"],
                "buy": long,
                "kind": "entry",
                "text": f"{'Bought' if long else 'Sold short'} at {_money(trade['entry_price'], price)} "
                f"({trade['strategy']})",
            }
        )
        marks.append(
            {
                "time": trade["exit_day"],
                "buy": not long,
                "kind": "gain" if result is not None and result > 0 else "loss",
                "text": f"{'Sold' if long else 'Bought back'} at {_money(trade['exit_price'], price)}, "
                f"{_reason(trade['exit_reason']).lower()}, {outcome}",
            }
        )
    marks.sort(key=lambda mark: str(mark["time"]))
    return JSONResponse({"daily": True, "bars": points, "markers": [], "trades": marks, "note": note})
