"""CLI tests for the research pipeline subcommand and sweep --full-pipeline alias.

Tests for Tasks 12.4 (Property 34) and 12.5 (CLI unit tests).
"""

from __future__ import annotations

import io
from unittest.mock import MagicMock, patch

import pytest

from src.backtest.pipeline import CandidateResult, PipelineResult


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_pipeline_result(**overrides: object) -> PipelineResult:
    """Build a valid PipelineResult for CLI testing."""
    kwargs: dict[str, object] = {
        "strategy_name": "test_strat",
        "pipeline_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "status": "approved",
        "started_at": "2026-01-01T00:00:00+00:00",
        "completed_at": "2026-01-01T00:00:05+00:00",
        "total_duration_seconds": 5.0,
        "top_n_used": 3,
        "summary": "approved: 2/3 candidates approved",
        "candidate_results": [
            CandidateResult(
                symbol="AAPL",
                rank=1,
                parameters={"fast_period": 10.0},
                status="approved",
                is_winner=True,
            ),
            CandidateResult(
                symbol="AAPL",
                rank=2,
                parameters={"fast_period": 15.0},
                status="discarded",
            ),
            CandidateResult(
                symbol="MSFT",
                rank=1,
                parameters={"fast_period": 20.0},
                status="approved",
            ),
        ],
        "winner_symbol": "AAPL",
        "winner_rank": 1,
    }
    kwargs.update(overrides)
    return PipelineResult(**kwargs)


# ---------------------------------------------------------------------------
# Task 12.4 — Property 34: CLI summary render completeness
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 34: CLI summary render completeness
class TestProperty34CLISummaryCompleteness:
    """The CLI summary contains the status, duration, and every candidate.

    **Validates: Requirements 14.8**
    """

    def test_property_34_summary_contains_status(self) -> None:
        from src.cli.shared import _print_pipeline_summary

        result = _make_pipeline_result()
        buf = io.StringIO()
        with patch("builtins.print", side_effect=lambda *a, **kw: buf.write(" ".join(str(x) for x in a) + "\n")):
            _print_pipeline_summary(result)
        output = buf.getvalue()

        assert "approved" in output

    def test_property_34_summary_contains_duration(self) -> None:
        from src.cli.shared import _print_pipeline_summary

        result = _make_pipeline_result()
        buf = io.StringIO()
        with patch("builtins.print", side_effect=lambda *a, **kw: buf.write(" ".join(str(x) for x in a) + "\n")):
            _print_pipeline_summary(result)
        output = buf.getvalue()

        assert "5.00" in output

    def test_property_34_summary_contains_every_candidate(self) -> None:
        from src.cli.shared import _print_pipeline_summary

        result = _make_pipeline_result()
        buf = io.StringIO()
        with patch("builtins.print", side_effect=lambda *a, **kw: buf.write(" ".join(str(x) for x in a) + "\n")):
            _print_pipeline_summary(result)
        output = buf.getvalue()

        # Every candidate's symbol and rank must appear.
        for c in result.candidate_results:
            assert c.symbol in output
            assert str(c.rank) in output

    def test_property_34_summary_contains_winner(self) -> None:
        from src.cli.shared import _print_pipeline_summary

        result = _make_pipeline_result()
        buf = io.StringIO()
        with patch("builtins.print", side_effect=lambda *a, **kw: buf.write(" ".join(str(x) for x in a) + "\n")):
            _print_pipeline_summary(result)
        output = buf.getvalue()

        assert "Winner" in output
        assert "AAPL" in output

    def test_property_34_summary_with_discard_reason(self) -> None:
        from src.cli.shared import _print_pipeline_summary

        result = _make_pipeline_result(status="discarded", discard_reason="zero_sharpe")
        buf = io.StringIO()
        with patch("builtins.print", side_effect=lambda *a, **kw: buf.write(" ".join(str(x) for x in a) + "\n")):
            _print_pipeline_summary(result)
        output = buf.getvalue()

        assert "zero_sharpe" in output

    def test_property_34_summary_with_error(self) -> None:
        from src.cli.shared import _print_pipeline_summary

        result = _make_pipeline_result(status="error", error_message="RuntimeError: boom")
        buf = io.StringIO()
        with patch("builtins.print", side_effect=lambda *a, **kw: buf.write(" ".join(str(x) for x in a) + "\n")):
            _print_pipeline_summary(result)
        output = buf.getvalue()

        assert "RuntimeError: boom" in output


