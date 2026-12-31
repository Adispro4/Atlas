"""The definition of a strategy that was built from components: the parameters of ``RuleStrategy`` and its ranked twin.

A definition holds everything that decides the trades, and nothing else.
Notes, the symbol and the schedule of a single-symbol strategy are kept
beside it. Two equal definitions trade alike.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN, SYMBOL_PATTERN
from src.strategy.components import CONDITIONS, OWN, VALUES, Atr, Component, Condition, Market, Number, Value


if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping


__all__: list[str] = [
    "RankedDefinition",
    "Side",
    "SingleDefinition",
    "StrategyDraft",
    "components_schema",
    "describe",
    "problems_of",
    "read_draft",
]

_MOST_PARTS = 150
_MOST_SYMBOLS = 500
_NAME = Annotated[str, Field(title="Name", description="Small letters, digits and _. It names runs and releases.")]


# ── Entry ────────────────────────────────────────────────────────────────────


class AtOpen(Component):
    label = "At the open"
    help = "In the opening auction of the next session, at most the usual percentage worse than the last close."

    type: Literal["open"] = "open"

    def price(self, market: Market) -> float | None:  # noqa: ARG002
        """The price from which stop-loss and target count, or ``None`` for the last close."""
        return None

    def text(self) -> str:
        return "at the next open"


class AtLimit(Component):
    label = "Limit"
    help = "Only at this price or better, on the next day."

    type: Literal["limit"] = "limit"
    at: Value = Field(title="Price")

    @model_validator(mode="after")
    def _check(self) -> AtLimit:
        _need_price(self.at)
        return self

    def price(self, market: Market) -> float | None:
        """The limit."""
        return market.last(self.at)

    def text(self) -> str:
        return f"on the next day at {self.at.text()} or better"


class AtLevel(Component):
    label = "Breakout"
    help = (
        "Only once the price has risen to this level (for a short position: fallen to it). If it opens beyond the "
        "level, it enters at the open. It pays at most the usual percentage more than the level. An order that is "
        "not filled ends with the day. A weekly strategy sends it again each day until its next decision."
    )

    type: Literal["level"] = "level"
    at: Value = Field(title="Level")

    @model_validator(mode="after")
    def _check(self) -> AtLevel:
        _need_price(self.at)
        return self

    def price(self, market: Market) -> float | None:
        """The level."""
        return market.last(self.at)

    def text(self) -> str:
        return f"once the price reaches {self.at.text()}"


Entry = Annotated[AtOpen | AtLimit | AtLevel, Field(discriminator="type")]


# ── Stop-loss and target ─────────────────────────────────────────────────────


class ByPercent(Component):
    label = "Percent"
    help = "This many percent away from the entry."

    type: Literal["percent"] = "percent"
    percent: float = Field(gt=0, lt=1000, title="Percent")

    def distance(self, market: Market, entry: float, risk: float) -> float:  # noqa: ARG002
        """How far from the entry. *risk* is the distance of the stop-loss, for a target."""
        return entry * self.percent / 100

    def text(self) -> str:
        return f"{self.percent:g}%"


class ByAtr(Component):
    label = "Daily ranges (ATR)"
    help = "A multiple of the usual daily range, so that it is wider when prices move more."

    type: Literal["atr"] = "atr"
    multiple: float = Field(default=2.0, gt=0, le=100, title="Multiple")
    days: int = Field(default=14, ge=1, le=500, title="Days")

    def parts(self) -> Iterator[Component]:
        """The range that it is measured in."""
        yield Atr(days=self.days)

    def distance(self, market: Market, entry: float, risk: float) -> float:  # noqa: ARG002
        """How far from the entry."""
        return self.multiple * market.last(Atr(days=self.days))

    def text(self) -> str:
        return f"{self.multiple:g} x ATR({self.days})"


class ByAmount(Component):
    label = "Fixed distance"
    help = "This far from the entry, in the currency of the price."

    type: Literal["amount"] = "amount"
    amount: float = Field(gt=0, title="Distance")

    def distance(self, market: Market, entry: float, risk: float) -> float:  # noqa: ARG002
        """How far from the entry."""
        return self.amount

    def text(self) -> str:
        return f"{self.amount:g}"


class ByRisk(Component):
    label = "Multiple of the risk"
    help = "A multiple of the distance between entry and stop-loss. 3 means: three times what can be lost."

    type: Literal["risk"] = "risk"
    multiple: float = Field(default=3.0, gt=0, le=100, title="Multiple")

    def distance(self, market: Market, entry: float, risk: float) -> float:  # noqa: ARG002
        """How far from the entry."""
        return self.multiple * risk

    def text(self) -> str:
        return f"{self.multiple:g} x the risk"


class AtPrice(Component):
    label = "Calculated price"
    help = "The price of a component, such as the lowest low of 10 days."

    type: Literal["price"] = "price"
    at: Value = Field(title="Price")

    @model_validator(mode="after")
    def _check(self) -> AtPrice:
        _need_price(self.at)
        return self

    def text(self) -> str:
        return self.at.text()


Stop = Annotated[ByPercent | ByAtr | ByAmount | AtPrice, Field(discriminator="type")]
Target = Annotated[ByPercent | ByAtr | ByAmount | ByRisk | AtPrice, Field(discriminator="type")]


def _need_price(value: Component) -> None:
    if isinstance(value, Number) or getattr(value, "unit", None) not in {"price", "number"}:
        msg = f"{value.text()} is not a price"
        raise ValueError(msg)
    if value.symbols() != {OWN}:
        msg = "the price must come from the traded symbol"
        raise ValueError(msg)


# ── Size ─────────────────────────────────────────────────────────────────────


class ShareOfCapital(Component):
    label = "Share of its capital"
    help = "Buys for this many percent of the capital that the strategy has."

    type: Literal["capital"] = "capital"
    percent: float = Field(default=100.0, gt=0, le=100, title="Percent")

    def text(self) -> str:
        return f"{self.percent:g}% of its capital"


class RiskOfCapital(Component):
    label = "Loss at the stop-loss"
    help = "As many shares that reaching the stop-loss costs this many percent of its capital, and never more than its capital buys."

    type: Literal["risk"] = "risk"
    percent: float = Field(default=0.5, gt=0, le=20, title="Percent")

    def text(self) -> str:
        return f"risk {self.percent:g}% of its capital, up to all of it invested"


class FixedShares(Component):
    label = "Number of shares"
    help = "Always the same number of shares, whatever its capital is."

    type: Literal["shares"] = "shares"
    shares: int = Field(ge=1, le=1_000_000, title="Shares")

    def text(self) -> str:
        return f"{self.shares:,} shares"


Size = Annotated[ShareOfCapital | RiskOfCapital | FixedShares, Field(discriminator="type")]


# ── One symbol ───────────────────────────────────────────────────────────────


class Side(BaseModel):
    """When to open a long or a short position, and when to leave it."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    when: Condition = Field(title="Open when")
    entry: Entry = Field(default=AtOpen(), title="Entry")
    stop: Stop = Field(title="Stop-loss")
    target: Target = Field(title="Target")
    close_when: Condition | None = Field(default=None, title="Close when")
    close_after: int | None = Field(default=None, ge=1, le=1000, title="Close after days")

    def components(self) -> Iterator[Component]:
        """The components at the top of each field."""
        for part in (self.when, self.entry, self.stop, self.target, self.close_when):
            if part is not None:
                yield part


