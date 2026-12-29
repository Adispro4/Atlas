"""Live market data feed infrastructure.

Public API for cross-package consumption by Feature 5.1 (Strategy Dispatcher),
Feature 4.4 (Execution Manager price lookups), and live.py orchestration.
"""

from src.data.live.aggregator import TimeframeAggregator
from src.data.live.bar_accumulator import BarAccumulator
from src.data.live.feed_manager import FeedCapacityError, FeedManager
from src.data.live.gap_fill import GapFillCoordinator, GapFillRequest, GapFillResult


__all__: list[str] = [
    "BarAccumulator",
    "FeedCapacityError",
    "FeedManager",
    "GapFillCoordinator",
    "GapFillRequest",
    "GapFillResult",
    "TimeframeAggregator",
]
