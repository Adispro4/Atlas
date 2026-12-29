# Feature: live-market-data-feed-bar-aggregator
# Task 3.4: TimeframeAggregator — OHLCV fold with cross-timeframe verification
"""Multi-timeframe OHLCV aggregation with cross-timeframe verification.

Folds completed base bars into higher-timeframe bars (e.g. 5m → 15m,
1h, 4h, 1 day) using deterministic OHLCV aggregation rules.  Performs
cross-timeframe verification on every emission using
``math.isclose(rel_tol=1e-10)`` per ``data_pipeline.md`` §11.

One instance per contract, managing all target timeframes for that
contract.  Accessed only from the asyncio thread — no locking required.
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any

from src.core.const import BAR_PERIOD_SECONDS, BAR_SIZE_MINUTES, VALID_BAR_SIZES
from src.core.errors import ConfigurationError


if TYPE_CHECKING:
    from collections.abc import Callable

__all__: list[str] = ["TimeframeAggregator"]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# Verification tolerance per data_pipeline.md §11
_VERIFY_REL_TOL: float = 1e-10


class TimeframeAggregator:
    """Multi-timeframe OHLCV fold with cross-timeframe verification.

    One instance per contract, managing all target timeframes for that contract.

    Parameters
    ----------
    con_id : int
        IBKR conId.
    symbol : str
        Human-readable symbol for logging.
    base_bar_interval : str
        From ``config.data.base_bar_interval`` (e.g. ``"5 mins"``).
    aggregation_targets : list[str]
        From ``config.data.aggregation_targets``
        (e.g. ``["15 mins", "1 hour", "1 day"]``).
    rth_session_minutes : float
        RTH minutes per trading day for this contract (e.g. 390.0 for US equity).
    on_aggregated_bar : Callable[[int, str, dict[str, Any]], None]
        Callback with ``(con_id, timeframe, bar_dict)`` on verified emission.
    on_verification_failure : Callable[[int, str, str], None]
        Callback with ``(con_id, timeframe, failure_message)`` when
        verification fails twice (after re-aggregation).  FeedManager
        uses this to pause affected strategies.

    Raises
    ------
    ConfigurationError
        If any target is not in ``VALID_BAR_SIZES``, or target period is
        not an exact integer multiple of base period, or RTH is not an
        exact multiple for daily.
    """

    def __init__(
        self,
        con_id: int,
        symbol: str,
        base_bar_interval: str,
        aggregation_targets: list[str],
        rth_session_minutes: float,
        on_aggregated_bar: Callable[[int, str, dict[str, Any]], None],
        on_verification_failure: Callable[[int, str, str], None],
    ) -> None:
        self._con_id = con_id
        self._symbol = symbol
        self._base_bar_interval = base_bar_interval
        self._on_aggregated_bar = on_aggregated_bar
        self._on_verification_failure = on_verification_failure

        # Validate base bar interval
        if base_bar_interval not in VALID_BAR_SIZES:
            msg = f"Base bar interval {base_bar_interval!r} not in VALID_BAR_SIZES for {symbol} (conId={con_id})"
            raise ConfigurationError(msg)

        base_period = BAR_PERIOD_SECONDS[base_bar_interval]
        base_minutes = BAR_SIZE_MINUTES[base_bar_interval]

        # Compute constituent counts per target, with validation
        self._constituents_needed: dict[str, int] = {}
        self._targets_excluding_base: list[str] = []

        for target in aggregation_targets:
            if target not in VALID_BAR_SIZES:
                msg = f"Aggregation target {target!r} not in VALID_BAR_SIZES for {symbol} (conId={con_id})"
                raise ConfigurationError(msg)

            if target == base_bar_interval:
                # Passthrough — no buffering needed
                self._constituents_needed[target] = 1
                continue

            if target == "1 day":
                # Daily: use RTH session minutes / base minutes
                if base_minutes <= 0:
                    msg = (
                        f"Base bar interval {base_bar_interval!r} has non-positive minutes "
                        f"({base_minutes}) for {symbol} (conId={con_id})"
                    )
                    raise ConfigurationError(msg)

                count_float = rth_session_minutes / base_minutes
                count = round(count_float)

                if not math.isclose(count_float, count, rel_tol=1e-9):
                    msg = (
                        f"RTH session minutes ({rth_session_minutes}) is not an exact "
                        f"integer multiple of base bar duration ({base_minutes} min) "
                        f"for daily target. Got {count_float:.6f} for {symbol} (conId={con_id})"
                    )
                    raise ConfigurationError(msg)

                self._constituents_needed[target] = count
                self._targets_excluding_base.append(target)
            else:
                # Intraday: target period must be exact multiple of base period
                target_period = BAR_PERIOD_SECONDS[target]

                if target_period % base_period != 0:
                    msg = (
                        f"Target {target!r} period ({target_period}s) is not an exact "
                        f"integer multiple of base period ({base_period}s) "
                        f"for {symbol} (conId={con_id})"
                    )
                    raise ConfigurationError(msg)

                self._constituents_needed[target] = target_period // base_period
                self._targets_excluding_base.append(target)

        # Aggregation buffers: target → list of constituent bars
        self._buffers: dict[str, list[dict[str, Any]]] = {target: [] for target in self._targets_excluding_base}

        # Track last bar timestamp per target for out-of-order detection
        self._last_bar_timestamp: dict[str, Any] = {}

    # ── Public API ──────────────────────────────────────────────────────

    def on_base_bar(self, bar: dict[str, Any]) -> None:
        """Accept a completed base bar and fold into aggregation buffers.

        For each target timeframe:
          1. If target == base: pass through directly (no buffering).
          2. Append to constituent buffer.
          3. If buffer full (N constituents): fold, verify, emit.

        Discards bars with invalid OHLCV values (NaN, Inf, negative, high < low)
        with WARNING log.  Discards out-of-order bars with WARNING log.
        """
        # Validate bar OHLCV
        if not self._is_valid_bar(bar):
            return

        bar_ts = bar["timestamp"]

        for target, needed in self._constituents_needed.items():
            if target == self._base_bar_interval:
                # Passthrough: deliver base bars directly
                self._on_aggregated_bar(self._con_id, target, bar)
                continue

            # Out-of-order check
            last_ts = self._last_bar_timestamp.get(target)
            if last_ts is not None and bar_ts <= last_ts:
                logger.warning(
                    "Out-of-order bar for %s (conId=%d) target %s: expected after %s, got %s — discarding",
                    self._symbol,
                    self._con_id,
                    target,
                    last_ts,
                    bar_ts,
                    extra=_DOMAIN,
                )
                continue

            self._last_bar_timestamp[target] = bar_ts

            # Append to buffer
            buf = self._buffers[target]
            buf.append(bar)

            # Check if buffer full
            if len(buf) >= needed:
                self._fold_verify_emit(target, buf[:needed])
                # Clear the consumed constituents
                del buf[:needed]

    def reset_buffers(self) -> None:
        """Clear all aggregation buffers (used after gap-fill re-aggregation)."""
        for target in self._buffers:
            self._buffers[target].clear()
        self._last_bar_timestamp.clear()

    @property
    def is_daily_bar_in_progress(self) -> bool:
        """Whether the daily aggregation buffer has any constituents (Req 11.1)."""
        daily_buf = self._buffers.get("1 day")
        if daily_buf is None:
            return False
        return len(daily_buf) > 0

    # ── Internal ────────────────────────────────────────────────────────

    def _fold_verify_emit(self, target: str, constituents: list[dict[str, Any]]) -> None:
        """Fold, verify, and emit an aggregated bar.

        On first verification failure: log CRITICAL, re-aggregate, verify again.
        On second failure: log CRITICAL, call on_verification_failure callback,
        discard constituents.
        """
        aggregated = self._fold(constituents)

        if self._verify(aggregated, constituents):
            self._on_aggregated_bar(self._con_id, target, aggregated)
            return

        # First verification failure — re-aggregate
        logger.critical(
            "Cross-timeframe verification FAILED for %s (conId=%d) target %s — "
            "re-aggregating from retained constituents",
            self._symbol,
            self._con_id,
            target,
            extra=_DOMAIN,
        )

        re_aggregated = self._fold(constituents)

        if self._verify(re_aggregated, constituents):
            self._on_aggregated_bar(self._con_id, target, re_aggregated)
            return

        # Second failure — unrecoverable
        failure_msg = (
            f"Re-aggregation failed for {self._symbol} (conId={self._con_id}) "
            f"target {target}: cross-timeframe verification failed twice"
        )
        logger.critical(
            "%s",
            failure_msg,
            extra=_DOMAIN,
        )
        self._on_verification_failure(self._con_id, target, failure_msg)

    def _fold(self, constituents: list[dict[str, Any]]) -> dict[str, Any]:
        """Deterministic OHLCV fold.

        open   = constituents[0]["open"]
        high   = max(b["high"] for b in constituents)
        low    = min(b["low"] for b in constituents)
        close  = constituents[-1]["close"]
        volume = sum(b["volume"] for b in constituents)
        timestamp = constituents[0]["timestamp"]
        synthetic = all(b["synthetic"] for b in constituents)
        """
        return {
            "type": "bar",
            "con_id": self._con_id,
            "symbol": self._symbol,
            "timeframe": "",  # Set by FeedManager
            "timestamp": constituents[0]["timestamp"],
            "open": constituents[0]["open"],
            "high": max(b["high"] for b in constituents),
            "low": min(b["low"] for b in constituents),
            "close": constituents[-1]["close"],
            "volume": sum(b["volume"] for b in constituents),
            "synthetic": all(b["synthetic"] for b in constituents),
        }

    def _verify(
        self,
        aggregated: dict[str, Any],
        constituents: list[dict[str, Any]],
    ) -> bool:
        """Cross-timeframe verification using ``math.isclose(rel_tol=1e-10)``.

        Checks all 5 OHLCV fields against the deterministic fold of the
        retained constituent bars.  Returns True if all pass.
        """
        expected_open = constituents[0]["open"]
        expected_high = max(b["high"] for b in constituents)
        expected_low = min(b["low"] for b in constituents)
        expected_close = constituents[-1]["close"]
        expected_volume = sum(b["volume"] for b in constituents)

        checks = [
            ("open", aggregated["open"], expected_open),
            ("high", aggregated["high"], expected_high),
            ("low", aggregated["low"], expected_low),
            ("close", aggregated["close"], expected_close),
            ("volume", aggregated["volume"], expected_volume),
        ]

        all_pass = True
        for field_name, actual, expected in checks:
            # Handle zero values: isclose with rel_tol can't compare to 0
            if expected == 0.0 and actual == 0.0:
                continue
            if expected == 0.0 or actual == 0.0:
                # One is zero, the other isn't — fail
                logger.critical(
                    "Verification FAILED for %s (conId=%d): %s expected=%r actual=%r",
                    self._symbol,
                    self._con_id,
                    field_name,
                    expected,
                    actual,
                    extra=_DOMAIN,
                )
                all_pass = False
                continue
            if not math.isclose(actual, expected, rel_tol=_VERIFY_REL_TOL):
                logger.critical(
                    "Verification FAILED for %s (conId=%d): %s expected=%r actual=%r",
                    self._symbol,
                    self._con_id,
                    field_name,
                    expected,
                    actual,
                    extra=_DOMAIN,
                )
                all_pass = False

        return all_pass

    def _is_valid_bar(self, bar: dict[str, Any]) -> bool:
        """Validate bar OHLCV values.  Returns False and logs WARNING on invalid."""
        for field in ("open", "high", "low", "close"):
            val = bar.get(field)
            if val is None or not math.isfinite(val) or val <= 0.0:
                logger.warning(
                    "Invalid bar %s=%r for %s (conId=%d) — discarding",
                    field,
                    val,
                    self._symbol,
                    self._con_id,
                    extra=_DOMAIN,
                )
                return False

        vol = bar.get("volume")
        if vol is None or not math.isfinite(vol) or vol < 0.0:
            logger.warning(
                "Invalid bar volume=%r for %s (conId=%d) — discarding",
                vol,
                self._symbol,
                self._con_id,
                extra=_DOMAIN,
            )
            return False

        if bar["high"] < bar["low"]:
            logger.warning(
                "Invalid bar high=%r < low=%r for %s (conId=%d) — discarding",
                bar["high"],
                bar["low"],
                self._symbol,
                self._con_id,
                extra=_DOMAIN,
            )
            return False

        return True
