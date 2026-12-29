"""Unit and property tests for BaseUniverseStrategy ABC and load_universe() (Feature 8.1)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
import yaml
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.strategy.base_universe import (
    MAX_UNIVERSE_SIZE,
    VALID_REBALANCE_FREQUENCIES,
    BaseUniverseStrategy,
    load_universe,
)
from src.strategy.models import PortfolioTarget


if TYPE_CHECKING:
    from pathlib import Path


# ── Concrete stub for testing ────────────────────────────────────────────────


class _StubUniverseStrategy(BaseUniverseStrategy):
    """Minimal concrete subclass for testing the ABC."""

    def __init__(
        self,
        symbols: list[str] | None = None,
        parameters: dict[str, float] | None = None,
    ) -> None:
        # Set backing store BEFORE super().__init__ validates universe_symbols.
        self._symbols = symbols if symbols is not None else ["AAPL", "MSFT", "GOOG"]
        super().__init__(parameters=parameters)

    @property
    def name(self) -> str:
        return "stub_universe"

    @property
    def universe_symbols(self) -> list[str]:
        return list(self._symbols)

    @property
    def rebalance_frequency(self) -> str:  # type: ignore[override]
        return "weekly"

    @property
    def min_warmup_bars(self) -> int:
        return 20

    def generate_portfolio(self, universe_data: dict) -> PortfolioTarget:  # type: ignore[override]
        n = len(universe_data)
        if n == 0:
            return PortfolioTarget(positions={}, confidence=0.0, metadata={})
        weight = 1.0 / (n + 1)
        positions = dict.fromkeys(list(universe_data.keys())[:5], weight)
        return PortfolioTarget(positions=positions, confidence=0.8, metadata={"stub": True})

    def on_fill(self, fill_event: dict[str, object]) -> None:
        return None


# ── ABC basic tests ──────────────────────────────────────────────────────────


def test_abc_cannot_be_instantiated_directly() -> None:
    """BaseUniverseStrategy raises TypeError when instantiated directly."""
    with pytest.raises(TypeError):
        BaseUniverseStrategy()  # type: ignore[abstract]


def test_valid_rebalance_frequencies_content() -> None:
    """VALID_REBALANCE_FREQUENCIES contains exactly the three allowed values."""
    assert frozenset({"daily", "weekly", "monthly"}) == VALID_REBALANCE_FREQUENCIES


def test_max_universe_size_is_500() -> None:
    """MAX_UNIVERSE_SIZE constant is 500."""
    assert MAX_UNIVERSE_SIZE == 500


def test_stub_strategy_construction() -> None:
    """Concrete subclass instantiates successfully with valid symbols."""
    strategy = _StubUniverseStrategy()
    assert strategy.name == "stub_universe"
    assert strategy.universe_symbols == ["AAPL", "MSFT", "GOOG"]
    assert strategy.rebalance_frequency == "weekly"
    assert strategy.min_warmup_bars == 20


# ── Property 4 tests ─────────────────────────────────────────────────────────
# Feature: universe-strategy-backtest-adapter, Property 4: Constructor defensive copy


@given(
    params=st.dictionaries(
        st.text(min_size=1, max_size=10, alphabet="abcdefghijklmnopqrstuvwxyz"),
        st.floats(allow_nan=False, allow_infinity=False),
        min_size=0,
        max_size=10,
    )
)
@settings(max_examples=200)
def test_property_4_constructor_defensive_copy(params: dict[str, float]) -> None:
    """Mutating the returned parameters dict does not affect internal state."""
    strategy = _StubUniverseStrategy(parameters=params)

    # Get a copy of params
    returned = strategy.parameters
    assert returned == params

    # Mutate the returned dict
    returned["__INJECTED__"] = 999.0

    # Internal state unchanged
    second_read = strategy.parameters
    assert "__INJECTED__" not in second_read
    assert second_read == params


def test_property_4_none_parameters_gives_empty_dict() -> None:
    """None parameters yields empty dict."""
    strategy = _StubUniverseStrategy(parameters=None)
    assert strategy.parameters == {}


def test_property_4_original_dict_mutation_does_not_affect_instance() -> None:
    """Mutating the original dict after construction does not affect the instance."""
    original = {"fast": 10.0, "slow": 30.0}
    strategy = _StubUniverseStrategy(parameters=original)
    original["injected"] = 99.0
    assert "injected" not in strategy.parameters
    assert strategy.parameters == {"fast": 10.0, "slow": 30.0}


# ── Property 5 tests ─────────────────────────────────────────────────────────
# Feature: universe-strategy-backtest-adapter, Property 5: Universe symbols validation


def test_property_5_valid_symbols_accepted() -> None:
    """1-500 unique non-empty strings accepted."""
    symbols = [f"SYM_{i}" for i in range(50)]
    strategy = _StubUniverseStrategy(symbols=symbols)
    assert strategy.universe_symbols == symbols


def test_property_5_single_symbol_accepted() -> None:
    """A single symbol is the minimum valid case."""
    strategy = _StubUniverseStrategy(symbols=["SPY"])
    assert strategy.universe_symbols == ["SPY"]


def test_property_5_max_500_accepted() -> None:
    """Exactly 500 symbols is the maximum valid case."""
    symbols = [f"S{i:04d}" for i in range(500)]
    strategy = _StubUniverseStrategy(symbols=symbols)
    assert len(strategy.universe_symbols) == 500


def test_property_5_empty_list_rejected() -> None:
    """Empty symbol list rejected."""
    with pytest.raises(ValueError, match="must contain 1"):
        _StubUniverseStrategy(symbols=[])


def test_property_5_over_500_rejected() -> None:
    """Over 500 symbols rejected."""
    symbols = [f"SYM_{i}" for i in range(501)]
    with pytest.raises(ValueError, match="must contain 1"):
        _StubUniverseStrategy(symbols=symbols)


def test_property_5_empty_string_rejected() -> None:
    """Empty string in symbols rejected."""
    with pytest.raises(ValueError, match="non-empty string"):
        _StubUniverseStrategy(symbols=["AAPL", ""])


def test_property_5_duplicates_rejected() -> None:
    """Duplicate symbols rejected."""
    with pytest.raises(ValueError, match="duplicates"):
        _StubUniverseStrategy(symbols=["AAPL", "MSFT", "AAPL"])


def test_property_5_non_string_element_rejected() -> None:
    """Non-string elements rejected."""
    with pytest.raises(ValueError, match="non-empty string"):
        _StubUniverseStrategy(symbols=["AAPL", 123])  # type: ignore[list-item]


@given(n=st.integers(min_value=1, max_value=100))
@settings(max_examples=50)
def test_property_5_valid_symbol_counts(n: int) -> None:
    """Any list of 1-500 unique non-empty strings is accepted."""
    symbols = [f"SYM_{i:04d}" for i in range(n)]
    strategy = _StubUniverseStrategy(symbols=symbols)
    assert len(strategy.universe_symbols) == n


# ── Property 3 tests ─────────────────────────────────────────────────────────
# Feature: universe-strategy-backtest-adapter, Property 3: Universe file validation round-trip


def test_property_3_yaml_round_trip(tmp_path: Path) -> None:
    """Valid YAML universe file round-trips through load_universe()."""
    content = {"symbols": ["AAPL", "MSFT", "GOOG"], "name": "test_universe"}
    path = tmp_path / "test.yaml"
    path.write_text(yaml.dump(content), encoding="utf-8")
    result = load_universe(path)
    assert result == ["AAPL", "MSFT", "GOOG"]


def test_property_3_json_round_trip(tmp_path: Path) -> None:
    """Valid JSON universe file round-trips through load_universe()."""
    content = {"symbols": ["AAPL", "MSFT"]}
    path = tmp_path / "test.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    result = load_universe(path)
    assert result == ["AAPL", "MSFT"]


def test_property_3_yml_extension_supported(tmp_path: Path) -> None:
    """.yml extension is supported."""
    content = {"symbols": ["SPY"]}
    path = tmp_path / "test.yml"
    path.write_text(yaml.dump(content), encoding="utf-8")
    result = load_universe(path)
    assert result == ["SPY"]


def test_property_3_name_only_symbols_required(tmp_path: Path) -> None:
    """Optional 'name' key is accepted; only 'symbols' is required."""
    content = {"symbols": ["AAPL"]}
    path = tmp_path / "test.yaml"
    path.write_text(yaml.dump(content), encoding="utf-8")
    result = load_universe(path)
    assert result == ["AAPL"]


def test_property_3_missing_file_raises(tmp_path: Path) -> None:
    """Non-existent file raises FileNotFoundError."""
    with pytest.raises(FileNotFoundError):
        load_universe(tmp_path / "nonexistent.yaml")


def test_property_3_missing_symbols_key_raises(tmp_path: Path) -> None:
    """Missing 'symbols' key raises ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump({"name": "test"}), encoding="utf-8")
    with pytest.raises(ValueError, match="symbols"):
        load_universe(path)


