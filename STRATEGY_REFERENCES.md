# Strategy references

Trading strategy ideas from X (Twitter). Try either link per row if one fails.

| Author | X (x.com) | Twitter (twitter.com) |
|--------|-----------|------------------------|
| Denis Kursakov | [open](https://x.com/deniskursakov/status/2031008640862163147) | [open](https://twitter.com/deniskursakov/status/2031008640862163147) |
| Aleiah Lock | [open](https://x.com/aleiahlock/status/2031030310092062913) | [open](https://twitter.com/aleiahlock/status/2031030310092062913) |
| Medvidio | [open](https://x.com/medvidio/status/2028806216420413786) | [open](https://twitter.com/medvidio/status/2028806216420413786) |
| Rohonchain | [open](https://x.com/rohonchain/status/2028489070394171427) | [open](https://twitter.com/rohonchain/status/2028489070394171427) |
| Gemchange Ltd | [open](https://x.com/gemchange_ltd/status/2027744530124951831) | [open](https://twitter.com/gemchange_ltd/status/2027744530124951831) |

---

## Plan: Market selection

Use this pipeline to select which markets to trade. Only trade markets that pass every step.

**1. Build the candidate list**
- **Option A:** Polymarket API (e.g. `sampling-markets` or Gamma, `closed=false`), limit e.g. 50–200.
- **Option B:** Your own watchlist (condition IDs / slugs: politics, sports, macro).
- **Option C:** Combine (e.g. API filtered by category, or only watchlist).
- **Exclude "up or down" / "up-down" only:** drop lottery-style markets (e.g. "Bitcoin up or down by Friday"). Crypto markets are allowed.

**2. Hard filters (must pass; drop market if any fail)**

| Filter | Rule | Purpose |
|--------|------|---------|
| Accepting orders | `accepting_orders == true` | Only tradeable. |
| No up/down | Exclude "up or down" / "up-down" lottery markets only; crypto allowed. | Per preference. |
| Min bid depth | Bid-side depth (price × size) ≥ min (e.g. $50) USDC | Can sell; don't get stuck. |
| Min ask depth | Ask-side depth ≥ min USDC | Reasonable buy execution. **Polymarket is a CLOB: liquidity on both sides.** We require depth on BOTH bid and ask (market-maker style / two-sided liquidity). |
| Max spread | `(best_ask - best_bid) / mid ≤ 10%` | Avoid thin books. |
| Resolution (optional) | Skip if resolution &lt; N hours | Avoid last-minute traps. |

**3. Liquidity / trending (optional)**
- Among passing markets, rank by **two-sided liquidity**: prefer markets where **both** bid and ask depth are strong (e.g. sort by min(bid_depth, ask_depth) then total depth). Polymarket CLOB: market makers provide liquidity on both sides; the bot follows this by requiring and ranking on both sides.
- Optionally rank by 24h volume or total depth; keep top N. Concentrate on liquid markets so you don't get stuck.

**4. Only trade markets where you have p**
- Final selection: only markets that have your probability **p** (e.g. from watchlist + manual p or model). No p → skip even if filters pass.

**5. Pipeline summary**
1. Get candidates (API and/or watchlist) → drop "up or down" / "up-down" markets only.  
2. For each: fetch order book (and metadata if needed).  
3. Apply hard filters: accepting_orders, min bid depth $100, min ask depth $100, max spread 10%.  
4. Keep only passers → "tradeable."  
5. (Optional) Rank by volume/depth; keep liquid subset.  
6. Keep only markets with your p → "selected for strategy."  
7. Run EV + Kelly only on selected set; execute trades that pass EV and sizing rules.

**Suggested starting numbers (tune later):** Min bid depth $100, min ask depth $100, max spread 10%, exclude up/down only (crypto allowed); optionally 24h volume &gt; $500 or top 30 by depth.

---

## Strategy reference → Bot implementation

What from this doc is used in the bot for **best trades** and **best markets**:

| Source | In bot? | Where |
|--------|--------|--------|
| **Plan: Market selection** | Yes | `scan_markets.py`: accepting orders, no up/down, min bid/ask depth, max spread. `run_bot.py`: optional rank by liquidity, optional prefer ~50/50. |
| **Domer: EV** | Yes | `bot/signals.py`: EV_yes = p − price, EV_no = price − p; trade only when EV &gt; 0. |
| **Domer: Kelly** | Yes | `bot/signals.py`: b = (1−price)/price (or NO equivalent), f* = (b·p − q)/b, half-Kelly, max fraction cap. |
| **Domer: YES/NO** | Yes | Buy YES when p &gt; price, buy NO when price &gt; p (with NO token from market). |
| **Aleiah: Price impact** | Yes | `bot/book_utils.py`: VWAP for size; `bot/execution.py`: cap order size so VWAP stays within tolerance. |
| **Only trade with p** | Yes | Signals only for markets in `probabilities.json`. |
| **Rank by liquidity (both sides)** | Yes | `run_bot.py`: sort by min(bid_depth, ask_depth) then total depth so markets liquid on BOTH sides rank higher; take top N (--top-markets). Scanner requires min depth on both bid and ask. |
| **Prefer ~50/50** | Yes | `run_bot.py`: optional --prefer-50-50 keeps mid in [0.4, 0.6] for more symmetric markets. |
| **Risk / discipline** | Yes | `bot/risk.py`: max position, total exposure, drawdown, rate limit. |
| **Brier / calibration** | Yes | `bot/calibration.py`: log prediction on fill; compute Brier; **Brier gate**: reject trades when Brier &gt; MAX_BRIER (after MIN_CALIBRATION_SAMPLES). |
| **Dynamic Kelly** | Yes | When calibration log exists and Brier &gt; 0.25, use ¼ Kelly; else use configured fraction (best profit vs risk). |
| **Min EV** | Yes | `MIN_EV` env (default 0): only take trades with EV ≥ min_ev for stronger edge. |
| **Best trades only** | Yes | `--max-signals-per-cycle N`: take top N signals by EV per cycle to concentrate capital on best edge. |
| **Hedged market-making** | Yes | `bot/strategies/liquidity_rewards.py`: two-sided limit orders at mid for markets with mid in [0.45, 0.55]; optional via POLYMARKET_EXTRA_STRATEGIES. |
| **Bayesian updating** | Ref only | Formula in doc; p is from file or future model, not updated in-code. |
| **Gemchange (Monte Carlo, etc.)** | Ref only | Formulas in doc for future use; bot uses EV+Kelly + calibration log. |
| **Resolution filter** | Optional | Can add skip if resolution &lt; N hours when API provides end_date. |

---

## Your notes

Paste or type key points from each thread below so they can be used when implementing your strategy module.

### Denis Kursakov — Domer (ImJustKen) summary

Summary from @DenisKursakov thread (March 9, 2026). Focus: **Domer** (Polymarket trader @ImJustKen), background, mindset, and **three core formulas** (from poker, applied to prediction markets).

**Domer – Polymarket trader**
- Former professional poker player (mid-2000s online era)
- Transitioned: box-office betting → Intrade → Polymarket (early 2021)
- Polymarket: >$400M volume, 10,000+ positions; ~$3M all-time profit (2024 alone: nearly $3M); publicly verifiable on leaderboard
- Wallet: `0x9d84ce0306f8551e02efef1680475fc0f1dc1344`
- Notable trades: early Vance VP at $0.02, Pope-related, CZ prison (lost but good process); featured CBS 60 Minutes (Nov 2025)
- Mindset: "I don't think of myself as a gambler. I'm taking very, very well-researched views... much more akin to investing."
- "I think I might be losing slightly more bets than I am winning, but winning more money than I am losing." → **Positive EV over win rate.**

**1. Expected Value (EV) – the only number that matters**

For Polymarket YES/NO (pays $1 if YES, $0 otherwise):

- `p` = your estimated true probability (from research)
- `price` = current YES market price (implied probability)
- **EV = p - price** (expected profit per $1 invested)
- Trade only if **EV > 0** (your p > price)

Example (Vance VP): price = $0.02, Domer's p ≈ 0.20–0.30 → EV ≈ 0.25 - 0.02 = +$0.23 per $1.

**2. Kelly Criterion – optimal position sizing**

- **f\* = (b × p - q) / b**
- `f*` = optimal fraction of bankroll to bet
- `b` = net odds = (1 - price) / price
- `p` = your win probability, `q` = 1 - p

Vance example: p = 0.25, price = 0.02 → b = 49 → full Kelly f* ≈ 23.6%. In practice use **½ Kelly** or **¼ Kelly**. ½ Kelly ≈ 11.8%.

**3. Bayesian updating – adjusting with new information**

- **P(A | B) = [P(B | A) × P(A)] / P(B)**
- P(A) = prior; P(B|A) = likelihood; P(B) = total prob of signal; P(A|B) = posterior.

"Bets can be a process. They start as a gut feeling. But when you're transitioning to large bets, you need to rely on far more than your gut."

**Discipline / principles**
- Bet only with your edge; no edge → no bet. Big edge → bet big.
- Out-research, don't out-react (e.g. Vance bet 5 months early).
- High liquidity can tempt over-betting — don't overreach.
- Subject-matter experts can overweight expertise; edge often in unfamiliar topics.
- Sound out bets with smart people for reality checks.
- Lost bet with correct process = still a good bet (process over outcome).
- No house edge on Polymarket — profit from better research, probability, and rational sizing vs. crowd.

*Note: Original thread also mentioned copy-trading tools (e.g. Predictr) and example address Huhaoli `0xf19d7d88cf362110027dcd64750fdd209a04276f` — we are building for your own trades, not copy-trading.*

---

### Aleiah Lock — LMSR (Logarithmic Market Scoring Rule) summary

Summary from @AleiahLock thread (Post ID 2031030310092062913). Explains **LMSR**, the automated market maker used in early Polymarket and other prediction markets — how it solves liquidity in thin markets where order books fail.

**Context**
- Traditional order books need matching buyers/sellers → poor for low-volume prediction markets (wide spreads, no trades).
- LMSR is an **always-available counterparty** (AMM) using math to quote prices and take trades.
- Robin Hanson (2002); foundation for many early prediction markets. You trade against the market, not other users.
- Prices are valid probabilities (sum to 1); market maker’s risk is bounded. Informed traders correct mispricings → prices move toward truth.
- **Price impact**: your trade moves the price against you → affects position sizing. Account for slippage on large sizes.
- Polymarket later moved to order books for scale/depth; LMSR remains important conceptually and in other protocols.

**1. Cost function (C(q))**

Total “cost” to the market maker for the current share distribution:

```
C(q) = b × ln(Σ e^(qᵢ / b))
```

- `q` = vector of quantities/shares per outcome (q₁, q₂, …, qₙ)
- `b` = liquidity parameter (higher b → deeper liquidity, less sensitivity, larger subsidy)
- Sum over all n outcomes. Determines what a trader pays/receives when buying/selling.

**2. Price of outcome i (Pᵢ)**

Instantaneous price / implied probability:

```
Pᵢ = e^(qᵢ / b) / Σ e^(qⱼ / b)
```

- Same as **softmax** (e.g. neural network output probabilities). Ensures ∑ Pᵢ = 1, all Pᵢ > 0.
- Binary market at q = [0, 0] → both outcomes 50¢ / 50%.

**3. Price impact / cost of buying shares**

To buy Δqᵢ shares of outcome i:

```
Cost = C(q + Δqᵢ) - C(q)
```

Large trades move the price against you (adverse selection).

**4. Liquidity parameter (b)**

- Small b → very sensitive prices → thin market, big moves on small trades.
- Large b (e.g. b = 100,000) → stable prices, market maker bears more bounded loss (≈ b × ln(n) worst case).

**5. Edge / EV**  
For binary YES, use **EV = p - price** (see *Denis Kursakov* section). Adjust for slippage/price impact on large size.

---

### Medvidio
<!-- paste or type here -->


### Rohonchain
<!-- paste or type here -->

---

## Hedged market-making on prediction markets (Liquidity Rewards)

Working paper draft (Feb 2026): **"Optimal Liquidity Provision on Prediction Markets: A Hedged Market-Making Framework"**. Automated, hedged market-making to earn yield from **Polymarket's Liquidity Rewards** with bounded risk.

**Core strategy**
- Place simultaneous **resting limit orders** on both YES and NO sides of binary markets.
- Earn scoring-based rewards for two-sided liquidity; **hedge directional risk** by aiming for fills on both sides → near risk-free when both fill.
- Use a **VaR-style maximum overpayment bound** and **Kelly-optimal sizing**.
- Target **0.25–2% daily returns** on deployed capital (0.5–2% in best conditions; ~15–25% per month) with controlled downside.

**1. Reward scoring**
- **v** = max qualifying spread (cents from mid-price); **s** = order distance from mid (cents); **b** = market multiplier.
- Score for a single order (s ≤ v): **S(s) = ((v − s) / v)² × b** (S = 0 if s > v). Quadratic decay; at mid (s = 0), score = b. YES and NO score independently and add.
- Daily payout: **Rᵢ = (Sᵢ / Σ Sⱼ) × P**, with P = daily reward pool. Per-market params: P, v, m (min shares), b.

**2. Hedging**
- Limit buy YES at **pᵧ** (cents), limit buy NO at **pₙ**. If both fill: you hold 1 YES + 1 NO → always worth $1 at resolution (perfect hedge).
- **Net P&L (locked in when both fill): π = 100 − (pᵧ + pₙ)**. π > 0 = profit; π = 0 = break-even; π < 0 = locked-in loss (main risk to bound).
- **Risk-free** iff pᵧ + pₙ = 100 (π = 0). **Hedged with bounded loss** when **pᵧ + pₙ ≤ 100 + Δₘₐₓ** (Δₘₐₓ = max acceptable overpayment).

**3. VaR-style bound**
- Constrain worst-case overpayment so that **pᵧ + pₙ ≤ 100 + Δₘₐₓ**, with Δₘₐₓ chosen relative to expected reward income R over horizon and risk tolerance. (Full Δₘₐₓ formula/derivation in paper.)
- Combine with **Kelly criterion** for position sizing. Takeaways: two-sided orders + hedge when both fill; profit when both fill cheaply (pᵧ + pₙ < 100); bound loss when both fill expensively (≤ 100 + Δₘₐₓ).

**4. Capital allocation**

- **4.1 Budget distribution**  
  Total budget B (USDC), min order size m (shares), mid-price p (cents). Max simultaneous orders **per side** (YES or NO):  
  **N_orders = B / (4 · m · p)**  (5)  
  Factor 4: ×2 for both YES and NO sides, ×2 safety buffer (price moves, partial fills, avoid forced rebalancing).

- **4.2 Kelly criterion for position sizing**  
  **p** = prob successful hedge (both sides fill within Δ_max); **q = 1 − p**; **b** = reward-to-risk ratio.  
  **f* = (p · b − q) / b**  (6)  (or f* = (p − q)/b in some forms).  
  **Proposition 4.1:** If p > 1/(1+b) then f* > 0 (positive allocation optimal); log-growth of capital maximized. When competition or volatility rises → p falls → f* shrinks.

- **4.3 Expected return**  
  **E[R] = (Rewards − L_fill) / C_risk**  (7); Rewards = expected reward income, L_fill = expected loss from adverse fills, C_risk = capital at risk. Viable when E[R] > 0.  
  **Break-even adverse fill rate:** **f_BE = Rewards / (n · Δ_max)**  (8). If actual adverse fill rate < f_BE → positive EV net of hedge costs.

**5. Market selection**

| Criterion    | Preferred   | Rationale |
|-------------|-------------|-----------|
| Price split | ~50/50      | Symmetric pricing, less directional skew |
| Max spread v | ≥ Low (wider) | Wider qualification zone → easier high scores |
| Min shares m | Low        | Lower capital per order |
| Competition | Low        | Larger share of pool P per participant |
| Volatility  | Low        | Fewer sudden one-sided fills |

**Empirical sweet spots:** Niche political primaries, regional referendums, minor sporting events, markets with active rewards but few competing LPs. Targets: **0.5%–2% per day** on capital, ~**15%–25% per month** (compounded, before fees).

**6. Automation**

- **Hedge window** on Polymarket: typically **10–30 seconds** between one-side fill and viable hedge on the opposite side; shrinks near resolution or after large orders.
- **Continuous monitoring + automated hedge execution** required (Algorithm 2: Main Loop in paper). Manual execution insufficient.

**Full-paper summary:** Core loop = two-sided resting orders near mid → quadratic scoring rewards; hedge when both fill (π = 100 − (p_Y + p_N)); risk controls = Δ_max + Kelly f* + strict market selection; targets **0.25–2% daily** on capital; full automation (bots) needed.

---

## Quantitative finance / actuarial formula reference

One-page formula cheat sheet (time value of money, annuities, interest rates). Useful for discounting, sizing, or valuation in strategy work. Notation: actuarial / SOA Exam FM style.

**Symbols**
- `i` = effective interest rate per period
- `i^(m)` = nominal rate compounded m times per year
- `δ` = force of interest (continuous)
- `a_{n|}` = PV annuity-immediate; `s_{n|}` = FV annuity-immediate
- `ä_{n|}`, `s̈_{n|}` = annuity-due
- `(Ia)_{n|}`, `(Da)_{n|}` = increasing / decreasing annuities

**1. Basic interest & compound interest**
- FV = PV + I
- FV = PV(1 + i)^t
- Simple discount: D = FV × d × t

**2. Nominal & effective rates**
- (1 + i_A) = (1 + i_A^(m)/m)^m
- Effective annual: i_A = [(1 + i_A^(m)/m)^m] - 1
- (1 + i_A^(m)/m) = (1 + i_A)^(1/m)

**3. Continuous compounding**
- Force of interest: δ = ln(1 + i_A) ⇒ e^δ = 1 + i_A
- FV = S = P e^(δt)  or  P = S e^(-δt)

**4. Unit annuities**
- **Annuity-immediate** (payments at end of period):  
  PV = a_{n|} = [1 - (1+i)^(-n)] / i  
  FV = s_{n|} = [(1+i)^n - 1] / i = a_{n|}(1+i)^n
- **Annuity-due** (payments at start):  
  PV = ä_{n|} = a_{n|}(1+i) or 1 + a_{n-1|}  
  FV = s̈_{n|} = s_{n|}(1+i)

**5. Deferred annuity**
- PV = _{k|}a_{n|} = (1+i)^(-k) × a_{n|}  (first payment k+1 periods from now)

**6. Perpetuity**
- PV = a_{∞|} = 1/i
- Annuity-due perpetuity: ä_{∞|} = 1 + 1/i

**7. Increasing / decreasing / variable annuities**
- **Increasing arithmetic** (Ia)_{n|}: (c - h)a_{n|} + h(Ia)_{n|}; common form (Ia)_{n|} ≈ [a_{n|} - n(1+i)^(-n)] / i
- **Decreasing arithmetic** (Da)_{n|}: (D - h)a_{n|} + h(Da)_{n|}
- **Geometric (growing annuity)**: PV = P [1 - ((1+g)/(1+i))^n] / (i - g), g = growth rate, P = first payment

**8. Leasing**
- Asset cost: AC = DP + PV(lease payments) + PV(residual). PV = AC - DP = R* a_{n|}; R = R* + I, I = RV × i.

---

## Monte Carlo bond price / VaR reference (from image)

Screenshot from a financial/R/Matlab/Python-style analysis: bond pricing and interest rate risk via Monte Carlo.

**Plot: histogram of final bond price**
- **Title**: "Monte Carlo simulation: histogram of final price" / "Final price distribution after 300 days"
- **Setup**: Starting bond price **10€** (stylized/normalized, e.g. per 100 face or zero-coupon). Horizon **300 days** (~10 months). Method: Monte Carlo (short-rate or yield-curve paths → future bond prices).
- **Distribution**: Roughly symmetric, slightly right-skewed; bins ~9.0€–12.5€; peak density ~10.4–10.6€.

**Statistics**
- **Mean final price**: 10.505€
- **99% quantile q(0.99)**: 9.591€ (left tail)
- **VaR(0.99)**: 0.409€  

Interpretation: in the worst 1% of simulated scenarios, the bond price drops by at least ~0.409€ from the starting 10€ (i.e. price ≤ 9.591€). Useful for tail risk and position sizing when thinking in terms of loss distributions.

---

## Gemchange Ltd — Monte Carlo & simulation formulas (from thread 2027744530124951831)

Equations, estimators, and pseudocode from the post (no full scripts — implement as needed). Order of appearance.

**1. Monte Carlo estimator for probability (Part II)**  
`p̂_N = (1/N) Σᵢ 𝟙_A(ωᵢ)`

**2. Variance of the Monte Carlo estimator (Part II)**  
`Var(p̂_N) = p(1−p) / N`

**3. Samples for ±0.01 precision at p=0.5, 95% confidence (Part II)**  
`N ≈ (1.96)² × 0.25 / (0.01)² = 9604`

**4. Brier Score (Part II – Evaluating Your Simulation)**  
`BS = (1/M) Σᵢ (pᵢ − oᵢ)²`

**5. State evolution – logit random walk (Part IV – State-Space Model)**  
`logit(x_t) = logit(x_{t−1}) + σ ε_t`,  ε_t ~ N(0,1)

**6. Observation model (Part IV)**  
`y_t = x_t + η_t`,  η_t ~ N(0, τ²)

**7. Bootstrap particle filter – high-level steps (Part IV)**  
- Initialize N particles x₀⁽ⁱ⁾  
- For each time t:  
  - Propagate: sample x_t⁽ⁱ⁾ from transition kernel  
  - Weight: w_t⁽ⁱ⁾ ∝ p(y_t | x_t⁽ⁱ⁾)  
  - Normalize weights so Σw = 1  
  - Resample if effective sample size is low  

**8. Antithetic variates (Part V – Free Symmetry)**  
Pair paths: simulate with U and with 1−U.

**9. Control variate (digital option) (Part V – Exploit What You Already Know)**  
`Z = 𝟙_{S_T > K} − β (p_BS − E[p_BS])`

**10. Neyman allocation for stratified sampling (Part V – Divide and Conquer)**  
`n_j ∝ ω_j σ_j`

**11. Sklar's theorem – copula (Part VI)**  
`H(x₁,…,x_d) = C(F₁(x₁), …, F_d(x_d))`

**12. Student-t copula tail dependence (Part VI)**  
With ν=4, ρ=0.6 → λ ≈ 0.18 (example).

**13. Clayton copula – lower tail dependence (Part VI)**  
`λ_L = 2^{-1/θ}`

**14. Gumbel copula – upper tail dependence (Part VI)**  
`λ_U = 2^{-2^{1/θ}}`
