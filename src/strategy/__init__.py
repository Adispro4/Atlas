"""Public API for the ``src.strategy`` package.

This module re-exports the complete, stable surface area of the strategy
package.  It contains **only** import statements and the ``__all__``
declaration -- zero logic, zero side-effects.

Requirements traced: 10.1, 10.2, 10.3, 10.4
"""

from src.strategy.base import BaseStrategy, TimeframeLiteral
from src.strategy.base_universe import (
    MAX_UNIVERSE_SIZE,
    VALID_REBALANCE_FREQUENCIES,
    BaseUniverseStrategy,
    RebalanceFrequencyLiteral,
    load_universe,
)
from src.strategy.models import (
    BacktestAssumptions,
    PortfolioTarget,
    PortfolioTargetDict,
    SignalDict,
    SignalMetadata,
    SignalOutput,
)
from src.strategy.validation_gate import (
    ValidationResult,
    load_strategy_class,
    validate_strategy,
    validate_strategy_module,
    verify_universe_strategy_determinism,
)


__all__: list[str] = [  # noqa: RUF022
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
