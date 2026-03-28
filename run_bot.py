#!/usr/bin/env python3
"""
Main loop: scanner → signal generator → risk manager → execution engine.
Goal: as many profitable trades as possible, as fast as config allows, while following
all trading rules (EV, Kelly, risk, Brier, liquidity). No one-trade default — bot runs
continuously and trades whenever signals + risk approve.

Settings are driven by environment variables (no hardcoded config). Copy .env.example to .env.
Fallbacks when env is unset are in ENV_DEFAULTS only.

Usage:
  python run_bot.py                    # paper; many trades within rules (from env / .env)
  python run_bot.py --live             # live (POLYMARKET_LIVE=1, POLYMARKET_PRIVATE_KEY)
  python run_bot.py --optimal --ws     # or set POLYMARKET_OPTIMAL=1 POLYMARKET_WS=1 in env
  python run_bot.py --one-trade       # rare: one trade then exit (not the normal profit-max mode)
"""

import argparse
import logging
import os
import random
import sys
import time
import warnings

warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL")

# Ensure project root is on path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Optional: load .env from project root (pip install python-dotenv)
try:
    from dotenv import load_dotenv
    _root = os.path.dirname(os.path.abspath(__file__))
    load_dotenv(os.path.join(_root, ".env"))
except ImportError:
    pass

from scan_markets import run_pipeline as scan_run_pipeline, fetch_markets, fetch_markets_optimal

from bot.execution import PaperExecutionEngine, LiveExecutionEngine
from bot.risk import RiskManager, DEFAULT_KILL_SWITCH_FILE
from bot.signals import generate_signals, load_probabilities, is_liquid_book, strategy_execution_price, _get_yes_no_token_ids
from bot import memory as bot_memory
from bot import llm as bot_llm


def _strategy_triggers(strategy: str, entry: float, token_id: str, probs: dict):
    """
    Return (sell_txt, buy_txt, sell_trigger_price).
    sell_trigger_price is the numeric level at which we SELL (for distance calc), or None.
    """
    if not strategy or entry <= 0:
        return "—", "—", None
    s = (strategy or "").strip().lower()
    sell_price = None
    if s == "ev_kelly":
        p = probs.get(token_id)
        if p is not None:
            p = float(p)
            sell_price = p
            return "SELL when mid > %.2f (your p)" % p, "no add (already in)", sell_price
        return "SELL when mid > p (p=?)", "—", None
    if s == "mean_reversion":
        tp = round(entry * 1.02, 2)  # TAKE_PROFIT_PCT = 0.02
        sell_price = tp
        return "SELL when ≥%.2f (TP 2%%) or when ≥recent_avg+3%%" % tp, "BUY more when price drops 7%% below recent avg", sell_price
    if s == "momentum":
        return "SELL on reversal (price drops after run-up)", "BUY when price rises 3+ periods in a row", None
    if s == "liquidity_rewards":
        return "SELL when mean_reversion/EV/momentum say SELL (TP, flip, reversal); else at resolution", "BUY more at mid 0.45–0.55 (hedged)", None
    return "—", "—", None


def _display_pool_prices(bid, ask, mid):
    """Return (bid, ask, mid) for display. When book is wide (0.01/0.99), use band around mid so logs don't show .01/.99."""
    try:
        b = float(bid) if bid is not None else None
        a = float(ask) if ask is not None else None
        m = float(mid) if mid is not None else None
    except (TypeError, ValueError):
        return bid, ask, mid
    if b is not None and a is not None and b <= 0.05 and a >= 0.95 and m is not None and 0 < m < 1:
        band = 0.02
        return round(max(0.01, m - band), 2), round(min(0.99, m + band), 2), round(m, 2)
    return bid, ask, mid


def _distance_to_sell(now_price: float, sell_trigger: float) -> str:
    """e.g. '3¢ to SELL' or 'at SELL' or 'past SELL'."""
    if now_price is None or sell_trigger is None:
        return ""
    diff = sell_trigger - now_price
    cents = int(round(diff * 100))
    if cents > 0:
        return "%dc to SELL" % cents
    if cents == 0:
        return "at SELL"
    return "past SELL"


def _sell_at_short(strategy: str, entry: float, token_id: str, probs: dict) -> str:
    """One short line: at what price/condition does this strategy sell."""
    if not strategy or entry <= 0:
        return "—"
    s = (strategy or "").strip().lower()
    if s == "ev_kelly":
        p = probs.get(token_id)
        if p is not None:
            return "mid > %.2f (your p)" % float(p)
        return "mid > p (p=?)"
    if s == "mean_reversion":
        tp = round(entry * 1.02, 2)
        return "≥%.2f (TP 2%%) or ≥recent_avg+3%%" % tp
    if s == "momentum":
        return "on reversal (price drops after run-up)"
    if s == "liquidity_rewards":
        return "when MR/EV/momentum say SELL; else resolution"
    return "—"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("bot")

# Settings: env only. Fallbacks used only when env var is unset (see .env.example).
ENV_DEFAULTS = {
    "POLYMARKET_INTERVAL": 5,
    "POLYMARKET_LIMIT": 40,
    "POLYMARKET_MIN_DEPTH": 50.0,
    "POLYMARKET_MAX_SPREAD": 2.0,
    "POLYMARKET_PROBS": "probabilities.json",
    "POLYMARKET_PAPER_BALANCE": 1000.0,
    "POLYMARKET_TOP_MARKETS": 0,
    "POLYMARKET_MAX_SIGNALS_PER_CYCLE": 0,
    "POLYMARKET_PAPER_DEMO_MARKETS": 15,
    "POLYMARKET_ORDER_BY": "volume_24hr",
    "POLYMARKET_ORDER_SIZE": 20.0,
    "POLYMARKET_MIN_ORDER_USD": 1.0,
    "POLYMARKET_MAX_POSITION_USD": 50.0,
    "POLYMARKET_MAX_EXPOSURE_USD": 200.0,
    "POLYMARKET_MAX_DRAWDOWN_PCT": 0.10,
    "POLYMARKET_MAX_TRADES_PER_HOUR": 60,
    "POLYMARKET_BOOK_FETCH_TIMEOUT": 5.0,
    "POLYMARKET_KELLY_FRACTION": 0.5,
    "MIN_EV": 0.0,
    "CALIBRATION_LOG": "calibration_log.jsonl",
    "MAX_BRIER_FOR_TRADE": 0.25,
    "MIN_CALIBRATION_SAMPLES": 10,
    "POLYMARKET_STATUS_EVERY": 12,  # paper monitor: print status every N cycles (0=off; 12 ≈ 1 min at 5s interval)
    "POLYMARKET_ALLOWLIST": "",  # optional path to file with condition_id or token_id per line → only trade these (narrow, easier to maintain)
    "POLYMARKET_USE_LLM": 0,  # 1 = enable LLM layer (Claude) for p/recommendations; future, off by default
    "POLYMARKET_MEMORIES_PATH": "memories.json",  # per-market notes, p, pass/skip reasons (ANTHROPIC_AND_BOT_IDEAS)
    "POLYMARKET_KILL_SWITCH_FILE": "/tmp/polymarket_bot_kill",  # touch this file to halt bot
    "POLYMARKET_PMA_DATA_DIR": "",  # optional: path to pma data/polymarket/ for historical Parquet (calibration, strategies, backtest)
    "POLYMARKET_LOG_SCAN_DETAIL": 0,  # 1 = per-market bid/ask/mid lines each cycle (noisy); else one-line MARKETS summary
    "POLYMARKET_LOG_POSITIONS": "compact",  # summary | compact (one line/position) | full (multiline bid/ask/mid blocks)
}


