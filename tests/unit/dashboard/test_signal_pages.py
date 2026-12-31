"""The page of signals and orders (R36): what was wanted, what became of it, and which orders belong to which signal."""

from __future__ import annotations

import html
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from src.core.markets import US
from src.dashboard.app import create_app
from src.dashboard.settings import load_settings
from src.dashboard.signal_words import order_state, reason_words
from src.dashboard.signals import Order, read_history
from tests.unit.dashboard.conftest import BASE_URL
from tests.unit.dashboard.signal_helpers import DAY, Records, log_record, signal_of, write_log
from tests.unit.dashboard.trading_helpers import sql, write_accounts


if TYPE_CHECKING:
    from pathlib import Path

    from src.dashboard.settings import Account


ADDRESS = "/trading/paper/signals"
NEXT_DAY = DAY + timedelta(days=1)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    write_accounts(tmp_path)
    return tmp_path


@pytest.fixture
def web(workspace: Path) -> TestClient:
    return TestClient(create_app(load_settings(workspace / "config" / "dashboard.yaml")), base_url=BASE_URL)


@pytest.fixture
def account(workspace: Path) -> Account:
    settings = load_settings(workspace / "config" / "dashboard.yaml")
    return next(account for account in settings.accounts if account.mode == "paper")


@pytest.fixture
def records(account: Account) -> Records:
    return Records(account)


