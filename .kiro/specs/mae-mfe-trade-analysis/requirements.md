# Requirements Document

## Steering Documentation Map

| Steering File | Relevance | Key Constraints Referenced |
|---|---|---|
| `architecture.md` | PRIMARY | §3 Module structure (`src/backtest/trade_analysis.py`), §4 cross-contamination (backtest CANNOT import from gateway/execution), §9 `__all__` exports, §5 native host execution |
| `contracts.md` | PRIMARY | §3 DataFrame-to-Array boundary (indicators receive `np.ndarray` via `DataFrameAdapter`), §8 polymorphic evaluation framework (pattern reference), §9 friction fidelity (trades include transaction costs) |
| `tech_constraints.md` | SECONDARY | §1 float64 for signal/indicator layer, §3 import security denylist, §5 test coverage (80% standard path), §8 Ruff compliance |
| `data_pipeline.md` | SECONDARY | §5 canonical DataFrame schema (OHLCV + optional `synthetic`), Parquet storage format |
| `spec_generation_framework.md` | PRIMARY | §9 Phase 9B rules (additive only, RealTest-inspired, documentation-based extraction), §6 anti-overengineering, §7 File Location Map (`trade_analysis.py`), §9a forward-compatibility |
| `product_requirements.md` | SECONDARY | RP-01/RP-02 reporting integration, BT-03 metrics, §3 logging domain tags (`[SYSTEM.DATA]`) |
| `execution_live.md` | NOT APPLICABLE | Research-only tool — no live execution path, no order submission, no risk gates |

## Spec Phase Issues Cross-Reference

| Issue # | Relevance | Resolution |
|---|---|---|
| #19 | DIRECTLY RELEVANT — visualization engine decision | Use plotly as primary chart renderer (vectorbt charts where applicable). Headless rendering only — `write_html()` and `write_image()` for static HTML/PNG output. No `fig.show()` calls. Consistent with spec_phase_issues #19 resolution and existing `reporting.py` / `monte_carlo.py` pattern. |
| #16 | TANGENTIALLY RELEVANT — position sizing | MAE analysis directly informs stop-loss calibration, which feeds into sizing rule evaluation (Fixed Fractional, ATR-Scaled from `sizing_rules.py`). This feature provides the analytical data; Feature 3.4b consumes it. Informational coupling only — no code dependency. |
| #5 | TANGENTIALLY RELEVANT — synthetic bar flag | Synthetic bars (OHLC = previous close, volume = 0) are transparently handled during MAE/MFE computation. A synthetic bar within a trade holding period contributes its close (= previous real close) to the min/max calculation, which is mathematically correct — the price did not move. No special filtering required. |
| All others | NOT APPLICABLE | Feature 9.5 is a research-only analytical tool. No live path, no TWS connection, no order submission, no janus threading, no state persistence in `live_state.sqlite`, no capital allocation, no kill switch interaction. |

## Audit & Backlog Cross-Reference

### audit_notes.md

- **Track C C-14 (synthetic in Parquet)**: `ParquetStore._validate_schema()` now accepts the optional `synthetic` column. MAE/MFE computation reads OHLCV columns only via `df["high"].to_numpy()` / `df["low"].to_numpy()` — the `synthetic` column is ignored at the data extraction boundary.
- **Track B `BAR_SIZE_MINUTES` consolidation**: Feature 3.9 review resolved the triple-copy issue by consolidating `BAR_SIZE_MINUTES` into `src/core/const.py`. This feature MUST use `BAR_SIZE_MINUTES` from `src/core/const.py` for any bar-size-to-duration conversions — no new private copy.
- **Track C C-13 (`AllOf` combinator)**: Not directly consumed by this feature, but entry-factor indicator computation uses the same `src/indicators/core.py` functions. No impact.

### review_backlog.md

- **No directly relevant open T2 items.** The "correlation.py integration test" T2 is unrelated. The "Portfolio Construction CLI" T3 is adjacent (downstream consumer of MAE/MFE results for sizing calibration) but not blocking.
- **Feature 3.3b dead code removal**: Resolved (2026-09-05). No residual impact.

## Introduction

This feature adds Maximum Adverse Excursion (MAE) and Maximum Favorable Excursion (MFE) analysis to the research pipeline. MAE measures the worst intra-trade drawdown experienced during each trade's holding period; MFE measures the best unrealised profit reached before exit. Together, they reveal how far trades move against and in favor of the trader before closing, enabling empirical calibration of stop-loss and take-profit levels.

The analysis is source-agnostic: it accepts trade records from any backtest engine (vectorbt, Zipline, adhoc builder, future Portfolio Simulator, or CSV import) through a common `TradeRecord` model, combined with intra-trade OHLCV price data from the Parquet store for bar-by-bar excursion computation.

This is a Phase 9B feature — additive only, no modification to any existing module's behavior.

