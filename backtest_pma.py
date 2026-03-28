#!/usr/bin/env python3
"""
Backtest signal logic using pma (prediction-market-analysis) Parquet data.
Requires POLYMARKET_PMA_DATA_DIR pointing at data/polymarket/ (markets/, trades/, blocks/).
Builds snapshots from pma markets (outcome_prices, _fetched_at) and runs generate_signals
on each snapshot; optionally compares to resolved outcomes when available.

Usage:
  POLYMARKET_PMA_DATA_DIR=/path/to/data/polymarket python backtest_pma.py
  POLYMARKET_PMA_DATA_DIR=/path python backtest_pma.py --probs probabilities.json --bankroll 1000
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _parse_outcome_prices(outcome_prices_str) -> float:
    """Parse pma outcome_prices JSON string; return mid (average of outcomes or first)."""
    if not outcome_prices_str or not isinstance(outcome_prices_str, str):
        return 0.5
    try:
        prices = json.loads(outcome_prices_str)
        if isinstance(prices, list) and len(prices) >= 1:
            return float(prices[0]) if len(prices) == 1 else (float(prices[0]) + float(prices[1])) / 2
        if isinstance(prices, dict):
            vals = list(prices.values()) if prices else [0.5]
            return sum(float(x) for x in vals) / len(vals) if vals else 0.5
    except Exception:
        pass
    return 0.5


def _build_passed_from_pma_markets(markets_df):
    """Build list of passed_result-like dicts from pma markets DataFrame (one row per market)."""
    if markets_df is None or markets_df.empty:
        return []
    passed = []
    for _, row in markets_df.iterrows():
        try:
            condition_id = str(row.get("condition_id", ""))
            if not condition_id:
                continue
            mid = _parse_outcome_prices(row.get("outcome_prices"))
            if mid <= 0 or mid >= 1:
                continue
            # Synthetic passed_result: token_id = condition_id for probs lookup
            passed.append({
                "pass": True,
                "token_id": condition_id,
                "condition_id": condition_id,
                "title": (row.get("question") or "")[:80],
                "book_stats": {"mid": mid, "best_bid": mid - 0.01, "best_ask": mid + 0.01},
                "market": {
                    "conditionId": condition_id,
                    "condition_id": condition_id,
                    "tokens": [{"token_id": condition_id}, {"token_id": condition_id + "_no"}],
                },
            })
        except Exception:
            continue
    return passed


def run_backtest(
    pma_data_dir: str,
    probs_path: str = "probabilities.json",
    bankroll: float = 1000.0,
    kelly_fraction: float = 0.5,
    min_ev: float = 0.0,
    max_snapshots: int = 0,
) -> list:
    """
    Load pma markets, build snapshots by _fetched_at, run generate_signals on each.
    Returns list of {timestamp, signals_count, signals: [...]}.
    """
    from bot.pma_reader import get_markets_df, is_available
    from bot.signals import generate_signals

    if not is_available() or not pma_data_dir or not os.path.isdir(pma_data_dir):
        return []

    df = get_markets_df(pma_data_dir)
    if df is None or df.empty or "_fetched_at" not in df.columns:
        return []

    try:
        import pandas as pd
    except ImportError:
        return []

    df = df.sort_values("_fetched_at")
    times = df["_fetched_at"].drop_duplicates().tolist()
    if max_snapshots > 0 and len(times) > max_snapshots:
        times = times[-max_snapshots:]

    results = []
    for t in times:
        try:
            window = df.loc[df["_fetched_at"] <= t]
            if "condition_id" in window.columns:
                window = window.sort_values("_fetched_at").groupby("condition_id", as_index=False).last()
            passed = _build_passed_from_pma_markets(window)
            if not passed:
                continue
            signals = generate_signals(
                passed,
                bankroll_usd=bankroll,
                probs_path=probs_path,
                kelly_fraction=kelly_fraction,
                min_ev=min_ev,
                extra_strategies=[],
                current_positions={},
                min_size_floor=20.0,
            )
            results.append({
                "timestamp": str(t),
                "signals_count": len(signals),
                "markets_in_snapshot": len(passed),
                "signals": [{"condition_id": getattr(s, "condition_id", ""), "side": getattr(s, "side", ""), "ev": getattr(s, "ev", 0)} for s in signals],
            })
        except Exception as e:
            results.append({"timestamp": str(t), "error": str(e), "signals_count": 0})
    return results


def main():
    p = argparse.ArgumentParser(description="Backtest signals using pma Parquet data")
    p.add_argument("--probs", default=os.environ.get("POLYMARKET_PROBS", "probabilities.json"), help="Path to probabilities.json")
    p.add_argument("--bankroll", type=float, default=1000.0, help="Bankroll for Kelly")
    p.add_argument("--max-snapshots", type=int, default=0, help="Max number of time snapshots (0 = all)")
    p.add_argument("--out", default="", help="Write JSON results to file")
    args = p.parse_args()

    pma_data_dir = (os.environ.get("POLYMARKET_PMA_DATA_DIR") or "").strip()
    if not pma_data_dir or not os.path.isdir(pma_data_dir):
        print("Set POLYMARKET_PMA_DATA_DIR to pma data/polymarket directory and ensure it exists.", file=sys.stderr)
        sys.exit(1)

    from bot.pma_reader import get_markets_df, get_historical_trades, is_available

    if not is_available():
        print("pandas/pyarrow required. pip install pandas pyarrow", file=sys.stderr)
        sys.exit(1)

    markets_df = get_markets_df(pma_data_dir)
    if markets_df is None or markets_df.empty:
        print("No markets found in pma data dir.", file=sys.stderr)
        sys.exit(1)

    print("PMA data: %d markets" % len(markets_df))
    trades = get_historical_trades(base_dir=pma_data_dir)
    print("PMA data: %d trades" % len(trades))

    results = run_backtest(
        pma_data_dir,
        probs_path=args.probs,
        bankroll=args.bankroll,
        max_snapshots=args.max_snapshots,
    )
    print("Backtest: %d snapshots" % len(results))
    total_signals = sum(r.get("signals_count", 0) for r in results)
    print("Total signals across snapshots: %d" % total_signals)

    if args.out:
        with open(args.out, "w") as f:
            json.dump(results, f, indent=2)
        print("Wrote %s" % args.out)
    else:
        for r in results[:5]:
            print(r)


if __name__ == "__main__":
    main()
