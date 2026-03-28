#!/usr/bin/env python3
"""
Signal generator: EV + Kelly from STRATEGY_REFERENCES.md.
Only emits signals when EV > 0; uses stored p (probabilities file).
Optional strategy modules can be composed (mean reversion, momentum, etc.).
"""

import json
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

# Default path for your probability estimates (token_id or condition_id -> p)
DEFAULT_PROBS_PATH = "probabilities.json"


@dataclass
class Signal:
    condition_id: str
    token_id: str
    side: str  # "BUY" or "SELL"
    size_usd: float
    reason: str
    ev: float = 0.0
    strategy: str = "ev_kelly"
    title: str = ""
    p: float = 0.0  # your probability (for calibration logging)
    limit_price: Optional[float] = None  # when set, execution prefers this (paper + live)
    price: Optional[float] = None  # strategy reference price (usually mid); execution prefers over raw ask/bid


def load_probabilities(path: str) -> Dict[str, float]:
    """Load token_id/condition_id -> p from JSON. Returns {} if missing."""
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
        return {k: float(v) for k, v in data.items() if isinstance(v, (int, float))}
    except Exception:
        return {}


def _get_yes_no_token_ids(market: dict) -> tuple:
    """(yes_token_id, no_token_id) from market tokens; (token0, token1) if only one token."""
    tokens = market.get("tokens") or []
    if len(tokens) >= 2:
        t0 = tokens[0]
        t1 = tokens[1]
        yes_id = t0.get("token_id", t0) if isinstance(t0, dict) else str(t0)
        no_id = t1.get("token_id", t1) if isinstance(t1, dict) else str(t1)
        return yes_id, no_id
    if tokens:
        t0 = tokens[0]
        tid = t0.get("token_id", t0) if isinstance(t0, dict) else str(t0)
        return tid, ""
    return "", ""


def is_liquid_book(stats: dict) -> bool:
    """True only when book has a real mid (not 1c/99c). No generic 0.50 — actual prices only."""
    bid = stats.get("best_bid")
    ask = stats.get("best_ask")
    if bid is not None and ask is not None:
        spread = float(ask) - float(bid)
        if spread > 0.50 or float(bid) <= 0.05 or float(ask) >= 0.95:
            return False
        return True
    mid = stats.get("mid")
    if mid is not None and 0.05 < float(mid) < 0.95:
        return True
    return False


def _sig_get(signal: Any, key: str) -> Any:
    if isinstance(signal, dict):
        return signal.get(key)
    return getattr(signal, key, None)


def strategy_execution_price(
    signal: Any,
    side: str,
    book: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[float], bool]:
    """
    Fill / limit price for paper and live: prefer strategy fields, then book.
    Returns (price_or_none, from_strategy) where from_strategy is True if limit_price or price was used.
    Order: limit_price, then price, then best_ask (BUY) / best_bid (SELL) from book.
    """
    book = book or {}
    bid = book.get("best_bid")
    ask = book.get("best_ask")
    lp = _sig_get(signal, "limit_price")
    if lp is not None:
        try:
            v = float(lp)
            if 0.01 <= v <= 0.99:
                return v, True
        except (TypeError, ValueError):
            pass
    p = _sig_get(signal, "price")
    if p is not None:
        try:
            v = float(p)
            if 0.01 <= v <= 0.99:
                return v, True
        except (TypeError, ValueError):
            pass
    if side == "BUY" and ask is not None:
        try:
            return float(ask), False
        except (TypeError, ValueError):
            pass
    if side == "SELL" and bid is not None:
        try:
            return float(bid), False
        except (TypeError, ValueError):
            pass
    return None, False


