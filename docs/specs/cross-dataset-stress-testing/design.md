# Design Document — Cross-Dataset Strategy Stress Testing (Feature 3.6)

## Overview

Cross-Dataset Strategy Stress Testing provides a research-path orchestrator (`StressTestRunner`) that loads an evaluated strategy's optimized parameters from the Registry DB, runs it against user-specified alternate market environments via `VectorbtAdapter`, computes full metrics via `MetricsCalculator`, captures daily equity curve snapshots, and persists results to a dedicated `stress_test_results` table.

The design follows the established patterns from `SensitivityAnalyzer` (standalone orchestrator, DI via constructor, no ABC) and `EvaluationPipeline` (Registry DB access, SQLite transactions, Pydantic result models). All simulation infrastructure is reused — no new engines, no new ABCs.

Key design principles:
1. **Infrastructure reuse** — `VectorbtAdapter` for simulation, `MetricsCalculator` for metrics, `ParquetStore` for data access.
2. **Batch-first validation** — validate ALL data availability before any simulation starts.
3. **Agent-compatible API** — structured Pydantic results, no stdout, no sys.exit().
4. **Informational only** — results stored in a separate table; never modifies the `strategies` row.

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `research/strategy_registry.sqlite` | Strategy row (optimized_parameters, status, metrics_json) | SQLite SELECT query | JSON columns in TEXT fields |
| `src/data/historical/parquet_store.py` | OHLCV price data for stress test period | `ParquetStore.read()` method call | `pd.DataFrame` (canonical OHLCV schema) |
| `src/core/config.py` | `SystemConfig` (BacktestConfig for commission/slippage, StressTestConfig for named scenarios) | Constructor injection | Pydantic model |
| `src/backtest/vectorbt_screener.py` | `VectorbtAdapter` instance | Constructed internally from config | Class instance |
| `src/backtest/metrics.py` | `MetricsCalculator` instance | Constructed internally | Class instance |
| `src/strategy/implementations/` | Strategy class (type object) | Passed as `strategy_class` parameter | Python class |
| `src/core/const.py` | `VALID_BAR_SIZES` frozenset | Direct import | `frozenset[str]` |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `research/strategy_registry.sqlite` | Stress test result rows | SQLite INSERT into `stress_test_results` table | SQL INSERT with JSON columns |
| Feature 3.8 (`src/backtest/pipeline.py`) | `list[StressTestResult]` | Return value from `StressTestRunner.run_scenarios()` | Pydantic model list |
| Feature 3.9 (`src/backtest/correlation.py`) | Daily equity curve snapshots (JSON array in `equity_curve_json`) | SQLite SELECT from `stress_test_results` | JSON array of floats |
| Feature 6.2 (Dashboard) | Comparison table data | SQLite SELECT from `stress_test_results` | Rows formatted for display |
| Feature 7.1 (AI Agent) | Structured stress characterization | `StressTestResult` Pydantic models | Serializable model |
| `research.py` CLI | Progress/summary output | Print statements (CLI layer only, NOT in StressTestRunner) | Formatted text |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `stress_test_results` | INSERT (new rows) | Each completed stress test scenario |
| `strategy_registry.sqlite` | `strategies` | NEVER MODIFIED | N/A — stress tests are informational only |

---

## Module Architecture

### File Layout

| File | Action | Contents |
|------|--------|----------|
| `src/backtest/stress_test.py` | CREATE | `StressTestRunner` class, `StressScenario` model, `StressTestResult` model |
| `src/core/config.py` | MODIFY | Add `StressTestScenarioConfig` model, `StressTestConfig` model, add `stress_test` field to `SystemConfig` |
| `src/core/errors.py` | MODIFY | Add `StressTestError`, `DataNotAvailableError` exception classes |
| `research.py` | MODIFY | Add `stress-test` subcommand with all CLI arguments |
| `src/backtest/__init__.py` | MODIFY | Export new public symbols |

### Class Hierarchy

