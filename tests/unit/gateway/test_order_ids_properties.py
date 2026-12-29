# Feature: order-id-dispenser-rate-limiter
# Property tests 1, 2, 3 (dispenser), 4, 5
"""Property-based tests for OrderIdDispenser correctness invariants.

Uses Hypothesis to validate universal properties P1-P5 from the
Feature 4.2 design document. All tests use real SQLite via tempfile.

Each Hypothesis example creates its own temporary directory via
tempfile.mkdtemp() to ensure complete isolation between examples
(pytest's tmp_path is function-scoped and shared across examples).
"""

from __future__ import annotations

import shutil
import tempfile
import threading
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.gateway.order_ids import OrderIdDispenser


# ══════════════════════════════════════════════════════════════════════════════
# Property 1: Monotonic Allocation Under Concurrency
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty1MonotonicAllocationUnderConcurrency:
    """# Feature: order-id-dispenser-rate-limiter, Property 1: Monotonic Allocation Under Concurrency

    For any sequence of allocate(count) calls from any number of concurrent
    threads, every returned ID SHALL be strictly greater than all previously
    returned IDs. No two calls shall ever return overlapping ID ranges, and
    no ID shall appear in more than one returned tuple, even across 10,000+
    concurrent allocations.

    Validates: Requirements 1.1, 1.6, 4.2, 11.1, 11.4
    """

    @settings(max_examples=100, deadline=None)
    @given(
        num_threads=st.integers(min_value=2, max_value=8),
        count_per_call=st.integers(min_value=1, max_value=10),
        calls_per_thread=st.integers(min_value=10, max_value=50),
    )
    def test_property_1_monotonic_concurrent(
        self,
        num_threads: int,
        count_per_call: int,
        calls_per_thread: int,
    ) -> None:
        tmp_dir = tempfile.mkdtemp()
        try:
            db_path = Path(tmp_dir) / "p1.sqlite"
            d = OrderIdDispenser(db_path=db_path, start_id=1)

            results: list[list[tuple[int, ...]]] = [[] for _ in range(num_threads)]
            barrier = threading.Barrier(num_threads)

            def worker(idx: int) -> None:
                barrier.wait()
                for _ in range(calls_per_thread):
                    ids = d.allocate(count=count_per_call)
                    results[idx].append(ids)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            # Flatten all IDs
            all_ids: list[int] = []
            for thread_tuples in results:
                for id_tuple in thread_tuples:
                    all_ids.extend(id_tuple)

            expected_total = num_threads * calls_per_thread * count_per_call

            # No duplicates
            assert len(set(all_ids)) == expected_total

            # Global contiguity: 1..N with no gaps
            sorted_ids = sorted(all_ids)
            assert sorted_ids == list(range(1, expected_total + 1))

            # Per-thread: each thread's sequence of tuples is strictly increasing
            for thread_tuples in results:
                prev_max = 0
                for id_tuple in thread_tuples:
                    assert id_tuple[0] > prev_max
                    prev_max = id_tuple[-1]
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════════════
# Property 2: Consecutive Block Integrity
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty2ConsecutiveBlockIntegrity:
    """# Feature: order-id-dispenser-rate-limiter, Property 2: Consecutive Block Integrity

    For any positive integer count, allocate(count) SHALL return a tuple
    of exactly count elements where each element equals first_id + i for
    i in [0, count). The tuple length always equals count, elements are
    strictly ascending and consecutive, and the internal counter advances
    by exactly count.

    Validates: Requirements 1.3, 4.1, 4.4, 4.5
    """

    @settings(max_examples=100, deadline=None)
    @given(
        counts=st.lists(st.integers(min_value=1, max_value=100), min_size=1, max_size=20),
    )
    def test_property_2_consecutive_blocks(self, counts: list[int]) -> None:
        tmp_dir = tempfile.mkdtemp()
        try:
            db_path = Path(tmp_dir) / "p2.sqlite"
            d = OrderIdDispenser(db_path=db_path, start_id=1)

            expected_next = 1
            for count in counts:
                before_next = d.next_id
                assert before_next == expected_next

                result = d.allocate(count=count)

                # Exact length
                assert len(result) == count

                # Consecutive ascending from the expected start
                assert result == tuple(range(expected_next, expected_next + count))

                # Each element equals first_id + i
                first_id = result[0]
                for i, val in enumerate(result):
                    assert val == first_id + i

                # Counter advanced by exactly count
                assert d.next_id == before_next + count

                expected_next += count
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════════════
# Property 3: Invalid Input Rejection (Dispenser)
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty3InvalidInputRejectionDispenser:
    """# Feature: order-id-dispenser-rate-limiter, Property 3: Invalid Input Rejection (Dispenser)

    For any value count < 1 passed to allocate(), a ValueError SHALL be
    raised without modifying the internal counter. For any value that is
    not a positive integer passed to seed(), a ValueError SHALL be raised
    without modifying the counter.

    Validates: Requirements 1.4, 2.5
    """

    @settings(max_examples=100, deadline=None)
    @given(bad_count=st.integers(max_value=0))
    def test_property_3_allocate_rejects_non_positive_count(self, bad_count: int) -> None:
        tmp_dir = tempfile.mkdtemp()
        try:
            db_path = Path(tmp_dir) / "p3.sqlite"
            d = OrderIdDispenser(db_path=db_path, start_id=1)
            before = d.next_id

            with pytest.raises(ValueError, match="count must be >= 1"):
                d.allocate(count=bad_count)

            assert d.next_id == before
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @settings(max_examples=100, deadline=None)
    @given(bad_seed=st.integers(max_value=0))
    def test_property_3_seed_rejects_non_positive_integer(self, bad_seed: int) -> None:
        tmp_dir = tempfile.mkdtemp()
        try:
            db_path = Path(tmp_dir) / "p3.sqlite"
            d = OrderIdDispenser(db_path=db_path, start_id=1)
            before = d.next_id

            with pytest.raises(ValueError, match="next_valid_id must be a positive integer"):
                d.seed(bad_seed)

            assert d.next_id == before
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @settings(max_examples=100, deadline=None)
    @given(bad_seed=st.floats(allow_nan=False, allow_infinity=False))
    def test_property_3_seed_rejects_float(self, bad_seed: float) -> None:
        tmp_dir = tempfile.mkdtemp()
        try:
            db_path = Path(tmp_dir) / "p3.sqlite"
            d = OrderIdDispenser(db_path=db_path, start_id=1)
            before = d.next_id

            with pytest.raises(ValueError, match="next_valid_id must be a positive integer"):
                d.seed(bad_seed)  # type: ignore[arg-type]

            assert d.next_id == before
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @settings(max_examples=100, deadline=None)
    @given(bad_seed=st.text(min_size=1, max_size=10))
    def test_property_3_seed_rejects_string(self, bad_seed: str) -> None:
        tmp_dir = tempfile.mkdtemp()
        try:
            db_path = Path(tmp_dir) / "p3.sqlite"
            d = OrderIdDispenser(db_path=db_path, start_id=1)
            before = d.next_id

            with pytest.raises(ValueError, match="next_valid_id must be a positive integer"):
                d.seed(bad_seed)  # type: ignore[arg-type]

            assert d.next_id == before
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════════════
# Property 4: Seed Monotonicity (Counter Never Decreases)
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty4SeedMonotonicity:
    """# Feature: order-id-dispenser-rate-limiter, Property 4: Seed Monotonicity

    For any sequence of seed(value) calls with positive integers, the
    dispenser's next_id after each call SHALL be max(previous_next_id, value).
    The counter SHALL never decrease as a result of seeding. Calling seed()
    multiple times with decreasing values leaves the counter at its
    highest-ever value.

    Validates: Requirements 2.1, 2.3
    """

    @settings(max_examples=100, deadline=None)
    @given(
        seed_values=st.lists(st.integers(min_value=1, max_value=10_000), min_size=1, max_size=50),
    )
    def test_property_4_seed_never_decreases(self, seed_values: list[int]) -> None:
        tmp_dir = tempfile.mkdtemp()
        try:
            db_path = Path(tmp_dir) / "p4.sqlite"
            d = OrderIdDispenser(db_path=db_path, start_id=1)

            highest_seen = d.next_id
            for val in seed_values:
                d.seed(val)
                current = d.next_id

                # Counter never decreases
                assert current >= highest_seen

                # Counter is max(previous, seed_value)
                expected = max(highest_seen, val)
                assert current == expected

                highest_seen = current
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════════════
# Property 5: Persistence Round-Trip
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty5PersistenceRoundTrip:
    """# Feature: order-id-dispenser-rate-limiter, Property 5: Persistence Round-Trip

    For any sequence of allocate() calls on a dispenser backed by a SQLite
    database, constructing a new OrderIdDispenser from the same database
    path SHALL produce a dispenser whose next_id is at least
    last_allocated_id + 1 from the previous instance. No ID previously
    returned by the old instance SHALL ever be returned by the new instance.

    Validates: Requirements 2.2, 3.1, 3.4, 4.3
    """

    @settings(max_examples=100, deadline=None)
    @given(
        alloc_counts=st.lists(st.integers(min_value=1, max_value=20), min_size=1, max_size=30),
    )
    def test_property_5_persistence_no_overlap(self, alloc_counts: list[int]) -> None:
        tmp_dir = tempfile.mkdtemp()
        try:
            db_path = Path(tmp_dir) / "p5.sqlite"

            # First instance: allocate a sequence of IDs
            d1 = OrderIdDispenser(db_path=db_path, start_id=1)
            old_ids: set[int] = set()
            for count in alloc_counts:
                ids = d1.allocate(count=count)
                old_ids.update(ids)

            last_allocated = d1.last_allocated_id
            assert last_allocated is not None

            # Second instance from same DB path
            d2 = OrderIdDispenser(db_path=db_path, start_id=1)

            # next_id >= last_allocated + 1
            assert d2.next_id >= last_allocated + 1

            # Allocate the same total count from the new instance
            new_ids: set[int] = set()
            for count in alloc_counts:
                ids = d2.allocate(count=count)
                new_ids.update(ids)

            # No overlap between old and new
            assert old_ids.isdisjoint(new_ids)

            # All new IDs are strictly greater than all old IDs
            assert min(new_ids) > max(old_ids)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
