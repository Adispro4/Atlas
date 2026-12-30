"""Research steps written straight into the database, for tests of what comes after them.

A strategy can only be promoted after walk-forward and the check on unseen data.
Those need years of prices. ``tests/e2e/test_step_commands.py`` goes the whole
way with the real steps.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date
from typing import TYPE_CHECKING, Any

from src.core.research_store import NewStep, ResearchStore


if TYPE_CHECKING:
    from pathlib import Path


PASSED: dict[str, Any] = {
    "score": 0.99,
    "mark": 0.95,
    "trades": 40,
    "versions": 1,
    "unseen_from": "2026-03-01",
    "unseen_return": 0.02,
    "turnover": None,
    "passed": True,
    "reasons": [],
}


def pass_steps(database: Path, run_id: str, strategy: str, *, source_step: str | None = None, **result: Any) -> None:
    """Record a walk-forward and a check of exactly what *run_id* tested, as if the check had made that run."""
    with closing(sqlite3.connect(database)) as connection:
        [(request, settings, first, last)] = connection.execute(
            "SELECT request, settings, first_day, last_day FROM backtest_runs WHERE run_id = ?", (run_id,)
        )
        [(fingerprint,)] = connection.execute(
            "SELECT fingerprint FROM backtest_strategies WHERE run_id = ? AND strategy = ?", (run_id, strategy)
        )
    item = next(item for item in json.loads(request)["strategies"] if item["name"] == strategy)
    store = ResearchStore(database)
    for step in ("walk_forward", "check"):
        source_step = store.begin(
            NewStep(
                strategy=strategy,
                version=item["version"],
                step=step,
                fingerprint=fingerprint,
                parameters=item["parameters"],
                symbol=item["symbol"],
                schedule=item["schedule"],
                provider="ibkr",
                start=date.fromisoformat(first),
                settings=json.loads(settings),
                code_version=None,
                created_by="test",
                batch=None,
                source_step=source_step,
            )
        )
        if step == "check":
            store.progress(source_step, 1.0, run_id=run_id)
        store.finish(
            source_step,
            result=PASSED | result if step == "check" else {"windows": [], "overall": {"trades": 20}},
            first_day=date.fromisoformat(first),
            last_day=date.fromisoformat(last),
        )
