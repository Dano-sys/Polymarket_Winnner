"""
Liquidation sweeper: when order book shows a large sweep of levels, buy the dip.
From ANTHROPIC_AND_BOT_IDEAS: "Big sells temporarily crush price; when order book shows
a large sweep of levels, buy the dip (needs book delta or similar)."
Stub: returns no signals until book-delta / sweep detection is implemented.
"""

from typing import Any, Dict, List

from ..signals import Signal


def liquidation_sweeper_signals(
    passed_results: List[dict],
    bankroll_usd: float,
    context: Dict[str, Any],
) -> List[Signal]:
    """
    Emit BUY signals when a large sweep of ask levels is detected (dip after big sells).
    Requires book delta or historical book snapshots; for now returns [].
    """
    # TODO: track book snapshots or deltas; detect "sweep" (e.g. ask depth dropped sharply);
    # then emit Signal(side="BUY", ...) for the dip. For now no-op.
    return []
