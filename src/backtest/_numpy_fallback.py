"""Pure NumPy portfolio simulator — exact mathematical parity fallback.

Provides vectorized portfolio simulation when numba/vectorbt is unavailable.
Supports both 1-D (single combination) and 2-D (n_bars x n_combos) arrays.
All operations use np.float64 exclusively — no pandas objects accepted.

Fills
-----
A signal is read on the close of a bar and the order fills at the OPEN of the
bar after it; a signal on the last bar does not trade. Equity is marked at the
close. There are no stop-losses or targets here.

Position tracking supports long, short, and long+short modes:
- Long: entry signal when flat → buy all-in, exit signal → sell to flat.
- Short: short_entry signal when flat → sell short all-in, short_exit → cover to flat.
- Both: long and short signals operate independently; only one position at a time.

No imports from src/live/, src/dashboard/, or src/notifications/.

Requirement Trace: Req 4.6, 6.1, 6.2, 6.3, 6.4, 6.5
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

import numpy as np


if TYPE_CHECKING:
    from numpy.typing import NDArray


__all__: list[str] = [
    "TRADE_RECORD_DTYPE",
    "SimulationRun",
    "simulate_next_open",
    "simulate_orders",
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


class SimulationRun(NamedTuple):
    """One simulated combination.

    ``fees`` holds the commission of the order filled on each bar, and the four
    flag arrays mark the bars on which an order was filled.
    """

    equity: NDArray[np.float64]
    trade_pnls: NDArray[np.float64]
    trade_records: NDArray[Any]
    fees: NDArray[np.float64]
    long_entries: NDArray[np.bool_]
    long_exits: NDArray[np.bool_]
    short_entries: NDArray[np.bool_]
    short_exits: NDArray[np.bool_]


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
    model: str = "per_share",
) -> float:
    """Commission of one order, as ``CommissionRule`` in ``daily_fills`` computes it.

    The rate is per share or contract, or in hundredths of a percent of the
    value for the model ``basis_points``. The minimum applies first and the
    maximum after it, so a very small order costs less than the minimum.

    Parameters
    ----------
    trade_value:
        Absolute dollar value of the trade.
    shares:
        Number of shares/contracts traded.
    rate:
        Commission rate, in the unit that *model* gives it.
    minimum:
        Minimum commission per order.
    maximum_pct:
        Maximum commission as percentage of trade value. 0 means no maximum.
    model:
        ``TransactionCostConfig.model``.

    Returns
    -------
    float
        The computed commission amount.
    """
    by_rate = trade_value * rate / 10_000.0 if model == "basis_points" else shares * rate
    cost = max(by_rate, minimum)
    return min(cost, trade_value * maximum_pct / 100.0) if maximum_pct else cost


def _all_in_quantity(
    cash: float,
    price: float,
    rate: float,
    minimum: float,
    maximum_pct: float,
    model: str,
) -> float:
    """The quantity whose value plus its own commission is *cash*. 0 if *cash* buys nothing."""
    unit = price * rate / 10_000.0 if model == "basis_points" else rate
    quantity = min(cash / (price + unit), (cash - minimum) / price)
    if maximum_pct:
        quantity = max(quantity, cash / (price * (1.0 + maximum_pct / 100.0)))
    return max(quantity, 0.0)


def simulate_orders(  # noqa: PLR0913, PLR0915
    fill_prices: NDArray[np.float64],
    close: NDArray[np.float64],
    entries: NDArray[Any],
    exits: NDArray[Any],
    slippage_bps: float,
    commission_rate: float,
    commission_minimum: float,
    commission_maximum_pct: float,
    initial_capital: float = 100_000.0,
    short_entries: NDArray[Any] | None = None,
    short_exits: NDArray[Any] | None = None,
    commission_model: str = "per_share",
) -> SimulationRun:
    """Simulate one combination, filling each flag on its own bar at *fill_prices*.

    The flags are orders, not signals: use :func:`simulate_next_open` for
    signals read on a close. Only a close-fill run passes the closes as
    *fill_prices*.

    Supports three modes depending on short signal arrays:
    - Long-only (short_entries=None): buy on entry, sell on exit.
    - Short-only (entries all-False, short_entries provided): short on short_entry, cover on short_exit.
    - Long+Short (both provided): either direction when flat, only one position at a time.

    Position state machine: FLAT → LONG (on entry) or SHORT (on short_entry).
    LONG → FLAT (on exit). SHORT → FLAT (on short_exit).
    Signals for the wrong direction while in position are ignored.
    """
    n_bars = len(close)
    equity = np.empty(n_bars, dtype=np.float64)
    fees = np.zeros(n_bars, dtype=np.float64)
    filled = np.zeros((4, n_bars), dtype=np.bool_)  # long entry, long exit, short entry, short exit
    trade_pnls_list: list[float] = []
    trade_records_list: list[tuple[int, int, float, float, float, float, int]] = []

    has_shorts = short_entries is not None and short_exits is not None

    cash = initial_capital
    position_qty = 0.0  # positive for long, positive for short (absolute qty)
    position_side = 0  # 0=flat, 1=long, -1=short
    entry_price = 0.0
    entry_bar = -1
    entry_commission = 0.0

    def commission(quantity: float, price: float) -> float:
        return _compute_commission(
            trade_value=quantity * price,
            shares=quantity,
            rate=commission_rate,
            minimum=commission_minimum,
            maximum_pct=commission_maximum_pct,
            model=commission_model,
        )

    for i in range(n_bars):
        # ── ENTRY (only when flat) ──
        wants_long = position_side == 0 and bool(entries[i])
        wants_short = position_side == 0 and not wants_long and has_shorts and bool(short_entries[i])  # type: ignore[index]
        if wants_long or wants_short:
            fill_price = _apply_slippage(fill_prices[i], "BUY" if wants_long else "SELL", slippage_bps)
            quantity = _all_in_quantity(
                cash, fill_price, commission_rate, commission_minimum, commission_maximum_pct, commission_model
            )
            if quantity > 0.0:
                position_qty = quantity
                entry_commission = commission(quantity, fill_price)
                entry_price = fill_price
                entry_bar = i
                fees[i] = entry_commission
                if wants_long:
                    cash = 0.0
                    position_side = 1
                    filled[0, i] = True
                else:
                    # Cash increases by short sale proceeds (collateral + proceeds model)
                    cash = cash + position_qty * fill_price - entry_commission
                    position_side = -1
                    filled[2, i] = True

        # ── EXIT (only when in a position of that side) ──
        elif (position_side == 1 and exits[i]) or (position_side == -1 and has_shorts and short_exits[i]):  # type: ignore[index]
            is_long = position_side == 1
            fill_price = _apply_slippage(fill_prices[i], "SELL" if is_long else "BUY", slippage_bps)
            value = position_qty * fill_price
            exit_commission = commission(position_qty, fill_price)
            pnl = (fill_price - entry_price) * position_qty * position_side - entry_commission - exit_commission
            capital_deployed = position_qty * entry_price + entry_commission
            return_pct = (pnl / capital_deployed) * 100.0 if capital_deployed > 0.0 else 0.0

            trade_pnls_list.append(pnl)
            trade_records_list.append((entry_bar, i, entry_price, fill_price, pnl, return_pct, i - entry_bar))

            cash = cash + value - exit_commission if is_long else cash - value - exit_commission
            fees[i] = exit_commission
            filled[1 if is_long else 3, i] = True
            position_qty = 0.0
            position_side = 0
            entry_price = 0.0
            entry_bar = -1
            entry_commission = 0.0

        # ── Mark-to-market equity ──
        # Short: cash includes the sale proceeds, less the liability to cover.
        equity[i] = cash + position_side * position_qty * close[i] if position_side else cash

    trade_records = (
        np.array(trade_records_list, dtype=TRADE_RECORD_DTYPE)
        if trade_records_list
        else np.empty(0, dtype=TRADE_RECORD_DTYPE)
    )
    return SimulationRun(equity, np.array(trade_pnls_list, dtype=np.float64), trade_records, fees, *filled)


def _next_bar(signals: NDArray[Any]) -> NDArray[np.bool_]:
    """Move each signal to the bar after it. A signal on the last bar is dropped."""
    moved = np.zeros(len(signals), dtype=np.bool_)
    moved[1:] = signals[:-1]
    return moved


def simulate_next_open(  # noqa: PLR0913
    close: NDArray[np.float64],
    entries: NDArray[Any],
    exits: NDArray[Any],
    slippage_bps: float,
    commission_rate: float,
    commission_minimum: float,
    commission_maximum_pct: float,
    initial_capital: float = 100_000.0,
    short_entries: NDArray[Any] | None = None,
    short_exits: NDArray[Any] | None = None,
    commission_model: str = "per_share",
    *,
    open_prices: NDArray[np.float64],
) -> SimulationRun:
    """Simulate signals read on closes, filled at the open of the bar after.

    Raises
    ------
    ValueError
        *open_prices* does not match *close*, or holds a price that is not
        positive and finite.
    """
    if open_prices.shape != close.shape:
        msg = f"open_prices has shape {open_prices.shape}, close has {close.shape}"
        raise ValueError(msg)
    if not np.all(np.isfinite(open_prices) & (open_prices > 0.0)):
        msg = "open_prices must all be positive and finite"
        raise ValueError(msg)
    has_shorts = short_entries is not None and short_exits is not None
    return simulate_orders(
        open_prices,
        close,
        _next_bar(entries),
        _next_bar(exits),
        slippage_bps,
        commission_rate,
        commission_minimum,
        commission_maximum_pct,
        initial_capital,
        short_entries=_next_bar(short_entries) if has_shorts else None,  # type: ignore[arg-type]
        short_exits=_next_bar(short_exits) if has_shorts else None,  # type: ignore[arg-type]
        commission_model=commission_model,
    )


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
    commission_model: str = "per_share",
    *,
    open_prices: NDArray[np.float64],
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[Any]]:
    """Simulate portfolio with friction applied. Supports long, short, and both.

    A signal on the close of a bar fills at the open of the next bar.

    Supports both 1-D (single combo) and 2-D (n_bars x n_combos) arrays.
    For 2-D input, each column is simulated independently.

    Parameters
    ----------
    close:
        Close prices. 1-D shape (n_bars,) or 2-D shape (n_bars, n_combos).
    entries:
        Boolean long entry signal array. Same shape as close.
    exits:
        Boolean long exit signal array. Same shape as close.
    slippage_bps:
        Slippage in basis points per side.
    commission_rate:
        Commission rate, in the unit that *commission_model* gives it.
    commission_minimum:
        Minimum commission per order.
    commission_maximum_pct:
        Maximum commission as percentage of trade value. 0 means no maximum.
    initial_capital:
        Starting capital for each simulation. Default 100,000.
    short_entries:
        Boolean short entry signal array. None for long-only mode.
    short_exits:
        Boolean short exit signal array. None for long-only mode.
    commission_model:
        ``TransactionCostConfig.model``.
    open_prices:
        Open prices, same shape as close. Orders fill at these.

    Returns
    -------
    tuple[np.ndarray, np.ndarray, np.ndarray]
        For 1-D input: (equity_curve, trade_pnls, trade_records)
        For 2-D input: (equity_curves shape (n_bars, n_combos), trade_pnls,
                        trade_records) — pnls and records are for the LAST column.
    """
    close = np.asarray(close, dtype=np.float64)
    open_prices = np.asarray(open_prices, dtype=np.float64)
    entries = np.asarray(entries, dtype=np.bool_)
    exits = np.asarray(exits, dtype=np.bool_)

    s_entries: NDArray[np.float64] | None = None
    s_exits: NDArray[np.float64] | None = None
    if short_entries is not None and short_exits is not None:
        s_entries = np.asarray(short_entries, dtype=np.bool_)
        s_exits = np.asarray(short_exits, dtype=np.bool_)

    if open_prices.shape != close.shape:
        msg = f"open_prices has shape {open_prices.shape}, close has {close.shape}"
        raise ValueError(msg)

    def run(col: int | None) -> SimulationRun:
        def pick(array: NDArray[Any]) -> NDArray[Any]:
            return array if col is None else array[:, col]

        return simulate_next_open(
            pick(close),
            pick(entries),
            pick(exits),
            slippage_bps,
            commission_rate,
            commission_minimum,
            commission_maximum_pct,
            initial_capital,
            short_entries=pick(s_entries) if s_entries is not None else None,
            short_exits=pick(s_exits) if s_exits is not None else None,
            commission_model=commission_model,
            open_prices=pick(open_prices),
        )

    if close.ndim == 1:
        single = run(None)
        return single.equity, single.trade_pnls, single.trade_records

    # 2-D case: (n_bars, n_combos)
    n_bars, n_combos = close.shape
    equity_curves = np.empty((n_bars, n_combos), dtype=np.float64)
    last_trade_pnls = np.array([], dtype=np.float64)
    last_trade_records: NDArray[Any] = np.empty(0, dtype=TRADE_RECORD_DTYPE)

    for col in range(n_combos):
        result = run(col)
        equity_curves[:, col] = result.equity
        last_trade_pnls, last_trade_records = result.trade_pnls, result.trade_records

    return equity_curves, last_trade_pnls, last_trade_records