## Glossary

- **Trade_Analyzer**: The primary orchestrator class (`TradeAnalyzer`) in `src/backtest/trade_analysis.py` that computes MAE/MFE for a collection of trades.
- **TradeRecord**: A Pydantic model representing a single completed round-trip trade with entry/exit bar indices, prices, side, and PnL.
- **MAE (Maximum Adverse Excursion)**: The largest unfavorable price movement during a trade's holding period, measured from the entry price. For LONG trades: `entry_price - min(Low[entry_bar..exit_bar])`. For SHORT trades: `max(High[entry_bar..exit_bar]) - entry_price`. Always non-negative.
- **MFE (Maximum Favorable Excursion)**: The largest favorable price movement during a trade's holding period, measured from the entry price. For LONG trades: `max(High[entry_bar..exit_bar]) - entry_price`. For SHORT trades: `entry_price - min(Low[entry_bar..exit_bar])`. Always non-negative.
- **Excursion_Value_Mode**: One of three units for expressing MAE/MFE: `"dollar"` (absolute dollar amount), `"percent_entry"` (percentage of entry price), or `"percent_position"` (percentage of total position notional value at entry).
- **Entry_Factor**: An indicator value computed at each trade's entry bar, used as a sort/color axis on scatter plots to assess whether the indicator has predictive power over excursion behavior.
- **Trade_Side**: The direction of a trade: `"LONG"` or `"SHORT"`. Determines which price extremes constitute adverse vs. favorable excursion.
- **Holding_Period**: The bars from `entry_bar` through `exit_bar` inclusive over which excursion is computed.
- **ParquetStore**: The existing historical data reader (`src/data/historical/parquet_store.py`) that provides OHLCV DataFrames.
- **TRADE_RECORD_DTYPE**: The NumPy structured array dtype defined in `src/backtest/_numpy_fallback.py` used by `VectorbtAdapter` and the NumPy fallback simulator for trade record output.
- **Chart_Renderer**: The existing chart rendering class in `src/backtest/reporting.py` used for plotly-based headless chart generation.

## Requirements

### Requirement 1: TradeRecord Input Model

**User Story:** As a researcher, I want to provide trade data from any backtest engine in a unified format, so that MAE/MFE analysis works regardless of which engine produced the trades.

#### Acceptance Criteria

1. THE Trade_Analyzer SHALL accept a list of one or more TradeRecord objects as input, where each TradeRecord contains the following required fields: entry bar index (non-negative integer), exit bar index (non-negative integer), entry price (positive finite number), exit price (positive finite number), trade side (string), PnL (finite number), and quantity (positive finite number representing shares or contracts); and the following optional field: position size (positive finite number representing total notional value).
2. WHEN a TradeRecord has a negative entry bar index, a negative exit bar index, or an entry bar index greater than or equal to its exit bar index, THE Trade_Analyzer SHALL reject that record with a validation error indicating which index constraint was violated.
3. WHEN a TradeRecord has a non-positive or non-finite entry price, a non-positive or non-finite exit price, a non-positive or non-finite quantity, or a non-finite PnL, THE Trade_Analyzer SHALL reject that record with a validation error indicating which field failed validation.
4. IF a TradeRecord does not include an explicit position size value, THEN THE Trade_Analyzer SHALL compute position size as entry price multiplied by quantity from that record.
5. IF a TradeRecord includes a position size value that is non-positive or non-finite, THEN THE Trade_Analyzer SHALL reject that record with a validation error indicating the invalid position size.
6. THE Trade_Analyzer SHALL accept trades with side `"LONG"` or `"SHORT"` and reject any other side value with a validation error.
7. WHEN the Trade_Analyzer receives an empty list of TradeRecord objects, THE Trade_Analyzer SHALL reject the input with a validation error indicating that at least one trade is required.

### Requirement 2: Trade Source Adapters

**User Story:** As a researcher, I want adapter functions that convert output from each backtest engine into TradeRecord lists, so that I do not need to manually transform data.

#### Acceptance Criteria

