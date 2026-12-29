# Design Document

## Feature 3.8: Research Pipeline Orchestrator

---

## Overview

`ResearchPipeline` is a **composition layer** in `src/backtest/pipeline.py`. It owns instances of the six existing research engines and chains them into an end-to-end validation workflow: `validate → sweep → stress test → Zipline → evaluate → (optional sensitivity) → persist`. It adds no simulation logic of its own — every computational step delegates to the canonical engine that already implements it.

Two consumers:

| Consumer | Entry | Needs |
|---|---|---|
| Feature 7.1 (AI Strategy Generation) | `ResearchPipeline.run_full(...)` | One call, one frozen `PipelineResult`, typed exceptions, no stdout |
| Operator | `research.py pipeline ...` | CLI parity plus a printed summary |
| Feature 6.2 (Dashboard) | `pipeline_runs` / `pipeline_candidates` tables | Queryable run history |

Three design commitments shape everything below:

1. **Composition, zero duplication.** `ResearchPipeline` subclasses nothing. Inheritance depth is `object → ResearchPipeline` (depth 1).
2. **All heavy setup at construction.** Zipline compatibility, engine instantiation, DDL, registry probe happen exactly once in `__init__`. The `run_*` methods contain zero config parsing, zero file reads for configuration, zero table-existence checks.
3. **One authoritative registry write per run.** Per-candidate results accumulate in memory and land in `pipeline_candidates`; the `strategies` table receives exactly one write, for the decisive candidate, with the source-mapped status.

### Verified-Source Corrections to the Decision Ledger

Three items in the approved ledger did not survive contact with the source. Each is called out here rather than silently worked around.

| # | Ledger statement | Verified reality | Design response |
|---|---|---|---|
| C1 | "Metric keys from `metrics.py METRIC_REGISTRY`: `sharpe_ratio sortino_ratio calmar_ratio` …" | `METRIC_REGISTRY` keys are the **short** names (`sharpe`, `sortino`, `calmar`, `max_drawdown`, …). `sharpe_ratio` etc. are the *function* names. Keys align 1:1 with `MetricWeights` field names. | `WinnerSelectionConfig.metric` is validated against the short-name key set. Documented in Configuration Schema. |
| C2 | Q11: "winner score computed from Zipline **OOS** metrics" | `ZiplinePortfolioEngine.run()` returns `PortfolioSimResult.per_strategy_metrics` computed over the **full** simulated range. It records `is_bar_count`/`oos_bar_count` in the registry but never emits a separate OOS metric dict. No OOS-only Zipline metrics exist to read. | Winner score is computed from `per_strategy_metrics[strategy_name]` — the authoritative Zipline metrics for the candidate over the simulated range. Sweep OOS metrics remain the evaluation input. Stated explicitly in §Winner Selection. |
| C3 | File layout omits `vectorbt_screener.py` | `SweepEngine.run_sweep()` reads `strategy_class.parameter_space` directly. Requirement 10 (`run_sweep_with_reference`) cannot inject an augmented grid without either monkey-patching (forbidden), a runtime subclass (would push inheritance to depth 3), or a new optional parameter. | **RESOLVED (Q13)** — add `parameter_space_override: ParameterSpace \| None = None` to `run_sweep()`. Backward compatible, one branch, same additive pattern as Q2/Q3/Q10. `src/backtest/vectorbt_screener.py` is now in the approved modified-file list. |

Four requirement clauses are refined where they conflict with verified signatures (Req 6.1, 9.1, 10.2, 15.1) — see §Requirement Refinements.

---

## Architecture

### Global System Integration Matrix

#### Upstream Dependencies (what feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| `src/core/config.py` | `SystemConfig` (incl. new `PipelineConfig`) | Constructor injection | Frozen Pydantic model |
| `src/backtest/parameter_sweep.py` | `SweepConfig` | Constructor injection | Frozen Pydantic model |
| `src/data/historical/parquet_store.py` | `ParquetStore` handle | Constructor injection | Object |
| `src/backtest/zipline_bundle_ingest.py` | `ZiplineBundleIngest` handle | Constructor injection | Object |
| `src/backtest/zipline_bundle_ingest.py` | Zipline compat verdict | `check_compatibility()` — **once** in `__init__` | `dict[str, object]` |
| `src/backtest/vectorbt_screener.py` | Sweep output paths | `SweepEngine.run_sweep(verbose=True)` | `dict[str, Path]` → JSON on disk |
| Sweep JSON on disk | Candidate profiles | `SweepOutput.model_validate_json()` | Frozen Pydantic model |
| `src/backtest/stress_test.py` | Regime metrics | `StressTestRunner.run_single(params_override=...)` | `StressTestResult` (frozen) |
| `src/backtest/zipline_portfolio_engine.py` | Authoritative metrics | `ZiplinePortfolioEngine.run(persist=False)` | `PortfolioSimResult` (dataclass) |
| `src/backtest/evaluation.py` | Evaluator classes + pipeline | `EVALUATOR_REGISTRY`, `EvaluationPipeline` | Classes / object |
| `src/backtest/sensitivity.py` | Stability surface | `SensitivityAnalyzer.analyze()` | `SensitivityResult` (frozen) |
| `src/backtest/adhoc_builder.py` | Single-pass metrics | `AdhocBacktestRunner.run()` | `list[AdhocBacktestResult]` |
| `src/strategy/validation_gate.py` | Structural verdict | `validate_strategy()` / `validate_strategy_module()` | `ValidationResult` |
| `src/backtest/parameter_sweep.py` | Normalization + polarity | `RankingEngine.rank()` | `list[tuple[int, float]]` |
| `src/backtest/metrics.py` | Valid metric key set | `METRIC_REGISTRY` — read once in `__init__` for winner-selection validation (Q14) | `dict[str, MetricFn]` |
| `research/strategy_registry.sqlite` | `strategies` rows | Parameterized `SELECT` | SQLite rows |

#### Downstream Dependencies (what CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|---|---|---|---|
| Feature 7.1 (AI generation loop) | `PipelineResult` | Direct return value | Frozen Pydantic model |
| Feature 7.1 | `agent_report_json` slot | `pipeline_runs` column (NULL for manual) | JSON TEXT |
| `research.py` CLI layer | `PipelineResult` | Direct return value → stdout formatting | Frozen Pydantic model |
| Feature 6.2 (Dashboard) | Run + candidate history | `SELECT` on `pipeline_runs` / `pipeline_candidates` | SQLite rows |
| Feature 5.3 (Live Drift Monitor) | Baseline metrics of winner | Existing `strategies.metrics_json` read | JSON TEXT |
| Feature 5.x (activation guard) | `strategies.status`, `strategies.source` | Existing status read | TEXT |

**New interfaces this feature introduces for future consumption:** `PipelineResult`, `CandidateResult`, `PipelineStatus`, the `pipeline_runs` and `pipeline_candidates` tables, `strategies.source`, statuses `agent_review` / `abandoned`, and the `PipelineError` family.

**Circular-dependency audit:** none. `pipeline.py` imports *from* `vectorbt_screener`, `zipline_portfolio_engine`, `zipline_bundle_ingest`, `evaluation`, `stress_test`, `sensitivity`, `adhoc_builder`, `parameter_sweep`, `metrics`, `src/strategy/*`, `src/core/*`, `src/data/historical/*`. **None of those import `pipeline.py`.** The DAG `core ← indicators ← strategy ← backtest` is preserved; `pipeline.py` is a leaf of `src/backtest/`, imported only by `research.py`.

#### State Mutation Map

| State Store | Table / Key | Mutation Type | Trigger |
|---|---|---|---|
| `strategy_registry.sqlite` | `pipeline_runs` | `INSERT` (new row every run, never `REPLACE`) | End of every `run_full` / `run_from_sweep` / skip-zipline run (Req 5.1, 5.4) |
| `strategy_registry.sqlite` | `pipeline_candidates` | `INSERT` per surviving candidate | After candidate loop completes (Req 3.3, Q5) |
| `strategy_registry.sqlite` | `strategies` | `ALTER TABLE … ADD COLUMN source` — once, guarded | `__init__` DDL ensure (Req 16.2) |
| `strategy_registry.sqlite` | `strategies.status`, `.source` | **exactly one** `UPDATE` per run | Terminal status resolution (Q10, Req 16.3, 16.4) |
| `strategy_registry.sqlite` | `strategies` (full row) | `INSERT OR REPLACE` by `SweepEngine` | Sweep step — pre-existing behaviour, untouched |
| `strategy_registry.sqlite` | `stress_test_results` | `INSERT` per scenario | `StressTestRunner` with `persist=True` (pipeline passes `persist=True`; Req 19.1) |
| `strategy_registry.sqlite` | `adhoc_backtest_results` | `INSERT` | `run_adhoc()` only |
| `research/optimized_params/**` | Sweep JSON + `*_full_grid.csv` | File write | `SweepEngine.run_sweep(verbose=True)` (Q7) |
| `research/sensitivity/**` | JSON + PNG | File write | `with_sensitivity=True` only |
| `data/zipline_bundles/` | `zipline_compat_check.json` | File write | `check_compatibility()` — once at `__init__` (Q9) |

**Not mutated:** `data/live_state.sqlite`, `data/audit.sqlite`, anything under `src/live/`. The pipeline is research-side only (NFR-4.1).

### Module Architecture

| Action | File | Contents |
|---|---|---|
| **CREATE** | `src/backtest/pipeline.py` | `ResearchPipeline`, `PipelineResult`, `CandidateResult`, `PipelineStatus`, `CandidateStatus`, DDL constants, private helpers |
| **MODIFY** | `src/core/errors.py` | `+ PipelineError`, `PipelineValidationError`, `PipelineExecutionError` (Req 15.3) |
| **MODIFY** | `src/core/config.py` | `+ PipelineConfig`, `WinnerSelectionConfig`, `StressTestThresholdsConfig`; `+ fail_action` on `StressTestScenarioConfig`; `+ pipeline` field on `SystemConfig` (Q6) |
| **MODIFY** | `src/strategy/base.py` | `+ __init__(parameters)` and `parameters` property (Q4) |
| **MODIFY** | `src/backtest/stress_test.py` | `+ allowed_statuses` ctor param (Q2); `+ params_override` on `run_single()` / `run_scenarios()` (Q3) |
| **MODIFY** | `src/backtest/zipline_portfolio_engine.py` | `+ persist: bool = True` on `run()` (Q10) |
| **MODIFY** | `src/backtest/vectorbt_screener.py` | `+ parameter_space_override` on `run_sweep()` (Q13 — approved) |
| **MODIFY** | `research.py` | `+ pipeline` subcommand; `+ --full-pipeline` on `sweep` |
| **CREATE** | `tests/unit/backtest/test_pipeline.py` | Property + example + edge-case tests |
| **CREATE** | `tests/integration/backtest_pipeline/test_pipeline_e2e.py` | End-to-end and transaction-boundary tests |

**Why `PipelineResult` / `CandidateResult` live in `pipeline.py`, not `src/core/`:** these are domain models that only the orchestrator produces and only orchestrator consumers read. `src/core/` is restricted to cross-cutting primitives — errors, config, precision, types, contracts — and is forbidden from importing `src/backtest/`. Placing `PipelineResult` in `core` would either drag `SweepOutput`, `EvaluationResult`, `StressTestResult` and `SensitivityResult` into `core` (import-linter violation, since those live in `src/backtest/`) or force stringly-typed placeholders. The exception classes *are* cross-cutting primitives with no domain payload, which is exactly why they belong in `core/errors.py` alongside every other engine's error family.

#### Class Hierarchy

```
object
└── ResearchPipeline                    # composition only, depth 1

BaseModel (pydantic, exempt)
├── PipelineResult                      # frozen
├── CandidateResult                     # frozen
├── PipelineConfig                      # frozen  (src/core/config.py)
├── WinnerSelectionConfig               # frozen  (src/core/config.py)
└── StressTestThresholdsConfig          # frozen  (src/core/config.py)

Exception
└── PipelineError                       # src/core/errors.py
    ├── PipelineValidationError
    └── PipelineExecutionError
```

No new ABC. No factory. No plugin discovery. `ResearchPipeline` is the single implementation of its own concern.

#### Composition Diagram

```mermaid
graph TD
    CLI["research.py pipeline"] --> RP
    AG["Feature 7.1 agent"] --> RP
    RP["ResearchPipeline<br/>(composition root)"]

    RP --> VG["validate_strategy()"]
    RP --> SE["SweepEngine"]
    RP --> ST["StressTestRunner"]
    RP --> ZE["ZiplinePortfolioEngine"]
    RP --> EP["EvaluationPipeline"]
    RP --> SA["SensitivityAnalyzer"]
    RP --> AR["AdhocBacktestRunner"]
    RP --> RE["RankingEngine<br/>(winner scoring)"]

    SE --> PQ[("ParquetStore")]
    ST --> PQ
    ZE --> BI["ZiplineBundleIngest"]
    SA --> PQ
    AR --> PQ

    RP --> DB[("strategy_registry.sqlite<br/>pipeline_runs<br/>pipeline_candidates<br/>strategies")]
    SE --> DB
    ST --> DB
    AR --> DB
```

### Execution Flow — `run_full()`

```mermaid
flowchart TD
    A["run_full(strategy_class, symbols, ...)"] --> B{dry_run?}
    B -- yes --> B1["validate class + data + schema + bundle"] --> B2["status=dry_run_passed<br/>duration=0.0, no compute"] --> Z(["return PipelineResult"])
    B -- no --> C["validate_strategy(strategy_class)"]
    C -- "is_valid=False" --> C1(["raise PipelineValidationError"])
    C -- ok --> D["top_n = min(top_n or sweep.selection.top_n,<br/>max_zipline_candidates)"]
    D --> E["run_sweep(verbose=True) -> dict[str, Path]"]
    E -- raises --> E1["log ERROR, status=error"] --> Z
    E --> F["load + SweepOutput.model_validate_json() per path"]
    F --> G{"any candidates?"}
    G -- no --> G1["status=discarded<br/>summary='No viable candidates'"] --> Y
    G -- yes --> H{skip_zipline?}
    H -- yes --> H1["status=screened_only"] --> Y
    H -- no --> I["per symbol, per candidate rank 1..top_n:<br/>stress scenarios (params_override)"]
    I --> J{"ABANDON breach?"}
    J -- yes --> J1["candidate.status=abandoned<br/>excluded from Zipline"]
    J -- "ADVISORY breach" --> J2["log WARNING, continue"]
    J -- "data missing" --> J3["log WARNING, skip scenario"]
    J1 --> K
    J2 --> K
    J3 --> K
    K["survivors -> ZiplinePortfolioEngine.run(<br/>persist=False, weights={name:1.0})<br/>SEQUENTIALLY"]
    K -- "candidate raises" --> K1["candidate.status=error<br/>log stack trace, continue loop"]
    K --> L["evaluator OR-gate per candidate (in memory)"]
    L --> M["winner_score per WinnerSelectionConfig<br/>(passed candidates only)"]
    M --> N{with_sensitivity?}
    N -- yes --> N1["SensitivityAnalyzer.analyze()"] --> O
    N -- no --> O
    O["INSERT pipeline_candidates rows"]
    O --> P["ONE strategies UPDATE:<br/>status = source-mapped, source"]
    P --> Y["INSERT pipeline_runs row"]
    Y --> Z
```

#### Status Resolution

