# Steering Rule Review — Proposals

Produced by the periodic review process (`.kiro/prompts/audit_steering_rules.md`).
First run: 2026-09-02.

---

## Friction Log Entries Addressed

### R-01: spec_phase_issues #24 — Superseded by Finalized Feature 3.8 Spec

- **Rule(s) affected**: `spec_phase_issues.md` § #24 "Research Pipeline Orchestrator"
- **Friction log entry**: 2026-08-06 — Feature 3.8 Research Pipeline Orchestrator, build session scan (Layer 0), entry 1
- **Proposed change type**: Clarify
- **Current wording**: #24 contains a full API sketch, `PipelineResult` model, `pipeline_runs` DDL, and five architecture decisions including decision 5: "Idempotent re-runs: Running the pipeline twice on the same strategy overwrites the previous `pipeline_runs` row (same `strategy_name`)." It also references `config.yaml → agent.max_refinement_iterations` (default 5).
- **Problem with current wording**: The finalized `.kiro/specs/research-pipeline-orchestrator/design.md` and `tasks.md` mandate the opposite on multiple points: (a) `_persist_run()` inserts a new `pipeline_runs` row per run (never REPLACE) — the spec's Property 19 requires exactly `k` rows for `k` runs. (b) The API surface differs: `PipelineResult` uses `sweep_results` (plural) plus `candidate_results`, and includes `source` / `dry_run` / `skip_zipline` / `top_n` parameters absent from #24's sketch. (c) The `pipeline_runs` DDL lacks the `source` and `top_n_used` columns the design specifies. (d) The config path is `llm.max_refinement_iterations` (default 3) in the implemented `SystemConfig`, not `agent.max_refinement_iterations` (default 5) as #24 proposes. A reader following #24 alone would build semantics that the finalized spec's property tests reject.
- **Proposed new wording**: Add a pointer block at the top of #24:

  ```markdown
  > **Superseded**: The API sketch, DDL, and architecture decisions below were pre-design intent.
  > The authoritative contract is `.kiro/specs/research-pipeline-orchestrator/` (requirements.md,
  > design.md, tasks.md — approved 2026-08). Key divergences: insert-only `pipeline_runs` rows
  > (not overwrite), `llm.max_refinement_iterations` (not `agent.*`), expanded `PipelineResult`
  > model with `candidate_results`. Treat the text below as historical context, not a live contract.
  ```

  Apply the same "Superseded" pointer pattern to #21, #22, and #23 if their features (3.6, 3.7, 3.5b) have finalized specs. (Verification: #21 → Feature 3.6 stress_test.py exists. #22 → Feature 3.7 adhoc_builder.py exists. #23 → Feature 3.5b sensitivity.py exists. All three have been built, so all three qualify for the same treatment.)
- **Safety impact**: None. This is a documentation accuracy fix. No behavior, safety property, or live-path logic is affected.
- **Affected downstream artifacts**: Any future spec session that reads #24 for guidance. No code change needed — the code already follows the finalized spec, not #24.
- **Status**: Done

---

### R-02: architecture.md §3 — Stale `src/backtest/` File Table

- **Rule(s) affected**: `architecture.md` § 3 "Module Responsibilities" → `src/backtest/` file table
- **Friction log entry**: 2026-08-06 — Feature 3.8 Research Pipeline Orchestrator, build session scan (Layer 0), entry 2
- **Proposed change type**: Clarify
- **Current wording**:
  ```
  | `vectorbt_adapter.py` | Translates BaseStrategy to Vectorbt signal arrays |
  | `zipline_adapter.py`  | Wraps BaseStrategy into Zipline TradingAlgorithm |
  | `parameter_sweep.py`  | Grid/random search engine (BT-02) |
  | `metrics.py`          | Sharpe, Sortino, Calmar, drawdown, win rate, profit factor (BT-03) |
  | `walk_forward.py`     | Walk-forward optimisation with IS/OOS splits (BT-07, BT-08) |
  | `reporting.py`        | Markdown report generation (RP-01–RP-04) |
  | `bundle_ingest.py`    | Zipline bundle ingestion from Parquet store (BF-01, BF-02) |
  ```
