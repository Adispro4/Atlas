"""Checking and saving a strategy that was built from components, for the commands and the pages alike (R104)."""

from __future__ import annotations

from bisect import bisect_left
from typing import TYPE_CHECKING, Any

import numpy as np
from pydantic import ValidationError

from src.core.const import EXTRA_BARS
from src.core.definitions import DefinitionStore, StoredDefinition
from src.strategy.components import Market
from src.strategy.definition import RankedDefinition, StrategyDraft, problems_of, read_draft
from src.strategy.rule_strategy import RankedRuleStrategy


if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    import pandas as pd
    from numpy.typing import NDArray

    from src.strategy.components import Condition
    from src.strategy.definition import SingleDefinition


__all__: list[str] = ["check_draft", "preview", "qualifying", "save_draft"]

_PREVIEW_NOTE = (
    "This shows when the rules were true, not what would have been traded. "
    "Stops, targets, positions already held and costs are not considered."
)


def check_draft(values: Any) -> tuple[StrategyDraft | None, list[dict[str, str]]]:
    """The strategy in *values*, or what is wrong with which field."""
    if not isinstance(values, dict):
        return None, [{"field": "", "text": "it must be a JSON object"}]
    try:
        return read_draft(values), []
    except ValidationError as exc:
        return None, problems_of(exc)
    except RecursionError:
        return None, [{"field": "definition", "text": "its parts are nested too deeply"}]


def save_draft(
    draft: StrategyDraft, store: DefinitionStore, *, implementations: Path, copied_from: str | None = None
) -> StoredDefinition:
    """Save *draft* as a version. Raises ``ValueError`` for a name that cannot be used, and ``sqlite3.Error``."""
    name = draft.definition.name
    if (implementations / f"{name}.py").exists():
        msg = f"there is already a strategy {name}, written as code. Choose another name"
        raise ValueError(msg)
    source = None
    if copied_from is not None:
        origin = store.get(copied_from)
        if origin is None:
            msg = f"there is no strategy {copied_from} to copy from"
            raise ValueError(msg)
        source = f"{origin.name} {origin.version}"
    elif (newest := store.get(name)) is not None:
        source = newest.copied_from
    return store.save(
        StoredDefinition(
            name=name,
            version=0,
            kind=draft.definition.kind,
            symbol=draft.symbol,
            schedule=draft.schedule,
            definition=draft.definition.model_dump(mode="json"),
            idea=draft.idea,
            note=draft.note,
            created_by=draft.created_by,
            batch=draft.batch,
            copied_from=source,
        )
    )


# ── Where the rules were true (R58) ──────────────────────────────────────────


def preview(draft: StrategyDraft, bars: Mapping[str, pd.DataFrame]) -> dict[str, Any]:
    """On which days the rules of *draft* were true, as values for JSON.

    *bars* are the finished, usable daily bars of each symbol that the strategy
    trades or reads, oldest first. Raises ``KeyError`` if one is missing.
    It counts from the first day on which the strategy could decide: its bar
    number ``bars_needed``, and for another symbol in its conditions also the
    day on which that one has as many, as the backtest asks before it starts.
    """
    if isinstance(draft.definition, RankedDefinition):
        return _preview_ranked(draft.definition, bars)
    return _preview_single(draft.definition, draft.symbol, bars)


def qualifying(definition: RankedDefinition, bars: pd.DataFrame) -> NDArray[np.bool_]:
    """On which of *bars* their symbol could be ranked: its condition is true, and it has a value to rank by.

    False on the days before the strategy could decide.
    """
    market = Market(bars)
    true: NDArray[np.bool_] = np.isfinite(market.get(definition.rank_by))
    if definition.only_if is not None:
        true &= market.get(definition.only_if) == 1
    true[: definition.bars_needed - 1] = False
    return true


