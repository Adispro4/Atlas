"""Import of price files by provider (R88, R89): the layouts of real providers, and every fault that stops it."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import date
from typing import TYPE_CHECKING, Any

import pandas as pd
import pytest

from src.core.config import DataConfig
from src.data.historical.importing import import_file, inspect_file
from src.data.historical.ingest import IngestConfig, IngestResult
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import check_provider, list_providers, provider_root


if TYPE_CHECKING:
    from pathlib import Path


HEADER = "Date,Open,High,Low,Close,Volume\n"
TWO_DAYS = HEADER + "2024-01-02,100,110,90,105,1000\n2024-01-03,105,112,101,108,1100\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "historical"
    folder.mkdir()
    return folder


def write(tmp_path: Path, text: str, name: str = "prices.csv") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def options(file: Path, **changes: Any) -> IngestConfig:
    values: dict[str, Any] = {"symbol": "SPY", "bar_size": "1 day", "provider": "yahoo", "currency": "USD"}
    return IngestConfig(file_path=file, **{**values, **changes})


def imported(root: Path, file: Path, **changes: Any) -> IngestResult:
    result = import_file(options(file, **changes), root, DataConfig())
    assert result.success, result.error_message
    return result


def stored(root: Path, provider: str = "yahoo", symbol: str = "SPY", bar_size: str = "1 day") -> pd.DataFrame:
    bars = ParquetStore(provider_root(root, provider)).read(symbol, "STK", bar_size)
    assert bars is not None
    return bars


def ibkr_bars(root: Path, closes: list[float], start: str = "2024-01-02") -> pd.DataFrame:
    index = pd.bdate_range(start, periods=len(closes), tz="UTC", name="timestamp")
    bars = pd.DataFrame(dict.fromkeys(("open", "high", "low", "close"), closes), index=index, dtype="float64")
    bars["volume"] = 1000.0
    ParquetStore(root).write(bars, "SPY", "STK", "1 day")
    return bars


def snapshot(folder: Path) -> dict[str, str]:
    return {
        str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "folder"
        for path in folder.rglob("*")
    }


def refused(root: Path, file: Path, message: str, **changes: Any) -> IngestResult:
    """The import stops with *message*, and nothing in the data folder changes."""
    before = snapshot(root)
    preview = inspect_file(options(file, **changes), root, DataConfig())
    result = import_file(options(file, **changes), root, DataConfig())
    assert snapshot(root) == before
    assert not result.success
    assert preview.problems
    assert message in " ".join(preview.problems), preview.problems
    assert result.error_message is not None
    assert message in result.error_message
    return result


# ── Layouts of providers ─────────────────────────────────────────────────


def databento(tmp_path: Path, rows: list[tuple[str, int | float, str]], name: str = "db.csv") -> Path:
    """Databento's OHLCV CSV. Each row is time, a base price and the symbol."""
    lines = ["ts_event,rtype,publisher_id,instrument_id,open,high,low,close,volume,symbol"]
    for stamp, price, symbol in rows:
        unit = price // 100 if isinstance(price, int) else price / 100
        lines.append(
            f"{stamp},35,1,{len(symbol)},{price},{price + unit},{price - unit},{price},500,{symbol}",
        )
    return write(tmp_path, "\n".join(lines) + "\n", name)


@pytest.mark.parametrize(
    "stamps",
    [
        ("2024-01-02T00:00:00.000000000Z", "2024-01-03T00:00:00.000000000Z"),
        ("1704153600000000000", "1704240000000000000"),
    ],
)
def test_databento_raw_prices_count_in_billionths(tmp_path: Path, root: Path, stamps: tuple[str, str]) -> None:
    file = databento(tmp_path, [(stamps[0], 470_000_000_000, "SPY"), (stamps[1], 472_000_000_000, "SPY")])

    result = imported(root, file, preset="databento", provider=None, official_daily=True)

    bars = stored(root, "databento")
    assert list(bars.index) == list(pd.to_datetime(["2024-01-02", "2024-01-03"], utc=True))
    assert list(bars["close"]) == [470.0, 472.0]
    assert bars["high"].iloc[0] == pytest.approx(474.7)
    assert result.preview is not None
    assert "billionths" not in " ".join(result.preview.problems)
    assert any("1,000,000,000" in text for text in result.preview.adjustments)


def test_databento_pretty_prices(tmp_path: Path, root: Path) -> None:
    file = databento(tmp_path, [("2024-01-02T00:00:00Z", 470.5, "SPY")])

    imported(root, file, preset="databento", provider=None, official_daily=True)

    assert list(stored(root, "databento")["close"]) == [470.5]


