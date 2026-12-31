"""What the Drift pages show: each strategy beside its backtest, and whether the strategies differ (R51, R96, R102).

It only reads. The curve of a strategy is that of the daily returns which the
drift check measured, so that page and check agree. What a backtest makes likely
is drawn from the unseen days in its release, with the draws of
``src/core/resampling.py``. A fall is a positive share: 0.1 is one of 10%.
"""

from __future__ import annotations

import math
import statistics
import threading
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from src.core.backtest_results import BacktestStore
from src.core.const import ORPHAN_STRATEGY_NAME
from src.core.performance import closings, falls_of, running_sharpe, strung_curve, weekdays_without_row
from src.core.releases import ReleaseError, ReleaseStore
from src.core.resampling import LEAST_DAYS, likely_figures, likely_range, likely_year
from src.core.return_comparison import LEAST_SHARED, compare_returns
from src.dashboard import activity, drift_data
from src.dashboard.account_view import portfolio_of
from src.dashboard.backtest_shared import day_words
from src.dashboard.formatting import MINUS, NONE, percent


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import datetime

    from src.core.drift import Expected
    from src.core.releases import Release
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account


__all__: list[str] = [
    "DriftCache",
    "drift_list",
    "drift_names_of",
    "drift_strategy",
    "series_of",
    "values_table",
]

LEAST_TRADING_DAYS = 20
"""Below this a figure of trading says nothing."""
LEAST_TRADES = 10
RECENT_SESSIONS = 60
TRADE_SESSIONS = 63
TOGETHER_DAYS = 60
"""From so many shared days of trading on, the grids also show what trading says."""
_LONGEST_WINDOW = timedelta(days=100)
"""As in the drift check: 63 sessions with their weekends and holidays."""
_YEAR_SESSIONS = 252
_USUAL_SHARE = 0.5
_ALIKE = 0.70
"""Above this, two strategies are marked."""
_DAYS_PER_PAGE = 50
_MOST_KEPT = 200
_TOLERANCE = 1e-9

_LEVELS = {0: "As expected.", 1: "Look at it when you can.", 2: "Look at it soon."}
_ANSWERS = {
    "keep": "Keep trading",
    "pause": "Pause it",
    "change": "Change the strategy",
    "replaced": "Replaced by a newer prompt or release",
}
_NO_DAYS = "Not enough days"
_NO_TRADES = "Not enough trades"
_UNKNOWN = "Not known"


