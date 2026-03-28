#!/usr/bin/env python3
"""
WebSocket-first order book cache (Polymarket market channel). Scanner uses this first; REST poll is backup for cache misses.
Subscribe to token_ids; cache receives book snapshots and updates.
Tunable via env: POLYMARKET_WS_PING_INTERVAL, POLYMARKET_WS_RECONNECT_INTERVAL, POLYMARKET_WS_RECV_TIMEOUT, POLYMARKET_WS_MAX_SUBSCRIBE.
Defaults are tuned for speed (fast ping, frequent reconnect to pick up new tokens).
"""

import json
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger("ws_books")

WS_MARKET_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"

# Fast defaults (override via env or WSBookCache(..., ping_interval=..., etc.))
def _ws_default(key: str, default: Any, cast: type = int) -> Any:
    v = os.environ.get(key)
    if v is None or v.strip() == "":
        return default
    try:
        x = float(v.strip())
        return cast(x) if cast is float else int(x)
    except (ValueError, TypeError):
        return default


def _run_ws_loop(
    cache: Dict[str, dict],
    get_subscribe_ids: Any,
    stop: threading.Event,
    ping_interval: int = 5,
    reconnect_interval: int = 60,
    recv_timeout: float = 1.5,
    max_subscribe: int = 200,
) -> None:
    try:
        import websocket
    except ImportError:
        logger.warning("websocket-client not installed: pip install websocket-client")
        return
    last_ping = time.time()
    last_connect = 0.0
    ws = None
    while not stop.is_set():
        try:
            current = list(get_subscribe_ids() or [])[:max_subscribe]
            ws = websocket.create_connection(WS_MARKET_URL, timeout=10)
            last_connect = time.time()
            # Subscribe immediately (required or server may close)
            if current:
                msg = {
                    "assets_ids": list(current),
                    "type": "market",
                    "custom_feature_enabled": True,
                }
                ws.send(json.dumps(msg))
            while not stop.is_set():
                # Periodic reconnect to pick up new token_ids from set_subscription()
                if time.time() - last_connect > reconnect_interval:
                    break
                try:
                    ws.settimeout(recv_timeout)
                    raw = ws.recv()
                except Exception as e:
                    if "timed out" in str(e).lower() or "timeout" in str(e).lower():
                        if time.time() - last_ping > ping_interval:
                            ws.send("PING")
                            last_ping = time.time()
                        continue
                    raise
                if raw == "PONG":
                    continue
                try:
                    data = json.loads(raw) if isinstance(raw, str) else raw
                except Exception:
                    continue
                event = data.get("event_type") or data.get("type")
                if event == "book":
                    aid = data.get("asset_id")
                    if aid and (data.get("bids") is not None or data.get("asks") is not None):
                        cache[aid] = {
                            "bids": data.get("bids") or [],
                            "asks": data.get("asks") or [],
                        }
                elif event == "best_bid_ask":
                    aid = data.get("asset_id")
                    if aid:
                        existing = cache.get(aid) or {"bids": [], "asks": []}
                        if data.get("bid_price") is not None:
                            existing["bids"] = [{"price": str(data["bid_price"]), "size": str(data.get("bid_size", "0"))}]
                        if data.get("ask_price") is not None:
                            existing["asks"] = [{"price": str(data["ask_price"]), "size": str(data.get("ask_size", "0"))}]
                        cache[aid] = existing
        except Exception as e:
            if not stop.is_set():
                logger.debug("WS reconnect: %s", e)
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
        ws = None
        time.sleep(1)


class WSBookCache:
    """Thread-safe cache updated by WebSocket; pass to scan_markets.run_pipeline(..., book_cache=cache.get_cache()).
    Tunable: ping_interval (s), reconnect_interval (s), recv_timeout (s), max_subscribe (token count).
    Env: POLYMARKET_WS_PING_INTERVAL, POLYMARKET_WS_RECONNECT_INTERVAL, POLYMARKET_WS_RECV_TIMEOUT, POLYMARKET_WS_MAX_SUBSCRIBE.
    """

    def __init__(
        self,
        token_ids: Optional[List[str]] = None,
        *,
        ping_interval: Optional[int] = None,
        reconnect_interval: Optional[int] = None,
        recv_timeout: Optional[float] = None,
        max_subscribe: Optional[int] = None,
    ):
        self._cache: Dict[str, dict] = {}
        self._lock = threading.Lock()
        self._subscribe_ids: List[str] = list(token_ids or [])
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._ping_interval = ping_interval if ping_interval is not None else _ws_default("POLYMARKET_WS_PING_INTERVAL", 5)
        self._reconnect_interval = reconnect_interval if reconnect_interval is not None else _ws_default("POLYMARKET_WS_RECONNECT_INTERVAL", 60)
        self._recv_timeout = recv_timeout if recv_timeout is not None else _ws_default("POLYMARKET_WS_RECV_TIMEOUT", 1.5, float)
        self._max_subscribe = max_subscribe if max_subscribe is not None else _ws_default("POLYMARKET_WS_MAX_SUBSCRIBE", 200)

    def get_cache(self) -> Dict[str, dict]:
        """Return the cache dict (use as book_cache= in run_pipeline)."""
        with self._lock:
            return dict(self._cache)

    def _get_subscribe_ids_snapshot(self) -> List[str]:
        """Thread-safe snapshot of subscription list for WS thread."""
        with self._lock:
            return list(self._subscribe_ids)[: self._max_subscribe]

    def set_subscription(self, token_ids: List[str]) -> None:
        """Update subscribed token IDs; used on next reconnect (periodic every reconnect_interval)."""
        with self._lock:
            self._subscribe_ids = list(token_ids)[: self._max_subscribe]

    def start(self) -> None:
        """Start WebSocket thread (daemon)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=_run_ws_loop,
            args=(
                self._cache,
                self._get_subscribe_ids_snapshot,
                self._stop,
                self._ping_interval,
                self._reconnect_interval,
                self._recv_timeout,
                self._max_subscribe,
            ),
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "WebSocket book cache started (ping=%ss reconnect=%ss recv_timeout=%.1fs max_sub=%s)",
            self._ping_interval,
            self._reconnect_interval,
            self._recv_timeout,
            self._max_subscribe,
        )

    def stop(self) -> None:
        """Stop WebSocket thread."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
            self._thread = None
