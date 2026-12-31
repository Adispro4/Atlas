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


def test_a_cycle_runs_to_its_end_and_each_step_can_be_read(lab: Lab) -> None:
    lab.backtest |= {"least_unseen_trades": 1, "least_confidence": 0.5}
    config = lab.settings().model_dump(mode="json", include={"storage"}) | {"backtest": lab.backtest}
    config["stress_test"] = {"scenarios": [{"name": "Spring", "start": "20250303", "end": "20250502"}]}
    (lab.root / "config.yaml").write_text(yaml.safe_dump(config))
    assert research(lab, "define", "save", "-", given=_STRATEGY)[0] == 0
    cycle = ("cycle", "e2e_dip", "--start", "20250701", "--ranges", "-", "--json")

    code, events = research(lab, *cycle, given=_RANGES)

    assert (code, events[0]["kind"], events[-1]["kind"]) == (0, "started", "finished"), events
    assert events[-1]["text"] == "the cycle ran up to the correlation."
    assert lab.rows("SELECT COUNT(*) FROM research_criteria") == [(1,)]
    code, [answer] = research(lab, "steps", "e2e_dip")
    saved = {item["step"]: item for item in answer["steps"]}
    assert list(reversed(saved)) == [
        "search",
        "walk_forward",
        "check",
        "costs",
        "stress",
        "monte_carlo",
        "correlation",
    ]
    assert {item["status"] for item in saved.values()} == {"finished"}
    assert events[-1]["run_id"] == saved["correlation"]["step_id"]

    code, [searched] = research(lab, "step", "show", saved["search"]["step_id"])
    assert (code, len(searched["tries"]), searched["days"]) == (0, 9, [])
    code, [walked] = research(lab, "step", "show", saved["walk_forward"]["step_id"])
    assert (code, walked["tries"]) == (0, [])
    assert {day["window"] for day in walked["days"]} == {1, 2}
    assert walked["step"]["result"] == saved["walk_forward"]["result"]
    code, [unknown] = research(lab, "step", "show", "nothing")
    assert (code, unknown["ok"]) == (1, False)

    source = saved["check"]["run_id"]
    code, events = research(lab, "step", "costs", "e2e_dip", "--run", source, "--json")
    assert (code, events[-1]["kind"]) == (0, "finished"), events
    step = lab.research.get(events[-1]["run_id"])
    assert step is not None
    assert step.result == saved["costs"]["result"]

    code, events = research(lab, *cycle, "--until", "monte-carlo", given=_RANGES)
    assert (code, events[-1]["text"]) == (0, "the cycle ran up to Monte Carlo.")
    code, [again] = research(lab, "steps", "e2e_dip")
    assert len(again["steps"]) == len(answer["steps"]) + 1  # only the costs that were asked for alone


def test_the_path_is_one_json_line_and_the_marks_are_kept_when_they_change(lab: Lab) -> None:
    assert research(lab, "define", "save", "-", given=_STRATEGY)[0] == 0
    assert not lab.rows("SELECT 1 FROM sqlite_master WHERE name = 'research_criteria'")

    code, [answer] = research(lab, "path")

    assert (code, answer["ok"]) == (0, True), answer
    by_name = {item["strategy"]: item for item in answer["strategies"]}
    assert set(by_name) == {"dip", "e2e_dip"}
    found = by_name["e2e_dip"]
    assert (found["version"], found["state"], found["versions_tested"], found["releases"]) == (1, "draft", 0, [])
    assert [item["step"] for item in found["steps"]][:3] == ["build", "backtest", "search"]
    assert found["next"]["action"] in {"idea", "backtest"}
    assert answer["criteria"]["changes"] == []
    assert {"name", "text", "value"} == set(answer["criteria"]["today"][0])

    lab.backtest["least_unseen_trades"] = 7
    config = lab.settings().model_dump(mode="json", include={"storage"}) | {"backtest": lab.backtest}
    (lab.root / "config.yaml").write_text(yaml.safe_dump(config))
    code, events = research(lab, "step", "check", "e2e_dip", "--json")  # fails, and records all the same
    assert (code, events[-1]["kind"]) == (1, "failed")
    assert lab.rows("SELECT COUNT(*) FROM research_criteria") == [(2,)]

    code, [answer] = research(lab, "path", "e2e_dip", "--version", "1")
    assert (code, [item["strategy"] for item in answer["strategies"]]) == (0, ["e2e_dip"])
    [change] = answer["criteria"]["changes"]
    assert (change["name"], change["old"], change["new"]) == ("unseen_trades", "at least 30", "at least 7")
    assert set(change) == {"at", "name", "text", "old", "new"}


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        (("path", "nobody"), "there is no strategy nobody"),
        (("path", "dip", "--version", "9"), "there is no version 9 of dip"),
        (("path", "--version", "1"), "--version needs exactly one name"),
        (("path", "dip", "nobody", "--version", "1"), "--version needs exactly one name"),
    ],
)
def test_a_path_that_cannot_be_answered_says_why(lab: Lab, arguments: tuple[str, ...], text: str) -> None:
    code, [answer] = research(lab, *arguments)

    assert (code, answer) == (1, {"ok": False, "problems": [{"field": "", "text": text}]})


@pytest.mark.parametrize("command_name", ["sweep", "walk-forward"])
def test_the_older_engines_say_that_their_results_cannot_be_promoted(lab: Lab, command_name: str) -> None:
    arguments = [command_name, "--strategy", "nothing_here", "--symbols", "AAA"]
    if command_name == "walk-forward":
        arguments += ["--bar-size", "1 day"]

    done = subprocess.run(  # noqa: S603
        command(lab, *arguments), cwd=_ROOT, capture_output=True, text=True, timeout=120, check=False
    )

    log = "".join(path.read_text() for path in (lab.root / "logs").rglob("*") if path.is_file())
    assert log.count(f"'{command_name}' uses an older engine") == 1
    assert "older engine" not in done.stdout
