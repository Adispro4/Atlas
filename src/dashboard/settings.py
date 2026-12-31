"""Settings of the dashboard, and the accounts that it shows.

``config/dashboard.yaml`` names one config file for each account. Those are read
by the same model that ``live.py`` uses, so both see the same files and ports.
Relative paths are resolved once, against the working directory.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml  # type: ignore[import-untyped]
from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError, field_validator

# The loader in src.core.config ends the process on an error, so the file is read here with the same steps.
from src.core.config import SystemConfig, _resolve_env_vars
from src.core.const import KILL_SWITCH_DIR
from src.core.errors import ConfigurationError
from src.core.portfolio import Portfolio, with_portfolio
from src.core.run_window import trading_lock


__all__: list[str] = ["Account", "Settings", "check_account", "load_settings"]

_OWN_DATABASE = Path("data/dashboard.sqlite")
_LABELS: dict[str, str] = {"paper": "PAPER", "live": "LIVE", "dry_run": "DRY RUN"}

_Model = TypeVar("_Model", bound=BaseModel)


class _DashboardFile(BaseModel):
    """What ``config/dashboard.yaml`` may contain."""

    model_config = {"frozen": True, "extra": "forbid"}

    port: int = Field(default=8420, ge=1024, le=65535)
    time_zone: str = "Europe/London"
    research_config: str = "config/config.yaml"
    accounts: list[str] = Field(min_length=1)
    allow_live_start: bool = False
    research_jobs: int = Field(default=1, ge=1, le=8)

    @field_validator("time_zone")
    @classmethod
    def _known_time_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            msg = f"unknown time zone '{value}'"
            raise ValueError(msg) from exc
        return value


@dataclass(frozen=True)
class Account:
    """One trading account: its mode and the files that its trading process writes."""

    mode: str
    label: str
    state_db: Path
    audit_db: Path
    log_dir: Path
    api_port: int
    kill_switch_file: Path
    lock_file: Path
    config_path: Path
    portfolio_file: Path | None
    """Which strategies trade, their weights and the limits. ``None`` if the config itself says so."""
    releases_db: Path
    """Where its trading process finds the releases."""

    @property
    def log_file(self) -> Path:
        """The log that ``live.py`` writes for this account."""
        return self.log_dir / f"live_{self.mode}.jsonl"


@dataclass(frozen=True)
class Settings:
    """Everything the dashboard is started with."""

    port: int
    time_zone: ZoneInfo
    research_config_path: Path
    research: SystemConfig
    accounts: tuple[Account, ...]
    allow_live_start: bool
    own_database: Path
    research_jobs: int
    """How many research processes run at once."""

    @property
    def url(self) -> str:
        """Where the dashboard is found."""
        return f"http://127.0.0.1:{self.port}"


def load_settings(path: Path) -> Settings:
    """Read ``dashboard.yaml`` and the config files that it names.

    Raises ``ConfigurationError``, which names the file, if one cannot be read or
    is wrong, or if two accounts share a mode, a database or an API port.
    """
    load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)
    file = _read(path.resolve(), _DashboardFile)
    accounts = tuple(_account(Path(name).resolve()) for name in file.accounts)
    _check_separate(accounts)
    research_path = Path(file.research_config).resolve()
    return Settings(
        port=file.port,
        time_zone=ZoneInfo(file.time_zone),
        research_config_path=research_path,
        research=_read(research_path, SystemConfig),
        accounts=accounts,
        allow_live_start=file.allow_live_start,
        own_database=_OWN_DATABASE.resolve(),
        research_jobs=file.research_jobs,
    )


def check_account(config_path: Path, portfolio: Portfolio | None = None) -> SystemConfig:
    """The config of an account as ``live.py`` would read it now, or with *portfolio* in place of its file.

    Raises ``ConfigurationError`` if ``live.py`` would refuse it.
    """
    return _read(config_path, SystemConfig, portfolio)


def _read(path: Path, model: type[_Model], portfolio: Portfolio | None = None) -> _Model:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        return model.model_validate(with_portfolio(_resolve_env_vars(raw if raw is not None else {}), portfolio))
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"Cannot read {path}: {exc}"
        raise ConfigurationError(msg) from exc
    except yaml.YAMLError as exc:
        msg = f"{path} is not valid YAML: {' '.join(str(exc).split())}"
        raise ConfigurationError(msg) from exc
    except ValidationError as exc:
        # The values are left out, because a config may hold what must not be shown.
        faults = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'file'}: {e['msg']}" for e in exc.errors())
        msg = f"{path} is not valid. {faults}"
        raise ConfigurationError(msg) from exc
    except ConfigurationError as exc:
        msg = f"{path} is not valid. {exc}"
        raise ConfigurationError(msg) from exc


def _account(config_path: Path) -> Account:
    config = _read(config_path, SystemConfig)
    mode = config.ibkr.trading_mode
    return Account(
        mode=mode,
        label=_LABELS[mode],
        state_db=Path(config.storage.live_state_db).resolve(),
        audit_db=Path(config.storage.audit_db).resolve(),
        log_dir=Path(config.storage.log_dir).resolve(),
        api_port=config.monitoring.api_port,
        kill_switch_file=Path(KILL_SWITCH_DIR).resolve() / f"KILLSWITCH_{mode.upper()}",
        lock_file=trading_lock(mode).path,
        config_path=config_path,
        portfolio_file=Path(config.storage.portfolio_file).resolve() if config.storage.portfolio_file else None,
        releases_db=Path(config.storage.strategy_registry_db).resolve(),
    )


def _check_separate(accounts: tuple[Account, ...]) -> None:
    """Two accounts that share a file or a port would be shown as one another."""
    seen: dict[tuple[str, str], Path] = {}
    for account in accounts:
        shared: list[tuple[str, str]] = [
            ("trading mode", account.mode),
            ("database", str(account.state_db)),
            ("database", str(account.audit_db)),
            ("API port", str(account.api_port)),
        ]
        if account.portfolio_file is not None:
            shared.append(("portfolio file", str(account.portfolio_file)))
        if account.state_db == account.audit_db:
            msg = f"{account.config_path} uses one file for the state and the audit database: {account.state_db}"
            raise ConfigurationError(msg)
        for what, value in shared:
            if (what, value) in seen:
                msg = (
                    f"{seen[what, value]} and {account.config_path} have the same {what} ({value}). "
                    "Each account needs its own."
                )
                raise ConfigurationError(msg)
            seen[what, value] = account.config_path
