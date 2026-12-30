"""Locks between processes, held on a small file.

The operating system releases a lock when its process ends, also after a
crash, so a lock file that is left behind never blocks anything.
"""

from __future__ import annotations

import os
import sys
import time
from typing import TYPE_CHECKING, Self


if TYPE_CHECKING:
    from pathlib import Path
    from types import TracebackType


__all__: list[str] = ["FileLock", "LockTimeoutError", "is_locked"]

_RETRY_SECONDS: float = 0.02


class LockTimeoutError(TimeoutError):
    """Another process kept the lock for longer than we were ready to wait."""


class FileLock:
    """An exclusive lock on *path*. Two locks on one path exclude each other, also within one process.

    As a context manager it waits up to *timeout* seconds and raises
    ``LockTimeoutError``. ``acquire()`` returns ``False`` instead.
    """

    def __init__(self, path: Path, *, timeout: float = 0.0) -> None:
        self.path = path
        self._timeout = timeout
        self._descriptor: int | None = None

    @property
    def is_held(self) -> bool:
        """Whether this object holds the lock."""
        return self._descriptor is not None

    def acquire(self, timeout: float | None = None) -> bool:
        """Take the lock, waiting up to *timeout* seconds. Returns whether it is held.

        Raises ``OSError`` if the lock file cannot be created.
        """
        if self._descriptor is not None:
            msg = f"{self.path} is already locked by this object"
            raise RuntimeError(msg)
        deadline = time.monotonic() + (self._timeout if timeout is None else timeout)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            while not _try_lock(descriptor):
                if time.monotonic() >= deadline:
                    os.close(descriptor)
                    return False
                time.sleep(_RETRY_SECONDS)
        except BaseException:
            os.close(descriptor)
            raise
        self._descriptor = descriptor
        return True

    def release(self) -> None:
        """Give the lock back. Does nothing if it is not held."""
        if self._descriptor is None:
            return
        descriptor, self._descriptor = self._descriptor, None
        os.close(descriptor)  # closing the file releases the lock

    def __enter__(self) -> Self:
        if not self.acquire():
            msg = f"{self.path} is still locked by another process after {self._timeout:g} s"
            raise LockTimeoutError(msg)
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.release()


def is_locked(path: Path) -> bool:
    """Whether another holder has the lock at this moment.

    Looking takes the lock for an instant, so whoever wants it for good should
    be ready to wait for a moment.
    """
    if not path.exists():
        return False
    lock = FileLock(path)
    if lock.acquire():
        lock.release()
        return False
    return True


if sys.platform == "win32":
    import msvcrt

    def _try_lock(descriptor: int) -> bool:
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

else:
    import fcntl

    def _try_lock(descriptor: int) -> bool:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
