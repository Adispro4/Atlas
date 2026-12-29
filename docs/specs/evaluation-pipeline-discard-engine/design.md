# Design Document — Evaluation Pipeline & Discard Engine

## Overview

The Evaluation Pipeline is a research-path-only orchestrator that applies a chain of binary pass/discard evaluators to strategy candidates produced by the upstream SweepEngine. It lives entirely within `src/backtest/evaluation.py` — co-locating the ABC, concrete evaluators, pipeline orchestrator, and discard engine in a single module.

The design enforces three principles:
1. **Uniform evaluation** — all evaluators participate equally in an OR-gate chain. No special-casing, no short-circuits.
2. **Complete diagnostics** — every evaluator runs for every candidate regardless of intermediate results, producing a full diagnostic record.
3. **Fail-safe archival** — discarded strategies are moved (never deleted) with validated metadata JSON. DB updates are transactional.

A prerequisite retrofit (Pre-Task 0) adds `data_start_date` and `data_end_date` to `SweepMetadata` and the Strategy Registry DB `metrics_json`, ensuring the evaluation pipeline can populate `is_period`/`oos_period` in discard metadata with the actual screening date boundaries.

Two input paths converge on the same evaluator chain:
- **Quick path**: `SweepOutput` directly from `SweepEngine.run_sweep()` → iterate `PerformanceProfile` objects.
- **Standalone path**: Query Strategy Registry DB by name → reconstruct metrics from `metrics_json` (or re-run from ParquetStore if insufficient).

---

## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/backtest/vectorbt_screener.py` | `SweepOutput` (ranked candidates with IS/OOS metrics + data date range) | Direct Python return value from `SweepEngine.run_sweep()` | `SweepOutput` Pydantic model (includes `data_start_date`, `data_end_date` in metadata) |
| `src/core/config.py` | Evaluation config (metric list, thresholds) | Constructor injection via `BacktestConfig` | Extended `BacktestConfig` Pydantic model |
| `research/strategy_registry.sqlite` | Stored metrics for standalone re-evaluation | SQLite SELECT query | JSON string in `metrics_json` column |
| `src/data/historical/parquet_store.py` | OOS data slice for metric reconstruction | Direct method call (`ParquetStore.read()`) | `pd.DataFrame` (canonical OHLCV) |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `research/strategy_registry.sqlite` | Status update + evaluation results | SQLite UPDATE within transaction | `status` TEXT, `metrics_json` TEXT (JSON with `"evaluation"` key) |
| `src/strategy/.failed_strategies/` | Archived strategy files + metadata JSON | `shutil.move()` + file write | `.py` file + `{name}_metadata.json` |
| `research.py` CLI | Evaluation summary for display | Return value from pipeline | `BatchEvaluationResult` Pydantic model |
| Future Feature 3.5 (Reporting) | Evaluation results for report generation | Read from Registry DB `metrics_json["evaluation"]` | JSON dict |
| Future Feature 7.1 (AI Generation) | Discard reasons for refinement feedback | Read from `_metadata.json` in `.failed_strategies/` | JSON file |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `strategies.status` | UPDATE to `"evaluated"` or `"discarded"` | Evaluation decision |
| `strategy_registry.sqlite` | `strategies.metrics_json` | UPDATE (merge `"evaluation"` key) | Every evaluation run |
| `src/strategy/.failed_strategies/` | `{name}.py` + `{name}_metadata.json` | CREATE (move + write) | Strategy discarded |

---

## Module Architecture

### File Layout

| File | Action | Contents |
|------|--------|----------|
| `src/backtest/evaluation.py` | CREATE | `AbstractStrategyEvaluator` ABC, `ZeroSharpeEvaluator`, `SharpeRatioEvaluator`, `MaxDrawdownEvaluator`, `EvaluationPipeline`, `DiscardEngine`, `EVALUATOR_REGISTRY` dict, Pydantic result models |
| `src/core/config.py` | MODIFY | Add `evaluation_metrics` and `evaluator_thresholds` fields to `BacktestConfig` |
| `src/core/errors.py` | MODIFY | Add `EvaluationError` exception class |
| `research.py` | MODIFY | Add `evaluate` subcommand, wire auto-evaluate after sweep |
| `src/backtest/__init__.py` | MODIFY | Export new public symbols |

