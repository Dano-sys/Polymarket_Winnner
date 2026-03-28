#!/usr/bin/env python3
"""
Execution engine: paper (simulated) and live (Polymarket CLOB via py_clob_client).
Paper mode logs trades and maintains virtual balance/positions; use for testing.
"""

import logging
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("execution")


class ExecutionEngine(ABC):
    @abstractmethod
    def execute_signal(self, signal: Any, size_usd: Optional[float] = None, execution_price: Optional[float] = None) -> Optional[str]:
        """Place order for signal. Returns order_id or None. size_usd overrides signal.size_usd if set.
        execution_price: when set (e.g. by run_bot), used as fill/limit; else limit_price / signal.price / book."""

    @abstractmethod
    def sync_positions(self) -> None:
        """Refresh positions from exchange or local state."""

    @abstractmethod
    def get_balance(self) -> float:
        """Current balance in USDC."""

    @abstractmethod
    def get_positions(self) -> Dict[str, Any]:
        """token_id -> { size, avg_price } or similar."""

    def cancel_stale_orders(self, max_age_seconds: int = 300) -> None:
        """Override in live engine to cancel old open orders. No-op for paper."""


class PaperExecutionEngine(ExecutionEngine):
    """Simulates trades: logs only, maintains virtual balance and positions.
    State is in-memory only: on every restart, trades and positions are zeroed and balance returns to starting_balance_usd.
    default_size_usd: fallback order size per trade when signal has none (same as live POLYMARKET_ORDER_SIZE)."""

    def __init__(self, starting_balance_usd: float = 1000.0, default_size_usd: float = 20.0):
        self.starting_balance_usd = float(starting_balance_usd)
        self.balance = float(starting_balance_usd)
        self.default_size_usd = float(default_size_usd)
        # position: {cost (USD), avg_price (weighted entry price)}
        self.positions: Dict[str, Dict[str, float]] = {}
        self.trade_log: List[Dict[str, Any]] = []

    def execute_signal(self, signal: Any, size_usd: Optional[float] = None, execution_price: Optional[float] = None) -> Optional[str]:
        from bot.signals import strategy_execution_price

        # Prefer caller/signal size (Kelly, strategies); use default_size_usd only when no size given
        size = size_usd if size_usd is not None else getattr(signal, "size_usd", self.default_size_usd)
        tid = getattr(signal, "token_id", None) or (signal.get("token_id") if isinstance(signal, dict) else "")
        side = getattr(signal, "side", "BUY") or (signal.get("side", "BUY") if isinstance(signal, dict) else "BUY")
        price = execution_price
        if price is None:
            price, _ = strategy_execution_price(signal, side, {})
        if price is None:
            price = getattr(signal, "price", None) or (signal.get("price") if isinstance(signal, dict) else None)
        if price is not None:
            price = float(price)
        if side == "SELL":
            pos = self.positions.get(tid, {"cost": 0.0, "avg_price": 0.0})
            pos_cost = pos.get("cost", 0) or 0
            if pos_cost <= 0:
                logger.warning("[PAPER] Skip SELL: no position for %s", tid[:16] if tid else "?")
                return None
            size = min(size, pos_cost)
        if size <= 0 or (side == "BUY" and size > self.balance):
            logger.warning("[PAPER] Skip: size=%s balance=%s", size, self.balance)
            return None
        reason = getattr(signal, "reason", "") or (signal.get("reason", "") if isinstance(signal, dict) else "")
        title = getattr(signal, "title", "") or (signal.get("title", "") if isinstance(signal, dict) else "")
        strategy = getattr(signal, "strategy", "") or (signal.get("strategy", "") if isinstance(signal, dict) else "")

        now = time.time()
        when = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        trade = {
            "timestamp": now,
            "when": when,
            "token_id": tid,
            "side": side,
            "size_usd": size,
            "price": price,
            "reason": reason,
            "title": (title or "")[:80],
            "strategy": strategy or "ev_kelly",
        }
        self.trade_log.append(trade)

        if side == "BUY":
            self.balance -= size
            pos = self.positions.get(tid, {"cost": 0.0, "avg_price": 0.0})
            old_cost = pos.get("cost", 0) or 0
            old_avg = pos.get("avg_price", 0) or 0
            entry_price = price if price and price > 0 else 1.0
            new_cost = old_cost + size
            new_avg = (old_cost * old_avg + size * entry_price) / new_cost if new_cost > 0 else entry_price
            pos["cost"] = new_cost
            pos["avg_price"] = new_avg
            self.positions[tid] = pos
        else:
            if tid in self.positions:
                pos = self.positions[tid]
                pos["cost"] = max(0.0, (pos.get("cost") or 0) - size)
                # avg_price unchanged for remaining position
            self.balance += size

        market_label = (title or tid[:16] + "…") if title or tid else "—"
        # So user sees: price, how many shares, size in $, and reason
        shares_str = ""
        if price and price > 0 and size > 0:
            shares_str = " (%.1f shares)" % (size / price)
        rsn = (reason or "—")[:90]
        logger.info(
            "[PAPER] %s | price %.2f | $%.2f%s | %s | %s | %s",
            side, price if price is not None else 0, size, shares_str, strategy or "—", market_label[:40], rsn,
        )
        return f"paper-{len(self.trade_log)}"

    def sync_positions(self) -> None:
        pass

    def get_balance(self) -> float:
        return self.balance

    def get_positions(self) -> Dict[str, Any]:
        # size = cost (USD exposure) for compatibility with run_bot total_exposure
        return {k: {"size": v["cost"], "avg_price": v["avg_price"]} for k, v in self.positions.items() if (v.get("cost") or 0) > 0}

    def get_position_details(self) -> List[Dict[str, Any]]:
        """Return list of {token_id, size, avg_price, title, strategy} for each position (title/strategy from last BUY trade)."""
        out = []
        for tid, pos in self.positions.items():
            cost = pos.get("cost") or 0
            if cost <= 0:
                continue
            avg_price = pos.get("avg_price") or 0
            title = ""
            strategy = ""
            for t in reversed(self.trade_log):
                if (t.get("token_id") == tid) and (t.get("side") == "BUY"):
                    title = t.get("title") or ""
                    strategy = t.get("strategy") or ""
                    break
            out.append({
                "token_id": tid,
                "size": cost,
                "avg_price": avg_price,
                "title": (title or tid[:24])[:50],
                "strategy": strategy or "?",
            })
        return out

    def get_starting_balance(self) -> float:
        """Starting balance (for paper P&L)."""
        return self.starting_balance_usd

    def summary(self) -> str:
        pnl = self.balance - self.starting_balance_usd
        pnl_pct = (pnl / self.starting_balance_usd * 100) if self.starting_balance_usd else 0.0
        n_buys = sum(1 for t in self.trade_log if (t.get("side") or "BUY") == "BUY")
        n_sells = sum(1 for t in self.trade_log if (t.get("side") or "") == "SELL")
        lines = [
            "--- Paper Trading Summary ---",
            f"Starting balance: ${self.starting_balance_usd:.2f}",
            f"Final balance: ${self.balance:.2f}",
            f"Paper P&L: ${pnl:+.2f} ({pnl_pct:+.1f}%)",
            f"Total trades: {len(self.trade_log)} (BUY: {n_buys}, SELL: {n_sells})",
            f"Open positions: {len([p for p in self.positions.values() if (p.get('cost') or 0) > 0])}",
            "",
            "Trades (market | side | amount | when):",
        ]
        for t in self.trade_log:
            title = (t.get("title") or t.get("token_id", "")[:20] or "—")
            if len(title) > 45:
                title = title[:42] + "..."
            lines.append(f"  {t.get('when', '')} | {t.get('side', '?')} $ {t.get('size_usd', 0):.2f} | {title}")
        lines.append("")
        lines.append("Open positions (token_id | cost USD | avg_price):")
        for tid, pos in self.positions.items():
            if (pos.get("cost") or 0) > 0:
                lines.append(f"  {tid[:24]}... : ${pos['cost']:.2f} @ {pos.get('avg_price', 0):.2f}")
        return "\n".join(lines)


