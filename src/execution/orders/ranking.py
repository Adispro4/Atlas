"""Execution-layer ranking engine for entry priority signal selection (Feature 9.6).

Provides data models (``BatchEntry``, ``UniverseDeltaEntry``, ``RankedSignal``)
and the stateless ``RankingCycle`` class that scores, sorts, and selects
signals within a capital-constrained batch.

``SignalRanker`` (async coordinator) is defined in this module and
implemented in Layer 4 (Tasks 11.x).

Dependency constraints (architecture.md S4):
    src/execution/ -> src/core/ (allowed)
    src/execution/ -> src/strategy/ (allowed, lazy import only)
    src/execution/ must NOT import src/backtest/
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from src.core.const import (
    RANKING_DEFAULT_LOOKBACK,
    RANKING_MAX_LOOKBACK,
    RANKING_VALID_LOOKBACK_KEYS,
    RANKING_VALID_WEIGHT_KEYS,
)
from src.core.precision import to_execution_decimal
from src.core.ranking import compute_composite_score


if TYPE_CHECKING:
    from pathlib import Path

    import numpy as np
    from numpy.typing import NDArray

    from src.core.config import RankingConfig, SystemConfig
    from src.execution.orchestration.capital import CapitalSummary
    from src.strategy.models import SignalOutput

__all__: list[str] = [
    "BatchEntry",
    "RankedSignal",
    "RankingCycle",
    "SignalRanker",
    "UniverseDeltaEntry",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}
"""Logging domain tag for ranking operations (product_requirements.md S3)."""

_ZERO_DECIMAL = Decimal("0")


# ═══════════════════════════════════════════════════════════════════════════════
# Data model dataclasses
# ═══════════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class BatchEntry:
    """One validated non-flat signal awaiting ranking."""

    strategy_name: str
    signal: SignalOutput
    contract: Any
    last_price: float
    bar_close_time: datetime
    timeframe: str
    close: NDArray[np.float64]
    high: NDArray[np.float64]
    low: NDArray[np.float64]
    arrival_order: int
    rebalance_id: str


@dataclass(frozen=True)
class UniverseDeltaEntry:
    """One delta order from a universe strategy rebalance cycle."""

    strategy_name: str
    symbol: str
    action: str
    quantity: float
    limit_price: float
    target_weight: float
    signal: SignalOutput
    contract: Any
    is_exit: bool
    bracket_policy: Any
    rebalance_id: str


@dataclass(frozen=True)
class RankedSignal:
    """Scored signal with ranking outcome -- used for audit persistence."""

    ranking_cycle_id: str
    bar_timestamp: str
    timeframe: str
    strategy_name: str
    strategy_type: str
    symbol: str
    signal_direction: int
    raw_score: float
    rank_position: int
    outcome: str
    estimated_notional: float
    available_capital: float
    tier: int
    created_at: str


@dataclass
class _SignalBatch:
    """Mutable internal state for one (timeframe, bar_close_time) batch.

    Not exported. Created on first enqueue/skip for a given bar close,
    discarded after ranking completes.
    """

    timeframe: str
    bar_close_time: datetime
    expected_count: int
    received_count: int = 0
    entries: list[BatchEntry] = field(default_factory=list)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    executed: bool = False


# ═══════════════════════════════════════════════════════════════════════════════
# RankingCycle -- stateless per-cycle ranking logic
# ═══════════════════════════════════════════════════════════════════════════════


class RankingCycle:
    """Stateless per-cycle ranking computation.

    Accepts a frozen snapshot of batch entries, config, and capital state.
    Produces a list of ``RankedSignal`` records and an ordered submission
    list. No I/O, no side effects, no async -- pure synchronous logic.
    """

    def __init__(
        self,
        entries: list[BatchEntry],
        ranking_config: RankingConfig,
        capital_summaries: dict[str, CapitalSummary],
        strategy_parameters: dict[str, dict[str, Any]],
        kill_switch_active: bool,
        cycle_id: str,
        notifier: Any | None = None,
    ) -> None:
        self._entries = entries
        self._ranking_config = ranking_config
        self._capital_summaries = capital_summaries
        self._strategy_parameters = strategy_parameters
        self._kill_switch_active = kill_switch_active
        self._cycle_id = cycle_id
        self._notifier = notifier
        self._created_at = datetime.now(UTC).isoformat()

    # ── Public API ───────────────────────────────────────────────

    def execute(self) -> tuple[list[BatchEntry], list[RankedSignal]]:
        """Run Tier 1 (optionally Tier 2) ranking.

        Returns
        -------
        tuple[list[BatchEntry], list[RankedSignal]]
            Ordered list of ``BatchEntry`` to submit (in submission order)
            and a complete list of ``RankedSignal`` for audit persistence
            (all signals, including rejected ones).
        """
        # EC-5: Kill switch abort
        if self._kill_switch_active:
            logger.critical(
                "Ranking cycle %s aborted -- kill switch active",
                self._cycle_id,
                extra=_DOMAIN,
            )
            return ([], [])

        # EC-1: Empty batch
        if not self._entries:
            return ([], [])

        # Disabled mode (Req 1.1): arrival-order pass-through, no scoring, no audit
        if not self._ranking_config.enabled:
            ordered = sorted(self._entries, key=lambda e: e.arrival_order)
            return (ordered, [])

        # EC-2 / Req 1.4: Single signal bypass
        if len(self._entries) == 1:
            return (list(self._entries), [])

        return self._score_and_rank()

    def _score_and_rank(self) -> tuple[list[BatchEntry], list[RankedSignal]]:
        """Score all entries and run Tier 1 (optionally Tier 2)."""
        # Score all entries
        scored: list[tuple[BatchEntry, float]] = [(entry, self._score_entry(entry)) for entry in self._entries]

        # Run Tier 1
        tier1_submissions, tier1_audit = self._tier1_rank(scored)

        # Kill switch re-check (EC-5)
        if self._kill_switch_active:
            logger.critical(
                "Ranking cycle %s aborted mid-cycle -- kill switch activated",
                self._cycle_id,
                extra=_DOMAIN,
            )
            return ([], tier1_audit)

        if not self._ranking_config.cross_strategy_enabled:
            return ([entry for entry, _ in tier1_submissions], tier1_audit)

        # Tier 2: cross-strategy priority ordering
        tier1_by_strategy = self._group_by_strategy(tier1_submissions)
        return self._tier2_rank(tier1_by_strategy, tier1_audit)

    # ── Scoring ──────────────────────────────────────────────────

    def _score_entry(self, entry: BatchEntry) -> float:
        """Compute composite score for one signal using resolved weights/lookbacks."""
        weights = self._resolve_weights(entry.strategy_name)
        lookbacks = self._resolve_lookbacks(entry.strategy_name)
        return compute_composite_score(
            entry.close,
            entry.high,
            entry.low,
            weights,
            lookbacks,
        )

    def _resolve_weights(self, strategy_name: str) -> dict[str, float]:
        """Resolve per-strategy weight overrides -> global -> 0.0 fallback.

        Invalid per-strategy overrides (non-finite, negative, unrecognised
        keys) are rejected with WARNING log and fall back to global (Req 3.9).
        """
        params = self._strategy_parameters.get(strategy_name, {})
        per_strategy: dict[str, Any] = params.get("ranking_weights", {})

        resolved: dict[str, float] = {}
        for key in RANKING_VALID_WEIGHT_KEYS:
            if key in per_strategy:
                val = per_strategy[key]
                if isinstance(val, int | float) and math.isfinite(val) and val >= 0:
                    resolved[key] = float(val)
                else:
                    logger.warning(
                        "Invalid per-strategy ranking_weights.%s = %r for %s -- falling back to global config",
                        key,
                        val,
                        strategy_name,
                        extra=_DOMAIN,
                    )
                    resolved[key] = float(self._ranking_config.weights.get(key, 0.0))
            else:
                resolved[key] = float(self._ranking_config.weights.get(key, 0.0))

        # Warn about unrecognised keys in the override
        for key in per_strategy:
            if key not in RANKING_VALID_WEIGHT_KEYS:
                logger.warning(
                    "Unrecognised per-strategy ranking_weights key '%s' for %s "
                    "-- ignored, falling back to global config",
                    key,
                    strategy_name,
                    extra=_DOMAIN,
                )

        return resolved

    def _resolve_lookbacks(self, strategy_name: str) -> dict[str, int]:
        """Resolve per-strategy lookback overrides -> global -> 14 fallback.

        Invalid per-strategy overrides (non-integer, out of range [1, 500],
        unrecognised keys) are rejected with WARNING log and fall back to
        global (Req 3.8, 3.9).
        """
        params = self._strategy_parameters.get(strategy_name, {})
        per_strategy: dict[str, Any] = params.get("ranking_lookback_periods", {})

        resolved: dict[str, int] = {}
        for key in RANKING_VALID_LOOKBACK_KEYS:
            if key in per_strategy:
                val = per_strategy[key]
                if isinstance(val, int) and not isinstance(val, bool) and 1 <= val <= RANKING_MAX_LOOKBACK:
                    resolved[key] = val
                else:
                    logger.warning(
                        "Invalid per-strategy ranking_lookback_periods.%s = %r for %s -- falling back to global config",
                        key,
                        val,
                        strategy_name,
                        extra=_DOMAIN,
                    )
                    resolved[key] = int(self._ranking_config.lookback_periods.get(key, RANKING_DEFAULT_LOOKBACK))
            else:
                resolved[key] = int(self._ranking_config.lookback_periods.get(key, RANKING_DEFAULT_LOOKBACK))

        # Warn about unrecognised keys
        for key in per_strategy:
            if key not in RANKING_VALID_LOOKBACK_KEYS:
                logger.warning(
                    "Unrecognised per-strategy ranking_lookback_periods key '%s' for %s -- ignored",
                    key,
                    strategy_name,
                    extra=_DOMAIN,
                )

        return resolved

    # ── Tier 1: per-strategy capital-constrained ranking ─────────

    def _tier1_rank(
        self,
        scored: list[tuple[BatchEntry, float]],
    ) -> tuple[list[tuple[BatchEntry, float]], list[RankedSignal]]:
        """Per-strategy capital-constrained ranking (Tier 1)."""
        groups: dict[str, list[tuple[BatchEntry, float]]] = {}
        for entry, score in scored:
            groups.setdefault(entry.strategy_name, []).append((entry, score))

        all_submissions: list[tuple[BatchEntry, float]] = []
        all_audit: list[RankedSignal] = []

        for strategy_name, group in sorted(groups.items()):
            submissions, audit = self._rank_strategy_group(strategy_name, group, tier=1)
            all_submissions.extend(submissions)
            all_audit.extend(audit)

        return (all_submissions, all_audit)

    def _rank_strategy_group(
        self,
        strategy_name: str,
        group: list[tuple[BatchEntry, float]],
        tier: int,
    ) -> tuple[list[tuple[BatchEntry, float]], list[RankedSignal]]:
        """Rank and capital-check one strategy's signals."""
        # Get capital summary (Req 4.2)
        try:
            summary = self._capital_summaries[strategy_name]
        except KeyError:
            logger.critical(
                "Strategy '%s' not in capital config -- skipping all signals "
                "(configuration defect, spec_phase_issues #2)",
                strategy_name,
                extra=_DOMAIN,
            )
            if self._notifier is not None:
                self._notifier.notify(
                    "CRITICAL",
                    "strategy_skipped",
                    f"'{strategy_name}' has no weight in the portfolio, so all its signals are skipped.",
                    strategy_name,
                )
            return self._build_audit_for_skip(group, outcome="capital_config_missing", tier=tier)

        available: Decimal = summary.available

        # Req 4.10: available <= 0 -> all capital_exhausted
        if available <= _ZERO_DECIMAL:
            logger.warning(
                "Strategy '%s' has no available capital (available=%s) -- all signals skipped",
                strategy_name,
                available,
                extra=_DOMAIN,
            )
            return self._build_audit_for_skip(group, outcome="capital_exhausted", tier=tier, available=available)

        # Sort by score descending, tiebreaker: (strategy_name, symbol) asc (EC-3)
        sorted_group = sorted(
            group,
            key=lambda item: (
                -item[1],
                item[0].strategy_name,
                getattr(item[0].contract, "symbol", ""),
            ),
        )

        remaining: Decimal = available
        submissions: list[tuple[BatchEntry, float]] = []
        audit: list[RankedSignal] = []
        rank_pos = 1

        for entry, score in sorted_group:
            symbol = getattr(entry.contract, "symbol", "UNKNOWN")

            # Req 4.9: price unavailable
            if entry.last_price <= 0.0 or not math.isfinite(entry.last_price):
                logger.warning(
                    "Signal skipped (price_unavailable): strategy=%s symbol=%s last_price=%r",
                    strategy_name,
                    symbol,
                    entry.last_price,
                    extra=_DOMAIN,
                )
                audit.append(self._make_audit(entry, score, rank_pos, "price_unavailable", 0.0, float(remaining), tier))
                rank_pos += 1
                continue

            # Capital estimation (NFR-2: all Decimal)
            delta_qty: Decimal = to_execution_decimal(abs(entry.signal.target_position_size))
            price_dec: Decimal = to_execution_decimal(entry.last_price)
            notional: Decimal = delta_qty * price_dec

            if notional <= remaining:
                submissions.append((entry, score))
                remaining -= notional
                audit.append(
                    self._make_audit(entry, score, rank_pos, "submitted", float(notional), float(remaining), tier)
                )
            else:
                # Req 4.5: skip-and-continue (lower-notional signal may still fit)
                logger.warning(
                    "Signal skipped (capital_exhausted): strategy=%s symbol=%s notional=%s remaining=%s",
                    strategy_name,
                    symbol,
                    notional,
                    remaining,
                    extra=_DOMAIN,
                )
                audit.append(
                    self._make_audit(
                        entry, score, rank_pos, "capital_exhausted", float(notional), float(remaining), tier
                    )
                )
            rank_pos += 1

        return (submissions, audit)

    # ── Tier 2: cross-strategy priority ordering ─────────────────

    def _tier2_rank(
        self,
        tier1_accepted: list[tuple[str, list[tuple[BatchEntry, float]]]],
        tier1_audit: list[RankedSignal],
    ) -> tuple[list[BatchEntry], list[RankedSignal]]:
        """Cross-strategy priority ordering (Tier 2).

        Called only when ``cross_strategy_enabled=true``.
        Tier 1 rejection records are merged into the final audit
        to satisfy Property 12 (every signal gets exactly one audit row).
        """
        # Build strategy ordering: priority list first, then alphabetical remainder
        priority = list(self._ranking_config.strategy_priority)
        all_names = {name for name, _ in tier1_accepted}
        unlisted = sorted(all_names - set(priority))
        strategy_order = [n for n in priority if n in all_names] + unlisted

        # Map strategy -> scored entries
        strategy_entries: dict[str, list[tuple[BatchEntry, float]]] = dict(tier1_accepted)

        # Account-level remaining capital
        account_remaining: Decimal = sum(
            (s.available for s in self._capital_summaries.values()),
            _ZERO_DECIMAL,
        )

        all_submissions: list[BatchEntry] = []
        all_audit: list[RankedSignal] = []
        rank_pos = 1

        for strat_name in strategy_order:
            scored_entries = strategy_entries.get(strat_name, [])
            if not scored_entries:
                continue

            # Per-strategy ceiling (Req 5.6)
            strategy_allocated = self._capital_summaries.get(strat_name)
            strategy_cap: Decimal = strategy_allocated.allocated if strategy_allocated else _ZERO_DECIMAL
            ceiling: Decimal = min(account_remaining, strategy_cap)
            remaining_for_strat: Decimal = ceiling

            for entry, score in scored_entries:
                symbol = getattr(entry.contract, "symbol", "UNKNOWN")

                if entry.last_price <= 0.0 or not math.isfinite(entry.last_price):
                    all_audit.append(
                        self._make_audit(entry, score, rank_pos, "price_unavailable", 0.0, float(ceiling), 2)
                    )
                    rank_pos += 1
                    continue

                delta_qty: Decimal = to_execution_decimal(abs(entry.signal.target_position_size))
                price_dec: Decimal = to_execution_decimal(entry.last_price)
                notional: Decimal = delta_qty * price_dec

                if notional <= remaining_for_strat and notional <= account_remaining:
                    all_submissions.append(entry)
                    remaining_for_strat -= notional
                    account_remaining -= notional
                    all_audit.append(
                        self._make_audit(
                            entry, score, rank_pos, "submitted", float(notional), float(account_remaining), 2
                        )
                    )
                else:
                    logger.warning(
                        "Signal skipped (cross_strategy_capital_exhausted): "
                        "strategy=%s symbol=%s notional=%s account_remaining=%s",
                        strat_name,
                        symbol,
                        notional,
                        account_remaining,
                        extra=_DOMAIN,
                    )
                    all_audit.append(
                        self._make_audit(
                            entry,
                            score,
                            rank_pos,
                            "cross_strategy_capital_exhausted",
                            float(notional),
                            float(account_remaining),
                            2,
                        )
                    )
                rank_pos += 1

        # Log Tier 2 summary (Req 5.7)
        submitted_count = sum(1 for a in all_audit if a.outcome == "submitted")
        rejected_count = len(all_audit) - submitted_count
        total_notional = sum(a.estimated_notional for a in all_audit if a.outcome == "submitted")
        logger.info(
            "Tier 2 complete: cycle=%s strategies=%d accepted=%d rejected=%d notional=%.2f",
            self._cycle_id,
            len(strategy_order),
            submitted_count,
            rejected_count,
            total_notional,
            extra=_DOMAIN,
        )

        # Merge Tier 1 rejection records so every signal has exactly one audit row (Property 12)
        tier1_rejections = [a for a in tier1_audit if a.outcome != "submitted"]
        all_audit.extend(tier1_rejections)

        return (all_submissions, all_audit)

    # ── Helpers ──────────────────────────────────────────────────

    @staticmethod
    def _group_by_strategy(
        entries: list[tuple[BatchEntry, float]],
    ) -> list[tuple[str, list[tuple[BatchEntry, float]]]]:
        """Group scored entries by strategy_name preserving per-strategy order."""
        groups: dict[str, list[tuple[BatchEntry, float]]] = {}
        for entry, score in entries:
            groups.setdefault(entry.strategy_name, []).append((entry, score))
        return list(groups.items())

    def _make_audit(
        self,
        entry: BatchEntry,
        score: float,
        rank_position: int,
        outcome: str,
        estimated_notional: float,
        available_capital: float,
        tier: int,
    ) -> RankedSignal:
        """Build a single audit record."""
        return RankedSignal(
            ranking_cycle_id=self._cycle_id,
            bar_timestamp=entry.bar_close_time.isoformat(),
            timeframe=entry.timeframe,
            strategy_name=entry.strategy_name,
            strategy_type="single_symbol",
            symbol=getattr(entry.contract, "symbol", "UNKNOWN"),
            signal_direction=entry.signal.signal,
            raw_score=score,
            rank_position=rank_position,
            outcome=outcome,
            estimated_notional=estimated_notional,
            available_capital=available_capital,
            tier=tier,
            created_at=self._created_at,
        )

    def _build_audit_for_skip(
        self,
        group: list[tuple[BatchEntry, float]],
        outcome: str,
        tier: int,
        available: Decimal | None = None,
    ) -> tuple[list[tuple[BatchEntry, float]], list[RankedSignal]]:
        """Build audit records for an entirely-skipped strategy group."""
        audit: list[RankedSignal] = []
        avail_float = float(available) if available is not None else 0.0
        for rank_pos, (entry, score) in enumerate(group, start=1):
            audit.append(self._make_audit(entry, score, rank_pos, outcome, 0.0, avail_float, tier))
        return ([], audit)


