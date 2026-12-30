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
    from src.dashboard.navigation import Page


__all__: list[str] = ["MAX_DRAFT_BYTES", "PAGES", "router"]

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
"""One preview at a time: each one reads price files and takes a processor core."""

_FAILED = "The preview did not work. The log of the dashboard has the details."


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

    if not _running.acquire(blocking=False):
        return _refused(429, "Another preview is being made. Try again in a moment.")
    config: Path = request.app.state.dashboard.settings.research_config_path
    # The thread gives the lock back, so it is not freed while the process runs if the browser goes away.
    return await run_in_threadpool(_run_and_release, config, text)


def _run_and_release(config: Path, draft: str) -> JSONResponse:
    try:
        return _run(config, draft)
    finally:
        _running.release()


def _run(config: Path, draft: str) -> JSONResponse:
    command = [sys.executable, str(_WRAPPER), str(os.getpid()), str(_SCRIPT), f"--config={config}", "preview", "-"]
    environment = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        done = subprocess.run(  # noqa: S603 - a list, and no shell
            command,
            input=draft.encode("utf-8"),
            capture_output=True,
            env=environment,
            timeout=_TIMEOUT_SECONDS,
            check=False,
            **options,
        )
    except subprocess.TimeoutExpired as exc:
        logger.warning("The preview took too long and was ended: %s", _tail(exc.stderr), extra=_DOMAIN)
        return _refused(504, f"The preview took more than {_TIMEOUT_SECONDS:g} seconds and was stopped.")
    except OSError:
        logger.exception("The preview could not be started", extra=_DOMAIN)
        return _refused(500, _FAILED)

    answer = _answer(done.stdout)
    if answer is None:
        logger.warning(
            "The preview ended with exit code %d without an answer. Output: %s Errors: %s",
            done.returncode,
            _tail(done.stdout),
            _tail(done.stderr),
            extra=_DOMAIN,
        )
        return _refused(500, _FAILED)
    return JSONResponse(answer)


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


def _tail(output: bytes | None) -> str:
    return (output or b"").decode("utf-8", errors="replace")[-_LOG_CHARS:]


def _refused(status_code: int, text: str) -> JSONResponse:
    return JSONResponse({"ok": False, "problems": [{"field": "", "text": text}]}, status_code=status_code)
