"""Saved runs of the strategy backtest, on a small data folder and with strategy files."""

from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest
import time_machine
from pydantic import ValidationError

from src.backtest import strategy_runs
from src.backtest.sessions import sessions_of
from src.backtest.strategy_runs import (
    RunEvent,
    RunStore,
    StrategyBacktestRequest,
    StrategyRun,
    period_figures,
    repeat_run,
    replay_release,
    run_backtest,
)
from src.backtest.strategy_runs import (
    tested_form as form_of,
)
from src.core.backtest_results import BacktestStore
from src.core.config import SystemConfig
from src.core.markets import LONDON, US
from src.core.traded_past import DayTerms, TradedPast
from src.data.historical.accepted_jumps import accept_jump
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    from src.core.markets import Market


TODAY = datetime(2026, 3, 16, 12, tzinfo=UTC)
FIRST_BAR = date(2025, 11, 3)

SINGLE = """
from src.strategy.base import BaseStrategy


class Buyer(BaseStrategy):
    name = property(lambda self: "buyer")
    timeframe = property(lambda self: "1 day")
    min_warmup_bars = property(lambda self: 5)

    def generate_signals(self, data):
        price = float(data["close"].iloc[-1])
        side = 1 if len(data) % 7 < 4 else -1
        return {
            "signal": side, "confidence": 1.0, "target_position_size": 10.0,
            "metadata": {"stop_loss_price": price * (1 - 0.05 * side), "take_profit_price": price * (1 + 0.05 * side)},
        }

    def on_fill(self, fill_event):
        pass
"""

UNIVERSE = """
from src.strategy.base_universe import BaseUniverseStrategy


class Pair(BaseUniverseStrategy):
    name = property(lambda self: "pair")
    universe_symbols = property(lambda self: ["AAA", "BBB"])
    rebalance_frequency = property(lambda self: "weekly")
    min_warmup_bars = property(lambda self: 3)

    def generate_portfolio(self, universe_data):
        return {"positions": {symbol: 0.4 for symbol in universe_data}, "confidence": 1.0, "metadata": {}}

    def on_fill(self, fill_event):
        pass
"""

TUNED = """
from pydantic import BaseModel, Field

from src.strategy.base import BaseStrategy


class Tuned(BaseStrategy):
    class Parameters(BaseModel):
        share: float = Field(default=0.5, gt=0, le=1)
        hold: int = 3

    name = property(lambda self: "tuned")
    timeframe = property(lambda self: "1 day")
    min_warmup_bars = property(lambda self: 5)
    extra_symbols = property(lambda self: ["BBB"])

    def exit_reason(self, data):
        return "held long enough" if self.position.sessions_held >= self.parameters["hold"] else None

    def generate_signals(self, data):
        assert self.other_bars["BBB"].index[-1] == data.index[-1]
        return {
            "signal": 1, "confidence": 1.0, "target_position_size": 1.0, "capital_share": self.parameters["share"],
            "metadata": {"stop_loss_price": 1.0, "take_profit_price": 1000.0},
        }

    def on_fill(self, fill_event):
        pass
"""


@pytest.fixture(autouse=True)
def _today() -> Iterator[None]:
    with time_machine.travel(TODAY, tick=False):
        yield


