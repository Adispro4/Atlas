"""Unit tests for download_service post-download normalization integration.

Coverage targets per tasks.md Task 5.3:

- download_service calls normalizer on success/partial status (Req 7.1)
- download_service skips normalizer on failed/skipped status (Req 7.2)
- normalizer exception is caught, logged as WARNING, batch continues (Req 7.3)
- NormalizationResult failure without exception logged as WARNING (Req 7.6)
- trading schedule persisted during download loop (Req 1.1)

Verify offline:
    pytest tests/unit/data/historical/test_download_service_normalization.py -v

Requirement Trace: Req 1.1, 7.1, 7.2, 7.3, 7.6
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

from src.core.config import IBKRConfig
from src.core.request_ids import RequestIdDispenser
from src.data.historical.download_service import StandaloneDownloadService
from src.data.historical.models import BatchResult, ContractResult
from src.data.historical.normalizer import NormalizationResult


if TYPE_CHECKING:
    from pathlib import Path

    import pytest


# ---------------------------------------------------------------------------
# Fixtures / Helpers
# ---------------------------------------------------------------------------


def _make_ibkr_config() -> IBKRConfig:
    """Create a valid IBKRConfig for testing."""
    return IBKRConfig(
        host="127.0.0.1",
        port=7497,
        client_id_live=1,
        client_id_paper=2,
        heartbeat_timeout_sec=10,
        outbound_msg_rate_limit=50,
        trading_mode="paper",
    )


def _make_service(tmp_path: Path) -> StandaloneDownloadService:
    """Create a StandaloneDownloadService with valid tmp paths."""
    storage_root = tmp_path / "historical"
    storage_root.mkdir()
    metadata_path = tmp_path / "metadata.sqlite"
    live_state_path = tmp_path / "live_state.sqlite"
    # Create the live_state.sqlite so the safety gate can check it
    live_state_path.touch()

    dispenser = RequestIdDispenser()
    return StandaloneDownloadService(
        ibkr_config=_make_ibkr_config(),
        storage_root=storage_root,
        metadata_db_path=metadata_path,
        live_state_db_path=live_state_path,
        request_id_dispenser=dispenser,
    )


def _make_equity_spec(symbol: str = "AAPL") -> MagicMock:
    """Create a mock ContractSpec (EquitySpec-like)."""
    spec = MagicMock()
    spec.symbol = symbol
    spec.sec_type = "STK"
    spec.exchange = "SMART"
    spec.currency = "USD"
    spec.primary_exchange = "NASDAQ"
    return spec


def _make_contract_result(
    symbol: str = "AAPL",
    status: str = "success",
    bars: int = 100,
) -> ContractResult:
    """Create a ContractResult with given status."""
    return ContractResult(
        symbol=symbol,
        sec_type="STK",
        bar_size="5 mins",
        status=status,  # type: ignore[arg-type]
        bars_downloaded=bars,
        error_message=None if status in ("success", "partial") else "Download failed",
    )


# ---------------------------------------------------------------------------
# TestPostDownloadNormalize
# ---------------------------------------------------------------------------


class TestPostDownloadNormalize:
    """Tests for _post_download_normalize integration logic."""

    # ------------------------------------------------------------------
    # Req 7.1: normalizer called on success/partial status
    # ------------------------------------------------------------------

    def test_normalizer_called_on_success_status(self, tmp_path: Path) -> None:
        """DataNormalizer.normalize() is invoked for contracts with status='success'."""
        service = _make_service(tmp_path)
        specs = [_make_equity_spec("AAPL")]
        result = BatchResult(total_contracts=1, results=[_make_contract_result("AAPL", "success")])

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []

        mock_metadata = MagicMock()
        mock_store = MagicMock()

        with patch("src.data.historical.download_service.DataNormalizer") as mock_normalizer_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(True, 0, 0)
            mock_normalizer_cls.return_value = mock_normalizer

            service._post_download_normalize(
                client=mock_client,
                specs=specs,
                bar_size="5 mins",
                metadata=mock_metadata,
                store=mock_store,
                result=result,
            )

            mock_normalizer.normalize.assert_called_once_with("AAPL", "STK", "SMART", "USD", "5 mins")

    def test_normalizer_called_on_partial_status(self, tmp_path: Path) -> None:
        """DataNormalizer.normalize() is invoked for contracts with status='partial'."""
        service = _make_service(tmp_path)
        specs = [_make_equity_spec("MSFT")]
        result = BatchResult(total_contracts=1, results=[_make_contract_result("MSFT", "partial")])

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []
        mock_metadata = MagicMock()
        mock_store = MagicMock()

        with patch("src.data.historical.download_service.DataNormalizer") as mock_normalizer_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(True, 5, 5)
            mock_normalizer_cls.return_value = mock_normalizer

            service._post_download_normalize(
                client=mock_client,
                specs=specs,
                bar_size="5 mins",
                metadata=mock_metadata,
                store=mock_store,
                result=result,
            )

            mock_normalizer.normalize.assert_called_once_with("MSFT", "STK", "SMART", "USD", "5 mins")

    # ------------------------------------------------------------------
    # Req 7.2: normalizer NOT called on failed/skipped status
    # ------------------------------------------------------------------

    def test_normalizer_skipped_on_failed_status(self, tmp_path: Path) -> None:
        """DataNormalizer.normalize() is NOT called for status='failed'."""
        service = _make_service(tmp_path)
        specs = [_make_equity_spec("GOOG")]
        result = BatchResult(total_contracts=1, results=[_make_contract_result("GOOG", "failed")])

        mock_client = MagicMock()
        mock_metadata = MagicMock()
        mock_store = MagicMock()

        with patch("src.data.historical.download_service.DataNormalizer") as mock_normalizer_cls:
            mock_normalizer = MagicMock()
            mock_normalizer_cls.return_value = mock_normalizer

            service._post_download_normalize(
                client=mock_client,
                specs=specs,
                bar_size="5 mins",
                metadata=mock_metadata,
                store=mock_store,
                result=result,
            )

            mock_normalizer.normalize.assert_not_called()

    def test_normalizer_skipped_on_skipped_status(self, tmp_path: Path) -> None:
        """DataNormalizer.normalize() is NOT called for status='skipped'."""
        service = _make_service(tmp_path)
        specs = [_make_equity_spec("TSLA")]
        result = BatchResult(total_contracts=1, results=[_make_contract_result("TSLA", "skipped")])

        mock_client = MagicMock()
        mock_metadata = MagicMock()
        mock_store = MagicMock()

        with patch("src.data.historical.download_service.DataNormalizer") as mock_normalizer_cls:
            mock_normalizer = MagicMock()
            mock_normalizer_cls.return_value = mock_normalizer

            service._post_download_normalize(
                client=mock_client,
                specs=specs,
                bar_size="5 mins",
                metadata=mock_metadata,
                store=mock_store,
                result=result,
            )

            mock_normalizer.normalize.assert_not_called()

    # ------------------------------------------------------------------
    # Req 7.3: normalizer exception caught, WARNING logged, batch continues
    # ------------------------------------------------------------------

    def test_normalizer_exception_caught_and_logged(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Exception from normalize() is caught as WARNING; batch continues."""
        service = _make_service(tmp_path)
        specs = [_make_equity_spec("AAPL"), _make_equity_spec("MSFT")]
        result = BatchResult(
            total_contracts=2,
            results=[
                _make_contract_result("AAPL", "success"),
                _make_contract_result("MSFT", "success"),
            ],
        )

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []
        mock_metadata = MagicMock()
        mock_store = MagicMock()

        with patch("src.data.historical.download_service.DataNormalizer") as mock_normalizer_cls:
            mock_normalizer = MagicMock()
            # First call raises, second call succeeds
            mock_normalizer.normalize.side_effect = [
                RuntimeError("contiguity failed"),
                NormalizationResult(True, 0, 0),
            ]
            mock_normalizer_cls.return_value = mock_normalizer

            with caplog.at_level("WARNING"):
                service._post_download_normalize(
                    client=mock_client,
                    specs=specs,
                    bar_size="5 mins",
                    metadata=mock_metadata,
                    store=mock_store,
                    result=result,
                )

            # Both contracts should have had normalize attempted
            assert mock_normalizer.normalize.call_count == 2
            # WARNING logged for the failed one
            warning_msgs = [r.message for r in caplog.records if r.levelname == "WARNING"]
            assert any("AAPL" in m and "contiguity failed" in m for m in warning_msgs)

    # ------------------------------------------------------------------
    # Req 7.6: NormalizationResult failure (no exception) logged as WARNING
    # ------------------------------------------------------------------

    def test_normalization_result_failure_logged_as_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """NormalizationResult with success=False logs WARNING without raising."""
        service = _make_service(tmp_path)
        specs = [_make_equity_spec("NVDA")]
        result = BatchResult(total_contracts=1, results=[_make_contract_result("NVDA", "success")])

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = []
        mock_metadata = MagicMock()
        mock_store = MagicMock()

        with patch("src.data.historical.download_service.DataNormalizer") as mock_normalizer_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(
                success=False,
                gaps_detected=10,
                placeholders_inserted=5,
                error_message="something went wrong",
            )
            mock_normalizer_cls.return_value = mock_normalizer

            with caplog.at_level("WARNING"):
                service._post_download_normalize(
                    client=mock_client,
                    specs=specs,
                    bar_size="5 mins",
                    metadata=mock_metadata,
                    store=mock_store,
                    result=result,
                )

            warning_msgs = [r.message for r in caplog.records if r.levelname == "WARNING"]
            assert any("NVDA" in m and "something went wrong" in m for m in warning_msgs)

    # ------------------------------------------------------------------
    # Req 1.1: Trading schedule persisted during download loop
    # ------------------------------------------------------------------

    def test_trading_schedule_persisted_on_success(self, tmp_path: Path) -> None:
        """upsert_trading_schedule called with ContractDetails fields for successful contracts."""
        service = _make_service(tmp_path)
        specs = [_make_equity_spec("AAPL")]
        result = BatchResult(total_contracts=1, results=[_make_contract_result("AAPL", "success")])

        # Mock ContractDetails with trading hours data
        mock_details = MagicMock()
        mock_details.tradingHours = "20240102:0930-1600"
        mock_details.liquidHours = "20240102:0930-1600"
        mock_details.timeZoneId = "US/Eastern"

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = [mock_details]
        mock_metadata = MagicMock()
        mock_store = MagicMock()

        with patch("src.data.historical.download_service.DataNormalizer") as mock_normalizer_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(True, 0, 0)
            mock_normalizer_cls.return_value = mock_normalizer

            service._post_download_normalize(
                client=mock_client,
                specs=specs,
                bar_size="5 mins",
                metadata=mock_metadata,
                store=mock_store,
                result=result,
            )

        mock_metadata.upsert_trading_schedule.assert_called_once_with(
            symbol="AAPL",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            trading_hours="20240102:0930-1600",
            liquid_hours="20240102:0930-1600",
            timezone_id="US/Eastern",
        )

    def test_trading_schedule_persisted_with_none_fields_logs_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Empty/None trading hours fields are stored as None with WARNING log."""
        service = _make_service(tmp_path)
        specs = [_make_equity_spec("XYZ")]
        result = BatchResult(total_contracts=1, results=[_make_contract_result("XYZ", "success")])

        # ContractDetails with missing fields
        mock_details = MagicMock()
        mock_details.tradingHours = ""
        mock_details.liquidHours = None
        mock_details.timeZoneId = ""

        mock_client = MagicMock()
        mock_client.fetch_contract_details.return_value = [mock_details]
        mock_metadata = MagicMock()
        mock_store = MagicMock()

        with patch("src.data.historical.download_service.DataNormalizer") as mock_normalizer_cls:
            mock_normalizer = MagicMock()
            mock_normalizer.normalize.return_value = NormalizationResult(True, 0, 0)
            mock_normalizer_cls.return_value = mock_normalizer

            with caplog.at_level("WARNING"):
                service._post_download_normalize(
                    client=mock_client,
                    specs=specs,
                    bar_size="5 mins",
                    metadata=mock_metadata,
                    store=mock_store,
                    result=result,
                )

        # Should log warnings about missing fields
        warning_msgs = [r.message for r in caplog.records if r.levelname == "WARNING"]
        assert any("tradingHours" in m and "XYZ" in m for m in warning_msgs)
        assert any("liquidHours" in m and "XYZ" in m for m in warning_msgs)
        assert any("timeZoneId" in m and "XYZ" in m for m in warning_msgs)

        # Still persists (with None for empty fields, empty string for timezone)
        mock_metadata.upsert_trading_schedule.assert_called_once_with(
            symbol="XYZ",
            sec_type="STK",
            exchange="SMART",
            currency="USD",
            trading_hours=None,
            liquid_hours=None,
            timezone_id="",
        )

    def test_trading_schedule_not_persisted_for_failed_contracts(self, tmp_path: Path) -> None:
        """upsert_trading_schedule NOT called for failed/skipped contracts."""
        service = _make_service(tmp_path)
        specs = [_make_equity_spec("FAIL")]
        result = BatchResult(total_contracts=1, results=[_make_contract_result("FAIL", "failed")])

        mock_client = MagicMock()
        mock_metadata = MagicMock()
        mock_store = MagicMock()

        with patch("src.data.historical.download_service.DataNormalizer") as mock_normalizer_cls:
            mock_normalizer = MagicMock()
            mock_normalizer_cls.return_value = mock_normalizer

            service._post_download_normalize(
                client=mock_client,
                specs=specs,
                bar_size="5 mins",
                metadata=mock_metadata,
                store=mock_store,
                result=result,
            )

        mock_metadata.upsert_trading_schedule.assert_not_called()
        mock_client.fetch_contract_details.assert_not_called()