### Class Hierarchy

```
abc.ABC
└── AbstractStrategyEvaluator (2-method ABC: metric_name property + evaluate method)
    ├── ZeroSharpeEvaluator
    ├── SharpeRatioEvaluator
    └── MaxDrawdownEvaluator

EvaluationPipeline (orchestrator — owns evaluator instances + DiscardEngine)
DiscardEngine (file move + metadata JSON generation)
```

### Module-Level Registry

```python
EVALUATOR_REGISTRY: dict[str, type[AbstractStrategyEvaluator]] = {
    "zero_sharpe": ZeroSharpeEvaluator,
    "sharpe": SharpeRatioEvaluator,
    "max_drawdown": MaxDrawdownEvaluator,
}
```

---

## Function & Method Signatures

### AbstractStrategyEvaluator (ABC)

```python
class AbstractStrategyEvaluator(abc.ABC):
    """Base class for all strategy evaluators.

    Two-method interface: metric_name identifies the evaluator,
    evaluate() makes the binary discard decision.
    """

    @property
    @abc.abstractmethod
    def metric_name(self) -> str:
        """Unique identifier for this evaluator (matches config key)."""
        ...

    @abc.abstractmethod
    def evaluate(
        self,
        in_sample_metrics: dict[str, float | None],
        out_of_sample_metrics: dict[str, float | None],
    ) -> bool:
        """Return True if strategy SHOULD BE DISCARDED."""
        ...
```

### ZeroSharpeEvaluator

```python
class ZeroSharpeEvaluator(AbstractStrategyEvaluator):
    """Discards candidates with non-positive or NaN OOS Sharpe."""

    @property
    def metric_name(self) -> str:
        return "zero_sharpe"

    def evaluate(
        self,
        in_sample_metrics: dict[str, float | None],
        out_of_sample_metrics: dict[str, float | None],
    ) -> bool:
        """Return True (discard) if OOS Sharpe <= 0 or NaN."""
        ...
```

### SharpeRatioEvaluator

```python
class SharpeRatioEvaluator(AbstractStrategyEvaluator):
    """Discards candidates with excessive IS→OOS Sharpe degradation."""

    def __init__(self, threshold: float = 0.35) -> None:
        self._threshold = threshold

    @property
    def metric_name(self) -> str:
        return "sharpe_degradation"

    @property
    def threshold(self) -> float:
        return self._threshold

    def evaluate(
        self,
        in_sample_metrics: dict[str, float | None],
        out_of_sample_metrics: dict[str, float | None],
    ) -> bool:
        """Return True (discard) if (IS - OOS) / IS > threshold.

        Returns False (pass) if IS_Sharpe <= 0 to avoid division-by-zero.
        """
        ...
```

### MaxDrawdownEvaluator

```python
class MaxDrawdownEvaluator(AbstractStrategyEvaluator):
    """Discards candidates where OOS drawdown exceeds a multiple of IS drawdown."""

    def __init__(self, threshold: float = 1.5) -> None:
        self._threshold = threshold

    @property
    def metric_name(self) -> str:
        return "max_drawdown_ratio"

    @property
    def threshold(self) -> float:
        return self._threshold

    def evaluate(
        self,
        in_sample_metrics: dict[str, float | None],
        out_of_sample_metrics: dict[str, float | None],
    ) -> bool:
        """Return True (discard) if abs(OOS_MaxDD) > threshold * abs(IS_MaxDD).

        Returns False (pass) if IS_MaxDD == 0.
        """
        ...
```

### EvaluationPipeline

