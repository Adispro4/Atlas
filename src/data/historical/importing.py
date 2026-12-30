"""Import a price file into the store of its provider. See ``docs/importing-prices.md``."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from typing import TYPE_CHECKING

from src.data.historical.ingest import DataIngester, IngestConfig, IngestResult
from src.data.historical.metadata import MetadataIndex
from src.data.historical.normalizer import DataNormalizer
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import IBKR, provider_root


if TYPE_CHECKING:
    from pathlib import Path

    from src.core.config import DataConfig
    from src.data.historical.import_preview import ImportPreview


__all__: list[str] = ["import_file", "inspect_file"]


def inspect_file(options: IngestConfig, storage_root: Path, data: DataConfig) -> ImportPreview:
    """What the import of the file would store. Nothing is written.

    Raises ``OSError`` or ``sqlite3.Error``.
    """
    options, problem = _with_provider(options)
    if options.provider is None or options.provider == IBKR:
        # "overwrite" asks nothing about stored bars: there is no store to import into.
        unstored = options.model_copy(update={"overlap_policy": "overwrite"})
        preview = DataIngester(ParquetStore(storage_root), None, data=data).inspect(unstored)
        return replace(preview, overlap=None, problems=[problem, *preview.problems])
    root = provider_root(storage_root, options.provider)
    database = root / "metadata.sqlite"
    store, reference = ParquetStore(root), ParquetStore(storage_root)
    if not database.exists():
        return DataIngester(store, None, reference=reference, data=data).inspect(options)
    with closing(MetadataIndex(database)) as metadata:
        return DataIngester(store, metadata, reference=reference, data=data).inspect(options)


def import_file(options: IngestConfig, storage_root: Path, data: DataConfig) -> IngestResult:
    """Store the file's bars with their provider, unless ``inspect_file`` finds a problem.

    Raises ``OSError`` or ``sqlite3.Error``.
    """
    options, _ = _with_provider(options)
    preview = inspect_file(options, storage_root, data)
    if preview.problems or options.provider is None:
        return IngestResult(
            success=False,
            rows_rejected=preview.rows_rejected,
            warnings=preview.warnings,
            error_message=" ".join(preview.problems),
            preview=preview,
        )
    root = provider_root(storage_root, options.provider)
    root.mkdir(parents=True, exist_ok=True)
    store = ParquetStore(root)
    with closing(MetadataIndex(root / "metadata.sqlite")) as metadata:
        normalizer = None if options.skip_normalize else DataNormalizer(store=store, metadata=metadata)
        ingester = DataIngester(store, metadata, normalizer, reference=ParquetStore(storage_root), data=data)
        return ingester.ingest(options)


def _with_provider(options: IngestConfig) -> tuple[IngestConfig, str]:
    """The options with the provider that the preset names, and why there is none to import into."""
    if options.provider is None and options.preset == "databento":
        options = options.model_copy(update={"provider": "databento"})
    if options.provider == IBKR:
        return options, "prices of provider ibkr come from the download only. Give another --provider."
    return options, "say where the prices come from with --provider, such as --provider yahoo."
