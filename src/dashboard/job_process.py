"""One job: a research script in a process of its own, which goes on when the dashboard is closed (R2).

    python job_process.py <job folder> <script> -- <arguments of the script>

While it runs it holds the lock ``<job folder>/lock``, so a held lock means that the job runs.
A file ``<job folder>/stop`` interrupts the script as Ctrl+C does. How it ended is written to
``<job folder>/exit.json`` before the lock is given back. The starter sends the output to a file.
"""

from __future__ import annotations

import json
import os
import runpy
import signal
import sys
import threading
import traceback
from datetime import UTC, datetime
from pathlib import Path


# Run by path, so that the working directory stays that of the dashboard. Python put the folder of this
# file first on the path, where names such as "store" would hide others. The Atlas root takes its place.
sys.path[0] = str(Path(__file__).resolve().parents[2])

from src.core.file_lock import FileLock  # noqa: E402 - needs the path above


_STOP_CHECK_SECONDS = 0.5
_LOCK_WAIT_SECONDS = 10.0
"""The dashboard looks at the lock by taking it for an instant."""


def write_atomically(path: Path, text: str) -> None:
    """Write *text* so that a reader sees the whole of it or nothing."""
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _interrupt(main_thread: int) -> None:
    """Deliver SIGINT to the main thread, so that it also wakes from a sleep."""
    if sys.platform == "win32":
        signal.raise_signal(signal.SIGINT)
    else:
        signal.pthread_kill(main_thread, signal.SIGINT)


def _watch(stop: Path, done: threading.Event, main_thread: int) -> None:
    while not done.wait(_STOP_CHECK_SECONDS):
        if stop.exists():
            _interrupt(main_thread)
            return


def _run(script: Path, arguments: list[str]) -> int:
    """Run the script as ``python script arguments`` would, and return its exit code."""
    sys.argv = [str(script), *arguments]
    try:
        runpy.run_path(str(script), run_name="__main__")
    except SystemExit as exc:
        if exc.code is None or isinstance(exc.code, int):
            return exc.code or 0
        print(exc.code, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped before it had finished.", file=sys.stderr)
        return 130
    except BaseException:
        traceback.print_exc()
        return 1
    return 0


def main(argv: list[str]) -> int:
    """Hold the lock, run the script and write down how it ended."""
    folder, script, separator, *arguments = argv
    if separator != "--":
        print("usage: job_process.py <job folder> <script> -- <arguments>", file=sys.stderr)
        return 2
    job_folder = Path(folder)
    lock = FileLock(job_folder / "lock")
    if not lock.acquire(timeout=_LOCK_WAIT_SECONDS):
        print(f"Another process runs the job in {job_folder}", file=sys.stderr)
        return 1
    write_atomically(job_folder / "pid", str(os.getpid()))

    # A process that was started in the background can have SIGINT ignored.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    done = threading.Event()
    threading.Thread(target=_watch, args=(job_folder / "stop", done, threading.get_ident()), daemon=True).start()
    code = 1
    try:
        code = _run(Path(script), arguments)
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # the end is written down without interruption
        done.set()
        sys.stdout.flush()
        sys.stderr.flush()
        write_atomically(job_folder / "exit.json", json.dumps({"code": code, "at": datetime.now(UTC).isoformat()}))
        lock.release()
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
