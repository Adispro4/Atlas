"""From the target weights of a universe strategy to the orders that reach them.

Shared by live trading and the strategy backtest, which may not import each
other. No I/O.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol

from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.strategy.models import PortfolioTarget


__all__: list[str] = ["DeltaOrder", "HeldPosition", "RebalanceOrders"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}

_ZERO = Decimal("0")
_ONE = Decimal("1")


class HeldPosition(Protocol):
    """What the calculation needs to know of a position."""

    @property
    def quantity(self) -> Decimal: ...  # signed

    @property
    def avg_entry_price(self) -> Decimal: ...


@dataclass(frozen=True)
class DeltaOrder:
    """A single rebalance delta to submit through the execution manager."""

    symbol: str
    action: str  # "BUY" or "SELL"
    quantity: Decimal  # absolute unsigned quantity
    limit_price: Decimal  # last close, not a limit
    rebalance_id: str
    target: Decimal = _ZERO  # shares to hold afterwards
    entry_cost: Decimal | None = None  # the most that a share can cost, if the entry waits for a level

    @property
    def cost(self) -> Decimal:
        """What a share counts for when the capital for the order is worked out."""
        return self.limit_price if self.entry_cost is None else self.entry_cost


class RebalanceOrders:
    """Converts a ``PortfolioTarget`` into a list of ``DeltaOrder``. All arithmetic uses ``Decimal``."""

    @staticmethod
    def _build_exit_order(
        symbol: str,
        pos: HeldPosition,
        snapshot_prices: dict[str, float],
        rebalance_id: str,
    ) -> DeltaOrder | None:
        """Build a full-exit SELL order for *symbol*, or ``None`` to skip."""
        current_qty = pos.quantity
        if current_qty == _ZERO:
            return None

        abs_qty = abs(current_qty)

        if symbol in snapshot_prices:
            price_dec = to_execution_decimal(snapshot_prices[symbol])
        else:
            logger.warning(
                "No snapshot price for exit symbol %s — using avg_entry_price %s",
                symbol,
                pos.avg_entry_price,
                extra=_DOMAIN,
            )
            price_dec = pos.avg_entry_price
            if price_dec <= _ZERO:
                logger.error(
                    "avg_entry_price for %s is non-positive (%s) — skipping exit",
                    symbol,
                    price_dec,
                    extra=_DOMAIN,
                )
                return None

        return DeltaOrder(
            symbol=symbol,
            action="SELL",
            quantity=abs_qty,
            limit_price=price_dec,
            rebalance_id=rebalance_id,
        )

    @staticmethod
    def _compute_weighted_delta(
        symbol: str,
        weight: float,
        snapshot_prices: dict[str, float],
        portfolio_equity: Decimal,
        current_positions: Mapping[str, HeldPosition],
        rebalance_id: str,
        rate: Decimal,
        entry_cost: Decimal | None = None,
    ) -> DeltaOrder | None:
        """Compute a delta order for *symbol* with a non-zero target weight.

        Returns ``None`` when the symbol should be skipped (missing price,
        non-positive price, zero delta, or floor-zero quantity).
        """
        weight_dec = to_execution_decimal(weight)

        if symbol not in snapshot_prices:
            logger.error("No snapshot price for %s — skipping", symbol, extra=_DOMAIN)
            return None

        price_dec = to_execution_decimal(snapshot_prices[symbol])
        if price_dec <= _ZERO:
            logger.error(
                "Snapshot price for %s is non-positive (%s) — skipping",
                symbol,
                price_dec,
                extra=_DOMAIN,
            )
            return None

        target_shares = to_execution_decimal(float(math.floor(weight_dec * portfolio_equity / (price_dec * rate))))
        current_qty = current_positions[symbol].quantity if symbol in current_positions else _ZERO
        delta = target_shares - current_qty
        if delta <= _ZERO:
            entry_cost = None
        elif entry_cost is not None:  # what is missing from the wanted value is bought at up to this price
            missing = weight_dec * portfolio_equity / rate - current_qty * price_dec
            delta = to_execution_decimal(float(math.floor(max(missing, _ZERO) / entry_cost)))
            target_shares = current_qty + delta

        if delta == _ZERO:
            logger.debug(
                "Zero delta for %s (target=%s, current=%s) — skipping",
                symbol,
                target_shares,
                current_qty,
                extra=_DOMAIN,
            )
            return None

        abs_delta = abs(delta)
        if abs_delta == _ZERO:
            logger.warning("Floor produced zero quantity for %s — skipping", symbol, extra=_DOMAIN)
            return None

        action = "BUY" if delta > _ZERO else "SELL"
        return DeltaOrder(
            symbol=symbol,
            action=action,
            quantity=abs_delta,
            limit_price=price_dec,
            rebalance_id=rebalance_id,
            target=target_shares,
            entry_cost=entry_cost,
        )

    @staticmethod
    def compute(
        portfolio_target: PortfolioTarget,
        snapshot_prices: dict[str, float],
        portfolio_equity: Decimal,
        current_positions: Mapping[str, HeldPosition],
        rebalance_id: str,
        rates: Mapping[str, Decimal],
        entry_costs: Mapping[str, Decimal] | None = None,
    ) -> list[DeltaOrder]:
        """Compute rebalance deltas from target weights vs current positions.

        Parameters
        ----------
        portfolio_target:
            Target portfolio output from ``generate_portfolio()``.
        snapshot_prices:
            Symbol → last price mapping from snapshot collector.
        portfolio_equity:
            Current portfolio equity (Decimal, must be > 0).
        current_positions:
            Symbol → ``HeldPosition`` from virtual ledger.
        rebalance_id:
            UUID linking all orders in this rebalance cycle.
        rates:
            What one unit of each symbol's price currency is worth in the
            currency of *portfolio_equity*. A symbol left out has the same currency.
        entry_costs:
            The most that a share can cost, for symbols whose entry waits for a level.

        Returns
        -------
        list[DeltaOrder]
            SELL orders first, then BUY orders (stable within group).
        """
        if portfolio_equity <= _ZERO:
            logger.error(
                "Portfolio equity is non-positive (%s) — aborting delta computation",
                portfolio_equity,
                extra=_DOMAIN,
            )
            return []

        sells: list[DeltaOrder] = []
        buys: list[DeltaOrder] = []
        processed_symbols: set[str] = set()

        for symbol, weight in portfolio_target.positions.items():
            processed_symbols.add(symbol)

            # Skip zero-weight with no current position.
            if weight == 0.0 and symbol not in current_positions:
                continue

            # Full exit for zero-weight with existing position.
            if weight == 0.0:
                order = RebalanceOrders._build_exit_order(
                    symbol,
                    current_positions[symbol],
                    snapshot_prices,
                    rebalance_id,
                )
                if order is not None:
                    sells.append(order)
                continue

            # Normal weighted position delta.
            order = RebalanceOrders._compute_weighted_delta(
                symbol,
                weight,
                snapshot_prices,
                portfolio_equity,
                current_positions,
                rebalance_id,
                rates.get(symbol, _ONE),
                (entry_costs or {}).get(symbol),
            )
            if order is not None:
                (sells if order.action == "SELL" else buys).append(order)

        # Full-exit SELLs for symbols in ledger but absent from target.
        for symbol, pos in current_positions.items():
            if symbol in processed_symbols:
                continue
            order = RebalanceOrders._build_exit_order(
                symbol,
                pos,
                snapshot_prices,
                rebalance_id,
            )
            if order is not None:
                sells.append(order)

        return sells + buys
