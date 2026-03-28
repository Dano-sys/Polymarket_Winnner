"""
Optional reader for prediction-market-analysis (pma) Parquet data.
Reads from POLYMARKET_PMA_DATA_DIR (data/polymarket layout: markets/, trades/, blocks/).
Schema: https://github.com/Jon-Becker/prediction-market-analysis/blob/main/docs/SCHEMAS.md

When dir is missing or unset, all functions return empty/None gracefully.
Polymarket trades are blockchain-level (maker_amount, taker_amount, maker_asset_id, taker_asset_id);
price/token mapping may require joining with market metadata elsewhere.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

# Optional deps: only used when pma data dir is set
try:
    import pandas as pd
except ImportError:
    pd = None  # type: ignore

_PMA_MARKETS = "markets"
_PMA_TRADES = "trades"
_PMA_BLOCKS = "blocks"


def _pma_base_dir() -> Optional[str]:
    d = (os.environ.get("POLYMARKET_PMA_DATA_DIR") or "").strip()
    if not d or not os.path.isdir(d):
        return None
    return d


def _read_parquet_dir(base: str, subdir: str) -> Optional["pd.DataFrame"]:
    if pd is None:
        return None
    path = os.path.join(base, subdir)
    if not os.path.isdir(path):
        return None
    try:
        import glob
        files = glob.glob(os.path.join(path, "*.parquet"))
        if not files:
            return None
        return pd.read_parquet(path)
    except Exception:
        return None


def is_available() -> bool:
    """True if POLYMARKET_PMA_DATA_DIR is set, exists, and pandas is installed."""
    return _pma_base_dir() is not None and pd is not None


def get_markets_df(base_dir: Optional[str] = None) -> Optional[Any]:
    """
    Load Polymarket markets Parquet as DataFrame.
    Columns: id, condition_id, question, slug, outcomes, outcome_prices, volume, liquidity,
    active, closed, end_date, created_at, _fetched_at.
    Returns None if dir missing or pandas not installed.
    """
    if pd is None:
        return None
    base = base_dir or _pma_base_dir()
    if not base:
        return None
    return _read_parquet_dir(base, _PMA_MARKETS)


def get_resolved_markets(base_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Return closed Polymarket markets (closed=True).
    pma Polymarket schema does not include a resolution outcome field like Kalshi;
    use closed markets for filtering. Each row as dict.
    """
    df = get_markets_df(base_dir)
    if df is None or df.empty:
        return []
    if "closed" not in df.columns:
        return []
    closed = df.loc[df["closed"] == True]  # noqa: E712
    return closed.to_dict(orient="records")