def _get_live_client():
    """Return py_clob_client ClobClient if available and configured."""
    try:
        from py_clob_client.client import ClobClient
        return ClobClient
    except ImportError:
        return None


class LiveExecutionEngine(ExecutionEngine):
    """
    Live execution via Polymarket CLOB (same pattern as copy bot: gasless create_and_post_order).
    Env: POLYMARKET_PRIVATE_KEY (required), POLYMARKET_CHAIN_ID (default 137),
    POLYMARKET_FUNDER (optional proxy), POLYMARKET_SIGNATURE_TYPE (0=EOA, 1/2=proxy).
    """

    def __init__(
        self,
        private_key: str,
        chain_id: int = 137,
        host: str = "https://clob.polymarket.com",
        default_size_usd: float = 20.0,
        funder: Optional[str] = None,
        signature_type: int = 0,
    ):
        ClobClient = _get_live_client()
        if ClobClient is None:
            raise ImportError("Live execution requires: pip install py-clob-client")
        kwargs = {"host": host, "key": private_key, "chain_id": chain_id, "signature_type": signature_type}
        if funder and funder.strip():
            kwargs["funder"] = funder.strip()
        self.client = ClobClient(**kwargs)
        creds = self.client.create_or_derive_api_creds()
        self.client.set_api_creds(creds)
        self.default_size_usd = default_size_usd
        self.open_orders: Dict[str, Any] = {}
        self._positions: Dict[str, Any] = {}

    def _order_opts(self, token_id: str):
        """Neg risk and tick_size for token (copy-bot style)."""
        try:
            from py_clob_client.clob_types import PartialCreateOrderOptions
            neg_risk = False
            if getattr(self.client, "get_neg_risk", None):
                neg_risk = bool(self.client.get_neg_risk(token_id))
            return PartialCreateOrderOptions(neg_risk=neg_risk)
        except Exception:
            return None

    def execute_signal(self, signal: Any, size_usd: Optional[float] = None, execution_price: Optional[float] = None) -> Optional[str]:
        from py_clob_client.order_builder.constants import BUY, SELL
        from py_clob_client.clob_types import OrderArgs

        from bot.book_utils import book_effective_buy_price_for_size, book_effective_sell_price_for_size
        from bot.signals import strategy_execution_price

        size = size_usd if size_usd is not None else getattr(signal, "size_usd", self.default_size_usd)
        tid = getattr(signal, "token_id", None) or (signal.get("token_id") if isinstance(signal, dict) else None)
        side = getattr(signal, "side", "BUY") or (signal.get("side", "BUY") if isinstance(signal, dict) else "BUY")
        if not tid:
            return None
        try:
            raw_book = self.client.get_order_book(tid)
            if isinstance(raw_book, dict):
                book = raw_book
            else:
                book = {
                    "bids": getattr(raw_book, "bids", []) or [],
                    "asks": getattr(raw_book, "asks", []) or [],
                }
            asks = book.get("asks") or []
            bids = book.get("bids") or []
            best_ask = None
            best_bid = None
            if asks:
                best_ask = float(asks[0].get("price", asks[0][0]) if isinstance(asks[0], dict) else asks[0][0])
            if bids:
                best_bid = float(bids[0].get("price", bids[0][0]) if isinstance(bids[0], dict) else bids[0][0])

            price = None
            if execution_price is not None:
                try:
                    v = float(execution_price)
                    if 0.01 <= v <= 0.99:
                        price = round(v, 2)
                except (TypeError, ValueError):
                    pass
            if price is None:
                price, _ = strategy_execution_price(signal, side, {"best_bid": best_bid, "best_ask": best_ask})
            if price is None:
                if side == "BUY":
                    if best_ask is None:
                        logger.warning("No asks for %s", tid)
                        return None
                    price = round(min(best_ask + 0.01, 0.99), 2)
                else:
                    if best_bid is None:
                        logger.warning("No bids for %s", tid)
                        return None
                    price = round(max(best_bid - 0.01, 0.01), 2)
            price = max(0.01, min(0.99, price))
            num_shares = size / price if price > 0 else 0
            if num_shares < 0.1:
                return None

            best = best_ask if side == "BUY" else best_bid
            # Price impact cap (STRATEGY_REFERENCES); needs top of book
            max_vwap_slippage = 0.05
            if best is not None:
                if side == "BUY":
                    vwap, _w, fillable = book_effective_buy_price_for_size(book, num_shares)
                    if vwap > 0 and vwap > best + max_vwap_slippage and fillable < num_shares - 0.01:
                        num_shares = fillable
                        if num_shares < 0.1:
                            return None
                else:
                    vwap, _w, fillable = book_effective_sell_price_for_size(book, num_shares)
                    if vwap > 0 and vwap < best - max_vwap_slippage and fillable < num_shares - 0.01:
                        num_shares = fillable
                        if num_shares < 0.1:
                            return None

            # Gasless path: create_and_post_order (same as copy bot)
            order_side = BUY if side == "BUY" else SELL
            order_args = OrderArgs(token_id=tid, price=price, size=num_shares, side=order_side)
            opts = self._order_opts(tid)
            resp = self.client.create_and_post_order(order_args, opts)
            order_id = resp.get("orderID") or resp.get("order_id") if isinstance(resp, dict) else None
            logger.info("Placed %s order: %.2f shares @ %s (order %s)", side, num_shares, price, order_id)
            if order_id:
                self.open_orders[order_id] = {"signal": signal, "price": price, "size": num_shares, "status": "open"}
            return order_id
        except Exception as e:
            logger.error("Order failed: %s", e)
            return None

    def sync_positions(self) -> None:
        try:
            positions = self.client.get_positions()
            self._positions = {}
            for p in positions or []:
                asset = p.get("asset") or {}
                tid = asset.get("token_id") or p.get("token_id")
                sz = float(p.get("size", 0) or 0)
                if tid and sz > 0:
                    self._positions[tid] = {"size": sz, "avg_price": float(p.get("avgPrice", 0) or 0)}
        except Exception as e:
            logger.error("Position sync failed: %s", e)

    def get_balance(self) -> float:
        try:
            return float(self.client.get_balance())
        except Exception:
            return 0.0

    def get_positions(self) -> Dict[str, Any]:
        return dict(self._positions)

    def cancel_stale_orders(self, max_age_seconds: int = 300) -> None:
        try:
            open_orders = self.client.get_orders(params={"state": "open"})
            for order in open_orders or []:
                oid = order.get("id") or order.get("orderID")
                if oid:
                    self.client.cancel(oid)
                    logger.info("Cancelled stale order %s", oid)
        except Exception as e:
            logger.error("Cancel failed: %s", e)