The precedence chain `dry_run_passed > screened_only > abandoned > error > partial_success > discarded > approved` is **not** a naive maximum over per-candidate statuses — a run with one abandoned and four approved candidates must resolve to `partial_success` (Req 3.2), not `abandoned`. The chain resolves the *mixed-failure, none-passed* case. Formal resolution order:

| Order | Condition | Status | Trace |
|---|---|---|---|
| 1 | `dry_run=True` and validation passed | `dry_run_passed` | Req 17.2 |
| 2 | `skip_zipline=True` | `screened_only` | Req 4.6, 8.2 |
| 3 | Sweep raised an exception | `error` | Req 2.12, AC-18 |
| 4 | Sweep returned zero candidates | `discarded` | Req 4.4, AC-18 |
| 5 | ≥1 candidate approved **and** ≥1 not approved | `partial_success` | Req 3.2 |
| 6 | All candidates approved | `approved` | Req 4.3 |
| 7 | All candidates abandoned | `abandoned` | Req 4.5, 16.4 |
| 8 | All candidates error | `error` | Edge case: all top-N fail Zipline |
| 9 | All candidates discarded | `discarded` | Req 4.4 |
| 10 | Mixed non-approved kinds | highest of `abandoned` > `error` > `discarded` | Precedence chain |

Rows 1–4 are terminal short-circuits that return before the candidate loop. Rows 5–10 are computed by `_resolve_status(candidate_results)`.

### Winner Selection

Only candidates whose evaluator OR-gate returned *pass* are eligible (Q11). `composite_score` from the sweep is **always** carried into `CandidateResult` and `pipeline_candidates` regardless of mode; `winner_score` separately records what actually drove selection.

| Mode | `winner_score` source | Normalization |
|---|---|---|
| `single` | `zipline_metrics[config.metric]` | Polarity sign from `sweep_config.polarity`; no min-max needed (single-axis ranking is monotonic under sign flip) |
| `weighted` (default) | `RankingEngine.rank()` over all eligible candidates' Zipline metrics | **Reuses** `RankingEngine` — same min-max + polarity + proportional re-normalization as the sweep. The throwaway SweepConfig is built with `polarity=self._sweep_config.polarity` so negative-polarity metrics (drawdown durations, volatility) rank correctly. |
| `composite_score` | `candidate.composite_score` from the sweep | None (already normalized by the sweep) |

`weighted` mode reuses `RankingEngine` by constructing a throwaway `SweepConfig(metrics=winner_weights, polarity=self._sweep_config.polarity, normalization=self._sweep_config.normalization, selection=…, pruning=…)` and calling `.rank()`. No normalization logic is reimplemented.

Metric source is `PortfolioSimResult.per_strategy_metrics[strategy_name]` per correction **C2**. Ties break on higher `composite_score`, then on lower `rank`, then on `symbol` ascending — fully deterministic. If `RankingEngine.rank()` returns an empty list — every eligible candidate had all-NaN Zipline metrics and was excluded — no winner is selected: `winner_symbol`/`winner_rank` stay `None`, every candidate is still persisted to `pipeline_candidates` with `is_winner=0`, and status resolution proceeds normally over the candidate outcomes.

### Stress Gate — fail_action Correlation

The runtime `StressScenario` model carries no `fail_action`; that flag lives only on the config `StressTestScenarioConfig`. Two stress entry points therefore behave differently and MUST NOT be conflated:

- **`run_full` internal gate (`_run_stress_for_candidate`)** sources scenarios from `config.stress_test.scenarios` — the only place `fail_action` exists. It builds a `name -> fail_action` map once, constructs the runtime `StressScenario` objects (carrying `name`), runs them via `StressTestRunner.run_scenarios(params_override=...)`, then correlates each returned `StressTestResult` back to its config scenario by `scenario_name` to look up `fail_action`. `_breaches_thresholds()` decides IF a threshold was breached; the correlated `fail_action` decides the CONSEQUENCE — `ABANDON` sets the candidate `status="abandoned"` and excludes it from Zipline (Req 2.4), `ADVISORY` logs a WARNING and appends to `advisory_warnings` while the candidate continues (Req 2.5).
- **Public `run_stress_test_scenarios` (Req 12)** is a raw pass-through: it accepts arbitrary `StressScenario` objects (no `fail_action`), runs every one independently, and returns all `StressTestResult`s with NO ABANDON/ADVISORY gate. The gate is exclusive to the `run_full` config-driven path.

A `StressTestResult` whose `scenario_name` matches no config scenario (only possible via the public method, never via `run_full`) is treated as ADVISORY by default.

### Per-Candidate Evaluation (Decision E1)

`EvaluationPipeline.evaluate_sweep()` archives the strategy `.py` via `DiscardEngine` and calls `update_strategy_registry()` **for every candidate**. Running it across a multi-candidate `SweepOutput` would (a) archive the source file on the first discarded candidate, starving every later candidate, and (b) flip `strategies.status` once per candidate, producing transient bad on-disk states — precisely what Q10 exists to prevent.

Resolution:

- **Per-candidate gating** uses an in-memory evaluator OR-gate. `_build_evaluator_chain()` instantiates from the public `EVALUATOR_REGISTRY` using the same `config.backtest.evaluation_metrics` / `evaluator_thresholds` keys, with zero side effects — no archival, no registry write. This preserves Req 3.1 error isolation, Q10's single write, and Req 19.3's no-rollback rule.
- **`run_evaluate_only()`** delegates fully to `EvaluationPipeline.evaluate_strategy()` — unchanged semantics including archival (Req 13.1–13.3).
- **Archival of a fully-discarded strategy** is delegated to `EvaluationPipeline.evaluate_sweep()` in exactly one place: when terminal status resolves to `discarded`, called once with a single-candidate `SweepOutput` carrying the highest-`composite_score` candidate. That is the only path that archives the `.py` (Req 4.4). When at least one candidate passes, no archival occurs and the pipeline performs its own single `UPDATE strategies`.

`_build_evaluator_chain()` reproduces roughly ten lines of `EvaluationPipeline.__init__` — the
`EVALUATOR_REGISTRY` lookup plus per-evaluator threshold wiring. **Q15 resolution: accept the
duplication.** Removing it means adding a public accessor to `evaluation.py`, which is outside
this feature's approved file list, and the duplicated code is a stable ten-line mapping over a
registry that already exists as public API — not logic that will drift independently. A unit
test pins the two chains to equality (same evaluator classes in the same order with the same
thresholds) so silent divergence fails CI rather than reaching production. Recorded in the
Justified Duplication Register with a follow-up to add
`EvaluationPipeline.build_evaluator_chain()` when Feature 7.1 lands and `evaluation.py` is in
scope again.

### Thread Boundary Compliance

| Check | Status | Notes |
|---|---|---|
| Janus inbound / direct outbound | **N/A — justified** | The pipeline runs exclusively under `research.py`, a synchronous single-threaded CLI process. There is no ibapi thread, no `EReader`, no asyncio event loop, and no TWS socket anywhere in the research path. `janus` is the ibapi↔asyncio bridge; with neither side present the rule has no subject. |
| No `asyncio` primitives | **PASS** | `pipeline.py` imports no `asyncio`, no `janus`, no `threading`. Verified by an import-assertion test (mirrors the existing `test_property_8_no_asyncio_or_threading_loaded` pattern in `test_zipline_bundle_ingest.py`). |
| No `threading.Lock` | **PASS** | No shared mutable state to guard. Each `run_*` call is self-contained. |
| No shared mutable state between invocations | **PASS** | `__init__` stores only immutable config and stateless engine handles. Every mutable structure (`candidate_results`, timing accumulators) is a local inside the `run_*` frame (Req 1.3). |
| SQLite connections not shared across threads | **PASS** | Every connection is opened and closed inside a single `with sqlite3.connect(...)` block on the calling thread. No connection is stored on `self`. |
| Zipline / vectorbt never imported in `src/live/` | **PASS** | Unchanged; `pipeline.py` lives in `src/backtest/`. |
| Deferred heavy imports | **PASS** | `vectorbt` and `zipline` are imported only inside the engines' method bodies (existing behaviour). `pipeline.py` uses `TYPE_CHECKING` guards for type-only imports so module import stays light. |

`live.py` never imports `src/backtest/`, so no live-path thread boundary is crossed in either direction.

---

## Components and Interfaces

### `src/core/errors.py` — additions

```python
class PipelineError(Exception):
    """Base for all research pipeline failures (Feature 3.8).

    Every exception raised by ResearchPipeline is a subclass, so agent
    callers can catch the family with a single except clause.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class PipelineValidationError(PipelineError):
    """Raised for input, configuration, and schema validation failures.

    Covers: strategy validation-gate rejection, unregistered strategy on
    the resume path, SweepOutput deserialization failure, --from-sweep path
    escaping the research/ directory, range-based ParameterSpace passed to
    run_adhoc(), unknown source value, missing data at dry-run time.

    Attributes
    ----------
    message : str
        Human-readable summary.
    violations : list[str] | None
        Individual validation failures, batch-reported (never fail-on-first).
    """

    def __init__(self, message: str, violations: list[str] | None = None) -> None:
        self.violations: list[str] | None = violations
        super().__init__(message)

    def __str__(self) -> str:
        if not self.violations:
            return self.message
        return "\n".join([self.message, *(f"  - {v}" for v in self.violations)])


class PipelineExecutionError(PipelineError):
    """Raised for runtime step failures that abort the whole pipeline run.

    Reserved for failures no candidate can survive: registry DB unreachable
    after retry exhaustion, Zipline unavailable when skip_zipline is False,
    bundle ingest failure. Per-candidate failures do NOT raise — they set
    the candidate's status to "error" and the loop continues (Req 3.1).
    """
```

`__all__` gains `"PipelineError"`, `"PipelineExecutionError"`, `"PipelineValidationError"` (alphabetical).

### `src/strategy/base.py` — additions (Q4)

```python
class BaseStrategy(abc.ABC):
    def __init__(self, parameters: dict[str, float] | None = None) -> None:
        """Store an optional validated parameter set.

        Concrete strategies that need no parameters inherit this for free and
        remain zero-arg constructible, so every existing implementation and
        every determinism check keeps working unchanged.
        """
        self._parameters: dict[str, float] = dict(parameters) if parameters else {}

    @property
    def parameters(self) -> dict[str, float]:
        """Active parameter set. Returns a defensive copy.

        Callers cannot mutate internal state through the returned dict.
        Satisfies ZiplinePortfolioEngine._validate_strategies(), which
        requires getattr(strategy, "parameters") to be a dict.
        """
        return dict(self._parameters)
```

No monkey-patching, no runtime attribute injection. `_validate_strategies()` also JSON-serializes `parameters` and enforces a 65 536-byte ceiling — a `dict[str, float]` satisfies both.

### `src/backtest/stress_test.py` — signature changes (Q2, Q3)

```python
class StressTestRunner:
    def __init__(
        self,
        system_config: SystemConfig,
        parquet_store: ParquetStore,
        registry_db_path: Path,
        allowed_statuses: frozenset[str] | None = None,   # NEW — Q2
    ) -> None:
        ...
        self._allowed_statuses: frozenset[str] = (
            allowed_statuses if allowed_statuses is not None else _ALLOWED_STATUSES
        )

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
        params_override: dict[str, float] | None = None,   # NEW — Q3
    ) -> StressTestResult: ...

    def run_scenarios(
        self,
        strategy_class: type,
        scenarios: list[StressScenario],
        params_override: dict[str, float] | None = None,   # NEW — Q3
    ) -> list[StressTestResult]: ...
```

Behaviour changes, both strictly additive:

- `_load_strategy_params()` now checks `self._allowed_statuses` instead of the module constant. `None` preserves today's `frozenset({"evaluated", "agent_review"})`, so the existing CLI is byte-identical.
- When `params_override` is provided, `run_single()` **skips the registry read entirely** and uses the passed dict. `original_bar_size` is then unknown, so the bar-size-mismatch WARNING is skipped; a DEBUG line records that params came from the caller.

The pipeline always passes `params_override`, which makes Q2 defence-in-depth rather than the primary mechanism: it matters only for a code path that falls back to the registry read — a future caller passing `params_override=None` against a freshly-`screened` strategy. Both are implemented as approved.

### `src/backtest/zipline_portfolio_engine.py` — signature change (Q10)

```python
    def run(
        self,
        strategies: list[BaseStrategy],
        allocation_weights: dict[str, float],
        strategy_symbols: dict[str, str],
        sec_type: str = "STK",
        initial_capital: float = 100_000.0,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        tracking_error_threshold: float = 0.005,
        allow_overallocation: bool = False,
        persist: bool = True,        # NEW — Q10
    ) -> PortfolioSimResult: ...
```

Step 12 (`_persist_to_registry`) becomes conditional on `persist`. Step 6 (`_init_registry_db`) stays unconditional — it is idempotent DDL, and the returned metrics are unaffected. Default `True` keeps existing callers unchanged.

### `src/backtest/vectorbt_screener.py` — signature change (Q13)

```python
    def run_sweep(
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        sec_type: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        verbose: bool = False,
        parameter_space_override: ParameterSpace | None = None,   # NEW — Q13
    ) -> dict[str, Path]: ...
```

One branch in the existing space-resolution block: when `parameter_space_override is not None`, use it and log at INFO that the grid came from the caller; otherwise resolve `strategy_class.parameter_space` exactly as today. Everything downstream (grid build, source hash, ranking, serialization) is untouched.

`run_sweep_with_reference()` builds the override rather than mutating the strategy class:

1. Resolve the strategy's declared `parameter_space` (same accept-`ParameterSpace`-or-`dict` logic `SweepEngine` uses).
2. For each key in `reference_params`, test whether the value already lies on that axis via
   `any(math.isclose(v, gv, rel_tol=1e-9, abs_tol=1e-12) for gv in axis.generate_values())`.
3. Keys already on-grid are left untouched — no duplication (Req 10.3).
4. For an off-grid key, widen that single axis to include the reference value by emitting an
   explicit value list rather than a start/stop/step triple, preserving every original value
   plus the reference point.
5. A key in `reference_params` that names no declared axis is un-alignable →
   `PipelineValidationError` listing the offending keys and the declared axis names.
6. The augmented `ParameterSpace` is passed as `parameter_space_override`. The strategy class is
   never touched, so no monkey-patching and no runtime subclass (Q4 stance preserved).

### `src/backtest/pipeline.py` — public API

```python
"""Research Pipeline Orchestrator (Feature 3.8).

Composes SweepEngine, StressTestRunner, ZiplinePortfolioEngine,
EvaluationPipeline, SensitivityAnalyzer and AdhocBacktestRunner into an
end-to-end strategy validation workflow with a single programmatic entry
point for autonomous agents and a CLI-facing counterpart.

No imports from src/live/, src/dashboard/, or src/notifications/.
No print(), no sys.exit(), no input() — the CLI layer owns all stdout.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from src.backtest.adhoc_builder import AdhocBacktestResult
    from src.backtest.evaluation import AbstractStrategyEvaluator, EvaluationResult
    from src.backtest.parameter_sweep import ParameterSpace, SweepConfig
    from src.backtest.sensitivity import SensitivityResult
    from src.backtest.stress_test import StressScenario, StressTestResult
    from src.backtest.vectorbt_screener import SweepOutput
    from src.backtest.zipline_bundle_ingest import ZiplineBundleIngest
    from src.core.config import SystemConfig
    from src.data.historical.parquet_store import ParquetStore

__all__: list[str] = [
    "CandidateResult",
    "CandidateStatus",
    "PipelineResult",
    "PipelineStatus",
    "ResearchPipeline",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}
```

