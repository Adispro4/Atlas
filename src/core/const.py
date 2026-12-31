"""System-wide constants.

All module-level assignments use typing.Final and UPPER_SNAKE_CASE.
No imports from src/live/, src/backtest/, or src/dashboard/.
"""

import re
from datetime import timedelta
from typing import Final


__all__: list[str] = [
    "BAR_PERIOD_SECONDS",
    "BAR_SIZE_MINUTES",
    "DURATION_STR_MAP",
    "EXTRA_BARS",
    "FIRST_LIVE_REQUEST_ID",
    "KILL_SWITCH_DIR",
    "MAX_DURATION_MAP",
    "MIN_SUPPORTED_SERVER_VERSION",
    "NAME_MAX_LENGTH",
    "NAME_PATTERN",
    "ORPHAN_STRATEGY_NAME",
    "PAUSED_BY_OPERATOR",
    "RANKING_DEFAULT_LOOKBACK",
    "RANKING_MAX_LOOKBACK",
    "RANKING_VALID_LOOKBACK_KEYS",
    "RANKING_VALID_WEIGHT_KEYS",
    "RTH_MINUTES_PER_DAY",
    "STOP_ENTRY_TYPES",
    "SYMBOL_PATTERN",
    "VALID_BAR_SIZES",
    "WORKING_ORDER_STATUSES",
]

MIN_SUPPORTED_SERVER_VERSION: Final[int] = 176
"""Minimum TWS server version the system will connect to.

Corresponds to TWS Build 10.19+ / IB Gateway 10.19+.
Verified: 2024-06-01. Server versions below this lack required
API features (e.g., extended error callback signature with errorTime).
If the connected TWS reports a version below this constant,
the gateway MUST log CRITICAL and disconnect immediately.
"""

# ---------------------------------------------------------------------------
# Kill switch lockfile location (execution-live.md §3)
# ---------------------------------------------------------------------------

KILL_SWITCH_DIR: Final[str] = "data"
"""Runtime directory holding the ``KILLSWITCH_{MODE}`` lockfiles.

Relative to the working directory, next to the live state databases. The
operator deletes the lockfile by hand to re-enable a mode after a trigger.
"""

# ---------------------------------------------------------------------------
# Strategy Naming — canonical pattern and length limit (contracts.md §2)
# ---------------------------------------------------------------------------

NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]*$")
"""Canonical regex for validating strategy names.

Matches lowercase-letter start followed by zero or more lowercase
alphanumeric or underscore characters.  Length enforcement is via
``NAME_MAX_LENGTH`` (checked separately).

Source: contracts.md §2 — ``[a-z][a-z0-9_]*``, 1-64 chars.
"""

EXTRA_BARS: Final[int] = 50
"""Daily bars given to a strategy beyond its warm-up, live and in the strategy backtest."""

NAME_MAX_LENGTH: Final[int] = 64
"""Maximum character length for a strategy name (contracts.md §2)."""


SYMBOL_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Z0-9._-]{1,20}$")
"""Canonical regex for validating trading symbol / instrument tickers.

Matches 1-20 characters of uppercase alphanumeric, dots, underscores,
or hyphens.  Used system-wide to enforce a single consistent symbol
format across CLI, backtest, execution, and dashboard layers.

Source: Track C audit (C-23) — unifies six divergent local patterns.
"""


ORPHAN_STRATEGY_NAME: Final[str] = "orphan"
"""Strategy name assigned to broker-reported positions that have no matching
virtual ledger entry during boot reconciliation (auto-adopt policy).

Used by ``BootReconciler._apply_adoption()`` to park unrecognised physical
positions in the virtual ledger under a well-known sentinel name so they
remain risk-monitored until the operator resolves them.
"""

# ---------------------------------------------------------------------------
# IBKR Historical Data — Duration / BarSize compatibility constants
# Source: ibkr_market_data.md §3 Duration/BarSize Compatibility Matrix
# ---------------------------------------------------------------------------

