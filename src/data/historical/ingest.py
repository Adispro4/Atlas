"""User-sourced OHLCV data import — parsing, validation, and Parquet storage.

Provides :class:`DataIngester`, :class:`IngestConfig`, :class:`IngestResult`,
and :data:`ALIAS_TABLE` for importing external CSV/TSV/Excel files into the
project's canonical Parquet storage format.  Output is byte-for-byte
indistinguishable from IBKR-downloaded data when consumed by downstream
modules.

No imports from ``src/live/``, ``src/backtest/``, or ``src/dashboard/``.
"""

from __future__ import annotations

import logging
import sqlite3  # noqa: F401 — documents sqlite3.DatabaseError as propagating exception from ingest()
import zipfile
from dataclasses import dataclass, field, replace
from datetime import UTC, date
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Never
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, field_validator

from src.core.bar_checks import BarChecker
from src.core.config import DataConfig
from src.data.historical import import_checks as checks
from src.data.historical.import_preview import ImportPreview, bar_rows, bar_time
from src.data.historical.import_validation import OhlcvValidator
from src.data.historical.metadata import currency_conflict
from src.data.historical.providers import check_provider


if TYPE_CHECKING:
    from src.data.historical.metadata import MetadataIndex
    from src.data.historical.normalizer import DataNormalizer, NormalizationResult
    from src.data.historical.parquet_store import ParquetStore

__all__: list[str] = [
    "ALIAS_TABLE",
    "DataIngester",
    "IngestConfig",
    "IngestResult",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_DELIMITER_SAMPLE_LINES: int = 10
"""Max non-empty lines read when auto-detecting a delimiter."""

_MIN_DELIMITER_COLUMNS: int = 2
"""Minimum column count for a delimiter candidate to be considered valid."""


# ---------------------------------------------------------------------------
# Pydantic trust-boundary model — validates all external CLI / API input.
# ---------------------------------------------------------------------------


class IngestConfig(BaseModel):
    """Validated configuration for a single data import operation.

    Trust-boundary model: ``strict=True``, all external CLI input validated
    here before any file I/O occurs.
    """

    model_config = {"strict": True}

    file_path: Path
    symbol: str = Field(min_length=1, max_length=10)
    bar_size: str
    sec_type: str = Field(default="STK")
    exchange: str = Field(default="SMART", min_length=1)
    currency: str | None = Field(
        default=None,
        min_length=3,
        max_length=3,
        pattern=r"^[A-Z]{3}$",
    )
    timezone: str | None = None
    delimiter: str | None = None
    provider: str | None = None
    preset: Literal["auto", "databento"] = "auto"
    file_symbol: str | None = None
    date_order: Literal["dmy", "mdy"] | None = None
    splits: tuple[tuple[date, float], ...] = ()
    official_daily: bool = False
    overlap_policy: Literal["reject", "merge", "overwrite"] = "reject"
    skip_normalize: bool = False

    # Column overrides (None = use alias table)
    timestamp_col: str | None = None
    open_col: str | None = None
    high_col: str | None = None
    low_col: str | None = None
    close_col: str | None = None
    volume_col: str | None = None

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, v: str) -> str:
        """Reject filesystem-unsafe characters (reuse ``models._UNSAFE_PATTERN``)."""
        from src.data.historical.models import _UNSAFE_PATTERN

        if _UNSAFE_PATTERN.search(v):
            raise ValueError(f"Symbol contains unsafe characters: {v!r}")
        return v

    @field_validator("provider")
    @classmethod
    def _validate_provider(cls, v: str | None) -> str | None:
        return v if v is None else check_provider(v)

    @field_validator("bar_size")
    @classmethod
    def _validate_bar_size(cls, v: str) -> str:
        """Reject bar sizes not in the canonical ``VALID_BAR_SIZES`` set."""
        from src.core.const import VALID_BAR_SIZES

        if v not in VALID_BAR_SIZES:
            raise ValueError(f"bar_size {v!r} not in VALID_BAR_SIZES. Valid: {sorted(VALID_BAR_SIZES)}")
        return v

    @field_validator("delimiter")
    @classmethod
    def _validate_delimiter(cls, v: str | None) -> str | None:
        """Accept ``None``, ``'auto'``, or a single character; reject all else."""
        if v is None:
            return v
        if v == "auto":
            return v
        if len(v) != 1:
            raise ValueError(f"delimiter must be a single character or 'auto', got {v!r}")
        return v

    @field_validator("sec_type")
    @classmethod
    def _validate_sec_type(cls, v: str) -> str:
        """Restrict sec_type to the five supported asset classes."""
        allowed = {"STK", "OPT", "FUT", "CASH", "IDX"}
        if v not in allowed:
            raise ValueError(f"sec_type must be one of {sorted(allowed)}, got {v!r}")
        return v


# ---------------------------------------------------------------------------
# Frozen result dataclass — output only, not a trust-boundary model.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IngestResult:
    """Outcome of a single data import operation.

    Not a trust-boundary model — output only, hence :func:`dataclass` rather
    than :class:`~pydantic.BaseModel`.
    """

    success: bool
    rows_imported: int = 0
    rows_rejected: int = 0
    parquet_path: Path | None = None
    normalization_result: NormalizationResult | None = None
    warnings: list[str] = field(default_factory=list)
    error_message: str | None = None
    preview: ImportPreview | None = None


# ---------------------------------------------------------------------------
# Vendor column-name alias table — case-insensitive lookup.
#
# All keys are lowercase.  Callers lowercase the input header before lookup.
# The ``"adj_close"`` sentinel triggers adjusted-close preference logic in
# ``_resolve_columns()``: when both ``"close"`` and ``"adj_close"`` mappings
# are found, ``"adj_close"`` wins and the raw close column is discarded.
# ---------------------------------------------------------------------------

ALIAS_TABLE: dict[str, str] = {
    # timestamp aliases
    "date": "timestamp",
    "datetime": "timestamp",
    "time": "timestamp",
    "timestamp": "timestamp",
    # open aliases
    "open": "open",
    "o": "open",
    "open_price": "open",
    # high aliases
    "high": "high",
    "h": "high",
    "high_price": "high",
    # low aliases
    "low": "low",
    "l": "low",
    "low_price": "low",
    # close aliases (non-adjusted)
    "close": "close",
    "c": "close",
    "close_price": "close",
    # close aliases (adjusted → sentinel for preference logic)
    "adj close": "adj_close",
    "adj_close": "adj_close",
    "adjusted_close": "adj_close",
    # volume aliases
    "volume": "volume",
    "vol": "volume",
    "v": "volume",
}


