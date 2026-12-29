"""Unit tests for src/execution/portfolio_risk.py — Layers 1 and 3.

Covers:
  - Layer 1: frozen dataclass construction and immutability tests.
  - Layer 3: PortfolioRiskPolicy constructor and private helper methods.
"""

import dataclasses
import logging
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from src.core.config import (
    SystemConfig,
)
from src.execution.positions.portfolio_risk import (
    PortfolioRiskPolicy,
    PortfolioValidationResult,
    PortfolioViolation,
    _ResolvedPortfolioConfig,
)
from src.strategy.models import PortfolioTarget


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _make_config(
    *,
    max_position_weight_pct: float = 100.0,
    max_sector_weight_pct: float = 100.0,
    max_turnover_pct: float = 200.0,
    max_new_positions: int = 500,
    violation_policy: str = "warn",
    strategy_overrides: dict | None = None,
) -> SystemConfig:
    """Build a SystemConfig with custom portfolio risk settings."""
    portfolio_data: dict = {
        "violation_policy": violation_policy,
        "max_position_weight_pct": max_position_weight_pct,
        "max_sector_weight_pct": max_sector_weight_pct,
        "max_turnover_pct": max_turnover_pct,
        "max_new_positions": max_new_positions,
    }
    if strategy_overrides is not None:
        portfolio_data["strategy_overrides"] = strategy_overrides
    return SystemConfig.model_validate(
        {
            "ibkr": {"port": 7497, "trading_mode": "paper"},
            "risk": {"portfolio": portfolio_data},
        }
    )


def _make_virtual_position(
    *,
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    side: str = "LONG",
    quantity: Decimal = Decimal("100"),
    avg_entry_price: Decimal = Decimal("150.00"),
) -> MagicMock:
    """Create a mock VirtualPosition with the specified fields."""
    pos = MagicMock()
    pos.strategy_name = strategy_name
    pos.symbol = symbol
    pos.side = side
    pos.quantity = quantity
    pos.avg_entry_price = avg_entry_price
    return pos


def _make_ledger(positions: dict[str, dict] | None = None) -> MagicMock:
    """Create a mock VirtualLedger.

    ``positions`` maps ``strategy_name`` → ``{symbol: VirtualPosition_mock}``.
    """
    ledger = MagicMock()
    _store = positions or {}

    def _get_positions_for_strategy(strategy_name: str) -> dict:
        return dict(_store.get(strategy_name, {}))

    ledger.get_positions_for_strategy = MagicMock(side_effect=_get_positions_for_strategy)
    return ledger


def _make_portfolio_target(
    positions: dict[str, float] | None = None,
    confidence: float = 0.8,
    metadata: dict | None = None,
) -> PortfolioTarget:
    """Create a PortfolioTarget with sensible defaults."""
    return PortfolioTarget(
        positions=positions or {"AAPL": 0.5, "MSFT": 0.3},
        confidence=confidence,
        metadata=metadata or {},
    )


# ═══════════════════════════════════════════════════════════════════════════
#  LAYER 1 — Frozen Dataclass Tests
# ═══════════════════════════════════════════════════════════════════════════


class TestPortfolioViolationDataclass:
    """PortfolioViolation construction, immutability, and valid check_names."""

    def test_construction_valid(self) -> None:
        v = PortfolioViolation(
            check_name="weight_sum",
            detail="Sum exceeds 1.0",
            actual_value=1.05,
            limit_value=1.0,
            symbols=["AAPL", "MSFT"],
        )
        assert v.check_name == "weight_sum"
        assert v.detail == "Sum exceeds 1.0"
        assert v.actual_value == 1.05
        assert v.limit_value == 1.0
        assert v.symbols == ["AAPL", "MSFT"]

    def test_frozen_raises_on_mutation(self) -> None:
        v = PortfolioViolation(
            check_name="weight_sum",
            detail="test",
            actual_value=1.0,
            limit_value=1.0,
            symbols=[],
        )
        with pytest.raises(dataclasses.FrozenInstanceError):
            v.check_name = "other"  # type: ignore[misc]

    @pytest.mark.parametrize(
        "check_name",
        ["weight_sum", "position_weight_cap", "sector_cap", "turnover", "max_new_positions"],
    )
    def test_all_valid_check_names(self, check_name: str) -> None:
        v = PortfolioViolation(
            check_name=check_name,
            detail="test",
            actual_value=0.5,
            limit_value=0.3,
            symbols=["A"],
        )
        assert v.check_name == check_name


class TestPortfolioValidationResultDataclass:
    """PortfolioValidationResult construction, immutability, and outcomes."""

    def test_accepted_outcome(self) -> None:
        pt = _make_portfolio_target()
        r = PortfolioValidationResult(
            outcome="accepted",
            portfolio_target=pt,
            violations=[],
        )
        assert r.outcome == "accepted"
        assert r.portfolio_target is pt
        assert r.violations == []

    def test_rejected_outcome(self) -> None:
        pt = _make_portfolio_target()
        v = PortfolioViolation(
            check_name="weight_sum",
            detail="sum too high",
            actual_value=1.1,
            limit_value=1.0,
            symbols=[],
        )
        r = PortfolioValidationResult(
            outcome="rejected",
            portfolio_target=pt,
            violations=[v],
        )
        assert r.outcome == "rejected"
        assert len(r.violations) == 1

    def test_truncated_outcome_stores_modified_portfolio(self) -> None:
        original = _make_portfolio_target(positions={"AAPL": 0.6, "MSFT": 0.3})
        modified = _make_portfolio_target(positions={"AAPL": 0.4, "MSFT": 0.3})
        r = PortfolioValidationResult(
            outcome="truncated",
            portfolio_target=modified,
            violations=[],
        )
        assert r.outcome == "truncated"
        assert r.portfolio_target.positions["AAPL"] == 0.4
        assert r.portfolio_target is not original

    @pytest.mark.parametrize("outcome", ["accepted", "rejected", "truncated"])
    def test_all_valid_outcomes(self, outcome: str) -> None:
        pt = _make_portfolio_target()
        r = PortfolioValidationResult(
            outcome=outcome,
            portfolio_target=pt,
            violations=[],
        )
        assert r.outcome == outcome

    def test_frozen_raises_on_mutation(self) -> None:
        pt = _make_portfolio_target()
        r = PortfolioValidationResult(outcome="accepted", portfolio_target=pt, violations=[])
        with pytest.raises(dataclasses.FrozenInstanceError):
            r.outcome = "rejected"  # type: ignore[misc]