def test_databento_bars_cut_at_midnight_need_the_official_flag(tmp_path: Path, root: Path) -> None:
    file = databento(tmp_path, [("2024-01-02T00:00:00Z", 470.5, "SPY")])

    refused(root, file, "cut at midnight UTC", preset="databento", provider=None)


def test_databento_intraday_nanoseconds(tmp_path: Path, root: Path) -> None:
    file = databento(tmp_path, [("1704205800000000000", 470.5, "SPY")])

    imported(root, file, preset="databento", provider=None, bar_size="5 mins")

    assert list(stored(root, "databento", bar_size="5 mins").index) == [pd.Timestamp("2024-01-02 14:30", tz="UTC")]


def test_billionths_are_not_guessed_without_the_preset(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, HEADER + "2024-01-02,470000000000,471000000000,469000000000,470000000000,5\n")

    refused(root, file, "--preset databento")


def test_databento_undefined_price_is_a_bad_price(tmp_path: Path, root: Path) -> None:
    good = 470_000_000_000
    file = write(
        tmp_path,
        "ts_event,open,high,low,close,volume,symbol\n"
        f"2024-01-02T00:00:00Z,{good},{good},{good},{good},5,SPY\n"
        f"2024-01-03T00:00:00Z,{good},9223372036854775807,{good},{good},5,SPY\n",
    )

    refused(root, file, "line 3: high", preset="databento", provider=None, official_daily=True)


def test_several_symbols_need_a_choice(tmp_path: Path, root: Path) -> None:
    day = "2024-01-02T00:00:00Z"
    file = databento(tmp_path, [(day, 470.0, "SPY"), (day, 400.0, "QQQQ")])
    changes: dict[str, Any] = {"preset": "databento", "provider": None, "official_daily": True}

    refused(root, file, "2 symbols: QQQQ, SPY", **changes)
    refused(root, file, "no symbol 'IWM'", file_symbol="IWM", **changes)
    imported(root, file, file_symbol="SPY", **changes)

    assert list(stored(root, "databento")["close"]) == [470.0]


def test_one_symbol_that_differs_from_the_target_is_only_reported(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, "symbol,date,open,high,low,close,volume\nIVV,2024-01-02,1,2,1,2,5\n")

    result = imported(root, file)

    assert any("'IVV'" in text for text in result.warnings)


def test_yahoo_adjusted_close_adjusts_the_whole_bar(tmp_path: Path, root: Path) -> None:
    file = write(
        tmp_path,
        "Date,Open,High,Low,Close,Adj Close,Volume\n"
        "2024-01-02,100,110,90,100,50,1000\n"
        "2024-01-03,200,201,199,200,200,900\n",
    )

    result = imported(root, file)

    first, second = stored(root).to_dict("records")
    assert first == {"open": 50.0, "high": 55.0, "low": 45.0, "close": 50.0, "volume": 1000.0}
    assert second == {"open": 200.0, "high": 201.0, "low": 199.0, "close": 200.0, "volume": 900.0}
    assert result.preview is not None
    assert result.preview.adjustments == ["adjusted for splits and dividends by the file"]


def test_adjusted_close_keeps_a_high_equal_to_the_close(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, "Date,Open,High,Low,Close,Adj Close,Volume\n2024-01-02,3,7,3,7,0.7,1\n")

    imported(root, file)

    assert stored(root)["high"].iloc[0] == stored(root)["close"].iloc[0] == 0.7


@pytest.mark.parametrize(
    "text",
    [
        HEADER + "2024-01-02,100,110,90,105,1000\n2024-01-03,105,112,101,108,1100\n",
        "<TICKER>,<PER>,<DATE>,<TIME>,<OPEN>,<HIGH>,<LOW>,<CLOSE>,<VOL>,<OPENINT>\n"
        "SPY.US,D,20240102,000000,100,110,90,105,1000,0\n"
        "SPY.US,D,20240103,000000,105,112,101,108,1100,0\n",
    ],
)
def test_both_stooq_layouts(tmp_path: Path, root: Path, text: str) -> None:
    imported(root, write(tmp_path, text), provider="stooq")

    bars = stored(root, "stooq")
    assert list(bars.index) == list(pd.to_datetime(["2024-01-02", "2024-01-03"], utc=True))
    assert list(bars["close"]) == [105.0, 108.0]


