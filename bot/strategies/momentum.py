"""Momentum: buy when price has increased 3+ consecutive periods; sell on reversal."""

import json
import os
import time
from typing import Any, Dict, List, Tuple

from ..signals import Signal, is_liquid_book
from ..pma_reader import get_price_history_for_token

PRICE_HISTORY_PATH = "price_history.json"
CONSECUTIVE_PERIODS = 3
MAX_SIGNALS = 10


def _get_yes_no_ids(market: dict, first_token_id: str) -> Tuple[str, str]:
    """Return (yes_id, no_id); scan gives one row per market with first token = YES."""
    tokens = market.get("tokens") or []
    if len(tokens) >= 2:
        t0, t1 = tokens[0], tokens[1]
        yes_id = t0.get("token_id", t0) if isinstance(t0, dict) else str(t0)
        no_id = t1.get("token_id", t1) if isinstance(t1, dict) else str(t1)
        return yes_id, no_id
    return first_token_id, ""


def _load_history(path: str) -> Dict[str, List[Dict[str, Any]]]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_history(path: str, data: Dict[str, List[Dict[str, Any]]]) -> None:
    try:
        with open(path, "w") as f:
            json.dump(data, f, indent=0)
    except Exception:
        pass


def momentum_signals(
    passed_results: List[dict],
    bankroll_usd: float,
    context: Dict[str, Any],
) -> List[Signal]:
    path = context.get("price_history_path") or PRICE_HISTORY_PATH
    history = _load_history(path)
    now = time.time()
    signals: List[Signal] = []
    order_size = (context or {}).get("order_size")
    default_size = float(order_size) if order_size is not None and order_size >= 1.0 else min(10.0, bankroll_usd * 0.05)
    current_positions = (context or {}).get("current_positions") or {}

    for r in passed_results:
        if not r.get("pass"):
            continue
        token_id = r.get("token_id") or ""
        stats = r.get("book_stats") or {}
        mid = stats.get("mid")
        if mid is None or mid <= 0:
            continue
        if not is_liquid_book(stats):
            continue  # actual prices only
        mid = float(mid)
        market = r.get("market") or {}
        yes_id, no_id = _get_yes_no_ids(market, token_id)
        condition_id = market.get("conditionId") or market.get("condition_id") or yes_id
        title = (r.get("title") or "")[:60]

        def check_side(tid: str, price: float) -> None:
            if not tid:
                return
            recs = get_price_history_for_token(tid, history, context.get("pma_data_dir"))
            recs.append({"t": now, "mid": price})
            recs = recs[-20:]
            history[tid] = recs
            if len(recs) < CONSECUTIVE_PERIODS + 1:
                return
            mids = [x["mid"] for x in recs]
            up = all(mids[i] < mids[i + 1] for i in range(-CONSECUTIVE_PERIODS - 1, -1))
            reversal_down = len(mids) >= 2 and mids[-2] > mids[-1]
            if up:
                signals.append(Signal(
                    condition_id=str(condition_id),
                    token_id=tid,
                    side="BUY",
                    size_usd=default_size,
                    reason=f"Momentum: price up {CONSECUTIVE_PERIODS}+ consecutive periods to {price:.2f}",
                    ev=0.0,
                    strategy="momentum",
                    title=title,
                    price=price,
                ))
            elif reversal_down and len(mids) >= 3:
                pos = current_positions.get(tid) or {}
                have = float(pos.get("size", 0) or pos.get("size_usd", 0))
                if have > 0:
                    size = min(default_size, have)
                    signals.append(Signal(
                        condition_id=str(condition_id),
                        token_id=tid,
                        side="SELL",
                        size_usd=size,
                        reason=f"Momentum: reversal after run to {mids[-2]:.2f}, now {price:.2f}",
                        ev=0.0,
                        strategy="momentum",
                        title=title,
                        price=price,
                    ))

        check_side(yes_id, mid)
        if no_id:
            check_side(no_id, 1.0 - mid)
        if len(signals) >= MAX_SIGNALS:
            break

    # SELL check for every position we hold (even if market not in this scan)
    position_prices = (context or {}).get("position_token_prices") or {}
    for tid, pos in current_positions.items():
        if len(signals) >= MAX_SIGNALS:
            break
        have = float(pos.get("size", 0) or pos.get("size_usd", 0))
        if have <= 0:
            continue
        price = position_prices.get(tid)
        if price is None or price <= 0:
            continue
        recs = get_price_history_for_token(tid, history, context.get("pma_data_dir"))
        recs.append({"t": now, "mid": price})
        recs = recs[-20:]
        history[tid] = recs
        if len(recs) < 3:
            continue
        mids = [x["mid"] for x in recs]
        reversal_down = len(mids) >= 2 and mids[-2] > mids[-1]
        if reversal_down:
            size = min(default_size, have)
            signals.append(Signal(
                condition_id=tid[:32],
                token_id=tid,
                side="SELL",
                size_usd=size,
                reason=f"Momentum: reversal after run to {mids[-2]:.2f}, now {price:.2f}",
                ev=0.0,
                strategy="momentum",
                title=(tid[:24] + "...") if len(tid) > 24 else tid,
                price=price,
            ))

    _save_history(path, history)
    return signals
