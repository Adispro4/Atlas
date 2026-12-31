"""Signal-path Pydantic models for strategy output validation.

These models validate the return value of generate_signals() before
routing to the execution engine. They live here (not in validation_gate.py)
because they define the signal contract, not the validation machinery.

Fail-fast semantics
-------------------
Both models use ``model_config = {"strict": True}`` which means Pydantic
will raise ``ValidationError`` immediately on any type mismatch or
constraint violation — no silent coercion is permitted.

``SignalMetadata`` additionally sets ``"extra": "allow"`` so that
strategy-specific diagnostic fields (e.g. ``atr``, ``rsi``) can be
carried through to the audit trail without relaxing the required-field
constraints.

Requirements traced: 4.1, 4.2, 4.3, 4.4, 4.5, 5.1, 5.2, 5.3, 5.4, 5.5
"""

import math
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field, model_validator


__all__: list[str] = [
    "BacktestAssumptions",
    "PortfolioTarget",
    "PortfolioTargetDict",
    "PositionView",
    "SignalDict",
    "SignalMetadata",
    "SignalOutput",
]


class BacktestAssumptions(BaseModel):
    """Per-strategy research configuration stored alongside the strategy in the registry.

    Controls simulation assumptions (execution timing, and in the future
    transaction cost model, slippage, fill model — see Feature 6.2b).

    ``strict=True``
        Rejects silent type coercion — passing ``1`` for a ``str`` field
        raises ``ValidationError`` immediately.
    ``frozen=True``
        Instances are immutable after construction.
    ``extra="ignore"``
        Unrecognized fields in incoming JSON are silently dropped, providing
        forward-compatibility: a blob written by a future version with extra
        fields can still be parsed by this version without error.

    Attributes
    ----------
    execution_timing:
        Point at which simulated orders fill relative to the signal bar.
        ``"NEXT_OPEN"`` fills at the next bar's open (default, conservative).
        ``"SAME_CLOSE"`` fills at the signal bar's close (optimistic).

    Requirements traced: Req 1.1, 1.2, 1.3, 1.5, 1.6, NFR-4
    """

    model_config = {"strict": True, "frozen": True, "extra": "ignore"}

    execution_timing: Literal["NEXT_OPEN", "SAME_CLOSE"] = "NEXT_OPEN"


@dataclass(frozen=True)
class PositionView:
    """What a strategy may know about its position. A restart does not change it."""

    side: Literal["long", "short"]
    quantity: float
    """Shares held, always positive."""
    avg_entry_price: float
    """Average price of the shares that are still held. The first ones bought are sold first."""
    sessions_held: int
    """Completed sessions since the position was opened, with the day of the entry as the first."""


class SignalDict(TypedDict, total=False):
    """Static type for the dict returned by ``generate_signals()``.

    Mirrors the ``SignalOutput`` Pydantic model fields so that mypy/IDEs
    can catch signal contract violations at development time.  Runtime
    validation remains via ``SignalOutput`` in the execution layer.

    ``total=False`` because strategy authors construct these as plain
    dicts — enforcing all keys at the TypedDict level would be overly
    strict for the common ``{"signal": 0, ...}`` pattern.  The Pydantic
    model handles required-field enforcement at runtime.
    """

    signal: int
    confidence: float
    target_position_size: float
    capital_share: float | None
    metadata: dict[str, Any]


class SignalMetadata(BaseModel):
    """Required metadata fields for bracket attachment and audit trail.

    Every signal MUST include ``stop_loss_price`` and ``take_profit_price``
    to satisfy Risk Gate 9 (bracket attachment).  Additional fields are
    permitted for strategy-specific diagnostics; all extra values MUST be
    JSON-serialisable so the audit system can persist them to the
    ``signal_audit`` table payload.

    Strict mode is enabled: passing an ``int`` where a ``float`` is
    expected raises ``ValidationError`` immediately (no coercion).

    Attributes
    ----------
    stop_loss_price:
        Protective stop-loss price level.  Must be a ``float`` strictly
        greater than zero.
    take_profit_price:
        Take-profit target price level.  Must be a ``float`` strictly
        greater than zero.
    limit_price:
        Optional entry limit price.  When provided, Gate 8 compares this
        against the current market price (0.5% cap).  When ``None``,
        the execution layer defaults to ``last_price``.
    entry_stop_price:
        Optional level that the price must reach first: rise to it for a
        buy, fall to it for a short sale. ``limit_price`` is then the worst
        price to accept, and may not be better than the level.
    """

    model_config = {"strict": True, "extra": "allow"}

    stop_loss_price: float = Field(gt=0)
    take_profit_price: float = Field(gt=0)
    limit_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    entry_stop_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)