```python
class EvaluationPipeline:
    """Orchestrates evaluator execution, registry updates, and archival."""

    def __init__(
        self,
        config: BacktestConfig,
        registry_db_path: Path,
        strategy_dir: Path,
        archive_dir: Path,
        parquet_store: ParquetStore | None = None,
    ) -> None:
        """Initialize pipeline. Instantiates evaluators, validates config, opens DB.

        Raises:
            ConfigurationError: If evaluation_metrics is empty or contains unknown names.
            EvaluationError: If registry DB is unreachable.
        """
        ...

    def evaluate_sweep(self, sweep_output: SweepOutput) -> BatchEvaluationResult:
        """Evaluate all candidates from a SweepOutput (quick path).

        Parameters
        ----------
        sweep_output : SweepOutput
            Output from SweepEngine.run_sweep().

        Returns
        -------
        BatchEvaluationResult
            Summary of all evaluation decisions.
        """
        ...

    def evaluate_strategy(self, strategy_name: str) -> EvaluationResult:
        """Evaluate a single strategy from the registry (standalone path).

        Parameters
        ----------
        strategy_name : str
            Name of the strategy in the registry DB.

        Returns
        -------
        EvaluationResult
            Evaluation decision for this strategy.

        Raises
        ------
        EvaluationError
            If metrics cannot be reconstructed and ParquetStore is unavailable.
        """
        ...

    def evaluate_all_screened(self) -> BatchEvaluationResult:
        """Evaluate all strategies with status 'screened' in the registry.

        Returns
        -------
        BatchEvaluationResult
            Summary of all evaluation decisions.
        """
        ...

    def _run_evaluator_chain(
        self,
        strategy_name: str,
        source_hash: str,
        is_metrics: dict[str, float | None],
        oos_metrics: dict[str, float | None],
    ) -> EvaluationResult:
        """Execute all evaluators, collect results, determine verdict."""
        ...

    def _classify_nan_reason(
        self,
        oos_metrics: dict[str, float | None],
    ) -> str | None:
        """Classify NaN Sharpe cause before evaluator chain.

        Returns None if Sharpe is not NaN.
        Returns one of: "ZERO_TRADES", "DIV_BY_ZERO", "ZERO_VARIANCE".
        """
        ...

    def _update_registry(
        self,
        strategy_name: str,
        result: EvaluationResult,
    ) -> bool:
        """Update strategy status and metrics_json in registry DB.

        Uses a single SQLite transaction. Returns True if persisted.
        """
        ...
```

### DiscardEngine

```python
class DiscardEngine:
    """Handles file archival and metadata JSON generation for discarded strategies."""

    def __init__(
        self,
        strategy_dir: Path,
        archive_dir: Path,
    ) -> None:
        """Initialize with source and archive directories.

        Creates archive_dir if it does not exist.
        """
        ...

    def archive_strategy(
        self,
        strategy_name: str,
        source_hash: str,
        parameters: dict[str, float],
        is_metrics: dict[str, float | None],
        oos_metrics: dict[str, float | None],
        evaluation_results: dict[str, EvaluatorOutcome],
        discard_reason: str,
        nan_reason: str | None = None,
        is_period: str,
        oos_period: str,
    ) -> None:
        """Move strategy file to archive and write metadata JSON.

        Handles:
        - Missing source file (metadata-only, log WARNING)
        - Name collisions (append unix epoch suffix)
        - Pydantic validation failure (log ERROR, skip metadata write)
        - FileNotFoundError during move (log WARNING, continue)
        - Permission errors during move (log ERROR, write metadata anyway)
        """
        ...
```

---

## Pydantic Data Schemas

### Configuration Extension (in `src/core/config.py`)

```python
class BacktestConfig(BaseModel):
    """Backtesting engine configuration — extended with evaluation fields."""

    model_config = {"frozen": True}

    # Existing fields...
    default_slippage_bps: int = Field(default=2, ge=0)
    transaction_cost_model: str = "tiered"
    oos_split_ratio: float = Field(default=0.3, gt=0, lt=1)
    data_split_method: str = "temporal"
    transaction_costs: dict[str, TransactionCostConfig] = Field(default_factory=dict)

    # New evaluation fields
    evaluation_metrics: list[str] = Field(
        default_factory=lambda: ["zero_sharpe", "sharpe", "max_drawdown"]
    )
    evaluator_thresholds: dict[str, float] = Field(
        default_factory=lambda: {
            "sharpe_degradation_limit": 0.35,
            "max_drawdown_ratio_limit": 1.5,
        }
    )

    @field_validator("evaluation_metrics")
    @classmethod
    def _validate_evaluation_metrics_not_empty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError(
                "evaluation_metrics cannot be empty — at least one evaluator must be configured"
            )
        return v
```

