"""Releases: the exact form of a tested strategy, and the only thing that may trade.

``research.py promote`` writes a release, ``live.py`` reads it. A release keeps
the text of the strategy, so editing the file changes nothing that trades. The
code of Atlas that the strategy depends on, and the settings that decide its
trades, are kept as a hash and as values. If they differ from those of today,
the strategy opens nothing until ``research.py recheck`` has shown that its
backtest still gives the same result.

A release goes to paper first. ``research.py go-live`` puts the same release into
use in the live account. Each account has its own release under a name.
"""

from __future__ import annotations

import ast
import hashlib
import json
import platform
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from src.core.const import WORKING_ORDER_STATUSES
from src.core.drift import Expected


if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from src.core.config import ExecutionConfig, SystemConfig


__all__: list[str] = [
    "Release",
    "ReleaseError",
    "ReleaseStore",
    "TestedForm",
    "brackets_of",
    "changes_since",
    "open_read_only",
    "same_group",
    "settings_today",
    "shared_code_hash",
    "trade_settings",
    "what_is_open",
    "why_no_entries",
]

_ROOT = Path(__file__).resolve().parents[2]
_STRATEGY_FILES = "src/strategy/implementations/"
_DECIDING_MODULES = (
    "src.core.bar_checks",
    "src.core.currency",
    "src.core.order_rules",
    "src.core.rebalance",
    "src.strategy.base",
    "src.strategy.base_universe",
    "src.strategy.decision",
    "src.strategy.parameters",
    "src.strategy.universe_rules",
)
"""Atlas code that decides the trades of every strategy. What it imports from Atlas counts as well."""

_LIBRARIES = ("numpy", "pandas")
_TIMEOUT_SECONDS = 5.0

_TABLES = """
CREATE TABLE IF NOT EXISTS strategy_releases (
    release_id TEXT PRIMARY KEY, name TEXT NOT NULL, level TEXT NOT NULL, form TEXT NOT NULL,
    fingerprint TEXT NOT NULL, primary_exchange TEXT NOT NULL, run_id TEXT NOT NULL, stages TEXT NOT NULL,
    combinations_tried INTEGER NOT NULL, unseen_from TEXT, note TEXT, created_at TEXT NOT NULL,
    retired_at TEXT, retired_reason TEXT, expected TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_strategy_releases_active ON strategy_releases (name) WHERE retired_at IS NULL;
CREATE TABLE IF NOT EXISTS release_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, release_id TEXT NOT NULL, checked_at TEXT NOT NULL,
    code_hash TEXT NOT NULL, settings TEXT NOT NULL, identical INTEGER NOT NULL, difference TEXT
);
CREATE TABLE IF NOT EXISTS live_releases (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, release_id TEXT NOT NULL, stages TEXT NOT NULL,
    note TEXT, created_at TEXT NOT NULL, retired_at TEXT, retired_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_live_releases_active ON live_releases (name) WHERE retired_at IS NULL;
"""
"""``strategy_releases`` holds each release, and which one is in use on paper. ``live_releases`` says which one the live
account uses. So a new version can be on paper while the one before still trades live."""

Level = Literal["paper", "live"]


class ReleaseError(Exception):
    """A release is missing, damaged or may not be used in this way."""


@dataclass(frozen=True)
class TestedForm:
    """Everything that decides what a strategy trades, apart from its capital and the risk limits."""

    __test__ = False  # not a test class, although its name begins like one

    strategy: str
    kind: Literal["single", "universe"]
    source: str
    parameters: Mapping[str, Any]
    symbols: Sequence[str]
    extra_symbols: Sequence[str]
    schedule: str
    settings: Mapping[str, Any]
    """Values of the configuration by name, see ``trade_settings()``."""
    brackets: Mapping[str, Any] | None
    """Of a universe strategy, if the configuration gave them."""
    code_hash: str
    """See ``shared_code_hash()``."""

    def to_json(self) -> str:
        """The same text for the same form."""
        return _json({item.name: getattr(self, item.name) for item in fields(self)})

    @classmethod
    def from_json(cls, text: str) -> TestedForm:
        """The form that ``to_json()`` wrote."""
        return cls(**json.loads(text))

    @property
    def fingerprint(self) -> str:
        """One value for the whole form."""
        return hashlib.sha256(self.to_json().encode()).hexdigest()


