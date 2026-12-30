"""On which days a built strategy would have decided differently on the prices of another provider (R90).

It runs the calculation of the preview once on each provider's prices, over the
same days, and compares what it says. It reads nothing by itself.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pandas as pd

from src.core.const import EXTRA_BARS
from src.strategy.building import preview, qualifying
from src.strategy.definition import RankedDefinition, SingleDefinition
from src.strategy.rule_strategy import RankedRuleStrategy


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.strategy.definition import StrategyDraft


__all__: list[str] = ["HOLDINGS_BUDGET", "signal_differences", "symbols_of"]

HOLDINGS_BUDGET = 40_000
"""How many symbol-days the holdings of a ranked list are worked out for, for each provider.

Beyond it, one ranking per day takes too long, and the days on which each symbol qualified are compared instead.
"""

type Bars = Mapping[str, pd.DataFrame]


def symbols_of(draft: StrategyDraft) -> list[str]:
    """The symbols that the strategy trades or reads."""
    definition = draft.definition
    if isinstance(definition, RankedDefinition):
        return list(definition.symbols)
    return [draft.symbol, *definition.other_symbols]


def signal_differences(draft: StrategyDraft, providers: tuple[str, str], first: Bars, second: Bars) -> dict[str, Any]:
    """The differences between what *draft* does on the bars of *first* and of *second*, as values for JSON.

    Both are the finished, usable daily bars of every symbol of ``symbols_of()``,
    oldest first, named after *providers*. Only the days that both providers
    have are used, for a single symbol those of each symbol by itself, and for a
    ranked list those that all symbols have. So a difference comes from the
    prices, never from days that one of them lacks. Raises ``KeyError`` if a
    symbol is missing from *first* or *second*.
    """
    symbols = symbols_of(draft)
    definition = draft.definition
    ranked = isinstance(definition, RankedDefinition)
    frames = tuple(_by_day({symbol: bars[symbol] for symbol in symbols}) for bars in (first, second))
    if problems := [
        {"field": "symbol", "text": f"There are no stored daily prices of {', '.join(lacking)} from {provider}."}
        for provider, held in zip(providers, frames, strict=True)
        if (lacking := [symbol for symbol in symbols if held[symbol].empty])
    ]:
        return {"ok": False, "problems": problems}

    if ranked:
        common = frames[0][symbols[0]].index
        for held in frames:
            for symbol in symbols:
                common = common.intersection(held[symbol].index)
        wanted = dict.fromkeys(symbols, common)
    else:
        wanted = {symbol: frames[0][symbol].index.intersection(frames[1][symbol].index) for symbol in symbols}
    if empty := [symbol for symbol in symbols if not len(wanted[symbol])]:
        what = "all of " + ", ".join(symbols) if ranked else empty[0]
        text = f"The prices of {providers[0]} and {providers[1]} share no day for {what}."
        return {"ok": False, "problems": [{"field": "providers", "text": text}]}

    left_out = {
        provider: _left_out([held[symbol] for symbol in symbols], wanted[symbols[0]])
        for provider, held in zip(providers, frames, strict=True)
    }
    one, two = ({symbol: held[symbol].loc[wanted[symbol]] for symbol in symbols} for held in frames)
    found = preview(draft, one)
    other = preview(draft, two)
    if not found["days"]:
        text = (
            f"The strategy needs {definition.bars_needed} days of prices before it can decide. "
            f"{providers[0]} and {providers[1]} share only {len(wanted[symbols[0]])} days of {symbols[0]}"
        )
        if isinstance(definition, SingleDefinition) and definition.other_symbols:
            text += ", or too few of another symbol that it reads"
        return {"ok": False, "problems": [{"field": "providers", "text": f"{text}."}]}

    if isinstance(definition, RankedDefinition):
        compared, rules = _ranked(definition, one, two)
    else:
        compared, rules = "rules", _rules(draft, found, other, one[draft.symbol], two[draft.symbol])
    differing = {row["day"] for rule in rules for key in ("only_first", "only_second") for row in rule[key]}
    return {
        "ok": True,
        "providers": list(providers),
        "kind": "ranked" if ranked else "single",
        "symbols": symbols,
        "compared": compared,
        "first_day": found["first_day"],
        "last_day": found["last_day"],
        "days": found["days"],
        "left_out": left_out,
        "differing_days": len(differing),
        "rules": rules,
    }


def _by_day(bars: Bars) -> dict[str, pd.DataFrame]:
    """Each frame with one bar for each day, at midnight, so that two providers' days can be matched."""
    result = {}
    for symbol, frame in bars.items():
        if frame.empty:
            result[symbol] = frame
            continue
        dated = frame.set_axis(pd.DatetimeIndex(frame.index).normalize(), axis=0)
        result[symbol] = dated[~dated.index.duplicated(keep="last")]
    return result