# ═══════════════════════════════════════════════════════════════════════════════
# SignalRanker -- async batch coordinator + audit persistence
# ═══════════════════════════════════════════════════════════════════════════════

# DDL for signal_rankings audit table
_SIGNAL_RANKINGS_DDL = """\
CREATE TABLE IF NOT EXISTS signal_rankings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ranking_cycle_id TEXT NOT NULL,
    bar_timestamp TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    strategy_name TEXT NOT NULL,
    strategy_type TEXT NOT NULL,
    symbol TEXT NOT NULL,
    signal_direction INTEGER NOT NULL,
    raw_score REAL NOT NULL,
    rank_position INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    estimated_notional REAL NOT NULL,
    available_capital REAL NOT NULL,
    tier INTEGER NOT NULL,
    created_at TEXT NOT NULL
)"""

_IDX_CYCLE = "CREATE INDEX IF NOT EXISTS idx_signal_rankings_cycle ON signal_rankings (ranking_cycle_id)"
_IDX_STRATEGY = (
    "CREATE INDEX IF NOT EXISTS idx_signal_rankings_strategy ON signal_rankings (strategy_name, bar_timestamp)"
)

_INSERT_AUDIT = (
    "INSERT INTO signal_rankings "
    "(ranking_cycle_id, bar_timestamp, timeframe, strategy_name, strategy_type, "
    "symbol, signal_direction, raw_score, rank_position, outcome, "
    "estimated_notional, available_capital, tier, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


class SignalRanker:
    """Async batch coordinator for signal ranking and submission.

    Manages batch lifecycle, coordinates across strategy tasks via
    ``asyncio.Event``, delegates ranking logic to ``RankingCycle``,
    persists audit records to the ``signal_rankings`` table.

    All methods run exclusively in the asyncio event loop thread.
    No ``threading.Lock`` needed (tech_constraints.md S2).
    """

    def __init__(
        self,
        config: SystemConfig,
        capital_allocator: Any,
        execution_manager: Any,
        kill_switch_event: asyncio.Event,
        shutdown_event: asyncio.Event | None = None,
        audit_db_path: Path | None = None,
        notifier: Any | None = None,
    ) -> None:
        self._config = config
        self._ranking_config = config.ranking
        self._capital_allocator = capital_allocator
        self._execution_manager = execution_manager
        self._kill_switch_event = kill_switch_event
        self._shutdown_event = shutdown_event
        self._audit_db_path = audit_db_path
        self._notifier = notifier

        self._active_counts: dict[str, int] = {}
        self._batches: dict[tuple[str, datetime], _SignalBatch] = {}
        self._arrival_counter: int = 0
        self._audit_conn: sqlite3.Connection | None = None

    # ── Public API ───────────────────────────────────────────────

    def set_active_count(self, timeframe: str, count: int) -> None:
        """Set expected strategy count for a timeframe.

        Called by ``StrategyDispatcher`` during strategy activation,
        deactivation, or isolation.
        """
        self._active_counts[timeframe] = count

    async def enqueue(self, entry: BatchEntry) -> None:
        """Add a non-flat validated signal to the current batch.

        When ``ranking.enabled=False``: pass-through to ``submit_signal()``.
        When ``ranking.enabled=True``: adds to batch, blocks until ranking
        and submission complete for the entire batch.
        """
        if not self._ranking_config.enabled:
            await self._submit_one(entry)
            return

        batch = self._get_or_create_batch(entry.timeframe, entry.bar_close_time)
        batch.entries.append(entry)
        batch.received_count += 1

        if batch.received_count >= batch.expected_count:
            await self._execute_ranking(batch)

        timeout_sec = self._compute_batch_timeout(entry.timeframe)
        try:
            await asyncio.wait_for(batch.done_event.wait(), timeout=timeout_sec)
        except TimeoutError:
            if not batch.executed:
                await self._execute_ranking(batch)
            else:
                # Batch already executed (or mid-execution) — the entry is
                # already in batch.entries and will be/was submitted by the
                # in-progress execution loop.  Do NOT submit again to avoid
                # double-submission (T1-2 fix).
                logger.warning(
                    "Batch timeout fired but ranking already executed for "
                    "timeframe=%s bar_close=%s — skipping duplicate submission "
                    "for strategy=%s",
                    entry.timeframe,
                    entry.bar_close_time.isoformat(),
                    entry.strategy_name,
                    extra=_DOMAIN,
                )

    async def notify_skip(self, timeframe: str, bar_close_time: datetime) -> None:
        """Notify that a strategy completed for this bar without a signal.

        Called for flat signals, failures, warmup, freshness/no-fly rejections.
        When ``ranking.enabled=False``: immediate return (no-op).
        """
        if not self._ranking_config.enabled:
            return

        batch = self._get_or_create_batch(timeframe, bar_close_time)
        batch.received_count += 1

        if batch.received_count >= batch.expected_count:
            await self._execute_ranking(batch)

    async def rank_universe_orders(
        self,
        strategy_name: str,
        entries: list[UniverseDeltaEntry],
        bar_close_time: datetime,
    ) -> None:
        """Rank and submit universe strategy delta orders.

        When ``universe_ranking_enabled=False``: submits in original order.
        When ``universe_ranking_enabled=True``: splits exit/entry, ranks by
        ``abs(target_weight)`` descending within each group, submits exits
        first, then entries with capital check.

        Persists audit rows to ``signal_rankings`` for every processed
        order (Req 6.4: ``strategy_type='universe'``).
        """
        cycle_id = uuid.uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        bar_ts = bar_close_time.isoformat()
        audit_records: list[RankedSignal] = []

        if not self._ranking_config.universe_ranking_enabled:
            for rank_pos, ude in enumerate(entries, start=1):
                audit_records.append(
                    self._make_universe_audit(
                        ude,
                        cycle_id,
                        bar_ts,
                        strategy_name,
                        rank_pos,
                        "submitted",
                        created_at,
                    )
                )
                await self._submit_universe_entry(ude, strategy_name, bar_close_time)
            if audit_records:
                self._persist_audit(audit_records)
            return

        exits = [e for e in entries if e.is_exit]
        new_entries = [e for e in entries if not e.is_exit]

        exits.sort(key=lambda e: (-abs(e.target_weight), e.symbol))
        new_entries.sort(key=lambda e: (-abs(e.target_weight), e.symbol))

        rank_pos = 1
        for ude in exits:
            audit_records.append(
                self._make_universe_audit(
                    ude,
                    cycle_id,
                    bar_ts,
                    strategy_name,
                    rank_pos,
                    "submitted",
                    created_at,
                )
            )
            await self._submit_universe_entry(ude, strategy_name, bar_close_time)
            rank_pos += 1

        for ude in new_entries:
            if self._kill_switch_event.is_set():
                logger.critical(
                    "Universe ranking aborted -- kill switch active: strategy=%s",
                    strategy_name,
                    extra=_DOMAIN,
                )
                # Record remaining entries as kill_switch_aborted
                audit_records.append(
                    self._make_universe_audit(
                        ude,
                        cycle_id,
                        bar_ts,
                        strategy_name,
                        rank_pos,
                        "kill_switch_aborted",
                        created_at,
                    )
                )
                rank_pos += 1
                # Also record any entries after this one
                remaining_new = new_entries[new_entries.index(ude) + 1 :]
                for remaining_ude in remaining_new:
                    audit_records.append(
                        self._make_universe_audit(
                            remaining_ude,
                            cycle_id,
                            bar_ts,
                            strategy_name,
                            rank_pos,
                            "kill_switch_aborted",
                            created_at,
                        )
                    )
                    rank_pos += 1
                break
            # Capital check for entries (Req 6.5)
            try:
                summaries = self._capital_allocator.get_all_summaries()
                strat_summary = summaries.get(strategy_name)
                if strat_summary is not None and ude.limit_price > 0.0 and ude.quantity > 0.0:
                    available: Decimal = strat_summary.available
                    notional = to_execution_decimal(abs(ude.quantity)) * to_execution_decimal(ude.limit_price)
                    if notional > available:
                        logger.warning(
                            "Universe entry skipped (capital_exhausted): strategy=%s symbol=%s "
                            "notional=%s available=%s",
                            strategy_name,
                            ude.symbol,
                            notional,
                            available,
                            extra=_DOMAIN,
                        )
                        audit_records.append(
                            self._make_universe_audit(
                                ude,
                                cycle_id,
                                bar_ts,
                                strategy_name,
                                rank_pos,
                                "capital_exhausted",
                                created_at,
                            )
                        )
                        rank_pos += 1
                        continue
            except (TypeError, AttributeError):
                pass  # Allocator unavailable or mock — skip capital check, rely on Gate 7
            audit_records.append(
                self._make_universe_audit(
                    ude,
                    cycle_id,
                    bar_ts,
                    strategy_name,
                    rank_pos,
                    "submitted",
                    created_at,
                )
            )
            await self._submit_universe_entry(ude, strategy_name, bar_close_time)
            rank_pos += 1

        if audit_records:
            self._persist_audit(audit_records)

    @staticmethod
    def _make_universe_audit(
        ude: UniverseDeltaEntry,
        cycle_id: str,
        bar_timestamp: str,
        strategy_name: str,
        rank_position: int,
        outcome: str,
        created_at: str,
    ) -> RankedSignal:
        """Build an audit record for a universe delta order (Req 6.4)."""
        return RankedSignal(
            ranking_cycle_id=cycle_id,
            bar_timestamp=bar_timestamp,
            timeframe="1 day",
            strategy_name=strategy_name,
            strategy_type="universe",
            symbol=ude.symbol,
            signal_direction=ude.signal.signal,
            raw_score=abs(ude.target_weight),
            rank_position=rank_position,
            outcome=outcome,
            estimated_notional=abs(ude.quantity * ude.limit_price),
            available_capital=0.0,
            tier=0,
            created_at=created_at,
        )

    def initialize_db(self) -> None:
        """Create ``signal_rankings`` table if it does not exist. WAL mode."""
        if self._audit_db_path is None:
            return
        conn = self._get_audit_conn()
        conn.execute(_SIGNAL_RANKINGS_DDL)
        conn.execute(_IDX_CYCLE)
        conn.execute(_IDX_STRATEGY)
        conn.commit()

    # ── Private methods ──────────────────────────────────────────

    def _get_or_create_batch(
        self,
        timeframe: str,
        bar_close_time: datetime,
    ) -> _SignalBatch:
        """Create ``_SignalBatch`` on first enqueue/skip for a bar close."""
        key = (timeframe, bar_close_time)
        if key not in self._batches:
            expected = self._active_counts.get(timeframe, 0)
            self._batches[key] = _SignalBatch(
                timeframe=timeframe,
                bar_close_time=bar_close_time,
                expected_count=expected,
            )
        return self._batches[key]

    async def _execute_ranking(self, batch: _SignalBatch) -> None:
        """Score, sort, submit, audit, then set done_event."""
        if batch.executed:
            return
        batch.executed = True

        cycle_id = uuid.uuid4().hex
        capital_summaries = self._capital_allocator.get_all_summaries()

        strategy_params: dict[str, dict[str, Any]] = {}
        for entry in batch.entries:
            if entry.strategy_name not in strategy_params:
                strategy_params[entry.strategy_name] = self._execution_manager.get_strategy_ranking_params(
                    entry.strategy_name,
                )

        cycle = RankingCycle(
            entries=batch.entries,
            ranking_config=self._ranking_config,
            capital_summaries=capital_summaries,
            strategy_parameters=strategy_params,
            kill_switch_active=self._kill_switch_event.is_set(),
            cycle_id=cycle_id,
            notifier=self._notifier,
        )

        submissions, audit_records = cycle.execute()

        submitted_count = 0
        rejected_count = 0
        total_notional = 0.0

        for entry in submissions:
            if self._kill_switch_event.is_set():
                logger.critical(
                    "Ranking submission aborted mid-cycle -- kill switch: cycle=%s",
                    cycle_id,
                    extra=_DOMAIN,
                )
                break

            if self._shutdown_event is not None and self._shutdown_event.is_set():
                logger.warning(
                    "Ranking submission aborted -- shutdown in progress: cycle=%s",
                    cycle_id,
                    extra=_DOMAIN,
                )
                break

            try:
                await self._execution_manager.submit_signal(
                    strategy_name=entry.strategy_name,
                    signal=entry.signal,
                    contract=entry.contract,
                    last_price=entry.last_price,
                    bar_close_time=entry.bar_close_time,
                    timeframe=entry.timeframe,
                    rebalance_id=entry.rebalance_id,
                )
                submitted_count += 1
            except Exception:
                logger.exception(
                    "Failed to submit signal: strategy=%s symbol=%s cycle=%s",
                    entry.strategy_name,
                    getattr(entry.contract, "symbol", "?"),
                    cycle_id,
                    extra=_DOMAIN,
                )
                rejected_count += 1

        if audit_records:
            self._persist_audit(audit_records)
            total_notional = sum(r.estimated_notional for r in audit_records if r.outcome == "submitted")
            rejected_count = sum(1 for r in audit_records if r.outcome != "submitted")

        logger.info(
            "Ranking cycle complete: cycle=%s batch_size=%d accepted=%d rejected=%d notional=%.2f",
            cycle_id,
            len(batch.entries),
            submitted_count,
            rejected_count,
            total_notional,
            extra=_DOMAIN,
        )

        batch.done_event.set()

        key = (batch.timeframe, batch.bar_close_time)
        self._batches.pop(key, None)

    def _persist_audit(self, records: list[RankedSignal]) -> None:
        """Write audit rows in a single SQLite transaction. WAL mode.

        On failure: log WARNING and continue -- audit failure MUST NOT
        block order flow (Req 8.4).
        """
        if self._audit_db_path is None:
            return
        try:
            conn = self._get_audit_conn()
            conn.executemany(
                _INSERT_AUDIT,
                [
                    (
                        r.ranking_cycle_id,
                        r.bar_timestamp,
                        r.timeframe,
                        r.strategy_name,
                        r.strategy_type,
                        r.symbol,
                        r.signal_direction,
                        r.raw_score,
                        r.rank_position,
                        r.outcome,
                        r.estimated_notional,
                        r.available_capital,
                        r.tier,
                        r.created_at,
                    )
                    for r in records
                ],
            )
            conn.commit()
        except sqlite3.Error:
            logger.warning(
                "Audit write failed for %d ranking records -- continuing without audit",
                len(records),
                extra=_DOMAIN,
            )

    def _get_audit_conn(self) -> sqlite3.Connection:
        """Open or reuse a WAL-mode connection to audit.sqlite."""
        if self._audit_conn is None:
            if self._audit_db_path is None:
                msg = "audit_db_path is None but _get_audit_conn was called"
                raise RuntimeError(msg)
            from src.core.db import open_audit_connection

            self._audit_conn = open_audit_connection(self._audit_db_path)
        return self._audit_conn

    async def _submit_one(self, entry: BatchEntry) -> None:
        """Pass-through submission of a single entry (disabled mode or late arrival)."""
        try:
            await self._execution_manager.submit_signal(
                strategy_name=entry.strategy_name,
                signal=entry.signal,
                contract=entry.contract,
                last_price=entry.last_price,
                bar_close_time=entry.bar_close_time,
                timeframe=entry.timeframe,
                rebalance_id=entry.rebalance_id,
            )
        except Exception:
            logger.exception(
                "Pass-through submit failed: strategy=%s symbol=%s",
                entry.strategy_name,
                getattr(entry.contract, "symbol", "?"),
                extra=_DOMAIN,
            )

    async def _submit_universe_entry(
        self,
        ude: UniverseDeltaEntry,
        strategy_name: str,
        bar_close_time: datetime,
    ) -> None:
        """Submit a single universe delta order."""
        try:
            await self._execution_manager.submit_signal(
                strategy_name=strategy_name,
                signal=ude.signal,
                contract=ude.contract,
                last_price=ude.limit_price,
                bar_close_time=bar_close_time,
                timeframe="1 day",
                bracket_policy=ude.bracket_policy,
                rebalance_id=ude.rebalance_id,
                strategy_type="universe",
                is_exit_order=ude.is_exit,
            )
        except Exception:
            logger.exception(
                "Universe order submission failed: strategy=%s symbol=%s",
                strategy_name,
                ude.symbol,
                extra=_DOMAIN,
            )

    def _compute_batch_timeout(self, timeframe: str) -> float:
        """Derive batch timeout from the timeframe's max computation budget x 2."""
        budgets = self._config.strategy.computation_time_budgets_ms
        budget_ms = budgets.get(timeframe, self._config.strategy.computation_time_budget_ms)
        return (budget_ms * 2) / 1000.0