class SignalOutput(BaseModel):
    """Pydantic schema validating every strategy signal before execution routing.

    Strict mode rejects type coercion — ``signal`` must be an ``int``,
    not the string ``"1"``; ``confidence`` must be a ``float``, not an
    ``int``.  Any violation raises ``ValidationError`` immediately.

    Attributes
    ----------
    signal:
        Trading direction.  Must be an ``int`` in ``{-1, 0, 1}``.
        ``-1`` = short, ``0`` = flat/hold, ``1`` = long.
    confidence:
        Signal strength in the closed interval ``[0.0, 1.0]``.
    target_position_size:
        Desired position size in absolute units (shares / contracts).
        Must be a non-negative ``float``.
    capital_share:
        Size as a share of the strategy's capital instead, above 0 and up
        to 1.  The runner turns it into whole shares at the last close.
        ``target_position_size`` then only says whether to be in the
        market (above 0) or out of it (0).  A position that is already held
        on that side keeps its size.
    metadata:
        Required bracket and diagnostic metadata.  Must be a valid
        ``SignalMetadata`` instance (or a dict that validates as one).
    """

    model_config = {"strict": True}

    signal: int = Field(ge=-1, le=1)
    confidence: float = Field(ge=0.0, le=1.0)
    target_position_size: float = Field(ge=0.0)
    capital_share: float | None = Field(default=None, gt=0.0, le=1.0)
    metadata: SignalMetadata

    @model_validator(mode="after")
    def _limit_is_beyond_the_entry_stop(self) -> "SignalOutput":
        stop, limit = self.metadata.entry_stop_price, self.metadata.limit_price
        if stop is not None and limit is not None and self.signal * (limit - stop) < 0:
            msg = f"limit_price {limit} is better than entry_stop_price {stop}, so the entry could not fill there"
            raise ValueError(msg)
        return self


class PortfolioTarget(BaseModel):
    """Target portfolio output from ``generate_portfolio()``.

    Frozen, strict-mode Pydantic model validating universe strategy output.
    Weight constraints enforced at construction: all values non-negative
    and finite, keys non-empty, sum ≤ 1.0, max 500 entries.

    An empty ``positions`` dict is valid (go-to-cash signal).

    Attributes
    ----------
    positions:
        Symbol → target weight mapping.  ``0.0`` means exit the position.
        Sum of all weights must be in ``[0.0, 1.0]`` inclusive (with a
        ``1e-9`` epsilon for float rounding).  At most 500 entries.
    confidence:
        Aggregate confidence in ``[0.0, 1.0]``.
    metadata:
        Audit trail: factor scores, rankings, diagnostics.  No structural
        constraint — operator-authored strategies are trusted.
    limit_prices:
        Optional entry price for each symbol to buy. A symbol without one
        is bought in the opening auction, near the last close.
    entry_stop_prices:
        Optional level for each symbol to buy: it is bought only once the
        price rises to it during the day. Its limit price is then the
        highest price to pay, and may not be below the level.

    Requirements traced: Req 2.1, 2.2, 2.3, 2.4
    """

    model_config = {"strict": True, "frozen": True}

    positions: dict[str, float]
    confidence: float = Field(ge=0.0, le=1.0)
    metadata: dict[str, object]
    limit_prices: dict[str, float] = Field(default_factory=dict)
    entry_stop_prices: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_prices(self) -> "PortfolioTarget":
        for kind, prices in (("limit", self.limit_prices), ("entry stop", self.entry_stop_prices)):
            for symbol, price in prices.items():
                if not (math.isfinite(price) and price > 0):
                    msg = f"{kind} price for '{symbol}' must be positive and finite, got {price}"
                    raise ValueError(msg)
        for symbol, stop in self.entry_stop_prices.items():
            if symbol not in self.positions:
                msg = f"entry stop price for '{symbol}', which is not in the target"
                raise ValueError(msg)
            if self.limit_prices.get(symbol, stop) < stop:
                msg = f"limit price for '{symbol}' is below its entry stop price of {stop}"
                raise ValueError(msg)
        return self

    def with_positions(self, positions: dict[str, float]) -> "PortfolioTarget":
        """The same target for other weights. Prices of symbols that are left out go too."""
        return PortfolioTarget(
            positions=positions,
            confidence=self.confidence,
            metadata=self.metadata,
            limit_prices={symbol: price for symbol, price in self.limit_prices.items() if symbol in positions},
            entry_stop_prices={
                symbol: price for symbol, price in self.entry_stop_prices.items() if symbol in positions
            },
        )

    @model_validator(mode="after")
    def _validate_positions(self) -> "PortfolioTarget":
        """Enforce weight-level constraints that Pydantic's field schema cannot express."""
        if len(self.positions) > 500:  # noqa: PLR2004
            msg = f"positions contains {len(self.positions)} entries, max 500"
            raise ValueError(msg)
        weight_sum = 0.0
        for symbol, weight in self.positions.items():
            if not symbol:
                msg = "position key must be non-empty string"
                raise ValueError(msg)
            if not isinstance(weight, float):
                msg = f"weight for '{symbol}' must be float, got {type(weight).__name__}"
                raise ValueError(msg)
            if math.isnan(weight) or math.isinf(weight):
                msg = f"weight for '{symbol}' must be finite, got {weight}"
                raise ValueError(msg)
            if weight < 0.0:
                msg = f"weight for '{symbol}' must be non-negative, got {weight}"
                raise ValueError(msg)
            weight_sum += weight
        if weight_sum > 1.0 + 1e-9:
            msg = f"sum of weights {weight_sum:.6f} exceeds 1.0"
            raise ValueError(msg)
        return self


class PortfolioTargetDict(TypedDict, total=False):
    """Static-typing companion for ``PortfolioTarget``.

    Mirrors the ``SignalDict`` pattern (Track B B-009): strategies may
    return a plain dict that is validated via ``PortfolioTarget.model_validate()``
    at the consumption boundary.

    ``total=False`` because strategy authors construct these as plain
    dicts — enforcing all keys at the TypedDict level would be overly
    strict for the common construction pattern.

    Requirements traced: Req 2.4
    """

    positions: dict[str, float]
    confidence: float
    metadata: dict[str, object]
    limit_prices: dict[str, float]
    entry_stop_prices: dict[str, float]