- **Problem with current wording**: Four files use names that never existed in the repo: `vectorbt_adapter.py` (actual: `vectorbt_screener.py`), `zipline_adapter.py` (actual: `zipline_portfolio_engine.py`), `walk_forward.py` (never built — walk-forward is deferred per BT-08), `bundle_ingest.py` (actual: `zipline_bundle_ingest.py`). Eight implemented modules are missing from the table entirely: `adhoc_builder.py`, `correlation.py`, `evaluation.py`, `pipeline.py`, `sensitivity.py`, `sizing_rules.py`, `stress_test.py`, `_numpy_fallback.py`, `_types.py`. The `spec_generation_framework.md` §7 File Location Map already uses the correct names — so the two steering files disagree with each other.
- **Proposed new wording**: Replace the `src/backtest/` table with:
  ```
  | File | Responsibility |
  |------|---------------|
  | `vectorbt_screener.py` | Vectorized strategy screening, IS/OOS split, parameter grid execution (BT-02, BT-07) |
  | `zipline_portfolio_engine.py` | Multi-strategy portfolio simulation via Zipline (BT-04) |
  | `zipline_bundle_ingest.py` | Zipline bundle ingestion from Parquet store (BF-01, BF-02) |
  | `parameter_sweep.py` | Grid/random search engine, parameter space models (BT-02) |
  | `metrics.py` | Sharpe, Sortino, Calmar, drawdown, win rate, profit factor (BT-03) |
  | `evaluation.py` | Polymorphic evaluation pipeline, discard engine (RP-03) |
  | `reporting.py` | Markdown report generation with vectorbt charts (RP-01, RP-02) |
  | `sensitivity.py` | Parameter sensitivity analysis, stability scoring, cliff detection |
  | `stress_test.py` | Cross-dataset strategy stress testing |
  | `adhoc_builder.py` | Declarative single-pass backtest without strategy class |
  | `pipeline.py` | Research pipeline orchestrator — sweep→zipline→evaluate chaining |
  | `correlation.py` | Benchmark & strategy-to-strategy correlation analysis |
  | `sizing_rules.py` | Position sizing rule models (Fixed Fractional, ATR-Scaled, Vol Targeting, Kelly) |
  | `_numpy_fallback.py` | NumPy-only portfolio simulation fallback when Zipline unavailable |
  | `_types.py` | Internal type aliases for the backtest package |
  | `__init__.py` | Public API exports via `__all__` |
  ```
- **Safety impact**: None. Documentation accuracy only.
- **Affected downstream artifacts**: None — all existing code and specs already use the real filenames.
- **Status**: Done

---

### R-03: architecture.md §9 — Ambiguous `__all__` "Up-to-date" Rule

- **Rule(s) affected**: `architecture.md` § 9 "`__all__` Exports"
- **Friction log entry**: 2026-08-06 — Feature 3.8 Research Pipeline Orchestrator, Task 1.1 (pipeline exception family)
- **Proposed change type**: Clarify
- **Current wording**: "Required in `__init__.py` of: `src/core/`, `src/strategy/`, `src/indicators/`, `src/live/`, `src/data/`. Keep alphabetically sorted and up-to-date."
- **Problem with current wording**: "Up-to-date" is ambiguous. Strict reading: the package `__init__.py` must mirror every public name in every module. Loose reading: whatever IS listed must be accurate and sorted, but not every module-level public name needs re-export. The codebase follows the loose reading: `src/core/errors.py` exports 21 names in its own `__all__`, but `src/core/__init__.py` re-exports only 9 of those (now 11 with recent additions). Seven exception classes added by Features 2.3–3.7 were never re-exported from the package `__init__.py`. Further, `tests/unit/core/test_init.py` hard-locks the count at exactly 20 names with an exact-set assertion, making the strict reading impossible without also updating that test. The ambiguity creates friction on every feature that adds a new public name to `src/core/errors.py`.
- **Proposed new wording**: Replace the current rule text with:

  "Required in `__init__.py` of: `src/core/`, `src/strategy/`, `src/indicators/`, `src/live/`, `src/data/`. Keep alphabetically sorted. Package `__init__.py` re-exports the names that downstream modules actually consume across package boundaries; it is not required to mirror every public name in every sub-module. Module-level `__all__` (e.g. `src/core/errors.__all__`) MUST list every public name in that module. When a new public name is added to a module, update the module's own `__all__`; add it to the package `__init__.py` only if it will be imported as `from src.core import X` by external consumers."
