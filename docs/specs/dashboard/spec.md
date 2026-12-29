# Dashboard

Status: **waiting for Adam's approval**. No dashboard code is written yet.
Written against `764e866` on `claude/record-history` (the live repair plus saved signals and daily equity). Parts marked `[opus]` are critical: Opus plans, implements and reviews them.

## 1. Goal and scope

One application on Adam's PC from which he researches a strategy, promotes exactly what was tested to paper trading, and watches and controls everything that trades. It is a program of its own: it stays open when trading is stopped, and trading goes on when it is closed.

**Build order:** research first, because Adam uses it to test the whole platform by hand. Then promotion and paper trading, then the trading pages, then live next to paper.

**In scope:** everything that `research.py` and `live.py` can do; the kill switch; Telegram alerts; roadmap items 6.1, 6.2 and 6.2a to 6.2e, and the upload page of 9.8.

**Out of scope:**

- Placing orders for a contract by hand. Adam does that in TWS.
- Approving orders. They go out automatically.
- Use from a phone. Section 6 keeps the way open.
- A form for building strategies without code. Strategies are Python files for now.
- AI-generated strategies and their review queue (roadmap 7.1).
- Intraday strategies, futures and options. Pages must not assume daily bars, whole-dollar stocks or a fixed number of strategies, so these can follow.

## 2. What the code allows today

| # | Finding | Consequence |
|---|---|---|
| D1 | The only web server runs inside `live.py` (`live.py:442`) and ends with it | The dashboard becomes a separate process |
| D2 | That server has no protection against other websites. A page open in Adam's browser could send it a "flatten" request | A secret token before any new command is added (R41) |
| D3 | **Nothing in Atlas checks which account it is connected to.** A paper config with the live port would trade real money. Only the tests have such a check | Must be fixed before paper and live run side by side (R35) |
| D4 | Paper and live would share databases, client IDs and the API port, because only one `config.yaml` exists | One config file per account (R34) |
| D5 | `live.py` and `research.py` write to the same `logs/system.jsonl`. At midnight each tries to rename it, and Windows refuses to rename a file that another program has open (known behaviour of Windows, not yet reproduced here) | One log file per process (R36) |
| D6 | Two processes that update the same price file can overwrite each other's bars: the file is read, merged and replaced without a lock | A lock around each update (R37) |
| D7 | Weights, limits and the list of strategies are read once at start. Nothing can change them while Atlas runs | Changes are saved, then applied by a restart (R31) |
| D8 | A strategy cannot be paused while Atlas runs. The schedulers do check the stored state before each run, so a pause command is a small addition | R28 |
| D9 | The kill switch reads its file every 0.5 seconds, also if the web server hangs | The button creates that file (R25) |
| D10 | No notifier exists, and 11 places call `send_alert()`, several with the wrong arguments | Telegram includes correcting them (R44) |
| D11 | The strategy's name is its file name, so one strategy cannot trade two symbols with two settings | A release gets a name of its own (R20) |
| D12 | Live loads whatever file has the configured name, tested or not | Only releases trade (R15 to R19, built in the strategy-backtest plan) |
| D13 | Sweeps, walk-forward, Monte Carlo and the ad-hoc builder use engines whose results differ from live | Their pages say so, and they cannot be the last step before promotion (R13) |

## 3. Prerequisites

| Order | Work | Where it is planned |
|---|---|---|
| 1 | Paper test of 30 December, then merge of the live repair and of `claude/record-history` | the live repair |
| 2 | Backtest that runs a strategy as it trades live, stage 1 | `docs/specs/strategy-backtest/spec.md` |
| 3 | The same plan, stages 2 and 3: parameters, sizes, closing rules, and releases, the only form in which a strategy can trade | same. Needed for promotion, not for the research pages |
| 4 | London ETFs and currencies | `docs/specs/london-etfs/spec.md`. Not needed first. Its columns appear on the pages when it is built |

Tasks 1 and 2 of this plan need only step 1.

## 4. Pages

