"""Unit tests for CLI --universe argument on download/update subcommands (Tasks 11.1-11.2).

Tests cover:
- _resolve_universe_symbols() with 'all' (empty config, multiple strategies)
- _resolve_universe_symbols() with a specific named strategy
- _resolve_universe_symbols() with nonexistent strategy → sys.exit(1)
- _resolve_universe_symbols() with non-BaseUniverseStrategy class → sys.exit(1)
- --universe and --symbols mutual exclusion in download subparser
- Default bar_size='1 day' when --universe specified on download
- _cmd_download() integration with --universe
- _cmd_update() integration with --universe (including manual mutual exclusion)
- Log messages for resolved symbol counts
"""

from __future__ import annotations

import argparse
import logging
from unittest.mock import MagicMock, patch

import pytest

from src.cli.research.commands import (
    _build_parser,
    _cmd_download,
    _cmd_update,
    _resolve_universe_symbols,
)
from src.strategy.base_universe import BaseUniverseStrategy


# Patch targets — load_strategy_class is imported at module level in data_commands.py
_CMDS_DATA = "src.cli.research.data_commands"

_DOMAIN = {"domain": "[SYSTEM.CLI]"}


# ── Fake strategy classes ────────────────────────────────────────────────────


class _FakeUniverseStrategyA(BaseUniverseStrategy):
    """Fake universe strategy returning AAPL, MSFT."""

    def __init__(self) -> None:
        self._symbols = ["AAPL", "MSFT"]
        super().__init__()

    @property
    def name(self) -> str:
        return "fake_universe_a"

    @property
    def universe_symbols(self) -> list[str]:
        return list(self._symbols)

    @property
    def rebalance_frequency(self) -> str:  # type: ignore[override]
        return "daily"

    @property
    def min_warmup_bars(self) -> int:
        return 5

    def generate_portfolio(self, universe_data: dict) -> dict:  # type: ignore[override]
        return {"positions": {}, "confidence": 0.5, "metadata": {}}

    def on_fill(self, fill_event: dict[str, object]) -> None:
        return None


class _FakeUniverseStrategyB(BaseUniverseStrategy):
    """Fake universe strategy returning MSFT, GOOG — overlaps A on MSFT."""

    def __init__(self) -> None:
        self._symbols = ["MSFT", "GOOG"]
        super().__init__()

    @property
    def name(self) -> str:
        return "fake_universe_b"

    @property
    def universe_symbols(self) -> list[str]:
        return list(self._symbols)

    @property
    def rebalance_frequency(self) -> str:  # type: ignore[override]
        return "weekly"

    @property
    def min_warmup_bars(self) -> int:
        return 10

    def generate_portfolio(self, universe_data: dict) -> dict:  # type: ignore[override]
        return {"positions": {}, "confidence": 0.5, "metadata": {}}

    def on_fill(self, fill_event: dict[str, object]) -> None:
        return None


class _FakeNonUniverseStrategy:
    """Not a BaseUniverseStrategy — for testing type check rejection."""

    @property
    def name(self) -> str:
        return "not_universe"


# ── Config helpers ───────────────────────────────────────────────────────────


def _make_config(universe_strategies: list[str] | None = None) -> MagicMock:
    """Build a minimal mock config with execution.universe_strategies."""
    config = MagicMock()
    config.execution.universe_strategies = universe_strategies or []
    config.storage.historical_data_path = "mock_data"
    config.storage.live_state_db = "mock_live_state.sqlite"
    config.storage.log_dir = "mock_logs"
    config.logging.level = "WARNING"
    config.logging.rotate_max_mb = 50
    config.logging.retention_days = 90
    return config


# ── _resolve_universe_symbols tests ──────────────────────────────────────────


