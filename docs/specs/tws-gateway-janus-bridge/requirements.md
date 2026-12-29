# Requirements Document

## Introduction

Feature 4.1 delivers the TWS Gateway & Janus Bridge — the foundational live-path infrastructure that connects the trading system to Interactive Brokers' TWS/IB Gateway via the ibapi library. It implements the mandatory three-thread model (EReader → EClient.run() → asyncio dispatcher) with a janus queue bridging the ibapi callback thread to the main asyncio event loop. The feature provides connection lifecycle management (connect, reconnect with exponential backoff, graceful disconnect), consumer registration for event fan-out, outbound TWS API call wrappers, IBKR error classification and routing, heartbeat-based dead-man's switch monitoring, kill switch emergency bypass, and dual-process live/paper mode isolation. It also includes the CLI module extraction pre-task (moving shared utilities from `research.py` into `src/cli/`), the `LiveContext` dependency container for Phase 4 constructor injection, the `live.py` entry point skeleton, and `@pytest.mark.requires_tws` test infrastructure. This is the first Phase 4 feature and the gateway upon which all subsequent live execution features (4.2–4.6, 5.x) depend.

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `tech_constraints.md` | PRIMARY | §2 ibapi thread bridge (janus mandatory pattern, 3-thread model, EReader→EClient→asyncio), §2 outbound call rules (direct from asyncio), §2 rate limiting, §3 import security (`socket` scoped exception for gateway), §6 error handling (no bare `except Exception`), §7 security (127.0.0.1 binding, secrets in env vars), §7 cross-platform (Windows + Linux, `pathlib.Path`, graceful shutdown via `signal.signal()`), §9 prohibition table (no mutating app state from ibapi callback thread, no calling asyncio primitives from ibapi thread) |
| `execution_live.md` | PRIMARY | §3 kill switch mechanisms (janus bypass via `call_soon_threadsafe` scoped exception), §8 boot reconciliation (order-specific PermId mapping sequence), §10 order state synchronization (broker is source of truth), §14 alerting integration (severity routing) |
| `data_pipeline.md` | SECONDARY | §8 error code classification (162, 321, 354, 366 — data-side codes relevant to gateway error routing), §14 disconnect recovery (30-second budget, backoff sequence) |
| `contracts.md` | SECONDARY | §1 OOP principles (composition over inheritance, DI via constructor), §5 Pydantic validation boundaries (TWS callback → event model), §10 virtual ledger (downstream consumer of gateway events) |
| `architecture.md` | PRIMARY | §1 dual-process live/paper mode (separate client_id, separate state DBs, separate lockfiles), §2 project layout (`src/gateway/`), §3 module responsibilities (gateway.py, rate_limiter.py, order_ids.py), §4 cross-contamination prevention (gateway↛backtest, gateway↛execution), §9 `__all__` exports |
| `product_requirements.md` | PRIMARY | §4 Gateway IDs (GW-01 through GW-11), §2 config schema (`ibkr.*` section), §7 dependency summary (ibapi bundled, janus) |
| `spec_generation_framework.md` | PRIMARY | §1–§6 full framework compliance, §5a mock-first development, §9 build order (4.1 depends on 1.1 only), §9a forward-compatibility check |

---

## Spec Phase Issues Cross-Reference

| Issue # | Title | Relevance to 4.1 | Resolution |
|---|---|---|---|
| **#3** | Rate Limiter Parameters | DIRECTLY RELEVANT (P1) | Rate limiter implementation deferred to Feature 4.2. Feature 4.1 exposes the outbound method interface that the rate limiter will wrap. The gateway's `place_order()`, `cancel_order()`, and `request_market_data()` methods call ibapi EClient methods directly; Feature 4.2 inserts a token-bucket guard in front of these calls. |
| **#13** | Lock in ID Dispensers — Threading | DIRECTLY RELEVANT (P2) | `RequestIdDispenser` already built in `src/core/request_ids.py` with `threading.Lock`. Acceptable per pre-decided resolution — protects atomic counter, not application state. Feature 4.1 reuses it. `OrderIdDispenser` deferred to Feature 4.2. |
| **#15** | DI Application Context — `LiveContext` | DIRECTLY RELEVANT (resolved) | Track C resolved: Feature 4.1 introduces `LiveContext` frozen dataclass in `src/core/context.py` bundling shared Phase 4 infrastructure dependencies. Constructor-injected, not a singleton. Mockable for tests. |
| **#28** | CLI Module Extraction (research.py → src/cli/) | DIRECTLY RELEVANT (P1) | Feature 4.1 is the FIRST Phase 4 feature creating `live.py`. Pre-task extracting CLI infrastructure from `research.py` into `src/cli/` is mandatory per the pre-decided resolution. Zero test breakage is the gate. |

**Issues evaluated but not directly relevant**: #1 (engine dispatch — Feature 5.1), #2 (capital weights — Feature 5.2), #4 (strategy state table — Feature 4.5), #5 (synthetic flag — resolved), #6 (regime_context — Feature 5.3), #7 (on_fill boundary — Feature 4.4), #8 (gap-fill ordering — Feature 4.3), #9 (multi-strategy netting — Feature 4.6), #10 (Zipline compat — resolved), #11 (_atr helper — resolved), #12 (drawdown config — resolved), #14 (dual timing — Feature 5.1), #16–#27 (backtest/research features — complete or not relevant).

**Guard rail from #20**: Feature 4.1 MUST NOT hardcode single-symbol assumptions in the consumer registration or event dispatch interfaces. The dispatcher must accept any contract subscription without assuming one-symbol-per-consumer.

---

## Audit & Backlog Cross-Reference

### Audit Notes

| Entry | Relevance | How Addressed |
|---|---|---|
| Track C (C-01): `src/live/` split into `src/gateway/` + `src/execution/` | DIRECTLY RELEVANT | Feature 4.1 creates `src/gateway/` package. All wire-level infrastructure lives here. `src/execution/` deferred to Feature 4.4. |
| Track C (C-09): `call_soon_threadsafe` scoped exception for kill switch | DIRECTLY RELEVANT | The gateway exposes a `_enqueue_kill_signal()` method using `loop.call_soon_threadsafe()` that sets a dedicated `asyncio.Event`. This is the ONLY permitted use of `call_soon_threadsafe` — all other thread→asyncio crossings use janus. |
| Track C (C-10): `src/core/contracts.py` with `ContractModel` | RELEVANT | Gateway accepts `ContractModel` for subscription management. `to_ibapi_contract()` converts at the wire boundary. |
| Track C (C-12): `ErrorPolicy` / `IBKR_ERROR_POLICIES` in `src/core/errors.py` | DIRECTLY RELEVANT | Gateway's error callback routes through the existing `IBKR_ERROR_POLICIES` dict for severity classification. New error codes discovered during Phase 4 development are added to this dict. |
| Track B (B-001): 8 execution error codes added to `IBKR_ERROR_CLASSIFICATION` | RELEVANT | The 16-code classification table in `src/core/errors.py` covers both data and execution paths. Gateway uses this table; no separate classification logic. |