```
StressTestRunner (standalone orchestrator — no ABC, no inheritance)
  ├── composes: VectorbtAdapter (one instance, constructed at __init__)
  ├── composes: MetricsCalculator (one instance, constructed at __init__)
  ├── uses: ParquetStore (injected via constructor)
  └── uses: Registry DB (path injected, connection opened per-operation)

StressScenario (Pydantic BaseModel — input definition)
StressTestResult (Pydantic BaseModel — output)
StressTestScenarioConfig (Pydantic BaseModel — config.yaml entry)
StressTestConfig (Pydantic BaseModel — config section)
```

### Module-Level Constants (in `src/backtest/stress_test.py`)

```python
import re
from src.core.const import VALID_BAR_SIZES

_STRATEGY_NAME_PATTERN: re.Pattern[str] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SYMBOL_PATTERN: re.Pattern[str] = re.compile(r"^[A-Z0-9._]+$")
_SCENARIO_NAME_PATTERN: re.Pattern[str] = re.compile(r"^[a-zA-Z0-9_ -]{1,128}$")
_ALLOWED_STATUSES: frozenset[str] = frozenset({"evaluated", "agent_review"})
_MAX_SCENARIOS: int = 50
```

---

## Function & Method Signatures

### StressTestRunner

```python
class StressTestRunner:
    """Orchestrates cross-dataset stress testing for evaluated strategies.

    Loads strategy parameters from Registry DB, runs VectorbtAdapter simulation
    against alternate datasets, computes metrics via MetricsCalculator, and
    persists results to stress_test_results table.

    Constructor injection for all external dependencies. VectorbtAdapter and
    MetricsCalculator initialized ONCE at construction (reused across all scenarios).
    Registry DB connection opened and closed per-operation.
    """

    def __init__(
        self,
        system_config: SystemConfig,
        parquet_store: ParquetStore,
        registry_db_path: Path,
    ) -> None:
        """Initialize runner with all dependencies.

        Parameters
        ----------
        system_config : SystemConfig
            Full system configuration (provides BacktestConfig for
            commission/slippage and StressTestConfig for named scenarios).
        parquet_store : ParquetStore
            Data access layer for OHLCV Parquet files.
        registry_db_path : Path
            Absolute path to strategy_registry.sqlite.

        Raises
        ------
        StressTestError
            If registry DB path does not exist or is not a file.
        """
        ...

    def run_scenarios(
        self,
        strategy_class: type,
        scenarios: list[StressScenario],
        persist: bool = True,
    ) -> list[StressTestResult]:
        """Execute multiple stress test scenarios programmatically.

        Agent-compatible: no stdout, no sys.exit(), no interactive prompts.
        Validates ALL data availability before starting any simulation.

        Parameters
        ----------
        strategy_class : type
            The strategy class (not instance). Must have class attributes
            matching the SweepConfig interface (indicators, entry_rule, etc.).
        scenarios : list[StressScenario]
            List of scenario definitions to execute.
        persist : bool
            Whether to write results to the DB. Default True.

        Returns
        -------
        list[StressTestResult]
            One result per scenario (same order as input).

        Raises
        ------
        StressTestError
            If strategy_class is invalid, scenarios list is empty or exceeds
            50 entries, or strategy not found/ineligible in registry.
        DataNotAvailableError
            If any requested (symbol, bar_size) data is unavailable.
        """
        ...

    def run_single(
        self,
        strategy_class: type,
        symbol: str,
        bar_size: str,
        sec_type: str,
        start_date: datetime,
        end_date: datetime,
        scenario_name: str | None = None,
        persist: bool = True,
    ) -> StressTestResult:
        """Execute one stress test scenario.

        Core workhorse method. Loads data, runs simulation, computes metrics,
        optionally persists. Called by run_scenarios() for each scenario.

        Parameters
        ----------
        strategy_class : type
            Strategy class to test.
        symbol : str
            Trading symbol (validated against _SYMBOL_PATTERN).
        bar_size : str
            IBKR bar size string (validated against VALID_BAR_SIZES).
        sec_type : str
            Security type (e.g., "STK").
        start_date : datetime
            Start of stress test period (inclusive).
        end_date : datetime
            End of stress test period (inclusive).
        scenario_name : str | None
            Optional name for traceability (None for ad-hoc).
        persist : bool
            Whether to write to DB. Default True.

        Returns
        -------
        StressTestResult
            Complete result with metrics and equity curve.

        Raises
        ------
        DataNotAvailableError
            If Parquet data does not exist or has insufficient coverage.
        StressTestError
            If simulation produces an unexpected internal error.
        """
        ...

    def compare_results(
        self,
        strategy_name: str,
        symbols: list[str] | None = None,
        scenario_names: list[str] | None = None,
        limit: int = 100,
    ) -> list[StressTestResult]:
        """Query persisted results for comparison display.

        Parameters
        ----------
        strategy_name : str
            Strategy to query results for.
        symbols : list[str] | None
            Optional filter by symbol(s).
        scenario_names : list[str] | None
            Optional filter by scenario name(s).
        limit : int
            Maximum results to return (default 100).

        Returns
        -------
        list[StressTestResult]
            Matching results ordered by timestamp descending.
        """
        ...

    def _load_strategy_params(
        self,
        strategy_name: str,
    ) -> tuple[dict[str, float], str, str]:
        """Load optimized parameters and metadata from Registry DB.

        Returns
        -------
        tuple[dict[str, float], str, str]
            (parameters_dict, original_bar_size, source_hash)

        Raises
        ------
        StressTestError
            If strategy not found, ineligible status, or invalid parameters.
        """
        ...

    def _validate_data_availability(
        self,
        scenarios: list[StressScenario],
    ) -> None:
        """Batch-check all scenarios for data availability.

        Raises DataNotAvailableError with ALL missing entries if any are unavailable.
        """
        ...

    def _execute_simulation(
        self,
        strategy_class: type,
        parameters: dict[str, float],
        price_data: dict[str, np.ndarray],
        bar_size: str,
    ) -> tuple[np.ndarray, np.ndarray | None, np.ndarray | None]:
        """Run VectorbtAdapter with single-point parameter grid.

        Returns (equity_curve_1d, trade_pnls_1d, trade_records).
        """
        ...

    def _compute_equity_curve_summary(
        self,
        equity_curve: np.ndarray,
        bar_size: str,
    ) -> list[float]:
        """Downsample equity curve to daily snapshots.

        Returns one value per trading day (last bar of each day).
        Max ~500 values for a 2-year test.
        """
        ...

    def _persist_result(
        self,
        result: StressTestResult,
    ) -> bool:
        """Write result to stress_test_results table.

        Returns True if persisted successfully, False on SQLite error.
        """
        ...

    def _get_original_oos_metrics(
        self,
        strategy_name: str,
    ) -> dict[str, float | None]:
        """Load original OOS metrics from strategies table for comparison baseline."""
        ...
```

