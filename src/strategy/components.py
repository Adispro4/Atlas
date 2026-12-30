"""The components from which strategies are built without code: values and conditions.

A component is one class: its fields with their limits, its help text, its
calculation and its words. The form of the builder, the check of a definition,
the backtest and live trading all use this class, so a new component needs no
other change than an entry in ``VALUES`` or ``CONDITIONS``.

Every calculation looks back only, and gives ``nan`` where a value is not
available. A condition is 1, 0 or ``nan``, and ``nan`` counts as "not true",
also inside "not" (R63).
"""

from __future__ import annotations

from abc import abstractmethod
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, NoReturn, Union

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.core.const import SYMBOL_PATTERN
from src.indicators import core as indicators
from src.indicators.adapter import DataFrameAdapter


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

    from numpy.typing import NDArray

    type Floats = NDArray[np.float64]


__all__: list[str] = ["CONDITIONS", "OWN", "VALUES", "Component", "Condition", "Market", "Value"]

OWN = ""
"""The traded symbol, in fields that can name another one."""

_MAX_AGE_DAYS = 5
"""How old the last bar of another symbol may be, in calendar days."""
_MOST_DAYS = 500
_MOST_PARTS = 10
_SETTLED = 8
"""An average that never forgets is used only once its start weighs less than exp(-8), or 0.03%."""

type Unit = Literal["price", "price change", "percent", "volume", "volume total", "number"]

_COLUMNS = ("open", "high", "low", "close", "volume")
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")


# ── Bars of several symbols ──────────────────────────────────────────────────


class Market:
    """The closed bars that a strategy may see: those of the traded symbol, and of others.

    Each value is calculated on the bars of its own symbol. Beside a value of
    the traded symbol, a bar of another symbol counts from the next session of
    the traded symbol on, because only then both have closed for certain.
    """

    def __init__(self, own: pd.DataFrame, others: Mapping[str, pd.DataFrame] | None = None) -> None:
        frames = {OWN: own, **(others or {})}
        self._bars = {
            symbol: {name: DataFrameAdapter.extract(frame, name) for name in _COLUMNS}
            for symbol, frame in frames.items()
        }
        self._days = {symbol: _days_of(frame) for symbol, frame in frames.items()}

    def bars(self, symbol: str, column: str) -> Floats:
        """One column of the bars of *symbol*."""
        return self._bars[symbol][column]

    def days(self, symbol: str) -> NDArray[np.datetime64]:
        """The day of each bar of *symbol*."""
        return self._days[symbol]

    def get(self, part: Series, axis: str = OWN) -> Floats:
        """The value of *part* at each bar of the symbol *axis*."""
        symbols = part.symbols()
        home = axis if not symbols else next(iter(symbols)) if len(symbols) == 1 else OWN
        values = part.compute(self, home)
        return values if home == axis else self._beside_own(values, home)

    def last(self, part: Series) -> float:
        """The value of *part* now."""
        return float(self.get(part)[-1])

    def _beside_own(self, values: Floats, symbol: str) -> Floats:
        """For each bar of the traded symbol, the value of the last bar of *symbol* before the next session."""
        own, other = self._days[OWN], self._days[symbol]
        before_next = np.append(np.searchsorted(other, own[1:], side="left"), len(other)) - 1
        result = np.full(len(own), np.nan)
        found = before_next >= 0
        rows = before_next[found]
        fresh = (own[found] - other[rows]).astype("int64") <= _MAX_AGE_DAYS
        result[found] = np.where(fresh, values[rows], np.nan)
        return result


def _days_of(frame: pd.DataFrame) -> NDArray[np.datetime64]:
    return np.array([stamp.date() for stamp in pd.DatetimeIndex(frame.index)], dtype="datetime64[D]")


# ── What all components have ─────────────────────────────────────────────────


