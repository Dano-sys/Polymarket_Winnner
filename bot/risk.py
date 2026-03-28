#!/usr/bin/env python3
"""
Risk manager: kill switch, position limits, total exposure, drawdown halt, trade rate limit.
Every trade must pass approve_trade() before execution.
"""

import os
import sys
import time
from typing import Any, Dict, Optional, Tuple

# Default kill switch: create this file to halt the bot immediately
DEFAULT_KILL_SWITCH_FILE = "/tmp/polymarket_bot_kill"


class RiskManager:
    def __init__(
        self,
        max_position_size_usd: float = 50.0,
        max_total_exposure_usd: float = 200.0,
        max_drawdown_pct: float = 0.10,
        max_trades_per_hour: int = 20,
        kill_switch_file: str = DEFAULT_KILL_SWITCH_FILE,
        min_balance_reserve_pct: float = 0.10,
        max_brier_for_trade: Optional[float] = 0.25,
    ):
        self.max_position_size_usd = max_position_size_usd
        self.max_total_exposure_usd = max_total_exposure_usd
        self.max_drawdown_pct = max_drawdown_pct
        self.max_trades_per_hour = max_trades_per_hour
        self.kill_switch_file = kill_switch_file
        self.min_balance_reserve_pct = min_balance_reserve_pct
        self.max_brier_for_trade = max_brier_for_trade  # STRATEGY_REFERENCES: skip when calibration poor
        self.starting_balance: Optional[float] = None
        self.trade_timestamps: list = []

    def check_kill_switch(self) -> None:
        """Exit process if kill switch file exists."""
        if os.path.exists(self.kill_switch_file):
            print("KILL SWITCH ACTIVATED — halting all trading", file=sys.stderr)
            sys.exit(1)

    def set_starting_balance(self, balance: float) -> None:
        if self.starting_balance is None:
            self.starting_balance = balance

    def check_drawdown(self, current_balance: float) -> bool:
        """True if we are within drawdown limit."""
        if self.starting_balance is None or self.starting_balance <= 0:
            return True
        drawdown = (self.starting_balance - current_balance) / self.starting_balance
        if drawdown >= self.max_drawdown_pct:
            return False
        return True

    def check_trade_rate(self) -> bool:
        """True if we can still trade this hour."""
        now = time.time()
        cutoff = now - 3600
        self.trade_timestamps = [t for t in self.trade_timestamps if t > cutoff]
        return len(self.trade_timestamps) < self.max_trades_per_hour

    def approve_trade(
        self,
        signal: Any,
        proposed_size_usd: float,
        positions: Dict[str, Any],
        balance: float,
        brier: Optional[float] = None,
        historical_brier: Optional[float] = None,
    ) -> Tuple[bool, str]:
        """
        Gate every trade. Returns (approved: bool, reason: str).
        positions: token_id -> { "size": float, "avg_price": float } or similar.
        brier: optional; when set and max_brier_for_trade set, reject if brier > max (poor calibration).
        historical_brier: optional; when set (e.g. from pma data) and max_brier_for_trade set, reject if historical_brier > max.
        """
        self.check_kill_switch()

        if self.max_brier_for_trade is not None and brier is not None and brier > self.max_brier_for_trade:
            return False, f"Brier {brier:.2f} > {self.max_brier_for_trade} (poor calibration)"
        if self.max_brier_for_trade is not None and historical_brier is not None and historical_brier > self.max_brier_for_trade:
            return False, f"Historical Brier {historical_brier:.2f} > {self.max_brier_for_trade} (poor historical calibration)"

        if not self.check_trade_rate():
            return False, "Trade rate limit reached"

        token_id = getattr(signal, "token_id", None) or (signal.get("token_id") if isinstance(signal, dict) else None)
        if not token_id:
            return False, "Missing token_id"

        side = getattr(signal, "side", "BUY") or (signal.get("side", "BUY") if isinstance(signal, dict) else "BUY")

        # Allow SELL even when in drawdown (take profit / cut loss); only gate BUY on drawdown
        if side != "SELL" and not self.check_drawdown(balance):
            return False, "Drawdown limit reached"

        current_size = 0.0
        pos = positions.get(token_id)
        if pos:
            current_size = float(pos.get("size", 0) or pos.get("size_usd", 0))

        if side == "SELL":
            if current_size < proposed_size_usd:
                return False, f"Insufficient position to sell (have {current_size:.0f}, want {proposed_size_usd:.0f})"
            self.trade_timestamps.append(time.time())
            return True, "Approved"

        # BUY checks
        new_position_usd = current_size + proposed_size_usd
        if new_position_usd > self.max_position_size_usd:
            return False, f"Position would exceed {self.max_position_size_usd} limit"

        total_exposure = sum(
            float(p.get("size", 0) or p.get("size_usd", 0))
            for p in positions.values()
        )
        if total_exposure + proposed_size_usd > self.max_total_exposure_usd:
            return False, f"Total exposure would exceed {self.max_total_exposure_usd} limit"

        reserve = balance * self.min_balance_reserve_pct
        if proposed_size_usd > balance - reserve:
            return False, "Insufficient balance (reserve)"

        self.trade_timestamps.append(time.time())
        return True, "Approved"