class TestResolveUniverseSymbolsAll:
    """Tests for _resolve_universe_symbols('all', config)."""

    def test_empty_config_returns_empty_list(self, caplog: pytest.LogCaptureFixture) -> None:
        config = _make_config(universe_strategies=[])
        with caplog.at_level(logging.INFO):
            result = _resolve_universe_symbols("all", config)
        assert result == []
        assert "No universe strategies configured" in caplog.text

    def test_two_strategies_deduplicates_symbols(self) -> None:
        """AAPL+MSFT from A, MSFT+GOOG from B → deduplicated sorted union."""

        def _mock_loader(module_path: object) -> type:
            name = str(module_path)
            if "fake_universe_a" in name:
                return _FakeUniverseStrategyA
            if "fake_universe_b" in name:
                return _FakeUniverseStrategyB
            msg = f"Unexpected module: {module_path}"
            raise FileNotFoundError(msg)

        config = _make_config(universe_strategies=["fake_universe_a", "fake_universe_b"])
        with patch(f"{_CMDS_DATA}.load_strategy_class", side_effect=_mock_loader):
            result = _resolve_universe_symbols("all", config)
        assert result == ["AAPL", "GOOG", "MSFT"]

    def test_logs_symbol_count(self, caplog: pytest.LogCaptureFixture) -> None:
        config = _make_config(universe_strategies=["fake_universe_a"])
        with (
            caplog.at_level(logging.INFO),
            patch(f"{_CMDS_DATA}.load_strategy_class", return_value=_FakeUniverseStrategyA),
        ):
            result = _resolve_universe_symbols("all", config)
        assert result == ["AAPL", "MSFT"]
        assert "Resolved 2 unique symbols from 1 universe strategies" in caplog.text

    def test_load_failure_exits_1(self) -> None:
        config = _make_config(universe_strategies=["broken_strat"])
        with (
            patch(f"{_CMDS_DATA}.load_strategy_class", side_effect=FileNotFoundError("not found")),
            pytest.raises(SystemExit) as exc_info,
        ):
            _resolve_universe_symbols("all", config)
        assert exc_info.value.code == 1

    def test_non_universe_class_exits_1(self) -> None:
        config = _make_config(universe_strategies=["not_universe"])
        with (
            patch(f"{_CMDS_DATA}.load_strategy_class", return_value=_FakeNonUniverseStrategy),
            pytest.raises(SystemExit) as exc_info,
        ):
            _resolve_universe_symbols("all", config)
        assert exc_info.value.code == 1


class TestResolveUniverseSymbolsNamed:
    """Tests for _resolve_universe_symbols('<name>', config)."""

    def test_specific_strategy_returns_symbols(self) -> None:
        config = _make_config()
        with patch(f"{_CMDS_DATA}.load_strategy_class", return_value=_FakeUniverseStrategyA):
            result = _resolve_universe_symbols("fake_universe_a", config)
        assert result == ["AAPL", "MSFT"]

    def test_specific_strategy_logs_count(self, caplog: pytest.LogCaptureFixture) -> None:
        config = _make_config()
        with (
            caplog.at_level(logging.INFO),
            patch(f"{_CMDS_DATA}.load_strategy_class", return_value=_FakeUniverseStrategyB),
        ):
            result = _resolve_universe_symbols("fake_universe_b", config)
        assert result == ["GOOG", "MSFT"]
        assert "Resolved 2 symbols from universe strategy 'fake_universe_b'" in caplog.text

    def test_nonexistent_strategy_exits_1(self) -> None:
        config = _make_config()
        with (
            patch(f"{_CMDS_DATA}.load_strategy_class", side_effect=FileNotFoundError("not found")),
            pytest.raises(SystemExit) as exc_info,
        ):
            _resolve_universe_symbols("nonexistent", config)
        assert exc_info.value.code == 1

    def test_non_universe_class_exits_1(self) -> None:
        config = _make_config()
        with (
            patch(f"{_CMDS_DATA}.load_strategy_class", return_value=_FakeNonUniverseStrategy),
            pytest.raises(SystemExit) as exc_info,
        ):
            _resolve_universe_symbols("not_universe", config)
        assert exc_info.value.code == 1

    def test_import_error_exits_1(self) -> None:
        config = _make_config()
        with (
            patch(f"{_CMDS_DATA}.load_strategy_class", side_effect=ImportError("bad module")),
            pytest.raises(SystemExit) as exc_info,
        ):
            _resolve_universe_symbols("bad_module", config)
        assert exc_info.value.code == 1


# ── Parser tests ─────────────────────────────────────────────────────────────


class TestDownloadParserMutualExclusion:
    """--universe and --symbols are mutually exclusive in download subparser."""

    def test_both_flags_raises_system_exit(self) -> None:
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["download", "--symbols", "AAPL", "--universe", "all", "--start", "20240101"])

    def test_neither_flag_raises_system_exit(self) -> None:
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["download", "--start", "20240101"])

    def test_symbols_only_accepted(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["download", "--symbols", "AAPL,MSFT", "--start", "20240101"])
        assert args.symbols == "AAPL,MSFT"
        assert args.universe is None

    def test_universe_only_accepted(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["download", "--universe", "all", "--start", "20240101"])
        assert args.universe == "all"
        assert args.symbols is None

    def test_default_bar_size_with_universe(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["download", "--universe", "my_strat", "--start", "20240101"])
        assert args.bar_size == "1 day"

    def test_explicit_bar_size_preserved(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["download", "--universe", "my_strat", "--start", "20240101", "--bar-size", "5 mins"])
        assert args.bar_size == "5 mins"


class TestUpdateParserUniverse:
    """--universe argument on update subparser."""

    def test_universe_flag_parsed(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["update", "--universe", "all"])
        assert args.universe == "all"
        assert args.symbols is None

    def test_universe_default_none(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["update"])
        assert args.universe is None


# ── _cmd_download integration with --universe ────────────────────────────────