1. THE Trade_Analyzer module SHALL provide an adapter function that converts a `TRADE_RECORD_DTYPE` structured NumPy array (from `VectorbtAdapter` or NumPy fallback), a close price array, and a per-trade side indicator into a list of TradeRecord objects. Since `TRADE_RECORD_DTYPE` contains no `side` or `quantity` field, the adapter SHALL use the supplied side indicator to populate the TradeRecord `side` field (`"LONG"` or `"SHORT"` per trade), default `quantity` to 1.0, and compute `position_size` as `entry_price × quantity`. The close price array length SHALL be greater than the maximum `exit_bar` value in the trade records. These field-derivation rules apply identically to the adapters in criteria 2 and 3, which consume the same `TRADE_RECORD_DTYPE` source format.
2. THE Trade_Analyzer module SHALL provide an adapter function that converts Zipline portfolio engine results (from `VectorbtPortfolioAdapter` trade records) into a list of TradeRecord objects.
3. THE Trade_Analyzer module SHALL provide an adapter function that converts trade output from an `AdhocBacktestResult` simulation into a list of TradeRecord objects. The adapter SHALL accept the `TRADE_RECORD_DTYPE` structured array, close price array, and side indicator produced during the adhoc simulation, since the `AdhocBacktestResult` Pydantic model itself does not expose individual trade records.
4. THE Trade_Analyzer module SHALL provide an adapter function that reads trades from a CSV file with columns `entry_bar, exit_bar, entry_price, exit_price, side, pnl, quantity` and converts them into a list of TradeRecord objects. The adapter SHALL enforce the following safety constraints: (a) the file path MUST resolve to an existing regular file (not a directory, symlink to outside the project, or device), (b) the file size MUST NOT exceed 100 MB, (c) the first line MUST be parseable as a CSV header containing all required column names before the full file is read, and (d) extra columns beyond the required set SHALL be silently ignored.
5. IF an adapter function receives an empty trade set (zero-length array, zero-row CSV, or None), THEN THE adapter SHALL return an empty list without error.
6. IF an adapter function receives trade records with missing or invalid fields, THEN THE adapter SHALL raise a descriptive error identifying the problematic record index and field. Invalid conditions include: NaN or Inf in any numeric field, non-positive entry or exit prices, `entry_bar` greater than or equal to `exit_bar`, and for adapters accepting a close price array, any trade's `entry_bar` or `exit_bar` falling outside the array's valid index range (0 to length − 1).
7. IF the CSV file path does not resolve to an existing regular file, or the file size exceeds 100 MB, or the first line does not contain all required column names, THEN THE adapter SHALL raise a descriptive error identifying the specific validation failure before reading the file body.

### Requirement 3: MAE/MFE Core Computation

**User Story:** As a researcher, I want MAE and MFE computed for every trade using intra-trade bar-by-bar price data, so that I can understand the worst drawdown and best unrealised profit within each trade's holding period.

#### Acceptance Criteria

1. THE Trade_Analyzer SHALL compute MAE for each LONG trade as `max(0.0, entry_price - min(Low[entry_bar..exit_bar]))`, clamping the result to a floor of `0.0` to account for floating-point rounding.
2. THE Trade_Analyzer SHALL compute MFE for each LONG trade as `max(0.0, max(High[entry_bar..exit_bar]) - entry_price)`, clamping the result to a floor of `0.0` to account for floating-point rounding.
3. THE Trade_Analyzer SHALL compute MAE for each SHORT trade as `max(0.0, max(High[entry_bar..exit_bar]) - entry_price)`, clamping the result to a floor of `0.0` to account for floating-point rounding.
4. THE Trade_Analyzer SHALL compute MFE for each SHORT trade as `max(0.0, entry_price - min(Low[entry_bar..exit_bar]))`, clamping the result to a floor of `0.0` to account for floating-point rounding.
5. THE Trade_Analyzer SHALL include the entry bar and the exit bar in the holding period range (inclusive on both ends) when scanning for price extremes.
6. THE Trade_Analyzer SHALL accept a `pd.DataFrame` with a UTC-aware DatetimeIndex and lowercase OHLCV columns (`open`, `high`, `low`, `close`, `volume`) conforming to the canonical DataFrame schema as the price data source for intra-trade bar scanning.
7. IF a trade's entry bar index or exit bar index falls outside the bounds of the provided price DataFrame, THEN THE Trade_Analyzer SHALL skip that trade with a logged WARNING and exclude it from results.
8. IF ALL `high` and `low` values within a trade's holding period bar range are `NaN`, THEN THE Trade_Analyzer SHALL skip that trade with a logged WARNING and exclude it from results. (Design Decision D-3 resolved the conflict between this criterion and NFR-2 AC 2: the tolerant approach applies — individual NaN bars are skipped via `np.nanmin`/`np.nanmax`, and only trades with ALL-NaN holding periods are excluded.)

### Requirement 4: Price Data Granularity

**User Story:** As a researcher, I want the option to use finer-resolution price data than the backtest bar size for more precise excursion measurement, so that I can assess whether a coarser bar size masks intra-bar excursions.

#### Acceptance Criteria

