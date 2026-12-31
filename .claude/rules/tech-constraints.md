---
paths:
  - "**/*.py"
  - "pyproject.toml"
---

# Technical Constraints — Precision, Async, Security, Testing & Tooling

## 1. Numeric Precision — Hybrid Split

### Signal & Indicator Layer (float64)
- Use `numpy.float64` arrays for all indicator computation, signal generation, and backtesting matrices.
- Minor floating-point rounding acceptable in this layer.

### Money Path (strict Decimal)
- Use `decimal.Decimal` for ALL live order sizing, PnL accounting, capital allocation, fee computations, account balance checks, and risk gate threshold comparisons.
- NEVER use `float` or `numpy.float64` for real money, position sizes, or fees in the live path.
- NEVER mix `float` and `Decimal` arithmetic. Convert explicitly at the boundary.
- NEVER add amounts of different currencies directly. Convert with `LiveRates` or `ExchangeRates` first.

### Type Casting Boundary
- ALL float64→Decimal transitions route through `to_execution_decimal()` in `src/core/precision.py`.
- This function accepts `float | np.floating`, converts via `Decimal(str(value))`, applies configurable rounding.
- NEVER scatter `Decimal(str(float_val))` conversions across the codebase.
- Log WARNING if precision loss exceeds configurable epsilon.
- Unit-test with edge cases: NaN, Inf, subnormal floats, negative zero.

---

## 2. Asynchronous Execution & Thread Safety

### Event Loop
- Native `asyncio` as sole async framework. No Twisted, Tornado, gevent.
- Single event loop per process in `live.py`.
- `asyncio.Queue` for per-consumer fan-out (single-threaded, no cross-thread sync needed).
- `asyncio.TaskGroup` (Python 3.12+) for structured concurrency.

### ibapi Thread Bridge — Mandatory Pattern

Three threads total:
1. **EReader** (ibapi-owned): `socket.recv()` → frame → `queue.Queue.put(raw_bytes)`
2. **EClient.run()** (our thread): `queue.Queue.get()` → decode → EWrapper callbacks → `janus_queue.sync_q.put(structured_event)`
3. **Main asyncio loop**: `await janus_queue.async_q.get()` → dispatcher → per-strategy `asyncio.Queue` fan-out

```
EReader thread → ibapi queue.Queue → EClient.run thread → janus sync_q → asyncio async_q → dispatcher
```

**INBOUND** (ibapi → asyncio): `janus_queue.sync_q.put()` → `await janus_queue.async_q.get()`
**OUTBOUND** (asyncio → ibapi): Direct EClient method call (thread-safe via Connection.lock)

### Thread Bridge Rules
- Override EWrapper callbacks to push structured event dicts onto `janus_queue.sync_q.put()`.
- Consume in asyncio via `await janus_queue.async_q.get()`.
- Use `asyncio.to_thread()` ONLY for initial `EClient.connect()` (blocking TCP handshake).
- NEVER modify ibapi's internal `queue.Queue` or `EReader`.
- NEVER call `EClient.run()` from the asyncio thread.
- NEVER use `threading.Lock` or `threading.Event` to sync between ibapi thread and asyncio.
- NEVER call `asyncio.Queue.put()` from the ibapi thread (not thread-safe).
- NEVER access shared mutable state from both threads without janus as intermediary.
- NEVER use `asyncio.run_coroutine_threadsafe()` — the `Future`-handling issues are real and there's no use case janus can't serve.
- NEVER use `loop.call_soon_threadsafe()` for normal data flow — janus queue is the primary crossing mechanism.
- **Scoped exception**: `loop.call_soon_threadsafe()` is PERMITTED for exactly one use case: the kill switch emergency path, where janus backpressure must be bypassed (a full janus queue must not prevent kill switch propagation). This exception is confined to a single function (e.g., `_enqueue_kill_signal()`) that sets the `kill_switch_active` flag via a dedicated `asyncio.Event` or equivalent — no shared state mutation, no complex logic. All other thread→asyncio crossings MUST use janus.
- Emergency operations (kill switch) route through `loop.call_soon_threadsafe()` to bypass janus backpressure (see scoped exception above).