### Review Backlog

| Item | Relevance | Resolution |
|---|---|---|
| Track C T3: `research.py` backward-compat re-exports after `src/cli/` extraction | DIRECTLY RELEVANT | The CLI extraction pre-task (#28) addresses this. `research.py` retains re-exports of all names imported by existing tests. |
| All other open T2/T3 items | NOT APPLICABLE | Open items concern `correlation.py` coverage, `zipline_portfolio_engine.py` dead code, mypy typing, and `_BAR_SIZE_MINUTES` consolidation — none touch gateway infrastructure. |

### Friction Log

All 3 entries resolved (2026-09-02). None applicable to Feature 4.1.

---

## Glossary

- **IBKRGateway**: The central class managing the TWS/IB Gateway connection lifecycle, EWrapper callback routing, and janus queue bridge.
- **Janus_Queue**: A `janus.Queue` instance providing both synchronous (`sync_q`) and asynchronous (`async_q`) interfaces for cross-thread communication.
- **EReader_Thread**: The ibapi-owned thread that reads raw bytes from the TCP socket and pushes frames to ibapi's internal `queue.Queue`.
- **EClient_Thread**: The thread running `EClient.run()` that decodes frames and invokes EWrapper callbacks, which push structured events onto the janus sync queue.
- **Asyncio_Dispatcher**: The main asyncio event loop consumer that reads from `janus_queue.async_q` and fans out events to registered consumer queues.
- **Consumer**: Any asyncio component that registers an `asyncio.Queue` with the dispatcher to receive filtered gateway events (e.g., bar aggregator, execution manager).
- **LiveContext**: A frozen dataclass bundling shared Phase 4 infrastructure dependencies, constructor-injected into all live-path classes.
- **Heartbeat_Monitor**: An asyncio task within IBKRGateway that detects silent disconnections by monitoring inbound traffic and issuing `reqCurrentTime()` probes.
- **Reconnection_State_Machine**: The connection lifecycle manager handling exponential backoff reconnection with configurable budgets for RTH vs. daily-restart windows.

---

## Requirements

### Requirement 1: CLI Module Extraction Pre-Task

**User Story:** As a developer, I want the `research.py` CLI infrastructure extracted into `src/cli/` before any Phase 4 code is written, so that `live.py` can share utilities without code duplication.

#### Acceptance Criteria

1. THE CLI_Extractor SHALL move the following shared utility functions from `research.py` into `src/cli/shared.py`: `_parse_date()`, `_validate_bar_size()`, `_validate_sec_type()`, `_compute_default_sweep_dates()`, `_build_pipeline()`, `_auto_evaluate_after_sweep()`, `_auto_report_after_sweep()`, `_print_pipeline_summary()`, `_parse_symbols_arg()`, and all module-level constants they reference (including `_DOMAIN`, `_STRATEGY_NAME_PATTERN`, `_CLI_UNSAFE_PATTERN_STR`, `_SYMBOL_PATTERN`, `_MAX_METRICS_COUNT`, `_MIN_NEIGHBORHOOD_PCT`, `_MAX_NEIGHBORHOOD_PCT`).
2. THE CLI_Extractor SHALL move all command handler functions (every `_cmd_*` function), all `_print_*` display helpers, the `_progress_callback` function, `_warn_metadata_orphans`, `_load_and_filter_tracked_contracts`, `_update_contract_group`, `_auto_download_for_sweep`, `_validate_correlation_args`, `_resolve_correlation_dates`, `_execute_correlation_analysis`, `_fmt_float`, `_fmt_pct`, `_fmt_int`, the `_build_parser()` function, and the `main()` function from `research.py` into `src/cli/research/`.
3. THE CLI_Extractor SHALL reduce `research.py` to a thin entry point that imports `main` from `src/cli/research/` and calls it, containing no function definitions other than the `if __name__ == "__main__"` guard and the re-exports specified in criterion 4.
4. THE CLI_Extractor SHALL re-export from `research.py` every name that existing tests import via `from research import X`, so that all current test import paths resolve to the same callable objects without modification to any test file. The re-exported names SHALL include at minimum: `_build_parser`, `_cmd_download`, `_cmd_normalize`, `_cmd_sweep`, `_cmd_sensitivity`, `_cmd_stress_test`, `_cmd_evaluate`, `_cmd_report`, `_cmd_backtest`, `_cmd_pipeline`, `_cmd_correlation`, `_parse_date`, `_validate_bar_size`, `_validate_sec_type`, `_progress_callback`, `_STRATEGY_NAME_PATTERN`, `_auto_evaluate_after_sweep`, `_auto_report_after_sweep`, `_auto_download_for_sweep`, `_print_pipeline_summary`, `_parse_symbols_arg`, `_validate_correlation_args`, `_resolve_correlation_dates`.
5. THE CLI_Extractor SHALL create `src/cli/__init__.py` and `src/cli/research/__init__.py`, each containing an alphabetically sorted `__all__` list that exports every public name intended for cross-package consumption.
6. WHEN the extraction is complete, THE Test_Suite SHALL pass with zero test failures when running the full `pytest` suite, compared against a pre-extraction baseline captured by running `pytest` immediately before the extraction begins. IF any test fails that did not fail in the baseline run, THEN the extraction SHALL be considered incomplete.
7. IF `src/cli/shared.py` imports modules from `src/core/`, `src/data/`, `src/backtest/`, or `src/strategy/`, THEN those imports SHALL comply with the existing dependency DAG defined in the architecture rules — `src/cli/` SHALL NOT import from `src/gateway/` or `src/execution/`.

---

### Requirement 2: LiveContext Dependency Container

**User Story:** As a developer, I want a frozen dataclass bundling shared live-path dependencies, so that Phase 4 classes receive a single injectable container instead of 10+ constructor parameters.

#### Acceptance Criteria

1. THE LiveContext SHALL be a `@dataclass(frozen=True)` defined in `src/core/context.py` containing typed fields for `config` (`SystemConfig`), `janus_queue` (`janus.Queue`), and `request_id_dispenser` (`RequestIdDispenser`), plus placeholder fields for future Phase 4 dependencies (`audit_db_path` typed as `pathlib.Path | None`, `state_db_path` typed as `pathlib.Path | None`, `notifier` typed as `object | None`), where every placeholder field defaults to `None` so that callers are not forced to supply dependencies that do not yet exist.
2. THE LiveContext SHALL be constructor-injected into `IBKRGateway` and all Phase 4 classes that depend on shared infrastructure — no module-level instance, class-level instance, or global singleton of `LiveContext` SHALL exist anywhere in `src/`.
3. WHEN a test constructs a `LiveContext`, THE LiveContext SHALL accept arbitrary objects (including `unittest.mock.MagicMock` or plain stubs) for every field without requiring a live TWS connection, a real SQLite database, or filesystem access.
4. IF any code attempts to assign to a field of an already-constructed `LiveContext` instance, THEN the LiveContext SHALL raise `dataclasses.FrozenInstanceError`.
5. THE LiveContext `__init__` SHALL perform no I/O, no network calls, and no validation beyond standard dataclass field assignment — construction must be a pure, side-effect-free operation.

---

### Requirement 3: Three-Thread Connection Lifecycle (GW-01)

**User Story:** As the live trading system, I want a single persistent asyncio-compatible connection to TWS, so that all live-path components share one authenticated session.

#### Acceptance Criteria

1. THE IBKRGateway SHALL establish a TCP connection to TWS/IB Gateway using `EClient.connect()` with host and port from `config.yaml → ibkr.host` / `ibkr.port`, selecting `ibkr.client_id_paper` when `ibkr.trading_mode` is `"paper"` or `ibkr.client_id_live` when `ibkr.trading_mode` is `"live"`.
2. THE IBKRGateway SHALL run the three-thread model: EReader (ibapi-owned) → EClient.run() (gateway-owned daemon thread) → main asyncio loop, with a janus queue as the sole crossing mechanism from the EClient.run() thread to the asyncio event loop.
3. WHEN `EClient.connect()` returns and `isConnected()` is `True`, THE IBKRGateway SHALL start the `EClient.run()` thread as a daemon thread named `ibapi-msg-loop`.
4. WHEN the `nextValidId()` callback fires, THE IBKRGateway SHALL signal handshake completion to the asyncio caller.
5. IF `nextValidId()` is not received within `ibkr.heartbeat_timeout_sec` seconds, or the `ibapi-msg-loop` thread cannot be created, THEN THE IBKRGateway SHALL raise `IBKRConnectionError`, disconnect the TCP socket via `EClient.disconnect()`, and join the `ibapi-msg-loop` thread with a bounded timeout of 5 seconds before returning.
6. WHEN connecting, THE IBKRGateway SHALL use `asyncio.to_thread()` to wrap the blocking `EClient.connect()` call — the ONLY permitted use of `asyncio.to_thread()` in the gateway.
7. WHEN connected, THE IBKRGateway SHALL log the TWS server version at INFO level via `self.serverVersion()` with the `[SYSTEM.CORE]` domain tag.
8. IF the TWS server version is below `MIN_SUPPORTED_SERVER_VERSION`, THEN THE IBKRGateway SHALL log at CRITICAL level, disconnect the TCP socket, and raise `IBKRConnectionError`.
9. IF `EClient.connect()` raises an exception or returns with `isConnected()` equal to `False`, THEN THE IBKRGateway SHALL raise `IBKRConnectionError` wrapping the original exception in its `original_error` attribute, and disconnect the TCP socket before returning.

---

### Requirement 4: Janus Queue Bridge (GW-02)

**User Story:** As the live trading system, I want all inbound TWS events routed through a janus queue to the asyncio event loop, so that thread safety is guaranteed without shared mutable state.

#### Acceptance Criteria

1. THE IBKRGateway SHALL create a single `janus.Queue` instance during construction, used as the sole crossing mechanism from the EClient thread to the asyncio event loop.
2. WHEN an EWrapper callback fires on the EClient thread, THE IBKRGateway SHALL push a structured event dict onto `janus_queue.sync_q` via `sync_q.put()` — the IBKRGateway SHALL NOT call `asyncio.Queue.put()`, `asyncio.run_coroutine_threadsafe()`, or `loop.call_soon_threadsafe()` for normal data flow from the EClient thread.
3. THE Asyncio_Dispatcher SHALL consume events from `janus_queue.async_q` via `await async_q.get()` in a dedicated asyncio task running on the main event loop, processing events sequentially in arrival order.
4. THE IBKRGateway SHALL define typed event dicts for each EWrapper callback category: connection events (connected, connectionClosed, nextValidId), error events, order status events (orderStatus, openOrder, openOrderEnd), market data events (tickPrice, tickSize, historicalData, historicalDataEnd), position events (position, positionEnd), account events, and contract detail events (contractDetails, contractDetailsEnd). Each event dict SHALL include a `"type"` key containing the event category string and a `"timestamp"` key containing the UTC time of event creation.
5. THE IBKRGateway SHALL preserve the exact EWrapper callback signatures from the vendored ibapi: `error(self, reqId, errorTime, errorCode, errorString, advancedOrderRejectJson="")`, `tickPrice(self, reqId, tickType, price, attrib)`, `tickSize(self, reqId, tickType, size)`, `historicalData(self, reqId, bar)`, `connectionClosed(self)`, `nextValidId(self, orderId)`, and all other overridden callbacks — no parameter additions, removals, or type changes.
6. WHERE `config.yaml → logging.level` is `"DEBUG"`, THE IBKRGateway SHALL validate each event dict via its corresponding Pydantic model before pushing to janus. WHERE the logging level is any other value, THE IBKRGateway SHALL skip Pydantic validation on the inbound path and push the event dict directly.
7. THE IBKRGateway SHALL NOT access any shared mutable state from the EClient thread other than the janus sync_q — no writes to asyncio primitives, no mutations to dispatcher data structures, and no reads of asyncio-owned state from the EClient thread.

---

### Requirement 5: Outbound Call Interface (GW-03, GW-07)

**User Story:** As the execution manager, I want to call TWS API methods (placeOrder, cancelOrder, reqMktData) from the asyncio thread, so that I can submit orders and manage subscriptions without thread-safety concerns.

#### Acceptance Criteria

1. THE IBKRGateway SHALL expose async methods for outbound TWS calls: `place_order(order_id, contract, order)`, `cancel_order(order_id, order_cancel)`, `request_market_data(req_id, contract, generic_tick_list, snapshot, regulatory_snapshot)`, `cancel_market_data(req_id)`, `request_positions()`, `request_open_orders()`, `request_current_time()`, and `request_global_cancel(order_cancel)`.
2. WHEN an outbound method is called, THE IBKRGateway SHALL invoke the corresponding `EClient` method directly from the asyncio thread without wrapping in `asyncio.to_thread()` — thread-safe via ibapi's `Connection.lock` which serializes all `sendMsg()` calls.
3. THE IBKRGateway SHALL accept a rate limiter dependency conforming to a `RateLimiterProtocol` (with an async `acquire()` method) as an optional constructor parameter. WHEN a rate limiter is provided, each outbound method SHALL `await rate_limiter.acquire()` before invoking the EClient method. WHEN no rate limiter is provided, THE IBKRGateway SHALL invoke EClient methods directly without throttling.
4. IF the gateway's connection state is not `CONNECTED` when an outbound method is called, THEN THE IBKRGateway SHALL raise `IBKRConnectionError` without invoking the EClient method.
5. WHEN `place_order()` is called, THE IBKRGateway SHALL log the order_id, contract symbol, action, and order type at INFO level with domain tag `[SYSTEM.CORE]` before invoking `EClient.placeOrder()`.

---

### Requirement 6: Dual-Process Live/Paper Mode (GW-04)

**User Story:** As an operator, I want to run separate live and paper processes simultaneously with full isolation, so that paper trading activity cannot affect my live positions.

#### Acceptance Criteria

1. THE IBKRGateway SHALL select `client_id_live` or `client_id_paper` from `SystemConfig.ibkr` based on the value of `ibkr.trading_mode` — `"live"` maps to `client_id_live`, `"paper"` maps to `client_id_paper`.
2. THE IBKRGateway SHALL resolve all file paths (state DB, audit DB, log directory, kill switch lockfile) from `SystemConfig` fields — no hardcoded file paths or directory names anywhere in the gateway module.
3. WHEN two processes run simultaneously (one with `trading_mode: "live"`, one with `trading_mode: "paper"`), each IBKRGateway instance SHALL operate with fully isolated state: separate janus queue instances, separate consumer registrations, separate connection lifecycles, and separate client IDs such that IBKR treats them as independent API connections.
4. THE IBKRGateway SHALL include `trading_mode` (the literal string `"live"` or `"paper"`) in all structured log messages at INFO level or above, as a field in the log record, enabling forensic disambiguation of interleaved log output from concurrent processes.
5. IF `client_id_live` equals `client_id_paper` in the loaded `SystemConfig`, THEN the system SHALL reject the configuration at startup by raising `ConfigurationError` before any socket connection is attempted.

---

### Requirement 7: Reconnection with Exponential Backoff (GW-05, GW-09)

**User Story:** As the live trading system, I want automatic reconnection with exponential backoff after unexpected disconnections and during the daily TWS restart window, so that the system recovers without operator intervention.

#### Acceptance Criteria

1. WHEN the `connectionClosed()` callback fires and the disconnect was not initiated by `IBKRGateway.disconnect()` or `shutdown()`, THE IBKRGateway SHALL transition connection state to `RECONNECTING` and enter the reconnection state machine.
2. THE Reconnection_State_Machine SHALL attempt reconnection with exponential backoff delays of 1s, 2s, 4s, 8s, 15s (5 attempts, 30s cumulative budget) for unexpected disconnects occurring outside the TWS daily restart window.
3. WHERE the current time (converted to US/Eastern) falls within the TWS daily restart window (configurable `daily_restart_window_start` and `daily_restart_window_end`, defaults 23:40 and 00:05 US/Eastern), THE Reconnection_State_Machine SHALL use an extended reconnection budget of `daily_restart_tolerance_minutes` (configurable, default 10 minutes), repeating the 1s→2s→4s→8s→15s backoff sequence cyclically until either connection succeeds or the extended budget is exhausted.
4. WHEN reconnection succeeds, THE IBKRGateway SHALL transition connection state to `CONNECTED`, re-subscribe all previously active market data subscriptions by replaying the stored (req_id, contract, parameters) tuples, and emit a reconnection event to all registered consumers via the janus queue.
5. IF the applicable reconnection budget (30s for unexpected disconnects, extended budget for daily restart window) is exhausted without a successful connection, THEN THE IBKRGateway SHALL emit a CRITICAL-severity event (type: `"tws_fatal_disconnect"`) onto the janus queue for the notification subsystem, transition connection state to `DISCONNECTED`, and enter a global safety pause state where all signal processing is halted but existing positions are preserved.
6. WHILE connection state is `RECONNECTING`, THE IBKRGateway SHALL preserve all consumer registrations and market data subscription metadata in memory — consumers SHALL NOT be deregistered, and subscription records SHALL NOT be cleared.
7. THE IBKRGateway SHALL use `asyncio.to_thread(EClient.connect, host, port, client_id)` for each reconnection attempt to avoid blocking the asyncio event loop during the TCP handshake.
8. THE IBKRGateway SHALL track connection state via an enum with exactly four members: `DISCONNECTED`, `CONNECTING`, `CONNECTED`, `RECONNECTING` — all state transitions SHALL be logged at INFO level with domain tag `[SYSTEM.CORE]`, including previous state and new state.

---

### Requirement 8: Consumer Registration and Fan-Out (GW-06)

**User Story:** As a live-path component (bar aggregator, execution manager, drift monitor), I want to register an asyncio.Queue with the gateway dispatcher, so that I receive only the events relevant to my contract subscriptions.

#### Acceptance Criteria

1. THE Asyncio_Dispatcher SHALL maintain a registry of consumers, where each consumer is identified by a unique string name (1 to 64 characters, matching pattern `[a-z][a-z0-9_]*`) and associated with an `asyncio.Queue` instance provided at registration time.
2. WHEN a consumer registers, THE Asyncio_Dispatcher SHALL associate it with a set of one or more event type filter strings (e.g., `"tick_price"`, `"order_status"`, `"error"`) that determine which events are delivered to that consumer's queue.
3. WHEN an event arrives from `janus_queue.async_q`, THE Asyncio_Dispatcher SHALL iterate over all registered consumers and enqueue the event (via `queue.put_nowait()`) to every consumer whose filter set includes the event's `"type"` value.
4. THE Asyncio_Dispatcher SHALL support runtime registration and deregistration of consumers without stopping or restarting the dispatch loop task — registration adds the consumer to the active registry immediately, deregistration removes it and no further events are delivered to that consumer.
5. IF a consumer's bounded `asyncio.Queue` is full when the dispatcher attempts `put_nowait()`, THEN THE Asyncio_Dispatcher SHALL log a WARNING with the consumer name, event type, and current queue size, and drop the event for that consumer only — delivery to all other registered consumers SHALL proceed unaffected.
6. IF a consumer attempts to register with a name that already exists in the registry, THEN THE Asyncio_Dispatcher SHALL raise `ValueError` without modifying the existing registration.
7. THE Asyncio_Dispatcher SHALL NOT filter events by contract symbol or `reqId` at the fan-out level — contract-level routing is the responsibility of downstream consumers. The dispatcher filters solely by event type string.
8. WHEN a consumer registers with event type filter strings, THE Asyncio_Dispatcher SHALL validate each filter string against the closed set of known event types (the same set enforced by Property 9). IF any filter string is not in the closed set, THEN THE Asyncio_Dispatcher SHALL raise `ValueError` listing the unknown filter strings — fail-fast at registration time rather than silently receiving zero events.

---

### Requirement 9: IBKR Error Classification and Routing (GW-10)

**User Story:** As the gateway, I want every IBKR error code classified into fatal, transient, or informational severity, so that downstream components can take appropriate action.

#### Acceptance Criteria

1. WHEN the `error()` EWrapper callback fires, THE IBKRGateway SHALL classify the error code using `IBKR_ERROR_POLICIES` from `src/core/errors.py` and extract the `ErrorPolicy` object (containing `severity`, `max_retries`, `backoff_seconds`, `action`, and `alert_level` fields).
2. THE IBKRGateway SHALL construct a structured error event dict containing: `req_id` (int), `error_code` (int), `error_string` (str), `error_time` (int, epoch seconds from ibapi's `errorTime` parameter), `severity` (str, from classification), `error_policy` (the full `ErrorPolicy` object), `advanced_order_reject_json` (str, from ibapi's `advancedOrderRejectJson` parameter, empty string if absent), and `timestamp` (UTC datetime, gateway-generated).
3. THE IBKRGateway SHALL push the error event onto the janus queue for downstream consumption, including for fatal errors that also trigger reconnection — the janus push and the reconnection trigger are independent actions that both execute.
4. WHEN the error code is not present in `IBKR_ERROR_POLICIES`, THE IBKRGateway SHALL apply the fallback rule: code < 2000 → severity `"fatal"` with `ErrorPolicy(severity="fatal", action="raise", alert_level="CRITICAL")`, code ≥ 2000 → severity `"informational"` with `ErrorPolicy(severity="informational", action="log", alert_level="INFO")`.
5. WHEN a fatal error with `reqId == -1` (global/connection-level) is received AND the gateway is in `CONNECTED` state, THE IBKRGateway SHALL trigger the reconnection state machine, UNLESS the error code has `action="halt"` in its `ErrorPolicy` (e.g., code 326 client ID conflict, code 10147 OrderId collision), in which case the gateway SHALL log CRITICAL and disconnect without entering the reconnection loop.
6. THE IBKRGateway SHALL log every error at the severity-mapped log level: fatal → `logging.ERROR`, transient → `logging.WARNING`, informational → `logging.INFO`. Each log entry SHALL include `req_id`, `error_code`, `severity`, and `error_string`.
7. WHEN a non-fatal error with `reqId == -1` is received (transient or informational global error), THE IBKRGateway SHALL log the error and push the event to the janus queue without triggering reconnection or any other side effect.

---

### Requirement 10: Heartbeat Monitor and Dead-Man's Switch (GW-11)

**User Story:** As the live trading system, I want continuous monitoring of the TWS connection health, so that silent disconnections are detected within the heartbeat timeout.

#### Acceptance Criteria

1. WHILE the IBKRGateway is in `CONNECTED` state, THE Heartbeat_Monitor SHALL track the UTC timestamp of the most recent inbound event from ibapi (any EWrapper callback that pushes an event to the janus queue, including `currentTime()` responses).
2. THE Heartbeat_Monitor SHALL run as a dedicated asyncio task that wakes every `heartbeat_timeout_sec / 2` seconds (default: every 5.0s with a 10s timeout), where `heartbeat_timeout_sec` is read from `config.yaml → ibkr.heartbeat_timeout_sec`.
3. IF no inbound event has been received for `heartbeat_timeout_sec / 2` seconds since the last tracked timestamp (passive phase), THEN THE Heartbeat_Monitor SHALL send an active `reqCurrentTime()` probe to TWS. The ibapi `reqCurrentTime()` method takes no parameters — no request ID is allocated for this probe. The response is identified by the `currentTime()` callback event type, not by request ID.
4. IF no inbound event (including the `currentTime()` response) is received within the remaining `heartbeat_timeout_sec / 2` seconds after the probe was sent (active phase), THEN THE Heartbeat_Monitor SHALL declare the connection dead and trigger the reconnection state machine.
5. WHEN the heartbeat declares the connection dead, THE Heartbeat_Monitor SHALL log at WARNING level with the elapsed silence duration in seconds and emit a heartbeat-timeout event dict (type `"heartbeat_timeout"`, containing `last_event_timestamp`, `silence_duration_seconds`, and `timestamp`) to the janus queue for downstream consumers.
6. THE Heartbeat_Monitor SHALL reset its tracking timestamp on every inbound event pushed to the janus queue — both data events (ticks, bars) and administrative callbacks (error, currentTime, connectionClosed) count as inbound activity.
7. WHILE the IBKRGateway is in `DISCONNECTED` or `RECONNECTING` state, THE Heartbeat_Monitor task SHALL suspend its check loop without consuming CPU. The task SHALL resume monitoring automatically when the gateway transitions back to `CONNECTED` state after reconnection.
8. WHEN the IBKRGateway's `disconnect()` method is called (intentional disconnect), THE Heartbeat_Monitor task SHALL be cancelled and not trigger a false dead-connection declaration.

---

### Requirement 11: Kill Switch Emergency Path

**User Story:** As the risk management layer, I want the ability to bypass janus queue backpressure for kill switch signals, so that emergency liquidation is never blocked by a full queue.

#### Acceptance Criteria

1. THE IBKRGateway SHALL expose a `_enqueue_kill_signal()` method that uses `loop.call_soon_threadsafe()` to set a dedicated `asyncio.Event` named `kill_switch_event`. This method SHALL be callable from any thread (ibapi callback thread, signal handler, or the asyncio thread itself).
2. THE `_enqueue_kill_signal()` method SHALL be the ONLY use of `loop.call_soon_threadsafe()` in the entire codebase outside of this single function — all other thread→asyncio crossings use janus.
3. WHEN `kill_switch_event` is set AND the gateway is in `CONNECTED` state, THE IBKRGateway SHALL call `reqGlobalCancel()` and set an internal flag that causes all subsequent outbound call methods (`place_order`, `cancel_order`, `request_market_data`, etc.) to raise or return immediately without transmitting to TWS.
4. THE `_enqueue_kill_signal()` method SHALL contain no shared state mutation beyond setting the `asyncio.Event` — no complex logic, no dict writes, no counter increments.
5. IF `_enqueue_kill_signal()` is called multiple times, THE IBKRGateway SHALL treat subsequent calls as no-ops — the `asyncio.Event` is already set and `reqGlobalCancel()` is not re-issued.
6. IF `_enqueue_kill_signal()` is called while the gateway is in `DISCONNECTED` or `RECONNECTING` state, THE IBKRGateway SHALL set the `kill_switch_event` flag (preventing future outbound calls and reconnection attempts) but SHALL NOT call `reqGlobalCancel()` since no TCP connection exists.
7. WHEN `kill_switch_event` is set, THE IBKRGateway SHALL push a kill-switch-activation event dict (type `"kill_switch_activated"`, containing `timestamp` and `source_thread`) onto the janus queue — IF the queue is accessible — so that downstream consumers (execution manager, strategies, drift monitor) can react to the emergency. IF the janus queue is closed or unavailable, the `asyncio.Event` bypass (criterion 1) remains the primary notification path.

---

### Requirement 12: Graceful Disconnect

**User Story:** As the shutdown sequence, I want a clean disconnect that drains the janus queue and joins the ibapi thread, so that no events are lost during shutdown.

#### Acceptance Criteria

1. WHEN `disconnect()` is called, THE IBKRGateway SHALL set an internal `_intentional_disconnect` flag to suppress reconnection-trigger behavior in the `connectionClosed()` callback.
2. THE IBKRGateway SHALL call `EClient.disconnect()` to close the TCP socket.
3. THE IBKRGateway SHALL join the `ibapi-msg-loop` thread with a 5-second timeout. IF the thread does not terminate within 5 seconds, THE IBKRGateway SHALL log at WARNING level with the thread name and proceed without blocking further (thread is daemon, will be cleaned up at process exit).
4. THE IBKRGateway SHALL drain remaining events from the janus async queue by reading until the queue is empty, with a maximum drain duration of 2 seconds to prevent indefinite blocking. Drained events are discarded.
5. THE IBKRGateway SHALL reset internal tracking state to initial values: clear the active request ID set, clear subscription metadata, clear consumer registrations, and transition the connection state enum to `DISCONNECTED`.
6. THE IBKRGateway SHALL support the async context manager protocol (`__aenter__` / `__aexit__`) for use with `async with`, where `__aenter__` calls `connect()` and `__aexit__` calls `disconnect()`.
7. IF `disconnect()` is called when the gateway is already in `DISCONNECTED` state, THE IBKRGateway SHALL return immediately as a no-op without logging warnings or raising errors.
8. THE IBKRGateway SHALL execute the disconnect steps in order: set flag (step 1) → close socket (step 2) → join thread (step 3) → drain queue (step 4) → reset state (step 5). The cancel of the Heartbeat_Monitor task (per Requirement 10, criterion 8) SHALL occur before the socket close.

---

### Requirement 13: `live.py` Entry Point Skeleton

**User Story:** As an operator, I want a `live.py` entry point that loads config, initializes logging, and starts the asyncio event loop, so that the live trading system has a launchable process.

#### Acceptance Criteria

1. THE `live.py` entry point SHALL accept a `--config` CLI argument and resolve the configuration file path via `resolve_config_path()` using the 3-tier resolution hierarchy (`--config` flag → `CONFIG_PATH` environment variable → `./config/config.yaml`), then load and validate via `load_and_validate_config()`, exiting with code 1 if validation fails.
2. THE `live.py` entry point SHALL call `configure_logging()` immediately after config validation succeeds and before any other operation, passing `log_dir`, `level`, `max_mb`, and `retention_days` from the validated `SystemConfig`.
3. WHEN the `live.py` process starts, THE `live.py` entry point SHALL check for the existence of the `.kiro/KILLSWITCH_{MODE}` lockfile (where `{MODE}` is `LIVE` or `PAPER` matching `config.yaml → ibkr.trading_mode`) and refuse to start by logging a CRITICAL message and exiting with code 1 if the lockfile exists.
4. THE `live.py` entry point SHALL create a single `asyncio` event loop via `asyncio.run()` and run the gateway lifecycle coroutine within it, using the platform-default event loop policy (ProactorEventLoop on Windows, SelectorEventLoop on Linux).
5. THE `live.py` entry point SHALL register handlers for `SIGINT` and `SIGTERM` via `signal.signal()` before entering the event loop, where each handler initiates the graceful shutdown sequence and the process exits with code 0 on clean shutdown.
6. THE `live.py` entry point SHALL import shared utilities (date parsing, bar-size validation) from `src/cli/shared.py` (post-extraction per spec_phase_issues #28) and SHALL NOT duplicate any function already defined in that module.
7. IF `load_and_validate_config()` or `configure_logging()` raises an unhandled exception, THEN THE `live.py` entry point SHALL exit with code 1 without opening any network socket or TWS connection.

---

### Requirement 14: `@pytest.mark.requires_tws` Test Infrastructure

**User Story:** As a developer, I want a test infrastructure that skips live-connection tests by default and enables them via a CLI flag, so that all gateway logic is testable without TWS running.

#### Acceptance Criteria

1. THE Test_Infrastructure SHALL register a `requires_tws` pytest marker in `pyproject.toml` under `[tool.pytest.ini_options] markers` with a description indicating it requires a live TWS/IB Gateway connection.
2. THE Test_Infrastructure SHALL register a `--run-tws` pytest CLI option in `conftest.py` via `pytest_addoption`, following the same pattern as the existing `--run-live` option.
3. WHEN `--run-tws` is not passed on the CLI AND the `TWS_HOST` environment variable is not set, THE Test_Infrastructure SHALL automatically skip all `requires_tws`-marked tests at collection time via `pytest_collection_modifyitems`, with a skip reason message stating that `--run-tws` or `TWS_HOST` must be provided.
4. WHEN either `--run-tws` is passed OR `TWS_HOST` is set to a non-empty value, THE Test_Infrastructure SHALL execute all `requires_tws`-marked tests without skipping.
5. THE Test_Infrastructure SHALL create the directory `tests/integration/gateway/` with an `__init__.py` file, separate from `tests/unit/gateway/`, for housing live-connection integration tests.
6. THE Test_Infrastructure SHALL follow the mock-first pattern established by `ResearchClient`: unit tests in `tests/unit/gateway/` mock `EClient` methods and inject synthetic callback data via the janus queue, requiring no live TWS connection.

---

### Requirement 15: Gateway Package Structure

**User Story:** As a developer, I want the gateway code organized in `src/gateway/` with clear module responsibilities, so that the architecture matches the project layout in `architecture.md`.

#### Acceptance Criteria

1. THE Gateway_Package SHALL create `src/gateway/__init__.py` with an `__all__` list that includes all public names re-exported for cross-package consumption, alphabetically sorted, matching the convention used by `src/core/__init__.py` and `src/strategy/__init__.py`.
2. THE Gateway_Package SHALL create `src/gateway/gateway.py` as the sole module containing the `IBKRGateway` class responsible for TWS socket connection, janus queue bridge, and reconnection logic.
3. THE Gateway_Package SHALL NOT import from `src/backtest/` or `src/execution/`, enforced by adding a `[[tool.importlinter.contracts]]` entry in `pyproject.toml` with `source_modules = ["src.gateway"]` and `forbidden_modules` including `["src.backtest", "src.execution"]`.
4. THE Gateway_Package SHALL use `logging.getLogger(__name__)` in every module and include `domain` extra field set to `"[SYSTEM.CORE]"` in every log call, consistent with the domain tag table in `product_requirements.md` §3.
5. WHEN adding `src/gateway/gateway.py`, THE Gateway_Package SHALL update the Ruff per-file-ignores in `pyproject.toml` to grant `src/gateway/gateway.py` the `TID252` exception for `socket` error handling (replacing the current `src/live/gateway.py` entry if applicable).

---

## Design-Phase Notes

The following items were identified during the requirements analysis phase and are deferred to `design.md` for resolution. They do not require requirements changes but must be addressed in the technical design.

### DN-1: Janus Queue Depth Monitoring (P-2)
The janus queue uses unbounded mode (justified by ibapi's bursty callback pattern). The design SHALL include a periodic queue depth check (e.g., every 10 seconds) that logs WARNING if the queue exceeds a configurable threshold (default: 10,000 items). This is a monitoring concern, not a functional requirement.

### DN-2: Minimum `heartbeat_timeout_sec` Validator (F-2)
The two-phase heartbeat monitor divides `heartbeat_timeout_sec` by 2. The current Pydantic validator allows `ge=1`, which means each phase could be 0.5 seconds — dangerously tight. The design SHALL tighten `IBKRConfig.heartbeat_timeout_sec` to `ge=4` (minimum 2 seconds per phase) to prevent false dead-connection declarations from GC pauses or transient load spikes.

### DN-3: Production-Mode Event Schema Assertion (F-4)
Property 9 requires every event dict to contain `"type"` and `"timestamp"` keys. In DEBUG mode, full Pydantic validation catches violations. In production mode, validation is skipped for performance. The design SHALL add a lightweight assertion (`assert "type" in event and "timestamp" in event`) on the EClient thread before `sync_q.put()` — approximately 10ns overhead per event — to catch programming errors (missing key in a new EWrapper override) without full Pydantic cost.

### DN-4: ErrorPolicy Action-to-Behavior Mapping (F-5)
The `ErrorPolicy.action` field accepts any string. The gateway's error handler uses `severity` for log level and `action` for routing decisions (Req 9 AC5 differentiates `action="halt"` from others). The design SHALL formalize the complete action→behavior mapping: `"log"` → push to janus only, `"raise"` → push to janus + trigger reconnection (if fatal + reqId==-1), `"halt"` → push to janus + disconnect without reconnection, `"retry"` → push to janus + schedule retry with backoff, `"truncate_and_resubmit"` → push to janus + notify execution manager.

### DN-5: `advancedOrderRejectJson` Sanitization for Dashboard (S-4)
The `advancedOrderRejectJson` string from ibapi's `error()` callback is included raw in the error event dict and logged to JSON lines. This is acceptable for structured log files. When Feature 6.2 (Dashboard) renders error events in the UI, the string MUST be HTML-escaped to prevent log injection. This is a Feature 6.2 concern, not a Feature 4.1 concern.

### DN-6: Consumer Fan-Out Optimization Threshold (P-1)
The dispatcher iterates all registered consumers per event (O(N) scan). At the current scale (10-15 consumers, <1000 events/sec), this is sub-microsecond. If the consumer count grows past 50, the design SHOULD consider an inverted index (event_type → consumer set) for O(1) lookup per consumer. Not needed for initial implementation.

### DN-7: Graceful Disconnect Event Processing Order (F-3)
During graceful disconnect, the janus queue is drained and events are discarded (Req 12, AC4). The shutdown sequence (Feature 5.5) is responsible for ensuring all pending fills are processed by the execution manager BEFORE `gateway.disconnect()` is called. Feature 4.1's drain is a safety cleanup, not a data-preservation step. Feature 5.5's spec MUST address the ordered shutdown sequence.

---

## Non-Functional Requirements

### NFR-1: Cross-Platform Compatibility

THE IBKRGateway SHALL operate on both Windows and Linux without OS-specific code paths. All path construction SHALL use `pathlib.Path`. Graceful shutdown SHALL use `signal.signal()` for `SIGINT`/`SIGTERM` (portable). No Windows-only (`CTRL_C_EVENT`) or Unix-only (`os.fork()`, `SIGUSR1`) constructs.

### NFR-2: Thread Safety

THE IBKRGateway SHALL enforce strict thread boundaries: inbound data flows through janus queue only. No `asyncio.Queue.put()` from the ibapi thread. No `threading.Lock` or `threading.Event` for cross-thread synchronization (exception: `RequestIdDispenser`'s atomic counter per spec_phase_issues #13). No shared mutable state accessed from both threads without janus as intermediary.

### NFR-3: Connection Establishment Performance

THE IBKRGateway SHALL complete the connection handshake (connect + nextValidId) within `heartbeat_timeout_sec` (default 10s). Connection failures SHALL be detected within 2× this timeout.

### NFR-4: Event Throughput

THE Asyncio_Dispatcher SHALL process inbound janus events with sub-millisecond dispatch latency per event under normal load (< 100 events/second). Back-pressure from slow consumers SHALL NOT stall the dispatch loop.

### NFR-5: Memory Safety

THE IBKRGateway SHALL not accumulate unbounded state. The janus queue SHALL use the default unbounded mode (ibapi's bursty callback pattern makes bounded queues risky for data loss). Consumer queues SHALL be bounded (configurable, default 10000) with overflow logged and dropped.

### NFR-6: Testability

ALL gateway logic SHALL be testable without a live TWS connection. EClient methods SHALL be mockable via constructor injection. Events SHALL be injectable directly into `janus_queue.sync_q` for integration testing. The `@pytest.mark.requires_tws` infrastructure SHALL gate all live-connection tests.

### NFR-7: Logging Compliance

THE IBKRGateway SHALL use structured logging via `logging.getLogger(__name__)` with `domain` extra field. No `print()` statements. All connection lifecycle events logged at INFO. All errors logged at severity-appropriate level. Trading mode included in log context.

---

## Edge Cases & Failure Modes

### EC-1: Connection Refused
WHEN `EClient.connect()` fails because TWS is not running, THE IBKRGateway SHALL raise `IBKRConnectionError` with a diagnostic message including host, port, and client_id. The ibapi library swallows `socket.error` internally and calls `wrapper.error(502)` followed by `self.disconnect()` — the gateway detects failure via `isConnected() == False` after the call.

### EC-2: Client ID Conflict
WHEN TWS rejects the connection because the client_id is already in use (error code 326), THE IBKRGateway SHALL classify this as fatal, log CRITICAL, and NOT enter the reconnection loop. Operator must resolve the conflict.

### EC-3: Handshake Timeout
IF `nextValidId()` is not received within the handshake timeout, THE IBKRGateway SHALL disconnect the socket, join the message-loop thread, and raise `IBKRConnectionError`.

### EC-4: Unexpected `connectionClosed()` During Active Request
WHEN `connectionClosed()` fires while requests are in-flight, THE IBKRGateway SHALL push a disconnect event to janus and enter the reconnection state machine. Active request IDs are preserved for replay after reconnection.

### EC-5: `connectionClosed()` During Intentional Disconnect
WHEN `connectionClosed()` fires during the gateway's own `disconnect()` sequence, THE IBKRGateway SHALL suppress the event (the `_intentional_disconnect` flag prevents poison-pill propagation).

### EC-6: TWS Daily Restart (23:45 ET)
WHEN disconnected during the daily restart window (23:40–00:05 US/Eastern), THE Reconnection_State_Machine SHALL use the extended tolerance budget instead of the 30s RTH budget. Time conversion to UTC SHALL use proper timezone-aware arithmetic.

### EC-7: Rapid Reconnect-Disconnect Cycles
IF the gateway connects and immediately disconnects repeatedly, THE Reconnection_State_Machine SHALL respect the backoff schedule. After budget exhaustion, it SHALL NOT retry further until explicitly reset.

### EC-8: Janus Queue Overflow — Consumer Backpressure
IF a consumer's bounded asyncio.Queue is full, THE Asyncio_Dispatcher SHALL log WARNING with consumer name and event type, drop the event for that consumer, and continue dispatching to other consumers.

### EC-9: EWrapper Callback Exception
IF an EWrapper callback override raises an unexpected exception, THE IBKRGateway SHALL log ERROR with the exception details and continue processing — it SHALL NOT crash the EClient.run() thread. (Note: the callback runs on the EClient thread, so the exception must be caught locally.)

### EC-10: Server Version Below Minimum
IF `self.serverVersion()` returns a value below `MIN_SUPPORTED_SERVER_VERSION` (176), THE IBKRGateway SHALL log CRITICAL with the version mismatch, disconnect, and raise `IBKRConnectionError`.

### EC-11: Kill Switch During Reconnection
IF `_enqueue_kill_signal()` is called while the gateway is in `RECONNECTING` state, THE IBKRGateway SHALL set the kill switch event, abort the reconnection loop, and NOT attempt any further connections.

### EC-12: Multiple Simultaneous Connect Calls
IF `connect()` is called while already in `CONNECTED`, `CONNECTING`, or `RECONNECTING` state, THE IBKRGateway SHALL raise `IBKRConnectionError` rather than creating duplicate connections. During `RECONNECTING`, the reconnection state machine owns the connection lifecycle — external callers must not interfere.

---

## Acceptance Criteria — Correctness Properties

These properties encode testable invariants suitable for property-based testing.

### Property 1: Thread Boundary Integrity
FOR ALL inbound events pushed by EWrapper callbacks, the event SHALL appear on `janus_queue.sync_q` (sync side) and subsequently on `janus_queue.async_q` (async side) with identical content. No event SHALL be modified between the sync push and async consumption.

### Property 2: Consumer Fan-Out Completeness
FOR ALL events dispatched through the Asyncio_Dispatcher, every registered consumer whose filter set includes the event type SHALL receive exactly one copy of the event. No consumer SHALL receive events outside its filter set.

### Property 3: Connection State Machine Validity
THE IBKRGateway's connection state SHALL transition only through valid paths: `DISCONNECTED → CONNECTING → CONNECTED`, `CONNECTED → RECONNECTING → CONNECTING → CONNECTED`, `CONNECTED → DISCONNECTED` (intentional), `RECONNECTING → DISCONNECTED` (budget exhausted). No other state transitions SHALL occur.

### Property 4: Reconnection Backoff Monotonicity
FOR ALL reconnection attempts within a single reconnection cycle, the delay between attempts SHALL be monotonically non-decreasing (1s, 2s, 4s, 8s, 15s). The cumulative delay SHALL NOT exceed the active budget (30s for RTH, configurable for daily restart).

### Property 5: Error Classification Determinism
FOR ALL IBKR error codes, `IBKR_ERROR_POLICIES[code].severity` SHALL return the same classification on every invocation. The fallback rule (code < 2000 → fatal, code ≥ 2000 → informational) SHALL be applied consistently for unclassified codes.

### Property 6: Graceful Disconnect Idempotency
Calling `disconnect()` multiple times on the same `IBKRGateway` instance SHALL be safe and produce no errors. The second and subsequent calls SHALL be no-ops.

### Property 7: Kill Switch Bypass Guarantee
WHEN `_enqueue_kill_signal()` is called, the `kill_switch_event` SHALL be set regardless of the janus queue's backpressure state (full, empty, or closed). The event SHALL propagate to the asyncio loop within one event loop iteration.

### Property 8: Consumer Registration/Deregistration Atomicity
Registering or deregistering a consumer SHALL NOT cause the dispatcher to miss, duplicate, or corrupt any event currently in the dispatch pipeline. The operation SHALL take effect on the next dispatch cycle.

### Property 9: Event Dict Schema Consistency
FOR ALL events pushed to the janus queue, the event dict SHALL contain a `"type"` key with a string value from a closed set of known event types, and a `"timestamp"` key with a UTC-aware datetime value. No event SHALL be pushed without these two fields.

### Property 10: Subscription State Preservation Across Reconnection
FOR ALL market data subscriptions active before a disconnect, THE IBKRGateway SHALL re-issue the corresponding `reqMktData()` calls after successful reconnection. The set of active subscriptions after reconnection SHALL equal the set before disconnection (minus any subscriptions explicitly cancelled during the outage).

### Property 11: CLI Extraction Backward Compatibility
FOR ALL names previously importable via `from research import X` before the extraction, the same import statement SHALL succeed after extraction and resolve to the same function/class object.

### Property 12: Round-Trip Event Serialization
FOR ALL structured event dicts constructed by EWrapper callbacks, serializing to JSON and deserializing back SHALL produce an equivalent dict. This ensures events can be persisted to audit logs without data loss.
