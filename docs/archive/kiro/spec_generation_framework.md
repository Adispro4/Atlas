---
inclusion: fileMatch
fileMatchPattern: ".kiro/specs/**"
---

# Spec Generation Framework — Mandatory Protocols for Feature Specification Agents

This document governs ALL feature specification sessions executed by Kiro's AI agents. Every rule is absolute and non-negotiable. No specification may be generated, approved, or executed without strict compliance with every section below.

---

## 1. Target Steering File & Tracking Matrix

### Steering Documentation Map — Mandatory Header

Before drafting ANY feature specification, the AI agent MUST define a **Steering Documentation Map** at the top of the `requirements.md` file. This map explicitly lists which workspace steering files are authoritative for the feature being specified.

```markdown
## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---------------|-----------|--------------------------|
| tech_constraints.md | PRIMARY | BaseStrategy interface, Pydantic validation gates, janus threading |
| execution_live.md | PRIMARY | Risk Gate decision matrix, bracket enforcement, no-fly zones |
| data_pipeline.md | SECONDARY | MTF aggregation, bar completeness, gap-filling |
| ... | ... | ... |
```

### Steering Map Rules

- The AI MUST NOT begin drafting requirements until the Steering Documentation Map is complete.
- The AI MUST mark each steering file as `PRIMARY` (directly governs this feature), `SECONDARY` (tangentially relevant), or `NOT APPLICABLE`.
- The AI MUST pull specific constraint IDs (e.g., "RM-06", "GW-02", "SR-01") into the requirements when referencing steering rules.
- The AI MUST NOT operate blindly without explicit document routing. Spec loops without a Steering Map are strictly forbidden.

### Spec Phase Issues — Mandatory Cross-Reference

**CRITICAL**: The AI MUST actively load, scan, and reference `.kiro/steering/spec_phase_issues.md` at the start of EVERY feature specification session.

- The AI MUST check whether the feature being specified touches ANY of the deferred issues listed in `spec_phase_issues.md`.
- If the feature intersects a deferred issue, the `requirements.md` MUST explicitly state how the design resolves or protects against that specific architectural constraint.
- The AI MUST NOT ignore or defer issues that are directly relevant to the feature being specified. They MUST be resolved in the design.
- The AI MUST log which `spec_phase_issues` items were evaluated and their resolution status in the requirements file.

---

## 2. Global System Cohesion & Integration Gate (No Silo Development)

### Purpose

To completely eliminate the risk of features being developed as isolated, independent silos that fail to integrate with the existing system architecture, every single Feature Spec MUST include a dedicated **Global System Integration and Interface Matrix**.

### Integration Matrix — Mandatory Section in `design.md`

```markdown
## Global System Integration Matrix

### Upstream Dependencies (What feeds INTO this feature)

| Source Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| src/<package>/<module>.py | <description of data> | <queue / method call / etc.> | <dict / Pydantic model / etc.> |
| ... | ... | ... | ... |

### Downstream Dependencies (What CONSUMES this feature's output)

| Target Module | Data Type | Delivery Mechanism | Format |
|--------------|-----------|-------------------|--------|
| src/<package>/<module>.py | <description of data> | <queue / method call / etc.> | <dict / Pydantic model / etc.> |
| ... | ... | ... | ... |

### State Mutation Map

| State Store | Table/Key | Mutation Type | Trigger |
|-------------|-----------|---------------|---------|
| live_state.sqlite | strategy_positions | UPDATE qty | on_fill() callback |
| audit.sqlite | signal_audit | INSERT | Every generate_signals() call |
| ... | ... | ... | ... |
```

### Integration Rules

- The AI MUST NOT design any feature without explicitly mapping its upstream and downstream dependencies.
- The AI MUST verify that every data input to the feature has a defined producer in the existing architecture.
- The AI MUST verify that every data output from the feature has a defined consumer in the existing architecture.
- The AI MUST confirm that new data models, state mutations, and execution timings align perfectly with the pre-existing system state.
- The AI MUST identify and document any NEW interfaces this feature introduces that other modules will need to consume in the future.
- The AI MUST flag any circular dependencies or bidirectional couplings as architectural violations requiring resolution before proceeding.
- The AI MUST verify thread boundary compliance: inbound data via janus queue, outbound broker calls direct from asyncio thread.

### Integration Matrix Verification Against Real Code (not just intent)

For every row already implemented (i.e. the producing or consuming module already exists in `src/`), the AI MUST NOT populate the Integration Matrix from memory, from the steering docs' description, or from what the producer/consumer *should* do — it MUST open the actual producer file and the actual consumer file and confirm the row reflects what the code truly does today. A steering doc describing a schema and the actual implemented function returning something slightly different is a real defect to surface immediately, not something to silently paper over in the matrix.

For each upstream/downstream row against already-implemented code, additionally verify and note in the matrix:
- **Object type consistency**: does the producer's actual return type/signature match what the matrix claims (e.g. `Decimal` vs `float`, `np.ndarray` vs `pd.Series`, a specific Pydantic model vs a raw `dict`)? Flag any mismatch as a blocking issue, not a footnote.
- **Function signature consistency**: if this feature will call an existing function, does the call in the design actually match that function's real current signature (parameter names, order, types, defaults) — not the signature implied by its docstring or the steering docs?
- **Units and nullability**: confirm units (e.g. USD vs shares, seconds vs ms) and whether a field can legitimately be `None`/absent match between what's produced and what this design assumes.

If a dependency listed in the matrix does not exist yet (this feature is ahead of its dependency, or the dependency is planned but unbuilt), mark the row `PLANNED — not yet implemented` rather than inventing a plausible-looking contract, and flag this explicitly to the user as a build-order risk per §9.

---

## 3. Mandatory Three-File Specification Artifacts

### Sequential File Generation

Every single feature specification session MUST generate three distinct, sequential markdown files before a single line of production code is written. These files are generated in strict order — each depends on the previous.

### File 1: `requirements.md`

**Purpose**: Define WHAT the feature does, for whom, and under what constraints.

**Mandatory sections**:
1. **Steering Documentation Map** (Section 1 of this framework)
2. **Spec Phase Issues Cross-Reference** (which deferred issues are resolved)
3. **Audit & Backlog Cross-Reference** (which `audit_notes.md` entries and `review_backlog.md` T2 items are relevant to this feature, and how the design accounts for them — or "none applicable" with justification)
4. **User Stories** (structured using EARS notation — see below)
5. **Functional Requirements** (numbered, testable, traceable)
6. **Non-Functional Requirements** (performance, security, reliability)
7. **Edge Cases & Failure Modes** (exhaustive enumeration)
8. **Acceptance Criteria** (binary pass/fail conditions)