def get_market_volume_liquidity(
    condition_id: Optional[str] = None,
    base_dir: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Return volume/liquidity for a market by condition_id, or None if not found.
    If condition_id is None, returns None (call get_markets_df() for bulk).
    """
    df = get_markets_df(base_dir)
    if df is None or df.empty or not condition_id:
        return None
    if "condition_id" not in df.columns:
        return None
    row = df.loc[df["condition_id"].astype(str).str.strip() == str(condition_id).strip()]
    if row.empty:
        return None
    r = row.iloc[0]
    out = {}
    if "volume" in r:
        out["volume"] = float(r["volume"])
    if "liquidity" in r:
        out["liquidity"] = float(r["liquidity"])
    return out if out else None


def get_blocks_df(base_dir: Optional[str] = None) -> Optional[Any]:
    """Load blocks Parquet (block_number -> timestamp). Returns None if missing."""
    if pd is None:
        return None
    base = base_dir or _pma_base_dir()
    if not base:
        return None
    return _read_parquet_dir(base, _PMA_BLOCKS)


def get_historical_trades(
    since_ts: Optional[float] = None,
    until_ts: Optional[float] = None,
    base_dir: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Load Polymarket trades in optional time range. Joins with blocks for timestamp when available.
    Trades schema: block_number, transaction_hash, log_index, order_hash, maker, taker,
    maker_asset_id, taker_asset_id, maker_amount, taker_amount, fee, _fetched_at, _contract.
    Polymarket does not store condition_id/token_id in trade rows; asset IDs are blockchain-level.
    Returns list of dicts; each may include 'timestamp' if blocks are present.
    """
    if pd is None:
        return []
    base = base_dir or _pma_base_dir()
    if not base:
        return []
    trades_path = os.path.join(base, _PMA_TRADES)
    if not os.path.isdir(trades_path):
        return []
    try:
        import glob
        files = glob.glob(os.path.join(trades_path, "*.parquet"))
        if not files:
            return []
        tdf = pd.read_parquet(trades_path)
        if tdf.empty:
            return []
    except Exception:
        return []

    blocks = get_blocks_df(base)
    if blocks is not None and not blocks.empty and "block_number" in tdf.columns:
        if "block_number" in blocks.columns and "timestamp" in blocks.columns:
            tdf = tdf.merge(
                blocks[["block_number", "timestamp"]].drop_duplicates("block_number"),
                on="block_number",
                how="left",
            )

    if since_ts is not None or until_ts is not None:
        if "timestamp" in tdf.columns:
            try:
                ts = pd.to_datetime(tdf["timestamp"], utc=True)
                if since_ts is not None:
                    tdf = tdf.loc[ts >= pd.Timestamp(since_ts, unit="s", tz="UTC")]
                if until_ts is not None:
                    tdf = tdf.loc[ts <= pd.Timestamp(until_ts, unit="s", tz="UTC")]
            except Exception:
                pass

    return tdf.to_dict(orient="records")


def _load_json_history(price_history_path: str) -> Dict[str, List[Dict[str, Any]]]:
    """Load token_id -> list of {t, mid} from JSON. Returns {} if file missing or invalid."""
    if not price_history_path or not os.path.isfile(price_history_path):
        return {}
    try:
        with open(price_history_path) as f:
            import json
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_price_history_for_token(
    token_id: str,
    price_history_path_or_dict: Any,
    pma_data_dir: Optional[str] = None,
    lookback_seconds: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """
    Single API for strategies: return list of {t, mid} for the given token.
    price_history_path_or_dict: path to price_history.json or pre-loaded dict (token_id -> list).
    When pma_data_dir is set, pma could augment (pma Polymarket trades do not include token_id;
    per-token merge would require an external asset_id -> token_id mapping). For now returns JSON history only.
    """
    if isinstance(price_history_path_or_dict, dict):
        data = price_history_path_or_dict
    else:
        data = _load_json_history(str(price_history_path_or_dict))
    recs = data.get(token_id, [])
    if not recs:
        return []
    if lookback_seconds is not None:
        import time
        cutoff = time.time() - lookback_seconds
        recs = [x for x in recs if x.get("t", 0) >= cutoff]
    return recs


def get_historical_brier_for_market(
    condition_id: Optional[str] = None,
    base_dir: Optional[str] = None,
) -> Optional[float]:
    """
    Optional: historical Brier score for a market from pma resolved data.
    Polymarket pma schema does not include resolution outcome in markets Parquet;
    returns None until outcome data is available (e.g. from another source).
    """
    return None


def get_price_history_from_trades(
    condition_id: Optional[str] = None,
    token_id: Optional[str] = None,
    since_ts: Optional[float] = None,
    lookback_seconds: Optional[float] = None,
    base_dir: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Build a list of {t, mid} from pma trades. pma Polymarket trades do not include
    condition_id/token_id; they use maker_asset_id/taker_asset_id. So we return
    time-series from all trades (taker side = outcome token) with implied price
    (taker_amount / (maker_amount + taker_amount) when one side is USDC).
    If you need per-token series, filter by token_id externally using a mapping.
    For a simple heuristic: we use taker_amount/(maker_amount+taker_amount) when
    maker is USDC (maker_asset_id==0) as the trade price (0-1).
    """
    if pd is None:
        return []
    base = base_dir or _pma_base_dir()
    if not base:
        return []
    if lookback_seconds is not None and since_ts is None:
        import time
        since_ts = time.time() - lookback_seconds
    rows = get_historical_trades(since_ts=since_ts, until_ts=None, base_dir=base)
    if not rows:
        return []
    out = []
    for r in rows:
        try:
            maker_a = r.get("maker_amount")
            taker_a = r.get("taker_amount")
            maker_asset = r.get("maker_asset_id", 0)
            if maker_a is None or taker_a is None:
                continue
            ma, ta = int(maker_a), int(taker_a)
            if ma + ta <= 0:
                continue
            # USDC has 6 decimals; outcome token amount vs USDC -> price
            if maker_asset == 0:
                price = ta / (ma + ta) if (ma + ta) else None
            else:
                price = ma / (ma + ta) if (ma + ta) else None
            if price is None or not (0 <= price <= 1):
                continue
            ts = r.get("timestamp") or r.get("_fetched_at")
            if ts is None:
                continue
            if hasattr(ts, "timestamp"):
                t = ts.timestamp()
            else:
                try:
                    t = pd.Timestamp(ts).timestamp()
                except Exception:
                    continue
            out.append({"t": t, "mid": round(float(price), 4)})
        except Exception:
            continue
    out.sort(key=lambda x: x["t"])
    return out
