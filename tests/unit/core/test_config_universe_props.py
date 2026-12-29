"""Hypothesis property tests for universe config validation rules.

Property 15: Config validation — wake before deadline.
Validates: Requirement 16.2.
"""

from __future__ import annotations

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from src.core.config import ExecutionConfig
from src.core.errors import ConfigurationError


@settings(max_examples=200)
@given(
    wake_h=st.integers(min_value=0, max_value=23),
    wake_m=st.integers(min_value=0, max_value=59),
    deadline_h=st.integers(min_value=0, max_value=23),
    deadline_m=st.integers(min_value=0, max_value=59),
)
def test_property_15_wake_before_deadline(
    wake_h: int,
    wake_m: int,
    deadline_h: int,
    deadline_m: int,
) -> None:
    """ConfigurationError raised iff wake >= deadline (string comparison), or the deadline is after 09:25.

    Generates random HH:MM pairs and verifies that:
      - wake < deadline <= 09:25 → construction succeeds
      - anything else → ConfigurationError raised
    """
    wake = f"{wake_h:02d}:{wake_m:02d}"
    deadline = f"{deadline_h:02d}:{deadline_m:02d}"

    # The eod_refresh_time must be strictly after deadline, so pick max valid value.
    # And retry must be strictly before wake when enabled, so disable retry to isolate
    # the wake-vs-deadline constraint.
    # Construct eod_refresh safely: one minute after deadline, clamped to valid range.
    eod_h = deadline_h
    eod_m = deadline_m + 1
    if eod_m >= 60:
        eod_m = 0
        eod_h += 1
    if eod_h >= 24:
        # If deadline is 23:59, there is no valid eod_refresh after it — skip this case.
        assume(False)
    eod_refresh = f"{eod_h:02d}:{eod_m:02d}"

    should_fail = wake >= deadline or deadline > "09:25"

    if should_fail:
        try:
            ExecutionConfig(
                daily_wake_time_et=wake,
                order_submission_deadline_et=deadline,
                eod_refresh_time_et=eod_refresh,
                eod_refresh_retry_enabled=False,
            )
        except ConfigurationError:
            pass  # Expected
        else:
            raise AssertionError(f"Expected ConfigurationError for wake={wake!r} >= deadline={deadline!r}")
    else:
        # Should succeed
        cfg = ExecutionConfig(
            daily_wake_time_et=wake,
            order_submission_deadline_et=deadline,
            eod_refresh_time_et=eod_refresh,
            eod_refresh_retry_enabled=False,
        )
        assert cfg.daily_wake_time_et == wake
        assert cfg.order_submission_deadline_et == deadline