def _env_int(key: str, default: int) -> int:
    v = os.environ.get(key)
    if v is None or v.strip() == "":
        return default
    try:
        return int(v.strip())
    except ValueError:
        return default


def _env_float(key: str, default: float) -> float:
    v = os.environ.get(key)
    if v is None or v.strip() == "":
        return default
    try:
        return float(v.strip())
    except ValueError:
        return default


def _env_bool(key: str, default: bool = False) -> bool:
    v = os.environ.get(key)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_str(key: str, default: str) -> str:
    v = os.environ.get(key)
    if v is None:
        return default
    return v.strip() or default


def _load_allowlist(path: str) -> set:
    """Load allowlist: one condition_id or token_id per line (strip, skip empty and #). Empty path → empty set (no filter)."""
    if not path or not os.path.isfile(path):
        return set()
    out = set()
    try:
        with open(path) as f:
            for line in f:
                line = line.split("#")[0].strip()
                if line:
                    out.add(line)
    except Exception:
        pass
    return out


def _log_scan_output(results, min_depth, max_spread):
    """Log full scan breakdown (passed/failed with reasons). Same format as scan_markets.py."""
    passed = [r for r in results if r.get("pass")]
    failed = [r for r in results if not r.get("pass")]
    logger.info("SCAN: %d passed | %d failed (min_depth=$%.0f max_spread=%.0f%%)",
                len(passed), len(failed), min_depth, max_spread * 100)
    for r in passed[:12]:
        s = r.get("book_stats") or {}
        bid, ask, mid = _display_pool_prices(s.get("best_bid"), s.get("best_ask"), s.get("mid"))
        bid = bid if bid is not None else 0
        ask = ask if ask is not None else 0
        mid = mid if mid is not None else 0
        logger.info("  [P] %s", (r.get("title") or "")[:50])
        spread_show = (s.get("display_spread_pct") or s.get("spread_pct") or 0) * 100
        logger.info("      bid=%.2f  ask=%.2f  mid=%.2f  |  depth bid=$%.0f ask=$%.0f  spread=%.1f%%",
                    bid, ask, mid, s.get("bid_depth_usd") or 0, s.get("ask_depth_usd") or 0, spread_show)
    if len(passed) > 12:
        logger.info("  ... and %d more passed", len(passed) - 12)
    for r in failed[:5]:
        logger.info("  [F] %s | %s", (r.get("title") or "")[:50], ", ".join(r.get("reasons", [])))
    if len(failed) > 5:
        logger.info("  ... and %d more failed", len(failed) - 5)


def _log_markets_passed(passed, min_depth, max_spread, max_show=15, detail: bool = False):
    """Log passed markets. detail=False: one summary line (clean). detail=True: per-market lines like scan_markets."""
    if not passed:
        logger.info("MARKETS: 0 passed (min_depth=$%.0f max_spread=%.0f%%)", min_depth, max_spread * 100)
        return
    logger.info("MARKETS: %d passed (min_depth=$%.0f max_spread=%.0f%%)", len(passed), min_depth, max_spread * 100)
    if not detail:
        tops = []
        for r in passed[:5]:
            s = r.get("book_stats") or {}
            _, _, mid = _display_pool_prices(s.get("best_bid"), s.get("best_ask"), s.get("mid"))
            m = mid if mid is not None else 0
            t = (r.get("title") or "")[:32].strip()
            if t:
                tops.append("%s … mid %.2f" % (t, m))
        if tops:
            logger.info("  top: %s%s", " | ".join(tops), (" | +%d more" % (len(passed) - 5)) if len(passed) > 5 else "")
        return
    for r in passed[:max_show]:
        s = r.get("book_stats") or {}
        bid, ask, mid = _display_pool_prices(s.get("best_bid"), s.get("best_ask"), s.get("mid"))
        bid = bid if bid is not None else 0
        ask = ask if ask is not None else 0
        mid = mid if mid is not None else 0
        logger.info("  [P] %s", (r.get("title") or "")[:50])
        spread_show = (s.get("display_spread_pct") or s.get("spread_pct") or 0) * 100
        logger.info("      bid=%.2f  ask=%.2f  mid=%.2f  |  depth bid=$%.0f ask=$%.0f  spread=%.1f%%",
                    bid, ask, mid, s.get("bid_depth_usd") or 0, s.get("ask_depth_usd") or 0, spread_show)
    if len(passed) > max_show:
        logger.info("  ... and %d more", len(passed) - max_show)


def _log_one_open_position(
    index: int,
    total: int,
    d: dict,
    position_book_stats: dict,
    position_token_prices: dict,
    probs: dict,
    *,
    with_strategy_hints: bool = True,
) -> None:
    tid = d.get("token_id", "")
    entry = float(d.get("avg_price") or 0)
    size_usd = float(d.get("size") or 0)
    now_price = position_token_prices.get(tid)
    book = position_book_stats.get(tid) or {}
    bid, ask, mid = _display_pool_prices(book.get("best_bid"), book.get("best_ask"), book.get("mid") or now_price)
    title = (d.get("title") or tid[:20] or "—")[:56]
    strategy = d.get("strategy") or "?"
    pnl_pct = ((now_price - entry) / entry * 100.0) if (now_price is not None and entry > 0) else 0.0
    now_s = "%.2f" % now_price if now_price is not None else "—"

    logger.info("  --- %d / %d ---", index, total)
    logger.info("      %s", title)
    if bid is not None:
        logger.info("      bid       %.2f", bid)
    if ask is not None:
        logger.info("      ask       %.2f", ask)
    if mid is not None:
        logger.info("      mid       %.2f", mid)
    if bid is None and ask is None and mid is None:
        logger.info("      book      (no quote yet — next scan)")
    logger.info(
        "      entry %s  now %s  P&L %+5.1f%%  size $%.2f  %s",
        "%.2f" % entry if entry else "—",
        now_s,
        pnl_pct,
        size_usd,
        strategy,
    )
    if with_strategy_hints:
        sell_txt, buy_txt, sell_trigger = _strategy_triggers(strategy, entry, tid, probs)
        distance = _distance_to_sell(now_price, sell_trigger) if sell_trigger else ""
        sell_at_short = _sell_at_short(strategy, entry, tid, probs)
        extra = (" | " + distance) if distance else ""
        logger.info("      sell when: %s%s", sell_at_short, extra)
        logger.info("      buy more:  %s", buy_txt)


def _log_positions_multiline(
    details: list,
    position_book_stats: dict,
    position_token_prices: dict,
    probs: dict,
    *,
    max_show: int = 25,
    header: str = "OPEN POSITIONS",
    with_strategy_hints: bool = True,
) -> None:
    if not details:
        return
    n = len(details)
    logger.info("  ========= %s (%d) =========", header, n)
    for i, d in enumerate(details[:max_show], start=1):
        _log_one_open_position(i, n, d, position_book_stats, position_token_prices, probs, with_strategy_hints=with_strategy_hints)
    if n > max_show:
        logger.info("  ... and %d more positions (set POLYMARKET_LOG_POSITIONS=full + --verbose for more)", n - max_show)


