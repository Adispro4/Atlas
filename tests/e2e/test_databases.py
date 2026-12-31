"""Every table of an account's databases is filled, in the files of that account only (dashboard plan, R92)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from src.execution.state import history
from tests.e2e.harness import signal


if TYPE_CHECKING:
    from tests.e2e.harness import Atlas, Harness

_CONFIGS = Path(__file__).resolve().parents[2] / "config"

STATE_TABLES = {
    "drift_sessions",
    "exchange_rates",
    "order_id_state",
    "outside_executions",
    "risk_events",
    "schema_version",
    "session_state",
    "strategy_positions",
    "strategy_state",
    "strategy_terms",
    "strategy_trades",
}
AUDIT_TABLES = {
    "currency_exposure",
    "order_audit",
    "portfolio_equity",
    "schema_version",
    "shutdown_snapshots",
    "strategy_equity",
    "strategy_signals",
    "strategy_transitions",
}
_DIFFERS = "only for a strategy that differs from its backtest, see test_drift_check.py"
NOT_FILLED_YET = {
    "drift_orders": _DIFFERS,
    "drift_prompts": _DIFFERS,
    "position_sizes": _DIFFERS,
    "size_changes": _DIFFERS,
    "signal_rankings": "the ranking of entries is not used in trading",
}


@pytest.mark.parametrize(
    ("file", "account", "state_db", "audit_db"),
    [
        ("config.yaml", "DU0000000", "live_state.sqlite", "audit.sqlite"),
        ("config_live.yaml.example", "U0000000", "live/live_state.sqlite", "live/audit.sqlite"),
    ],
    ids=["paper", "live"],
)
def test_a_day_with_a_restart_fills_every_table(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, file: str, account: str, state_db: str, audit_db: str
) -> None:
    """A signal, a refusal, a fill, a close, a restart and a trade made in TWS before it, with the simulated broker."""
    shipped = yaml.safe_load((_CONFIGS / file).read_text(encoding="utf-8"))
    harness.config["ibkr"] = shipped["ibkr"]
    harness.config["storage"] |= {name: shipped["storage"][name] for name in ("live_state_db", "audit_db", "log_dir")}
    harness.broker.account = account
    monkeypatch.setattr(history, "EQUITY_INTERVAL_SECONDS", 0.1)

    harness.add_strategy("trend", lambda _data: signal(10, stop=90, goal=120), weight=0.5)
    harness.add_strategy("dear", lambda _data: signal(10, stop=90, goal=120, price=103), symbol="MSFT", weight=0.5)
    for symbol in ("AAPL", "MSFT"):
        harness.broker.add_history(symbol, [100.0] * 60, date(2026, 12, 28))

    async def day(atlas: Atlas) -> None:
        await atlas.started()
        await atlas.until(lambda: len(harness.broker.sent) == 3, "the orders")
        harness.set_time("2026-12-29T09:30:00")
        harness.broker.open_market(AAPL=101.0, MSFT=100.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 10, "the entry")
        await atlas.settle()
        await atlas.stop()

    async def after_restart(atlas: Atlas) -> None:
        await atlas.started()
        assert atlas.held("trend", "AAPL") == 10
        harness.broker.trade("AAPL", 121.0)
        await atlas.until(lambda: atlas.held("trend", "AAPL") == 0, "the target")
        await atlas.settle()
        await atlas.stop()

    assert harness.run(day) == 0
    harness.broker.trade_outside("MSFT", 5, 100.0)
    assert harness.run(after_restart) == 0

    data = harness.folder / "data"
    files = {path for path in data.rglob("*.sqlite") if path.parent.name != "backups"}
    assert files == {data / state_db, data / audit_db}
    backups = set(data.rglob("backups/*"))
    assert backups
    assert all(path.parent.parent == (data / state_db).parent for path in backups)
    state, audit = _row_counts(data / state_db), _row_counts(data / audit_db)
    assert {name for name, count in state.items() if count} == STATE_TABLES
    assert {name for name, count in audit.items() if count} == AUDIT_TABLES
    assert {name for counts in (state, audit) for name, count in counts.items() if not count} <= set(NOT_FILLED_YET)


def _row_counts(database: Path) -> dict[str, int]:
    with closing(sqlite3.connect(database)) as connection:
        names = [name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {
            name: connection.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]  # noqa: S608 — names from the database
            for name in names
            if not name.startswith("sqlite_")
        }
