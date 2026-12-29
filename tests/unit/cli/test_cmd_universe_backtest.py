"""Unit tests for the universe-backtest CLI subcommand (Feature 8.1)."""

from __future__ import annotations

import argparse
import json
import sqlite3
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from src.cli.research.commands import _build_parser, _cmd_universe_backtest
from src.strategy.base_universe import BaseUniverseStrategy
from src.strategy.models import PortfolioTarget


if TYPE_CHECKING:
    from pathlib import Path

# Patch targets.  The CLI handler does local imports from validation_gate,
# so we patch at the source module.  ParquetStore is module-level in commands.py.
_CMDS_UNI = "src.cli.research.universe_commands"
_VG = "src.strategy.validation_gate"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config() -> MagicMock:
    config = MagicMock()
    config.storage.historical_data_path = "mock_data"
    config.storage.strategy_registry_db = "mock_registry.sqlite"
    config.storage.log_dir = "mock_logs"
    config.logging.level = "WARNING"
    config.logging.rotate_max_mb = 50
    config.logging.retention_days = 90
    config.backtest.default_slippage_bps = 2
    config.backtest.oos_split_ratio = 0.3
    config.backtest.universe_computation_timeout_sec = 120
    config.backtest.rebalance_fixed_cost_usd = 0.0
    config.backtest.transaction_costs = {}
    return config


