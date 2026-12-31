# Design notes

Architectural decisions and open design questions that a future feature still depends on.
Numbers are kept from the original list, so older references such as "#13" still resolve.
Entries for features that are built were dropped; the full original is in git history: `git show 4352f44:.kiro/steering/spec_phase_issues.md`.

| # | Topic | Needed by |
|---|---|---|
| 5, 9, 13, 14 | Decisions in force: synthetic bars, order netting, dispenser locks, budget timing | Any change in those areas |
| 16, 17, 18 | Position sizing evaluation | Feature 3.4b |
| 25, 26 | Agent review queue and decision report | Features 6.2 and 7.1 |
| 29 | Tick and historical-wake dispatch | Dispatcher work |
| 30 | Entry prices and the price limit for orders sent before the open | Order and risk gate changes |

## 5. `synthetic` Flag — Storage and Access Pattern

**Context**: Placeholder bars include `"synthetic": True` but this field is not in the canonical OHLCV column list.

**Spec must define**:
- Is `synthetic` stored as a separate boolean column in the DataFrame?
- Is it stripped before passing to `generate_signals()` (strategy sees only OHLCV)?
- Is it preserved in Parquet storage or only in the live cache?
- How does `DataFrameAdapter.extract()` handle the extra column?

**Pre-decided resolution (revised — Track C audit, 2026-09-03)**: `synthetic` is stored as a boolean column in BOTH the live cache AND Parquet storage. The canonical schema is OHLCV (5 mandatory columns) + `synthetic` (1 optional column). `ParquetStore._validate_schema()` accepts DataFrames with or without the `synthetic` column. `DataFrameAdapter.extract()` picks columns by name — it returns only the requested OHLCV column, ignoring `synthetic`. Strategies can optionally access `data["synthetic"]` if they need to filter placeholder bars. Zipline bundle ingest drops the column during compilation.

Original resolution (overridden): "NOT written to Parquet storage" — overridden because irreversible normalization made it impossible to distinguish synthetic bars from real bars on re-download, and data quality reporting required the flag.


---

## 9. Multi-Strategy Same-Symbol — Order Netting at Broker

**Context**: Strategies may hold opposing positions. IBKR reports net physical position.

**Spec must define**:
- Reconciliation formula: `sum(virtual_qty[symbol] for all strategies) == physical_qty[symbol]`
- Edge case: Strategy A long 100, Strategy B short 50 → physical = +50. Reconciliation passes.
- Edge case: Strategy A wants to sell 100 (flatten), but physical is only +50 (because B is short 50). Does the execution manager submit sell 100 (creating a net short of -50 physically)? Or does it cap at the physical position?
- Answer: Submit the full delta. The physical position reflects the algebraic sum. Selling 100 from A's virtual +100 results in physical going from +50 to -50 (which is correct: A flat, B still short 50).


---

## 13. Lock in ID Dispensers — Threading Clarification

**Context**: Both `RequestIdDispenser` and `OrderIdDispenser` use `threading.Lock`. `tech.md` forbids `threading.Lock` for synchronization between the ibapi thread and asyncio coroutines. However, the dispensers ARE called from both threads (seeded from ibapi callback, allocated from asyncio).

**Resolution (pre-decided)**: This is ACCEPTABLE. The `threading.Lock` in the dispensers protects ID allocation state only — it does not synchronize application-level shared state (positions, orders, PnL). The tech.md rule targets application state corruption, not low-level atomic counters. The spec should document this exception explicitly with a code comment.

**Spec must include**: A comment in the dispenser implementation: `# threading.Lock acceptable here: protects atomic counter, not application state (see tech.md §2 exception)`


---

## 14. Dual Timing Mechanism — `perf_counter_ns()` + `asyncio.wait_for()`

**Context**: `strategy_generation.md` Section 8 uses `time.perf_counter_ns()` for precise measurement and escalation logic. `tech.md` mandates `asyncio.wait_for()` for computation budget enforcement. The relationship between these two mechanisms is unclear.

**Resolution (pre-decided)**: They serve complementary purposes:
- `time.perf_counter_ns()` — precise measurement AFTER execution completes. Used for the escalation state machine (consecutive violation counting, warn → disable progression).
- `asyncio.wait_for(timeout=budget_ms * 2 / 1000)` — hard kill at 2× budget. Prevents infinite loops or deadlocks from hanging the event loop entirely. This is the safety net, not the primary measurement.

