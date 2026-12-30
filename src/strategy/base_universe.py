"""BaseUniverseStrategy abstract base class, universe file loading, and constants.

Defines the polymorphic interface for factor-based strategies that scan a universe
of instruments and output portfolio-level targets.  Parallel to ``BaseStrategy``,
which handles single-symbol bar-by-bar signal generation.

Both ABC types coexist — ``BaseUniverseStrategy`` is additive, not a replacement.

Requirements traced: Req 1.1-1.7, 3.1-3.7, NFR-4.1
"""

from __future__ import annotations

import abc
import copy
import json
from typing import TYPE_CHECKING, Any, Literal

import yaml


if TYPE_CHECKING:
    from pathlib import Path

    import pandas as pd

    from src.strategy.models import PortfolioTarget, PortfolioTargetDict


__all__: list[str] = [
    "MAX_UNIVERSE_SIZE",
    "VALID_REBALANCE_FREQUENCIES",
    "BaseUniverseStrategy",
    "RebalanceFrequencyLiteral",
    "load_universe",
]

RebalanceFrequencyLiteral = Literal["daily", "weekly", "monthly"]
"""Valid rebalance frequency values for universe strategies."""

VALID_REBALANCE_FREQUENCIES: frozenset[str] = frozenset({"daily", "weekly", "monthly"})
"""Runtime-accessible set of valid rebalance frequency strings."""

MAX_UNIVERSE_SIZE: int = 500
"""Maximum number of symbols in a universe definition."""

_ALLOWED_UNIVERSE_KEYS: frozenset[str] = frozenset({"symbols", "name"})
"""Keys permitted in a universe definition file."""

_MAX_SYMBOL_LENGTH: int = 20
"""Maximum character length for a single universe symbol."""

_MAX_UNIVERSE_NAME_LENGTH: int = 64
"""Maximum character length for the optional universe ``name`` field."""


# ── BaseUniverseStrategy ABC ─────────────────────────────────────────────────


class BaseUniverseStrategy(abc.ABC):
    """Abstract base class for universe/factor strategies.

    Parallel to ``BaseStrategy``.  Scans a universe of instruments and
    outputs a ``PortfolioTarget`` with target position weights.

    Contract guarantees
    -------------------
    * ``generate_portfolio()`` MUST be deterministic: given the same input
      ``universe_data`` dict (identical DataFrames), the method MUST return
      a byte-identical ``PortfolioTarget``.
    * ``generate_portfolio()`` MUST perform no I/O (network, disk, database)
      and MUST NOT access the system clock or environment variables.
    * ``on_fill()`` is informational only — returns None.
    * ``parameters`` exposes the active parameter set as a read-only,
      JSON-serializable dict.  Subclasses that override ``__init__`` MUST
      call ``super().__init__(parameters)`` — omitting the call leaves the
      backing store unset and any ``parameters`` access raises
      ``AttributeError``.

    Requirements traced: Req 1.1-1.7
    """

    def __init__(self, parameters: dict[str, Any] | None = None) -> None:
        """Store parameters and validate universe_symbols.

        Parameters
        ----------
        parameters : dict[str, Any] | None
            Parameter values, nested if needed.  Copied defensively.
            ``None`` yields an empty dict.

        Raises
        ------
        ValueError
            If ``universe_symbols`` violates any constraint (length, type,
            uniqueness, empty strings).
        """
        self._parameters: dict[str, Any] = {} if parameters is None else copy.deepcopy(dict(parameters))

        # Validate universe_symbols on instantiation — the concrete
        # subclass MUST have set self._symbols (or equivalent backing
        # store) before calling super().__init__().
        symbols = self.universe_symbols
        if not isinstance(symbols, list):
            msg = f"universe_symbols must be a list, got {type(symbols).__name__}"
            raise ValueError(msg)
        if not (1 <= len(symbols) <= MAX_UNIVERSE_SIZE):
            msg = f"universe_symbols must contain 1-{MAX_UNIVERSE_SIZE} elements, got {len(symbols)}"
            raise ValueError(msg)
        for i, s in enumerate(symbols):
            if not isinstance(s, str) or len(s) == 0:
                msg = f"universe_symbols[{i}] must be a non-empty string, got {s!r}"
                raise ValueError(msg)
        if len(set(symbols)) != len(symbols):
            dupes = sorted({s for s in symbols if symbols.count(s) > 1})
            msg = f"universe_symbols contains duplicates: {dupes}"
            raise ValueError(msg)

    @property
    def parameters(self) -> dict[str, Any]:
        """Active parameter set (read-only defensive copy)."""
        return copy.deepcopy(self._parameters)

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """Unique strategy identifier (1-64 chars, ``[a-z][a-z0-9_]*``)."""
        ...

    @property
    @abc.abstractmethod
    def universe_symbols(self) -> list[str]:
        """Full set of instruments to scan (1-500 unique non-empty strings)."""
        ...

    @property
    @abc.abstractmethod
    def rebalance_frequency(self) -> RebalanceFrequencyLiteral:
        """Rebalance cadence: ``"daily"``, ``"weekly"``, or ``"monthly"``."""
        ...

    @property
    @abc.abstractmethod
    def min_warmup_bars(self) -> int:
        """Minimum historical bars required before portfolio generation (≥ 1)."""
        ...

    @abc.abstractmethod
    def generate_portfolio(
        self,
        universe_data: dict[str, pd.DataFrame],
    ) -> PortfolioTarget | PortfolioTargetDict:
        """Compute target portfolio from universe data.

        Parameters
        ----------
        universe_data : dict[str, pd.DataFrame]
            Mapping of symbol → OHLCV DataFrame (UTC DatetimeIndex).
            Each DataFrame has at least ``min_warmup_bars`` rows.

        Returns
        -------
        PortfolioTarget | PortfolioTargetDict
            Target portfolio weights.  Validated at the consumption boundary.
        """
        ...

    @abc.abstractmethod
    def on_fill(self, fill_event: dict[str, object]) -> None:
        """Handle a fill notification (informational only).

        Parameters
        ----------
        fill_event : dict
            Fill details: perm_id, avg_price, filled_qty, timestamp.
        """
        ...

    @property
    def bracket_policy(self) -> str:
        """Bracket enforcement policy for orders submitted by this strategy.

        Returns ``"exempt"`` by default — universe strategy orders are
        submitted without SL/TP brackets because risk is managed at the
        portfolio level (weight limits, sector caps, account drawdown).

        Subclasses may override to return ``"atr_bracket"`` for dynamic
        ATR-based stop-loss and take-profit bracket attachment.

        See ``execution_live.md`` §5 (Bracket Exemption) and Req 17.1.
        """
        return "exempt"


