"""An operator who does everything through the pages of the dashboard."""

from __future__ import annotations

import os
import re
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from fastapi.testclient import TestClient

from src.dashboard.app import create_app
from src.dashboard.jobs import ENDED
from src.dashboard.settings import load_settings
from tests.e2e.harness import _free_port


if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from tests.e2e.harness import Workspace

_IMPLEMENTATIONS = "src/strategy/implementations"


class Operator:
    """Presses the buttons of a dashboard on *workspace*. Its jobs and ``live.py`` are processes of their own."""

    def __init__(
        self, workspace: Workspace, repo_root: Path, *, research: Path | None = None, live: Path | None = None
    ) -> None:
        self.workspace = workspace
        self._prepare(repo_root)
        app = create_app(load_settings(workspace.folder / "dashboard.yaml"))
        self.jobs = app.state.jobs
        self.process = app.state.dashboard.trading["paper"]
        if research is not None:
            self.jobs._script = research
        if live is not None:
            self.process._script = live
        self.client = TestClient(app, base_url="http://127.0.0.1:8420")
        self.headers = {"X-Atlas-Token": app.state.dashboard.token, "HX-Request": "true"}

    def _prepare(self, repo_root: Path) -> None:
        folder, config = self.workspace.folder, self.workspace.config
        for path in (repo_root / _IMPLEMENTATIONS).glob("built_*.py"):
            (folder / _IMPLEMENTATIONS / path.name).write_bytes(path.read_bytes())
        config["monitoring"]["api_port"] = _free_port()
        config["execution"]["strategies"] = []
        self.workspace.portfolio_apart = True
        self.workspace.write_config()
        dashboard = {"research_config": "config.yaml", "accounts": ["config.yaml"]}
        (folder / "dashboard.yaml").write_text(yaml.safe_dump(dashboard), encoding="utf-8")

    # ── Pages and buttons ────────────────────────────────────────────────

    def page(self, address: str) -> str:
        """The words of a page."""
        answer = self.client.get(address)
        assert answer.status_code == 200, (address, answer.text)
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", answer.text))

    def press(self, address: str, **form: Any) -> Any:
        """Press a button, and agree to what it asks."""
        answer = self.client.post(address, data={"confirmed": "yes"} | form, headers=self.headers)
        assert answer.status_code in (200, 204), (address, answer.text)
        return answer

    def save_strategy(self, definition: dict[str, Any], symbol: str) -> None:
        draft = {"definition": definition, "symbol": symbol}
        saved = self.client.post("/strategies/save", json=draft, headers=self.headers)
        assert saved.status_code == 200, saved.text

    def run_job(self, address: str, *, seconds: float = 240, **form: Any) -> str:
        """Press a button that starts a run, and return the page of the run once it has finished."""
        self.press(address, **form)
        [job] = self.jobs.queued()
        end = time.monotonic() + seconds
        while (job := self.jobs.get(job.id)).status not in ENDED:
            assert time.monotonic() < end, self.jobs.tail(job.id, 30)
            self.jobs.tick()
            time.sleep(0.1)
        assert job.status.value == "finished", (job.error, self.jobs.tail(job.id, 40))
        return self.page(f"/runs/{job.id}")

    def add_to_portfolio(self, name: str, weight: str) -> None:
        form = self.client.get("/trading/paper").text
        found = re.search(r'name="stamp" value="([^"]+)"', form)
        assert found is not None, form
        self.press("/trading/paper/add", name=name, weight=weight, stamp=found[1])
        now = datetime.now().timestamp()
        os.utime(self.workspace.folder / "portfolio.yaml", (now, now))  # a test can have another time than its files

    # ── Waiting ──────────────────────────────────────────────────────────

    def wait(self, condition: Callable[[], Any], what: str, seconds: float = 30) -> Any:
        end = time.monotonic() + seconds
        while not (found := condition()):
            if time.monotonic() > end:
                output = (self.process.account.log_dir / "start_paper.txt").read_text(encoding="utf-8")[-4000:]
                pytest.fail(f"timed out waiting for {what}\n{self.page('/parts/trading/paper')}\n{output}")
            time.sleep(0.1)
        return found

    def shows(self, address: str, text: str, seconds: float = 30) -> None:
        self.wait(lambda: text in self.page(address), f"'{text}' on {address}", seconds)

    def held(self) -> dict[tuple[str, str], float]:
        """What the strategies hold, as ``live.py`` saved it."""
        sql = "SELECT strategy_name, symbol, quantity FROM strategy_positions WHERE quantity != 0"
        return {(name, symbol): quantity for name, symbol, quantity in self.workspace.rows("live_state", sql)}

    def end(self) -> None:
        """Leave no process behind."""
        child = self.process._child
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
