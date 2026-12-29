# Design Document — Feature 3.7: Ad-Hoc Strategy Builder & Single-Pass Backtest

## Overview

This feature provides a declarative YAML-based approach for running single-pass backtests without writing a Python strategy class. A single new module (`src/backtest/adhoc_builder.py`) contains the `AdhocBacktestRunner` orchestrator class that parses YAML configs, constructs single-combination `ParameterSpace` objects, executes via the existing `VectorbtAdapter`, computes metrics via `MetricsCalculator`, persists results to a new `adhoc_backtest_results` SQLite table, generates vectorbt/plotly charts, and optionally promotes the idea into a full `BaseStrategy` subclass file.

Entry point: `research.py backtest --config <path>`. Purely research-side — synchronous, single-process, no asyncio, no janus, no ibapi thread bridge.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/data/historical/parquet_store.py` | OHLCV DataFrames | `ParquetStore.read(symbol, sec_type, bar_size)` → `pd.DataFrame | None` | UTC DatetimeIndex, float64 OHLCV columns |
| `src/data/historical/parquet_store.py` | Date range info | `ParquetStore.get_existing_range(symbol, sec_type, bar_size)` → `tuple[datetime, datetime] | None` | `(first_bar_utc, last_bar_utc)` |
| `src/backtest/vectorbt_screener.py` | Simulation engine | `VectorbtAdapter.execute_vectorized(price_data, param_grid, indicators, entry_rule, exit_rule, ...)` | `(equity_curves_2d, trade_pnls_list, trade_records_list)` |
| `src/backtest/metrics.py` | Metrics computation | `MetricsCalculator.compute_all(equity_curve, trade_pnls, trade_records, bar_duration_minutes, close)` | `dict[str, float]` |
| `src/backtest/parameter_sweep.py` | Data models | `ParameterSpace`, `ParamRange`, `IndicatorDef`, signal rules (`CrossAbove`, `CrossBelow`, `ThresholdAbove`, `ThresholdBelow`, `TimeInBars`, `AnyOf`) | Pydantic frozen models |
| `src/core/config.py` | System config | `load_and_validate_config()` → `SystemConfig` | Pydantic model |
| `src/core/const.py` | Valid bar sizes | `VALID_BAR_SIZES` frozenset | `frozenset[str]` |
| `src/indicators/core.py` | Indicator functions | `getattr(indicator_lib, func_name, None)` | Callable |
| `src/strategy/validation_gate.py` | Strategy validation | `validate_strategy(strategy_class)` → `ValidationResult` | ValidationResult dataclass |
| `research.py` | CLI framework | argparse subcommand registration | `argparse.Namespace` |
| User YAML file | Strategy definition | `yaml.safe_load()` → dict → Pydantic validation | YAML file on disk |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `strategy_registry.sqlite` | Backtest result row | SQLite INSERT via parameterized query | `adhoc_backtest_results` table schema |
| `research/adhoc/{label}/{symbol}/{bar_size}/` | Chart HTML files | `plotly.io.write_html()` via vectorbt Portfolio | Static `.html` files |
| `src/strategy/implementations/{label}.py` | Generated strategy file | File write via pathlib | Python source (BaseStrategy subclass) |
| stdout | Metrics summary | CLI print | Formatted table |
| Feature 3.8 (ResearchPipeline) | Programmatic API | Direct method call `runner.run()` | `AdhocBacktestResult` model |
| Feature 6.2 (Dashboard) | API consumer | HTTP endpoint triggers runner | JSON response |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `adhoc_backtest_results` | INSERT (new row per run per symbol) | Successful backtest completion |
| Filesystem | `research/adhoc/{label}/{symbol}/{bar_size}/*.html` | CREATE files | Successful chart generation |
| Filesystem | `src/strategy/implementations/{label}.py` | CREATE file (promotion only) | `--promote` flag |

---

## Architecture

### Module Architecture

```
src/backtest/adhoc_builder.py (NEW — single module, all ad-hoc logic)
├── AdhocBacktestRunner          (orchestrator class)
├── AdhocConfig                  (Pydantic input model)
├── AdhocIndicatorDef            (Pydantic indicator model)
├── AdhocBacktestResult          (Pydantic output model)
├── parse_adhoc_yaml()           (pure function)
├── scalars_to_parameter_space() (pure function)
├── generate_strategy_label()    (pure function)
├── sanitize_path_component()    (pure function)
├── sanitize_bar_size_for_path() (pure function)
├── compute_config_hash()        (pure function)
└── _generate_strategy_source()  (private helper)

src/core/errors.py (MODIFIED — add AdhocBacktestError)
research.py (MODIFIED — add 'backtest' subcommand)
```

### Class Hierarchy (Composition, not inheritance)

```
AdhocBacktestRunner (orchestrator)
├── ParquetStore (injected)
├── VectorbtAdapter (constructed from SystemConfig)
├── MetricsCalculator (constructed)
├── SystemConfig (injected)
└── db_path: Path (injected)
```

No ABCs, no interfaces, no inheritance beyond Pydantic `BaseModel` for data schemas. No abstract factory, no plugin discovery.

### Mermaid Component Diagram

```mermaid
flowchart LR
    YAML[YAML Config File] --> Parser[parse_adhoc_yaml]
    CLI[CLI args] --> Runner[AdhocBacktestRunner]
    Parser --> Config[AdhocConfig]
    Config --> Converter[scalars_to_parameter_space]
    Converter --> PS[ParameterSpace]
    Runner --> PQ[ParquetStore.read]
    PQ --> DF[OHLCV DataFrame]
    PS --> VBT[VectorbtAdapter.execute_vectorized]
    DF --> VBT
    VBT --> EQ[Equity Curve + Trades]
    EQ --> MC[MetricsCalculator.compute_all]
    MC --> Metrics[dict of metrics]
    Metrics --> DB[(SQLite INSERT)]
    Metrics --> Charts[Chart Generation]
    Metrics --> Summary[CLI Summary Table]
    Config --> Promote[Strategy File Generation]
```

---

## Components and Interfaces

### Function & Method Signatures

```python
# ─── Exception (src/core/errors.py) ──────────────────────────────────────────

class AdhocBacktestError(Exception):
    """Raised for all ad-hoc backtest validation, config, and execution failures."""

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


# ─── Pure Helper Functions (module-level, testable without I/O) ───────────────

def parse_adhoc_yaml(yaml_path: Path) -> AdhocConfig:
    """Parse and validate a YAML file into an AdhocConfig model.

    Uses yaml.safe_load() exclusively. Checks for unsafe YAML tags
    before parsing. Validates via Pydantic with extra='forbid'.

    Raises:
        FileNotFoundError: YAML file does not exist.
        AdhocBacktestError: YAML syntax error, unsafe tags, or validation failure.
    """
    ...


def scalars_to_parameter_space(config: AdhocConfig) -> ParameterSpace:
    """Convert AdhocConfig scalar parameters into a single-combination ParameterSpace.

    Each scalar v becomes ParamRange(start=v, stop=v, step=0).
    Validates period params (param_key references) and bar count params
    (bar_count_param references in TimeInBars rules) are positive integers >= 1.
    The resulting ParameterSpace always has grid_cardinality() == 1.

    Raises:
        AdhocBacktestError: Period parameter < 1 or non-integer.
    """
    ...


def generate_strategy_label(config: AdhocConfig) -> str:
    """Auto-generate a strategy label from indicator function names.

    Pattern: {primary_indicators}_{filter_indicators}
    - Primary: indicators referenced in entry/exit rules
    - Filters: additional indicators not in primary rules
    - Lowercase alphanumeric + underscores only
    - Truncated to 64 chars max
    - Falls back to 'adhoc_{YYYYMMDD_HHMMSS}' if empty/invalid

    Returns:
        A valid, sanitized strategy label string.
    """
    ...


def sanitize_path_component(value: str) -> str:
    """Sanitize a string for use as a filesystem path component.

    Keeps only [a-z0-9_]. Prepends 'adhoc_' if result is empty
    or starts with underscore.

    Returns:
        A safe path component string.
    """
    ...


def sanitize_bar_size_for_path(bar_size: str) -> str:
    """Convert bar_size to path-safe format: lowercase, spaces → underscores.

    Example: '5 mins' → '5_mins'
    """
    ...


def compute_config_hash(config: AdhocConfig) -> str:
    """Compute deterministic SHA-256 hash of normalized config content.

    Keys sorted recursively, whitespace stripped. Identical configs
    (regardless of YAML key ordering) always produce the same hash.

    Returns:
        Hex-encoded SHA-256 hash string.
    """
    ...
```

### AdhocBacktestRunner Class

```python
class AdhocBacktestRunner:
    """Orchestrator for ad-hoc single-pass backtests.

    Composes ParquetStore, VectorbtAdapter, and MetricsCalculator.
    Manages chart generation, SQLite persistence, and optional
    strategy promotion.

    All dependencies injected via constructor for testability.
    """

    def __init__(
        self,
        system_config: SystemConfig,
        parquet_store: ParquetStore,
        db_path: Path,
    ) -> None:
        """Initialize with injected dependencies.

        Args:
            system_config: Validated system configuration.
            parquet_store: Historical data store.
            db_path: Path to strategy_registry.sqlite.
        """
        ...

    def run(
        self,
        config: AdhocConfig,
        symbols: list[str],
        bar_size: str,
        sec_type: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        oos_split: bool = False,
        notes: str | None = None,
    ) -> list[AdhocBacktestResult]:
        """Execute a single-pass backtest for all specified symbols.

        Per-symbol execution is independent. If one symbol fails (e.g.,
        no data), logs WARNING and continues with remaining symbols.
        ParameterSpace is constructed ONCE before the symbol loop and reused for all symbols.

        Args:
            config: Validated AdhocConfig from YAML.
            symbols: List of ticker symbols to backtest.
            bar_size: IBKR bar size string (e.g., '5 mins').
            sec_type: Security type ('STK', 'FUT', 'OPT', 'CASH').
            start_date: Optional start of evaluation window.
            end_date: Optional end of evaluation window.
            oos_split: If True, apply IS/OOS temporal split.
            notes: Optional text annotation (truncated to 500 chars).

        Returns:
            List of AdhocBacktestResult (one per successful symbol).

        Raises:
            AdhocBacktestError: If no symbols succeed or critical config error.
        """
        ...

    def promote_to_strategy(
        self,
        config: AdhocConfig,
        strategy_label: str,
    ) -> Path:
        """Generate a BaseStrategy .py file from the ad-hoc config.

        Applies +/-20% perturbation to scalar parameters for sweep ranges.
        Validates all interpolated strings against ^[a-z_][a-z0-9_]*$.
        Runs validate_strategy() on the generated file. On validation
        failure, deletes the file and raises AdhocBacktestError.

        Args:
            config: The ad-hoc config to promote.
            strategy_label: Label for the generated strategy file.

        Returns:
            Path to the generated .py file.

        Raises:
            AdhocBacktestError: Target file exists, unsafe values detected,
                or generated file fails validation gate.
        """
        ...
```

---

## Data Models

### AdhocIndicatorDef (indicator definition within YAML)

```python
class AdhocIndicatorDef(BaseModel):
    """Indicator definition for ad-hoc YAML configs.

    Mirrors IndicatorDef from parameter_sweep.py but with strict
    regex validation on all string fields for security.
    """

    model_config = {"frozen": True, "extra": "forbid"}

    func: str = Field(pattern=r"^[a-z_][a-z0-9_]*$")
    input_col: str = Field(pattern=r"^[a-z_][a-z0-9_]*$")
    param_key: str = Field(default="", pattern=r"^[a-z_][a-z0-9_]*$|^$")
    output_name: str = Field(pattern=r"^[a-z_][a-z0-9_]*$")
    secondary_inputs: dict[str, str] = Field(default_factory=dict)

    @field_validator("secondary_inputs")
    @classmethod
    def _validate_secondary_input_values(cls, v: dict[str, str]) -> dict[str, str]:
        """Validate secondary_inputs values match safe identifier pattern."""
        import re
        pattern = re.compile(r"^[a-z_][a-z0-9_]*$")
        for key, val in v.items():
            if not pattern.match(val):
                msg = f"secondary_inputs['{key}'] value '{val}' must match ^[a-z_][a-z0-9_]*$"
                raise ValueError(msg)
        return v
```

### AdhocConfig (YAML input validation)

```python
class AdhocConfig(BaseModel):
    """Validated ad-hoc strategy configuration from YAML.

    Uses extra='forbid' to reject unknown fields (catches typos).
    All parameters validated as finite floats via field_validator.
    """

    model_config = {"frozen": True, "extra": "forbid"}

    strategy_label: str | None = None
    symbols: list[str] | None = None
    bar_size: str | None = None
    sec_type: str = "STK"
    start_date: str | None = None
    end_date: str | None = None
    parameters: dict[str, float]
    indicators: list[AdhocIndicatorDef] = Field(min_length=1)
    entry_rule: AnySignalRule
    exit_rule: AnySignalRule
    short_entry_rule: AnySignalRule | None = None
    short_exit_rule: AnySignalRule | None = None

    @field_validator("parameters")
    @classmethod
    def _validate_finite_params(cls, v: dict[str, float]) -> dict[str, float]:
        """Reject NaN, Infinity, -Infinity, and None values."""
        for key, val in v.items():
            if not math.isfinite(val):
                msg = f"Parameter '{key}' must be a finite number, got {val}"
                raise ValueError(msg)
        return v

    @field_validator("sec_type")
    @classmethod
    def _validate_sec_type(cls, v: str) -> str:
        valid = {"STK", "FUT", "OPT", "CASH"}
        if v not in valid:
            msg = f"Invalid sec_type '{v}'. Valid options: {sorted(valid)}"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def _validate_short_rules_paired(self) -> AdhocConfig:
        """Ensure short rules are both present or both absent."""
        has_entry = self.short_entry_rule is not None
        has_exit = self.short_exit_rule is not None
        if has_entry != has_exit:
            msg = "short_entry_rule and short_exit_rule must both be present or both absent"
            raise ValueError(msg)
        return self
```

### AdhocBacktestResult (output model)

```python
class AdhocBacktestResult(BaseModel):
    """Result of a single-symbol ad-hoc backtest run."""

    model_config = {"frozen": True}

    strategy_label: str
    symbol: str
    sec_type: str
    bar_size: str
    start_date: str
    end_date: str
    config_hash: str
    parameters: dict[str, float]
    metrics: dict[str, float | None]
    total_return: float | None
    sharpe: float | None
    max_drawdown: float | None
    num_trades: int
    chart_dir: Path | None
    oos_metrics: dict[str, float | None] | None = None
```

---

## Database/Ledger Schemas

### SQLite Schema — `adhoc_backtest_results` table

```sql
CREATE TABLE IF NOT EXISTS adhoc_backtest_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    config_hash TEXT NOT NULL,
    strategy_label TEXT NOT NULL,
    parameters_json TEXT NOT NULL,
    symbol TEXT NOT NULL,
    sec_type TEXT NOT NULL,
    bar_size TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    metrics_json TEXT NOT NULL,
    total_return REAL,
    sharpe REAL,
    max_drawdown REAL,
    num_trades INTEGER,
    created_at TEXT NOT NULL,
    notes TEXT
);
```

All writes use parameterized `?` queries (no f-strings, no `.format()`). The `notes` field is truncated to 500 characters before storage. No `UNIQUE` constraint on `config_hash` — duplicate runs produce separate rows (idempotent per NFR-3.3).

This table lives in the existing `strategy_registry.sqlite` database. No writes to `strategies` or `stress_test_results` tables.

---

## Configuration Schema

No new `config.yaml` keys required. The feature reads existing keys:

| Key | Usage |
|---|---|
| `backtest.default_slippage_bps` | Slippage for VectorbtAdapter |
| `backtest.transaction_costs.equities.rate` | Commission rate |
| `backtest.transaction_costs.equities.minimum` | Commission minimum |
| `backtest.transaction_costs.equities.maximum_pct` | Commission max pct |
| `backtest.oos_split_ratio` | IS/OOS split ratio (when `--oos-split` enabled) |
| `storage.strategy_registry_db` | Path to SQLite database |
| `storage.historical_data_path` | Root for ParquetStore |

---

## Thread Boundary Compliance

**N/A** — Feature 3.7 is entirely research-side (invoked from `research.py`). Synchronous execution in the main thread. No asyncio event loop, no janus queue, no ibapi thread bridge. All operations are blocking sequential calls.

**Justification**: `research.py` is the offline CLI entry point per `architecture.md` §1. It never establishes live TWS connections, submits real orders, or imports from `src/live/`.

---

## Error Handling Matrix

| Error Condition | Exception Type | Recovery | Alert Level |
|---|---|---|---|
| YAML file not found | `FileNotFoundError` | Immediate exit | ERROR |
| YAML parse failure (syntax) | `AdhocBacktestError` | Immediate exit | ERROR |
| YAML unsafe tags (`!!python/object`) | `AdhocBacktestError` | Immediate exit (security) | ERROR |
| Pydantic validation failure (extra fields, type errors) | `AdhocBacktestError` (wraps `ValidationError`) | Immediate exit | ERROR |
| Unknown indicator `func` name | `AdhocBacktestError` | Immediate exit | ERROR |
| Invalid `sec_type` | `AdhocBacktestError` | Immediate exit | ERROR |
| Non-finite parameter values (NaN/Inf/None) | `AdhocBacktestError` (via Pydantic) | Immediate exit | ERROR |
| Period param < 1 | `AdhocBacktestError` | Immediate exit | ERROR |
| `bar_size` not in `VALID_BAR_SIZES` | `AdhocBacktestError` | Immediate exit | ERROR |
| Data not available (partial or full) | `AdhocBacktestError` (with download command) | Immediate exit | ERROR |
| Insufficient warmup bars | `AdhocBacktestError` | Immediate exit | ERROR |
| Dangling signal rule reference | `AdhocBacktestError` | Immediate exit | ERROR |
| Zero trades produced | None (continues) | Log WARNING, persist result | WARNING |
| SQLite write failure | Log ERROR, continue | Output metrics to stdout | ERROR |
| Chart generation failure | Log WARNING, continue | Persist metrics without charts | WARNING |
| Promotion target file exists | `AdhocBacktestError` | Immediate exit | ERROR |
| Promotion code injection detected | `AdhocBacktestError` | Immediate exit (security) | ERROR |
| Promotion validation gate failure | `AdhocBacktestError` (delete generated file) | Immediate exit | ERROR |
| Multi-symbol: one symbol fails | Log WARNING, continue others | Results for successful symbols still persisted | WARNING |

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Scalar-to-ParameterSpace round-trip

*For any* valid `dict[str, float]` of finite scalar parameters, converting via `scalars_to_parameter_space()` then extracting the single grid combination via `build_param_grid(space, max_grid_size=1)` SHALL produce a dict identical to the original scalar values.

**Validates: Requirements 2.4**

### Property 2: Grid cardinality invariant

*For any* valid `AdhocConfig` with `N >= 1` parameters (all finite scalars), the resulting `ParameterSpace` from `scalars_to_parameter_space()` SHALL have `grid_cardinality() == 1`.

**Validates: Requirements 2.3**

### Property 3: Config hash determinism (key-order independence)

*For any* valid `AdhocConfig`, computing `compute_config_hash()` on two configs with identical content but different dictionary key orderings SHALL produce identical SHA-256 hash strings.

**Validates: Requirements 4.3**

### Property 4: Auto-label character invariant

*For any* `AdhocConfig` processed by `generate_strategy_label()`, the resulting string SHALL contain only characters matching `[a-z0-9_]` and have length in range `[1, 64]`.

**Validates: Requirements 8.3, 8.4**

### Property 5: Path sanitization safety

*For any* arbitrary input string, `sanitize_path_component()` SHALL produce a non-empty string containing only characters matching `[a-z0-9_]` that does NOT start with an underscore.

**Validates: Requirements 9.3, 9.6**

### Property 6: Bar size path sanitization

*For any* bar size string in `VALID_BAR_SIZES`, `sanitize_bar_size_for_path()` SHALL produce a string with no spaces and no uppercase characters.

**Validates: Requirements 5.3, 9.2**

### Property 7: Notes truncation

*For any* string of length `N`, if `N > 500` then the stored value SHALL have length exactly 500. If `N <= 500` the stored value SHALL equal the original string.

**Validates: Requirements 4.6, 6.7**

### Property 8: Unknown field rejection

*For any* dict containing all required `AdhocConfig` fields plus one additional key not in the schema, Pydantic validation SHALL raise a `ValidationError`.

**Validates: Requirements 1.11**

### Property 9: Non-finite parameter rejection

*For any* parameters dict containing at least one value where `math.isfinite(v)` is False (NaN, Inf, -Inf), Pydantic validation of `AdhocConfig` SHALL raise a `ValidationError`.

**Validates: Requirements 2.6**

### Property 10: Invalid sec_type rejection

*For any* string not in `{'STK', 'FUT', 'OPT', 'CASH'}`, validation of `AdhocConfig` with that `sec_type` SHALL raise a `ValidationError`.

**Validates: Requirements 1.12**

### Property 11: CLI override precedence

*For any* pair of (yaml_symbols, cli_symbols) where both are non-None, the effective symbols list SHALL equal cli_symbols regardless of yaml_symbols content.

**Validates: Requirements 1.8**

### Property 12: Promotion perturbation range

*For any* finite scalar parameter value `v` where `v != 0`, the generated `ParamRange` in the promoted strategy SHALL have `start == round(v * 0.8)` and `stop == round(v * 1.2)` (for integer period params) or equivalent float perturbation. For `v == 0`, the range SHALL be `ParamRange(start=-1, stop=1, step=1)`.

**Validates: Requirements 7.3**

### Property 13: Promotion string safety

*For any* string value from the `AdhocConfig` that is interpolated into generated Python source (func names, output_name, indicator_a, indicator_b, param_key, threshold_param, bar_count_param), that value SHALL match the pattern `^[a-z_][a-z0-9_]*$`. Any non-matching value SHALL cause `AdhocBacktestError` before code generation occurs.

**Validates: Requirements 7.9**

### Property 14: Unknown indicator rejection

*For any* `func` name string that does not correspond to an attribute of `src.indicators.core`, validation SHALL raise `AdhocBacktestError` before execution begins.

**Validates: Requirements 1.6**

### Property 15: Secondary inputs value safety

*For any* `AdhocIndicatorDef` with `secondary_inputs` containing at least one entry, every value in the dict SHALL match the pattern `^[a-z_][a-z0-9_]*$`. Any non-matching value SHALL cause Pydantic `ValidationError`.

**Validates: Requirements 1.13**

---

## Testing Strategy

### Property-Based Testing (Hypothesis)

The feature is well-suited for PBT because it contains multiple pure functions with well-defined input/output contracts and universal invariants. The test library is **Hypothesis** (already in use per `.hypothesis/` directory in workspace).

**Configuration**:
- Minimum 100 iterations per property test (`@settings(max_examples=100)`)
- Each test tagged with: `# Feature: adhoc-strategy-builder, Property {N}: {text}`
- Generators produce: random finite floats, random valid indicator configs, random strings for sanitization, random dict key orderings for hash tests

**Property tests cover**:
- `scalars_to_parameter_space` round-trip (Property 1)
- Grid cardinality invariant (Property 2)
- Config hash determinism (Property 3)
- Auto-label character safety (Property 4)
- Path sanitization safety (Property 5)
- Bar size sanitization (Property 6)
- Notes truncation (Property 7)
- Unknown field rejection (Property 8)
- Non-finite rejection (Property 9)
- sec_type rejection (Property 10)
- CLI override precedence (Property 11)
- Promotion perturbation (Property 12)
- Promotion string safety (Property 13)
- Unknown indicator rejection (Property 14)
- `secondary_inputs` value safety (Property 15)

### Unit Tests (pytest)

Focused on specific examples and integration points:
- YAML parsing with valid/invalid files (syntax errors, unsafe tags)
- End-to-end single-symbol backtest with mocked ParquetStore
- Multi-symbol execution with one symbol failing
- Chart generation with mocked vectorbt (unavailable case)
- SQLite persistence verification
- Promotion code generation + validation gate check
- CLI argument parsing and override logic
- IS/OOS split mechanics

### Integration Tests

- Full `research.py backtest` invocation with real Parquet data (if available in test fixtures)
- Promotion flow: generate → validate_strategy() → verify runnable

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| Closed Bars Only | N/A | Feature reads from ParquetStore (already closed historical bars). No live bar construction. |
| 1-Minute Atomic Baseline | N/A | Feature uses pre-stored data, does not aggregate from tick/minute sources. |
| UTC Normalization | PASS | ParquetStore returns UTC DatetimeIndex. No timezone conversion needed. |
| Contiguous Index | N/A | VectorbtAdapter handles array-based signals. Index contiguity is a ParquetStore guarantee. |
| Parquet Filename Metadata | N/A | Feature reads only. Does not write Parquet files. |
| Cross-Timeframe Verification | N/A | Single bar size per run. No MTF aggregation. |
| Staleness Guard | N/A | Offline research tool. No live data staleness concern. |

---

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| Janus Inbound / Direct Outbound | N/A | Research-side only. No TWS connection, no janus queue. |
| 3-Policy Order Lifecycle | N/A | No order submission. |
| GTC Bracket Children | N/A | No order submission. |
| 10-Gate Risk Matrix | N/A | No order submission. |
| Signal Freshness Windows | N/A | No live signals. |
| No-Fly Zone (Close) | N/A | No order submission. |
| Daily Strategy Wake | N/A | Research CLI invocation only. |
| Write-Ahead Order Audit | N/A | No order submission. |
| PermId Tracking | N/A | No order submission. |
| Decimal Money Path | N/A | Research backtesting uses float64 signal layer (per `tech_constraints.md` §1). No live money path. |

---

## Anti-Overengineering Compliance

### Scope Confirmation

- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring)
- Maximum concurrent strategies: 10 (same scalability principle applies)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified

- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). `pathlib.Path` for all path construction.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] Single-process architecture (no microservices, no service mesh) — synchronous CLI execution
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production, no `fig.show()`)
- [x] N/A: asyncio not used (synchronous research CLI). Telegram not used (no notifications from research path).

### Complexity Budget

- [x] No abstract factory patterns — `AdhocBacktestRunner` is the single concrete orchestrator
- [x] No plugin discovery mechanisms — indicator lookup via `getattr()` on known module
- [x] No generic middleware chains — explicit sequential function calls
- [x] No event bus abstractions — direct method calls
- [x] No ORM layers — raw SQLite with explicit parameterized SQL statements
- [x] No multi-broker abstractions — not applicable (no broker connection in research path)

---

## Performance Boundaries

- **NFR-6**: NO timeouts, deadlines, or timer-based interruptions anywhere.
- **NFR-1**: 10s budget per symbol for backtest execution (guidance only, not enforced via timer).
- All parsing/validation/config loading happens ONCE at invocation start.
- The hot path (`VectorbtAdapter.execute_vectorized` → `MetricsCalculator.compute_all`) runs uninterrupted.
- Chart generation runs AFTER metrics persist — failure doesn't lose computed data.

---

## Initialization vs Runtime Boundary

**At initialization (ONCE)**:
- YAML file read + parse + validate → `AdhocConfig`
- CLI override merging
- Scalar-to-ParameterSpace conversion
- ParquetStore data load + date range validation
- IS/OOS split computation (if enabled)
- VectorbtAdapter construction (commission/slippage params from config)
- MetricsCalculator construction
- Auto-label generation (if needed)
- Output directory creation
- SQLite table creation (IF NOT EXISTS)

**At runtime (per-symbol execution loop)**:
- `VectorbtAdapter.execute_vectorized()` — single combination
- `MetricsCalculator.compute_all()`
- `vbt.Portfolio.from_signals()` re-instantiation + chart generation
- SQLite INSERT (parameterized)

No validation or config parsing occurs during the per-symbol execution loop.

---

## Security Considerations

1. **YAML parsing**: `yaml.safe_load()` exclusively. Pre-scan for `!!python/` tags before parsing.
2. **Indicator lookup**: `getattr(src.indicators.core, func_name, None)` only. Never `eval()`, `exec()`, `importlib`.
3. **SQL injection prevention**: All SQLite writes use parameterized `?` queries. Notes field truncated before storage.
4. **Code injection in promotion**: All string values validated against `^[a-z_][a-z0-9_]*$` before interpolation into generated Python source. Validation gate (`VG-01`–`VG-04`) run on generated file. On failure, file deleted immediately.
5. **Path traversal**: Strategy label and bar_size sanitized to `[a-z0-9_]` only. No user-controlled path components pass through unsanitized.