### Validation Helpers (module-level functions)

```python
def validate_strategy_name(name: str) -> None:
    """Validate strategy name against canonical pattern.

    Raises StressTestError if invalid.
    """
    ...

def validate_symbol(symbol: str) -> None:
    """Validate symbol against _SYMBOL_PATTERN.

    Raises StressTestError listing invalid symbols.
    """
    ...

def validate_bar_size(bar_size: str) -> None:
    """Validate bar_size against VALID_BAR_SIZES.

    Raises StressTestError listing valid options.
    """
    ...

def validate_date_range(start_date: datetime, end_date: datetime) -> None:
    """Validate start < end.

    Raises StressTestError if start >= end.
    """
    ...
```

---

## Pydantic Data Schemas

### Input Model

```python
class StressScenario(BaseModel):
    """Definition of a single stress test scenario."""

    model_config = {"frozen": True}

    name: str | None = None
    symbol: str
    bar_size: str
    sec_type: str = "STK"
    start_date: datetime
    end_date: datetime

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, v: str) -> str:
        if not _SYMBOL_PATTERN.match(v):
            raise ValueError(
                f"Invalid symbol '{v}'. Must match pattern: ^[A-Z0-9._]+$"
            )
        return v

    @field_validator("bar_size")
    @classmethod
    def _validate_bar_size(cls, v: str) -> str:
        if v not in VALID_BAR_SIZES:
            raise ValueError(
                f"Invalid bar_size '{v}'. Valid options: {sorted(VALID_BAR_SIZES)}"
            )
        return v

    @model_validator(mode="after")
    def _validate_date_order(self) -> "StressScenario":
        if self.start_date >= self.end_date:
            raise ValueError("start_date must be strictly before end_date")
        return self
```