class Folder:
    """A config, a data folder and strategy files in a temporary directory."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.database = root / "research" / "registry.sqlite"
        self.implementations = root / "strategies"
        self.implementations.mkdir()
        self.write_strategy("buyer", SINGLE)
        self.write_strategy("pair", UNIVERSE)
        self.write_strategy("tuned", TUNED)
        self.store = ParquetStore(root / "historical")
        self.events: list[RunEvent] = []
        self.listings: dict[str, dict[str, str]] = {}
        self.risk: dict[str, Any] = {}

    def settings(self) -> SystemConfig:
        return SystemConfig.model_validate(
            {
                "storage": {
                    "historical_data_path": str(self.root / "historical"),
                    "strategy_registry_db": str(self.database),
                    "log_dir": str(self.root / "logs"),
                },
                "execution": {"listings": self.listings},
                "risk": self.risk,
            }
        )

    def write_strategy(self, name: str, source: str) -> None:
        (self.implementations / f"{name}.py").write_text(source, encoding="utf-8")

    def bars(
        self,
        symbol: str,
        first: date = FIRST_BAR,
        last: date = date(2026, 3, 16),
        skip: Sequence[date] = (),
        market: Market = US,
    ) -> None:
        days = [day for day in sessions_of(market, first, last) if day not in skip]
        closes = [100 + (number % 11) - (number % 5) for number in range(len(days))]
        frame = pd.DataFrame(
            {
                "open": [close - 0.5 for close in closes],
                "high": [close + 3.0 for close in closes],
                "low": [close - 3.0 for close in closes],
                "close": [float(close) for close in closes],
                "volume": 1000.0,
            },
            index=pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day in days]),
        ).astype("float64")
        shutil.rmtree(self.root / "historical" / "STK" / symbol, ignore_errors=True)
        self.store.write(frame, symbol, "STK", "1 day")

    def rates(self) -> None:
        days = sessions_of(US, date(2025, 11, 3), TODAY.date())
        values = [1.25 + 0.001 * (number % 10) for number in range(len(days))]
        frame = pd.DataFrame(
            dict.fromkeys(("open", "high", "low", "close"), values) | {"volume": 0.0},
            index=pd.DatetimeIndex([pd.Timestamp(day, tz="UTC") for day in days]),
        ).astype("float64")
        self.store.write(frame, "GBP.USD", "CASH", "1 day")

    def run(
        self, *strategies: StrategyRun, stop: Callable[[], bool] = lambda: False, **request: Any
    ) -> tuple[str, str]:
        """The ID of the run and how it ended."""
        self.events.clear()
        values = {"start": date(2026, 2, 2)} | request
        run_id = run_backtest(
            StrategyBacktestRequest(strategies=list(strategies) or [buyer()], **values),
            self.settings(),
            implementations=self.implementations,
            on_event=self.events.append,
            stop_requested=stop,
        )
        return run_id, self.events[-1].kind

    def rows(self, sql: str, *values: object) -> list[tuple[Any, ...]]:
        connection = sqlite3.connect(self.database)
        try:
            return connection.execute(sql, values).fetchall()
        finally:
            connection.close()

    def one(self, column: str, run_id: str) -> Any:
        return self.rows(f"SELECT {column} FROM backtest_runs WHERE run_id = ?", run_id)[0][0]  # noqa: S608

    def results(self) -> dict[str, list[tuple[Any, ...]]]:
        """All result rows without the run ID."""
        tables = [row[0] for row in self.rows("SELECT name FROM sqlite_master WHERE name LIKE 'backtest_%'")]
        return {
            table: [row[1:] for row in self.rows(f"SELECT * FROM {table}")]  # noqa: S608
            for table in tables
            if table != "backtest_runs" and not table.startswith("sqlite_")
        }


def buyer(**values: Any) -> StrategyRun:
    return StrategyRun(**{"name": "buyer", "symbol": "AAA"} | values)


@pytest.fixture
def folder(tmp_path: Path) -> Folder:
    made = Folder(tmp_path)
    made.bars("AAA")
    made.bars("BBB")
    made.rates()
    return made


def test_a_finished_run_is_saved_in_both_currencies(folder: Folder) -> None:
    run_id, ended = folder.run(label="first")

    assert ended == "finished"
    status, label, error, first, last, progress, equity = folder.rows(
        "SELECT status, label, error, first_day, last_day, progress_day, initial_equity FROM backtest_runs"
    )[0]
    assert (status, label, error) == ("finished", "first", None)
    assert (first, last, progress) == ("2026-02-02", "2026-03-13", "2026-03-13")  # today is left out
    assert equity == 100_000.0  # risk.initial_equity is in the base currency
    assert folder.one("notices", run_id) == "[]"
    assert set(json.loads(folder.one("settings", run_id))) == {"risk", "execution", "backtest", "data"}
    assert json.loads(folder.one("request", run_id))["strategies"][0]["symbol"] == "AAA"
    days = len(sessions_of(US, date(2026, 2, 2), date(2026, 3, 13)))
    assert folder.rows("SELECT strategy, currency, COUNT(*) FROM backtest_equity GROUP BY 1, 2") == [
        ("", "GBP", days),
        ("", "USD", days),
        ("buyer", "GBP", days),
        ("buyer", "USD", days),
    ]
    assert folder.rows("SELECT COUNT(*) FROM backtest_trades")[0][0] > 0
    assert folder.rows("SELECT COUNT(*) FROM backtest_signals")[0][0] == days
    assert folder.rows("SELECT COUNT(*) FROM backtest_orders")[0][0] > 0
    assert folder.rows("SELECT symbol, provider, first_bar < '2026-02-02', last_bar FROM backtest_symbols") == [
        ("AAA", "unknown", 1, "2026-03-13")
    ]
    kind, symbols, schedule, source_hash = folder.rows(
        "SELECT kind, symbols, schedule, source_hash FROM backtest_strategies"
    )[0]
    assert (kind, symbols, schedule, len(source_hash)) == ("single", '["AAA"]', "daily", 64)
    assert [event.kind for event in folder.events][:2] == ["started", "progress"]
    assert folder.events[1].share == pytest.approx(1 / days)


@pytest.mark.parametrize("currency", ["GBP", "USD"])
def test_equity_of_the_only_strategy_adds_up_to_the_portfolio(folder: Folder, currency: str) -> None:
    folder.run()

    rows = folder.rows(
        "SELECT p.equity, s.equity, p.price_pnl, s.price_pnl, p.currency_pnl, p.commission "
        "FROM backtest_equity p JOIN backtest_equity s USING (run_id, day, currency) "
        "WHERE p.strategy = '' AND s.strategy = 'buyer' AND currency = ? ORDER BY day",
        currency,
    )
    assert rows
    start = rows[0][0] - (rows[0][2] + rows[0][4] - rows[0][5])
    for portfolio, strategy, price, own_price, currency_pnl, commission in rows:
        assert price == own_price
        assert strategy == pytest.approx(portfolio)
        assert portfolio - price - currency_pnl + commission == pytest.approx(start)


def test_the_same_input_saves_the_same_rows(folder: Folder) -> None:
    folder.run()
    once = folder.results()
    first_run = folder.rows("SELECT run_id FROM backtest_runs")[0][0]
    connection = sqlite3.connect(folder.database)
    with connection:
        for table in once:
            connection.execute(f"DELETE FROM {table} WHERE run_id = ?", (first_run,))  # noqa: S608
    connection.close()

    folder.run()

    assert folder.results() == once


def test_metrics_that_are_no_number_are_null(folder: Folder) -> None:
    folder.write_strategy("buyer", SINGLE.replace('"signal": side', '"signal": 0'))

    run_id, _ = folder.run()

    metrics = json.loads(folder.one("metrics", run_id))
    assert set(metrics) == {"GBP", "USD"}
    assert metrics["USD"]["win_rate"] is None
    assert "NaN" not in folder.one("metrics", run_id)


def test_a_universe_and_a_single_strategy_together(folder: Folder) -> None:
    _, ended = folder.run(buyer(weight=0.5), StrategyRun(name="pair", weight=0.5))

    assert ended == "finished"
    assert folder.rows("SELECT position, strategy, kind, schedule, weight FROM backtest_strategies") == [
        (0, "buyer", "single", "daily", 0.5),
        (1, "pair", "universe", "weekly", 0.5),
    ]
    assert [row[0] for row in folder.rows("SELECT symbol FROM backtest_symbols")] == ["AAA", "BBB"]
    assert folder.rows("SELECT COUNT(*) FROM backtest_positions WHERE strategy = 'pair'")[0][0] > 0


def test_it_starts_later_and_ends_earlier_than_asked_and_says_so(folder: Folder) -> None:
    folder.bars("AAA", first=date(2026, 1, 20))

    run_id, ended = folder.run(start=date(2026, 1, 2), end=date(2026, 6, 30))

    assert ended == "finished"
    first = folder.one("first_day", run_id)
    assert first == sessions_of(US, date(2026, 1, 20), date(2026, 2, 10))[5].isoformat()
    notices = json.loads(folder.one("notices", run_id))
    assert notices == [event.text for event in folder.events if event.kind == "notice"]
    assert notices[0].startswith(f"starts on {first}, not 2026-01-02")
    assert notices[1].startswith("ends on 2026-03-13, not 2026-06-30")


@pytest.mark.parametrize(
    ("limits", "cut", "words"),
    [
        ({"per_strategy_max_contracts": 4}, 4, "at most 4 shares and GBP 25,000"),
        ({"per_strategy_max_notional": 360}, 4, "at most 100 shares and GBP 360"),
    ],
)
def test_it_says_that_the_limits_made_entries_smaller(
    folder: Folder, limits: dict[str, float], cut: int, words: str
) -> None:
    """The strategy asks for 10 shares at about 100 dollars. Live trading shortens the order in the same way."""
    folder.risk = limits

    run_id, _ = folder.run()

    [notice] = json.loads(folder.one("notices", run_id))
    quantities = [
        row[0]
        for row in folder.rows("SELECT quantity FROM backtest_orders WHERE order_type = 'LMT' AND refused IS NULL")
    ]
    # Later orders ask for what is still missing. The last of them is small enough without the limit.
    shortened = [quantity for quantity in quantities if quantity >= cut]
    assert 0 < len(shortened) < len(quantities)
    assert max(quantities) == cut
    made = f"the size limits of the config made {len(shortened)} of {len(quantities)} entries of buyer smaller"
    assert notice == f"{made}: one order has {words}"
    assert notice in [event.text for event in folder.events if event.kind == "notice"]


def test_a_weekend_at_either_end_is_no_notice(folder: Folder) -> None:
    run_id, _ = folder.run(start=date(2026, 1, 31), end=date(2026, 3, 1))

    assert folder.one("notices", run_id) == "[]"
    assert folder.one("last_day", run_id) == "2026-02-27"


def test_a_missing_bar_is_a_finding(folder: Folder) -> None:
    folder.bars("AAA", skip=[date(2026, 2, 10)])

    folder.run()

    assert folder.rows("SELECT symbol, day, kind FROM backtest_findings") == [("AAA", "2026-02-10", "missing")]
    assert folder.rows("SELECT outcome FROM backtest_signals WHERE day = '2026-02-11'") == [("missed",)]


def test_an_accepted_jump_is_no_finding(folder: Folder) -> None:
    bars = folder.store.read("AAA", "STK", "1 day")
    assert bars is not None
    bars.loc[bars.index >= "2026-02-10", ["open", "high", "low", "close"]] *= 2
    folder.store.write(bars, "AAA", "STK", "1 day")
    accept_jump(folder.database, "AAA", date(2026, 2, 10))

    folder.run()

    assert folder.rows("SELECT * FROM backtest_findings") == []


def test_the_provider_comes_from_the_download_records(folder: Folder) -> None:
    metadata = MetadataIndex(folder.root.resolve() / "historical" / "metadata.sqlite")
    when = datetime(2026, 3, 1, tzinfo=UTC)
    metadata.update_last_downloaded("AAA", "STK", "SMART", "USD", "1 day", when)
    metadata.upsert_import_metadata("BBB", "STK", "SMART", "USD", "1 day", when, when, "user_import", "yahoo", "b.csv")
    metadata.close()

    folder.run(buyer(weight=0.5), StrategyRun(name="pair", weight=0.5))

    assert folder.rows("SELECT symbol, provider FROM backtest_symbols") == [("AAA", "ibkr"), ("BBB", "yahoo")]


def test_a_given_initial_equity_is_used(folder: Folder) -> None:
    run_id, _ = folder.run(initial_equity=5000)

    assert folder.one("initial_equity", run_id) == 5000


@pytest.mark.parametrize(
    ("strategy", "text"),
    [
        (StrategyRun(name="nobody", symbol="AAA"), "unknown strategy nobody"),
        (StrategyRun(name="buyer"), "needs a symbol"),
        (StrategyRun(name="pair", symbol="AAA"), "names its symbols and schedule itself"),
        (StrategyRun(name="buyer", symbol="ZZZ"), "research.py download --symbols ZZZ"),
        (StrategyRun(name="buyer", symbol="AAA", parameters={"length": 5}), "no Parameters model"),
        (StrategyRun(name="tuned", symbol="AAA", parameters={"share": 2}), "share: Input should be less than"),
        (StrategyRun(name="tuned", symbol="AAA", parameters={"shares": 1}), "unknown parameters of Tuned: shares"),
    ],
)
def test_a_run_that_cannot_start_is_saved_as_failed(folder: Folder, strategy: StrategyRun, text: str) -> None:
    run_id, ended = folder.run(strategy)

    assert ended == "failed"
    assert folder.one("status", run_id) == "failed"
    assert text in folder.one("error", run_id)
    assert not any(folder.results().values())


def test_parameters_other_symbols_and_closing_reasons_are_saved(folder: Folder) -> None:
    run_id, ended = folder.run(StrategyRun(name="tuned", symbol="AAA", parameters={"share": 0.05}))

    assert ended == "finished"
    [(parameters, extra)] = folder.rows("SELECT parameters, extra_symbols FROM backtest_strategies")
    assert (json.loads(parameters), json.loads(extra)) == ({"share": 0.05, "hold": 3}, ["BBB"])
    assert folder.rows("SELECT DISTINCT exit_reason FROM backtest_trades") == [("held long enough",)]
    assert set(folder.rows("SELECT action, exit_reason FROM backtest_orders")) == {
        ("BUY", None),
        ("SELL", "held long enough"),
    }
    shares = folder.rows("SELECT MAX(quantity) FROM backtest_trades")[0][0]
    assert shares == pytest.approx(0.05 * folder.one("initial_equity", run_id) * 1.25 / 100, rel=0.1)


def test_a_missing_other_symbol_names_the_command(folder: Folder) -> None:
    shutil.rmtree(folder.root / "historical" / "STK" / "BBB")
    run_id, ended = folder.run(StrategyRun(name="tuned", symbol="AAA"))

    assert ended == "failed"
    assert "research.py download --symbols BBB" in folder.one("error", run_id)


def test_too_little_data_for_the_warm_up_fails(folder: Folder) -> None:
    folder.bars("AAA", first=date(2026, 3, 11))
    run_id, ended = folder.run()

    assert ended == "failed"
    assert "warm-up" in folder.one("error", run_id)


def test_missing_rates_name_the_command(folder: Folder) -> None:
    (next((folder.root / "historical" / "CASH").rglob("*.parquet"))).unlink()

    run_id, ended = folder.run()

    assert ended == "failed"
    assert "research.py rates" in folder.one("error", run_id)


def test_a_failing_strategy_fails_the_run(folder: Folder) -> None:
    folder.write_strategy("buyer", SINGLE.replace('price = float(data["close"].iloc[-1])', "price = 1 / 0"))

    run_id, ended = folder.run()

    assert ended == "failed"
    assert "ZeroDivisionError" in folder.one("error", run_id)


def test_an_unexpected_error_fails_the_run(folder: Folder) -> None:
    folder.write_strategy("buyer", "this is not python")

    run_id, ended = folder.run()

    assert ended == "failed"
    assert folder.one("error", run_id).startswith("ImportError: ")


def test_an_error_while_saving_leaves_no_results(folder: Folder) -> None:
    RunStore(folder.database)
    connection = sqlite3.connect(folder.database)
    with connection:
        connection.execute(
            "CREATE TRIGGER broken BEFORE INSERT ON backtest_signals BEGIN SELECT RAISE(ABORT, 'disk on fire'); END"
        )
    connection.close()

    run_id, ended = folder.run()

    assert ended == "failed"
    assert folder.one("status", run_id) == "failed"
    assert "disk on fire" in folder.one("error", run_id)
    assert not any(folder.results().values())


@pytest.mark.parametrize("calls_before_stop", [0, 3])
def test_a_stopped_run_keeps_only_its_row(folder: Folder, calls_before_stop: int) -> None:
    calls = iter(range(calls_before_stop))

    run_id, ended = folder.run(stop=lambda: next(calls, None) is None)

    assert ended == "stopped"
    assert folder.one("status", run_id) == "stopped"
    assert folder.one("finished_at", run_id) is not None
    assert (folder.one("progress_day", run_id) is None) == (calls_before_stop == 0)
    assert not any(folder.results().values())


@pytest.mark.parametrize(
    "request_values",
    [
        {"strategies": [], "start": "2026-01-02"},
        {"strategies": [{"name": "../buyer"}], "start": "2026-01-02"},
        {"strategies": [{"name": "buyer", "symbol": "a/b"}], "start": "2026-01-02"},
        {"strategies": [{"name": "buyer", "weight": 1.5}], "start": "2026-01-02"},
        {"strategies": [{"name": "buyer", "params": {}}], "start": "2026-01-02"},
        {"strategies": [{"name": "buyer"}], "start": "2026-01-02", "end": "2026-01-01"},
        {"strategies": [{"name": "buyer"}], "start": "2026-01-02", "initial_equity": 0},
    ],
)
def test_invalid_requests_are_refused(request_values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        StrategyBacktestRequest.model_validate(request_values)


def test_the_class_must_have_the_name_of_its_file(folder: Folder) -> None:
    folder.write_strategy("other", SINGLE)
    run_id, ended = folder.run(StrategyRun(name="other", symbol="AAA"))

    assert ended == "failed"
    assert "calls itself buyer, not other" in folder.one("error", run_id)


# ── Holding and cash (R80) ───────────────────────────────────────────────


def _comparison_rows(folder: Folder, run_id: str) -> int:
    return sum(
        folder.rows(f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", run_id)[0][0]  # noqa: S608
        for table in ("backtest_holding", "backtest_holding_figures")
    )


@pytest.mark.parametrize("currency", ["GBP", "USD"])
def test_holding_is_saved_from_the_stored_prices_and_rates(folder: Folder, currency: str) -> None:
    run_id, ended = folder.run(buyer(weight=0.5))
    assert ended == "finished"

    store = BacktestStore(folder.database)
    equity = store.equity(run_id, currency)
    holding = store.holding(run_id, currency)
    days = [row["day"] for row in equity[""]]
    assert [row["day"] for row in holding[""]] == [row["day"] for row in holding["buyer"]] == days
    run = store.run(run_id)
    assert run is not None
    capital = run.metrics[currency]["start_equity"]

    bars = folder.store.read("AAA", "STK", "1 day")
    pounds = folder.store.read("GBP.USD", "CASH", "1 day")
    assert bars is not None
    assert pounds is not None
    first, last = pd.Timestamp(days[0], tz="UTC"), pd.Timestamp(days[-1], tz="UTC")
    # The prices are in dollars.
    rate_first, rate_last = (1.0, 1.0) if currency == "USD" else (1 / pounds.close[first], 1 / pounds.close[last])
    shares = capital / 2 / (bars.open[first] * rate_first)
    assert holding["buyer"][-1]["value"] == pytest.approx(shares * bars.close[last] * rate_last)
    assert holding[""][-1]["value"] == pytest.approx(capital / 2 + holding["buyer"][-1]["value"])

    figures = store.holding_figures(run_id, currency)
    assert figures[""]["holding"]["total_return"] == pytest.approx(holding[""][-1]["value"] / capital - 1)
    elapsed = (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days + 1
    assert figures[""]["cash"]["total_return"] == pytest.approx(1.04 ** (elapsed / 365) - 1)
    assert figures[""]["cash"]["max_drawdown"] == 0
    assert figures[""]["cash"]["sharpe"] is None
    assert set(figures) == {"", "buyer"}


def test_a_part_of_the_period_is_measured_from_the_close_before_it(folder: Folder) -> None:
    run_id, _ = folder.run(buyer())
    store = BacktestStore(folder.database)
    held = store.holding(run_id, "GBP")[""]
    own = store.equity(run_id, "GBP")[""]
    days = [date.fromisoformat(row["day"]) for row in held]

    part = period_figures(folder.database, run_id, "GBP", days[3], days[6])
    whole = period_figures(folder.database, run_id, "GBP", days[0], days[-1])
    one_day = period_figures(folder.database, run_id, "GBP", days[0], days[0], "buyer")

    assert part is not None
    assert whole is not None
    assert one_day is not None
    assert part["holding"]["total_return"] == pytest.approx(held[6]["value"] / held[2]["value"] - 1)
    assert part["strategy"]["total_return"] == pytest.approx(own[6]["equity"] / own[2]["equity"] - 1)
    assert part["cash"]["total_return"] == pytest.approx(1.04 ** ((days[6] - days[2]).days / 365) - 1)
    stored = store.holding_figures(run_id, "GBP")[""]
    assert whole["holding"] == pytest.approx(stored["holding"])
    assert whole["cash"] == pytest.approx(stored["cash"])
    run = store.run(run_id)
    assert run is not None
    assert whole["strategy"]["total_return"] == pytest.approx(run.metrics["GBP"]["total_return"])
    assert whole["strategy"]["sharpe"] == pytest.approx(run.metrics["GBP"]["sharpe"])
    assert one_day["holding"]["sharpe"] is None
    with pytest.raises(ValueError, match="no day from"):
        period_figures(folder.database, run_id, "GBP", date(2030, 1, 1), date(2030, 2, 1))
    assert period_figures(folder.database, "0" * 12, "GBP", days[0], days[-1]) is None


def test_a_run_without_the_tables_has_no_comparison(folder: Folder) -> None:
    run_id, _ = folder.run(buyer())
    connection = sqlite3.connect(folder.database)
    with connection:
        connection.execute("DROP TABLE backtest_holding")
        connection.execute("DROP TABLE backtest_holding_figures")
    connection.close()

    store = BacktestStore(folder.database)
    assert store.holding(run_id, "GBP") == {}
    assert store.holding_figures(run_id, "GBP") == {}
    assert period_figures(folder.database, run_id, "GBP", date(2026, 2, 2), date(2026, 3, 2)) is None
    assert repeat_run(run_id, "buyer", folder.settings()) is None
    assert store.holding(run_id, "GBP") == {}


def test_a_repeated_run_does_not_compare_holding(folder: Folder) -> None:
    run_id, _ = folder.run(buyer())
    connection = sqlite3.connect(folder.database)
    with connection:
        connection.execute("UPDATE backtest_holding SET value = value * 2")
    connection.close()

    assert repeat_run(run_id, "buyer", folder.settings()) is None


def test_an_error_while_saving_holding_leaves_no_results(folder: Folder) -> None:
    RunStore(folder.database)
    connection = sqlite3.connect(folder.database)
    with connection:
        connection.execute(
            "CREATE TRIGGER broken BEFORE INSERT ON backtest_holding BEGIN SELECT RAISE(ABORT, 'disk on fire'); END"
        )
    connection.close()

    _, ended = folder.run()

    assert ended == "failed"
    assert not any(folder.results().values())


def test_a_replay_of_a_release_saves_no_comparison(folder: Folder) -> None:
    source = (folder.implementations / "buyer.py").read_text(encoding="utf-8")
    release: Any = SimpleNamespace(
        name="buyer", release_id="release-1", form=form_of(buyer(), source, folder.settings())
    )
    terms = DayTerms(Decimal(10000), Decimal(10000), Decimal(20000))
    past = TradedPast(start=date(2026, 2, 2), terms={date(2026, 2, 2): terms})
    events: list[RunEvent] = []

    run_id = replay_release(release, past, folder.settings(), on_event=events.append, stop_requested=lambda: False)

    assert events[-1].kind == "finished", events[-1].text
    assert _comparison_rows(folder, run_id) == 0


# ── Two markets ──────────────────────────────────────────────────────────────


def london_buyer(folder: Folder, first: date = FIRST_BAR) -> StrategyRun:
    """Like ``buyer``, on a fund that is listed in London."""
    folder.listings["LDN"] = {"primary_exchange": "LSEETF", "currency": "USD", "market": "LONDON"}
    folder.write_strategy("london", SINGLE.replace('"buyer"', '"london"'))
    folder.bars("LDN", first=first, market=LONDON)
    return StrategyRun(name="london", symbol="LDN", weight=0.5)


def test_a_run_over_two_markets_counts_each_day_once(folder: Folder, monkeypatch: pytest.MonkeyPatch) -> None:
    """New York was closed on 16 February and London open."""
    monkeypatch.setattr(strategy_runs, "_PROGRESS_SECONDS", 0.0)
    run_id, ended = folder.run(buyer(weight=0.5), london_buyer(folder))

    assert ended == "finished"
    us = [day.isoformat() for day in sessions_of(US, date(2026, 2, 2), date(2026, 3, 13))]
    london = [day.isoformat() for day in sessions_of(LONDON, date(2026, 2, 2), date(2026, 3, 13))]
    days = sorted({*us, *london})
    assert "2026-02-16" not in us
    assert [event.day.isoformat() for event in folder.events if event.day] == days
    assert folder.events[-2].share == 1.0
    assert folder.one("notices", run_id) == "[]"
    by_day = "SELECT day FROM backtest_equity WHERE strategy = '' AND currency = 'GBP' ORDER BY day"
    assert [row[0] for row in folder.rows(by_day)] == days
    signals = "SELECT day FROM backtest_signals WHERE strategy = ? ORDER BY day"
    assert [row[0] for row in folder.rows(signals, "buyer")] == us
    assert [row[0] for row in folder.rows(signals, "london")] == london
    assert folder.rows("SELECT COUNT(*) FROM backtest_findings") == [(0,)]
    assert repeat_run(run_id, "london", folder.settings()) is None


def test_the_warm_up_counts_the_sessions_of_the_market(folder: Folder) -> None:
    """Five bars of the London fund from 11 February on are there on 18 February."""
    run_id, ended = folder.run(buyer(weight=0.5), london_buyer(folder, first=date(2026, 2, 11)))

    assert ended == "finished"
    assert folder.one("first_day", run_id) == "2026-02-18"


def test_a_strategy_may_read_a_symbol_of_another_market(folder: Folder) -> None:
    """Only the days of the market in which it trades count."""
    london_buyer(folder)
    same_close = 'self.other_bars["BBB"].index[-1] == data.index[-1]'
    assert same_close in TUNED
    source = TUNED.replace(same_close, 'len(self.other_bars["LDN"])').replace('["BBB"]', '["LDN"]')
    folder.write_strategy("tuned", source)

    run_id, ended = folder.run(StrategyRun(name="tuned", symbol="AAA"))

    assert ended == "finished", folder.one("error", run_id)
    days = "SELECT DISTINCT day FROM backtest_equity WHERE run_id = ? ORDER BY day"
    assert [row[0] for row in folder.rows(days, run_id)] == [
        day.isoformat() for day in sessions_of(US, date(2026, 2, 2), date(2026, 3, 13))
    ]
    assert repeat_run(run_id, "tuned", folder.settings()) is None


def test_a_strategy_that_trades_in_two_markets_fails_the_run(folder: Folder) -> None:
    london_buyer(folder)
    folder.write_strategy("pair", UNIVERSE.replace('"BBB"', '"LDN"'))

    run_id, ended = folder.run(StrategyRun(name="pair"))

    assert ended == "failed"
    assert "trades symbols from London and New York" in folder.one("error", run_id)


# ── Entries that wait for a level ────────────────────────────────────────────


def stop_buyer(folder: Folder, level: float) -> None:
    """Like ``buyer``, but it buys only once the price has risen to *level* times the last close."""
    source = SINGLE.replace("side = 1 if len(data) % 7 < 4 else -1", "side = 1").replace(
        '"take_profit_price": price * (1 + 0.05 * side)',
        f'"take_profit_price": price * 1.2, "entry_stop_price": price * {level}',
    )
    folder.write_strategy("buyer", source)


def risk_of(folder: Folder, **risk: Any) -> SystemConfig:
    values = folder.settings().model_dump(mode="json")
    values["risk"] |= risk
    return SystemConfig.model_validate(values)


def test_an_old_database_gets_the_column_for_the_entry_stop(folder: Folder) -> None:
    RunStore(folder.database)
    connection = sqlite3.connect(folder.database)
    with connection:
        connection.execute("ALTER TABLE backtest_orders DROP COLUMN entry_stop_price")
    connection.close()
    stop_buyer(folder, 1.05)

    RunStore(folder.database)
    RunStore(folder.database)  # opening it again changes nothing
    run_id, ended = folder.run()

    assert ended == "finished"
    rows = folder.rows("SELECT entry_stop_price, fill_price FROM backtest_orders WHERE run_id = ?", run_id)
    assert all(level is not None for level, _fill in rows)
    assert any(fill is not None for _level, fill in rows)


@pytest.mark.parametrize("limit_pct", [3.0, None])
def test_a_stop_limit_that_changes_no_fill_is_no_difference(folder: Folder, limit_pct: float | None) -> None:
    """No open is 5% above the last close, so no limit is ever needed."""
    stop_buyer(folder, 1.05)
    run_id, ended = folder.run()
    assert ended == "finished"
    assert folder.rows("SELECT 1 FROM backtest_orders WHERE filled_quantity > 0")

    assert repeat_run(run_id, "buyer", risk_of(folder, entry_stop_limit_pct=limit_pct)) is None


@pytest.mark.parametrize("limit_pct", [10.0, None])
def test_a_stop_limit_that_changes_a_fill_is_found(folder: Folder, limit_pct: float | None) -> None:
    """The first open is beyond 2% above the level: it fills at the limit, and with a wider one at the open."""
    stop_buyer(folder, 0.97)
    run_id, ended = folder.run()
    assert ended == "finished"

    difference = repeat_run(run_id, "buyer", risk_of(folder, entry_stop_limit_pct=limit_pct))

    assert difference is not None
    assert "fill_price" in difference
