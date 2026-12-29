# Feature: portfolio-level-risk-policy
# Task 13.5/13.6: Integration tests — scheduler step 6.5, state event types, config orphan warning
"""Integration tests for ``PortfolioRiskPolicy`` wiring into scheduler, state, and config.

Tests verify:
  - Step 6.5 insertion into ``_run_rebalance_cycle()`` with all three outcomes.
  - Exception handling (``PrecisionError``, ``ValidationError``) treated as rejection.
  - ``_VALID_EVENT_TYPES`` contains the two new event types.
  - Config validator warns on orphaned ``strategy_overrides`` keys.

Requirements traced: Feature 8.3, Tasks 13.1-13.6.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from src.core.config import SystemConfig
from src.core.errors import PrecisionError
from src.execution.positions.portfolio_risk import (
    PortfolioValidationResult,
    PortfolioViolation,
)
from src.execution.state.state import StatePersistence
from src.execution.universe.universe_scheduler import (
    UniverseRebalanceScheduler,
    _ActiveUniverseStrategy,
)
from src.strategy.models import PortfolioTarget


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_context(
    *,
    universe_strategies: list[str] | None = None,
) -> MagicMock:
    """Build a mock context with standard config defaults."""
    ctx = MagicMock()
    ctx.config.execution.universe_strategies = universe_strategies or []
    ctx.config.execution.universe_bracket_overrides = {}
    ctx.config.execution.daily_wake_time_et = "15:30"
    ctx.config.execution.order_submission_deadline_et = "15:55"
    ctx.config.execution.snapshot_timeout_sec = 5
    ctx.config.execution.stale_inline_refresh_max = 0
    ctx.config.execution.min_fresh_data_pct = 90.0
    ctx.config.backtest.universe_computation_timeout_sec = 10
    counter = {"val": 5000}

    def _next() -> int:
        v = counter["val"]
        counter["val"] += 1
        return v

    ctx.request_id_dispenser.next = _next
    return ctx


def _make_scheduler(
    *,
    portfolio_risk_policy: Any = None,
    context: MagicMock | None = None,
) -> UniverseRebalanceScheduler:
    """Build a ``UniverseRebalanceScheduler`` with MagicMock dependencies."""
    ctx = context or _make_context()

    em = MagicMock()
    em.is_strategy_registered = MagicMock(return_value=False)
    em.register_strategy = MagicMock()
    em.deregister_strategy = MagicMock()
    em.submit_signal = AsyncMock()

    # Ledger with empty positions by default.
    ledger = MagicMock()
    ledger.get_positions_for_strategy = MagicMock(return_value={})
    em.ledger = ledger

    sp = MagicMock()
    sp.get_state = MagicMock(return_value=None)
    sp.transition_state = MagicMock()
    sp.get_session_state = MagicMock(return_value={"phase": "operational"})
    sp.write_risk_event = MagicMock()
    sp.has_rebalance_for_date = MagicMock(return_value=False)

    ca = MagicMock()
    capital_summary = MagicMock()
    capital_summary.allocated = Decimal("100000")
    ca.get_capital_summary = MagicMock(return_value=capital_summary)
    ca.validate_activation = MagicMock()

    gw = MagicMock()
    gw.register_consumer = MagicMock()
    gw.deregister_consumer = MagicMock()
    gw.request_market_data = AsyncMock()
    gw.cancel_market_data = AsyncMock()

    return UniverseRebalanceScheduler(
        context=ctx,
        execution_manager=em,
        state_persistence=sp,
        capital_allocator=ca,
        parquet_store=MagicMock(),
        gateway=gw,
        kill_switch_event=asyncio.Event(),
        portfolio_risk_policy=portfolio_risk_policy,
    )


def _make_strat(
    name: str = "test_strat",
    consecutive_failures: int = 0,
) -> _ActiveUniverseStrategy:
    """Build an ``_ActiveUniverseStrategy`` for testing."""
    return _ActiveUniverseStrategy(
        instance=MagicMock(),
        name=name,
        universe_symbols=["AAPL", "MSFT"],
        rebalance_frequency="daily",
        min_warmup_bars=5,
        bracket_policy="exempt",
        bracket_config=None,
        consecutive_failures=consecutive_failures,
    )


def _make_portfolio_target(
    positions: dict[str, float] | None = None,
) -> PortfolioTarget:
    """Build a ``PortfolioTarget`` with defaults."""
    return PortfolioTarget(
        positions=positions or {"AAPL": 0.5, "MSFT": 0.3},
        confidence=0.8,
        metadata={"source": "test"},
    )


def _make_accepted_result(target: PortfolioTarget) -> PortfolioValidationResult:
    """Build an accepted ``PortfolioValidationResult``."""
    return PortfolioValidationResult(
        outcome="accepted",
        portfolio_target=target,
        violations=[],
    )


def _make_rejected_result(target: PortfolioTarget) -> PortfolioValidationResult:
    """Build a rejected ``PortfolioValidationResult``."""
    return PortfolioValidationResult(
        outcome="rejected",
        portfolio_target=target,
        violations=[
            PortfolioViolation(
                check_name="weight_sum",
                detail="Weight sum 1.5 exceeds 1.0",
                actual_value=1.5,
                limit_value=1.0,
                symbols=["AAPL", "MSFT"],
            ),
        ],
    )


def _make_truncated_result(original_target: PortfolioTarget) -> PortfolioValidationResult:
    """Build a truncated ``PortfolioValidationResult`` with modified weights."""
    modified = PortfolioTarget(
        positions={"AAPL": 0.3, "MSFT": 0.2},
        confidence=original_target.confidence,
        metadata=original_target.metadata,
    )
    return PortfolioValidationResult(
        outcome="truncated",
        portfolio_target=modified,
        violations=[
            PortfolioViolation(
                check_name="position_weight_cap",
                detail="AAPL weight 0.50 > cap 0.30",
                actual_value=0.5,
                limit_value=0.3,
                symbols=["AAPL"],
            ),
        ],
    )


@dataclass(frozen=True)
class _MockOrderResult:
    """Minimal stand-in for ``OrderResult`` returned by ``submit_signal``."""

    status: str
    order_id: int | None = None
    rejection_reason: str | None = None
    gate_result: Any = None


def _minimal_config_dict(
    *,
    universe_strategies: list[str] | None = None,
    strategy_overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a minimal config dict for ``SystemConfig`` instantiation."""
    return {
        "ibkr": {"port": 7497, "trading_mode": "paper"},
        "storage": {},
        "risk": {
            "portfolio": {
                "strategy_overrides": strategy_overrides or {},
            },
        },
        "capital": {},
        "backtest": {},
        "llm": {},
        "strategy": {},
        "drift": {},
        "logging": {"level": "INFO"},
        "notifications": {},
        "shutdown": {},
        "execution": {
            "universe_strategies": universe_strategies or [],
        },
        "data": {},
    }


