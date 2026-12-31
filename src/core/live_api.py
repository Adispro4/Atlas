"""What a trading process and the programs that talk with it share: the secret token and the form of its answers.

``live.py`` makes a new token at each start and writes it into a file beside
its state database. Only programs on this computer can read that file, so a
web page that is open in a browser cannot send a command. The dashboard and
``live.py flatten`` send the token with every request.
"""

from __future__ import annotations

import os
import secrets
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict


if TYPE_CHECKING:
    from pathlib import Path


__all__: list[str] = [
    "TOKEN_HEADER",
    "AccountValues",
    "CommandAnswer",
    "CommandRefusedError",
    "ConnectionStatus",
    "HeldPosition",
    "LiveState",
    "NextRun",
    "StrategyStatus",
    "UnknownStrategyError",
    "create_token",
    "read_token",
    "remove_token",
    "token_file",
]

TOKEN_HEADER = "X-Atlas-Token"  # noqa: S105 - the name of the header, not a secret


class CommandRefusedError(Exception):
    """The trading process did not carry out a command. The message says why, in plain English."""


class UnknownStrategyError(CommandRefusedError):
    """There is no strategy of that name."""


def token_file(state_db: Path) -> Path:
    """Where the trading process that uses *state_db* keeps its token."""
    return state_db.with_name(f".{state_db.name}.token")


def create_token(state_db: Path) -> str:
    """Make the token of this start and save it, readable by this user only. Raises ``OSError``."""
    path, token = token_file(state_db), secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)  # an old file may be readable by others
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as file:
        file.write(token)
    return token


def read_token(state_db: Path) -> str | None:
    """The token of the trading process, or ``None`` if there is none."""
    try:
        return token_file(state_db).read_text(encoding="ascii").strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def remove_token(state_db: Path) -> None:
    """Take the token away once the process no longer listens."""
    token_file(state_db).unlink(missing_ok=True)


class _Answer(BaseModel):
    """Part of an answer. Extra fields are ignored, so that both sides may have different versions for a while."""

    model_config = ConfigDict(frozen=True)


class ConnectionStatus(_Answer):
    """The way from Atlas through TWS to IBKR."""

    connected: bool
    since: datetime
    """When it became so."""
    problem: str | None = None


class NextRun(_Answer):
    """The next morning run of a market. A holiday later than today may still be among them."""

    city: str
    at: datetime


class HeldPosition(_Answer):
    """A position of one strategy. Numbers are text, so that no digit is lost."""

    symbol: str
    quantity: str
    avg_entry_price: str
    currency: str
    last_price: str | None = None
    """The newest price that Atlas knows, in ``currency``."""


class StrategyStatus(_Answer):
    """One strategy, as the trading process has it now."""

    name: str
    state: str
    """``active``, ``paused``, ``isolated`` or ``disabled`` as in the state database, ``not_started`` or ``refused``.

    ``no_strategy`` for ``orphan``, which stands for positions that no strategy bought.
    """
    running: bool
    """Whether it is asked on the days when it is due. If not, its closing rule does not run either."""
    reason: str | None = None
    since: datetime | None = None
    release_id: str | None = None
    kind: str | None = None
    symbols: list[str] = []
    no_entries: str | None = None
    """Why it opens no positions although it may be active."""
    times_stopped: int = 0
    """How often it was stopped after errors."""
    needs_confirmation: bool = False
    """It starts again only if the operator confirms that the cause is solved."""
    positions: list[HeldPosition] = []
    working_orders: int = 0
    """Orders at IBKR that open or close, without stops and targets."""


class PositionDifference(_Answer):
    """A symbol of which IBKR held another quantity than Atlas thought. Numbers are text."""

    symbol: str
    atlas: str
    broker: str
    shares: dict[str, str] = {}
    """What was added to each strategy. ``orphan`` stands for what belongs to no strategy."""
    paused: list[str] = []
    price: str | None = None
    price_known: bool = True
    """If not, IBKR did not report the price, and the operator has to enter it."""


class PositionCheck(_Answer):
    """One comparison of positions with IBKR."""

    at: datetime
    occasion: Literal["start", "reconnection", "running"]
    result: Literal["agreed", "taken over", "not settled"]
    differences: list[PositionDifference] = []
    problem: str | None = None
    """Why it could not be settled."""


class AccountValues(_Answer):
    """What IBKR says about the account. Amounts are text, and ``None`` until IBKR sends them."""

    at: datetime
    """When IBKR last sent one of them. It does so about every three minutes."""
    currency: str
    """The base currency of the account, in which all but ``cash`` is."""
    net_liquidation: str
    cash: dict[str, str] = {}
    """By currency. Negative is a loan from IBKR."""
    available_funds: str | None = None
    """What is left for new positions."""
    excess_liquidity: str | None = None
    """At zero IBKR closes positions."""
    initial_margin: str | None = None
    maintenance_margin: str | None = None


class LiveState(_Answer):
    """Everything that a page needs to know from the process itself. The rest is in its databases."""

    mode: str
    pid: int
    started_at: datetime
    status: Literal["running", "stopping", "kill switch"]
    connection: ConnectionStatus
    halted_today: bool
    """The daily loss limit was reached, so nothing opens until the next session."""
    next_runs: list[NextRun]
    busy_until: datetime | None = None
    """End of the time around a morning run in which trading should not be stopped to apply a change."""
    strategies: list[StrategyStatus]
    last_check: PositionCheck | None = None
    """The newest comparison of positions with IBKR."""
    last_difference: PositionCheck | None = None
    """The newest one since this start that found a difference."""
    account: AccountValues | None = None
    """``None`` until IBKR has sent the value of the account."""


class CommandAnswer(_Answer):
    """What a command did, in plain English."""

    status: Literal["done"] = "done"
    message: str
