"""The API of a running Atlas, as the dashboard uses it."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from src.core.live_api import TOKEN_HEADER, LiveState, StrategyStatus, read_token


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness


class Api:
    """The API of the running process, as the dashboard uses it."""

    def __init__(self, harness: Harness) -> None:
        self._database = harness.folder / "data/live_state.sqlite"
        self._url = f"http://127.0.0.1:{harness.config['monitoring']['api_port']}"

    async def ask(self, method: str, path: str, *, token: str | None = None, **body: Any) -> httpx.Response:
        given = token if token is not None else read_token(self._database)
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            headers = {TOKEN_HEADER: given or ""}
            return await client.request(method, self._url + path, headers=headers, json=body or None)

    async def do(self, command: str, name: str = "trend", **body: Any) -> str:
        """Carry out a command and return the answer."""
        response = await self.ask("POST", f"/api/strategy/{name}/{command}", **body)
        assert response.status_code == 200, response.text
        return str(response.json()["message"])

    async def refusal(self, command: str, name: str = "trend", **body: Any) -> str:
        response = await self.ask("POST", f"/api/strategy/{name}/{command}", **body)
        assert response.status_code == 409, response.text
        return str(response.json()["detail"])

    async def state(self) -> LiveState:
        response = await self.ask("GET", "/api/state")
        assert response.status_code == 200, response.text
        return LiveState.model_validate(response.json())

    async def strategy(self, name: str = "trend") -> StrategyStatus:
        return next(item for item in (await self.state()).strategies if item.name == name)


async def running_api(atlas: Atlas, harness: Harness) -> Api:
    """The API, once Atlas has started and all strategies run."""
    await atlas.started()
    api = Api(harness)

    async def answers() -> bool:
        try:
            return all(item.state != "not_started" for item in (await api.state()).strategies)
        except httpx.ConnectError:
            return False

    for _ in range(200):
        if await answers():
            return api
        await asyncio.sleep(0.05)
    pytest.fail("the API did not answer")
