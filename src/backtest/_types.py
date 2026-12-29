"""Internal type aliases for the backtest engine.

Defines callable and container type aliases used across the parameter sweep,
metrics calculation, and simulation modules. These are strictly internal —
not exported from the package's public API.

No external dependencies beyond numpy type stubs.

Requirement Trace: Req 14.1, 14.3
"""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
from numpy.typing import NDArray


MetricFn = Callable[[NDArray[np.float64], NDArray[np.float64] | None], float]
"""Signature for all metric computation functions.

Parameters
----------
equity_curve : np.ndarray
    1-D float64 array of cumulative portfolio equity values.
trade_pnls : np.ndarray | None
    1-D float64 array of individual trade profit/loss values,
    or None when trade-level metrics are not applicable.

Returns
-------
float
    The computed metric value (may be NaN for degenerate inputs).
"""

ParamGrid = list[dict[str, float]]
"""Cartesian product of parameter ranges.

Each element is a single parameter combination mapping parameter
names to their concrete float values for one backtest run.
"""

EquityCurve = NDArray[np.float64]
"""1-D float64 array representing cumulative portfolio value over time.

Index position corresponds to bar index. Values are absolute equity
(not returns).
"""

TradePnLs = NDArray[np.float64]
"""1-D float64 array of individual trade profit/loss amounts.

Each element represents the realized PnL of one completed round-trip
trade (entry → exit), after slippage and commission.
"""