def test_stooq_intraday_joins_date_and_time(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, "<DATE>,<TIME>,<OPEN>,<HIGH>,<LOW>,<CLOSE>,<VOL>\n20240102,093000,1,2,1,2,5\n")

    imported(root, file, bar_size="5 mins", timezone="America/New_York")

    assert list(stored(root, bar_size="5 mins").index) == [pd.Timestamp("2024-01-02 14:30", tz="UTC")]


EUROPEAN = (
    "Date;Open;High;Low;Close;Volume\n"
    "02/01/2024;1.100,5;1.110,25;1.090,0;1.105,75;1.000\n"
    "03/01/2024;1.105,5;1.120,0;1.101,0;1.108,5;2.500\n"
)


def test_european_file(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, EUROPEAN)

    refused(root, file, "--date-order", delimiter=";", currency="EUR")
    result = imported(root, file, delimiter=";", currency="EUR", date_order="dmy")

    bars = stored(root)
    assert list(bars.index) == list(pd.to_datetime(["2024-01-02", "2024-01-03"], utc=True))
    assert list(bars["close"]) == [1105.75, 1108.5]
    assert list(bars["volume"]) == [1000.0, 2500.0]
    assert result.preview is not None
    assert "decimal commas read as decimal points" in result.preview.adjustments


def test_a_point_as_decimal_mark_next_to_commas_is_not_guessed(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, "Date;Open;High;Low;Close;Volume\n2024-01-02;1,5;1.5;1,5;1,5;5\n")

    refused(root, file, "100% non-numeric", delimiter=";")


def test_commas_that_could_be_thousands_are_not_guessed(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, "Date;Open;High;Low;Close;Volume\n2024-01-02;1,100;1,100;1,100;1,100;5\n")

    refused(root, file, "100% non-numeric", delimiter=";")


def test_the_same_bars_from_csv_excel_and_parquet_are_identical(tmp_path: Path, root: Path) -> None:
    csv = write(tmp_path, TWO_DAYS)
    table = pd.read_csv(csv, parse_dates=["Date"])
    table.to_excel(tmp_path / "prices.xlsx", index=False)
    table.set_index("Date").to_parquet(tmp_path / "prices.parquet")

    for provider, file in (("one", csv), ("two", tmp_path / "prices.xlsx"), ("three", tmp_path / "prices.parquet")):
        imported(root, file, provider=provider)

    pd.testing.assert_frame_equal(stored(root, "one"), stored(root, "two"))
    pd.testing.assert_frame_equal(stored(root, "one"), stored(root, "three"))
    assert list_providers(root) == ["ibkr", "one", "three", "two"]


# ── Faults ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ("2024-01-03,0,112,101,108,1100", "line 3: open non-positive"),
        ("2024-01-03,105,112,101,abc,1100", "line 3: close NaN"),
        ("2024-01-03,105,112,101,108,-1", "line 3: volume negative"),
        ("2024-01-03,105,104,101,108,1100", "line 3: high or low inconsistent"),
        ("2024-01-03,105,112,106,108,1100", "line 3: high or low inconsistent"),
        (",105,112,101,108,1100", "line 3"),
        ("2024-13-45,105,112,101,108,1100", "line 3: '2024-13-45'"),
    ],
)
def test_a_bar_that_would_be_dropped_stops_the_import(tmp_path: Path, root: Path, row: str, message: str) -> None:
    file = write(tmp_path, f"{HEADER}2024-01-02,100,110,90,105,1000\n{row}\n")

    refused(root, file, message)


def test_only_the_first_five_bad_bars_are_named(tmp_path: Path, root: Path) -> None:
    rows = "".join(f"2024-01-{day:02d},0,1,1,1,1\n" for day in (2, 3, 4, 5, 8, 9, 10))
    file = write(tmp_path, HEADER + rows + "2024-01-11,1,1,1,1,1\n")

    result = refused(root, file, "7 bars cannot be imported")

    assert result.rows_rejected == 7
    assert "line 6" in str(result.error_message)
    assert "line 7" not in str(result.error_message)


def test_two_different_bars_for_one_day(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, TWO_DAYS + "2024-01-03,105,112,101,109,1100\n")

    refused(root, file, "two different bars: 2024-01-03")


def test_identical_rows_are_merged(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, TWO_DAYS + "2024-01-03,105,112,101,108,1100\n")

    result = imported(root, file)

    assert result.rows_imported == 2
    assert result.preview is not None
    assert result.preview.duplicates_merged == 1


