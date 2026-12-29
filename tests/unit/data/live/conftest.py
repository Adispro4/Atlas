"""Shared fixtures for src.data.live unit tests."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock


def _noop_create_task(coro: Any) -> MagicMock:
    """Mock replacement for ``asyncio.create_task`` that closes the coroutine.

    FeedManager.subscribe() calls ``asyncio.create_task(self._staleness_check_loop(con_id))``
    which produces a coroutine.  In tests, the real event loop isn't running so
    the task can't execute — but if we just return a MagicMock without closing
    the coroutine, Python emits ``RuntimeWarning: coroutine was never awaited``.

    This helper closes the coroutine to suppress the warning and returns a
    MagicMock that looks like an ``asyncio.Task`` to the caller.
    """
    if hasattr(coro, "close"):
        coro.close()
    mock_task = MagicMock()
    mock_task.cancel = MagicMock()
    return mock_task
