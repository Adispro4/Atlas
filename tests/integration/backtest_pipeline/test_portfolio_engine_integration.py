"""Integration tests for the Zipline Portfolio Engine pipeline.

End-to-end verification: module import → strategy instantiation → validation →
DB schema → simulation (mocked Zipline) → metrics → persistence → read-back.

Requirement Trace: Req 12.1, 12.2, 12.3, 12.4, 12.5, 12.6
"""

from __future__ import annotations

import ast
import datetime
import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from src.backtest.zipline_portfolio_engine import (
    PortfolioSimResult,
    ZiplinePortfolioEngine,
    ZiplineSimOutput,
)
from src.core.errors import CapitalAllocationError


# ── Module Import & Isolation Tests ──────────────────────────────────────────


class TestModuleImportIsolation:
    """Verify module imports succeed without Zipline/vectorbt and respect boundaries.

    Requirement Trace: Req 12.2, 12.3, 12.5
    """

    def test_module_importable_without_zipline(self) -> None:
        """Importing the module does NOT require zipline to be installed."""
        # This test passes by virtue of the import at the top of this file succeeding.
        # If zipline were eagerly imported, this file would fail to load entirely.
        from src.backtest import zipline_portfolio_engine

        assert hasattr(zipline_portfolio_engine, "ZiplinePortfolioEngine")
        assert hasattr(zipline_portfolio_engine, "ZiplineAdapter")
        assert hasattr(zipline_portfolio_engine, "VectorbtPortfolioAdapter")

    def test_module_importable_without_vectorbt(self) -> None:
        """Importing the module does NOT require vectorbt to be installed."""
        from src.backtest import zipline_portfolio_engine

        assert hasattr(zipline_portfolio_engine, "VectorbtPortfolioAdapter")

    def test_no_imports_from_live_package(self) -> None:
        """Source file does NOT contain imports from src/live/."""
        source_path = Path("src/backtest/zipline_portfolio_engine.py")
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                assert not node.module.startswith("src.live"), (
                    f"Forbidden import from src.live: {node.module} at line {node.lineno}"
                )

    def test_no_imports_from_dashboard_package(self) -> None:
        """Source file does NOT contain imports from src/dashboard/."""
        source_path = Path("src/backtest/zipline_portfolio_engine.py")
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                assert not node.module.startswith("src.dashboard"), (
                    f"Forbidden import from src.dashboard: {node.module} at line {node.lineno}"
                )

    def test_no_imports_from_notifications_package(self) -> None:
        """Source file does NOT contain imports from src/notifications/."""
        source_path = Path("src/backtest/zipline_portfolio_engine.py")
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                assert not node.module.startswith("src.notifications"), (
                    f"Forbidden import from src.notifications: {node.module} at line {node.lineno}"
                )

    def test_no_print_statements_in_source(self) -> None:
        """Source file does NOT use print() — all output via logging."""
        source_path = Path("src/backtest/zipline_portfolio_engine.py")
        source = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name) and func.id == "print":
                    pytest.fail(f"Forbidden print() call at line {node.lineno}")

    def test_public_exports_from_backtest_package(self) -> None:
        """All three classes are importable from src.backtest package."""
        from src.backtest import VectorbtPortfolioAdapter, ZiplineAdapter, ZiplinePortfolioEngine

        assert ZiplinePortfolioEngine is not None
        assert ZiplineAdapter is not None
        assert VectorbtPortfolioAdapter is not None


# ── End-to-End Pipeline Tests ────────────────────────────────────────────────