### Result Models (in `src/backtest/evaluation.py`)

```python
class EvaluatorOutcome(BaseModel):
    """Result from a single evaluator for a single candidate."""

    model_config = {"frozen": True}

    metric_name: str
    passed: bool  # True = pass (strategy OK), False = discard
    computed_value: float | None = None
    threshold: float | None = None
    nan_reason: str | None = None
    error: str | None = None  # Non-None if evaluator raised


class EvaluationResult(BaseModel):
    """Evaluation outcome for a single strategy candidate."""

    model_config = {"frozen": True}

    strategy_name: str
    decision: str  # "pass" | "discard"
    discard_reason: str | None = None
    nan_reason: str | None = None
    evaluator_results: dict[str, EvaluatorOutcome]
    persisted: bool = False


class BatchEvaluationResult(BaseModel):
    """Evaluation outcome for a batch of candidates."""

    model_config = {"frozen": True}

    results: list[EvaluationResult]
    total_evaluated: int
    total_passed: int
    total_discarded: int
    sweep_metadata: SweepMetadata | None = None


class DiscardMetadata(BaseModel):
    """Validated metadata written to {name}_metadata.json for discarded strategies."""

    model_config = {"frozen": True}

    source_hash: str
    parameters: dict[str, float]
    is_metrics: dict[str, float | None]
    oos_metrics: dict[str, float | None]
    evaluation_results: dict[str, EvaluatorOutcome]
    discard_reason: str
    nan_reason: str | None = None
    discard_timestamp: str
    is_period: str
    oos_period: str
```

---

## Thread Boundary Compliance

**N/A — Research path only.**

This feature runs exclusively in `research.py` — a synchronous, single-threaded CLI process. No janus queues, no asyncio event loop, no ibapi thread bridge. All operations (SQLite access, file I/O, computation) occur sequentially in the main thread.

---

## Database/Ledger Schemas

### Strategy Registry DB — No Schema Changes

The existing `strategies` table schema is sufficient. No new columns are added. Evaluation results are merged into the existing `metrics_json` TEXT column as a JSON key.

```sql
-- Existing table (no modification)
CREATE TABLE IF NOT EXISTS strategies (
    strategy_name TEXT PRIMARY KEY,
    source_hash TEXT NOT NULL,
    optimized_parameters TEXT NOT NULL,
    oos_split_ratio REAL NOT NULL,
    oos_bar_count INTEGER NOT NULL,
    is_bar_count INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'screened',
    metrics_json TEXT NOT NULL,
    selected_sizing_rule TEXT,
    sizing_parameters TEXT,
    sizing_adjusted_metrics TEXT
);
```

### metrics_json Extension (JSON structure within TEXT column)

After evaluation, `metrics_json` contains:

```json
{
  "is_metrics": { "sharpe": 1.2, "max_drawdown": -0.15, ... },
  "oos_metrics": { "sharpe": 0.8, "max_drawdown": -0.22, ... },
  "evaluation": {
    "decision": "pass",
    "nan_reason": null,
    "evaluator_results": {
      "zero_sharpe": { "passed": true, "computed_value": 0.8 },
      "sharpe_degradation": { "passed": true, "computed_value": 0.33, "threshold": 0.35 },
      "max_drawdown_ratio": { "passed": true, "computed_value": 1.47, "threshold": 1.5 }
    }
  }
}
```

### DB Update Transaction Pattern

