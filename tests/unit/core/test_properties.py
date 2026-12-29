"""Property-based tests for src/core/ modules.

Uses Hypothesis to validate universal correctness guarantees
that must hold for ALL valid inputs, not just specific examples.
"""

import logging
import math
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path

import numpy as np
import pytest
import yaml
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from src.core.config import load_and_validate_config
from src.core.precision import to_execution_decimal


# ─── Property 1: Configuration round-trip preserves data ─────────────────────


# Strategy: valid config dicts with fields within Pydantic constraints
_valid_ports = st.integers(min_value=1, max_value=65535)
_valid_trading_modes = st.sampled_from(["live", "paper"])
_valid_log_levels = st.sampled_from(["DEBUG", "INFO", "WARNING", "ERROR"])
_valid_lifecycle_policies = st.sampled_from(["market_close", "indefinite", "time_bound"])
_valid_shutdown_modes = st.sampled_from(["pause", "full"])
_valid_recon_policies = st.sampled_from(["halt_and_alert", "auto_adopt"])
_valid_drawdown_refs = st.sampled_from(["high_water_mark", "session_start"])
_positive_floats = st.floats(min_value=0.01, max_value=99999.0, allow_nan=False, allow_infinity=False)
_pct_floats = st.floats(min_value=0.01, max_value=100.0, allow_nan=False, allow_infinity=False)


@st.composite
def _valid_config_dicts(draw: st.DrawFn) -> dict:
    """Generate valid configuration dictionaries within Pydantic constraints."""
    port = draw(_valid_ports)
    trading_mode = draw(_valid_trading_modes)
    log_level = draw(_valid_log_levels)
    lifecycle = draw(_valid_lifecycle_policies)
    shutdown_mode = draw(_valid_shutdown_modes)
    recon_policy = draw(_valid_recon_policies)
    drawdown_ref = draw(_valid_drawdown_refs)
    daily_drawdown_ref = draw(_valid_drawdown_refs)
    kill_switch_pct = draw(st.floats(min_value=0.01, max_value=100.0, allow_nan=False, allow_infinity=False))
    retention_days = draw(st.integers(min_value=1, max_value=365))
    rotate_max_mb = draw(st.integers(min_value=1, max_value=1000))

    return {
        "ibkr": {
            "host": "127.0.0.1",
            "port": port,
            "client_id_live": 1,
            "client_id_paper": 2,
            "heartbeat_timeout_sec": 10,
            "outbound_msg_rate_limit": 50,
            "trading_mode": trading_mode,
        },
        "storage": {
            "historical_data_path": "./data/historical",
            "strategy_registry_db": "./research/strategy_registry.sqlite",
            "live_state_db": "./data/live_state.sqlite",
            "audit_db": "./data/audit.sqlite",
            "log_dir": "./logs",
        },
        "risk": {
            "kill_switch_max_drawdown_pct": kill_switch_pct,
            "drawdown_reference": drawdown_ref,
            "daily_drawdown_reference": daily_drawdown_ref,
            "max_position_size_usd": 50000,
            "daily_loss_limit_usd": 10000,
            "per_strategy_max_notional_usd": 25000,
            "per_strategy_max_contracts": 100,
            "concentration_limit_pct": 30.0,
            "margin_excess_liquidity_floor_usd": 5000,
            "gap_scenario_action": "flatten_and_halt",
            "reconciliation_policy": recon_policy,
        },
        "capital": {
            "allocation_model": "weighted",
            "strategy_weights": {},
            "reservation_mode": "hard",
        },
        "backtest": {
            "default_slippage_bps": 2,
            "transaction_cost_model": "tiered",
            "oos_split_ratio": 0.3,
            "data_split_method": "temporal",
            "transaction_costs": {},
        },
        "llm": {
            "provider": "generic",
            "model": "",
            "api_key_env_var": "LLM_API_KEY",
            "max_refinement_iterations": 3,
        },
        "strategy": {
            "computation_time_budget_ms": 100,
            "budget_violation_warn_threshold": 1,
            "budget_violation_disable_threshold": 3,
        },
        "drift": {
            "rolling_window_days": 30,
            "evaluation_frequency": "end_of_session",
            "sigma_warn": 1.5,
            "sigma_pause": 2.0,
            "sigma_flatten": 3.0,
        },
        "logging": {
            "level": log_level,
            "retention_days": retention_days,
            "rotate_max_mb": rotate_max_mb,
        },
        "notifications": {
            "telegram_bot_token_env_var": "TELEGRAM_BOT_TOKEN",
            "telegram_chat_id": "",
            "critical_events": [],
        },
        "shutdown": {
            "mode": shutdown_mode,
            "leave_orders_on_exchange": True,
        },
        "execution": {
            "lifecycle_policy": lifecycle,
            "time_bound_default_seconds": 30,
        },
        "data": {
            "base_bar_interval": "5 mins",
            "aggregation_targets": [],
        },
    }