class TestResolvedPortfolioConfigDataclass:
    """_ResolvedPortfolioConfig construction, immutability, and enabled flags."""

    def test_construction_with_decimal_thresholds(self) -> None:
        rc = _ResolvedPortfolioConfig(
            violation_policy="reject",
            max_position_weight=Decimal("0.10"),
            max_sector_weight=Decimal("0.25"),
            max_turnover=Decimal("0.50"),
            max_new_positions=5,
            position_cap_enabled=True,
            sector_cap_enabled=True,
            turnover_enabled=True,
            new_positions_enabled=True,
        )
        assert rc.violation_policy == "reject"
        assert rc.max_position_weight == Decimal("0.10")
        assert rc.max_new_positions == 5

    def test_position_cap_enabled_when_below_one(self) -> None:
        rc = _ResolvedPortfolioConfig(
            violation_policy="warn",
            max_position_weight=Decimal("0.99"),
            max_sector_weight=Decimal("1"),
            max_turnover=Decimal("2"),
            max_new_positions=500,
            position_cap_enabled=True,
            sector_cap_enabled=False,
            turnover_enabled=False,
            new_positions_enabled=False,
        )
        assert rc.position_cap_enabled is True

    def test_position_cap_disabled_when_equal_to_one(self) -> None:
        rc = _ResolvedPortfolioConfig(
            violation_policy="warn",
            max_position_weight=Decimal("1"),
            max_sector_weight=Decimal("1"),
            max_turnover=Decimal("2"),
            max_new_positions=500,
            position_cap_enabled=False,
            sector_cap_enabled=False,
            turnover_enabled=False,
            new_positions_enabled=False,
        )
        assert rc.position_cap_enabled is False

    def test_sector_cap_enabled_boundary(self) -> None:
        rc_enabled = _ResolvedPortfolioConfig(
            violation_policy="warn",
            max_position_weight=Decimal("1"),
            max_sector_weight=Decimal("0.999"),
            max_turnover=Decimal("2"),
            max_new_positions=500,
            position_cap_enabled=False,
            sector_cap_enabled=True,
            turnover_enabled=False,
            new_positions_enabled=False,
        )
        assert rc_enabled.sector_cap_enabled is True

    def test_turnover_enabled_when_below_two(self) -> None:
        rc = _ResolvedPortfolioConfig(
            violation_policy="warn",
            max_position_weight=Decimal("1"),
            max_sector_weight=Decimal("1"),
            max_turnover=Decimal("1.99"),
            max_new_positions=500,
            position_cap_enabled=False,
            sector_cap_enabled=False,
            turnover_enabled=True,
            new_positions_enabled=False,
        )
        assert rc.turnover_enabled is True

    def test_turnover_disabled_when_equal_to_two(self) -> None:
        rc = _ResolvedPortfolioConfig(
            violation_policy="warn",
            max_position_weight=Decimal("1"),
            max_sector_weight=Decimal("1"),
            max_turnover=Decimal("2"),
            max_new_positions=500,
            position_cap_enabled=False,
            sector_cap_enabled=False,
            turnover_enabled=False,
            new_positions_enabled=False,
        )
        assert rc.turnover_enabled is False

    def test_new_positions_enabled_when_below_500(self) -> None:
        rc = _ResolvedPortfolioConfig(
            violation_policy="warn",
            max_position_weight=Decimal("1"),
            max_sector_weight=Decimal("1"),
            max_turnover=Decimal("2"),
            max_new_positions=499,
            position_cap_enabled=False,
            sector_cap_enabled=False,
            turnover_enabled=False,
            new_positions_enabled=True,
        )
        assert rc.new_positions_enabled is True

    def test_new_positions_disabled_when_equal_to_500(self) -> None:
        rc = _ResolvedPortfolioConfig(
            violation_policy="warn",
            max_position_weight=Decimal("1"),
            max_sector_weight=Decimal("1"),
            max_turnover=Decimal("2"),
            max_new_positions=500,
            position_cap_enabled=False,
            sector_cap_enabled=False,
            turnover_enabled=False,
            new_positions_enabled=False,
        )
        assert rc.new_positions_enabled is False

    def test_frozen_raises_on_mutation(self) -> None:
        rc = _ResolvedPortfolioConfig(
            violation_policy="warn",
            max_position_weight=Decimal("1"),
            max_sector_weight=Decimal("1"),
            max_turnover=Decimal("2"),
            max_new_positions=500,
            position_cap_enabled=False,
            sector_cap_enabled=False,
            turnover_enabled=False,
            new_positions_enabled=False,
        )
        with pytest.raises(dataclasses.FrozenInstanceError):
            rc.violation_policy = "reject"  # type: ignore[misc]


# ═══════════════════════════════════════════════════════════════════════════
#  LAYER 3 — Constructor and Private Helper Tests
# ═══════════════════════════════════════════════════════════════════════════


class TestPortfolioRiskPolicyConstructor:
    """PortfolioRiskPolicy.__init__ pre-converts thresholds to Decimal."""

    def test_default_config_all_disabled(self) -> None:
        config = _make_config()
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)

        assert policy._global_max_position_weight == Decimal("1")
        assert policy._global_max_sector_weight == Decimal("1")
        assert policy._global_max_turnover == Decimal("2")
        assert policy._global_violation_policy == "warn"
        assert policy._global_max_new_positions == 500
        assert policy._global_position_cap_enabled is False
        assert policy._global_sector_cap_enabled is False
        assert policy._global_turnover_enabled is False
        assert policy._global_new_positions_enabled is False

    def test_custom_config_enables_checks(self) -> None:
        config = _make_config(
            max_position_weight_pct=10.0,
            max_sector_weight_pct=25.0,
            max_turnover_pct=50.0,
            max_new_positions=3,
            violation_policy="reject",
        )
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)

        assert policy._global_max_position_weight == Decimal("0.1")
        assert policy._global_max_sector_weight == Decimal("0.25")
        assert policy._global_max_turnover == Decimal("0.5")
        assert policy._global_violation_policy == "reject"
        assert policy._global_max_new_positions == 3
        assert policy._global_position_cap_enabled is True
        assert policy._global_sector_cap_enabled is True
        assert policy._global_turnover_enabled is True
        assert policy._global_new_positions_enabled is True


# ── _resolve_config tests ────────────────────────────────────────────────────


