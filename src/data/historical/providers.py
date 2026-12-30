"""Where the prices of each provider are stored, so that two providers' prices never mix.

IBKR's prices stay in the data folder itself. Every other provider has a folder
there that is a complete store of its own, with its own ``metadata.sqlite``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from pathlib import Path


__all__: list[str] = ["IBKR", "check_provider", "list_providers", "provider_root"]

IBKR = "ibkr"

_FOLDER = "providers"
_NAME = re.compile(r"[a-z0-9_]{1,32}")


def check_provider(name: str) -> str:
    """Return *name* if it can name a provider and its folder. Raises ``ValueError``."""
    if not _NAME.fullmatch(name):
        msg = f"provider {name!r} must be up to 32 small letters, digits or _"
        raise ValueError(msg)
    return name


def provider_root(storage_root: Path, provider: str) -> Path:
    """The folder of the provider's prices. IBKR's is *storage_root* itself."""
    check_provider(provider)
    return storage_root if provider == IBKR else storage_root / _FOLDER / provider


def list_providers(storage_root: Path) -> list[str]:
    """IBKR, then every other provider with a folder."""
    folder = storage_root / _FOLDER
    others = (
        sorted(path.name for path in folder.iterdir() if path.is_dir() and _NAME.fullmatch(path.name))
        if folder.is_dir()
        else []
    )
    return [IBKR, *(name for name in others if name != IBKR)]