class TestCmdDownloadUniverse:
    """_cmd_download handles --universe by resolving symbols and passing to pipeline."""

    def test_universe_resolved_empty_returns_0(self, caplog: pytest.LogCaptureFixture) -> None:
        config = _make_config(universe_strategies=[])
        args = argparse.Namespace(
            command="download",
            config=None,
            symbols=None,
            universe="all",
            bar_size="1 day",
            start="20240101",
            end="20241231",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
        )
        with caplog.at_level(logging.INFO):
            result = _cmd_download(args, config)
        assert result == 0
        assert "No symbols resolved from --universe" in caplog.text

    def test_universe_resolved_feeds_into_pipeline(self) -> None:
        from datetime import UTC, datetime

        config = _make_config(universe_strategies=["fake_universe_a"])
        args = argparse.Namespace(
            command="download",
            config=None,
            symbols=None,
            universe="fake_universe_a",
            bar_size="1 day",
            start="20240101",
            end="20241231",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
        )
        mock_result = MagicMock()
        mock_result.total_contracts = 2
        mock_result.results = []

        start_dt = datetime(2024, 1, 1, tzinfo=UTC)
        end_dt = datetime(2024, 12, 31, tzinfo=UTC)

        with (
            patch(f"{_CMDS_DATA}.load_strategy_class", return_value=_FakeUniverseStrategyA),
            patch(f"{_CMDS_DATA}._warn_metadata_orphans", return_value=None),
            patch(f"{_CMDS_DATA}._validate_sec_type"),
            patch(f"{_CMDS_DATA}._validate_bar_size"),
            patch(f"{_CMDS_DATA}._parse_date", side_effect=[start_dt, end_dt]),
            patch("src.data.historical.download_service.StandaloneDownloadService") as mock_svc_cls,
        ):
            mock_svc_cls.validate_symbols.return_value = ["AAPL", "MSFT"]
            mock_svc_cls.return_value.run_batch.return_value = mock_result
            result = _cmd_download(args, config)
        assert result == 0
        # Verify args.symbols was set to the resolved list
        assert args.symbols == "AAPL,MSFT"


# ── _cmd_update integration with --universe ──────────────────────────────────


class TestCmdUpdateUniverse:
    """_cmd_update handles --universe with manual mutual exclusion."""

    def test_universe_and_symbols_mutual_exclusion(self) -> None:
        config = _make_config()
        args = argparse.Namespace(
            command="update",
            config=None,
            symbols="AAPL",
            universe="all",
            bar_size=None,
            sec_type=None,
        )
        with patch(f"{_CMDS_DATA}._warn_metadata_orphans", return_value=None):
            result = _cmd_update(args, config)
        assert result == 1

    def test_universe_resolved_empty_returns_0(self, caplog: pytest.LogCaptureFixture) -> None:
        config = _make_config(universe_strategies=[])
        args = argparse.Namespace(
            command="update",
            config=None,
            symbols=None,
            universe="all",
            bar_size=None,
            sec_type=None,
        )
        with (
            caplog.at_level(logging.INFO),
            patch(f"{_CMDS_DATA}._warn_metadata_orphans", return_value=None),
        ):
            result = _cmd_update(args, config)
        assert result == 0
        assert "No symbols resolved from --universe" in caplog.text

    def test_universe_sets_default_bar_size(self) -> None:
        """When --universe specified and --bar-size not set, defaults to '1 day'."""
        config = _make_config(universe_strategies=["fake_universe_a"])
        args = argparse.Namespace(
            command="update",
            config=None,
            symbols=None,
            universe="fake_universe_a",
            bar_size=None,
            sec_type=None,
        )
        with (
            patch(f"{_CMDS_DATA}.load_strategy_class", return_value=_FakeUniverseStrategyA),
            patch(f"{_CMDS_DATA}._warn_metadata_orphans", return_value=None),
            patch(f"{_CMDS_DATA}._load_and_filter_tracked_contracts", return_value=[]),
        ):
            _cmd_update(args, config)
        # After resolution, symbols should be set and bar_size defaulted
        assert args.symbols == "AAPL,MSFT"
        assert args.bar_size == "1 day"

    def test_universe_explicit_bar_size_preserved(self) -> None:
        """When --bar-size explicitly set, it is not overridden."""
        config = _make_config(universe_strategies=["fake_universe_b"])
        args = argparse.Namespace(
            command="update",
            config=None,
            symbols=None,
            universe="fake_universe_b",
            bar_size="5 mins",
            sec_type=None,
        )
        with (
            patch(f"{_CMDS_DATA}.load_strategy_class", return_value=_FakeUniverseStrategyB),
            patch(f"{_CMDS_DATA}._warn_metadata_orphans", return_value=None),
            patch(f"{_CMDS_DATA}._load_and_filter_tracked_contracts", return_value=[]),
        ):
            _cmd_update(args, config)
        assert args.bar_size == "5 mins"