**Spec must codify**:
```python
# Primary: measure actual execution time for escalation logic
start = time.perf_counter_ns()
try:
    result = await asyncio.wait_for(
        strategy_dispatch(strategy, data),
        timeout=budget_ms * 2 / 1000  # Hard kill at 2x budget (safety net)
    )
except asyncio.TimeoutError:
    # Hard kill triggered — immediate disable, no escalation needed
    ...
elapsed_ns = time.perf_counter_ns() - start
# Feed elapsed_ns to ComputationBudgetEnforcer for escalation logic
```



---

## 16. Position Sizing Evaluation — Strategy Registry Convergence

**Context**: Feature 3.1 produces `optimized_params.json` as interim parameter handoff. The Position Sizing Evaluation framework (`position_sizing_evaluation.md`) requires a unified Strategy Library in `strategy_registry.sqlite` with optimized parameters, sizing rule selection, and adjusted metrics stored per-strategy.

**Spec must resolve (during Features 3.3/3.4)**:
- Migrate `optimized_params.json` contents into the `strategies` table as a JSON column (`optimized_parameters`).
- Add schema extensions: `selected_sizing_rule`, `sizing_parameters`, `sizing_adjusted_metrics`, `oos_split_ratio`, `oos_bar_count`.
- Define the migration path: Feature 3.4 writes optimized params directly to the DB; `optimized_params.json` is no longer generated.
- Feature 3.4b implements the sizing evaluation engine reading from and writing back to the registry.

**Pre-decided resolution**: `optimized_params.json` is formally deprecated. The Strategy Registry DB is the single source of truth. Four sizing rules (Fixed Fractional, ATR-Scaled, Volatility Targeting, Fractional Kelly) are hardcoded — no plugin discovery. Sizing evaluation runs OOS-only using the same temporal split from the original screening run.


---

## 17. Position Sizing — OOS Data Access Pattern

**Context**: The sizing evaluator needs access to the OOS data slice for a previously-screened strategy. The screener stores the `oos_split_ratio` in metadata but does not persist the actual OOS DataFrame.

**Spec must resolve (during Feature 3.4b)**:
- The sizing evaluator reconstructs the OOS slice by: loading full data from ParquetStore + applying the same `floor(N * (1 - oos_split_ratio))` split.
- This requires the ParquetStore data to be unchanged between screening and sizing evaluation.
- If data was appended (new bars downloaded), the split index must be recomputed from the ORIGINAL bar count stored in the registry (`oos_bar_count` column preserves this).
- The evaluator MUST NOT use data beyond what was available at screening time.


---

## 18. Position Sizing — Stop-Loss Distance Requirement

**Context**: Fixed Fractional and ATR-Scaled sizing rules require a stop-loss distance per entry signal. The current screener's signal rules (CrossAbove, ThresholdAbove, TimeInBars) don't produce stop-loss information.

**Spec must resolve (during Feature 3.4b)**:
- Option A: Use ATR at entry bar as a synthetic stop distance (configurable multiplier).
- Option B: Require strategies to define a `stop_distance_atr_multiplier` parameter.
- Option C: The sizing evaluator computes ATR internally and uses it as the default stop distance for all rules that need it.

**Recommended resolution**: Option C. The sizing evaluator computes ATR(14) on the OOS price data and uses `entry_price - ATR * multiplier` as the implied stop distance. The ATR period and multiplier are configurable parameters of the sizing evaluation, not of the original strategy.



---

## 25. Agent Review Queue — Separation of Agent-Generated vs Operator-Authored Strategies

**Update of 30 December 2026.** Adam confirmed the goal: AI agents put ideas into the research pipeline (search over ranges, walk-forward, stress periods), and Adam reviews the promising runs. It comes after the dashboard, with feature 7.1. The older text below was written for the old pipeline. Where it differs, this holds:

- An agent writes a definition made of components, never Python code, and works through `research.py` commands (dashboard plan, R104). `research.py cycle` (R86) is the path from an idea to a tested candidate.
- Every version and run stores who created it and the batch of ideas (R105). The review list is the list of candidates of agents that passed every step, with the idea in one sentence, the score, and the number of ideas tried in the batch.
- **Luck over many ideas.** R77 raises the mark with the number of versions of one strategy. An agent that tries 300 different ideas gets about 15 worthless ones past a 95% mark. For agents the count must be all ideas of the batch on the same period, including the discarded ones. Atlas has to count them itself, not take the agent's word. With 300 ideas the mark is 99.98%, so only long histories with many trades can pass. That is right, but few ideas with a reason behind them are worth more than many.
- **Agents see the hidden part only once.** Result commands for an agent leave out the last 30% until the check of step 4, and each idea gets one such check.
- **A language model already knows the past.** It has read what worked up to its training date, so even the unseen 30% is not really unseen for its ideas. Only the days after that date prove anything, which makes the paper step more important for them, and it should be longer.
- **No promotion by an agent.** `promote` refuses a candidate of an agent without Adam's approval, which is given on the review page. That alone does not stop a program that can run any command or write to the database on the same PC, so agents get a fixed list of research commands (for example as an MCP server), not a shell, and run under an account that cannot write the releases.
- Limits per batch for the number of runs and the processor time, below Adam's own work in the queue.

**Context**: Feature 7.1 (AI Strategy Generation) will produce strategies autonomously via the `ResearchPipeline` (Feature 3.8). When an agent-generated strategy passes all quality gates (sweep → zipline → evaluation), it should NOT automatically be treated the same as an operator-approved strategy. The operator must explicitly review and approve agent-generated strategies before they can be promoted to live execution.

**The problem**: The current `strategies.status` lifecycle is: `screened → evaluated → discarded`. There is no distinction between a strategy that an operator screened manually and one that an AI agent produced. Without separation, agent-generated strategies that pass evaluation could theoretically be promoted to live without human review — violating the safety principle that no strategy runs live without operator sign-off.

**Required changes (guard rails for current features)**:

### 1. Strategy Registry — Source Tagging
- Add a `source` field to the `strategies` table: `"manual"` | `"agent"` | `"adhoc"`
- All current features (3.1, 3.3, 3.4) default to `source="manual"` when writing to the registry
- Feature 3.8 (pipeline orchestrator) sets `source="agent"` when invoked programmatically by the AI generation loop
- Feature 3.7 (ad-hoc builder) sets `source="adhoc"` for exploratory runs

### 2. Agent-Specific Status: `"agent_review"`
- When the evaluation pipeline is invoked via the agent path (Feature 3.8 with agent context), passing strategies get `status="agent_review"` instead of `status="evaluated"`
- `"agent_review"` is a holding state: the strategy passed all quality gates but awaits operator sign-off
- Operator promotion: `agent_review → evaluated` (explicit dashboard button or CLI command)
- The evaluation pipeline itself doesn't need to change — the orchestrator (Feature 3.8) controls which status to write based on the invocation context
- **Abandoned status**: `"abandoned"` — agent determined the strategy is not worth pursuing. Placed in review queue with an abandonment flag and a short report explaining why.
- Abandoned strategies appear in the Agent Review Queue with a distinct visual indicator (grey/muted badge: "ABANDONED") so the operator can review the agent's reasoning but knows no promotion is expected.
- Operator can optionally "Resurrect" an abandoned strategy (reset status to `"screened"` for manual re-evaluation) or dismiss it permanently.

### 3. Dashboard Integration (Feature 6.2)
- "Agent Review Queue" panel: lists all strategies with `status="agent_review"`
- **Sortable metric columns**: Sharpe, Sortino, Max Drawdown, Calmar, Win Rate, Profit Factor, Num Trades, Stability Score (from sensitivity analysis). Operator can click column headers to sort.
- **Agent Decision Report** attached to each card: expandable section showing the agent's narrative summary (see spec_phase_issues #26)
- Each card shows: strategy name, source ("agent"), pipeline_id, key metrics, sensitivity stability score, stress test pass/fail indicators, complexity assessment badge
- Two action buttons per card: "Approve" (→ `status="evaluated"`, promotable to live) or "Reject" (→ `status="discarded"`, archived)
- Filtering: separate tabs for "My Strategies" (`source="manual"`) vs "Agent Suggestions" (`source="agent"`)
- Sorting: click any metric column to sort ascending/descending across all queued strategies
- Detail view: click a strategy card to see full metrics, equity curve chart, sensitivity heatmap, stress test scenario results, and the complete agent decision narrative

