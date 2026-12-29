# Design Document — Feature 1.1: Core Configuration & Logging

## Overview

This design specifies the foundational `src/core/` package — the shared infrastructure layer with zero upstream dependencies. It delivers seven modules (`config.py`, `logging.py`, `errors.py`, `precision.py`, `types.py`, `const.py`, `__init__.py`) providing configuration loading with Pydantic validation, structured JSON logging with dual-storage routing, a custom exception hierarchy, the `to_execution_decimal()` precision boundary utility, semantic type aliases, and system-wide constants.

All downstream features (1.2+) import from this package. It establishes the fail-fast startup pattern, immutable configuration contract, and centralized logging network that every other module relies on.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source | Data Type | Delivery Mechanism | Format |
|--------|-----------|-------------------|--------|
| `config/config.yaml` | Raw YAML configuration | Filesystem read via `pathlib.Path` | YAML text (parsed by `pyyaml`) |
| `.env` (project root) | Environment variables | `python-dotenv` load | KEY=VALUE pairs |
| CLI arguments | `--config` path override | `sys.argv` / argparse | String path |
| `CONFIG_PATH` env var | Config path override | `os.getenv()` | String path |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| `src/strategy/` | `SystemConfig` (frozen) | Constructor injection | Pydantic model instance |
| `src/live/gateway.py` | `SystemConfig.ibkr` | Constructor injection | `IBKRConfig` sub-model |
| `src/live/execution.py` | `SystemConfig.risk`, `SystemConfig.capital` | Constructor injection | Pydantic sub-models |
| `src/data/historical/` | `SystemConfig.storage` | Constructor injection | `StorageConfig` sub-model |
| `src/backtest/` | `SystemConfig.backtest` | Constructor injection | `BacktestConfig` sub-model |
| All modules | `logging` network | `logging.getLogger(__name__)` | JSON lines to file + optional stderr |
| `src/live/state.py` | `sqlite3.Connection` (audit DB) | Constructor injection | Open connection from `configure_logging()` |
| All modules | Exception classes | Python `import` | `ConfigurationError`, `IBKRError`, `PrecisionError` |
| `src/live/execution.py` | `to_execution_decimal()` | Direct function call | `float → Decimal` |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|-------------|-----------|---------------|---------|
| `audit.sqlite` | `signal_audit` | CREATE TABLE (DDL) | `configure_logging()` with `audit_db_path` |
| `{log_dir}/system.jsonl` | Log file | APPEND (log records) | Every `logger.*()` call system-wide |
| `{log_dir}/.write_test_{pid}` | Temp file | CREATE + DELETE | `configure_logging()` write-access check |

---

## Architecture

### Module Architecture

```
src/core/
├── __init__.py      # Public API surface (__all__ exports)
├── config.py        # SystemConfig Pydantic model + load_and_validate_config()
├── const.py         # MIN_SUPPORTED_SERVER_VERSION, system constants
├── errors.py        # ConfigurationError, IBKRError, PrecisionError, IBKR_ERROR_CLASSIFICATION
├── logging.py       # StructuredJSONFormatter, configure_logging()
├── precision.py     # to_execution_decimal()
└── types.py         # TickerId, OrderId, PermId, StrategyName type aliases
```

### Dependency Graph (internal to src/core/)

```
types.py          ← no internal deps (leaf)
const.py          ← no internal deps (leaf)
errors.py         ← no internal deps (leaf)
precision.py      ← imports errors.py (PrecisionError)
config.py         ← imports errors.py (ConfigurationError)
logging.py        ← imports errors.py (ConfigurationError)
__init__.py       ← imports all of the above (re-exports)
```

### External Dependencies

| Package | Version | Usage |
|---------|---------|-------|
| `pydantic` | pinned | `SystemConfig` model hierarchy, `model_config = {"frozen": True}` |
| `pyyaml` | pinned | `yaml.safe_load()` for config parsing |
| `python-dotenv` | pinned | `dotenv.load_dotenv()` for `.env` loading |
| `numpy` | pinned | `np.floating` type check in `to_execution_decimal()` |
| `sqlite3` | stdlib | Audit DB initialization |

---

## Components and Interfaces

### File: `src/core/types.py`

```python
"""Semantic type aliases for common identifiers.

Zero internal imports — this module is a leaf dependency that any
other src/core/ module can import without circular dependency risk.
"""

from typing import TypeAlias

__all__: list[str] = ["OrderId", "PermId", "StrategyName", "TickerId"]

TickerId: TypeAlias = int
"""IBKR request/ticker identifier."""

OrderId: TypeAlias = int
"""IBKR order identifier (session-scoped)."""

PermId: TypeAlias = int
"""IBKR permanent order identifier (persistent across sessions)."""

StrategyName: TypeAlias = str
"""Human-readable strategy name matching BaseStrategy.name property."""
```

---

### File: `src/core/const.py`

```python
"""System-wide constants.

All module-level assignments use typing.Final and UPPER_SNAKE_CASE.
No imports from src/live/, src/backtest/, or src/dashboard/.
"""

from typing import Final

__all__: list[str] = ["MIN_SUPPORTED_SERVER_VERSION"]

MIN_SUPPORTED_SERVER_VERSION: Final[int] = 176
"""Minimum TWS server version the system will connect to.

Corresponds to TWS Build 10.19+ / IB Gateway 10.19+.
Verified: 2024-06-01. Server versions below this lack required
API features (e.g., extended error callback signature with errorTime).
If the connected TWS reports a version below this constant,
the gateway MUST log CRITICAL and disconnect immediately.
"""
```

