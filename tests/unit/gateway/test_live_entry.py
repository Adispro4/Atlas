"""Unit tests for live.py entry point.

All tests mock external dependencies -- no real TWS connection.
Validates: Req 13.1, 13.2, 13.3, 13.5, 13.7.
"""

from __future__ import annotations

import logging
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from live import _build_parser, _check_kill_switch, _wait_for_previous, main

from src.core.alerts import alert
from src.core.config import NotificationsConfig
from src.core.errors import ConfigurationError, IBKRConnectionError
from src.core.run_window import trading_lock
from src.notifications import AlertLogHandler, TelegramNotifier
from tests.fake_telegram import FakeTelegram


if TYPE_CHECKING:
    from collections.abc import Iterator


# -- Helpers ----------------------------------------------------------------


def _make_config() -> MagicMock:
    """Create a mock SystemConfig with valid fields."""
    config = MagicMock()
    config.ibkr.trading_mode = "paper"
    config.ibkr.host = "127.0.0.1"
    config.ibkr.port = 7497
    config.storage.log_dir = "./logs"
    config.logging.level = "INFO"
    config.logging.rotate_max_mb = 50
    config.logging.retention_days = 90
    config.notifications = NotificationsConfig()
    return config


# == Parser Tests ===========================================================


class TestBuildParser:
    def test_config_arg_parsed(self) -> None:
        parser = _build_parser()
        args = parser.parse_args(["--config", "config/config_live.yaml"])
        assert args.config == "config/config_live.yaml"

    def test_config_arg_defaults_to_none(self) -> None:
        parser = _build_parser()
        args = parser.parse_args([])
        assert args.config is None


# == Kill Switch Tests ======================================================


class TestKillSwitchCheck:
    @pytest.mark.parametrize(
        ("trading_mode", "lockfile_name"),
        [
            ("paper", "KILLSWITCH_PAPER"),
            ("live", "KILLSWITCH_LIVE"),
        ],
    )
    def test_exits_when_lockfile_present(self, tmp_path: Path, trading_mode: str, lockfile_name: str) -> None:
        """Req 13.3: KILLSWITCH_{MODE} present -> exit 1 for both paper and live."""
        config = _make_config()
        config.ibkr.trading_mode = trading_mode

        lockfile = tmp_path / "data" / lockfile_name
        lockfile.parent.mkdir(parents=True, exist_ok=True)
        lockfile.touch()

        # Patch Path constructor so Path("data") / lockfile_name resolves to our tmp file
        with (
            patch("live.Path", side_effect=lambda *args: lockfile.parent if args == ("data",) else Path(*args)),
            pytest.raises(SystemExit) as exc_info,
        ):
            _check_kill_switch(config)
        assert exc_info.value.code == 1

    @pytest.mark.parametrize("trading_mode", ["paper", "live"])
    def test_proceeds_when_lockfile_absent(self, trading_mode: str) -> None:
        """Req 13.3: no lockfile -> no exit for both paper and live modes."""
        config = _make_config()
        config.ibkr.trading_mode = trading_mode
        with patch.object(Path, "exists", return_value=False):
            _check_kill_switch(config)  # Should not raise


# == Main Entry Point Tests =================================================


