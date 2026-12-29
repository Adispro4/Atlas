# Implementation Plan: Research Connection Client

## Overview

Build the minimal synchronous ibapi connection wrapper (`ResearchClient`) for `research.py`, following a leaf-first dependency order: independent modules first (`RequestIdDispenser`, error extensions), then the main client class, with paired tests at each step. Property-based tests validate universal correctness guarantees from the design document.

## Tasks

- [x] 1. Create RequestIdDispenser module
  - [x] 1.1 Implement `src/core/request_ids.py` — `RequestIdDispenser` class
    - Create the `RequestIdDispenser` class with `threading.Lock`, configurable `start_id` parameter (default: 1000), `next()` method returning monotonically increasing IDs, and `current` property
    - Include mandated comment: `# threading.Lock acceptable here: protects atomic counter, not application state (see tech.md §2 exception)`
    - Declare `__all__` with `RequestIdDispenser`
    - **Requirement Trace**: Req 5.1, 5.2, 5.3, 5.4, 5.5, 5.7
    - **Files Modified**: `src/core/request_ids.py`
    - **Dependencies**: None (leaf module, zero internal dependencies)
    - **Testing Criteria**: `python -c "from src.core.request_ids import RequestIdDispenser; d = RequestIdDispenser(); assert d.next() == 1000"`
    - **Estimated Complexity**: Low

  - [x]* 1.2 Write property test for RequestIdDispenser — monotonicity and uniqueness
    - **Property 3: Request ID allocation monotonicity and uniqueness**
    - Generate random `start_id` (1–100000), random N allocations (1–1000), random M threads (1–10). Assert all returned IDs are unique, strictly monotonically increasing, and every value >= `start_id`
    - **Validates: Requirements 5.2, 5.3, 5.7**
    - **Requirement Trace**: Req 5.2, 5.3, 5.7
    - **Files Modified**: `tests/unit/core/test_request_ids.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_request_ids.py::test_property_3_monotonicity_and_uniqueness -v` passes
    - **Estimated Complexity**: Medium

  - [x]* 1.3 Write unit tests for RequestIdDispenser
    - Test basic allocation sequence (first call returns `start_id`, second returns `start_id + 1`, etc.)
    - Test `current` property returns last allocated ID
    - Test configurable `start_id` parameter
    - Test thread safety with 10 concurrent threads each allocating 100 IDs
    - Verify `next()` never returns a value below `start_id`
    - **Requirement Trace**: Req 5.2, 5.3, 5.6, 5.7
    - **Files Modified**: `tests/unit/core/test_request_ids.py`
    - **Dependencies**: Task 1.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_request_ids.py -v` passes 100%
    - **Estimated Complexity**: Low

- [x] 2. Extend error hierarchy and classification dict
  - [x] 2.1 Modify `src/core/errors.py` — Add `IBKRConnectionError` and populate `IBKR_ERROR_CLASSIFICATION`
    - Add `IBKRConnectionError(IBKRError)` subclass with `__init__(self, message: str, original_error: Exception | None = None)` that stores the original exception and calls super with `error_code=0, severity="fatal"`
    - Populate `IBKR_ERROR_CLASSIFICATION` dict with codes: 162→"transient", 321→"transient", 326→"fatal", 354→"fatal", 366→"informational", 2104→"informational", 2106→"informational", 2158→"informational"
    - Update `__all__` to include `IBKRConnectionError`
    - **Requirement Trace**: Req 1.5, 6.1
    - **Files Modified**: `src/core/errors.py`
    - **Dependencies**: None (extends existing module)
    - **Testing Criteria**: `python -c "from src.core.errors import IBKRConnectionError, IBKR_ERROR_CLASSIFICATION; assert IBKR_ERROR_CLASSIFICATION[162] == 'transient'; assert IBKR_ERROR_CLASSIFICATION[326] == 'fatal'"`
    - **Estimated Complexity**: Low

  - [x]* 2.2 Write property test for error classification correctness
    - **Property 5: Error code classification correctness**
    - Generate random error codes (0–10000). Assert: codes 162/321 → "transient", 326/354 → "fatal", 366/2104/2106/2158 → "informational". For codes not in the dict: <2000 → treat as "fatal", >=2000 → treat as "informational"
    - **Validates: Requirements 6.1**
    - **Requirement Trace**: Req 6.1
    - **Files Modified**: `tests/unit/core/test_errors.py`
    - **Dependencies**: Task 2.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_errors.py::test_property_5_error_classification -v` passes
    - **Estimated Complexity**: Medium

  - [x]* 2.3 Write unit tests for `IBKRConnectionError` and classification dict
    - Test `IBKRConnectionError` instantiation with message and original_error
    - Test inheritance chain: `IBKRConnectionError` → `IBKRError` → `Exception`
    - Test `original_error` attribute stores the wrapped exception
    - Test classification dict contains all 8 expected codes (162, 321, 326, 354, 366, 2104, 2106, 2158) with correct severity values
    - Test `__all__` includes `IBKRConnectionError`
    - **Requirement Trace**: Req 1.5, 6.1
    - **Files Modified**: `tests/unit/core/test_errors.py`
    - **Dependencies**: Task 2.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/core/test_errors.py -v` passes 100%
    - **Estimated Complexity**: Low

- [x] 3. Update `src/core/__init__.py` exports
  - [x] 3.1 Add `IBKRConnectionError` and `RequestIdDispenser` to `src/core/__init__.py`
    - Import `RequestIdDispenser` from `src.core.request_ids`
    - Import `IBKRConnectionError` from `src.core.errors`
    - Add both to `__all__` (keep alphabetically sorted)
    - **Requirement Trace**: Req 5.1, 1.5
    - **Files Modified**: `src/core/__init__.py`
    - **Dependencies**: Tasks 1.1 and 2.1 must be complete
    - **Testing Criteria**: `python -c "from src.core import IBKRConnectionError, RequestIdDispenser"`
    - **Estimated Complexity**: Low

- [x] 4. Checkpoint — Verify foundation modules
  - Ensure all tests pass: `pytest tests/unit/core/test_request_ids.py tests/unit/core/test_errors.py -v`
  - Run lint: `ruff check src/core/request_ids.py src/core/errors.py src/core/__init__.py`
  - Run format check: `ruff format --check src/core/request_ids.py src/core/errors.py src/core/__init__.py`
  - Ensure all tests pass, ask the user if questions arise.

- [x] 5. Create `src/data/` package init
  - [x] 5.1 Create `src/data/__init__.py` with `__all__` exporting `ResearchClient`
    - Declare `__all__: list[str] = ["ResearchClient"]`
    - Add import of `ResearchClient` from `src.data.research_client` (will be created next)
    - **Requirement Trace**: Req 8.4
    - **Files Modified**: `src/data/__init__.py`
    - **Dependencies**: Task 3.1 must be complete (core exports available)
    - **Testing Criteria**: Import deferred until Task 6.1 creates the module
    - **Estimated Complexity**: Low

- [x] 6. Implement ResearchClient class
  - [x] 6.1 Implement `src/data/research_client.py` — constructor, connection lifecycle, and context manager
    - Create `ResearchClient(EWrapper, EClient)` with constructor accepting `config: IBKRConfig`, `request_id_dispenser: RequestIdDispenser`
    - Implement `TypeError` validation for invalid constructor args (check isinstance)
    - Implement `connect()`: read client_id from config based on `trading_mode`, call `EClient.connect()`, start daemon thread `"ibapi-msg-loop"` running `EClient.run()`, wait on `threading.Event` for `nextValidId` with 10s timeout
    - Implement `disconnect()`: execute the 4-step cleanup sequence (1. EClient.disconnect to close socket, 2. join message loop thread with 5s timeout, 3. drain response queue of stale signals, 4. reset internal state). Skip thread join if thread never started. Handle not-connected case as no-op.
    - Implement `__enter__`/`__exit__` context manager (`__exit__` returns `False`)
    - Implement EWrapper callbacks: `connectAck()`, `nextValidId()`, `connectionClosed()` (poison-pill push)
    - Wrap ALL `EClient.connect()` exceptions as `IBKRConnectionError`
    - Handle thread creation failure: disconnect and raise `IBKRConnectionError`
    - Log with `extra={"domain": "[SYSTEM.DATA]"}` throughout
    - **Requirement Trace**: Req 1.1–1.7, 2.1–2.5, 7.1–7.8, 8.1–8.5, 9.1–9.8, 10.6, 10.7
    - **Files Modified**: `src/data/research_client.py`
    - **Dependencies**: Tasks 1.1, 2.1, 3.1 must be complete
    - **Testing Criteria**: `python -c "from src.data.research_client import ResearchClient"`
    - **Estimated Complexity**: High

  - [x] 6.2 Implement `fetch_historical_data()` method with error handling and retry logic
    - **Connection guard**: First line must check `self.isConnected()` — if `False`, raise `IBKRConnectionError` immediately before allocating request ID
    - Allocate request ID from dispenser, invoke `EClient.reqHistoricalData()` with `formatDate=2`, `keepUpToDate=False`, `chartOptions=[]`
    - Block on `queue.Queue.get(timeout=60)` collecting `_BarDataSignal` objects from `historicalData` callback
    - Handle `_EndSignal` as completion signal
    - Convert `BarData` to canonical dict: timestamp (UTC datetime from epoch string), open/high/low/close (float), volume (float from Decimal)
    - Implement per-code retry logic: error 162 → `time.sleep(60)` + exactly 1 retry (2 attempts max), error 321 → `time.sleep(30)` + up to 3 retries (4 attempts max)
    - Handle error 354 → immediate `IBKRError` raise, error 366 → return empty list
    - Discard partial data on transient error before retry (clear collected bars)
    - Remove request ID from tracking on completion/error
    - Handle `_DisconnectSignal` on queue → raise `IBKRConnectionError`
    - Handle timeout (60s) → raise `IBKRConnectionError`
    - Surface raw IBKR error codes in exception messages: `f"IBKR Error {code}: {message}"`
    - **Requirement Trace**: Req 3.1–3.10, 6.1–6.6, 9.3–9.6, 10.1–10.3, E8
    - **Files Modified**: `src/data/research_client.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: Method exists and accepts correct signature; full verification in tests (Task 8.5)
    - **Estimated Complexity**: High

  - [x] 6.3 Implement `fetch_contract_details()` method
    - **Connection guard**: First line must check `self.isConnected()` — if `False`, raise `IBKRConnectionError` immediately before allocating request ID
    - Allocate request ID, invoke `EClient.reqContractDetails(reqId, contract)`
    - Block on queue with 30s timeout, collect `_ContractDetailsSignal` objects from `contractDetails` callback
    - Handle `_EndSignal` as completion, return list of `ContractDetails` objects
    - Handle errors: fatal codes raise `IBKRError`, transient codes raise `IBKRError` without retry
    - Empty result (no contracts matched) returns empty list without exception
    - Handle `_DisconnectSignal` on queue → raise `IBKRConnectionError`
    - Handle timeout (30s) → raise `IBKRConnectionError`
    - Surface raw IBKR error codes in exception messages: `f"IBKR Error {code}: {message}"`
    - **Requirement Trace**: Req 4.1–4.8, 10.4, 10.5, E8
    - **Files Modified**: `src/data/research_client.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: Method exists and accepts correct signature; full verification in tests (Task 8.6)
    - **Estimated Complexity**: Medium

  - [x] 6.4 Implement `error()` EWrapper callback and internal signal queue routing
    - Override `error(self, reqId, errorTime, errorCode, errorString, advancedOrderRejectJson="")` with exact ibapi 5-parameter signature
    - Classify errors using `IBKR_ERROR_CLASSIFICATION` dict (includes code 326) and fallback rules (unclassified <2000 → fatal, >=2000 → informational)
    - Route error signals to `queue.Queue` for active request IDs via `_ErrorSignal` dataclass
    - Handle reqId=-1 (not request-specific) — log only, don't affect active requests
    - Implement `historicalData()` callback: convert `BarData` to canonical dict, wrap in `_BarDataSignal`, push to queue
    - Implement `historicalDataEnd()` callback: push `_EndSignal` to queue
    - Implement `contractDetails()` callback: wrap in `_ContractDetailsSignal`, push to queue
    - Implement `contractDetailsEnd()` callback: push `_EndSignal` to queue
    - Implement `connectionClosed()` pushing `_DisconnectSignal` onto Response_Queue
    - Log at appropriate levels: INFO for informational, WARNING for transient, ERROR for fatal
    - Surface raw IBKR error codes transparently in all log messages
    - Accept extra `**kwargs` for future ibapi signature compatibility
    - **Requirement Trace**: Req 6.1–6.6, 10.1–10.8
    - **Files Modified**: `src/data/research_client.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: Error classification logic verified in tests (Task 8.5, 8.7)
    - **Estimated Complexity**: Medium

