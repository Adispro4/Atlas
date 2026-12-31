"""What the Settings page of an account and its dialog show (R31, R32, R55, R65, R66, R99, R103).

It reads and words. Whether something may be saved is decided by ``PortfolioFile.save()``,
``TradingProcess.not_paused()`` and ``check_account()``. The page only shows their answers early.
The dialog and the saving turn the form into a portfolio by the one function ``proposal()``.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from src.core.alerts import ALWAYS_SENT, TITLES
from src.core.errors import ConfigurationError
from src.core.portfolio import LIMITS, PortfolioEntry, parse_portfolio
from src.core.releases import ReleaseError, ReleaseStore, why_no_entries
from src.dashboard.account_view import Entry, account_page, blocked_reason, number, stored_entry
from src.dashboard.actions import ActionRefused
from src.dashboard.formatting import money, percent
from src.dashboard.money_view import read_positions, read_rate
from src.dashboard.overview_view import loss_distances
from src.dashboard.performance import read_equity, read_session
from src.dashboard.portfolio_change import compare
from src.dashboard.risk_view import risk_page
from src.dashboard.settings import check_account
from src.dashboard.store import read_holdings


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path

    from src.core.config import SystemConfig
    from src.core.portfolio import Portfolio
    from src.dashboard.own_db import ConfigChange
    from src.dashboard.portfolio_change import PortfolioChange
    from src.dashboard.portfolio_file import PortfolioFile, PortfolioView
    from src.dashboard.rendering import Dashboard
    from src.dashboard.settings import Account
    from src.dashboard.trading_process import ProcessView


__all__: list[str] = [
    "History",
    "LockState",
    "Proposal",
    "Review",
    "SettingsForm",
    "checked",
    "history",
    "lock_state",
    "proposal",
    "review",
    "settings_form",
    "undone",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}

_HISTORY = 20
_ORDER_WORDS = (
    "If money or a limit is enough for only some of the orders of a morning, the strategies further up get it first."
)
_UNKNOWN = "Not known"


@dataclass(frozen=True)
class _Limit:
    """One setting of ``risk`` that the file may hold, in the words of the page."""

    name: str
    label: str
    kind: Literal["money", "percent", "count"]
    group: str
    words: str
    unit: str = "%"
    """For money the unit is the currency of the account."""
    may_be_empty: bool = False


_SPECS: tuple[_Limit, ...] = (
    _Limit(
        "initial_equity",
        "Equity to start with",
        "money",
        "Loss",
        "Atlas counts the account from this amount, plus what it has won and lost since.",
    ),
    _Limit(
        "daily_loss_limit",
        "Daily loss limit",
        "money",
        "Loss",
        "Nothing opens for the rest of the day after a loss of this amount.",
    ),
    _Limit(
        "kill_switch_max_drawdown_pct",
        "Kill switch level",
        "percent",
        "Loss",
        "All positions are closed at this fall from the highest value.",
    ),
    _Limit("max_position_size", "Largest position", "money", "Size", "The largest amount in one position."),
    _Limit("per_strategy_max_notional", "Largest amount of one order", "money", "Size", "No order is larger."),
    _Limit(
        "per_strategy_max_contracts",
        "Most shares in one order",
        "count",
        "Size",
        "No order has more shares.",
        unit="shares",
    ),
    _Limit(
        "concentration_limit_pct",
        "Most in one symbol",
        "percent",
        "Size",
        "All strategies together may hold at most this share of the equity in one symbol.",
        unit="% of the equity",
    ),
    _Limit(
        "max_currency_exposure_pct",
        "Limit for each foreign currency",
        "percent",
        "Size",
        "At most this share of the equity may depend on one foreign currency. Leave it empty for no limit.",
        unit="% of the equity",
        may_be_empty=True,
    ),
    _Limit(
        "entry_collar_pct",
        "Worst price before the open",
        "percent",
        "Price",
        "An order sent before the market opens may pay at most this much more than the last close. After a change, "
        "releases open nothing until they are checked again.",
        unit="% from the last close",
    ),
)
_BY_NAME: dict[str, _Limit] = {spec.name: spec for spec in _SPECS}
if set(_BY_NAME) != set(LIMITS):
    msg = "every limit needs words"
    raise RuntimeError(msg)


# ── Words and numbers ────────────────────────────────────────────────────

# A comma or a space counts only as a separator of thousands, and one kind of it in one number.
_NUMBER = re.compile(r"-?(?:[1-9][0-9]{0,2}([, ])[0-9]{3}(?:\1[0-9]{3})*|[0-9]+)(?:\.[0-9]+)?|-?\.[0-9]+")
_MAX_LENGTH = 24


def _number(text: str, label: str, *, percent_field: bool) -> Decimal:
    """What was typed into the field *label*. Raises ``ActionRefused`` if it is ambiguous or no number."""
    found = " ".join(text.split())
    if percent_field:
        found = found.removesuffix("%").rstrip()
    if len(found) > _MAX_LENGTH or not _NUMBER.fullmatch(found) or (percent_field and "," in found):
        example = "7.5" if percent_field else "78,000 or 78000"
        msg = f"{label}: this is not a clear number. Write it like {example}, with a point for decimals."
        raise ActionRefused(msg)
    return Decimal(found.replace(",", "").replace(" ", ""))


def _text(value: float | None) -> str:
    """A value of the file in a field."""
    return "" if value is None else number(value)


def _percent_text(share: float) -> str:
    """A share of one as a number of percent, without rounding."""
    return number(Decimal(str(share)) * 100)


def _limit_words(spec: _Limit, value: float | None, base: str) -> str:
    if value is None:
        return "no limit"
    if spec.kind == "money":
        return money(Decimal(str(value)), base)
    if spec.kind == "count":
        return f"{number(value)} shares"
    return f"{number(value)}%"


def _rule_words(entry: PortfolioEntry) -> str:
    if entry.drift_action == "alert":
        return "only tells you"
    if entry.pause_at_fall_pct is None:
        return "acts by itself"
    return f"acts by itself and pauses at a fall of {number(entry.pause_at_fall_pct)}%"


def _listed(names: Sequence[str]) -> str:
    if len(names) < 2:  # noqa: PLR2004 - one needs no joining word
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _titles(events: Iterable[str]) -> str:
    return _listed([title for event, title in TITLES.items() if event in set(events)])


def _start_changes(old: PortfolioEntry, new: PortfolioEntry) -> list[str]:
    """What changed in how a live strategy starts, so that no change of it goes unsaid."""
    words = []
    if old.full_weight_release != new.full_weight_release:
        if new.full_weight_release is None:
            words.append("it trades its full weight now, and would start with a smaller size again")
        else:
            words.append(f"the full weight is confirmed for release {new.full_weight_release}")
    for what, before, after in (
        ("share of the weight at the start", old.start_share, new.start_share),
        ("matching trades until the full weight", old.matching_trades, new.matching_trades),
    ):
        if before != after:
            shown = ["as in the config" if value is None else f"{value:g}" for value in (before, after)]
            words.append(f"{what} {shown[0]} before, {shown[1]} after")
    return words


# ── Reading ──────────────────────────────────────────────────────────────


def checked(config_path: Path, portfolio: Portfolio | None = None) -> SystemConfig:
    """``check_account()``, with a refusal in words in place of setting names."""
    try:
        return check_account(config_path, portfolio)
    except ConfigurationError as exc:
        text = str(exc).partition(" is not valid. ")[2] or str(exc)
        for name, spec in _BY_NAME.items():
            text = text.replace(f"risk.{name}", spec.label).replace(name, spec.label)
        msg = f"Atlas would not start with these settings, so they cannot be saved. {text}"
        raise ActionRefused(msg) from exc


def _file_of(dashboard: Dashboard, mode: str) -> PortfolioFile:
    file = dashboard.portfolios.get(mode)
    if file is None:
        msg = "This account has no portfolio file, so the dashboard cannot change its settings."
        raise ActionRefused(msg)
    return file


def _read(file: PortfolioFile) -> PortfolioView:
    try:
        return file.read()
    except ConfigurationError as exc:
        msg = f"The portfolio file cannot be read. {exc}"
        raise ActionRefused(msg) from exc


def _muted_elsewhere(before: Portfolio, config: SystemConfig) -> bool:
    """Whether the config file says which alerts are off, so that the portfolio file must not."""
    return before.muted_events is None and "muted_events" in config.notifications.model_fields_set


def _states(dashboard: Dashboard, mode: str, view: ProcessView, names: Iterable[str]) -> dict[str, str]:
    """The state of each strategy: as Atlas says it, else as it was last recorded."""
    if view.live is not None:
        live = {status.name: status.state for status in view.live.strategies}
        return {name: live.get(name, "not_started") for name in names}
    holdings = read_holdings(dashboard.trading[mode].account)
    return {name: stored_entry(holdings, name).state for name in names}


# ── The form ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WeightRow:
    name: str
    weight: str
    automatic: bool
    fall: str
    state_words: str
    note: str | None
    locked: bool
    traded: str | None = None
    """In the live account: what it trades while it has not its full weight (R81)."""


@dataclass(frozen=True)
class LimitField:
    name: str
    label: str
    unit: str
    value: str
    words: str
    source: str | None
    """Where the value that counts stands, if not in the portfolio file."""
    fixed: bool
    """It stands in the config file, which the dashboard does not write."""
    used: tuple[str, ...]


@dataclass(frozen=True)
class AlertSwitch:
    event: str
    title: str
    on: bool
    always: bool


@dataclass(frozen=True)
class SettingsForm:
    """The part with the fields. ``problem`` says why there are none."""

    account: Account
    problem: str | None = None
    stamp: str = ""
    rows: list[WeightRow] = field(default_factory=list)
    total: str = ""
    left: str = ""
    groups: list[tuple[str, list[LimitField]]] = field(default_factory=list)
    alerts: list[AlertSwitch] = field(default_factory=list)
    alerts_note: str | None = None
    locked: tuple[str, ...] = ()
    """Strategies that must be paused before their fields and the limits can be changed."""


def settings_form(dashboard: Dashboard, mode: str) -> SettingsForm:
    process = dashboard.trading[mode]
    account = process.account
    file = dashboard.portfolios.get(mode)
    if file is None:
        words = (
            f"The settings of this account stand in its config file {account.config_path}. "
            "The dashboard does not write that file, so there is nothing to change here."
        )
        return SettingsForm(account, problem=words)
    try:
        view = _read(file)
        config = checked(account.config_path)
    except ActionRefused as exc:
        return SettingsForm(account, problem=str(exc))
    portfolio = view.portfolio
    names = list(portfolio.strategies)
    locked = process.not_paused(names)
    states = _states(dashboard, mode, process.look(), names)
    rows = []
    for name, entry in portfolio.strategies.items():
        note = None
        if states[name] in ("isolated", "disabled", "refused"):
            note = "It opens nothing in this state, so it does not have to be paused."
        rows.append(
            WeightRow(
                name,
                _percent_text(entry.weight),
                entry.drift_action == "automatic",
                _text(entry.pause_at_fall_pct),
                Entry(name, states[name]).state_words,
                note,
                name in locked,
                _start_words(process.account, config, name),
            )
        )
    total = sum((Decimal(str(entry.weight)) for entry in portfolio.strategies.values()), Decimal(0))
    muted = set(config.notifications.muted_events)
    alerts = [
        AlertSwitch(event, title, event in ALWAYS_SENT or event not in muted, event in ALWAYS_SENT)
        for event, title in TITLES.items()
    ]
    alerts_note = None
    if _muted_elsewhere(portfolio, config):
        alerts_note = "Which alerts are off stands in the config file of this account. Change it there."
    return SettingsForm(
        account=account,
        stamp=view.stamp,
        rows=rows,
        total=f"{number(total * 100)}%",
        left=f"{number((1 - total) * 100)}%",
        groups=_limit_groups(dashboard, mode, portfolio, config),
        alerts=alerts,
        alerts_note=alerts_note,
        locked=tuple(locked),
    )


def _start_words(account: Account, config: SystemConfig, name: str) -> str | None:
    """What a live release trades now, if that is less than its weight."""
    if account.mode != "live":
        return None
    try:
        release = ReleaseStore.for_mode(account.releases_db, account.mode).get(name)
    except (ReleaseError, OSError, sqlite3.Error) as exc:
        logger.warning("The release %s cannot be read: %s", name, exc, extra=_DOMAIN)
        return None
    traded = config.traded_weight(name, release.release_id)
    weight = config.capital.strategy_weights.get(name)
    if traded is None or weight is None or traded >= weight:
        return None
    return f"At its start size it trades {percent(traded)} now."


def _limit_groups(
    dashboard: Dashboard, mode: str, portfolio: Portfolio, config: SystemConfig
) -> list[tuple[str, list[LimitField]]]:
    base = config.risk.base_currency
    used = _used_now(dashboard, mode, config)
    groups: dict[str, list[LimitField]] = {}
    for spec in _SPECS:
        value = getattr(config.risk, spec.name)
        source, fixed = None, False
        if spec.name not in portfolio.risk:
            if spec.name in config.risk.model_fields_set:
                source, fixed = "It stands in the config file of this account. Change it there.", True
            else:
                source = "Nobody has set it, so the value that Atlas has built in counts."
        groups.setdefault(spec.group, []).append(
            LimitField(
                spec.name,
                spec.label,
                base if spec.kind == "money" else spec.unit,
                _text(value),
                spec.words,
                source,
                fixed,
                used[spec.name],
            )
        )
    return list(groups.items())


def _used_now(dashboard: Dashboard, mode: str, config: SystemConfig) -> dict[str, tuple[str, ...]]:
    """How much of each limit is used, with the figures of the Risk page."""
    process = dashboard.trading[mode]
    view = process.look()
    risk = risk_page(process.account, view, dashboard.setting("currency", "GBP"))
    base = config.risk.base_currency
    per_order = ("It counts for each order by itself, so nothing of it is used up.",)
    used: dict[str, tuple[str, ...]] = dict.fromkeys(LIMITS, per_order)
    equity = read_equity(process.account, base).portfolio
    worth = None if equity is None else equity.newest.capital
    counted = _UNKNOWN if worth is None else money(worth, base)
    used["initial_equity"] = (f"Atlas counts the account at {counted} now.",)
    daily, kill = (row.used for row in risk.limits[:2])
    used["daily_loss_limit"] = (f"Used: {daily}.",)
    used["kill_switch_max_drawdown_pct"] = (f"Fallen so far: {kill}.",)
    symbols = [f"{row.title}: {row.used}." for row in risk.limits[2:] if row.title.startswith("Share of ")]
    currencies = [f"{row.title}: {row.used}." for row in risk.limits[2:] if not row.title.startswith("Share of ")]
    used["concentration_limit_pct"] = tuple(symbols)
    used["max_currency_exposure_pct"] = tuple(currencies)
    used["max_position_size"] = (_largest_position(dashboard, mode, base),)
    return used


def _largest_position(dashboard: Dashboard, mode: str, base: str) -> str:
    process = dashboard.trading[mode]
    positions = read_positions(process.account, process.look())
    if positions.held is None:
        return f"The largest position is not known. {positions.note}".strip()
    if not positions.held:
        return "Nothing is held."
    rate = read_rate(process.account)
    values = [(rate.convert(abs(held.value), held.currency, base), held.symbol) for held in positions.held]
    known = [(value, symbol) for value, symbol in values if value is not None]
    if len(known) < len(values):
        return "The largest position is not known, because no exchange rate is recorded."
    value, symbol = max(known)
    return f"The largest position now is {symbol} with {money(value, base)}."


# ── The state above the form ─────────────────────────────────────────────


@dataclass(frozen=True)
class LockState:
    """What is refreshed while the page is open: who is in the way, and whether a restart waits."""

    account: Account
    stamp: str
    locked: dict[str, str]
    stopped: bool
    silent: str | None
    """Why nothing can be paused, although strategies are in the way."""
    changes: list[str]
    apply_blocked: str | None


def lock_state(dashboard: Dashboard, mode: str) -> LockState | None:
    """``None`` if there is no portfolio file that can be read. The form says why."""
    process = dashboard.trading[mode]
    file = dashboard.portfolios.get(mode)
    if file is None:
        return None
    try:
        view = _read(file)
    except ActionRefused:
        return None
    locked = process.not_paused(view.portfolio.strategies)
    trading = process.look()
    silent = blocked_reason(trading) if locked else None
    account = account_page(dashboard, mode)
    return LockState(
        account=process.account,
        stamp=view.stamp,
        locked=locked,
        stopped=trading.running is False,
        silent=silent,
        changes=account.changes,
        apply_blocked=account.apply_blocked,
    )


# ── From the form to a portfolio ─────────────────────────────────────────


@dataclass(frozen=True)
class Proposal:
    """The file as it is, and as it would be with what was typed."""

    file: PortfolioFile
    stamp: str
    before: Portfolio
    after: Portfolio
    config_before: SystemConfig
    config_after: SystemConfig


def proposal(dashboard: Dashboard, mode: str, items: Sequence[tuple[str, str]]) -> Proposal:
    """The current file plus the form. A field that the form does not send stays as it is.

    Raises ``ActionRefused`` if the file changed since the page was loaded, a field
    cannot be read, or ``live.py`` would not start with the result.
    """
    file = _file_of(dashboard, mode)
    view = _read(file)
    form = dict(items)
    if form.get("stamp") != view.stamp:
        msg = "The portfolio file has changed since this page was loaded. Load the page again."
        raise ActionRefused(msg)
    before = view.portfolio
    config = checked(dashboard.trading[mode].account.config_path)

    order = [value for key, value in items if key == "order"] or list(before.strategies)
    if sorted(order) != sorted(before.strategies):
        msg = "The list of strategies has changed. Load the page again."
        raise ActionRefused(msg)
    strategies = {name: _entry(name, before.strategies[name], form) for name in order}
    total = sum((Decimal(str(entry.weight)) for entry in strategies.values()), Decimal(0))
    if total > 1:
        msg = f"The weights add up to {number(total * 100)}%. Together they can be at most 100%."
        raise ActionRefused(msg)

    risk = dict(before.risk)
    for spec in _SPECS:
        text = form.get(f"limit-{spec.name}")
        if text is None:
            continue
        current = getattr(config.risk, spec.name)
        value = _limit_value(spec, text)
        same = value is None and current is None
        if value is not None and current is not None:
            same = value == Decimal(str(current))
        if not same:
            risk[spec.name] = None if value is None else _plain_number(value)

    muted = before.muted_events
    if "alerts" in form and not _muted_elsewhere(before, config):
        on = {value for key, value in items if key == "send"}
        off = [event for event in TITLES if event not in ALWAYS_SENT and event not in on]
        if set(off) != set(config.notifications.muted_events) - ALWAYS_SENT:
            muted = list(off)

    after = before.model_copy(update={"strategies": strategies, "risk": risk, "muted_events": muted})
    path = dashboard.trading[mode].account.config_path
    return Proposal(file, view.stamp, before, after, config, checked(path, after))


def _entry(name: str, before: PortfolioEntry, form: Mapping[str, str]) -> PortfolioEntry:
    weight = before.weight
    text = form.get(f"weight-{name}")
    if text is not None:
        value = _number(text, f"Weight of {name}", percent_field=True)
        if not 0 < value <= 100:  # noqa: PLR2004 - percent
            msg = f"The weight of {name} must be more than 0% and at most 100%."
            raise ActionRefused(msg)
        weight = float(value / 100)

    chosen = form.get(f"drift-{name}", before.drift_action)
    action: Literal["alert", "automatic"]
    if chosen == "alert":
        action = "alert"
    elif chosen == "automatic":
        action = "automatic"
    else:
        msg = f"Choose for {name} whether Atlas only tells you, or also acts by itself."
        raise ActionRefused(msg)

    fall = before.pause_at_fall_pct
    text = form.get(f"fall-{name}")
    if text is not None:
        fall = None
        if text.strip():
            value = _number(text, f"Fall at which {name} pauses", percent_field=True)
            if not 0 < value < 100:  # noqa: PLR2004 - percent
                msg = f"The fall at which {name} pauses must be more than 0% and less than 100%."
                raise ActionRefused(msg)
            fall = float(value)
    if fall is not None and action != "automatic":
        msg = f"A fall at which {name} pauses counts only if Atlas acts by itself. Choose that, or empty the field."
        raise ActionRefused(msg)

    if (weight, action, fall) == (before.weight, before.drift_action, before.pause_at_fall_pct):
        return before
    # The rest of the entry, such as how it starts in the live account, stays as it is.
    changed = {"weight": weight, "drift_action": action, "pause_at_fall_pct": fall}
    return PortfolioEntry.model_validate(before.model_dump() | changed)


def _limit_value(spec: _Limit, text: str) -> Decimal | None:
    if not text.strip():
        if spec.may_be_empty:
            return None
        msg = f"{spec.label}: the field is empty. Write a number."
        raise ActionRefused(msg)
    value = _number(text, spec.label, percent_field=spec.kind == "percent")
    if spec.kind == "count" and value != value.to_integral_value():
        msg = f"{spec.label}: this must be a whole number."
        raise ActionRefused(msg)
    return value


def _plain_number(value: Decimal) -> int | float:
    """A whole number as an integer, so that the file says 78000 and not 78000.0."""
    return int(value) if value == value.to_integral_value() else float(value)


def undone(dashboard: Dashboard, mode: str) -> Proposal:
    """The version before the last change, as a proposal. Raises ``ActionRefused`` if it cannot be undone."""
    file = _file_of(dashboard, mode)
    view = _read(file)
    _last, before = file.before_last_change()
    path = dashboard.trading[mode].account.config_path
    return Proposal(file, view.stamp, view.portfolio, before, checked(path), checked(path, before))


# ── The dialog ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Review:
    """What a dialog says about a change before it is saved."""

    lines: list[str]
    blocked: list[str] = field(default_factory=list)
    """Why it cannot be saved now."""
    larger_loss: bool = False
    link: str | None = None
    """The trading page, where releases are checked again."""


def review(dashboard: Dashboard, mode: str, asked: Proposal) -> Review:
    """What saving ``asked.after`` in place of ``asked.before`` does."""
    change = compare(asked.before, asked.after)
    if not change.anything:
        return Review(["Nothing was changed."], blocked=["There is nothing to save."])
    process = dashboard.trading[mode]
    trading = process.not_paused(change.affected)
    view = process.look()
    lines = _change_lines(change, asked)
    if change.affected:
        lines.append(f"This concerns {_listed(change.affected)}.")
    else:
        lines.append("No strategy has to be paused for this.")
    lines += _lower_weights(dashboard, mode, change, asked)
    if change.larger_losses:
        lines += _larger_loss(dashboard, mode, change, asked)
    releases = _releases_blocked(dashboard, mode, change, asked)
    lines += releases
    if view.running is False and change.affected:
        lines += _start_paused(dashboard, mode, change.affected)
    lines.append("It counts from the next start of Atlas.")
    blocked = [f"{name}: {why}." for name, why in trading.items()]
    return Review(
        lines,
        blocked=blocked,
        larger_loss=bool(change.larger_losses),
        link=f"/trading/{mode}" if releases else None,
    )


def _change_lines(change: PortfolioChange, asked: Proposal) -> list[str]:
    lines = []
    for name, (old, new) in change.entries.items():
        if old.weight != new.weight:
            lines.append(f"Weight of {name}: {_percent_text(old.weight)}% before, {_percent_text(new.weight)}% after.")
        if _rule_words(old) != _rule_words(new):
            lines.append(f"Drift check of {name}: {_rule_words(old)} before, {_rule_words(new)} after.")
        lines += [f"Size at the start of {name}: {words}." for words in _start_changes(old, new)]
    if change.entries:
        total = sum((Decimal(str(e.weight)) for e in asked.after.strategies.values()), Decimal(0))
        lines.append(f"The weights then add up to {number(total * 100)}%, which leaves {number((1 - total) * 100)}%.")
    base = asked.config_after.risk.base_currency
    for name in change.limits:
        spec = _BY_NAME[name]
        old_words = _limit_words(spec, getattr(asked.config_before.risk, name), base)
        new_words = _limit_words(spec, getattr(asked.config_after.risk, name), base)
        lines.append(f"{spec.label}: {old_words} before, {new_words} after.")
    if change.reordered:
        before, after = (", ".join(p.strategies) for p in (asked.before, asked.after))
        lines.append(f"Order of the strategies: {before} before, {after} after. {_ORDER_WORDS}")
    if change.muted:
        old_off, new_off = (set(c.notifications.muted_events) for c in (asked.config_before, asked.config_after))
        if new_off - old_off:
            lines.append(f"Alerts that are no longer sent: {_titles(new_off - old_off)}.")
        if old_off - new_off:
            lines.append(f"Alerts that are sent again: {_titles(old_off - new_off)}.")
    return lines


def _lower_weights(dashboard: Dashboard, mode: str, change: PortfolioChange, asked: Proposal) -> list[str]:
    """For each lower weight, whether what the strategy holds is more than it allows (R65)."""
    lower = {name: new.weight for name, (old, new) in change.entries.items() if new.weight < old.weight}
    if not lower:
        return []
    process = dashboard.trading[mode]
    account = process.account
    base = asked.config_after.risk.base_currency
    positions = read_positions(account, process.look())
    rate = read_rate(account)
    series = read_equity(account, base).portfolio
    equity = None if series is None else series.newest.capital
    if equity is not None:
        started = (asked.config_before.risk.initial_equity, asked.config_after.risk.initial_equity)
        equity += Decimal(str(started[1])) - Decimal(str(started[0]))
    lines = ["A lower weight does not sell anything."]
    for name, weight in lower.items():
        lines.append(_holding_words(name, weight, positions.held, positions.note, rate, base, equity))
    return lines


def _holding_words(name: str, weight: float, held: Any, note: str, rate: Any, base: str, equity: Decimal | None) -> str:
    unknown = f"Whether {name} holds more than its new weight allows is not known"
    if held is None:
        return f"{unknown}, because its positions are not known. {note}".strip()
    mine = [position for position in held if position.strategy == name]
    if not mine:
        return f"{name} holds nothing now."
    values = [rate.convert(abs(position.value), position.currency, base) for position in mine]
    if any(value is None for value in values):
        return f"{unknown}, because no exchange rate is recorded."
    if equity is None:
        return f"{unknown}, because the equity is not recorded."
    total = sum(values, Decimal(0))
    allowed = equity * Decimal(str(weight))
    cost = ""
    if any(not position.newest_price for position in mine):
        cost = " No newer price is known, so the price paid counts."
    if total > allowed:
        return (
            f"{name} holds {money(total, base)}, which is more than the {money(allowed, base)} that the new weight "
            f"allows. Nothing is sold, and no entry follows until the position is smaller.{cost}"
        )
    return f"{name} holds {money(total, base)}. The new weight allows {money(allowed, base)}.{cost}"


def _larger_loss(dashboard: Dashboard, mode: str, change: PortfolioChange, asked: Proposal) -> list[str]:
    """The old and the new amount of each loss limit that is loosened (R32)."""
    process = dashboard.trading[mode]
    account = process.account
    base = asked.config_after.risk.base_currency
    book = read_equity(account, base)
    session = read_session(account)
    current = process.look().live is not None
    old, new = (
        loss_distances(account, book, config.risk, session, current=current)
        for config in (asked.config_before, asked.config_after)
    )
    lines = ["This allows a larger loss than before."]
    if "daily_loss_limit" in change.larger_losses:
        before, after = (Decimal(str(c.risk.daily_loss_limit)) for c in (asked.config_before, asked.config_after))
        lines.append(f"In one day: {money(before, base)} before, {money(after, base)} after.")
        lines.append("If the daily loss limit was already reached today, the new limit does not lift that halt.")
    if "kill_switch_max_drawdown_pct" in change.larger_losses:
        amounts = [
            "an amount that is not known yet" if found[1].limit is None else money(found[1].limit, base)
            for found in (old, new)
        ]
        lines.append(f"From the highest value to the kill switch: {amounts[0]} before, {amounts[1]} after.")
    return lines


def _releases_blocked(dashboard: Dashboard, mode: str, change: PortfolioChange, asked: Proposal) -> list[str]:
    """Releases that may open positions now and not with the new 2% limit, until they are checked again (R55)."""
    if "entry_collar_pct" not in change.limits:
        return []
    store = ReleaseStore.for_mode(dashboard.trading[mode].account.releases_db, mode)
    lines, found = [], []
    for name in asked.after.strategies:
        try:
            release = store.get(name)
            if why_no_entries(store, release, asked.config_before) is None:
                reason = why_no_entries(store, release, asked.config_after)
                if reason is not None:
                    found.append(name)
        except (ReleaseError, OSError, sqlite3.Error) as exc:
            logger.warning("The release %s cannot be checked: %s", name, exc, extra=_DOMAIN)
            lines.append(f"Whether {name} may open positions afterwards is not known. {exc}")
    if found:
        lines.append(
            f"{_listed(found)} will open no new positions until checked again with the new price limit. "
            "Stop-loss, target and closing rule go on. After saving, press Recheck on the trading page."
        )
    return lines


def _start_paused(dashboard: Dashboard, mode: str, names: Sequence[str]) -> list[str]:
    """Which strategies the next start of a stopped Atlas pauses."""
    holdings = read_holdings(dashboard.trading[mode].account)
    if holdings.problems:
        return ["Atlas is stopped. Which strategies it pauses at its next start is not known."]
    active = [name for name in names if stored_entry(holdings, name).state == "active"]
    if not active:
        return ["Atlas is stopped. No active strategy is concerned, so none is paused at the next start."]
    return [
        f"Atlas is stopped. At its next start it pauses {_listed(active)}, because the settings changed while "
        "it was not paused."
    ]


# ── Earlier changes ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class Earlier:
    at: str
    who: str
    lines: list[str]


@dataclass(frozen=True)
class History:
    account: Account
    entries: list[Earlier]
    can_undo: bool
    """The newest change can be taken back."""
    note: str | None


def history(dashboard: Dashboard, mode: str) -> History | None:
    """The newest changes of the file, or ``None`` if the account has none."""
    account = dashboard.trading[mode].account
    file = dashboard.portfolios.get(mode)
    if file is None or file.path is None:
        return None  # the account keeps its settings elsewhere
    try:
        changes = dashboard.database.config_changes(file.path, limit=_HISTORY)
    except sqlite3.Error as exc:
        logger.warning("The changes cannot be read: %s", exc, extra=_DOMAIN)
        return History(account, [], False, "The earlier changes cannot be read.")
    entries = [Earlier(change.at, change.who, _what(change, file.path)) for change in changes]
    can_undo, note = False, None
    if entries:
        try:
            file.before_last_change()
            can_undo = True
        except ActionRefused as exc:
            note = str(exc)
    return History(account, entries, can_undo, note)


def _what(change: ConfigChange, path: Path) -> list[str]:
    """One change in the words of the page. The stored sentence if a version cannot be read."""
    try:
        before, after = (parse_portfolio(text, path) for text in (change.before, change.after))
    except ConfigurationError:
        return [change.what]
    found = compare(before, after)
    lines = [
        f"{name} was added with a weight of {_percent_text(after.strategies[name].weight)}%." for name in found.added
    ]
    lines += [f"{name} was taken out." for name in found.removed]
    for name, (old, new) in found.entries.items():
        if old.weight != new.weight:
            lines.append(f"Weight of {name}: from {_percent_text(old.weight)}% to {_percent_text(new.weight)}%.")
        if _rule_words(old) != _rule_words(new):
            lines.append(f"Drift check of {name}: from {_rule_words(old)} to {_rule_words(new)}.")
        lines += [f"Size at the start of {name}: {words}." for words in _start_changes(old, new)]
    for name, (old_value, new_value) in found.limits.items():
        spec = _BY_NAME[name]
        words = [
            "no limit" if value is None else f"{value:,}" if isinstance(value, int | float) else str(value)
            for value in (old_value, new_value)
        ]
        unit = "%" if spec.kind == "percent" else ""
        words = [w if w == "no limit" else f"{w.removesuffix('.0')}{unit}" for w in words]
        lines.append(f"{spec.label}: from {words[0]} to {words[1]}.")
    if found.reordered:
        lines.append("Another order of the strategies.")
    if found.muted:
        off = set(after.muted_events or ())
        lines.append(f"Alerts that are off now: {_titles(off) or 'none'}.")
    return lines or [change.what]