1. THE Trade_Analyzer SHALL default to using the same bar size as the backtest when computing excursions.
2. WHERE a `price_bar_size` override parameter is provided, THE Trade_Analyzer SHALL load price data at the specified resolution from `ParquetStore` using the same symbol and sec_type as the backtest data, and re-map trade entry/exit bar indices to the finer-resolution DataFrame so that excursion computation (Requirement 3) operates on the finer-resolution bars.
3. IF the finer-resolution price data is unavailable from `ParquetStore` (i.e., `ParquetStore.read()` returns `None`), or its DatetimeIndex does not span from at least the earliest trade's entry bar timestamp through the latest trade's exit bar timestamp, THEN THE Trade_Analyzer SHALL fall back to the backtest bar size for all trades and log a `[SYSTEM.DATA]` WARNING identifying the missing bar size or the extent of the coverage gap.
4. WHEN re-mapping bar indices to a finer resolution, THE Trade_Analyzer SHALL identify the mapped holding period as all finer-resolution bars whose timestamps fall within the time span from the coarse entry bar's timestamp (inclusive) through the end of the coarse exit bar's period (the coarse exit bar's timestamp plus the coarse bar's duration from `BAR_PERIOD_SECONDS`, exclusive). The excursion scan SHALL include all finer-resolution bars in this range, using the first as the mapped entry bar and the last as the mapped exit bar.
5. IF `price_bar_size` is provided but is not a member of `VALID_BAR_SIZES`, or its duration in `BAR_PERIOD_SECONDS` is greater than or equal to the backtest bar size's duration, THEN THE Trade_Analyzer SHALL raise a validation error indicating that the override must be a recognized bar size with a strictly shorter period than the backtest bar size.
6. IF the finer-resolution DataFrame contains zero bars within a specific trade's mapped holding period (as defined in criterion 4), THEN THE Trade_Analyzer SHALL skip that trade with a logged WARNING and exclude it from results.

### Requirement 5: Three-Mode Value Expression

**User Story:** As a researcher, I want MAE and MFE expressed in dollar amount, percent of entry price, and percent of position size, so that I can compare excursions across trades of different sizes and prices.

#### Acceptance Criteria

1. THE Trade_Analyzer SHALL compute MAE and MFE in dollar amount as the raw price difference (as defined in Requirement 3) multiplied by the trade quantity.
2. THE Trade_Analyzer SHALL compute MAE and MFE as a percentage of entry price: `(excursion_price_diff / entry_price) * 100`.
3. THE Trade_Analyzer SHALL compute MAE and MFE as a percentage of position notional value: `(dollar_excursion / position_notional) * 100`, where `dollar_excursion` is the dollar amount computed per criterion 1 and `position_notional = entry_price * quantity`.
4. THE Trade_Analyzer SHALL include all three value modes — dollar amount, percent of entry price, and percent of position notional — in every per-trade result as separately identifiable values, with percent of entry price as the default mode returned when no explicit mode is specified.

### Requirement 6: Scatter Plot Generation

**User Story:** As a researcher, I want scatter plots of MAE vs trade PnL and MFE vs trade PnL, so that I can visually identify optimal stop-loss and take-profit placement.

#### Acceptance Criteria

1. THE Trade_Analyzer SHALL generate a scatter plot with MAE on the x-axis and trade PnL (percent of entry) on the y-axis.
2. THE Trade_Analyzer SHALL generate a scatter plot with MFE on the x-axis and trade PnL (percent of entry) on the y-axis.
3. THE Trade_Analyzer SHALL generate a joint MAE vs MFE scatter plot with MAE on the x-axis and MFE on the y-axis, coloring points by trade PnL sign: green for positive PnL, red for zero or negative PnL.
4. THE Trade_Analyzer SHALL overlay a linear regression trend line on each scatter plot, displaying the slope, intercept, and R-squared value in the legend, each rounded to 4 decimal places.
5. THE Trade_Analyzer SHALL render all scatter plots using plotly, saving output as both static PNG and interactive HTML files.
6. THE Trade_Analyzer SHALL render all charts in headless mode without calling `fig.show()`.
7. WHERE an entry factor is configured, THE Trade_Analyzer SHALL color the MAE-vs-PnL and MFE-vs-PnL scatter plot points (criteria 1 and 2) by the entry factor value using a continuous color scale, and sort points by entry factor value ascending so that higher values render on top; the joint MAE-vs-MFE scatter plot (criterion 3) SHALL retain PnL-sign coloring regardless of entry factor configuration.
8. IF fewer than 2 trades are available, THEN THE Trade_Analyzer SHALL skip scatter plot generation and produce a warning indicating insufficient trade count.

### Requirement 7: Distribution Plot Generation

**User Story:** As a researcher, I want histogram distributions of MAE and MFE, so that I can understand the statistical shape of excursion behavior across all trades.

#### Acceptance Criteria

