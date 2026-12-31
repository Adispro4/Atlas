"""Whether and where a stop entry fills on one bar.

The backtests and the dry run of live trading share this rule. A bar does not
show the path of the price, so where it leaves a doubt the entry pays more.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Literal


__all__: list[str] = ["EntryFill", "EntryMoment", "stop_entry_fill", "worse_price"]

EntryMoment = Literal["open", "trigger", "return"]
"""When in the bar an entry filled, which says what of the bar came after it.

- ``open``: everything.
- ``trigger``: the price rose to a buy stop. The high came later, the low perhaps not.
- ``return``: the price fell back to a buy limit. The low came later, the high perhaps not.

Short sales mirror this.
"""

_PRICE_STEP = Decimal("0.0001")


@dataclass(frozen=True)
class EntryFill:
    """The price of an entry, and when in the bar it filled."""

    price: Decimal
    moment: EntryMoment


def worse_price(action: str, price: Decimal, slippage: Decimal) -> Decimal:
    """*price* made worse for this side by *slippage*, a share such as 0.0005."""
    if action == "BUY":
        return (price * (1 + slippage)).quantize(_PRICE_STEP, ROUND_CEILING)
    return (price * (1 - slippage)).quantize(_PRICE_STEP, ROUND_FLOOR)


def stop_entry_fill(
    action: str,
    stop: Decimal,
    limit: Decimal | None,
    *,
    opens: Decimal,
    high: Decimal,
    low: Decimal,
    slippage: Decimal,
) -> EntryFill | None:
    """Fill of an order that buys once the price rises to *stop*, or sells short once it falls there.

    *limit* is the worst price that the order accepts, ``None`` for any. Opens
    beyond the stop fill at the open. Opens beyond the limit too: the order is
    then a limit order, which fills if the price comes back past the limit by
    more than *slippage*. Otherwise the entry is at the stop price, if the bar
    reaches it.
    """
    sign = 1 if action == "BUY" else -1
    furthest, nearest = (high, low) if action == "BUY" else (low, high)

    def paid(price: Decimal) -> Decimal:
        worse = worse_price(action, price, slippage)
        return limit if limit is not None and sign * worse > sign * limit else worse

    if sign * opens >= sign * stop:
        if limit is None or sign * opens <= sign * limit:
            return EntryFill(paid(opens), "open")
        came_back = sign * nearest <= sign * limit * (1 - sign * slippage) and nearest != limit
        return EntryFill(limit, "return") if came_back else None
    return EntryFill(paid(stop), "trigger") if sign * furthest >= sign * stop else None