---

### File: `src/core/errors.py`

```python
"""Custom exception hierarchy for the core module.

Provides structured error types for configuration failures,
IBKR API errors (with severity classification), and precision
boundary violations.
"""

__all__: list[str] = [
    "ConfigurationError",
    "IBKR_ERROR_CLASSIFICATION",
    "IBKRError",
    "PrecisionError",
]

_VALID_SEVERITIES: frozenset[str] = frozenset({"fatal", "transient", "informational"})


class ConfigurationError(Exception):
    """Raised for all configuration-related failures.

    Includes: YAML parse errors, Pydantic validation failures,
    missing environment variables, unwritable log directories,
    and invalid config file paths.
    """


class IBKRError(Exception):
    """Raised for IBKR API errors with severity classification.

    Attributes
    ----------
    error_code : int
        The numeric IBKR error code.
    severity : str
        One of "fatal", "transient", "informational".
    message : str
        Human-readable error description.
    """

    def __init__(self, error_code: int, severity: str, message: str) -> None:
        if severity not in _VALID_SEVERITIES:
            raise ValueError(
                f"Invalid severity '{severity}'. "
                f"Allowed values: {sorted(_VALID_SEVERITIES)}"
            )
        self.error_code: int = error_code
        self.severity: str = severity
        self.message: str = message
        super().__init__(str(self))

    def __str__(self) -> str:
        return f"[{self.error_code}] ({self.severity}) {self.message}"


class PrecisionError(ValueError):
    """Raised when to_execution_decimal() encounters an unconvertible value.

    Attributes
    ----------
    value : float | object
        The offending input value that could not be converted.
    """

    def __init__(self, message: str, value: object) -> None:
        self.value: object = value
        super().__init__(message)


IBKR_ERROR_CLASSIFICATION: dict[int, str] = {}
"""Mapping of IBKR error codes to severity strings.

Populated in Feature 4.1 (TWS Gateway & Janus Bridge).
Keys: integer error codes from ibapi error() callback.
Values: one of "fatal", "transient", "informational".
"""
```

---

### File: `src/core/precision.py`

```python
"""Float-to-Decimal precision boundary utility.

The sole auditable conversion point between the signal/indicator layer
(float64) and the execution/money layer (decimal.Decimal).
"""

import logging
import math
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation

import numpy as np

from src.core.errors import PrecisionError

__all__: list[str] = ["to_execution_decimal"]

logger = logging.getLogger(__name__)

_DEFAULT_EPSILON: float = 1e-10


def to_execution_decimal(
    value: float | np.floating,
    *,
    quantize: str | None = None,
    epsilon: float = _DEFAULT_EPSILON,
) -> Decimal:
    """Convert a signal-layer float to an execution-layer Decimal.

    This is the SOLE float→Decimal conversion point in the codebase.
    All monetary calculations downstream use the returned Decimal.

    Parameters
    ----------
    value : float | np.floating
        The numeric value from the signal/indicator layer.
    quantize : str | None
        Optional Decimal quantization specifier (e.g., "0.01", "1").
        When provided, the result is rounded using ROUND_HALF_UP.
    epsilon : float
        Precision loss warning threshold. If |float - Decimal| > epsilon,
        a WARNING is logged. Default: 1e-10.

    Returns
    -------
    decimal.Decimal
        The converted value suitable for monetary calculations.

    Raises
    ------
    PrecisionError
        If value is NaN, Inf, or quantize is invalid.
    """
    # Convert numpy scalar to Python float for uniform handling
    if isinstance(value, np.floating):
        value = float(value)

    # Guard: NaN
    if math.isnan(value):
        raise PrecisionError(
            f"Cannot convert NaN to Decimal (received: {value!r})",
            value=value,
        )

    # Guard: Infinity
    if math.isinf(value):
        raise PrecisionError(
            f"Cannot convert infinite value to Decimal (received: {value!r})",
            value=value,
        )

    # Guard: Negative zero → normalize to positive zero
    if value == 0.0 and math.copysign(1.0, value) < 0:
        return Decimal("0")

    # Subnormal float detection and logging
    if value != 0.0 and abs(value) < 2.2250738585072014e-308:
        logger.debug(
            "subnormal float detected: %r",
            value,
            extra={"domain": "[SYSTEM.CORE]"},
        )

    # Core conversion via str() path
    result = Decimal(str(value))

    # Precision loss warning
    if abs(value - float(result)) > epsilon:
        logger.warning(
            "Precision loss in to_execution_decimal: "
            "original=%r converted=%s delta=%e",
            value,
            result,
            abs(value - float(result)),
            extra={"domain": "[SYSTEM.CORE]"},
        )

    # Optional quantization
    if quantize is not None:
        try:
            quantize_spec = Decimal(quantize)
        except InvalidOperation as exc:
            raise PrecisionError(
                f"Invalid quantize specifier: '{quantize}'",
                value=quantize,
            ) from exc
        result = result.quantize(quantize_spec, rounding=ROUND_HALF_UP)

    return result
```

---

### File: `src/core/config.py`


