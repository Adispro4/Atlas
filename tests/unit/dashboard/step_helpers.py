"""Built strategies and saved research steps, for the tests of the pages of the steps.

The results have the shapes that ``research_steps.py`` and ``robustness.py`` save.
``test_step_results.py`` compares them with what those really save.
"""

from __future__ import annotations

import html
import re
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.core.definitions import DefinitionStore
from src.core.research_store import NewStep, ResearchStore, ResearchTry
from src.strategy.building import check_draft, save_draft
from tests.unit.backtest.research_lab import DIP
from tests.unit.dashboard.workspace import account_config, write_yaml


if TYPE_CHECKING:
    from fastapi.testclient import TestClient
    from httpx import Response

    from src.dashboard.rendering import Dashboard


DATABASE = Path("data") / "strategy_registry.sqlite"
"""Where the research database is by default, seen from the folder of the test."""
FIRST_DAY, LAST_DAY = date(2025, 7, 1), date(2025, 12, 31)
DAYS = "long.when.right.days"
CLOSE_AFTER = "long.close_after"
STOP = "long.stop.percent"


def use_config(root: Path, **sections: object) -> None:
    """A research config that names ``DATABASE``, with further sections. Call before ``settings`` is made."""
    config = account_config("paper", 8421, strategy_registry_db=str(root / DATABASE)) | sections
    write_yaml(root / "config" / "config.yaml", config)


def save(name: str = "dip", definition: dict[str, Any] | None = None, symbol: str = "AAA") -> int:
    """Save a version of a built strategy and return its number."""
    DATABASE.parent.mkdir(exist_ok=True)
    wanted = (definition or DIP) | {"name": name}
    draft, problems = check_draft({"definition": wanted, "symbol": symbol})
    assert draft is not None, problems
    return save_draft(draft, DefinitionStore(DATABASE), implementations=Path("no_code")).version


def research() -> ResearchStore:
    return ResearchStore(DATABASE)


def begin(step: str, name: str = "dip", **values: Any) -> str:
    """A step that runs."""
    stored = DefinitionStore(DATABASE).get(name)
    parameters = {"name": name} if stored is None else stored.definition
    new: dict[str, Any] = {
        "strategy": name,
        "version": 1,
        "step": step,
        "fingerprint": "f" * 64,
        "parameters": parameters,
        "symbol": "AAA",
        "schedule": "daily",
        "provider": "ibkr",
        "start": FIRST_DAY,
        "settings": {},
        "code_version": None,
        "created_by": "operator",
        "batch": None,
    }
    return research().begin(NewStep(**new | values))


def finished(
    step: str,
    result: dict[str, Any],
    name: str = "dip",
    tries: list[ResearchTry] | None = None,
    **values: Any,
) -> str:
    step_id = begin(step, name, **values)
    research().finish(step_id, result=result, first_day=FIRST_DAY, last_day=LAST_DAY, tries=tries or [])
    return step_id


# ── The search ───────────────────────────────────────────────────────────


def grid(*ranges: tuple[str, list[float]], sharpes: dict[tuple[int, ...], float] | None = None) -> list[ResearchTry]:
    """Every combination of the ranges. The Sharpe ratio is 0.1 for each, unless *sharpes* says another."""
    settings: list[tuple[int, ...]] = [()]
    for _, values in ranges:
        settings = [(*one, place) for one in settings for place in range(len(values))]
    return [
        ResearchTry(
            number=number,
            setting=setting,
            numbers={path: values[place] for (path, values), place in zip(ranges, setting, strict=True)},
            total_return=0.05,
            sharpe=(sharpes or {}).get(setting, 0.1),
            max_drawdown=-0.04,
            trades=7,
            neighbourhood=(sharpes or {}).get(setting, 0.1),
        )
        for number, setting in enumerate(settings, start=1)
    ]


