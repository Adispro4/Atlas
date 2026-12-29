"""Unit tests for src/dashboard/position_routes.py — FastAPI route layer.

Tests use ``httpx.AsyncClient`` with ``httpx.ASGITransport`` for ASGI
testing, wrapped in ``asyncio.run()`` (project convention — no pytest-asyncio).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from unittest.mock import AsyncMock

import httpx

from src.dashboard.position_routes import create_position_app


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


async def _post(app, path: str, *, json: dict | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(path, json=json)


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