### Outbound Call Rules
- Call EClient methods (`placeOrder`, `cancelOrder`, `reqMktData`) directly from asyncio thread — thread-safe via ibapi's internal Connection.lock.
- NEVER wrap outbound calls in `asyncio.to_thread()` (except `connect()`).
- NEVER create a separate outbound queue for sending messages to ibapi.

### Rate Limiting
- Shared async token-bucket rate limiter for 50 msg/sec IBKR cap.
- No strategy may bypass the shared limiter.

### Multi-Strategy Concurrency
- Each strategy as independent `asyncio.Task` within a `TaskGroup`.
- Each strategy gets its own `asyncio.Queue` (fan-out from janus consumer).
- Filter events at dispatcher level per contract subscription (GW-06).
- Enforce computation budget (RM-06) via `asyncio.wait_for()` wrapping `on_bar()` dispatch.
- No shared mutable state between strategy tasks.

---

## 3. Import Security — Strict Denylist

### Banned (ALL strategy, data ingestion, and live execution code)

| Banned | Reason |
|--------|--------|
| `os.system` | Shell execution |
| `subprocess` | Process spawning |
| `socket` | Raw network access |
| `eval`, `exec` | Code execution |
| `compile` (exec mode) | Code injection |
| `importlib.import_module` (strategy code) | Dynamic import bypass |
| `ctypes` | Unsafe memory |
| `multiprocessing` (strategy code) | Uncontrolled processes |
| `webbrowser` | External access |
| `ftplib`, `smtplib`, `telnetlib` | Network exfiltration |

### Scoped Exceptions
- `subprocess` in `research.py` only — `subprocess.run()` with explicit args, `shell=True` forbidden.
- `socket` in `src/gateway/gateway.py` only — catching `socket.error`/`socket.timeout` from ibapi for error classification (GW-10). No direct socket construction.

### Scoped Exception — Bare `except Exception` in EWrapper Callbacks
- EWrapper callback methods in `src/gateway/gateway.py` use `except Exception` to protect the ibapi message-loop thread from crashing — any unhandled exception in a callback would terminate all market data and order processing. These broad catches log the full traceback at exception level and are not error-swallowing. This is an intentional safety pattern for thread-boundary protection, not a violation of §9's bare-catch prohibition.

### Enforcement
- Ruff `flake8-tidy-imports.banned-api` in `pyproject.toml`.
- AST inspection at runtime in Data Validation Gate (VG-02) for AI-generated strategies.

---

## 4. Dependency Management

- `uv` with locked hashes (`uv.lock`). Pin exact versions for ALL production dependencies.
- NEVER use `ibapi` from PyPI — use version bundled with TWS (local wheel/source). `uv sync` installs it from `pythonclient/`; update the pin in `pyproject.toml` with the copy.
- Pin `ibapi` to exact version matching installed TWS/Gateway build.
- Document TWS build number in `pyproject.toml` metadata.
- Audit new dependencies against vulnerability databases before adding.
- No native C extension dependencies without architectural review.
- Run full test suite on every version bump before merging.

### TWS Server Version
- Check `self.serverVersion()` after connection, log at INFO.
- `MIN_SUPPORTED_SERVER_VERSION` constant in `src/core/const.py`. Below this → CRITICAL + disconnect.
- Version-guard any features requiring higher server versions.

---

## 5. Test Coverage

### Critical Path — 100% Coverage
1. Live Order Path: Gateway → Execution Manager → Risk Gate → Order Submission → Fill Processing
2. Data Ingestion Layer: All parsers, pipelines, normalization, corporate action adjusters, gap detection

Use `pytest-cov` with `--cov-fail-under=100` for these directories.

### Standard Path — 80% Coverage
- Dashboard endpoints, HTMX rendering, Telegram delivery, report generation.