```python
class ResearchPipeline:
    """End-to-end research workflow orchestrator.

    Stateless across invocations: __init__ stores only immutable config and
    stateless engine handles; every mutable structure is local to a run_*
    frame (Req 1.3). Composition only — subclasses nothing (Req 1.5).
    """

    def __init__(
        self,
        system_config: SystemConfig,
        parquet_store: ParquetStore,
        sweep_config: SweepConfig,
        bundle_ingest: ZiplineBundleIngest,
        project_root: Path | None = None,
    ) -> None:
        """Construct the pipeline and perform ALL heavy initialization.

        Ordered initialization (order is load-bearing):
          1. Store immutable config; resolve project_root and registry path.
          2. Ensure registry DDL: strategies (idempotent), pipeline_runs,
             pipeline_candidates, indices, and the guarded `source` column
             ALTER. Creates the DB file if absent — this MUST precede step 4
             because StressTestRunner raises if the file does not exist.
          3. Probe registry reachability (SELECT 1).
          4. Instantiate the six engines.
          5. Call bundle_ingest.check_compatibility() EXACTLY ONCE (Q9),
             store the verdict in self._zipline_compat. Fail-fast here.
          6. Validate winner_selection semantics against METRIC_REGISTRY /
             MetricWeights fields and build the MetricWeights model over an
             all-zero base (Q14).

        Raises
        ------
        PipelineValidationError
            winner_selection.metric is not a known metric key.
        PipelineExecutionError
            Registry DB unreachable or DDL failed.
        ZiplineCompatibilityError
            zipline-reloaded not importable (propagated unwrapped).
        """

    # ── Primary entry point ──────────────────────────────────────────────
    def run_full(
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        sec_type: str = "STK",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        initial_capital: float = 100_000.0,
        top_n: int | None = None,
        skip_zipline: bool = False,
        dry_run: bool = False,
        with_sensitivity: bool = False,
        source: str = "manual",
    ) -> PipelineResult:
        """Sweep -> stress test -> Zipline -> evaluate. Never raises for
        per-candidate failures; returns a PipelineResult with a status.

        Raises
        ------
        PipelineValidationError
            Validation gate rejection (Req 2.1), unknown source value,
            or dry-run validation failure (Req 17.3).
        PipelineExecutionError
            Zipline unavailable while skip_zipline is False; registry
            unreachable after retry exhaustion.
        """

    # ── Quick paths ──────────────────────────────────────────────────────
    def run_screen_only(
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        sec_type: str = "STK",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        verbose: bool = True,
    ) -> dict[str, SweepOutput]:
        """Sweep only. No stress test, no Zipline, no evaluation, no
        pipeline_runs row (Req 6.2, 6.3). Keyed by symbol (see R1)."""

    def run_from_sweep(
        self,
        sweep_output: SweepOutput,
        initial_capital: float = 100_000.0,
        top_n: int | None = None,
        skip_zipline: bool = False,
        with_sensitivity: bool = False,
        source: str = "manual",
    ) -> PipelineResult:
        """Resume from an existing SweepOutput. Verifies non-empty results
        (Req 7.2, 7.3) and that metadata.strategy_name exists in the
        strategies table (Req 7.5) before any compute."""

    def run_adhoc(
        self,
        parameter_space: ParameterSpace,
        symbols: list[str],
        bar_size: str,
        sec_type: str = "STK",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        strategy_label: str | None = None,
        notes: str | None = None,
    ) -> list[AdhocBacktestResult]:
        """Single-combination backtest. Rejects any range-based axis with
        PipelineValidationError listing the offending keys (Req 9.4)."""

    def run_sweep_with_reference(
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        reference_params: dict[str, float],
        sec_type: str = "STK",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> dict[str, SweepOutput]:
        """Sweep with reference_params guaranteed on-grid (Req 10.1-10.3)."""

    def run_sensitivity(
        self,
        sweep_output: SweepOutput,
        metrics: list[str] | None = None,
        neighborhood_pct: int = 10,
        cliff_threshold: float = 0.5,
        corridor_floor: float = 1.0,
    ) -> SensitivityResult:
        """Delegate to SensitivityAnalyzer.analyze(). Reads the verbose grid
        CSV; raises PipelineExecutionError if it is absent (Req 11.2)."""

    def run_stress_test_scenarios(
        self,
        strategy_class: type,
        params: dict[str, float],
        scenarios: list[StressScenario],
    ) -> list[StressTestResult]:
        """Run every scenario independently. Never aborts on individual
        scenario failure — all results returned (Req 12.1-12.3)."""

    def run_evaluate_only(self, strategy_name: str) -> EvaluationResult:
        """Re-evaluate a registered strategy against current thresholds.
        Full delegation to EvaluationPipeline.evaluate_strategy() (Req 13)."""
```

#### Private helpers

| Signature | Responsibility |
|---|---|
| `_ensure_schema(self) -> None` | `CREATE TABLE IF NOT EXISTS` × 2 + indices + guarded `source` ALTER. Init-time only. |
| `_ensure_source_column(self, conn: sqlite3.Connection) -> None` | `PRAGMA table_info(strategies)` introspection, then conditional ALTER. Idempotent. |
| `_build_evaluator_chain(self) -> list[AbstractStrategyEvaluator]` | Instantiate from `EVALUATOR_REGISTRY` + `config.backtest` thresholds (Decision E1). |
| `_build_winner_weights(self) -> MetricWeights` | Verify `weights` keys against `MetricWeights` fields, merge over an all-zero base, return the model (Q14). Init-time only. |
| `_resolve_top_n(self, top_n: int \| None) -> int` | `min(top_n or sweep_config.selection.top_n, pipeline.max_zipline_candidates)`. |
| `_load_sweep_outputs(self, paths: dict[str, Path]) -> dict[str, SweepOutput]` | Read + `model_validate_json()` per path (Q1, Req 7.4). |
| `_augment_parameter_space(self, strategy_class, reference_params: dict[str, float]) -> ParameterSpace` | Build the reference-inclusive grid for `run_sweep_with_reference` (Q13, Req 10.1–10.3). |
| `_parameter_space_to_adhoc_config(self, parameter_space, strategy_label, notes) -> AdhocConfig` | Collapse each `ParamRange` to its single scalar (`generate_values()[0]`, only after the range-rejection check), map each `IndicatorDef` → `AdhocIndicatorDef`, and carry `entry_rule`/`exit_rule`/`short_*` rules through. Wrap any `AdhocIndicatorDef` `ValidationError` as `PipelineValidationError` (G-2). Consumed by `run_adhoc` (Req 9.1). |
| `_run_stress_for_candidate(self, strategy_class, params, symbol, bar_size, sec_type) -> tuple[list[StressTestResult], bool, list[str]]` | Source scenarios from config.stress_test.scenarios, retain the name→fail_action map, run with params_override, correlate each StressTestResult by scenario_name to apply the ABANDON/ADVISORY gate. Returns (results, abandoned flag, advisory warnings). |
| `_breaches_thresholds(self, result: StressTestResult) -> tuple[bool, str \| None]` | Compare against `StressTestThresholdsConfig`. |
| `_run_zipline_for_candidate(self, strategy_class, params, symbol, sec_type, initial_capital, start, end) -> dict[str, float]` | Instantiate strategy with params, call `run(persist=False)`, extract `per_strategy_metrics[name]`. |
| `_evaluate_candidate(self, strategy_name, is_metrics, oos_metrics) -> EvaluationResult` | In-memory OR-gate over the chain. |
| `_compute_winner_scores(self, eligible: list[CandidateResult]) -> dict[tuple[str, int], float]` | Mode dispatch; `RankingEngine` reuse for `weighted`. |
| `_resolve_status(self, candidates: list[CandidateResult]) -> PipelineStatus` | Precedence table above. |
| `_map_source_to_status(self, source: str, status: PipelineStatus) -> str` | `manual→evaluated`, `agent→agent_review`; `abandoned`/`discarded` pass through. |
| `_persist_candidates(self, pipeline_id, candidates) -> None` | Parameterized batch `INSERT`, one transaction. |
| `_persist_winner_status(self, strategy_name, status, source) -> None` | The single `UPDATE strategies`. |
| `_persist_run(self, result: PipelineResult) -> None` | FK precondition check, then `INSERT pipeline_runs`. Populates pipeline_runs.source with the run's source ("manual"|"agent"), mirroring the strategies.source write. |
| `_execute_with_retry(self, operation: Callable[[sqlite3.Connection], T]) -> T` | 3 attempts, 100 ms backoff on `SQLITE_BUSY` (NFR-2.2). |
| `_dry_run_checks(self, ...) -> list[str]` | Batch-collect all validation failures (Req 17.1). |
| `_build_summary(self, status, candidates) -> str` | One-line verdict (Req 4.7). |
| `_sanitize_error(self, exc: BaseException) -> str` | Type + message only; full traceback goes to the logger (NFR-4, tech §7). |

`AdhocIndicatorDef` validates `func`/`input_col`/`output_name` against `^[a-z_][a-z0-9_]*$` — stricter than the `IndicatorDef` on a `ParameterSpace` (which only enforces `min_length=1`). A `ParameterSpace` whose indicator names do not satisfy the stricter pattern passes the sweep but cannot be converted for an ad-hoc run. `_parameter_space_to_adhoc_config` therefore wraps the resulting `pydantic.ValidationError` as `PipelineValidationError`, naming the offending indicator fields, so `run_adhoc` fails cleanly rather than leaking a raw Pydantic error (consistent with Property 35).

Module-level helper, used by both the pipeline and the CLI:

```python
def resolve_sweep_path(raw_path: str, project_root: Path) -> Path:
    """Resolve --from-sweep and confine it to project_root/research/.

    Path.resolve() collapses `..`, symlinks and drive-relative segments
    BEFORE the containment test, so `research/../../etc/passwd` and
    `research/link_to_elsewhere` are both rejected. Uses Path.relative_to()
    rather than string prefix matching, which would accept a sibling
    directory such as `research_evil/`.

    Raises
    ------
    PipelineValidationError
        Resolved path is outside project_root/research/, or is not a file.
    """
    resolved = Path(raw_path).resolve()
    allowed_root = (project_root / "research").resolve()
    try:
        resolved.relative_to(allowed_root)
    except ValueError as exc:
        raise PipelineValidationError(
            f"--from-sweep path must be inside {allowed_root}; got {resolved}"
        ) from exc
    if not resolved.is_file():
        raise PipelineValidationError(f"--from-sweep path is not a file: {resolved}")
    return resolved
```

### `research.py` — CLI additions

```python
# --- pipeline subcommand ---
pl = subparsers.add_parser("pipeline", help="Run the end-to-end research pipeline")
pl.add_argument("--strategy", default=None, type=str, help="Strategy name in src/strategy/implementations/")
pl.add_argument("--symbols", default=None, type=str, help="Comma-separated ticker symbols")
pl.add_argument("--bar-size", default="5 mins", type=str)
pl.add_argument("--sec-type", default="STK", choices=["STK", "OPT", "FUT", "CASH"])
pl.add_argument("--start", default=None, type=str, help="Start date YYYYMMDD")
pl.add_argument("--end", default=None, type=str, help="End date YYYYMMDD")
pl.add_argument("--top-n", default=None, type=int, help="Override sweep selection.top_n")
pl.add_argument("--from-sweep", default=None, type=str, help="Resume from a SweepOutput JSON inside research/")
pl.add_argument("--skip-zipline", action="store_true", default=False)
pl.add_argument("--dry-run", action="store_true", default=False)
pl.add_argument("--with-sensitivity", action="store_true", default=False)
pl.add_argument("--source", default="manual", choices=["manual", "agent"])
pl.add_argument("--initial-capital", default=100_000.0, type=float)
pl.add_argument("--config-override", default=None, type=str, help="Path to sweep_config.yaml override")

# --- sweep: convenience alias (Req 18, Q8) ---
sw_mode = sw.add_mutually_exclusive_group()
sw_mode.add_argument("--verbose", action="store_true", default=False,
                     help="Export full parameter grid CSV and log pruning summary")
sw_mode.add_argument("--full-pipeline", action="store_true", default=False,
                     help="Run the full pipeline instead of a standalone sweep "
                          "(mutually exclusive with --verbose)")
```

`--verbose` moves into the mutually exclusive group unchanged; argparse emits `argument --full-pipeline: not allowed with argument --verbose` and exits 2 (Req 18.2, AC-22). **`--export-csv` does not exist on the sweep subcommand** (verified), so the group covers `--verbose` only, and the Requirement 18.2 message text is corrected accordingly (see §Requirement Refinements).

`--strategy`/`--symbols` are optional at the argparse layer because `--from-sweep` supplies them; `_cmd_pipeline` enforces "exactly one of (`--strategy` + `--symbols`) or `--from-sweep`" and returns exit code 1 with a logged ERROR otherwise.

```python
def _cmd_pipeline(args: argparse.Namespace, config: SystemConfig) -> int:
    """Execute the pipeline subcommand. Returns 0 on approved /
    screened_only / dry_run_passed / partial_success, 1 otherwise."""

def _build_pipeline(args: argparse.Namespace, config: SystemConfig) -> ResearchPipeline:
    """Shared construction for `pipeline` and `sweep --full-pipeline`."""

def _print_pipeline_summary(result: PipelineResult) -> None:
    """Structured stdout summary: status, duration, per-candidate table,
    winner metrics, discard reason (Req 14.8). The ONLY stdout writer."""
```

Strategy loading reuses the established pattern: resolve `src/strategy/implementations/{name}.py`, gate through `validate_strategy_module()`, then `importlib.util.spec_from_file_location` and pick the `BaseStrategy` subclass from `vars(module)`. `importlib` stays in the CLI layer only — `pipeline.py` receives an already-imported class (tech §3 scoped-exception boundary).

---

## Data Models

### Pipeline-local Pydantic schemas (`src/backtest/pipeline.py`)

```python
PipelineStatus = Literal[
    "approved",
    "discarded",
    "screened_only",
    "partial_success",
    "error",
    "abandoned",
    "dry_run_passed",
]
"""Terminal pipeline verdicts. Enforced at the model level so an invalid
string raises pydantic.ValidationError at construction (Req 4.2, AC-23)."""

CandidateStatus = Literal["approved", "discarded", "abandoned", "error", "screened_only"]
"""Per-candidate outcomes (Req 3.3)."""

PipelineSource = Literal["manual", "agent"]
"""Provenance. Validated at the model boundary; run_full() also rejects
out-of-set values with PipelineValidationError before any compute."""
```

```python
class CandidateResult(BaseModel):
    """Outcome for one (symbol, rank) candidate. Frozen (Req 3.3)."""

    model_config = {"frozen": True}

    symbol: str
    rank: int = Field(ge=1)
    parameters: dict[str, float]
    status: CandidateStatus

    composite_score: float | None = None      # from the sweep — ALWAYS carried (Q11)
    winner_score: float | None = None         # what drove selection (Q11)
    is_winner: bool = False

    zipline_metrics: dict[str, float | None] | None = None
    evaluation_result: EvaluationResult | None = None
    stress_test_results: list[StressTestResult] = Field(default_factory=list)

    abandon_reason: str | None = None         # ABANDON scenario name + breached threshold
    advisory_warnings: list[str] = Field(default_factory=list)
    error_message: str | None = None          # sanitized; traceback -> logger only

    stress_duration_seconds: float | None = None
    zipline_duration_seconds: float | None = None
```