class DriftCache:
    """What was drawn from the days of a release, which takes a moment."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kept: dict[tuple[object, ...], Any] = {}

    def get(self, key: tuple[object, ...], make: Callable[[], Any]) -> Any:
        """The value of *key*, made once. One draw runs at a time, so that memory stays small."""
        with self._lock:
            if key not in self._kept:
                if len(self._kept) >= _MOST_KEPT:
                    del self._kept[next(iter(self._kept))]
                self._kept[key] = make()
            return self._kept[key]


@dataclass(frozen=True)
class Found:
    """A strategy of an account with what its release and the drift check say."""

    name: str
    release: Release | None
    release_problem: str | None
    rows: tuple[drift_data.DriftRow, ...]
    prompts: tuple[drift_data.Prompt, ...]
    problem: str | None

    @property
    def measured(self) -> list[drift_data.DriftRow]:
        """The checks that have a return."""
        return [row for row in self.rows if row.daily_return is not None]

    @property
    def returns(self) -> list[float]:
        return [row.daily_return for row in self.rows if row.daily_return is not None]

    @property
    def expected(self) -> Expected | None:
        return None if self.release is None else self.release.expected


@dataclass(frozen=True)
class ListRow:
    name: str
    address: str
    level: str
    needs_look: bool
    fall: str
    limits: str
    days: str
    prompt: str
    prompt_day: str
    answer: str
    waiting: bool
    order: tuple[int, str]


@dataclass(frozen=True)
class GridCell:
    text: str
    note: str = ""
    trading: str = ""
    mark: str = ""


@dataclass(frozen=True)
class Grid:
    names: list[str]
    rows: list[tuple[str, list[GridCell]]]


@dataclass(frozen=True)
class DriftList:
    account: Account
    rows: list[ListRow]
    correlation: Grid | None
    overlap: Grid | None
    grid_note: str | None
    """Why there is no grid, or which strategies are left out of it."""
    left_out: list[str]
    problems: list[str]


@dataclass(frozen=True)
class Cell:
    value: str
    note: str = ""
    mark: str = ""


@dataclass(frozen=True)
class HistoryLine:
    raised_at: datetime
    day: str
    level: str
    reason: str
    done: str
    answer: str
    answered_at: datetime | None
    note: str
    earlier_release: bool


@dataclass(frozen=True)
class DriftStrategy:
    account: Account
    name: str
    released: str | None
    release_problem: str | None
    status: list[str]
    waiting: bool
    curve_notes: list[str]
    has_curve: bool
    has_range: bool
    columns: list[str]
    table: list[tuple[str, list[Cell]]]
    table_notes: list[str]
    prompts: list[HistoryLine]
    sizes: list[tuple[datetime, str, str]]
    problems: list[str]


# ── Which strategies ─────────────────────────────────────────────────────


def drift_names_of(dashboard: Dashboard, mode: str) -> list[str]:
    """The strategies of the portfolio, and those that a database of the account knows."""
    account = dashboard.trading[mode].account
    portfolio, _ = portfolio_of(dashboard, mode)
    names = set() if portfolio is None else set(portfolio.portfolio.strategies)
    names |= activity.known_names(account) | drift_data.drift_names(account)
    names.discard(ORPHAN_STRATEGY_NAME)
    return sorted(names)


def _found(account: Account, store: ReleaseStore, name: str) -> Found:
    release: Release | None = None
    release_problem: str | None = None
    try:
        release = store.get(name)
    except (ReleaseError, OSError) as exc:
        text = str(exc)
        release_problem = f"{text[:1].upper()}{text[1:]}."
    rows: list[drift_data.DriftRow] = []
    prompts: list[drift_data.Prompt] = []
    problem = None
    try:
        prompts = drift_data.read_prompts(account, name)
        if release is not None:
            rows = drift_data.read_drift_rows(account, name, release.release_id)
    except activity.UNREADABLE as exc:
        problem = f"{account.state_db.name} cannot be read: {exc}"
    return Found(name, release, release_problem, tuple(rows), tuple(prompts), problem)


# ── The list of all strategies ───────────────────────────────────────────


def drift_list(dashboard: Dashboard, mode: str, cache: DriftCache) -> DriftList:
    account = dashboard.trading[mode].account
    store = ReleaseStore.for_mode(account.releases_db, account.mode)
    found = [_found(account, store, name) for name in drift_names_of(dashboard, mode)]
    rows = sorted((_list_row(mode, item) for item in found), key=lambda row: row.order)
    problems = [item.problem for item in found if item.problem]
    correlation, overlap, note, left_out, grid_problems = _grids(dashboard, account, found, cache)
    return DriftList(account, rows, correlation, overlap, note, left_out, list(dict.fromkeys(problems + grid_problems)))


def _level_words(found: Found) -> tuple[str, int]:
    """The state of the check in words, and the level, -1 if nothing is judged."""
    if found.problem and not found.rows:
        return _UNKNOWN, -1
    if reason := _not_judged(found):
        return reason, -1
    level = found.rows[-1].level
    return _LEVELS.get(level, _LEVELS[2]), level


def _not_judged(found: Found) -> str | None:
    """Why the check says nothing about this strategy, or ``None`` if it does."""
    if found.release is None:
        reason = "No release is in use, so nothing is measured."
    elif found.expected is None:
        reason = "Not measured: its release says nothing about what to expect. Promote it again."
    elif len(found.expected.returns) < LEAST_DAYS:
        reason = (
            f"Not measured: its release has fewer than {LEAST_DAYS} days to compare with. "
            "Test it over a longer period and promote it again."
        )
    elif not found.rows:
        reason = "Not measured yet."
    elif not found.measured:
        reason = "The measuring has started. No day is measured yet."
    else:
        return None
    return reason


def _limits_words(row: drift_data.DriftRow | None) -> str:
    if row is None or row.look_limit is None or row.act_limit is None:
        return "None yet"
    return f"Look at {percent(row.look_limit)}, soon at {percent(row.act_limit)}"


def _list_row(mode: str, found: Found) -> ListRow:
    words, level = _level_words(found)
    latest = found.rows[-1] if found.rows else None
    prompt = found.prompts[0] if found.prompts else None
    waiting = any(item.answer is None for item in found.prompts)
    needs_look = waiting or level >= 1
    days = len(found.returns)
    return ListRow(
        name=found.name,
        address=f"/trading/{mode}/drift/{quote(found.name, safe='')}",
        level=words,
        needs_look=needs_look,
        fall=percent(latest.fall) if latest is not None and found.measured else "Not measured",
        limits=_limits_words(latest),
        days=str(days) if found.release is not None else "Not known",
        prompt=prompt.reason if prompt else "None so far",
        prompt_day="" if prompt is None else day_words(prompt.day),
        answer="" if prompt is None else _answer_words(prompt),
        waiting=prompt is not None and prompt.answer is None,
        order=(0 if waiting else 1 if needs_look else 2, found.name) if level < 2 else (-1, found.name),  # noqa: PLR2004
    )


def _answer_words(prompt: drift_data.Prompt) -> str:
    if prompt.answer is None:
        return "Waits for your answer"
    words = _ANSWERS.get(prompt.answer, prompt.answer)
    return f"{words}. Your note: {prompt.note}" if prompt.note else words


# ── Whether the strategies differ ────────────────────────────────────────


@dataclass(frozen=True)
class _Member:
    name: str
    days: Mapping[date, float]
    markets: frozenset[str]
    usual_fall: float
    traded: Mapping[date, float]


def _grids(
    dashboard: Dashboard, account: Account, found: Sequence[Found], cache: DriftCache
) -> tuple[Grid | None, Grid | None, str | None, list[str], list[str]]:
    execution = dashboard.settings.research.execution
    members: list[_Member] = []
    left_out: list[str] = []
    problems: list[str] = []
    for item in found:
        release = item.release
        if release is None:
            left_out.append(f"{item.name}: no release is in use.")
            continue
        if release.expected is None:
            left_out.append(f"{item.name}: its release holds no days of its backtest. Promote it again.")
            continue
        if len(release.expected.returns) < LEAST_DAYS:
            left_out.append(f"{item.name}: its release has fewer than {LEAST_DAYS} days of its backtest.")
            continue
        try:
            days = cache.get(
                ("days", account.releases_db, release.release_id),
                partial(drift_data.unseen_days_by_date, account.releases_db, release),
            )
            year = cache.get(
                ("year", account.releases_db, release.release_id), partial(likely_year, release.expected.returns)
            )
        except (*activity.UNREADABLE, KeyError) as exc:
            problems.append(f"The backtest of {item.name} cannot be read: {exc}")
            continue
        if days is None or year is None:
            left_out.append(f"{item.name}: the dates of the days of its backtest are not found in research.")
            continue
        members.append(
            _Member(
                item.name,
                days,
                frozenset(execution.market_of(symbol).name for symbol in release.form.symbols),
                year.fall_reached_by(_USUAL_SHARE),
                {row.day: row.daily_return for row in item.rows if row.daily_return is not None},
            )
        )
    if len(members) < 2:  # noqa: PLR2004 - a comparison needs two
        note = "A comparison needs at least two strategies with a release and the days of their backtest."
        return None, None, note, left_out, problems
    names = [member.name for member in members]
    correlation = Grid(
        names,
        [(one.name, [_correlation_cell(one, other) for other in members]) for one in members],
    )
    overlap = Grid(
        names,
        [(one.name, [_overlap_cell(one, other) for other in members]) for one in members],
    )
    return correlation, overlap, None, left_out, problems


def _number(value: float) -> str:
    text = f"{abs(value):.2f}"
    return f"{MINUS}{text}" if value < 0 and text != "0.00" else text


def _correlation_cell(one: _Member, other: _Member) -> GridCell:
    if one.name == other.name:
        return GridCell(NONE, "Itself")
    same = one.markets == other.markets
    compared = compare_returns(one.days, other.days, same_markets=same)
    if compared.correlation is not None:
        text, note = _number(compared.correlation), f"{compared.count} shared {compared.unit}"
    elif compared.state == "no_variation":
        text, note = "No figure", "One of them never moved"
    else:
        text, note = f"Not enough {compared.unit}", f"{compared.count} shared, {LEAST_SHARED} needed"
    values = [compared.correlation]
    trading = ""
    if len(one.traded.keys() & other.traded.keys()) >= TOGETHER_DAYS:
        live = compare_returns(one.traded, other.traded, same_markets=same)
        values.append(live.correlation)
        if live.correlation is not None:
            trading = f"In trading: {_number(live.correlation)}"
        elif live.state == "no_variation":
            trading = "In trading: one never moved"
        else:
            trading = f"In trading: not enough {live.unit}"
    alike = any(value is not None and value > _ALIKE for value in values)
    return GridCell(text, note, trading, "Very alike" if alike else "")


def _deep_days(returns: Mapping[date, float], usual_fall: float) -> set[date]:
    """The days on which the curve was more than half of its usual fall below its highest value."""
    days = sorted(returns)
    falls = falls_of(strung_curve([returns[day] for day in days]))
    return {day for day, fall in zip(days, falls, strict=True) if fall is not None and -fall > usual_fall / 2}


def _overlap(
    one: Mapping[date, float], other: Mapping[date, float], falls: tuple[float, float]
) -> tuple[int, int] | None:
    """The shared days on which both were deep, and all shared days. ``None`` below 20 of them."""
    shared = one.keys() & other.keys()
    if len(shared) < LEAST_SHARED:
        return None
    both = _deep_days(one, falls[0]) & _deep_days(other, falls[1]) & shared
    return len(both), len(shared)


def _overlap_cell(one: _Member, other: _Member) -> GridCell:
    if one.name == other.name:
        return GridCell(NONE, "Itself")
    falls = (one.usual_fall, other.usual_fall)
    counted = _overlap(one.days, other.days, falls)
    if counted is None:
        text, note = "Not enough days", f"{len(one.days.keys() & other.days.keys())} shared, {LEAST_SHARED} needed"
        share = 0.0
    else:
        share = counted[0] / counted[1]
        text, note = percent(share), f"{counted[0]} of {counted[1]} days"
    trading = ""
    live_share = 0.0
    if len(one.traded.keys() & other.traded.keys()) >= TOGETHER_DAYS:
        live = _overlap(one.traded, other.traded, falls)
        assert live is not None  # 60 shared days are more than 20
        live_share = live[0] / live[1]
        trading = f"In trading: {percent(live_share)}"
    return GridCell(text, note, trading, "Often together" if max(share, live_share) > _ALIKE else "")


# ── One strategy ─────────────────────────────────────────────────────────


def drift_strategy(dashboard: Dashboard, mode: str, name: str, cache: DriftCache) -> DriftStrategy:
    account = dashboard.trading[mode].account
    found = _found(account, ReleaseStore.for_mode(account.releases_db, account.mode), name)
    problems = [found.problem] if found.problem else []
    sizes: list[drift_data.SizeChange] = []
    try:
        sizes = drift_data.read_size_changes(account, name)
    except activity.UNREADABLE as exc:
        problems.append(f"{account.state_db.name} cannot be read: {exc}")
    columns, table, table_notes, table_problems = _table(dashboard, account, found, cache)
    problems += table_problems
    release = found.release
    return DriftStrategy(
        account=account,
        name=name,
        released=None if release is None else _created_words(release),
        release_problem=found.release_problem,
        status=_status(found),
        waiting=any(item.answer is None for item in found.prompts),
        curve_notes=_curve_notes(found),
        has_curve=bool(found.measured),
        has_range=_has_range(found),
        columns=columns,
        table=table,
        table_notes=table_notes,
        prompts=[
            HistoryLine(
                raised_at=item.raised_at,
                day=day_words(item.day),
                level=_LEVELS.get(item.level, _LEVELS[2]),
                reason=item.reason,
                done=item.done or "Nothing",
                answer=_ANSWERS.get(item.answer, item.answer) if item.answer else "Waits for your answer",
                answered_at=item.answered_at,
                note=item.note or "",
                earlier_release=release is None or item.release_id != release.release_id,
            )
            for item in found.prompts
        ],
        sizes=[
            (
                change.at,
                "New positions get their full size"
                if change.factor >= 1
                else "New positions get half their size"
                if change.factor == 0.5  # noqa: PLR2004 - the share that the check uses
                else f"New positions get {percent(change.factor)} of their size",
                change.reason,
            )
            for change in sizes
        ],
        problems=list(dict.fromkeys(problems)),
    )


def _created_words(release: Release) -> str:
    try:
        return day_words(date.fromisoformat(release.created_at[:10]))
    except ValueError:
        return "an unknown day"


def _status(found: Found) -> list[str]:
    words, _level = _level_words(found)
    lines = [words]
    if not found.measured:
        return lines
    latest = found.rows[-1]
    lines.append(f"Last checked for {day_words(latest.day)}.")
    lines.append(f"It is {percent(latest.fall)} below its highest point.")
    if latest.look_limit is not None and latest.act_limit is not None:
        lines.append(
            f"A fall of {percent(latest.look_limit)} asks for a look, "
            f"one of {percent(latest.act_limit)} for a look soon."
        )
    lines.append(f"Days traded and measured: {len(found.returns)}.")
    return lines


def _has_range(found: Found) -> bool:
    return bool(found.measured) and found.expected is not None and len(found.expected.returns) >= LEAST_DAYS


def _curve_notes(found: Found) -> list[str]:
    if found.release is None:
        return ["No release is in use, so there is no curve to compare."]
    if not found.measured:
        return ["No day of this release is measured yet, so there is no curve."]
    notes = [
        "The line is what the drift check measured after each close, as if every position had its full size.",
        f"It starts with the close of {day_words(found.rows[0].day)}, when the measuring of this release began.",
    ]
    if sum(row.begins for row in found.rows) > 1:
        notes.append(
            "The measuring started again later, after a pause by the check. The time of the pause is not in the line."
        )
    if missing := weekdays_without_row([row.day for row in found.rows]):
        notes.append(
            f"Weekdays without a check of their own: {missing}, holidays included. The next check covers them too."
        )
    if found.expected is None:
        notes.append("Its release says nothing about what to expect, so there is no range. Promote it again.")
    elif len(found.expected.returns) < LEAST_DAYS:
        notes.append(f"Its release has fewer than {LEAST_DAYS} days of its backtest, so there is no range.")
    else:
        notes.append(
            "The range comes from 10,000 curves that are drawn at random from the days of its backtest "
            "that were not used to develop it. At each day, 5 of 100 curves are below the band, "
            "5 of 100 are above it, and half are below the dashed line."
        )
    return notes


# ── The table ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Trading:
    """One column of trading."""

    returns: list[float]
    rows: list[drift_data.DriftRow]


def _largest_fall(returns: Sequence[float]) -> float:
    return max((-fall for fall in falls_of(strung_curve(returns)) if fall is not None), default=0.0)


def _yearly(returns: Sequence[float]) -> float:
    total = math.prod(1.0 + value for value in returns)
    return float(total ** (_YEAR_SESSIONS / len(returns))) - 1


def _marked(
    value: float, between: tuple[float, float] | None, words: Callable[[float], str], above: str, below: str
) -> Cell:
    if between is None:
        return Cell(words(value))
    low, high = between
    mark = above if value > high + _TOLERANCE else below if value < low - _TOLERANCE else ""
    return Cell(words(value), f"Likely: {words(low)} to {words(high)}", mark)


def _figure_cells(
    returns: Sequence[float], expected: Expected | None, cache_key: tuple[object, ...], cache: DriftCache
) -> list[Cell]:
    """Return a year, Sharpe ratio and largest fall of one column of trading, with their ranges."""
    days = len(returns)
    if days < LEAST_TRADING_DAYS:
        return [Cell(_NO_DAYS, f"{days} of {LEAST_TRADING_DAYS} needed")] * 3
    drawn = None
    if expected is not None and len(expected.returns) >= LEAST_DAYS:
        drawn = cache.get((*cache_key, days), partial(likely_figures, expected.returns, days))
    sharpe = running_sharpe(returns)
    return [
        _marked(_yearly(returns), drawn and drawn.yearly_return, percent, "Above the range", "Below the range"),
        Cell("No figure", "The days are all alike")
        if sharpe is None
        else _marked(sharpe, drawn and drawn.sharpe, _number, "Above the range", "Below the range"),
        _marked(
            _largest_fall(returns), drawn and drawn.largest_fall, percent, "Larger than usual", "Smaller than usual"
        ),
    ]


def _backtest_cells(expected: Expected | None) -> list[Cell]:
    if expected is None:
        return [Cell(_UNKNOWN)] * 3
    days = len(expected.returns)
    if days < LEAST_TRADING_DAYS:
        return [Cell(_NO_DAYS)] * 3
    sharpe = running_sharpe(expected.returns)
    return [
        Cell(percent(_yearly(expected.returns)), f"Over {days} days"),
        Cell("No figure") if sharpe is None else Cell(_number(sharpe)),
        Cell(percent(_largest_fall(expected.returns))),
    ]


def _trade_cells(moves: Sequence[float]) -> list[Cell]:
    """Share of winners, average winner and average loser, from the moves of the price in favour of each trade."""
    if len(moves) < LEAST_TRADES:
        return [Cell(_NO_TRADES, f"{len(moves)} of {LEAST_TRADES} needed")] * 3
    winners = [move for move in moves if move > 0]
    losers = [move for move in moves if move <= 0]
    note = f"Of {len(moves)} closed trades"
    return [
        Cell(percent(len(winners) / len(moves)), note),
        Cell(percent(statistics.fmean(winners)) if winners else "No winner"),
        Cell(percent(statistics.fmean(losers)) if losers else "No loser"),
    ]


def _move(entry: float, exit_price: float, long: bool) -> float:
    change = exit_price / entry - 1
    return change if long else -change


def _backtest_moves(account: Account, release: Release) -> list[float] | None:
    """The moves of the trades of the run behind the release that closed on unseen days. ``None`` without the run."""
    store = BacktestStore(account.releases_db)
    if not store.strategies(release.run_id):
        return None
    moves = []
    for trade in store.trades(release.run_id):
        if trade["strategy"] != release.form.strategy:
            continue
        if release.unseen_from is not None and str(trade["exit_day"]) < release.unseen_from:
            continue
        entry = float(trade["entry_price"])
        if entry <= 0:
            continue
        moves.append(_move(entry, float(trade["exit_price"]), trade["side"] != "short"))
    return moves


def _closing_count_cell(
    column: _Trading, closed: set[tuple[str, date]], expected: Expected | None, *, average: bool
) -> Cell:
    """Closings in 63 sessions: of the last 63, or with *average* the mean over all of the column."""
    rows = column.rows
    if len(rows) < TRADE_SESSIONS:
        return Cell(_NO_DAYS, f"{len(rows)} of {TRADE_SESSIONS} needed")
    window = rows if average else rows[-TRADE_SESSIONS:]
    count = sum(window[0].day <= day <= window[-1].day for _, day in closed)
    value = count * TRADE_SESSIONS / len(window)
    words = f"{value:.1f} on average" if average else str(count)
    between = None if expected is None else expected.closings
    if between is None:
        return Cell(words)
    note = f"Backtest: {between[0]} to {between[1]}"
    # As the drift check judges it: only if it could open in full size on all days, without a long gap.
    judged = all(row.could_open for row in window) and (average or window[-1].day - window[0].day <= _LONGEST_WINDOW)
    if not judged:
        return Cell(words, f"{note}. Not judged, as it could not always open in full size")
    low, high = between
    mark = "Above the range" if value > high else "Below the range" if value < low else ""
    return Cell(words, note, mark)


def _slippage_cell(costs: Sequence[float]) -> Cell:
    if len(costs) < LEAST_TRADES:
        return Cell(_NO_TRADES, f"{len(costs)} of {LEAST_TRADES} orders needed")
    return Cell(percent(statistics.fmean(costs) / 10_000), f"Of {len(costs)} orders, at the open or by a stop")


def _table(
    dashboard: Dashboard, account: Account, found: Found, cache: DriftCache
) -> tuple[list[str], list[tuple[str, list[Cell]]], list[str], list[str]]:
    release, expected = found.release, found.expected
    if release is None:
        return [], [], ["No release is in use, so there is nothing to compare."], []
    execution = dashboard.settings.research.execution
    problems: list[str] = []
    measured = found.measured
    whole = _Trading(found.returns, measured)
    recent = _Trading(found.returns[-RECENT_SESSIONS:], measured[-RECENT_SESSIONS:])
    key = ("figures", account.releases_db, release.release_id)
    figures = [
        _backtest_cells(expected),
        _figure_cells(whole.returns, expected, key, cache),
        _figure_cells(recent.returns, expected, key, cache),
    ]

    closed: set[tuple[str, date]] = set()
    moves: list[list[float] | None] = [None, None, None]
    costs: list[list[float]] = [[], []]
    try:
        moves[0] = _backtest_moves(account, release)
    except (*activity.UNREADABLE, KeyError) as exc:
        problems.append(f"The trades of the backtest cannot be read: {exc}")
    try:
        closed = {
            (symbol, at.astimezone(execution.market_of(symbol).zone).date())
            for symbol, at in drift_data.read_closing_fills(account, found.name, release.release_id)
        }
        orders = drift_data.read_costs(account, found.name, release.release_id)

        def day_of(symbol: str, moment: datetime) -> date:
            return moment.astimezone(execution.market_of(symbol).zone).date()

        currency = dashboard.setting("currency", "GBP")
        done = closings(activity.read_fills(account, found.name, currency, day_of))
        for place, column in enumerate((whole, recent)):
            rows = column.rows
            own = [line for line in done if rows and rows[0].day <= line.closed <= rows[-1].day]
            moves[place + 1] = [
                _move(float(line.entry_price), float(line.exit_price), line.long)
                for line in own
                if line.entry_price > 0
            ]
            costs[place] = [cost for day, cost in orders if rows and rows[0].day <= day <= rows[-1].day]
    except activity.UNREADABLE as exc:
        problems.append(f"{account.state_db.name} cannot be read: {exc}")

    trades = [[Cell(_UNKNOWN)] * 3 if item is None else _trade_cells(item) for item in moves]
    if moves[0] is None and not problems:
        trades[0] = [Cell(_UNKNOWN, "The run of its backtest is not stored")] * 3
    between = None if expected is None else expected.closings
    counts = [
        Cell(_UNKNOWN, "The release does not say") if between is None else Cell(f"{between[0]} to {between[1]}"),
        _closing_count_cell(whole, closed, expected, average=True),
        _closing_count_cell(whole, closed, expected, average=False),
    ]
    slippage = [
        Cell(_UNKNOWN) if expected is None else Cell(percent(expected.slippage_bps / 10_000), "Assumed"),
        _slippage_cell(costs[0]),
        _slippage_cell(costs[1]),
    ]
    labels = ("Return a year", "Sharpe ratio", "Largest fall")
    table = [(label, [column[index] for column in figures]) for index, label in enumerate(labels)]
    table.append(("Closed trades in 63 sessions", counts))
    for index, label in enumerate(("Share of winners", "Average winner", "Average loser")):
        table.append((label, [column[index] for column in trades]))
    table.append(("Slippage of a fill", slippage))

    unseen = "" if release.unseen_from is None else " that closed on those days"
    notes = [
        f"The backtest column uses the days that were not used to develop the strategy, and the trades{unseen} "
        "of the backtest behind the release.",
        "The likely values are those of 90 of 100 stretches of the same length, drawn at random from those days. "
        "A value outside is marked. Where there is nothing to draw them from, no value is marked.",
        "A winner is a trade whose price moved in its favour. Average winner and loser are that move of the price, "
        "before commissions.",
        "Closed trades count a symbol once a day. The last column counts them over the last 63 sessions.",
    ]
    if len(measured) < RECENT_SESSIONS:
        notes.append(f"It has traded fewer than {RECENT_SESSIONS} sessions, so both columns of trading are alike.")
    columns = ["Its backtest", "Since it began to trade", f"Last {RECENT_SESSIONS} sessions"]
    return columns, table, notes, problems


# ── The curve and its values ─────────────────────────────────────────────


def series_of(dashboard: Dashboard, mode: str, name: str, cache: DriftCache) -> dict[str, object]:
    """The curve and the range by day, in percent since the start. The start is the first day, at 0."""
    account = dashboard.trading[mode].account
    found = _found(account, ReleaseStore.for_mode(account.releases_db, account.mode), name)
    empty: dict[str, object] = {"days": [], "strategy": [], "low": None, "middle": None, "high": None}
    if found.release is None or not found.measured:
        return empty
    curve = strung_curve(found.returns)
    days = [found.rows[0].day, *(row.day for row in found.measured)]
    result: dict[str, object] = {
        "days": [day.isoformat() for day in days],
        "strategy": [0.0, *(round((value - 1) * 100, 6) for value in curve if value is not None)],
        "low": None,
        "middle": None,
        "high": None,
    }
    expected = found.expected
    if expected is None or len(expected.returns) < LEAST_DAYS:
        return result
    sessions = len(found.returns)
    # A draw of a year serves every shorter time, so it is made once in the first year.
    drawn_for = max(sessions, _YEAR_SESSIONS)
    drawn = cache.get(
        ("range", account.releases_db, found.release.release_id, drawn_for),
        partial(likely_range, expected.returns, drawn_for),
    )
    for part in ("low", "middle", "high"):
        result[part] = [0.0, *(round(float(value) * 100, 6) for value in getattr(drawn, part)[:sessions])]
    return result


def values_table(
    dashboard: Dashboard, mode: str, name: str, page: int, cache: DriftCache
) -> tuple[list[str], list[list[str]], int, int]:
    """The values of the chart, the newest day first."""
    data: Any = series_of(dashboard, mode, name, cache)
    parts = [("The strategy", data["strategy"])]
    if data["low"] is not None:
        parts += [("5 of 100 are below", data["low"]), ("Half are below", data["middle"])]
        parts.append(("95 of 100 are below", data["high"]))
    rows = [
        [day_words(date.fromisoformat(day)), *(percent(values[index] / 100) for _, values in parts)]
        for index, day in enumerate(data["days"])
    ]
    rows.reverse()
    pages = max(1, math.ceil(len(rows) / _DAYS_PER_PAGE))
    number = min(max(page, 1), pages)
    part = rows[(number - 1) * _DAYS_PER_PAGE : number * _DAYS_PER_PAGE]
    return ["Day", *(label for label, _ in parts)], part, number, pages
