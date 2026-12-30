"""Releases for tests of the parts that run strategies."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from src.execution.orchestration.release_loader import TradingRelease


def releases_of(*strategies: Any) -> dict[str, TradingRelease]:
    """What ``load_releases()`` would hand over for these strategies, each under its own name."""
    return {strategy.name: TradingRelease(release=MagicMock(), strategy=strategy) for strategy in strategies}