@pytest.mark.parametrize(
    ("dates", "order", "message"),
    [
        (("01/02/2024", "03/04/2024"), None, "--date-order"),
        (("13/02/2024", "02/13/2024"), None, "only as day/month"),
        (("13/02/2024", "14/02/2024"), "mdy", "cannot be read as --date-order mdy"),
        (("01/02/24", "02/02/24"), None, "two digits"),
        (("01/15/2024", "2024-01-16"), None, "not written like the others"),
    ],
)
def test_dates_that_cannot_be_read_one_way(
    tmp_path: Path, root: Path, dates: tuple[str, str], order: str | None, message: str
) -> None:
    file = write(tmp_path, HEADER + "".join(f"{day},1,1,1,1,1\n" for day in dates))

    refused(root, file, message, date_order=order)


@pytest.mark.parametrize(
    ("dates", "expected"),
    [
        (("15/01/2024", "16/01/2024"), ("2024-01-15", "2024-01-16")),
        (("01/15/2024", "01/16/2024"), ("2024-01-15", "2024-01-16")),
        (("01/01/2024", "02/02/2024"), ("2024-01-01", "2024-02-02")),
    ],
)
def test_dates_with_one_possible_reading(
    tmp_path: Path, root: Path, dates: tuple[str, str], expected: tuple[str, str]
) -> None:
    file = write(tmp_path, HEADER + "".join(f"{day},1,1,1,1,1\n" for day in dates))

    imported(root, file)

    assert list(stored(root).index) == list(pd.to_datetime(list(expected), utc=True))


def test_daily_bars_with_times_of_day_are_refused(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, HEADER + "2024-01-02 16:00:00,1,1,1,1,1\n")

    refused(root, file, "dated by trading day", timezone="America/New_York")


def test_daily_midnight_with_offsets_keeps_the_date(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, HEADER + "2024-03-08 00:00:00-05:00,1,1,1,1,1\n2024-03-11 00:00:00-04:00,1,1,1,1,1\n")

    imported(root, file)

    assert list(stored(root).index) == list(pd.to_datetime(["2024-03-08", "2024-03-11"], utc=True))


def test_weekend_bars_of_a_stock(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, HEADER + "2024-01-06,1,1,1,1,1\n")

    refused(root, file, "weekend: 2024-01-06")
    imported(root, file, sec_type="CASH")


@pytest.mark.parametrize(("factor", "message"), [(100.0, "factor of 100 (pence against pounds"), (0.01, "smaller")])
def test_another_unit_than_ibkr(tmp_path: Path, root: Path, factor: float, message: str) -> None:
    ibkr_bars(root, [105.0, 108.0])
    rows = "".join(
        f"{day},{price * factor},{price * factor},{price * factor},{price * factor},1\n"
        for day, price in (("2024-01-02", 105.0), ("2024-01-03", 108.0))
    )

    refused(root, write(tmp_path, HEADER + rows), message)


def test_a_small_difference_to_ibkr_is_fine_and_ibkr_stays_untouched(tmp_path: Path, root: Path) -> None:
    ibkr_bars(root, [105.1, 107.9])
    before = snapshot(root)

    imported(root, write(tmp_path, TWO_DAYS))

    after = snapshot(root)
    assert {name: after[name] for name in before} == before
    assert all(name.startswith("providers") for name in set(after) - set(before))
    assert ParquetStore(root).list_symbols("STK", "1 day") == ["SPY"]


@pytest.mark.parametrize(("provider", "message"), [("ibkr", "from the download only"), (None, "--provider")])
def test_provider_is_required_and_never_ibkr(tmp_path: Path, root: Path, provider: str | None, message: str) -> None:
    refused(root, write(tmp_path, TWO_DAYS), message, provider=provider)


@pytest.mark.parametrize("name", ["Yahoo", "a-b", "../x", "", "x" * 33])
def test_provider_names(name: str) -> None:
    with pytest.raises(ValueError, match="provider"):
        check_provider(name)


@pytest.mark.parametrize(
    ("text", "given", "message"),
    [
        (TWO_DAYS, None, "--currency"),
        ("date,open,high,low,close,volume,currency\n2024-01-02,1,1,1,1,1,GBP\n", "USD", "--currency says USD"),
        ("date,open,high,low,close,volume,currency\n2024-01-02,1,1,1,1,1,GBX\n", None, "'GBX'"),
        ("date,open,high,low,close,volume,currency\n2024-01-02,1,1,1,1,1,GBp\n", None, "'GBp'"),
    ],
)
def test_currency_is_never_assumed(tmp_path: Path, root: Path, text: str, given: str | None, message: str) -> None:
    refused(root, write(tmp_path, text), message, currency=given)


