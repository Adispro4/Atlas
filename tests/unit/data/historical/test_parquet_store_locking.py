"""Two processes that change the bars of one contract must not lose each other's."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pandas as pd
import pytest

from src.core.file_lock import FileLock, LockTimeoutError
from src.data.historical import parquet_store
from src.data.historical.ingest import DataIngester, IngestConfig
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from pathlib import Path

_KEY = ("AAPL", "STK", "1 day")

_WRITER = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    import pandas as pd
    from src.data.historical.parquet_store import ParquetStore
    store, first = ParquetStore(Path(sys.argv[1])), int(sys.argv[2])
    for day in range(first, first + 40, 2):
        index = pd.DatetimeIndex([pd.Timestamp("2024-01-01", tz="UTC") + pd.Timedelta(days=day)], name="timestamp")
        columns = ["open", "high", "low", "close", "volume"]
        store.write(pd.DataFrame(100.0, index=index, columns=columns), "AAPL", "STK", "1 day")
    """
)


def _bars(first: str, days: int, price: float = 100.0) -> pd.DataFrame:
    index = pd.date_range(first, periods=days, freq="D", tz="UTC", name="timestamp")
    return pd.DataFrame(price, index=index, columns=["open", "high", "low", "close", "volume"])


def test_two_processes_that_append_lose_nothing(tmp_path: Path) -> None:
    writers = [
        subprocess.Popen([sys.executable, "-c", _WRITER, str(tmp_path), str(first)])  # noqa: S603 — our own script
        for first in (0, 1)
    ]
    assert [writer.wait(timeout=60) for writer in writers] == [0, 0]
    stored = ParquetStore(tmp_path).read(*_KEY)
    assert stored is not None
    assert len(stored) == 40


def test_threads_of_one_process_lose_nothing(tmp_path: Path) -> None:
    days = pd.date_range("2024-01-01", periods=24, freq="D")
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda day: ParquetStore(tmp_path).write(_bars(str(day), 1), *_KEY), days))
    stored = ParquetStore(tmp_path).read(*_KEY)
    assert stored is not None
    assert len(stored) == 24


def test_locked_covers_reads_and_writes_inside_it(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path)
    lock_file = store.get_storage_dir(*_KEY) / ".lock"
    with store.locked(*_KEY):
        store.write(_bars("2024-01-01", 2), *_KEY)
        assert ParquetStore(tmp_path).read(*_KEY) is not None
        assert not FileLock(lock_file).acquire()  # still held after the write
    with FileLock(lock_file) as free:
        assert free.is_held


@pytest.mark.parametrize("action", ["read", "write"])
def test_gives_up_with_a_clear_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    store = ParquetStore(tmp_path)
    store.write(_bars("2024-01-01", 2), *_KEY)
    monkeypatch.setattr(parquet_store, "_LOCK_TIMEOUT_SECONDS", 0.05)
    with (
        FileLock(store.get_storage_dir(*_KEY) / ".lock"),
        pytest.raises(LockTimeoutError, match="in use by another Atlas process"),
    ):
        store.read(*_KEY) if action == "read" else store.write(_bars("2024-01-03", 1), *_KEY)


def test_reading_a_contract_without_bars_creates_nothing(tmp_path: Path) -> None:
    assert ParquetStore(tmp_path).read(*_KEY) is None
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def merge_import(tmp_path: Path) -> tuple[DataIngester, IngestConfig, ParquetStore]:
    """A store with 5 days of bars, and a file with the next 2 to merge into it."""
    store = ParquetStore(tmp_path / "bars")
    store.write(_bars("2024-01-01", 5), *_KEY)
    file = tmp_path / "import.csv"
    file.write_text("date,open,high,low,close,volume\n2024-01-08,1,1,1,1,1\n2024-01-09,1,1,1,1,1\n", encoding="utf-8")
    config = IngestConfig(
        file_path=file,
        symbol="AAPL",
        bar_size="1 day",
        currency="USD",
        timezone="UTC",
        overlap_policy="merge",
        skip_normalize=True,
    )
    return DataIngester(store, MetadataIndex(tmp_path / "metadata.sqlite")), config, store


def test_a_download_during_an_import_waits_for_it(
    merge_import: tuple[DataIngester, IngestConfig, ParquetStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    ingester, config, store = merge_import
    decide = ingester._merge_overlap
    download = threading.Thread(target=lambda: store.write(_bars("2024-01-10", 1), *_KEY))

    def _with_download_in_between(*args: object) -> object:
        decision = decide(*args)  # type: ignore[arg-type]
        download.start()
        download.join(timeout=0.3)
        assert download.is_alive()
        return decision

    monkeypatch.setattr(ingester, "_merge_overlap", _with_download_in_between)
    assert ingester.ingest(config).success
    download.join(timeout=10)
    stored = store.read(*_KEY)
    assert stored is not None
    assert len(stored) == 8


def test_a_merge_that_fails_to_write_keeps_the_stored_bars(
    merge_import: tuple[DataIngester, IngestConfig, ParquetStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    ingester, config, store = merge_import

    def _disk_full(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(store, "write", _disk_full)
    with pytest.raises(OSError, match="disk full"):
        ingester.ingest(config)
    stored = store.read(*_KEY)
    assert stored is not None
    assert len(stored) == 5