```python
def _update_registry(self, strategy_name: str, result: EvaluationResult) -> bool:
    """Single transaction for status + metrics_json update."""
    conn = sqlite3.connect(self._registry_db_path)
    try:
        with conn:
            cursor = conn.execute(
                "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
                (strategy_name,),
            )
            row = cursor.fetchone()
            if row is None:
                logger.warning("Strategy %r not in registry — skipping DB update", strategy_name, extra=_DOMAIN)
                return False
            existing = json.loads(row[0])
            existing["evaluation"] = result.model_dump(mode="json", exclude={"strategy_name", "persisted"})
            # Status string is the default for manual/direct invocations.
            # Feature 3.8 (Pipeline Orchestrator) may override to "agent_review"
            # when invoked by the AI generation loop (spec_phase_issues #25).
            new_status = "evaluated" if result.decision == "pass" else "discarded"
            conn.execute(
                "UPDATE strategies SET status = ?, metrics_json = ? WHERE strategy_name = ?",
                (new_status, json.dumps(existing), strategy_name),
            )
        return True
    except sqlite3.Error as exc:
        logger.error("Registry DB update failed for %r: %s", strategy_name, exc, extra=_DOMAIN)
        return False
    finally:
        conn.close()
```

---

## Configuration Schema

### New config.yaml keys (under `backtest:`)

```yaml
backtest:
  # ... existing keys ...
  evaluation_metrics:
    - zero_sharpe
    - sharpe
    - max_drawdown
  evaluator_thresholds:
    sharpe_degradation_limit: 0.35
    max_drawdown_ratio_limit: 1.5
```

### Behavior

| Config State | Behavior |
|---|---|
| Keys absent from YAML | Use defaults: `["zero_sharpe", "sharpe", "max_drawdown"]` and `{"sharpe_degradation_limit": 0.35, "max_drawdown_ratio_limit": 1.5}` |
| `evaluation_metrics: []` (explicitly empty) | Raise `ConfigurationError` at boot via Pydantic validator |
| Unknown evaluator name in list | Raise `ConfigurationError` at `EvaluationPipeline.__init__()` |
| Missing threshold for a configured evaluator | Raise `ConfigurationError` at `EvaluationPipeline.__init__()` |

---

## Error Handling Matrix

| Error Condition | Classification | Recovery Action |
|---|---|---|
| Unknown evaluator name in config | `ConfigurationError` | Fail-fast at pipeline init. Process exits. |
| Empty `evaluation_metrics` list | `ConfigurationError` (via Pydantic validator) | Fail-fast at config load. |
| Registry DB unreachable at init | `EvaluationError` | Fail-fast at pipeline init. |
| Single evaluator raises exception | Transient (per-evaluator) | Log ERROR, mark evaluator result as `"error"`, continue chain. |
| Strategy not in registry (quick path) | Informational | Log WARNING, skip DB update, `persisted=False`. |
| Metrics JSON insufficient (missing required fields) | Per-candidate | Raise structured `EvaluationError` with available_metrics dict, missing_metrics list, strategy_name, and metrics_timestamp. Pipeline does NOT re-execute the strategy. CLI prints diagnostic with re-sweep instruction. |
| MetricsProfile validation failure | Per-candidate | Log ERROR, skip evaluation for that candidate. |
| Strategy .py file missing (discard) | Informational | Log WARNING, write metadata JSON only. |
| File already exists in archive | Collision | Append `_{unix_epoch}` suffix. |
| `FileNotFoundError` during move | Concurrent move | Log WARNING, proceed to metadata. |
| Permission error during move | System | Log ERROR, write metadata anyway. |
| Pydantic validation of `DiscardMetadata` fails | Per-candidate | Log ERROR with details, skip metadata write, continue. |
| SQLite transaction failure | Per-candidate | Rollback (automatic with context manager), `persisted=False`. |

### New Exception Class

