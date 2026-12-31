"""The full cycle: the steps of research on one strategy, one after the other (R86).

It calls the same functions as the single commands, on IBKR's prices, and has no
rule of its own about passing. A step that is finished already for exactly this
form is not run again, which is how a cycle goes on where it stopped. The design
is in section 11 of ``docs/specs/dashboard/spec.md``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from src.backtest import research_steps, robustness
from src.backtest.research_steps import (
    costs_unchanged,
    covering_search,
    developed_from,
    evidence,
    needs_search,
    same_costs,
    stress_shortcomings,
)
from src.backtest.step_base import StepRequest, candidate_of, open_store, read_run, tested_runs
from src.backtest.strategy_runs import RunEvent, StrategyBacktestRequest, run_backtest
from src.core.currency import MissingRateError
from src.core.errors import StrategyBacktestError
from src.data.historical.providers import IBKR


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import date
    from pathlib import Path

    from src.backtest.step_base import Candidate, TestedRun
    from src.core.config import SystemConfig
    from src.core.research_store import ResearchStep, ResearchStore
    from src.strategy.ranges import Range


__all__: list[str] = [
    "STEPS",
    "cycle",
    "done_backtest",
    "done_check",
    "done_robustness",
    "done_search",
    "done_walk_forward",
]

STEPS = ("search", "backtest", "walk_forward", "check", "costs", "stress", "monte_carlo", "correlation")
_WORDS = {
    "search": "the search",
    "backtest": "the backtest",
    "walk_forward": "the walk-forward",
    "check": "the check on unseen data",
    "costs": "the doubled costs",
    "stress": "the stress periods",
    "monte_carlo": "Monte Carlo",
    "correlation": "the correlation",
}


# ── Whether a step is done already ───────────────────────────────────────


def _finished(store: ResearchStore, config: SystemConfig, strategy: str, name: str) -> list[ResearchStep]:
    """The finished steps of this kind on IBKR's prices with today's costs, the newest first."""
    return [
        step
        for step in store.steps(strategy)
        if (step.step, step.status, step.provider) == (name, "finished", IBKR) and same_costs(step, config)
    ]


def done_search(
    store: ResearchStore,
    config: SystemConfig,
    candidate: Candidate,
    ranges: Sequence[Range],
    start: date | None,
) -> ResearchStep | None:
    """A search over these ranges that tried this version, or proposed it, with the code and settings of today."""
    wanted = [item.model_dump(mode="json") for item in ranges]
    for step in _finished(store, config, candidate.name, "search"):
        assert step.result is not None
        if step.result["ranges"] != wanted or start not in {None, step.start}:
            continue
        if step.fingerprint == candidate.form.fingerprint:
            return step
        as_searched = replace(candidate.form, parameters=step.parameters)
        if step.result["version"] == candidate.run.version and as_searched.fingerprint == step.fingerprint:
            return step
    return None


def done_backtest(config: SystemConfig, candidate: Candidate, start: date | None) -> TestedRun | None:
    """A backtest to develop of this form alone, over its whole period and with the usual capital."""
    return next(
        (
            run
            for run in tested_runs(config, candidate.form)
            if run.request.develop
            and run.request.provider == IBKR
            and len(run.request.strategies) == 1
            and run.request.end is None
            and run.request.initial_equity is None
            and start in {None, run.request.start}
            and costs_unchanged(run.settings, config)
        ),
        None,
    )


def done_walk_forward(
    store: ResearchStore, config: SystemConfig, candidate: Candidate, start: date | None
) -> ResearchStep | None:
    """A walk-forward of this form that took its ranges from the search that covers it today."""
    covering = None if candidate.stored is None else covering_search(store, candidate.stored)
    if covering is None and needs_search(store, candidate.name):
        return None
    source = None if covering is None else covering.step_id
    return next(
        (
            step
            for step in _finished(store, config, candidate.name, "walk_forward")
            if step.fingerprint == candidate.form.fingerprint
            and step.source_step == source
            and start in {None, step.start}
        ),
        None,
    )


def done_check(
    store: ResearchStore, config: SystemConfig, candidate: Candidate, walk_forward: str
) -> ResearchStep | None:
    """The newest check of this form, if it scored this walk-forward."""
    found = evidence(store, candidate.form).check
    if found is None or found.source_step != walk_forward or not same_costs(found, config):
        return None
    return found


def done_robustness(
    store: ResearchStore, config: SystemConfig, candidate: Candidate, name: str, source_run: str
) -> ResearchStep | None:
    """A step *name* of this form that began at *source_run*. A stress test also needs today's periods."""
    periods = {(item.name, item.start, item.end) for item in config.stress_test.scenarios}
    for step in _finished(store, config, candidate.name, name):
        assert step.result is not None
        if step.fingerprint != candidate.form.fingerprint or step.result["source_run"] != source_run:
            continue
        if name == "stress" and periods != {(p["name"], p["start"], p["end"]) for p in step.result["periods"]}:
            continue
        return step
    return None


