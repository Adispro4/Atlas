---
inclusion: fileMatch
fileMatchPattern: ".kiro/specs/**"
---

# Position Sizing Evaluation Framework

## Overview

Optional post-screening sizing evaluation layer that tests different position sizing rules against strategies with already-optimized signal parameters. Runs exclusively on OOS data to prevent data leakage.

**Status**: Deferred. Models defined in Feature 3.1. Execution engine targets Feature 3.4b (after Evaluation Pipeline). Dashboard integration in Feature 6.2.

---

## 1. Architectural Placement

```
Vectorbt Screener (3.1)         → Optimized signal parameters (indicator periods/thresholds)
    ↓
Strategy Registry DB (3.3/3.4)  → Stores params, baseline metrics, source hash
    ↓
Position Sizing Evaluator       → Tests sizing rules on OOS data, compares vs. all-in baseline
    ↓
Strategy Registry DB            → Overwrites row with selected_sizing_rule + adjusted metrics
    ↓
Live Drift Monitor (5.3)        → Compares live execution against registry baseline
```

### Single Source of Truth

The `optimized_params.json` flat-file is formally deprecated as interim. The Strategy Registry DB (`strategy_registry.sqlite`) is the unified Strategy Library containing:
- Optimized signal parameters (JSON column)
- Baseline IS/OOS performance metrics
- Selected sizing rule identifier
- Sizing-adjusted performance metrics

---

## 2. Sizing Rule Definitions

Four mandatory sizing rules implemented as pure NumPy vectorized operations:

### Fixed Fractional
- Risk a fixed percentage of current equity per trade
- Parameter: `risk_pct` (e.g., 0.02 = 2% equity risk)
- Position size = `(equity * risk_pct) / (entry_price - stop_loss_price)`
- Requires stop-loss distance for each entry signal

### ATR-Scaled
- Position size inversely proportional to rolling ATR (volatility-adjusted)
- Parameters: `atr_period` (int), `risk_pct` (float), `atr_multiplier` (float)
- Position size = `(equity * risk_pct) / (ATR * atr_multiplier)`
- Higher volatility = smaller position, lower volatility = larger position

### Volatility Targeting
- Dynamic portfolio exposure normalized to target annualized volatility
- Parameters: `target_vol` (float, annualized), `lookback_days` (int)
- Position size = `target_vol / realized_vol * base_position`
- Dampens exposure in high-vol regimes, amplifies in low-vol

### Fractional Kelly
- Optimal fraction from win rate and average payoff ratio, scaled by safety factor
- Parameters: `kelly_fraction` (float, typically 0.25-0.5 of full Kelly), `lookback_trades` (int)
- Full Kelly = `win_rate - (1 - win_rate) / payoff_ratio`
- Position size = `equity * full_kelly * kelly_fraction`
- Requires trailing trade history for win_rate and payoff estimation

---

## 3. Execution Constraints

### OOS-Only Evaluation
- Sizing rules MUST execute exclusively over the pre-defined OOS data timeline
- Use the SAME IS/OOS temporal split from the original screening run
- Processing sizing rules against IS data is forbidden (data leakage prevention)

### Baseline Comparison
- Every evaluation produces a comparison matrix showing all active rules vs. the un-sized (all-in) baseline
- Metrics compared: Sharpe, Sortino, Max Drawdown, Calmar, Win Rate, Profit Factor
- Output as structured dict for programmatic consumption + optional Markdown report

### Registry Persistence
- Upon user confirmation (CLI prompt or dashboard button), the selected rule and adjusted metrics overwrite the strategy's master row in the Registry DB
- Previous metrics preserved in a `metrics_history` audit column (JSON array of snapshots)

---

## 4. Strategy Registry DB Schema Extension

The following columns are added to the existing `strategies` table:

```sql
ALTER TABLE strategies ADD COLUMN optimized_parameters TEXT;     -- JSON: {"fast_period": 10, "slow_period": 30, ...}
ALTER TABLE strategies ADD COLUMN selected_sizing_rule TEXT;     -- "fixed_fractional" | "atr_scaled" | "vol_targeting" | "kelly" | NULL
ALTER TABLE strategies ADD COLUMN sizing_parameters TEXT;        -- JSON: {"risk_pct": 0.02, "atr_period": 14, ...}
ALTER TABLE strategies ADD COLUMN sizing_adjusted_metrics TEXT;  -- JSON: {"sharpe": 1.5, "sortino": 2.1, ...}
ALTER TABLE strategies ADD COLUMN oos_split_ratio REAL;          -- 0.3 (preserved from screening run)
ALTER TABLE strategies ADD COLUMN oos_bar_count INTEGER;         -- Number of OOS bars used
```

---

## 5. Interface Contract

### CLI Entry Point (research.py)

```
research.py sizing --strategy <name> --rules fixed_fractional,atr_scaled,vol_targeting,kelly
                   [--risk-pct 0.02]
                   [--atr-period 14]
                   [--target-vol 0.15]
                   [--kelly-fraction 0.25]
                   [--symbols AAPL,MSFT]
                   [--bar-size "5 mins"]
                   [--select <rule_name>]  # Auto-persist selected rule
```

### Programmatic API

```python
from src.backtest.sizing_rules import (
    SizingEvaluator,
    FixedFractionalRule,
    ATRScaledRule,
    VolatilityTargetingRule,
    FractionalKellyRule,
    SizingComparisonReport,
)

evaluator = SizingEvaluator(registry_db, parquet_store)
report: SizingComparisonReport = evaluator.evaluate(
    strategy_name="ma_crossover_v2",
    rules=[FixedFractionalRule(risk_pct=0.02), ATRScaledRule(atr_period=14)],
    symbols=["AAPL", "MSFT"],
    bar_size="5 mins",
)
```

### Dashboard Integration (Feature 6.2)

- Route: `GET /sizing/{strategy_name}` — renders sizing evaluation form
- Route: `POST /sizing/{strategy_name}/evaluate` — triggers evaluation, returns SSE progress
- Route: `POST /sizing/{strategy_name}/select` — persists selected rule to registry
- HTMX: comparison table with highlighting of best-performing rule per metric

---

## 6. Build Order & Dependencies

| Step | Depends On | Deliverable |
|------|-----------|-------------|
| 3.1 (done) | — | Sizing rule Pydantic models (`src/backtest/sizing_rules.py`) |
| 3.3 | 3.1 | Strategy Registry DB with `optimized_parameters` column |
| 3.4 | 3.3 | Evaluation pipeline populates registry; `optimized_params.json` deprecated |
| 3.4b | 3.4 | Sizing evaluation engine + CLI subcommand |
| 6.2 | 3.4b | Dashboard sizing panel |

---

## 7. Anti-Overengineering Notes

- No plugin discovery for sizing rules. Four rules hardcoded by name.
- No abstract factory. Direct instantiation of rule classes.
- No separate sizing config file. Parameters passed via CLI args or dashboard form.
- No distributed computation. Single-process NumPy vectorization.
- Registry DB is the ONLY persistence store. No Redis, no separate sizing results DB.