MAX_DURATION_MAP: Final[dict[str, timedelta]] = {
    # --- Sub-minute ---
    "1 sec": timedelta(seconds=1800),
    "5 secs": timedelta(hours=1),
    "10 secs": timedelta(hours=4),
    "15 secs": timedelta(hours=4),
    "30 secs": timedelta(hours=8),
    # --- Minute ---
    "1 min": timedelta(weeks=1),
    "2 mins": timedelta(weeks=1),
    "3 mins": timedelta(weeks=1),
    "5 mins": timedelta(weeks=1),
    "10 mins": timedelta(weeks=1),
    "15 mins": timedelta(weeks=2),
    "20 mins": timedelta(weeks=2),
    "30 mins": timedelta(days=30),
    # --- Hour ---
    "1 hour": timedelta(days=30),
    "2 hours": timedelta(days=30),
    "3 hours": timedelta(days=30),
    "4 hours": timedelta(days=30),
    "8 hours": timedelta(days=30),
    # --- Day and above ---
    "1 day": timedelta(days=30),
    "1 week": timedelta(days=30),
    "1 month": timedelta(days=30),
}
"""Maximum allowable request duration per IBKR bar size setting.

Used by the historical data downloader's chunking engine to segment
arbitrary date-range requests into compliant reqHistoricalData calls.
Each entry maps the barSizeSetting string to the largest timedelta
that IBKR will accept in a single request for that resolution.

Keys are the exact strings passed to reqHistoricalData(barSizeSetting=...).
Values are timedeltas representing the ceiling for durationStr.

Source: https://interactivebrokers.github.io/tws-api/historical_bars.html
"""

DURATION_STR_MAP: Final[dict[str, str]] = {
    # --- Sub-minute ---
    "1 sec": "1800 S",
    "5 secs": "3600 S",
    "10 secs": "14400 S",
    "15 secs": "14400 S",
    "30 secs": "28800 S",
    # --- Minute ---
    "1 min": "1 W",
    "2 mins": "1 W",
    "3 mins": "1 W",
    "5 mins": "1 W",
    "10 mins": "1 W",
    "15 mins": "2 W",
    "20 mins": "2 W",
    "30 mins": "1 M",
    # --- Hour ---
    "1 hour": "1 M",
    "2 hours": "1 M",
    "3 hours": "1 M",
    "4 hours": "1 M",
    "8 hours": "1 M",
    # --- Day and above ---
    "1 day": "1 M",
    "1 week": "1 M",
    "1 month": "1 M",
}
"""IBKR durationStr argument per bar size setting.

Each value is the literal string passed as the durationStr parameter
to reqHistoricalData when requesting the maximum compliant window for
that bar size. Values correspond 1-to-1 with MAX_DURATION_MAP keys.

Reference: ibkr_market_data.md §3 — chunking strategy.
"""

VALID_BAR_SIZES: Final[frozenset[str]] = frozenset(MAX_DURATION_MAP.keys())
"""Closed set of all IBKR-supported barSizeSetting strings.

Derived from MAX_DURATION_MAP to guarantee the two structures remain
permanently in sync. Any bar size not present in this frozenset is
invalid and must be rejected at Pydantic validation time.

Contains 21 members matching the IBKR API specification.
Source: https://interactivebrokers.github.io/tws-api/historical_bars.html
"""

# ---------------------------------------------------------------------------
# Bar period in seconds — used by normalizer for expected timestamp generation
# ---------------------------------------------------------------------------

BAR_PERIOD_SECONDS: Final[dict[str, int]] = {
    # --- Sub-minute ---
    "1 sec": 1,
    "5 secs": 5,
    "10 secs": 10,
    "15 secs": 15,
    "30 secs": 30,
    # --- Minute ---
    "1 min": 60,
    "2 mins": 120,
    "3 mins": 180,
    "5 mins": 300,
    "10 mins": 600,
    "15 mins": 900,
    "20 mins": 1200,
    "30 mins": 1800,
    # --- Hour ---
    "1 hour": 3600,
    "2 hours": 7200,
    "3 hours": 10800,
    "4 hours": 14400,
    "8 hours": 28800,
    # --- Day and above ---
    "1 day": 86400,
    "1 week": 604800,
    "1 month": 2592000,
}
"""Period in seconds for each IBKR bar size setting.

Used by the DataNormalizer to compute expected bar timestamps within
trading sessions without fragile string parsing.

For intraday bar sizes, the value is the exact interval between
successive bar open timestamps.  For ``"1 day"``, ``"1 week"``, and
``"1 month"``, the values are nominal (24h, 7d, 30d respectively) and
require special handling in the normalizer (one timestamp per session
start rather than fixed-interval stepping).

Keys match VALID_BAR_SIZES exactly.
"""

