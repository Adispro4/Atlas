"""What each check of an incident report finds, explains and leaves alone (spec of the dashboard, section 9)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from src.core import incident_checks as checks


ZONE = ZoneInfo("Europe/London")
DAY = date(2026, 3, 18)
START = datetime(2026, 3, 18, 4, 0, tzinfo=UTC)
END = START + timedelta(days=1)


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 3, 18, hour, minute, tzinfo=UTC)


def line(message: str, level: str = "WARNING", when: datetime | None = None) -> checks.LogRow:
    return checks.LogRow(when or at(14), level, message)


DUE = checks.Due("trend", "New York", at(13, 5), at(13, 25))


def signal(outcome: str = "submitted", **values: Any) -> checks.SignalFact:
    fields: dict[str, Any] = {
        "at": at(13, 6),
        "strategy": "trend",
        "symbol": "AAPL",
        "signal": 1,
        "target": None,
        "outcome": outcome,
        "reason": None,
    }
    return checks.SignalFact(**{**fields, **values})


def order(status: str = "SUBMITTED", **values: Any) -> checks.OrderFact:
    fields: dict[str, Any] = {
        "at": at(13, 6),
        "order_id": 7,
        "strategy": "trend",
        "symbol": "AAPL",
        "action": "BUY",
        "quantity": 100.0,
        "filled": 0.0,
        "status": status,
        "limit_price": 100.0,
    }
    return checks.OrderFact(**{**fields, **values})


def event(kind: str, reason: str = "said so", **values: Any) -> checks.RiskEvent:
    fields: dict[str, Any] = {"number": 1, "at": at(14), "strategy": "trend", "symbol": "AAPL"}
    return checks.RiskEvent(**{**fields, **values}, event_type=kind, reason=reason)


def state(name: str, reason: str | None = None) -> dict[str, checks.StateFact]:
    return {"trend": checks.StateFact(name, reason, at(12))}


def run_of(signals: list[checks.SignalFact], **values: Any) -> list[checks.Finding]:
    fields: dict[str, Any] = {"runs": [], "states": {}, "events": [], "log": []}
    fields.update(values)
    return checks.run_findings(
        DAY, [DUE], signals, fields["runs"], fields["states"], fields["events"], fields["log"], ZONE
    )


# ── Runs of the process ──────────────────────────────────────────────────


def marks(*rows: tuple[str, datetime]) -> list[checks.LogRow]:
    return [checks.LogRow(when, "INFO", message) for message, when in rows]


def test_a_run_ends_as_the_log_says() -> None:
    found = checks.runs_from_log(
        marks(
            ("Starting live system (mode=paper)", at(8)),
            ("Live system stopped", at(9)),
            ("Starting live system (mode=paper)", at(10)),
            ("Live system ended after a failure (exit code 1)", at(11)),
            ("Starting live system (mode=paper)", at(12)),
            ("Starting live system (mode=paper)", at(13)),
        ),
        running=False,
    )
    assert [run.end for run in found] == [
        checks.RunEnd.STOPPED,
        checks.RunEnd.ERROR,
        checks.RunEnd.VANISHED,
        checks.RunEnd.VANISHED,
    ]
    assert found[2].found_at == at(13)


def test_the_last_run_is_judged_by_whether_the_process_runs() -> None:
    rows = marks(("Starting live system", at(8)))
    ends = [checks.runs_from_log(rows, running=running)[0].end for running in (True, False, None)]
    assert ends == [checks.RunEnd.RUNNING, checks.RunEnd.VANISHED, checks.RunEnd.UNKNOWN]


def test_an_end_without_a_start_is_no_run() -> None:
    assert checks.runs_from_log(marks(("Live system stopped", at(8))), running=False) == []


# ── Run ──────────────────────────────────────────────────────────────────


def test_a_run_that_is_recorded_is_no_finding() -> None:
    assert run_of([signal()]) == []
    assert run_of([signal("missed", signal=None)]) != []


def test_a_missed_run_without_a_reason_says_so() -> None:
    [found] = run_of([])
    assert (found.why, found.serious, found.strategy) == (checks.NO_CAUSE, False, "trend")


def test_a_missed_run_is_explained_by_how_atlas_ran() -> None:
    stopped = [checks.Run(at(8), at(9), checks.RunEnd.STOPPED)]
    assert "stopped on purpose" in run_of([], runs=stopped)[0].why
    vanished = [checks.Run(at(8), None, checks.RunEnd.VANISHED)]
    assert "without saying so" in run_of([], runs=vanished)[0].why
    late = [checks.Run(at(15), None, checks.RunEnd.RUNNING)]
    assert "after the last time" in run_of([], runs=late)[0].why


def test_a_missed_run_is_explained_by_the_kill_switch_and_a_stopped_strategy() -> None:
    halted = run_of([], events=[event("kill_switch", at=at(13))])
    assert "kill switch" in halted[0].why
    isolated = run_of([], states=state("isolated", "three errors"))
    assert "three errors" in isolated[0].why


def test_a_given_up_run_gives_its_stored_reason() -> None:
    [found] = run_of([signal("failed", signal=None, reason="no prices")])
    assert (found.why, found.happened) == ("no prices", "It did not run: it failed.")


# ── Start ────────────────────────────────────────────────────────────────


def start_of(states: dict[str, checks.StateFact], **values: Any) -> list[checks.Finding]:
    return checks.start_findings(
        ["trend"],
        states,
        values.get("not_started", set()),
        values.get("log", []),
        values.get("books", []),
        ZONE,
        start=values.get("start", at(0)),
    )


def test_an_active_strategy_and_one_that_atlas_never_started_are_no_finding() -> None:
    assert start_of(state("active")) == []
    assert start_of({}) == []


def test_a_strategy_that_did_not_start_is_serious_and_gives_the_error_line() -> None:
    [found] = start_of({}, not_started={"trend"}, log=[line("Cannot load strategy trend: broken", "ERROR")])
    assert found.serious
    assert found.why == "Cannot load strategy trend: broken"
    assert start_of({}, not_started={"trend"})[0].why == checks.NO_CAUSE


@pytest.mark.parametrize("reason", ["paused by the operator", "graceful_pause"])
def test_a_pause_by_the_operator_is_no_finding(reason: str) -> None:
    assert start_of(state("paused", reason)) == []
    assert signals_of(signal("blocked"), states=state("paused", reason)) == []


def test_a_pause_by_atlas_belongs_to_the_day_on_which_it_began() -> None:
    fell = state("paused", "fell too far")
    assert [found.why for found in start_of(fell)] == ["fell too far"]
    assert start_of(fell, start=at(23)) == []
    assert start_of(state("isolated", "it failed"), start=at(23)) != []


def test_a_pause_is_to_know_and_one_of_a_difference_belongs_to_the_books() -> None:
    [found] = start_of(state("paused", "fell too far"))
    assert (found.serious, found.why) == (False, "fell too far")
    books = checks.books_findings([event("position_difference")], [], [], ZONE)
    paused = state("paused", "its position differed from IBKR")
    assert start_of(paused, books=books) == []
    assert start_of(paused) != []


# ── Signal to order ──────────────────────────────────────────────────────


def signals_of(*rows: checks.SignalFact, closed: bool = True, **values: Any) -> list[checks.Finding]:
    return checks.signal_findings(
        rows, values.get("states", {}), values.get("events", []), values.get("log", []), ZONE, closed=closed
    )


def test_an_order_for_a_signal_and_a_signal_without_change_are_no_finding() -> None:
    assert signals_of(signal(has_order=True)) == []
    assert signals_of(signal("no_signal", signal=0)) == []
    assert signals_of(signal("missed")) == []


def test_a_refused_order_gives_the_reason_that_was_stored() -> None:
    assert signals_of(signal("rejected", reason="The limit is full"))[0].why == "The limit is full"
    assert signals_of(signal("blocked", entry_block="It is paused"))[0].why == "It is paused"
    paused = signals_of(signal("blocked"), states=state("paused", "fell too far"))
    assert "paused" in paused[0].why
    assert signals_of(signal("rejected"), events=[event("gate", "too large")])[0].why == "too large"
    assert signals_of(signal("rejected"))[0].why == checks.NO_CAUSE


def test_a_signal_that_says_sent_without_an_order_is_a_finding() -> None:
    assert "no order is recorded" in signals_of(signal())[0].happened


def test_a_waiting_buy_is_judged_after_the_close() -> None:
    assert signals_of(signal("waiting"), closed=False) == []
    assert "never sent" in signals_of(signal("waiting"))[0].happened


def test_a_later_order_takes_the_finding_away() -> None:
    assert signals_of(signal("rejected"), signal(has_order=True, at=at(14))) == []


# ── Order to fill ────────────────────────────────────────────────────────


def fills_of(row: checks.OrderFact, *, closed: bool = True, **values: Any) -> list[checks.Finding]:
    return checks.order_findings([row], values.get("bars", {}), values.get("log", []), ZONE, closed=closed)


@pytest.mark.parametrize(
    ("action", "status", "bar", "found"),
    [
        ("BUY", "CANCELLED", (100, 99, 104.9), False),
        ("BUY", "CANCELLED", (100, 99, 105), True),
        ("BUY", "SUBMITTED", None, False),  # its prices are not stored yet
        ("BUY", "REJECTED", (100, 99, 104.9), True),
        ("SELL", "CANCELLED", (110, 105.1, 111), False),
        ("SELL", "CANCELLED", (110, 104, 111), True),
    ],
)
def test_an_entry_whose_level_was_not_reached_is_no_finding(
    action: str, status: str, bar: tuple[float, float, float] | None, found: bool
) -> None:
    bars = {} if bar is None else {"AAPL": checks.DayBar(*bar)}
    row = order(status, action=action, entry_stop=105.0, limit_price=None)
    findings = fills_of(row, bars=bars)
    assert bool(findings) is found
    assert all("AAPL from 105" in finding.evidence[0] for finding in findings)


def test_a_filled_order_and_a_dry_run_are_no_finding() -> None:
    assert fills_of(order("FILLED", filled=100.0)) == []
    assert fills_of(order("DRY_RUN_FILLED")) == []


def test_a_working_order_is_judged_after_the_close_and_a_refused_one_at_once() -> None:
    assert fills_of(order(), closed=False) == []
    refused = fills_of(order("REJECTED", text="No trading permission", error_code=201), closed=False)
    assert refused[0].why == "No trading permission (IBKR code 201)"


def test_a_limit_that_was_never_reached_gives_the_distance() -> None:
    [found] = fills_of(order(), bars={"AAPL": checks.DayBar(102.0, 101.0, 103.0)})
    assert "lowest price of the day was 101, 1.00% above the limit of 100" in found.why
    [sold] = fills_of(order(action="SELL"), bars={"AAPL": checks.DayBar(98.0, 97.0, 99.0)})
    assert "highest price of the day was 99, 1.00% below" in sold.why


def test_a_price_past_the_limit_at_the_open_is_said() -> None:
    [found] = fills_of(order(), bars={"AAPL": checks.DayBar(101.0, 99.0, 103.0)})
    assert found.why.startswith("It opened at 101, above the limit of 100.")


def test_without_prices_or_a_text_no_cause_is_said() -> None:
    [found] = fills_of(order(filled=40.0))
    assert found.why == checks.NO_CAUSE
    assert "Only 40 of 100 shares filled." in found.happened


def test_the_lines_that_name_an_order_are_evidence() -> None:
    log = [line("Order 7 was refused"), line("Order 70 was refused")]
    [found] = fills_of(order("REJECTED"), log=log)
    assert [row for row in found.evidence if "refused" in row] == [checks.log_text(log[0], ZONE)]


# ── Protection ───────────────────────────────────────────────────────────


def guard(order_type: str, remaining: float = 100.0, *, protects: bool = True) -> checks.ProtectionFact:
    return checks.ProtectionFact("trend", "AAPL", "SELL", order_type, remaining, protects)


def protection_of(*orders: checks.ProtectionFact, exempt: tuple[str, ...] = ()) -> list[checks.Finding]:
    return checks.protection_findings([checks.PositionFact("trend", "AAPL", 100.0)], orders, exempt, [], ZONE)


def test_a_stop_and_a_target_a_closing_order_and_an_exempt_strategy_are_no_finding() -> None:
    assert protection_of(guard("STP"), guard("LMT")) == []
    assert protection_of(guard("MKT", protects=False)) == []
    assert protection_of(exempt=("trend",)) == []
    assert checks.protection_findings([checks.PositionFact("trend", "AAPL", 0.0)], [], (), [], ZONE) == []


def test_a_missing_or_small_stop_is_serious_and_a_missing_target_is_to_know() -> None:
    assert [(f.kind, f.serious) for f in protection_of()] == [("no-stop", True)]
    assert [(f.kind, f.serious) for f in protection_of(guard("STP", 60), guard("LMT"))] == [("stop-too-small", True)]
    assert [(f.kind, f.serious) for f in protection_of(guard("STP"))] == [("no-target", False)]


# ── Books and backtest ───────────────────────────────────────────────────


def test_a_difference_of_the_books_is_explained_by_a_trade_outside() -> None:
    events = [event("position_difference", "Atlas had 100, IBKR has 60")]
    [explained] = checks.books_findings(events, [at(14, 1)], [], ZONE)
    assert explained.serious
    assert "no order of Atlas made" in explained.why
    assert checks.books_findings(events, [at(15)], [], ZONE)[0].why == checks.NO_CAUSE
    assert checks.books_findings([event("something_else")], [], [], ZONE) == []


def test_only_open_differences_of_the_day_count_for_the_backtest() -> None:
    differences = [
        {"day": "2026-03-18", "kind": "signal", "title": "another signal", "symbol": "AAPL", "text": "It sold."},
        {"day": "2026-03-18", "kind": "price", "title": "another price", "symbol": "AAPL", "text": "1% higher."},
        {"day": "2026-03-18", "kind": "signal", "title": "explained", "explained": True},
        {"day": "2026-03-18", "kind": "signal", "title": "follows", "follows": True},
        {"day": "2026-03-17", "kind": "signal", "title": "another day"},
    ]
    found = checks.backtest_findings(DAY, "trend", differences)
    assert [(f.serious, f.why) for f in found] == [(True, checks.NO_CAUSE), (False, checks.NO_CAUSE)]


# ── The process ──────────────────────────────────────────────────────────


def process_of(runs: list[checks.Run], **values: Any) -> list[checks.Finding]:
    return checks.process_findings(
        START,
        END,
        runs,
        values.get("events", []),
        values.get("log", []),
        ZONE,
        silent_since=values.get("silent_since"),
    )


def test_an_orderly_day_has_no_finding_of_the_process() -> None:
    assert process_of([checks.Run(at(8), at(21), checks.RunEnd.STOPPED)]) == []
    assert process_of([checks.Run(at(8), None, checks.RunEnd.RUNNING)]) == []


def test_a_crash_is_serious_and_gives_the_critical_line() -> None:
    [found] = process_of([checks.Run(at(8), None, checks.RunEnd.VANISHED, found_at=at(12))])
    assert (found.serious, found.why) == (True, checks.NO_CAUSE)
    [failed] = process_of([checks.Run(at(8), at(12), checks.RunEnd.ERROR)], log=[line("Disk full", "CRITICAL", at(11))])
    assert failed.why == "Disk full"


def test_a_crash_of_another_day_is_not_of_this_one() -> None:
    before = START - timedelta(hours=2)
    assert process_of([checks.Run(before, None, checks.RunEnd.VANISHED, found_at=before)]) == []


def test_the_kill_switch_is_one_finding_and_explains_the_end() -> None:
    halted = [event("kill_switch", "daily loss"), event("kill_switch", "daily loss", number=2, at=at(14, 1))]
    found = process_of([checks.Run(at(8), at(14, 2), checks.RunEnd.ERROR)], events=halted)
    assert [f.kind for f in found] == ["kill-switch"]


def test_a_lost_connection_and_a_missing_sign_of_life_are_found() -> None:
    log = [line("Unexpected connectionClosed", "ERROR")]
    found = process_of([], log=log, silent_since=at(10))
    assert [f.kind for f in found] == ["connection", "heartbeat"]


# ── Records and the log ──────────────────────────────────────────────────


def test_a_database_that_cannot_be_read_is_a_finding_once() -> None:
    [found] = checks.records_findings(["audit.sqlite cannot be read: locked"] * 2)
    assert found.happened == "audit.sqlite cannot be read: locked"
    assert checks.records_findings([]) == []


def test_equal_lines_are_listed_once_with_their_number() -> None:
    log = [line("Retry 1 failed"), line("Retry 2 failed"), line("All fine", "INFO")]
    found, left_out = checks.log_findings(log, [], ZONE)
    assert [f.happened for f in found] == ["A warning 2 times: Retry 1 failed"]
    assert left_out == 0


def test_a_line_that_a_finding_explains_is_not_listed_again() -> None:
    books = checks.books_findings([event("position_difference")], [], [], ZONE)
    found, _ = checks.log_findings([line("The stop of AAPL was replaced")], books, ZONE)
    assert [f.check for f in found] == [checks.Check.BOOKS]
    assert any("was replaced" in row for row in found[0].evidence)


def test_known_harmless_lines_are_left_out_but_a_cancel_with_a_reason_is_not() -> None:
    harmless = [
        line("Gate 5 TRUNCATED: strategy=trend"),
        line("Auto-creating FLAT position for strategy=trend"),
        line("IBKR error 202 (cancelled by broker): order_id=2 Order Canceled - reason:"),
    ]
    assert checks.log_findings(harmless, [], ZONE) == ([], 0)
    told = line("IBKR error 202 (cancelled by broker): order_id=2 Order Canceled - reason:Price is out of range")
    assert len(checks.log_findings([told], [], ZONE)[0]) == 1


def test_only_so_many_kinds_are_listed() -> None:
    log = [line(f"Problem {chr(65 + number % 26)}{chr(65 + number // 26)}") for number in range(33)]
    found, left_out = checks.log_findings(log, [], ZONE)
    assert (len(found), left_out) == (30, 3)


def test_the_key_of_a_finding_does_not_hold_what_happened() -> None:
    [found] = protection_of()
    assert checks.key_of(found, DAY) == "protection|2026-03-18|trend|AAPL|no-stop"
