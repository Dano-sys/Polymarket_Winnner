# Optional strategies: mean reversion, momentum, new market sniper, event calendar,
# liquidity_rewards, liquidation_sweeper (ANTHROPIC_AND_BOT_IDEAS).
# Each strategy receives (passed_results, bankroll_usd, context) and returns List[Signal].

from .mean_reversion import mean_reversion_signals
from .momentum import momentum_signals
from .new_market_sniper import new_market_sniper_signals
from .event_calendar import event_calendar_signals
from .liquidity_rewards import liquidity_rewards_signals
from .liquidation_sweeper import liquidation_sweeper_signals

__all__ = [
    "mean_reversion_signals",
    "momentum_signals",
    "new_market_sniper_signals",
    "event_calendar_signals",
    "liquidity_rewards_signals",
    "liquidation_sweeper_signals",
]