class Component(BaseModel):
    """One part of a strategy."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    label: ClassVar[str]
    """Name in the form."""
    help: ClassVar[str] = ""

    @property
    def lookback(self) -> int:
        """Bars that it needs before the current one, on top of what its parts need."""
        return 0

    @abstractmethod
    def text(self) -> str:
        """The component in plain English."""

    def parts(self) -> Iterator[Component]:
        """The components that it is made of."""
        for name in type(self).model_fields:
            value = getattr(self, name)
            for item in value if isinstance(value, tuple) else (value,):
                if isinstance(item, Component):
                    yield item

    def bars_needed(self) -> int:
        """Bars before the start of trading, so that every value is right from the first day."""
        return self.lookback + max((part.bars_needed() for part in self.parts()), default=1)

    def symbols(self) -> frozenset[str]:
        """The symbols whose bars it reads, with ``OWN`` for the traded one."""
        found: frozenset[str] = frozenset()
        for part in self.parts():
            found |= part.symbols()
        return found


class Series(Component):
    """A component that has a value at each bar."""

    @abstractmethod
    def compute(self, market: Market, axis: str) -> Floats:
        """The value at each bar of the symbol *axis*, from closed bars only."""


class ValueComponent(Series):
    """A number for each day."""

    limits: ClassVar[tuple[float, float] | None] = None
    """The range that it can never leave."""

    @property
    @abstractmethod
    def unit(self) -> Unit:
        """What it counts. Only like is compared with like."""


class ConditionComponent(Series):
    """Something that is true or not on each day."""


def _by_stretch(calculate: Callable[..., Floats], *series: Floats) -> Floats:
    """Apply an indicator to each stretch without a gap, because one ``nan`` would spoil all that follows."""
    whole = np.logical_and.reduce([np.isfinite(values) for values in series])
    result = np.full(len(whole), np.nan)
    edges = np.flatnonzero(np.diff(np.concatenate(([False], whole, [False])).astype(np.int8)))
    for start, end in zip(edges[::2], edges[1::2], strict=True):
        result[start:end] = calculate(*(values[start:end].copy() for values in series))
    return result


def _windows(values: Floats, days: int, reduce: Callable[..., Floats]) -> Floats:
    """*reduce* over the last *days* values, ``nan`` where one is missing."""
    result = np.full(len(values), np.nan)
    if len(values) >= days:
        result[days - 1 :] = reduce(np.lib.stride_tricks.sliding_window_view(values, days), axis=1)
    return result


def _shifted(values: Floats, days: int) -> Floats:
    """The values of *days* bars before."""
    result = np.full(len(values), np.nan)
    if len(values) > days:
        result[days:] = values[: len(values) - days]
    return result


def _of(symbol: str, text: str) -> str:
    return f"{text} of {symbol}" if symbol else text


def _count(days: int, noun: str = "day") -> str:
    return f"{days} {noun}{'' if days == 1 else 's'}"


Days = Annotated[int, Field(ge=1, le=_MOST_DAYS, title="Days")]


class _OfSymbol(ValueComponent):
    """A value that is calculated from the bars of one symbol."""

    symbol: str = Field(
        default=OWN,
        title="Symbol",
        description="Empty for the traded symbol. Another one is only read, never traded.",
        json_schema_extra={"kind": "symbol"},
    )

    @model_validator(mode="after")
    def _check_symbol(self) -> _OfSymbol:
        if self.symbol and not SYMBOL_PATTERN.fullmatch(self.symbol):
            msg = f"{self.symbol!r} is not a symbol"
            raise ValueError(msg)
        return self

    def symbols(self) -> frozenset[str]:
        return frozenset({self.symbol})


# ── Values ───────────────────────────────────────────────────────────────────


class Price(_OfSymbol):
    label = "Price"
    help = "Open, high, low or close of the last closed day."

    type: Literal["price"] = "price"
    of: Literal["open", "high", "low", "close"] = Field(default="close", title="Price")

    @property
    def unit(self) -> Unit:
        return "price"

    def compute(self, market: Market, axis: str) -> Floats:  # noqa: ARG002
        return market.bars(self.symbol, self.of)

    def text(self) -> str:
        return _of(self.symbol, f"the {self.of}")


class Volume(_OfSymbol):
    label = "Volume"
    help = "Shares traded on the last closed day."

    type: Literal["volume"] = "volume"

    @property
    def unit(self) -> Unit:
        return "volume"

    def compute(self, market: Market, axis: str) -> Floats:  # noqa: ARG002
        return market.bars(self.symbol, "volume")

    def text(self) -> str:
        return _of(self.symbol, "the volume")


class Number(ValueComponent):
    label = "Number"
    help = "A fixed number."

    type: Literal["number"] = "number"
    value: float = Field(title="Number")

    @property
    def unit(self) -> Unit:
        return "number"

    def compute(self, market: Market, axis: str) -> Floats:
        return np.full(len(market.days(axis)), self.value)

    def text(self) -> str:
        return f"{self.value:,.10g}"


class _OverDays(ValueComponent):
    """A value over the last days of another value."""

    source: Value = Field(default=Price(), title="Of")
    days: Days

    word: ClassVar[str]

    @model_validator(mode="after")
    def _check_source(self) -> _OverDays:
        if self.source.unit == "number":
            msg = f"{self.label} of a fixed number is that number"
            raise ValueError(msg)
        return self

    @property
    def unit(self) -> Unit:
        return self.source.unit

    def text(self) -> str:
        source = "" if self.source == Price() else f" of {self.source.text()}"
        return f"{self.word}({self.days}){source}"


class Sma(_OverDays):
    label = "Moving average (SMA)"
    help = "The plain average of the last days."
    word = "SMA"

    type: Literal["sma"] = "sma"

    @property
    def lookback(self) -> int:
        return self.days - 1

    def compute(self, market: Market, axis: str) -> Floats:
        return _windows(market.get(self.source, axis), self.days, np.mean)


class Ema(_OverDays):
    label = "Moving average, recent days count more (EMA)"
    help = "An average in which recent days weigh more."
    word = "EMA"

    type: Literal["ema"] = "ema"

    @property
    def lookback(self) -> int:
        return _SETTLED * (self.days + 1) // 2

    def compute(self, market: Market, axis: str) -> Floats:
        return _by_stretch(lambda x: indicators.ema(x, self.days), market.get(self.source, axis))


class Rsi(_OverDays):
    label = "RSI"
    help = "0 to 100. Low after falls, high after rises. Often used with 2 or 14 days."
    word = "RSI"
    limits = (0.0, 100.0)

    type: Literal["rsi"] = "rsi"

    @property
    def unit(self) -> Unit:
        return "percent"

    @property
    def lookback(self) -> int:
        return _SETTLED * self.days

    def compute(self, market: Market, axis: str) -> Floats:
        return _by_stretch(lambda x: indicators.rsi(x, self.days), market.get(self.source, axis))


class Highest(_OverDays):
    label = "Highest of the last days"
    help = "The last closed day counts. For a breakout, use the highest of 1 day ago."

    type: Literal["highest"] = "highest"

    @property
    def lookback(self) -> int:
        return self.days - 1

    def compute(self, market: Market, axis: str) -> Floats:
        return _windows(market.get(self.source, axis), self.days, np.max)

    def text(self) -> str:
        return f"the highest of {self.source.text()} over {_count(self.days)}"


class Lowest(_OverDays):
    label = "Lowest of the last days"
    help = "The last closed day counts. For a breakdown, use the lowest of 1 day ago."

    type: Literal["lowest"] = "lowest"

    @property
    def lookback(self) -> int:
        return self.days - 1

    def compute(self, market: Market, axis: str) -> Floats:
        return _windows(market.get(self.source, axis), self.days, np.min)

    def text(self) -> str:
        return f"the lowest of {self.source.text()} over {_count(self.days)}"


class Change(_OverDays):
    label = "Change in percent"
    help = "How much it rose or fell over the days, in percent. 5 is a rise of 5%."

    type: Literal["change"] = "change"

    @model_validator(mode="after")
    def _check_unit(self) -> Change:
        if self.source.unit not in {"price", "volume"}:
            msg = "the change in percent is only defined for a price or a volume"
            raise ValueError(msg)
        return self

    @property
    def unit(self) -> Unit:
        return "percent"

    @property
    def lookback(self) -> int:
        return self.days

    def compute(self, market: Market, axis: str) -> Floats:
        now = market.get(self.source, axis)
        before = _shifted(now, self.days)
        result = np.full(len(now), np.nan)
        usable = np.isfinite(before) & (before > 0)
        result[usable] = (now[usable] / before[usable] - 1) * 100
        return result

    def text(self) -> str:
        return f"the change of {self.source.text()} over {_count(self.days)} in percent"


class Ago(_OverDays):
    label = "Some days ago"
    help = "The value of another component on an earlier day."

    type: Literal["ago"] = "ago"

    @property
    def lookback(self) -> int:
        return self.days

    def compute(self, market: Market, axis: str) -> Floats:
        return _shifted(market.get(self.source, axis), self.days)

    def text(self) -> str:
        return f"{self.source.text()} {_count(self.days)} ago"


class Macd(ValueComponent):
    label = "MACD"
    help = "The distance between a fast and a slow average. The signal is an average of the MACD."

    type: Literal["macd"] = "macd"
    source: Value = Field(default=Price(), title="Of")
    line: Literal["macd", "signal", "histogram"] = Field(default="macd", title="Line")
    fast: int = Field(default=12, ge=1, le=_MOST_DAYS, title="Fast days")
    slow: int = Field(default=26, ge=2, le=_MOST_DAYS, title="Slow days")
    signal: int = Field(default=9, ge=1, le=_MOST_DAYS, title="Signal days")

    @model_validator(mode="after")
    def _check(self) -> Macd:
        if self.fast >= self.slow:
            msg = "the fast days must be fewer than the slow days"
            raise ValueError(msg)
        if self.source.unit != "price":
            msg = "the MACD needs a price"
            raise ValueError(msg)
        return self

    @property
    def unit(self) -> Unit:
        return "price change"

    @property
    def lookback(self) -> int:
        return _SETTLED * (self.slow + 1) // 2 + _SETTLED * (self.signal + 1) // 2

    def compute(self, market: Market, axis: str) -> Floats:
        row = ("macd", "signal", "histogram").index(self.line)
        return _by_stretch(
            lambda x: indicators.macd(x, self.fast, self.slow, self.signal)[row], market.get(self.source, axis)
        )

    def text(self) -> str:
        name = {"macd": "the MACD", "signal": "the signal of the MACD", "histogram": "the histogram of the MACD"}
        source = "" if self.source == Price() else f" of {self.source.text()}"
        return f"{name[self.line]}({self.fast}, {self.slow}, {self.signal}){source}"


class Bollinger(ValueComponent):
    label = "Bollinger Band"
    help = "A moving average with a band above and below it. The band is wide when prices move a lot."

    type: Literal["bollinger"] = "bollinger"
    source: Value = Field(default=Price(), title="Of")
    line: Literal["upper", "middle", "lower"] = Field(default="lower", title="Line")
    days: int = Field(default=20, ge=2, le=_MOST_DAYS, title="Days")
    width: float = Field(default=2.0, gt=0, le=10, title="Width in standard deviations")

    @model_validator(mode="after")
    def _check(self) -> Bollinger:
        if self.source.unit == "number":
            msg = "a Bollinger Band of a fixed number is that number"
            raise ValueError(msg)
        return self

    @property
    def unit(self) -> Unit:
        return self.source.unit

    @property
    def lookback(self) -> int:
        return self.days - 1

    def compute(self, market: Market, axis: str) -> Floats:
        values = market.get(self.source, axis)
        middle = _windows(values, self.days, np.mean)
        if self.line == "middle":
            return middle
        spread = self.width * _windows(values, self.days, np.std)
        return middle + spread if self.line == "upper" else middle - spread

    def text(self) -> str:
        source = "" if self.source == Price() else f" of {self.source.text()}"
        return f"the {self.line} Bollinger Band({self.days}, {self.width:g}){source}"


class _Range(_OfSymbol):
    """A value from high, low and close over some days."""

    days: Days = 14

    word: ClassVar[str]

    def text(self) -> str:
        return _of(self.symbol, f"{self.word}({self.days})")

    def _hlc(self, market: Market) -> tuple[Floats, Floats, Floats]:
        high, low, close = (market.bars(self.symbol, name) for name in ("high", "low", "close"))
        return high, low, close


class Atr(_Range):
    label = "Average daily range (ATR)"
    help = "How far the price usually moves in a day, in the currency of the price."
    word = "ATR"

    type: Literal["atr"] = "atr"

    @property
    def unit(self) -> Unit:
        return "price change"

    @property
    def lookback(self) -> int:
        return _SETTLED * self.days

    def compute(self, market: Market, axis: str) -> Floats:  # noqa: ARG002
        return _by_stretch(lambda h, low, c: indicators.atr(h, low, c, self.days), *self._hlc(market))


class Adx(_Range):
    label = "Strength of the trend (ADX)"
    help = "0 to 100. Above about 25 there is a trend, up or down."
    word = "ADX"
    limits = (0.0, 100.0)

    type: Literal["adx"] = "adx"
    days: int = Field(default=14, ge=2, le=_MOST_DAYS, title="Days")

    @property
    def unit(self) -> Unit:
        return "percent"

    @property
    def lookback(self) -> int:
        return 2 * _SETTLED * self.days

    def compute(self, market: Market, axis: str) -> Floats:  # noqa: ARG002
        return _by_stretch(lambda h, low, c: indicators.adx(h, low, c, self.days), *self._hlc(market))


class Stochastic(_Range):
    label = "Stochastic"
    help = "0 to 100: where the close lies between the lowest low and the highest high of the days."
    word = "stochastic"
    limits = (0.0, 100.0)

    type: Literal["stochastic"] = "stochastic"
    smoothing: int = Field(default=1, ge=1, le=100, title="Average over days")

    @property
    def unit(self) -> Unit:
        return "percent"

    @property
    def lookback(self) -> int:
        return self.days + self.smoothing - 2

    def compute(self, market: Market, axis: str) -> Floats:  # noqa: ARG002
        high, low, close = self._hlc(market)
        lowest, highest = _windows(low, self.days, np.min), _windows(high, self.days, np.max)
        spread = highest - lowest
        position = np.full(len(close), np.nan)
        moved = spread > 0
        position[moved] = (close[moved] - lowest[moved]) / spread[moved] * 100
        return _windows(position, self.smoothing, np.mean)

    def text(self) -> str:
        return _of(self.symbol, f"the stochastic({self.days}, {self.smoothing})")


class Vwap(_Range):
    label = "Average price by volume (VWAP)"
    help = "The average price of the last days, in which days with more volume weigh more."
    word = "VWAP"

    type: Literal["vwap"] = "vwap"

    @property
    def unit(self) -> Unit:
        return "price"

    @property
    def lookback(self) -> int:
        return self.days - 1

    def compute(self, market: Market, axis: str) -> Floats:  # noqa: ARG002
        high, low, close = self._hlc(market)
        volume = market.bars(self.symbol, "volume")
        traded = _windows(volume, self.days, np.sum)
        paid = _windows((high + low + close) / 3 * volume, self.days, np.sum)
        result = np.full(len(close), np.nan)
        some = traded > 0
        result[some] = paid[some] / traded[some]
        return result


class Obv(_OfSymbol):
    label = "Volume balance (OBV)"
    help = "Adds the volume of rising days and takes away that of falling days. Compare it only with itself."

    type: Literal["obv"] = "obv"

    @property
    def unit(self) -> Unit:
        return "volume total"

    @property
    def lookback(self) -> int:
        return 1

    def compute(self, market: Market, axis: str) -> Floats:  # noqa: ARG002
        close, volume = market.bars(self.symbol, "close"), market.bars(self.symbol, "volume")
        return _by_stretch(indicators.obv, close, volume)

    def text(self) -> str:
        return _of(self.symbol, "the OBV")


class _Arithmetic(ValueComponent):
    left: Value = Field(title="First")
    right: Value = Field(title="Second")

    word: ClassVar[str]

    def text(self) -> str:
        return f"({self.left.text()} {self.word} {self.right.text()})"


class Plus(_Arithmetic):
    label = "Plus"
    help = "The sum of two values."
    word = "plus"

    type: Literal["plus"] = "plus"

    @model_validator(mode="after")
    def _check(self) -> Plus:
        _sum_unit(self.left.unit, self.right.unit, minus=False)
        return self

    @property
    def unit(self) -> Unit:
        return _sum_unit(self.left.unit, self.right.unit, minus=False)

    def compute(self, market: Market, axis: str) -> Floats:
        return market.get(self.left, axis) + market.get(self.right, axis)


class Minus(_Arithmetic):
    label = "Minus"
    help = "The difference of two values."
    word = "minus"

    type: Literal["minus"] = "minus"

    @model_validator(mode="after")
    def _check(self) -> Minus:
        _sum_unit(self.left.unit, self.right.unit, minus=True)
        return self

    @property
    def unit(self) -> Unit:
        return _sum_unit(self.left.unit, self.right.unit, minus=True)

    def compute(self, market: Market, axis: str) -> Floats:
        return market.get(self.left, axis) - market.get(self.right, axis)


class Times(_Arithmetic):
    label = "Times"
    help = "A value times a number, such as 1.02 times the close."
    word = "times"

    type: Literal["times"] = "times"

    @model_validator(mode="after")
    def _check(self) -> Times:
        if "number" not in {self.left.unit, self.right.unit}:
            msg = "one of the two must be a number"
            raise ValueError(msg)
        if "volume total" in {self.left.unit, self.right.unit}:
            _refuse_total()
        return self

    @property
    def unit(self) -> Unit:
        return self.right.unit if self.left.unit == "number" else self.left.unit

    def compute(self, market: Market, axis: str) -> Floats:
        return market.get(self.left, axis) * market.get(self.right, axis)


def _refuse_total() -> NoReturn:
    # Its level depends on the day on which the bars begin, and only comparisons of the plain value are free of that.
    msg = "the OBV has no fixed level, so it cannot be calculated with"
    raise ValueError(msg)


def _sum_unit(left: Unit, right: Unit, *, minus: bool) -> Unit:
    """What a sum or a difference counts. Raises ``ValueError`` if the two do not go together."""
    if "volume total" in {left, right}:
        _refuse_total()
    if left == right:
        return "price change" if minus and left == "price" else left
    if {left, right} == {"price", "price change"} and not (minus and left == "price change"):
        return "price"
    if "number" in {left, right}:
        return right if left == "number" else left
    msg = f"a {left} and a {right} cannot be {'subtracted' if minus else 'added'}"
    raise ValueError(msg)


VALUES: tuple[type[ValueComponent], ...] = (
    Price,
    Volume,
    Number,
    Sma,
    Ema,
    Rsi,
    Macd,
    Bollinger,
    Atr,
    Adx,
    Stochastic,
    Vwap,
    Obv,
    Highest,
    Lowest,
    Change,
    Ago,
    Plus,
    Minus,
    Times,
)

if TYPE_CHECKING:
    Value = ValueComponent
else:
    Value = Annotated[Union[VALUES], Field(discriminator="type")]  # noqa: UP007 - built from the list


# ── Conditions ───────────────────────────────────────────────────────────────


def _check_pair(left: ValueComponent, right: ValueComponent) -> None:
    """Raise ``ValueError`` for a comparison that says nothing."""
    if left.unit == right.unit == "number":
        msg = "two fixed numbers are compared"
        raise ValueError(msg)
    if left == right:
        msg = "a value is compared with itself"
        raise ValueError(msg)
    if "number" in {left.unit, right.unit}:
        if "volume total" in {left.unit, right.unit}:
            msg = "the OBV has no fixed level. Compare it with its own average or an earlier day"
            raise ValueError(msg)
    elif left.unit != right.unit:
        msg = f"a {left.unit} is compared with a {right.unit}"
        raise ValueError(msg)
    for one, other in ((left, right), (right, left)):
        if one.limits and isinstance(other, Number) and not one.limits[0] < other.value < one.limits[1]:
            msg = f"{one.text()} always lies between {one.limits[0]:g} and {one.limits[1]:g}"
            raise ValueError(msg)


def _never_beyond(value: ValueComponent, extreme: ValueComponent, kind: type[Highest | Lowest], own: str) -> None:
    """Raise ``ValueError`` if a price is to go beyond an extreme that already contains it."""
    if (
        isinstance(extreme, Highest | Lowest)
        and isinstance(extreme, kind)
        and isinstance(value, Price)
        and isinstance(extreme.source, Price)
        and extreme.source.symbol == value.symbol
        and extreme.source.of in {value.of, own}
    ):
        word = "above the highest" if kind is Highest else "below the lowest"
        msg = f"a price is never {word} of days that include its own. Use the value of 1 day ago"
        raise ValueError(msg)


def _truth(known: NDArray[np.bool_], true: NDArray[np.bool_]) -> Floats:
    return np.where(known, true.astype(np.float64), np.nan)


class _Pair(ConditionComponent):
    left: Value = Field(title="Value")
    right: Value = Field(title="Compared with")

    word: ClassVar[str]

    def text(self) -> str:
        return f"{self.left.text()} {self.word} {self.right.text()}"

    def _both(self, market: Market, axis: str) -> tuple[Floats, Floats, NDArray[np.bool_]]:
        left, right = market.get(self.left, axis), market.get(self.right, axis)
        return left, right, np.isfinite(left) & np.isfinite(right)


class Above(_Pair):
    label = "Is above"
    word = "is above"

    type: Literal["above"] = "above"

    @model_validator(mode="after")
    def _check(self) -> Above:
        _check_pair(self.left, self.right)
        _never_beyond(self.left, self.right, Highest, "high")
        _never_beyond(self.right, self.left, Lowest, "low")
        return self

    def compute(self, market: Market, axis: str) -> Floats:
        left, right, known = self._both(market, axis)
        return _truth(known, left > right)


class Below(_Pair):
    label = "Is below"
    word = "is below"

    type: Literal["below"] = "below"

    @model_validator(mode="after")
    def _check(self) -> Below:
        _check_pair(self.left, self.right)
        _never_beyond(self.left, self.right, Lowest, "low")
        _never_beyond(self.right, self.left, Highest, "high")
        return self

    def compute(self, market: Market, axis: str) -> Floats:
        left, right, known = self._both(market, axis)
        return _truth(known, left < right)


class CrossesAbove(_Pair):
    label = "Crosses above"
    help = "It is above now and was not on the day before."
    word = "crosses above"

    type: Literal["crosses_above"] = "crosses_above"

    @model_validator(mode="after")
    def _check(self) -> CrossesAbove:
        _check_pair(self.left, self.right)
        _never_beyond(self.left, self.right, Highest, "high")
        _never_beyond(self.right, self.left, Lowest, "low")
        return self

    @property
    def lookback(self) -> int:
        return 1

    def compute(self, market: Market, axis: str) -> Floats:
        left, right, known = self._both(market, axis)
        was, was_right = _shifted(left, 1), _shifted(right, 1)
        return _truth(known & np.isfinite(was) & np.isfinite(was_right), (left > right) & (was <= was_right))


class CrossesBelow(_Pair):
    label = "Crosses below"
    help = "It is below now and was not on the day before."
    word = "crosses below"

    type: Literal["crosses_below"] = "crosses_below"

    @model_validator(mode="after")
    def _check(self) -> CrossesBelow:
        _check_pair(self.left, self.right)
        _never_beyond(self.left, self.right, Lowest, "low")
        _never_beyond(self.right, self.left, Highest, "high")
        return self

    @property
    def lookback(self) -> int:
        return 1

    def compute(self, market: Market, axis: str) -> Floats:
        left, right, known = self._both(market, axis)
        was, was_right = _shifted(left, 1), _shifted(right, 1)
        return _truth(known & np.isfinite(was) & np.isfinite(was_right), (left < right) & (was >= was_right))


class Between(ConditionComponent):
    label = "Is between"
    help = "Both ends count."

    type: Literal["between"] = "between"
    value: Value = Field(title="Value")
    low: Value = Field(title="From")
    high: Value = Field(title="To")

    @model_validator(mode="after")
    def _check(self) -> Between:
        for end in (self.low, self.high):
            if self.value.unit == "number":
                msg = "the value between the two ends must not be a fixed number"
                raise ValueError(msg)
            if end.unit not in {self.value.unit, "number"} or (
                end.unit == "number" and self.value.unit == "volume total"
            ):
                msg = f"a {self.value.unit} is compared with a {end.unit}"
                raise ValueError(msg)
        if isinstance(self.low, Number) and isinstance(self.high, Number) and self.low.value >= self.high.value:
            msg = "the lower end must be below the upper end"
            raise ValueError(msg)
        return self

    def compute(self, market: Market, axis: str) -> Floats:
        value, low, high = (market.get(part, axis) for part in (self.value, self.low, self.high))
        return _truth(np.isfinite(value) & np.isfinite(low) & np.isfinite(high), (value >= low) & (value <= high))

    def text(self) -> str:
        return f"{self.value.text()} is between {self.low.text()} and {self.high.text()}"


class _Trend(ConditionComponent):
    value: Value = Field(title="Value")
    days: Annotated[int, Field(ge=1, le=100, title="Days in a row")]

    up: ClassVar[bool]
    word: ClassVar[str]

    @model_validator(mode="after")
    def _check(self) -> _Trend:
        if self.value.unit == "number":
            msg = "a fixed number neither rises nor falls"
            raise ValueError(msg)
        return self

    @property
    def lookback(self) -> int:
        return self.days

    def compute(self, market: Market, axis: str) -> Floats:
        value = market.get(self.value, axis)
        step = value - _shifted(value, 1)
        right_way = _truth(np.isfinite(step), step > 0 if self.up else step < 0)
        return _windows(right_way, self.days, np.min)

    def text(self) -> str:
        return f"{self.value.text()} {self.word} for {_count(self.days)}"


class Rising(_Trend):
    label = "Is rising"
    help = "Higher than the day before, on each of the last days."
    up = True
    word = "has risen"

    type: Literal["rising"] = "rising"


class Falling(_Trend):
    label = "Is falling"
    help = "Lower than the day before, on each of the last days."
    up = False
    word = "has fallen"

    type: Literal["falling"] = "falling"


class Weekday(ConditionComponent):
    label = "Day of the week"
    help = "The weekday of the last closed day. An order follows at the next open."

    type: Literal["weekday"] = "weekday"
    weekdays: tuple[Literal["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"], ...] = Field(
        min_length=1, max_length=4, title="Days"
    )

    @model_validator(mode="after")
    def _check(self) -> Weekday:
        _check_distinct(self.weekdays)
        return self

    def compute(self, market: Market, axis: str) -> Floats:
        weekday = (market.days(axis).astype("int64") + 3) % 7  # 1 January 1970 was a Thursday
        return np.isin(weekday, [_WEEKDAYS.index(name) for name in self.weekdays]).astype(np.float64)

    def text(self) -> str:
        return f"the last closed day is a {' or '.join(self.weekdays)}"


class DayOfMonth(ConditionComponent):
    label = "Day of the month"
    help = "The calendar day of the last closed day. An order follows at the next open."

    type: Literal["day_of_month"] = "day_of_month"
    first: int = Field(ge=1, le=31, title="From day")
    last: int = Field(ge=1, le=31, title="To day")

    @model_validator(mode="after")
    def _check(self) -> DayOfMonth:
        if self.first > self.last:
            msg = "the first day must not be after the last. For the turn of a month, use two conditions in 'any of'"
            raise ValueError(msg)
        return self

    def compute(self, market: Market, axis: str) -> Floats:
        days = market.days(axis)
        number = (days - days.astype("datetime64[M]").astype("datetime64[D]")).astype("int64") + 1
        return np.where((number >= self.first) & (number <= self.last), 1.0, 0.0)

    def text(self) -> str:
        return f"the last closed day is day {self.first} to {self.last} of its month"


class _Group(ConditionComponent):
    conditions: tuple[Condition, ...] = Field(min_length=1, max_length=_MOST_PARTS, title="Conditions")

    word: ClassVar[str]

    @model_validator(mode="after")
    def _check(self) -> _Group:
        _check_distinct(self.conditions)
        return self

    def _stacked(self, market: Market, axis: str) -> Floats:
        rows: Floats = np.asarray([market.get(item, axis) for item in self.conditions], dtype=np.float64)
        return rows

    def text(self) -> str:
        if len(self.conditions) == 1:
            return self.conditions[0].text()
        return "(" + f" {self.word} ".join(condition.text() for condition in self.conditions) + ")"


class AllOf(_Group):
    label = "All of"
    help = "True if every condition is true."
    word = "and"

    type: Literal["all"] = "all"

    def compute(self, market: Market, axis: str) -> Floats:
        rows = self._stacked(market, axis)
        # One that is false decides, whatever the unknown ones are.
        return np.where((rows == 0).any(axis=0), 0.0, np.where(np.isnan(rows).any(axis=0), np.nan, 1.0))


class AnyOf(_Group):
    label = "Any of"
    help = "True if at least one condition is true."
    word = "or"

    type: Literal["any"] = "any"

    def compute(self, market: Market, axis: str) -> Floats:
        rows = self._stacked(market, axis)
        return np.where((rows == 1).any(axis=0), 1.0, np.where(np.isnan(rows).any(axis=0), np.nan, 0.0))


class Not(ConditionComponent):
    label = "Not"
    help = "True if the condition is false. If a value is missing it stays not true."

    type: Literal["not"] = "not"
    condition: Condition = Field(title="Condition")

    def compute(self, market: Market, axis: str) -> Floats:
        return 1.0 - market.get(self.condition, axis)

    def text(self) -> str:
        return f"not {self.condition.text()}"


def _check_distinct(items: Sequence[Any]) -> None:
    if len(set(items)) != len(items):
        msg = "the same entry is there twice"
        raise ValueError(msg)


CONDITIONS: tuple[type[ConditionComponent], ...] = (
    Above,
    Below,
    Between,
    CrossesAbove,
    CrossesBelow,
    Rising,
    Falling,
    Weekday,
    DayOfMonth,
    AllOf,
    AnyOf,
    Not,
)

if TYPE_CHECKING:
    Condition = ConditionComponent
else:
    Condition = Annotated[Union[CONDITIONS], Field(discriminator="type")]  # noqa: UP007 - built from the list

for _component in (*VALUES, *CONDITIONS):
    _component.model_rebuild()
