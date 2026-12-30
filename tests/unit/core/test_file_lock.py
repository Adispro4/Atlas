"""Locks between processes."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from typing import TYPE_CHECKING

import pytest

from src.core.file_lock import FileLock, LockTimeoutError


if TYPE_CHECKING:
    from pathlib import Path

_HOLDER = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from src.core.file_lock import FileLock
    lock = FileLock(Path(sys.argv[1]))
    print("held" if lock.acquire() else "refused", flush=True)
    sys.stdin.read()
    """
)


def _holder(path: Path) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 — our own script
        [sys.executable, "-c", _HOLDER, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )


def _first_line(process: subprocess.Popen[str]) -> str:
    assert process.stdout is not None
    return process.stdout.readline().strip()


def test_excludes_another_process_until_it_ends(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"
    lock = FileLock(path)
    with _holder(path) as other:
        assert _first_line(other) == "held"
        assert not lock.acquire()
        assert not lock.is_held
        other.kill()  # a crash: nothing releases the lock but the operating system
    assert path.exists()
    assert lock.acquire(timeout=5.0)
    with _holder(path) as other:
        assert _first_line(other) == "refused"
        other.kill()
    lock.release()


def test_excludes_a_second_lock_in_the_same_process(tmp_path: Path) -> None:
    first, second = FileLock(tmp_path / "x.lock"), FileLock(tmp_path / "x.lock")
    with first:
        assert first.is_held
        assert not second.acquire()
    assert not first.is_held
    assert second.acquire()
    second.release()


def test_context_manager_raises_when_it_cannot_wait_longer(tmp_path: Path) -> None:
    with (
        FileLock(tmp_path / "x.lock"),
        pytest.raises(LockTimeoutError, match="still locked"),
        FileLock(tmp_path / "x.lock", timeout=0.05),
    ):
        pass


def test_taking_a_lock_twice_is_a_mistake(tmp_path: Path) -> None:
    lock = FileLock(tmp_path / "x.lock")
    with lock, pytest.raises(RuntimeError, match="already locked"):
        lock.acquire()


def test_release_without_a_lock_does_nothing(tmp_path: Path) -> None:
    FileLock(tmp_path / "x.lock").release()


def test_creates_the_folder(tmp_path: Path) -> None:
    with FileLock(tmp_path / "a" / "b" / "x.lock"):
        assert (tmp_path / "a" / "b" / "x.lock").exists()
