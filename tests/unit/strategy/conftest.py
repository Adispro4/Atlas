"""Shared pytest fixtures for tests/unit/strategy/.

Provides reusable strategy factories, invalid-strategy factories, and
sample source-file strings that can be consumed by any test in this
package via pytest fixture injection.

Design principles
-----------------
* Every fixture is a **factory function** (not a pre-built instance) so
  that tests can request multiple independent objects in the same test
  without sharing state.
* All fixtures are scoped to ``function`` (the pytest default) — strategies
  may carry per-test state, so session-level caching is unsafe.
* No fixture duplicates logic already tested in ``test_validation_helpers.py``;
  these factories exist to reduce boilerplate in *consumer* tests, not to
  re-test the helpers themselves.
* Every factory returns a **class** (``type``), not an instance.  Tests that
  need an instance call ``factory()()`` explicitly to keep instantiation
  intent transparent.

Fixture catalogue
-----------------
valid_strategy_class
    A fully-compliant BaseStrategy subclass with a nested Parameters schema.

minimal_strategy_class
    Same as above but with minimum-viable property values (name="a",
    warmup=1, timeframe="1 min").  Useful for boundary-value tests.

missing_name_strategy_class
    Subclass that omits the ``name`` abstract property.

missing_timeframe_strategy_class
    Subclass that omits the ``timeframe`` abstract property.

missing_generate_signals_strategy_class
    Subclass that omits ``generate_signals``.

missing_on_fill_strategy_class
    Subclass that omits ``on_fill``.

bad_name_strategy_class
    Subclass with a ``name`` property that returns an invalid value
    (uppercase pattern violation).

bad_timeframe_strategy_class
    Subclass with a ``timeframe`` property returning a non-literal value.

bad_warmup_strategy_class
    Subclass with a ``min_warmup_bars`` property returning 0 (below minimum).

no_schema_strategy_class
    Subclass missing both ``Parameters`` nested class and ``parameter_model``
    attribute (Gate 5 failure).

uninstantiable_strategy_class
    Subclass whose ``__init__`` always raises RuntimeError (Gate 2 failure).

valid_strategy_source
    A multiline Python source string containing a valid BaseStrategy
    subclass.  Suitable for writing to a tmp_path file for module-level
    validation tests.

banned_import_source
    Source string containing ``import subprocess`` alongside an otherwise
    valid strategy.

forbidden_prefix_source
    Source string importing from ``src.gateway`` (isolation boundary violation).

syntax_error_source
    Source string that cannot be parsed by ``ast.parse``.

no_strategy_class_source
    Valid Python source with no BaseStrategy subclass.

clock_call_source
    Source string containing a ``time.time()`` clock-access call.

random_call_source
    Source string containing a ``random.random()`` call (WARNING only).
"""

from __future__ import annotations

import textwrap

import pandas as pd  # noqa: TC002  # runtime use inside fixture bodies
import pytest
from pydantic import BaseModel

from src.strategy.base import BaseStrategy, TimeframeLiteral


# ---------------------------------------------------------------------------
# Valid strategy factories
# ---------------------------------------------------------------------------


@pytest.fixture
def valid_strategy_class() -> type:
    """Return a fully-compliant BaseStrategy subclass with nested Parameters.

    The class satisfies all five validation gates:
    - Inherits from BaseStrategy
    - Instantiates with no arguments
    - Properties: name matches pattern, timeframe in VALID_TIMEFRAMES, warmup >= 1
    - Method signatures: correct annotations for generate_signals and on_fill
    - Parameter schema: nested Parameters(BaseModel) present
    """

    class _ValidStrategy(BaseStrategy):
        """A fully-compliant strategy used in fixture-based tests."""

        class Parameters(BaseModel):
            """Minimal parameter schema — two tunable integers."""

            fast_period: int = 10
            slow_period: int = 50

        @property
        def name(self) -> str:
            return "valid_strategy"

        @property
        def timeframe(self) -> TimeframeLiteral:
            return "5 mins"

        @property
        def min_warmup_bars(self) -> int:
            return 20

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {
                "signal": 0,
                "confidence": 0.0,
                "target_position_size": 0.0,
                "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
            }

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _ValidStrategy


