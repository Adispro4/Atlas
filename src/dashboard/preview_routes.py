"""The preview of a strategy's rules in the builder (R58).

The dashboard calculates no signals itself (R9): ``research.py preview`` does, in a
short process of its own beside the queue of jobs. It only reads, so it is not an action.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess  # noqa: TID251 - starts research.py as a process of its own
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse


if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.dashboard.navigation import Page


__all__: list[str] = ["MAX_DRAFT_BYTES", "PAGES", "router", "short_research"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

PAGES: tuple[Page, ...] = ()

router = APIRouter()

MAX_DRAFT_BYTES = 256 * 1024
_TIMEOUT_SECONDS = 60.0
_LOG_CHARS = 4000
_SCRIPT = Path(__file__).resolve().parents[2] / "research.py"
_WRAPPER = Path(__file__).resolve().parent / "preview_process.py"

_running = threading.Lock()
"""One short calculation at a time: each one reads price files and takes a processor core."""
_current = "preview"
"""What holds the lock."""
_path_running = threading.Lock()
"""The overview of the strategies has a turn of its own, so that a preview need not wait for a page that loads."""


@router.post("/strategies/preview")
async def preview_strategy(request: Request) -> JSONResponse:
    """Where the rules of the draft in the body were true, as ``research.py preview`` answers it."""
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != "application/json":
        return _refused(415, "The strategy must be sent as JSON.")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_DRAFT_BYTES:
            return _refused(413, "The strategy is too large for a preview.")
    try:
        draft = json.loads(body)
        text = json.dumps(draft)
    except (ValueError, RecursionError):
        return _refused(400, "The strategy could not be read.")

    config: Path = request.app.state.dashboard.settings.research_config_path
    status_code, answer = await short_research(config, ["preview", "-"], "preview", text)
    return JSONResponse(answer, status_code=status_code)


async def short_research(
    config: Path,
    arguments: Sequence[str],
    what: str,
    given: str = "",
    *,
    own_turn: bool = False,
    every_line: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Run ``research.py`` with *arguments* in a process of its own, and pass on its answer.

    For calculations that only read and take seconds. Only one runs at a time, and
    it is ended after 60 seconds. *what* names it in the messages, such as
    "preview", and *given* is its standard input. With *own_turn* it waits only for
    others like it, not for a preview. Returns a status code and an
    answer with ``ok``, and with ``problems`` if it is not. With *every_line* the
    command is one that answers with a line for each release, such as ``retire``,
    and the answer has them all as ``lines``.
    """
    global _current  # noqa: PLW0603 - the name of what holds the lock
    turn = _path_running if own_turn else _running
    if not turn.acquire(blocking=False):
        return 429, _problem(f"Another {what if own_turn else _current} is being made. Try again in a moment.")
    if not own_turn:
        _current = what
    # The thread gives the lock back, so it is not freed while the process runs if the browser goes away.
    return await run_in_threadpool(_run_and_release, turn, config, arguments, what, given, every_line)


def _run_and_release(
    turn: threading.Lock, config: Path, arguments: Sequence[str], what: str, given: str, every_line: bool
) -> tuple[int, dict[str, Any]]:
    try:
        return _run(config, arguments, what, given, every_line)
    finally:
        turn.release()


def _run(config: Path, arguments: Sequence[str], what: str, given: str, every_line: bool) -> tuple[int, dict[str, Any]]:
    command = [sys.executable, str(_WRAPPER), str(os.getpid()), str(_SCRIPT), f"--config={config}", *arguments]
    environment = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    failed = f"The {what} did not work. The log of the dashboard has the details."
    try:
        done = subprocess.run(  # noqa: S603 - a list, and no shell
            command,
            input=given.encode("utf-8"),
            capture_output=True,
            env=environment,
            timeout=_TIMEOUT_SECONDS,
            check=False,
            **options,
        )
    except subprocess.TimeoutExpired as exc:
        logger.warning("The %s took too long and was ended: %s", what, _tail(exc.stderr), extra=_DOMAIN)
        return 504, _problem(f"The {what} took more than {_TIMEOUT_SECONDS:g} seconds and was stopped.")
    except OSError:
        logger.exception("The %s could not be started", what, extra=_DOMAIN)
        return 500, _problem(failed)

    answer = _lines(done.stdout, done.returncode) if every_line else _answer(done.stdout)
    if answer is None:
        logger.warning(
            "The %s ended with exit code %d without an answer. Output: %s Errors: %s",
            what,
            done.returncode,
            _tail(done.stdout),
            _tail(done.stderr),
            extra=_DOMAIN,
        )
        return 500, _problem(failed)
    return 200, answer


def _answer(output: bytes) -> dict[str, Any] | None:
    """The last line that is an answer of the command. Log lines may stand before and after it."""
    for line in reversed(output.decode("utf-8", errors="replace").splitlines()):
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict) and isinstance(value.get("ok"), bool):
            return value
    return None


def _lines(output: bytes, code: int) -> dict[str, Any] | None:
    """Every answer for a release. ``None`` if the command ended in an error without saying which."""
    found = []
    for line in output.decode("utf-8", errors="replace").splitlines():
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict) and all(isinstance(value.get(key), str) for key in ("status", "name", "text")):
            found.append(value)
    if code != 0 and not any(item["status"] == "failed" for item in found):
        return None
    return {"ok": True, "lines": found}


def _tail(output: bytes | None) -> str:
    return (output or b"").decode("utf-8", errors="replace")[-_LOG_CHARS:]


def _problem(text: str) -> dict[str, Any]:
    return {"ok": False, "problems": [{"field": "", "text": text}]}


def _refused(status_code: int, text: str) -> JSONResponse:
    return JSONResponse(_problem(text), status_code=status_code)