class TestEndToEndPipeline:
    """End-to-end simulation pipeline with mocked Zipline internals.

    Requirement Trace: Req 12.1, 12.4, 12.6
    """

    def _make_strategy(self, name: str, timeframe: str = "5 mins") -> MagicMock:
        s = MagicMock()
        s.name = name
        s.timeframe = timeframe
        s.min_warmup_bars = 5
        s.parameters = {"fast": 10, "slow": 30}
        s.__class__ = type(name, (), {})
        return s

    def _make_engine(self, tmp_path: Path) -> tuple[ZiplinePortfolioEngine, Path]:
        """Create engine with real config pointing to tmp_path for DB."""
        bundle_dir = tmp_path / "bundles"
        bundle_dir.mkdir()
        # Create the Zipline-expected directory structure with assets.sqlite
        # so _validate_bundle finds the symbols.
        stk_bundle = bundle_dir / "data" / "ibkr_stk"
        stk_bundle.mkdir(parents=True)
        import sqlite3 as _sqlite3

        _conn = _sqlite3.connect(str(stk_bundle / "assets.sqlite"))
        _conn.execute("CREATE TABLE equities (sid INTEGER, symbol TEXT)")
        _conn.execute("INSERT INTO equities VALUES (0, 'AAPL')")
        _conn.execute("INSERT INTO equities VALUES (1, 'MSFT')")
        _conn.execute("INSERT INTO equities VALUES (2, 'SPY')")
        _conn.execute("INSERT INTO equities VALUES (3, 'GOOG')")
        _conn.execute("INSERT INTO equities VALUES (4, 'TSLA')")
        _conn.commit()
        _conn.close()

        db_path = tmp_path / "research" / "strategy_registry.sqlite"

        mock_config = MagicMock()
        mock_config.storage.strategy_registry_db = str(db_path)
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.oos_split_ratio = 0.3
        mock_config.backtest.transaction_costs = {}

        mock_store = MagicMock()
        mock_store.read.return_value = MagicMock()  # Non-None = has data

        mock_bundle = MagicMock()
        mock_bundle.check_compatibility.return_value = {
            "python_version": "3.12.7",
            "zipline_version": "3.0.0",
            "status": "pass",
        }
        mock_bundle._resolve_zipline_root.return_value = bundle_dir
        mock_bundle._base_bar_interval = "5 mins"

        engine = ZiplinePortfolioEngine(
            system_config=mock_config,
            parquet_store=mock_store,
            bundle_ingest=mock_bundle,
        )
        return engine, db_path

    def test_full_pipeline_two_strategies(self, tmp_path: Path) -> None:
        """Complete pipeline: 2 strategies → simulation → metrics → DB → result."""
        engine, db_path = self._make_engine(tmp_path)

        strat_a = self._make_strategy("alpha_strat")
        strat_b = self._make_strategy("beta_strat")

        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={
                "alpha_strat": np.linspace(60_000, 66_000, 100),
                "beta_strat": np.linspace(40_000, 42_000, 100),
            },
            per_strategy_close={
                "alpha_strat": np.linspace(100, 110, 100),
                "beta_strat": np.linspace(200, 210, 100),
            },
            signal_cache={"alpha_strat": [0] * 100, "beta_strat": [0] * 100},
            trade_records={"alpha_strat": np.array([]), "beta_strat": np.array([])},
            trade_pnls={"alpha_strat": np.array([100.0, 200.0]), "beta_strat": np.array([50.0])},
        )

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = None

            result = engine.run(
                strategies=[strat_a, strat_b],
                allocation_weights={"alpha_strat": 0.6, "beta_strat": 0.4},
                strategy_symbols={"alpha_strat": "AAPL", "beta_strat": "MSFT"},
                initial_capital=100_000.0,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2023, 1, 1),
            )

        # ── Verify result structure ──
        assert isinstance(result, PortfolioSimResult)
        assert "alpha_strat" in result.per_strategy_metrics
        assert "beta_strat" in result.per_strategy_metrics
        assert "alpha_strat" in result.per_strategy_equity_curves
        assert len(result.aggregate_metrics) > 0
        assert result.signal_cache == fake_sim_output.signal_cache

        # ── Verify DB rows written ──
        assert db_path.exists()
        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("SELECT strategy_name, status, metrics_json FROM strategies ORDER BY strategy_name;")
            rows = cursor.fetchall()

        assert len(rows) == 2
        assert rows[0][0] == "alpha_strat"
        assert rows[0][1] == "screened"
        assert rows[1][0] == "beta_strat"
        assert rows[1][1] == "screened"

        # Verify metrics_json is valid JSON with no NaN/Infinity literals.
        #
        # _serialize_structured_metrics() produces a structured JSON blob with
        # ``is_metrics``, ``oos_metrics``, ``data_start_date``,
        # ``data_end_date``, and ``bar_size`` top-level keys. The invariant
        # being guarded here is that NaN/Inf never reach the DB as bare JSON
        # literals — which are invalid JSON and would break every downstream
        # reader — so assert that, and type-check the numeric metrics
        # separately from the documented non-numeric fields.
        date_fields = {"data_start_date", "data_end_date"}
        for row in rows:
            raw: str = row[2]

            # Bare NaN/Infinity are what Python's json.dumps emits by default
            # and are rejected by strict JSON parsers.
            for bad_literal in ("NaN", "Infinity", "-Infinity"):
                assert bad_literal not in raw, f"metrics_json contains invalid JSON literal {bad_literal!r}: {raw}"

            parsed = json.loads(raw)
            assert isinstance(parsed, dict)

            for key in date_fields:
                assert key in parsed, f"metrics_json must record {key}"
                if parsed[key] is not None:
                    assert isinstance(parsed[key], str), f"{key} must be an ISO 8601 string or None"
                    # Must be parseable — accepts both a bare date
                    # ("2023-01-01") and a full timestamp with offset.
                    datetime.datetime.fromisoformat(parsed[key])

            for key, value in parsed.items():
                if key in date_fields or value is None:
                    continue
                if key in ("is_metrics", "oos_metrics"):
                    assert isinstance(value, dict), f"structured key {key!r} must be a dict, got {type(value).__name__}"
                    for mk, mv in value.items():
                        if mv is not None:
                            assert isinstance(mv, int | float), (
                                f"{key}.{mk!r} must be numeric or None, got {type(mv).__name__}"
                            )
                elif key == "bar_size":
                    assert isinstance(value, str), f"bar_size must be a string, got {type(value).__name__}"
                else:
                    assert isinstance(value, int | float), (
                        f"metric {key!r} must be numeric or None, got {type(value).__name__}"
                    )

    def test_db_schema_created_on_fresh_file(self, tmp_path: Path) -> None:
        """DB schema is created automatically on first run."""
        engine, db_path = self._make_engine(tmp_path)

        strat = self._make_strategy("schema_test")

        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"schema_test": np.linspace(100_000, 110_000, 50)},
            per_strategy_close={"schema_test": np.linspace(50, 55, 50)},
            signal_cache={"schema_test": [0] * 50},
            trade_records={"schema_test": np.array([])},
            trade_pnls={"schema_test": np.array([])},
        )

        assert not db_path.exists()

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = None

            engine.run(
                strategies=[strat],
                allocation_weights={"schema_test": 1.0},
                strategy_symbols={"schema_test": "GOOG"},
                initial_capital=100_000.0,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2022, 1, 1),
            )

        assert db_path.exists()

        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='strategies';")
            assert cursor.fetchone() is not None

    def test_insert_or_replace_overwrites_row(self, tmp_path: Path) -> None:
        """Running simulation twice for same strategy overwrites the DB row."""
        engine, db_path = self._make_engine(tmp_path)

        strat = self._make_strategy("overwrite_test")

        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"overwrite_test": np.linspace(100_000, 115_000, 50)},
            per_strategy_close={"overwrite_test": np.linspace(50, 57, 50)},
            signal_cache={"overwrite_test": [0] * 50},
            trade_records={"overwrite_test": np.array([])},
            trade_pnls={"overwrite_test": np.array([])},
        )

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = None

            # First run
            engine.run(
                strategies=[strat],
                allocation_weights={"overwrite_test": 1.0},
                strategy_symbols={"overwrite_test": "TSLA"},
                initial_capital=100_000.0,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2022, 1, 1),
            )

            # Second run (same strategy)
            engine.run(
                strategies=[strat],
                allocation_weights={"overwrite_test": 1.0},
                strategy_symbols={"overwrite_test": "TSLA"},
                initial_capital=100_000.0,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2022, 1, 1),
            )

        # Should have exactly 1 row (INSERT OR REPLACE)
        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM strategies WHERE strategy_name='overwrite_test';")
            assert cursor.fetchone()[0] == 1

    def test_validation_fails_fast_before_simulation(self, tmp_path: Path) -> None:
        """Validation errors are raised before any simulation or DB operations."""
        engine, db_path = self._make_engine(tmp_path)

        # Zero strategies → CapitalAllocationError before any sim
        with pytest.raises(CapitalAllocationError, match="Strategy count 0"):
            engine.run(
                strategies=[],
                allocation_weights={},
                strategy_symbols={},
                initial_capital=100_000.0,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2022, 1, 1),
            )

        # DB should NOT have been created (validation failed before step 6)
        assert not db_path.exists()

    def test_metrics_json_contains_expected_keys(self, tmp_path: Path) -> None:
        """Persisted metrics_json contains standard metric keys."""
        engine, db_path = self._make_engine(tmp_path)

        strat = self._make_strategy("metrics_check")

        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"metrics_check": np.linspace(100_000, 112_000, 100)},
            per_strategy_close={"metrics_check": np.linspace(50, 56, 100)},
            signal_cache={"metrics_check": [0] * 100},
            trade_records={"metrics_check": np.array([])},
            trade_pnls={"metrics_check": np.array([100.0, 200.0, -50.0])},
        )

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = None

            engine.run(
                strategies=[strat],
                allocation_weights={"metrics_check": 1.0},
                strategy_symbols={"metrics_check": "SPY"},
                initial_capital=100_000.0,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2023, 1, 1),
            )

        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("SELECT metrics_json FROM strategies WHERE strategy_name='metrics_check';")
            row = cursor.fetchone()

        metrics = json.loads(row[0])

        # Structured format: is_metrics and oos_metrics at top level
        assert "is_metrics" in metrics
        assert "oos_metrics" in metrics
        assert "bar_size" in metrics

        # Expected metric keys inside the sub-dicts (may be in IS, OOS, or both)
        expected_keys = {"sharpe", "sortino", "max_drawdown", "calmar", "total_return", "num_trades"}
        is_keys = set(metrics["is_metrics"].keys())
        oos_keys = set(metrics["oos_metrics"].keys())
        all_metric_keys = is_keys | oos_keys
        assert expected_keys.issubset(all_metric_keys)
