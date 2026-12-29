# Implementation Plan: BaseUniverseStrategy Interface & Universe Backtest Adapter (Feature 8.1)

## Overview

Leaf-first implementation delivering the `BaseUniverseStrategy` abstract base class, the `PortfolioTarget` output model, the standalone `UniverseBacktestAdapter` portfolio simulator, and the `TurnoverEvaluator` for the existing evaluation pipeline. Layer 0 adds the `PortfolioTarget` and `PortfolioTargetDict` models to `src/strategy/models.py` and extends `BacktestConfig` with universe-specific fields (`universe_computation_timeout_sec`, `rebalance_fixed_cost_usd`, `max_annualized_turnover` evaluator threshold). Layer 1 creates `src/strategy/base_universe.py` with the `BaseUniverseStrategy` ABC (constructor validation, abstract properties/methods), the `load_universe()` file loader, and fixes the stale `FORBIDDEN_IMPORT_PREFIXES` tuple in `validation_gate.py`. Layer 2 extends the validation gate to discover, validate, and verify determinism of universe strategies — branching by strategy type for property checks, method signatures, and class discovery. Layer 3 builds the `UniverseBacktestAdapter` simulation engine in `src/backtest/universe_adapter.py` with next-open fill convention, drifted-weight turnover computation, daily mark-to-market equity tracking, IS/OOS temporal split, measure-and-warn timeout, and the 50% exception abort guard — plus the `TurnoverEvaluator` and its `EVALUATOR_REGISTRY` + `EvaluationPipeline` integration. Layer 4 wires the Strategy Registry `strategy_type` column (DDL update + idempotent migration), the CLI `universe-backtest` subcommand, and package `__init__.py` exports. Property-based tests (Hypothesis) validate all 13 correctness properties from the design document — one property test per property.

## Tasks

