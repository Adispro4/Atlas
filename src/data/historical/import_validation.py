"""Validation of the bars of an imported file, row by row."""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd


__all__: list[str] = ["OhlcvValidator"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}


class OhlcvValidator:
    """Coerces bars to numbers, drops repeated times and finds impossible rows."""

    _OHLCV_COLS: tuple[str, ...] = ("open", "high", "low", "close", "volume")
    """The five OHLCV columns subject to validation."""

    _OHLC_COLS: tuple[str, ...] = ("open", "high", "low", "close")
    """The four price columns requiring strictly positive values."""

    _MAX_VALIDATION_WARNINGS: int = 10
    """Maximum sample violation descriptions in the warnings list."""

    def _validate_ohlcv(
        self,
        df: pd.DataFrame,
    ) -> tuple[pd.DataFrame, list[str]]:
        """Row-level OHLCV validation with canonical ordering.

        Applies validation in strict order per Req 4 AC9:

        1. Column-level coercion to ``float64`` via ``pd.to_numeric(errors="coerce")``.
        2. Duplicate timestamp deduplication keeping last occurrence.
        3. Row-level validation on deduplicated rows only.
        4. Ascending timestamp sort.

        Args:
            df: DataFrame with canonical OHLCV columns and a UTC
                ``DatetimeIndex``.

        Returns:
            Tuple of ``(valid_df, warnings_list)``.  If all rows are
            rejected, ``valid_df`` is an empty DataFrame with the
            correct columns and dtypes.

        Raises:
            ValueError: If any OHLCV column is 100% NaN after
                coercion (column name and first 3 raw samples
                reported in the error).
        """
        warnings: list[str] = []

        # ----------------------------------------------------------
        # Phase 1: Column-level coercion to float64
        # ----------------------------------------------------------
        df = self._coerce_ohlcv_columns(df)

        # ----------------------------------------------------------
        # Phase 2: Duplicate timestamp deduplication (keep last)
        # ----------------------------------------------------------
        df = self._dedup_timestamps(df)

        # ----------------------------------------------------------
        # Phase 3: Row-level validation on deduplicated rows
        # ----------------------------------------------------------
        valid_mask, warnings = self._validate_rows(df, warnings)
        valid_df = df.loc[valid_mask].copy()

        rejected_count = int((~valid_mask).sum())
        valid_count = int(valid_mask.sum())

        if rejected_count > 0:
            warnings.append(f"Rejected {rejected_count} rows, {valid_count} valid rows remaining")

        # ----------------------------------------------------------
        # Phase 4: Ascending timestamp sort
        # ----------------------------------------------------------
        if len(valid_df) > 0:
            valid_df = valid_df.sort_index()

        return valid_df, warnings

    def _coerce_ohlcv_columns(
        self,
        df: pd.DataFrame,
    ) -> pd.DataFrame:
        """Coerce all OHLCV columns to ``float64`` via ``pd.to_numeric``.

        Raises :class:`ValueError` if any column becomes 100% NaN after
        coercion, reporting the column name and first 3 raw sample values
        from the pre-coercion data.
        """
        df = df.copy()
        for col in self._OHLCV_COLS:
            raw_values = df[col].copy()
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("float64")
            if df[col].isna().all():
                samples = raw_values.head(3).tolist()
                raise ValueError(f"Column '{col}' is 100% non-numeric after coercion. First 3 raw values: {samples}")
        return df

    def _dedup_timestamps(
        self,
        df: pd.DataFrame,
    ) -> pd.DataFrame:
        """Deduplicate rows with identical timestamps, keeping last occurrence.

        Matches ``ParquetStore._merge()`` semantics where newer data wins.
        Logs at WARNING with ``[SYSTEM.DATA]`` domain if duplicates found.
        """
        dup_mask = df.index.duplicated(keep="last")
        dup_count = int(dup_mask.sum())
        if dup_count > 0:
            logger.warning(
                "Deduplicating %d duplicate timestamps (keeping last occurrence)",
                dup_count,
                extra=_DOMAIN,
            )
            df = df[~dup_mask]
        return df

    def _validate_rows(
        self,
        df: pd.DataFrame,
        warnings: list[str],
    ) -> tuple[pd.Series, list[str]]:
        """Apply row-level validation rules to each row.

        Validation checks (vectorized across all rows):

        1. OHLC: reject if NaN, Inf, -Inf, or non-positive (≤ 0).
        2. Volume: reject if NaN, Inf, -Inf, or strictly negative (< 0).
           Zero volume is permitted.
        3. OHLC relationship: reject if ``high < max(open, close)``
           or ``low > min(open, close)``.

        Returns:
            Tuple of ``(valid_mask, updated_warnings)``.
        """
        valid_mask = pd.Series(True, index=df.index)
        violation_samples: list[str] = []

        # --- Vectorized OHLC validation (NaN, Inf, non-positive) ---
        for col in self._OHLC_COLS:
            vals = df[col].to_numpy()
            bad = np.isnan(vals) | np.isinf(vals) | (vals <= 0.0)
            if bad.any():
                self._collect_price_violations(vals, bad, valid_mask, col, violation_samples)
                valid_mask &= ~bad

        # --- Vectorized volume validation (NaN, Inf, negative) ---
        vol_vals = df["volume"].to_numpy()
        bad_vol = np.isnan(vol_vals) | np.isinf(vol_vals) | (vol_vals < 0.0)
        if bad_vol.any():
            self._collect_volume_violations(vol_vals, bad_vol, valid_mask, violation_samples)
            valid_mask &= ~bad_vol

        # --- Vectorized OHLC relationship checks ---
        o = df["open"].to_numpy()
        h = df["high"].to_numpy()
        lo = df["low"].to_numpy()
        c = df["close"].to_numpy()

        max_oc = np.maximum(o, c)
        min_oc = np.minimum(o, c)

        bad_high = h < max_oc
        if bad_high.any():
            failing_indices = np.flatnonzero(bad_high & valid_mask.to_numpy())
            for row_idx in failing_indices:
                reason = f"high ({h[row_idx]}) < max(open, close) ({max_oc[row_idx]})"
                self._log_row_rejection(row_idx, "high", h[row_idx], reason)
                if len(violation_samples) < self._MAX_VALIDATION_WARNINGS:
                    violation_samples.append(f"Row {row_idx}: {reason}")
            valid_mask &= ~bad_high

        bad_low = lo > min_oc
        if bad_low.any():
            failing_indices = np.flatnonzero(bad_low & valid_mask.to_numpy())
            for row_idx in failing_indices:
                reason = f"low ({lo[row_idx]}) > min(open, close) ({min_oc[row_idx]})"
                self._log_row_rejection(row_idx, "low", lo[row_idx], reason)
                if len(violation_samples) < self._MAX_VALIDATION_WARNINGS:
                    violation_samples.append(f"Row {row_idx}: {reason}")
            valid_mask &= ~bad_low

        warnings.extend(violation_samples)
        return valid_mask, warnings

    def _collect_price_violations(
        self,
        vals: np.typing.NDArray[np.float64],
        bad_mask: np.typing.NDArray[np.bool_],
        valid_mask: pd.Series,
        col: str,
        violation_samples: list[str],
    ) -> None:
        """Log and collect warning samples for invalid price values."""
        failing_indices = np.flatnonzero(bad_mask & valid_mask.to_numpy())
        for row_idx in failing_indices:
            val = vals[row_idx]
            reason = self._classify_price_violation(val)
            self._log_row_rejection(row_idx, col, val, reason)
            if len(violation_samples) < self._MAX_VALIDATION_WARNINGS:
                violation_samples.append(f"Row {row_idx}: {col}={val!r} ({reason})")

    def _collect_volume_violations(
        self,
        vol_vals: np.typing.NDArray[np.float64],
        bad_mask: np.typing.NDArray[np.bool_],
        valid_mask: pd.Series,
        violation_samples: list[str],
    ) -> None:
        """Log and collect warning samples for invalid volume values."""
        failing_indices = np.flatnonzero(bad_mask & valid_mask.to_numpy())
        for row_idx in failing_indices:
            val = vol_vals[row_idx]
            reason = self._classify_volume_violation(val)
            self._log_row_rejection(row_idx, "volume", val, reason)
            if len(violation_samples) < self._MAX_VALIDATION_WARNINGS:
                violation_samples.append(f"Row {row_idx}: volume={val!r} ({reason})")

    @staticmethod
    def _classify_price_violation(val: float) -> str:
        """Return a human-readable reason for a price violation."""
        if np.isnan(val):
            return "NaN"
        if np.isinf(val) and val > 0:
            return "Inf"
        if np.isinf(val) and val < 0:
            return "-Inf"
        if val <= 0.0:
            return f"non-positive ({val})"
        return "unknown"  # pragma: no cover

    @staticmethod
    def _classify_volume_violation(val: float) -> str:
        """Return a human-readable reason for a volume violation."""
        if np.isnan(val):
            return "NaN"
        if np.isinf(val) and val > 0:
            return "Inf"
        if np.isinf(val) and val < 0:
            return "-Inf"
        if val < 0.0:
            return f"negative ({val})"
        return "unknown"  # pragma: no cover

    @staticmethod
    def _log_row_rejection(
        row_idx: int,
        col: str,
        val: object,
        reason: str,
    ) -> None:
        """Log a single row rejection at WARNING with ``[SYSTEM.DATA]``."""
        logger.warning(
            "Row %d rejected: %s=%r (%s)",
            row_idx,
            col,
            val,
            reason,
            extra=_DOMAIN,
        )