### Output Model

```python
class StressTestResult(BaseModel):
    """Complete result from a single stress test execution."""

    model_config = {"frozen": True}

    strategy_name: str
    run_id: str                          # UUID4
    scenario_name: str | None = None     # None for ad-hoc
    symbol: str
    bar_size: str
    sec_type: str
    start_date: str                      # ISO 8601 UTC
    end_date: str                        # ISO 8601 UTC
    metrics: dict[str, float | None]     # Full metrics suite
    equity_curve_json: list[float]       # Daily equity snapshots
    num_trades: int
    timestamp: str                       # ISO 8601 UTC (execution time)
    persisted: bool = False              # Whether written to DB
```

### Configuration Extension (in `src/core/config.py`)

```python
class StressTestScenarioConfig(BaseModel):
    """Single named scenario in config.yaml."""

    model_config = {"frozen": True}

    name: str
    start: str  # YYYYMMDD format
    end: str    # YYYYMMDD format

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        if not re.match(r"^[a-zA-Z0-9_ -]{1,128}$", v):
            raise ValueError(
                f"Invalid scenario name '{v}'. "
                "Must match: ^[a-zA-Z0-9_ -]{{1,128}}$"
            )
        return v

    @model_validator(mode="after")
    def _validate_date_order(self) -> "StressTestScenarioConfig":
        if self.start >= self.end:
            raise ValueError(
                f"Scenario '{self.name}': start ({self.start}) must be before end ({self.end})"
            )
        return self


class StressTestConfig(BaseModel):
    """Stress test configuration section."""

    model_config = {"frozen": True}

    scenarios: list[StressTestScenarioConfig] = Field(default_factory=list)

    @field_validator("scenarios")
    @classmethod
    def _validate_unique_names(cls, v: list[StressTestScenarioConfig]) -> list[StressTestScenarioConfig]:
        names = [s.name for s in v]
        if len(names) != len(set(names)):
            duplicates = [n for n in names if names.count(n) > 1]
            raise ValueError(
                f"Duplicate scenario names: {sorted(set(duplicates))}"
            )
        return v
```

Added to `SystemConfig`:

```python
class SystemConfig(BaseModel):
    # ... existing fields ...
    stress_test: StressTestConfig = Field(default_factory=StressTestConfig)
```

---

## Thread Boundary Compliance

**N/A — Research path only.**

This feature runs exclusively in `research.py` — a synchronous, single-threaded CLI process. No janus queues, no asyncio event loop, no ibapi thread bridge. All operations (SQLite access, file I/O, VectorbtAdapter simulation) occur sequentially in the main thread.

---

## Database/Ledger Schemas

### New Table: `stress_test_results`

```sql
CREATE TABLE IF NOT EXISTS stress_test_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    strategy_name TEXT NOT NULL,
    scenario_name TEXT,
    symbol TEXT NOT NULL,
    bar_size TEXT NOT NULL,
    sec_type TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    equity_curve_json TEXT NOT NULL,
    num_trades INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    FOREIGN KEY (strategy_name) REFERENCES strategies(strategy_name)
);

CREATE INDEX IF NOT EXISTS idx_stress_strategy ON stress_test_results(strategy_name);
CREATE INDEX IF NOT EXISTS idx_stress_run ON stress_test_results(run_id);
```

