"""From a finished check, over the Promote page, to a release in the database, with the real ``research.py``."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import yaml
from fastapi.testclient import TestClient

from src.core.releases import ReleaseStore
from src.dashboard.app import create_app
from src.dashboard.jobs import ENDED, RELEASE_PROMOTE
from src.dashboard.settings import load_settings
from src.data.historical.metadata import MetadataIndex
from tests.e2e.test_step_commands import research
from tests.unit.backtest.research_lab import DIP, Lab


if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_a_checked_strategy_is_promoted_from_its_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab = Lab(tmp_path)
    lab.change(lambda _day: True, lambda count: 1.004**count)
    metadata = MetadataIndex(tmp_path / "historical" / "metadata.sqlite")
    for symbol in ("AAA", "BBB"):
        metadata.update_last_downloaded(symbol, "STK", "SMART", "USD", "1 day", datetime(2026, 3, 16, tzinfo=UTC))
    metadata.close()
    lab.backtest |= {"least_confidence": 0.5, "least_unseen_trades": 1}
    config = lab.settings().model_dump(mode="json", include={"storage"}) | {"backtest": lab.backtest}
    config["storage"] |= {
        "live_state_db": str(tmp_path / "state.sqlite"),
        "audit_db": str(tmp_path / "audit.sqlite"),
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    (tmp_path / "dashboard.yaml").write_text(
        yaml.safe_dump({"research_config": "config.yaml", "accounts": ["config.yaml"]})
    )
    name = str(DIP["name"])
    for step, options in (("walk-forward", ("--start", "20250701")), ("check", ())):
        code, events = research(lab, "step", step, name, *options, "--json")
        assert code == 0, events
    run_id = events[0]["run_id"]
    [checked] = [one for one in lab.research.steps(name) if one.step == "check"]
    assert checked.run_id is not None, events
    assert run_id == checked.step_id

    monkeypatch.chdir(tmp_path)
    app = create_app(load_settings(tmp_path / "dashboard.yaml"))
    dashboard = app.state.dashboard
    queue = app.state.jobs
    client = TestClient(app, base_url="http://127.0.0.1:8420")
    address = f"run={checked.run_id}&strategy={name}"

    page = client.get(f"/promote?{address}")

    assert "Trades AAA and decides after each close." in page.text
    assert " disabled>Promote" not in page.text, page.text
    assert ReleaseStore(lab.database).names() == []
    assert "Promote dip as dip_aaa?" in client.get(f"/promote/confirm?{address}&name=dip_aaa").text

    sent = client.post(
        "/promote",
        data={"run": checked.run_id, "strategy": name, "name": "dip_aaa", "note": "--first", "confirmed": "yes"},
        headers={"X-Atlas-Token": dashboard.token, "HX-Request": "true"},
    )
    assert sent.status_code == 204, sent.text
    [job] = [one for one in queue.queued() if one.kind == RELEASE_PROMOTE.name]
    deadline = time.monotonic() + 120
    while queue.get(job.id).status not in ENDED:
        assert time.monotonic() < deadline, queue.tail(job.id, 20)
        queue.tick()
        time.sleep(0.1)

    done = queue.get(job.id)
    assert done.status.value == "finished", (done.error, queue.tail(job.id, 20))
    assert "dip_aaa is now release" in done.progress_text
    release = ReleaseStore(lab.database).get("dip_aaa")
    assert (release.run_id, release.note) == (checked.run_id, "--first")
    finished = client.get(f"/runs/{job.id}").text
    assert 'href="/trading/paper">Add it to paper trading</a>' in finished