# ---------------------------------------------------------------------------
# Task 12.5 — CLI unit tests
# ---------------------------------------------------------------------------


class TestPipelineArgParsing:
    """Pipeline subcommand argument parsing (Req 14.1, 14.2, 14.5, 14.6, 14.7)."""

    def test_pipeline_parser_accepts_strategy_and_symbols(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["pipeline", "--strategy", "my_sma", "--symbols", "AAPL,MSFT"])
        assert args.command == "pipeline"
        assert args.strategy == "my_sma"
        assert args.symbols == "AAPL,MSFT"

    def test_pipeline_parser_accepts_from_sweep(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["pipeline", "--from-sweep", "research/out.json"])
        assert args.command == "pipeline"
        assert args.from_sweep == "research/out.json"

    def test_pipeline_parser_forwards_top_n(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["pipeline", "--strategy", "s", "--symbols", "A", "--top-n", "3"])
        assert args.top_n == 3

    def test_pipeline_parser_forwards_skip_zipline(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["pipeline", "--strategy", "s", "--symbols", "A", "--skip-zipline"])
        assert args.skip_zipline is True

    def test_pipeline_parser_forwards_dry_run(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["pipeline", "--strategy", "s", "--symbols", "A", "--dry-run"])
        assert args.dry_run is True

    def test_pipeline_parser_forwards_source(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["pipeline", "--strategy", "s", "--symbols", "A", "--source", "agent"])
        assert args.source == "agent"

    def test_pipeline_parser_defaults(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["pipeline", "--strategy", "s", "--symbols", "A"])
        assert args.bar_size == "5 mins"
        assert args.sec_type == "STK"
        assert args.skip_zipline is False
        assert args.dry_run is False
        assert args.source == "manual"
        assert args.initial_capital == 100_000.0
        assert args.top_n is None
        assert args.from_sweep is None


class TestSweepFullPipelineAlias:
    """sweep --full-pipeline routes to the pipeline (Req 18.1, 18.2)."""

    def test_sweep_full_pipeline_flag_parsed(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(
            [
                "sweep",
                "--strategy",
                "my_sma",
                "--symbols",
                "AAPL",
                "--full-pipeline",
            ]
        )
        assert args.command == "sweep"
        assert args.full_pipeline is True
        assert args.verbose is False

    def test_sweep_verbose_and_full_pipeline_mutually_exclusive(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(
                [
                    "sweep",
                    "--strategy",
                    "my_sma",
                    "--symbols",
                    "AAPL",
                    "--verbose",
                    "--full-pipeline",
                ]
            )
        assert exc_info.value.code == 2


class TestCmdPipelineDispatch:
    """_cmd_pipeline enforces exactly-one-of and dispatches correctly."""

    def test_neither_strategy_nor_from_sweep_returns_1(self) -> None:
        from src.cli.research.commands import _build_parser, _cmd_pipeline

        parser = _build_parser()
        args = parser.parse_args(["pipeline"])
        config = MagicMock()
        result = _cmd_pipeline(args, config)
        assert result == 1

    def test_both_strategy_and_from_sweep_returns_1(self) -> None:
        from src.cli.research.commands import _build_parser, _cmd_pipeline

        parser = _build_parser()
        args = parser.parse_args(
            [
                "pipeline",
                "--strategy",
                "s",
                "--symbols",
                "A",
                "--from-sweep",
                "research/out.json",
            ]
        )
        config = MagicMock()
        result = _cmd_pipeline(args, config)
        assert result == 1
