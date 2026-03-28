#!/usr/bin/env python3
"""
LLM layer (Anthropic/Claude Haiku): probability estimates for passed markets.
Enabled by: POLYMARKET_USE_LLM=1 + ANTHROPIC_API_KEY=sk-ant-...

Cost optimization:
  - Uses claude-haiku-4-5-20251001 (~$1/$5 per MTok — cheapest Claude model)
  - Tight prompts: title + mid price only (~80 input tokens per market)
  - In-memory cache: only calls API for markets not seen in LLM_CACHE_TTL seconds (default 1hr)
  - Batch: sends up to LLM_BATCH_SIZE markets per API call (fewer round trips)
  - Only calls API when POLYMARKET_USE_LLM=1 and ANTHROPIC_API_KEY is set

Typical cost: ~$0.01-0.05/day at 5s scan interval with 20-40 new markets/hour.
"""

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

USE_LLM_ENV = "POLYMARKET_USE_LLM"
ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"

# Cheapest Claude model: Haiku 4.5 = $1 input / $5 output per MTok
LLM_MODEL = os.environ.get("POLYMARKET_LLM_MODEL", "claude-haiku-4-5-20251001")

# Cache TTL: don't re-call API for a market we priced within this window
LLM_CACHE_TTL = int(os.environ.get("POLYMARKET_LLM_CACHE_TTL", "3600"))  # 1 hour

# Batch size: markets per API call (reduces round trips)
LLM_BATCH_SIZE = int(os.environ.get("POLYMARKET_LLM_BATCH_SIZE", "10"))

# In-memory cache: {token_id: {"p": float, "ts": float}}
_p_cache: Dict[str, Dict[str, Any]] = {}

_warned_once = False


def use_llm() -> bool:
    """True if POLYMARKET_USE_LLM is set to 1/true/yes."""
    v = (os.environ.get(USE_LLM_ENV) or "").strip().lower()
    return v in ("1", "true", "yes", "on")


def _has_api_key() -> bool:
    key = (os.environ.get(ANTHROPIC_API_KEY_ENV) or "").strip()
    return key.startswith("sk-ant-") and len(key) > 20


def _call_haiku(markets: List[Dict[str, Any]]) -> Dict[str, float]:
    """
    Batch call to Claude Haiku. Returns {token_id: p_yes}.
    Keeps prompt minimal: title + market_price only (~80 input tokens/market).
    """
    import urllib.request

    if not markets:
        return {}

    lines = []
    for i, m in enumerate(markets, 1):
        title = (m.get("title") or m.get("token_id", "")[:24])[:80]
        mid = m.get("mid")
        mid_str = f" (market_price={mid:.2f})" if mid is not None else ""
        lines.append(f"{i}. {title}{mid_str}")

    system = (
        "You are a prediction market probability estimator. "
        "Respond ONLY with a JSON object mapping line number (as string) to YES probability (0.0-1.0). "
        "No explanation. No markdown. Example: {\"1\":0.72,\"2\":0.35}"
    )
    user = (
        "Estimate probability each market resolves YES. "
        "Use market_price as prior, adjust if you have better information.\n\n"
        + "\n".join(lines)
    )

    payload = json.dumps({
        "model": LLM_MODEL,
        "max_tokens": 256,
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }).encode()

    api_key = os.environ.get(ANTHROPIC_API_KEY_ENV, "").strip()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        logger.warning("[LLM] API call failed: %s", e)
        return {}

    try:
        text = ""
        for block in data.get("content", []):
            if block.get("type") == "text":
                text = block["text"].strip()
                break
        if not text:
            return {}
        # Strip accidental markdown fences
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        raw = json.loads(text.strip())
    except Exception as e:
        logger.warning("[LLM] Parse error: %s | raw: %.200s", e, text)
        return {}

    result = {}
    for i, m in enumerate(markets, 1):
        val = raw.get(str(i))
        if val is not None:
            try:
                p = float(val)
                if 0.0 < p < 1.0:
                    result[m["token_id"]] = p
            except (TypeError, ValueError):
                pass

    usage = data.get("usage", {})
    logger.debug(
        "[LLM] Haiku batch %d markets | in=%s out=%s tokens | %d estimates",
        len(markets), usage.get("input_tokens", "?"), usage.get("output_tokens", "?"), len(result),
    )
    return result


def get_llm_p_overrides(
    passed_results: List[dict],
    memories_path: Optional[str] = None,
    min_ev: float = 0.0,
) -> Optional[Dict[str, float]]:
    """
    Get Haiku p estimates for markets not in cache. Returns {token_id: p} or None.
    Cache hit = free (no API call). Stale/new markets are batched and sent to Haiku.
    """
    global _warned_once

    if not use_llm():
        return None

    if not _has_api_key():
        if not _warned_once:
            logger.warning(
                "[LLM] POLYMARKET_USE_LLM=1 but ANTHROPIC_API_KEY missing or invalid. "
                "Set ANTHROPIC_API_KEY=sk-ant-... to enable Haiku probability estimates."
            )
            _warned_once = True
        return None

    now = time.time()

    # Split: cache hits vs markets that need a fresh API call
    to_fetch = []
    for r in passed_results:
        tid = r.get("token_id")
        if not tid:
            continue
        cached = _p_cache.get(tid)
        if cached and (now - cached["ts"]) < LLM_CACHE_TTL:
            continue  # still fresh
        market = r.get("market") or {}
        title = (
            market.get("question")
            or market.get("title")
            or market.get("groupItemTitle")
            or ""
        )[:80]
        stats = r.get("book_stats") or {}
        mid = stats.get("mid")
        to_fetch.append({"token_id": tid, "title": title, "mid": mid})

    # Fetch new/stale markets in batches
    if to_fetch:
        for i in range(0, len(to_fetch), LLM_BATCH_SIZE):
            batch = to_fetch[i: i + LLM_BATCH_SIZE]
            batch_p = _call_haiku(batch)
            for tid, p in batch_p.items():
                _p_cache[tid] = {"p": p, "ts": now}

    # Assemble final output from cache
    out = {}
    for r in passed_results:
        tid = r.get("token_id")
        if tid and tid in _p_cache and (now - _p_cache[tid]["ts"]) < LLM_CACHE_TTL:
            out[tid] = _p_cache[tid]["p"]

    if out:
        logger.info("[LLM] %d p-overrides (Haiku, %d fresh, %d cached)",
                    len(out), len(to_fetch), len(out) - min(len(to_fetch), len(out)))
    return out if out else None


def get_llm_recommendations(
    passed_results: List[dict],
    ev_rule: str = "EV = p - price; only if EV > 0",
    memories_path: Optional[str] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Not used — LLM p overrides feed into EV+Kelly pipeline via get_llm_p_overrides."""
    return None