```python
"""Configuration loading with Pydantic validation.

Implements the fail-fast startup pattern: parse config.yaml,
resolve ${ENV_VAR} placeholders, validate via strict Pydantic models,
and terminate on any failure before network connections are established.
"""

import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator, model_validator

from src.core.errors import ConfigurationError

__all__: list[str] = ["SystemConfig", "load_and_validate_config", "resolve_config_path"]

logger = logging.getLogger(__name__)

_ENV_VAR_PATTERN: re.Pattern[str] = re.compile(r"\$\{([^}]+)\}")
_DEFAULT_CONFIG_PATH: Path = Path("config/config.yaml")


# ─── Sub-Models (all frozen) ────────────────────────────────────────────────

class IBKRConfig(BaseModel):
    """IBKR connection parameters."""
    model_config = {"frozen": True}

    host: str = "127.0.0.1"
    port: int = Field(default=7497, ge=1, le=65535)
    client_id_live: int = Field(default=1, ge=0)
    client_id_paper: int = Field(default=2, ge=0)
    heartbeat_timeout_sec: int = Field(default=10, ge=1)
    outbound_msg_rate_limit: int = Field(default=50, ge=1)
    trading_mode: str = "paper"

    @field_validator("trading_mode")
    @classmethod
    def _validate_trading_mode(cls, v: str) -> str:
        if v not in ("live", "paper"):
            raise ValueError(f"trading_mode must be 'live' or 'paper', got '{v}'")
        return v


class StorageConfig(BaseModel):
    """File path configuration for all persistent storage."""
    model_config = {"frozen": True}

    historical_data_path: str = "./data/historical"
    strategy_registry_db: str = "./research/strategy_registry.sqlite"
    live_state_db: str = "./data/live_state.sqlite"
    audit_db: str = "./data/audit.sqlite"
    log_dir: str = "./logs"


class RiskConfig(BaseModel):
    """Risk management thresholds."""
    model_config = {"frozen": True}

    kill_switch_max_drawdown_pct: float = Field(default=5.0, gt=0, le=100)
    drawdown_reference: str = "high_water_mark"
    daily_drawdown_reference: str = "session_start"
    max_position_size_usd: float = Field(default=50000, gt=0)
    daily_loss_limit_usd: float = Field(default=10000, gt=0)
    per_strategy_max_notional_usd: float = Field(default=25000, gt=0)
    per_strategy_max_contracts: int = Field(default=100, ge=1)
    concentration_limit_pct: float = Field(default=30.0, gt=0, le=100)
    margin_excess_liquidity_floor_usd: float = Field(default=5000, ge=0)
    gap_scenario_action: str = "flatten_and_halt"
    reconciliation_policy: str = "halt_and_alert"

    @field_validator("drawdown_reference")
    @classmethod
    def _validate_drawdown_ref(cls, v: str) -> str:
        if v not in ("high_water_mark", "session_start"):
            raise ValueError(f"Invalid drawdown_reference: '{v}'")
        return v

    @field_validator("daily_drawdown_reference")
    @classmethod
    def _validate_daily_drawdown_ref(cls, v: str) -> str:
        if v not in ("session_start", "high_water_mark"):
            raise ValueError(f"Invalid daily_drawdown_reference: '{v}'")
        return v

    @field_validator("reconciliation_policy")
    @classmethod
    def _validate_recon_policy(cls, v: str) -> str:
        if v not in ("halt_and_alert", "auto_adopt"):
            raise ValueError(f"Invalid reconciliation_policy: '{v}'")
        return v


class CapitalConfig(BaseModel):
    """Capital allocation configuration."""
    model_config = {"frozen": True}

    allocation_model: str = "weighted"
    strategy_weights: dict[str, float] = Field(default_factory=dict)
    reservation_mode: str = "hard"

    @model_validator(mode="after")
    def _validate_weights_sum(self) -> "CapitalConfig":
        total = sum(self.strategy_weights.values())
        if total > 1.0:
            raise ValueError(
                f"strategy_weights sum ({total:.4f}) exceeds 1.0"
            )
        return self


class TransactionCostConfig(BaseModel):
    """Per-asset-class transaction cost model."""
    model_config = {"frozen": True}

    model: str = "per_share"
    rate: float = Field(default=0.005, ge=0)
    minimum: float = Field(default=1.0, ge=0)
    maximum_pct: float = Field(default=0.5, ge=0, le=100)


class BacktestConfig(BaseModel):
    """Backtesting engine configuration."""
    model_config = {"frozen": True}

    default_slippage_bps: int = Field(default=2, ge=0)
    transaction_cost_model: str = "tiered"
    oos_split_ratio: float = Field(default=0.3, gt=0, lt=1)
    data_split_method: str = "temporal"
    transaction_costs: dict[str, TransactionCostConfig] = Field(default_factory=dict)


class LLMConfig(BaseModel):
    """LLM provider configuration."""
    model_config = {"frozen": True}

    provider: str = "generic"
    model: str = ""
    api_key_env_var: str = "LLM_API_KEY"
    max_refinement_iterations: int = Field(default=3, ge=1)


class StrategyConfig(BaseModel):
    """Strategy execution parameters."""
    model_config = {"frozen": True}

    computation_time_budget_ms: int = Field(default=100, ge=10)
    budget_violation_warn_threshold: int = Field(default=1, ge=1)
    budget_violation_disable_threshold: int = Field(default=3, ge=1)


class DriftConfig(BaseModel):
    """Live drift monitoring configuration."""
    model_config = {"frozen": True}

    rolling_window_days: int = Field(default=30, ge=1)
    evaluation_frequency: str = "end_of_session"
    sigma_warn: float = Field(default=1.5, gt=0)
    sigma_pause: float = Field(default=2.0, gt=0)
    sigma_flatten: float = Field(default=3.0, gt=0)


class LoggingConfig(BaseModel):
    """Logging configuration."""
    model_config = {"frozen": True}

    level: str = "INFO"
    retention_days: int = Field(default=90, ge=1, le=365)
    rotate_max_mb: int = Field(default=50, ge=1, le=1000)

    @field_validator("level")
    @classmethod
    def _validate_level(cls, v: str) -> str:
        if v.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ValueError(f"Invalid log level: '{v}'")
        return v.upper()


class NotificationsConfig(BaseModel):
    """Notification/alerting configuration."""
    model_config = {"frozen": True}

    telegram_bot_token_env_var: str = "TELEGRAM_BOT_TOKEN"
    telegram_chat_id: str = ""
    critical_events: list[str] = Field(default_factory=list)


class ShutdownConfig(BaseModel):
    """Graceful shutdown configuration."""
    model_config = {"frozen": True}

    mode: str = "full"
    leave_orders_on_exchange: bool = True

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, v: str) -> str:
        if v not in ("pause", "full"):
            raise ValueError(f"Invalid shutdown mode: '{v}'")
        return v


class ExecutionConfig(BaseModel):
    """Order execution lifecycle configuration."""
    model_config = {"frozen": True}

    lifecycle_policy: str = "market_close"
    time_bound_default_seconds: int = Field(default=30, ge=1)

    @field_validator("lifecycle_policy")
    @classmethod
    def _validate_lifecycle(cls, v: str) -> str:
        if v not in ("market_close", "indefinite", "time_bound"):
            raise ValueError(f"Invalid lifecycle_policy: '{v}'")
        return v


class DataConfig(BaseModel):
    """Data ingestion configuration."""
    model_config = {"frozen": True}

    base_bar_interval: str = "5 mins"
    aggregation_targets: list[str] = Field(default_factory=list)


# ─── Root Model ──────────────────────────────────────────────────────────────

class SystemConfig(BaseModel):
    """Root configuration model. Immutable after validation.

    All sections validated atomically at startup. Any failure
    terminates the process before network connections are established.
    """
    model_config = {"frozen": True}

    ibkr: IBKRConfig = Field(default_factory=IBKRConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    capital: CapitalConfig = Field(default_factory=CapitalConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    drift: DriftConfig = Field(default_factory=DriftConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    shutdown: ShutdownConfig = Field(default_factory=ShutdownConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    data: DataConfig = Field(default_factory=DataConfig)


# ─── Config Loading ──────────────────────────────────────────────────────────

def _resolve_env_vars(obj: Any) -> Any:
    """Recursively resolve ${ENV_VAR} placeholders in string values.

    Raises ConfigurationError if a referenced env var is undefined.
    """
    if isinstance(obj, str):
        def _replacer(match: re.Match) -> str:
            var_name = match.group(1)
            value = os.environ.get(var_name)
            if value is None:
                raise ConfigurationError(
                    f"Undefined environment variable '${{{var_name}}}' "
                    f"referenced in configuration"
                )
            return value
        return _ENV_VAR_PATTERN.sub(_replacer, obj)
    elif isinstance(obj, dict):
        return {k: _resolve_env_vars(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_resolve_env_vars(item) for item in obj]
    return obj


def resolve_config_path(cli_path: str | None = None) -> Path:
    """Resolve the configuration file path using 3-tier hierarchy.

    Resolution order:
      1. cli_path parameter (from --config CLI flag) — highest priority
      2. CONFIG_PATH environment variable
      3. ./config/config.yaml relative to CWD (default)

    Parameters
    ----------
    cli_path : str | None
        Path provided via --config CLI argument. None if not specified.

    Returns
    -------
    Path
        Resolved absolute path to the configuration file.
    """
    if cli_path is not None:
        return Path(cli_path).resolve()

    env_path = os.environ.get("CONFIG_PATH")
    if env_path is not None:
        return Path(env_path).resolve()

    return (Path.cwd() / _DEFAULT_CONFIG_PATH).resolve()


def load_and_validate_config(config_path: Path) -> SystemConfig:
    """Load config.yaml and validate via Pydantic. Terminate on failure.

    This function MUST be called BEFORE any network socket is opened.
    Any validation error triggers immediate process termination.

    The config_path should be obtained from resolve_config_path() which
    implements the 3-tier resolution: --config > CONFIG_PATH > default.

    Parameters
    ----------
    config_path : Path
        Absolute or relative path to the YAML configuration file.

    Returns
    -------
    SystemConfig
        Validated, frozen configuration model.
    """
    # Load .env from CWD (silent if missing)
    load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)

    # Read and parse YAML
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.critical(
            "[SYSTEM.CORE] Configuration file not found: %s",
            config_path,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        sys.exit(1)
    except OSError as exc:
        logger.critical(
            "[SYSTEM.CORE] Cannot read configuration file '%s': %s",
            config_path,
            exc,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        sys.exit(1)

    try:
        raw = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        logger.critical(
            "[SYSTEM.CORE] YAML parse error in '%s': %s",
            config_path,
            exc,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        sys.exit(1)

    if raw is None:
        raw = {}

    # Resolve ${ENV_VAR} placeholders
    try:
        resolved = _resolve_env_vars(raw)
    except ConfigurationError as exc:
        logger.critical(
            "[SYSTEM.CORE] Configuration validation FAILED: %s",
            exc,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        sys.exit(1)

    # Validate via Pydantic
    try:
        config = SystemConfig.model_validate(resolved)
    except Exception as exc:
        logger.critical(
            "[SYSTEM.CORE] Configuration validation FAILED: %s",
            exc,
            extra={"domain": "[SYSTEM.CORE]"},
        )
        sys.exit(1)

    logger.info(
        "[SYSTEM.CORE] Configuration validated successfully from %s",
        config_path,
        extra={"domain": "[SYSTEM.CORE]"},
    )
    return config
```

