# Prediction-market-analysis (pma) integration

The bot can optionally use historical data from [Jon-Becker/prediction-market-analysis](https://github.com/Jon-Becker/prediction-market-analysis) for calibration, strategies, and backtesting. The bot does **not** depend on the pma repo code; it only reads Parquet files produced by pma (or the pre-collected dataset) using pandas/pyarrow.

## Setup

1. **Get pma data** (one of):
   - **Pre-collected dataset:** Clone the [pma repo](https://github.com/Jon-Becker/prediction-market-analysis), then run `make setup` to download and extract the dataset (~36GiB) into `data/`.
   - **Collect yourself:** Clone pma, run `make index` and select the Polymarket indexer. Data is written to `data/polymarket/` (markets/, trades/, blocks/).

2. **Point the bot at the data:**
   ```bash
   export POLYMARKET_PMA_DATA_DIR=/path/to/prediction-market-analysis/data/polymarket
   ```
   Or add to `.env`:
   ```
   POLYMARKET_PMA_DATA_DIR=/path/to/prediction-market-analysis/data/polymarket
   ```

3. **Install optional deps** (needed only when using pma data):
   ```bash
   pip install pandas pyarrow
   ```

If `POLYMARKET_PMA_DATA_DIR` is unset or the directory is missing, the bot runs as before with no pma features.

## What the bot uses from pma

| Feature | Use |
|--------|-----|
| **Markets Parquet** | `get_markets_df()`, `get_resolved_markets()`, `get_market_volume_liquidity(condition_id)` for filtering and volume/liquidity. |
| **Trades Parquet** | `get_historical_trades(since_ts, until_ts)` for trade flow; optional future use for per-token price history when mapping is available. |
| **Blocks Parquet** | Joined with trades to get timestamps. |
| **Historical Brier** | When pma provides resolution outcomes, `get_historical_brier_for_market(condition_id)` can gate trades in risk (currently returns `None`). |

Schema reference: [pma docs/SCHEMAS.md](https://github.com/Jon-Becker/prediction-market-analysis/blob/main/docs/SCHEMAS.md).

## Strategy hooks

- **Mean reversion / momentum** use a single API `get_price_history_for_token(token_id, history, pma_data_dir)` from `bot.pma_reader`. Today they use JSON history only; pma could augment when asset_id → token_id mapping exists.
- **Risk** accepts an optional `historical_brier` in `approve_trade()`; when pma data is set, the bot passes `get_historical_brier_for_market(condition_id)` so trades can be skipped if historical calibration is poor (once outcome data is available).

## Backtesting

Run the backtest script with pma data:

```bash
export POLYMARKET_PMA_DATA_DIR=/path/to/data/polymarket
python backtest_pma.py --probs probabilities.json --bankroll 1000
python backtest_pma.py --out backtest_results.json --max-snapshots 100
```

This loads pma markets, builds snapshots by `_fetched_at`, and runs `generate_signals()` on each snapshot. Results can be written to JSON with `--out`.

## Data layout

The bot expects the standard pma Polymarket layout:

```
data/polymarket/
  markets/   # *.parquet (id, condition_id, question, outcome_prices, volume, liquidity, closed, ...)
  trades/   # *.parquet (block_number, maker/taker amounts, ...)
  blocks/   # *.parquet (block_number, timestamp)
```

No code from the pma repo is imported; only the Parquet schema and directory layout are assumed.