def ev_kelly_signals(
    passed_results: List[dict],
    bankroll_usd: float,
    probs_path: str = DEFAULT_PROBS_PATH,
    kelly_fraction: float = 0.5,
    min_ev: float = 0.0,
    max_fraction_per_bet: float = 0.25,
    extra_probs: Optional[Dict[str, float]] = None,
    current_positions: Optional[Dict[str, Any]] = None,
    min_size_floor: Optional[float] = None,
) -> List[Signal]:
    """
    Generate signals from passed scanner results using EV and Kelly (STRATEGY_REFERENCES: Domer).
    EV_yes = p - price; EV_no = price - p. Trade only when EV > 0 (buy YES or NO accordingly).
    Size = half-Kelly by default; b = (1-price)/price for YES, (1-(1-price))/(1-price) for NO.
    extra_probs: optional overlay (e.g. paper-demo synthetic p) keyed by token_id/condition_id.
    current_positions: token_id -> {size, avg_price}; skip BUY for tokens we already hold (no repeat same trade).
    min_size_floor: if set (e.g. POLYMARKET_ORDER_SIZE), use max(Kelly size, floor) so small edges don't always give tiny same size.
    """
    probs = dict(load_probabilities(probs_path))
    positions = current_positions or {}
    if extra_probs:
        probs.update(extra_probs)
    signals: List[Signal] = []
    for r in passed_results:
        if not r.get("pass"):
            continue
        token_id_yes = r.get("token_id") or ""
        market = r.get("market") or {}
        yes_id, no_id = _get_yes_no_token_ids(market)
        if not yes_id:
            yes_id = token_id_yes
        condition_id = market.get("conditionId") or market.get("condition_id") or yes_id
        title = r.get("title") or ""
        stats = r.get("book_stats") or {}
        mid = stats.get("mid")
        if mid is None or mid <= 0:
            continue
        if not is_liquid_book(stats):
            continue  # no actual price (e.g. 1c/99c → generic 0.50); use strategies on liquid pools only
        price = float(mid)
        # p lookup by either token or condition
        p = probs.get(yes_id) or probs.get(no_id) or probs.get(condition_id)
        if p is None:
            continue
        p = max(0.0, min(1.0, float(p)))

        ev_yes = p - price
        ev_no = price - p
        # Choose side with positive EV
        if ev_yes > min_ev and ev_yes >= ev_no:
            token_id = yes_id
            # Skip if we already have a position in this token (avoid same trade every cycle)
            if positions and (positions.get(token_id) or {}).get("size", 0) > 0:
                continue
            ev = ev_yes
            # Kelly for YES: b = (1-price)/price, f* = (b*p - q)/b
            if price <= 0 or price >= 1:
                continue
            b = (1 - price) / price
            q = 1 - p
            f_star = (b * p - q) / b if b else 0
            reason = f"EV_yes={ev:.3f} (p={p:.2f} > price={price:.2f})"
        elif ev_no > min_ev:
            if not no_id:
                continue
            token_id = no_id
            # Skip if we already have a position in this token (avoid same trade every cycle)
            if positions and (positions.get(token_id) or {}).get("size", 0) > 0:
                continue
            ev = ev_no
            # Kelly for NO: effective "price" for NO is (1-price), effective p for NO is (1-p)
            no_price = 1 - price
            if no_price <= 0 or no_price >= 1:
                continue
            b = (1 - no_price) / no_price  # = price / (1-price)
            q = p  # prob we lose on NO
            p_no = 1 - p
            f_star = (b * p_no - q) / b if b else 0
            reason = f"EV_no={ev:.3f} (price={price:.2f} > p={p:.2f})"
        else:
            continue

        f_star = max(0.0, min(max_fraction_per_bet, f_star * kelly_fraction))
        if f_star <= 0:
            continue
        size_usd = bankroll_usd * f_star
        if min_size_floor is not None and min_size_floor > 0:
            size_usd = max(size_usd, min_size_floor)
        if size_usd < 0.5:
            continue
        signals.append(
            Signal(
                condition_id=str(condition_id),
                token_id=token_id,
                side="BUY",
                size_usd=round(size_usd, 2),
                reason=reason,
                ev=ev,
                strategy="ev_kelly",
                title=title[:60],
                p=p,
                price=price,
            )
        )

    # SELL when we hold a position and the edge has flipped (EV now negative)
    sell_size_floor = min_size_floor if (min_size_floor is not None and min_size_floor >= 1.0) else 10.0
    for tid, pos in positions.items():
        pos_size = float(pos.get("size", 0) or pos.get("size_usd", 0))
        if pos_size < 0.5:
            continue
        for r in passed_results:
            if not r.get("pass"):
                continue
            market = r.get("market") or {}
            yes_id, no_id = _get_yes_no_token_ids(market)
            if not yes_id:
                yes_id = r.get("token_id") or ""
            stats = r.get("book_stats") or {}
            mid = stats.get("mid")
            if mid is None or mid <= 0:
                continue
            if not is_liquid_book(stats):
                continue
            price = float(mid)
            condition_id = market.get("conditionId") or market.get("condition_id") or yes_id
            title = (r.get("title") or "")[:60]
            p = probs.get(yes_id) or probs.get(no_id) or probs.get(condition_id)
            if p is None:
                continue
            p = max(0.0, min(1.0, float(p)))
            ev_yes = p - price
            ev_no = price - p
            if tid == yes_id and ev_yes < 0:
                size_sell = min(pos_size, sell_size_floor)
                if size_sell >= 0.5:
                    signals.append(
                        Signal(
                            condition_id=str(condition_id),
                            token_id=tid,
                            side="SELL",
                            size_usd=round(size_sell, 2),
                            reason=f"EV_yes flipped negative ({ev_yes:.3f}): price {price:.2f} > p={p:.2f}",
                            ev=ev_yes,
                            strategy="ev_kelly",
                            title=title,
                            p=p,
                            price=price,
                        )
                    )
                break
            if no_id and tid == no_id and ev_no < 0:
                size_sell = min(pos_size, sell_size_floor)
                if size_sell >= 0.5:
                    signals.append(
                        Signal(
                            condition_id=str(condition_id),
                            token_id=tid,
                            side="SELL",
                            size_usd=round(size_sell, 2),
                            reason=f"EV_no flipped negative ({ev_no:.3f}): price {price:.2f} < p={p:.2f}",
                            ev=ev_no,
                            strategy="ev_kelly",
                            title=title,
                            p=p,
                            price=price,
                        )
                    )
                break

    return signals


