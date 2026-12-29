"""Public API surface for the src.data.historical package.

Exposes all classes required to drive the Historical Data Downloader
pipeline from research.py or any downstream consumer.

ibapi-dependent modules (downloader, download_service, resolver) are loaded
lazily to allow ibapi-free environments (e.g., sweep-only machines) to import
ParquetStore, MetadataIndex, and model classes without triggering TWS deps.

Requirement Trace: Req 13.1, 13.2, 13.3, 9.4, 9.5
"""

from src.data.historical.ingest import DataIngester, IngestConfig, IngestResult
from src.data.historical.market_hours import check_download_safety
from src.data.historical.metadata import MetadataIndex
from src.data.historical.models import (
    BatchResult,
    ContractResult,
    ContractSpec,
    EquitySpec,
    FutureSpec,
    OptionSpec,
)
from src.data.historical.normalizer import DataNormalizer, NormalizationResult, parse_trading_hours
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.progress import ProgressEvent


__all__: list[str] = [
    "BatchResult",
    "ContractResult",
    "ContractSpec",
    "DataIngester",
    "DataNormalizer",
    "DownloadIfMissingResolver",
    "EquitySpec",
    "FutureSpec",
    "HistoricalDownloader",
    "IngestConfig",
    "IngestResult",
    "MetadataIndex",
    "NormalizationResult",
    "OptionSpec",
    "ParquetStore",
    "ProgressEvent",
    "ResolverResult",
    "StandaloneDownloadService",
    "check_download_safety",
    "parse_trading_hours",
]


def __getattr__(name: str) -> type:
    """Lazy imports for ibapi-dependent classes."""
    if name == "StandaloneDownloadService":
        from src.data.historical.download_service import StandaloneDownloadService

        return StandaloneDownloadService
    if name == "HistoricalDownloader":
        from src.data.historical.downloader import HistoricalDownloader

        return HistoricalDownloader
    if name == "DownloadIfMissingResolver":
        from src.data.historical.resolver import DownloadIfMissingResolver

        return DownloadIfMissingResolver
    if name == "ResolverResult":
        from src.data.historical.resolver import ResolverResult

        return ResolverResult
    msg = f"module 'src.data.historical' has no attribute {name!r}"
    raise AttributeError(msg)
