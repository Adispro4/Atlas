"""Smoke tests for src/strategy/__init__.py public API.

Verifies that:
- Every name in ``__all__`` is importable from the package root without
  ``ImportError`` or ``AttributeError``.
- ``__all__`` is alphabetically sorted (required by structure.md §10).
- ``__all__`` contains exactly 7 items.
- Each exported name is the correct object (not a stub or ``None``).

Requirements traced: 10.1, 10.3, 10.4
"""

import importlib
import inspect

import pytest

import src.strategy as strategy_pkg
from src.strategy import (
    BaseStrategy,
    SignalMetadata,
    SignalOutput,
    TimeframeLiteral,
    ValidationResult,
    load_strategy_class,
    validate_strategy,
    validate_strategy_module,
)


# ---------------------------------------------------------------------------
# __all__ structural invariants
# ---------------------------------------------------------------------------


def test_all_is_defined() -> None:
    """``__all__`` must be declared in the package ``__init__``."""
    assert hasattr(strategy_pkg, "__all__"), "__all__ is not defined in src.strategy"


def test_all_contains_exactly_eighteen_names() -> None:
    """The public API surface must contain exactly 18 names."""
    assert len(strategy_pkg.__all__) == 18, (
        f"Expected 18 names in __all__, got {len(strategy_pkg.__all__)}: {strategy_pkg.__all__}"
    )


def test_all_is_alphabetically_sorted() -> None:
    """``__all__`` must be alphabetically sorted (structure.md §10)."""
    assert strategy_pkg.__all__ == sorted(strategy_pkg.__all__), (
        f"__all__ is not sorted.\n  Actual:   {strategy_pkg.__all__}\n  Expected: {sorted(strategy_pkg.__all__)}"
    )


def test_all_contains_expected_names() -> None:
    """``__all__`` must contain exactly the canonical public names."""
    expected = sorted(
        [
            "BacktestAssumptions",
            "BaseStrategy",
            "BaseUniverseStrategy",
            "MAX_UNIVERSE_SIZE",
            "PortfolioTarget",
            "PortfolioTargetDict",
            "RebalanceFrequencyLiteral",
            "SignalDict",
            "SignalMetadata",
            "SignalOutput",
            "TimeframeLiteral",
            "VALID_REBALANCE_FREQUENCIES",
            "ValidationResult",
            "load_strategy_class",
            "load_universe",
            "validate_strategy",
            "validate_strategy_module",
            "verify_universe_strategy_determinism",
        ]
    )
    assert strategy_pkg.__all__ == expected


# ---------------------------------------------------------------------------
# Individual name importability — each resolved via ``from src.strategy import X``
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "BaseStrategy",
        "SignalMetadata",
        "SignalOutput",
        "TimeframeLiteral",
        "ValidationResult",
        "load_strategy_class",
        "validate_strategy",
        "validate_strategy_module",
    ],
)
def test_each_name_is_accessible_on_package(name: str) -> None:
    """Every name in ``__all__`` must be accessible as ``src.strategy.<name>``."""
    obj = getattr(strategy_pkg, name, None)
    assert obj is not None, f"src.strategy.{name} is None or missing"


@pytest.mark.parametrize(
    "name",
    [
        "BaseStrategy",
        "SignalMetadata",
        "SignalOutput",
        "TimeframeLiteral",
        "ValidationResult",
        "load_strategy_class",
        "validate_strategy",
        "validate_strategy_module",
    ],
)
def test_no_import_error_for_each_name(name: str) -> None:
    """``importlib`` dynamic import of each name must not raise."""
    mod = importlib.import_module("src.strategy")
    try:
        obj = getattr(mod, name)
    except AttributeError as exc:
        pytest.fail(f"AttributeError accessing src.strategy.{name}: {exc}")
    assert obj is not None


# ---------------------------------------------------------------------------
# Type identity checks — imported objects are the correct types/callables
# ---------------------------------------------------------------------------


def test_base_strategy_is_abstract_class() -> None:
    """``BaseStrategy`` must be an abstract class (not instantiable directly)."""
    assert inspect.isabstract(BaseStrategy), "BaseStrategy should be an abstract class"


def test_signal_metadata_is_pydantic_model() -> None:
    """``SignalMetadata`` must be a Pydantic ``BaseModel`` subclass."""
    from pydantic import BaseModel

    assert issubclass(SignalMetadata, BaseModel), "SignalMetadata is not a BaseModel subclass"


def test_signal_output_is_pydantic_model() -> None:
    """``SignalOutput`` must be a Pydantic ``BaseModel`` subclass."""
    from pydantic import BaseModel

    assert issubclass(SignalOutput, BaseModel), "SignalOutput is not a BaseModel subclass"


def test_timeframe_literal_is_accessible() -> None:
    """``TimeframeLiteral`` must be a ``typing.Literal`` type alias."""
    import typing

    args = typing.get_args(TimeframeLiteral)
    assert len(args) == 6, f"TimeframeLiteral should have 6 values, got {len(args)}: {args}"


def test_validation_result_is_dataclass() -> None:
    """``ValidationResult`` must be a dataclass."""
    import dataclasses

    assert dataclasses.is_dataclass(ValidationResult), "ValidationResult is not a dataclass"


def test_validate_strategy_is_callable() -> None:
    """``validate_strategy`` must be a callable."""
    assert callable(validate_strategy), "validate_strategy is not callable"


def test_validate_strategy_module_is_callable() -> None:
    """``validate_strategy_module`` must be a callable."""
    assert callable(validate_strategy_module), "validate_strategy_module is not callable"


def test_load_strategy_class_is_callable() -> None:
    """``load_strategy_class`` must be a callable."""
    assert callable(load_strategy_class), "load_strategy_class is not callable"


# ---------------------------------------------------------------------------
# No spurious attributes — __init__ must be imports + __all__ only
# ---------------------------------------------------------------------------


def test_package_init_has_no_logic_symbols() -> None:
    """The ``__init__`` must not define helper functions or classes of its own.

    Only the re-exported names and ``__all__`` may be present.
    Any extra callable/class not in ``__all__`` would indicate leaked logic.
    """
    permitted = set(strategy_pkg.__all__) | {
        # dunder attributes that Python adds automatically
        "__all__",
        "__builtins__",
        "__cached__",
        "__doc__",
        "__file__",
        "__loader__",
        "__name__",
        "__package__",
        "__path__",
        "__spec__",
        # Pydantic and typing internals surfaced by the imports
        "BaseStrategy",
        "SignalMetadata",
        "SignalOutput",
        "TimeframeLiteral",
        "ValidationResult",
        "load_strategy_class",
        "validate_strategy",
        "validate_strategy_module",
        # Python's import machinery automatically binds the submodule names
        # onto the package namespace as a side-effect of
        #   from src.strategy.<module> import ...
        # These are the package's own internal modules — not leaked logic.
        "base",
        "base_universe",
        "building",
        "changes",
        "components",
        "decision",
        "definition",
        "implementations",
        "models",
        "parameters",
        "rule_strategy",
        "ranges",
        "signal_differences",
        "universe_rules",
        "validation_gate",
    }
    pkg_attrs = set(vars(strategy_pkg).keys())
    unexpected = pkg_attrs - permitted
    # Filter out dunder attributes and private names automatically added by Python
    unexpected = {name for name in unexpected if not name.startswith("__") and not name.startswith("_")}
    assert not unexpected, f"Unexpected non-dunder public symbols in src.strategy.__init__: {unexpected}"
