---
paths:
  - "src/strategy/**"
  - "src/indicators/**"
  - "src/backtest/**"
  - "src/execution/**"
  - "src/core/**"
---

# Contracts — OOP, Strategy Interface, Signals, Evaluation & Data Boundary

## 1. OOP Principles

### Encapsulation
- NEVER access private attributes (`_`-prefixed) from outside the owning class.
- No module-level mutable global state. All state encapsulated in class instances.
- `__all__` in every public package `__init__.py`.
- `@property` for read-only access. No external attribute mutation.
- No monkey-patching or runtime attribute injection.

### Composition Over Inheritance
- Prefer composition (constructor injection) over deep hierarchies. Max inheritance depth: 2 (Base → Concrete).
- Exemptions: Pydantic `BaseModel`, ibapi `EWrapper`, Zipline `TradingAlgorithm`.
- `abc.ABC` ONLY for polymorphic interfaces (`BaseStrategy`, `AbstractStrategyEvaluator`).
- No multiple inheritance for internal classes (third-party patterns exempt).

### Dependency Injection
- Inject all external dependencies (config, DB connections, queues, notifiers) via constructor.
- Default parameter values permitted for optional collaborators.
- NEVER use global singletons for stateful services. Pass explicitly.
- Every dependency injectable for mock substitution in tests.
- Pydantic models exempt (use `model_validate`, field defaults).

### Interface Segregation & Single Responsibility
- Interfaces small and focused. No "god interfaces" with 10+ abstract methods.
- Each class has exactly ONE reason to change.
- Separate I/O adapters, computation engines, and state managers into distinct classes.
- No "manager" classes accumulating unrelated responsibilities.

### Decorators
- Permitted for cross-cutting concerns (`@functools.lru_cache`, `@functools.wraps`, `@property`).
- Custom decorators MUST preserve type signatures via `typing.ParamSpec`/`TypeVar`.
- No decorators with hidden state or non-obvious side effects.
- Decorator overhead MUST NOT violate 100ms computation budget (>0.1ms on hot paths requires justification).

### Context Managers
- Use `with` for SQLite connections, file handles, and bounded-lifetime resources.
- Every opened resource MUST have a deterministic close path.
- Custom context managers via `contextlib.contextmanager` permitted for domain patterns.

---

## 2. BaseStrategy Interface

Reference implementation: `src/strategy/base.py` (already built).

### Contract Summary
- Inherits from `abc.ABC`. All strategies MUST implement: `name`, `timeframe`, `min_warmup_bars`, `generate_signals()`, `on_fill()`.
- `name` → `str` matching `[a-z][a-z0-9_]*`, 1-64 chars.
- `timeframe` → one of: `"1 min"`, `"5 mins"`, `"15 mins"`, `"1 hour"`, `"4 hours"`, `"1 day"`.
- `min_warmup_bars` → `int >= 1`.
- `generate_signals(data: pd.DataFrame) -> dict` — pure computation, deterministic, no I/O.
- `on_fill(fill_event: dict) -> None` — informational only, no I/O.
- `exit_reason(data: pd.DataFrame) -> str | None` — optional closing rule, see below.
- `extra_symbols` → `list[str]`, default empty. Symbols that it reads without trading them, also of another market. What it trades must be of one market.

### Built Strategies
- A strategy built from components is a definition (`src/strategy/definition.py`), which is the `parameters` of `RuleStrategy` or `RankedRuleStrategy`. No code is generated.
- A new component is one class in `components.py`, added to `VALUES` or `CONDITIONS`, with its tests in `tests/unit/strategy/test_components.py`. It looks back only, gives `nan` where a value is missing, and `lookback` says how many bars it needs. Forms and commands pick it up by themselves.
- These files are part of every release that uses them, so after a change run `research.py recheck`.