# ── Step 6.5 Integration Tests ──────────────────────────────────────────────


class TestPolicyNoneSkipsStepSixFive:
    """When ``portfolio_risk_policy=None``, step 6.5 is a no-op."""

    def test_policy_none_skips_step_6_5(self) -> None:
        sched = _make_scheduler(portfolio_risk_policy=None)
        strat = _make_strat()
        target = _make_portfolio_target()
        shutdown = asyncio.Event()

        # Mock steps 1-6 to reach step 6.5/7.
        sched._is_past_deadline = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._already_rebalanced_today = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._generate_portfolio = AsyncMock(return_value=target)  # type: ignore[method-assign]
        sched._load_universe_data = AsyncMock(return_value={"AAPL": MagicMock()})  # type: ignore[method-assign]
        sched._submit_rebalance_orders = AsyncMock()  # type: ignore[method-assign]

        # Patch snapshot collector to return prices.
        with patch(
            "src.execution.universe.universe_scheduler._SnapshotCollector.collect",
            new_callable=AsyncMock,
            return_value={"AAPL": 150.0, "MSFT": 300.0},
        ):
            asyncio.run(sched._run_rebalance_cycle(strat, shutdown))

        # No policy → no validate() call (nothing to assert on a None policy).
        # Delta computation should have been reached.
        sched._submit_rebalance_orders.assert_called_once()


