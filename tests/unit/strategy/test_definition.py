"""What a definition allows, how a fault is told, and the words for a strategy."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from src.strategy.definition import (
    RankedDefinition,
    SingleDefinition,
    components_schema,
    describe,
    problems_of,
    read_draft,
)
from tests.unit.strategy.built import CLOSE, above, below, number, ranked, side, single


def problems(definition: dict[str, Any], **values: Any) -> dict[str, str]:
    given = {"definition": definition} | ({"symbol": "KO"} if definition.get("kind") != "ranked" else {}) | values
    with pytest.raises(ValidationError) as refused:
        read_draft(given)
    return {item["field"]: item["text"] for item in problems_of(refused.value)}


def test_the_field_of_each_fault_is_named_without_types() -> None:
    rule = {
        "type": "all",
        "conditions": [above(CLOSE, {"type": "sma", "days": 0}), {"type": "below", "left": {"type": "rsi", "days": 2}}],
    }

    assert problems({"name": "x", "long": {"when": rule, "stop": {}, "target": {"type": "risk"}}}) == {
        "definition.long.when.conditions.0.right.days": "input should be greater than or equal to 1",
        "definition.long.when.conditions.1.right": "this is missing",
        "definition.long.stop": "choose a component",
    }


def test_a_field_that_is_called_like_its_type_is_named() -> None:
    stop, target = {"type": "percent", "percent": 0}, {"type": "amount", "amount": -1}
    definition = single(long=side(above(CLOSE, number(1)), stop=stop, target=target))

    assert set(problems(definition)) == {"definition.long.stop.percent", "definition.long.target.amount"}


SHARED: list[tuple[dict[str, Any], str, str]] = [
    ({"kind": "single", "name": "x"}, "definition", "it can never trade"),
    (single("Bad name"), "definition", "small letters"),
    (single("x\n"), "definition", "small letters"),
    (
        single(long=side(above(CLOSE, number(1)), stop={"type": "percent", "percent": 100})),
        "definition",
        "less than 100",
    ),
    (
        single(short=side(above(CLOSE, number(1)), target={"type": "percent", "percent": 100})),
        "definition",
        "less than",
    ),
    (
        single(long=side(above(CLOSE, number(1)), stop={"type": "price", "at": {"type": "rsi", "days": 2}})),
        "definition.long.stop",
        "is not a price",
    ),
    (
        single(long=side(above(CLOSE, number(1)), entry={"type": "limit", "at": {"type": "price", "symbol": "PEP"}})),
        "definition.long.entry",
        "must come from the traded symbol",
    ),
    (
        single(long=side(above(CLOSE, number(1)), entry={"type": "level", "at": number(100)})),
        "definition.long.entry",
        "is not a price",
    ),
    (single(long=side(above(CLOSE, number(1)), stop={"type": "risk"})), "definition.long.stop", "input tag 'risk'"),
    (ranked(symbols=["AAA", "AAA"]), "definition", "twice"),
    (ranked(symbols=["AAA", "b b"]), "definition", "not a symbol: 'b b'"),
    (ranked(hold=3), "definition", "nothing to choose"),
    (ranked(rank_by=number(4)), "definition", "ranks all symbols alike"),
    (ranked(rank_by={"type": "price", "symbol": "PEP"}), "definition", "one certain symbol (PEP)"),
]


@pytest.mark.parametrize(("definition", "field", "text"), SHARED)
def test_what_can_never_trade_is_refused(definition: dict[str, Any], field: str, text: str) -> None:
    found = problems(definition)

    assert list(found) == [field]
    assert text in found[field]


def test_a_definition_has_a_most_of_parts() -> None:
    rule: dict[str, Any] = above(CLOSE, number(1))
    for _ in range(3):
        inner = rule
        rule = {
            "type": "all",
            "conditions": [{"type": "any", "conditions": [inner, above(CLOSE, number(9 + n))]} for n in range(6)],
        }

    assert "more than 150 parts" in problems(single(long=side(rule)))["definition"]


@pytest.mark.parametrize(
    ("values", "text"),
    [
        ({"symbol": ""}, "choose the symbol"),
        ({"symbol": "k o"}, "'k o' is not a symbol"),
        ({"symbol": "PEP"}, "PEP is the traded symbol"),
    ],
)
def test_a_single_symbol_has_to_be_named(values: dict[str, Any], text: str) -> None:
    definition = single(long=side(above(CLOSE, {"type": "price", "symbol": "PEP"})))

    assert text in problems(definition, **values)[""]


def test_a_ranked_list_has_no_symbol_or_schedule_besides() -> None:
    assert "names its symbols" in problems(ranked(), symbol="KO")[""]
    assert "names its symbols" in problems(ranked(), schedule="weekly")[""]


def test_a_draft_without_a_kind_is_for_one_symbol() -> None:
    draft = read_draft({"definition": {"name": "x", "long": side(above(CLOSE, number(1)))}, "symbol": "KO"})

    assert isinstance(draft.definition, SingleDefinition)
    assert (draft.file, draft.created_by, draft.batch) == ("built_single", "operator", None)


def test_the_words_for_a_strategy_of_one_symbol() -> None:
    pullback = {"type": "all", "conditions": [
        above(CLOSE, {"type": "sma", "days": 200}), below({"type": "rsi", "days": 2}, number(10)),
    ]}  # fmt: skip
    definition = SingleDefinition.model_validate(
        single(
            long=side(
                pullback,
                stop={"type": "atr"},
                target={"type": "risk"},
                close_when=above({"type": "rsi", "days": 2}, number(60)),
                close_after=10,
            ),
            short=side(
                above(CLOSE, {"type": "price", "symbol": "PEP"}),
                entry={"type": "limit", "at": {"type": "price", "of": "high"}},
            ),
            size={"type": "risk"},
        )
    )

    assert describe(definition, "KO", "weekly") == [
        "Trades KO and decides once a week, after a close.",
        "Buy at the next open when the close is above SMA(200) and RSI(2) is below 10.",
        "Stop-loss: 2 x ATR(14) below the last close. Target: 3 x the risk above the last close.",
        "Close when RSI(2) is above 60, or after 10 trading days, at the next open.",
        "Sell short on the next day at the high or better when the close is above the close of PEP.",
        "Stop-loss: 5% above the limit. Target: 10% below the limit.",
        "There is no closing rule, so only the stop-loss or the target ends a position.",
        "Size: risk 0.5% of its capital, up to all of it invested.",
        "Reads PEP without trading it.",
    ]
    assert definition.bars_needed == 200


def test_the_words_for_a_breakout() -> None:
    level = {"type": "level", "at": {"type": "highest", "days": 20}}
    lines = describe(SingleDefinition.model_validate(single(long=side(above(CLOSE, number(1)), entry=level))), "KO")
    assert lines[1].startswith("Buy once the price reaches the highest of the ")
    assert lines[1].endswith("over 20 days when the close is above 1.")
    assert lines[2] == "Stop-loss: 5% below that level. Target: 10% above that level."


def test_the_words_for_a_ranked_list() -> None:
    definition = RankedDefinition.model_validate(
        ranked(only_if=above(CLOSE, {"type": "sma", "days": 50}), weights={"type": "inverse_volatility"}, invested=90)
    )

    assert describe(definition) == [
        "Once a month, ranks 3 symbols by the change of the close over 2 days in percent and holds the 2 with the highest.",
        "Only symbols for which the close is above SMA(50).",
        "Invests 90% of its capital, more in symbols that moved less over 60 days.",
        "If fewer symbols qualify, the rest stays in cash.",
    ]
    assert definition.bars_needed == 61


def test_the_list_of_components_says_what_a_form_needs() -> None:
    listed = components_schema()
    groups = listed["components"]

    kinds = {field["kind"] for items in groups.values() for item in items for field in item["fields"]}
    kinds |= {field["kind"] for fields in listed["strategies"].values() for field in fields}
    forms = {
        "symbol",
        "integer",
        "number",
        "text",
        "choice",
        "several_choices",
        "conditions",
        "side",
        "symbols",
        "strategy",
    }
    assert kinds <= forms | set(groups)
    for items in groups.values():
        for item in items:
            assert item["label"]
            for field in item["fields"]:
                assert ("choices" in field) == ("choice" in field["kind"])
    [average] = [item for item in groups["value"] if item["type"] == "sma"]
    assert average["fields"][1] == {
        "name": "days", "title": "Days", "kind": "integer", "required": True, "min": 1, "max": 500,
    }  # fmt: skip
