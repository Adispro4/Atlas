# IBKR Systematic Trading Platform — Interview Revision Sheet

**Prepared for:** Man Group AHL Equities Technology final-round interview
**CV bullet:** Architecting a Python backtesting and live-trading platform integrating Vectorbt/Zipline analytics, IBKR execution, and a validated data layer, covering the full signal-to-deployment lifecycle.

---

## 1. One-Line Summary

A Python platform that unifies strategy research, backtesting, and live execution against Interactive Brokers under one codebase, with enforced module boundaries and a 10-stage risk model covering the full signal-to-order lifecycle.

---

## 2. Two-Minute Spoken Overview

I am building a systematic trading platform in Python that connects to Interactive Brokers. The goal is a single framework that covers the full lifecycle: downloading historical data, running parameter optimisation and backtests, and deploying strategies to live execution with real-time risk management — all in one codebase, so I do not have to stitch together multiple third-party tools.

The system has two entry points. A research CLI handles data ingestion from IBKR, parameter sweeps using Vectorbt for fast vectorised screening, portfolio-level simulation through Zipline, and an evaluation pipeline that automatically discards strategies showing signs of overfitting. The live process runs an async gateway to IBKR's API, with a janus queue bridging their synchronous callback model into Python's asyncio event loop, a 10-gate sequential risk check on every order, a kill switch with filesystem lockfiles, and boot reconciliation that verifies positions match the broker on every restart.

I designed the architecture myself — the module structure, the data flow, the risk model, and all the major technical decisions. I used AI coding tools to generate the implementation from formal specifications I wrote for each of the 42 features. I then validated the system against a live IBKR TWS connection and debugged the issues that came up, particularly around the API's threading model and callback behaviour.

There are about 62,000 lines of production code across eight packages, with import boundaries enforced by linting — the gateway cannot import from execution, execution cannot import from backtesting, and so on. The test suite is around 140,000 lines, including property-based tests.

The system has not traded live yet — I am currently building the dashboard and UI layer. I have placed paper orders through IBKR to verify that the order lifecycle works correctly: raising, amending, and cancelling orders. The core infrastructure — data pipeline, backtesting stack, execution engine, risk management, and position monitoring — is complete and tested.

---

## 3. Problem

**Who it is for:** Myself — a solo personal trading project.

**The need:** I wanted a unified framework where a strategy idea can go from historical data download, through parameter optimisation and backtesting, to live deployment with risk controls, without switching between disconnected tools. Existing open-source options either cover research or execution, rarely both, and commercial platforms lock you into their abstractions.

**Constraints:**
- Must work with IBKR's raw API (`ibapi`), which is synchronous, callback-based, and poorly documented. No wrapper libraries like `ib_insync` — I wanted full control over the connection lifecycle.
- Must be safe for real money. That means enforced risk gates, a kill switch, position reconciliation on every restart, and a write-ahead audit trail for every order.
- Must run on both Windows (local development with TWS) and a Linux VPS (headless via IB Gateway).
- Must be flexible enough that I can keep extending it as I find new requirements — not a one-off script.
- Evening-and-weekend time budget over ~15 months.

---

## 4. Approach

### High-Level Architecture

A hybrid composed monolith: single codebase, two independent processes.

- `research.py` — offline CLI for data ingestion, parameter sweeps, backtesting, evaluation, and reporting. Activates the data, backtest, strategy, and indicator packages. Never opens a live connection or submits orders.
- `live.py` — async production process for live strategy execution. Activates the gateway, execution, data-feed, and dashboard packages. Never runs parameter sweeps.

Both share the same strategy implementations directory. A strategy written once is usable in both research and live contexts without duplication.

Eight source packages (`core`, `strategy`, `indicators`, `data`, `gateway`, `execution`, `backtest`, `cli`) with a strict one-way dependency graph enforced at CI by `import-linter`.

### Design Decision 1 — Two-entry-point monolith vs. microservices

| Option | Pros | Cons |
|--------|------|------|
| Microservices (separate research and execution services) | Independent deployment, language flexibility | Overkill for a solo project; strategy code duplication or shared-library overhead; operational complexity |
| Single entry point | Simpler to run | Research imports (Vectorbt, Zipline) bloat the live process; risk of accidental cross-contamination |
| **Two entry points, one codebase (chosen)** | Shared strategy code, single repo, enforced boundaries via linting | Must be disciplined about import rules; still a monolith in terms of deployment |

**Why:** A solo project does not need service boundaries. What it needs is code-level isolation — the backtesting engine must never leak into the live order path and vice versa. `import-linter` enforces this at CI without the operational overhead of separate deployments.

**Trade-off accepted:** No independent deployment or scaling. If this ever needed to run the research pipeline and live engine on different machines, the monolith would need restructuring.

### Design Decision 2 — ibapi thread bridge: janus queue

| Option | Pros | Cons |
|--------|------|------|
| `asyncio.run_coroutine_threadsafe()` | Built-in, no extra dependency | Known Future-handling issues; mixes concerns; error-prone |
| Direct shared `queue.Queue` | Simple | Not natively awaitable from asyncio; requires polling or `run_in_executor` |
| **janus dual-mode queue (chosen)** | Clean unidirectional bridge; `sync_q.put()` from ibapi thread, `await async_q.get()` from asyncio | Extra dependency (janus); one more abstraction layer |
| Separate process with IPC (pipes, sockets) | Full process isolation | Serialisation overhead; more complex deployment for one person |

**Why:** IBKR's `ibapi` library runs callbacks in its own thread (EClient.run). The rest of the system is native asyncio. These two worlds must be bridged safely — no shared mutable state, no calling asyncio primitives from the ibapi thread. janus gives you a queue that has a synchronous put side and an asynchronous get side, which maps exactly onto this problem. Data flows one way: ibapi thread → janus → asyncio dispatcher → per-strategy fan-out queues.

**Trade-off accepted:** janus is a small third-party library (adds a dependency). Outbound calls (placing orders) go the other way by calling ibapi's EClient methods directly from asyncio, which is safe because ibapi uses an internal connection lock. This asymmetry — janus for inbound, direct calls for outbound — is intentional but takes some care to explain to anyone reading the code for the first time.

### Design Decision 3 — Dual backtesting: Vectorbt screening + Zipline portfolio simulation

| Option | Pros | Cons |
|--------|------|------|
| Vectorbt only | Very fast vectorised parameter sweeps; good for screening thousands of parameter combos | No multi-strategy portfolio effects; no realistic event-driven simulation; poor at modelling capital constraints |
| Zipline only | Event-driven, realistic portfolio simulation with capital, slippage, commissions | Too slow for large parameter grids; complex setup (bundle ingest) |
| **Vectorbt for screening, then Zipline for finalists (chosen)** | Fast initial screening, realistic validation for the best candidates | Two engines to maintain; must ensure consistent data format between them; Zipline's dependency chain is fragile |
| Custom engine | Full control | Major build effort; loses community-tested correctness |

