# Ideas to Add to This Bot (Anthropic + Prediction Market Guides)

There isn’t a single official **“Anthropic prediction market bot guide,”** but Anthropic’s agent/tool docs and ecosystem guides (AgentBets, Polymarket quickstarts, MCP trading tutorials) line up well with what you’re building. Below are concrete ideas you can add on top of your current scanner.

---

## 1. What You Already Have

- **Market Scanner** (`scan_markets.py`): Fetches markets, applies depth/spread/up-down filters, outputs pass/fail + reasoning. Matches “Component 1” in the standard bot stack.

---

## 2. Anthropic / Claude Agent Ideas (from their docs)

These are from [Claude API docs](https://docs.anthropic.com) (agents, tools, memory). They make the bot smarter and more stateful without changing your core strategy.

| Idea | What it is | How to use in this bot |
|------|------------|-------------------------|
| **Memory tool** | Persistent store (e.g. `/memories`) so the agent can read/write across runs. | Store per-market notes, your **p** (probability) estimates, and “why I passed/skipped” so the next run can reuse them. |
| **Tool use** | Claude calls tools (APIs, DB, scripts) during a run. | Give Claude tools: “get passing markets,” “get order book,” “record my p for this condition_id.” One agent loop: scan → filter → optionally ask Claude for p/comment → record. |
| **Multi-step reasoning** | Agent can chain tool calls and reasoning before answering. | In a “signal” or “research” mode: fetch market + book + any stored p → send to Claude with your EV/Kelly rules → get back “trade / no trade” and size. |
| **Programmatic tool calling** | Agent emits code that runs in a sandbox and calls your tools. | Use for batch work: e.g. “for each passing market, compute EV and Kelly size” without one API call per market. |
| **Context editing** | Clearing old tool results / thinking to manage context. | For long-running or 24/7 bots: periodically trim context so you don’t blow the context window with old market data. |

**Practical next step:** Add a small “research/signal” flow: from your **passed** markets, send a subset (e.g. title, mid, spread, your stored **p** if any) to Claude with a prompt that encodes your EV rule (“only if EV > 0”) and optional Kelly; Claude returns a short recommendation and you log it (or later feed it to an execution step).

---

## 3. Standard 4-Component Bot Architecture (from guides)

Common pattern in Polymarket/AgentBets-style guides:

1. **Market Scanner** — you have this.
2. **Signal Generator** — turns a watchlist into trade signals (direction, size, reason).
3. **Execution Engine** — places/cancels orders, tracks fills and positions (e.g. via `py_clob_client`).
4. **Risk Manager** — position limits, total exposure, drawdown halt, kill switch.

Ideas to add:

- **Signal Generator**  
  - Use your **p** (from watchlist/manual/model) and your existing plan: **EV = p − price**; only signal when EV > 0.  
  - Optionally **Kelly**: `f* = (b×p − q) / b`, with **b = (1−price)/price**; use ½ or ¼ Kelly for size.  
  - Input: list of passed markets + book (mid, spread) + stored **p**; output: list of `{ condition_id, side, size, reason }`.

- **Execution Engine**  
  - Wrap Polymarket CLOB (or `py_clob_client`): place/cancel orders, sync positions, track open orders.  
  - Optional: “paper” mode that logs trades instead of sending orders.

- **Risk Manager**  
  - **Kill switch**: e.g. a file like `/tmp/polymarket_bot_kill`; if present, no new orders and exit (or pause).  
  - **Position limits**: max size per market, max total exposure.  
  - **Drawdown halt**: if current balance drops X% from session start, stop new trades.  
  - **Rate limit**: max N trades per hour.

- **Main loop**  
  - Every N minutes: run scanner → signal generator on passed markets → for each signal, risk manager approve/deny → execution engine place order (or paper-log). Optionally: cancel stale orders, sync positions, log P&L.

---

## 4. Five Starter Strategies (from AgentBets-style guides)

You can add these as **optional strategies** inside your Signal Generator (or as separate modules):

| Strategy | Thesis | Signal idea |
|----------|--------|------------|
| **Mean reversion** | Prices overreact to news. | Buy when price drops ~7% in a short window; sell when it rises ~7%. |
| **Momentum** | Trends persist. | Buy when price has moved up for 3+ periods; sell on reversal. |
| **New market sniper** | New markets are often mispriced. | Filter by “created in last 6h”; compare to your **p** (or model); trade if mispricing > threshold. |
| **Liquidation sweeper** | Big sells temporarily crush price. | When order book shows a large sweep of levels, buy the dip (needs book delta or similar). |
| **Event calendar** | Prices move around known events. | Maintain calendar of resolution events; size before event when your **p** vs market implies positive EV. |

Your **STRATEGY_REFERENCES.md** already has EV + Kelly + Bayesian updating; these five are complementary (different ways to get **p** or to trigger signals).

---

## 5. Production & Safety Ideas

- **Paper trading**  
  - Run the full pipeline (scan → signals → risk) but replace execution with a “paper” engine that only logs trades and updates a virtual balance/positions. Run for at least a few days before going live.

- **Going live (from guides)**  
  - Start small: e.g. $50, $5 per trade, 10 markets.  
  - Use a wallet with spending limits if possible (e.g. Coinbase Agentic Wallets).  
  - Alerts: e.g. Discord/Telegram webhook on each trade and on errors.  
  - Gradually increase size only if cumulative P&L and behavior look good.

- **Deployment**  
  - Run in a container (Docker) with healthcheck, restart policy, and env-based keys.  
  - Persist logs; make the kill-switch path available (e.g. volume or host path so you can `touch` the file from outside the container).

- **Security**  
  - Never hardcode keys; use env vars or a secrets manager.  
  - If you add an LLM step, avoid sending secrets in prompts; use tools to pull data.  
  - Follow any “prompt injection” best practices if Claude is making trade-related decisions.

---

## 6. Optional: LLM Layer for “p” or Signals

- **Use case**: You have a list of passed markets but no **p** yet. Send market title, description, and maybe recent news/context to Claude; ask for a probability estimate and a one-line rationale. Store that as **p** for EV/Kelly.  
- **Use case**: Let Claude propose “trade / no trade” and size given your rules (EV > 0, optional Kelly cap). You keep execution and risk in your code; Claude acts as the “research” or “signal” layer.  
- **Reference**: AgentBets “Agent Intelligence Guide” and similar docs describe using GPT-4/Claude for analysis and signal generation; your **STRATEGY_REFERENCES.md** (e.g. Domer’s “out-research” mindset) fits this.

---

## 7. Summary: What to Add Next (in order)

1. **Signal Generator**  
   - Input: passed markets from your scanner + book stats + (optional) stored **p**.  
   - Logic: EV = p − price; optional Kelly for size.  
   - Output: list of signals (condition_id, token_id, side, size, reason).

2. **Risk Manager**  
   - Kill switch file, max position size, max total exposure, drawdown halt, trade rate limit.  
   - Every trade must pass `risk.approve_trade(...)` before execution.

3. **Execution Engine (paper first)**  
   - Paper: log signals as “trades,” maintain virtual balance/positions.  
   - Live: use Polymarket CLOB (or py_clob_client) to place/cancel orders and sync positions.

4. **Main loop**  
   - Tie scanner → signal gen → risk → execution; optional “cancel stale orders” and periodic position sync.

5. **Optional: Claude integration**  
   - Tool: “get passing markets” / “get book” / “store p” / “get stored p.”  
   - Prompt: “Given these markets and my rule EV = p − price, which would you trade and what p would you use?”  
   - Use response to populate **p** or to double-check your signal generator’s output.

6. **Optional: Extra strategies**  
   - Add mean reversion, momentum, new-market sniper, or event-calendar logic as alternative or parallel signal sources.

If you tell me which of these you want to implement first (e.g. “Signal Generator + Risk Manager” or “paper execution only”), I can outline or write the concrete code changes for your repo.