@given(config_dict=_valid_config_dicts())
@settings(max_examples=100)
def test_property_1_config_round_trip_preserves_data(config_dict: dict) -> None:
    """For any valid config dict, YAML round-trip via load_and_validate_config()
    produces a SystemConfig whose field values match the original input.

    Feature: core-configuration-logging, Property 1: Configuration round-trip preserves data
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        config_path = Path(tmp_dir) / "config.yaml"
        config_path.write_text(yaml.dump(config_dict, default_flow_style=False), encoding="utf-8")

        result = load_and_validate_config(config_path)

        # Verify key fields match input
        assert result.ibkr.port == config_dict["ibkr"]["port"]
        assert result.ibkr.trading_mode == config_dict["ibkr"]["trading_mode"]
        assert result.logging.level == config_dict["logging"]["level"].upper()
        assert result.logging.retention_days == config_dict["logging"]["retention_days"]
        assert result.logging.rotate_max_mb == config_dict["logging"]["rotate_max_mb"]
        assert result.execution.lifecycle_policy == config_dict["execution"]["lifecycle_policy"]
        assert result.shutdown.mode == config_dict["shutdown"]["mode"]
        assert result.risk.reconciliation_policy == config_dict["risk"]["reconciliation_policy"]
        assert result.risk.drawdown_reference == config_dict["risk"]["drawdown_reference"]
        assert result.risk.daily_drawdown_reference == config_dict["risk"]["daily_drawdown_reference"]
        assert math.isclose(
            result.risk.kill_switch_max_drawdown_pct,
            config_dict["risk"]["kill_switch_max_drawdown_pct"],
            rel_tol=1e-9,
        )


# ─── Property 2: Invalid configurations are always rejected ──────────────────


# Strategies that produce at least one invalid field per config dict
_invalid_port_configs = st.integers(max_value=0).map(lambda p: {"ibkr": {"port": p, "trading_mode": "paper"}})
_invalid_trading_mode_configs = (
    st.text(min_size=1, max_size=10)
    .filter(lambda s: s not in ("live", "paper"))
    .map(lambda m: {"ibkr": {"port": 7497, "trading_mode": m}})
)
_invalid_log_level_configs = (
    st.text(min_size=1, max_size=10)
    .filter(lambda s: s.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR"))
    .map(lambda lvl: {"logging": {"level": lvl}})
)
_invalid_weights_configs = st.just({"capital": {"strategy_weights": {"a": 0.6, "b": 0.5}}})
_invalid_lifecycle_configs = (
    st.text(min_size=1, max_size=10)
    .filter(lambda s: s not in ("market_close", "indefinite", "time_bound"))
    .map(lambda lc: {"execution": {"lifecycle_policy": lc}})
)

_any_invalid_config = st.one_of(
    _invalid_port_configs,
    _invalid_trading_mode_configs,
    _invalid_log_level_configs,
    _invalid_weights_configs,
    _invalid_lifecycle_configs,
)


@given(invalid_overrides=_any_invalid_config)
@settings(max_examples=100)
def test_property_2_invalid_configs_always_rejected(invalid_overrides: dict) -> None:
    """For any config dict with at least one invalid field, load_and_validate_config()
    triggers sys.exit(1).

    Feature: core-configuration-logging, Property 2: Invalid configurations are always rejected
    """

    # Start with a valid base config and merge the invalid overrides
    base = {
        "ibkr": {"port": 7497, "trading_mode": "paper"},
        "storage": {},
        "risk": {},
        "capital": {},
        "backtest": {},
        "llm": {},
        "strategy": {},
        "drift": {},
        "logging": {"level": "INFO"},
        "notifications": {},
        "shutdown": {},
        "execution": {},
        "data": {},
    }
    # Merge overrides into base (shallow per-section)
    for key, value in invalid_overrides.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            base[key].update(value)
        else:
            base[key] = value

    with tempfile.TemporaryDirectory() as tmp_dir:
        config_path = Path(tmp_dir) / "config.yaml"
        config_path.write_text(yaml.dump(base, default_flow_style=False), encoding="utf-8")

        with pytest.raises(SystemExit) as exc_info:
            load_and_validate_config(config_path)
        assert exc_info.value.code == 1


# ─── Property 3: Frozen configuration prevents mutation ──────────────────────


@given(config_dict=_valid_config_dicts())
@settings(max_examples=50)
def test_property_3_frozen_config_prevents_mutation(config_dict: dict) -> None:
    """For any validated SystemConfig instance, attribute assignment raises
    ValidationError on root and all nested sub-models.

    Feature: core-configuration-logging, Property 3: Frozen configuration prevents mutation
    """
    from pydantic import ValidationError

    with tempfile.TemporaryDirectory() as tmp_dir:
        config_path = Path(tmp_dir) / "config.yaml"
        config_path.write_text(yaml.dump(config_dict, default_flow_style=False), encoding="utf-8")

        config = load_and_validate_config(config_path)

        # Root model is frozen
        with pytest.raises(ValidationError):
            config.ibkr = None  # type: ignore[assignment]

        # Nested sub-models are frozen
        with pytest.raises(ValidationError):
            config.ibkr.port = 9999  # type: ignore[misc]

        with pytest.raises(ValidationError):
            config.risk.kill_switch_max_drawdown_pct = 99.0  # type: ignore[misc]

        with pytest.raises(ValidationError):
            config.logging.level = "DEBUG"  # type: ignore[misc]

        with pytest.raises(ValidationError):
            config.execution.lifecycle_policy = "indefinite"  # type: ignore[misc]

        with pytest.raises(ValidationError):
            config.shutdown.mode = "pause"  # type: ignore[misc]


# ─── Property 4: Environment variable placeholder resolution ─────────────────


# Strategy: valid environment variable names (alphanumeric + underscore, starting with letter)
_env_var_names = st.from_regex(r"[A-Z][A-Z0-9_]{2,15}", fullmatch=True)

# Strategy: arbitrary non-empty string values for env vars
_env_var_values = st.text(
    alphabet=st.characters(whitelist_categories=("L", "N", "P", "S"), blacklist_characters="${}"),
    min_size=1,
    max_size=50,
)


@given(var_name=_env_var_names, var_value=_env_var_values)
@settings(max_examples=100)
def test_property_4_env_var_resolution_simple_string(var_name: str, var_value: str) -> None:
    """For any string containing ${VAR_NAME} where the var is defined,
    _resolve_env_vars() replaces the placeholder with the variable's value.

    Feature: core-configuration-logging, Property 4: Environment variable placeholder resolution
    """
    import os

    from src.core.config import _resolve_env_vars

    os.environ[var_name] = var_value
    try:
        input_str = f"prefix/${{{var_name}}}/suffix"
        result = _resolve_env_vars(input_str)
        assert result == f"prefix/{var_value}/suffix"
        assert f"${{{var_name}}}" not in result
    finally:
        os.environ.pop(var_name, None)


@given(var_name=_env_var_names, var_value=_env_var_values)
@settings(max_examples=100)
def test_property_4_env_var_resolution_nested_dict(var_name: str, var_value: str) -> None:
    """For nested dicts containing ${VAR_NAME} placeholders, recursive resolution
    produces correct values at all nesting levels.

    Feature: core-configuration-logging, Property 4: Environment variable placeholder resolution
    """
    import os

    from src.core.config import _resolve_env_vars

    os.environ[var_name] = var_value
    try:
        input_obj = {
            "level1": {
                "level2": f"${{{var_name}}}",
                "static": "unchanged",
            },
            "top": f"before-${{{var_name}}}-after",
        }
        result = _resolve_env_vars(input_obj)
        assert result["level1"]["level2"] == var_value
        assert result["level1"]["static"] == "unchanged"
        assert result["top"] == f"before-{var_value}-after"
        assert f"${{{var_name}}}" not in str(result)
    finally:
        os.environ.pop(var_name, None)


@given(var_name=_env_var_names, var_value=_env_var_values)
@settings(max_examples=100)
def test_property_4_env_var_resolution_list(var_name: str, var_value: str) -> None:
    """For lists containing ${VAR_NAME} placeholders, recursive resolution
    produces correct values for each list item.

    Feature: core-configuration-logging, Property 4: Environment variable placeholder resolution
    """
    import os

    from src.core.config import _resolve_env_vars

    os.environ[var_name] = var_value
    try:
        input_obj = [f"${{{var_name}}}", "static", f"mixed-${{{var_name}}}"]
        result = _resolve_env_vars(input_obj)
        assert result[0] == var_value
        assert result[1] == "static"
        assert result[2] == f"mixed-{var_value}"
    finally:
        os.environ.pop(var_name, None)


@given(var_name=_env_var_names)
@settings(max_examples=50)
def test_property_4_undefined_env_var_raises(var_name: str) -> None:
    """For any ${VAR_NAME} where the var is NOT defined, _resolve_env_vars()
    raises ConfigurationError (fail-fast, never silent).

    Feature: core-configuration-logging, Property 4: Environment variable placeholder resolution
    """
    import os

    from src.core.config import _resolve_env_vars
    from src.core.errors import ConfigurationError

    os.environ.pop(var_name, None)
    with pytest.raises(ConfigurationError, match=var_name):
        _resolve_env_vars(f"${{{var_name}}}")


# ─── Property 7: to_execution_decimal conversion correctness ─────────────────


# Strategy: finite, non-NaN, non-infinite floats
_finite_floats = st.floats(allow_nan=False, allow_infinity=False)

# Strategy: valid quantize specifiers (decimal strings like "0.01", "1", "0.001")
_valid_quantize_specs = st.sampled_from(["1", "0.1", "0.01", "0.001", "0.0001", "10", "100"])


@given(value=_finite_floats)
@settings(max_examples=500)
def test_property_7_conversion_equals_decimal_str(value: float) -> None:
    """For any finite float, to_execution_decimal(v) == Decimal(str(v)).

    Exception: -0.0 is normalized to Decimal("0").
    """
    import math

    result = to_execution_decimal(value)

    # -0.0 normalization special case
    if value == 0.0 and math.copysign(1.0, value) < 0:
        assert result == Decimal("0")
    else:
        assert result == Decimal(str(value))


@given(value=_finite_floats, quantize_spec=_valid_quantize_specs)
@settings(max_examples=500)
def test_property_7_quantize_produces_correct_places(value: float, quantize_spec: str) -> None:
    """For any finite float and valid quantize spec, result has correct decimal places.

    The quantized result must equal Decimal(str(value)).quantize(spec, ROUND_HALF_UP).
    """
    from decimal import ROUND_HALF_UP

    # Skip values that would overflow when quantized to large specs
    # (e.g., 1e308 quantized to "1" could exceed Decimal precision limits)
    try:
        expected = Decimal(str(value)).quantize(Decimal(quantize_spec), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        assume(False)
        return

    result = to_execution_decimal(value, quantize=quantize_spec)
    assert result == expected


@given(value=st.floats(allow_nan=False, allow_infinity=False, min_value=-1e15, max_value=1e15))
@settings(max_examples=300)
def test_property_7_result_is_decimal_type(value: float) -> None:
    """For any finite float, the return type is always decimal.Decimal."""
    result = to_execution_decimal(value)
    assert isinstance(result, Decimal)


@given(
    value=st.sampled_from([np.float64, np.float32]).flatmap(
        lambda dt: st.floats(
            allow_nan=False, allow_infinity=False, min_value=-1e6, max_value=1e6, allow_subnormal=False
        ).map(dt)
    )
)
@settings(max_examples=300)
def test_property_7_numpy_scalars_convert_identically(value: np.floating) -> None:
    """For any numpy floating scalar, conversion matches float(value) path."""
    import math

    float_val = float(value)

    # Skip if float conversion introduces NaN/Inf (shouldn't happen but guard)
    assume(not math.isnan(float_val))
    assume(not math.isinf(float_val))

    result = to_execution_decimal(value)
    expected = to_execution_decimal(float_val)
    assert result == expected


# ─── Property 5: StructuredJSONFormatter produces valid JSON with all required fields ────


# Strategy: arbitrary log messages (printable strings, no control chars that break JSON)
_log_messages = st.text(
    alphabet=st.characters(whitelist_categories=("L", "N", "P", "S", "Z"), blacklist_characters="\x00"),
    min_size=0,
    max_size=200,
)

# Strategy: valid Python log levels
_log_levels = st.sampled_from([logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL])

# Strategy: module names (simple identifiers)
_module_names = st.from_regex(r"[a-z][a-z0-9_]{1,20}", fullmatch=True)

# Strategy: optional domain tags (either None or a valid domain string)
_domain_tags = st.one_of(
    st.none(),
    st.sampled_from(["[SYSTEM.CORE]", "[SYSTEM.DATA]", "[STRATEGY.EXEC]", "[ORDER.MGMT]"]),
)


@given(message=_log_messages, level=_log_levels, module_name=_module_names, domain=_domain_tags)
@settings(max_examples=200)
def test_property_5_formatter_produces_valid_json_with_required_fields(
    message: str, level: int, module_name: str, domain: str | None
) -> None:
    """For any log record with arbitrary message, level, module, and optional domain,
    StructuredJSONFormatter.format() output is valid JSON containing exactly the
    required keys: timestamp, level, domain, module, function, line, message.
    When no domain extra is provided, domain defaults to '[SYSTEM.CORE]'.

    Feature: core-configuration-logging, Property 5: StructuredJSONFormatter produces valid JSON
    """
    import json

    from src.core.logging import StructuredJSONFormatter

    formatter = StructuredJSONFormatter()

    # Build a LogRecord with the generated parameters
    record = logging.LogRecord(
        name=f"test.{module_name}",
        level=level,
        pathname=f"{module_name}.py",
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )
    if domain is not None:
        record.domain = domain  # type: ignore[attr-defined]

    output = formatter.format(record)

    # Must be valid JSON
    parsed = json.loads(output)
    assert isinstance(parsed, dict)

    # Must contain all required keys
    required_keys = {"timestamp", "level", "domain", "module", "function", "line", "message"}
    assert required_keys.issubset(parsed.keys())

    # Domain defaults to "[SYSTEM.CORE]" when not provided
    if domain is None:
        assert parsed["domain"] == "[SYSTEM.CORE]"
    else:
        assert parsed["domain"] == domain

    # Level matches the record's level name
    assert parsed["level"] == logging.getLevelName(level)

    # Message matches input (after getMessage() formatting)
    assert parsed["message"] == message

    # Line is an integer
    assert isinstance(parsed["line"], int)

    # Timestamp contains UTC indicator
    assert "+00:00" in parsed["timestamp"]

    # No exception field when exc_info is None
    assert "exception" not in parsed


# ─── Property 6: IBKRError rejects invalid severity and formats correctly ────


# Strategy: strings that are NOT valid severities
_invalid_severities = st.text(min_size=1, max_size=30).filter(
    lambda s: s not in ("fatal", "transient", "informational")
)

# Strategy: valid severities (from errors.py _VALID_SEVERITIES frozenset)
_valid_severities_st = st.sampled_from(["fatal", "transient", "informational"])

# Strategy: arbitrary error codes (any integer)
_error_codes = st.integers(min_value=-10000, max_value=99999)

# Strategy: arbitrary error messages (printable text)
_error_messages = st.text(
    alphabet=st.characters(whitelist_categories=("L", "N", "P", "S", "Z")),
    min_size=1,
    max_size=100,
)


@given(invalid_severity=_invalid_severities)
@settings(max_examples=200)
def test_property_6_invalid_severity_raises_value_error(invalid_severity: str) -> None:
    """For any string not in {"fatal", "transient", "informational"},
    instantiating IBKRError with that severity raises ValueError.

    Feature: core-configuration-logging, Property 6: IBKRError rejects invalid severity
    """
    from src.core.errors import IBKRError

    with pytest.raises(ValueError, match="Invalid severity"):
        IBKRError(error_code=100, severity=invalid_severity, message="test")


@given(error_code=_error_codes, severity=_valid_severities_st, message=_error_messages)
@settings(max_examples=200)
def test_property_6_valid_ibkr_error_formats_correctly(error_code: int, severity: str, message: str) -> None:
    """For any valid (error_code, severity, message) tuple where severity is in
    the valid set, str(IBKRError(...)) equals "[{error_code}] ({severity}) {message}".

    Feature: core-configuration-logging, Property 6: IBKRError formats correctly
    """
    from src.core.errors import IBKRError

    err = IBKRError(error_code=error_code, severity=severity, message=message)

    # Verify __str__ format matches specification
    expected_str = f"[{error_code}] ({severity}) {message}"
    assert str(err) == expected_str

    # Verify attributes are stored correctly
    assert err.error_code == error_code
    assert err.severity == severity
    assert err.message == message