class TestResolveConfig:
    """_resolve_config merges per-strategy overrides with global defaults."""

    def test_no_override_returns_global(self) -> None:
        config = _make_config(max_position_weight_pct=10.0, violation_policy="reject")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)

        resolved = policy._resolve_config("unknown_strategy")
        assert resolved.violation_policy == "reject"
        assert resolved.max_position_weight == Decimal("0.1")
        assert resolved.position_cap_enabled is True

    def test_partial_override_position_weight_only(self) -> None:
        config = _make_config(
            max_position_weight_pct=50.0,
            max_sector_weight_pct=40.0,
            violation_policy="warn",
            strategy_overrides={
                "my_strat": {"max_position_weight_pct": 20.0},
            },
        )
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)

        resolved = policy._resolve_config("my_strat")
        # Overridden
        assert resolved.max_position_weight == Decimal("0.2")
        assert resolved.position_cap_enabled is True
        # Inherited from global
        assert resolved.max_sector_weight == Decimal("0.4")
        assert resolved.sector_cap_enabled is True
        assert resolved.violation_policy == "warn"

    def test_full_override_all_fields(self) -> None:
        config = _make_config(
            max_position_weight_pct=50.0,
            max_sector_weight_pct=40.0,
            max_turnover_pct=80.0,
            max_new_positions=10,
            violation_policy="warn",
            strategy_overrides={
                "full": {
                    "violation_policy": "truncate",
                    "max_position_weight_pct": 5.0,
                    "max_sector_weight_pct": 15.0,
                    "max_turnover_pct": 30.0,
                    "max_new_positions": 2,
                },
            },
        )
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)

        resolved = policy._resolve_config("full")
        assert resolved.violation_policy == "truncate"
        assert resolved.max_position_weight == Decimal("0.05")
        assert resolved.max_sector_weight == Decimal("0.15")
        assert resolved.max_turnover == Decimal("0.3")
        assert resolved.max_new_positions == 2
        assert resolved.position_cap_enabled is True
        assert resolved.sector_cap_enabled is True
        assert resolved.turnover_enabled is True
        assert resolved.new_positions_enabled is True

    def test_override_policy_only(self) -> None:
        config = _make_config(
            violation_policy="warn",
            strategy_overrides={
                "pol_strat": {"violation_policy": "reject"},
            },
        )
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)

        resolved = policy._resolve_config("pol_strat")
        assert resolved.violation_policy == "reject"
        # All thresholds remain at global defaults
        assert resolved.max_position_weight == Decimal("1")


# ── _validate_snapshot_prices tests ──────────────────────────────────────────


