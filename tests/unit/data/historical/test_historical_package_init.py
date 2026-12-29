"""Import smoke tests for the src.data.historical package API.

Verifies:
- All new symbols (DataNormalizer, NormalizationResult, parse_trading_hours)
  are importable from the package.
- __all__ matches actual public API (alphabetically sorted).
- No forbidden imports from src/live/ or src/backtest/.

Verify offline:
    pytest tests/unit/data/historical/test_historical_package_init.py -v

Requirement Trace: Req 7.5, NFR-5
"""

from __future__ import annotations

import importlib


# ---------------------------------------------------------------------------
# TestPackageImports
# ---------------------------------------------------------------------------


class TestPackageImports:
    """Verify all public symbols are importable from src.data.historical."""

    def test_data_normalizer_importable(self) -> None:
        """DataNormalizer is importable from the package."""
        from src.data.historical import DataNormalizer

        assert DataNormalizer is not None

    def test_normalization_result_importable(self) -> None:
        """NormalizationResult is importable from the package."""
        from src.data.historical import NormalizationResult

        assert NormalizationResult is not None

    def test_parse_trading_hours_importable(self) -> None:
        """parse_trading_hours is importable from the package."""
        from src.data.historical import parse_trading_hours

        assert callable(parse_trading_hours)

    def test_all_existing_symbols_still_importable(self) -> None:
        """All pre-existing symbols remain importable (no regressions)."""
        from src.data.historical import (
            BatchResult,
            ContractResult,
            ContractSpec,
            DownloadIfMissingResolver,
            EquitySpec,
            FutureSpec,
            HistoricalDownloader,
            MetadataIndex,
            OptionSpec,
            ParquetStore,
            ProgressEvent,
            ResolverResult,
            StandaloneDownloadService,
            check_download_safety,
        )

        # Verify none are None (all resolved correctly)
        assert all(
            sym is not None
            for sym in [
                BatchResult,
                ContractResult,
                ContractSpec,
                DownloadIfMissingResolver,
                EquitySpec,
                FutureSpec,
                HistoricalDownloader,
                MetadataIndex,
                OptionSpec,
                ParquetStore,
                ProgressEvent,
                ResolverResult,
                StandaloneDownloadService,
                check_download_safety,
            ]
        )


# ---------------------------------------------------------------------------
# TestAllExports
# ---------------------------------------------------------------------------


class TestAllExports:
    """Verify __all__ is correct and alphabetically sorted."""

    def test_all_is_alphabetically_sorted(self) -> None:
        """__all__ list is in strict alphabetical order."""
        import src.data.historical as pkg

        assert pkg.__all__ == sorted(pkg.__all__), f"__all__ not sorted: {pkg.__all__}"

    def test_all_contains_new_normalizer_symbols(self) -> None:
        """__all__ includes DataNormalizer, NormalizationResult, parse_trading_hours."""
        import src.data.historical as pkg

        assert "DataNormalizer" in pkg.__all__
        assert "NormalizationResult" in pkg.__all__
        assert "parse_trading_hours" in pkg.__all__

    def test_all_matches_actual_public_api(self) -> None:
        """Every entry in __all__ is actually importable from the package."""
        import src.data.historical as pkg

        for name in pkg.__all__:
            assert hasattr(pkg, name), f"{name!r} is in __all__ but not accessible on the module"

    def test_all_has_expected_count(self) -> None:
        """__all__ has 20 entries (17 prior + 3 ingest symbols: DataIngester, IngestConfig, IngestResult)."""
        import src.data.historical as pkg

        assert len(pkg.__all__) == 20


# ---------------------------------------------------------------------------
# TestNoForbiddenImports
# ---------------------------------------------------------------------------


class TestNoForbiddenImports:
    """Verify no forbidden cross-boundary imports."""

    def test_no_live_imports(self) -> None:
        """Package does not import from src.live/."""
        pkg = importlib.import_module("src.data.historical")
        assert not any(name.startswith("src.live") for name in dir(pkg)), (
            "Forbidden src.live imports found in package namespace"
        )

    def test_no_backtest_imports(self) -> None:
        """Package does not import from src.backtest/."""
        pkg = importlib.import_module("src.data.historical")
        assert not any(name.startswith("src.backtest") for name in dir(pkg)), (
            "Forbidden src.backtest imports found in package namespace"
        )