```python
class PipelineResult(BaseModel):
    """Frozen result of one pipeline run (Req 4.1, AC-12)."""

    model_config = {"frozen": True}

    strategy_name: str
    pipeline_id: str                                  # UUID4
    status: PipelineStatus
    source: PipelineSource = "manual"

    sweep_results: dict[str, SweepOutput] = Field(default_factory=dict)   # symbol -> output (Q1)
    stress_test_results: list[StressTestResult] = Field(default_factory=list)
    zipline_metrics: dict[str, dict[str, float | None]] = Field(default_factory=dict)
    evaluation_results: list[EvaluationResult] = Field(default_factory=list)
    sensitivity_result: SensitivityResult | None = None
    candidate_results: list[CandidateResult] = Field(default_factory=list)

    started_at: str                                   # ISO 8601 UTC (Req 20.1)
    completed_at: str
    total_duration_seconds: float = Field(ge=0.0)     # float64 (Req 20.2)

    top_n_used: int = Field(ge=0)                     # PER-SYMBOL count (Q12)
    symbols_processed: list[str] = Field(default_factory=list)

    summary: str                                      # one-line verdict (Req 4.7)
    discard_reason: str | None = None
    error_message: str | None = None
    winner_symbol: str | None = None
    winner_rank: int | None = None
```

Notes on field shape:

- `sweep_results` is `dict[str, SweepOutput]` keyed by symbol per **Q1**, because `run_sweep()` returns one JSON path per symbol. Requirement 4.1's singular `sweep_result` is the dict; `candidate_results` aggregates flat across all symbols.
- `zipline_metrics` is keyed by `f"{symbol}#{rank}"` so a multi-symbol multi-candidate run stays addressable while `CandidateResult.zipline_metrics` holds the per-candidate copy.
- `zipline_metrics` values are widened to `float | None` although the source `PortfolioSimResult.per_strategy_metrics` is `dict[str, dict[str, float]]` (plain floats). The widening is safe (float is a subset); the winner-scoring path tolerates the plain floats it actually receives and never assumes `None`.
- `top_n_used` is the **per-symbol** candidate count, aligned with `max_zipline_candidates` (**Q12**). The cross-symbol total is `len(candidate_results)`.
- `error_message` is a sanitized `f"{type(exc).__name__}: {exc}"` string. Full tracebacks go to `logger.exception` only — never into a returned model or the DB (tech §7: never expose tracebacks).

### Config schemas (`src/core/config.py`)

```python
class StressTestThresholdsConfig(BaseModel):
    """Catastrophic-collapse thresholds. Breach semantics come from the
    scenario's fail_action, not from these values (Q6)."""

    model_config = {"frozen": True}

    max_drawdown_floor: float = Field(default=-0.80, le=0.0)
    min_trades_per_scenario: int = Field(default=1, ge=0)
    equity_survival_floor: float = Field(default=0.30, gt=0.0, lt=1.0)


class WinnerSelectionConfig(BaseModel):
    """How the winning candidate is chosen among evaluation-passing candidates (Q11).

    STRUCTURAL validation only — this model deliberately knows nothing about
    src/backtest/. `metric` is checked for shape here and for membership in
    METRIC_REGISTRY by ResearchPipeline.__init__ (Q14).
    """

    model_config = {"frozen": True}

    mode: Literal["single", "weighted", "composite_score"] = "weighted"
    metric: str = Field(default="sharpe", pattern=r"^[a-z][a-z0-9_]*$")
    weights: dict[str, float] = Field(
        default_factory=lambda: {"sharpe": 0.50, "calmar": 0.30, "max_drawdown": 0.20}
    )

    @field_validator("weights")
    @classmethod
    def _validate_weights(cls, v: dict[str, float]) -> dict[str, float]:
        """Shape checks only: key pattern, finite, non-negative, positive sum."""
        if not v:
            raise ValueError("winner_selection.weights must not be empty")
        for key, weight in v.items():
            if not re.match(r"^[a-z][a-z0-9_]*$", key):
                raise ValueError(f"winner_selection.weights key '{key}' must match ^[a-z][a-z0-9_]*$")
            if not math.isfinite(weight):
                raise ValueError(f"winner_selection.weights['{key}'] must be finite, got {weight}")
            if weight < 0.0:
                raise ValueError(f"winner_selection.weights['{key}'] must be >= 0.0, got {weight}")
        if sum(v.values()) <= 0.0:
            raise ValueError(f"winner_selection.weights must sum to a positive value, got {sum(v.values())}")
        return v


class PipelineConfig(BaseModel):
    """Research pipeline orchestration configuration (Q6)."""

    model_config = {"frozen": True}

    max_zipline_candidates: int = Field(default=5, ge=1, le=25)
    stress_test_thresholds: StressTestThresholdsConfig = Field(default_factory=StressTestThresholdsConfig)
    winner_selection: WinnerSelectionConfig = Field(default_factory=WinnerSelectionConfig)
    sqlite_retry_attempts: int = Field(default=3, ge=1, le=10)
    sqlite_retry_backoff_ms: int = Field(default=100, ge=0, le=5_000)
```

`MetricWeights` (20 fields, all `ge=0.0`, positive-sum validator) is still the canonical weight model and no parallel model is created — but it is constructed by `ResearchPipeline.__init__`, not by `WinnerSelectionConfig`. The reason follows.

**Q14 resolution — `src/core/` stays ignorant of `src/backtest/`.** `WinnerSelectionConfig`
performs structural validation only: `mode` is a `Literal`, `metric` matches the metric-name
pattern, and `weights` is a plain `dict[str, float]` checked for non-empty, finite,
non-negative values summing above zero. It never imports `METRIC_REGISTRY` or `MetricWeights`
— not at module scope, and not deferred inside a validator. The `architecture` rule states
plainly that `src/core/` cannot import from `src/backtest/`, and import-linter's graph builder
(grimp) discovers imports by static AST traversal that includes function-scoped statements, so
a deferred import would register as a real edge and fail the contract as soon as one is
authored. No `[tool.importlinter]` section exists in `pyproject.toml` today; this design does
not lean on that gap.

Semantic validation moves to `ResearchPipeline.__init__`, which lives in `src/backtest/` and may
import freely. It runs exactly once at construction, before any compute, so the fail-fast
guarantee is materially unchanged — an unknown metric name aborts construction rather than
surfacing mid-run:

  1. `metric` must be a key of `METRIC_REGISTRY` when `mode == "single"`; otherwise
     `PipelineValidationError` naming the value and listing the valid keys.
  2. Every key of `weights` must be a field of `MetricWeights` when `mode == "weighted"`;
     otherwise `PipelineValidationError` naming the unknown keys.
  3. The dict is converted to a real `MetricWeights` over an all-zero base so unspecified
     metrics carry zero weight rather than inheriting `MetricWeights`' non-zero defaults:

     ```python
     zero_base = dict.fromkeys(MetricWeights.model_fields, 0.0)
     weights_model = MetricWeights(**{**zero_base, **cfg.winner_selection.weights})
     ```

     Without the zero base, a config naming only `sharpe`/`calmar`/`max_drawdown` would
     silently inherit `sortino=0.20`, `win_rate=0.10`, `profit_factor=0.10` — weights the
     operator never asked for. `MetricWeights`' own positive-sum validator still fires if the
     merged result is all zeros.

`MetricWeights` is still reused verbatim and never duplicated; only the conversion point moved
from the config layer to the pipeline layer.

```python
class StressTestScenarioConfig(BaseModel):
    model_config = {"frozen": True}

    name: str
    start: str
    end: str
    fail_action: Literal["ABANDON", "ADVISORY"] = "ADVISORY"   # NEW — Q6
```

Default `ADVISORY` keeps every existing `config.yaml` valid and non-blocking.

```python
class SystemConfig(BaseModel):
    ...
    stress_test: StressTestConfig = Field(default_factory=StressTestConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)   # NEW
```

### `config.yaml` additions

```yaml
pipeline:
  # Upper bound only. If top_n (CLI or sweep_config.selection.top_n) is lower,
  # the lower value wins and no error is raised (Req 3.5).
  max_zipline_candidates: 5            # int, 1..25, default 5

  # Catastrophic-collapse detection. Breach severity is decided by the
  # scenario's fail_action, not by these numbers.
  stress_test_thresholds:
    max_drawdown_floor: -0.80          # float, <= 0.0
    min_trades_per_scenario: 1         # int, >= 0
    equity_survival_floor: 0.30        # float, 0.0 < v < 1.0

  winner_selection:
    mode: "weighted"                   # "single" | "weighted" | "composite_score"
    metric: "sharpe"                   # used when mode == "single"; key membership verified at pipeline construction
    weights:                           # used when mode == "weighted"; unspecified metrics get weight 0.0
      sharpe: 0.50
      calmar: 0.30
      max_drawdown: 0.20

  sqlite_retry_attempts: 3             # int, 1..10   (NFR-2.2)
  sqlite_retry_backoff_ms: 100         # int, 0..5000 (NFR-2.2)

stress_test:
  scenarios:
    - { name: "COVID crash",      start: "20200201", end: "20200430", fail_action: "ABANDON" }
    - { name: "2022 bear market", start: "20220101", end: "20221231", fail_action: "ADVISORY" }
```

| Key | Type | Default | Constraint |
|---|---|---|---|
| `pipeline.max_zipline_candidates` | int | 5 | `ge=1, le=25` |
| `pipeline.stress_test_thresholds.max_drawdown_floor` | float | -0.80 | `le=0.0` |
| `pipeline.stress_test_thresholds.min_trades_per_scenario` | int | 1 | `ge=0` |
| `pipeline.stress_test_thresholds.equity_survival_floor` | float | 0.30 | `gt=0.0, lt=1.0` |
| `pipeline.winner_selection.mode` | Literal | `"weighted"` | 3-value enum |
| `pipeline.winner_selection.metric` | str | `"sharpe"` | matches `^[a-z][a-z0-9_]*$` at config load; membership in `METRIC_REGISTRY` verified at pipeline construction |
| `pipeline.winner_selection.weights` | `dict[str, float]` | `{sharpe: 0.50, calmar: 0.30, max_drawdown: 0.20}` | keys match `^[a-z][a-z0-9_]*$`, each finite and `>= 0.0`, sum `> 0`; key membership in `MetricWeights` fields verified at pipeline construction |
| `pipeline.sqlite_retry_attempts` | int | 3 | `ge=1, le=10` |
| `pipeline.sqlite_retry_backoff_ms` | int | 100 | `ge=0, le=5000` |
| `stress_test.scenarios[].fail_action` | Literal | `"ADVISORY"` | `"ABANDON"` \| `"ADVISORY"` |

Every model is frozen and validated at startup by `load_and_validate_config()`. Configuration is immutable for the whole run — no `run_*` method re-reads YAML or mutates config (tech §9: no configuration mutation after boot).

### Database Schemas (`research/strategy_registry.sqlite`)

```sql
-- Feature 3.8 — pipeline run history. INSERT-only; never REPLACE (Req 5.4).
CREATE TABLE IF NOT EXISTS pipeline_runs (
    pipeline_id       TEXT PRIMARY KEY,
    strategy_name     TEXT NOT NULL,
    status            TEXT NOT NULL,
    source            TEXT NOT NULL DEFAULT 'manual',
    started_at        TEXT NOT NULL,
    completed_at      TEXT NOT NULL,
    duration_seconds  REAL NOT NULL,
    top_n_used        INTEGER NOT NULL,
    config_snapshot   TEXT NOT NULL,
    sweep_metadata    TEXT,
    evaluation_json   TEXT,
    stress_test_json  TEXT,
    sensitivity_json  TEXT,
    error_message     TEXT,
    agent_report_json TEXT,
    FOREIGN KEY (strategy_name) REFERENCES strategies(strategy_name)
);

CREATE INDEX IF NOT EXISTS idx_pipeline_runs_strategy ON pipeline_runs(strategy_name);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_status   ON pipeline_runs(status);

-- Feature 3.8 — per-candidate detail, keyed (pipeline_id, rank, symbol) (Q5).
CREATE TABLE IF NOT EXISTS pipeline_candidates (
    pipeline_id          TEXT NOT NULL,
    rank                 INTEGER NOT NULL,
    symbol               TEXT NOT NULL,
    parameters_json      TEXT NOT NULL,
    status               TEXT NOT NULL,
    composite_score      REAL,
    winner_score         REAL,
    is_winner            INTEGER NOT NULL DEFAULT 0,
    zipline_metrics_json TEXT,
    evaluation_json      TEXT,
    stress_test_json     TEXT,
    error_message        TEXT,
    created_at           TEXT NOT NULL,
    PRIMARY KEY (pipeline_id, rank, symbol),
    FOREIGN KEY (pipeline_id) REFERENCES pipeline_runs(pipeline_id)
);

CREATE INDEX IF NOT EXISTS idx_pipeline_candidates_status ON pipeline_candidates(status);
CREATE INDEX IF NOT EXISTS idx_pipeline_candidates_winner ON pipeline_candidates(is_winner);
```

Applied PRAGMAs on every connection, matching the existing engines: `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`.

`Q5` specifies the composite key as `(pipeline_id, rank)`; the DDL uses `(pipeline_id, rank, symbol)` because rank restarts at 1 for every symbol, so a two-column key would collide on any multi-symbol run. This is the minimum change that makes the approved key correct.

#### `strategies` table extension (Req 16.2)

```sql
-- Guarded, idempotent. SQLite has no ADD COLUMN IF NOT EXISTS, so the
-- column list is introspected first.
PRAGMA table_info(strategies);
-- when 'source' is absent:
ALTER TABLE strategies ADD COLUMN source TEXT NOT NULL DEFAULT 'manual';
```

```python
def _ensure_source_column(self, conn: sqlite3.Connection) -> None:
    rows = conn.execute("PRAGMA table_info(strategies)").fetchall()
    existing = {row[1] for row in rows}          # row[1] is the column name
    if "source" not in existing:
        conn.execute("ALTER TABLE strategies ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
        logger.info("Added 'source' column to strategies table", extra=_DOMAIN)
```

`PRAGMA table_info` takes no user input — the table name is a literal — so no injection surface. Re-running the pipeline is a no-op.

#### Foreign-key precondition (Req 7.5, F5)

SQLite does not enforce foreign keys unless `PRAGMA foreign_keys=ON`, and enabling it retroactively on an existing DB could reject legitimate legacy rows. The pipeline therefore performs an **explicit precondition check** before inserting into `pipeline_runs`:

```python
row = conn.execute(
    "SELECT 1 FROM strategies WHERE strategy_name = ?", (strategy_name,)
).fetchone()
if row is None:
    raise PipelineValidationError(
        f"Strategy '{strategy_name}' is not registered in the strategies table. "
        f"Run a sweep first so the pipeline run can be recorded against it."
    )
```

On the `run_full` path the sweep step registers the strategy, so the check always passes. On the `run_from_sweep` path it is the enforcement point for Req 7.5 / AC-20 and runs **before** any stress test or Zipline compute.

#### Status and source value spaces

| Column | Values | Written by |
|---|---|---|
| `strategies.status` | `screened`, `evaluated`, `discarded`, `agent_review`, `abandoned` | Sweep → `screened`; evaluation → `evaluated`/`discarded`; pipeline → source-mapped terminal status |
| `strategies.source` | `manual`, `agent` | Pipeline single write; default `'manual'` for every pre-existing row |
| `pipeline_runs.status` | the 7 `PipelineStatus` values | Pipeline |
| `pipeline_runs.source` | `manual`, `agent` | Pipeline `_persist_run` — mirrors the run's `strategies.source` write |
| `pipeline_candidates.status` | the 5 `CandidateStatus` values | Pipeline |

