"""The names of the alerts."""

from __future__ import annotations

import logging
from typing import get_args

import pytest

from src.core.alerts import ALWAYS_SENT, TITLES, AlertEvent, alert, alert_of


def test_every_event_has_a_title() -> None:
    assert set(TITLES) == set(get_args(AlertEvent))
    assert all(title.strip() for title in TITLES.values())


def test_those_that_are_always_sent_are_events() -> None:
    assert {"kill_switch", "start_failed", "trading_ended", "shutdown"} == ALWAYS_SENT
    assert set(get_args(AlertEvent)) >= ALWAYS_SENT


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (alert("drift"), ("drift", None, None)),
        (alert("drift", "trend"), ("drift", "trend", None)),
        (alert("drift", "trend", text="words"), ("drift", "trend", "words")),
    ],
)
def test_what_is_put_on_a_record_is_read_back(extra: dict[str, object], expected: tuple[str, ...]) -> None:
    record = logging.getLogger("tests.alerts").makeRecord("x", logging.ERROR, "f", 1, "m", (), None, extra=extra)
    assert alert_of(record) == expected


def test_an_unmarked_record_has_none() -> None:
    assert alert_of(logging.LogRecord("x", logging.ERROR, "f", 1, "m", None, None)) is None
