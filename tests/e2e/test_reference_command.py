"""``research.py reference`` on a run that ``research.py strategy-backtest`` saved (R12)."""

from __future__ import annotations

import json
import logging
import shutil
import sys
from typing import TYPE_CHECKING, Any

import pandas as pd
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
    made.rates()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(made.settings().model_dump(mode="json", include={"storage"})))
    monkeypatch.setattr(strategy_backtest_commands, "_IMPLEMENTATIONS", made.implementations)
    monkeypatch.delenv("DEV_MODE", raising=False)
    return made


def research(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *arguments: str
) -> tuple[int, list[dict[str, Any]]]:
    config = str(folder.root / "config.yaml")
    monkeypatch.setattr(sys, "argv", ["research.py", f"--config={config}", *arguments])
    capsys.readouterr()
    with pytest.raises(SystemExit) as stopped:
        main()
    assert isinstance(stopped.value.code, int)
    return stopped.value.code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_a_reference_run_is_the_same_until_a_price_changes(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def command(*arguments: str) -> tuple[int, list[dict[str, Any]]]:
        return research(folder, monkeypatch, capsys, *arguments)

    code, seen = command("strategy-backtest", "--strategy", "buyer", "--symbol", "AAA", "--start", "20260202", "--json")
    assert code == 0
    run_id = seen[-1]["run_id"]

    code, [added] = command("reference", "add", run_id, "--note", "as it should be")
    assert (code, added["ok"], added["reference"]["note"]) == (0, True, "as it should be")

    code, seen = command("reference", "check")
    assert code == 0
    assert [event["kind"] for event in seen] == ["started", "progress", "finished"]
    assert seen[1]["result"]["outcome"] == "same"

    code, [shown] = command("runs", "show", run_id)
    trade = shown["trades"][0]
    bars = folder.store.read("AAA", "STK", "1 day")
    assert bars is not None
    bars.loc[pd.Timestamp(trade["entry_day"], tz="UTC"), "open"] += 0.25
    shutil.rmtree(folder.root / "historical" / "STK" / "AAA")
    folder.store.write(bars, "AAA", "STK", "1 day")

    code, seen = command("reference", "check", run_id)
    assert code == 1
    assert [event["kind"] for event in seen] == ["started", "progress", "failed"]
    result = seen[1]["result"]
    assert result["outcome"] == "differs"
    assert result["changed_prices"] == ["AAA"]
    assert result["causes"][0] == "The stored prices of AAA have changed since the run."
    names = [item["name"] for item in result["trades"]["different"][0]["differences"]]
    assert "Entry price" in names

    code, [listed] = command("reference", "list")
    assert listed["references"][0]["result"]["outcome"] == "differs"
    code, [removed] = command("reference", "remove", run_id)
    assert (code, removed) == (0, {"ok": True, "removed": run_id})
