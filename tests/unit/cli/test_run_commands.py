"""``research.py runs`` and ``research.py reference``: one JSON document for each question."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
from contextlib import closing
from typing import TYPE_CHECKING, Any

import pytest
import time_machine
import yaml

from src.cli.research.commands import main
from tests.unit.backtest.test_strategy_runs import TODAY, Folder, buyer


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A fixed day, and the log handlers of before, which ``main()`` replaces."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    monkeypatch.delenv("DEV_MODE", raising=False)
    with time_machine.travel(TODAY, tick=False):
        yield
    for handler in root.handlers[:]:
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.handlers, root.level = handlers, level


@pytest.fixture
def folder(tmp_path: Path) -> Folder:
    made = Folder(tmp_path)
    made.bars("AAA")
    made.bars("BBB")
    made.rates()
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(made.settings().model_dump(mode="json", include={"storage"})))
    return made


Command = tuple[int, dict[str, Any]]


@pytest.fixture
def command(
    folder: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Callable[..., Command]:
    def call(*arguments: str) -> Command:
        config = str(folder.root / "config.yaml")
        monkeypatch.setattr(sys, "argv", ["research.py", f"--config={config}", *arguments])
        capsys.readouterr()
        with pytest.raises(SystemExit) as stopped:
            main()
        assert isinstance(stopped.value.code, int)
        [line] = capsys.readouterr().out.splitlines()
        return stopped.value.code, json.loads(line)

    return call


def test_without_a_database_the_lists_are_empty(command: Callable[..., Command], folder: Folder) -> None:
    assert command("runs", "list") == (0, {"ok": True, "runs": []})
    assert command("reference", "list") == (0, {"ok": True, "references": []})
    assert not folder.database.exists()


def test_the_list_is_filtered(command: Callable[..., Command], folder: Folder) -> None:
    one, _ = folder.run(buyer(), batch="ideas", created_by="agent")
    two, _ = folder.run(buyer(name="pair", symbol=""))
    stopped, _ = folder.run(buyer(), stop=lambda: True)

    _, answer = command("runs", "list")
    assert {item["run_id"] for item in answer["runs"]} == {one, two, stopped}
    for options, wanted in (
        (("--strategy", "pair"), {two}),
        (("--status", "stopped"), {stopped}),
        (("--created-by", "agent"), {one}),
        (("--batch", "ideas"), {one}),
        (("--strategy", "nobody"), set()),
    ):
        _, answer = command("runs", "list", *options)
        assert {item["run_id"] for item in answer["runs"]} == wanted, options


def test_show_holds_what_the_result_page_shows(command: Callable[..., Command], folder: Folder) -> None:
    run_id, _ = folder.run(buyer())

    code, answer = command("runs", "show", run_id)

    assert code == 0
    assert answer["run"]["request"]["strategies"][0]["symbol"] == "AAA"
    assert "risk" in answer["run"]["settings"]
    assert set(answer["figures"]) == {"GBP", "USD"}
    assert answer["figures"]["USD"]["trades"] == len(answer["trades"]) > 0
    assert answer["symbols"][0]["symbol"] == "AAA"
    assert answer["run"]["notices"] == []
    assert answer["reference"] is None
    assert "signals" not in answer
    _, answer = command("runs", "show", run_id, "--signals")
    assert any(signal["orders"] for signal in answer["signals"])


def test_show_holds_holding_and_cash_and_null_for_an_older_run(command: Callable[..., Command], folder: Folder) -> None:
    run_id, _ = folder.run(buyer(weight=0.5))

    _, answer = command("runs", "show", run_id)

    assert set(answer["holding"]) == {"GBP", "USD"}
    assert set(answer["holding"]["GBP"]["strategies"]) == {"buyer"}
    assert set(answer["holding"]["GBP"]["portfolio"]) == {"total_return", "cagr", "sharpe", "max_drawdown"}
    assert answer["cash"]["rate_pct"] == 4.0
    assert answer["cash"]["USD"]["total_return"] > 0

    with closing(sqlite3.connect(folder.database)) as connection, connection:
        connection.execute("DROP TABLE backtest_holding_figures")
    code, answer = command("runs", "show", run_id)

    assert code == 0
    assert (answer["holding"], answer["cash"]) == (None, None)


def test_compare_answers_with_the_differences(command: Callable[..., Command], folder: Folder) -> None:
    one, _ = folder.run(buyer(weight=0.5))
    two, _ = folder.run(buyer(weight=0.25))

    code, answer = command("runs", "compare", one, two, "--currency", "USD")

    assert code == 0
    assert (answer["currency"], answer["runs"]) == ("USD", [one, two])
    assert "Strategy buyer: weight (% of the money)" in [row["name"] for row in answer["settings"]]
    assert answer["trades"] is not None


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        (("runs", "show", "nothing"), "there is no run nothing"),
        (("runs", "compare", "{run}"), "two, three or four"),
        (("runs", "compare", "{run}", "{run}"), "different runs"),
        (("runs", "compare", "{run}", "nothing"), "there is no run nothing"),
        (("runs", "compare", "{run}", "{stopped}"), "is not finished"),
        (("reference", "add", "nothing"), "there is no run nothing"),
        (("reference", "add", "{stopped}"), "is not finished"),
        (("reference", "remove", "{run}"), "is not a reference"),
    ],
)
def test_what_cannot_be_done_is_answered_with_problems(
    command: Callable[..., Command], folder: Folder, arguments: tuple[str, ...], text: str
) -> None:
    run_id, _ = folder.run(buyer())
    stopped, _ = folder.run(buyer(), stop=lambda: True)

    code, answer = command(*(part.format(run=run_id, stopped=stopped) for part in arguments))

    assert code == 1
    assert answer["ok"] is False
    assert text in answer["problems"][0]["text"]


def test_a_check_of_a_run_that_is_no_reference_fails(command: Callable[..., Command], folder: Folder) -> None:
    run_id, _ = folder.run(buyer())

    code, answer = command("reference", "check", run_id)

    assert code == 1
    assert answer == {"kind": "failed", "text": f"not a reference run: {run_id}"}


def test_a_damaged_database_is_answered(command: Callable[..., Command], folder: Folder) -> None:
    folder.database.parent.mkdir(exist_ok=True)
    folder.database.write_bytes(b"not a database" * 100)

    for arguments in (("runs", "list"), ("reference", "list")):
        code, answer = command(*arguments)
        assert (code, answer["ok"]) == (1, False), arguments
    code, answer = command("reference", "check")
    assert (code, answer["kind"]) == (1, "failed")
