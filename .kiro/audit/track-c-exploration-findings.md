# Track C — Unconstrained Exploration Audit Findings

**Date**: 2026-09-03
**Auditor**: Kiro (automated)
**Scope**: Full repository — src/, tests/, config, steering rules, and all `.kiro/specs/**/*.md` feature specs. Phases 1–3 built; Phases 4–8 unbuilt.
**Track C permission**: Proposals may break steering rules if the alternative is genuinely better. Every rule broken is surfaced explicitly.

---

### C-01: Split `src/live/` into `src/gateway/` and `src/execution/` before Phase 4 begins

- **Area affected**: `src/live/` (10 planned files), `architecture.md` §3-§4
- **Supersedes spec?**: n/a — no Phase 4 specs exist yet, but this would reshape how those specs are written
- **Current approach**: `architecture.md` §3 places all live trading code in a single `src/live/` package: `gateway.py`, `execution.py`, `risk.py`, `state.py`, `capital.py`, `drift.py`, `rate_limiter.py`, `order_ids.py`, `shutdown.py`. The isolation rule is `src/live/` ↛ `src/backtest/` and vice versa.
- **Rule(s) broken**: `architecture.md` §2 (project layout), §3 (module responsibilities — `src/live/` file table), §4 (cross-contamination DAG). `product_requirements.md` §6 (build order references `src/live/`). `tech_constraints.md` §8 (import-linter contracts reference `src/live/`).
- **Why the rule exists**: The monolithic `src/live/` package was designed to keep all live-trading concerns in one place for simplicity and to enforce a single isolation boundary against backtest code.
- **Proposed alternative**: Split into two packages:
  - `src/gateway/` — TWS connection, janus bridge, reconnection, rate limiter, order ID dispenser (`gateway.py`, `rate_limiter.py`, `order_ids.py`, `reconnection.py`). This is the **infrastructure layer** — it knows about ibapi, janus, and TCP sockets but nothing about trading logic.
  - `src/execution/` — execution manager, risk gates, virtual ledger, state persistence, capital allocation, drift monitor, shutdown, kill switch (`execution.py`, `risk.py`, `state.py`, `capital.py`, `drift.py`, `shutdown.py`). This is the **domain layer** — it knows about strategies, signals, and orders but not about wire protocols.
  
  The dependency direction is one-way: `src/execution/` → `src/gateway/` (execution calls gateway to place orders), never the reverse.
- **What it achieves / why it might be better**: 
  1. **Testability without TWS**: The execution layer (risk gates, capital allocation, virtual ledger, drift monitor) can be fully unit-tested with a mock gateway interface, without any ibapi or janus dependency. Currently, the flat `src/live/` package makes it too easy to let ibapi types leak into risk/execution logic.
  2. **Clearer ownership boundary**: Gateway is infrastructure (managed by reconnection/heartbeat), execution is business logic (managed by strategy dispatch). Different change frequencies, different failure modes.
  3. **Phase 8 readiness**: Universe strategies need the execution layer (delta orders, portfolio risk) but interact with the gateway differently (batch submission, no real-time feed). Separating them means Phase 8 doesn't need to modify the gateway.
  4. **Cheapest possible time to restructure**: Phase 4 hasn't started. Zero code to move. The cost is entirely in updating steering docs and import-linter contracts.
- **Tradeoffs and risks of adopting it**: Adds one more package to the project. import-linter needs 2 contracts instead of 1 for the live boundary. Steering docs need more lines. Developers now need to know two packages instead of one.
- **Blast radius**: `architecture.md` §2-§4 (project layout, file tables, DAG), `product_requirements.md` §6 (build order), `tech_constraints.md` §8 (import-linter), all future Phase 4-5 specs. `Speculative: targets unbuilt phase`. Zero code changes since `src/live/` doesn't exist yet.
- **Safety-critical flag**: NO — this is a structural reorganization before any live-path code exists.
- **Status**: Done — architecture.md §1-§4 updated: project layout, file tables (src/gateway/ + src/execution/), cross-contamination DAG, __all__ section, all src/live/ references replaced