**Why:** Different tools for different jobs. Vectorbt can sweep a grid of hundreds of parameter combinations in seconds because it is vectorised (NumPy under the hood). But it does not model multi-strategy capital sharing, partial fills, or realistic order timing. Zipline does, but it is too slow for initial screening. The pipeline uses Vectorbt to narrow the field, then promotes the top candidates into Zipline for validation under realistic conditions.

**Trade-off accepted:** Two engines means maintaining data compatibility between them. The Zipline bundle ingest layer converts Parquet files into Zipline's internal bcolz format. If Zipline's dependency chain breaks (it is not well-maintained), there is a NumPy-only fallback engine for basic portfolio simulation.

### Design Decision 4 — 10-gate sequential risk matrix

| Option | Pros | Cons |
|--------|------|------|
| Single risk check function | Simple | Monolithic, hard to reason about which check failed |
| Parallel checks (run all, collect results) | See all failures at once | Some checks depend on earlier ones (e.g. kill switch should short-circuit everything); harder to enforce ordering |
| **Sequential gates with early exit (chosen)** | First failure rejects immediately; each gate has clear semantics; order is explicit and auditable | Slightly more code; must maintain the ordering carefully |

**Why:** Each gate has different behaviour. Gate 1 (kill switch) rejects everything — it must run first. Gate 5 (position size cap) truncates rather than rejects. Gate 10 (rate limiter) queues rather than rejects. These are not interchangeable. Sequential ordering with early exit makes the logic explicit and the audit trail clear: every rejection is logged with the gate number and reason. This is the kind of safety property where "simple but correct" beats "clever but fragile."

**Trade-off accepted:** Adding or reordering a gate requires updating the sequence. That is deliberate friction — risk gate changes should not be easy to make accidentally.

### Design Decision 5 — Formal specifications with AI code generation

| Option | Pros | Cons |
|--------|------|------|
| Write code directly | Faster for small features; no spec overhead | Hard to maintain consistency across 42 features solo; architecture drifts over time |
| Informal notes + coding | Lightweight | Easy to lose the rationale for decisions; AI tools generate inconsistent code without clear specs |
| **Formal specs (requirements, design, tasks) per feature, with AI code generation (chosen)** | Architectural consistency; clear contract for the AI to implement against; decisions are recorded and reviewable | Heavy process for a solo project; slower per-feature cycle |

**Why:** Working with AI coding tools, I found that the quality of the output depends heavily on the quality of the input. Vague instructions produce vague code. Formal specs with explicit constraints, interface contracts, and requirement trace IDs gave the AI enough context to generate code that matched the architecture. The steering rule documents (10 files covering architecture, contracts, data pipeline, execution, etc.) act as a persistent system prompt that prevents drift across features.

**Trade-off accepted:** This is a heavy process for one person. Each of the 42 features went through a requirements → design → implementation → testing cycle. In hindsight, a lighter process for straightforward features would have saved time.

---

## 5. People and Roles

This is a solo personal project. I am the only contributor.

- **Architecture and design:** I made all structural decisions — the module layout, the dependency graph, the risk model, the data flow, the threading model, the choice of libraries.
- **Specifications:** I wrote the formal specs for each feature (requirements, design, task breakdown), and the steering rule documents that govern the architecture.
- **Code generation:** I used AI coding tools (Kiro) to generate the implementation code from my specifications and design decisions.
- **Review and feedback:** I used Kiro for feedback on design alternatives and code review.
- **Testing and validation:** I ran the test suite and validated the system against a live IBKR TWS connection. When behaviour did not match expectations, I inspected the generated code, identified the bugs, and directed fixes.
- **No other people were involved** — no teammates, no stakeholders, no external reviewers.

---

## 6. How the Goal Was Achieved

**Plan:** A phased build order — foundation first (config, logging, strategy interface), then data layer, then backtesting, then live execution, then operator interface. Each phase builds only on what the previous phase delivered. 42 features in total, each formally specified before implementation.

**Methodology:** Steering rule documents define the architecture, contracts, data pipeline, execution safety, and technical constraints. These act as the project's "constitution" — every feature must comply. This was necessary because with AI generating code, there needs to be a persistent source of truth that prevents architectural drift.

**Obstacles and how they were resolved:**
- **ibapi threading model:** Getting the queue bridge correct was the hardest problem. ibapi's callback model runs in its own thread (EClient.run), and the rest of the system is native asyncio. These two worlds must be bridged without shared mutable state. The alternatives each have specific failure modes:

  - **`asyncio.run_coroutine_threadsafe()`** — the most tempting option because it is built-in. Each ibapi callback would schedule a coroutine on the event loop. The problem is ordering and silent failure. If two callbacks fire in quick succession — say `orderStatus` with PARTIAL_FILL then FILLED for the same order — they are scheduled as two independent coroutines. The event loop can interleave other work between them, so the virtual ledger might process FILLED before PARTIAL_FILL, which is a state machine violation. Worse, if the coroutine raises an exception, it is silently lost unless you explicitly call `future.result()` on the returned Future — but you cannot block the ibapi thread waiting for that result, so in practice exceptions disappear.

  - **Shared mutable state with locks** — the classic approach of protecting shared dictionaries (positions, orders) with `threading.Lock`. The deadlock risk is textbook: if the ibapi thread holds lock A (say, positions) and waits for lock B (orders), while the asyncio thread holds lock B and waits for lock A, both threads freeze permanently. Even without deadlock, locking on every callback adds contention and makes the code fragile — one missed lock acquisition means a race condition that only shows up under load.

  - **`loop.call_soon_threadsafe()`** — safe for simple one-way signals (like setting a flag), but has no backpressure for high-volume data flow. If the event loop falls behind — say a strategy's computation takes longer than expected — scheduled callbacks accumulate without bound and there is no way to signal the ibapi thread to slow down. This is actually why the kill switch is the one exception that uses `call_soon_threadsafe`: for an emergency signal, you explicitly want to bypass backpressure so a full queue cannot prevent the kill switch from firing.

  janus solves all three problems. Data goes through the queue as plain dicts, not coroutine scheduling, so there are no silent exceptions. The queue is FIFO, so ordering is preserved — events arrive on the asyncio side in the same order they were pushed from the ibapi side. And a bounded queue provides natural backpressure: if the asyncio consumer falls behind, the synchronous put blocks the ibapi thread rather than accumulating unboundedly. The solution — janus for inbound, direct EClient calls for outbound — gives a clean unidirectional bridge with no shared mutable state between the two threads.
