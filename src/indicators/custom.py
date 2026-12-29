"""Custom indicator protocol definition and runtime validation.

This module defines the formal interface contract for user-defined indicator
functions and provides a runtime validation utility to verify conformance.

Design decisions (design.md §Custom Indicator Validation):
- ``IndicatorProtocol`` uses ``typing.Protocol`` with ``@runtime_checkable``
  for structural subtyping.  The protocol is intentionally single-input only
  (``__call__(self, data: np.ndarray, **kwargs) -> np.ndarray``).  Multi-input
  custom indicators are deferred under YAGNI.
- ``validate_custom_indicator()`` probes the callable with a fixed-seed 100-element
  float64 array (seed=0xDEAD_BEEF) to ensure determinism and data diversity.
- Validation is fail-fast: the first violation raises ``TypeError`` immediately
  with a specific error message identifying the exact breach.
- Input non-mutation is verified via ``np.array_equal(probe, probe_copy,
  equal_nan=True)`` — this is the only check that correctly handles NaN in the
  probe array (NaN != NaN under == comparison).

Import boundary (tech.md §3, enforced by ruff + import-linter):
  ALLOWED  : numpy, typing, Python stdlib
  FORBIDDEN: pandas, src.live, src.backtest, src.data, and all banned modules
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

import numpy as np


if TYPE_CHECKING:
    from numpy.typing import NDArray


__all__: list[str] = ["IndicatorProtocol", "validate_custom_indicator"]


# ---------------------------------------------------------------------------
# Probe configuration constants
# ---------------------------------------------------------------------------

_PROBE_SEED: int = 0xDEAD_BEEF
"""Fixed RNG seed for the validation probe array.

