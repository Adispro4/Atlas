"""The API of a trading process, which runs inside ``live.py``.

The dashboard and the commands ``live.py flatten``, ``reduce``, ``resume`` and
``price`` use it. It listens on ``127.0.0.1`` only, and every request needs the token of
``src/core/live_api.py``, so that no website that is open in a browser can use it.
"""

from __future__ import annotations

import hmac
import logging
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN
from src.core.const import SYMBOL_PATTERN as _SYMBOL_PATTERN
from src.core.drift import DriftAnswer
from src.core.live_api import TOKEN_HEADER, CommandAnswer, CommandRefusedError, LiveState, UnknownStrategyError


if TYPE_CHECKING:
    from starlette.requests import Request

    from src.execution.operator_control import OperatorControl
    from src.execution.positions.position_commands import PositionCommandHandler


logger = logging.getLogger(__name__)

__all__: list[str] = [
    "PositionCommandResponse",
    "PriceRequestBody",
    "ReduceRequestBody",
    "ResumeRequestBody",
    "create_live_api",
]

_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag per product_requirements.md §3."""


class ReduceRequestBody(BaseModel):
    """JSON body for the reduce endpoint."""

    model_config = {"strict": True}

    quantity: float = Field(gt=0, description="Absolute shares/contracts to reduce")


class ResumeRequestBody(BaseModel):
    """JSON body for the resume endpoint."""

    model_config = {"strict": True}

    cause_solved: bool = Field(default=False, description="Confirms it for a strategy that was stopped three times")


class PriceRequestBody(BaseModel):
    """JSON body for the price endpoint."""

    price: Decimal = Field(ge=0, description="The price from the IBKR statement. Zero for shares from a split")


class DriftAnswerBody(BaseModel):
    """JSON body for the answer to a prompt of the drift check."""

    prompt_id: int
    answer: DriftAnswer
    note: str = Field(default="", max_length=2000)


class PositionCommandResponse(BaseModel):
    """JSON response for flatten/reduce endpoints."""

    status: str
    order_id: int | None = None
    reason: str | None = None


def create_live_api(command_handler: PositionCommandHandler, control: OperatorControl, token: str) -> FastAPI:
    """Make the application that ``live.py`` serves. Every request without *token* is refused."""

    async def check_token(given: Annotated[str, Header(alias=TOKEN_HEADER)] = "") -> None:
        if not hmac.compare_digest(given.encode(), token.encode()):
            raise HTTPException(status_code=403, detail="The token of this trading process is missing or wrong")

    app = FastAPI(
        title="Atlas trading process",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(check_token)],
    )

    @app.exception_handler(CommandRefusedError)
    async def refused(_request: Request, exc: CommandRefusedError) -> JSONResponse:
        status_code = 404 if isinstance(exc, UnknownStrategyError) else 409
        return JSONResponse({"detail": str(exc)}, status_code)

    @app.get("/api/state")
    async def state() -> LiveState:
        """What the process does now, its connection, and each strategy."""
        return control.state()

    @app.post("/api/stop")
    async def stop() -> CommandAnswer:
        """Stop trading in the usual orderly way."""
        return CommandAnswer(message=await control.stop())

    @app.post("/api/strategy/{name}/pause")
    async def pause(name: str) -> CommandAnswer:
        """Let a strategy open nothing any more."""
        _check_name(name)
        return CommandAnswer(message=await control.pause(name))

    @app.post("/api/strategy/{name}/resume")
    async def resume(name: str, body: ResumeRequestBody | None = None) -> CommandAnswer:
        """Let a strategy trade again that is paused or was stopped after errors."""
        _check_name(name)
        cause_solved = body.cause_solved if body is not None else False
        return CommandAnswer(message=await control.resume(name, cause_solved=cause_solved))

    @app.post("/api/strategy/{name}/remove")
    async def remove(name: str) -> CommandAnswer:
        """Stop running a strategy that holds nothing."""
        _check_name(name)
        return CommandAnswer(message=await control.remove(name))

    @app.post("/api/strategy/{name}/drift-answer")
    async def answer_drift(name: str, body: DriftAnswerBody) -> CommandAnswer:
        """Save and carry out what the operator decided after a prompt of the drift check."""
        _check_name(name)
        return CommandAnswer(message=await control.answer_drift(name, body.prompt_id, body.answer, body.note))

    @app.post("/api/trades/{trade_id}/price")
    async def enter_price(trade_id: int, body: PriceRequestBody) -> CommandAnswer:
        """Set the price of a trade that IBKR did not report."""
        return CommandAnswer(message=await control.enter_price(trade_id, body.price))

    @app.post("/api/strategy/{name}/flatten/{symbol}")
    async def flatten_position(name: str, symbol: str) -> PositionCommandResponse:
        """Flatten a strategy's entire position in a symbol."""
        _check_names(name, symbol)
        try:
            result = await command_handler.flatten(name, symbol, source="api")
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Strategy '{name}' not found")  # noqa: B904
        except Exception:
            logger.exception("Flatten endpoint error", extra=_DOMAIN)
            return PositionCommandResponse(status="error", reason="internal_server_error")

        return PositionCommandResponse(
            status=result.status if result.status != "no_action" else "rejected",
            order_id=result.order_id,
            reason=result.reason if result.reason else ("no_position" if result.status == "no_action" else None),
        )

    @app.post("/api/strategy/{name}/reduce/{symbol}")
    async def reduce_position(name: str, symbol: str, body: ReduceRequestBody) -> PositionCommandResponse:
        """Reduce a strategy's position by a specified quantity."""
        _check_names(name, symbol)
        try:
            result = await command_handler.reduce(name, symbol, body.quantity, source="api")
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Strategy '{name}' not found")  # noqa: B904
        except Exception:
            logger.exception("Reduce endpoint error", extra=_DOMAIN)
            return PositionCommandResponse(status="error", reason="internal_server_error")

        return PositionCommandResponse(status=result.status, order_id=result.order_id, reason=result.reason)

    return app


def _check_name(name: str) -> None:
    if not NAME_PATTERN.fullmatch(name) or len(name) > NAME_MAX_LENGTH:
        raise HTTPException(status_code=400, detail="Invalid strategy name format")


def _check_names(name: str, symbol: str) -> None:
    _check_name(name)
    if not _SYMBOL_PATTERN.fullmatch(symbol):
        raise HTTPException(status_code=400, detail="Invalid symbol format")
