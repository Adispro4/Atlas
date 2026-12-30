"""``research.py ingest`` and ``research.py compare-providers`` through ``main()``."""

from __future__ import annotations

import json
import logging
import sys
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest
import yaml

from src.cli.research.commands import main
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The log handlers of before, which ``main()`` replaces."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    monkeypatch.delenv("DEV_MODE", raising=False)
    yield
    for handler in root.handlers[:]:
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.handlers, root.level = handlers, level


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    storage = {"historical_data_path": str(tmp_path / "historical"), "log_dir": str(tmp_path / "logs")}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"storage": storage}))
    (tmp_path / "prices.csv").write_text(
        "Date,Open,High,Low,Close,Volume\n2024-01-02,100,110,90,105,1000\n2024-01-03,105,112,101,108,1100\n"
    )
    index = pd.to_datetime(["2024-01-02", "2024-01-03"], utc=True).rename("timestamp")
    bars = pd.DataFrame({name: [105.0, 107.0] for name in ("open", "high", "low", "close")}, index=index)
    bars["volume"] = 1.0
    ParquetStore(tmp_path / "historical").write(bars, "SPY", "STK", "1 day")
    return tmp_path


def command(folder: Path, monkeypatch: pytest.MonkeyPatch, *arguments: str) -> int:
    config = str(folder / "config.yaml")
    monkeypatch.setattr(sys, "argv", ["research.py", *arguments, "--config", config])
    with pytest.raises(SystemExit) as stopped:
        main()
    assert isinstance(stopped.value.code, int)
    return stopped.value.code


def answer(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    values: dict[str, Any] = json.loads(capsys.readouterr().out)
    return values


def ingest(folder: Path, *extra: str) -> list[str]:
    return ["ingest", "--file", str(folder / "prices.csv"), "--symbol", "SPY", "--bar-size", "1 day", *extra]


YAHOO = ("--provider", "yahoo", "--currency", "USD")


def test_preview_then_import_then_compare(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    provider = folder / "historical" / "providers" / "yahoo"

    assert command(folder, monkeypatch, *ingest(folder, *YAHOO, "--preview", "--json")) == 0
    preview = answer(capsys)
    assert (preview["ok"], preview["bars"], preview["problems"]) == (True, 2, [])
    assert not provider.exists()

    assert command(folder, monkeypatch, *ingest(folder, *YAHOO, "--json")) == 0
    result = answer(capsys)
    assert (result["ok"], result["rows_imported"]) == (True, 2)
    assert (provider / "metadata.sqlite").exists()

    assert command(folder, monkeypatch, "compare-providers", "--symbol", "SPY", "--with", "yahoo", "--json") == 0
    compared = answer(capsys)
    assert (compared["ok"], compared["first"], compared["second"], compared["shared"]) == (True, "ibkr", "yahoo", 2)
    assert compared["largest_difference"] == pytest.approx(1 / 107)


def test_text_answers(folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert command(folder, monkeypatch, *ingest(folder, *YAHOO)) == 0
    assert "Imported 2 bars" in capsys.readouterr().out

    assert command(folder, monkeypatch, *ingest(folder, *YAHOO, "--preview")) == 1
    assert "Problem: Data already exists" in capsys.readouterr().out

    assert command(folder, monkeypatch, "compare-providers", "--symbol", "SPY", "--with", "yahoo") == 0
    assert "In both: 2 bars" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (("--currency", "USD"), "--provider"),
        (("--provider", "yahoo"), "--currency"),
        (("--provider", "Ya hoo", "--currency", "USD"), "Invalid ingest configuration"),
        ((*YAHOO, "--split", "2024-01-03"), "not a split"),
        ((*YAHOO, "--splits", "no_such_file.csv"), "No such file"),
    ],
)
def test_a_refusal_answers_in_json(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
    message: str,
) -> None:
    assert command(folder, monkeypatch, *ingest(folder, *extra, "--json")) == 1

    values = answer(capsys)
    assert values["ok"] is False
    assert message in json.dumps(values)
    assert not (folder / "historical" / "providers").exists()


def test_splits_file_and_option(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (folder / "splits.csv").write_text("date, ratio\n2024-01-03, 2\n")

    arguments = ingest(folder, *YAHOO, "--splits", str(folder / "splits.csv"), "--preview", "--json")
    assert command(folder, monkeypatch, *arguments) == 0

    assert answer(capsys)["first_bars"][0]["close"] == 52.5


def test_compare_without_prices(
    folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command(folder, monkeypatch, "compare-providers", "--symbol", "SPY", "--with", "yahoo", "--json") == 1

    assert "no prices of provider" in answer(capsys)["problems"][0]