---

### File: `src/core/logging.py`

```python
"""Structured JSON logging with dual-storage routing.

Provides the sole setup path for the logging network. No
logging.basicConfig() or print() permitted anywhere in the codebase.
"""

import json
import logging
import logging.handlers
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from src.core.errors import ConfigurationError

__all__: list[str] = ["configure_logging"]

logger = logging.getLogger(__name__)


class StructuredJSONFormatter(logging.Formatter):
    """Emit each log record as a single JSON line with domain tag.

    Output fields: timestamp (ISO 8601 UTC), level, domain, module,
    function, line, message, and optionally exception.
    """

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict = {
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "domain": getattr(record, "domain", "[SYSTEM.CORE]"),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
            "message": record.getMessage(),
        }
        if record.exc_info and record.exc_info[0] is not None:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_entry, default=str)


def _init_audit_db(audit_db_path: Path) -> sqlite3.Connection:
    """Create audit database with signal_audit table and indexes.

    Uses WAL journal mode and PRAGMA synchronous = NORMAL (SR-06).

    Parameters
    ----------
    audit_db_path : Path
        Path to the audit SQLite database file.

    Returns
    -------
    sqlite3.Connection
        Open connection with WAL mode enabled.

    Raises
    ------
    ConfigurationError
        If the database cannot be created or initialized.
    """
    try:
        audit_db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(audit_db_path))
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS signal_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                strategy_name TEXT NOT NULL,
                domain_tag TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_signal_audit_strategy
                ON signal_audit(strategy_name, timestamp);

            CREATE INDEX IF NOT EXISTS idx_signal_audit_event_type
                ON signal_audit(event_type, timestamp);
        """)
        conn.commit()
        return conn
    except (sqlite3.Error, OSError) as exc:
        raise ConfigurationError(
            f"Failed to initialize audit database at '{audit_db_path}': {exc}"
        ) from exc


def configure_logging(
    log_dir: Path,
    level: str,
    max_mb: int,
    retention_days: int,
    *,
    audit_db_path: Path | None = None,
) -> sqlite3.Connection | None:
    """Configure the centralized logging network. Called once at startup.

    This is the SOLE setup path for logging. No logging.basicConfig()
    or print() permitted anywhere in the codebase.

    Parameters
    ----------
    log_dir : Path
        Directory for rotating log files. Created if missing.
    level : str
        Minimum log level: "DEBUG", "INFO", "WARNING", or "ERROR".
    max_mb : int
        Maximum size per log file (megabytes). Range: 1-1000.
        NOTE: Validated at input but reserved for future size-based rotation.
        Current implementation uses time-based rotation (midnight) only.
        This parameter ensures the config schema is locked for when
        size-based rotation is added without requiring a schema migration.
    retention_days : int
        Number of days to retain rotated log files. Range: 1-365.
    audit_db_path : Path | None
        Optional path to the audit SQLite database. When provided,
        the signal_audit table is created and the open connection returned.

    Returns
    -------
    sqlite3.Connection | None
        Open audit DB connection if audit_db_path was provided, else None.

    Raises
    ------
    ConfigurationError
        If parameters are out of range, log_dir cannot be created or
        is not writable, or if audit DB initialization fails.
    """
    # ─── Input validation (fail-fast) ────────────────────────────────────
    _valid_levels = ("DEBUG", "INFO", "WARNING", "ERROR")
    if level.upper() not in _valid_levels:
        raise ConfigurationError(
            f"Invalid log level '{level}'. Must be one of: {_valid_levels}"
        )
    if not (1 <= max_mb <= 1000):
        raise ConfigurationError(
            f"max_mb must be between 1 and 1000, got {max_mb}"
        )
    if not (1 <= retention_days <= 365):
        raise ConfigurationError(
            f"retention_days must be between 1 and 365, got {retention_days}"
        )

    # Create log directory (fail-fast on permission error)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except (PermissionError, OSError) as exc:
        raise ConfigurationError(
            f"Cannot create log directory '{log_dir}': {exc}"
        ) from exc

    # Verify write access
    pid = os.getpid()
    test_file = log_dir / f".write_test_{pid}"
    try:
        test_file.touch()
        test_file.unlink()
    except (PermissionError, OSError) as exc:
        raise ConfigurationError(
            f"Log directory '{log_dir}' exists but is not writable: {exc}"
        ) from exc

    # Remove existing handlers (idempotent configuration)
    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)
        handler.close()

    # Set root level
    root_logger.setLevel(getattr(logging, level.upper()))

    # File handler: TimedRotatingFileHandler (midnight rotation)
    formatter = StructuredJSONFormatter()
    file_handler = logging.handlers.TimedRotatingFileHandler(
        filename=log_dir / "system.jsonl",
        when="midnight",
        interval=1,
        backupCount=retention_days,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

    # Optional stderr handler for development
    if os.environ.get("DEV_MODE", "").lower() == "true":
        stderr_handler = logging.StreamHandler(sys.stderr)
        stderr_handler.setFormatter(formatter)
        root_logger.addHandler(stderr_handler)

    # Audit DB initialization
    audit_conn: sqlite3.Connection | None = None
    if audit_db_path is not None:
        try:
            audit_conn = _init_audit_db(audit_db_path)
        except ConfigurationError:
            logger.critical(
                "[SYSTEM.CORE] Audit database initialization FAILED at '%s'",
                audit_db_path,
                extra={"domain": "[SYSTEM.CORE]"},
            )
            sys.exit(1)

    return audit_conn
```