Using a named constant (rather than an inline literal) makes it trivial to
trace the provenance of the probe value and ensures the design spec contract
(seed=0xDEAD_BEEF) is enforced in exactly one place.
"""

_PROBE_LENGTH: int = 100
"""Number of elements in the synthetic probe array used during validation."""


# ---------------------------------------------------------------------------
# IndicatorProtocol
# ---------------------------------------------------------------------------


@runtime_checkable
class IndicatorProtocol(Protocol):
    """Structural protocol for user-defined indicator callables.

    Any callable that accepts a 1-D ``np.ndarray`` (dtype ``float64``) and
    returns a 1-D ``np.ndarray`` (dtype ``float64``) of the **same length**
    satisfies this protocol structurally.

    The ``@runtime_checkable`` decorator enables ``isinstance(fn, IndicatorProtocol)``
    checks at runtime, which is used by downstream registry/validation tooling.

    Design constraints:
    - Single-input only: ``data`` is the sole positional argument.
    - ``**kwargs`` are permitted for optional configuration (e.g., period), but
      ``validate_custom_indicator()`` only calls the function with ``data`` and
      no keyword arguments.
    - The function MUST NOT mutate the input array.
    - The return array MUST have dtype ``float64`` and length ``== len(data)``.

    Example conforming implementation
    ----------------------------------
    >>> import numpy as np
    >>> def my_sma(data: np.ndarray, **kwargs) -> np.ndarray:
    ...     period = kwargs.get("period", 10)
    ...     out = np.full_like(data, np.nan, dtype=np.float64)
    ...     if len(data) >= period:
    ...         out[period - 1:] = np.convolve(data, np.ones(period) / period, mode='valid')
    ...     return out
    """

    def __call__(self, data: NDArray[np.float64], **kwargs: object) -> NDArray[np.float64]:
        """Compute indicator values from a 1-D float64 input array.

        Parameters
        ----------
        data : np.ndarray
            1-D float64 input array.  Must NOT be mutated.
        **kwargs : object
            Optional keyword arguments for indicator-specific configuration.

        Returns
        -------
        np.ndarray
            1-D float64 array of length ``len(data)``.
        """
        ...  # Protocol stub — no implementation required.


# ---------------------------------------------------------------------------
# validate_custom_indicator
# ---------------------------------------------------------------------------


def validate_custom_indicator(fn: object) -> None:
    """Validate that a callable conforms to ``IndicatorProtocol`` at runtime.

    Probes *fn* with a deterministic 100-element float64 array and verifies
    the following contracts in strict order (fail-fast):

    1. **Invocability** — ``fn(probe)`` executes without raising.
       Any exception raised by *fn* is wrapped in a ``TypeError``.

    2. **Return type** — the result is an ``np.ndarray`` instance.

    3. **Return dtype** — ``result.dtype == np.float64``.

    4. **Return length** — ``len(result) == len(probe)`` (== 100).

    5. **Input non-mutation** — the probe array is byte-identical to its
       pre-call copy (checked via ``np.array_equal(probe, probe_copy,
       equal_nan=True)``).

    Each failure raises ``TypeError`` with a message that names the exact
    violation.

    The probe array is generated from
    ``np.random.default_rng(seed=0xDEAD_BEEF).random(100)``.  This fixed
    seed guarantees determinism across calls while providing a diverse range
    of float64 values in ``(0.0, 1.0)`` to exercise the callable.

    Parameters
    ----------
    fn : object
        Any callable to validate.  Must be callable; need not be a class
        instance — plain functions, lambdas, and callable objects all work.

    Returns
    -------
    None
        Returns silently if all checks pass.

    Raises
    ------
    TypeError
        If *fn* violates any of the five contracts listed above.
        The exception message identifies the specific violation.

    Examples
    --------
    >>> import numpy as np
    >>> from src.indicators.custom import validate_custom_indicator
    >>> validate_custom_indicator(lambda d: np.full_like(d, np.nan))  # passes silently
    >>> validate_custom_indicator(lambda d: [0.0] * len(d))  # raises: not ndarray
    Traceback (most recent call last):
        ...
    TypeError: ...
    """
    # --- Build the fixed probe array ---
    # A single call to the default_rng constructor guarantees that the probe
    # is identical on every invocation of this function.  The .random() call
    # produces values uniformly in (0.0, 1.0), all finite, all non-NaN — a
    # clean baseline that exercises the callable without edge-case inputs.
    rng: np.random.Generator = np.random.default_rng(seed=_PROBE_SEED)
    probe: NDArray[np.float64] = rng.random(_PROBE_LENGTH)  # dtype float64, shape (100,)

    # --- Pre-call copy for mutation detection ---
    # np.array_equal(equal_nan=True) is the correct comparison because
    # NaN != NaN under standard IEEE 754 equality.  Using == would produce
    # a False positive for any NaN element in the probe.
    probe_copy: NDArray[np.float64] = probe.copy()

    # --- Contract 1: invocability ---
    # If fn raises for any reason, wrap it in TypeError.  The original
    # exception is chained (``from exc``) to preserve the traceback.
    try:
        result: object = fn(probe)  # type: ignore[operator]
    except Exception as exc:
        raise TypeError(f"validate_custom_indicator: calling fn(probe) raised {type(exc).__name__}: {exc}") from exc

    # --- Contract 2: return type must be np.ndarray ---
    if not isinstance(result, np.ndarray):
        raise TypeError(f"validate_custom_indicator: fn must return np.ndarray, got {type(result).__name__}")

    # From this point result is known to be np.ndarray; narrow the type.
    result_array: NDArray[np.float64] = result

    # --- Contract 3: return dtype must be float64 ---
    if result_array.dtype != np.float64:
        raise TypeError(f"validate_custom_indicator: fn return dtype must be float64, got {result_array.dtype}")

    # --- Contract 4: return length must equal input length ---
    if len(result_array) != len(probe):
        raise TypeError(
            f"validate_custom_indicator: fn return length must equal input "
            f"length ({len(probe)}), got {len(result_array)}"
        )

    # --- Contract 5: input array must not be mutated ---
    # np.array_equal with equal_nan=True treats (NaN, NaN) as equal, which
    # is the correct semantics for a bit-level mutation check.
    if not np.array_equal(probe, probe_copy, equal_nan=True):
        raise TypeError(
            "validate_custom_indicator: fn mutated the input array; indicator functions must not modify their inputs"
        )
