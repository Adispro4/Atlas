# Implementation Plan: TWS Gateway & Janus Bridge (Feature 4.1)

## Overview

Leaf-first implementation of the TWS Gateway & Janus Bridge, the foundational live-path infrastructure connecting the trading system to Interactive Brokers via ibapi. Layer 0 handles zero-gateway-dependency prerequisites: extracting `research.py` CLI infrastructure into `src/cli/`, updating `IBKRConfig` with reconnection fields and validators, adding `@pytest.mark.requires_tws` test infrastructure, and updating `pyproject.toml` import-linter/Ruff rules. Layer 1 creates the leaf modules that the gateway depends on — `LiveContext` frozen dataclass, `src/gateway/` package scaffold with `ConnectionState` enum, `RateLimiterProtocol`, `KNOWN_EVENT_TYPES` frozenset, Pydantic event models, and internal data classes. Layer 2 builds the `IBKRGateway` core — constructor (EWrapper+EClient dual-inheritance, LiveContext injection), all 16+ EWrapper callback overrides pushing structured event dicts to `janus_queue.sync_q`, IBKR error classification routing, connection lifecycle (`connect()` with `asyncio.to_thread()`, `nextValidId` handshake, server version check), and graceful `disconnect()` with idempotency. Layer 3 implements the async orchestration layer — the dispatcher consuming from `async_q` with per-consumer fan-out, consumer registration/deregistration with event-type validation, 8 async outbound call wrappers with connection-state guard, the two-phase heartbeat monitor, the exponential-backoff reconnection state machine with daily-restart-window detection and subscription replay, and the kill-switch emergency bypass via `loop.call_soon_threadsafe()`. Layer 4 wires the `live.py` entry point skeleton, finalizes `src/gateway/__init__.py` exports, and adds `LiveContext` to `src/core/__init__.py`. Layer 5 adds mocked-boundary integration tests, deferred live-connection test stubs, and the final verification gate. Property-based tests (Hypothesis) validate all 13 correctness properties from the design document.

## Tasks