# ---------------------------------------------------------------------------
# Column resolution constants.
# ---------------------------------------------------------------------------

_DATABENTO_COLUMNS: dict[str, str] = {
    "timestamp_col": "ts_event",
    "open_col": "open",
    "high_col": "high",
    "low_col": "low",
    "close_col": "close",
    "volume_col": "volume",
}

_ADJUSTED_ALIASES: frozenset[str] = frozenset(name for name, target in ALIAS_TABLE.items() if target == "adj_close")

_EXTENSIONS: tuple[str, ...] = (".csv", ".tsv", ".xlsx", ".parquet")

_EXCHANGE_TIMEZONE = "America/New_York"

_FILE_ADJUSTED = "adjusted for splits and dividends by the file"

_CANONICAL_FIELDS: tuple[str, ...] = ("timestamp", "open", "high", "low", "close", "volume")
"""The six required canonical column names after resolution."""

_OVERRIDE_ATTRS: tuple[tuple[str, str], ...] = (
    ("timestamp_col", "timestamp"),
    ("open_col", "open"),
    ("high_col", "high"),
    ("low_col", "low"),
    ("close_col", "close"),
    ("volume_col", "volume"),
)
"""Mapping from :class:`IngestConfig` override attribute names to canonical field names."""


# ---------------------------------------------------------------------------
# DataIngester - orchestration class (methods added in Layers 1-3).
# ---------------------------------------------------------------------------


