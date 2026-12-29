"""Float-to-Decimal precision boundary utility.

The sole auditable conversion point between the signal/indicator layer
(float64) and the execution/money layer (decimal.Decimal).
"""

import logging
import math
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import numpy as np

from src.core.errors import PrecisionError


__all__: list[str] = ["to_execution_decimal"]

logger = logging.getLogger(__name__)

_DEFAULT_EPSILON: float = 1e-10
_FLOAT64_MIN_NORMAL: float = 2.2250738585072014e-308
"""Smallest normal (non-subnormal) positive float64 value."""


def to_execution_decimal(
    value: float | np.floating,
    *,
    quantize: str | None = None,
    epsilon: float = _DEFAULT_EPSILON,
) -> Decimal:
    """Convert a signal-layer float to an execution-layer Decimal.

    This is the SOLE float→Decimal conversion point in the codebase.
    All monetary calculations downstream use the returned Decimal.

    Parameters
    ----------
    value : float | np.floating
        The numeric value from the signal/indicator layer.
    quantize : str | None
        Optional Decimal quantization specifier (e.g., "0.01", "1").
        When provided, the result is rounded using ROUND_HALF_UP.
    epsilon : float
        Precision loss warning threshold. If |float - Decimal| > epsilon,
        a WARNING is logged. Default: 1e-10.

    Returns
    -------
    decimal.Decimal
        The converted value suitable for monetary calculations.

    Raises
    ------
    PrecisionError
        If value is NaN, Inf, or quantize is invalid.
    """
    # Convert numpy scalar to Python float for uniform handling
    if isinstance(value, np.floating):
        value = float(value)

    # Guard: NaN
    if math.isnan(value):
        raise PrecisionError(
            f"Cannot convert NaN to Decimal (received: {value!r})",
            value=value,
        )

    # Guard: Infinity
    if math.isinf(value):
        raise PrecisionError(
            f"Cannot convert infinite value to Decimal (received: {value!r})",
            value=value,
        )

    # Guard: Negative zero → normalize to positive zero
    if value == 0.0 and math.copysign(1.0, value) < 0:
        return Decimal("0")

    # Subnormal float detection and logging
    if value != 0.0 and abs(value) < _FLOAT64_MIN_NORMAL:
        logger.debug(
            "subnormal float detected: %r",
            value,
            extra={"domain": "[SYSTEM.CORE]"},
        )

    # Core conversion via str() path
    result = Decimal(str(value))

    # Precision loss warning
    if abs(value - float(result)) > epsilon:
        logger.warning(
            "Precision loss in to_execution_decimal: original=%r converted=%s delta=%e",
            value,
            result,
            abs(value - float(result)),
            extra={"domain": "[SYSTEM.CORE]"},
        )

    # Optional quantization
    if quantize is not None:
        try:
            quantize_spec = Decimal(quantize)
        except InvalidOperation as exc:
            raise PrecisionError(
                f"Invalid quantize specifier: '{quantize}'",
                value=quantize,
            ) from exc
        result = result.quantize(quantize_spec, rounding=ROUND_HALF_UP)

    return result
