#!/usr/bin/env python3
"""
Order book helpers for strategy and execution.
- book_effective_buy_price_for_size: VWAP and fillable size when buying (walk ask side).
- book_effective_sell_price_for_size: VWAP and fillable size when selling (walk bid side).
Used for price impact / slippage checks (STRATEGY_REFERENCES: Aleiah LMSR, execution).
"""

from typing import List, Tuple


def _parse_level(level: object) -> Tuple[float, float]:
    """(price, size) from dict or [price, size]."""
    if isinstance(level, dict):
        p = float(level.get("price", 0) or 0)
        s = float(level.get("size", 0) or 0)
        return p, s
    if isinstance(level, (list, tuple)) and len(level) >= 2:
        return float(level[0]), float(level[1])
    return 0.0, 0.0


def book_effective_buy_price_for_size(book: dict, size_shares: float) -> Tuple[float, float, float]:
    """
    Walk ask side to compute VWAP and fillable size when buying.
    Returns (vwap, worst_price, fillable_shares).
    If not enough depth, fillable < size_shares; vwap/worst are for fillable only.
    """
    asks = book.get("asks") or []
    if not asks or size_shares <= 0:
        return 0.0, 0.0, 0.0
    remaining = float(size_shares)
    total_usdc = 0.0
    worst_price = 0.0
    for level in asks:
        if remaining <= 0:
            break
        p, s = _parse_level(level)
        if p <= 0 or s <= 0:
            continue
        take = min(s, remaining)
        total_usdc += take * p
        if p > worst_price:
            worst_price = p
        remaining -= take
    fillable = size_shares - remaining
    if fillable <= 0:
        return 0.0, 0.0, 0.0
    vwap = total_usdc / fillable
    return vwap, worst_price, fillable


def book_effective_sell_price_for_size(book: dict, size_shares: float) -> Tuple[float, float, float]:
    """
    Walk bid side to compute VWAP and fillable size when selling.
    Returns (vwap, worst_price, fillable_shares).
    """
    bids = book.get("bids") or []
    if not bids or size_shares <= 0:
        return 0.0, 0.0, 0.0
    remaining = float(size_shares)
    total_usdc = 0.0
    worst_price = 1.0
    for level in bids:
        if remaining <= 0:
            break
        p, s = _parse_level(level)
        if p <= 0 or s <= 0:
            continue
        take = min(s, remaining)
        total_usdc += take * p
        if p < worst_price:
            worst_price = p
        remaining -= take
    fillable = size_shares - remaining
    if fillable <= 0:
        return 0.0, 0.0, 0.0
    vwap = total_usdc / fillable
    return vwap, worst_price, fillable


def depth_usdc(levels: List, num_levels: int = 5) -> float:
    """Sum (price * size) for first num_levels. Levels = list of {price, size} or [price, size]."""
    total = 0.0
    for level in levels[:num_levels]:
        p, s = _parse_level(level)
        total += p * s
    return total
