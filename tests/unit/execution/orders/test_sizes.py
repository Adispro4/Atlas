"""The share of the full size that strategies and their positions have (R103)."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from src.execution.orders.sizes import PositionSizes, Scaled
from src.execution.state.drift_records import DDLS, DriftRecords


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


D = Decimal
HALF = D("0.5")


@pytest.fixture
def records(tmp_path: Path) -> Iterator[DriftRecords]:
    connection = sqlite3.connect(tmp_path / "live_state.sqlite")
    for ddl in DDLS:
        connection.execute(ddl)
    yield DriftRecords(connection)
    connection.close()


def _halved(records: DriftRecords | None = None) -> PositionSizes:
    sizes = PositionSizes(records)
    sizes.set_factor("trend", HALF)
    return sizes


def _open(sizes: PositionSizes, wanted: int, *, held: int = 0, name: str = "trend", symbol: str = "AAPL") -> Scaled:
    """Ask for *wanted*, and remember it as an order that is sent does."""
    scaled = sizes.scaled(name, symbol, D(held), D(wanted))
    sizes.remember(name, symbol, scaled)
    return scaled


@pytest.mark.parametrize(("wanted", "target"), [(190, 95), (191, 95), (-191, -95), (1, 0), (-1, 0), (0, 0)])
def test_a_new_position_gets_half_rounded_towards_nothing(wanted: int, target: int) -> None:
    scaled = _halved().scaled("trend", "AAPL", D(0), D(wanted))
    assert (scaled.target, scaled.full, scaled.factor) == (target, wanted, HALF)


def test_without_a_factor_everything_is_as_wanted() -> None:
    sizes = PositionSizes()
    assert sizes.factor("trend") == 1
    assert sizes.scaled("trend", "AAPL", D(0), D(191)).target == 191
    assert sizes.as_wanted("trend", "AAPL", D(191)) == 191
    assert sizes.share("trend", "AAPL") == 1


def test_a_position_that_was_opened_in_full_keeps_the_full_size() -> None:
    assert _halved().scaled("trend", "AAPL", D(100), D(150)).target == 150
    assert _halved().scaled("trend", "AAPL", D(-100), D(-40)).target == -40


@pytest.mark.parametrize("sign", [1, -1], ids=["long", "short"])
def test_a_half_position_keeps_its_share_until_it_is_closed(sign: int) -> None:
    sizes = _halved()
    _open(sizes, 200 * sign)
    sizes.set_factor("trend", D(1))

    assert sizes.scaled("trend", "AAPL", D(100 * sign), D(300 * sign)).target == 150 * sign
    assert sizes.scaled("trend", "AAPL", D(100 * sign), D(50 * sign)).target == 25 * sign
    assert sizes.scaled("trend", "AAPL", D(100 * sign), D(0)).target == 0


@pytest.mark.parametrize("sign", [1, -1], ids=["long", "short"])
def test_rounding_never_closes_an_existing_position(sign: int) -> None:
    sizes = _halved()
    _open(sizes, 10 * sign)
    assert sizes.scaled("trend", "AAPL", D(5 * sign), D(sign)).target == sign


@pytest.mark.parametrize(("held", "wanted", "target"), [(100, -60, -30), (-100, 60, 30), (100, -1, 0)])
def test_the_other_side_is_a_new_position(held: int, wanted: int, target: int) -> None:
    assert _halved().scaled("trend", "AAPL", D(held), D(wanted)).target == target


def test_the_other_side_of_a_half_position_has_the_factor_of_new_ones() -> None:
    sizes = _halved()
    _open(sizes, 100)
    sizes.set_factor("trend", D(1))
    assert sizes.scaled("trend", "AAPL", D(50), D(-100)).target == -100


def test_factors_and_positions_belong_to_one_strategy_and_symbol() -> None:
    sizes = _halved()
    _open(sizes, 100)
    assert sizes.factor("other") == 1
    assert sizes.share("other", "AAPL") == sizes.share("trend", "MSFT") == 1


@pytest.mark.parametrize(("held", "told"), [(50, 101), (-50, -101), (33, 67), (0, 0)])
def test_the_strategy_is_told_the_full_size_also_after_partial_fills(held: int, told: int) -> None:
    sizes = _halved()
    _open(sizes, 101)  # 50 are sent
    assert sizes.as_wanted("trend", "AAPL", D(held)) == told


def test_the_share_is_that_of_the_shares_and_not_of_the_factor() -> None:
    sizes = _halved()
    _open(sizes, 101)
    assert sizes.share("trend", "AAPL") == D(50) / D(101)


def test_a_restart_remembers_everything(records: DriftRecords) -> None:
    sizes = _halved(records)
    records.change_size("trend", HALF, "fall")
    records._conn.commit()
    _open(sizes, 190)

    again = PositionSizes(records)

    assert again.factor("trend") == HALF
    assert again.share("trend", "AAPL") == HALF
    assert again.as_wanted("trend", "AAPL", D(95)) == 190


def test_the_newest_factor_counts_and_a_full_one_is_none(records: DriftRecords) -> None:
    for factor in (HALF, D(1)):
        records.change_size("trend", factor, "x")
    records.change_size("other", HALF, "x")
    assert PositionSizes(records).factor("trend") == 1
    assert records.size_factors() == {"other": HALF}


def test_a_full_size_removes_the_entry_and_closing_keeps_it(records: DriftRecords) -> None:
    sizes = _halved(records)
    _open(sizes, 190)
    _open(sizes, 0, held=95)
    assert records.position_sizes(), "the drift check still needs the share of what closes now"

    sizes.set_factor("trend", D(1))
    _open(sizes, 100, held=-10)  # the other side, in full
    assert records.position_sizes() == {}
    assert sizes.share("trend", "AAPL") == 1


def test_filled_up_positions_go_back_to_the_full_size_at_the_next_change(records: DriftRecords) -> None:
    sizes = _halved(records)
    _open(sizes, 190)
    _open(sizes, 80, symbol="MSFT")
    _open(sizes, 60, name="other", symbol="KO")  # its factor is full, so nothing is kept
    sizes.set_factor("trend", D(1))

    sizes.fill_up("trend")

    assert sizes.scaled("trend", "AAPL", D(95), D(190)).target == 190
    assert sizes.as_wanted("trend", "AAPL", D(95)) == 95, "it holds half of what it wants now"
    assert PositionSizes(records).scaled("trend", "MSFT", D(40), D(80)).target == 80
    assert sizes.share("trend", "AAPL") == D("0.5"), "what is held now is still half"


def test_only_closed_positions_of_the_strategy_are_forgotten(records: DriftRecords) -> None:
    sizes = _halved(records)
    sizes.set_factor("other", HALF)
    _open(sizes, 100)
    _open(sizes, 100, symbol="MSFT")
    _open(sizes, 100, name="other")

    sizes.forget_closed("trend", {"MSFT"})

    assert set(records.position_sizes()) == {("trend", "MSFT"), ("other", "AAPL")}
    assert sizes.share("trend", "AAPL") == 1


def test_a_size_that_cannot_be_saved_is_not_remembered(records: DriftRecords) -> None:
    sizes = _halved(records)
    records._conn.execute("DROP TABLE position_sizes")
    with pytest.raises(sqlite3.Error):
        _open(sizes, 190)
    assert sizes.share("trend", "AAPL") == 1


def test_tidying_that_fails_only_warns(records: DriftRecords, caplog: pytest.LogCaptureFixture) -> None:
    sizes = _halved(records)
    _open(sizes, 190)
    records._conn.execute("DROP TABLE position_sizes")

    sizes.forget_closed("trend", set())

    assert "Could not tidy up the size of trend in AAPL" in caplog.text
    assert sizes.share("trend", "AAPL") == HALF
