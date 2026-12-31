# Dashboard

Status: **approved by Adam on 30 December 2026**, with one change that is worked in: a strategy that starts to differ from its backtest leads to a prompt, and Adam decides. Acting by itself is a setting for each strategy (R73, R103). No dashboard code is written yet.
Written against `764e866` on `claude/record-history` (the live repair plus saved signals and daily equity). Parts marked `[opus]` are critical: Opus plans, implements and reviews them.

## 1. Goal and scope

One application on Adam's PC from which to build a strategy from components, research it, promote exactly what was tested to paper trading, and watch and control everything that trades. It is a program of its own: it stays open when trading is stopped, and trading goes on when it is closed.

**Build order:** research first, because Adam uses it to test the whole platform by hand. Then promotion and paper trading, then the trading pages, then live next to paper.

**In scope:** everything that `research.py` and `live.py` can do; the kill switch; Telegram alerts; roadmap items 6.1, 6.2 and 6.2a to 6.2e, and the upload page of 9.8.

**Out of scope:**

- Placing orders for a contract by hand. Adam does that in TWS.
- Approving orders. They go out automatically.
- Use from a phone. Section 8 keeps the way open.
- Running on a rented server (VPS), where Adam wants live trading to run in the long run. Nothing is built for it now, and nothing may stand in its way (R82).
- Alerts from outside the PC and backups on a second machine, deferred by Adam. In `docs/backlog.md`.
- Dividends and delisted shares, deferred by Adam until there are better data feeds.
- A direct price feed of another provider for live trading, deferred by Adam. Imported data is for research (R90).
- Building components in the application. What the builder cannot express is added to Atlas as a new component (R61).
- AI-generated strategies and their review queue (roadmap 7.1).
- Intraday strategies, futures and options. Pages must not assume daily bars, one currency or a fixed number of strategies, so these can follow.

## 2. What the code allows today

| # | Finding | Consequence |
|---|---|---|
| D1 | The only web server runs inside `live.py` (`live.py:442`) and ends with it | The dashboard becomes a separate process |
| D2 | That server has no protection against other websites. A page open in Adam's browser could send it a "flatten" request | A secret token before any new command is added (R41) |
| D3 | **Nothing in Atlas checks which account it is connected to.** A paper config with the live port would trade real money. Only the tests have such a check | Fixed on `claude/account-check`, merged with the live repair (R35) |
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
| D14 | Two rule formats exist, in the ad-hoc builder and in the portfolio simulator. They differ, and neither can compare a price with an indicator, use the price of some days ago, or be traded live as it was tested | One format, read by one strategy class (section 6) |
| D15 | Adam's account is in GBP. IBKR reports its total value in GBP, and `gateway.py:730` passes on USD only. The broker's figure saved with the daily equity may therefore stay empty | Read the account's own currency (R67) |
| D16 | **The old automatic cycle does not work from start to end.** `research.py pipeline` needs prices in Zipline's own format, which no command creates, and `exchange_calendars` and Zipline are not among the project's dependencies. In a trial run every candidate ended in an error | A new cycle on the backtest that follows the live rules (R85, R86) |
| D17 | **Its steps do not hand over what they found.** The winner's numbers are not saved for the other commands (`pipeline.py:1321`). A strategy is stored under its class name (`SMACrossover`), and walk-forward, stress test, Monte Carlo, correlation and evaluation refuse that name. `trade-analysis` calls the engine with arguments it does not have | One candidate with a fingerprint goes through all steps (R84) |
| D18 | The old winner is chosen by its result over the whole period, the unseen 30% included, so that part no longer proves anything. Walk-forward starts each test window without earlier bars, so slow averages have no value at first and trades are missing | Choice on the first 70% only (R70), and windows that begin with enough earlier bars (R86) |
| D19 | The import command damages some files without stopping. In a trial, half the bars of a file with an `Adj Close` column were dropped, because only the close was adjusted. A file with two symbols was mixed into one. All providers share one price file per symbol | Import by provider with checks (R88 to R90) |
| D20 | At every start, before any strategy runs, Atlas compares its orders and positions with IBKR (`live.py:330`), and orders again after each reconnection. If positions differ, it takes over IBKR's figures (`reconciliation_policy`, default `auto_adopt`) and the affected strategies go on trading | Take over and pause (R91) |
| D21 | Paper and live use the same code for ledger, orders and logs, but one `config.yaml` names one set of files. Four tables exist in the code and are never filled in a normal run: `rebalance_cycles`, `drift_evaluations`, `signal_rankings` and `signal_audit` | R34, R92 |
| D22 | A download signs in to IBKR with the same client ID as `live.py` (`research_client.py:246`), which IBKR refuses, so nothing can be downloaded while Atlas trades. After a crash, a download clears the mark that shows the crash (`market_hours.py:245`) without comparing any position, and the next start reports a clean stop | Own client ID, and trading databases are only read (R14) |
| D23 | A strategy that Atlas stops after errors is taken out completely, so its closing rule no longer runs. After the third time it can never be started again (`state.py:81`) | R65, R97 |
| D24 | If several strategies hold a symbol and its quantity differs at a start, only the first of them is corrected. A position that no strategy knows goes to a strategy called `orphan`, with an entry price of 0 | R91 |
| D25 | `TheoreticalPerformanceMonitor` compares fills with the order's price limit, 2% away from the last close, so its figures would be wrong | Not connected. Slippage comes from the nightly comparison (R50, R94) |
| D26 | The import reads `01/02/2024` as 2 January, the American way, without a word | R89 |

## 3. Prerequisites

| Order | Work | Where it is planned |
|---|---|---|
| 1 | Paper test of 30 December, then merge of the live repair and of `claude/record-history` | the live repair |
| 2 | Backtest that runs a strategy as it trades live, stages 1 and 2: the backtest, parameters, sizes as a share of capital, closing rules | `docs/specs/strategy-backtest/spec.md` |
| 3 | The same plan, stage 3: releases, the only form in which a strategy can trade | same. Needed for promotion, not for the research pages |
| 4 | London ETFs and currencies | `docs/specs/london-etfs/spec.md`. Needed before stage 2, so that limits are set in GBP from the first strategy that trades, and for the USD switch |
| 5 | One fund per index (R78) and checks on daily bars (R79) | Live path, critical. London plan R28 and R29, strategy-backtest plan R40 and R41. Needed before stage 2 |
| 6 | Bars of another symbol for a strategy (R83), and the provider of the prices in a run (R88) | This plan, tasks 4 and 8, agreed with the strategy-backtest thread, because both reach into its backtest and release |

Tasks 1 and 2 of this plan need only step 1. Task 4 can be built beside step 2.

## 4. Pages

A bar on top of every page shows each account with a coloured PAPER or LIVE label, its state (running, stopped, halted, no connection to IBKR, not responding), today's P&L, the time of the next run, and its kill switch button. Next to them is the switch between GBP and USD.

**Research**

| Page | What it shows and does |
|---|---|
| Strategies | Every strategy: description, versions, last test, its step on the path of section 7, and where it trades. Changed since its last test is marked |
| Builder | Section 6 |
| Data | Symbols with their provider, period, gaps and age. Download from IBKR, update, import files of other providers, compare two providers, view the price chart |
| New backtest | Strategy, symbols, dates, its numbers, several strategies with weights. All assumptions are visible and editable: costs, slippage, starting equity |
| Runs | Running and finished work with progress, output and a stop button |
| Result | Key figures, equity curve, drawdown, monthly returns, trades on the price chart, best and worst point of each trade (R95), and every signal with what became of it |
| Compare | Two or more runs side by side: settings, figures, curves, trades that differ |
| Steps | Run one step, several in a row, or the full cycle (R85, R86), with the result of each step before the next one starts |
| Robustness | Results of the ranges with their heat map, walk-forward, stress periods, Monte Carlo, correlation, doubled costs |
| Promote | The stages a run has passed, what is missing, name, weight, account, and what the release would replace |

**Trading**, for each account

| Page | What it shows and does |
|---|---|
| Overview | Section 5 |
| Strategies | State, release with its date and fingerprint, weight, position, exposure, P&L, running Sharpe and drawdown. Pause, resume, remove, flatten |
| Strategy | One strategy: its curve against its backtest, positions with stop and target, trades on the price chart, signals, incidents |
| Signals and orders | Each signal, the order that came of it, the fill, or the reason why not. Filter by day, strategy, symbol, outcome. Each row opens its log lines |
| Risk and capital | Distance to every limit, cash and margin, exposure by strategy, symbol and currency |
| Incidents | Reports of section 9, alerts and risk events |
| Settings | Weights, limits, schedule, alerts. Every change with date, old and new value, and undo |

**System:** logs with search, a read-only database viewer, database sizes, last backup, clean-up, and the state of every process.

## 5. Overview and charts

Read from top to bottom, the first screen answers: is it running, how much did I make or lose, did it do what the strategies wanted, and where is my money.

1. **Figures:** equity, today's P&L, drawdown from the peak, running Sharpe, share of capital in use, and distance to the daily loss limit and to the kill switch.
2. **Today's signals:** strategies run, signals that wanted a change, orders sent, orders filled. Each step that lost some opens the list with the reasons.
3. **Equity curves:** the portfolio is always at full strength. Strategies that hold a position are lit, the others are faded. Hover or click lights any of them. Curves show return since each strategy's start, with a switch to P&L in money.
4. **Use of capital:** by strategy, the share allocated, the share in use, and cash.
5. **Positions** with stop, target and P&L.
6. **Open incidents and alerts.**

With 20 strategies there are not 20 colours that can be told apart. Lit strategies carry their name at the end of the line, each keeps its colour for good, and from the ninth on they share a neutral colour.

**Extra charts** (agreed by Adam)

- **Live against expectation**, for each strategy: the real curve inside the range that its backtest makes likely (5% to 95%). It answers whether a losing strategy is unlucky or no longer works. This is the comparison Adam asked for with a yardstick added.
- **Do the strategies differ?** A grid of the correlation between all strategies, and of the overlap of their drawdowns. Fifteen strategies that lose on the same days are one large bet. R96 says how it is measured.

Also worth a place: exposure and cash over time, the slippage between the price a signal assumed and the fill, and the time since the last peak.

## 6. Strategy builder

Adam builds strategies by putting components together, not by writing code, because that is how the application will be used later. The builder reads like a sentence and always shows the strategy in plain English:

> **Buy KO** when **all** of these are true: close is above SMA(200), and RSI(2) is below 10.
> **Size:** risk 0.5% of its capital. **Entry:** at the open, at most 2% above the last close.
> **Stop-loss:** 2 x ATR(14) below the entry. **Target:** 3 x the risk. **Close** when RSI(2) is above 60, or after 10 days.

**First set of components**

| Part | Choices |
|---|---|
| Kind | One symbol with entry, stop-loss and target, or a ranked list of symbols with regular rebalancing |
| Values | Open, high, low, close, volume; SMA, EMA, RSI, MACD, Bollinger Bands, ATR, ADX, stochastic, VWAP, OBV; highest and lowest of N days; change over N days; any of these N days ago; a number; plus, minus and times |
| Conditions | Above, below, between, crosses above, crosses below, rising or falling for N days, day of the week or month |
| Other symbol | Every value and condition above can use another stock or fund, such as "only when the close of CSPX is above its SMA(200)", also in a closing rule. That symbol is only read, never traded |
| Groups | All of, any of, not. Groups can contain groups |
| Direction | Long, short, or both with separate rules |
| Entry | At the open; limit at a calculated price; breakout above or below a calculated price (with the buy-stop work) |
| Size | Share of capital; loss at the stop as a share of capital; fixed number of shares |
| Stop-loss | Percent, ATR, fixed distance, or a calculated price |
| Target | The same, or a multiple of the risk. Single-symbol strategies need both a stop-loss and a target, as Atlas requires |
| Closing rule | Any condition, or after N days |
| Ranked list | Symbols, filter, rank by any value, hold the best N, equal or inverse-volatility weights, daily, weekly or monthly |

**Not in the first set:** trailing stops and closing a part of a position, which need changes in the live path as well, and indices such as VIX, for which IBKR may ask a data subscription. They are the first candidates for R61.

- R56. Adam SHALL be able to build, copy, change, name and delete a strategy without writing code or editing a file. Templates: moving-average cross, RSI pullback, breakout, momentum ranking.
- R57. The form SHALL offer only combinations that can trade. IF something is missing or contradictory, THEN it SHALL say what, next to the field.
- R58. Before a backtest, a preview SHALL show on the price chart where the entry and closing rules were true, and how often.
- R59. Saving SHALL create a new version and keep the old ones, with their differences and a note. A run or release keeps its own full copy.
- R60. A built strategy SHALL be read by one strategy class that the backtest and `live.py` both use. No code is generated. Two definitions that are equal SHALL give equal trades.
- R61. **Missing something:** a button SHALL save what Adam wanted to express, with the strategy it was for. A new component is developed in Atlas with its tests, and then appears in the form by itself.
- R62. Every component SHALL use closed bars only, give the same output for the same input, and count the days it needs before its first value, so that the start of a backtest is right.
- R63. IF a value is not available on a day, THEN a condition that uses it SHALL be false, also inside "not", and the position SHALL stay as it is.
- R83. **Another symbol:** a condition SHALL use only bars of that symbol whose session had closed when the strategy decides. The closing times of both markets decide this, not the dates: a London strategy that decides at 07:15 may use yesterday's New York close, and in a backtest it SHALL get the same bar. After a holiday the last closed bar counts, for at most 5 days. IF there is none, THEN R63 applies. The bars pass the same checks (R79), and a finding skips the day. Live and backtest hand them to the strategy in the same way, and the other symbols are part of the fingerprint.
- R64. Any number in a strategy can be marked to be tried over a range. The tries, and walk-forward, SHALL run on the backtest that follows the live rules, on several processor cores. The page SHALL show the number of combinations and the expected time before starting, and beside the result how many were tried, because the best of many looks better than it is.
- R76. **Overfitting flag:** a search SHALL compare the best setting with its neighbours, one step away in each range. The flag is raised IF the neighbours reach on average less than 60% of the best Sharpe, or one of them loses money. The search SHALL propose the setting whose neighbourhood is best on average, not the single best one, and walk-forward SHALL choose in the same way. IF the best lies at the edge of a range, THEN the page SHALL suggest a wider one. A range needs at least three values. A flagged setting SHALL NOT be promoted. The page SHALL show the surface as a heat map with the flagged area.

## 7. From idea to live

The Kiro documents describe this path in three places: the backtesting pipeline (`docs/requirements.md` section 5), the research pipeline (`docs/specs/research-pipeline-orchestrator/`), and the states of a strategy (`contracts.md`, section 13). They define the steps up to the operator's decision and the states of a trading strategy. None says how long paper trading lasts or what must be true before live trading. This is the same path with that gap filled, Adam's decisions, and the recommendations that Adam accepted (`recommendations.md`, with the evidence). Every strategy shows where it stands on it.

