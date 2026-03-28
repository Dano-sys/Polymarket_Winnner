"""
Helpers for copy-trading bots (use from the project that deploys to Fly).

- Activity dedup: stop re-processing the same leader trades every poll when the API
  replays activity (fixes repeated VWAP / SKIP noise).
- Daily cap: optional clip of copy size to remaining room instead of rejecting
  whenever proposed_notional > cap - spent (fixes $197 + $12 > $200 always skipping).

TP/SL: import resolve_mid_for_tp_sl / is_orderbook_missing_error from tp_sl_safe_mid.
"""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from typing import Optional, Tuple

from .tp_sl_safe_mid import is_orderbook_missing_error, resolve_mid_for_tp_sl  # noqa: F401


def activity_fingerprint(
    *,
    trader: str,
    side: str,
    leader_size: float,
    price: float,
    market_key: str = "",
    ts: Optional[float] = None,
) -> str:
    """
    Stable id for a leader activity row when no exchange trade id exists.

    market_key: condition_id, slug, or title — whatever is stable for that market.
    ts: unix seconds from API if available (strongly recommended).
    """
    parts = [
        (trader or "").strip().lower(),
        (side or "").strip().upper(),
        f"{float(leader_size):.6f}",
        f"{float(price):.6f}",
        (market_key or "").strip()[:256],
        "" if ts is None else f"{float(ts):.3f}",
    ]
    raw = "|".join(parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


class ActivityDeduper:
    """LRU-ish set of seen fingerprints so replayed activity is ignored."""

    def __init__(self, max_keys: int = 50_000) -> None:
        self._max = max(1000, int(max_keys))
        self._seen: OrderedDict[str, None] = OrderedDict()

    def is_new(self, fingerprint: str) -> bool:
        """True the first time this fingerprint appears; False on repeats."""
        fp = fingerprint.strip()
        if not fp:
            return True
        if fp in self._seen:
            self._seen.move_to_end(fp)
            return False
        self._seen[fp] = None
        if len(self._seen) > self._max:
            self._seen.popitem(last=False)
        return True


def clip_copy_notional_to_daily_cap(
    spent_today_usd: float,
    daily_cap_usd: float,
    proposed_notional_usd: float,
    *,
    min_clip_usd: float = 1.0,
) -> Tuple[Optional[float], str]:
    """
    Returns (notional_to_use, note).

    If proposed would exceed the cap but there is room >= min_clip_usd, returns that
    room so the bot can still copy a partial size instead of skipping entirely.
    """
    cap = float(daily_cap_usd)
    spent = max(0.0, float(spent_today_usd))
    prop = max(0.0, float(proposed_notional_usd))
    room = max(0.0, cap - spent)
    if room < float(min_clip_usd):
        return None, "skip: daily cap exhausted"
    if prop <= 0:
        return None, "skip: proposed notional 0"
    if prop <= room + 1e-9:
        return prop, "ok"
    return room, f"clip_to_cap: {prop:.2f} -> {room:.2f}"
