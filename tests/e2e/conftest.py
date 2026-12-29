"""Fixtures for the end-to-end tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import time_machine

from tests.e2e.harness import Harness


if TYPE_CHECKING:
    from collections.abc import Iterator

_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    """A fresh working folder and broker, at 09:05 New York time on Tuesday 29 December 2026."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    with time_machine.travel(datetime(2026, 12, 29, 14, 5, tzinfo=UTC)) as clock:
        yield Harness(tmp_path, monkeypatch, clock, _REPO_ROOT)
