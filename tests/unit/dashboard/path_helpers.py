"""Made-up answers of ``research.py path``, in the shape of section 11 of the spec (task 13)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.dashboard import strategy_path


if TYPE_CHECKING:
    from pathlib import Path

    import pytest


STEP_KEYS = (
    "build",
    "backtest",
    "search",
    "check",
    "robustness",
    "promote",
    "paper",
    "promote_live",
    "drift",
)


def criterion(text: str, value: str | None = None, mark: str | None = None, **values: Any) -> dict[str, Any]:
    return {"text": text, "value": value, "mark": mark, "passed": None, "required": True} | values


def step(key: str, state: str = "open", text: str = "", **values: Any) -> dict[str, Any]:
    return {"step": key, "state": state, "criteria": [], "text": text, "link": None} | values


def steps(**changed: dict[str, Any]) -> list[dict[str, Any]]:
    """The nine steps, each open unless *changed* says otherwise by its name."""
    return [step(key) | changed.get(key, {}) for key in STEP_KEYS]


def strategy(name: str = "dip", **values: Any) -> dict[str, Any]:
    return {
        "strategy": name,
        "version": 1,
        "versions_tested": 0,
        "state": "draft",
        "reason": None,
        "releases": [],
        "steps": steps(),
        "next": {"action": "backtest", "text": "Run a backtest"},
    } | values


def reason(text: str = "It lost money", *, by: str = "operator", can_take_back: bool = True) -> dict[str, Any]:
    return {"text": text, "at": "2026-05-04T10:00:00+00:00", "by": by, "can_take_back": can_take_back}


def release(name: str = "dip", level: str = "paper", **values: Any) -> dict[str, Any]:
    return {
        "name": name,
        "id": "abc123",
        "level": level,
        "since": "2026-03-02T09:00:00+00:00",
        "same_form": True,
        "no_entries": None,
        "retired_at": None,
        "retired_reason": None,
    } | values


def criteria(changes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "today": [
            {"name": "closed_trades", "text": "Closed trades that a backtest needs", "value": "at least 30"},
            {"name": "confidence", "text": "Confidence score", "value": "at least 95.00%"},
            {"name": "stress_periods", "text": "Stress periods that must be survived", "value": "Crash, Rates"},
        ],
        "changes": changes or [],
    }


def answer(*strategies: dict[str, Any], **values: Any) -> dict[str, Any]:
    return {"ok": True, "strategies": list(strategies), "criteria": criteria()} | values


class FakePath:
    """Stands in for ``short_research`` and keeps what was asked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *answers: tuple[int, dict[str, Any]]) -> None:
        self.calls: list[list[str]] = []
        self.answers = list(answers)
        monkeypatch.setattr(strategy_path, "short_research", self)

    async def __call__(
        self, config: Path, arguments: list[str], what: str, given: str = "", *, own_turn: bool = False
    ) -> tuple[int, dict[str, Any]]:
        assert own_turn, "a preview must not wait for the overview"
        self.calls.append(list(arguments))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