- [x] 7. Checkpoint — Verify lint compliance
  - Run: `ruff check src/data/research_client.py src/data/__init__.py`
  - Run: `ruff format --check src/data/research_client.py src/data/__init__.py`
  - Ensure no violations, ask the user if questions arise.

- [x] 8. Write ResearchClient tests
  - [x]* 8.1 Write property test for config-driven client ID selection
    - **Property 1: Config-driven client ID selection**
    - Generate random `IBKRConfig` instances with `trading_mode ∈ {"live", "paper"}` and random port/host/client_ids. Assert selected client ID equals `client_id_paper` when paper, `client_id_live` when live
    - **Validates: Requirements 1.1**
    - **Requirement Trace**: Req 1.1
    - **Files Modified**: `tests/unit/data/test_research_client.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/test_research_client.py::test_property_1_client_id_selection -v` passes
    - **Estimated Complexity**: Medium

  - [x]* 8.2 Write property test for exception wrapping uniformity
    - **Property 2: Exception wrapping uniformity**
    - Generate random `Exception` subclass instances, mock `EClient.connect` to raise them. Assert `ResearchClient.connect()` always raises `IBKRConnectionError` wrapping the original
    - **Validates: Requirements 1.5**
    - **Requirement Trace**: Req 1.5
    - **Files Modified**: `tests/unit/data/test_research_client.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/test_research_client.py::test_property_2_exception_wrapping -v` passes
    - **Estimated Complexity**: Medium

  - [x]* 8.3 Write property test for BarData to canonical dict conversion
    - **Property 4: BarData to canonical dict conversion preserves data**
    - Generate random `BarData`-like objects with valid float OHLC, Decimal volume, Unix epoch date strings. Assert conversion produces correct UTC datetime, identical float values, and correct Decimal→float volume
    - **Validates: Requirements 3.4, 3.9**
    - **Requirement Trace**: Req 3.4, 3.9
    - **Files Modified**: `tests/unit/data/test_research_client.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/test_research_client.py::test_property_4_bar_conversion -v` passes
    - **Estimated Complexity**: Medium

  - [x]* 8.4 Write unit tests for ResearchClient — connection lifecycle
    - Test `connect()` success with mocked EClient (nextValidId fires)
    - Test handshake timeout (10s) raises `IBKRConnectionError`
    - Test socket failure wrapping (all exception types → `IBKRConnectionError`)
    - Test thread creation failure → disconnect + `IBKRConnectionError`
    - Test `disconnect()` normal flow (thread joined within 5s)
    - Test double-disconnect is a no-op (logged at DEBUG)
    - Test thread join timeout logs WARNING and proceeds
    - Test context manager normal exit (disconnect called)
    - Test context manager exception exit (disconnect still called, exception not suppressed)
    - Test constructor `TypeError` on invalid config (None, wrong type)
    - Test constructor `TypeError` on invalid dispenser (None, wrong type)
    - **Requirement Trace**: Req 1.1–1.7, 2.1–2.5, 7.1–7.8, 8.5
    - **Files Modified**: `tests/unit/data/test_research_client.py`
    - **Dependencies**: Task 6.1 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/test_research_client.py -k "lifecycle" -v` passes 100%
    - **Estimated Complexity**: High

  - [x]* 8.5 Write unit tests for ResearchClient — fetch_historical_data
    - Test full flow with mock `historicalData` + `historicalDataEnd` callbacks returning canonical dicts
    - Test empty result on error 366 (returns empty list, no exception)
    - Test timeout (60s) raises `IBKRConnectionError`
    - Test retry on error 162: 60s backoff, 1 retry, then raise on second failure
    - Test retry on error 321: 30s backoff, 3 retries, then raise on fourth failure
    - Test immediate fatal on error 354 (no retry)
    - Test partial data discard: bars collected before transient error are discarded on retry
    - Test mid-request disconnect (`_DisconnectSignal`) raises `IBKRConnectionError`
    - Test request ID removed from tracking after successful completion
    - Test request ID removed from tracking after error termination
    - **Requirement Trace**: Req 3.1–3.10, 6.1–6.6
    - **Files Modified**: `tests/unit/data/test_research_client.py`
    - **Dependencies**: Task 6.2 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/test_research_client.py -k "historical" -v` passes 100%
    - **Estimated Complexity**: High

  - [x]* 8.6 Write unit tests for ResearchClient — fetch_contract_details
    - Test full flow with mock `contractDetails` + `contractDetailsEnd` callbacks
    - Test empty result (no contracts matched) returns empty list
    - Test timeout (30s) raises `IBKRError` with severity="fatal"
    - Test fatal error code (354) raises `IBKRError`
    - Test transient error code (162/321) raises `IBKRError` without retry
    - Test mid-request disconnect raises `IBKRConnectionError`
    - Test multiple `contractDetails` callbacks for ambiguous contract (all returned in list)
    - **Requirement Trace**: Req 4.1–4.8
    - **Files Modified**: `tests/unit/data/test_research_client.py`
    - **Dependencies**: Task 6.3 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/test_research_client.py -k "contract" -v` passes 100%
    - **Estimated Complexity**: Medium

  - [x]* 8.7 Write unit tests for ResearchClient — logging compliance
    - Verify all log records include `extra={"domain": "[SYSTEM.DATA]"}` via caplog inspection
    - Verify correct log levels: INFO for connection/disconnect/request submission, DEBUG for bar reception, WARNING for transient errors, ERROR for fatal errors, CRITICAL for connection failures
    - Verify no `print()` statements in module via source file grep
    - Verify `logging.getLogger(__name__)` is used (not custom logger names)
    - **Requirement Trace**: Req 9.1–9.8
    - **Files Modified**: `tests/unit/data/test_research_client.py`
    - **Dependencies**: Task 6.4 must be complete
    - **Testing Criteria**: `pytest tests/unit/data/test_research_client.py -k "logging" -v` passes 100%
    - **Estimated Complexity**: Medium

- [x] 9. Final checkpoint — Full test suite verification
  - Run: `pytest tests/unit/core/test_request_ids.py tests/unit/core/test_errors.py tests/unit/data/test_research_client.py -v`
  - Run: `ruff check src/core/request_ids.py src/core/errors.py src/core/__init__.py src/data/research_client.py src/data/__init__.py`
  - Run: `ruff format --check src/core/request_ids.py src/core/errors.py src/core/__init__.py src/data/research_client.py src/data/__init__.py`
  - Ensure all tests pass, ask the user if questions arise.

- [x] 10. Integration test — Real paper TWS connection smoke test
  - [x] 10.1 Write integration smoke test requiring live paper TWS connection
    - Test connects to paper TWS/IB Gateway using config from `config/config.yaml` (paper mode)
    - Test `fetch_contract_details()` for AAPL STK SMART/NASDAQ USD — verifies at least 1 ContractDetails returned with valid tradingHours
    - Test `fetch_historical_data()` for AAPL, "1 D" duration, "4 hour" bar size — verifies non-empty bar list with valid canonical dict keys and UTC timestamp
    - Test `disconnect()` completes cleanly without exceptions
    - Test context manager lifecycle: `with ResearchClient(...) as client:` connects and disconnects
    - Mark test with `@pytest.mark.integration` and `@pytest.mark.requires_tws` so it is excluded from CI but runnable manually via `pytest -m integration`
    - **Requirement Trace**: Req 1.1–1.7, 2.1–2.5, 3.1–3.10, 4.1–4.8 (end-to-end validation)
    - **Files Modified**: `tests/integration/data/test_research_client_live.py`
    - **Dependencies**: Tasks 6.1–6.4 and Task 9 must be complete. Paper TWS/IB Gateway must be running on configured port.
    - **Testing Criteria**: `pytest tests/integration/data/test_research_client_live.py -v -m integration` passes with paper TWS running
    - **Estimated Complexity**: Medium

## Notes

- Integration tests (deferred to Feature 2.2) MUST use a real TWS/IB Gateway paper connection — no mock TWS socket simulators. Unit tests in this spec use mocked ibapi methods only.
- **Task 10 (integration smoke test)** requires paper TWS/IB Gateway running on the configured port. It is marked `@pytest.mark.integration` and excluded from automated CI. Run manually with `pytest -m integration`.
- Tasks marked with `*` are optional and can be skipped for faster MVP
- Each task references specific requirements for traceability
- Checkpoints ensure incremental validation before progression
- Property tests validate universal correctness properties from the design document
- Unit tests validate specific examples and edge cases
- The dependency chain is strictly leaf-first: request_ids → errors → __init__ exports → data package → research_client → tests
- All test files go in `tests/unit/core/` and `tests/unit/data/` mirroring `src/` structure
- No `print()` statements anywhere — all output via `logging` framework
- ibapi multiple inheritance is an exempt pattern (system_standards.md §2)

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1", "2.1"] },
    { "id": 1, "tasks": ["1.2", "1.3", "2.2", "2.3", "3.1"] },
    { "id": 2, "tasks": ["5.1"] },
    { "id": 3, "tasks": ["6.1"] },
    { "id": 4, "tasks": ["6.2", "6.3", "6.4"] },
    { "id": 5, "tasks": ["8.1", "8.2", "8.3", "8.4", "8.5", "8.6", "8.7"] },
    { "id": 6, "tasks": ["10.1"] }
  ]
}
```
