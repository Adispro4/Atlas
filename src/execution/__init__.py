"""Execution package — live order lifecycle, risk gates, virtual ledger.

Public API exports for cross-package consumption.
Subpackages: orders, state, orchestration, positions, universe.
Cross-cutting modules at root: shutdown, theoretical_monitor.

Dependency constraints (architecture.md §4):
  - src/execution/ MUST NOT import from src/backtest/.
  - src/execution/ → src/gateway/ is a one-way dependency (calls gateway
    to place orders), never the reverse.
"""

from __future__ import annotations

# ── orchestration subpackage ─────────────────────────────────────────────
from src.execution.orchestration.capital import (
    CapitalAllocator,
    CapitalSummary,
)
from src.execution.orchestration.dispatcher import (
    ComputationBudgetEnforcer,
    StrategyDispatcher,
)
from src.execution.orchestration.drift import (
    DriftAggregate,
    DriftEvaluation,
    DriftMonitor,
    DriftStrategyState,
    MetricDeviation,
    SlippageStats,
)

# ── orders subpackage ────────────────────────────────────────────────────
from src.execution.orders.execution import (
    ExecutionManager,
    OrderResult,
    VirtualLedger,
    VirtualPosition,
)
from src.execution.orders.ranking import (
    BatchEntry,
    RankedSignal,
    RankingCycle,
    SignalRanker,
    UniverseDeltaEntry,
)
from src.execution.orders.risk import (
    BracketPolicy,
    CapitalReservationChecker,
    CircuitBreakerState,
    DailyCircuitBreaker,
    DrawdownMonitor,
    GateResult,
    KillSwitchMonitor,
    KillSwitchTrigger,
    LockfileTrigger,
    RiskGate,
    RTHChecker,
    TickBasedEquityProvider,
)

# ── positions subpackage ─────────────────────────────────────────────────
from src.execution.positions.portfolio_risk import (
    PortfolioRiskPolicy,
    PortfolioValidationResult,
    PortfolioViolation,
)
from src.execution.positions.position_commands import (
    CommandResult,
    PositionCommandHandler,
)
from src.execution.positions.position_monitor import (
    DiscrepancyClassification,
    PositionMonitor,
)

# ── cross-cutting (package root) ─────────────────────────────────────────
from src.execution.shutdown import (
    ShutdownManager,
)

# ── state subpackage ─────────────────────────────────────────────────────
from src.execution.state.reconciliation import (
    BootReconciler,
    ReconciliationResult,
)
from src.execution.state.state import StatePersistence
from src.execution.theoretical_monitor import TheoreticalPerformanceMonitor

# ── universe subpackage ──────────────────────────────────────────────────
from src.execution.universe.universe_scheduler import (
    EODRefreshTask,
    UniverseRebalanceScheduler,
)


__all__: list[str] = [
    "BatchEntry",
    "BootReconciler",
    "BracketPolicy",
    "CapitalAllocator",
    "CapitalReservationChecker",
    "CapitalSummary",
    "CircuitBreakerState",
    "CommandResult",
    "ComputationBudgetEnforcer",
    "DailyCircuitBreaker",
    "DiscrepancyClassification",
    "DrawdownMonitor",
    "DriftAggregate",
    "DriftEvaluation",
    "DriftMonitor",
    "DriftStrategyState",
    "EODRefreshTask",
    "ExecutionManager",
    "GateResult",
    "KillSwitchMonitor",
    "KillSwitchTrigger",
    "LockfileTrigger",
    "MetricDeviation",
    "OrderResult",
    "PortfolioRiskPolicy",
    "PortfolioValidationResult",
    "PortfolioViolation",
    "PositionCommandHandler",
    "PositionMonitor",
    "RTHChecker",
    "RankedSignal",
    "RankingCycle",
    "ReconciliationResult",
    "RiskGate",
    "ShutdownManager",
    "SignalRanker",
    "SlippageStats",
    "StatePersistence",
    "StrategyDispatcher",
    "TheoreticalPerformanceMonitor",
    "TickBasedEquityProvider",
    "UniverseDeltaEntry",
    "UniverseRebalanceScheduler",
    "VirtualLedger",
    "VirtualPosition",
]