`adhoc` as a `source` value is reserved for Feature 3.7 and is not written by this feature; `run_adhoc()` persists to `adhoc_backtest_results` and never touches `strategies`.

`source` is validated against `{"manual", "agent"}` and raises `PipelineError` otherwise — before any DB access.

---

## Performance and Initialization Boundaries

### Operation placement

| Operation | Init-time | Per-run | Per-candidate |
|---|---|---|---|
| `check_compatibility()` (Q9) | ✅ once | — | — |
| Config parsing / YAML reads | ✅ (by the caller, before construction) | — | — |
| `SweepEngine` construction | ✅ | — | — |
| `StressTestRunner` construction | ✅ | — | — |
| `ZiplinePortfolioEngine` construction | ✅ | — | — |
| `EvaluationPipeline` construction | ✅ | — | — |
| `SensitivityAnalyzer` construction | ✅ | — | — |
| `AdhocBacktestRunner` construction | ✅ | — | — |
| `VectorbtAdapter` + `MetricsCalculator` | ✅ (inside the engines) | — | — |
| DDL: `CREATE TABLE IF NOT EXISTS`, indices, `source` ALTER | ✅ | — | — |
| Registry reachability probe | ✅ | — | — |
| `winner_selection` semantic validation + `MetricWeights` build (Q14) | ✅ | — | — |
| `validate_strategy()` | — | ✅ | — |
| `run_sweep(verbose=True)` | — | ✅ | — |
| `SweepOutput.model_validate_json()` | — | ✅ per symbol | — |
| Stress scenarios | — | — | ✅ |
| Zipline simulation | — | — | ✅ (sequential) |
| Evaluator OR-gate | — | — | ✅ (in memory) |
| Winner scoring | — | ✅ | — |
| `SensitivityAnalyzer.analyze()` | — | ✅ (opt-in) | — |
| `INSERT pipeline_candidates` | — | ✅ one transaction | — |
| `UPDATE strategies` | — | ✅ exactly one | — |
| `INSERT pipeline_runs` | — | ✅ exactly one | — |

Zero config parsing, zero YAML/file reads for configuration, and zero table-existence checks occur inside any `run_*` method. The **only** repeated per-candidate infrastructure cost is opening a short-lived SQLite connection during persistence, which happens after the candidate loop, not inside it.

`check_compatibility()` in `ZiplinePortfolioEngine.run()` remains as-is (a Feature 3.3 Q9 requirement of that engine). Consequence: a 5-candidate run performs 5 compat checks inside the engine plus 1 at pipeline construction. Each engine-side check is a cached-module import plus a small JSON write — microseconds against 30–90 s of simulation. Removing it would alter Feature 3.3's approved fail-fast contract, so it stays. The pipeline's own contribution is exactly one (Q9).

### Wall-clock expectations

| Step | Expected cost |
|---|---|
| `validate_strategy()` | < 100 ms |
| Sweep (grid ≤ 100 k, verbose) | seconds to minutes; dominated by grid size × bars |
| Stress test per candidate per scenario | ~1–5 s (vectorbt, in-memory) |
| Zipline per candidate | ~30–90 s |
| Evaluation per candidate | < 10 ms (pure arithmetic on metric dicts) |
| Sensitivity (opt-in) | ~5–30 s (CSV read + gradients + optional PNG) |
| Persistence | < 100 ms total |

For `top_n=5` on one symbol, Zipline dominates at roughly 2.5–7.5 minutes. Execution is **sequential** per NFR-1.2. **No hard timeout is imposed** per the approved decision — a long research run is preferable to a truncated one. Step-level durations are logged at INFO (Req 20.3) and stored per candidate so bottlenecks are queryable after the fact.

**The 100 ms computation budget does not apply here.** That constraint (`strategy.computation_time_budget_ms`, RM-06) governs `generate_signals()` on the **live** path, where a slow strategy stalls the asyncio event loop and delays real orders. The research path has no event loop, no market data feed, and no order submission; a Zipline simulation legitimately runs for minutes. Marking this "N/A" without explanation would hide the reasoning, so it is stated: the budget is a live-path latency guarantee, and the research path has no latency guarantee to make. `ZiplineAdapter` separately applies its own 5 000 ms per-bar `_STRATEGY_TIMEOUT_MS` guard inside the simulation, which is the appropriate research-path analogue and is left untouched.

### Numeric precision

`float64` throughout — metrics, composite scores, winner scores, durations, equity curves. This is the **signal/indicator layer** under tech §1's hybrid split, where minor floating-point rounding is explicitly acceptable. `decimal.Decimal` is mandated for the **money path**: live order sizing, PnL accounting, capital allocation, fee computation, and risk-gate threshold comparisons. The pipeline computes no real-money quantity, submits no order, and touches no account balance; `initial_capital` is a simulation input, not an account figure. Introducing `Decimal` here would force conversions at every engine boundary (all of which return `float64`/`np.float64`) with zero correctness benefit. `time.perf_counter()` supplies durations; timestamps are ISO 8601 UTC strings.

---

## Security and Adversarial Mechanics

| Surface | Control | Trace |
|---|---|---|
| `--from-sweep` path traversal | `resolve_sweep_path()` — `Path.resolve()` collapses `..`, symlinks and drive-relative segments **before** the check; containment via `Path.relative_to(project_root/"research")`, not string prefix matching (which would accept `research_evil/`) | S1, Req 14.4, AC-16 |
| Untrusted JSON on disk | `SweepOutput.model_validate_json()` on every load. `SweepOutput` and all nested models are frozen; unknown/malformed payloads raise `ValidationError`, wrapped as `PipelineValidationError` with Pydantic detail | S2, Req 7.4, AC-17 |
| SQL injection | **Every** statement uses `?` placeholders. No f-string, `%`, `.format()`, or concatenation ever constructs SQL. The only literal-interpolated statement is `PRAGMA table_info(strategies)`, whose table name is a source constant | S5, Req 5.6, AC-24 |
| FK violation / orphan rows | Explicit `SELECT 1 FROM strategies WHERE strategy_name = ?` precondition before `INSERT pipeline_runs` | F5, Req 7.5 |
| Invalid status strings | `PipelineStatus` / `CandidateStatus` as `Literal` — rejected at model construction | S3, Req 4.2, AC-23 |
| Invalid `source` | Checked against `{"manual", "agent"}`, `PipelineError` otherwise, before any DB access | Req 2.11 |
| Grid smuggled into `run_adhoc()` | Every `ParamRange` inspected: `start != stop` or `len(generate_values()) > 1` → `PipelineValidationError` listing all offending keys and pointing at `run_screen_only()` | F3, Req 9.3, 9.4, AC-19 |
| Unvalidated strategy code | `validate_strategy()` runs **before** the sweep; the CLI additionally gates on `validate_strategy_module()` before dynamic import | S4, Req 2.1, AC-21 |
| Code execution | No `eval`, `exec`, `compile`, `subprocess`, `socket`, `os.system`, `ctypes`, `multiprocessing`. `importlib` appears **only** in the CLI layer, gated by `validate_strategy_module()` | tech §3 |
| YAML | Config loading uses the existing `yaml.safe_load()` paths. The pipeline reads no YAML itself | tech §3 |
| Secret leakage | No secret is read, logged, or serialized. `config_snapshot` contains only sweep selection/pruning parameters and evaluation thresholds — no `ibkr`, `llm`, or `notifications` section | tech §7 |
| Traceback exposure | `error_message` is `f"{type(exc).__name__}: {exc}"` via `_sanitize_error()`. Full tracebacks go to `logger.exception` only — never into a returned model, the DB, or stdout | tech §7 |
| Outbound network | None. The pipeline opens no socket and makes no HTTP request | NFR-4 |
| Cross-boundary import | `pipeline.py` imports nothing from `src/live/`, `src/dashboard/`, `src/notifications/`; enforced by import-linter and by an explicit unit test | Req 1.4, NFR-4.1, AC-11 |

### `config_snapshot` contents (Req 5.5)

```json
{
  "sweep": {
    "selection": {"top_n": 5, "max_grid_size": 100000, "max_memory_mb": 4096},
    "pruning": {"min_trades": 10, "min_sharpe": 0.0},
    "metrics": {"sharpe": 0.30, "sortino": 0.20, "...": 0.0},
    "normalization": "min_max"
  },
  "evaluation": {
    "evaluation_metrics": ["zero_sharpe", "sharpe", "max_drawdown"],
    "evaluator_thresholds": {"sharpe_degradation_limit": 0.35, "max_drawdown_ratio_limit": 1.5}
  },
  "pipeline": {
    "max_zipline_candidates": 5,
    "stress_test_thresholds": {"max_drawdown_floor": -0.8, "min_trades_per_scenario": 1, "equity_survival_floor": 0.3},
    "winner_selection": {"mode": "weighted", "metric": "sharpe", "weights": {"sharpe": 0.5, "calmar": 0.3, "max_drawdown": 0.2}}
  },
  "backtest": {
    "default_slippage_bps": 2,
    "oos_split_ratio": 0.3,
    "transaction_cost_model": "tiered"
  },
  "run": {
    "bar_size": "5 mins", "sec_type": "STK",
    "start_date": "2021-01-01", "end_date": "2024-12-31",
    "initial_capital": 100000.0, "top_n_used": 5,
    "skip_zipline": false, "with_sensitivity": false, "source": "manual"
  }
}
```

Serialized with `json.dumps(..., sort_keys=True)` so byte-identical configurations produce byte-identical snapshots.

---

## Style Conventions

| Convention | Application |
|---|---|
| `from __future__ import annotations` | First statement in every new/modified module |
| `TYPE_CHECKING` guards | All type-only imports (engines, result models, `ParquetStore`, `SystemConfig`) |
| Logging | `logger = logging.getLogger(__name__)`; **every** call carries `extra=_DOMAIN` where `_DOMAIN = {"domain": "[SYSTEM.DATA]"}` (Req 15.6) |
| Paths | `pathlib.Path` exclusively; no separator concatenation (NFR-3.1) |
| Cross-platform | No `sys.platform` branch needed; no OS-specific call (NFR-3.2) |
| Timing | `time.perf_counter()`; `datetime.now(tz=UTC).isoformat()` for timestamps (Req 20.4) |
| Inheritance | Composition only; `object → ResearchPipeline`, depth 1 (Req 1.5) |
| No stdout | No `print`, `sys.exit`, or `input` anywhere in `pipeline.py`; the CLI layer owns all stdout (Req 15.4, 15.5) |
| Frozen models | `model_config = {"frozen": True}` on every new model |
| Deferred imports | `vectorbt`/`zipline` stay inside engine method bodies; `pipeline.py` never imports them |
| Exception specificity | No bare `except Exception` in a narrowing position; the per-candidate isolation handler catches `Exception` deliberately and re-raises `KeyboardInterrupt`/`SystemExit` |
| Requirement annotations | Every method and model field carries a `Req N.M` docstring or comment trace |

---

## Requirement Refinements

Four clauses conflict with verified signatures. Each is resolved in favour of the stronger constraint and flagged for acknowledgement.

| # | Requirement | Conflict | Resolution |
|---|---|---|---|
| R1 | 6.1 — `run_screen_only()` returns "a `SweepOutput`" | `run_sweep()` returns one JSON path **per symbol**; multi-symbol invocations produce multiple outputs | Returns `dict[str, SweepOutput]` keyed by symbol, consistent with **Q1**. Single-symbol callers index `[symbol]`. |
| R2 | 9.1 — `run_adhoc()` returns "a metrics dictionary" vs 15.1 "never raw dicts" | Direct contradiction | **15.1 wins.** Returns `list[AdhocBacktestResult]` (frozen Pydantic, one per symbol); `.metrics` exposes the dict. |
| R3 | 10.2 — `run_sweep_with_reference()` returns "a full `SweepOutput`" | Same per-symbol multiplicity as R1 | Returns `dict[str, SweepOutput]`. |
| R4 | 18.2 — error text names `--export-csv` | `--export-csv` **does not exist** on the `sweep` subcommand (verified: flags are `--strategy --symbols --bar-size --sec-type --start --end --config-override --auto-download --verbose`) | Mutual exclusion covers `--verbose` only, per **Q8**. Argparse emits its standard message and exits 2; AC-22 is satisfied. Requirement 18.2's text should drop `--export-csv`. |

## Resolved Decisions

Q13, Q14 and Q15 were open at first draft and are now closed. Recorded here because each
changed the approved surface.