class TestAcceptedResetsConsecutiveFailures:
    """Accepted outcome resets ``consecutive_failures`` and proceeds to delta."""

    def test_accepted_resets_failures(self) -> None:
        policy = MagicMock()
        target = _make_portfolio_target()
        policy.validate = MagicMock(return_value=_make_accepted_result(target))

        sched = _make_scheduler(portfolio_risk_policy=policy)
        strat = _make_strat(consecutive_failures=2)
        shutdown = asyncio.Event()

        sched._is_past_deadline = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._already_rebalanced_today = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._generate_portfolio = AsyncMock(return_value=target)  # type: ignore[method-assign]
        sched._load_universe_data = AsyncMock(return_value={"AAPL": MagicMock()})  # type: ignore[method-assign]
        sched._submit_rebalance_orders = AsyncMock()  # type: ignore[method-assign]

        with patch(
            "src.execution.universe.universe_scheduler._SnapshotCollector.collect",
            new_callable=AsyncMock,
            return_value={"AAPL": 150.0, "MSFT": 300.0},
        ):
            asyncio.run(sched._run_rebalance_cycle(strat, shutdown))

        assert strat.consecutive_failures == 0
        policy.validate.assert_called_once()
        sched._submit_rebalance_orders.assert_called_once()


class TestRejectedIncrementsFailures:
    """Rejected outcome increments failures, writes risk event, does not proceed to delta."""

    def test_rejected_increments_and_writes_event(self) -> None:
        policy = MagicMock()
        target = _make_portfolio_target()
        policy.validate = MagicMock(return_value=_make_rejected_result(target))

        sched = _make_scheduler(portfolio_risk_policy=policy)
        strat = _make_strat(consecutive_failures=0)
        shutdown = asyncio.Event()

        sched._is_past_deadline = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._already_rebalanced_today = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._generate_portfolio = AsyncMock(return_value=target)  # type: ignore[method-assign]
        sched._load_universe_data = AsyncMock(return_value={"AAPL": MagicMock()})  # type: ignore[method-assign]
        sched._submit_rebalance_orders = AsyncMock()  # type: ignore[method-assign]

        with patch(
            "src.execution.universe.universe_scheduler._SnapshotCollector.collect",
            new_callable=AsyncMock,
            return_value={"AAPL": 150.0, "MSFT": 300.0},
        ):
            asyncio.run(sched._run_rebalance_cycle(strat, shutdown))

        assert strat.consecutive_failures == 1
        sched._submit_rebalance_orders.assert_not_called()

        # Verify write_risk_event called with correct args.
        sp = sched._state_persistence
        sp.write_risk_event.assert_called_once_with(
            strategy_name="test_strat",
            symbol="*",
            event_type="portfolio_risk_rejection",
            reason="Weight sum 1.5 exceeds 1.0",
            severity="WARNING",
        )


