"""New market sniper: trade when market was created recently and mispriced vs our p."""

from typing import Any, Dict, List

from ..signals import Signal, load_probabilities

# Markets created within this many hours are "new"
NEW_MARKET_HOURS = 6
# Min mispricing (|p - price|) to signal
MIN_MISPRICING = 0.05
DEFAULT_PROBS_PATH = "probabilities.json"
MAX_SIGNALS = 5


def new_market_sniper_signals(
    passed_results: List[dict],
    bankroll_usd: float,
    context: Dict[str, Any],
) -> List[Signal]:
    probs_path = context.get("probs_path") or DEFAULT_PROBS_PATH
    probs = load_probabilities(probs_path)
    if not probs:
        return []
    signals: List[Signal] = []
    order_size = (context or {}).get("order_size")
    default_size = float(order_size) if order_size is not None and order_size >= 1.0 else min(10.0, bankroll_usd * 0.05)
    try:
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
    except Exception:
        return []

    for r in passed_results:
        if not r.get("pass"):
            continue
        market = r.get("market") or {}
        # Gamma API provides creation time; CLOB may not. Check common keys.
        created = market.get("createdAt") or market.get("created_at") or market.get("startDate") or market.get("start_date")
        if not created:
            continue
        try:
            if isinstance(created, (int, float)):
                created_dt = datetime.fromtimestamp(created, tz=timezone.utc)
            else:
                created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            age_hours = (now - created_dt).total_seconds() / 3600
        except Exception:
            continue
        if age_hours > NEW_MARKET_HOURS:
            continue
        token_id = r.get("token_id") or ""
        condition_id = market.get("conditionId") or market.get("condition_id") or token_id
        p = probs.get(token_id) or probs.get(condition_id)
        if p is None:
            continue
        p = max(0, min(1, float(p)))
        stats = r.get("book_stats") or {}
        mid = stats.get("mid")
        if mid is None or mid <= 0:
            continue
        price = float(mid)
        mispricing = abs(p - price)
        if mispricing < MIN_MISPRICING:
            continue
        ev = p - price
        if ev <= 0:
            continue
        title = (r.get("title") or "")[:60]
        signals.append(Signal(
            condition_id=str(condition_id),
            token_id=token_id,
            side="BUY",
            size_usd=default_size,
            reason=f"New market sniper: created {age_hours:.1f}h ago, p={p:.2f} vs price={price:.2f} (mispricing {mispricing:.2f})",
            ev=ev,
            strategy="new_market_sniper",
            title=title,
            price=price,
        ))
        if len(signals) >= MAX_SIGNALS:
            break

    return signals
