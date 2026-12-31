"""``python live.py telegram``: helps to set up the alerts by Telegram.

It says what is still missing in ``.env``, and sends a test message once nothing is.
The token is part of the address of Telegram, so neither is ever printed.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING, Any

import httpx

from src.notifications.telegram import CHAT_ID_ENV_VAR, TELEGRAM_URL


if TYPE_CHECKING:
    from src.core.config import NotificationsConfig


__all__: list[str] = ["set_up_telegram"]

_TIMEOUT_SECONDS = 10.0


def set_up_telegram(config: NotificationsConfig, label: str, url: str = TELEGRAM_URL) -> int:
    """Take the next step of setting up. Returns the exit code: 0 once a test message has arrived."""
    token_name = config.telegram_bot_token_env_var
    token = os.environ.get(token_name, "").strip()
    if not token:
        print(
            "There is no bot yet. In Telegram, write /newbot to @BotFather and follow what it says. "
            f"It gives you a token. Put it into the file .env as\n\n{token_name}=<the token>\n\n"
            "and run this again.",
            file=sys.stderr,
        )
        return 1
    # They log every address that is called, and this one has the token in it.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    chat_id = (config.telegram_chat_id or os.environ.get(CHAT_ID_ENV_VAR, "")).strip()
    address = f"{url}/bot{token}"
    if not chat_id:
        return _list_chats(address, token)
    result, problem = _call(f"{address}/sendMessage", token, {"chat_id": chat_id, "text": f"{label}: test message"})
    if result is None:
        print(f"The test message did not arrive: {problem}", file=sys.stderr)
        return 1
    print("The test message was sent. Alerts are set up.")
    return 0


def _list_chats(address: str, token: str) -> int:
    """Print the chats that have written to the bot. Returns 1, because one still has to be chosen."""
    result, problem = _call(f"{address}/getUpdates", token, {})
    if result is None:
        print(f"Telegram did not say who has written to the bot: {problem}", file=sys.stderr)
        return 1
    chats = _chats(result)
    if not chats:
        print("No chat yet. Write any message to your bot in Telegram, then run this again.")
        return 1
    print(f"{CHAT_ID_ENV_VAR} is not set. These chats have written to your bot:\n")
    for chat_id, name in chats.items():
        print(f"{name}: put this line into .env\n{CHAT_ID_ENV_VAR}={chat_id}\n")
    print("Then run this again.")
    return 1


def _chats(updates: object) -> dict[int, str]:
    """ID and name of every chat in the answer of ``getUpdates``."""
    found: dict[int, str] = {}
    for update in updates if isinstance(updates, list) else []:
        for part in update.values() if isinstance(update, dict) else []:
            chat = part.get("chat") if isinstance(part, dict) else None
            if isinstance(chat, dict) and isinstance(chat.get("id"), int):
                person = " ".join(str(chat[key]) for key in ("first_name", "last_name") if chat.get(key))
                found[chat["id"]] = str(chat.get("title") or person or chat.get("username") or "A chat without a name")
    return found


def _call(address: str, token: str, body: dict[str, Any]) -> tuple[object | None, str]:
    """The ``result`` of one call of Telegram, or ``None`` and why there is none."""
    try:
        answer = httpx.post(address, json=body, timeout=_TIMEOUT_SECONDS)
        said = answer.json()
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return None, f"Telegram could not be reached ({type(exc).__name__})."
    except ValueError:
        return None, f"Telegram answered {answer.status_code} with something unreadable."
    if answer.status_code == httpx.codes.OK and isinstance(said, dict) and said.get("ok"):
        return said.get("result", True), ""
    reason = str(said.get("description", "")) if isinstance(said, dict) else ""
    return None, f"{answer.status_code} {reason.replace(token, '***')}".strip()
