"""Notes every write into the project's real research/, logs/ and data/ folders.

conftest.py installs the audit hook once and fails the test that made the write.
Writes that raise no Python audit event (pyarrow, subprocesses) are not seen.
"""

import os
import sys
from functools import cache
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit


_ROOT: str = os.path.normcase(str(Path(__file__).resolve().parent.parent))
_PROTECTED: tuple[str, ...] = tuple(os.path.join(_ROOT, name) + os.sep for name in ("research", "logs", "data"))
_PRICE_STORE: str = os.path.join(_ROOT, "data", "historical") + os.sep
_WRITE_FLAGS: int = os.O_WRONLY | os.O_RDWR | os.O_CREAT
_EVENTS: frozenset[str] = frozenset({"open", "os.mkdir", "os.rename", "os.remove", "sqlite3.connect"})

_notes: list[str] = []


def _protected_path(raw: object, dir_fd: object = None) -> str | None:
    """Return the absolute path if *raw* lies in a protected folder, else None."""
    if not isinstance(raw, str | bytes | os.PathLike):
        return None  # a file descriptor or None
    path = os.fsdecode(raw)
    if not os.path.isabs(path) and isinstance(dir_fd, int) and dir_fd >= 0:
        # Relative to an open folder, as in shutil.rmtree. Only Linux can name that folder.
        path = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), path)
    path = os.path.abspath(path)
    compared = os.path.normcase(path) + os.sep
    if not compared.startswith(_PROTECTED) or "__pycache__" in compared:
        return None
    return path


def _sqlite_file(database: object) -> object:
    """Return the file a sqlite3.connect call may write to, or None for a read or memory."""
    if not isinstance(database, str | bytes | os.PathLike):
        return None
    name = os.fsdecode(database)
    if name in ("", ":memory:"):
        return None
    if not name.startswith("file:"):
        return name
    parts = urlsplit(name)
    if set(parse_qs(parts.query).get("mode", [])) & {"ro", "memory"}:
        return None
    path = unquote(parts.path)
    if sys.platform == "win32" and path[:1] == "/" and path[2:3] == ":":
        path = path[1:]
    return None if path in ("", ":memory:") else path


def written_paths(event: str, args: tuple[object, ...]) -> list[str]:
    """Return the protected paths that this audit event is about to write to."""
    if event == "open":
        path, mode, flags = args[0], args[1], args[2]
        if isinstance(mode, str):
            writes = any(letter in mode for letter in "wax+")
        else:
            writes = isinstance(flags, int) and bool(flags & _WRITE_FLAGS)
        found = [_protected_path(path)] if writes else []
    elif event == "os.mkdir":
        target = _protected_path(args[0], args[2])
        found = [] if target is not None and os.path.isdir(target) else [target]
    elif event == "os.remove":
        target = _protected_path(args[0], args[1])
        found = [target] if target is not None and os.path.lexists(target) else []
    elif event == "os.rename":
        found = [_protected_path(args[0], args[2]), _protected_path(args[1], args[3])]
    elif event == "sqlite3.connect":
        found = [_protected_path(_sqlite_file(args[0]))]
    else:
        return []
    # Reading stored bars takes the price store's lock, which creates the lock file.
    return [
        path
        for path in found
        if path is not None
        and not (os.path.basename(path) == ".lock" and os.path.normcase(path).startswith(_PRICE_STORE))
    ]


def _hook(event: str, args: tuple[object, ...]) -> None:
    if event not in _EVENTS:
        return
    try:
        _notes.extend(written_paths(event, args))
    except Exception:  # an audit hook that raises would break the call it watches
        return


@cache
def install() -> None:
    """Add the audit hook. Python cannot remove one, so only the first call adds it."""
    sys.addaudithook(_hook)


def take_notes() -> list[str]:
    """Return the paths noted since the last call, without repeats, and forget them."""
    paths = list(dict.fromkeys(_notes))
    _notes.clear()
    return paths
