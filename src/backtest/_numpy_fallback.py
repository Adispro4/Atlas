"""Pure NumPy portfolio simulator — exact mathematical parity fallback.

Provides vectorized portfolio simulation when numba/vectorbt is unavailable.
Supports both 1-D (single combination) and 2-D (n_bars x n_combos) arrays.
All operations use np.float64 exclusively — no pandas objects accepted.

Position tracking supports long, short, and long+short modes:
- Long: entry signal when flat → buy all-in, exit signal → sell to flat.
- Short: short_entry signal when flat → sell short all-in, short_exit → cover to flat.
- Both: long and short signals operate independently; only one position at a time.

No imports from src/live/, src/dashboard/, or src/notifications/.

Requirement Trace: Req 4.6, 6.1, 6.2, 6.3, 6.4, 6.5
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np


if TYPE_CHECKING:
    from numpy.typing import NDArray


__all__: list[str] = [
    "TRADE_RECORD_DTYPE",
    "simulate_portfolio",
]


TRADE_RECORD_DTYPE = np.dtype(
    [
        ("entry_bar", np.int64),
        ("exit_bar", np.int64),
        ("entry_price", np.float64),
        ("exit_price", np.float64),
        ("pnl", np.float64),
        ("return_pct", np.float64),
        ("duration_bars", np.int64),
    ]
)
"""Structured dtype for per-trade records returned by simulation."""


def _apply_slippage(price: float, direction: str, bps: float) -> float:
    """Apply slippage to a trade price.

    BUY: price * (1 + bps/10000) — adverse fill above market.
    SELL: price * (1 - bps/10000) — adverse fill below market.

    Parameters
    ----------
    price:
        The market price at the time of trade.
    direction:
        Either "BUY" or "SELL".
    bps:
        Slippage in basis points.

    Returns
    -------
    float
        The slippage-adjusted execution price.
    """
    if direction == "BUY":
        return price * (1.0 + bps / 10_000.0)
    return price * (1.0 - bps / 10_000.0)


def _compute_commission(
    trade_value: float,
    shares: float,
    rate: float,
    minimum: float,
    maximum_pct: float,
) -> float:
    """Compute commission with floor and ceiling enforcement.

    Formula: max(minimum, min(shares * rate, trade_value * maximum_pct / 100))

    Parameters
    ----------
    trade_value:
        Absolute dollar value of the trade.
    shares:
        Number of shares/contracts traded.
    rate:
        Per-share commission rate.
    minimum:
        Minimum commission floor (never charge less than this).
    maximum_pct:
        Maximum commission as percentage of trade value.

    Returns
    -------
    float
        The computed commission amount.
    """
    raw_commission = shares * rate
    cap = trade_value * maximum_pct / 100.0
    capped = min(raw_commission, cap)
    return max(minimum, capped)


def _simulate_single(  # noqa: PLR0913, PLR0915
    close: NDArray[np.float64],
    entries: NDArray[np.float64],
    exits: NDArray[np.float64],
    slippage_bps: float,
    commission_rate: float,
    commission_minimum: float,
    commission_maximum_pct: float,
    initial_capital: float,
    short_entries: NDArray[np.float64] | None = None,
    short_exits: NDArray[np.float64] | None = None,
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[Any]]:
    """Simulate a single parameter combination (1-D arrays).

    Supports three modes depending on short signal arrays:
    - Long-only (short_entries=None): buy on entry, sell on exit.
    - Short-only (entries all-False, short_entries provided): short on short_entry, cover on short_exit.
    - Long+Short (both provided): either direction when flat, only one position at a time.

    Position state machine: FLAT → LONG (on entry) or SHORT (on short_entry).
    LONG → FLAT (on exit). SHORT → FLAT (on short_exit).
    Signals for the wrong direction while in position are ignored.

    Returns
    -------
    tuple[np.ndarray, np.ndarray, np.ndarray]
        (equity_curve, trade_pnls, trade_records) where:
        - equity_curve has same length as close
        - trade_pnls contains one PnL entry per completed round-trip
        - trade_records is a structured array with TRADE_RECORD_DTYPE
    """
    n_bars = len(close)
    equity = np.empty(n_bars, dtype=np.float64)
    trade_pnls_list: list[float] = []
    trade_records_list: list[tuple[int, int, float, float, float, float, int]] = []

    has_shorts = short_entries is not None and short_exits is not None

    cash = initial_capital
    position_qty = 0.0  # positive for long, positive for short (absolute qty)
    position_side = 0  # 0=flat, 1=long, -1=short
    entry_price = 0.0
    entry_bar = -1
    entry_commission = 0.0

    for i in range(n_bars):
        current_price = close[i]

        # ── LONG ENTRY (only when flat) ──
        if entries[i] and position_side == 0:
            fill_price = _apply_slippage(current_price, "BUY", slippage_bps)
            entry_commission = _compute_commission(
                trade_value=cash,
                shares=cash / fill_price,
                rate=commission_rate,
                minimum=commission_minimum,
                maximum_pct=commission_maximum_pct,
            )
            investable = cash - entry_commission
            position_qty = investable / fill_price
            cash = 0.0
            entry_price = fill_price
            entry_bar = i
            position_side = 1

        # ── LONG EXIT (only when long) ──
        elif exits[i] and position_side == 1:
            fill_price = _apply_slippage(current_price, "SELL", slippage_bps)
            proceeds = position_qty * fill_price
            exit_commission = _compute_commission(
                trade_value=proceeds,
                shares=position_qty,
                rate=commission_rate,
                minimum=commission_minimum,
                maximum_pct=commission_maximum_pct,
            )
            pnl = (fill_price - entry_price) * position_qty - entry_commission - exit_commission
            capital_deployed = position_qty * entry_price + entry_commission
            return_pct = (pnl / capital_deployed) * 100.0 if capital_deployed > 0.0 else 0.0
            duration = i - entry_bar

            trade_pnls_list.append(pnl)
            trade_records_list.append((entry_bar, i, entry_price, fill_price, pnl, return_pct, duration))

            cash = proceeds - exit_commission
            position_qty = 0.0
            position_side = 0
            entry_price = 0.0
            entry_bar = -1
            entry_commission = 0.0

        # ── SHORT ENTRY (only when flat and shorts enabled) ──
        elif has_shorts and short_entries[i] and position_side == 0:  # type: ignore[index]
            # Short sell: sell borrowed shares at market - slippage
            fill_price = _apply_slippage(current_price, "SELL", slippage_bps)
            # Determine position size: same all-in logic using current cash as collateral
            entry_commission = _compute_commission(
                trade_value=cash,
                shares=cash / fill_price,
                rate=commission_rate,
                minimum=commission_minimum,
                maximum_pct=commission_maximum_pct,
            )
            investable = cash - entry_commission
            position_qty = investable / fill_price
            # Cash increases by short sale proceeds (collateral + proceeds model)
            cash = cash + position_qty * fill_price - entry_commission
            entry_price = fill_price
            entry_bar = i
            position_side = -1

        # ── SHORT EXIT / COVER (only when short) ──
        elif has_shorts and short_exits[i] and position_side == -1:  # type: ignore[index]
            # Buy to cover: buy at market + slippage
            fill_price = _apply_slippage(current_price, "BUY", slippage_bps)
            cover_cost = position_qty * fill_price
            exit_commission = _compute_commission(
                trade_value=cover_cost,
                shares=position_qty,
                rate=commission_rate,
                minimum=commission_minimum,
                maximum_pct=commission_maximum_pct,
            )
            # Short PnL: profit when price drops (entry_price - exit_price) * qty
            pnl = (entry_price - fill_price) * position_qty - entry_commission - exit_commission
            capital_deployed = position_qty * entry_price + entry_commission
            return_pct = (pnl / capital_deployed) * 100.0 if capital_deployed > 0.0 else 0.0
            duration = i - entry_bar

            trade_pnls_list.append(pnl)
            trade_records_list.append((entry_bar, i, entry_price, fill_price, pnl, return_pct, duration))

            cash = cash - cover_cost - exit_commission
            position_qty = 0.0
            position_side = 0
            entry_price = 0.0
            entry_bar = -1
            entry_commission = 0.0

        # ── Mark-to-market equity ──
        if position_side == 1:
            # Long: equity = cash (0) + position value
            equity[i] = cash + position_qty * current_price
        elif position_side == -1:
            # Short: equity = cash (includes sale proceeds) - liability to cover
            equity[i] = cash - position_qty * current_price
        else:
            equity[i] = cash

    trade_pnls = np.array(trade_pnls_list, dtype=np.float64)
    trade_records = (
        np.array(trade_records_list, dtype=TRADE_RECORD_DTYPE)
        if trade_records_list
        else np.empty(0, dtype=TRADE_RECORD_DTYPE)
    )

    return equity, trade_pnls, trade_records


def simulate_portfolio(  # noqa: PLR0913
    close: NDArray[np.float64],
    entries: NDArray[np.float64],
    exits: NDArray[np.float64],
    slippage_bps: float,
    commission_rate: float,
    commission_minimum: float,
    commission_maximum_pct: float,
    initial_capital: float = 100_000.0,
    short_entries: NDArray[np.float64] | None = None,
    short_exits: NDArray[np.float64] | None = None,
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[Any]]:
    """Simulate portfolio with friction applied. Supports long, short, and both.

    Supports both 1-D (single combo) and 2-D (n_bars x n_combos) arrays.
    For 2-D input, each column is simulated independently.

    Parameters
    ----------
    close:
        Price array. 1-D shape (n_bars,) or 2-D shape (n_bars, n_combos).
    entries:
        Boolean long entry signal array. Same shape as close.
    exits:
        Boolean long exit signal array. Same shape as close.
    slippage_bps:
        Slippage in basis points per side.
    commission_rate:
        Per-share commission rate.
    commission_minimum:
        Minimum commission floor.
    commission_maximum_pct:
        Maximum commission as percentage of trade value.
    initial_capital:
        Starting capital for each simulation. Default 100,000.
    short_entries:
        Boolean short entry signal array. None for long-only mode.
    short_exits:
        Boolean short exit signal array. None for long-only mode.

    Returns
    -------
    tuple[np.ndarray, np.ndarray, np.ndarray]
        For 1-D input: (equity_curve, trade_pnls, trade_records)
        For 2-D input: (equity_curves shape (n_bars, n_combos), trade_pnls,
                        trade_records) — pnls and records are for the LAST column.
    """
    close = np.asarray(close, dtype=np.float64)
    entries = np.asarray(entries, dtype=np.bool_)
    exits = np.asarray(exits, dtype=np.bool_)

    s_entries: NDArray[np.float64] | None = None
    s_exits: NDArray[np.float64] | None = None
    if short_entries is not None and short_exits is not None:
        s_entries = np.asarray(short_entries, dtype=np.bool_)
        s_exits = np.asarray(short_exits, dtype=np.bool_)

    if close.ndim == 1:
        return _simulate_single(
            close,
            entries,
            exits,
            slippage_bps,
            commission_rate,
            commission_minimum,
            commission_maximum_pct,
            initial_capital,
            short_entries=s_entries,
            short_exits=s_exits,
        )

    # 2-D case: (n_bars, n_combos)
    n_bars, n_combos = close.shape
    equity_curves = np.empty((n_bars, n_combos), dtype=np.float64)
    all_trade_pnls: list[NDArray[np.float64]] = []
    all_trade_records: list[NDArray[np.float64]] = []

    for col in range(n_combos):
        col_s_entries = s_entries[:, col] if s_entries is not None else None
        col_s_exits = s_exits[:, col] if s_exits is not None else None

        eq, pnls, records = _simulate_single(
            close[:, col] if close.ndim > 1 else close,
            entries[:, col],
            exits[:, col],
            slippage_bps,
            commission_rate,
            commission_minimum,
            commission_maximum_pct,
            initial_capital,
            short_entries=col_s_entries,
            short_exits=col_s_exits,
        )
        equity_curves[:, col] = eq
        all_trade_pnls.append(pnls)
        all_trade_records.append(records)

    last_trade_pnls = all_trade_pnls[-1] if all_trade_pnls else np.array([], dtype=np.float64)
    last_trade_records = all_trade_records[-1] if all_trade_records else np.empty(0, dtype=TRADE_RECORD_DTYPE)
    return equity_curves, last_trade_pnls, last_trade_records
