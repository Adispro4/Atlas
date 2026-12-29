"""DataFrame-to-NumPy extraction adapter for the indicator library.

This module provides the ONLY sanctioned boundary between ``pd.DataFrame``
and the 1-D ``np.ndarray`` inputs required by all indicator functions.

Design contract (system_standards.md §3):
- ``DataFrameAdapter.extract()`` is a ``@staticmethod`` — no instance state.
- Returns an independent contiguous copy.  Modifying the returned array
  NEVER affects the source DataFrame.
- All coercion errors are translated to either ``KeyError`` (column absent)
  or ``TypeError`` (column cannot be cast to ``float64``).  No other
  exception type escapes this boundary.

Import boundary (tech.md §3, enforced by ruff + import-linter):
  ALLOWED  : numpy, pandas, Python stdlib
  FORBIDDEN: src.live, src.backtest, src.data, and the banned module list
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from numpy.typing import NDArray


__all__: list[str] = ["DataFrameAdapter"]


class DataFrameAdapter:
    """Extracts typed NumPy arrays from a strategy DataFrame for indicator computation.

    All indicator functions accept ``np.ndarray`` (1-D ``float64``) as their
    canonical input.  This adapter is the ONLY sanctioned boundary between
    ``pd.DataFrame`` and ``np.ndarray``.

    Usage
    -----
    >>> import pandas as pd
    >>> import numpy as np
    >>> from src.indicators.adapter import DataFrameAdapter
    >>> df = pd.DataFrame({"close": [1.0, 2.0, 3.0]})
    >>> arr = DataFrameAdapter.extract(df, "close")
    >>> arr
    array([1., 2., 3.])
    >>> arr.dtype
    dtype('float64')
    >>> arr.flags["C_CONTIGUOUS"]
    True
    """

    @staticmethod
    def extract(df: pd.DataFrame, column: str) -> NDArray[np.float64]:
        """Extract a single column as a 1-D contiguous ``float64`` array.

        The returned array is an **independent copy**: any in-place
        modification of the result (e.g. ``arr[0] = 999``) will NOT
        propagate back into *df*.

        ``np.nan`` values present in the column are preserved at their
        original positions in the output array.

        Parameters
        ----------
        df : pd.DataFrame
            Source DataFrame with OHLCV (or other numeric) columns.
        column : str
            Name of the column to extract (e.g. ``"close"``, ``"volume"``).

        Returns
        -------
        np.ndarray
            1-D contiguous ``float64`` array.  Length equals ``len(df)``.

        Raises
        ------
        KeyError
            If *column* does not exist in *df*.  The error message includes
            the requested column name AND the list of available columns to
            aid debugging.
        TypeError
            If the column's values cannot be cast to ``float64`` (e.g. the
            column contains string data or an incompatible object dtype).
            The error message includes the column name and its actual dtype.

        Notes
        -----
        The implementation uses ``pd.Series.to_numpy(dtype=np.float64)``
        followed by ``np.ascontiguousarray``.  This two-step approach:

        1. Delegates numeric coercion to pandas, which raises ``ValueError``
           (or similar) on incompatible dtypes.
        2. Guarantees C-contiguous memory layout so that NumPy vectorized
           operations on the output do not incur hidden copy overhead.

        Pandas may return a *view* from ``to_numpy()`` for certain dtypes.
        ``np.ascontiguousarray`` converts any view or non-contiguous layout
        into an owned, contiguous copy — satisfying the independence contract.
        """
        # --- Guard 1: column existence ---
        # Access df[column] directly so pandas raises KeyError naturally.
        # We catch and re-raise with a richer message that lists available
        # columns, making debugging fast in a multi-column DataFrame context.
        if column not in df.columns:
            available = sorted(str(c) for c in df.columns)
            raise KeyError(f"Column '{column}' not found in DataFrame. Available columns: {available}")

        # --- Guard 2: numeric coercion ---
        # ``to_numpy(dtype=np.float64)`` raises ``ValueError`` when the
        # column contains data that cannot be cast (e.g. object/string dtype).
        # We translate that into a ``TypeError`` with a precise message, as
        # required by the design spec validation mechanics and system_standards.md §3.
        actual_dtype = df[column].dtype
        try:
            raw: NDArray[np.float64] = df[column].to_numpy(dtype=np.float64)
        except (ValueError, TypeError) as exc:
            raise TypeError(
                f"Column '{column}' has dtype '{actual_dtype}' which cannot be "
                f"coerced to float64. Ensure the column contains numeric data."
            ) from exc

        # --- Return an independent, contiguous copy ---
        # A single ``.copy(order='C')`` call guarantees all three contracts:
        #   a) C-contiguous memory layout (flags['C_CONTIGUOUS'] == True)
        #   b) Owns its data (flags['OWNDATA'] == True)
        #   c) Independent: mutating the result NEVER affects *df*
        #
        # This avoids the two-allocation path (ascontiguousarray + copy) and
        # produces exactly one new buffer regardless of the input's layout.
        return raw.copy(order="C")
