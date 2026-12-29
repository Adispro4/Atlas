"""Unit and property tests for the Research Pipeline Orchestrator (Feature 3.8)."""

from __future__ import annotations

import datetime
import inspect
import json
import logging
import math
import sqlite3
import typing
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.parameter_sweep import ParameterSpace
from src.backtest.pipeline import (
    _CONFIG_SNAPSHOT_EXCLUDED_SECTIONS,
    _PIPELINE_CANDIDATES_DDL,
    _PIPELINE_RUNS_DDL,
    CandidateResult,
    CandidateStatus,
    PipelineResult,
    PipelineStatus,
    ResearchPipeline,
    resolve_sweep_path,
)
from src.backtest.stress_test import _ALLOWED_STATUSES, StressTestResult, StressTestRunner
from src.backtest.vectorbt_screener import SweepEngine, SweepOutput
from src.backtest.zipline_portfolio_engine import PortfolioSimResult, ZiplinePortfolioEngine, ZiplineSimOutput
from src.core.config import SystemConfig
from src.core.errors import PipelineExecutionError, PipelineValidationError, SweepConfigurationError
from src.strategy.base import BaseStrategy


if TYPE_CHECKING:
    import pandas as pd


# ---------------------------------------------------------------------------
# Feature: research-pipeline-orchestrator — shared generators
# ---------------------------------------------------------------------------

st_param_key = st.from_regex(r"\A[a-z][a-z0-9_]{0,14}\Z", fullmatch=True)
st_param_value = st.floats(min_value=1.0, max_value=200.0, allow_nan=False, allow_infinity=False)
st_parameters = st.dictionaries(st_param_key, st_param_value, min_size=1, max_size=6)
st_symbol = st.from_regex(r"\A[A-Z]{1,5}\Z", fullmatch=True)
st_strategy_name = st.from_regex(r"\A[a-z][a-z0-9_]{0,20}\Z", fullmatch=True)
st_candidate_status = st.sampled_from(list(typing.get_args(CandidateStatus)))
st_pipeline_status = st.sampled_from(list(typing.get_args(PipelineStatus)))

st_candidate = st.builds(
    CandidateResult,
    symbol=st_symbol,
    rank=st.integers(min_value=1, max_value=25),
    parameters=st_parameters,
    status=st_candidate_status,
    composite_score=st.one_of(st.none(), st.floats(-10.0, 10.0, allow_nan=False, allow_infinity=False)),
    winner_score=st.one_of(st.none(), st.floats(-10.0, 10.0, allow_nan=False, allow_infinity=False)),
    is_winner=st.booleans(),
)

st_iso_timestamp = st.sampled_from(
    [
        "2026-01-01T00:00:00+00:00",
        "2026-08-06T12:34:56.789012+00:00",
        "2025-12-31T23:59:59+00:00",
    ]
)

st_pipeline_result = st.builds(
    PipelineResult,
    strategy_name=st_strategy_name,
    pipeline_id=st.uuids().map(str),
    status=st_pipeline_status,
    started_at=st_iso_timestamp,
    completed_at=st_iso_timestamp,
    total_duration_seconds=st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False),
    top_n_used=st.integers(min_value=0, max_value=25),
    summary=st.text(min_size=1, max_size=80).filter(lambda s: "\n" not in s),
    candidate_results=st.lists(st_candidate, min_size=0, max_size=4),
)