### Wiring
- Mock at the broker boundary only. Every component used by `live.py` needs at least one test that reaches it through the real startup code.
- A test must not create a table, consumer registration or running task that production code is responsible for creating.

### Strategy Code — Tiered
- Run all four validation tiers (TV-01–TV-04) before backtest or live activation.
- Determinism tests (TV-03) with fixed random seeds.

---

## 6. Error Handling & Resilience

- Classify ALL IBKR error codes into: fatal, transient, informational. Maintain as versioned lookup table.
- Exponential backoff with jitter for transient retries. Maximum retry counts — never infinite.
- Fail fast on fatal errors — CRITICAL log, trigger kill switch if live, alert operator.
- NEVER catch bare `Exception` in the live path. Specific exception types only.
- NEVER silence errors with empty `except` blocks.

---

## 7. Security & Platform Portability

### Security
- FastAPI dashboard bound exclusively to `127.0.0.1`.
- All secrets in environment variables via `python-dotenv`. Never in source or config files.
- Validate all external inputs via Pydantic before processing.
- NEVER log secret values, API keys, or tokens.
- NEVER expose tracebacks to dashboard UI.

### Cross-Platform (Windows + Linux VPS)
- `pathlib.Path` for ALL path construction. Never string concatenation with separators.
- `os.getenv()` or `python-dotenv` for environment-specific paths. Never hardcode OS paths.
- Platform-default asyncio event loop (ProactorEventLoop on Windows, SelectorEventLoop on Linux).
- Graceful shutdown via `signal.signal()` for `SIGINT`/`SIGTERM` (portable).
- NEVER use Windows-only (`CTRL_C_EVENT`) or Unix-only (`os.fork()`, `SIGUSR1`) constructs.
- System MUST operate fully headless (no tkinter, no matplotlib display, no interactive prompts).

### Kill Switch IPC (Platform-Conditional)

| Platform | Primary | Fallback |
|----------|---------|----------|
| Windows | Named pipe via `pywin32` | Filesystem lockfile `data/KILLSWITCH_{MODE}` |
| Linux | Unix domain socket | Filesystem lockfile `data/KILLSWITCH_{MODE}` |

Where `{MODE}` is `LIVE`, `PAPER`, or `DRY_RUN` matching `config.yaml → ibkr.trading_mode.upper()`.

- `sys.platform == "win32"` guard for platform detection.
- `pywin32` declared as conditional dependency: `pywin32; sys_platform == "win32"`.
- Lazy import `pywin32` inside `if sys.platform == "win32"` blocks only.

Only the lockfile is built today; the pipe and socket are planned.

### IBKR Connectivity
- Parameterize via `config.yaml → ibkr.host/port`. TWS: 7497, IB Gateway: 4001.
- IB Gateway (headless) recommended for VPS. TWS for local dev only.

---

## 8. Ruff & import-linter

Full configurations live in `pyproject.toml` (not repeated here). Key constraints:
- `target-version = "py312"`, `line-length = 120`, `src = ["src"]`
- `extend-exclude = ["pythonclient"]` (vendored ibapi — do not lint)
- Banned API enforcement via `flake8-tidy-imports.banned-api`
- Per-file ignores: `tests/` gets S101/ARG/PLR2004; `research.py` gets S603/S607; `gateway.py` gets TID252
- `ruff check .` and `ruff format --check .` MUST pass in CI with zero violations.
- No inline `# noqa` without code review justification.
- `lint-imports` MUST pass in CI. No `# import-linter: ignore` without architectural review.

---

## 9. Consolidated Prohibition Table