def _positions_log_style() -> str:
    """summary | compact | full — from POLYMARKET_LOG_POSITIONS (default compact)."""
    v = (os.environ.get("POLYMARKET_LOG_POSITIONS") or "compact").strip().lower()
    if v in ("0", "off", "none", "summary"):
        return "summary"
    if v in ("1", "compact", "short"):
        return "compact"
    if v in ("2", "full", "multiline", "long", "verbose"):
        return "full"
    return "compact"


def _log_positions_compact(
    details: list,
    position_book_stats: dict,
    position_token_prices: dict,
    *,
    max_show: int = 15,
    header: str = "positions",
) -> None:
    if not details:
        return
    n = len(details)
    logger.info("  --- %s (%d) — bid / ask / mid per line ---", header, n)
    for i, d in enumerate(details[:max_show], start=1):
        tid = d.get("token_id", "")
        entry = float(d.get("avg_price") or 0)
        size_usd = float(d.get("size") or 0)
        now_p = position_token_prices.get(tid)
        book = position_book_stats.get(tid) or {}
        bid, ask, mid = _display_pool_prices(book.get("best_bid"), book.get("best_ask"), book.get("mid") or now_p)
        title = (d.get("title") or tid[:14] or "—")[:42]
        strat = (d.get("strategy") or "?")[:14]
        pnl = ((now_p - entry) / entry * 100.0) if (now_p is not None and entry > 0) else 0.0
        bb = "%.2f" % bid if bid is not None else "—"
        ba = "%.2f" % ask if ask is not None else "—"
        bm = "%.2f" % mid if mid is not None else "—"
        now_s = "%.2f" % now_p if now_p is not None else "—"
        logger.info(
            "      %2d/%d  %s | bid=%s ask=%s mid=%s | entry %.2f now=%s %+5.1f%% | $%.0f | %s",
            i, n, title, bb, ba, bm, entry, now_s, pnl, size_usd, strat,
        )
    if n > max_show:
        logger.info("      ... +%d more (POLYMARKET_LOG_POSITIONS=full for expanded)", n - max_show)


def _log_positions_for_style(
    style: str,
    details: list,
    position_book_stats: dict,
    position_token_prices: dict,
    probs: dict,
    *,
    max_compact: int = 15,
    max_full: int = 25,
    header: str,
    with_hints: bool = True,
) -> None:
    if style == "summary" or not details:
        return
    if style == "full":
        _log_positions_multiline(
            details, position_book_stats, position_token_prices, probs,
            max_show=max_full, header=header, with_strategy_hints=with_hints,
        )
    else:
        _log_positions_compact(
            details, position_book_stats, position_token_prices,
            max_show=max_compact, header=header,
        )


def _nearest_sell_hint_line(details, position_token_prices, probs, limit: int = 20) -> str:
    nearest_sell = None
    for d in details[:limit]:
        tid = d.get("token_id", "")
        entry = float(d.get("avg_price") or 0)
        now_price = position_token_prices.get(tid)
        _, _, sell_trigger = _strategy_triggers(d.get("strategy") or "", entry, tid, probs)
        if sell_trigger is not None and now_price is not None:
            dist = sell_trigger - now_price
            if dist > 0 and (nearest_sell is None or dist < nearest_sell[1]):
                title = (d.get("title") or tid[:12])[:24]
                nearest_sell = (title, dist, sell_trigger, now_price)
    if not nearest_sell:
        return ""
    title, dist, trig, now = nearest_sell
    cents = int(round(dist * 100))
    if cents > 0:
        return "Next SELL closest: %s — need +%dc (target >%.2f, now %.2f)" % (title, cents, trig, now)
    return "Next SELL closest: %s — at/past target %.2f" % (title, trig)