def search_result(
    ranges: list[tuple[str, list[float]]], proposed: tuple[int, ...], best: tuple[int, ...], **values: Any
) -> dict[str, Any]:
    def described(setting: tuple[int, ...]) -> dict[str, Any]:
        numbers = {path: found[place] for (path, found), place in zip(ranges, setting, strict=True)}
        return {
            "numbers": numbers,
            "neighbourhood": 0.8,
            "total_return": 0.05,
            "sharpe": 1.25,
            "max_drawdown": -0.04,
            "trades": 7,
        }

    return {
        "ranges": [{"paths": [path], "values": found} for path, found in ranges],
        "combinations": 1,
        "left_out": 0,
        "proposed": described(proposed),
        "best": described(best),
        "neighbours": 0.5,
        "flags": [],
        "at_edge": [],
        "version": None,
    } | values


# ── The other steps ──────────────────────────────────────────────────────


def window(numbers: dict[str, float], flags: list[str] | None = None) -> dict[str, Any]:
    return {
        "tune_from": "2025-07-01",
        "tune_to": "2025-09-30",
        "test_from": "2025-10-01",
        "test_to": "2025-10-31",
        "numbers": numbers,
        "flags": flags or [],
        "tuning_sharpe": 1.0,
        "sharpe": 0.4,
        "total_return": 0.02,
        "max_drawdown": -0.01,
        "trades": 3,
    }


def walk_result(windows: list[dict[str, Any]], efficiency: float | None = 0.8) -> dict[str, Any]:
    return {
        "windows": windows,
        "overall": {"total_return": 0.07, "sharpe": 0.9, "trades": 6, "efficiency": efficiency},
    }


def check_result(**values: Any) -> dict[str, Any]:
    return {
        "score": 0.97,
        "mark": 0.95,
        "trades": 40,
        "versions": 3,
        "unseen_from": "2026-01-05",
        "unseen_return": 0.031,
        "turnover": None,
        "passed": True,
        "reasons": [],
    } | values


def costs_result(doubled: float = 0.02, source_run: str = "abc") -> dict[str, Any]:
    usual = {"total_return": 0.05, "sharpe": 1.1, "max_drawdown": -0.04, "trades": 7}
    return {"usual": usual, "doubled": usual | {"total_return": doubled, "sharpe": 0.3}, "source_run": source_run}


def stress_result() -> dict[str, Any]:
    named = {"start": "20200201", "end": "20200430", "required": True}
    figures = {
        "total_return": -0.12,
        "sharpe": -0.5,
        "max_drawdown": -0.2,
        "trades": 4,
        "lowest_equity": 0.85,
        "holding_return": -0.3,
    }
    return {
        "periods": [
            named | {"name": "Crash", "state": "tested", "text": ""} | figures,
            named | {"name": "Old", "state": "no_prices", "text": "the prices do not cover it", "required": False},
            named | {"name": "Late", "state": "kept_aside", "text": "it reaches into the days kept aside"},
        ],
        "passed": False,
        "reasons": ["Old is required and was not tested."],
        "source_run": "abc",
    }


def monte_carlo_result() -> dict[str, Any]:
    return {
        "days": 250,
        "unseen": True,
        "falls": [{"fall": 0.1, "chance": 0.4}, {"fall": 0.2, "chance": 0.1}],
        "fall_of_1_in_5": 0.15,
        "fall_of_1_in_100": 0.3,
        "return_worst_5": -0.08,
        "return_middle": 0.06,
        "return_best_5": 0.21,
        "chance_of_loss": 0.25,
        "source_run": "abc",
    }


def other(name: str, **values: Any) -> dict[str, Any]:
    return {
        "strategy": name,
        "version": 1,
        "trading": False,
        "state": "measured",
        "unit": "days",
        "count": 120,
        "correlation": 0.3,
        "score": 0.9,
        "high": False,
        "better": None,
    } | values


def correlation_result(*others: dict[str, Any]) -> dict[str, Any]:
    return {"score": 0.97, "others": list(others), "source_run": "abc"}


# ── The pages ────────────────────────────────────────────────────────────


def text_of(response: Response | str) -> str:
    """The words of a page."""
    source = response if isinstance(response, str) else response.text
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", source)).split())


def post(client: TestClient, dashboard: Dashboard, address: str, data: dict[str, Any]) -> Response:
    return client.post(address, data=data, headers={"X-Atlas-Token": dashboard.token, "HX-Request": "true"})
