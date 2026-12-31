# Importing prices

`research.py ingest` imports price files of other providers: CSV, TSV, Excel (`.xlsx`) and Parquet.

## Where the prices are stored

IBKR's downloaded prices stay in the historical data folder. Every other provider has a folder of its own there,
`providers/<provider>/`, with its own bars and `metadata.sqlite`, so prices of two providers are never mixed.
`live.py` and the backtests read IBKR's folder. `ingest` never writes to it.

## Look first, then import

`--preview` shows what was understood and writes nothing. Its exit code is 0 if the file could be imported and 1 if
not. `--json` answers with one JSON object.

### Databento

```
python research.py ingest --file SPY.ohlcv-eod.csv --symbol SPY --bar-size "1 day" --preset databento --currency USD --official-daily --preview
python research.py ingest --file SPY.ohlcv-eod.csv --symbol SPY --bar-size "1 day" --preset databento --currency USD --official-daily
```

- The provider is `databento` unless `--provider` names another.
- Raw files with whole numbers are divided by 1,000,000,000.
- Daily bars stamped at midnight UTC need `--official-daily`. Give it only for the exchange's official daily bars,
  such as `ohlcv-eod`. The `ohlcv-1d` bars are cut at midnight UTC and include trading outside the session.
- Databento does not adjust for splits. Enter them with `--split 2024-06-10:10` (ten new shares for one old,
  repeatable) or `--splits splits.csv` (columns `date`, `ratio`).
- A file with several symbols needs `--file-symbol`.

### A CSV of another provider

```
python research.py ingest --file spy.csv --symbol SPY --bar-size "1 day" --provider yahoo --currency USD --preview
```

A European file with semicolons, decimal commas and dates such as `02/01/2024`:

```
python research.py ingest --file cspx.csv --symbol CSPX --bar-size "1 day" --provider mybroker --currency GBP --delimiter ";" --date-order dmy --preview
```

- For a symbol in `execution.listings`, `--currency` and `--exchange` are those of the listing. Another currency is refused.
- Columns are recognised by their usual names. Name others with `--timestamp-col`, `--open-col`, `--high-col`,
  `--low-col`, `--close-col` and `--volume-col`.
- With an adjusted close and a close, open, high and low are adjusted by the same factor.
- Intraday times without an offset need `--timezone`.
- Stored bars stay as they are unless you give `--merge` (other days only) or `--overwrite`.

The import stops, and writes nothing, if a bar would be dropped, the unit or the currency is unclear, the dates can
be read in two ways, or daily bars of a stock are on a weekend. A price jump that remains is reported, not refused.

## Compare with IBKR

```
python research.py compare-providers --symbol SPY --with databento
```

It shows the days that only one provider has, the differences of the close, and a constant factor, such as a missing
split would give.

To see on which days the rules of a saved strategy would have been true on one provider's prices only:

```
python research.py signal-differences my_strategy --providers ibkr,databento
```

The Data page shows both comparisons.

## Files imported before providers were separated

Earlier imports went into IBKR's folder. Nothing is moved automatically. To list them:

```
python -c "import sqlite3, sys; print(sqlite3.connect(sys.argv[1]).execute(\"SELECT symbol, bar_size, import_source_label, import_filename FROM download_state WHERE source = 'user_import'\").fetchall())" <historical data folder>/metadata.sqlite
```

To replace such bars with IBKR's, delete the symbol's folder of that bar size, run `research.py reconcile-metadata`,
and download again. Then import the file with `--provider`.