- [x] 1. Layer 0 — Leaf data models and config extensions (zero internal dependencies)
  - [x] 1.1 Add `PortfolioTarget` and `PortfolioTargetDict` to `src/strategy/models.py`
    - Add `PortfolioTarget(BaseModel)` with `model_config = {"strict": True, "frozen": True}`, three fields: `positions: dict[str, float]`, `confidence: float = Field(ge=0.0, le=1.0)`, `metadata: dict[str, object]`
    - Add `@model_validator(mode="after")` named `_validate_positions` enforcing: max 500 entries, all keys non-empty strings, all weight values are `float` (strict mode), all weights non-negative + finite (use `math.isnan`/`math.isinf`), sum of weights ≤ 1.0 with `1e-9` epsilon tolerance for float rounding
    - Accept empty `positions` dict as valid (go-to-cash signal — weight sum = 0.0)
    - Add `PortfolioTargetDict(TypedDict, total=False)` as the static-typing companion with fields: `positions: dict[str, float]`, `confidence: float`, `metadata: dict[str, object]` — mirrors `SignalDict` pattern per Track B B-009
    - Add `import math` at module top and `from typing import TypedDict` if not already imported
    - Update `__all__` to include `"PortfolioTarget"` and `"PortfolioTargetDict"` (maintain alphabetical order)
    - _Requirements: Req 2.1, 2.2, 2.3, 2.4_
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4
    - **Files Modified**: `src/strategy/models.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/strategy/models.py`
    - **Estimated Complexity**: Medium

  - [x] 1.2 Add universe-specific fields to `BacktestConfig` in `src/core/config.py`
    - Add `universe_computation_timeout_sec: int | None = Field(default=120, ge=1)` to `BacktestConfig` — `None` disables timeout, `ge=1` enforces minimum when set, validated at startup by Pydantic
    - Add `rebalance_fixed_cost_usd: float = Field(default=0.0, ge=0.0)` to `BacktestConfig`
    - Add `"max_annualized_turnover": 12.0` to the `evaluator_thresholds` default dict in `BacktestConfig` alongside the existing `sharpe_degradation_limit` and `max_drawdown_ratio_limit` entries
    - _Requirements: Req 9.6, 10.1_
    - **Requirement Trace**: Req 9.6, 10.1
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Low

  - [x] 1.3 Create empty test modules for Feature 8.1
    - Create `tests/unit/strategy/test_models_portfolio.py` with module docstring: `"""Unit and property tests for PortfolioTarget and PortfolioTargetDict (Feature 8.1)."""`
    - Create `tests/unit/strategy/test_base_universe.py` with module docstring: `"""Unit and property tests for BaseUniverseStrategy ABC and load_universe() (Feature 8.1)."""`
    - Create `tests/unit/strategy/test_validation_gate_universe.py` with module docstring: `"""Unit and property tests for validation gate universe strategy extensions (Feature 8.1)."""`
    - Create `tests/unit/backtest/test_universe_adapter.py` with module docstring: `"""Unit and property tests for UniverseBacktestAdapter and UniverseBacktestResult (Feature 8.1)."""`
    - Create `tests/unit/backtest/test_evaluation_turnover.py` with module docstring: `"""Unit and property tests for TurnoverEvaluator (Feature 8.1)."""`
    - Create `tests/unit/backtest/test_registry_migration.py` with module docstring: `"""Unit and property tests for strategy_type column migration (Feature 8.1)."""`
    - Create `tests/unit/cli/test_cmd_universe_backtest.py` with module docstring: `"""Unit tests for the universe-backtest CLI subcommand (Feature 8.1)."""`
    - _Requirements: N/A (test infrastructure)_
    - **Requirement Trace**: N/A (test infrastructure)
    - **Files Modified**: 7 new test files under `tests/unit/`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `python -c "import tests.unit.strategy.test_models_portfolio; import tests.unit.strategy.test_base_universe; import tests.unit.backtest.test_universe_adapter"`
    - **Estimated Complexity**: Low

  - [x]* 1.4 Write property test for PortfolioTarget round-trip serialization (Property 1)
    - **Property 1: PortfolioTarget Round-Trip Serialization** — for any valid `PortfolioTarget` instance (non-negative finite weights summing to ≤ 1.0, confidence in [0,1], non-empty string keys), calling `model_dump()` and then `PortfolioTarget.model_validate()` on the resulting dict shall produce an equivalent object with identical field values
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 1: PortfolioTarget round-trip serialization`
    - Use Hypothesis strategies to generate valid positions dicts (1-20 symbols with non-negative float weights summing ≤ 1.0), confidence floats in [0.0, 1.0], and arbitrary metadata dicts
    - **Validates: Requirements 2.1, 2.2, 2.3**
    - **Requirement Trace**: Req 2.1, 2.2, 2.3
    - **Files Modified**: `tests/unit/strategy/test_models_portfolio.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_models_portfolio.py -v -k "property_1_"`
    - **Estimated Complexity**: Medium

  - [x]* 1.5 Write property test for PortfolioTarget weight constraint invariants (Property 2)
    - **Property 2: PortfolioTarget Weight Constraint Invariants** — for any `PortfolioTarget` that passes validation, all position weight values shall be non-negative and finite, all keys non-empty, sum ≤ 1.0, entries ≤ 500. Conversely, for any positions dict where any weight is negative, NaN, Inf, or where the sum exceeds 1.0, validation shall raise `ValidationError`
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 2: PortfolioTarget weight constraint invariants`
    - Test both valid (non-negative, finite, sum ≤ 1.0) and invalid (negative weight, NaN weight, Inf weight, sum > 1.0, empty-string key, >500 entries) cases
    - **Validates: Requirements 2.3**
    - **Requirement Trace**: Req 2.3
    - **Files Modified**: `tests/unit/strategy/test_models_portfolio.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_models_portfolio.py -v -k "property_2_"`
    - **Estimated Complexity**: Medium

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/strategy/models.py src/core/config.py` (zero violations) and `python -c "import tests.unit.strategy.test_models_portfolio; import tests.unit.strategy.test_base_universe; import tests.unit.backtest.test_universe_adapter; import tests.unit.backtest.test_evaluation_turnover"`.

- [x] 3. Layer 1 — BaseUniverseStrategy ABC, universe file loading, and import prefix fix
  - [x] 3.1 Create `src/strategy/base_universe.py` with `BaseUniverseStrategy` ABC
    - Create the module with `from __future__ import annotations`, stdlib imports (`abc`, `re`, `typing`), and `TYPE_CHECKING`-guarded import of `PortfolioTarget` and `PortfolioTargetDict` from `src.strategy.models`
    - Import `NAME_MAX_LENGTH` and `NAME_PATTERN` from `src.strategy.base` — reuse existing constants, no duplication
    - Define `RebalanceFrequencyLiteral = Literal["daily", "weekly", "monthly"]`
    - Define `VALID_REBALANCE_FREQUENCIES: frozenset[str] = frozenset({"daily", "weekly", "monthly"})`
    - Define `MAX_UNIVERSE_SIZE: int = 500`
    - Implement `BaseUniverseStrategy(abc.ABC)` with `__init__(self, parameters: dict[str, float] | None = None)` storing a defensive copy into `self._parameters` (empty dict when `None`)
    - In `__init__`, validate `universe_symbols` after assignment: must be a `list`, length 1–500 inclusive, each element a non-empty `str`, no duplicates — raise `ValueError` with specific message per violation
    - Add read-only `@property parameters` returning a defensive copy (`dict(self._parameters)`)
    - Add `@property @abc.abstractmethod` declarations for: `name -> str`, `universe_symbols -> list[str]`, `rebalance_frequency -> RebalanceFrequencyLiteral`, `min_warmup_bars -> int`
    - Add `@abc.abstractmethod` declarations for: `generate_portfolio(universe_data: dict[str, pd.DataFrame]) -> PortfolioTarget | PortfolioTargetDict`, `on_fill(fill_event: dict[str, object]) -> None`
    - Populate `__all__` with `"BaseUniverseStrategy"`, `"MAX_UNIVERSE_SIZE"`, `"RebalanceFrequencyLiteral"`, `"VALID_REBALANCE_FREQUENCIES"`, `"load_universe"`
    - _Requirements: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7_
    - **Requirement Trace**: Req 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7
    - **Files Modified**: `src/strategy/base_universe.py` (new)
    - **Dependencies**: Task 1.1 must be complete (for PortfolioTarget TYPE_CHECKING import)
    - **Testing Criteria**: `ruff check src/strategy/base_universe.py`
    - **Estimated Complexity**: Medium

  - [x] 3.2 Add `load_universe()` function to `src/strategy/base_universe.py`
    - Implement `load_universe(path: Path) -> list[str]` as a module-level function
    - Accept `.yaml`/`.yml` files via `yaml.safe_load()` and `.json` files via `json.loads()` — determine format by file extension
    - Raise `FileNotFoundError` if path does not exist
    - Raise `ValueError` if: parsed content is not a `dict` (log actual type in message), missing `symbols` key, `symbols` is not a list, list length outside 1–500, any symbol is not a `str` or is empty or has leading/trailing whitespace or exceeds 20 characters, duplicates present, unrecognized keys beyond `symbols` and `name`, `name` key present but not a non-empty string or exceeds 64 characters
    - Never use `yaml.load()` — only `yaml.safe_load()` for security
    - No file size limit — the 500-symbol count constraint is the sole structural limit
    - Add `import json`, `import yaml`, `from pathlib import Path` to module imports
    - _Requirements: Req 3.1, 3.2, 3.3, 3.4, 3.6, 3.7, NFR-4.1_
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 3.6, 3.7
    - **Files Modified**: `src/strategy/base_universe.py`
    - **Dependencies**: Task 3.1 must be complete (same module)
    - **Testing Criteria**: `ruff check src/strategy/base_universe.py`
    - **Estimated Complexity**: Medium

  - [x] 3.3 Fix `FORBIDDEN_IMPORT_PREFIXES` in `src/strategy/validation_gate.py` (S-1)
    - Change `FORBIDDEN_IMPORT_PREFIXES: tuple[str, ...] = ("src.live", "src.backtest")` to `FORBIDDEN_IMPORT_PREFIXES: tuple[str, ...] = ("src.gateway", "src.execution", "src.backtest")` reflecting the Track C C-01 package split
    - Increment the `_DENYLIST_VERSION` integer (line ~149) by 1 since the banned-pattern frozensets have changed
    - Update the docstring for `FORBIDDEN_IMPORT_PREFIXES` to reference the three banned packages
    - _Requirements: Req 8.7_
    - **Requirement Trace**: Req 8.7
    - **Files Modified**: `src/strategy/validation_gate.py`
    - **Dependencies**: None (standalone fix)
    - **Testing Criteria**: `ruff check src/strategy/validation_gate.py`
    - Additionally, add a unit test in `tests/unit/strategy/test_validation_gate_universe.py` that asserts `FORBIDDEN_IMPORT_PREFIXES == ("src.gateway", "src.execution", "src.backtest")` and `_DENYLIST_VERSION >= 2` to prevent regression of the S-1 fix
    - **Estimated Complexity**: Low

  - [x]* 3.4 Write property test for constructor defensive copy (Property 4)
    - **Property 4: Constructor Defensive Copy** — for any dict passed as `parameters` to `BaseUniverseStrategy.__init__()`, the `parameters` property shall return an equal dict, but mutating the returned dict shall not affect the internal state — a subsequent call to `parameters` shall return the original values unchanged
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 4: Constructor defensive copy`
    - Use a concrete stub subclass implementing all abstract methods for instantiation
    - Generate random `dict[str, float]` parameters via Hypothesis, mutate the returned dict, assert internal state unchanged
    - **Validates: Requirements 1.5**
    - **Requirement Trace**: Req 1.5
    - **Files Modified**: `tests/unit/strategy/test_base_universe.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_base_universe.py -v -k "property_4_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.5 Write property test for universe symbols validation (Property 5)
    - **Property 5: Universe Symbols Validation** — for any list of symbols that violates the constraints (length 0 or > 500, contains empty strings, contains duplicates), instantiating a `BaseUniverseStrategy` concrete subclass shall raise `ValueError`. For any list of 1–500 unique non-empty strings, instantiation shall succeed
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 5: Universe symbols validation`
    - Generate both valid and invalid symbol lists via Hypothesis (empty list, >500, with duplicates, with empty strings, valid lists of 1–500 unique non-empty strings)
    - **Validates: Requirements 1.7**
    - **Requirement Trace**: Req 1.7
    - **Files Modified**: `tests/unit/strategy/test_base_universe.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_base_universe.py -v -k "property_5_"`
    - **Estimated Complexity**: Medium

  - [x]* 3.6 Write property test for universe file validation round-trip (Property 3)
    - **Property 3: Universe File Validation Round-Trip** — for any valid universe definition content (a dict with `symbols` key containing 1–500 unique non-empty strings of max 20 chars with no leading/trailing whitespace, and optional `name` key of 1–64 chars), writing to a YAML file and calling `load_universe()` shall return the exact symbol list. For any invalid content, `load_universe()` shall raise `ValueError`
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 3: Universe file validation round-trip`
    - Use `tmp_path` fixture and Hypothesis to generate valid/invalid universe content dicts, write to YAML via `yaml.dump()`, call `load_universe()`, assert symbol list identity or `ValueError`
    - **Validates: Requirements 3.2, 3.3, 3.7**
    - **Requirement Trace**: Req 3.2, 3.3, 3.7
    - **Files Modified**: `tests/unit/strategy/test_base_universe.py`
    - **Dependencies**: Task 3.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_base_universe.py -v -k "property_3_"`
    - **Estimated Complexity**: Medium

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/strategy/base_universe.py src/strategy/validation_gate.py` (zero violations) and `pytest tests/unit/strategy/test_base_universe.py tests/unit/strategy/test_models_portfolio.py -v` (all pass).

- [x] 5. Layer 2 — Validation gate extensions and determinism verification
  - [x] 5.1 Extend `validate_strategy()` for `BaseUniverseStrategy` in `src/strategy/validation_gate.py`
    - Add import: `from src.strategy.base_universe import BaseUniverseStrategy, VALID_REBALANCE_FREQUENCIES`
    - Gate 1 (inheritance check): accept either `issubclass(strategy_class, BaseStrategy)` or `issubclass(strategy_class, BaseUniverseStrategy)` — reject classes inheriting from neither
    - Gate 3 (property checks): detect `is_universe = issubclass(strategy_class, BaseUniverseStrategy)` and branch — for universe strategies, call a new `_validate_universe_properties()` helper; for single-symbol strategies, call the existing `_validate_properties()`
    - Implement `_validate_universe_properties(instance, class_name) -> list[Violation]` checking: `name` (str, 1–64 chars, matching `NAME_PATTERN`), `universe_symbols` (list of 1–500 non-empty strings), `rebalance_frequency` (one of `VALID_REBALANCE_FREQUENCIES`), `min_warmup_bars` (int >= 1, not bool)
    - Gate 4 (method signature): for universe strategies, verify `generate_portfolio` method signature with `universe_data` parameter instead of verifying `generate_signals`; `on_fill` check is identical for both types
    - _Requirements: Req 8.1, 8.2, 8.4, 8.6_
    - **Requirement Trace**: Req 8.1, 8.2, 8.4, 8.6
    - **Files Modified**: `src/strategy/validation_gate.py`
    - **Dependencies**: Task 3.1 must be complete (imports BaseUniverseStrategy)
    - **Testing Criteria**: `ruff check src/strategy/validation_gate.py`
    - **Estimated Complexity**: High

  - [x] 5.2 Extend `validate_strategy_module()` and `load_strategy_class()` in `src/strategy/validation_gate.py`
    - Update `load_strategy_class()`: scan module namespace for subclasses of both `BaseStrategy` and `BaseUniverseStrategy`, returning the first qualifying subclass found in module definition order; raise `TypeError` if neither base class is found
    - Update Gate 5 (class discovery) in `validate_strategy_module()`: use the same dual-base scan as `load_strategy_class()` to find universe strategy classes alongside single-symbol strategies
    - Gate 6 (delegate to `validate_strategy()`): no change needed — `validate_strategy()` already handles both types after Task 5.1
    - _Requirements: Req 8.1, 8.5_
    - **Requirement Trace**: Req 8.1, 8.5
    - **Files Modified**: `src/strategy/validation_gate.py`
    - **Dependencies**: Task 5.1 must be complete (same module, builds on universe branching)
    - **Testing Criteria**: `ruff check src/strategy/validation_gate.py`
    - **Estimated Complexity**: Medium

  - [x] 5.3 Add `verify_universe_strategy_determinism()` to `src/strategy/validation_gate.py`
    - Implement `verify_universe_strategy_determinism(strategy_class: type, synthetic_universe_data: dict[str, pd.DataFrame] | None = None, iterations: int = 3) -> bool`
    - Clamp `iterations` to minimum 2
    - If `synthetic_universe_data` is `None`, generate synthetic DataFrames for 5 symbols (`SYN_A` through `SYN_E`) with 100 bars each using the existing `_generate_synthetic_ohlcv()` with a fixed random seed
    - Call `generate_portfolio()` N times, deep-copying `universe_data` before each call to prevent cross-iteration mutation
    - Serialize each `PortfolioTarget` result via `model_dump()` + `json.dumps(result, sort_keys=True, default=str)`
    - Compare all serialized outputs against the first; return `True` only if byte-identical
    - On instantiation failure, exception during `generate_portfolio()`, or non-serializable output: return `False` and log `[STRATEGY.EXEC] ERROR` with class name, exception type, and iteration index
    - Export via `__all__`
    - _Requirements: Req 7.1, 7.2, 7.3_
    - **Requirement Trace**: Req 7.1, 7.2, 7.3
    - **Files Modified**: `src/strategy/validation_gate.py`
    - **Dependencies**: Task 5.2 must be complete (same module)
    - **Testing Criteria**: `ruff check src/strategy/validation_gate.py`
    - **Estimated Complexity**: Medium

  - [x]* 5.4 Write property test for determinism verification (Property 11)
    - **Property 11: Determinism Verification Detects Non-Deterministic Strategies** — for any concrete `BaseUniverseStrategy` subclass whose `generate_portfolio()` returns identical output for identical input, `verify_universe_strategy_determinism()` shall return True. For any subclass whose output varies across calls, the function shall return False
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 11: Determinism verification detects non-deterministic strategies`
    - Provide both a deterministic stub (returns fixed PortfolioTarget) and a non-deterministic stub (uses `random.random()` without seed); assert the function correctly classifies each
    - **Validates: Requirements 1.3, 7.2**
    - **Requirement Trace**: Req 1.3, 7.2
    - **Files Modified**: `tests/unit/strategy/test_validation_gate_universe.py`
    - **Dependencies**: Task 5.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/strategy/test_validation_gate_universe.py -v -k "property_11_"`
    - **Estimated Complexity**: Medium

- [x] 6. Verify Layer 2
  - Ensure all checks pass: `ruff check src/strategy/validation_gate.py` (zero violations) and `pytest tests/unit/strategy/test_validation_gate_universe.py tests/unit/strategy/test_base_universe.py -v` (all pass).

- [x] 7. Layer 3 — UniverseBacktestAdapter, result model, and TurnoverEvaluator
  - [x] 7.1 Create `UniverseBacktestResult` model in `src/backtest/universe_adapter.py`
    - Create the module with `from __future__ import annotations`, stdlib imports (`datetime`, `json`, `logging`, `math`, `time`, `pathlib.Path`), and `TYPE_CHECKING`-guarded imports for `BaseUniverseStrategy`, `PortfolioTarget`, `ParquetStore`, `MetricsCalculator`, `SystemConfig`
    - Define `logger = logging.getLogger(__name__)` and `_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}`
    - Implement `UniverseBacktestResult(BaseModel)` with `model_config = {"frozen": True}` containing all fields from the design: `strategy_name` (pattern `^[a-z][a-z0-9_]*$`, 1–64 chars), `universe_name` (1–64 chars), `rebalance_frequency` (str), `sec_type`, `bar_size`, `start_date` (ISO 8601), `end_date` (ISO 8601), `initial_capital` (float, gt=0), `is_metrics` (dict), `oos_metrics` (dict), `turnover_metrics` (dict), `equity_curve_is` (list[float], min_length=1), `equity_curve_oos` (list[float], min_length=1), `rebalance_dates` (list[str]), `per_rebalance_turnover` (list[float]), `holdings_per_rebalance` (list[int]), `symbols_traded` (int, ge=0), `source_hash` (str, min_length=1), `timeout_exceeded_rebalances` (int, ge=0, default=0)
    - Add `@model_validator(mode="after")` named `_validate_list_lengths` enforcing `len(rebalance_dates) == len(per_rebalance_turnover) == len(holdings_per_rebalance)`
    - Populate `__all__` with `"UniverseBacktestAdapter"`, `"UniverseBacktestResult"` (alphabetical)
    - _Requirements: Req 12.1, 12.2, 12.3, 12.4_
    - **Requirement Trace**: Req 12.1, 12.2, 12.3, 12.4
    - **Files Modified**: `src/backtest/universe_adapter.py` (new)
    - **Dependencies**: Task 1.1 must be complete (PortfolioTarget model reference)
    - **Testing Criteria**: `ruff check src/backtest/universe_adapter.py`
    - **Estimated Complexity**: Medium

  - [x] 7.2 Implement `UniverseBacktestAdapter` core simulation in `src/backtest/universe_adapter.py`
    - Add `import numpy as np`, `import pandas as pd`, `from datetime import date`, `from copy import deepcopy` to imports; add non-TYPE_CHECKING imports for `ParquetStore`, `MetricsCalculator`, `SystemConfig`, `BaseUniverseStrategy`, `PortfolioTarget`
    - Implement `UniverseBacktestAdapter.__init__(self, parquet_store, config, metrics_calculator=None)` with constructor injection per contracts.md §1
    - Implement `run(self, strategy, sec_type, start_date, end_date, initial_capital=100_000.0, universe_name="", rebalance_fixed_cost_usd=0.0) -> UniverseBacktestResult` containing the complete simulation:
    - **Data loading**: load daily OHLCV from `ParquetStore.read(symbol, sec_type, "1 day")` for each symbol in `strategy.universe_symbols`; exclude symbols with no data (log `[SYSTEM.DATA] WARNING`); abort with error result if ALL symbols missing (EC-1)
    - **Rebalance date computation**: compute trading day index from intersection of all loaded symbols' DatetimeIndexes filtered to `[start_date, end_date]`; compute rebalance dates by `strategy.rebalance_frequency`: daily=every trading day, weekly=every Monday (or next trading day if Monday is holiday), monthly=first trading day of each month; drop last rebalance if no `t+1` trading day exists (log WARNING); raise `ValueError` if fewer than 2 executable rebalance dates
    - **Core simulation loop**: for each rebalance date `t`: (a) build truncated `universe_data` (rows up to and including `t`, only symbols with ≥ `min_warmup_bars` rows), (b) measure `time.perf_counter()`, (c) call `generate_portfolio(deepcopy(universe_data_truncated))` — on exception: log ERROR, skip rebalance, increment exception counter, continue, (d) check timeout: if elapsed > `config.backtest.universe_computation_timeout_sec` and timeout is not None: log WARNING, increment `timeout_exceeded_rebalances` — **still use the result** (measure-and-warn, not abort), (e) validate via `PortfolioTarget.model_validate()` — on `ValidationError`: log ERROR, skip rebalance, increment exception counter, (f) filter out symbols not in `universe_symbols` (log WARNING per offending symbol), (g) log WARNING if `len(json.dumps(metadata)) > 1_048_576`
    - **Fill prices**: next-open convention — trades triggered at rebalance date `t` fill at open price of date `t+1` (no lookahead bias)
    - **Slippage**: BUY at `open * (1 + slippage_bps / 10000)`, SELL at `open * (1 - slippage_bps / 10000)` using `config.backtest.default_slippage_bps`
    - **Transaction costs**: per-trade costs from `config.backtest.transaction_costs` matching `sec_type`, computed on dollar value of each weight delta; plus `rebalance_fixed_cost_usd` per rebalance
    - **Weight-to-dollars**: `weight × portfolio_equity` at each rebalance; unallocated equity (`sum(weights) < 1.0`) tracked as uninvested cash
    - **Drifted weight turnover**: compute `old_weight` as each symbol's current market value / total equity (reflecting price drift since prior rebalance), then `turnover = sum(abs(new_weight - old_weight)) / 2`; at first rebalance, `old_weight = 0.0` for all symbols
    - **Daily mark-to-market**: track portfolio equity at every trading day using close prices between rebalances
    - **Annualized turnover**: `mean_turnover × factor` where factor is 252/52/12 for daily/weekly/monthly
    - **50% abort guard**: if exception count (excluding timeout-exceeded, only counting true exceptions + validation failures) > `floor(executed_rebalance_count * 0.5)` → abort, return error result with summary
    - **IS/OOS split**: `boundary = floor(n_rebalance_dates * (1 - config.backtest.oos_split_ratio))`; compute metrics separately via `MetricsCalculator.compute_all(bar_duration_minutes=390.0)` on IS and OOS equity curves; log WARNING if either period has < 3 rebalance dates
    - **Zero-volume handling**: use forward-filled close price as fill price when a symbol has zero volume on execution date (EC-9), log WARNING
    - **Result assembly**: build and return `UniverseBacktestResult` with all computed fields
    - Must NOT import from `src/gateway/` or `src/execution/`
    - _Requirements: Req 4.1–4.11, 5.1–5.5, 10.2–10.5, EC-1–EC-13, NFR-1_
    - **Requirement Trace**: Req 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 4.9, 4.10, 4.11, 5.1, 5.2, 5.3, 5.4, 5.5, 10.2, 10.3, 10.4, 10.5
    - **Files Modified**: `src/backtest/universe_adapter.py`
    - **Dependencies**: Tasks 7.1, 3.1, 1.1, 1.2 must be complete
    - **Testing Criteria**: `ruff check src/backtest/universe_adapter.py`
    - **Estimated Complexity**: High

  - [x] 7.3 Add `TurnoverEvaluator` to `src/backtest/evaluation.py`
    - Implement `TurnoverEvaluator(AbstractStrategyEvaluator)` with `__init__(self, threshold: float = 12.0)`, `@property metric_name -> "turnover"`, `@property threshold -> float`, and `evaluate(in_sample_metrics, out_of_sample_metrics) -> bool`
    - `evaluate()` logic: get `annualized_turnover` from `out_of_sample_metrics`; return `False` if key missing, value is `None`, `math.isnan(val)`, or `math.isinf(val)`; return `val > self._threshold` otherwise
    - Register in `EVALUATOR_REGISTRY`: add `"turnover": TurnoverEvaluator` entry
    - Add `elif name == "turnover":` branch in `EvaluationPipeline.__init__()` after the existing `elif name == "max_drawdown":` block, reading `evaluator_thresholds.get("max_annualized_turnover", 12.0)` and instantiating `TurnoverEvaluator(threshold=threshold)`
    - Update `__all__` to include `"TurnoverEvaluator"` (maintain alphabetical order)
    - Update the `_validate_evaluation_metrics_not_empty` validator's error message in `BacktestConfig` (in `src/core/config.py`) to include `'turnover'` in the list of valid evaluator names: `'zero_sharpe', 'sharpe', 'max_drawdown', 'turnover'`
    - _Requirements: Req 9.1, 9.2, 9.3, 9.4, 9.5, 9.6_
    - **Requirement Trace**: Req 9.1, 9.2, 9.3, 9.4, 9.5, 9.6
    - **Files Modified**: `src/backtest/evaluation.py`, `src/core/config.py`
    - **Dependencies**: None (extends existing module independently)
    - **Testing Criteria**: `ruff check src/backtest/evaluation.py`
    - **Estimated Complexity**: Medium

  - [x]* 7.4 Write property test for turnover of identical portfolios (Property 6)
    - **Property 6: Turnover of Identical Portfolios Is Zero** — for any portfolio held before rebalance and a `PortfolioTarget` with the same weights (after drift), the computed per-rebalance turnover shall be 0.0. More generally, for any pair of old and new weight vectors, turnover = `sum(abs(new - old)) / 2` shall be in [0.0, 1.0] and shall equal 0.0 when vectors are identical
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 6: Turnover of identical portfolios is zero`
    - Generate arbitrary weight vectors via Hypothesis; verify identical vectors produce turnover = 0; verify turnover always in [0.0, 1.0]
    - **Validates: Requirements 5.1, 5.2**
    - **Requirement Trace**: Req 5.1, 5.2
    - **Files Modified**: `tests/unit/backtest/test_universe_adapter.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_universe_adapter.py -v -k "property_6_"`
    - **Estimated Complexity**: Medium

  - [x]* 7.5 Write property test for annualized turnover scaling (Property 7)
    - **Property 7: Annualized Turnover Scaling** — for any mean per-rebalance turnover value and rebalance frequency, the annualized turnover shall equal `mean_turnover × factor` where factor is 252 for daily, 52 for weekly, 12 for monthly
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 7: Annualized turnover scaling`
    - Generate float turnover values in [0.0, 1.0] and frequencies via Hypothesis; verify exact multiplicative relationship
    - **Validates: Requirements 5.2**
    - **Requirement Trace**: Req 5.2
    - **Files Modified**: `tests/unit/backtest/test_universe_adapter.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_universe_adapter.py -v -k "property_7_"`
    - **Estimated Complexity**: Low

  - [x]* 7.6 Write property test for slippage adverseness (Property 8)
    - **Property 8: Slippage Is Adverse** — for any trade simulated with non-zero slippage, BUY fill prices shall be strictly greater than the open price and SELL fill prices strictly less than the open price. With zero slippage, fill prices shall equal the open price exactly
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 8: Slippage is adverse`
    - Generate positive open prices and non-negative slippage bps via Hypothesis; verify `buy_fill > open` when `bps > 0`, `sell_fill < open` when `bps > 0`, exact equality when `bps == 0`
    - **Validates: Requirements 4.5**
    - **Requirement Trace**: Req 4.5
    - **Files Modified**: `tests/unit/backtest/test_universe_adapter.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_universe_adapter.py -v -k "property_8_"`
    - **Estimated Complexity**: Low

  - [x]* 7.7 Write property test for IS/OOS split boundary (Property 9)
    - **Property 9: IS/OOS Split Boundary Is Deterministic** — for any total number of rebalance dates `n ≥ 2` and OOS split ratio in (0, 1), the IS/OOS boundary index shall equal `floor(n × (1 - oos_split_ratio))`. IS dates are indices `[0, boundary)` and OOS dates are `[boundary, n)`. Neither partition shall be empty
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 9: IS/OOS split boundary is deterministic`
    - Generate `n` in [2, 1000] and `ratio` in (0.01, 0.99) via Hypothesis; verify boundary = `floor(n * (1 - ratio))`, IS partition non-empty, OOS partition non-empty, union = full range, no overlap
    - **Validates: Requirements 4.7**
    - **Requirement Trace**: Req 4.7
    - **Files Modified**: `tests/unit/backtest/test_universe_adapter.py`
    - **Dependencies**: Task 7.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_universe_adapter.py -v -k "property_9_"`
    - **Estimated Complexity**: Low

  - [x]* 7.8 Write property test for TurnoverEvaluator threshold comparison (Property 10)
    - **Property 10: TurnoverEvaluator Threshold Comparison** — for any finite OOS `annualized_turnover` value and threshold, the evaluator shall return True (discard) iff `annualized_turnover > threshold`. For any OOS metrics dict where `annualized_turnover` is missing, None, NaN, or Inf, the evaluator shall return False (pass)
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 10: TurnoverEvaluator threshold comparison`
    - Generate finite float values and thresholds via Hypothesis; verify `evaluate()` returns `val > threshold`. Generate missing/None/NaN/Inf cases and verify returns `False`
    - **Validates: Requirements 9.2, 9.4**
    - **Requirement Trace**: Req 9.2, 9.4
    - **Files Modified**: `tests/unit/backtest/test_evaluation_turnover.py`
    - **Dependencies**: Task 7.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_evaluation_turnover.py -v -k "property_10_"`
    - **Estimated Complexity**: Medium

  - [x]* 7.9 Write property test for result model list length consistency (Property 12)
    - **Property 12: Result Model List Length Consistency** — for any `UniverseBacktestResult` that passes validation, `len(rebalance_dates) == len(per_rebalance_turnover) == len(holdings_per_rebalance)`. For any construction where these lengths differ, validation shall raise `ValidationError`
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 12: Result model list length consistency`
    - Generate matched-length and mismatched-length triples of lists via Hypothesis; verify matched → valid, mismatched → `ValidationError`
    - **Validates: Requirements 12.4**
    - **Requirement Trace**: Req 12.4
    - **Files Modified**: `tests/unit/backtest/test_universe_adapter.py`
    - **Dependencies**: Task 7.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_universe_adapter.py -v -k "property_12_"`
    - **Estimated Complexity**: Medium