- [x] 1. Layer 0 — Infrastructure prerequisites (zero gateway dependencies)
  - [x] 1.1 Extract shared CLI utilities from `research.py` into `src/cli/shared.py`
    - Create `src/cli/__init__.py` with alphabetically sorted `__all__`
    - Create `src/cli/shared.py` containing the shared utility functions moved from `research.py`: `_parse_date()`, `_validate_bar_size()`, `_validate_sec_type()`, `_compute_default_sweep_dates()`, `_build_pipeline()`, `_auto_evaluate_after_sweep()`, `_auto_report_after_sweep()`, `_print_pipeline_summary()`, `_parse_symbols_arg()`, and all module-level constants they reference (`_DOMAIN`, `_STRATEGY_NAME_PATTERN`, `_CLI_UNSAFE_PATTERN_STR`, `_SYMBOL_PATTERN`, `_MAX_METRICS_COUNT`, `_MIN_NEIGHBORHOOD_PCT`, `_MAX_NEIGHBORHOOD_PCT`)
    - Maintain all original imports these functions require
    - `src/cli/` SHALL NOT import from `src/gateway/` or `src/execution/` (dependency DAG compliant)
    - **Requirement Trace**: Req 1.1, 1.7
    - **Files Modified**: `src/cli/__init__.py`, `src/cli/shared.py`
    - **Dependencies**: None (leaf operation)
    - **Testing Criteria**: `python -c "from src.cli.shared import _parse_date, _validate_bar_size"`
    - **Estimated Complexity**: Medium

  - [x] 1.2 Extract command handlers from `research.py` into `src/cli/research/`
    - Create `src/cli/research/__init__.py` with alphabetically sorted `__all__`
    - Create `src/cli/research/commands.py` containing ALL `_cmd_*` handler functions, ALL `_print_*` display helpers, `_progress_callback`, `_warn_metadata_orphans`, `_load_and_filter_tracked_contracts`, `_update_contract_group`, `_auto_download_for_sweep`, `_validate_correlation_args`, `_resolve_correlation_dates`, `_execute_correlation_analysis`, `_fmt_float`, `_fmt_pct`, `_fmt_int`, `_build_parser()`, and `main()`
    - Import shared utilities from `src/cli/shared` (not from `research.py`)
    - **Requirement Trace**: Req 1.2
    - **Files Modified**: `src/cli/research/__init__.py`, `src/cli/research/commands.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `python -c "from src.cli.research.commands import main, _build_parser"`
    - **Estimated Complexity**: High

  - [x] 1.3 Reduce `research.py` to thin entry point with backward-compatible re-exports
    - Reduce `research.py` to: `if __name__ == "__main__"` guard calling `main()` from `src/cli/research/commands`
    - Re-export from `research.py` every name that existing tests import via `from research import X`, including at minimum: `_build_parser`, `_cmd_download`, `_cmd_normalize`, `_cmd_sweep`, `_cmd_sensitivity`, `_cmd_stress_test`, `_cmd_evaluate`, `_cmd_report`, `_cmd_backtest`, `_cmd_pipeline`, `_cmd_correlation`, `_parse_date`, `_validate_bar_size`, `_validate_sec_type`, `_progress_callback`, `_STRATEGY_NAME_PATTERN`, `_auto_evaluate_after_sweep`, `_auto_report_after_sweep`, `_auto_download_for_sweep`, `_print_pipeline_summary`, `_parse_symbols_arg`, `_validate_correlation_args`, `_resolve_correlation_dates`, `_cmd_backtest`
    - Re-exported names SHALL resolve to the same callable objects as before extraction
    - **Requirement Trace**: Req 1.3, 1.4
    - **Files Modified**: `research.py`
    - **Dependencies**: Task 1.2 must be complete
    - **Testing Criteria**: `python -c "from research import _build_parser, _cmd_download, _parse_date, _STRATEGY_NAME_PATTERN"`
    - **Estimated Complexity**: Medium

  - [x] 1.4 Verify CLI extraction with full test suite
    - Run the complete `pytest` suite to confirm zero test failures introduced by the extraction
    - Every `from research import X` path must resolve to the same callable objects
    - Zero regressions is the gate — if any test fails that did not fail pre-extraction, the extraction is incomplete
    - **Requirement Trace**: Req 1.6
    - **Files Modified**: None (verification only)
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `pytest tests/ -x --tb=short`
    - **Estimated Complexity**: Low

  - [x]* 1.5 Write property test for CLI extraction backward compatibility (Property 11)
    - **Property 11: CLI Extraction Backward Compatibility** — for all names previously importable via `from research import X`, the same import statement shall succeed after extraction and resolve to the same function/class object (identity, not just equivalence)
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 11: CLI Extraction Backward Compatibility`
    - **Validates: Requirements 1.4**
    - **Requirement Trace**: Req 1.4
    - **Files Modified**: `tests/unit/test_cli_extraction.py`
    - **Dependencies**: Task 1.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/test_cli_extraction.py -v -k "property_11_"`
    - **Estimated Complexity**: Medium

  - [x] 1.6 Update `IBKRConfig` with reconnection fields, heartbeat tightening, and client_id validator
    - Add `daily_restart_window_start: str = Field(default="23:40", pattern=r"^\d{2}:\d{2}$")` to `IBKRConfig`
    - Add `daily_restart_window_end: str = Field(default="00:05", pattern=r"^\d{2}:\d{2}$")` to `IBKRConfig`
    - Add `daily_restart_tolerance_minutes: int = Field(default=10, ge=1, le=30)` to `IBKRConfig`
    - Tighten `heartbeat_timeout_sec` constraint from `ge=1` to `ge=4` (DN-2: minimum 2 seconds per heartbeat phase)
    - Add `@model_validator(mode="after")` `_validate_client_ids_differ` asserting `client_id_live != client_id_paper`, raising `ValueError` with diagnostic message
    - **Requirement Trace**: Req 6.5, 7.2, 7.3, DN-2
    - **Files Modified**: `src/core/config.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `ruff check src/core/config.py`
    - **Estimated Complexity**: Medium

  - [x]* 1.7 Write unit tests for new IBKRConfig fields and validators
    - Test `heartbeat_timeout_sec=3` rejected (ge=4)
    - Test `heartbeat_timeout_sec=4` accepted
    - Test `client_id_live == client_id_paper` raises `ValidationError`
    - Test `daily_restart_window_start` / `daily_restart_window_end` regex validation (accept "23:40", reject "25:99", reject "2340")
    - Test `daily_restart_tolerance_minutes` bounds (ge=1, le=30)
    - Test existing configs with defaults still validate (no regression)
    - **Requirement Trace**: Req 6.5, 7.2, 7.3
    - **Files Modified**: `tests/unit/core/test_config.py`
    - **Dependencies**: Task 1.6 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_config.py -v -k "ibkr_config or heartbeat or client_id or restart_window"`
    - **Estimated Complexity**: Low

  - [x] 1.8 Add `@pytest.mark.requires_tws` test infrastructure
    - Register `requires_tws` marker in `pyproject.toml` under `[tool.pytest.ini_options] markers` (already present per file, verify description)
    - Add `--run-tws` pytest CLI option in `conftest.py` via `pytest_addoption` (following `--run-live` pattern)
    - Add auto-skip logic in `pytest_collection_modifyitems` for `requires_tws`-marked tests when `--run-tws` is not passed AND `TWS_HOST` env var is not set
    - Create `tests/integration/gateway/__init__.py` directory and init file
    - Create `tests/unit/gateway/__init__.py` directory and init file
    - **Requirement Trace**: Req 14.1, 14.2, 14.3, 14.4, 14.5, 14.6
    - **Files Modified**: `tests/conftest.py`, `pyproject.toml`, `tests/integration/gateway/__init__.py`, `tests/unit/gateway/__init__.py`
    - **Dependencies**: None (leaf infrastructure)
    - **Testing Criteria**: `pytest tests/ --co -q -m requires_tws 2>&1 | Select-String "no tests ran"`
    - **Estimated Complexity**: Low

  - [x] 1.9 Update `pyproject.toml` with import-linter contracts and Ruff per-file-ignores for gateway
    - Add `janus` to `[project] dependencies` in `pyproject.toml` with a pinned version (e.g., `janus>=1.0.0`). This is the first feature that requires the janus dual sync/async queue — it is listed in `product_requirements.md` §7 but not yet in the dependency list.
    - Add `[[tool.importlinter.contracts]]` entry: `name = "gateway must not import backtest or execution"`, `type = "forbidden"`, `source_modules = ["src.gateway"]`, `forbidden_modules = ["src.backtest", "src.execution"]`
    - Update Ruff `per-file-ignores`: add `"src/gateway/gateway.py" = ["TID252"]` for socket error handling permission (replacing `src/live/gateway.py` entry if applicable — but keep `src/live/gateway.py` entry since that path may still exist for other features)
    - Add `"src/cli/**/*.py" = ["TID251"]` if needed for import patterns in extracted CLI code
    - **Requirement Trace**: Req 15.3, 15.5
    - **Files Modified**: `pyproject.toml`
    - **Dependencies**: None (leaf configuration)
    - **Testing Criteria**: `ruff check --config pyproject.toml --show-settings 2>&1 | Select-String "gateway"`
    - **Estimated Complexity**: Low

- [x] 2. Verify Layer 0
  - Ensure all checks pass: `ruff check src/core/config.py src/cli/shared.py` (zero violations), `pytest tests/ -x --tb=short` (zero regressions), and `python -c "from src.cli.shared import _parse_date"`.

- [x] 3. Layer 1 — Leaf modules (zero gateway internal dependencies)
  - [x] 3.1 Create `src/core/context.py` with `LiveContext` frozen dataclass
    - Implement `LiveContext` as `@dataclass(frozen=True)` with typed fields: `config: SystemConfig`, `janus_queue: janus.Queue[dict]`, `request_id_dispenser: RequestIdDispenser`, `audit_db_path: Path | None = None`, `state_db_path: Path | None = None`, `notifier: object | None = None`
    - Every placeholder field defaults to `None` so callers are not forced to supply dependencies that do not yet exist
    - Constructor performs no I/O, no network calls, no validation beyond standard dataclass field assignment
    - Add `LiveContext` to `src/core/__init__.py` `__all__` and re-exports (consumed cross-package by `live.py`)
    - **Requirement Trace**: Req 2.1, 2.2, 2.3, 2.4, 2.5
    - **Files Modified**: `src/core/context.py`, `src/core/__init__.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/core/context.py src/core/__init__.py`
    - **Estimated Complexity**: Low

  - [x]* 3.2 Write unit tests for `LiveContext`
    - Test construction with real `SystemConfig`, mock `janus.Queue`, mock `RequestIdDispenser`
    - Test construction with all placeholder fields as `None`
    - Test construction with `unittest.mock.MagicMock` for every field (testability)
    - Test `FrozenInstanceError` raised on attribute assignment attempt
    - Test no I/O or side effects on construction (mock all dependencies, assert no calls)
    - **Requirement Trace**: Req 2.1, 2.3, 2.4, 2.5
    - **Files Modified**: `tests/unit/gateway/test_context.py`
    - **Dependencies**: Task 3.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_context.py -v`
    - **Estimated Complexity**: Low

  - [x] 3.3 Create `src/gateway/` package scaffold with core types
    - Create `src/gateway/__init__.py` with placeholder `__all__` (will be finalized in Layer 4)
    - Create `src/gateway/gateway.py` scaffold with: `from __future__ import annotations`, module docstring, stdlib imports, `TYPE_CHECKING`-guarded imports for ibapi types
    - Define `ConnectionState` enum with exactly 4 members: `DISCONNECTED`, `CONNECTING`, `CONNECTED`, `RECONNECTING`
    - Define `RateLimiterProtocol` as `@runtime_checkable` `Protocol` with `async def acquire(self) -> None`
    - Define `KNOWN_EVENT_TYPES: frozenset[str]` with the closed set of 20 event type strings from the design
    - Define `_ConsumerEntry` as `@dataclass(frozen=True)` with `name: str`, `queue: asyncio.Queue`, `event_types: frozenset[str]`
    - Define `_SubscriptionRecord` as `@dataclass(frozen=True)` with `req_id: int`, `contract: Contract`, `generic_tick_list: str`, `snapshot: bool`, `regulatory_snapshot: bool`
    - Populate module-level `logger = logging.getLogger(__name__)` and `_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.CORE]"}`
    - **Requirement Trace**: Req 7.8, 8.1, 8.2, 15.1, 15.2, 15.4
    - **Files Modified**: `src/gateway/__init__.py`, `src/gateway/gateway.py`
    - **Dependencies**: None (leaf module)
    - **Testing Criteria**: `ruff check src/gateway/gateway.py src/gateway/__init__.py`
    - **Estimated Complexity**: Medium

  - [x] 3.4 Add Pydantic event models for DEBUG-mode validation
    - Implement in `src/gateway/gateway.py` (or a dedicated `src/gateway/events.py` if size warrants): `BaseGatewayEvent`, `ConnectionEvent`, `ErrorEvent`, `TickPriceEvent`, `TickSizeEvent`, `OrderStatusEvent`, `OpenOrderEvent`, `PositionEvent`, `HeartbeatTimeoutEvent`, `KillSwitchEvent`, `ReconnectionEvent`, `FatalDisconnectEvent`
    - All models use `model_config = {"strict": True}`
    - Models are used ONLY for DEBUG-mode validation (Req 4.6) — not on the production inbound path
    - **Requirement Trace**: Req 4.4, 4.6
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 3.3 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Medium

  - [x]* 3.5 Write unit tests for core types and event models
    - Test `ConnectionState` enum has exactly 4 members with correct string values
    - Test `KNOWN_EVENT_TYPES` is a frozenset with exactly 22 members
    - Test `RateLimiterProtocol` is runtime-checkable
    - Test `_ConsumerEntry` immutability
    - Test `_SubscriptionRecord` immutability
    - Test each Pydantic event model validates correctly with valid input and rejects invalid input (strict mode)
    - **Requirement Trace**: Req 7.8, 8.1, 4.4
    - **Files Modified**: `tests/unit/gateway/test_gateway.py`
    - **Dependencies**: Tasks 3.3, 3.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway.py -v -k "event_model or connection_state or known_event or consumer_entry or subscription_record or rate_limiter_protocol"`
    - **Estimated Complexity**: Low

- [x] 4. Verify Layer 1
  - Ensure all checks pass: `ruff check src/core/context.py src/gateway/gateway.py src/gateway/__init__.py` (zero violations) and `pytest tests/unit/gateway/ -v` (100% pass rate).

- [x] 5. Checkpoint — Infrastructure, config, test scaffolding, and leaf modules complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/ -x --tb=short`