### Table Creation Pattern

Table created on first use (lazy initialization inside `_persist_result()`):

```python
def _ensure_table(self, conn: sqlite3.Connection) -> None:
    """Create stress_test_results table if not exists."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stress_test_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            strategy_name TEXT NOT NULL,
            scenario_name TEXT,
            symbol TEXT NOT NULL,
            bar_size TEXT NOT NULL,
            sec_type TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            equity_curve_json TEXT NOT NULL,
            num_trades INTEGER NOT NULL,
            timestamp TEXT NOT NULL,
            FOREIGN KEY (strategy_name) REFERENCES strategies(strategy_name)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_stress_strategy
        ON stress_test_results(strategy_name)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_stress_run
        ON stress_test_results(run_id)
    """)
```

### DB Access Pattern

```python
def _persist_result(self, result: StressTestResult) -> bool:
    """Single transaction per result row."""
    conn = sqlite3.connect(self._registry_db_path)
    try:
        self._ensure_table(conn)
        with conn:
            conn.execute(
                """INSERT INTO stress_test_results
                   (run_id, strategy_name, scenario_name, symbol, bar_size,
                    sec_type, start_date, end_date, metrics_json,
                    equity_curve_json, num_trades, timestamp)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    result.run_id,
                    result.strategy_name,
                    result.scenario_name,
                    result.symbol,
                    result.bar_size,
                    result.sec_type,
                    result.start_date,
                    result.end_date,
                    json.dumps(result.metrics),
                    json.dumps(result.equity_curve_json),
                    result.num_trades,
                    result.timestamp,
                ),
            )
        return True
    except sqlite3.Error as exc:
        logger.error(
            "Failed to persist stress test result for %r: %s",
            result.strategy_name,
            exc,
            extra=_DOMAIN,
        )
        return False
    finally:
        conn.close()
```

---

## Configuration Schema

### New `config.yaml` keys (under `stress_test:`)

```yaml
stress_test:
  scenarios:
    - name: "COVID crash"
      start: "20200201"
      end: "20200430"
    - name: "2022 bear market"
      start: "20220101"
      end: "20221231"
    - name: "2023-2024 bull run"
      start: "20230101"
      end: "20240630"
```

### Behavior

| Config State | Behavior |
|---|---|
| `stress_test` section absent | Defaults to empty scenario list. Ad-hoc mode works. |
| `stress_test.scenarios: []` | Valid — no named scenarios available. |
| Duplicate scenario names | `ConfigurationError` at config load (Pydantic validator) |
| Scenario with `start >= end` | `ConfigurationError` at config load (Pydantic validator) |
| Scenario name with invalid chars | `ConfigurationError` at config load (Pydantic validator) |
| More than 50 scenarios configured | Valid at config load; `--run-all-scenarios` CLI rejects at 50 ceiling |

---

## Error Handling Matrix

