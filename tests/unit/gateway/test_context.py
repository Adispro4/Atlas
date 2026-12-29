"""Unit tests for src/core/context.py — LiveContext frozen dataclass.

Validates: Requirements 2.1, 2.3, 2.4, 2.5 from the Feature 4.1 spec.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser


# ── Construction Tests ────────────────────────────────────────────────────────


class TestLiveContextConstruction:
    """Tests for LiveContext construction with real and mock dependencies."""

    def test_construction_with_real_config_mock_queue_mock_dispenser(self) -> None:
        """Req 2.1: LiveContext constructs with real SystemConfig, mock janus.Queue, mock dispenser."""
        config = SystemConfig()
        mock_queue = MagicMock()
        mock_dispenser = MagicMock(spec=RequestIdDispenser)

        ctx = LiveContext(
            config=config,
            janus_queue=mock_queue,
            request_id_dispenser=mock_dispenser,
        )

        assert ctx.config is config
        assert ctx.janus_queue is mock_queue
        assert ctx.request_id_dispenser is mock_dispenser
        assert ctx.audit_db_path is None
        assert ctx.state_db_path is None
        assert ctx.notifier is None

    def test_construction_with_all_placeholder_fields_none(self) -> None:
        """Req 2.3: All placeholder fields default to None."""
        ctx = LiveContext(
            config=SystemConfig(),
            janus_queue=MagicMock(),
            request_id_dispenser=MagicMock(),
        )

        assert ctx.audit_db_path is None
        assert ctx.state_db_path is None
        assert ctx.notifier is None

    def test_construction_with_all_fields_populated(self) -> None:
        """Req 2.4: LiveContext accepts all fields including optional ones."""
        config = SystemConfig()
        mock_queue = MagicMock()
        dispenser = RequestIdDispenser(start_id=9000)
        audit_path = Path("data/audit.sqlite")
        state_path = Path("data/state.sqlite")
        notifier = MagicMock()

        ctx = LiveContext(
            config=config,
            janus_queue=mock_queue,
            request_id_dispenser=dispenser,
            audit_db_path=audit_path,
            state_db_path=state_path,
            notifier=notifier,
        )

        assert ctx.config is config
        assert ctx.janus_queue is mock_queue
        assert ctx.request_id_dispenser is dispenser
        assert ctx.audit_db_path == audit_path
        assert ctx.state_db_path == state_path
        assert ctx.notifier is notifier

    def test_construction_with_all_mock_dependencies(self) -> None:
        """Req 2.5: Every field injectable with MagicMock for test isolation."""
        mock_config = MagicMock(spec=SystemConfig)
        mock_queue = MagicMock()
        mock_dispenser = MagicMock(spec=RequestIdDispenser)
        mock_notifier = MagicMock()

        ctx = LiveContext(
            config=mock_config,
            janus_queue=mock_queue,
            request_id_dispenser=mock_dispenser,
            audit_db_path=Path("/mock/audit.db"),
            state_db_path=Path("/mock/state.db"),
            notifier=mock_notifier,
        )

        assert ctx.config is mock_config
        assert ctx.janus_queue is mock_queue
        assert ctx.request_id_dispenser is mock_dispenser
        assert ctx.notifier is mock_notifier


# ── Immutability Tests ────────────────────────────────────────────────────────


class TestLiveContextImmutability:
    """Tests that LiveContext is truly frozen (no attribute mutation)."""

    def _make_context(self) -> LiveContext:
        return LiveContext(
            config=SystemConfig(),
            janus_queue=MagicMock(),
            request_id_dispenser=MagicMock(),
        )

    def test_frozen_config_raises(self) -> None:
        """Cannot reassign config after construction."""
        ctx = self._make_context()
        with pytest.raises(FrozenInstanceError):
            ctx.config = SystemConfig()  # type: ignore[misc]

    def test_frozen_janus_queue_raises(self) -> None:
        """Cannot reassign janus_queue after construction."""
        ctx = self._make_context()
        with pytest.raises(FrozenInstanceError):
            ctx.janus_queue = MagicMock()  # type: ignore[misc]

    def test_frozen_request_id_dispenser_raises(self) -> None:
        """Cannot reassign request_id_dispenser after construction."""
        ctx = self._make_context()
        with pytest.raises(FrozenInstanceError):
            ctx.request_id_dispenser = MagicMock()  # type: ignore[misc]

    def test_frozen_audit_db_path_raises(self) -> None:
        """Cannot reassign audit_db_path after construction."""
        ctx = self._make_context()
        with pytest.raises(FrozenInstanceError):
            ctx.audit_db_path = Path("/new")  # type: ignore[misc]

    def test_frozen_notifier_raises(self) -> None:
        """Cannot reassign notifier after construction."""
        ctx = self._make_context()
        with pytest.raises(FrozenInstanceError):
            ctx.notifier = MagicMock()  # type: ignore[misc]


# ── No Side-Effects Test ──────────────────────────────────────────────────────


class TestLiveContextNoSideEffects:
    """Tests that construction performs no I/O or side effects."""

    def test_no_calls_on_mock_dependencies(self) -> None:
        """Req 2.5: Constructor must not invoke any method on injected deps."""
        mock_config = MagicMock(spec=SystemConfig)
        mock_queue = MagicMock()
        mock_dispenser = MagicMock(spec=RequestIdDispenser)
        mock_notifier = MagicMock()

        LiveContext(
            config=mock_config,
            janus_queue=mock_queue,
            request_id_dispenser=mock_dispenser,
            notifier=mock_notifier,
        )

        # No method or property was accessed on any dependency during construction.
        mock_config.assert_not_called()
        mock_queue.assert_not_called()
        mock_dispenser.assert_not_called()
        mock_notifier.assert_not_called()


# ── Feature 4.2: New Fields (order_id_dispenser, rate_limiter) ────────────────


class TestLiveContextFeature42Fields:
    """Tests for order_id_dispenser and rate_limiter fields added in Feature 4.2.

    Validates: Requirements 9.1, 9.2, 9.3, 9.4 from the Feature 4.2 spec.
    """

    def test_new_fields_default_to_none(self) -> None:
        """Req 9.3: new fields default to None — existing call sites unchanged."""
        ctx = LiveContext(
            config=SystemConfig(),
            janus_queue=MagicMock(),
            request_id_dispenser=MagicMock(),
        )
        assert ctx.order_id_dispenser is None
        assert ctx.rate_limiter is None

    def test_construction_with_both_fields_populated(self, tmp_path: Path) -> None:
        """Req 9.1: LiveContext accepts both new fields."""
        from src.gateway.order_ids import OrderIdDispenser
        from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter

        db_path = tmp_path / "test_state.sqlite"
        dispenser = OrderIdDispenser(db_path=db_path, start_id=1)
        limiter = AsyncTokenBucketRateLimiter(capacity=10, refill_rate=10.0)

        ctx = LiveContext(
            config=SystemConfig(),
            janus_queue=MagicMock(),
            request_id_dispenser=MagicMock(),
            order_id_dispenser=dispenser,
            rate_limiter=limiter,
        )

        assert ctx.order_id_dispenser is dispenser
        assert ctx.rate_limiter is limiter

    def test_construction_with_mock_new_fields(self) -> None:
        """Req 9.1: new fields accept MagicMock for test isolation."""
        mock_dispenser = MagicMock()
        mock_limiter = MagicMock()

        ctx = LiveContext(
            config=SystemConfig(),
            janus_queue=MagicMock(),
            request_id_dispenser=MagicMock(),
            order_id_dispenser=mock_dispenser,
            rate_limiter=mock_limiter,
        )

        assert ctx.order_id_dispenser is mock_dispenser
        assert ctx.rate_limiter is mock_limiter

    def test_frozen_order_id_dispenser_raises(self) -> None:
        """Req 9.4: cannot reassign order_id_dispenser after construction."""
        ctx = LiveContext(
            config=SystemConfig(),
            janus_queue=MagicMock(),
            request_id_dispenser=MagicMock(),
        )
        with pytest.raises(FrozenInstanceError):
            ctx.order_id_dispenser = MagicMock()  # type: ignore[misc]

    def test_frozen_rate_limiter_raises(self) -> None:
        """Req 9.4: cannot reassign rate_limiter after construction."""
        ctx = LiveContext(
            config=SystemConfig(),
            janus_queue=MagicMock(),
            request_id_dispenser=MagicMock(),
        )
        with pytest.raises(FrozenInstanceError):
            ctx.rate_limiter = MagicMock()  # type: ignore[misc]

    def test_existing_call_site_pattern_still_works(self) -> None:
        """Req 9.3: callers using only config/janus_queue/request_id_dispenser still work."""
        ctx = LiveContext(
            config=SystemConfig(),
            janus_queue=MagicMock(),
            request_id_dispenser=MagicMock(spec=RequestIdDispenser),
        )
        # All original fields accessible
        assert ctx.config is not None
        assert ctx.janus_queue is not None
        assert ctx.request_id_dispenser is not None
        # All optional fields default to None
        assert ctx.audit_db_path is None
        assert ctx.state_db_path is None
        assert ctx.notifier is None
        assert ctx.order_id_dispenser is None
        assert ctx.rate_limiter is None

    def test_no_side_effects_from_new_fields(self) -> None:
        """Req 9.1: constructor performs no I/O for new fields."""
        mock_dispenser = MagicMock()
        mock_limiter = MagicMock()

        LiveContext(
            config=MagicMock(spec=SystemConfig),
            janus_queue=MagicMock(),
            request_id_dispenser=MagicMock(),
            order_id_dispenser=mock_dispenser,
            rate_limiter=mock_limiter,
        )

        # No methods called on injected mocks during construction
        mock_dispenser.assert_not_called()
        mock_limiter.assert_not_called()