1. THE Trade_Analyzer SHALL generate a histogram of MAE values across all trades with a configurable number of bins (default: 30, valid range: 2 to 200).
2. THE Trade_Analyzer SHALL generate a histogram of MFE values across all trades with a configurable number of bins (default: 30, valid range: 2 to 200).
3. THE Trade_Analyzer SHALL overlay a vertical line on each histogram at the mean value and annotate it with the numeric mean rounded to 2 decimal places.
4. THE Trade_Analyzer SHALL render distribution plots using plotly, saving output as both static PNG and interactive HTML files.
5. IF the trade set contains fewer than 2 trades, THEN THE Trade_Analyzer SHALL skip histogram generation and log a warning indicating insufficient trades for distribution analysis.
6. IF any MAE or MFE values are NaN or infinite, THEN THE Trade_Analyzer SHALL exclude those values from the histogram and the mean calculation, and log a warning indicating the count of excluded values.
7. IF the configured bin count is outside the valid range of 2 to 200, THEN THE Trade_Analyzer SHALL reject the configuration and raise an error indicating the permitted bin count range.

### Requirement 8: Entry-Factor Analysis

**User Story:** As a researcher, I want to color and sort scatter plots by an indicator value computed at each trade's entry bar, so that I can assess whether the indicator has predictive power over excursion behavior.

#### Acceptance Criteria

1. WHERE an entry factor is configured, THE Trade_Analyzer SHALL accept an indicator function name matching a public function in `src/indicators/core.py`, a dictionary of keyword-argument parameters conforming to that function's signature, and for multi-output indicators (MACD, Bollinger Bands, Stochastic) a zero-based output index (default 0) selecting which returned array to use as the entry factor value.
2. THE Trade_Analyzer SHALL compute the entry factor indicator by calling the corresponding function from `src/indicators/core.py`, extracting each required input column — determined by the indicator function's parameter signature — via `DataFrameAdapter.extract()` as required by `contracts.md` §3.
3. THE Trade_Analyzer SHALL look up the indicator array value at each trade's entry bar — defined as the bar on which the trade's entry signal was generated — and attach the resulting scalar to the per-trade result.
4. IF the indicator value at a trade's entry bar is NaN (due to insufficient warmup), THEN THE Trade_Analyzer SHALL assign NaN as the entry factor value for that trade and exclude it from entry-factor-sorted visualizations.
5. THE Trade_Analyzer SHALL support any indicator function available in `src/indicators/core.py` (SMA, EMA, RSI, MACD, Bollinger Bands, ATR, ADX, Stochastic, VWAP, OBV) as an entry factor.
6. IF the configured indicator name does not match any public function in `src/indicators/core.py`, or the supplied parameters fail the indicator function's own validation, THEN THE Trade_Analyzer SHALL raise an error indicating the invalid indicator configuration before processing any trades.
7. THE Trade_Analyzer SHALL resolve the indicator function name by lookup against the indicator functions exported in `src/indicators/__init__.py` `__all__` list. Resolution via `eval()`, `exec()`, or `compile()` is strictly prohibited per `tech_constraints.md` §3.

### Requirement 9: Result Model and Storage

**User Story:** As a researcher, I want structured, machine-readable results stored in both JSON and SQLite, so that the dashboard and downstream analysis tools can consume MAE/MFE data programmatically.

#### Acceptance Criteria

1. THE Trade_Analyzer SHALL produce a Pydantic result model (`TradeAnalysisResult`) containing: per-trade excursion records (each including trade entry timestamp, exit timestamp, entry price, exit price, direction, MAE value, MFE value, and trade duration in bars), aggregate statistics (mean, median, standard deviation, and 10th, 25th, 75th, and 90th percentiles for both MAE and MFE), chart file paths, and metadata (strategy name, symbol, bar size, analysis date range start, analysis date range end, total trade count, and value mode used).
2. THE Trade_Analyzer SHALL serialize the complete `TradeAnalysisResult` model as a JSON file to `research/trade_analysis/{strategy_name}/{symbol}/`, with a filename that includes the strategy name, symbol, bar size, and a UTC generation timestamp, using only filesystem-safe characters.
3. THE Trade_Analyzer SHALL insert a summary row into a `trade_analysis_results` table in `strategy_registry.sqlite` containing: strategy name, symbol, bar size, trade count, mean MAE, median MAE, mean MFE, median MFE, optimal stop distance (MAE 90th percentile), optimal target distance (MFE 90th percentile), value mode, and a UTC timestamp. Each analysis run SHALL insert a new row, preserving full analysis history across runs for the same strategy and symbol.
4. THE Trade_Analyzer SHALL save chart files (PNG and HTML) in the same output directory as the JSON file, with filenames sharing the same base identifier (strategy name, symbol, bar size, UTC timestamp) as the corresponding JSON file plus a chart-type suffix.
5. IF the output directory does not exist, THEN THE Trade_Analyzer SHALL create it using `pathlib.Path.mkdir(parents=True, exist_ok=True)`.
6. IF the analysis produces zero qualifying trades, THEN THE Trade_Analyzer SHALL produce a `TradeAnalysisResult` with an empty per-trade records list, all aggregate statistics set to `NaN`, and SHALL still write the JSON file and SQLite summary row with a trade count of zero.
7. IF writing the JSON file or inserting the SQLite summary row fails, THEN THE Trade_Analyzer SHALL raise an error indicating which output target failed, and SHALL ensure no partially written JSON file remains on disk.