# ── The cycle ────────────────────────────────────────────────────────────


class _EndedError(Exception):
    """A step failed or was stopped, so the cycle ends with it."""

    def __init__(self, kind: str, text: str) -> None:
        super().__init__(text)
        self.kind = kind
        self.text = text


@dataclass(frozen=True)
class _Done:
    """What one step of the cycle came to."""

    identifier: str
    """Of the step, or of the run for the backtest."""
    ran: bool
    """Whether it had to run."""
    unmet: str = ""
    """The requirement that was not met, which ends the cycle."""


class _Cycle:
    def __init__(
        self,
        request: StepRequest,
        config: SystemConfig,
        implementations: Path,
        on_event: Callable[[RunEvent], None],
        stop_requested: Callable[[], bool],
        names: Sequence[str],
    ) -> None:
        self.request = request
        self.config = config
        self.implementations = implementations
        self.on_event = on_event
        self.stop_requested = stop_requested
        self.names = names
        self.store = open_store(config)
        self.position = 0
        self.last = ""
        """ID of the step or run that was last told about."""
        self.walk = ""
        self.source_run = ""
        self.remarks: list[str] = []

    def candidate(self) -> Candidate:
        return candidate_of(self.config, self.request, self.implementations)

    def tell(self, kind: str, text: str, identifier: str = "", within: float | None = None) -> None:
        self.last = identifier or self.last
        share = None if within is None else (self.position + within) / len(self.names)
        self.on_event(RunEvent(kind, self.last, text, share=share))  # type: ignore[arg-type]

    def forward(self, event: RunEvent) -> None:
        """Pass on what a step tells, apart from how it ended, which the cycle says itself."""
        if event.kind == "progress":
            self.tell("progress", f"{_WORDS[self.names[self.position]]}: {event.text}", event.run_id, event.share)
        elif event.kind in {"started", "notice", "finished"}:
            self.tell("notice", event.text, event.run_id)

    def step(self, function: Callable[..., str], request: StepRequest) -> ResearchStep:
        """Run a single step as its command does."""
        step_id = function(
            request,
            self.config,
            implementations=self.implementations,
            on_event=self.forward,
            stop_requested=self.stop_requested,
        )
        saved = self.store.get(step_id)
        assert saved is not None
        if saved.status == "stopped":
            raise _EndedError("stopped", f"{_WORDS[self.names[self.position]]} was stopped")
        if saved.status != "finished":
            raise _EndedError("failed", f"{_WORDS[self.names[self.position]]} failed: {saved.error}")
        return saved

    def run(self, name: str) -> _Done:
        if name == "search":
            return self.search()
        if name == "backtest":
            return self.backtest()
        if name == "walk_forward":
            return self.walk_forward()
        if name == "check":
            return self.check()
        return self.robustness(name)

    def search(self) -> _Done:
        candidate = self.candidate()
        found = done_search(self.store, self.config, candidate, self.request.ranges, self.request.start)
        ran = found is None
        found = found or self.step(research_steps.search, self.request)
        assert found.result is not None
        if flags := found.result["flags"]:
            unmet = f"the search {found.step_id} found numbers that look like luck: {'; '.join(flags)}"
            return _Done(found.step_id, ran, unmet)
        # From here on it is the version that the search proposed.
        version = found.result["version"] or found.version
        self.request = self.request.model_copy(update={"version": version, "run": None})
        return _Done(found.step_id, ran)

    def backtest(self) -> _Done:
        candidate = self.candidate()
        found = done_backtest(self.config, candidate, self.request.start)
        if found is not None:
            run_id, ran = found.run_id, False
        else:
            run_id, ran = self.run_to_develop(candidate), True
        if not read_run(self.config, run_id, candidate.name).exit_days:
            return _Done(run_id, ran, f"the backtest {run_id} closed no trade")
        return _Done(run_id, ran)

    def run_to_develop(self, candidate: Candidate) -> str:
        start = self.request.start or developed_from(self.store, candidate.run)
        if start is None:
            msg = f"say from which day: {candidate.words} has not been tested to develop it yet"
            raise ValueError(msg)
        ended = RunEvent("failed", "", "the backtest did not say how it ended")

        def forward(event: RunEvent) -> None:
            nonlocal ended
            if event.kind in {"finished", "failed", "stopped"}:
                ended = event
            self.forward(event)

        run_id = run_backtest(
            StrategyBacktestRequest(
                strategies=[candidate.run],
                start=start,
                develop=True,
                created_by=self.request.created_by,
                batch=self.request.batch,
            ),
            self.config,
            implementations=self.implementations,
            on_event=forward,
            stop_requested=self.stop_requested,
        )
        if ended.kind == "stopped":
            raise _EndedError("stopped", "the backtest was stopped")
        if ended.kind != "finished":
            raise _EndedError("failed", f"the backtest failed: {ended.text}")
        return run_id

    def walk_forward(self) -> _Done:
        found = done_walk_forward(self.store, self.config, self.candidate(), self.request.start)
        ran = found is None
        found = found or self.step(research_steps.walk_forward, self.request)
        self.walk = found.step_id
        return _Done(found.step_id, ran)

    def check(self) -> _Done:
        found = done_check(self.store, self.config, self.candidate(), self.walk)
        ran = found is None
        found = found or self.step(research_steps.check, self.request)
        assert found.result is not None
        assert found.run_id is not None
        self.source_run = found.run_id
        unmet = (
            ""
            if found.result["passed"]
            else (f"the check on unseen data did not pass: {' '.join(found.result['reasons'])}")
        )
        return _Done(found.step_id, ran, unmet)

    def robustness(self, name: str) -> _Done:
        if name == "stress" and not self.config.stress_test.scenarios:
            self.tell("notice", "there are no stress periods in the config, so they are left out")
            return _Done("", ran=False)
        found = done_robustness(self.store, self.config, self.candidate(), name, self.source_run)
        ran = found is None
        if found is None:
            function = getattr(robustness, name)
            found = self.step(function, self.request.model_copy(update={"run": self.source_run}))
        assert found.result is not None
        if name == "stress" and (reasons := stress_shortcomings(found.result, self.config)):
            self.remarks.append(f"A required stress period was not survived: {' '.join(reasons)}")
        return _Done(found.step_id, ran)


