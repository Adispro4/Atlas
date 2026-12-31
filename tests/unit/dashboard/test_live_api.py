"""Unit tests for src/dashboard/live_api.py — the FastAPI route layer of a trading process.

Tests use ``httpx.AsyncClient`` with ``httpx.ASGITransport`` for ASGI
testing, wrapped in ``asyncio.run()`` (project convention — no pytest-asyncio).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.core.live_api import (
    TOKEN_HEADER,
    CommandRefusedError,
    ConnectionStatus,
    HeldPosition,
    LiveState,
    NextRun,
    PositionCheck,
    PositionDifference,
    StrategyStatus,
    UnknownStrategyError,
)
from src.dashboard.live_api import create_live_api


_TOKEN = "secret-token"  # noqa: S105 - made up for the test
_AUTH = {TOKEN_HEADER: _TOKEN}


@dataclass(frozen=True)
class _FakeCommandResult:
    status: str
    order_id: int | None = None
    reason: str | None = None


def _make_handler(
    *,
    flatten_result: _FakeCommandResult | None = None,
    reduce_result: _FakeCommandResult | None = None,
    flatten_side_effect: Exception | None = None,
    reduce_side_effect: Exception | None = None,
) -> AsyncMock:
    """Build a mock PositionCommandHandler with configurable outcomes."""
    handler = AsyncMock()
    if flatten_side_effect is not None:
        handler.flatten.side_effect = flatten_side_effect
    elif flatten_result is not None:
        handler.flatten.return_value = flatten_result
    else:
        handler.flatten.return_value = _FakeCommandResult(status="submitted", order_id=42)

    if reduce_side_effect is not None:
        handler.reduce.side_effect = reduce_side_effect
    elif reduce_result is not None:
        handler.reduce.return_value = reduce_result
    else:
        handler.reduce.return_value = _FakeCommandResult(status="submitted", order_id=99)
    return handler


def _state() -> LiveState:
    at = datetime(2026, 12, 29, 14, 0, tzinfo=UTC)
    return LiveState(
        mode="paper",
        pid=123,
        started_at=at,
        status="running",
        connection=ConnectionStatus(connected=False, since=at, problem="no connection to TWS"),
        halted_today=True,
        next_runs=[NextRun(city="New York", at=at)],
        busy_until=at,
        strategies=[
            StrategyStatus(
                name="trend",
                state="paused",
                running=True,
                reason="paused by the operator",
                since=at,
                release_id="r1",
                kind="single",
                symbols=["AAPL"],
                no_entries="blocked",
                times_stopped=2,
                needs_confirmation=False,
                positions=[HeldPosition(symbol="AAPL", quantity="100", avg_entry_price="100.5", currency="USD")],
                working_orders=1,
            )
        ],
    )


def _make_control() -> MagicMock:
    control = MagicMock()
    control.state.return_value = _state()
    for command in ("stop", "pause", "resume", "remove", "enter_price"):
        setattr(control, command, AsyncMock(return_value=f"{command} done"))
    return control


def create_position_app(handler: AsyncMock) -> Any:
    """The application with a control that is not under test."""
    return create_live_api(handler, _make_control(), _TOKEN)


async def _request(app, method: str, path: str, *, json: object = None, headers: dict | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, json=json, headers=_AUTH if headers is None else headers)


async def _post(app, path: str, *, json: dict | None = None) -> httpx.Response:
    return await _request(app, "POST", path, json=json)


def _send(app, method: str, path: str, **kwargs: Any) -> httpx.Response:
    return asyncio.run(_request(app, method, path, **kwargs))


# ── Flatten endpoint tests ───────────────────────────────────────────────


class TestFlattenEndpoint:
    """POST /api/strategy/{name}/flatten/{symbol}"""

    def test_flatten_valid_submitted(self) -> None:
        handler = _make_handler(flatten_result=_FakeCommandResult(status="submitted", order_id=42))
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/flatten/AAPL")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "submitted"
            assert data["order_id"] == 42
            handler.flatten.assert_awaited_once_with("my_strat", "AAPL", source="api")

        asyncio.run(_run())

    def test_flatten_no_position(self) -> None:
        handler = _make_handler(flatten_result=_FakeCommandResult(status="no_action"))
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/flatten/AAPL")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "rejected"
            assert data["reason"] == "no_position"

        asyncio.run(_run())

    def test_flatten_invalid_strategy_name(self) -> None:
        handler = _make_handler()
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/BAD-NAME/flatten/AAPL")
            assert resp.status_code == 400

        asyncio.run(_run())

    def test_flatten_invalid_symbol(self) -> None:
        handler = _make_handler()
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/flatten/bad_sym!")
            assert resp.status_code == 400

        asyncio.run(_run())

    def test_flatten_unknown_strategy_404(self) -> None:
        handler = _make_handler(flatten_side_effect=KeyError("not found"))
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/flatten/AAPL")
            assert resp.status_code == 404

        asyncio.run(_run())

    def test_flatten_wrong_state_rejected(self) -> None:
        handler = _make_handler(
            flatten_result=_FakeCommandResult(status="rejected", reason="invalid_state: strategy is 'disabled'")
        )
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/flatten/AAPL")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "rejected"

        asyncio.run(_run())

    def test_flatten_internal_error_500(self) -> None:
        handler = _make_handler(flatten_side_effect=RuntimeError("boom"))
        # RuntimeError is not KeyError, so it hits the generic except
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/flatten/AAPL")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "error"
            assert data["reason"] == "internal_server_error"

        asyncio.run(_run())


# ── Reduce endpoint tests ────────────────────────────────────────────────


class TestReduceEndpoint:
    """POST /api/strategy/{name}/reduce/{symbol}"""

    def test_reduce_valid_submitted(self) -> None:
        handler = _make_handler(reduce_result=_FakeCommandResult(status="submitted", order_id=99))
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/reduce/AAPL", json={"quantity": 50.0})
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "submitted"
            assert data["order_id"] == 99
            handler.reduce.assert_awaited_once_with("my_strat", "AAPL", 50.0, source="api")

        asyncio.run(_run())

    def test_reduce_exceeds_position(self) -> None:
        handler = _make_handler(
            reduce_result=_FakeCommandResult(status="rejected", reason="exceeds_position: requested=200, current=100")
        )
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/reduce/AAPL", json={"quantity": 200.0})
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "rejected"
            assert "exceeds_position" in data["reason"]

        asyncio.run(_run())

    def test_reduce_missing_quantity_422(self) -> None:
        handler = _make_handler()
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/reduce/AAPL", json={})
            assert resp.status_code == 422

        asyncio.run(_run())

    def test_reduce_zero_quantity_422(self) -> None:
        handler = _make_handler()
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/reduce/AAPL", json={"quantity": 0})
            assert resp.status_code == 422

        asyncio.run(_run())

    def test_reduce_non_numeric_quantity_422(self) -> None:
        handler = _make_handler()
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/reduce/AAPL", json={"quantity": "abc"})
            assert resp.status_code == 422

        asyncio.run(_run())

    def test_reduce_invalid_symbol_400(self) -> None:
        handler = _make_handler()
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/reduce/bad!", json={"quantity": 10.0})
            assert resp.status_code == 400

        asyncio.run(_run())

    def test_reduce_unknown_strategy_404(self) -> None:
        handler = _make_handler(reduce_side_effect=KeyError("not found"))
        app = create_position_app(handler)

        async def _run() -> None:
            resp = await _post(app, "/api/strategy/my_strat/reduce/AAPL", json={"quantity": 10.0})
            assert resp.status_code == 404

        asyncio.run(_run())


# ── Boundary validation tests ────────────────────────────────────────────


class TestBoundaryValidation:
    """Tests for boundary limits on route parameters."""

    def test_flatten_strategy_name_too_long_400(self) -> None:
        """Strategy name exceeding 64 chars → HTTP 400."""
        handler = _make_handler()
        app = create_position_app(handler)
        long_name = "a" * 65  # 65 chars exceeds _MAX_STRATEGY_NAME_LEN=64

        async def _run() -> None:
            resp = await _post(app, f"/api/strategy/{long_name}/flatten/AAPL")
            assert resp.status_code == 400

        asyncio.run(_run())

    def test_reduce_strategy_name_too_long_400(self) -> None:
        """Strategy name exceeding 64 chars → HTTP 400 for reduce too."""
        handler = _make_handler()
        app = create_position_app(handler)
        long_name = "a" * 65

        async def _run() -> None:
            resp = await _post(app, f"/api/strategy/{long_name}/reduce/AAPL", json={"quantity": 10.0})
            assert resp.status_code == 400

        asyncio.run(_run())

    def test_flatten_strategy_name_at_max_allowed(self) -> None:
        """Strategy name at exactly 64 chars → allowed (not rejected)."""
        handler = _make_handler()
        app = create_position_app(handler)
        max_name = "a" * 64  # exactly at _MAX_STRATEGY_NAME_LEN

        async def _run() -> None:
            resp = await _post(app, f"/api/strategy/{max_name}/flatten/AAPL")
            # Should pass validation (200 not 400)
            assert resp.status_code == 200

        asyncio.run(_run())


# ── Token ────────────────────────────────────────────────────────────────

_ROUTES: list[tuple[str, str, object]] = [
    ("GET", "/api/state", None),
    ("POST", "/api/stop", None),
    ("POST", "/api/strategy/trend/pause", None),
    ("POST", "/api/strategy/trend/resume", {"cause_solved": True}),
    ("POST", "/api/strategy/trend/remove", None),
    ("POST", "/api/strategy/trend/drift-answer", {"prompt_id": 1, "answer": "pause"}),
    ("POST", "/api/strategy/trend/flatten/AAPL", None),
    ("POST", "/api/strategy/trend/reduce/AAPL", {"quantity": 5.0}),
    ("POST", "/api/trades/1/price", {"price": "5"}),
]


@pytest.mark.parametrize(("method", "path", "body"), _ROUTES, ids=[path for _, path, _ in _ROUTES])
@pytest.mark.parametrize(
    "headers",
    [{}, {TOKEN_HEADER: "wrong"}, {TOKEN_HEADER: ""}, {TOKEN_HEADER: _TOKEN + "x"}, {TOKEN_HEADER: _TOKEN[:-1]}],
    ids=["missing", "wrong", "empty", "longer", "shorter"],
)
def test_every_route_refuses_a_request_without_the_token(
    method: str, path: str, body: object, headers: dict[str, str]
) -> None:
    handler, control = _make_handler(), _make_control()
    response = _send(create_live_api(handler, control, _TOKEN), method, path, json=body, headers=headers)
    assert response.status_code == 403
    assert "token" in response.json()["detail"]
    assert handler.mock_calls == []
    assert control.mock_calls == []


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_the_api_does_not_describe_itself(path: str) -> None:
    app = create_live_api(_make_handler(), _make_control(), _TOKEN)
    assert _send(app, "GET", path).status_code == 404
    assert (app.docs_url, app.redoc_url, app.openapi_url) == (None, None, None)


# ── State and commands ───────────────────────────────────────────────────


def test_the_state_reads_back_as_it_was() -> None:
    control = _make_control()
    response = _send(create_live_api(_make_handler(), control, _TOKEN), "GET", "/api/state")
    assert response.status_code == 200
    assert LiveState.model_validate(response.json()) == control.state.return_value


@pytest.mark.parametrize(
    ("command", "path", "arguments"),
    [
        ("stop", "/api/stop", ()),
        ("pause", "/api/strategy/trend/pause", ("trend",)),
        ("remove", "/api/strategy/trend/remove", ("trend",)),
    ],
)
def test_a_command_reaches_the_control(command: str, path: str, arguments: tuple[str, ...]) -> None:
    control = _make_control()
    response = _send(create_live_api(_make_handler(), control, _TOKEN), "POST", path)
    assert (response.status_code, response.json()) == (200, {"status": "done", "message": f"{command} done"})
    getattr(control, command).assert_awaited_once_with(*arguments)


@pytest.mark.parametrize(
    ("body", "cause_solved"),
    [(None, False), ({}, False), ({"cause_solved": False}, False), ({"cause_solved": True}, True)],
)
def test_resume_passes_on_whether_the_cause_is_solved(body: dict | None, cause_solved: bool) -> None:
    control = _make_control()
    app = create_live_api(_make_handler(), control, _TOKEN)
    assert _send(app, "POST", "/api/strategy/trend/resume", json=body).status_code == 200
    control.resume.assert_awaited_once_with("trend", cause_solved=cause_solved)


@pytest.mark.parametrize("value", ["yes", "true", 1, None])
def test_resume_takes_only_a_boolean_as_confirmation(value: object) -> None:
    control = _make_control()
    app = create_live_api(_make_handler(), control, _TOKEN)
    response = _send(app, "POST", "/api/strategy/trend/resume", json={"cause_solved": value})
    assert response.status_code == 422
    control.resume.assert_not_called()


@pytest.mark.parametrize("command", ["stop", "pause", "resume", "remove"])
@pytest.mark.parametrize(("error", "code"), [(CommandRefusedError, 409), (UnknownStrategyError, 404)])
def test_a_refused_command_says_why(command: str, error: type[CommandRefusedError], code: int) -> None:
    control = _make_control()
    getattr(control, command).side_effect = error("because of this")
    path = "/api/stop" if command == "stop" else f"/api/strategy/trend/{command}"
    response = _send(create_live_api(_make_handler(), control, _TOKEN), "POST", path)
    assert (response.status_code, response.json()) == (code, {"detail": "because of this"})


@pytest.mark.parametrize("command", ["pause", "resume", "remove"])
@pytest.mark.parametrize("name", ["BAD-NAME", "1st", "_hidden", "a" * 65])
def test_a_bad_name_does_not_reach_the_control(command: str, name: str) -> None:
    control = _make_control()
    response = _send(create_live_api(_make_handler(), control, _TOKEN), "POST", f"/api/strategy/{name}/{command}")
    assert response.status_code == 400
    assert control.mock_calls == []


# ── Prices and checks of positions ───────────────────────────────────────


@pytest.mark.parametrize(("sent", "price"), [("105.25", Decimal("105.25")), ("0", Decimal(0)), (105, Decimal(105))])
def test_a_price_reaches_the_control_as_a_decimal(sent: object, price: Decimal) -> None:
    control = _make_control()
    app = create_live_api(_make_handler(), control, _TOKEN)
    response = _send(app, "POST", "/api/trades/12/price", json={"price": sent})
    assert (response.status_code, response.json()) == (200, {"status": "done", "message": "enter_price done"})
    control.enter_price.assert_awaited_once_with(12, price)
    assert isinstance(control.enter_price.await_args.args[1], Decimal)


def test_a_refused_price_says_why() -> None:
    control = _make_control()
    control.enter_price.side_effect = CommandRefusedError("its price is known already")
    response = _send(
        create_live_api(_make_handler(), control, _TOKEN), "POST", "/api/trades/1/price", json={"price": 1}
    )
    assert (response.status_code, response.json()) == (409, {"detail": "its price is known already"})


@pytest.mark.parametrize(
    "body",
    [{"price": "-0.01"}, {"price": "NaN"}, {"price": "Infinity"}, {"price": "ten"}, {"price": None}, {}],
    ids=["negative", "nan", "infinite", "text", "null", "missing"],
)
def test_a_bad_price_does_not_reach_the_control(body: dict) -> None:
    control = _make_control()
    response = _send(create_live_api(_make_handler(), control, _TOKEN), "POST", "/api/trades/1/price", json=body)
    assert response.status_code == 422
    control.enter_price.assert_not_called()


def test_a_trade_number_that_is_text_is_refused() -> None:
    control = _make_control()
    response = _send(
        create_live_api(_make_handler(), control, _TOKEN), "POST", "/api/trades/x/price", json={"price": 1}
    )
    assert response.status_code == 422
    control.enter_price.assert_not_called()


def test_the_checks_of_positions_read_back_as_they_were() -> None:
    difference = PositionDifference(
        symbol="AAPL", atlas="100", broker="60", shares={"trend": "-40"}, paused=["trend"], price="105"
    )
    control = _make_control()
    control.state.return_value = _state().model_copy(
        update={
            "last_check": PositionCheck(at=datetime.now(UTC), occasion="running", result="agreed"),
            "last_difference": PositionCheck(
                at=datetime.now(UTC), occasion="start", result="taken over", differences=[difference]
            ),
        }
    )
    response = _send(create_live_api(_make_handler(), control, _TOKEN), "GET", "/api/state")
    assert LiveState.model_validate(response.json()) == control.state.return_value