### 4. Live Promotion Guard
- Feature 5.x (Strategy Dispatcher / Capital Allocation): MUST check `status == "evaluated"` before activation
- Strategies with `status="agent_review"` are BLOCKED from live activation — same as `"screened"`
- This guard already exists implicitly (only `"evaluated"` → `"promoted"` → `"active"` in the lifecycle) but must be explicitly enforced when the agent path is added

**Impact on current features being built:**

| Feature | Impact | Action Required |
|---|---|---|
| 3.4 (Evaluation Pipeline) | None for now. The pipeline writes `status="evaluated"` or `"discarded"`. The distinction to `"agent_review"` is made by the CALLER (Feature 3.8), not the pipeline itself. | No code change. Document that the pipeline's status output is overridable by the orchestrator. |
| 3.8 (Pipeline Orchestrator) | Must accept a `source: str` parameter and pass the appropriate status to the evaluation step. | Add `source` parameter to `ResearchPipeline.run_full()` |
| 6.2 (Dashboard) | Must render the agent review queue panel. | Add route + template for agent review list |
| 7.1 (AI Generation) | Primary producer of `source="agent"` strategies. | Invoke pipeline with `source="agent"` |

**Schema change (deferred to Feature 3.8 or 7.1 — not needed in 3.4):**
```sql
-- Add source column to existing strategies table
ALTER TABLE strategies ADD COLUMN source TEXT NOT NULL DEFAULT 'manual';
-- Values: 'manual' | 'agent' | 'adhoc'

-- Status field extended values:
-- Existing: 'screened' | 'evaluated' | 'discarded'
-- New agent statuses: 'agent_review' | 'abandoned'
```