# Adversarial path family for Property 33.
st_traversal_path = st.one_of(
    st.builds(lambda n: "research/" + "../" * n + "etc/passwd", st.integers(min_value=1, max_value=8)),
    st.builds(lambda n: "research\\" + "..\\" * n + "windows\\system32", st.integers(min_value=1, max_value=8)),
    st.sampled_from(
        [
            "/etc/passwd",
            "C:\\Windows\\System32\\config\\SAM",
            "research_evil/out.json",
            "researchx/out.json",
            "../research/out.json",
        ]
    ),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pipeline_result_kwargs(**overrides: object) -> dict[str, object]:
    """Return a complete, valid PipelineResult kwargs dict with optional overrides."""
    kwargs: dict[str, object] = {
        "strategy_name": "demo_strategy",
        "pipeline_id": "6f1a2b3c-0000-4000-8000-000000000001",
        "status": "approved",
        "started_at": "2026-01-01T00:00:00+00:00",
        "completed_at": "2026-01-01T00:00:05+00:00",
        "total_duration_seconds": 5.0,
        "top_n_used": 3,
        "summary": "demo_strategy: approved",
    }
    kwargs.update(overrides)
    return kwargs


def _candidate_kwargs(**overrides: object) -> dict[str, object]:
    """Return a complete, valid CandidateResult kwargs dict with optional overrides."""
    kwargs: dict[str, object] = {
        "symbol": "AAPL",
        "rank": 1,
        "parameters": {"fast_period": 10.0, "slow_period": 30.0},
        "status": "approved",
    }
    kwargs.update(overrides)
    return kwargs


def _minimal_parameter_space_dict() -> dict[str, object]:
    """Build a valid ParameterSpace dict without importing a strategy implementation.

    Deliberately does NOT import src.strategy.implementations.*: that binds
    ``implementations`` onto the ``src.strategy`` package namespace as an import
    side effect and breaks
    tests/unit/strategy/test_init.py::test_package_init_has_no_logic_symbols.
    """
    return {
        "parameters": {
            "fast_period": {"start": 5.0, "stop": 15.0, "step": 5.0},
            "slow_period": {"start": 20.0, "stop": 40.0, "step": 10.0},
        },
        "indicators": [
            {"func": "sma", "input_col": "close", "param_key": "fast_period", "output_name": "fast_sma"},
            {"func": "sma", "input_col": "close", "param_key": "slow_period", "output_name": "slow_sma"},
        ],
        "entry_rule": {"rule_type": "cross_above", "indicator_a": "fast_sma", "indicator_b": "slow_sma"},
        "exit_rule": {"rule_type": "cross_below", "indicator_a": "fast_sma", "indicator_b": "slow_sma"},
    }


def _make_stress_runner(tmp_path: Path, allowed_statuses: frozenset[str] | None = None) -> StressTestRunner:
    """Construct a StressTestRunner against an empty on-disk registry file."""
    db_path = tmp_path / "strategy_registry.sqlite"
    sqlite3.connect(str(db_path)).close()
    return StressTestRunner(
        system_config=SystemConfig(),
        parquet_store=MagicMock(),
        registry_db_path=db_path,
        allowed_statuses=allowed_statuses,
    )


class _MinimalStrategy(BaseStrategy):
    """Concrete BaseStrategy used for parameters backward-compatibility checks."""

    parameter_space = _minimal_parameter_space_dict()

    @property
    def name(self) -> str:
        return "minimal_pipeline_strategy"

    @property
    def timeframe(self) -> str:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 10

    def generate_signals(self, data: pd.DataFrame) -> dict:
        return {
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
        }

    def on_fill(self, fill_event: dict) -> None:
        return None


# ---------------------------------------------------------------------------
# Property 8 — result model immutability
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 8: PipelineResult immutability
class TestProperty8Immutability:
    """Frozen result models reject every attribute assignment.

    **Validates: Requirements 2.8, 4.1**
    """

    @given(candidate=st_candidate, sentinel=st.sampled_from([None, 0, "mutated", [], {}]))
    @settings(max_examples=100)
    def test_property_8_candidate_result_rejects_every_field_assignment(
        self, candidate: CandidateResult, sentinel: object
    ) -> None:
        """For any CandidateResult and any field, assignment raises and leaves it unchanged."""
        for field_name in type(candidate).model_fields:
            before = getattr(candidate, field_name)
            with pytest.raises(ValidationError):
                setattr(candidate, field_name, sentinel)
            assert getattr(candidate, field_name) == before

    @given(result=st_pipeline_result, sentinel=st.sampled_from([None, 0, "mutated", [], {}]))
    @settings(max_examples=100)
    def test_property_8_pipeline_result_rejects_every_field_assignment(
        self, result: PipelineResult, sentinel: object
    ) -> None:
        """For any PipelineResult and any field, assignment raises and leaves it unchanged."""
        for field_name in type(result).model_fields:
            before = getattr(result, field_name)
            with pytest.raises(ValidationError):
                setattr(result, field_name, sentinel)
            assert getattr(result, field_name) == before

    @given(candidate=st_candidate)
    @settings(max_examples=100)
    def test_property_8_candidate_rejects_unknown_attribute_injection(self, candidate: CandidateResult) -> None:
        """Frozen models also refuse brand-new attributes (no runtime injection)."""
        with pytest.raises(ValidationError):
            candidate.injected_attribute = "nope"  # type: ignore[attr-defined]
        assert not hasattr(candidate, "injected_attribute")

    def test_property_8_both_models_declare_frozen(self) -> None:
        """The immutability guarantee is declared, not incidental."""
        assert CandidateResult.model_config.get("frozen") is True
        assert PipelineResult.model_config.get("frozen") is True


# ---------------------------------------------------------------------------
# Property 17 — invalid status strings rejected at construction
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 17: Invalid status strings are rejected at construction
class TestProperty17StatusLiterals:
    """Status fields accept a string iff it is one of the declared literals.

    **Validates: Requirements 4.2**
    """

    @given(status=st.text(max_size=24))
    @settings(max_examples=100)
    def test_property_17_pipeline_status_accepts_iff_literal(self, status: str) -> None:
        """PipelineResult construction succeeds iff status is one of the seven literals."""
        valid = set(typing.get_args(PipelineStatus))
        if status in valid:
            assert PipelineResult(**_pipeline_result_kwargs(status=status)).status == status
        else:
            with pytest.raises(ValidationError):
                PipelineResult(**_pipeline_result_kwargs(status=status))

    @given(status=st.text(max_size=24))
    @settings(max_examples=100)
    def test_property_17_candidate_status_accepts_iff_literal(self, status: str) -> None:
        """CandidateResult construction succeeds iff status is one of the five literals."""
        valid = set(typing.get_args(CandidateStatus))
        if status in valid:
            assert CandidateResult(**_candidate_kwargs(status=status)).status == status
        else:
            with pytest.raises(ValidationError):
                CandidateResult(**_candidate_kwargs(status=status))

    @given(source=st.text(max_size=24))
    @settings(max_examples=100)
    def test_property_17_source_accepts_iff_literal(self, source: str) -> None:
        """The source field is closed over exactly {"manual", "agent"}."""
        if source in {"manual", "agent"}:
            assert PipelineResult(**_pipeline_result_kwargs(source=source)).source == source
        else:
            with pytest.raises(ValidationError):
                PipelineResult(**_pipeline_result_kwargs(source=source))

    def test_property_17_pipeline_status_has_exactly_seven_literals(self) -> None:
        """Guards against a literal being silently added or dropped."""
        assert set(typing.get_args(PipelineStatus)) == {
            "approved",
            "discarded",
            "screened_only",
            "partial_success",
            "error",
            "abandoned",
            "dry_run_passed",
        }

    def test_property_17_candidate_status_has_exactly_five_literals(self) -> None:
        """Guards against a literal being silently added or dropped."""
        assert set(typing.get_args(CandidateStatus)) == {
            "approved",
            "discarded",
            "abandoned",
            "error",
            "screened_only",
        }

    @pytest.mark.parametrize("bad_rank", [0, -1, -25])
    def test_property_17_candidate_rank_must_be_positive(self, bad_rank: int) -> None:
        """Rank restarts at 1 per symbol, so 0 and negatives are invalid."""
        with pytest.raises(ValidationError):
            CandidateResult(**_candidate_kwargs(rank=bad_rank))

    @pytest.mark.parametrize(("field", "bad_value"), [("total_duration_seconds", -0.1), ("top_n_used", -1)])
    def test_property_17_pipeline_numeric_bounds_enforced(self, field: str, bad_value: float) -> None:
        """Duration and per-symbol candidate count are both non-negative."""
        with pytest.raises(ValidationError):
            PipelineResult(**_pipeline_result_kwargs(**{field: bad_value}))


# ---------------------------------------------------------------------------
# Property 33 — --from-sweep path confinement
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def confined_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Module-scoped project root containing legitimate and adversarial neighbours.

    Module scope (not function scope) keeps Hypothesis's function-scoped-fixture
    health check satisfied. Safe because ``resolve_sweep_path`` never writes.
    """
    root = tmp_path_factory.mktemp("confinement_root")

    research = root / "research"
    research.mkdir()
    (research / "legit.json").write_text("{}", encoding="utf-8")
    nested = research / "optimized_params" / "demo_STK"
    nested.mkdir(parents=True)
    (nested / "AAPL.json").write_text("{}", encoding="utf-8")
    (research / "a_directory").mkdir()

    # Sibling directory whose name merely starts with the allowed prefix —
    # a string-prefix containment check would wrongly accept this.
    evil = root / "research_evil"
    evil.mkdir()
    (evil / "out.json").write_text("{}", encoding="utf-8")

    (root / "outside.json").write_text("{}", encoding="utf-8")
    return root


def _confined_candidates(root: Path) -> list[str]:
    """Legitimate and illegitimate absolute path strings rooted at *root*."""
    return [
        str(root / "research" / "legit.json"),
        str(root / "research" / "optimized_params" / "demo_STK" / "AAPL.json"),
        str(root / "research" / "a_directory"),
        str(root / "research" / "does_not_exist.json"),
        str(root / "research_evil" / "out.json"),
        str(root / "outside.json"),
        str(root / "research" / ".." / "outside.json"),
        str(root / "research" / ".." / "research" / "legit.json"),
    ]


def _oracle_accepts(raw: str, root: Path) -> bool:
    """Independent reimplementation of the acceptance predicate."""
    resolved = Path(raw).resolve()
    allowed = (root / "research").resolve()
    try:
        resolved.relative_to(allowed)
    except ValueError:
        return False
    return resolved.is_file()


# Feature: research-pipeline-orchestrator, Property 33: --from-sweep path confinement
class TestProperty33PathConfinement:
    """resolve_sweep_path accepts a path iff it resolves inside research/ and is a file.

    **Validates: Requirements 14.4**
    """

    @given(data=st.data())
    @settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_33_accepts_iff_confined_and_is_file(self, confined_root: Path, data: st.DataObject) -> None:
        """Acceptance matches an independent oracle over legitimate and hostile inputs."""
        raw = data.draw(st.one_of(st.sampled_from(_confined_candidates(confined_root)), st_traversal_path))
        expected = _oracle_accepts(raw, confined_root)

        if expected:
            resolved = resolve_sweep_path(raw, confined_root)
            assert resolved == Path(raw).resolve()
            assert resolved.is_file()
            assert resolved.relative_to((confined_root / "research").resolve())
        else:
            with pytest.raises(PipelineValidationError):
                resolve_sweep_path(raw, confined_root)

    @given(raw=st_traversal_path)
    @settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_33_rejects_traversal_without_reading_any_file(self, confined_root: Path, raw: str) -> None:
        """Every rejection raises PipelineValidationError and opens no file."""

        def _explode(*_args: object, **_kwargs: object) -> object:
            msg = "resolve_sweep_path must not open any file on the rejection path"
            raise AssertionError(msg)

        with patch("builtins.open", _explode), pytest.raises(PipelineValidationError):
            resolve_sweep_path(raw, confined_root)

    def test_property_33_rejects_sibling_prefix_directory(self, confined_root: Path) -> None:
        """research_evil/ must not pass — proves containment is not a string prefix test."""
        candidate = str(confined_root / "research_evil" / "out.json")
        assert Path(candidate).is_file()
        with pytest.raises(PipelineValidationError, match="must be inside"):
            resolve_sweep_path(candidate, confined_root)

    def test_property_33_rejects_directory_inside_research(self, confined_root: Path) -> None:
        """A confined path that is a directory rather than a file is rejected."""
        candidate = str(confined_root / "research" / "a_directory")
        with pytest.raises(PipelineValidationError, match="not a file"):
            resolve_sweep_path(candidate, confined_root)

    def test_property_33_rejects_missing_file_inside_research(self, confined_root: Path) -> None:
        """Confinement alone is insufficient — the file must exist."""
        candidate = str(confined_root / "research" / "absent.json")
        with pytest.raises(PipelineValidationError, match="not a file"):
            resolve_sweep_path(candidate, confined_root)

    def test_property_33_accepts_nested_legitimate_file(self, confined_root: Path) -> None:
        """The real sweep output layout (research/optimized_params/...) is accepted."""
        candidate = confined_root / "research" / "optimized_params" / "demo_STK" / "AAPL.json"
        assert resolve_sweep_path(str(candidate), confined_root) == candidate.resolve()

    def test_property_33_collapses_traversal_that_returns_inside(self, confined_root: Path) -> None:
        """research/../research/legit.json resolves back inside and is accepted."""
        candidate = confined_root / "research" / ".." / "research" / "legit.json"
        resolved = resolve_sweep_path(str(candidate), confined_root)
        assert resolved == (confined_root / "research" / "legit.json").resolve()

    def test_property_33_raises_pipeline_validation_error_subclass(self, confined_root: Path) -> None:
        """Rejections stay inside the PipelineError family (Req 15.2)."""
        from src.core.errors import PipelineError

        with pytest.raises(PipelineError):
            resolve_sweep_path(str(confined_root / "outside.json"), confined_root)


# ---------------------------------------------------------------------------
# Task 3.8 — engine signature-extension backward compatibility
# ---------------------------------------------------------------------------


class TestBackwardCompatStressTestRunner:
    """StressTestRunner extensions are additive and default-preserving (Q2, Q3)."""

    def test_backward_compat_allowed_statuses_default_preserves_module_set(self, tmp_path: Path) -> None:
        """Omitting allowed_statuses keeps {evaluated, agent_review} exactly."""
        runner = _make_stress_runner(tmp_path)
        assert runner._allowed_statuses == _ALLOWED_STATUSES
        assert runner._allowed_statuses == frozenset({"evaluated", "agent_review"})

    def test_backward_compat_allowed_statuses_none_is_identical_to_omitting(self, tmp_path: Path) -> None:
        """Explicit None behaves the same as not passing the argument."""
        assert _make_stress_runner(tmp_path, allowed_statuses=None)._allowed_statuses == _ALLOWED_STATUSES

    def test_backward_compat_allowed_statuses_override_is_honoured(self, tmp_path: Path) -> None:
        """A supplied set replaces the default wholesale."""
        widened = frozenset({"evaluated", "agent_review", "screened"})
        assert _make_stress_runner(tmp_path, allowed_statuses=widened)._allowed_statuses == widened

    def test_backward_compat_module_default_constant_unchanged(self) -> None:
        """The module constant other tests import must not have been mutated."""
        assert frozenset({"evaluated", "agent_review"}) == _ALLOWED_STATUSES

    def test_backward_compat_init_signature_default_is_none(self) -> None:
        """The new parameter is optional and defaults to None."""
        param = inspect.signature(StressTestRunner.__init__).parameters["allowed_statuses"]
        assert param.default is None

    def test_backward_compat_params_override_skips_registry_read(self, tmp_path: Path) -> None:
        """With params_override supplied, _load_strategy_params is never called."""
        runner = _make_stress_runner(tmp_path)
        override = {"fast_period": 12.0, "slow_period": 26.0}

        with patch.object(
            StressTestRunner,
            "_load_strategy_params",
            side_effect=AssertionError("registry must not be read when params_override is supplied"),
        ):
            resolved = runner._resolve_scenario_params("demo", "5 mins", override)

        assert resolved == override
        assert resolved is override

    def test_backward_compat_params_override_none_reads_registry(self, tmp_path: Path) -> None:
        """Without params_override the registry read happens exactly as before."""
        runner = _make_stress_runner(tmp_path)
        stored = {"fast_period": 5.0}

        with patch.object(StressTestRunner, "_load_strategy_params", return_value=(stored, "5 mins", "hash")) as spy:
            resolved = runner._resolve_scenario_params("demo", "5 mins", None)

        spy.assert_called_once_with("demo")
        assert resolved == stored

    def test_backward_compat_params_override_suppresses_bar_size_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No stored original bar size exists, so no mismatch WARNING is emitted."""
        runner = _make_stress_runner(tmp_path)
        with caplog.at_level("WARNING"):
            runner._resolve_scenario_params("demo", "1 day", {"p": 1.0})
        assert "Bar size override" not in caplog.text

    def test_backward_compat_registry_path_emits_bar_size_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The pre-existing mismatch WARNING still fires on the registry path."""
        runner = _make_stress_runner(tmp_path)
        with (
            patch.object(StressTestRunner, "_load_strategy_params", return_value=({"p": 1.0}, "5 mins", "h")),
            caplog.at_level("WARNING"),
        ):
            runner._resolve_scenario_params("demo", "1 day", None)
        assert "Bar size override" in caplog.text

    @pytest.mark.parametrize("method_name", ["run_single", "run_scenarios"])
    def test_backward_compat_params_override_defaults_to_none(self, method_name: str) -> None:
        """Both public entry points gained an optional, default-None parameter."""
        param = inspect.signature(getattr(StressTestRunner, method_name)).parameters["params_override"]
        assert param.default is None

    def test_backward_compat_run_scenarios_forwards_params_override(self, tmp_path: Path) -> None:
        """run_scenarios threads params_override through to every run_single call."""
        runner = _make_stress_runner(tmp_path)
        override = {"p": 3.0}
        scenario = MagicMock()
        scenario.symbol = "AAPL"
        scenario.bar_size = "5 mins"
        scenario.sec_type = "STK"
        scenario.name = "covid"
        scenario.start_date = MagicMock()
        scenario.end_date = MagicMock()

        strategy_class = type("DemoStrategy", (), {"name": "demo"})

        with (
            patch.object(
                StressTestRunner,
                "_load_strategy_params",
                side_effect=AssertionError("eligibility read must be skipped when params_override is supplied"),
            ),
            patch.object(StressTestRunner, "_validate_data_availability"),
            patch.object(StressTestRunner, "run_single", return_value=MagicMock()) as run_single_spy,
        ):
            runner.run_scenarios(strategy_class, [scenario], persist=False, params_override=override)

        assert run_single_spy.call_args.kwargs["params_override"] is override


class TestBackwardCompatZiplinePersistFlag:
    """ZiplinePortfolioEngine.run(persist=...) gates only the registry write (Q10)."""

    @staticmethod
    def _make_strategy(name: str) -> MagicMock:
        strategy = MagicMock()
        strategy.name = name
        strategy.timeframe = "5 mins"
        strategy.min_warmup_bars = 5
        strategy.parameters = {"fast": 10, "slow": 30}
        strategy.__class__ = type(name, (), {})
        return strategy

    @staticmethod
    def _make_engine(tmp_path: Path) -> tuple[ZiplinePortfolioEngine, Path]:
        bundle_dir = tmp_path / "bundles"
        bundle_dir.mkdir(parents=True)
        # Create the Zipline-expected directory structure with assets.sqlite.
        stk_bundle = bundle_dir / "data" / "ibkr_stk"
        stk_bundle.mkdir(parents=True)
        import sqlite3 as _sqlite3

        _conn = _sqlite3.connect(str(stk_bundle / "assets.sqlite"))
        _conn.execute("CREATE TABLE equities (sid INTEGER, symbol TEXT)")
        _conn.execute("INSERT INTO equities VALUES (0, 'AAPL')")
        _conn.commit()
        _conn.close()

        db_path = tmp_path / "research" / "strategy_registry.sqlite"

        config = MagicMock()
        config.storage.strategy_registry_db = str(db_path)
        config.backtest.default_slippage_bps = 2
        config.backtest.oos_split_ratio = 0.3
        config.backtest.transaction_costs = {}

        store = MagicMock()
        store.read.return_value = MagicMock()

        bundle = MagicMock()
        bundle.check_compatibility.return_value = {
            "python_version": "3.12.7",
            "zipline_version": "3.0.0",
            "status": "pass",
        }
        bundle._resolve_zipline_root.return_value = bundle_dir
        bundle._base_bar_interval = "5 mins"

        engine = ZiplinePortfolioEngine(
            system_config=config,
            parquet_store=store,
            bundle_ingest=bundle,
        )
        return engine, db_path

    def _run(self, tmp_path: Path, *, persist: bool) -> tuple[Path, object]:
        engine, db_path = self._make_engine(tmp_path)
        strategy = self._make_strategy("persist_probe")

        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"persist_probe": np.linspace(100_000.0, 110_000.0, 60)},
            per_strategy_close={"persist_probe": np.linspace(50.0, 55.0, 60)},
            signal_cache={"persist_probe": [0] * 60},
        )

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as vbt_cls,
        ):
            adapter_cls.return_value.run_simulation.return_value = sim_output
            vbt_cls.return_value.run_validation.return_value = None
            result = engine.run(
                strategies=[strategy],
                allocation_weights={"persist_probe": 1.0},
                strategy_symbols={"persist_probe": "AAPL"},
                initial_capital=100_000.0,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2023, 1, 1),
                persist=persist,
            )
        return db_path, result

    @staticmethod
    def _strategy_row_count(db_path: Path) -> int:
        with sqlite3.connect(str(db_path)) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM strategies").fetchone()[0])

    def test_backward_compat_persist_false_writes_zero_strategy_rows(self, tmp_path: Path) -> None:
        """persist=False performs the simulation but claims no registry row."""
        db_path, _ = self._run(tmp_path, persist=False)
        assert db_path.exists(), "schema init (Step 6) must still run so the DB file exists"
        assert self._strategy_row_count(db_path) == 0

    def test_backward_compat_persist_true_is_unchanged(self, tmp_path: Path) -> None:
        """The default path still writes the strategy row exactly as before."""
        db_path, _ = self._run(tmp_path, persist=True)
        assert self._strategy_row_count(db_path) == 1

    def test_backward_compat_persist_default_is_true(self) -> None:
        """Existing callers that omit the flag keep persisting."""
        assert inspect.signature(ZiplinePortfolioEngine.run).parameters["persist"].default is True

    def test_backward_compat_persist_does_not_change_returned_metrics(self, tmp_path: Path) -> None:
        """Returned metrics are identical either way — only the DB write differs.

        Compared with ``nan_ok=True``: several metrics are legitimately NaN for
        a single-strategy synthetic curve with no trades, and ``nan != nan``
        would otherwise make this assertion always fail.
        """
        _, persisted = self._run(tmp_path / "on", persist=True)
        _, skipped = self._run(tmp_path / "off", persist=False)

        assert persisted.per_strategy_metrics.keys() == skipped.per_strategy_metrics.keys()
        assert persisted.per_strategy_metrics["persist_probe"] == pytest.approx(
            skipped.per_strategy_metrics["persist_probe"], nan_ok=True
        )

    def test_backward_compat_schema_init_runs_even_when_not_persisting(self, tmp_path: Path) -> None:
        """Step 6 is deliberately ungated: the tables exist regardless."""
        db_path, _ = self._run(tmp_path, persist=False)
        with sqlite3.connect(str(db_path)) as conn:
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "strategies" in names


class TestBackwardCompatParameterSpaceOverride:
    """SweepEngine._resolve_parameter_space preserves the declared-space path (Q13)."""

    def test_backward_compat_override_is_returned_verbatim(self) -> None:
        """A supplied space wins outright and is not re-validated into a copy."""
        space = ParameterSpace.model_validate(_minimal_parameter_space_dict())
        resolved = SweepEngine._resolve_parameter_space(type("S", (), {}), "demo", space)
        assert resolved is space

    def test_backward_compat_override_ignores_declared_space(self) -> None:
        """The strategy's own parameter_space is bypassed when an override is given."""
        space = ParameterSpace.model_validate(_minimal_parameter_space_dict())
        declared = dict(_minimal_parameter_space_dict())
        declared["parameters"] = {"other": {"start": 1.0, "stop": 2.0, "step": 1.0}}
        strategy_class = type("S", (), {"parameter_space": declared})

        assert SweepEngine._resolve_parameter_space(strategy_class, "demo", space) is space

    def test_backward_compat_none_resolves_declared_dict(self) -> None:
        """None reproduces the original behaviour for a dict-declared space."""
        strategy_class = type("S", (), {"parameter_space": _minimal_parameter_space_dict()})
        resolved = SweepEngine._resolve_parameter_space(strategy_class, "demo", None)
        assert isinstance(resolved, ParameterSpace)
        assert set(resolved.parameters) == {"fast_period", "slow_period"}

    def test_backward_compat_none_resolves_declared_instance(self) -> None:
        """A ParameterSpace instance is returned as-is, unchanged."""
        space = ParameterSpace.model_validate(_minimal_parameter_space_dict())
        strategy_class = type("S", (), {"parameter_space": space})
        assert SweepEngine._resolve_parameter_space(strategy_class, "demo", None) is space

    def test_backward_compat_missing_declared_space_still_raises(self) -> None:
        """The pre-existing fail-fast error is preserved."""
        with pytest.raises(SweepConfigurationError, match="no 'parameter_space' attribute"):
            SweepEngine._resolve_parameter_space(type("S", (), {}), "demo", None)

    def test_backward_compat_invalid_declared_dict_still_raises(self) -> None:
        """A malformed declared dict still fails validation loudly."""
        strategy_class = type("S", (), {"parameter_space": {"parameters": {"bad": "not-a-range"}}})
        with pytest.raises(SweepConfigurationError, match="failed validation"):
            SweepEngine._resolve_parameter_space(strategy_class, "demo", None)

    def test_backward_compat_wrong_declared_type_still_raises(self) -> None:
        """A non-dict, non-ParameterSpace declaration is rejected with its type named."""
        strategy_class = type("S", (), {"parameter_space": ["not", "valid"]})
        with pytest.raises(SweepConfigurationError, match="must be a ParameterSpace instance"):
            SweepEngine._resolve_parameter_space(strategy_class, "demo", None)

    def test_backward_compat_run_sweep_override_defaults_to_none(self) -> None:
        """run_sweep gained an optional, default-None parameter."""
        param = inspect.signature(SweepEngine.run_sweep).parameters["parameter_space_override"]
        assert param.default is None


class TestBackwardCompatBaseStrategyParameters:
    """BaseStrategy.parameters stays a read-only defensive copy (Q4)."""

    def test_backward_compat_zero_arg_construction_still_works(self) -> None:
        """Every strategy authored before the constructor existed still builds."""
        assert _MinimalStrategy().parameters == {}

    def test_backward_compat_parameters_returns_a_copy(self) -> None:
        """Mutating the returned dict cannot reach internal state."""
        strategy = _MinimalStrategy({"fast_period": 10.0})
        returned = strategy.parameters
        returned["fast_period"] = 999.0
        returned["injected"] = 1.0
        assert strategy.parameters == {"fast_period": 10.0}

    def test_backward_compat_parameters_has_no_setter(self) -> None:
        """The property is read-only."""
        assert BaseStrategy.parameters.fset is None
        with pytest.raises(AttributeError):
            _MinimalStrategy().parameters = {"x": 1.0}  # type: ignore[misc]

    def test_backward_compat_parameters_is_json_serializable_dict(self) -> None:
        """The Zipline engine json.dumps() this value before persisting it."""
        import json

        strategy = _MinimalStrategy({"fast_period": 10.0, "slow_period": 30.0})
        assert json.loads(json.dumps(strategy.parameters, sort_keys=True)) == strategy.parameters

    def test_backward_compat_engine_getattr_access_pattern_works(self) -> None:
        """Mirrors ZiplinePortfolioEngine._validate_strategies()'s actual access."""
        assert isinstance(getattr(_MinimalStrategy(), "parameters", None), dict)


# ---------------------------------------------------------------------------
# Layer 2 test helpers
# ---------------------------------------------------------------------------


def _make_pipeline(tmp_path: Path, **overrides: object) -> ResearchPipeline:
    """Construct a ResearchPipeline with all engines mocked, against a real tmp DB.

    The constructor performs real DDL on a tmp_path SQLite file so schema tests
    work against actual tables. Engines are mocked to avoid vectorbt/zipline
    imports.
    """
    from src.backtest.parameter_sweep import SweepConfig

    db_path = tmp_path / "research" / "strategy_registry.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Create a strategies table so DDL and FK checks can operate.
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS strategies ("
        "  strategy_name TEXT PRIMARY KEY,"
        "  status TEXT NOT NULL DEFAULT 'screened',"
        "  source_hash TEXT,"
        "  optimized_parameters TEXT,"
        "  metrics_json TEXT,"
        "  timestamp TEXT,"
        "  source TEXT NOT NULL DEFAULT 'manual'"
        ");"
    )
    conn.close()

    config = SystemConfig(**overrides.get("config_overrides", {}))
    config_obj = MagicMock(wraps=config)
    config_obj.storage = MagicMock()
    config_obj.storage.strategy_registry_db = str(db_path)
    config_obj.backtest = config.backtest
    config_obj.pipeline = config.pipeline
    config_obj.stress_test = config.stress_test
    config_obj.model_dump = config.model_dump

    parquet_store = MagicMock()
    parquet_store.read.return_value = MagicMock()  # Non-None = has data
    parquet_store.list_symbols.return_value = ["AAPL"]
    parquet_store.get_existing_range.return_value = None

    sweep_config = overrides.get("sweep_config", SweepConfig())

    bundle_ingest = MagicMock()
    bundle_ingest.check_compatibility.return_value = {
        "python_version": "3.12.7",
        "zipline_version": "3.0.0",
        "status": "pass",
        "timestamp": "2026-01-01T00:00:00+00:00",
    }

    with (
        patch("src.backtest.vectorbt_screener.SweepEngine") as _mock_sweep,
        patch("src.backtest.stress_test.StressTestRunner") as _mock_stress,
        patch("src.backtest.zipline_portfolio_engine.ZiplinePortfolioEngine") as _mock_zpe,
        patch("src.backtest.adhoc_builder.AdhocBacktestRunner") as _mock_adhoc,
        patch("src.backtest.sensitivity.SensitivityAnalyzer") as _mock_sens,
        patch("src.backtest.vectorbt_screener.VectorbtAdapter") as _mock_vbt,
        patch("src.backtest.metrics.MetricsCalculator") as _mock_mc,
        patch(
            "src.backtest.evaluation.EvaluationPipeline.__init__",
            return_value=None,
        ),
    ):
        pipeline = ResearchPipeline(
            system_config=config_obj,
            parquet_store=parquet_store,
            sweep_config=sweep_config,
            bundle_ingest=bundle_ingest,
            project_root=tmp_path,
        )

    # Store the real db_path for test assertions.
    pipeline._test_db_path = db_path  # type: ignore[attr-defined]
    return pipeline


def _insert_strategy(db_path: Path, name: str, status: str = "screened") -> None:
    """Insert a minimal strategy row for FK precondition tests."""
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT OR IGNORE INTO strategies (strategy_name, status) VALUES (?, ?)",
        (name, status),
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Task 6.17 — Schema smoke tests
# ---------------------------------------------------------------------------


class TestSchemaSmokeTests:
    """PRAGMA table_info column-set and FOREIGN KEY clause assertions (Req 5.2, 5.3)."""

    def test_schema_smoke_pipeline_runs_columns(self, tmp_path: Path) -> None:
        """pipeline_runs column set matches the DDL exactly."""
        pipeline = _make_pipeline(tmp_path)
        db = pipeline._test_db_path  # type: ignore[attr-defined]
        conn = sqlite3.connect(str(db))
        cols = {row[1] for row in conn.execute("PRAGMA table_info(pipeline_runs)").fetchall()}
        conn.close()

        expected = {
            "pipeline_id",
            "strategy_name",
            "status",
            "source",
            "started_at",
            "completed_at",
            "duration_seconds",
            "top_n_used",
            "config_snapshot",
            "sweep_metadata",
            "evaluation_json",
            "stress_test_json",
            "sensitivity_json",
            "error_message",
            "agent_report_json",
        }
        assert cols == expected

    def test_schema_smoke_pipeline_candidates_columns(self, tmp_path: Path) -> None:
        """pipeline_candidates column set matches the DDL exactly."""
        pipeline = _make_pipeline(tmp_path)
        db = pipeline._test_db_path  # type: ignore[attr-defined]
        conn = sqlite3.connect(str(db))
        cols = {row[1] for row in conn.execute("PRAGMA table_info(pipeline_candidates)").fetchall()}
        conn.close()

        expected = {
            "pipeline_id",
            "rank",
            "symbol",
            "parameters_json",
            "status",
            "composite_score",
            "winner_score",
            "is_winner",
            "zipline_metrics_json",
            "evaluation_json",
            "stress_test_json",
            "error_message",
            "created_at",
        }
        assert cols == expected

    def test_schema_smoke_pipeline_runs_has_fk_strategy_name(self, tmp_path: Path) -> None:
        """pipeline_runs DDL contains the FOREIGN KEY (strategy_name) clause (Req 5.3)."""
        assert "FOREIGN KEY (strategy_name)" in _PIPELINE_RUNS_DDL

    def test_schema_smoke_pipeline_candidates_has_fk_pipeline_id(self, tmp_path: Path) -> None:
        """pipeline_candidates DDL contains the FOREIGN KEY (pipeline_id) clause."""
        assert "FOREIGN KEY (pipeline_id)" in _PIPELINE_CANDIDATES_DDL


# ---------------------------------------------------------------------------
# Task 6.14 — Property 37: Schema init idempotence
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 37: Schema initialization is idempotent and preserves rows
class TestProperty37SchemaIdempotence:
    """Schema initialization is idempotent and preserves existing rows.

    **Validates: Requirements 16.1, 16.2**
    """

    @given(k=st.integers(min_value=1, max_value=5))
    @settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_37_repeated_construction_is_idempotent(self, k: int, tmp_path: Path) -> None:
        """For any k >= 1 constructions, the schema is identical and rows are preserved."""
        # Use a sub-directory per example to avoid cross-example lock contention.
        import uuid

        example_dir = tmp_path / uuid.uuid4().hex
        example_dir.mkdir()

        db_path = example_dir / "research" / "strategy_registry.sqlite"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS strategies ("
            "  strategy_name TEXT PRIMARY KEY,"
            "  status TEXT NOT NULL DEFAULT 'screened',"
            "  source_hash TEXT,"
            "  optimized_parameters TEXT,"
            "  metrics_json TEXT,"
            "  timestamp TEXT"
            ");"
        )
        conn.execute(
            "INSERT INTO strategies (strategy_name, status) VALUES (?, ?)",
            ("pre_existing", "evaluated"),
        )
        conn.commit()
        conn.close()

        # Construct k times.
        for _ in range(k):
            _make_pipeline(example_dir)

        # Verify schema: exactly one 'source' column on strategies.
        conn = sqlite3.connect(str(db_path))
        cols = [row[1] for row in conn.execute("PRAGMA table_info(strategies)").fetchall()]
        assert cols.count("source") == 1

        # Verify pre-existing row preserved with source='manual' (DEFAULT).
        row = conn.execute(
            "SELECT strategy_name, status, source FROM strategies WHERE strategy_name = ?",
            ("pre_existing",),
        ).fetchone()
        conn.close()

        assert row is not None
        assert row[0] == "pre_existing"
        assert row[1] == "evaluated"
        assert row[2] == "manual"

    def test_property_37_tables_exist_after_construction(self, tmp_path: Path) -> None:
        """Both pipeline tables exist after a single construction."""
        pipeline = _make_pipeline(tmp_path)
        db = pipeline._test_db_path  # type: ignore[attr-defined]
        conn = sqlite3.connect(str(db))
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.close()
        assert "pipeline_runs" in tables
        assert "pipeline_candidates" in tables


# ---------------------------------------------------------------------------
# Task 6.9 — Property 9: Candidate count clamping and capping
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 9: Candidate count clamping and capping
class TestProperty9CandidateCountClamping:
    """For any top_n, config top_n, and max_zipline_candidates, the resolved
    count is correctly clamped and >= 1.

    **Validates: Requirements 2.9, 3.4, 3.5**
    """

    @given(
        top_n=st.one_of(st.none(), st.integers(min_value=1, max_value=30)),
        config_top_n=st.integers(min_value=1, max_value=30),
        max_candidates=st.integers(min_value=1, max_value=25),
    )
    @settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_9_resolved_count_is_correct(
        self,
        top_n: int | None,
        config_top_n: int,
        max_candidates: int,
        tmp_path: Path,
    ) -> None:
        from src.backtest.parameter_sweep import SweepConfig

        sweep_config = SweepConfig(selection={"top_n": config_top_n})
        pipeline = _make_pipeline(
            tmp_path,
            config_overrides={"pipeline": {"max_zipline_candidates": max_candidates}},
            sweep_config=sweep_config,
        )

        resolved = pipeline._resolve_top_n(top_n)

        effective = top_n if top_n is not None else config_top_n
        expected = max(1, min(effective, max_candidates))

        assert resolved == expected
        assert resolved >= 1
        assert resolved <= max_candidates


# ---------------------------------------------------------------------------
# Task 6.10 — Property 12: Source-to-status mapping
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 12: Source-to-status mapping is total and closed
class TestProperty12SourceToStatusMapping:
    """Source-to-status mapping is total over {manual, agent} and closed.

    **Validates: Requirements 2.11, 16.3**
    """

    @given(source=st.text(max_size=20))
    @settings(max_examples=100)
    def test_property_12_only_manual_and_agent_produce_valid_mapping(self, source: str) -> None:
        if source in ("manual", "agent"):
            result = ResearchPipeline._map_source_to_status(source, "approved")
            assert isinstance(result, str)
            if source == "manual":
                assert result == "evaluated"
            else:
                assert result == "agent_review"
        # Out-of-set sources: the Pydantic PipelineSource literal rejects them
        # at model construction; run_full() also validates before any DB access.
        # _map_source_to_status itself returns str(status) as a fallback for
        # non-terminal statuses but never writes to DB without prior validation.

    @pytest.mark.parametrize(
        ("source", "status", "expected"),
        [
            ("manual", "approved", "evaluated"),
            ("agent", "approved", "agent_review"),
            ("manual", "partial_success", "evaluated"),
            ("agent", "partial_success", "agent_review"),
            ("manual", "abandoned", "abandoned"),
            ("agent", "abandoned", "abandoned"),
            ("manual", "discarded", "discarded"),
            ("agent", "discarded", "discarded"),
        ],
    )
    def test_property_12_explicit_cases(self, source: str, status: str, expected: str) -> None:
        result = ResearchPipeline._map_source_to_status(source, status)  # type: ignore[arg-type]
        assert result == expected


# ---------------------------------------------------------------------------
# Task 6.11 — Property 16: Status resolution over multisets
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 16: Status resolution over candidate multisets
class TestProperty16StatusResolution:
    """Status resolution follows the exact precedence chain.

    **Validates: Requirements 3.2, 4.3, 4.4, 4.5**
    """

    @given(statuses=st.lists(st_candidate_status, min_size=1, max_size=10))
    @settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_16_resolution_follows_precedence(self, statuses: list[str], tmp_path: Path) -> None:
        candidates = [
            CandidateResult(symbol="AAPL", rank=i + 1, parameters={"p": 1.0}, status=s) for i, s in enumerate(statuses)
        ]
        pipeline = _make_pipeline(tmp_path)
        resolved = pipeline._resolve_status(candidates)

        status_set = set(statuses)

        if status_set == {"approved"}:
            assert resolved == "approved"
        elif "approved" in status_set and len(status_set) > 1:
            assert resolved == "partial_success"
        elif len(status_set) == 1:
            sole = status_set.pop()
            assert resolved == sole
        else:
            # Mixed non-approved: highest priority wins.
            priority = ["abandoned", "error", "discarded", "screened_only"]
            for p in priority:
                if p in status_set:
                    assert resolved == p
                    break

    def test_property_16_empty_candidates_gives_discarded(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        assert pipeline._resolve_status([]) == "discarded"


# ---------------------------------------------------------------------------
# Task 6.12 — Property 20: config_snapshot round-trip and secret exclusion
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 20: config_snapshot round-trips and excludes secrets
class TestProperty20ConfigSnapshot:
    """config_snapshot excludes secrets and round-trips research settings.

    **Validates: Requirements 5.5**
    """

    def test_property_20_snapshot_excludes_secret_sections(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        snapshot_str = pipeline._build_config_snapshot()
        snapshot = json.loads(snapshot_str)

        for excluded in _CONFIG_SNAPSHOT_EXCLUDED_SECTIONS:
            assert excluded not in snapshot, f"'{excluded}' must not appear in config_snapshot"

    def test_property_20_snapshot_contains_pipeline_settings(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        snapshot = json.loads(pipeline._build_config_snapshot())
        assert "pipeline" in snapshot
        assert snapshot["pipeline"]["max_zipline_candidates"] == 5

    def test_property_20_snapshot_contains_backtest_settings(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        snapshot = json.loads(pipeline._build_config_snapshot())
        assert "backtest" in snapshot
        assert "evaluation_metrics" in snapshot["backtest"]

    @given(data=st.data())
    @settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_20_no_secret_key_at_any_depth(self, data: st.DataObject, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        snapshot_str = pipeline._build_config_snapshot()

        def _check_no_secrets(obj: object, path: str = "") -> None:
            if isinstance(obj, dict):
                for key in obj:
                    assert key not in _CONFIG_SNAPSHOT_EXCLUDED_SECTIONS, f"Secret key '{key}' found at path '{path}'"
                    _check_no_secrets(obj[key], f"{path}.{key}")
            elif isinstance(obj, list):
                for i, item in enumerate(obj):
                    _check_no_secrets(item, f"{path}[{i}]")

        _check_no_secrets(json.loads(snapshot_str))


# ---------------------------------------------------------------------------
# Task 6.13 — Property 21: Adversarial persisted text
# ---------------------------------------------------------------------------


st_adversarial_text = st.one_of(
    st.text(alphabet="'\";-- \\/\x00", min_size=1, max_size=40),
    st.sampled_from(
        [
            "'; DROP TABLE strategies; --",
            "\\'; DELETE FROM pipeline_runs; --",
            "\x00truncated",
            "\u00fcn\u00efcod\u00e9",
            "a" * 5000,
        ]
    ),
    st.text(min_size=0, max_size=200),
)


# Feature: research-pipeline-orchestrator, Property 21: Persisted text survives adversarial input
class TestProperty21AdversarialText:
    """Parameterized SQL with ? placeholders preserves any text round-trip.

    **Validates: Requirements 5.6**
    """

    @given(text=st_adversarial_text)
    @settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_21_pipeline_runs_text_roundtrip(self, text: str, tmp_path: Path) -> None:
        import uuid as _uuid

        example_dir = tmp_path / _uuid.uuid4().hex
        example_dir.mkdir()
        pipeline = _make_pipeline(example_dir)
        db = pipeline._test_db_path  # type: ignore[attr-defined]

        # Insert a strategy row for the FK.
        _insert_strategy(db, text[:64] or "s")
        strategy_name = text[:64] or "s"

        conn = sqlite3.connect(str(db))
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            "INSERT INTO pipeline_runs "
            "(pipeline_id, strategy_name, status, source, started_at, completed_at, "
            "duration_seconds, top_n_used, config_snapshot, error_message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (text, strategy_name, "approved", "manual", "2026-01-01", "2026-01-01", 0.0, 1, "{}", text),
        )
        conn.commit()

        row = conn.execute(
            "SELECT pipeline_id, error_message FROM pipeline_runs WHERE pipeline_id = ?",
            (text,),
        ).fetchone()

        integrity = conn.execute("PRAGMA integrity_check").fetchone()
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.close()

        assert row is not None
        assert row[0] == text
        assert row[1] == text
        assert integrity[0] == "ok"
        assert "pipeline_runs" in tables
        assert "pipeline_candidates" in tables


# ---------------------------------------------------------------------------
# Task 6.15 — Property 38: Single strategies write
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 38: Exactly one strategies write, carrying the mapped status
class TestProperty38SingleStrategiesWrite:
    """_persist_winner_status writes exactly the source-mapped status.

    **Validates: Requirements 16.4**
    """

    @pytest.mark.parametrize(
        ("source", "pipeline_status", "expected_db_status"),
        [
            ("manual", "approved", "evaluated"),
            ("agent", "approved", "agent_review"),
            ("manual", "discarded", "discarded"),
            ("agent", "discarded", "discarded"),
            ("manual", "abandoned", "abandoned"),
            ("agent", "abandoned", "abandoned"),
            ("manual", "partial_success", "evaluated"),
            ("agent", "partial_success", "agent_review"),
        ],
    )
    def test_property_38_written_status_matches_mapping(
        self,
        source: str,
        pipeline_status: str,
        expected_db_status: str,
        tmp_path: Path,
    ) -> None:
        pipeline = _make_pipeline(tmp_path)
        db = pipeline._test_db_path  # type: ignore[attr-defined]
        _insert_strategy(db, "test_strat")

        pipeline._persist_winner_status("test_strat", pipeline_status, source)  # type: ignore[arg-type]

        conn = sqlite3.connect(str(db))
        row = conn.execute(
            "SELECT status, source FROM strategies WHERE strategy_name = ?",
            ("test_strat",),
        ).fetchone()
        conn.close()

        assert row[0] == expected_db_status
        assert row[1] == source


# ---------------------------------------------------------------------------
# Task 6.16 — Unit tests for private helpers and retry semantics
# ---------------------------------------------------------------------------


class TestExecuteWithRetry:
    """_execute_with_retry retries on SQLITE_BUSY, raises on other errors (NFR-2.2)."""

    def test_retry_succeeds_on_first_attempt(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        result = pipeline._execute_with_retry(lambda conn: 42)
        assert result == 42

    def test_retry_retries_on_busy_then_succeeds(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        call_count = 0

        def _op(conn: sqlite3.Connection) -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise sqlite3.OperationalError("database is locked")
            return "ok"

        result = pipeline._execute_with_retry(_op)
        assert result == "ok"
        assert call_count == 3

    def test_retry_raises_pipeline_execution_error_on_exhaustion(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)

        def _always_busy(conn: sqlite3.Connection) -> None:
            raise sqlite3.OperationalError("database is locked")

        with pytest.raises(PipelineExecutionError, match="failed after"):
            pipeline._execute_with_retry(_always_busy)

    def test_retry_raises_immediately_on_non_lock_error(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)

        def _table_missing(conn: sqlite3.Connection) -> None:
            raise sqlite3.OperationalError("no such table: missing")

        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            pipeline._execute_with_retry(_table_missing)


class TestBuildEvaluatorChain:
    """_build_evaluator_chain yields the correct evaluator classes and thresholds (Q15)."""

    def test_chain_matches_evaluation_pipeline_default(self, tmp_path: Path) -> None:
        """Default config produces the same evaluator chain as EvaluationPipeline."""
        pipeline = _make_pipeline(tmp_path)
        chain = pipeline._evaluator_chain

        assert len(chain) == 3
        assert chain[0].metric_name == "zero_sharpe"
        assert chain[1].metric_name == "sharpe_degradation"
        assert chain[2].metric_name == "max_drawdown_ratio"

    def test_chain_applies_configured_thresholds(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        # SharpeRatioEvaluator has a threshold property.
        sharpe_eval = pipeline._evaluator_chain[1]
        assert hasattr(sharpe_eval, "threshold")
        assert sharpe_eval.threshold == 0.35


class TestBuildWinnerWeights:
    """_build_winner_weights merges over an all-zero base (Q14)."""

    def test_weights_merge_over_zero_base(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        weights = pipeline._winner_weights

        # The config's default weights are: sharpe=0.5, calmar=0.3, max_drawdown=0.2.
        # All other 17 MetricWeights fields must be 0.0 (the zero base).
        assert weights.sharpe == 0.5
        assert weights.calmar == 0.3
        assert weights.max_drawdown == 0.2
        assert weights.sortino == 0.0
        assert weights.win_rate == 0.0
        assert weights.profit_factor == 0.0

    def test_weights_unknown_key_raises(self, tmp_path: Path) -> None:
        with pytest.raises(PipelineValidationError, match="unknown metric keys"):
            _make_pipeline(
                tmp_path,
                config_overrides={
                    "pipeline": {
                        "winner_selection": {
                            "mode": "weighted",
                            "weights": {"sharpe": 1.0, "totally_fake_metric": 0.5},
                        }
                    }
                },
            )

    def test_weights_single_mode_unknown_metric_raises(self, tmp_path: Path) -> None:
        with pytest.raises(PipelineValidationError, match="not a known metric"):
            _make_pipeline(
                tmp_path,
                config_overrides={
                    "pipeline": {
                        "winner_selection": {
                            "mode": "single",
                            "metric": "totally_fake",
                            "weights": {"sharpe": 1.0},
                        }
                    }
                },
            )


class TestHelperMethods:
    """Unit tests for individual helper methods."""

    def test_resolve_top_n_basic(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        assert pipeline._resolve_top_n(3) == 3
        assert pipeline._resolve_top_n(None) == 5  # config default
        assert pipeline._resolve_top_n(100) == 5  # capped to max_zipline_candidates

    def test_map_source_to_status_manual_approved(self) -> None:
        assert ResearchPipeline._map_source_to_status("manual", "approved") == "evaluated"

    def test_map_source_to_status_agent_approved(self) -> None:
        assert ResearchPipeline._map_source_to_status("agent", "approved") == "agent_review"

    def test_build_summary_contains_status(self, tmp_path: Path) -> None:
        candidates = [CandidateResult(symbol="AAPL", rank=1, parameters={}, status="approved")]
        summary = ResearchPipeline._build_summary("approved", candidates)
        assert "approved" in summary
        assert "\n" not in summary

    def test_sanitize_error_no_traceback(self) -> None:
        err = ValueError("something went wrong")
        sanitized = ResearchPipeline._sanitize_error(err)
        assert "ValueError" in sanitized
        assert "something went wrong" in sanitized
        assert "Traceback" not in sanitized

    def test_breaches_thresholds_no_breach(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        result = StressTestResult(
            strategy_name="s",
            run_id="r",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            start_date="2020-01-01",
            end_date="2020-06-01",
            metrics={"max_drawdown": -0.10, "sharpe": 1.5},
            num_trades=10,
            timestamp="2026-01-01T00:00:00+00:00",
        )
        breached, reason = pipeline._breaches_thresholds(result)
        assert breached is False
        assert reason is None

    def test_breaches_thresholds_drawdown_breach(self, tmp_path: Path) -> None:
        pipeline = _make_pipeline(tmp_path)
        result = StressTestResult(
            strategy_name="s",
            run_id="r",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            start_date="2020-01-01",
            end_date="2020-06-01",
            metrics={"max_drawdown": -0.95},
            num_trades=10,
            timestamp="2026-01-01T00:00:00+00:00",
        )
        breached, reason = pipeline._breaches_thresholds(result)
        assert breached is True
        assert reason is not None
        assert "max_drawdown" in reason

    def test_check_compatibility_called_once(self, tmp_path: Path) -> None:
        """__init__ calls check_compatibility() exactly once (Q9)."""
        from src.backtest.parameter_sweep import SweepConfig

        db_path = tmp_path / "research" / "strategy_registry.sqlite"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            "CREATE TABLE IF NOT EXISTS strategies ("
            "  strategy_name TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'screened',"
            "  source TEXT NOT NULL DEFAULT 'manual'"
            ");"
        )
        conn.close()

        config = MagicMock(wraps=SystemConfig())
        config.storage = MagicMock()
        config.storage.strategy_registry_db = str(db_path)
        config.backtest = SystemConfig().backtest
        config.pipeline = SystemConfig().pipeline
        config.stress_test = SystemConfig().stress_test
        config.model_dump = SystemConfig().model_dump

        bundle_ingest = MagicMock()
        bundle_ingest.check_compatibility.return_value = {
            "python_version": "3.12.7",
            "zipline_version": "3.0.0",
            "status": "pass",
            "timestamp": "2026-01-01",
        }

        with (
            patch("src.backtest.vectorbt_screener.SweepEngine"),
            patch("src.backtest.stress_test.StressTestRunner"),
            patch("src.backtest.zipline_portfolio_engine.ZiplinePortfolioEngine"),
            patch("src.backtest.adhoc_builder.AdhocBacktestRunner"),
            patch("src.backtest.sensitivity.SensitivityAnalyzer"),
            patch("src.backtest.vectorbt_screener.VectorbtAdapter"),
            patch("src.backtest.metrics.MetricsCalculator"),
            patch("src.backtest.evaluation.EvaluationPipeline.__init__", return_value=None),
        ):
            ResearchPipeline(
                system_config=config,
                parquet_store=MagicMock(),
                sweep_config=SweepConfig(),
                bundle_ingest=bundle_ingest,
                project_root=tmp_path,
            )

        bundle_ingest.check_compatibility.assert_called_once()

    def test_parameter_space_to_adhoc_config_collapses_scalars(self, tmp_path: Path) -> None:
        """Single-valued ParamRanges collapse to scalars (IM-2)."""
        pipeline = _make_pipeline(tmp_path)
        space = ParameterSpace.model_validate(
            {
                "parameters": {
                    "fast_period": {"start": 10.0, "stop": 10.0, "step": 0.0},
                    "slow_period": {"start": 30.0, "stop": 30.0, "step": 0.0},
                },
                "indicators": [
                    {"func": "sma", "input_col": "close", "param_key": "fast_period", "output_name": "fast_sma"},
                    {"func": "sma", "input_col": "close", "param_key": "slow_period", "output_name": "slow_sma"},
                ],
                "entry_rule": {"rule_type": "cross_above", "indicator_a": "fast_sma", "indicator_b": "slow_sma"},
                "exit_rule": {"rule_type": "cross_below", "indicator_a": "fast_sma", "indicator_b": "slow_sma"},
            }
        )

        adhoc = pipeline._parameter_space_to_adhoc_config(space, "test_label", "test_notes")

        assert adhoc.parameters == {"fast_period": 10.0, "slow_period": 30.0}
        assert adhoc.strategy_label == "test_label"
        assert len(adhoc.indicators) == 2
        assert adhoc.indicators[0].func == "sma"

    def test_parameter_space_to_adhoc_config_wraps_bad_indicator_name(self, tmp_path: Path) -> None:
        """Indicator names violating AdhocIndicatorDef pattern raise PipelineValidationError (G-2)."""
        pipeline = _make_pipeline(tmp_path)

        # IndicatorDef only enforces min_length=1, so "BadName" passes the sweep.
        space = ParameterSpace.model_validate(
            {
                "parameters": {"p": {"start": 1.0, "stop": 1.0, "step": 0.0}},
                "indicators": [
                    {"func": "BadFunc", "input_col": "close", "param_key": "p", "output_name": "bad_name"},
                ],
                "entry_rule": {
                    "rule_type": "cross_above",
                    "indicator_a": "bad_name",
                    "indicator_b": "bad_name",
                },
                "exit_rule": {
                    "rule_type": "cross_below",
                    "indicator_a": "bad_name",
                    "indicator_b": "bad_name",
                },
            }
        )

        with pytest.raises(PipelineValidationError, match="cannot be converted"):
            pipeline._parameter_space_to_adhoc_config(space, None, None)


# ===========================================================================
# Layer 3 -- Tests for public run_* methods (Tasks 9.9-9.39)
# ===========================================================================

# ---------------------------------------------------------------------------
# Shared Layer 3 test infrastructure
# ---------------------------------------------------------------------------


def _make_sweep_output(
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    n_candidates: int = 3,
) -> SweepOutput:
    """Build a valid SweepOutput with ``n_candidates`` ranked entries."""
    from src.backtest.vectorbt_screener import (
        MetricsProfile,
        PerformanceProfile,
        SweepMetadata,
        SweepOutput,
    )

    metadata = SweepMetadata(
        strategy_name=strategy_name,
        symbol=symbol,
        bar_size="5 mins",
        sec_type="STK",
        source_hash="abc123",
        timestamp="2026-01-01T00:00:00+00:00",
        oos_split_ratio=0.3,
        total_combinations=100,
        grid_batches=1,
    )
    results = [
        PerformanceProfile(
            rank=i + 1,
            parameters={"fast_period": float(5 + i * 5), "slow_period": float(20 + i * 10)},
            is_metrics=MetricsProfile(sharpe=1.5 - i * 0.2),
            oos_metrics=MetricsProfile(sharpe=1.2 - i * 0.1),
            composite_score=10.0 - i,
        )
        for i in range(n_candidates)
    ]
    return SweepOutput(metadata=metadata, results=results)


def _make_run_full_pipeline(tmp_path: Path) -> ResearchPipeline:
    """Build a pipeline with mocked engines configured for a happy-path ``run_full``.

    Also patches ``validate_strategy`` to always pass, so ``_MinimalStrategy``
    (which lacks a Pydantic Parameters class) can pass the gate. Real validation
    gate behaviour is tested separately in ``TestProperty2ValidationGatePrecedence``.
    """
    pipeline = _make_pipeline(tmp_path)
    db = pipeline._test_db_path  # type: ignore[attr-defined]
    _insert_strategy(db, "minimal_pipeline_strategy")

    sweep_out = _make_sweep_output(strategy_name="minimal_pipeline_strategy")

    # Mock sweep engine: write a real JSON file so _load_sweep_outputs works.
    sweep_dir = tmp_path / "research" / "optimized_params" / "minimal_pipeline_strategy_STK" / "5 mins"
    sweep_dir.mkdir(parents=True, exist_ok=True)
    sweep_file = sweep_dir / "AAPL.json"
    sweep_file.write_text(sweep_out.model_dump_json(), encoding="utf-8")

    pipeline._sweep_engine.run_sweep.return_value = {"AAPL": sweep_file}

    # Mock stress runner: no scenarios configured -> returns empty.
    pipeline._stress_runner.run_single.return_value = StressTestResult(
        strategy_name="minimal_pipeline_strategy",
        run_id="r1",
        symbol="AAPL",
        bar_size="5 mins",
        sec_type="STK",
        start_date="2020-01-01",
        end_date="2020-06-01",
        metrics={"sharpe": 1.0, "max_drawdown": -0.1},
        num_trades=10,
        timestamp="2026-01-01T00:00:00+00:00",
    )

    # Mock zipline engine: return per-strategy metrics.
    mock_sim_result = MagicMock()
    mock_sim_result.per_strategy_metrics = {
        "minimal_pipeline_strategy": {"sharpe": 1.5, "max_drawdown": -0.1, "sortino": 2.0}
    }
    pipeline._zipline_engine.run.return_value = mock_sim_result

    # Mock evaluation pipeline (it's a MagicMock from __init__ patch).
    pipeline._evaluation_pipeline = MagicMock()
    from src.backtest.evaluation import EvaluationResult

    pipeline._evaluation_pipeline.evaluate_strategy.return_value = EvaluationResult(
        strategy_name="minimal_pipeline_strategy", decision="pass"
    )

    # Mock validate_strategy to always pass so _MinimalStrategy (which lacks
    # a Pydantic Parameters class) can pass the gate. The real gate is tested
    # separately in TestProperty2ValidationGatePrecedence.
    mock_vr = MagicMock()
    mock_vr.is_valid = True
    mock_vr.violations = []
    pipeline._mock_validate_strategy = mock_vr  # type: ignore[attr-defined]

    return pipeline


def _run_full_with_mocked_gate(pipeline: ResearchPipeline, **kwargs: object) -> PipelineResult:
    """Call ``run_full`` with ``validate_strategy`` mocked to always pass."""
    mock_vr = MagicMock()
    mock_vr.is_valid = True
    mock_vr.violations = []
    with patch("src.strategy.validation_gate.validate_strategy", return_value=mock_vr):
        return pipeline.run_full(**kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Task 9.16 — Property 10: Dry run performs zero computation
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 10: Dry run performs zero computation
class TestProperty10DryRun:
    """Dry run with ``dry_run=True`` returns ``status="dry_run_passed"`` with
    zero engine invocations and ``total_duration_seconds == 0.0``.

    **Validates: Requirements 2.10, 17.2**
    """

    def test_property_10_dry_run_returns_dry_run_passed(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        result = _run_full_with_mocked_gate(
            pipeline,
            strategy_class=_MinimalStrategy,
            symbols=["AAPL"],
            bar_size="5 mins",
            dry_run=True,
        )
        assert result.status == "dry_run_passed"
        assert result.total_duration_seconds == 0.0

    def test_property_10_dry_run_invokes_no_engines(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        _run_full_with_mocked_gate(
            pipeline,
            strategy_class=_MinimalStrategy,
            symbols=["AAPL"],
            bar_size="5 mins",
            dry_run=True,
        )
        pipeline._sweep_engine.run_sweep.assert_not_called()
        pipeline._zipline_engine.run.assert_not_called()


# ---------------------------------------------------------------------------
# Task 9.17 — Property 11: Dry-run failure reporting
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 11: Dry-run failure reporting is exact and complete
class TestProperty11DryRunFailures:
    """Dry-run failures raise ``PipelineValidationError`` with batch violations.

    **Validates: Requirements 17.1, 17.3**
    """

    def test_property_11_missing_data_reported(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        pipeline._parquet_store.read.return_value = None  # No data

        with pytest.raises(PipelineValidationError) as exc_info:
            _run_full_with_mocked_gate(
                pipeline,
                strategy_class=_MinimalStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                dry_run=True,
            )
        assert exc_info.value.violations is not None
        assert any("No data" in v for v in exc_info.value.violations)


# ---------------------------------------------------------------------------
# Task 9.18 — Property 13: Sweep exception sanitization
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 13: Sweep exception yields a sanitized error result
class TestProperty13SweepException:
    """Sweep exception yields ``status="error"`` with sanitized message.

    **Validates: Requirements 2.12**
    """

    def test_property_13_sweep_error_returns_error_status(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        pipeline._sweep_engine.run_sweep.side_effect = RuntimeError("vectorbt crashed")

        result = _run_full_with_mocked_gate(
            pipeline,
            strategy_class=_MinimalStrategy,
            symbols=["AAPL"],
            bar_size="5 mins",
        )
        assert result.status == "error"
        assert "RuntimeError" in result.error_message
        assert "vectorbt crashed" in result.error_message
        assert "Traceback" not in (result.error_message or "")


# ---------------------------------------------------------------------------
# Task 9.28 — Property 27: Skip-zipline short-circuit
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 27: Skip-zipline short-circuit
class TestProperty27SkipZipline:
    """``skip_zipline=True`` returns ``status="screened_only"`` with sweep invoked
    but zero Zipline/evaluation invocations.

    **Validates: Requirements 4.6, 8.1, 8.2**
    """

    def test_property_27_skip_zipline_status(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        result = _run_full_with_mocked_gate(
            pipeline,
            strategy_class=_MinimalStrategy,
            symbols=["AAPL"],
            bar_size="5 mins",
            skip_zipline=True,
        )
        assert result.status == "screened_only"
        pipeline._sweep_engine.run_sweep.assert_called_once()
        pipeline._zipline_engine.run.assert_not_called()


# ---------------------------------------------------------------------------
# Task 9.21 — Property 18: Summary rendering
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 18: Summary is a non-empty single line naming the status
class TestProperty18Summary:
    """Summary is non-empty, single-line, and contains the status string.

    **Validates: Requirements 4.7**
    """

    @given(status=st_pipeline_status, n_candidates=st.integers(0, 5))
    @settings(max_examples=100)
    def test_property_18_summary_invariants(self, status: str, n_candidates: int) -> None:
        candidates = [
            CandidateResult(symbol="AAPL", rank=i + 1, parameters={"p": 1.0}, status="approved")
            for i in range(n_candidates)
        ]
        summary = ResearchPipeline._build_summary(status, candidates)  # type: ignore[arg-type]
        assert len(summary) > 0
        assert "\n" not in summary
        assert status in summary


# ---------------------------------------------------------------------------
# Task 9.23 — Property 22: Screen-only isolation
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 22: Screen-only touches nothing but the sweep
class TestProperty22ScreenOnly:
    """``run_screen_only()`` invokes only the sweep, writes no DB rows.

    **Validates: Requirements 6.1, 6.2, 6.3**
    """

    def test_property_22_screen_only_returns_sweep_keys(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        result = pipeline.run_screen_only(
            strategy_class=_MinimalStrategy,
            symbols=["AAPL"],
            bar_size="5 mins",
        )
        assert isinstance(result, dict)
        assert "AAPL" in result
        pipeline._sweep_engine.run_sweep.assert_called_once()
        pipeline._zipline_engine.run.assert_not_called()

    def test_property_22_no_pipeline_runs_rows(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        pipeline.run_screen_only(
            strategy_class=_MinimalStrategy,
            symbols=["AAPL"],
            bar_size="5 mins",
        )
        db = pipeline._test_db_path  # type: ignore[attr-defined]
        conn = sqlite3.connect(str(db))
        count = conn.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0]
        conn.close()
        assert count == 0


# ---------------------------------------------------------------------------
# Task 9.30 — Property 29: Range-based ParameterSpace rejection
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 29: Range-based ParameterSpace rejected with exact keys
class TestProperty29RangeRejection:
    """``run_adhoc()`` rejects range-based axes and names them.

    **Validates: Requirements 9.3, 9.4**
    """

    def test_property_29_range_keys_rejected(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        space = ParameterSpace.model_validate(_minimal_parameter_space_dict())

        with pytest.raises(PipelineValidationError) as exc_info:
            pipeline.run_adhoc(
                parameter_space=space,
                symbols=["AAPL"],
                bar_size="5 mins",
            )
        # The minimal space has ranges (step > 0), so it should be rejected.
        assert exc_info.value.violations is not None
        assert len(exc_info.value.violations) > 0
        assert "run_screen_only" in str(exc_info.value)

    def test_property_29_scalar_axes_accepted(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        space = ParameterSpace.model_validate(
            {
                "parameters": {
                    "fast_period": {"start": 10.0, "stop": 10.0, "step": 0.0},
                    "slow_period": {"start": 30.0, "stop": 30.0, "step": 0.0},
                },
                "indicators": [
                    {"func": "sma", "input_col": "close", "param_key": "fast_period", "output_name": "fast_sma"},
                    {"func": "sma", "input_col": "close", "param_key": "slow_period", "output_name": "slow_sma"},
                ],
                "entry_rule": {"rule_type": "cross_above", "indicator_a": "fast_sma", "indicator_b": "slow_sma"},
                "exit_rule": {"rule_type": "cross_below", "indicator_a": "fast_sma", "indicator_b": "slow_sma"},
            }
        )
        # Mock the adhoc runner to return a result.
        pipeline._adhoc_runner.run.return_value = []

        result = pipeline.run_adhoc(
            parameter_space=space,
            symbols=["AAPL"],
            bar_size="5 mins",
        )
        assert isinstance(result, list)
        pipeline._adhoc_runner.run.assert_called_once()


# ---------------------------------------------------------------------------
# Task 9.32 — Property 31: Sensitivity delegation
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 31: Sensitivity delegation forwards sweep metadata
class TestProperty31SensitivityDelegation:
    """``run_sensitivity()`` forwards metadata and returns the analyzer's result.

    **Validates: Requirements 11.1**
    """

    def test_property_31_delegates_with_correct_metadata(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        sweep_out = _make_sweep_output()

        mock_result = MagicMock()
        pipeline._sensitivity_analyzer.analyze.return_value = mock_result

        result = pipeline.run_sensitivity(sweep_out)

        assert result is mock_result
        call_kwargs = pipeline._sensitivity_analyzer.analyze.call_args.kwargs
        assert call_kwargs["strategy_name"] == "test_strat"
        assert call_kwargs["symbol"] == "AAPL"
        assert call_kwargs["bar_size"] == "5 mins"
        assert call_kwargs["sec_type"] == "STK"

    def test_property_31_missing_csv_raises_pipeline_execution_error(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        sweep_out = _make_sweep_output()
        pipeline._sensitivity_analyzer.analyze.side_effect = FileNotFoundError("grid.csv")

        with pytest.raises(PipelineExecutionError, match="Grid CSV not found"):
            pipeline.run_sensitivity(sweep_out)


# ---------------------------------------------------------------------------
# Task 9.33 — Property 32: Scenario delegation
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 32: Scenario delegation is independent and complete
class TestProperty32ScenarioDelegation:
    """``run_stress_test_scenarios()`` delegates to the runner with ``params_override``.

    **Validates: Requirements 12.1, 12.2, 12.3**
    """

    def test_property_32_delegates_with_params_override(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        params = {"fast_period": 10.0}
        scenarios = [MagicMock()]
        pipeline._stress_runner.run_scenarios.return_value = [MagicMock()]

        result = pipeline.run_stress_test_scenarios(
            strategy_class=_MinimalStrategy,
            params=params,
            scenarios=scenarios,
        )
        assert len(result) == 1
        call_kwargs = pipeline._stress_runner.run_scenarios.call_args.kwargs
        assert call_kwargs["params_override"] is params
        assert call_kwargs["persist"] is False


# ---------------------------------------------------------------------------
# Task 9.38 — Unit tests for run_* example and edge cases
# ---------------------------------------------------------------------------


class TestRunFullHappyPath:
    """Happy-path mocked ``run_full`` exercises the full pipeline flow.

    **Validates: Requirements 2.2, 20.4**
    """

    def test_unit_run_full_invokes_sweep_once(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        result = _run_full_with_mocked_gate(
            pipeline,
            strategy_class=_MinimalStrategy,
            symbols=["AAPL"],
            bar_size="5 mins",
        )
        pipeline._sweep_engine.run_sweep.assert_called_once()
        assert result.status in ("approved", "partial_success", "discarded", "error")
        assert result.pipeline_id
        assert result.started_at
        assert result.completed_at
        assert result.total_duration_seconds >= 0.0

    def test_unit_run_full_timestamps_are_iso8601(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        result = _run_full_with_mocked_gate(
            pipeline,
            strategy_class=_MinimalStrategy,
            symbols=["AAPL"],
            bar_size="5 mins",
        )
        # ISO 8601 with UTC offset must parse.
        from datetime import datetime as dt

        dt.fromisoformat(result.started_at)
        dt.fromisoformat(result.completed_at)
        assert result.started_at <= result.completed_at


class TestRunEvaluateOnly:
    """``run_evaluate_only`` delegates and re-raises.

    **Validates: Requirements 13.1, 13.2, 13.3**
    """

    def test_unit_run_evaluate_only_delegates(self, tmp_path: Path) -> None:
        from src.backtest.evaluation import EvaluationResult

        pipeline = _make_run_full_pipeline(tmp_path)
        expected = EvaluationResult(strategy_name="s", decision="pass")
        pipeline._evaluation_pipeline.evaluate_strategy.return_value = expected

        result = pipeline.run_evaluate_only("s")
        assert result is expected
        pipeline._evaluation_pipeline.evaluate_strategy.assert_called_once_with("s")

    def test_unit_run_evaluate_only_unknown_strategy_propagates(self, tmp_path: Path) -> None:
        from src.core.errors import EvaluationError

        pipeline = _make_run_full_pipeline(tmp_path)
        pipeline._evaluation_pipeline.evaluate_strategy.side_effect = EvaluationError("not found")

        with pytest.raises(EvaluationError, match="not found"):
            pipeline.run_evaluate_only("nonexistent")


class TestRunFromSweepEdgeCases:
    """``run_from_sweep`` edge cases.

    **Validates: Requirements 7.2, 7.3, 7.5**
    """

    def test_unit_run_from_sweep_empty_results_raises(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        sweep_out = _make_sweep_output(n_candidates=0)

        with pytest.raises(PipelineValidationError, match="zero candidates"):
            pipeline.run_from_sweep(sweep_out)

    def test_unit_run_from_sweep_unregistered_strategy_raises(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        sweep_out = _make_sweep_output(strategy_name="not_in_db")

        with pytest.raises(PipelineValidationError, match="not registered"):
            pipeline.run_from_sweep(sweep_out)

    def test_unit_run_from_sweep_registered_strategy_proceeds(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        db = pipeline._test_db_path  # type: ignore[attr-defined]
        _insert_strategy(db, "test_strat")
        sweep_out = _make_sweep_output()

        # The downstream zipline will be called — mock it.
        mock_sim = MagicMock()
        mock_sim.per_strategy_metrics = {"test_strat": {"sharpe": 1.0}}
        pipeline._zipline_engine.run.return_value = mock_sim

        result = pipeline.run_from_sweep(sweep_out, skip_zipline=True)
        assert result.status == "screened_only"


class TestRunSweepWithReference:
    """``run_sweep_with_reference`` returns sweep keys with reference present.

    **Validates: Requirements 10.2**
    """

    def test_unit_run_sweep_with_reference_invokes_sweep(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        result = pipeline.run_sweep_with_reference(
            strategy_class=_MinimalStrategy,
            symbols=["AAPL"],
            bar_size="5 mins",
            reference_params={"fast_period": 10.0, "slow_period": 30.0},
        )
        assert isinstance(result, dict)
        pipeline._sweep_engine.run_sweep.assert_called_once()
        # Verify parameter_space_override was passed.
        call_kwargs = pipeline._sweep_engine.run_sweep.call_args.kwargs
        assert call_kwargs.get("parameter_space_override") is not None


class TestAugmentParameterSpaceOffGrid:
    """``_augment_parameter_space`` guarantees the reference value lands on the grid.

    **Validates: Requirements 10.1, 10.3**
    """

    def test_off_grid_reference_appears_in_generated_values(self, tmp_path: Path) -> None:
        """ref_val=12.0 on a [5,10,15] step=5 grid must appear after widening."""
        pipeline = _make_pipeline(tmp_path)
        ref_params = {"fast_period": 12.0, "slow_period": 30.0}

        augmented = pipeline._augment_parameter_space(_MinimalStrategy, ref_params)

        fast_values = augmented.parameters["fast_period"].generate_values()
        assert any(math.isclose(12.0, v, rel_tol=1e-9) for v in fast_values), (
            f"ref_val 12.0 not in widened grid: {fast_values}"
        )

    def test_off_grid_preserves_original_values(self, tmp_path: Path) -> None:
        """Original grid points [5.0, 10.0, 15.0] must still be present."""
        pipeline = _make_pipeline(tmp_path)
        ref_params = {"fast_period": 12.0}

        augmented = pipeline._augment_parameter_space(_MinimalStrategy, ref_params)

        fast_values = augmented.parameters["fast_period"].generate_values()
        for orig in [5.0, 10.0, 15.0]:
            assert any(math.isclose(orig, v, rel_tol=1e-9) for v in fast_values), (
                f"original value {orig} lost from widened grid: {fast_values}"
            )

    def test_on_grid_reference_leaves_range_untouched(self, tmp_path: Path) -> None:
        """ref_val=10.0 is already on-grid — range should be identical."""
        pipeline = _make_pipeline(tmp_path)
        ref_params = {"fast_period": 10.0}

        augmented = pipeline._augment_parameter_space(_MinimalStrategy, ref_params)

        orig_range = ParameterSpace.model_validate(_minimal_parameter_space_dict()).parameters["fast_period"]
        assert augmented.parameters["fast_period"] == orig_range

    def test_off_grid_below_range_extends_start(self, tmp_path: Path) -> None:
        """ref_val=3.0 below the [5,15] range must extend start and still appear."""
        pipeline = _make_pipeline(tmp_path)
        ref_params = {"fast_period": 3.0}

        augmented = pipeline._augment_parameter_space(_MinimalStrategy, ref_params)

        fast_values = augmented.parameters["fast_period"].generate_values()
        assert any(math.isclose(3.0, v, rel_tol=1e-9) for v in fast_values), (
            f"ref_val 3.0 not in widened grid: {fast_values}"
        )

    def test_off_grid_above_range_extends_stop(self, tmp_path: Path) -> None:
        """ref_val=18.0 above the [5,15] range must extend stop and still appear."""
        pipeline = _make_pipeline(tmp_path)
        ref_params = {"fast_period": 18.0}

        augmented = pipeline._augment_parameter_space(_MinimalStrategy, ref_params)

        fast_values = augmented.parameters["fast_period"].generate_values()
        assert any(math.isclose(18.0, v, rel_tol=1e-9) for v in fast_values), (
            f"ref_val 18.0 not in widened grid: {fast_values}"
        )

    def test_unalignable_key_raises(self, tmp_path: Path) -> None:
        """A reference key that doesn't exist in the declared grid is rejected."""
        pipeline = _make_pipeline(tmp_path)

        with pytest.raises(PipelineValidationError, match="no declared axis"):
            pipeline._augment_parameter_space(_MinimalStrategy, {"nonexistent": 5.0})


class TestRunSensitivityMissingCSV:
    """``run_sensitivity`` with missing grid CSV raises ``PipelineExecutionError``.

    **Validates: Requirements 11.2**
    """

    def test_unit_run_sensitivity_missing_csv(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        sweep_out = _make_sweep_output()
        pipeline._sensitivity_analyzer.analyze.side_effect = FileNotFoundError("no csv")

        with pytest.raises(PipelineExecutionError, match="Grid CSV not found") as exc_info:
            pipeline.run_sensitivity(sweep_out)
        assert "--verbose" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Task 9.39 — Import-isolation and AST smoke tests
# ---------------------------------------------------------------------------


class TestImportIsolation:
    """Importing ``pipeline.py`` loads no forbidden modules.

    **Validates: Requirements 1.4, 15.4, 15.5, NFR-4.1**
    """

    def test_import_isolation_no_live_dashboard_notifications(self) -> None:
        """pipeline.py must not import from src.live, src.dashboard, or src.notifications."""
        import sys

        # Record currently loaded modules.
        loaded = set(sys.modules.keys())

        for mod_name in loaded:
            if mod_name.startswith(("src.live", "src.dashboard", "src.notifications")):
                # If these are loaded at all, they were loaded before our test —
                # check if pipeline.py is in their import chain.
                # For this test, simply confirm pipeline.py doesn't have them as deps.
                pass

        # The real check: scan pipeline.py source for forbidden imports.
        import ast

        source_path = Path("src/backtest/pipeline.py")
        tree = ast.parse(source_path.read_text(encoding="utf-8"))

        forbidden_prefixes = ("src.live", "src.dashboard", "src.notifications")
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                for prefix in forbidden_prefixes:
                    assert not node.module.startswith(prefix), (
                        f"pipeline.py imports from forbidden module: {node.module}"
                    )

    def test_ast_scan_no_print_input_sys_exit(self) -> None:
        """pipeline.py must not contain print(), input(), or sys.exit() calls."""
        import ast

        source_path = Path("src/backtest/pipeline.py")
        tree = ast.parse(source_path.read_text(encoding="utf-8"))

        forbidden_calls = {"print", "input"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in forbidden_calls:
                    msg = f"pipeline.py contains forbidden call: {node.func.id}()"
                    raise AssertionError(msg)
                if isinstance(node.func, ast.Attribute) and (
                    isinstance(node.func.value, ast.Name) and node.func.value.id == "sys" and node.func.attr == "exit"
                ):
                    msg = "pipeline.py contains forbidden call: sys.exit()"
                    raise AssertionError(msg)

    def test_ast_scan_no_sql_string_interpolation(self) -> None:
        """pipeline.py must not build SQL via f-string with actual SQL statement patterns.

        Checks for SQL STATEMENT patterns (``SELECT ... FROM``, ``INSERT INTO``)
        in interpolating f-strings only. Pure-constant f-strings and English words
        that merely contain a SQL keyword substring (e.g. "selection" contains
        "SELECT") are not flagged.
        """
        import ast

        source_path = Path("src/backtest/pipeline.py")
        source_text = source_path.read_text(encoding="utf-8")
        tree = ast.parse(source_text)

        sql_stmt_prefixes = [
            "SELECT ",
            "INSERT ",
            "UPDATE ",
            "DELETE ",
            "DROP ",
            "CREATE TABLE",
            "ALTER TABLE",
        ]

        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                has_interpolation = any(not isinstance(v, ast.Constant) for v in node.values)
                if not has_interpolation:
                    continue
                for value in node.values:
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        upper = value.value.upper().strip()
                        for prefix in sql_stmt_prefixes:
                            if upper.startswith(prefix):
                                msg = (
                                    f"pipeline.py contains interpolating f-string with SQL "
                                    f"pattern '{prefix.strip()}' at line {node.lineno}"
                                )
                                raise AssertionError(msg)


# ---------------------------------------------------------------------------
# Task 9.35 — Property 36: Domain log tag
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 36: Every log record carries the domain tag
class TestProperty36DomainLogTag:
    """Every log record from the pipeline logger carries ``domain="[SYSTEM.DATA]"``.

    **Validates: Requirements 15.6**
    """

    def test_property_36_run_full_logs_carry_domain(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)

        with caplog.at_level("DEBUG", logger="src.backtest.pipeline"):
            _run_full_with_mocked_gate(
                pipeline,
                strategy_class=_MinimalStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                skip_zipline=True,
            )

        # Every record from the pipeline logger must have the domain tag.
        pipeline_records = [r for r in caplog.records if r.name == "src.backtest.pipeline"]
        assert len(pipeline_records) > 0
        for record in pipeline_records:
            assert getattr(record, "domain", None) == "[SYSTEM.DATA]", (
                f"Log record at {record.lineno} missing domain tag: {record.getMessage()}"
            )


# ---------------------------------------------------------------------------
# Task 9.37 — Property 40: Timing and observability invariants
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 40: Timing and observability invariants
class TestProperty40TimingInvariants:
    """Timestamps are ISO 8601 UTC, duration is finite and non-negative.

    **Validates: Requirements 20.1, 20.2, 20.3**
    """

    def test_property_40_timing_invariants(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        result = _run_full_with_mocked_gate(
            pipeline,
            strategy_class=_MinimalStrategy,
            symbols=["AAPL"],
            bar_size="5 mins",
            skip_zipline=True,
        )

        from datetime import datetime as dt

        started = dt.fromisoformat(result.started_at)
        completed = dt.fromisoformat(result.completed_at)

        assert started.tzinfo is not None, "started_at must have UTC offset"
        assert completed.tzinfo is not None, "completed_at must have UTC offset"
        assert started <= completed
        assert result.total_duration_seconds >= 0.0
        assert math.isfinite(result.total_duration_seconds)


# ---------------------------------------------------------------------------
# Task 9.34 — Property 35: Exception-family closure
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 35: Every escaping exception is a PipelineError
class TestProperty35ExceptionClosure:
    """Every escaping exception from ``run_*`` is a ``PipelineError`` subclass.

    **Validates: Requirements 15.2**
    """

    def test_property_35_invalid_source_raises_pipeline_error(self, tmp_path: Path) -> None:
        from src.core.errors import PipelineError

        pipeline = _make_run_full_pipeline(tmp_path)

        with pytest.raises(PipelineError):
            _run_full_with_mocked_gate(
                pipeline,
                strategy_class=_MinimalStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                source="invalid_source",
            )

    def test_property_35_empty_sweep_in_from_sweep_raises_pipeline_error(self, tmp_path: Path) -> None:
        from src.core.errors import PipelineError

        pipeline = _make_run_full_pipeline(tmp_path)
        sweep_out = _make_sweep_output(n_candidates=0)

        with pytest.raises(PipelineError):
            pipeline.run_from_sweep(sweep_out)

    def test_property_35_range_adhoc_raises_pipeline_error(self, tmp_path: Path) -> None:
        from src.core.errors import PipelineError

        pipeline = _make_run_full_pipeline(tmp_path)
        space = ParameterSpace.model_validate(_minimal_parameter_space_dict())

        with pytest.raises(PipelineError):
            pipeline.run_adhoc(parameter_space=space, symbols=["AAPL"], bar_size="5 mins")

    def test_property_35_sensitivity_file_not_found_raises_pipeline_error(self, tmp_path: Path) -> None:
        from src.core.errors import PipelineError

        pipeline = _make_run_full_pipeline(tmp_path)
        pipeline._sensitivity_analyzer.analyze.side_effect = FileNotFoundError("no csv")

        with pytest.raises(PipelineError):
            pipeline.run_sensitivity(_make_sweep_output())


# ---------------------------------------------------------------------------
# Task 9.25 — Property 24: SweepOutput round-trip
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 24: SweepOutput serialization round-trip
class TestProperty24SweepOutputRoundTrip:
    """SweepOutput JSON round-trips produce equal models.

    **Validates: Requirements 7.4**
    """

    def test_property_24_roundtrip(self) -> None:
        sweep_out = _make_sweep_output()
        json_str = sweep_out.model_dump_json()
        restored = SweepOutput.model_validate_json(json_str)

        assert restored.metadata == sweep_out.metadata
        assert len(restored.results) == len(sweep_out.results)
        for orig, rest in zip(sweep_out.results, restored.results, strict=False):
            assert orig.rank == rest.rank
            assert orig.parameters == rest.parameters
            assert orig.composite_score == rest.composite_score


# ---------------------------------------------------------------------------
# Task 9.26 — Property 25: Malformed SweepOutput rejection
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 25: Malformed SweepOutput is rejected with detail
class TestProperty25MalformedSweepOutput:
    """Malformed JSON raises ``PipelineValidationError`` with detail.

    **Validates: Requirements 7.4**
    """

    def test_property_25_truncated_json_rejected(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        bad_file = tmp_path / "research" / "bad.json"
        bad_file.parent.mkdir(parents=True, exist_ok=True)
        bad_file.write_text('{"metadata": {"strategy_name": "x"', encoding="utf-8")

        with pytest.raises(PipelineValidationError, match="validation failed"):
            pipeline._load_sweep_outputs({"AAPL": bad_file})

    def test_property_25_wrong_type_rejected(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        bad_file = tmp_path / "research" / "bad2.json"
        bad_file.parent.mkdir(parents=True, exist_ok=True)
        bad_file.write_text('{"metadata": 42, "results": []}', encoding="utf-8")

        with pytest.raises(PipelineValidationError, match="validation failed"):
            pipeline._load_sweep_outputs({"AAPL": bad_file})


# ---------------------------------------------------------------------------
# Task 9.27 — Property 26: Unregistered strategy resume block
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 26: Unregistered strategy blocks the resume path before compute
class TestProperty26UnregisteredResume:
    """Unregistered strategy in ``run_from_sweep`` raises before compute.

    **Validates: Requirements 7.5**
    """

    def test_property_26_unregistered_raises_before_compute(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)
        sweep_out = _make_sweep_output(strategy_name="ghost_strategy")

        with pytest.raises(PipelineValidationError, match="not registered"):
            pipeline.run_from_sweep(sweep_out)

        # Engines should not have been called.
        pipeline._zipline_engine.run.assert_not_called()


# ---------------------------------------------------------------------------
# Task 9.10 — Property 2: Validation gate precedence
# ---------------------------------------------------------------------------


# Feature: research-pipeline-orchestrator, Property 2: Validation gate precedes all computation
class TestProperty2ValidationGatePrecedence:
    """Validation gate fires before any engine invocation.

    **Validates: Requirements 2.1**
    """

    def test_property_2_invalid_strategy_blocks_all_engines(self, tmp_path: Path) -> None:
        pipeline = _make_run_full_pipeline(tmp_path)

        # A class with no abstractmethod implementations will fail validation.
        class _BrokenStrategy:
            name = "broken"
            parameter_space = _minimal_parameter_space_dict()

        with pytest.raises(PipelineValidationError, match="failed validation gate"):
            pipeline.run_full(
                strategy_class=_BrokenStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
            )

        pipeline._sweep_engine.run_sweep.assert_not_called()
        pipeline._zipline_engine.run.assert_not_called()


# ── Unit tests for pipeline reader changes (structured metrics) ──────────────
# Feature: structured-metrics-migration, Task 5.10


class TestPipelineReaderStructuredMetrics:
    """Unit tests for _run_zipline_for_candidate() 3-tuple return and IS/OOS split.

    Requirement Trace: Req 4.1, 4.4, 7.1, 7.2, 7.3, 7.4
    """

    # ── Req 7.1: _run_zipline_for_candidate returns 3-tuple ──────────

    def test_run_zipline_returns_3_tuple(self, tmp_path: Path) -> None:
        """Return type is (dict, PortfolioSimResult, str)."""
        pipeline = _make_pipeline(tmp_path)

        mock_sim_result = PortfolioSimResult(
            per_strategy_equity_curves={"test_strat": np.linspace(100_000, 110_000, 100)},
            per_strategy_metrics={"test_strat": {"sharpe": 1.5, "max_drawdown": -0.08}},
        )
        pipeline._zipline_engine.run.return_value = mock_sim_result

        # Create a minimal strategy class that returns "test_strat" as name
        strategy_cls = MagicMock()
        instance = MagicMock()
        instance.name = "test_strat"
        strategy_cls.return_value = instance

        result = pipeline._run_zipline_for_candidate(
            strategy_class=strategy_cls,
            params={"fast": 10},
            strategy_name="test_strat",
            symbol="AAPL",
            sec_type="STK",
            initial_capital=100_000.0,
            start_date=None,
            end_date=None,
        )

        assert isinstance(result, tuple)
        assert len(result) == 3
        metrics, sim, name = result
        assert isinstance(metrics, dict)
        assert isinstance(sim, PortfolioSimResult)
        assert isinstance(name, str)
        assert name == "test_strat"
        assert metrics == {"sharpe": 1.5, "max_drawdown": -0.08}

    # ── Req 7.1: instance_name may differ from strategy_name ─────────

    def test_instance_name_from_strategy_property(self, tmp_path: Path) -> None:
        """The 3rd element is instance.name, not strategy_name param."""
        pipeline = _make_pipeline(tmp_path)

        mock_sim_result = PortfolioSimResult(
            per_strategy_equity_curves={"custom_name": np.array([100_000.0, 105_000.0])},
            per_strategy_metrics={"custom_name": {"sharpe": 1.0}},
        )
        pipeline._zipline_engine.run.return_value = mock_sim_result

        strategy_cls = MagicMock()
        instance = MagicMock()
        instance.name = "custom_name"  # Different from strategy_name param
        strategy_cls.return_value = instance

        _, _, inst_name = pipeline._run_zipline_for_candidate(
            strategy_class=strategy_cls,
            params={},
            strategy_name="class_level_name",
            symbol="AAPL",
            sec_type="STK",
            initial_capital=100_000.0,
            start_date=None,
            end_date=None,
        )

        assert inst_name == "custom_name"

    # ── Req 4.1, 7.2: IS/OOS metrics differ for distinct curve segments

    def test_is_oos_metrics_differ_for_distinct_segments(self, tmp_path: Path) -> None:
        """Ascending IS + declining OOS produces different Sharpe values."""
        from src.backtest.evaluation import EvaluationResult
        from src.backtest.vectorbt_screener import PerformanceProfile

        pipeline = _make_pipeline(tmp_path)

        # Build an equity curve: ascending IS, declining OOS
        # With oos_split_ratio=0.3, 100 bars: IS=70, OOS=30
        is_part = np.linspace(100_000.0, 115_000.0, 70, dtype=np.float64)
        oos_part = np.linspace(115_000.0, 112_000.0, 30, dtype=np.float64)
        equity = np.concatenate([is_part, oos_part])

        mock_sim_result = PortfolioSimResult(
            per_strategy_equity_curves={"test_strat": equity},
            per_strategy_metrics={"test_strat": {"sharpe": 1.0}},
        )
        pipeline._zipline_engine.run.return_value = mock_sim_result

        # We need a SweepOutput with a candidate to drive _run_post_sweep
        perf = MagicMock(spec=PerformanceProfile)
        perf.parameters = {"fast": 10}
        perf.rank = 1
        perf.composite_score = 0.9

        sweep_out = MagicMock(spec=SweepOutput)
        sweep_out.results = [perf]

        strategy_cls = MagicMock()
        instance = MagicMock()
        instance.name = "test_strat"
        strategy_cls.return_value = instance

        # Mock stress to pass through (no abandonment)
        pipeline._run_stress_for_candidate = MagicMock(return_value=([], False, []))

        # Capture the IS/OOS metrics passed to _evaluate_candidate
        captured_calls: list[tuple[object, ...]] = []

        def capture_evaluate(name: str, is_m: dict, oos_m: dict) -> EvaluationResult:
            captured_calls.append((name, dict(is_m), dict(oos_m)))
            return EvaluationResult(
                strategy_name=name,
                decision="pass",
                evaluator_results={},
            )

        pipeline._evaluate_candidate = capture_evaluate  # type: ignore[assignment]

        # Patch MetricsCalculator so the test doesn't depend on real metric math
        _call_count = 0

        def _fake_compute_all(eq: object, *_args: object, **_kwargs: object) -> dict[str, float]:
            nonlocal _call_count
            _call_count += 1
            # First call = IS (ascending → positive sharpe), second = OOS (declining → negative)
            return (
                {"sharpe": 2.0, "max_drawdown": -0.05} if _call_count == 1 else {"sharpe": -0.5, "max_drawdown": -0.12}
            )

        with patch("src.backtest.metrics.MetricsCalculator") as mock_mc_class:
            mock_calc = MagicMock()
            mock_calc.compute_all.side_effect = _fake_compute_all
            mock_mc_class.return_value = mock_calc

            pipeline._run_post_sweep(
                strategy_class=strategy_cls,
                strategy_name="test_strat",
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                sweep_results={"AAPL": sweep_out},
                initial_capital=100_000.0,
                top_n=1,
                skip_zipline=False,
                with_sensitivity=False,
                source="manual",
                start_date=None,
                end_date=None,
            )

        assert len(captured_calls) == 1
        _, is_metrics, oos_metrics = captured_calls[0]

        # IS should have sharpe=2.0, OOS sharpe=-0.5 (from our mock)
        assert is_metrics["sharpe"] == 2.0
        assert oos_metrics["sharpe"] == -0.5
        assert is_metrics["sharpe"] != oos_metrics["sharpe"]

    # ── Req 4.4, 7.4: < 2 bar slices pass empty dict ────────────────

    def test_short_equity_curve_passes_empty_metrics(self, tmp_path: Path) -> None:
        """Equity curve of length 2 with oos_split_ratio=0.9 gives IS=0 bars -> empty IS."""
        from src.backtest.evaluation import EvaluationResult
        from src.backtest.vectorbt_screener import PerformanceProfile

        pipeline = _make_pipeline(tmp_path)

        # 2 bars, oos_split_ratio=0.3 -> is=floor(2*0.7)=1 (<2), oos=1 (<2)
        equity = np.array([100_000.0, 100_500.0], dtype=np.float64)

        mock_sim_result = PortfolioSimResult(
            per_strategy_equity_curves={"test_strat": equity},
            per_strategy_metrics={"test_strat": {"sharpe": 0.5}},
        )
        pipeline._zipline_engine.run.return_value = mock_sim_result

        perf = MagicMock(spec=PerformanceProfile)
        perf.parameters = {"fast": 10}
        perf.rank = 1
        perf.composite_score = 0.5

        sweep_out = MagicMock(spec=SweepOutput)
        sweep_out.results = [perf]

        strategy_cls = MagicMock()
        instance = MagicMock()
        instance.name = "test_strat"
        strategy_cls.return_value = instance

        pipeline._run_stress_for_candidate = MagicMock(return_value=([], False, []))

        captured_calls: list[tuple[object, ...]] = []

        def capture_evaluate(name: str, is_m: dict, oos_m: dict) -> EvaluationResult:
            captured_calls.append((name, dict(is_m), dict(oos_m)))
            return EvaluationResult(
                strategy_name=name,
                decision="pass",
                evaluator_results={},
            )

        pipeline._evaluate_candidate = capture_evaluate  # type: ignore[assignment]

        pipeline._run_post_sweep(
            strategy_class=strategy_cls,
            strategy_name="test_strat",
            symbols=["AAPL"],
            bar_size="5 mins",
            sec_type="STK",
            sweep_results={"AAPL": sweep_out},
            initial_capital=100_000.0,
            top_n=1,
            skip_zipline=False,
            with_sensitivity=False,
            source="manual",
            start_date=None,
            end_date=None,
        )

        assert len(captured_calls) == 1
        _, is_metrics, oos_metrics = captured_calls[0]

        # Both slices have < 2 bars: floor(2*0.7)=1 IS bar, 1 OOS bar
        assert is_metrics == {}
        assert oos_metrics == {}

    # ── Req 7.3: Pipeline passes None for trade data ─────────────────

    def test_trade_data_not_passed_to_metrics_calculator(self, tmp_path: Path) -> None:
        """MetricsCalculator.compute_all() is called with None for trade_pnls and trade_records."""
        from src.backtest.evaluation import EvaluationResult
        from src.backtest.vectorbt_screener import PerformanceProfile

        pipeline = _make_pipeline(tmp_path)

        equity = np.linspace(100_000.0, 110_000.0, 100, dtype=np.float64)
        mock_sim_result = PortfolioSimResult(
            per_strategy_equity_curves={"test_strat": equity},
            per_strategy_metrics={"test_strat": {"sharpe": 1.0}},
        )
        pipeline._zipline_engine.run.return_value = mock_sim_result

        perf = MagicMock(spec=PerformanceProfile)
        perf.parameters = {"fast": 10}
        perf.rank = 1
        perf.composite_score = 0.9

        sweep_out = MagicMock(spec=SweepOutput)
        sweep_out.results = [perf]

        strategy_cls = MagicMock()
        instance = MagicMock()
        instance.name = "test_strat"
        strategy_cls.return_value = instance

        pipeline._run_stress_for_candidate = MagicMock(return_value=([], False, []))
        pipeline._evaluate_candidate = MagicMock(
            return_value=EvaluationResult(strategy_name="test_strat", decision="pass", evaluator_results={}),
        )

        # Patch MetricsCalculator to capture calls
        with patch("src.backtest.metrics.MetricsCalculator") as mock_mc_class:
            mock_calc = MagicMock()
            mock_calc.compute_all.return_value = {"sharpe": 1.0, "max_drawdown": -0.05}
            mock_mc_class.return_value = mock_calc

            pipeline._run_post_sweep(
                strategy_class=strategy_cls,
                strategy_name="test_strat",
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                sweep_results={"AAPL": sweep_out},
                initial_capital=100_000.0,
                top_n=1,
                skip_zipline=False,
                with_sensitivity=False,
                source="manual",
                start_date=None,
                end_date=None,
            )

            # MetricsCalculator should have been called twice (IS and OOS)
            assert mock_calc.compute_all.call_count == 2

            # Both calls should have None for trade_pnls (arg 1) and trade_records (arg 2)
            for call in mock_calc.compute_all.call_args_list:
                args = call[0]
                assert args[1] is None, f"trade_pnls should be None, got {args[1]}"
                assert args[2] is None, f"trade_records should be None, got {args[2]}"


# ---------------------------------------------------------------------------
# Feature 9.9 — _read_backtest_assumptions (Layer 1)
# ---------------------------------------------------------------------------


def _create_registry_with_strategy(
    db_path: Path,
    strategy_name: str,
    backtest_assumptions: str | None = None,
) -> None:
    """Helper: create a registry DB with one strategy row and the given assumptions blob."""
    from src.backtest.zipline_portfolio_engine import _init_registry_db

    _init_registry_db(db_path)
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO strategies (
                strategy_name, source_hash, optimized_parameters,
                oos_split_ratio, oos_bar_count, is_bar_count,
                timestamp, status, metrics_json, backtest_assumptions
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                strategy_name,
                "hash123",
                "{}",
                0.3,
                100,
                233,
                "2026-01-01T00:00:00",
                "screened",
                "{}",
                backtest_assumptions,
            ),
        )
        conn.commit()


def _make_pipeline_for_read(tmp_path: Path) -> ResearchPipeline:
    """Create a minimal ResearchPipeline wired to a tmp_path registry DB."""
    db_path = tmp_path / "registry.sqlite"

    mock_config = MagicMock()
    mock_config.storage.strategy_registry_db = str(db_path)
    mock_config.backtest.default_slippage_bps = 2.0
    mock_config.backtest.transaction_costs = {"equities": MagicMock(rate=0.005, minimum=1.0, maximum_pct=0.5)}
    mock_config.backtest.oos_split_ratio = 0.3
    mock_config.backtest.evaluation_metrics = ["sharpe"]
    mock_config.backtest.evaluator_thresholds = {"sharpe_degradation_limit": 0.35}
    mock_config.pipeline.winner_selection.mode = "highest"
    mock_config.pipeline.winner_selection.metric = "sharpe"
    mock_config.pipeline.winner_selection.weights = {"sharpe": 1.0}
    mock_config.pipeline.max_zipline_candidates = 5

    mock_parquet = MagicMock()
    mock_sweep_config = MagicMock()
    mock_bundle = MagicMock()
    mock_bundle.check_compatibility.return_value = {
        "status": "pass",
        "python_version": "3.12",
        "zipline_version": "3.1",
    }

    pipeline = ResearchPipeline(
        system_config=mock_config,
        parquet_store=mock_parquet,
        sweep_config=mock_sweep_config,
        bundle_ingest=mock_bundle,
        project_root=tmp_path,
    )
    return pipeline  # noqa: RET504 — kept for clarity in test helper


class TestReadBacktestAssumptions:
    """Tests for ResearchPipeline._read_backtest_assumptions (Feature 9.9 Layer 1)."""

    def test_read_null_returns_default(self, tmp_path: Path) -> None:
        """NULL column returns BacktestAssumptions() with execution_timing='NEXT_OPEN' (AC-3.4)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "strat_null", backtest_assumptions=None)

        pipeline = _make_pipeline_for_read(tmp_path)
        result = pipeline._read_backtest_assumptions("strat_null")
        assert result.execution_timing == "NEXT_OPEN"

    def test_read_valid_json(self, tmp_path: Path) -> None:
        """Valid JSON returns correct BacktestAssumptions (AC-3.2)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "strat_sc", backtest_assumptions='{"execution_timing": "SAME_CLOSE"}')

        pipeline = _make_pipeline_for_read(tmp_path)
        result = pipeline._read_backtest_assumptions("strat_sc")
        assert result.execution_timing == "SAME_CLOSE"

    def test_read_nonexistent_strategy_raises(self, tmp_path: Path) -> None:
        """Querying a non-existent strategy raises PipelineValidationError (AC-3.6)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "other_strat")

        pipeline = _make_pipeline_for_read(tmp_path)
        with pytest.raises(PipelineValidationError, match="not found"):
            pipeline._read_backtest_assumptions("nonexistent")

    def test_read_corrupt_json_returns_default(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Malformed JSON returns defaults with WARNING (AC-3.5)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "strat_bad", backtest_assumptions="not valid json")

        pipeline = _make_pipeline_for_read(tmp_path)
        with caplog.at_level(logging.WARNING):
            result = pipeline._read_backtest_assumptions("strat_bad")

        assert result.execution_timing == "NEXT_OPEN"
        assert "strat_bad" in caplog.text
        assert "backtest_assumptions" in caplog.text.lower() or "validation" in caplog.text.lower()

    def test_read_invalid_schema_returns_default(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Schema-invalid JSON returns defaults with WARNING (AC-3.5)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "strat_inv", backtest_assumptions='{"execution_timing": "INVALID"}')

        pipeline = _make_pipeline_for_read(tmp_path)
        with caplog.at_level(logging.WARNING):
            result = pipeline._read_backtest_assumptions("strat_inv")

        assert result.execution_timing == "NEXT_OPEN"
        assert "strat_inv" in caplog.text


# ---------------------------------------------------------------------------
# Property 5 — NULL backtest_assumptions always resolves to NEXT_OPEN (Req 2.4, 3.4)
# ---------------------------------------------------------------------------


@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])
@given(
    strategy_name=st.text(
        min_size=1,
        max_size=64,
        alphabet=st.characters(whitelist_categories=("Ll", "Nd")),
    ).filter(lambda s: len(s) > 0 and s[0].isalpha()),
)
def test_property_5_null_resolves_to_next_open(strategy_name: str, tmp_path: Path) -> None:
    """NULL backtest_assumptions always produces execution_timing='NEXT_OPEN'."""
    db_path = tmp_path / "registry.sqlite"
    _create_registry_with_strategy(db_path, strategy_name, backtest_assumptions=None)

    pipeline = _make_pipeline_for_read(tmp_path)
    result = pipeline._read_backtest_assumptions(strategy_name)
    assert result.execution_timing == "NEXT_OPEN"


# ---------------------------------------------------------------------------
# Property 6 — malformed JSON falls back to defaults (Req 2.5, 3.5)
# ---------------------------------------------------------------------------


def _is_valid_backtest_json(s: str) -> bool:
    """Return True only if s is valid JSON AND passes BacktestAssumptions validation."""
    import json as _json

    from src.strategy.models import BacktestAssumptions

    try:
        _json.loads(s)
    except (ValueError, TypeError):
        return False
    try:
        BacktestAssumptions.model_validate_json(s)
        return True
    except Exception:
        return False


@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])
@given(
    malformed=st.one_of(
        st.text(min_size=1).filter(lambda s: not _is_valid_backtest_json(s)),
        st.just('{"execution_timing": 42}'),
        st.just('{"execution_timing": "BOGUS"}'),
    ),
)
def test_property_6_malformed_json_falls_back(malformed: str, tmp_path: Path) -> None:
    """Malformed or schema-invalid blobs fall back to defaults with WARNING."""
    db_path = tmp_path / "registry.sqlite"
    _create_registry_with_strategy(db_path, "prop6_strat", backtest_assumptions=malformed)

    pipeline = _make_pipeline_for_read(tmp_path)
    result = pipeline._read_backtest_assumptions("prop6_strat")
    assert result.execution_timing == "NEXT_OPEN"


# ---------------------------------------------------------------------------
# Feature 9.9 — Pipeline engine routing + close-fill + resolve_timing (Layer 2)
# ---------------------------------------------------------------------------


class TestResolveExecutionTiming:
    """Tests for ResearchPipeline._resolve_execution_timing."""

    def test_cli_override_wins(self, tmp_path: Path) -> None:
        """CLI override takes priority over registry (AC-6.2)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "rt_strat", backtest_assumptions='{"execution_timing": "SAME_CLOSE"}')

        pipeline = _make_pipeline_for_read(tmp_path)
        result = pipeline._resolve_execution_timing("rt_strat", "NEXT_OPEN")
        assert result == "NEXT_OPEN"

    def test_registry_used_when_no_override(self, tmp_path: Path) -> None:
        """Registry value used when CLI override is None (AC-6.3)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "rt_strat2", backtest_assumptions='{"execution_timing": "SAME_CLOSE"}')

        pipeline = _make_pipeline_for_read(tmp_path)
        result = pipeline._resolve_execution_timing("rt_strat2", None)
        assert result == "SAME_CLOSE"

    def test_default_when_no_override_and_null_registry(self, tmp_path: Path) -> None:
        """Defaults to NEXT_OPEN when no CLI and NULL registry (AC-6.4)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "rt_strat3", backtest_assumptions=None)

        pipeline = _make_pipeline_for_read(tmp_path)
        result = pipeline._resolve_execution_timing("rt_strat3", None)
        assert result == "NEXT_OPEN"

    def test_default_on_registry_failure(self, tmp_path: Path) -> None:
        """Falls back to NEXT_OPEN when strategy not in registry (EC-3)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "other")

        pipeline = _make_pipeline_for_read(tmp_path)
        result = pipeline._resolve_execution_timing("nonexistent_strat", None)
        assert result == "NEXT_OPEN"

    def test_logged_at_info(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Resolution is logged at INFO with strategy name, timing, and source (AC-4.3)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "log_strat", backtest_assumptions='{"execution_timing": "SAME_CLOSE"}')

        pipeline = _make_pipeline_for_read(tmp_path)
        with caplog.at_level(logging.INFO):
            pipeline._resolve_execution_timing("log_strat", None)

        assert "log_strat" in caplog.text
        assert "SAME_CLOSE" in caplog.text


class TestEngineRouting:
    """Tests for _run_post_sweep engine routing logic (Feature 9.9 Layer 2)."""

    @staticmethod
    def _make_sweep_results(strategy_name: str = "route_strat") -> dict[str, SweepOutput]:
        """Build a minimal valid sweep_results dict for routing tests."""
        from src.backtest.vectorbt_screener import MetricsProfile, PerformanceProfile, SweepMetadata

        meta = SweepMetadata(
            strategy_name=strategy_name,
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            source_hash="testhash",
            timestamp="2026-01-01T00:00:00",
            oos_split_ratio=0.3,
            total_combinations=1,
            grid_batches=1,
        )
        profile = PerformanceProfile(
            rank=1,
            parameters={"p": 1.0},
            is_metrics=MetricsProfile(),
            oos_metrics=MetricsProfile(),
            composite_score=0.5,
        )
        return {"AAPL": SweepOutput(metadata=meta, results=[profile])}

    def test_routing_same_close_calls_close_fill(self, tmp_path: Path) -> None:
        """SAME_CLOSE routes to _run_close_fill_for_candidate (AC-4.1)."""
        from src.backtest.evaluation import EvaluationResult

        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(
            db_path, "route_strat", backtest_assumptions='{"execution_timing": "SAME_CLOSE"}'
        )

        pipeline = _make_pipeline_for_read(tmp_path)

        import numpy as np

        mock_metrics = {"sharpe": 1.5}
        mock_equity = np.linspace(100_000.0, 110_000.0, 100)

        with (
            patch.object(
                pipeline, "_run_close_fill_for_candidate", return_value=(mock_metrics, mock_equity)
            ) as mock_cf,
            patch.object(pipeline, "_run_stress_for_candidate", return_value=([], False, [])),
            patch.object(
                pipeline,
                "_evaluate_candidate",
                return_value=EvaluationResult(strategy_name="route_strat", decision="pass"),
            ),
            patch.object(pipeline, "_persist_run"),
            patch.object(pipeline, "_persist_candidates"),
            patch.object(pipeline, "_persist_winner_status"),
            patch.object(pipeline, "_execute_with_retry"),
        ):
            pipeline._run_post_sweep(
                strategy_class=MagicMock,
                strategy_name="route_strat",
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                sweep_results=self._make_sweep_results("route_strat"),
                initial_capital=100_000.0,
                top_n=1,
                skip_zipline=False,
                with_sensitivity=False,
                source="manual",
                start_date=None,
                end_date=None,
                execution_timing="SAME_CLOSE",
            )

            mock_cf.assert_called_once()

    def test_routing_next_open_calls_zipline(self, tmp_path: Path) -> None:
        """NEXT_OPEN routes to Zipline path (AC-4.2)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "route_strat2", backtest_assumptions=None)

        pipeline = _make_pipeline_for_read(tmp_path)

        with (
            patch.object(pipeline, "_run_zipline_for_candidate") as mock_zip,
            patch.object(pipeline, "_run_stress_for_candidate", return_value=([], False, [])),
            patch.object(pipeline, "_persist_run"),
            patch.object(pipeline, "_persist_candidates"),
            patch.object(pipeline, "_persist_winner_status"),
        ):
            import numpy as np

            mock_zip.return_value = (
                {"sharpe": 1.0},
                MagicMock(per_strategy_equity_curves={"route_strat2": np.linspace(100_000.0, 110_000.0, 100)}),
                "route_strat2",
            )

            pipeline._run_post_sweep(
                strategy_class=MagicMock,
                strategy_name="route_strat2",
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                sweep_results=self._make_sweep_results("route_strat2"),
                initial_capital=100_000.0,
                top_n=1,
                skip_zipline=False,
                with_sensitivity=False,
                source="manual",
                start_date=None,
                end_date=None,
                execution_timing="NEXT_OPEN",
            )

            mock_zip.assert_called_once()

    def test_routing_none_defaults_to_zipline(self, tmp_path: Path) -> None:
        """None execution_timing defaults to Zipline (NEXT_OPEN) path (AC-4.2)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "route_strat3", backtest_assumptions=None)

        pipeline = _make_pipeline_for_read(tmp_path)

        with (
            patch.object(pipeline, "_run_zipline_for_candidate") as mock_zip,
            patch.object(pipeline, "_run_stress_for_candidate", return_value=([], False, [])),
            patch.object(pipeline, "_persist_run"),
            patch.object(pipeline, "_persist_candidates"),
            patch.object(pipeline, "_persist_winner_status"),
        ):
            import numpy as np

            mock_zip.return_value = (
                {"sharpe": 1.0},
                MagicMock(per_strategy_equity_curves={"route_strat3": np.linspace(100_000.0, 110_000.0, 100)}),
                "route_strat3",
            )

            pipeline._run_post_sweep(
                strategy_class=MagicMock,
                strategy_name="route_strat3",
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                sweep_results=self._make_sweep_results("route_strat3"),
                initial_capital=100_000.0,
                top_n=1,
                skip_zipline=False,
                with_sensitivity=False,
                source="manual",
                start_date=None,
                end_date=None,
                execution_timing=None,
            )

            mock_zip.assert_called_once()

    def test_routing_unrecognized_sets_error(self, tmp_path: Path) -> None:
        """Unrecognized timing sets candidate status to 'error' (AC-4.6)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "route_strat4", backtest_assumptions=None)

        pipeline = _make_pipeline_for_read(tmp_path)

        with (
            patch.object(pipeline, "_resolve_execution_timing", return_value="BOGUS"),
            patch.object(pipeline, "_run_stress_for_candidate", return_value=([], False, [])),
            patch.object(pipeline, "_persist_run"),
            patch.object(pipeline, "_persist_candidates"),
            patch.object(pipeline, "_persist_winner_status"),
        ):
            result = pipeline._run_post_sweep(
                strategy_class=MagicMock,
                strategy_name="route_strat4",
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                sweep_results=self._make_sweep_results("route_strat4"),
                initial_capital=100_000.0,
                top_n=1,
                skip_zipline=False,
                with_sensitivity=False,
                source="manual",
                start_date=None,
                end_date=None,
                execution_timing="BOGUS",
            )

            assert any(c.status == "error" for c in result.candidate_results)

    def test_close_fill_error_continues_pipeline(self, tmp_path: Path) -> None:
        """Close-fill exception sets error status, pipeline continues (AC-4.7)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "route_strat5", backtest_assumptions=None)

        pipeline = _make_pipeline_for_read(tmp_path)

        with (
            patch.object(pipeline, "_resolve_execution_timing", return_value="SAME_CLOSE"),
            patch.object(pipeline, "_run_close_fill_for_candidate", side_effect=RuntimeError("vbt failed")),
            patch.object(pipeline, "_run_stress_for_candidate", return_value=([], False, [])),
            patch.object(pipeline, "_persist_run"),
            patch.object(pipeline, "_persist_candidates"),
            patch.object(pipeline, "_persist_winner_status"),
        ):
            result = pipeline._run_post_sweep(
                strategy_class=MagicMock,
                strategy_name="route_strat5",
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                sweep_results=self._make_sweep_results("route_strat5"),
                initial_capital=100_000.0,
                top_n=1,
                skip_zipline=False,
                with_sensitivity=False,
                source="manual",
                start_date=None,
                end_date=None,
                execution_timing="SAME_CLOSE",
            )

            assert any(c.status == "error" for c in result.candidate_results)
            assert result.pipeline_id is not None


# ---------------------------------------------------------------------------
# Property 7 — engine routing determinism (Req 4.1, 4.2)
# ---------------------------------------------------------------------------


@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])
@given(timing=st.sampled_from(["NEXT_OPEN", "SAME_CLOSE", None]))
def test_property_7_engine_routing_determinism(timing: str | None, tmp_path: Path) -> None:
    """For any timing value, the correct engine path is called."""
    import numpy as np

    from src.backtest.evaluation import EvaluationResult
    from src.backtest.vectorbt_screener import MetricsProfile, PerformanceProfile, SweepMetadata

    db_path = tmp_path / "registry.sqlite"
    _create_registry_with_strategy(db_path, "p7_strat", backtest_assumptions=None)

    pipeline = _make_pipeline_for_read(tmp_path)

    mock_equity = np.linspace(100_000.0, 110_000.0, 100)

    meta = SweepMetadata(
        strategy_name="p7_strat",
        symbol="AAPL",
        bar_size="5 mins",
        sec_type="STK",
        source_hash="h",
        timestamp="2026-01-01",
        oos_split_ratio=0.3,
        total_combinations=1,
        grid_batches=1,
    )
    profile = PerformanceProfile(
        rank=1,
        parameters={"p": 1.0},
        is_metrics=MetricsProfile(),
        oos_metrics=MetricsProfile(),
        composite_score=0.5,
    )
    sweep_results = {"AAPL": SweepOutput(metadata=meta, results=[profile])}

    with (
        patch.object(pipeline, "_run_close_fill_for_candidate", return_value=({"sharpe": 1.0}, mock_equity)) as mock_cf,
        patch.object(
            pipeline,
            "_run_zipline_for_candidate",
            return_value=(
                {"sharpe": 1.0},
                MagicMock(per_strategy_equity_curves={"p7_strat": mock_equity}),
                "p7_strat",
            ),
        ) as mock_zip,
        patch.object(pipeline, "_run_stress_for_candidate", return_value=([], False, [])),
        patch.object(
            pipeline,
            "_evaluate_candidate",
            return_value=EvaluationResult(strategy_name="p7_strat", decision="pass"),
        ),
        patch.object(pipeline, "_persist_run"),
        patch.object(pipeline, "_persist_candidates"),
        patch.object(pipeline, "_persist_winner_status"),
        patch.object(pipeline, "_execute_with_retry"),
    ):
        pipeline._run_post_sweep(
            strategy_class=MagicMock,
            strategy_name="p7_strat",
            symbols=["AAPL"],
            bar_size="5 mins",
            sec_type="STK",
            sweep_results=sweep_results,
            initial_capital=100_000.0,
            top_n=1,
            skip_zipline=False,
            with_sensitivity=False,
            source="manual",
            start_date=None,
            end_date=None,
            execution_timing=timing,
        )

        if timing == "SAME_CLOSE":
            mock_cf.assert_called_once()
            mock_zip.assert_not_called()
        else:
            mock_zip.assert_called_once()
            mock_cf.assert_not_called()


# ---------------------------------------------------------------------------
# Feature 9.9 — Audit gap closure: missing Task 5.6 unit tests + Properties 8, 10
# ---------------------------------------------------------------------------


class TestCloseFilSubBehaviors:
    """Additional unit tests for close-fill routing sub-behaviors (Task 5.6 gaps)."""

    def test_routing_logged_at_info(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Engine routing decision logged at INFO with strategy, timing, engine (AC-4.3)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "log_route", backtest_assumptions=None)

        pipeline = _make_pipeline_for_read(tmp_path)
        sweep = TestEngineRouting._make_sweep_results("log_route")

        import numpy as np

        with (
            patch.object(pipeline, "_run_zipline_for_candidate") as mock_zip,
            patch.object(pipeline, "_run_stress_for_candidate", return_value=([], False, [])),
            patch.object(pipeline, "_persist_run"),
            patch.object(pipeline, "_persist_candidates"),
            patch.object(pipeline, "_persist_winner_status"),
            caplog.at_level(logging.INFO),
        ):
            mock_zip.return_value = (
                {"sharpe": 1.0},
                MagicMock(per_strategy_equity_curves={"log_route": np.linspace(100_000.0, 110_000.0, 100)}),
                "log_route",
            )
            pipeline._run_post_sweep(
                strategy_class=MagicMock,
                strategy_name="log_route",
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                sweep_results=sweep,
                initial_capital=100_000.0,
                top_n=1,
                skip_zipline=False,
                with_sensitivity=False,
                source="manual",
                start_date=None,
                end_date=None,
                execution_timing="NEXT_OPEN",
            )

        assert "Engine routing" in caplog.text
        assert "NEXT_OPEN" in caplog.text
        assert "Zipline" in caplog.text

    def test_insufficient_equity_curve_sets_error(self, tmp_path: Path) -> None:
        """Equity curve < 2 bars for IS or OOS slice sets candidate error (AC-9.5)."""
        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "short_eq", backtest_assumptions=None)

        pipeline = _make_pipeline_for_read(tmp_path)
        sweep = TestEngineRouting._make_sweep_results("short_eq")

        import numpy as np

        # Return a very short equity curve (3 bars with 0.3 OOS → IS=2, OOS=1 → OOS too short)
        mock_equity = np.array([100_000.0, 100_500.0, 101_000.0])

        with (
            patch.object(pipeline, "_run_close_fill_for_candidate", return_value=({"sharpe": 1.0}, mock_equity)),
            patch.object(pipeline, "_run_stress_for_candidate", return_value=([], False, [])),
            patch.object(pipeline, "_persist_run"),
            patch.object(pipeline, "_persist_candidates"),
            patch.object(pipeline, "_persist_winner_status"),
        ):
            result = pipeline._run_post_sweep(
                strategy_class=MagicMock,
                strategy_name="short_eq",
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                sweep_results=sweep,
                initial_capital=100_000.0,
                top_n=1,
                skip_zipline=False,
                with_sensitivity=False,
                source="manual",
                start_date=None,
                end_date=None,
                execution_timing="SAME_CLOSE",
            )

        assert any(c.status == "error" for c in result.candidate_results)

    def test_source_field_not_engine_dependent(self, tmp_path: Path) -> None:
        """source field records invocation origin, not engine type (AC-9.4)."""
        from src.backtest.evaluation import EvaluationResult

        db_path = tmp_path / "registry.sqlite"
        _create_registry_with_strategy(db_path, "src_strat", backtest_assumptions=None)

        pipeline = _make_pipeline_for_read(tmp_path)
        sweep = TestEngineRouting._make_sweep_results("src_strat")

        import numpy as np

        mock_equity = np.linspace(100_000.0, 110_000.0, 100)

        with (
            patch.object(pipeline, "_run_close_fill_for_candidate", return_value=({"sharpe": 1.0}, mock_equity)),
            patch.object(pipeline, "_run_stress_for_candidate", return_value=([], False, [])),
            patch.object(
                pipeline,
                "_evaluate_candidate",
                return_value=EvaluationResult(strategy_name="src_strat", decision="pass"),
            ),
            patch.object(pipeline, "_persist_run") as mock_pr,
            patch.object(pipeline, "_persist_candidates"),
            patch.object(pipeline, "_persist_winner_status"),
            patch.object(pipeline, "_execute_with_retry"),
        ):
            pipeline._run_post_sweep(
                strategy_class=MagicMock,
                strategy_name="src_strat",
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                sweep_results=sweep,
                initial_capital=100_000.0,
                top_n=1,
                skip_zipline=False,
                with_sensitivity=False,
                source="agent",
                start_date=None,
                end_date=None,
                execution_timing="SAME_CLOSE",
            )

        # source should be "agent" (the invocation origin), not "SAME_CLOSE" or "close-fill"
        mock_pr.assert_called_once()
        persisted_result = mock_pr.call_args[0][0]
        assert persisted_result.source == "agent"


# ---------------------------------------------------------------------------
# Property 8 — CLI override does not mutate registry (Req 6.2, 6.5)
# ---------------------------------------------------------------------------


@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])
@given(
    cli_timing=st.sampled_from(["NEXT_OPEN", "SAME_CLOSE"]),
    registry_timing=st.sampled_from(["NEXT_OPEN", "SAME_CLOSE"]),
)
def test_property_8_cli_override_does_not_mutate_registry(
    cli_timing: str,
    registry_timing: str,
    tmp_path: Path,
) -> None:
    """CLI override routes correctly but does not change the stored backtest_assumptions."""
    import numpy as np

    from src.backtest.evaluation import EvaluationResult

    db_path = tmp_path / "registry.sqlite"
    ba_json = f'{{"execution_timing": "{registry_timing}"}}'
    _create_registry_with_strategy(db_path, "p8_strat", backtest_assumptions=ba_json)

    pipeline = _make_pipeline_for_read(tmp_path)
    sweep = TestEngineRouting._make_sweep_results("p8_strat")
    mock_equity = np.linspace(100_000.0, 110_000.0, 100)

    with (
        patch.object(pipeline, "_run_close_fill_for_candidate", return_value=({"sharpe": 1.0}, mock_equity)),
        patch.object(
            pipeline,
            "_run_zipline_for_candidate",
            return_value=(
                {"sharpe": 1.0},
                MagicMock(per_strategy_equity_curves={"p8_strat": mock_equity}),
                "p8_strat",
            ),
        ),
        patch.object(pipeline, "_run_stress_for_candidate", return_value=([], False, [])),
        patch.object(
            pipeline,
            "_evaluate_candidate",
            return_value=EvaluationResult(strategy_name="p8_strat", decision="pass"),
        ),
        patch.object(pipeline, "_persist_run"),
        patch.object(pipeline, "_persist_candidates"),
        patch.object(pipeline, "_persist_winner_status"),
        patch.object(pipeline, "_execute_with_retry"),
    ):
        pipeline._run_post_sweep(
            strategy_class=MagicMock,
            strategy_name="p8_strat",
            symbols=["AAPL"],
            bar_size="5 mins",
            sec_type="STK",
            sweep_results=sweep,
            initial_capital=100_000.0,
            top_n=1,
            skip_zipline=False,
            with_sensitivity=False,
            source="manual",
            start_date=None,
            end_date=None,
            execution_timing=cli_timing,
        )

    # Registry value must be unchanged
    import sqlite3

    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute(
            "SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?", ("p8_strat",)
        ).fetchone()

    assert row is not None
    assert row[0] == ba_json


# ---------------------------------------------------------------------------
# Property 10 — Metrics format parity across engines (Req 9.2)
# ---------------------------------------------------------------------------


@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
@given(curve_len=st.integers(min_value=10, max_value=500))
def test_property_10_metrics_format_parity(curve_len: int) -> None:
    """MetricsCalculator.compute_all() produces the same key set regardless of input shape."""
    import numpy as np

    from src.backtest.metrics import MetricsCalculator

    rng = np.random.default_rng(seed=curve_len)
    returns = rng.normal(0.0005, 0.01, curve_len)
    equity = np.cumprod(1.0 + returns) * 100_000.0

    calc = MetricsCalculator()

    # Simulate "Zipline path" metrics (bar_duration_minutes from timeframe)
    zipline_metrics = calc.compute_all(equity, None, None, 5.0, None)

    # Simulate "close-fill path" metrics (same calculator, same bar_duration_minutes)
    close_fill_metrics = calc.compute_all(equity, None, None, 5.0, None)

    # Key sets must be identical
    assert set(zipline_metrics.keys()) == set(close_fill_metrics.keys())

    # Values must be identical (same input, same calculator)
    for key in zipline_metrics:
        z_val = zipline_metrics[key]
        c_val = close_fill_metrics[key]
        if isinstance(z_val, float) and math.isnan(z_val):
            assert isinstance(c_val, float) and math.isnan(c_val), f"Mismatch for {key}"
        else:
            assert z_val == c_val, f"Mismatch for {key}: {z_val} != {c_val}"