- **Safety impact**: None. This codifies existing practice without changing any safety property.
- **Affected downstream artifacts**: `tests/unit/core/test_init.py` should be updated to assert against the actual set of re-exported names rather than a hardcoded count, to avoid this friction recurring. (That's a code change — outside scope of this prompt, flagged as follow-up.)
- **Status**: Done

---

## Self-Identified Issues

### R-04: spec_generation_framework.md §5 — Phantom Steering File Names in Checklists

- **Rule(s) affected**: `spec_generation_framework.md` § 5 "Multi-Timeframe (MTF), Risk & Data Guardrails Imprinting" — both checklists, plus the § 1 example Steering Documentation Map
- **Friction log entry**: Self-identified
- **Proposed change type**: Clarify
- **Current wording**: The §5 checklists reference six steering files by names that don't exist in `.kiro/steering/`:

  | Referenced Name | Actual File |
  |---|---|
  | `data_integrity.md` | `data_pipeline.md` |
  | `ibkr_market_data.md` | `data_pipeline.md` |
  | `system_standards.md` | `tech_constraints.md` + `contracts.md` (content was split) |
  | `risk_management.md` | `execution_live.md` |
  | `execution_safety.md` | `execution_live.md` |
  | `tech.md` | `tech_constraints.md` |

  The §1 example Steering Documentation Map also uses `system_standards.md` and `risk_management.md` as example values.

- **Problem with current wording**: Every existing spec's Steering Documentation Map was written using these phantom names (confirmed in specs for Features 1.1, 1.3, 2.1, 2.2, 2.3, 2.4). Since steering files have a `fileMatchPattern` of `.kiro/specs/**`, the phantom names have been operating as informal aliases that agents resolve by content recognition. However, the mismatch means a new agent following §5 literally would look for files that don't exist, and the entire checklist "Source" column provides broken references.
- **Proposed new wording**: Update the §5 checklist Source columns and the §1 example to use actual filenames:

  **Timeline & Data Integrity checklist** — update Source column:
  | Check | Source (current) | Source (corrected) |
  |---|---|---|
  | Closed Bars Only | `data_integrity.md` §2 | `data_pipeline.md` §10 |
  | 1-Minute Atomic Baseline | `data_integrity.md` §1 | `data_pipeline.md` §9 |
  | UTC Normalization | `ibkr_market_data.md` §5 | `data_pipeline.md` §5 |
  | Contiguous Index | `data_integrity.md` §3 | `data_pipeline.md` §10 |
  | Parquet Filename Metadata | `ibkr_market_data.md` §5 | `data_pipeline.md` §5 |
  | Cross-Timeframe Verification | `data_integrity.md` §6 | `data_pipeline.md` §11 |
  | Staleness Guard | `data_integrity.md` §4 | `data_pipeline.md` §13 |

  **Risk & Execution Safety checklist** — update Source column:
  | Check | Source (current) | Source (corrected) |
  |---|---|---|
  | Janus Inbound / Direct Outbound | `system_standards.md` §9 | `tech_constraints.md` §2 |
  | 3-Policy Order Lifecycle | `execution_safety.md` §2 | `execution_live.md` §7 |
  | GTC Bracket Children | `risk_management.md` §5 | `execution_live.md` §5 |
  | 10-Gate Risk Matrix | `risk_management.md` §7 | `execution_live.md` §9 |
  | Signal Freshness Windows | `risk_management.md` §4 | `execution_live.md` §4 |
  | No-Fly Zone (Close) | `risk_management.md` §4 | `execution_live.md` §4 |
  | Daily Strategy Wake | `data_integrity.md` §7 | `data_pipeline.md` §15 |
  | Write-Ahead Order Audit | `execution_safety.md` §1 | `execution_live.md` §6 |
  | PermId Tracking | `execution_safety.md` §3 | `execution_live.md` §10 |
  | Decimal Money Path | `tech.md` §1 | `tech_constraints.md` §1 |

  **§1 example Steering Documentation Map** — update example entries:
  ```markdown
  | system_standards.md | PRIMARY | ... |   →   | tech_constraints.md | PRIMARY | ... |
  | risk_management.md  | PRIMARY | ... |   →   | execution_live.md   | PRIMARY | ... |
  | data_integrity.md   | SECONDARY | ... | →   | data_pipeline.md    | SECONDARY | ... |
  ```

- **Safety impact**: None. Documentation accuracy fix. The underlying rules being referenced are unchanged.
- **Affected downstream artifacts**: All existing spec `requirements.md` files (Features 1.1, 1.2, 1.3, 2.1, 2.2, 2.3, 2.4, 3.1–3.9) use the old phantom names in their Steering Documentation Maps. These are historical records of what was referenced during spec creation and do not need retroactive correction — but future specs will use the corrected names.
- **Status**: Done

---

### R-05: Kill Switch Lockfile Name — Cross-File Contradiction

- **Rule(s) affected**: `architecture.md` §1, `execution_live.md` §3, `tech_constraints.md` §7
- **Friction log entry**: Self-identified
- **Proposed change type**: Reconcile
- **Current wording**:
  - `architecture.md` §1 (Dual-Process table): `.kiro/KILLSWITCH_LIVE` and `.kiro/KILLSWITCH_PAPER`
  - `execution_live.md` §3 (Kill Switch Mechanisms table): `.kiro/KILLSWITCH`
  - `tech_constraints.md` §7 (Kill Switch IPC table): `.kiro/KILLSWITCH`
  - `tech_constraints.md` §9 (Prohibition table): "Auto-restarting with KILLSWITCH file present"
- **Problem with current wording**: `architecture.md` mandates per-mode suffixed lockfiles (`_LIVE` / `_PAPER`) for dual-process isolation ("Kill switch activation on one process MUST NOT affect the other"). The other two files reference a generic `.kiro/KILLSWITCH` without any suffix. These are contradictory. The `architecture.md` version is correct by design intent — dual-process isolation requires distinct lockfiles, otherwise activating the kill switch for paper trading would also block the live process from restarting.
- **Proposed new wording**: `architecture.md` wins (per-mode suffixed). Update the other two files:

  In `execution_live.md` §3, change the Mechanisms table row:
  ```
  | Filesystem lockfile `.kiro/KILLSWITCH` | All | ≤1s (polled) |
  ```
  to:
  ```
  | Filesystem lockfile `.kiro/KILLSWITCH_{MODE}` | All | ≤1s (polled) |
  ```
  and add a note: "Where `{MODE}` is `LIVE` or `PAPER` matching `config.yaml → ibkr.trading_mode`. See `architecture.md` §1 for dual-process isolation."

  In `tech_constraints.md` §7, change both table rows from `.kiro/KILLSWITCH` to `.kiro/KILLSWITCH_{MODE}`.

  In `tech_constraints.md` §9, change the prohibition row to: "Auto-restarting with KILLSWITCH_{MODE} file present".

- **Safety impact**: This is a safety-positive reconciliation. The suffixed naming prevents accidental cross-contamination between live and paper kill switch state, which is the whole point of dual-process isolation. The proposal makes the two less-specific files consistent with the more carefully specified architecture rule.
- **Affected downstream artifacts**: No code exists yet for the kill switch (Phase 5.4). The reconciled wording will govern the spec when Phase 5 is built.
- **Status**: Done

---

### R-06: spec_generation_framework.md §1 — Stale "11 Deferred Issues" Count

- **Rule(s) affected**: `spec_generation_framework.md` § 1 "Spec Phase Issues — Mandatory Cross-Reference"
- **Friction log entry**: Self-identified
- **Proposed change type**: Clarify
- **Current wording**: "The AI MUST check whether the feature being specified touches ANY of the 11 deferred issues listed in `spec_phase_issues.md`."
- **Problem with current wording**: `spec_phase_issues.md` now contains 27 entries (#1–#27), not 11. The count "11" was accurate when the framework was first written but has not been updated as new entries were added. The hardcoded count gives agents a false sense of the document's scope and could cause an agent to stop scanning after finding 11 entries.
- **Proposed new wording**: Replace "the 11 deferred issues" with "the deferred issues" (remove the count entirely so it doesn't go stale again):

  "The AI MUST check whether the feature being specified touches ANY of the deferred issues listed in `spec_phase_issues.md`."
- **Safety impact**: None. Procedural accuracy.
- **Affected downstream artifacts**: None.
- **Status**: Done

---

### R-07: product_requirements.md §3 — Stale Module Name in Domain Tag Table

- **Rule(s) affected**: `product_requirements.md` § 3 "Logging — Structured, Centralized, Domain-Tagged" → Domain Tags table
- **Friction log entry**: Self-identified
- **Proposed change type**: Clarify
- **Current wording**: `[SYSTEM.DATA]` row lists `src/backtest/bundle_ingest.py` as a source module.
- **Problem with current wording**: The file is actually `src/backtest/zipline_bundle_ingest.py`. The old name `bundle_ingest.py` was a planned name that was never used in the implementation. The `spec_generation_framework.md` §7 File Location Map and the actual codebase both use `zipline_bundle_ingest.py`.
- **Proposed new wording**: Change the `[SYSTEM.DATA]` row from:
  ```
  | `[SYSTEM.DATA]` | `src/data/*`, `src/backtest/bundle_ingest.py`, `src/backtest/metrics.py` |
  ```
  to:
  ```
  | `[SYSTEM.DATA]` | `src/data/*`, `src/backtest/zipline_bundle_ingest.py`, `src/backtest/metrics.py` |
  ```
- **Safety impact**: None. Documentation accuracy.
- **Affected downstream artifacts**: None — logging domain tags are used at runtime via `logging.getLogger(__name__)` which uses the actual module name automatically.
- **Status**: Done

---

### R-08: product_requirements.md §4 — Missing BT-06 in Requirement ID Registry

- **Rule(s) affected**: `product_requirements.md` § 4 "Requirement ID Registry" → Backtesting (BT) section
- **Friction log entry**: Self-identified
- **Proposed change type**: Clarify
- **Current wording**: The BT requirement IDs jump from BT-05 to BT-07 with no BT-06.
- **Problem with current wording**: The gap creates ambiguity: was BT-06 removed, or was it never assigned? If a spec or code comment references BT-06, there's no way to know what it was. This is a numbering hygiene issue.
- **Proposed new wording**: Add a placeholder row:
  ```
  | BT-06 | (Reserved — ID retired) |
  ```
  This documents the gap intentionally rather than leaving it as an apparent oversight.
- **Safety impact**: None. ID registry housekeeping.
- **Affected downstream artifacts**: None.
- **Status**: Done

---

### R-09: spec_phase_issues.md #24 — Stale `agent.max_refinement_iterations` Config Path

- **Rule(s) affected**: `spec_phase_issues.md` § #24 decision 9, and § #26 config block
- **Friction log entry**: Self-identified (related to R-01 but specifically about the config path)
- **Proposed change type**: Reconcile
- **Current wording**: #24 decision 9 states: "`config.yaml → agent.max_refinement_iterations` controls the maximum ad-hoc refinement cycles (default: 5, not hardcoded)." The #26 config block also shows `agent: max_refinement_iterations: 5`.
- **Problem with current wording**: The implemented `SystemConfig` (in `src/core/config.py`) and the `product_requirements.md` config schema both place this at `llm.max_refinement_iterations` with default 3. There is no `agent` section in `SystemConfig`. The #26 config block also proposes `agent.stress_test_thresholds`, `agent.benchmark_symbols`, and `agent.correlation_thresholds` which don't exist in the config schema yet — these are future config keys that will need to be added when Features 7.1 and 3.9 are specified.
- **Proposed new wording**: If R-01 is accepted (adding a "Superseded" banner to #24), this is largely covered. However, the #26 config block stands on its own since Feature 7.1 hasn't been specified yet. Add a note to the #26 config block:

  ```markdown
  > **Note**: The `agent` config section shown below does not yet exist in `SystemConfig`.
  > `max_refinement_iterations` is currently at `llm.max_refinement_iterations` (default: 3).
  > The `agent` section keys below are proposed for Feature 7.1's spec phase —
  > they will need to be added to `SystemConfig` and `product_requirements.md` config schema
  > when that feature is specified.
  ```
- **Safety impact**: None. Documentation accuracy to prevent config path confusion.
- **Affected downstream artifacts**: Feature 7.1 spec (not yet written) will need to reconcile the config location when it's specified.
- **Status**: Done

---

### R-10: spec_phase_issues.md — Superseded Entries for Built Features #21, #22, #23

- **Rule(s) affected**: `spec_phase_issues.md` § #21 (Cross-Dataset Stress Testing), #22 (Ad-Hoc Strategy Builder), #23 (Parameter Sensitivity Analysis)
- **Friction log entry**: Self-identified (the friction log entry for R-01 suggested this treatment for #21–#23 as well)
- **Proposed change type**: Clarify
- **Current wording**: #21, #22, and #23 each contain full architecture decision blocks, API sketches, and CLI patterns that were written as pre-spec planning notes.
- **Problem with current wording**: All three features have been fully specified, built, and tested:
  - #21 → Feature 3.6: `src/backtest/stress_test.py` exists, spec at `.kiro/specs/cross-dataset-stress-testing/`
  - #22 → Feature 3.7: `src/backtest/adhoc_builder.py` exists, spec at `.kiro/specs/adhoc-strategy-builder/`
  - #23 → Feature 3.5b: `src/backtest/sensitivity.py` exists, spec at `.kiro/specs/parameter-sensitivity-analysis/`

  Like #24, the pre-spec sketches may have minor divergences from the finalized designs. A reader following the `spec_phase_issues` entries instead of the finalized specs could be misled.
- **Proposed new wording**: Add the same "Superseded" pointer block used in R-01 to each of #21, #22, #23:

  For #21:
  ```markdown
  > **Superseded**: The authoritative contract is `.kiro/specs/cross-dataset-stress-testing/`.
  > Treat the text below as historical planning context, not a live contract.
  ```

  For #22:
  ```markdown
  > **Superseded**: The authoritative contract is `.kiro/specs/adhoc-strategy-builder/`.
  > Treat the text below as historical planning context, not a live contract.
  ```

  For #23:
  ```markdown
  > **Superseded**: The authoritative contract is `.kiro/specs/parameter-sensitivity-analysis/`.
  > Treat the text below as historical planning context, not a live contract.
  ```
- **Safety impact**: None. Documentation accuracy.
- **Affected downstream artifacts**: None — code was already built from the finalized specs.
- **Status**: Done
