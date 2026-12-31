"""``live.py`` as a process of its own, with a ``SimBroker`` in place of TWS.

    python tests/e2e/live_with_sim_broker.py --config config.yaml

It takes the arguments of ``live.py``. The folder ``sim/`` beside the config is the way to the broker:
``broker.pickle`` holds it from one process to the next, as IBKR keeps positions and orders while
Atlas is stopped, ``clock`` the time at which the process starts, and each ``<n>.json`` is a call,
such as ``{"call": "open_market", "kwargs": {"AAPL": 101}}``, answered in ``<n>.done``.
Alerts go to the address in ``ATLAS_TEST_TELEGRAM_URL``, if it is set, in place of Telegram.
"""

from __future__ import annotations

import itertools
import json
import os
import pickle
import sys
import threading
import time
from datetime import date, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import time_machine
import yaml
from ibapi.client import EClient


sys.path[0] = str(Path(__file__).resolve().parents[2])

import live  # noqa: E402 - needs the path above

from src.notifications import telegram  # noqa: E402 - the same
from tests.e2e.harness import hurry  # noqa: E402 - the same
from tests.e2e.sim_broker import SimBroker  # noqa: E402 - the same


_OF_ONE_PROCESS = {
    "_lock", "_clients", "_perm_ids", "_exec_ids", "_account_subscribers", "_position_subscribers",
}  # fmt: skip


class Simulation:
    """The broker of a workspace, as the test sees it from another process."""

    def __init__(self, workspace: Path) -> None:
        self.folder = workspace / "sim"
        self._numbers = itertools.count(1)

    def prepare(self, broker: SimBroker) -> None:
        """Hand *broker* over to the first process."""
        self.folder.mkdir(exist_ok=True)
        save(broker, self.folder)
        self.set_clock()

    def set_clock(self, *, running: bool = False) -> None:
        """Give the time of the test to the next process, and to the *running* one."""
        now = datetime.now().astimezone().isoformat()
        (self.folder / "clock").write_text(now, encoding="utf-8")
        if running:
            self.call("set_clock", to=now)

    def call(self, name: str, **kwargs: Any) -> Any:
        """Call a method of the broker, or read one of its attributes, in the running process."""
        number = next(self._numbers)
        request = self.folder / f"{number}.json"
        request.with_suffix(".tmp").write_text(json.dumps({"call": name, "kwargs": kwargs}), encoding="utf-8")
        request.with_suffix(".tmp").replace(request)
        answer = self.folder / f"{number}.done"
        for _ in range(200):
            if answer.exists():
                return answer.read_text(encoding="utf-8")
            time.sleep(0.05)
        pytest.fail(f"the simulated broker did not answer: {name}")


def save(broker: SimBroker, folder: Path) -> None:
    kept = {name: value for name, value in vars(broker).items() if name not in _OF_ONE_PROCESS}
    (folder / "broker.new").write_bytes(pickle.dumps(kept))
    (folder / "broker.new").replace(folder / "broker.pickle")


def _load(folder: Path) -> SimBroker:
    broker = SimBroker()
    vars(broker).update(pickle.loads((folder / "broker.pickle").read_bytes()))  # noqa: S301 - written by the test
    used = 1000 * (1 + len(broker.orders) + len(broker.fills))
    broker._perm_ids, broker._exec_ids = itertools.count(900_001 + used), itertools.count(used)
    return broker


def _serve(broker: SimBroker, folder: Path, clock: time_machine.Coordinates) -> None:
    """Carry out the calls of the test, and keep what the broker holds."""
    while True:
        for request in sorted(folder.glob("*.json"), key=lambda path: int(path.stem)):
            asked = json.loads(request.read_text(encoding="utf-8"))
            request.unlink()
            if asked["call"] == "set_clock":
                result = clock.move_to(datetime.fromisoformat(asked["kwargs"]["to"]))
            else:
                if asked["call"] == "add_history":
                    asked["kwargs"]["last"] = date.fromisoformat(asked["kwargs"]["last"])
                    opens = asked["kwargs"].get("opens") or {}
                    asked["kwargs"]["opens"] = {date.fromisoformat(day): price for day, price in opens.items()}
                what = getattr(broker, asked["call"])
                result = what(**asked["kwargs"]) if callable(what) else what
            request.with_suffix(".new").write_text(str(result), encoding="utf-8")
            request.with_suffix(".new").replace(request.with_suffix(".done"))
        with broker._lock:
            save(broker, folder)
        time.sleep(0.05)


def main() -> None:
    config = Path(sys.argv[sys.argv.index("--config") + 1])
    folder = config.resolve().parent / "sim"
    if "--wait-for-previous" in sys.argv:  # the broker must be read after the old process has saved it
        live._wait_for_previous(yaml.safe_load(config.read_text(encoding="utf-8"))["ibkr"]["trading_mode"], 60)
    broker = _load(folder)
    patch = pytest.MonkeyPatch()
    real_connect = EClient.connect
    broker.install(patch)
    if EClient.connect is real_connect:  # nothing may ever reach TWS from here, least of all a live account
        sys.exit("The connection to IBKR is not replaced")
    hurry(patch)
    if url := os.environ.get("ATLAS_TEST_TELEGRAM_URL"):
        # The address is a default of the constructor, so the constructor is what is replaced.
        patch.setattr(telegram, "TelegramNotifier", partial(telegram.TelegramNotifier, url=url))
    started = datetime.fromisoformat((folder / "clock").read_text(encoding="utf-8"))
    with time_machine.travel(started) as clock:
        threading.Thread(target=_serve, args=(broker, folder, clock), daemon=True).start()
        try:
            live.main()
        finally:
            with broker._lock:
                save(broker, folder)


if __name__ == "__main__":
    main()