A bar on top of every page shows each account with a coloured PAPER or LIVE label, its state (running, stopped, halted, not responding), today's P&L, the time of the next run, and its kill switch button.

**Research**

| Page | What it shows and does |
|---|---|
| Strategies | Every strategy file: valid or why not, parameters, last test, and where it trades. Edited since its last test is marked |
| Data | Symbols with their period, gaps and age. Download, update, upload a CSV file, view the price chart |
| New backtest | Strategy, symbols, dates, parameters (the form comes from the strategy's own `Parameters`), several strategies with weights. All assumptions are visible and editable: costs, slippage, starting equity |
| Runs | Running and finished work with progress, output and a stop button |
| Result | Key figures, equity curve, drawdown, monthly returns, trades on the price chart, and every signal with what became of it |
| Compare | Two or more runs side by side: settings, figures, curves, trades that differ |
| Robustness | Sweep, sensitivity, walk-forward, Monte Carlo, stress test, correlation |
| Promote | The stages a run has passed, what is missing, name, weight, account, and what the release would replace |

**Trading**, for each account

| Page | What it shows and does |
|---|---|
| Overview | Section 5 |
| Strategies | State, release with its date and fingerprint, weight, position, exposure, P&L, running Sharpe and drawdown. Pause, resume, remove, flatten |
| Strategy | One strategy: its curve against its backtest, positions with stop and target, trades on the price chart, signals, incidents |
| Signals and orders | Each signal, the order that came of it, the fill, or the reason why not. Filter by day, strategy, symbol, outcome. Each row opens its log lines |
| Risk and capital | Distance to every limit, cash and margin, exposure by strategy, symbol and currency |
| Incidents | Reports of section 7, alerts and risk events |
| Settings | Weights, limits, schedule, alerts. Every change with date, old and new value, and undo |

**System:** logs with search, a read-only database viewer, database sizes, last backup, clean-up, and the state of every process.

## 5. Overview and charts

Read from top to bottom, the first screen answers: is it running, how much did I make or lose, did it do what the strategies wanted, and where is my money.

1. **Figures:** equity, today's P&L, drawdown from the peak, running Sharpe, share of capital in use, and distance to the daily loss limit and to the kill switch.
2. **Today's signals:** strategies run, signals that wanted a change, orders sent, orders filled. Each step that lost some opens the list with the reasons.
3. **Equity curves:** the portfolio is always at full strength. Strategies that hold a position are lit, the others are faded. Hover or click lights any of them. Curves show return since each strategy's start, with a switch to P&L in dollars.
4. **Use of capital:** by strategy, the share allocated, the share in use, and cash.
5. **Positions** with stop, target and P&L.
6. **Open incidents and alerts.**

With 20 strategies there are not 20 colours that can be told apart. Lit strategies carry their name at the end of the line, each keeps its colour for good, and from the ninth on they share a neutral colour.

**Suggested extra charts**

- **Live against expectation**, for each strategy: the real curve inside the range that its backtest makes likely (5% to 95%). It answers whether a losing strategy is unlucky or no longer works. This is the comparison Adam asked for with a yardstick added.
- **Do the strategies differ?** A grid of the correlation between all strategies, and of the overlap of their drawdowns. Fifteen strategies that lose on the same days are one large bet.

Also worth a place: exposure and cash over time, the slippage between the price a signal assumed and the fill, and the time since the last peak.

## 6. Requirements

**The application**

- R1. `dashboard.py` SHALL start the dashboard on `127.0.0.1` without a connection to IBKR, and work when no trading process runs.
- R2. Closing or crashing the dashboard SHALL NOT affect a trading process or stop a running backtest. After its restart it SHALL find both again.
- R3. The dashboard SHALL open the trading and research databases read-only. All it writes itself is its own `data/dashboard.sqlite`, the portfolio files (R30) and the kill switch file. Releases are written by `research.py promote`.
- R4. IF a trading process does not answer, THEN its pages SHALL show the last stored state, its age, and "not responding". They SHALL never show old figures as current.
- R5. Pages SHALL show times in Adam's time zone, with the exchange's time on hover, and amounts with their currency.
- R6. The number of strategies, symbols and accounts SHALL NOT be limited by the layout. Tables page and filter on the server.

**Research**

- R7. All research work SHALL run as separate `research.py` processes, one at a time by default, with the rest queued. A page SHALL show progress and output, and be able to stop it.
- R8. IF the process ends without a result, or the PC restarts, THEN the work SHALL be shown as failed with its last lines, never as running.
- R9. A strategy file with an error SHALL show that error on its page and not affect the dashboard. The dashboard SHALL NOT load strategy code itself.
- R10. The backtest form SHALL refuse invalid parameters before starting, and show data that is missing with a button to download it.
- R11. A result page SHALL show everything needed to repeat the run: strategy code, parameters, data period, costs, and Atlas version. "Run again" fills the form with it.
- R12. **Reference runs:** Adam can mark a run as a reference. "Check references" SHALL repeat all of them and list every difference in trades and figures. As a backtest gives the same result each time, any difference comes from a change in code or data. This is the regression test Adam asked for.
- R13. Results of the older engines SHALL carry a note that they do not follow the live rules.
- R14. Downloads keep their present safety check, which refuses them during trading hours while positions are open. It SHALL look at every account, not one.

**Promotion: only what was tested may trade**

Adam decided on 29 December that a strategy may trade only in exactly the form that was tested, with no way around it. The strategy-backtest plan builds this (its R28 to R36): a **release** is a fixed copy of code, parameters, symbols, schedule and trading settings, with a fingerprint and the backtest it comes from. `live.py` trades releases only and checks the fingerprint itself. The dashboard adds the pages and no second mechanism.

- R15. The promote button SHALL run `research.py promote` for a finished run and show its answer. The page SHALL show which required stages the run has passed and which are missing. Neither the page nor a config file SHALL offer to skip one. Which stages are required is still open with Adam.
- R16. Before the button is active, the page SHALL show what will trade: code, parameters, symbols, schedule, settings, key figures, the weight, and the difference from the release it replaces.
- R17. The Strategies page SHALL show for each strategy file whether the file is untested, tested, or the same as a release, so that an edit after promotion is visible at once.
- R18. WHEN shared code or a setting has changed, the dashboard SHALL show which releases would open no new positions, before the next start, with a button for `research.py recheck`. It SHALL show the differences if the result is not identical.
- R19. IF `live.py` refuses a strategy, THEN the page SHALL show it as "not trading" with the reason that `live.py` gave.
- R20. A release SHALL have a name of its own, so that one strategy can trade several symbols or settings. Account, weight, date and a note by Adam SHALL be recorded with it.
- R21. Every trading page SHALL show the release that trades and link to its backtest. Signals, orders and trades SHALL be shown with the release they came from, and each close with its reason: stop-loss, target, closing rule, target weight, reversal or kill switch.
- R22. WHEN a release replaces another that holds a position, the page SHALL ask whether to keep the position or close it first. Closing first is preselected.
- R23. Promotion goes to paper. Paper to live is a separate step for the same release, with its own confirmation. It stays switched off in the config file until Adam enables it by hand.

**Control**

- R24. Actions: start and stop trading, pause, resume and remove a strategy, reduce or close a position, change weights and limits, kill switch. Each SHALL ask for confirmation, state what will happen to open positions and orders, and be recorded with time and result.
- R25. The kill switch button SHALL need one click and one confirmation, no typing. It SHALL work while the trading process hangs. The page SHALL then follow the liquidation until every position is closed.
- R26. IF the trading process is not running, THEN the page SHALL say before confirmation that the switch only blocks the next start and that positions stay open at IBKR.
- R27. The dashboard SHALL NOT delete the kill switch file. It shows the file's path and the steps, and Adam deletes it by hand.
- R28. A paused strategy SHALL open nothing, keep its position with stop and target, and be able to resume without a restart.
- R29. Stopping SHALL use the existing orderly shutdown. Stops and targets stay at IBKR.
- R30. The releases to run, their weights, and the limits of an account SHALL be kept in one portfolio file per account, written by the dashboard. The rest of the config stays a hand-written file with its comments. A setting that appears in both SHALL stop the start with a clear message.
- R31. A change SHALL be checked by the same rules that `live.py` applies at start, saved with its old value, and take effect at the next start. "Apply now" stops and starts that account. It SHALL be refused from 15 minutes before a scheduled run until its orders are settled.
- R32. Loosening a loss limit SHALL show the old and new amount in dollars and need a second confirmation. IF today's halt has fired, THEN new limits SHALL NOT lift it.
- R33. Starting an account in live mode from the dashboard SHALL be switched off in the config until Adam enables it by hand.
- R55. IF a changed setting is part of releases, such as the 2% entry limit, THEN the page SHALL say which releases must be checked again before it is saved.

**Paper and live at the same time**

- R34. Each account SHALL have its own config file, state database, audit database, log file, client ID, API port and kill switch file. IF two accounts share one of them, THEN the second SHALL NOT start.
- R35. After connecting, `live.py` SHALL compare the account number with the mode, before reconciliation. A paper process connected to a non-paper account, or the reverse, SHALL stop without sending anything.
- R36. Each process SHALL write its own log file. The dashboard merges them for display.
- R37. Updates of a price file SHALL be locked between processes.
- R38. Paper and live figures SHALL never be added together.

IBKR allows both logins at the same time. Live quotes reach the paper login only if both run on the same computer and the subscription is shared ([IBKR](https://www.interactivebrokers.co.uk/support/faq/content/live-paper-accounts-open-different-23298934), [paper data](https://www.interactivebrokers.co.uk/support/faq/content/market-data-considerations-paper-trading-1136176599)). Daily strategies need no live quotes. It means two copies of TWS or IB Gateway on two ports.

**Security, and the way to the phone**

- R39. Dashboard and trading processes SHALL listen on `127.0.0.1` only.
- R40. The dashboard SHALL refuse requests with a foreign `Host` or `Origin`, and every change SHALL need a token from its own page.
- R41. The API of a trading process SHALL need a secret token, created at each start and stored in a file that only local programs can read. The commands `live.py flatten` and `reduce` use it as well.
- R42. No page, log or alert SHALL contain a secret, an error trace, or the full account number.
- R43. Every action SHALL go through one function that knows who asks, from where, and what is allowed. Phone access later adds a login and an encrypted connection in front of it. Pages SHALL work on a narrow screen from the start.

**Telegram**

- R44. The trading process SHALL send: kill switch, daily loss halt, lost and restored connection, failed start, rejected order, position without stop, missed run, strategy not started or paused. Failure to send SHALL never delay trading.
- R45. After each run a summary SHALL be sent: strategies run, signals, orders, refusals with reasons. After the close: fills, P&L, equity, drawdown.
- R46. The dashboard process SHALL send an alert when a trading process that should run stops answering, because a crashed process cannot report itself. If both are down there is no message, so a missing daily summary is itself a sign.
- R47. The same event SHALL be sent at most once a minute, except the kill switch and fatal errors. Which events are sent can be set on the settings page. Adam creates the bot and puts its token in `.env`.

**Incident reports:** section 7. **Measures**

- R48. Running Sharpe SHALL use daily returns, annualised, over the last 60 sessions and since start. With fewer than 20 sessions the page SHALL say "not enough days". A strategy's return is its P&L on its allocated capital, the portfolio's on its equity.
- R49. Running drawdown SHALL be measured from the highest close so far, for the portfolio and each strategy, and show the kill switch level.
- R50. After each close, the dashboard SHALL run the backtest of every trading release from its promotion date to that day, and compare it with what happened: signals, orders, fills and P&L. A different signal for the same day is an incident, because both ran the same code on what should be the same data.
- R51. The expected range (section 5) SHALL come from resampled daily returns of the backtest behind the release, with a fixed random seed.

## 7. Incident reports

After each run, after each close, and on request, the dashboard compares what should have happened with what did. A report is a list of findings. Each says **what was expected, what happened, why, the evidence, and what to do**.

| Check | Expected | Sources |
|---|---|---|
| Run | Every due strategy has a signal row for each trading day | portfolio file, IBKR calendar, `strategy_signals` |
| Start | Every strategy of the portfolio is active | `strategy_state`, log |
| Signal to order | A wanted change leads to an order | `strategy_signals.outcome`, `risk_events` |
| Order to fill | An order fills completely | `order_audit`, that day's bar: how far the price stayed from the limit |
| Protection | Every position has stop and target | live state, working orders |
| Books | Atlas and IBKR hold the same | position monitor events |
| Backtest | Same signals and similar fills as R50 | `backtest_signals` |
| Process | No crash, lost connection, halt or gap in the heartbeat | log, `session_state`, `risk_events` |
| Log | No warnings or errors that nothing above explains | log files |

- R52. The reason SHALL come from recorded facts and fixed rules, not from guesses. IF no rule explains a finding, THEN the report SHALL say "no cause found" and show the log lines around it.
- R53. A report SHALL be kept, open to a note by Adam, markable as solved, and saved as a text file that can be handed to Claude for investigation.
- R54. A day without findings SHALL give one line, so that silence and success cannot be confused.

## 8. Connections

| From | To | What | Status |
|---|---|---|---|
| `dashboard.py` | `src/dashboard/app.py` | web server on port 8420 | new |
| `src/dashboard/jobs.py` | `research.py` as a process | command line, output lines, exit code | new |
| `research.py strategy-backtest` | `strategy_registry.sqlite`, five `backtest_*` tables | runs, equity, trades, signals | planned, strategy-backtest |
| `research.py describe` | Strategies page, backtest form | name, errors, parameters, fingerprint of the file, as JSON | new |
| `ParquetStore`, `metadata.sqlite` | Data and price pages | bars, periods, gaps | exists |
| Promote and recheck buttons | `research.py promote`, `recheck`, `retire` | run ID, name, level; answer as text and exit code | planned, strategy-backtest, stage 3 |
| `strategy_releases`, `release_checks` in `strategy_registry.sqlite` | Promote, Strategies, all trading pages | release, stages passed, fingerprint, level | planned, same |
| Settings and Promote pages | `config/portfolio_{mode}.yaml` | names of releases, weights, limits | new |
| Portfolio file | `load_and_validate_config()` in `live.py` | becomes `execution.strategies`, `capital.strategy_weights`, `risk` | new, critical |
| `audit.sqlite`: `strategy_signals`, `order_audit`, `portfolio_equity`, `strategy_equity` | trading pages, incidents | | exists on `claude/record-history` |
| `live_state.sqlite`: positions, trades, `strategy_state`, `session_state`, `risk_events` | trading pages, incidents | | exists |
| Currency columns and `currency_exposure` | Risk page | | planned, London ETFs |
| `src/dashboard/live_client.py` | API in `live.py`, port per account | state, pause, resume, stop, flatten, reduce | flatten and reduce exist, the rest is new and critical |
| Kill switch button | `data/KILLSWITCH_{MODE}` | file read by `LockfileTrigger` | reader exists |
| IBKR `ExcessLiquidity`, cash by currency | state API, Risk page | `Decimal` | cash planned with London, margin new |
| `src/notifications/telegram.py` | `LiveContext.notifier`, dashboard process | `send_alert()` | new |

## 9. Design

**Processes.** Three designs were compared.

| | For | Against |
|---|---|---|
| A. Pages inside `live.py` | Least code | Ends with trading, one account only, page load competes with orders |
| **B. One separate dashboard, which reads the databases and sends commands to each account's small API (recommended)** | Independent, any number of accounts, commands stay in the critical code that already handles them | Two processes to start |
| C. A separate dashboard that talks to IBKR itself | No API needed | A second program that can trade, outside the risk gate |

**Files**

```
dashboard.py                      entry point
src/dashboard/
  app.py                          application, security checks, error pages
  position_routes.py              exists: API inside live.py, extended with state, pause, resume, stop
  live_client.py                  calls that API
  store.py                        read-only queries on all databases
  own_db.py                       dashboard.sqlite: jobs, promotions, changes, actions, incidents, references
  jobs.py                         queue and processes
  portfolio_file.py               read, check, write, undo
  actions.py                      one function for every action (R43)
  measures.py                     Sharpe, drawdown, expected range, correlation
  incidents.py                    the checks of section 7
  research_routes.py  trading_routes.py  system_routes.py
  templates/  static/
src/notifications/telegram.py     sending, cooldown, choice of events
```

- **Pages** are HTML from the server with HTMX, as the roadmap decided. Plotly draws research charts, Lightweight Charts prices. All scripts are stored in the project, so pages work offline and load nothing from other sites.
- **Updates** by asking every 5 seconds instead of a permanent connection (SSE, requirement DB-01). With daily strategies nobody notices, and it survives restarts by itself. DB-01 is changed to say so.
- **New dependencies:** `jinja2`, `python-multipart` (uploads), and `httpx` moves from the development to the normal ones.
- **Imports:** `src/dashboard` may not import `src/backtest`, as today. A new rule forbids it `src/gateway` and `src/execution` as well, except for the types that `position_routes.py` uses.
- **Stopping work:** the process is ended. A backtest saves its result in one step at the end, so nothing half-written remains.
- **Starting trading:** `live.py --config config/config_paper.yaml` as a process of its own. The dashboard recognises it later by its API and heartbeat, not by its process number alone.

**Portfolio file**

```yaml
# Written by the dashboard. Changes by hand are checked at the next start.
strategies:
  trend_ko:                               # name of a release
    weight: 0.10                          # everything else about it is in its release
risk: {daily_loss_limit_usd: 2000}
```

It is merged into `SystemConfig` at load, so the code behind it keeps reading `execution.*`, `capital.*` and `risk.*`.

**`dashboard.sqlite`:** `jobs`, `promotions`, `config_changes`, `actions`, `incidents`, `reference_runs`. Nothing that trades reads it.

**Clean-up (6.2e):** orders, fills, signals, equity, risk events, promotions and incidents are kept for good. Old logs, stopped jobs and database backups follow a set age. Runs behind a promotion or a reference are never removed.

## 10. Safety

- The dashboard has no way to send an order. Close and reduce go through the API into `PositionCommandHandler` and the risk gate, as today.
- The rule that only tested strategies trade is enforced by `live.py`, not by the dashboard. A fault in the dashboard or a file edited by hand cannot get around it.
- Everything that `live.py` must do differently is built and tested before a page uses it.
- Amounts are read and shown as stored. Settings are read as `Decimal` and checked by `SystemConfig`.
- Live mode stays off in two places until Adam changes the config by hand (R23, R33). During the paper phase Claude never sets either.

## 11. Tests

- **Unit:** every check of section 7 with a prepared database; measures against figures worked out by hand; portfolio file with bad, doubled and foreign entries; each security rule, including a request from another site.
- **End to end with the simulated broker:** through `dashboard.py` in a real browser (Playwright): backtest, promote, start paper, run a morning, see signal, order and fill, pause, change a weight, restart, kill switch.
- **Cannot be bypassed:** a run with a missing stage, and a portfolio file with an unknown release or with parameters written in by hand. `live.py` itself must refuse each. The strategy-backtest plan tests the rest.
- **Two accounts:** two trading processes with two simulated brokers at once. One kill switch must not touch the other. A paper config connected to a live account must stop.
- **Windows:** starting, stopping and finding processes again, and log rotation at midnight, run on Adam's PC, because they behave differently there.
- **Paper TWS** (`requires_tws`): start from the dashboard, one share in and out, pause, stop, kill switch.
- **Speed:** a page with 20 strategies and three years of history in under a second.

## 12. Tasks

**Stage 0: ground work**

- [ ] 1. `[opus]` Account check, own files per account, own logs, locked price files. R34 to R37
- [ ] 2. `[sonnet]` Tests stop writing into the real `research/` and `logs/` folders (backlog), so that pages show no invented results

**Stage 1: research** (after the strategy backtest, stage 1)

- [ ] 3. `[sonnet]` `dashboard.py`, application, layout, own database, security of the pages. R1 to R6, R39, R40, R43
- [ ] 4. `[sonnet]` Jobs: queue, progress, stop, recovery. R7, R8
- [ ] 5. `[sonnet]` `research.py describe`, Strategies and Data pages. R9, R14
- [ ] 6. `[sonnet]` New backtest and Result pages. R10, R11
- [ ] 7. `[sonnet]` Compare and reference runs. R12
- [ ] 8. `[sonnet]` Robustness pages. R13
- [ ] 9. `[opus]` End to end in a browser, review. **Adam can research and test from here on**

**Stage 2: promotion to paper** (after the strategy backtest, stage 3)

- [ ] 10. `[opus]` Portfolio file and its merge into the config. R30, R55
- [ ] 11. `[opus]` API of `live.py`: token, state, pause, resume, stop. R28, R29, R41
- [ ] 12. `[opus]` Promote page, recheck, start and stop of paper trading, kill switch button. R15 to R27, R33
- [ ] 13. `[opus]` Telegram in `live.py` and the 11 calls. R44, R47
- [ ] 14. `[sonnet]` Summaries and the alert for a dead process. R45, R46
- [ ] 15. `[opus]` End to end, then paper TWS. **A strategy goes from research to paper trading**

**Stage 3: trading pages**

- [ ] 16. `[sonnet]` Measures, Overview, Strategies and Strategy pages. R48, R49
- [ ] 17. `[sonnet]` Signals and orders, with log lines. R36
- [ ] 18. `[opus]` Margin and cash from IBKR in the state API
- [ ] 19. `[sonnet]` Risk and capital page
- [ ] 20. `[sonnet]` Nightly backtest, live against expectation, correlation. R50, R51
- [ ] 21. `[sonnet]` Incident reports. R52 to R54
- [ ] 22. `[opus]` Settings: weights, limits, apply now, undo. R31, R32
- [ ] 23. `[sonnet]` Logs, database viewer, clean-up
- [ ] 24. `[opus]` End to end, review, rules, roadmap and requirements updated

**Stage 4: paper and live together**

- [ ] 25. `[opus]` Two accounts at once, promotion from paper to live, both switched off by default. R23, R33, R38
- [ ] 26. `[opus]` End to end with two simulated brokers, full review. Adam decides about live himself

## 13. Choices for Adam

| # | Choice | Recommendation |
|---|---|---|
| A | Regression test | Reference runs (R12): mark good runs once, and one button repeats them all and lists every difference |
| B | How do changed weights and limits take effect? | Saved at once, active after a restart of about a minute, which "Apply now" does. Changing them while Atlas trades needs much new critical code and gains nothing for daily strategies |
| C | Where does Telegram come? | In stage 2, together with the first unattended paper trading |
| D | Extra charts | Both: live against expectation, and how alike the strategies are |

Asked separately by the coordinator: strategies as code for now (assumed yes), the account's base currency (USD assumed, as in the London plan), weights and limits editable (assumed yes), and which research stages are required.

## 14. Risks

- **The rule for releases is strict.** After a correction to shared code, no release opens positions until it is checked again. R18 warns beforehand, and one button repeats the tests.
- **The fingerprint does not cover all of Atlas.** A change to order handling in `live.py` can change trading as well. Reference runs (R12) and the nightly comparison (R50) are there to show it. Before live trading, a separate copy of Atlas for trading should be considered, so that work on the code cannot reach the live account.
- **Prices can differ between backtest and live** if IBKR corrects a bar later. R50 will report some differences that are not faults.
- **The PC is a single point of failure.** If it is off, stops and targets stay at IBKR, but nothing else runs and no alert is sent.
- **This is a large feature.** Each stage is usable by itself and can be merged and used before the next one starts.