| Prohibition | Scope | Source |
|-------------|-------|--------|
| Raw `print()` statements | All code (except `src/cli/` display functions and entry point pre-logging bootstrap) | logging |
| Bare `except Exception` in live path | `src/gateway/`, `src/execution/` (see scoped exception in §3) | error handling |
| Unvalidated data crossing trust boundaries | All code | validation |
| Direct socket construction | All except ibapi internals | security |
| Mutable global state | All code | OOP |
| Configuration mutation after boot | All code | config |
| Synchronous HTTP in async context | `src/gateway/`, `src/execution/`, `src/notifications/` | async |
| Strategy I/O in `generate_signals()` | `src/strategy/` | purity |
| Cross-boundary imports (live↔backtest) | `src/gateway/`, `src/execution/`, `src/backtest/` | isolation |
| Mutating app state from ibapi callback thread | `src/gateway/gateway.py` | thread safety |
| Calling asyncio primitives from ibapi thread | `src/gateway/gateway.py` | thread safety |
| Inheritance depth > 2 levels (internal classes) | All code (Pydantic/third-party exempt) | OOP |
| Multiple inheritance (internal classes) | All code (third-party exempt) | OOP |
| Global singletons for stateful services | All code | DI |
| Hardcoded indicator parameters | Strategy code | strategy |
| Indicator math inside `generate_signals()` | Strategy code | strategy |
| Non-deterministic `generate_signals()` | Strategy code | strategy |
| Hardcoded stop-loss distances | Strategy code | risk |
| Naked entry orders (no brackets) | Outbound orders | risk |
| Raw uncollared `MKT` orders for emergencies | Kill switch/flattening | risk |
| Halting entire process for single strategy failure | `live.py` | isolation |
| Floating-point drawdown arithmetic | Circuit breaker | precision |
| Submitting orders after kill switch activation | All paths | risk |
| Auto-restarting with KILLSWITCH_{MODE} file present | `live.py` startup | safety |
| Forwarding late signals (budget violated) | Live execution | budget |
| Reactivating disabled strategy without operator | Live execution | safety |
| I/O inside `generate_signals()` | Strategy code | purity |
| Unseeded RNG in signal logic | Strategy code | determinism |
| Friction-free backtest evaluation | Backtest pipeline | fidelity |
| Strategy generating own order IDs | Strategy code | centralization |
| Transmitting order before audit DB persist | Execution engine | write-ahead |
| Reusing/recycling order IDs | OrderIdDispenser | safety |
| Single global expiry for all timeframes | Execution engine | TIF policy |
| Submitting orders before boot reconciliation | All paths | reconciliation |
| Ignoring unmatched PermIds during reconciliation | Boot sequence | reconciliation |
| Updating virtual ledger without broker callback | All paths | broker truth |
| Silently dropping execution events | Audit system | dual-channel |
| Auto-retrying rejected orders | Execution engine | safety |
| Using session-scoped OrderId for cross-restart tracking | All paths | PermId |
| Hardcoding 5-min as structural constant | Aggregation engine | configurable |
| Exposing partial/unclosed bars to strategies | Live cache | completeness |
| Lookahead bias | Backtest + live | temporal |
| Daily strategy seeing today's incomplete bar | Cross-timeframe | alignment |
| Timezone-naive or non-UTC timestamps | All data paths | UTC |
| Missing bars in strategy DataFrame | Data delivery | contiguity |
| Interpolation for gap-fill | Placeholder generation | forward-fill only |
| Fabricating non-zero volume on placeholders | Placeholder generation | integrity |
| Separate IBKR feeds per timeframe | Live data | single base feed |
| Strategies trading on stale data | Staleness guard | safety |
| Resuming strategies before gap-fill complete | Reconnection | safety |
| Skipping aggregation integrity verification | Runtime assertion | integrity |
| Blocking event loop during reconnection | Reconnection | async |
| Continuous event loop for Daily strategies | Runtime engine | scheduled wake |
| Deleting failed strategies | Discard pipeline | archive |
| String-based signal values in code | Strategy code | integer only |
| Returning `None` from `generate_signals()` | Strategy code | valid dict |
| Shared mutable state between strategies | Virtual ledger | independence |
| Skipping boot reconciliation | `live.py` startup | safety |
| Ignoring position discrepancies | Reconciliation | safety |