# ---------------------------------------------------------------------------
# Bar duration in minutes — used by metrics computation and equity curve
# downsampling in backtest modules (stress_test, correlation, zipline engine)
# ---------------------------------------------------------------------------

RTH_MINUTES_PER_DAY: Final[float] = 390.0
"""Regular Trading Hours minutes per US equity session (6.5 hours x 60)."""

BAR_SIZE_MINUTES: Final[dict[str, float]] = {
    # --- Sub-minute ---
    "1 sec": 1.0 / 60.0,
    "5 secs": 5.0 / 60.0,
    "10 secs": 10.0 / 60.0,
    "15 secs": 15.0 / 60.0,
    "30 secs": 0.5,
    # --- Minute ---
    "1 min": 1.0,
    "2 mins": 2.0,
    "3 mins": 3.0,
    "5 mins": 5.0,
    "10 mins": 10.0,
    "15 mins": 15.0,
    "20 mins": 20.0,
    "30 mins": 30.0,
    # --- Hour ---
    "1 hour": 60.0,
    "2 hours": 120.0,
    "3 hours": 180.0,
    "4 hours": 240.0,
    "8 hours": 480.0,
    # --- Day and above ---
    "1 day": RTH_MINUTES_PER_DAY,
    "1 week": 1950.0,
    "1 month": 8190.0,
}
"""Duration in trading minutes for each IBKR bar size setting.

Used by MetricsCalculator (annualization), equity curve downsampling
(bars-per-day for intraday → daily conversion), and similar computations
that need to convert a bar-size string into a numeric duration.

For ``"1 day"`` the value is RTH_MINUTES_PER_DAY (390 = 6.5h x 60) rather
than calendar minutes, since equity backtests operate on trading hours only.
Similarly ``"1 week"`` = 5 x 390 and ``"1 month"`` ~ 21 x 390.

Default fallback for unknown sizes: callers should use
``BAR_SIZE_MINUTES.get(bar_size, 5.0)`` to match prior behaviour.

Keys match VALID_BAR_SIZES exactly.
"""

# ---------------------------------------------------------------------------
# Ranking Engine — shared constants used by src/core/config.py,
# src/core/ranking.py, and src/execution/ranking.py (deduplicated per T2-4)
# ---------------------------------------------------------------------------

RANKING_VALID_WEIGHT_KEYS: Final[frozenset[str]] = frozenset({"momentum", "strength", "vol_adj_return"})
"""Valid weight key names for the ranking engine composite score."""

RANKING_VALID_LOOKBACK_KEYS: Final[frozenset[str]] = frozenset(
    {
        "momentum_period",
        "strength_rsi_period",
        "strength_adx_period",
        "vol_adj_atr_period",
        "vol_adj_return_period",
    }
)
"""Valid lookback period key names for the ranking engine."""

RANKING_MAX_LOOKBACK: Final[int] = 500
"""Maximum allowed lookback period for any ranking component."""

RANKING_DEFAULT_LOOKBACK: Final[int] = 14
"""Default lookback period used when a lookback key is missing."""

FIRST_LIVE_REQUEST_ID: Final[int] = 1_000_000_000
"""First request ID used by ``live.py``.

IBKR reports errors with one number that is either a request ID or an order
ID. Order IDs stay below this value, so an error can always be matched to the
right one. IBKR's IDs are signed 32-bit, so there is room for a billion more.
"""

WORKING_ORDER_STATUSES: Final[tuple[str, ...]] = ("PENDING_SUBMIT", "SUBMITTED", "PARTIAL_FILL", "PENDING_CANCEL")
"""Order statuses in ``order_audit`` that can still lead to a fill."""

PAUSED_BY_OPERATOR = "paused by the operator"
"""Reason that is stored when the operator pauses a strategy. The incident reports know it."""

STOP_ENTRY_TYPES: Final[tuple[str, ...]] = ("STP LMT", "STP")
"""Types of an entry that waits for a level, with and without a price limit. A stop-loss is a ``STP`` with a parent."""