class TestWaitForPrevious:
    def test_the_default_is_not_to_wait(self) -> None:
        assert _build_parser().parse_args([]).wait_for_previous == 0
        assert _build_parser().parse_args(["--wait-for-previous", "300"]).wait_for_previous == 300

    def test_returns_at_once_when_nothing_trades(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        _wait_for_previous("paper", 0)

    def test_gives_up_while_the_other_one_still_trades(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.chdir(tmp_path)
        with trading_lock("paper"), pytest.raises(SystemExit) as exc_info:
            _wait_for_previous("paper", 0)
        assert exc_info.value.code == 1
        assert "still runs after 0 s" in capsys.readouterr().err

    def test_goes_on_once_the_other_one_has_ended(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        other = trading_lock("paper")
        other.__enter__()
        waited: list[float] = []

        def end_the_other(seconds: float) -> None:
            waited.append(seconds)
            other.__exit__(None, None, None)

        monkeypatch.setattr("time.sleep", end_the_other)
        _wait_for_previous("paper", 30)

        assert waited == [0.5]

    def test_the_config_is_read_again_after_the_wait(self) -> None:
        order: list[str] = []
        config = _make_config()
        with (
            patch("sys.argv", ["live", "--wait-for-previous", "5"]),
            patch("live.resolve_config_path", return_value=Path("config.yaml")),
            patch("live.load_and_validate_config", side_effect=lambda _: order.append("load") or config),
            patch("live._wait_for_previous", side_effect=lambda *args: order.append(f"wait {args}")),
            patch("live.configure_logging"),
            patch("live._check_kill_switch"),
            patch("src.execution.account_files.AccountFiles"),
            patch("live.asyncio.run"),
        ):
            main()

        assert order == ["load", "wait ('paper', 5)", "load"]


class TestTwsNotReachable:
    def test_the_message_says_what_to_do(self, caplog: pytest.LogCaptureFixture) -> None:
        config = _make_config()
        config.ibkr.active_client_id = 2
        with (
            patch("sys.argv", ["live"]),
            patch("live.resolve_config_path", return_value=Path("config.yaml")),
            patch("live.load_and_validate_config", return_value=config),
            patch("live.configure_logging"),
            patch("live._check_kill_switch"),
            patch("src.execution.account_files.AccountFiles") as files,
            patch("live.asyncio.run", side_effect=IBKRConnectionError("refused")),
            caplog.at_level(logging.CRITICAL),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        assert "TWS does not answer at 127.0.0.1:7497" in caplog.text
        assert "log in to the paper account" in caplog.text
        assert "client ID 2" in caplog.text
        files.return_value.release.assert_called_once_with()


class TestMain:
    def test_config_validation_failure_exits_1(self) -> None:
        """Req 13.7: config failure -> exit 1 before any socket."""
        with (
            patch("sys.argv", ["live"]),
            patch("live.resolve_config_path", return_value=Path("bad.yaml")),
            patch("live.load_and_validate_config", side_effect=SystemExit(1)),
            pytest.raises(SystemExit) as exc_info,
        ):
            main()
        assert exc_info.value.code == 1

    def test_configure_logging_called_after_config(self) -> None:
        """Req 13.2: configure_logging() called immediately after config loads."""
        config = _make_config()
        call_order: list[str] = []

        def _track_load(path: Path) -> MagicMock:
            call_order.append("load_config")
            return config

        def _track_logging(**kwargs: object) -> None:
            call_order.append("configure_logging")

        with (
            patch("sys.argv", ["live"]),
            patch("live.resolve_config_path", return_value=Path("config.yaml")),
            patch("live.load_and_validate_config", side_effect=_track_load),
            patch("live.configure_logging", side_effect=_track_logging),
            patch("live._check_kill_switch"),
            patch("src.execution.account_files.AccountFiles"),
            patch("live.asyncio.run"),
        ):
            main()

        assert call_order == ["load_config", "configure_logging"]

    def test_asyncio_run_called(self) -> None:
        """Req 13.4: asyncio.run() invoked with the gateway coroutine."""
        config = _make_config()

        with (
            patch("sys.argv", ["live"]),
            patch("live.resolve_config_path", return_value=Path("config.yaml")),
            patch("live.load_and_validate_config", return_value=config),
            patch("live.configure_logging"),
            patch("live._check_kill_switch"),
            patch("src.execution.account_files.AccountFiles") as files,
            patch("live.asyncio.run") as mock_run,
        ):
            mock_run.side_effect = lambda _: files.return_value.claim.assert_called_once_with()
            main()

        mock_run.assert_called_once()
        files.return_value.release.assert_called_once_with()

    def test_refuses_to_start_when_the_account_files_are_taken(self, capsys: pytest.CaptureFixture[str]) -> None:
        with (
            patch("sys.argv", ["live"]),
            patch("live.resolve_config_path", return_value=Path("config.yaml")),
            patch("live.load_and_validate_config", return_value=_make_config()),
            patch("live.configure_logging"),
            patch("live._check_kill_switch"),
            patch(
                "src.execution.account_files.AccountFiles.claim",
                side_effect=ConfigurationError("Another process already uses paper trading"),
            ),
            patch("live.asyncio.run") as mock_run,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        assert "already uses paper trading" in capsys.readouterr().err
        mock_run.assert_not_called()

    def test_refuses_to_start_when_the_log_is_taken(self) -> None:
        with (
            patch("sys.argv", ["live"]),
            patch("live.resolve_config_path", return_value=Path("config.yaml")),
            patch("live.load_and_validate_config", return_value=_make_config()),
            patch("live.configure_logging", side_effect=ConfigurationError("Is Atlas already running?")) as logging_,
            patch("live.asyncio.run") as mock_run,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        assert logging_.call_args.kwargs["name"] == "live_paper"
        mock_run.assert_not_called()


# == Alerts ===================================================================


class TestAlertsOfAStart:
    """What ``main()`` reports when trading does not start, and that the notifier is always closed."""

    @pytest.fixture
    def bot(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeTelegram]:
        """A fake Telegram that ``main()`` sends to."""
        server = FakeTelegram()
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:token")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
        monkeypatch.setattr("src.notifications.telegram.TelegramNotifier", partial(TelegramNotifier, url=server.url))
        yield server
        server.close()

    @pytest.fixture
    def closed(self, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
        calls: list[bool] = []
        real = TelegramNotifier.close

        def close(notifier: TelegramNotifier, seconds: float = 10.0) -> None:
            calls.append(True)
            real(notifier, seconds)

        monkeypatch.setattr(TelegramNotifier, "close", close)
        return calls

    @pytest.fixture(autouse=True)
    def _no_handler_left(self) -> Iterator[None]:
        before = list(logging.getLogger().handlers)
        yield
        for handler in list(logging.getLogger().handlers):
            if isinstance(handler, AlertLogHandler) and handler not in before:
                logging.getLogger().removeHandler(handler)

    @staticmethod
    def _main(**patches: object) -> None:
        """Run ``main()`` with a paper config, without TWS and without the files of an account."""
        with (
            patch("sys.argv", ["live"]),
            patch("live.resolve_config_path", return_value=Path("config.yaml")),
            patch("live.load_and_validate_config", return_value=_make_config()),
            patch("live.configure_logging"),
            patch("live._check_kill_switch", **patches.get("kill_switch", {})),
            patch("src.execution.account_files.AccountFiles") as files,
            patch("live.asyncio.run", **patches.get("run", {})),
        ):
            files.return_value.claim.side_effect = patches.get("claim")
            main()

    def test_the_kill_switch_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        bot: FakeTelegram,
        closed: list[bool],
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "KILLSWITCH_PAPER").touch()

        with pytest.raises(SystemExit) as exc_info:
            self._main(kill_switch={"side_effect": _check_kill_switch})

        assert exc_info.value.code == 1
        [text] = bot.texts
        assert text.startswith("PAPER: Trading did not start\nKill switch lockfile found:")
        assert closed == [True]

    def test_tws_does_not_answer(self, bot: FakeTelegram, closed: list[bool]) -> None:
        with pytest.raises(SystemExit):
            self._main(run={"side_effect": IBKRConnectionError("refused")})

        [text] = bot.texts
        assert text.startswith("PAPER: Trading did not start\nTrading did not start: TWS does not answer at 127.0.0.1")
        assert closed == [True]

    def test_the_files_of_the_account_are_taken(self, bot: FakeTelegram, closed: list[bool]) -> None:
        with pytest.raises(SystemExit):
            self._main(claim=ConfigurationError("Another process already uses paper trading"))

        assert bot.texts == [
            "PAPER: Trading did not start\nRefusing to start: Another process already uses paper trading"
        ]
        assert closed == [True]

    def test_an_error_without_a_grave_line_is_named(self, bot: FakeTelegram, closed: list[bool]) -> None:
        with pytest.raises(OSError, match="disk"):
            self._main(claim=OSError("disk"))

        assert bot.texts == ["PAPER: Trading did not start\nOSError. See the log."]
        assert closed == [True]

    @pytest.mark.parametrize("end", [None, KeyboardInterrupt(), SystemExit(0), SystemExit(None)])
    def test_an_orderly_end_sends_nothing(
        self, bot: FakeTelegram, closed: list[bool], end: BaseException | None
    ) -> None:
        if end is None:
            self._main()
        else:
            with pytest.raises(type(end)):
                self._main(run={"side_effect": end})

        assert bot.calls == []
        assert closed == [True]

    @pytest.mark.parametrize("told", ["kill_switch", "start_failed", "trading_ended", "shutdown"])
    def test_no_second_message_after_one_that_says_it(self, bot: FakeTelegram, closed: list[bool], told: str) -> None:
        def end_after_the_report(_coroutine: object) -> None:
            logging.getLogger("atlas").critical("Already said.", extra=alert(told))  # type: ignore[arg-type]
            raise SystemExit(1)

        with pytest.raises(SystemExit):
            self._main(run={"side_effect": end_after_the_report})

        [text] = bot.texts
        assert text.endswith("\nAlready said.")
        assert closed == [True]

    @pytest.mark.parametrize("missing", ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"])
    def test_without_a_bot_nothing_is_created(
        self, monkeypatch: pytest.MonkeyPatch, bot: FakeTelegram, missing: str
    ) -> None:
        monkeypatch.setenv(missing, "")
        before = list(logging.getLogger().handlers)

        with pytest.raises(SystemExit):
            self._main(run={"side_effect": IBKRConnectionError("refused")})

        assert logging.getLogger().handlers == before
        assert bot.calls == []


class TestTelegramCommand:
    def test_it_only_sets_up_and_starts_nothing(self) -> None:
        config = _make_config()
        with (
            patch("sys.argv", ["live", "telegram", "--config", "other.yaml"]),
            patch("live.resolve_config_path", return_value=Path("other.yaml")) as resolve,
            patch("live.load_and_validate_config", return_value=config),
            patch("live.configure_logging") as logging_,
            patch("live.set_up_telegram", return_value=1) as set_up,
            patch("live.create_notifier") as create,
            patch("live.asyncio.run") as mock_run,
            pytest.raises(SystemExit) as exc_info,
        ):
            main()

        assert exc_info.value.code == 1
        resolve.assert_called_once_with("other.yaml")
        set_up.assert_called_once_with(config.notifications, "PAPER")
        assert logging_.call_args.kwargs["name"] == "live_paper_command"
        create.assert_not_called()
        mock_run.assert_not_called()


# == Phase 4-5 Wiring Smoke Tests ==========================================


class TestPhase45WiringSmoke:
    """Verify Phase 4-5 components are importable and the TaskGroup lifecycle pattern works."""

    def test_all_phase_4_5_components_importable(self) -> None:
        """All six newly-wired Phase 4-5 component classes can be imported."""
        from src.data.historical.parquet_store import ParquetStore
        from src.data.live.feed_manager import FeedManager
        from src.execution.orchestration.capital import CapitalAllocator
        from src.execution.orchestration.dispatcher import StrategyDispatcher
        from src.execution.orchestration.drift import DriftMonitor
        from src.execution.orders.risk import RiskGate

        assert callable(CapitalAllocator)
        assert callable(StrategyDispatcher)
        assert callable(DriftMonitor)
        assert callable(RiskGate)
        assert callable(ParquetStore)
        assert callable(FeedManager)

    def test_taskgroup_lifecycle_clean_shutdown(self) -> None:
        """TaskGroup + _lifecycle_coordinator shuts down cleanly when shutdown_event fires."""
        import asyncio
        import contextlib

        async def _run() -> list[str]:
            events: list[str] = []
            shutdown_event = asyncio.Event()
            kill_switch_event = asyncio.Event()
            fm_stop_event = asyncio.Event()

            async def _gw_dispatcher() -> None:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    events.append("gw_cancelled")
                    raise

            async def _fm_run() -> None:
                # Real FeedManager.run() exits when stop() sets _running=False
                await fm_stop_event.wait()
                events.append("fm_exited")

            async def _sd_run(evt: asyncio.Event) -> None:
                await evt.wait()
                events.append("sd_exited")

            async def _stop_fm() -> None:
                fm_stop_event.set()
                events.append("fm_stopped")

            try:
                async with asyncio.TaskGroup() as tg:
                    gw_task = tg.create_task(_gw_dispatcher())
                    tg.create_task(_fm_run())
                    sd_task = tg.create_task(_sd_run(shutdown_event))

                    async def _coordinator() -> None:
                        shutdown_w = asyncio.create_task(shutdown_event.wait())
                        kill_w = asyncio.create_task(kill_switch_event.wait())
                        _done, pending = await asyncio.wait(
                            {shutdown_w, kill_w},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for t in pending:
                            t.cancel()
                        if not sd_task.done():
                            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                                await asyncio.wait_for(asyncio.shield(sd_task), timeout=5.0)
                        await _stop_fm()
                        gw_task.cancel()

                    tg.create_task(_coordinator())
                    await asyncio.sleep(0.05)
                    shutdown_event.set()
            except* asyncio.CancelledError:
                events.append("cancelled_group")

            return events

        result = asyncio.run(_run())
        assert "sd_exited" in result
        assert "fm_stopped" in result
        assert "gw_cancelled" in result
