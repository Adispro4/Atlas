"""A paper account with a portfolio file and releases, and what a trading process would answer."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.core.live_api import ConnectionStatus, HeldPosition, LiveState, StrategyStatus
from src.core.releases import Release, ReleaseStore, TestedForm
from tests.unit.dashboard.workspace import account_config, write_workspace, write_yaml


if TYPE_CHECKING:
    from pathlib import Path

    from src.dashboard.own_db import OwnDatabase


PORTFOLIO = """\
strategies:
  trend: {weight: 0.25}

risk:
  initial_equity: 100000
"""


def release(name: str, level: str = "paper") -> Release:
    form = TestedForm(
        strategy="trend_following",
        kind="single",
        source="",
        parameters={},
        symbols=["AAPL"],
        extra_symbols=[],
        schedule="daily",
        settings={},
        brackets=None,
        code_hash="abc",
    )
    return Release(
        release_id=f"{name}-1",
        name=name,
        form=form,
        run_id="run-1",
        level=level,  # type: ignore[arg-type]
        created_at="2026-03-02T10:00:00+00:00",
    )


def write_accounts(root: Path, releases: tuple[str, ...] = ("trend", "other")) -> None:
    """The workspace of the dashboard tests, with a portfolio file for the paper account and *releases*."""
    write_workspace(root)
    write_yaml(
        root / "config" / "config.yaml",
        account_config(
            "paper",
            8421,
            portfolio_file="config/portfolio_paper.yaml",
            strategy_registry_db="research/strategy_registry.sqlite",
        ),
    )
    (root / "config" / "portfolio_paper.yaml").write_text(PORTFOLIO, encoding="utf-8")
    store = ReleaseStore(root / "research" / "strategy_registry.sqlite")
    for name in releases:
        store.add(release(name))


def sql(database: Path, statement: str, *values: object) -> None:
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(statement, values)


def add_order(audit_db: Path, name: str, status: str = "SUBMITTED", parent: int = 0, order_id: int = 1) -> None:
    """A row of ``order_audit`` as the execution manager writes it, in a table of its own if there is none."""
    sql(
        audit_db,
        "CREATE TABLE IF NOT EXISTS order_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER, "
        "strategy_name TEXT, symbol TEXT, action TEXT, order_type TEXT, remaining_qty REAL, limit_price REAL, "
        "aux_price REAL, status TEXT, parent_id INTEGER, last_updated_at TEXT)",
    )
    sql(
        audit_db,
        "INSERT INTO order_audit (order_id, strategy_name, symbol, action, order_type, remaining_qty, status, "
        "parent_id, last_updated_at) VALUES (?, ?, 'AAPL', 'BUY', 'LMT', 10, ?, ?, ?)",
        order_id,
        name,
        status,
        parent,
        datetime.now(UTC).isoformat(),
    )


def held(symbol: str = "AAPL", quantity: str = "10") -> HeldPosition:
    return HeldPosition(symbol=symbol, quantity=quantity, avg_entry_price="101.5", currency="USD")


def strategy(name: str = "trend", state: str = "active", **values: Any) -> StrategyStatus:
    values.setdefault("release_id", f"{name}-1")
    values.setdefault("running", True)
    return StrategyStatus(name=name, state=state, **values)


def live_state(*strategies: StrategyStatus, **values: Any) -> LiveState:
    now = datetime.now(UTC)
    values.setdefault("connection", ConnectionStatus(connected=True, since=now))
    values.setdefault("status", "running")
    values.setdefault("started_at", now)
    return LiveState(
        mode="paper",
        pid=1,
        halted_today=values.pop("halted_today", False),
        next_runs=values.pop("next_runs", []),
        strategies=list(strategies),
        **values,
    )


def write_live(root: Path, entry: str | None = None) -> None:
    """A live account with a portfolio file, in which the release ``real`` is in use. Call before the app is made.

    *entry* is its line in the portfolio, such as ``{weight: 0.1}``. Without it the portfolio is empty.
    """
    portfolio = "strategies: {}\n" if entry is None else f"strategies:\n  real: {entry}\n"
    (root / "config" / "portfolio_live.yaml").write_text(
        f"{portfolio}risk:\n  initial_equity: 100000\n", encoding="utf-8"
    )
    storage = {
        "portfolio_file": "config/portfolio_live.yaml",
        "strategy_registry_db": "research/strategy_registry.sqlite",
    }
    write_yaml(root / "config" / "config_live.yaml", account_config("live", 8422, **storage))
    paper = ReleaseStore(root / "research" / "strategy_registry.sqlite")
    paper.add(release("real"))
    ReleaseStore(root / "research" / "strategy_registry.sqlite", "live").go_live(paper.get("real"), [], None)


COUNTS = dict.fromkeys(
    ("same", "compared", "differences", "following", "explained", "trades_different", "trades_left_out"), 0
) | {"universe": False}
"""The other figures of a comparison, which the card shows."""


def live_comparison(database: OwnDatabase, trades: int, differences: int = 0, account: str = "live") -> None:
    """A stored comparison of ``real`` with *trades* that match and *differences* without an explanation."""
    found = {"day": "2026-03-10", "symbol": "AAPL", "kind": "fill", "title": "another price", "text": "."}
    database.save_comparison(
        account=account,
        strategy="real",
        release_id="real-1",
        first_day="2026-03-02",
        last_day="2026-03-20",
        bars_day="2026-03-20",
        run_id="replay",
        counts=COUNTS | {"days": 15, "trades": trades},
        differences=[found | {"explained": False, "follows": None}] * differences,
    )
