"""A temporary Atlas folder for the dashboard tests: config files, and databases made by the real code."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import yaml

from src.core.config import SystemConfig
from src.execution.orders.execution import VirtualLedger
from src.execution.state.history import HistoryStore, PortfolioEquity
from src.execution.state.state import StatePersistence


if TYPE_CHECKING:
    from pathlib import Path


def write_yaml(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def account_config(mode: str, port: int, **storage: str) -> dict[str, Any]:
    folder = "./data" if mode == "paper" else f"./data/{mode}"
    return {
        "ibkr": {"trading_mode": mode},
        "storage": {
            "live_state_db": f"{folder}/live_state.sqlite" if mode != "dry_run" else "./data/dry_run_state.sqlite",
            "audit_db": f"{folder}/audit.sqlite" if mode != "dry_run" else "./data/dry_run_audit.sqlite",
            "log_dir": "./logs",
            **storage,
        },
        "monitoring": {"api_port": port},
    }


def write_workspace(root: Path, port: int = 8420) -> Path:
    """Write a paper and a live account into *root* and return the path of ``dashboard.yaml``."""
    (root / "data").mkdir(exist_ok=True)
    write_yaml(root / "config" / "config.yaml", account_config("paper", 8421))
    write_yaml(root / "config" / "config_live.yaml", account_config("live", 8422))
    return write_yaml(
        root / "config" / "dashboard.yaml",
        {"port": port, "accounts": ["config/config.yaml", "config/config_live.yaml"]},
    )


def make_databases(
    state_db: Path, audit_db: Path, *, mode: str = "paper", equity: str = "101234.56", positions: int = 2
) -> None:
    """Create both databases with ``StatePersistence`` and ``HistoryStore``, as ``live.py`` does."""
    raw = account_config(mode, 8421, live_state_db=str(state_db), audit_db=str(audit_db))
    context: Any = SimpleNamespace(
        config=SystemConfig.model_validate(raw), state_db_path=state_db, audit_db_path=audit_db, notifier=None
    )

    async def create() -> None:
        async with StatePersistence(context, VirtualLedger()):
            pass

    asyncio.run(create())
    # Without strategies the equity is the starting equity. The amount in dollars differs, to tell them apart.
    HistoryStore(audit_db).record_equity(
        date(2026, 3, 20),
        [
            PortfolioEquity("GBP", Decimal(equity), None, []),
            PortfolioEquity("USD", Decimal(equity) + 20000, None, []),
        ],
    )
    now = datetime.now(UTC).isoformat()
    with closing(sqlite3.connect(state_db)) as connection, connection:
        for number in range(positions + 1):
            connection.execute(
                "INSERT INTO strategy_positions (strategy_name, symbol, side, quantity, avg_entry_price, "
                "entry_time, last_update_time) VALUES ('s', ?, 'long', ?, 10.0, ?, ?)",
                (f"SYM{number}", 5.0 if number < positions else 0.0, now, now),
            )
