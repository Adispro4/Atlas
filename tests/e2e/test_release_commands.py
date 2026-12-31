"""``research.py strategy-backtest``, ``promote``, ``recheck`` and ``retire``, one after the other."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from src.cli.research import strategy_backtest_commands
from src.cli.research.commands import main
from src.core.releases import ReleaseStore
from tests.e2e.test_strategy_backtest_command import _isolated  # noqa: F401 — a fixture
from tests.passed_steps import pass_steps
from tests.unit.backtest.test_promotion import account, folder, settings  # noqa: F401 — a fixture


if TYPE_CHECKING:
    from tests.unit.backtest.test_strategy_runs import Folder


@pytest.fixture
def atlas(folder: Folder, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Any:  # noqa: F811
    """Runs one command and returns its exit code and JSON lines."""
    monkeypatch.setattr(strategy_backtest_commands, "_IMPLEMENTATIONS", folder.implementations)
    monkeypatch.delenv("DEV_MODE", raising=False)
    path = folder.root / "config.yaml"

    def command(*arguments: str, **sections: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
        config = settings(folder, **sections).model_dump(mode="json", include={"storage", *sections})
        path.write_text(yaml.safe_dump(config))
        monkeypatch.setattr(sys, "argv", ["research.py", *arguments, "--json", "--config", str(path)])
        with pytest.raises(SystemExit) as stopped:
            main()
        assert isinstance(stopped.value.code, int)
        return stopped.value.code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]

    return command


def test_from_a_backtest_to_a_release_and_back(atlas: Any, folder: Folder) -> None:  # noqa: F811
    _, events = atlas("strategy-backtest", "--strategy", "buyer", "--symbol", "AAA", "--start", "20260202")
    run_id = events[0]["run_id"]

    code, [answer] = atlas("promote", "--run", run_id, "--strategy", "buyer")
    assert (code, answer["status"]) == (1, "failed")
    assert "no finished check on unseen data" in answer["text"]
    assert folder.rows("SELECT COUNT(*) FROM research_criteria") == [(1,)]  # kept before anything is judged
    pass_steps(folder.database, run_id, "buyer")
    code, [answer] = atlas("promote", "--run", run_id, "--strategy", "buyer", "--as", "buyer_aaa", "--note", "first")
    assert (code, answer["status"], answer["name"]) == (0, "promoted", "buyer_aaa")
    assert "Add it to execution.strategies" in answer["text"]
    release = ReleaseStore(folder.database).get("buyer_aaa")
    assert (answer["release_id"], answer["fingerprint"]) == (release.release_id, release.form.fingerprint)

    code, [answer] = atlas("recheck", "--dry-run")
    assert (code, answer["status"]) == (0, "ready")
    code, [answer] = atlas("recheck", "--dry-run", risk={"entry_collar_pct": 1.9})
    assert (code, answer["status"]) == (0, "blocked")
    code, [answer] = atlas("recheck", "buyer_aaa", risk={"entry_collar_pct": 1.9})
    assert (code, answer["status"]) == (0, "identical")
    code, [answer] = atlas("recheck", "--dry-run", risk={"entry_collar_pct": 1.9})
    assert (code, answer["status"]) == (0, "ready")
    code, [answer] = atlas("recheck", risk={"entry_collar_pct": 0.1})
    assert (code, answer["status"]) == (1, "different")

    code, [answer] = atlas("retire", "buyer_aaa")
    assert (code, answer["status"]) == (1, "failed")
    account(folder)
    code, [answer] = atlas("retire", "buyer_aaa", "--reason", "too small")
    assert (code, answer["status"]) == (0, "retired")
    assert folder.rows("SELECT retired_reason FROM strategy_releases") == [("too small",)]
    assert atlas("recheck") == (0, [])


def test_what_goes_wrong_is_one_line_and_exit_code_1(atlas: Any) -> None:
    for arguments in (
        ("promote", "--run", "nothing", "--strategy", "buyer"),
        ("recheck", "nobody"),
        ("retire", "nobody"),
    ):
        code, [answer] = atlas(*arguments)
        assert (code, answer["status"]) == (1, "failed")


def test_the_dry_run_answers_with_one_line_and_records_nothing(atlas: Any, folder: Folder) -> None:  # noqa: F811
    _, events = atlas("strategy-backtest", "--strategy", "buyer", "--symbol", "AAA", "--start", "20260202")
    run_id = events[0]["run_id"]
    before = folder.database.read_bytes()

    code, [answer] = atlas("promote", "--run", run_id, "--strategy", "buyer", "--as", "buyer_aaa", "--dry-run")

    assert (code, answer["ok"], answer["name"], answer["can_promote"]) == (0, True, "buyer_aaa", False)
    assert [stage["name"] for stage in answer["stages"]][-1] == "repeated"
    assert folder.database.read_bytes() == before  # not even the criteria
    code, [answer] = atlas("promote", "--run", "nothing", "--strategy", "buyer", "--dry-run")
    assert (code, answer["ok"]) == (1, False)
    assert answer["problems"] == [{"field": "", "text": "there is no run nothing"}]
