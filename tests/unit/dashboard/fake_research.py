"""Stands in for ``research.py`` in the tests of the jobs. The first argument says what to do.

Every wait ends after a minute, so that no process stays behind if a test fails.
"""

import json
import signal
import sys
import time
from pathlib import Path


def say(**values: object) -> None:
    print(json.dumps(values), flush=True)


def wait_for(path: str) -> None:
    deadline = time.monotonic() + 60
    while not Path(path).exists() and time.monotonic() < deadline:
        time.sleep(0.02)


def main(arguments: list[str]) -> int:  # noqa: PLR0912 - one branch for each behaviour
    mode = arguments[0] if arguments else ""
    if mode == "wait":
        print("waiting", flush=True)
        wait_for(arguments[1])
    elif mode == "events":
        say(kind="started", run_id="abc123", text="run abc123 started")
        say(kind="notice", run_id="abc123", text="a notice")
        say(kind="progress", run_id="abc123", text="2026-02-02: 50%", share=0.5)
        wait_for(arguments[1])
        say(kind="finished", run_id="abc123", text="run abc123 finished")
    elif mode == "failed-event":
        say(kind="failed", run_id="", text="--start is required")
        return 1
    elif mode == "result":
        say(rows=10, file={"name": "a.csv"}, problems=[])
    elif mode == "half":
        sys.stdout.write('{"kind": "progress", "run_id": "half1", "te')
        sys.stdout.flush()
        wait_for(arguments[1])
        sys.stdout.write('xt": "whole", "share": 0.25}\n{"last": "no newline"}')
    elif mode == "log":
        say(timestamp="2026-01-01T12:00:00+00:00", level="INFO", domain="[X]", message="update: complete")
    elif mode == "lines":  # an exit code and then the lines to write, as the commands of releases do
        for line in arguments[2:]:
            print(line, flush=True)
        return int(arguments[1])
    elif mode == "exit":
        print("something went wrong", flush=True)
        return int(arguments[1])
    elif mode == "raise":
        msg = "boom"
        raise RuntimeError(msg)
    elif mode == "cooperate":
        asked: list[int] = []
        signal.signal(signal.SIGINT, lambda number, _frame: asked.append(number))
        say(kind="started", run_id="coop", text="started")
        deadline = time.monotonic() + 60
        while not asked and time.monotonic() < deadline:
            time.sleep(0.02)
        say(kind="stopped", run_id="coop", text="run coop stopped")
        return 3
    elif mode == "sleep":
        print("sleeping", flush=True)
        time.sleep(60)
    elif mode == "ignore":
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        print("ignoring", flush=True)
        time.sleep(60)
    elif mode == "text":
        print(arguments[1], flush=True)
    elif mode == "cat":
        print(Path(arguments[1]).read_text(encoding="utf-8"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
