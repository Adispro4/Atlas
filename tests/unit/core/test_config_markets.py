"""The times of each market in the configuration."""

from __future__ import annotations

import pytest

from src.core.config import ExecutionConfig
from src.core.errors import ConfigurationError


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("daily_wake_time_et", "execution.markets.US.run"),
        ("order_submission_deadline_et", "execution.markets.US.deadline"),
    ],
)
def test_an_old_name_is_refused_and_the_new_one_named(old: str, new: str) -> None:
    with pytest.raises(ConfigurationError, match=f"execution.{old} is now {new}"):
        ExecutionConfig.model_validate({old: "09:00"})


def test_a_london_deadline_may_be_0749_and_not_later() -> None:
    def config(deadline: str) -> ExecutionConfig:
        return ExecutionConfig.model_validate({"markets": {"LONDON": {"run": "07:15", "deadline": deadline}}})

    assert config("07:49").markets.LONDON.deadline == "07:49"
    with pytest.raises(ConfigurationError, match="LONDON.deadline.*07:49"):
        config("07:50")