```mermaid
flowchart TD
    A["1. Build<br/>idea in one sentence, components, preview"] --> B["2. Backtest on the live rules<br/>first 70% of the period to develop,<br/>last 30% kept aside"]
    B --> C{"Ranges of<br/>numbers tried?"}
    C -- "yes" --> D["3. Search and walk-forward<br/>neighbours of the chosen numbers<br/>must work as well"]
    C -- "no" --> E
    D -- "passed" --> E["4. Check on unseen data<br/>95% confidence in a real edge,<br/>stricter with each version tried,<br/>last 30% must make money"]
    E -- "passed" --> F["5. Robustness, for information<br/>stress periods, doubled costs, Monte Carlo,<br/>likeness to other strategies"]
    F --> G["6. Promote to paper<br/>exactly the tested candidate, weight set"]
    G --> H["7. Paper trading, at least 30 trading days<br/>as many trades as its backtest makes<br/>in 3 months (daily) or 6 months (weekly)"]
    H -- "passed" --> I["8. Promote to live<br/>same release, confirmed by Adam,<br/>small size until enough trades match"]
    I --> J["9. Drift check, on paper and live<br/>prompts Adam to look when a strategy<br/>differs from its backtest,<br/>or acts by itself if set so"]
    D -- "failed" --> X["Set aside with its results"]
    E -- "failed" --> X
    H -- "failed" --> X
    J -- "stopped by Adam" --> X
    X -- "changed: new version, starts again" --> A
```

| Step | Pass criteria | From |
|---|---|---|
| 2. Backtest | Finished on the live rules, with at least one trade | Adam, strategy-backtest plan |
| 3. Search | Walk-forward is required if numbers were tried over ranges. Search and walk-forward use the first 70% only. No overfitting flag (R76) | Adam |
| 4. Unseen data | The confidence score of R77 reaches 95%, or more after several versions. The last 30% by itself makes money after costs. At least 30 closed trades in the unseen days. Universe strategies also: turnover at most 12 times a year | recommendation 1, accepted by Adam |
| 5. Robustness | Shown, not required. A stress period can be marked as required: then drawdown no worse than 80%, equity never below 30%, at least one trade. Correlation above 0.70 with a trading strategy gives a warning. So do the older marks: walk-forward efficiency below 0.5, Sharpe more than 35% lower than in the first 70%, drawdown more than 1.5 times as large | features 3.4, 3.5b, 3.6, 3.9, 9.3, 9.4 |
| 7. Paper | At least 30 trading days, and the number of complete trades of R93, which follows from the strategy's own backtest. Every trade matches the backtest of the same days (R50), no open incident. Number and result of the trades are inside the range that the backtest makes likely | trades from the backtest: Adam. The rest: recommendation 2 |
| 8. Live | Starts at a share of the full weight until enough live trades match (R81). Both are settings | Adam |
| 9. Drift check | Prompts by R73. Adam decides whether to go on, pause or change the strategy, or sets it to act by itself (R103) | Adam |

**How a strategy moves from one state to the next**

| State here | Kiro's name | Who moves it on | Where it is kept |
|---|---|---|---|
| Draft | discovered, validated | Saving, when the form has no errors | `strategy_registry.sqlite`, written by `research.py define` |
| Tested | backtested, screened | `research.py`, when the run is finished | `strategy_registry.sqlite` |
| Ready | evaluated | `src/backtest/promotion.py`, when steps 2 to 4 have passed | same |
| On paper, live | promoted | Adam, by the Promote button. `research.py promote` checks everything again | `strategy_releases` |
| Active | active | `live.py` at its start, for releases of its account only | `live_state.sqlite` of the account |
| Paused | paused | Adam, the position check, or the drift check if it is set to automatic. Only Adam resumes | same |
| Stopped after errors | isolated, disabled | Atlas, after repeated errors of the strategy. Only Adam starts it again (R97) | same |
| Set aside | discarded | A failed step, or Adam | registry |

Each move is saved with its time, its reason and who caused it. Atlas never promotes by itself, as in the Kiro documents. Today `live.py` passes over the first four states and makes any strategy named in the config active (`state.py:2010`). Releases end that.

**What the older charts say differently, and what this plan does**

- They go from the backtest straight to live trading. Paper trading is now a required step between.
- They use the sweep engine and Zipline. Neither follows the live rules, so both steps move to the backtest that does.
- Their three pass marks rejected most good strategies in a simulation, because they compare with the best result of a search, which luck has inflated. One score replaces them (R77), and they stay visible as warnings.
- They choose the best of the top five candidates by a result that includes the unseen part (D18). Here the choice is made on the first 70%, and one candidate goes to the check.
- They do not contain walk-forward, which was built later. It is now required after a search over ranges.
- The research pipeline puts stress tests before the portfolio backtest and can drop a candidate there. Here they come after, because they run on the same engine and save nothing by coming first.
- The drift watch exists as code but was never connected. It almost never notices a strategy that stopped working, and its "close" step empties the books without sending an order. It is written anew (R73, task 19a).

