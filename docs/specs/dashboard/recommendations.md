# Recommendations beyond the old documents

Status: answered by Adam on 29 December 2026 and now in `spec.md`, whose text counts where the two differ.

| # | Adam's answer | In `spec.md` |
|---|---|---|
| R1, R7, R8 | Accepted. The comparison with holding the fund is always shown | R77, R79, R80 |
| R2 | 10 complete trades for daily strategies, 3 for weekly ones | section 7, R50, R72 |
| R3 | Share and number of trades are settings | R81 |
| R4 | Asked what changes. In the plan as recommended | R73 |
| R5 | Only one contract at a time for each unique instrument | R78 |
| R6 | Agreed, but deferred. Live trading will move to a server in the long run | `docs/backlog.md`, R82 |
| R9, R10 | Deferred until there are better data feeds | |
| R11 | Expects a sweep to recognise erratic results around the best setting as overfitting | R76, moved to the first version |

## Evidence

**Pass marks (R1).** Simulated daily returns, independent and normal, 15% volatility. "Search" is the best of 100 settings whose results are correlated at 0.7. "Current" is walk-forward efficiency of at least 0.5 (5 windows on the first 70%), Sharpe above 0 on the last 30%, at most 35% lower than on the first 70%, drawdown at most 1.5 times. "Pooled" is one test: 95% confidence that the Sharpe over all unseen days (walk-forward windows and the last 30%) is above 0. Share of strategies that pass:

| History | Search | True Sharpe | Current | Pooled 95% |
|---|---|---|---|---|
| 5 years | no | 0 / 0.5 / 1 | 9 / 28 / 49% | 6 / 25 / 62% |
| 5 years | yes | 0 / 0.5 / 1 | 3 / 9 / 18% | 5 / 24 / 59% |
| 10 years | no | 0 / 0.5 / 1 | 11 / 36 / 62% | 5 / 38 / 85% |
| 10 years | yes | 0 / 0.5 / 1 | 3 / 11 / 26% | 5 / 40 / 86% |

The 35% rule compares with the best result of the search, which is inflated by luck, so it rejects good strategies too. Real returns have fatter tails and strategies with few trades carry less information, so the real figures are worse for both. Walk-forward stays required: it supplies most of the unseen days.

**Several versions (R1).** 10 years, no search, the best of N versions on the first 70% goes on, the last 30% has to be positive. Share that passes with a fixed 95%, and with 100% minus 5% divided by N:

| Versions | True Sharpe | Fixed 95% | 5% divided by N |
|---|---|---|---|
| 3 | 0 / 0.5 / 1 | 11 / 56 / 94% | 5 / 38 / 88% |
| 10 | 0 / 0.5 / 1 | 17 / 71 / 96% | 2 / 37 / 88% |
| 30 | 0 / 0.5 / 1 | 27 / 77 / 95% | 2 / 33 / 87% |

**Overfitting flag (R11).** 10 x 10 settings, 7 years, two degrees of likeness between neighbours. Flagged if the neighbours reach on average less than 60% of the best, or one loses money: a surface that is good everywhere 0 to 2%, a broad hill 0 to 6%, one lone good setting 100%, no edge at all 30 to 80%. At 70% the first two rise to 17 and 26%, so 60% is the default.

**Paper period (R2).** The Sharpe of a strategy with a true Sharpe of 1, measured over 30 days, has a standard deviation of 3.0 and is negative in 37% of cases. 30 trading days hold about 6 runs of a weekly strategy.

**Drift watch (R4).** `DriftMonitor` measures the spread between groups of 5 trades but compares it with the result of all trades. In a simulation (Sharpe 1, 20 trades a year) a strategy that lost its edge completely reached "pause" in 5% of cases after 20 trades and 0.1% after 50. It also builds one equity point per trade and annualises it as bars, by default 5-minute bars, so its Sharpe is not comparable with the backtest's.

The new watch, with limits set for a year of daily looks at a strategy with a Sharpe of 1: warned 5% and paused 1% if it still works; 18 and 6% if the Sharpe fell to 0; 48 and 24% at -1; 81 and 57% at -2; almost always at -4. A plain daily 1% limit would pause 8% of healthy strategies in a year.

**Exposure (R5).** Gate 6 adds up exposure per symbol. VUAG, CSPX and VUSA are three symbols and may hold 30% each.

**Outages (R6).** The `live_state` copy is made with each heartbeat and only the newest few are kept, on the same disk, so they reach back minutes. `audit.sqlite` and `strategy_registry.sqlite` are not copied. No alert can leave the PC when the PC is off.

**Data (R7).** `DailyRunner` checks that the last session is there and that prices are finite and positive. Gaps, jumps and high below low pass.

**Dividends and delisted shares.** IBKR's `TRADES` bars are adjusted for splits, not for dividends. Universe files are fixed lists of today's symbols.

**Paper fills (R3).** IBKR: fills come from the top of the book, stops are always simulated, auction orders are among the unsupported types.

## Recommendations

| # | Change | Effort | When |
|---|---|---|---|
| R1 | One score over all unseen days, 95%, in place of the three marks, which stay visible as warnings. The bar rises with each version of a strategy checked on the same period. At least 30 closed trades in the unseen days, else "not enough evidence" | small | first version, before the first promotion |
| R2 | Paper is judged on whether it does what the backtest does on the same days: signals, orders, fills. 30 trading days and 3 complete round trips instead of 10 closed trades. No profit mark | medium | first version |
| R3 | Live starts at a quarter of the weight. The full weight needs 10 closed trades that match, and Adam's click | small | with live |
| R4 | Drift watch rewritten: result and drawdown against the range from reshuffled backtest days. Warn outside 95%, pause outside 99%. No automatic closing | medium, replaces task 25 | first version |
| R5 | One limit per group of symbols that hold the same thing, set in the list of instruments, beside the limit per symbol | small, critical code | before several strategies trade |
| R6 | A ping to an outside service after each morning run and in the evening, which alerts when it is missing. Daily copy of all three databases to a second place, and a restore test | small | before unattended paper trading |
| R7 | Checks on bars before a strategy sees them: missing days, large jumps, impossible bars, difference from stored history. The strategy skips the day and Atlas alerts | medium, critical code | before unattended paper trading |
| R8 | Every result beside simply holding the same fund and beside cash | small | first version |
| R9 | Dividends in results | medium | later |
| R10 | Universe lists with the members of each date, which needs bought data. Until then a warning on universe results | large | later, warning now |
| R11 | Automatic choice of settings whose neighbours also work. `sensitivity.py` measures it already | medium | later, shown now |