def test_property_3_symbols_not_list_raises(tmp_path: Path) -> None:
    """Non-list 'symbols' value raises ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump({"symbols": "AAPL"}), encoding="utf-8")
    with pytest.raises(ValueError, match="list"):
        load_universe(path)


def test_property_3_empty_symbols_raises(tmp_path: Path) -> None:
    """Empty symbols list raises ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump({"symbols": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="1"):
        load_universe(path)


def test_property_3_duplicate_symbols_raises(tmp_path: Path) -> None:
    """Duplicate symbols raise ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump({"symbols": ["AAPL", "AAPL"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="[Dd]uplicate"):
        load_universe(path)


def test_property_3_whitespace_symbol_raises(tmp_path: Path) -> None:
    """Symbol with leading/trailing whitespace raises ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump({"symbols": [" AAPL "]}), encoding="utf-8")
    with pytest.raises(ValueError, match="whitespace"):
        load_universe(path)


def test_property_3_symbol_too_long_raises(tmp_path: Path) -> None:
    """Symbol exceeding 20 chars raises ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump({"symbols": ["A" * 21]}), encoding="utf-8")
    with pytest.raises(ValueError, match="20"):
        load_universe(path)


def test_property_3_unrecognized_key_raises(tmp_path: Path) -> None:
    """Unrecognized key raises ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump({"symbols": ["AAPL"], "extra_key": "bad"}), encoding="utf-8")
    with pytest.raises(ValueError, match="[Uu]nrecognized"):
        load_universe(path)