- [x] 6. Layer 2 — IBKRGateway core (constructor, callbacks, error routing, connect/disconnect)
  - [x] 6.1 Implement `IBKRGateway` constructor
    - `IBKRGateway(EWrapper, EClient)` — multiple-inheritance pattern, EXEMPT from depth-2 limit per contracts.md §1
    - Constructor signature: `__init__(self, context: LiveContext, *, rate_limiter: RateLimiterProtocol | None = None, consumer_queue_maxsize: int = 10_000, janus_depth_warning_threshold: int = 10_000)`
    - Call `EWrapper.__init__(self)` and `EClient.__init__(self, wrapper=self)`
    - Store `LiveContext` fields, initialize internal state: `_connection_state = ConnectionState.DISCONNECTED`, `_consumers: dict[str, _ConsumerEntry] = {}`, `_subscriptions: dict[int, _SubscriptionRecord] = {}`, `_intentional_disconnect = False`, `_kill_switch_event: asyncio.Event` (created lazily or stored as None until event loop available), `_last_event_timestamp: datetime | None = None`, `_msg_loop_thread: threading.Thread | None = None`, `_handshake_event: asyncio.Event` (lazy), `_next_valid_order_id: int | None = None`
    - Extract `trading_mode`, `host`, `port`, `client_id` from `config.ibkr` based on `trading_mode` value
    - Validate `client_id_live != client_id_paper` at config level (already done in Layer 0), log trading mode at INFO
    - **Requirement Trace**: Req 3.1, 5.3, 6.1, 6.2, 6.4, NFR-5
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Tasks 3.1, 3.3, 3.4 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: High

  - [x] 6.2 Implement EWrapper callback overrides — connection and admin events
    - Override `connectAck()`, `nextValidId(orderId)`, `connectionClosed()`, `currentTime(time_)`
    - Each callback: construct structured event dict with `"type"` and `"timestamp"` keys, include DN-3 lightweight assertion (`assert "type" in event and "timestamp" in event`), push to `self._janus_queue.sync_q.put(event)`, call `self._update_last_event_timestamp()`
    - Wrap body in `try/except Exception` — log ERROR with traceback, do NOT re-raise (EC-9), do NOT push internal exception to janus
    - `nextValidId()`: store `orderId`, signal handshake completion
    - `connectionClosed()`: check `_intentional_disconnect` flag — if False and state is `CONNECTED`, push disconnect event and signal reconnection needed
    - Preserve exact ibapi signatures with `**kwargs` for forward compatibility
    - **Requirement Trace**: Req 4.2, 4.5, 4.7, EC-9, DN-3
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Medium

  - [x] 6.3 Implement EWrapper callback overrides — market data and order events
    - Override `tickPrice()`, `tickSize()`, `historicalData()`, `historicalDataEnd()`, `orderStatus()`, `openOrder()`, `openOrderEnd()`, `position()`, `positionEnd()`, `contractDetails()`, `contractDetailsEnd()`
    - Each follows the same pattern: structured event dict → DN-3 assertion → `sync_q.put()` → timestamp update → try/except safety
    - `tickSize()`: convert ibapi `Decimal` to `float` at the event dict boundary (signal layer uses float64)
    - `orderStatus()`: include `perm_id` as top-level field for downstream PermId tracking
    - `openOrder()`: serialize contract/order/orderState to dicts for JSON-safe event
    - `position()`: serialize contract to dict, convert `pos` from ibapi `Decimal` to float
    - Pydantic event validation ONLY when `config.logging.level == "DEBUG"` (Req 4.6)
    - **Requirement Trace**: Req 4.2, 4.4, 4.5, 4.6
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Medium

  - [x] 6.4 Implement `error()` callback with IBKR error classification routing
    - Override `error(self, reqId, errorTime, errorCode, errorString, advancedOrderRejectJson="")`
    - Classify via `IBKR_ERROR_POLICIES.get(errorCode)` with fallback: code < 2000 → fatal, code >= 2000 → informational (Req 9.4)
    - Construct error event dict with: `req_id`, `error_code`, `error_string`, `error_time`, `severity`, `error_policy` (serialized `ErrorPolicy` fields), `advanced_order_reject_json`, `timestamp`
    - Log at severity-mapped level: fatal → `logging.ERROR`, transient → `logging.WARNING`, informational → `logging.INFO` (Req 9.6)
    - Push error event to janus (independent of any reconnection trigger)
    - For fatal errors with `reqId == -1` and state `CONNECTED`: if `action == "halt"` → log CRITICAL + disconnect without reconnection; else trigger reconnection (Req 9.5)
    - For non-fatal global errors (`reqId == -1`): log + push to janus, no side effects (Req 9.7)
    - Add error code 502 ("Couldn't connect to TWS") to `IBKR_ERROR_POLICIES` in `src/core/errors.py` with `ErrorPolicy(severity="fatal", action="raise", alert_level="CRITICAL")`. This is ibapi's internal signal for connection failure — currently unclassified, the fallback rule handles it correctly (502 < 2000 → fatal), but explicit classification is preferred for auditability.
    - **Requirement Trace**: Req 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 9.7, DN-4
    - **Files Modified**: `src/gateway/gateway.py`, `src/core/errors.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: High

  - [x]* 6.5 Write property test for Event Dict Schema Consistency (Property 9)
    - **Property 9: Event Dict Schema Consistency** — for all events pushed to the janus queue from any EWrapper callback, the event dict shall contain a `"type"` key with a string value from `KNOWN_EVENT_TYPES` and a `"timestamp"` key with a UTC-aware datetime value. No event shall be pushed without these two fields.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 9: Event Dict Schema Consistency`
    - **Validates: Requirements 4.2, 4.4**
    - **Requirement Trace**: Req 4.2, 4.4
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Tasks 6.2, 6.3, 6.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_9_"`
    - **Estimated Complexity**: Medium

  - [x]* 6.6 Write property test for Thread Boundary Integrity (Property 1)
    - **Property 1: Thread Boundary Integrity** — for any EWrapper callback invoked with valid arguments, the structured event dict pushed to `janus_queue.sync_q` shall appear on `janus_queue.async_q` with identical content — no field modification, no field omission, no field addition between the sync push and async consumption.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 1: Thread Boundary Integrity`
    - **Validates: Requirements 4.2, 4.4**
    - **Requirement Trace**: Req 4.2, 4.4
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Tasks 6.2, 6.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_1_"`
    - **Estimated Complexity**: Medium

  - [x]* 6.7 Write property test for Error Classification Determinism (Property 5)
    - **Property 5: Error Classification Determinism** — for all IBKR error codes, `IBKR_ERROR_POLICIES[code].severity` shall return the same classification on every invocation. The fallback rule (code < 2000 → fatal, code >= 2000 → informational) shall be applied consistently for unclassified codes.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 5: Error Classification Determinism`
    - **Validates: Requirements 9.1, 9.4**
    - **Requirement Trace**: Req 9.1, 9.4
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Task 6.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_5_"`
    - **Estimated Complexity**: Low

  - [x] 6.8 Implement `connect()` with `asyncio.to_thread()`, handshake, and server version check
    - Validate current state is `DISCONNECTED` — raise `IBKRConnectionError` if `CONNECTED`, `CONNECTING`, or `RECONNECTING` (EC-12)
    - Transition to `CONNECTING`, log state change at INFO with `[SYSTEM.CORE]` domain
    - Use `asyncio.to_thread(self.connect, host, port, client_id)` for blocking TCP handshake — the ONLY permitted `asyncio.to_thread()` in gateway (Req 3.6)
    - After connect: check `isConnected()` — if False, raise `IBKRConnectionError` (EC-1)
    - Start `ibapi-msg-loop` daemon thread running `self.run()`
    - Wait for `nextValidId()` callback with `asyncio.wait_for(handshake_event.wait(), timeout=heartbeat_timeout_sec)` (Req 3.4, 3.5)
    - On handshake success: check `serverVersion()` against `MIN_SUPPORTED_SERVER_VERSION` — below → CRITICAL log + disconnect + raise `IBKRConnectionError` (EC-10, Req 3.7, 3.8)
    - Transition to `CONNECTED`, log server version at INFO
    - On any failure: disconnect socket, join thread with 5s timeout, raise `IBKRConnectionError` (Req 3.5, 3.9)
    - **Requirement Trace**: Req 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8, 3.9, EC-1, EC-3, EC-10, EC-12
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Tasks 6.1, 6.2 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: High

  - [x] 6.9 Implement `disconnect()` and async context manager
    - Set `_intentional_disconnect` flag to suppress reconnection in `connectionClosed()` (Req 12.1)
    - Cancel heartbeat monitor task if running (Req 10.8, Req 12.8)
    - Call `EClient.disconnect()` to close TCP socket (Req 12.2)
    - Join `ibapi-msg-loop` thread with 5s timeout — log WARNING if thread doesn't terminate (Req 12.3)
    - Drain remaining events from janus async queue with 2s max duration (Req 12.4)
    - Reset internal state: clear consumers, subscriptions, request IDs — transition to `DISCONNECTED` (Req 12.5)
    - No-op if already `DISCONNECTED` (Req 12.7)
    - Implement `__aenter__` → `connect()` + return self, `__aexit__` → `disconnect()` + never suppress exceptions (Req 12.6)
    - Implement `shutdown()` as alias for `disconnect()` (Feature 5.5 will extend)
    - Execute disconnect steps in order: set flag → cancel heartbeat → close socket → join thread → drain queue → reset state (Req 12.8)
    - **Requirement Trace**: Req 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.7, 12.8, 10.8
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 6.8 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Medium

  - [x]* 6.10 Write property test for Connection State Machine Validity (Property 3)
    - **Property 3: Connection State Machine Validity** — for any sequence of connection lifecycle operations (connect, disconnect, connectionClosed, reconnect success, reconnect failure, kill switch), the IBKRGateway's ConnectionState shall only transition through the valid paths defined in the state machine diagram.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 3: Connection State Machine Validity`
    - **Validates: Requirements 3.1, 7.1, 7.8, 12.5**
    - **Requirement Trace**: Req 3.1, 7.1, 7.8, 12.5
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Tasks 6.8, 6.9 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_3_"`
    - **Estimated Complexity**: High

  - [x]* 6.11 Write property test for Graceful Disconnect Idempotency (Property 6)
    - **Property 6: Graceful Disconnect Idempotency** — calling `disconnect()` multiple times on the same IBKRGateway instance shall be safe and produce no errors. The second and subsequent calls shall be no-ops.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 6: Graceful Disconnect Idempotency`
    - **Validates: Requirements 12.7**
    - **Requirement Trace**: Req 12.7
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Task 6.9 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_6_"`
    - **Estimated Complexity**: Low

  - [x]* 6.12 Write property test for Config-Driven Connection Parameters (Property 13)
    - **Property 13: Config-Driven Connection Parameters** — for any valid IBKRConfig with trading_mode set to "live" or "paper", the EClient.connect() call shall use client_id_live when mode is "live" and client_id_paper when mode is "paper", along with the configured host and port. No hardcoded connection parameters.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 13: Config-Driven Connection Parameters`
    - **Validates: Requirements 3.1, 6.1**
    - **Requirement Trace**: Req 3.1, 6.1
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Task 6.8 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_13_"`
    - **Estimated Complexity**: Medium

  - [x]* 6.13 Write unit tests for EWrapper callbacks, error routing, connect, and disconnect
    - Test each EWrapper callback produces correct event dict structure (type, timestamp, all fields)
    - Test error callback classifies known codes correctly via `IBKR_ERROR_POLICIES`
    - Test error callback applies fallback: code < 2000 → fatal, code >= 2000 → informational
    - Test error callback with `action="halt"` disconnects without reconnection (code 326, 10147)
    - Test `connect()` with mocked `EClient.connect()` and `isConnected()` success
    - Test `connect()` handshake timeout raises `IBKRConnectionError`
    - Test `connect()` when already CONNECTED raises `IBKRConnectionError` (EC-12)
    - Test server version below `MIN_SUPPORTED_SERVER_VERSION` → disconnect + raise (EC-10)
    - Test `disconnect()` is no-op when DISCONNECTED (Req 12.7)
    - Test `disconnect()` joins thread with 5s timeout
    - Test async context manager protocol (`__aenter__` / `__aexit__`)
    - **Requirement Trace**: Req 3.1, 3.5, 3.8, 4.2, 9.1, 9.4, 9.5, 12.7
    - **Files Modified**: `tests/unit/gateway/test_gateway.py`, `tests/unit/gateway/test_reconnection.py`
    - **Dependencies**: Tasks 6.2, 6.3, 6.4, 6.8, 6.9 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway.py tests/unit/gateway/test_reconnection.py -v`
    - **Estimated Complexity**: High

- [x] 7. Verify Layer 2
  - Ensure all checks pass: `ruff check src/gateway/gateway.py` (zero violations) and `pytest tests/unit/gateway/ -v` (100% pass rate).

- [x] 8. Checkpoint — Gateway core (constructor, callbacks, error routing, connect/disconnect) complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/gateway/ -v`

