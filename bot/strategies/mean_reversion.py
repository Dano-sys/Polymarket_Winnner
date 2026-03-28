"""Mean reversion: buy when price drops ~7% in short window, sell when it rises ~7%."""

import json
import os
import time
from typing import Any, Dict, List, Tuple

from ..signals import Signal, is_liquid_book
from ..pma_reader import get_price_history_for_token

# Default path for price history: token_id -> list of { "t": timestamp, "mid": float }
PRICE_HISTORY_PATH = "price_history.json"
LOOKBACK_SECONDS = 3600  # 1 hour (for history storage)
RECENT_POINTS_SELL = 6   # use last 6 points (~30s at 5s scan) for "recent avg" on SELL — responsive take-profit
DEVIATION_BUY = 0.07   # buy when price dropped 7%
DEVIATION_SELL = 0.03  # sell when price rose 3% above recent avg (responsive take-profit)
TAKE_PROFIT_PCT = 0.02  # simple take-profit: sell when current >= entry + 2%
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


def mean_reversion_signals(
    passed_results: List[dict],
    bankroll_usd: float,
    context: Dict[str, Any],
) -> List[Signal]:
    path = context.get("price_history_path") or PRICE_HISTORY_PATH
    history = _load_history(path)
    now = time.time()
    cutoff = now - LOOKBACK_SECONDS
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

        # Update history for BOTH sides (scan only has YES row; NO price = 1-mid)
        for tid, price in ((yes_id, mid), (no_id, 1.0 - mid)):
            if not tid:
                continue
            recs = get_price_history_for_token(tid, history, context.get("pma_data_dir"), lookback_seconds=LOOKBACK_SECONDS)
            recs.append({"t": now, "mid": price})
            recs = [x for x in recs if x["t"] > cutoff][-50:]
            history[tid] = recs

        # Check YES side (price = mid); use short window for SELL so take-profit triggers often
        recs_yes = get_price_history_for_token(yes_id, history, context.get("pma_data_dir"), lookback_seconds=LOOKBACK_SECONDS)
        if len(recs_yes) >= 2:
            recent_all = [x["mid"] for x in recs_yes[:-1]]
            recent = recent_all[-RECENT_POINTS_SELL:] if len(recent_all) >= RECENT_POINTS_SELL else recent_all
            avg = sum(recent) / len(recent) if recent else mid
            if avg > 0:
                deviation = (mid - avg) / avg
                if deviation <= -DEVIATION_BUY:
                    signals.append(Signal(
                        condition_id=str(condition_id),
                        token_id=yes_id,
                        side="BUY",
                        size_usd=default_size,
                        reason=f"Mean reversion: price {mid:.2f} is {deviation:.1%} below recent avg {avg:.2f}",
                        ev=0.0,
                        strategy="mean_reversion",
                        title=title,
                        price=mid,
                    ))
                elif deviation >= DEVIATION_SELL:
                    pos = current_positions.get(yes_id) or {}
                    have = float(pos.get("size", 0) or pos.get("size_usd", 0))
                    if have > 0:
                        size = min(default_size, have)
                        signals.append(Signal(
                            condition_id=str(condition_id),
                            token_id=yes_id,
                            side="SELL",
                            size_usd=size,
                            reason=f"Mean reversion: price {mid:.2f} is {deviation:.1%} above recent avg {avg:.2f}",
                            ev=0.0,
                            strategy="mean_reversion",
                            title=title,
                            price=mid,
                        ))
        # Check NO side (price = 1-mid); same short window for SELL
        if no_id:
            recs_no = get_price_history_for_token(no_id, history, context.get("pma_data_dir"), lookback_seconds=LOOKBACK_SECONDS)
            if len(recs_no) >= 2:
                no_price = 1.0 - mid
                recent_all = [x["mid"] for x in recs_no[:-1]]
                recent = recent_all[-RECENT_POINTS_SELL:] if len(recent_all) >= RECENT_POINTS_SELL else recent_all
                avg = sum(recent) / len(recent) if recent else no_price
                if avg > 0:
                    deviation = (no_price - avg) / avg
                    if deviation <= -DEVIATION_BUY:
                        signals.append(Signal(
                            condition_id=str(condition_id),
                            token_id=no_id,
                            side="BUY",
                            size_usd=default_size,
                            reason=f"Mean reversion NO: price {no_price:.2f} is {deviation:.1%} below recent avg {avg:.2f}",
                            ev=0.0,
                            strategy="mean_reversion",
                            title=title,
                            price=no_price,
                        ))
                    elif deviation >= DEVIATION_SELL:
                        pos = current_positions.get(no_id) or {}
                        have = float(pos.get("size", 0) or pos.get("size_usd", 0))
                        if have > 0:
                            size = min(default_size, have)
                            signals.append(Signal(
                                condition_id=str(condition_id),
                                token_id=no_id,
                                side="SELL",
                                size_usd=size,
                                reason=f"Mean reversion NO: price {no_price:.2f} is {deviation:.1%} above recent avg {avg:.2f}",
                                ev=0.0,
                                strategy="mean_reversion",
                                title=title,
                                price=no_price,
                            ))
        if len(signals) >= MAX_SIGNALS:
            break

    # SELL check for every position we hold (even if market not in this scan) — use position_token_prices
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
        entry = float(pos.get("avg_price", 0) or 0)
        # Simple take-profit: sell when current price is 2%+ above entry (so strategies actually close positions)
        if entry > 0 and price >= entry * (1.0 + TAKE_PROFIT_PCT):
            size = min(default_size, have)
            signals.append(Signal(
                condition_id=tid[:32],
                token_id=tid,
                side="SELL",
                size_usd=size,
                reason=f"Take-profit: now {price:.2f} >= entry {entry:.2f} +{TAKE_PROFIT_PCT:.0%}",
                ev=0.0,
                strategy="mean_reversion",
                title=(tid[:24] + "...") if len(tid) > 24 else tid,
                price=price,
            ))
            continue
        recs = get_price_history_for_token(tid, history, context.get("pma_data_dir"), lookback_seconds=LOOKBACK_SECONDS)
        recs.append({"t": now, "mid": price})
        recs = [x for x in recs if x["t"] > cutoff][-50:]
        history[tid] = recs
        if len(recs) < 2:
            continue
        recent_all = [x["mid"] for x in recs[:-1]]
        recent = recent_all[-RECENT_POINTS_SELL:] if len(recent_all) >= RECENT_POINTS_SELL else recent_all
        avg = sum(recent) / len(recent) if recent else price
        if avg <= 0:
            continue
        deviation = (price - avg) / avg
        if deviation >= DEVIATION_SELL:
            size = min(default_size, have)
            signals.append(Signal(
                condition_id=tid[:32],
                token_id=tid,
                side="SELL",
                size_usd=size,
                reason=f"Mean reversion: price {price:.2f} is {deviation:.1%} above recent avg {avg:.2f}",
                ev=0.0,
                strategy="mean_reversion",
                title=(tid[:24] + "...") if len(tid) > 24 else tid,
                price=price,
            ))

    _save_history(path, history)
    return signals
