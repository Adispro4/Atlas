"""Thread-safe monotonically increasing request ID allocator.

Provides RequestIdDispenser for allocating unique request IDs across all
ibapi request types (historical data, market data, contract details, etc.).
"""

import threading


__all__: list[str] = ["RequestIdDispenser"]


class RequestIdDispenser:
    """Thread-safe monotonically increasing request ID allocator.

    A single instance MUST be shared across all modules that issue
    ibapi requests. IDs are never reused within a process lifetime.
    The starting offset is configurable to support ID range conventions
    (e.g., historical data at 1000, live market data at 100000).

    # threading.Lock acceptable here: protects atomic counter, not application state (see tech.md §2 exception)
    """

    def __init__(self, start_id: int = 1000) -> None:
        self._lock = threading.Lock()
        self._next_id: int = start_id

    def next(self) -> int:
        """Allocate and return the next unique request ID. Thread-safe."""
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
        return req_id

    @property
    def current(self) -> int:
        """Return the last allocated ID (for persistence on shutdown)."""
        with self._lock:
            return self._next_id - 1
