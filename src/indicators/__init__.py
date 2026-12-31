"""Technical Indicator Library — public API surface.

This package exposes a flat, stable public API for all indicator computation,
DataFrame extraction, and custom indicator validation.  Every name listed in
``__all__`` is importable directly from ``src.indicators``:

    from src.indicators import sma, ema, DataFrameAdapter, IndicatorProtocol

Import boundary (tech.md §3, structure.md §2, enforced by import-linter):
  ALLOWED  : src.indicators.core, src.indicators.adapter, src.indicators.custom
  FORBIDDEN: src.live, src.backtest, src.data, and all banned modules

Design reference: design.md §Architecture — ``__init__.py`` exports section.
Requirement trace: Req 1.6, Req 15.1, Req 15.4
"""

from __future__ import annotations

from src.indicators.adapter import DataFrameAdapter
from src.indicators.core import (
    adx,
    atr,
    bollinger_bands,
    ema,
    highest,
    lowest,
    macd,
    obv,
    rsi,
    sma,
    stochastic,
    vwap,
)
from src.indicators.custom import IndicatorProtocol, validate_custom_indicator


__all__: list[str] = [
    "DataFrameAdapter",
    "IndicatorProtocol",
    "adx",
    "atr",
    "bollinger_bands",
    "ema",
    "highest",
    "lowest",
    "macd",
    "obv",
    "rsi",
    "sma",
    "stochastic",
    "validate_custom_indicator",
    "vwap",
]