class TestValidateSnapshotPrices:
    """_validate_snapshot_prices filters NaN, Inf, zero, negative prices."""

    def _make_policy(self) -> PortfolioRiskPolicy:
        return PortfolioRiskPolicy(_make_config(), _make_ledger())

    def test_all_valid_prices_retained(self) -> None:
        policy = self._make_policy()
        prices = {"AAPL": 150.0, "MSFT": 300.0}
        result = policy._validate_snapshot_prices(prices)
        assert len(result) == 2
        assert result["AAPL"] == Decimal("150.0")
        assert result["MSFT"] == Decimal("300.0")

    def test_nan_excluded(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            result = policy._validate_snapshot_prices({"AAPL": float("nan")})
        assert "AAPL" not in result
        assert "not convertible" in caplog.text

    def test_inf_excluded(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            result = policy._validate_snapshot_prices({"AAPL": float("inf")})
        assert "AAPL" not in result
        assert "not convertible" in caplog.text

    def test_negative_inf_excluded(self) -> None:
        policy = self._make_policy()
        result = policy._validate_snapshot_prices({"AAPL": float("-inf")})
        assert "AAPL" not in result

    def test_zero_excluded(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            result = policy._validate_snapshot_prices({"AAPL": 0.0})
        assert "AAPL" not in result
        assert "non-positive" in caplog.text

    def test_negative_price_excluded(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            result = policy._validate_snapshot_prices({"AAPL": -10.0})
        assert "AAPL" not in result
        assert "non-positive" in caplog.text

    def test_mixed_valid_and_invalid(self) -> None:
        policy = self._make_policy()
        prices = {
            "AAPL": 150.0,
            "BAD_NAN": float("nan"),
            "MSFT": 300.0,
            "BAD_ZERO": 0.0,
            "GOOG": 2800.0,
            "BAD_NEG": -5.0,
        }
        result = policy._validate_snapshot_prices(prices)
        assert set(result.keys()) == {"AAPL", "MSFT", "GOOG"}


# ── _build_sector_map tests ─────────────────────────────────────────────────


class TestBuildSectorMap:
    """_build_sector_map extracts sector classification from metadata."""

    def _make_policy(self) -> PortfolioRiskPolicy:
        return PortfolioRiskPolicy(_make_config(), _make_ledger())

    def test_valid_sector_map(self) -> None:
        policy = self._make_policy()
        metadata = {"sector_map": {"AAPL": "Technology", "MSFT": "Technology"}}
        result = policy._build_sector_map(metadata, {"AAPL", "MSFT"}, "test")
        assert result == {"AAPL": "Technology", "MSFT": "Technology"}

    def test_missing_sector_map_key_returns_none(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            result = policy._build_sector_map({}, {"AAPL"}, "test")
        assert result is None
        assert "no sector_map" in caplog.text

    def test_empty_dict_returns_none(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            result = policy._build_sector_map({"sector_map": {}}, {"AAPL"}, "test")
        assert result is None

    def test_non_dict_value_returns_none(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            result = policy._build_sector_map({"sector_map": "not a dict"}, {"AAPL"}, "test")
        assert result is None

    def test_symbol_not_in_sector_map_classified_unclassified(self) -> None:
        policy = self._make_policy()
        metadata = {"sector_map": {"MSFT": "Technology"}}
        result = policy._build_sector_map(metadata, {"AAPL", "MSFT"}, "test")
        assert result is not None
        assert result["AAPL"] == "_unclassified"
        assert result["MSFT"] == "Technology"

    def test_non_string_sector_value_reclassified(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        metadata = {"sector_map": {"AAPL": 123, "MSFT": None, "GOOG": ""}}
        with caplog.at_level(logging.WARNING):
            result = policy._build_sector_map(metadata, {"AAPL", "MSFT", "GOOG"}, "test")
        assert result is not None
        assert result["AAPL"] == "_unclassified"
        assert result["MSFT"] == "_unclassified"
        assert result["GOOG"] == "_unclassified"
        assert "invalid sector value" in caplog.text


# ── _compute_current_weights tests ──────────────────────────────────────────


class TestComputeCurrentWeights:
    """_compute_current_weights computes position weights from ledger."""

    def test_no_positions_returns_empty(self) -> None:
        config = _make_config()
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)

        weights = policy._compute_current_weights(
            "test_strat",
            {"AAPL": Decimal("150.0")},
            Decimal("100000"),
        )
        assert weights == {}

    def test_one_long_position_correct_weight(self) -> None:
        pos = _make_virtual_position(
            strategy_name="test_strat",
            symbol="AAPL",
            quantity=Decimal("100"),
        )
        config = _make_config()
        ledger = _make_ledger({"test_strat": {"AAPL": pos}})
        policy = PortfolioRiskPolicy(config, ledger)

        prices = {"AAPL": Decimal("150.0")}
        weights = policy._compute_current_weights("test_strat", prices, Decimal("100000"))

        # 100 * 150 / 100000 = 0.15
        expected = Decimal("100") * Decimal("150.0") / Decimal("100000")
        assert weights["AAPL"] == expected

    def test_flat_position_excluded(self) -> None:
        pos = _make_virtual_position(
            strategy_name="test_strat",
            symbol="AAPL",
            quantity=Decimal("0"),
            side="FLAT",
        )
        config = _make_config()
        ledger = _make_ledger({"test_strat": {"AAPL": pos}})
        policy = PortfolioRiskPolicy(config, ledger)

        weights = policy._compute_current_weights(
            "test_strat",
            {"AAPL": Decimal("150.0")},
            Decimal("100000"),
        )
        assert "AAPL" not in weights

    def test_missing_price_excluded_with_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        pos = _make_virtual_position(
            strategy_name="test_strat",
            symbol="AAPL",
            quantity=Decimal("100"),
        )
        config = _make_config()
        ledger = _make_ledger({"test_strat": {"AAPL": pos}})
        policy = PortfolioRiskPolicy(config, ledger)

        with caplog.at_level(logging.WARNING):
            weights = policy._compute_current_weights("test_strat", {}, Decimal("100000"))
        assert "AAPL" not in weights
        assert "no validated price" in caplog.text

    def test_zero_equity_returns_empty(self) -> None:
        pos = _make_virtual_position(
            strategy_name="test_strat",
            symbol="AAPL",
            quantity=Decimal("100"),
        )
        config = _make_config()
        ledger = _make_ledger({"test_strat": {"AAPL": pos}})
        policy = PortfolioRiskPolicy(config, ledger)

        weights = policy._compute_current_weights(
            "test_strat",
            {"AAPL": Decimal("150.0")},
            Decimal("0"),
        )
        assert weights == {}

    def test_negative_equity_returns_empty(self) -> None:
        pos = _make_virtual_position(
            strategy_name="test_strat",
            symbol="AAPL",
            quantity=Decimal("100"),
        )
        config = _make_config()
        ledger = _make_ledger({"test_strat": {"AAPL": pos}})
        policy = PortfolioRiskPolicy(config, ledger)

        weights = policy._compute_current_weights(
            "test_strat",
            {"AAPL": Decimal("150.0")},
            Decimal("-1000"),
        )
        assert weights == {}

    def test_short_position_uses_abs_quantity(self) -> None:
        pos = _make_virtual_position(
            strategy_name="test_strat",
            symbol="AAPL",
            quantity=Decimal("-50"),
            side="SHORT",
        )
        config = _make_config()
        ledger = _make_ledger({"test_strat": {"AAPL": pos}})
        policy = PortfolioRiskPolicy(config, ledger)

        prices = {"AAPL": Decimal("200.0")}
        weights = policy._compute_current_weights("test_strat", prices, Decimal("100000"))

        # abs(-50) * 200 / 100000 = 0.10
        expected = Decimal("50") * Decimal("200.0") / Decimal("100000")
        assert weights["AAPL"] == expected


# ═══════════════════════════════════════════════════════════════════════════
#  LAYER 4 — Individual Constraint Check Tests
# ═══════════════════════════════════════════════════════════════════════════


class TestCheckWeightSum:
    """_check_weight_sum: policy-independent, always-rejects."""

    def _make_policy(
        self,
        *,
        ledger: MagicMock | None = None,
    ) -> PortfolioRiskPolicy:
        return PortfolioRiskPolicy(_make_config(), ledger or _make_ledger())

    def test_exact_one_passes(self) -> None:
        policy = self._make_policy()
        result = policy._check_weight_sum({"A": 0.5, "B": 0.5}, "s")
        assert result is None

    def test_within_epsilon_passes(self) -> None:
        # 1.0 + 1e-10 is within epsilon (1e-9)
        policy = self._make_policy()
        result = policy._check_weight_sum({"A": 1.0 + 1e-10}, "s")
        assert result is None

    def test_exceeds_epsilon_violates(self) -> None:
        policy = self._make_policy()
        result = policy._check_weight_sum({"A": 0.5, "B": 0.5 + 2e-9}, "s")
        assert result is not None
        assert result.check_name == "weight_sum"

    def test_half_passes(self) -> None:
        policy = self._make_policy()
        result = policy._check_weight_sum({"A": 0.5}, "s")
        assert result is None

    def test_empty_positions_passes(self) -> None:
        policy = self._make_policy()
        result = policy._check_weight_sum({}, "s")
        assert result is None

    def test_zero_weights_excluded(self) -> None:
        policy = self._make_policy()
        result = policy._check_weight_sum({"A": 0.0, "B": 0.5}, "s")
        assert result is None

    def test_nan_weight_returns_precision_error(self) -> None:
        policy = self._make_policy()
        result = policy._check_weight_sum({"BAD": float("nan"), "A": 0.5}, "s")
        assert result is not None
        assert result.check_name == "weight_sum"
        assert "weight_precision_error" in result.detail
        assert "BAD" in result.detail

    def test_inf_weight_returns_precision_error(self) -> None:
        policy = self._make_policy()
        result = policy._check_weight_sum({"INF": float("inf")}, "s")
        assert result is not None
        assert "weight_precision_error" in result.detail

    def test_violation_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            result = policy._check_weight_sum({"A": 0.6, "B": 0.5}, "s")
        assert result is not None
        assert "weight sum" in caplog.text.lower() or "exceeds" in caplog.text.lower()


class TestCheckPositionWeightCap:
    """_check_position_weight_cap: reject/truncate/warn policies."""

    def _make_policy(self) -> PortfolioRiskPolicy:
        return PortfolioRiskPolicy(_make_config(), _make_ledger())

    def test_all_within_cap_no_violation(self) -> None:
        policy = self._make_policy()
        modified, violation = policy._check_position_weight_cap(
            {"A": 0.1, "B": 0.2},
            Decimal("0.3"),
            "reject",
            "s",
        )
        assert modified is None
        assert violation is None

    def test_one_exceeds_reject(self) -> None:
        policy = self._make_policy()
        modified, violation = policy._check_position_weight_cap(
            {"A": 0.5},
            Decimal("0.3"),
            "reject",
            "s",
        )
        assert modified is None
        assert violation is not None
        assert violation.check_name == "position_weight_cap"
        assert "A" in violation.symbols

    def test_one_exceeds_truncate(self) -> None:
        policy = self._make_policy()
        modified, violation = policy._check_position_weight_cap(
            {"A": 0.5, "B": 0.1},
            Decimal("0.3"),
            "truncate",
            "s",
        )
        assert modified is not None
        assert modified["A"] == float(Decimal("0.3"))
        assert modified["B"] == 0.1
        assert violation is not None

    def test_one_exceeds_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            modified, violation = policy._check_position_weight_cap(
                {"A": 0.5},
                Decimal("0.3"),
                "warn",
                "s",
            )
        assert modified is None
        assert violation is not None
        assert "A" in caplog.text

    def test_multiple_exceed_reject_first_alphabetical(self) -> None:
        policy = self._make_policy()
        _, violation = policy._check_position_weight_cap(
            {"B": 0.5, "A": 0.5},
            Decimal("0.3"),
            "reject",
            "s",
        )
        assert violation is not None
        assert violation.symbols == ["A"]

    def test_multiple_exceed_truncate_all_capped(self) -> None:
        policy = self._make_policy()
        modified, violation = policy._check_position_weight_cap(
            {"A": 0.5, "B": 0.4},
            Decimal("0.3"),
            "truncate",
            "s",
        )
        assert modified is not None
        assert modified["A"] == float(Decimal("0.3"))
        assert modified["B"] == float(Decimal("0.3"))
        assert violation is not None
        assert sorted(violation.symbols) == ["A", "B"]

    def test_equal_to_cap_not_violation(self) -> None:
        policy = self._make_policy()
        modified, violation = policy._check_position_weight_cap(
            {"A": 0.3},
            Decimal("0.3"),
            "reject",
            "s",
        )
        assert modified is None
        assert violation is None

    def test_zero_weight_skipped(self) -> None:
        policy = self._make_policy()
        modified, violation = policy._check_position_weight_cap(
            {"A": 0.0, "B": 0.1},
            Decimal("0.05"),
            "reject",
            "s",
        )
        assert violation is not None
        assert "B" in violation.symbols
        assert "A" not in violation.symbols


class TestCheckSectorCap:
    """_check_sector_cap: reject/truncate/warn policies."""

    def _make_policy(self) -> PortfolioRiskPolicy:
        return PortfolioRiskPolicy(_make_config(), _make_ledger())

    def test_single_sector_within_cap(self) -> None:
        policy = self._make_policy()
        metadata = {"sector_map": {"A": "Tech", "B": "Tech"}}
        modified, violation = policy._check_sector_cap(
            {"A": 0.1, "B": 0.1},
            Decimal("0.3"),
            metadata,
            "s",
            "reject",
        )
        assert modified is None
        assert violation is None

    def test_single_sector_exceeds_reject(self) -> None:
        policy = self._make_policy()
        metadata = {"sector_map": {"A": "Tech", "B": "Tech"}}
        modified, violation = policy._check_sector_cap(
            {"A": 0.25, "B": 0.35},
            Decimal("0.4"),
            metadata,
            "s",
            "reject",
        )
        assert modified is None
        assert violation is not None
        assert violation.check_name == "sector_cap"
        assert "Tech" in violation.detail

    def test_single_sector_exceeds_truncate(self) -> None:
        policy = self._make_policy()
        metadata = {"sector_map": {"A": "Tech", "B": "Tech"}}
        positions = {"A": 0.25, "B": 0.35}
        modified, violation = policy._check_sector_cap(
            positions,
            Decimal("0.4"),
            metadata,
            "s",
            "truncate",
        )
        assert modified is not None
        assert violation is not None
        # Verify proportional scaling: cap/actual = 0.4/0.6
        scale = Decimal("0.4") / Decimal("0.6")
        assert abs(modified["A"] - float(Decimal("0.25") * scale)) < 1e-10
        assert abs(modified["B"] - float(Decimal("0.35") * scale)) < 1e-10

    def test_single_sector_exceeds_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        metadata = {"sector_map": {"A": "Tech"}}
        with caplog.at_level(logging.WARNING):
            modified, violation = policy._check_sector_cap(
                {"A": 0.5},
                Decimal("0.3"),
                metadata,
                "s",
                "warn",
            )
        assert modified is None
        assert violation is not None
        assert "Tech" in caplog.text

    def test_multiple_sectors_exceed_reject_first_alphabetical(self) -> None:
        policy = self._make_policy()
        metadata = {"sector_map": {"A": "Finance", "B": "Tech"}}
        _, violation = policy._check_sector_cap(
            {"A": 0.5, "B": 0.5},
            Decimal("0.3"),
            metadata,
            "s",
            "reject",
        )
        assert violation is not None
        assert "Finance" in violation.detail

    def test_multiple_sectors_exceed_truncate_each_independent(self) -> None:
        policy = self._make_policy()
        metadata = {"sector_map": {"A": "Finance", "B": "Tech"}}
        modified, violation = policy._check_sector_cap(
            {"A": 0.5, "B": 0.5},
            Decimal("0.3"),
            metadata,
            "s",
            "truncate",
        )
        assert modified is not None
        assert abs(modified["A"] - float(Decimal("0.3"))) < 1e-10
        assert abs(modified["B"] - float(Decimal("0.3"))) < 1e-10
        assert violation is not None

    def test_unclassified_sector_subject_to_cap(self) -> None:
        policy = self._make_policy()
        # sector_map has an entry for an irrelevant symbol so it's non-empty,
        # but A and B are absent → classified as _unclassified.
        metadata = {"sector_map": {"Z": "Other"}}
        _, violation = policy._check_sector_cap(
            {"A": 0.25, "B": 0.25},
            Decimal("0.3"),
            metadata,
            "s",
            "reject",
        )
        assert violation is not None
        assert "_unclassified" in violation.detail

    def test_missing_sector_map_skipped(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            modified, violation = policy._check_sector_cap(
                {"A": 0.5},
                Decimal("0.3"),
                {},
                "s",
                "reject",
            )
        assert modified is None
        assert violation is None
        assert "no sector_map" in caplog.text


class TestCheckTurnover:
    """_check_turnover: reject/truncate/warn policies."""

    def _make_policy(self) -> PortfolioRiskPolicy:
        return PortfolioRiskPolicy(_make_config(), _make_ledger())

    def test_within_limit(self) -> None:
        policy = self._make_policy()
        modified, violation = policy._check_turnover(
            {"A": 0.5},
            {"A": Decimal("0.4")},
            Decimal("0.5"),
            "reject",
            "s",
            Decimal("100000"),
        )
        assert modified is None
        assert violation is None

    def test_exceeds_reject(self) -> None:
        policy = self._make_policy()
        # Current: A=0.5.  Target: A=0.0, B=0.5.
        # |0-0.5| + |0.5-0| = 1.0.  Turnover = 0.5.
        modified, violation = policy._check_turnover(
            {"A": 0.0, "B": 0.5},
            {"A": Decimal("0.5")},
            Decimal("0.25"),
            "reject",
            "s",
            Decimal("100000"),
        )
        assert modified is None
        assert violation is not None
        assert violation.check_name == "turnover"

    def test_exceeds_truncate_alpha_blending(self) -> None:
        policy = self._make_policy()
        # Current: A=0.3.  Target: A=0.0, B=0.5.
        # |0-0.3| + |0.5-0| = 0.8.  Turnover = 0.4.  Limit = 0.25.
        # alpha = 0.25/0.4 = 0.625
        # A_adj = 0.3 + 0.625*(0-0.3) = 0.3 - 0.1875 = 0.1125
        # B_adj = 0 + 0.625*(0.5-0) = 0.3125
        modified, violation = policy._check_turnover(
            {"A": 0.0, "B": 0.5},
            {"A": Decimal("0.3")},
            Decimal("0.25"),
            "truncate",
            "s",
            Decimal("100000"),
        )
        assert modified is not None
        assert violation is not None
        assert abs(modified["A"] - 0.1125) < 1e-10
        assert abs(modified["B"] - 0.3125) < 1e-10

    def test_exceeds_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            modified, violation = policy._check_turnover(
                {"A": 0.0, "B": 0.5},
                {"A": Decimal("0.5")},
                Decimal("0.1"),
                "warn",
                "s",
                Decimal("100000"),
            )
        assert modified is None
        assert violation is not None
        assert "turnover" in caplog.text.lower()

    def test_full_rotation_100_pct(self) -> None:
        policy = self._make_policy()
        # Current: A=0.5.  Target: B=0.5.
        # |0-0.5| + |0.5-0| = 1.0.  Turnover = 0.5 (50%).
        _, violation = policy._check_turnover(
            {"B": 0.5},
            {"A": Decimal("0.5")},
            Decimal("0.4"),
            "reject",
            "s",
            Decimal("100000"),
        )
        assert violation is not None
        assert violation.actual_value == pytest.approx(0.5, abs=1e-9)

    def test_zero_equity_skipped(self, caplog: pytest.LogCaptureFixture) -> None:
        policy = self._make_policy()
        with caplog.at_level(logging.WARNING):
            modified, violation = policy._check_turnover(
                {"A": 0.5},
                {},
                Decimal("0.1"),
                "reject",
                "s",
                Decimal("0"),
            )
        assert modified is None
        assert violation is None
        assert "zero or negative" in caplog.text.lower()

    def test_symbol_in_current_not_target(self) -> None:
        policy = self._make_policy()
        # Current has A=0.5, target has nothing → treated as target=0.
        modified, violation = policy._check_turnover(
            {},
            {"A": Decimal("0.5")},
            Decimal("0.1"),
            "reject",
            "s",
            Decimal("100000"),
        )
        assert violation is not None

    def test_symbol_in_target_not_current(self) -> None:
        policy = self._make_policy()
        # Target B=0.5 but no current positions.
        modified, violation = policy._check_turnover(
            {"B": 0.5},
            {},
            Decimal("0.1"),
            "reject",
            "s",
            Decimal("100000"),
        )
        assert violation is not None


class TestCheckMaxNewPositions:
    """_check_max_new_positions: reject/truncate/warn policies."""

    def test_within_limit(self) -> None:
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(_make_config(), ledger)
        modified, violation = policy._check_max_new_positions(
            {"A": 0.3},
            5,
            "s",
            "reject",
        )
        assert modified is None
        assert violation is None

    def test_exceeds_reject(self) -> None:
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(_make_config(), ledger)
        modified, violation = policy._check_max_new_positions(
            {"A": 0.3, "B": 0.2, "C": 0.1},
            2,
            "s",
            "reject",
        )
        assert modified is None
        assert violation is not None
        assert violation.check_name == "max_new_positions"
        assert len(violation.symbols) == 3

    def test_exceeds_truncate_drops_smallest(self) -> None:
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(_make_config(), ledger)
        # New: A=0.1, B=0.3, C=0.2.  Limit=2.
        # Sorted ascending: A(0.1), C(0.2), B(0.3).  Drop A.
        modified, violation = policy._check_max_new_positions(
            {"A": 0.1, "B": 0.3, "C": 0.2},
            2,
            "s",
            "truncate",
        )
        assert modified is not None
        assert modified["A"] == 0.0
        assert modified["B"] == 0.3
        assert modified["C"] == 0.2
        assert violation is not None
        assert "A" in violation.symbols

    def test_exceeds_truncate_tie_alphabetical(self) -> None:
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(_make_config(), ledger)
        # New: A=0.1, B=0.1, C=0.3.  Limit=1.
        # Sorted: A(0.1), B(0.1), C(0.3).  Drop A, B.
        modified, violation = policy._check_max_new_positions(
            {"A": 0.1, "B": 0.1, "C": 0.3},
            1,
            "s",
            "truncate",
        )
        assert modified is not None
        assert modified["A"] == 0.0
        assert modified["B"] == 0.0
        assert modified["C"] == 0.3
        assert sorted(violation.symbols) == ["A", "B"]

    def test_exceeds_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(_make_config(), ledger)
        with caplog.at_level(logging.WARNING):
            modified, violation = policy._check_max_new_positions(
                {"A": 0.3, "B": 0.2},
                1,
                "s",
                "warn",
            )
        assert modified is None
        assert violation is not None
        assert "new positions" in caplog.text.lower()

    def test_absent_from_ledger_is_new(self) -> None:
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(_make_config(), ledger)
        _, violation = policy._check_max_new_positions(
            {"A": 0.3},
            0,
            "s",
            "reject",
        )
        assert violation is not None

    def test_flat_position_counted_as_new(self) -> None:
        flat_pos = _make_virtual_position(symbol="A", quantity=Decimal("0"), side="FLAT")
        ledger = _make_ledger({"s": {"A": flat_pos}})
        policy = PortfolioRiskPolicy(_make_config(), ledger)
        _, violation = policy._check_max_new_positions(
            {"A": 0.3},
            0,
            "s",
            "reject",
        )
        assert violation is not None
        assert "A" in violation.symbols

    def test_existing_position_not_new(self) -> None:
        pos = _make_virtual_position(symbol="A", quantity=Decimal("100"))
        ledger = _make_ledger({"s": {"A": pos}})
        policy = PortfolioRiskPolicy(_make_config(), ledger)
        modified, violation = policy._check_max_new_positions(
            {"A": 0.3},
            0,
            "s",
            "reject",
        )
        assert modified is None
        assert violation is None

    def test_dropped_symbols_in_violation(self) -> None:
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(_make_config(), ledger)
        modified, violation = policy._check_max_new_positions(
            {"A": 0.1, "B": 0.3},
            1,
            "s",
            "truncate",
        )
        assert violation is not None
        assert "A" in violation.symbols
        assert "B" not in violation.symbols


class TestRebuildPortfolioTarget:
    """_rebuild_portfolio_target: static helper."""

    def test_preserves_confidence_and_metadata(self) -> None:
        original = _make_portfolio_target(
            positions={"A": 0.5, "B": 0.3},
            confidence=0.9,
            metadata={"key": "val"},
        )
        new_positions = {"A": 0.3, "B": 0.2}
        result = PortfolioRiskPolicy._rebuild_portfolio_target(original, new_positions)
        assert result.positions == new_positions
        assert result.confidence == 0.9
        assert result.metadata == {"key": "val"}

    def test_original_not_mutated(self) -> None:
        original = _make_portfolio_target(positions={"A": 0.5, "B": 0.3})
        _ = PortfolioRiskPolicy._rebuild_portfolio_target(original, {"A": 0.2, "B": 0.1})
        assert original.positions == {"A": 0.5, "B": 0.3}

    def test_rebuilt_passes_pydantic_validation(self) -> None:
        original = _make_portfolio_target(positions={"A": 0.5})
        result = PortfolioRiskPolicy._rebuild_portfolio_target(original, {"A": 0.3, "B": 0.2})
        assert isinstance(result, PortfolioTarget)
        assert sum(result.positions.values()) <= 1.0 + 1e-9

    def test_metadata_shared_reference(self) -> None:
        meta = {"scores": [1, 2, 3]}
        original = _make_portfolio_target(positions={"A": 0.5}, metadata=meta)
        result = PortfolioRiskPolicy._rebuild_portfolio_target(original, {"A": 0.3})
        # Pydantic may or may not share the same dict object.
        # Verify content equality is preserved.
        assert result.metadata == meta


# ═══════════════════════════════════════════════════════════════════════════
#  LAYER 5 — validate() Orchestrator Tests
# ═══════════════════════════════════════════════════════════════════════════


class TestValidate:
    """validate() end-to-end orchestration tests."""

    def test_default_config_all_disabled_accepted(self) -> None:
        config = _make_config()
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={"A": 0.5, "B": 0.3})
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "accepted"
        assert result.violations == []

    def test_empty_positions_accepted(self) -> None:
        config = _make_config()
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={})
        result = policy.validate("s", pt, {}, Decimal("100000"))
        assert result.outcome == "accepted"
        assert result.violations == []

    def test_weight_sum_exceeds_always_rejected_reject_policy(self) -> None:
        config = _make_config(violation_policy="reject")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        # Bypass Pydantic validation to create a target with sum > 1.0
        pt = PortfolioTarget.model_construct(
            positions={"A": 0.6, "B": 0.5},
            confidence=0.8,
            metadata={},
        )
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "rejected"
        assert result.violations[0].check_name == "weight_sum"

    def test_weight_sum_exceeds_always_rejected_truncate_policy(self) -> None:
        config = _make_config(violation_policy="truncate")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = PortfolioTarget.model_construct(
            positions={"A": 0.6, "B": 0.5},
            confidence=0.8,
            metadata={},
        )
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "rejected"
        assert result.violations[0].check_name == "weight_sum"

    def test_weight_sum_exceeds_always_rejected_warn_policy(self) -> None:
        config = _make_config(violation_policy="warn")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = PortfolioTarget.model_construct(
            positions={"A": 0.6, "B": 0.5},
            confidence=0.8,
            metadata={},
        )
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "rejected"
        assert result.violations[0].check_name == "weight_sum"

    def test_reject_policy_position_cap_violation(self) -> None:
        config = _make_config(max_position_weight_pct=10.0, violation_policy="reject")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={"A": 0.5, "B": 0.05})
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "rejected"
        assert len(result.violations) == 1
        assert result.violations[0].check_name == "position_weight_cap"

    def test_reject_policy_multiple_violations_first_only(self) -> None:
        # Position cap AND sector cap would both violate, but reject stops at first.
        config = _make_config(
            max_position_weight_pct=10.0,
            max_sector_weight_pct=20.0,
            violation_policy="reject",
        )
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(
            positions={"A": 0.5, "B": 0.3},
            metadata={"sector_map": {"A": "Tech", "B": "Tech"}},
        )
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "rejected"
        assert len(result.violations) == 1
        # Position cap is checked before sector cap.
        assert result.violations[0].check_name == "position_weight_cap"

    def test_truncate_returns_modified_target(self) -> None:
        config = _make_config(max_position_weight_pct=20.0, violation_policy="truncate")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={"A": 0.5, "B": 0.1})
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "truncated"
        assert result.portfolio_target.positions["A"] == float(Decimal("0.2"))
        assert result.portfolio_target.positions["B"] == 0.1
        # Verify output is valid.
        assert sum(result.portfolio_target.positions.values()) <= 1.0 + 1e-9
        for w in result.portfolio_target.positions.values():
            assert w >= 0.0

    def test_truncate_post_reverify_failure_rejected(self) -> None:
        # Turnover alpha blending pushes A back toward its current weight
        # (0.5), which exceeds the position cap (0.3).
        # Target: A=0.0, B=0.25.  Current: A=0.5.
        # Step 1 (position_cap): A=0.0→ok, B=0.25→ok.  No change.
        # Step 2 (turnover):
        #   turnover = (|0-0.5|+|0.25-0|)/2 = 0.375.  limit=0.1.
        #   alpha = 0.1/0.375 = 0.2667.
        #   A_adj = 0.5+0.2667*(0-0.5) = 0.3667.  B_adj = 0.0667.
        # Re-verify position_cap: A=0.3667 > 0.3 → FAIL → rejected.
        pos_a = _make_virtual_position(symbol="A", quantity=Decimal("500"))
        ledger = _make_ledger({"s": {"A": pos_a}})
        config = _make_config(
            max_position_weight_pct=30.0,
            max_turnover_pct=10.0,
            violation_policy="truncate",
        )
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={"A": 0.0, "B": 0.25})
        result = policy.validate(
            "s",
            pt,
            {"A": 100.0, "B": 100.0},
            Decimal("100000"),
        )
        assert result.outcome == "rejected"

    def test_warn_multiple_violations_all_reported(self) -> None:
        config = _make_config(
            max_position_weight_pct=10.0,
            max_sector_weight_pct=20.0,
            violation_policy="warn",
        )
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(
            positions={"A": 0.5, "B": 0.3},
            metadata={"sector_map": {"A": "Tech", "B": "Tech"}},
        )
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "accepted"
        check_names = {v.check_name for v in result.violations}
        assert "position_weight_cap" in check_names
        assert "sector_cap" in check_names

    def test_warn_original_target_unchanged(self) -> None:
        config = _make_config(max_position_weight_pct=10.0, violation_policy="warn")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={"A": 0.5, "B": 0.3})
        original_positions = dict(pt.positions)
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.portfolio_target is pt
        assert pt.positions == original_positions

    def test_strategy_override_applied(self) -> None:
        config = _make_config(
            max_position_weight_pct=10.0,
            violation_policy="reject",
            strategy_overrides={
                "relaxed": {"max_position_weight_pct": 80.0},
            },
        )
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={"A": 0.5, "B": 0.3})
        # With the override, 50% is under the 80% cap → accepted.
        result = policy.validate("relaxed", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "accepted"

    def test_nan_position_rejected_weight_sum(self) -> None:
        config = _make_config(violation_policy="reject")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        # PortfolioTarget rejects NaN at construction, so we need to bypass.
        # Use a very small non-NaN portfolio and test via _check_weight_sum path.
        # Actually, PortfolioTarget validates NaN at construction → we can't construct it.
        # Test that _check_weight_sum catches NaN by calling it directly.
        result = policy._check_weight_sum({"BAD": float("nan"), "A": 0.3}, "s")
        assert result is not None
        assert result.check_name == "weight_sum"

    def test_zero_equity_turnover_skipped(self) -> None:
        config = _make_config(max_turnover_pct=10.0, violation_policy="reject")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={"A": 0.5, "B": 0.3})
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("0"))
        # Turnover check skipped (zero equity), no violation.
        assert result.outcome == "accepted"

    def test_multiple_truncation_steps_sequential(self) -> None:
        # Position cap AND sector cap both active.
        # A=0.5 (Tech), B=0.3 (Finance).  pos_cap=30%, sec_cap=25%.
        # Step 1: pos_cap → A truncated from 0.5 to 0.3, B stays 0.3→0.3.
        # Step 2: sec_cap → Tech=0.3>0.25→scale by 25/30.  Finance=0.3>0.25→scale.
        config = _make_config(
            max_position_weight_pct=30.0,
            max_sector_weight_pct=25.0,
            violation_policy="truncate",
        )
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(
            positions={"A": 0.5, "B": 0.3},
            metadata={"sector_map": {"A": "Tech", "B": "Finance"}},
        )
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "truncated"
        assert result.portfolio_target.positions["A"] <= 0.3 + 1e-9
        assert result.portfolio_target.positions["B"] <= 0.3 + 1e-9
        for w in result.portfolio_target.positions.values():
            assert w >= 0.0
        assert sum(result.portfolio_target.positions.values()) <= 1.0 + 1e-9

    def test_outcome_logged_info(self, caplog: pytest.LogCaptureFixture) -> None:
        config = _make_config()
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={"A": 0.5})
        with caplog.at_level(logging.INFO):
            policy.validate("s", pt, {"A": 150.0}, Decimal("100000"))
        assert "outcome=accepted" in caplog.text

    def test_non_mutation_after_validate(self) -> None:
        config = _make_config(max_position_weight_pct=10.0, violation_policy="truncate")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={"A": 0.5, "B": 0.3})
        positions_before = dict(pt.positions)
        policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert pt.positions == positions_before

    def test_truncated_output_all_weights_valid(self) -> None:
        config = _make_config(max_position_weight_pct=20.0, violation_policy="truncate")
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(positions={"A": 0.5, "B": 0.3, "C": 0.1})
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0, "C": 50.0}, Decimal("100000"))
        assert result.outcome == "truncated"
        for w in result.portfolio_target.positions.values():
            assert w >= 0.0
        assert sum(result.portfolio_target.positions.values()) <= 1.0 + 1e-9

    def test_disabled_check_skipped(self) -> None:
        # position_cap disabled (100%), but sector_cap enabled (20%).
        config = _make_config(
            max_position_weight_pct=100.0,  # disabled
            max_sector_weight_pct=20.0,
            violation_policy="reject",
        )
        ledger = _make_ledger()
        policy = PortfolioRiskPolicy(config, ledger)
        pt = _make_portfolio_target(
            positions={"A": 0.5, "B": 0.3},
            metadata={"sector_map": {"A": "Tech", "B": "Tech"}},
        )
        result = policy.validate("s", pt, {"A": 150.0, "B": 300.0}, Decimal("100000"))
        assert result.outcome == "rejected"
        # Violation is from sector_cap, not position_weight_cap.
        assert result.violations[0].check_name == "sector_cap"
