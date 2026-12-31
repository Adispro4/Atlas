# Atlas

Systematic trading platform for Interactive Brokers, in Python 3.12, run by one operator (Adam).
Three entry points share one codebase and one strategy directory:

- `research.py`: offline CLI for data download, sweeps, backtests, evaluation and reports.
- `live.py`: async live process for the IBKR gateway, strategies, risk, execution and the operator API. Modes: `paper`, `live`, `dry_run`.
- `dashboard.py`: the web pages on `127.0.0.1`. It starts the other two as separate processes and reads the trading databases read-only.

`src/core` holds shared code, `src/strategy` and `src/indicators` are pure logic, `src/gateway` talks to TWS, `src/execution` trades, `src/backtest` researches, `src/data` ingests, `src/dashboard` is the UI. `pythonclient/` is the vendored `ibapi`: do not edit or lint it.

## Commands

Use `uv` and the project `.venv` (Windows: `.venv\Scripts\python.exe`).

```
uv sync --extra dev --extra research
pytest <paths> -m "not live_connection and not requires_tws"   # offline tests, only those relevant to the change
ruff check . && ruff format --check . && lint-imports
mypy src                                                 # has a known backlog: add no new errors
```

**A plain `pytest` is not safe to run casually.** `tests/conftest.py` turns live tests on by default. They connect to TWS, place paper orders and can cancel every open order on the account. Always pass the `-m` filter above unless Adam asked for live tests.

**Run only the tests that a change can affect.** Tests mirror the source: for `src/execution/state` run `tests/unit/execution/state` and `tests/integration/execution`. Add `tests/e2e` for any change to the live path, and the tests of every module that uses changed shared code. Re-run only what failed while fixing it. Run the full offline suite (no paths) once, before a branch is merged.

Live tests need TWS in paper mode, one pytest process at a time (they share client IDs), and US market hours (from 14:30 London, normally) for anything that must fill. Never bypass the paper-account guard in `tests/conftest.py`.

## Rules that always apply

1. Never start `live.py` in `live` mode, send an order to a non-paper account, or delete a `data/KILLSWITCH_*` file. Only Adam does those. Such a lockfile means trading was halted.
2. Every order passes the risk gate, and is written to `audit.sqlite` before it is sent. No order goes out before boot reconciliation passes or after the kill switch fires.
3. Entry orders carry stop-loss and take-profit brackets. Universe strategies are the only exception.
4. Money uses `decimal.Decimal`, converted through `to_execution_decimal()`. Signals and indicators use `float64`.
5. Timestamps are UTC and timezone-aware. Strategies see closed bars only.
6. `src/backtest` never imports `src/gateway` or `src/execution`, and they never import it. `lint-imports` enforces this.
7. Strategies do no I/O and give the same output for the same input.
8. Secrets live in `.env`, never in code, config or logs. The dashboard binds to `127.0.0.1` only.
9. Never weaken, skip or delete a test to make a change pass. If an existing test fails, say so and explain why.

If a rule here or in `.claude/rules/` conflicts with the code or with another rule, follow the rule, and tell Adam so it can be corrected. Do not quietly work around it.

## Where to find things

Detailed rules in `.claude/rules/` load by themselves when you open matching files:

| File | Covers |
|---|---|
| `architecture.md` | Layout, module responsibilities, allowed imports, databases |
| `contracts.md` | Strategy interface, signals, validation, virtual ledger, lifecycle |
| `execution-live.md` | Orders, 10 risk gates, kill switch, reconciliation, alerts |
| `data-pipeline.md` | IBKR pacing, schema, bar building, staleness, reconnection |
| `tech-constraints.md` | Precision, asyncio and threads, security, testing, tooling |

Read these when the task needs them:

- `docs/roadmap.md`: what is built, what is next, and dependencies between features.
- `docs/backlog.md`: open faults and follow-ups. Check it before changing a module.
- `docs/requirements.md`: requirement IDs (GW-01, KS-04, DB-01 and so on), config schema, logging.
- `docs/specs/<feature>/`: requirements, design and tasks for each built feature. They record intent at build time, so trust the code where they differ.
- `docs/design-notes.md`: decisions and open design questions for later features.
- `docs/ibkr-market-data.md`: account data permissions and contract settings.
- `docs/position-sizing-evaluation.md`: the deferred sizing feature (3.4b).

## Workflow

Who does what:

| Work | Planning | Implementation | Review |
|---|---|---|---|
| **Critical** | Opus, high effort | Opus | Opus |
| Everything else | Opus | Sonnet, through the `implementer` agent | Opus |

**Critical** means anything that can change what is traded or whether trading stops: placing, sizing, cancelling or tracking live orders, fills and positions, the risk gate, equity and loss limits, the kill switch, shutdown, reconciliation, the gateway, the live startup path, and the state and audit databases. If unsure, treat it as critical. Never give critical code to Sonnet, even one small task of a larger feature.

Plan critical work thoroughly. Adam prefers a longer wait to a thinner plan. If the session is not on Opus at high effort, ask Adam to run `/model opus` and `/effort high` before planning.

**Large work** (a new feature, or any critical change beyond a clear bug fix):

1. **Plan** with the `plan-feature` skill. Read the real code, ask Adam about open choices with a recommendation for each, and write one spec. Mark each task `[opus]` or `[sonnet]`.
2. **Stop for Adam's approval** of the spec before changing any code.
3. **Implement** task by task. Do `[opus]` tasks yourself in the main session. Give `[sonnet]` tasks to the `implementer` agent one at a time, in parallel only when they touch different files.
4. **Check every hand-off yourself**: read the diff and the test output rather than relying on the agent's summary.
5. **Prove it end to end** through the real entry point with a simulated broker. Unit tests with mocks do not show that parts are connected.
6. **Review** with the `review-feature` skill, then update `docs/roadmap.md` and `docs/backlog.md`.

**Small work** (a clear bug fix, a test, a doc change): say what you will change in a few lines, do it, test it. No spec, and no agent unless it saves time. The model split above still applies.

Work on a branch, never directly on `master`. Commit or push only when Adam asked for it.