def test_currency_from_the_file(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, "date,open,high,low,close,volume,currency\n2024-01-02,1,1,1,1,1,GBP\n")

    imported(root, file, currency=None)

    index = MetadataIndex(provider_root(root, "yahoo") / "metadata.sqlite")
    assert index.get_provenance("SPY", "STK", "1 day") == [("GBP", "user_import", "yahoo")]
    index.close()


def test_stored_bars_in_another_currency(tmp_path: Path, root: Path) -> None:
    imported(root, write(tmp_path, TWO_DAYS))

    refused(root, write(tmp_path, TWO_DAYS, "again.csv"), "already stored", currency="GBP", overlap_policy="overwrite")


def test_stored_bars_need_merge_or_overwrite(tmp_path: Path, root: Path) -> None:
    file = write(tmp_path, TWO_DAYS)
    imported(root, file)

    refused(root, file, "Use --merge or --overwrite")
    refused(root, file, "Overlapping timestamps", overlap_policy="merge")
    preview = inspect_file(options(file, overlap_policy="overwrite"), root, DataConfig())

    assert preview.problems == []
    assert preview.overlap == {
        "stored_bars": 2,
        "stored_first": "2024-01-02",
        "stored_last": "2024-01-03",
        "shared_bars": 2,
    }


# ── Splits, jumps and the preview ────────────────────────────────────────

BEFORE_SPLIT = HEADER + "2024-01-02,100,110,90,100,1000\n2024-01-03,104,106,102,104,1100\n2024-01-04,52,53,51,52,2000\n"


def test_a_split_divides_the_earlier_prices(tmp_path: Path, root: Path) -> None:
    result = imported(root, write(tmp_path, BEFORE_SPLIT), splits=((date(2024, 1, 4), 2.0),))

    assert stored(root).to_dict("records") == [
        {"open": 50.0, "high": 55.0, "low": 45.0, "close": 50.0, "volume": 2000.0},
        {"open": 52.0, "high": 53.0, "low": 51.0, "close": 52.0, "volume": 2200.0},
        {"open": 52.0, "high": 53.0, "low": 51.0, "close": 52.0, "volume": 2000.0},
    ]
    assert result.preview is not None
    assert result.preview.findings == []


def test_a_jump_that_remains_is_reported_and_not_refused(tmp_path: Path, root: Path) -> None:
    result = imported(root, write(tmp_path, BEFORE_SPLIT))

    assert result.preview is not None
    assert len(result.preview.findings) == 1
    assert "2024-01-04" in result.preview.findings[0]


@pytest.mark.parametrize("day", [date(2024, 1, 2), date(2024, 1, 5), date(2020, 1, 1)])
def test_a_split_outside_the_file(tmp_path: Path, root: Path, day: date) -> None:
    refused(root, write(tmp_path, BEFORE_SPLIT), "outside the file", splits=((day, 2.0),))


def test_a_split_given_twice_or_on_adjusted_prices(tmp_path: Path, root: Path) -> None:
    split = (date(2024, 1, 4), 2.0)
    refused(root, write(tmp_path, BEFORE_SPLIT), "given twice", splits=(split, split))
    adjusted = "Date,Open,High,Low,Close,Adj Close,Volume\n2024-01-02,1,1,1,1,1,1\n2024-01-03,1,1,1,1,1,1\n"
    refused(root, write(tmp_path, adjusted), "already adjusts", splits=((date(2024, 1, 3), 2.0),))


def test_preview_is_json_and_shows_what_was_understood(tmp_path: Path, root: Path) -> None:
    preview = inspect_file(options(write(tmp_path, TWO_DAYS)), root, DataConfig())

    values = json.loads(json.dumps(asdict(preview)))

    assert snapshot(root) == {}
    assert values["problems"] == []
    assert (values["provider"], values["currency"], values["bars"]) == ("yahoo", "USD", 2)
    assert (values["first"], values["last"]) == ("2024-01-02", "2024-01-03")
    assert values["columns"]["close"] == "Close"
    assert values["first_bars"][0]["close"] == 105.0
    assert "trading days" in values["time_zone"]


def test_no_placeholder_bars_are_added_to_imported_prices(tmp_path: Path, root: Path) -> None:
    gap = HEADER + "2024-01-02,1,1,1,1,1\n2024-01-12,1,1,1,1,1\n"

    imported(root, write(tmp_path, gap))

    assert len(stored(root)) == 2
    assert "synthetic" not in stored(root).columns