def generate_signals(
    passed_results: List[dict],
    bankroll_usd: float,
    probs_path: str = DEFAULT_PROBS_PATH,
    kelly_fraction: float = 0.5,
    min_ev: float = 0.0,
    extra_strategies: Optional[List[Any]] = None,
    calibration_log_path: Optional[str] = None,
    extra_probs: Optional[Dict[str, float]] = None,
    current_positions: Optional[Dict[str, Any]] = None,
    min_size_floor: Optional[float] = None,
    position_token_prices: Optional[Dict[str, float]] = None,
    pma_data_dir: Optional[str] = None,
) -> List[Signal]:
    """
    Main entry: EV+Kelly signals plus any extra strategy modules.
    extra_strategies: list of callables (passed_results, bankroll_usd, context) -> List[Signal].
    When calibration_log_path is set and Brier score is high, kelly_fraction is reduced (dynamic Kelly).
    extra_probs: optional overlay for p (e.g. paper-demo synthetic probabilities per market).
    current_positions: skip BUY for tokens we already hold so we don't repeat the same trade every cycle.
    min_size_floor: min trade size (e.g. POLYMARKET_ORDER_SIZE); Kelly size = max(Kelly, floor) to avoid same tiny size every time.
    """
    # Dynamic Kelly from calibration (STRATEGY_REFERENCES: trade only when well-calibrated)
    effective_kelly = kelly_fraction
    if calibration_log_path and os.path.isfile(calibration_log_path):
        try:
            from bot.calibration import brier_score
            bs = brier_score(calibration_log_path)
            if bs is not None and bs > 0.25:
                effective_kelly = 0.25  # worse calibration -> more conservative
        except Exception:
            pass
    out: List[Signal] = ev_kelly_signals(
        passed_results,
        bankroll_usd,
        probs_path=probs_path,
        kelly_fraction=effective_kelly,
        min_ev=min_ev,
        extra_probs=extra_probs,
        current_positions=current_positions,
        min_size_floor=min_size_floor,
    )
    if extra_strategies:
        context = {
            "probs_path": probs_path,
            "calibration_log_path": calibration_log_path or "",
            "price_history_path": os.path.join(os.path.dirname(probs_path or "."), "price_history.json") if probs_path else "price_history.json",
            "event_calendar_path": os.path.join(os.path.dirname(probs_path or "."), "event_calendar.json") if probs_path else "event_calendar.json",
            "current_positions": current_positions or {},
            "order_size": min_size_floor,
            "position_token_prices": position_token_prices or {},
            "pma_data_dir": pma_data_dir,
        }
        for fn in extra_strategies:
            try:
                out.extend(fn(passed_results, bankroll_usd, context))
            except Exception:
                pass
    return out
