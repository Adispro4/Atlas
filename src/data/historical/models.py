"""Pydantic contract specification models for the Historical Data Downloader.

Provides three concrete asset-class specs (EquitySpec, OptionSpec, FutureSpec),
a discriminated-union alias (ContractSpec), and result models (ContractResult,
BatchResult) used throughout the downloader pipeline.

All models use strict=True so type coercion is disabled — callers must pass
the exact expected Python types.  Symbol sanitisation and expiry validation
are enforced at construction time via Pydantic validators.

No imports from src/live/, src/backtest/, or src/dashboard/.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from src.core.const import VALID_BAR_SIZES


__all__: list[str] = [
    "BarSizeLiteral",
    "BatchResult",
    "ContractResult",
    "ContractSpec",
    "EquitySpec",
    "FutureSpec",
    "OptionSpec",
    "validate_symbols",
]

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Symbol sanitisation pattern — matches any character that is unsafe as a
# filesystem path component on Windows or POSIX (path separators, null byte,
# OS-reserved chars).  Validated by _validate_symbol on every spec class.
# ---------------------------------------------------------------------------
_UNSAFE_PATTERN: re.Pattern[str] = re.compile(r'[/\\<>:"|?*\x00]')

# Date-string length constants — used in _validate_expiry_date to avoid
# magic literals flagged by PLR2004.
_YYYYMM_LEN: int = 6
_YYYYMMDD_LEN: int = 8

# ---------------------------------------------------------------------------
# Bar-size Literal type — derived from the closed set in src.core.const so
# the two stay permanently in sync.  Used as a field type on ContractResult
# and exposed for downstream type annotations.
# ---------------------------------------------------------------------------
BarSizeLiteral = Literal[
    "1 sec",
    "5 secs",
    "10 secs",
    "15 secs",
    "30 secs",
    "1 min",
    "2 mins",
    "3 mins",
    "5 mins",
    "10 mins",
    "15 mins",
    "20 mins",
    "30 mins",
    "1 hour",
    "2 hours",
    "3 hours",
    "4 hours",
    "8 hours",
    "1 day",
    "1 week",
    "1 month",
]


# ---------------------------------------------------------------------------
# Shared field-level validator for symbol safety — applied on every spec.
# ---------------------------------------------------------------------------


def _check_symbol_safety(value: str) -> str:
    """Reject symbols containing filesystem-unsafe characters.

    Raises:
        ValueError: If the symbol contains any character matched by
            _UNSAFE_PATTERN (path separators, null byte, OS-reserved chars).
    """
    if _UNSAFE_PATTERN.search(value):
        raise ValueError(
            f"Symbol contains unsafe characters (path separators, null byte, "
            f"or OS-reserved chars are forbidden): {value!r}"
        )
    return value


# ---------------------------------------------------------------------------
# Shared expiry date validator logic — called from model_validator on
# OptionSpec and FutureSpec after all fields are populated.
# ---------------------------------------------------------------------------


def _validate_expiry_date(last_trade_date: str, allow_expired: bool, symbol: str) -> None:
    """Context-aware past-expiry check for last_trade_date.

    Parses YYYYMM or YYYYMMDD formats and compares against today (UTC).

    - allow_expired=True  (research/archival): past dates are accepted but
      emit a structured INFO log under the [SYSTEM.DATA] domain tag.
    - allow_expired=False (live/execution):   past dates raise ValueError
      immediately, which Pydantic surfaces as a ValidationError.

    Args:
        last_trade_date: The raw string that already passed the regex pattern
            check (guaranteed to be 6 or 8 digits).
        allow_expired:   Flag controlling whether past dates are accepted.
        symbol:          Contract symbol for log context.

    Raises:
        ValueError: When allow_expired=False and the expiry date is in the past.
    """
    today_utc: date = datetime.now(tz=UTC).date()

    if len(last_trade_date) == _YYYYMM_LEN:
        # YYYYMM — treat as the first day of that month for comparison
        try:
            expiry = date(int(last_trade_date[:4]), int(last_trade_date[4:6]), 1)
        except ValueError as exc:
            raise ValueError(f"last_trade_date {last_trade_date!r} is not a valid YYYYMM value: {exc}") from exc
    else:
        # YYYYMMDD
        try:
            expiry = date(
                int(last_trade_date[:4]),
                int(last_trade_date[4:6]),
                int(last_trade_date[6:8]),
            )
        except ValueError as exc:
            raise ValueError(f"last_trade_date {last_trade_date!r} is not a valid YYYYMMDD value: {exc}") from exc

    if expiry < today_utc:
        if allow_expired:
            logger.info(
                "Historical archive extraction: contract %r last_trade_date %r "
                "is in the past (allow_expired=True). Proceeding for research context.",
                symbol,
                last_trade_date,
                extra={"domain": "[SYSTEM.DATA]"},
            )
        else:
            raise ValueError(
                f"last_trade_date {last_trade_date!r} is in the past and "
                f"allow_expired=False. Past expiry dates are forbidden in "
                f"live/execution context."
            )


# ---------------------------------------------------------------------------
# EquitySpec
# ---------------------------------------------------------------------------


class EquitySpec(BaseModel):
    """Equity (STK) contract specification.

    Enforces:
    - symbol: 1-10 chars, no filesystem-unsafe characters.
    - exchange / primary_exchange: non-empty strings.
    - currency: exactly 3 uppercase ASCII letters (ISO 4217).
    - sec_type: fixed Literal "STK" -- drives discriminated union dispatch.
    """

    model_config = {"strict": True}

    sec_type: Literal["STK"] = "STK"
    symbol: str = Field(min_length=1, max_length=10)
    exchange: str = Field(min_length=1)
    primary_exchange: str = Field(min_length=1)
    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, v: str) -> str:
        return _check_symbol_safety(v)


# ---------------------------------------------------------------------------
# OptionSpec
# ---------------------------------------------------------------------------


class OptionSpec(BaseModel):
    """Options (OPT) contract specification.

    Enforces:
    - symbol: 1-10 chars, no filesystem-unsafe characters.
    - exchange: non-empty string.
    - currency: exactly 3 uppercase ASCII letters (ISO 4217).
    - strike: 0.01-99999.99 (no sub-penny fractions allowed).
    - right: "C" or "P".
    - last_trade_date: YYYYMM or YYYYMMDD format.
    - multiplier: positive integer as a string (e.g. "100").
    - allow_expired: controls past-expiry validation mode.
      True  -> research/archival: log INFO, accept.
      False -> live/execution: raise ValidationError immediately.
    """

    model_config = {"strict": True}

    sec_type: Literal["OPT"] = "OPT"
    symbol: str = Field(min_length=1, max_length=10)
    exchange: str = Field(min_length=1)
    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    strike: float = Field(ge=0.01, le=99999.99)
    right: Literal["C", "P"]
    last_trade_date: str = Field(pattern=r"^\d{6}(\d{2})?$")
    multiplier: str = Field(pattern=r"^\d+$")
    allow_expired: bool = True

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, v: str) -> str:
        return _check_symbol_safety(v)

    @model_validator(mode="after")
    def _validate_expiry(self) -> OptionSpec:
        """Apply context-aware expiry check after all fields are populated."""
        _validate_expiry_date(
            last_trade_date=self.last_trade_date,
            allow_expired=self.allow_expired,
            symbol=self.symbol,
        )
        return self


# ---------------------------------------------------------------------------
# FutureSpec
# ---------------------------------------------------------------------------


class FutureSpec(BaseModel):
    """Futures (FUT) contract specification.

    Enforces:
    - symbol: 1-10 chars, no filesystem-unsafe characters.
    - exchange: non-empty string.
    - currency: exactly 3 uppercase ASCII letters (ISO 4217).
    - last_trade_date: YYYYMM or YYYYMMDD format.
    - multiplier: positive integer as a string (e.g. "50").
    - allow_expired: controls past-expiry validation mode.
      True  -> research/archival: log INFO, accept.
      False -> live/execution: raise ValidationError immediately.
    """

    model_config = {"strict": True}

    sec_type: Literal["FUT"] = "FUT"
    symbol: str = Field(min_length=1, max_length=10)
    exchange: str = Field(min_length=1)
    currency: str = Field(min_length=3, max_length=3, pattern=r"^[A-Z]{3}$")
    last_trade_date: str = Field(pattern=r"^\d{6}(\d{2})?$")
    multiplier: str = Field(pattern=r"^\d+$")
    allow_expired: bool = True

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, v: str) -> str:
        return _check_symbol_safety(v)

    @model_validator(mode="after")
    def _validate_expiry(self) -> FutureSpec:
        """Apply context-aware expiry check after all fields are populated."""
        _validate_expiry_date(
            last_trade_date=self.last_trade_date,
            allow_expired=self.allow_expired,
            symbol=self.symbol,
        )
        return self


# ---------------------------------------------------------------------------
# ContractSpec — discriminated union
# ---------------------------------------------------------------------------

ContractSpec = Annotated[
    EquitySpec | OptionSpec | FutureSpec,
    Field(discriminator="sec_type"),
]
"""Discriminated union over all supported IBKR contract types.