class _Definition(BaseModel):
    """What both kinds have."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    name: _NAME

    @model_validator(mode="after")
    def _check_name(self) -> _Definition:
        if len(self.name) > NAME_MAX_LENGTH or not NAME_PATTERN.fullmatch(self.name):
            msg = f"the name {self.name!r} must be small letters, digits and _, and begin with a letter"
            raise ValueError(msg)
        return self


class SingleDefinition(_Definition):
    """A strategy that trades one symbol, with a stop-loss and a target for each position."""

    kind: Literal["single"] = "single"
    long: Side | None = Field(default=None, title="Long")
    short: Side | None = Field(default=None, title="Short")
    size: Size = Field(default=ShareOfCapital(), title="Size")

    @model_validator(mode="after")
    def _check(self) -> SingleDefinition:
        if self.long is None and self.short is None:
            msg = "it has rules neither for a long nor for a short position, so it can never trade"
            raise ValueError(msg)
        if self.short is not None and isinstance(self.short.target, ByPercent) and self.short.target.percent >= 100:  # noqa: PLR2004
            msg = "the target of a short position must be less than 100% away"
            raise ValueError(msg)
        if self.long is not None and isinstance(self.long.stop, ByPercent) and self.long.stop.percent >= 100:  # noqa: PLR2004
            msg = "the stop-loss of a long position must be less than 100% away"
            raise ValueError(msg)
        _check_amount(self.components())
        return self

    def components(self) -> list[Component]:
        """The components at the top of each field."""
        return [part for side in (self.long, self.short) if side is not None for part in side.components()]

    @property
    def other_symbols(self) -> list[str]:
        """Symbols that it reads without trading them."""
        return sorted(frozenset().union(*(part.symbols() for part in self.components())) - {OWN})

    @property
    def bars_needed(self) -> int:
        """Daily bars before its first decision."""
        return max(part.bars_needed() for part in self.components())


# ── A ranked list ────────────────────────────────────────────────────────────


class EqualWeights(Component):
    label = "Equal"
    help = "The same amount in each symbol."

    type: Literal["equal"] = "equal"

    def text(self) -> str:
        return "the same amount in each"


class CalmWeights(Component):
    label = "Calm symbols get more"
    help = "The less a price moved over the days, the more is invested in it (inverse volatility)."

    type: Literal["inverse_volatility"] = "inverse_volatility"
    days: int = Field(default=60, ge=5, le=500, title="Days")

    def text(self) -> str:
        return f"more in symbols that moved less over {self.days} days"


Weights = Annotated[EqualWeights | CalmWeights, Field(discriminator="type")]


class RankedDefinition(_Definition):
    """A strategy that ranks a list of symbols and holds the best of them."""

    kind: Literal["ranked"] = "ranked"
    symbols: tuple[str, ...] = Field(min_length=2, max_length=_MOST_SYMBOLS, title="Symbols")
    only_if: Condition | None = Field(default=None, title="Only symbols for which")
    rank_by: Value = Field(title="Rank by")
    best: Literal["highest", "lowest"] = Field(default="highest", title="Best is the")
    hold: int = Field(ge=1, le=_MOST_SYMBOLS, title="Hold how many")
    weights: Weights = Field(default=EqualWeights(), title="Weights")
    invested: float = Field(default=100.0, gt=0, le=100, title="Invested share of its capital in percent")
    frequency: Literal["daily", "weekly", "monthly"] = Field(default="monthly", title="How often")

    @model_validator(mode="after")
    def _check(self) -> RankedDefinition:
        if wrong := [symbol for symbol in self.symbols if not SYMBOL_PATTERN.fullmatch(symbol)]:
            msg = f"not a symbol: {', '.join(map(repr, wrong[:5]))}"
            raise ValueError(msg)
        if len(set(self.symbols)) != len(self.symbols):
            msg = "a symbol is in the list twice"
            raise ValueError(msg)
        if self.hold >= len(self.symbols) and self.only_if is None:
            msg = f"it holds {self.hold} of {len(self.symbols)} symbols, so there is nothing to choose"
            raise ValueError(msg)
        if self.rank_by.unit == "number":
            msg = "a fixed number ranks all symbols alike"
            raise ValueError(msg)
        if others := frozenset().union(*(part.symbols() for part in self.components())) - {OWN}:
            msg = f"a ranked list cannot use the prices of one certain symbol ({', '.join(sorted(others))}) yet"
            raise ValueError(msg)
        _check_amount(self.components())
        return self

    def components(self) -> list[Component]:
        """The components at the top of each field."""
        return [part for part in (self.only_if, self.rank_by) if part is not None]

    @property
    def bars_needed(self) -> int:
        """Daily bars before its first decision."""
        calm = self.weights.days + 1 if isinstance(self.weights, CalmWeights) else 1
        return max(calm, *(part.bars_needed() for part in self.components()))


class StrategyDraft(BaseModel):
    """A built strategy as it is saved: its definition, what a single symbol needs besides, and where it came from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    definition: SingleDefinition | RankedDefinition = Field(discriminator="kind")
    symbol: str = Field(default="", title="Symbol")
    """What a strategy for one symbol trades. Empty for a ranked list."""
    schedule: Literal["daily", "weekly"] = Field(default="daily", title="Decides")
    """When a strategy for one symbol decides."""
    idea: str = Field(default="", max_length=2000, title="Idea")
    note: str = Field(default="", max_length=2000, title="Note")
    """What is new in this version."""
    created_by: str = Field(default="operator", min_length=1, max_length=100, title="Created by")
    batch: str | None = Field(default=None, min_length=1, max_length=100, title="Batch of ideas")

    @model_validator(mode="after")
    def _check(self) -> StrategyDraft:
        if isinstance(self.definition, RankedDefinition):
            if self.symbol or self.schedule != "daily":
                msg = "a ranked list names its symbols and how often it decides itself"
                raise ValueError(msg)
            return self
        if not SYMBOL_PATTERN.fullmatch(self.symbol):
            msg = "choose the symbol that it trades" if not self.symbol else f"{self.symbol!r} is not a symbol"
            raise ValueError(msg)
        if self.symbol in self.definition.other_symbols:
            msg = f"{self.symbol} is the traded symbol. Leave the symbol of its values empty"
            raise ValueError(msg)
        return self

    @property
    def file(self) -> str:
        """The file in ``src/strategy/implementations`` that trades it."""
        return "built_ranked" if isinstance(self.definition, RankedDefinition) else "built_single"

    def describe(self) -> list[str]:
        """The strategy in plain English."""
        return describe(self.definition, self.symbol, self.schedule)