**Pre-decided resolution**: The `source` column and `"agent_review"` status are DEFERRED to Feature 3.8's spec. Feature 3.4 does not need to implement them. However, Feature 3.4's design must NOT hardcode `"evaluated"` as the only passing status — the status string should be parameterizable (passed via the orchestrator's calling context, not baked into the evaluation logic).

**Priority**: P1 — Must be considered during Features 3.8 and 7.1 design. Feature 3.4 needs awareness only (no code change, just architectural note).


---

## 26. AI Agent Decision Report — Structured Summary of Agent Research Decisions

**Context**: When an AI agent (Feature 7.1) produces a strategy from an academic paper, the operator needs to understand WHY the agent made specific decisions: what was changed from the paper, why certain parameters were chosen over others, what risks were identified, and how the strategy performed under stress. This report is the agent's "reasoning trace" that accompanies every strategy submitted to the review queue.

**Report structure (generated by the agent, stored as JSON + rendered as Markdown)**:

### 1. Source Attribution
- Paper title, authors, publication date (if from academic source)
- Core idea summary (1-2 sentences describing the paper's trading thesis)
- Link to source document (if available)

### 2. Implementation Decisions
- Original strategy from paper: indicators used, entry/exit rules, parameter values
- Modifications made by the agent and WHY each was made:
  - Entry rule changes (e.g., "added RSI filter because paper's raw crossover produced too many false signals in ranging markets")
  - Exit rule changes (e.g., "replaced fixed stop with ATR-based stop for volatility adaptation")
  - Filter additions (e.g., "added ADX > 20 regime filter to avoid trading in low-volatility consolidation")
  - Parameter adjustments from paper's original values with justification

### 3. Iteration History
- Number of refinement iterations before sweep
- Baseline metrics at each iteration (showing improvement trajectory)
- What was changed at each step and the metric impact

### 4. Parameter Sensitivity Assessment
- Stability score of the selected parameter set (from Feature 3.5b)
- Whether the selected params are in a stable corridor or near a cliff-edge
- Overfitting risk verdict: LOW / MEDIUM / HIGH with justification
  - LOW: broad stable corridor, metrics degrade gracefully
  - MEDIUM: moderate corridor width, some cliff-edges nearby
  - HIGH: narrow optimum, sharp degradation on perturbation
- Comparison: selected params vs. paper's original params (if different)

### 5. Complexity Assessment
- Number of indicators used (more = higher complexity)
- Number of entry/exit rules (more = higher overfitting risk)
- Number of filters added beyond the paper's original (0 = faithful reproduction)
- Complexity verdict: SIMPLE / MODERATE / COMPLEX with justification
- Warning flag if complexity exceeds configurable threshold (e.g., >3 filters added)

### 6. Stress Test Results & Regime Characterization

**Philosophy**: Stress tests are a CHARACTERIZATION tool, not a binary pass/fail gate. A strategy is NOT expected to maintain identical performance across all market regimes. The purpose is to understand behaviour — where it excels, where it underperforms, and whether it catastrophically collapses.

**Pass/Fail criteria (catastrophic collapse only)**:
- FAIL (auto-abandon): max drawdown exceeds configurable floor (e.g., >80%), OR zero signals generated for entire scenario period, OR equity drops below configurable survival threshold
- PASS (continue): everything else — underperformance, reduced Sharpe, wider drawdowns are acceptable IF the strategy doesn't collapse
- Thresholds configured via `config.yaml → agent.stress_test_thresholds`:
  ```yaml
  agent:
    stress_test_thresholds:
      max_drawdown_floor: -0.80      # collapse if exceeded (80% loss)
      min_trades_per_scenario: 1      # must generate at least 1 trade
      equity_survival_floor: 0.30     # collapse if equity drops below 30% of initial
  ```

**Performance commentary (agent-generated narrative per scenario)**:
- Table of scenarios with key metrics:
  | Scenario | Period | Sharpe | MaxDD | Avg DD Duration | Num Trades | Commentary |
  |----------|--------|--------|-------|-----------------|------------|------------|
  | COVID crash | 2020-02 to 2020-04 | 0.5 | -18% | 12 days | 8 | "Underperforms but survives. Entry frequency drops 40% — strategy becomes cautious in high-vol regime." |
  | 2022 bear | 2022-01 to 2022-12 | -0.2 | -30% | 45 days | 22 | "⚠️ Extended drawdown (45 days). Negative Sharpe but max DD within tolerance. Strategy continues trading but mean-reversion signals misfire in trending bear." |
  | Bull run | 2023-01 to 2024-06 | 1.8 | -8% | 4 days | 35 | "✓ Strong outperformance. Low drawdown, fast recovery. Strategy excels in low-vol trending conditions." |

**Agent commentary guidelines (encoded in agent prompt)**:
- **Flag extended drawdown duration**: If avg drawdown duration in any scenario exceeds 2× the primary evaluation period's avg drawdown duration → flag as "⚠️ Extended drawdown risk in [regime]"
- **Flag Sharpe degradation**: If scenario Sharpe drops below 0 → comment on why (signal logic breakdown in that regime)
- **Highlight outperformance**: If scenario Sharpe exceeds primary evaluation by >50% → comment positively ("Strategy excels in [conditions]")
- **Flag trade frequency collapse**: If num_trades drops below 25% of primary evaluation trade count → flag as "⚠️ Low signal generation in [regime] — strategy may become inactive"
- **Flag high correlation with regime**: If the strategy performs identically across all scenarios (±10% Sharpe variance) → comment that it may be regime-agnostic (positive) or that stress tests are not providing differentiation (neutral)
- **Comment on recovery speed**: If max drawdown recovery takes >2× the primary evaluation period's max DD duration → flag as "⚠️ Slow recovery — strategy may not suit operators with low drawdown tolerance"

**Aggregate stress characterization (bottom of section)**:
- "Best regime: [scenario name] — [why]"
- "Worst regime: [scenario name] — [why, but whether it's still within tolerance]"
- "Overall regime robustness: HIGH / MEDIUM / LOW" (based on variance of Sharpe across scenarios — low variance = regime-agnostic = HIGH robustness)
- "Minimum requirement check: PASS / FAIL" (only fails on catastrophic collapse thresholds above)

### 7. Final Verdict & Risks
- Agent's confidence level (LOW / MEDIUM / HIGH) in the strategy's live viability
- Top 3 risks identified (e.g., "sensitive to fast_period, narrow corridor", "poor performance in bear markets", "high complexity with 4 filters may indicate overfitting")
- Recommended next steps for the operator (e.g., "review stress test failures in 2022 bear market", "consider removing the volume filter to reduce complexity")

### 8. Abandonment Report (variant — produced when agent stops early)
- Trigger: agent decides to abandon after ANY stage (refinement, sweep, sensitivity, or stress test)
- Contains: which stage failed, metrics at time of abandonment, what was tried (iteration history), specific reason for stopping (e.g., "Sharpe never exceeded 0.3 after 5 refinement iterations", "all top-5 candidates showed HIGH overfitting risk on sensitivity", "failed 3/4 stress test scenarios")
- Shorter than a full decision report — sections 4-7 may be partially filled or absent depending on how far the agent got before abandoning
- Same Pydantic model (`AgentDecisionReport`) with a `status: "abandoned"` field and nullable sections

**Storage**:
- JSON blob stored in `pipeline_runs.agent_report_json` column (new column on the `pipeline_runs` table from Feature 3.8)
- Markdown rendering for dashboard display via Jinja2 template
- Also written to `research/reports/{strategy_name}/agent_decision_report.md` for offline reading

**Architecture decisions**:
1. The report is generated by the AI agent (Feature 7.1) AFTER the pipeline completes — it's the agent's output, not the pipeline's.
2. The pipeline provides all raw data (metrics, sensitivity results, stress test results, iteration history). The agent composes the narrative.
3. Report schema validated via Pydantic model (`AgentDecisionReport`) before storage.
4. The `pipeline_runs` table gets a new column: `agent_report_json TEXT` (NULL for manual pipeline runs).
5. Predefined stress test scenarios stored in `config.yaml → agent.stress_test_scenarios` (list of {name, start_date, end_date} objects). The operator configures which periods to test before launching the agent.

**Config for stress test scenarios (in config.yaml)**:

> **Note**: The `agent` config section shown below does not yet exist in `SystemConfig`.
> `max_refinement_iterations` is currently at `llm.max_refinement_iterations` (default: 3).
> The `agent` section keys below are proposed for Feature 7.1's spec phase —
> they will need to be added to `SystemConfig` and `product_requirements.md` config schema
> when that feature is specified.

```yaml
agent:
  stress_test_scenarios:
    - name: "COVID crash"
      start: "20200201"
      end: "20200430"
    - name: "2022 bear market"
      start: "20220101"
      end: "20221231"
    - name: "2023-2024 bull run"
      start: "20230101"
      end: "20240630"
  max_refinement_iterations: 5         # Configurable — agent checks this budget before each iteration
  complexity_warning_threshold: 3  # filters added beyond paper's original
  overfitting_stability_floor: 0.5  # stability score below this = HIGH risk
```

**Spec target**: Feature 7.1 (AI Strategy Generation). The report is produced by the agent, not by the pipeline infrastructure.

**Priority**: P1 — Integral part of the agent review workflow. Without the report, the operator has no way to understand agent decisions.

**Impact on current features**:
- Feature 3.4 (Evaluation Pipeline): No change. Produces `EvaluationResult` consumed by the report.
- Feature 3.5b (Sensitivity Analysis): Produces `SensitivityResult` consumed by the report.
- Feature 3.6 (Stress Testing): Produces `StressTestResult` consumed by the report.
- Feature 3.8 (Pipeline Orchestrator): Provides iteration history and raw pipeline data. Adds `agent_report_json` column to `pipeline_runs` table.
- Feature 6.2 (Dashboard): Renders the report as an expandable card section in the agent review queue.



---

## 29. Dual Dispatch Mode — Tick-Based vs Historical-Wake Strategy Execution

**Context**: Feature 4.3 built the tick-based live data pipeline (`FeedManager` → `BarAccumulator` → `TimeframeAggregator`) which requires a continuous TWS connection during RTH to accumulate ticks into bars. This works on a dedicated server but is impractical for a personal-PC workflow where the operator starts the system near end-of-day, processes signals, submits orders, and shuts down. The operator needs both modes to coexist: tick-based for server deployment, and a lighter historical-wake mode for personal-PC use.

**The two modes**:

### Mode A: Tick-Based (Continuous Connection)
- System runs during RTH, connected to TWS.
- `reqMktData` streams ticks → `BarAccumulator` builds bars in real time → `TimeframeAggregator` folds to higher timeframes.
- Bars available ~0ms after bar close. Lowest latency.
- Staleness detection, placeholder generation, contiguity assertion all active.
- Required infrastructure: full `FeedManager` pipeline (Feature 4.3).
- Market data line slots consumed (100 concurrent cap, CT-04).

### Mode B: Historical-Wake (On-Demand Connection)
- Operator starts the system at any point during or after RTH.
- System connects, calls `reqHistoricalData` for each subscribed contract to fetch completed bars since last known bar.
- Downloaded bars fed directly into the strategy's rolling window — same `pd.DataFrame` schema, same `generate_signals()` interface.
- Higher timeframes aggregated from downloaded base bars using the same `TimeframeAggregator._fold()` logic (batch, not streaming).
- No `reqMktData` subscription needed — no market data line usage.
- After signal processing + order submission, system can disconnect.
- Pacing: 11-second delay per `reqHistoricalData` call per contract.

### Applicability by bar size

| Bar Size | Tick Mode (A) | Historical-Wake Mode (B) | Notes |
|----------|--------------|-------------------------|-------|
| 1 min | Recommended | Workable but tight — 11s pacing per contract eats into 60s bar budget | Mode B latency may cause missed execution windows |
| 5 mins | Ideal | Good — 11s pacing negligible vs 300s bar period | Mode B is practical for polling every 5 min |
| 15 mins+ | Works | Excellent — minimal overhead | Mode B polling every 15-60 min is trivial |
| 1 day | Overkill (78 bars of tick accumulation) | Ideal — one `reqHistoricalData` call | Mode B is the natural fit |

### Strategy code is mode-agnostic
The strategy receives the same `pd.DataFrame` with the same UTC DatetimeIndex and OHLCV + synthetic schema regardless of mode. `generate_signals()` cannot distinguish whether the bars came from live tick accumulation or a historical data request. This is by design — the strategy interface (`BaseStrategy`) is pure computation with no I/O awareness.

**Spec must define (during Feature 5.1 — Strategy Dispatcher)**:

1. **Config key**: `execution.dispatch_mode: "tick" | "historical_wake"` — selects which data acquisition path the dispatcher uses.
2. **Historical-wake dispatcher flow**: Connect → `reqHistoricalData` per contract (reuse `GapFillCoordinator` infrastructure or a simpler one-shot wrapper) → build rolling window DataFrame → call `generate_signals()` once per strategy → submit orders → optionally disconnect.
3. **Polling variant for intraday Mode B**: If `dispatch_mode == "historical_wake"` and strategy timeframe is intraday (5 min, 15 min, etc.), the dispatcher runs a periodic loop: sleep until next bar boundary → `reqHistoricalData` for latest bar → process signal → repeat. Sleep intervals aligned to bar period boundaries.
4. **Daily variant for Mode B**: Single-shot — fetch yesterday's daily bar (or aggregate from today's 5-min bars if after market close), invoke strategy once, done.
5. **Mixed mode**: If some strategies need tick-based (1-min scalper) and others need historical-wake (daily swing), the dispatcher should support per-strategy mode overrides. Default comes from config, but a strategy could declare its preferred mode. This avoids forcing the operator to run the full `FeedManager` pipeline when only daily strategies are active.
6. **Last-price for risk gates**: Mode B needs a mechanism for Gate 8 (price cap guard) — either fetch the latest quote via a snapshot `reqMktData(snapshot=True)` (one-shot, doesn't consume a market data line), or use the most recent bar's close as an approximation. Design trade-off to resolve in the spec.
7. **Mark-to-market for drawdown monitoring**: In Mode A, `get_last_price()` provides continuous MtM. In Mode B, MtM is only updated when historical bars are fetched. The spec must define whether kill-switch drawdown monitoring (KS-04) is relaxed in Mode B (checked only at bar fetch time) or whether a background `reqMktData` subscription is maintained for critical risk instruments even in Mode B.
8. **Graceful degradation**: If Mode B `reqHistoricalData` fails (pacing violation, IBKR outage), the dispatcher should log the failure and skip signal generation for that cycle rather than crashing. Strategies remain in their current state.

**Interaction with existing features**:
- **Feature 4.3 (this feature)**: Mode A uses the full pipeline. Mode B bypasses `FeedManager`/`BarAccumulator` entirely — uses `reqHistoricalData` directly (gateway method already exists from Task 0) + `TimeframeAggregator._fold()` as a batch utility.
- **Feature 4.4 (Execution Manager)**: Gate 8 price cap check needs a price source in both modes.
- **Feature 5.4 (Kill Switch)**: Drawdown monitoring in Mode B has reduced MtM frequency.
- **Phase 8 (Universe Strategy)**: Mode B for daily strategies is architecturally identical to the Universe Strategy scheduled-wake model (US-04, US-05). Consider sharing infrastructure.

**Pre-decided resolutions**:
- Both modes MUST be available in the same binary. No separate builds or entry points.
- The strategy interface is mode-agnostic — no `if dispatch_mode == ...` in strategy code.
- Mode B can reuse the `GapFillCoordinator`'s `reqHistoricalData` + pacing infrastructure where feasible, but the spec may choose a simpler one-shot wrapper if the gap-fill coordinator's reconnection-specific logic adds unnecessary complexity.

**Priority**: P0 — Must be resolved during Feature 5.1 (Strategy Dispatcher) spec. The dispatcher's entire design depends on which data acquisition mode is active.

**Impact on existing features**:
- Feature 4.3: No retroactive changes. Mode A uses it as-is. Mode B bypasses it.
- Feature 5.1: Primary consumer. The dispatcher must implement both paths.
- Feature 4.4: Must handle price-source differences between modes.
- Feature 5.4: Must handle reduced MtM frequency in Mode B.

---

## 30. Entry Prices and the Price Limit Before the Open

**Decided by Adam on 29 December 2026.** Applies to daily and weekly entries, which are decided on the last close and sent before the next open.

- A strategy's own entry price (`metadata.limit_price`) is used unchanged, as a limit order for that day.
- Without one, the entry is a limit order at the last close plus or minus `risk.entry_collar_pct`. In the US it is for the opening auction only. London has no such limit order, so there it is good for the day.
- Gate 8 checks these entries one way only. A price up to `risk.entry_collar_pct` worse than the last close passes, and anything beyond that is rejected. A better price passes at any distance.
- `risk.entry_collar_pct` is a setting, 2% by default.

**Why.** The old rule rejected any entry more than 0.5% from the last price, on either side. That would have refused a strategy buying on a dip of 1% or more, although a low buying price cannot overpay. The check is there to stop overpaying, so it now looks only at the expensive side. The distance is wider than 0.5% because shares often open more than 0.5% from the last close, and missed entries make live results drift from the backtests. It is a setting because the right distance depends on how volatile the traded shares are.

`risk.price_cap_pct` (0.5%, both sides) still applies to entries sent during trading hours.

**Entries that wait for a level** (`metadata.entry_stop_price`, for breakouts) have their own check, because a level is on the expensive side by design. Their limit is measured from the level: at most `risk.entry_stop_limit_pct` beyond it, 2% by default. Adam asked on 29 December 2026 that this can be switched off (`null`), so that only the strategy's own prices count. Such an entry then buys at any price after a gap, and the risk gates can only set aside a reserve for it (`risk.plain_stop_reserve_pct`, 5%). See `docs/specs/stop-entries/spec.md`.

---

## 31. How the Kill Switch Closes Positions

**Built on 29 December 2026.** Adam chose to widen the limit in steps of 1%, 3% and 5% the same day. `risk.liquidation_limit_steps_pct: [1.0]` turns it off.

- Stocks are closed with a limit order 1% through the latest price, not with `MKT PRT`. IBKR refuses `MKT PRT` for stocks with error 387 (tested on paper TWS on 29 December 2026).
- If the order does not fill in 5 seconds, its limit moves to 3%, then 5%. It is always the same order, so it cannot fill twice.
- While the market is closed, the order starts at 5% and waits for the open.

**Why.** A sell limit 5% below the market still sells at the market price. The limit only says what is unacceptable. Without a paid data subscription the latest price can be 15 minutes old, and the kill switch fires when prices move fast, so a fixed 1% could leave a position open after its stops were cancelled. A plain market order has no worst price and stays forbidden.
