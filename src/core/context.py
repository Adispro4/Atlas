"""LiveContext — shared Phase 4 infrastructure dependency container.

A frozen dataclass bundling the infrastructure dependencies that all
live-path classes need. Constructor-injected (not a singleton) and
fully mockable for tests.

Introduced in Feature 4.1 per spec_phase_issues #15 (resolved Track C).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from pathlib import Path

    import janus

    from src.core.config import SystemConfig
    from src.core.request_ids import RequestIdDispenser
    from src.core.types import NotifierProtocol, OrderIdDispenserProtocol, RateLimiterProtocol


__all__: list[str] = ["LiveContext"]


@dataclass(frozen=True)
class LiveContext:
    """Shared Phase 4 infrastructure dependencies.

    Constructed once in ``live.py``, passed to ``IBKRGateway`` and all
    Phase 4+ classes via constructor injection.  Not a singleton —
    tests create their own instances with mock fields.

    Every placeholder field defaults to ``None`` so callers are not
    forced to supply dependencies that do not yet exist (e.g.
    ``notifier`` is introduced in Feature 6.1).

    The constructor performs no I/O, no network calls, and no
    validation beyond standard dataclass field assignment.
    """

    config: SystemConfig
    """Validated system configuration (frozen Pydantic model)."""

    janus_queue: janus.Queue[dict[str, object]]
    """Dual sync/async queue bridging the ibapi callback thread to asyncio."""

    request_id_dispenser: RequestIdDispenser
    """Thread-safe monotonically increasing request ID allocator."""

    audit_db_path: Path | None = None
    """Path to audit.sqlite. None until Feature 4.5 wires persistence."""

    state_db_path: Path | None = None
    """Path to live_state.sqlite. None until Feature 4.5 wires persistence."""

    notifier: NotifierProtocol | None = None
    """Future: TelegramNotifier (Feature 6.1). None until then."""

    order_id_dispenser: OrderIdDispenserProtocol | None = None
    """Centralized order ID allocator. None until Feature 4.2 wires it."""

    rate_limiter: RateLimiterProtocol | None = None
    """Outbound message rate limiter. None until Feature 4.2 wires it."""