- **Boot reconciliation edge cases:** Matching virtual ledger positions to IBKR's actual positions on restart has many edge cases: fills that arrived during downtime, partially filled orders, orders cancelled by the broker. Each case needed explicit handling and testing against a live connection.
- **Multi-timeframe bar aggregation:** Building higher-timeframe bars from a single 5-minute feed requires cross-timeframe integrity verification — the aggregated bar must exactly match the deterministic fold of its constituent bars. Getting this right, including handling zero-tick placeholder bars and session boundaries, took careful work.
- **Research pipeline orchestrator:** Chaining the full sweep → Zipline simulation → evaluation → persist flow into a single resumable pipeline was complex. Each stage can fail independently, intermediate results need to be reusable (you can resume from a previous sweep rather than re-running it), and the persistence layer must be insert-only (never overwrite a previous run's results). The orchestrator also needs to handle lazy imports of heavy dependencies (Vectorbt, Zipline) and fall back to the NumPy engine when Zipline is unavailable.
- **Audit and hardening pass:** After the initial feature build, a systematic audit across three tracks (money-path precision, spec compliance, code structure) identified and fixed 60+ issues. This was not a sign of poor initial quality — it was a deliberate hardening phase, the kind of review you do before trusting a system with real money.

---

## 7. Outcome

**What is built and working (verified in codebase):**
- Complete data pipeline: IBKR download → Parquet storage → normalisation → gap detection → Zipline bundle ingest → user data import. Tested with real IBKR data (AAPL 5-minute bars covering two years).
- Full backtesting stack: parameter sweeps, portfolio simulation (Zipline + NumPy fallback), evaluation/discard, sensitivity analysis, stress testing, Monte Carlo, walk-forward, trade analysis, correlation analysis, automated Markdown reports. The pipeline has been exercised during development to validate the code — there are real output artifacts on disk (parameter JSONs, reports, discarded strategies). I have not yet run production-intent backtests to select strategies for live trading.
- Live execution infrastructure: async gateway, 10-gate risk check, execution manager, virtual ledger, state persistence, boot reconciliation, kill switch, circuit breakers, graceful shutdown, strategy dispatcher, capital allocation, drift monitor, position monitoring. Tested against a live IBKR TWS connection, including placing paper orders to verify the order lifecycle (raising, amending, and cancelling orders).
- Universe/factor strategy support: from the BaseUniverseStrategy interface through backtest adapter to live scheduler with rebalance, EOD data refresh, delta orders, and portfolio-level risk.
- 20+ CLI commands for the research workflow.
- Architecture enforcement: 9 import-linter contracts, Ruff banned-API rules, mypy strict mode.

**By the numbers (from the codebase):**
- ~62,000 lines of production code across 103 source files
- ~140,000 lines of test code across 228 test files (including property-based tests via Hypothesis)
- 451 commits over ~15 months (evenings and weekends)
- 42 formally specified features, 10 steering rule documents
- 10 pinned production dependencies

**What is not built:**
- Telegram notification service (protocol defined, not implemented)
- Full HTMX dashboard (only minimal position management endpoints exist)
- AI strategy generation (stub only)
- The system has not traded live. I have verified the order lifecycle with paper orders (raising, amending, cancelling), and I am currently building the dashboard and UI.

---

## 8. Hindsight

**1. Would go end-to-end thinner first, with integration tests against paper trading.** The build order front-loaded the full research pipeline (Phases 1–3) before proving the live execution path works with a real strategy. In hindsight, I would take one simple strategy through the entire lifecycle — data download, one backtest, paper trading on IBKR — before building out the full evaluation suite, and I would write end-to-end integration tests that exercise the full signal-to-order path against a paper trading account early in the project. That would have given an earlier proof that the pieces connect, surfaced integration issues between components that only show up when the full chain runs together, and forced the live execution path to be proven before moving on to the dashboard. The order lifecycle itself has been verified with paper orders (raising, amending, cancelling), but the full automated chain from "strategy generates a signal" to "order lands on the exchange" has not been exercised in a single run.

**2. Some modules grew too large before being decomposed.** The research pipeline orchestrator (pipeline.py) reached 120KB and the execution manager 109KB before they were refactored. Smaller, more focused files from the start would have made debugging and testing easier. The eventual refactoring (Track C audit) decomposed the execution package into five subpackages and split the CLI into six domain modules — that work could have been avoided by being more aggressive about decomposition earlier.

**3. The formal specification process is heavy for straightforward features.** Not every feature needed a full requirements → design → tasks cycle. For well-understood features (like adding a new indicator or a simple CLI command), a lighter process would have been more time-efficient. The heavy process paid off for complex features (risk gate, reconciliation, pipeline orchestrator) but was overhead for simpler ones.

---

## 9. Technical Depth in Reserve

Keep these short and ready for follow-ups:

- **Data sizes:** AAPL 5-minute bars covering two years (1.07 MB Parquet). Zipline bundle ingested. Strategy registry SQLite at 110 KB. This is small — the system is designed but not yet exercised at scale.
- **Performance:** Strategy computation budget is 100ms per signal (configurable per timeframe, 50ms for 1-min bars up to 2s for daily). Enforced via `asyncio.wait_for()`. Rate limiter: 50 messages/second to IBKR (token bucket). Historical download pacing: 11-second minimum between requests.
- **Testing approach:** Mirrors the source tree structure. Property-based tests (Hypothesis) for data integrity invariants. Reference oracle tests for indicators (NumPy implementation tested against pandas-ta). Integration tests guarded by markers (`requires_tws`) for live IBKR connection tests. Four validation tiers for strategies (smoke, signal, determinism, performance).
- **Failure modes (designed for):** Kill switch triggers on drawdown breach — cancels all orders, flattens positions, writes lockfile, exits. Boot reconciliation halts on position discrepancy. Strategy isolation on consecutive failures (3 strikes → disabled, never crashes the process). Reconnection with exponential backoff and gap-fill. Write-ahead order audit so a crash between audit and transmission burns an ID safely rather than leaving an orphan order on the exchange.
- **Security:** Dashboard bound to 127.0.0.1 only. Secrets in environment variables via python-dotenv. AST inspection of AI-generated strategies for banned imports (subprocess, socket, eval, exec). Pydantic validation at every trust boundary.
- **Deployment:** Not deployed to production yet. Designed for Windows (local TWS) and Linux VPS (headless IB Gateway). Platform-conditional kill switch IPC (named pipe on Windows, Unix domain socket on Linux, filesystem lockfile as fallback on both).

---

## 10. Likely Technical Interview Questions

**Q1: Walk me through the data flow from an IBKR market tick to a strategy seeing a completed bar.**

A live tick comes in through ibapi's `tickPrice` callback, which fires in ibapi's own thread. The callback pushes a structured event dict onto the synchronous side of a janus queue. On the asyncio side, the dispatcher awaits the async side of that queue, identifies the contract, and routes the event to the FeedManager. The FeedManager passes it to a BarAccumulator, which builds OHLCV bars from individual trade prints. The accumulator is aligned to wall-clock boundaries — when the bar period ends, it closes the bar, emits it, and the TimeframeAggregator folds base bars into higher timeframes. The completed bar goes into a per-strategy asyncio queue. The strategy never sees a partial bar, and there is a contiguity assertion on the DatetimeIndex before each signal computation.

**Q2: Why two entry points instead of one?**

Research imports are heavy — Vectorbt pulls in a large NumPy/pandas stack, and Zipline has its own dependency tree. I did not want those in the live process's memory or import path. More importantly, the research path and the live path have different safety properties. Research code is allowed to do things live code must never do — disk-heavy operations, long-running parameter sweeps, subprocess calls. Separating them at the entry-point level, enforced by import-linter contracts, makes it structurally impossible for backtesting code to leak into the order path. They share the strategy implementations directory, so a strategy written once works in both contexts without duplication.

**Q3: How does the 10-gate risk matrix decide its ordering?**

The gates are strictly sequential, and order matters. Gate 1 is the kill switch check — if the kill switch is active, nothing else runs. Gates 2 through 4 check environmental conditions: trading hours, no-fly zones, signal freshness. Gates 5 through 9 check the order itself: position size caps, portfolio concentration, capital reservation, price sanity, bracket attachment. Gate 10 is the rate limiter, which queues rather than rejects. The principle is: cheapest and most decisive checks first, most expensive last. Gate 5 is the only one that truncates (reduces size to the cap), and gate 10 is the only one that queues. Every other gate is a hard reject with an audit log entry.

**Q4: What happens if the system crashes at different points in the order lifecycle?**

There are three scenarios depending on when the crash occurs.

The cleanest case is a crash between writing the audit record and transmitting to IBKR. The order ID is burned — it is recorded in SQLite as PENDING_SUBMIT but never reaches the exchange. On restart, boot reconciliation calls `reqAllOpenOrders()` from IBKR and that order will not be there, so the local record gets marked as dead. No orphan order, just a wasted ID.

The harder case is when the order payload was sent to IBKR but the system crashes before receiving the acknowledgment callback. The order may have reached the exchange — the system does not know. On restart, reconciliation calls `reqAllOpenOrders()` which returns every working order with both OrderId and PermId. The local audit record has the OrderId (allocated before transmission) but no PermId yet (that comes from the first callback). Reconciliation matches by OrderId, discovers the PermId, updates the local record, and re-associates the order with its strategy. If the order already filled during downtime, it will not appear in `reqAllOpenOrders()` because it is no longer working — but the resulting position will show up in the second reconciliation phase, `reqPositions()`. The virtual ledger does not reflect this fill, so there is a position discrepancy. The system halts and alerts (or auto-adopts in paper mode, depending on configuration).

The third scenario is an order that fills after reconciliation has already completed and the system is running normally. At that point the system is connected and receiving callbacks through the janus queue. The fill arrives via IBKR's `orderStatus` callback, flows through janus into the asyncio dispatcher, and reaches the execution manager. The execution manager matches the fill to the order by PermId, updates the virtual ledger — position, average price, realised PnL — and updates the order audit record with fill price and status, all based on the confirmed broker callback. The strategy is notified via `on_fill()`. As a separate safety net, the position monitor polls `reqPositions()` periodically — but this is a position-level check, not an order-level one. `reqPositions()` returns only symbol, quantity, and average cost; it knows nothing about OrderIDs or PermIDs. The monitor simply compares "does the broker say I hold 100 shares of AAPL, and does my virtual ledger total agree?" If they disagree, it flags the discrepancy, but it cannot tell you which order caused it. It is a drift detection mechanism, not an order reconciliation mechanism — the order-level matching by OrderID and PermID only happens through `reqAllOpenOrders()` during boot reconciliation or through the `orderStatus` callbacks during normal operation. The key principle throughout is that the virtual ledger is only ever updated from confirmed broker callbacks, never from submission intent.

**Q5: Why Vectorbt and Zipline rather than just one backtesting engine?**

They solve different problems. Vectorbt is vectorised — it can screen a grid of hundreds of parameter combinations in seconds because it operates on NumPy arrays, not event loops. But it cannot model multi-strategy capital sharing, partial fills, or realistic order timing. Zipline is event-driven and handles all of that, but it is far too slow for large parameter sweeps. The pipeline uses Vectorbt as a fast filter to narrow the field, then promotes the top candidates into Zipline for validation under realistic portfolio conditions with transaction costs. If Zipline's dependency chain breaks — and it is not well-maintained — there is a NumPy-only fallback engine for basic portfolio simulation.

**Q6: How do you prevent lookahead bias?**

Several layers. Strategies only see fully closed bars — the bar accumulator enforces this with wall-clock timers, so even if no ticks arrive, the bar closes and a synthetic placeholder is generated. Signals at bar close t reference data up to t, but the signal is applied at bar t+1 open. In backtesting, the default fill model uses the next bar's open price, not the signal bar's close. There is an optional SAME_CLOSE fill model, but it is opt-in and comes with an explicit warning. For cross-timeframe alignment, daily bars are not visible until the trading day is fully complete — a strategy running at 2 PM cannot see today's daily bar. The in-sample/out-of-sample split is strictly temporal, never random.

**Q7: How does the system recover from an IBKR disconnect during live trading?**

Immediately on disconnect, it sets a DISCONNECTED state and pauses all signal generation. Existing positions are preserved. It attempts reconnection with exponential backoff — 1, 2, 4, 8, 15 seconds, cumulative 30-second budget. If it reconnects, it gap-fills any missed bars via `reqHistoricalData` with 11-second pacing, stitches them into the live cache, and re-folds all higher-timeframe bars from the recovered base bars. It then verifies cross-timeframe integrity. Strategies are only unpaused once the gap-fill is complete and all aggregated bars pass integrity checks. If the 30-second budget is exhausted, it escalates to a global safety pause and sends a critical alert.

**Q8: Why SQLite instead of PostgreSQL for state persistence?**

For a solo, single-process trading system, SQLite is the right choice. There is no concurrent multi-writer access — one live process writes state, and it is the only writer. SQLite is zero-configuration, embedded, and fast enough for the write volume (order audit rows, position updates, periodic heartbeat backups). It also makes the system fully self-contained — no database server to manage, no connection pooling. If this needed multi-process access or replication, PostgreSQL would be the right step up, but that would also mean a fundamentally different deployment model.

**Q9: What is the testing strategy for code that talks to a live IBKR connection?**

The test suite has four layers. Unit tests mock the ibapi layer entirely — they test the gateway's internal logic (callback handling, event routing, error classification) without a network connection. Property-based tests via Hypothesis verify invariants like "every bar has a valid OHLCV tuple" or "the aggregator's output matches the deterministic fold of its inputs." Integration tests marked `requires_tws` run against a live IBKR TWS connection in paper mode — these test the actual callback behaviour, pacing compliance, and data format. I ran these myself to validate that the generated code worked with real IBKR behaviour, which is where I found and fixed most of the bugs. Reference oracle tests compare my indicator implementations against pandas-ta as ground truth.

**Q10: How would this system handle 100 strategies instead of two?**

The architecture supports it — each strategy runs as an independent asyncio task with its own fan-out queue, its own virtual ledger partition, and its own computation budget. The dispatcher already handles multi-strategy scheduling. The practical limits would be: IBKR's 100-line market data budget (each symbol subscription counts as a line), the aggregate computation budget within each bar period, and state persistence I/O. At 100 strategies, I would want to benchmark the SQLite write throughput for order audit and position updates. The capital allocator already supports weighted allocation across any number of strategies. The rate limiter at 50 messages/second is a hard external constraint — with 100 strategies, order batching or prioritisation would be needed to stay within that budget.

**Q11: What guarantees correctness when converting between float indicators and Decimal order sizing?**

There is a single conversion function, `to_execution_decimal()` in `src/core/precision.py`. All float-to-Decimal transitions in the codebase route through it. It converts via `Decimal(str(value))` to avoid the binary representation issues you get with `Decimal(float_value)`. It applies configurable rounding and logs a warning if precision loss exceeds a threshold. The rule is: float64 for all indicator and signal computation (where minor floating-point rounding is acceptable), strict Decimal for all money — order sizes, PnL, fees, capital checks, drawdown thresholds. The boundary is explicit and there is a linting convention against mixing the two types.

**Q12: Why import-linter instead of just relying on code review to enforce module boundaries?**

Because code review does not scale, especially on a solo project where there is no second pair of eyes on every change. import-linter runs in CI and fails the build if any import contract is violated. There are 9 contracts: gateway cannot import execution, execution cannot import backtest, backtest cannot import gateway, strategy cannot import any of them, and so on. This is enforced structurally, not by discipline. It catches violations at the point of introduction, not weeks later when someone notices a strange import. It is the cheapest and most reliable way to maintain a dependency DAG.

**Q13: Walk me through what boot reconciliation does on startup.**

Before any strategy is activated or any order is submitted, the system runs a two-phase reconciliation. First, order reconciliation: it calls `reqAllOpenOrders()` to get every working order from IBKR, waits for `openOrderEnd()`, then matches each one by PermId against the local order audit table. If there is an order on the exchange that the local database does not know about, that is a critical failure — an unknown order — and the system halts. If the local database has an order marked as SUBMITTED but it is no longer on the exchange, it was filled or cancelled during downtime, and the local status is updated. Second, position reconciliation: it calls `reqPositions()` to get the broker's view of every position, then compares against the sum of all strategy virtual ledger entries per symbol. If the totals do not match — even by a single share — it logs a critical alert and halts (or auto-adopts the discrepancy in paper mode, depending on configuration). Only once both phases pass does the system allow strategies to activate and orders to flow. The whole point is that the broker is the source of truth, and the local state must agree with it before any new trading begins.

**Q14: How do you prevent duplicate orders for the same signal?**

The core mechanism is delta-based execution, but the delta must account for pending orders, not just filled positions. When a strategy produces a signal, the execution manager computes the delta between the target quantity and the strategy's effective position. The effective position is the confirmed position in the virtual ledger plus the quantity of any working orders (SUBMITTED or PARTIAL_FILL status in the order audit table) for that strategy and symbol. So if a strategy targets 100 shares, the first signal submits a buy for 100. If the next bar produces the same target before that order fills, the delta calculation sees: confirmed position 0 + pending order 100 = effective position 100, target 100, delta 0 — no second order. Without accounting for pending orders, the delta would still show 100 and a duplicate would be submitted, because the virtual ledger only updates on confirmed fills from broker callbacks, not on submission intent.

On top of that, each signal has a freshness window proportional to its timeframe — a 5-minute strategy's signal expires after 30 seconds. If a signal is stale by the time it reaches the execution manager, it is discarded permanently, so a delayed duplicate never gets through. And once the first order does fill, the virtual ledger updates from the confirmed broker callback, making the confirmed position match the target — so any subsequent identical signal also produces a zero delta through the normal path.

---

## 11. Equities Relevance

**Where the experience maps to AHL equities technology:**

- **Market data pipelines.** The data layer handles IBKR historical data ingestion, Parquet storage, normalisation, gap detection, and feed management. The problems — pacing compliance, data quality, timestamp normalisation, handling corporate actions — are the same problems any equities data team faces, just at smaller scale.
- **Research platforms.** The backtesting stack (parameter sweeps, portfolio simulation, evaluation, sensitivity analysis, walk-forward) is a lightweight version of what a systematic equities research platform does. The two-engine design (fast vectorised screening → realistic portfolio simulation) is a pattern that maps to how research teams separate signal discovery from portfolio construction.
- **Execution infrastructure.** The execution layer — order construction, risk gates, bracket enforcement, write-ahead audit, fill processing — mirrors the concerns of an execution management system. Delta-based execution (target position vs. current position → order) is a standard pattern.
- **Risk management.** The 10-gate risk model, kill switch, circuit breakers, position reconciliation, and drift monitoring cover the same categories of concern as institutional risk systems, though at much simpler scale.
- **Reliability and safety properties.** Boot reconciliation, write-ahead ordering, strategy isolation (one failure does not crash the process), graceful shutdown — these are the operational reliability patterns that matter in any production trading system.

**Where it does not carry over:**

- **Scale.** This handles a handful of symbols and strategies. AHL operates across thousands of instruments with far higher data volumes and throughput requirements.
- **Latency.** This is not a low-latency system. The 100ms computation budget is generous by institutional standards. The design does not optimise for microsecond execution.
- **Team collaboration.** This is a solo project. Institutional systems involve multiple teams, shared codebases, formal review processes, and coordination patterns that this project does not exercise.
- **Regulatory and compliance.** No regulatory constraints, audit requirements, or compliance frameworks were part of this project.
- **Multi-asset and multi-venue complexity.** The system supports equities, futures, options, and FX in its contract model, but only equities have been tested. AHL's equities infrastructure likely handles far more complex instrument types, multiple venues, and smart order routing.

---

## 12. Gaps and Checks

**Facts I could not confirm (mark these if they come up):**
- Exact hours per week invested. The user said "evenings and weekends" over 15 months. If asked for a specific number, be honest that it varied and do not invent one.
- Performance benchmarks. No profiling data, latency measurements, or throughput numbers were found in the codebase. Do not claim specific performance characteristics beyond what the config defines (100ms budget, 50 msg/s rate limit).
- Whether the janus bridge was the initial approach or a replacement for something else. The user recalled iterating on this, but the history is unclear. If pressed on what the first attempt was, say you iterated and arrived at janus, and do not invent a predecessor.

**Claims to be careful not to overstate:**
- "Full signal-to-deployment lifecycle." The CV bullet says this, and the code covers each stage. The order lifecycle has been verified with paper orders (raising, amending, cancelling), but the full automated chain — a strategy generating a signal that flows through the risk gate and results in an order on the exchange — has not been exercised as a single end-to-end run. Be upfront about this distinction.
- "62,000 lines of production code." This is accurate, but the AI generated the implementation code. Do not let an interviewer infer you wrote it all by hand. Frame it honestly: you designed the architecture, wrote the specs, and AI generated the code, which you then tested and debugged.
- "140,000 lines of tests." Same caveat. The tests are real and they run, but they were AI-generated from your specs. Your contribution was validating the system against a live IBKR connection and identifying bugs.
- "Backtesting pipeline." The pipeline code has been exercised during development (there are real output artifacts). It has not been used for production-intent strategy selection. Do not say "I ran extensive backtests" — say "the pipeline has been validated with test data."
- "Tested against live IBKR." This is true for the data pipeline, gateway/connection behaviour, and the order lifecycle (paper orders were placed to verify raising, amending, and cancelling). The automated signal-to-order path (strategy signal → risk gate → order submission) has not been run end-to-end.

**Technical questions you should be ready to be challenged on:**

**"If you didn't write the code, how do you know it's correct?"**

I know it at three levels. First, I wrote the formal specifications — the interface contracts, the data flow, the safety invariants — so I know what correct behaviour looks like for every component. Second, I ran the system against a live IBKR TWS connection in paper mode: I tested the data download pipeline with real IBKR pacing, verified the gateway's callback handling with real market data, and placed paper orders to confirm the order lifecycle — raising, amending, and cancelling. That is where I found and fixed most of the bugs, because IBKR's API has undocumented behaviours that only surface with a live connection. Third, the test suite has 228 test files including property-based tests and reference oracle checks — if the code passes those and also works against the real API, I have reasonable confidence it is correct.

**"Can you walk me through how X works?"**

*(Preparation note: pick three modules you can explain cold. The strongest candidates are the janus thread bridge, the 10-gate risk matrix, and boot reconciliation — all three are covered in depth in section 10. If asked about a module you are less familiar with, say so: "I designed the interface and constraints for that module but I would need to look at the implementation to walk you through the internals" is far more credible than bluffing.)*

**"Why haven't you traded yet?"**

I wanted the core infrastructure to be right before risking real money — risk gates, reconciliation, kill switch, write-ahead audit. I have verified the order lifecycle with paper orders: raising, amending, and cancelling orders through IBKR. What remains is the dashboard for operational visibility and running a strategy end-to-end through the automated signal-to-order path. I deliberately chose to build the safety layers first rather than rush to place trades without the right guardrails. That is a sequencing choice I would make again.

**"This is a lot of code for one person on evenings and weekends."**

It is, and the reason is AI-assisted development. I used AI coding tools to generate implementation code from formal specifications I wrote. My time went into architecture, design decisions, specifications, and validation — not typing out 62,000 lines by hand. I think of it as the same division of labour you see in a team: I was the architect and QA engineer, and AI was the developer. The output volume reflects the efficiency of that workflow, not a claim that I hand-wrote every line. I validated the generated code against a live IBKR connection and debugged the issues that came up — that is where my hands-on knowledge of the system comes from.

---

## 13. Technical Terms Glossary

### Architecture and Patterns

**Composed monolith**
(a) A single-codebase application structured into well-defined modules with enforced boundaries, sharing a deployment unit but preventing internal coupling.
(b) Suits small teams or solo projects where service-level isolation is unnecessary but module-level discipline is. Strength: simpler deployment and debugging than microservices while keeping clean boundaries.
(c) Alternatives: microservices (choose when you need independent deployment, scaling, or multiple teams owning separate services), modular monolith without enforced boundaries (simpler but relies on discipline).

**Dependency injection**
(a) Passing a component's collaborators (database connections, config, queues) as constructor arguments rather than having the component create them internally.
(b) Makes code testable by allowing mock substitution. Standard in well-structured applications.
(c) Alternatives: service locator pattern (simpler setup, harder to test), global singletons (easiest to use, hardest to test and reason about).

**Write-ahead logging (write-ahead ordering)**
(a) Persisting a record of intent (the order audit row) to durable storage before performing the action (transmitting to the exchange). If the system crashes between the two steps, the record exists but the action did not happen — a safe failure mode.
(b) Essential where you need to avoid orphan actions (untracked orders on an exchange). Standard in databases and financial systems.
(c) Alternatives: post-write logging (simpler, but a crash between action and log leaves an untracked action), event sourcing (more comprehensive but heavier).

**Token bucket rate limiter**
(a) A rate-limiting algorithm that maintains a bucket of tokens refilled at a fixed rate. Each outbound message consumes a token; if the bucket is empty, the message waits. Allows short bursts while enforcing a long-run average rate.
(b) Good fit for APIs with a "messages per second" cap (IBKR's 50 msg/s). Handles bursts gracefully.
(c) Alternatives: sliding window (smoother but no burst tolerance), fixed window (simpler, but allows double the rate at window boundaries), leaky bucket (similar to token bucket but stricter on bursts).

**Circuit breaker**
(a) A safety mechanism that trips when a threshold is breached, halting further activity. In this project: a daily drawdown circuit breaker that stops all trading for the day if intraday losses exceed a configured limit.
(b) Standard in trading systems and distributed services. Prevents a bad situation from getting worse.
(c) Alternatives: simple threshold alerts (less automatic), rate-based throttling (gradual reduction rather than hard stop).

**Fan-out pattern**
(a) A single data source (the janus consumer) distributes events to multiple independent consumers (per-strategy asyncio queues). Each consumer gets its own copy.
(b) Used when multiple independent processors need the same stream of events. Clean isolation between consumers.
(c) Alternatives: pub/sub broker (adds infrastructure), shared queue with filtering (consumers compete for messages, not suitable when each needs all relevant events).

**Boot reconciliation**
(a) On startup, querying the broker for its view of positions and orders, then comparing against the local database. Any discrepancy is flagged (and optionally halts the system) before trading resumes.
(b) Essential in any system that persists local state independently from the broker. Covers the case where fills arrived during downtime or the local state is corrupted.
(c) Alternatives: stateless design (re-derive everything from the broker on startup, simpler but loses historical context), eventual consistency (accept temporary mismatches, too risky for trading).

**Delta-based execution**
(a) Computing the difference between the target position (what the strategy wants) and the current position (what the virtual ledger says you hold), then submitting an order for only the difference.
(b) Idempotent — running the same signal twice produces no additional order if the position already matches. Handles partial fills naturally.
(c) Alternatives: absolute orders (always submit the full target size, risk of double-ordering), signal-based (submit based on signal direction, not position state — simpler but fragile on restarts).

### Data and Storage

**Parquet**
(a) A columnar file format designed for analytical workloads. Stores data by column rather than by row, which makes reading a single column (e.g. all close prices) very fast.
(b) Excellent for time-series market data: compact, fast reads for analytics, supports schema metadata. Used here via pyarrow.
(c) Alternatives: CSV (universal but slow and uncompressed), HDF5 (good for scientific data, more complex API), SQLite (better for transactional access, worse for columnar analytics), Arrow IPC (similar performance, less established for file storage).

**SQLite**
(a) An embedded relational database that stores the entire database in a single file. No server process needed — the application links the library directly.
(b) Perfect for single-process applications with moderate write volume. Zero configuration, fully self-contained. Used here for state persistence, order audit, strategy registry, and download metadata.
(c) Alternatives: PostgreSQL (choose when you need concurrent multi-writer access, replication, or complex queries across large datasets), Redis (choose for in-memory speed or pub/sub), DuckDB (choose for heavy analytical queries on structured data).

**OHLCV**
(a) Open, High, Low, Close, Volume — the standard representation of a price bar in financial data. Each bar covers a fixed time period (e.g. 5 minutes, 1 day).
(b) Universal in systematic trading. All strategies, indicators, and backtesting engines consume this format.
(c) Alternatives: tick data (every individual trade — finer granularity but vastly higher volume, used in high-frequency contexts), order book snapshots (deeper view of liquidity, used for market-making strategies).

**bcolz**
(a) A compressed columnar data format used internally by Zipline for its data bundles. Data is stored in separate compressed column files for fast column-level access.
(b) You encounter it when working with Zipline. The bundle ingest process converts Parquet to bcolz.
(c) Alternatives: Parquet (more modern, better ecosystem support — Zipline's choice of bcolz is a legacy decision).

### Concurrency and Networking

**asyncio**
(a) Python's built-in library for asynchronous I/O using an event loop and coroutines (async/await). Runs many concurrent tasks in a single thread by suspending tasks while they wait for I/O.
(b) Good fit for I/O-bound applications like a trading gateway (waiting on network callbacks, timers, database writes). Native to Python 3.12+. Used here as the core concurrency model for the live process.
(c) Alternatives: threading (simpler for CPU-bound work, but introduces shared-state complexity), Trio (cleaner structured concurrency model, smaller community), Twisted (mature but heavy and callback-oriented).

**janus**
(a) A Python library that provides a single queue with two interfaces: a synchronous `sync_q` and an asynchronous `async_q`. One thread can `.put()` synchronously while another thread `await`s `.get()` on the async side.
(b) Purpose-built for the exact problem of bridging a synchronous callback thread (ibapi) with an asyncio event loop. Small, focused library.
(c) Alternatives: `asyncio.run_coroutine_threadsafe()` (built-in but error-prone for data flow), `queue.Queue` with `run_in_executor` (works but adds polling overhead), `loop.call_soon_threadsafe()` (safe for simple signals, not for high-volume data flow).

**ibapi market data line budget**
(a) An IBKR account-level limit on the number of simultaneous streaming market data subscriptions via `reqMktData()`. Each active subscription (one per unique contract) counts as one "line." The default for most accounts is 100 concurrent lines. Calling `cancelMktData()` frees a line. This limit applies only to streaming real-time tick subscriptions — it does not apply to historical data requests (`reqHistoricalData`, which have their own pacing rules: 60 identical requests per 10 minutes, 6 concurrent, 11-second minimum between calls), outbound messages like order submissions (governed by the 50 msg/sec rate limit), or account queries like `reqPositions()` and `reqAllOpenOrders()`.
(b) The main architectural constraint for multi-strategy systems. Feed deduplication via reference counting is essential — if two strategies watch AAPL, they share one subscription, not two. Universe strategies scanning up to 500 instruments would exceed the budget instantly, which is why this project routes them through EOD data from the Parquet store instead of live feeds.
(c) Alternatives: paying IBKR for additional market data lines (raises the cap), using snapshot requests (`reqMktData` with `snapshot=True`, which returns a single quote and does not hold a line), or rotating subscriptions across instruments on a schedule (adds complexity and latency).

**ibapi (EWrapper / EClient)**
(a) Interactive Brokers' official Python API library. EClient sends requests to TWS; EWrapper receives callbacks. A typical pattern is to inherit from both and override callback methods.
(b) The only official way to talk to IBKR programmatically from Python. Synchronous, callback-based, and poorly documented.
(c) Alternatives: `ib_insync` (popular wrapper that provides a more Pythonic async API — this project deliberately avoids it for full control over the connection lifecycle), REST-based broker APIs (Alpaca, Tradier — simpler but different brokers with different instrument coverage).

### Backtesting and Quantitative Methods

**Vectorbt**
(a) A Python library for fast vectorised backtesting. It operates on NumPy arrays directly, running entire parameter sweeps as matrix operations rather than event-by-event simulation.
(b) Extremely fast for parameter grid search — can test thousands of parameter combinations in seconds. Good for initial screening. Weak at modelling portfolio-level effects, capital constraints, or realistic order dynamics.
(c) Alternatives: Backtrader (event-driven, more realistic but far slower for sweeps), custom NumPy loops (full control, more work), Zipline (realistic but too slow for large grids).

**Zipline (zipline-reloaded)**
(a) An event-driven backtesting engine originally built by Quantopian. Simulates trading day by day with realistic portfolio accounting, slippage, commissions, and capital constraints.
(b) The closest open-source option to a realistic portfolio simulation. Handles multi-strategy scenarios. Used here for validating the top candidates from the Vectorbt screening stage.
(c) Alternatives: Vectorbt (faster but less realistic), Backtrader (similar event-driven model, more actively maintained but weaker portfolio modelling), custom engine (full control, significant build effort). Note: Zipline's maintenance is spotty, which is why this project includes a NumPy-only fallback.

**In-sample / out-of-sample (IS/OOS) split**
(a) Dividing historical data into two non-overlapping periods. The model is optimised on the in-sample period and evaluated on the out-of-sample period it has never seen.
(b) The standard defence against overfitting in quantitative research. If a strategy's performance degrades significantly from IS to OOS, it was likely curve-fitted.
(c) Alternatives: walk-forward analysis (rolling IS/OOS windows — more robust, used in this project as an additional check), cross-validation (common in ML, less natural for time-series), paper trading (ultimate OOS test, but slow).

**Walk-forward optimisation**
(a) A rolling version of IS/OOS: the data is divided into multiple overlapping windows, each with an IS training period and an OOS test period. The window slides forward in time, and OOS results are stitched together for a continuous performance estimate.
(b) More robust than a single IS/OOS split because it tests parameter stability across multiple regimes. Detects strategies that only work in one market condition.
(c) Alternatives: single IS/OOS split (simpler, faster, one data point), expanding window (never drops old data, may dilute recent regime changes).

**Monte Carlo simulation (in this context)**
(a) Randomly resampling or shuffling the historical trade sequence to build thousands of alternative equity curves. Used to estimate the probability of ruin, the range of likely drawdowns, and confidence intervals around performance metrics.
(b) Useful for understanding how much of a strategy's performance depends on the specific order of trades vs. its statistical edge.
(c) Alternatives: analytical confidence intervals (closed-form but assumes distribution), bootstrapping (similar principle, different sampling method).

**Sharpe ratio**
(a) The ratio of a strategy's excess return (above a risk-free rate) to its standard deviation. A standardised measure of risk-adjusted return.
(b) The most widely used performance metric in quantitative finance. Easy to compute and compare across strategies.
(c) Alternatives: Sortino ratio (penalises only downside volatility — better for asymmetric return distributions), Calmar ratio (return over maximum drawdown — focuses on worst case), Information ratio (excess return vs. benchmark volatility).

**Maximum drawdown**
(a) The largest peak-to-trough decline in a strategy's equity curve. Measures the worst-case loss from the highest point.
(b) Critical for risk assessment — a strategy with a good Sharpe ratio but a 60% drawdown may be untradeable in practice.
(c) Alternatives: conditional drawdown at risk (CDaR — average of the worst drawdowns), Ulcer Index (considers depth and duration of drawdowns).

### Python Packages

**Pydantic**
(a) A Python library for data validation using type annotations. You define a model class, and Pydantic validates incoming data against it, raising detailed errors on mismatch.
(b) Used at every trust boundary in this project: config validation, TWS callback event parsing, strategy signal output validation. `strict=True` mode prevents implicit type coercion on the live execution path.
(c) Alternatives: `dataclasses` with manual validation (lighter but no built-in validation), `attrs` (similar but less integrated with the Python type system), `marshmallow` (schema-based, more verbose), JSON Schema (language-agnostic but no Python-native validation).

**NumPy**
(a) The foundational Python library for numerical computing. Provides N-dimensional arrays and vectorised operations.
(b) Used for all indicator computation and vectorised backtesting. Every indicator function accepts and returns 1-D float64 arrays.
(c) Alternatives: pure Python (too slow for numerical work), `scipy` (builds on NumPy for statistical functions), `pandas` (convenient but slower for pure array math — this project deliberately uses NumPy arrays for indicators and pandas DataFrames for data presentation).

**pandas**
(a) A Python library for tabular data manipulation built on NumPy. Provides DataFrame and Series with indexing, alignment, and I/O.
(b) Used as the data presentation layer: strategies receive a `pd.DataFrame` with a UTC DatetimeIndex. OHLCV data is loaded from Parquet into DataFrames for analysis and backtesting. Not used for indicator computation (that is pure NumPy).
(c) Alternatives: Polars (faster for many operations, less mature ecosystem), DuckDB (SQL-based analytics on DataFrames), raw NumPy (possible but loses the index alignment and I/O convenience).

**pyarrow**
(a) The Python binding for Apache Arrow, a columnar in-memory format. Used here as the Parquet I/O engine — reading and writing `.parquet` files.
(b) Fast, memory-efficient, and the standard Python Parquet library. Integrates directly with pandas.
(c) Alternatives: `fastparquet` (alternative Parquet engine, less actively developed), `pandas` built-in CSV (simpler but far slower and larger files).

**pytest**
(a) Python's most popular testing framework. Discovers and runs tests with fixtures, parametrisation, and plugins.
(b) Used for the entire test suite (228 test files). Configured with custom markers for integration tests (`requires_tws`, `live_connection`) and coverage via `pytest-cov`.
(c) Alternatives: `unittest` (built-in, more verbose, less flexible fixtures), `nose2` (less actively maintained).

**Hypothesis**
(a) A property-based testing library for Python. Instead of writing specific test cases, you define properties that should always hold, and Hypothesis generates random inputs to try to break them.
(b) Used for data integrity invariants (e.g. "every aggregated bar matches the fold of its constituent bars") and edge cases that are hard to enumerate manually. Finds bugs that example-based tests miss.
(c) Alternatives: hand-written parametrised tests (less thorough), `faker` (generates realistic-looking data but does not search for failures).

**Ruff**
(a) An extremely fast Python linter and formatter written in Rust. Replaces Flake8, Black, isort, and many other tools.
(b) Used for linting (20+ rule categories) and formatting. Configured with banned-API enforcement (blocks `os.system`, `subprocess`, `eval`, etc. in production code). Fast enough to run on every save.
(c) Alternatives: Flake8 + Black + isort (the traditional stack — slower, requires separate configuration for each tool), Pylint (more thorough static analysis, much slower).

**import-linter**
(a) A tool that enforces import contracts — rules about which modules can import from which other modules. Runs as a CI check and fails the build on violations.
(b) Used to enforce the dependency DAG: 9 contracts preventing cross-contamination (gateway ↛ execution, execution ↛ backtest, etc.). The cheapest way to maintain architectural boundaries in a codebase.
(c) Alternatives: code review (relies on discipline), custom AST-based scripts (more work to maintain), language-level module visibility (Python does not have this natively).

**FastAPI**
(a) A modern Python web framework for building APIs, based on type hints and Pydantic models. Automatic request validation and OpenAPI documentation.
(b) Used for the dashboard/API server. Chosen for its native Pydantic integration (the same validation models used elsewhere in the project) and async support.
(c) Alternatives: Flask (simpler, synchronous by default), Django (full-featured but heavier than needed), Starlette (FastAPI is built on it — lower level, less automatic validation).

**HTMX**
(a) A JavaScript library that lets you build dynamic web UIs by adding attributes to HTML elements. The server renders HTML fragments, and HTMX swaps them into the page without a full reload.
(b) Planned for the dashboard. Avoids the complexity of a JavaScript SPA framework for a tool that only I will use. The server stays in Python.
(c) Alternatives: React/Vue/Angular (full SPA frameworks — overkill for a personal dashboard, require JavaScript toolchain), server-rendered templates without HTMX (simpler, but no dynamic updates without full page reloads).

### Testing Methodology

**Property-based testing**
(a) A testing approach where you define invariants ("for all valid inputs, this property holds") and the testing framework generates random inputs to find counterexamples. Instead of writing "given these 5 specific bars, the aggregator should produce this output," you write "for any sequence of valid OHLCV bars, the aggregated bar's high must equal the maximum of the constituent highs, and the volume must equal the sum of the constituent volumes." Hypothesis then generates hundreds of random bar sequences — including edge cases like zero volume, identical OHLC values, or single-bar inputs — trying to find a combination that violates the property. A concrete example from this project: the multi-timeframe aggregator folds three 5-minute bars into one 15-minute bar. The property test says "for any three bars Hypothesis generates, the folded bar's open must equal the first bar's open, the high must equal max(all three highs), the low must equal min(all three lows), the close must equal the last bar's close, and the volume must equal the sum." If the aggregator has an off-by-one error that only triggers when two bars have the same high, Hypothesis is likely to find it — a hand-written test with three specific bars probably would not.
(b) Finds edge cases that example-based tests miss. Especially valuable for data transformation code where the input space is large. Used in this project via Hypothesis for data integrity invariants across the bar aggregation, indicator computation, and evaluation pipeline.
(c) Alternatives: example-based tests (simpler to write, may miss edge cases), fuzzing (similar principle, more focused on finding crashes than logical errors).

**Reference oracle testing**
(a) Testing your implementation by comparing its output against an independent, trusted reference implementation.
(b) Used for indicator functions: the NumPy implementations are tested against pandas-ta (a well-known technical analysis library) to ensure correctness.
(c) Alternatives: hand-computed expected values (error-prone for complex indicators), mathematical proofs (impractical for most engineering contexts).

---

## Quick-Reference Cheat Sheet

1. **What it is:** A Python platform for systematic trading on IBKR — research CLI + async live engine, 62K lines of source, 42 formal specs — covering data ingestion, backtesting (Vectorbt + Zipline), and live execution with a 10-gate risk model. Not yet trading; dashboard in progress.

2. **Your role, honestly:** You designed the architecture and all major decisions. AI generated the code from your specs. You validated against a live IBKR connection and debugged what did not work. Think: architect and QA, with AI as the developer.

3. **Three design decisions to lead with:** janus queue thread bridge (ibapi→asyncio), two-entry-point monolith with import-linter boundaries, 10-gate sequential risk matrix with write-ahead order audit.

4. **Biggest gap to own upfront:** The order lifecycle has been verified with paper orders (raise, amend, cancel), but the full automated path from "strategy generates a signal" to "order on the exchange" has not been exercised in a single run. Say this before they ask.

5. **For AHL relevance:** Data pipeline design, research platform architecture, execution safety patterns, and risk modelling all carry over. Scale, latency, team collaboration, and regulatory complexity do not — be clear about what is different at institutional level.
