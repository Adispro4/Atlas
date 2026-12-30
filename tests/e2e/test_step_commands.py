"""``research.py`` from a definition to the check on unseen data, each command in a process of its own."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.unit.backtest.research_lab import DIP, Lab


_ROOT = Path(__file__).resolve().parents[2]
_RANGES = [
    {"paths": ["long.when.right.days"], "values": [2, 3, 5]},
    {"paths": ["long.close_after"], "values": [1, 2, 3]},
]
_STRATEGY = {"definition": DIP | {"name": "e2e_dip"}, "symbol": "AAA"}


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    made = Lab(tmp_path)
    made.backtest["search_processes"] = 2
    config = made.settings().model_dump(mode="json", include={"storage"}) | {"backtest": made.backtest}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    return made


def command(lab: Lab, *arguments: str) -> list[str]:
    return [sys.executable, "research.py", "--config", str(lab.root / "config.yaml"), *arguments]


def research(lab: Lab, *arguments: str, given: Any = None) -> tuple[int, list[dict[str, Any]]]:
    """The exit code and the JSON lines."""
    done = subprocess.run(  # noqa: S603
        command(lab, *arguments),
        cwd=_ROOT,
        input="" if given is None else json.dumps(given),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return done.returncode, [json.loads(line) for line in done.stdout.splitlines()]


def test_a_strategy_goes_from_definition_to_the_check(lab: Lab) -> None:
    ranges = lab.root / "ranges.json"
    ranges.write_text(json.dumps(_RANGES))
    assert research(lab, "define", "save", "-", given=_STRATEGY)[0] == 0

    code, [listed] = research(lab, "ranges", "e2e_dip")
    assert (code, listed["version"]) == (0, 1)
    assert "long.close_after" in {number["path"] for number in listed["numbers"]}

    search = ("step", "search", "e2e_dip", "--start", "20250701", "--ranges", str(ranges), "--json")
    code, [estimated] = research(lab, *search, "--estimate")
    assert code == 0, estimated
    assert (estimated["combinations"], estimated["left_out"]) == (9, 0)
    assert estimated["seconds"] > 0

    code, events = research(lab, "step", "check", "e2e_dip", "--json")
    assert (code, events[-1]["kind"]) == (1, "failed")
    assert "walk-forward" in events[-1]["text"]

    for arguments, last in (
        ((*search, "--created-by", "agent 7", "--batch", "dips"), "search"),
        (("step", "walk-forward", "e2e_dip", "--json"), "walk_forward"),
        (("step", "check", "e2e_dip", "--json"), "check"),
    ):
        code, events = research(lab, *arguments)
        assert (code, events[0]["kind"], events[-1]["kind"]) == (0, "started", "finished"), events
        step = lab.research.get(events[0]["run_id"])
        assert step is not None
        assert (step.step, step.status) == (last, "finished")

    code, [answer] = research(lab, "steps", "e2e_dip")
    assert code == 0
    assert [item["step"] for item in answer["steps"]] == ["check", "walk_forward", "search"]
    assert answer["steps"][2]["created_by"] == "agent 7"
    assert answer["newest"]["needs_search"]
    assert answer["newest"]["covering_search"] == answer["steps"][2]["step_id"]
    assert answer["newest"]["versions_tested"] >= 1
    assert answer["newest"]["unseen_from"] == answer["steps"][0]["result"]["unseen_from"]
    assert answer["steps"][0]["result"]["score"] is not None

    # The marks are for years of real prices, so these few made-up months are refused, and with a reason.
    run_id = answer["steps"][0]["run_id"]
    code, [refused] = research(lab, "promote", "--run", run_id, "--strategy", "e2e_dip", "--json")
    assert (code, refused["status"]) == (1, "failed")
    assert "the check on unseen data did not pass: There is not enough evidence" in refused["text"]
    assert "no finished walk-forward" not in refused["text"]

    code, [refused] = research(lab, "period", "e2e_dip", "--unseen-from", "20251001")
    assert (code, refused["ok"]) == (1, False)
    assert "has shown" in refused["problems"][0]["text"]
    assert research(lab, "period", "e2e_dip", "--unseen-from", "20270101")[0] == 0


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        (("ranges", "nobody"), "no strategy nobody"),
        (("steps", "nobody"), "no strategy nobody"),
        (("period", "nobody", "--unseen-from", "20250101"), "no strategy nobody"),
        (("period", "dip", "--unseen-from", "2025-01-01"), "YYYYMMDD"),
    ],
)
def test_what_cannot_be_answered_says_why(lab: Lab, arguments: tuple[str, ...], text: str) -> None:
    code, [answer] = research(lab, *arguments)

    assert (code, answer["ok"]) == (1, False)
    assert text in answer["problems"][0]["text"]


@pytest.mark.skipif(sys.platform == "win32", reason="sends Ctrl+C to a process group, which needs POSIX")
def test_ctrl_c_stops_a_search_on_several_processes(lab: Lab) -> None:
    many = [
        {"paths": ["long.stop.percent"], "values": list(range(1, 31))},
        {"paths": ["long.target.percent"], "values": list(range(1, 21))},
    ]
    arguments = command(lab, "step", "search", "dip", "--start", "20250701", "--ranges", "-", "--json")
    running = subprocess.Popen(  # noqa: S603
        arguments,
        cwd=_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    try:
        assert running.stdin is not None
        assert running.stdout is not None
        running.stdin.write(json.dumps(many))
        running.stdin.close()
        for line in running.stdout:
            if json.loads(line)["kind"] == "progress":
                break
        began = time.monotonic()
        os.killpg(running.pid, signal.SIGINT)  # as Ctrl+C in a console reaches every process
        rest = running.stdout.read()
        assert running.wait(timeout=30) == 3
    finally:
        if running.poll() is None:
            os.killpg(running.pid, signal.SIGKILL)

    assert time.monotonic() - began < 10
    assert json.loads(rest.splitlines()[-1])["kind"] == "stopped"
    [step] = lab.research.steps("dip")
    assert (step.status, lab.research.tries(step.step_id)) == ("stopped", [])
