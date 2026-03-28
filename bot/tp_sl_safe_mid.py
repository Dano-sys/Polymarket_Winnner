"""
Safe mid resolution for take-profit / stop-loss and PnL marking.

When the CLOB returns midpoint 0 (no book / closed / illiquid), falling back to a
WebSocket stale-cache tick (e.g. $0.0005) can look like ~-100% unrealized loss and
trigger a false stop-loss. Callers should use resolve_mid_for_tp_sl() instead of
unconditionally using stale_cache when clob_mid is 0.
"""

from __future__ import annotations

import re
from typing import Optional, Tuple


def resolve_mid_for_tp_sl(
    clob_mid: Optional[float],
    stale_cache_mid: Optional[float],
    entry_price: float,
) -> Tuple[Optional[float], str]:
    """
    Return (mid, note) for TP/SL and position PnL. mid is None => skip TP/SL this cycle.

    Rules:
    - If CLOB mid is a positive number, use it.
    - If CLOB mid is exactly 0, do not substitute stale_cache (prevents false SL).
    - If CLOB mid is None, only use stale if it is plausible vs entry (guards bad ticks).
    """
    ep = float(entry_price) if entry_price is not None else 0.0

    if clob_mid is not None:
        cm = float(clob_mid)
        if cm > 0:
            return cm, "clob_mid"
        if cm == 0.0:
            return None, "skip: clob_mid=0 (stale ignored for TP/SL)"

    if stale_cache_mid is None:
        return None, "skip: no mid (clob None, no stale)"

    s = float(stale_cache_mid)
    if s <= 0:
        return None, "skip: stale<=0"

    # CLOB was None (never fetched or missing): stale can still be garbage — sanity vs entry
    if ep >= 0.15 and s < 0.02:
        return None, "skip: stale vs entry implausible (likely bad tick)"
    if ep > 0.05 and s < ep * 0.05:
        return None, "skip: stale << entry (likely bad tick)"

    return s, "stale_only_fallback"


def is_orderbook_missing_error(exc: BaseException) -> bool:
    """True when CLOB says the orderbook/token no longer exists (resolved/delisted)."""
    msg = str(exc).lower()
    if "does not exist" in msg and "orderbook" in msg:
        return True
    err = getattr(exc, "error_message", None)
    if isinstance(err, dict) and "error" in err:
        e = str(err["error"]).lower()
        if "does not exist" in e and "orderbook" in e:
            return True
    if isinstance(err, str) and "orderbook" in err.lower() and "does not exist" in err.lower():
        return True
    return bool(re.search(r"orderbook\s+\d+\s+does not exist", msg, re.I))


def unrealized_pnl_fraction(current_mid: float, entry: float) -> float:
    """Return (mid - entry) / entry when entry > 0; else 0.0."""
    if entry is None or float(entry) <= 0:
        return 0.0
    return (float(current_mid) - float(entry)) / float(entry)