@pytest.fixture
def minimal_strategy_class() -> type:
    """Return a boundary-value strategy with the minimum valid property values.

    - name: "a" (single character — minimum valid length)
    - timeframe: "1 min" (shortest interval)
    - min_warmup_bars: 1 (minimum positive integer)
    """

    class _MinimalStrategy(BaseStrategy):
        """Boundary-value strategy — minimum valid property values."""

        class Parameters(BaseModel):
            pass

        @property
        def name(self) -> str:
            return "a"

        @property
        def timeframe(self) -> TimeframeLiteral:
            return "1 min"

        @property
        def min_warmup_bars(self) -> int:
            return 1

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {
                "signal": 0,
                "confidence": 0.0,
                "target_position_size": 0.0,
                "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
            }

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _MinimalStrategy


# ---------------------------------------------------------------------------
# Invalid strategy factories — missing abstract members (Gate 1 / Gate 2)
# ---------------------------------------------------------------------------


@pytest.fixture
def missing_name_strategy_class() -> type:
    """Return a BaseStrategy subclass that omits the ``name`` abstract property.

    Attempting to instantiate this class raises ``TypeError``.
    """

    class _MissingName(BaseStrategy):
        @property
        def timeframe(self) -> TimeframeLiteral:
            return "5 mins"

        @property
        def min_warmup_bars(self) -> int:
            return 1

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {}

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _MissingName


@pytest.fixture
def missing_timeframe_strategy_class() -> type:
    """Return a BaseStrategy subclass that omits the ``timeframe`` abstract property.

    Attempting to instantiate this class raises ``TypeError``.
    """

    class _MissingTimeframe(BaseStrategy):
        @property
        def name(self) -> str:
            return "missing_tf"

        @property
        def min_warmup_bars(self) -> int:
            return 1

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {}

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _MissingTimeframe


@pytest.fixture
def missing_generate_signals_strategy_class() -> type:
    """Return a BaseStrategy subclass that omits ``generate_signals``.

    Attempting to instantiate this class raises ``TypeError``.
    """

    class _MissingGenerate(BaseStrategy):
        @property
        def name(self) -> str:
            return "missing_gs"

        @property
        def timeframe(self) -> TimeframeLiteral:
            return "5 mins"

        @property
        def min_warmup_bars(self) -> int:
            return 1

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _MissingGenerate


@pytest.fixture
def missing_on_fill_strategy_class() -> type:
    """Return a BaseStrategy subclass that omits ``on_fill``.

    Attempting to instantiate this class raises ``TypeError``.
    """

    class _MissingOnFill(BaseStrategy):
        @property
        def name(self) -> str:
            return "missing_of"

        @property
        def timeframe(self) -> TimeframeLiteral:
            return "5 mins"

        @property
        def min_warmup_bars(self) -> int:
            return 1

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {}

    return _MissingOnFill


# ---------------------------------------------------------------------------
# Invalid strategy factories — bad property values (Gate 3)
# ---------------------------------------------------------------------------


@pytest.fixture
def bad_name_strategy_class() -> type:
    """Return a strategy whose ``name`` property fails the naming pattern.

    Returns "BAD_NAME" — starts with uppercase and contains uppercase letters,
    violating the ``[a-z][a-z0-9_]*`` constraint.
    validate_strategy() must produce at least one ERROR on the 'name' property.
    """

    class _BadName(BaseStrategy):
        class Parameters(BaseModel):
            pass

        @property
        def name(self) -> str:
            return "BAD_NAME"

        @property
        def timeframe(self) -> TimeframeLiteral:
            return "5 mins"

        @property
        def min_warmup_bars(self) -> int:
            return 1

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {
                "signal": 0,
                "confidence": 0.0,
                "target_position_size": 0.0,
                "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
            }

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _BadName