def _left_out(frames: Sequence[pd.DataFrame], common: pd.Index) -> int:
    """The days inside the compared period that this provider has and the comparison leaves out."""
    days = frames[0].index
    for frame in frames[1:]:
        days = days.union(frame.index)
    inside = days[(days >= common[0]) & (days <= common[-1])]
    return len(inside.difference(common))


def _closes(frame: pd.DataFrame) -> dict[str, float]:
    return {stamp.date().isoformat(): float(close) for stamp, close in frame["close"].items()}


def _rule(
    label: str, symbol: str, first: Sequence[str], second: Sequence[str], closes: tuple[dict[str, float], ...]
) -> dict[str, Any]:
    one, two = set(first), set(second)

    def rows(days: set[str]) -> list[dict[str, Any]]:
        return [{"day": day, "first_close": closes[0][day], "second_close": closes[1][day]} for day in sorted(days)]

    return {
        "rule": label,
        "symbol": symbol,
        "both": len(one & two),
        "only_first": rows(one - two),
        "only_second": rows(two - one),
    }


def _rules(
    draft: StrategyDraft, first: dict[str, Any], second: dict[str, Any], one: pd.DataFrame, two: pd.DataFrame
) -> list[dict[str, Any]]:
    """The days of each rule of a strategy for one symbol."""
    words = {
        ("long", "opens"): "the rule to buy",
        ("long", "closes"): "the rule to close a long position",
        ("short", "opens"): "the rule to sell short",
        ("short", "closes"): "the rule to close a short position",
    }
    closes = _closes(one), _closes(two)
    return [
        _rule(words[side, kind], draft.symbol, days, second["sides"][side][kind], closes)
        for side, found in first["sides"].items()
        for kind, days in (("opens", found["opens"]), ("closes", found["closes"]))
        if days is not None
    ]


def _ranked(definition: RankedDefinition, first: Bars, second: Bars) -> tuple[str, list[dict[str, Any]]]:
    """For a ranked list the days on which it would hold each symbol, or else on which the symbol qualified.

    Both sets of bars have the same days for every symbol.
    """
    symbols = list(definition.symbols)
    days = [stamp.date().isoformat() for stamp in first[symbols[0]].index]
    needed = definition.bars_needed
    closes = {symbol: (_closes(first[symbol]), _closes(second[symbol])) for symbol in symbols}
    if (len(days) - needed + 1) * len(symbols) <= HOLDINGS_BUDGET:
        compared = "holdings"
        held = [_held(definition, bars, days) for bars in (first, second)]
        label = "holding {}"
    else:
        compared = "qualifying days"
        held = [
            {
                symbol: [day for day, hit in zip(days, qualifying(definition, bars[symbol]), strict=True) if hit]
                for symbol in symbols
            }
            for bars in (first, second)
        ]
        label = "whether {} qualifies"
    return compared, [
        _rule(label.format(symbol), symbol, held[0][symbol], held[1][symbol], closes[symbol])
        for symbol in symbols
        if held[0][symbol] or held[1][symbol]
    ]


def _held(definition: RankedDefinition, bars: Bars, days: Sequence[str]) -> dict[str, list[str]]:
    """The days on which the strategy would hold each symbol if it ranked on that day, as the preview does."""
    strategy = RankedRuleStrategy(definition.model_dump(mode="json"))
    needed = definition.bars_needed
    held: dict[str, list[str]] = {symbol: [] for symbol in definition.symbols}
    for position in range(needed - 1, len(days)):
        window = slice(max(position + 1 - needed - EXTRA_BARS, 0), position + 1)
        universe = {symbol: bars[symbol].iloc[window] for symbol in definition.symbols}
        for symbol in strategy.generate_portfolio(universe).positions:
            held[symbol].append(days[position])
    return held