---

### File: `src/core/__init__.py`

```python
"""Public API surface for src/core/.

Exposes stable interfaces for downstream modules.
Contains only imports and __all__ — no executable logic.
"""

from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.const import MIN_SUPPORTED_SERVER_VERSION
from src.core.errors import (
    ConfigurationError,
    IBKR_ERROR_CLASSIFICATION,
    IBKRError,
    PrecisionError,
)
from src.core.logging import configure_logging
from src.core.precision import to_execution_decimal
from src.core.types import OrderId, PermId, StrategyName, TickerId

__all__: list[str] = [
    "ConfigurationError",
    "IBKRError",
    "IBKR_ERROR_CLASSIFICATION",
    "MIN_SUPPORTED_SERVER_VERSION",
    "OrderId",
    "PermId",
    "PrecisionError",
    "StrategyName",
    "SystemConfig",
    "TickerId",
    "configure_logging",
    "load_and_validate_config",
    "resolve_config_path",
    "to_execution_decimal",
]
```

---

## Data Models

### Pydantic Model Hierarchy

```
SystemConfig (frozen)
├── IBKRConfig (frozen)
├── StorageConfig (frozen)
├── RiskConfig (frozen)
│   └── drawdown_reference + daily_drawdown_reference (spec_phase_issues #12)
├── CapitalConfig (frozen)
│   └── strategy_weights: dict[str, float] (sum ≤ 1.0)
├── BacktestConfig (frozen)
│   └── transaction_costs: dict[str, TransactionCostConfig]
├── LLMConfig (frozen)
├── StrategyConfig (frozen)
├── DriftConfig (frozen)
├── LoggingConfig (frozen)
├── NotificationsConfig (frozen)
├── ShutdownConfig (frozen)
├── ExecutionConfig (frozen)
└── DataConfig (frozen)
```