- [x] 9. Layer 3 — Async orchestration (dispatcher, outbound, heartbeat, reconnection, kill switch)
  - [x] 9.1 Implement `run_dispatcher()` and consumer registration/deregistration
    - `run_dispatcher()`: long-lived asyncio task consuming from `janus_queue.async_q` via `await async_q.get()`, processing events sequentially in arrival order (Req 8.3)
    - Fan-out: iterate registered consumers, `queue.put_nowait(event)` to every consumer whose `event_types` filter includes the event's `"type"` value (Req 8.3)
    - If consumer queue full: log WARNING with consumer name + event type + queue size, drop for THAT consumer only — others unaffected (Req 8.5)
    - Periodic janus depth check (every 10 seconds): log WARNING if `sync_q.qsize()` exceeds `janus_depth_warning_threshold` (DN-1)
    - `register_consumer(name, queue, event_types)`: validate name pattern `[a-z][a-z0-9_]*` (1-64 chars), validate event_types against `KNOWN_EVENT_TYPES` (fail-fast with ValueError for unknown types, Req 8.8), reject duplicate names with `ValueError` (Req 8.6)
    - `deregister_consumer(name)`: remove consumer, no-op if not registered (Req 8.4)
    - Dispatcher filters by event type string only — no contract-level routing (Req 8.7)
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8, DN-1, NFR-4
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Tasks 6.1, 6.2 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: High

  - [x]* 9.2 Write property test for Consumer Fan-Out Completeness (Property 2)
    - **Property 2: Consumer Fan-Out Completeness** — for any event dispatched and for any set of registered consumers, every consumer whose event_types filter set includes the event's type shall receive exactly one copy. No consumer shall receive events outside its filter set.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 2: Consumer Fan-Out Completeness`
    - **Validates: Requirements 8.2, 8.3**
    - **Requirement Trace**: Req 8.2, 8.3
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_2_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.3 Write property test for Consumer Backpressure Isolation (Property 8)
    - **Property 8: Consumer Backpressure Isolation** — for any event dispatched when one or more consumers have full queues, the event shall still be delivered to all consumers with available queue capacity. A full queue on consumer A shall not prevent delivery to consumer B.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 8: Consumer Backpressure Isolation`
    - **Validates: Requirements 8.5**
    - **Requirement Trace**: Req 8.5
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_8_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.4 Write unit tests for dispatcher fan-out, registration, and deregistration
    - Test registration with valid name and event types
    - Test registration with duplicate name raises `ValueError`
    - Test registration with invalid name pattern raises `ValueError`
    - Test registration with unknown event types raises `ValueError` listing the unknown types
    - Test deregistration removes consumer, no-op for non-existent
    - Test fan-out delivers to matching consumers only
    - Test event type filtering (consumer receives only subscribed types)
    - Test backpressure: full queue logs WARNING, event dropped for that consumer only
    - **Requirement Trace**: Req 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.8
    - **Files Modified**: `tests/unit/gateway/test_dispatcher.py`
    - **Dependencies**: Task 9.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_dispatcher.py -v`
    - **Estimated Complexity**: Medium

  - [x] 9.5 Implement outbound call wrappers (8 async methods)
    - Implement: `place_order()`, `cancel_order()`, `request_market_data()`, `cancel_market_data()`, `request_positions()`, `request_open_orders()`, `request_current_time()`, `request_global_cancel()`
    - Each method: check `_connection_state == CONNECTED` — raise `IBKRConnectionError` if not (Req 5.4)
    - Check `kill_switch_event` is not set — raise `IBKRConnectionError` if active (Req 11.3)
    - If `rate_limiter` provided: `await rate_limiter.acquire()` before EClient call (Req 5.3)
    - Call corresponding EClient method directly from asyncio thread (thread-safe via `Connection.lock`) — no `asyncio.to_thread()` (Req 5.2)
    - `place_order()`: log order_id, contract symbol, action, order type at INFO with `[SYSTEM.CORE]` (Req 5.5)
    - `request_market_data()`: store `_SubscriptionRecord` for reconnection replay (Req 7.4, 7.6)
    - `cancel_market_data()`: remove from `_subscriptions` (Req 5.1)
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 11.3
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.6 Write property test for Outbound Call Rejection When Not Connected (Property 12)
    - **Property 12: Outbound Call Rejection When Not Connected** — for any outbound method call and for any ConnectionState value other than CONNECTED, the method shall raise IBKRConnectionError without invoking the corresponding EClient method. Additionally, for any outbound call when kill_switch_event is set, the method shall raise IBKRConnectionError.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 12: Outbound Call Rejection When Not Connected`
    - **Validates: Requirements 5.4, 11.3**
    - **Requirement Trace**: Req 5.4, 11.3
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Task 9.5 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_12_"`
    - **Estimated Complexity**: Medium

  - [x] 9.7 Implement `_heartbeat_loop()` — two-phase dead-man's switch
    - Dedicated asyncio task waking every `heartbeat_timeout_sec / 2` seconds (Req 10.2)
    - Phase 1 (passive): if no inbound event for `heartbeat_timeout_sec / 2` since last timestamp → send `reqCurrentTime()` probe. Note: ibapi's `reqCurrentTime()` takes zero parameters — no request ID is allocated. Track a `_ping_pending` boolean flag instead of matching by reqId. (Req 10.3)
    - Phase 2 (active): if still no event for another `heartbeat_timeout_sec / 2` → declare dead (Req 10.4)
    - On dead declaration: log WARNING with silence duration, emit `heartbeat_timeout` event dict to janus, trigger reconnection (Req 10.5)
    - Reset tracking timestamp on every inbound event pushed to janus (Req 10.6)
    - Suspend during `DISCONNECTED` or `RECONNECTING` states — resume on `CONNECTED` (Req 10.7)
    - Cancelled during intentional disconnect — no false dead-connection declaration (Req 10.8)
    - **Requirement Trace**: Req 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 6.8 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: High

  - [x]* 9.8 Write unit tests for heartbeat monitor
    - Test passive phase: no event → sends `reqCurrentTime()` probe after `heartbeat_timeout_sec / 2`
    - Test active phase: no event after probe → declares dead
    - Test reset: inbound event resets timestamp, preventing false timeout
    - Test suspension during `DISCONNECTED` / `RECONNECTING` states
    - Test cancellation during intentional disconnect
    - Test heartbeat_timeout event dict structure and emission to janus
    - **Requirement Trace**: Req 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8
    - **Files Modified**: `tests/unit/gateway/test_heartbeat.py`
    - **Dependencies**: Task 9.7 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_heartbeat.py -v`
    - **Estimated Complexity**: Medium

  - [x] 9.9 Implement `_reconnection_loop()` — exponential backoff with daily restart window
    - Transition to `RECONNECTING` state on entry (Req 7.1)
    - RTH budget: delays 1s → 2s → 4s → 8s → 15s (5 attempts, 30s cumulative) (Req 7.2)
    - Daily restart window: detect via `_is_in_daily_restart_window()` comparing current US/Eastern time against configurable start/end (Req 7.3), use extended budget cycling the backoff sequence
    - Each attempt: transition to `CONNECTING`, use `asyncio.to_thread(EClient.connect, host, port, client_id)` (Req 7.7)
    - On success: transition to `CONNECTED`, re-subscribe all active `_subscriptions` via `reqMktData()` replay, emit `reconnection_complete` event (Req 7.4)
    - On budget exhausted: emit `tws_fatal_disconnect` CRITICAL event, transition to `DISCONNECTED`, enter global safety pause (Req 7.5)
    - Preserve consumer registrations and subscription metadata during `RECONNECTING` (Req 7.6)
    - Check `kill_switch_event` at each iteration — if set, abort reconnection loop (EC-11)
    - Log all state transitions at INFO with `[SYSTEM.CORE]` (Req 7.8)
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8, EC-6, EC-7, EC-11
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Tasks 6.8, 6.9 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: High

  - [x]* 9.10 Write property test for Reconnection Backoff Monotonicity (Property 4)
    - **Property 4: Reconnection Backoff Monotonicity** — for all reconnection attempts within a single reconnection cycle, the delay between attempts shall be monotonically non-decreasing (1s, 2s, 4s, 8s, 15s). The cumulative delay shall not exceed the active budget (30s for RTH, configurable for daily restart).
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 4: Reconnection Backoff Monotonicity`
    - **Validates: Requirements 7.2**
    - **Requirement Trace**: Req 7.2
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Task 9.9 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_4_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.11 Write property test for Subscription Preservation Across Reconnection (Property 10)
    - **Property 10: Subscription State Preservation Across Reconnection** — for any set of market data subscriptions active before a disconnect, and for any subscriptions explicitly cancelled during the outage, the set of reqMktData() calls issued after successful reconnection shall equal the active set minus the cancelled set.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 10: Subscription State Preservation Across Reconnection`
    - **Validates: Requirements 7.4, 7.6**
    - **Requirement Trace**: Req 7.4, 7.6
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Task 9.9 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_10_"`
    - **Estimated Complexity**: Medium

  - [x]* 9.12 Write unit tests for reconnection state machine
    - Test exponential backoff sequence (1s, 2s, 4s, 8s, 15s)
    - Test budget exhaustion → `tws_fatal_disconnect` event emitted
    - Test daily restart window detection with mock time
    - Test extended budget during daily restart window
    - Test subscription replay after successful reconnection
    - Test consumer registrations preserved during reconnection
    - Test kill switch during reconnection aborts loop (EC-11)
    - Test rapid reconnect-disconnect cycles respect backoff (EC-7)
    - **Requirement Trace**: Req 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, EC-7, EC-11
    - **Files Modified**: `tests/unit/gateway/test_reconnection.py`
    - **Dependencies**: Task 9.9 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_reconnection.py -v`
    - **Estimated Complexity**: High

  - [x] 9.13 Implement `_enqueue_kill_signal()` — emergency kill switch bypass
    - Use `loop.call_soon_threadsafe()` to set `kill_switch_event` asyncio.Event (Req 11.1)
    - Callable from ANY thread (ibapi callback thread, signal handler, asyncio thread)
    - ONLY use of `call_soon_threadsafe()` in the entire codebase (Req 11.2)
    - When `CONNECTED`: call `reqGlobalCancel()`, set internal flag blocking all outbound calls (Req 11.3)
    - No shared state mutation beyond setting the `asyncio.Event` — no dict writes, no counter increments (Req 11.4)
    - Idempotent — subsequent calls are no-ops (Req 11.5)
    - When `DISCONNECTED` or `RECONNECTING`: set flag only, no `reqGlobalCancel()` (Req 11.6)
    - Push `kill_switch_activated` event to janus if queue accessible (Req 11.7)
    - **Requirement Trace**: Req 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7
    - **Files Modified**: `src/gateway/gateway.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `ruff check src/gateway/gateway.py`
    - **Estimated Complexity**: Medium

  - [x]* 9.14 Write property test for Kill Switch Bypass Guarantee and Idempotency (Property 7)
    - **Property 7: Kill Switch Bypass Guarantee and Idempotency** — for any number of `_enqueue_kill_signal()` calls N >= 1, the kill_switch_event shall be set after the first call and remain set. `reqGlobalCancel()` shall be called at most once (on the first call when state is CONNECTED). Subsequent calls shall be no-ops.
    - Tag test exactly: `# Feature: tws-gateway-janus-bridge, Property 7: Kill Switch Bypass Guarantee and Idempotency`
    - **Validates: Requirements 11.1, 11.5**
    - **Requirement Trace**: Req 11.1, 11.5
    - **Files Modified**: `tests/unit/gateway/test_gateway_properties.py`
    - **Dependencies**: Task 9.13 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_properties.py -v -k "property_7_"`
    - **Estimated Complexity**: Medium

- [x] 10. Verify Layer 3
  - Ensure all checks pass: `ruff check src/gateway/gateway.py` (zero violations) and `pytest tests/unit/gateway/ -v` (100% pass rate).

- [x] 11. Checkpoint — Full gateway implementation complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/unit/gateway/ -v`