### Requirement 10: CLI Entry Point

**User Story:** As a researcher, I want a `research.py trade-analysis` CLI subcommand, so that I can run MAE/MFE analysis from the terminal without writing Python code.

#### Acceptance Criteria

1. THE CLI SHALL accept required arguments: `--strategy <name>` (validated against the pattern `[a-z][a-z0-9_]*`, 1 to 64 characters) and `--symbols <comma-separated>` (validated via the existing `_parse_symbols_arg()` utility, each symbol matching `[A-Z0-9._]+`, minimum 1 symbol, maximum 50 symbols).
2. THE CLI SHALL accept optional arguments: `--bar-size <size>` (default: `"5 mins"`, validated against `VALID_BAR_SIZES`), `--sec-type <type>` (default: `"STK"`, validated via `_validate_sec_type()`), `--start <YYYYMMDD>` (validated via `_parse_date()`), `--end <YYYYMMDD>` (validated via `_parse_date()`), `--price-bar-size <size>` (finer resolution override, validated against `VALID_BAR_SIZES`), `--value-mode <dollar|percent_entry|percent_position>` (default: `"percent_entry"`), `--bins <int>` (default: 30, valid range: 2 to 200 per Requirement 7).
3. THE CLI SHALL accept optional entry-factor arguments: `--entry-factor <indicator_name>` (validated against the set of indicator functions available in `src/indicators/core.py`) and `--entry-factor-params '<json>'` (e.g., `'{"period": 14}'`).
4. IF `--entry-factor-params` is provided without `--entry-factor`, THEN THE CLI SHALL print an error indicating that `--entry-factor` is required when `--entry-factor-params` is specified and exit with code 1.
5. IF `--entry-factor-params` contains malformed JSON, THEN THE CLI SHALL print an error indicating the JSON parsing failure and exit with code 1.
6. IF `--start` is provided and `--end` is provided and the start date is after the end date, THEN THE CLI SHALL print an error indicating the invalid date range and exit with code 1.
7. WHEN the CLI receives multiple symbols, THE CLI SHALL run MAE/MFE analysis independently for each symbol and print a separate summary table per symbol.
8. WHEN the CLI completes successfully for a symbol, THE CLI SHALL print a summary table to stdout showing: trade count, mean MAE, median MAE, mean MFE, median MFE, suggested stop distance (MAE at the 90th percentile), and suggested target distance (MFE at the 90th percentile), with MAE/MFE values expressed in the selected `--value-mode` unit.
9. WHEN the CLI completes successfully, THE CLI SHALL print the output directory path where JSON and chart files were saved and return exit code 0.
10. IF the specified strategy is not found in the strategy registry, THEN THE CLI SHALL print an error indicating the strategy name was not found and exit with code 1.
11. IF no price data is available for the specified symbol and bar size in `ParquetStore`, THEN THE CLI SHALL print an error identifying the missing symbol and bar size, suggesting the `research.py download` command, and exit with code 1.
12. IF `--price-bar-size` is provided and its bar period is greater than or equal to the `--bar-size` bar period, THEN THE CLI SHALL print an error indicating that the price bar size must be strictly finer than the backtest bar size and exit with code 1.
13. IF the parsed `--entry-factor-params` JSON does not produce a flat `dict[str, int | float]` (i.e., it contains nested objects, arrays, string values, null values, or non-string keys), THEN THE CLI SHALL print an error indicating the expected parameter format (`{"param_name": numeric_value}`) and exit with code 1.

### Requirement 11: Trade Data Regeneration

**User Story:** As a researcher, I want the CLI to automatically re-run a strategy backtest to obtain trade records when they are not cached, so that I can run MAE/MFE analysis on any registered strategy without manual backtest steps.

#### Acceptance Criteria