@dataclass(frozen=True)
class Release:
    """A tested form with the name under which it trades."""

    release_id: str
    name: str
    """Strategy name in weights, ledger, orders and records."""
    form: TestedForm
    run_id: str
    """The backtest behind it."""
    primary_exchange: str = ""
    level: Level = "paper"
    """The kind of account that it was read for."""
    stages: Sequence[Mapping[str, Any]] = field(default_factory=list)
    """What was checked at promotion, with the values reached and the marks that applied."""
    combinations_tried: int = 1
    unseen_from: str | None = None
    """First day that was not looked at while the strategy was developed."""
    note: str | None = None
    created_at: str = ""
    expected: Expected | None = None
    """What the drift check compares it with. A release from before that check has none."""


class ReleaseStore:
    """The releases in use on paper or in the live account, in the research database. Reading creates nothing."""

    def __init__(self, database: Path, level: Level = "paper") -> None:
        self._database = database
        self.level: Level = level

    @classmethod
    def of(cls, config: SystemConfig) -> ReleaseStore:
        """The releases of the account of *config*. A dry run uses those on paper."""
        return cls.for_mode(Path(config.storage.strategy_registry_db), config.ibkr.trading_mode)

    @classmethod
    def for_mode(cls, database: Path, mode: str) -> ReleaseStore:
        """The releases of an account with this trading mode."""
        return cls(database, "live" if mode == "live" else "paper")

    def add(self, release: Release) -> None:
        """Save a new release for paper. One in use under the same name is retired in the same step."""
        if self.level != "paper" or release.level != "paper":
            msg = "a new release goes to paper first"
            raise ReleaseError(msg)
        now = datetime.now(UTC).isoformat()
        self._database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection:
            connection.executescript(_TABLES)
            if not _has_expected(connection):
                connection.execute("ALTER TABLE strategy_releases ADD COLUMN expected TEXT")
            with connection:
                connection.execute(
                    "UPDATE strategy_releases SET retired_at = ?, retired_reason = ? "
                    "WHERE name = ? AND retired_at IS NULL",
                    (now, f"replaced by {release.release_id}", release.name),
                )
                connection.execute(
                    "INSERT INTO strategy_releases (release_id, name, level, form, fingerprint, primary_exchange, "
                    "run_id, stages, combinations_tried, unseen_from, note, created_at, expected) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        release.release_id,
                        release.name,
                        release.level,
                        release.form.to_json(),
                        release.form.fingerprint,
                        release.primary_exchange,
                        release.run_id,
                        _json(list(release.stages)),
                        release.combinations_tried,
                        release.unseen_from,
                        release.note,
                        release.created_at or now,
                        release.expected.to_json() if release.expected is not None else None,
                    ),
                )

    def go_live(self, release: Release, stages: Sequence[Mapping[str, Any]], note: str | None) -> None:
        """Put a *release* of paper into use in the live account, instead of the one there under its name.

        *stages* are what was checked for it. ``src/backtest/live_promotion.py`` decides whether it may.
        """
        now = datetime.now(UTC).isoformat()
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection:
            connection.executescript(_TABLES)
            with connection:
                connection.execute(
                    "UPDATE live_releases SET retired_at = ?, retired_reason = ? WHERE name = ? AND retired_at IS NULL",
                    (now, f"replaced by {release.release_id}", release.name),
                )
                connection.execute(
                    "INSERT INTO live_releases (name, release_id, stages, note, created_at) VALUES (?, ?, ?, ?, ?)",
                    (release.name, release.release_id, _json(list(stages)), note, now),
                )

    def names(self) -> list[str]:
        """Names of the releases in use."""
        rows = self._read(f"SELECT name FROM {self._in_use} WHERE retired_at IS NULL ORDER BY name")  # noqa: S608
        return [name for (name,) in rows]

    @property
    def _in_use(self) -> str:
        """The table that says which release is in use."""
        return "live_releases" if self.level == "live" else "strategy_releases"

    def get(self, name: str) -> Release:
        """The release in use under *name*. Raises ``ReleaseError`` if there is none, or if it was changed."""
        live = self.level == "live"
        rows = self._read(
            # Of a live release, the last checks, the note and the day are those of its step to live.
            "SELECT r.release_id, r.name, r.form, r.run_id, r.primary_exchange, ?, l.stages, r.combinations_tried, "
            "r.unseen_from, l.note, l.created_at, r.fingerprint FROM strategy_releases r "
            "JOIN live_releases l ON l.release_id = r.release_id AND l.name = r.name "
            "WHERE l.name = ? AND l.retired_at IS NULL"
            if live
            else "SELECT release_id, name, form, run_id, primary_exchange, level, stages, combinations_tried, "
            "unseen_from, note, created_at, fingerprint FROM strategy_releases "
            "WHERE name = ? AND retired_at IS NULL",
            *(["live"] if live else []),
            name,
        )
        if not rows:
            raise ReleaseError(self._why_none(name))
        *values, fingerprint = rows[0]
        try:
            values[2], values[6] = TestedForm.from_json(values[2]), json.loads(values[6])
            release = Release(*values, expected=self._expected(values[0]))
            intact = release.form.fingerprint == fingerprint
        except (KeyError, TypeError, ValueError):
            intact = False
        if not intact:
            msg = f"release {rows[0][0]} of {name} was changed after its promotion. Promote the strategy again"
            raise ReleaseError(msg)
        return release

    def _why_none(self, name: str) -> str:
        if self.level == "live":
            if name in self.names():
                return f"the live release {name} is not among the releases any more. Promote it again"
            if name in ReleaseStore(self._database).names():
                return f"release {name} is for paper trading only. Promote it to live first"
        return f"there is no release {name}. Test the strategy, then promote it with `research.py promote`"

    def _expected(self, release_id: str) -> Expected | None:
        with closing(open_read_only(self._database)) as connection:
            if not _has_expected(connection):
                return None
        [(text,)] = self._read("SELECT expected FROM strategy_releases WHERE release_id = ?", release_id)
        return None if text is None else Expected.from_json(text)

    def retire(self, name: str, reason: str) -> None:
        """Take the release out of use. It stays in the database."""
        release = self.get_id(name)
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute(
                f"UPDATE {self._in_use} SET retired_at = ?, retired_reason = ? "  # noqa: S608
                "WHERE release_id = ? AND retired_at IS NULL",
                (datetime.now(UTC).isoformat(), reason, release),
            )

    def get_id(self, name: str) -> str:
        """ID of the release in use, also if the release is damaged."""
        rows = self._read(
            f"SELECT release_id FROM {self._in_use} WHERE name = ? AND retired_at IS NULL",  # noqa: S608
            name,
        )
        if not rows:
            msg = f"there is no {'live ' if self.level == 'live' else ''}release {name}"
            raise ReleaseError(msg)
        return str(rows[0][0])

    def since(self, name: str) -> str:
        """When the release came into use, also if it is damaged."""
        rows = self._read(
            f"SELECT created_at FROM {self._in_use} WHERE name = ? AND retired_at IS NULL",  # noqa: S608
            name,
        )
        return str(rows[0][0]) if rows else ""

    def record_check(
        self, release: Release, code_hash: str, settings: Mapping[str, Any], difference: str | None
    ) -> None:
        """Save the result of a repeated backtest. *difference* is ``None`` if it was identical."""
        with closing(sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)) as connection, connection:
            connection.execute(
                "INSERT INTO release_checks (release_id, checked_at, code_hash, settings, identical, difference) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    release.release_id,
                    datetime.now(UTC).isoformat(),
                    code_hash,
                    _json(settings),
                    int(difference is None),
                    difference,
                ),
            )

    def last_check(self, release: Release, code_hash: str, settings: Mapping[str, Any]) -> tuple[bool, str | None]:
        """Whether the newest repeated backtest with this code and these settings was identical, and the difference."""
        rows = self._read(
            "SELECT identical, difference FROM release_checks WHERE release_id = ? AND code_hash = ? "
            "AND settings = ? ORDER BY id DESC LIMIT 1",
            release.release_id,
            code_hash,
            _json(settings),
        )
        return (bool(rows[0][0]), rows[0][1]) if rows else (False, None)

    def _read(self, sql: str, *values: object) -> list[tuple[Any, ...]]:
        if not self._database.exists():
            return []
        try:
            with closing(open_read_only(self._database)) as connection:
                return connection.execute(sql, values).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                return []
            msg = f"the releases in {self._database} cannot be read: {exc}"
            raise ReleaseError(msg) from exc
        except sqlite3.Error as exc:
            msg = f"the releases in {self._database} cannot be read: {exc}"
            raise ReleaseError(msg) from exc


