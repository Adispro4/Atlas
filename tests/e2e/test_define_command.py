"""``research.py components`` and ``define``, and a backtest of what they saved."""

from __future__ import annotations

import io
import json
import sys
from typing import TYPE_CHECKING, Any

import pytest

from src.cli.research import define_commands
from src.cli.research.commands import main
from src.core.set_aside import SetAsideStore
from tests.e2e.test_strategy_backtest_command import _isolated, folder  # noqa: F401 - fixtures
from tests.unit.strategy.built import CLOSE, above, below, number, ranked, side, single


if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.unit.backtest.test_strategy_runs import Folder

    type Research = Callable[..., tuple[int, list[dict[str, Any]]]]

DIP = {
    "definition": single(
        "dip",
        long=side(below(CLOSE, {"type": "sma", "days": 3}), close_after=2),
        size={"type": "capital", "percent": 50},
    ),
    "symbol": "AAA",
}
START = ("--start", "20260202", "--json")


@pytest.fixture
def research(folder: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Research:  # noqa: F811
    """Runs ``research.py``. Returns the exit code and the JSON lines."""
    monkeypatch.setattr(define_commands, "_IMPLEMENTATIONS", folder.implementations)
    for name, class_name in (("built_single", "RuleStrategy"), ("built_ranked", "RankedRuleStrategy")):
        folder.write_strategy(name, f"from src.strategy.rule_strategy import {class_name}\n")

    def run(*arguments: str, given: Any = None) -> tuple[int, list[dict[str, Any]]]:
        config = str(folder.root / "config.yaml")
        monkeypatch.setattr(sys, "argv", ["research.py", "--config", config, *arguments])
        monkeypatch.setattr(sys, "stdin", io.StringIO(given if isinstance(given, str) else json.dumps(given)))
        capsys.readouterr()
        with pytest.raises(SystemExit) as stopped:
            main()
        return int(stopped.value.code or 0), [json.loads(line) for line in capsys.readouterr().out.splitlines()]

    return run


def test_the_components_are_listed(research: Research) -> None:
    code, [listed] = research("components")

    assert code == 0
    assert {"value", "condition", "stop", "size"} <= set(listed["components"])


def test_a_strategy_is_checked_without_saving_it(research: Research, folder: Folder) -> None:  # noqa: F811
    code, [answer] = research("define", "check", "-", given=DIP)

    assert (code, answer["ok"], answer["bars_needed"]) == (0, True, 3)
    assert answer["text"][1] == "Buy at the next open when the close is below SMA(3)."
    assert not folder.database.exists()


@pytest.mark.parametrize(
    ("given", "field", "text"),
    [
        ({"definition": single(long={"when": {}})}, "definition.long.when", "choose a component"),
        ([], "", "must be a JSON object"),
        ("{", "", "Expecting property name"),
        ({}, "definition", "this is missing"),
        (DIP | {"definition": single("buyer")}, "", "already a strategy buyer, written as code"),
    ],
)
def test_a_refused_strategy_says_what_is_wrong(
    research: Research,
    folder: Folder,  # noqa: F811
    given: Any,
    field: str,
    text: str,
) -> None:
    code, [answer] = research("define", "save", "-", given=given)

    assert (code, answer["ok"]) == (1, False)
    assert any(problem["field"] == field and text in problem["text"] for problem in answer["problems"]), answer
    assert not folder.database.exists()


def test_a_very_deep_definition_is_refused(research: Research) -> None:
    rule = "{}"
    for _ in range(400):
        rule = f'{{"type": "not", "condition": {rule}}}'

    code, [answer] = research(
        "define", "check", "-", given=f'{{"definition": {{"name": "x", "long": {{"when": {rule}}}}}}}'
    )
    assert (code, answer["ok"]) == (1, False)


def test_versions_are_saved_listed_shown_copied_and_deleted(research: Research, folder: Folder) -> None:  # noqa: F811
    path = folder.root / "dip.json"
    path.write_text(json.dumps(DIP | {"created_by": "agent 7", "batch": "dips"}), encoding="utf-8")
    assert research("define", "save", str(path))[1][0]["version"] == 1
    changed = DIP | {"schedule": "weekly", "note": "less often"}
    assert research("define", "save", "-", given=changed)[1][0]["version"] == 2
    copy = DIP | {"definition": DIP["definition"] | {"name": "dip_copy"}}  # type: ignore[operator]
    assert research("define", "save", "-", "--copied-from", "dip", given=copy)[0] == 0

    [listed] = research("define", "list")[1]
    assert [(item["name"], item["version"], item["copied_from"]) for item in listed["strategies"]] == [
        ("dip", 2, None),
        ("dip_copy", 1, "dip 2"),
    ]
    [shown] = research("define", "show", "dip")[1]
    assert shown["text"][0] == "Trades AAA and decides once a week, after a close."
    assert [(item["version"], item["created_by"], item["batch"]) for item in shown["versions"]] == [
        (2, "operator", None),
        (1, "agent 7", "dips"),
    ]

    assert research("define", "delete", "dip")[0] == 0
    assert research("define", "delete", "dip")[0] == 1
    assert research("define", "show", "nobody")[0] == 1
    assert [item["name"] for item in research("define", "list")[1][0]["strategies"]] == ["dip_copy"]


def test_the_newest_version_is_set_aside_and_taken_back(research: Research, folder: Folder) -> None:  # noqa: F811
    research("define", "save", "-", given=DIP)

    code, [answer] = research("define", "set-aside", "dip", "--reason", "too few trades", "--created-by", "agent 7")
    assert (code, answer) == (0, {"ok": True, "name": "dip", "version": 1})
    decided = SetAsideStore(folder.database).get("dip", 1)
    assert decided is not None
    assert (decided.reason, decided.created_by) == ("too few trades", "agent 7")

    assert research("define", "set-aside", "dip", "--reason", "again")[1][0]["problems"] == [
        {"field": "", "text": "version 1 of dip is set aside already"}
    ]
    assert research("define", "take-back", "dip") == (0, [{"ok": True, "name": "dip", "version": 1}])
    assert SetAsideStore(folder.database).get("dip", 1) is None

    for arguments, text in (
        (("take-back", "dip"), "version 1 of dip is not set aside"),
        (("set-aside", "dip", "--reason", "  "), "say why"),
        (("set-aside", "nobody", "--reason", "x"), "there is no strategy nobody"),
        (("take-back", "nobody"), "there is no strategy nobody"),
    ):
        code, [refused] = research("define", *arguments)
        assert (code, refused["ok"]) == (1, False)
        assert text in refused["problems"][0]["text"]


def test_a_saved_strategy_is_tested_by_its_name(research: Research, folder: Folder) -> None:  # noqa: F811
    research("define", "save", "-", given=DIP)
    slower = {**DIP["definition"], "long": side(below(CLOSE, {"type": "sma", "days": 5}))}  # type: ignore[dict-item]
    research("define", "save", "-", given=DIP | {"definition": slower})

    for version in ((), ("--version", "1")):
        code, events = research(
            "strategy-backtest", "--strategy", "dip", *version, *START, "--created-by", "agent 7", "--batch", "dips"
        )
        assert (code, events[-1]["kind"]) == (0, "finished"), events

    runs = [json.loads(text) for (text,) in folder.rows("SELECT request FROM backtest_runs ORDER BY rowid")]
    assert [(run["created_by"], run["batch"]) for run in runs] == [("agent 7", "dips")] * 2
    strategies = [run["strategies"][0] for run in runs]
    assert [(item["name"], item["file"], item["version"], item["symbol"]) for item in strategies] == [
        ("dip", "built_single", 2, "AAA"),
        ("dip", "built_single", 1, "AAA"),
    ]
    assert strategies[1]["parameters"]["long"]["close_after"] == 2
    reasons = {reason for (reason,) in folder.rows("SELECT DISTINCT exit_reason FROM backtest_trades")}
    assert "held for 2 trading days" in reasons


def test_other_parameters_make_it_a_run_without_a_version(research: Research, folder: Folder) -> None:  # noqa: F811
    research("define", "save", "-", given=DIP)

    size = json.dumps({"size": {"type": "shares", "shares": 3}})
    assert research("strategy-backtest", "--strategy", "dip", "--params", size, *START)[0] == 0

    [(text,)] = folder.rows("SELECT request FROM backtest_runs")
    assert json.loads(text)["strategies"][0]["version"] is None
    assert folder.rows("SELECT DISTINCT quantity FROM backtest_trades") == [(3,)]


def test_built_and_written_strategies_run_together(research: Research, folder: Folder) -> None:  # noqa: F811
    research("define", "save", "-", given=DIP)
    rising = above(CLOSE, {"type": "sma", "days": 3})
    rules = ranked(symbols=["AAA", "BBB"], hold=1, frequency="daily", only_if=rising)
    research("define", "save", "-", given={"definition": rules})
    request = folder.root / "request.json"
    names = [{"name": "dip"}, {"name": "ranks"}, {"name": "buyer", "symbol": "BBB"}]
    strategies = [item | {"weight": 0.3} for item in names]
    request.write_text(json.dumps({"strategies": strategies, "start": "2026-02-02"}), encoding="utf-8")

    code, events = research("strategy-backtest", "--request", str(request), "--json")

    assert (code, events[-1]["kind"]) == (0, "finished"), events
    traded = {name for (name,) in folder.rows("SELECT DISTINCT strategy FROM backtest_trades")}
    assert traded == {"dip", "ranks", "buyer"}


def test_a_condition_on_another_symbol_is_tested(research: Research, folder: Folder) -> None:  # noqa: F811
    rule = above({"type": "price", "symbol": "BBB"}, number(102))
    research("define", "save", "-", given=DIP | {"definition": single("dip", long=side(rule, close_after=1))})

    assert research("strategy-backtest", "--strategy", "dip", *START)[0] == 0
    assert folder.rows("SELECT COUNT(*) FROM backtest_trades")[0][0] > 0


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        (("--strategy", "nobody"), "unknown strategy nobody"),
        (("--strategy", "dip", "--version", "9"), "no such version"),
        (("--strategy", "dip", "--symbol", "BBB"), "was built for symbol AAA"),
        (("--strategy", "dip", "--schedule", "weekly"), "was built for schedule daily"),
        (("--strategy", "buyer", "--symbol", "AAA", "--version", "1"), "written as code"),
    ],
)
def test_what_does_not_fit_the_saved_strategy_is_refused(
    research: Research, arguments: tuple[str, ...], text: str
) -> None:
    research("define", "save", "-", given=DIP)

    code, events = research("strategy-backtest", *arguments, *START)
    assert (code, events[-1]["kind"]) == (1, "failed")
    assert text in events[-1]["text"]