**EARS Notation (Easy Approach to Requirements Syntax)**:

All functional requirements MUST use one of these five EARS patterns:

| Pattern | Template | Example |
|---------|----------|---------|
| Ubiquitous | "The system SHALL [action]" | "The system SHALL validate all signals via SignalOutput Pydantic model" |
| Event-driven | "WHEN [event], the system SHALL [action]" | "WHEN a bar closes, the system SHALL dispatch it to subscribed strategies" |
| State-driven | "WHILE [state], the system SHALL [action]" | "WHILE kill_switch_active is True, the system SHALL reject all order submissions" |
| Unwanted | "IF [condition], THEN the system SHALL [action]" | "IF reconnection fails within 30s, THEN the system SHALL trigger safety pause" |
| Optional | "WHERE [feature enabled], the system SHALL [action]" | "WHERE allow_outside_rth is True, the system SHALL set order.outsideRth = True" |

### File 2: `design.md`

**Purpose**: Define HOW the feature is built — micro-architecture, interfaces, and schemas.

**Mandatory sections**:
1. **Global System Integration Matrix** (Section 2 of this framework)
2. **Module Architecture** (which files are created/modified, class hierarchy)
3. **Function & Method Signatures** (exact Python signatures with type annotations)
4. **Pydantic Data Schemas** (every model used for validation)
5. **Thread Boundary Compliance** (janus inbound, direct outbound, no shared state)
6. **Database/Ledger Schemas** (SQLite CREATE TABLE statements)
7. **Configuration Schema** (new config.yaml keys with types and defaults)
8. **Error Handling Matrix** (error → classification → recovery action)
9. **Anti-Overengineering Compliance** (Section 6 of this framework)

### File 3: `tasks.md`

**Purpose**: Define the linear execution plan — what to build, in what order, and how to verify.

**Mandatory structure per task**:
```markdown
- [ ] Task N: [Concise description]
  - **Requirement Trace**: FR-XX, NFR-YY
  - **Files Modified**: src/module/file.py
  - **Dependencies**: Task N-1 must be complete
  - **Testing Criteria**: [Specific assertion or test command]
  - **Estimated Complexity**: Low | Medium | High
```

### Three-File Rules

- The AI MUST generate files in strict order: `requirements.md` → `design.md` → `tasks.md`.
- The AI MUST NOT skip any file or merge files together.
- The AI MUST NOT begin `design.md` until `requirements.md` is approved by the user.
- The AI MUST NOT begin `tasks.md` until `design.md` is approved by the user.
- The AI MUST ensure every task in `tasks.md` traces back to at least one requirement in `requirements.md`.
- The AI MUST ensure every requirement in `requirements.md` is addressed by at least one task in `tasks.md`.

---

## 4. The Non-Skippable SDD Phase Enforcement

### Rigid Gatekeeping Lifecycle

The specification process follows a strict, sequential phase model. No phase may be skipped, reordered, or compressed.

### Phase 1: Requirements Ingestion & Conflict Analysis

**Actions**:
1. Load and scan ALL relevant steering files (per Steering Documentation Map).
2. Load and scan `.kiro/steering/spec_phase_issues.md` for architectural constraints.
3. Load and scan `.kiro/audit/audit_notes.md` if it exists — this contains architectural decisions, rule changes, and cross-track notes from the most recent audit that may directly affect this feature's design. Pay particular attention to the "Notes for future tracks" and "Steering files modified" sections, which record changes to rules and project structure that post-date the original steering file text.
4. Load and scan `.kiro/docs/review_backlog.md` if it exists — this contains open T2/T3 follow-up items from prior features and audits. Check whether any open item is directly relevant to this feature (e.g. a shared utility that should be consolidated before this feature adds another copy, or dead code that this feature would otherwise build on). If a relevant T2 item exists, the spec MUST either incorporate its resolution into this feature's task list or explicitly note why it's being deferred further.
5. Identify any technical or risk parameters impacted by the new feature.
6. Flag any ambiguities, contradictions, or missing information.
7. Present conflicts to the user for resolution BEFORE proceeding.

**Gate**: User must confirm requirements are complete and conflict-free.

### Phase 2: Design Verification

**Actions**:
1. Map the feature to strict OOP principles (BaseStrategy inheritance, AbstractStrategyEvaluator pattern).
2. Define all Pydantic schemas for data validation boundaries.
3. Verify janus queue thread boundary compliance (inbound via janus, outbound direct).
4. Confirm database schema compatibility with existing tables.
5. Verify the design does not introduce circular dependencies.

**Gate**: User must confirm design is architecturally sound.

### Phase 3: Task Generation & Ordering

**Actions**:
1. Decompose the design into atomic, independently testable tasks.
2. Order tasks by dependency chain (no task references an unbuilt dependency).
3. Assign testing criteria to every task.
4. Map every task to its originating requirement.

**Gate**: User must confirm task list is complete and correctly ordered.

### The Execution Gate — Absolute Blocking Rule

**The AI coding agents are strictly BLOCKED from executing code tasks, modifying source files, or running tests until the user explicitly approves the specification tree.**

Approval signals:
- User clicks "Execute Task" in the Kiro panel
- User types "LGTM" (Looks Good To Me)
- User provides explicit written confirmation

**Prohibited actions before approval**:
- Writing any `.py` file in `src/`
- Modifying any existing source code
- Running any test commands
- Creating any database tables
- Installing any dependencies

---

## 5. Multi-Timeframe (MTF), Risk & Data Guardrails Imprinting

### Purpose

The spec agent MUST explicitly verify and weave baseline architectural rules into every feature's functional design. These are not optional considerations — they are mandatory compliance checks.

### Timeline & Data Integrity Verification Checklist

The AI MUST confirm each applicable item and document compliance in `design.md`:

| Check | Rule | Source |
|-------|------|--------|
| ☐ Closed Bars Only | Strategies receive ONLY completely closed bars. No partial bar access. | `data_pipeline.md` §10 |
| ☐ 1-Minute Atomic Baseline | Any new interval uses the configurable base bar interval with cascading upward fold. | `data_pipeline.md` §9 |
| ☐ UTC Normalization | All timestamps normalized to UTC at ingestion boundary. | `data_pipeline.md` §5 |
| ☐ Contiguous Index | No gaps in DataFrame index. Placeholder bars generated for zero-volume periods. | `data_pipeline.md` §10 |
| ☐ Parquet Filename Metadata | Historical files use `{symbol}_{barsize}_{start}_{end}.parquet` with auto-rename on append. | `data_pipeline.md` §5 |
| ☐ Cross-Timeframe Verification | Aggregated bars verified against constituent bars on every emission. | `data_pipeline.md` §11 |
| ☐ Staleness Guard | 2× base interval threshold for silent disconnect detection. | `data_pipeline.md` §13 |