```python
# In src/core/errors.py
class EvaluationError(Exception):
    """Raised for non-recoverable evaluation pipeline failures.

    Covers: unreachable registry DB, insufficient stored metrics,
    and invalid configuration that passes Pydantic but fails pipeline
    validation (e.g., unknown evaluator name).

    When raised for insufficient metrics, includes structured diagnostic
    fields for downstream UI rendering (dashboard card with available/missing
    metrics and re-sweep action button).
    """

    def __init__(
        self,
        message: str,
        available_metrics: dict[str, float | None] | None = None,
        missing_metrics: list[str] | None = None,
        strategy_name: str | None = None,
        metrics_timestamp: str | None = None,
    ) -> None:
        self.message: str = message
        self.available_metrics: dict[str, float | None] | None = available_metrics
        self.missing_metrics: list[str] | None = missing_metrics
        self.strategy_name: str | None = strategy_name
        self.metrics_timestamp: str | None = metrics_timestamp
        super().__init__(message)
```

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

### Property 1: ZeroSharpe Binary Classification

*For any* OOS metrics dictionary where sharpe is a float or NaN, the ZeroSharpeEvaluator SHALL return `True` (discard) if and only if the sharpe value is ≤ 0, NaN, or None.

**Validates: Requirements 1.2, 1.3, 1.4**

### Property 2: OR-Gate Composition

*For any* list of evaluator boolean results, the pipeline's final decision SHALL be "discard" if and only if at least one evaluator returns `True`.

**Validates: Requirements 2.3, 2.4**

### Property 3: Complete Evaluator Execution

*For any* candidate and any set of N configured evaluators, the pipeline's `evaluator_results` dict SHALL contain exactly N entries — one per evaluator — regardless of intermediate discard signals.

**Validates: Requirements 2.5**

### Property 4: Sharpe Degradation Formula

*For any* IS/OOS Sharpe pair where IS_Sharpe > 0 and both are finite, the SharpeRatioEvaluator SHALL return `True` if and only if `(IS_Sharpe - OOS_Sharpe) / IS_Sharpe > threshold`. When IS_Sharpe ≤ 0, it SHALL always return `False`.

**Validates: Requirements 3.1, 3.2**

### Property 5: Max Drawdown Ratio Formula

*For any* IS/OOS max_drawdown pair where IS_MaxDD ≠ 0 and both are finite, the MaxDrawdownEvaluator SHALL return `True` if and only if `abs(OOS_MaxDD) > threshold * abs(IS_MaxDD)`. When IS_MaxDD == 0, it SHALL always return `False`.

**Validates: Requirements 4.1, 4.2**

### Property 6: Discard Metadata Completeness

*For any* discarded strategy, the generated `DiscardMetadata` model SHALL pass Pydantic validation, confirming the presence of all required fields: `source_hash`, `parameters`, `is_metrics`, `oos_metrics`, `evaluation_results`, `discard_reason`, `discard_timestamp`, `is_period`, `oos_period`.

**Validates: Requirements 5.3, 5.6**

### Property 7: Metrics JSON Merge Roundtrip

*For any* valid existing `metrics_json` content and any valid `EvaluationResult`, merging the evaluation key into the JSON and deserializing SHALL preserve both the original metrics AND the evaluation results without data loss.

**Validates: Requirements 6.3, 8.2**

### Property 8: Batch Result Cardinality Invariant

*For any* `SweepOutput` with N `PerformanceProfile` results, the returned `BatchEvaluationResult` SHALL have `total_evaluated == N` and `total_passed + total_discarded == N` and `len(results) == N`.

**Validates: Requirements 7.4, 11.1, 11.2**

### Property 9: Config Validation Rejects Unknown Evaluators

*For any* `evaluation_metrics` list containing a string not present in `EVALUATOR_REGISTRY` keys, pipeline initialization SHALL raise `ConfigurationError`.

**Validates: Requirements 9.3**

### Property 10: Strategy Name Validation

*For any* string, the CLI strategy name validator SHALL accept it if and only if it matches `^[a-z][a-z0-9_]{0,63}$`.

**Validates: Requirements 10.5**

### Property 11: Exception Isolation

*For any* evaluator that raises an arbitrary exception during `evaluate()`, the pipeline SHALL catch the exception, record `error` status for that evaluator, and still produce results for all remaining evaluators and candidates.

**Validates: Requirements 13.1**

### Property 12: OOS Bar Count Ceiling

