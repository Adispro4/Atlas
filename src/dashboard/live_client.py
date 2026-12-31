"""Asks the trading process of an account, and passes commands on to it.

It decides nothing: ``live.py`` checks every command itself. The other side is
``src/dashboard/live_api.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from src.core.live_api import TOKEN_HEADER, LiveState, read_token
from src.dashboard.actions import ActionFailed, ActionRefused


if TYPE_CHECKING:
    from collections.abc import Mapping
    from decimal import Decimal

    from src.core.drift import DriftAnswer
    from src.dashboard.settings import Account


__all__: list[str] = ["LiveClient", "NoAnswerError"]

_STATE_TIMEOUT_SECONDS = 2.0
"""Pages ask every few seconds, so they do not wait long."""
_COMMAND_TIMEOUT_SECONDS = 45.0
"""Longer than ``live.py`` itself waits for IBKR."""


class NoAnswerError(Exception):
    """The trading process gave no answer that can be read."""


class LiveClient:
    """The way to one trading process. Each call opens a connection of its own, so threads can share it."""

    def __init__(self, account: Account) -> None:
        self._state_db = account.state_db
        self._address = f"http://127.0.0.1:{account.api_port}"

    def state(self) -> LiveState:
        """What the process does now. Raises ``NoAnswerError``."""
        response = self._ask("GET", "/api/state", None, _STATE_TIMEOUT_SECONDS)
        try:
            return LiveState.model_validate_json(response.raise_for_status().content)
        except (httpx.HTTPError, ValidationError) as exc:
            msg = f"the trading process gave an answer that cannot be used: {type(exc).__name__}"
            raise NoAnswerError(msg) from exc

    def stop(self) -> str:
        """Ask for the usual orderly end."""
        return self._command("/api/stop")

    def pause(self, name: str) -> str:
        return self._command(f"/api/strategy/{_part(name)}/pause")

    def resume(self, name: str, *, cause_solved: bool = False) -> str:
        return self._command(f"/api/strategy/{_part(name)}/resume", {"cause_solved": cause_solved})

    def remove(self, name: str) -> str:
        return self._command(f"/api/strategy/{_part(name)}/remove")

    def answer_drift(self, name: str, prompt_id: int, answer: DriftAnswer, note: str = "") -> str:
        """What the operator decided after a prompt of the drift check."""
        body = {"prompt_id": prompt_id, "answer": answer, "note": note}
        return self._command(f"/api/strategy/{_part(name)}/drift-answer", body)

    def enter_price(self, trade_id: int, price: Decimal) -> str:
        """Set the price of a trade that IBKR did not report."""
        return self._command(f"/api/trades/{trade_id:d}/price", {"price": str(price)})

    def close_position(self, name: str, symbol: str) -> str:
        """Close all that a strategy holds of *symbol*."""
        return self._position(name, "flatten", symbol, None)

    def reduce_position(self, name: str, symbol: str, quantity: float) -> str:
        """Close *quantity* shares of what a strategy holds of *symbol*."""
        return self._position(name, "reduce", symbol, {"quantity": quantity})

    # ── The request ──────────────────────────────────────────────────────

    def _position(self, name: str, command: str, symbol: str, body: Mapping[str, Any] | None) -> str:
        answer = self._answer(f"/api/strategy/{_part(name)}/{command}/{_part(symbol)}", body)
        status, reason = answer.get("status"), str(answer.get("reason") or "the log says why").replace("_", " ")
        if status == "submitted":
            return f"The order for {symbol} was sent to IBKR."
        if status == "error":
            msg = f"The order for {symbol} may not have been sent: {reason}. Look at the orders in TWS."
            raise ActionFailed(msg)
        msg = f"No order for {symbol} was sent: {reason}."
        raise ActionRefused(msg)

    def _command(self, path: str, body: Mapping[str, Any] | None = None) -> str:
        return _sentence(str(self._answer(path, body).get("message") or "Done"))

    def _answer(self, path: str, body: Mapping[str, Any] | None) -> dict[str, Any]:
        """The answer to a command. Raises ``ActionRefused``, or ``ActionFailed`` if nobody knows what happened."""
        answer: Any
        try:
            response = self._ask("POST", path, body, _COMMAND_TIMEOUT_SECONDS)
            answer = response.json()
        except NoAnswerError as exc:
            raise ActionRefused(_sentence(str(exc))) from exc
        except (httpx.HTTPError, ValueError) as exc:
            msg = "The trading process did not answer. The command may have been carried out all the same."
            raise ActionFailed(msg) from exc
        if not isinstance(answer, dict):
            answer = {}
        if response.is_client_error:
            raise ActionRefused(_sentence(str(answer.get("detail") or "The trading process refused it")))
        if response.is_error:
            msg = "The trading process failed at this command. Its log has the details."
            raise ActionFailed(msg)
        return dict(answer)

    def _ask(self, method: str, path: str, body: Mapping[str, Any] | None, timeout: float) -> httpx.Response:
        """Raises ``NoAnswerError`` if the request surely did not arrive. For the state, whatever went wrong."""
        token = read_token(self._state_db)
        if token is None:
            msg = "the trading process does not take commands. It is starting, stopping, or not running"
            raise NoAnswerError(msg)
        try:
            # No proxy from the environment: this goes to this computer only.
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                return client.request(method, f"{self._address}{path}", json=body, headers={TOKEN_HEADER: token})
        except httpx.HTTPError as exc:
            if method == "GET" or isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
                msg = f"the trading process does not answer ({type(exc).__name__})"
                raise NoAnswerError(msg) from exc
            raise


def _part(text: str) -> str:
    """*text* as one part of an address. The other side checks names again."""
    return quote(text, safe="")


def _sentence(text: str) -> str:
    text = text[:1].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else f"{text}."