def read_draft(values: Mapping[str, Any]) -> StrategyDraft:
    """The strategy in *values*. Raises ``pydantic.ValidationError``, for which see ``problems_of()``."""
    definition = values.get("definition")
    if isinstance(definition, dict) and "kind" not in definition:
        values = {**values, "definition": {"kind": "single", **definition}}
    return StrategyDraft.model_validate(values)


def _check_amount(parts: list[Component]) -> None:
    waiting, count = list(parts), 0
    while waiting:
        waiting += waiting.pop().parts()
        count += 1
        if count > _MOST_PARTS:
            msg = f"it has more than {_MOST_PARTS} parts"
            raise ValueError(msg)


# ── Reading, words, and the list of components ───────────────────────────────


def problems_of(error: ValidationError) -> list[dict[str, str]]:
    """Each fault with the field that it belongs to, such as ``long.when.left.days``."""
    types = {component.model_fields["type"].default for component in (*VALUES, *CONDITIONS, *_OTHERS)}
    problems: list[dict[str, str]] = []
    for item in error.errors():
        # The type of a component stands in the path behind its field, which the form does not need.
        path: list[str] = []
        after_type = False  # what follows a type is a field of it, also if it is called the same, such as "percent"
        for step in item["loc"]:
            after_type = not after_type and (
                (step in types and bool(path)) or (path == ["definition"] and step in {"single", "ranked"})
            )
            if not after_type:
                path.append(str(step))
        text = item["msg"].removeprefix("Value error, ")
        if item["type"] == "missing":
            text = "this is missing"
        elif item["type"] == "union_tag_not_found":
            text = "choose a component"
        elif item["type"] == "too_short" and any(
            problem["field"].startswith(f"{'.'.join(path)}.") for problem in problems
        ):
            continue  # its entries are there, but none of them is right
        if text[1:2].islower():  # not a symbol such as KO
            text = text[0].lower() + text[1:]
        problems.append({"field": ".".join(path), "text": text})
    return problems


