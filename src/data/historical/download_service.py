"""Standalone batch download orchestration for the Historical Data Downloader.

``StandaloneDownloadService`` manages the full TWS connect → download →
disconnect lifecycle independently of any trading components.  It composes
``ResearchClient``, ``HistoricalDownloader``, ``ParquetStore``, and
``MetadataIndex`` with lifecycle management, market-hours enforcement,
progress reporting, and batch validation.

Design decisions
----------------
* **Composition over inheritance** — all collaborators are injected via
  constructor parameters (DI pattern per system_standards.md §2).
* **Guaranteed disconnect** — ``ResearchClient.disconnect()`` is called in
  a ``finally`` block regardless of download outcome.
* **Market hours safety gate** — ``check_download_safety()`` is invoked
  before any TWS connection attempt.  This permits downloads when EITHER
  the market is closed OR no live positions exist.
* **Batch size ceiling** — maximum 500 symbols per invocation to prevent accidental runaway while remaining generous for any reasonable research universe.
* **Symbol validation** — static utility reuses the same safety constraints
  (1-10 chars, no filesystem-unsafe characters) as the Pydantic models in
  ``models.py``.
* **Post-download normalization** — after each successful/partial download,
  the trading schedule is persisted and ``DataNormalizer.normalize()`` is
  invoked to detect structural gaps and insert forward-fill placeholders.

No imports from src/live/, src/backtest/, or src/dashboard/.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from src.core.config import IBKRConfig
from src.core.request_ids import RequestIdDispenser
from src.data.historical.downloader import HistoricalDownloader
from src.data.historical.market_hours import check_download_safety
from src.data.historical.metadata import MetadataIndex
from src.data.historical.models import BatchResult
from src.data.historical.models import validate_symbols as _validate_symbols_impl
from src.data.historical.normalizer import DataNormalizer
from src.data.historical.parquet_store import ParquetStore


if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from src.data.historical.models import ContractSpec
    from src.data.historical.progress import ProgressEvent


__all__: list[str] = ["StandaloneDownloadService"]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# Maximum number of symbols permitted in a single batch request.
# Prevents accidental runaway (e.g., entire exchange listing) while
# remaining generous for any reasonable research universe.
_MAX_BATCH_SIZE: int = 500


class StandaloneDownloadService:
    """Orchestrates standalone multi-symbol batch downloads.

    Manages the full TWS connect/download/disconnect lifecycle
    independently of any trading components.  All dependencies are
    injected via constructor (DI pattern per system_standards.md §2).

    Parameters
    ----------
    ibkr_config : IBKRConfig
        Validated IBKR connection configuration.
    storage_root : Path
        Absolute path to the historical data root directory.
    metadata_db_path : Path
        Absolute path to the metadata SQLite database.
    live_state_db_path : Path
        Absolute path to live_state.sqlite for the market hours safety gate.
    request_id_dispenser : RequestIdDispenser
        Shared request ID allocator.
    progress_callback : Callable[[ProgressEvent], None] | None
        Optional function called with ProgressEvent after each symbol
        completes.  Used by CLI for logging and by dashboard (future)
        for SSE push.

    Raises
    ------
    TypeError
        If any required dependency is ``None`` or the wrong type.
    ValueError
        If ``storage_root`` or ``metadata_db_path`` is a relative path.
    """

    def __init__(
        self,
        ibkr_config: IBKRConfig,
        storage_root: Path,
        metadata_db_path: Path,
        live_state_db_path: Path,
        request_id_dispenser: RequestIdDispenser,
        progress_callback: Callable[[ProgressEvent], None] | None = None,
    ) -> None:
        # --- fail-fast dependency validation ---
        if not isinstance(ibkr_config, IBKRConfig):
            raise TypeError(f"ibkr_config must be an IBKRConfig instance, got {type(ibkr_config).__name__!r}")
        if not isinstance(storage_root, Path):
            raise TypeError(f"storage_root must be a Path instance, got {type(storage_root).__name__!r}")
        if not storage_root.is_absolute():
            raise ValueError(f"storage_root must be an absolute Path, got relative: {storage_root!r}")
        if not isinstance(metadata_db_path, Path):
            raise TypeError(f"metadata_db_path must be a Path instance, got {type(metadata_db_path).__name__!r}")
        if not metadata_db_path.is_absolute():
            raise ValueError(f"metadata_db_path must be an absolute Path, got relative: {metadata_db_path!r}")
        if not isinstance(live_state_db_path, Path):
            raise TypeError(f"live_state_db_path must be a Path instance, got {type(live_state_db_path).__name__!r}")
        if not isinstance(request_id_dispenser, RequestIdDispenser):
            raise TypeError(
                f"request_id_dispenser must be a RequestIdDispenser instance, "
                f"got {type(request_id_dispenser).__name__!r}"
            )
        if progress_callback is not None and not callable(progress_callback):
            raise TypeError(f"progress_callback must be callable or None, got {type(progress_callback).__name__!r}")

        self._ibkr_config: IBKRConfig = ibkr_config
        self._storage_root: Path = storage_root
        self._metadata_db_path: Path = metadata_db_path
        self._live_state_db_path: Path = live_state_db_path
        self._request_id_dispenser: RequestIdDispenser = request_id_dispenser
        self._progress_callback: Callable[[ProgressEvent], None] | None = progress_callback

        logger.debug(
            "StandaloneDownloadService initialised: storage=%s metadata=%s",
            storage_root,
            metadata_db_path,
            extra=_DOMAIN,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run_batch(
        self,
        specs: list[ContractSpec],
        bar_size: str,
        start_date: datetime,
        end_date: datetime,
    ) -> BatchResult:
        """Execute a full connect → download → disconnect cycle.

        Steps:
        1. Validate batch size (≤ 500 symbols).
        2. Handle empty specs (return empty BatchResult with WARNING log).
        3. Check download safety — raise MarketHoursError only if market
           open AND positions active.
        4. Instantiate ResearchClient and connect to TWS.
        5. Construct HistoricalDownloader with injected dependencies.
        6. Call download_batch() with progress_callback wired in.
        7. Disconnect ResearchClient (guaranteed via try/finally).
        8. Return BatchResult.

        Parameters
        ----------
        specs : list[ContractSpec]
            List of validated ContractSpec instances (EquitySpec, OptionSpec,
            or FutureSpec).
        bar_size : str
            IBKR barSizeSetting string (e.g. ``"1 day"``, ``"5 mins"``).
        start_date : datetime
            UTC start of requested date range (inclusive).
        end_date : datetime
            UTC end of requested date range (inclusive).

        Returns
        -------
        BatchResult
            Per-symbol results with ``total_contracts == len(specs)``.

        Raises
        ------
        ValueError
            If batch exceeds 500 symbols.
        MarketHoursError
            If within US RTH window AND live positions exist.
        IBKRConnectionError
            If TWS connection fails.
        """
        # Step 1: Validate batch size ceiling.
        if len(specs) > _MAX_BATCH_SIZE:
            raise ValueError(
                f"Batch size {len(specs)} exceeds maximum of {_MAX_BATCH_SIZE} symbols. "
                f"Split the request into smaller batches."
            )

        # Step 2: Handle empty specs gracefully.
        if not specs:
            logger.warning(
                "run_batch: empty specs list — returning immediately with no TWS connection",
                extra=_DOMAIN,
            )
            return BatchResult(total_contracts=0, results=[])

        # Step 3: Market hours safety gate — permits if market closed OR
        # no live positions.  Raises MarketHoursError only when unsafe.
        check_download_safety(
            self._live_state_db_path,
            ibkr_config=self._ibkr_config,
            request_id_dispenser=self._request_id_dispenser,
        )

        # Step 4: Instantiate ResearchClient and connect to TWS.
        # Import here to avoid circular dependency at module level and to
        # defer ibapi loading until actually needed.
        from src.data.research_client import ResearchClient

        client = ResearchClient(
            config=self._ibkr_config,
            request_id_dispenser=self._request_id_dispenser,
        )

        logger.info(
            "run_batch: connecting to TWS at %s:%d for %d symbol(s)",
            self._ibkr_config.host,
            self._ibkr_config.port,
            len(specs),
            extra=_DOMAIN,
        )

        client.connect()

        try:
            # Step 5: Construct collaborators with the live connection.
            store = ParquetStore(self._storage_root)
            metadata = MetadataIndex(self._metadata_db_path)
            downloader = HistoricalDownloader(
                client=client,
                store=store,
                metadata=metadata,
            )

            # Step 6: Convert specs to the tuple format expected by
            # HistoricalDownloader.download_batch().
            batch_tuples: list[tuple[ContractSpec, str, datetime, datetime]] = [
                (spec, bar_size, start_date, end_date) for spec in specs
            ]

            logger.info(
                "run_batch: starting batch download — %d contract(s), bar_size=%r, range=[%s, %s]",
                len(specs),
                bar_size,
                start_date.isoformat(),
                end_date.isoformat(),
                extra=_DOMAIN,
            )

            result: BatchResult = downloader.download_batch(
                specs=batch_tuples,
                progress_callback=self._progress_callback,
            )

            logger.info(
                "run_batch: batch complete — %d contract(s) processed",
                result.total_contracts,
                extra=_DOMAIN,
            )

            # Step 6b: Post-download normalization — persist trading schedule
            # and run DataNormalizer for each successful/partial contract.
            self._post_download_normalize(
                client=client,
                specs=specs,
                bar_size=bar_size,
                metadata=metadata,
                store=store,
                result=result,
            )

            return result

        finally:
            # Step 7: Guaranteed disconnect regardless of outcome.
            logger.debug(
                "run_batch: disconnecting from TWS (finally block)",
                extra=_DOMAIN,
            )
            client.disconnect()

    def run_batch_tuples(
        self,
        tuples: list[tuple[ContractSpec, str, datetime, datetime]],
    ) -> BatchResult:
        """Execute a full connect → download → disconnect cycle with per-symbol date ranges.

        Like :meth:`run_batch`, but accepts pre-built
        ``(ContractSpec, bar_size, start_date, end_date)`` tuples so each
        symbol can have its own date range.  Used by the ``update`` command
        where each symbol's start date is its own ``last_downloaded_ts``.

        Parameters
        ----------
        tuples : list[tuple[ContractSpec, str, datetime, datetime]]
            List of ``(spec, bar_size, start_date, end_date)`` tuples.

        Returns
        -------
        BatchResult
            Per-symbol results with ``total_contracts == len(tuples)``.

        Raises
        ------
        ValueError
            If batch exceeds 500 symbols.
        MarketHoursError
            If within US RTH window AND live positions exist.
        IBKRConnectionError
            If TWS connection fails.
        """
        if len(tuples) > _MAX_BATCH_SIZE:
            raise ValueError(
                f"Batch size {len(tuples)} exceeds maximum of {_MAX_BATCH_SIZE} symbols. "
                f"Split the request into smaller batches."
            )

        if not tuples:
            logger.warning(
                "run_batch_tuples: empty tuple list — returning immediately with no TWS connection",
                extra=_DOMAIN,
            )
            return BatchResult(total_contracts=0, results=[])

        # All tuples must share the same bar_size — post-download normalization
        # uses a single bar_size for the entire batch.
        bar_sizes = {t[1] for t in tuples}
        if len(bar_sizes) > 1:
            raise ValueError(
                f"run_batch_tuples requires all tuples to share the same bar_size, "
                f"got {sorted(bar_sizes)}. Group by bar_size before calling."
            )

        check_download_safety(
            self._live_state_db_path,
            ibkr_config=self._ibkr_config,
            request_id_dispenser=self._request_id_dispenser,
        )

        from src.data.research_client import ResearchClient

        client = ResearchClient(
            config=self._ibkr_config,
            request_id_dispenser=self._request_id_dispenser,
        )

        logger.info(
            "run_batch_tuples: connecting to TWS at %s:%d for %d symbol(s)",
            self._ibkr_config.host,
            self._ibkr_config.port,
            len(tuples),
            extra=_DOMAIN,
        )

        client.connect()

        try:
            store = ParquetStore(self._storage_root)
            metadata = MetadataIndex(self._metadata_db_path)
            downloader = HistoricalDownloader(
                client=client,
                store=store,
                metadata=metadata,
            )

            logger.info(
                "run_batch_tuples: starting batch download — %d contract(s) with per-symbol date ranges",
                len(tuples),
                extra=_DOMAIN,
            )

            result: BatchResult = downloader.download_batch(
                specs=tuples,
                progress_callback=self._progress_callback,
            )

            logger.info(
                "run_batch_tuples: batch complete — %d contract(s) processed",
                result.total_contracts,
                extra=_DOMAIN,
            )

            # Post-download normalization
            specs_only = [t[0] for t in tuples]
            # Use the bar_size from the first tuple (all share the same in a group).
            bar_size = tuples[0][1] if tuples else "1 day"
            self._post_download_normalize(
                client=client,
                specs=specs_only,
                bar_size=bar_size,
                metadata=metadata,
                store=store,
                result=result,
            )

            return result

        finally:
            logger.debug(
                "run_batch_tuples: disconnecting from TWS (finally block)",
                extra=_DOMAIN,
            )
            client.disconnect()

    # ------------------------------------------------------------------
    # Post-download normalization
    # ------------------------------------------------------------------

    def _post_download_normalize(
        self,
        client: object,
        specs: list[ContractSpec],
        bar_size: str,
        metadata: MetadataIndex,
        store: ParquetStore,
        result: BatchResult,
    ) -> None:
        """Persist trading schedules and run normalization for successful downloads.

        For each contract with status "success" or "partial":
        1. Fetch ContractDetails from TWS to obtain tradingHours/liquidHours/timeZoneId.
        2. Persist the trading schedule via metadata.upsert_trading_schedule().
        3. Invoke DataNormalizer.normalize() — non-fatal on failure.

        Contracts with status "failed" or "skipped" are NOT normalized.
        Exceptions from normalization are caught, logged as WARNING, and the
        batch continues processing remaining contracts.
        """
        normalizer = DataNormalizer(store=store, metadata=metadata)

        for contract_result, spec in zip(result.results, specs, strict=True):
            if contract_result.status not in ("success", "partial"):
                continue

            symbol = spec.symbol
            sec_type = spec.sec_type
            exchange = spec.exchange
            currency = spec.currency

            # Persist trading schedule from ContractDetails
            self._persist_trading_schedule(
                client=client,
                spec=spec,
                metadata=metadata,
            )

            # Run normalization (non-fatal)
            try:
                norm_result = normalizer.normalize(symbol, sec_type, exchange, currency, bar_size)
                if not norm_result.success:
                    logger.warning(
                        "post_download_normalize: normalization failed for %s/%s/%s — %s",
                        symbol,
                        sec_type,
                        bar_size,
                        norm_result.error_message,
                        extra=_DOMAIN,
                    )
            except Exception as exc:
                logger.warning(
                    "post_download_normalize: exception during normalization for %s/%s/%s — %r",
                    symbol,
                    sec_type,
                    bar_size,
                    exc,
                    extra=_DOMAIN,
                )

    def _persist_trading_schedule(
        self,
        client: object,
        spec: ContractSpec,
        metadata: MetadataIndex,
    ) -> None:
        """Fetch ContractDetails and persist trading schedule to MetadataIndex.

        If ContractDetails cannot be fetched or fields are missing, stores
        NULL values with a WARNING log.  Never raises — failures are logged
        and the batch continues.
        """
        from ibapi.contract import Contract as IBContract

        symbol = spec.symbol
        sec_type = spec.sec_type
        exchange = spec.exchange
        currency = spec.currency

        # Build an ibapi Contract for the details request
        ibapi_contract = IBContract()
        ibapi_contract.symbol = symbol
        ibapi_contract.secType = sec_type
        ibapi_contract.exchange = exchange
        ibapi_contract.currency = currency

        trading_hours: str | None = None
        liquid_hours: str | None = None
        timezone_id: str | None = None

        try:
            details_list = client.fetch_contract_details(ibapi_contract)  # type: ignore[attr-defined]
            if details_list:
                details = details_list[0]
                trading_hours = getattr(details, "tradingHours", None) or None
                liquid_hours = getattr(details, "liquidHours", None) or None
                timezone_id = getattr(details, "timeZoneId", None) or None
        except Exception as exc:
            logger.warning(
                "persist_trading_schedule: failed to fetch ContractDetails for %s/%s — %r",
                symbol,
                sec_type,
                exc,
                extra=_DOMAIN,
            )

        # Log warnings for missing fields
        if not trading_hours:
            logger.warning(
                "persist_trading_schedule: %s/%s/%s/%s — tradingHours is empty/None",
                symbol,
                sec_type,
                exchange,
                currency,
                extra=_DOMAIN,
            )
        if not liquid_hours:
            logger.warning(
                "persist_trading_schedule: %s/%s/%s/%s — liquidHours is empty/None",
                symbol,
                sec_type,
                exchange,
                currency,
                extra=_DOMAIN,
            )

        # timezone_id is required by the schema — use empty string fallback for logging
        if not timezone_id:
            logger.warning(
                "persist_trading_schedule: %s/%s/%s/%s — timeZoneId is empty/None",
                symbol,
                sec_type,
                exchange,
                currency,
                extra=_DOMAIN,
            )
            timezone_id = ""

        metadata.upsert_trading_schedule(
            symbol=symbol,
            sec_type=sec_type,
            exchange=exchange,
            currency=currency,
            trading_hours=trading_hours,
            liquid_hours=liquid_hours,
            timezone_id=timezone_id,
        )

        logger.debug(
            "persist_trading_schedule: %s/%s/%s/%s — schedule persisted",
            symbol,
            sec_type,
            exchange,
            currency,
            extra=_DOMAIN,
        )

    @staticmethod
    def validate_symbols(raw_symbols: str) -> list[str]:
        """Parse, strip, and validate a comma-separated symbol string.

        Applies the same safety constraints used by ``EquitySpec`` in
        ``models.py``: 1-10 characters, no filesystem-unsafe characters
        (path separators, null byte, OS-reserved chars).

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
        return _validate_symbols_impl(raw_symbols)
