"""The Atlas dashboard: a web application on 127.0.0.1, apart from trading and research.

It needs no connection to IBKR, only reads the trading databases, and can be
closed at any time.

    python dashboard.py [--config config/dashboard.yaml] [--open]
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import socket  # noqa: TID251 - takes the port on 127.0.0.1 before anything else starts
import sys
import webbrowser  # noqa: TID251 - opens the operator's browser on the dashboard when asked to
from pathlib import Path

import uvicorn

from src.core.errors import ConfigurationError
from src.core.logging import configure_logging
from src.dashboard.app import create_app
from src.dashboard.settings import Settings, load_settings


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_HOST = "127.0.0.1"
"""Never another address, and there is no option for one (R39)."""


class _Server(uvicorn.Server):
    """Opens the browser once the dashboard listens."""

    def __init__(self, config: uvicorn.Config, *, url: str, open_browser: bool) -> None:
        super().__init__(config)
        self._url = url
        self._open_browser = open_browser

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if not self.started:
            return
        print(f"Atlas dashboard: {self._url}", flush=True)
        logger.info("Dashboard listens on %s", self._url, extra=_DOMAIN)
        if self._open_browser and not webbrowser.open(self._url):
            logger.warning("No browser could be opened", extra=_DOMAIN)


def _take_port(port: int) -> socket.socket:
    """A socket bound to the port on this computer. Raises ``OSError`` if it is in use."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform != "win32":
        # So that a restart is not refused for a connection that just closed. On Windows the
        # same option would let two programs take one port.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((_HOST, port))
    except OSError:
        listener.close()
        raise
    return listener


def _configure_logging(settings: Settings) -> None:
    research = settings.research
    configure_logging(
        log_dir=Path(research.storage.log_dir).resolve(),
        level=research.logging.level,
        max_mb=research.logging.rotate_max_mb,
        retention_days=research.logging.retention_days,
        name="dashboard",
    )


def main(argv: list[str] | None = None) -> int:
    """Start the dashboard and serve until it is stopped. Returns the exit code."""
    parser = argparse.ArgumentParser(prog="dashboard.py", description="The Atlas dashboard, on this computer only.")
    parser.add_argument("--config", default="config/dashboard.yaml", help="settings of the dashboard")
    parser.add_argument("--open", action="store_true", help="open it in the browser")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(Path(args.config))
    except ConfigurationError as exc:
        print(f"The dashboard did not start: {exc}", file=sys.stderr)
        return 1

    # The port first: a second dashboard must not touch the log or the database of the first.
    try:
        listener = _take_port(settings.port)
    except OSError:
        print(
            f"Port {settings.port} is in use. The dashboard probably already runs at {settings.url}",
            file=sys.stderr,
        )
        return 1

    with listener:
        try:
            _configure_logging(settings)
            app = create_app(settings)
        except ConfigurationError as exc:
            print(f"The dashboard did not start: {exc} Its address is {settings.url}", file=sys.stderr)
            return 1
        # uvicorn logs through the root logger. Without an access log, the refresh every few seconds stays quiet.
        config = uvicorn.Config(app, host=_HOST, port=settings.port, log_config=None, access_log=False)
        # Ctrl+C: uvicorn shuts down and then raises the signal again, which is not a failure.
        with contextlib.suppress(KeyboardInterrupt):
            _Server(config, url=settings.url, open_browser=args.open).run(sockets=[listener])
    logger.info("Dashboard stopped", extra=_DOMAIN)
    return 0


if __name__ == "__main__":
    sys.exit(main())