def main():
    p = argparse.ArgumentParser(description="Polymarket bot: scan → signals → risk → execute (all options can be set via env)")
    p.add_argument("--live", action="store_true", help="Use live execution (or POLYMARKET_LIVE=1)")
    D = ENV_DEFAULTS
    p.add_argument("--interval", type=int, default=_env_int("POLYMARKET_INTERVAL", D["POLYMARKET_INTERVAL"]), help="Seconds between scans (POLYMARKET_INTERVAL)")
    p.add_argument("--limit", type=int, default=_env_int("POLYMARKET_LIMIT", D["POLYMARKET_LIMIT"]), help="Max markets per scan (POLYMARKET_LIMIT)")
    p.add_argument("--min-depth", type=float, default=_env_float("POLYMARKET_MIN_DEPTH", D["POLYMARKET_MIN_DEPTH"]), help="Min bid/ask depth USD (POLYMARKET_MIN_DEPTH)")
    p.add_argument("--max-spread", type=float, default=_env_float("POLYMARKET_MAX_SPREAD", D["POLYMARKET_MAX_SPREAD"]), help="Max spread decimal (POLYMARKET_MAX_SPREAD)")
    p.add_argument("--probs", type=str, default=_env_str("POLYMARKET_PROBS", D["POLYMARKET_PROBS"]), help="Path to probabilities.json (POLYMARKET_PROBS)")
    p.add_argument("--no-extra-strats", action="store_true", help="Disable extra strategies (or POLYMARKET_NO_EXTRA_STRATS=1)")
    p.add_argument("--paper-balance", type=float, default=_env_float("POLYMARKET_PAPER_BALANCE", D["POLYMARKET_PAPER_BALANCE"]), help="Paper starting balance (POLYMARKET_PAPER_BALANCE)")
    p.add_argument("--order-size", type=float, default=_env_float("POLYMARKET_ORDER_SIZE", D["POLYMARKET_ORDER_SIZE"]), help="Default order size in USD per trade (paper and live; POLYMARKET_ORDER_SIZE)")
    p.add_argument("--min-order", type=float, default=_env_float("POLYMARKET_MIN_ORDER_USD", D["POLYMARKET_MIN_ORDER_USD"]), help="Min trade amount USD; skip smaller (POLYMARKET_MIN_ORDER_USD)")
    p.add_argument("--max-position", type=float, default=_env_float("POLYMARKET_MAX_POSITION_USD", D["POLYMARKET_MAX_POSITION_USD"]), help="Max position USD per market (POLYMARKET_MAX_POSITION_USD)")
    p.add_argument("--once", action="store_true", help="Run one cycle then exit (POLYMARKET_ONCE=1)")
    p.add_argument("--verbose", action="store_true", help="Verbose logs (POLYMARKET_VERBOSE=1)")
    p.add_argument("--top-markets", type=int, default=_env_int("POLYMARKET_TOP_MARKETS", D["POLYMARKET_TOP_MARKETS"]), help="Top N by liquidity, 0=no limit (POLYMARKET_TOP_MARKETS)")
    p.add_argument("--prefer-50-50", action="store_true", help="Only mid in [0.4,0.6] (POLYMARKET_PREFER_50_50=1)")
    p.add_argument("--max-signals-per-cycle", type=int, default=_env_int("POLYMARKET_MAX_SIGNALS_PER_CYCLE", D["POLYMARKET_MAX_SIGNALS_PER_CYCLE"]), help="Max signals per cycle (POLYMARKET_MAX_SIGNALS_PER_CYCLE)")
    p.add_argument("--paper-demo", action="store_true", help="Paper demo multi-market (POLYMARKET_PAPER_DEMO=1)")
    p.add_argument("--paper-demo-markets", type=int, default=_env_int("POLYMARKET_PAPER_DEMO_MARKETS", D["POLYMARKET_PAPER_DEMO_MARKETS"]), help="Max synthetic-p markets (POLYMARKET_PAPER_DEMO_MARKETS)")
    p.add_argument("--ws", action="store_true", help="WebSocket book cache (default on for speed)")
    p.add_argument("--no-ws", action="store_true", help="Disable WebSocket; use REST only")
    p.add_argument("--optimal", action="store_true", help="Gamma top volume/liquidity (POLYMARKET_OPTIMAL=1)")
    p.add_argument("--order-by", type=str, default=_env_str("POLYMARKET_ORDER_BY", D["POLYMARKET_ORDER_BY"]), choices=["volume_24hr", "volume", "liquidity", "competitive", "start_date", "end_date", "closed_time"], help="When --optimal: Gamma order (POLYMARKET_ORDER_BY)")
    p.add_argument("--one-trade", action="store_true", help="Execute one trade then exit (POLYMARKET_ONE_TRADE=1)")
    p.add_argument("--test", action="store_true", help="Bot test: paper mode, one cycle, verbose, WS on (POLYMARKET_TEST=1)")
    p.add_argument("--status-every", type=int, default=_env_int("POLYMARKET_STATUS_EVERY", D.get("POLYMARKET_STATUS_EVERY", 0)), help="Paper monitor: log status every N cycles (0=off, 12≈1min); POLYMARKET_STATUS_EVERY")
    p.add_argument("--allowlist", type=str, default=_env_str("POLYMARKET_ALLOWLIST", D.get("POLYMARKET_ALLOWLIST", "")), help="Only trade markets in this file (one condition_id or token_id per line); POLYMARKET_ALLOWLIST")
    args = p.parse_args()

    # Env overrides for flags (env wins when set)
    if _env_bool("POLYMARKET_LIVE"):
        args.live = True
    if _env_bool("POLYMARKET_NO_EXTRA_STRATS"):
        args.no_extra_strats = True
    if _env_bool("POLYMARKET_ONCE"):
        args.once = True
    if _env_bool("POLYMARKET_VERBOSE"):
        args.verbose = True
    if _env_bool("POLYMARKET_PREFER_50_50"):
        args.prefer_50_50 = True
    if _env_bool("POLYMARKET_PAPER_DEMO"):
        args.paper_demo = True
    if _env_bool("POLYMARKET_WS", True):
        args.ws = True
    if getattr(args, "no_ws", False):
        args.ws = False
    if _env_bool("POLYMARKET_OPTIMAL"):
        args.optimal = True
    if _env_bool("POLYMARKET_ONE_TRADE"):
        args.one_trade = True
    if _env_bool("POLYMARKET_TEST"):
        args.test = True
    if getattr(args, "test", False):
        args.live = False
        args.once = True
        args.verbose = True
        if not getattr(args, "no_ws", False):
            args.ws = True
        logger.info("Test mode: paper, one cycle, verbose, WebSocket on")
    v = os.environ.get("POLYMARKET_INTERVAL")
    if v is not None and v.strip() != "":
        try:
            args.interval = int(v.strip())
        except ValueError:
            pass
    for key, attr in (
        ("POLYMARKET_LIMIT", "limit"),
        ("POLYMARKET_MIN_DEPTH", "min_depth"),
        ("POLYMARKET_MAX_SPREAD", "max_spread"),
        ("POLYMARKET_ORDER_SIZE", "order_size"),
        ("POLYMARKET_MIN_ORDER_USD", "min_order"),
        ("POLYMARKET_MAX_POSITION_USD", "max_position"),
        ("POLYMARKET_TOP_MARKETS", "top_markets"),
        ("POLYMARKET_MAX_SIGNALS_PER_CYCLE", "max_signals_per_cycle"),
        ("POLYMARKET_PAPER_DEMO_MARKETS", "paper_demo_markets"),
        ("POLYMARKET_STATUS_EVERY", "status_every"),
    ):
        v = os.environ.get(key)
        if v is not None and v.strip() != "":
            try:
                setattr(args, attr, int(v.strip()) if attr in ("limit", "top_markets", "max_signals_per_cycle", "paper_demo_markets", "status_every") else float(v.strip()))
            except ValueError:
                pass
    if os.environ.get("POLYMARKET_ALLOWLIST", "").strip():
        args.allowlist = os.environ.get("POLYMARKET_ALLOWLIST", "").strip()
    if os.environ.get("POLYMARKET_PROBS", "").strip():
        args.probs = os.environ.get("POLYMARKET_PROBS", "").strip()
    if os.environ.get("POLYMARKET_ORDER_BY", "").strip() in ("volume_24hr", "volume", "liquidity"):
        args.order_by = os.environ.get("POLYMARKET_ORDER_BY", "").strip()

    use_live = args.live or _env_bool("POLYMARKET_LIVE")
    if getattr(args, "test", False):
        use_live = False
    if use_live:
        key = os.environ.get("POLYMARKET_PRIVATE_KEY", "").strip()
        if not key:
            logger.error("Live mode requires POLYMARKET_PRIVATE_KEY in .env or environment")
            sys.exit(1)
        if not (key.startswith("0x") and len(key) >= 64):
            logger.error("POLYMARKET_PRIVATE_KEY should be 0x followed by 64 hex chars (32-byte key)")
            sys.exit(1)
        try:
            funder = (os.environ.get("POLYMARKET_FUNDER") or os.environ.get("FUNDER_ADDRESS") or "").strip()
            sig_type = int(os.environ.get("POLYMARKET_SIGNATURE_TYPE") or os.environ.get("SIGNATURE_TYPE", "0"))
            executor = LiveExecutionEngine(
                private_key=key,
                chain_id=int(os.environ.get("POLYMARKET_CHAIN_ID") or os.environ.get("POLYGON_CHAIN_ID", "137")),
                default_size_usd=args.order_size,
                funder=funder or None,
                signature_type=sig_type,
            )
        except ImportError as e:
            logger.error("Live execution needs: pip install py-clob-client — %s", e)
            sys.exit(1)
    else:
        executor = PaperExecutionEngine(
            starting_balance_usd=args.paper_balance,
            default_size_usd=args.order_size,
        )
        # On every restart: paper state is fresh — 0 trades, 0 positions, full balance

    # Paper mode: no position/exposure caps — use as much cash as you have (unless env sets them)
    paper_mode = not use_live
    D = ENV_DEFAULTS
    max_exposure = _env_float("POLYMARKET_MAX_EXPOSURE_USD", D["POLYMARKET_MAX_EXPOSURE_USD"])
    max_trades_hour = _env_int("POLYMARKET_MAX_TRADES_PER_HOUR", D["POLYMARKET_MAX_TRADES_PER_HOUR"])
    max_position_usd = getattr(args, "max_position", _env_float("POLYMARKET_MAX_POSITION_USD", D["POLYMARKET_MAX_POSITION_USD"]))
    if paper_mode:
        if not os.environ.get("POLYMARKET_MAX_EXPOSURE_USD"):
            max_exposure = max(1e6, args.paper_balance * 100)  # effectively uncapped; limited by balance
        if not os.environ.get("POLYMARKET_MAX_TRADES_PER_HOUR"):
            max_trades_hour = 120
        if not os.environ.get("POLYMARKET_MAX_POSITION_USD"):
            max_position_usd = max(1000.0, args.paper_balance)  # per-market cap = your balance so you can go full size

    min_ev = _env_float("MIN_EV", D["MIN_EV"])
    calibration_log = _env_str("CALIBRATION_LOG", D["CALIBRATION_LOG"])
    memories_path = _env_str("POLYMARKET_MEMORIES_PATH", D.get("POLYMARKET_MEMORIES_PATH", "memories.json"))
    max_brier = _env_float("MAX_BRIER_FOR_TRADE", D["MAX_BRIER_FOR_TRADE"])
    min_calibration_samples = _env_int("MIN_CALIBRATION_SAMPLES", D["MIN_CALIBRATION_SAMPLES"])
    max_drawdown_pct = _env_float("POLYMARKET_MAX_DRAWDOWN_PCT", D["POLYMARKET_MAX_DRAWDOWN_PCT"])
    if paper_mode and not os.environ.get("POLYMARKET_MAX_DRAWDOWN_PCT"):
        max_drawdown_pct = 0.99  # paper: use almost all balance (only block when nearly wiped out)

    kill_switch_file = _env_str("POLYMARKET_KILL_SWITCH_FILE", D.get("POLYMARKET_KILL_SWITCH_FILE", DEFAULT_KILL_SWITCH_FILE))
    risk = RiskManager(
        max_position_size_usd=max_position_usd,
        max_total_exposure_usd=max_exposure,
        max_drawdown_pct=max_drawdown_pct,
        max_trades_per_hour=max_trades_hour,
        max_brier_for_trade=max_brier,
        kill_switch_file=kill_switch_file,
    )

    # Strategies: ev_kelly is always on. Extra strategies from env or default (add/remove via POLYMARKET_EXTRA_STRATEGIES).
    extra_strategies = None
    if not args.no_extra_strats:
        _all_strategies = {
            "mean_reversion": None,
            "momentum": None,
            "new_market_sniper": None,
            "event_calendar": None,
            "liquidity_rewards": None,
            "liquidation_sweeper": None,
        }
        try:
            from bot.strategies import (
                mean_reversion_signals,
                momentum_signals,
                new_market_sniper_signals,
                event_calendar_signals,
                liquidity_rewards_signals,
                liquidation_sweeper_signals,
            )
            _all_strategies["mean_reversion"] = mean_reversion_signals
            _all_strategies["momentum"] = momentum_signals
            _all_strategies["new_market_sniper"] = new_market_sniper_signals
            _all_strategies["event_calendar"] = event_calendar_signals
            _all_strategies["liquidity_rewards"] = liquidity_rewards_signals
            _all_strategies["liquidation_sweeper"] = liquidation_sweeper_signals
        except ImportError:
            pass
        want = (os.environ.get("POLYMARKET_EXTRA_STRATEGIES") or "mean_reversion,momentum,new_market_sniper,event_calendar,liquidity_rewards,liquidation_sweeper").strip().lower()
        names = [n.strip() for n in want.split(",") if n.strip()]
        extra_strategies = [f for n in names for f in (_all_strategies.get(n),) if f is not None]
        if not extra_strategies:
            extra_strategies = None

    ws_cache = None
    if getattr(args, "ws", False):
        try:
            from bot.ws_books import WSBookCache
            ws_ping = _env_int("POLYMARKET_WS_PING_INTERVAL", 5)
            ws_reconnect = _env_int("POLYMARKET_WS_RECONNECT_INTERVAL", 60)
            ws_recv = _env_float("POLYMARKET_WS_RECV_TIMEOUT", 1.5)
            ws_max_sub = _env_int("POLYMARKET_WS_MAX_SUBSCRIBE", 200)
            ws_cache = WSBookCache(
                ping_interval=ws_ping,
                reconnect_interval=ws_reconnect,
                recv_timeout=ws_recv,
                max_subscribe=ws_max_sub,
            )
            ws_cache.start()
            # Subscribe to initial token_ids immediately (no delay); first scan may use REST, then WS
            try:
                if getattr(args, "optimal", False):
                    markets = fetch_markets_optimal(limit=args.limit, order=getattr(args, "order_by", "volume_24hr"))
                else:
                    markets = fetch_markets(args.limit)
                warm_ids = []
                for m in markets:
                    tokens = m.get("tokens") or []
                    if tokens:
                        t = tokens[0]
                        tid = t.get("token_id", t) if isinstance(t, dict) else str(t)
                        warm_ids.append(tid)
                if warm_ids:
                    ws_cache.set_subscription(warm_ids)
                    logger.info("WebSocket subscribed to %d tokens", len(warm_ids))
            except Exception as e:
                logger.debug("WS initial subscribe skipped: %s", e)
        except Exception as e:
            logger.warning("WebSocket cache disabled: %s", e)
            ws_cache = None

    logger.info("Starting bot (live=%s), scan every %ss%s", use_live, args.interval, ", WS books" if ws_cache else "")
    # Warn if probabilities file missing or empty (no EV+Kelly signals without it, unless paper-demo)
    probs_path = getattr(args, "probs", _env_str("POLYMARKET_PROBS", ENV_DEFAULTS["POLYMARKET_PROBS"]))
    if not getattr(args, "paper_demo", False):
        from bot.signals import load_probabilities
        probs = load_probabilities(probs_path)
        if not probs:
            logger.warning(
                "probabilities.json missing or empty — no EV+Kelly signals. Copy probabilities.example.json to %s and add token_id/condition_id -> p (0-1) for markets you want to trade.",
                probs_path,
            )
    executor.sync_positions()
    balance = executor.get_balance()
    risk.set_starting_balance(balance)
    positions = executor.get_positions()
    if not use_live:
        n_trades = len(getattr(executor, "trade_log", []))
        logger.info(
            "Paper: fresh run — balance $%.2f | %d trades | %d positions (resets every restart)",
            balance, n_trades, len(positions),
        )
        status_every = getattr(args, "status_every", 12)
    else:
        logger.info("Starting balance: $%.2f", balance)
        status_every = 0

    cycle = 0
    start_time = time.time()
    while True:
        try:
            risk.check_kill_switch()

            # 0. Current state so we don't repeat same trades (skip BUY on tokens we already hold)
            executor.sync_positions()
            balance = executor.get_balance()
            positions = executor.get_positions()

            cycle += 1
            # 1) Find best pools for trading (scan: depth, spread, illiquid filter)
            results = scan_run_pipeline(
                limit=args.limit,
                min_bid_depth_usd=args.min_depth,
                min_ask_depth_usd=args.min_depth,
                max_spread_pct=args.max_spread,
                book_cache=ws_cache.get_cache() if ws_cache else None,
                book_fetch_timeout=_env_float("POLYMARKET_BOOK_FETCH_TIMEOUT", ENV_DEFAULTS["POLYMARKET_BOOK_FETCH_TIMEOUT"]),
                optimal=getattr(args, "optimal", False),
                order_by=getattr(args, "order_by", "volume_24hr"),
            )
            if ws_cache and results:
                ws_cache.set_subscription([r.get("token_id") for r in results if r.get("token_id")])
            passed = [r for r in results if r.get("pass")]
            # Best markets: rank by two-sided liquidity (Polymarket CLOB / market maker: both sides matter)
            if getattr(args, "prefer_50_50", False):
                passed = [r for r in passed if 0.4 <= (r.get("book_stats") or {}).get("mid", 0) <= 0.6]
            def _min_side_depth(r):
                s = r.get("book_stats") or {}
                b, a = s.get("bid_depth_usd") or 0, s.get("ask_depth_usd") or 0
                return min(b, a)  # weaker side — prefer markets liquid on BOTH sides
            def _total_depth(r):
                s = r.get("book_stats") or {}
                return (s.get("bid_depth_usd") or 0) + (s.get("ask_depth_usd") or 0)
            # Sort: first by min(bid, ask) so both-sided liquid markets rank higher, then by total depth
            passed.sort(key=lambda r: (_min_side_depth(r), _total_depth(r)), reverse=True)
            top_n = getattr(args, "top_markets", 0)
            if top_n > 0:
                passed = passed[:top_n]
            # Optional allowlist: only trade these markets (narrow = easier to maintain, better focus)
            allowlist_path = getattr(args, "allowlist", "") or os.environ.get("POLYMARKET_ALLOWLIST", "").strip()
            if allowlist_path:
                allowlist_ids = _load_allowlist(allowlist_path)
                if allowlist_ids:
                    keep = []
                    for r in passed:
                        market = r.get("market") or {}
                        cid = str(market.get("conditionId") or market.get("condition_id") or "")
                        tid = str(r.get("token_id") or "")
                        yes_id, no_id = _get_yes_no_token_ids(market)
                        if any(x in allowlist_ids for x in (cid, tid, yes_id or "", no_id or "")):
                            keep.append(r)
                    passed = keep
                    logger.debug("Allowlist: %d markets after filter (from %d ids)", len(passed), len(allowlist_ids))

            scan_detail = getattr(args, "verbose", False) or _env_bool("POLYMARKET_LOG_SCAN_DETAIL")
            _log_markets_passed(passed, args.min_depth, args.max_spread, max_show=15, detail=scan_detail)
            if getattr(args, "verbose", False):
                _log_scan_output(results, args.min_depth, args.max_spread)

            pos_log_style = _positions_log_style()
            if getattr(args, "verbose", False) and pos_log_style != "summary":
                pos_log_style = "full"

            logger.debug("Scan: %d passed of %d markets", len(passed), len(results))

            # Paper-demo: synthetic p for multiple markets so we get many trades until balance deploys
            extra_probs = None
            if paper_mode and getattr(args, "paper_demo", False):
                from bot.signals import load_probabilities, _get_yes_no_token_ids
                file_probs = load_probabilities(args.probs)
                extra_probs = {}
                seen_cids = set()
                cap = getattr(args, "paper_demo_markets", 15)
                for r in passed:
                    if len(extra_probs) >= cap:
                        break
                    market = r.get("market") or {}
                    cid = str(market.get("conditionId") or market.get("condition_id") or "")
                    if not cid or cid in seen_cids:
                        continue
                    yes_id, no_id = _get_yes_no_token_ids(market)
                    if not yes_id:
                        continue
                    if yes_id in file_probs or no_id in file_probs or cid in file_probs:
                        seen_cids.add(cid)
                        continue
                    mid = (r.get("book_stats") or {}).get("mid")
                    if mid is None or mid <= 0:
                        seen_cids.add(cid)
                        continue
                    p_synth = max(0.05, min(0.95, mid + random.uniform(-0.08, 0.08)))
                    extra_probs[yes_id] = p_synth
                    seen_cids.add(cid)
                if extra_probs:
                    logger.info("Paper-demo: synthetic p for %d markets (EV+Kelly multi-trade)", len(extra_probs))

            # Memory: record pass/skip for each market (ANTHROPIC_AND_BOT_IDEAS); overlay stored p from memory
            if memories_path:
                for r in results:
                    market = r.get("market") or {}
                    cid = str(market.get("conditionId") or market.get("condition_id") or "")
                    tid = str(r.get("token_id") or "")
                    stats = r.get("book_stats") or {}
                    bot_memory.record_scan_result(
                        memories_path, cid, tid, r.get("pass", False), r.get("reasons", []), mid=stats.get("mid")
                    )
                keys_for_p = []
                for r in passed:
                    market = r.get("market") or {}
                    cid = market.get("conditionId") or market.get("condition_id")
                    tid = r.get("token_id")
                    if cid:
                        keys_for_p.append(str(cid))
                    if tid:
                        keys_for_p.append(str(tid))
                memory_p = bot_memory.get_p_overrides(memories_path, keys_for_p)
                if memory_p:
                    extra_probs = (extra_probs or {}).copy()
                    extra_probs.update(memory_p)
            # Optional LLM p overrides (future: set POLYMARKET_USE_LLM=1 + ANTHROPIC_API_KEY)
            if bot_llm.use_llm():
                llm_p = bot_llm.get_llm_p_overrides(passed, memories_path=memories_path or None, min_ev=min_ev)
                if llm_p:
                    extra_probs = (extra_probs or {}).copy()
                    extra_probs.update(llm_p)

            # 2) Get actual prices per pool — only when book is liquid (no generic 0.50 from 1c/99c)
            position_token_prices = {}
            position_book_stats = {}  # tid -> {best_bid, best_ask, mid}
            for r in passed:
                tid = r.get("token_id")
                stats = r.get("book_stats") or {}
                if not tid or not is_liquid_book(stats):
                    continue
                mid = stats.get("mid")
                if mid is not None:
                    position_token_prices[tid] = float(mid)
                position_book_stats[tid] = {k: stats.get(k) for k in ("best_bid", "best_ask", "mid") if stats.get(k) is not None}
            # Ensure every position token has pool (book) data: fetch book if missing or incomplete
            for tid in positions:
                book = position_book_stats.get(tid) or {}
                need_fetch = tid not in position_token_prices or not book or (book.get("best_bid") is None and book.get("best_ask") is None)
                if need_fetch:
                    try:
                        from scan_markets import fetch_book, book_stats
                        raw_book = fetch_book(tid, timeout=3.0)
                        if raw_book:
                            stats = book_stats(raw_book) or {}
                            if is_liquid_book(stats) and stats.get("mid") is not None:
                                position_token_prices[tid] = float(stats.get("mid"))
                            position_book_stats[tid] = {k: stats.get(k) for k in ("best_bid", "best_ask", "mid") if stats.get(k) is not None}
                    except Exception:
                        pass

            # 3) Follow strategies (rules) → signals for buys and sells
            pma_data_dir = (os.environ.get("POLYMARKET_PMA_DATA_DIR") or "").strip()
            signals = generate_signals(
                passed,
                bankroll_usd=balance,
                probs_path=args.probs,
                kelly_fraction=_env_float("POLYMARKET_KELLY_FRACTION", ENV_DEFAULTS["POLYMARKET_KELLY_FRACTION"]),
                min_ev=min_ev,
                extra_strategies=extra_strategies,
                calibration_log_path=calibration_log if os.path.isfile(calibration_log) else None,
                extra_probs=extra_probs,
                current_positions=positions,
                min_size_floor=args.order_size,
                position_token_prices=position_token_prices,
                pma_data_dir=pma_data_dir or None,
            )
            # Best trades only: sort by EV desc, take top N (STRATEGY_REFERENCES: concentrate on best edge)
            max_signals = getattr(args, "max_signals_per_cycle", 0)
            if max_signals > 0 and signals:
                signals = sorted(signals, key=lambda s: getattr(s, "ev", 0.0), reverse=True)[:max_signals]
            # Log total and breakdown at debug (noise); only trade executions at info
            n = len(signals)
            if n > 0:
                by_strategy = {}
                for s in signals:
                    strat = getattr(s, "strategy", "?") or "?"
                    by_strategy[strat] = by_strategy.get(strat, 0) + 1
                breakdown = ", ".join(f"{k}: {v}" for k, v in sorted(by_strategy.items()))
                logger.debug("Signals: %d (%s)", n, breakdown)
                if n > 30 and max_signals <= 0:
                    logger.debug("Tip: set --max-signals-per-cycle 20 (or POLYMARKET_MAX_SIGNALS_PER_CYCLE=20) to cap executions per cycle")
            if getattr(args, "verbose", False) and signals:
                for s in signals:
                    logger.info("  [SIGNAL] %s $%.2f — %s (EV=%.3f p=%.2f)",
                                s.side, s.size_usd, s.reason[:45], s.ev, getattr(s, "p", 0))

            # Brier gate: only apply when we have enough calibration history
            brier_for_risk = None
            if risk.max_brier_for_trade is not None and os.path.isfile(calibration_log):
                try:
                    from bot.calibration import brier_score_and_count
                    bc = brier_score_and_count(calibration_log)
                    if bc and bc[1] >= min_calibration_samples:
                        brier_for_risk = bc[0]
                except Exception:
                    pass

            # 4) Put in buys and sells (execute approved signals at actual pool prices)
            min_order_usd = getattr(args, "min_order", D["POLYMARKET_MIN_ORDER_USD"])
            one_trade_done = False
            executed_this_cycle = False
            num_buys, num_sells = 0, 0
            for sig in signals:
                if sig.size_usd < min_order_usd:
                    if getattr(args, "verbose", False):
                        logger.info("  [SKIP] size $%.2f < min order $%.2f", sig.size_usd, min_order_usd)
                    continue
                historical_brier = None
                if pma_data_dir:
                    try:
                        from bot.pma_reader import get_historical_brier_for_market
                        historical_brier = get_historical_brier_for_market(getattr(sig, "condition_id", None), pma_data_dir)
                    except Exception:
                        pass
                approved, reason = risk.approve_trade(sig, sig.size_usd, positions, balance, brier=brier_for_risk, historical_brier=historical_brier)
                if getattr(args, "verbose", False):
                    logger.info("  [RISK] %s — %s", "Approved" if approved else "Rejected: " + reason, sig.reason[:40])
                if approved:
                    # Rule #1: follow strategies with actual market prices only. No generic price — every pool has its own bid/ask/mid.
                    side = getattr(sig, "side", "BUY")
                    book = position_book_stats.get(sig.token_id) or {}
                    # Ensure we have actual market data for THIS token (fetch if missing)
                    if not book or (book.get("best_bid") is None and book.get("best_ask") is None):
                        try:
                            from scan_markets import fetch_book, book_stats
                            raw_book = fetch_book(sig.token_id, timeout=3.0)
                            if raw_book:
                                stats = book_stats(raw_book) or {}
                                position_book_stats[sig.token_id] = {k: stats.get(k) for k in ("best_bid", "best_ask", "mid") if stats.get(k) is not None}
                                if is_liquid_book(stats) and stats.get("mid") is not None:
                                    position_token_prices[sig.token_id] = float(stats.get("mid"))
                                book = position_book_stats.get(sig.token_id) or {}
                        except Exception:
                            pass
                    if not book or (book.get("best_bid") is None and book.get("best_ask") is None and book.get("mid") is None):
                        logger.warning("  Skip [%s]: no actual market data for this token — rule #1 use real prices only, no generic", sig.strategy)
                        continue
                    bid = book.get("best_bid")
                    ask = book.get("best_ask")
                    this_market_mid = book.get("mid") or position_token_prices.get(sig.token_id) or getattr(sig, "price", None)
                    spread = (float(ask) - float(bid)) if (bid is not None and ask is not None) else 1.0
                    illiquid = spread > 0.50 or (ask is not None and ask >= 0.95) or (bid is not None and bid <= 0.05)
                    price_from_strategy = False
                    if illiquid and use_live:
                        logger.warning("  Skip [%s]: pool illiquid (bid=%.2f ask=%.2f) — live requires real pool", sig.strategy, bid or 0, ask or 1)
                        continue
                    # Wide book on paper: do not use bid/ask as fill; only strategy limit_price / price
                    quote_book = {} if (illiquid and not use_live) else book
                    execution_price, price_from_strategy = strategy_execution_price(sig, side, quote_book)
                    if execution_price is None:
                        sp = getattr(sig, "price", None)
                        if sp is not None:
                            try:
                                v = float(sp)
                                if 0.01 <= v <= 0.99:
                                    execution_price = v
                                    price_from_strategy = True
                            except (TypeError, ValueError):
                                pass
                    if execution_price is None:
                        for cand in (position_token_prices.get(sig.token_id), this_market_mid):
                            if cand is None:
                                continue
                            try:
                                v = float(cand)
                                if 0.01 <= v <= 0.99:
                                    execution_price = v
                                    break
                            except (TypeError, ValueError):
                                continue
                    if execution_price is None:
                        logger.warning("  Skip [%s]: no price for this token", sig.strategy)
                        continue
                    execution_price = float(execution_price)
                    order_id = executor.execute_signal(sig, sig.size_usd, execution_price=execution_price)
                    if order_id:
                        executed_this_cycle = True
                        if side == "BUY":
                            num_buys += 1
                        else:
                            num_sells += 1
                        market_label = getattr(sig, "title", "") or sig.token_id[:20]
                        price = execution_price
                        reason = (getattr(sig, "reason", "") or "").strip()
                        shares_num = (sig.size_usd / price) if (price and price > 0 and sig.size_usd) else 0
                        # Rule #1: strategy first. Display pool bid/ask/mid (band around mid when wide so no .01/.99)
                        pool_bid = book.get("best_bid")
                        pool_ask = book.get("best_ask")
                        pool_mid = book.get("mid") or position_token_prices.get(sig.token_id) or getattr(sig, "price", None)
                        pool_bid, pool_ask, pool_mid = _display_pool_prices(pool_bid, pool_ask, pool_mid)
                        pool_parts = []
                        if pool_bid is not None:
                            pool_parts.append("bid=%.2f" % pool_bid)
                        if pool_ask is not None:
                            pool_parts.append("ask=%.2f" % pool_ask)
                        if pool_mid is not None:
                            pool_parts.append("mid=%.2f" % pool_mid)
                        pool_str = " ".join(pool_parts) if pool_parts else "this market"
                        price_note = " (strategy price)" if price_from_strategy else " (book ask/bid fallback)"
                        logger.info(
                            "TRADE [%s] %s | pool %s | bought $%.2f (%.1f shares) @ %.2f%s | %s",
                            sig.strategy, side, pool_str, sig.size_usd, shares_num, price, price_note, (market_label or "—")[:40],
                        )
                        logger.info("  Reason: %s", reason[:120] if reason else "—")
                        balance = executor.get_balance()
                        positions = executor.get_positions()
                        n_trades = len(getattr(executor, "trade_log", []))
                        total_exposure = sum(float((p or {}).get("size", 0) or 0) for p in positions.values())
                        logger.info(
                            "  balance $%.2f | %d trades | %d positions | exposure $%.2f",
                            balance, n_trades, len(positions), total_exposure,
                        )
                        if positions and hasattr(executor, "get_position_details"):
                            _log_positions_for_style(
                                pos_log_style,
                                executor.get_position_details(),
                                position_book_stats,
                                position_token_prices,
                                load_probabilities(probs_path or "") or {},
                                max_compact=10,
                                max_full=12,
                                header="after trade",
                                with_hints=True,
                            )
                        if getattr(args, "verbose", False):
                            logger.info("  [EXEC] order %s", order_id)
                        # Log prediction for Brier calibration (STRATEGY_REFERENCES: Gemchange)
                        if getattr(sig, "p", None) is not None and sig.p > 0:
                            try:
                                from bot.calibration import log_prediction
                                log_prediction(sig.token_id, sig.p, sig.condition_id, getattr(sig, "title", ""))
                            except Exception:
                                pass
                        if getattr(args, "one_trade", False):
                            one_trade_done = True
                            break
                else:
                    logger.debug("Rejected (%s): %s", reason, sig.reason[:40])

            # One-line cycle info (Anthropic/copy-bot: scanner → signals → execute)
            logger.info("  %d passed | %d signals | %d executed (buys %d sells %d)", len(passed), len(signals), num_buys + num_sells, num_buys, num_sells)
            # Paper P&L update every cycle so you can see if the bot is working
            if not use_live and (len(positions) > 0 or len(getattr(executor, "trade_log", [])) > 0):
                total_exposure = sum(float((p or {}).get("size", 0) or 0) for p in positions.values())
                mtm_value = 0.0
                if hasattr(executor, "get_position_details"):
                    for d in executor.get_position_details():
                        cost = float(d.get("size") or 0)
                        entry = float(d.get("avg_price") or 0)
                        now_p = position_token_prices.get(d.get("token_id", ""))
                        if now_p is not None and entry > 0:
                            mtm_value += cost * (now_p / entry)
                        else:
                            mtm_value += cost
                else:
                    mtm_value = total_exposure
                equity = balance + mtm_value
                start_bal = executor.get_starting_balance() if hasattr(executor, "get_starting_balance") else None
                if start_bal is not None and start_bal > 0:
                    pnl = equity - start_bal
                    pnl_pct = (pnl / start_bal) * 100
                    logger.info("  P&L: $%+.2f (%+.1f%%) | equity $%.2f | balance $%.2f | positions mtm $%.2f | %d positions",
                                pnl, pnl_pct, equity, balance, mtm_value, len(positions))
                else:
                    logger.info("  equity $%.2f | balance $%.2f | positions mtm $%.2f | %d positions", equity, balance, mtm_value, len(positions))
            if not use_live and not executed_this_cycle and len(positions) > 0 and balance < (getattr(args, "order_size", 20) * 2):
                if cycle % 12 == 0:
                    logger.info("  (balance $%.2f — need SELLs to free cash for more BUYs)", balance)

            if one_trade_done:
                logger.info("--one-trade: one trade executed, exiting")
                if not use_live and hasattr(executor, "summary"):
                    print(executor.summary())
                break

            # 5. Stale orders (live only)
            if use_live:
                executor.cancel_stale_orders(max_age_seconds=600)

            # Paper monitor: full summary every status_every cycles (with exposure and mtm when we have prices)
            if not use_live and status_every > 0 and cycle % status_every == 0:
                n_trades = len(getattr(executor, "trade_log", []))
                elapsed = int(time.time() - start_time)
                start_bal = executor.get_starting_balance() if hasattr(executor, "get_starting_balance") else None
                total_exposure = sum(float((p or {}).get("size", 0) or 0) for p in positions.values())
                mtm_value = 0.0
                if hasattr(executor, "get_position_details"):
                    for d in executor.get_position_details():
                        cost = float(d.get("size") or 0)
                        entry = float(d.get("avg_price") or 0)
                        now_p = position_token_prices.get(d.get("token_id", ""))
                        if now_p is not None and entry > 0:
                            mtm_value += cost * (now_p / entry)
                        else:
                            mtm_value += cost
                else:
                    mtm_value = total_exposure
                if start_bal is not None:
                    equity = balance + mtm_value
                    pnl = equity - start_bal
                    pnl_pct = (pnl / start_bal * 100) if start_bal else 0
                    logger.info(
                        "PAPER MONITOR | balance $%.2f | positions mtm $%.2f | equity $%.2f | P&L $%+.2f (%+.1f%%) | exposure $%.2f | positions %d | trades %d | elapsed %dm%ds | cycle %d",
                        balance, mtm_value, equity, pnl, pnl_pct, total_exposure, len(positions), n_trades, elapsed // 60, elapsed % 60, cycle,
                    )
                else:
                    logger.info(
                        "PAPER MONITOR | balance $%.2f | positions mtm $%.2f | exposure $%.2f | positions %d | trades %d | elapsed %dm%ds | cycle %d",
                        balance, mtm_value, total_exposure, len(positions), n_trades, elapsed // 60, elapsed % 60, cycle,
                    )
                if hasattr(executor, "get_position_details") and positions:
                    probs = load_probabilities(probs_path or "") or {}
                    _log_positions_for_style(
                        pos_log_style,
                        executor.get_position_details(),
                        position_book_stats,
                        position_token_prices,
                        probs,
                        max_compact=22,
                        max_full=35,
                        header="PAPER MONITOR",
                        with_hints=True,
                    )

            # Each cycle: SUMMARY line; position lines per POLYMARKET_LOG_POSITIONS (skip duplicate on monitor tick)
            if not use_live and positions and hasattr(executor, "get_position_details"):
                details = executor.get_position_details()
                total_exposure = sum(float(d.get("size") or 0) for d in details)
                probs = load_probabilities(probs_path or "") or {}
                entries = [float(d.get("avg_price") or 0) for d in details if d.get("avg_price")]
                buy_range = "bought @ %.2f–%.2f (avg %.2f)" % (min(entries), max(entries), sum(entries) / len(entries)) if entries else "bought @ —"
                hint = _nearest_sell_hint_line(details, position_token_prices, probs)
                logger.info(
                    "  SUMMARY: %d positions | %s | exposure $%.2f",
                    len(positions), buy_range, total_exposure,
                )
                if hint:
                    logger.info("  %s", hint)
                on_paper_monitor_tick = status_every > 0 and cycle % status_every == 0
                if not on_paper_monitor_tick:
                    _log_positions_for_style(
                        pos_log_style,
                        details,
                        position_book_stats,
                        position_token_prices,
                        probs,
                        max_compact=12,
                        max_full=25,
                        header="this cycle",
                        with_hints=pos_log_style == "full",
                    )
            logger.debug("Next scan in %ds", args.interval)
            if getattr(args, "once", False):
                logger.info("--once: one cycle done, exiting")
                if not use_live and hasattr(executor, "summary"):
                    print(executor.summary())
                break
            time.sleep(args.interval)

        except KeyboardInterrupt:
            logger.info("Shutting down...")
            if not use_live:
                print(executor.summary())
            break
        except Exception as e:
            logger.exception("Loop error: %s", e)
            time.sleep(60)


if __name__ == "__main__":
    main()