def _text(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def _rows(web: TestClient, query: str = "") -> list[str]:
    """The text of each row, newest first."""
    response = web.get(f"{ADDRESS}{query}")
    assert response.status_code == 200
    return [_text(found) for found in re.findall(r"<summary[^>]*>(.*?)</summary>", response.text, re.S)]


def _details(web: TestClient, query: str = "", row: int = 0) -> str:
    keys = re.findall(r'data-signal="([^"]+)"', web.get(f"{ADDRESS}{query}").text)
    response = web.get(keys[row])
    assert response.status_code == 200
    return _text(response.text)


def _entry_with_bracket(records: Records, *, status: str = "FILLED", filled: float | None = None) -> int:
    """A filled entry with its stop and target, and the signal that led to it."""
    entry = records.order(status=status, filled=filled, rebalance="r1", price=100.47)
    records.order(
        action="SELL", kind="LMT", price=108.0, parent=entry, status="SUBMITTED", reason="take_profit", rebalance="r1"
    )
    records.order(
        action="SELL", kind="STP", price=93.0, parent=entry, status="SUBMITTED", reason="stop_loss", rebalance="r1"
    )
    records.signal("submitted", signal=signal_of(), order_id=entry, rebalance_id="r1", last_price=98.5)
    return entry


def test_nothing_recorded_yet(web: TestClient) -> None:
    response = web.get(ADDRESS)

    assert response.status_code == 200
    assert "No signal or order is recorded yet." in response.text
    assert 'hx-trigger="every 15s"' in response.text


def test_a_filled_entry_is_one_row_with_its_stop_and_target(web: TestClient, records: Records) -> None:
    entry = _entry_with_bracket(records)
    records.fill(entry, 100, 98.5)

    [row] = _rows(web)
    assert "Buy 100 AAPL" in row
    assert "Filled 100 at USD\u00a098.50".replace("\u00a0", " ") in row

    details = _details(web)
    assert "Position wanted 100 shares of AAPL" in details
    assert "Capital of the strategy GBP 25,000.00" in details
    assert "Stop loss : Sell 100 AAPL, stop, USD 93.00" in details
    assert "Target : Sell 100 AAPL, limit, USD 108.00" in details
    assert "Buy 100 AAPL at USD 98.50, commission USD 1.25" in details
    assert "Confidence 80.00%" in details


def test_a_stop_that_fills_on_a_later_day_also_has_a_row_on_that_day(web: TestClient, records: Records) -> None:
    entry = _entry_with_bracket(records)
    records.fill(entry, 100, 98.5)
    stop = entry + 2
    sql(records.account.audit_db, "UPDATE order_audit SET status = 'FILLED', filled_qty = 100 WHERE order_id = ?", stop)
    records.fill(stop, 100, 92.9, at=NEXT_DAY, side="SELL")

    [newest] = _rows(web)
    assert "Sell 100 AAPL" in newest
    assert "By: Stop loss" in newest
    assert "Filled 100 at USD 92.90" in newest

    first_day = _rows(web, f"?day={DAY.date()}")
    assert "Later its stop loss: filled 100 at USD 92.90" in first_day[0]


@pytest.mark.parametrize(
    ("status", "filled", "expected"),
    [
        ("SUBMITTED", 40.0, "Partly filled, 40 of 100"),
        ("CANCELLED", 40.0, "The rest will not fill"),
        ("CANCELLED", 0.0, "Cancelled, nothing filled"),
        ("CANCELLED_EXPIRED", 0.0, "Expired unfilled"),
        ("SUBMIT_FAILED", 0.0, "Not sent: IBKR could not be reached"),
        ("ABORTED_KILL_SWITCH", 0.0, "Not sent: the kill switch"),
        ("BURNED", 0.0, "Never sent"),
        ("PENDING_SUBMIT", 0.0, "not yet confirmed as sent"),
        ("PENDING_CANCEL", 0.0, "Being cancelled"),
        ("DRY_RUN_FILLED", 100.0, "dry run, not real"),
        ("DRY_RUN_CANCELLED", 0.0, "a dry run sends no orders"),
        ("SOMETHING_NEW", 0.0, "State something new"),
    ],
)
def test_the_state_of_an_order_in_words(
    web: TestClient, records: Records, status: str, filled: float, expected: str
) -> None:
    _entry_with_bracket(records, status=status, filled=filled)

    [row] = _rows(web)

    assert expected in row


def test_an_order_before_the_open_waits_for_it() -> None:
    order = Order(
        1, 1, None, "trend", "AAPL", "BUY", "LMT", 100, 0, "SUBMITTED", 0, 100.0, None, None, None, None, None,
        None, DAY, DAY,
    )  # fmt: skip

    assert order_state(order, "USD", US, DAY + timedelta(minutes=10)) == ("Waits for the open", "waiting")
    assert order_state(order, "USD", US, DAY + timedelta(hours=1)) == ("Sent to IBKR, not filled", "waiting")


def test_an_entry_that_waits_for_a_level(web: TestClient, records: Records) -> None:
    order = records.order(kind="STP LMT", status="SUBMITTED", price=107.1, stop=105.0, rebalance="r1")
    records.signal("submitted", signal=signal_of(), order_id=order, rebalance_id="r1")

    [row] = _rows(web)
    assert "Waits for its price level" in row
    assert "Entry : Buy 100 AAPL, stop limit, from USD 105.00, at USD 107.10 at worst" in _details(web)


def test_a_refusal_by_ibkr_shows_its_text(web: TestClient, records: Records) -> None:
    order = records.order(status="REJECTED", rebalance="r1", error=(201, "No trading permission"))
    records.signal("submitted", signal=signal_of(), order_id=order, rebalance_id="r1")

    [row] = _rows(web)
    assert "Refused by IBKR: No trading permission" in row
    assert "Error 201: No trading permission" in _details(web)
    assert _rows(web, "?outcome=refused") == [row]


@pytest.mark.parametrize(
    ("code", "words"),
    [
        ("exchange_rate_too_old", "the exchange rate is too old"),
        ("concentration_limit, already used by other", "the limit allows, already used by other"),
        ("some_new_code", "some new code"),
        ("it is not one of the releases", "it is not one of the releases"),
    ],
)
def test_reasons_of_a_refusal_in_words(web: TestClient, records: Records, code: str, words: str) -> None:
    records.signal("rejected", signal=signal_of(), reason=code, rebalance_id="r1")

    [row] = _rows(web)

    assert "Own 100 AAPL" in row
    assert "Refused:" in row
    assert words in row
    assert words in reason_words(code)


@pytest.mark.parametrize(
    ("outcome", "reason", "has_signal", "expected", "kind"),
    [
        ("no_signal", None, False, "No change in AAPL No change", "nochange"),
        ("no_action", None, False, "No change", "nochange"),
        ("no_delta", None, True, "Nothing to change", "nochange"),
        ("skipped", "kill switch", False, "Nothing decided for AAPL Not run: kill switch", "notrun"),
        ("skipped", "signal too old", True, "Not sent: signal too old", "notrun"),
        ("failed", "ValueError: bad", False, "Not run: the strategy failed: ValueError: bad", "notrun"),
        ("missed", "no close", False, "Not run: no close", "notrun"),
        ("validation_error", "shutdown_in_progress", True, "Refused: Atlas was stopping", "refused"),
        ("submit_failed", None, True, "Not sent: IBKR could not be reached", "notrun"),
        ("audit_write_failed", None, True, "Not sent: the order could not be written down", "notrun"),
        ("aborted_kill_switch", None, True, "Not sent: the kill switch", "notrun"),
        ("queued", None, True, "Handed to the ranking. No order is recorded", "waiting"),
        ("waiting", "needs the money from the sells", False, "Waited for the money from the sells", "waiting"),
        ("submitted", None, True, "the order is not in the records", "waiting"),
        ("brand_new", "why", True, "Brand new: why", "notrun"),
    ],
)
def test_each_outcome_without_an_order(
    web: TestClient, records: Records, outcome: str, reason: str | None, has_signal: bool, expected: str, kind: str
) -> None:
    values: dict[str, Any] = {"signal": signal_of()} if has_signal else {}
    records.signal(outcome, reason=reason, **values)

    [row] = _rows(web)

    assert expected in row
    assert _rows(web, f"?outcome={kind}") == [row]


def test_a_run_without_a_symbol(web: TestClient, records: Records) -> None:
    records.signal("no_signal", symbol=None, reason="the portfolio already matches the target")

    [row] = _rows(web)

    assert "No change" in row
    assert "Why: the portfolio already matches the target" in row


def test_a_rebalance_gives_each_symbol_its_own_order(web: TestClient, records: Records) -> None:
    sell = records.order(symbol="AAA", action="SELL", kind="MKT", quantity=50, rebalance="r9", reason="target_weight")
    buy = records.order(symbol="BBB", quantity=30, rebalance="r9")
    records.signal("submitted", symbol="AAA", target_quantity=0.0, order_id=sell, rebalance_id="r9")
    records.signal("submitted", symbol="BBB", target_quantity=30.0, order_id=buy, rebalance_id="r9")

    rows = _rows(web)

    assert len(rows) == 2
    assert "Buy 30 BBB" in rows[0]
    assert "Close 50 AAA" in rows[1]
    assert "Why" not in rows[1]


def test_queued_orders_of_a_rebalance_are_found_by_rebalance_and_symbol(web: TestClient, records: Records) -> None:
    records.order(symbol="AAA", quantity=10, rebalance="r2")
    records.order(symbol="BBB", quantity=20, rebalance="r2")
    records.signal("queued", symbol="AAA", target_quantity=10.0, rebalance_id="r2")
    records.signal("queued", symbol="BBB", target_quantity=20.0, rebalance_id="r2")

    rows = _rows(web)

    assert len(rows) == 2
    assert "Buy 20 BBB" in rows[0]
    assert "Buy 10 AAA" in rows[1]


def test_a_waiting_buy_and_its_second_row_are_one(web: TestClient, records: Records) -> None:
    records.signal("waiting", target_quantity=100.0, reason="needs the money from the sells", rebalance_id="r3")
    later = DAY + timedelta(minutes=25)
    order = records.order(at=later, rebalance="r3")
    records.signal("submitted", at=later, signal=signal_of(), order_id=order, rebalance_id="r3")

    [row] = _rows(web)

    assert "Buy 100 AAPL" in row
    assert "First waited for the sells" in _details(web)


def test_a_closing_by_the_rule_of_the_strategy(web: TestClient, records: Records) -> None:
    order = records.order(action="SELL", kind="MKT", rebalance="r4", reason="held for 2 trading days")
    records.signal(
        "submitted", target_quantity=0.0, reason="held for 2 trading days", order_id=order, rebalance_id="r4"
    )

    [row] = _rows(web)

    assert "Close 100 AAPL" in row
    assert "Why: held for 2 trading days" in row


def test_a_reversal_shows_both_orders(web: TestClient, records: Records) -> None:
    exit_order = records.order(action="SELL", kind="MKT", rebalance="r5", reason="reversal")
    records.order(action="SELL", quantity=50, rebalance="r5", status="SUBMITTED")
    records.signal(
        "submitted", signal=signal_of(-1, 50, 108, 93), order_id=exit_order, rebalance_id="r5", last_price=100.0
    )

    [row] = _rows(web)

    assert "Sell 100 AAPL, then sell 50" in row
    assert "Sell: Filled 100" in row


def test_an_exit_that_was_sent_again_shows_the_newer_order(web: TestClient, records: Records) -> None:
    first = records.order(action="SELL", kind="LMT", status="CANCELLED", rebalance="r6", reason="signal")
    records.order(action="SELL", kind="LMT", rebalance="r6", reason="signal")
    records.signal("submitted", target_quantity=0.0, order_id=first, rebalance_id="r6")

    [row] = _rows(web)

    assert "Cancelled" not in row
    assert "Filled 100" in row


@pytest.mark.parametrize(("reason", "who"), [("operator", "By: The operator"), ("kill_switch", "By: The kill switch")])
def test_an_order_without_a_signal_is_a_row_that_says_who(
    web: TestClient, records: Records, reason: str, who: str
) -> None:
    records.order(action="SELL", kind="MKT", reason=reason)

    [row] = _rows(web)

    assert who in row
    assert "Sell 100 AAPL" in row


def test_protection_placed_again_stays_with_its_entry(web: TestClient, records: Records) -> None:
    entry = _entry_with_bracket(records)
    records.order(action="SELL", kind="STP", price=94.0, parent=entry, status="SUBMITTED", reason="stop_loss")

    [_row] = _rows(web)

    assert "USD 94.00" in _details(web)


def test_protection_whose_entry_is_not_known_is_a_row_of_its_own(web: TestClient, records: Records) -> None:
    records.order(action="SELL", kind="LMT", parent=77, status="SUBMITTED", reason="take_profit", order_id=5)
    records.order(action="SELL", kind="STP", parent=77, status="SUBMITTED", reason="stop_loss", order_id=6)

    [row] = _rows(web)

    assert "Stop loss and target for 100 AAPL" in row
    assert "By: Atlas, to protect the position" in row


def test_the_ids_of_a_dry_run_are_used_again_after_a_start(account: Account, records: Records) -> None:
    records.order(status="DRY_RUN_FILLED")
    sql(account.audit_db, "UPDATE order_audit SET perm_id = -1")
    records.fill(1, 100, 98.5, perm_id=-1)
    records.fill(1, 100, 55.0, perm_id=-1, at=NEXT_DAY)

    [entry] = read_history(account).entries

    assert [fill.price for fill in entry.orders[0].fills] == [98.5]


def test_the_newest_day_is_shown_and_others_by_choice(web: TestClient, records: Records) -> None:
    records.signal("no_signal")
    records.signal("skipped", at=NEXT_DAY, name="other", symbol="MSFT", reason="kill switch")

    [newest] = _rows(web)
    assert "other" in newest
    assert len(_rows(web, "?day=all")) == 2
    assert len(_rows(web, f"?day={DAY.date()}")) == 1
    # The newest day of the filtered strategy, so that a link to a strategy shows its rows.
    [trend] = _rows(web, "?strategy=trend")
    assert "No change in AAPL" in trend
    assert _rows(web, "?symbol=MSFT") == [newest]
    assert _rows(web, "?strategy=trend&symbol=MSFT") == []
    assert _rows(web, "?outcome=filled") == []


def test_a_day_is_that_of_new_york(web: TestClient, records: Records) -> None:
    records.signal("no_signal", at=datetime(2026, 3, 19, 2, 0, tzinfo=UTC))

    assert len(_rows(web, "?day=2026-03-18")) == 1


def test_only_the_newest_day_refreshes_itself(web: TestClient, records: Records) -> None:
    records.signal("no_signal")
    records.signal("no_signal", at=NEXT_DAY)

    assert "every 15s" in web.get(ADDRESS).text
    assert "every 15s" in web.get(f"{ADDRESS}?day={NEXT_DAY.date()}").text
    assert "every 15s" not in web.get(f"{ADDRESS}?day={DAY.date()}").text
    part = web.get(f"/parts{ADDRESS}?strategy=trend")
    assert part.status_code == 200
    assert "<html" not in part.text


def test_fifty_rows_a_page_newest_first(web: TestClient, records: Records) -> None:
    for number in range(51):
        records.signal("no_signal", at=DAY + timedelta(seconds=number), symbol=f"S{number}")

    first = _rows(web)

    assert len(first) == 50
    assert "S50" in first[0]
    [last] = _rows(web, "?page=2")
    assert "No change in S0" in last
    assert len(_rows(web, "?page=999")) == 1
    assert "Older rows" in web.get(ADDRESS).text


@pytest.mark.parametrize(
    "query",
    [
        "day=yesterday",
        "day=2026-13-01",
        "strategy=Trend;drop",
        "symbol=aapl'",
        "outcome=everything",
        "page=0",
        "page=-1",
        "page=1e3",
        "page=9999999",
    ],
)
def test_wrong_values_in_the_address_are_refused(web: TestClient, query: str) -> None:
    assert web.get(f"{ADDRESS}?{query}").status_code == 400


def test_the_empty_values_of_the_form_are_no_filter(web: TestClient, records: Records) -> None:
    records.signal("no_signal")

    assert len(_rows(web, "?day=&strategy=&symbol=&outcome=")) == 1


@pytest.mark.parametrize("key", ["s99", "x1", "s", "s1;2", "o1"])
def test_details_of_an_unknown_row(web: TestClient, records: Records, key: str) -> None:
    records.signal("no_signal")

    assert web.get(f"{ADDRESS}/{key}").status_code == 404


def test_an_unknown_account_has_no_page(web: TestClient) -> None:
    assert web.get("/trading/dry_run/signals").status_code == 404


def test_the_page_of_the_account_links_to_it(web: TestClient) -> None:
    assert f'href="{ADDRESS}"' in web.get("/trading/paper").text


def test_no_full_account_number_from_ibkr(web: TestClient, records: Records) -> None:
    order = records.order(status="REJECTED", rebalance="r1", error=(201, "Account DU1234567 may not trade this"))
    records.signal("submitted", signal=signal_of(), order_id=order, rebalance_id="r1")

    for text in (_rows(web)[0], _details(web)):
        assert "DU1234567" not in text
        assert "DU\u2026567" in text


def test_hostile_text_is_shown_as_text(web: TestClient, records: Records) -> None:
    bad = "<script>alert(1)</script>"
    records.signal("failed", reason=bad)
    write_log(records.account.log_file, log_record(DAY, f"trend {bad}", "ERROR"))

    page = web.get(ADDRESS).text
    details = web.get(re.findall(r'data-signal="([^"]+)"', page)[0]).text

    for text in (page, details):
        assert bad not in text
        assert "&lt;script&gt;" in text
    assert "Error" in _text(details)


def test_the_details_hold_the_lines_around_the_signal_and_its_fill(web: TestClient, records: Records) -> None:
    entry = _entry_with_bracket(records)
    filled = DAY + timedelta(minutes=25)
    records.fill(entry, 100, 98.5, at=filled)
    write_log(
        records.account.log_file,
        log_record(DAY, "trend decided"),
        log_record(DAY + timedelta(minutes=15), "AAPL between"),
        log_record(filled, "AAPL filled", "WARNING"),
    )

    details = _details(web)

    assert "trend decided" in details
    assert "Warning AAPL filled" in details
    assert "between" not in details


def test_a_database_of_an_older_version(web: TestClient, account: Account) -> None:
    account.audit_db.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(account.audit_db)) as connection, connection:
        connection.execute(
            "CREATE TABLE strategy_signals (id INTEGER PRIMARY KEY, recorded_at TEXT, strategy_name TEXT, "
            "symbol TEXT, outcome TEXT, order_id INTEGER)"
        )
        connection.execute(
            "CREATE TABLE order_audit (id INTEGER PRIMARY KEY, order_id INTEGER, strategy_name TEXT, symbol TEXT, "
            "action TEXT, quantity REAL, status TEXT, created_at TEXT)"
        )
        connection.execute(
            "INSERT INTO strategy_signals VALUES (1, ?, 'trend', 'AAPL', 'submitted', 1)", (DAY.isoformat(),)
        )
        connection.execute(
            "INSERT INTO order_audit VALUES (1, 1, 'trend', 'AAPL', 'BUY', 10, 'FILLED', ?)", (DAY.isoformat(),)
        )

    [row] = _rows(web)

    assert "Buy 10 AAPL" in row
    assert "Filled 10" in row
    assert "Buy 10 AAPL" in _details(web)


def test_a_damaged_database_is_named_and_rows_that_cannot_be_read_counted(web: TestClient, records: Records) -> None:
    records.signal("no_signal")
    sql(records.account.audit_db, "INSERT INTO strategy_signals (recorded_at, strategy_name, strategy_type, outcome) "
        "VALUES ('never', 'trend', 'single_symbol', 'failed')")  # fmt: skip
    records.account.state_db.write_bytes(b"not a database" * 100)

    response = web.get(ADDRESS)

    assert response.status_code == 200
    assert "live_state.sqlite cannot be read" in response.text
    assert "1 rows of audit.sqlite cannot be read" in response.text
    assert len(_rows(web)) == 1
