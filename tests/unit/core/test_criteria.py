"""The marks of research and the record of their changes."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, Any

from src.core.config import StressTestConfig, StressTestScenarioConfig, SystemConfig
from src.core.criteria import CriteriaLog, criteria_of


if TYPE_CHECKING:
    from pathlib import Path


def config(**backtest: Any) -> SystemConfig:
    made = SystemConfig()
    return made.model_copy(update={"backtest": made.backtest.model_copy(update=backtest)})


def values(made: SystemConfig) -> dict[str, str]:
    return {item.name: item.value for item in criteria_of(made)}


def rows(database: Path) -> int:
    with closing(sqlite3.connect(database)) as connection:
        return connection.execute("SELECT COUNT(*) FROM research_criteria").fetchone()[0]


def test_every_mark_is_words_from_the_config() -> None:
    marks = values(config(least_confidence=0.9, least_unseen_trades=12, promotion_min_trades=4))

    assert marks["confidence"] == "at least 90.00%"
    assert marks["unseen_trades"] == "at least 12"
    assert marks["closed_trades"] == "at least 4"
    assert marks["neighbour_share"] == "at least 60%"
    assert marks["turnover"] == "at most 12"
    assert marks["kept_aside"] == "30%"
    assert marks["stress_periods"] == "none"
    assert marks["stress_drawdown"] == "at most 80%"
    assert marks["stress_equity"] == "at least 30%"
    assert marks["walk_efficiency"] == "at least 0.50"
    assert marks["sharpe_drop"] == "at most 35%"
    assert marks["drawdown_ratio"] == "at most 1.5 times"
    assert marks["correlation"] == "below 0.70"


def test_only_required_stress_periods_are_marks() -> None:
    periods = [
        StressTestScenarioConfig(name="Crash", start="20200219", end="20200323", fail_action="ABANDON"),
        StressTestScenarioConfig(name="Calm", start="20170101", end="20171231"),
    ]
    made = SystemConfig().model_copy(update={"stress_test": StressTestConfig(scenarios=periods)})

    assert values(made)["stress_periods"] == "Crash (20200219 to 20200323)"


def test_reading_creates_nothing(tmp_path: Path) -> None:
    database = tmp_path / "research" / "registry.sqlite"

    assert CriteriaLog(database).changes() == []
    assert not database.parent.exists()

    database.parent.mkdir()
    sqlite3.connect(database).close()
    assert CriteriaLog(database).changes() == []
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone() == (0,)


def test_marks_are_saved_only_when_they_change_and_the_newest_change_comes_first(tmp_path: Path) -> None:
    database = tmp_path / "research" / "registry.sqlite"
    log = CriteriaLog(database)
    log.record(config())
    log.record(config())
    assert (rows(database), log.changes()) == (1, [])

    log.record(config(least_unseen_trades=20))
    log.record(config(least_unseen_trades=20, least_confidence=0.9))

    assert rows(database) == 3
    changes = log.changes()
    assert [(item.name, item.old, item.new) for item in changes] == [
        ("confidence", "at least 95.00%", "at least 90.00%"),
        ("unseen_trades", "at least 30", "at least 20"),
    ]
    assert changes[0].at > changes[1].at
    assert changes[1].text == "Closed trades on unseen days"
