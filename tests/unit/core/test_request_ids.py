"""Unit and property-based tests for src/core/request_ids.py."""

import threading

from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.request_ids import RequestIdDispenser, __all__


# ---------------------------------------------------------------------------
# Property-based test
# ---------------------------------------------------------------------------

# Feature: research-connection-client, Property 3: Request ID allocation monotonicity and uniqueness


@given(
    start_id=st.integers(min_value=1, max_value=100_000),
    n_allocations=st.integers(min_value=1, max_value=1_000),
    n_threads=st.integers(min_value=1, max_value=10),
)
@settings(max_examples=100)
def test_property_3_monotonicity_and_uniqueness(
    start_id: int,
    n_allocations: int,
    n_threads: int,
) -> None:
    """**Validates: Requirements 5.2, 5.3, 5.7**

    For any RequestIdDispenser with configurable start_id, and for any
    sequence of N concurrent allocations across M threads, all returned IDs
    SHALL be unique, strictly monotonically increasing, and every value >= start_id.
    """
    dispenser = RequestIdDispenser(start_id=start_id)
    results: list[int] = []
    lock = threading.Lock()

    def allocate_ids() -> None:
        local: list[int] = [dispenser.next() for _ in range(n_allocations)]
        with lock:
            results.extend(local)

    threads = [threading.Thread(target=allocate_ids) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    total = n_threads * n_allocations

    # All IDs were collected
    assert len(results) == total

    # All IDs are >= start_id
    assert all(rid >= start_id for rid in results), f"Some IDs are below start_id={start_id}"

    # All IDs are unique (no collisions across threads)
    assert len(set(results)) == total, "Duplicate request IDs detected"

    # When sorted, IDs form a strictly monotonically increasing sequence
    # covering exactly [start_id, start_id + total - 1]
    sorted_ids = sorted(results)
    expected = list(range(start_id, start_id + total))
    assert sorted_ids == expected, f"IDs are not a contiguous monotonic sequence starting at {start_id}"


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------


class TestRequestIdDispenserBasicAllocation:
    """Tests for basic sequential allocation behaviour."""

    def test_first_call_returns_default_start_id(self) -> None:
        d = RequestIdDispenser()
        assert d.next() == 1000

    def test_second_call_returns_start_id_plus_one(self) -> None:
        d = RequestIdDispenser()
        d.next()
        assert d.next() == 1001

    def test_sequential_calls_are_strictly_increasing(self) -> None:
        d = RequestIdDispenser()
        ids = [d.next() for _ in range(10)]
        assert ids == list(range(1000, 1010))

    def test_never_returns_below_start_id(self) -> None:
        start = 5000
        d = RequestIdDispenser(start_id=start)
        for _ in range(50):
            assert d.next() >= start


class TestRequestIdDispenserCurrentProperty:
    """Tests for the current property."""

    def test_current_returns_last_allocated_id(self) -> None:
        d = RequestIdDispenser()
        first = d.next()
        assert d.current == first

    def test_current_tracks_latest_allocation(self) -> None:
        d = RequestIdDispenser()
        for _ in range(5):
            allocated = d.next()
            assert d.current == allocated

    def test_current_is_start_id_minus_one_before_any_allocation(self) -> None:
        """current returns start_id - 1 before any call to next()."""
        d = RequestIdDispenser(start_id=2000)
        assert d.current == 1999


class TestRequestIdDispenserConfigurableStartId:
    """Tests for configurable start_id parameter."""

    def test_custom_start_id_is_honoured(self) -> None:
        d = RequestIdDispenser(start_id=42)
        assert d.next() == 42

    def test_custom_start_id_large_value(self) -> None:
        d = RequestIdDispenser(start_id=100_000)
        assert d.next() == 100_000
        assert d.next() == 100_001

    def test_default_start_id_is_1000(self) -> None:
        d = RequestIdDispenser()
        assert d.next() == 1000

    def test_start_id_of_one(self) -> None:
        d = RequestIdDispenser(start_id=1)
        assert d.next() == 1
        assert d.next() == 2


class TestRequestIdDispenserThreadSafety:
    """Tests for thread-safety guarantees."""

    def test_concurrent_allocations_are_unique(self) -> None:
        """10 threads x 100 allocations = 1000 unique IDs, no duplicates."""
        n_threads = 10
        n_per_thread = 100
        d = RequestIdDispenser(start_id=1)
        collected: list[int] = []
        lock = threading.Lock()

        def worker() -> None:
            local = [d.next() for _ in range(n_per_thread)]
            with lock:
                collected.extend(local)

        threads = [threading.Thread(target=worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(collected) == n_threads * n_per_thread
        assert len(set(collected)) == n_threads * n_per_thread

    def test_concurrent_allocations_cover_full_range(self) -> None:
        """All IDs in [1, 1000] are allocated exactly once."""
        n_threads = 10
        n_per_thread = 100
        d = RequestIdDispenser(start_id=1)
        collected: list[int] = []
        lock = threading.Lock()

        def worker() -> None:
            local = [d.next() for _ in range(n_per_thread)]
            with lock:
                collected.extend(local)

        threads = [threading.Thread(target=worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert sorted(collected) == list(range(1, n_threads * n_per_thread + 1))

    def test_current_property_is_consistent_after_concurrent_use(self) -> None:
        """After concurrent allocation, current equals the highest allocated ID."""
        n_threads = 5
        n_per_thread = 20
        total = n_threads * n_per_thread
        d = RequestIdDispenser(start_id=1)

        threads = [threading.Thread(target=lambda: [d.next() for _ in range(n_per_thread)]) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert d.current == total


class TestRequestIdDispenserModuleAll:
    """Tests for __all__ export declaration."""

    def test_all_contains_exactly_one_name(self) -> None:
        assert len(__all__) == 1

    def test_all_contains_request_id_dispenser(self) -> None:
        assert "RequestIdDispenser" in __all__