class TestTruncatedModifiesTarget:
    """Truncated outcome resets failures, modifies target, writes risk event."""

    def test_truncated_resets_and_uses_modified_target(self) -> None:
        policy = MagicMock()
        original_target = _make_portfolio_target()
        truncated_result = _make_truncated_result(original_target)
        policy.validate = MagicMock(return_value=truncated_result)

        sched = _make_scheduler(portfolio_risk_policy=policy)
        strat = _make_strat(consecutive_failures=1)
        shutdown = asyncio.Event()

        sched._is_past_deadline = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._already_rebalanced_today = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._generate_portfolio = AsyncMock(return_value=original_target)  # type: ignore[method-assign]
        sched._load_universe_data = AsyncMock(return_value={"AAPL": MagicMock()})  # type: ignore[method-assign]
        sched._submit_rebalance_orders = AsyncMock()  # type: ignore[method-assign]

        with patch(
            "src.execution.universe.universe_scheduler._SnapshotCollector.collect",
            new_callable=AsyncMock,
            return_value={"AAPL": 150.0, "MSFT": 300.0},
        ):
            asyncio.run(sched._run_rebalance_cycle(strat, shutdown))

        assert strat.consecutive_failures == 0

        # Verify the modified target was passed to order submission.
        call_args = sched._submit_rebalance_orders.call_args
        submitted_target = call_args.kwargs.get("portfolio_target") or call_args[0][4]
        # The truncated result has modified positions {"AAPL": 0.3, "MSFT": 0.2}
        assert submitted_target.positions == {"AAPL": 0.3, "MSFT": 0.2}

        # Verify risk event.
        sp = sched._state_persistence
        sp.write_risk_event.assert_called_once_with(
            strategy_name="test_strat",
            symbol="*",
            event_type="portfolio_risk_truncation",
            reason="AAPL weight 0.50 > cap 0.30",
            severity="INFO",
        )


class TestPrecisionErrorTreatedAsRejection:
    """``PrecisionError`` from validate() treated as rejection."""

    def test_precision_error_increments_failures(self) -> None:
        policy = MagicMock()
        policy.validate = MagicMock(side_effect=PrecisionError("precision loss", float("nan")))

        sched = _make_scheduler(portfolio_risk_policy=policy)
        strat = _make_strat(consecutive_failures=0)
        shutdown = asyncio.Event()

        sched._is_past_deadline = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._already_rebalanced_today = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._generate_portfolio = AsyncMock(return_value=_make_portfolio_target())  # type: ignore[method-assign]
        sched._load_universe_data = AsyncMock(return_value={"AAPL": MagicMock()})  # type: ignore[method-assign]
        sched._submit_rebalance_orders = AsyncMock()  # type: ignore[method-assign]

        with patch(
            "src.execution.universe.universe_scheduler._SnapshotCollector.collect",
            new_callable=AsyncMock,
            return_value={"AAPL": 150.0, "MSFT": 300.0},
        ):
            asyncio.run(sched._run_rebalance_cycle(strat, shutdown))

        assert strat.consecutive_failures == 1
        sched._submit_rebalance_orders.assert_not_called()


class TestValidationErrorTreatedAsRejection:
    """``pydantic.ValidationError`` from validate() treated as rejection."""

    def test_validation_error_increments_failures(self) -> None:
        policy = MagicMock()
        # Create a real pydantic ValidationError.
        try:
            PortfolioTarget(positions={"X": -1.0}, confidence=0.5, metadata={})
        except ValidationError as exc:
            pydantic_exc = exc
        else:
            pytest.fail("Expected ValidationError from PortfolioTarget")

        policy.validate = MagicMock(side_effect=pydantic_exc)

        sched = _make_scheduler(portfolio_risk_policy=policy)
        strat = _make_strat(consecutive_failures=0)
        shutdown = asyncio.Event()

        sched._is_past_deadline = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._already_rebalanced_today = MagicMock(return_value=False)  # type: ignore[method-assign]
        sched._generate_portfolio = AsyncMock(return_value=_make_portfolio_target())  # type: ignore[method-assign]
        sched._load_universe_data = AsyncMock(return_value={"AAPL": MagicMock()})  # type: ignore[method-assign]
        sched._submit_rebalance_orders = AsyncMock()  # type: ignore[method-assign]

        with patch(
            "src.execution.universe.universe_scheduler._SnapshotCollector.collect",
            new_callable=AsyncMock,
            return_value={"AAPL": 150.0, "MSFT": 300.0},
        ):
            asyncio.run(sched._run_rebalance_cycle(strat, shutdown))

        assert strat.consecutive_failures == 1
        sched._submit_rebalance_orders.assert_not_called()