def _preview_single(definition: SingleDefinition, symbol: str, bars: Mapping[str, pd.DataFrame]) -> dict[str, Any]:
    own = bars[symbol]
    days = _iso_days(own)
    needed = definition.bars_needed
    start = needed - 1
    others: dict[str, pd.DataFrame] = {}
    for other in definition.other_symbols:
        other_days = _iso_days(bars[other])
        # A bar after the newest of the traded symbol is not seen by a strategy that decides then.
        seen = bisect_left(other_days, days[-1] + "~") if days else 0
        others[other] = bars[other].iloc[:seen]
        start = max(start, bisect_left(days, other_days[needed - 1]) if seen >= needed else len(days))

    sides = {name: side for name, side in (("long", definition.long), ("short", definition.short)) if side is not None}
    counted = days[start:]
    market = Market(own, others) if counted else None

    def true_on(condition: Condition) -> NDArray[np.bool_]:
        if market is None:
            return np.zeros(0, dtype=np.bool_)
        true: NDArray[np.bool_] = market.get(condition)[start:] == 1
        return true

    def listed(true: NDArray[np.bool_]) -> list[str]:
        return [day for day, hit in zip(counted, true, strict=True) if hit]

    opens = {name: true_on(side.when) for name, side in sides.items()}
    return {
        "kind": "single",
        "symbol": symbol,
        "note": _PREVIEW_NOTE,
        "first_day": counted[0] if counted else None,
        "last_day": counted[-1] if counted else None,
        "days": len(counted),
        "sides": {
            name: {
                "opens": listed(opens[name]),
                "closes": None if side.close_when is None else listed(true_on(side.close_when)),
            }
            for name, side in sides.items()
        },
        "both": listed(np.logical_and.reduce(list(opens.values()))) if len(opens) > 1 else [],
    }


def _preview_ranked(definition: RankedDefinition, bars: Mapping[str, pd.DataFrame]) -> dict[str, Any]:
    needed = definition.bars_needed
    days = {symbol: _iso_days(bars[symbol]) for symbol in definition.symbols}
    firsts = [listed[needed - 1] for listed in days.values() if len(listed) >= needed]
    result: dict[str, Any] = {
        "kind": "ranked",
        "note": _PREVIEW_NOTE,
        "first_day": None,
        "last_day": None,
        "days": 0,
        "hold": definition.hold,
        "ranked_by": definition.rank_by.text(),
        "symbols": [],
        "ranking": [],
    }
    if not firsts:
        return result
    first = min(firsts)
    newest = max(listed[-1] for listed in days.values() if listed)

    for symbol in definition.symbols:
        counted = max(len(days[symbol]) - needed + 1, 0)
        qualified = int(qualifying(definition, bars[symbol]).sum()) if counted else 0
        result["symbols"].append({"symbol": symbol, "days": counted, "qualified": qualified})

    # What the backtest hands to the strategy: the symbols with a bar of that day and enough before it.
    universe = {
        symbol: bars[symbol].iloc[-(needed + EXTRA_BARS) :]
        for symbol in definition.symbols
        if len(days[symbol]) >= needed and days[symbol][-1] == newest
    }
    strategy = RankedRuleStrategy(definition.model_dump(mode="json"))
    held = list(strategy.generate_portfolio(universe).positions)
    rows: dict[str, dict[str, Any]] = {}
    for symbol in definition.symbols:
        row: dict[str, Any] = {"symbol": symbol, "value": None, "qualifies": False, "held": symbol in held}
        if symbol in universe:
            market = Market(universe[symbol])
            value = market.last(definition.rank_by)
            if np.isfinite(value):
                row["value"] = value
                row["qualifies"] = definition.only_if is None or market.last(definition.only_if) == 1
        elif not days[symbol] or days[symbol][-1] != newest:
            row["missing"] = "no price on this day"
        else:
            row["missing"] = "too few prices yet"
        rows[symbol] = row
    # Those that it would hold come first, the best at the top. The others keep the order of the list.
    result["ranking"] = [rows[symbol] for symbol in held] + [row for row in rows.values() if not row["held"]]
    dates = {day for listed in days.values() for day in listed if day >= first}
    result.update(first_day=first, last_day=newest, days=len(dates))
    return result


def _iso_days(frame: pd.DataFrame) -> list[str]:
    return [stamp.date().isoformat() for stamp in frame.index]