### Risk & Execution Safety Verification Checklist

| Check | Rule | Source |
|-------|------|--------|
| ☐ Janus Inbound / Direct Outbound | Inbound broker data via janus queue. Outbound API calls direct from asyncio thread. | `tech_constraints.md` §2 |
| ☐ 3-Policy Order Lifecycle | Orders use configurable TIF: `market_close`, `indefinite`, or `time_bound`. | `execution_live.md` §7 |
| ☐ GTC Bracket Children | Stop-loss and take-profit brackets ALWAYS use `tif="GTC"`. | `execution_live.md` §5 |
| ☐ 10-Gate Risk Matrix | All orders pass through the sequential 10-gate validation flow. | `execution_live.md` §9 |
| ☐ Signal Freshness Windows | Signals rejected if stale relative to bar close time. | `execution_live.md` §4 |
| ☐ No-Fly Zone (Close) | Intraday entries blocked 15:55–16:00 EST. Daily strategies exempt. | `execution_live.md` §4 |
| ☐ Daily Strategy Wake | Daily strategies wake at 15:50 EST, order deadline 15:55 EST. | `data_pipeline.md` §15 |
| ☐ Write-Ahead Order Audit | Order ID persisted to SQLite BEFORE placeOrder() call. | `execution_live.md` §6 |
| ☐ PermId Tracking | All post-submission order references use PermId, not OrderId. | `execution_live.md` §10 |
| ☐ Decimal Money Path | All PnL, drawdown, and capital calculations use `decimal.Decimal`. | `tech_constraints.md` §1 |

### Imprinting Rules

- The AI MUST include the applicable checklist items in `design.md` with explicit pass/fail status.
- The AI MUST NOT mark an item as "N/A" without written justification explaining why the rule does not apply.
- The AI MUST flag any design decision that conflicts with a checklist item as a BLOCKING issue requiring user resolution.
- The AI MUST NOT proceed to `tasks.md` if any checklist item is unresolved.

---

## 5a. External Dependency Testing Strategy — Mock-First Development

### Purpose

Features that interact with external services (TWS/IB Gateway, exchange connections, live market data feeds) MUST be fully developable and testable without a live connection. A live broker connection is a narrow boundary — everything on the project's side of that boundary is testable in isolation. This section ensures specs and tasks are structured to support mock-first development, with live integration testing as a separate, deferred verification layer.

### Test Tier Classification

Every feature that touches an external dependency MUST classify each of its tests into one of three tiers in `design.md`:

| Tier | Scope | Runs In | Marker |
|------|-------|---------|--------|
| **Unit** | All logic on the project's side of the external boundary: event dict construction, queue routing, state machines, classification lookups, rate limiting, order construction, risk gate evaluation. External calls mocked. | Default `pytest` run (no flags) | None (default) |
| **Integration (mocked boundary)** | Multi-component flows where the external service is replaced by a mock/stub that simulates realistic responses: reconnection sequences, fill callback → ledger update chains, error escalation paths. | Default `pytest` run (no flags) | None (default) |
| **Integration (live connection)** | Round-trip verification against a real TWS/IB Gateway instance: TCP handshake, real market data flow, real order submission, TWS restart survival. | Only when `--run-tws` flag is passed or `TWS_HOST` env var is set | `@pytest.mark.requires_tws` |

### Spec & Task Rules

