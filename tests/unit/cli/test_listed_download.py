"""``download``, ``update``, ``sweep --auto-download`` and ``ingest`` for symbols with a listing."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from src.cli.research.commands import _auto_download_for_sweep, _build_parser, _cmd_download, _cmd_ingest, _cmd_update
from src.core.config import SystemConfig
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import provider_root


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


BAR_DAY = datetime(2026, 1, 5, tzinfo=UTC)


class FakeTws:
    """Stands in for ``ResearchClient`` and keeps the contracts that it is asked about."""

    history: list[Any]
    details: list[Any]

    def __init__(self, **_: object) -> None:
        pass

    def connect(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def fetch_historical_data(self, contract: Any, **_: object) -> list[dict[str, object]]:
        FakeTws.history.append(contract)
        bar = {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10.0}
        return [{"timestamp": BAR_DAY, **bar}]

    def fetch_contract_details(self, contract: Any) -> list[object]:
        FakeTws.details.append(contract)
        return [MagicMock(tradingHours="", liquidHours="", timeZoneId="MET")]


@pytest.fixture(autouse=True)
def tws() -> Iterator[type[FakeTws]]:
    FakeTws.history, FakeTws.details = [], []
    with (
        patch("src.data.research_client.ResearchClient", FakeTws),
        patch("src.data.historical.downloader.time.sleep"),
    ):
        yield FakeTws


@pytest.fixture
def config(tmp_path: Path) -> SystemConfig:
    listings = {
        "CSPX": {"primary_exchange": "LSEETF", "currency": "USD", "market": "LONDON"},
        "VUAG": {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"},
    }
    return SystemConfig.model_validate(
        {
            "execution": {"listings": listings},
            "storage": {"historical_data_path": str(tmp_path)},
        }
    )


def command(*argv: str) -> Any:
    return _build_parser().parse_args(list(argv))


def download(config: SystemConfig, symbols: str, *options: str) -> int:
    args = command("download", "--symbols", symbols, "--start", "20260101", "--end", "20260110", *options)
    return _cmd_download(args, config)


def asked(contracts: list[Any]) -> list[tuple[str, str, str, str]]:
    return [(c.symbol, c.exchange, c.primaryExchange, c.currency) for c in contracts]


def stored(config: SystemConfig, root: Path | None = None) -> list[tuple[str, str, str]]:
    metadata = MetadataIndex((root or _root(config)) / "metadata.sqlite")
    try:
        return [(row["symbol"], row["exchange"], row["currency"]) for row in metadata.list_tracked_contracts()]
    finally:
        metadata.close()


def _root(config: SystemConfig) -> Path:
    from pathlib import Path

    return Path(config.storage.historical_data_path).resolve()


def test_the_listing_is_all_that_a_download_needs(config: SystemConfig, tws: type[FakeTws]) -> None:
    assert download(config, "CSPX,VUAG,AAPL") == 0

    expected = [
        ("CSPX", "SMART", "LSEETF", "USD"),
        ("VUAG", "SMART", "LSEETF", "GBP"),
        ("AAPL", "SMART", "SMART", "USD"),  # as before
    ]
    assert asked(tws.history) == expected
    # The request for the trading hours needs the listing exchange too. A US stock is asked for as before.
    assert asked(tws.details) == [*expected[:2], ("AAPL", "SMART", "", "USD")]
    assert stored(config) == [("AAPL", "SMART", "USD"), ("CSPX", "SMART", "USD"), ("VUAG", "SMART", "GBP")]


def test_options_that_agree_with_the_listing_are_taken(config: SystemConfig, tws: type[FakeTws]) -> None:
    assert download(config, "VUAG", "--exchange", "LSEETF", "--currency", "GBP") == 0
    assert asked(tws.history) == [("VUAG", "SMART", "LSEETF", "GBP")]


@pytest.mark.parametrize(
    "options",
    [["--currency", "USD"], ["--exchange", "NYSE"]],
    ids=["currency-that-equals-the-default", "another-exchange"],
)
def test_options_that_contradict_the_listing_are_refused(
    config: SystemConfig, tws: type[FakeTws], options: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        assert download(config, "AAPL,VUAG", *options) == 1
    assert f"{' '.join(options)} contradicts execution.listings" in caplog.text
    assert "VUAG is listed on LSEETF in GBP" in caplog.text
    assert tws.history == []


def test_a_symbol_without_a_listing_takes_the_options(config: SystemConfig, tws: type[FakeTws]) -> None:
    assert download(config, "SAP", "--exchange", "IBIS", "--currency", "EUR") == 0
    assert asked(tws.history) == [("SAP", "IBIS", "IBIS", "EUR")]


@pytest.mark.parametrize("record", [True, False], ids=["with-a-record", "bars-without-a-record"])
def test_bars_of_another_currency_are_not_mixed_in(
    config: SystemConfig, tws: type[FakeTws], record: bool, caplog: pytest.LogCaptureFixture
) -> None:
    unlisted = SystemConfig.model_validate({"storage": config.storage.model_dump()})
    assert download(unlisted, "VUAG") == 0  # in USD, before VUAG had its listing
    if not record:
        (_root(config) / "metadata.sqlite").unlink()
    store = ParquetStore(_root(config))
    before = store.read("VUAG", "STK", "1 day")
    tws.history.clear()

    with caplog.at_level(logging.WARNING):
        download(config, "VUAG")

    assert "VUAG already has 1 day bars in USD, and the new ones are in GBP" in caplog.text
    assert tws.history == []
    assert store.read("VUAG", "STK", "1 day").equals(before)
    assert stored(config) == ([("VUAG", "SMART", "USD")] if record else [])


def test_update_asks_for_the_listing_again(config: SystemConfig, tws: type[FakeTws]) -> None:
    assert download(config, "VUAG") == 0
    tws.history.clear()

    assert _cmd_update(command("update"), config) == 0

    assert asked(tws.history)
    assert set(asked(tws.history)) == {("VUAG", "SMART", "LSEETF", "GBP")}
    assert stored(config) == [("VUAG", "SMART", "GBP")]


def test_the_download_before_a_sweep_uses_the_listing(config: SystemConfig, tws: type[FakeTws]) -> None:
    end = BAR_DAY + timedelta(days=5)
    _auto_download_for_sweep(["VUAG"], "STK", "1 day", BAR_DAY, end, config)
    assert asked(tws.history) == [("VUAG", "SMART", "LSEETF", "GBP")]


def ingest(config: SystemConfig, tmp_path: Path, *options: str) -> int:
    file = tmp_path / "vuag.csv"
    file.write_text("timestamp,open,high,low,close,volume\n2026-01-06T00:00:00Z,100,101,99,100,10\n")
    args = command(
        "ingest",
        "--file",
        str(file),
        "--symbol",
        "VUAG",
        "--bar-size",
        "1 day",
        "--skip-normalize",
        "--provider",
        "yahoo",
        *options,
    )
    return _cmd_ingest(args, config)


def test_an_import_is_stored_in_the_currency_of_the_listing(config: SystemConfig, tmp_path: Path) -> None:
    assert ingest(config, tmp_path, "--currency", "USD") == 1
    assert ingest(config, tmp_path) == 0
    assert stored(config, provider_root(_root(config), "yahoo")) == [("VUAG", "SMART", "GBP")]


def test_an_import_in_another_currency_than_the_stored_bars_is_refused(
    config: SystemConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    unlisted = SystemConfig.model_validate({"storage": config.storage.model_dump()})
    assert ingest(unlisted, tmp_path, "--currency", "EUR") == 0
    with caplog.at_level(logging.ERROR):
        assert ingest(config, tmp_path, "--merge") == 1
    assert "VUAG is already stored with prices in EUR, not GBP" in caplog.text