def test_property_3_not_dict_raises(tmp_path: Path) -> None:
    """Non-dict content (list) raises ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump(["AAPL", "MSFT"]), encoding="utf-8")
    with pytest.raises(ValueError, match="dict"):
        load_universe(path)


def test_property_3_none_content_raises(tmp_path: Path) -> None:
    """Empty YAML file (parses as None) raises ValueError."""
    path = tmp_path / "empty.yaml"
    path.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="dict"):
        load_universe(path)


def test_property_3_unsupported_extension_raises(tmp_path: Path) -> None:
    """Unsupported file extension raises ValueError."""
    path = tmp_path / "test.txt"
    path.write_text("symbols: [AAPL]", encoding="utf-8")
    with pytest.raises(ValueError, match="extension"):
        load_universe(path)


def test_property_3_name_too_long_raises(tmp_path: Path) -> None:
    """Name exceeding 64 chars raises ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump({"symbols": ["AAPL"], "name": "x" * 65}), encoding="utf-8")
    with pytest.raises(ValueError, match="64"):
        load_universe(path)


def test_property_3_name_empty_string_raises(tmp_path: Path) -> None:
    """Empty 'name' string raises ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump({"symbols": ["AAPL"], "name": ""}), encoding="utf-8")
    with pytest.raises(ValueError, match="non-empty"):
        load_universe(path)


def test_property_3_non_string_symbol_raises(tmp_path: Path) -> None:
    """Non-string element in symbols raises ValueError."""
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.dump({"symbols": [123]}), encoding="utf-8")
    with pytest.raises(ValueError, match="string"):
        load_universe(path)


@given(
    symbols=st.lists(
        st.text(
            alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
            min_size=1,
            max_size=10,
        ),
        min_size=1,
        max_size=20,
        unique=True,
    )
)
@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_property_3_valid_yaml_round_trip_hypothesis(
    symbols: list[str],
    tmp_path: Path,
) -> None:
    """Hypothesis: any valid symbol list round-trips through YAML load_universe()."""
    content = {"symbols": symbols}
    path = tmp_path / "hyp.yaml"
    path.write_text(yaml.dump(content), encoding="utf-8")
    result = load_universe(path)
    assert result == symbols