- [x] 12. Layer 4 -- Entry point and package wiring
  - [x] 12.1 Implement `live.py` entry point skeleton
    - Accept `--config` CLI argument via `argparse`
    - Resolve config path via `resolve_config_path()` (3-tier: `--config` → `CONFIG_PATH` env → `./config/config.yaml`)
    - Load and validate via `load_and_validate_config()` — exit code 1 on failure (Req 13.1)
    - Call `configure_logging()` immediately after config validation (Req 13.2)
    - Check for `.kiro/KILLSWITCH_{MODE}` lockfile (where `{MODE}` matches `ibkr.trading_mode` upper-cased) — CRITICAL log + exit 1 if present (Req 13.3)
    - Register `SIGINT` / `SIGTERM` handlers via `signal.signal()` for graceful shutdown (Req 13.5)
    - Create `asyncio.run()` with the gateway lifecycle coroutine using platform-default event loop (Req 13.4)
    - Import shared utilities from `src/cli/shared.py` — no duplication (Req 13.6)
    - Exit with code 1 on unhandled config/logging exceptions before any socket (Req 13.7)
    - **Requirement Trace**: Req 13.1, 13.2, 13.3, 13.4, 13.5, 13.6, 13.7
    - **Files Modified**: `live.py`
    - **Dependencies**: Tasks 1.1, 6.1, 9.1 must be complete
    - **Testing Criteria**: `ruff check live.py`
    - **Estimated Complexity**: Medium

  - [x] 12.2 Finalize `src/gateway/__init__.py` exports
    - Populate `__all__` with all public names re-exported for cross-package consumption: `ConnectionState`, `IBKRGateway`, `KNOWN_EVENT_TYPES`, `RateLimiterProtocol` (alphabetically sorted)
    - Add corresponding import statements
    - **Requirement Trace**: Req 15.1
    - **Files Modified**: `src/gateway/__init__.py`
    - **Dependencies**: Tasks 6.1, 9.1 must be complete
    - **Testing Criteria**: `python -c "from src.gateway import IBKRGateway, ConnectionState, KNOWN_EVENT_TYPES, RateLimiterProtocol"`
    - **Estimated Complexity**: Low

  - [x]* 12.3 Write unit tests for `live.py` entry point
    - Test `--config` argument parsing
    - Test kill switch lockfile check: present → exit 1
    - Test kill switch lockfile check: absent → proceeds
    - Test SIGINT/SIGTERM handler registration
    - Test config validation failure → exit 1 before socket
    - Test `configure_logging()` called after config validation
    - All tests mock external dependencies (no real TWS connection)
    - **Requirement Trace**: Req 13.1, 13.2, 13.3, 13.5, 13.7
    - **Files Modified**: `tests/unit/gateway/test_live_entry.py`
    - **Dependencies**: Task 12.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_live_entry.py -v`
    - **Estimated Complexity**: Medium

- [x] 13. Verify Layer 4
  - Ensure all checks pass: `ruff check live.py src/gateway/__init__.py` (zero violations) and `pytest tests/unit/gateway/ -v` (100% pass rate).

- [x] 14. Layer 5 -- Integration tests and final verification
  - [x] 14.1 Write mocked-boundary integration tests
    - Full connect → dispatch → disconnect lifecycle with mocked `EClient`
    - Reconnection cycle with simulated `connectionClosed()` event
    - Heartbeat probe → timeout → reconnection chain
    - Consumer backpressure: full queue → drop + warning → other consumers unaffected
    - Kill switch during reconnection → abort → DISCONNECTED
    - Kill switch while CONNECTED → `reqGlobalCancel()` → outbound blocked
    - Error escalation: fatal global error → reconnection trigger (or halt for code 326/10147)
    - Events injected directly into `janus_queue.sync_q` per mock-first pattern
    - **Requirement Trace**: NFR-6
    - **Files Modified**: `tests/unit/gateway/test_gateway_integration.py`
    - **Dependencies**: All Layer 2 and Layer 3 tasks must be complete
    - **Testing Criteria**: `pytest tests/unit/gateway/test_gateway_integration.py -v`
    - **Estimated Complexity**: High

  - [x] 14.2 Create deferred live-connection test stubs
    - Create `tests/integration/gateway/test_gateway_live.py` with `@pytest.mark.requires_tws` stubs
    - Stub tests: TCP handshake with real TWS, `serverVersion()` check, `reqCurrentTime()` round-trip, market data subscription flow
    - All stubs are empty test functions with docstrings describing what they will verify
    - These tests will be filled in when a live TWS connection is available
    - **Requirement Trace**: Req 14.5, 14.6, NFR-6
    - **Files Modified**: `tests/integration/gateway/test_gateway_live.py`
    - **Dependencies**: Task 1.8 must be complete
    - **Testing Criteria**: `pytest tests/integration/gateway/test_gateway_live.py --co -q` (collected but skipped)
    - **Estimated Complexity**: Low

  - [x] 14.3 Run final verification gate
    - `ruff check .` — zero violations
    - `ruff format --check .` — zero formatting issues
    - `pytest tests/ -x --tb=short` — full suite passes
    - `python -c "from src.gateway import IBKRGateway, ConnectionState"` — package importable
    - `python -c "from src.core.context import LiveContext"` — context importable
    - `python -c "import live"` — entry point importable
    - **Requirement Trace**: NFR-7
    - **Files Modified**: None (verification only)
    - **Dependencies**: All previous tasks must be complete
    - **Testing Criteria**: `ruff check . && ruff format --check . && pytest tests/ -x --tb=short`
    - **Estimated Complexity**: Low

- [x] 15. Final checkpoint -- Feature 4.1 complete
  - Ensure all tests pass, ask the user if questions arise.
  - `pytest tests/ -v --tb=short`

## Notes

- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation between layers
- Property tests validate universal correctness properties from the design document using Hypothesis
- Unit tests validate specific examples and edge cases
- The CLI extraction (Layer 0) is a pre-task per spec_phase_issues #28 — verified with full test suite before any gateway code is written
- Every EWrapper callback override includes the DN-3 lightweight assertion (`assert "type" in event and "timestamp" in event`) before `sync_q.put()`
- All EWrapper callbacks preserve exact ibapi signatures with `**kwargs` for forward compatibility
- The mock-first testing pattern follows the `ResearchClient` precedent — unit tests mock `EClient` methods and inject synthetic events via janus queue
- Live-connection tests are deferred to `tests/integration/gateway/` with `@pytest.mark.requires_tws` marker

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "1.6", "1.8", "1.9"] },
    { "id": 1, "tasks": ["1.2", "1.7"] },
    { "id": 2, "tasks": ["1.3"] },
    { "id": 3, "tasks": ["1.4", "1.5"] },
    { "id": 4, "tasks": ["3.1", "3.3"] },
    { "id": 5, "tasks": ["3.2", "3.4"] },
    { "id": 6, "tasks": ["3.5", "6.1"] },
    { "id": 7, "tasks": ["6.2", "6.3", "6.4"] },
    { "id": 8, "tasks": ["6.5", "6.6", "6.7", "6.8"] },
    { "id": 9, "tasks": ["6.9", "6.10", "6.11", "6.12", "6.13"] },
    { "id": 10, "tasks": ["9.1", "9.5", "9.7", "9.9", "9.13"] },
    { "id": 11, "tasks": ["9.2", "9.3", "9.4", "9.6", "9.8", "9.10", "9.11", "9.12", "9.14"] },
    { "id": 12, "tasks": ["12.1", "12.2"] },
    { "id": 13, "tasks": ["12.3", "14.1", "14.2"] },
    { "id": 14, "tasks": ["14.3"] }
  ]
}
```