- [x] 8. Verify Layer 3
  - Ensure all checks pass: `ruff check src/backtest/universe_adapter.py src/backtest/evaluation.py` (zero violations) and `pytest tests/unit/backtest/test_universe_adapter.py tests/unit/backtest/test_evaluation_turnover.py -v` (all pass).

- [x] 9. Layer 4 — Registry integration, CLI subcommand, and package exports
  - [x] 9.1 Update `_STRATEGIES_TABLE_DDL` and add migration function in `src/backtest/zipline_portfolio_engine.py`
    - Add `strategy_type TEXT NOT NULL DEFAULT 'single_symbol'` column to the `_STRATEGIES_TABLE_DDL` constant so new databases include the column from creation
    - Implement `_ensure_strategy_type_column(conn: sqlite3.Connection) -> None` as an idempotent migration function following the `_ensure_source_column()` pattern in `pipeline.py`: check `PRAGMA table_info(strategies)` for existing columns, only execute `ALTER TABLE` if `strategy_type` is absent, log at INFO when column is added
    - Call `_ensure_strategy_type_column(conn)` from `_init_registry_db()` after the `CREATE TABLE IF NOT EXISTS` statement
    - _Requirements: Req 6.1, 6.2, 6.6_
    - **Requirement Trace**: Req 6.1, 6.2, 6.6
    - **Files Modified**: `src/backtest/zipline_portfolio_engine.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/backtest/zipline_portfolio_engine.py`
    - **Estimated Complexity**: Medium

  - [x] 9.2 Add `universe-backtest` CLI subcommand in `src/cli/research/commands.py`
    - Add `universe-backtest` subparser to `_build_parser()` with arguments: `--strategy` (required, module path), `--universe` (required, name or path), `--bar-size` (default `"1 day"`), `--start` (YYYYMMDD, optional), `--end` (YYYYMMDD, optional), `--sec-type` (default `"STK"`), `--initial-capital` (float, default 100000.0), `--rebalance-cost` (float, default 0.0), `--register` (flag)
    - Implement `_cmd_universe_backtest(args, config) -> int` command handler:
    - (1) Load strategy class via `load_strategy_class()`, verify it's a `BaseUniverseStrategy` subclass — exit code 1 if not (Req 11.6)
    - (2) Resolve universe file: try direct path first → fallback to `research/universes/{name}.yaml` → fallback to `research/universes/{name}.json` — exit code 1 if not found, listing all searched paths (Req 11.5)
    - (3) Validate strategy via `validate_strategy_module()`
    - (4) Run determinism check via `verify_universe_strategy_determinism()` — exit code 1 on failure
    - (5) Resolve `--start`/`--end` defaults from ParquetStore date ranges if omitted; validate `start < end` — exit code 1 if not (Req 11.7)
    - (6) Instantiate `UniverseBacktestAdapter` and call `run()`
    - (7) Print performance summary via `metrics.format_stats()`
    - (8) Print turnover summary: mean turnover, annualized turnover, total trades, total cost USD
    - (9) If `--register`: compute `source_hash` (SHA-256 of strategy file), persist to Strategy Registry with `strategy_type='universe'` and `metrics_json` containing `universe_metrics` + `universe_name` keys; run evaluation pipeline including TurnoverEvaluator if configured
    - (10) Return 0 on success, 1 on error
    - Wire `_cmd_universe_backtest` into the `main()` dispatch table
    - _Requirements: Req 11.1–11.7, 6.3, 6.4, 6.5_
    - **Requirement Trace**: Req 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7, 6.3, 6.4, 6.5
    - **Files Modified**: `src/cli/research/commands.py`
    - **Dependencies**: Tasks 3.1, 3.2, 5.2, 5.3, 7.2, 7.3, 9.1 must be complete
    - **Testing Criteria**: `ruff check src/cli/research/commands.py`
    - **Estimated Complexity**: High

  - [x] 9.3 Update package `__init__.py` exports
    - Update `src/strategy/__init__.py`: add imports and `__all__` entries for `BaseUniverseStrategy`, `MAX_UNIVERSE_SIZE`, `PortfolioTarget`, `PortfolioTargetDict`, `RebalanceFrequencyLiteral`, `VALID_REBALANCE_FREQUENCIES`, `load_universe`, `verify_universe_strategy_determinism` (maintain alphabetical order)
    - Update `src/backtest/__init__.py`: add imports and `__all__` entries for `TurnoverEvaluator`, `UniverseBacktestAdapter`, `UniverseBacktestResult` (maintain alphabetical order)
    - _Requirements: Req 2.7, architecture.md §9_
    - **Requirement Trace**: Req 2.7
    - **Files Modified**: `src/strategy/__init__.py`, `src/backtest/__init__.py`
    - **Dependencies**: Tasks 3.1, 3.2, 5.3, 7.1, 7.2, 7.3 must be complete
    - **Testing Criteria**: `python -c "from src.strategy import BaseUniverseStrategy, PortfolioTarget, PortfolioTargetDict, load_universe; from src.backtest import UniverseBacktestAdapter, UniverseBacktestResult, TurnoverEvaluator"`
    - **Estimated Complexity**: Low

  - [x]* 9.4 Write property test for registry migration idempotency (Property 13)
    - **Property 13: Registry Migration Idempotency** — for any SQLite database, running `_ensure_strategy_type_column()` twice shall be a no-op — the second call shall neither error nor modify data. The column shall exist after both calls with default value `'single_symbol'`
    - Tag test exactly: `# Feature: universe-strategy-backtest-adapter, Property 13: Registry migration idempotency`
    - Use `tmp_path` fixture and in-memory SQLite; create the strategies table (both with and without the column pre-existing), run migration 1–3 times, assert column exists, no error, default value correct, existing rows unaffected
    - **Validates: Requirements 6.2**
    - **Requirement Trace**: Req 6.2
    - **Files Modified**: `tests/unit/backtest/test_registry_migration.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/backtest/test_registry_migration.py -v -k "property_13_"`
    - **Estimated Complexity**: Low

