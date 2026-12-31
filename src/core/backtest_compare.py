"""Comparing saved runs of the strategy backtest: settings, figures and trades.

The functions are pure. ``research.py runs compare``, the compare page of the
dashboard and the check of the reference runs share them, so that they cannot
disagree about what differs.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.core.backtest_results import summary_figures


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from src.core.backtest_results import Run


__all__: list[str] = [
    "FIGURE_NAMES",
    "RunData",
    "compare_runs",
    "compare_trades",
    "same_value",
]

FIGURE_NAMES: dict[str, str] = {
    "end_equity": "Final equity",
    "total_return": "Return",
    "cagr": "Yearly return",
    "sharpe": "Sharpe",
    "sortino": "Sortino",
    "max_drawdown": "Largest drawdown",
    "longest_drawdown": "Longest drawdown",
    "trades": "Trades",
    "win_rate": "Winners",
    "profit_factor": "Profit factor",
    "average_trade": "Average trade",
    "average_invested": "Average invested",
}

_TRADE_KEY = ("strategy", "symbol", "side", "entry_day")


@dataclass(frozen=True)
class RunData:
    """What a comparison needs of one finished run."""

    run: Run
    strategies: Sequence[Mapping[str, Any]]
    """Rows of ``backtest_strategies``, with their parameters and symbols read."""
    symbols: Sequence[Mapping[str, Any]]
    """Rows of ``backtest_symbols``."""
    equity: Sequence[Mapping[str, Any]]
    """The daily rows of the portfolio in the currency of the comparison."""
    trades: Sequence[Mapping[str, Any]]


def same_value(one: object, other: object) -> bool:
    """Whether two stored values are the same. Numbers may differ in the last digits."""
    numbers = (int, float)
    if isinstance(one, numbers) and isinstance(other, numbers) and not isinstance(one, bool | str):
        return math.isclose(one, other, rel_tol=1e-9, abs_tol=1e-6)
    if isinstance(one, dict) and isinstance(other, dict):
        return one.keys() == other.keys() and all(same_value(value, other[key]) for key, value in one.items())
    if isinstance(one, list) and isinstance(other, list):
        return len(one) == len(other) and all(map(same_value, one, other))
    return type(one) is type(other) and one == other


# ── Settings ─────────────────────────────────────────────────────────────


def _paths(value: object, path: str) -> Iterable[tuple[str, object]]:
    """Every number, text and flag in *value*, with its path such as ``long.when.0.value``."""
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _paths(item, f"{path}.{name}" if path else str(name))
    elif isinstance(value, list) and any(isinstance(item, dict | list) for item in value):
        for index, item in enumerate(value):
            yield from _paths(item, f"{path}.{index}")
    else:
        yield path, value


def _strategy_fields(item: Mapping[str, Any], version: object) -> dict[str, object]:
    weight = item.get("weight")
    found: dict[str, object] = {
        "version": version,
        "symbols": list(item.get("symbols") or []),
        "other symbols": list(item.get("extra_symbols") or []),
        "schedule": item.get("schedule"),
        "weight (% of the money)": None if weight is None else round(weight * 100, 6),
        "code of the strategy": str(item.get("source_hash") or "")[:12] or None,
    }
    for path, value in _paths(item.get("parameters") or {}, ""):
        found[f"number {path}"] = value
    return found


def _fields(data: RunData) -> dict[str, object]:
    """Every setting and request field of a run by its name in words."""
    run = data.run
    request = run.request
    found: dict[str, object] = {
        "First day": run.first_day,
        "Last day": run.last_day,
        "Start asked for": request.get("start"),
        "End asked for": request.get("end"),
        f"Starting equity in {(run.settings.get('risk') or {}).get('base_currency', 'GBP')}": run.initial_equity,
        "Provider of prices": request.get("provider", "ibkr"),
        "Stopped before the unseen days": bool(request.get("develop")),
        "Unseen days from": request.get("unseen_from"),
        "Created by": run.created_by,
        "Batch": run.batch,
        "Atlas version": run.code_version,
    }
    versions = {str(entry.get("name")): entry.get("version") for entry in run.entries}
    for item in data.strategies:
        name = str(item["strategy"])
        found[f"Strategy {name}: in the run"] = True
        for field, value in _strategy_fields(item, versions.get(name)).items():
            found[f"Strategy {name}: {field}"] = value
    for path, value in _paths(dict(run.settings), ""):
        section, _, rest = path.partition(".")
        found[f"Setting, {section}: {rest.replace('.', ', ').replace('_', ' ')}"] = value
    return found


def _price_fields(runs: Sequence[RunData]) -> list[dict[str, object]]:
    """Symbols of all runs whose stored prices differ over the same days.

    A run keeps a fingerprint of the bars that it read, which begin with the
    warm-up of its strategies. Over other bars the fingerprints differ in any
    case, so nothing is said then.
    """
    rows = [{str(row["symbol"]): row for row in data.symbols} for data in runs]
    found: list[dict[str, object]] = []
    for symbol in sorted(set.intersection(*(set(one) for one in rows))):
        if len({(one[symbol].get("first_bar"), one[symbol].get("last_bar")) for one in rows}) != 1:
            continue
        values = [str(one[symbol]["data_hash"])[:12] for one in rows]
        if len(set(values)) > 1:
            found.append({"name": f"Stored prices of {symbol} (fingerprint)", "values": values})
    return found


def _settings(runs: Sequence[RunData]) -> list[dict[str, object]]:
    fields = [_fields(data) for data in runs]
    names = list(dict.fromkeys(name for one in fields for name in one))
    found: list[dict[str, object]] = []
    for name in names:
        values = [one.get(name) for one in fields]
        if name.endswith(": in the run"):
            values = [bool(value) for value in values]
        elif name.startswith("Strategy "):
            # A run without the strategy says so in its first line, not in every one.
            strategy = name.split(":", 1)[0]
            having = [one.get(name) for one in fields if f"{strategy}: in the run" in one]
            if all(same_value(having[0], value) for value in having):
                continue
        if not all(same_value(values[0], value) for value in values):
            found.append({"name": name, "values": values})
    return found + _price_fields(runs)


# ── Trades ───────────────────────────────────────────────────────────────


def _trade_fields(currencies: Sequence[str]) -> list[tuple[str, str]]:
    found = [
        ("quantity", "Shares"),
        ("entry_price", "Entry price"),
        ("exit_day", "Exit day"),
        ("exit_price", "Exit price"),
        ("exit_reason", "Why it closed"),
        ("price_currency", "Currency of the price"),
    ]
    for currency in currencies:
        suffix = currency.lower()
        found += [
            (f"price_pnl_{suffix}", f"Result from the price in {currency}"),
            (f"currency_pnl_{suffix}", f"Result from the exchange rate in {currency}"),
            (f"commission_{suffix}", f"Commission in {currency}"),
        ]
    return found


def _differences(
    one: Mapping[str, Any], other: Mapping[str, Any], fields: Sequence[tuple[str, str]]
) -> list[dict[str, object]]:
    return [
        {"name": words, "first": one.get(column), "second": other.get(column)}
        for column, words in fields
        if not same_value(one.get(column), other.get(column))
    ]


def _plain(trade: Mapping[str, Any]) -> dict[str, Any]:
    return {name: value for name, value in trade.items() if name not in ("run_id", "number")}


def _by_key(trades: Sequence[Mapping[str, Any]]) -> dict[tuple[str, ...], list[Mapping[str, Any]]]:
    found: dict[tuple[str, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for trade in sorted(trades, key=lambda row: row.get("number", 0)):
        found[tuple(str(trade[name]) for name in _TRADE_KEY)].append(trade)
    return found


def compare_trades(
    first: Sequence[Mapping[str, Any]],
    second: Sequence[Mapping[str, Any]],
    currencies: Sequence[str] = ("GBP", "USD"),
) -> dict[str, Any]:
    """Match the trades of two runs by strategy, symbol, side and entry day.

    Several trades with the same key are matched with the identical one first, and
    the rest in the order in which they were made, so that none gets lost.
    ``only_first`` and ``only_second`` hold the trades without a partner,
    ``different`` the pairs that differ with what differs, and ``same`` counts the rest.
    """
    fields = _trade_fields(currencies)
    ours, theirs = _by_key(first), _by_key(second)
    only_first: list[Mapping[str, Any]] = []
    only_second: list[Mapping[str, Any]] = []
    different: list[dict[str, Any]] = []
    same = 0
    for key in sorted(ours.keys() | theirs.keys(), key=lambda key: (key[3], key)):
        left, right = list(ours.get(key, [])), list(theirs.get(key, []))
        unmatched = []
        for trade in left:
            match = next((i for i, other in enumerate(right) if not _differences(trade, other, fields)), None)
            if match is None:
                unmatched.append(trade)
            else:
                del right[match]
                same += 1
        different += [
            {"first": _plain(one), "second": _plain(other), "differences": _differences(one, other, fields)}
            for one, other in zip(unmatched, right, strict=False)
        ]
        only_first += [_plain(trade) for trade in unmatched[len(right) :]]
        only_second += [_plain(trade) for trade in right[len(unmatched) :]]
    return {
        "same": same,
        "only_first": only_first,
        "only_second": only_second,
        "different": different,
    }


def _trades_of_two(first: RunData, second: RunData, currency: str) -> dict[str, Any]:
    """The trades of two runs over the days that both cover."""
    spans = [(data.run.first_day, data.run.last_day) for data in (first, second)]
    if any(start is None or end is None for start, end in spans):
        return {"period": None, "left_out": 0, "notes": ["A run does not say which days it covers."]}
    start = max(str(begin) for begin, _ in spans)
    end = min(str(last) for _, last in spans)
    if start > end:
        return {"period": None, "left_out": 0, "notes": ["The two runs have no day in common."]}

    inside = [[trade for trade in data.trades if start <= str(trade["entry_day"]) <= end] for data in (first, second)]
    left_out = sum(len(data.trades) for data in (first, second)) - sum(map(len, inside))
    found = compare_trades(inside[0], inside[1], (currency,))
    # A trade that closed after the other run ended may still be open there, so it has no row to compare with.
    for name, other in (("only_first", spans[1]), ("only_second", spans[0])):
        kept = [trade for trade in found[name] if str(trade["exit_day"]) <= str(other[1])]
        left_out += len(found[name]) - len(kept)
        found[name] = kept
    notes = []
    if spans[0] != spans[1]:
        notes.append(
            "The runs cover different days, so only the trades over the days that both cover are compared. "
            "A run that started earlier may hold positions there that the other one does not have."
        )
    return {"period": {"from": start, "to": end}, "left_out": left_out, "notes": notes, **found}


def compare_runs(runs: Sequence[RunData], currency: str) -> dict[str, Any]:
    """Two to four finished runs side by side. Raises ``ValueError`` for another number.

    ``settings`` holds only what differs, ``figures`` each figure of
    ``FIGURE_NAMES`` with one value for each run, and ``trades`` the comparison
    of the trades for exactly two runs, else ``None``.
    """
    if not 2 <= len(runs) <= 4:  # noqa: PLR2004
        msg = "Compare two, three or four runs."
        raise ValueError(msg)
    figures = [
        summary_figures(data.run.metrics.get(currency) or {}, data.equity, data.trades, currency) for data in runs
    ]
    return {
        "currency": currency,
        "runs": [data.run.run_id for data in runs],
        "settings": _settings(runs),
        "figures": [
            {"key": key, "name": name, "values": [one[key] for one in figures]}
            for key, name in {"start_equity": "Starting equity", **FIGURE_NAMES}.items()
        ],
        "trades": _trades_of_two(runs[0], runs[1], currency) if len(runs) == 2 else None,  # noqa: PLR2004
    }