# ── State Persistence Event Type Tests ───────────────────────────────────────


class TestStatePersistenceEventTypes:
    """``_VALID_EVENT_TYPES`` contains both new portfolio risk event types."""

    def test_portfolio_risk_rejection_in_valid_types(self) -> None:
        assert "portfolio_risk_rejection" in StatePersistence._VALID_EVENT_TYPES

    def test_portfolio_risk_truncation_in_valid_types(self) -> None:
        assert "portfolio_risk_truncation" in StatePersistence._VALID_EVENT_TYPES

    def test_valid_event_types_has_10_entries(self) -> None:
        assert len(StatePersistence._VALID_EVENT_TYPES) == 10


# ── Config Orphan Warning Tests ──────────────────────────────────────────────


class TestOrphanedOverrideWarning:
    """Config validator warns on orphaned ``strategy_overrides`` keys."""

    def test_orphaned_override_warning_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        config_dict = _minimal_config_dict(
            universe_strategies=["real_strat"],
            strategy_overrides={"unknown_strat": {}},
        )
        with caplog.at_level(logging.WARNING):
            SystemConfig.model_validate(config_dict)

        orphan_messages = [
            r for r in caplog.records if "unknown_strat" in r.message and "override will be unused" in r.message
        ]
        assert len(orphan_messages) >= 1

    def test_matching_override_no_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        config_dict = _minimal_config_dict(
            universe_strategies=["real_strat"],
            strategy_overrides={"real_strat": {}},
        )
        with caplog.at_level(logging.WARNING):
            SystemConfig.model_validate(config_dict)

        orphan_messages = [r for r in caplog.records if "override will be unused" in r.message]
        assert len(orphan_messages) == 0


# ── Package Export Tests ─────────────────────────────────────────────────────


class TestPackageExports:
    """Verify ``src.execution.__init__`` exports the three new names."""

    def test_portfolio_risk_policy_exported(self) -> None:
        from src.execution import PortfolioRiskPolicy

        assert PortfolioRiskPolicy is not None

    def test_portfolio_validation_result_exported(self) -> None:
        from src.execution import PortfolioValidationResult

        assert PortfolioValidationResult is not None

    def test_portfolio_violation_exported(self) -> None:
        from src.execution import PortfolioViolation

        assert PortfolioViolation is not None

    def test_all_has_45_entries(self) -> None:
        import src.execution as ex

        assert len(ex.__all__) == 45


class TestDispatchCheckUnknownName:
    """Cover the fallback ``return (None, None)`` in ``_dispatch_check_with_modify``."""

    def test_unknown_check_name_returns_none_none(self) -> None:
        from decimal import Decimal

        from src.execution.positions.portfolio_risk import PortfolioRiskPolicy, _ResolvedPortfolioConfig

        config = SystemConfig.model_validate(_minimal_config_dict())
        ledger = MagicMock()
        ledger.get_positions_for_strategy = MagicMock(return_value={})

        policy = PortfolioRiskPolicy(config, ledger)

        resolved = _ResolvedPortfolioConfig(
            violation_policy="truncate",
            max_position_weight=Decimal("0.30"),
            max_sector_weight=Decimal("0.40"),
            max_turnover=Decimal("0.50"),
            max_new_positions=10,
            position_cap_enabled=True,
            sector_cap_enabled=True,
            turnover_enabled=True,
            new_positions_enabled=True,
        )

        result = policy._dispatch_check_with_modify(
            check_name="nonexistent_check",
            positions={"AAPL": 0.5},
            resolved=resolved,
            policy="truncate",
            strategy_name="test",
            current_weights={},
            portfolio_equity=Decimal("100000"),
            metadata={},
        )
        assert result == (None, None)
