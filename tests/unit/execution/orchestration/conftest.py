"""Shared set-up for the orchestration tests."""

import pytest

from src.execution.orchestration import dispatcher


@pytest.fixture(autouse=True)
def _intraday_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most dispatcher tests use intraday strategies, which are deferred but still in the code."""
    monkeypatch.setattr(dispatcher, "_INTRADAY_ENABLED", True)
