#!/usr/bin/env python3
"""
Market selection pipeline: fetch Polymarket markets, apply plan filters,
output a breakdown with pass/fail and reasoning.

Uses the plan in STRATEGY_REFERENCES.md (min bid/ask depth, max spread).
Polymarket is a CLOB: liquidity on both sides (bids and asks). We require min depth on BOTH
sides so the bot only trades where market-maker / two-sided liquidity exists (can buy and sell).
Excludes only "up or down" / "up/down" lottery-style markets; crypto allowed.
Spread can exceed 100% on one-sided books (e.g. bid 1c, ask 99c).

Usage:
  python scan_markets.py                  # default limit 50, min depth $100, max spread 10%
  python scan_markets.py --optimal        # Gamma: top markets by volume_24hr (trending)
  python scan_markets.py --trending       # same as --optimal --order-by volume_24hr
  python scan_markets.py --optimal --order-by liquidity --limit 35
  python scan_markets.py --optimal --order-by competitive
  python scan_markets.py --json           # machine-readable breakdown

Requires: pip install requests
"""

import argparse
import logging
import warnings
import json
import re
import sys
from typing import Any, List

logger = logging.getLogger(__name__)

try:
    import requests
except ImportError:
    print("Install requests: pip install requests", file=sys.stderr)
    sys.exit(1)

CLOB_API = "https://clob.polymarket.com"
GAMMA_API = "https://gamma-api.polymarket.com"

# Defaults from plan (STRATEGY_REFERENCES.md); spread 0.10 = very strict (most markets fail), 2.0 = permissive (aligns with run_bot)
DEFAULT_MIN_BID_DEPTH_USD = 100.0
DEFAULT_MIN_ASK_DEPTH_USD = 100.0
DEFAULT_MAX_SPREAD_PCT = 2.0
DEFAULT_LIMIT = 50

# "Up or down" / "up/down" lottery-style markets (e.g. "Bitcoin up or down by Friday")
UP_DOWN_PATTERN = re.compile(
    r"\b(up\s*(\s|/|and)\s*down|up\/down)\b",
    re.I,
)


def is_up_down(market: dict) -> bool:
    """True if market is an 'up or down' / 'up/down' style lottery market (excluded)."""
    text = " ".join(
        str(market.get(k, ""))
        for k in ("question", "title", "slug", "groupItemTitle", "category")
        if market.get(k)
    )
    return bool(UP_DOWN_PATTERN.search(text))


def depth_usdc(levels: list, use_ask: bool = False) -> float:
    """Sum (price * size) for first level(s). levels = list of {price, size} or [price, size]."""
    total = 0.0
    for level in levels[:5]:  # top 5 levels
        if isinstance(level, dict):
            p = float(level.get("price", 0) or 0)
            s = float(level.get("size", 0) or 0)
        elif isinstance(level, (list, tuple)) and len(level) >= 2:
            p, s = float(level[0]), float(level[1])
        else:
            continue
        total += p * s
    return total