| Error Condition | Classification | Recovery Action |
|---|---|---|
| Strategy name fails regex validation | `StressTestError` | Immediate reject before any DB access. CLI shows pattern. |
| Strategy not found in Registry DB | `StressTestError` | List available strategies. |
| Strategy has ineligible status | `StressTestError` | State which statuses are allowed. |
| Strategy's `optimized_parameters` is NULL/invalid JSON | `StressTestError` | Suggest running a sweep first. |
| Symbol fails regex validation | `StressTestError` | List invalid symbols. |
| Bar size not in `VALID_BAR_SIZES` | `StressTestError` | List valid options. |
| Start date >= end date | `StressTestError` | State requirement. |
| Parquet data unavailable (any scenario) | `DataNotAvailableError` | Batch report all missing with download commands. |
| Partial data coverage (date range partially available) | `DataNotAvailableError` | Report available vs requested range. |
| Empty scenarios list to `run_scenarios()` | `StressTestError` | State that at least one scenario is required. |
| Scenarios list exceeds 50 entries | `StressTestError` | State 50 maximum. |
| VectorbtAdapter produces zero trades | Informational (WARNING) | Record result with `num_trades=0`, metrics as None. Continue. |
| VectorbtAdapter raises exception | Per-scenario | Log ERROR, raise `StressTestError` with diagnostic. |
| SQLite INSERT fails | Per-result (non-fatal) | Log ERROR, set `persisted=False` on result, return result to caller. |
| Registry DB file missing/corrupt | `StressTestError` | Suggest path and running a sweep. |
| Named scenario not found in config | `StressTestError` | List available scenario names. |
| `--run-all-scenarios` with >50 configured | `StressTestError` | State 50 ceiling. |
| `--run-all-scenarios` with 0 configured | Informational | Print INFO, exit code 0. |
| `--compare` with no prior results | Informational | Print INFO, exit code 0. |

### New Exception Classes (in `src/core/errors.py`)

```python
class StressTestError(Exception):
    """Raised for non-recoverable stress test failures.

    Covers: invalid strategy, invalid inputs, ineligible status,
    invalid parameters, DB access issues, scenario limit exceeded.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class DataNotAvailableError(Exception):
    """Raised when requested Parquet data does not exist or has insufficient coverage.

    Provides structured diagnostic fields for CLI rendering of download commands.
    """

    def __init__(
        self,
        message: str,
        missing_symbols: list[dict[str, str]],
    ) -> None:
        self.message: str = message
        self.missing_symbols: list[dict[str, str]] = missing_symbols
        super().__init__(message)
```

Each entry in `missing_symbols` contains:

```python
{
    "symbol": "AAPL",
    "bar_size": "5 mins",
    "requested_start": "20200201",
    "requested_end": "20200430",
    "available_start": "20210101",  # or None if no data at all
    "available_end": "20241231",    # or None
    "download_command": 'research.py download --symbols AAPL --bar-size "5 mins" --start 20200201 --end 20200430',
}
```

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: Strategy Name Validation Accepts Only Canonical Pattern

*For any* string, the strategy name validator SHALL accept it if and only if it matches `^[a-z][a-z0-9_]{0,63}$`.

**Validates: Requirements 1.6**

### Property 2: Symbol Validation Accepts Only Uppercase Alphanumeric + Dot + Underscore

*For any* string, the symbol validator SHALL accept it if and only if it matches `^[A-Z0-9._]+$`.

**Validates: Requirements 2.7**

### Property 3: Bar Size Validation Accepts Only VALID_BAR_SIZES Members

*For any* string, the bar size validator SHALL accept it if and only if the string is a member of the `VALID_BAR_SIZES` frozenset (the 25 IBKR-supported bar size strings).

**Validates: Requirements 2.8**

### Property 4: Date Range Validation Rejects Non-Strict Ordering

*For any* pair of datetimes where `start >= end`, both the CLI date validator and the Pydantic `StressScenario` model validator SHALL reject the input with a `StressTestError` or `ValidationError`.

**Validates: Requirements 2.10, 10.4**

### Property 5: Status Gate Accepts Only Allowed Statuses

*For any* strategy status string that is NOT in `{"evaluated", "agent_review"}`, the `_load_strategy_params` method SHALL raise `StressTestError`.

**Validates: Requirements 1.4**

### Property 6: Batch Data Availability Reports All Missing Symbols

*For any* set of `StressScenario` entries where a subset K of scenarios have unavailable data, the raised `DataNotAvailableError` SHALL have `missing_symbols` containing exactly K entries — one per unavailable (symbol, bar_size, date_range) combination — with no omissions.

**Validates: Requirements 4.4**

### Property 7: Single-Point Parameter Grid

*For any* valid optimized parameters dict loaded from the Registry DB, the parameter grid passed to `VectorbtAdapter.execute_vectorized()` SHALL contain exactly one entry (the fixed optimal point), never a search grid.