# ── What a release depends on ────────────────────────────────────────────────


def trade_settings(config: SystemConfig, *, kind: str, schedule: str, symbols: Sequence[str]) -> dict[str, Any]:
    """The settings that decide what a strategy trades, by their name in the configuration.

    Capital weights and risk limits are not among them. They bound the size,
    and adding one strategy changes the weights of all others.
    """
    data = config.data
    settings: dict[str, Any] = {
        "risk.entry_collar_pct": config.risk.entry_collar_pct,
        "risk.entry_stop_limit_pct": config.risk.entry_stop_limit_pct,
        "risk.plain_stop_reserve_pct": config.risk.plain_stop_reserve_pct,
        "data.max_daily_move_pct": {
            symbol: data.max_daily_move_pct_by_symbol.get(symbol, data.max_daily_move_pct) for symbol in sorted(symbols)
        },
    }
    if listed := {
        symbol: config.execution.listings[symbol] for symbol in symbols if symbol in config.execution.listings
    }:
        settings["execution.listings"] = {symbol: listed[symbol].model_dump(mode="json") for symbol in sorted(listed)}
    if schedule == "weekly":
        settings["execution.weekly_rebalance_day"] = config.execution.weekly_rebalance_day
    if kind == "universe":
        settings["execution.min_fresh_data_pct"] = config.execution.min_fresh_data_pct
    return settings