- **Area affected**: `research.py` (2,470 lines), `product_requirements.md` §6
- **Supersedes spec?**: n/a — research.py predates specs and was never formally specified
- **Current approach**: `research.py` is a monolithic 2,470-line file using `argparse` with 13 subcommands. Each subcommand handler (`_cmd_sweep`, `_cmd_pipeline`, etc.) is a 50-150 line function in the same file, with shared helpers (`_build_parser`, `_parse_date`, `_validate_bar_size`). The dependency wiring for each command is inline.
- **Rule(s) broken**: `architecture.md` §2 ("No ad-hoc utility files at project root. All code lives under `src/`."). `architecture.md` §8 (the file violates single-responsibility — it's a parser, a DI container, and a dispatcher).
- **Why the rule exists**: The "all code under `src/`" rule prevents sprawl. The entry point files (`research.py`, `live.py`) are explicitly exempt as thin entry points.
- **Proposed alternative**: Refactor `research.py` into a thin entry point that delegates to `src/cli/research.py` (or equivalent), with each subcommand as a separate module under `src/cli/commands/`. Use `click` or `typer` instead of `argparse` for cleaner subcommand composition and automatic type coercion.
  
  However, the more conservative and likely-better approach: keep `argparse` (no new dependency), but move the command handlers and shared utilities into `src/cli/` modules, leaving `research.py` as a ~20-line thin entry point. This follows the existing pattern without adding a new library.
- **What it achieves / why it might be better**:
  1. `research.py` shrinks from 2,470 lines to ~20 lines (thin dispatcher).
  2. Each command handler becomes independently testable (currently testing `_cmd_sweep` requires importing the entire 2,470-line file).
  3. When `live.py` is built (Phase 4), it can share CLI infrastructure (e.g., date parsing, config loading, bar-size validation) via `src/cli/` without duplicating code.
  4. The `_build_parser` function alone is 250+ lines — a code smell for a function whose only job is argparse configuration.
- **Tradeoffs and risks of adopting it**: Refactoring a 2,470-line working file risks regressions. Import paths for anything that tests CLI commands would change. The current monolith works and has been stable through 13 features.
- **Blast radius**: `research.py`, new `src/cli/` package, possibly `architecture.md` §2 and §3 (to document the new package). 0 steering rule changes needed if `src/cli/` is treated like any other `src/` subpackage.
- **Safety-critical flag**: NO — research-only path, no live-money impact.
- **Status**: Done — src/cli/ added to architecture.md §2 project layout tree

---

### C-03: Replace the janus thread-bridge mandate with a simpler `asyncio.run_in_executor()` pattern for ibapi

- **Area affected**: `tech_constraints.md` §2, `architecture.md` §3 (`src/live/gateway.py`), all Phase 4 specs
- **Supersedes spec?**: Would supersede the threading model described in `tech_constraints.md` §2 and any future Phase 4.1 spec's design
- **Current approach**: The mandatory threading pattern in `tech_constraints.md` §2 requires: EReader thread → ibapi queue.Queue → EClient.run() thread → `janus_queue.sync_q.put()` → `await janus_queue.async_q.get()` → dispatcher → per-strategy `asyncio.Queue` fan-out. Janus is the ONLY permitted thread-boundary crossing mechanism. `asyncio.run_coroutine_threadsafe()` and `loop.call_soon_threadsafe()` are explicitly banned.
- **Rule(s) broken**: `tech_constraints.md` §2 (entire ibapi thread bridge section — the janus mandate, the `run_coroutine_threadsafe` ban, the `call_soon_threadsafe` ban). `product_requirements.md` §7 (janus listed as required dependency).
- **Why the rule exists**: Janus provides a proven dual-interface queue (sync put, async get) that avoids the common pitfall of calling asyncio primitives from a non-asyncio thread. The explicit bans on `run_coroutine_threadsafe` and `call_soon_threadsafe` exist because those APIs are easy to misuse (forgotten exception handling, reference cycle risks, no backpressure).
- **Proposed alternative**: Use `loop.call_soon_threadsafe()` with a standard `asyncio.Queue` instead of janus. The pattern:
  ```python
  # In EWrapper callback (ibapi thread):
  loop.call_soon_threadsafe(async_queue.put_nowait, event_dict)
  
  # In asyncio dispatcher:
  event = await async_queue.get()
  ```
  This eliminates the janus dependency entirely. `call_soon_threadsafe` is a CPython-guaranteed thread-safe method on the event loop — it's not "easy to misuse" if the usage is confined to a single function (`_enqueue_event`) that all EWrapper callbacks funnel through. The concerns about "forgotten exception handling" apply equally to janus (a full janus queue raises on `put_nowait` too).
  
  The existing `ResearchClient` already demonstrates that a simple `queue.Queue` bridge works perfectly. The async version is the natural evolution, not a radical departure.
- **What it achieves / why it might be better**:
  1. **One fewer dependency** — janus is a small library but it's still an external dependency with its own release cycle and potential compatibility issues.
  2. **Simpler mental model** — developers only need to understand `asyncio.Queue` (stdlib) instead of janus's dual-interface semantics.
  3. **Better backpressure semantics** — `asyncio.Queue(maxsize=N)` with `put_nowait` raises `QueueFull` synchronously in the ibapi thread, giving immediate feedback. Janus's sync side blocks by default, which could stall the ibapi message loop.
  4. **Smaller API surface** — `call_soon_threadsafe` + `asyncio.Queue` is 2 stdlib APIs. Janus adds a third-party abstraction layer over the same fundamental mechanism.
- **Tradeoffs and risks of adopting it**:
  1. `call_soon_threadsafe` schedules a callback on the event loop's thread — if the loop is blocked (e.g., by a long-running coroutine), the callback is deferred. This is true of janus too (it uses the same mechanism internally), but janus makes it less visible.
  2. `put_nowait` on a full `asyncio.Queue` raises `QueueFull` — the ibapi thread callback would need to handle this (log and drop, or use an unbounded queue). Janus's sync side has the same issue (sync `put()` blocks, `put_nowait()` raises).
  3. Removes a stated architectural invariant. Any Phase 4 code review would need to accept the new pattern.
  4. **Risk of misuse**: The `call_soon_threadsafe` ban exists for a reason — in the hands of a less-careful developer, it could be used to schedule arbitrary coroutines from the ibapi thread, creating hard-to-debug timing issues. Confining it to a single `_enqueue_event()` function mitigates this, but the janus pattern is arguably more foolproof.
- **Blast radius**: `tech_constraints.md` §2 (full rewrite of thread bridge section), `product_requirements.md` §7 (remove janus from deps), all future Phase 4 specs. `Speculative: targets unbuilt phase`.
- **Safety-critical flag**: YES — threading / live path. If `call_soon_threadsafe` is used incorrectly (e.g., scheduling a coroutine that mutates shared state without proper sequencing), it could cause race conditions in the live order path. The mitigation is to confine its usage to a single function that only does `queue.put_nowait()`.
- **Status**: Rejected — C-09 selected instead (keep janus, scoped exception for kill switch only)

---

### C-04: Allow `generate_signals()` to return `SignalOutput` directly instead of a raw dict

- **Area affected**: `src/strategy/base.py`, `src/strategy/models.py`, `contracts.md` §2 and §4
- **Supersedes spec?**: Would modify `.kiro/specs/base-strategy-validation-gate/design.md` (the BaseStrategy interface definition)
- **Current approach**: `generate_signals()` returns a plain `dict` (typed as `SignalDict` TypedDict after B-009). The execution layer validates it through `SignalOutput` Pydantic model post-hoc. This two-step pattern (return dict → validate externally) was a deliberate design choice to keep strategies decoupled from Pydantic.
- **Rule(s) broken**: `contracts.md` §4 ("Validate every signal via `SignalOutput` before routing to execution manager" — the proposal changes WHERE validation happens, not WHETHER it happens). `contracts.md` §2 ("No imports from `src/live/` or `src/backtest/`" — `SignalOutput` is in `src/strategy/models.py` so this isn't actually violated, but the spirit of keeping strategies lightweight is challenged).
- **Why the rule exists**: The dict return pattern keeps `generate_signals()` a pure function that doesn't need to know about Pydantic validation. Strategies can be authored without understanding the validation framework. The execution layer owns validation as a trust boundary.
- **Proposed alternative**: Allow (but don't require) strategies to return `SignalOutput` directly. The execution layer accepts either `dict` or `SignalOutput`:
  ```python
  result = strategy.generate_signals(data)
  if isinstance(result, SignalOutput):
      signal = result  # Already validated by Pydantic construction
  else:
      signal = SignalOutput.model_validate(result)  # Validate raw dict
  ```
  This is strictly additive — existing dict-returning strategies continue to work. New strategies can choose to return `SignalOutput` for compile-time safety.
- **What it achieves / why it might be better**:
  1. **Fail-fast at construction**: A strategy returning `SignalOutput(signal=2, ...)` gets an immediate `ValidationError` inside `generate_signals()` rather than a delayed rejection in the execution layer.
  2. **Better IDE experience**: Constructing a `SignalOutput` gives autocomplete and type checking for all required fields.
  3. **No downside for existing strategies**: The dict path remains fully supported.
- **Tradeoffs and risks of adopting it**:
  1. Pydantic construction overhead (~10-50μs per signal) inside the 100ms computation budget. For strategies already near the budget, this matters.
  2. Strategies that construct `SignalOutput` implicitly depend on `src/strategy/models.py`, adding a coupling that the current pattern avoids.
  3. Two valid return types complicates type annotations and documentation.
- **Blast radius**: `src/strategy/base.py` (annotation change), `src/strategy/models.py` (no change), execution layer (isinstance check — Phase 4). Spec rework: `.kiro/specs/base-strategy-validation-gate/design.md` update.
- **Safety-critical flag**: NO — this is a type-system enhancement in the strategy layer, not the money path.
- **Status**: Done — generate_signals() return annotation changed to `SignalDict | SignalOutput`, TYPE_CHECKING import updated for all string-enum config fields instead of `@field_validator` string checks

- **Area affected**: `src/core/config.py` (8+ validator methods)
- **Supersedes spec?**: n/a — config.py predates specs and has been stable
- **Current approach**: Config fields like `trading_mode`, `drawdown_reference`, `reconciliation_policy`, `shutdown.mode`, `execution.lifecycle_policy` are typed as `str` with `@field_validator` methods that check against a hardcoded set of valid values. For example:
  ```python
  trading_mode: str = "paper"
  
  @field_validator("trading_mode")
  @classmethod
  def _validate_trading_mode(cls, v: str) -> str:
      if v not in ("live", "paper"):
          raise ValueError(...)
      return v
  ```
- **Rule(s) broken**: None directly — this is a code quality improvement that doesn't violate any stated rule. However, the current pattern was established during Feature 1.1 spec implementation and has been preserved across all subsequent features.
- **Why the rule exists**: The `str` + validator pattern was likely chosen before the team standardized on Pydantic v2's `Literal` support, or for flexibility in case the set of valid values needed to be dynamic (it hasn't).
- **Proposed alternative**: Replace each `str` + `@field_validator` pair with `Literal`:
  ```python
  trading_mode: Literal["live", "paper"] = "paper"
  # No validator needed — Pydantic enforces the Literal at validation time
  ```
  This applies to at least 8 fields across `IBKRConfig`, `RiskConfig`, `ShutdownConfig`, `ExecutionConfig`, and `DriftConfig`.
- **What it achieves / why it might be better**:
  1. **Less code**: Each conversion removes a 5-line validator method. ~40 lines of boilerplate eliminated.
  2. **Better type narrowing**: Downstream code can match on `config.ibkr.trading_mode` and mypy knows it's `"live" | "paper"`, not `str`.
  3. **Self-documenting**: The valid values are visible in the type annotation itself, not hidden in a validator body.
  4. **Pydantic-idiomatic**: This is exactly what `Literal` types are for in Pydantic v2.
- **Tradeoffs and risks of adopting it**:
  1. Pydantic's `Literal` error messages are less customizable than hand-written validators. The current validators produce messages like "trading_mode must be 'live' or 'paper', got 'X'" which is slightly friendlier.
  2. If a field ever needs to accept dynamic values (e.g., loaded from a plugin registry), `Literal` can't do that. But none of these fields have shown that need.
  3. Test assertions that check for specific error messages would need updating.
- **Blast radius**: `src/core/config.py` (8 validator methods removed, 8 field types changed). Tests in `tests/unit/core/test_config.py` that assert specific error messages. No steering doc changes.
- **Safety-critical flag**: NO — config validation layer, not the money path. The same values are accepted/rejected either way.
- **Status**: Done — 6 fields converted to Literal types (trading_mode, drawdown_reference, daily_drawdown_reference, reconciliation_policy, shutdown.mode, lifecycle_policy), 6 validator methods removed, 1 test match pattern updated

---

### C-06: Introduce a shared `BarData` Pydantic model as the canonical bar type across the system

- **Area affected**: `src/data/`, `src/backtest/`, `src/strategy/`, future `src/live/`
- **Supersedes spec?**: Would inform Phase 4.3 spec (Live Market Data Feed & Bar Aggregator) design
- **Current approach**: Bars flow through the system as either:
  1. `dict[str, Any]` — from ibapi callbacks through `ResearchClient._bar_to_dict()` (keys: timestamp, open, high, low, close, volume, wap, bar_count)
  2. `pd.DataFrame` — with canonical OHLCV columns (timestamp index, open, high, low, close, volume as float64)
  3. `dict[str, np.ndarray]` — inside `VectorbtAdapter.execute_vectorized()` (keys: open, high, low, close, volume)
  
  There is no single typed model for a bar. The canonical schema is enforced by convention (data_pipeline.md §5) and by `ParquetStore._validate_schema()` at the Parquet boundary.
- **Rule(s) broken**: `contracts.md` §5 ("Three critical checkpoints — all data crossing trust boundaries MUST pass through Pydantic") — bar data currently crosses the ibapi→storage and storage→strategy boundaries without Pydantic validation. The DataFrame schema is enforced by manual assertion, not by a Pydantic model.
- **Why the rule exists**: The Pydantic validation boundary rule exists to catch malformed data at trust boundaries. The current approach relies on DataFrame column validation and Parquet schema enforcement, which works but isn't as type-safe.
- **Proposed alternative**: Define a `BarRecord` Pydantic model in `src/core/` (or `src/data/`):
  ```python
  class BarRecord(BaseModel):
      model_config = {"frozen": True}
      timestamp: datetime  # UTC-aware
      open: float
      high: float
      low: float
      close: float
      volume: float
  ```
  Use it at trust boundaries:
  - `ResearchClient._bar_to_dict()` → returns `BarRecord` instead of raw dict
  - `ParquetStore.read()` could optionally validate rows via `BarRecord`
  - Live path (Phase 4): tick-to-bar accumulator emits `BarRecord` instances
  
  DataFrame construction then happens from a list of `BarRecord` objects, giving Pydantic validation at the ingestion boundary.
- **What it achieves / why it might be better**:
  1. **Typed bar data**: No more `dict[str, Any]` for bars — every bar is a validated `BarRecord`.
  2. **Consistent with the system's own rules**: `contracts.md` §5 says all trust-boundary data goes through Pydantic. Bar data is arguably the most important data type in the system, yet it's the one without a Pydantic model.
  3. **Phase 4 readiness**: The live bar accumulator needs a typed output. Defining it now means Phase 4 specs can reference it.
- **Tradeoffs and risks of adopting it**:
  1. **Performance**: Constructing a Pydantic model per bar adds overhead (~10-30μs per bar). For historical downloads of 100K+ bars, this adds 1-3 seconds. Could be mitigated by batch validation only at boundary (validate the DataFrame schema once, not per-row).
  2. **Doesn't replace DataFrame**: Strategies still receive `pd.DataFrame`, not a list of `BarRecord`. The model is for the ingestion boundary, not the strategy interface.
  3. **Refactoring existing code**: `ResearchClient._bar_to_dict()` and all its callers would need updating.
- **Blast radius**: `src/data/research_client.py`, `src/data/historical/downloader.py`, potentially `src/data/historical/parquet_store.py`, new model in `src/core/` or `src/data/`. Future Phase 4 bar accumulator. Medium effort.
- **Safety-critical flag**: NO — data layer improvement, not the money path.
- **Status**: Done — BarRecord Pydantic model created in src/core/bar.py, architecture.md §3 file table updated

---

### C-07: Drop the `strict=True` requirement on `SignalOutput` for the backtest path

- **Area affected**: `src/strategy/models.py`, `contracts.md` §4-§5
- **Supersedes spec?**: n/a — `SignalOutput` is already built and tested
- **Current approach**: `SignalOutput` and `SignalMetadata` use `model_config = {"strict": True}`, meaning Pydantic rejects type coercion (e.g., `signal=1.0` is rejected because it's a float, not an int). This is correct for the live execution path where precision matters. But the same model is used in the backtest/research path where type coercion would be harmless and convenient.
- **Rule(s) broken**: `contracts.md` §5 ("`strict=True` mandatory for all live execution path models"). The proposal would selectively relax this for the research path while keeping it for the live path.
- **Why the rule exists**: `strict=True` prevents silent type coercion that could mask bugs (e.g., a strategy returning `signal=1.5` being silently truncated to `signal=1`).
- **Proposed alternative**: Keep `strict=True` on the live path. For the backtest path, use `SignalOutput.model_validate(data, strict=False)` explicitly at the research-path validation points. No model change needed — Pydantic v2 supports per-call strict mode override.
  
  Actually, on reflection, this is a minor quality-of-life improvement that doesn't warrant rule-breaking. The current `strict=True` catches real bugs in strategy implementations. Withdrawing this proposal — including it here for transparency that it was considered and rejected during development.
- **What it achieves / why it might be better**: Slightly more ergonomic for strategy authors in the research path.
- **Tradeoffs and risks of adopting it**: Weakens type safety in the research path, which is where strategies are first tested. Catching `signal=1.0` (float instead of int) in research is better than catching it in production.
- **Blast radius**: Minimal — per-call override, no model changes.
- **Safety-critical flag**: NO
- **Status**: Accepted (self-withdrawn — included for completeness, no action needed)

---

### C-08: Consolidate `ResearchPipeline`'s 7-engine constructor injection into an `AppContext`-style container

- **Area affected**: `src/backtest/pipeline.py`, `spec_phase_issues.md` #15
- **Supersedes spec?**: Implements the pattern proposed in `spec_phase_issues.md` #15 earlier than planned
- **Current approach**: `ResearchPipeline.__init__()` accepts 5 parameters and internally constructs 7 more engine objects, each with their own multi-parameter constructors. The wiring code in `research.py`'s `_build_pipeline()` manually constructs `ParquetStore`, `SweepConfig`, `ZiplineBundleIngest`, then passes them to `ResearchPipeline`. This pattern will get worse in Phase 4 where `live.py` will need to wire gateway, execution manager, risk gate, virtual ledger, capital allocator, drift monitor, rate limiter, order ID dispenser, and shutdown handler — each with their own dependencies.
- **Rule(s) broken**: `contracts.md` §1 ("NEVER use global singletons for stateful services" — the proposal is NOT a singleton, but the concern about DI containers is related). `spec_phase_issues.md` #15 deferred this decision ("only introduce if the first 2-3 specs reveal excessive constructor boilerplate").
- **Why the rule exists**: Explicit constructor injection ensures every dependency is visible and mockable. A container pattern can hide dependencies if overused.
- **Proposed alternative**: Introduce a `ResearchContext` (not global, not a singleton) as a frozen dataclass that bundles the shared research-path infrastructure:
  ```python
  @dataclass(frozen=True)
  class ResearchContext:
      config: SystemConfig
      parquet_store: ParquetStore
      sweep_config: SweepConfig
      registry_db_path: Path
      project_root: Path
  ```
  `ResearchPipeline.__init__` takes `ResearchContext` + `ZiplineBundleIngest` (the only non-shared dep). Each engine receives the context fields it needs. This is a partial bundle — not a god-container.
  
  For Phase 4, a parallel `LiveContext` would bundle `config`, `janus_queue`, `order_id_dispenser`, `request_id_dispenser`, `audit_db_path`, `state_db_path`.
- **What it achieves / why it might be better**:
  1. `ResearchPipeline.__init__` drops from 5 params + 7 internal constructions to 2 params + 7 constructions from context fields. Net: cleaner API.
  2. `_build_pipeline()` in `research.py` constructs one `ResearchContext` instead of 3 separate objects.
  3. Phase 4's `live.py` can follow the same pattern with `LiveContext`, keeping wiring code manageable.
  4. Every dependency is still explicit (visible in the dataclass fields) and mockable (construct a test context with mock fields).
- **Tradeoffs and risks of adopting it**:
  1. One more abstraction layer. Developers need to look at the context definition to understand what's available.
  2. Risk of the context growing into a god-object if not disciplined. Mitigated by freezing it and keeping it small.
  3. Changes the `ResearchPipeline` constructor signature, affecting all callers.
- **Blast radius**: `src/backtest/pipeline.py`, `research.py` (`_build_pipeline`), new `src/core/contexts.py` or similar. Tests that construct `ResearchPipeline` directly.
- **Safety-critical flag**: NO — research path refactoring.
- **Status**: Done (Modified: scoped to Phase 4 LiveContext only) — spec_phase_issues.md #15 updated with resolved decision

---

### C-09: Replace the blanket `loop.call_soon_threadsafe()` ban with scoped usage guidelines

- **Area affected**: `tech_constraints.md` §2
- **Supersedes spec?**: n/a (Phase 4 not specified yet)
- **Current approach**: `tech_constraints.md` §2 states: "NEVER use `asyncio.run_coroutine_threadsafe()` or `loop.call_soon_threadsafe()` — janus queue is the ONLY permitted crossing mechanism, no exceptions." This is a blanket ban.
- **Rule(s) broken**: `tech_constraints.md` §2 (the ban itself is what's being challenged).
- **Why the rule exists**: Both APIs are easy to misuse. `run_coroutine_threadsafe` returns a `concurrent.futures.Future` that's easy to ignore (losing exceptions). `call_soon_threadsafe` schedules callbacks that can create subtle ordering issues.
- **Proposed alternative**: Keep janus as the PRIMARY thread-bridge mechanism. Replace the blanket ban with scoped guidelines:
  - `call_soon_threadsafe` PERMITTED for exactly one use case: the kill switch emergency path, where janus backpressure must be bypassed (a full janus queue must not prevent kill switch propagation).
  - `run_coroutine_threadsafe` remains BANNED (the `Future`-handling issues are real and there's no use case that janus can't serve).
  
  This is the conservative version of C-03. If C-03 is rejected (keep janus), this allows a targeted exception for the one case where janus semantics are actively harmful.
- **What it achieves / why it might be better**: The kill switch must be able to propagate even when the janus queue is full or the consumer is stalled. `call_soon_threadsafe` with a dedicated kill-switch flag achieves this without fighting janus semantics. `execution_live.md` §3 already requires kill switch to "execute within 5 seconds" — a blocked janus queue violates that.
- **Tradeoffs and risks of adopting it**: Opens a small hole in the ban. Requires discipline to not widen the exception. The scoped guideline is harder to enforce than a blanket ban.
- **Blast radius**: `tech_constraints.md` §2 (one paragraph modified). `Speculative: targets unbuilt phase`.
- **Safety-critical flag**: YES — kill switch / threading. If the `call_soon_threadsafe` exception is misused beyond the kill switch path, it could introduce the exact race conditions the ban was designed to prevent. Mitigation: the exception is scoped to a single function, code-reviewed.
- **Status**: Done — tech_constraints.md §2 updated: blanket ban replaced with scoped exception for kill switch path only C-03 replaces janus entirely. C-09 keeps janus but allows a targeted exception. The user should pick at most one.

---

### C-10: Pre-build `src/core/contracts.py` (unified contract model CT-01) now, before Phase 4

- **Area affected**: `src/core/contracts.py` (planned but unbuilt), `architecture.md` §3
- **Supersedes spec?**: n/a — would inform Phase 4.1 spec
- **Current approach**: `architecture.md` §3 lists `contracts.py` as a planned file in `src/core/` ("Unified contract model (Equity, Future, Option, FX) per CT-01"). It doesn't exist yet. The current codebase uses `ibapi.contract.Contract` directly in `ResearchClient` and `HistoricalDownloader`, and `src/data/historical/models.py` has `EquitySpec`/`OptionSpec` Pydantic models for download requests.
- **Rule(s) broken**: None — this accelerates a planned deliverable. The "when" is being changed, not the "what."
- **Why the rule exists**: CT-01 was deferred to Phase 4 because it wasn't needed for Phases 1-3 (ibapi's `Contract` object was sufficient for the research path).
- **Proposed alternative**: Build `src/core/contracts.py` now with `ContractSpec` Pydantic models (Equity, Future, Option, FX) that serve as the system's internal contract representation. They would:
  1. Wrap the fields needed from ibapi's `Contract` (symbol, secType, exchange, currency, expiry, strike, right)
  2. Provide a `to_ibapi_contract() -> Contract` method for the gateway boundary
  3. Be used by `ResearchClient`, `HistoricalDownloader`, `SweepEngine`, and all future live-path code
  
  The existing `EquitySpec`/`OptionSpec` in `src/data/historical/models.py` would either be replaced by or consolidated into the new contract models.
- **What it achieves / why it might be better**:
  1. Eliminates direct ibapi `Contract` usage outside the gateway boundary — the rest of the system works with typed Pydantic models.
  2. Phase 4 gets a stable contract model from day one instead of having to retrofit one mid-build.
  3. Consolidates the existing `EquitySpec`/`OptionSpec` (which are already partial contract models) with the planned CT-01 models.
  4. The Parquet file naming pattern (`{symbol}_{barsize}_{start}_{end}`) can be derived from `ContractSpec` fields, providing consistency.
- **Tradeoffs and risks of adopting it**:
  1. Building infrastructure for Phase 4 during Phase 3 could result in premature design decisions if the Phase 4 spec reveals requirements not anticipated here.
  2. Touches `ResearchClient` and `HistoricalDownloader` (working code) to swap from ibapi `Contract` to the new model.
  3. The `to_ibapi_contract()` method creates a dependency on ibapi's `Contract` class in `src/core/`, which is currently dependency-free from ibapi.
- **Blast radius**: New `src/core/contracts.py`, modifications to `src/data/research_client.py`, `src/data/historical/downloader.py`, `src/data/historical/models.py`, `architecture.md` §3. Medium effort.
- **Safety-critical flag**: NO — data layer / infrastructure, no live-money path.
- **Status**: Done — src/core/contracts.py created with EquityContract, FutureContract, OptionContract, ForexContract + to_ibapi_contract() + ContractModel union

---

### C-11: Relax the 100ms computation budget for multi-timeframe strategies consuming 4-hour and daily bars

- **Area affected**: `contracts.md` §11, `strategy.computation_time_budget_ms` config, future Phase 5.1 spec
- **Supersedes spec?**: Would modify the Phase 5.1 spec when written
- **Current approach**: `contracts.md` §11 mandates a flat 100ms budget for ALL `generate_signals()` invocations. `strategy.computation_time_budget_ms` defaults to 100. The escalation path is: exceed once → WARNING + skip signal; exceed 3 consecutive → CRITICAL + disable strategy.
- **Rule(s) broken**: `contracts.md` §11 ("100ms max per `generate_signals()` invocation (configurable)"). The proposal doesn't remove the budget — it makes it timeframe-aware rather than flat.
- **Why the rule exists**: A hung or slow `generate_signals()` blocks the event loop (or the dispatched task), delaying signal processing for other strategies. The budget prevents one strategy from starving others. 100ms is generous for a function operating on <500 bars of OHLCV data.
- **Proposed alternative**: Make the budget timeframe-proportional:
  
  | Timeframe | Budget |
  |-----------|--------|
  | 1 min     | 50ms   |
  | 5 min     | 100ms  |
  | 15 min    | 200ms  |
  | 1 hour    | 500ms  |
  | 4 hours   | 1000ms |
  | 1 day     | 2000ms |
  
  Rationale: A 1-minute strategy fires every 60 seconds; blocking for 100ms is 0.17% of the interval. A daily strategy fires once per day; blocking for 2000ms is irrelevant. Higher-timeframe strategies often need more complex analysis (multiple indicator combinations, regime detection) that legitimately takes longer.
  
  The config field becomes `computation_time_budget_ms: dict[str, int]` or the flat value is used as a default with per-timeframe overrides.
- **What it achieves / why it might be better**:
  1. Higher-timeframe strategies aren't artificially constrained by a budget designed for tick-frequency dispatch.
  2. Lower-timeframe strategies get a tighter budget (50ms for 1-min), which is more appropriate for their high dispatch frequency.
  3. No strategy author will struggle with this — the budget scales naturally with how often the strategy runs.
- **Tradeoffs and risks of adopting it**:
  1. More complex budget enforcement logic in Phase 5.1's computation budget monitor.
  2. A daily strategy with a 2000ms budget could still delay other tasks if the event loop is single-threaded. Mitigation: `asyncio.wait_for` timeout (the safety net) is already at 2× budget.
  3. The current flat 100ms is simpler to understand and enforce.
- **Blast radius**: `contracts.md` §11, `product_requirements.md` §2 (config schema), `src/core/config.py` (StrategyConfig model), future Phase 5.1 spec. `Speculative: targets unbuilt phase`.
- **Safety-critical flag**: YES — computation budget / live execution. A strategy that takes 2000ms in a daily slot is harmless. But if the per-timeframe map is misconfigured (e.g., 2000ms for a 1-minute strategy), it could cause cascading delays. Mitigation: validate that budget_ms < (timeframe_seconds × 0.1) at config load time.
- **Status**: Done — contracts.md §11 updated with timeframe-proportional budget table, StrategyConfig gains computation_time_budgets_ms dict with model_validator safety check dict with a structured `ErrorPolicy` model

- **Area affected**: `src/core/errors.py`, `data_pipeline.md` §8, `execution_live.md` §11
- **Supersedes spec?**: Would reshape how Phase 4.1 implements error handling
- **Current approach**: `IBKR_ERROR_CLASSIFICATION` is a `dict[int, str]` mapping error codes to severity strings ("fatal", "transient", "informational"). The `ResearchClient` uses `_classify_error(code)` which does a dict lookup with a fallback rule. Each caller then interprets the severity string to decide what to do (retry? raise? log?).
- **Rule(s) broken**: `tech_constraints.md` §6 ("Classify ALL IBKR error codes into: fatal, transient, informational. Maintain as versioned lookup table.") — the proposal changes the structure but preserves the classification.
- **Why the rule exists**: A simple dict is easy to maintain and reason about. The three-severity model is clear and sufficient.
- **Proposed alternative**: Replace the flat dict with a structured model that captures the FULL error policy, not just severity:
  ```python
  @dataclass(frozen=True)
  class ErrorPolicy:
      severity: Literal["fatal", "transient", "informational"]
      max_retries: int = 0          # 0 = no retry
      backoff_seconds: float = 0.0  # Initial backoff
      action: str = "log"           # "log", "raise", "retry", "truncate_and_resubmit", "halt"
      alert_level: str = "INFO"     # Maps to notification severity
  
  IBKR_ERROR_POLICIES: dict[int, ErrorPolicy] = {
      162: ErrorPolicy("transient", max_retries=1, backoff_seconds=60.0, action="retry"),
      201: ErrorPolicy("fatal", action="raise", alert_level="CRITICAL"),
      434: ErrorPolicy("transient", max_retries=1, action="truncate_and_resubmit"),
      # ...
  }
  ```
  This moves the retry budgets and actions OUT of inline code (currently in `ResearchClient._RETRY_MAX`, `_RETRY_BACKOFF_SEC`, and `execution_live.md` §11 tables) and INTO the policy model. The gateway/execution layer becomes a generic policy executor rather than a case-by-case handler.
- **What it achieves / why it might be better**:
  1. Error handling policy is centralized in one place (the policy table) rather than scattered across `ResearchClient`, future `gateway.py`, and `execution.py`.
  2. New error codes can be added by adding one row to the policy table, not by writing new branching logic.
  3. The policy model is testable in isolation — "given this error code, what should happen?" without instantiating any gateway.
  4. The retry budgets (`_RETRY_MAX`, `_RETRY_BACKOFF_SEC`) that are currently hardcoded constants in `ResearchClient` become part of the structured policy.
- **Tradeoffs and risks of adopting it**:
  1. More complex than a simple dict. The three-severity model is already well-understood.
  2. The `action` field needs a consumer that can interpret it — a generic "policy executor" that dispatches on action strings. This is more infrastructure.
  3. Some error handling truly is context-specific (e.g., code 434 "truncate and resubmit" only makes sense in the execution path, not in historical data requests). The policy model may over-generalize.
- **Blast radius**: `src/core/errors.py` (replace dict + add model), `src/data/research_client.py` (use new policy model), future `src/live/gateway.py`. Tests for error handling. Medium effort.
- **Safety-critical flag**: YES — error handling / live execution. If the policy model's action field is wrong (e.g., "retry" for a truly fatal error like 10147 "OrderId in use"), it could lead to repeated submissions with the same broken order ID. Mitigation: the policy table is code-reviewed and immutable at runtime.
- **Status**: Done — ErrorPolicy dataclass + IBKR_ERROR_POLICIES dict added, IBKR_ERROR_CLASSIFICATION derived for backward compat, __all__ updated, 3 test assertions updated to the signal rule type system

- **Area affected**: `src/backtest/parameter_sweep.py`, `src/backtest/vectorbt_screener.py`
- **Supersedes spec?**: Extends `.kiro/specs/vectorbt-screener/design.md` signal rule system — additive, doesn't replace existing rules
- **Current approach**: The signal rule type system has 6 rule types: `CrossAbove`, `CrossBelow`, `ThresholdAbove`, `ThresholdBelow`, `TimeInBars`, and `AnyOf` (OR combinator). There is no AND combinator. A strategy that needs "RSI crosses above 30 AND price is above SMA 200" cannot be expressed declaratively — it must fit one of the 5 atomic rules or give up on the vectorized sweep.
- **Rule(s) broken**: None — this is additive. The anti-overengineering rule ("no abstractions for hypothetical future requirements") might argue against it, but `AnyOf` (the OR combinator) already exists, making the absence of `AllOf` an asymmetry rather than an overengineering risk.
- **Why the rule exists**: The original 5 rule types were designed for simplicity. Each covers one common pattern. The `AnyOf` combinator was added for composite exits (e.g., "exit on signal reversal OR time limit"). The implicit assumption was that entry signals are usually simple (one condition), while exits need composition.
- **Proposed alternative**: Add `AllOf` combinator:
  ```python
  class AllOf(SignalRule):
      rule_type: Literal["all_of"] = "all_of"
      rules: list[AnySignalRuleLeaf]
  ```
  Signal evaluation: AND all sub-rules' boolean arrays together. This would allow:
  - "SMA fast crosses above SMA slow AND RSI > 50" (trend + momentum confirmation)
  - "Price above VWAP AND ADX > 25" (trend strength filter on entries)
  
  Implementation: ~15 lines in `VectorbtAdapter._evaluate_rule()` (same pattern as `AnyOf` but with `np.logical_and.reduce()` instead of `np.logical_or.reduce()`).
- **What it achieves / why it might be better**: Dramatically expands the space of strategies expressible through the declarative sweep without adding a new engine or paradigm. Multi-condition entries are the norm in real trading strategies — the current system can only express the simplest patterns.
- **Tradeoffs and risks of adopting it**: More complex parameter spaces. A strategy with 3 `AllOf` sub-rules each having 10 parameter values creates a 1000-combination grid per entry condition, multiplied across the full grid. Grid explosion is the natural risk — but `max_grid_size` already caps this.
- **Blast radius**: `src/backtest/parameter_sweep.py` (add `AllOf` model, update `AnySignalRule` union), `src/backtest/vectorbt_screener.py` (add evaluation branch in `_evaluate_rule`), `src/backtest/_numpy_fallback.py` (add AND evaluation). Tests. Small effort (~50 lines of code + tests).
- **Safety-critical flag**: NO — research path only.
- **Status**: Done — AllOf model added to parameter_sweep.py + __all__, evaluation branch added to vectorbt_screener.py, _find_time_in_bars updated for AllOf to preserve placeholder bar provenance

- **Area affected**: `src/data/historical/normalizer.py`, `src/data/historical/parquet_store.py`, `data_pipeline.md` §5, `spec_phase_issues.md` #5
- **Supersedes spec?**: Directly contradicts the pre-decided resolution in `spec_phase_issues.md` #5 which says "NOT written to Parquet storage (Parquet stores only canonical OHLCV)"
- **Current approach**: Placeholder bars (forward-filled from previous close, volume=0) are written to Parquet permanently. The `synthetic` flag is NOT stored in Parquet — once written, these bars are indistinguishable from real bars. The `spec_phase_issues.md` #5 pre-decided resolution explicitly states the `synthetic` flag "is preserved in the live cache but NOT written to Parquet storage."
- **Rule(s) broken**: `spec_phase_issues.md` #5 (pre-decided resolution), `data_pipeline.md` §5 (canonical OHLCV schema is exactly 5 columns: open, high, low, close, volume).
- **Why the rule exists**: Keeping Parquet to exactly 5 OHLCV columns ensures all downstream consumers (vectorbt, zipline, indicator functions) receive a predictable schema. Adding a column could break consumers that expect exactly 5 columns.
- **Proposed alternative**: Add `synthetic: bool` as a 6th column in Parquet files. The canonical schema becomes OHLCV+S. Downstream consumers that need only OHLCV (e.g., indicator functions, vectorbt adapter) select the 5 columns they need — they already do this explicitly via `DataFrameAdapter.extract()` which picks columns by name. `ParquetStore.read()` could optionally accept a `columns=` parameter to return only OHLCV if the consumer doesn't want the synthetic flag.
  
  This preserves the information that was lost under the current design: when data is re-downloaded later (gaps fill in from IBKR), the normalizer can differentiate "I inserted this placeholder" from "IBKR sent this real bar" and replace the placeholder with real data.
- **What it achieves / why it might be better**:
  1. **Reversible normalization**: If IBKR later provides data for a previously-gapped period, the normalizer can replace synthetic bars with real ones.
  2. **Data quality visibility**: Downstream consumers (reports, dashboard) can show "this strategy's metrics are based on X% synthetic bars" — useful for judging data reliability.
  3. **Strategy-level filtering**: Strategies that are sensitive to volume (e.g., VWAP-based) can explicitly filter out synthetic bars, reducing false signals from zero-volume placeholders.
  4. **Minimal schema impact**: One boolean column adds 1 byte per row. For 1M bars, that's 1MB.
- **Tradeoffs and risks of adopting it**:
  1. Breaking change to Parquet schema — existing files would need migration (or versioning).
  2. Zipline bundle ingest reads from Parquet — needs to handle the extra column (drop it during bundle compilation).
  3. Every `ParquetStore.read()` caller needs to be aware of the extra column (or the store must strip it by default and offer an opt-in).
- **Blast radius**: `src/data/historical/normalizer.py`, `src/data/historical/parquet_store.py` (schema validation + optional column handling), `src/backtest/zipline_bundle_ingest.py` (drop synthetic column during ingest), `spec_phase_issues.md` #5 (reverse the pre-decided resolution), `data_pipeline.md` §5 (update canonical schema description). Migration script for existing Parquet files. Medium effort.
- **Safety-critical flag**: NO — data layer, no live-money impact.
- **Status**: Done — ParquetStore._validate_schema() accepts optional synthetic bool column, normalizer._insert_placeholders() sets synthetic=True on placeholders, data_pipeline.md §5 updated, spec_phase_issues #5 resolution revised, 4 test assertions updated

---

### C-15: Winner-only Zipline execution in the research pipeline

- **Area affected**: `src/backtest/pipeline.py`, `.kiro/specs/research-pipeline-orchestrator/design.md`
- **Supersedes spec?**: Replaces the per-candidate sequential Zipline execution in `.kiro/specs/research-pipeline-orchestrator/design.md` §Execution Flow
- **Current approach**: `ResearchPipeline.run_full()` runs Zipline portfolio simulation for EACH of the top-N candidates sequentially. For `top_n=5`, this is 5 separate Zipline runs. This is the dominant time cost of the pipeline. The Zipline step produces authoritative metrics for the Strategy Registry DB and drift monitor baseline.
- **Rule(s) broken**: The 3.8 spec's approved design (per-candidate Zipline execution). `spec_generation_framework.md` §7 pre-decided flow (sweep → zipline per candidate). The proposal changes the pipeline's execution strategy but preserves its inputs and outputs.
- **Why the rule exists**: Running Zipline for every candidate provides authoritative metrics for all candidates (not just the winner), enables accurate evaluation across all candidates using Zipline-fidelity data, and supports the cross-verification gate (vectorbt vs Zipline tracking error).
- **Proposed alternative**: Run the vectorbt sweep → evaluate on vectorbt metrics → select winner → run Zipline ONLY for the winner. The pipeline becomes:
  ```
  sweep (vectorbt) → stress test (vectorbt) → evaluate (vectorbt metrics) 
  → select winner → Zipline (winner only) → persist authoritative metrics
  ```
  Non-winner candidates' metrics are vectorbt-only. The winner gets Zipline-authoritative metrics.
- **What it achieves / why it might be better**:
  1. **5x speedup** (for `top_n=5`). Zipline is the slowest step by far. Running it once instead of 5 times is a massive improvement for research iteration speed.
  2. **The vectorbt-Zipline tracking error is <1%** (documented in the 3.3 spec). Evaluating on vectorbt metrics produces decisions that are within 1% of what Zipline would produce. For pass/discard decisions with 35% degradation thresholds, 1% noise is irrelevant.
  3. **The winner still gets authoritative Zipline metrics** for the registry and drift baseline — the live-safety property is preserved.
  4. **Non-winner candidates don't need Zipline-level fidelity** — they're being compared, not deployed. Vectorbt metrics are sufficient for ranking.
- **Tradeoffs and risks of adopting it**:
  1. Loses the cross-verification gate for non-winner candidates. If a candidate's vectorbt metrics disagree with what Zipline would produce by >1%, the evaluation could make a wrong pass/discard call. The documented tracking error is <1%, but edge cases (high slippage instruments, thinly-traded securities) could widen it.
  2. The pipeline's `candidate_results` would have vectorbt metrics for non-winners and Zipline metrics for the winner — a mixed-fidelity result set.
  3. If the evaluation discards what would have been the best Zipline candidate (because vectorbt metrics differed), the pipeline produces a suboptimal winner. This is a real risk if tracking error > 1% for specific instruments.
- **Blast radius**: `src/backtest/pipeline.py` (`_run_post_sweep` restructured), spec rework in `.kiro/specs/research-pipeline-orchestrator/`. Tests that verify per-candidate Zipline execution.
- **Safety-critical flag**: NO — research path only. The winner's live metrics still come from Zipline.
- **Status**: Rejected — user confirmed skip_zipline is already configurable per-call; no default behavior change needed. The existing `skip_zipline` parameter + `--skip-zipline` CLI flag already gives the user full control over whether Zipline runs for all candidates or none.

---

## Cross-Proposal Contradiction Check

### Mutually exclusive pairs

1. **C-03 and C-09** are mutually exclusive alternatives. C-03 replaces janus entirely with `call_soon_threadsafe`. C-09 keeps janus but allows a targeted `call_soon_threadsafe` exception for the kill switch. The user should pick at most one.

2. **C-01 and C-08** are partially overlapping. C-01 splits `src/live/` into `src/gateway/` + `src/execution/`. C-08 introduces a `ResearchContext` / `LiveContext` container. Both can coexist (a `LiveContext` could hold gateway and execution handles), but if C-01 is adopted, the `LiveContext` shape changes. No blocking conflict — but they should be designed together if both are accepted.

### Independent proposals (no conflicts)

- C-02 (research.py refactor), C-04 (SignalOutput return), C-05 (Literal config types), C-06 (BarData model), C-10 (pre-build contracts.py), C-11 (timeframe-proportional budget), C-12 (structured error policies), C-13 (AllOf combinator), C-14 (synthetic Parquet column), C-15 (winner-only Zipline) — these are all independent of each other and can be adopted in any combination.

### Implementation order considerations

If multiple proposals are accepted:
- C-05 (Literal config types) is self-contained and can be done immediately.
- C-13 (AllOf combinator) is self-contained and can be done immediately.
- C-10 (pre-build contracts.py) should precede Phase 4 spec work.
- C-14 (synthetic Parquet column) should be done before any new data downloads (migration cost grows with data volume).
- C-01 (split src/live/) should be decided before Phase 4 specs are written.
- C-03 or C-09 (threading model) should be decided before Phase 4.1 spec.
- C-02 (research.py refactor) can be done at any time but is lower priority.

---

## Areas NOT Proposed For Change (examined and found adequate)

| Area | Why no proposal |
|------|----------------|
| `to_execution_decimal()` boundary pattern | Sound design. The `Decimal(str(value))` pattern is correct. No production callers yet — will be validated when Phase 4 builds the money path. |
| `AbstractStrategyEvaluator` polymorphic pattern | OR-gate with 3 evaluators is simple and correct for the current system scale. A scoring system (considered) would add complexity for marginal benefit at 3 evaluators. Revisit when evaluator count exceeds 5. |
| `DataFrameAdapter.extract()` boundary | Clean single conversion point. No changes needed. |
| Cross-contamination enforcement (import-linter) | Properly configured in Track A. Working correctly. |
| NumPy fallback (`_numpy_fallback.py`) | Considered proposing removal (vectorbt Rust engine eliminates the numba dependency). But the fallback runs in CI environments where vectorbt may not be installed (e.g., minimal CI images). Keeping it as a test-path safety net is defensible. |
| Dual-process live/paper isolation | Well-designed. Per-mode config files, per-mode kill switch lockfiles (reconciled in R-05). No improvement needed. |
| Parquet file naming convention | `{symbol}_{barsize}_{start}_{end}.parquet` with auto-rename on append is correct and well-implemented. |
| Historical download 11-second pacing | Conservative but correct. Relaxing per-contract pacing (interleaving different contracts) is a valid optimization but adds significant complexity for a research-path tool where download time is not a critical bottleneck. |

---

## Scope Disclosure

This exploration covered: all 10 steering files, all 18 feature specs, the full `src/` code tree (7 packages, ~40 Python modules), `research.py` (2,470 lines), `pyproject.toml` (tool config), `config/config.yaml`, and all prior audit findings.

Areas I did **not** examine deeply enough to make confident proposals about:
- The Zipline bundle ingest process (`zipline_bundle_ingest.py`) — complex and Zipline-version-specific; didn't read the full implementation.
- The stress test scenarios config schema interaction with the pipeline's ABANDON/ADVISORY gate — the logic looked correct in the spec but I didn't trace through the implementation.
- The dashboard and notifications modules — they don't exist yet (Phase 6), so there's nothing to challenge.

---

## Re-Exploration — 2026-09-05 (Phases 1-5, 8, 9A, 9B)

**Scope update**: This re-exploration covers the full codebase with Phases 4-5, 8, 9A, 9B now built (~91 source files, ~61K lines, 8,220+ tests). Prior proposals (C-01 through C-15) remain above with their original statuses.

---

### C-16: Decompose `src/execution/` into cohesive subpackages

- **Area affected**: `src/execution/` (16 files, 17,897 lines)
- **Supersedes spec?**: Would reshape the module structure described in `architecture.md` §3 `src/execution/` file table and the dependency DAG in §4. Does not invalidate any individual feature spec — the public API of each module stays the same.
- **Current approach**: `architecture.md` §3 defines `src/execution/` as a single flat package with 16 files. Five modules exceed 1,400 lines: `execution.py` (2,289), `universe_scheduler.py` (2,220), `state.py` (2,041), `dispatcher.py` (1,818), `risk.py` (1,481). The package is the single largest in the codebase and handles six distinct concerns: order lifecycle, state management, strategy orchestration, position management, universe scheduling, and infrastructure (shutdown, theoretical monitor).
- **Rule(s) broken**: `architecture.md` §2 (project layout — adds subpackage directories), `architecture.md` §3 (module responsibilities — replaces the flat file table with subpackage tables), `architecture.md` §4 (cross-contamination DAG — adds internal subpackage boundaries). `tech_constraints.md` §8 (import-linter contracts may need refinement for the subpackage structure).
- **Why the rule exists**: A flat package is simpler to navigate. Every execution-related file is in one place. import-linter contracts reference `src.execution` as a single boundary. The current structure was adequate when Phase 4 was designed (C-01 created `src/execution/` with ~8 planned files).
- **Proposed alternative**: Split into subpackages following the natural cohesion groups:
  ```
  src/execution/
  ├── orders/             # Order lifecycle
  │   ├── execution.py    # ExecutionManager, VirtualLedger, VirtualPosition
  │   ├── risk.py         # RiskGate, DailyCircuitBreaker, KillSwitchMonitor
  │   └── ranking.py      # SignalRanker
  ├── state/              # Persistence & reconciliation
  │   ├── state.py        # StatePersistence (6+ tables)
  │   ├── reconciliation.py # BootReconciler
  │   └── _position_utils.py # Shared helpers
  ├── orchestration/      # Strategy dispatch & capital
  │   ├── dispatcher.py   # StrategyDispatcher
  │   ├── capital.py      # CapitalAllocator
  │   └── drift.py        # DriftMonitor
  ├── positions/          # Position management
  │   ├── position_monitor.py
  │   ├── position_commands.py
  │   └── portfolio_risk.py
  ├── universe/           # Universe strategy scheduling
  │   └── universe_scheduler.py
  ├── shutdown.py         # Stays at package root (cross-cutting)
  ├── theoretical_monitor.py # Stays at package root (cross-cutting)
  └── __init__.py         # Re-exports public API (preserves existing import paths)
  ```
  The package `__init__.py` re-exports all current public names, so `from src.execution import RiskGate` continues to work. Internal imports between subpackages are permitted within `src/execution/`.
- **What it achieves / why it might be better**:
  1. Each subpackage has a clear single concern with its own `__init__.py` and `__all__`.
  2. Change frequency isolation: order lifecycle changes (common during Phase 5 iteration) don't require navigating universe scheduling or position monitor code.
  3. `execution.py` (2,289 lines) contains both `VirtualLedger` (position tracking, FIFO cost basis, fill processing) and `ExecutionManager` (signal validation, order construction, audit persistence) — two distinct classes with different change frequencies that could be separate modules within `orders/`.
  4. Future features (Phase 6 dashboard, Phase 7 AI) consume specific execution subsets — a dashboard needs `state/` and `positions/` but not `orchestration/`.
- **Tradeoffs and risks of adopting it**:
  1. Adds directory nesting. Developers must learn the subpackage structure.
  2. import-linter contracts need updating to handle intra-package subpackage imports.
  3. Every test file under `tests/unit/execution/` may need import path updates unless the `__init__.py` re-exports preserve backward compatibility.
  4. Medium-to-large effort: 16 files to reorganize, 70+ test files to update, steering docs to rewrite.
- **Blast radius**: `architecture.md` §2 (layout), §3 (file tables), §4 (DAG), §10 (test layout). `tech_constraints.md` §8 (import-linter). All 16 `src/execution/*.py` files. `tests/unit/execution/` (70 test files, 46K lines — but most use `from src.execution import X` which would still work via re-exports). `src/core/context.py` (`LiveContext` imports). `live.py` boot sequence. Large effort — 2-3 sessions.
- **Safety-critical flag**: YES — money path / risk gates / kill switch. The reorganization is purely structural (no logic changes), but incorrect import rewiring could silently break the module discovery or the kill switch propagation chain. Full test suite must pass with zero modifications to test logic.
- **Status**: Deferred — user will implement separately later

---

### C-17: Unify event schema models into a shared library in `src/core/`

- **Area affected**: `src/gateway/gateway.py`, `src/execution/execution.py`, `src/execution/reconciliation.py`, `src/core/`
- **Supersedes spec?**: n/a — the triple-definition is an emergent pattern, not a spec decision
- **Current approach**: Event schemas are defined in three separate locations: (1) `src/gateway/gateway.py` defines `BaseGatewayEvent`, `TickPriceEvent`, `OrderStatusEvent`, and 15+ other Pydantic models — used only in DEBUG mode for schema validation. (2) `src/execution/execution.py` defines `_OrderStatusEventModel` and `_ErrorEventModel` for trust-boundary validation. (3) `src/execution/reconciliation.py` defines `_PositionEventModel`, `_OpenOrderEventModel`, `_OrderStatusEventModel`, and `_ExecDetailsEventModel` for reconciliation trust-boundary validation. The gateway and reconciliation modules each define their own `_OrderStatusEventModel` with different field sets.
- **Rule(s) broken**: `architecture.md` §3 (`src/core/` is currently "dependency-free from `src/gateway/`, `src/execution/`, `src/backtest/`, `src/dashboard/`" — adding event models to `src/core/` requires that they carry no gateway/execution-specific logic). `contracts.md` §5 (the unified models would become the Pydantic trust-boundary checkpoints for TWS callbacks, centralizing the validation point defined in §5 checkpoint 2).
- **Why the rule exists**: `src/core/` being dependency-free ensures it remains a leaf in the DAG. Each consumer defining its own validation model allows it to validate only the fields it needs, keeping the model minimal. Gateway models are DEBUG-only because per-event Pydantic validation in production could add latency to the message loop.
- **Proposed alternative**: Create `src/core/events.py` containing canonical Pydantic event models for every TWS callback event type. Each model defines the FULL field set. Consumer modules use the shared models at their trust boundaries:
  ```python
  # src/core/events.py
  class OrderStatusEvent(BaseModel):
      model_config = {"strict": True}
      order_id: int
      status: str
      filled: float = 0.0
      remaining: float = 0.0
      avg_fill_price: float = 0.0
      last_fill_price: float = 0.0
      perm_id: int = 0
      strategy_name: str = ""
      symbol: str = ""
      action: str = "BUY"
  ```
  Gateway pushes raw dicts onto janus; the first consumer (dispatcher or execution manager) validates through the canonical model. This eliminates the triple definition while preserving trust-boundary validation.
- **What it achieves / why it might be better**:
  1. Single source of truth for event field names and types — eliminates drift risk between the three independent definitions.
  2. Reconciliation's `_OrderStatusEventModel` and execution's `_OrderStatusEventModel` currently define slightly different field sets for the same event type. Unification forces alignment.
  3. When a new field is added to a TWS callback (e.g., ibapi version upgrade), one model update propagates everywhere.
  4. Enables the gateway to push validated events rather than raw dicts, strengthening the pipeline.
- **Tradeoffs and risks of adopting it**:
  1. `src/core/events.py` would be a large module (~20 event types). The models themselves carry no business logic, only field definitions — so `src/core/` remains a leaf node.
  2. Production event validation adds ~5-15μs per event (Pydantic model construction). For tick data at high frequency, this could add up. Mitigation: validate at the execution trust boundary (once per event), not in the gateway.
  3. Some consumers only need 3-4 fields from a 10-field event. The canonical model forces them to accept the full field set (unused fields have defaults, so no functional impact).
  4. Medium effort: extract models, update 3 source files, update corresponding tests.
- **Blast radius**: New `src/core/events.py`. `src/gateway/gateway.py` (remove DEBUG-only event models or keep as aliases). `src/execution/execution.py` (replace `_OrderStatusEventModel`, `_ErrorEventModel`). `src/execution/reconciliation.py` (replace 4 private event models). `architecture.md` §3 `src/core/` file table. Tests in `tests/unit/gateway/` and `tests/unit/execution/` that reference the private models. Medium effort.
- **Safety-critical flag**: YES — event validation at the live execution trust boundary. If the unified model accidentally changes field types or defaults from what execution.py currently expects, fill processing or order status tracking could break. Full regression testing of execution and reconciliation paths required.
- **Status**: Done — Created `src/core/events.py` with 19 canonical Pydantic models (all `strict=True`). Replaced triple-defined models in gateway.py, execution.py, and reconciliation.py with imports. Updated architecture.md §3 and `src/core/__init__.py`. All 3589 tests pass (818 core + 499 gateway + 2272 execution). C-21 subsumed.

---

### C-18: Fix Risk Gate 6 concentration check to warn on missing price data instead of silently using `last_price` as fallback

- **Area affected**: `src/execution/risk.py` — Gate 6 (portfolio concentration)
- **Supersedes spec?**: n/a — the fallback behavior is an implementation detail not covered by spec
- **Current approach**: When computing portfolio concentration in Gate 6 (`risk.py` lines 1580-1628), the code calls `self._price_provider.get_last_price(sym)` for each held symbol. If the provider returns `None` (no tick data yet for that symbol), the code falls back to `last_price` — the price of the symbol being SUBMITTED, not the held symbol. This means a position in AAPL at $200/share would be valued using TSLA's $300 `last_price` if AAPL has no tick data yet. The concentration calculation is then based on incorrect notional values. Additionally, if `self._price_provider is None` entirely, ALL positions are valued at `last_price` (line 1600).
- **Rule(s) broken**: `execution_live.md` §9 Gate 6 ("Portfolio concentration — 30% single-name") — the gate's stated purpose is to prevent dangerous concentration, but the fallback behavior can produce wildly incorrect concentration percentages. `contracts.md` §5 ("Validate all external inputs via Pydantic before processing") — the `None` price is an untrusted external input that's silently replaced rather than flagged.
- **Why the rule exists**: Gate 6 exists to prevent portfolio blow-up from over-concentration in a single name. The fallback to `last_price` was likely a pragmatic choice to avoid rejecting ALL orders when price data is unavailable — better to estimate than to block trading entirely.
- **Proposed alternative**: When `get_last_price()` returns `None` for a held position:
  1. Log a WARNING with the symbol and the fact that concentration is computed with an approximation.
  2. Use the position's `avg_entry_price` from the virtual ledger as a conservative estimate (this data is always available for any held position).
  3. If `avg_entry_price` is also unavailable (shouldn't happen for a held position, but defensively), use `last_price` as final fallback BUT log at ERROR level.
  This preserves the non-blocking behavior while producing a more accurate concentration estimate and making the approximation visible in logs.
- **What it achieves / why it might be better**:
  1. Concentration check uses per-symbol entry prices (from the virtual ledger) instead of an unrelated symbol's price — far more accurate.
  2. Operator visibility: WARNING logs surface the data gap so the operator can investigate why tick data is missing.
  3. No new rejections or blocking behavior — the gate still passes/fails based on the calculation, just with better inputs.
- **Tradeoffs and risks of adopting it**:
  1. `avg_entry_price` may be stale if the symbol has moved significantly since entry. But it's still a better estimate than an unrelated symbol's price.
  2. Adds a dependency on `VirtualPosition.avg_entry_price` in the Gate 6 path. The `virtual_ledger` is already passed to `evaluate()`, and positions are already iterated — the data is available.
  3. Minor code change (~10 lines) but in a safety-critical path.
- **Blast radius**: `src/execution/risk.py` (Gate 6 block, ~10 lines changed). Tests in `tests/unit/execution/test_risk.py` covering Gate 6 scenarios. Small effort.
- **Safety-critical flag**: YES — risk gate / money path. The current behavior allows a strategy to accumulate a dangerously concentrated position when tick data for existing positions is unavailable (e.g., during initial connection phase before market data streams are fully subscribed). The proposed fix produces a more accurate concentration estimate, reducing the risk of portfolio blow-up from over-concentration.
- **Status**: Done — Gate 6 now excludes positions with missing prices and logs at ERROR for manual reconciliation. No fallback to last_price or avg_entry_price for different symbols.

---

### C-19: Make the 0.5% price cap threshold configurable via `config.yaml`

- **Area affected**: `src/execution/risk.py` — Gate 8 (price cap guard), `src/core/config.py`, `product_requirements.md` §2
- **Supersedes spec?**: n/a
- **Current approach**: `_PRICE_CAP_PCT: Decimal = Decimal("0.005")` is a module-level constant in `risk.py` (line 54). The 0.5% maximum deviation of entry limit prices from last price is hardcoded. `execution_live.md` §4 specifies "Entry limit orders must be within 0.5% of current market" as a fixed value.
- **Rule(s) broken**: `execution_live.md` §4 (specifies 0.5% as a fixed value, not configurable). `product_requirements.md` §2 (the config schema would gain a new field `risk.price_cap_pct`).
- **Why the rule exists**: A fixed 0.5% cap prevents operator misconfiguration that could allow dangerously distant limit orders. The value is conservative enough for most liquid equities.
- **Proposed alternative**: Add `price_cap_pct: float = 0.5` to `RiskConfig` in `config.py` (as a percentage, not a ratio — consistent with other risk config fields like `concentration_limit_pct`). `RiskGate.__init__` reads the config value. Add a `@field_validator` that enforces `0.1 <= price_cap_pct <= 5.0` to prevent extreme misconfiguration (0.1% to 5% range).
- **What it achieves / why it might be better**:
  1. Different asset classes have different spread characteristics. 0.5% is tight for futures (typical spread > 0.3%) but generous for large-cap equities (typical spread < 0.01%). Configurability allows tuning per deployment.
  2. Paper trading environments may want a looser cap for testing order submission without market-price sensitivity.
  3. The validator range guard (0.1%–5.0%) prevents the dangerous misconfiguration that the hardcoded value was designed to prevent.
- **Tradeoffs and risks of adopting it**:
  1. An operator setting `price_cap_pct: 5.0` allows limit orders up to 5% from market — this could result in poor fills in volatile conditions.
  2. One more config field to understand and document.
  3. Minimal code change (~15 lines across config + risk modules).
- **Blast radius**: `src/core/config.py` (`RiskConfig` — add field + validator). `src/execution/risk.py` (replace `_PRICE_CAP_PCT` constant with config value). `execution_live.md` §4 (update to say "configurable, default 0.5%"). `product_requirements.md` §2 (add field to risk section). Tests in `tests/unit/execution/test_risk.py` and `tests/unit/core/test_config.py`. Small effort.
- **Safety-critical flag**: YES — risk gate parameter. If the validator range is too loose (e.g., allowing 50% deviation), an operator could inadvertently disable the price cap gate. The proposed 0.1%–5.0% range bounds mitigate this but should be reviewed.
- **Status**: Done — RiskConfig.price_cap_pct added (default 0.5%, range 0.1–5.0%), hardcoded _PRICE_CAP_PCT removed from risk.py, config/config.yaml + steering docs updated.

---

### C-20: Define `NotifierProtocol` in `src/core/types.py` for typed notification delivery

- **Area affected**: `src/core/types.py`, `src/core/context.py`, `src/execution/shutdown.py`, `src/execution/risk.py`, `src/execution/dispatcher.py`, `src/execution/drift.py`, `src/execution/state.py`, `src/execution/universe_scheduler.py`
- **Supersedes spec?**: Would inform Phase 6.1 (Telegram Notification Service) spec design
- **Current approach**: Seven modules accept `notifier: object | None = None` as a constructor parameter (`shutdown.py`, `risk.py`, `dispatcher.py`, `drift.py`, `state.py`, `universe_scheduler.py`, plus `LiveContext` in `context.py`). The `object` type provides zero IDE guidance, zero type-checker enforcement, and zero documentation of what methods a notifier must implement. When Phase 6.1 builds the real notifier, every consumer will need to be updated to call the correct methods — but there's no interface contract defining what "correct" means.
- **Rule(s) broken**: `contracts.md` §1 ("Interfaces small and focused" — the current `object` type is not an interface at all). `contracts.md` §1 ("Every dependency injectable for mock substitution in tests" — without a protocol, mock construction is guesswork).
- **Why the rule exists**: The `object | None` pattern is a placeholder — Phase 6.1 hasn't been built yet. Defining a protocol before the implementation exists risks premature design that needs revision when the real notifier is built.
- **Proposed alternative**: Define a `NotifierProtocol` in `src/core/types.py`:
  ```python
  @runtime_checkable
  class NotifierProtocol(Protocol):
      async def send_alert(
          self,
          severity: Literal["CRITICAL", "HIGH", "INFO"],
          event_type: str,
          message: str,
          strategy_name: str | None = None,
      ) -> None: ...
  ```
  This covers the notification use cases already implicit in the codebase: kill switch activation (CRITICAL), strategy disabled (HIGH), reconnection (INFO). Update `LiveContext.notifier` type to `NotifierProtocol | None`. Update all consumer constructors from `object | None` to `NotifierProtocol | None`.
- **What it achieves / why it might be better**:
  1. Phase 6.1 spec can target a well-defined interface instead of discovering consumer expectations at implementation time.
  2. Execution modules can call `await self._notifier.send_alert(...)` now, guarded by `if self._notifier is not None`. These calls become working code the moment the real notifier is wired — no consumer-side changes needed.
  3. Tests can create mock notifiers that satisfy the protocol, giving confidence that the notification call sites are correct.
  4. Type checkers can verify that every `self._notifier` usage matches the protocol signature.
- **Tradeoffs and risks of adopting it**:
  1. The protocol locks the notifier interface before Phase 6.1 design. If the real notifier needs a different signature (e.g., structured event objects instead of string messages), the protocol must be revised.
  2. Adding `send_alert()` calls to execution modules before the notifier exists means those code paths are exercised only in tests (with mocks) until Phase 6.1.
  3. Small-medium effort: protocol definition + type annotation updates across 7 modules + test fixture updates.
- **Blast radius**: `src/core/types.py` (add protocol). `src/core/context.py` (update `LiveContext.notifier` type). `src/execution/shutdown.py`, `risk.py`, `dispatcher.py`, `drift.py`, `state.py`, `universe_scheduler.py` (update parameter types). Tests that construct these classes with mock notifiers. `architecture.md` §3 `src/core/` file table (add description). `Speculative: targets unbuilt phase` (Phase 6.1).
- **Safety-critical flag**: YES — notification delivery for kill switch activation and strategy disabling is safety-relevant. A well-typed protocol ensures the notifier interface is correct before the live system depends on it. If the protocol is wrong (e.g., missing a required parameter for kill switch alerts), the notifier would fail at runtime during a critical event.
- **Status**: Done — NotifierProtocol added to src/core/types.py, LiveContext.notifier typed, all 7 consumer constructors updated (shutdown, risk×2, dispatcher, drift, state, universe_scheduler), architecture.md updated.

---

### C-21: Switch execution trust-boundary event models from `strict=False` to `strict=True`

- **Area affected**: `src/execution/execution.py`, `src/execution/reconciliation.py`
- **Supersedes spec?**: n/a
- **Current approach**: The execution trust-boundary event models (`_OrderStatusEventModel`, `_ErrorEventModel` in `execution.py`; `_PositionEventModel`, `_OpenOrderEventModel`, `_OrderStatusEventModel`, `_ExecDetailsEventModel` in `reconciliation.py`) all use `model_config = {"strict": False}`. This allows silent type coercion — a float `1.0` is accepted where an `int` is expected, a numeric string `"100"` is accepted where a `float` is expected.
- **Rule(s) broken**: The proposal ENFORCES `contracts.md` §5 ("`strict=True` mandatory for all live execution path models") which the current code violates. The current `strict=False` setting was a deliberate departure from this rule to handle gateway events arriving as raw dicts with potentially mixed types.
- **Why the rule exists**: `strict=True` catches type mismatches at the trust boundary rather than letting them propagate into fill processing, PnL calculation, or order status tracking. Gateway events constructed from ibapi callbacks have known types (ibapi specifies `float` for prices, `int` for IDs) — if a value arrives as an unexpected type, that's a bug in the gateway, not something to silently coerce.
- **Proposed alternative**: Change all 6 event models to `model_config = {"strict": True}`. This requires verifying that gateway event construction (`_push_event()` in `gateway.py`) produces the correct types for every field. Any type mismatch discovered would be a gateway bug to fix, not something to coerce at the execution boundary.
- **What it achieves / why it might be better**:
  1. Enforces the system's own stated rule (`contracts.md` §5).
  2. Catches type bugs at the trust boundary (where they're easy to diagnose) instead of letting them propagate into Decimal conversions or position calculations (where they're hard to trace).
  3. The gateway already produces typed values from ibapi callbacks — there's no legitimate reason for type coercion at the execution boundary.
- **Tradeoffs and risks of adopting it**:
  1. If any gateway event field has the wrong type today (e.g., `filled` arrives as `int` instead of `float`), switching to strict=True would cause a `ValidationError` and the event would be discarded. This could silently drop fill notifications. Mitigation: thorough testing of every event type through the full gateway→execution pipeline.
  2. ibapi's type guarantees are not always documented precisely. Some callbacks may produce `Decimal` for volume (ibapi documents this) which would fail strict `float` validation. The gateway must ensure conversion before pushing.
  3. Low effort (6 model configs changed) but requires careful integration testing.
- **Blast radius**: `src/execution/execution.py` (2 model configs). `src/execution/reconciliation.py` (4 model configs). `src/gateway/gateway.py` (verify type correctness of all event construction). Tests in `tests/unit/execution/` and `tests/unit/gateway/`. Small effort for the change itself; medium effort for verification.
- **Safety-critical flag**: YES — money path / fill processing. If a critical event (e.g., `order_status` with `status="Filled"`) is discarded because of a type mismatch that was previously silently coerced, the execution layer would never process the fill, leaving the virtual ledger inconsistent with the broker. Full gateway-to-execution integration testing is mandatory before deploying this change.
- **Status**: Rejected (redundant — subsumed by C-17). The unified models in `src/core/events.py` already use `strict=True`, which was C-21's entire intent.

---

### C-22: Move `pandas` from dev to main production dependencies

- **Area affected**: `pyproject.toml`, `product_requirements.md` §7
- **Supersedes spec?**: n/a
- **Current approach**: `pandas==2.3.3` is listed under `[project.optional-dependencies] dev`, alongside test tools (`pytest`, `ruff`, `mypy`). A separate `research` optional group lists `pandas>=2.0.0` (unpinned). However, 15+ production `src/` modules import pandas at runtime: `src/strategy/base.py`, `src/data/historical/downloader.py`, `src/data/historical/normalizer.py`, `src/data/historical/parquet_store.py`, `src/data/live/feed_manager.py`, `src/indicators/adapter.py`, `src/backtest/` (10+ modules), `src/data/historical/ingest.py`, `src/data/historical/resolver.py`.
- **Rule(s) broken**: `tech_constraints.md` §4 ("Pin exact versions for ALL production dependencies") — pandas is a production dependency but is pinned only in the dev group. `product_requirements.md` §7 lists pandas under "Dependency Summary" as a required package for "Data manipulation" — but it's not in the main `dependencies` list.
- **Why the rule exists**: Exact pinning for production dependencies ensures reproducible deployments. Dev dependencies are tools that don't ship with the application.
- **Proposed alternative**: Move `pandas==2.3.3` from `dev` to the main `dependencies` list in `pyproject.toml`. Remove the unpinned `pandas>=2.0.0` from the `research` optional group (it's redundant once pandas is a main dependency). This aligns the packaging with the runtime reality.
- **What it achieves / why it might be better**:
  1. `pip install ibkr-strategy-factory` (without `[dev]`) would actually work — currently it crashes on the first import of any data or strategy module.
  2. A single pinned version everywhere — no version divergence between `dev` (`==2.3.3`) and `research` (`>=2.0.0`).
  3. Follows the project's own rule: production dependency → main dependencies with exact pin.
- **Tradeoffs and risks of adopting it**:
  1. Slightly larger base install (pandas pulls in numpy, pytz, python-dateutil — but numpy is already in main deps and the others are small).
  2. None of the tradeoffs are meaningful — this is a correctness fix for packaging metadata.
- **Blast radius**: `pyproject.toml` (move one line, remove one line). `product_requirements.md` §7 (no change needed — already lists pandas). Minimal effort.
- **Safety-critical flag**: NO — packaging metadata, not a runtime behavior change.
- **Status**: Done — pandas==2.3.3 moved to main dependencies, removed from dev and research optional groups

---

### C-23: Extract canonical `SYMBOL_PATTERN` into `src/core/const.py` to eliminate 6+ duplications

- **Area affected**: `src/core/const.py`, `src/cli/shared.py`, `src/execution/position_commands.py`, `src/dashboard/position_routes.py`, `src/backtest/stress_test.py`, `src/backtest/walk_forward.py`
- **Supersedes spec?**: n/a
- **Current approach**: Six modules define their own copy of the symbol validation pattern, with subtle inconsistencies:
  - `src/cli/shared.py`: `_SYMBOL_PATTERN = r"^[A-Z0-9._]+$"` (string, no length limit)
  - `src/execution/position_commands.py`: `_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9._-]{1,20}$")` (compiled, 1-20 chars, allows hyphen)
  - `src/dashboard/position_routes.py`: `_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9._-]{1,20}$")` (compiled, 1-20 chars, allows hyphen)
  - `src/backtest/stress_test.py`: `_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9._]+$")` (compiled, no length limit, no hyphen)
  - `src/backtest/walk_forward.py`: `_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9._]+$")` (compiled, no length limit, no hyphen)
  - `src/backtest/zipline_bundle_ingest.py`: `_UNSAFE_SYMBOL_PATTERN` (inverse check — different approach entirely)
  
  The discrepancy between the patterns (hyphen allowed vs not, length limit vs not) means a symbol valid in position_commands could be rejected by stress_test.
- **Rule(s) broken**: `contracts.md` §1 ("No module-level mutable global state" is not violated, but the principle of DRY and single-source-of-truth is — same concept expressed in `architecture.md` §8 naming conventions and the `NAME_PATTERN` precedent in `src/core/const.py` which already canonicalizes the strategy name pattern).
- **Why the rule exists**: Each module defined its own pattern because the pattern was needed locally and `src/core/const.py` didn't offer one. The `NAME_PATTERN` (for strategy names) was canonicalized; `SYMBOL_PATTERN` was not.
- **Proposed alternative**: Add `SYMBOL_PATTERN: re.Pattern[str] = re.compile(r"^[A-Z0-9._-]{1,20}$")` to `src/core/const.py` (the most restrictive variant that allows hyphens and enforces a length limit). Replace all 5+ local definitions with imports from `src/core/const`. The `zipline_bundle_ingest.py` inverse check can keep its specialized filesystem-safety pattern but should also validate against `SYMBOL_PATTERN` for semantic correctness.
- **What it achieves / why it might be better**:
  1. A symbol accepted in one module is guaranteed to be accepted in all others — no silent validation divergence.
  2. If the symbol character set ever needs to change (e.g., adding `/` for futures), one change propagates everywhere.
  3. Follows the established `NAME_PATTERN` precedent already in `src/core/const.py`.
- **Tradeoffs and risks of adopting it**:
  1. Choosing the canonical pattern requires a decision: should hyphens be allowed? Should there be a length limit? The execution/dashboard modules say yes to both; the backtest modules say no.
  2. Minor refactor across 5+ modules.
- **Blast radius**: `src/core/const.py` (add one constant). `src/cli/shared.py`, `src/execution/position_commands.py`, `src/dashboard/position_routes.py`, `src/backtest/stress_test.py`, `src/backtest/walk_forward.py` (replace local patterns with import). Tests that validate symbol patterns. Small effort.
- **Safety-critical flag**: NO — input validation improvement, no live-money path impact.
- **Status**: Done — SYMBOL_PATTERN added to src/core/const.py, re-exported from src/core/__init__.py; local definitions replaced in cli/shared.py, execution/position_commands.py, dashboard/position_routes.py, backtest/stress_test.py, backtest/walk_forward.py; call sites updated to use compiled pattern .match()

---

### C-24: Decompose `src/cli/research/commands.py` (4,010 lines) into per-domain modules

- **Area affected**: `src/cli/research/commands.py`, `src/cli/research/`, `architecture.md` §3
- **Supersedes spec?**: n/a — extends C-02 (Done) which moved code from `research.py` to `src/cli/`
- **Current approach**: C-02 moved the monolithic `research.py` (2,470 lines) into `src/cli/research/commands.py`. Since then, Phases 8 and 9A/9B added more commands. `commands.py` is now 4,010 lines — the single largest file in the codebase. It contains 18+ `_cmd_*` handler functions (each 50-200 lines), display helpers, argument parser construction (`_build_parser` at ~300 lines), and all dependency wiring.
- **Rule(s) broken**: `architecture.md` §8 / `contracts.md` §1 (Single Responsibility — a 4,010-line file with 18+ handler functions violates "Each class has exactly ONE reason to change", extended to modules).
- **Why the rule exists**: Single responsibility limits the blast radius of changes. When a new CLI command is added, it should affect one focused module, not a 4,010-line file.
- **Proposed alternative**: Split into per-domain modules under `src/cli/research/`:
  ```
  src/cli/research/
  ├── __init__.py           # Re-exports main, _build_parser (backward compat)
  ├── commands.py           # Thin dispatcher: main(), _build_parser()
  ├── sweep_commands.py     # _cmd_sweep, _cmd_pipeline, _cmd_adhoc
  ├── data_commands.py      # _cmd_download, _cmd_normalize, _cmd_ingest, _cmd_reconcile
  ├── analysis_commands.py  # _cmd_evaluate, _cmd_report, _cmd_sensitivity, _cmd_stress_test
  ├── registry_commands.py  # _cmd_list_strategies, _cmd_promote
  ├── advanced_commands.py  # _cmd_monte_carlo, _cmd_walk_forward, _cmd_trade_analysis
  └── universe_commands.py  # _cmd_universe_backtest, _cmd_universe_resolve
  ```
  `commands.py` becomes a thin entry point (~200 lines) that builds the argument parser and dispatches to the correct handler module. Each handler module is 200-600 lines.
- **What it achieves / why it might be better**:
  1. Each command domain is independently navigable and testable.
  2. Adding a new command (Phase 7 AI generation) requires a new file, not editing a 4,010-line monolith.
  3. `_build_parser()` stays in `commands.py` as the central dispatcher — only the handler implementations are distributed.
- **Tradeoffs and risks of adopting it**:
  1. More files to navigate. The flat structure has the advantage of "everything in one place."
  2. Test imports referencing `commands._cmd_sweep` would need updating (or `commands.py` re-exports for backward compatibility).
  3. Medium effort: 4,010 lines to split into 7-8 files, plus test import updates.
- **Blast radius**: `src/cli/research/commands.py` (shrinks from 4,010 to ~200 lines). New files in `src/cli/research/`. `research.py` re-exports (may need updating). `src/cli/__init__.py` re-exports. Tests in `tests/unit/cli/` and `tests/integration/` that import from `commands`. `architecture.md` §3 `src/cli/` file table. Medium effort.
- **Safety-critical flag**: NO — research/CLI path only.
- **Status**: Done — decomposed into 6 domain modules (data_commands, sweep_commands, analysis_commands, registry_commands, advanced_commands, universe_commands). commands.py is now a thin dispatcher (~550 lines with parser). All tests pass, lint-imports clean.

---

### C-25: Eliminate `research.py` backward-compatible re-exports of 30 private names

- **Area affected**: `research.py`, `tests/` files that import from `research.py`
- **Supersedes spec?**: n/a
- **Current approach**: `research.py` re-exports ~30 private (`_`-prefixed) names from `src/cli/research/commands` and `src/cli/shared` for backward compatibility with test imports:
  ```python
  from src.cli.research.commands import (
      _auto_download_for_sweep,  # noqa: F401
      _build_parser,  # noqa: F401
      _cmd_sweep,  # noqa: F401
      # ... 15+ more private names
  )
  from src.cli.shared import (
      _STRATEGY_NAME_PATTERN,  # noqa: F401
      _auto_evaluate_after_sweep,  # noqa: F401
      # ... 8+ more private names
  )
  ```
  Each re-export has `# noqa: F401` to suppress unused-import warnings.
- **Rule(s) broken**: `contracts.md` §1 ("NEVER access private attributes (`_`-prefixed) from outside the owning class" — extends to module-level privates by the principle established in Track B finding B-010). `architecture.md` §2 ("No ad-hoc utility files at project root" — `research.py` should be a thin entry point, not a re-export hub).
- **Why the rule exists**: Private names are implementation details. Re-exporting them across module boundaries creates invisible coupling — tests that import `_cmd_sweep` from `research.py` depend on the internal name in `commands.py`, and any rename requires updating both the re-export AND the test.
- **Proposed alternative**: Update all test files to import directly from `src/cli/research/commands` or `src/cli/shared`. Remove all private name re-exports from `research.py`, leaving it as a pure thin entry point (~5 lines: parse args, call `main()`).
- **What it achieves / why it might be better**:
  1. `research.py` becomes the thin entry point it was always intended to be (per C-02).
  2. Test imports point to the actual owning module, eliminating the indirection.
  3. Removes ~30 `# noqa: F401` suppressions.
- **Tradeoffs and risks of adopting it**:
  1. Every test file that imports from `research.py` needs updating. This could be 20+ test files based on the number of re-exported names.
  2. If any external scripts or CI pipelines import from `research.py`, they would break.
  3. Medium effort: systematic find-and-replace across test files.
- **Blast radius**: `research.py` (shrinks from ~50 lines to ~5). Test files under `tests/` that import private names from `research` (estimated 20+ files). Small-medium effort (mechanical find-and-replace).
- **Safety-critical flag**: NO — test infrastructure only.
- **Status**: Done — Removed all 30 re-exports from research.py (now 9-line thin entry point). Updated 12 test files to import from src.cli.research.commands or src.cli.shared. Removed obsolete test_cli_extraction.py (tested the re-export mechanism itself). Fixed 1 mock patch target in test_auto_download.py.

---

### C-26: Add SQLite schema version tracking for `live_state.sqlite` and `audit.sqlite`

- **Area affected**: `src/execution/state.py`, `src/execution/theoretical_monitor.py`
- **Supersedes spec?**: n/a — no migration framework was specified
- **Current approach**: `StatePersistence` creates tables with `CREATE TABLE IF NOT EXISTS`. New columns added by later features (e.g., Phase 9B's theoretical monitor table) are handled by a mix of `ALTER TABLE` with exception catching and new `CREATE TABLE IF NOT EXISTS` statements. There's no version tracking — the code doesn't know what schema version the database was created with. If a future feature needs to rename or drop a column, there's no mechanism to detect the current state and apply the correct migration.
- **Rule(s) broken**: None directly broken — this is additive. However, the proposal introduces a pattern not covered by current steering rules, adding a `schema_version` table and sequential migration functions to `src/execution/state.py`.
- **Why the rule exists**: The `CREATE TABLE IF NOT EXISTS` pattern is simple and sufficient for append-only schema evolution (only adding new tables and columns). Explicit migration frameworks add complexity.
- **Proposed alternative**: Add a `schema_version` table to both `live_state.sqlite` and `audit.sqlite`:
  ```sql
  CREATE TABLE IF NOT EXISTS schema_version (
      version INTEGER NOT NULL,
      applied_at TEXT NOT NULL
  );
  ```
  On startup, `StatePersistence.__init__()` reads the current version (0 if table doesn't exist → bootstrap migration). Sequential migration functions run to bring the schema up to `CURRENT_SCHEMA_VERSION`. Each migration is a single function that runs inside a transaction.
- **What it achieves / why it might be better**:
  1. Every `live.py` startup knows exactly what schema version it's running against.
  2. Future features that need schema changes (column renames, type changes, new indexes) have a clean mechanism.
  3. The current `ALTER TABLE ... ADD COLUMN` with exception catching (for "column already exists") is fragile — it doesn't distinguish between a column that was already migrated and a different `OperationalError`.
  4. Operational visibility: the operator can query `schema_version` to verify the database state.
- **Tradeoffs and risks of adopting it**:
  1. Adds complexity to the startup path. A buggy migration function could corrupt the state database.
  2. Migrations must be idempotent or transactional (SQLite supports `BEGIN/COMMIT`).
  3. The existing schema is small enough (6 tables in `live_state`, 1 in `audit`) that ad-hoc `ALTER TABLE` is still manageable. The benefit grows with future features.
  4. Medium effort: migration framework + retroactive version assignment for existing schema + tests.
- **Blast radius**: `src/execution/state.py` (add migration framework, ~100-150 lines). `src/execution/theoretical_monitor.py` (integrate with version tracking instead of independent `CREATE TABLE`). Tests in `tests/unit/execution/test_state.py`. Medium effort.
- **Safety-critical flag**: YES — state persistence / live path. A buggy migration running on a production `live_state.sqlite` could corrupt position data, PnL records, or order audit history. Migrations must be tested exhaustively with both empty databases and populated databases from each prior version.
- **Status**: Done — Schema version tracking added to both live_state.sqlite and audit.sqlite. CURRENT_SCHEMA_VERSION=1 / CURRENT_AUDIT_SCHEMA_VERSION=1 with bootstrap migration (v0→v1). Sequential migration framework with transactional per-version steps. Existing _create_tables() and _migrate_* methods folded into v0→v1 bootstrap. 160 state tests + 46 monitor tests + 11 property tests pass.

---

### C-27: Remove dead ruff per-file-ignores for non-existent `src/live/` paths

- **Area affected**: `pyproject.toml`
- **Supersedes spec?**: n/a
- **Current approach**: `pyproject.toml` contains two ruff per-file-ignores entries referencing the pre-C-01 `src/live/` path that no longer exists:
  - Line 162: `"src/live/gateway.py" = ["TID252"]`
  - Line 167: `"src/live/**/*.py" = []`
  
  These are dead config entries left over from C-01's `src/live/` → `src/gateway/` + `src/execution/` split. The correct entries for the new paths already exist (line 164: `"src/gateway/gateway.py" = ["TID252"]`).
- **Rule(s) broken**: `tech_constraints.md` §8 ("ruff check . and ruff format --check . MUST pass in CI with zero violations" — these dead entries don't cause violations, but they are stale config that could confuse a developer reading pyproject.toml for the canonical rule set).
- **Why the rule exists**: Ruff per-file-ignores document intentional rule exceptions. Dead entries suggest rules that don't apply to files that don't exist, adding noise to the config.
- **Proposed alternative**: Delete the two dead entries for `src/live/gateway.py` and `src/live/**/*.py` from pyproject.toml.
- **What it achieves / why it might be better**: Clean config with no dead references. A developer reading pyproject.toml gets an accurate picture of which files have intentional rule exceptions.
- **Tradeoffs and risks of adopting it**: None. Pure cleanup.
- **Blast radius**: `pyproject.toml` (delete 2 lines). Minimal effort.
- **Safety-critical flag**: NO — tooling config cleanup.
- **Status**: Done — deleted stale `src/live/gateway.py` and `src/live/**/*.py` per-file-ignores entries from pyproject.toml

---

### C-28: Consolidate `TheoreticalPerformanceMonitor`'s independent SQLite connection into `StatePersistence`

- **Area affected**: `src/execution/theoretical_monitor.py`, `src/execution/state.py`
- **Supersedes spec?**: n/a — the dual-connection pattern is an implementation detail from Feature 9B
- **Current approach**: `TheoreticalPerformanceMonitor` opens its own independent SQLite connection to `live_state.sqlite` (via `sqlite3.connect()` in `__init__`). It creates its own tables (`theoretical_cycles`, `theoretical_positions`, `theoretical_performance`) and manages its own transactions. `StatePersistence` separately owns the primary connection to the same database. Both use WAL mode, which supports concurrent readers, but having two independent writers to the same database can cause `SQLITE_BUSY` under write contention. The monitor defensively catches all `sqlite3.Error` exceptions and logs at WARNING.
- **Rule(s) broken**: `contracts.md` §1 ("Separate I/O adapters, computation engines, and state managers into distinct classes" — having two independent state managers for the same database file violates single-ownership). `tech_constraints.md` §6 ("NEVER silence errors with empty `except` blocks" — the monitor's blanket `sqlite3.Error` catch is not empty, but it does silently swallow write failures that could indicate state corruption).
- **Why the rule exists**: The monitor was designed to be "non-blocking" — its docstring explicitly states "all sqlite3 errors are caught and logged at WARNING, never propagated." This ensures the monitoring path can never crash the live trading loop. The separate connection avoids coupling the monitor's lifecycle to `StatePersistence`.
- **Proposed alternative**: Add the monitor's three tables to `StatePersistence`'s schema. `TheoreticalPerformanceMonitor` receives a `StatePersistence` reference (already available via `LiveContext`) and delegates all database operations through it. `StatePersistence` gains `persist_theoretical_cycle()`, `query_theoretical_performance()`, etc. — thin wrappers that maintain the "log and swallow on failure" semantics but use the shared connection.
- **What it achieves / why it might be better**:
  1. Single writer to `live_state.sqlite` — eliminates `SQLITE_BUSY` risk under concurrent writes.
  2. The monitor's tables participate in the same backup rotation (SR-07) as other state tables.
  3. Schema versioning (C-26, if accepted) covers all tables in one migration framework.
  4. `StatePersistence` already manages 6+ tables — adding 3 more is consistent with its role.
- **Tradeoffs and risks of adopting it**:
  1. Couples the monitor's lifecycle to `StatePersistence`. If `StatePersistence` is in an error state, the monitor can't write either. (Mitigation: the monitor's write methods can still catch errors and log.)
  2. `StatePersistence` grows by ~100 lines (3 table creation statements + 4-5 thin persistence methods).
  3. Changes the `TheoreticalPerformanceMonitor` constructor interface (drops `db_path`, adds `state_persistence`).
- **Blast radius**: `src/execution/theoretical_monitor.py` (remove direct SQLite connection, delegate to StatePersistence). `src/execution/state.py` (add table creation + persistence methods). Tests in `tests/unit/execution/test_theoretical_monitor.py` and `tests/unit/execution/test_state.py`. Medium effort.
- **Safety-critical flag**: YES — state persistence / live path. The theoretical monitor tracks paper execution performance data; corrupting this data isn't as dangerous as corrupting real position data, but a `SQLITE_BUSY` error on the shared connection could affect `StatePersistence`'s write path if not handled correctly. The "log and swallow" pattern must be preserved for monitor operations to prevent cascading failures.
- **Status**: Done — Monitor's direct sqlite3.connect() removed. Constructor takes StatePersistence (live path). from_db_path() classmethod added for CLI/test path via _StandalonePersistence adapter. 10 thin monitor_* methods added to StatePersistence with log-and-swallow semantics. All 2272 execution tests pass.

---

## Re-Exploration Cross-Proposal Contradiction Check

### New-vs-new contradictions

1. **C-16 and C-17 interact but don't conflict**: C-16 (execution subpackages) reorganizes the file structure; C-17 (unified event models) moves event definitions to `src/core/`. If both are accepted, the execution subpackages would import shared event models from `src/core/events.py` rather than defining private models locally. This is complementary — C-17 reduces the need for per-subpackage model definitions, making C-16's decomposition cleaner. Recommendation: adopt C-17 before C-16.

2. **C-16 and C-28 interact but don't conflict**: C-16 would place `state.py` in `src/execution/state/` subpackage and `theoretical_monitor.py` at the execution package root. C-28 consolidates the monitor's DB operations into `StatePersistence`. If both are accepted, C-28 should be done first (consolidate the connection) and C-16 second (reorganize the files). This way `theoretical_monitor.py` has no direct SQLite dependency when it's moved.

3. **C-26 and C-28 are complementary**: C-26 (schema versioning) provides the framework; C-28 (consolidate monitor connection) brings the monitor's tables under that framework. Adopting both together is cleaner than either alone.

### New-vs-prior contradictions

4. **C-16 extends C-01**: C-01 (Done) split `src/live/` into `src/gateway/` + `src/execution/`. C-16 further splits `src/execution/` into subpackages. No conflict — C-16 is a natural continuation of the same principle at a finer granularity.

5. **C-24 extends C-02**: C-02 (Done) moved `research.py` code to `src/cli/research/commands.py`. C-24 further decomposes `commands.py` into per-domain modules. No conflict — same principle, finer granularity.

6. **C-25 cleans up a C-02 artifact**: C-02 left backward-compat re-exports in `research.py`. C-25 removes them. No conflict — C-25 completes the intent of C-02.

7. **C-17 may conflict with C-21 if adopted separately**: C-17 proposes shared event models with `strict=True`. C-21 proposes changing existing models to `strict=True`. If C-17 is accepted (replacing the existing models with shared ones), C-21 becomes redundant — the new shared models would already be strict. If C-17 is rejected but C-21 is accepted, the existing private models become strict individually. No blocking conflict, but C-17 subsumes C-21.

### Implementation order (if multiple accepted)

1. C-27 (dead ruff config) — trivial, do first.
2. C-22 (pandas dependency) — trivial, do anytime.
3. C-23 (SYMBOL_PATTERN) — small, independent.
4. C-25 (research.py re-exports) — small, independent.
5. C-19 (price cap config) — small, independent.
6. C-18 (Gate 6 price fallback) — small, safety-critical.
7. C-17 (unified event models) — medium, do before C-16 and C-21.
8. C-21 (strict=True) — redundant if C-17 accepted; otherwise medium.
9. C-20 (NotifierProtocol) — medium, do before Phase 6.1.
10. C-28 (consolidate monitor connection) — medium, do before C-26 and C-16.
11. C-26 (schema versioning) — medium, do after C-28 if both accepted.
12. C-24 (CLI decomposition) — medium, independent.
13. C-16 (execution subpackages) — large, do last.

---

## Re-Exploration Scope Disclosure (2026-09-05)

This re-exploration covered: all 10 steering files, 42 spec directories (high-level alignment check), the full `src/` tree (91 files, ~61K lines), `research.py`, `pyproject.toml`, all prior audit findings (Track A: 41, Track B: 40+, Track C: 15).

### Areas examined in depth
- `src/execution/` (16 files, 17,897 lines) — all modules read, line counts verified, dependency patterns traced.
- `src/gateway/gateway.py` — event model definitions, `_push_event()` type handling, threading model.
- `src/execution/risk.py` — all 10 gates traced, concentration gate fallback logic verified.
- `src/core/config.py` — all sub-models reviewed, schema coverage against steering file checked.
- `pyproject.toml` — dependency groups, ruff config, import-linter contracts.
- `research.py` — re-export inventory, entry point structure.
- Test infrastructure — structure, coverage patterns, suppressed warnings.

### Areas NOT examined in this re-exploration
- **Individual Phase 4-9 spec `design.md` documents**: Specs were checked for existence and alignment with code structure but not read line-by-line. Spec-level design challenges may exist that this exploration did not surface.
- **Zipline bundle ingest internals** (`zipline_bundle_ingest.py`, 931 lines): Complex and Zipline-version-specific. Not traced in detail.
- **Walk-forward window partitioning math** (`walk_forward.py`): Interface read but IS/OOS sliding logic not verified.
- **Integration test quality**: Structure verified (138 tests, 113 TWS-connection skips) but individual test patterns not examined for anti-patterns.
- **`live.py` full boot sequence**: Entry point and argument parsing read, but the `_run_gateway()` coroutine orchestration not step-by-step traced.
- **Dashboard and notifications**: Phase 6 is unbuilt. Only the minimal `position_routes.py` skeleton was examined.
- **Phase 7 (AI Generation)**: Entirely unbuilt. No code to examine.

