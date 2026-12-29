"""Shared fixtures for the execution unit tests."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.execution.orders import liquidation, risk


if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _kill_switch_lockfile_in_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep tests from leaving a real lockfile in ``data/``, which would stop Atlas from starting."""
    monkeypatch.setattr(risk, "KILL_SWITCH_DIR", str(tmp_path / "data"))


@pytest.fixture(autouse=True)
def _short_liquidation_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mock gateways never fill a liquidation order, so do not wait for them."""
    monkeypatch.setattr(liquidation, "STEP_SECONDS", 0.0)