def same_group(symbols: Iterable[str], others: Iterable[str], execution: ExecutionConfig) -> tuple[str, str] | None:
    """The first of *symbols* that holds the same thing as a different one of *others*, and that one."""
    known = [(other, group) for other in others if (group := execution.listing(other).group) is not None]
    return next(
        (
            (symbol, other)
            for symbol in symbols
            for other, group in known
            if other != symbol and execution.listing(symbol).group == group
        ),
        None,
    )


def brackets_of(config: SystemConfig, strategy: str) -> dict[str, Any] | None:
    """The stop-loss and target that the configuration gives a universe strategy."""
    override = config.execution.universe_bracket_overrides.get(strategy)
    return None if override is None else override.model_dump(mode="json")


def settings_today(form: TestedForm, config: SystemConfig) -> dict[str, Any]:
    """Today's values of the settings that decide the trades of *form*."""
    symbols = [*form.symbols, *form.extra_symbols]
    return trade_settings(config, kind=form.kind, schedule=form.schedule, symbols=symbols)


def changes_since(form: TestedForm, config: SystemConfig) -> list[str]:
    """What is different today from what *form* was tested with, in words."""
    today = settings_today(form, config)
    changes = [
        f"{name} is {_json(today.get(name))} and was {_json(form.settings.get(name))}"
        for name in {**today, **form.settings}
        if form.settings.get(name) != today.get(name)
    ]
    if shared_code_hash(form.source) != form.code_hash:
        changes.append("the code of Atlas that decides its trades has changed")
    return changes


def why_no_entries(store: ReleaseStore, release: Release, config: SystemConfig) -> str | None:
    """Why *release* must not open positions with today's code and settings. ``None`` if it may."""
    changes = changes_since(release.form, config)
    if not changes:
        return None
    identical, difference = store.last_check(
        release, shared_code_hash(release.form.source), settings_today(release.form, config)
    )
    if identical:
        return None
    since = f"since its backtest, {' and '.join(changes)}"
    if difference is not None:
        return f"{since}, and the repeated backtest differs: {difference}. Test and promote it again"
    return f"{since}. Run `research.py recheck {release.name}`"


