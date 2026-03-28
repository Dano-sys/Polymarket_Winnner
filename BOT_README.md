# Polymarket Bot — Quick Start

**Goal:** As many profitable trades as possible, as fast as your settings allow, **while following the rules** (EV, Kelly, risk limits, Brier, liquidity, etc.). No one-trade mode by default — the bot keeps scanning and trading whenever signals and risk approve.

One pipeline: **Scanner** → **Signals (EV+Kelly + optional strategies)** → **Risk** → **Execute (paper or live)**. Everything runs in a single loop; one command starts it.

**All settings** can be configured via **environment variables** (see [Environment variables](#environment-variables-all-settings) below). Copy `.env.example` to `.env` and set values; the bot loads `.env` automatically via python-dotenv.

## One command to run (fluid, no parts)

**Single entry point** — no separate scan/setup steps. Install once, then start:

```bash
pip install -r requirements.txt
cp .env.example .env
# Edit .env: for live set POLYMARKET_LIVE=1 and POLYMARKET_PRIVATE_KEY=0x...
./start.sh
```

`start.sh` loads `.env` and runs the bot: **live** if `POLYMARKET_LIVE=1` and `POLYMARKET_PRIVATE_KEY` is set, otherwise **paper**. The bot starts immediately and runs the scan → signals → risk → execute cycle every `POLYMARKET_INTERVAL` seconds (default 5).

**Or run Python directly:**
```bash
python run_bot.py              # paper (default)
python run_bot.py --live       # live (requires POLYMARKET_PRIVATE_KEY in .env)
python run_bot.py --test       # one-cycle test: paper + verbose + WebSocket (no live key needed)
```

**Run and monitor in paper:** Leave the bot running in paper mode; it logs every cycle and, by default, prints a **PAPER MONITOR** status line every 12 cycles (~1 min at 5s interval): balance, positions count, total trades, elapsed time. Set `POLYMARKET_STATUS_EVERY=0` or `--status-every 0` to disable; use a smaller number (e.g. `6`) for more frequent status. Stop with Ctrl+C to see the full paper summary.

**Run on machine startup:** Use the example systemd unit so the bot starts at boot and restarts if it exits (see `polymarket-bot.service.example`).

### WebSocket tuning (fast by default)

WebSocket is on by default for fast book updates. You can tune it via env (defaults are already fast):

| Env | Default | Description |
|-----|---------|-------------|
| `POLYMARKET_WS_PING_INTERVAL` | 5 | Seconds between PINGs (keepalive). |
| `POLYMARKET_WS_RECONNECT_INTERVAL` | 60 | Seconds before reconnect to refresh token list. |
| `POLYMARKET_WS_RECV_TIMEOUT` | 1.5 | Recv timeout (s); lower = faster reaction to disconnects. |
| `POLYMARKET_WS_MAX_SUBSCRIBE` | 200 | Max token IDs in one subscription. |

Use `--no-ws` to disable WebSocket and use REST only.

### Before first run (checklist)

| Step | What to do |
|------|------------|
| **1. Env** | Copy `.env.example` to `.env` and set at least `POLYMARKET_PROBS` path (default `probabilities.json`). |
| **2. Live only** | Set `POLYMARKET_LIVE=1` and `POLYMARKET_PRIVATE_KEY=0x...` (64 hex chars after 0x). Wallet needs USDC on Polygon for live orders. |
| **3. Probabilities** | Add your probability estimates so the bot can trade: copy `probabilities.example.json` to `probabilities.json`, then add `token_id` or `condition_id` → `p` (0–1) for markets that pass the scan. Without this, you get **no EV+Kelly signals** (bot will log a warning). Get token IDs from `python scan_markets.py --min-depth 50 --max-spread 2.0`. |
| **4. (Optional) Kill switch** | To stop the bot immediately without Ctrl+C, create the file: `touch /tmp/polymarket_bot_kill`. The bot checks this every cycle and exits if the file exists. |

## How to get p (probability estimates)

**p** is your estimated probability (0–1) that the YES outcome happens. The bot uses it for **EV = p − price** and Kelly sizing; it only trades when EV > 0.

**1. Where to put p**

- File: **`probabilities.json`** (or path in `POLYMARKET_PROBS`).
- Keys: **token_id** or **condition_id** for each market.
- Values: a number between 0 and 1 (e.g. `0.65` = 65% you think YES).

Example:

```json
{
  "1234567890abcdef...": 0.55,
  "0xabc...condition_id": 0.72
}
```

**2. How to get the IDs**

- Run the scanner and use its output:
  ```bash
  python3 scan_markets.py --min-depth 50 --max-spread 2.0
  ```
  Passed markets are listed with their `token_id`. Use that (or the market’s condition_id from Polymarket) as the key.
- Or use **`--json`** for machine-readable output:
  ```bash
  python3 scan_markets.py --json
  ```

**3. How to get the number p**

- **Manual (recommended at first):** Research each market (news, data, your view) and choose a probability. This is the same idea as Domer/STRATEGY_REFERENCES: “well-researched views,” p = your true probability estimate.
- **Paper testing without real p:** Set **`POLYMARKET_PAPER_DEMO=1`** (or `--paper-demo`). The bot will invent synthetic p for passing markets so you can see EV+Kelly trades in paper mode without filling `probabilities.json`.
- **Memory:** If you set `POLYMARKET_MEMORIES_PATH`, the bot stores pass/skip and can use **stored p** from memory (e.g. from a prior run or a future tool).
- **Future / LLM:** With `POLYMARKET_USE_LLM=1` and an API key, you can later plug in Claude (or another model) to estimate p from market title/description; the wiring in `bot/llm.py` is ready.

**4. Quick test**

```bash
cp probabilities.example.json probabilities.json
# Add one or two real token_ids from scan_markets.py with your p (0–1)
python3 run_bot.py --once --no-extra-strats
```

Or run with **`--paper-demo`** to skip adding p and still see paper trades.

## Fast as possible with WebSocket

Defaults are set for **maximum speed with WebSocket**:

- **WebSocket is on by default** — book data comes from the live WS cache first, REST only as backup. Use **`--no-ws`** to disable.
- **`POLYMARKET_INTERVAL`** default is **5** seconds (same as copy bot) — very fast cycles.
- **`POLYMARKET_LIMIT`** default is **40** markets per scan.
- **`POLYMARKET_MAX_TRADES_PER_HOUR`** default is **60**.

Run: `python3 run_bot.py`. For even faster scans (narrow to top markets by volume), set **`POLYMARKET_OPTIMAL=1`** in `.env`.

## Narrowing markets (easier to maintain, better trades)

Focusing on fewer markets makes the bot easier to maintain and can improve trade quality (deeper books, better p coverage). You can:

| Approach | How |
|----------|-----|
| **Fewer candidates** | Lower `POLYMARKET_LIMIT` (e.g. 25) so each scan considers fewer markets. |
| **Top N by liquidity** | Set `POLYMARKET_TOP_MARKETS=15` (or `--top-markets 15`). After filters, keep only the top 15 by two-sided liquidity. |
| **Curated list only** | Use an **allowlist** file: one `condition_id` or `token_id` per line. Only those markets are traded. Set `POLYMARKET_ALLOWLIST=allowlist.txt` or `--allowlist allowlist.txt`. Copy `allowlist.example.txt` and add IDs from `scan_markets.py --json` or market URLs. |
| **Near 50/50 only** | Set `POLYMARKET_PREFER_50_50=1` or `--prefer-50-50` so only markets with mid in [0.4, 0.6] are kept. |

Example for a narrow, maintainable set: `POLYMARKET_LIMIT=30`, `POLYMARKET_TOP_MARKETS=15`, and optionally an allowlist so you only trade markets you track in `probabilities.json`.

## Optional: Historical data (prediction-market-analysis)

To use [prediction-market-analysis](https://github.com/Jon-Becker/prediction-market-analysis) (pma) Parquet data for calibration, strategies, and backtesting, set `POLYMARKET_PMA_DATA_DIR` to the pma `data/polymarket/` directory (after running pma’s `make setup` or `make index`). The bot then can use historical markets/trades for filtering and optional historical Brier gating; strategies use a single price-history API that can be extended with pma data. See **[INTEGRATION.md](INTEGRATION.md)** for setup and backtest usage.

## Run continuously

By default the bot **runs continuously**: it loops forever, doing one scan → signals → risk → execute cycle every **`POLYMARKET_INTERVAL`** seconds (default 5, like copy bot). WebSocket is on by default for fast scans. Do **not** pass `--once` (or `POLYMARKET_ONCE=1`) if you want it to keep running.

```bash
python3 run_bot.py
# or with env: POLYMARKET_OPTIMAL=1 POLYMARKET_WS=1 python3 run_bot.py
```

To stop: **Ctrl+C**. To run in the background (e.g. on a server):

```bash
nohup python3 run_bot.py >> bot.log 2>&1 &
# or use a process manager (systemd, pm2, etc.)
```

## When does the bot sell? (strategies)

The bot **does** use strategies to decide when to **sell**:

| Strategy | Sells when |
|----------|------------|
| **Mean reversion** | Price has **risen ~7%** above its recent average (e.g. over the last hour). Logic: price overshot up → take profit. |
| **Momentum** | **Reversal** after a run-up: price was rising for several periods then drops. Logic: trend reversed → exit. |
| **EV+Kelly** | **No sell signal.** It only emits BUY when your p vs market price implies positive EV. You hold to resolution or rely on other strategies to sell. |
| **Liquidity rewards** | BUY-only (two-sided limit orders at mid). |
| **New market sniper / Event calendar** | BUY-only in the current implementation. |

So: **sells come from mean reversion and momentum**. They use **price history** (`price_history.json`), which the bot updates each cycle for passed markets. For a SELL to execute you must already have a position in that token (the executor reduces your position on SELL). If you disable extra strategies (`POLYMARKET_NO_EXTRA_STRATS=1`), you get **only EV+Kelly** and the bot will **not** emit any sell signals—you’d hold positions until resolution or add your own exit logic.

## Who sets trade size and amount?

**Kelly and your strategies decide size** — the bot does not force a fixed dollar amount. EV+Kelly uses **Kelly criterion** (bankroll × f\*) so size depends on edge and your `POLYMARKET_KELLY_FRACTION`. Other strategies (liquidity_rewards, mean reversion, momentum, etc.) set their own size from bankroll and rules. Execution always uses **the signal’s size** (`sig.size_usd`). `POLYMARKET_ORDER_SIZE` is only a **fallback** when a signal has no size (rare). **`POLYMARKET_ORDER_SIZE` is a min trade-size floor** (size = max(Kelly, ORDER_SIZE)). To get bigger than $5, set it higher (e.g. 20). So if you see e.g. $5 trades, that’s Kelly’s output for that edge (small f\* → small size); to get larger sizes, use a higher Kelly fraction or you’ll see larger sizes when edge is stronger.

## Run (paper mode by default)

- **Paper mode**: No real orders; virtual balance and positions only. Safe to run.
- **On restart**: Paper state is reset — trades and positions are zeroed, balance returns to `POLYMARKET_PAPER_BALANCE` (or `--paper-balance`). No persistence; each run starts fresh.
- Add your probability estimates in `probabilities.json` (copy from `probabilities.example.json`). Keys = `token_id` or `condition_id`, values = your estimated probability (0–1). Only markets with a key here get EV+Kelly signals.
- Optional: `event_calendar.json` for the event-calendar strategy; `price_history.json` is created automatically by mean-reversion and momentum.

## Options

| Flag | Description |
|------|-------------|
| `--live` | Use live execution (requires `POLYMARKET_PRIVATE_KEY`) |
| `--no-extra-strats` | Only EV+Kelly; disable mean reversion, momentum, sniper, calendar |
| `--interval 600` | Scan every 600 seconds |
| `--limit 100` | Fetch up to 100 markets per scan |
| `--probs path/to/probs.json` | Path to probabilities file |
| `--paper-balance 1000` | Starting balance in paper mode (default 1000 to match live) |
| `--order-size 10` | Fallback order size USD when a signal has no size (Kelly and strategies set size normally) |
| `--min-order 5` | Min trade amount USD; skip smaller (POLYMARKET_MIN_ORDER_USD) |
| `--max-position 50` | Max position USD per market (POLYMARKET_MAX_POSITION_USD) |
| `--min-depth 50` | Min bid/ask depth in USD (default 100; lower to get more passed markets) |
| `--max-spread 2.0` | Max spread as decimal (default 0.10; use e.g. 2.0 so more markets pass) |
| `--once` | Run one scan/signal/execute cycle then exit (for testing) |
| `--one-trade` | (Rare.) Execute one trade then exit. Normal use: leave off so the bot keeps making many profitable trades within rules. |
| `--verbose` | Print full scan (PASS/FAIL + reasons), each signal, risk approval, and execution |
| `--top-markets N` | Among passed markets, keep only top N by **two-sided liquidity** (min(bid, ask) then total depth); 0 = no limit |
| `--prefer-50-50` | Keep only markets with mid in [0.4, 0.6] (symmetric, best execution) |
| `--max-signals-per-cycle N` | Take only top N signals by EV per cycle (0 = no limit); concentrates on best trades |
| `--paper-demo` | **Paper only.** Assign synthetic p to many passed markets so you get multiple EV+Kelly signals (multi-trade, multi-market test until balance deploys). |
| `--paper-demo-markets N` | When using `--paper-demo`, max markets to assign synthetic p (default 15). |
| `--ws` | Use WebSocket book cache (on by default). |
| `--no-ws` | Disable WebSocket; use REST only for books. |
| `--optimal` | Narrow scan to top markets by volume/liquidity (Gamma API). Use so we don’t scan all markets; best for strategies and max profit. |
| `--order-by` | With `--optimal`: `volume_24hr`, `volume`, or `liquidity` (default `volume_24hr`). |

## Liquidity both sides (Polymarket CLOB / market maker)

Polymarket uses a **central limit order book (CLOB)** with liquidity on **both sides** (bids and asks). The bot follows this:

- **Scanner:** A market passes only if it has at least `POLYMARKET_MIN_DEPTH` USD depth on **both** bid and ask. One-sided books are filtered out.
- **Ranking:** Among passing markets, we sort by **min(bid_depth, ask_depth)** first, then total depth, so markets that are liquid on **both** sides rank higher (market-maker style).
- **Execution:** Buy/sell use the book’s best ask / best bid and VWAP caps; both sides are used for price impact.

So the bot only trades where there is real two-sided liquidity and prefers markets where you can both buy and sell without getting stuck.

## Narrowing the scan (optimal for strategies / max profit)

We can’t scan all markets every time; it would take too long. Use **`--optimal`** to narrow the universe to markets that are best for your strategies and profit:

- Fetches from **Gamma API** with `active=true&closed=false`, ordered by **volume_24hr** (or `volume` / `liquidity`).
- You only run the pipeline on this smaller, liquid set instead of a random CLOB sample.

```bash
python3 run_bot.py --optimal --limit 40
python3 run_bot.py --optimal --order-by liquidity --limit 35 --ws
```

For scan-only:

```bash
python3 scan_markets.py --optimal --limit 30 --min-depth 50 --max-spread 2.0
```

## Faster scans and WebSocket

- **Shorter scans:** The scanner uses a **5s timeout** per book request and **default 35 markets** so each scan finishes quickly. Use `--limit 50` or higher if you want more markets (scan takes longer).
- **WebSocket** is **on by default.** The bot connects to Polymarket’s market WebSocket and keeps a live order book cache. Each scan uses the cache first; only books missing or stale are fetched via REST. Use `--no-ws` or `POLYMARKET_WS=0` to disable.
  ```bash
  pip install websocket-client   # required for WebSocket
  python3 run_bot.py             # WS on by default, 60s interval
  ```

## Paper: multiple trades, multiple markets

To run paper so the bot keeps placing **many trades across many markets** until the paper balance is deployed (not one-and-done):

```bash
python3 run_bot.py --paper-demo --limit 50 --min-depth 50 --max-spread 2.0
```

- **`--paper-demo`** assigns a synthetic probability **p** (mid ± random) to up to **15** passed markets that don’t already have **p** in `probabilities.json`. That gives you many EV+Kelly signals across different markets without editing the file.
- In paper mode, risk limits are relaxed: **60 trades/hour** and **total exposure = max(200, 2× paper balance)** so the full balance can be deployed over time.
- All strategies stay on (EV+Kelly, mean reversion, momentum, liquidity_rewards, etc.), so you see combined strategy behavior.
- Let it run; each cycle it will place as many approved trades as signals and risk allow until balance is used or you stop with **Ctrl+C**. On exit you get a paper summary (total trades, final balance, open positions).

To cap how many markets get synthetic **p**:

```bash
python3 run_bot.py --paper-demo --paper-demo-markets 20 --limit 60 --min-depth 50 --max-spread 2.0
```

## Testing (paper)

Many markets fail the default 10% spread filter. To see signals and paper trades:

```bash
python run_bot.py --no-extra-strats --limit 30 --min-depth 50 --max-spread 2.0 --once
```

Add at least one `token_id` from a **passed** market (from `python scan_markets.py --min-depth 50 --max-spread 2.0`) into `probabilities.json` with your probability `p` (e.g. 0.55 if mid is 0.50). Use `--verbose` to see the full scan breakdown and each signal/approval/execute in one run:

```bash
python run_bot.py --no-extra-strats --limit 20 --min-depth 50 --max-spread 2.0 --once --verbose
```

## Environment variables (all settings)

You can set **all** options via env (or use `.env` with `pip install python-dotenv`). Copy `.env.example` to `.env` and edit. Env overrides defaults; CLI still overrides when you pass flags.

| Env | Default | Description |
|-----|--------|-------------|
| **Live** | | |
| `POLYMARKET_LIVE` | 0 | Set to 1 for live execution |
| `POLYMARKET_PRIVATE_KEY` | — | Required for live |
| `POLYMARKET_CHAIN_ID` | 137 | Polygon |
| `POLYMARKET_FUNDER` | — | Optional proxy funder |
| `POLYMARKET_SIGNATURE_TYPE` | 0 | 0=EOA, 1/2=proxy |
| **Scan** | | |
| `POLYMARKET_INTERVAL` | 5 | Seconds between scans (5 = copy bot style; WebSocket on) |
| `POLYMARKET_LIMIT` | 40 | Max markets per scan |
| `POLYMARKET_MIN_DEPTH` | 50 | Min bid/ask depth (USD); lower = more pass |
| `POLYMARKET_MAX_SPREAD` | 2.0 | Max spread decimal (0.10 too strict; 2.0 = most pass) |
| `POLYMARKET_OPTIMAL` | 0 | 1 = Gamma top volume/liquidity |
| `POLYMARKET_ORDER_BY` | volume_24hr | When optimal: volume_24hr, volume, liquidity |
| `POLYMARKET_TOP_MARKETS` | 0 | Top N by liquidity; 0 = no limit |
| `POLYMARKET_PREFER_50_50` | 0 | 1 = only mid in [0.4, 0.6] |
| `POLYMARKET_ALLOWLIST` | — | Path to file with one condition_id or token_id per line; only trade these (narrow set) |
| **Paths & strategies** | | |
| `POLYMARKET_PROBS` | probabilities.json | Path to p estimates |
| `POLYMARKET_PMA_DATA_DIR` | — | Optional: path to pma `data/polymarket/` for historical Parquet (calibration, backtest); see [INTEGRATION.md](INTEGRATION.md) |
| `POLYMARKET_NO_EXTRA_STRATS` | 0 | 1 = only EV+Kelly |
| `POLYMARKET_EXTRA_STRATEGIES` | mean_reversion,... | Comma-separated strategy names |
| **Paper** | | |
| `POLYMARKET_PAPER_BALANCE` | 1000 | Starting paper balance (match live size) |
| `POLYMARKET_PAPER_DEMO` | 0 | 1 = synthetic p for multi-market test |
| `POLYMARKET_PAPER_DEMO_MARKETS` | 15 | Max markets for paper-demo |
| **Signals & risk** | | |
| `POLYMARKET_MAX_SIGNALS_PER_CYCLE` | 0 | Max signals per cycle; 0 = no limit |
| `POLYMARKET_WS` | 1 | 1 = WebSocket on (default for speed); 0 = off |
| `MIN_EV` | 0 | Min EV to take a trade |
| `CALIBRATION_LOG` | calibration_log.jsonl | Brier log path |
| `MAX_BRIER_FOR_TRADE` | 0.25 | Reject if Brier above this |
| `MIN_CALIBRATION_SAMPLES` | 10 | Min samples before Brier gate |
| `POLYMARKET_MIN_ORDER_USD` | 1 | Min trade amount USD; future trades below this are skipped |
| `POLYMARKET_MAX_POSITION_USD` | 50 | Max position USD per market (future trades; risk rejects above this) |
| `POLYMARKET_MAX_EXPOSURE_USD` | 200 | Max total exposure |
| `POLYMARKET_MAX_DRAWDOWN_PCT` | 0.10 | Halt if drawdown ≥ this |
| `POLYMARKET_MAX_TRADES_PER_HOUR` | 60 | Rate limit (max trades per hour) |
| `POLYMARKET_ORDER_SIZE` | 20 | Trade size USD (~$20 per trade until paper balance gone) |
| `POLYMARKET_BOOK_FETCH_TIMEOUT` | 5 | REST book request timeout (seconds) |
| `POLYMARKET_KELLY_FRACTION` | 0.5 | Kelly fraction (e.g. half-Kelly) |
| **Flags** | | |
| `POLYMARKET_VERBOSE` | 0 | 1 = verbose logs |
| `POLYMARKET_ONCE` | 0 | 1 = one cycle then exit |

## How live selects pools and trades

When you run **live** (`python run_bot.py --live`), the same logic runs every `--interval` seconds. Here’s what gets selected and executed.

### Step 1 — Which pools (markets) are eligible

The **scanner** fetches up to `--limit` markets from Polymarket, then keeps only those that **pass**:

| Check | Meaning |
|-------|--------|
| **Accepting orders** | Market is open for trading |
| **Not “up or down”** | Excludes lottery-style “Bitcoin up or down by Friday” (crypto itself is allowed) |
| **Min depth** | Bid and ask depth (USD) ≥ `--min-depth` (default 100) so you’re not stuck |
| **Max spread** | Spread ≤ `--max-spread` (default 0.10; use e.g. 2.0 if many markets fail) |

Optional filters (in `run_bot.py` after the above):

- **`--prefer-50-50`**: Keep only markets whose mid price is in [0.4, 0.6].
- **`--top-markets N`**: Sort passed markets by total liquidity (bid + ask depth) and keep only the **top N**.

So **pools you can trade** = those that pass the scanner and any `--prefer-50-50` / `--top-markets` you set.

### Step 2 — Which of those become trade signals

Only **passed** markets are fed into the signal logic:

- **EV+Kelly (core)**  
  For each passed market, the bot looks up your probability **p** in `probabilities.json` (by `token_id` or `condition_id`).  
  - If **p > market price** → potential BUY YES (EV = p − price).  
  - If **market price > p** → potential BUY NO (EV = price − p).  
  Only sides with **EV > MIN_EV** (env, default 0) get a signal; size is from the Kelly formula (and dynamic Kelly if calibration is used).

- **Extra strategies** (if not disabled with `--no-extra-strats`)  
  Mean reversion, momentum, new_market_sniper, event_calendar, **liquidity_rewards** can add more signals on the same passed markets.  
  Example: **liquidity_rewards** adds two-sided (YES + NO) limit orders at mid only for markets with mid in [0.45, 0.55].

If you use **`--max-signals-per-cycle N`**, signals are **sorted by EV** (highest first) and only the **top N** are kept for this cycle. So live concentrates on the best edges when this is set.

### Step 3 — Which signals actually get executed (live)

Each signal is sent to the **risk** layer. It is **executed live** only if:

- Brier gate (if enabled): you have enough calibration samples and Brier ≤ `MAX_BRIER_FOR_TRADE`.
- Drawdown, position size, total exposure, trade rate, and balance reserve are within limits.

Execution then uses the **live** engine: limit orders are placed on the CLOB (gasless `create_and_post_order`), with a VWAP/slippage cap so size can be reduced if the book would be hit too hard.

**Summary:**  
**Pools** = markets that pass the scanner (and optional `--prefer-50-50` / `--top-markets`).  
**Trades** = signals from EV+Kelly (and any extra strategies) on those pools, optionally limited to top N by EV, then only those that pass risk and get an order placed.

## Live mode (copy-bot style)

Live execution uses the same buy/sell path as the copy bot: **gasless** `create_and_post_order`, with optional funder and signature type.

| Env | Purpose |
|-----|--------|
| `POLYMARKET_PRIVATE_KEY` | Required for live |
| `POLYMARKET_FUNDER` or `FUNDER_ADDRESS` | Optional proxy funder |
| `POLYMARKET_SIGNATURE_TYPE` or `SIGNATURE_TYPE` | 0=EOA, 1/2=proxy |
| `POLYMARKET_CHAIN_ID` | Default 137 (Polygon) |

## Add or remove strategies

- **Core:** EV+Kelly is always on (from `probabilities.json`).
- **Extra strategies** (mean reversion, momentum, new market sniper, event calendar, liquidity_rewards) are optional and configurable.

**Disable all extra strategies (only EV+Kelly):**
```bash
python run_bot.py --no-extra-strats
```

**Choose which extra strategies run** (env, comma-separated):
```bash
export POLYMARKET_EXTRA_STRATEGIES="mean_reversion,momentum"
python run_bot.py
```
Names: `mean_reversion`, `momentum`, `new_market_sniper`, `event_calendar`, `liquidity_rewards` (hedged two-sided MM at mid). Omit a name to remove it. To add a new strategy: implement `(passed_results, bankroll_usd, context) -> List[Signal]` in `bot/strategies/`, register in `__init__.py`, and add to `POLYMARKET_EXTRA_STRATEGIES`.

## Kill switch

To stop the bot immediately (no new trades):

```bash
touch /tmp/polymarket_bot_kill
```

Remove the file to allow the bot to run again (after restarting it).

## Layout

- `scan_markets.py` — Market scanner (depth, spread, exclude up/down; see Plan in STRATEGY_REFERENCES.md).
- `bot/signals.py` — EV + Kelly (YES and NO side); reads `probabilities.json`.
- `bot/book_utils.py` — VWAP / price impact (book_effective_buy_price_for_size, sell).
- `bot/execution.py` — Paper and live; live engine caps size by VWAP before placing.
- `bot/risk.py` — Kill switch, position/exposure/drawdown/rate limits.
- `bot/calibration.py` — Brier log (log_prediction on fill; brier_score() for calibration).
- `bot/strategies/` — Mean reversion, momentum, new-market sniper, event calendar, liquidity_rewards (hedged MM).
- `run_bot.py` — Main loop: scan → signals → risk → execute; logs predictions for calibration.

See `STRATEGY_REFERENCES.md` for EV/Kelly formulas and the full plan. See `ANTHROPIC_AND_BOT_IDEAS.md` for design notes.
