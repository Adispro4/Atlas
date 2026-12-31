"""Checks the reference runs: repeats each and lists what differs (R12).

A backtest gives the same result each time, so a difference comes from a change
in the code, a setting or the prices. The saved run is never changed.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest.strategy_runs import code_version_of_atlas, repeat
from src.core.backtest_compare import compare_trades, same_value
from src.core.backtest_references import ReferenceStore
from src.core.backtest_results import BacktestStore


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from src.backtest.strategy_runs import Repeat
    from src.core.config import SystemConfig


__all__: list[str] = ["CheckReport", "check_references", "check_run"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_SIGNAL_COLUMNS = ("signal", "wanted", "last_close", "outcome")
_ORDER_COLUMNS = (
    "action",
    "order_type",
    "good_for",
    "quantity",
    "limit_price",
    "entry_stop_price",
    "stop_price",
    "target_price",
    "exit_reason",
    "filled_quantity",
    "fill_price",
)
_DAY_COLUMNS = ("equity", "cost", "exposure", "price_pnl", "currency_pnl", "commission")
_FIGURE_WORDS = {
    "avg_drawdown": "Average drawdown",
    "avg_drawdown_duration": "Average length of a drawdown (hours)",
    "avg_loss_dollars": "Average losing trade",
    "avg_win_dollars": "Average winning trade",
    "expectancy": "Average trade",
    "return_mean": "Mean daily return",
    "return_volatility": "Volatility of the daily returns",
    "total_time_in_drawdown_hours": "Time in drawdown (hours)",
    "cagr": "Yearly return",
    "max_drawdown": "Largest drawdown",
    "max_drawdown_duration": "Longest drawdown (hours)",
    "num_losers": "Losing trades",
    "num_trades": "Trades",
    "num_winners": "Winning trades",
    "total_return": "Return",
    "start_equity": "Starting equity",
    "end_equity": "Final equity",
    "win_rate": "Winners",
}


@dataclass(frozen=True)
class CheckReport:
    """How a check of several reference runs ended."""

    outcomes: dict[str, str]
    """By run ID: ``same``, ``differs`` or ``failed``. Runs that were not reached are missing."""
    stopped: bool


def _words(key: str) -> str:
    return _FIGURE_WORDS.get(key, key.replace("_", " ").capitalize())


def _figures(saved: Mapping[str, Any], today: Mapping[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for currency in sorted(saved.keys() | today.keys()):
        then, now = saved.get(currency) or {}, today.get(currency) or {}
        found.extend(
            {"name": _words(key), "currency": currency, "saved": then.get(key), "today": now.get(key)}
            for key in sorted(then.keys() | now.keys())
            if not same_value(then.get(key), now.get(key))
        )
    return found


def _count_changed(
    saved: Iterable[tuple[tuple[object, ...], tuple[object, ...]]],
    today: Iterable[tuple[tuple[object, ...], tuple[object, ...]]],
) -> int:
    """How many rows of ``(key, values)`` are missing on one side or differ. Keys may occur more than once."""
    sides: list[dict[tuple[object, ...], list[tuple[object, ...]]]] = []
    for rows in (saved, today):
        found: dict[tuple[object, ...], list[tuple[object, ...]]] = defaultdict(list)
        for key, values in rows:
            found[key].append(values)
        sides.append(found)
    count = 0
    for key in sides[0].keys() | sides[1].keys():
        left, right = sides[0].get(key, []), sides[1].get(key, [])
        count += abs(len(left) - len(right))
        count += sum(not same_value(list(a), list(b)) for a, b in zip(left, right, strict=False))
    return count


def _signal_rows(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> Iterable[tuple[tuple[object, ...], Any]]:
    for row in sorted(tables["backtest_signals"], key=lambda row: row["number"]):
        yield (row["day"], row["strategy"], row["symbol"]), tuple(row[name] for name in _SIGNAL_COLUMNS)


def _order_rows(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> Iterable[tuple[tuple[object, ...], Any]]:
    signals = {row["number"]: row for row in tables["backtest_signals"]}
    for row in sorted(tables["backtest_orders"], key=lambda row: (row["signal_number"], row["number"])):
        signal = signals[row["signal_number"]]
        key = (signal["day"], signal["strategy"], signal["symbol"], row["number"])
        # The wording of a refusal may change, so only whether it was refused counts.
        yield key, (*(row.get(name) for name in _ORDER_COLUMNS), row["refused"] is not None)


def _day_rows(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> Iterable[tuple[tuple[object, ...], Any]]:
    for row in tables["backtest_equity"]:
        yield (row["day"], row["strategy"], row["currency"]), tuple(row[name] for name in _DAY_COLUMNS)


def _causes(result: Mapping[str, Any], again: Repeat) -> list[str]:
    found = []
    if again.changed_prices:
        found.append(f"The stored prices of {', '.join(again.changed_prices)} have changed since the run.")
    if not again.same_days:
        found.append("The repeat covers other days than the run.")
    if again.new_entry_limits:
        found.append("A limit on the price of entries has changed since the run.")
    if result["outcome"] == "differs" and not found:
        found.append("The stored prices are those of the run, so the code or a setting of Atlas has changed.")
    elif result["outcome"] == "differs" and (again.changed_prices or not again.same_days):
        found.append("The code or a setting of Atlas may have changed as well.")
    return found


def check_run(run_id: str, config: SystemConfig) -> dict[str, Any]:
    """Repeat one saved run and say what differs.

    The result holds ``outcome`` (``same``, ``differs`` or ``failed``),
    ``reason`` (why it could not be repeated), ``changed_prices``,
    ``same_days``, ``causes``, ``figures``, ``trades``, and how many
    ``signals``, ``orders`` and ``daily_values`` differ. A run that cannot be
    repeated is a result with ``failed``, not an error.
    """
    result: dict[str, Any] = {
        "outcome": "failed",
        "reason": None,
        "changed_prices": [],
        "same_days": True,
        "causes": [],
        "figures": [],
        "trades": {"only_saved": [], "only_today": [], "different": []},
        "signals": 0,
        "orders": 0,
        "daily_values": 0,
    }
    try:
        again = repeat(run_id, config)
        trades = compare_trades(again.saved["backtest_trades"], again.today["backtest_trades"])
        result.update(
            changed_prices=again.changed_prices,
            same_days=again.same_days,
            figures=_figures(again.saved_metrics, again.metrics),
            trades={
                "only_saved": trades["only_first"],
                "only_today": trades["only_second"],
                "different": trades["different"],
            },
            signals=_count_changed(_signal_rows(again.saved), _signal_rows(again.today)),
            orders=_count_changed(_order_rows(again.saved), _order_rows(again.today)),
            daily_values=_count_changed(_day_rows(again.saved), _day_rows(again.today)),
        )
    except Exception as exc:  # a strategy that now fails is a finding of the check, whatever it raises
        logger.warning("Reference run %s cannot be repeated: %s", run_id, exc, extra=_DOMAIN, exc_info=True)
        result["reason"] = str(exc) or type(exc).__name__
        return result
    differs = any(
        (result["figures"], *result["trades"].values(), result["signals"], result["orders"], result["daily_values"])
    )
    result["outcome"] = "differs" if differs else "same"
    result["causes"] = _causes(result, again)
    return result


_OUTCOME_WORDS = {"same": "same", "differs": "differs", "failed": "could not be repeated"}


def check_references(
    config: SystemConfig,
    run_ids: Sequence[str],
    *,
    on_event: Callable[[dict[str, Any]], None],
    stop_requested: Callable[[], bool],
) -> CheckReport:
    """Check the reference runs *run_ids*, or all of them if it is empty, and keep what each check found.

    *on_event* gets one ``started``, a ``progress`` for each run, and at the end
    ``finished`` if all are the same, ``failed`` if one differs or cannot be
    repeated, or ``stopped``. A stop takes effect between two runs. Raises
    ``ValueError`` for a run that is not a reference, and ``sqlite3.Error`` if
    the research database cannot be read or written.
    """
    database = Path(config.storage.strategy_registry_db)
    store = ReferenceStore(database)
    references = store.all()
    known = {item.run_id for item in references}
    if unknown := [run_id for run_id in run_ids if run_id not in known]:
        msg = f"not a reference run: {', '.join(unknown)}"
        raise ValueError(msg)
    wanted = list(dict.fromkeys(run_ids)) or [item.run_id for item in references]
    count = f"{len(wanted)} reference run{'' if len(wanted) == 1 else 's'}"
    on_event({"kind": "started", "text": f"Checking {count}."})

    outcomes: dict[str, str] = {}
    for number, run_id in enumerate(wanted, start=1):
        if stop_requested():
            on_event({"kind": "stopped", "text": f"Stopped after {number - 1} of {count}."})
            return CheckReport(outcomes, stopped=True)
        run = BacktestStore(database).run(run_id)
        title = run.title if run else run_id
        result = check_run(run_id, config)
        store.record(run_id, code_version_of_atlas(), result)
        outcomes[run_id] = result["outcome"]
        on_event(
            {
                "kind": "progress",
                "share": number / len(wanted),
                "reference": run_id,
                "text": f"{number} of {len(wanted)}, {title}: {_OUTCOME_WORDS[result['outcome']]}.",
                "result": result,
            }
        )

    bad = sum(outcome != "same" for outcome in outcomes.values())
    if bad:
        text = (
            f"{bad} of {count} {'differs' if bad == 1 else 'differ'} or could not be repeated. "
            "The page Reference runs lists what differs."
        )
        on_event({"kind": "failed", "text": text})
    else:
        text = "There are no reference runs." if not wanted else f"All {count} are the same."
        on_event({"kind": "finished", "text": text})
    return CheckReport(outcomes, stopped=False)