def cycle(
    request: StepRequest,
    config: SystemConfig,
    *,
    implementations: Path,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
    until: str | None = None,
    one_step: bool = False,
) -> None:
    """Run the steps in order until a requirement is not met, *until* is done, or one step had to run.

    It searches first if the request has ranges. The last event says how it
    ended: a requirement that was not met is ``finished``, with the reason.
    Events carry the ID of the step or run that they are about. Raises
    ``ValueError`` if the cycle cannot begin.
    """
    request = request.model_copy(update={"provider": IBKR})
    names = [name for name in STEPS if name != "search" or request.ranges]
    if until is not None:
        if until not in names:
            msg = "a search needs ranges" if until == "search" else f"there is no step {until}"
            raise ValueError(msg)
        names = names[: names.index(until) + 1]
    # The version of now counts to the end, also if another one is saved meanwhile.
    version = candidate_of(config, request, implementations).run.version
    request = request.model_copy(update={"version": version})
    run = _Cycle(request, config, implementations, on_event, stop_requested, names)
    run.tell("started", f"cycle of {request.strategy} started")
    try:
        for position, name in enumerate(names):
            run.position = position
            if stop_requested():
                raise _EndedError("stopped", "the cycle was stopped")
            done = run.run(name)
            if done.identifier:
                how = "is done" if done.ran else "was done already"
                run.tell("progress", f"{_WORDS[name]} {how}: {done.identifier}", done.identifier, 1.0)
            if done.unmet:
                run.tell("finished", f"the cycle ends here: {done.unmet}")
                return
            if one_step and done.ran:
                break
    except _EndedError as exc:
        run.tell(exc.kind, exc.text)
        return
    except (StrategyBacktestError, MissingRateError, ValueError) as exc:
        run.tell("failed", str(exc))
        return
    run.tell("finished", " ".join([f"the cycle ran up to {_WORDS[names[run.position]]}.", *run.remarks]))
