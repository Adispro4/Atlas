"""A data folder with over a year of made-up prices and a built strategy, for the tests of research steps."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

import pandas as pd

from src.backtest.sessions import sessions_of
from src.core.definitions import DefinitionStore
from src.core.markets import US
from src.core.research_store import ResearchPeriods, ResearchStore
from src.strategy.building import check_draft, save_draft
from src.strategy.ranges import Range
from tests.unit.backtest.test_strategy_runs import TODAY, Folder
from tests.unit.strategy.built import CLOSE, below, side, single


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from src.core.config import SystemConfig


FIRST = date(2025, 1, 2)
START = date(2025, 7, 1)
DIP = single("dip", long=side(below(CLOSE, {"type": "sma", "days": 3}), close_after=2))
RANGES = (
    Range(paths=("long.when.right.days",), values=(2, 3, 5)),
    Range(paths=("long.close_after",), values=(1, 2, 3)),
)


class Lab(Folder):
    """As ``Folder``, with longer prices, the strategy ``dip`` and short walk-forward windows."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.backtest: dict[str, Any] = {
            "walk_forward_windows": 2,
            "walk_forward_tuning_ratio": 2,
            "search_processes": 1,
        }
        self.bars("AAA", first=FIRST)
        self.rates()
        self.write_strategy("built_single", "from src.strategy.rule_strategy import RuleStrategy\n")
        self.define(DIP)

    def rates(self) -> None:
        days = sessions_of(US, FIRST, TODAY.date())
        values = [1.25 + 0.001 * (number % 10) for number in range(len(days))]
        frame = pd.DataFrame(
            dict.fromkeys(("open", "high", "low", "close"), values) | {"volume": 0.0},
            index=pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day in days]),
        ).astype("float64")
        self.store.write(frame, "GBP.USD", "CASH", "1 day")

    def change(self, chosen: Callable[[date], bool], factor: Callable[[int], float]) -> int:
        """Multiply the prices of the *chosen* days of AAA, and return how many days there were."""
        frame = self.store.read("AAA", "STK", "1 day")
        assert frame is not None
        rows = [number for number, stamp in enumerate(frame.index) if chosen(stamp.date())]
        for count, number in enumerate(rows):
            frame.iloc[number, :4] = frame.iloc[number, :4] * factor(count)
        next((self.root / "historical" / "STK" / "AAA").rglob("*.parquet")).unlink()
        self.store.write(frame, "AAA", "STK", "1 day")
        return len(rows)

    def define(self, definition: dict[str, Any], **values: Any) -> int:
        draft, problems = check_draft({"definition": definition, "symbol": "AAA"} | values)
        assert draft is not None, problems
        return save_draft(draft, self.definitions, implementations=self.implementations).version

    @property
    def definitions(self) -> DefinitionStore:
        return DefinitionStore(self.database)

    @property
    def research(self) -> ResearchStore:
        return ResearchStore(self.database)

    @property
    def periods(self) -> ResearchPeriods:
        return ResearchPeriods(self.database)

    def config(self) -> SystemConfig:
        config = self.settings()
        return config.model_copy(update={"backtest": config.backtest.model_copy(update=self.backtest)})