All models use `model_config = {"frozen": True}` to enforce immutability (Requirement 9).

---

## Configuration Schema

### `config.yaml` — Complete Key Reference

| Section | Key | Type | Default | Validation |
|---------|-----|------|---------|------------|
| `ibkr.host` | str | `"127.0.0.1"` | — |
| `ibkr.port` | int | `7497` | 1 ≤ port ≤ 65535 |
| `ibkr.client_id_live` | int | `1` | ≥ 0 |
| `ibkr.client_id_paper` | int | `2` | ≥ 0 |
| `ibkr.heartbeat_timeout_sec` | int | `10` | ≥ 1 |
| `ibkr.outbound_msg_rate_limit` | int | `50` | ≥ 1 |
| `ibkr.trading_mode` | str | `"paper"` | ∈ {"live", "paper"} |
| `storage.historical_data_path` | str | `"./data/historical"` | — |
| `storage.strategy_registry_db` | str | `"./research/strategy_registry.sqlite"` | — |
| `storage.live_state_db` | str | `"./data/live_state.sqlite"` | — |
| `storage.audit_db` | str | `"./data/audit.sqlite"` | — |
| `storage.log_dir` | str | `"./logs"` | — |
| `risk.kill_switch_max_drawdown_pct` | float | `5.0` | 0 < x ≤ 100 |
| `risk.drawdown_reference` | str | `"high_water_mark"` | ∈ {"high_water_mark", "session_start"} |
| `risk.daily_drawdown_reference` | str | `"session_start"` | ∈ {"session_start", "high_water_mark"} |
| `risk.max_position_size_usd` | float | `50000` | > 0 |
| `risk.daily_loss_limit_usd` | float | `10000` | > 0 |
| `risk.per_strategy_max_notional_usd` | float | `25000` | > 0 |
| `risk.per_strategy_max_contracts` | int | `100` | ≥ 1 |
| `risk.concentration_limit_pct` | float | `30.0` | 0 < x ≤ 100 |
| `risk.margin_excess_liquidity_floor_usd` | float | `5000` | ≥ 0 |
| `risk.gap_scenario_action` | str | `"flatten_and_halt"` | — |
| `risk.reconciliation_policy` | str | `"halt_and_alert"` | ∈ {"halt_and_alert", "auto_adopt"} |
| `capital.allocation_model` | str | `"weighted"` | — |
| `capital.strategy_weights` | dict[str, float] | `{}` | sum ≤ 1.0 |
| `capital.reservation_mode` | str | `"hard"` | — |
| `logging.level` | str | `"INFO"` | ∈ {"DEBUG", "INFO", "WARNING", "ERROR"} |
| `logging.retention_days` | int | `90` | 1 ≤ x ≤ 365 |
| `logging.rotate_max_mb` | int | `50` | 1 ≤ x ≤ 1000 |

*(Remaining sections follow the same pattern — see full Pydantic models above.)*

---

## Database/Ledger Schemas

### `audit.sqlite` — `signal_audit` Table

```sql
CREATE TABLE IF NOT EXISTS signal_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,           -- ISO 8601 UTC
    strategy_name TEXT NOT NULL,
    domain_tag TEXT NOT NULL,          -- [STRATEGY.EXEC] or [ORDER.MGMT]
    event_type TEXT NOT NULL,          -- signal | fill | risk_event | order_submit
    payload TEXT NOT NULL              -- JSON-serialized event data
);

CREATE INDEX IF NOT EXISTS idx_signal_audit_strategy
    ON signal_audit(strategy_name, timestamp);

CREATE INDEX IF NOT EXISTS idx_signal_audit_event_type
    ON signal_audit(event_type, timestamp);
```

