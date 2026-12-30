"""``research.py strategy-backtest`` on a stored data folder, and the rows that it saves."""

from __future__ import annotations

import json
import logging
import signal
import sys
from typing import TYPE_CHECKING, Any

import pytest
import time_machine
import yaml

from src.cli.research import strategy_backtest_commands
from src.cli.research.commands import main
from tests.unit.backtest.test_strategy_runs import TODAY, Folder


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated() -> Iterator[None]:
    """A fixed day, and the log handlers of before, which ``main()`` replaces."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    with time_machine.travel(TODAY, tick=False):
        yield
    for handler in root.handlers[:]:
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.handlers, root.level = handlers, level


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Folder:
    made = Folder(tmp_path)
    made.bars("AAA")
    made.bars("BBB")
    made.rates()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(made.settings().model_dump(mode="json", include={"storage"})))
    monkeypatch.setattr(strategy_backtest_commands, "_IMPLEMENTATIONS", made.implementations)
    monkeypatch.delenv("DEV_MODE", raising=False)
    return made


def command(folder: Folder, monkeypatch: pytest.MonkeyPatch, *arguments: str) -> int:
    config = str(folder.root / "config.yaml")
    monkeypatch.setattr(sys, "argv", ["research.py", "strategy-backtest", *arguments, "--config", config])
    with pytest.raises(SystemExit) as stopped:
        main()
    assert isinstance(stopped.value.code, int)
    return stopped.value.code


def events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


SINGLE = ("--strategy", "buyer", "--symbol", "aaa", "--start", "20260202")


def test_a_run_from_options_reports_json_lines_and_saves(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = signal.getsignal(signal.SIGINT)

    assert command(folder, monkeypatch, *SINGLE, "--end", "20260227", "--label", "x", "--json") == 0

    seen = events(capsys)
    assert [event["kind"] for event in seen] == ["started", "progress", "finished"]
    assert seen[1]["day"] == "2026-02-02"
    assert 0 < seen[1]["share"] <= 1
    assert folder.rows("SELECT run_id, status, label, last_day FROM backtest_runs") == [
        (seen[0]["run_id"], "finished", "x", "2026-02-27")
    ]
    assert folder.rows("SELECT COUNT(*) FROM backtest_trades")[0][0] > 0
    assert signal.getsignal(signal.SIGINT) is before
    assert (folder.root / "logs" / "research.jsonl").exists()


def test_a_run_of_several_strategies_from_a_request_file(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    request = folder.root / "request.json"
    strategies = [{"name": "buyer", "symbol": "AAA", "weight": 0.5}, {"name": "pair", "weight": 0.5}]
    request.write_text(json.dumps({"strategies": strategies, "start": "2026-02-02"}))

    assert command(folder, monkeypatch, "--request", str(request)) == 0

    assert "finished" in capsys.readouterr().out.splitlines()[-1]
    assert folder.rows("SELECT DISTINCT strategy FROM backtest_equity") == [("",), ("buyer",), ("pair",)]


@pytest.mark.parametrize("from_file", [False, True])
def test_parameters_come_from_the_command_or_a_file(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, from_file: bool
) -> None:
    given = json.dumps({"hold": 2})
    if from_file:
        path = folder.root / "parameters.json"
        path.write_text(given)
        given = str(path)

    options = ("--strategy", "tuned", "--symbol", "AAA", "--start", "20260202", "--params", given)
    assert command(folder, monkeypatch, *options) == 0

    [(saved,)] = folder.rows("SELECT parameters FROM backtest_strategies")
    assert json.loads(saved) == {"share": 0.5, "hold": 2}


def test_a_failed_run_exits_with_1(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command(folder, monkeypatch, "--strategy", "nobody", "--start", "20260202", "--json") == 1

    assert events(capsys)[-1]["kind"] == "failed"
    assert folder.rows("SELECT status FROM backtest_runs") == [("failed",)]


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        (("--strategy", "buyer"), "--start is required"),
        (("--strategy", "buyer", "--start", "2026-02-02"), "YYYYMMDD"),
        (("--strategy", "Buyer!", "--start", "20260202"), "not a valid strategy name"),
        (("--request", "missing.json"), "missing.json"),
        ((*SINGLE, "--params", "missing.json"), "missing.json"),
        ((*SINGLE, "--params", "{'hold': 2}"), "property name"),
        (("--request", "missing.json", "--symbol", "AAA"), "cannot be combined with --symbol"),
    ],
)
def test_an_invalid_request_saves_no_run(
    folder: Folder,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: tuple[str, ...],
    text: str,
) -> None:
    assert command(folder, monkeypatch, *arguments, "--json") == 1

    [event] = events(capsys)
    assert event["kind"] == "failed"
    assert text in event["text"]
    assert not folder.database.exists()


def test_a_database_that_cannot_be_written_exits_with_1(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder.database.mkdir(parents=True)

    assert command(folder, monkeypatch, *SINGLE) == 1

    assert capsys.readouterr().out.startswith("failed: ")


@pytest.mark.parametrize("presses", [1, 2])
def test_ctrl_c_stops_the_run_and_leaves_one_stopped_row(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], presses: int
) -> None:
    press = "import signal\n" + "".join("        signal.raise_signal(signal.SIGINT)\n" for _ in range(presses))
    source = (folder.implementations / "buyer.py").read_text()
    pressing = source.replace('        price = float(data["close"].iloc[-1])', f"        {press}        price = 1.0")
    (folder.implementations / "buyer.py").write_text(pressing)
    before = signal.getsignal(signal.SIGINT)

    assert command(folder, monkeypatch, *SINGLE, "--json") == 3

    assert events(capsys)[-1]["kind"] == "stopped"
    [(status, progress)] = folder.rows("SELECT status, progress_day FROM backtest_runs")
    assert (status, progress) == ("stopped", "2026-02-02")
    assert not any(folder.results().values())
    assert signal.getsignal(signal.SIGINT) is before