# ── Universe file loading ────────────────────────────────────────────────────


def _validate_universe_dict(content: dict[str, object]) -> list[str]:
    """Validate the parsed content of a universe definition file.

    Extracted from ``load_universe()`` for complexity budget compliance.
    """
    # ── Unrecognized keys ─────────────────────────────────────────────────
    extra_keys = set(content.keys()) - _ALLOWED_UNIVERSE_KEYS
    if extra_keys:
        msg = (
            f"Unrecognized keys in universe definition: {sorted(extra_keys)}; "
            f"allowed keys are {sorted(_ALLOWED_UNIVERSE_KEYS)}"
        )
        raise ValueError(msg)

    # ── 'symbols' key ─────────────────────────────────────────────────────
    if "symbols" not in content:
        msg = "Universe definition must contain a 'symbols' key"
        raise ValueError(msg)

    symbols = content["symbols"]
    if not isinstance(symbols, list):
        msg = f"'symbols' must be a list, got {type(symbols).__name__}"
        raise ValueError(msg)

    if not (1 <= len(symbols) <= MAX_UNIVERSE_SIZE):
        msg = f"'symbols' must contain 1-{MAX_UNIVERSE_SIZE} elements, got {len(symbols)}"
        raise ValueError(msg)

    _validate_symbol_entries(symbols)

    # ── Duplicate check ───────────────────────────────────────────────────
    if len(set(symbols)) != len(symbols):
        dupes = sorted({s for s in symbols if symbols.count(s) > 1})
        msg = f"Duplicate symbols found: {dupes}"
        raise ValueError(msg)

    # ── Optional 'name' key ───────────────────────────────────────────────
    _validate_universe_name(content)

    return symbols


def _validate_symbol_entries(symbols: list[object]) -> None:
    """Validate each element in the symbols list."""
    for i, sym in enumerate(symbols):
        if not isinstance(sym, str):
            msg = f"symbols[{i}] must be a string, got {type(sym).__name__}"
            raise ValueError(msg)
        if len(sym) == 0:
            msg = f"symbols[{i}] must be non-empty"
            raise ValueError(msg)
        if sym != sym.strip():
            msg = f"symbols[{i}] has leading/trailing whitespace: {sym!r}"
            raise ValueError(msg)
        if len(sym) > _MAX_SYMBOL_LENGTH:
            msg = f"symbols[{i}] exceeds {_MAX_SYMBOL_LENGTH} characters: {sym!r} ({len(sym)} chars)"
            raise ValueError(msg)


def _validate_universe_name(content: dict[str, object]) -> None:
    """Validate the optional 'name' key if present."""
    if "name" not in content:
        return
    name = content["name"]
    if not isinstance(name, str) or len(name) == 0:
        msg = f"'name' must be a non-empty string, got {name!r}"
        raise ValueError(msg)
    if len(name) > _MAX_UNIVERSE_NAME_LENGTH:
        msg = f"'name' exceeds {_MAX_UNIVERSE_NAME_LENGTH} characters: {name!r} ({len(name)} chars)"
        raise ValueError(msg)


def load_universe(path: Path) -> list[str]:
    """Load and validate a universe definition file (YAML or JSON).

    Parameters
    ----------
    path : Path
        Path to ``.yaml``, ``.yml``, or ``.json`` universe definition file.

    Returns
    -------
    list[str]
        Validated list of symbol strings.

    Raises
    ------
    FileNotFoundError
        If *path* does not exist.
    ValueError
        If file content is structurally invalid: wrong top-level type,
        missing ``symbols`` key, constraint violations on symbols or name,
        unrecognized keys, unsupported file extension.

    Requirements traced: Req 3.1-3.7, NFR-4.1
    """
    if not path.exists():
        msg = f"Universe definition file not found: {path}"
        raise FileNotFoundError(msg)

    suffix = path.suffix.lower()
    raw_text = path.read_text(encoding="utf-8")

    if suffix in (".yaml", ".yml"):
        content = yaml.safe_load(raw_text)
    elif suffix == ".json":
        content = json.loads(raw_text)
    else:
        msg = f"Unsupported file extension '{suffix}' for universe definition; expected .yaml, .yml, or .json"
        raise ValueError(msg)

    # ── Top-level structure ───────────────────────────────────────────────
    if not isinstance(content, dict):
        actual_type = type(content).__name__
        msg = f"Universe definition must be a dict, got {actual_type}; expected a mapping with a 'symbols' key"
        raise ValueError(msg)

    return _validate_universe_dict(content)
