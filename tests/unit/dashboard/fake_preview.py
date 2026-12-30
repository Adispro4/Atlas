"""Stands in for ``research.py preview`` in the tests of the route. The name in the draft says what to do.

Every wait ends after a minute, so that no process stays behind if a test fails.
"""

import json
import sys
import time
from pathlib import Path

from src.core.file_lock import FileLock


def wait_for(path: str) -> None:
    deadline = time.monotonic() + 60
    while not Path(path).exists() and time.monotonic() < deadline:
        time.sleep(0.02)


def main() -> int:
    draft = json.loads(sys.stdin.read())
    mode = draft.get("mode", "")
    if mode == "crash":
        msg = "a secret detail of the crash"
        raise RuntimeError(msg)
    if mode == "text":
        print("this is not JSON")
        print('["nor", "an", "answer"]')
        return 0
    if mode == "sleep":
        time.sleep(60)
    if mode == "hold":
        # The lock shows from outside whether this process still runs.
        lock = FileLock(Path(draft["lock"]))
        lock.acquire()
        time.sleep(60)
    if mode == "wait":
        Path(draft["started"]).touch()
        wait_for(draft["go"])
    if mode == "refuse":
        print(json.dumps({"ok": False, "problems": [{"field": "symbol", "text": "No prices of KO."}]}))
        return 1
    print('{"timestamp": "2026-01-01", "level": "INFO", "message": "a log line"}')
    print(json.dumps({"ok": True, "arguments": sys.argv[1:], "draft": draft}))
    print("a line after the answer")
    return 0


if __name__ == "__main__":
    sys.exit(main())
