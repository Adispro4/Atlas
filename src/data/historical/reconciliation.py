"""Metadata reconciliation — detect and purge orphaned metadata entries.

Cross-checks ``MetadataIndex.list_tracked_contracts()`` against
``ParquetStore.exists()`` to find metadata rows whose corresponding
Parquet files have been deleted from disk.

Provides two operations:

* **detect** — returns a list of orphaned contract keys (read-only).
* **reconcile** — detects orphans and purges them from all three metadata
  tables (``download_state``, ``download_gaps``, ``data_gaps``).

No imports from ``src/live/``, ``src/backtest/``, or ``src/dashboard/``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from src.data.historical.metadata import MetadataIndex
    from src.data.historical.parquet_store import ParquetStore


__all__: list[str] = ["ReconciliationResult", "detect_orphaned_metadata", "reconcile_metadata"]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}


@dataclass(frozen=True)
class ReconciliationResult:
    """Summary of a metadata reconciliation run.

    Attributes:
        total_tracked:  Number of contract keys found in ``download_state``.
        orphaned:       List of contract key dicts that had no Parquet file.
        purged:         Number of orphaned entries actually deleted (0 for
                        detect-only mode).
    """

    total_tracked: int
    orphaned: list[dict[str, Any]]
    purged: int


def detect_orphaned_metadata(
    metadata: MetadataIndex,
    store: ParquetStore,
) -> list[dict[str, Any]]:
    """Return metadata entries whose Parquet files no longer exist on disk.

    Read-only — does not modify any database state.

    Args:
        metadata: Open ``MetadataIndex`` instance.
        store:    ``ParquetStore`` pointing at the same storage root.

    Returns:
        List of contract key dicts (``symbol``, ``sec_type``, ``exchange``,
        ``currency``, ``bar_size``) that are tracked in metadata but have
        no corresponding Parquet file.
    """
    tracked = metadata.list_tracked_contracts()
    orphans: list[dict[str, Any]] = []

    for contract in tracked:
        has_file = store.exists(
            symbol=contract["symbol"],
            sec_type=contract["sec_type"],
            bar_size=contract["bar_size"],
        )
        if not has_file:
            orphans.append(contract)
            logger.info(
                "detect_orphaned_metadata: %s/%s/%s — no Parquet file found",
                contract["symbol"],
                contract["sec_type"],
                contract["bar_size"],
                extra=_DOMAIN,
            )

    logger.info(
        "detect_orphaned_metadata: %d tracked, %d orphaned",
        len(tracked),
        len(orphans),
        extra=_DOMAIN,
    )
    return orphans


def reconcile_metadata(
    metadata: MetadataIndex,
    store: ParquetStore,
) -> ReconciliationResult:
    """Detect orphaned metadata and purge it from all three tables.

    For each orphaned contract key, deletes rows from ``download_state``,
    ``download_gaps``, and ``data_gaps`` via
    ``MetadataIndex.purge_orphaned_contract()``.

    Args:
        metadata: Open ``MetadataIndex`` instance.
        store:    ``ParquetStore`` pointing at the same storage root.

    Returns:
        :class:`ReconciliationResult` with counts and the list of purged
        contract keys.
    """
    tracked = metadata.list_tracked_contracts()
    orphans = detect_orphaned_metadata(metadata, store)

    for contract in orphans:
        metadata.purge_orphaned_contract(
            symbol=contract["symbol"],
            sec_type=contract["sec_type"],
            exchange=contract["exchange"],
            currency=contract["currency"],
            bar_size=contract["bar_size"],
        )

    if orphans:
        logger.info(
            "reconcile_metadata: purged %d orphaned contract(s)",
            len(orphans),
            extra=_DOMAIN,
        )
    else:
        logger.info(
            "reconcile_metadata: no orphans found — metadata is consistent",
            extra=_DOMAIN,
        )

    return ReconciliationResult(
        total_tracked=len(tracked),
        orphaned=orphans,
        purged=len(orphans),
    )
