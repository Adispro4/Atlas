"""Sending alerts to Telegram, against a server that stands in for it."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
import time_machine

from src.core.alerts import alert
from src.core.config import NotificationsConfig
from src.notifications import telegram
from src.notifications.telegram import AlertLogHandler, TelegramNotifier, create_notifier
from tests.fake_telegram import FakeTelegram


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


_TOKEN = "123456:SECRET-token"  # noqa: S105
_CHAT = "42"


@pytest.fixture
def server() -> Iterator[FakeTelegram]:
    fake = FakeTelegram()
    yield fake
    fake.close()


@pytest.fixture
def make(server: FakeTelegram) -> Iterator[Callable[..., TelegramNotifier]]:
    made: list[TelegramNotifier] = []

    def build(**values: Any) -> TelegramNotifier:
        notifier = TelegramNotifier(_TOKEN, _CHAT, label="PAPER", **({"url": server.url} | values))
        made.append(notifier)
        return notifier

    yield build
    server.open.set()
    for notifier in made:
        notifier.close(2)


def _until(condition: Callable[[], object], seconds: float = 10.0) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.01)


def _free_port() -> int:
    with socket.socket() as found:
        found.bind(("127.0.0.1", 0))
        return int(found.getsockname()[1])


class TestSending:
    def test_a_message_arrives_with_the_chat_and_plain_text(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier]
    ) -> None:
        make().notify("CRITICAL", "position_without_stop", "  AAPL has no stop  ", "trend_ko")

        server.wait_for(1)
        [(path, body)] = server.calls
        assert path == f"/bot{_TOKEN}/sendMessage"
        assert body == {"chat_id": _CHAT, "text": "PAPER: Position without a stop\ntrend_ko: AAPL has no stop"}

    def test_the_strategy_is_not_named_twice(self, server: FakeTelegram, make: Callable[..., TelegramNotifier]) -> None:
        make().notify("HIGH", "drift", "'trend' differs", "trend")

        assert server.wait_for(1) == ["PAPER: Strategy differs from its backtest\n'trend' differs"]

    def test_send_alert_sends_the_same(self, server: FakeTelegram, make: Callable[..., TelegramNotifier]) -> None:
        asyncio.run(make().send_alert("INFO", "shutdown", "Stops."))

        assert server.wait_for(1) == ["PAPER: Trading stops\nStops."]

    def test_notify_never_waits_for_a_server_that_hangs(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier]
    ) -> None:
        server.open.clear()
        notifier = make()

        start = time.monotonic()
        for number in range(50):
            notifier.notify("CRITICAL", "kill_switch", f"message {number}")
        assert time.monotonic() - start < 0.5


class TestNotTooMany:
    def test_the_first_goes_at_once_and_later_ones_together(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(telegram, "_QUIET_SECONDS", 0.6)
        notifier = make()

        start = time.monotonic()
        notifier.notify("HIGH", "order_refused", "one")
        server.wait_for(1)
        assert time.monotonic() - start < 0.5
        for text in ("two", "three", "two"):
            notifier.notify("HIGH", "order_refused", text)

        texts = server.wait_for(2)
        assert time.monotonic() - start >= 0.5
        assert texts == ["PAPER: IBKR refused an order\none", "PAPER: IBKR refused an order\ntwo\nthree"]

    def test_after_the_quiet_time_a_message_goes_at_once_again(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        notifier = make(clock=lambda: now[0])
        notifier.notify("HIGH", "order_refused", "one")
        server.wait_for(1)
        now[0] += telegram._QUIET_SECONDS + 1

        notifier.notify("HIGH", "order_refused", "two")

        assert server.wait_for(2)[1].endswith("\ntwo")

    def test_other_events_are_not_held_back(self, server: FakeTelegram, make: Callable[..., TelegramNotifier]) -> None:
        notifier = make()
        notifier.notify("HIGH", "order_refused", "one")
        notifier.notify("HIGH", "exit_failed", "two")

        assert len(server.wait_for(2, seconds=3)) == 2

    def test_the_kill_switch_overtakes_what_waits(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier]
    ) -> None:
        server.open.clear()
        notifier = make()
        notifier.notify("HIGH", "order_refused", "in flight")
        server.wait_for(1)
        notifier.notify("HIGH", "exit_failed", "waits")
        notifier.notify("HIGH", "records_failed", "waits too")
        notifier.notify("CRITICAL", "kill_switch", "now")

        server.open.set()

        titles = [text.splitlines()[1] for text in server.wait_for(4)]
        assert titles == ["in flight", "now", "waits", "waits too"]

    @pytest.mark.parametrize("event", ["kill_switch", "start_failed", "trading_ended", "shutdown"])
    def test_grave_events_are_never_held_back_or_muted(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier], event: Any
    ) -> None:
        notifier = make(muted=[event])
        notifier.notify("CRITICAL", event, "one")
        notifier.notify("CRITICAL", event, "two")

        texts = server.wait_for(2, seconds=3)
        assert [text.splitlines()[1] for text in texts] == ["one", "two"]

    def test_muted_events_are_not_sent_but_known(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier]
    ) -> None:
        notifier = make(muted=["connection_back"])
        assert not notifier.was_told("connection_back")

        notifier.notify("INFO", "connection_back", "muted")
        notifier.notify("HIGH", "exit_failed", "sent")

        assert server.wait_for(1) == ["PAPER: A position was not closed as planned\nsent"]
        assert notifier.was_told("connection_back")
        assert notifier.was_told("kill_switch", "exit_failed")
        assert not notifier.was_told("kill_switch")

    def test_more_than_twenty_lines_are_summed_up(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(telegram, "_QUIET_SECONDS", 0.5)
        notifier = make()
        notifier.notify("HIGH", "order_refused", "first")
        server.wait_for(1)
        for number in range(25):
            notifier.notify("HIGH", "order_refused", f"line {number}")

        lines = server.wait_for(2)[1].splitlines()
        assert len(lines) == 22
        assert lines[1] == "line 0"
        assert lines[20] == "line 19"
        assert lines[21] == "and 5 more. The log has them all."

    def test_a_text_that_is_too_long_is_cut(self, server: FakeTelegram, make: Callable[..., TelegramNotifier]) -> None:
        make().notify("HIGH", "order_refused", "x" * 5000)

        [text] = server.wait_for(1)
        assert len(text) == 4001
        assert text.endswith("x…")

    def test_only_the_newest_messages_wait(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(telegram, "_MAX_WAITING", 2)
        server.open.clear()
        notifier = make()
        notifier.notify("HIGH", "order_refused", "in flight")
        server.wait_for(1)
        for event, text in (("exit_failed", "a"), ("records_failed", "b"), ("drawdown", "c")):
            notifier.notify("HIGH", event, text)  # type: ignore[arg-type]

        server.open.set()

        server.wait_for(3)
        notifier.close()
        assert [text.splitlines()[1] for text in server.texts] == ["in flight", "b", "c"]


class TestFailures:
    @pytest.mark.parametrize(
        ("status", "said", "seconds"),
        [
            (500, {}, 0.9),
            (502, {"description": "Bad Gateway"}, 0.9),
            (429, {"parameters": {"retry_after": 2}}, 1.9),
        ],
    )
    def test_it_tries_again(
        self,
        server: FakeTelegram,
        make: Callable[..., TelegramNotifier],
        caplog: pytest.LogCaptureFixture,
        status: int,
        said: dict[str, Any],
        seconds: float,
    ) -> None:
        caplog.set_level(logging.INFO)
        server.answer(status, **said)

        start = time.monotonic()
        make().notify("HIGH", "exit_failed", "again")

        texts = server.wait_for(2)
        assert time.monotonic() - start >= seconds
        assert texts[0] == texts[1]
        _until(lambda: "Telegram takes alerts again" in caplog.text)
        assert caplog.text.count("Telegram alerts wait") == 1

    def test_it_tries_again_after_a_refused_connection(
        self, make: Callable[..., TelegramNotifier], caplog: pytest.LogCaptureFixture
    ) -> None:
        port = _free_port()
        make(url=f"http://127.0.0.1:{port}").notify("HIGH", "exit_failed", "kept")
        _until(lambda: "Telegram alerts wait, because sending failed: ConnectError" in caplog.text)

        later = FakeTelegram(port)
        try:
            assert later.wait_for(1) == ["PAPER: A position was not closed as planned\nkept"]
        finally:
            later.close()

    @pytest.mark.parametrize("status", [400, 401])
    def test_a_refused_message_is_logged_and_dropped(
        self,
        server: FakeTelegram,
        make: Callable[..., TelegramNotifier],
        caplog: pytest.LogCaptureFixture,
        status: int,
    ) -> None:
        server.answer(status, ok=False, description="Unauthorized")
        notifier = make()

        notifier.notify("HIGH", "exit_failed", "refused")
        server.wait_for(1)
        notifier.notify("HIGH", "records_failed", "next")
        server.wait_for(2)
        notifier.close()

        assert [text.splitlines()[1] for text in server.texts] == ["refused", "next"]
        errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
        assert errors == [f"Telegram refused an alert ({status} Unauthorized). Check the token and the chat ID"]

    def test_an_alert_that_is_too_old_is_given_up(
        self,
        server: FakeTelegram,
        make: Callable[..., TelegramNotifier],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(telegram, "_MAX_AGE", timedelta(0))
        server.answer(500)

        make().notify("HIGH", "exit_failed", "old")

        _until(lambda: "An alert was given up: exit_failed" in caplog.text)
        time.sleep(1.2)
        assert len(server.texts) == 1

    def test_a_late_message_says_when_it_happened(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier]
    ) -> None:
        server.open.clear()
        notifier = make()
        notifier.notify("HIGH", "order_refused", "in flight")
        server.wait_for(1)
        happened = datetime.now(UTC) - timedelta(minutes=10)
        with time_machine.travel(happened, tick=False):
            notifier.notify("HIGH", "exit_failed", "late")

        server.open.set()

        first, late = server.wait_for(2)
        assert "This happened" not in first
        assert late.endswith(f"\nThis happened at {happened:%H:%M} UTC on {happened.day} {happened:%b}.")


class TestClose:
    def test_what_is_gathered_is_sent(self, server: FakeTelegram, make: Callable[..., TelegramNotifier]) -> None:
        notifier = make()
        notifier.notify("HIGH", "order_refused", "one")
        notifier.notify("HIGH", "order_refused", "two")

        notifier.close()

        assert [text.splitlines()[1] for text in server.texts] == ["one", "two"]

    def test_it_returns_in_time_when_the_server_hangs(
        self, server: FakeTelegram, make: Callable[..., TelegramNotifier]
    ) -> None:
        server.open.clear()
        notifier = make()
        notifier.notify("HIGH", "order_refused", "one")

        start = time.monotonic()
        notifier.close(0.5)

        assert time.monotonic() - start < 2.0

    def test_it_returns_at_once_when_nothing_was_sent(self, make: Callable[..., TelegramNotifier]) -> None:
        start = time.monotonic()
        make().close()
        assert time.monotonic() - start < 0.5

    def test_nothing_is_sent_after_it(self, server: FakeTelegram, make: Callable[..., TelegramNotifier]) -> None:
        notifier = make()
        notifier.close()

        notifier.notify("CRITICAL", "kill_switch", "too late")
        time.sleep(0.3)

        assert server.calls == []
        assert notifier.was_told("kill_switch")


def _all_text(caplog: pytest.LogCaptureFixture) -> str:
    formatter = logging.Formatter()
    return "\n".join(f"{record.name} {formatter.format(record)}" for record in caplog.records)


class TestTheTokenIsNeverLogged:
    @pytest.mark.parametrize("case", ["success", "refused", "unauthorized", "timeout"])
    def test_in_no_log(
        self,
        server: FakeTelegram,
        make: Callable[..., TelegramNotifier],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        case: str,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        url = server.url
        if case == "refused":
            url = f"http://127.0.0.1:{_free_port()}"
        elif case == "unauthorized":
            server.answer(401, ok=False, description="Unauthorized")
        elif case == "timeout":
            monkeypatch.setattr(telegram, "_TIMEOUT_SECONDS", 0.2)
            server.open.clear()
        notifier = make(url=url)

        notifier.notify("HIGH", "exit_failed", "text")

        if case == "success":
            server.wait_for(1)
        elif case == "unauthorized":
            _until(lambda: "Telegram refused" in caplog.text)
        else:
            _until(lambda: "Telegram alerts wait" in caplog.text)
        notifier.close(2)
        assert "SECRET" not in _all_text(caplog)
        assert "/bot" not in _all_text(caplog)


class _Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str, str | None]] = []

    def notify(self, severity: str, event: str, message: str, strategy: str | None = None) -> None:
        self.sent.append((severity, event, message, strategy))


def _record(level: int, message: str, *args: object, **extra: Any) -> logging.LogRecord:
    record = logging.LogRecord("atlas", level, __file__, 1, message, args or None, None)
    record.__dict__.update(extra)
    return record


class TestAlertLogHandler:
    def _handler(self) -> tuple[AlertLogHandler, _Recorder]:
        notifier = _Recorder()
        return AlertLogHandler(notifier), notifier  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("level", "severity"), [(logging.CRITICAL, "CRITICAL"), (logging.ERROR, "HIGH"), (logging.WARNING, "HIGH")]
    )
    def test_a_tagged_line_is_passed_on(self, level: int, severity: str) -> None:
        handler, notifier = self._handler()

        handler.handle(_record(level, "%s has no stop", "AAPL", **alert("position_without_stop", "trend")))

        assert notifier.sent == [(severity, "position_without_stop", "AAPL has no stop", "trend")]

    def test_the_text_replaces_the_line(self) -> None:
        handler, notifier = self._handler()

        handler.handle(_record(logging.ERROR, "technical line", **alert("records_failed", text="Not saved.")))

        assert notifier.sent == [("HIGH", "records_failed", "Not saved.", None)]

    def test_an_untagged_line_is_ignored(self) -> None:
        handler, notifier = self._handler()

        handler.handle(_record(logging.CRITICAL, "something"))

        assert notifier.sent == []

    def test_a_line_below_warning_is_not_looked_at(self) -> None:
        handler, notifier = self._handler()
        log = logging.getLogger("tests.alert_handler")
        log.setLevel(logging.DEBUG)
        log.addHandler(handler)
        try:
            log.info("quiet", extra=alert("drift"))
        finally:
            log.removeHandler(handler)

        assert notifier.sent == []

    def test_the_last_three_grave_lines_are_kept(self) -> None:
        handler, _ = self._handler()
        assert handler.last_reasons == ""

        for text in ("one", "two", "three", "four", "four"):
            handler.handle(_record(logging.CRITICAL, text))
        handler.handle(_record(logging.ERROR, "not grave"))

        assert handler.last_reasons == "two\nthree\nfour"

    def test_a_broken_record_does_not_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        handler, notifier = self._handler()
        broken: list[logging.LogRecord] = []
        monkeypatch.setattr(handler, "handleError", broken.append)

        handler.handle(_record(logging.CRITICAL, "%d shares", "many", **alert("drift")))

        assert len(broken) == 1
        assert notifier.sent == []


class TestCreateNotifier:
    @pytest.fixture(autouse=True)
    def _no_bot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "")

    def test_with_token_and_chat(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", f" {_TOKEN} ")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", " 42 ")

        notifier = create_notifier(NotificationsConfig(muted_events=["drift", "kill_switch"]), "PAPER")

        assert notifier is not None
        assert notifier._chat_id == "42"
        assert notifier._address.endswith(f"/bot{_TOKEN}/sendMessage")
        assert notifier._muted == {"drift"}

    def test_the_chat_of_the_config_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TOKEN)
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")

        notifier = create_notifier(NotificationsConfig(telegram_chat_id="7"), "PAPER")

        assert notifier is not None
        assert notifier._chat_id == "7"

    @pytest.mark.parametrize(
        ("present", "missing"),
        [("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"), ("TELEGRAM_CHAT_ID", "TELEGRAM_BOT_TOKEN")],
    )
    def test_one_missing_warns(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, present: str, missing: str
    ) -> None:
        monkeypatch.setenv(present, "SECRET")

        assert create_notifier(NotificationsConfig(), "PAPER") is None

        [record] = caplog.records
        assert record.levelno == logging.WARNING
        assert f"{missing} is not set" in record.getMessage()
        assert "SECRET" not in record.getMessage()

    def test_none_is_quiet(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.INFO)

        assert create_notifier(NotificationsConfig(), "PAPER") is None

        assert all(record.levelno == logging.INFO for record in caplog.records)
