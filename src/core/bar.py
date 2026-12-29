"""Canonical bar record model for OHLCV data at trust boundaries.

Provides ``BarRecord`` — the typed Pydantic model for individual OHLCV bars
crossing the ibapi → storage boundary and the future live tick → bar boundary.

Downstream DataFrame construction validates at the ingestion boundary by
constructing ``BarRecord`` instances, not per-row inside hot loops.
"""

from datetime import datetime

from pydantic import BaseModel, Field


__all__: list[str] = ["BarRecord"]


class BarRecord(BaseModel):
    """Single OHLCV bar crossing a trust boundary.

    Used at:
    - ``ResearchClient._bar_to_dict()`` → ingestion from ibapi
    - Future live ``BarAccumulator`` → completed bar emission
    - ``ParquetStore`` boundary validation (batch, not per-row)

    All timestamps MUST be UTC-aware. Volume is float (converted from
    ibapi's Decimal at the ingestion boundary per ``data_pipeline.md`` §5).
    """

    model_config = {"frozen": True, "strict": True}

    timestamp: datetime = Field(description="Bar close time, UTC-aware")
    open: float = Field(description="Opening price")
    high: float = Field(description="Highest price")
    low: float = Field(description="Lowest price")
    close: float = Field(description="Closing price")
    volume: float = Field(ge=0.0, description="Trade volume (0.0 for synthetic bars)")
