"""Minimal FastAPI server for position management endpoints.

Bound to ``127.0.0.1`` per ``tech_constraints.md`` §7.
Feature 6.2 will extend this app with full HTMX dashboard routes.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from src.core.const import NAME_MAX_LENGTH, NAME_PATTERN
from src.core.const import SYMBOL_PATTERN as _SYMBOL_PATTERN


if TYPE_CHECKING:
    from src.execution.positions.position_commands import PositionCommandHandler


logger = logging.getLogger(__name__)

__all__: list[str] = ["PositionCommandResponse", "ReduceRequestBody", "create_position_app"]

_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag per product_requirements.md §3."""


class ReduceRequestBody(BaseModel):
    """JSON body for the reduce endpoint."""

    model_config = {"strict": True}

    quantity: float = Field(gt=0, description="Absolute shares/contracts to reduce")


class PositionCommandResponse(BaseModel):
    """JSON response for flatten/reduce endpoints."""

    status: str
    order_id: int | None = None
    reason: str | None = None


def create_position_app(
    command_handler: PositionCommandHandler,
) -> FastAPI:
    """Factory: create FastAPI app with position management routes.

    Parameters
    ----------
    command_handler : PositionCommandHandler
        The command handler instance (created during live.py boot).

    Returns
    -------
    FastAPI
        App with two routes, ready for uvicorn.
    """
    app = FastAPI(
        title="IBKR Live — Position Management",
        docs_url=None,
        redoc_url=None,
    )

    @app.post(
        "/api/strategy/{name}/flatten/{symbol}",
        response_model=PositionCommandResponse,
    )
    async def flatten_position(name: str, symbol: str) -> PositionCommandResponse:
        """Flatten a strategy's entire position in a symbol."""
        # Validate path parameters
        if not NAME_PATTERN.fullmatch(name) or len(name) > NAME_MAX_LENGTH:
            raise HTTPException(status_code=400, detail="Invalid strategy name format")
        if not _SYMBOL_PATTERN.fullmatch(symbol):
            raise HTTPException(status_code=400, detail="Invalid symbol format")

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

    @app.post(
        "/api/strategy/{name}/reduce/{symbol}",
        response_model=PositionCommandResponse,
    )
    async def reduce_position(name: str, symbol: str, body: ReduceRequestBody) -> PositionCommandResponse:
        """Reduce a strategy's position by a specified quantity."""
        if not NAME_PATTERN.fullmatch(name) or len(name) > NAME_MAX_LENGTH:
            raise HTTPException(status_code=400, detail="Invalid strategy name format")
        if not _SYMBOL_PATTERN.fullmatch(symbol):
            raise HTTPException(status_code=400, detail="Invalid symbol format")

        try:
            result = await command_handler.reduce(name, symbol, body.quantity, source="api")
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Strategy '{name}' not found")  # noqa: B904
        except Exception:
            logger.exception("Reduce endpoint error", extra=_DOMAIN)
            return PositionCommandResponse(status="error", reason="internal_server_error")

        return PositionCommandResponse(
            status=result.status,
            order_id=result.order_id,
            reason=result.reason,
        )

    return app
