"""Portfolio-level risk validation engine for universe strategies (US-07).

Validates an entire ``PortfolioTarget`` before delta computation, enforcing:
  - Weight sum ≤ 1.0 invariant (always active, always rejects).
  - Per-position weight cap (optional, configurable).
  - Sector concentration cap (optional, configurable).
  - Turnover limit (optional, configurable).
  - Max new positions constraint (optional, configurable).

All configurable checks are disabled by default (sentinel values at their
maximal bounds).  The operator opts in via ``config.yaml → risk.portfolio``.

Three violation policies govern the configurable checks:
  - ``"reject"``: short-circuit on first violation, reject the portfolio.
  - ``"truncate"``: apply corrective scaling, return a modified portfolio.
  - ``"warn"``: log warnings, pass the original portfolio through.

The weight sum check is policy-independent — it always rejects.

Requirements traced: US-07, RM-04 (portfolio concentration), Req 1-13.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.errors import PrecisionError
from src.core.precision import to_execution_decimal
from src.strategy.models import PortfolioTarget


if TYPE_CHECKING:
    from src.core.config import SystemConfig
    from src.execution.orders.execution import VirtualLedger, VirtualPosition


__all__: list[str] = [
    "PortfolioRiskPolicy",
    "PortfolioValidationResult",
    "PortfolioViolation",
]

logger = logging.getLogger(__name__)

_ORDER_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

# ── Decimal sentinels ────────────────────────────────────────────────────────

_ZERO = Decimal("0")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")
_EPSILON = Decimal("1e-9")


# ── Frozen dataclasses ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class PortfolioViolation:
    """A single portfolio-level risk constraint violation.

    Attributes
    ----------
    check_name:
        Which constraint was violated.  One of ``"weight_sum"``,
        ``"position_weight_cap"``, ``"sector_cap"``, ``"turnover"``,
        ``"max_new_positions"``.
    detail:
        Human-readable description of the violation.
    actual_value:
        The numeric value that triggered the violation.
    limit_value:
        The configured threshold that was breached.
    symbols:
        Symbols involved in the violation.
    """

    check_name: str
    detail: str
    actual_value: float
    limit_value: float
    symbols: list[str]


@dataclass(frozen=True)
class PortfolioValidationResult:
    """Outcome of portfolio-level risk validation.

    Attributes
    ----------
    outcome:
        One of ``"accepted"`` (no violations), ``"rejected"``
        (policy=reject and a check failed), or ``"truncated"``
        (policy=truncate and weights were modified).
    portfolio_target:
        The original ``PortfolioTarget`` when accepted/rejected,
        or a modified copy when truncated.
    violations:
        All violations detected during validation.  Empty when accepted.
    """

    outcome: str
    portfolio_target: PortfolioTarget
    violations: list[PortfolioViolation]


@dataclass(frozen=True)
class _ResolvedPortfolioConfig:
    """Merged per-strategy + global portfolio risk thresholds.

    Private internal dataclass — not included in ``__all__``.
    Pre-computes Decimal ratio values and enabled/disabled flags
    so that individual checks can be fast path-skipped.
    """

    violation_policy: str
    max_position_weight: Decimal
    max_sector_weight: Decimal
    max_turnover: Decimal
    max_new_positions: int
    position_cap_enabled: bool
    sector_cap_enabled: bool
    turnover_enabled: bool
    new_positions_enabled: bool


# ── PortfolioRiskPolicy ─────────────────────────────────────────────────────


class PortfolioRiskPolicy:
    """Portfolio-level risk validation for universe strategies.

    Injected with ``SystemConfig`` and ``VirtualLedger`` at construction.
    Stateless per invocation — all mutable state lives in the caller
    (``UniverseRebalanceScheduler``).

    Parameters
    ----------
    config:
        System configuration.  The ``risk.portfolio`` section provides
        global thresholds and per-strategy overrides.
    virtual_ledger:
        In-memory position tracker used to compute current weights
        and identify new vs. existing positions.
    """

    def __init__(self, config: SystemConfig, virtual_ledger: VirtualLedger) -> None:
        self._config = config
        self._virtual_ledger = virtual_ledger

        pc = config.risk.portfolio

        # Pre-convert global thresholds to Decimal at construction time.
        self._global_max_position_weight: Decimal = to_execution_decimal(pc.max_position_weight_pct) / _HUNDRED
        self._global_max_sector_weight: Decimal = to_execution_decimal(pc.max_sector_weight_pct) / _HUNDRED
        self._global_max_turnover: Decimal = to_execution_decimal(pc.max_turnover_pct) / _HUNDRED
        self._global_violation_policy: str = pc.violation_policy
        self._global_max_new_positions: int = pc.max_new_positions

        # Pre-compute enabled flags.  A check is enabled when its pct is
        # strictly below the "disable" sentinel:
        #   position/sector cap: enabled when < 100.0
        #   turnover: enabled when < 200.0
        #   new_positions: enabled when < 500
        self._global_position_cap_enabled: bool = pc.max_position_weight_pct < 100.0  # noqa: PLR2004
        self._global_sector_cap_enabled: bool = pc.max_sector_weight_pct < 100.0  # noqa: PLR2004
        self._global_turnover_enabled: bool = pc.max_turnover_pct < 200.0  # noqa: PLR2004
        self._global_new_positions_enabled: bool = pc.max_new_positions < 500  # noqa: PLR2004

    # ── Private helpers ──────────────────────────────────────────────────

    def _resolve_config(self, strategy_name: str) -> _ResolvedPortfolioConfig:
        """Merge per-strategy overrides with global defaults.

        For each override field that is not ``None``, use the override
        value.  For each ``None`` field, fall back to the pre-computed
        global default.

        Returns a ``_ResolvedPortfolioConfig`` with all thresholds as
        Decimal and all enabled flags computed.
        """
        overrides = self._config.risk.portfolio.strategy_overrides.get(strategy_name)

        if overrides is None:
            # No override — return global defaults directly.
            return _ResolvedPortfolioConfig(
                violation_policy=self._global_violation_policy,
                max_position_weight=self._global_max_position_weight,
                max_sector_weight=self._global_max_sector_weight,
                max_turnover=self._global_max_turnover,
                max_new_positions=self._global_max_new_positions,
                position_cap_enabled=self._global_position_cap_enabled,
                sector_cap_enabled=self._global_sector_cap_enabled,
                turnover_enabled=self._global_turnover_enabled,
                new_positions_enabled=self._global_new_positions_enabled,
            )

        # Resolve each field: override (if not None) or global default.
        policy = overrides.violation_policy if overrides.violation_policy is not None else self._global_violation_policy

        if overrides.max_position_weight_pct is not None:
            max_pos_w = to_execution_decimal(overrides.max_position_weight_pct) / _HUNDRED
            pos_cap_enabled = overrides.max_position_weight_pct < 100.0  # noqa: PLR2004
        else:
            max_pos_w = self._global_max_position_weight
            pos_cap_enabled = self._global_position_cap_enabled

        if overrides.max_sector_weight_pct is not None:
            max_sec_w = to_execution_decimal(overrides.max_sector_weight_pct) / _HUNDRED
            sec_cap_enabled = overrides.max_sector_weight_pct < 100.0  # noqa: PLR2004
        else:
            max_sec_w = self._global_max_sector_weight
            sec_cap_enabled = self._global_sector_cap_enabled

        if overrides.max_turnover_pct is not None:
            max_turn = to_execution_decimal(overrides.max_turnover_pct) / _HUNDRED
            turn_enabled = overrides.max_turnover_pct < 200.0  # noqa: PLR2004
        else:
            max_turn = self._global_max_turnover
            turn_enabled = self._global_turnover_enabled

        if overrides.max_new_positions is not None:
            max_new = overrides.max_new_positions
            new_pos_enabled = overrides.max_new_positions < 500  # noqa: PLR2004
        else:
            max_new = self._global_max_new_positions
            new_pos_enabled = self._global_new_positions_enabled

        return _ResolvedPortfolioConfig(
            violation_policy=policy,
            max_position_weight=max_pos_w,
            max_sector_weight=max_sec_w,
            max_turnover=max_turn,
            max_new_positions=max_new,
            position_cap_enabled=pos_cap_enabled,
            sector_cap_enabled=sec_cap_enabled,
            turnover_enabled=turn_enabled,
            new_positions_enabled=new_pos_enabled,
        )

    def _validate_snapshot_prices(self, snapshot_prices: dict[str, float]) -> dict[str, Decimal]:
        """Filter and convert snapshot prices to Decimal.

        Excludes NaN, Inf, zero, and negative prices.  Each exclusion
        is logged at WARNING with the ``[ORDER.MGMT]`` domain tag.

        Returns a dict of only valid ``{symbol: Decimal(price)}`` entries.
        """
        validated: dict[str, Decimal] = {}
        for symbol, price in snapshot_prices.items():
            try:
                dec_price = to_execution_decimal(price)
            except PrecisionError:
                logger.warning(
                    "Snapshot price for '%s' is not convertible (raw=%r) — skipping",
                    symbol,
                    price,
                    extra=_ORDER_DOMAIN,
                )
                continue

            if dec_price <= _ZERO:
                logger.warning(
                    "Snapshot price for '%s' is non-positive (%s) — skipping",
                    symbol,
                    dec_price,
                    extra=_ORDER_DOMAIN,
                )
                continue

            validated[symbol] = dec_price
        return validated

    def _build_sector_map(
        self,
        metadata: dict[str, object],
        position_symbols: set[str],
        strategy_name: str,
    ) -> dict[str, str] | None:
        """Extract and validate a sector classification map from metadata.

        Parameters
        ----------
        metadata:
            The ``PortfolioTarget.metadata`` dict.  Expected to contain
            a ``"sector_map"`` key mapping symbols to sector labels.
        position_symbols:
            Symbols with weight > 0.0 that need sector classification.
        strategy_name:
            For logging context.

        Returns
        -------
        dict[str, str] | None
            Validated ``{symbol: sector_label}`` dict, or ``None`` if
            no usable sector map was found (sector cap check skipped).
        """
        raw = metadata.get("sector_map")

        if raw is None or not isinstance(raw, dict) or not raw:
            logger.warning(
                "Strategy '%s': no sector_map in metadata — sector cap check skipped",
                strategy_name,
                extra=_ORDER_DOMAIN,
            )
            return None

        result: dict[str, str] = {}
        for sym in position_symbols:
            sector = raw.get(sym)
            if sector is None:
                result[sym] = "_unclassified"
            elif not isinstance(sector, str) or not sector:
                logger.warning(
                    "Strategy '%s': invalid sector value for '%s' (%r) — classifying as '_unclassified'",
                    strategy_name,
                    sym,
                    sector,
                    extra=_ORDER_DOMAIN,
                )
                result[sym] = "_unclassified"
            else:
                result[sym] = sector
        return result

    def _compute_current_weights(
        self,
        strategy_name: str,
        validated_prices: dict[str, Decimal],
        portfolio_equity: Decimal,
    ) -> dict[str, Decimal]:
        """Compute weight of each current position relative to portfolio equity.

        Parameters
        ----------
        strategy_name:
            The strategy whose virtual ledger positions to read.
        validated_prices:
            Pre-validated ``{symbol: Decimal(price)}`` from
            ``_validate_snapshot_prices()``.
        portfolio_equity:
            Allocated equity for this strategy.  If zero or negative,
            returns an empty dict (no meaningful weights).

        Returns
        -------
        dict[str, Decimal]
            ``{symbol: weight}`` for positions with non-zero quantity
            and a valid price.
        """
        if portfolio_equity <= _ZERO:
            return {}

        positions: dict[str, VirtualPosition] = self._virtual_ledger.get_positions_for_strategy(strategy_name)
        weights: dict[str, Decimal] = {}

        for symbol, pos in positions.items():
            if pos.quantity == _ZERO:
                continue

            price = validated_prices.get(symbol)
            if price is None:
                logger.warning(
                    "Strategy '%s': no validated price for current position '%s' — skipping weight computation",
                    strategy_name,
                    symbol,
                    extra=_ORDER_DOMAIN,
                )
                continue

            weight = (abs(pos.quantity) * price) / portfolio_equity
            weights[symbol] = weight

        return weights

    # ── Layer 4: Individual constraint checks ────────────────────────────

    def _check_weight_sum(
        self,
        positions: dict[str, float],
        strategy_name: str,
    ) -> PortfolioViolation | None:
        """Validate that the sum of position weights does not exceed 1.0.

        This check is ALWAYS active and ALWAYS rejects — it is not
        governed by the violation policy.

        Converts each non-zero weight to Decimal via
        ``to_execution_decimal()``.  If any conversion raises
        ``PrecisionError`` (NaN, Inf), an immediate violation is
        returned naming the offending symbol.

        Returns ``None`` when the sum is within tolerance.
        """
        total = _ZERO
        non_zero_symbols: list[str] = []

        for sym, weight in positions.items():
            if weight == 0.0:
                continue
            try:
                dec_w = to_execution_decimal(weight)
            except PrecisionError:
                return PortfolioViolation(
                    check_name="weight_sum",
                    detail=f"weight_precision_error: symbol '{sym}' has unconvertible weight {weight!r}",
                    actual_value=0.0,
                    limit_value=1.0,
                    symbols=[sym],
                )
            total += dec_w
            non_zero_symbols.append(sym)

        if total > _ONE + _EPSILON:
            logger.warning(
                "Strategy '%s': weight sum %s exceeds 1.0 (epsilon=%s)",
                strategy_name,
                total,
                _EPSILON,
                extra=_ORDER_DOMAIN,
            )
            return PortfolioViolation(
                check_name="weight_sum",
                detail=f"weight_sum_exceeded: total {float(total):.6f} > 1.0",
                actual_value=float(total),
                limit_value=1.0,
                symbols=non_zero_symbols,
            )
        return None

    def _check_position_weight_cap(
        self,
        positions: dict[str, float],
        cap: Decimal,
        policy: str,
        strategy_name: str,
    ) -> tuple[dict[str, float] | None, PortfolioViolation | None]:
        """Check each position's weight against a per-position cap.

        Iterates positions in **alphabetical** order.  A position
        violates when its weight is **strictly greater** than ``cap``
        (equal is NOT a violation).

        Returns ``(modified_positions | None, violation | None)``.
        """
        violating_symbols: list[str] = []
        modified: dict[str, float] | None = None

        for sym in sorted(positions.keys()):
            weight = positions[sym]
            if weight <= 0.0:
                continue
            dec_w = to_execution_decimal(weight)
            if dec_w > cap:
                violating_symbols.append(sym)

                if policy == "reject":
                    violation = PortfolioViolation(
                        check_name="position_weight_cap",
                        detail=(f"position_weight_exceeded: '{sym}' weight {float(dec_w):.6f} > cap {float(cap):.6f}"),
                        actual_value=float(dec_w),
                        limit_value=float(cap),
                        symbols=[sym],
                    )
                    return (None, violation)

                if policy == "truncate":
                    if modified is None:
                        modified = dict(positions)
                    modified[sym] = float(cap)

                if policy == "warn":
                    logger.warning(
                        "Strategy '%s': position '%s' weight %.6f exceeds cap %.6f",
                        strategy_name,
                        sym,
                        float(dec_w),
                        float(cap),
                        extra=_ORDER_DOMAIN,
                    )

        if not violating_symbols:
            return (None, None)

        violation = PortfolioViolation(
            check_name="position_weight_cap",
            detail=(
                f"position_weight_exceeded: {len(violating_symbols)} position(s) "
                f"exceed cap {float(cap):.6f}: {violating_symbols}"
            ),
            actual_value=float(to_execution_decimal(max(positions[s] for s in violating_symbols))),
            limit_value=float(cap),
            symbols=violating_symbols,
        )
        return (modified, violation)

    def _check_sector_cap(
        self,
        positions: dict[str, float],
        cap: Decimal,
        metadata: dict[str, object],
        strategy_name: str,
        policy: str,
    ) -> tuple[dict[str, float] | None, PortfolioViolation | None]:
        """Check aggregate sector weights against a sector cap.

        Calls ``_build_sector_map()`` to classify positions.  If no
        sector map is available, the check is skipped (returns
        ``(None, None)``).

        Evaluates sectors in **alphabetical** order.
        """
        active_symbols = {s for s, w in positions.items() if w > 0.0}
        sector_map = self._build_sector_map(metadata, active_symbols, strategy_name)
        if sector_map is None:
            return (None, None)

        # Aggregate weights by sector.
        sector_weights: dict[str, Decimal] = {}
        sector_members: dict[str, list[str]] = {}
        for sym in active_symbols:
            sector = sector_map[sym]
            dec_w = to_execution_decimal(positions[sym])
            sector_weights[sector] = sector_weights.get(sector, _ZERO) + dec_w
            sector_members.setdefault(sector, []).append(sym)

        violating_sectors: list[str] = []
        modified: dict[str, float] | None = None

        for sector in sorted(sector_weights.keys()):
            actual = sector_weights[sector]
            if actual <= cap:
                continue
            violating_sectors.append(sector)

            if policy == "reject":
                violation = PortfolioViolation(
                    check_name="sector_cap",
                    detail=(
                        f"sector_weight_exceeded: sector '{sector}' "
                        f"aggregate {float(actual):.6f} > cap {float(cap):.6f}"
                    ),
                    actual_value=float(actual),
                    limit_value=float(cap),
                    symbols=sector_members[sector],
                )
                return (None, violation)

            if policy == "truncate":
                if modified is None:
                    modified = dict(positions)
                scale = cap / actual
                for sym in sector_members[sector]:
                    modified[sym] = float(to_execution_decimal(positions[sym]) * scale)
                logger.warning(
                    "Strategy '%s': sector '%s' truncated from %.6f to %.6f (%d positions, cap=%.6f)",
                    strategy_name,
                    sector,
                    float(actual),
                    float(cap),
                    len(sector_members[sector]),
                    float(cap),
                    extra=_ORDER_DOMAIN,
                )

            if policy == "warn":
                logger.warning(
                    "Strategy '%s': sector '%s' aggregate %.6f exceeds cap %.6f",
                    strategy_name,
                    sector,
                    float(actual),
                    float(cap),
                    extra=_ORDER_DOMAIN,
                )

        if not violating_sectors:
            return (None, None)

        all_symbols: list[str] = []
        for sector in violating_sectors:
            all_symbols.extend(sector_members[sector])
        violation = PortfolioViolation(
            check_name="sector_cap",
            detail=(
                f"sector_weight_exceeded: {len(violating_sectors)} sector(s) "
                f"exceed cap {float(cap):.6f}: {violating_sectors}"
            ),
            actual_value=float(max(sector_weights[s] for s in violating_sectors)),
            limit_value=float(cap),
            symbols=all_symbols,
        )
        return (modified, violation)

    def _check_turnover(
        self,
        positions: dict[str, float],
        current_weights: dict[str, Decimal],
        limit: Decimal,
        policy: str,
        strategy_name: str,
        portfolio_equity: Decimal,
    ) -> tuple[dict[str, float] | None, PortfolioViolation | None]:
        """Check whether one-way turnover exceeds the configured limit.

        One-way turnover = ``sum(|target_w - current_w|) / 2``.

        If ``portfolio_equity <= 0``, logs a WARNING and returns
        ``(None, None)`` — the turnover check is skipped.
        """
        if portfolio_equity <= _ZERO:
            logger.warning(
                "Strategy '%s': portfolio equity is zero or negative — turnover check skipped",
                strategy_name,
                extra=_ORDER_DOMAIN,
            )
            return (None, None)

        all_symbols = set(positions.keys()) | set(current_weights.keys())
        total_abs_delta = _ZERO

        target_map: dict[str, Decimal] = {}
        current_map: dict[str, Decimal] = {}

        for sym in all_symbols:
            target_w = to_execution_decimal(positions.get(sym, 0.0))
            current_w = current_weights.get(sym, _ZERO)
            target_map[sym] = target_w
            current_map[sym] = current_w
            total_abs_delta += abs(target_w - current_w)

        actual_turnover = total_abs_delta / Decimal("2")

        if actual_turnover <= limit:
            return (None, None)

        violation = PortfolioViolation(
            check_name="turnover",
            detail=(f"turnover_exceeded: one-way turnover {float(actual_turnover):.6f} > limit {float(limit):.6f}"),
            actual_value=float(actual_turnover),
            limit_value=float(limit),
            symbols=sorted(all_symbols),
        )

        if policy == "reject":
            return (None, violation)

        if policy == "truncate":
            alpha = limit / actual_turnover
            modified: dict[str, float] = {}
            for sym in all_symbols:
                adjusted = current_map[sym] + alpha * (target_map[sym] - current_map[sym])
                modified[sym] = float(adjusted)
            return (modified, violation)

        # policy == "warn"
        logger.warning(
            "Strategy '%s': turnover %.6f exceeds limit %.6f",
            strategy_name,
            float(actual_turnover),
            float(limit),
            extra=_ORDER_DOMAIN,
        )
        return (None, violation)

    def _check_max_new_positions(
        self,
        positions: dict[str, float],
        limit: int,
        strategy_name: str,
        policy: str,
    ) -> tuple[dict[str, float] | None, PortfolioViolation | None]:
        """Check whether the number of new positions exceeds the limit.

        A symbol is "new" if it has weight > 0.0 in the target and
        is NOT already held with non-zero quantity in the virtual
        ledger.
        """
        current_positions = self._virtual_ledger.get_positions_for_strategy(strategy_name)

        new_symbols: list[str] = []
        for sym, weight in positions.items():
            if weight <= 0.0:
                continue
            existing = current_positions.get(sym)
            if existing is None or existing.quantity == _ZERO:
                new_symbols.append(sym)

        if len(new_symbols) <= limit:
            return (None, None)

        violation = PortfolioViolation(
            check_name="max_new_positions",
            detail=(f"too_many_new_positions: {len(new_symbols)} new positions exceed limit {limit}"),
            actual_value=float(len(new_symbols)),
            limit_value=float(limit),
            symbols=sorted(new_symbols),
        )

        if policy == "reject":
            return (None, violation)

        if policy == "truncate":
            # Sort new positions: ascending weight, ties alphabetical.
            sorted_new = sorted(new_symbols, key=lambda s: (positions[s], s))
            excess = len(new_symbols) - limit
            dropped = sorted_new[:excess]

            modified = dict(positions)
            for sym in dropped:
                modified[sym] = 0.0

            drop_violation = PortfolioViolation(
                check_name="max_new_positions",
                detail=(f"too_many_new_positions: dropped {excess} smallest-weight new positions: {dropped}"),
                actual_value=float(len(new_symbols)),
                limit_value=float(limit),
                symbols=dropped,
            )
            return (modified, drop_violation)

        # policy == "warn"
        logger.warning(
            "Strategy '%s': %d new positions exceed limit %d: %s",
            strategy_name,
            len(new_symbols),
            limit,
            sorted(new_symbols),
            extra=_ORDER_DOMAIN,
        )
        return (None, violation)

    @staticmethod
    def _rebuild_portfolio_target(
        original: PortfolioTarget,
        new_positions: dict[str, float],
    ) -> PortfolioTarget:
        """Build a new ``PortfolioTarget`` preserving confidence and metadata.

        The original is never mutated (it is a frozen Pydantic model).
        The new ``PortfolioTarget`` undergoes Pydantic validation at
        construction, enforcing weight sum ≤ 1.0 + 1e-9.
        """
        return PortfolioTarget(
            positions=new_positions,
            confidence=original.confidence,
            metadata=original.metadata,
            limit_prices=original.limit_prices,
        )

    # ── Layer 5: Public validate() orchestrator ──────────────────────────

    def validate(
        self,
        strategy_name: str,
        portfolio_target: PortfolioTarget,
        snapshot_prices: dict[str, float],
        portfolio_equity: Decimal,
    ) -> PortfolioValidationResult:
        """Validate a ``PortfolioTarget`` against all configured risk constraints.

        Orchestrates the full validation pipeline:
        1. Resolve per-strategy config (overrides + global defaults).
        2. Always-active weight sum check (policy-independent).
        3. Validate snapshot prices.
        4. Compute current portfolio weights from the virtual ledger.
        5. Dispatch to the appropriate policy control flow.
        6. Log the outcome.

        Parameters
        ----------
        strategy_name:
            Strategy identifier for config lookup and logging.
        portfolio_target:
            The target portfolio to validate.  NEVER mutated.
        snapshot_prices:
            Current market prices ``{symbol: float}`` for weight
            computation and turnover calculation.
        portfolio_equity:
            Allocated equity for this strategy (Decimal).

        Returns
        -------
        PortfolioValidationResult
            Contains outcome (``"accepted"`` / ``"rejected"`` /
            ``"truncated"``), the (possibly modified) portfolio target,
            and all violations detected.
        """
        # Step 1: Resolve config.
        resolved = self._resolve_config(strategy_name)

        # Step 2: Always-active weight sum check.
        ws_violation = self._check_weight_sum(portfolio_target.positions, strategy_name)
        if ws_violation is not None:
            result = PortfolioValidationResult(
                outcome="rejected",
                portfolio_target=portfolio_target,
                violations=[ws_violation],
            )
            logger.info(
                "Strategy '%s': portfolio validation outcome=%s violations=%d",
                strategy_name,
                result.outcome,
                len(result.violations),
                extra=_ORDER_DOMAIN,
            )
            return result

        # Step 3: Validate snapshot prices.
        validated_prices = self._validate_snapshot_prices(snapshot_prices)

        # Step 4: Compute current weights.
        current_weights = self._compute_current_weights(
            strategy_name,
            validated_prices,
            portfolio_equity,
        )

        # Step 5: Policy dispatch.
        policy = resolved.violation_policy

        if policy == "reject":
            result = self._run_reject_mode(
                resolved,
                portfolio_target,
                current_weights,
                portfolio_equity,
                strategy_name,
            )
        elif policy == "truncate":
            result = self._run_truncate_mode(
                resolved,
                portfolio_target,
                current_weights,
                portfolio_equity,
                strategy_name,
            )
        else:
            # "warn" mode
            result = self._run_warn_mode(
                resolved,
                portfolio_target,
                current_weights,
                portfolio_equity,
                strategy_name,
            )

        # Step 6: Log outcome.
        logger.info(
            "Strategy '%s': portfolio validation outcome=%s violations=%d",
            strategy_name,
            result.outcome,
            len(result.violations),
            extra=_ORDER_DOMAIN,
        )
        return result

    def _run_reject_mode(
        self,
        resolved: _ResolvedPortfolioConfig,
        portfolio_target: PortfolioTarget,
        current_weights: dict[str, Decimal],
        portfolio_equity: Decimal,
        strategy_name: str,
    ) -> PortfolioValidationResult:
        """Reject mode: short-circuit on the first violation."""
        checks: list[tuple[bool, str]] = [
            (resolved.position_cap_enabled, "position_cap"),
            (resolved.sector_cap_enabled, "sector_cap"),
            (resolved.turnover_enabled, "turnover"),
            (resolved.new_positions_enabled, "new_positions"),
        ]

        for enabled, check_name in checks:
            if not enabled:
                continue
            violation = self._dispatch_single_check(
                check_name,
                "reject",
                resolved,
                portfolio_target.positions,
                current_weights,
                portfolio_equity,
                strategy_name,
                portfolio_target.metadata,
            )
            if violation is not None:
                return PortfolioValidationResult(
                    outcome="rejected",
                    portfolio_target=portfolio_target,
                    violations=[violation],
                )

        return PortfolioValidationResult(
            outcome="accepted",
            portfolio_target=portfolio_target,
            violations=[],
        )

    def _run_truncate_mode(
        self,
        resolved: _ResolvedPortfolioConfig,
        portfolio_target: PortfolioTarget,
        current_weights: dict[str, Decimal],
        portfolio_equity: Decimal,
        strategy_name: str,
    ) -> PortfolioValidationResult:
        """Truncate mode: apply all checks, then re-verify."""
        working = dict(portfolio_target.positions)
        all_violations: list[PortfolioViolation] = []

        checks: list[tuple[bool, str]] = [
            (resolved.position_cap_enabled, "position_cap"),
            (resolved.sector_cap_enabled, "sector_cap"),
            (resolved.turnover_enabled, "turnover"),
            (resolved.new_positions_enabled, "new_positions"),
        ]

        for enabled, check_name in checks:
            if not enabled:
                continue
            modified, violation = self._dispatch_check_with_modify(
                check_name,
                "truncate",
                resolved,
                working,
                current_weights,
                portfolio_equity,
                strategy_name,
                portfolio_target.metadata,
            )
            if violation is not None:
                all_violations.append(violation)
            if modified is not None:
                working = modified

        # Post-truncation re-verification.
        for enabled, check_name in checks:
            if not enabled:
                continue
            violation = self._dispatch_single_check(
                check_name,
                "reject",
                resolved,
                working,
                current_weights,
                portfolio_equity,
                strategy_name,
                portfolio_target.metadata,
            )
            if violation is not None:
                return PortfolioValidationResult(
                    outcome="rejected",
                    portfolio_target=portfolio_target,
                    violations=[*all_violations, violation],
                )

        if all_violations:
            new_target = self._rebuild_portfolio_target(portfolio_target, working)
            return PortfolioValidationResult(
                outcome="truncated",
                portfolio_target=new_target,
                violations=all_violations,
            )

        return PortfolioValidationResult(
            outcome="accepted",
            portfolio_target=portfolio_target,
            violations=[],
        )

    def _run_warn_mode(
        self,
        resolved: _ResolvedPortfolioConfig,
        portfolio_target: PortfolioTarget,
        current_weights: dict[str, Decimal],
        portfolio_equity: Decimal,
        strategy_name: str,
    ) -> PortfolioValidationResult:
        """Warn mode: evaluate all checks, collect all violations."""
        all_violations: list[PortfolioViolation] = []

        checks: list[tuple[bool, str]] = [
            (resolved.position_cap_enabled, "position_cap"),
            (resolved.sector_cap_enabled, "sector_cap"),
            (resolved.turnover_enabled, "turnover"),
            (resolved.new_positions_enabled, "new_positions"),
        ]

        for enabled, check_name in checks:
            if not enabled:
                continue
            _, violation = self._dispatch_check_with_modify(
                check_name,
                "warn",
                resolved,
                portfolio_target.positions,
                current_weights,
                portfolio_equity,
                strategy_name,
                portfolio_target.metadata,
            )
            if violation is not None:
                all_violations.append(violation)

        return PortfolioValidationResult(
            outcome="accepted",
            portfolio_target=portfolio_target,
            violations=all_violations,
        )

    # ── Internal dispatch helpers ────────────────────────────────────────

    def _dispatch_single_check(
        self,
        check_name: str,
        policy: str,
        resolved: _ResolvedPortfolioConfig,
        positions: dict[str, float],
        current_weights: dict[str, Decimal],
        portfolio_equity: Decimal,
        strategy_name: str,
        metadata: dict[str, object],
    ) -> PortfolioViolation | None:
        """Dispatch a single check and return only the violation (or None)."""
        _, violation = self._dispatch_check_with_modify(
            check_name,
            policy,
            resolved,
            positions,
            current_weights,
            portfolio_equity,
            strategy_name,
            metadata,
        )
        return violation

    def _dispatch_check_with_modify(
        self,
        check_name: str,
        policy: str,
        resolved: _ResolvedPortfolioConfig,
        positions: dict[str, float],
        current_weights: dict[str, Decimal],
        portfolio_equity: Decimal,
        strategy_name: str,
        metadata: dict[str, object],
    ) -> tuple[dict[str, float] | None, PortfolioViolation | None]:
        """Dispatch to the appropriate check method by name."""
        if check_name == "position_cap":
            return self._check_position_weight_cap(
                positions,
                resolved.max_position_weight,
                policy,
                strategy_name,
            )
        if check_name == "sector_cap":
            return self._check_sector_cap(
                positions,
                resolved.max_sector_weight,
                metadata,
                strategy_name,
                policy,
            )
        if check_name == "turnover":
            return self._check_turnover(
                positions,
                current_weights,
                resolved.max_turnover,
                policy,
                strategy_name,
                portfolio_equity,
            )
        if check_name == "new_positions":
            return self._check_max_new_positions(
                positions,
                resolved.max_new_positions,
                strategy_name,
                policy,
            )
        return (None, None)