def shared_code_hash(source: str) -> str:
    """Hash of the Atlas code and the libraries that decide the trades of a strategy with this *source*.

    It covers ``_DECIDING_MODULES``, what the strategy imports, and all that
    these import from Atlas in turn. Line endings do not count. Raises
    ``ReleaseError`` if the strategy uses the file of another strategy,
    because that file can change without anybody noticing.
    """
    files: dict[str, str] = {}
    waiting = [*_DECIDING_MODULES, *_imports(source)]
    while waiting:
        path = _file_of(waiting.pop())
        if path is None:
            continue
        name = path.relative_to(_ROOT).as_posix()
        if name in files:
            continue
        if name.startswith(_STRATEGY_FILES):
            msg = f"the strategy uses {name}. A release cannot depend on the file of another strategy"
            raise ReleaseError(msg)
        files[name] = path.read_text(encoding="utf-8")
        waiting += _imports(files[name])
    libraries = {name: version(name) for name in _LIBRARIES} | {"python": ".".join(platform.python_version_tuple()[:2])}
    return hashlib.sha256(_json({"files": files, "libraries": libraries}).encode()).hexdigest()


def _imports(source: str) -> Iterator[str]:
    """Names that a module imports from Atlas when it runs."""
    waiting: list[ast.AST] = [ast.parse(source)]
    while waiting:
        node = waiting.pop()
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.dump(node.test):
            waiting += node.orelse
            continue
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names if alias.name.split(".")[0] == "src")
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                msg = "a relative import cannot be followed. Import from src instead"
                raise ReleaseError(msg)
            if node.module and node.module.split(".")[0] == "src":
                yield from (f"{node.module}.{alias.name}" for alias in node.names)
        waiting += ast.iter_child_nodes(node)


def _file_of(name: str) -> Path | None:
    """The file of a module, or of the module that defines *name*."""
    while name != "src":
        path = _ROOT.joinpath(*name.split("."))
        for candidate in (path.with_suffix(".py"), path / "__init__.py"):
            if candidate.is_file():
                return candidate
        name = name.rpartition(".")[0]
    return None


# ── What an account holds ────────────────────────────────────────────────────


def what_is_open(name: str, state_db: Path, audit_db: Path) -> tuple[dict[str, float], int]:
    """Positions by symbol, and the number of working orders, that an account has under a release *name*.

    Reads both databases of the account without changing them. Raises
    ``ReleaseError`` if that is not possible, because then nobody knows.
    """
    try:
        with closing(open_read_only(state_db)) as connection:
            positions = connection.execute(
                "SELECT symbol, quantity FROM strategy_positions WHERE strategy_name = ? AND quantity != 0", (name,)
            ).fetchall()
        with closing(open_read_only(audit_db)) as connection:
            [(orders,)] = connection.execute(
                "SELECT COUNT(*) FROM order_audit WHERE strategy_name = ? "  # noqa: S608 — only question marks
                f"AND status IN ({', '.join('?' * len(WORKING_ORDER_STATUSES))})",
                (name, *WORKING_ORDER_STATUSES),
            ).fetchall()
    except sqlite3.Error as exc:
        msg = (
            f"the databases of the account cannot be read ({state_db}, {audit_db}: {exc}), so nobody knows whether "
            f"{name} holds a position. If Atlas has never run with this configuration, start it once"
        )
        raise ReleaseError(msg) from exc
    return dict(positions), orders


def open_read_only(database: Path) -> sqlite3.Connection:
    """A connection that cannot change the database, or create it."""
    return sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=_TIMEOUT_SECONDS)


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _has_expected(connection: sqlite3.Connection) -> bool:
    """Whether the table of releases has the newest column already."""
    return any(row[1] == "expected" for row in connection.execute("PRAGMA table_info(strategy_releases)"))
