"""Progress event model for the Historical Data Downloader.

Provides a Pydantic model emitted by HistoricalDownloader to report
download progress through a progress_callback. Every field uses strict
validation — callers must pass the exact expected Python types.

No imports from src/live/, src/backtest/, or src/dashboard/.

Requirement Trace: Req 6.1, 6.5
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


__all__: list[str] = ["ProgressEvent"]


class ProgressEvent(BaseModel):
    """Emitted by HistoricalDownloader to report batch download progress.

    ProgressEvent instances are constructed by the downloader and forwarded
    to the caller-supplied ``progress_callback`` at two granularities:

    - ``event_type="chunk_complete"``: after each individual IBKR
      ``reqHistoricalData`` request within a symbol's download sequence.
    - ``event_type="symbol_complete"``: after all chunks for one symbol
      have been fetched and written to the Parquet store.
    - ``event_type="batch_complete"``: after the entire batch finishes
      (all symbols processed, including any failures).
    - ``event_type="error"``: when a symbol fails irrecoverably (e.g.
      error code 354 — not subscribed) or a connection error occurs.

    Fields ``event_type`` and ``symbol`` are required. All remaining fields
    carry sensible defaults so callers may construct minimal instances with
    only those two fields for lightweight progress tracking.

    All fields use ``strict=True`` — no implicit type coercion.

    Attributes:
        event_type:          Lifecycle stage of the progress notification.
        symbol:              Ticker symbol being downloaded.
        symbols_completed:   Count of symbols fully processed so far.
        symbols_total:       Total number of symbols in the batch.
        bars_downloaded:     Cumulative OHLCV bars written across all completed
                             symbols in the current batch.
        percentage:          Overall batch progress in [0.0, 100.0].
        eta_seconds:         Estimated seconds remaining, or None if unknown.
        error_message:       Human-readable failure reason when event_type is
                             "error"; None on all other event types.
        status:              Short label describing overall batch state
                             (e.g. ``"in_progress"``, ``"complete"``,
                             ``"failed"``).
    """

    model_config = {"strict": True}

    event_type: str
    symbol: str
    symbols_completed: int = 0
    symbols_total: int = 0
    bars_downloaded: int = 0
    percentage: float = Field(default=0.0, ge=0.0, le=100.0)
    eta_seconds: float | None = None
    error_message: str | None = None
    status: str = "in_progress"

    @field_validator("percentage", mode="before")
    @classmethod
    def _reject_int_percentage(cls, v: object) -> object:
        """Reject int for percentage — strict=True must not coerce int to float."""
        if type(v) is int:
            raise ValueError("percentage must be a float value, not int")
        return v
