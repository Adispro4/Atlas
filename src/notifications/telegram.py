"""Sends alerts to Telegram without ever holding up trading (R44, R47).

``notify()`` only puts the message in a list. A thread of its own sends it, so a
slow network, a busy event loop or a failed start is in nobody's way. Without a
network the messages wait, and say later when they happened.

The token is part of the address of Telegram, so no address may reach a log.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx

from src.core.alerts import ALWAYS_SENT, TITLES, alert_of


if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from src.core.alerts import AlertEvent, Severity
    from src.core.config import NotificationsConfig


__all__: list[str] = ["AlertLogHandler", "TelegramNotifier", "create_notifier"]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

TELEGRAM_URL = "https://api.telegram.org"
CHAT_ID_ENV_VAR = "TELEGRAM_CHAT_ID"
_TIMEOUT_SECONDS = 10.0
_QUIET_SECONDS = 60.0
"""At most one message of the same event in this time. What comes in between is sent together after it."""
_LONGEST_WAIT_SECONDS = 60.0
_MAX_WAITING = 200
_MAX_AGE = timedelta(hours=12)
_LATE = timedelta(minutes=2)
_MAX_CHARS = 4000
"""Telegram takes 4096."""
_MAX_LINES = 20
_OK = 200
_TOO_MANY = 429
_SERVER_ERROR = 500


@dataclass(frozen=True)
class _Alert:
    event: AlertEvent
    text: str
    strategy: str | None
    at: datetime


@dataclass
class _Gathered:
    """Alerts of one event that wait until its next message may go out."""

    until: float
    alerts: list[_Alert] = field(default_factory=list)


class TelegramNotifier:
    """Implements ``NotifierProtocol``. Its thread starts with the first message."""

    def __init__(
        self,
        token: str,
        chat_id: str,
        *,
        label: str,
        muted: Collection[str] = (),
        url: str = TELEGRAM_URL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._address = f"{url}/bot{token}/sendMessage"
        self._chat_id = chat_id
        self._label = label
        self._muted = frozenset(muted) - ALWAYS_SENT
        self._clock = clock
        self._changed = threading.Condition()
        self._urgent: deque[list[_Alert]] = deque()
        self._waiting: deque[list[_Alert]] = deque()
        """Each entry becomes one message. The urgent ones go first."""
        self._gathered: dict[AlertEvent, _Gathered] = {}
        self._seen: set[str] = set()
        self._thread: threading.Thread | None = None
        self._closing = False
        self._failing = False
        # They log every address that is called, and this one has the token in it.
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)

    async def send_alert(
        self,
        severity: Severity,
        event_type: AlertEvent,
        message: str,
        strategy_name: str | None = None,
    ) -> None:
        """The same as ``notify()``, for code that awaits it. It does not wait either."""
        self.notify(severity, event_type, message, strategy_name)

    def notify(
        self,
        severity: Severity,  # noqa: ARG002 - part of the protocol, the event decides what is sent
        event_type: AlertEvent,
        message: str,
        strategy_name: str | None = None,
    ) -> None:
        """Have *message* sent. It never waits and never raises."""
        found = _Alert(event_type, message.strip(), strategy_name, datetime.now(UTC))
        with self._changed:
            self._seen.add(event_type)
            if event_type in self._muted or self._closing:
                return
            if event_type in ALWAYS_SENT:
                self._urgent.append([found])
            elif (gathered := self._gathered.get(event_type)) is not None and self._clock() < gathered.until:
                gathered.alerts.append(found)
            else:
                earlier = gathered.alerts if gathered is not None else []
                self._waiting.append([*earlier, found])
                self._gathered[event_type] = _Gathered(self._clock() + _QUIET_SECONDS)
            while len(self._waiting) > _MAX_WAITING:
                self._waiting.popleft()
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="telegram", daemon=True)
                self._thread.start()
            self._changed.notify_all()

    def was_told(self, *events: AlertEvent) -> bool:
        """Whether one of *events* was reported, so that its consequence needs no message of its own."""
        with self._changed:
            return not self._seen.isdisjoint(events)

    def close(self, seconds: float = _TIMEOUT_SECONDS) -> None:
        """Send what still waits, for up to *seconds*."""
        with self._changed:
            self._closing = True
            self._changed.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(seconds)

    # ── The thread ───────────────────────────────────────────────────────

    def _run(self) -> None:
        try:
            with httpx.Client(timeout=_TIMEOUT_SECONDS) as client:
                self._send_all(client)
        except Exception as exc:  # a fault here must not go unnoticed. Its text could contain the address
            logger.error("Telegram alerts have stopped: %s", type(exc).__name__, extra=_DOMAIN)

    def _send_all(self, client: httpx.Client) -> None:
        tries = 0
        while True:
            with self._changed:
                due = self._next_due()
                while not (self._urgent or self._waiting or self._closing):
                    self._changed.wait(None if due is None else max(due - self._clock(), 0.01))
                    due = self._next_due()
                if not (source := self._urgent or self._waiting):
                    return
                alerts = source.popleft()
            wait = self._send(client, alerts)
            if wait is None:
                tries = 0
                continue
            tries += 1
            with self._changed:
                if self._closing:
                    return
                if datetime.now(UTC) - alerts[-1].at < _MAX_AGE:
                    source.appendleft(alerts)
                else:
                    logger.warning("An alert was given up: %s", alerts[0].event, extra=_DOMAIN)
                # A new message ends the pause, because it may be the kill switch.
                self._changed.wait(max(wait, min(2.0 ** (tries - 1), _LONGEST_WAIT_SECONDS)))

    def _next_due(self) -> float | None:
        """Move what was gathered long enough to the messages, and return when the next is due."""
        now = self._clock()
        for event, gathered in list(self._gathered.items()):
            if not self._closing and now < gathered.until:
                continue
            if gathered.alerts:
                self._waiting.append(gathered.alerts)
                self._gathered[event] = _Gathered(now + _QUIET_SECONDS)
            else:
                del self._gathered[event]
        return min((gathered.until for gathered in self._gathered.values()), default=None)

    def _send(self, client: httpx.Client, alerts: list[_Alert]) -> float | None:
        """Send one message. Returns ``None`` if it is dealt with, else the seconds that Telegram asks to wait."""
        text = _text(self._label, alerts, datetime.now(UTC))
        try:
            answer = client.post(self._address, json={"chat_id": self._chat_id, "text": text})
        except httpx.HTTPError as exc:
            self._report_failure(type(exc).__name__)
            return 0.0
        if answer.status_code == _OK:
            if self._failing:
                self._failing = False
                logger.info("Telegram takes alerts again", extra=_DOMAIN)
            return None
        said = _answer_of(answer)
        reason = f"{answer.status_code} {said.get('description', '')}".strip()
        if answer.status_code == _TOO_MANY or answer.status_code >= _SERVER_ERROR:
            self._report_failure(reason)
            asked = said.get("parameters")
            seconds = asked.get("retry_after") if isinstance(asked, dict) else None
            return float(seconds) if isinstance(seconds, int | float) else 0.0
        logger.error("Telegram refused an alert (%s). Check the token and the chat ID", reason, extra=_DOMAIN)
        return None

    def _report_failure(self, reason: str) -> None:
        if not self._failing:
            self._failing = True
            logger.warning("Telegram alerts wait, because sending failed: %s", reason, extra=_DOMAIN)


class AlertLogHandler(logging.Handler):
    """Passes on the log lines that carry ``alert()``, and remembers the last grave ones."""

    def __init__(self, notifier: TelegramNotifier) -> None:
        super().__init__(logging.WARNING)
        self._notifier = notifier
        self._grave: deque[str] = deque(maxlen=3)

    @property
    def last_reasons(self) -> str:
        """The last lines of the level CRITICAL, for the message that trading ended."""
        return "\n".join(self._grave)

    def emit(self, record: logging.LogRecord) -> None:
        """Take one line of the log."""
        try:
            message = record.getMessage()
            if record.levelno >= logging.CRITICAL and message not in self._grave:
                self._grave.append(message)
            if (found := alert_of(record)) is not None:
                event, strategy, text = found
                severity: Severity = "CRITICAL" if record.levelno >= logging.CRITICAL else "HIGH"
                self._notifier.notify(severity, event, text or message, strategy)
        except Exception:
            self.handleError(record)


def create_notifier(config: NotificationsConfig, label: str) -> TelegramNotifier | None:
    """The notifier for the token and chat ID of ``.env``, or ``None`` if they are not set."""
    token = os.environ.get(config.telegram_bot_token_env_var, "").strip()
    chat_id = (config.telegram_chat_id or os.environ.get(CHAT_ID_ENV_VAR, "")).strip()
    if token and chat_id:
        return TelegramNotifier(token, chat_id, label=label, muted=config.muted_events)
    if token or chat_id:
        missing = CHAT_ID_ENV_VAR if token else config.telegram_bot_token_env_var
        logger.warning("Telegram alerts are off, because %s is not set in .env", missing, extra=_DOMAIN)
    else:
        logger.info("Telegram alerts are off: no bot is set in .env", extra=_DOMAIN)
    return None


def _text(label: str, alerts: list[_Alert], now: datetime) -> str:
    """One message, as plain text, because names of strategies contain signs that Markdown would swallow."""
    lines = [f"{label}: {TITLES[alerts[0].event]}"]
    said = dict.fromkeys(
        f"{alert.strategy}: {alert.text}" if alert.strategy and alert.strategy not in alert.text else alert.text
        for alert in alerts
    )
    lines += list(said)[:_MAX_LINES]
    if len(said) > _MAX_LINES:
        lines.append(f"and {len(said) - _MAX_LINES} more. The log has them all.")
    if now - alerts[0].at > _LATE:
        lines.append(f"This happened at {alerts[0].at:%H:%M} UTC on {alerts[0].at.day} {alerts[0].at:%b}.")
    text = "\n".join(lines)
    return text if len(text) <= _MAX_CHARS else f"{text[:_MAX_CHARS]}…"


def _answer_of(answer: httpx.Response) -> dict[str, Any]:
    try:
        said = answer.json()
    except ValueError:
        return {}
    return said if isinstance(said, dict) else {}
