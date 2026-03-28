#!/usr/bin/env python3
"""
Liquidity rewards / hedged market-making.
Emits two-sided BUY signals (YES + NO) at mid for near-50/50 markets.

BUG FIX (from paper_run.log): The original code set limit_price=mid correctly,
but execution in run_bot.py uses best_ask for BUY orders (not limit_price).
So a market with ask=0.99 would fill at 0.99 not 0.50 → entry=1.00, P&L -50%.

FIX: This strategy now also checks that ask is close to mid (tight spread)
before emitting a signal. Wide-spread markets (ask >> mid) are skipped.
The signal's price field is also set to mid so execution uses it as fallback.

RECOMMENDATION: Use sparingly. Only enable if you are providing limit orders
that Polymarket fills at mid — not market orders at best_ask.
Set POLYMARKET_LIQUIDITY_REWARDS_MAX_MARKETS=3 to limit exposure.
"""

import os
from typing import Any, Dict, List

from bot.signals import Signal, is_liquid_book


def _get_yes_no_tokens(market: dict) -> tuple:
    tokens = market.get("tokens") or []
    if len(tokens) >= 2:
        t0, t1 = tokens[0], tokens[1]
        yes_id = t0.get("token_id", t0) if isinstance(t0, dict) else str(t0)
        no_id = t1.get("token_id", t1) if isinstance(t1, dict) else str(t1)
        return yes_id, no_id
    return None, None


def liquidity_rewards_signals(
    passed_results: List[dict],
    bankroll_usd: float,
    context: Dict[str, Any],
) -> List[Signal]:
    """
    For markets with mid in [0.45, 0.55] AND tight spread (ask - mid < 0.03),
    emit BUY YES and BUY NO at mid (hedged market-making).

    Key fix: only emit when the ask is close to mid so execution price is near mid,
    not when ask=0.99 which causes the entry=1.00 bug.
    """
    out: List[Signal] = []
    order_size = (context or {}).get("order_size")
    if order_size is not None and order_size >= 1.0:
        size_per_side = float(order_size)
    else:
        size_per_side = min(bankroll_usd * 0.005, 10.0)
    if size_per_side < 1.0:
        return out

    try:
        max_markets = int(os.environ.get("POLYMARKET_LIQUIDITY_REWARDS_MAX_MARKETS", "3") or "3")
    except (ValueError, TypeError):
        max_markets = 3

    seen: set = set()
    for r in passed_results:
        if max_markets > 0 and len(seen) >= max_markets:
            break
        if not r.get("pass"):
            continue
        market = r.get("market") or r
        cid = str(market.get("conditionId") or market.get("condition_id") or "")
        if not cid or cid in seen:
            continue

        book = r.get("book_stats") or {}
        mid = book.get("mid")
        if mid is None or not (0.45 <= mid <= 0.55):
            continue

        if not is_liquid_book(book):
            continue

        # FIX: check spread is tight — ask should be within 3¢ of mid
        # If ask is wide (e.g. 0.99 on a 0.50 mid), skip: we'd fill at 0.99 not 0.50
        ask = book.get("best_ask")
        bid = book.get("best_bid")
        if ask is not None and mid is not None:
            if float(ask) - float(mid) > 0.03:
                continue  # spread too wide — execution would be at ask, not mid
        if bid is not None and mid is not None:
            if float(mid) - float(bid) > 0.03:
                continue  # same check on bid side for NO signal

        yes_id, no_id = _get_yes_no_tokens(market)
        if not yes_id or not no_id:
            continue

        positions = (context or {}).get("current_positions") or {}
        if (positions.get(yes_id) or {}).get("size", 0) > 0 or (positions.get(no_id) or {}).get("size", 0) > 0:
            continue

        seen.add(cid)
        title = (r.get("title") or market.get("question") or "")[:60]
        mid_f = float(mid)

        out.append(Signal(
            condition_id=cid,
            token_id=yes_id,
            side="BUY",
            size_usd=round(size_per_side, 2),
            reason="liquidity_rewards YES @ %.2f (tight spread, hedged MM)" % mid_f,
            ev=0.0,
            strategy="liquidity_rewards",
            title=title,
            p=mid_f,
            limit_price=round(mid_f, 2),
            price=round(mid_f, 4),
        ))
        out.append(Signal(
            condition_id=cid,
            token_id=no_id,
            side="BUY",
            size_usd=round(size_per_side, 2),
            reason="liquidity_rewards NO @ %.2f (tight spread, hedged MM)" % (1.0 - mid_f),
            ev=0.0,
            strategy="liquidity_rewards",
            title=title,
            p=1.0 - mid_f,
            limit_price=round(1.0 - mid_f, 2),
            price=round(1.0 - mid_f, 4),
        ))

    return out