**Pragmas applied at connection time:**
- `PRAGMA journal_mode = WAL` (crash resilience, SR-06)
- `PRAGMA synchronous = NORMAL` (performance without excessive fsync)

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Configuration round-trip preserves data

*For any* valid configuration dictionary (with all fields within their declared Pydantic constraints), serializing it to YAML and parsing it via `load_and_validate_config()` SHALL produce a `SystemConfig` instance whose field values match the original input dictionary.

**Validates: Requirements 1.1**

### Property 2: Invalid configurations are always rejected

*For any* configuration dictionary containing at least one field that violates its Pydantic constraint (negative where positive required, out-of-enum value, weights summing > 1.0, wrong type), calling `load_and_validate_config()` SHALL terminate the process via `sys.exit(1)`.

**Validates: Requirements 1.7**

### Property 3: Frozen configuration prevents mutation

*For any* successfully validated `SystemConfig` instance (and all its nested sub-models), attempting to assign a new value to any attribute SHALL raise a `ValidationError`.

**Validates: Requirements 1.9, 9.1, 9.2, 9.3**

### Property 4: Environment variable placeholder resolution

*For any* string containing `${VAR_NAME}` where `VAR_NAME` is a defined environment variable, the `_resolve_env_vars()` function SHALL replace the placeholder with the environment variable's value, and the resulting string SHALL not contain the original `${VAR_NAME}` pattern.

**Validates: Requirements 1.11**

### Property 5: StructuredJSONFormatter produces valid JSON with all required fields

*For any* log record (with arbitrary message content, log level, module name, and optional domain extra field), the `StructuredJSONFormatter.format()` output SHALL be valid JSON containing exactly the keys: `timestamp`, `level`, `domain`, `module`, `function`, `line`, `message`. When no `domain` extra is provided, the `domain` field SHALL default to `"[SYSTEM.CORE]"`.

**Validates: Requirements 2.3, 2.8**

### Property 6: IBKRError rejects invalid severity and formats correctly

*For any* string not in the set `{"fatal", "transient", "informational"}`, instantiating `IBKRError` with that severity SHALL raise `ValueError`. *For any* valid `(error_code: int, severity: str, message: str)` tuple where severity is in the valid set, `str(IBKRError(...))` SHALL equal `"[{error_code}] ({severity}) {message}"`.

**Validates: Requirements 4.3, 4.6**

### Property 7: to_execution_decimal conversion correctness

*For any* finite, non-NaN, non-infinite float value `v`, `to_execution_decimal(v)` SHALL return a `Decimal` equal to `Decimal(str(v))` (with negative zero normalized to `Decimal("0")`). When an optional valid `quantize` specifier is provided, the result SHALL have the exact number of decimal places specified by the quantize string, rounded via `ROUND_HALF_UP`.

**Validates: Requirements 5.1, 5.4, 5.6, 5.8**

---

## Error Handling

### Error Handling Matrix

| Error Condition | Source | Classification | Recovery Action |
|----------------|--------|---------------|-----------------|
| YAML file not found | `load_and_validate_config()` | FATAL | Log `[SYSTEM.CORE] CRITICAL` with file path → `sys.exit(1)` |
| YAML parse error (malformed syntax) | `yaml.safe_load()` | FATAL | Log `[SYSTEM.CORE] CRITICAL` with parse error → `sys.exit(1)` |
| Pydantic validation failure | `SystemConfig.model_validate()` | FATAL | Log `[SYSTEM.CORE] CRITICAL` with field errors → `sys.exit(1)` |
| Undefined `${ENV_VAR}` placeholder | `_resolve_env_vars()` | FATAL | Log `[SYSTEM.CORE] CRITICAL` with var name → `sys.exit(1)` |
| Invalid `level` parameter | `configure_logging()` | FATAL | Raise `ConfigurationError` with invalid value |
| Invalid `max_mb` parameter (out of 1-1000) | `configure_logging()` | FATAL | Raise `ConfigurationError` with invalid value |
| Invalid `retention_days` parameter (out of 1-365) | `configure_logging()` | FATAL | Raise `ConfigurationError` with invalid value |
| Log directory creation fails (PermissionError) | `configure_logging()` | FATAL | Raise `ConfigurationError` (caller terminates) |
| Log directory not writable | `configure_logging()` | FATAL | Raise `ConfigurationError` (caller terminates) |
| Audit DB creation fails | `_init_audit_db()` | FATAL | Log `[SYSTEM.CORE] CRITICAL` → `sys.exit(1)` |
| `to_execution_decimal()` receives NaN | `precision.py` | ERROR | Raise `PrecisionError` with `value!r` context (caller handles) |
| `to_execution_decimal()` receives Inf | `precision.py` | ERROR | Raise `PrecisionError` with `value!r` context (caller handles) |
| `to_execution_decimal()` receives invalid quantize | `precision.py` | ERROR | Raise `PrecisionError` with `value!r` context (caller handles) |
| `to_execution_decimal()` precision loss > epsilon | `precision.py` | WARNING | Log `[SYSTEM.CORE] WARNING` with values (continue) |
| `to_execution_decimal()` subnormal input | `precision.py` | DEBUG | Log `[SYSTEM.CORE] DEBUG` (continue normally) |
| `IBKRError` with invalid severity | `errors.py` | ERROR | Raise `ValueError` immediately (programming error) |
| `.env` file missing | `load_and_validate_config()` | INFO | Proceed silently (rely on pre-existing env vars) |

### Error Flow Diagram

