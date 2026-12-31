"""``research.py go-live`` with the config files of two accounts (R23, R72)."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from src.cli.research.commands import main
from src.core.releases import ReleaseStore
from tests.e2e.test_strategy_backtest_command import _isolated  # noqa: F401 — a fixture
from tests.unit.backtest.test_live_promotion import _today, accounts, folder  # noqa: F401 — fixtures


if TYPE_CHECKING:
    from pathlib import Path

    from tests.unit.backtest.test_live_promotion import Accounts


@pytest.fixture
def go_live(
    accounts: Accounts,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> Any:
    monkeypatch.delenv("DEV_MODE", raising=False)

    def command(*arguments: str, **promotion: Any) -> tuple[int, dict[str, Any]]:
        files = []
        for config in (accounts.live_config(promotion=promotion) if promotion else accounts.live, accounts.paper):
            files.append(tmp_path / f"{config.ibkr.trading_mode}.yaml")
            sections = {"ibkr", "storage", "promotion"}
            files[-1].write_text(yaml.safe_dump(config.model_dump(mode="json", include=sections)))
        options = [f"--config={files[0]}", f"--paper-config={files[1]}", f"--dashboard-db={accounts.dashboard.path}"]
        monkeypatch.setattr(sys, "argv", ["research.py", "go-live", "buyer", *arguments, "--json", *options])
        with pytest.raises(SystemExit) as stopped:
            main()
        assert isinstance(stopped.value.code, int)
        return stopped.value.code, json.loads(capsys.readouterr().out.splitlines()[-1])

    return command


def test_look_then_go(go_live: Any, accounts: Accounts) -> None:  # noqa: F811
    code, answer = go_live("--dry-run")
    assert (code, answer["ok"], answer["ready"], answer["problems"]) == (0, True, True, [])
    assert (answer["release_id"], answer["replaces"], answer["start_share"]) == (accounts.release_id, None, 0.25)
    assert [item["passed"] for item in answer["criteria"]] == [True] * 5
    live = ReleaseStore(accounts.folder.database, "live")
    assert live.names() == []

    code, answer = go_live()
    assert (code, answer["status"]) == (1, "failed")
    assert "say which release you looked at" in answer["text"]
    code, answer = go_live(f"--release={accounts.release_id}", "--note=enough")
    assert (code, answer["status"], answer["release_id"]) == (0, "live", accounts.release_id)
    assert "with 25% of its weight at first" in answer["text"]
    assert live.get("buyer").note == "enough"


def test_the_command_itself_refuses(go_live: Any, accounts: Accounts) -> None:  # noqa: F811
    code, answer = go_live("--dry-run", allow_live=False)
    assert (code, answer["ready"], answer["enabled"]) == (0, False, False)
    code, answer = go_live(f"--release={accounts.release_id}", allow_live=False)
    assert (code, answer["status"]) == (1, "failed")
    assert "switched off" in answer["text"]
    accounts.compared(days=2, trades=0)
    code, answer = go_live(f"--release={accounts.release_id}")
    assert "2 of 30 trading days" in answer["text"]
    assert ReleaseStore(accounts.folder.database, "live").names() == []