**Does this match professional practice?** Compared with the backtesting protocol of [Arnott, Harvey and Markowitz](https://people.duke.edu/~charvey/Research/Published_Papers/P138_A_backtesting_protocol.pdf), as summarised [here](https://alphaarchitect.com/2018/12/protocol-to-prevent-quants-gone-wild), yes:

| Their point | Here |
|---|---|
| A reason before the test | The idea in one sentence, asked for before the first backtest (R87). This was missing |
| Count everything that was tried | R70, R71, R77 |
| Sound data | R79, R88 to R90. Delisted shares stay open (section 16) |
| Judge on data not used before; live results are the only real test | The last 30%, then paper, then a small live size |
| Do not adjust a strategy to its live results | A change is a new version and starts again |
| Keep it simple | R87 shows how many conditions and numbers a strategy has |

Only four things can stop a strategy before paper: no finished backtest, the overfitting flag, the score, and a loss in the last 30%. Everything else informs. More marks would mostly reject good strategies, as the simulation of the older three showed.

- R84. **One candidate through all steps.** A candidate is the strategy's version with its exact numbers, symbols, costs, schedule and trading settings, and has a fingerprint. Each step SHALL save the fingerprint it tested, with the provider and period of the prices beside it, and take its input from the saved result of the step before, never from typed-in values. The search hands on the numbers it chose, and steps 4 and 5 test exactly those. Only a stress test may change something, such as doubled costs, and its result is marked with that. `research.py promote` SHALL refuse IF any required step was run on another fingerprint. The release then holds the same candidate, and `live.py` checks it again at each start. Numbers are not fitted again on the full period before trading, because that would be a candidate nobody has tested.
- R85. **Single steps.** Backtest, search, walk-forward, check on unseen data, stress periods, doubled costs, Monte Carlo and correlation SHALL each be a command and a button of their own. A step can start from any saved candidate or run, and more can be added one after the other. IF a required earlier step is missing, THEN a step still runs, and the strategy's page shows what is missing before promotion. The check on unseen data asks for confirmation, because it uses up the unseen part.
- R86. **Full cycle.** `research.py cycle` and one button SHALL run steps 2 to 5 in order with the same code as the single steps, so both ways give the same results. It stops at the first failed requirement, keeps what is finished, and can go on from there. An option stops it after each step to look at the result. It never promotes. Every part of a period that is tested alone SHALL be given the earlier bars that its averages need.
- R96. **How the steps measure:**
  - **Walk-forward:** five test windows in the first 70% by default, each after a tuning period three times as long that moves along with it, as in the simulation behind the score. Number, length and a fixed start are settings. The page SHALL show the numbers chosen in each window, because numbers that jump from window to window are a sign of luck.
  - **Monte Carlo:** draws blocks of daily returns, as R51 and R73 do, and shows how likely falls of 10, 20 and 30% are.
  - **Stress periods:** IF prices for a part of the period are missing, THEN the step SHALL say so and not test a shorter one in silence.
  - **Correlation:** daily returns of days unseen by both strategies, at least 20 shared days, else "not enough days". For exchanges that close at different times it uses weekly returns. Above 0.70 the page SHALL name the strategy with the better score of the two.
- R95. **Best and worst point of each trade:** the result page SHALL show how far each trade went for and against the position before it closed, for winners and losers. This shows whether a stop is too tight or a target too far. While a strategy is being developed it uses the first 70% only (R70), and a stop or target changed because of it is a new version.
- R87. Before the first backtest, the page SHALL ask for the idea in one sentence: why it should make money. It is kept with every version and shown on the Promote page, beside the number of conditions and adjustable numbers. The result page SHALL also show the result with doubled costs.
- R69. Each strategy SHALL show its step, the criteria with the values reached, and what is missing. The criteria are read from the config. A change of them SHALL be recorded and SHALL NOT alter releases that exist.
- R70. The last 30% SHALL be hidden while a strategy is being developed: result pages show the first 70%, until Adam asks for the check of step 4. The page SHALL show how many versions of the strategy have been tested, because each of them makes the check stricter (R77).
- R71. Whether ranges were tried SHALL come from the saved runs, not from an answer by the user. A version with numbers taken from a search needs walk-forward also if they were typed in by hand and the search was run for that strategy before.
- R77. **Confidence score:** the probability that the Sharpe ratio after costs is really above 0, from the daily returns of all unseen days together: the test windows of walk-forward and the last 30%. Skew and large single days SHALL lower it (probabilistic Sharpe ratio). A strategy without ranges uses the same windows. The mark is 95%, and with N versions tested on the period it is 100% minus 5% divided by N, so 99.5% after ten. Every version with a finished backtest counts, and a copy takes the count with it. In a simulation, choosing the best of ten versions raised the share of worthless strategies that pass from 5% to 17%, and this brings it down to 2%, while 88% of those with a true Sharpe of 1 still pass (10 years). With fewer than 30 closed trades in the unseen days the result SHALL be "not enough evidence", with the advice to use a longer period or more symbols.
- R80. **Comparison:** every result SHALL stand beside holding the same fund, or for a list of symbols holding all of them equally, over the same days, and beside cash at an interest rate from the config: return, Sharpe, largest drawdown. Always shown, also on the Promote page. A result below holding the fund gets a clear warning.
- R72. The step from paper to live SHALL be refused by the command itself, not only by the page, while a criterion of step 7 is missing. The page SHALL show how long the trades will probably take, from the backtest, because a strategy with rare signals can need far more than 30 days (R93).
- R73. **Drift check:** after each close, `live.py` SHALL compare every trading release, on paper and live, with its backtest. IF Atlas was off at a close, THEN the next start SHALL catch up before any strategy runs. The indicator has three levels:
  - **As expected.**
  - **Have a look:** the fall from the highest point of the last 252 sessions is one that only 20 of 100 working strategies reach in a year, or one of the signs of R94 is there.
  - **Have a look soon:** a fall that only 1 of 100 working strategies reaches in a year.

  Both limits are settings. The falls that are likely come from the daily returns of the strategy's unseen days, drawn again at random in blocks. They are worked out at promotion and stored with the release. The check counts open positions at the last close, and measures as if every position had its full size, so that a smaller size does not hide a fall. The Promote and Strategy pages SHALL show both limits in GBP.
- R103. **What follows is a setting for each strategy** (Adam), chosen at promotion and kept in the portfolio file:
  - **Alert only (default):** Atlas prompts Adam (R101) and changes nothing.
  - **Automatic:** Atlas prompts Adam as well, and acts. At the first limit, new positions get half their size, rounded down, until half of the fall is made up. If that leaves nothing to buy, the strategy opens nothing, and the prompt says so. At the second limit, or at a smaller loss that Adam sets, the strategy is paused: no new positions, while stop-loss, target and closing rule go on. Only Adam resumes, and the measuring starts again from that day.

  Only a fall makes Atlas act. The signs of R94 only prompt. Neither version closes a position. Each halving, its end, and each pause are stored with their time, because R50 needs them. The setting counts as a risk limit, so it can be changed only while the strategy is paused (R31). Changing to "alert only" ends a halving.
- R94. **Other signs** that lead to "have a look": the number of trades of the last three months is outside the range of the backtest, which shows a change in the signals long before the result does; the last 20 fills or more cost more slippage than the backtest assumes, by more than chance explains (95%), which means that its result is too good; and, once a quarter, the score of R77 with all days since promotion added is below 80%.
- R101. **The prompt:** WHEN a strategy reaches a higher level, Telegram SHALL send one message with the reason, and the Overview SHALL show the strategy until Adam answers. The answers are: keep trading, with a note; pause; or copy into a new version to change it, which starts again at step 1. "Keep trading" silences the same level until the strategy has been back to "as expected" or reaches the next one. Every prompt and answer is kept with the strategy, and so is what Atlas did by itself.
- R102. **Drift page** for each strategy: the real curve inside the likely range of its backtest (R51), and side by side its backtest, its whole time in trading, and its last 60 sessions: return, Sharpe, largest fall, number of trades, share of winners, average winner and loser, slippage. Values outside the likely range are marked. With too few days or trades it says so.
- R93. **Paper trades needed:** the number that the strategy's backtest makes on average in 3 months, or in 6 months if it decides weekly or less often, but at least 3 and at most 30. For a list of symbols, rebalances with orders count instead of trades. The page SHALL show the number and the likely time before promotion. The periods and bounds are settings. For typical strategies this gives the numbers Adam named before:

  | Decides | Trades a year in the backtest | Paper trades needed | About |
  |---|---|---|---|
  | daily | 12 | 3 | 3 months |
  | daily | 40 | 10 | 3 months |
  | daily | 80 | 20 | 3 months |
  | weekly | 6 | 3 | 6 months |
  | weekly | 25 | 13 | 6 months |

  IF the result of these trades is below what 95 of 100 random draws from the backtest's trades reach, THEN the strategy stays on paper until twice the number is complete, and is set aside if it is still below. Paper trading proves that a strategy trades as tested and finds large differences. It cannot prove the edge: that would take about 150 trades for a typical strategy (`recommendations.md`).
- R74. A strategy that fails or is retired SHALL be kept with all its results and the reason, and can be copied into a new version.
- R81. **Size at the start of live trading:** `live_start_share` (default 0.25 of the weight) and `live_matching_trades` (default 10) SHALL be settings per account, and can be changed for a strategy when it is promoted. IF that many live trades are complete and match the backtest, THEN the page SHALL offer the full weight. Adam confirms, and it is applied like any change of weight (R31). A difference without an explanation stops the count until it is solved.

## 8. Requirements

**The application**

- R1. `dashboard.py` SHALL start the dashboard on `127.0.0.1` without a connection to IBKR, and work when no trading process runs.
- R2. Closing or crashing the dashboard SHALL NOT affect a trading process or stop a running backtest. After its restart it SHALL find both again.
- R3. The dashboard SHALL open the trading and research databases read-only. All it writes itself is its own `data/dashboard.sqlite`, the portfolio files (R30) and the kill switch file. Releases are written by `research.py promote`, built strategies by `research.py define`.
- R4. IF a trading process does not answer, THEN its pages SHALL show the last stored state, its age, and "not responding". They SHALL never show old figures as current.
- R5. Pages SHALL show times in Adam's time zone, with the exchange's time on hover, and amounts with their currency.
- R6. The number of strategies, symbols and accounts SHALL NOT be limited by the layout. Tables page and filter on the server.

**Research**

- R7. All research work SHALL run as separate `research.py` processes, one at a time by default, with the rest queued. A page SHALL show progress and output, and be able to stop it.
- R8. IF the process ends without a result, or the PC restarts, THEN the work SHALL be shown as failed with its last lines, never as running.
- R9. An error in a strategy or component SHALL be shown on its page and not affect the dashboard. The dashboard SHALL NOT compute signals itself. `research.py` does.
- R10. The backtest form SHALL refuse invalid entries before starting, and show data that is missing with a button to download it.
- R11. A result page SHALL show everything needed to repeat the run: the strategy as it was, its numbers, data period, costs, and Atlas version. "Run again" fills the form with it.
- R12. **Reference runs:** Adam can mark a run as a reference. "Check references" SHALL repeat all of them and list every difference in trades and figures. As a backtest gives the same result each time, any difference comes from a change in code or data. This is the regression test Adam asked for.
- R13. Results of the older engines SHALL carry a note that they do not follow the live rules.
- R88. **Data of other providers:** files SHALL be imported on the Data page and by `research.py ingest`: CSV, Excel and Parquet, with ready-made settings for Databento and a form to assign the columns of any other provider. Every price series is stored with its provider and never mixed with another one. Before it is saved, the page SHALL show what was understood: symbol, currency, time zone, first and last bar, and the chart.
- R89. An import SHALL stop, not guess, IF the file holds several symbols and none was chosen, the prices are in another unit (Databento's raw files count in billionths), or bars would be dropped. An adjusted close adjusts open, high and low by the same factor. IF dates can be read as day-first or month-first, THEN Adam chooses. Prices without adjustment for splits, as Databento sends them, are adjusted by splits that Adam enters or a file of splits, and marked if a jump remains (R79). Daily bars SHALL cover the regular session of the exchange: days that a provider cuts at midnight UTC are only accepted if they are the exchange's official daily bars.
- R90. **Trading decides on IBKR's prices** (choice H). Backtests and searches can use any provider. The check on unseen data and the backtest behind a release SHALL use the prices that `live.py` will use, so that the last test sees what trading sees. A test on another symbol, such as SPY for its longer history, informs but does not count for CSPX, which is another candidate. The page SHALL compare both providers over the days they share: differences in price, and signals that would have been different. A direct connection to a provider for live trading can be added behind the same interface, and the provider is then part of the release.
- R14. **Downloads while Atlas trades:** research SHALL have a client ID of its own at IBKR, different from those of all accounts, and SHALL only read the trading databases. Downloads can then run beside trading, but wait from 15 minutes before a scheduled run of any account until its orders are settled, because both share IBKR's limits. This replaces the present check, which refuses downloads in US trading hours while positions are open and can clear the mark of a crash (D22).

**Promotion: only what was tested may trade**

Adam decided on 29 December that a strategy may trade only in exactly the form that was tested, with no way around it. The strategy-backtest plan builds this (its R28 to R36): a **release** is a fixed copy of code, parameters, symbols, schedule and trading settings, with a fingerprint and the backtest it comes from. `live.py` trades releases only and checks the fingerprint itself. The dashboard adds the pages and no second mechanism.

- R15. The promote button SHALL run `research.py promote` for a finished run and show its answer. The page SHALL show which required stages the run has passed and which are missing. Neither the page nor a config file SHALL offer to skip one. Section 7 lists them.
- R16. Before the button is active, the page SHALL show what will trade: the strategy in plain English with all its numbers, symbols, schedule, settings, key figures, the weight, and the difference from the release it replaces.
- R17. The Strategies page SHALL show for each strategy whether its newest version is untested, tested, or the same as a release, so that a change after promotion is visible at once.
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
- R30. The releases to run, their weights, and the limits of an account SHALL be kept in one portfolio file per account, written by the dashboard. The rest of the config stays a hand-written file with its comments. The Settings page SHALL NOT offer a setting that no code reads, such as the limits of `PortfolioRiskPolicy` for ranked lists today. A setting that appears in both SHALL stop the start with a clear message.
- R31. **Weights and limits can be changed only while the strategies they affect are paused** (Adam). The page SHALL name them and offer to pause them. Until they are paused, the fields are locked.

  | Change | Must be paused |
  |---|---|
  | Weight of a strategy | that strategy |
  | Weights of several strategies | each of them |
  | Drift check of a strategy: alert only or automatic, and its loss limit (R103) | that strategy |
  | Largest position or number of shares per strategy (one setting for all) | all strategies of the account |
  | Daily loss limit, kill switch level, concentration, currency limit, starting equity | all strategies of the account |

- R65. A paused strategy opens nothing. Its stop-loss, target and closing rule go on. This does not hold for a strategy that was stopped after errors (R97). A lower weight SHALL NOT sell anything: the page shows if the position is larger than the new weight allows, and that no entry follows until it is smaller.
- R66. A change SHALL be checked by the same rules that `live.py` applies at start, saved with its old value, and applied by one button, which stops and starts trading on that account in about a minute. The strategies stay paused until Adam resumes them. The button SHALL be refused from 15 minutes before a scheduled run until its orders are settled. IF `live.py` starts and finds changed weights or limits for a strategy that was not paused, for example after an edit by hand, THEN it SHALL pause that strategy and send an alert.
- R97. **Stopped after errors:** the closing rule of such a strategy cannot run, because its code failed. Stop-loss and target stay at IBKR. The page and an alert SHALL say so if it holds a position, with the error and a button to close it. Adam can start it again. From the third time on, the page SHALL ask to confirm that the cause is solved, and `live.py` SHALL accept that instead of refusing for good (D23).
- R98. **Removing a strategy** or retiring its release SHALL be refused while it holds a position. The page offers to close it first.
- R32. Loosening a loss limit SHALL show the old and new amount and need a second confirmation. IF today's halt has fired, THEN new limits SHALL NOT lift it.
- R33. Starting an account in live mode from the dashboard SHALL be switched off in the config until Adam enables it by hand.
- R55. IF a changed setting is part of releases, such as the 2% entry limit, THEN the page SHALL say which releases must be checked again before it is saved.

**Risk across strategies, and prices**

- R99. IF capital or a limit is enough for only some of the orders of a morning, THEN the order of the strategies in the portfolio file SHALL decide, the same in a backtest of several strategies. Settings shows that order and can change it. A refused order names the limit and the strategies that used it up.
- R78. **One fund per index.** Instruments that hold the same thing SHALL share a `group` in the instrument settings, such as `SP500` for CSPX, VUAG and VUSA. An account trades one symbol of a group (Adam). Several strategies may trade that one symbol, and together they stay within the concentration limit, which counts the group. IF a promotion or a start would bring a second symbol of a group into an account, THEN it SHALL be refused and name the strategy that already uses the other fund. A position still held in the other fund counts as well. As a second guard, the risk gate SHALL refuse such an entry. Research is free to compare all of them.
- R79. **Checks on daily bars** SHALL run before a strategy sees them, by the same function live and in the backtest: a missing session, high below low or a close outside them, a change of a day above a limit that can be set per symbol (default 25%), and a difference from the stored history that points to a split. After a split the page SHALL offer to download the whole history of the symbol again, because old and new bars are on different scales. Placeholder bars, which Atlas adds for missing ones, count as missing, and the Data page shows their share. Live, the strategy SHALL skip that day, keep its position with stop and target, and send an alert with the reason. In research, the Data page SHALL list the findings, where Adam can mark a real jump as correct. The mark is saved by a `research.py` command in `strategy_registry.sqlite`, so that live trading reads it too. A finding in one symbol of a ranked list makes the whole strategy skip the day, because a ranking without it would be another decision.

**Currency**

- R67. Totals and limits SHALL be in GBP, the currency of Adam's account. Prices are shown in the currency of the listing. Every amount carries its currency.
- R68. A switch in the top bar SHALL show everything in USD instead: totals, P&L, curves, returns and drawdowns. Atlas stores both views of each day (strategy-backtest and London plans), so the page picks one and converts nothing itself: multiplying a GBP total by today's rate would give wrong returns. The switch changes the display only. Limits and sizes stay in GBP and are edited in GBP.
- R75. Atlas SHALL read the account value in GBP from IBKR and compare it with its own figure.

**Paper and live at the same time**

- R34. Each account SHALL have its own config file, state database, audit database, log file, client ID, API port and kill switch file. A dry run, in which Atlas works out orders but sends none, counts as an account of its own with the label DRY RUN. Its fills are invented, so they never count for the paper step, and the comparison of positions with IBKR (R91) does not apply. IF two accounts share one of them, THEN the second SHALL NOT start.
- R82. **Ready for a server:** all new code SHALL run on Windows and Linux. Paths, ports and the address of each trading process come from the config. Pages read databases only through `store.py` and send commands only through `live_client.py`, so that another source can take their place.
- R91. **Every start is checked against IBKR**, also one from the dashboard, after a crash, or to apply a change: orders, fills missed meanwhile, positions, then stops and targets, before any strategy runs. The dashboard has no way to start trading without it, and SHALL show the result of the last check. IF positions differ, THEN Atlas SHALL take over IBKR's figures, pause every strategy with that symbol, and send an alert with both figures (choice J). Today it goes on trading (D20). The checks after a reconnection and every 30 seconds SHALL act in the same way as the one at the start:
  - A difference is shared among the strategies that hold the symbol by the size of their positions.
  - A position that no strategy knows belongs to no strategy. It is shown on its own, counts in the exposure, and can be closed from the page.
  - IBKR reports fills of the last days only. IF the price of a fill or close cannot be found, THEN the trade SHALL be marked "price unknown" and be an open finding until Adam enters the price from the IBKR statement.
- R100. **Connection:** the page SHALL show the connection of each account to IBKR and since when. TWS restarts itself every night. Atlas waits about 10 minutes for that, and at other times 30 seconds, and then stops in an orderly way. The page and the alert SHALL then name the reason, the run that will be missed, and offer to start again.
- R92. **Every database has one writer and a purpose.** For each account: `live_state.sqlite` holds positions, trades, states and risk events, `audit.sqlite` holds signals, orders, daily equity and state changes, and the log folder holds logs and incident files. Research writes `strategy_registry.sqlite`. An end-to-end test for paper and live settings SHALL run a day with a signal, a refusal, a fill, a close and a restart, and prove that each table got its rows in the files of the right account only. Tables that nothing fills are connected or removed: `drift_evaluations` is connected (R73). `signal_audit` is removed, because `strategy_signals` does its work, and `rebalance_cycles` with its monitor, because its figures would be wrong (D25) and R50 compares the prices. `signal_rankings` stays empty until the ranking of entries is used in trading, which is not part of this plan.
- R35. After connecting, `live.py` SHALL compare the account number with the mode, before reconciliation. A paper process connected to a non-paper account, or the reverse, SHALL stop without sending anything. Built on `claude/account-check`, not yet run against TWS.
- R36. Each process SHALL write its own log file. The dashboard merges them for display.
- R37. Updates of a price file SHALL be locked between processes.
- R38. Paper and live figures SHALL never be added together.

IBKR allows both logins at the same time. Live quotes reach the paper login only if both run on the same computer and the subscription is shared ([IBKR](https://www.interactivebrokers.co.uk/support/faq/content/live-paper-accounts-open-different-23298934), [paper data](https://www.interactivebrokers.co.uk/support/faq/content/market-data-considerations-paper-trading-1136176599)). Daily strategies need no live quotes. It means two copies of TWS or IB Gateway on two ports.

**Security, and the way to the phone**

- R39. Dashboard and trading processes SHALL listen on `127.0.0.1` only.
- R40. The dashboard SHALL refuse requests with a foreign `Host` or `Origin`, and every change SHALL need a token from its own page.
- R41. The API of a trading process SHALL need a secret token, created at each start and stored in a file that only local programs can read. The commands `live.py flatten` and `reduce` use it as well.
- R42. No page, log or alert SHALL contain a secret, an error trace, or the full account number. Text from IBKR, imported files and logs SHALL be shown as plain text, never run as part of a page.
- R43. Every action SHALL go through one function that knows who asks, from where, and what is allowed. Phone access later adds a login and an encrypted connection in front of it. Pages SHALL work on a narrow screen from the start.

**Telegram**

- R44. The trading process SHALL send: kill switch, daily loss halt, lost and restored connection, failed start, rejected order, position without stop, missed run, strategy not started or paused. Failure to send SHALL never delay trading.
- R45. After each run a summary SHALL be sent: strategies run, signals, orders, refusals with reasons. After the close: fills, P&L, equity, drawdown.
- R46. The dashboard process SHALL send an alert when a trading process that should run stops answering, because a crashed process cannot report itself. If both are down there is no message, so a missing daily summary is itself a sign. An alert from outside is deferred (Adam).
- R47. The same event SHALL be sent at most once a minute, except the kill switch and fatal errors. Which events are sent can be set on the settings page. Adam creates the bot and puts its token in `.env`.

**Incident reports:** section 9. **Measures**

- R48. Running Sharpe SHALL use daily returns, annualised, over the last 60 sessions and since start. With fewer than 20 sessions the page SHALL say "not enough days". A strategy's return is its P&L on its allocated capital, the portfolio's on its equity.
- R49. Running drawdown SHALL be measured from the highest close so far, for the portfolio and each strategy, and show the kill switch level.
- R50. After each close, the dashboard SHALL run the backtest of every trading release from its promotion date to that day, and compare it with what happened: signals, orders, fills and P&L. A different signal for the same day is an incident, because both ran the same code on what should be the same data. This finds faults. Whether a strategy still works is a question for the drift check (R73) and for Adam. Half size (R103), the smaller size at the start (R81) and changes of weight are taken into account and are not a difference. The paper step (R72) and the start of live trading (R81) use the same comparison. Differences in the fill price within the slippage setting count as matching.
- R51. The expected range (section 5) SHALL come from resampled daily returns of the backtest behind the release, with a fixed random seed, the same ones as the drift check uses.

### Open for AI agents

Adam wants AI agents to research strategies on Atlas later, and to review their promising runs (30 December). The agents are not part of this plan. Two things are, because they would be costly to add afterwards:

- R104. **Everything in research works by command.** Listing the components with their fields and limits, checking and saving a strategy, describing it in plain English, every single step, the full cycle, and reading a result SHALL each be a `research.py` command that takes JSON and answers with JSON. The pages use the same commands or functions and add no rule of their own.
- R105. **Who made it:** every version of a strategy and every run SHALL store who created it, and an optional name for the batch of ideas it belongs to. Without an entry it is Adam's. A copy keeps the origin in its history. Lists can be filtered by it.

What agents need beyond that is in `docs/design-notes.md`, section 25.

## 9. Incident reports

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

## 10. Connections

| From | To | What | Status |
|---|---|---|---|
| `dashboard.py` | `src/dashboard/app.py` | web server on port 8420 | new |
| `src/dashboard/jobs.py` | `research.py` as a process | command line, output lines, exit code | new |
| `research.py strategy-backtest` | `strategy_registry.sqlite`, five `backtest_*` tables | runs, equity, trades, signals | planned, strategy-backtest |
| `research.py components` | Builder form | list of components with their fields, limits and help, as JSON | new |
| Builder | `research.py check`, `preview`, `strategy-backtest` | the definition as a file | new |
| Definition (JSON) | `RuleStrategy`, `RuleUniverseStrategy` in `src/strategy/`, as their parameters | one format for backtest, release and `live.py` | new. Uses parameters, share of capital, position view and `exit_reason()` of the strategy-backtest plan |
| `EvaluationPipeline` (`src/backtest/evaluation.py`) | results of the live-rules backtest | unseen days, number of versions, older marks as warnings | exists, score and input are new |
| `strategy_equity`, `strategy_trades`, incidents of a release | `research.py promote --level live` | days, complete trades, open findings, differences from the backtest | new, critical |
| `DriftMonitor.evaluate` | after each close and at the start in `live.py`, limits from the release, setting from the portfolio file | level and reasons, saved in `drift_evaluations`; Telegram; for "automatic" half size to the size calculation, and pause | exists, not connected, calculation and close step replaced, critical |
| `drift_evaluations` | Overview, Drift page | level, reasons, what Atlas did; Adam's answers in `dashboard.sqlite` | new |
| Other symbols of a definition | `DailyRunner`, universe scheduler, `StrategyBacktester` | closed bars of each symbol, read only | new, critical, live path |
| `research.py cycle` and the single steps | runs in `strategy_registry.sqlite` | candidate fingerprint, step, run it came from, result | new, on the live rules |
| Import (`research.py ingest`) | `ParquetStore`, `metadata.sqlite` | bars with their provider | exists, provider and checks are new |
| `BootReconciler` result | state API, System page, alert | matched, taken over, failed, with both figures | exists, only logged. Pausing is new and critical |
| Client ID for research, in the config | `ResearchClient`, `check_download_safety()` | number different from all accounts; trading databases read-only; times of the next runs | new. The present check is replaced, critical |
| Position check every 30 seconds and after a reconnection | same handling as `BootReconciler` | pause, share by position, positions without a strategy | exists, handled in three ways today, critical |
| Order of strategies in the portfolio file | `DailyRunner`, universe scheduler, backtest of several strategies | list | exists live as the order in the config. Backtest: strategy-backtest thread |
| `research.py optimise`, `walk-forward` | `StrategyBacktester` | definitions with ranges | new, on the live rules |
| `SensitivityAnalyzer` (`src/backtest/sensitivity.py`) | flag and heat map of a search | surface around the best setting | exists. The comparison by grid steps is new, and its Sharpe is about 7.7 times too high today, because it passes hours where minutes are expected |
| Score, flag and paper check | `src/backtest/promotion.py`, the one place that checks all stages | name, value, mark and result of each, stored in the release | planned, strategy-backtest R39. This plan fills in the three |
| `group` of an instrument | promote, start of `live.py`, Gate 6 | text | new, critical, live path |
| Bar checks, `src/core/bar_checks.py` | `DailyRunner`, universe scheduler, `StrategyBacktester`, Data page | list of findings | new, critical, live path |
| `ParquetStore`, `metadata.sqlite` | Data and price pages | bars, periods, gaps | exists |
| Promote and recheck buttons | `research.py promote`, `recheck`, `retire` | run ID, name, level; answer as text and exit code | planned, strategy-backtest, stage 3 |
| `strategy_releases`, `release_checks` in `strategy_registry.sqlite` | Promote, Strategies, all trading pages | release, stages passed, fingerprint, level | planned, same |
| Settings and Promote pages | `config/portfolio_{mode}.yaml` | names of releases, weights, limits | new |
| Portfolio file | `load_and_validate_config()` in `live.py` | becomes `execution.strategies`, `capital.strategy_weights`, `risk` | new, critical |
| `audit.sqlite`: `strategy_signals`, `order_audit`, `portfolio_equity`, `strategy_equity` | trading pages, incidents | | exists on `claude/record-history` |
| `live_state.sqlite`: positions, trades, `strategy_state`, `session_state`, `risk_events` | trading pages, incidents | | exists |
| Column `currency` (GBP and USD rows), `price_pnl`, `currency_pnl`, and `currency_exposure` | all pages with money | | planned, London ETFs and strategy-backtest |
| `src/dashboard/live_client.py` | API in `live.py`, port per account | state, pause, resume, stop, flatten, reduce | flatten and reduce exist, the rest is new and critical |
| Kill switch button | `data/KILLSWITCH_{MODE}` | file read by `LockfileTrigger` | reader exists |
| IBKR `ExcessLiquidity`, cash by currency | state API, Risk page | `Decimal` | cash planned with London, margin new |
| `src/notifications/telegram.py` | `LiveContext.notifier`, dashboard process | `send_alert()` | new |

## 11. Design

**Processes.** Three designs were compared.

| | For | Against |
|---|---|---|
| A. Pages inside `live.py` | Least code | Ends with trading, one account only, page load competes with orders |
| **B. One separate dashboard, which reads the databases and sends commands to each account's small API (recommended)** | Independent, any number of accounts, commands stay in the critical code that already handles them | Two processes to start |
| C. A separate dashboard that talks to IBKR itself | No API needed | A second program that can trade, outside the risk gate |

**On a server later.** The simplest way is to run Atlas there as a whole: gateway, trading and this dashboard, which stays on `127.0.0.1` and is opened from the PC through an encrypted tunnel. Research can stay on the PC. The one thing missing then is a command that carries a release from one machine to the other. A release is a complete copy with a fingerprint, so that is a file to export and import. None of it is part of this plan.

**Files**

```
dashboard.py                      entry point
src/dashboard/
  app.py                          application, security checks, error pages
  live_api.py                     API inside live.py (was position_routes.py): state, pause, resume, remove, stop, close
  live_client.py                  calls that API
  store.py                        read-only queries on all databases
  own_db.py                       dashboard.sqlite: jobs, promotions, changes, actions, incidents, references
  jobs.py                         queue and processes
  portfolio_file.py               read, check, write, undo
  actions.py                      one function for every action (R43)
  measures.py                     Sharpe, drawdown, expected range, correlation
  incidents.py                    the checks of section 9
  research_routes.py  trading_routes.py  system_routes.py
  templates/  static/
src/strategy/components.py        every component: its fields, its limits, its calculation
src/strategy/definition.py        the format of a built strategy
src/strategy/rule_strategy.py     the two classes that trade a definition
src/core/definitions.py           stored versions of built strategies, used by the commands, the pages and live.py
src/notifications/telegram.py     sending, cooldown, choice of events
```

- **Pages** are HTML from the server with HTMX, as the roadmap decided. Plotly draws research charts, Lightweight Charts prices. All scripts are stored in the project, so pages work offline and load nothing from other sites.
- **Updates** by asking every 5 seconds instead of a permanent connection (SSE, requirement DB-01). With daily strategies nobody notices, and it survives restarts by itself. DB-01 is changed to say so.
- **New dependencies:** `jinja2`, `python-multipart` (uploads), and `httpx` moves from the development to the normal ones.
- **Imports:** `src/dashboard` may not import `src/backtest`, as today. A new rule forbids it `src/gateway` and `src/execution` as well, except for the types that `live_api.py` uses.
- **Stopping work:** the process is ended. A backtest saves its result in one step at the end, so nothing half-written remains.
- **Starting trading:** `live.py --config config/config_paper.yaml` as a process of its own. The dashboard recognises it later by its API and heartbeat, not by its process number alone.

**How a built strategy runs.** Two designs were compared.

| | For | Against |
|---|---|---|
| A. Write a Python file for each strategy, as the ad-hoc builder does | Can be read and changed as code | Every correction to the generator leaves old files behind. Generated code has to be checked before it may trade. Changed files no longer match the form |
| **B. One class reads the definition (recommended)** | Nothing generated. The form, the test and trading use the same definition. A new component works everywhere at once | A definition can only do what the components offer |

A component is one entry in `components.py` with its fields, limits, help text and calculation. The form is built from that list, so a new component needs no work on the pages. The definition is stored as parameters of the class, so releases and fingerprints need no special case. The files of `RuleStrategy` count as shared code in the fingerprint, so after adding a component every release has to be checked again (R18), which passes when the results are identical. The code of components and strategy classes is in `src/strategy`, one folder for research, paper and live. A release adds the tested definition as a fixed copy and the fingerprint of that code, so work on the next version cannot change what trades. The two older rule formats stay for their old commands and do not appear in the builder. Strategies written in Python can still be tested and promoted by the same commands, for developers.

**Design of the builder page (task 7).** `/strategies` lists the built strategies: name, version, symbol, schedule, created by, batch, last backtest. `/strategies/new` starts empty, from a template, or as a copy; `/strategies/{name}` changes one. The form is drawn in the browser (`builder.js`) from `components_schema()`, so it has no list of components of its own. It keeps the draft as one JSON object, sends it after each change to `POST /strategies/check`, and puts each problem of the answer beside its field, by the field path that `check_draft()` gives. The answer also has the strategy in plain English and the bars it needs. Saving sends the same JSON to `save_draft()`. Versions are shown with their description, note and the fields that differ from the version before. Wishes (R61) go to `wishes` in `dashboard.sqlite`.

**Design of the preview (R58).** `research.py preview` reads a draft and answers with JSON: for each side the days on which its rule to open and its closing rule were true, how often, and the first day on which all values were known. It uses the same calculation as the strategy, over all stored bars at once. It says when rules were true, not what was traded. The builder starts it as a short process of its own beside the queue, because it takes seconds, and draws the days on the price chart.

**Design of the backtest pages (task 9).** `/backtests` lists runs of the strategy backtest without the replays of releases. `/backtests/new` asks for one or more strategies with weights, the period and the equity, shows slippage and costs as they are in the config, and queues `research.py strategy-backtest --request`. `/backtests/{run_id}` shows a run from the `backtest_*` tables only, in the currency of the switch. Other costs than those of the config come with the step "doubled costs" (task 11a), because a run with invented costs must not be promoted.

**Design of reading, comparing and reference runs (task 10).** The reading of saved runs moves from `src/dashboard/backtest_data.py` to `src/core/backtest_results.py`, so that pages and commands share it. `research.py runs list | show RUN | compare RUN RUN...` answer with JSON (R104). A comparison holds the settings that differ, the figures side by side, and the trades that only one run has or that differ, matched by strategy, symbol, side and entry day. `/backtests/compare?run=..&run=..` shows two to four runs. A reference run is a row in `backtest_references` of the research database: run, note, when it was marked, when it was checked last, the Atlas version then, and the differences. `research.py reference add | remove | list | check` keeps them. A check repeats the run with the text of the strategy as it was saved and today's shared code (`strategy_runs.repeat()`), on today's prices, and lists first the symbols whose prices changed, then every figure and trade that differs. It never changes the saved run.

**Design of the steps (tasks 11, 11a and 12).**

- **One place for the rules.** `src/backtest/research_rules.py` holds what decides: which days are kept aside, the windows of walk-forward, the choice of a search with its overfitting flag, and the confidence score. It only calculates. No page and no other step has such a rule of its own.
- **The period belongs to the strategy (R70).** At its first backtest to develop, `research_periods` gets a row for the strategy: the first day of its unseen part, which is the last 30% (`backtest.oos_split_ratio`) of the sessions from the start of that run to the newest stored day. It then stays, so another start or newer prices do not reveal days that were kept aside. The one exception: `research.py period NAME --unseen-from DAY` may set another day, as long as no finished run of the strategy or its copies has shown that day or a later one. So a wrong start of the first run can be corrected, and nothing seen becomes unseen again. A copy uses the row of the strategy that it was copied from, and counts its versions. A request with `develop: true` stops on the day before, and a run of several strategies stops before the earliest such day among them. The backtest form always sends `develop: true`. A run over the whole period is what the check on unseen data does.
- **A step is a row in `research_steps`:** ID, strategy, version, step (`search`, `walk_forward`, `check`, later `costs`, `stress`, `monte_carlo`, `correlation`), status, fingerprint and parameters of the candidate, provider, first and last day, the settings of the run, the run that it made if there is one, the step it took its numbers from, result as JSON, error, Atlas version, created by, batch, times. The candidate is always a saved version. The fingerprint is that of releases (`TestedForm.fingerprint`), so a change of the shared code shows as well.
- **Ranges (R64).** `src/strategy/ranges.py` lists the numbers of a definition with path, words, value and limits. A range is one or more of these paths with the same list of at least three rising values. Several paths in one range move together, such as the same average in the rule to open and in the rule to close. At most 2,000 combinations. Combinations that the form refuses, such as a fast average slower than the slow one, are left out and counted.
- **Search.** Every combination runs through the backtest that follows the live rules, on the days to develop, all from the same first day, namely the one that the combination with the longest warm-up allows. Processes: one less than the cores of the machine, each loads the prices once. The tries are rows in `research_tries`. `research_rules.choose()` picks. If the pick has no flag and its numbers differ from the version, they are saved as a new version with the note "Numbers from search ...". With a flag nothing is saved.
- **Which versions need a search and walk-forward (R71).** As soon as a search of the strategy, or of the one it was copied from, has finished, every version needs a search that covers it: the same definition apart from the ranged numbers, with its numbers among the tried ones. The flag of a version is what `judge()` says about its own numbers in that search, so typing the numbers in changes nothing.
- **Walk-forward (R96).** Five windows on the days to develop. In each one, all combinations of the covering search run on the tuning window, `choose()` picks, and the pick runs on the test window. A pick with a flag still runs, because the window measures how the way of choosing works. Each run starts without a position and gets the earlier bars that it needs. Without a search the version itself runs on the same test windows. The daily returns of the test windows are kept in `research_days`, and the numbers chosen in each window in the result.
- **Check on unseen data (step 4).** One backtest of the version, with full weight, from the start of its period to the newest day, on IBKR's prices. It is a normal saved run, and the one that a release is made from. The unseen days are cut out of it. The step stores the score over the returns of the test windows and the unseen days, the closed trades in both, the return of the unseen days, the number of versions that were tested, and the mark. A version that was opened on this data stays open: its result pages show the whole period.
- **Promotion** begins at the newest check of the exact fingerprint and goes back: the check must have passed, the walk-forward is the one that it scored, and the search is the one whose ranges that walk-forward used. The numbers must have no flag in that search. All of them must have run with today's costs, and the search with today's code and settings, because the fingerprint already says so for the other two. The marks are those of the config on the day of promotion. Only the run that the check made can be promoted. It replaces today's refusal of every strategy with ranges.
- **A strategy written as code** takes the same walk-forward and check, with `--run ID` for the backtest that tested it, and cannot be searched. So there is one gate for all, and no way around it.
- **Commands.** `research.py ranges NAME`, `step search | walk-forward | check NAME`, `steps NAME`. `step search --estimate` runs one combination, and says how many there are and how long all take. All answer with JSON lines as `strategy-backtest` does, can be stopped, and exit with the same codes.
- **Provider (R90).** A request has `provider`, `ibkr` by default. Searches, walk-forward and backtests may use another one, and then all symbols and none of the exchange rates come from it. The check refuses anything but `ibkr`.

**Design of the other steps and the full cycle (task 11a).**

*Where it is.* `src/backtest/step_base.py` holds what all steps share. `src/backtest/robustness.py` holds `costs`, `stress`, `monte_carlo` and `correlation`, `src/backtest/cycle.py` the full cycle. `src/core/resampling.py` draws the likely years, for Monte Carlo and later for the drift check of `live.py` (R73), so both use the same figures.

*Each of the four begins at a saved run* of exactly today's form of the strategy (same fingerprint): the one given with `--run`, else the one that the newest finished check made, else the newest finished backtest to develop. Without one it refuses and says which command makes it. So before the check on unseen data a step only sees the days to develop. The step row has the provider and the first and last day of that run, and every result has its ID as `source_run`.

| Step | What it does | Result |
|---|---|---|
| `costs` | Runs the strategy alone over the days of the source run, once with the usual costs and once with every commission, minimum, maximum and the slippage doubled. No run is saved, so it can never be promoted | `usual` and `doubled`, each `total_return`, `sharpe`, `max_drawdown`, `trades` |
| `stress` | Runs it over each period of `stress_test.scenarios`, beginning without a position, with the earlier bars that it needs. `fail_action: ABANDON` means required | `periods`: `name`, `start`, `end`, `required`, `state`, `text`, and if tested `total_return`, `sharpe`, `max_drawdown`, `lowest_equity` (share of the start), `trades`, `holding_return`. Then `passed` and `reasons` from `stress_shortcomings()` |
| `monte_carlo` | `likely_year()` over the unseen days if the source is a check, else over the days of the run | `days`, `unseen`, `falls` (`fall`, `chance` for 10, 20 and 30%), `fall_of_1_in_5`, `fall_of_1_in_100`, `return_worst_5`, `return_middle`, `return_best_5`, `chance_of_loss` |
| `correlation` | Compares the unseen days with those of every other strategy that has a finished check on IBKR's prices, the newest one. Copies of the same strategy are left out. It needs a check of its own | `score`, `others`: `strategy`, `version`, `trading`, `state`, `unit`, `count`, `correlation`, `score`, `high`, `better` |

- **State of a stress period:** `tested`; `no_prices` if any traded or read symbol has no bars for the whole of it, or too few before it, with the symbol and its first day in `text`; `kept_aside` if it reaches into the days that are kept aside and this form has no finished check. It is never shortened.
- **Correlation:** `state` is `measured`, `not_enough_days` (fewer than 20 shared days or weeks) or `no_variation` (one of the two did not move). Days if both trade in the same markets, else ISO weeks. `high` from `correlation.thresholds.redundancy_floor` (0.70) on, and then `better` names the one with the higher score. `trading` says whether the other one has a release that is not retired.
- **Promotion** asks for the stress step only if a period is required (`promotion.py`, built).

*Commands.* `research.py step costs | stress | monte-carlo | correlation NAME [--version N] [--run ID]`, and `step show ID`, which answers with everything saved of a step, the single tries of a search and the days of a walk-forward included (R104).

*Full cycle.* `research.py cycle NAME [--version N] [--run ID] [--start DAY] [--ranges FILE] [--until STEP] [--one-step]` calls the same functions as the single commands, on IBKR's prices.

1. With ranges: `search`. It goes on with the version that the search proposed. A flag ends the cycle.
2. `backtest`, to develop. No closed trade ends the cycle. It comes after the search, so that only the proposed version counts as tested (R77).
3. `walk-forward`. 4. `check`, and if it does not pass, the cycle ends. 5. `costs`, `stress`, `monte-carlo`, `correlation`. A required stress period that was not survived is said at the end.

A step that is finished already for exactly this form, with today's costs and from the right source, is not run again. That is how a cycle goes on where it stopped. `--until check` stops after that step, `--one-step` after the first one that had to run. The events are those of the other commands: `started`, the events of the steps as notices, `progress` over all steps together, and at the end `finished`, `failed` or `stopped`. A requirement that was not met is a `finished` with the reasons in its text, because the cycle did its work.

*Pages.*

- `/strategies/{name}/steps`: all steps of the strategy, newest first, with version, days, state and one line of result, and a button for each step and the full cycle. The check, and a cycle that goes that far, ask for confirmation, because they use up the unseen days.
- `/strategies/{name}/search`: the numbers of the version in words (`numbers_of()`), each with "try", from, to and step. Numbers can be tied together, so that they move as one. It shows the number of combinations at once, and the time after "Estimate". The same form can start the full cycle instead of the search.
- `/steps/{id}`: one step. A search has the heat map of Sharpe over two ranges, a line for one range, and two pickers for more, with the proposed setting, the best one and the reasons for a flag, beside the table of all tries. Walk-forward has a table of its windows with the numbers chosen in each. The check has score, mark, reasons, and the link to its run.
- The page of a run shows the result with doubled costs next to its figures if a `costs` step has it as `source_run`, else a button that starts the step (R87).

*Older engines (R13).* Their commands say once, at the start, that they do not follow the rules of live trading and that their results cannot be promoted. The dashboard does not show their results.

**Design of the path from idea to live (task 13).**

*What is right has one source.* The dashboard works out nothing itself. `research.py path [NAME ...] [--version N]` answers with one JSON line: `ok`, `strategies` and `criteria`. It judges with the functions that already judge: `check_stages()` for what promotion needs, `shortcomings()` for the check, `flags_of()` for a search, `stress_shortcomings()`, and `done_backtest()`, `done_walk_forward()` and `done_robustness()` of `cycle.py` for whether a step was done with exactly today's form. The code is in `src/backtest/research_path.py`. Without names it covers every strategy that is not deleted, each with its newest version. A strategy that cannot be read gets a `problem` and does not hide the others.

*For each strategy:*

| Field | Content |
|---|---|
| `strategy`, `version`, `versions_tested` | |
| `state` | `draft` (no finished backtest to develop of today's form), `tested`, `ready` (every stage of `check_stages()` for the run of its check has passed), `on_paper`, `live` (a release in use has exactly this form), `set_aside` |
| `reason` | Why it is set aside: `text`, `at`, `by` (`check` or who decided), `can_take_back` (only for a decision) |
| `releases` | Every release in use of this strategy: `name`, `id`, `level`, `since`, `same_form` (whether it is the form of this version) and `no_entries` (from `why_no_entries()`). The newest retired one with its reason, if none is in use |
| `steps` | The nine steps of section 7 in order, each with `step`, `state`, `criteria`, `text` and `link` (`{"kind": "run" or "step", "id": …}` or `null`) |
| `next` | What to do now, as `action` and `text`: `idea`, `backtest`, `search`, `walk_forward`, `check`, `costs`, `stress`, `monte_carlo`, `correlation`, `promote`, `new_version` or `wait` |

- **Steps:** `build`, `backtest`, `search`, `check`, `robustness`, `promote`, `paper`, `promote_live`, `drift`. `search` stands for step 3, search and walk-forward together: without ranges it is done when the walk-forward is.
- **State of a step:** `done`, `failed`, `next` (the first one that is not done, if no step before it failed or is outdated), `open` or `outdated` (it was done with this version, but the code, a setting or the costs have changed since; `text` says what, from `changes_since()`).
- **Criterion:** `text`, `value`, `mark` (both as they are shown, or `null`), `passed` (`true`, `false`, or `null` if it is not known yet) and `required`. Robustness is not required, apart from a required stress period. It carries the warnings of step 5 in section 7: walk-forward efficiency, Sharpe and drawdown against the first 70%, correlation above the limit.
- **Paper, live, drift:** paper says since when the strategy is released, and nothing about numbers of trades. The drift check is `done` once it is released, because it then runs after each close.
- **Set aside** is either Adam's decision (`src/core/set_aside.py`, built) or the newest check of this version on IBKR's prices, if `shortcomings()` finds something. A check that has too few trades is not a proof against the strategy: the state stays `tested`, the step `failed`, and `next` says to use a longer period or more symbols. A new version starts again as `draft`. A strategy whose only releases are retired and that has no newer version than theirs counts as set aside with the reason of the retirement.

*Criteria.* `src/core/criteria.py`: `criteria_of(config)` gives name, words and value of every mark that the path uses: smallest number of closed trades, share of the neighbours, confidence, trades on unseen days, turnover, share of the days kept aside, required stress periods with their marks, and the limits of the warnings. `CriteriaLog.record(config)` saves them in `research_criteria` (time, JSON) if they differ from the last ones, and `changes()` lists what changed and when, with old and new value. `path`, `promote`, `step check` and `cycle` record at their start. Releases keep the marks of their promotion in `stages`, and nothing reads the log to decide.

*Commands for setting aside:* `research.py define set-aside NAME --reason TEXT [--created-by WHO]` for the newest version, and `define take-back NAME`. They answer as the other actions of `define` do.

*Pages.*

- **Strategies:** each row gets "Stands at" (state in words, and the next thing to do as a link) from `/parts/strategies/path`, loaded after the page, because the command takes a second or two. Until then the cell shows "…", and after an error "Not known" with the reason once above the table. The answer is kept in memory until the research database, its `-wal` file, the config or a source file in `src/` changes. Strategies that are set aside are in a section of their own below, closed at first, with version, reason, day, and "Change" and "Copy".
- **Steps of a strategy:** the path at the top, one line for each step with its state in words and a mark that does not rely on colour, its criteria with value and mark, the link to the run or step, and one button for the next action. It replaces nothing that is there. "Set aside…" asks for the reason, "Take back" is offered where it is possible.
- **Criteria:** a card on the page of the steps, closed at first: today's marks, and the changes with their day. It says that they come from the config and that releases keep theirs.
- "Promote" opens the Promote page (task 17). The command is still shown.

**Design of promotion and control (task 17).**

*Processes.* `trading_process.py` holds one `TradingProcess` for each account. `look()` gives one of nine states with what `live.py` says itself and, after a failure, why it ended. Pages and the bar on top show only that. `live_client.py` passes commands on. `portfolio_file.py` writes the portfolio file, checks the whole config first as `live.py` would, and keeps every version in `config_changes`.

- **Restart:** the dashboard asks for the orderly stop and at once starts the new process with `--wait-for-previous`, which waits until the old one has ended. So trading comes back even if the dashboard is closed in between. It is refused around a morning run (R66).
- **Kill switch:** the button creates the file and records the action after that, so a full or locked `dashboard.sqlite` cannot stop it. The confirmation is part of every page, so it opens without asking the server first.
- **After the kill switch** `live.py` ends itself, and its databases then stand still. Outside trading hours the closing orders wait at IBKR for the next opening. The page therefore says when its figures were written, and that TWS has the last word.
- **Promotion takes two steps.** "Promote" makes the release, which takes as long as the backtest, because it is repeated. "Add to paper trading" then puts it into the portfolio with its weight, and "Apply" restarts trading. A release that replaces one in the portfolio keeps the weight, and needs only the restart. No file that decides what trades is changed by work in the background.

*Pages.*

- **`/trading/{mode}`, "Paper trading":** state with start, stop, and what is about to happen; connection, next runs, daily halt; "changes wait for a restart" with "Apply"; the last position check and the last difference; trades without a price, with a field for it; the strategies of the portfolio in its order, then releases that are not in it, then positions without a strategy.
- **Each strategy:** state in words, release with its day and a link to its backtest, weight, symbols, positions, entry orders, why it opens nothing (R18, R19). Pause, resume (with the question whether the cause is solved, R97), close, reduce, take out of the portfolio.
- **`/trading/{mode}/kill-switch`:** what is still open, the state of the process, the file and the steps to trade again (R25 to R27).
- **`/promote?run=...&strategy=...`:** everything of R15, R16 and R22, from `research.py promote --dry-run --json`, which writes nothing.
- **Releases that would open nothing** (R18): on the trading page and on Strategies, from `research.py recheck --dry-run --json`, with a button that queues `recheck`.

**As built in task 17:**

- The nine states: Stopped, Starting, Running, No connection to IBKR, Stopping, Kill switch: closing all positions, Not responding, Halted by the kill switch, State unknown. The last one means that the lock of the trading process cannot be read.
- `live.py` now says why it does not start or why it ended, for example that TWS does not answer. The page shows that sentence.
- A command that got no answer in time counts as "nobody knows whether it was carried out", never as refused.
- The record of a portfolio change is saved before the file is replaced, and taken back if that fails. So the version before is always kept.
- The kill switch waits at most a second for `dashboard.sqlite`. Without a record it still counts, and the log says so.
- `promote --dry-run` uses the checks of `promote` itself (`examine()`), so the page cannot allow what the command refuses. Promotion and recheck are jobs of the queue. `retire` runs at once.
- Trading in live mode: stop and kill switch work, start and restart need `allow_live_start`, and no release can be added until promotion to live is built (task 31).
- Tried with real processes: `tests/e2e/live_with_sim_broker.py` runs `live.py` with a simulated broker, and the dashboard starts, stops, restarts and halts it.

**Design of the alerts (tasks 18 and 19).**

*Sending.* `src/notifications/telegram.py` has `TelegramNotifier`. `notify()` puts a message in a list and returns at once, and a thread of its own sends it, so nothing that trades ever waits (R44). Without a network the messages wait up to 12 hours and then say when the event happened. At the end of the process `close()` gives them up to 10 seconds. `live.py` creates the notifier before it claims the account, so a failed start is reported too. Messages are plain text, because Markdown would swallow the underscores in names.

*Events.* `src/core/types.py` lists them (`AlertEvent`), and `src/core/alerts.py` has their titles. Code that has the notifier calls it. Other code marks the line that it logs anyway: `extra=_DOMAIN | alert("position_without_stop", strategy)`, and `AlertLogHandler` passes it on.

*Not too many* (R47). One message of an event goes at once. More of the same event within a minute are gathered and sent as one, so none is lost. The kill switch, a failed start, an end after an error and a stop always go at once and cannot be switched off. `notifications.muted_events` names what is not sent. The settings page (task 28) will change it.

*When.* A lost connection is reported after 3 minutes, because TWS starts itself again every night, and its return only if the loss was reported. The kill switch sends two messages: at once, and with what is still open at the end. Orders that Atlas itself refuses are in the summary, not in an alert.

*Setting up.* The token of the bot and the chat ID stand in `.env` (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`). `python live.py telegram` lists the chats that have written to the bot if the chat ID is missing, and else sends a test message. The token is part of Telegram's address, so no address may be logged.

*Summaries* (R45, `src/execution/orchestration/summaries.py`). A task in `live.py` that only reads the databases. Two minutes after the deadline of a market: which strategies ran there, their signals and orders, and refusals and missed runs with their reasons. Nothing is sent if no strategy was due. A quarter of an hour after the last close of the day: fills, profit or loss of the day, equity, and the distance to its highest value. This one is sent on every trading day, so that its absence is a sign. A fault in it is logged and stops nothing.

*A dead process* (R46, `src/dashboard/watcher.py`). A thread of the dashboard looks at each account every 30 seconds. It reports a trading process that has not answered for 2 minutes, and one that is gone without the line "The trading process ends" in its log. That also covers a restart of the PC while the dashboard was off. Each case is reported once. What `live.py` could report itself is not reported again.

**As built in tasks 18 and 19:**

- As designed. 26 events. The calls that did not fit `NotifierProtocol` are corrected, and mypy now checks each event name.
- Found by the tests: `live.py` stayed alive after the kill switch if the dashboard had used its API, because a worker thread of the server waited. It held the lock of the log, so the next start would have failed. The token check no longer uses such a thread, and a test checks that the process ends.
- Tried with the simulated broker and a stand-in for Telegram: summaries of a day with a trade, a refused order, a lost connection, and the kill switch with real processes. Not yet tried with Telegram itself, because that needs the operator's bot.

**Design of the drift check (task 19a).**

*What a release brings.* `promote` stores with it, in a new column `expected` of `strategy_releases`: the daily returns of the unseen days, the lowest and highest number of closings in any 63 sessions of its backtest, and the slippage that the backtest assumed. A closing is a day on which a symbol was sold back, wholly or in part, because that can be counted alike in both. The two limits are not stored but drawn from the returns at each start (`likely_year()`), so that the settings `drift.look_share` (0.20) and `drift.act_share` (0.01) can change. A release without `expected`, or with fewer than 60 days, is shown as "not measured" with the advice to promote it again.

*Measuring* (`src/execution/orchestration/drift_check.py`, arithmetic in `src/core/drift.py`). About 20 minutes after each close (5 minutes after the daily bar is final), for the strategies of that market: the profit of each symbol since the last check (taken and open, with commissions and exchange rates, at IBKR's daily close), divided by the capital that the strategy had at the last check. The returns are strung together from the start of the release. The fall is the distance to the highest point of the last 365 days. If Atlas was off, the next check covers all days since the last one in one step.

- One task for each market does it, first at the start and then after each close, and tries again if IBKR has no price. The morning run of a strategy asks for it once more if the last session is missing. If it fails then, an alert says so and the strategy runs, because a missing measurement must not keep a strategy from closing.
- As if every position had its full size: a position that was opened at half size has its profit divided by its share of the full size.
- The signs of R94. Closings: the last 63 sessions, only if the strategy could open positions on all of them. Slippage: at least 20 orders that filled at the open or by a stop, each against the open or the stop price, with a one-sided test at 95%. Score: every 91 days.

*Prompts.* One prompt when a level is reached that has not been told yet. It is told again only after the strategy is back to "as expected" and has made up half of its deepest fall, because a fall that hovers at the limit would otherwise lead to a message every other day. An open prompt is replaced when the next level is reached, or by a new release. The answers go through the API of `live.py`, the only writer of its database: keep trading (with a note), pause, or change. "Change" opens a copy in the builder, and the strategy goes on trading as it is until it is paused or replaced.

*Acting by itself.* `drift_action: alert | automatic` and `pause_at_fall_pct` (optional, only with `automatic`) stand beside the weight in the portfolio file and count as its terms (R31), so a change by hand pauses the strategy at the start.

- Half size begins at the first limit and ends when the fall is below that limit and half of the deepest fall is made up.
- The size is set in one place, `PositionChanger`, before the risk gate: a position that opens gets half of the wanted shares, rounded down, and keeps this share of every wanted size until it is closed. So a strategy at half size does the same as at full size, only smaller. Positions that are open already keep their size. When the half size ends, the next rebalance of a universe strategy fills its positions up, and other strategies get the full size with their next position.
- Strategies are told the full size as their position. Otherwise a rule such as "keep what is held" would halve it again each day.
- The pause has the reason "drift check". Resuming after it starts the measuring anew. A strategy that is paused already stays as it is.

*Stored* in `live_state.sqlite` (version 7), because sizes and pauses depend on it: `drift_sessions` (one row for each check), `drift_prompts` with their answers, `size_changes` (each beginning and end of half size), `position_sizes` (the share of each open position) and `drift_orders` (cost of each fill). `DriftMonitor`, its settings and the table `drift_evaluations`, which nothing ever filled, are removed.

*Pages.* The Overview shows open prompts with their answers. The Promote page shows both limits in percent and in the base currency. What is to follow is asked where the weight is given, when a release is added to an account, because both belong to the portfolio file. The Drift page (R102) comes with task 25.

*Who builds what.* Opus: everything in `src/core/drift.py`, `src/execution/`, `live.py`, the database, and the API. Sonnet: the pages, `expected` at promotion, and tests.

**As built in task 19a:**

- As designed. The old monitor and its tests are gone, because it was never connected and its calculation and its close step were wrong.
- A prompt says the fall in percent and in money, since when, how rare it is, and what Atlas did. It is also made whenever the check pauses a strategy.
- A fault in the check never reaches trading. If the check could not run before the morning run, the strategy trades and the alert `limits_unchecked` says so.
- Releases made before this task have no `expected`. They trade, and are "not measured" until they are promoted again.
- Tested with the simulated broker over whole days: a prompt and its three answers, half size and its end, the pause, a restart in between, and days on which Atlas was off. Not yet run against paper TWS.
- Left open, in `docs/backlog.md`: a crash between the pause and the saving of its prompt, and "Change" for a strategy that was edited since its release.

**Design of the trading pages (tasks 21 and 22).**

*What is measured* (`src/dashboard/performance.py`, arithmetic in `src/core/performance.py`). From `portfolio_equity` and `strategy_equity` in `audit.sqlite`, always in the currency of the switch, never converted.

- The profit of a row is `price_pnl + currency_pnl - commission`. The profit of a day is that of its row less that of the row before, so a changed starting equity is no profit. The first row counts from zero.
- Return of a day: for the account its profit divided by the equity of the row before, or by `initial_equity` for the first. For a strategy its profit divided by what was `allocated` to it in the row before, or in its own for the first. A strategy without `allocated` keeps the last one it had. If it never had one, its curve is shown in money only.
- The curve strings the returns together. The drawdown is measured from the highest value so far, the start included.
- Running Sharpe: mean divided by standard deviation (with n - 1) of the daily returns, times the root of 252, without interest, as in the backtest. Over the last 60 rows and over all of them. Below 20 rows: "not enough days".
- If Atlas was off, there is no row for a day, and the next one covers both days. The page says how many weekdays have no row, which includes holidays.
- The newest row belongs to today only if its day is today in New York. Otherwise the page names the day.

*Overview.* The questions of the drift check stay first, then for each account:

1. Figures: equity, profit of the day in money and percent, drawdown from the peak, running Sharpe, capital in use, and how far it is to the daily loss limit and to the kill switch. Both distances are in the base currency, from what `live.py` saved in `session_state` (`daily_session_start_equity`, `high_water_mark_equity`), because those are the numbers that it acts on.
2. Today's signals: strategies that ran, signals that wanted a change, orders sent, orders filled. A step that lost some opens the list with the reasons.
3. Equity curves, with the parts of the backtest page: the account at full strength, strategies that hold something lit, the others faded.
4. Use of capital by strategy: allocated, in use, and cash. As bars with numbers.
5. Positions with stop, target and profit.

With one account the page has the full width. Two accounts stand side by side and are never added together (R38). The chart is outside of the part that is drawn again every 5 seconds, and asks for its data each minute.

*Page of an account.* Each strategy gets its figures of the day, since the start, Sharpe, drawdown and exposure, and a link to its own page.

*Strategy* (`/trading/{mode}/strategy/{name}`): state and rules, figures, its curve with the drawdown, positions with stop and target, the price chart with its trades, a table of trades (entry, exit, result, why it closed), its newest signals, and the last result of the drift check in words. It also exists for a strategy that is no longer in the portfolio, as long as the databases know it.

*Signals and orders* (`/trading/{mode}/signals`): one row for each signal with its order, the fill or the reason why not. Filter by day, strategy, symbol and outcome. A row opens its orders with stop and target, and the lines of the log that belong to it: those that name the strategy or the symbol, from 1 minute before the signal until 5 minutes after, and those of the same kind around each fill. Text of the log is shown as plain text.

**As built in task 23:** the gateway passes on net liquidation value, free funds, excess liquidity, both margins and the cash of each currency. They are in `LiveState.account` (`src/core/live_api.py`) with the time of IBKR's last report, and each held position has the newest price that Atlas knows. None of it is new in the databases: `portfolio_equity.broker_net_liquidation` and `currency_exposure.cash` had the value and the cash of each day before. No limit acts on the margin yet.

**Design of the Risk and capital page and the Currency page (tasks 24 and 24a).** Adam asked for the second one on 31 December 2026: to see how much pounds and dollars are used, to decide on the split between them, and to raise conversion orders.

All pages of an account get a row of links at the top (`parts/account_links.html`): Strategies, Signals and orders, Risk and capital, Currency, and what later tasks add. The page that is open is marked.

*Risk and capital* (`/trading/{mode}/risk`), top to bottom:

1. **Limits.** One row each with what is used, the limit, what is left, and a bar: daily loss, kill switch, share of each held symbol, as gate 6 counts it, and the share of a foreign currency, which has no limit unless one is set. Below them the limits of a single order as plain values, because nothing is "used" of them. All in the base currency, from the same settings that `live.py` reads. The figures of the first two are those of the Overview.
2. **The account at IBKR.** Its value beside the figure of Atlas and the difference, and a sentence on why they differ: Atlas counts from the starting equity of the settings, IBKR counts all the money and all positions, also those that Atlas does not trade. Then free funds, excess liquidity, initial and maintenance margin, cash by currency, and when IBKR said so. While nothing runs: the last recorded value and cash with their day, and no margin.
3. **Where the money is.** By strategy, by symbol, and by the currency that the value depends on, which is that of what a fund holds: VUAG is paid in pounds and depends on the dollar. Bars with numbers.
4. **Over time.** One line: positions as a share of the equity, by day.

*Currency* (`/trading/{mode}/currency`). Here a position counts for the currency it is **paid** in, because that is what has to be there. Amounts stand in their own currency, whatever the switch says.

1. **Now**, side by side for each currency: cash at IBKR, or what IBKR lends if it is negative, with the sentence that a loan costs interest; and what is in positions, at the newest price, or at the price paid if none is known, which is then said.
2. **By strategy:** which currency it pays in, its share of the account in that currency, and what is in positions. The currency is that of the listings of its symbols. A strategy with symbols in both has a row for each, with "either" as its share.
3. **If every strategy used its whole share:** for each currency what would be needed, what is there (cash and positions), and what is missing or left over. If one is short, the sentence says how much, and what that is in the other currency at the newest rate, with the time of the rate. It is a figure to decide with and no advice: the page says that strategies seldom use their whole share at once, and shows the most that was in use on one day of the last 60 sessions next to it. Strategies with "either" are left out of the sum, and named.
4. **Over time:** one chart for each currency, in that currency, with two lines: in positions, at the price paid, and cash. The first follows from `strategy_trades` (`src/core/performance.py`, first bought, first sold), the second from `currency_exposure`.
5. **Convert.** The order itself is planned in the trading thread, because it is critical, and Adam approves that plan first. It needs from this page: the direction, the amount, a preview with rate, commission and the cash after it, one confirmation, and the state of the order. Until then this part says that conversions are made in TWS, and that Atlas does not take them for a position.

**Design of the logs, the database viewer and the clean-up (task 29).** Under System, for the files of the dashboard, of research and of each account.

- **Logs** (`/system/logs`): choose the file (today or a past day), level "from this one up", text to search, and time of day. The newest lines first, 200 a page. A file can be 50 MB, so it is read from its end in blocks and never whole, with the limits of `log_lines.py`. Account numbers are hidden and traces are left out with a mark that there was one (R42).
- **Databases** (`/system/databases`): the tables of each file with their number of rows, then the rows of one table, newest first, 50 a page, with one filter "column, is or contains, text". Column and table names come from the database itself, never from the address into the query. Read-only connections. No free SQL. Text is shown as text. Account numbers are hidden here as well.
- **Clean-up** (`/system/clean-up`): what is older than the set age in three groups: past log files (90 days), folders of ended jobs (90 days), and backups of the state databases (30 days, but always the newest 5). It shows number and size first, and one button with a confirmation deletes what was shown. Only files whose names follow the pattern that Atlas writes, only directly in their folder, never through a link. Nothing else can be deleted here: no database, no price, no kill switch file, no release, no backtest. The ages are settings in `dashboard.sqlite`.

**As built in tasks 24, 24a and 29:**

- "There" on the Currency page counts the positions of strategies whose share is in the sum. A strategy that can use either currency is left out with both, and named.
- Entries that have not filled count towards the limits of a symbol and a currency in the risk gate, but not on the page, which says so.
- Folders of ended jobs older than 90 days are also removed by the dashboard itself, as before. A higher age on the clean-up page holds for that too.
- The part of the conversion order is a sentence until the trading thread has built it.

**Design of the comparison with the backtest (task 25a: R50, R93).** `research.py replay` runs a release over the days that it traded, with the capital, the blocks and the position it had each morning (strategy-backtest plan, section 5e). What is missing is to compare the two and to do it by itself.

*When.* A thread of the dashboard looks every 10 minutes. For each release in the portfolio of the paper and the live account that has traded, it queues one replay as soon as the stored daily bars reach a session that was not compared yet. `live.py` stores the bar of a day before the next open, so the comparison of a day usually comes the next morning, after the run. Nothing is downloaded for it, because a second connection could disturb trading. It is not queued while the account is in the time around a morning run (`busy_until`). A button starts it at any time. A replay that fails is tried again only after new bars or a restart of the dashboard, and is shown with its reason.

*What is kept.* The result goes into `dashboard.sqlite`, table `comparisons` (schema 3): account, strategy, release, first and last day, when, the number of the replay, the counts, the list of differences as JSON, and a problem if there is one. One row for each release and last day. Of the replays themselves only the newest of each release stays in `strategy_registry.sqlite`: `research.py replay --only-newest` deletes the earlier ones of the same release once the new one has finished. Only runs that `replay` made can be deleted that way.

*How it compares* (`src/core/live_compare.py`, no database and no files: it gets rows and returns findings). By day in New York and by symbol:

| What | The same if | Otherwise |
|---|---|---|
| Signal | the wanted position is the same. Of several rows for a rebalance the last one counts | **difference** "another signal". If live did not run on that day, it is **explained** with the reason that is stored |
| Refusal | both refused, or both sent | **explained** if the live reason is a limit that several strategies share (concentration, currency, daily loss, kill switch, a paused strategy), which a replay cannot see. Else **difference** |
| Order | the same side and quantity | **difference** "another size" |
| Fill | both filled, or neither. A live price that is worse than the replay's by no more than the slippage setting, or better by no more than 1% | **difference** "filled only live", "filled only in the backtest" or "another price", with both prices and the distance in percent |
| Closing | the same day and the same reason | **difference**. Closings by the operator, the kill switch or a change outside Atlas are **explained** |

- A **complete trade matches** if its entry, its exit and everything between them have no difference. An explained finding does not make a trade match and does not count against it: it is left out of the count.
- After a first difference the positions can stay apart, and every later day would differ for the same reason. Findings of a symbol until both are flat again, or hold the same, are marked as **following** the first one, and are shown under it.
- Days on which the settings of risk were others than now are named, because the replay uses those of now.
- Profit of both over the days, in the currency of the switch.

*Paper step.* `src/core/paper_step.py` works out the number of trades that paper needs (R93) from the closings, or the rebalances with orders, of the backtest behind the release: the average in 3 months, or in 6 for a schedule of a week or longer, at least 3 and at most 30. The periods, the bounds and the 30 trading days are settings (`promotion.paper_*`). The page of a strategy shows: days and matching trades so far, how many are needed, the likely date, open differences. Nothing is promoted by it. The gate itself is task 31.

*Pages.* A card "Against its backtest" on the page of a strategy: the counts, the paper step, the newest differences with what to look at, and the button. It becomes a row of the Overview card only if a difference is open: "trend: 2 differences from its backtest". Marking a difference as solved belongs to the incident reports (task 27).

**Design of the Drift page and of the correlation (task 25b: R51, R96, R102).** `/trading/{mode}/drift`, a link in the row of each account.

- **All strategies:** level with its words, fall now, both limits, days traded, the last prompt with its answer. Those that need a look come first.
- **One strategy** (`/trading/{mode}/drift/{name}`): its real curve since the release began to trade, inside the range that its backtest makes likely. The range comes from `Release.expected.returns` with the draws of `src/core/resampling.py` (same blocks, same seed): for each session from the first the values that 5, 50 and 95 of 100 drawn curves stay below. A new function `likely_range(returns, sessions)` beside `likely_year()`. More than 252 sessions are drawn the same way. Fewer than 60 days in `expected`: no range, and the page says so.
- Beside it a table with three columns: its backtest (the unseen days), its whole time in trading, its last 60 sessions. Rows: return a year, Sharpe, largest fall, closed trades in 63 sessions, share of winners, average winner and loser, slippage of a fill. A value of trading outside the range of 5 to 95% of the backtest is marked with a word, not by colour alone. "Not enough days" below 20 sessions, "not enough trades" below 10.
- The history: every prompt with its reason, what Atlas did, the answer and the note, and every change of size.
- **Do the strategies differ?** On the page of all strategies, a grid of the correlation of daily returns by pairs, and one of the days on which both were more than half of their own usual fall (the 50% fall of a year) below their highest value. From the unseen days of the backtests behind the releases, at least 20 shared days, weekly for exchanges that close at different times, as the correlation step measures it (`compare_returns`). Once two strategies have traded 60 days together, a second number shows what trading says. Above 0.70 it is marked with a word.

*As built in tasks 25a and 25b:*

- `live.py` stored daily bars only for universe strategies, so a comparison would have ended at the last download. Now `BarKeeper` (`src/execution/orchestration/bar_keeper.py`) stores what a morning run used, after the strategies have run: new days of symbols that have a history already, and the exchange rates until yesterday (one request). It begins no history, leaves no hole in one, and adjusts the stored prices after a split. A failure is logged and does not reach trading.
- An entry that Atlas missed, because it did not run that morning, is explained, and so are the fills of that entry.
- Changes of the limits are known from the dashboard only (`config_changes`), not from edits by hand.
- A release holds returns without days. The days for the grids are found again in the check behind it, and count only if the returns are exactly the same. Otherwise the strategy is named as left out.
- Winners and losers are moves of the price, before commissions, because the capital of the two differs.
- A check of the drift that covers several days (Atlas was off) counts as one session, and the page says how many weekdays have none.
- "Above 0.70" is fixed on the Drift page. The setting of the correlation step does not change it.

**Design of the incident reports (task 27: section 9).** A report belongs to an account and a day. `src/dashboard/incidents.py` collects the rows, `src/core/incident_checks.py` holds one function for each check of section 9, which gets rows and returns findings. So each check is tested with prepared rows.

- **When:** the same thread as in task 25a. After each morning run (when `busy_until` has passed), after the close of the last market, and when a comparison has finished. A button makes one at any time. A day is checked again until the comparison of that day is there, and at most for 5 sessions back.
- **A finding** has: check, strategy and symbol, what was expected, what happened, why ("no cause found" if no rule explains it, R52), the evidence (rows and lines of the log, account numbers hidden), what to do, and a key made of check, day, strategy, symbol and kind, so that a second look at the same day updates it and does not add another.
- **Kept** in `dashboard.sqlite`, tables `reports` and `incidents` (schema 3 as well): open or solved, when it was first and last seen, and Adam's note. A solved one that is seen again on a later day is a new one. One that is no longer found on a repeated look is closed by itself, with that reason.
- **Serious or not:** a position without a stop, books that differ from IBKR, a crash, another signal than the backtest, and a strategy that did not start are serious. The rest is "to know". A line of the log that nothing explains is "to know", and equal lines count once with their number.
- **Pages:** `/trading/{mode}/incidents`: one line a day, "No findings" included (R54), the open ones first. A report with its findings, a note, "Solved", and "Save as text", which writes the file for Claude (R53): Markdown with the findings, the evidence and the versions, without account numbers or paths outside of the project. The Overview shows the number of open ones.
- No message to Telegram of its own in this task: `live.py` and the watcher tell what is urgent, and a serious finding of the comparison sends one alert `incident`.

**Design of the settings (task 28: R31, R32, R55, R65, R66, R99, R103).** The part that checks and writes is built (by Opus): `portfolio_change.py` compares two versions of the portfolio file and names the strategies that a change concerns. `PortfolioFile.save()` refuses while one of them may open positions, and a larger loss limit without its own confirmation. `TradingProcess.not_paused()` asks the running process. `before_last_change()` gives the version to go back to. `live.py` needs nothing new: its start pauses a strategy whose terms changed while it was active, a daily halt stays with its date, and a change of the starting equity moves the highest equity along.

- **While Atlas is stopped** everything can be changed, because nothing trades. The next start then pauses each active strategy that a change concerns, and says so. The page says it before saving.
- `muted_events` moved from the config file into the portfolio file, so that the dashboard can write it. It concerns no strategy.

*Page* `/trading/{mode}/settings`, "Settings" in the row of links:

- **Weights:** each strategy in the order of the file with its weight in percent, what its drift check does ("only tells you" or "acts by itself", optionally with a fall at which it pauses), its state, and buttons to move it up or down (R99, with the sentence what the order decides). The sum of the weights, and what is left.
- **Limits:** the nine of `LIMITS` in groups: loss (starting equity, daily loss, kill switch), size (position, order amount, order shares, one symbol, foreign currency), price (2% limit). Each with its unit, what it does in one sentence, and how much of it is used now, as on the Risk page.
- **Alerts:** each alert by its title with a switch. Those of `ALWAYS_SENT` are shown as always on.
- Fields of strategies that are not paused are locked, and so are all limits while one strategy is not paused. The page names them, with one button "Pause them" that asks first. It uses the command that exists, for one after the other, and says which ones failed.
- **"Check the changes"** opens a dialog: each change with old and new value; which strategies it concerns; for a lower weight whether the position is larger than the new weight allows, that nothing is sold, and that no entry follows until it is smaller (R65); a larger loss limit in amounts, and a box to tick; for the 2% limit the releases that open nothing afterwards until they are checked again (`why_no_entries()` with the new config against the old one), with the link to that check; and for a stopped Atlas which strategies start paused. "Save" sends the same values with the stamp of the file. Everything is checked again on saving.
- After saving: "Changes wait for a restart" with "Apply", as on the trading page (R66), and the sentence that the strategies stay paused until they are resumed.
- **Earlier changes:** the newest 20 with time, who and what. The newest one has "Undo", which opens the same dialog with the version before.
- Without a portfolio file (dry run) the page says where the settings stand, and has no fields. Actions: `portfolio.change`, `portfolio.undo`, both with confirmation.

*As built in tasks 27 and 28:*

- A pause that the operator wanted is no incident, and neither is the missing order after it. A pause by Atlas is one on the day on which it began. A strategy that was stopped after errors is one on every day, because its closing rule does not run.
- Holidays come from `exchange_calendars`, because IBKR's calendar is not stored. Without it, missed runs are not judged and the report says so. The same holds for a log that was cut or cannot be read: a finding of a check without basis is neither made nor closed.
- Stops and targets are judged for the newest day only, because only today's orders are known. A day reaches until the next session begins, so a weekend belongs to Friday.
- Three kinds of lines in the log count as normal: an order that a limit made smaller, the first position of a strategy in a symbol, and IBKR's confirmation of a cancelled order without a reason.
- A limit that stands in the config file is shown and locked on the Settings page, because it would stand in both files. The same holds for `muted_events`.

*As built in task 30:*

- The review found that the daily comparison (R50) did not know half size (R73), so it would have reported a strategy at half size as a difference on every day. `PositionSizes` moved to `src/core/position_sizes.py`. `read_traded_past()` reads the size of each day from `size_changes`, and the backtest of a release uses the same rounding as live trading: positions keep their share until they are closed, a universe strategy fills up at full size. An ordinary backtest is not affected.
- The smaller size at the start of live trading (R81, task 31) can use the same factor, and is then compared correctly too.
- **Breakout entry** (section 5, after the stop entries of `docs/specs/stop-entries/spec.md`): the component `level` for strategies of one symbol. Stop-loss, target and a size by risk count from the level. The highest price to pay follows from `risk.entry_stop_limit_pct`. Not for ranked lists.
- An entry whose level was not reached is no incident. The drift check measures its slippage from the level, or from the open if the day opened beyond it.

**Design of paper and live side by side (task 31: R23, R33, R38, R72, R81).**

*What exists already:* own files, port, lock, log and kill switch file per account, the check that no two share one, `allow_live_start: false`, `live.py` that refuses the other kind of IBKR account, and pages that take the account from the address.

*A live release of its own.* Until now a name has one release. If a new version went to paper while the old one trades live, the live account would lose the release that looks after its position. So the live account gets its own list, `live_releases` in `strategy_registry.sqlite`: name, release, the evidence, when, and when it was retired. The release itself is not copied or changed. `ReleaseStore.of(config)` reads the list of the account whose config it gets, so `live.py`, `recheck`, `retire` and `replay` work for the live account with `--config config/config_live.yaml`. A new version on paper changes nothing in the live account until it is promoted there too.

*The command* `research.py --config config/config_live.yaml go-live NAME --release ID [--paper-config FILE] [--dry-run]`. It refuses with everything that is missing:

1. `promotion.allow_live: true` in the live config. The default is `false`, and only Adam changes it (R23).
2. The release is the one in use on paper, and the one that the page showed.
3. The criteria of step 7, from `src/core/paper_evidence.py`, which the page uses as well: trading days; complete trades that match (R93); no difference without an explanation, with a comparison that is up to date; no open incident of the strategy or of the whole paper account; the newest drift check as expected, which covers the fall, the number of trades and their cost, and no open prompt.
4. The backtest of the release gives the same result with the settings of the live account.
5. No second fund of the same group in the live account, and no position that the new release would not look after.

A difference counts as explained if its incident was marked as solved, so that one explained case does not block a release for good.

*Size at the start.* The portfolio file always holds the full weight. `live.py` itself trades `weight x promotion.live_start_share` as long as the entry does not name the release under `full_weight_release`. So each newly promoted release starts small, also one that replaces another, and a forgotten step can only make it smaller. The weight that counts is recorded with each day as before, so the comparison and the drift check need nothing new. `start_share` and `matching_trades` in the entry change both settings for one strategy.

*Full weight.* When enough live trades match and no difference is open, the trading page offers it. Adam confirms while the strategy is paused, and it counts from the next start, like any change of weight. Without the evidence the page refuses.

*Pages:* "Promote to live" with the criteria, the likely date and the state of both switches; the live release beside the one on paper; the start size with its progress on the trading page of the live account. Figures of the two accounts are never added together.

*As built in tasks 31 and 32:*

- "Promote to live" is reached from the releases on the Strategies page and from the steps of a strategy. It shows what the dry run of the command says, and judges nothing itself. The question before it asks for a tick that this is real money.
- A comparison can find a difference on a day that is no longer looked at for the incident report. Such a difference becomes an incident as well, without a report of that day, because only a solved incident ends its block. Differences marked as solved no longer count on the Overview.
- The end-to-end test found that no release could be repeated after its first morning on paper. The morning run adds the column `synthetic` to stored prices, and the hash of a backtest covered it. `bars_hash()` in `src/core/bar_checks.py` counts the column only where it marks a bar.
- After a split IBKR's older prices change, so a backtest from before it cannot be repeated. The release must be tested and promoted again, and its paper step starts anew (backlog).
- Proven with two trading processes, each with its own simulated broker: right sizes at the same signals, full weight after a matching trade, and a kill switch that closes only its own account.

**Design of the comparison with holding (R80).** For the days of a result: the traded symbol bought with everything at the first open and held, or the symbols of a list in equal parts, in the currency of the switch, without costs, beside cash at `backtest.cash_rate_pct`. It is worked out from the stored prices by `src/backtest/holding.py` when a run is saved, and stored with it, so that a later change of prices does not alter it.

- For each strategy: its traded symbols, not those that it only reads. For the whole portfolio: each strategy's weight in the holding of that strategy, and the rest as money without interest.
- Bought at the open of the first day in parts of shares. A symbol without a bar on that day is bought at its first later open, and its part is money until then. A day without a bar keeps the last close. Prices are changed into pounds or dollars at the rate of each day, as the backtest does.
- Table `backtest_holding`: run, strategy (empty for the portfolio), day, currency, value. The figures (return, Sharpe, largest drawdown) are calculated from it with the function of the strategy's own figures. Those of the whole run are kept in `backtest_holding_figures`, because the pages cannot call that function. `period_figures()` gives those of any part of the period, such as the unseen days.
- Cash grows by the calendar days at `backtest.cash_rate_pct` a year. It has no Sharpe ratio, because it does not swing.
- Not for the tries of a search, which save no run, and not for `replay`. A repeated run is not compared by it, because it follows from the prices alone.
- The pages say that dividends are not counted, on either side.
- The warning: "It made less than holding KO", with whether its largest drawdown was smaller. A lower return with much smaller falls can still be a good strategy, so it is a warning and no pass mark.

**Design of the signals that would differ (R90).** The comparison of two providers gets the choice of a saved strategy. `research.py signal-differences NAME --providers A,B` works out for both, over the days they share, on which days each rule was true (the calculation of the preview) and lists the days on which they differ.

**Trying ranges** runs the full backtest for each combination. A daily strategy over ten years should take well under 30 seconds, so 200 combinations are a matter of minutes to an hour, depending on the PC. Measured in task 5: 3 to 4 seconds for ten years, so 200 combinations take about 12 minutes on one core.

**Portfolio file**

```yaml
# Written by the dashboard. Changes by hand are checked at the next start.
strategies:
  trend_ko:                               # name of a release
    weight: 0.10
    drift_action: alert                   # or automatic. Everything else about it is in its release
risk: {daily_loss_limit: 2000}             # in GBP
```

It is merged into `SystemConfig` at load, so the code behind it keeps reading `execution.*`, `capital.*` and `risk.*`.

**As built in task 15:**

- `src/core/portfolio.py` reads and checks it, for `live.py`, `research.py` and the dashboard. `storage.portfolio_file` names it. Without that setting all stays in the config file, which the tests and the dry run use. `drift_action` comes with task 19a, because no code reads it before.
- `config/portfolio_paper.yaml` is in the repository, with the limits that stood in `config.yaml`. The live one is a template.
- Limits that it may hold: the equity to start with, daily loss, kill switch level, largest position, amount and shares of one order, share of one symbol, foreign currency, and the 2% entry limit. The last one is part of releases: after a change they open nothing until `recheck`, and the page has to name them before it is saved (R55, tasks 17 and 28).
- `live_state.sqlite` version 5 remembers for each strategy the weight and limits of its last start. A strategy that a normal shutdown or a crash left active is paused if they changed. One that Adam or a fault had stopped takes them over.
- Limits are shared by strategies on the same symbol, and by all of a market if there is a limit on foreign currencies. Such strategies now wait for those further up in the file, until two minutes before the deadline. Before, universe strategies and late bars could overtake. The backtest went through single-symbol strategies first and now keeps the order of its list.
- Buys that wait for the money from sells follow after the open, as soon as each strategy's sells have filled. The order of the file does not hold for them.

**As built in task 16:**

- Each start of `live.py` writes a new token to `.live_state.token` beside its state database, readable by the owner only, and removes it at the end. Every request needs it, also `live.py flatten`, `reduce` and `resume`. On Windows the rights of the folder decide who can read it.
- Pausing withdraws working entries and leaves stops, targets and the closing rule. If TWS does not confirm in time, the answer says for which symbols, and Atlas repeats it at the next connection or start.
- A strategy stopped after errors is built anew from its release when Adam starts it again, without a restart of `live.py`. From the third time the answer asks for the confirmation that the cause is solved. The process still runs the code it started with, so a corrected strategy is a new release and needs a restart.
- Fixed on the way: an orderly shutdown changed "stopped after errors" to "paused by the shutdown", so the next start would have started the strategy without Adam.
- A strategy is removed only when it holds nothing. "Resume" brings it back until the portfolio file no longer names it.
- The state names the connection to IBKR and since when. After a lost connection the saved stop reason names the run that is missed. The next runs come from the clock, so a holiday later than today can still be among them.

**As built in task 16a:**

- One module takes over differences for all three checks (`outside_changes.py`). A difference becomes a trade, so profit, equity and a restart agree. Before, an adopted position had an entry price of 0, and a closed one left no trade.
- The config files had `reconciliation_policy: halt_and_alert`, so in practice a start with a difference was refused, while the check during trading took over. They now say `auto_adopt`, as R91 decides. The other value still exists, and now holds during trading as well.
- IBKR's executions give the price if they add up to the difference. A new position without a strategy counts with its cost at IBKR. Else the last known price counts, and the trade waits for the real one: `python live.py price`, or the API. All results that follow are then worked out again. For shares from a split the price is 0.
- Fixed on the way: a difference was not noticed at a start if any strategy had ever closed that symbol through a check. If two strategies held opposite sides, or more had been bought than held, the shares were wrong. After three checks without an answer the comparison stopped for good.
- A dry run compares nothing (R34).
- The pages of tasks 17 and 23 show the last check, the last difference, and trades without a price.
- `live_state.sqlite` is version 6 (`price_unknown`, `outside_executions`).

**`strategy_registry.sqlite`:** built strategies with all their versions (`strategy_definitions`), next to the runs and releases made from them. **`dashboard.sqlite`:** `wishes` (R61), `jobs`, `promotions`, `config_changes`, `actions`, `incidents`, `drift_answers`, `reference_runs`. Nothing that trades reads it.

**Clean-up (6.2e):** orders, fills, signals, equity, risk events, promotions and incidents are kept for good. Old logs, stopped jobs and database backups follow a set age. Runs behind a promotion or a reference are never removed.

## 12. Safety

- The dashboard has no way to send an order. Close and reduce go through the API into `PositionCommandHandler` and the risk gate, as today.
- The rule that only tested strategies trade is enforced by `live.py`, not by the dashboard. A fault in the dashboard or a file edited by hand cannot get around it.
- Everything that `live.py` must do differently is built and tested before a page uses it.
- Amounts are read and shown as stored. Settings are read as `Decimal` and checked by `SystemConfig`.
- Live mode stays off in two places until Adam changes the config by hand (R23, R33). During the paper phase Claude never sets either.

## 13. Tests

- **Builder:** every component against values worked out by hand, and against the same formula in pandas; no component changes its past values when later bars are added; random definitions give the same trades twice, and the same trades in the backtest and through `live.py` with the simulated broker; the text describes every part of the definition.
- **Unit:** every check of section 9 with a prepared database; measures against figures worked out by hand; portfolio file with bad, doubled and foreign entries; each security rule, including a request from another site.
- **End to end with the simulated broker:** through `dashboard.py` in a real browser (Playwright): build a strategy, backtest, promote, start paper, run a morning, see signal, order and fill, pause, change a weight, restart, kill switch.
- **Cannot be bypassed:** a run with a missing stage, and a portfolio file with an unknown release or with parameters written in by hand. `live.py` itself must refuse each. The strategy-backtest plan tests the rest.
- **Score, flag and drift check:** simulated strategies with and without an edge pass, fail, are flagged and lead to prompts about as often as `recommendations.md` states. With "alert only", nothing changes an order, a size or a state. With "automatic", half size, its end, and the pause come at the right close, also after a restart and after days off. One lone good setting among bad ones is always flagged.
- **One candidate:** the full cycle and the same steps run one by one give the same fingerprints and results. A step on other numbers, symbols or costs makes `promote` refuse. The orders of a release in `live.py` with the simulated broker are those of its backtest.
- **Another symbol:** London and New York with their different closing times, holidays on one side, the clock change, and a missing bar. No decision may see a bar that had not closed.
- **Import:** real sample files of each provider, and the faults of D19, each of which must stop with a clear message.
- **Restart:** from the dashboard, after a crash in the middle of an order, and after a trade by hand in TWS: checked against IBKR before any strategy runs, and only the affected strategies paused.
- **Databases:** R92.
- **Downloads:** one that runs beside a trading process, and one after a crash. Neither changes the trading databases, and the next start still reports the crash.
- **Errors and removal:** a strategy that fails three times with an open position, started again by Adam; removing a strategy with a position is refused.
- **Differences in position:** the same case at a start, after a reconnection and while running gives the same result, also with two strategies in one symbol.
- **Two accounts:** two trading processes with two simulated brokers at once. One kill switch must not touch the other. A paper config connected to a live account must stop.
- **Windows:** starting, stopping and finding processes again, and log rotation at midnight, run on Adam's PC, because they behave differently there. The other tests run on Linux as well (R82).
- **Paper TWS** (`requires_tws`): start from the dashboard, one share in and out, pause, stop, kill switch.
- **Speed:** a page with 20 strategies and three years of history in under a second.

## 14. Tasks

**Stage 0: ground work**

- [x] 1. `[opus]` Own files per account, own logs, locked price files, unused tables removed, the test that every table is filled, downloads with their own client ID that leave the trading databases alone. R14, R34, R36, R37, R92. *Built. `rebalance_cycles` and its monitor went with live_state version 3 of the strategy backtest plan. `signal_audit` goes with the next version of `audit.sqlite`*
- [x] 2. `[sonnet]` Tests stop writing into the real `research/` and `logs/` folders (backlog), so that pages show no invented results

**Stage 1: build and research** (after the strategy backtest, stages 1 and 2)

- [x] 3. `[sonnet]` `dashboard.py`, application, layout, own database, security of the pages. R1 to R6, R39, R40, R42, R43, R82
- [x] 4. `[opus]` Components, definition, and the two classes that trade it. Critical, because they decide what is traded. With another symbol in conditions, in the backtest and in `live.py`. Commands to list, check, save and describe. R60, R62, R63, R83, R104, R105. *Built. `tests/e2e/test_other_symbols.py` compares live and backtest across holidays of one market and both clock changes. Atlas decides in the morning of the day, so the sessions of earlier dates are exactly those that had closed in the other market (`tests/unit/core/test_markets.py`). A ranked list cannot name another symbol yet*
- [x] 5. `[opus]` Same trades in the backtest and through `live.py`; time of one run measured. R60. *`tests/e2e/test_built_strategies.py`. Ten years of one daily strategy take 3 to 4 seconds in the cloud*
- [x] 6. `[sonnet]` Jobs: queue, progress, stop, recovery. R7, R8
- [x] 7. `[sonnet]` Builder: form, checks, text, versions, templates, wishes. R56, R57, R59, R61
- [x] 8. `[sonnet]` Import by provider, prices kept apart, comparison of providers. R88 to R90. Then the Data and Strategies pages, preview on the chart. R9, R14, R58
- [x] 9. `[sonnet]` New backtest and Result pages. R10, R11, R67, R68
- [x] 10. `[sonnet]` Compare and reference runs. R12
- [x] 11. `[opus]` Candidate and fingerprint through all steps, search and walk-forward on the live rules. An error here would falsify every later result. R64, R70, R71, R84, R96
- [x] 11a. `[sonnet]` The other single steps, the full cycle, and their pages. R13, R85 to R87, R95, R96
- [x] 12. `[opus]` Confidence score, overfitting flag, comparison with holding the fund. They decide what may trade. R76, R77, R80
- [x] 13. `[sonnet]` The path of section 7 on the Strategies page, criteria from the config, strategies set aside. R69, R74
- [x] 14. `[opus]` End to end in a browser, review. **Adam can build, test and compare strategies from here on**. *Run in Chromium against the real `dashboard.py` and `research.py`, with ten years of made-up daily prices and the standard config: build, preview, backtest, single steps, search, full cycle, promotion by command, set aside, compare, reference, London and New York together. One full cycle with 20 combinations took 70 seconds on 4 cores*

**Stage 2: promotion to paper** (after the strategy backtest, stage 3)

- [x] 15. `[opus]` Portfolio file, its merge into the config, the check at start for changes without a pause, and the order of strategies. R30, R55, R66, R99
- [x] 16. `[opus]` API of `live.py`: token, state, connection, pause, resume, remove, stop, start again after errors. R28, R29, R41, R65, R97, R98, R100
- [x] 16a. `[opus]` Check at each start, after a reconnection and while running, all handled alike: pause after a difference, positions without a strategy, unknown prices, result in the API and on the page. R91
- [x] 17. `[opus]` Promote page, recheck, start and stop of paper trading, kill switch button. R15 to R27, R33
- [x] 18. `[opus]` Telegram in `live.py` and the 11 calls. R44, R47
- [x] 19. `[sonnet]` Summaries and the alert for a dead process. R45, R46
- [x] 19a. `[opus]` Drift check in `live.py`, prompts and answers, and the automatic version. It is here so that it runs from the first paper trade. R73, R94, R101, R103
- [ ] 20. `[opus]` End to end, then paper TWS. **A strategy goes from research to paper trading**
  - [x] With the simulated broker: `tests/e2e/test_from_idea_to_paper.py`, only through the pages, over three days
  - [ ] Paper TWS: `tests/e2e/test_paper_dashboard.py` (one morning), and `test_paper_tws.py` again on this branch

**Stage 3: trading pages**

- [x] 21. `[sonnet]` Measures, Overview, Strategies and Strategy pages, switch to USD. R48, R49, R68
- [x] 22. `[sonnet]` Signals and orders, with log lines. R36
- [x] 23. `[opus]` Margin, cash and account value from IBKR in the state API. R75
- [x] 24. `[sonnet]` Risk and capital page
- [x] 24a. `[sonnet]` Currency page: what is used of pounds and dollars. The conversion order comes from the trading thread, `[opus]`, after Adam has approved its plan
- [x] 25a. `[sonnet]` Comparison with the backtest by itself, progress of the paper step. R50, R93
- [x] 25b. `[sonnet]` Drift page, live against expectation, correlation. R51, R96, R102
- [x] 27. `[sonnet]` Incident reports. R52 to R54
- [x] 28. `[opus]` Settings: weights and limits only while paused, apply, undo. R31, R32, R66
- [x] 29. `[sonnet]` Logs, database viewer, clean-up
- [x] 30. `[opus]` End to end, review, rules, roadmap and requirements updated

**Stage 4: paper and live together**

- [x] 31. `[opus]` Two accounts at once, promotion from paper to live with the criteria of the paper step, both switched off by default, and the smaller size at the start. R23, R33, R38, R72, R81
- [x] 32. `[opus]` End to end with two simulated brokers, full review. Only Adam decides about live. *`tests/e2e/test_paper_to_live.py`. Adam allowed live mode for this test alone, against the simulated broker (31 December 2026)*

## 15. Choices

Adam approved the recommendations on 30 December, except for I.

| # | Choice | As approved |
|---|---|---|
| A | First set of components | The table in section 6. Adam names what is missing for the first strategies |
| B | How a changed weight or limit is applied | By one button that restarts trading on that account in about a minute, outside the time around the morning run |
| C | Regression test | Reference runs (R12): mark good runs once, and one button repeats them all and lists every difference |
| D | Where Telegram comes | In stage 2, together with the first unattended paper trading |
| F | What the overfitting flag does | A flagged setting cannot be promoted. The search proposes a neighbouring one that is stable |
| G | Two strategies that want different funds on the same index | The second is refused when it is promoted, with the name of the first. It can be tested and promoted on the fund already in use |
| H | Prices of other providers in trading | Import files for research now, and trade on IBKR's prices. Databento has no London funds, so it cannot supply CSPX, VUAG or VUSA. A direct connection follows when Adam has a feed that covers what is traded |
| I | When a strategy gets worse | **Changed by Adam:** a prompt to look, and Adam decides. For each strategy it can be set to automatic instead: half size, then pause (R103). The default is alert only |
| J | Positions differ from IBKR at a start | Take over IBKR's figures, pause only the strategies concerned, and alert. The others trade |

**Decided by Adam:** strategies are built from components; weights and limits change only while the affected strategies are paused; only what was tested may trade; walk-forward is required after a search over ranges; paper trading is always required before live; totals and limits in GBP, with a switch to USD; one score on all unseen data; the number of paper trades follows from the strategy's own backtest (R93); conditions on another symbol; every step alone or the full cycle; both extra charts (E); one fund per index; bar checks; every result beside holding the fund; size at the start of live trading and the number of matching trades as settings. Deferred by Adam: alerts from outside the PC, backups elsewhere, dividends, delisted shares.

## 16. Risks

- **The rule for releases is strict.** After a correction to shared code, no release opens positions until it is checked again. R18 warns beforehand, and one button repeats the tests.
- **The fingerprint does not cover all of Atlas.** A change to order handling in `live.py` can change trading as well. Reference runs (R12) and the nightly comparison (R50) are there to show it. Before live trading, a separate copy of Atlas for trading should be considered, so that work on the code cannot reach the live account.
- **Prices can differ between backtest and live** if IBKR corrects a bar later. R50 will report some differences that are not faults.
- **The PC is a single point of failure.** If it is off, stops and targets stay at IBKR, but nothing else runs and no alert is sent. Adam accepts this for now. Live trading is meant to move to a server later.
- **The builder has limits.** Some ideas will need a new component first. That is by design (R61), and the first weeks will show which ones matter.
- **Trying many combinations finds luck.** The flag, the score and its stricter mark for each version are the defence. They cannot be perfect: a strategy with a small real edge often fails for lack of evidence, and about 1 worthless one in 20 passes.
- **A lost edge shows late, and with "alert only" nothing stops the strategy until Adam does.** Of strategies whose Sharpe fell from 1 to 0, the first prompt reaches 19 in 100 within half a year and 49 in 100 within a year. If the strategy starts losing (Sharpe -1), 41 and 80 in 100. Strategies that still work also lead to a prompt about once in four years each, so with 15 strategies about four times a year. At 10% volatility the first prompt comes at a fall of about 11% of the strategy's capital and the second at about 20%. With a weight of 10% that is 1% and 2% of the account. The daily loss limit and the kill switch still act by themselves. For a strategy that starts losing (Sharpe -1), the automatic version cuts the average loss over three years from 30 to 13% of its capital. A strategy that still works then earns 28 instead of 30% in three years, and 6 in 100 are paused by mistake.
- **Conditions on another symbol can look into the future** if a closing time is wrong. R83 and its tests are there for that.
- **Imported prices differ from IBKR's** in adjustment and closing price. That is why the last test runs on IBKR's (R90).
- **This is a large feature.** Each stage is usable by itself and can be merged and used before the next one starts.