@pytest.fixture
def bad_timeframe_strategy_class() -> type:
    """Return a strategy whose ``timeframe`` property returns an invalid literal.

    Returns "99 mins" — not in VALID_TIMEFRAMES.
    validate_strategy() must produce at least one ERROR on the 'timeframe' property.
    """

    class _BadTimeframe(BaseStrategy):
        class Parameters(BaseModel):
            pass

        @property
        def name(self) -> str:
            return "bad_timeframe"

        @property
        def timeframe(self) -> str:  # type: ignore[override]
            return "99 mins"

        @property
        def min_warmup_bars(self) -> int:
            return 1

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {
                "signal": 0,
                "confidence": 0.0,
                "target_position_size": 0.0,
                "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
            }

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _BadTimeframe


@pytest.fixture
def bad_warmup_strategy_class() -> type:
    """Return a strategy whose ``min_warmup_bars`` property returns 0.

    Zero is below the minimum value of 1.
    validate_strategy() must produce at least one ERROR on 'min_warmup_bars'.
    """

    class _BadWarmup(BaseStrategy):
        class Parameters(BaseModel):
            pass

        @property
        def name(self) -> str:
            return "bad_warmup"

        @property
        def timeframe(self) -> TimeframeLiteral:
            return "5 mins"

        @property
        def min_warmup_bars(self) -> int:
            return 0

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {
                "signal": 0,
                "confidence": 0.0,
                "target_position_size": 0.0,
                "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
            }

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _BadWarmup


# ---------------------------------------------------------------------------
# Invalid strategy factories — missing parameter schema (Gate 5)
# ---------------------------------------------------------------------------


@pytest.fixture
def no_schema_strategy_class() -> type:
    """Return a strategy with correct properties and signatures but no parameter schema.

    Has no nested ``Parameters`` class and no ``parameter_model`` attribute.
    validate_strategy() must produce at least one ERROR at Gate 5.
    """

    class _NoSchema(BaseStrategy):
        # Deliberately omits both Parameters nested class and parameter_model attribute.

        @property
        def name(self) -> str:
            return "no_schema"

        @property
        def timeframe(self) -> TimeframeLiteral:
            return "5 mins"

        @property
        def min_warmup_bars(self) -> int:
            return 1

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {
                "signal": 0,
                "confidence": 0.0,
                "target_position_size": 0.0,
                "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
            }

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _NoSchema


# ---------------------------------------------------------------------------
# Invalid strategy factories — instantiation failure (Gate 2)
# ---------------------------------------------------------------------------


