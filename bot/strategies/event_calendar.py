"""Event calendar: trade when resolution is soon and EV > 0 (p from file)."""

import json
import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

from ..signals import Signal, load_probabilities

# File: condition_id or token_id -> ISO resolution datetime
CALENDAR_PATH = "event_calendar.json"
# Only signal for events within this many days
DAYS_AHEAD = 14
DEFAULT_PROBS_PATH = "probabilities.json"
MIN_EV = 0.02
MAX_SIGNALS = 10


def _load_calendar(path: str) -> Dict[str, str]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def event_calendar_signals(
    passed_results: List[dict],
    bankroll_usd: float,
    context: Dict[str, Any],
) -> List[Signal]:
    calendar_path = context.get("event_calendar_path") or CALENDAR_PATH
    probs_path = context.get("probs_path") or DEFAULT_PROBS_PATH
    calendar = _load_calendar(calendar_path)
    probs = load_probabilities(probs_path)
    if not calendar or not probs:
        return []
    signals: List[Signal] = []
    order_size = (context or {}).get("order_size")
    default_size = float(order_size) if order_size is not None and order_size >= 1.0 else min(15.0, bankroll_usd * 0.05)
    try:
        now = datetime.now(timezone.utc)
        cutoff = now + timedelta(days=DAYS_AHEAD)
    except Exception:
        return []

    for r in passed_results:
        if not r.get("pass"):
            continue
        token_id = r.get("token_id") or ""
        market = r.get("market") or {}
        condition_id = str(market.get("conditionId") or market.get("condition_id") or token_id)
        resolution_str = calendar.get(condition_id) or calendar.get(token_id)
        if not resolution_str:
            continue
        try:
            res_dt = datetime.fromisoformat(resolution_str.replace("Z", "+00:00"))
            if res_dt.tzinfo is None:
                res_dt = res_dt.replace(tzinfo=timezone.utc)
        except Exception:
            continue
        if res_dt < now or res_dt > cutoff:
            continue
        p = probs.get(token_id) or probs.get(condition_id)
        if p is None:
            continue
        p = max(0, min(1, float(p)))
        stats = r.get("book_stats") or {}
        mid = stats.get("mid")
        if mid is None or mid <= 0:
            continue
        price = float(mid)
        ev = p - price
        if ev < MIN_EV:
            continue
        title = (r.get("title") or "")[:60]
        signals.append(Signal(
            condition_id=condition_id,
            token_id=token_id,
            side="BUY",
            size_usd=default_size,
            reason=f"Event calendar: resolves {res_dt.date()}, EV={ev:.3f} (p={p:.2f} > price={price:.2f})",
            ev=ev,
            strategy="event_calendar",
            title=title,
            price=price,
        ))
        if len(signals) >= MAX_SIGNALS:
            break

    return signals
