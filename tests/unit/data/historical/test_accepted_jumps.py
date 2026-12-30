"""Marks for real price jumps: written by the command, read by live trading and the backtest."""

from __future__ import annotations

import sqlite3
from argparse import Namespace
from datetime import date
from typing import TYPE_CHECKING

from src.cli.research.data_commands import _cmd_accept_jump
from src.core.config import SystemConfig
from src.data.historical.accepted_jumps import accept_jump, read_accepted_jumps, withdraw_jump


if TYPE_CHECKING:
    from pathlib import Path

    import pytest

DAY = date(2022, 2, 3)


def test_marks_are_kept_until_withdrawn(tmp_path: Path) -> None:
    database = tmp_path / "research" / "registry.sqlite"
    assert read_accepted_jumps(database) == frozenset()
    assert not database.exists()
    accept_jump(database, "META", DAY)
    accept_jump(database, "META", DAY)
    accept_jump(database, "AAPL", DAY)
    assert read_accepted_jumps(database) == {("META", DAY), ("AAPL", DAY)}
    assert withdraw_jump(database, "META", DAY)
    assert not withdraw_jump(database, "META", DAY)
    assert read_accepted_jumps(database) == {("AAPL", DAY)}


def test_a_registry_without_marks_or_that_is_damaged_gives_none(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    empty, damaged = tmp_path / "empty.sqlite", tmp_path / "damaged.sqlite"
    sqlite3.connect(empty).close()
    empty.touch()
    damaged.write_bytes(b"not a database" * 100)
    assert read_accepted_jumps(empty) == frozenset()
    assert caplog.text == ""
    assert read_accepted_jumps(damaged) == frozenset()
    assert "Cannot read the accepted jumps" in caplog.text


def test_the_command(tmp_path: Path) -> None:
    database = tmp_path / "registry.sqlite"
    config = SystemConfig.model_construct(storage=Namespace(strategy_registry_db=str(database)))

    def run(*, withdraw: bool) -> int:
        return _cmd_accept_jump(Namespace(symbol="META", day="20220203", withdraw=withdraw), config)

    assert run(withdraw=False) == 0
    assert read_accepted_jumps(database) == {("META", DAY)}
    assert run(withdraw=True) == 0
    assert run(withdraw=True) == 1
    database.write_bytes(b"not a database" * 100)
    assert run(withdraw=False) == 1