def _make_args(**overrides: object) -> argparse.Namespace:
    defaults: dict[str, object] = {
        "command": "universe-backtest",
        "config": None,
        "strategy": "fake_strategy.py",
        "universe": "sp500",
        "bar_size": "1 day",
        "start": None,
        "end": None,
        "sec_type": "STK",
        "initial_capital": 100_000.0,
        "rebalance_cost": 0.0,
        "register": False,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


class _FakeUniverseStrategy(BaseUniverseStrategy):
    def __init__(self) -> None:
        self._symbols = ["AAPL", "MSFT"]
        super().__init__()

    @property
    def name(self) -> str:
        return "fake_universe"

    @property
    def universe_symbols(self) -> list[str]:
        return list(self._symbols)

    @property
    def rebalance_frequency(self) -> str:  # type: ignore[override]
        return "monthly"

    @property
    def min_warmup_bars(self) -> int:
        return 5

    def generate_portfolio(self, universe_data: dict) -> PortfolioTarget:  # type: ignore[override]
        return PortfolioTarget(positions={"AAPL": 0.3, "MSFT": 0.2}, confidence=0.7, metadata={})

    def on_fill(self, fill_event: dict[str, object]) -> None:
        return None


def _make_backtest_result() -> MagicMock:
    r = MagicMock()
    r.strategy_name = "fake_universe"
    r.universe_name = "sp500"
    r.is_metrics = {"sharpe": 1.5}
    r.oos_metrics = {"sharpe": 1.0}
    r.turnover_metrics = {
        "mean_turnover": 0.1,
        "annualized_turnover": 1.2,
        "total_trades": 20.0,
        "total_cost_usd": 50.0,
    }
    r.symbols_traded = 2
    r.rebalance_dates = ["2023-01-01", "2023-06-01"]
    r.per_rebalance_turnover = [0.1, 0.12]
    r.holdings_per_rebalance = [2, 2]
    r.timeout_exceeded_rebalances = 0
    r.equity_curve_is = [100000.0, 101000.0]
    r.equity_curve_oos = [101000.0, 102000.0]
    return r


def _patch_gates():
    """Context managers that mock the validation gates and return _FakeUniverseStrategy."""
    return (
        patch(f"{_VG}.load_strategy_class", return_value=_FakeUniverseStrategy),
        patch(f"{_VG}.validate_strategy_module", return_value=MagicMock(is_valid=True)),
        patch(f"{_VG}.verify_universe_strategy_determinism", return_value=True),
    )


# ---------------------------------------------------------------------------
# Parser tests
# ---------------------------------------------------------------------------


class TestUniverseBacktestParser:
    def test_subcommand_exists(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["universe-backtest", "--strategy", "x.py", "--universe", "sp500"])
        assert args.command == "universe-backtest"

    def test_strategy_required(self) -> None:
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["universe-backtest", "--universe", "sp500"])

    def test_universe_required(self) -> None:
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["universe-backtest", "--strategy", "x.py"])

    def test_default_values(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["universe-backtest", "--strategy", "x.py", "--universe", "sp500"])
        assert args.bar_size == "1 day"
        assert args.sec_type == "STK"
        assert args.initial_capital == 100_000.0
        assert args.rebalance_cost == 0.0
        assert args.register is False

    def test_all_arguments(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(
            [
                "universe-backtest",
                "--strategy",
                "s.py",
                "--universe",
                "u.yaml",
                "--bar-size",
                "1 day",
                "--start",
                "20230101",
                "--end",
                "20231231",
                "--sec-type",
                "FUT",
                "--initial-capital",
                "50000",
                "--rebalance-cost",
                "5.0",
                "--register",
            ]
        )
        assert args.initial_capital == 50_000.0
        assert args.register is True


# ---------------------------------------------------------------------------
# Error path tests
# ---------------------------------------------------------------------------


class TestUniverseBacktestErrors:
    def test_strategy_file_not_found(self) -> None:
        args = _make_args(strategy="/nonexistent/path.py")
        assert _cmd_universe_backtest(args, _make_config()) == 1

    def test_non_universe_strategy_rejected(self, tmp_path: Path) -> None:
        strategy_file = tmp_path / "single_strat.py"
        strategy_file.write_text(
            "from src.strategy.base import BaseStrategy\n"
            "from pydantic import BaseModel\n"
            "import pandas as pd\n\n"
            "class SingleStrat(BaseStrategy):\n"
            "    class Parameters(BaseModel):\n"
            "        fast: float = 10.0\n"
            "    @property\n"
            "    def name(self): return 'single_strat'\n"
            "    @property\n"
            "    def timeframe(self): return '5 mins'\n"
            "    @property\n"
            "    def min_warmup_bars(self): return 10\n"
            "    def generate_signals(self, data: pd.DataFrame) -> dict:\n"
            "        return {'signal': 0, 'confidence': 0.0, 'target_position_size': 0.0,\n"
            "                'metadata': {'stop_loss_price': 1.0, 'take_profit_price': 2.0}}\n"
            "    def on_fill(self, fill_event: dict) -> None: return None\n",
            encoding="utf-8",
        )
        args = _make_args(strategy=str(strategy_file))
        assert _cmd_universe_backtest(args, _make_config()) == 1

    def test_start_after_end_returns_1(self, tmp_path: Path) -> None:
        strategy_file = tmp_path / "stub.py"
        strategy_file.write_text("# placeholder", encoding="utf-8")
        universe_file = tmp_path / "uni.yaml"
        universe_file.write_text("symbols:\n  - AAPL\n  - MSFT\n", encoding="utf-8")
        args = _make_args(strategy=str(strategy_file), universe=str(universe_file), start="20240101", end="20230101")
        p1, p2, p3 = _patch_gates()
        with p1, p2, p3:
            assert _cmd_universe_backtest(args, _make_config()) == 1


# ---------------------------------------------------------------------------
# Happy path tests
# ---------------------------------------------------------------------------


class TestUniverseBacktestSuccess:
    def test_successful_run_returns_0(self, tmp_path: Path) -> None:
        strategy_file = tmp_path / "strat.py"
        strategy_file.write_text("# stub", encoding="utf-8")
        universe_file = tmp_path / "uni.yaml"
        universe_file.write_text("symbols:\n  - AAPL\n  - MSFT\n", encoding="utf-8")
        args = _make_args(strategy=str(strategy_file), universe=str(universe_file), start="20230101", end="20231231")
        p1, p2, p3 = _patch_gates()
        with (
            p1,
            p2,
            p3,
            patch(f"{_CMDS_UNI}.ParquetStore"),
            patch("src.backtest.universe_adapter.UniverseBacktestAdapter") as mock_cls,
            patch("src.backtest.metrics.MetricsCalculator"),
            patch("src.backtest.metrics.format_stats", return_value="stats"),
        ):
            mock_cls.return_value.run.return_value = _make_backtest_result()
            assert _cmd_universe_backtest(args, _make_config()) == 0

    def test_register_persists_to_db(self, tmp_path: Path) -> None:
        strategy_file = tmp_path / "strat.py"
        strategy_file.write_text("# stub source", encoding="utf-8")
        universe_file = tmp_path / "uni.yaml"
        universe_file.write_text("symbols:\n  - AAPL\n  - MSFT\n", encoding="utf-8")
        db_path = tmp_path / "registry.sqlite"
        config = _make_config()
        config.storage.strategy_registry_db = str(db_path)
        args = _make_args(
            strategy=str(strategy_file),
            universe=str(universe_file),
            start="20230101",
            end="20231231",
            register=True,
        )
        p1, p2, p3 = _patch_gates()
        with (
            p1,
            p2,
            p3,
            patch(f"{_CMDS_UNI}.ParquetStore"),
            patch("src.backtest.universe_adapter.UniverseBacktestAdapter") as mock_cls,
            patch("src.backtest.metrics.MetricsCalculator"),
            patch("src.backtest.metrics.format_stats", return_value="stats"),
        ):
            mock_cls.return_value.run.return_value = _make_backtest_result()
            exit_code = _cmd_universe_backtest(args, config)
        assert exit_code == 0

        conn = sqlite3.connect(str(db_path))
        row = conn.execute("SELECT strategy_name, strategy_type, metrics_json FROM strategies").fetchone()
        conn.close()
        assert row is not None
        assert row[0] == "fake_universe"
        assert row[1] == "universe"
        blob = json.loads(row[2])
        assert "universe_metrics" in blob
        assert blob["universe_name"] == "sp500"