def test_the_preview_says_when_the_rules_were_true(research: Research, folder: Folder) -> None:  # noqa: F811
    code, [answer] = research("preview", "-", given=DIP)

    assert (code, answer["ok"]) == (0, True)
    found, stored = answer["preview"], answer["bars"]["AAA"]
    assert (found["kind"], found["symbol"]) == ("single", "AAA")
    assert (found["days"], stored["last"]) == (stored["count"] - 2, "2026-03-13")  # today is left out
    assert found["last_day"] == stored["last"]
    assert 0 < len(found["sides"]["long"]["opens"]) < found["days"]
    assert not folder.database.exists()


def test_the_preview_reads_a_file_and_ranks_a_list(research: Research, folder: Folder) -> None:  # noqa: F811
    path = folder.root / "ranks.json"
    path.write_text(json.dumps({"definition": ranked(symbols=["AAA", "BBB"], hold=1)}), encoding="utf-8")

    code, [answer] = research("preview", str(path))

    assert (code, answer["preview"]["kind"], list(answer["bars"])) == (0, "ranked", ["AAA", "BBB"])
    assert [row["held"] for row in answer["preview"]["ranking"]] == [True, False]


def test_the_preview_names_each_symbol_without_prices(research: Research) -> None:
    rule = above({"type": "price", "symbol": "NONE"}, number(1))
    given = {"definition": single("dip", long=side(rule)), "symbol": "KO"}

    code, [answer] = research("preview", "-", given=given)

    text = "There are no stored daily prices of {}. Download them on the Data page."
    assert (code, answer["ok"]) == (1, False)
    assert answer["problems"] == [{"field": "symbol", "text": text.format(name)} for name in ("KO", "NONE")]


@pytest.mark.parametrize(
    ("given", "text"), [("{", "Expecting property name"), ({}, "this is missing"), ([], "must be a JSON object")]
)
def test_the_preview_refuses_what_it_cannot_read(research: Research, given: Any, text: str) -> None:
    code, [answer] = research("preview", "-", given=given)

    assert (code, answer["ok"]) == (1, False)
    assert text in answer["problems"][0]["text"]


def test_a_price_file_that_cannot_be_read_is_a_problem(research: Research, folder: Folder) -> None:  # noqa: F811
    [stored] = (folder.root / "historical" / "STK" / "AAA").rglob("*.parquet")
    stored.write_bytes(b"not a price file")

    code, [answer] = research("preview", "-", given=DIP)

    assert (code, answer["ok"]) == (1, False)