1. WHEN the CLI receives a strategy name, THE CLI handler SHALL query the `strategies` table in the strategy registry database and load the `optimized_parameters` JSON column and the `bar_size` value from the `metrics_json` column, falling back to the configured base bar interval from `config.yaml → data.base_bar_interval` when `metrics_json` does not contain a `bar_size` field.
2. THE CLI handler SHALL resolve the target symbol from the strategy registry database, load OHLCV price data from the Parquet store for the resolved symbol and bar size, construct a `VectorbtAdapter` with slippage and commission rates from `config.yaml → backtest`, and execute a single-pass backtest via `VectorbtAdapter.execute_vectorized()` using the loaded optimized parameters and the strategy class's `parameter_space` indicators and entry/exit rules to produce an equity curve and trade records.
3. THE CLI handler SHALL load the strategy class from `src/strategy/implementations/` using the existing `load_strategy_class()` function from `src/strategy/validation_gate.py` and extract the `parameter_space` class attribute to supply indicator definitions and signal rules for the backtest.
4. IF the strategy produces zero trades for the resolved symbol and bar size, THEN THE CLI handler SHALL print a message indicating the strategy name, symbol, and bar size, and exit with code 1.
5. IF the strategy name is not found in the `strategies` table of the registry database, THEN THE CLI handler SHALL print a message indicating the missing strategy name and listing available registered strategy names, and exit with code 1.
6. IF the strategy class file cannot be loaded due to a missing file, import error, or type error, THEN THE CLI handler SHALL print a message indicating the strategy name and the loading failure reason, and exit with code 1.
7. IF the Parquet store contains no OHLCV data for the resolved symbol and bar size, THEN THE CLI handler SHALL print a message indicating the symbol, bar size, and security type for which data is missing, and exit with code 1.

### Requirement 12: Additive Integration Constraint

**User Story:** As a developer, I want this feature to be purely additive, so that no existing module's behavior is altered.

#### Acceptance Criteria

1. THE Trade_Analyzer module SHALL reside in `src/backtest/trade_analysis.py` as a new file.
2. THE Trade_Analyzer module SHALL NOT import from `src/gateway/`, `src/execution/`, `src/dashboard/`, or `src/notifications/`.
3. THE Trade_Analyzer module SHALL NOT modify any pre-existing function signature, class interface, return type, or runtime behavior in any existing module — the sole permitted modification to existing files is the addition of new import statements and new `__all__` entries in `src/backtest/__init__.py` as required by criterion 4.
4. THE Trade_Analyzer module SHALL define a module-level `__all__` listing every public name it exposes, and those names consumed across package boundaries SHALL be re-exported in `src/backtest/__init__.py` with `__all__` entries kept in alphabetical order consistent with the existing package convention.
5. THE Trade_Analyzer module SHALL use `logging.getLogger(__name__)` with `[SYSTEM.DATA]` domain tag for all log messages.
6. THE Trade_Analyzer module SHALL use `BAR_SIZE_MINUTES` from `src/core/const.py` for any bar-size-to-duration conversions.
7. WHEN the Trade_Analyzer module is added to the codebase, THE pre-existing test suite SHALL pass without modifications to any pre-existing test file.
8. THE `src/backtest/trade_analysis.py` file SHALL produce zero violations from `ruff check` and zero violations from `lint-imports` using the project's `pyproject.toml` configuration.

## Non-Functional Requirements

### NFR-1: Performance

1. THE Trade_Analyzer SHALL compute MAE/MFE for 10,000 trades within 5 seconds on a standard workstation (excluding chart rendering time).
2. THE Trade_Analyzer SHALL use NumPy vectorized operations for the core excursion computation loop rather than Python-level iteration over individual bars.

### NFR-2: Numeric Precision

1. THE Trade_Analyzer SHALL use `numpy.float64` for all excursion computations, consistent with `tech_constraints.md` §1 (signal and indicator layer).
2. THE Trade_Analyzer SHALL handle NaN values in price data gracefully — NaN highs/lows within a trade's holding period SHALL be excluded from the min/max scan using `np.nanmin` / `np.nanmax`.

### NFR-3: Test Coverage

1. THE Trade_Analyzer module SHALL achieve 80% or higher test coverage, consistent with `tech_constraints.md` §5 (standard path).
2. Tests SHALL include property-based tests using Hypothesis for core computation correctness.

### NFR-4: Cross-Platform Compatibility

1. THE Trade_Analyzer module SHALL use `pathlib.Path` for all file path construction.
2. THE Trade_Analyzer module SHALL produce valid output on both Windows and Linux.

### NFR-5: Ruff Compliance

1. THE Trade_Analyzer module SHALL pass `ruff check` and `ruff format --check` with zero violations using the project's `pyproject.toml` configuration.

## Edge Cases & Failure Modes

