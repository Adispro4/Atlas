"""Keeps other websites and other computers out, and errors off the page (R39, R40, R42).

One ASGI middleware around the whole application: it checks each request before
anything else sees it, adds the headers to each answer, and turns an unexpected
error into a short reference.
"""

from __future__ import annotations

import hmac
import logging
import secrets
from typing import TYPE_CHECKING

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import HTMLResponse, PlainTextResponse


if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from src.dashboard.rendering import Dashboard


__all__: list[str] = ["TOKEN_HEADER", "SecurityMiddleware", "error_response"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

TOKEN_HEADER = "X-Atlas-Token"  # noqa: S105 - the name of the header, not a secret
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
)
_READING_METHODS = frozenset({"GET", "HEAD"})


def error_response(dashboard: Dashboard, headers: Headers, status_code: int, title: str, message: str) -> HTMLResponse:
    """A whole page, or for a request of HTMX a small piece that the page can show."""
    if headers.get("hx-request") == "true":
        return dashboard.render("parts/error.html", status_code, title=title, message=message)
    return dashboard.error_page(status_code, title, message)


class SecurityMiddleware:
    """Checks every request and dresses every answer."""

    def __init__(self, app: ASGIApp, dashboard: Dashboard) -> None:
        self.app = app
        self.dashboard = dashboard
        port = dashboard.settings.port
        self._hosts = frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})
        self._origins = frozenset(f"http://{host}" for host in self._hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            # There are no websockets. Closing before accepting refuses the connection.
            await send({"type": "websocket.close", "code": 1008})
            return

        headers = Headers(scope=scope)
        started = False

        async def send_with_headers(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                self._add_headers(scope, message)
            await send(message)

        refusal = self._refusal(scope["method"], headers)
        if refusal is not None:
            status_code, title, reason = refusal
            logger.warning("Refused %s %s: %s", scope["method"], scope["path"], reason, extra=_DOMAIN)
            response = error_response(self.dashboard, headers, status_code, title, reason)
            await response(scope, receive, send_with_headers)
            return

        try:
            await self.app(scope, receive, send_with_headers)
        except Exception:
            reference = secrets.token_hex(4)
            logger.exception(
                "Request failed (reference %s): %s %s", reference, scope["method"], scope["path"], extra=_DOMAIN
            )
            if started:
                raise
            await self._failure(headers, reference)(scope, receive, send_with_headers)

    def _failure(self, headers: Headers, reference: str) -> HTMLResponse | PlainTextResponse:
        title = "Something went wrong"
        message = f"The log has the details under reference {reference}."
        try:
            return error_response(self.dashboard, headers, 500, title, message)
        except Exception:
            logger.exception("The error page failed too (reference %s)", reference, extra=_DOMAIN)
            return PlainTextResponse(f"{title}. {message}", status_code=500)

    def _refusal(self, method: str, headers: Headers) -> tuple[int, str, str] | None:
        """Why the request is refused, or ``None``."""
        # A name that a stranger points at 127.0.0.1 arrives here as that name (DNS rebinding).
        hosts = headers.getlist("host")
        if len(hosts) != 1 or hosts[0].lower() not in self._hosts:
            return 400, "Wrong address", "Open the dashboard at 127.0.0.1 or localhost, with its port."

        foreign = (403, "Refused", "The request came from another website.")
        origin = headers.get("origin")
        if origin is not None and origin not in self._origins:
            return foreign
        site = headers.get("sec-fetch-site")
        if site is not None and site not in ("same-origin", "none"):
            # A link on another site may open a page. It cannot read it, and it changes nothing.
            navigation = (
                method == "GET"
                and headers.get("sec-fetch-mode") == "navigate"
                and headers.get("sec-fetch-dest", "document") == "document"
            )
            if not navigation:
                return foreign

        if method not in _READING_METHODS:
            given = headers.get(TOKEN_HEADER, "")
            if not hmac.compare_digest(given.encode(), self.dashboard.token.encode()):
                return 403, "Refused", "The page is out of date. Reload it and try again."
        return None

    def _add_headers(self, scope: Scope, message: Message) -> None:
        headers = MutableHeaders(scope=message)
        headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        headers["X-Content-Type-Options"] = "nosniff"
        headers["Referrer-Policy"] = "no-referrer"
        versioned = scope["path"].startswith("/static/") and scope["query_string"].startswith(b"v=")
        if versioned and message["status"] in (200, 206, 304):
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            headers["Cache-Control"] = "no-store"
