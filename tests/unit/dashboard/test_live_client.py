"""What the dashboard sends to a trading process, and what it makes of each kind of answer."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import TYPE_CHECKING

import httpx
import pytest

from src.core.live_api import TOKEN_HEADER, create_token
from src.dashboard import live_client
from src.dashboard.actions import ActionFailed, ActionRefused
from src.dashboard.live_client import LiveClient, NoAnswerError
from tests.unit.dashboard.trading_helpers import live_state, strategy


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.dashboard.settings import Settings


@pytest.fixture
def client(settings: Settings) -> LiveClient:
    create_token(settings.accounts[0].state_db)
    return LiveClient(settings.accounts[0])


def _answer(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    real = httpx.Client
    monkeypatch.setattr(
        live_client.httpx, "Client", lambda **options: real(transport=httpx.MockTransport(record), **options)
    )
    return seen


def _fail(kind: type[httpx.HTTPError]) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise kind("failed", request=request)

    return handler


def test_state_is_read_with_the_token(client: LiveClient, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _answer(monkeypatch, lambda _: httpx.Response(200, content=live_state(strategy()).model_dump_json()))

    assert [s.name for s in client.state().strategies] == ["trend"]
    token = seen[0].headers[TOKEN_HEADER]
    assert token
    assert str(seen[0].url) == f"http://127.0.0.1:{settings.accounts[0].api_port}/api/state"


@pytest.mark.parametrize(
    "handler",
    [
        lambda _: httpx.Response(403, json={"detail": "wrong token"}),
        lambda _: httpx.Response(500),
        lambda _: httpx.Response(200, content=b"not json"),
        lambda _: httpx.Response(200, json={"mode": "paper"}),
        _fail(httpx.ConnectError),
        _fail(httpx.ReadTimeout),
    ],
)
def test_state_without_a_usable_answer(
    client: LiveClient, monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    _answer(monkeypatch, handler)

    with pytest.raises(NoAnswerError):
        client.state()


def test_without_a_token_nothing_is_sent(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _answer(monkeypatch, lambda _: httpx.Response(200, json={}))

    with pytest.raises(NoAnswerError):
        LiveClient(settings.accounts[0]).state()
    with pytest.raises(ActionRefused, match="does not take commands"):
        LiveClient(settings.accounts[0]).pause("trend")
    assert not seen


@pytest.mark.parametrize(
    ("status", "body", "error", "words"),
    [
        (409, {"detail": "atlas is stopping"}, ActionRefused, "^Atlas is stopping.$"),
        (404, {"detail": "There is no strategy 'x'"}, ActionRefused, "no strategy"),
        (403, {"detail": "The token of this trading process is missing or wrong"}, ActionRefused, "token"),
        (400, {}, ActionRefused, "refused it"),
        (500, {"detail": "secret"}, ActionFailed, "failed at this command"),
    ],
)
def test_a_command_that_is_not_carried_out(
    client: LiveClient,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: dict[str, str],
    error: type[Exception],
    words: str,
) -> None:
    _answer(monkeypatch, lambda _: httpx.Response(status, json=body))

    with pytest.raises(error, match=words):
        client.pause("trend")


def test_a_command_that_never_arrived_is_refused(client: LiveClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, _fail(httpx.ConnectError))

    with pytest.raises(ActionRefused, match="does not answer"):
        client.stop()


@pytest.mark.parametrize("kind", [httpx.ReadTimeout, httpx.RemoteProtocolError])
def test_a_command_that_may_have_arrived_failed(
    client: LiveClient, monkeypatch: pytest.MonkeyPatch, kind: type[httpx.HTTPError]
) -> None:
    _answer(monkeypatch, _fail(kind))

    with pytest.raises(ActionFailed, match="may have been carried out"):
        client.stop()


def test_an_answer_that_is_not_json_counts_as_unknown(client: LiveClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, lambda _: httpx.Response(200, content=b"<html>"))

    with pytest.raises(ActionFailed, match="may have been carried out"):
        client.stop()


def test_names_are_one_part_of_the_address(client: LiveClient, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _answer(monkeypatch, lambda _: httpx.Response(200, json={"message": "done"}))

    assert client.pause("a/b?c#d") == "Done."
    client.resume("..", cause_solved=True)
    client.remove("x y")
    client.enter_price(7, Decimal("101.50"))

    assert seen[0].url.raw_path == b"/api/strategy/a%2Fb%3Fc%23d/pause"
    assert json.loads(seen[1].content) == {"cause_solved": True}
    assert seen[2].url.raw_path == b"/api/strategy/x%20y/remove"
    assert (seen[3].url.path, json.loads(seen[3].content)) == ("/api/trades/7/price", {"price": "101.50"})


@pytest.mark.parametrize(
    ("answer", "error", "words"),
    [
        ({"status": "submitted", "order_id": 3}, None, "The order for AAPL was sent to IBKR."),
        ({"status": "rejected", "reason": "no_position"}, ActionRefused, "No order for AAPL was sent: no position."),
        ({"status": "rejected"}, ActionRefused, "the log says why"),
        ({"status": "error", "reason": "internal_server_error"}, ActionFailed, "may not have been sent"),
    ],
)
def test_close_and_reduce_say_what_became_of_the_order(
    client: LiveClient,
    monkeypatch: pytest.MonkeyPatch,
    answer: dict[str, object],
    error: type[Exception] | None,
    words: str,
) -> None:
    seen = _answer(monkeypatch, lambda _: httpx.Response(200, json=answer))

    for command in (lambda: client.close_position("trend", "AAPL"), lambda: client.reduce_position("trend", "AAPL", 3)):
        if error is None:
            assert command() == words
        else:
            with pytest.raises(error, match=words):
                command()

    assert [request.url.path for request in seen] == [
        "/api/strategy/trend/flatten/AAPL",
        "/api/strategy/trend/reduce/AAPL",
    ]
    assert json.loads(seen[1].content) == {"quantity": 3}