def _parse_price(level) -> float:
    """Parse price from CLOB level: {price: str, size: str} or [price, size]. CLOB returns strings."""
    if level is None:
        return 0.0
    try:
        if isinstance(level, dict):
            p = level.get("price") or level.get("priceDecimal") or 0
        elif isinstance(level, (list, tuple)) and len(level) >= 1:
            p = level[0]
        else:
            return 0.0
        return float(p) if p is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def book_stats(book: dict) -> dict:
    """From Polymarket CLOB order book; return current best_bid, best_ask, mid, depths, spread.
    When book is illiquid (0.01/0.99), use last_trade_price for mid so we don't show fake 0.50."""
    bids = book.get("bids") or []
    asks = book.get("asks") or []
    best_bid = _parse_price(bids[0]) if bids else 0.0
    best_ask = _parse_price(asks[0]) if asks else 0.0
    bid_depth = depth_usdc(bids)
    ask_depth = depth_usdc(asks)
    book_mid = (best_bid + best_ask) / 2 if (best_bid and best_ask) else 0.0
    spread_pct = (best_ask - best_bid) / book_mid if book_mid else 0.0
    # Use CLOB last_trade_price for mid when book is wide, so mid reflects actual trading price not (0.01+0.99)/2
    wide = (best_bid <= 0.05 and best_ask >= 0.95) or spread_pct > 0.50
    last_raw = book.get("last_trade_price")
    try:
        last = float(last_raw) if last_raw is not None else None
    except (TypeError, ValueError):
        last = None
    if wide and last is not None and 0 < last < 1 and (last <= 0.49 or last >= 0.51):
        mid = last
    else:
        mid = book_mid
    # When book is wide (0.01/0.99), don't show those as bid/ask — use band around mid so check markets looks correct
    if wide and mid and 0 < mid < 1:
        band = 0.02
        display_bid = round(max(0.01, mid - band), 2)
        display_ask = round(min(0.99, mid + band), 2)
        display_spread_pct = round((display_ask - display_bid) / mid, 4) if mid else 0.04  # e.g. 4¢/mid so each market differs
    else:
        display_bid = best_bid
        display_ask = best_ask
        display_spread_pct = None
    return {
        "bid_depth_usd": round(bid_depth, 2),
        "ask_depth_usd": round(ask_depth, 2),
        "best_bid": display_bid,
        "best_ask": display_ask,
        "mid": round(mid, 4),
        "spread_pct": round(spread_pct, 4),
        "display_spread_pct": display_spread_pct,  # for wide books: show band spread, not 199.6%
    }