### Entries That Wait for a Level (breakouts)
- `metadata.entry_stop_price` sends the entry as a stop order: a buy starts once the price rises to it, a short sale once it falls to it. `metadata.limit_price` is then the worst price accepted, at or beyond the level, else the signal is invalid.
- The strategy gives the level again on each run for as long as it wants the entry. Nothing is sent while it holds the position.
- Engines that cannot simulate this (Zipline, the universe adapter, the pipeline's close-fill run) stop with an error. Use `research.py strategy-backtest` or the simulator's `STOP` fill model.

### Closing Rules
- `ask_strategy()` in `src/strategy/decision.py` is the only way to run a strategy, live and in the backtest. It sets the inputs, calls the closing rule if there is a position, and then asks for a signal.
- Inputs that the runner sets before each call: `self.position` (`PositionView` or `None`: side, quantity, average entry price, sessions held) and `self.other_bars` (bars by extra symbol, up to the last session before today in the market of that symbol).
- `exit_reason()` returns a short text to close the whole position at the next open, or `None` to hold. The text is saved with the order and the trade. Any other answer is an error.
- After it closes, the strategy is not asked for a signal in that run. The next signal comes with the next run.
- A `paused` strategy is still run, so that its closing rule works, but the risk gate rejects every order that opens or adds. An isolated or disabled one is not run. Its stop-loss and target stay at the broker.
- A zero signal closes nothing.

### Strategy Implementation Rules
- No I/O (network, disk, database) inside `generate_signals()`, `exit_reason()` or `on_fill()`.
- Same bars, position and parameters MUST produce the same output (determinism). Keep no state between calls.
- All configurable parameters in `self.parameters` dict validated via Pydantic model.
- No imports from `src/gateway/`, `src/execution/` or `src/backtest/`.
- No hardcoded numeric thresholds — all values via `self.parameters["key"]`.

### BaseUniverseStrategy Interface

Reference implementation: `src/strategy/base_universe.py`.

A parallel ABC for factor-based strategies that scan a universe of instruments and output a target portfolio. Coexists with `BaseStrategy` — both types active in the same live process.

#### Contract Summary
- Inherits from `abc.ABC`. All universe strategies MUST implement: `name`, `universe_symbols`, `rebalance_frequency`, `min_warmup_bars`, `generate_portfolio()`, `on_fill()`.
- `name` → `str` matching `[a-z][a-z0-9_]*`, 1-64 chars (same as BaseStrategy).
- `universe_symbols` → `list[str]` — the full set of instruments to scan (up to 500).
- `rebalance_frequency` → one of: `"daily"`, `"weekly"`, `"monthly"`.
- `min_warmup_bars` → `int >= 1`.
- `generate_portfolio(universe_data: dict[str, pd.DataFrame]) -> PortfolioTarget` — pure computation, deterministic, no I/O.
- `on_fill(fill_event: dict) -> None` — informational only, no I/O.

#### Key Differences from BaseStrategy
- Input: `dict[str, pd.DataFrame]` (universe of OHLCV data) instead of single `pd.DataFrame`.
- Output: `PortfolioTarget` (target weights for ~20 positions) instead of `SignalOutput` (single signal).
- No `timeframe` property — universe strategies consume EOD daily data only.
- No per-trade SL/TP brackets — risk managed at portfolio level (weight limits, sector caps).
- Computation budget: relaxed (10-30s) vs 100ms for single-symbol strategies.
- Execution: scheduled-wake rebalance (daily/weekly/monthly), not per-bar dispatch.

#### PortfolioTarget Model (in `src/strategy/models.py`)
```python
@dataclass(frozen=True)
class PortfolioTarget:
    """Target portfolio from a universe strategy."""
    positions: dict[str, float]      # symbol → target weight (0.0 = exit, sum ≤ 1.0)
    confidence: float                # aggregate confidence [0.0, 1.0]
    metadata: dict[str, object]      # audit trail (factor scores, rankings, etc.)
    limit_prices: dict[str, float]   # optional entry prices; without one: near the last close, in the auction
    entry_stop_prices: dict[str, float]  # optional levels that a buy waits for; its limit_price is then the worst price
```

#### Implementation Rules (same spirit as BaseStrategy)
- No I/O inside `generate_portfolio()` or `on_fill()`.
- Same universe_data input MUST produce same PortfolioTarget output (determinism).
- All configurable parameters in `self.parameters` dict validated via Pydantic model.
- No imports from `src/gateway/`, `src/execution/` or `src/backtest/`.
- No hardcoded numeric thresholds — all values via `self.parameters["key"]`.
- Position weights in output MUST be non-negative and finite. Sum validated by execution layer.

---

## 3. DataFrame-to-Array Boundary

### Strategy receives `pd.DataFrame` (OHLCV, UTC DatetimeIndex).
### Indicators receive `np.ndarray` (1-D float64) only.

Transition via `DataFrameAdapter.extract()` in `src/indicators/adapter.py` (already built):
- NEVER pass raw `pd.Series` or `pd.DataFrame` to indicator functions.
- NEVER scatter `df["close"].values` calls — all extraction through the adapter.
- Indicator functions accept and return `np.ndarray` (1-D float64). No pandas types in signatures.

---

## 4. Signal Contract

### Output Schema (validated via `SignalOutput` Pydantic model in `src/strategy/models.py`)

```python
class SignalMetadata(BaseModel):
    model_config = {"strict": True}
    stop_loss_price: float = Field(gt=0)
    take_profit_price: float = Field(gt=0)

class SignalOutput(BaseModel):
    model_config = {"strict": True}
    signal: int = Field(ge=-1, le=1)       # -1=short, 0=flat, 1=long
    confidence: float = Field(ge=0.0, le=1.0)
    target_position_size: float            # ABSOLUTE units (shares/contracts)
    metadata: SignalMetadata               # Required SL/TP for bracket attachment
    capital_share: float | None = None     # above 0, up to 1: size as a share of the strategy's capital
```

### Signal Rules
- Integer values only (`-1`, `0`, `1`). String aliases are documentation only.
- Validate every signal via `SignalOutput` before routing to execution manager.
- `target_position_size` is absolute quantity (not percentage). Execution manager computes delta.
- With `capital_share`, the runner works out whole shares from the strategy's allocated capital of that morning (base currency) and the last close converted into it (`shares_for_capital()` in `src/core/order_rules.py`). `target_position_size` must then be 0 to close, or any value above 0. A position on the same side keeps its size.
- `metadata` MUST include indicator values used in signal decision (audit trail).
- NEVER return `None`. If no signal computable: `{"signal": 0, "confidence": 0.0, "target_position_size": 0.0, "metadata": {"stop_loss_price": ..., "take_profit_price": ...}}`.

**Note**: `SignalOutput` applies to `BaseStrategy` only. Universe strategies (Phase 8) use `PortfolioTarget` as their output model — validated separately at the universe execution layer.

---

## 5. Pydantic Validation Boundaries

Three critical checkpoints — all data crossing trust boundaries MUST pass through Pydantic:

1. **Config** → `SystemConfig` model → fail: `sys.exit(1)` before any socket opened.
2. **TWS Callbacks** → event-specific models (MarketEvent, FillEvent, etc.) → fail: log WARNING + discard.
3. **Strategy Output** → `SignalOutput` (single-symbol) or `PortfolioTarget` (universe) → fail: log ERROR + skip signal.

- `strict=True` mandatory for all live execution path models.
- NEVER pass unvalidated dicts to business logic.

---

## 6. Dynamic Parameters & Validation

- Every strategy defines a Pydantic `BaseModel` subclass for its parameter set.
- Create strategies with `build_strategy(cls, parameters)` from `src/strategy/parameters.py` only. It fills in defaults and raises `ParameterError` for a wrong, unknown or non-finite value → prevent activation.
- A strategy with its own `__init__` passes `parameters` on to `super().__init__()`, or it is refused.
- Parameters referenced exclusively via `self.parameters["key"]`. It is a copy, so a change has no effect.
- Serialize active parameter set to JSON for backtest registry records.

---

## 7. Determinism Verification

Before any strategy enters the parameter sweep pipeline:
1. Instantiate with fixed parameters.
2. Feed identical synthetic OHLCV data three times.
3. Assert byte-identical output dicts across all runs, without a position, and with a long and a short one including `exit_reason()`.
4. Failure → reject with status `non_deterministic`, block from sweep.

- Run as FIRST validation step before smoke tests or parameter sweeps.
- No `random.random()` or `np.random.rand()` without seed in `self.parameters["random_seed"]`.
- No disk/network/clock access inside `generate_signals()`.

---

## 8. Polymorphic Evaluation Framework

### Interface

```python
class AbstractStrategyEvaluator(abc.ABC):
    @property
    @abc.abstractmethod
    def metric_name(self) -> str: ...

    @abc.abstractmethod
    def evaluate(self, in_sample_metrics: dict, out_of_sample_metrics: dict) -> bool:
        """Return True if strategy SHOULD BE DISCARDED."""
        ...
```

### Canonical Evaluators
- `SharpeRatioEvaluator`: discard if `(IS_Sharpe - OOS_Sharpe) / IS_Sharpe > 0.35` (configurable).
- `MaxDrawdownEvaluator`: discard if `OOS_MaxDD > 1.5 * IS_MaxDD` (configurable).

### Pipeline
- OR-gate composition: ANY evaluator returning `True` → discard.
- Active evaluators read from `config.yaml → backtest.evaluation_metrics`.
- Log per-evaluator results (WARNING for failures, INFO for passes).
- Include all evaluation results in discard metadata.

### Discard Protocol
- Move `.py` to `src/strategy/.failed_strategies/` (NEVER delete).
- Generate companion `{name}_metadata.json` with: source_hash, parameters, IS/OOS metrics, evaluation results, discard reason, periods.
- `.failed_strategies/` in `.gitignore`.
- No re-activation without explicit operator intervention.

---

## 9. Friction Fidelity — Mandatory Transaction Costs

- Commission AND slippage applied to EVERY simulated trade (IS and OOS).
- Slippage as adverse price movement: BUY at `price + slippage`, SELL at `price - slippage`.
- Minimum commission floor enforced (e.g., $1.00/order for equities).
- All metrics (Sharpe, Sortino, drawdown) computed AFTER friction.
- Pre-evaluation gate: post-friction Sharpe ≤ 0 → immediate discard before polymorphic evaluation.
- Total friction cost logged as % of gross PnL in backtest reports.
- The strategy backtest takes the costs of a symbol's market: `backtest.london_costs` by listing currency for London, else `backtest.transaction_costs.equities`.

### Default Costs (from config.yaml)
- US equities: $0.005/share, $1.00 min, 0.5% max
- London funds: 0.05% of the value, at least 3.00 GBP or 4.00 USD, no maximum
- Futures: $0.85/contract
- Options: $0.65/contract, $1.00 min
- FX: 0.2 basis points
- Default slippage: 2 bps per side

---

## 10. Virtual Ledger — Strategy-Level Accounting

Each active strategy maintains independent virtual position ledger in `live_state.sqlite`:

```sql
CREATE TABLE IF NOT EXISTS strategy_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,              -- 'LONG' | 'SHORT' | 'FLAT'
    quantity REAL NOT NULL,
    avg_entry_price REAL NOT NULL,
    entry_time TEXT NOT NULL,
    last_update_time TEXT NOT NULL,
    perm_id INTEGER,
    unrealized_pnl REAL NOT NULL DEFAULT 0.0,
    realized_pnl REAL NOT NULL DEFAULT 0.0,
    currency TEXT NOT NULL DEFAULT 'USD', -- of the prices and of realized_pnl
    gbp_rate REAL,                        -- entry rates, weighted by cost
    usd_rate REAL,
    UNIQUE(strategy_name, symbol)
);

CREATE TABLE IF NOT EXISTS strategy_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    trade_time TEXT NOT NULL,
    side TEXT NOT NULL,              -- 'BUY' | 'SELL'
    quantity REAL NOT NULL,
    fill_price REAL NOT NULL,
    perm_id INTEGER NOT NULL,
    commission REAL NOT NULL DEFAULT 0.0,
    realized_pnl_delta REAL NOT NULL DEFAULT 0.0,
    exit_reason TEXT,                -- why the position got smaller, NULL for an entry
    release_id TEXT,                 -- the release of the order that filled
    currency TEXT NOT NULL DEFAULT 'USD',
    commission_currency TEXT NOT NULL DEFAULT 'USD',
    gbp_rate REAL, usd_rate REAL,    -- rate of the day of the fill
    price_pnl_gbp REAL, currency_pnl_gbp REAL, price_pnl_usd REAL, currency_pnl_usd REAL,
    commission_gbp REAL, commission_usd REAL
);
```

- Update on every fill event. Persist to SQLite on every fill + periodic heartbeat (30s default).
- No shared state between strategy instances.
- Use `decimal.Decimal` for PnL calculations (convert to float for SQLite storage only).
- Positions and `realized_pnl` are in the listing's currency. Never add them across symbols: use `VirtualLedger.valuation()` or `values()` with a view currency, which count each entry at its own rate.
- `_write_position()` in `state.py` is the only statement that writes `strategy_positions`. A new column goes there.
- Rehydrate from SQLite on process restart before activating strategies. The FIFO lots come back from `strategy_trades`, so average price and profit stay the same.
- FIFO cost basis for realized PnL.

---

## 11. Computation Time Budget

- Timeframe-proportional budget per `generate_signals()` invocation:

| Timeframe | Default Budget (ms) | Rationale |
|-----------|-------------------|-----------|
| 1 min     | 50                | Fires every 60s — tight budget to avoid cascading delays |
| 5 mins    | 100               | Standard baseline |
| 15 mins   | 200               | Lower dispatch frequency allows more complex analysis |
| 1 hour    | 500               | Hourly strategies need room for multi-indicator computation |
| 4 hours   | 1000              | Infrequent dispatch, complex regime analysis typical |
| 1 day     | 2000              | Once-per-day wake — generous budget for full-universe scans |

- Configured via `strategy.computation_time_budgets_ms` dict in `config.yaml`. Falls back to `strategy.computation_time_budget_ms` (flat default: 100ms) for any timeframe not explicitly mapped.
- Safety validation at config load: budget_ms MUST be < (timeframe_seconds × 0.1) for each entry. Violation → `ConfigurationError` at startup.
- Measured via `time.perf_counter_ns()` after execution.
- `asyncio.wait_for(timeout=budget_ms*2/1000)` as hard safety net for infinite loops.

### Escalation
- Within budget → reset consecutive counter.
- Exceed budget (≥1 consecutive) → WARNING, skip signal (do NOT forward to execution manager).
- ≥3 consecutive violations → CRITICAL, disable strategy, flatten positions, lock from reactivation.

---

## 12. Boot Reconciliation — Position Verification

On every `live.py` startup, BEFORE activating any strategy:
1. Request all positions via `reqPositions()`.
2. Query SQLite: `SELECT * FROM strategy_positions`.
3. Compare: `sum(virtual_qty per symbol across all strategies) == physical_qty per symbol`, by ticker and currency. A broker position in another currency than the symbol's listing is not Atlas's, and is never adopted.
4. ANY discrepancy (even 1 share) → CRITICAL notification, and every strategy that trades, holds or has an order in that symbol is paused. With `auto_adopt` Atlas takes over IBKR's figure. With `halt_and_alert` it changes nothing, and does not start. The same holds at a start, after a reconnection and while running (`src/execution/state/outside_changes.py`).
5. A difference is booked as a trade with `exit_reason` `outside`. It first reduces positions, the one without a strategy (`orphan`) before others, then goes to holders by the size of their positions. The rest belongs to no strategy.
6. The price comes from IBKR's executions, or for a new position from its cost. IF neither fits, THEN an estimate counts, and the trade keeps `price_unknown = 1` until the operator enters the price (`live.py price`).

- Block all order submissions until reconciliation passes.
- Write incident journal on discrepancy.

---

## 13. Strategy Lifecycle States

```
discovered → validated → backtested → promoted → active → paused → disabled
                                                   │         │
                                                   └─ flatten → flattened
```

| State | Market Data | Signals | Orders |
|-------|-------------|---------|--------|
| `active` | Yes | Yes | Yes |
| `paused` | Yes | Yes, saved with the reason why no order was opened | Exits only |
| `flattened` | No | No | No |
| `isolated` | No | No | Its stop-loss and target only |
| `disabled` | No | No | Its stop-loss and target only |

- State persisted in `live_state.sqlite`. Survives restarts.
- IF a paused strategy fails, THEN it is isolated, like an active one.
- Transitions logged to audit DB with timestamp, previous/new state, trigger reason.
- Invalid transitions raise error and are rejected.

### Releases
- Live trading runs releases only. A release is a copy of the strategy's code, parameters, symbols, schedule and settings as they were in the backtest, saved by `research.py promote` in `strategy_releases` (`src/core/releases.py`).
- `promote` takes only the run that a passed check on unseen data made. The check, its walk-forward and, if numbers were ever tried over ranges, its search must have tested exactly this form with today's costs (`src/backtest/promotion.py`). No option skips a step. Tests that begin after them use `tests/passed_steps.py`.
- The portfolio file of the account (`config/portfolio_paper.yaml`, `src/core/portfolio.py`) lists release names and weights. It becomes `execution.strategies` and `capital.strategy_weights`. `live.py` does not start if `instruments`, `universe_strategies` or `strategy_dispatch_modes` are set in the file, because the release decides them.
- IF a release is missing, damaged, paper-only in live mode, or fails the validation gate, THEN that strategy does not trade, with a CRITICAL alert. The others do.
- IF shared code or a setting that affects trades changed since the backtest, THEN the strategy only closes until `research.py recheck` finds the same trades, or it is promoted again. Both take effect at the next start.
- A release goes to paper first. `research.py go-live` with the config of the live account puts the same release into use there (`live_releases`), if paper has shown what `src/core/paper_evidence.py` asks for and the backtest gives the same result with the live settings. Each account has its own release under a name, so read them with `ReleaseStore.of(config)`.
- `promotion.allow_live` in the live config and `allow_live_start` in `config/dashboard.yaml` are off. Only Adam changes them.
- In the live account a release trades `promotion.live_start_share` of its weight until the portfolio file names it under `full_weight_release`. `load_releases()` works this out, so the rest of Atlas sees only the weight that counts.
- Signals, orders and trades carry the `release_id`.
- All symbols of a release, extra ones included, belong to one market. An account trades only one symbol of a `group`, across all releases in use.
- The `execution.listings` entries of a release's symbols are among its tested settings, so a change needs `recheck` or a new promotion.
- A release holds in `expected` what the drift check compares with: the returns of its unseen days, its usual number of closings and the assumed slippage. A release without it trades and is not measured.
- NEVER add a way to trade a strategy without a release, for tests either. Tests make releases in their own temporary database.