**Validates: Requirements 5.2**

### Property 8: Full Date Range Used (No IS/OOS Split)

*For any* stress test execution with requested `start_date` and `end_date`, the data slice passed to VectorbtAdapter SHALL span the complete range from `start_date` to `end_date` with no temporal split applied.

**Validates: Requirements 5.4**

### Property 9: Run ID Uniqueness

*For any* N invocations of `run_scenarios()` or `run_single()`, the generated `run_id` values SHALL all be distinct UUID4 strings.

**Validates: Requirements 6.4**

### Property 10: Result Model Completeness

*For any* valid `StressTestResult` produced by the runner, the following fields SHALL be non-None: `strategy_name`, `run_id`, `symbol`, `bar_size`, `sec_type`, `start_date`, `end_date`, `metrics`, `equity_curve_json`, `timestamp`. `num_trades` SHALL be >= 0.

**Validates: Requirements 6.5**

### Property 11: Strategies Table Immutability

*For any* stress test execution (single or batch), the `strategies` table in Registry DB SHALL remain byte-identical before and after execution — no INSERT, UPDATE, or DELETE is performed on that table.

**Validates: Requirements 6.6**

### Property 12: Scenario Name Uniqueness in Config

*For any* `StressTestConfig` scenario list containing two or more entries with identical `name` values, Pydantic validation SHALL fail with a `ValidationError`.

**Validates: Requirements 10.3**

### Property 13: Scenario Name Pattern Validation

*For any* string, the scenario name validator SHALL accept it if and only if it matches `^[a-zA-Z0-9_ -]{1,128}$`.

**Validates: Requirements 10.6**

---

## Testing Strategy

### Property-Based Testing (Hypothesis)

PBT is appropriate for this feature because:
- Input validators are pure functions with clear accept/reject behavior over large string/date spaces.
- The parameter grid construction is a pure transformation with universal invariants.
- The batch error aggregation logic has set-theoretic properties across input combinations.
- Hypothesis is already in use (`.hypothesis/` directory, existing property tests).

**Library**: `hypothesis` (already a project dependency)
**Minimum iterations**: 100 per property test
**Tag format**: `# Feature: cross-dataset-stress-testing, Property N: {title}`

Each correctness property above maps to a single Hypothesis test:

| Property | Generator Strategy |
|---|---|
| 1 (strategy name) | `st.text(alphabet=st.characters(), min_size=0, max_size=100)` + known-good/bad examples |
| 2 (symbol) | `st.text(alphabet=st.characters(), min_size=1, max_size=20)` |
| 3 (bar size) | `st.text(min_size=1, max_size=20)` + sample from `VALID_BAR_SIZES` |
| 4 (date range) | `st.datetimes()` pairs where start >= end |
| 5 (status gate) | `st.text(min_size=1, max_size=30)` filtered to exclude allowed statuses |
| 6 (batch availability) | `st.lists(st.booleans())` to model available/missing per scenario |
| 7 (single-point grid) | `st.dictionaries(st.text(min_size=1, max_size=20), st.floats(allow_nan=False))` |
| 8 (full range) | `st.datetimes()` pairs for start/end validation |
| 9 (run_id uniqueness) | `st.integers(min_value=1, max_value=50)` for batch size |
| 10 (result completeness) | Generated via Hypothesis composite strategy |
| 11 (immutability) | Integration property — mock DB with before/after snapshot |
| 12 (config unique names) | `st.lists(st.text(min_size=1, max_size=20))` with forced duplicates |
| 13 (scenario name) | `st.text(alphabet=st.characters(), min_size=0, max_size=200)` |

### Unit Tests (pytest)

Unit tests cover specific examples, integration points, and edge cases:

| Area | Tests |
|---|---|
| `_load_strategy_params` | Valid strategy load, missing strategy (with available list), ineligible status per value, NULL parameters, invalid JSON |
| `validate_*` functions | Boundary values for each regex, empty strings, SQL injection strings |
| `_compute_equity_curve_summary` | 1-day data, multi-year data, different bar sizes → correct daily sampling |
| `_execute_simulation` | Zero trades result, normal result, short rules present |
| `StressScenario` model | Valid construction, invalid symbol, invalid bar_size, start >= end |
| `StressTestConfig` | Empty list, valid scenarios, duplicate names, invalid name chars |
| `DataNotAvailableError` | Correct message formatting, download command generation |
| CLI argument parsing | `--symbols` splitting, empty tokens stripped, `--bar-size` with spaces |

### Integration Tests

| Scenario | Description |
|---|---|
| End-to-end ad-hoc | Strategy in mock DB → fixture Parquet → simulate → verify result + DB row |
| End-to-end named scenario | Config scenario → same flow → verify scenario_name in result |
| Multi-symbol batch | 3 symbols → 3 independent results with same run_id |
| Data unavailable | Missing Parquet → verify DataNotAvailableError with download command |
| `--compare` mode | Pre-seeded results → verify formatted output includes original OOS baseline |
| Concurrent writes | Two sequential runs → both succeed (WAL mode, unique run_ids) |
| Strategies table unchanged | Assert strategies table row identical before/after stress test |

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Closed Bars Only | N/A | Research-path stress testing. Reads historical Parquet data (already closed bars). No live bar access. |
| ☐ 1-Minute Atomic Baseline | N/A | No bar aggregation in this feature. Data comes pre-aggregated from ParquetStore at requested bar_size. |
| ☐ UTC Normalization | PASS | All timestamps in results use ISO 8601 UTC (`datetime.now(UTC).isoformat()`). Start/end dates converted to UTC-aware datetimes before any comparison. |
| ☐ Contiguous Index | N/A | Reads from ParquetStore which guarantees contiguity. StressTestRunner does not modify DataFrame index. |
| ☐ Parquet Filename Metadata | N/A | This feature reads from ParquetStore but never writes Parquet files. |
| ☐ Cross-Timeframe Verification | N/A | No bar aggregation performed. Single bar_size per scenario. |
| ☐ Staleness Guard | N/A | Research path — no live data feeds. |

## Risk & Execution Safety Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Janus Inbound / Direct Outbound | N/A | Research-path only. No TWS connection, no janus queue. |
| ☐ 3-Policy Order Lifecycle | N/A | No orders submitted. |
| ☐ GTC Bracket Children | N/A | No orders submitted. |
| ☐ 10-Gate Risk Matrix | N/A | No orders submitted. |
| ☐ Signal Freshness Windows | N/A | No live signal processing. |
| ☐ No-Fly Zone (Close) | N/A | No live trading. |
| ☐ Daily Strategy Wake | N/A | No live scheduling. |
| ☐ Write-Ahead Order Audit | N/A | No orders submitted. |
| ☐ PermId Tracking | N/A | No orders submitted. |
| ☐ Decimal Money Path | N/A | Uses float64 metrics from signal/indicator layer. No live monetary calculations. |

---

## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture does not preclude scaling to 100+)
- Maximum concurrent strategies: 10 (same scalability principle)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS

### Technology Constraints Verified
- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform compatible (Windows + Linux VPS). `pathlib.Path` for all paths. No OS-specific code.
- [x] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [x] YAML for configuration (no etcd, no Consul, no config servers)
- [x] asyncio for concurrency — N/A (synchronous research path)
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [x] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [x] Telegram for notifications — N/A (research path, no notifications)
- [x] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [x] No abstract factory patterns — `StressTestRunner` is a plain class, no polymorphism
- [x] No plugin discovery mechanisms — direct construction of `VectorbtAdapter` and `MetricsCalculator`
- [x] No generic middleware chains — explicit sequential scenario loop
- [x] No event bus abstractions — direct method calls
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — N/A (research path)
- [x] No interfaces with single implementation — `StressTestRunner` is concrete, no ABC