class DataIngester(OhlcvValidator):
    """Parses, validates, and stores user-sourced OHLCV data.

    Composes :class:`ParquetStore`, :class:`MetadataIndex`, and optionally
    :class:`DataNormalizer`.  All dependencies injected via constructor — no
    global singletons.

    *store* is the store of the provider. *reference* holds IBKR's prices, which
    are only read, to notice prices in another unit. *metadata* may be ``None``
    for ``inspect()``, which writes nothing.
    """

    def __init__(
        self,
        store: ParquetStore,
        metadata: MetadataIndex | None,
        normalizer: DataNormalizer | None = None,
        *,
        reference: ParquetStore | None = None,
        data: DataConfig | None = None,
    ) -> None:
        self._store = store
        self._reference = reference
        self._data = data or DataConfig()
        self._metadata = metadata
        self._normalizer = normalizer
        self._overwrite_backup_path: Path | None = None
        if normalizer is None and metadata is not None:
            logger.warning(
                "DataIngester created without DataNormalizer — post-import normalization will be skipped",
                extra=_DOMAIN,
            )

    # ------------------------------------------------------------------
    # File parsing (Layer 1)
    # ------------------------------------------------------------------

    def _detect_delimiter(self, file_path: Path) -> str:
        """Auto-detect delimiter from first 10 non-empty lines.

        Tests four candidates in fixed priority order: comma, tab,
        semicolon, pipe.  Each candidate must produce an identical column
        count ≥ 2 across all sampled lines to be accepted.

        Args:
            file_path: Path to the text file to probe.

        Returns:
            The winning single-character delimiter.

        Raises:
            ValueError: If no candidate produces consistent columns.
        """
        lines: list[str] = []
        with open(file_path, encoding="utf-8-sig") as f:
            for raw_line in f:
                stripped = raw_line.strip()
                if stripped:
                    lines.append(stripped)
                    if len(lines) >= _DELIMITER_SAMPLE_LINES:
                        break

        # Priority order: comma > tab > semicolon > pipe
        candidates: list[tuple[str, str]] = [
            (",", "comma"),
            ("\t", "tab"),
            (";", "semicolon"),
            ("|", "pipe"),
        ]

        for char, _ in candidates:
            counts = [len(line.split(char)) for line in lines]
            if counts and counts[0] >= _MIN_DELIMITER_COLUMNS and len(set(counts)) == 1:
                return char

        raise ValueError("No reliable delimiter detected from candidates: comma, tab, semicolon, pipe")

    def _parse_file(self, config: IngestConfig, *, as_text: bool = False) -> pd.DataFrame:
        """Parse CSV/TSV/Excel into a raw :class:`~pandas.DataFrame`.

        Dispatches by file extension (case-insensitive):

        * ``.csv`` / ``.tsv`` → :func:`pandas.read_csv` with encoding
          fallback chain ``utf-8-sig`` → ``latin-1``.
        * ``.xlsx`` → :func:`pandas.read_excel` with lazy ``openpyxl``
          import.

        Args:
            config: Validated :class:`IngestConfig` with at least
                ``file_path`` and optional ``delimiter`` populated.

        Returns:
            Raw DataFrame with original column headers (no resolution
            or validation applied yet).

        Raises:
            ValueError: On unsupported extension, empty file, encoding
                failure, ragged CSV rows, invalid Excel format, or
                delimiter misconfiguration.
        """
        file_path = config.file_path
        suffix = file_path.suffix.lower()

        # --- Reject unsupported extensions ---
        if suffix not in _EXTENSIONS:
            raise ValueError(f"Unsupported file extension '{suffix}'. Supported: {', '.join(_EXTENSIONS)}")

        # --- Reject empty files (0 bytes) ---
        if file_path.stat().st_size == 0:
            raise ValueError("Input file contains no data rows")

        # --- Dispatch by format ---
        if suffix in (".csv", ".tsv"):
            df = self._read_text_file(config, suffix, as_text=as_text)
        elif suffix == ".parquet":
            df = self._read_parquet_file(config)
        else:
            df = self._read_excel_file(config)

        # --- Reject headers-only files ---
        if len(df) == 0:
            raise ValueError("Input file contains no data rows")

        return df

    def _read_text_file(self, config: IngestConfig, suffix: str, *, as_text: bool = False) -> pd.DataFrame:
        """Read a CSV or TSV file with delimiter resolution and encoding fallback.

        Encoding chain: ``utf-8-sig`` → ``latin-1``.  If the first
        encoding raises :class:`UnicodeDecodeError`, the second is
        attempted.  :class:`pandas.errors.ParserError` is wrapped
        immediately (ragged rows are not an encoding issue).
        """
        file_path = config.file_path
        delimiter = self._delimiter(config, suffix)

        # Encoding fallback chain: utf-8-sig → latin-1
        df: pd.DataFrame | None = None
        for encoding in ("utf-8-sig", "latin-1"):
            try:
                df = pd.read_csv(
                    file_path,
                    sep=delimiter,
                    encoding=encoding,
                    header=0,
                    dtype=str if as_text else None,
                )
                break
            except UnicodeDecodeError:
                continue
            except pd.errors.ParserError as exc:
                raise ValueError(f"CSV parsing error at {file_path.resolve()}: {exc}") from exc

        if df is None:
            raise ValueError(f"Cannot decode file as UTF-8 or Latin-1: {file_path.resolve()}")

        return df

    def _delimiter(self, config: IngestConfig, suffix: str) -> str:
        """The column separator of a text file, and ``""`` for other files."""
        if suffix not in (".csv", ".tsv"):
            return ""
        if config.delimiter is None:
            return "," if suffix == ".csv" else "\t"
        return self._detect_delimiter(config.file_path) if config.delimiter == "auto" else config.delimiter

    def _read_parquet_file(self, config: IngestConfig) -> pd.DataFrame:
        """Read a Parquet file. A named index, such as ``ts_event``, becomes a column."""
        if config.delimiter is not None:
            raise ValueError("Delimiter configuration is not applicable to Parquet files")
        try:
            df = pd.read_parquet(config.file_path)
        except (ValueError, KeyError) as exc:
            raise ValueError(f"Invalid Parquet file: {exc}") from exc
        if df.index.name is not None:
            df = df.reset_index()
        return df.reset_index(drop=True)

    def _read_excel_file(self, config: IngestConfig) -> pd.DataFrame:
        """Read an Excel (``.xlsx``) file via ``openpyxl``.

        Uses first sheet only.  Logs at INFO if multiple sheets exist.
        Rejects any delimiter configuration (including ``"auto"``).
        """
        file_path = config.file_path

        # Reject delimiter flag for Excel files
        if config.delimiter is not None:
            raise ValueError("Delimiter configuration is not applicable to Excel files")

        # Lazy import openpyxl — clear message if missing
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            raise ValueError("Excel support requires openpyxl. Install with: uv pip install openpyxl") from None

        try:
            with pd.ExcelFile(file_path, engine="openpyxl") as xls:
                sheet_names = xls.sheet_names
                if len(sheet_names) > 1:
                    logger.info(
                        "Excel file has %d sheets, using first: %s",
                        len(sheet_names),
                        sheet_names[0],
                        extra=_DOMAIN,
                    )
                return pd.read_excel(xls, sheet_name=0, header=0)
        except ValueError:
            raise
        except (zipfile.BadZipFile, KeyError) as exc:
            raise ValueError(f"Invalid Excel file: {exc}") from exc

    # ------------------------------------------------------------------
    # Column resolution (Layer 1)
    # ------------------------------------------------------------------

    def _resolve_columns(
        self,
        df: pd.DataFrame,
        config: IngestConfig,
    ) -> pd.DataFrame:
        """Apply alias table and CLI overrides to produce canonical columns.

        Resolution phases:

        1. Strip leading/trailing whitespace from all input headers.
        2. Apply CLI overrides — each non-``None`` override is verified
           to exist in the file headers and maps directly to its
           canonical name.  Overridden fields skip alias table lookup.
        3. For remaining canonical fields, lowercase each input header
           and look up in :data:`ALIAS_TABLE`.
        4. Adjusted-close preference: when **both** a non-adjusted
           close alias and an adjusted close alias are present (and
           close is not overridden), the adjusted close column is
           mapped to canonical ``close``; the non-adjusted column is
           discarded with an INFO log.
        5. Columns that would alias-resolve to an overridden canonical
           field are silently dropped (not an ambiguity trigger).

        Args:
            df: Raw DataFrame from :meth:`_parse_file`.
            config: Validated :class:`IngestConfig` with optional
                column override fields.

        Returns:
            DataFrame with exactly the six canonical columns
            (``timestamp``, ``open``, ``high``, ``low``, ``close``,
            ``volume``), renamed from their original input names.

        Raises:
            ValueError: If an override column does not exist in the
                file headers, if any required canonical field cannot be
                resolved, or if two input columns resolve to the same
                canonical name.
        """
        # Phase 1: strip whitespace from headers
        df = df.rename(columns=lambda c: c.strip() if isinstance(c, str) else c)
        resolved = self._map_columns(df, config)

        # Phase 8: select and rename to canonical ordering
        canonical_to_input = {c: i for i, c in resolved.items()}
        selected = [canonical_to_input[c] for c in _CANONICAL_FIELDS]
        result = df[selected].copy()
        rename_map = {canonical_to_input[c]: c for c in _CANONICAL_FIELDS}
        return result.rename(columns=rename_map)

    def _map_columns(self, df: pd.DataFrame, config: IngestConfig) -> dict[str, str]:
        """Which column of the file is which field. Raises ``ValueError`` if a field is missing or ambiguous."""
        available_cols: list[str] = sorted(df.columns.tolist())

        # Phase 2: CLI overrides (skip alias table for these)
        resolved, overridden_canonicals = self._apply_overrides(df, config, available_cols)

        # Phase 3: alias table lookup for non-overridden fields
        alias_matches = self._collect_alias_matches(df, resolved, overridden_canonicals)

        # Phase 4: adjusted-close preference (Req 2 AC2)
        self._apply_adjusted_close_preference(alias_matches)

        # Phase 5: ambiguity check — two+ columns mapping to same canonical
        for canonical, cols in alias_matches.items():
            if len(cols) > 1:
                raise ValueError(f"Multiple columns map to '{canonical}': {cols}")

        # Phase 6: merge alias matches into resolved mapping
        for canonical, cols in alias_matches.items():
            resolved[cols[0]] = canonical

        # Phase 7: check for unresolved required fields
        resolved_canonicals = set(resolved.values())
        unresolved = [f for f in _CANONICAL_FIELDS if f not in resolved_canonicals]
        if unresolved:
            raise ValueError(f"Cannot resolve columns: {unresolved}. Available: {available_cols}")

        return resolved

    @staticmethod
    def _apply_overrides(
        df: pd.DataFrame,
        config: IngestConfig,
        available_cols: list[str],
    ) -> tuple[dict[str, str], set[str]]:
        """Validate and apply CLI column overrides.

        Returns:
            Tuple of (resolved mapping, set of overridden canonical names).
        """
        resolved: dict[str, str] = {}
        overridden_canonicals: set[str] = set()

        for attr, canonical in _OVERRIDE_ATTRS:
            override: str | None = getattr(config, attr)
            if override is not None:
                if override not in df.columns:
                    raise ValueError(f"Override column '{override}' not found. Available: {available_cols}")
                resolved[override] = canonical
                overridden_canonicals.add(canonical)

        return resolved, overridden_canonicals

    @staticmethod
    def _collect_alias_matches(
        df: pd.DataFrame,
        resolved: dict[str, str],
        overridden_canonicals: set[str],
    ) -> dict[str, list[str]]:
        """Lowercase each header and look up in :data:`ALIAS_TABLE`.

        Columns already in *resolved* (via overrides) and columns whose
        canonical target is overridden are silently skipped.

        Returns:
            Dict mapping alias target (``"open"``, ``"adj_close"``, etc.)
            to the list of input column names that matched.
        """
        alias_matches: dict[str, list[str]] = {}

        for col in df.columns:
            if col in resolved:
                continue
            lowered = col.lower() if isinstance(col, str) else str(col).lower()
            if lowered not in ALIAS_TABLE:
                continue

            alias_target: str = ALIAS_TABLE[lowered]
            effective_canonical = "close" if alias_target == "adj_close" else alias_target

            if effective_canonical in overridden_canonicals:
                continue

            alias_matches.setdefault(alias_target, []).append(col)

        return alias_matches

    @staticmethod
    def _apply_adjusted_close_preference(
        alias_matches: dict[str, list[str]],
    ) -> None:
        """Promote adjusted-close to canonical close when both are present.

        Mutates *alias_matches* in place.  Logs at INFO when the
        preference fires.
        """
        has_close = bool(alias_matches.get("close"))
        has_adj_close = bool(alias_matches.get("adj_close"))

        if has_close and has_adj_close:
            logger.info(
                "Adjusted close column(s) %s preferred over non-adjusted close column(s) %s",
                alias_matches["adj_close"],
                alias_matches["close"],
                extra=_DOMAIN,
            )
            alias_matches["close"] = alias_matches.pop("adj_close")
        elif has_adj_close:
            alias_matches["close"] = alias_matches.pop("adj_close")

        alias_matches.pop("adj_close", None)

    # ------------------------------------------------------------------
    # Timestamp parsing (Layer 1)
    # ------------------------------------------------------------------

    def _parse_timestamps(
        self,
        df: pd.DataFrame,
        config: IngestConfig,
    ) -> pd.DatetimeIndex:
        """Parse the ``timestamp`` column into a UTC-aware :class:`~pandas.DatetimeIndex`.

        Format detection order:

        1. Numeric Unix epoch seconds (int/float) — checked first.
        2. ISO 8601 (preserving natural awareness — offsets kept, naive kept).
        3. Common string formats: ``YYYY-MM-DD HH:MM:SS``, ``YYYYMMDD``,
           ``MM/DD/YYYY``.

        Timezone handling:

        * Aware inputs (offsets present) → convert to UTC.  If ``config.timezone``
          is also set, log WARNING and ignore the flag.
        * Naive inputs + ``config.timezone`` → localize via :mod:`zoneinfo`, convert
          to UTC.  DST fall-back ambiguity raises :class:`ValueError`.
        * Naive inputs + no timezone → :class:`ValueError`.
        * Mixed aware/naive → :class:`ValueError`.

        All timestamps are truncated to whole-second precision before return.

        Args:
            df: DataFrame with a ``timestamp`` column (raw strings or numerics).
            config: Validated :class:`IngestConfig`.

        Returns:
            UTC-aware ``pd.DatetimeIndex`` with second-level precision.

        Raises:
            ValueError: On unparseable values, missing timezone info, invalid
                IANA identifier, DST ambiguity, or mixed aware/naive data.
        """
        col = df["timestamp"]

        # ----------------------------------------------------------
        # Path A: All values are numeric → Unix epoch seconds
        # ----------------------------------------------------------
        if self._is_numeric_column(col):
            col = checks.read_stamp_numbers(col, config.preset)
            if col.dt.tz is not None:
                return pd.DatetimeIndex(col).tz_convert("UTC").floor("s")

        # ----------------------------------------------------------
        # Path B: String-based parsing with format detection
        # ----------------------------------------------------------
        parsed = self._try_parse_string_timestamps(checks.apply_date_order(col, config.date_order))

        # ----------------------------------------------------------
        # Timezone awareness classification
        # ----------------------------------------------------------
        is_aware = hasattr(parsed.dtype, "tz") and parsed.dtype.tz is not None

        if is_aware:
            # All timestamps are timezone-aware → convert to UTC
            if config.timezone is not None:
                logger.warning(
                    "--timezone flag ignored: all timestamps contain explicit offsets",
                    extra=_DOMAIN,
                )
            result_index = pd.DatetimeIndex(parsed).tz_convert("UTC")
            return result_index.floor("s")

        # All naive → need timezone from config
        if config.timezone is None:
            raise ValueError(
                "Timestamps are timezone-naive. Provide --timezone flag "
                "with IANA timezone identifier (e.g., US/Eastern)."
            )
        return self._localize_naive_to_utc(parsed, config.timezone)

    # ------------------------------------------------------------------
    # Timestamp parsing helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_numeric_column(col: pd.Series) -> bool:
        """Return ``True`` if *col* has a numeric dtype (int, float, unsigned).

        Only columns with actual numeric dtypes are treated as Unix epoch
        seconds.  String columns whose values happen to be all-digit
        (e.g. ``"20240115"``) are NOT treated as numeric — they go
        through the string format detection path instead.
        """
        return col.dtype.kind in ("i", "f", "u")

    _MAX_FAILURE_SAMPLES: int = 10
    """Maximum unparseable timestamp samples to include in error messages."""

    @classmethod
    def _try_parse_string_timestamps(cls, col: pd.Series) -> pd.Series:
        """Attempt multiple datetime formats, returning a Series of Timestamps.

        Probes individual values **first** to detect mixed aware/naive
        (rejected immediately).  Then uses batch ``pd.to_datetime`` for
        speed.

        Raises :class:`ValueError` with sample details if any values
        resist all format attempts, or if mixed aware/naive is detected.
        """
        # Step 0: Probe individual values for awareness classification.
        # Must happen BEFORE batch parsing because pandas ISO8601 silently
        # converts mixed aware/naive to UTC, hiding the issue.
        n_aware, n_naive = cls._probe_awareness(col)

        if n_aware > 0 and n_naive > 0:
            raise ValueError("Mixed timezone-aware and timezone-naive timestamps not supported")

        # All aware → ISO 8601 with utc=True (handles mixed offsets)
        if n_aware > 0 and n_naive == 0:
            try:
                return pd.to_datetime(col, utc=True, format="ISO8601")
            except (ValueError, TypeError):
                pass

        # Attempt 1: ISO 8601 without utc (all-naive ISO or uniform-offset)
        try:
            result = pd.to_datetime(col, format="ISO8601")
            if hasattr(result.dtype, "tz") or result.dtype.kind == "M":
                return result
        except (ValueError, TypeError):
            pass

        # Attempt 2: Common string formats (produces naive timestamps)
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y%m%d", "%m/%d/%Y"):
            try:
                return pd.to_datetime(col, format=fmt)
            except (ValueError, TypeError):
                continue

        # Attempt 3: Let pandas infer (last resort, produces naive)
        try:
            return pd.to_datetime(col, format="mixed", dayfirst=False)
        except (ValueError, TypeError):
            pass

        # All formats failed — collect failure samples and raise
        cls._raise_unparseable_error(col)
        raise AssertionError("unreachable")  # pragma: no cover

    @staticmethod
    def _probe_awareness(col: pd.Series) -> tuple[int, int]:
        """Count timezone-aware and timezone-naive values by probing individually.

        Returns:
            Tuple of (n_aware, n_naive).  Values that cannot be parsed
            as timestamps are skipped (they'll be caught by format
            detection later).
        """
        n_aware = 0
        n_naive = 0
        for val in col:
            try:
                ts = pd.Timestamp(str(val).strip())
                if ts.tzinfo is not None and ts.utcoffset() is not None:
                    n_aware += 1
                else:
                    n_naive += 1
            except (ValueError, TypeError, OverflowError):
                continue
        return n_aware, n_naive

    @classmethod
    def _raise_unparseable_error(cls, col: pd.Series) -> Never:
        """Collect unparseable timestamp samples and raise :class:`ValueError`."""
        failures: list[str] = []
        for idx, val in col.items():
            try:
                pd.to_datetime(val)
            except (ValueError, TypeError):
                failures.append(f"  line {int(str(idx)) + 2}: {val!r}")
            if len(failures) >= cls._MAX_FAILURE_SAMPLES:
                break

        total_failures = 0
        for val in col.values:
            try:
                pd.to_datetime(val)
            except (ValueError, TypeError):
                total_failures += 1

        sample_text = "\n".join(failures)
        raise ValueError(
            f"{total_failures} unparseable timestamps. "
            f"First {min(len(failures), cls._MAX_FAILURE_SAMPLES)}:\n{sample_text}"
        )

    @staticmethod
    def _localize_naive_to_utc(
        parsed: pd.Series,
        timezone_str: str,
    ) -> pd.DatetimeIndex:
        """Localize timezone-naive timestamps and convert to UTC.

        Args:
            parsed: Series of naive :class:`~pandas.Timestamp` values.
            timezone_str: IANA timezone identifier (e.g. ``"US/Eastern"``).

        Returns:
            UTC-aware ``pd.DatetimeIndex`` truncated to whole seconds.

        Raises:
            ValueError: On invalid IANA name, DST fall-back ambiguity.
        """
        try:
            ZoneInfo(timezone_str)
        except (ZoneInfoNotFoundError, KeyError):
            raise ValueError(f"Invalid timezone: '{timezone_str}'") from None

        naive_index = pd.DatetimeIndex(parsed)
        try:
            localized = naive_index.tz_localize(timezone_str, ambiguous="raise")
        except Exception as exc:
            # pandas raises pytz.exceptions.AmbiguousTimeError or a similar
            # exception depending on the timezone backend.  Match by name
            # to avoid a hard dependency on pytz.
            if "Ambiguous" in type(exc).__name__ or "ambiguous" in str(exc).lower():
                raise ValueError(
                    f"Ambiguous timestamps during DST fall-back transition in timezone '{timezone_str}': {exc}"
                ) from None
            raise

        return localized.tz_convert("UTC").floor("s")

    # ------------------------------------------------------------------
    # Overlap policy (Layer 2)
    # ------------------------------------------------------------------

    def _apply_overlap_policy(
        self,
        config: IngestConfig,
        incoming_df: pd.DataFrame,
    ) -> tuple[pd.DataFrame | None, str | None]:
        """Check overlap policy and return the DataFrame to write.

        Returns:
            ``(df_to_write, error_message)``.  If rejection applies,
            ``df_to_write`` is ``None`` and ``error_message`` describes
            the reason.  On success, ``error_message`` is ``None``.
        """
        has_existing = self._store.exists(config.symbol, config.sec_type, config.bar_size)

        if not has_existing:
            return incoming_df, None

        if config.overlap_policy == "reject":
            return self._reject_overlap(config, incoming_df)

        if config.overlap_policy == "merge":
            return self._merge_overlap(config, incoming_df)

        # overlap_policy == "overwrite"
        return self._overwrite_overlap(config, incoming_df)

    def _reject_overlap(
        self,
        config: IngestConfig,
        incoming_df: pd.DataFrame,
    ) -> tuple[None, str]:
        """Reject when data already exists, including both time ranges in the error."""
        existing_range = self._store.get_existing_range(config.symbol, config.sec_type, config.bar_size)
        if existing_range is not None:
            existing_start, existing_end = existing_range
            existing_range_str = f"{existing_start.isoformat()} to {existing_end.isoformat()}"
        else:
            existing_range_str = "unknown"

        incoming_start = incoming_df.index.min().isoformat()
        incoming_end = incoming_df.index.max().isoformat()

        error = (
            f"Data already exists for {config.symbol}/{config.sec_type}/{config.bar_size}. "
            f"Existing range: {existing_range_str}. "
            f"Imported range: {incoming_start} to {incoming_end}. "
            f"Use --merge or --overwrite."
        )
        return None, error

    def _merge_overlap(
        self,
        config: IngestConfig,
        incoming_df: pd.DataFrame,
    ) -> tuple[pd.DataFrame | None, str | None]:
        """Merge disjoint data; reject if timestamps overlap."""
        existing_df = self._store.read(config.symbol, config.sec_type, config.bar_size)
        if existing_df is None:
            return incoming_df, None

        intersection = existing_df.index.intersection(incoming_df.index)
        if len(intersection) > 0:
            overlap_start = intersection.min().isoformat()
            overlap_end = intersection.max().isoformat()
            error = (
                f"Overlapping timestamps in range [{overlap_start}, {overlap_end}]. "
                f"Use --overwrite to replace entirely."
            )
            return None, error

        merged = pd.concat([existing_df, incoming_df]).sort_index()

        return merged, None

    def _overwrite_overlap(
        self,
        config: IngestConfig,
        incoming_df: pd.DataFrame,
    ) -> tuple[pd.DataFrame, None]:
        """Overwrite existing data with atomic backup-restore.

        Renames the existing Parquet file to ``.bak`` so that the
        caller's generic write step can produce the replacement.  The
        backup is cleaned up after the write succeeds.
        """
        existing_path = self._store.get_file_path(config.symbol, config.sec_type, config.bar_size)
        if existing_path is not None:
            bak_path = existing_path.with_suffix(existing_path.suffix + ".bak")
            existing_path.rename(bak_path)
            self._overwrite_backup_path = bak_path
        else:
            self._overwrite_backup_path = None
        return incoming_df, None

    def _overwrite_with_backup(
        self,
        df: pd.DataFrame,
        symbol: str,
        sec_type: str,
        bar_size: str,
    ) -> Path:
        """Atomic overwrite: backup → write new → delete backup.

        If the new write fails, the ``.bak`` file is restored to its
        original name, preserving the original data.

        Args:
            df:       New DataFrame to write.
            symbol:   Ticker symbol.
            sec_type: Security type.
            bar_size: Bar size string.

        Returns:
            :class:`~pathlib.Path` to the newly written Parquet file.
        """
        existing_path = self._store.get_file_path(symbol, sec_type, bar_size)

        if existing_path is None:
            return self._store.write(df, symbol, sec_type, bar_size)

        # Create backup
        bak_path = existing_path.with_suffix(existing_path.suffix + ".bak")
        existing_path.rename(bak_path)

        try:
            new_path = self._store.write(df, symbol, sec_type, bar_size)
        except Exception:
            # Restore backup on failure
            if bak_path.exists():
                bak_path.rename(existing_path)
            raise

        # Success — remove backup
        if bak_path.exists():
            bak_path.unlink()

        return new_path

    # ------------------------------------------------------------------
    # Orchestration (Layer 3)
    # ------------------------------------------------------------------

    def inspect(self, config: IngestConfig) -> ImportPreview:
        """What an import would do. Nothing is written.

        Raises:
            OSError: If the file cannot be read.
        """
        preview, bars = self._analyse(config)
        if bars is None or not self._store.exists(config.symbol, config.sec_type, config.bar_size):
            return preview
        stored = self._store.read(config.symbol, config.sec_type, config.bar_size)
        if stored is None:
            return preview
        daily = config.bar_size in checks.DAILY_BAR_SIZES
        overlap = {
            "stored_bars": len(stored),
            "stored_first": bar_time(stored.index.min(), daily),
            "stored_last": bar_time(stored.index.max(), daily),
            "shared_bars": len(stored.index.intersection(bars.index)),
        }
        error = None
        if config.overlap_policy == "reject":
            error = self._reject_overlap(config, bars)[1]
        elif config.overlap_policy == "merge":
            error = self._merge_overlap(config, bars)[1]
        problems = [*preview.problems, error] if error else preview.problems
        return replace(preview, overlap=overlap, problems=problems)

    def ingest(self, config: IngestConfig) -> IngestResult:
        """Check the file, and store its bars only if nothing stops the import.

        All :class:`ValueError` exceptions are caught internally and
        returned via ``IngestResult(success=False, error_message=...)``.
        :class:`OSError` and :class:`sqlite3.DatabaseError` propagate
        to the caller uncaught.

        Args:
            config: Validated :class:`IngestConfig` specifying the
                input file, symbol, bar size, and processing options.

        Returns:
            :class:`IngestResult` with import outcome, row counts,
            Parquet path, and any normalization results.
        """
        preview, bars = self._analyse(config)
        warnings = list(preview.warnings)
        if preview.problems or bars is None:
            return IngestResult(
                success=False,
                rows_rejected=preview.rows_rejected,
                warnings=warnings,
                error_message=" ".join(preview.problems),
                preview=preview,
            )
        config = config.model_copy(update={"currency": preview.currency})

        try:
            # One lock from reading the stored bars to the last write, so no download slips in between.
            with self._store.locked(config.symbol, config.sec_type, config.bar_size):
                if self._metadata is None or config.currency is None:
                    raise RuntimeError("an import needs the metadata of its store and a currency")
                overlap_error = currency_conflict(
                    self._metadata,
                    config.symbol,
                    config.sec_type,
                    config.bar_size,
                    config.currency,
                    has_bars=self._store.exists(config.symbol, config.sec_type, config.bar_size),
                )
                df_to_write = bars
                if overlap_error is None:
                    df_to_write, overlap_error = self._apply_overlap_policy(config, bars)
                if overlap_error is not None:
                    return IngestResult(success=False, warnings=warnings, error_message=overlap_error, preview=preview)

                bak = getattr(self, "_overwrite_backup_path", None)
                try:
                    parquet_path = self._store.write(df_to_write, config.symbol, config.sec_type, config.bar_size)
                except Exception:
                    # Restore backup on write failure (overwrite path only)
                    if bak is not None and bak.exists():
                        bak.rename(bak.with_suffix(""))
                    raise
                # Clean up overwrite backup on success
                if bak is not None and bak.exists():
                    bak.unlink()
                self._overwrite_backup_path = None

                normalization_result, extra_warnings = self._update_metadata(config, bars, parquet_path)
                warnings.extend(extra_warnings)
        except ValueError as exc:
            return IngestResult(success=False, warnings=warnings, error_message=str(exc), preview=preview)

        return IngestResult(
            success=True,
            rows_imported=len(bars),
            parquet_path=parquet_path,
            normalization_result=normalization_result,
            warnings=warnings,
            preview=preview,
        )

    # ------------------------------------------------------------------
    # Analysis: everything that is known before anything is written
    # ------------------------------------------------------------------

    def _analyse(self, config: IngestConfig) -> tuple[ImportPreview, pd.DataFrame | None]:
        """The preview, and the bars to store if the file could be read that far."""
        path = Path(config.file_path).resolve()
        if not path.is_file():
            raise OSError(f"File not found or not a regular file: {path}")
        info: dict[str, Any] = {
            "provider": config.provider,
            "symbol": config.symbol,
            "bar_size": config.bar_size,
            "sec_type": config.sec_type,
            "currency": config.currency,
            "adjustments": [],
            "warnings": [],
            "problems": [],
        }
        bars: pd.DataFrame | None = None
        try:
            bars = self._check_bars(config, self._read_bars(config, info), info)
        except ValueError as exc:
            info["problems"].append(str(exc))
        return ImportPreview(**info), bars

    def _read_bars(self, config: IngestConfig, info: dict[str, Any]) -> pd.DataFrame:
        """The file's bars: chosen symbol, numbers in the right unit, and dated. Fills *info*."""
        daily = config.bar_size in checks.DAILY_BAR_SIZES
        df = self._parse_file(config)
        df = df.rename(columns=lambda c: c.strip().strip("<>") if isinstance(c, str) else c)
        df, warnings = checks.select_symbol(df, config.file_symbol, config.symbol)
        info["warnings"] += warnings
        if df.empty:
            raise ValueError("Input file contains no data rows")
        info["currency"] = checks.read_currency(df, config.currency)

        if config.preset == "databento":
            config = config.model_copy(
                update={name: column for name, column in _DATABENTO_COLUMNS.items() if getattr(config, name) is None}
            )
        df, joined = self._join_date_and_time(df, config, daily)
        mapping = self._map_columns(df, config)
        columns = {field_name: str(column) for column, field_name in mapping.items()}
        info["columns"] = {**columns, "timestamp": "date and time"} if joined else columns

        raw_close = None
        if columns["close"].lower() in _ADJUSTED_ALIASES:
            raw = [name for name in df.columns if ALIAS_TABLE.get(str(name).lower()) == "close"]
            if len(raw) > 1:
                raise ValueError(f"Multiple columns map to 'close': {raw}")
            raw_close = raw[0] if raw else None
        out = df[list(mapping)].rename(columns=mapping)
        numbers = list(self._OHLCV_COLS)
        if raw_close is not None:
            out["raw_close"] = df[raw_close]
            numbers.append("raw_close")

        delimiter = self._delimiter(config, config.file_path.suffix.lower())
        if delimiter not in ("", ","):
            source = {name: column for column, name in mapping.items()}
            if raw_close is not None:
                source["raw_close"] = raw_close
            self._take_text(config, out, {name: source[name] for name in numbers})
        out, commas = checks.read_numbers(out, numbers, delimiter)
        if commas:
            info["adjustments"].append("decimal commas read as decimal points")
        out = self._coerce_ohlcv_columns(out)
        out, scaled = checks.scale_billionths(out, config.preset)
        if scaled:
            info["adjustments"].append("prices divided by 1,000,000,000 (Databento's raw unit)")
        if raw_close is not None:
            out = self._adjust_prices(out, scaled)
            info["adjustments"].append(_FILE_ADJUSTED)

        self._require_dates(out["timestamp"])
        index, info["time_zone"] = self._date_bars(config, out)
        out["line"] = out.index + 2
        out = out.drop(columns=["timestamp"])
        out.index = index
        return out

    def _take_text(self, config: IngestConfig, out: pd.DataFrame, columns: dict[str, str]) -> None:
        """Put the columns of *out* as they are written in the file, keyed by field and file column.

        "1.000" read as a number would already be one instead of a thousand.
        """
        written = self._parse_file(config, as_text=True)
        headers = {str(name).strip().strip("<>"): name for name in written.columns}
        for name, column in columns.items():
            out[name] = written.loc[out.index, headers[column]]

    def _date_bars(self, config: IngestConfig, df: pd.DataFrame) -> tuple[pd.DatetimeIndex, str]:
        """The times to store the bars under, and how the file's times were read."""
        if config.bar_size in checks.DAILY_BAR_SIZES:
            stamps = checks.apply_date_order(df["timestamp"], config.date_order)
            return checks.daily_index(stamps, config.preset, config.timezone, config.official_daily)
        index = self._parse_timestamps(df, config).rename("timestamp")
        return index, f"UTC, from the file's offsets or from {config.timezone or 'its timestamps'}"

    @staticmethod
    def _require_dates(column: pd.Series) -> None:
        missing = column.isna() | (column.astype("string").str.strip() == "").fillna(False)
        if missing.any():
            lines = [f"line {index + 2}" for index in column.index[missing]]
            raise ValueError(f"{len(lines)} bars have no date: {checks.listed(lines)}")

    @staticmethod
    def _join_date_and_time(df: pd.DataFrame, config: IngestConfig, daily: bool) -> tuple[pd.DataFrame, bool]:
        """One time column from the separate date and time columns of files such as Stooq's."""
        by_name = {str(column).lower(): column for column in df.columns}
        if config.timestamp_col is not None or not {"date", "time"} <= by_name.keys():
            return df, False
        times = df[by_name["time"]].astype("string").str.strip()
        df = df.drop(columns=[by_name["time"]])
        if daily and bool(times.str.fullmatch(r"[0:]+").fillna(False).all()):
            return df, False
        days = df[by_name["date"]].astype("string").str.strip()
        days = days.str.replace(r"^(\d{4})(\d{2})(\d{2})$", r"\1-\2-\3", regex=True)
        digits = times.str.fullmatch(r"\d{1,6}").fillna(False)
        clock = times.str.zfill(6).str.replace(r"^(\d{2})(\d{2})(\d{2})$", r"\1:\2:\3", regex=True)
        times = times.where(~digits, clock)
        df[by_name["date"]] = (days + " " + times).astype(object)
        return df, True

    @staticmethod
    def _adjust_prices(df: pd.DataFrame, scaled: bool) -> pd.DataFrame:
        """Scale open, high and low as the adjusted close scales the close of the same bar."""
        raw = df["raw_close"].astype("float64") / (1e9 if scaled else 1.0)
        raw = raw.where(raw > 0)
        for name in ("open", "high", "low"):
            # A price equal to the close stays equal to it, so rounding cannot put the high below it.
            df[name] = (df[name] * df["close"] / raw).where(df[name] != raw, df["close"])
        return df.drop(columns=["raw_close"])

    def _check_bars(self, config: IngestConfig, df: pd.DataFrame, info: dict[str, Any]) -> pd.DataFrame:
        """The bars to store. Adds to *info* every reason to stop that the bars themselves show."""
        daily = config.bar_size in checks.DAILY_BAR_SIZES
        df = self._check_rows(df, daily, info)
        if df.empty:
            return df
        if config.bar_size == "1 day" and config.sec_type == "STK":
            weekend = [bar_time(stamp, daily) for stamp in df.index[df.index.dayofweek >= 5]]  # noqa: PLR2004
            if weekend:
                info["problems"].append(f"{len(weekend)} daily bars are on a weekend: {checks.listed(weekend)}.")
        if daily:
            days = [stamp.date() for stamp in df.index]
        else:
            exchange = checks.zone_of(config.timezone or _EXCHANGE_TIMEZONE)
            days = [stamp.date() for stamp in df.index.tz_convert(exchange)]
        if config.splits:
            if _FILE_ADJUSTED in info["adjustments"]:
                raise ValueError("the file's adjusted close already adjusts for splits. Do not give splits for it")
            df = checks.apply_splits(df, config.splits, days)
            info["adjustments"] += [f"split of {day}: {ratio:g} new shares for one old" for day, ratio in config.splits]
        info.update(bar_rows(df, daily))
        self._check_against_stored(config, df, days, info)
        return df

    def _check_rows(self, df: pd.DataFrame, daily: bool, info: dict[str, Any]) -> pd.DataFrame:
        """The bars without repeats. A bar that would be dropped is a problem, not a loss."""
        problems: list[str] = info["problems"]
        columns = list(self._OHLCV_COLS)
        repeated = df.loc[df.index.duplicated(keep=False), columns]
        differs = repeated.groupby(level=0).nunique(dropna=False).max(axis=1) > 1
        if differs.any():
            times = [bar_time(stamp, daily) for stamp in differs.index[differs]]
            problems.append(f"{len(times)} times have two different bars: {checks.listed(times)}.")

        deduplicated = df[~df.index.duplicated(keep="last")]
        valid, warnings = self._validate_ohlcv(df)
        info["warnings"] += warnings
        if not differs.any() and len(deduplicated) < len(df):
            info["duplicates_merged"] = len(df) - len(deduplicated)
            info["warnings"].append(f"{info['duplicates_merged']} repeated identical bars merged")
        bad = deduplicated[~deduplicated.index.isin(valid.index)]
        info["rows_rejected"] = len(bad)
        if len(bad):
            reasons = [self._reason(row) for _, row in bad.iterrows()]
            head = f"All {len(bad)} rows rejected" if valid.empty else f"{len(bad)} bars cannot be imported"
            problems.append(f"{head}: {checks.listed(reasons)}. Correct the file.")

        return valid[columns]

    def _check_against_stored(
        self, config: IngestConfig, df: pd.DataFrame, days: list[date], info: dict[str, Any]
    ) -> None:
        """Compare with IBKR's prices, look for jumps, and check the currency of the stored bars."""
        daily = config.bar_size in checks.DAILY_BAR_SIZES
        if self._reference is not None and self._reference.exists(config.symbol, config.sec_type, config.bar_size):
            reference = self._reference.read(config.symbol, config.sec_type, config.bar_size)
            if reference is not None:
                checks.check_unit(df, reference, daily)
        if config.bar_size == "1 day":
            checker = BarChecker(self._data, frozenset)
            found = checker.findings(config.symbol, df, days)
            info["findings"] = [finding.text for finding in found if finding.kind == "jump"]
        if self._metadata is not None:
            records = self._metadata.get_provenance(config.symbol, config.sec_type, config.bar_size)
            others = sorted({currency for currency, _, _ in records} - {info["currency"]})
            if others:
                info["problems"].append(
                    f"{config.symbol} is already stored with prices in {', '.join(others)}, not {info['currency']}."
                )

    def _reason(self, row: pd.Series) -> str:
        """The line of a rejected bar and what is wrong with it."""
        wrong = [
            f"{name} {self._classify_price_violation(row[name])}"
            for name in self._OHLC_COLS
            if not (np.isfinite(row[name]) and row[name] > 0)
        ]
        if not (np.isfinite(row["volume"]) and row["volume"] >= 0):
            wrong.append(f"volume {self._classify_volume_violation(row['volume'])}")
        return f"line {int(row['line'])}: {', '.join(wrong) or 'high or low inconsistent with open and close'}"

    # ------------------------------------------------------------------
    # Metadata and normalization (Layer 3)
    # ------------------------------------------------------------------

    def _update_metadata(
        self,
        config: IngestConfig,
        df: pd.DataFrame,
        parquet_path: Path,
    ) -> tuple[NormalizationResult | None, list[str]]:
        """Upsert provenance metadata and optionally run normalization.

        Computes the timestamp range for the metadata upsert based on
        the overlap policy:

        * **merge**: min/max of the combined existing and imported ranges.
        * **overwrite** / **reject** (first import): imported data's
          index extremes directly.

        If ``upsert_import_metadata()`` raises, the Parquet file at
        *parquet_path* is deleted as orphan cleanup.  If the delete
        also fails, a CRITICAL log is emitted identifying both failures
        and the orphaned path.  The original upsert exception is always
        re-raised.

        Args:
            config: Import configuration.
            df:     Validated DataFrame (used for timestamp range).
            parquet_path: Path to the Parquet file just written.

        Returns:
            Tuple of ``(normalization_result, extra_warnings)``.
        """
        warnings: list[str] = []
        if self._metadata is None or config.currency is None:
            raise RuntimeError("an import needs the metadata of its store and a currency")

        # --- Compute timestamp range for metadata ---
        imported_first = df.index.min().to_pydatetime().replace(tzinfo=UTC)
        imported_last = df.index.max().to_pydatetime().replace(tzinfo=UTC)

        if config.overlap_policy == "merge":
            existing_first, existing_last = self._metadata.get_download_range(
                config.symbol,
                config.sec_type,
                config.exchange,
                config.currency,
                config.bar_size,
            )
            first_ts = min(existing_first, imported_first) if existing_first is not None else imported_first
            last_ts = max(existing_last, imported_last) if existing_last is not None else imported_last
        else:
            # overwrite or reject (first import) — use imported range directly
            first_ts = imported_first
            last_ts = imported_last

        # --- Upsert metadata with orphan cleanup ---
        try:
            self._metadata.upsert_import_metadata(
                symbol=config.symbol,
                sec_type=config.sec_type,
                exchange=config.exchange,
                currency=config.currency,
                bar_size=config.bar_size,
                first_timestamp=first_ts,
                last_timestamp=last_ts,
                source="user_import",
                import_source_label=config.provider,
                import_filename=Path(config.file_path).name,
            )
        except Exception:
            # Attempt to remove the orphan Parquet file
            try:
                parquet_path.unlink()
            except OSError:
                logger.critical(
                    "Orphan Parquet file at %s: metadata upsert failed AND cleanup failed",
                    parquet_path,
                    extra=_DOMAIN,
                )
            raise

        # --- Post-import normalization ---
        if config.skip_normalize:
            logger.info(
                "Post-import normalization skipped (skip_normalize=True)",
                extra=_DOMAIN,
            )
            return None, warnings

        if self._normalizer is None:
            return None, warnings

        try:
            normalization_result = self._normalizer.normalize(
                config.symbol,
                config.sec_type,
                config.exchange,
                config.currency,
                config.bar_size,
            )
            return normalization_result, warnings
        except Exception as exc:
            warning_msg = f"Post-import normalization failed: {exc}"
            logger.warning(warning_msg, extra=_DOMAIN)
            warnings.append(warning_msg)
            return None, warnings