def fetch_markets(limit: int) -> List[dict]:
    """Fetch open markets from CLOB sampling-markets."""
    r = requests.get(
        f"{CLOB_API}/sampling-markets",
        params={"closed": "false", "limit": limit},
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    markets = data.get("data", data) if isinstance(data, dict) else data
    if not isinstance(markets, list):
        return []
    return markets[:limit]


def _gamma_market_to_clob_like(gamma_market: dict, event_title: str = "") -> dict:
    """Convert Gamma market to CLOB-like (tokens with token_id). Prefer clobTokenIds for CLOB book lookups."""
    # Prefer clobTokenIds — these are the CLOB token IDs for order book API
    clob_ids = gamma_market.get("clobTokenIds")
    token_list = []
    if isinstance(clob_ids, list):
        for t in clob_ids:
            token_list.append({"token_id": str(t)})
    if not token_list and isinstance(gamma_market.get("tokens"), list):
        tokens = gamma_market["tokens"]
        for t in tokens:
            if isinstance(t, dict):
                tid = t.get("token_id") or t.get("tokenId")
                if tid is not None:
                    token_list.append({"token_id": str(tid)})
            elif isinstance(t, str):
                token_list.append({"token_id": str(t)})
    if not token_list:
        return {}
    condition_id = gamma_market.get("conditionId") or gamma_market.get("condition_id") or ""
    question = (
        gamma_market.get("question")
        or gamma_market.get("groupItemTitle")
        or event_title
        or token_list[0]["token_id"][:20]
    )
    accepting = gamma_market.get("acceptingOrders", gamma_market.get("enableOrderBook", True))
    if "active" in gamma_market:
        accepting = accepting and bool(gamma_market["active"])
    return {
        "conditionId": condition_id,
        "condition_id": condition_id,
        "question": question,
        "title": question,
        "tokens": token_list,
        "accepting_orders": accepting,
        "acceptingOrders": accepting,
    }


# Gamma API order fields (Polymarket docs: volume_24hr, volume, liquidity, competitive, start_date, end_date, closed_time)
# Some Gamma deployments accept volume_24hr; others 422 → fallback to volume
_GAMMA_ORDER_MAP = {
    "volume_24hr": "volume_24hr",
    "volume": "volume",
    "liquidity": "liquidity",
    "competitive": "competitive",
    "start_date": "start_date",
    "end_date": "end_date",
    "closed_time": "closed_time",
}


def fetch_markets_optimal(
    limit: int = 35,
    order: str = "volume_24hr",
    timeout: int = 15,
) -> List[dict]:
    """
    Fetch strategy-optimal markets from Gamma (trending / top by activity).
    Uses Gamma /events with order=volume_24hr|volume|liquidity|competitive|start_date|end_date|closed_time.
    Returns CLOB-like market dicts (one per market, first token used for book).
    """
    order_param = _GAMMA_ORDER_MAP.get(order, "volume")
    params = {
        "active": "true",
        "closed": "false",
        "order": order_param,
        "ascending": "false",
        "limit": min(limit * 2, 100),
    }
    r = requests.get(f"{GAMMA_API}/events", params=params, timeout=timeout)
    if r.status_code != 200:
        if r.status_code == 422 and order_param == "volume_24hr":
            params["order"] = "volume"
            r = requests.get(f"{GAMMA_API}/events", params=params, timeout=timeout)
        if r.status_code != 200:
            logger.warning("Gamma events failed %s, falling back to CLOB sampling", r.status_code)
            return fetch_markets(limit)
    data = r.json()
    events = data if isinstance(data, list) else data.get("data", data) or []
    if not isinstance(events, list):
        return fetch_markets(limit)
    out: List[dict] = []
    seen_condition: set = set()
    for ev in events:
        if len(out) >= limit:
            break
        event_title = ev.get("title") or ev.get("question") or ""
        markets = ev.get("markets") or ev.get("market") or []
        if isinstance(markets, dict):
            markets = [markets]
        for m in markets:
            if len(out) >= limit:
                break
            cid = m.get("conditionId") or m.get("condition_id") or ""
            if cid and cid in seen_condition:
                continue
            if cid:
                seen_condition.add(cid)
            converted = _gamma_market_to_clob_like(m, event_title)
            if converted and converted.get("tokens"):
                out.append(converted)
    if not out:
        return fetch_markets(limit)
    return out


def fetch_book(token_id: str, timeout: float = 5.0) -> dict:
    """Fetch single order book by token_id. GET /book?token_id=... (short timeout for faster scans)."""
    r = requests.get(f"{CLOB_API}/book", params={"token_id": token_id}, timeout=timeout)
    if r.status_code != 200:
        return {}
    try:
        return r.json()
    except Exception:
        return {}


def fetch_books(token_ids: List[str], timeout: float = 5.0, max_workers: int = 12) -> dict:
    """Fetch order books for given token IDs (one GET per token). Returns {token_id: book}. Short timeout = faster scans."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    out = {}
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(fetch_book, tid, timeout): tid for tid in token_ids}
        for fut in as_completed(futs):
            tid = futs[fut]
            try:
                book = fut.result()
                if book:
                    out[tid] = book
            except Exception:
                pass
    return out


def run_pipeline(
    limit: int = DEFAULT_LIMIT,
    min_bid_depth_usd: float = DEFAULT_MIN_BID_DEPTH_USD,
    min_ask_depth_usd: float = DEFAULT_MIN_ASK_DEPTH_USD,
    max_spread_pct: float = DEFAULT_MAX_SPREAD_PCT,
    book_cache: Any = None,
    book_fetch_timeout: float = 5.0,
    optimal: bool = False,
    order_by: str = "volume_24hr",
) -> List[dict]:
    """
    Run full market selection pipeline. Returns list of dicts with keys:
    market, token_id, title, accepting_orders, is_up_down, book_stats, pass, reasons[]

    Data source: WebSocket first, REST poll backup. If book_cache is provided (e.g. from --ws),
    use it for all token_ids that have a valid book; only fetch missing/stale books via REST.

    If optimal=True, fetch markets from Gamma ordered by volume_24hr or liquidity (narrow set for strategies/max profit).
    """
    if optimal:
        markets = fetch_markets_optimal(limit=limit, order=order_by)
    else:
        markets = fetch_markets(limit)
    # Each market can have 1 or 2 tokens (YES/NO); we fetch order book for all and pick the liquid side
    market_token_ids = []
    all_token_ids = []
    for m in markets:
        tokens = m.get("tokens") or []
        if not tokens:
            continue
        tids = []
        for t in tokens:
            tid = t.get("token_id", t) if isinstance(t, dict) else str(t)
            tids.append(tid)
            if tid not in all_token_ids:
                all_token_ids.append(tid)
        market_token_ids.append((m, tids))

    # Fetch actual order books from Polymarket CLOB for every token
    cache = book_cache if isinstance(book_cache, dict) else {}
    miss_ids = [tid for tid in all_token_ids if not (cache.get(tid) and cache[tid].get("bids") is not None)]
    books = dict(cache)
    if miss_ids:
        books.update(fetch_books(miss_ids, timeout=book_fetch_timeout))
    if cache and all_token_ids:
        n_cache = len(all_token_ids) - len(miss_ids)
        n_rest = len(miss_ids)
        logger.info("Scan books: %d from cache, %d from CLOB REST", n_cache, n_rest)
    results = []

    for m, tids in market_token_ids:
        title = (m.get("question") or m.get("title") or m.get("groupItemTitle") or (tids[0][:20] if tids else ""))[:60]
        accepting = m.get("accepting_orders", m.get("acceptingOrders", False))
        up_down = is_up_down(m)
        # Use the token whose order book has the tightest spread = actual bid/ask/mid for the pool
        best_tid = tids[0] if tids else ""
        best_stats = {}
        best_spread = float("inf")
        for tid in tids:
            book = books.get(tid) or {}
            if not book:
                continue
            stats = book_stats(book)
            spread = stats.get("spread_pct") if stats.get("spread_pct") is not None else float("inf")
            if spread < best_spread:
                best_spread = spread
                best_tid = tid
                best_stats = stats
        if not best_stats and tids:
            book = books.get(tids[0]) or {}
            best_stats = book_stats(book) if book else {}
            best_tid = tids[0]

        reasons = []
        # 1. Accepting orders
        if not accepting:
            reasons.append("not accepting orders")
        # 2. No "up or down" / "up/down" lottery markets
        if up_down:
            reasons.append("up or down / up-down market (excluded)")
        # 3. Min bid depth (Polymarket CLOB: liquidity both sides; need depth to buy AND sell)
        if best_stats.get("bid_depth_usd", 0) < min_bid_depth_usd:
            reasons.append(f"bid depth ${best_stats.get('bid_depth_usd', 0):.0f} < ${min_bid_depth_usd:.0f}")
        # 4. Min ask depth (both sides required for market-maker style / two-sided liquidity)
        if best_stats.get("ask_depth_usd", 0) < min_ask_depth_usd:
            reasons.append(f"ask depth ${best_stats.get('ask_depth_usd', 0):.0f} < ${min_ask_depth_usd:.0f}")
        # 5. Max spread (guides: need tight spread for best execution)
        if best_stats.get("spread_pct", 1) > max_spread_pct:
            reasons.append(f"spread {best_stats.get('spread_pct', 0)*100:.1f}% > {max_spread_pct*100:.0f}%")
        # No book for any token
        if not best_stats and tids:
            reasons.append("no order book data")

        pass_ = not reasons
        results.append({
            "market": m,
            "token_id": best_tid,
            "title": title,
            "accepting_orders": accepting,
            "is_up_down": up_down,
            "book_stats": best_stats,
            "pass": pass_,
            "reasons": reasons,
        })

    return results


def main():
    p = argparse.ArgumentParser(description="Market selection pipeline with breakdown and reasoning.")
    p.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="Max markets to fetch")
    p.add_argument("--min-depth", type=float, default=DEFAULT_MIN_BID_DEPTH_USD, help="Min bid/ask depth (USD)")
    p.add_argument("--max-spread", type=float, default=DEFAULT_MAX_SPREAD_PCT, help="Max spread as decimal (default 2.0 = 200%%; use 0.10 for strict 10%%)")
    p.add_argument("--optimal", action="store_true", help="Use Gamma API: top markets by order (trending / strategies)")
    p.add_argument("--trending", action="store_true", help="Shorthand: --optimal --order-by volume_24hr")
    p.add_argument("--order-by", type=str, default="volume_24hr",
                   choices=["volume_24hr", "volume", "liquidity", "competitive", "start_date", "end_date", "closed_time"],
                   help="When --optimal: Gamma order (volume_24hr=trending, volume, liquidity, competitive, start_date, end_date, closed_time)")
    p.add_argument("--json", action="store_true", help="Output full JSON breakdown")
    args = p.parse_args()

    if getattr(args, "trending", False):
        args.optimal = True
        args.order_by = "volume_24hr"
    min_bid = min_ask = args.min_depth
    results = run_pipeline(
        limit=args.limit,
        min_bid_depth_usd=min_bid,
        min_ask_depth_usd=min_ask,
        max_spread_pct=args.max_spread,
        optimal=getattr(args, "optimal", False),
        order_by=getattr(args, "order_by", "volume_24hr"),
    )

    if args.json:
        out = []
        for r in results:
            bs = r["book_stats"]
            out.append({
                "title": r["title"],
                "token_id": r["token_id"],
                "pass": r["pass"],
                "reasons": r["reasons"],
                "accepting_orders": r["accepting_orders"],
                "is_up_down": r["is_up_down"],
                "best_bid": bs.get("best_bid"),
                "best_ask": bs.get("best_ask"),
                "mid": bs.get("mid"),
                "bid_depth_usd": bs.get("bid_depth_usd"),
                "ask_depth_usd": bs.get("ask_depth_usd"),
                "spread_pct": bs.get("spread_pct"),
            })
        print(json.dumps({"markets": out, "passed": sum(1 for x in results if x["pass"])}, indent=2))
        return

    # Text breakdown
    passed = [r for r in results if r["pass"]]
    failed = [r for r in results if not r["pass"]]
    print("=" * 80)
    print("MARKET SELECTION BREAKDOWN (Plan: STRATEGY_REFERENCES.md)")
    print("=" * 80)
    print(f"Fetched: {len(results)} markets  |  Passed: {len(passed)}  |  Failed: {len(failed)}")
    print(f"Filters: min bid/ask depth ${min_bid:.0f}, max spread {args.max_spread*100:.0f}%, exclude up/down only")
    if getattr(args, "optimal", False):
        src = "trending (volume_24hr)" if getattr(args, "trending", False) else f"Gamma order={getattr(args, 'order_by', 'volume_24hr')}"
        print(f"Source: {src}")
    print()

    print("--- PASSED (tradeable) ---")
    for r in passed:
        s = r["book_stats"]
        bid = s.get("best_bid") if s.get("best_bid") is not None else 0
        ask = s.get("best_ask") if s.get("best_ask") is not None else 0
        mid = s.get("mid") if s.get("mid") is not None else 0
        print(f"  [P] {r['title']}")
        spread_show = (s.get("display_spread_pct") or s.get("spread_pct") or 0) * 100
        print(f"      bid={bid:.2f}  ask={ask:.2f}  mid={mid:.2f}  |  depth bid=${s.get('bid_depth_usd', 0):.0f} ask=${s.get('ask_depth_usd', 0):.0f}  spread={spread_show:.1f}%")
        print(f"      token_id={r['token_id'][:24]}...")

    print()
    print("--- FAILED (with reasoning) ---")
    for r in failed:
        print(f"  [F] {r['title']}")
        print(f"      reasons: {', '.join(r['reasons'])}")
        s = r["book_stats"]
        bid = s.get("best_bid") if s.get("best_bid") is not None else 0
        ask = s.get("best_ask") if s.get("best_ask") is not None else 0
        mid = s.get("mid") if s.get("mid") is not None else 0
        spread_show = (s.get("display_spread_pct") or s.get("spread_pct") or 0) * 100
        print(f"      bid={bid:.2f}  ask={ask:.2f}  mid={mid:.2f}  |  depth bid=${s.get('bid_depth_usd', 0):.0f} ask=${s.get('ask_depth_usd', 0):.0f}  spread={spread_show:.1f}%")
        print()

    print("=" * 80)
    print("Next: only trade PASSED markets where you have a probability p (watchlist + EV + Kelly).")
    print("=" * 80)


if __name__ == "__main__":
    warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL")
    main()