| Edge Case | Expected Behavior |
|---|---|
| Zero trades in input | Return empty result with zero-filled aggregate statistics. No charts generated. Log INFO. |
| Single trade in input | Compute MAE/MFE for that trade. Scatter plots show a single point (no regression line). Histograms show a single bar. |
| Trade duration of 1 bar (entry_bar == exit_bar - 1) | Valid — scan the two bars (entry and exit) for min/max. |
| Trade with entry_bar == exit_bar | Rejected at validation (Requirement 1, criterion 2). |
| All trades are LONG (no SHORT trades) | Compute normally. Side-aware logic applies uniformly. |
| All trades are SHORT (no LONG trades) | Compute normally. Side-aware logic applies uniformly. |
| Mixed LONG and SHORT trades | Compute each trade's excursion based on its individual side. Aggregate statistics combine all trades. |
| Price data contains NaN within a trade's holding period | Use `np.nanmin` / `np.nanmax` to skip NaN bars. If ALL bars in the holding period are NaN, set MAE = MFE = NaN for that trade and log WARNING. |
| Trade indices out of bounds of price data | Skip that trade with WARNING log. Exclude from results. (Requirement 3, criterion 7). |
| Entry factor indicator NaN at entry bar (warmup) | Attach NaN as entry factor. Exclude from entry-factor scatter plots. (Requirement 8, criterion 4). |
| Very large trade count (>50,000) | Computation completes (vectorized NumPy). Chart rendering may be slow — no hard failure. |
| Finer price resolution requested but not available | Fall back to backtest bar size with WARNING. (Requirement 4, criterion 3). |
| CSV import with extra columns | Ignore extra columns, extract only required ones. |
| CSV import with missing required columns | Raise descriptive error naming the missing column. |
| CSV file exceeds 100 MB size limit | Raise descriptive error before reading file body. (Requirement 2, criterion 7). |
| CSV file path points to non-regular file (directory, device) | Raise descriptive error indicating invalid file type. (Requirement 2, criterion 7). |
| SQLite strategy_registry.sqlite does not exist | CLI exits with error suggesting the user run a sweep first. |
| Output directory on a read-only filesystem | Raise `OSError` — no silent failure. Log CRITICAL. |
| MAE exceeds trade PnL loss (trade recovered) | Valid — MAE captures the worst point, trade may have recovered before exit. MAE > |PnL| is a meaningful signal. |
| MFE exceeds trade PnL profit (trade gave back gains) | Valid — MFE captures the peak unrealised profit that was not captured at exit. MFE > PnL is common and informative. |

## Correctness Properties

These properties can be verified via property-based testing (Hypothesis).

### Property 1: MAE Non-Negativity Invariant
FOR ALL valid trades and price data, THE computed MAE SHALL be greater than or equal to zero. This holds for both LONG and SHORT trades.

### Property 2: MFE Non-Negativity Invariant
FOR ALL valid trades and price data, THE computed MFE SHALL be greater than or equal to zero. This holds for both LONG and SHORT trades.

### Property 3: MAE Upper Bound
FOR ALL LONG trades, THE computed MAE (in price units) SHALL be less than or equal to the entry price (the price cannot go below zero). FOR ALL SHORT trades, THE computed MAE (in price units) SHALL be finite.

### Property 4: MFE Consistency with Trade PnL
FOR ALL profitable LONG trades (PnL > 0), THE computed MFE (in price units) SHALL be greater than or equal to `exit_price - entry_price`. The MFE captures the peak, which is at least as large as the final profit.

### Property 5: Side Symmetry (Metamorphic)
FOR a LONG trade with entry price P and price series [H, L], THE MAE equals `P - min(L[entry..exit])` and MFE equals `max(H[entry..exit]) - P`. FOR a SHORT trade with the SAME entry price P and SAME price series, THE MAE equals `max(H[entry..exit]) - P` and MFE equals `P - min(L[entry..exit])`. In other words, LONG MAE equals SHORT MFE and LONG MFE equals SHORT MAE for the same price data and entry price.

### Property 6: Value Mode Round-Trip (Idempotence)
FOR ALL trades, computing `dollar_mae / quantity` SHALL produce the same value as `price_diff_mae` (the raw price excursion), within floating-point tolerance (`math.isclose(rel_tol=1e-9)`). Similarly for MFE.

### Property 7: Adapter Round-Trip
FOR ALL valid `TRADE_RECORD_DTYPE` structured arrays, converting to `list[TradeRecord]` via the vectorbt adapter and then extracting `entry_bar`, `exit_bar`, `entry_price`, `exit_price`, `pnl` SHALL produce values identical to the original structured array fields.

### Property 8: Aggregate Statistics Consistency
FOR ALL non-empty trade analysis results, THE reported mean MAE SHALL equal `sum(all_mae_values) / trade_count` within floating-point tolerance. The same applies to mean MFE, and the median SHALL equal the NumPy median of the values array.

### Property 9: Entry Factor Completeness
FOR ALL trades where the entry bar index is beyond the indicator warmup period, THE entry factor value SHALL be finite (not NaN). FOR ALL trades where the entry bar index is within the warmup period, THE entry factor value SHALL be NaN.

### Property 10: Holding Period Inclusivity
FOR ALL trades, THE set of bars scanned for excursion computation SHALL include both `entry_bar` and `exit_bar`. Verified by: setting all bars outside [entry_bar, exit_bar] to extreme values and confirming they do not affect the MAE/MFE result.

### Property 11: Monotonicity of Percentile-Based Stop/Target
FOR ALL non-empty results, THE MAE at the Nth percentile SHALL be less than or equal to the MAE at the (N+1)th percentile. The same monotonicity applies to MFE percentiles.
