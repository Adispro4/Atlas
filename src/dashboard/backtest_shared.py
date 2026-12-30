"""What the form of a backtest and the pages of its results both use."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.exceptions import HTTPException

from src.dashboard import backtest_data as data
from src.dashboard.formatting import NONE


if TYPE_CHECKING:
    from collections.abc import Mapping

    from fastapi import Request

    from src.dashboard.jobs import JobQueue
    from src.dashboard.rendering import Dashboard


__all__: list[str] = [
    "BUILT_FILES",
    "backtest_store",
    "cost_lines",
    "day_words",
    "known_run",
    "prices_root",
    "services",
]

BUILT_FILES = frozenset({"built_single", "built_ranked"})
"""The strategy files of the strategies that the builder makes."""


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


def cost_lines(costs: Mapping[str, Any], slippage_bps: object, collar_pct: object) -> list[tuple[str, str]]:
    rate = data.number(costs.get("rate")) or 0.0
    if costs.get("model") == "basis_points":
        commission = f"{rate / 100:g}% of the value of an order"
    else:
        commission = f"{rate:g} per share"
    commission += f", at least {data.number(costs.get('minimum')) or 0:g}"
    if maximum := data.number(costs.get("maximum_pct")):
        commission += f", at most {maximum:g}% of the value"
    slippage = data.number(slippage_bps) or 0.0
    collar = data.number(collar_pct) or 0.0
    return [
        ("Commission for each order, in the currency of the price", commission),
        ("Slippage", f"{slippage / 100:g}% of the price, against you"),
        ("Entry limit", f"an entry at the open pays at most {collar:g}% worse than the last close"),
    ]