def describe(definition: SingleDefinition | RankedDefinition, symbol: str = "", schedule: str = "daily") -> list[str]:
    """The strategy in plain English, one sentence for each entry."""
    if isinstance(definition, RankedDefinition):
        return _describe_ranked(definition)
    how_often = "after each close" if schedule == "daily" else "once a week, after a close"
    lines = [f"Trades {symbol or 'one symbol'} and decides {how_often}."]
    for side, verb, away, towards in (
        (definition.long, "Buy", "below", "above"),
        (definition.short, "Sell short", "above", "below"),
    ):
        if side is None:
            continue
        lines.append(f"{verb} {side.entry.text()} when {_plain(side.when)}.")
        origin = {"open": "the last close", "limit": "the limit", "level": "that level"}[side.entry.type]
        stop, target = _distance(side.stop, away, origin), _distance(side.target, towards, origin)
        lines.append(f"Stop-loss: {stop}. Target: {target}.")
        closing = [] if side.close_when is None else [f"when {_plain(side.close_when)}"]
        if side.close_after is not None:
            closing.append(f"after {side.close_after} trading {'day' if side.close_after == 1 else 'days'}")
        if closing:
            lines.append(f"Close {', or '.join(closing)}, at the next open.")
        else:
            lines.append("There is no closing rule, so only the stop-loss or the target ends a position.")
    lines.append(f"Size: {definition.size.text()}.")
    if definition.other_symbols:
        lines.append(f"Reads {', '.join(definition.other_symbols)} without trading it.")
    return lines