- The AI MUST NOT write any task whose testing criteria require a live TWS connection as the primary verification method. Every task MUST be verifiable via unit or mocked-integration tests that run without any external connection.
- The AI MUST design all classes that interact with external services to accept their connection/client as a constructor-injected dependency (per `contracts.md` §1 DI rules), so tests can inject a mock client without monkey-patching.
- `design.md` MUST include a "Test Boundary Design" subsection specifying: which class/method is the external boundary, what the mock replaces (e.g. "mock `EClient` methods, inject events directly into `janus_queue.sync_q`"), and what response shapes the mock must simulate.
- `tasks.md` MUST NOT block task completion on live connection availability. If a task includes live-connection tests, they MUST be in a separate sub-task marked as deferred (e.g. "Task N.b: Live integration tests — deferred until TWS connection available, marked `@pytest.mark.requires_tws`").
- The AI MUST configure `conftest.py` to skip `requires_tws`-marked tests by default, enabling them only when `--run-tws` is passed or `TWS_HOST` is set in the environment. This configuration should be added once (in the first Phase 4 feature's tasks) and reused by all subsequent features.
- Live integration tests MUST go in `tests/integration/` (not `tests/unit/`), further separated by feature area (e.g. `tests/integration/gateway/`, `tests/integration/execution/`).

### What MUST be mocked vs. what needs a live connection

| Testable with mocks (develop now) | Needs live connection (test later) |
|---|---|
| EWrapper callback methods (call directly, assert dict pushed to janus) | Actual TCP connection establishment + `serverVersion()` |
| Janus bridge routing (push to sync_q, assert on async_q) | Real market data flowing through full pipeline |
| Reconnection state machine (mock connect success/failure) | Real order submission → fill callback round-trip |
| Rate limiter token bucket (pure algorithm) | TWS daily restart survival (23:45 ET) |
| Risk gate evaluation (supply input dicts + config) | Real exchange error codes vs. simulated ones |
| Order/bracket construction (assert ibapi Order fields) | |
| Error classification (supply error code, assert category) | |
| Order ID / Request ID dispensers (counter + persistence) | |
| Kill switch state machine (trigger → flag → propagation) | |
| Virtual ledger updates (supply fill events, assert state) | |

### Existing Pattern Reference

Phase 2's `ResearchClient` already follows this pattern: unit tests mock ibapi's `EClient` methods and inject synthetic callback data, with live TWS testing done separately. Phase 4+ features MUST follow the same approach, not introduce a different testing strategy.

### Live Test Verification Loop

When a live TWS connection becomes available and `requires_tws` tests are run for the first time, failures are expected — these tests were written against documented ibapi behavior and mock assumptions, not validated against a real broker. When this happens:

1. Run the live integration tests: `pytest tests/integration/ --run-tws` (or set `TWS_HOST` env var).
2. Capture the full test output (pass/fail/error per test, with tracebacks for failures).
3. Bring the results to a Kiro session — the agent will diagnose each failure, determine whether it's a test assumption error (fix the test) or a real code bug (fix the code), and apply corrections.
4. This is normal and expected, not a sign that the original development was flawed. The mock-first approach lets you build and verify all project-side logic without a connection; the live verification pass catches the narrow set of assumptions that only a real broker can validate (exact callback timing, field values TWS actually sends, connection edge cases).

---

## 6. Anti-Overengineering Compliance Check

### Purpose

Every feature spec MUST include an explicit Anti-Overengineering Compliance section in `design.md`. This prevents premature scaling abstractions, unnecessary complexity, and architectural bloat.

### Compliance Declaration Template

```markdown
## Anti-Overengineering Compliance

### Scope Confirmation
- Initial target scope: 10 instruments (architecture MUST NOT preclude scaling to 100+ without structural refactoring)
- Maximum concurrent strategies: 10 (same scalability principle applies)
- Single operator (no multi-tenant)
- Single broker (IBKR only)
- Deployment targets: Windows local host AND headless Linux VPS (Ubuntu/Debian)

### Technology Constraints Verified
- [ ] Native host Python venv (no Docker, no containers)
- [ ] Cross-platform compatible (Windows + Linux VPS). No OS-specific code without `sys.platform` guards.
- [ ] All paths use `pathlib.Path` (no hardcoded OS-specific strings)
- [ ] SQLite for all persistence (no PostgreSQL, no Redis, no external DBs)
- [ ] YAML for configuration (no etcd, no Consul, no config servers)
- [ ] asyncio for concurrency (no Celery, no RabbitMQ, no distributed queues)
- [ ] Single-process architecture (no microservices, no service mesh)
- [ ] Direct Python imports for module communication (no RPC, no gRPC, no REST between internal modules)
- [ ] File-based logging (no ELK stack, no Datadog, no external log aggregation)
- [ ] Telegram for notifications (no PagerDuty, no Opsgenie, no multi-channel orchestration)
- [ ] Headless-capable (no GUI dependencies, no interactive prompts in production)

### Complexity Budget
- [ ] No abstract factory patterns unless 3+ concrete implementations exist TODAY
- [ ] No plugin discovery mechanisms unless 3+ plugins exist TODAY
- [ ] No generic middleware chains — explicit, named function calls only
- [ ] No event bus abstractions — direct asyncio.Queue fan-out only
- [ ] No ORM layers — raw SQLite with explicit SQL statements
- [ ] No multi-broker abstractions — ibapi is the sole broker interface
```

### Anti-Overengineering Rules

- The AI MUST include this compliance section in every `design.md` file.
- The AI MUST check every box explicitly. Unchecked boxes are blocking issues.
- The AI MUST NOT introduce abstractions that serve hypothetical future requirements. Build for TODAY's scope while ensuring the architecture does not preclude future scaling.
- The AI MUST NOT add dependencies beyond those listed in `product.md` without explicit user approval.
- The AI MUST prefer explicit, readable code over clever abstractions. A 50-line explicit function is preferred over a 10-line generic framework that requires 200 lines of supporting infrastructure.
- The AI MUST NOT create interfaces with only one implementation. Interfaces are justified only when 2+ concrete implementations exist in the current codebase.
- The sole exception to the single-implementation rule is `AbstractStrategyEvaluator` (polymorphic evaluation metrics) and `BaseStrategy` (strategy implementations) — these are architecturally mandated for extensibility.

---

## 7. Backtesting Pipeline — Canonical Data Flow & Architectural Decisions

### Purpose

The spec agent MUST understand and enforce the end-to-end backtesting pipeline data flow when specifying any feature that touches strategy screening, parameter optimization, portfolio simulation, or live drift monitoring.

### Canonical Pipeline Data Flow

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                    BACKTESTING PIPELINE — DATA FLOW                          │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  ┌──────────────────┐                                                       │
│  │ Parquet Store    │  Single file per symbol per bar size                  │
│  │ (data/historical)│  {symbol}_{barsize}_{start}_{end}.parquet             │
│  └────────┬─────────┘                                                       │
│           │                                                                 │
│           ├──────────────────────────────┐                                  │
│           │                              │                                  │
│           ▼                              ▼                                  │
│  ┌──────────────────┐          ┌──────────────────────┐                    │
│  │ VectorbtAdapter  │          │ Zipline Bundle Ingest │                    │
│  │ (vectorbt_       │          │ (zipline_bundle_      │                    │
│  │  screener.py)    │          │  ingest.py)           │                    │
│  │                  │          │                       │                    │
│  │ • Grid search    │          │ • Parquet → .bcolz    │                    │
│  │ • IS/OOS split   │          │ • Single source of    │                    │
│  │ • Top params     │          │   truth for pricing   │                    │
│  └────────┬─────────┘          └───────────┬───────────┘                    │
│           │                                │                                │
│           ▼                                ▼                                │
│  ┌──────────────────┐          ┌──────────────────────┐                    │
│  │ optimized_params │          │ Zipline Portfolio     │                    │
│  │ .json            │─────────▶│ Engine                │                    │
│  │ (interim handoff)│          │ (zipline_portfolio_   │                    │
│  └──────────────────┘          │  engine.py)           │                    │
│                                │                       │                    │
│                                │ • Multi-strategy sim  │                    │
│                                │ • Shared capital pool │                    │
│                                │ • Realistic fills     │                    │
│                                └───────────┬───────────┘                    │
│                                            │                                │
│                                            ▼                                │
│                                ┌──────────────────────┐                    │
│                                │ Strategy Registry DB  │                    │
│                                │ (research/strategy_   │                    │
│                                │  registry.sqlite)     │                    │
│                                │                       │                    │
│                                │ • Baseline metrics    │                    │
│                                │ • OOS performance     │                    │
│                                │ • Source hash         │                    │
│                                └───────────┬───────────┘                    │
│                                            │                                │
│                                            │ (Live activation)              │
│                                            ▼                                │
│                                ┌──────────────────────┐                    │
│                                │ Live Drift Monitor    │                    │
│                                │ (src/execution/      │                    │
│                                │  drift.py)           │                    │
│                                │                       │                    │
│                                │ • Rolling 30-day      │                    │
│                                │ • Cumulative since    │                    │
│                                │   inception           │                    │
│                                │ • σ escalation:       │                    │
│                                │   1.5→warn            │                    │
│                                │   2.0→pause           │                    │
│                                │   3.0→flatten         │                    │
│                                └──────────────────────┘                    │
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
```

### Pre-Decided Architectural Decisions

The following decisions are LOCKED and MUST be respected by all specs touching this pipeline:

| Decision | Rule | Rationale |
|----------|------|-----------|
| **No Docker** | Zipline-reloaded and vectorbt run natively in host Python venv | Anti-overengineering; lean initial scope |
| **Python version** | MUST use a Python version compatible with Zipline-reloaded (verify before spec) | `spec_phase_issues.md` #10 |
| **JSON parameter handoff** | `optimized_params.json` is the INTERIM mechanism for passing optimal parameters from Vectorbt → Zipline | Migrates to Strategy Registry SQLite DB in a future spec |
| **Single Parquet source** | Both Vectorbt and Zipline bundle ingest read from the SAME Parquet files | Single source of truth; no data duplication |
| **Drift monitor is live-side** | `performance_monitor` functionality lives in `src/execution/drift.py` — NOT a separate research tool | Operator sees live-vs-backtest comparison in real-time on dashboard |
| **Registry DB is the baseline source** | Drift monitor queries OOS metrics from Strategy Registry DB programmatically on strategy activation | No manual baseline entry; automated retrieval per DR-02 |

### File Location Map (Locked)

| File | Location | Entry Point |
|------|----------|-------------|
| `vectorbt_screener.py` | `src/backtest/vectorbt_screener.py` | `research.py` |
| `zipline_bundle_ingest.py` | `src/backtest/zipline_bundle_ingest.py` | `research.py` |
| `zipline_portfolio_engine.py` | `src/backtest/zipline_portfolio_engine.py` | `research.py` |
| `portfolio_simulator.py` | `src/backtest/portfolio_simulator.py` | `research.py` |
| `monte_carlo.py` | `src/backtest/monte_carlo.py` | `research.py` |
| `walk_forward.py` | `src/backtest/walk_forward.py` | `research.py` |
| `trade_analysis.py` | `src/backtest/trade_analysis.py` | `research.py` |
| `performance_monitor` (drift) | `src/execution/drift.py` | `live.py` |

### Spec Agent Rules for Backtesting Features

- The AI MUST verify Zipline-reloaded compatibility with the project's Python version BEFORE writing any spec that depends on Zipline. If incompatible, the spec MUST propose a vectorbt-only fallback for portfolio simulation.
- The AI MUST treat `optimized_params.json` as an interim solution. The design MUST include a clear migration path to Strategy Registry SQLite DB storage. Do NOT build permanent infrastructure around the JSON file.
- The AI MUST NOT create a separate research-side drift analysis tool. Live drift monitoring (`src/execution/drift.py`) is the single implementation that compares live execution against backtest baselines in real-time.
- The AI MUST ensure the Zipline bundle ingest reads from the SAME Parquet files used by the historical downloader. No separate data pipeline or duplicate storage.
- The AI MUST NOT introduce Docker, containers, or subprocess orchestration for any backtesting component. All execution is native Python imports within the host venv.

---

## 9. Feature Build Order — Mandatory Sequencing

### Purpose

Features MUST be built in dependency order. A feature cannot be specified or implemented until all of its upstream dependencies exist. This section defines the canonical build sequence.

### Phase 1 — Foundation (No external dependencies)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 1.1 | **Core Configuration & Logging** | `src/core/config.py`, `src/core/logging.py`, `src/core/errors.py`, `src/core/precision.py` | Nothing (first) |
| 1.2 | **BaseStrategy Interface & Validation Gate** | `src/strategy/base.py`, `src/strategy/validation_gate.py`, `src/core/types.py` | 1.1 |
| 1.3 | **Technical Indicator Library** | `src/indicators/core.py`, `src/indicators/adapter.py` | 1.1 |

### Phase 2 — Data Layer (Requires foundation)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 2.1 | **Research Connection Client** | Minimal synchronous ibapi connection for `research.py` (connect, request, collect, disconnect). No janus, no async — simple blocking `EClient` usage. | 1.1 |
| 2.2 | **Historical Data Downloader** | `src/data/historical/downloader.py`, `src/data/historical/parquet_store.py`, `src/data/historical/metadata.py` | 1.1, 2.1 |
| 2.3 | **Data Download Standalone** | `research.py` CLI entry point, `src/data/historical/download_service.py`, `src/data/historical/resolver.py`, `src/data/historical/progress.py`, `src/data/historical/market_hours.py`, `src/core/errors.MarketHoursError` | 2.2 |
| 2.4 | **Data Normalization & Gap Detection** | `src/data/historical/normalizer.py`, gap log schema | 2.2, 2.3 |

### Phase 3 — Backtesting Engine (Requires data + strategy interface)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 3.1 | **Vectorbt Screener & Parameter Sweep** | `src/backtest/vectorbt_screener.py`, `VectorbtAdapter`, `optimized_params.json` output | 1.2, 1.3, 2.2, 2.3 |
| 3.2 | **Zipline Bundle Ingest** | `src/backtest/zipline_bundle_ingest.py` | 2.2 |
| 3.3 | **Zipline Portfolio Engine** | `src/backtest/zipline_portfolio_engine.py`, `ZiplineAdapter`, Strategy Registry DB | 1.2, 3.1, 3.2 |
| 3.3b | **Structured IS/OOS Metrics Migration** | Migrate `metrics_json` from flat to structured `{"is_metrics": {...}, "oos_metrics": {...}}` format. Modifies writer (`zipline_portfolio_engine.py`), 3 readers (`evaluation.py`, `stress_test.py`, `pipeline.py`), and 9 test files. Correctness fix: enables SharpeRatioEvaluator overfitting detection. | 3.3, 3.4, 3.6, 3.8 |
| 3.4 | **Evaluation Pipeline & Discard Engine** | `AbstractStrategyEvaluator`, `SharpeRatioEvaluator`, `MaxDrawdownEvaluator`, `.failed_strategies/` archival | 3.1, 3.3 |
| 3.5 | **Backtest Reporting** | `src/backtest/reporting.py`, Markdown report generation | 3.3, 3.4 |
| 3.5b | **Parameter Sensitivity Analysis** | `src/backtest/sensitivity.py`, `SensitivityAnalyzer`, heatmap generation, stability scoring, cliff-edge detection, CLI `research.py sensitivity` | 3.1 |
| 3.6 | **Cross-Dataset Strategy Stress Testing** | `src/backtest/stress_test.py`, `StressTestRunner`, `stress_test_results` table, CLI `research.py stress-test` | 3.4, 3.1 |
| 3.7 | **Ad-Hoc Strategy Builder & Single-Pass Backtest** | `src/backtest/adhoc_builder.py`, `AdhocBacktestRunner`, YAML-based declarative strategy composition, CLI `research.py backtest`, optional strategy file generation for sweep promotion | 1.3, 3.1, 2.2 |
| 3.8 | **Research Pipeline Orchestrator** | `src/backtest/pipeline.py`, `ResearchPipeline` class, `PipelineResult` model, `pipeline_runs` table, CLI `research.py pipeline`, agent-compatible programmatic API for autonomous sweep→zipline→evaluate chaining | 3.1, 3.3, 3.4 |
| 3.9 | **Correlation & Portfolio Fit Analysis** | `src/backtest/correlation.py`, `CorrelationAnalyzer`, benchmark correlation, strategy-to-strategy correlation, redundancy detection, replacement suggestions, CLI `research.py correlation` | 3.1, 3.3b, 3.6, 2.2 |

### Phase 4 — Live Gateway & Execution (Requires foundation + strategy interface)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 4.1 | **TWS Gateway & Janus Bridge** | `src/gateway/gateway.py`, `EWrapper` overrides, janus queue, reconnection logic | 1.1 |
| 4.2 | **Order ID Dispenser & Rate Limiter** | `src/gateway/order_ids.py`, `src/gateway/rate_limiter.py` | 4.1 |
| 4.3 | **Live Market Data Feed & Bar Aggregator** | `src/data/live/feed_manager.py`, `BarAccumulator`, MTF aggregation | 4.1, 1.3 |
| 4.4 | **Execution Manager & Risk Gate** | `src/execution/execution.py`, `src/execution/risk.py`, 10-gate validation, bracket enforcement | 4.1, 4.2, 1.2 |
| 4.5 | **Virtual Ledger & State Persistence** | `src/execution/state.py`, `strategy_positions` table, `strategy_trades` table | 4.4 |
| 4.6 | **Boot Reconciliation** | Position + order reconciliation (SR-01, SR-02), PermId mapping, `session_state` dirty-flag schema (consumed by Feature 2.3 download safety gate and crash detection via `logs/incidents/`) | 4.1, 4.5 |

### Phase 5 — Live Strategy Execution (Requires gateway + execution + data)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 5.1 | **Strategy Dispatcher & Computation Budget** | Engine dispatch hooks (`on_bar`), `ComputationBudgetEnforcer`, strategy isolation | 1.2, 4.3, 4.4 |
| 5.2 | **Capital Allocation & Weight Binding** | `src/execution/capital.py`, weight validation, available capital calculation | 4.4, 4.5 |
| 5.3 | **Live Drift Monitor** | `src/execution/drift.py`, dual-window evaluation, σ escalation, Registry DB baseline retrieval | 4.5, 3.3 |
| 5.4 | **Kill Switch & Circuit Breakers** | Kill switch (pipe + lockfile), daily drawdown breaker, gap scenario handling | 4.1, 4.4, 4.5 |
| 5.5 | **Graceful Shutdown** | `src/execution/shutdown.py`, pause/full modes, state snapshot | 4.5, 5.4 |

### Phase 6 — Operator Interface (Requires live execution + Phase 9 enhancements)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 6.1 | **Telegram Notification Service** | `src/notifications/telegram.py`, `src/notifications/dispatcher.py`, rate limiting | 1.1 |
| 6.2 | **FastAPI + HTMX Dashboard** | `src/dashboard/app.py`, routes, templates, SSE push — includes Dashboard Download Panel (route interface defined in Feature 2.3 design). Framework: FastAPI + HTMX for app structure, Plotly.js for research/analysis charts, TradingView Lightweight Charts for live price panel. | 4.5, 5.1, 5.3, 2.3, 9.* |
| 6.2a | **Signal Visualisation & Trade Plots** | Chart markers for signal triggers (entry/exit, color-coded by strategy), strategy select/deselect overlays, order placement status per signal with rejection reason links, equity curves, profit distribution, cumulative P&L. Research charts via Plotly.js, live monitoring via Lightweight Charts. | 6.2, 9.2, 9.5 |
| 6.2b | **Backtest Assumptions Configuration Page** | Per-strategy research config UI: execution timing (close vs next open), transaction cost model, slippage, fill model. Strategy-specific, stored in strategy registry. Accessible from research section of dashboard. | 6.2, 9.8 |
| 6.2c | **DB Content Viewer** | Browse strategy_registry.sqlite, live_state.sqlite, audit.sqlite. Table viewer with filtering, sorting, search. Quick views for recent orders, fills, signals, drift evaluations. Read-only — no write access from UI. | 6.2 |
| 6.2d | **Signal-to-Execution Tracker** | Track signal trigger timestamps independent of order submission. Compare theoretical vs actual execution (leverages `src/execution/theoretical_monitor.py`). Signal → order → fill pipeline visualisation with timing and rejection reasons. Fill quality metrics panel (slippage, timing gap). | 6.2, 8.4 |
| 6.2e | **DB Maintenance & Retention Policy** | Retention policies per table: permanent (fills, audit events, incidents), configurable retention (tick debug logs, old gap records). CLI command and/or scheduled task for cleanup. Dashboard shows DB size and last cleanup timestamp. | 6.2 |

### Phase 7 — AI Generation (Optional, lower priority)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 7.1 | **AI Strategy Generation & Refinement** | LLM client, prompt builder, iterative refinement loop | 1.2, 3.4 |

### Phase 8 — Universe/Factor Strategy Support (Requires backtest + live execution)

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 8.1 | **BaseUniverseStrategy Interface & Universe Backtest Adapter** | `src/strategy/base_universe.py`, `PortfolioTarget` model, `UniverseBacktestAdapter`, registry integration for universe strategies | 1.2, 3.3, 2.2 |
| 8.2 | **Universe Live Execution Path** | Scheduled-wake rebalance dispatcher, delta computation engine, batch order submission (no brackets), EOD data refresh trigger | 4.4, 4.5, 5.1 |
| 8.3 | **Portfolio-Level Risk Policy** | Weight-limit risk gate, sector concentration caps, rebalance constraint enforcement, bracket exemption policy | 4.4, 8.2 |
| 8.4 | **Theoretical Performance Monitor** | `src/execution/theoretical_monitor.py`, `rebalance_cycles` table, system-wide target-vs-actual PnL tracking, CLI `execution-report` subcommand, slippage measurement (bps) | 8.2, 4.4, 5.1 |

### Phase 9 — Pre-Dashboard Enhancements (Build BEFORE Phase 6)

All Phase 9 features must be built before Phase 6 so the dashboard can be designed with full knowledge of the capabilities it needs to display. Phase 9 has two sub-groups: execution enhancements and RealTest-inspired research enhancements.

#### Phase 9A — Execution Enhancements

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 9.1 | **Dry Run Mode** | New `trading_mode` value: `"dry_run"` alongside `"live"` and `"paper"`. Full signal generation pipeline runs with live data. Orders constructed, logged, and passed through risk gates but never transmitted to IBKR. Dashboard shows "DRY RUN" banner. Blotter shows signals as `DRY_RUN_SIGNAL`. | 4.4, 5.1 |
| 9.2 | **Manual Position Close Detection** | Monitor `reqPositions()` periodically during live operation. Detect when a position is closed externally (via TWS or IBKR mobile). Update virtual ledger. Do NOT re-open the position even if the signal is still valid. Log at WARNING, alert via dashboard + Telegram. Strategy sees position change via virtual ledger on next cycle. | 4.5, 4.6 |

#### Phase 9B — RealTest-Inspired Research & Analysis Enhancements

These features are inspired by the capabilities of [RealTest](https://mhptrading.com/docs/topics/idh-topic10.htm) backtesting software. The goal is to implement equivalent functionality within the existing Python architecture, with a config-driven UI approach (no scripting) so users configure strategies through dashboard inputs and toggles. Source: systematic documentation-based feature extraction from RealTest's public user guide.

**Mandatory Pre-Spec Investigation**: Before drafting `requirements.md` for ANY Phase 9B feature, the spec agent MUST first investigate the corresponding RealTest documentation at [mhptrading.com/docs](https://mhptrading.com/docs/topics/idh-topic10.htm) to understand how RealTest implements the equivalent capability. The goal is **faithful replication, not approximation** — the agent must reverse-engineer RealTest's behaviour from its documentation as thoroughly as possible, following REA (Reverse Engineering Anything) principles: extract evidence from the source material, document what is known vs unknown, and never invent behaviour that the documentation describes.

Specifically, the agent MUST:
1. Use web search and fetch tools to crawl ALL relevant RealTest documentation pages for the feature being specified — user guide sections, scripting language reference entries, backtest engine details, and any related pages.
2. Extract: configuration options and their defaults, algorithmic behaviour, input/output formats, edge case handling, and relationships to other RealTest features.
3. Present findings to the user as a structured summary BEFORE drafting requirements, clearly separating what the documentation confirms from what remains ambiguous or undocumented.
4. Ask the user to resolve ambiguities or confirm assumptions before proceeding.
5. Draft requirements that faithfully replicate RealTest's documented behaviour, adapted to the project's Python architecture and config-driven UI approach (no scripting). Deviations from RealTest's behaviour must be explicitly flagged and justified.

The agent MUST NOT guess, approximate, or invent feature behaviour when the reference implementation's documentation can be consulted. Exhausting the documentation comes first; design decisions come after. You may consult other trusted sources if the RealTest documentation is vague or does not disclose explicit details.

| Order | Feature Spec | Key Deliverables | Depends On |
|-------|-------------|------------------|------------|
| 9.3 | **Monte Carlo Simulation** | `src/backtest/monte_carlo.py`. Reshuffle trade sequences from backtest results (N=1000+ iterations). Generate probability distributions: equity curves, max drawdown, risk of ruin. Output confidence intervals (5th/25th/50th/75th/95th percentile). Plot types: MC Equity curves, MC Drawdown distribution. CLI `research.py monte-carlo`. Integrates into `reporting.py` and dashboard. | 3.4, 3.1 |
| 9.4 | **Walk-Forward Analysis (BT-08)** | `src/backtest/walk_forward.py`. Rolling optimise-on-window → test-on-next-window cycle. Anchored and rolling modes. Validate parameter stability across windows. Output: per-window optimal params, OOS performance, degradation metrics. CLI `research.py walk-forward`. Ties into sensitivity analysis for robustness confirmation. | 3.1, 3.5b |
| 9.5 | **MAE/MFE Trade Analysis** | `src/backtest/trade_analysis.py`. For each historical trade: compute Maximum Adverse Excursion (worst drawdown during trade) and Maximum Favorable Excursion (best unrealised profit during trade). Scatter plots for stop-loss and take-profit calibration. Distribution plots. CLI `research.py trade-analysis`. Integrates into `reporting.py` and dashboard. | 3.4, 3.1 |
| 9.6 | **Entry Priority & Ranking System** | Ranking engine for capital-constrained signal selection. When more signals fire than available capital supports, rank entries by configurable scoring formula (momentum, composite strength, volatility-adjusted return, custom). Built into execution layer as pre-submission priority queue. Applies to both the new Portfolio Simulator (9.7) and live execution (modifies risk gate pipeline). CLI configuration via strategy parameters. | 3.1, 4.4 |
| 9.7 | **RealTest-Style Portfolio Simulator** | `src/backtest/portfolio_simulator.py`. Single-pass, bar-by-bar, portfolio-level simulation engine. Reads directly from Parquet. Key differentiators vs existing engines: (a) cross-symbol ranking at each bar for signal prioritisation, (b) integrated position sizing at setup time, (c) configurable fill models (next-open, same-bar close, limit), (d) portfolio-level capital constraints during simulation, (e) trade-by-trade output for downstream analysis (Monte Carlo, MAE/MFE). Additive — does NOT replace vectorbt or Zipline. Designed for config-driven strategies (dashboard UI configuration, no Python class required). CLI `research.py simulate`. | 3.1, 9.6, 2.2 |
| 9.8 | **User-Sourced Data Import** | CLI `research.py ingest --file data.csv --symbol AAPL --bar-size "1 day"`. Dashboard upload page (Phase 6). Validation: check required columns (timestamp, OHLCV), validate dtypes, normalise to UTC, ensure no gaps, convert to canonical Parquet format identical to IBKR-downloaded data. Metadata entry in `metadata.sqlite`. Output indistinguishable from IBKR data when used downstream. | 2.2, 2.4 |
| 9.9 | **Execution Timing Choice (Research Only)** | Per-strategy backtest configuration: execute at bar close vs next bar open. Research pipeline only — live execution always uses next-open for inter-day strategies. Config stored in backtest assumptions alongside strategy in registry. Modifies `portfolio_simulator.py` and `zipline_portfolio_engine.py` fill logic. | 3.3, 9.7 |

#### Phase 9 Architectural Decisions (Locked)

| Decision | Rule | Rationale |
|----------|------|-----------|
| **All Phase 9B features are additive** | Every Phase 9B feature is a NEW capability that coexists with existing modules. No Phase 9B feature replaces, modifies the default behaviour of, or removes any existing research pipeline component (vectorbt_screener, zipline_portfolio_engine, parameter_sweep, evaluation, sensitivity, stress_test, correlation, pipeline, reporting, adhoc_builder). Existing workflows must continue to function identically. Phase 9B features may integrate with existing modules (e.g., Monte Carlo consumes backtest trade output, walk-forward calls parameter_sweep internally) but must not alter their existing interfaces or behaviour. | Avoid regression risk; the existing pipeline is tested and working. Users choose which tools to use. |
| **Additive simulation engine** | The Portfolio Simulator (9.7) is a NEW module that coexists with vectorbt and Zipline. It does NOT replace either. Users choose which engine to use. | Each engine has distinct strengths: vectorbt for fast screening, Zipline for event-driven simulation, Portfolio Simulator for ranking-based bar-by-bar simulation |
| **Config-driven strategies** | The Portfolio Simulator accepts strategy rules as configuration objects (not Python classes). This enables dashboard-based strategy configuration without coding. | Removes scripting barrier; enables UI-first strategy design |
| **Portable strategy configs (deferred)** | Strategy configuration files will be designed to be exportable/importable so users can share configs with LLMs or replicate strategies in external tools (e.g. RealTest). Implementation deferred. | Future interoperability |
| **Single Parquet source** | The Portfolio Simulator reads from the SAME Parquet files as vectorbt and Zipline. No separate data pipeline. | Consistent with §7 Pre-Decided Architectural Decisions |
| **Documentation-based feature extraction** | RealTest features are derived from public documentation at mhptrading.com/docs, not binary reverse engineering. | Legal clarity; documentation provides the right abstraction level for Python reimplementation |

### Build Order Rules

- The AI MUST NOT specify a feature whose dependencies have not been built yet.
- The AI MUST check this build order at the start of every spec session and confirm the prerequisite features are complete.
- Features within the same phase (e.g., 4.1 and 6.1) MAY be specified in parallel if their dependencies are met independently.
- The user MAY override this order for specific business reasons, but must acknowledge the dependency risk.
- The AI MUST ensure all features support dual-process deployment (live + paper running simultaneously with isolated state). Config paths, state DBs, lockfiles, and audit logs MUST be parameterized — never hardcoded to a single instance.

---

## 9a. Forward-Compatibility Check Against the Build Order

For every feature being specified, the AI MUST check the §9 Feature Build Order table for which LATER phase/feature entries list the current feature as a dependency, and confirm the design as written will actually satisfy what those later entries need — not just what the current feature's own requirements ask for today. This is a compliance check, not speculative scope creep: §9 already states the dependency relationship; this step verifies the current design honors it.

- The AI MUST list, in `design.md`, every later Build Order entry that depends on the current feature, and for each one state briefly how the current design accommodates it (or flag a gap if it doesn't).
- This does NOT authorize adding functionality the later feature will need — only ensuring the current feature's interfaces/schemas don't foreclose it. Building the later feature's functionality now, before its own spec session, is scope creep and remains prohibited.
- If satisfying a later dependency would require a more complex design than the current feature's own requirements justify, the AI MUST flag the tension explicitly to the user rather than silently over-building (this is a genuine tradeoff between §6 Anti-Overengineering and forward-compatibility, and the user decides it, not the AI).

## 9b. Steering Rule Friction Logging (Continuous, Non-Deviating)

The AI MUST NOT disregard, work around, or reinterpret any steering rule during spec generation, design, or task execution — every rule remains binding for the current session regardless of how questionable it may seem in the moment. Rule change is handled exclusively through the dedicated periodic review (`.kiro/prompts/audit_steering_rules.md`), gated by explicit user approval, never inline during feature work.

However, if while working the AI notices a rule that is ambiguous, contradicts another steering rule, appears stale relative to how the project actually works now, or seems overly restrictive for no clear safety/correctness reason, it MUST:

1. Continue complying with the rule exactly as written for the current session — no exceptions.
2. Append an entry to `.kiro/docs/steering_friction_log.md` using the template already defined in that file, capturing the rule, the friction observed, and the context.
3. Briefly mention to the user in the session that a friction entry was logged, so it isn't only discoverable by opening the file later.

This is a low-cost, continuous capture mechanism — it must never block or slow down the current spec/design/task work, and it must never be treated as a backdoor for skipping a rule "just this once."

## 10. Summary of Absolute Prohibitions for Spec Agents

| Prohibition | Phase | Consequence |
|-------------|-------|-------------|
| Starting requirements without Steering Documentation Map | Phase 1 | Spec rejected; restart required |
| Ignoring `spec_phase_issues.md` cross-reference | Phase 1 | Spec rejected; issues must be evaluated |
| Designing without Integration Matrix | Phase 2 | Design rejected; silo risk unacceptable |
| Skipping any of the three spec files | All phases | Process violation; all three files mandatory |
| Executing code before user approval | Phase 3→Execution | Strictly blocked; approval gate is absolute |
| Marking checklist items "N/A" without justification | Phase 2 | Design rejected; all items must be resolved |
| Introducing Docker, external DBs, or distributed systems | Phase 2 | Anti-overengineering violation; design rejected |
| Creating interfaces with single implementation | Phase 2 | Complexity violation (except BaseStrategy/AbstractStrategyEvaluator) |
| Generating tasks without requirement traceability | Phase 3 | Tasks rejected; every task must trace to a requirement |
| Operating without explicit steering file routing | All phases | Spec loop forbidden without document context |
| Populating the Integration Matrix from memory/intent instead of reading real producer/consumer code | Phase 2 | Design rejected; matrix must reflect actual current code |
| Disregarding, working around, or silently reinterpreting a steering rule instead of logging friction and complying | All phases | Absolute violation; friction is logged, never acted on unilaterally |
| Skipping the §9a forward-compatibility check against the Build Order table | Phase 2 | Design rejected; later-phase impact must be checked and documented |
| Skipping the audit_notes.md / review_backlog.md cross-reference in Phase 1 | Phase 1 | Requirements rejected; audit decisions and open backlog items must be evaluated |
