#!/usr/bin/env python3
"""
Optional LLM layer (Anthropic/Claude): research/signal mode for p estimates and trade recommendations.
From ANTHROPIC_AND_BOT_IDEAS: "Use case: send market title, description to Claude; ask for
probability estimate and one-line rationale. Store as p for EV/Kelly."
LLM is OFF by default; set POLYMARKET_USE_LLM=1 and provide ANTHROPIC_API_KEY to enable in future.
When enabled (future): tools like get_passing_markets, get_order_book, store_p, get_stored_p;
prompt: "Given these markets and EV = p - price, which would you trade and what p?"
"""

import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Env: set to 1 to enable LLM (future: Claude API); for now no-op when enabled without implementation
USE_LLM_ENV = "POLYMARKET_USE_LLM"
ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"


def use_llm() -> bool:
    """True if POLYMARKET_USE_LLM is set to 1/true/yes. Default False."""
    v = (os.environ.get(USE_LLM_ENV) or "").strip().lower()
    return v in ("1", "true", "yes", "on")


def get_llm_p_overrides(
    passed_results: List[dict],
    memories_path: Optional[str] = None,
    min_ev: float = 0.0,
) -> Optional[Dict[str, float]]:
    """
    Optional: get probability overrides from LLM (Claude) for passed markets.
    When LLM is disabled (default): returns None.
    When LLM is enabled but not yet implemented: returns None and logs once.
    Future: call Claude with market title/description, get p + rationale, return { token_id: p }.
    """
    if not use_llm():
        return None
    # Future: if os.environ.get(ANTHROPIC_API_KEY_ENV): call Claude API, return { token_id: p }
    # For now we have no implementation; leave a clear extension point.
    logger.debug("LLM layer enabled (POLYMARKET_USE_LLM=1) but Claude integration not yet implemented; using stored p only.")
    return None


def get_llm_recommendations(
    passed_results: List[dict],
    ev_rule: str = "EV = p - price; only if EV > 0",
    memories_path: Optional[str] = None,
) -> Optional[List[Dict[str, Any]]]:
    """
    Optional: ask LLM for trade/no-trade and size given EV rule.
    When LLM disabled or not implemented: returns None (signal generator runs as usual).
    Future: send passed markets + book stats + stored p to Claude; return list of
    { condition_id, token_id, side, size, reason, p } for execution to consider.
    """
    if not use_llm():
        return None
    logger.debug("LLM recommendations not yet implemented; using signal generator only.")
    return None