def _describe_ranked(definition: RankedDefinition) -> list[str]:
    when = {"daily": "Every day", "weekly": "Once a week", "monthly": "Once a month"}[definition.frequency]
    lines = [
        f"{when}, ranks {len(definition.symbols)} symbols by {_plain(definition.rank_by)} "
        f"and holds the {definition.hold} with the {definition.best}."
    ]
    if definition.only_if is not None:
        lines.append(f"Only symbols for which {_plain(definition.only_if)}.")
    lines.append(f"Invests {definition.invested:g}% of its capital, {definition.weights.text()}.")
    lines.append("If fewer symbols qualify, the rest stays in cash.")
    return lines


def _plain(part: Component) -> str:
    text = part.text()
    return text[1:-1] if text.startswith("(") and _closes_at_end(text) else text


def _closes_at_end(text: str) -> bool:
    depth = 0
    for index, letter in enumerate(text):
        depth += (letter == "(") - (letter == ")")
        if depth == 0:
            return index == len(text) - 1
    return False


def _distance(part: Component, word: str, origin: str) -> str:
    return f"at {part.text()}" if isinstance(part, AtPrice) else f"{part.text()} {word} {origin}"


_OTHERS: tuple[type[Component], ...] = (
    AtOpen,
    AtLimit,
    AtLevel,
    ByPercent,
    ByAtr,
    ByAmount,
    ByRisk,
    AtPrice,
    ShareOfCapital,
    RiskOfCapital,
    FixedShares,
    EqualWeights,
    CalmWeights,
)


def components_schema() -> dict[str, Any]:
    """Every component with its fields, limits and help, for a form or an agent (R104)."""
    groups: dict[str, tuple[type[Component], ...]] = {
        "value": VALUES,
        "condition": CONDITIONS,
        "entry": (AtOpen, AtLimit, AtLevel),
        "stop": (ByPercent, ByAtr, ByAmount, AtPrice),
        "target": (ByPercent, ByAtr, ByAmount, ByRisk, AtPrice),
        "size": (ShareOfCapital, RiskOfCapital, FixedShares),
        "weights": (EqualWeights, CalmWeights),
    }
    return {
        "components": {
            group: [
                {
                    "type": item.model_fields["type"].default,
                    "label": item.label,
                    "help": item.help,
                    "fields": _fields(item),
                }
                for item in items
            ]
            for group, items in groups.items()
        },
        "strategies": {
            "single": _fields(SingleDefinition),
            "side": _fields(Side),
            "ranked": _fields(RankedDefinition),
            "draft": _fields(StrategyDraft),
        },
    }


def _fields(model: type[BaseModel]) -> list[dict[str, Any]]:
    properties = model.model_json_schema()
    root = properties.get("$defs", {}).get(model.__name__, properties)["properties"]
    fields = []
    for name, info in model.model_fields.items():
        if name in {"type", "kind"}:
            continue
        schema = root[name]
        options = [item for item in schema.get("anyOf", [schema]) if item.get("type") != "null"]
        plain = options[0] if len(options) == 1 else schema
        field: dict[str, Any] = {
            "name": name,
            "title": info.title or name,
            "kind": _kind_of(name, plain, schema),
            "required": info.is_required(),
        }
        if info.description:
            field["help"] = info.description
        if choices := plain.get("enum") or (plain.get("items") or {}).get("enum"):
            field["choices"] = choices
        for source, limit in (
            ("minimum", "min"),
            ("exclusiveMinimum", "above"),
            ("maximum", "max"),
            ("exclusiveMaximum", "below"),
        ):
            if source in plain:
                field[limit] = plain[source]
        if "default" in schema:
            field["default"] = schema["default"]
        fields.append(field)
    return fields


_GROUP_OF_FIELD = {
    "source": "value", "left": "value", "right": "value", "value": "value", "low": "value", "high": "value", "at": "value",
    "rank_by": "value", "condition": "condition", "conditions": "conditions", "when": "condition",
    "close_when": "condition", "only_if": "condition", "entry": "entry", "stop": "stop", "target": "target",
    "size": "size", "weights": "weights", "long": "side", "short": "side", "symbols": "symbols",
    "weekdays": "several_choices", "definition": "strategy",
}  # fmt: skip


def _kind_of(name: str, plain: dict[str, Any], schema: dict[str, Any]) -> str:
    """What the form shows for a field: another component, a number, a choice or a text."""
    if "kind" in schema:
        return str(schema["kind"])
    if "enum" in plain:
        return "choice"
    kinds = {"integer": "integer", "number": "number", "string": "text", "boolean": "yes_no"}
    if plain.get("type") in kinds:
        return kinds[plain["type"]]
    return _GROUP_OF_FIELD[name]