*For any* stored `oos_bar_count` value and any ParquetStore dataset with more bars than that count, the reconstructed OOS slice SHALL contain at most `oos_bar_count` bars.

**Validates: Requirements 8.4**

---

## Testing Strategy

### Property-Based Testing (Hypothesis)

PBT is appropriate for this feature because:
- The evaluators are pure functions with clear input/output behavior
- The OR-gate logic, formula computation, and validation logic all have universal properties over input spaces
- Hypothesis is already in use in this project (`.hypothesis/` directory exists)

**Library**: `hypothesis` (already a project dependency)
**Minimum iterations**: 100 per property test
**Tag format**: `# Feature: evaluation-pipeline-discard-engine, Property N: {title}`

Each correctness property above maps to a single Hypothesis test. Generators will produce:
- Random `MetricsProfile`-shaped dicts with varying sharpe/drawdown/NaN patterns
- Random evaluator result combinations (lists of bools)
- Random config lists with known-good and known-bad evaluator names
- Random strategy names covering valid/invalid character sets

### Unit Tests (pytest)

Unit tests cover specific examples, edge cases, and integration points:

| Area | Tests |
|---|---|
| ZeroSharpeEvaluator | NaN with zero trades, NaN with insufficient data, NaN with degenerate edge, exactly 0.0 sharpe, negative sharpe, positive sharpe |
| SharpeRatioEvaluator | Threshold boundary (0.35 exactly), IS=0 guard, IS negative guard |
| MaxDrawdownEvaluator | Threshold boundary (1.5 exactly), IS=0 guard, both negative values |
| EvaluationPipeline | Config loading, evaluator instantiation, DB connection failure |
| DiscardEngine | Missing file, name collision (suffix append), Pydantic validation failure, permission error |
| CLI | `evaluate --strategy`, `evaluate --all-screened`, invalid strategy name |
| Registry updates | Transaction success, transaction rollback on failure, strategy not found |

### Integration Tests

| Scenario | Description |
|---|---|
| End-to-end quick path | `SweepOutput` → pipeline → DB updated + files archived |
| End-to-end standalone | Registry entry → pipeline → DB updated |
| Auto-evaluate from sweep | `research.py sweep` → automatic evaluation invocation |
| Re-evaluation with new thresholds | Change config → re-evaluate → different outcome |

---

## Timeline & Data Integrity Verification Checklist

| Check | Status | Justification |
|---|---|---|
| ☐ Closed Bars Only | N/A | Research-path evaluation. Does not receive live bar data. OOS reconstruction uses stored historical data (already closed bars). |
| ☐ 1-Minute Atomic Baseline | N/A | No bar aggregation in this feature. OOS data comes pre-aggregated from ParquetStore. |
| ☐ UTC Normalization | PASS | All timestamps in metadata JSON use ISO 8601 UTC format. `discard_timestamp` generated via `datetime.now(UTC).isoformat()`. |
| ☐ Contiguous Index | N/A | Evaluation operates on computed metrics (floats), not raw DataFrames. ParquetStore guarantees contiguity for reconstruction path. |
| ☐ Parquet Filename Metadata | N/A | This feature reads from ParquetStore but never writes Parquet files. |
| ☐ Cross-Timeframe Verification | N/A | No bar aggregation performed. |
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
| ☐ Decimal Money Path | N/A | Evaluation uses float64 metrics from the signal/indicator layer. No live monetary calculations. |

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
- [x] Cross-platform compatible (Windows + Linux VPS). `shutil.move()` for cross-filesystem safety. `pathlib.Path` for all paths.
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
- [x] No abstract factory patterns — `EVALUATOR_REGISTRY` is a plain dict literal with 3 entries
- [x] No plugin discovery mechanisms — explicit dict mapping, no `importlib`
- [x] No generic middleware chains — explicit sequential evaluator loop
- [x] No event bus abstractions — direct method calls
- [x] No ORM layers — raw SQLite with explicit SQL statements
- [x] No multi-broker abstractions — N/A (research path)
- [x] `AbstractStrategyEvaluator` has 3 concrete implementations TODAY (architecturally mandated exception)
