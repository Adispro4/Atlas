"""The dashboard application: its pages, its static files and its error pages."""

from __future__ import annotations

import mimetypes
import secrets
import shutil
import subprocess  # noqa: TID251 - asks git which version runs
from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse
from starlette.staticfiles import StaticFiles

from src.core.errors import ConfigurationError
from src.dashboard import (
    account_routes,
    backtest_form_routes,
    backtest_routes,
    compare_routes,
    data_routes,
    drift_routes,
    go_live_routes,
    incident_routes,
    money_routes,
    path_routes,
    preview_routes,
    promote_routes,
    research_routes,
    settings_routes,
    signal_routes,
    step_pages,
    step_routes,
    strategy_page_routes,
    strategy_routes,
    system_routes,
    trading_routes,
)
from src.dashboard.actions import ActionRunner
from src.dashboard.comparer import Comparer
from src.dashboard.drift_view import DriftCache
from src.dashboard.incidents import IncidentKeeper
from src.dashboard.jobs import JobQueue
from src.dashboard.navigation import Navigation
from src.dashboard.own_db import OwnDatabase
from src.dashboard.rendering import Dashboard
from src.dashboard.security import SecurityMiddleware, error_response
from src.dashboard.strategy_path import PathCache
from src.dashboard.watcher import Watcher
from src.notifications import create_notifier


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from starlette.requests import Request
    from starlette.responses import Response

    from src.dashboard.settings import Settings


__all__: list[str] = ["create_app"]

_PACKAGE = Path(__file__).resolve().parent
_ROOT = _PACKAGE.parent.parent

_ERRORS: dict[int, tuple[str, str]] = {
    400: ("Invalid request", "The dashboard did not understand the request."),
    404: ("Page not found", "There is no page at this address."),
    405: ("Not possible", "This address cannot be used in that way."),
}


def create_app(settings: Settings) -> FastAPI:
    """Build the application for *settings*. Its database is created if it is not there."""
    # Windows takes these from the registry, where .js can be plain text, which nosniff would block.
    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("text/css", ".css")

    database = OwnDatabase(settings.own_database)
    dashboard = Dashboard(
        settings=settings,
        database=database,
        actions=ActionRunner(database),
        navigation=Navigation(),
        token=secrets.token_urlsafe(32),
        instance=secrets.token_hex(8),
        version=_git_version(),
    )

    jobs = JobQueue(database, limit=settings.research_jobs)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        jobs.start()
        comparer.start()
        # Without a bot nobody could be told, so nothing is watched.
        notifier = create_notifier(settings.research.notifications, "DASHBOARD")
        keeper.start(notifier)
        watcher = None
        if notifier is not None:
            watcher = Watcher(dashboard.trading, notifier, database, time_zone=settings.time_zone)
            watcher.start()
        try:
            yield
        finally:
            comparer.close()
            keeper.close()
            if watcher is not None:
                watcher.close()
            if notifier is not None:
                notifier.close()
            jobs.close()

    comparer = Comparer(dashboard.trading, jobs, database)
    keeper = IncidentKeeper(dashboard.trading, database, time_zone=settings.time_zone)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.dashboard = dashboard
    app.state.jobs = jobs
    app.state.comparer = comparer
    app.state.incidents = keeper
    app.state.path_cache = PathCache()
    app.state.drift_cache = DriftCache()
    app.state.data_pages = data_routes.DataPages(dashboard)
    # The preview comes first: its address must not be taken for the name of a strategy.
    # Likewise the form of a backtest, the comparison and the reference runs, before the result of one.
    for module in (
        preview_routes,
        strategy_routes,
        path_routes,
        step_routes,
        step_pages,
        backtest_form_routes,
        compare_routes,
        backtest_routes,
        promote_routes,
        go_live_routes,
        research_routes,
        data_routes,
        trading_routes,
        signal_routes,
        account_routes,
        settings_routes,
        strategy_page_routes,
        money_routes,
        drift_routes,
        incident_routes,
        system_routes,
    ):
        app.include_router(module.router)
        dashboard.navigation.add(*module.PAGES)

    plotly_script = _plotly_script()

    def plotly() -> FileResponse:
        return FileResponse(plotly_script, media_type="text/javascript")

    # Before the static folder, which would otherwise answer for this address.
    app.add_api_route("/static/vendor/plotly.min.js", plotly, methods=["GET"])
    app.mount("/static", StaticFiles(directory=_PACKAGE / "static"), name="static")

    def http_error(request: Request, exc: Exception) -> Response:
        status_code = exc.status_code if isinstance(exc, HTTPException) else 400
        title, message = _ERRORS.get(status_code, _ERRORS[400])
        return error_response(dashboard, request.headers, status_code, title, message)

    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(RequestValidationError, http_error)
    app.add_middleware(SecurityMiddleware, dashboard=dashboard)
    return app


def _plotly_script() -> Path:
    """The script that comes with the installed ``plotly`` package, found without importing it."""
    spec = find_spec("plotly")
    if spec is None or spec.origin is None:
        msg = "The plotly package is not installed. Run: uv sync --extra dev --extra research"
        raise ConfigurationError(msg)
    script = Path(spec.origin).parent / "package_data" / "plotly.min.js"
    if not script.is_file():
        msg = f"The plotly package has no script at {script}"
        raise ConfigurationError(msg)
    return script


def _git_version() -> str | None:
    """The short git commit of Atlas, or ``None`` without git or outside a repository."""
    git = shutil.which("git")
    if git is None or not (_ROOT / ".git").exists():
        return None
    try:
        done = subprocess.run(  # noqa: S603
            [git, "rev-parse", "--short", "HEAD"], cwd=_ROOT, capture_output=True, text=True, check=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None