| # | Question | Resolution | Consequence |
|---|---|---|---|
| **Q13** | Requirement 10 needs an augmented grid delivered to `SweepEngine`, which reads `strategy_class.parameter_space` directly. | **Add `parameter_space_override: ParameterSpace \| None = None` to `run_sweep()`.** Rejected: monkey-patching (forbidden by the encapsulation rules and by Q4's stance), runtime subclass (inheritance depth 3, breaks the max-depth-2 rule), dropping Requirement 10 (last resort). | `src/backtest/vectorbt_screener.py` joins the modified-file list. One optional parameter, one branch, default preserves current behaviour. |
| **Q14** | `WinnerSelectionConfig` needs `MetricWeights` and `METRIC_REGISTRY`, both in `src/backtest/`, but lives in `src/core/`. | **Config performs structural validation only; semantic validation and the `MetricWeights` build move to `ResearchPipeline.__init__`.** The deferred-import variant was rejected: grimp's static AST traversal includes function-scoped imports, so it would register as a real edge and fail the `core ↛ backtest` contract. | `src/core/` stays structurally ignorant of `src/backtest/`. `weights` is `dict[str, float]` at the config boundary, converted over an all-zero base at construction. Fail-fast preserved — construction precedes all compute. |
| **Q15** | `_build_evaluator_chain()` duplicates ~10 lines of `EvaluationPipeline.__init__`. | **Accept the bounded duplication.** Sharing needs a public accessor on `evaluation.py`, outside this feature's file list. A unit test pins both chains to equality so drift fails CI. | Follow-up logged: add `EvaluationPipeline.build_evaluator_chain()` when Feature 7.1 brings `evaluation.py` into scope. |

No open decisions remain. The design is complete and ready for task generation.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

This feature warrants property-based testing. The orchestrator contains substantial pure logic over large input spaces: status resolution over candidate-outcome multisets, `top_n` clamping arithmetic, path containment over arbitrary strings, range detection over generated `ParameterSpace`s, `SweepOutput` JSON round-tripping, frozen-model immutability, `Literal` rejection over arbitrary strings, source-to-status mapping, and schema-initialization idempotence. Criteria that only verify infrastructure wiring (CLI argparse dispatch, DDL column lists, `perf_counter` usage) are covered by example, integration, and smoke tests instead — running them 100 times finds nothing a single execution would miss.

### Property 1: Invocation independence

*For any* sequence of `run_*` invocations with any argument sets, the pipeline instance's attribute state after the sequence is identical to its state immediately after construction, and two consecutive identical `run_full` invocations produce equal `PipelineResult`s modulo `pipeline_id`, timestamps, and durations.

**Validates: Requirements 1.3**

### Property 2: Validation gate precedes all computation

*For any* non-empty violation list returned by the validation gate, `run_full()` raises `PipelineValidationError` carrying every violation, and the sweep, stress, Zipline, and evaluation engines record zero invocations.

**Validates: Requirements 2.1**

### Property 3: Stage ordering

*For any* candidate count and any scenario count, every stress-test invocation precedes every Zipline invocation, and for every evaluated candidate its Zipline metrics were already populated at the moment evaluation ran.

**Validates: Requirements 2.3, 19.2**

### Property 4: ABANDON eliminates the candidate

*For any* subset of candidates that breach a scenario configured `fail_action: "ABANDON"`, exactly those candidates carry `status="abandoned"` with a populated `abandon_reason`, and none of them are passed to the Zipline engine.

**Validates: Requirements 2.4**

### Property 5: ADVISORY never eliminates the candidate

*For any* subset of candidates that breach a scenario configured `fail_action: "ADVISORY"`, every affected candidate still reaches the Zipline engine, carries a non-empty `advisory_warnings` list, has `status != "abandoned"`, and a WARNING record was emitted.

**Validates: Requirements 2.5**

### Property 6: Per-candidate Zipline isolation

*For any* set of surviving candidates and any `initial_capital`, every Zipline invocation passes exactly one strategy, `allocation_weights == {strategy_name: 1.0}`, the full `initial_capital` unscaled, and `persist=False`.

**Validates: Requirements 2.6**

### Property 7: Evaluated set equals Zipline-completed set

*For any* subset of candidates whose Zipline simulation raises, the set of candidates carrying an `evaluation_result` is exactly the set whose Zipline simulation completed.

**Validates: Requirements 2.7**

### Property 8: PipelineResult immutability

*For any* validly constructed `PipelineResult` or `CandidateResult` and *for any* of its field names, attribute assignment raises a Pydantic validation error, leaving the instance unchanged.

**Validates: Requirements 2.8, 4.1**

### Property 9: Candidate count clamping and capping

*For any* combination of `top_n` (integer or `None`), `sweep_config.selection.top_n`, `max_zipline_candidates`, and available sweep candidate count, the resolved count equals `min(top_n or config_top_n, max_zipline_candidates)`, is at least 1, never exceeds `max_zipline_candidates`, no exception is raised when `top_n <= max_zipline_candidates`, and the per-symbol Zipline invocation count equals `min(available_candidates, resolved_count)`.

**Validates: Requirements 2.9, 3.4, 3.5**

### Property 10: Dry run performs zero computation

*For any* argument combination with `dry_run=True` that passes validation, the sweep, stress, Zipline, evaluation, and sensitivity engines record zero invocations, the returned status is `"dry_run_passed"`, and `total_duration_seconds == 0.0`.

**Validates: Requirements 2.10, 17.2**

### Property 11: Dry-run failure reporting is exact and complete

*For any* non-empty subset of the five dry-run checks (strategy structure, symbol availability, date coverage, sweep schema, bundle accessibility) made to fail, the raised `PipelineValidationError` reports violations corresponding to exactly that subset — no fail-on-first truncation and no spurious entries.

**Validates: Requirements 17.1, 17.3**

### Property 12: Source-to-status mapping is total and closed

*For any* string passed as `source`, the pipeline raises `PipelineError` before any database access unless the string is exactly `"manual"` or `"agent"`; and for an approved outcome the status written to the registry is `"evaluated"` for `"manual"` and `"agent_review"` for `"agent"`.

**Validates: Requirements 2.11, 16.3**

### Property 13: Sweep exception yields a sanitized error result

*For any* exception type raised by the sweep step, `run_full()` returns rather than propagates, with `status="error"`, an `error_message` containing the exception type and message, no `"Traceback"` substring anywhere in the returned model, and an ERROR log record tagged `[SYSTEM.DATA]`.

**Validates: Requirements 2.12**

### Property 14: Candidate failure isolation

*For any* subset of candidates whose Zipline simulation raises, exactly those candidates carry `status="error"` with a sanitized `error_message`, every other candidate carries populated Zipline metrics, and the total Zipline invocation count equals the full candidate count — a failure never truncates the loop.

**Validates: Requirements 3.1**

### Property 15: Candidate parameter fidelity

*For any* candidate parameter dictionary produced by the sweep, the same dictionary appears unchanged in the corresponding `CandidateResult.parameters` and round-trips byte-identically through `pipeline_candidates.parameters_json`; and `error_message` is non-`None` if and only if the candidate status is `"error"`.

**Validates: Requirements 3.3**

### Property 16: Status resolution over candidate multisets

*For any* multiset of candidate outcomes, the resolved pipeline status is: `"approved"` when every candidate is approved; `"partial_success"` when at least one is approved and at least one is not; `"abandoned"`, `"error"`, or `"discarded"` when all non-approved candidates share that single kind; and otherwise the highest of `abandoned > error > discarded` present in the multiset. When the resolved status is `"discarded"`, `discard_reason` is non-`None`.

**Validates: Requirements 3.2, 4.3, 4.4, 4.5**

### Property 17: Invalid status strings are rejected at construction

*For any* string, constructing a `PipelineResult` with that value as `status` succeeds if and only if the string is one of the seven `PipelineStatus` literals; every other string raises a Pydantic validation error. The same holds for `CandidateResult.status` over the five `CandidateStatus` literals.

**Validates: Requirements 4.2**

### Property 18: Summary is a non-empty single line naming the status

*For any* resolved status and any candidate multiset, the generated `summary` is non-empty, contains no newline character, and contains the resolved status string.

**Validates: Requirements 4.7**

### Property 19: Run history is insert-only and complete

*For any* number of pipeline runs `k >= 1` against the same strategy, the `pipeline_runs` table contains exactly `k` rows with `k` distinct `pipeline_id` values; and *for any* terminal status reached (including `"screened_only"` and `"error"`), the persisted row's `status` equals the returned `PipelineResult.status` and its `top_n_used` equals the returned `top_n_used`.

**Validates: Requirements 5.1, 5.4, 8.3, 16.5**

### Property 20: config_snapshot round-trips and excludes secrets

*For any* `SweepConfig`, `BacktestConfig`, and `PipelineConfig`, deserializing `config_snapshot` reproduces the recorded sweep selection, pruning, metric weights, evaluator thresholds, and pipeline settings exactly, and the snapshot contains no `ibkr`, `llm`, or `notifications` key at any depth.

**Validates: Requirements 5.5**

### Property 21: Persisted text survives adversarial input

*For any* string written to a text column of `pipeline_runs` or `pipeline_candidates` — including quotes, semicolons, SQL keywords, NUL bytes, and non-ASCII characters — the stored value read back equals the input exactly, `PRAGMA integrity_check` returns `"ok"`, and both tables still exist afterwards.

**Validates: Requirements 5.6**

### Property 22: Screen-only touches nothing but the sweep

*For any* symbol list, `run_screen_only()` returns a mapping whose keys equal the sweep engine's output keys, the stress, Zipline, evaluation, and sensitivity engines record zero invocations, and the `pipeline_runs` table gains zero rows.

**Validates: Requirements 6.1, 6.2, 6.3**

### Property 23: Resume skips the sweep and honours the provided candidates

*For any* `SweepOutput` containing at least one candidate, `run_from_sweep()` records zero sweep-engine invocations and processes exactly the top-N ranks present in the provided output.

**Validates: Requirements 7.1**

### Property 24: SweepOutput serialization round-trip

*For any* valid `SweepOutput`, deserializing its JSON serialization produces an equal model — identical metadata and identical ordered candidate list including parameters, both metric profiles, and composite score.

**Validates: Requirements 7.4**

### Property 25: Malformed SweepOutput is rejected with detail

*For any* mutation of a valid `SweepOutput` JSON document — dropped required key, wrong value type, truncated payload, non-finite numeric literal, or extra nesting — loading raises `PipelineValidationError` carrying the underlying validation detail, and no engine is invoked.

**Validates: Requirements 7.4**

### Property 26: Unregistered strategy blocks the resume path before compute

*For any* strategy name, `run_from_sweep()` raises `PipelineValidationError` if and only if the name is absent from the `strategies` table; on the raising path the stress and Zipline engines record zero invocations and `pipeline_runs` gains zero rows.

**Validates: Requirements 7.5**

### Property 27: Skip-zipline short-circuit

*For any* argument combination with `skip_zipline=True`, the sweep engine is invoked exactly once, the stress, Zipline, and evaluation engines record zero invocations, and the returned status is `"screened_only"`.

**Validates: Requirements 4.6, 8.1, 8.2**

### Property 28: Ad-hoc conversion fidelity and scope

*For any* single-combination `ParameterSpace`, the `AdhocConfig` handed to the ad-hoc runner has `parameters` equal to each axis's single value with indicator definitions and signal rules preserved, every returned element is an `AdhocBacktestResult`, and the sweep, Zipline, and evaluation engines record zero invocations.

**Validates: Requirements 9.1, 9.2**

### Property 29: Range-based ParameterSpace rejected with exact keys

*For any* `ParameterSpace` in which a non-empty subset of axes is range-based (`step > 0` and `start < stop`, or more than one generated value), `run_adhoc()` raises `PipelineValidationError` whose violations name exactly that subset of parameter keys and whose message directs the caller to `run_screen_only()`; the ad-hoc runner is never invoked. When every axis is scalar, no exception is raised.

**Validates: Requirements 9.3, 9.4**

### Property 30: Reference parameters land on the grid without duplication

*For any* reference parameter set that is already on the strategy's declared grid, the augmented grid equals the original grid element-for-element with unchanged length; *for any* alignable off-grid reference set, the augmented grid contains a combination equal to the reference point within `1e-9`; and *for any* un-alignable reference set, `PipelineValidationError` names the offending keys together with their nearest on-grid values.

**Validates: Requirements 10.1, 10.3**

### Property 31: Sensitivity delegation forwards sweep metadata

*For any* `SweepMetadata`, `run_sensitivity()` invokes the analyzer with exactly that metadata's `strategy_name`, `symbol`, `bar_size`, and `sec_type`, and returns the analyzer's result unchanged.

**Validates: Requirements 11.1**

### Property 32: Scenario delegation is independent and complete

*For any* scenario list and *for any* subset of those scenarios that fail, every scenario is attempted exactly once in the given order with `params_override` set to the supplied parameters, no exception escapes, and the returned list contains a result for every non-failing scenario.

**Validates: Requirements 12.1, 12.2, 12.3**

### Property 33: --from-sweep path confinement

*For any* path string, the resolver accepts it if and only if `Path.resolve()` yields a path that is `relative_to(project_root/"research")` and refers to a file; every rejection raises `PipelineValidationError` and reads no file. Traversal sequences, absolute escapes, sibling-prefix directories such as `research_evil/`, and symlinks pointing outside the boundary are all rejected.

**Validates: Requirements 14.4**

### Property 34: CLI summary render completeness

*For any* `PipelineResult`, the CLI summary written to stdout contains the resolved status, a formatted duration, and the symbol and rank of every candidate in `candidate_results`.

**Validates: Requirements 14.8**

### Property 35: Every escaping exception is a PipelineError

*For any* failure injected at any point across the `run_*` surface, every exception that escapes the pipeline is a subclass of `PipelineError` with a non-empty message — never a bare `ValueError`, `KeyError`, `sqlite3.Error`, or `pydantic.ValidationError`. `ZiplineCompatibilityError` raised during construction is the single documented exemption.

**Validates: Requirements 15.2**

### Property 36: Every log record carries the domain tag

*For any* run configuration, every log record emitted by the pipeline logger carries a `domain` attribute equal to `"[SYSTEM.DATA]"`.

**Validates: Requirements 15.6**

### Property 37: Schema initialization is idempotent and preserves rows

*For any* number of constructions `k >= 1` against the same registry file and *for any* pre-existing schema state, no exception is raised, the schema after construction `k` equals the schema after construction 1, exactly one `source` column exists on `strategies`, and every pre-existing `strategies` row retains its original column values with `source` reading `'manual'`.

**Validates: Requirements 16.1, 16.2**

### Property 38: Exactly one strategies write, carrying the mapped status

*For any* terminal pipeline status, the run performs exactly one `UPDATE` against the `strategies` table, and the value written equals the source-mapped terminal status — with `"abandoned"` and `"discarded"` passing through unmapped regardless of `source`.

**Validates: Requirements 16.4**

### Property 39: Earlier step results survive later failures

*For any* pipeline stage chosen as the failure point (stress, Zipline, evaluation, sensitivity, or candidate persistence), the artifacts produced by all earlier stages remain intact afterwards — sweep JSON on disk, `stress_test_results` rows present — a `pipeline_runs` row is still written with the resolved status, and a WARNING record names the failed stage together with the stages that completed.

**Validates: Requirements 19.3, 19.4**

### Property 40: Timing and observability invariants

*For any* run configuration, `started_at` and `completed_at` both parse as ISO 8601 with UTC offsets, `started_at <= completed_at`, `total_duration_seconds` is a finite non-negative float consistent with the timestamp delta, and an INFO timing record exists for exactly those steps that actually executed.

**Validates: Requirements 20.1, 20.2, 20.3**

### Consolidation Reflection

The prework identified overlapping criteria that were consolidated before this list was written:

- Requirements 3.2, 4.3, 4.4, 4.5 and 3.5 each test a disjoint slice of one total function. **Property 16** covers the whole multiset space and additionally covers the mixed-failure precedence rows that no individual clause states.
- Requirements 2.9, 3.4 and 3.5 are the same candidate-count arithmetic viewed from three angles. **Property 9** subsumes all three; a separate cap property would restate `min()`.
- Requirements 4.6, 8.1 and 8.2 state one short-circuit three times → **Property 27**.
- Requirements 6.1, 6.2 and 6.3 assert call counts and row counts for one invocation → **Property 22**.
- Requirements 2.10 and 17.2 differ only by a duration assertion → **Property 10**.
- Requirements 5.1, 5.4, 8.3 and 16.5 are all fields of, or counts over, the same persisted row → **Property 19**.
- Requirements 16.1 and 16.2 are two clauses of one idempotent DDL step → **Property 37**.
- Requirements 20.1, 20.2 and 20.3 form one observability contract → **Property 40**.
- Requirement 16.3 is one half of the total source mapping → **Property 12**.
- Requirement 19.4 shares the generated failure-stage space with 19.3 → **Property 39**.
- Requirements 10.1 and 10.3 are the same augmentation function under complementary input classes → **Property 30**.
- Requirements 12.1, 12.2 and 12.3 describe one delegation loop → **Property 32**.
- Requirement 4.1's immutability clause folds into **Property 8**; its field-presence clause is a structural example test.

Deliberately **not** merged:

- Properties 4 and 5 assert opposite consequences of the `fail_action` dichotomy. Merging would hide an implementation that treats `ABANDON` and `ADVISORY` identically — the exact bug Q6 exists to prevent.
- Properties 14 and 32 both test failure isolation, but over different loops (candidates during Zipline vs. scenarios during stress testing), different engines, and different failure semantics.
- Properties 24 and 25 are the identity half and the error-signalling half of the same parser. Different generators, different assertions; a round-trip property alone cannot detect a parser that silently accepts garbage.
- Properties 20 and 21 both concern serialization, but at different boundaries (JSON model fields vs. SQLite text storage) with different adversarial alphabets.
- Properties 18 and 34 both render text, but one renders the model's `summary` field and the other the CLI's full stdout report.

---

## Error Handling

Classification vocabulary: **validation** (bad input or configuration — raise before any compute), **execution** (a step failed and the run cannot continue), **transient** (retry may succeed), **isolated** (one candidate or scenario failed; the loop continues), **fatal** (propagate unwrapped).

### Error Handling Matrix

| Error | Origin | Classification | Recovery Action | Resulting `PipelineResult.status` |
|---|---|---|---|---|
| `ValidationResult.is_valid == False` | `validate_strategy()` | validation | Raise `PipelineValidationError` with the full violation list. Zero DB writes, zero compute (Req 2.1) | *raises — no result* |
| `SweepConfigurationError` | `SweepEngine.run_sweep` | validation | Catch, log ERROR `[SYSTEM.DATA]`, sanitize into `error_message`, persist `pipeline_runs` | `error` |
| `SweepExecutionError` | `SweepEngine.run_sweep` | execution | Same as above (Req 2.12, AC-18) | `error` |
| Sweep returns zero candidates | `SweepOutput.results == []` | *not an error* | Log WARNING, `discard_reason="No viable candidates found in sweep"` | `discarded` |
| `pydantic.ValidationError` loading sweep JSON | `SweepOutput.model_validate_json` | validation | Wrap in `PipelineValidationError` with Pydantic detail; abort before compute (Req 7.4) | *raises* |
| `PipelineValidationError` — path outside `research/` | `resolve_sweep_path` | validation | Raise before any file read (Req 14.4) | *raises* |
| `PipelineValidationError` — strategy not in `strategies` | FK precondition check | validation | Raise before stress/Zipline; zero `pipeline_runs` rows (Req 7.5) | *raises* |
| `PipelineValidationError` — range-based `ParameterSpace` | `run_adhoc` guard | validation | Raise listing exactly the offending keys (Req 9.4) | *raises* |
| `PipelineError` — `source` not in `{manual, agent}` | `run_full` guard | validation | Raise before any DB access (Req 2.11) | *raises* |
| `PipelineValidationError` — `winner_selection.metric` not in `METRIC_REGISTRY` | `__init__` semantic check (Q14) | validation | Raise at construction listing the valid metric keys. Applies when `mode == "single"` | *raises at construction* |
| `PipelineValidationError` — `winner_selection.weights` key not a `MetricWeights` field | `_build_winner_weights` (Q14) | validation | Raise at construction naming the unknown keys. Applies when `mode == "weighted"` | *raises at construction* |
| `DataNotAvailableError` — scenario data absent | `StressTestRunner` | isolated | Log WARNING naming the scenario, **skip that scenario**, continue with the rest (edge-case table) | unaffected |
| `DataNotAvailableError` — sweep symbols absent | `SweepEngine` / dry-run check | validation | Dry run: collect into the batch violation list. Live run: surfaces as a sweep failure | `error` (live) / *raises* (dry run) |
| `StressTestError` | `StressTestRunner` | isolated | Log WARNING, record on the candidate, treat the scenario as not-run, continue (Req 12.3) | unaffected |
| Stress threshold breach, `fail_action="ABANDON"` | `_breaches_thresholds` | isolated | Candidate `status="abandoned"`, `abandon_reason` set, excluded from Zipline (Req 2.4) | `abandoned` if all candidates abandoned |
| Stress threshold breach, `fail_action="ADVISORY"` | `_breaches_thresholds` | isolated | Log WARNING, append to `advisory_warnings`, candidate continues (Req 2.5) | unaffected |
| `ZiplineCompatibilityError` | `check_compatibility()` in `__init__` | fatal | **Propagate unwrapped.** Subclass of `BundleIngestError`; existing callers catching the parent keep working. Message includes the `--skip-zipline` remedy | *raises at construction* |
| `BundleIngestError` — bundle missing/invalid | `_validate_bundle` in Zipline | isolated then execution | Per-candidate: `status="error"`. If every candidate fails this way, log ERROR naming the symbols that succeeded | `error` |
| `CapitalAllocationError` | `ZiplinePortfolioEngine._validate_allocation` | isolated | Candidate `status="error"`. Indicates a pipeline bug — weights are always `{name: 1.0}` — so also log ERROR | `error` / `partial_success` |
| `ValueError` — strategy name or params rejected | `_validate_strategies` | isolated | Candidate `status="error"`, stack trace to `logger.exception`, loop continues (Req 3.1) | `error` / `partial_success` |
| Any other `Exception` during one candidate's Zipline run | candidate loop | isolated | `status="error"`, sanitized `error_message`, `logger.exception`, **continue** (Req 3.1, AC-3) | `partial_success` or `error` |
| `EvaluationError` — insufficient metrics | evaluator chain | isolated | Candidate `status="error"` with the structured diagnostic (`missing_metrics`) in the message; loop continues | `partial_success` / `error` |
| `EvaluationError` — registry unreachable | `EvaluationPipeline.__init__` | fatal | Wrap in `PipelineExecutionError` at construction. Fail-fast before any compute | *raises at construction* |
| `FileNotFoundError` — grid CSV absent | `SensitivityAnalyzer` | execution | Wrap in `PipelineExecutionError` naming the expected CSV path and the `sweep --verbose` remedy (Req 11.2). Because the pipeline always runs `verbose=True` (Q7) this is reachable only on a resumed run whose original sweep was not verbose | `partial_success` (main result preserved) |
| `ValueError` — insufficient grid rows | `SensitivityAnalyzer` | execution | Same wrap; sensitivity is optional so the pipeline result stands | `partial_success` |
| `sqlite3.OperationalError` with `database is locked` / `SQLITE_BUSY` | any persistence call | transient | Retry `sqlite_retry_attempts` times (default 3) with `sqlite_retry_backoff_ms` (default 100 ms) fixed backoff. On exhaustion raise `PipelineExecutionError` (NFR-2.2) | *raises after retries* |
| `sqlite3.OperationalError` — other (`no such table`, `disk I/O error`) | any persistence call | execution | No retry — retrying cannot fix a schema or device fault. Log ERROR, raise `PipelineExecutionError` | *raises* |
| `sqlite3.IntegrityError` — FK violation on `pipeline_runs` | `_persist_run` | execution | Should be unreachable: the precondition check runs first. If reached, log ERROR (indicates a concurrent deletion) and raise `PipelineExecutionError` | *raises* |
| `sqlite3.IntegrityError` — PK collision on `pipeline_candidates` | `_persist_candidates` | execution | Indicates a duplicate `(pipeline_id, rank, symbol)` — a pipeline bug. Log ERROR, raise `PipelineExecutionError` | *raises* |
| `pydantic.ValidationError` constructing `PipelineResult` | result assembly | execution | Log ERROR with the offending field, raise `PipelineExecutionError`. Never return a partially valid model | *raises* |
| `OSError` — sweep JSON unreadable | `_load_sweep_outputs` | execution | Log ERROR with the path, wrap in `PipelineExecutionError` | *raises* |
| `OSError` — registry directory not writable | `_ensure_schema` | execution | Wrap in `PipelineExecutionError` at construction. Fail-fast | *raises at construction* |
| `KeyboardInterrupt` / `SystemExit` | anywhere | fatal | **Never caught.** The per-candidate handler catches `Exception`, which excludes both by inheritance | *propagates* |

### Retry semantics (NFR-2.2)

```python
def _execute_with_retry(self, operation: Callable[[sqlite3.Connection], T]) -> T:
    """Run a DB operation with bounded retry on SQLITE_BUSY only.

    Only lock contention is retried. Schema faults, integrity violations and
    I/O errors are raised immediately — retrying cannot fix them and would
    only delay the diagnostic.
    """
    attempts = self._config.pipeline.sqlite_retry_attempts
    backoff_s = self._config.pipeline.sqlite_retry_backoff_ms / 1000.0
    last: sqlite3.OperationalError | None = None

    for attempt in range(1, attempts + 1):
        try:
            with sqlite3.connect(str(self._registry_db_path)) as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA busy_timeout=5000;")
                return operation(conn)
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            last = exc
            logger.warning(
                "Registry DB busy (attempt %d/%d): %s", attempt, attempts, exc, extra=_DOMAIN
            )
            if attempt < attempts:
                time.sleep(backoff_s)

    raise PipelineExecutionError(
        f"Registry DB remained locked after {attempts} attempts: {last}"
    ) from last
```

### Partial-progress guarantees (Req 19, NFR-2.1)

Each step commits its own results and nothing rolls back:

| Step | Own persistence | Survives a later failure? |
|---|---|---|
| Sweep | JSON + grid CSV on disk; `strategies` row via `INSERT OR REPLACE` | Yes — files and row remain |
| Stress test | `stress_test_results` rows (`persist=True`) | Yes |
| Zipline | **none** — `persist=False` by design (Q10) | N/A; metrics live in memory and reach `pipeline_candidates` |
| Evaluation | none per candidate (in-memory OR-gate, Decision E1) | N/A |
| Sensitivity | JSON + PNG under `research/sensitivity/` | Yes |
| Candidate persistence | `pipeline_candidates` rows | Yes |
| Winner status | one `UPDATE strategies` | Yes |
| Run record | one `INSERT pipeline_runs` | Yes — written even on the `error` path |

If the process is killed mid-run, everything already committed stays queryable (NFR-2.1). The missing `pipeline_runs` row is itself the signal that the run did not finish.

---

## Testing Strategy

### Dual approach

Property tests verify universal invariants across generated inputs; unit tests pin concrete examples, edge cases, and error conditions; integration tests verify wiring against real SQLite and real files. Together they cover what neither does alone: property tests catch the general failure (a status-resolution rule that misorders one multiset), unit tests catch the specific one (`--full-pipeline --verbose` must exit 2).

### Property-based testing

| Item | Choice |
|---|---|
| Library | **Hypothesis** — already in use across this repo (`.hypothesis/` cache present; `test_stress_test.py` uses `@given` / `@settings`) |
| Iterations | `@settings(max_examples=100)` minimum on every property test |
| Implementation | **One** property test per design property. 40 properties → 40 property tests |
| Tag format | `# Feature: research-pipeline-orchestrator, Property {n}: {property text}` immediately above each test |
| Not built from scratch | Hypothesis strategies only; no hand-rolled generator loops |

Shared strategies in `tests/unit/backtest/test_pipeline.py`:

```python
# Feature: research-pipeline-orchestrator — shared generators

_CORE_METRIC_KEYS = ("sharpe", "sortino", "max_drawdown", "calmar", "win_rate",
                    "profit_factor", "total_return", "num_trades")   # subset of METRIC_REGISTRY

st_param_key      = st.from_regex(r"\A[a-z][a-z0-9_]{0,14}\Z", fullmatch=True)
st_param_value    = st.floats(min_value=1.0, max_value=200.0, allow_nan=False, allow_infinity=False)
st_parameters     = st.dictionaries(st_param_key, st_param_value, min_size=1, max_size=6)
st_metric_value   = st.one_of(st.none(), st.floats(min_value=-10.0, max_value=10.0,
                                                  allow_nan=False, allow_infinity=False))
st_metrics        = st.fixed_dictionaries({k: st_metric_value for k in _CORE_METRIC_KEYS})
st_candidate_status = st.sampled_from(["approved", "discarded", "abandoned", "error", "screened_only"])
st_pipeline_status  = st.sampled_from(list(typing.get_args(PipelineStatus)))
st_symbol         = st.from_regex(r"\A[A-Z]{1,5}\Z", fullmatch=True)
st_strategy_name  = st.from_regex(r"\A[a-z][a-z0-9_]{0,20}\Z", fullmatch=True)
st_candidate      = st.builds(CandidateResult, symbol=st_symbol, rank=st.integers(1, 25),
                              parameters=st_parameters, status=st_candidate_status, ...)
st_sweep_output   = st.builds(SweepOutput, metadata=st_sweep_metadata,
                              results=st.lists(st_performance_profile, min_size=0, max_size=20))

# Adversarial families for Properties 21 and 33
st_adversarial_text = st.one_of(
    st.text(alphabet="'\";-- \\/\x00", min_size=1, max_size=40),
    st.sampled_from(["'; DROP TABLE strategies; --", "\\'; DELETE FROM pipeline_runs; --",
                     "\x00truncated", "ünïcodé", "a" * 5000]),
    st.text(min_size=0, max_size=200),
)
st_traversal_path = st.one_of(
    st.builds(lambda n: "research/" + "../" * n + "etc/passwd", st.integers(1, 8)),
    st.builds(lambda n: "research\\" + "..\\" * n + "windows\\system32", st.integers(1, 8)),
    st.sampled_from(["/etc/passwd", "C:\\Windows\\System32\\config\\SAM",
                     "research_evil/out.json", "researchx/out.json", "../research/out.json"]),
)
```

Generator obligations flowing from the prework edge-case classifications:

- Empty candidate lists (Req 7.2, 7.3) — `min_size=0` on `st_sweep_output.results`.
- `top_n` at, below, and above the cap; `top_n=None` (Req 2.9, 3.5).
- Zero-scenario and many-scenario configurations (Req 2.3).
- `max_zipline_candidates` at both bounds, 1 and 25 (Req 3.4).
- `None` metric values throughout — every `MetricsProfile` field is `float | None` (Req 4.1).
- Failure subsets including empty, singleton, and full (Req 3.1, 12.3, 19.3).
- Adversarial text in every persisted column (Req 5.6).
- Path traversal, absolute, sibling-prefix, and legitimate-nested families (Req 14.4).

### Unit tests — example and edge case

Concrete cases that carry no universal quantifier:

| Test | Criterion |
|---|---|
| Six engine handles present and identical to the injected mocks | 1.1 |
| `__init__` signature accepts the four named parameters | 1.2 |
| `__mro__ == (ResearchPipeline, object)` | 1.5 |
| `PipelineResult.model_fields` covers the required set; `frozen` is `True` | 4.1 |
| Happy-path mocked run invokes `run_sweep` once with the passed arguments | 2.2 |
| `check_compatibility()` called **exactly once** during construction, never during `run_full` | Q9 |
| `SweepOutput(results=[])` → `PipelineValidationError`, zero engine calls | 7.2, 7.3 |
| Analyzer raising `FileNotFoundError` → `PipelineExecutionError` naming the CSV and the `--verbose` remedy | 11.2 |
| `run_evaluate_only` delegates once and returns the result unchanged | 13.1, 13.2 |
| Unknown strategy name → `PipelineValidationError` naming the strategy | 13.3 |
| `--top-n`, `--skip-zipline`, `--dry-run`, `--start`/`--end` each forwarded | 14.2, 14.5, 14.6, 14.7 |
| Every `run_*` return annotation resolves to a Pydantic model or container thereof | 15.1 |
| `PipelineValidationError`/`PipelineExecutionError` subclass `PipelineError`; all three in `errors.__all__` | 15.3 |
| `--full-pipeline --verbose` → `SystemExit(2)` with both flags named in stderr | 18.2, AC-22 |
| Sweep JSON exists on disk at the moment the first stress call is recorded | 19.1 |
| `run_sweep_with_reference` returns the sweep keys with the reference candidate present | 10.2 |
| `BaseStrategy.parameters` returns a **copy** — mutating it leaves internal state unchanged | Q4 |
| Zero-arg construction of an existing strategy implementation still works | Q4 |
| `StressTestRunner(allowed_statuses=None)` preserves `{evaluated, agent_review}` | Q2 |
| `params_override` supplied → `_load_strategy_params` never called | Q3 |
| `ZiplinePortfolioEngine.run(persist=False)` → zero `strategies` writes; `persist=True` → unchanged behaviour | Q10 |
| `_build_evaluator_chain()` yields the same evaluator classes, order, and thresholds as `EvaluationPipeline`'s internal chain | Q15 drift guard |

### Smoke tests

| Test | Criterion |
|---|---|
| Importing `pipeline.py` loads no `src.live` / `src.dashboard` / `src.notifications` module | 1.4, NFR-4.1, AC-11 |
| Importing `pipeline.py` loads no `asyncio`, `janus`, `threading`, `vectorbt`, or `zipline` module | Thread boundary, deferred imports |
| AST scan: no `print`, `input`, `sys.exit` call node in `pipeline.py` | 15.4, 15.5 |
| AST scan: no SQL string built by f-string, `%`, `.format()`, or `+` concatenation | 5.6, AC-24 |
| `PRAGMA table_info` column sets for `pipeline_runs` and `pipeline_candidates` match the DDL exactly | 5.2 |
| `sqlite_master` SQL for `pipeline_runs` contains the `FOREIGN KEY (strategy_name)` clause | 5.3 |
| Patched `time.perf_counter` is called and the reported duration matches the stub delta | 20.4 |

### Integration tests (`tests/integration/backtest_pipeline/test_pipeline_e2e.py`)

Real SQLite file, real filesystem, mocked Zipline and vectorbt engine internals (1–3 examples each, never 100 — these exercise infrastructure wiring, not input-dependent logic):

1. **Full pipeline, all-pass** — real registry DB; assert one `pipeline_runs` row, N `pipeline_candidates` rows, exactly one `strategies` status write, `status="approved"` (AC-1, AC-4).
2. **All-discard** — `status="discarded"`, `discard_reason` populated, strategy `.py` archived to `.failed_strategies/` exactly once (AC-2).
3. **One candidate fails Zipline** — remaining candidates complete, `status="partial_success"` (AC-3).
4. **`--skip-zipline`** — `status="screened_only"`, row persisted, zero stress/Zipline calls (AC-5).
5. **`source="agent"`, all pass** — `strategies.status == "agent_review"`, `strategies.source == "agent"` (AC-6).
6. **ABANDON scenario** — candidate excluded before Zipline; `pipeline_candidates.status == "abandoned"` (AC-7).
7. **`dry_run=True`** — zero rows written, zero compute, `status="dry_run_passed"` (AC-8).
8. **Transaction boundaries** — inject an evaluation failure after Zipline; assert sweep JSON and `stress_test_results` rows survive and `pipeline_runs` is still written (AC-10).
9. **CLI `--from-sweep`** — write a real SweepOutput JSON under `research/`; assert `run_from_sweep` invoked with the deserialized model (AC-14).
10. **CLI `--from-sweep` outside `research/`** — `PipelineValidationError`, no file read (AC-16).
11. **`run_from_sweep` with an unregistered strategy** — `PipelineValidationError`, zero rows (AC-20).
12. **Re-run history** — two runs of the same strategy produce two rows with distinct `pipeline_id`s (Req 5.4).
13. **`source` column migration** — construct against a legacy DB lacking the column; assert the column is added, existing rows read `'manual'`, and a second construction is a no-op (Req 16.2).
14. **`max_zipline_candidates` cap** — sweep yields 12 candidates, cap 5 → exactly 5 Zipline runs (AC-15).
15. **CLI dispatch** — `research.py pipeline` and `sweep --full-pipeline` both route to `run_full` (Req 14.1, 18.1).

### Coverage targets

`src/backtest/pipeline.py` sits on the **standard path** (80 % target per tech §5): it is research-side, opens no socket, submits no order, and touches neither the live order path nor the data-ingestion layer. The 100 % critical-path requirement covers `src/live/` order flow and `src/data/` ingestion — neither is reached here. The property suite plus the integration suite is expected to exceed 90 % in practice; 80 % is the gate.

### Test isolation

- Every DB test uses a `tmp_path` SQLite file — never the real `research/strategy_registry.sqlite`.
- Every filesystem test writes under `tmp_path` — never the real `research/` tree.
- Zipline and vectorbt are always mocked in unit tests; `check_compatibility` returns a stub dict.
- `tests/unit/backtest/` imports nothing from `src/live/` (architecture §10).
- No network access in any test.

---

## MTF / Risk / Data Guardrails Checklist (framework §5)

### Timeline & Data Integrity

| Check | Status | Justification |
|---|---|---|
| Closed Bars Only | **PASS** | The pipeline never constructs or slices bars. Every engine it calls reads completed bars from `ParquetStore`; there is no live accumulator and therefore no partial bar to expose. |
| 1-Minute Atomic Baseline | **N/A — justified** | This rule governs *live* aggregation from the configured base interval. The pipeline forwards a caller-supplied `bar_size` to engines that read pre-aggregated Parquet files. It performs no fold, hardcodes no interval, and treats `bar_size` purely as an opaque routing key validated against `VALID_BAR_SIZES`. |
| UTC Normalization | **PASS** | Every timestamp the pipeline produces is `datetime.now(tz=UTC).isoformat()`. `start_date`/`end_date` are timezone-aware UTC datetimes from the CLI's `_parse_date`. No naive timestamp is created or stored. |
| Contiguous Index | **N/A — justified** | Contiguity is asserted at the data layer, where placeholder bars are generated, and again by the engines that construct DataFrames. The pipeline never holds a DataFrame — it passes symbols and date ranges and receives metric dictionaries. |
| Parquet Filename Metadata | **N/A — justified** | The pipeline performs no Parquet read or write. All file access goes through `ParquetStore`, which owns the naming and append-and-rename contract. |
| Cross-Timeframe Verification | **N/A — justified** | No aggregation occurs. The pipeline never emits a higher-timeframe bar, so there is nothing to verify against constituents. |
| Staleness Guard | **N/A — justified** | Staleness detection targets a *live* tick feed silently disconnecting. Historical Parquet data cannot go stale mid-run. Data *coverage* is verified instead — the dry-run path checks `get_existing_range()` against the requested window (Req 17.1). |

### Risk & Execution Safety

| Check | Status | Justification |
|---|---|---|
| Janus Inbound / Direct Outbound | **N/A — justified** | `research.py` is a synchronous single-threaded process with no ibapi thread, no asyncio loop, and no TWS socket. Janus bridges ibapi↔asyncio; with neither present the rule has no subject. Verified negatively: `pipeline.py` imports no `janus`, `asyncio`, or `threading`. |
| 3-Policy Order Lifecycle | **N/A — justified** | No order is constructed. TIF policy applies to `ibapi.Order` objects on the live path. |
| GTC Bracket Children | **N/A — justified** | No bracket, no child order. Simulated fills inside vectorbt/Zipline are not exchange orders. |
| 10-Gate Risk Matrix | **N/A — justified** | The risk gate intercepts *outbound orders*. Nothing outbound exists here. The pipeline's analogue is the validation gate (Req 2.1) plus stress thresholds, both documented above. |
| Signal Freshness Windows | **N/A — justified** | Freshness measures wall-clock lag between bar close and signal arrival for a *live* order decision. Backtests replay historical bars where the concept is undefined. |
| No-Fly Zone (Close) | **N/A — justified** | The zone blocks *live* entries 15:55–16:00 ET. Simulated entries have no market impact and no settlement risk. |
| Daily Strategy Wake | **N/A — justified** | Scheduled wake governs the live runtime engine. The pipeline is invoked on demand by an operator or an agent, not by a market clock. |
| Write-Ahead Order Audit | **N/A — justified** | No order ID is allocated and no `placeOrder()` is called, so there is no pre-transmission persist to guarantee. The pipeline's analogue — persist results before returning — is covered by Req 19 and the partial-progress table. |
| PermId Tracking | **N/A — justified** | PermIds are assigned by IBKR on live order acknowledgement. Simulated trades have no PermId. |
| Decimal Money Path | **N/A — justified** | Tech §1's hybrid split assigns `Decimal` to the money path — live order sizing, PnL accounting, capital allocation, fees, risk-gate comparisons — and `float64` to the signal/indicator layer. The pipeline computes no real-money quantity, submits no order, and reads no account balance; `initial_capital` is a simulation input. Every engine it composes returns `float`/`np.float64`, so introducing `Decimal` would add conversions at every boundary with zero correctness benefit. Detailed in §Numeric Precision. |

No checklist item conflicts with a design decision, so there is no blocking issue to escalate.

---

## Anti-Overengineering Compliance

### Scope Confirmation

- Initial target scope: 10 instruments. The pipeline's per-symbol loop is a plain `for`; scaling to 100+ needs no structural refactoring.
- Maximum concurrent strategies: 10. The pipeline runs one strategy per invocation with `max_zipline_candidates` (≤ 25) candidates.
- Single operator — no multi-tenant, no auth, no per-user state.
- Single broker — IBKR only. The pipeline touches no broker at all.
- Deployment targets: Windows local host AND headless Linux VPS.

### Technology Constraints Verified

- [x] Native host Python venv (no Docker, no containers)
- [x] Cross-platform (Windows + Linux VPS); no OS-specific code and no `sys.platform` branch required
- [x] All paths use `pathlib.Path`; no hardcoded separator or string concatenation
- [x] SQLite for all persistence (no PostgreSQL, no Redis, no external DB)
- [x] YAML for configuration (no etcd, no Consul, no config server)
- [x] asyncio for concurrency — **not used here**; the research path is synchronous single-process. No Celery, no RabbitMQ, no distributed queue
- [x] Single-process architecture (no microservices, no service mesh)
- [x] Direct Python imports for module communication (no RPC, no gRPC, no internal REST)
- [x] File-based logging via the existing `configure_logging()` (no ELK, no Datadog)
- [x] Telegram for notifications — **not used here**; the pipeline sends no notification
- [x] Headless-capable: no GUI dependency, no interactive prompt, no `print` inside `pipeline.py`

### Complexity Budget

- [x] **No abstract factory patterns unless 3+ concrete implementations exist today.** No factory. Engines are instantiated directly in `__init__`.
- [x] **No plugin discovery unless 3+ plugins exist today.** None. `EVALUATOR_REGISTRY` is a pre-existing plain dict, reused as-is; winner-selection modes are a three-value `Literal` with explicit `if`/`elif` dispatch, not a registry.
- [x] **No generic middleware chains.** The pipeline is a linear sequence of named method calls. No hooks, no interceptors, no pluggable stages.
- [x] **No event bus abstractions.** No queue, no pub/sub. Direct returns only.
- [x] **No ORM layers.** Raw `sqlite3` with explicit parameterized SQL.
- [x] **No multi-broker abstractions.** No broker interface is touched.
- [x] **No new ABC.** `ResearchPipeline` is a concrete class with one implementation. `AbstractStrategyEvaluator` and `BaseStrategy` remain the only architecturally mandated interfaces, and both pre-exist.
- [x] **No interface with a single implementation.** None created.
- [x] **Inheritance depth 1** (`object → ResearchPipeline`), well inside the max-2 rule.
- [x] **No new dependency.** `pydantic`, `sqlite3`, `uuid`, `json`, `logging`, `pathlib`, `time`, `datetime` are all stdlib or already pinned. `hypothesis` and `pytest` are already dev dependencies.
- [x] **Explicit over clever.** `_resolve_status` is an ordered chain of explicit `if` statements matching the documented precedence table — no rule engine, no priority map, no strategy pattern.
- [x] **Reuse over recreation.** `MetricWeights`, `PolarityConfig`, `RankingEngine`, `ParameterSpace`, `ParamRange`, `build_param_grid`, `SweepConfig`, `EVALUATOR_REGISTRY`, `METRIC_REGISTRY`, `SweepOutput`, `StressScenario`, `StressTestResult`, `EvaluationResult`, `SensitivityResult`, `AdhocConfig`, and `AdhocBacktestResult` are all consumed unchanged. The only new models are the three pipeline-local result models and the three config sections.
- [x] **Minimal engine changes.** Five optional, default-preserving parameters (`allowed_statuses`, `params_override` ×2, `persist`, `parameter_space_override`) and one additive `BaseStrategy.__init__`. No signature is broken; no existing caller changes.

### Justified Duplication Register

| What | Why it is not shared | Follow-up |
|---|---|---|
| `_build_evaluator_chain()` (~10 lines mirroring `EvaluationPipeline.__init__`) | Sharing requires a new public accessor on `EvaluationPipeline`, and `evaluation.py` is outside this feature's file list. Per-candidate evaluation must have zero side effects (Decision E1). | Accepted (Q15). Add a public `EvaluationPipeline.build_evaluator_chain()` accessor when Feature 7.1 brings `evaluation.py` into scope. Equality test guards against drift in the meantime. |

---

## Requirements Traceability

| Requirement | Design element |
|---|---|
| 1.1–1.5 | §Architecture (composition diagram, class hierarchy), `__init__` |
| 2.1 | `validate_strategy()` first call in `run_full`; Property 2 |
| 2.2–2.7 | §Execution Flow; Properties 3–7 |
| 2.8 | `PipelineResult`; Property 8 |
| 2.9–2.10 | `_resolve_top_n`, dry-run branch; Properties 9–10 |
| 2.11 | `_map_source_to_status`; Property 12 |
| 2.12 | §Error Handling Matrix; Property 13 |
| 3.1–3.5 | Candidate loop, `_resolve_status`; Properties 9, 14–16 |
| 4.1–4.7 | `PipelineResult`, `PipelineStatus`, `_build_summary`; Properties 8, 16–18 |
| 5.1–5.6 | §Database Schemas, `_persist_run`, §Security; Properties 19–21 |
| 6.1–6.3 | `run_screen_only`; Property 22; refinement R1 |
| 7.1–7.5 | `run_from_sweep`, FK precondition; Properties 23–26 |
| 8.1–8.3 | Skip-zipline branch; Properties 19, 27 |
| 9.1–9.4 | `run_adhoc`, `_parameter_space_to_adhoc_config`; Properties 28–29; refinement R2 |
| 10.1–10.3 | `run_sweep_with_reference`, Q13; Property 30; refinement R3 |
| 11.1–11.2 | `run_sensitivity`; Property 31 |
| 12.1–12.3 | `run_stress_test_scenarios`; Property 32 |
| 13.1–13.3 | `run_evaluate_only` (full delegation) |
| 14.1–14.8 | §CLI additions, `resolve_sweep_path`, `_print_pipeline_summary`; Properties 33–34 |
| 15.1–15.6 | §errors.py additions, §Style Conventions; Properties 35–36 |
| 16.1–16.5 | `_ensure_schema`, `_ensure_source_column`, `_persist_winner_status`; Properties 12, 19, 37–38 |
| 17.1–17.3 | `_dry_run_checks`; Properties 10–11 |
| 18.1–18.2 | Mutually exclusive argparse group; refinement R4 |
| 19.1–19.4 | §Partial-progress guarantees; Property 39 |
| 20.1–20.4 | `time.perf_counter()`, ISO 8601 UTC; Property 40 |
| NFR-1.1–1.2 | §Performance and Initialization Boundaries (sequential Zipline, no added overhead) |
| NFR-2.1–2.2 | §Partial-progress guarantees, `_execute_with_retry` |
| NFR-3.1–3.2 | §Style Conventions (`pathlib`, no platform branch) |
| NFR-4.1–4.2 | §Security, import-linter contract, Pydantic boundaries |
| Q1–Q12 | Implemented as approved; corrections C1–C3 documented |
| Q13–Q15 | §Resolved Decisions — all closed |
| Issue #10 | `--skip-zipline` → `screened_only`; no hard fail when Zipline is unavailable |
| Issue #16 | Registry DB is the source of truth; `optimized_params.json` consumed only via `--from-sweep` |
| Issue #24 | This design; idempotent-overwrite wording superseded by Req 5.4 insert-only history |
| Issue #25 | `source` column, `agent_review` / `abandoned` statuses |
| Issue #26 | `agent_report_json` column, NULL for manual runs |