```
┌─────────────────────────────────────────────────────────────────┐
│                    STARTUP ERROR FLOW                            │
├─────────────────────────────────────────────────────────────────┤
│                                                                 │
│  Entry Point (research.py / live.py)                            │
│       │                                                         │
│       ▼                                                         │
│  resolve_config_path(cli_path)                                  │
│       │  (--config > CONFIG_PATH > ./config/config.yaml)        │
│       ▼                                                         │
│  load_and_validate_config(path)                                 │
│       │                                                         │
│       ├── FileNotFoundError ──────────► CRITICAL log → exit(1)  │
│       ├── yaml.YAMLError ─────────────► CRITICAL log → exit(1)  │
│       ├── ConfigurationError (env) ───► CRITICAL log → exit(1)  │
│       ├── ValidationError ────────────► CRITICAL log → exit(1)  │
│       │                                                         │
│       ▼ (success: SystemConfig returned)                        │
│                                                                 │
│  configure_logging(log_dir, level, max_mb, retention_days)      │
│       │                                                         │
│       ├── Invalid level/max_mb/days ──► raise ConfigurationError│
│       ├── mkdir PermissionError ──────► raise ConfigurationError │
│       ├── write test fails ───────────► raise ConfigurationError │
│       ├── audit DB init fails ────────► CRITICAL log → exit(1)  │
│       │                                                         │
│       ▼ (success: logging active, audit_conn returned)          │
│                                                                 │
│  [System operational — all subsequent errors use logging]       │
│                                                                 │
└─────────────────────────────────────────────────────────────────┘
```

---

## Testing Strategy

### Property-Based Testing

**Library**: `hypothesis` (Python PBT library)

**Configuration**: Minimum 100 iterations per property test.

**Tag format**: `# Feature: core-configuration-logging, Property {N}: {title}`

Each correctness property (1–7) maps to a single `hypothesis` property-based test in `tests/unit/core/test_properties.py`.

### Unit Tests (Example-Based)

| Test File | Coverage Target |
|-----------|----------------|
| `tests/unit/core/test_config.py` | Config loading, `resolve_config_path()` 3-tier resolution, .env loading, env var placeholders, nested dict/list resolution |
| `tests/unit/core/test_logging.py` | Handler setup, DEV_MODE toggle, idempotent reconfiguration, audit DB init, parameter validation (invalid level/max_mb/retention_days) |
| `tests/unit/core/test_errors.py` | Exception hierarchy, IBKRError formatting, PrecisionError attributes |
| `tests/unit/core/test_precision.py` | Edge cases: NaN, Inf, -0.0, subnormal, quantize, epsilon warning, np.float32/float64 |
| `tests/unit/core/test_types.py` | Type alias existence, __all__ correctness |
| `tests/unit/core/test_const.py` | MIN_SUPPORTED_SERVER_VERSION type and value |
| `tests/unit/core/test_init.py` | All __all__ names importable without error |

### Integration Tests

| Test File | Scope |
|-----------|-------|
| `tests/integration/core/test_startup_flow.py` | Full startup sequence: .env → config load → logging setup → audit DB |

---

## Thread Boundary Compliance

**N/A** — Feature 1.1 contains no threading, no asyncio, and no janus queue usage. All code executes synchronously at startup before any event loop or ibapi thread is created.

**Justification**: This is the foundational layer (Phase 1.1) that runs before `live.py` establishes the TWS connection or starts the asyncio event loop. The `configure_logging()` and `load_and_validate_config()` functions are called sequentially in the main thread during process initialization.

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|-------|--------|---------------|
| ☐ Closed Bars Only | N/A | No market data processing in this feature |
| ☐ 1-Minute Atomic Baseline | N/A | No bar aggregation in this feature |
| ☐ UTC Normalization | N/A | No timestamp processing beyond log records (which use `datetime.now(tz=timezone.utc)`) |
| ☐ Contiguous Index | N/A | No DataFrame construction in this feature |
| ☐ Parquet Filename Metadata | N/A | No Parquet I/O in this feature |
| ☐ Cross-Timeframe Verification | N/A | No MTF aggregation in this feature |
| ☐ Staleness Guard | N/A | No live data feeds in this feature |

---

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|-------|--------|---------------|
| ☐ Janus Inbound / Direct Outbound | N/A | No TWS connection or janus queue in this feature |
| ☐ 3-Policy Order Lifecycle | N/A | No order submission in this feature |
| ☐ GTC Bracket Children | N/A | No order construction in this feature |
| ☐ 10-Gate Risk Matrix | N/A | No risk gate in this feature |
| ☐ Signal Freshness Windows | N/A | No signal processing in this feature |
| ☐ No-Fly Zone (Close) | N/A | No trading schedule in this feature |
| ☐ Daily Strategy Wake | N/A | No strategy scheduling in this feature |
| ☐ Write-Ahead Order Audit | N/A | No order submission in this feature (audit TABLE is created here but not written to) |
| ☐ PermId Tracking | N/A | No order tracking in this feature |
| ☒ Decimal Money Path | PASS | `to_execution_decimal()` is the sole float→Decimal boundary utility, enforcing `Decimal(str(value))` conversion per tech.md §1 |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring)
- Maximum concurrent strategies: 10 (same scalability principle applies)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). No OS-specific code without `sys.platform` guards.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency (no Celery, no RabbitMQ, no distributed queues) — N/A for this feature (synchronous startup)
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications (no PagerDuty, no Opsgenie, no multi-channel orchestration) — N/A for this feature
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns unless 3+ concrete implementations exist TODAY
- [x] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [x] No generic middleware chains — explicit, named function calls only
- [x] No event bus abstractions — direct asyncio.Queue fan-out only
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — ibapi is the sole broker interface
