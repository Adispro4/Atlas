"""The Runs page: research work that runs, waits and has ended (R6, R7, R8).

Every change goes through the ``ActionRunner``. The queue itself is in ``jobs.py``.
"""

from __future__ import annotations

import json
import logging
import math
import shlex
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request
from starlette.exceptions import HTTPException
from starlette.responses import Response, StreamingResponse

from src.core.const import NAME_PATTERN, SYMBOL_PATTERN
from src.core.errors import ConfigurationError
from src.dashboard.actions import ActionRefused, request_info
from src.dashboard.jobs import (
    ENDED,
    REFERENCE_CHECK,
    RELEASE_GO_LIVE,
    RELEASE_PROMOTE,
    RELEASE_RECHECK,
    RESEARCH_CYCLE,
    RESEARCH_STEP,
    STRATEGY_BACKTEST,
    UPDATE_PRICES,
    Job,
    JobStatus,
    command_of,
    readable_line,
)
from src.dashboard.navigation import Page, Section
from src.dashboard.promote_routes import accounts_listing
from src.dashboard.security import error_response


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from starlette.responses import HTMLResponse

    from src.core.releases import Level
    from src.dashboard.jobs import JobQueue
    from src.dashboard.rendering import Dashboard


__all__: list[str] = ["PAGES", "router"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

PAGES: tuple[Page, ...] = (Page("Runs", "/runs", Section.RESEARCH),)

router = APIRouter()

_PER_PAGE = 25
_TAIL_LINES = 300
_MAX_SYMBOLS = 100
_FAST_SECONDS = 2
_SLOW_SECONDS = 5
_SCOPES = ("all", "universe", "symbols")


@dataclass(frozen=True)
class _Row:
    """A job as the lists show it."""

    job: Job
    text: str
    percent: int | None
    duration: str
    can_kill: bool


def _duration(job: Job) -> str:
    if job.started_at is None or job.finished_at is None:
        return "\u2013"
    seconds = int((datetime.fromisoformat(job.finished_at) - datetime.fromisoformat(job.started_at)).total_seconds())
    hours, rest = divmod(max(seconds, 0), 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def _row(queue: JobQueue, job: Job) -> _Row:
    text = job.progress_text
    if text is None and job.status in (JobStatus.RUNNING, JobStatus.STOPPING):
        last = [line for line in queue.tail(job.id, 5) if line.strip()]
        text = readable_line(last[-1]) if last else None
    percent = None if job.share is None else math.floor(job.share * 100)
    return _Row(job, text or "", percent, _duration(job), queue.can_kill(job))


def _services(request: Request) -> tuple[Dashboard, JobQueue]:
    return request.app.state.dashboard, request.app.state.jobs


def _page_number(text: str) -> int:
    return int(text) if text.isascii() and text.isdigit() and 0 < int(text) < 10**6 else 1


def _ended_context(queue: JobQueue, status: str, kind: str, page: str) -> dict[str, object]:
    status = status if status in ENDED else ""
    kind = kind if kind in queue.kinds else ""
    number = _page_number(page)
    jobs, total = queue.ended(status=status or None, kind=kind or None, page=number, per_page=_PER_PAGE)
    pages = max(math.ceil(total / _PER_PAGE), 1)
    query = {name: value for name, value in (("status", status), ("kind", kind)) if value}

    def link(target: int) -> str:
        return "/runs?" + urlencode({**query, "page": target})

    return {
        "rows": [_row(queue, job) for job in jobs],
        "total": total,
        "number": number,
        "pages": pages,
        "previous": link(min(number - 1, pages)) if number > 1 else None,
        "next": link(number + 1) if number < pages else None,
        "filtered": bool(query),
        "status": status,
        "kind": kind,
        "query": urlencode({**query, "page": number}),
    }


def _active_context(queue: JobQueue) -> dict[str, object]:
    active = queue.active()
    queued = queue.queued()
    return {
        "running": [_row(queue, job) for job in active],
        "waiting": queued,
        "interval": _FAST_SECONDS if active or queued else _SLOW_SECONDS,
    }


@router.get("/runs")
def runs(request: Request, status: str = "", kind: str = "", page: str = "1") -> HTMLResponse:
    """What runs, what waits, and what has ended."""
    dashboard, queue = _services(request)
    return dashboard.page(
        "runs.html",
        "/runs",
        200,
        **_active_context(queue),
        ended=_ended_context(queue, status, kind, page),
        kinds=queue.kinds.values(),
        statuses_ended=[value.value for value in ENDED],
    )


@router.get("/parts/runs/active")
def active_part(request: Request) -> HTMLResponse:
    """The running and waiting jobs, for the refresh."""
    dashboard, queue = _services(request)
    return dashboard.render("parts/runs_active.html", 200, **_active_context(queue))


@router.get("/parts/runs/ended")
def ended_part(request: Request, status: str = "", kind: str = "", page: str = "1") -> HTMLResponse:
    """The table of ended jobs, for the refresh."""
    dashboard, queue = _services(request)
    active = _active_context(queue)
    return dashboard.render(
        "parts/runs_ended.html",
        ended=_ended_context(queue, status, kind, page),
        interval=active["interval"],
    )


# ── One run ──────────────────────────────────────────────────────────────


def _known(queue: JobQueue, job_id: int) -> Job:
    job = queue.get(job_id)
    if job is None:
        raise HTTPException(status_code=404)
    return job


def _flat(value: object, name: str = "") -> Iterator[tuple[str, str]]:
    """The values of a JSON object, one row for each, with nested names joined by dots."""
    if isinstance(value, dict) and value:
        for key, inner in value.items():
            yield from _flat(inner, f"{name}.{key}" if name else str(key))
    else:
        yield name, value if isinstance(value, str) else json.dumps(value)


def _next_page(dashboard: Dashboard, job: Job) -> tuple[str, str] | None:
    """Where the page of a job leads: its address and the words of the button."""
    if job.kind == STRATEGY_BACKTEST.name and job.run_id:
        return f"/backtests/{job.run_id}", "Open the result"
    if job.kind == RESEARCH_STEP.name and job.run_id:
        return f"/steps/{job.run_id}", "Open the step"
    if job.kind == RESEARCH_CYCLE.name:
        name = command_of(job.arguments)[1:2]
        if name and NAME_PATTERN.fullmatch(name[0]):
            return f"/strategies/{name[0]}/steps", "Open the steps"
    if job.kind == REFERENCE_CHECK.name:
        return "/backtests/references", "Reference runs"
    return _release_page(dashboard, job)


def _release_page(dashboard: Dashboard, job: Job) -> tuple[str, str] | None:
    if job.kind == RELEASE_PROMOTE.name and job.status is JobStatus.FINISHED:
        name = next((a.removeprefix("--as=") for a in job.arguments if a.startswith("--as=")), "")
        return "/trading/paper", _portfolio_words(dashboard, name, "paper")
    if job.kind == RELEASE_GO_LIVE.name and job.status is JobStatus.FINISHED:
        name = next(iter(command_of(job.arguments)[1:2]), "")
        return "/trading/live", _portfolio_words(dashboard, name, "live")
    if job.kind == RELEASE_RECHECK.name and job.status not in (JobStatus.QUEUED, JobStatus.RUNNING):
        return "/strategies", "Releases"
    return None


def _portfolio_words(dashboard: Dashboard, name: str, level: Level) -> str:
    """A release that replaced one in the portfolio needs only the restart."""
    try:
        listed = level in accounts_listing(dashboard, name, level)
    except ConfigurationError as exc:
        logger.warning("The portfolio cannot be read: %s", exc, extra=_DOMAIN)
        return f"Open {level} trading"
    return "Restart trading so that it counts" if listed else f"Add it to {level} trading"


def _detail_context(dashboard: Dashboard, queue: JobQueue, job: Job) -> dict[str, object]:
    kind = queue.kinds.get(job.kind)
    active = job.status in (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.STOPPING)
    lines = [readable_line(line) for line in queue.tail(job.id, _TAIL_LINES)]
    return {
        "row": _row(queue, job),
        "next_page": _next_page(dashboard, job),
        "asked": kind.describe(job.arguments) if kind else "A kind of work that this version does not know.",
        "command": shlex.join(["research.py", *job.arguments]),
        "result": None if job.result is None else list(_flat(json.loads(job.result))),
        "output": "\n".join(lines),
        "has_output": queue.output_file(job.id).is_file(),
        "interval": _FAST_SECONDS if active else None,
        "zone": dashboard.settings.time_zone.key,
    }


@router.get("/runs/{job_id}")
def run(request: Request, job_id: int) -> HTMLResponse:
    """What was asked, how it went, and its output."""
    dashboard, queue = _services(request)
    job = _known(queue, job_id)
    return dashboard.page("run.html", "/runs", 200, **_detail_context(dashboard, queue, job))


@router.get("/parts/runs/{job_id}")
def run_part(request: Request, job_id: int) -> HTMLResponse:
    """The same, without the layout, for the refresh."""
    dashboard, queue = _services(request)
    job = _known(queue, job_id)
    return dashboard.render("parts/run.html", 200, **_detail_context(dashboard, queue, job))


def _read_up_to(path: Path, size: int) -> Iterator[bytes]:
    """The first *size* bytes. A running job makes its output longer while it is sent."""
    with path.open("rb") as stream:
        while size > 0 and (chunk := stream.read(min(size, 1 << 16))):
            size -= len(chunk)
            yield chunk


@router.get("/runs/{job_id}/output")
def output(request: Request, job_id: int) -> Response:
    """The whole output as plain text."""
    _, queue = _services(request)
    _known(queue, job_id)
    path = queue.output_file(job_id)
    if not path.is_file():
        raise HTTPException(status_code=404)
    return StreamingResponse(_read_up_to(path, path.stat().st_size), media_type="text/plain; charset=utf-8")


# ── Changes ──────────────────────────────────────────────────────────────


def _update_arguments(scope: str, symbols: str) -> list[str]:
    """The arguments after ``update``. Raises ``ActionRefused`` for what the form must not send."""
    if scope not in _SCOPES:
        msg = "Choose which symbols to update."
        raise ActionRefused(msg)
    if scope == "all":
        return []
    if scope == "universe":
        return ["--universe=all"]
    wanted = list(dict.fromkeys(name for name in symbols.upper().replace(",", " ").split()))
    if not wanted:
        msg = "Name at least one symbol."
        raise ActionRefused(msg)
    if len(wanted) > _MAX_SYMBOLS or not all(SYMBOL_PATTERN.fullmatch(name) for name in wanted):
        msg = "Symbols are names such as KO, separated by commas."
        raise ActionRefused(msg)
    return [f"--symbols={','.join(wanted)}"]


def _refuse(dashboard: Dashboard, request: Request, message: str, status_code: int = 400) -> Response:
    return error_response(dashboard, request.headers, status_code, "Not done", message)


def _act(
    request: Request,
    name: str,
    target: str,
    details: dict[str, object],
    function: Callable[[int], str],
    *,
    confirmed: bool = False,
) -> Response:
    dashboard, _ = _services(request)
    outcome = dashboard.actions.run_numbered(
        request_info(request), name, target, details, function, confirmed=confirmed
    )
    if outcome.status == "done":
        return Response(status_code=204, headers={"HX-Trigger": "runs-changed"})
    return _refuse(dashboard, request, outcome.result, 400 if outcome.status == "refused" else 500)


@router.get("/runs/confirm/update-prices")
def confirm_update(request: Request, scope: str = "all", symbols: str = "") -> Response:
    """The sentence to agree to before an update is queued."""
    dashboard, _ = _services(request)
    try:
        arguments = _update_arguments(scope, symbols)
    except ActionRefused as exc:
        return _refuse(dashboard, request, str(exc))
    return dashboard.render(
        "parts/confirm.html",
        title=UPDATE_PRICES.title,
        sentence=(
            f"{UPDATE_PRICES.describe(arguments)} This needs TWS or IB Gateway to be running. "
            "Around a scheduled trading run it waits until that run is over."
        ),
        url="/runs/update-prices",
        values={"scope": scope, "symbols": symbols},
        button="Queue the update",
    )


@router.post("/runs/update-prices")
def update_prices(
    request: Request,
    scope: Annotated[str, Form()],
    symbols: Annotated[str, Form()] = "",
    confirmed: Annotated[str, Form()] = "",
) -> Response:
    """Queue ``research.py update``."""
    dashboard, queue = _services(request)

    def add(action_id: int) -> str:
        if confirmed != "yes":
            msg = "This action needs to be confirmed."
            raise ActionRefused(msg)
        arguments = [
            f"--config={dashboard.settings.research_config_path}",
            "update",
            *_update_arguments(scope, symbols),
        ]
        number = queue.add(UPDATE_PRICES.name, UPDATE_PRICES.title, arguments, action_id)
        return f"Queued as run {number}."

    return _act(request, "jobs.start", UPDATE_PRICES.name, {"scope": scope, "symbols": symbols}, add)


@router.post("/runs/{job_id}/stop")
def stop(request: Request, job_id: int) -> Response:
    """Stop a running job, or take a waiting one out."""
    _, queue = _services(request)
    return _act(request, "jobs.stop", f"run {job_id}", {}, lambda _: queue.stop(job_id))


@router.post("/runs/{job_id}/front")
def front(request: Request, job_id: int) -> Response:
    """Make a waiting job the next one."""
    _, queue = _services(request)
    return _act(request, "jobs.front", f"run {job_id}", {}, lambda _: queue.to_front(job_id))


@router.get("/runs/{job_id}/confirm-end")
def confirm_end(request: Request, job_id: int) -> Response:
    """The sentence to agree to before a process is ended by force."""
    dashboard, queue = _services(request)
    job = _known(queue, job_id)
    return dashboard.render(
        "parts/confirm.html",
        title="End it now",
        sentence=(
            f"\u201c{job.title}\u201d (run {job.id}) did not stop when asked. Ending it now cuts it off: "
            "it cannot save what it was doing."
        ),
        url=f"/runs/{job.id}/end",
        values={},
        button="End it now",
    )


@router.post("/runs/{job_id}/end")
def end(request: Request, job_id: int, confirmed: Annotated[str, Form()] = "") -> Response:
    """End a job that did not stop."""
    _, queue = _services(request)
    return _act(request, "jobs.kill", f"run {job_id}", {}, lambda _: queue.kill(job_id), confirmed=confirmed == "yes")
