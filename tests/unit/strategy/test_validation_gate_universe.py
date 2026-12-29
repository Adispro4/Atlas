"""Unit and property tests for validation gate universe strategy extensions (Feature 8.1)."""

from __future__ import annotations

import random

from src.strategy.base_universe import BaseUniverseStrategy
from src.strategy.models import PortfolioTarget
from src.strategy.validation_gate import (
    _DENYLIST_VERSION,
    FORBIDDEN_IMPORT_PREFIXES,
    validate_strategy,
    verify_universe_strategy_determinism,
)


# ---------------------------------------------------------------------------
# S-1 regression tests -- FORBIDDEN_IMPORT_PREFIXES fix
# ---------------------------------------------------------------------------


def test_s1_forbidden_import_prefixes_reflect_track_c_split() -> None:
    """FORBIDDEN_IMPORT_PREFIXES uses post-Track-C package names (S-1 fix)."""
    assert FORBIDDEN_IMPORT_PREFIXES == ("src.gateway", "src.execution", "src.backtest")


def test_s1_denylist_version_incremented() -> None:
    """_DENYLIST_VERSION >= 2 after S-1 fix."""
    assert _DENYLIST_VERSION >= 2


# ---------------------------------------------------------------------------
# Stub strategies for testing
# ---------------------------------------------------------------------------


class _DeterministicUniverse(BaseUniverseStrategy):
    """Always returns the same portfolio for the same input."""

    def __init__(self) -> None:
        self._symbols = ["AAPL", "MSFT", "GOOG"]
        super().__init__()

    @property
    def name(self) -> str:
        return "deterministic_universe"

    @property
    def universe_symbols(self) -> list[str]:
        return list(self._symbols)

    @property
    def rebalance_frequency(self) -> str:  # type: ignore[override]
        return "monthly"

    @property
    def min_warmup_bars(self) -> int:
        return 10

    def generate_portfolio(self, universe_data: dict) -> PortfolioTarget:  # type: ignore[override]
        n = len(universe_data)
        if n == 0:
            return PortfolioTarget(positions={}, confidence=0.0, metadata={})
        weight = 1.0 / (n + 1)
        positions = dict.fromkeys(list(universe_data.keys())[:3], weight)
        return PortfolioTarget(positions=positions, confidence=0.8, metadata={"fixed": True})

    def on_fill(self, fill_event: dict[str, object]) -> None:
        return None


class _NonDeterministicUniverse(BaseUniverseStrategy):
    """Returns different portfolios on each call (uses unseeded random)."""

    def __init__(self) -> None:
        self._symbols = ["AAPL", "MSFT"]
        super().__init__()

    @property
    def name(self) -> str:
        return "nondeterministic_universe"

    @property
    def universe_symbols(self) -> list[str]:
        return list(self._symbols)

    @property
    def rebalance_frequency(self) -> str:  # type: ignore[override]
        return "weekly"

    @property
    def min_warmup_bars(self) -> int:
        return 5

    def generate_portfolio(self, universe_data: dict) -> PortfolioTarget:  # type: ignore[override]
        weight = random.random() * 0.5  # noqa: S311
        return PortfolioTarget(
            positions={"AAPL": weight, "MSFT": 0.5 - weight},
            confidence=random.random(),  # noqa: S311
            metadata={"random": True},
        )

    def on_fill(self, fill_event: dict[str, object]) -> None:
        return None


# ---------------------------------------------------------------------------
# Property 11: Determinism Verification Detects Non-Deterministic Strategies
# Feature: universe-strategy-backtest-adapter, Property 11: Determinism verification
# ---------------------------------------------------------------------------


def test_property_11_deterministic_strategy_passes() -> None:
    """A deterministic universe strategy passes the determinism check."""
    assert verify_universe_strategy_determinism(_DeterministicUniverse) is True


def test_property_11_non_deterministic_strategy_fails() -> None:
    """A non-deterministic universe strategy fails the determinism check."""
    assert verify_universe_strategy_determinism(_NonDeterministicUniverse) is False


def test_property_11_minimum_iterations_clamped() -> None:
    """iterations < 2 is clamped to 2 (still passes for deterministic)."""
    assert verify_universe_strategy_determinism(_DeterministicUniverse, iterations=1) is True


def test_property_11_custom_iterations() -> None:
    """Custom iteration count is respected."""
    assert verify_universe_strategy_determinism(_DeterministicUniverse, iterations=5) is True


def test_property_11_custom_synthetic_data() -> None:
    """Custom synthetic universe data is used when provided."""
    import numpy as np
    import pandas as pd

    idx = pd.date_range("2024-01-01", periods=50, freq="D", tz="UTC")
    rng = np.random.default_rng(42)
    custom_data = {
        "X": pd.DataFrame(
            {
                "open": rng.random(50) * 100,
                "high": rng.random(50) * 100,
                "low": rng.random(50) * 100,
                "close": rng.random(50) * 100,
                "volume": rng.random(50) * 1000,
            },
            index=idx,
        )
    }
    assert verify_universe_strategy_determinism(_DeterministicUniverse, synthetic_universe_data=custom_data) is True


# ---------------------------------------------------------------------------
# Task 5.1: validate_strategy() accepts BaseUniverseStrategy
# ---------------------------------------------------------------------------


def test_validate_strategy_accepts_universe_strategy() -> None:
    """validate_strategy() should pass Gate 1 for BaseUniverseStrategy subclasses."""
    result = validate_strategy(_DeterministicUniverse)
    # Should not have "does not inherit" error
    inheritance_errors = [v for v in result.violations if "does not inherit" in v.description]
    assert len(inheritance_errors) == 0


def test_validate_strategy_checks_universe_properties() -> None:
    """validate_strategy() should validate universe-specific properties."""
    result = validate_strategy(_DeterministicUniverse)
    assert result.strategy_name == "_DeterministicUniverse"
    # A well-formed universe strategy should be valid
    assert result.is_valid is True


def test_validate_strategy_rejects_non_strategy_class() -> None:
    """validate_strategy() rejects classes that inherit from neither base."""

    class NotAStrategy:
        pass

    result = validate_strategy(NotAStrategy)
    assert result.is_valid is False
    assert any("does not inherit" in v.description for v in result.violations)