Pydantic dispatches to the correct concrete model based on the value of
the ``sec_type`` field:
  - ``"STK"`` → EquitySpec
  - ``"OPT"`` → OptionSpec
  - ``"FUT"`` → FutureSpec

Usage::

    from pydantic import TypeAdapter
    adapter: TypeAdapter[ContractSpec] = TypeAdapter(ContractSpec)
    spec = adapter.validate_python({"sec_type": "STK", "symbol": "AAPL", ...})
"""


# ---------------------------------------------------------------------------
# ContractResult
# ---------------------------------------------------------------------------


class ContractResult(BaseModel):
    """Per-contract result returned by HistoricalDownloader.download().

    Attributes:
        symbol:          Ticker symbol of the downloaded contract.
        sec_type:        Asset class string ("STK", "OPT", "FUT").
        bar_size:        IBKR barSizeSetting string (member of VALID_BAR_SIZES).
        status:          Outcome — "success", "partial", "failed", or "skipped".
        bars_downloaded: Count of OHLCV bars successfully written.
        error_message:   Human-readable error description when status != "success".
    """

    model_config = {"strict": True}

    symbol: str
    sec_type: str
    bar_size: str
    status: Literal["success", "partial", "failed", "skipped"]
    bars_downloaded: int = 0
    error_message: str | None = None

    @field_validator("bar_size")
    @classmethod
    def _validate_bar_size(cls, v: str, info: ValidationInfo) -> str:  # noqa: ARG003
        """Reject bar_size values outside the closed IBKR-supported set."""
        if v not in VALID_BAR_SIZES:
            raise ValueError(
                f"bar_size {v!r} is not a valid IBKR barSizeSetting. Valid values: {sorted(VALID_BAR_SIZES)}"
            )
        return v


# ---------------------------------------------------------------------------
# BatchResult
# ---------------------------------------------------------------------------


class BatchResult(BaseModel):
    """Summary result returned by HistoricalDownloader.download_batch().

    Attributes:
        total_contracts: Total number of contracts processed (including failures).
        results:         One ContractResult per contract, in submission order.
    """

    model_config = {"strict": True}

    total_contracts: int
    results: list[ContractResult]


# ---------------------------------------------------------------------------
# Symbol validation — standalone function used by download_service.py and
# CLI commands that don't need a full StandaloneDownloadService instance
# (and therefore should not pull in the ibapi dependency chain).
# ---------------------------------------------------------------------------

# Symbol length constraints — kept in sync with EquitySpec field limits.
_SYMBOL_MIN_LENGTH: int = 1
_SYMBOL_MAX_LENGTH: int = 10


def validate_symbols(raw_symbols: str) -> list[str]:
    """Parse, strip, and validate a comma-separated symbol string.

    Applies the same safety constraints used by ``EquitySpec``: 1-10
    characters, no filesystem-unsafe characters (path separators, null
    byte, OS-reserved chars).

    Parameters
    ----------
    raw_symbols : str
        Comma-separated string (e.g. ``"AAPL, MSFT, GOOG"``).

    Returns
    -------
    list[str]
        List of validated, stripped symbol strings.

    Raises
    ------
    ValueError
        If any token fails validation.  The exception message includes
        all offending tokens for a single-pass error report.
    """
    tokens: list[str] = [token.strip() for token in raw_symbols.split(",")]

    # Collect all violations in a single pass for comprehensive reporting.
    errors: list[str] = []
    valid_symbols: list[str] = []

    for idx, token in enumerate(tokens):
        # Reject empty tokens after stripping.
        if not token:
            errors.append(f"Token at position {idx + 1} is empty after stripping whitespace")
            continue

        # Reject tokens that are too short or too long.
        if len(token) < _SYMBOL_MIN_LENGTH or len(token) > _SYMBOL_MAX_LENGTH:
            errors.append(
                f"Symbol {token!r} at position {idx + 1} must be "
                f"{_SYMBOL_MIN_LENGTH}-{_SYMBOL_MAX_LENGTH} characters "
                f"(got {len(token)})"
            )
            continue

        # Reject tokens containing filesystem-unsafe characters.
        unsafe_match = _UNSAFE_PATTERN.search(token)
        if unsafe_match:
            errors.append(f"Symbol {token!r} at position {idx + 1} contains unsafe character {unsafe_match.group()!r}")
            continue

        valid_symbols.append(token)

    if errors:
        error_detail = "; ".join(errors)
        raise ValueError(f"Symbol validation failed ({len(errors)} error(s)): {error_detail}")

    return valid_symbols