@pytest.fixture
def uninstantiable_strategy_class() -> type:
    """Return a strategy whose ``__init__`` always raises RuntimeError.

    Both instantiation attempts (no-args and empty-dict) will fail.
    validate_strategy() must produce an ERROR at Gate 2 and exit early.
    """

    class _Uninstantiable(BaseStrategy):
        class Parameters(BaseModel):
            pass

        def __init__(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("_Uninstantiable always raises in __init__")

        @property
        def name(self) -> str:
            return "uninstantiable"

        @property
        def timeframe(self) -> TimeframeLiteral:
            return "5 mins"

        @property
        def min_warmup_bars(self) -> int:
            return 1

        def generate_signals(self, data: pd.DataFrame) -> dict:
            return {}

        def on_fill(self, fill_event: dict[str, object]) -> None:
            return None

    return _Uninstantiable


# ---------------------------------------------------------------------------
# Source-file strings for AST / module-level validation tests
# ---------------------------------------------------------------------------


@pytest.fixture
def valid_strategy_source() -> str:
    """A complete Python source string containing a valid BaseStrategy subclass.

    Contains no banned imports, correct property values, proper signatures,
    and a nested Parameters schema.  Suitable for writing to a tmp_path
    file and passing to validate_strategy_module().
    """
    return textwrap.dedent(
        """\
        from __future__ import annotations

        import pandas as pd
        from pydantic import BaseModel
        from src.strategy.base import BaseStrategy


        class FixtureValidStrategy(BaseStrategy):
            class Parameters(BaseModel):
                period: int = 10

            @property
            def name(self) -> str:
                return "fixture_valid_strategy"

            @property
            def timeframe(self) -> str:
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 20

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {
                    "signal": 0,
                    "confidence": 0.0,
                    "target_position_size": 0.0,
                    "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
                }

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None
        """
    )


@pytest.fixture
def banned_import_source() -> str:
    """Source string that imports ``subprocess`` alongside a valid strategy.

    The AST scanner must detect the banned import and report at least one
    ERROR-severity violation with ``"subprocess"`` in the description.
    """
    return textwrap.dedent(
        """\
        import subprocess

        import pandas as pd
        from pydantic import BaseModel
        from src.strategy.base import BaseStrategy


        class BannedImportStrategy(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:
                return "banned_import_strategy"

            @property
            def timeframe(self) -> str:
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None
        """
    )


@pytest.fixture
def forbidden_prefix_source() -> str:
    """Source string importing from ``src.gateway`` (isolation boundary violation).

    The AST scanner must detect the forbidden prefix and report at least one
    ERROR-severity violation mentioning ``"src.gateway"``.
    """
    return textwrap.dedent(
        """\
        from src.gateway.gateway import GatewayWrapper

        import pandas as pd
        from pydantic import BaseModel
        from src.strategy.base import BaseStrategy


        class ForbiddenPrefixStrategy(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:
                return "forbidden_prefix_strategy"

            @property
            def timeframe(self) -> str:
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {}

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None
        """
    )


@pytest.fixture
def syntax_error_source() -> str:
    """Source string that cannot be parsed by ``ast.parse``.

    The AST scanner must return exactly one structural ERROR violation whose
    description mentions "syntax".
    """
    return textwrap.dedent(
        """\
        # This file intentionally contains a syntax error.
        def (broken_function:
            pass
        """
    )


@pytest.fixture
def no_strategy_class_source() -> str:
    """Valid Python source with no BaseStrategy subclass.

    validate_strategy_module() must detect the absence of a discoverable
    class and report is_valid=False with a structural ERROR.
    """
    return textwrap.dedent(
        """\
        # A perfectly valid module — but it contains no BaseStrategy subclass.
        CONSTANT: int = 42


        def helper(x: int) -> int:
            return x * 2
        """
    )


@pytest.fixture
def clock_call_source() -> str:
    """Source string containing a ``time.time()`` system-clock access.

    The AST scanner must detect this as an ERROR-severity violation
    (determinism contract violation) with ``"time.time"`` in the description.
    """
    return textwrap.dedent(
        """\
        import time

        import pandas as pd
        from pydantic import BaseModel
        from src.strategy.base import BaseStrategy


        class ClockCallStrategy(BaseStrategy):
            class Parameters(BaseModel):
                pass

            @property
            def name(self) -> str:
                return "clock_call_strategy"

            @property
            def timeframe(self) -> str:
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                ts = time.time()  # BANNED: system clock access
                return {
                    "signal": 0,
                    "confidence": float(ts % 1),
                    "target_position_size": 0.0,
                    "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
                }

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None
        """
    )


@pytest.fixture
def random_call_source() -> str:
    """Source string containing a ``random.random()`` call.

    The AST scanner must detect this as a WARNING-severity violation
    (not an ERROR) — the strategy may still be valid if it declares
    a ``random_seed`` parameter.
    """
    return textwrap.dedent(
        """\
        import random

        import pandas as pd
        from pydantic import BaseModel
        from src.strategy.base import BaseStrategy


        class RandomCallStrategy(BaseStrategy):
            class Parameters(BaseModel):
                random_seed: int = 42

            @property
            def name(self) -> str:
                return "random_call_strategy"

            @property
            def timeframe(self) -> str:
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 1

            def generate_signals(self, data: pd.DataFrame) -> dict:
                val = random.random()  # WARNING: may violate determinism
                return {
                    "signal": 0,
                    "confidence": val,
                    "target_position_size": 0.0,
                    "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
                }

            def on_fill(self, fill_event: dict[str, object]) -> None:
                return None
        """
    )