- [x] 10. Verify Layer 4
  - Ensure all checks pass: `ruff check src/backtest/zipline_portfolio_engine.py src/cli/research/commands.py src/strategy/__init__.py src/backtest/__init__.py` (zero violations) and `pytest tests/unit/backtest/test_registry_migration.py tests/unit/cli/test_cmd_universe_backtest.py -v` (all pass).

- [x] 11. Final verification gate
  - Run full linting: `ruff check . && ruff format --check .` (zero violations)
  - Run full test suite for Feature 8.1 modules: `pytest tests/unit/strategy/test_models_portfolio.py tests/unit/strategy/test_base_universe.py tests/unit/strategy/test_validation_gate_universe.py tests/unit/backtest/test_universe_adapter.py tests/unit/backtest/test_evaluation_turnover.py tests/unit/backtest/test_registry_migration.py tests/unit/cli/test_cmd_universe_backtest.py -v`
  - Verify no regressions in existing tests: `pytest tests/unit/ -v --timeout=120`
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation between layers
- Property tests validate universal correctness properties from the design document (13 total)
- Unit tests validate specific examples, edge cases, and integration points
- The timeout strategy is **measure-and-warn** (Option B from design): `time.perf_counter()` before/after `generate_portfolio()`, if exceeded log WARNING but always use the result, increment `timeout_exceeded_rebalances` counter. No thread pool, no abort
- Turnover uses **drifted weights** (mark-to-market before comparing), not prior target weights
- Fill convention is **next-open**: trades at rebalance date `t` fill at open of `t+1`
- `MetricsCalculator.compute_all()` is called with `bar_duration_minutes=390.0` for daily bars (one full RTH trading day)
- The `FORBIDDEN_IMPORT_PREFIXES` fix (Task 3.3) is a pre-existing gap from Track C C-01 — `src/gateway/` exists since Feature 4.1 but the AST scan still used the old `src.live` prefix
- The 50% abort guard counts only true exceptions + validation failures — timeout-exceeded rebalances are NOT counted (the result was used successfully)

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.2", "1.3"] },
    { "id": 1, "tasks": ["1.4", "3.1", "3.3"] },
    { "id": 2, "tasks": ["1.5", "3.2", "3.4", "5.1", "7.1"] },
    { "id": 3, "tasks": ["3.5", "5.2", "7.2", "7.3"] },
    { "id": 4, "tasks": ["3.6", "5.3", "7.4", "7.8"] },
    { "id": 5, "tasks": ["5.4", "7.5", "9.1", "9.3"] },
    { "id": 6, "tasks": ["7.6", "9.2", "9.4"] },
    { "id": 7, "tasks": ["7.7"] },
    { "id": 8, "tasks": ["7.9"] }
  ]
}
```
