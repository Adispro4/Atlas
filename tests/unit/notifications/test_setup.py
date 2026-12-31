"""``python live.py telegram``, against a server that stands in for Telegram."""

from __future__ import annotations

import logging
import socket
from typing import TYPE_CHECKING, Any

import pytest

from src.core.config import NotificationsConfig
from src.notifications import setup
from src.notifications.setup import set_up_telegram
from tests.fake_telegram import FakeTelegram


if TYPE_CHECKING:
    from collections.abc import Iterator


_TOKEN = "123456:SECRET-token"  # noqa: S105


@pytest.fixture
def server() -> Iterator[FakeTelegram]:
    fake = FakeTelegram()
    yield fake
    fake.close()


@pytest.fixture(autouse=True)
def _no_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")


def _run(url: str, **config: Any) -> int:
    return set_up_telegram(NotificationsConfig(**config), "PAPER", url=url)


def _printed(capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> str:
    out = capsys.readouterr()
    text = out.out + out.err
    everything = text + caplog.text
    assert "SECRET" not in everything
    assert "127.0.0.1" not in everything
    assert "/bot1" not in everything
    return text


def test_without_a_token_it_says_how_to_get_one(
    server: FakeTelegram, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert _run(server.url) == 1

    text = _printed(capsys, caplog)
    assert "@BotFather" in text
    assert "TELEGRAM_BOT_TOKEN=" in text
    assert server.calls == []


def test_without_a_chat_it_lists_those_that_wrote(
    server: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TOKEN)
    person = {"id": 42, "first_name": "Ada", "last_name": "L", "type": "private"}
    server.updates = [
        {"update_id": 1, "message": {"chat": person, "text": "hello"}},
        {"update_id": 2, "message": {"chat": person, "text": "again"}},
        {"update_id": 3, "channel_post": {"chat": {"id": -7, "title": "Alerts"}}},
        {"update_id": 4, "poll": {"id": "x"}},
    ]

    assert _run(server.url) == 1

    text = _printed(capsys, caplog)
    assert "Ada L: put this line into .env\nTELEGRAM_CHAT_ID=42\n" in text
    assert "Alerts: put this line into .env\nTELEGRAM_CHAT_ID=-7\n" in text
    assert text.count("TELEGRAM_CHAT_ID=42") == 1
    assert server.texts == []


def test_when_nobody_wrote_it_says_to_write(
    server: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TOKEN)

    assert _run(server.url) == 1

    assert "write any message to your bot in telegram, then run this again" in _printed(capsys, caplog).lower()


@pytest.mark.parametrize("from_config", [False, True])
def test_with_both_it_sends_a_test_message(
    server: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    from_config: bool,
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TOKEN)
    if not from_config:
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")

    assert _run(server.url, **({"telegram_chat_id": "42"} if from_config else {})) == 0

    assert "was sent" in _printed(capsys, caplog)
    [(path, body)] = server.calls
    assert path.endswith("/sendMessage")
    assert body == {"chat_id": "42", "text": "PAPER: test message"}


@pytest.mark.parametrize("chat", ["", "42"])
def test_a_refusal_gives_the_reason_of_telegram(
    server: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    chat: str,
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", chat)
    server.answer(401, ok=False, description=f"Unauthorized {_TOKEN}")

    assert _run(server.url) == 1

    assert "401 Unauthorized ***" in _printed(capsys, caplog)


@pytest.mark.parametrize("chat", ["", "42"])
@pytest.mark.parametrize("case", ["refused", "timeout"])
def test_no_answer_is_said_without_the_address(
    server: FakeTelegram,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    chat: str,
    case: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", chat)
    url = server.url
    if case == "timeout":
        monkeypatch.setattr(setup, "_TIMEOUT_SECONDS", 0.2)
        server.open.clear()
    else:
        with socket.socket() as found:
            found.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{found.getsockname()[1]}"

    assert _run(url) == 1

    assert "could not be reached" in _printed(capsys, caplog)
