# Polymarket Bot — Changes & Context for Cursor

## What Was Broken

`paper_run.log` showed every position with `entry 1.00 | now 0.50 | P&L -50%`.

**Cause:** `bot/strategies/liquidity_rewards.py` was emitting BUY signals on markets
with wide spreads (bid=0.01, ask=0.99). The signal said `limit_price=0.50` but
`run_bot.py` executes BUY orders at `best_ask` from the live order book — not `limit_price`.
So it paid $0.99/share instead of $0.50, recording entry=~$1.00 every time.
This consumed the entire paper balance before EV+Kelly could trade at all.

---

## Files Changed

### 1. `bot/strategies/liquidity_rewards.py` — REPLACED

**What changed:** Added a spread check before emitting any signal.
If `ask - mid > 0.03` or `mid - bid > 0.03`, the market is skipped.
Also changed default `max_markets` from 0 (unlimited) to 3.

**Key lines added (around line 55):**
```python
# Skip if ask is more than 3¢ above mid
# Without this, run_bot.py fills BUY at best_ask (e.g. 0.99) not limit_price (0.50)
ask = book.get("best_ask")
bid = book.get("best_bid")
if ask is not None and float(ask) - float(mid) > 0.03:
    continue
if bid is not None and float(mid) - float(bid) > 0.03:
    continue
```

### 2. `.env` — TWO CHANGES

**Change 1 — Remove liquidity_rewards from strategies:**
```
# Before:
POLYMARKET_EXTRA_STRATEGIES=mean_reversion,momentum,new_market_sniper,event_calendar,liquidity_rewards,liquidation_sweeper

# After:
POLYMARKET_EXTRA_STRATEGIES=mean_reversion,momentum,new_market_sniper,event_calendar
```

**Change 2 — Add/update these values:**
```
MIN_EV=0.02
POLYMARKET_KELLY_FRACTION=0.25
```

---

## How the Bot Works (for Cursor context)

```
run_bot.py (main loop, every 5s)
  │
  ├── scan_markets.py         → fetches markets from Polymarket CLOB/Gamma API
  │                             filters by depth, spread, excludes up/down markets
  │
  ├── bot/signals.py          → EV+Kelly signal generator
  │                             reads probabilities.json for p estimates
  │                             Signal dataclass: token_id, side, size_usd, ev, price
  │
  ├── bot/strategies/         → optional extra signals
  │   ├── mean_reversion.py   → sell when price rises 7% above recent avg
  │   ├── momentum.py         → sell on reversal after run-up
  │   ├── new_market_sniper.py→ buy mispriced new markets (< 6h old)
  │   ├── event_calendar.py   → trade around resolution events
  │   └── liquidity_rewards.py→ hedged MM at mid (FIXED — tight spread only)
  │
  ├── bot/risk.py             → approves/rejects each signal
  │                             checks: drawdown, position size, exposure, rate limit, Brier
  │
  ├── bot/execution.py        → PaperExecutionEngine or LiveExecutionEngine
  │                             live uses py-clob-client gasless create_and_post_order
  │
  ├── bot/llm.py              → optional Claude API for p estimates
  │                             set POLYMARKET_USE_LLM=1 + ANTHROPIC_API_KEY to enable
  │
  └── bot/ws_books.py         → WebSocket order book cache (fast, on by default)
```

## Key Environment Variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `POLYMARKET_LIVE` | 0 | Set to 1 for real trades |
| `POLYMARKET_PRIVATE_KEY` | — | Wallet private key (required for live) |
| `POLYMARKET_EXTRA_STRATEGIES` | see .env | Comma-separated strategy names to run |
| `MIN_EV` | 0.02 | Minimum edge to trade (2¢) |
| `POLYMARKET_KELLY_FRACTION` | 0.25 | Kelly sizing multiplier |
| `POLYMARKET_ORDER_SIZE` | 20 | Fallback trade size USD |
| `POLYMARKET_MAX_POSITION_USD` | 50 | Max per-market exposure |
| `POLYMARKET_OPTIMAL` | 1 | Use Gamma top-volume markets |
| `POLYMARKET_USE_LLM` | 0 | Enable Claude for p estimates |
| `ANTHROPIC_API_KEY` | — | Required if USE_LLM=1 |

## Test Command (run after changes)

```bash
python run_bot.py --paper-demo --optimal --verbose --once
```

**What to check in output:**
- Entry prices should be `@ 0.48–0.55` — NOT `@ 0.99` or `@ 1.00`
- `TRADE [ev_kelly]` or `TRADE [mean_reversion]` — NOT `TRADE [liquidity_rewards]` filling everything
- Balance should decrease slowly ($20/trade), not dump all at once

## Fly.io Deployment

```bash
# Set secrets (instead of .env on Fly)
fly secrets set POLYMARKET_LIVE=1
fly secrets set POLYMARKET_PRIVATE_KEY=0x...
fly secrets set POLYMARKET_EXTRA_STRATEGIES=mean_reversion,momentum,new_market_sniper,event_calendar
fly secrets set MIN_EV=0.02
fly secrets set POLYMARKET_KELLY_FRACTION=0.25

# Deploy
fly deploy

# Watch logs
fly logs
```

## Kill Switch

```bash
# Stop bot immediately (no new trades)
fly ssh console -C "touch /tmp/polymarket_bot_kill"

# Resume (restart the machine)
fly machine restart
```
