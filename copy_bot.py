"""
Polymarket Copy Trading Bot v2 – FULL FEATURED
================================================
Features:
  - Copy top 5 traders from Polymarket leaderboard
  - TEST mode (paper trading) / LIVE mode (real money)
  - Telegram + Discord notifications
  - Win-rate filtering per trader
  - Take-profit / stop-loss / trailing-stop auto-exits
  - Market category filtering
  - Per-market cooldown (anti-pile-up)
  - Balance monitoring & auto-pause
  - WebSocket real-time trade detection (CLOB market channel + Sports API game state)
  - Multi-leaderboard strategy (WEEK + MONTH mix)
  - Whale-size-weighted copy ratios
  - Full risk management suite
  - Railway compatible (Procfile runs bot + dashboard)
"""

import os
import sys
import json
import time
import math
import logging
from logging.handlers import RotatingFileHandler
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import threading
import traceback
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional, Any, Tuple
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
# Production (e.g. Railway): set variables in the host's Variables tab; they override files below.
# Both loads use override=False so any variable already in os.environ (e.g. Railway) is kept.
# After changing variables on Railway, redeploy or restart the service for the bot to pick them up.
_base = Path(__file__).parent
load_dotenv(_base / ".env", override=False)
load_dotenv(_base / "env.txt", override=False)

# --- Timezone (Vancouver / Pacific by default for logs and display) ---
_tz_name = os.getenv("TZ", "America/Vancouver")
try:
    LOCAL_TZ = ZoneInfo(_tz_name)
except Exception:
    LOCAL_TZ = timezone.utc


def now_local() -> datetime:
    """Current time in the user's configured timezone (e.g. Vancouver)."""
    return datetime.now(LOCAL_TZ)


def now_utc() -> datetime:
    """Current time in UTC (for internal storage)."""
    return datetime.now(timezone.utc)


# --- Mode ---
TEST_MODE = os.getenv("TEST_MODE", "true").lower() == "true"
# Fail fast in LIVE if credentials missing (BOT_REVIEW §2.3)
if not TEST_MODE and (not os.getenv("PRIVATE_KEY", "").strip()):
    raise RuntimeError(
        "LIVE mode requires PRIVATE_KEY. Set it in the environment (e.g. Railway vars); do not commit secrets."
    )

# --- Polymarket API endpoints ---
DATA_API = "https://data-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
GAMMA_API = "https://gamma-api.polymarket.com"
# CLOB /neg-risk vs Gamma negRisk: when they disagree, default **prefer CLOB** (matching engine source for EIP-712 exchange domain).
# Gamma can lag or disagree with CLOB → wrong first signature if we prefer Gamma. Set NEG_RISK_PREFER_GAMMA=true to prefer Gamma.
# On 400 invalid signature, copy_bot retries with the *other* value (before cache flip) — fixes CLOB≠Gamma oscillation.
NEG_RISK_PREFER_GAMMA = os.getenv("NEG_RISK_PREFER_GAMMA", "false").lower() == "true"
WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
# Polymarket Sports API WebSocket — live game state (ended, period, live) for skip rules on sports BUYs
SPORTS_WS_URL = os.getenv("SPORTS_WS_URL", "wss://sports-api.polymarket.com/ws")
SPORTS_WEBSOCKET_ENABLED = os.getenv("SPORTS_WEBSOCKET_ENABLED", "true").lower() == "true"
SPORTS_SKIP_WHEN_ENDED = os.getenv("SPORTS_SKIP_WHEN_ENDED", "true").lower() == "true"
SPORTS_SKIP_WHEN_NEAR_END = os.getenv("SPORTS_SKIP_WHEN_NEAR_END", "true").lower() == "true"
# When true, skip sports BUYs while game is live (in progress); pre-game only
SPORTS_SKIP_WHEN_STARTED = os.getenv("SPORTS_SKIP_WHEN_STARTED", "false").lower() == "true"
SPORTS_NEAR_END_PERIODS = [p.strip().lower() for p in os.getenv(
    "SPORTS_NEAR_END_PERIODS", "Q4,4Q,2H,3rd,OT,F/OT,F/SO,PenaltyShootout,2/3,3/5,FT"
).split(",") if p.strip()]
# When true, skip stop-loss (and underwater trailing) on sports while WS says pre-game (not live, not ended).
# After the game is live, SL/trailing can fire again if still underwater — avoids selling into pre-tip volatility.
SPORTS_DEFER_STOP_LOSS_PRE_GAME = os.getenv("SPORTS_DEFER_STOP_LOSS_PRE_GAME", "true").lower() == "true"
# API retries (Data API): number of attempts and backoff base in seconds (sleep = base^attempt)
API_RETRIES = int(os.getenv("API_RETRIES", "3"))
API_BACKOFF_BASE_SEC = int(os.getenv("API_BACKOFF_BASE_SEC", "2"))
# Min delay between any Data/Gamma/CLOB GET (0 = no throttle). Reduces chance of hitting rate limits.
API_MIN_DELAY_SEC = float(os.getenv("API_MIN_DELAY_SEC", "0.2"))
# HTTP read timeout for Data/Gamma/CLOB requests (seconds). Increase if Polymarket API is slow.
API_TIMEOUT_SEC = int(os.getenv("API_TIMEOUT_SEC", "15"))
# Cache get_market_info(condition_id) for this many seconds (0 = no cache). Cuts repeated fetches for same market.
MARKET_INFO_CACHE_TTL = int(os.getenv("MARKET_INFO_CACHE_TTL", "300"))
# Cache CLOB midpoint prices (get_market_midpoint) for this many seconds (0 = no cache). Reduces CLOB API calls.
PRICE_CACHE_TTL = int(os.getenv("PRICE_CACHE_TTL", "30"))

# --- Wallet / trading credentials ---
PRIVATE_KEY = os.getenv("PRIVATE_KEY") or os.getenv("PROXY_PRIVATE_KEY", "")
FUNDER_ADDRESS = os.getenv("FUNDER_ADDRESS") or os.getenv("PROXY_FUNDER_ADDRESS", "")
# Prefer SIGNATURE_TYPE (e.g. Fly secrets) over PROXY_SIGNATURE_TYPE (env.txt).
# 0=EOA only; LIVE is gasless (Builder) and uses 1=POLY_PROXY or 2=GNOSIS_SAFE — must match wallet (FLY_IO.md).
SIGNATURE_TYPE = int(os.getenv("SIGNATURE_TYPE") or os.getenv("PROXY_SIGNATURE_TYPE") or "0")

# Fail fast in LIVE mode if credentials missing
if os.getenv("TEST_MODE", "true").lower() == "false" and (not PRIVATE_KEY or not PRIVATE_KEY.strip()):
    sys.exit("LIVE mode requires PRIVATE_KEY. Set it in environment (e.g. Railway) or .env. Never commit secrets.")
# Proxy/Safe requires FUNDER_ADDRESS (proxy address from polymarket.com/settings)
if os.getenv("TEST_MODE", "true").lower() == "false" and SIGNATURE_TYPE in (1, 2) and not (FUNDER_ADDRESS or "").strip():
    sys.exit("LIVE mode with proxy (SIGNATURE_TYPE 1 or 2) requires FUNDER_ADDRESS or PROXY_FUNDER_ADDRESS. "
             "Use the proxy address from polymarket.com/settings.")
# Gasless (Builder Program): CLOB orders use builder_config when all three are set (gasless path).
# Relayer (set_allowances.py) uses the same creds for on-chain approvals.
POLY_BUILDER_API_KEY = os.getenv("POLY_BUILDER_API_KEY", "")
POLY_BUILDER_SECRET = os.getenv("POLY_BUILDER_SECRET", "")
POLY_BUILDER_PASSPHRASE = os.getenv("POLY_BUILDER_PASSPHRASE", "")
POLY_RELAYER_URL = os.getenv("POLY_RELAYER_URL", "https://relayer-v2.polymarket.com")
# LIVE is gasless-only (Polymarket Builder): all three POLY_BUILDER_* required — no separate toggle.
if not TEST_MODE:
    _bk = (POLY_BUILDER_API_KEY or "").strip()
    _bs = (POLY_BUILDER_SECRET or "").strip()
    _bp = (POLY_BUILDER_PASSPHRASE or "").strip()
    if not (_bk and _bs and _bp):
        sys.exit(
            "LIVE mode requires gasless Builder keys: POLY_BUILDER_API_KEY, POLY_BUILDER_SECRET, "
            "POLY_BUILDER_PASSPHRASE (Fly secrets / .env). Trading is Builder-attributed gasless."
        )

# --- Bot parameters ---
NUM_TRADERS_TO_COPY = int(os.getenv("NUM_TRADERS_TO_COPY", "5"))
# Scale number of traders with Polymarket wallet balance (live only). More balance → more traders.
SCALE_TRADERS_WITH_BALANCE = os.getenv("SCALE_TRADERS_WITH_BALANCE", "true").lower() == "true"
NUM_TRADERS_BASE = int(os.getenv("NUM_TRADERS_BASE", "6"))  # Min traders when scaling
NUM_TRADERS_CAP = int(os.getenv("NUM_TRADERS_CAP", "20"))   # Max traders when scaling
TRADERS_PER_1000_USD = float(os.getenv("TRADERS_PER_1000_USD", "1"))  # +N traders per $1000 balance
LEADERBOARD_PERIOD = os.getenv("LEADERBOARD_PERIOD", "WEEK")
LEADERBOARD_CATEGORY = os.getenv("LEADERBOARD_CATEGORY", "OVERALL")
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "30"))
LEADERBOARD_REFRESH_MINUTES = int(os.getenv("LEADERBOARD_REFRESH_MINUTES", "60"))

# --- Multi + Trending (separate leaderboard categories; Day/Week/Month settable per category in env) ---
MULTI_LEADERBOARD_ENABLED = os.getenv("MULTI_LEADERBOARD_ENABLED", "false").lower() == "true"
# Multi category (top PnL)
MULTI_DAY = int(os.getenv("MULTI_DAY", "1"))
MULTI_WEEK = int(os.getenv("MULTI_WEEK", "3"))
MULTI_MONTH = int(os.getenv("MULTI_MONTH", "2"))
# Trending category (top volume). Defaults: 1 day, 3 week, 2 month (match multi; 2 day total when env unset e.g. Railway)
TRENDING_DAY = int(os.getenv("TRENDING_DAY", "1"))
TRENDING_WEEK = int(os.getenv("TRENDING_WEEK", "3"))
TRENDING_MONTH = int(os.getenv("TRENDING_MONTH", "2"))
# Cap total traders from day-period slots (DAY_MULTI + DAY_TRENDING). 0 = no cap; e.g. 3 = max 3 day traders combined.
MAX_DAY_SLOT_TRADERS = int(os.getenv("MAX_DAY_SLOT_TRADERS", "0"))
ORDER_LEADERBOARD_BY = os.getenv("ORDER_LEADERBOARD_BY", "PNL")
MIN_TRADER_PNL = float(os.getenv("MIN_TRADER_PNL", "0"))
MIN_TRADER_VOLUME = float(os.getenv("MIN_TRADER_VOLUME", "0"))
DAY_MIN_PNL = float(os.getenv("DAY_MIN_PNL", "0"))  # Day period: 24h PnL (lower than Month)
DAY_MIN_VOLUME = float(os.getenv("DAY_MIN_VOLUME", "0"))  # Day period: 24h volume (0 = no filter)
WEEK_MIN_PNL = float(os.getenv("WEEK_MIN_PNL", str(MIN_TRADER_PNL)))  # Week period: fallback to MIN_TRADER_PNL
WEEK_MIN_VOLUME = float(os.getenv("WEEK_MIN_VOLUME", str(MIN_TRADER_VOLUME)))
MONTH_MIN_PNL = float(os.getenv("MONTH_MIN_PNL", str(MIN_TRADER_PNL)))
MONTH_MIN_VOLUME = float(os.getenv("MONTH_MIN_VOLUME", str(MIN_TRADER_VOLUME)))
MIN_TRADER_TRADES = int(os.getenv("MIN_TRADER_TRADES", "0"))  # Min closed positions (0 = use MIN_CLOSED_POSITIONS)
MIN_TRADER_UNIQUE_MARKETS = int(os.getenv("MIN_TRADER_UNIQUE_MARKETS", "0"))  # Min distinct markets traded (0 = no filter)
MAX_TRADER_DRAWDOWN = float(os.getenv("MAX_TRADER_DRAWDOWN", "0"))  # Max peak-to-trough drawdown (0 = no filter, 0.20 = 20%)
FALLBACK_MAX_DRAWDOWN = float(os.getenv("FALLBACK_MAX_DRAWDOWN", "0.35"))  # Relaxed drawdown when not enough pass (0 = no filter)
# When max_drawdown is 0 (perfect record), require min trades to reduce wash-trading / small-sample risk. 0 = no extra requirement.
MIN_TRADES_WHEN_ZERO_DD = int(os.getenv("MIN_TRADES_WHEN_ZERO_DD", "0"))  # e.g. 20 = skip 0% DD with < 20 positions
DAY_MIN_TRADES_WHEN_ZERO_DD = int(os.getenv("DAY_MIN_TRADES_WHEN_ZERO_DD", "-1"))  # -1 = use global. Day: shorter sample.
MAX_ZERO_DD_TRADERS = int(os.getenv("MAX_ZERO_DD_TRADERS", "0"))  # Max 0% drawdown traders in final list (0=no cap)
MAX_TRADERS_SAME_CATEGORY = int(os.getenv("MAX_TRADERS_SAME_CATEGORY", "0"))  # Max per Polymarket category (0 = no cap)
# Per-category cap when using multiple leaderboard categories (0 = no cap)
MAX_TRADERS_PER_CATEGORY = int(os.getenv("MAX_TRADERS_PER_CATEGORY", "0"))
MULTI_CATEGORY_ENABLED = os.getenv("MULTI_CATEGORY_ENABLED", "false").lower() == "true"
_lead_cats = os.getenv("LEADERBOARD_CATEGORIES", "OVERALL,POLITICS,SPORTS")
LEADERBOARD_CATEGORIES = [c.strip().upper() for c in _lead_cats.split(",") if c.strip()]

# --- Win-rate filtering (trader selection — FIRST PRIORITY, always from env) ---
WIN_RATE_FILTER_ENABLED = os.getenv("WIN_RATE_FILTER_ENABLED", "true").lower() == "true"
MIN_WIN_RATE = float(os.getenv("MIN_WIN_RATE", "0.40"))
MIN_CLOSED_POSITIONS = int(os.getenv("MIN_CLOSED_POSITIONS", "3"))
# Min closed positions for WR to count (avoids trusting tiny samples e.g. 6 trades 5 wins)
MIN_TRADES_FOR_WR = int(os.getenv("MIN_TRADES_FOR_WR", "10"))
# Period-specific min trades for WR. 0/-1 = use MIN_TRADES_FOR_WR. Month/Week stricter (higher), Day relaxed (lower).
MONTH_MIN_TRADES_FOR_WR = int(os.getenv("MONTH_MIN_TRADES_FOR_WR", "0"))
WEEK_MIN_TRADES_FOR_WR = int(os.getenv("WEEK_MIN_TRADES_FOR_WR", "0"))
DAY_MIN_TRADES_FOR_WR = int(os.getenv("DAY_MIN_TRADES_FOR_WR", "0"))
# Recency: skip traders with no closed trade in last N hours (0 = no filter). BOT_REVIEW §4.2
MIN_LAST_TRADE_HOURS = int(os.getenv("MIN_LAST_TRADE_HOURS", "0"))
# Floor: never accept traders below this WR (no filling slots with wash traders)
MIN_WR_FLOOR = float(os.getenv("MIN_WR_FLOOR", "0.55"))
# Period-specific WR (0 = use MIN_WIN_RATE): Month=more data→higher, Day=less data→lower
MONTH_MIN_WR = float(os.getenv("MONTH_MIN_WR", "0"))   # 0 = use MIN_WIN_RATE
WEEK_MIN_WR = float(os.getenv("WEEK_MIN_WR", "0"))
DAY_MIN_WR = float(os.getenv("DAY_MIN_WR", "0"))
# Small portfolio: when balance < this, relax WR by RELAX amount (Day 52%→50%, etc.)
WR_SMALL_PORTFOLIO_BALANCE = float(os.getenv("WR_SMALL_PORTFOLIO_BALANCE", "0"))  # 0 = disabled
WR_SMALL_PORTFOLIO_RELAX = float(os.getenv("WR_SMALL_PORTFOLIO_RELAX", "0.02"))   # subtract 2%
# Fallback when not enough pass — never relax below MIN_WR_FLOOR
FALLBACK_MIN_WIN_RATE = float(os.getenv("FALLBACK_MIN_WIN_RATE", "0.55"))
FALLBACK_MIN_POSITIONS = int(os.getenv("FALLBACK_MIN_POSITIONS", "1"))
# Speed: WR fetch parallelism (higher = faster, watch API rate limits)
WR_FETCH_WORKERS = int(os.getenv("WR_FETCH_WORKERS", "12"))
# Cache WR/stats this long (seconds); longer = fewer refetches, faster refreshes
TRADER_STATS_CACHE_TTL = int(os.getenv("TRADER_STATS_CACHE_TTL", "3600"))
# Cap WR fetches to this many traders (0 = no cap). Lowers startup time when leaderboard is huge.
WR_FETCH_MAX_TRADERS = int(os.getenv("WR_FETCH_MAX_TRADERS", "0"))

# --- Risk management ---
COPY_RATIO = float(os.getenv("COPY_RATIO", "0.10"))
MAX_POSITION_USDC = float(os.getenv("MAX_POSITION_USDC", "50"))
MAX_POSITION_USDC_CAP = float(os.getenv("MAX_POSITION_USDC_CAP", "0"))  # if >0, hard ceiling (min of this and MAX_POSITION_USDC)
MAX_POSITION_USDC_SPORTS = float(os.getenv("MAX_POSITION_USDC_SPORTS", "0"))  # if >0, lower cap for SPORTS category only (0 = use normal)
# Scale max $ per trade with portfolio when compound/growth enabled; 0 = no scaling
SCALE_MAX_POSITION_WITH_PORTFOLIO = os.getenv("SCALE_MAX_POSITION_WITH_PORTFOLIO", "false").lower() == "true"
# SCALE_MODE=off|auto|on — when set, overrides COMPOUND_ENABLED, SCALE_MAX_POSITION_WITH_PORTFOLIO, SCALE_MAX_USDC_PER_MARKET
# auto = enable scaling when portfolio >= COMPOUND_STARTING_BALANCE * (1 + AUTO_SCALE_GROWTH_THRESHOLD)
SCALE_MODE = (os.getenv("SCALE_MODE", "") or "").strip().lower()  # off | auto | on
AUTO_SCALE_GROWTH_THRESHOLD = float(os.getenv("AUTO_SCALE_GROWTH_THRESHOLD", "0.05"))  # 0.05 = 5% growth triggers scaling
SCALE_MAX_POSITION_GROWTH_CAP = float(os.getenv("SCALE_MAX_POSITION_GROWTH_CAP", "2.0"))  # e.g. 2.0 = double max at 2x portfolio
# Startup warmup: for first N seconds use lower max per trade so we don't blast full size on first poll (0 = disabled)
STARTUP_WARMUP_SECONDS = int(os.getenv("STARTUP_WARMUP_SECONDS", "0"))
MAX_POSITION_USDC_STARTUP = float(os.getenv("MAX_POSITION_USDC_STARTUP", "0"))  # max $ per trade during warmup (e.g. 25)
# Don't copy BUYs for first N minutes after start — avoids copying stale/losing trades from initial activity poll
STARTUP_NO_COPY_MINUTES = int(os.getenv("STARTUP_NO_COPY_MINUTES", "3"))
# When true, during startup window: analyze each BUY — skip only if position is losing (current < entry); copy neutral/profit
# LIVE mode: always skips all BUYs during startup (ignores this) — avoids profit-on-loadup issues
STARTUP_SKIP_LOSING_ONLY = os.getenv("STARTUP_SKIP_LOSING_ONLY", "true").lower() == "true"
# During startup: stricter max trade age (minutes). 0 = use MAX_TRADE_AGE_MINUTES. Reduces stale copies on first poll.
STARTUP_MAX_TRADE_AGE_MINUTES = int(os.getenv("STARTUP_MAX_TRADE_AGE_MINUTES", "2"))
# During startup: skip BUYs with price below this (0 = use MIN_PRICE). Use higher value (e.g. 0.20) to avoid risky low-price trades at startup.
STARTUP_MIN_PRICE = float(os.getenv("STARTUP_MIN_PRICE", "0"))
# During startup: skip copying SELLs (avoids fake realized gains from delayed BUY+SELL in same activity poll)
STARTUP_SKIP_COPY_SELL_MINUTES = int(os.getenv("STARTUP_SKIP_COPY_SELL_MINUTES", "3"))
# LIVE: mark skipped startup BUY rows as seen — avoids a burst of copies when no-copy ends. false = retry those rows after window.
STARTUP_NO_COPY_MARK_SEEN = os.getenv("STARTUP_NO_COPY_MARK_SEEN", "true").lower() == "true"
# First main-loop poll: true = no 15s grace (poll/backup immediately). false = wait so WS can label first poll.
STARTUP_IMMEDIATE_FIRST_POLL = os.getenv("STARTUP_IMMEDIATE_FIRST_POLL", "true").lower() == "true"
# LIVE no-copy window: log one recent leader row per trader per poll when rows are already in seen_trades (otherwise "0 new" shows nothing)
STARTUP_LEADER_SNAPSHOT = os.getenv("STARTUP_LEADER_SNAPSHOT", "true").lower() == "true"
STARTUP_LEADER_SNAPSHOT_LINES = int(os.getenv("STARTUP_LEADER_SNAPSHOT_LINES", "24"))
STARTUP_LEADER_SNAPSHOT_AGE_MINUTES = int(os.getenv("STARTUP_LEADER_SNAPSHOT_AGE_MINUTES", "1440"))
MIN_TRADE_USDC = float(os.getenv("MIN_TRADE_USDC", "5"))
# When scaled copy < MIN, use full leader size (100%) instead of %, capped by MAX, if that meets MIN
USE_FULL_SIZE_WHEN_COPY_SMALL = os.getenv("USE_FULL_SIZE_WHEN_COPY_SMALL", "false").lower() == "true"
# Sum leader BUY rows in one activity poll (same trader + market + outcome) into one VWAP trade before copying
AGGREGATE_SMALL_BUYS_SAME_MARKET = os.getenv("AGGREGATE_SMALL_BUYS_SAME_MARKET", "true").lower() in ("1", "true", "yes")
# Buffer "trade too small" BUYs across polls for N minutes; merge notional until copy ≥ MIN or timeout (0 = off)
AGGREGATE_SMALL_BUYS_PENDING_MINUTES = float(os.getenv("AGGREGATE_SMALL_BUYS_PENDING_MINUTES", "0"))
# Near-resolution: only skip BUY when market closes in < this (hours) AND (copy too small OR price already high)
NEAR_RESOLUTION_HOURS = float(os.getenv("NEAR_RESOLUTION_HOURS", "2"))
# When near resolution, skip if price >= this (e.g. 0.92 = buying at 92¢+ right before close = tiny upside)
PRICE_SKIP_NEAR_RESOLUTION = float(os.getenv("PRICE_SKIP_NEAR_RESOLUTION", "0.92"))
MAX_PRICE = float(os.getenv("MAX_PRICE", "0.95"))
MIN_PRICE = float(os.getenv("MIN_PRICE", "0.05"))
# When leader $/share (band) is below threshold, multiply copy size by this (0 = off). Lottery-style legs.
LOW_PRICE_COPY_MULT = float(os.getenv("LOW_PRICE_COPY_MULT", "0") or 0)
LOW_PRICE_THRESHOLD = float(os.getenv("LOW_PRICE_THRESHOLD", "0.25") or 0)
DAILY_LOSS_LIMIT = float(os.getenv("DAILY_LOSS_LIMIT", "100"))
MAX_OPEN_POSITIONS = int(os.getenv("MAX_OPEN_POSITIONS", "20"))
MAX_OPEN_POSITIONS_CAP = int(os.getenv("MAX_OPEN_POSITIONS_CAP", "50"))  # max when scaling
SCALE_MAX_POSITIONS = os.getenv("SCALE_MAX_POSITIONS", "false").lower() == "true"
# When >0: max positions = floor((portfolio - reserve) / slot_usdc). Positions float with deployable cash.
# When 0: use scale-by-portfolio (MAX_OPEN_POSITIONS * portfolio / PORTFOLIO_SCALE_BASE).
# Reserve slot size for position count (0 = use MAX_POSITION_USDC). Set lower (e.g. 50) to allow more positions when cash remains.
RESERVE_SLOT_USDC = float(os.getenv("RESERVE_SLOT_USDC", "0"))  # 0 = use MAX_POSITION_USDC for slot size
MIN_WALLET_RESERVE_USDC = float(os.getenv("MIN_WALLET_RESERVE_USDC", "0"))
PORTFOLIO_SCALE_BASE = float(os.getenv("PORTFOLIO_SCALE_BASE", "1000"))
# Leader trade price is stale by the time we copy — LIVE uses current book + ticks, then copy price ± slippage (see place_market_order).
SLIPPAGE_TOLERANCE = float(os.getenv("SLIPPAGE_TOLERANCE", "0.05"))
# Optional: higher slippage for SELLs so exits don't get stuck (BOT_REVIEW §3.3); 0 = use SLIPPAGE_TOLERANCE
SLIPPAGE_TOLERANCE_SELL = float(os.getenv("SLIPPAGE_TOLERANCE_SELL", "0"))
# For SELL: use best bid from order book (hit the bid = fastest exit at best price); false = use price - slippage
SELL_USE_BEST_BID = os.getenv("SELL_USE_BEST_BID", "true").lower() == "true"
# LIVE limit prices (place_market_order): order book + ticks; reference ± slippage as fallback
BUY_USE_BEST_ASK = os.getenv("BUY_USE_BEST_ASK", "false").lower() == "true"
# Default 2 ticks: exact leader price alone often won't fill after the book moves.
BUY_TICKS_ABOVE_ASK = int(float(os.getenv("BUY_TICKS_ABOVE_ASK", "2") or "0"))
BUY_TICKS_ABOVE_BID = int(float(os.getenv("BUY_TICKS_ABOVE_BID", "2") or "0"))
# Try best_ask+ticks first, then best_bid+ticks, then copy price+slippage (when false, skip ask step unless BUY_USE_BEST_ASK)
BUY_TRY_MARKET_FIRST = os.getenv("BUY_TRY_MARKET_FIRST", "true").lower() == "true"
# When hitting best bid on SELL: 1 tick below bid improves fill vs stale reference (0 = exactly at bid).
SELL_TICKS_BELOW_BID = int(float(os.getenv("SELL_TICKS_BELOW_BID", "1") or "0"))
# If best_bid/mid < this, do not hit bid (use reference price − slippage). 0 = disable.
SELL_MIN_BID_VS_MID = float(os.getenv("SELL_MIN_BID_VS_MID", "0.35"))

# --- Auto-compound (reinvest profits) ---
COMPOUND_ENABLED = os.getenv("COMPOUND_ENABLED", "false").lower() == "true"
COMPOUND_STARTING_BALANCE = float(os.getenv("COMPOUND_STARTING_BALANCE", "1000"))
COMPOUND_MAX_RATIO = float(os.getenv("COMPOUND_MAX_RATIO", "0.50"))
COMPOUND_FLOOR_RATIO = float(os.getenv("COMPOUND_FLOOR_RATIO", "0.05"))
# Cap growth so bad balance (e.g. fallback 999999) never inflates copy size; growth = min(actual, this)
COMPOUND_GROWTH_CAP = float(os.getenv("COMPOUND_GROWTH_CAP", "20"))

# --- Circuit breaker (emergency stop + close all) ---
CIRCUIT_BREAKER_ENABLED = os.getenv("CIRCUIT_BREAKER_ENABLED", "true").lower() == "true"
# Max drawdown from starting balance — triggers emergency close-all
# e.g. 0.25 = if portfolio drops 25% from start, close everything
CIRCUIT_BREAKER_MAX_DRAWDOWN = float(os.getenv("CIRCUIT_BREAKER_MAX_DRAWDOWN", "0.25"))
# Max drawdown from peak portfolio value (high-water mark)
# e.g. 0.20 = if portfolio drops 20% from its highest point, close everything
CIRCUIT_BREAKER_PEAK_DRAWDOWN = float(os.getenv("CIRCUIT_BREAKER_PEAK_DRAWDOWN", "0.20"))
# Max consecutive losing trades before pause (0 = disabled) — DEPRECATED: prefer LOSING_STREAK_PCT
CIRCUIT_BREAKER_MAX_LOSING_STREAK = int(os.getenv("CIRCUIT_BREAKER_MAX_LOSING_STREAK", "0"))
# Trip when cumulative $ lost in losing streak >= this % of portfolio (scales with size)
# e.g. 0.05 = trip when streak losses >= 5% of portfolio. 6 losses of $3 each = $18; on $1000 = 1.8% → no trip
CIRCUIT_BREAKER_LOSING_STREAK_PCT = float(os.getenv("CIRCUIT_BREAKER_LOSING_STREAK_PCT", "0.20"))
# true = sell all on trigger; false = keep positions, kick bad traders, pause N sec, then auto-resume
CIRCUIT_BREAKER_CLOSE_POSITIONS = os.getenv("CIRCUIT_BREAKER_CLOSE_POSITIONS", "false").lower() == "true"
# Kick traders who caused the losing streak (only when CLOSE_POSITIONS=false)
CIRCUIT_BREAKER_KICK_TRADERS = os.getenv("CIRCUIT_BREAKER_KICK_TRADERS", "true").lower() == "true"
# Pause new trades for N seconds after trigger; then auto-resume, refresh leaderboard (0 = manual reset)
CIRCUIT_BREAKER_PAUSE_SECONDS = int(os.getenv("CIRCUIT_BREAKER_PAUSE_SECONDS", "1800"))
# How often to run circuit breaker check in main loop (seconds). 300 = every 5 min; 30 = every 30s (noisier logs)
CIRCUIT_BREAKER_CHECK_INTERVAL_SECONDS = int(os.getenv("CIRCUIT_BREAKER_CHECK_INTERVAL_SECONDS", "300"))

# --- Position sync on startup ---
POSITION_SYNC_ENABLED = os.getenv("POSITION_SYNC_ENABLED", "true").lower() == "true"
# Periodic sync during live runs (0 = startup only) — corrects drift from partial fills
POSITION_SYNC_INTERVAL_MINUTES = int(os.getenv("POSITION_SYNC_INTERVAL_MINUTES", "15"))

# --- Paper trading auto-reset on startup ---
# Wipes all data (positions, trades, logs, errors) every restart in paper mode
# Default ON so you get a clean slate each run. Set to false to keep history.
PAPER_RESET_ON_START = os.getenv("PAPER_RESET_ON_START", "true").lower() == "true"
PAPER_RESET_WIPE_LOGS = os.getenv("PAPER_RESET_WIPE_LOGS", "false").lower() == "true"  # false = keep logs for dashboard

# --- Auto-kick bad traders ---
# Remove a trader if they have too many consecutive losing trades for us
TRADER_KICK_ENABLED = os.getenv("TRADER_KICK_ENABLED", "true").lower() == "true"
TRADER_KICK_LOSING_STREAK = int(os.getenv("TRADER_KICK_LOSING_STREAK", "4"))  # consecutive losses to kick (tune: not too early/noise, not too late)
TRADER_KICK_MIN_TRADES = int(os.getenv("TRADER_KICK_MIN_TRADES", "4"))  # min trades before judging streak
TRADER_KICK_DRAWDOWN_USD = float(os.getenv("TRADER_KICK_DRAWDOWN_USD", "0"))  # kick when our PnL from trader <= -$X (0=disabled)
TRADER_KICK_FAST_STREAK = int(os.getenv("TRADER_KICK_FAST_STREAK", "6"))  # kick on this many consecutive losses even if MIN_TRADES not met (0=disabled)
# Kick if too much of their recent activity is crypto up/down (same keywords as BLOCK_CRYPTO_UP_DOWN)
KICK_CRYPTO_HEAVY_ENABLED = os.getenv("KICK_CRYPTO_HEAVY_ENABLED", "true").lower() == "true"
KICK_CRYPTO_HEAVY_PCT = float(os.getenv("KICK_CRYPTO_HEAVY_PCT", "0.40"))  # kick if this fraction of recent trades are crypto (0.40 = quicker kick)
KICK_CRYPTO_HEAVY_LOOKBACK = int(os.getenv("KICK_CRYPTO_HEAVY_LOOKBACK", "15"))  # last N trades to check (smaller = decide sooner)
# Quick kick when that's all they do: if at least this many trades and this much is crypto, kick without waiting for full lookback
KICK_CRYPTO_QUICK_MIN = int(os.getenv("KICK_CRYPTO_QUICK_MIN", "5"))  # min trades to use quick rule
KICK_CRYPTO_QUICK_PCT = float(os.getenv("KICK_CRYPTO_QUICK_PCT", "0.80"))  # if >= this % crypto over quick_min trades, kick
# Kick stale traders (haven't traded much recently — waste of slot)
KICK_STALE_TRADER_ENABLED = os.getenv("KICK_STALE_TRADER_ENABLED", "true").lower() == "true"
KICK_STALE_TRADER_HOURS = int(os.getenv("KICK_STALE_TRADER_HOURS", "24"))
KICK_STALE_MIN_TRADES = int(os.getenv("KICK_STALE_MIN_TRADES", "2"))  # if fewer than this in last N hours, kick

# --- Ensemble / voting (copy more when multiple traders agree) ---
ENSEMBLE_VOTING_ENABLED = os.getenv("ENSEMBLE_VOTING_ENABLED", "true").lower() == "true"
ENSEMBLE_BOOST_MIN = int(os.getenv("ENSEMBLE_BOOST_MIN", "2"))  # Min traders with same position to boost
ENSEMBLE_BOOST_MULT = float(os.getenv("ENSEMBLE_BOOST_MULT", "1.15"))  # Copy size mult when consensus (e.g. 1.15 = +15%)
ENSEMBLE_BOOST_CAP_MULT = float(os.getenv("ENSEMBLE_BOOST_CAP_MULT", "1.50"))  # Max total boost (1.5 = never more than 1.5x)
ENSEMBLE_REDUCE_SINGLE = float(os.getenv("ENSEMBLE_REDUCE_SINGLE", "0.75"))  # Copy size mult when only 1 trader (e.g. 0.75 = -25%)

# --- Copy-size boost by leader win rate (higher WR = bigger copy) ---
COPY_SIZE_WR_BOOST_ENABLED = os.getenv("COPY_SIZE_WR_BOOST_ENABLED", "true").lower() == "true"
COPY_SIZE_WR_BOOST_THRESHOLD = float(os.getenv("COPY_SIZE_WR_BOOST_THRESHOLD", "0.65"))  # Min WR to get boost
COPY_SIZE_WR_BOOST_MULT = float(os.getenv("COPY_SIZE_WR_BOOST_MULT", "1.10"))  # +10% when WR >= threshold

# --- Trader blacklist (never copy these wallets) ---
_tbl = os.getenv("TRADER_BLACKLIST", "").strip()
TRADER_BLACKLIST = {w.strip().lower() for w in _tbl.split(",") if w.strip()} if _tbl else set()

# --- Banned traders (auto-added when kicked: bad streak, crypto-heavy, stale) — loaded on startup ---
BAN_KICKED_TRADERS_ENABLED = os.getenv("BAN_KICKED_TRADERS_ENABLED", "true").lower() == "true"
# Only count resolved/copy/take-profit toward kick streak (not stop-loss, trailing, near-resolution). Avoids banning traders for bot risk exits.
TRADER_KICK_COUNT_RESOLUTION_ONLY = os.getenv("TRADER_KICK_COUNT_RESOLUTION_ONLY", "true").lower() == "true"
# One-time: clear banned list on this startup so previously banned traders can be re-selected (e.g. after new kick rules). Set false after first run.
BAN_RESET_ON_START = os.getenv("BAN_RESET_ON_START", "false").lower() == "true"

# --- Correlation-aware diversification (prefer uncorrelated traders) ---
CORRELATION_AWARE_ENABLED = os.getenv("CORRELATION_AWARE_ENABLED", "false").lower() == "true"
CORRELATION_MAX_OVERLAP = float(os.getenv("CORRELATION_MAX_OVERLAP", "0.70"))  # Max overlap to add trader (0.7 = 70% same markets)

# --- Sharpe-style ranking (PnL / (drawdown + ε) tie-breaker) ---
SHARPE_STYLE_RANKING_ENABLED = os.getenv("SHARPE_STYLE_RANKING_ENABLED", "true").lower() == "true"

# --- Consistent traders (avoid high-volume wash traders) ---
SORT_WR_FIRST = os.getenv("SORT_WR_FIRST", "true").lower() == "true"  # Sort by WR first, then PnL
VOLUME_CAP_LOW_WR_ENABLED = os.getenv("VOLUME_CAP_LOW_WR_ENABLED", "true").lower() == "true"
VOLUME_CAP_VOLUME_THRESHOLD = float(os.getenv("VOLUME_CAP_VOLUME_THRESHOLD", "10000"))  # Vol above this needs min WR
VOLUME_CAP_MIN_WR = float(os.getenv("VOLUME_CAP_MIN_WR", "0.55"))  # Min WR when vol above threshold
MIN_PNL_VOLUME_RATIO = float(os.getenv("MIN_PNL_VOLUME_RATIO", "0"))  # Min PnL/vol (0.05 = 5%). 0 = no filter.
# Period-specific PnL/vol. -1 = use global. Month/Week stricter (higher), Day relaxed (lower).
MONTH_MIN_PNL_VOLUME_RATIO = float(os.getenv("MONTH_MIN_PNL_VOLUME_RATIO", "-1"))
WEEK_MIN_PNL_VOLUME_RATIO = float(os.getenv("WEEK_MIN_PNL_VOLUME_RATIO", "-1"))
DAY_MIN_PNL_VOLUME_RATIO = float(os.getenv("DAY_MIN_PNL_VOLUME_RATIO", "-1"))
# Exclude traders with super high PnL + high WR (whales/outliers, not replicable)
EXCLUDE_EXTREME_PNL_ENABLED = os.getenv("EXCLUDE_EXTREME_PNL_ENABLED", "true").lower() == "true"
EXCLUDE_EXTREME_PNL_THRESHOLD = float(os.getenv("EXCLUDE_EXTREME_PNL_THRESHOLD", "500000"))  # Skip if PnL >= this
EXCLUDE_EXTREME_PNL_MIN_WR = float(os.getenv("EXCLUDE_EXTREME_PNL_MIN_WR", "0.90"))  # AND WR >= this (0.90 = 90%)
EXCLUDE_NEGATIVE_PNL = os.getenv("EXCLUDE_NEGATIVE_PNL", "true").lower() == "true"  # skip traders with period PnL < 0
TRADES_STATS_ENABLED = os.getenv("TRADES_STATS_ENABLED", "false").lower() == "true"
TRADES_FETCH_LIMIT = int(os.getenv("TRADES_FETCH_LIMIT", "500"))
TRADER_MAX_SIZE_VARIANCE = float(os.getenv("TRADER_MAX_SIZE_VARIANCE", "0"))  # 0=no filter; e.g. 2.0=skip if CV>2
TRADER_MIN_TRADES_FOR_SIZE_FILTER = int(os.getenv("TRADER_MIN_TRADES_FOR_SIZE_FILTER", "5"))  # require min trades to pass size-variance filter (0=no min)
# Period-specific. -1 = use global. Month/Week stricter (higher), Day relaxed (lower).
MONTH_MIN_TRADES_FOR_SIZE_FILTER = int(os.getenv("MONTH_MIN_TRADES_FOR_SIZE_FILTER", "-1"))
WEEK_MIN_TRADES_FOR_SIZE_FILTER = int(os.getenv("WEEK_MIN_TRADES_FOR_SIZE_FILTER", "-1"))
DAY_MIN_TRADES_FOR_SIZE_FILTER = int(os.getenv("DAY_MIN_TRADES_FOR_SIZE_FILTER", "-1"))
MIN_RECENT_WR = float(os.getenv("MIN_RECENT_WR", "0"))  # 0=no filter; min WR over last N closed positions
RECENT_N = int(os.getenv("RECENT_N", "10"))  # Number of most recent closed positions for recent WR
MAX_CONCENTRATION_RATIO = float(os.getenv("MAX_CONCENTRATION_RATIO", "0"))  # 0=no filter; e.g. 0.7=skip if >70% PnL in one market

# --- Hot-hand dampening (down-rank #1 performers) ---
HOT_HAND_DAMPENING_ENABLED = os.getenv("HOT_HAND_DAMPENING_ENABLED", "false").lower() == "true"
HOT_HAND_RANK_PENALTY = os.getenv("HOT_HAND_RANK_PENALTY", "1")  # Comma-separated ranks to penalize (e.g. "1" or "1,2")
_hot_hand_ranks = set()
for s in HOT_HAND_RANK_PENALTY.replace(",", " ").split():
    try:
        _hot_hand_ranks.add(int(s.strip()))
    except ValueError:
        pass
HOT_HAND_PENALTY_RANKS = _hot_hand_ranks if _hot_hand_ranks else {1}

# --- Whale-size weighting ---
WHALE_WEIGHTING_ENABLED = os.getenv("WHALE_WEIGHTING_ENABLED", "true").lower() == "true"
WHALE_WEIGHT_MULTIPLIER = float(os.getenv("WHALE_WEIGHT_MULTIPLIER", "2.0"))
DAY_TRADER_WEIGHT = float(os.getenv("DAY_TRADER_WEIGHT", "1.0"))  # Day traders = riskier (0.5 = half copy)

# --- Robust weight adjustments (avoid high weight + low WR) ---
WEIGHT_WIN_RATE_ADJUSTED = os.getenv("WEIGHT_WIN_RATE_ADJUSTED", "true").lower() == "true"
WEIGHT_OUR_PERFORMANCE_ENABLED = os.getenv("WEIGHT_OUR_PERFORMANCE_ENABLED", "true").lower() == "true"
WEIGHT_OUR_PERFORMANCE_MIN_TRADES = int(os.getenv("WEIGHT_OUR_PERFORMANCE_MIN_TRADES", "3"))
WEIGHT_OUR_PERFORMANCE_THRESHOLD = float(os.getenv("WEIGHT_OUR_PERFORMANCE_THRESHOLD", "50"))
WEIGHT_OUR_PERFORMANCE_BOOST = float(os.getenv("WEIGHT_OUR_PERFORMANCE_BOOST", "1.15"))
WEIGHT_OUR_PERFORMANCE_REDUCE = float(os.getenv("WEIGHT_OUR_PERFORMANCE_REDUCE", "0.85"))
WEIGHT_VARIANCE_PENALTY_ENABLED = os.getenv("WEIGHT_VARIANCE_PENALTY_ENABLED", "true").lower() == "true"
WEIGHT_VARIANCE_PENALTY_STD_THRESHOLD = float(os.getenv("WEIGHT_VARIANCE_PENALTY_STD_THRESHOLD", "100"))  # PnL std above this gets penalty
WEIGHT_VARIANCE_PENALTY_MULT = float(os.getenv("WEIGHT_VARIANCE_PENALTY_MULT", "0.90"))  # Weight × this when high variance

# --- Take-profit / Stop-loss ---
TP_SL_ENABLED = os.getenv("TP_SL_ENABLED", "true").lower() == "true"
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "0.15"))     # +15% profit → sell (aligns with env.txt default)
STOP_LOSS_ENABLED = os.getenv("STOP_LOSS_ENABLED", "true").lower() == "true"  # false = only exit losers via copy-SELL
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "0.15"))         # -15% loss → sell (aligns with env.txt)
TRAILING_STOP_ENABLED = os.getenv("TRAILING_STOP_ENABLED", "true").lower() == "true"  # default ON — aligns with env.txt
TRAILING_STOP_PCT = float(os.getenv("TRAILING_STOP_PCT", "0.15"))  # 15% from peak
# Sports: wider SL/trailing (0 = use normal). Polymarket 3s delay → more volatility on exits
STOP_LOSS_PCT_SPORTS = float(os.getenv("STOP_LOSS_PCT_SPORTS", "0"))
TRAILING_STOP_PCT_SPORTS = float(os.getenv("TRAILING_STOP_PCT_SPORTS", "0"))
TAKE_PROFIT_PCT_SPORTS = float(os.getenv("TAKE_PROFIT_PCT_SPORTS", "0"))  # 0 = use TAKE_PROFIT_PCT for sports


def _is_sports_by_title(title: str) -> bool:
    """Fallback: detect sports from title when API fails (e.g. Spurs vs. Raptors, UFC, soccer, etc.)."""
    if not title or not isinstance(title, str):
        return False
    t = title.upper()
    return (
        " VS." in t or " VS " in t or "SPREAD:" in t or " SPREAD " in t or
        "NBA" in t or "NFL" in t or "NHL" in t or "MLB" in t or "NCAA" in t or
        "UFC" in t or "MMA" in t or "FIGHT NIGHT" in t or "BOXING" in t or
        "PREMIER LEAGUE" in t or "LA LIGA" in t or "SERIE A" in t or
        "BUNDESLIGA" in t or "CHAMPIONS LEAGUE" in t or "WORLD CUP" in t or
        "ATP" in t or "WTA" in t or "TENNIS" in t or
        "O/U " in t or "OVER/UNDER" in t or "GAME HANDICAP" in t
    )
TP_SL_CHECK_INTERVAL = int(os.getenv("TP_SL_CHECK_INTERVAL", "60"))  # Seconds between checks; lower (e.g. 15–30) for sports/volatile markets
TP_SL_CHECK_AFTER_ACTIVITY = os.getenv("TP_SL_CHECK_AFTER_ACTIVITY", "true").lower() == "true"  # Run TP/SL check right after processing trades (catches SL faster)
TP_SL_STARTUP_DELAY_SECONDS = int(os.getenv("TP_SL_STARTUP_DELAY_SECONDS", "0"))  # No near-res/TP/SL for first Ns after start
# LIVE: before TP/SL, fetch open positions and drop paper rows not on chain (by token_id or key). Stops SL on already-sold.
TP_SL_RECONCILE_WITH_CHAIN = os.getenv("TP_SL_RECONCILE_WITH_CHAIN", "true").lower() == "true"
# When CLOB /midpoint is 0, we fall back to book then stale cache. Reject stale if vs entry implies absurd move (phantom -99% SL).
TP_SL_STALE_MIN_ENTRY_RATIO = float(os.getenv("TP_SL_STALE_MIN_ENTRY_RATIO", "0.12"))
TP_SL_STALE_MAX_ENTRY_RATIO = float(os.getenv("TP_SL_STALE_MAX_ENTRY_RATIO", "12.0"))
NEAR_RESOLUTION_EXIT_ENABLED = os.getenv("NEAR_RESOLUTION_EXIT_ENABLED", "true").lower() == "true"
NEAR_RESOLUTION_WIN_THRESHOLD = float(os.getenv("NEAR_RESOLUTION_WIN_THRESHOLD", "0.96"))   # Exit win when price >= this (0.96 captures most of move without spread cost)
NEAR_RESOLUTION_LOSS_THRESHOLD = float(os.getenv("NEAR_RESOLUTION_LOSS_THRESHOLD", "0.05"))  # Exit loss when price <= this (0.05 exits losers earlier, cuts losses)
NEAR_RESOLUTION_MIN_EXIT_USD = float(os.getenv("NEAR_RESOLUTION_MIN_EXIT_USD", "0"))  # Skip exit if position value < this


def _activity_row_price(row: dict) -> float:
    """VWAP / effective $/share for a Polymarket /activity row (copy sizing, PnL).

    Prefer usdcSize/size when both present — matches notional. Raw `price` can be 0,
    missing, or a tiny float that formats as 0.00 with :.2f while usdcSize/size is authoritative.
    For MIN_PRICE/MAX_PRICE gates use `_price_for_min_max_band` (API price first, not this VWAP).
    """
    try:
        s = float(row.get("size") or 0)
        u = float(row.get("usdcSize") or 0)
    except (TypeError, ValueError):
        s, u = 0.0, 0.0
    if s > 0 and u > 0:
        implied = u / s
        if implied > 0:
            return max(0.0, min(1.0, implied))
    try:
        p = float(row.get("price") or 0)
    except (TypeError, ValueError):
        p = 0.0
    return max(0.0, min(1.0, p)) if p > 0 else 0.0


def _price_for_min_max_band(row: dict) -> float:
    """MIN_PRICE / MAX_PRICE: use API ``price`` when present (0,1]; else VWAP from usdcSize/size.

    Polymarket rows often include both; VWAP can differ from the quoted trade price — env bands apply
    to the **reported** share price, not the averaged fill.
    """
    try:
        raw = float(row.get("price") or 0)
        if 0 < raw <= 1.0:
            return max(0.0, min(1.0, raw))
    except (TypeError, ValueError):
        pass
    try:
        s = float(row.get("size") or 0)
        u = float(row.get("usdcSize") or 0)
    except (TypeError, ValueError):
        s, u = 0.0, 0.0
    if s > 0 and u > 0:
        implied = u / s
        if implied > 0:
            return max(0.0, min(1.0, implied))
    try:
        p = float(row.get("price") or 0)
    except (TypeError, ValueError):
        p = 0.0
    return max(0.0, min(1.0, p)) if p > 0 else 0.0


def _fmt_price_for_log(p: float) -> str:
    """Avoid misleading '0.00' for sub-cent outcome prices in SKIP/risk logs."""
    if p <= 0:
        return "0"
    if p < 0.01:
        return f"{p:.4f}"
    return f"{p:.2f}"


def _leader_fill_log_suffix(act: dict) -> str:
    """Suffix for leader SKIP/COPY lines: USDC notional and shares, then VWAP $/share (not the leading $ — that is total cost)."""
    try:
        s = float(act.get("size") or 0)
        u = float(act.get("usdcSize") or 0)
    except (TypeError, ValueError):
        s, u = 0.0, 0.0
    try:
        raw = float(act.get("price") or 0)
    except (TypeError, ValueError):
        raw = 0.0
    if s > 0 and u > 0:
        vwap = u / s
        # Explicit labels: first $ is total USDC spent; arrow value is price per 1 share (0–1 scale on Polymarket).
        out = f"| notional ${u:.2f} / {s:.2f} sh → $/share {_fmt_price_for_log(vwap)}"
        if raw > 0:
            out += f" (api $/share {_fmt_price_for_log(raw)})"
        return out
    if raw > 0:
        return f"| api $/share {_fmt_price_for_log(raw)} only (no usdc/size)"
    if s > 0:
        return f"| {s:.2f} sh (no usdc in row)"
    return ""


def _leader_trade_usdc_for_notional(act: dict) -> float:
    """Leader USDC spent on the activity row: prefer usdcSize, else size × effective (VWAP) price."""
    try:
        u = float(act.get("usdcSize") or 0)
        if u > 0:
            return u
    except (TypeError, ValueError):
        pass
    try:
        p = float(act.get("price") or 0)
        s = float(act.get("size") or 0)
        if p > 0 and s > 0:
            return p * s
    except (TypeError, ValueError):
        pass
    return 0.0


def _leader_row_usdc_size(t: dict) -> tuple[float, float]:
    """Return (leader_usdc, size_shares) for one activity row."""
    ls = float(t.get("size") or 0)
    lp = _activity_row_price(t)
    if ls > 0 and lp > 0:
        return ls * lp, ls
    u = float(t.get("usdcSize") or 0)
    if u > 0 and lp > 0:
        return u, u / lp
    if u > 0 and ls > 0:
        return u, ls
    return 0.0, 0.0


def merge_batch_buy_rows(rows: list) -> Optional[dict]:
    """Merge multiple BUY activity rows (same batch) into one VWAP synthetic trade."""
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    total_usdc = 0.0
    total_size = 0.0
    for r in rows:
        u, sz = _leader_row_usdc_size(r)
        total_usdc += u
        total_size += sz
    merged = dict(rows[0])
    if total_usdc <= 0:
        return merged
    if total_size > 0:
        vwap = total_usdc / total_size
    else:
        vwap = _activity_row_price(rows[0])
    merged["size"] = round(total_size, 6)
    merged["price"] = vwap
    merged["usdcSize"] = total_usdc
    merged["_batch_fill_count"] = len(rows)
    merged["_batch_leader_usdc"] = total_usdc
    bp = _price_for_min_max_band(merged)
    if bp > 0:
        merged["_band_price"] = bp
    return merged


def merge_two_buy_trades(a: dict, b: dict) -> dict:
    """Combine two BUY trades for pending cross-poll buffer (VWAP notional)."""
    u1 = float(a.get("usdcSize") or a.get("_batch_leader_usdc") or 0)
    if u1 <= 0:
        u1 = _leader_row_usdc_size(a)[0]
    u2 = float(b.get("usdcSize") or b.get("_batch_leader_usdc") or 0)
    if u2 <= 0:
        u2 = _leader_row_usdc_size(b)[0]
    s1 = float(a.get("size") or 0)
    s2 = float(b.get("size") or 0)
    if s1 <= 0 and u1 > 0 and float(a.get("price") or 0) > 0:
        s1 = u1 / float(a.get("price") or 1)
    if s2 <= 0 and u2 > 0 and float(b.get("price") or 0) > 0:
        s2 = u2 / float(b.get("price") or 1)
    total_u = u1 + u2
    total_s = s1 + s2
    out = dict(a)
    if total_u <= 0:
        return out
    if total_s > 0:
        out["price"] = total_u / total_s
        out["size"] = round(total_s, 6)
    else:
        out["price"] = float(a.get("price") or b.get("price") or 0)
    out["usdcSize"] = total_u
    out["_batch_leader_usdc"] = total_u
    out["_batch_fill_count"] = int(a.get("_batch_fill_count", 1)) + int(b.get("_batch_fill_count", 1))
    bp = _price_for_min_max_band(out)
    if bp > 0:
        out["_band_price"] = bp
    return out


# --- Profit withdrawal (move % of cash to Dan/Tammy wallets on timer) ---
PROFIT_WITHDRAWAL_ENABLED = os.getenv("PROFIT_WITHDRAWAL_ENABLED", "false").lower() == "true"
PROFIT_WITHDRAWAL_PCT = float(os.getenv("PROFIT_WITHDRAWAL_PCT", "0.10"))  # e.g. 0.10 = 10% of cash total
PROFIT_WITHDRAWAL_PERIOD = (os.getenv("PROFIT_WITHDRAWAL_PERIOD", "week") or "week").strip().lower()
PROFIT_WITHDRAWAL_MIN_USDC = float(os.getenv("PROFIT_WITHDRAWAL_MIN_USDC", "10"))  # skip if amount < this
# Dan/Tammy wallets: Polygon addresses (0x...). Percentages split the withdrawal (DAN_WALLET_PCT + TAMMY_WALLET_PCT = 100).
DAN_WALLET = (os.getenv("DAN_WALLET", "") or "").strip()
TAMMY_WALLET = (os.getenv("TAMMY_WALLET", "") or "").strip()
DAN_WALLET_PCT = float(os.getenv("DAN_WALLET_PCT", "50"))   # % of withdrawal to Dan
TAMMY_WALLET_PCT = float(os.getenv("TAMMY_WALLET_PCT", "50"))  # % of withdrawal to Tammy
# Period seconds: day=86400, week=604800, month=2592000
PROFIT_WITHDRAWAL_PERIOD_SECONDS = {
    "day": 86400,
    "week": 604800,
    "month": 2592000,
}.get(PROFIT_WITHDRAWAL_PERIOD, 604800)

# --- Category filter ---
CATEGORY_FILTER_ENABLED = os.getenv("CATEGORY_FILTER_ENABLED", "false").lower() == "true"
ALLOWED_CATEGORIES = [c.strip().upper() for c in os.getenv("ALLOWED_CATEGORIES", "").split(",") if c.strip()]

# --- Blocked market keywords ---
# Skip markets whose title contains any of these keywords (case-insensitive)
# Targets short-term binary lottery markets that are bad for copy trading
_default_blocked = "Up or Down,Minute,1-Minute,5-Minute,15-Minute,Hourly Price"
BLOCKED_MARKET_KEYWORDS = [k.strip().lower() for k in
                           os.getenv("BLOCKED_MARKET_KEYWORDS", _default_blocked).split(",")
                           if k.strip()]

# --- Block crypto (traders/markets) ---
EXCLUDE_CRYPTO_TRADERS = os.getenv("EXCLUDE_CRYPTO_TRADERS", "false").lower() == "true"
BLOCK_CRYPTO_UP_DOWN = os.getenv("BLOCK_CRYPTO_UP_DOWN", "true").lower() == "true"
# --- Block sports markets (Polymarket 3s order delay makes copy trading disadvantaged) ---
EXCLUDE_SPORTS_MARKETS = os.getenv("EXCLUDE_SPORTS_MARKETS", "true").lower() == "true"
_crypto_kw = os.getenv("CRYPTO_UP_DOWN_KEYWORDS", "bitcoin,ethereum,solana,crypto,btc,eth,sol,xrp,xpr")
CRYPTO_UP_DOWN_KEYWORDS = [k.strip().lower() for k in _crypto_kw.split(",") if k.strip()]
# Block any market with crypto keywords in title (e.g. "Ethereum above $1900"); true = block all crypto markets
BLOCK_CRYPTO_KEYWORD_MARKETS = os.getenv("BLOCK_CRYPTO_KEYWORD_MARKETS", "true").lower() == "true"
# Kick leaders who keep hitting BLOCKED_MARKET_KEYWORDS (same pattern as crypto up/down blocks)
KICK_BLOCKED_KEYWORD_ENABLED = os.getenv("KICK_BLOCKED_KEYWORD_ENABLED", "true").lower() == "true"
# After this many blocked-keyword skips in 1h, kick (env.minimal uses KICK_BLOCKED_KEYWORD_QUICK_MIN)
_kblk = os.getenv("KICK_BLOCKED_KEYWORD_QUICK_MIN") or os.getenv("KICK_BLOCKED_KEYWORD_MIN", "5")
KICK_BLOCKED_KEYWORD_MIN = int(_kblk)

# --- Per-market cooldown ---
MARKET_COOLDOWN_ENABLED = os.getenv("MARKET_COOLDOWN_ENABLED", "true").lower() == "true"
MARKET_COOLDOWN_SECONDS = int(os.getenv("MARKET_COOLDOWN_SECONDS", "300"))
# Min seconds between copy-BUYs for the same (leader wallet, condition_id). 0=off. Stops mirroring the same leader
# adding to the same market every few minutes when MARKET_COOLDOWN_SECONDS is low (e.g. 120) for multi-trader overlap.
LEADER_BUY_COOLDOWN_SAME_MARKET_SEC = int(os.getenv("LEADER_BUY_COOLDOWN_SAME_MARKET_SEC", "0"))
# false = ignore leader SELL rows; exit only via TP/SL/trailing/stale/low-liquidity/near-resolution (BOT_REVIEW §3.3)
COPY_LEADER_SELL = os.getenv("COPY_LEADER_SELL", "false").lower() == "true"
MAX_USDC_PER_MARKET = float(os.getenv("MAX_USDC_PER_MARKET", "100"))
MAX_USDC_PER_MARKET_SPORTS = float(os.getenv("MAX_USDC_PER_MARKET_SPORTS", "0"))  # 0=use normal; when >0, lower cap for SPORTS to limit piling
SCALE_MAX_USDC_PER_MARKET = os.getenv("SCALE_MAX_USDC_PER_MARKET", "false").lower() == "true"
SCALE_MAX_USDC_PER_MARKET_GROWTH_CAP = float(os.getenv("SCALE_MAX_USDC_PER_MARKET_GROWTH_CAP", "2.0"))
# Max % of portfolio in a single trade (0 = disabled). Prevents 99%-of-portfolio trades.
MAX_TRADE_PCT_OF_PORTFOLIO = float(os.getenv("MAX_TRADE_PCT_OF_PORTFOLIO", "0"))
# Per-trader daily cap so one bad trader doesn't dominate (BOT_REVIEW §3.1); 0 = no cap
MAX_USDC_PER_TRADER_PER_DAY = float(os.getenv("MAX_USDC_PER_TRADER_PER_DAY", "0"))
# When True: shrink copy notional to remaining daily room (if room >= MIN_TRADE_USDC) instead of skipping
DAILY_CAP_CLIP_ENABLED = os.getenv("DAILY_CAP_CLIP_ENABLED", "true").lower() == "true"
# Liquidity & activity: skip BUY when pool is too small (less likely to get stuck)
MIN_BOOK_DEPTH_USDC = float(os.getenv("MIN_BOOK_DEPTH_USDC", "0"))  # Skip if ask-side depth < this (0=disabled)
MAX_SPREAD_PCT = float(os.getenv("MAX_SPREAD_PCT", "0"))  # Skip if (best_ask-best_bid)/mid > this, e.g. 0.08=8% (0=disabled)
MIN_MARKET_VOLUME_24H_USDC = float(os.getenv("MIN_MARKET_VOLUME_24H_USDC", "0"))  # Skip if market 24h vol < this (0=disabled)
# Exit open positions when market liquidity drops below threshold (avoid getting stuck)
EXIT_LOW_LIQUIDITY_ENABLED = os.getenv("EXIT_LOW_LIQUIDITY_ENABLED", "false").lower() == "true"
EXIT_LOW_LIQUIDITY_VOLUME_24H = float(os.getenv("EXIT_LOW_LIQUIDITY_VOLUME_24H", "500"))  # Exit if 24h vol < this (0=disabled)

# --- Balance monitoring ---
BALANCE_MONITOR_ENABLED = os.getenv("BALANCE_MONITOR_ENABLED", "true").lower() == "true"
MIN_BALANCE_USDC = float(os.getenv("MIN_BALANCE_USDC", "10"))
BALANCE_CHECK_INTERVAL = int(os.getenv("BALANCE_CHECK_INTERVAL", "300"))
# In LIVE, pause new BUYs if balance hasn't been read successfully in N minutes (BOT_REVIEW §2.2); 0 = disabled
BALANCE_STALE_PAUSE_MINUTES = int(os.getenv("BALANCE_STALE_PAUSE_MINUTES", "0"))
# If last successful balance read was within this many minutes, do not pause (RPC blip; we still have a fresh cache)
BALANCE_STALE_CACHE_GRACE_MINUTES = int(os.getenv("BALANCE_STALE_CACHE_GRACE_MINUTES", "45"))
# When true: if Polygon RPC USDC read fails, try Polymarket CLOB get_balance_allowance (COLLATERAL / USDC)
BALANCE_USE_SDK_FALLBACK = os.getenv("BALANCE_USE_SDK_FALLBACK", "true").lower() in ("1", "true", "yes")
# On each balance check: log open positions + cost; LIVE optional Data API count vs paper (drift warning)
BALANCE_WELLNESS_LOG = os.getenv("BALANCE_WELLNESS_LOG", "true").lower() == "true"
BALANCE_WELLNESS_CHAIN_COMPARE = os.getenv("BALANCE_WELLNESS_CHAIN_COMPARE", "true").lower() == "true"
# Polygon RPC: use POLYGON_RPC_URL if set, else try fallback chain (1rpc, publicnode, drpc, etc.)
POLYGON_RPC_URL = os.getenv("POLYGON_RPC_URL", "").strip()
POLYGON_RPC_FALLBACKS = [
    "https://1rpc.io/matic",
    "https://polygon-bor.publicnode.com",
    "https://polygon.drpc.org",
    "https://polygon-public.nodies.app",
    "https://polygon.api.onfinality.io/public",
    "https://polygon-rpc.com",
]
# LIVE SELL retry: retry once after N seconds on failure (BOT_REVIEW §2.2); 0 = no retry
LIVE_SELL_RETRY_DELAY_SEC = int(os.getenv("LIVE_SELL_RETRY_DELAY_SEC", "0"))

# --- WebSocket ---
WEBSOCKET_ENABLED = os.getenv("WEBSOCKET_ENABLED", "false").lower() == "true"
# When WS enabled, main-loop poll runs at this interval (fallback only); WS triggers immediate poll on last_trade_price
POLL_FALLBACK_INTERVAL_SECONDS = int(os.getenv("POLL_FALLBACK_INTERVAL_SECONDS", "60"))
# Main loop cycles between periodic WS subscription refreshes (positions + leader assets). 0 = skip periodic refresh
# (still refreshes after processing new_trades). Lower = faster subscription catch-up when WS misses new markets.
WS_SUBSCRIPTION_REFRESH_CYCLE = max(0, int(os.getenv("WS_SUBSCRIPTION_REFRESH_CYCLE", "10")))

# --- Notifications ---
TELEGRAM_ENABLED = os.getenv("TELEGRAM_ENABLED", "false").lower() == "true"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

DISCORD_ENABLED = os.getenv("DISCORD_ENABLED", "false").lower() == "true"
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

# How often to send portfolio status to Telegram (in minutes, 0 = only in logs)
TELEGRAM_STATUS_INTERVAL_MINUTES = int(os.getenv("TELEGRAM_STATUS_INTERVAL_MINUTES", "60"))

# --- Email daily digest ---
EMAIL_ENABLED = os.getenv("EMAIL_ENABLED", "false").lower() == "true"
EMAIL_TO = os.getenv("EMAIL_TO", "")
EMAIL_FROM = os.getenv("EMAIL_FROM", "")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USE_SSL = os.getenv("SMTP_USE_SSL", "false").lower() == "true"  # true for port 465 (Resend, etc.)
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
EMAIL_SEND_HOUR_UTC = int(os.getenv("EMAIL_SEND_HOUR_UTC", "22"))  # 22 = 10 PM UTC
EMAIL_ON_ERROR = os.getenv("EMAIL_ON_ERROR", "true").lower() == "true"
# Daily digest: avoid sending on every process restart (env vars were unused before — only hour + last_email_date)
EMAIL_SEND_DIGEST_ON_STARTUP = os.getenv("EMAIL_SEND_DIGEST_ON_STARTUP", "false").lower() == "true"
EMAIL_DIGEST_MIN_CYCLES_BEFORE_SEND = int(os.getenv("EMAIL_DIGEST_MIN_CYCLES_BEFORE_SEND", "12"))
EMAIL_STARTUP_GRACE_MINUTES = int(os.getenv("EMAIL_STARTUP_GRACE_MINUTES", "30"))
# Optional label so you can tell which bot sent Telegram/email (e.g. "Paper", "Railway", "Production")
BOT_LABEL = (os.getenv("BOT_LABEL", "") or "").strip()

# --- Directories ---
BASE_DIR = Path(__file__).parent
LOG_DIR = BASE_DIR / "logs"
ERROR_DIR = BASE_DIR / "errors"
# DATA_DIR: use env on Railway so bot and dashboard share same path; default = project data/
_data_dir_env = os.getenv("DATA_DIR", "").strip()
DATA_DIR = Path(_data_dir_env) if _data_dir_env else BASE_DIR / "data"
EARNINGS_DIR = BASE_DIR / "earnings"
EARNINGS_LOG_FILE = EARNINGS_DIR / "earnings.log"
DAILY_PNL_HISTORY_FILE = DATA_DIR / "daily_pnl_history.json"
for _d in (LOG_DIR, ERROR_DIR, DATA_DIR, EARNINGS_DIR):
    try:
        _d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass

# --- Log rotation (avoid huge log files) ---
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", "2097152"))  # 2 MB default
LOG_BACKUP_COUNT = int(os.getenv("LOG_BACKUP_COUNT", "1"))  # keep 1 backup per file
LOG_DEBUG_ENABLED = os.getenv("LOG_DEBUG_ENABLED", "false").lower() == "true"
LOG_API_ENABLED = os.getenv("LOG_API_ENABLED", "false").lower() == "true"

def _rotating_handler(path, level, formatter):
    h = RotatingFileHandler(
        path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
    )
    h.setLevel(level)
    h.setFormatter(formatter)
    return h

# --- Logging: split into separate files by purpose ---
_log_fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s")
_log_fmt_verbose = logging.Formatter(
    "%(asctime)s | %(levelname)-7s | %(name)s:%(funcName)s:%(lineno)d | %(message)s"
)

# Log timestamps: use your timezone (Vancouver) by default; set LOG_UTC_TIMESTAMPS=true for UTC
_use_utc_log_time = os.getenv("LOG_UTC_TIMESTAMPS", "false").lower() == "true"
def _log_time_converter(timestamp):
    tz = timezone.utc if _use_utc_log_time else LOCAL_TZ
    return datetime.fromtimestamp(timestamp, tz).timetuple()
_log_fmt.converter = _log_time_converter
_log_fmt_verbose.converter = _log_time_converter

log = logging.getLogger("copy_bot")
log.setLevel(logging.DEBUG)

# 1. Console – INFO and above
_console = logging.StreamHandler(sys.stdout)
_console.setLevel(logging.INFO)
_console.setFormatter(_log_fmt)
log.addHandler(_console)

# 2. logs/bot.log – main log (INFO+), everything the bot does
_main_fh = _rotating_handler(LOG_DIR / "bot.log", logging.INFO, _log_fmt)
log.addHandler(_main_fh)

# 3. logs/trades.log – only trade executions (no TP/SL trigger messages)
_trade_fh = _rotating_handler(LOG_DIR / "trades.log", logging.INFO, _log_fmt)
_trade_fh.setLevel(logging.INFO)
_trade_fh.setFormatter(_log_fmt)

class _TradeFilter(logging.Filter):
    """Only pass log records for actual trades (copy/order/skip), not TP/SL trigger noise."""
    _kw = ("COPY ", "PAPER ", "LIVE ", "SKIP ", "order placed", "order failed", "Ensemble:")
    def filter(self, record):
        msg = record.getMessage()
        return any(k.lower() in msg.lower() for k in self._kw)

_trade_fh.addFilter(_TradeFilter())
log.addHandler(_trade_fh)

# 4. logs/traders.log – leaderboard refresh and tracked traders
_traders_logger = logging.getLogger("copy_bot.traders")
_traders_logger.setLevel(logging.INFO)
_traders_logger.propagate = False
_traders_fh = _rotating_handler(LOG_DIR / "traders.log", logging.INFO, _log_fmt)
_traders_logger.addHandler(_traders_fh)

# 5. logs/errors.log – only WARNING and above
_error_fh = _rotating_handler(LOG_DIR / "errors.log", logging.WARNING, _log_fmt_verbose)
log.addHandler(_error_fh)

# 6. logs/debug.log – full DEBUG (optional; set LOG_DEBUG_ENABLED=true)
if LOG_DEBUG_ENABLED:
    _debug_fh = _rotating_handler(LOG_DIR / "debug.log", logging.DEBUG, _log_fmt_verbose)
    log.addHandler(_debug_fh)

# 7. logs/api.log – API calls (optional; set LOG_API_ENABLED=true)
_api_logger = logging.getLogger("copy_bot.api")
_api_logger.propagate = False  # don't duplicate into bot.log
if LOG_API_ENABLED:
    _api_fh = _rotating_handler(LOG_DIR / "api.log", logging.DEBUG, _log_fmt_verbose)
    _api_logger.addHandler(_api_fh)


def write_error_file(error: Exception, context: str = ""):
    """
    Write a standalone .txt file into errors/ for each error.
    These are formatted for easy copy-paste into Claude for debugging.
    """
    ts = now_local()
    filename = ts.strftime("error_%Y%m%d_%H%M%S.txt")
    filepath = ERROR_DIR / filename

    tb = traceback.format_exc()
    lines = [
        f"POLYMARKET COPY BOT – ERROR REPORT",
        f"=" * 60,
        f"Timestamp ({_tz_name}): {ts.isoformat()}",
        f"Error type:      {type(error).__name__}",
        f"Error message:   {error}",
        f"Context:         {context}",
        f"",
        f"FULL TRACEBACK:",
        f"-" * 60,
        tb,
        f"-" * 60,
        f"",
        f"ENVIRONMENT:",
        f"  TEST_MODE = {TEST_MODE}",
        f"  POLL_INTERVAL = {POLL_INTERVAL_SECONDS}s",
        f"  COPY_RATIO = {COPY_RATIO}",
        f"  NUM_TRADERS = {NUM_TRADERS_TO_COPY}",
        f"  LEADERBOARD = {LEADERBOARD_PERIOD} / {LEADERBOARD_CATEGORY}",
        f"  TP/SL = {TP_SL_ENABLED} (TP:{TAKE_PROFIT_PCT} SL:{STOP_LOSS_PCT})",
        f"  WS = {WEBSOCKET_ENABLED}",
        f"  WIN_RATE_FILTER = {WIN_RATE_FILTER_ENABLED}",
        f"",
        f"RECENT LOG (last 30 lines from bot.log):",
        f"-" * 60,
    ]

    # Append recent log lines for context
    try:
        bot_log = LOG_DIR / "bot.log"
        if bot_log.exists():
            all_lines = bot_log.read_text().strip().split("\n")
            lines.extend(all_lines[-30:])
    except Exception:
        lines.append("  [could not read bot.log]")

    lines.append("")
    lines.append("=" * 60)
    lines.append("Paste this entire file into Claude for debugging help.")

    filepath.write_text("\n".join(lines))
    log.info(f"Error report saved: errors/{filename}")

    # Cleanup: keep only the 50 most recent error files
    error_files = sorted(ERROR_DIR.glob("error_*.txt"), key=lambda p: p.name)
    for old in error_files[:-50]:
        try:
            old.unlink()
        except OSError:
            pass

    return filepath


def cleanup_old_logs(max_days: int = 7):
    """Trim oversized log files (backup if rotation missed them)."""
    cutoff_size = LOG_MAX_BYTES * 2  # only trim if much larger than rotation limit
    for logfile in LOG_DIR.glob("*.log"):
        try:
            if logfile.stat().st_size > cutoff_size:
                content = logfile.read_text()
                lines = content.strip().split("\n")
                # Keep the last 60% of lines
                keep = int(len(lines) * 0.6)
                logfile.write_text("\n".join(lines[-keep:]) + "\n")
                log.debug(f"Trimmed {logfile.name}: {len(lines)} → {keep} lines")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------
STATE_FILE = DATA_DIR / "bot_state.json"
# Bump when `_trade_hash` scheme changes; bot clears `seen_trades` once so old md5s don't mismatch new scheme
SEEN_TRADES_HASH_VERSION = 3
TRADES_LOG_FILE = DATA_DIR / "trades_log.json"
TRADES_LOG_MAX_DAYS = int(os.getenv("TRADES_LOG_MAX_DAYS", "0"))  # Prune trades older than N days (0 = no age limit, keep last 1000)
LOG_ALL_TRADE_ACTIVITY = os.getenv("LOG_ALL_TRADE_ACTIVITY", "true").lower() == "true"
TRADE_ACTIVITY_FILE = DATA_DIR / "trade_activity.json"
TRADE_ACTIVITY_MAX = int(os.getenv("TRADE_ACTIVITY_MAX", "200"))
# Mirror leader skip/copy lines to bot stdout + trades.log (SKIP/COPY keywords) when LOG_ALL_TRADE_ACTIVITY is on
LOG_LEADER_ACTIVITY_TO_BOT_LOG = os.getenv("LOG_LEADER_ACTIVITY_TO_BOT_LOG", "true").lower() == "true"
LOG_LEADER_ACTIVITY_LINES_PER_POLL = int(os.getenv("LOG_LEADER_ACTIVITY_LINES_PER_POLL", "40"))
PAPER_PORTFOLIO_FILE = DATA_DIR / "paper_portfolio.json"
MARKET_COOLDOWN_FILE = DATA_DIR / "market_cooldowns.json"
TRADER_DAILY_USDC_FILE = DATA_DIR / "trader_daily_usdc.json"
TRADER_STATS_FILE = DATA_DIR / "trader_stats.json"
BANNED_TRADERS_FILE = DATA_DIR / "banned_traders.json"
BACKTEST_FILE = DATA_DIR / "backtest_results.json"
PORTFOLIO_SUMMARY_FILE = DATA_DIR / "portfolio_summary.json"
PROFIT_WITHDRAWAL_STATE_FILE = DATA_DIR / "profit_withdrawal.json"


def _prune_trades_log(trades: list) -> list:
    """Drop old trades: by age (TRADES_LOG_MAX_DAYS) and cap at 1000."""
    if not trades:
        return trades
    if TRADES_LOG_MAX_DAYS > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=TRADES_LOG_MAX_DAYS)).isoformat()[:10]
        trades = [t for t in trades if (t.get("timestamp") or "")[:10] >= cutoff]
    return trades[-1000:]


def load_json(path: Path, default: Any = None) -> Any:
    """Load JSON from path; return default on missing file or parse error."""
    if path.exists():
        try:
            with open(path) as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError):
            return default if default is not None else {}
    return default if default is not None else {}


# Serialize save_json per path to avoid concurrent writes (e.g. STATE_FILE) causing
# FileNotFoundError when tmp is replaced by another caller before this one's replace().
_save_json_locks: dict = {}
_save_json_locks_mu = threading.Lock()


def save_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = str(path.resolve())
    with _save_json_locks_mu:
        if key not in _save_json_locks:
            _save_json_locks[key] = threading.Lock()
        lock = _save_json_locks[key]
    with lock:
        tmp = path.with_suffix(f".tmp.{os.getpid()}")
        try:
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2, default=str)
                f.flush()
            if not tmp.exists():
                raise OSError(f"Temp file was not created: {tmp}")
            # Check again right before replace to avoid FileNotFoundError if tmp was removed by another process
            if not tmp.exists():
                raise OSError(f"Temp file disappeared before replace: {tmp} (possible concurrent writer or disk issue)")
            tmp.replace(path)
        except Exception:
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass
            raise


def _get_banned_wallets() -> set:
    """Load banned traders from file. Returns set of lowercase wallet addresses (never copy these)."""
    try:
        data = load_json(BANNED_TRADERS_FILE, {})
        if isinstance(data, dict) and "wallets" in data:
            return {str(w).strip().lower() for w in data["wallets"] if w}
        if isinstance(data, list):
            return {str(w).strip().lower() for w in data if w}
        return set()
    except Exception:
        return set()


def _add_banned_trader(wallet: str, reason: str, name: str = None) -> None:
    """Add wallet to banned list so we never pick them again on leaderboard refresh.
    Stale kicks are not banned — they can be re-selected when active again."""
    if not wallet or not BAN_KICKED_TRADERS_ENABLED:
        return
    if (reason or "").strip().lower().startswith("stale:"):
        return  # Do not ban stale kicks; they can come back when active
    wl = wallet.strip().lower()
    if not wl:
        return
    try:
        data = load_json(BANNED_TRADERS_FILE, {})
        if not isinstance(data, dict):
            data = {"wallets": [], "entries": []}
        wallets = set(data.get("wallets") or [])
        if wl in wallets:
            return
        wallets.add(wl)
        data["wallets"] = list(wallets)
        entries = data.get("entries") or []
        entries.append({
            "wallet": wl,
            "reason": (reason or "")[:200],
            "name": (name or "")[:80],
            "banned_at": datetime.now(timezone.utc).isoformat(),
        })
        data["entries"] = entries[-500:]  # keep last 500
        save_json(BANNED_TRADERS_FILE, data)
        log.info(f"Banned trader {wl[:12]}... ({reason[:60]}) — will not be picked again")
    except Exception as e:
        log.warning(f"Could not save banned trader: {e}")


def _remove_stale_kicked_from_banned() -> int:
    """Remove traders who were banned for stale kick. Returns count removed."""
    try:
        data = load_json(BANNED_TRADERS_FILE, {})
        if not isinstance(data, dict):
            return 0
        entries = data.get("entries") or []
        keep = [e for e in entries if not (e.get("reason") or "").strip().lower().startswith("stale:")]
        removed = len(entries) - len(keep)
        if removed > 0:
            wallets_keep = {e.get("wallet", "").strip().lower() for e in keep if e.get("wallet")}
            data["wallets"] = [w for w in data.get("wallets") or [] if str(w).strip().lower() in wallets_keep]
            data["entries"] = keep[-500:]
            save_json(BANNED_TRADERS_FILE, data)
            log.info(f"Removed {removed} stale-kicked traders from banned list (can be re-selected when active)")
        return removed
    except Exception as e:
        log.warning(f"Could not remove stale kicks from banned list: {e}")
        return 0


def _update_daily_pnl_history(daily_pnl: float, total_realized_pnl: float) -> None:
    """Update daily_pnl_history.json so dashboard PnL log can show today's PnL by date."""
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        hist = load_json(DAILY_PNL_HISTORY_FILE, {})
        if not isinstance(hist, dict):
            hist = {}
        by_date = hist.get("by_date") or {}
        by_date[today] = {"daily_pnl": round(daily_pnl, 2), "total_realized": round(total_realized_pnl, 2)}
        hist["by_date"] = by_date
        save_json(DAILY_PNL_HISTORY_FILE, hist)
    except Exception as e:
        log.debug("Could not update daily PnL history: %s", e)


def _append_pnl_log(daily_pnl: float, total_realized_pnl: float) -> None:
    """Write daily PnL and running total to earnings log and daily_pnl_history so dashboard PnL log shows it."""
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        _update_daily_pnl_history(daily_pnl, total_realized_pnl)
        # Append one line to earnings.log for PnL log view
        line = f"{ts} Daily PnL: ${daily_pnl:+,.2f} | Running total: ${total_realized_pnl:+,.2f}\n"
        EARNINGS_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(EARNINGS_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        log.debug("Could not write PnL log: %s", e)


# ---------------------------------------------------------------------------
# Notification System – Telegram + Discord + Email
# ---------------------------------------------------------------------------
class Notifier:
    """Send alerts to Telegram, Discord, and/or Email."""

    def __init__(self):
        self.session = requests.Session()
        self._last_error_time = 0

    def send(self, message: str, level: str = "info"):
        """Send a notification to all enabled channels (except email – that's daily digest only)."""
        if BOT_LABEL:
            message = f"[{BOT_LABEL}] {message}"
        if TELEGRAM_ENABLED:
            self._send_telegram(message)
        if DISCORD_ENABLED:
            self._send_discord(message, level)

    def _send_telegram(self, message: str):
        if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
            log.warning("Telegram: missing BOT_TOKEN or CHAT_ID")
            return
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
            # Try HTML first
            payload = {
                "chat_id": TELEGRAM_CHAT_ID,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            resp = self.session.post(url, json=payload, timeout=10)
            if resp.status_code != 200:
                # Retry without parse_mode (in case HTML chars broke it)
                payload.pop("parse_mode")
                resp = self.session.post(url, json=payload, timeout=10)
                if resp.status_code != 200:
                    log.warning(f"Telegram send failed: {resp.status_code} → {resp.text[:200]}")
                else:
                    log.debug("Telegram sent OK (plain text fallback)")
            else:
                log.debug("Telegram message sent OK")
        except Exception as e:
            now = time.time()
            if now - self._last_error_time > 300:
                log.warning(f"Telegram error: {e}")
                self._last_error_time = now

    def _send_discord(self, message: str, level: str = "info"):
        if not DISCORD_WEBHOOK_URL:
            return
        try:
            colors = {"info": 3447003, "success": 3066993, "warning": 15105570, "error": 15158332}
            payload = {
                "embeds": [{
                    "title": "Polymarket Copy Bot",
                    "description": message,
                    "color": colors.get(level, 3447003),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }]
            }
            resp = self.session.post(DISCORD_WEBHOOK_URL, json=payload, timeout=10)
            if resp.status_code not in (200, 204):
                log.warning(f"Discord send failed: {resp.status_code}")
        except Exception as e:
            now = time.time()
            if now - self._last_error_time > 300:
                log.warning(f"Discord error: {e}")
                self._last_error_time = now

    def send_email(self, subject: str, body_html: str, body_text: str = ""):
        """Send an email via SMTP. Used for daily digest and critical error alerts."""
        if not EMAIL_ENABLED or not EMAIL_TO:
            return False
        if BOT_LABEL:
            subject = f"[{BOT_LABEL}] {subject}"
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = EMAIL_FROM or SMTP_USER
            msg["To"] = EMAIL_TO

            if body_text:
                msg.attach(MIMEText(body_text, "plain"))
            msg.attach(MIMEText(body_html, "html"))

            if SMTP_USE_SSL:
                server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30)
                server.login(SMTP_USER, SMTP_PASSWORD)
                server.sendmail(msg["From"], EMAIL_TO.split(","), msg.as_string())
                server.quit()
            else:
                with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
                    server.starttls()
                    server.login(SMTP_USER, SMTP_PASSWORD)
                    server.sendmail(msg["From"], EMAIL_TO.split(","), msg.as_string())

            log.info(f"Email sent: {subject}")
            return True
        except Exception as e:
            log.error(f"Email send failed: {e}")
            write_error_file(e, f"send_email subject='{subject}'")
            return False

    def send_error_email(self, error: Exception, context: str = ""):
        """Immediately email critical errors (if EMAIL_ON_ERROR is enabled)."""
        if not EMAIL_ON_ERROR or not EMAIL_ENABLED:
            return
        tb = traceback.format_exc()
        subject = f"🚨 Polymarket Bot Error: {type(error).__name__}"
        if BOT_LABEL:
            subject = f"[{BOT_LABEL}] {subject}"
        body = (
            f"<h2>Bot Error Report</h2>"
            f"<p><b>Instance:</b> {BOT_LABEL or 'default'}</p>"
            f"<p><b>Time:</b> {datetime.now(timezone.utc).isoformat()}</p>"
            f"<p><b>Context:</b> {context}</p>"
            f"<p><b>Error:</b> {type(error).__name__}: {error}</p>"
            f"<pre style='background:#1a1a2e;color:#e0e0e0;padding:12px;border-radius:6px;"
            f"font-size:12px;overflow-x:auto;'>{tb}</pre>"
            f"<p style='color:#888;font-size:12px;'>Check errors/ folder for full report. "
            f"Paste into Claude for debugging help.</p>"
        )
        self.send_email(subject, body)

    def trade_alert(self, side: str, title: str, outcome: str, size: float,
                    price: float, trader: str, rank: str, mode: str, success: bool,
                    duration: str = None):
        emoji = "✅" if success else "❌"
        arrow = "🟢 BUY" if side == "BUY" else "🔴 SELL"
        msg = (
            f"{emoji} <b>Trade {'Executed' if success else 'Failed'}</b>\n"
            f"{arrow} {size:.1f} shares of <b>{title}</b>\n"
            f"Outcome: {outcome} @ ${price:.3f}\n"
            f"Copying: #{rank} {trader}\n"
            f"Mode: {mode}"
        )
        if duration:
            msg += f"\nHeld: {duration}"
        self.send(msg, "success" if success else "error")

    def tp_sl_alert(self, action: str, title: str, outcome: str, entry: float,
                    current: float, pnl_pct: float, size: float):
        emoji = "🎯" if "profit" in action.lower() else "🛑"
        msg = (
            f"{emoji} <b>{action}</b>\n"
            f"Market: <b>{title}</b> ({outcome})\n"
            f"Entry: ${entry:.3f} → Current: ${current:.3f}\n"
            f"PnL: {pnl_pct:+.1%} | Size: {size:.1f} shares"
        )
        self.send(msg, "warning")

    def status_alert(self, balance: float, positions: int, daily_pnl: float,
                     traders: int, mode: str, positions_value: float = 0,
                     portfolio_total: float = 0, realized_pnl: float = 0,
                     unrealized_pnl: float = 0, total_pnl: float = 0):
        pnl_emoji = "📈" if daily_pnl >= 0 else "📉"
        total_emoji = "💰" if total_pnl >= 0 else "💸"
        msg = (
            f"📊 <b>Portfolio Update</b>\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"💼 Total: <b>${portfolio_total:,.2f}</b>\n"
            f"   Cash: ${balance:,.2f}\n"
            f"   Positions: ${positions_value:,.2f} ({positions} open)\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"{pnl_emoji} Daily PnL: <b>${daily_pnl:+,.2f}</b>\n"
            f"{total_emoji} Total PnL: <b>${total_pnl:+,.2f}</b>\n"
            f"   Realized: ${realized_pnl:+,.2f}\n"
            f"   Unrealized: ${unrealized_pnl:+,.2f}\n"
            f"━━━━━━━━━━━━━━━━\n"
            f"👥 Tracking: {traders} traders\n"
            f"⚙️ Mode: {mode}"
        )
        self.send(msg, "info")

    def balance_warning(self, balance: float, minimum: float):
        msg = (
            f"⚠️ <b>LOW BALANCE WARNING</b>\n"
            f"Current: ${balance:,.2f}\n"
            f"Minimum: ${minimum:,.2f}\n"
            f"Bot will pause trading until funded."
        )
        self.send(msg, "error")

    def leaderboard_alert(self, traders: list, active_wallets: set = None):
        lines = ["📋 <b>Leaderboard Updated</b>", ""]
        for t in traders[:10]:
            name = t.get("userName") or "anon"
            pnl = t.get("pnl", 0)
            wr = t.get("_win_rate", 0)
            source = t.get("_source", "?")
            source_emoji = "📅" if source == "WEEK" else "📆" if source == "MONTH" else "❓"
            wallet = t.get("proxyWallet", "")
            is_active = active_wallets and wallet in active_wallets
            active_mark = "⭐ " if is_active else "   "
            lines.append(
                f"{active_mark}#{t.get('rank','?')} {name}\n"
                f"      {source_emoji} {source} | ${pnl:,.0f} | WR: {wr:.0%}")
        lines.append("")
        lines.append("⭐ = Currently followed")
        lines.append("📅 = Weekly | 📆 = Monthly")
        self.send("\n".join(lines), "info")


# ---------------------------------------------------------------------------
# Daily Email Digest
# ---------------------------------------------------------------------------
class DailyDigest:
    """
    Builds and sends a comprehensive daily email summary.
    Includes: portfolio status, today's trades, P&L, open positions,
    tracked traders, error count, and top/worst trades.
    """

    def __init__(self, notifier: Notifier):
        self.notifier = notifier
        self._last_sent_date = ""
        # Load last sent date from state
        state = load_json(STATE_FILE, {})
        self._last_sent_date = state.get("last_email_date", "")

    def should_send(self, cycle: int = 1, bot_start_time: float = 0.0) -> bool:
        """Check if it's time to send the daily digest.

        Reloads ``last_email_date`` from ``STATE_FILE`` each call so restarts see persisted state.
        When ``EMAIL_SEND_DIGEST_ON_STARTUP`` is false, waits for min main-loop cycles + startup grace.
        """
        if not EMAIL_ENABLED or not EMAIL_TO:
            return False
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        state = load_json(STATE_FILE, {})
        self._last_sent_date = state.get("last_email_date", "") or ""
        if self._last_sent_date == today:
            return False
        if now.hour < EMAIL_SEND_HOUR_UTC:
            return False
        if EMAIL_STARTUP_GRACE_MINUTES > 0 and bot_start_time > 0:
            if (time.time() - bot_start_time) < EMAIL_STARTUP_GRACE_MINUTES * 60:
                return False
        if not EMAIL_SEND_DIGEST_ON_STARTUP and cycle < EMAIL_DIGEST_MIN_CYCLES_BEFORE_SEND:
            return False
        return True

    def send_digest(self, paper: 'PaperPortfolio', traders: list,
                    live_trader: 'LiveTrader' = None,
                    data_api: 'PolymarketDataAPI' = None):
        """Build and send the daily digest email."""
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")

        # Claim this day immediately so we never send twice (e.g. before/after midnight or time change)
        state = load_json(STATE_FILE, {})
        previous_sent = state.get("last_email_date", "")
        self._last_sent_date = today
        state["last_email_date"] = today
        save_json(STATE_FILE, state)

        log.info("Building daily email digest...")

        # Gather data (fixed snapshot for this report date)
        portfolio = paper.summary(data_api)
        trades_log = load_json(TRADES_LOG_FILE, [])
        today_trades = [t for t in trades_log
                        if t.get("timestamp", "").startswith(today)]

        # Today's stats
        buys_today = [t for t in today_trades if t.get("side") == "BUY" and t.get("success")]
        sells_today = [t for t in today_trades if t.get("side") == "SELL" and t.get("success")]
        auto_exits = [t for t in today_trades if t.get("auto_exit")]
        failed = [t for t in today_trades if not t.get("success")]

        total_bought = sum(t.get("copy_size", 0) * t.get("price", 0) for t in buys_today)
        total_sold = sum(t.get("copy_size", 0) * t.get("price", 0) for t in sells_today)

        # Error count
        error_count = 0
        if ERROR_DIR.exists():
            error_files = list(ERROR_DIR.glob("error_*.txt"))
            today_errors = [f for f in error_files if today.replace("-", "") in f.name]
            error_count = len(today_errors)

        # Live balance
        if not TEST_MODE and live_trader:
            try:
                live_balance = live_trader.get_balance()
            except Exception:
                live_balance = None
        else:
            live_balance = None

        mode = "PAPER" if TEST_MODE else "LIVE"
        label_prefix = f"[{BOT_LABEL}] " if BOT_LABEL else ""

        # Build HTML email
        subject = (f"{label_prefix}📈 Polymarket Bot Daily Report – "
                   f"{today} – PnL: ${portfolio.get('daily_pnl', 0):+,.2f}")

        html = self._build_html(
            date=today,
            mode=mode,
            balance=portfolio.get("balance", 0),
            positions_value=portfolio.get("positions_value", 0),
            portfolio_total=portfolio.get("portfolio_total", 0),
            unrealized_pnl=portfolio.get("unrealized_pnl", 0),
            live_balance=live_balance,
            daily_pnl=portfolio.get("daily_pnl", 0),
            total_pnl=portfolio.get("total_pnl", 0),
            total_realized_pnl=portfolio.get("total_realized_pnl", 0),
            open_positions=portfolio.get("open_positions", 0),
            total_trades_today=len(today_trades),
            buys=len(buys_today),
            sells=len(sells_today),
            auto_exits=len(auto_exits),
            failed=len(failed),
            total_bought=total_bought,
            total_sold=total_sold,
            positions=portfolio.get("positions", {}),
            traders=traders,
            today_trades=today_trades[-20:],
            error_count=error_count,
        )

        # Plain text fallback
        text = (
            f"Polymarket Copy Bot – Daily Report ({today})\n"
            f"{'Instance: ' + BOT_LABEL + chr(10) if BOT_LABEL else ''}"
            f"Mode: {mode}\n"
            f"Cash: ${portfolio.get('balance', 0):,.2f}\n"
            f"Positions value: ${portfolio.get('positions_value', 0):,.2f}\n"
            f"Portfolio total: ${portfolio.get('portfolio_total', 0):,.2f}\n"
            f"Daily PnL: ${portfolio.get('daily_pnl', 0):+,.2f}\n"
            f"Realized PnL: ${portfolio.get('total_realized_pnl', 0):+,.2f}\n"
            f"Unrealized PnL: ${portfolio.get('unrealized_pnl', 0):+,.2f}\n"
            f"Trades today: {len(today_trades)} ({len(buys_today)} buys, {len(sells_today)} sells)\n"
            f"Open positions: {portfolio.get('open_positions', 0)}\n"
            f"Errors today: {error_count}\n"
        )

        success = self.notifier.send_email(subject, html, text)
        if success:
            log.info("Daily digest email sent successfully")
        else:
            log.error("Daily digest email FAILED to send – will retry next day")
            # Keep last_email_date=today so we don't retry same day (user: "if email fails just send next day")
            self._last_sent_date = today

    def _build_html(self, **d) -> str:
        """Build a clean HTML email body."""

        # Position rows (with current value and PnL)
        pos_rows = ""
        for key, pos in d.get("positions", {}).items():
            size = pos.get("size", 0)
            avg_price = pos.get("avg_price", 0)
            cost = size * avg_price
            # current_price will be populated by summary() via data_api
            current_price = pos.get("_current_price", avg_price)
            current_val = size * current_price
            pos_pnl = current_val - cost
            pos_pnl_color = "#22c55e" if pos_pnl >= 0 else "#ef4444"
            pos_rows += (
                f"<tr>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;'>"
                f"{pos.get('title', '?')[:40]}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;'>"
                f"{pos.get('outcome', '?')}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;'>"
                f"{size:.1f}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;'>"
                f"${avg_price:.3f}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;'>"
                f"${cost:.2f}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;'>"
                f"${current_val:.2f}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;"
                f"color:{pos_pnl_color};font-weight:bold;'>"
                f"${pos_pnl:+.2f}</td>"
                f"</tr>"
            )
        if not pos_rows:
            pos_rows = "<tr><td colspan='7' style='padding:10px;color:#888;'>No open positions</td></tr>"

        # Trader rows (source = period + multi/trending)
        _src_labels = {"DAY_MULTI": "Day Multi", "DAY_TRENDING": "Day Trending",
                       "WEEK_MULTI": "Week Multi", "WEEK_TRENDING": "Week Trending",
                       "MONTH_MULTI": "Month Multi", "MONTH_TRENDING": "Month Trending"}
        _src_colors = {"DAY_MULTI": "#fb923c", "DAY_TRENDING": "#fdba74",
                      "WEEK_MULTI": "#22c55e", "WEEK_TRENDING": "#4ade80",
                      "MONTH_MULTI": "#3b82f6", "MONTH_TRENDING": "#60a5fa"}
        trader_rows = ""
        for t in d.get("traders", [])[:5]:
            name = t.get("userName") or "anon"
            wr = t.get("_win_rate", 0)
            pnl = t.get("pnl", 0)
            source = t.get("_source", "?")
            source_label = _src_labels.get(source, source)
            source_color = _src_colors.get(source, "#8b8fa3")
            trader_rows += (
                f"<tr>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;'>⭐ #{t.get('rank', '?')}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;'>{name}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;"
                f"color:{source_color};font-weight:bold;'>{source_label}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;'>"
                f"${pnl:,.0f}</td>"
                f"<td style='padding:6px 10px;border-bottom:1px solid #333;'>"
                f"{wr:.0%}</td>"
                f"</tr>"
            )

        # Trade rows
        trade_rows = ""
        for t in reversed(d.get("today_trades", [])[-15:]):
            side_color = "#22c55e" if t.get("side") == "BUY" else "#ef4444"
            status = "✓" if t.get("success") else "✗"
            auto = " 🎯" if t.get("auto_exit") else ""
            reason = t.get("reason", "")
            reason_str = f" ({reason})" if reason else ""
            trade_pnl = t.get("pnl", 0)
            if t.get("side") == "SELL" and trade_pnl != 0:
                pnl_color = "#22c55e" if trade_pnl > 0 else "#ef4444"
                pnl_str = f"<span style='color:{pnl_color};font-weight:bold;'>${trade_pnl:+.2f}</span>"
            else:
                pnl_str = "—"
            trade_cost = t.get("cost", t.get("copy_size", 0) * t.get("price", 0))
            trade_rows += (
                f"<tr>"
                f"<td style='padding:5px 8px;border-bottom:1px solid #333;font-size:12px;'>"
                f"{t.get('timestamp', '?')[11:19]}</td>"
                f"<td style='padding:5px 8px;border-bottom:1px solid #333;font-size:12px;"
                f"color:{side_color};font-weight:bold;'>{t.get('side', '?')}</td>"
                f"<td style='padding:5px 8px;border-bottom:1px solid #333;font-size:12px;'>"
                f"{t.get('title', '?')[:30]}</td>"
                f"<td style='padding:5px 8px;border-bottom:1px solid #333;font-size:12px;'>"
                f"${trade_cost:.2f}</td>"
                f"<td style='padding:5px 8px;border-bottom:1px solid #333;font-size:12px;'>"
                f"{pnl_str}</td>"
                f"<td style='padding:5px 8px;border-bottom:1px solid #333;font-size:12px;'>"
                f"{status}{auto}{reason_str}</td>"
                f"</tr>"
            )

        pnl_color = "#22c55e" if d["daily_pnl"] >= 0 else "#ef4444"
        total_pnl_color = "#22c55e" if d.get("total_pnl", 0) >= 0 else "#ef4444"
        realized_pnl_color = "#22c55e" if d.get("total_realized_pnl", 0) >= 0 else "#ef4444"
        unrealized_pnl_color = "#22c55e" if d.get("unrealized_pnl", 0) >= 0 else "#ef4444"

        # Live mode: show on-chain balance info
        live_note = ""
        if d.get("live_balance") is not None:
            live_note = f"<div style='color:#8b8fa3;font-size:11px;'>On-chain: ${d['live_balance']:,.2f}</div>"

        dashboard_url = os.getenv("DASHBOARD_URL", "").strip()
        dashboard_link = (
            f'Dashboard: <a href="{dashboard_url}" style="color:#667eea;">{dashboard_url}</a>'
            if dashboard_url else "Set DASHBOARD_URL (Railway service URL) in env for dashboard link."
        )

        error_section = ""
        if d["error_count"] > 0:
            error_section = (
                f"<div style='background:#3b1111;border:1px solid #ef4444;border-radius:8px;"
                f"padding:12px;margin-top:16px;'>"
                f"<b style='color:#ef4444;'>⚠️ {d['error_count']} error(s) today</b>"
                f"<p style='color:#ccc;font-size:13px;margin-top:4px;'>"
                f"Check the errors/ folder and paste into Claude for debugging.</p>"
                f"</div>"
            )

        return f"""
        <div style="background:#0f1117;color:#e1e4ea;font-family:'Segoe UI',Arial,sans-serif;
                    padding:24px;max-width:700px;margin:auto;">

          <h1 style="font-size:20px;margin-bottom:4px;">📈 Polymarket Copy Bot</h1>
          <p style="color:#8b8fa3;margin-bottom:20px;">Daily Report – {d['date']} | Mode: {d['mode']}{f" | Instance: {BOT_LABEL}" if BOT_LABEL else ""}</p>

          <!-- Portfolio Total (big hero number) -->
          <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                      padding:16px;margin-bottom:10px;text-align:center;">
            <div style="color:#8b8fa3;font-size:11px;text-transform:uppercase;">Portfolio Total</div>
            <div style="font-size:28px;font-weight:bold;">${d.get('portfolio_total', d['balance']):,.2f}</div>
            {live_note}
          </div>

          <!-- KPI Cards row -->
          <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:20px;">
            <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                        padding:14px;flex:1;min-width:100px;">
              <div style="color:#8b8fa3;font-size:11px;text-transform:uppercase;">Cash</div>
              <div style="font-size:18px;font-weight:bold;">${d['balance']:,.2f}</div>
            </div>
            <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                        padding:14px;flex:1;min-width:100px;">
              <div style="color:#8b8fa3;font-size:11px;text-transform:uppercase;">Positions Value</div>
              <div style="font-size:18px;font-weight:bold;">${d.get('positions_value', 0):,.2f}</div>
            </div>
            <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                        padding:14px;flex:1;min-width:100px;">
              <div style="color:#8b8fa3;font-size:11px;text-transform:uppercase;">Daily PnL</div>
              <div style="font-size:18px;font-weight:bold;color:{pnl_color};">
                ${d['daily_pnl']:+,.2f}</div>
            </div>
          </div>

          <!-- PnL breakdown -->
          <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:20px;">
            <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                        padding:14px;flex:1;min-width:100px;">
              <div style="color:#8b8fa3;font-size:11px;text-transform:uppercase;">Total PnL</div>
              <div style="font-size:18px;font-weight:bold;color:{total_pnl_color};">
                ${d.get('total_pnl', 0):+,.2f}</div>
            </div>
            <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                        padding:14px;flex:1;min-width:100px;">
              <div style="color:#8b8fa3;font-size:11px;text-transform:uppercase;">Realized</div>
              <div style="font-size:18px;font-weight:bold;color:{realized_pnl_color};">
                ${d.get('total_realized_pnl', 0):+,.2f}</div>
            </div>
            <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                        padding:14px;flex:1;min-width:100px;">
              <div style="color:#8b8fa3;font-size:11px;text-transform:uppercase;">Unrealized</div>
              <div style="font-size:18px;font-weight:bold;color:{unrealized_pnl_color};">
                ${d.get('unrealized_pnl', 0):+,.2f}</div>
            </div>
          </div>

          <!-- Activity Summary -->
          <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                      padding:14px;margin-bottom:20px;">
            <h3 style="font-size:14px;margin-bottom:8px;">Today's Activity</h3>
            <table style="width:100%;font-size:13px;">
              <tr><td style="color:#8b8fa3;">Trades executed</td>
                  <td style="text-align:right;">{d['total_trades_today']}</td></tr>
              <tr><td style="color:#8b8fa3;">Buys</td>
                  <td style="text-align:right;color:#22c55e;">{d['buys']} (${d['total_bought']:.2f})</td></tr>
              <tr><td style="color:#8b8fa3;">Sells</td>
                  <td style="text-align:right;color:#ef4444;">{d['sells']} (${d['total_sold']:.2f})</td></tr>
              <tr><td style="color:#8b8fa3;">Auto exits (TP/SL)</td>
                  <td style="text-align:right;">{d['auto_exits']}</td></tr>
              <tr><td style="color:#8b8fa3;">Failed</td>
                  <td style="text-align:right;">{d['failed']}</td></tr>
              <tr><td style="color:#8b8fa3;">Open positions</td>
                  <td style="text-align:right;">{d['open_positions']}</td></tr>
            </table>
          </div>

          {error_section}

          <!-- Open Positions -->
          <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                      padding:14px;margin-bottom:20px;">
            <h3 style="font-size:14px;margin-bottom:8px;">Open Positions</h3>
            <table style="width:100%;border-collapse:collapse;font-size:12px;">
              <tr style="color:#8b8fa3;">
                <th style="text-align:left;padding:6px;">Market</th>
                <th>Outcome</th><th>Shares</th><th>Avg Price</th><th>Cost</th>
                <th>Value</th><th>PnL</th>
              </tr>
              {pos_rows}
            </table>
          </div>

          <!-- Tracked Traders -->
          <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                      padding:14px;margin-bottom:20px;">
            <h3 style="font-size:14px;margin-bottom:8px;">Tracked Traders</h3>
            <table style="width:100%;border-collapse:collapse;font-size:12px;">
              <tr style="color:#8b8fa3;">
                <th style="text-align:left;padding:6px;">Rank</th>
                <th style="text-align:left;">Name</th><th>Source</th><th>PnL</th><th>Win Rate</th>
              </tr>
              {trader_rows}
            </table>
          </div>

          <!-- Today's Trades -->
          <div style="background:#1a1d27;border:1px solid #2a2d3a;border-radius:8px;
                      padding:14px;margin-bottom:20px;">
            <h3 style="font-size:14px;margin-bottom:8px;">Today's Trades (last 15)</h3>
            <table style="width:100%;border-collapse:collapse;font-size:12px;">
              <tr style="color:#8b8fa3;">
                <th style="text-align:left;padding:5px;">Time</th>
                <th>Side</th><th style="text-align:left;">Market</th><th>Details</th><th>Status</th>
              </tr>
              {trade_rows}
            </table>
          </div>

          <p style="color:#555;font-size:11px;text-align:center;margin-top:24px;">
            Polymarket Copy Bot v2 – Automated daily report<br>
            {dashboard_link}
          </p>
        </div>
        """


# ---------------------------------------------------------------------------
# Market Cooldown Tracker
# ---------------------------------------------------------------------------
class MarketCooldownTracker:
    """Prevents piling into the same market when multiple traders buy it."""

    def __init__(self):
        # Load from file so allocated_usdc persists across restarts — prevents exceeding MAX_USDC_PER_MARKET after restart
        saved = load_json(MARKET_COOLDOWN_FILE, {})
        self.last_trade_time = saved.get("last_trade_time", {}) or {}
        self.allocated_usdc = saved.get("allocated_usdc", {}) or {}

    def _norm(self, condition_id: str) -> str:
        """Normalize so same market always uses same key."""
        return (condition_id or "").strip()

    def can_trade(self, condition_id: str, usdc_amount: float, cap_override: Optional[float] = None) -> tuple[bool, str]:
        """Always enforce per-market cap. Time cooldown only when MARKET_COOLDOWN_ENABLED.
        cap_override: when set, use this instead of MAX_USDC_PER_MARKET (for scaled per-market cap)."""
        cid = self._norm(condition_id)
        if not cid:
            return True, ""

        # Always enforce per-market allocation cap (prevents over-concentration even when cooldown off)
        current_alloc = self.allocated_usdc.get(cid, 0)
        cap = (cap_override if cap_override is not None else MAX_USDC_PER_MARKET) + 1e-6
        effective_cap = cap_override if cap_override is not None else MAX_USDC_PER_MARKET
        if current_alloc + usdc_amount > cap:
            return False, f"Market cap reached (${current_alloc:.0f} + ${usdc_amount:.0f} > ${effective_cap:.0f})"

        if not MARKET_COOLDOWN_ENABLED:
            return True, ""

        # Time-based cooldown (skip rapid re-entry)
        now = time.time()
        last = self.last_trade_time.get(cid, 0)
        if now - last < MARKET_COOLDOWN_SECONDS:
            remaining = int(MARKET_COOLDOWN_SECONDS - (now - last))
            return False, f"Market cooldown active ({remaining}s remaining)"

        return True, ""

    def record_trade(self, condition_id: str, usdc_amount: float):
        cid = self._norm(condition_id)
        if not cid:
            return
        now = time.time()
        self.last_trade_time[cid] = now
        self.allocated_usdc[cid] = self.allocated_usdc.get(cid, 0) + usdc_amount
        self._save()

    def remove_allocation(self, condition_id: str, usdc_amount: float):
        cid = self._norm(condition_id)
        if cid and cid in self.allocated_usdc:
            self.allocated_usdc[cid] = max(0, self.allocated_usdc[cid] - usdc_amount)
            self._save()

    def sync_from_positions(self, positions: dict):
        """Sync allocated_usdc from current open positions — ensures cap enforced after bot restart."""
        if not positions:
            return
        by_cid = {}
        for key, pos in list(positions.items()):
            cid = pos.get("condition_id", "")
            if not cid:
                parts = (key or "").split("_")
                cid = "_".join(parts[:-1]) if len(parts) >= 2 else ""
            if not cid:
                continue
            cid = self._norm(cid)
            size = pos.get("size", 0)
            avg_price = pos.get("avg_price", 0)
            if size <= 0 or avg_price <= 0:
                continue
            by_cid[cid] = by_cid.get(cid, 0) + size * avg_price
        for cid, cost in by_cid.items():
            current = self.allocated_usdc.get(cid, 0)
            if cost > current:
                self.allocated_usdc[cid] = cost
        if by_cid:
            self._save()

    def cleanup_old(self, max_age_hours: int = 48):
        """Remove cooldown entries that have expired (past MARKET_COOLDOWN_SECONDS) or older than max_age_hours."""
        now = time.time()
        cooldown_expired = now - MARKET_COOLDOWN_SECONDS
        cutoff_old = now - (max_age_hours * 3600)
        to_remove = [
            k for k, v in self.last_trade_time.items()
            if v < cooldown_expired or v < cutoff_old
        ]
        for k in to_remove:
            del self.last_trade_time[k]
            self.allocated_usdc.pop(k, None)
        if to_remove:
            self._save()

    def _save(self):
        save_json(MARKET_COOLDOWN_FILE, {
            "last_trade_time": self.last_trade_time,
            "allocated_usdc": self.allocated_usdc,
        })


# ---------------------------------------------------------------------------
# Paper-trading portfolio tracker (enhanced with TP/SL tracking)
# ---------------------------------------------------------------------------
class PaperPortfolio:
    """Simulates a portfolio for TEST mode with TP/SL support."""

    def __init__(self, starting_balance: float = 1000.0):
        saved = load_json(PAPER_PORTFOLIO_FILE, None)
        if saved:
            self.balance = saved.get("balance", starting_balance)
            self.positions = saved.get("positions", {})
            self.trade_history = saved.get("trade_history", [])
            self.daily_pnl = saved.get("daily_pnl", 0.0)
            self.daily_pnl_date = saved.get("daily_pnl_date", "")
            self.total_realized_pnl = saved.get("total_realized_pnl", 0.0)
        else:
            self.balance = starting_balance
            self.positions = {}
            self.trade_history = []
            self.daily_pnl = 0.0
            self.daily_pnl_date = ""
            self.total_realized_pnl = 0.0

    def _reset_daily_if_needed(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.daily_pnl_date != today:
            self.daily_pnl = 0.0
            self.daily_pnl_date = today

    def execute_trade(self, condition_id: str, side: str, outcome: str,
                      size: float, price: float, title: str,
                      token_id: str = "", reason: str = "",
                      trader_wallet: str = "", trader_name: str = "",
                      from_ws: bool = False) -> dict:
        self._reset_daily_if_needed()
        usdc_cost = size * price
        pnl = 0.0
        closed_trader_wallet = ""

        if side == "BUY":
            if usdc_cost > self.balance:
                return {"success": False, "reason": "Insufficient paper balance"}
            self.balance -= usdc_cost
            key = f"{condition_id}_{outcome}"
            if key in self.positions:
                pos = self.positions[key]
                total_size = pos["size"] + size
                pos["avg_price"] = ((pos["avg_price"] * pos["size"]) + (price * size)) / total_size
                pos["size"] = total_size
                pos["peak_price"] = max(pos.get("peak_price", price), price)
                if trader_wallet:
                    pos["trader_wallet"] = trader_wallet
                if trader_name:
                    pos["trader_name"] = trader_name
                pos["from_ws"] = from_ws
            else:
                self.positions[key] = {
                    "condition_id": condition_id,
                    "token_id": token_id,
                    "side": "BUY",
                    "outcome": outcome,
                    "size": size,
                    "avg_price": price,
                    "peak_price": price,
                    "title": title,
                    "trader_wallet": trader_wallet,
                    "trader_name": trader_name,
                    "opened_at": datetime.now(timezone.utc).isoformat(),
                    "from_ws": from_ws,
                }
        else:  # SELL
            duration_seconds = None
            duration_str = ""
            key = f"{condition_id}_{outcome}"
            if key not in self.positions:
                # Activity/API may return different outcome string — match by condition_id
                prefix = (condition_id or "").strip() + "_"
                for pk in list(self.positions):
                    if pk.startswith(prefix):
                        key = pk
                        pos = self.positions[key]
                        outcome = pos.get("outcome", outcome)
                        break
                else:
                    return {"success": False, "reason": "No position to sell"}
            else:
                pos = self.positions[key]
            closed_trader_wallet = pos.get("trader_wallet", "")
            sell_size = min(size, pos["size"])
            pnl = sell_size * (price - pos["avg_price"])
            self.balance += sell_size * price
            self.daily_pnl += pnl
            self.total_realized_pnl += pnl
            # How long we held the position
            opened_at = pos.get("opened_at", "")
            if opened_at:
                try:
                    opened_dt = datetime.fromisoformat(opened_at.replace("Z", "+00:00"))
                    if opened_dt.tzinfo is None:
                        opened_dt = opened_dt.replace(tzinfo=timezone.utc)
                    duration_seconds = (datetime.now(timezone.utc) - opened_dt).total_seconds()
                    total_mins = int(duration_seconds // 60)
                    if total_mins < 60:
                        duration_str = f"{total_mins}m"
                    else:
                        hours, mins = divmod(total_mins, 60)
                        if hours < 24:
                            duration_str = f"{hours}h {mins}m"
                        else:
                            days, hours = divmod(hours, 24)
                            duration_str = f"{days}d {hours}h {mins}m"
                except Exception:
                    pass
            pos["size"] -= sell_size
            if pos["size"] <= 0.01:
                del self.positions[key]

        trade_record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "condition_id": condition_id,
            "title": title,
            "side": side,
            "outcome": outcome,
            "size": round(size, 4),
            "price": round(price, 4),
            "usdc_cost": round(usdc_cost, 2),
            "pnl": round(pnl, 2) if side == "SELL" else 0,
            "closed_trader_wallet": closed_trader_wallet,
            "balance_after": round(self.balance, 2),
            "reason": reason,
            "mode": "PAPER",
        }
        if side == "SELL" and (duration_seconds is not None or duration_str):
            trade_record["duration_seconds"] = round(duration_seconds, 0) if duration_seconds is not None else None
            trade_record["duration"] = duration_str
        self.trade_history.append(trade_record)
        self._save()
        return {"success": True, "trade": trade_record}

    def get_open_position_count(self) -> int:
        return len(self.positions)

    def get_daily_pnl(self) -> float:
        self._reset_daily_if_needed()
        return self.daily_pnl

    def get_positions_for_tp_sl(self) -> list[dict]:
        """Return list of positions with keys for TP/SL checking."""
        result = []
        for key, pos in list(self.positions.items()):
            result.append({"key": key, **pos})
        return result

    def update_peak_price(self, key: str, current_price: float):
        if key in self.positions:
            old_peak = self.positions[key].get("peak_price", 0)
            self.positions[key]["peak_price"] = max(old_peak, current_price)
            self._save()

    def get_positions_value(self, data_api=None) -> float:
        """Calculate current market value of all open positions.
        If data_api is provided, fetches live midpoint prices.
        Otherwise uses avg_price (cost basis) as a fallback.
        """
        total = 0.0
        for key, pos in list(self.positions.items()):
            size = pos.get("size", 0)
            if size <= 0:
                continue
            current_price = None
            if data_api:
                token_id = pos.get("token_id", "")
                if token_id:
                    mid = data_api.get_market_midpoint(token_id)
                    if mid > 0:
                        current_price = mid
            if current_price is None:
                current_price = pos.get("avg_price", 0)
            total += size * current_price
        return round(total, 2)

    def get_unrealized_pnl(self, data_api=None) -> float:
        """Calculate unrealized P&L across all open positions."""
        unrealized = 0.0
        for key, pos in list(self.positions.items()):
            size = pos.get("size", 0)
            avg_price = pos.get("avg_price", 0)
            if size <= 0 or avg_price <= 0:
                continue
            current_price = None
            if data_api:
                token_id = pos.get("token_id", "")
                if token_id:
                    mid = data_api.get_market_midpoint(token_id)
                    if mid > 0:
                        current_price = mid
            if current_price is None:
                current_price = avg_price
            unrealized += size * (current_price - avg_price)
        return round(unrealized, 2)

    def get_portfolio_value(self, data_api=None) -> float:
        """Total portfolio value = cash balance + market value of positions."""
        return round(self.balance + self.get_positions_value(data_api), 2)

    def summary(self, data_api=None) -> dict:
        positions_value = self.get_positions_value(data_api)
        unrealized_pnl = self.get_unrealized_pnl(data_api)
        portfolio_total = round(self.balance + positions_value, 2)
        return {
            "balance": round(self.balance, 2),
            "positions_value": positions_value,
            "unrealized_pnl": unrealized_pnl,
            "portfolio_total": portfolio_total,
            "open_positions": len(self.positions),
            "total_trades": len(self.trade_history),
            "daily_pnl": round(self.daily_pnl, 2),
            "total_realized_pnl": round(self.total_realized_pnl, 2),
            "total_pnl": round(self.total_realized_pnl + unrealized_pnl, 2),
            "positions": self.positions,
        }

    def _save(self, **extra):
        """Save portfolio to disk. Optional extra keys (e.g. unrealized_pnl from summary) for dashboard."""
        data = {
            "balance": self.balance,
            "positions": self.positions,
            "trade_history": self.trade_history[-1000:],
            "daily_pnl": self.daily_pnl,
            "daily_pnl_date": self.daily_pnl_date,
            "total_realized_pnl": self.total_realized_pnl,
        }
        data.update(extra)
        save_json(PAPER_PORTFOLIO_FILE, data)


# ---------------------------------------------------------------------------
# Live trading client
# ---------------------------------------------------------------------------
_FixedNegRiskClobClient = None  # lazy singleton: py-clob fix for neg_risk=False


def _get_fixed_neg_risk_clob_client_class():
    """Subclass ClobClient so PartialCreateOrderOptions(neg_risk=False) is honored.

    Upstream py_clob_client uses ``if options and options.neg_risk`` — in Python ``False``
    is dropped, so signing uses ``get_neg_risk()`` cache instead of the neg-risk exchange,
    and the API returns 400 **invalid signature**. This matches what worked before SDK
    behavior/regressions bit us.
    """
    global _FixedNegRiskClobClient
    if _FixedNegRiskClobClient is not None:
        return _FixedNegRiskClobClient
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import CreateOrderOptions
    from py_clob_client.utilities import price_valid

    class FixedNegRiskClobClient(ClobClient):
        def create_order(self, order_args, options=None):
            self.assert_level_1_auth()
            tick_size = self._ClobClient__resolve_tick_size(
                order_args.token_id,
                options.tick_size if options else None,
            )
            if not price_valid(order_args.price, tick_size):
                raise Exception(
                    "price ("
                    + str(order_args.price)
                    + "), min: "
                    + str(tick_size)
                    + " - max: "
                    + str(1 - float(tick_size))
                )
            neg_risk = (
                bool(options.neg_risk)
                if options is not None and getattr(options, "neg_risk", None) is not None
                else self.get_neg_risk(order_args.token_id)
            )
            fee_rate_bps = self._ClobClient__resolve_fee_rate(
                order_args.token_id, order_args.fee_rate_bps
            )
            order_args.fee_rate_bps = fee_rate_bps
            return self.builder.create_order(
                order_args,
                CreateOrderOptions(
                    tick_size=tick_size,
                    neg_risk=neg_risk,
                ),
            )

        def create_market_order(self, order_args, options=None):
            self.assert_level_1_auth()
            tick_size = self._ClobClient__resolve_tick_size(
                order_args.token_id,
                options.tick_size if options else None,
            )
            if order_args.price is None or order_args.price <= 0:
                order_args.price = self.calculate_market_price(
                    order_args.token_id,
                    order_args.side,
                    order_args.amount,
                    order_args.order_type,
                )
            if not price_valid(order_args.price, tick_size):
                raise Exception(
                    "price ("
                    + str(order_args.price)
                    + "), min: "
                    + str(tick_size)
                    + " - max: "
                    + str(1 - float(tick_size))
                )
            neg_risk = (
                bool(options.neg_risk)
                if options is not None and getattr(options, "neg_risk", None) is not None
                else self.get_neg_risk(order_args.token_id)
            )
            fee_rate_bps = self._ClobClient__resolve_fee_rate(
                order_args.token_id, order_args.fee_rate_bps
            )
            order_args.fee_rate_bps = fee_rate_bps
            return self.builder.create_market_order(
                order_args,
                CreateOrderOptions(
                    tick_size=tick_size,
                    neg_risk=neg_risk,
                ),
            )

    _FixedNegRiskClobClient = FixedNegRiskClobClient
    return FixedNegRiskClobClient


class LiveTrader:
    """Wraps the Polymarket CLOB client for real order execution."""

    def __init__(self):
        self.client = None
        self._initialized = False
        self._balance_cache = None
        self._balance_cache_time = 0

    def initialize(self):
        if self._initialized:
            return
        if not PRIVATE_KEY:
            raise RuntimeError("PRIVATE_KEY not set – cannot trade live")
        try:
            kwargs = {
                "host": CLOB_API,
                "key": PRIVATE_KEY,
                "chain_id": 137,
                "signature_type": SIGNATURE_TYPE,
            }
            if FUNDER_ADDRESS:
                kwargs["funder"] = FUNDER_ADDRESS
            _bk = (POLY_BUILDER_API_KEY or "").strip()
            _bs = (POLY_BUILDER_SECRET or "").strip()
            _bp = (POLY_BUILDER_PASSPHRASE or "").strip()
            if _bk and _bs and _bp:
                from py_builder_signing_sdk.config import BuilderConfig, BuilderApiKeyCreds
                kwargs["builder_config"] = BuilderConfig(
                    local_builder_creds=BuilderApiKeyCreds(key=_bk, secret=_bs, passphrase=_bp)
                )
                log.info("Live CLOB client: Builder (gasless) headers enabled")
            elif _bk or _bs or _bp:
                log.warning("POLY_BUILDER_* incomplete (need all three) — fix keys before live orders")
            elif not TEST_MODE:
                log.error("LIVE: missing POLY_BUILDER_* — should have failed at startup")
            else:
                log.debug("Paper: POLY_BUILDER_* unset (ok for paper)")
            ClientCls = _get_fixed_neg_risk_clob_client_class()
            self.client = ClientCls(**kwargs)
            self.client.set_api_creds(self.client.create_or_derive_api_creds())
            self._initialized = True
            log.info("Live CLOB client initialized (FixedNegRiskClobClient: neg_risk=False honored for EIP-712)")
        except Exception as e:
            log.error(f"Failed to initialize CLOB client: {e}")
            write_error_file(e, "LiveTrader.initialize")
            raise

    def _reinit_clob_client(self) -> None:
        """New ClobClient + Signer + L2 creds; clears py-clob neg_risk/tick caches on the old client.

        After FOK/neg_risk exhaustion, ``set_api_creds(create_or_derive_api_creds())`` alone can leave
        stale signer/SDK state (same symptom as a fresh process when keys are unchanged). Full reinit
        matches a cold start without restarting the bot process.
        """
        if not PRIVATE_KEY:
            raise RuntimeError("PRIVATE_KEY not set – cannot reinit live CLOB client")
        self._initialized = False
        self.client = None
        self.initialize()

    def _round_to_tick(self, price: float, tick_size: str) -> float:
        """Round price to market tick size (e.g. 0.01 -> 2 decimals)."""
        try:
            ts = float(tick_size) if tick_size else 0.01
            if ts <= 0:
                ts = 0.01
            decimals = len(str(ts).split(".")[-1].rstrip("0")) if "." in str(tick_size) else 2
            return round(round(price / ts) * ts, decimals)
        except (ValueError, TypeError):
            return round(price, 2)

    def _book_top_and_mid(self, token_id: str) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        """Best ask, best bid from CLOB book; mid = (ask+bid)/2 or /midpoint fallback."""
        best_ask = None
        best_bid = None
        try:
            self.initialize()
            if not self.client:
                return (None, None, None)
            book = self.client.get_order_book(token_id)
            if book is not None:
                asks = (book.asks or []) if hasattr(book, "asks") else []
                bids = (book.bids or []) if hasattr(book, "bids") else []
                if asks:
                    a0 = asks[0]
                    pa = getattr(a0, "price", None) or (
                        a0.get("price", 0) if isinstance(a0, dict) else (a0[0] if isinstance(a0, (list, tuple)) else 0)
                    )
                    if pa is not None and float(pa) > 0:
                        best_ask = float(pa)
                if bids:
                    b0 = bids[0]
                    pb = getattr(b0, "price", None) or (
                        b0.get("price", 0) if isinstance(b0, dict) else (b0[0] if isinstance(b0, (list, tuple)) else 0)
                    )
                    if pb is not None and float(pb) > 0:
                        best_bid = float(pb)
        except Exception as e:
            log.debug(f"book_top_and_mid: {e}")
        mid = None
        if best_ask and best_bid and best_ask > 0 and best_bid > 0:
            mid = (best_ask + best_bid) / 2.0
        if mid is None or mid <= 0:
            try:
                r = requests.get(
                    f"{CLOB_API}/midpoint",
                    params={"token_id": token_id},
                    timeout=min(API_TIMEOUT_SEC, 15),
                )
                if r.ok:
                    mid = float(r.json().get("mid") or 0)
            except Exception:
                pass
        return (best_ask, best_bid, mid if (mid and mid > 0) else None)

    def _get_neg_risk_sources(self, token_id: str, condition_id: Optional[str]) -> Tuple[bool, Optional[bool]]:
        """CLOB /neg-risk and Gamma negRisk (when condition_id known). Used to retry the *other* on invalid signature."""
        clob = False
        gnr: Optional[bool] = None
        try:
            self.initialize()
            if self.client:
                clob = bool(self.client.get_neg_risk(token_id))
        except Exception:
            pass
        cid = (condition_id or "").strip()
        if cid:
            try:
                resp = requests.get(
                    f"{GAMMA_API}/markets",
                    params={"condition_ids": cid},
                    timeout=min(API_TIMEOUT_SEC, 20),
                )
                if resp.ok:
                    gm = _gamma_market_by_condition_id(resp.json(), cid)
                    if gm:
                        gn = gm.get("negRisk")
                        if gn is None:
                            gn = gm.get("neg_risk")
                        if gn is not None:
                            gnr = bool(gn)
            except Exception:
                pass
        return clob, gnr

    def _fetch_order_options(
        self,
        token_id: str,
        condition_id: Optional[str] = None,
        force_neg_risk: Optional[bool] = None,
    ) -> "PartialCreateOrderOptions":
        """Fetch neg_risk and tick_size for token; return PartialCreateOrderOptions.

        **Important:** Do **not** write ``_ClobClient__neg_risk`` from the order book *before*
        ``get_neg_risk()`` — that would skip the CLOB ``/neg-risk`` HTTP call entirely (py_clob
        returns cached dict first) and often yields wrong EIP-712 domain → 400 invalid signature.
        Tick size still seeds from the book when present (liquidity display).

        When ``condition_id`` is set and **NEG_RISK_PREFER_GAMMA=true**, Gamma ``negRisk`` can override CLOB.
        Default (**NEG_RISK_PREFER_GAMMA=false**): use CLOB ``/neg-risk`` when they disagree (override with env).

        **Invalid signature:** ``place_market_order`` retries with **force_neg_risk** = the *other* side
        (Gamma if first used CLOB, and vice versa) before blind cache flips — fixes oscillation when only
        one source matches the signing domain.

        After invalid-signature retries we flip ``neg_risk``, clear caches, and refetch options.

        **FixedNegRiskClobClient** expects explicit ``neg_risk`` in options when we know the domain.
        Always return ``PartialCreateOrderOptions(neg_risk=<bool>, tick_size=...)`` — never rely on
        ``neg_risk=None`` for “false” (dataclass default), or signing can diverge from cache after retries.
        """
        from py_clob_client.clob_types import PartialCreateOrderOptions
        if force_neg_risk is not None:
            self.initialize()
            neg_risk = bool(force_neg_risk)
            tick_size = "0.01"
            try:
                book = self.client.get_order_book(token_id)
                ts_d = getattr(self.client, "_ClobClient__tick_sizes", None)
                if isinstance(ts_d, dict) and book is not None and getattr(book, "tick_size", None):
                    ts_d[token_id] = str(book.tick_size)
                tick_size = str(self.client.get_tick_size(token_id) or "0.01")
            except Exception as e:
                log.debug("Fetch tick_size for force_neg_risk %s...: %s", token_id[:16], e)
            try:
                nr_d = getattr(self.client, "_ClobClient__neg_risk", None)
                if isinstance(nr_d, dict):
                    nr_d[token_id] = neg_risk
            except Exception:
                pass
            return PartialCreateOrderOptions(neg_risk=bool(neg_risk), tick_size=tick_size)
        neg_risk = False
        tick_size = "0.01"
        try:
            book = self.client.get_order_book(token_id)
            if book is not None:
                # Tick size from book: helps minimum tick without extra round-trip.
                # Do NOT pre-seed neg_risk from book — py_clob get_neg_risk() returns cache first
                # and would never call /neg-risk, breaking signing for many markets.
                ts_d = getattr(self.client, "_ClobClient__tick_sizes", None)
                if isinstance(ts_d, dict) and getattr(book, "tick_size", None):
                    ts_d[token_id] = str(book.tick_size)
                log.debug(
                    "Order book %s... neg_risk=%s tick_size=%s",
                    token_id[:16],
                    getattr(book, "neg_risk", None),
                    getattr(book, "tick_size", None),
                )
            neg_risk = bool(self.client.get_neg_risk(token_id))
            tick_size = str(self.client.get_tick_size(token_id) or "0.01")
            cid = (condition_id or "").strip()
            if cid:
                try:
                    resp = requests.get(
                        f"{GAMMA_API}/markets",
                        params={"condition_ids": cid},
                        timeout=min(API_TIMEOUT_SEC, 20),
                    )
                    if resp.ok:
                        gm = _gamma_market_by_condition_id(resp.json(), cid)
                        if gm:
                            gn = gm.get("negRisk")
                            if gn is None:
                                gn = gm.get("neg_risk")
                            if gn is not None:
                                gnr = bool(gn)
                                if gnr != neg_risk:
                                    if NEG_RISK_PREFER_GAMMA:
                                        log.warning(
                                            "neg_risk: CLOB=%s vs Gamma=%s (token %s...) — using Gamma "
                                            "(NEG_RISK_PREFER_GAMMA=true)",
                                            neg_risk,
                                            gnr,
                                            token_id[:16],
                                        )
                                        neg_risk = gnr
                                    else:
                                        log.warning(
                                            "neg_risk: CLOB=%s vs Gamma=%s (token %s...) — first attempt uses CLOB; "
                                            "on invalid signature we retry with Gamma (set NEG_RISK_PREFER_GAMMA=true to prefer Gamma first)",
                                            neg_risk,
                                            gnr,
                                            token_id[:16],
                                        )
                except Exception as ex:
                    log.debug("Gamma neg_risk lookup: %s", ex)
        except Exception as e:
            log.debug(f"Fetch neg_risk/tick_size for {token_id[:16]}...: {e}, using defaults")
        try:
            nr_d = getattr(self.client, "_ClobClient__neg_risk", None)
            if isinstance(nr_d, dict):
                nr_d[token_id] = bool(neg_risk)
        except Exception:
            pass
        return PartialCreateOrderOptions(neg_risk=bool(neg_risk), tick_size=tick_size)

    def _flip_clob_neg_risk_cache(self, token_id: str) -> bool:
        """Flip CLOB neg_risk cache for token. Wrong neg_risk → wrong exchange contract → API 'invalid signature'."""
        self.initialize()
        if not self.client:
            return False
        try:
            nr = self.client.get_neg_risk(token_id)
        except Exception as ex:
            log.debug(f"get_neg_risk before flip: {ex}")
            return False
        d = getattr(self.client, "_ClobClient__neg_risk", None)
        if not isinstance(d, dict):
            return False
        d[token_id] = not nr
        log.warning(
            f"CLOB neg_risk cache flipped for token {token_id[:20]}... : {nr} → {not nr} (retry after invalid signature)"
        )
        return True

    def _clear_neg_risk_cache(self, token_id: str) -> None:
        """Drop cached neg_risk so get_neg_risk() re-fetches from API (avoids stale wrong contract)."""
        self.initialize()
        if not self.client:
            return
        d = getattr(self.client, "_ClobClient__neg_risk", None)
        if isinstance(d, dict) and token_id in d:
            del d[token_id]
            log.warning(f"CLOB neg_risk cache cleared for token {token_id[:20]}... (refetch from API)")

    def _clear_tick_size_cache(self, token_id: str) -> None:
        """Drop cached tick size so get_tick_size() re-fetches (rare bad signature from tick mismatch)."""
        self.initialize()
        if not self.client:
            return
        d = getattr(self.client, "_ClobClient__tick_sizes", None)
        if isinstance(d, dict) and token_id in d:
            del d[token_id]
            log.warning(f"CLOB tick_size cache cleared for token {token_id[:20]}... (refetch from API)")

    def _try_balance_sdk(self, now: float) -> Optional[float]:
        """USDC collateral via CLOB get_balance_allowance (matches Polymarket tradable balance).
        Updates _balance_cache only when balance >= $0.01 so we never cache a stale $0 and skip RPC.
        """
        if not BALANCE_USE_SDK_FALLBACK:
            return None
        try:
            self.initialize()
            if not self.client:
                return None
            from py_clob_client.clob_types import BalanceAllowanceParams, AssetType
            # signature_type=-1 → ClobClient uses builder.sig_type (must match client init)
            params = BalanceAllowanceParams(
                asset_type=AssetType.COLLATERAL,
                signature_type=-1,
            )
            # Sync on-chain → CLOB before read; stale reads often show $0 until this runs (see check_live_wallet.py)
            try:
                self.client.update_balance_allowance(params)
            except Exception as ex:
                log.debug("update_balance_allowance(COLLATERAL) before balance read: %s", ex)
            resp = self.client.get_balance_allowance(params)
            raw = resp.get("balance", "0")
            try:
                bal = float(int(str(raw))) / 1e6
            except (ValueError, TypeError):
                bal = float(raw) / 1e6
            bal = max(0.0, bal)
            # First read is often $0 until update_balance_allowance syncs — avoid alarming Fly logs; second pass usually correct.
            if bal >= 0.01:
                log.info("USDC balance via CLOB SDK (collateral): $%.2f", bal)
            else:
                log.debug("USDC balance via CLOB SDK (collateral): $%.2f (may be stale before cross-check)", bal)
            self._balance_cache = bal
            self._balance_cache_time = now
            return bal
        except Exception as ex:
            log.warning("CLOB SDK balance read failed: %s", ex)
            return None

    def place_market_order(
        self,
        token_id: str,
        side: str,
        size: float,
        price: float,
        condition_id: Optional[str] = None,
    ) -> dict:
        self.initialize()
        from py_clob_client.order_builder.constants import BUY, SELL
        order_side = BUY if side == "BUY" else SELL

        clob_nr, gamma_nr = self._get_neg_risk_sources(token_id, condition_id)
        opts = self._fetch_order_options(token_id, condition_id)
        tick_size = getattr(opts, "tick_size", "0.01") or "0.01"
        ts = float(tick_size) if tick_size else 0.01
        if ts <= 0:
            ts = 0.01

        best_ask, best_bid, mid = self._book_top_and_mid(token_id)
        sell_slippage = SLIPPAGE_TOLERANCE_SELL if SLIPPAGE_TOLERANCE_SELL > 0 else SLIPPAGE_TOLERANCE
        slip_buy = min(price + SLIPPAGE_TOLERANCE, 0.99)
        ref_sell = max(price - sell_slippage, 0.01)

        buy_price_chain: Optional[list[float]] = None
        limit_price = 0.5
        # Never exceed MAX_PRICE on live limits (matches passes_risk_checks / STOP_LOSS_ANALYSIS cap); avoids 0.99 when MAX_PRICE=0.95.
        _buy_max = min(0.99, MAX_PRICE) if MAX_PRICE > 0 else 0.99

        if side == "BUY":
            slip_buy = min(slip_buy, _buy_max)
            raw_candidates: list[float] = []
            if BUY_USE_BEST_ASK and best_ask and best_ask > 0:
                raw_candidates.append(min(best_ask + BUY_TICKS_ABOVE_ASK * ts, _buy_max))
            else:
                if BUY_TRY_MARKET_FIRST and best_ask and best_ask > 0:
                    raw_candidates.append(min(best_ask + BUY_TICKS_ABOVE_ASK * ts, _buy_max))
                if BUY_TICKS_ABOVE_BID > 0 and best_bid and best_bid > 0:
                    raw_candidates.append(min(best_bid + BUY_TICKS_ABOVE_BID * ts, _buy_max))
            raw_candidates.append(slip_buy)
            seen_r = set()
            chain: list[float] = []
            for r in raw_candidates:
                if r <= 0:
                    continue
                rk = round(r, 6)
                if rk in seen_r:
                    continue
                seen_r.add(rk)
                lp = self._round_to_tick(min(max(r, 0.01), _buy_max), tick_size)
                lp = min(max(lp, 0.01), _buy_max)
                chain.append(lp)
            buy_price_chain = chain or [self._round_to_tick(slip_buy, tick_size)]
            limit_price = buy_price_chain[0]
            log.debug(
                "LIVE BUY price chain (ticks=%s ask=%s bid=%s mid=%s): %s",
                tick_size,
                best_ask,
                best_bid,
                mid,
                buy_price_chain,
            )
        else:
            raw_price = ref_sell
            if SELL_USE_BEST_BID and best_bid and best_bid > 0:
                use_bid = True
                if SELL_MIN_BID_VS_MID > 0 and mid and mid > 0:
                    ratio = best_bid / mid
                    if ratio < SELL_MIN_BID_VS_MID:
                        use_bid = False
                        log.warning(
                            "SELL: best_bid %.4f vs mid %.4f (ratio %.2f < SELL_MIN_BID_VS_MID=%.2f) — "
                            "using reference − slippage, not bid",
                            best_bid,
                            mid,
                            ratio,
                            SELL_MIN_BID_VS_MID,
                        )
                if use_bid:
                    raw_price = max(best_bid - SELL_TICKS_BELOW_BID * ts, 0.01)
                    log.debug("SELL using book bid %.4f (ticks below %d)", best_bid, SELL_TICKS_BELOW_BID)
            raw_price = max(raw_price, 0.01)
            limit_price = self._round_to_tick(raw_price, tick_size)
            limit_price = min(max(limit_price, 0.01), 0.99)

        def _is_invalid_signature_error(exc: BaseException) -> bool:
            """Match 400 invalid signature even when py-clob nests error_message dict (str(exc) alone can miss it)."""
            parts: list[str] = [str(exc)]
            em = getattr(exc, "error_message", None)
            if em is not None:
                parts.append(str(em))
                if isinstance(em, dict):
                    parts.append(str(em.get("error", "")))
            blob = " ".join(parts).lower()
            return "invalid signature" in blob or (
                "signature" in blob and ("invalid" in blob or "verify" in blob or "verification" in blob)
            )

        def _do_place():
            if side == "SELL":
                try:
                    from py_clob_client.clob_types import BalanceAllowanceParams, AssetType
                    self.client.update_balance_allowance(
                        BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=token_id)
                    )
                except Exception as e:
                    log.debug(f"update_balance_allowance before SELL: {e}")
            if side == "SELL":
                # Limit @ limit_price + FAK (same signing path as BUY: create_order → post_order).
                # MarketOrderArgs + create_market_order hit invalid signature on some illiquid/neg-risk markets; limit+FAK matches engine.
                from py_clob_client.clob_types import OrderType, OrderArgs
                try:
                    order_args = OrderArgs(token_id=token_id, price=limit_price, size=size, side=order_side)
                    signed = self.client.create_order(order_args, opts)
                    return self.client.post_order(signed, OrderType.FAK)
                except Exception as fak_err:
                    if "no orders found to match" in str(fak_err).lower() or "couldn't be fully filled" in str(fak_err).lower():
                        # Fallback: limit order one tick below current limit to undercut and fill
                        fallback_price = self._round_to_tick(max(limit_price - float(tick_size), 0.01), tick_size)
                        fallback_price = max(fallback_price, 0.01)
                        order_args = OrderArgs(token_id=token_id, price=fallback_price, size=size, side=order_side)
                        log.info(f"LIVE SELL: FAK failed, used limit fallback @ {fallback_price}")
                        return self.client.create_and_post_order(order_args, opts)
                    else:
                        raise
            else:
                from py_clob_client.clob_types import OrderArgs
                order_args = OrderArgs(token_id=token_id, price=limit_price, size=size, side=order_side)
                return self.client.create_and_post_order(order_args, opts)

        try:
            resp = None
            for attempt in range(API_RETRIES):
                try:
                    # Wrong neg_risk → wrong exchange contract → 400 invalid signature. Retry with flip / API refetch.
                    # Must set opts via _fetch_order_options after cache changes: PartialCreateOrderOptions(tick_size=...)
                    # alone omits neg_risk; py_clob_client then falls back to get_neg_risk() but one retry path was brittle.
                    max_sig = 4
                    sig_i = 0
                    tried_alternate = False
                    while sig_i < max_sig:
                        try:
                            if side == "BUY" and buy_price_chain:
                                resp = None
                                chain_err: Optional[BaseException] = None
                                for lp in buy_price_chain:
                                    limit_price = lp
                                    try:
                                        resp = _do_place()
                                        break
                                    except Exception as e:
                                        if _is_invalid_signature_error(e):
                                            raise
                                        chain_err = e
                                        if lp == buy_price_chain[-1]:
                                            raise
                                        log.warning(
                                            "LIVE BUY: limit %.3f failed (%s); trying next price in chain…",
                                            lp,
                                            e,
                                        )
                                if resp is None and chain_err is not None:
                                    raise chain_err
                            else:
                                resp = _do_place()
                            break
                        except Exception as e:
                            if not _is_invalid_signature_error(e):
                                raise
                            # First retry: explicit neg_risk — BUY and SELL both use this loop (same _do_place signing path).
                            # Previously we only ran this when Gamma≠CLOB; if Gamma was missing or matched CLOB, we never tried
                            # the opposite domain before cache flips (so it looked "fixed" in theory but failed in production).
                            if not tried_alternate:
                                tried_alternate = True
                                if gamma_nr is not None and clob_nr != gamma_nr:
                                    alt = gamma_nr if not NEG_RISK_PREFER_GAMMA else clob_nr
                                    why = "CLOB≠Gamma (other source)"
                                else:
                                    alt = not clob_nr
                                    why = "invert CLOB (no Gamma row or CLOB==Gamma)"
                                opts = self._fetch_order_options(
                                    token_id, condition_id, force_neg_risk=alt
                                )
                                tick_size = getattr(opts, "tick_size", "0.01") or "0.01"
                                ts = float(tick_size) if tick_size else 0.01
                                if ts <= 0:
                                    ts = 0.01
                                log.warning(
                                    "LIVE ORDER: invalid signature — retry neg_risk=%s (%s) CLOB=%s Gamma=%s prefer_gamma=%s",
                                    alt,
                                    why,
                                    clob_nr,
                                    gamma_nr,
                                    NEG_RISK_PREFER_GAMMA,
                                )
                                continue
                            if sig_i >= max_sig - 1:
                                # Primary SELL is limit+FAK (create_order); last resort tries explicit create_order + FOK/FAK.
                                # Last resort: explicit create_order + post_order + fresh opts (gasless Builder unchanged).
                                # When CLOB≠Gamma, try both domains — refetch-only opts bias toward CLOB and kept failing.
                                from py_clob_client.clob_types import (
                                    BalanceAllowanceParams,
                                    AssetType,
                                    OrderArgs,
                                    OrderType,
                                )
                                # When CLOB≠Gamma: try **CLOB first** (/neg-risk = exchange domain), then Gamma metadata.
                                # (Previously Gamma-first could match FOK order to the wrong domain for some markets.)
                                if gamma_nr is not None and clob_nr != gamma_nr:
                                    fok_fr_list = [clob_nr, gamma_nr]
                                else:
                                    fok_fr_list = [False, True]
                                seen_fok: set[bool] = set()
                                fok_fr_dedup: list[bool] = []
                                for _fr in fok_fr_list:
                                    if _fr not in seen_fok:
                                        seen_fok.add(_fr)
                                        fok_fr_dedup.append(_fr)
                                fok_fr_list = fok_fr_dedup
                                last_fok_err: Optional[BaseException] = None
                                fok_resp = None
                                for fok_fr in fok_fr_list:
                                    opts = self._fetch_order_options(
                                        token_id, condition_id, force_neg_risk=fok_fr
                                    )
                                    try:
                                        if side == "SELL":
                                            self.client.update_balance_allowance(
                                                BalanceAllowanceParams(
                                                    asset_type=AssetType.CONDITIONAL,
                                                    token_id=token_id,
                                                )
                                            )
                                        else:
                                            self.client.update_balance_allowance(
                                                BalanceAllowanceParams(
                                                    asset_type=AssetType.COLLATERAL,
                                                    signature_type=-1,
                                                )
                                            )
                                        order_args = OrderArgs(
                                            token_id=token_id,
                                            price=limit_price,
                                            size=size,
                                            side=order_side,
                                        )
                                        ord_signed = self.client.create_order(order_args, opts)
                                        # SELL primary uses FAK; BUY last-resort uses FOK (fill-or-kill).
                                        _post_ot = OrderType.FAK if side == "SELL" else OrderType.FOK
                                        fok_resp = self.client.post_order(ord_signed, _post_ot)
                                        log.info(
                                            "LIVE %s: limit %s succeeded after invalid-signature retries (neg_risk=%s)",
                                            side,
                                            _post_ot.name if hasattr(_post_ot, "name") else str(_post_ot),
                                            fok_fr,
                                        )
                                        break
                                    except Exception as fok_err:
                                        last_fok_err = fok_err
                                        log.warning(
                                            "LIVE %s: limit aggressive post failed (neg_risk=%s): %s",
                                            side,
                                            fok_fr,
                                            fok_err,
                                        )
                                if fok_resp is not None:
                                    resp = fok_resp
                                    break
                                if last_fok_err is not None:
                                    log.warning(
                                        "LIVE %s: limit fallback failed after all neg_risk variants: %s",
                                        side,
                                        last_fok_err,
                                    )
                                # Stale SDK/L2: full CLOB reinit (not only set_api_creds), then retry _do_place with
                                # **explicit** neg_risk (do NOT call _fetch_order_options without force — that reapplies
                                # NEG_RISK_PREFER_GAMMA and repeats the same wrong EIP-712 domain when CLOB≠Gamma).
                                try:
                                    log.warning(
                                        "LIVE %s: reinitializing CLOB client + L2 creds, retry _do_place per neg_risk value",
                                        side,
                                    )
                                    self._reinit_clob_client()
                                    if gamma_nr is not None and clob_nr != gamma_nr:
                                        refresh_fr_list = [clob_nr, gamma_nr]
                                    else:
                                        refresh_fr_list = []
                                        _seen = set()
                                        for _r in (False, True):
                                            if _r not in _seen:
                                                _seen.add(_r)
                                                refresh_fr_list.append(_r)
                                    last_refresh_err: Optional[BaseException] = None
                                    resp = None
                                    for fr in refresh_fr_list:
                                        try:
                                            opts = self._fetch_order_options(
                                                token_id, condition_id, force_neg_risk=fr
                                            )
                                            resp = _do_place()
                                            log.info(
                                                "LIVE %s: order succeeded after CLOB reinit (neg_risk=%s)",
                                                side,
                                                fr,
                                            )
                                            break
                                        except Exception as re_e:
                                            last_refresh_err = re_e
                                            if not _is_invalid_signature_error(re_e):
                                                raise
                                            log.warning(
                                                "LIVE %s: reinit retry neg_risk=%s failed: %s",
                                                side,
                                                fr,
                                                re_e,
                                            )
                                    if resp is not None:
                                        break
                                    if last_refresh_err is not None:
                                        if last_fok_err is not None:
                                            raise last_fok_err from last_refresh_err
                                        raise last_refresh_err
                                except Exception as cred_e:
                                    if last_fok_err is not None:
                                        raise last_fok_err from cred_e
                                    raise cred_e
                            sig_i += 1
                            if sig_i == 1:
                                self._flip_clob_neg_risk_cache(token_id)
                            elif sig_i == 2:
                                # Clearing neg_risk refetches CLOB /neg-risk and overwrites a Gamma-correct cache → 400 again.
                                if gamma_nr is not None and clob_nr != gamma_nr:
                                    log.warning(
                                        "LIVE ORDER: invalid signature — skip clearing neg_risk cache "
                                        "(CLOB≠Gamma; refetch would re-bias to CLOB)"
                                    )
                                else:
                                    self._clear_neg_risk_cache(token_id)
                                self._clear_tick_size_cache(token_id)
                            elif sig_i == 3:
                                self._flip_clob_neg_risk_cache(token_id)
                            opts = self._fetch_order_options(token_id, condition_id)
                            nr = None
                            try:
                                nr = self.client.get_neg_risk(token_id)
                            except Exception:
                                pass
                            log.warning(
                                "LIVE ORDER: invalid signature — retry %d/%d after neg_risk adjust (neg_risk=%s)",
                                sig_i, max_sig - 1, nr,
                            )
                    break
                except Exception as e:
                    err_str = str(e).lower()
                    if attempt < API_RETRIES - 1 and (
                        "429" in err_str or "425" in err_str
                        or "too many requests" in err_str
                        or "matching engine" in err_str or "rate limit" in err_str
                    ):
                        backoff = API_BACKOFF_BASE_SEC ** (attempt + 1)
                        log.warning(f"Order retry in {backoff}s (attempt {attempt + 1}/{API_RETRIES}): {e}")
                        time.sleep(backoff)
                    else:
                        raise
            if resp is None:
                raise RuntimeError("Order placement failed after retries")
            log.info(f"LIVE ORDER: {side} {size} @ {limit_price} | resp={resp}")
            # Parse filled amount and fill price for partial-fill tracking and slippage
            filled_size = size
            fill_price = None
            if isinstance(resp, dict) and resp.get("status") == "matched":
                try:

                    def _amt(raw):
                        """CLOB sometimes returns 6-decimal integers; sometimes human decimals (e.g. '9.9' shares)."""
                        if raw is None or raw == "":
                            return None
                        x = float(raw)
                        return x / 1e6 if x >= 1e6 else x

                    ma = _amt(resp.get("makingAmount"))
                    ta = _amt(resp.get("takingAmount"))
                    # BUY: receive shares (taking), pay USDC (making). SELL: sell shares (making), receive USDC (taking).
                    if side == "BUY" and ta is not None and ta > 0:
                        filled_size = min(float(ta), size)
                        if ma is not None and ma > 0:
                            fill_price = float(ma) / float(ta)
                    elif side == "SELL" and ma is not None and ma > 0:
                        filled_size = min(float(ma), size)
                        if ta is not None and ta > 0:
                            fill_price = float(ta) / float(ma)
                    else:
                        # Fallback: legacy single-field parse
                        raw = resp.get("makingAmount") or resp.get("takingAmount") or 0
                        if raw:
                            fs = _amt(raw)
                            if fs is not None:
                                filled_size = min(max(float(fs), 0), size)
                    if abs(filled_size - size) > 0.001:
                        log.info(f"  LIVE partial fill: {filled_size:.2f} / {size:.2f} shares")
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
            elif isinstance(resp, dict) and resp.get("status") == "live":
                filled_size = 0.0  # Order resting; sync will correct when it fills
            return {"success": True, "response": resp, "filled_size": filled_size, "fill_price": fill_price}
        except Exception as e:
            log.error(f"LIVE ORDER FAILED: {e}")
            if not TEST_MODE and _is_invalid_signature_error(e):
                try:
                    # Gasless LIVE: Builder HMAC ≠ EIP-712 order signature. 400 invalid signature is usually
                    # wrong neg_risk exchange domain / tick / SDK path — not "wrong POLY_BUILDER_*" (that tends to 401).
                    log.error(
                        "LIVE invalid signature: EIP-712 order verify failed (gasless Builder is on). "
                        "See docs/GASLESS_REFERENCE.md — do not assume wrong keys first; check neg_risk/CLOB vs Gamma."
                    )
                    sa = self.client.get_address() if self.client else None
                    _bk = (POLY_BUILDER_API_KEY or "").strip()
                    _bs = (POLY_BUILDER_SECRET or "").strip()
                    _bp = (POLY_BUILDER_PASSPHRASE or "").strip()
                    log.error(
                        "LIVE invalid signature context: SIGNATURE_TYPE=%s token=%s... condition_id=%s... "
                        "signer=%s funder=%s builder=%s limit_price=%s",
                        SIGNATURE_TYPE,
                        (token_id or "")[:20],
                        (condition_id or "")[:16],
                        (sa or "")[:14] + "…" if sa else "",
                        ((FUNDER_ADDRESS or "").strip()[:14] + "…") if (FUNDER_ADDRESS or "").strip() else "(empty)",
                        bool(_bk and _bs and _bp),
                        limit_price,
                    )
                    # Public contract addresses — shows which EIP-712 domain py-clob used for each neg_risk bool.
                    try:
                        from py_clob_client.config import get_contract_config as _gcc

                        for _nr in (False, True):
                            _cfg = _gcc(137, _nr)
                            log.error(
                                "LIVE invalid signature: py-clob EIP-712 exchange neg_risk=%s → %s",
                                _nr,
                                getattr(_cfg, "exchange", "?"),
                            )
                    except Exception:
                        pass
                except Exception:
                    pass
            write_error_file(e, f"place_market_order token={token_id} side={side} size={size} price={price}")
            return {"success": False, "reason": str(e)}

    def get_balance(self) -> float:
        """Get USDC balance (cached for BALANCE_CHECK_INTERVAL seconds).
        When BALANCE_USE_SDK_FALLBACK: CLOB collateral first (matches Polymarket UI / tradable balance).
        On-chain USDC.e balanceOf(FUNDER) is often $0 for proxy wallets while CLOB holds funds.
        Otherwise: Polygon RPC balanceOf, then CLOB SDK if RPC fails.
        Falls back to cached value or high dummy if both fail.
        """
        now = time.time()
        # Only short-circuit when we have a meaningful balance; never reuse a cached $0 for the full interval (CLOB/RPC can be stale until sync).
        if (
            self._balance_cache is not None
            and self._balance_cache >= 0.01
            and now - self._balance_cache_time < BALANCE_CHECK_INTERVAL
        ):
            return self._balance_cache
        try:
            self.initialize()
            # Tradable balance is CLOB collateral. Do not trust SDK==$0 alone (stale until update_balance_allowance); fall through to RPC.
            if BALANCE_USE_SDK_FALLBACK:
                sdk_first = self._try_balance_sdk(now)
                if sdk_first is not None and sdk_first >= 0.01:
                    return sdk_first
                if sdk_first is not None and sdk_first < 0.01:
                    log.debug(
                        "CLOB collateral read $%.2f — cross-checking Polygon / second SDK pass (proxy: first read often stale $0)",
                        sdk_first,
                    )
            try:
                from web3 import Web3
            except ImportError:
                log.warning("web3 package not installed – cannot check on-chain balance via RPC. "
                            "Install with: pip install web3 (or rely on CLOB SDK fallback).")
                sdk_bal = self._try_balance_sdk(now)
                if sdk_bal is not None and sdk_bal >= 0.01:
                    return sdk_bal
                return self._balance_cache if self._balance_cache is not None else 999999
            # use web3 to check on-chain USDC balance; try POLYGON_RPC_URL then fallback chain
            rpc_urls = [POLYGON_RPC_URL] if POLYGON_RPC_URL else POLYGON_RPC_FALLBACKS
            last_err = None
            for rpc_url in rpc_urls:
                if not rpc_url:
                    continue
                for attempt in range(2):
                    try:
                        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 20}))
                        usdc_address = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
                        usdc_abi = [{"constant": True, "inputs": [{"name": "_owner", "type": "address"}],
                                     "name": "balanceOf", "outputs": [{"name": "balance", "type": "uint256"}],
                                     "type": "function"}]
                        wallet = FUNDER_ADDRESS or w3.eth.account.from_key(PRIVATE_KEY).address
                        contract = w3.eth.contract(address=Web3.to_checksum_address(usdc_address), abi=usdc_abi)
                        raw = contract.functions.balanceOf(Web3.to_checksum_address(wallet)).call()
                        balance = raw / 1e6  # USDC has 6 decimals
                        # RPC $0 while CLOB may hold funds — second SDK pass after on-chain attempt
                        if BALANCE_USE_SDK_FALLBACK and balance < 0.01:
                            sdk_bal = self._try_balance_sdk(now)
                            if sdk_bal is not None and sdk_bal >= 0.01:
                                return sdk_bal
                        self._balance_cache = balance
                        self._balance_cache_time = now
                        return balance
                    except Exception as e:
                        last_err = e
                        if attempt == 0:
                            time.sleep(0.35)
                        continue
            sdk_bal = self._try_balance_sdk(now)
            if sdk_bal is not None:
                return sdk_bal
            if last_err:
                raise last_err
            return 0.0
        except Exception as e:
            log.warning(f"Balance check failed: {e}")
            sdk_bal = self._try_balance_sdk(now)
            if sdk_bal is not None:
                return sdk_bal
            fallback = self._balance_cache if self._balance_cache is not None else 999999
            if not TEST_MODE:
                log.warning("LIVE mode: using cached/fallback balance (RPC + CLOB SDK both failed). Check POLYGON_RPC_URL and API creds.")
            return fallback

    def get_last_successful_balance_time(self) -> Optional[float]:
        """Return timestamp of last successful balance read, or None if never read successfully (for BALANCE_STALE_PAUSE)."""
        if self._balance_cache is not None:
            return self._balance_cache_time
        return None

    def get_wallet_address(self) -> str:
        """Get the wallet address for position sync."""
        if FUNDER_ADDRESS:
            return FUNDER_ADDRESS
        if PRIVATE_KEY:
            try:
                from web3 import Web3
                return Web3().eth.account.from_key(PRIVATE_KEY).address
            except Exception:
                pass
        return ""

    def transfer_usdc(self, to_address: str, amount_usdc: float) -> bool:
        """Transfer USDC to another Polygon address. EOA (SIGNATURE_TYPE=0) only.
        Returns True on success, False on failure.
        """
        if SIGNATURE_TYPE != 0:
            log.warning("Profit withdrawal: USDC transfer requires EOA (SIGNATURE_TYPE=0); proxy/Safe not supported")
            return False
        to_address = (to_address or "").strip()
        if not to_address or not to_address.startswith("0x") or len(to_address) != 42:
            log.warning("Profit withdrawal: invalid destination address")
            return False
        if amount_usdc <= 0:
            return False
        try:
            from web3 import Web3
            self.initialize()
            rpc_urls = [POLYGON_RPC_URL] if POLYGON_RPC_URL else POLYGON_RPC_FALLBACKS
            for rpc_url in rpc_urls:
                if not rpc_url:
                    continue
                try:
                    w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 30}))
                    usdc_address = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
                    abi = [
                        {"constant": True, "inputs": [{"name": "_owner", "type": "address"}],
                         "name": "balanceOf", "outputs": [{"name": "balance", "type": "uint256"}], "type": "function"},
                        {"constant": False, "inputs": [{"name": "_to", "type": "address"}, {"name": "_value", "type": "uint256"}],
                         "name": "transfer", "outputs": [{"name": "", "type": "bool"}], "type": "function"},
                    ]
                    contract = w3.eth.contract(address=Web3.to_checksum_address(usdc_address), abi=abi)
                    account = w3.eth.account.from_key(PRIVATE_KEY)
                    wallet = FUNDER_ADDRESS or account.address
                    if wallet.lower() != account.address.lower():
                        log.warning("Profit withdrawal: PRIVATE_KEY address does not match FUNDER_ADDRESS; EOA required")
                    amount_raw = int(round(amount_usdc * 1e6))
                    tx = contract.functions.transfer(Web3.to_checksum_address(to_address), amount_raw).build_transaction({
                        "from": Web3.to_checksum_address(account.address),
                        "gas": 100000,
                        "nonce": w3.eth.get_transaction_count(Web3.to_checksum_address(account.address)),
                    })
                    signed = account.sign_transaction(tx)
                    tx_hash = w3.eth.send_raw_transaction(signed.rawTransaction)
                    tx_hex = tx_hash.hex()
                    log.info(f"Profit withdrawal: sent ${amount_usdc:.2f} USDC to {to_address[:10]}...{to_address[-4:]} | tx={tx_hex[:18]}...")
                    self._balance_cache = None  # invalidate cache
                    return True
                except Exception as e:
                    log.debug(f"Profit transfer RPC attempt failed: {e}")
                    continue
            log.error("Profit withdrawal: all RPC attempts failed")
            return False
        except Exception as e:
            log.error(f"Profit withdrawal transfer failed: {e}")
            write_error_file(e, "profit_withdrawal_transfer")
            return False


# ---------------------------------------------------------------------------
# Position Sync — reconcile on-chain positions with bot's internal state
# ---------------------------------------------------------------------------
def _build_chain_keys_and_token_ids(open_positions: list) -> Tuple[set, set]:
    """From Data API open positions (size > 0), build key set and token id set."""
    chain_keys = set()
    chain_token_ids = set()
    for pos in open_positions:
        cid = pos.get("conditionId", "")
        outcome = pos.get("outcome", pos.get("title", "?"))
        chain_keys.add(f"{cid}_{outcome}")
        tid = pos.get("asset", "") or pos.get("tokenId", "")
        if tid:
            chain_token_ids.add(str(tid))
    return chain_keys, chain_token_ids


def remove_stale_paper_positions(paper: "PaperPortfolio", chain_keys: set, chain_token_ids: set) -> int:
    """
    Remove paper rows that are not in the wallet's open position set.
    Match by (condition_id, outcome) key OR by token_id so outcome-string mismatches don't leave ghosts.
    """
    removed = 0
    for key in list(paper.positions.keys()):
        pos = paper.positions[key]
        tid = (pos.get("token_id") or "").strip()
        if key in chain_keys:
            continue
        if tid and tid in chain_token_ids:
            continue
        if tid and tid not in chain_token_ids:
            log.warning(
                f"  GONE: {pos.get('title', '?')} ({pos.get('outcome', '?')}) "
                f"— token not in open positions (already sold / stale) → removing from paper"
            )
            del paper.positions[key]
            removed += 1
            continue
        log.warning(
            f"  GONE: {pos.get('title', '?')} ({pos.get('outcome', '?')}) "
            f"— in paper but not on chain → removing"
        )
        del paper.positions[key]
        removed += 1
    return removed


def reconcile_paper_positions_with_chain(data_api: "PolymarketDataAPI", paper: "PaperPortfolio", wallet: str) -> int:
    """Single /positions fetch; drop paper rows that are not open on-chain. Returns number removed."""
    on_chain = data_api.get_user_positions(wallet)
    open_positions: list = []
    if on_chain:
        for pos in on_chain:
            if float(pos.get("size", 0) or 0) > 0:
                open_positions.append(pos)
    chain_keys, chain_token_ids = _build_chain_keys_and_token_ids(open_positions)
    removed = remove_stale_paper_positions(paper, chain_keys, chain_token_ids)
    if removed:
        paper._save()
    return removed


def sync_positions_on_startup(data_api: 'PolymarketDataAPI', paper: 'PaperPortfolio',
                               live_trader: Optional['LiveTrader'] = None) -> None:
    """
    On startup, fetch actual positions from Polymarket API and reconcile
    with the bot's internal state. This handles:
    - Bot restarts (positions should match)
    - Manual trades done outside the bot
    - Crashed mid-trade
    """
    if TEST_MODE:
        log.info("Position sync: PAPER mode – using saved portfolio (no on-chain sync)")
        pos_count = len(paper.positions)
        if pos_count > 0:
            log.info(f"  Loaded {pos_count} saved positions from paper_portfolio.json")
        return

    if not live_trader:
        log.warning("Position sync: no live trader – skipping")
        return

    wallet = live_trader.get_wallet_address() or ""
    if not wallet:
        log.warning("Position sync: no wallet address – skipping")
        return

    # LIVE: always sync paper.balance from wallet USDC on startup (even if POSITION_SYNC_ENABLED=false).
    # Previously balance lived only after the POSITION_SYNC gate, so disabling sync skipped wallet totals.
    try:
        on_chain_usdc = live_trader.get_balance()
        if on_chain_usdc is not None and on_chain_usdc >= 0:
            old_bal = paper.balance
            paper.balance = round(on_chain_usdc, 2)
            if abs(old_bal - paper.balance) > 0.01:
                log.info(
                    "LIVE startup: portfolio balance ← wallet USDC $%.2f (was $%.2f)",
                    paper.balance,
                    old_bal,
                )
            else:
                log.info("LIVE startup: portfolio balance ← wallet USDC $%.2f", paper.balance)
    except Exception as be:
        log.debug(f"Balance sync: {be}")

    if not POSITION_SYNC_ENABLED:
        log.info("Position sync: disabled (open positions not reconciled from API; balance synced above)")
        paper._save()
        return

    log.info(f"Position sync: fetching open positions for {wallet[:10]}... (Data API /positions)")

    try:
        on_chain = data_api.get_user_positions(wallet)
        if not on_chain:
            log.info("Position sync: API returned no positions (empty)")
            if paper.positions:
                log.warning(
                    f"  Clearing {len(paper.positions)} paper row(s) — wallet has no open positions on API"
                )
                paper.positions.clear()
            paper._save()
            return

        # Filter to open positions with size > 0
        open_positions = []
        for pos in on_chain:
            size = float(pos.get("size", 0) or 0)
            if size > 0:
                open_positions.append(pos)

        log.info(f"Position sync: found {len(open_positions)} open on-chain positions")

        chain_keys, chain_token_ids = _build_chain_keys_and_token_ids(open_positions)

        if not open_positions:
            if paper.positions:
                log.warning(
                    f"  Clearing {len(paper.positions)} paper row(s) — all API positions have size 0"
                )
                paper.positions.clear()
            paper._save()
            return

        synced = 0
        added = 0

        for pos in open_positions:
            condition_id = pos.get("conditionId", "")
            outcome = pos.get("outcome", pos.get("title", "?"))
            token_id = pos.get("asset", "") or pos.get("tokenId", "")
            size = float(pos.get("size", 0) or 0)
            avg_price = float(pos.get("avgPrice", 0) or pos.get("price", 0) or 0)
            title = pos.get("title", pos.get("slug", "?"))

            key = f"{condition_id}_{outcome}"

            if key in paper.positions:
                # Position exists — check if size matches
                bot_size = paper.positions[key].get("size", 0)
                if abs(bot_size - size) > 0.01:
                    log.warning(f"  SYNC: {title} ({outcome}) – bot has {bot_size:.1f}, "
                                f"chain has {size:.1f} → updating")
                    paper.positions[key]["size"] = size
                    if avg_price > 0:
                        paper.positions[key]["avg_price"] = avg_price
                    synced += 1
                # else: matches, no action needed
            else:
                # New position not in bot's records — add it
                log.info(f"  NEW: {title} ({outcome}) – {size:.1f} shares @ ${avg_price:.3f}")
                paper.positions[key] = {
                    "condition_id": condition_id,
                    "outcome": outcome,
                    "size": size,
                    "avg_price": avg_price,
                    "title": title,
                    "token_id": token_id,
                    "peak_price": avg_price,
                    "opened_at": now_utc().isoformat(),
                    "synced_from_chain": True,
                    "from_ws": False,
                }
                added += 1

        # Remove paper rows not on chain (key match OR token_id in open set — fixes outcome-string mismatches)
        removed = remove_stale_paper_positions(paper, chain_keys, chain_token_ids)

        paper._save()

        if synced or added or removed:
            log.info(f"Position sync complete: {synced} updated, {added} added, {removed} removed "
                     f"({len(open_positions)} on-chain, {len(paper.positions)} in paper after reconcile)")
        else:
            log.info(f"Position sync: all {len(open_positions)} positions match ✓ "
                     f"({len(open_positions)} on-chain, {len(paper.positions)} in paper)")

    except Exception as e:
        log.error(f"Position sync failed: {e}")
        log.error(traceback.format_exc())
        write_error_file(e, "position_sync_on_startup")
        # Don't crash — continue with what we have


# ---------------------------------------------------------------------------
# Polymarket Data-API helpers
# ---------------------------------------------------------------------------
def _gamma_market_by_condition_id(data: object, cid: str) -> dict:
    """Pick the market dict whose conditionId matches. Gamma /markets?condition_id= often returns
    an unrelated list; never use data[0] without matching."""
    if not isinstance(data, list) or not cid:
        return {}
    want = cid.strip().lower()
    for m in data:
        if not isinstance(m, dict):
            continue
        mid = (m.get("conditionId") or m.get("condition_id") or "").strip().lower()
        if mid == want:
            return m
    return {}


class PolymarketDataAPI:
    """Read-only access to Polymarket's Data API and Gamma API."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        self._last_api_call = 0.0
        self._api_lock = threading.Lock()
        self._market_cache: dict[str, tuple[float, dict]] = {}  # condition_id -> (expiry_ts, data)
        self._market_cache_lock = threading.Lock()
        self._midpoint_cache: dict[str, tuple[float, float]] = {}  # token_id -> (expiry_ts, price)
        self._midpoint_cache_lock = threading.Lock()

    def _get(self, url: str, params: dict = None, timeout: int = None,
             suppress_error_file: bool = False) -> requests.Response:
        if timeout is None:
            timeout = API_TIMEOUT_SEC
        api_log = logging.getLogger("copy_bot.api")
        for attempt in range(API_RETRIES):
            try:
                if API_MIN_DELAY_SEC > 0:
                    with self._api_lock:
                        now = time.time()
                        elapsed = now - self._last_api_call
                        if elapsed < API_MIN_DELAY_SEC:
                            time.sleep(API_MIN_DELAY_SEC - elapsed)
                api_log.debug(f"GET {url} params={params}")
                resp = self.session.get(url, params=params, timeout=timeout)
                if API_MIN_DELAY_SEC > 0:
                    with self._api_lock:
                        self._last_api_call = time.time()
                api_log.debug(f"  → {resp.status_code} ({len(resp.content)} bytes)")
                resp.raise_for_status()
                return resp
            except requests.exceptions.RequestException as e:
                status = getattr(getattr(e, 'response', None), 'status_code', None)
                # 404 = not found (expired/delisted market) – don't retry, don't spam logs
                if status == 404 and suppress_error_file:
                    api_log.debug(f"GET {url} → 404 (expected for expired/delisted)")
                    raise
                if attempt == 0:
                    api_log.warning(f"API retry {attempt+1}/{API_RETRIES}: {url} → {e}")
                else:
                    api_log.debug(f"API retry {attempt+1}/{API_RETRIES}: {url} → {e}")
                if attempt == API_RETRIES - 1:
                    if not suppress_error_file and status != 404:
                        write_error_file(e, f"API_GET {url} params={params}")
                    raise
                time.sleep(API_BACKOFF_BASE_SEC ** attempt)

    def get_leaderboard(self, time_period: str = "WEEK", category: str = "OVERALL",
                        order_by: str = "PNL", limit: int = 5) -> list:
        resp = self._get(f"{DATA_API}/v1/leaderboard", params={
            "timePeriod": time_period,
            "category": category,
            "orderBy": order_by,
            "limit": limit,
        })
        return resp.json()

    def get_user_activity(self, wallet: str, limit: int = 20,
                          trade_type: str = "TRADE", side: str = None) -> list:
        params = {
            "user": wallet,
            "limit": limit,
            "type": trade_type,
            "sortBy": "TIMESTAMP",
            "sortDirection": "DESC",
        }
        if side:
            params["side"] = side
        resp = self._get(f"{DATA_API}/activity", params=params)
        return resp.json()

    def get_user_positions(self, wallet: str) -> list:
        resp = self._get(f"{DATA_API}/positions", params={"user": wallet})
        return resp.json()

    def get_user_closed_positions(self, wallet: str) -> list:
        """Use /closed-positions endpoint; returns realizedPnl and timestamp (int64)."""
        params = {"user": wallet, "limit": 50, "sortBy": "TIMESTAMP", "sortDirection": "DESC"}
        resp = self._get(f"{DATA_API}/closed-positions", params=params)
        data = resp.json()
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and "data" in data:
            return data["data"] if isinstance(data["data"], list) else []
        return []

    def get_user_trades(self, wallet: str, limit: int = 500, side: str = None) -> list:
        """Fetch trade history for a user. Returns list of trades with size, price, side, timestamp."""
        params = {"user": wallet, "limit": min(limit, 10000)}
        if side:
            params["side"] = side
        try:
            resp = self._get(f"{DATA_API}/trades", params=params, suppress_error_file=True)
            return resp.json() if resp else []
        except Exception:
            return []

    def get_market_info(self, condition_id: str) -> dict:
        cid = (condition_id or "").strip()
        if not cid:
            return {}
        if MARKET_INFO_CACHE_TTL > 0:
            with self._market_cache_lock:
                entry = self._market_cache.get(cid)
                if entry:
                    expiry, data = entry
                    if time.time() < expiry:
                        return data
        # Prefer condition_ids (exact); singular condition_id often returns unrelated markets — do not use data[0].
        resp = self._get(f"{GAMMA_API}/markets", params={"condition_ids": cid})
        data = resp.json()
        result = _gamma_market_by_condition_id(data, cid)
        if not result:
            resp2 = self._get(f"{GAMMA_API}/markets", params={"condition_id": cid})
            data2 = resp2.json()
            result = _gamma_market_by_condition_id(data2, cid)
        if MARKET_INFO_CACHE_TTL > 0 and result:
            with self._market_cache_lock:
                self._market_cache[cid] = (time.time() + MARKET_INFO_CACHE_TTL, result)
                # Keep cache bounded (e.g. last 500)
                if len(self._market_cache) > 500:
                    oldest = min(self._market_cache.items(), key=lambda x: x[1][0])
                    del self._market_cache[oldest[0]]
        return result

    def get_market_price(self, token_id: str, side: str = "BUY") -> float:
        try:
            resp = self._get(f"{CLOB_API}/price", params={"token_id": token_id, "side": side})
            return float(resp.json().get("price", 0))
        except Exception:
            return 0.0

    def _put_midpoint_cache(self, tid: str, price: float) -> None:
        """Store a positive midpoint for PRICE_CACHE_TTL (used by /midpoint, book fallback, etc.)."""
        if PRICE_CACHE_TTL <= 0 or price <= 0:
            return
        t = (tid or "").strip()
        if not t:
            return
        with self._midpoint_cache_lock:
            self._midpoint_cache[t] = (time.time() + PRICE_CACHE_TTL, price)
            if len(self._midpoint_cache) > 500:
                oldest = min(self._midpoint_cache.items(), key=lambda x: x[1][0])
                del self._midpoint_cache[oldest[0]]

    def invalidate_midpoint_cache(self, token_id: str) -> None:
        """Drop cached mid for token (e.g. after rejecting bogus stale_cache for TP/SL)."""
        tid = (token_id or "").strip()
        if not tid:
            return
        with self._midpoint_cache_lock:
            self._midpoint_cache.pop(tid, None)

    def get_market_midpoint(self, token_id: str) -> float:
        """Get midpoint price for a token. Returns 0.0 if market is expired/delisted.
        Uses PRICE_CACHE_TTL to avoid repeated CLOB calls for the same token."""
        tid = (token_id or "").strip()
        if not tid:
            return 0.0
        if PRICE_CACHE_TTL > 0:
            with self._midpoint_cache_lock:
                entry = self._midpoint_cache.get(tid)
                if entry:
                    expiry, price = entry
                    if time.time() < expiry:
                        return price
        try:
            resp = self._get(f"{CLOB_API}/midpoint", params={"token_id": tid},
                             suppress_error_file=True)
            price = float(resp.json().get("mid", 0))
            if price > 0:
                self._put_midpoint_cache(tid, price)
            return price
        except Exception as e:
            # 404 = expired/delisted market – this is normal, don't spam logs
            status = getattr(getattr(e, 'response', None), 'status_code', None)
            if status == 404:
                log.debug(f"Midpoint 404 for token {tid[:20]}... (market likely expired)")
            else:
                log.warning(f"Midpoint check failed for {tid[:20]}...: {e}")
            return 0.0

    def get_order_book(self, token_id: str) -> dict:
        """Fetch CLOB order book for a token. Returns {} on error. Keys: bids, asks (list of {price, size})."""
        if not (token_id and isinstance(token_id, str)):
            return {}
        try:
            resp = self._get(f"{CLOB_API}/book", params={"token_id": token_id},
                             suppress_error_file=True, timeout=5)
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except Exception as e:
            status = getattr(getattr(e, 'response', None), 'status_code', None)
            if status == 404:
                log.debug(f"Book 404 for token {token_id[:20]}...")
            else:
                log.debug(f"Order book fetch failed for {token_id[:20]}...: {e}")
            return {}

    @staticmethod
    def book_ask_depth_usdc(book: dict) -> float:
        """Sum USDC value of ask side (size * price). Handles {price, size} or [price, size]."""
        asks = book.get("asks") or []
        total = 0.0
        for level in asks:
            if isinstance(level, dict):
                p, s = float(level.get("price", 0) or 0), float(level.get("size", 0) or 0)
            elif isinstance(level, (list, tuple)) and len(level) >= 2:
                p, s = float(level[0]), float(level[1])
            else:
                continue
            total += p * s
        return total

    @staticmethod
    def book_spread_pct(book: dict, mid: float) -> float:
        """(best_ask - best_bid) / mid as decimal (e.g. 0.05 = 5%). Returns 0 if no spread or mid<=0."""
        if not book or mid <= 0:
            return 0.0
        bids = book.get("bids") or []
        asks = book.get("asks") or []
        best_bid = 0.0
        best_ask = 0.0
        if bids:
            b = bids[0]
            best_bid = float(b.get("price", 0) or b[0] if isinstance(b, (list, tuple)) else 0)
        if asks:
            a = asks[0]
            best_ask = float(a.get("price", 0) or a[0] if isinstance(a, (list, tuple)) else 0)
        if best_ask <= 0 or best_bid <= 0:
            return 0.0
        return (best_ask - best_bid) / mid

    def get_midpoint_from_book(self, token_id: str) -> float:
        """(best_bid + best_ask) / 2 from CLOB book. Used when /midpoint returns 0."""
        book = self.get_order_book(token_id)
        if not book:
            return 0.0
        bids = book.get("bids") or []
        asks = book.get("asks") or []
        if not bids or not asks:
            return 0.0
        b0, a0 = bids[0], asks[0]
        if isinstance(b0, dict):
            best_bid = float(b0.get("price", 0) or 0)
        elif isinstance(b0, (list, tuple)) and len(b0) >= 1:
            best_bid = float(b0[0])
        else:
            best_bid = 0.0
        if isinstance(a0, dict):
            best_ask = float(a0.get("price", 0) or 0)
        elif isinstance(a0, (list, tuple)) and len(a0) >= 1:
            best_ask = float(a0[0])
        else:
            best_ask = 0.0
        if best_bid <= 0 or best_ask <= 0:
            return 0.0
        mid = (best_bid + best_ask) / 2.0
        if mid > 0:
            self._put_midpoint_cache((token_id or "").strip(), mid)
        return mid

    def get_stale_cached_midpoint(self, token_id: str) -> float:
        """Last known midpoint from cache even if TTL expired (TP/SL only)."""
        tid = (token_id or "").strip()
        if not tid:
            return 0.0
        with self._midpoint_cache_lock:
            entry = self._midpoint_cache.get(tid)
            if not entry:
                return 0.0
            _exp, price = entry
            return float(price) if price and price > 0 else 0.0

    def get_midpoint_tp_sl_fallback(self, token_id: str) -> tuple[float, str]:
        """When CLOB /midpoint returns 0: try book mid, then stale cache. Returns (price, source label)."""
        tid = (token_id or "").strip()
        if not tid:
            return 0.0, ""
        p = self.get_midpoint_from_book(tid)
        if p > 0:
            return p, "book"
        p = self.get_stale_cached_midpoint(tid)
        if p > 0:
            return p, "stale_cache"
        return 0.0, ""


def _tp_sl_stale_price_plausible(entry: float, stale: float) -> bool:
    """Stale cache mid is untrusted when /midpoint returned 0 — reject dust/extreme vs entry (avoids phantom SL)."""
    if entry <= 0 or stale <= 0:
        return False
    r = stale / entry
    if r < TP_SL_STALE_MIN_ENTRY_RATIO:
        return False
    if r > TP_SL_STALE_MAX_ENTRY_RATIO:
        return False
    return True


# ---------------------------------------------------------------------------
# Win-Rate Analyzer
# ---------------------------------------------------------------------------
class WinRateAnalyzer:
    """Checks each trader's historical win rate before adding to copy list."""

    def __init__(self, data_api: PolymarketDataAPI, cache_ttl: int = None):
        self.data_api = data_api
        self.cache = load_json(TRADER_STATS_FILE, {})
        self.cache_ttl = cache_ttl if cache_ttl is not None else TRADER_STATS_CACHE_TTL
        self._cache_lock = threading.Lock()

    def get_trade_stats(self, wallet: str) -> tuple[float, float, int]:
        """
        Fetch trades and compute avg USDC per trade and size variance (coefficient of variation).
        Returns (avg_usdc, size_variance_cv, trade_count). CV = std/mean; 0 if no trades.
        """
        if not TRADES_STATS_ENABLED:
            return 0.0, 0.0, 0
        now = time.time()
        cached = self.cache.get(wallet, {})
        if cached.get("_trade_stats_ts", 0) + self.cache_ttl > now:
            return cached.get("avg_trade_usdc", 0.0), cached.get("size_variance_cv", 0.0), cached.get("trade_count", 0)
        try:
            trades = self.data_api.get_user_trades(wallet, limit=TRADES_FETCH_LIMIT)
            usdc_sizes = []
            for tr in (trades or []):
                sz = float(tr.get("size") or 0)
                pr = float(tr.get("price") or 0)
                usdc = float(tr.get("usdcSize") or 0) if tr.get("usdcSize") is not None else (sz * pr if sz and pr else 0)
                if usdc <= 0 and sz and pr:
                    usdc = sz * pr
                if usdc > 0:
                    usdc_sizes.append(usdc)
            if not usdc_sizes:
                return 0.0, 0.0, 0
            n = len(usdc_sizes)
            mean_u = sum(usdc_sizes) / n
            var = sum((x - mean_u) ** 2 for x in usdc_sizes) / n
            std_u = (var ** 0.5) if var > 0 else 0.0
            cv = (std_u / mean_u) if mean_u > 0 else 0.0
            with self._cache_lock:
                c = self.cache.get(wallet, {})
                c["avg_trade_usdc"] = round(mean_u, 2)
                c["size_variance_cv"] = round(cv, 2)
                c["trade_count"] = n
                c["_trade_stats_ts"] = now
                self.cache[wallet] = c
                save_json(TRADER_STATS_FILE, self.cache)
            return mean_u, cv, n
        except Exception as e:
            log.debug(f"Trade stats failed for {wallet[:10]}...: {e}")
            return 0.0, 0.0, 0

    def get_win_rate(self, wallet: str) -> tuple[float, int]:
        """
        Returns (win_rate, total_closed_positions).
        Win = closed position with positive PnL.
        Also caches unique_markets and max_drawdown for quality filters.
        """
        now = time.time()
        cached = self.cache.get(wallet)
        if cached and now - cached.get("_ts", 0) < self.cache_ttl:
            try:
                md_bad = float(cached.get("max_drawdown") or 0) > 1.0
            except (TypeError, ValueError):
                md_bad = True
            if not md_bad:
                return cached["win_rate"], cached["total"]
            with self._cache_lock:
                self.cache.pop(wallet, None)

        try:
            positions = self.data_api.get_user_closed_positions(wallet)
            if not positions:
                return 0.0, 0

            wins = 0
            total = 0
            unique_condition_ids = set()
            pnl_list = []
            pnl_by_market = {}  # conditionId -> sum(pnl) for concentration
            last_closed_ts = None
            for pos in positions:
                # Prefer cash/realized $ — do not use `cashPnl or percentPnl`: cash 0 is valid and would wrongly take %.
                if pos.get("cashPnl") is not None:
                    pnl = pos.get("cashPnl")
                elif pos.get("realizedPnl") is not None:
                    pnl = pos.get("realizedPnl")
                elif pos.get("realized_pnl") is not None:
                    pnl = pos.get("realized_pnl")
                else:
                    pnl = pos.get("percentPnl") or 0
                cid = (pos.get("conditionId") or pos.get("condition_id") or "").strip()
                ts = pos.get("closedAt") or pos.get("closed_at") or pos.get("timestamp")
                if ts is None:
                    ts = ""
                if isinstance(pnl, (int, float)):
                    total += 1
                    if pnl > 0:
                        wins += 1
                    if cid:
                        unique_condition_ids.add(cid)
                        pnl_by_market[cid] = pnl_by_market.get(cid, 0) + float(pnl)
                    # Keep raw ts (int/float/str) so _parse_ts can handle numeric ms/seconds
                    pnl_list.append((ts, float(pnl)))
                    if ts:
                        last_closed_ts = ts if last_closed_ts is None else max(last_closed_ts, ts)

            win_rate = wins / total if total > 0 else 0.0
            unique_markets = len(unique_condition_ids)
            max_drawdown = self._compute_max_drawdown(pnl_list)
            pnl_std = self._compute_pnl_std([p for _, p in pnl_list])
            recent_wr, recency_weighted_pnl = self._compute_recent_metrics(pnl_list, RECENT_N)
            total_pnl = sum(p for _, p in pnl_list)
            max_market_pnl = max(pnl_by_market.values(), default=0)
            # Concentration: fraction of WINNING pnl in best market (more accurate than total which can be negative)
            total_winning_pnl = sum(v for v in pnl_by_market.values() if v > 0)
            denom = total_winning_pnl if total_winning_pnl > 0 else (abs(total_pnl) if total_pnl != 0 else 0.01)
            concentration = min(1.0, max(0.0, max_market_pnl / denom))
            with self._cache_lock:
                self.cache[wallet] = {
                    "win_rate": win_rate,
                    "wins": wins,
                    "total": total,
                    "unique_markets": unique_markets,
                    "max_drawdown": max_drawdown,
                    "pnl_std": pnl_std,
                    "recent_wr": recent_wr,
                    "recency_weighted_pnl": recency_weighted_pnl,
                    "concentration": round(concentration, 2),
                    "condition_ids": list(unique_condition_ids),
                    "last_closed_at": last_closed_ts,
                    "_ts": now,
                }
                save_json(TRADER_STATS_FILE, self.cache)
            return win_rate, total
        except Exception as e:
            log.warning(f"Win rate check failed for {wallet[:10]}...: {e}")
            return 0.0, 0

    def fetch_win_rates_parallel(self, traders: list, max_workers: int = None) -> None:
        """Fetch WR for all traders in parallel so we get the WR-passing list faster. Sets _win_rate, _win_rate_total, _unique_markets, _max_drawdown on each."""
        if not traders:
            return
        if max_workers is None:
            max_workers = WR_FETCH_WORKERS
        workers = min(max_workers, len(traders), 20)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {}
            for t in traders:
                w = t.get("proxyWallet", "")
                if w:
                    futures[ex.submit(self.get_win_rate, w)] = (t, w)
            for fut in as_completed(futures):
                t, w = futures[fut]
                try:
                    wr, total = fut.result()
                    t["_win_rate"] = wr
                    t["_win_rate_total"] = total
                except Exception:
                    t["_win_rate"] = 0.0
                    t["_win_rate_total"] = 0
        for t in traders:
            w = t.get("proxyWallet", "")
            if w:
                c = self.cache.get(w, {})
                t["_unique_markets"] = c.get("unique_markets", 0)
                t["_max_drawdown"] = c.get("max_drawdown", 0.0)
                t["_last_closed_at"] = c.get("last_closed_at")
                t["_recent_wr"] = c.get("recent_wr", 0.0)
                t["_recency_weighted_pnl"] = c.get("recency_weighted_pnl", 0.0)
                t["_concentration"] = c.get("concentration", 0.0)
        if TRADES_STATS_ENABLED:
            self.fetch_trade_stats_parallel(traders, max_workers=max_workers)

    def fetch_trade_stats_parallel(self, traders: list, max_workers: int = None) -> None:
        """Fetch trade stats (avg size, size variance) for traders. Sets _avg_trade_usdc, _size_variance on each."""
        if not TRADES_STATS_ENABLED or not traders:
            return
        workers = min(max_workers or WR_FETCH_WORKERS, len(traders), 20)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(self.get_trade_stats, t.get("proxyWallet", "")): t for t in traders if t.get("proxyWallet")}
            for fut in as_completed(futures):
                t = futures[fut]
                try:
                    avg_u, cv, n = fut.result()
                    t["_avg_trade_usdc"] = avg_u
                    t["_size_variance"] = cv
                    t["_trades_count"] = n
                except Exception:
                    t["_avg_trade_usdc"] = 0.0
                    t["_size_variance"] = 0.0
                    t["_trades_count"] = 0

    def filter_traders_by_wr(self, traders: list, min_wr: float, min_pos: int,
                              override_max_drawdown: float = None, balance: float = None) -> list:
        """Filter to WR-passing only using already-fetched _win_rate (no API). Use after fetch_win_rates_parallel.
        Period-specific WR: Month higher, Week medium, Day lower. Small portfolio relaxes thresholds."""
        max_dd = override_max_drawdown if override_max_drawdown is not None else MAX_TRADER_DRAWDOWN
        filtered = []
        small_relax = (WR_SMALL_PORTFOLIO_BALANCE > 0 and balance is not None
                       and balance < WR_SMALL_PORTFOLIO_BALANCE and WR_SMALL_PORTFOLIO_RELAX > 0)
        for t in traders:
            wr = float(t.get("_win_rate") or 0)
            total = int(t.get("_win_rate_total") or 0)
            unique_markets = int(t.get("_unique_markets") or 0)
            max_drawdown = float(t.get("_max_drawdown") or 0)
            src = (t.get("_source") or "").upper()
            # Period-specific min trades: Month/Week stricter (higher), Day relaxed (lower). 0 = use global.
            if src.startswith("MONTH_") and MONTH_MIN_TRADES_FOR_WR > 0:
                effective_min_pos = max(min_pos, MONTH_MIN_TRADES_FOR_WR)
            elif src.startswith("WEEK_") and WEEK_MIN_TRADES_FOR_WR > 0:
                effective_min_pos = max(min_pos, WEEK_MIN_TRADES_FOR_WR)
            elif src.startswith("DAY_") and DAY_MIN_TRADES_FOR_WR > 0:
                effective_min_pos = min(min_pos, DAY_MIN_TRADES_FOR_WR)
            else:
                effective_min_pos = min_pos
            # Never let Day period relax below MIN_TRADER_TRADES / MIN_CLOSED_POSITIONS (unless caller uses low min_pos fallback)
            global_floor = max(MIN_CLOSED_POSITIONS, MIN_TRADER_TRADES if MIN_TRADER_TRADES > 0 else 0)
            if min_pos >= global_floor:
                effective_min_pos = max(effective_min_pos, global_floor)
            # Period-specific WR: Month higher, Week medium, Day lower (0 = use min_wr)
            if src.startswith("MONTH_") and MONTH_MIN_WR > 0:
                effective_min_wr = MONTH_MIN_WR
            elif src.startswith("WEEK_") and WEEK_MIN_WR > 0:
                effective_min_wr = WEEK_MIN_WR
            elif src.startswith("DAY_") and DAY_MIN_WR > 0:
                effective_min_wr = DAY_MIN_WR
            else:
                effective_min_wr = min_wr
            if small_relax:
                effective_min_wr = max(MIN_WR_FLOOR, effective_min_wr - WR_SMALL_PORTFOLIO_RELAX)
            effective_min_wr = max(effective_min_wr, MIN_WR_FLOOR)
            name = t.get("userName") or t.get("pseudonym") or "anon"
            if total < effective_min_pos:
                log.info(f"  SKIP {name}: only {total} closed positions (need {effective_min_pos})")
                continue
            if wr < effective_min_wr:
                log.info(f"  SKIP {name}: win rate {wr:.0%} < {effective_min_wr:.0%}")
                continue
            if MIN_TRADER_UNIQUE_MARKETS > 0 and unique_markets < MIN_TRADER_UNIQUE_MARKETS:
                log.info(f"  SKIP {name}: only {unique_markets} unique markets (need {MIN_TRADER_UNIQUE_MARKETS})")
                continue
            if max_dd > 0 and max_drawdown > max_dd:
                log.info(f"  SKIP {name}: max drawdown {max_drawdown:.1%} > {max_dd:.1%}")
                continue
            zero_dd_min = DAY_MIN_TRADES_WHEN_ZERO_DD if (src.startswith("DAY_") and DAY_MIN_TRADES_WHEN_ZERO_DD >= 0) else MIN_TRADES_WHEN_ZERO_DD
            if zero_dd_min > 0 and max_drawdown <= 0 and total < zero_dd_min:
                log.info(f"  SKIP {name}: 0% drawdown with only {total} pos (need {zero_dd_min} for 0% DD — wash/small-sample)")
                continue
            log.info(f"  PASS {name}: win rate {wr:.0%} ({total} pos, {unique_markets} markets)")
            filtered.append(t)
        return filtered

    @staticmethod
    def _parse_ts(ts) -> float:
        """Parse timestamp to unix seconds. Handles ms, ISO string, or numeric."""
        if ts is None or ts == "":
            return 0.0
        try:
            if isinstance(ts, (int, float)):
                t = float(ts)
                return t / 1000.0 if t > 1e12 else t
            s = str(ts).strip()
            if not s:
                return 0.0
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.timestamp()
        except (ValueError, TypeError):
            return 0.0

    @staticmethod
    def _compute_recent_metrics(pnl_list: list, recent_n: int) -> tuple[float, float]:
        """Compute recent WR (last N positions) and recency-weighted PnL. Returns (recent_wr, recency_weighted_pnl)."""
        if not pnl_list or recent_n <= 0:
            return 0.0, 0.0
        now = time.time()
        decay = 0.20  # exp(-days * decay) — increased from 0.10 so recent form matters more
        with_ts = [(WinRateAnalyzer._parse_ts(ts), pnl) for ts, pnl in pnl_list]
        with_ts = [(t, p) for t, p in with_ts if t > 0]
        if not with_ts:
            return 0.0, 0.0
        with_ts.sort(key=lambda x: x[0], reverse=True)  # most recent first
        recent = with_ts[:recent_n]
        recent_wins = sum(1 for _, p in recent if p > 0)
        recent_total = len(recent)
        recent_wr = recent_wins / recent_total if recent_total > 0 else 0.0
        rwp = 0.0
        for t, pnl in with_ts:
            days_ago = max(0, (now - t) / 86400.0)
            w = (2.718281828 ** (-days_ago * decay)) if days_ago >= 0 else 1.0
            rwp += float(pnl) * w
        return round(recent_wr, 4), round(rwp, 2)

    @staticmethod
    def _compute_pnl_std(pnl_values: list) -> float:
        """Std of PnL values. Used for consistency penalty (high std = volatile)."""
        if not pnl_values or len(pnl_values) < 2:
            return 0.0
        try:
            vals = [float(p) for p in pnl_values if isinstance(p, (int, float))]
            if len(vals) < 2:
                return 0.0
            mean = sum(vals) / len(vals)
            var = sum((x - mean) ** 2 for x in vals) / len(vals)
            return round((var ** 0.5), 2)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _compute_max_drawdown(pnl_list: list) -> float:
        """Compute max peak-to-trough drawdown from list of (timestamp, pnl). Returns 0.0–1.0 fraction."""
        if not pnl_list or len(pnl_list) < 2:
            return 0.0
        try:
            parse = WinRateAnalyzer._parse_ts
            sorted_list = sorted(pnl_list, key=lambda x: parse(x[0]))
            sorted_list = [x for x in sorted_list if parse(x[0]) > 0]
            if len(sorted_list) < 2:
                return 0.0
            cumulative = 0.0
            peak = 0.0
            max_dd = 0.0
            for _, pnl in sorted_list:
                cumulative += pnl
                peak = max(peak, cumulative)
                if peak > 0:
                    dd = (peak - cumulative) / peak
                    max_dd = max(max_dd, dd)
            return round(min(max_dd, 1.0), 4)
        except (TypeError, ValueError, ZeroDivisionError):
            return 0.0

    def filter_traders(self, traders: list, override_min_wr: float = None,
                       override_min_pos: int = None) -> list:
        """Filter traders by win rate and min closed positions (trader quality).
        override_min_wr/override_min_pos allow the caller to relax criteria.
        MIN_TRADER_TRADES from env enforces min positions when > 0.
        """
        min_wr = override_min_wr if override_min_wr is not None else MIN_WIN_RATE
        base_pos = max(MIN_CLOSED_POSITIONS, MIN_TRADES_FOR_WR, MIN_TRADER_TRADES if MIN_TRADER_TRADES > 0 else 0)
        min_pos = override_min_pos if override_min_pos is not None else base_pos

        if not WIN_RATE_FILTER_ENABLED and override_min_wr is None:
            for t in traders:
                t["_win_rate"] = 0
                t["_win_rate_total"] = 0
            return traders

        filtered = []
        for t in traders:
            wallet = t.get("proxyWallet", "")
            wr, total = self.get_win_rate(wallet)
            t["_win_rate"] = wr
            t["_win_rate_total"] = total
            cached = self.cache.get(wallet, {})
            unique_markets = cached.get("unique_markets", 0)
            max_drawdown = cached.get("max_drawdown", 0.0)
            t["_unique_markets"] = unique_markets
            t["_max_drawdown"] = max_drawdown
            name = t.get("userName") or "anon"

            if total < min_pos:
                log.info(f"  SKIP {name}: only {total} closed positions (need {min_pos})")
                continue
            if wr < min_wr:
                log.info(f"  SKIP {name}: win rate {wr:.0%} < {min_wr:.0%}")
                continue
            if MIN_TRADER_UNIQUE_MARKETS > 0 and "unique_markets" in cached and unique_markets < MIN_TRADER_UNIQUE_MARKETS:
                log.info(f"  SKIP {name}: only {unique_markets} unique markets (need {MIN_TRADER_UNIQUE_MARKETS})")
                continue
            if MAX_TRADER_DRAWDOWN > 0 and "max_drawdown" in cached and max_drawdown > MAX_TRADER_DRAWDOWN:
                log.info(f"  SKIP {name}: max drawdown {max_drawdown:.1%} > {MAX_TRADER_DRAWDOWN:.1%}")
                continue
            src = (t.get("_source") or "").upper()
            zero_dd_min = DAY_MIN_TRADES_WHEN_ZERO_DD if (src.startswith("DAY_") and DAY_MIN_TRADES_WHEN_ZERO_DD >= 0) else MIN_TRADES_WHEN_ZERO_DD
            if zero_dd_min > 0 and max_drawdown <= 0 and total < zero_dd_min:
                log.info(f"  SKIP {name}: 0% drawdown with only {total} pos (need {zero_dd_min} for 0% DD)")
                continue

            log.info(f"  PASS {name}: win rate {wr:.0%} ({total} pos, {unique_markets} markets)")
            filtered.append(t)

        return filtered


# ---------------------------------------------------------------------------
# Take-Profit / Stop-Loss / Trailing Stop Manager
# ---------------------------------------------------------------------------
class TPSLManager:
    """Monitors open positions and triggers automatic exits."""

    def __init__(self, data_api: PolymarketDataAPI, paper: PaperPortfolio,
                 live_trader: LiveTrader, notifier: Notifier, cooldown: MarketCooldownTracker,
                 circuit_breaker: 'CircuitBreaker' = None, on_trade_closed=None,
                 sports_ws_client=None):
        self.data_api = data_api
        self.paper = paper
        self.live_trader = live_trader
        self.notifier = notifier
        self.cooldown = cooldown
        self.circuit_breaker = circuit_breaker
        self.on_trade_closed = on_trade_closed
        self.sports_ws_client = sports_ws_client
        self.last_check = 0

    def should_check(self) -> bool:
        return TP_SL_ENABLED and (time.time() - self.last_check > TP_SL_CHECK_INTERVAL)

    def check_all_positions(self):
        """Check all open positions for TP/SL triggers."""
        if not TP_SL_ENABLED:
            return
        self.last_check = time.time()

        # LIVE: drop paper rows that are not actually open on-chain (sold hours ago / key mismatch).
        if (
            not TEST_MODE
            and POSITION_SYNC_ENABLED
            and TP_SL_RECONCILE_WITH_CHAIN
            and self.live_trader
        ):
            try:
                w = self.live_trader.get_wallet_address()
                if w:
                    n = reconcile_paper_positions_with_chain(self.data_api, self.paper, w)
                    if n:
                        log.info(
                            "TP/SL: removed %d stale paper position(s) not in wallet open set — "
                            "skipping phantom stop-loss",
                            n,
                        )
            except Exception as ex:
                log.warning(f"TP/SL chain reconcile failed (continuing with paper): {ex}")

        if TEST_MODE:
            positions = self.paper.get_positions_for_tp_sl()
            # Take snapshot of open keys so we can skip positions closed mid-cycle
            open_keys_at_start = set(self.paper.positions.keys())
        else:
            # For live mode, we'd need to track positions separately
            positions = self.paper.get_positions_for_tp_sl()  # fallback to paper tracker

        for pos in positions:
            # Skip positions already closed by an earlier exit in this same TP/SL cycle
            pos_key = pos.get("key", "")
            if TEST_MODE and pos_key and pos_key not in self.paper.positions:
                log.debug(f"TP/SL: skip {pos.get('title','?')[:40]} — already closed this cycle")
                continue
            self._check_position(pos)

    def _check_position(self, pos: dict):
        key = pos.get("key", "")
        entry_price = pos.get("avg_price", 0)
        token_id = pos.get("token_id", "")
        title = pos.get("title", "?")
        outcome = pos.get("outcome", "?")
        size = pos.get("size", 0)
        condition_id = pos.get("condition_id", "")
        peak_price = pos.get("peak_price", entry_price)

        if entry_price <= 0 or size <= 0:
            return

        # Get current price (CLOB /midpoint; if 0, resolution check then book mid + stale cache — see below)
        if token_id:
            current_price = self.data_api.get_market_midpoint(token_id)
        else:
            current_price = entry_price  # can't check without token_id

        # MARKET RESOLUTION CHECK — midpoint 0: Gamma resolved exit, else book/stale fallback so TP/SL still runs
        if current_price <= 0 and token_id:
            if condition_id:
                try:
                    market = self.data_api.get_market_info(condition_id)
                    resolved = market.get("resolved", False) or market.get("closed", False)
                    if resolved:
                        resolution_price = float(market.get("outcomePrices", "1,0").split(",")[0])
                        # Determine payout: if we held YES and YES won → $1, else → $0
                        if outcome.lower() in ("yes", "y"):
                            payout = resolution_price
                        else:
                            payout = 1.0 - resolution_price
                        log.info(f"MARKET RESOLVED: {title} ({outcome}) → payout ${payout:.2f}")
                        self._exit_position(pos, payout, f"Market Resolved (payout ${payout:.2f})")
                        self.notifier.send(
                            f"📋 <b>Market Resolved</b>\n"
                            f"{title} ({outcome})\n"
                            f"Payout: ${payout:.2f}/share × {size:.1f} shares\n"
                            f"Entry: ${entry_price:.3f}", "info")
                        return
                except Exception as e:
                    log.debug(f"Resolution check failed for {title}: {e}")
            fb_price, fb_src = self.data_api.get_midpoint_tp_sl_fallback(token_id)
            if fb_price > 0:
                # Book mid is trustworthy; stale_cache alone can be dust/wrong when /midpoint was 0 (phantom -99% SL).
                if fb_src == "stale_cache" and not _tp_sl_stale_price_plausible(entry_price, fb_price):
                    tshort = (title[:70] + "…") if len(title) > 70 else title
                    log.warning(
                        "TP/SL: skip cycle — stale_cache $%.4f implausible vs entry $%.4f (bad mid/book; retry later) | %s",
                        fb_price,
                        entry_price,
                        tshort,
                    )
                    self.data_api.invalidate_midpoint_cache(token_id)
                    return
                current_price = fb_price
                tshort = (title[:70] + "…") if len(title) > 70 else title
                log.info(
                    "TP/SL: using %s mid $%.4f (CLOB /midpoint was 0) | %s",
                    fb_src,
                    fb_price,
                    tshort,
                )
            else:
                return  # Can't check price, skip TP/SL this cycle

        elif current_price <= 0:
            return

        # EXIT LOW LIQUIDITY — if market 24h volume dropped below threshold, exit to avoid getting stuck
        if EXIT_LOW_LIQUIDITY_ENABLED and EXIT_LOW_LIQUIDITY_VOLUME_24H > 0 and condition_id:
            try:
                market = self.data_api.get_market_info(condition_id)
                vol = float(market.get("volume24hr") or market.get("volume") or market.get("volume24") or 0)
                if vol > 0 and vol < EXIT_LOW_LIQUIDITY_VOLUME_24H:
                    pnl_pct = (current_price - entry_price) / entry_price if entry_price > 0 else 0
                    log.info(f"LOW LIQUIDITY EXIT: {title} | 24h vol ${vol:,.0f} < ${EXIT_LOW_LIQUIDITY_VOLUME_24H:,.0f}")
                    self._exit_position(pos, current_price, f"Low liquidity exit (24h vol ${vol:,.0f})")
                    self.notifier.send(
                        f"💧 <b>Low Liquidity Exit</b>\n"
                        f"{title} ({outcome}) @ ${current_price:.3f}\n"
                        f"24h vol: ${vol:,.0f} (below ${EXIT_LOW_LIQUIDITY_VOLUME_24H:,.0f})\n"
                        f"PnL: {pnl_pct:+.1%}", "warning")
                    return
            except Exception as e:
                log.debug(f"Liquidity check failed for {title}: {e}")

        # NEAR-RESOLUTION CHECK — price very close to $1.00 or $0.00 (env can disable or tune thresholds)
        if NEAR_RESOLUTION_EXIT_ENABLED:
            position_value_usd = size * current_price
            if current_price >= NEAR_RESOLUTION_WIN_THRESHOLD:
                if NEAR_RESOLUTION_MIN_EXIT_USD > 0 and position_value_usd < NEAR_RESOLUTION_MIN_EXIT_USD:
                    pass  # Skip tiny positions
                else:
                    pnl_pct = (current_price - entry_price) / entry_price
                    log.info(f"NEAR-RESOLUTION WIN: {title} | price ${current_price:.3f}")
                    self._exit_position(pos, current_price, f"Near Resolution (${current_price:.3f})")
                    self.notifier.send(
                        f"🎯 <b>Near-Resolution Exit</b>\n"
                        f"{title} ({outcome}) @ ${current_price:.3f}\n"
                        f"PnL: {pnl_pct:+.1%}", "success")
                    return
            if current_price <= NEAR_RESOLUTION_LOSS_THRESHOLD:
                if NEAR_RESOLUTION_MIN_EXIT_USD > 0 and position_value_usd < NEAR_RESOLUTION_MIN_EXIT_USD:
                    pass
                else:
                    pnl_pct = (current_price - entry_price) / entry_price
                    log.info(f"NEAR-RESOLUTION LOSS: {title} | price ${current_price:.3f}")
                    self._exit_position(pos, current_price, f"Near Resolution (${current_price:.3f})")
                    self.notifier.send(
                        f"💀 <b>Near-Resolution Exit</b>\n"
                        f"{title} ({outcome}) @ ${current_price:.3f}\n"
                        f"PnL: {pnl_pct:+.1%}", "warning")
                    return

        # STALE POSITION CHECK — if open too long, close it (unless profitable and skip-if-profit is set)
        opened_at = pos.get("opened_at", "")
        if opened_at:
            try:
                opened_dt = datetime.fromisoformat(opened_at.replace("Z", "+00:00"))
                age_hours = (datetime.now(timezone.utc) - opened_dt).total_seconds() / 3600
                max_age = float(os.getenv("MAX_POSITION_AGE_HOURS", "24"))
                skip_if_profit = os.getenv("MAX_POSITION_AGE_SKIP_IF_PROFIT", "true").lower() == "true"
                pnl_pct = (current_price - entry_price) / entry_price
                if max_age > 0 and age_hours >= max_age:
                    # Skip exit on profitable positions when configured (let profits run)
                    if skip_if_profit and pnl_pct > 0:
                        log.debug(f"STALE (skipped — profitable {pnl_pct:+.1%}): {title} | {age_hours:.0f}h")
                        pass  # Keep running
                    else:
                        log.info(f"STALE POSITION: {title} | {age_hours:.0f}h old | {pnl_pct:+.1%}")
                        self._exit_position(pos, current_price, f"Stale ({age_hours:.0f}h, {pnl_pct:+.1%})")
                        self.notifier.send(
                            f"⏰ <b>Stale Position Exit</b>\n"
                            f"{title} ({outcome}) — {age_hours:.0f}h old\n"
                            f"PnL: {pnl_pct:+.1%}", "warning")
                        return
            except Exception:
                pass

        # Update peak price for trailing stop
        if TRAILING_STOP_ENABLED and current_price > peak_price:
            self.paper.update_peak_price(key, current_price)
            peak_price = current_price

        pnl_pct = (current_price - entry_price) / entry_price

        # Effective SL/trailing: wider for sports (3s delay → more volatility)
        # Fallback: detect sports from title when API fails (Spurs vs. Raptors, Spread: Hornets)
        effective_sl_pct = STOP_LOSS_PCT
        effective_trail_pct = TRAILING_STOP_PCT
        is_sports = False
        market_for_sports: Optional[dict] = None
        _need_sports_meta = (
            (STOP_LOSS_PCT_SPORTS > 0 or TRAILING_STOP_PCT_SPORTS > 0 or TAKE_PROFIT_PCT_SPORTS > 0)
            or SPORTS_DEFER_STOP_LOSS_PRE_GAME
        )
        if _need_sports_meta:
            if condition_id:
                try:
                    market_for_sports = self.data_api.get_market_info(condition_id)
                    cat = (market_for_sports.get("category") or "").upper()
                    tags = [t.get("label", "").upper() for t in market_for_sports.get("tags", [])]
                    is_sports = cat == "SPORTS" or "SPORTS" in tags
                except Exception:
                    is_sports = _is_sports_by_title(title)
            else:
                is_sports = _is_sports_by_title(title)
            if is_sports:
                if STOP_LOSS_PCT_SPORTS > 0:
                    effective_sl_pct = STOP_LOSS_PCT_SPORTS
                if TRAILING_STOP_PCT_SPORTS > 0:
                    effective_trail_pct = TRAILING_STOP_PCT_SPORTS

        effective_tp_pct = TAKE_PROFIT_PCT
        if is_sports and TAKE_PROFIT_PCT_SPORTS > 0:
            effective_tp_pct = TAKE_PROFIT_PCT_SPORTS

        # TAKE PROFIT
        if pnl_pct >= effective_tp_pct:
            log.info(f"TAKE PROFIT triggered: {title} | {pnl_pct:+.1%}")
            self._exit_position(pos, current_price, f"Take Profit ({pnl_pct:+.1%})")
            self.notifier.tp_sl_alert("Take Profit", title, outcome, entry_price, current_price, pnl_pct, size)
            return

        # STOP LOSS (disabled when STOP_LOSS_ENABLED=false → exit losers only when leader sells)
        if STOP_LOSS_ENABLED and pnl_pct <= -effective_sl_pct:
            defer_sl = False
            if (
                is_sports
                and pnl_pct < 0
                and market_for_sports
                and self.sports_ws_client
            ):
                defer_sl, defer_reason = self.sports_ws_client.should_defer_sports_stop_loss(
                    market_for_sports
                )
                if defer_sl:
                    log.debug(
                        f"TP/SL: stop loss deferred — {defer_reason} | {title[:60]!r} | {pnl_pct:+.1%}"
                    )
            if not defer_sl:
                log.info(f"STOP LOSS triggered: {title} | {pnl_pct:+.1%}")
                self._exit_position(pos, current_price, f"Stop Loss ({pnl_pct:+.1%})")
                self.notifier.tp_sl_alert("Stop Loss", title, outcome, entry_price, current_price, pnl_pct, size)
                return

        # TRAILING STOP — only activates after price rises 3%+ from entry (avoids noise at flat entry)
        if TRAILING_STOP_ENABLED and peak_price > entry_price * 1.03:
            drop_from_peak = (peak_price - current_price) / peak_price
            if drop_from_peak >= effective_trail_pct:
                defer_trail = False
                if (
                    is_sports
                    and pnl_pct < 0
                    and market_for_sports
                    and self.sports_ws_client
                ):
                    defer_trail, defer_tr = self.sports_ws_client.should_defer_sports_stop_loss(
                        market_for_sports
                    )
                    if defer_trail:
                        log.debug(
                            f"TP/SL: trailing deferred — {defer_tr} | {title[:60]!r} | {pnl_pct:+.1%}"
                        )
                if not defer_trail:
                    log.info(f"TRAILING STOP triggered: {title} | peak ${peak_price:.3f} → ${current_price:.3f}")
                    self._exit_position(pos, current_price, f"Trailing Stop (dropped {drop_from_peak:.1%} from peak)")
                    self.notifier.tp_sl_alert(
                        "Trailing Stop", title, outcome, entry_price, current_price, pnl_pct, size
                    )
                    return

    def _exit_position(self, pos: dict, current_price: float, reason: str):
        condition_id = pos.get("condition_id", "")
        outcome = pos.get("outcome", "")
        size = pos.get("size", 0)
        title = pos.get("title", "")
        token_id = pos.get("token_id", "")

        # Closed size / exit price for logging (LIVE may partial-fill)
        closed_size = size
        exit_px = current_price
        exit_completed = False

        if TEST_MODE:
            self.paper.execute_trade(
                condition_id=condition_id, side="SELL", outcome=outcome,
                size=size, price=current_price, title=title,
                token_id=token_id, reason=reason,
            )
            exit_completed = True
        else:
            if not token_id:
                log.warning(f"LIVE exit skipped ({reason}): no token_id for {title!r} — fix sync or data; paper unchanged")
            else:
                result = self.live_trader.place_market_order(
                    token_id, "SELL", size, current_price, condition_id=condition_id or None
                )
                if not result.get("success"):
                    fail_reason = str(result.get("reason") or "")
                    rs = fail_reason.lower()
                    if "orderbook" in rs and "does not exist" in rs:
                        try:
                            w = self.live_trader.get_wallet_address() if self.live_trader else ""
                            if w and self.data_api:
                                n = reconcile_paper_positions_with_chain(self.data_api, self.paper, w)
                                if n:
                                    log.info(
                                        "TP/SL: orderbook gone on SELL — removed %d stale paper row(s); "
                                        "position likely resolved/closed on-chain",
                                        n,
                                    )
                        except Exception as ex:
                            log.debug("TP/SL reconcile after dead orderbook: %s", ex)
                    log.warning(
                        f"LIVE exit failed ({reason}): {result.get('reason', '?')} — position stays in paper until sync succeeds"
                    )
                else:
                    resp = result.get("response") or {}
                    resp_st = resp.get("status") if isinstance(resp, dict) else None
                    filled = float(result.get("filled_size") if result.get("filled_size") is not None else size)
                    fp = result.get("fill_price")
                    if fp is not None and float(fp) > 0:
                        exit_px = float(fp)
                    # Resting order with no fill: do not remove from paper (sync will reconcile)
                    if resp_st == "live" and filled <= 0.001:
                        log.info(
                            f"LIVE exit: order still live/unfilled ({reason}) — paper unchanged; POSITION_SYNC will update"
                        )
                    else:
                        try:
                            self.paper.execute_trade(
                                condition_id=condition_id, side="SELL", outcome=outcome,
                                size=filled, price=exit_px, title=title,
                                token_id=token_id, reason=reason,
                                trader_wallet=pos.get("trader_wallet", ""),
                                trader_name=pos.get("trader_name", ""),
                            )
                            closed_size = filled
                            exit_completed = True
                        except Exception as ex:
                            log.error(f"LIVE exit: paper.execute_trade after CLOB sell failed: {ex}")

        if not exit_completed:
            return

        # Release cooldown allocation (only when position actually left paper / closed in sim)
        self.cooldown.remove_allocation(condition_id, closed_size * pos.get("avg_price", 0))

        # Derive exit_type from reason for backtest / analytics and kick attribution
        r = (reason or "").lower()
        if "market resolved" in r:
            exit_type = "resolution"
        elif "take profit" in r:
            exit_type = "take_profit"
        elif "stop loss" in r:
            exit_type = "stop_loss"
        elif "trailing stop" in r:
            exit_type = "trailing_stop"
        elif "near resolution" in r:
            exit_type = "near_resolution"
        elif "stale" in r:
            exit_type = "stale"
        elif "low liquidity" in r:
            exit_type = "low_liquidity"
        else:
            exit_type = "manual"

        # Duration from opened_at
        duration_seconds = None
        duration_str = ""
        opened_at = pos.get("opened_at", "")
        if opened_at:
            try:
                opened_dt = datetime.fromisoformat(opened_at.replace("Z", "+00:00"))
                if opened_dt.tzinfo is None:
                    opened_dt = opened_dt.replace(tzinfo=timezone.utc)
                duration_seconds = (datetime.now(timezone.utc) - opened_dt).total_seconds()
                total_mins = int(duration_seconds // 60)
                if total_mins < 60:
                    duration_str = f"{total_mins}m"
                else:
                    hours, mins = divmod(total_mins, 60)
                    if hours < 24:
                        duration_str = f"{hours}h {mins}m"
                    else:
                        days, hrs = divmod(hours, 24)
                        duration_str = f"{days}d {hrs}h {mins}m"
            except Exception:
                pass

        entry_price = pos.get("avg_price", 0)
        pnl = (exit_px - entry_price) * closed_size if entry_price > 0 else 0
        trade_log = load_json(TRADES_LOG_FILE, [])
        tw = pos.get("trader_wallet", "")
        tn = pos.get("trader_name", "")
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "mode": "PAPER" if TEST_MODE else "LIVE",
            "side": "SELL",
            "outcome": outcome,
            "title": title,
            "copy_size": closed_size,
            "price": exit_px,
            "cost": round(closed_size * entry_price, 2),
            "pnl": round(pnl, 2),
            "reason": reason,
            "exit_type": exit_type,
            "auto_exit": True,
            "success": True,
            "trader": tn,
            "trader_wallet": tw,
            "closed_trader_wallet": tw,
        }
        if duration_str:
            entry["duration"] = duration_str
        if duration_seconds is not None:
            entry["duration_seconds"] = round(duration_seconds, 0)
        trade_log.append(entry)
        save_json(TRADES_LOG_FILE, _prune_trades_log(trade_log))

        # Track for circuit breaker losing streak (pass trader_wallet so we can kick bad traders)
        if self.circuit_breaker:
            self.circuit_breaker.record_trade_result(pnl, trader_wallet=pos.get("trader_wallet", ""))

        # Track per-trader performance for kick system (exit_type so we only count true outcomes when TRADER_KICK_COUNT_RESOLUTION_ONLY)
        trader_wallet = pos.get("trader_wallet", "")
        if trader_wallet and self.on_trade_closed:
            self.on_trade_closed(trader_wallet, pnl, exit_type)


# ---------------------------------------------------------------------------
# Profit Withdrawal Manager — move % of cash to another wallet on timer
# ---------------------------------------------------------------------------
class ProfitWithdrawalManager:
    """
    When enabled: timer starts. At end of period (day/week/month), withdraw X% of
    USDC balance to Dan/Tammy wallets per DAN_WALLET_PCT/TAMMY_WALLET_PCT. Timer resets after each withdrawal.
    Requires LIVE mode, EOA (SIGNATURE_TYPE=0). Skips in TEST_MODE.
    """

    def __init__(self, live_trader: LiveTrader, notifier: Notifier):
        self.live_trader = live_trader
        self.notifier = notifier
        self._state = self._load_state()
        self._check_interval = 300  # check every 5 min
        self._last_check = 0.0

    def _load_state(self) -> dict:
        data = load_json(PROFIT_WITHDRAWAL_STATE_FILE, {})
        return {
            "enabled_at": data.get("enabled_at", 0.0),
            "next_withdrawal_at": data.get("next_withdrawal_at", 0.0),
            "last_withdrawal_at": data.get("last_withdrawal_at", 0.0),
            "last_amount": data.get("last_amount", 0.0),
        }

    def _save_state(self):
        save_json(PROFIT_WITHDRAWAL_STATE_FILE, self._state)

    def should_check(self) -> bool:
        if not PROFIT_WITHDRAWAL_ENABLED or TEST_MODE:
            return False
        now = time.time()
        return (now - self._last_check) >= self._check_interval

    def check_and_withdraw(self):
        """Run periodically. If timer elapsed, withdraw % of cash to Dan/Tammy wallets and reset timer."""
        if not PROFIT_WITHDRAWAL_ENABLED or TEST_MODE:
            return
        self._last_check = time.time()

        dan = DAN_WALLET.strip() if DAN_WALLET else ""
        tammy = TAMMY_WALLET.strip() if TAMMY_WALLET else ""
        if not dan and not tammy:
            return
        if dan and not dan.startswith("0x"):
            dan = ""
        if tammy and not tammy.startswith("0x"):
            tammy = ""

        if not dan and not tammy:
            return

        now = time.time()
        period_sec = PROFIT_WITHDRAWAL_PERIOD_SECONDS

        # First run: set next withdrawal = now + period
        if self._state["next_withdrawal_at"] <= 0:
            self._state["enabled_at"] = now
            self._state["next_withdrawal_at"] = now + period_sec
            self._save_state()
            log.info(f"Profit withdrawal: timer started | next in {period_sec // 86400}d ({PROFIT_WITHDRAWAL_PERIOD})")
            return

        if now < self._state["next_withdrawal_at"]:
            return

        # Timer elapsed — withdraw
        balance = self.live_trader.get_balance()
        total_amount = balance * PROFIT_WITHDRAWAL_PCT
        if total_amount < PROFIT_WITHDRAWAL_MIN_USDC:
            log.info(f"Profit withdrawal: skip — amount ${total_amount:.2f} < min ${PROFIT_WITHDRAWAL_MIN_USDC}")
            self._state["next_withdrawal_at"] = now + period_sec
            self._save_state()
            return

        # Split between Dan and Tammy
        total_pct = (DAN_WALLET_PCT if dan else 0) + (TAMMY_WALLET_PCT if tammy else 0)
        if total_pct <= 0:
            return
        dan_frac = (DAN_WALLET_PCT / total_pct) if dan else 0
        tammy_frac = (TAMMY_WALLET_PCT / total_pct) if tammy else 0
        dan_amount = round(total_amount * dan_frac, 2) if dan else 0
        tammy_amount = round(total_amount * tammy_frac, 2) if tammy else 0

        all_ok = True
        if dan and dan_amount >= 0.01:
            if not self.live_trader.transfer_usdc(dan, dan_amount):
                all_ok = False
        if tammy and tammy_amount >= 0.01:
            if not self.live_trader.transfer_usdc(tammy, tammy_amount):
                all_ok = False

        if all_ok and (dan_amount >= 0.01 or tammy_amount >= 0.01):
            self._state["last_withdrawal_at"] = now
            self._state["last_amount"] = round(dan_amount + tammy_amount, 2)
            self._state["next_withdrawal_at"] = now + period_sec
            self._save_state()
            parts = []
            if dan_amount >= 0.01:
                parts.append(f"Dan ${dan_amount:.2f}")
            if tammy_amount >= 0.01:
                parts.append(f"Tammy ${tammy_amount:.2f}")
            log.info(f"Profit withdrawal: {', '.join(parts)} | next in {period_sec // 86400}d")
            self.notifier.send(
                f"💰 <b>Profit Withdrawal</b>\n"
                f"Sent {', '.join(parts)} ({PROFIT_WITHDRAWAL_PCT:.0%} of cash)\n"
                f"Next in {PROFIT_WITHDRAWAL_PERIOD}",
                "success",
            )
        else:
            self._state["next_withdrawal_at"] = now + 3600  # retry in 1h
            self._save_state()
            log.warning("Profit withdrawal: transfer failed; will retry in 1h")


class CircuitBreaker:
    """
    Monitors portfolio health and triggers emergency stop or soft pause if losses
    exceed safe thresholds. Protects real funds from catastrophic loss.

    Triggers:
    1. Portfolio drops X% from baseline (CIRCUIT_BREAKER_MAX_DRAWDOWN). Baseline starts as
       COMPOUND_STARTING_BALANCE; on soft-pause we set it to current total so breaker works from current, not hard start.
    2. Portfolio drops X% from peak value (CIRCUIT_BREAKER_PEAK_DRAWDOWN). Peak also resets to current on soft-pause.
    3. Cumulative $ lost in consecutive losing streak >= X% of portfolio (CIRCUIT_BREAKER_LOSING_STREAK_PCT)

    When CIRCUIT_BREAKER_CLOSE_POSITIONS=false: soft pause — don't close positions;
    kick bad traders, pause N sec, auto-resume + refresh leaderboard. Baseline and peak are set to current
    portfolio so the next check is from this level (no re-trip at same balance).
    """

    def __init__(self, paper: PaperPortfolio, live_trader: LiveTrader,
                 data_api: PolymarketDataAPI, notifier: Notifier,
                 cooldown: MarketCooldownTracker,
                 on_circuit_breaker_pause=None):
        """
        on_circuit_breaker_pause: optional callback(wallets: list[str]) when soft-pause triggers.
        Bot kicks those traders and replaces them.
        """
        self.paper = paper
        self.live_trader = live_trader
        self.data_api = data_api
        self.notifier = notifier
        self.cooldown = cooldown
        self.on_circuit_breaker_pause = on_circuit_breaker_pause
        self.triggered = False
        self.trigger_reason = ""
        self.last_check = 0
        self.check_interval = max(30, CIRCUIT_BREAKER_CHECK_INTERVAL_SECONDS)  # check every N seconds (env, min 30)
        self.losing_streak_traders: list[str] = []  # wallets from current losing streak

        # Load or initialize high-water mark and baseline for drawdown-from-start
        # Baseline = reference for "drawdown from start". After soft-pause we set it to current total so breaker works from current, not hard start.
        state = load_json(STATE_FILE, {})
        self.peak_portfolio_value = state.get("circuit_breaker_peak", COMPOUND_STARTING_BALANCE)
        self.baseline_portfolio_value = state.get("circuit_breaker_baseline", COMPOUND_STARTING_BALANCE)
        self.losing_streak = state.get("circuit_breaker_losing_streak", 0)
        self.losing_streak_cumulative_usd = state.get("circuit_breaker_losing_streak_usd", 0.0)
        self.paused_until = state.get("circuit_breaker_paused_until", 0.0)  # unix timestamp

    def record_trade_result(self, pnl: float, trader_wallet: str = ""):
        """Call after each closed trade. Tracks streak count + cumulative $ lost + which traders."""
        if pnl < 0:
            self.losing_streak += 1
            self.losing_streak_cumulative_usd += abs(pnl)
            if trader_wallet and trader_wallet.strip():
                w = trader_wallet.strip().lower()
                if w not in self.losing_streak_traders:
                    self.losing_streak_traders.append(w)
        else:
            self.losing_streak = 0
            self.losing_streak_cumulative_usd = 0.0
            self.losing_streak_traders = []
        self._save_state()

    def should_check(self) -> bool:
        return (CIRCUIT_BREAKER_ENABLED and
                not self.triggered and
                time.time() - self.last_check > self.check_interval)

    def check(self) -> bool:
        """Check all circuit breaker conditions. Returns True if triggered."""
        if not CIRCUIT_BREAKER_ENABLED or self.triggered:
            return self.triggered

        self.last_check = time.time()

        # LIVE: refresh cash from CLOB before portfolio math. Stale paper_portfolio.json (e.g. $5) vs real account (~$600)
        # made losing-streak % huge vs wrong denominator. Positions: use data_api midpoints so total ≈ Polymarket UI.
        if not TEST_MODE and self.live_trader:
            try:
                self.live_trader.initialize()
                bal = self.live_trader.get_balance()
                if bal is not None and bal >= 0:
                    self.paper.balance = round(bal, 2)
            except Exception as e:
                log.debug("Circuit breaker: live balance refresh: %s", e)

        portfolio_value = self.paper.get_portfolio_value(self.data_api)

        # Skip drawdown checks when portfolio value unavailable or zero — avoids repeated triggers when balance not loaded yet (e.g. startup on Fly)
        if portfolio_value <= 0:
            log.debug("Circuit breaker: skipping drawdown check (portfolio value not available or zero)")
            return False

        # If current total is below baseline/peak (e.g. restart when already down), adopt current as new baseline/peak so we don't trip on "already down" — breaker works from current total
        adopted = False
        if portfolio_value > 0 and portfolio_value < self.baseline_portfolio_value:
            self.baseline_portfolio_value = portfolio_value
            log.info("Circuit breaker baseline set to current total $%.2f (was higher; no trip on already-down state)", portfolio_value)
            adopted = True
        if portfolio_value > 0 and portfolio_value < self.peak_portfolio_value:
            self.peak_portfolio_value = portfolio_value
            log.info("Circuit breaker peak set to current total $%.2f (was higher; no trip on already-down state)", portfolio_value)
            adopted = True
        if adopted:
            self._save_state()

        # Update high-water mark when portfolio goes up
        if portfolio_value > self.peak_portfolio_value:
            self.peak_portfolio_value = portfolio_value
            self._save_state()

        # CHECK 1: Drawdown from baseline (starts as COMPOUND_STARTING_BALANCE; after soft-pause reset to current total so breaker works from current)
        if self.baseline_portfolio_value > 0:
            drawdown_from_start = (self.baseline_portfolio_value - portfolio_value) / self.baseline_portfolio_value
            if drawdown_from_start >= CIRCUIT_BREAKER_MAX_DRAWDOWN:
                self._trigger(
                    f"Portfolio dropped {drawdown_from_start:.0%} from baseline "
                    f"(${portfolio_value:,.2f} vs ${self.baseline_portfolio_value:,.2f})",
                    portfolio_value=portfolio_value)
                return True

        # CHECK 2: Drawdown from peak (high-water mark)
        if self.peak_portfolio_value > 0:
            drawdown_from_peak = (self.peak_portfolio_value - portfolio_value) / self.peak_portfolio_value
            if drawdown_from_peak >= CIRCUIT_BREAKER_PEAK_DRAWDOWN:
                self._trigger(
                    f"Portfolio dropped {drawdown_from_peak:.0%} from peak "
                    f"(${portfolio_value:,.2f} vs peak ${self.peak_portfolio_value:,.2f})",
                    portfolio_value=portfolio_value)
                return True

        # CHECK 3: Cumulative $ lost in losing streak >= X% of portfolio (scales with size)
        if (CIRCUIT_BREAKER_LOSING_STREAK_PCT > 0 and self.losing_streak > 0 and portfolio_value > 0):
            threshold_usd = portfolio_value * CIRCUIT_BREAKER_LOSING_STREAK_PCT
            if self.losing_streak_cumulative_usd >= threshold_usd:
                pct = 100 * self.losing_streak_cumulative_usd / portfolio_value
                self._trigger(
                    f"Losing streak: ${self.losing_streak_cumulative_usd:,.2f} lost ({pct:.1f}% of portfolio) "
                    f"in {self.losing_streak} consecutive losses (>= {CIRCUIT_BREAKER_LOSING_STREAK_PCT:.0%} threshold)",
                    portfolio_value=portfolio_value)
                return True
        # Legacy: count-based trigger (deprecated, set MAX_LOSING_STREAK>0 to enable)
        if (CIRCUIT_BREAKER_MAX_LOSING_STREAK > 0 and
                self.losing_streak >= CIRCUIT_BREAKER_MAX_LOSING_STREAK):
            self._trigger(
                f"{self.losing_streak} consecutive losing trades",
                portfolio_value=portfolio_value)
            return True

        return False

    def _trigger(self, reason: str, portfolio_value: float = None):
        """Emergency: either close all positions (hard) or soft-pause (kick traders, pause N sec, auto-resume).
        When portfolio_value is set and we soft-pause, baseline and peak are set to current total so breaker works from current, not hard start.
        """
        self.trigger_reason = reason

        if CIRCUIT_BREAKER_CLOSE_POSITIONS:
            # Hard stop: close all positions, permanent pause until manual reset
            self.triggered = True
            log.error("=" * 60)
            log.error(f"🚨 CIRCUIT BREAKER TRIGGERED: {reason}")
            log.error("=" * 60)
            log.error("Closing ALL open positions and pausing bot...")
            closed_count = self._close_all_positions()
            log.error(f"Closed {closed_count} positions. Bot is now PAUSED.")
            log.error("To resume: delete 'circuit_breaker_triggered' from data/bot_state.json")
            alert_msg = (
                f"🚨 CIRCUIT BREAKER TRIGGERED\n\nReason: {reason}\nClosed {closed_count} positions\n\n"
                f"Bot is now PAUSED. All positions have been sold. Review dashboard before restarting."
            )
            self.notifier.send(alert_msg, "error")
            self.notifier.send_error_email(
                RuntimeError(f"Circuit breaker: {reason}"),
                f"Closed {closed_count} positions"
            )
            write_error_file(
                RuntimeError(f"Circuit breaker: {reason}"),
                f"CIRCUIT BREAKER — closed {closed_count} positions"
            )
        else:
            # Soft pause: keep positions, kick bad traders, pause N sec, then auto-resume
            # Reset baseline and peak to current total so circuit breaker works from current, not hard/soft start (won't re-trip on same level)
            if portfolio_value is not None and portfolio_value > 0:
                self.baseline_portfolio_value = portfolio_value
                self.peak_portfolio_value = portfolio_value
                log.info("Circuit breaker baseline/peak set to current total $%.2f (next checks from this level)", portfolio_value)
            pause_sec = max(0, CIRCUIT_BREAKER_PAUSE_SECONDS)
            self.paused_until = time.time() + pause_sec
            log.warning("=" * 60)
            log.warning(f"⚠️  CIRCUIT BREAKER (soft): {reason}")
            log.warning("=" * 60)
            log.warning(f"Keeping positions. Kicking bad trader(s). Pausing new trades for {pause_sec}s, then auto-resume.")
            # Kick traders who caused the losing streak
            if CIRCUIT_BREAKER_KICK_TRADERS and self.losing_streak_traders and self.on_circuit_breaker_pause:
                try:
                    self.on_circuit_breaker_pause(list(self.losing_streak_traders))
                except Exception as e:
                    log.error(f"Circuit breaker kick callback failed: {e}")
            # Reset streak so we don't re-trigger immediately on resume
            self.losing_streak = 0
            self.losing_streak_cumulative_usd = 0.0
            self.losing_streak_traders = []
            alert_msg = (
                f"⚠️ CIRCUIT BREAKER (soft pause)\n\nReason: {reason}\n"
                f"Keeping positions. Kicked bad trader(s). Pausing new trades for {pause_sec}s.\n"
                f"Bot will auto-resume and refresh leaderboard."
            )
            self.notifier.send(alert_msg, "warning")

        self._save_state()

    def _close_all_positions(self) -> int:
        """Sell every open position."""
        positions = self.paper.get_positions_for_tp_sl()
        closed = 0
        failed_condition_ids = []

        for pos in positions:
            token_id = pos.get("token_id", "")
            condition_id = pos.get("condition_id", "")
            outcome = pos.get("outcome", "")
            size = pos.get("size", 0)
            title = pos.get("title", "?")

            if size <= 0:
                continue

            # Get current price
            current_price = 0.0
            if token_id:
                current_price = self.data_api.get_market_midpoint(token_id)
            if current_price <= 0:
                current_price = pos.get("avg_price", 0.5)  # fallback to entry

            try:
                if TEST_MODE:
                    self.paper.execute_trade(
                        condition_id=condition_id, side="SELL", outcome=outcome,
                        size=size, price=current_price, title=title,
                        token_id=token_id, reason="Circuit Breaker",
                    )
                else:
                    if token_id:
                        self.live_trader.place_market_order(
                            token_id, "SELL", size, current_price, condition_id=condition_id or None
                        )
                    # Also update paper tracker
                    self.paper.execute_trade(
                        condition_id=condition_id, side="SELL", outcome=outcome,
                        size=size, price=current_price, title=title,
                        token_id=token_id, reason="Circuit Breaker",
                    )

                # Release cooldown
                self.cooldown.remove_allocation(condition_id, size * pos.get("avg_price", 0))

                # PnL for dashboard win rate / total PnL
                entry_price = pos.get("avg_price", 0) or 0.5
                close_pnl = round((current_price - entry_price) * size, 2)

                # Log the trade (include pnl so dashboard total PnL and win rate update)
                trade_log = load_json(TRADES_LOG_FILE, [])
                cb_entry = {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "mode": "PAPER" if TEST_MODE else "LIVE",
                    "side": "SELL",
                    "outcome": outcome,
                    "title": title,
                    "copy_size": size,
                    "price": current_price,
                    "cost": round(size * (pos.get("avg_price") or 0.5), 2),
                    "pnl": close_pnl,
                    "reason": "Circuit Breaker – emergency close",
                    "exit_type": "circuit_breaker",
                    "auto_exit": True,
                    "success": True,
                    "closed_trader_wallet": pos.get("trader_wallet", ""),
                }
                # Duration from opened_at
                oa = pos.get("opened_at", "")
                if oa:
                    try:
                        od = datetime.fromisoformat(oa.replace("Z", "+00:00"))
                        if od.tzinfo is None:
                            od = od.replace(tzinfo=timezone.utc)
                        secs = (datetime.now(timezone.utc) - od).total_seconds()
                        cb_entry["duration_seconds"] = round(secs, 0)
                        m = int(secs // 60)
                        cb_entry["duration"] = f"{m}m" if m < 60 else f"{m // 60}h {m % 60}m"
                    except Exception:
                        pass
                trade_log.append(cb_entry)
                save_json(TRADES_LOG_FILE, _prune_trades_log(trade_log))

                closed += 1
                log.info(f"  CLOSED: {title} ({outcome}) – {size:.1f} shares @ ${current_price:.3f}")

            except Exception as e:
                log.error(f"  FAILED to close {title}: {e}")
                write_error_file(e, f"circuit_breaker_close {title}")
                if condition_id:
                    failed_condition_ids.append(condition_id)

        if failed_condition_ids:
            state = load_json(STATE_FILE, {})
            state["circuit_breaker_failed_closes"] = failed_condition_ids
            save_json(STATE_FILE, state)
        if closed < len(positions):
            failed = len(positions) - closed
            log.warning(f"Circuit breaker closed {closed}/{len(positions)} positions; "
                        f"{failed} failed – check manually.")
            self.notifier.send(
                f"⚠️ Circuit breaker: closed {closed}/{len(positions)} positions; {failed} failed – check Polymarket manually.",
                "error",
            )
        return closed

    def is_triggered(self) -> bool:
        """Check if circuit breaker is permanently triggered (requires manual reset)."""
        if self.triggered:
            return True
        state = load_json(STATE_FILE, {})
        if state.get("circuit_breaker_triggered"):
            self.triggered = True
            self.trigger_reason = state.get("circuit_breaker_reason", "previously triggered")
            return True
        return False

    def is_paused(self) -> bool:
        """True when soft-paused (no new trades until auto-resume)."""
        if self.paused_until <= 0:
            state = load_json(STATE_FILE, {})
            self.paused_until = state.get("circuit_breaker_paused_until", 0.0)
        return self.paused_until > 0 and time.time() < self.paused_until

    def try_auto_resume(self) -> bool:
        """If pause expired, clear state and return True so bot can refresh leaderboard."""
        if self.paused_until <= 0:
            return False
        if time.time() < self.paused_until:
            return False
        log.info("Circuit breaker: pause expired — auto-resuming. Refreshing leaderboard.")
        self.paused_until = 0.0
        self.losing_streak = 0
        self.losing_streak_cumulative_usd = 0.0
        self.losing_streak_traders = []
        self._save_state()
        return True

    def _save_state(self):
        state = load_json(STATE_FILE, {})
        state["circuit_breaker_peak"] = self.peak_portfolio_value
        state["circuit_breaker_baseline"] = self.baseline_portfolio_value
        state["circuit_breaker_losing_streak"] = self.losing_streak
        state["circuit_breaker_losing_streak_usd"] = self.losing_streak_cumulative_usd
        if self.paused_until > 0:
            state["circuit_breaker_paused_until"] = self.paused_until
        else:
            state.pop("circuit_breaker_paused_until", None)
        if self.triggered:
            state["circuit_breaker_triggered"] = True
            state["circuit_breaker_reason"] = self.trigger_reason
        save_json(STATE_FILE, state)

    def reset(self):
        """Manually reset the circuit breaker (called when user restarts with intent)."""
        self.triggered = False
        self.trigger_reason = ""
        self.losing_streak = 0
        self.losing_streak_cumulative_usd = 0.0
        self.losing_streak_traders = []
        self.paused_until = 0.0
        state = load_json(STATE_FILE, {})
        state.pop("circuit_breaker_triggered", None)
        state.pop("circuit_breaker_reason", None)
        state.pop("circuit_breaker_paused_until", None)
        state["circuit_breaker_losing_streak"] = 0
        state.pop("circuit_breaker_losing_streak_usd", None)
        # Leave peak and baseline as-is so drawdown is still from current level after manual reset
        save_json(STATE_FILE, state)
        log.info("Circuit breaker reset")


# ---------------------------------------------------------------------------
# Sports WebSocket (real-time game state: ended, near-end, live → skip sports BUYs)
# ---------------------------------------------------------------------------
class SportsWebSocketClient:
    """
    Polymarket Sports WebSocket: wss://sports-api.polymarket.com/ws
    Receives sport_result-style messages with game state (status, ended, period, live).
    Used to skip copying sports BUYs when the game is ended, near end, or (optionally) live.
    Also used to defer stop-loss / underwater trailing while pre-game (not live) to reduce pre-tip exits.
    """

    def __init__(self):
        self._ws = None
        self._thread = None
        self._running = False
        self._lock = threading.Lock()
        self._game_state: dict[str, dict] = {}  # slug -> {ended, status, period, live}
        self._last_error_log = 0.0

    def _get_game_state(self, slug: str) -> Optional[dict]:
        with self._lock:
            return self._game_state.get(slug)

    def should_skip_sports_buy(self, market: dict) -> tuple[bool, str]:
        """
        Returns (True, reason) if we should skip this sports BUY.
        Returns (False, "") if we should allow the trade (fail open when no WS data).
        """
        if not SPORTS_SKIP_WHEN_ENDED and not SPORTS_SKIP_WHEN_NEAR_END and not SPORTS_SKIP_WHEN_STARTED:
            return False, ""
        with self._lock:
            games = list(self._game_state.items())
        if not games:
            return False, ""

        league, date_str = self._extract_league_and_date(market)
        if not league or not date_str:
            return False, ""

        candidates = []
        for slug, state in games:
            parts = slug.split("-")
            if len(parts) >= 4:
                s_league = parts[0].lower()
                s_date = "-".join(parts[-3:])
                if s_league == league.lower() and s_date == date_str:
                    candidates.append((slug, state))

        for _slug, state in candidates:
            ended = state.get("ended", False)
            status = (state.get("status") or "").strip()
            period = (state.get("period") or "").strip().lower()
            if SPORTS_SKIP_WHEN_ENDED and (ended or status.lower() in (
                "final", "f/ot", "f/so", "finished", "ended", "awarded", "canceled", "postponed"
            )):
                return True, f"Game ended ({status})"
            if SPORTS_SKIP_WHEN_NEAR_END and not ended and period and any(p in period for p in SPORTS_NEAR_END_PERIODS):
                return True, f"Game near end (period {state.get('period', period)})"
            if SPORTS_SKIP_WHEN_STARTED and not ended and state.get("live") is True:
                return True, "Game in progress (live)"

        return False, ""

    def should_defer_sports_stop_loss(self, market: dict) -> tuple[bool, str]:
        """
        When True, skip stop-loss (and underwater trailing) this cycle: WS says pre-game
        (not live, not ended). After the game is live or finished, returns False so exits can fire.
        Fail open (no defer) when no WS data or league/date cannot be matched.
        """
        if not SPORTS_DEFER_STOP_LOSS_PRE_GAME:
            return False, ""
        if not SPORTS_WEBSOCKET_ENABLED:
            return False, ""
        with self._lock:
            games = list(self._game_state.items())
        if not games:
            return False, ""
        league, date_str = self._extract_league_and_date(market)
        if not league or not date_str:
            return False, ""
        candidates = []
        for slug, state in games:
            parts = slug.split("-")
            if len(parts) >= 4:
                s_league = parts[0].lower()
                s_date = "-".join(parts[-3:])
                if s_league == league.lower() and s_date == date_str:
                    candidates.append((slug, state))
        if not candidates:
            return False, ""
        any_live = False
        any_ended = False
        for _slug, state in candidates:
            ended = state.get("ended", False)
            status = (state.get("status") or "").strip()
            if ended or status.lower() in (
                "final", "f/ot", "f/so", "finished", "ended", "awarded", "canceled", "postponed"
            ):
                any_ended = True
            if state.get("live") is True:
                any_live = True
        if any_ended or any_live:
            return False, ""
        return True, "pre-game (defer SL — not live yet)"

    def _extract_league_and_date(self, market: dict) -> tuple[Optional[str], Optional[str]]:
        """Extract league (series slug) and YYYY-MM-DD date from market/event."""
        league = None
        date_str = None
        events = market.get("events") or []
        ev = events[0] if events else market
        series = ev.get("series") or []
        if series:
            league = (series[0].get("slug") or "").strip()
        if not league:
            league = (ev.get("seriesSlug") or ev.get("slug", "").split("-")[0] or "").strip()
        end_iso = market.get("endDateIso") or ev.get("endDateIso") or ""
        if not end_iso and (market.get("endDate") or ev.get("endDate")):
            try:
                raw = (market.get("endDate") or ev.get("endDate") or "").replace("Z", "")
                date_str = raw[:10] if len(raw) >= 10 else None
            except Exception:
                pass
        else:
            date_str = end_iso[:10] if end_iso and len(end_iso) >= 10 else None
        return league or None, date_str or None

    def start(self):
        if not SPORTS_WEBSOCKET_ENABLED:
            return
        try:
            import websocket
            self._running = True
            self._thread = threading.Thread(target=self._ws_loop, daemon=True)
            self._thread.start()
            log.info("Sports WebSocket started (game state for skip ended/near-end/live BUYs)")
        except ImportError:
            log.warning("websocket-client not installed – sports game state unavailable")

    def stop(self):
        self._running = False
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass

    def _ws_loop(self):
        import websocket
        while self._running:
            try:
                ws = websocket.WebSocketApp(
                    SPORTS_WS_URL,
                    on_open=self._on_open,
                    on_message=self._on_message,
                    on_error=self._on_error,
                    on_close=self._on_close,
                )
                self._ws = ws
                ws.run_forever(ping_interval=None, ping_timeout=None)
            except Exception as e:
                now = time.time()
                if now - self._last_error_log > 60:
                    log.warning(f"Sports WebSocket error: {e}")
                    self._last_error_log = now
            if self._running:
                time.sleep(5)

    def _on_open(self, ws):
        log.debug("Sports WebSocket connected")

    def _on_message(self, ws, message):
        try:
            if message == "ping":
                ws.send("pong")
                return
            data = json.loads(message) if isinstance(message, str) else message
            if not isinstance(data, dict):
                return
            slug = (data.get("slug") or "").strip()
            if not slug:
                return
            with self._lock:
                self._game_state[slug] = {
                    "ended": bool(data.get("ended")),
                    "status": data.get("status") or "",
                    "period": data.get("period") or "",
                    "live": bool(data.get("live")),
                }
                if len(self._game_state) > 500:
                    keys = list(self._game_state.keys())[:100]
                    for k in keys:
                        del self._game_state[k]
        except Exception:
            pass

    def _on_error(self, ws, error):
        pass

    def _on_close(self, ws, close_status_code, close_msg):
        pass


# ---------------------------------------------------------------------------
# WebSocket Trade Detector (optional, for faster detection)
# ---------------------------------------------------------------------------
class WebSocketTradeDetector:
    """
    Polymarket Market Channel: subscribe by asset_ids to get last_trade_price.
    When we get last_trade_price we trigger immediate poll (no maker/taker on market channel).
    Requires valid subscription: type "market" + assets_ids. PING every 10s to keep connection.

    Wallets: these are the *copied traders'* proxyWallet addresses (from leaderboard),
    not your trading wallet. The bot passes top_traders' proxyWallet list here and
    updates it on leaderboard refresh. No env list needed.
    """

    def __init__(self, tracked_wallets: list[str], on_trade_callback, get_asset_ids=None):
        self.tracked_wallets = set(w.lower() for w in tracked_wallets)
        self.on_trade = on_trade_callback
        self.get_asset_ids = get_asset_ids  # callable returning list of token IDs for subscription
        self._ws = None
        self._thread = None
        self._ping_thread = None
        self._running = False
        self._last_error_log_time = 0  # throttle WebSocket error log spam
        self._ws_error_log_interval = 60  # seconds

    def start(self):
        if not WEBSOCKET_ENABLED:
            return
        try:
            import websocket
            self._running = True
            self._thread = threading.Thread(target=self._ws_loop, daemon=True)
            self._thread.start()
            log.info("WebSocket trade detector started")
        except ImportError:
            log.warning("websocket-client not installed – falling back to polling")
            log.warning("Install with: pip install websocket-client")

    def stop(self):
        self._running = False
        if self._ping_thread and self._ping_thread.is_alive():
            self._ping_thread = None
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass

    def update_wallets(self, wallets: list[str]):
        self.tracked_wallets = set(w.lower() for w in wallets)

    def update_subscription(self):
        """Refresh subscribed asset_ids so we get last_trade_price for current positions + trader activity."""
        if not self._ws or not callable(self.get_asset_ids):
            return
        try:
            asset_ids = list(self.get_asset_ids() or [])[:200]
            if not asset_ids:
                return
            msg = json.dumps({
                "assets_ids": asset_ids,
                "operation": "subscribe",
                "custom_feature_enabled": True,
            })
            self._ws.send(msg)
            log.debug(f"WebSocket: updated subscription to {len(asset_ids)} asset(s)")
        except Exception as e:
            log.debug(f"WebSocket update_subscription: {e}")

    def _ws_loop(self):
        import websocket

        while self._running:
            try:
                ws = websocket.WebSocketApp(
                    WS_URL,
                    on_open=self._on_open,
                    on_message=self._on_message,
                    on_error=self._on_error,
                    on_close=self._on_close,
                )
                self._ws = ws
                ws.run_forever(ping_interval=None, ping_timeout=None)
            except Exception as e:
                log.warning(f"WebSocket error: {e}")
            if self._running:
                time.sleep(5)

    def _start_ping_loop(self, ws):
        """Polymarket requires app-level PING every 10s."""
        def ping_loop():
            while self._running and self._ws and ws == self._ws:
                time.sleep(10)
                if not self._running or self._ws != ws:
                    break
                try:
                    ws.send("PING")
                except Exception:
                    break
        self._ping_thread = threading.Thread(target=ping_loop, daemon=True)
        self._ping_thread.start()

    def _on_open(self, ws):
        log.debug("WebSocket connected")
        # Polymarket market channel: must subscribe with type "market" and assets_ids
        asset_ids = []
        if callable(self.get_asset_ids):
            try:
                asset_ids = list(self.get_asset_ids() or [])[:200]
            except Exception as e:
                log.debug(f"WebSocket get_asset_ids: {e}")
        subscribe_msg = json.dumps({
            "assets_ids": asset_ids,
            "type": "market",
            "custom_feature_enabled": True,
        })
        ws.send(subscribe_msg)
        if asset_ids:
            log.debug(f"WebSocket subscribed to {len(asset_ids)} asset(s)")
        else:
            log.debug("WebSocket subscribed (no assets yet)")

        def _deferred_resub():
            time.sleep(45)
            if self._running and self._ws:
                self.update_subscription()
                log.debug("WebSocket: deferred re-subscription after startup API calls completed")

        threading.Thread(target=_deferred_resub, daemon=True).start()
        self._start_ping_loop(ws)

    def _on_message(self, ws, message):
        try:
            if message == "PONG":
                return
            data = json.loads(message)
            # Market channel: last_trade_price (no maker/taker) — trigger immediate poll
            if data.get("event_type") == "last_trade_price":
                log.debug("WebSocket: last_trade_price — triggering poll")
                self.on_trade(data)
        except Exception as e:
            log.debug(f"WebSocket message parse error: {e}")

    def _on_error(self, ws, error):
        now = time.time()
        if now - self._last_error_log_time >= self._ws_error_log_interval:
            log.warning(f"WebSocket error: {error}")
            self._last_error_log_time = now
        else:
            log.debug(f"WebSocket error (throttled): {error}")

    def _on_close(self, ws, close_status_code, close_msg):
        log.debug(f"WebSocket closed (code={close_status_code})")


# ---------------------------------------------------------------------------
# Backtest Engine
# ---------------------------------------------------------------------------
class BacktestEngine:
    """Replay historical trader activity to estimate past performance."""

    def __init__(self, data_api: PolymarketDataAPI):
        self.data_api = data_api

    def run_backtest(self, wallet: str, days_back: int = 30,
                     copy_ratio: float = 0.10, max_per_trade: float = 50,
                     starting_balance: float = 1000) -> dict:
        """
        Simulate what would have happened if you had been copying this
        trader's activity over the past N days.
        """
        log.info(f"Running backtest for {wallet[:10]}... ({days_back} days)")

        # Fetch historical trades
        end_ts = int(time.time())
        start_ts = end_ts - (days_back * 86400)
        try:
            trades = self.data_api.get_user_activity(
                wallet=wallet, limit=500, trade_type="TRADE"
            )
        except Exception as e:
            log.error(f"Backtest data fetch failed: {e}")
            return {"error": str(e)}

        # Filter to time window
        trades = [t for t in trades if t.get("timestamp", 0) >= start_ts]
        trades.sort(key=lambda t: t.get("timestamp", 0))

        if not trades:
            return {"error": "No trades found in time window", "wallet": wallet}

        # Simulate
        balance = starting_balance
        positions = {}
        trade_results = []
        total_pnl = 0
        wins = 0
        losses = 0

        for t in trades:
            side = t.get("side", "BUY")
            price = t.get("price", 0)
            original_size = t.get("size", 0)
            condition_id = t.get("conditionId", "")
            outcome = t.get("outcome", "Yes")
            title = t.get("title", "?")

            if price <= 0 or price > MAX_PRICE or price < MIN_PRICE:
                continue

            copy_size = original_size * copy_ratio
            usdc_cost = copy_size * price
            if usdc_cost > max_per_trade:
                copy_size = max_per_trade / price
                usdc_cost = max_per_trade

            key = f"{condition_id}_{outcome}"

            if side == "BUY":
                if usdc_cost > balance:
                    continue
                balance -= usdc_cost
                if key in positions:
                    pos = positions[key]
                    total_sz = pos["size"] + copy_size
                    pos["avg_price"] = ((pos["avg_price"] * pos["size"]) + (price * copy_size)) / total_sz
                    pos["size"] = total_sz
                else:
                    positions[key] = {"size": copy_size, "avg_price": price, "title": title}

            elif side == "SELL":
                if key in positions:
                    pos = positions[key]
                    sell_size = min(copy_size, pos["size"])
                    pnl = sell_size * (price - pos["avg_price"])
                    balance += sell_size * price
                    total_pnl += pnl
                    if pnl > 0:
                        wins += 1
                    else:
                        losses += 1
                    pos["size"] -= sell_size
                    if pos["size"] <= 0.01:
                        del positions[key]
                    trade_results.append({"pnl": round(pnl, 2), "title": title})

        # Calculate unrealized PnL (approximate – use last known price)
        unrealized = sum(pos["size"] * pos["avg_price"] for pos in positions.values())

        result = {
            "wallet": wallet,
            "days": days_back,
            "starting_balance": starting_balance,
            "ending_balance": round(balance, 2),
            "total_realized_pnl": round(total_pnl, 2),
            "unrealized_value": round(unrealized, 2),
            "total_trades_copied": len(trades),
            "closed_trades": wins + losses,
            "wins": wins,
            "losses": losses,
            "win_rate": round(wins / (wins + losses), 2) if (wins + losses) > 0 else 0,
            "return_pct": round((balance - starting_balance) / starting_balance * 100, 2),
            "open_positions": len(positions),
            "copy_ratio": copy_ratio,
            "max_per_trade": max_per_trade,
        }

        log.info(f"Backtest result: balance ${result['ending_balance']}, "
                 f"PnL ${result['total_realized_pnl']}, "
                 f"WR {result['win_rate']:.0%}, "
                 f"return {result['return_pct']}%")

        return result

    def backtest_top_traders(self, traders: list, days_back: int = 30) -> list:
        """Run backtest on all tracked traders and save results."""
        results = []
        for t in traders:
            wallet = t.get("proxyWallet", "")
            name = t.get("userName") or "anon"
            if not wallet:
                continue
            result = self.run_backtest(wallet, days_back)
            result["trader_name"] = name
            result["trader_rank"] = t.get("rank", "?")
            results.append(result)
            time.sleep(1)  # rate limit

        save_json(BACKTEST_FILE, {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "days_back": days_back,
            "results": results,
        })
        return results


def _get_trader_daily_usdc_data():
    """Return {date: str, by_wallet: {wallet: usdc}} for today; resets if date changed."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    data = load_json(TRADER_DAILY_USDC_FILE, {})
    if not isinstance(data, dict):
        data = {}
    if data.get("date") != today:
        data = {"date": today, "by_wallet": {}}
    return data


def _trader_daily_usdc_used(wallet: str) -> float:
    """Return total USDC copied from this trader today (for per-trader daily cap)."""
    if not wallet:
        return 0.0
    data = _get_trader_daily_usdc_data()
    return float(data.get("by_wallet", {}).get(wallet.strip().lower(), 0) or 0)


def _record_trader_daily_usdc(wallet: str, usdc_amount: float):
    """Record USDC copied from this trader today (after successful copy)."""
    if not wallet or usdc_amount <= 0:
        return
    data = _get_trader_daily_usdc_data()
    key = wallet.strip().lower()
    data.setdefault("by_wallet", {})[key] = data["by_wallet"].get(key, 0) + usdc_amount
    save_json(TRADER_DAILY_USDC_FILE, data)


def _do_paper_reset(*, log_fn, warn_fn, debug_fn):
    """Wipe all paper data (data/*.json, optionally logs). Call before web server so dashboard never shows stale data."""
    import glob
    data_path = DATA_DIR.resolve()
    log_fn("=" * 60)
    log_fn("  PAPER RESET: Wiping all data for fresh start")
    log_fn(f"  DATA_DIR (wiping): {data_path}")
    log_fn("  (Set PAPER_RESET_ON_START=false to keep history)")
    log_fn("  (On Railway: set DATA_DIR env if bot/dashboard use different paths)")
    log_fn("=" * 60)
    state_before = load_json(STATE_FILE, {})
    last_email_date = state_before.get("last_email_date", "")
    for f in glob.glob(str(DATA_DIR / "*.json")):
        try:
            os.remove(f)
            debug_fn(f"  Removed: {f}")
        except Exception as e:
            warn_fn(f"  PAPER RESET: failed to remove {f}: {e} (check path and permissions)")
    if PAPER_RESET_WIPE_LOGS:
        for f in glob.glob(str(LOG_DIR / "*.log")):
            try:
                os.remove(f)
            except Exception:
                pass
    for f in glob.glob(str(ERROR_DIR / "error_*.txt")):
        try:
            os.remove(f)
        except Exception:
            pass
    if last_email_date:
        save_json(STATE_FILE, {"last_email_date": last_email_date})
        debug_fn(f"  Preserved last_email_date={last_email_date} (won't resend today)")
    log_fn(f"  Starting balance: ${COMPOUND_STARTING_BALANCE:,.2f}")


def paper_reset_if_enabled():
    """Run paper reset before web server if TEST_MODE and PAPER_RESET_ON_START. Ensures dashboard never shows stale pre-reset data."""
    if TEST_MODE and PAPER_RESET_ON_START:
        _do_paper_reset(log_fn=print, warn_fn=print, debug_fn=lambda _: None)


# ---------------------------------------------------------------------------
# Core Bot Logic (enhanced)
# ---------------------------------------------------------------------------
class CopyTradingBot:
    """
    Main bot with all features integrated:
    - Multi-leaderboard strategy
    - Win-rate filtering
    - Whale-size weighting
    - TP/SL management
    - Market category filtering
    - Per-market cooldowns
    - Balance monitoring
    - WebSocket detection
    - Telegram + Discord alerts
    """

    def __init__(self):
        # Auto-reset paper trading data on startup (TEST only)
        if TEST_MODE and PAPER_RESET_ON_START:
            self._reset_paper_data()
        elif TEST_MODE:
            log.info("  Paper data: keeping existing (PAPER_RESET_ON_START=false)")
        else:
            log.info("  LIVE: state/paper not wiped; positions synced from chain if POSITION_SYNC_ENABLED")

        self.data_api = PolymarketDataAPI()
        self.paper = PaperPortfolio(starting_balance=COMPOUND_STARTING_BALANCE)
        if TEST_MODE and PAPER_RESET_ON_START:
            self.paper._save()  # persist reset balance so dashboard and next load see it
        self.live_trader = LiveTrader() if not TEST_MODE else None
        self.notifier = Notifier()
        self.cooldown = MarketCooldownTracker()
        self.win_rate_analyzer = WinRateAnalyzer(self.data_api, cache_ttl=TRADER_STATS_CACHE_TTL)
        self.circuit_breaker = CircuitBreaker(
            self.paper, self.live_trader if self.live_trader else LiveTrader(),
            self.data_api, self.notifier, self.cooldown,
            on_circuit_breaker_pause=lambda wallets: self._on_circuit_breaker_pause(wallets),
        )
        self.sports_ws_client = SportsWebSocketClient()
        self.tp_sl_manager = TPSLManager(
            self.data_api, self.paper,
            self.live_trader if self.live_trader else LiveTrader(),
            self.notifier, self.cooldown, self.circuit_breaker,
            on_trade_closed=lambda wallet, pnl, exit_type=None: self._track_trader_performance(wallet, pnl, exit_type),
            sports_ws_client=self.sports_ws_client,
        )
        self.profit_withdrawal_manager = ProfitWithdrawalManager(
            self.live_trader if self.live_trader else LiveTrader(),
            self.notifier,
        )
        self.backtest_engine = BacktestEngine(self.data_api)
        self.daily_digest = DailyDigest(self.notifier)
        self.ws_detector = None

        # State
        self.top_traders: list[dict] = []
        self._ensemble_cache: dict[str, int] = {}  # condition_id -> count of our traders with position
        self.seen_trades: set[str] = set()
        # One stdout/dashboard row per (trade hash, status, reason) — skips that repeat every poll (max pos, copy small, etc.)
        self._trade_activity_log_dedupe_keys: set[str] = set()
        self.last_leaderboard_refresh = 0.0
        self.last_balance_check = 0.0
        self.balance_paused = False
        self.running = True
        self.live_daily_pnl = 0.0
        self.live_daily_pnl_date = ""
        # Per-trader performance: {wallet: {"wins": 0, "losses": 0, "streak": 0}}
        self.trader_performance: dict[str, dict] = {}
        # Crypto blocks we've applied (for kick): wallet -> list of block timestamps (used so crypto-heavy traders get kicked)
        self._crypto_block_times: dict[str, list[float]] = {}
        # Blocked-keyword skips (BLOCKED_MARKET_KEYWORDS) — same rolling window for kick
        self._blocked_keyword_times: dict[str, list[float]] = {}
        # Throttle "SKIP (kicked)" log per wallet to avoid spam when activity API returns many trades from same kicked trader
        self._last_kicked_skip_log: dict[str, float] = {}  # wallet -> last log time
        # Throttle duplicate SKIP (risk) for startup copy-SELL window — many activity rows per market in one poll
        self._last_startup_skip_risk_log: dict[tuple[str, str], float] = {}  # (reason, title) -> last INFO log time
        # SELL dedupe: (condition_id, outcome) -> close time; skip duplicate SELLs for same market within 2 min
        self._sell_closed_at: dict[str, float] = {}
        # Last successful copy-BUY time per (leader_wallet|condition_id) — LEADER_BUY_COOLDOWN_SAME_MARKET_SEC
        self._leader_market_last_buy_ts: dict[str, float] = {}
        # Skip token_id for N min after "orderbook does not exist" so we don't retry same dead market every poll
        self._dead_orderbook_until: dict[str, float] = {}  # token_id -> unix time until retry allowed
        # Trade activity log (when LOG_ALL_TRADE_ACTIVITY) for dashboard
        self._trade_activity: list[dict] = load_json(TRADE_ACTIVITY_FILE, []) or []
        # When bot started — set at start of run() (before leaderboard) so no-copy window includes init/sync
        self._bot_start_time = 0.0
        # Pending small BUYs (cross-poll) keyed by (wallet, condition_id, outcome) — merged notional until copy ≥ MIN or timeout
        self._pending_buy_agg = {}  # (wallet, cid, outcome) -> {"first_ts", "trade"}
        self._market_end_ttl_cache = {}  # condition_id -> (ts, hours_to_end or None)

        # Load state — one-time migration when trade-hash scheme changes (BOT_REVIEW §4.4)
        state = load_json(STATE_FILE, {})
        _ver = int(state.get("seen_trades_hash_version", 0) or 0)
        if _ver < SEEN_TRADES_HASH_VERSION:
            log.warning(
                "seen_trades: dedupe hash v%s → v%s — clearing dedupe set (one-time; stable ids, no timestamp jitter)",
                _ver,
                SEEN_TRADES_HASH_VERSION,
            )
            state["seen_trades"] = []
            state["seen_trades_hash_version"] = SEEN_TRADES_HASH_VERSION
            save_json(STATE_FILE, state)
        self.seen_trades = set(state.get("seen_trades", []))

        mode_str = "TEST (paper trading)" if TEST_MODE else "LIVE (real money!)"
        log.info("=" * 60)
        log.info(f"  Polymarket Copy Trading Bot v2")
        log.info(f"  Mode: {mode_str}")
        if TEST_MODE:
            log.warning(
                "  >>> PAPER / TEST MODE — NOT LIVE — no real CLOB orders "
                "(set TEST_MODE=false in env + Fly secrets for real money) <<<"
            )
        else:
            log.warning(
                "  >>> LIVE MODE — REAL MONEY — orders go to Polymarket CLOB <<<"
            )
        log.info(f"  DATA_DIR: {DATA_DIR.resolve()} (set DATA_DIR env to override, e.g. on Railway)")
        if not TEST_MODE and self.live_trader:
            wallet = self.live_trader.get_wallet_address()
            if wallet:
                log.info(f"  LIVE wallet (last 6): ...{wallet[-6:] if len(wallet) >= 6 else wallet}")
        log.info(f"  Copy ratio: {COPY_RATIO}x  |  Max/trade: ${MAX_POSITION_USDC}  |  Min copy: ${MIN_TRADE_USDC}  |  Near-res skip: <{NEAR_RESOLUTION_HOURS}h and (small or price>={PRICE_SKIP_NEAR_RESOLUTION})")
        if LOW_PRICE_COPY_MULT > 0 and LOW_PRICE_THRESHOLD > 0:
            log.info(
                f"  Low-price copy mult: ON — $/share < {_fmt_price_for_log(LOW_PRICE_THRESHOLD)} → ×{LOW_PRICE_COPY_MULT}"
            )
        if USE_FULL_SIZE_WHEN_COPY_SMALL:
            log.info(f"  Use full size when copy small: ON (catch trades where scaled < ${MIN_TRADE_USDC})")
        if AGGREGATE_SMALL_BUYS_SAME_MARKET:
            log.info("  Aggregate leader BUYs in same poll: ON (sum fills → one VWAP copy per market/outcome/trader)")
        else:
            log.info("  Aggregate leader BUYs in same poll: OFF (largest single row per market/outcome/trader)")
        if AGGREGATE_SMALL_BUYS_PENDING_MINUTES > 0:
            log.info(f"  Pending small BUY buffer: ON (merge across polls up to {AGGREGATE_SMALL_BUYS_PENDING_MINUTES:.0f} min until copy ≥ ${MIN_TRADE_USDC})")
        if STARTUP_WARMUP_SECONDS > 0 and MAX_POSITION_USDC_STARTUP > 0:
            log.info(f"  Startup warmup: first {STARTUP_WARMUP_SECONDS}s max $/trade = ${MAX_POSITION_USDC_STARTUP}")
        if STARTUP_NO_COPY_MINUTES > 0:
            startup_msg = (f"LIVE: skip all BUYs" if not TEST_MODE else
                           f"{'skip losing only (copy neutral/profit)' if STARTUP_SKIP_LOSING_ONLY else 'skip all BUYs'}")
            log.info(f"  Startup: first {STARTUP_NO_COPY_MINUTES} min — {startup_msg}"
                     + (f"; skip price < {STARTUP_MIN_PRICE}" if TEST_MODE and STARTUP_MIN_PRICE > 0 else ""))
            if not TEST_MODE and LOG_LEADER_ACTIVITY_TO_BOT_LOG:
                log.info(
                    "  Leader activity still mirrored to logs (SKIP … no-copy window); LIVE BUY copies start after the window"
                )
                if STARTUP_LEADER_SNAPSHOT:
                    log.info(
                        "  Startup SNAPSHOT: recent leader BUY/SELL per trader when rows are already seen (so fly logs show feed during no-copy)"
                    )
            if not TEST_MODE and STARTUP_NO_COPY_MARK_SEEN:
                log.info("  Startup: LIVE skipped BUY rows → marked seen (no post-window burst); set STARTUP_NO_COPY_MARK_SEEN=false to retry")
        if STARTUP_MAX_TRADE_AGE_MINUTES > 0:
            log.info(f"  Startup: stricter max trade age = {STARTUP_MAX_TRADE_AGE_MINUTES} min (first poll)")
        if STARTUP_SKIP_COPY_SELL_MINUTES > 0:
            log.info(
                f"  Startup: skip copy-SELL for first {STARTUP_SKIP_COPY_SELL_MINUTES} min "
                "(avoids fake gains on load + early leader exits right after deploy)"
            )
        if MULTI_LEADERBOARD_ENABLED:
            log.info(f"  Top {NUM_TRADERS_TO_COPY} traders  |  Periods: Day, Week, Month "
                     f"(multi: {MULTI_DAY}/{MULTI_WEEK}/{MULTI_MONTH}  trending: {TRENDING_DAY}/{TRENDING_WEEK}/{TRENDING_MONTH})")
        else:
            log.info(f"  Top {NUM_TRADERS_TO_COPY} traders  |  Period: {LEADERBOARD_PERIOD} (single leaderboard)")
        log.info(f"  Poll: {POLL_INTERVAL_SECONDS}s  |  Daily loss limit: ${DAILY_LOSS_LIMIT}")
        if STOP_LOSS_ENABLED:
            sl_str = f"SL: -{STOP_LOSS_PCT:.0%}"
        elif COPY_LEADER_SELL:
            sl_str = "SL: off (copy-SELL only)"
        else:
            sl_str = "SL: off (no automated SL; enable STOP_LOSS or COPY_LEADER_SELL)"
        log.info(f"  Copy leader SELL: {'ON' if COPY_LEADER_SELL else 'OFF (TP/SL/trailing/stale only)'}")
        log.info(f"  TP/SL: {'ON' if TP_SL_ENABLED else 'OFF'} "
                 f"(TP: +{TAKE_PROFIT_PCT:.0%} / {sl_str})")
        log.info(f"  Trailing stop: {'ON' if TRAILING_STOP_ENABLED else 'OFF'}")
        if PROFIT_WITHDRAWAL_ENABLED and not TEST_MODE and (DAN_WALLET or TAMMY_WALLET):
            targets = []
            if DAN_WALLET:
                targets.append(f"Dan {DAN_WALLET_PCT:.0f}%")
            if TAMMY_WALLET:
                targets.append(f"Tammy {TAMMY_WALLET_PCT:.0f}%")
            log.info(f"  Profit withdrawal: ON — {PROFIT_WITHDRAWAL_PCT:.0%} of cash every {PROFIT_WITHDRAWAL_PERIOD} → {', '.join(targets)}")
        _wr_info = f"min WR {MIN_WIN_RATE:.0%}"
        if MONTH_MIN_WR > 0 or WEEK_MIN_WR > 0 or DAY_MIN_WR > 0:
            parts = []
            if DAY_MIN_WR > 0:
                parts.append(f"Day {DAY_MIN_WR:.0%}")
            if WEEK_MIN_WR > 0:
                parts.append(f"Week {WEEK_MIN_WR:.0%}")
            if MONTH_MIN_WR > 0:
                parts.append(f"Month {MONTH_MIN_WR:.0%}")
            _wr_info += " | period: " + " / ".join(parts)
        if WR_SMALL_PORTFOLIO_BALANCE > 0:
            _wr_info += f" | small-portfolio: -{WR_SMALL_PORTFOLIO_RELAX:.0%} when < ${WR_SMALL_PORTFOLIO_BALANCE:,.0f}"
        log.info(f"  Win-rate filter: {'ON' if WIN_RATE_FILTER_ENABLED else 'OFF'} ({_wr_info}, min trades {MIN_TRADES_FOR_WR})")
        log.info(f"  Whale weighting: {'ON' if WHALE_WEIGHTING_ENABLED else 'OFF'}")
        log.info(f"  Category filter: {'ON' if CATEGORY_FILTER_ENABLED else 'OFF'} {ALLOWED_CATEGORIES}")
        log.info(f"  Market cooldown: {'ON' if MARKET_COOLDOWN_ENABLED else 'OFF'} ({MARKET_COOLDOWN_SECONDS}s)")
        if LEADER_BUY_COOLDOWN_SAME_MARKET_SEC > 0:
            log.info(
                f"  Leader same-market BUY spacing: {LEADER_BUY_COOLDOWN_SAME_MARKET_SEC}s "
                "(min gap before copying another BUY from the same leader on the same market)"
            )
        if API_MIN_DELAY_SEC > 0:
            log.info(f"  API rate limit: min {API_MIN_DELAY_SEC}s between GETs (set API_MIN_DELAY_SEC=0 to disable)")
        if MARKET_INFO_CACHE_TTL > 0:
            log.info(f"  Market info cache: {MARKET_INFO_CACHE_TTL}s TTL (set MARKET_INFO_CACHE_TTL=0 to disable)")
        if PRICE_CACHE_TTL > 0:
            log.info(f"  Midpoint cache: {PRICE_CACHE_TTL}s TTL (set PRICE_CACHE_TTL=0 to disable)")
        if KICK_CRYPTO_HEAVY_ENABLED or KICK_STALE_TRADER_ENABLED or KICK_BLOCKED_KEYWORD_ENABLED:
            parts = []
            if KICK_CRYPTO_HEAVY_ENABLED:
                parts.append(f"crypto>{KICK_CRYPTO_HEAVY_PCT:.0%} (or {KICK_CRYPTO_QUICK_PCT:.0%}+ in {KICK_CRYPTO_QUICK_MIN} trades)")
            if KICK_BLOCKED_KEYWORD_ENABLED and TRADER_KICK_ENABLED:
                parts.append(f"blocked-keyword≥{KICK_BLOCKED_KEYWORD_MIN} in 1h")
            if KICK_STALE_TRADER_ENABLED:
                parts.append(f"stale<{KICK_STALE_MIN_TRADES} in {KICK_STALE_TRADER_HOURS}h")
            log.info(f"  Kick rules: {' | '.join(parts)}")
        if TRADER_KICK_ENABLED and TRADER_KICK_COUNT_RESOLUTION_ONLY:
            log.info(f"  Kick streak: only resolution/copy/take-profit count (not stop-loss, trailing, near-resolution)")
        if BAN_RESET_ON_START:
            try:
                prev = len(_get_banned_wallets())
                save_json(BANNED_TRADERS_FILE, {"wallets": [], "entries": []})
                log.warning(f"  Banned list reset on start (was {prev} entries). Set BAN_RESET_ON_START=false to avoid clearing next run.")
            except Exception as e:
                log.warning(f"  Could not reset banned list: {e}")
        _remove_stale_kicked_from_banned()
        banned_count = len(_get_banned_wallets())
        if BAN_KICKED_TRADERS_ENABLED and banned_count > 0:
            log.info(f"  Ban kicked traders: ON ({banned_count} banned — load from {BANNED_TRADERS_FILE.name})")
        elif BAN_KICKED_TRADERS_ENABLED:
            log.info(f"  Ban kicked traders: ON (banned list empty)")
        log.info(f"  Multi-leaderboard: {'ON' if MULTI_LEADERBOARD_ENABLED else 'OFF'}")
        log.info(f"  WebSocket: {'ON (primary)' if WEBSOCKET_ENABLED else 'OFF'}")
        if WEBSOCKET_ENABLED:
            log.info(f"  Poll fallback: every {POLL_FALLBACK_INTERVAL_SECONDS}s (WS triggers immediate poll on trade)")
        _sp = []
        if SPORTS_WEBSOCKET_ENABLED:
            _sp.append("ON")
            if SPORTS_SKIP_WHEN_ENDED:
                _sp.append("skip ended")
            if SPORTS_SKIP_WHEN_NEAR_END:
                _sp.append("skip near-end")
            if SPORTS_SKIP_WHEN_STARTED:
                _sp.append("skip live")
        else:
            _sp.append("OFF")
        log.info(f"  Sports WebSocket: {' | '.join(_sp)}")
        log.info(f"  Telegram: {'ON' if TELEGRAM_ENABLED else 'OFF'}")
        log.info(f"  Discord: {'ON' if DISCORD_ENABLED else 'OFF'}")
        log.info(f"  Email digest: {'ON' if EMAIL_ENABLED else 'OFF'}"
                 f"{f' (daily at {EMAIL_SEND_HOUR_UTC}:00 UTC → {EMAIL_TO})' if EMAIL_ENABLED else ''}")
        if SCALE_MODE:
            th = AUTO_SCALE_GROWTH_THRESHOLD
            if SCALE_MODE == "on":
                log.info(f"  Scale mode: ON — compound, position, per-market scaling always active")
                log.info(f"  Compound: start ${COMPOUND_STARTING_BALANCE:,.0f} | floor {COMPOUND_FLOOR_RATIO:.0%} | cap {COMPOUND_MAX_RATIO:.0%}")
            elif SCALE_MODE == "off":
                log.info(f"  Scale mode: OFF — fixed sizing (ratio {COPY_RATIO})")
            else:
                log.info(f"  Scale mode: AUTO — scaling activates when portfolio >= start × (1 + {th:.0%})")
                log.info(f"  Compound: start ${COMPOUND_STARTING_BALANCE:,.0f} | floor {COMPOUND_FLOOR_RATIO:.0%} | cap {COMPOUND_MAX_RATIO:.0%}")
        elif not SCALE_MODE:
            if COMPOUND_ENABLED:
                log.info(f"  Auto-compound: ON (start: ${COMPOUND_STARTING_BALANCE:,.0f} | "
                         f"floor: {COMPOUND_FLOOR_RATIO:.0%} | cap: {COMPOUND_MAX_RATIO:.0%})")
            else:
                log.info(f"  Auto-compound: OFF (fixed ratio {COPY_RATIO})")
        if COMPOUND_STARTING_BALANCE > 0 and PORTFOLIO_SCALE_BASE > 0 and abs(COMPOUND_STARTING_BALANCE - PORTFOLIO_SCALE_BASE) > 0.01:
            log.warning(f"  Base mismatch: COMPOUND_STARTING_BALANCE=${COMPOUND_STARTING_BALANCE:,.0f} != "
                        f"PORTFOLIO_SCALE_BASE=${PORTFOLIO_SCALE_BASE:,.0f}. Align them for consistent scaling.")
        if (SCALE_MODE == "on" or SCALE_MODE == "auto" or (not SCALE_MODE and (COMPOUND_ENABLED or SCALE_MAX_POSITION_WITH_PORTFOLIO))) and (COMPOUND_STARTING_BALANCE > 0 or PORTFOLIO_SCALE_BASE > 0):
            log.info(f"  Growth scaling: raise COMPOUND_MAX_RATIO / SCALE_MAX_POSITION_GROWTH_CAP for larger portfolios.")
        if SCALE_MODE == "on" or SCALE_MODE == "auto" or (not SCALE_MODE and SCALE_MAX_USDC_PER_MARKET):
            log.info(f"  Per-market cap scaling: base ${MAX_USDC_PER_MARKET:.0f}, growth cap {SCALE_MAX_USDC_PER_MARKET_GROWTH_CAP}x")
        if LOG_ALL_TRADE_ACTIVITY:
            log.info(f"  Log all trade activity: ON (last {TRADE_ACTIVITY_MAX} in {TRADE_ACTIVITY_FILE.name})")
            if LOG_LEADER_ACTIVITY_TO_BOT_LOG:
                log.info(f"  Leader activity → bot log: ON (max {LOG_LEADER_ACTIVITY_LINES_PER_POLL} lines/poll; set LOG_LEADER_ACTIVITY_TO_BOT_LOG=false to silence)")
        if CIRCUIT_BREAKER_ENABLED:
            streak_desc = (
                f"streak loss >= {CIRCUIT_BREAKER_LOSING_STREAK_PCT:.0%} of portfolio"
                if CIRCUIT_BREAKER_LOSING_STREAK_PCT > 0 else
                f"{CIRCUIT_BREAKER_MAX_LOSING_STREAK} losing streak (legacy)"
                if CIRCUIT_BREAKER_MAX_LOSING_STREAK > 0 else
                "streak disabled"
            )
            mode_desc = "close all" if CIRCUIT_BREAKER_CLOSE_POSITIONS else f"soft pause {CIRCUIT_BREAKER_PAUSE_SECONDS}s (kick, replace)"
            log.info(f"  Circuit breaker: ON (drawdown: {CIRCUIT_BREAKER_MAX_DRAWDOWN:.0%} start, "
                     f"{CIRCUIT_BREAKER_PEAK_DRAWDOWN:.0%} peak; {streak_desc}) [{mode_desc}] "
                     f"(check every {CIRCUIT_BREAKER_CHECK_INTERVAL_SECONDS}s)")
        else:
            log.info(f"  Circuit breaker: OFF")
        log.info(f"  Position sync: {'ON' if POSITION_SYNC_ENABLED else 'OFF'}"
                 + (f" (periodic every {POSITION_SYNC_INTERVAL_MINUTES} min)" if not TEST_MODE and POSITION_SYNC_INTERVAL_MINUTES > 0 else ""))
        log.info("=" * 60)

        # Position sync on startup
        sync_positions_on_startup(self.data_api, self.paper, self.live_trader)
        self._last_position_sync_time = time.time()

        # Sync cooldown allocated_usdc from current positions — prevents exceeding per-market cap after restart
        self.cooldown.sync_from_positions(self.paper.positions)

        # LIVE pre-flight: require successful balance read before trading (prevents 999999 fallback)
        if not TEST_MODE and self.live_trader:
            _ = self.live_trader.get_balance()
            if self.live_trader.get_last_successful_balance_time() is None:
                log.error("LIVE startup: Could not read wallet balance. Fix RPC (POLYGON_RPC_URL), web3, and restart.")
                sys.exit(1)
            bal = self.live_trader.get_balance()
            start_bal = COMPOUND_STARTING_BALANCE or PORTFOLIO_SCALE_BASE or 1
            if start_bal > 0 and abs(bal - start_bal) / max(bal, 1) > 0.25:
                log.warning(
                    f"LIVE: Balance ${bal:,.0f} differs >25%% from COMPOUND_STARTING_BALANCE ${start_bal:,.0f}. "
                    "Align them in .env for correct sizing."
                )
            log.info("  LIVE checklist: balance OK | POSITION_SYNC=%s | BALANCE_STALE_PAUSE=%s min | BALANCE_SDK_FALLBACK=%s",
                     "ON" if POSITION_SYNC_ENABLED else "OFF",
                     BALANCE_STALE_PAUSE_MINUTES if BALANCE_STALE_PAUSE_MINUTES > 0 else "OFF",
                     "ON" if BALANCE_USE_SDK_FALLBACK else "OFF")

        # Check if circuit breaker was previously triggered
        if self.circuit_breaker.is_triggered():
            log.error("=" * 60)
            log.error(f"⚠️  Circuit breaker was previously triggered!")
            log.error(f"    Reason: {self.circuit_breaker.trigger_reason}")
            state = load_json(STATE_FILE, {})
            failed = state.get("circuit_breaker_failed_closes") or []
            if failed:
                log.error(f"    {len(failed)} position(s) failed to close (see circuit_breaker_failed_closes in bot_state.json)")
            log.error(f"    To reset: delete 'circuit_breaker_triggered' from data/bot_state.json")
            log.error(f"    Or set CIRCUIT_BREAKER_ENABLED=false in .env")
            log.error("=" * 60)

        self.notifier.send(f"🚀 Bot started in {mode_str}", "success")

    def _reset_paper_data(self):
        """Wipe all paper trading data for a clean start (testing: positions, balance, trades, cooldowns, state)."""
        _do_paper_reset(log_fn=log.info, warn_fn=log.warning, debug_fn=log.debug)

    def _get_effective_num_traders(self) -> int:
        """When live and SCALE_TRADERS_WITH_BALANCE, scale trader count with Polymarket wallet balance.
        NUM_TRADERS_TO_COPY is used as minimum so env target (e.g. 12) is respected (BOT_REVIEW §4)."""
        if not SCALE_TRADERS_WITH_BALANCE or TEST_MODE:
            return NUM_TRADERS_TO_COPY
        try:
            if self.live_trader:
                balance = self.live_trader.get_balance()
                extra = int(balance / 1000.0 * TRADERS_PER_1000_USD)
                scaled = min(NUM_TRADERS_CAP, max(NUM_TRADERS_BASE, NUM_TRADERS_BASE + extra))
                # Never go below NUM_TRADERS_TO_COPY when user set it (e.g. 12) — avoid "9 instead of 12"
                effective = min(NUM_TRADERS_CAP, max(NUM_TRADERS_TO_COPY, scaled))
                return max(1, effective)
        except Exception:
            pass
        return NUM_TRADERS_TO_COPY

    def _enforce_max_day_slot_traders(
        self,
        leaders: list,
        num_traders: int,
        pool_sorted: list,
        leaders_after_wr: list,
        pre_wr_eligible: list,
        trader_rank_fn,
    ) -> list:
        """Enforce MAX_DAY_SLOT_TRADERS: max combined DAY_MULTI + DAY_TRENDING in final list.

        Drops worst-ranked DAY_* traders, then backfills from pools (prefers WEEK_/MONTH_* first).
        """
        if not leaders or MAX_DAY_SLOT_TRADERS <= 0:
            return leaders

        def _is_day_src(t):
            return (t.get("_source") or "").strip().upper().startswith("DAY_")

        day_list = [t for t in leaders if _is_day_src(t)]
        if len(day_list) <= MAX_DAY_SLOT_TRADERS:
            return leaders

        excess = len(day_list) - MAX_DAY_SLOT_TRADERS
        worst_day = sorted(day_list, key=trader_rank_fn)[-excess:]
        drop_w = {t.get("proxyWallet", "") for t in worst_day}
        out = [t for t in leaders if t.get("proxyWallet", "") not in drop_w]
        seen_w = {t.get("proxyWallet", "") for t in out}
        pools = [
            pool_sorted,
            sorted(leaders_after_wr, key=trader_rank_fn) if leaders_after_wr else [],
            sorted(pre_wr_eligible, key=trader_rank_fn) if pre_wr_eligible else [],
        ]
        for pool in pools:
            if len(out) >= num_traders:
                break
            for t in sorted(pool, key=trader_rank_fn):
                if len(out) >= num_traders:
                    break
                w = (t.get("proxyWallet", "") or "").strip()
                if not w or w in seen_w:
                    continue
                if _is_day_src(t) and sum(1 for x in out if _is_day_src(x)) >= MAX_DAY_SLOT_TRADERS:
                    continue
                out.append(t)
                seen_w.add(w)
        if len(out) < num_traders:
            for pool in pools:
                if len(out) >= num_traders:
                    break
                for t in sorted(pool, key=trader_rank_fn):
                    if len(out) >= num_traders:
                        break
                    w = (t.get("proxyWallet", "") or "").strip()
                    if not w or w in seen_w:
                        continue
                    out.append(t)
                    seen_w.add(w)
        n_day = sum(1 for t in out if _is_day_src(t))
        log.info(
            "  MAX_DAY_SLOT_TRADERS=%s: removed %d worst DAY_* (had %d); now %d day-period; total %d",
            MAX_DAY_SLOT_TRADERS,
            excess,
            len(day_list),
            n_day,
            len(out[:num_traders]),
        )
        return out[:num_traders]

    # ---- Leaderboard management ----

    def refresh_leaderboard(self):
        num_traders = self._get_effective_num_traders()
        if SCALE_TRADERS_WITH_BALANCE and not TEST_MODE and num_traders != NUM_TRADERS_TO_COPY:
            log.info(f"  Scaled traders: {num_traders} (balance-based; base={NUM_TRADERS_BASE}, cap={NUM_TRADERS_CAP})")

        def _passes_quality_global(t: dict) -> bool:
            src = (t.get("_source") or "").upper()
            if src.startswith("DAY_"):
                min_pnl, min_vol = DAY_MIN_PNL, DAY_MIN_VOLUME
            elif src.startswith("WEEK_"):
                min_pnl, min_vol = WEEK_MIN_PNL, WEEK_MIN_VOLUME
            elif src.startswith("MONTH_"):
                min_pnl, min_vol = MONTH_MIN_PNL, MONTH_MIN_VOLUME
            else:
                min_pnl, min_vol = MIN_TRADER_PNL, MIN_TRADER_VOLUME
            pnl = float(t.get("pnl") or 0)
            vol = float(t.get("vol") or t.get("volume") or 0)
            if EXCLUDE_NEGATIVE_PNL and pnl < 0:
                return False
            if min_pnl > 0 and pnl < min_pnl:
                return False
            if min_vol > 0 and vol < min_vol:
                return False
            return True

        def _passes_volume_cap(t: dict) -> bool:
            vol = float(t.get("vol") or t.get("volume") or 0)
            wr = float(t.get("_win_rate") or 0)
            if vol < VOLUME_CAP_VOLUME_THRESHOLD:
                return True
            return wr >= VOLUME_CAP_MIN_WR

        def _passes_pnl_volume_ratio(t: dict) -> bool:
            pnl = float(t.get("pnl") or 0)
            vol = float(t.get("vol") or t.get("volume") or 0)
            if vol <= 0:
                return True
            src = (t.get("_source") or "").upper()
            if src.startswith("MONTH_") and MONTH_MIN_PNL_VOLUME_RATIO >= 0:
                ratio_req = MONTH_MIN_PNL_VOLUME_RATIO
            elif src.startswith("WEEK_") and WEEK_MIN_PNL_VOLUME_RATIO >= 0:
                ratio_req = WEEK_MIN_PNL_VOLUME_RATIO
            elif src.startswith("DAY_") and DAY_MIN_PNL_VOLUME_RATIO >= 0:
                ratio_req = DAY_MIN_PNL_VOLUME_RATIO
            else:
                ratio_req = MIN_PNL_VOLUME_RATIO
            if ratio_req <= 0:
                return True
            return (pnl / vol) >= ratio_req

        def _passes_extreme_pnl_filter(t: dict) -> bool:
            """Exclude super high PnL + high WR traders (whales/outliers)."""
            if not EXCLUDE_EXTREME_PNL_ENABLED or EXCLUDE_EXTREME_PNL_THRESHOLD <= 0:
                return True
            pnl = float(t.get("pnl") or 0)
            wr = float(t.get("_win_rate") or 0)
            if pnl < EXCLUDE_EXTREME_PNL_THRESHOLD:
                return True
            return wr < EXCLUDE_EXTREME_PNL_MIN_WR

        try:
            if MULTI_LEADERBOARD_ENABLED:
                leaders = self._fetch_multi_leaderboard()
            else:
                # Fetch a large pool so the win-rate filter has enough to work with
                fetch_count = max(num_traders * 10, 50)
                leaders = self.data_api.get_leaderboard(
                    time_period=LEADERBOARD_PERIOD,
                    category=LEADERBOARD_CATEGORY,
                    limit=fetch_count,
                )
                for t in leaders:
                    t["_source"] = f"{LEADERBOARD_PERIOD}_MULTI"
                    t["_leaderboard_category"] = LEADERBOARD_CATEGORY

            num_scanned = len(leaders)
            log.info(f"Fetched {num_scanned} traders from leaderboard")
            # Expose pool size and by-source for check_traders.py / debugging
            self._last_pool_size = num_scanned
            _by_src = {}
            for _t in leaders:
                _s = (_t.get("_source") or "?").strip().upper()
                _by_src[_s] = _by_src.get(_s, 0) + 1
            self._last_pool_by_source = _by_src

            # 0. Exclude funder's own wallet (avoid self-copy)
            funder = (FUNDER_ADDRESS or "").strip().lower()
            if funder:
                def _is_funder(t):
                    pw = (t.get("proxyWallet") or "").strip().lower()
                    if not pw:
                        return False
                    addr = pw.split("-")[0].strip() if "-" in pw else pw
                    return addr == funder or pw == funder
                before = len(leaders)
                leaders = [t for t in leaders if not _is_funder(t)]
                if len(leaders) < before:
                    log.info(f"  Excluded funder wallet from leaderboard ({len(leaders)}/{before} remaining)")

            # 0b. Exclude blacklisted wallets (TRADER_BLACKLIST)
            if TRADER_BLACKLIST:
                def _is_blacklisted(t):
                    pw = (t.get("proxyWallet") or "").strip().lower()
                    if not pw:
                        return False
                    addr = pw.split("-")[0].strip() if "-" in pw else pw
                    return pw in TRADER_BLACKLIST or addr in TRADER_BLACKLIST
                before = len(leaders)
                leaders = [t for t in leaders if not _is_blacklisted(t)]
                if len(leaders) < before:
                    log.info(f"  Blacklist: {len(leaders)}/{before} remaining")

            # 0b2. Exclude banned traders (auto-added when kicked: bad streak, crypto-heavy, stale)
            banned = _get_banned_wallets()
            if banned:
                before = len(leaders)
                def _is_banned(t):
                    pw = (t.get("proxyWallet") or "").strip().lower()
                    if not pw:
                        return False
                    addr = pw.split("-")[0].strip() if "-" in pw else pw
                    return pw in banned or addr in banned
                leaders = [t for t in leaders if not _is_banned(t)]
                if len(leaders) < before:
                    log.info(f"  Banned (kicked): {len(leaders)}/{before} remaining")

            # 0c. Pre-filter by PnL/volume (cheap, no API) — reduces WR fetch count
            if (DAY_MIN_PNL > 0 or DAY_MIN_VOLUME > 0 or WEEK_MIN_PNL > 0 or WEEK_MIN_VOLUME > 0
                    or MONTH_MIN_PNL > 0 or MONTH_MIN_VOLUME > 0) and leaders:
                before = len(leaders)
                leaders = [t for t in leaders if _passes_quality_global(t)]
                if len(leaders) < before:
                    log.info(f"  Pre-filter (PnL/vol): {len(leaders)}/{before} → fewer WR fetches")
            pnl_vol_any = (MIN_PNL_VOLUME_RATIO > 0 or MONTH_MIN_PNL_VOLUME_RATIO >= 0
                          or WEEK_MIN_PNL_VOLUME_RATIO >= 0 or DAY_MIN_PNL_VOLUME_RATIO >= 0)
            if pnl_vol_any and leaders:
                before = len(leaders)
                leaders = [t for t in leaders if _passes_pnl_volume_ratio(t)]
                if len(leaders) < before:
                    log.info(f"  Pre-filter (PnL/vol ratio): {len(leaders)}/{before}")

            # 1. Fetch all WRs in parallel (only for pre-filtered list), then filter by WR
            if WIN_RATE_FILTER_ENABLED:
                log.info("Fetching win rates in parallel (WR first priority)...")
                to_fetch = leaders
                if WR_FETCH_MAX_TRADERS > 0 and len(leaders) > WR_FETCH_MAX_TRADERS:
                    seen = set()
                    to_fetch = []
                    for t in leaders:
                        w = t.get("proxyWallet", "")
                        if w and w not in seen and len(seen) < WR_FETCH_MAX_TRADERS:
                            seen.add(w)
                            to_fetch.append(t)
                    for t in leaders:
                        if t not in to_fetch:
                            t["_win_rate"] = 0.0
                            t["_win_rate_total"] = 0
                            t["_unique_markets"] = 0
                            t["_max_drawdown"] = 0.0
                    log.info(f"  WR fetch capped to {len(to_fetch)} traders (WR_FETCH_MAX_TRADERS={WR_FETCH_MAX_TRADERS})")
                self.win_rate_analyzer.fetch_win_rates_parallel(to_fetch)
                wr_floor = max(MIN_WR_FLOOR, 0.05)
                base_pos = max(MIN_CLOSED_POSITIONS, MIN_TRADES_FOR_WR, MIN_TRADER_TRADES if MIN_TRADER_TRADES > 0 else 0)
                # Get balance for small-portfolio WR relaxation
                _balance = None
                try:
                    if self.live_trader:
                        _balance = self.live_trader.get_balance()
                    else:
                        s = self.paper.summary(self.data_api)
                        _balance = float(s.get("portfolio_total", s.get("balance", self.paper.balance)))
                except Exception:
                    pass
                leaders_before_wr = list(leaders)  # for slot fill when WR/quality cut per-source short
                filtered = self.win_rate_analyzer.filter_traders_by_wr(
                    leaders, MIN_WIN_RATE, base_pos, balance=_balance)
                log.info(f"  WR filter passed: {len(filtered)}/{len(leaders)} (need {num_traders})")

                fallback_dd = FALLBACK_MAX_DRAWDOWN if FALLBACK_MAX_DRAWDOWN > 0 else None
                if len(filtered) < num_traders and leaders:
                    relaxed_wr = max(FALLBACK_MIN_WIN_RATE, wr_floor)
                    log.info(f"  Retry with min WR {relaxed_wr:.0%} (never below {wr_floor:.0%})...")
                    filtered = self.win_rate_analyzer.filter_traders_by_wr(
                        leaders, relaxed_wr, base_pos, override_max_drawdown=fallback_dd, balance=_balance)
                    log.info(f"  → {len(filtered)} passed")

                if len(filtered) < num_traders and leaders:
                    log.info(f"  Retry with min {FALLBACK_MIN_POSITIONS} position(s) + relaxed drawdown...")
                    filtered = self.win_rate_analyzer.filter_traders_by_wr(
                        leaders, max(FALLBACK_MIN_WIN_RATE, wr_floor), max(FALLBACK_MIN_POSITIONS, 1),
                        override_max_drawdown=fallback_dd, balance=_balance)
                    log.info(f"  → {len(filtered)} passed")

                if len(filtered) < num_traders and leaders:
                    # Still enforce max drawdown — never admit WR-floor-only traders with catastrophic DD
                    dd_last = MAX_TRADER_DRAWDOWN if MAX_TRADER_DRAWDOWN > 0 else (
                        FALLBACK_MAX_DRAWDOWN if FALLBACK_MAX_DRAWDOWN > 0 else 0.0
                    )
                    filtered = []
                    for t in leaders:
                        wr = float(t.get("_win_rate") or 0)
                        if wr < wr_floor:
                            continue
                        dd = float(t.get("_max_drawdown") or 0)
                        if dd_last > 0 and dd > dd_last:
                            continue
                        filtered.append(t)
                    if filtered:
                        log.info(
                            f"  Using {len(filtered)} traders with WR >= {wr_floor:.0%} "
                            f"and DD <= {dd_last:.0%} (last resort, not filling below floor)"
                        )
                    else:
                        log.warning("  No traders with WR >= MIN_WR_FLOOR and DD within cap — leaving list empty")

                leaders = filtered
            else:
                self.win_rate_analyzer.fetch_win_rates_parallel(leaders)
                leaders_before_wr = list(leaders)
            leaders_after_wr = list(leaders)  # keep for overflow fill when quality filters cut below target

            # Pre-WR pool (for slot fill + zero-DD replacement): WR>=floor, DD<=cap, 0% DD min trades — always defined
            dd_cap_pre = FALLBACK_MAX_DRAWDOWN if FALLBACK_MAX_DRAWDOWN > 0 else (
                MAX_TRADER_DRAWDOWN if MAX_TRADER_DRAWDOWN > 0 else 0.5
            )
            wr_floor_pre_g = max(MIN_WR_FLOOR, 0.05)

            def _pre_wr_ok(t):
                wr = float(t.get("_win_rate") or 0)
                dd = float(t.get("_max_drawdown") or 0)
                total = int(t.get("_win_rate_total") or 0)
                src = (t.get("_source") or "").upper()
                zero_dd_min = (
                    DAY_MIN_TRADES_WHEN_ZERO_DD
                    if (src.startswith("DAY_") and DAY_MIN_TRADES_WHEN_ZERO_DD >= 0)
                    else MIN_TRADES_WHEN_ZERO_DD
                )
                if wr < wr_floor_pre_g:
                    return False
                if dd_cap_pre > 0 and dd > dd_cap_pre:
                    return False
                if zero_dd_min > 0 and dd <= 0 and total < zero_dd_min:
                    return False
                return True

            pre_wr_eligible = [t for t in leaders_before_wr if _pre_wr_ok(t)]

            # 2. Quality filter (PnL, volume) — on WR-passing list only; period-specific thresholds
            if (DAY_MIN_PNL > 0 or DAY_MIN_VOLUME > 0 or WEEK_MIN_PNL > 0 or WEEK_MIN_VOLUME > 0
                    or MONTH_MIN_PNL > 0 or MONTH_MIN_VOLUME > 0) and leaders:
                before = len(leaders)
                leaders = [t for t in leaders if _passes_quality_global(t)]
                if len(leaders) < before:
                    log.info(f"  Quality filter: {len(leaders)}/{before} passed PnL/volume threshold")

            # 2b. Volume cap for low WR — exclude high-volume wash traders with low WR
            if VOLUME_CAP_LOW_WR_ENABLED and VOLUME_CAP_VOLUME_THRESHOLD > 0 and leaders:
                before = len(leaders)
                leaders = [t for t in leaders if _passes_volume_cap(t)]
                if len(leaders) < before:
                    log.info(f"  Volume-cap (low WR): {len(leaders)}/{before} passed (vol>{VOLUME_CAP_VOLUME_THRESHOLD:,.0f} needs WR>={VOLUME_CAP_MIN_WR:.0%})")

            # 2c. PnL/volume ratio — exclude inefficient traders (high vol, low PnL)
            pnl_vol_active = (MIN_PNL_VOLUME_RATIO > 0 or MONTH_MIN_PNL_VOLUME_RATIO >= 0
                             or WEEK_MIN_PNL_VOLUME_RATIO >= 0 or DAY_MIN_PNL_VOLUME_RATIO >= 0)
            if pnl_vol_active and leaders:
                before = len(leaders)
                leaders = [t for t in leaders if _passes_pnl_volume_ratio(t)]
                if len(leaders) < before:
                    parts_msg = []
                    if MIN_PNL_VOLUME_RATIO > 0:
                        parts_msg.append(f"global {MIN_PNL_VOLUME_RATIO:.0%}")
                    for lbl, v in [("M", MONTH_MIN_PNL_VOLUME_RATIO), ("W", WEEK_MIN_PNL_VOLUME_RATIO), ("D", DAY_MIN_PNL_VOLUME_RATIO)]:
                        if v >= 0:
                            parts_msg.append(f"{lbl}:{v:.0%}")
                    msg = " ".join(parts_msg) or f"min {MIN_PNL_VOLUME_RATIO:.0%}"
                    log.info(f"  PnL/vol ratio: {len(leaders)}/{before} passed ({msg})")

            # 2c2. Exclude super high PnL + high WR traders (whales/outliers, not replicable)
            if EXCLUDE_EXTREME_PNL_ENABLED and EXCLUDE_EXTREME_PNL_THRESHOLD > 0 and leaders:
                before = len(leaders)
                leaders = [t for t in leaders if _passes_extreme_pnl_filter(t)]
                if len(leaders) < before:
                    log.info(f"  Extreme PnL filter: {len(leaders)}/{before} passed (skip PnL>=${EXCLUDE_EXTREME_PNL_THRESHOLD:,.0f} and WR>={EXCLUDE_EXTREME_PNL_MIN_WR:.0%})")

            # 2d. Recency filter — skip traders with no closed trade in last N hours (BOT_REVIEW §4.2)
            if MIN_LAST_TRADE_HOURS > 0 and leaders:
                cutoff_ts = time.time() - MIN_LAST_TRADE_HOURS * 3600
                def _passes_recency(t):
                    last = t.get("_last_closed_at")
                    if last is None or last == "":
                        # No closedAt: require enough history so inactive wallets don't slip through
                        total = int(t.get("_win_rate_total") or 0)
                        floor = max(MIN_CLOSED_POSITIONS, MIN_TRADER_TRADES if MIN_TRADER_TRADES > 0 else 0)
                        return total >= floor
                    try:
                        if isinstance(last, (int, float)):
                            ts = float(last) / 1000.0 if float(last) > 1e12 else float(last)
                        else:
                            dt = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
                            ts = dt.timestamp()
                        return ts >= cutoff_ts
                    except (ValueError, TypeError):
                        return False
                before = len(leaders)
                leaders = [t for t in leaders if _passes_recency(t)]
                if len(leaders) < before:
                    log.info(f"  Recency filter: {len(leaders)}/{before} passed (closed trade in last {MIN_LAST_TRADE_HOURS}h)")

            # 2d2. Recent WR — exclude traders whose recent form is weak (smooth growth, not one spike)
            if MIN_RECENT_WR > 0 and RECENT_N > 0 and leaders:
                before = len(leaders)
                def _passes_recent_wr(t):
                    total = int(t.get("_win_rate_total") or 0)
                    if total < RECENT_N:
                        return True  # not enough data
                    rw = float(t.get("_recent_wr") or 0)
                    return rw >= MIN_RECENT_WR
                leaders = [t for t in leaders if _passes_recent_wr(t)]
                if len(leaders) < before:
                    log.info(f"  Recent-WR filter: {len(leaders)}/{before} passed (last {RECENT_N} pos WR>={MIN_RECENT_WR:.0%})")

            # 2e. Concentration — exclude traders with >X% PnL in one market (single-event risk)
            if MAX_CONCENTRATION_RATIO > 0 and leaders:
                before = len(leaders)
                leaders = [t for t in leaders if float(t.get("_concentration") or 0) <= MAX_CONCENTRATION_RATIO]
                if len(leaders) < before:
                    log.info(f"  Concentration filter: {len(leaders)}/{before} passed (<={MAX_CONCENTRATION_RATIO:.0%} in one market)")

            # 2f. Size variance — exclude traders with erratic position sizing (lots of tiny + few huge)
            if TRADES_STATS_ENABLED and TRADER_MAX_SIZE_VARIANCE > 0 and leaders:
                before = len(leaders)
                def _passes_size_variance(t):
                    src = (t.get("_source") or "").upper()
                    if src.startswith("MONTH_") and MONTH_MIN_TRADES_FOR_SIZE_FILTER >= 0:
                        min_trades = MONTH_MIN_TRADES_FOR_SIZE_FILTER
                    elif src.startswith("WEEK_") and WEEK_MIN_TRADES_FOR_SIZE_FILTER >= 0:
                        min_trades = WEEK_MIN_TRADES_FOR_SIZE_FILTER
                    elif src.startswith("DAY_") and DAY_MIN_TRADES_FOR_SIZE_FILTER >= 0:
                        min_trades = DAY_MIN_TRADES_FOR_SIZE_FILTER
                    else:
                        min_trades = TRADER_MIN_TRADES_FOR_SIZE_FILTER
                    cv = float(t.get("_size_variance") or 0)
                    if cv > TRADER_MAX_SIZE_VARIANCE:
                        return False
                    if min_trades > 0:
                        n = int(t.get("_trades_count") or 0)
                        if n < min_trades:
                            return False  # insufficient trade data to trust size stats
                    return True
                leaders = [t for t in leaders if _passes_size_variance(t)]
                if len(leaders) < before:
                    extra = ""
                    if TRADER_MIN_TRADES_FOR_SIZE_FILTER > 0:
                        extra = f" min {TRADER_MIN_TRADES_FOR_SIZE_FILTER} trades"
                    period_parts = []
                    if MONTH_MIN_TRADES_FOR_SIZE_FILTER >= 0:
                        period_parts.append(f"M:{MONTH_MIN_TRADES_FOR_SIZE_FILTER}")
                    if WEEK_MIN_TRADES_FOR_SIZE_FILTER >= 0:
                        period_parts.append(f"W:{WEEK_MIN_TRADES_FOR_SIZE_FILTER}")
                    if DAY_MIN_TRADES_FOR_SIZE_FILTER >= 0:
                        period_parts.append(f"D:{DAY_MIN_TRADES_FOR_SIZE_FILTER}")
                    if period_parts:
                        extra += f" ({' '.join(period_parts)})"
                    log.info(f"  Size-variance filter: {len(leaders)}/{before} passed (CV<={TRADER_MAX_SIZE_VARIANCE}{extra})")

            # 3. Sort by priority: WR first (consistent traders) or period → WR → PnL → volume
            def _period_priority(src):
                s = (src or "").upper()
                if s.startswith("MONTH_"): return 3
                if s.startswith("WEEK_"): return 2
                if s.startswith("DAY_"): return 1
                return 0

            def _trader_rank(t):
                src = t.get("_source") or ""
                pp = -_period_priority(src)
                rank_penalty = 0
                if HOT_HAND_DAMPENING_ENABLED:
                    r = t.get("rank")
                    try:
                        ri = int(r) if r is not None else None
                    except (TypeError, ValueError):
                        ri = None
                    if ri is not None and ri in HOT_HAND_PENALTY_RANKS:
                        rank_penalty = 1
                wr = float(t.get("_win_rate") or 0)
                pnl = float(t.get("pnl") or 0)
                vol = float(t.get("vol") or t.get("volume") or 0)
                pnl_vol = (pnl / vol) if vol > 0 else 0
                max_dd = float(t.get("_max_drawdown") or 0)
                size_var = float(t.get("_size_variance") or 0)
                recent_wr = float(t.get("_recent_wr") or 0)
                rwp = float(t.get("_recency_weighted_pnl") or 0)
                conc = float(t.get("_concentration") or 0)  # Prefer lower (diversified)
                # Sharpe-style: higher PnL / lower drawdown = better (sorts ascending so negate)
                # Floor DD at 0.05 so zero-drawdown traders don't game the ranking unfairly
                sharpe_style = -(pnl / (max(max_dd, 0.05) + 0.01)) if SHARPE_STYLE_RANKING_ENABLED and pnl > 0 else (0 if pnl >= 0 else 999)
                if SORT_WR_FIRST:
                    return (-wr, sharpe_style, max_dd, size_var, conc, -recent_wr, -rwp, -pnl_vol, pp, rank_penalty, -pnl, -vol)
                return (pp, rank_penalty, -wr, sharpe_style, max_dd, size_var, conc, -recent_wr, -rwp, -pnl, -vol)
            leaders = sorted(leaders, key=_trader_rank)
            num_after_filters = len(leaders)
            if num_after_filters < num_traders:
                log.info(f"  After filters: {num_after_filters} traders (target {num_traders}). "
                         "Relax MIN_WIN_RATE, MIN_TRADER_*, or volume-cap to get more.")

            # 4. Limit to target count; slot caps first when multi-leaderboard (so DAY/WEEK/MONTH caps apply), else correlation or category
            pool_sorted = list(leaders)  # keep for category-cap backfill when multi-leaderboard
            if MULTI_LEADERBOARD_ENABLED:
                # Slot-based selection from env (MULTI_DAY, MULTI_WEEK, etc.)
                    slot_max = {
                        "DAY_MULTI": MULTI_DAY,
                        "WEEK_MULTI": MULTI_WEEK,
                        "MONTH_MULTI": MULTI_MONTH,
                        "DAY_TRENDING": TRENDING_DAY,
                        "WEEK_TRENDING": TRENDING_WEEK,
                        "MONTH_TRENDING": TRENDING_MONTH,
                    }
                    log.info(f"  Slot caps (env): {slot_max}")
                    source_order = ["DAY_MULTI", "WEEK_MULTI", "MONTH_MULTI", "DAY_TRENDING", "WEEK_TRENDING", "MONTH_TRENDING"]
                    # By source: strict (passed all filters) and WR-only (for per-slot relaxation)
                    by_source = {}
                    for t in leaders:
                        src = (t.get("_source") or "?").strip().upper()
                        if src not in by_source:
                            by_source[src] = []
                        by_source[src].append(t)
                    for src, pool in by_source.items():
                        log.debug(f"  Slot pool: {src} = {len(pool)} traders")
                    by_source_wr = {}
                    for t in sorted(leaders_after_wr, key=_trader_rank):
                        src = (t.get("_source") or "?").strip().upper()
                        if src not in by_source_wr:
                            by_source_wr[src] = []
                        by_source_wr[src].append(t)
                    by_source_before_wr = {}
                    for t in sorted(pre_wr_eligible, key=_trader_rank):
                        src = (t.get("_source") or "?").strip().upper()
                        if src not in by_source_before_wr:
                            by_source_before_wr[src] = []
                        by_source_before_wr[src].append(t)
                    # Fill each slot to env count: strict → WR-only → pre-WR (so we hit env counts)
                    selected = []
                    seen_w = set()
                    slot_short = []
                    slot_relaxed = []
                    slot_pre_wr = []
                    for src in source_order:
                        need = slot_max.get(src, 0)
                        if need <= 0:
                            continue
                        count = 0
                        for t in by_source.get(src, []):
                            if count >= need:
                                break
                            w = (t.get("proxyWallet") or "").strip()
                            if w and w not in seen_w:
                                selected.append(t)
                                seen_w.add(w)
                                count += 1
                        relaxed = 0
                        for t in by_source_wr.get(src, []):
                            if count >= need:
                                break
                            w = (t.get("proxyWallet") or "").strip()
                            if w and w not in seen_w:
                                selected.append(t)
                                seen_w.add(w)
                                count += 1
                                relaxed += 1
                        if relaxed > 0:
                            slot_relaxed.append(f"{src}:{relaxed}")
                        pre_wr = 0
                        for t in by_source_before_wr.get(src, []):
                            if count >= need:
                                break
                            w = (t.get("proxyWallet") or "").strip()
                            if w and w not in seen_w:
                                selected.append(t)
                                seen_w.add(w)
                                count += 1
                                pre_wr += 1
                        if pre_wr > 0:
                            slot_pre_wr.append(f"{src}:{pre_wr}")
                        if count < need:
                            slot_short.append(f"{src}:{need - count}")
                    if slot_relaxed:
                        log.info(f"  Slot fill relaxed (WR-only) for: {', '.join(slot_relaxed)}")
                    if slot_pre_wr:
                        log.info(f"  Slot fill relaxed (pre-WR) for: {', '.join(slot_pre_wr)}")
                    if slot_short:
                        log.warning(f"  Slot short (no more candidates): {', '.join(slot_short)}")
                    # Backfill / fallback: relax and fill from next-best — pool_sorted → leaders_after_wr → leaders_before_wr (WR>=floor)
                    n_before_backfill = len(selected)
                    if len(selected) < num_traders:
                        seen_w = {t.get("proxyWallet", "") for t in selected}
                        wr_floor = max(MIN_WR_FLOOR, 0.05)
                        # 1) Fully qualified
                        for t in pool_sorted:
                            if len(selected) >= num_traders:
                                break
                            w = (t.get("proxyWallet", "") or "").strip()
                            if w and w not in seen_w:
                                selected.append(t)
                                seen_w.add(w)
                        # 2) WR-passed, may have failed recency/concentration/size-variance
                        if len(selected) < num_traders and leaders_after_wr:
                            for t in sorted(leaders_after_wr, key=_trader_rank):
                                if len(selected) >= num_traders:
                                    break
                                w = (t.get("proxyWallet", "") or "").strip()
                                if w and w not in seen_w:
                                    selected.append(t)
                                    seen_w.add(w)
                        # 3) Pre-WR pool, WR>=floor, drawdown<=cap, (if 0% DD) min trades
                        if len(selected) < num_traders and leaders_before_wr:
                            for t in sorted(pre_wr_eligible, key=_trader_rank):
                                if len(selected) >= num_traders:
                                    break
                                w = (t.get("proxyWallet", "") or "").strip()
                                if w and w not in seen_w:
                                    selected.append(t)
                                    seen_w.add(w)
                        if len(selected) > n_before_backfill:
                            log.info(f"  Fallback backfill: filled {len(selected) - n_before_backfill} slot(s) from next-best (relaxed) → {len(selected)} traders")
                    leaders = selected[:num_traders]
                    slot_counts = {}
                    for t in leaders:
                        s = (t.get("_source") or "?").strip().upper()
                        slot_counts[s] = slot_counts.get(s, 0) + 1
                    log.info(f"  Slot selection (env): {dict(slot_counts)} → {len(leaders)} traders (target {num_traders})")
                    if len(leaders) < num_traders:
                        log.warning(f"  Under target: some slots could not be filled. Relax MIN_WIN_RATE or quality so more pass per source.")
                    # Apply category cap after slot selection (slots don't enforce MAX_TRADERS_SAME_CATEGORY)
                    if MAX_TRADERS_SAME_CATEGORY > 0 and len(leaders) > 0:
                        by_cat = {}
                        for t in leaders:
                            cat = (t.get("_leaderboard_category") or "OVERALL").strip().upper()
                            by_cat.setdefault(cat, []).append(t)
                        for cat in by_cat:
                            by_cat[cat] = sorted(by_cat[cat], key=_trader_rank)
                        capped = []
                        for cat, traders in by_cat.items():
                            capped.extend(traders[:MAX_TRADERS_SAME_CATEGORY])
                        dropped = len(leaders) - len(capped)
                        if dropped > 0:
                            seen_w = {t.get("proxyWallet", "") for t in capped}
                            cat_counts = {}
                            for t in capped:
                                c = (t.get("_leaderboard_category") or "OVERALL").strip().upper()
                                cat_counts[c] = cat_counts.get(c, 0) + 1
                            # Fallback fill: pool_sorted → leaders_after_wr → leaders_before_wr (same pre_wr_eligible)
                            before_wr_cap = pre_wr_eligible
                            for pool in [pool_sorted, sorted(leaders_after_wr, key=_trader_rank) if leaders_after_wr else [],
                                         sorted(before_wr_cap, key=_trader_rank) if before_wr_cap else []]:
                                if len(capped) >= num_traders:
                                    break
                                for t in pool:
                                    if len(capped) >= num_traders:
                                        break
                                    w = (t.get("proxyWallet", "") or "").strip()
                                    if not w or w in seen_w:
                                        continue
                                    c = (t.get("_leaderboard_category") or "OVERALL").strip().upper()
                                    if cat_counts.get(c, 0) >= MAX_TRADERS_SAME_CATEGORY:
                                        continue
                                    capped.append(t)
                                    seen_w.add(w)
                                    cat_counts[c] = cat_counts.get(c, 0) + 1
                            # If still under target, relax category cap for remaining slots (prefer 12 over strict diversification)
                            if len(capped) < num_traders:
                                for pool in [pool_sorted, sorted(leaders_after_wr, key=_trader_rank) if leaders_after_wr else [],
                                             sorted(before_wr_cap, key=_trader_rank) if before_wr_cap else []]:
                                    if len(capped) >= num_traders:
                                        break
                                    for t in pool:
                                        if len(capped) >= num_traders:
                                            break
                                        w = (t.get("proxyWallet", "") or "").strip()
                                        if not w or w in seen_w:
                                            continue
                                        capped.append(t)
                                        seen_w.add(w)
                                        c = (t.get("_leaderboard_category") or "OVERALL").strip().upper()
                                        cat_counts[c] = cat_counts.get(c, 0) + 1
                            leaders = capped[:num_traders]
                            log.info(f"  Category cap: replaced {dropped} from over-capped categories (max {MAX_TRADERS_SAME_CATEGORY}/category)")
                    if MAX_DAY_SLOT_TRADERS > 0:
                        leaders = self._enforce_max_day_slot_traders(
                            leaders,
                            num_traders,
                            pool_sorted,
                            leaders_after_wr,
                            pre_wr_eligible,
                            _trader_rank,
                        )
            elif CORRELATION_AWARE_ENABLED and 0 < CORRELATION_MAX_OVERLAP < 1.0:
                # Greedily pick traders with low overlap in traded markets (no slot caps)
                selected = []
                selected_ids = set()
                cache = self.win_rate_analyzer.cache

                def _paper_cids_for_leader(wal: str) -> set:
                    w = (wal or "").strip().lower()
                    if not w:
                        return set()
                    out = set()
                    for pos in (self.paper.positions or {}).values():
                        if (pos.get("trader_wallet") or "").strip().lower() != w:
                            continue
                        cid = (pos.get("condition_id") or "").strip()
                        if cid:
                            out.add(cid)
                    return out

                for t in leaders:
                    if len(selected) >= num_traders:
                        break
                    wallet = t.get("proxyWallet", "")
                    cids = set(cache.get(wallet, {}).get("condition_ids", []))
                    if not cids:
                        cids |= _paper_cids_for_leader(wallet)
                    if not cids:
                        selected.append(t)
                        selected_ids |= cids
                        continue
                    overlap = len(cids & selected_ids) / len(cids)
                    if overlap <= CORRELATION_MAX_OVERLAP:
                        selected.append(t)
                        selected_ids |= cids
                if len(selected) < num_traders:
                    seen_sel = {t.get("proxyWallet", "") for t in selected}
                    for t in leaders:
                        if len(selected) >= num_traders:
                            break
                        if t.get("proxyWallet", "") not in seen_sel:
                            selected.append(t)
                            seen_sel.add(t.get("proxyWallet", ""))
                leaders = selected[:num_traders]
            elif MAX_TRADERS_SAME_CATEGORY > 0:
                by_cat = {}
                capped = []
                for t in leaders:
                    cat = t.get("_leaderboard_category") or "OVERALL"
                    n = by_cat.get(cat, 0)
                    if n < MAX_TRADERS_SAME_CATEGORY:
                        capped.append(t)
                        by_cat[cat] = n + 1
                    if len(capped) >= num_traders:
                        break
                # If category cap left us under target, fill remaining slots from best available (any category)
                if len(capped) < num_traders:
                    seen = {t.get("proxyWallet", "") for t in capped}
                    for t in leaders:
                        if len(capped) >= num_traders:
                            break
                        if t.get("proxyWallet", "") not in seen:
                            capped.append(t)
                            seen.add(t.get("proxyWallet", ""))
                leaders = capped[:num_traders]
            else:
                leaders = leaders[:num_traders]

            # 4b. Zero-DD cap — limit 0% drawdown traders in final list (wash/small-sample risk)
            if MAX_ZERO_DD_TRADERS > 0 and leaders:
                zero_dd_list = [t for t in leaders if float(t.get("_max_drawdown") or 0) <= 0]
                if len(zero_dd_list) > MAX_ZERO_DD_TRADERS:
                    to_remove_wallets = {t.get("proxyWallet", "") for t in zero_dd_list[MAX_ZERO_DD_TRADERS:]}
                    new_leaders = [t for t in leaders if t.get("proxyWallet", "") not in to_remove_wallets]
                    seen_w = {t.get("proxyWallet", "") for t in new_leaders}
                    # Replacement pool: pool_sorted + leaders_after_wr + pre_wr_eligible (same as slot backfill)
                    replacement_pools = [pool_sorted]
                    if leaders_after_wr:
                        replacement_pools.append(sorted(leaders_after_wr, key=_trader_rank))
                    if pre_wr_eligible:
                        replacement_pools.append(sorted(pre_wr_eligible, key=_trader_rank))
                    for pool in replacement_pools:
                        if len(new_leaders) >= num_traders:
                            break
                        for t in pool:
                            if len(new_leaders) >= num_traders:
                                break
                            w = (t.get("proxyWallet") or "").strip()
                            if not w or w in seen_w:
                                continue
                            if float(t.get("_max_drawdown") or 0) <= 0:
                                continue  # prefer non-zero-DD replacements
                            new_leaders.append(t)
                            seen_w.add(w)
                    # If still under, allow zero-DD from pools
                    if len(new_leaders) < num_traders:
                        for pool in replacement_pools:
                            if len(new_leaders) >= num_traders:
                                break
                            for t in pool:
                                if len(new_leaders) >= num_traders:
                                    break
                                w = (t.get("proxyWallet") or "").strip()
                                if not w or w in seen_w:
                                    continue
                                new_leaders.append(t)
                                seen_w.add(w)
                    leaders = new_leaders[:num_traders]
                    log.info(f"  Zero-DD cap: max {MAX_ZERO_DD_TRADERS} zero-DD in final list (replaced {len(zero_dd_list) - MAX_ZERO_DD_TRADERS})")

            # Exclude wallets still marked kicked before ensemble/weights (refresh can re-pick them if not banned)
            before_ct = len(leaders)
            leaders = [
                t for t in leaders
                if not self.trader_performance.get((t.get("proxyWallet") or "").strip().lower(), {}).get("kicked")
            ]
            if len(leaders) < before_ct:
                log.info(f"  Excluded {before_ct - len(leaders)} kicked trader(s) from leaderboard selection")

            # 5. Refresh ensemble cache (condition_id -> count of our traders with that position)
            if ENSEMBLE_VOTING_ENABLED and leaders:
                self._refresh_ensemble_cache(leaders)

            # Calculate whale weights
            if WHALE_WEIGHTING_ENABLED and leaders:
                self._apply_whale_weights(leaders)

            self.top_traders = leaders
            self.last_leaderboard_refresh = time.time()
            for _ in range(24):
                if len(self.top_traders) >= num_traders:
                    break
                n0 = len(self.top_traders)
                self._replace_kicked_trader()
                if len(self.top_traders) == n0:
                    break

            active_wallets = {t.get("proxyWallet", "") for t in self.top_traders}

            # Save active traders info for web dashboard
            active_info = []
            for t in self.top_traders:
                src = t.get("_source", "?")
                active_info.append({
                    "wallet": t.get("proxyWallet", ""),
                    "name": t.get("userName") or t.get("pseudonym") or "anon",
                    "rank": t.get("rank", "?"),
                    "pnl": t.get("pnl", 0),
                    "vol": t.get("vol", t.get("volume", 0)),
                    "win_rate": t.get("_win_rate", 0),
                    "source": src,
                    "trending": (src or "").endswith("_TRENDING"),
                    "category": t.get("_leaderboard_category", "OVERALL"),
                    "weight": t.get("_copy_weight", 1.0),
                    "active": True,
                })
            save_json(DATA_DIR / "active_traders.json", active_info)

            traders_log = logging.getLogger("copy_bot.traders")
            log.info(f"Scanned {num_scanned} → {num_after_filters} passed filters → {len(self.top_traders)} selected")
            traders_log.info(f"Summary: {num_scanned} traders | {num_after_filters} passed | {len(self.top_traders)} chosen")
            log.info(f"Now tracking {len(self.top_traders)} traders:")
            traders_log.info(f"Leaderboard refresh: now tracking {len(self.top_traders)} traders")
            for t in self.top_traders:
                name = t.get("userName") or t.get("pseudonym") or "anon"
                wallet = t.get("proxyWallet", "?")[:10] + "..."
                pnl = t.get("pnl", 0)
                wr = t.get("_win_rate", 0)
                weight = t.get("_copy_weight", 1.0)
                source = t.get("_source", "?")
                vol = t.get("vol", t.get("volume", 0))
                log.info(f"  ⭐ #{t.get('rank','?')} {name} ({wallet}) | "
                         f"{source} | PnL: ${pnl:,.0f} | WR: {wr:.0%} | Weight: {weight:.2f}x")
                traders_log.info(f"  #{t.get('rank','?')} {name} | {source} | PnL: ${pnl:,.0f} | Vol: ${vol:,.0f} | WR: {wr:.0%} | Weight: {weight:.2f}x")

            # Update WebSocket wallets
            if self.ws_detector:
                wallets = [t.get("proxyWallet", "") for t in leaders if t.get("proxyWallet")]
                self.ws_detector.update_wallets(wallets)

            self.notifier.leaderboard_alert(leaders, active_wallets)

        except Exception as e:
            n = len(self.top_traders)
            log.warning(f"Leaderboard refresh failed – keeping previous list ({n} traders). Error: {e}")
            log.error(traceback.format_exc())
            write_error_file(e, "refresh_leaderboard")

    def _fetch_multi_leaderboard(self) -> list:
        """Fetch by period (Day, Week, Month) × Multi + Trending. Optionally from multiple leaderboard categories with per-category cap."""
        limit_mult = 10
        if MULTI_CATEGORY_ENABLED and LEADERBOARD_CATEGORIES:
            categories = [c for c in LEADERBOARD_CATEGORIES
                         if c != "CRYPTO" or not EXCLUDE_CRYPTO_TRADERS]
            if not categories:
                categories = [LEADERBOARD_CATEGORY]
        else:
            categories = [LEADERBOARD_CATEGORY]

        # Min traders per category from env (MULTI_* + TRENDING_*)
        min_per_category = (MULTI_DAY + MULTI_WEEK + MULTI_MONTH +
                            TRENDING_DAY + TRENDING_WEEK + TRENDING_MONTH)
        # Cap must be >= min so we can meet env targets
        effective_cap = max(MAX_TRADERS_PER_CATEGORY, min_per_category) if MAX_TRADERS_PER_CATEGORY > 0 else 0

        # Fetch all categories in parallel for speed (then merge in fixed order)
        with ThreadPoolExecutor(max_workers=min(len(categories), 10)) as ex:
            futures = {ex.submit(
                self._fetch_multi_leaderboard_for_category,
                category, limit_mult, set()
            ): category for category in categories}
            results_by_cat = {}
            for fut in as_completed(futures):
                cat = futures[fut]
                try:
                    results_by_cat[cat] = fut.result()
                except Exception as e:
                    log.warning(f"  {cat} fetch failed: {e}")
                    results_by_cat[cat] = []

        all_result = []
        for category in categories:
            result = results_by_cat.get(category, [])
            if effective_cap > 0 and len(result) > effective_cap:
                result = self._cap_with_variety(result, effective_cap)
            for t in result:
                t["_leaderboard_category"] = category
            all_result.extend(result)
            src_counts = {}
            for t in result:
                s = t.get("_source", "?")
                src_counts[s] = src_counts.get(s, 0) + 1
            log.info(f"  {category}: {len(result)} traders {dict(src_counts)}")

        # Dedupe by wallet (first seen wins — order is by category list)
        seen = set()
        unique = []
        for t in all_result:
            w = t.get("proxyWallet", "")
            if w and w not in seen:
                seen.add(w)
                unique.append(t)
        counts = {}
        for t in unique:
            s = t.get("_source", "?")
            counts[s] = counts.get(s, 0) + 1
        log.info(f"Multi-leaderboard: {len(unique)} traders (by period + multi/trending): {counts}")
        return unique

    def _fetch_multi_leaderboard_for_category(self, category: str, limit_mult: int,
                                              seen_wallets: set) -> list:
        """Fetch Multi (Day, Week, Month) then Trending (Day, Week, Month) for one leaderboard category."""
        result = []
        seen = set(seen_wallets)

        # Quality thresholds by period — Day/Week/Month use period-specific thresholds
        def _passes_quality(t: dict, period: str) -> bool:
            pnl = float(t.get("pnl") or 0)
            vol = float(t.get("vol") or t.get("volume") or 0)
            if period == "DAY":
                min_pnl, min_vol = DAY_MIN_PNL, DAY_MIN_VOLUME
            elif period == "WEEK":
                min_pnl, min_vol = WEEK_MIN_PNL, WEEK_MIN_VOLUME
            else:
                min_pnl, min_vol = MONTH_MIN_PNL, MONTH_MIN_VOLUME
            if min_pnl > 0 and pnl < min_pnl:
                return False
            if min_vol > 0 and vol < min_vol:
                return False
            return True

        # Category 1: Multi (top PnL) — Month, Week, Day (all use same quality filters)
        for period, multi_n in [
            ("MONTH", MULTI_MONTH),
            ("WEEK", MULTI_WEEK),
            ("DAY", MULTI_DAY),
        ]:
            if multi_n <= 0:
                continue
            fetch_n = max(multi_n * limit_mult, 30)
            multi_list = self.data_api.get_leaderboard(
                time_period=period, category=category,
                order_by=ORDER_LEADERBOARD_BY, limit=fetch_n,
            )
            for t in multi_list:
                t["_source"] = f"{period}_MULTI"
            added = 0
            for t in multi_list:
                if added >= multi_n:
                    break
                w = t.get("proxyWallet", "")
                if w and w not in seen and _passes_quality(t, period):
                    seen.add(w)
                    result.append(t)
                    added += 1
            time.sleep(0.3)

        # Category 2: Trending (top volume) — Month, Week, Day (all use same quality filters)
        for period, trend_n in [
            ("MONTH", TRENDING_MONTH),
            ("WEEK", TRENDING_WEEK),
            ("DAY", TRENDING_DAY),
        ]:
            if trend_n <= 0:
                continue
            fetch_n = max(trend_n * limit_mult, 30)
            trend_list = self.data_api.get_leaderboard(
                time_period=period, category=category,
                order_by="VOL", limit=fetch_n,
            )
            for t in trend_list:
                t["_source"] = f"{period}_TRENDING"
            added = 0
            for t in trend_list:
                if added >= trend_n:
                    break
                w = t.get("proxyWallet", "")
                if w and w not in seen and _passes_quality(t, period):
                    seen.add(w)
                    result.append(t)
                    added += 1
            time.sleep(0.3)

        return result

    def _cap_with_variety(self, traders: list, cap: int) -> list:
        """Cap traders while preserving period variety (Day, Week, Month). Round-robin across sources."""
        if cap <= 0 or len(traders) <= cap:
            return traders
        by_source: dict[str, list] = {}
        for t in traders:
            src = t.get("_source", "?")
            by_source.setdefault(src, []).append(t)
        # Round-robin: pick one from each source in turn until cap reached
        order = ["DAY_MULTI", "WEEK_MULTI", "MONTH_MULTI", "DAY_TRENDING", "WEEK_TRENDING", "MONTH_TRENDING"]
        result = []
        idx = {s: 0 for s in order}
        while len(result) < cap:
            added = False
            for src in order:
                if len(result) >= cap:
                    break
                lst = by_source.get(src, [])
                i = idx.get(src, 0)
                if i < len(lst):
                    result.append(lst[i])
                    idx[src] = i + 1
                    added = True
            if not added:
                break
        # If still under cap, append remaining
        seen = {id(t) for t in result}
        for t in traders:
            if len(result) >= cap:
                break
            if id(t) not in seen:
                result.append(t)
                seen.add(id(t))
        return result

    def _refresh_ensemble_cache(self, traders: list):
        """Build (condition_id, outcome) -> count of our traders with that position (for ensemble voting)."""
        self._ensemble_cache.clear()
        for t in traders:
            wallet = t.get("proxyWallet", "")
            if not wallet:
                continue
            try:
                positions = self.data_api.get_user_positions(wallet)
                for pos in positions or []:
                    cid = pos.get("conditionId") or pos.get("condition_id") or ""
                    outcome = pos.get("outcome", "Yes")
                    if cid:
                        key = f"{cid}_{outcome}"
                        self._ensemble_cache[key] = self._ensemble_cache.get(key, 0) + 1
            except Exception as e:
                log.debug(f"Ensemble cache: skip {wallet[:10]}...: {e}")
            time.sleep(0.3)
        log.debug(f"Ensemble cache: {len(self._ensemble_cache)} positions")

    def _get_our_performance(self) -> dict:
        """Our wins/losses/pnl per trader from trades_log. Returns {wallet: {wins, losses, pnl}}."""
        trade_list = load_json(TRADES_LOG_FILE, [])
        if not isinstance(trade_list, list):
            trade_list = []
        perf = {}
        for t in trade_list:
            if not isinstance(t, dict) or t.get("side") != "SELL" or not t.get("success"):
                continue
            wallet = (t.get("trader_wallet") or t.get("_trader_wallet") or "").strip().lower()
            if not wallet:
                continue
            pnl = float(t.get("pnl") or 0)
            if wallet not in perf:
                perf[wallet] = {"wins": 0, "losses": 0, "pnl": 0.0}
            if pnl > 0:
                perf[wallet]["wins"] += 1
            else:
                perf[wallet]["losses"] += 1
            perf[wallet]["pnl"] += pnl
        return perf

    def _apply_whale_weights(self, traders: list):
        """
        Weight copy ratios by trader PnL rank + period.
        Then apply win-rate adjustment and our-performance adjustment for robustness.
        """
        n = len(traders)
        our_perf = self._get_our_performance() if WEIGHT_OUR_PERFORMANCE_ENABLED else {}

        if n <= 1:
            for t in traders:
                base = 1.0
                src = (t.get("_source") or "").upper()
                if src.startswith("DAY_") and DAY_TRADER_WEIGHT != 1.0:
                    base = DAY_TRADER_WEIGHT
                weight = base
                wr = float(t.get("_win_rate") or 0)
                if WEIGHT_WIN_RATE_ADJUSTED and wr > 0:
                    weight *= max(0.7, min(1.3, 0.5 + wr))
                wallet = (t.get("proxyWallet") or "").strip().lower()
                if our_perf and WEIGHT_OUR_PERFORMANCE_ENABLED and wallet:
                    pt = our_perf.get(wallet, {})
                    total = pt.get("wins", 0) + pt.get("losses", 0)
                    if total >= WEIGHT_OUR_PERFORMANCE_MIN_TRADES:
                        pnl = pt.get("pnl", 0)
                        if pnl > WEIGHT_OUR_PERFORMANCE_THRESHOLD:
                            weight *= WEIGHT_OUR_PERFORMANCE_BOOST
                        elif pnl < -WEIGHT_OUR_PERFORMANCE_THRESHOLD:
                            weight *= WEIGHT_OUR_PERFORMANCE_REDUCE
                if WEIGHT_VARIANCE_PENALTY_ENABLED:
                    cached = self.win_rate_analyzer.cache.get(wallet, {})
                    pnl_std = cached.get("pnl_std", 0)
                    if pnl_std > WEIGHT_VARIANCE_PENALTY_STD_THRESHOLD:
                        weight *= WEIGHT_VARIANCE_PENALTY_MULT
                t["_copy_weight"] = round(max(0.1, min(3.0, weight)), 2)
            return

        for i, t in enumerate(traders):
            # Linear interpolation: top trader gets WHALE_WEIGHT_MULTIPLIER, bottom gets 0.7x
            # This makes top traders dominate and bottom traders contribute less noise
            bottom_weight = 0.70  # Bottom trader copy weight (was 1.0 — now reduced)
            weight = bottom_weight + (WHALE_WEIGHT_MULTIPLIER - bottom_weight) * (1 - i / (n - 1))
            src = (t.get("_source") or "").upper()
            if src.startswith("DAY_") and DAY_TRADER_WEIGHT != 1.0:
                weight *= DAY_TRADER_WEIGHT
            # Win-rate adjustment: steeper curve — 70% WR → 1.25x, 55% WR → 0.98x, 40% WR → 0.80x
            if WEIGHT_WIN_RATE_ADJUSTED:
                wr = float(t.get("_win_rate") or 0)
                if wr > 0:
                    weight *= max(0.6, min(1.50, 0.5 + (wr * 1.5) - 0.4))
            # Our-performance adjustment: boost profitable, reduce unprofitable
            if our_perf and WEIGHT_OUR_PERFORMANCE_ENABLED:
                wallet = (t.get("proxyWallet") or "").strip().lower()
                if wallet:
                    pt = our_perf.get(wallet, {})
                    total = pt.get("wins", 0) + pt.get("losses", 0)
                    if total >= WEIGHT_OUR_PERFORMANCE_MIN_TRADES:
                        pnl = pt.get("pnl", 0)
                        if pnl > WEIGHT_OUR_PERFORMANCE_THRESHOLD:
                            weight *= WEIGHT_OUR_PERFORMANCE_BOOST
                        elif pnl < -WEIGHT_OUR_PERFORMANCE_THRESHOLD:
                            weight *= WEIGHT_OUR_PERFORMANCE_REDUCE
            # Consistency / variance penalty: reduce weight for volatile PnL traders
            if WEIGHT_VARIANCE_PENALTY_ENABLED:
                cached = self.win_rate_analyzer.cache.get((t.get("proxyWallet") or "").strip().lower(), {})
                pnl_std = cached.get("pnl_std", 0)
                if pnl_std > WEIGHT_VARIANCE_PENALTY_STD_THRESHOLD:
                    weight *= WEIGHT_VARIANCE_PENALTY_MULT
            t["_copy_weight"] = round(max(0.1, min(3.0, weight)), 2)

    def should_refresh_leaderboard(self) -> bool:
        return time.time() - self.last_leaderboard_refresh > LEADERBOARD_REFRESH_MINUTES * 60

    # ---- Balance monitoring ----

    def _balance_wellness_log(self, balance: float) -> None:
        """Log our open positions (copy trades) when balance is refreshed — cost basis + optional chain count."""
        if not BALANCE_WELLNESS_LOG:
            return
        try:
            n = len(self.paper.positions)
            at_cost = 0.0
            for p in self.paper.positions.values():
                try:
                    sz = float(p.get("size") or 0)
                    ap = float(p.get("avg_price") or 0)
                    if sz > 0 and ap > 0:
                        at_cost += sz * ap
                except (TypeError, ValueError):
                    continue
            at_cost = round(at_cost, 2)
            base = f"cash ${balance:.2f} | {n} open (our trades) | ~${at_cost:.2f} at cost"
            if TEST_MODE:
                log.info("WELLNESS: %s (paper)", base)
                return
            chain_n: Optional[int] = None
            if BALANCE_WELLNESS_CHAIN_COMPARE and self.live_trader:
                w = self.live_trader.get_wallet_address()
                if w:
                    try:
                        oc = self.data_api.get_user_positions(w)
                        chain_n = len(
                            [p for p in (oc or []) if float(p.get("size") or 0) > 0.01]
                        )
                    except Exception as ex:
                        log.debug("WELLNESS chain compare: %s", ex)
            if chain_n is not None and chain_n != n:
                log.warning(
                    "WELLNESS: paper=%d open vs chain=%d — possible drift/manual trade; POSITION_SYNC will reconcile | %s",
                    n,
                    chain_n,
                    base,
                )
            else:
                suffix = f" | on-chain positions: {chain_n}" if chain_n is not None else ""
                log.info("WELLNESS: %s%s", base, suffix)
        except Exception as ex:
            log.debug("WELLNESS: %s", ex)

    def check_balance(self):
        if not BALANCE_MONITOR_ENABLED:
            return
        now = time.time()
        if now - self.last_balance_check < BALANCE_CHECK_INTERVAL:
            return
        self.last_balance_check = now

        if TEST_MODE:
            balance = self.paper.balance
        else:
            balance = self.live_trader.get_balance()

        if balance < MIN_BALANCE_USDC:
            if not self.balance_paused:
                log.warning(f"LOW BALANCE: ${balance:.2f} < ${MIN_BALANCE_USDC:.2f} – pausing trading")
                self.balance_paused = True
                self.notifier.balance_warning(balance, MIN_BALANCE_USDC)
        else:
            if self.balance_paused:
                log.info(f"Balance recovered: ${balance:.2f} – resuming trading")
                self.notifier.send(f"✅ Balance recovered: ${balance:,.2f} – trading resumed", "success")
            self.balance_paused = False

        self._balance_wellness_log(balance)

    # ---- Trade detection ----

    @staticmethod
    def _trade_hash(trade: dict) -> str:
        """Dedupe key for activity / WS rows. Prefer chain tx hashes; else v3 VWAP/notional fingerprint — do not key on timestamp
        (raw price/size jitter made the same fill hash differently each poll → Fly re-ran SKIP/copy). BOT_REVIEW §4.4."""
        wallet = (
            trade.get("proxyWallet") or trade.get("_trader_wallet") or trade.get("maker") or trade.get("taker") or ""
        ).strip().lower()
        cid = (trade.get("conditionId") or trade.get("condition_id") or trade.get("market") or "").strip()
        asset = (trade.get("asset") or trade.get("asset_id") or "").strip()
        side = (trade.get("side") or "").upper()
        # Chain hashes only — do not use activity `id` here: some feeds omit tx or expose a non-stable id,
        # which made the same fill hash differently each poll; stable fallback below covers no-tx rows.
        for k in ("transactionHash", "transaction_hash", "txHash", "tx_hash"):
            v = trade.get(k)
            if v is not None and str(v).strip() != "":
                return hashlib.md5(
                    f"v2|{wallet}|{cid}|{asset}|{side}|{str(v).strip()}".encode()
                ).hexdigest()
        # v3 fallback: raw `price`/`size` from the API can differ slightly each poll; use VWAP + rounded
        # usdc/size/outcome so the same logical fill keeps one hash across polls (SEEN_TRADES_HASH_VERSION 3).
        outcome = (trade.get("outcome") or "").strip()
        try:
            u = float(trade.get("usdcSize") or 0)
        except (TypeError, ValueError):
            u = 0.0
        try:
            s = float(trade.get("size") or 0)
        except (TypeError, ValueError):
            s = 0.0
        vw = _activity_row_price(trade)
        if vw <= 0:
            try:
                raw = float(trade.get("price") or trade.get("_band_price") or 0)
                vw = max(0.0, min(1.0, raw)) if raw > 0 else 0.0
            except (TypeError, ValueError):
                vw = 0.0
        ru = round(u, 4)
        rs = round(s, 4)
        rvw = round(vw, 5)
        return hashlib.md5(
            f"v3|{wallet}|{cid}|{asset}|{side}|{outcome}|{ru}|{rs}|{rvw}".encode()
        ).hexdigest()

    @staticmethod
    def _activity_timestamp(act: dict) -> Optional[datetime]:
        """Parse activity row time. Data API often returns `timestamp` as Unix seconds (int); also ISO strings."""
        raw = None
        for key in ("timestamp", "createdAt", "date"):
            v = act.get(key)
            if v is not None and v != "":
                raw = v
                break
        if raw is None:
            return None
        if isinstance(raw, (int, float)):
            try:
                return datetime.fromtimestamp(float(raw), tz=timezone.utc)
            except (ValueError, OSError):
                return None
        s = str(raw).strip()
        if not s:
            return None
        if s.isdigit():
            try:
                return datetime.fromtimestamp(int(s), tz=timezone.utc)
            except (ValueError, OSError):
                return None
        try:
            trade_time = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if trade_time.tzinfo is None:
                trade_time = trade_time.replace(tzinfo=timezone.utc)
            return trade_time
        except Exception:
            return None

    def _pick_newest_activity_for_snapshot(self, activities: list) -> Optional[dict]:
        """Newest activity row for startup snapshot logs (loose age — copy logic unchanged)."""
        if not activities:
            return None
        snap_cutoff = datetime.now(timezone.utc) - timedelta(minutes=max(1, STARTUP_LEADER_SNAPSHOT_AGE_MINUTES))
        scored = []
        for a in activities:
            tt = self._activity_timestamp(a)
            if tt is not None and tt < snap_cutoff:
                continue
            scored.append((tt.timestamp() if tt else 0.0, a))
        if scored:
            scored.sort(key=lambda x: x[0], reverse=True)
            return scored[0][1]
        scored2 = []
        for a in activities:
            tt = self._activity_timestamp(a)
            scored2.append((tt.timestamp() if tt else 0.0, a))
        scored2.sort(key=lambda x: x[0], reverse=True)
        return scored2[0][1] if scored2 else None

    def detect_new_trades(self, ws_triggered: bool = False) -> list[dict]:
        """Poll activity API. When ws_triggered=True (from WebSocket last_trade_price), mark trades from_ws=True."""
        new_trades = []
        # When we skip closed/resolved markets below, we still add the hash to seen_trades — persist so restarts don't re-list them as "new"
        need_persist_seen = False
        # Diagnostics when len(new_trades)==0: distinguish "feed is all deduped" vs "unseen rows skipped by filters"
        total_rows_fetched = 0
        total_after_age = 0
        already_seen_count = 0
        unseen_entered = 0
        skip_reasons: dict[str, int] = {}
        self._leader_activity_bot_lines = 0  # cap per-poll lines from _record_trade_activity → bot log
        self._leader_snapshot_lines = 0  # cap SNAPSHOT leader lines per poll

        def _bump_skip(reason_key: str) -> None:
            skip_reasons[reason_key] = skip_reasons.get(reason_key, 0) + 1

        # Only copy trades from the last X minutes — SELLs stay strict; BUYs can be any age if they pass risk checks
        max_age_minutes = int(os.getenv("MAX_TRADE_AGE_MINUTES", "3"))  # 3min for SELLs (we want recent exits)
        max_age_buy_minutes = int(os.getenv("MAX_TRADE_AGE_MINUTES_BUY", "0"))  # 0 = no age limit for BUYs (copy if profitable and passes all requirements)
        # During startup: use stricter max age for first few minutes only
        elapsed_min = (time.time() - getattr(self, "_bot_start_time", 0)) / 60
        if STARTUP_MAX_TRADE_AGE_MINUTES > 0 and elapsed_min < max(STARTUP_NO_COPY_MINUTES, 1):
            max_age_minutes = min(max_age_minutes, STARTUP_MAX_TRADE_AGE_MINUTES)
        activity_limit = int(os.getenv("ACTIVITY_POLL_LIMIT", "25"))  # per side; 25 helps catch SELLs
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
        # BUYs: no age cutoff when max_age_buy_minutes is 0; otherwise use that window
        cutoff_buy = (datetime.now(timezone.utc) - timedelta(minutes=max_age_buy_minutes)) if max_age_buy_minutes > 0 else None
        effective_max_positions = self._get_effective_max_positions()

        for trader in self.top_traders:
            wallet = (trader.get("proxyWallet") or "").strip().lower()
            if not wallet:
                continue
            try:
                # Fetch both BUY and SELL — Polymarket activity may bias toward BUYs; explicit SELL fetch ensures we detect exits
                activities = list(self.data_api.get_user_activity(
                    wallet=wallet, limit=activity_limit, trade_type="TRADE"
                ))
                sells = self.data_api.get_user_activity(
                    wallet=wallet, limit=activity_limit, trade_type="TRADE", side="SELL"
                )
                seen_hashes = {self._trade_hash(a) for a in activities}
                for a in (sells or []):
                    if self._trade_hash(a) not in seen_hashes:
                        activities.append(a)
                        seen_hashes.add(self._trade_hash(a))
                # LIVE no-copy: when leader rows are already persisted in seen_trades, detect_new_trades yields 0 new and no SKIP lines.
                # Emit one SNAPSHOT line per trader (already-seen recent feed) so fly logs show BUY/SELL during the window; copy still starts after STARTUP_NO_COPY_MINUTES.
                if (
                    STARTUP_LEADER_SNAPSHOT
                    and LOG_LEADER_ACTIVITY_TO_BOT_LOG
                    and not TEST_MODE
                    and STARTUP_NO_COPY_MINUTES > 0
                ):
                    elapsed_min = (time.time() - getattr(self, "_bot_start_time", 0)) / 60
                    if elapsed_min < STARTUP_NO_COPY_MINUTES:
                        snap = self._pick_newest_activity_for_snapshot(activities)
                        if snap is not None:
                            _pn = _activity_row_price(snap)
                            if _pn > 0:
                                snap["price"] = _pn
                            snap["_trader_name"] = trader.get("userName") or trader.get("pseudonym") or wallet[:10]
                            snap["_trader_wallet"] = wallet
                            h = self._trade_hash(snap)
                            if h in self.seen_trades:
                                n = getattr(self, "_leader_snapshot_lines", 0)
                                if n < STARTUP_LEADER_SNAPSHOT_LINES:
                                    self._leader_snapshot_lines = n + 1
                                    tr = (snap.get("_trader_name") or "?")[:32]
                                    side = (snap.get("side") or "?").upper()
                                    title = (snap.get("title") or "")[:36]
                                    sfx = _leader_fill_log_suffix(snap)
                                    log.info(
                                        "SNAPSHOT leader %s | %s | already seen — no copy yet (first %dm)%s | %s",
                                        tr,
                                        side,
                                        STARTUP_NO_COPY_MINUTES,
                                        sfx,
                                        title,
                                    )
                for act in activities:
                    total_rows_fetched += 1
                    # Skip old trades. SELLs: use max_age window. BUYs: no age filter if cutoff_buy is None (copy if passes all requirements)
                    trade_time = self._activity_timestamp(act)
                    side_act = (act.get("side") or "BUY").upper()
                    cutoff_use = cutoff_buy if side_act == "BUY" else cutoff
                    if cutoff_use is not None:
                        # We require a valid timestamp when age filter applies (SELLs or BUYs with max age)
                        if trade_time is None:
                            h = self._trade_hash(act)
                            self.seen_trades.add(h)
                            continue  # No timestamp = skip (avoid processing 4-day-old activity API bloat)
                        if trade_time < cutoff_use:
                            h = self._trade_hash(act)
                            self.seen_trades.add(h)
                            continue

                    h = self._trade_hash(act)
                    total_after_age += 1
                    if h in self.seen_trades:
                        already_seen_count += 1
                        continue
                    unseen_entered += 1
                    # Do NOT add to seen_trades until we append to new_trades or permanently skip.
                    # Adding before LIVE startup / max-pos / copy-too-small skips burned hashes — those rows never retried after startup or when room frees (always "0 new").
                    act["_trader_name"] = trader.get("userName") or trader.get("pseudonym") or wallet[:10]
                    act["_trader_wallet"] = wallet
                    # VWAP for sizing; _band_price = API price for MIN/MAX (before overwriting price)
                    band_p = _price_for_min_max_band(act)
                    _pn = _activity_row_price(act)
                    if band_p > 0:
                        act["_band_price"] = band_p
                    elif _pn > 0:
                        act["_band_price"] = _pn
                    if _pn > 0:
                        act["price"] = _pn
                    # During startup: filter BUYs before they reach execute_copy (no LIVE copies until window ends)
                    side = (act.get("side") or "BUY").upper()
                    if side == "BUY" and STARTUP_NO_COPY_MINUTES > 0:
                        elapsed_min = (time.time() - getattr(self, "_bot_start_time", 0)) / 60
                        if elapsed_min < STARTUP_NO_COPY_MINUTES:
                            # LIVE: always skip all BUYs during startup — avoids profit-on-loadup issues
                            if not TEST_MODE:
                                self._record_trade_activity(
                                    act,
                                    "skipped",
                                    f"No-copy window ({STARTUP_NO_COPY_MINUTES}m): leader BUY not copied yet",
                                )
                                _bump_skip("startup_live_buy")
                                if STARTUP_NO_COPY_MARK_SEEN:
                                    self.seen_trades.add(h)
                                    need_persist_seen = True
                                continue
                            # PAPER: use STARTUP_SKIP_LOSING_ONLY logic
                            # Skip price too low/high (silent — no log flood)
                            band = float(act.get("_band_price") or 0)
                            if band <= 0:
                                band = float(act.get("price") or 0)
                            if band > 0:
                                effective_min = max(MIN_PRICE, STARTUP_MIN_PRICE) if STARTUP_MIN_PRICE > 0 else MIN_PRICE
                                if band > MAX_PRICE:
                                    self._record_trade_activity(act, "skipped", f"Startup: $/share {_fmt_price_for_log(band)} outside [{effective_min},{MAX_PRICE}]")
                                    _bump_skip("startup_paper_price")
                                    self.seen_trades.add(h)
                                    continue
                                if band < effective_min:
                                    self._record_trade_activity(act, "skipped", f"Startup: $/share {_fmt_price_for_log(band)} outside [{effective_min},{MAX_PRICE}]")
                                    _bump_skip("startup_paper_price")
                                    self.seen_trades.add(h)
                                    continue
                            if STARTUP_SKIP_LOSING_ONLY:
                                # Analyze: skip only if position is losing (current < entry)
                                entry = float(act.get("price") or 0)
                                token_id = act.get("asset") or act.get("asset_id") or ""
                                if entry > 0 and token_id:
                                    try:
                                        current = self.data_api.get_market_midpoint(token_id)
                                        if current > 0 and current < entry:
                                            log.debug(f"Startup: skip BUY (losing ${entry:.2f} → ${current:.2f}) | {act.get('title','')[:40]}")
                                            self._record_trade_activity(act, "skipped", f"Startup: losing ${entry:.2f} → ${current:.2f}")
                                            _bump_skip("startup_paper_losing")
                                            self.seen_trades.add(h)
                                            continue
                                    except Exception:
                                        pass
                                # Neutral/profit or couldn't analyze — allow
                            else:
                                self._record_trade_activity(act, "skipped", "Startup: skip all BUYs")
                                _bump_skip("startup_paper_all")
                                self.seen_trades.add(h)
                                continue  # Original: skip all BUYs during window
                    # Pre-filter BUYs that would fail risk checks — avoids log flood (startup + ongoing)
                    if side == "BUY":
                        title = (act.get("title") or "").lower()
                        # Blocked keywords — record for kick (like crypto up/down) then skip
                        if BLOCKED_MARKET_KEYWORDS and any(kw in title for kw in BLOCKED_MARKET_KEYWORDS):
                            if wallet:
                                self._record_blocked_keyword_block(wallet)
                            self._record_trade_activity(act, "skipped", "Blocked keyword")
                            _bump_skip("blocked_keyword")
                            self.seen_trades.add(h)
                            continue
                        # Crypto up/down — record for kick first (so price-skipped crypto still counts), then skip
                        if BLOCK_CRYPTO_UP_DOWN and CRYPTO_UP_DOWN_KEYWORDS:
                            if "up or down" in title and any(kw in title for kw in CRYPTO_UP_DOWN_KEYWORDS):
                                if wallet and KICK_CRYPTO_HEAVY_ENABLED:
                                    now = time.time()
                                    times = self._crypto_block_times.setdefault(wallet, [])
                                    times.append(now)
                                    self._crypto_block_times[wallet] = [t for t in times if t > now - 3600]
                                    self._maybe_kick_after_crypto_block(wallet)
                                self._record_trade_activity(act, "skipped", "Crypto up/down")
                                _bump_skip("crypto_up_down")
                                self.seen_trades.add(h)
                                continue
                        band = float(act.get("_band_price") or 0)
                        if band <= 0:
                            band = float(act.get("price") or 0)
                        if band > 0:
                            if band > MAX_PRICE:
                                self._record_trade_activity(act, "skipped", f"$/share {_fmt_price_for_log(band)} outside [{MIN_PRICE},{MAX_PRICE}]")
                                _bump_skip("price_band")
                                self.seen_trades.add(h)
                                continue
                            if band < MIN_PRICE:
                                self._record_trade_activity(act, "skipped", f"$/share {_fmt_price_for_log(band)} outside [{MIN_PRICE},{MAX_PRICE}]")
                                _bump_skip("price_band")
                                self.seen_trades.add(h)
                                continue
                        # Max positions full (reserve-based or scale-by-portfolio)
                        open_count = self.paper.get_open_position_count()
                        if open_count >= effective_max_positions:
                            self._record_trade_activity(act, "skipped", f"Max positions ({open_count}/{effective_max_positions})")
                            _bump_skip("max_positions")
                            continue  # retry when slots free — do not mark seen
                        # Copy size too small — rough pre-filter (leader spend = usdcSize or VWAP notional)
                        usdc_size = _leader_trade_usdc_for_notional(act)
                        copy_usdc = usdc_size * COPY_RATIO * (act.get("_copy_weight") or trader.get("_copy_weight") or 1.0)
                        if copy_usdc > 0 and copy_usdc < MIN_TRADE_USDC and not USE_FULL_SIZE_WHEN_COPY_SMALL:
                            self._record_trade_activity(act, "skipped", f"Copy ${copy_usdc:.2f} < ${MIN_TRADE_USDC}")
                            _bump_skip("copy_small_prefilter")
                            continue  # retry if leader size grows / aggregate — do not mark seen
                    # Same as passes_risk_checks 0d: do not treat as "new" activity when market is closed/resolved (stops log spam; titles often show old calendar dates)
                    cid_early = (act.get("conditionId") or act.get("condition_id") or "").strip()
                    if cid_early:
                        try:
                            h_end = self._cached_market_hours_to_end(cid_early)
                            if h_end is not None and h_end <= 0:
                                self._record_trade_activity(act, "skipped", "Market already ended")
                                _bump_skip("market_ended")
                                need_persist_seen = True
                                self.seen_trades.add(h)
                                continue
                        except Exception:
                            pass
                    act["_trader_name"] = (trader.get("userName") or
                                           trader.get("pseudonym") or wallet[:10])
                    act["_trader_rank"] = trader.get("rank", "?")
                    act["_trader_wallet"] = wallet
                    act["_copy_weight"] = trader.get("_copy_weight", 1.0)
                    act["_win_rate"] = trader.get("_win_rate", 0)
                    act["_trader_pnl"] = trader.get("pnl", 0)
                    act["from_ws"] = ws_triggered
                    self.seen_trades.add(h)
                    new_trades.append(act)
            except Exception as e:
                log.warning(f"Error polling {wallet[:10]}...: {e}")
            # Only add extra delay when not using global API throttle (streamline when API_MIN_DELAY_SEC is set)
            if API_MIN_DELAY_SEC <= 0:
                time.sleep(0.5)

        # Persist seen_trades when we have trades to process or we marked hashes for closed markets (avoid thrashing on every poll)
        if new_trades or need_persist_seen:
            recent = list(self.seen_trades)[-5000:]
            self.seen_trades = set(recent)
            state = load_json(STATE_FILE, {})
            state["seen_trades"] = recent
            save_json(STATE_FILE, state)

        # For main loop: one-line INFO when 0 new (WS / slow poll) — see _log_activity_poll_zero_new
        self._last_activity_poll_stats = {
            "total_rows_fetched": total_rows_fetched,
            "total_after_age": total_after_age,
            "already_seen_count": already_seen_count,
            "unseen_entered": unseen_entered,
            "skip_reasons": dict(skip_reasons),
            "max_age_sell_min": max_age_minutes,
            "max_age_buy_min": max_age_buy_minutes,
        }

        if not new_trades and total_after_age > 0:
            if unseen_entered == 0:
                log.debug(
                    "Activity poll: 0 new — all %d row(s) after age filter already in seen_trades (dedupe). "
                    "Waiting for new leader fills not yet in history.",
                    total_after_age,
                )
            else:
                log.debug(
                    "Activity poll: 0 new — %d/%d row(s) already seen; %d unseen row(s) skipped by filters "
                    "(startup no-copy, max positions, copy size, ended market, price band, etc.)",
                    already_seen_count,
                    total_after_age,
                    unseen_entered,
                )
                if skip_reasons:
                    ordered = sorted(skip_reasons.items(), key=lambda x: (-x[1], x[0]))
                    log.debug(
                        "  Unseen skip breakdown: %s",
                        ", ".join(f"{k}={v}" for k, v in ordered),
                    )

        return new_trades

    def _log_activity_poll_zero_new(self, verbose_poll: bool) -> None:
        """Explain why detect_new_trades returned [] when scheduled poll runs (INFO if verbose_poll)."""
        if not verbose_poll:
            return
        st = getattr(self, "_last_activity_poll_stats", None) or {}
        tr = int(st.get("total_rows_fetched") or 0)
        ta = int(st.get("total_after_age") or 0)
        if tr == 0:
            log.info(
                "Activity poll detail: Data API returned 0 activity rows for all leaders (check traders / API)."
            )
            return
        if ta == 0:
            smb = st.get("max_age_buy_min")
            s = int(st.get("max_age_sell_min") or 0)
            buy_part = "no BUY age limit" if not smb else f"BUY≤{smb}min"
            log.info(
                "Activity poll detail: %d activity row(s) from API, 0 after age filter — "
                "all older than window (SELL≤%dmin; %s). Raise MAX_TRADE_AGE_MINUTES / MAX_TRADE_AGE_MINUTES_BUY in env if needed.",
                tr,
                s,
                buy_part,
            )
            return
        ue = int(st.get("unseen_entered") or 0)
        if ue == 0:
            log.info(
                "Activity poll detail: Data API returned %d leader activity row(s) (trades) in the age window — "
                "all were already processed before (hash in seen_trades). This is not “no trades”; it means no *new* "
                "fills since the last unseen row. Next copy when a leader gets a fill we have not hashed yet.",
                ta,
            )
            return
        sr = st.get("skip_reasons") or {}
        if isinstance(sr, dict) and sr:
            ordered = sorted(sr.items(), key=lambda x: (-x[1], x[0]))
            detail = ", ".join(f"{k}={v}" for k, v in ordered[:12])
            log.info(
                "Activity poll detail: %d unseen row(s) skipped by pre-filters — %s",
                ue,
                detail,
            )
        else:
            log.info(
                "Activity poll detail: %d unseen row(s) skipped (startup no-copy, max positions, price band, etc.)",
                ue,
            )

    def _is_scaling_active(self) -> tuple[bool, bool, bool]:
        """Returns (compound_active, position_scale_active, per_market_scale_active).
        When SCALE_MODE=auto, scaling activates when portfolio >= start * (1 + AUTO_SCALE_GROWTH_THRESHOLD)."""
        if SCALE_MODE == "on":
            return True, True, True
        if SCALE_MODE == "off":
            return False, False, False
        if SCALE_MODE == "auto":
            try:
                if TEST_MODE:
                    port = self.paper.get_portfolio_value(self.data_api)
                else:
                    port = self.live_trader.get_balance()
                start = COMPOUND_STARTING_BALANCE or PORTFOLIO_SCALE_BASE or 1
                threshold = max(0, AUTO_SCALE_GROWTH_THRESHOLD)
                active = port >= start * (1 + threshold) if start > 0 else False
                return active, active, active
            except Exception:
                return False, False, False
        # SCALE_MODE unset — use individual flags
        return (
            COMPOUND_ENABLED,
            SCALE_MAX_POSITION_WITH_PORTFOLIO,
            SCALE_MAX_USDC_PER_MARKET,
        )

    def _get_effective_max_usdc_per_market(self) -> float:
        """Effective per-market cap; scaled with portfolio when per-market scaling is active."""
        _, _, per_market_scale = self._is_scaling_active()
        if not per_market_scale or PORTFOLIO_SCALE_BASE <= 0:
            return MAX_USDC_PER_MARKET
        try:
            if TEST_MODE:
                port_val = self.paper.get_portfolio_value(self.data_api)
            else:
                port_val = self.live_trader.get_balance()
            if port_val <= 0:
                return MAX_USDC_PER_MARKET
            growth = min(port_val / PORTFOLIO_SCALE_BASE, SCALE_MAX_USDC_PER_MARKET_GROWTH_CAP)
            return max(MIN_TRADE_USDC, MAX_USDC_PER_MARKET * growth)
        except Exception:
            return MAX_USDC_PER_MARKET

    def _get_effective_max_positions(self) -> int:
        """Max open positions: reserve-based (deployable/MAX_POSITION_USDC) or scale-by-portfolio."""
        if TEST_MODE:
            portfolio_total = self.paper.get_portfolio_value(self.data_api)
        else:
            try:
                portfolio_total = (self.live_trader.get_balance() if self.live_trader else 0) + self.paper.get_positions_value(self.data_api)
            except Exception:
                portfolio_total = self.paper.get_portfolio_value(self.data_api)

        if MIN_WALLET_RESERVE_USDC > 0 and MAX_POSITION_USDC > 0:
            deployable = max(0, portfolio_total - MIN_WALLET_RESERVE_USDC)
            slot_usdc = RESERVE_SLOT_USDC if RESERVE_SLOT_USDC > 0 else MAX_POSITION_USDC
            effective = max(MAX_OPEN_POSITIONS, int(deployable / slot_usdc))  # floor at base, float up
            cap = MAX_OPEN_POSITIONS_CAP or 999
            return min(effective, cap)
        if SCALE_MAX_POSITIONS and PORTFOLIO_SCALE_BASE > 0 and portfolio_total > 0:
            scale = portfolio_total / PORTFOLIO_SCALE_BASE
            effective = max(MAX_OPEN_POSITIONS, int(MAX_OPEN_POSITIONS * scale))
            if MAX_OPEN_POSITIONS_CAP > 0:
                effective = min(effective, MAX_OPEN_POSITIONS_CAP)
            return effective
        return MAX_OPEN_POSITIONS

    @staticmethod
    def _parse_gamma_iso_datetime_utc(end_str: str) -> Optional[datetime]:
        """Parse Gamma endDate / endDateIso. Naive ISO strings are treated as UTC."""
        if not (end_str and isinstance(end_str, str)):
            return None
        s = end_str.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt

    def _hours_to_end_from_gamma_market(self, m: dict) -> Optional[float]:
        """Hours until market end from a Gamma /markets object.

        - None: unknown end time, or endDate is in the past but API does not mark closed
          (Gamma often uses phase boundaries; title window can still be active).
        - Negative (e.g. -1.0): closed or resolved per API — treat as ended.
        - Positive: hours remaining until endDate (for open markets with a future end).
        """
        if not m or not isinstance(m, dict):
            return None
        if m.get("closed") is True or m.get("resolved") is True:
            return -1.0
        end_str = (
            m.get("endDate")
            or m.get("endDateIso")
            or m.get("end_date_iso")
            or m.get("end_date")
            or ""
        )
        if not end_str:
            return None
        end_dt = self._parse_gamma_iso_datetime_utc(str(end_str))
        if end_dt is None:
            return None
        now = datetime.now(timezone.utc)
        h = (end_dt - now).total_seconds() / 3600
        # Do not treat "past endDate" as ended unless API says closed — avoids false skips.
        if h <= 0 and m.get("closed") is not True:
            return None
        return h

    def _cached_market_hours_to_end(self, condition_id: str) -> Optional[float]:
        """Hours until market end; None if unknown; <=0 means past end. Cached ~2 min per market."""
        if not condition_id:
            return None
        now = time.time()
        cache = self._market_end_ttl_cache
        if condition_id in cache:
            ts, h = cache[condition_id]
            if now - ts < 120 and h is not None:
                return h
        try:
            m = self.data_api.get_market_info(condition_id)
            h = self._hours_to_end_from_gamma_market(m)
            cache[condition_id] = (now, h)
            return h
        except Exception:
            return None

    # ---- Risk management ----

    def passes_risk_checks(self, trade: dict) -> tuple[bool, str]:
        band_p = float(trade.get("_band_price") or 0)
        if band_p <= 0:
            band_p = _price_for_min_max_band(trade)
        tp = _activity_row_price(trade)
        if tp > 0:
            trade["price"] = tp
        if band_p > 0:
            trade["_band_price"] = band_p
        side = str(trade.get("side") or "BUY").upper()
        trade.pop("_max_copy_usdc_after_daily_cap", None)

        # SELL trades: leader copy-SELL off → only our automated exits (not mirroring leader exits)
        if side == "SELL":
            if not COPY_LEADER_SELL:
                return False, "Leader copy-SELL disabled (COPY_LEADER_SELL=false)"

        # SELL trades: during startup, skip copy-SELLs to avoid fake realized gains from delayed BUY+SELL in same poll
        if side == "SELL":
            if STARTUP_SKIP_COPY_SELL_MINUTES > 0:
                elapsed_min = (time.time() - getattr(self, "_bot_start_time", 0)) / 60
                if elapsed_min < STARTUP_SKIP_COPY_SELL_MINUTES:
                    return False, f"Startup: skip copy-SELL (first {STARTUP_SKIP_COPY_SELL_MINUTES} min)"
            condition_id = (trade.get("conditionId") or trade.get("condition_id") or "").strip()
            outcome = trade.get("outcome", "Yes")
            key = f"{condition_id}_{outcome}"
            if key in self.paper.positions:
                return True, ""
            # Activity API may return different outcome format (e.g. "Yes" vs "Nuggets") — match by condition_id
            if condition_id:
                prefix = condition_id + "_"
                for pos_key in self.paper.positions:
                    if pos_key.startswith(prefix):
                        return True, ""
            log.info(
                f"SKIP SELL: no position for {condition_id[:16]}…/{outcome} — BUY was likely filtered earlier"
            )
            return False, "No matching position to sell"

        # --- BUY-only risk checks below ---
        condition_id = (trade.get("conditionId") or trade.get("condition_id") or "").strip()

        # 0a. Startup: skip BUYs that are losing; allow neutral/profit when STARTUP_SKIP_LOSING_ONLY
        if STARTUP_NO_COPY_MINUTES > 0:
            elapsed_min = (time.time() - getattr(self, "_bot_start_time", 0)) / 60
            if elapsed_min < STARTUP_NO_COPY_MINUTES:
                # Skip price-too-low trades at startup (use stricter floor if STARTUP_MIN_PRICE set)
                band = float(trade.get("_band_price") or 0)
                if band <= 0:
                    band = float(trade.get("price") or 0)
                effective_min = max(MIN_PRICE, STARTUP_MIN_PRICE) if STARTUP_MIN_PRICE > 0 else MIN_PRICE
                if band > 0 and band < effective_min:
                    return False, f"Startup: $/share too low ({_fmt_price_for_log(band)} < {effective_min})"
                if STARTUP_SKIP_LOSING_ONLY:
                    entry = float(trade.get("price") or 0)
                    token_id = trade.get("asset") or trade.get("asset_id") or ""
                    if entry > 0 and token_id:
                        try:
                            current = self.data_api.get_market_midpoint(token_id)
                            if current > 0 and current < entry:
                                return False, f"Startup: BUY is losing (entry ${_fmt_price_for_log(entry)} → current ${current:.2f})"
                        except Exception:
                            pass
                    # Neutral/profit or couldn't analyze — allow
                else:
                    return False, f"Startup: skipping BUY (first {STARTUP_NO_COPY_MINUTES} min)"

        # 0b. Block short-timeframe / gambling markets
        title = trade.get("title", "").lower()
        for keyword in BLOCKED_MARKET_KEYWORDS:
            if keyword in title:
                w = (trade.get("_trader_wallet") or trade.get("trader_wallet") or "").strip().lower()
                if w:
                    self._record_blocked_keyword_block(w)
                return False, f"Blocked market: '{keyword}'"

        # 0b. Block crypto up/down markets (e.g. "Bitcoin up or down")
        if BLOCK_CRYPTO_UP_DOWN and CRYPTO_UP_DOWN_KEYWORDS:
            if "up or down" in title or "up or down" in trade.get("title", "").lower():
                if any(kw in title for kw in CRYPTO_UP_DOWN_KEYWORDS):
                    wallet = (trade.get("_trader_wallet") or trade.get("trader_wallet") or "").strip().lower()
                    if wallet and KICK_CRYPTO_HEAVY_ENABLED:
                        now = time.time()
                        cutoff = now - 3600
                        times = self._crypto_block_times.setdefault(wallet, [])
                        times.append(now)
                        self._crypto_block_times[wallet] = [t for t in times if t > cutoff]
                        self._maybe_kick_after_crypto_block(wallet)
                    return False, "Blocked: crypto up/down market"
        # 0b2. Block any market with crypto keywords in title (e.g. "Ethereum above $1900", "Solana between $80-$90")
        if BLOCK_CRYPTO_KEYWORD_MARKETS and CRYPTO_UP_DOWN_KEYWORDS:
            if any(kw in title for kw in CRYPTO_UP_DOWN_KEYWORDS):
                return False, "Blocked: crypto keyword in market title"

        # 0c. Block CRYPTO and/or SPORTS category markets
        if EXCLUDE_CRYPTO_TRADERS or EXCLUDE_SPORTS_MARKETS:
            if condition_id:
                try:
                    market = self.data_api.get_market_info(condition_id)
                    cat = (market.get("category") or "").upper()
                    tags = [t.get("label", "").upper() for t in market.get("tags", [])]
                    if EXCLUDE_CRYPTO_TRADERS and (cat == "CRYPTO" or "CRYPTO" in tags):
                        return False, "Blocked: CRYPTO category"
                    if EXCLUDE_SPORTS_MARKETS and (cat == "SPORTS" or "SPORTS" in tags):
                        return False, "Blocked: SPORTS category (3s order delay)"
                except Exception:
                    pass

        # 0d. Past end date: skip when API marks closed/resolved, or endDate passed and not contradicted (cached)
        if condition_id:
            h_end = self._cached_market_hours_to_end(condition_id)
            if h_end is not None and h_end <= 0:
                return False, "Market already ended (closed/resolved or past end — orderbook unavailable)"

        # 0. Balance pause
        if self.balance_paused:
            return False, "Trading paused – low balance"
        # 0b. LIVE: pause if balance hasn't been read successfully in N minutes (BOT_REVIEW §2.2)
        if not TEST_MODE and self.live_trader and BALANCE_STALE_PAUSE_MINUTES > 0:
            last_ok = self.live_trader.get_last_successful_balance_time()
            age = None if last_ok is None else (time.time() - last_ok)
            stale = last_ok is None or (age is not None and age > BALANCE_STALE_PAUSE_MINUTES * 60)
            if stale:
                grace = BALANCE_STALE_CACHE_GRACE_MINUTES * 60 if BALANCE_STALE_CACHE_GRACE_MINUTES > 0 else 0
                has_cache = getattr(self.live_trader, "_balance_cache", None) is not None
                if grace > 0 and has_cache and last_ok is not None and age is not None and age <= grace:
                    pass  # recent successful read still valid; RPC may be flaky
                elif last_ok is None:
                    return False, "Trading paused – balance never read successfully (check RPC / web3)"
                else:
                    return False, f"Trading paused – balance not read successfully in last {BALANCE_STALE_PAUSE_MINUTES} min"

        # 1. Daily loss limit
        if TEST_MODE:
            daily_pnl = self.paper.get_daily_pnl()
        else:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if self.live_daily_pnl_date != today:
                self.live_daily_pnl = 0
                self.live_daily_pnl_date = today
            daily_pnl = self.live_daily_pnl
        if daily_pnl < -DAILY_LOSS_LIMIT:
            return False, f"Daily loss limit hit (${daily_pnl:.2f})"

        # 2. Limit by # of positions (reserve-based or scale-by-portfolio)
        open_count = self.paper.get_open_position_count()
        effective_max = self._get_effective_max_positions()
        if open_count >= effective_max:
            return False, f"Max open positions ({open_count}/{effective_max})"

        # 3. Price bounds (MIN/MAX on API-reported $/share via _band_price, not VWAP)
        try:
            band = float(trade.get("_band_price") or 0)
        except (TypeError, ValueError):
            band = 0.0
        if band <= 0:
            try:
                band = float(trade.get("price") or 0)
            except (TypeError, ValueError):
                band = 0.0
        if band > MAX_PRICE:
            return False, f"Price/share too high ({_fmt_price_for_log(band)} > {MAX_PRICE})"
        if band < MIN_PRICE:
            return False, f"Price/share too low ({_fmt_price_for_log(band)} < {MIN_PRICE})"

        try:
            price = float(trade.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0

        # 4. Min trade size
        usdc_size = _leader_trade_usdc_for_notional(trade)
        copy_usdc = usdc_size * COPY_RATIO
        if copy_usdc < MIN_TRADE_USDC:
            if USE_FULL_SIZE_WHEN_COPY_SMALL and usdc_size >= MIN_TRADE_USDC:
                pass  # Will use full size in calculate_copy_size
            else:
                return False, f"Trade too small (${copy_usdc:.2f})"

        # 5. Category filter (condition_id set in 0d)
        market = None
        if CATEGORY_FILTER_ENABLED and ALLOWED_CATEGORIES and condition_id:
            try:
                market = self.data_api.get_market_info(condition_id)
                tags = [tag.get("label", "").upper() for tag in market.get("tags", [])]
                if not any(cat in tags for cat in ALLOWED_CATEGORIES):
                    category = market.get("category", "UNKNOWN").upper()
                    if category not in ALLOWED_CATEGORIES:
                        return False, f"Category '{category}' not in allowed list"
            except Exception:
                pass  # If we can't check, let it through

        # 5a. Liquidity & activity: skip BUY when pool too small or low activity (less likely to get stuck)
        if (MIN_BOOK_DEPTH_USDC > 0 or MAX_SPREAD_PCT > 0 or MIN_MARKET_VOLUME_24H_USDC > 0):
            token_id = (trade.get("asset") or trade.get("asset_id") or "").strip()
            if token_id:
                if MIN_MARKET_VOLUME_24H_USDC > 0:
                    try:
                        m = market or self.data_api.get_market_info(condition_id)
                        vol = float(m.get("volume24hr") or m.get("volume") or m.get("volume24") or 0)
                        if vol < MIN_MARKET_VOLUME_24H_USDC:
                            return False, f"Market activity too low (24h vol ${vol:,.0f} < ${MIN_MARKET_VOLUME_24H_USDC:,.0f})"
                    except Exception:
                        pass  # If we can't get volume, allow (e.g. API field missing)
                if MIN_BOOK_DEPTH_USDC > 0 or MAX_SPREAD_PCT > 0:
                    book = self.data_api.get_order_book(token_id)
                    if book:
                        if MIN_BOOK_DEPTH_USDC > 0:
                            ask_depth = PolymarketDataAPI.book_ask_depth_usdc(book)
                            # Cap required depth by our actual max trade size (not raw copy_usdc which can be > MAX_POSITION_USDC)
                            effective_copy = min(copy_usdc, MAX_POSITION_USDC)
                            usdc_need = max(MIN_BOOK_DEPTH_USDC, effective_copy)
                            if ask_depth < usdc_need:
                                return False, f"Order book too thin (ask depth ${ask_depth:,.0f} < ${usdc_need:,.0f})"
                        if MAX_SPREAD_PCT > 0:
                            mid = price or self.data_api.get_market_midpoint(token_id)
                            if mid > 0:
                                spread_pct = PolymarketDataAPI.book_spread_pct(book, mid)
                                if spread_pct > MAX_SPREAD_PCT:
                                    return False, f"Spread too wide ({spread_pct:.1%} > {MAX_SPREAD_PCT:.1%})"

        # 5b. Near resolution: skip when close to close AND (copy too small OR price already high)
        # During startup: skip ALL near-resolution (avoids "few cents" trades from initial burst)
        copy_size = self.calculate_copy_size(trade)
        usdc_amount = copy_size * price
        # Per-trader daily cap: clip notional before market cooldown / near-resolution checks (downstream uses clipped $)
        if MAX_USDC_PER_TRADER_PER_DAY > 0 and trade.get("side", "BUY").upper() == "BUY":
            tw = (trade.get("_trader_wallet") or "").strip().lower()
            if tw:
                used = _trader_daily_usdc_used(tw)
                cap = MAX_USDC_PER_TRADER_PER_DAY
                room = max(0.0, cap - used)
                if usdc_amount > room + 1e-9:
                    if DAILY_CAP_CLIP_ENABLED and room >= MIN_TRADE_USDC:
                        trade["_max_copy_usdc_after_daily_cap"] = room
                        copy_size = self.calculate_copy_size(trade)
                        usdc_amount = copy_size * price
                        log.info(
                            "Daily cap clip: copy notional $%.2f (used $%.0f / $%.0f today, trader %s…)",
                            usdc_amount,
                            used,
                            cap,
                            tw[:10],
                        )
                    else:
                        return False, f"Trader daily cap (${used:.0f} + ${usdc_amount:.0f} > ${cap:.0f})"
        if (
            trade.get("side", "BUY").upper() == "BUY"
            and trade.get("_max_copy_usdc_after_daily_cap") is not None
            and 0 < usdc_amount < MIN_TRADE_USDC
        ):
            trade.pop("_max_copy_usdc_after_daily_cap", None)
            return False, f"Daily cap clip left copy below min (${usdc_amount:.2f} < ${MIN_TRADE_USDC})"
        in_startup = STARTUP_NO_COPY_MINUTES > 0 and (time.time() - getattr(self, "_bot_start_time", 0)) / 60 < STARTUP_NO_COPY_MINUTES
        if trade.get("side", "BUY").upper() == "BUY" and condition_id and NEAR_RESOLUTION_HOURS > 0:
            try:
                m = market or self.data_api.get_market_info(condition_id)
                hours_to_end = self._hours_to_end_from_gamma_market(m)
                # Only "near" when a positive, finite window remains (negative used to mean past endDate w/ open API)
                if (
                    hours_to_end is not None
                    and hours_to_end > 0
                    and hours_to_end < NEAR_RESOLUTION_HOURS
                ):
                    # Startup: skip all near-resolution (few-cents upside from stale activity)
                    if in_startup:
                        return False, f"Startup: skip near resolution ({hours_to_end:.1f}h left, max upside tiny)"
                    # Normal: skip if copy too small or price already high
                    if usdc_amount < MIN_TRADE_USDC:
                        return False, f"Near resolution ({hours_to_end:.1f}h left) and copy too small (${usdc_amount:.2f})"
                    if band >= PRICE_SKIP_NEAR_RESOLUTION:
                        return False, f"Near resolution ({hours_to_end:.1f}h left) and $/share already {_fmt_price_for_log(band)} (max upside tiny)"
            except Exception:
                pass  # If we can't parse, allow trade

        # 5c. Same leader + same market: minimum gap between copy-BUYs (independent of global market cooldown)
        if trade.get("side", "BUY").upper() == "BUY" and LEADER_BUY_COOLDOWN_SAME_MARKET_SEC > 0:
            cid_lm = (trade.get("conditionId") or trade.get("condition_id") or "").strip()
            w_lm = (trade.get("_trader_wallet") or "").strip().lower()
            if cid_lm and w_lm:
                k = f"{w_lm}|{cid_lm}"
                last_ts = self._leader_market_last_buy_ts.get(k, 0)
                if last_ts > 0:
                    gap = time.time() - last_ts
                    if gap < LEADER_BUY_COOLDOWN_SAME_MARKET_SEC:
                        rem = int(LEADER_BUY_COOLDOWN_SAME_MARKET_SEC - gap)
                        return False, f"Leader same-market BUY cooldown ({rem}s remaining)"

        # 6. Market cooldown (per-market cap; scaled when per-market scaling active)
        market_cap = self._get_effective_max_usdc_per_market()
        is_sports = False
        if condition_id:
            try:
                m = market or self.data_api.get_market_info(condition_id)
                cat = (m.get("category") or "").upper()
                tags = [t.get("label", "").upper() for t in m.get("tags", [])]
                title = (m.get("question") or m.get("title") or trade.get("title") or "").strip()
                is_sports = cat == "SPORTS" or "SPORTS" in tags or _is_sports_by_title(title)
                if is_sports and MAX_USDC_PER_MARKET_SPORTS > 0:
                    market_cap = min(market_cap, MAX_USDC_PER_MARKET_SPORTS)
                if (
                    is_sports
                    and trade.get("side", "BUY").upper() == "BUY"
                    and self.sports_ws_client
                ):
                    skip_sports, reason = self.sports_ws_client.should_skip_sports_buy(m or {})
                    if skip_sports and reason:
                        return False, f"Sports: {reason}"
            except Exception:
                pass
        can_trade, reason = self.cooldown.can_trade(condition_id, usdc_amount, cap_override=market_cap)
        if not can_trade:
            return False, reason

        return True, ""

    def calculate_copy_size(self, trade: dict) -> float:
        price = trade.get("price", 0.5)
        if price <= 0:
            price = 0.5
        original_size = trade.get("size", 0)

        # Determine effective copy ratio (base or compounded)
        effective_ratio = COPY_RATIO
        compound_active, position_scale_active, _ = self._is_scaling_active()

        if compound_active and COMPOUND_STARTING_BALANCE > 0:
            # Get current total portfolio value (cash + positions)
            if TEST_MODE:
                current_balance = self.paper.get_portfolio_value(self.data_api)
            else:
                current_balance = self.live_trader.get_balance()

            # Scale ratio proportionally to portfolio growth (cap growth so bad balance never inflates size)
            # e.g. started with $1000, portfolio now $1500 → ratio scales by 1.5x
            growth = current_balance / COMPOUND_STARTING_BALANCE
            if COMPOUND_GROWTH_CAP > 0:
                growth = min(growth, COMPOUND_GROWTH_CAP)
            compound_ratio = COPY_RATIO * growth

            # Apply floor and cap
            compound_ratio = max(compound_ratio, COMPOUND_FLOOR_RATIO)
            compound_ratio = min(compound_ratio, COMPOUND_MAX_RATIO)
            effective_ratio = compound_ratio

            # Log when ratio changes significantly
            if abs(effective_ratio - COPY_RATIO) > 0.005:
                log.debug(f"Compound ratio: {COPY_RATIO:.2f} → {effective_ratio:.3f} "
                          f"(balance ${current_balance:,.0f} / "
                          f"start ${COMPOUND_STARTING_BALANCE:,.0f} = {growth:.2f}x)")
            # Log when capped so user knows they could raise COMPOUND_MAX_RATIO for higher portfolios
            raw_compound = COPY_RATIO * growth
            if raw_compound > COMPOUND_MAX_RATIO + 0.001:
                _ts = getattr(self, "_last_compound_cap_log", 0)
                if time.time() - _ts > 3600:  # at most once per hour
                    log.info(f"Compound ratio at cap ({COMPOUND_MAX_RATIO:.0%}). Raise COMPOUND_MAX_RATIO for larger portfolios.")
                    self._last_compound_cap_log = time.time()

        # Apply effective copy ratio
        copy_size = original_size * effective_ratio

        # Apply whale weighting
        if WHALE_WEIGHTING_ENABLED:
            weight = trade.get("_copy_weight", 1.0)
            copy_size *= weight

        # Apply copy-size boost by leader win rate (+X% when WR >= threshold)
        if COPY_SIZE_WR_BOOST_ENABLED and COPY_SIZE_WR_BOOST_MULT > 1.0:
            wr = float(trade.get("_win_rate") or 0)
            if wr >= COPY_SIZE_WR_BOOST_THRESHOLD:
                copy_size *= COPY_SIZE_WR_BOOST_MULT
                log.info(f"Copy WR boost: leader WR {wr:.0%} >= {COPY_SIZE_WR_BOOST_THRESHOLD:.0%} → ×{COPY_SIZE_WR_BOOST_MULT}")

        # Apply ensemble voting (boost when multiple traders have same position, reduce when only 1)
        if ENSEMBLE_VOTING_ENABLED:
            condition_id = trade.get("conditionId") or trade.get("condition_id") or ""
            outcome = trade.get("outcome", "Yes")
            key = f"{condition_id}_{outcome}" if condition_id else ""
            count = self._ensemble_cache.get(key, 1) if key else 1
            if count >= ENSEMBLE_BOOST_MIN:
                mult = min(ENSEMBLE_BOOST_MULT, ENSEMBLE_BOOST_CAP_MULT)
                copy_size *= mult
                log.info(f"Ensemble: {count} traders agree → boost {mult}x")
            elif count == 1:
                copy_size *= ENSEMBLE_REDUCE_SINGLE
                log.info(f"Ensemble: only 1 trader → reduce {ENSEMBLE_REDUCE_SINGLE}x")

        # Shrink size for sub-threshold $/share (still within MIN_PRICE..MAX); 0 = disabled
        if LOW_PRICE_COPY_MULT > 0 and LOW_PRICE_THRESHOLD > 0:
            try:
                band_lp = _price_for_min_max_band(trade)
            except Exception:
                band_lp = 0.0
            if band_lp <= 0:
                try:
                    band_lp = float(trade.get("price") or 0)
                except (TypeError, ValueError):
                    band_lp = 0.0
            if 0 < band_lp < LOW_PRICE_THRESHOLD:
                copy_size *= LOW_PRICE_COPY_MULT
                log.debug(
                    "Low-price copy mult: $/share %s < %s → ×%s",
                    _fmt_price_for_log(band_lp),
                    _fmt_price_for_log(LOW_PRICE_THRESHOLD),
                    LOW_PRICE_COPY_MULT,
                )

        # Cap by max USDC (strict: round down so cost never exceeds cap)
        effective_max_usdc = MAX_POSITION_USDC
        if MAX_POSITION_USDC_CAP > 0:
            effective_max_usdc = min(effective_max_usdc, MAX_POSITION_USDC_CAP)
        # Scale max with portfolio when enabled (BOT_REVIEW §3.1) — more balance → larger per-trade size
        if position_scale_active and PORTFOLIO_SCALE_BASE > 0:
            try:
                if TEST_MODE:
                    port_val = self.paper.get_portfolio_value(self.data_api)
                else:
                    port_val = self.live_trader.get_balance()
                if port_val > 0:
                    raw_growth = port_val / PORTFOLIO_SCALE_BASE
                    growth = min(raw_growth, SCALE_MAX_POSITION_GROWTH_CAP)
                    scaled_max = effective_max_usdc * growth
                    effective_max_usdc = max(MIN_TRADE_USDC, scaled_max)
                    # Log when growth cap limits scaling
                    if raw_growth >= SCALE_MAX_POSITION_GROWTH_CAP - 0.01:
                        _ts = getattr(self, "_last_position_cap_log", 0)
                        if time.time() - _ts > 3600:
                            log.info(f"Max position scaling at cap ({SCALE_MAX_POSITION_GROWTH_CAP}x). "
                                     f"Raise SCALE_MAX_POSITION_GROWTH_CAP for larger portfolios.")
                            self._last_position_cap_log = time.time()
            except Exception:
                pass
        # Startup warmup: use lower max for first N seconds to avoid big trades on first activity poll
        if STARTUP_WARMUP_SECONDS > 0 and MAX_POSITION_USDC_STARTUP > 0:
            elapsed = time.time() - getattr(self, "_bot_start_time", 0)
            if elapsed < STARTUP_WARMUP_SECONDS:
                effective_max_usdc = min(effective_max_usdc, MAX_POSITION_USDC_STARTUP)
                log.debug(f"Startup warmup: max ${effective_max_usdc} for {STARTUP_WARMUP_SECONDS - int(elapsed)}s left")
        # Cap single trade at X% of portfolio — prevents 99%-of-portfolio trades
        if MAX_TRADE_PCT_OF_PORTFOLIO > 0:
            try:
                port_val = self.paper.get_portfolio_value(self.data_api) if TEST_MODE else self.live_trader.get_balance()
                if port_val > 0:
                    pct_cap = port_val * MAX_TRADE_PCT_OF_PORTFOLIO
                    if effective_max_usdc > pct_cap:
                        effective_max_usdc = max(MIN_TRADE_USDC, pct_cap)
            except Exception:
                pass
        # Sports-specific cap: lower max for SPORTS category (Polymarket 3s delay risk)
        if MAX_POSITION_USDC_SPORTS > 0:
            condition_id = (trade.get("conditionId") or trade.get("condition_id") or "").strip()
            if condition_id:
                try:
                    market = self.data_api.get_market_info(condition_id)
                    cat = (market.get("category") or "").upper()
                    tags = [t.get("label", "").upper() for t in market.get("tags", [])]
                    if cat == "SPORTS" or "SPORTS" in tags:
                        effective_max_usdc = min(effective_max_usdc, MAX_POSITION_USDC_SPORTS)
                except Exception:
                    pass
        usdc_cost = copy_size * price
        if usdc_cost > effective_max_usdc:
            copy_size = effective_max_usdc / price
        # When scaled copy < MIN, use full leader size (capped by max) if that meets MIN — catch small trades
        if USE_FULL_SIZE_WHEN_COPY_SMALL and copy_size * price < MIN_TRADE_USDC and original_size > 0:
            full_size = min(original_size, effective_max_usdc / price)
            full_usdc = full_size * price
            if full_usdc >= MIN_TRADE_USDC:
                old_usdc = copy_size * price
                copy_size = full_size
                log.info(f"Copy small (${old_usdc:.2f}) → full size ${full_usdc:.2f} (USE_FULL_SIZE_WHEN_COPY_SMALL)")
        # Round down to 2 decimals so copy_size * price never exceeds effective_max_usdc (avoids float rounding over)
        copy_size = math.floor(max(copy_size, 0) * 100) / 100
        if copy_size > 0 and copy_size * price > effective_max_usdc:
            copy_size = math.floor(effective_max_usdc / price * 100) / 100
        return_copy = round(max(copy_size, 0), 2)
        max_daily = trade.get("_max_copy_usdc_after_daily_cap")
        if max_daily is not None and price > 0:
            max_sh = math.floor(float(max_daily) / price * 100) / 100
            if max_sh < return_copy:
                return_copy = max_sh
        return return_copy

    # ---- Trade execution ----

    def _resolve_sell_position(self, condition_id: str, outcome: str) -> tuple[str, str]:
        """Resolve (condition_id, outcome) to actual position key and outcome (handles API outcome format mismatch)."""
        key = f"{condition_id}_{outcome}"
        if key in self.paper.positions:
            return key, outcome
        prefix = (condition_id or "").strip() + "_"
        for pos_key in self.paper.positions:
            if pos_key.startswith(prefix):
                pos = self.paper.positions[pos_key]
                return pos_key, pos.get("outcome", outcome)
        return "", outcome

    def _pending_buy_buffer_add(self, trade: dict) -> None:
        """Merge a too-small BUY into the cross-poll pending buffer (same trader + market + outcome)."""
        cid = (trade.get("conditionId") or trade.get("condition_id") or "").strip()
        outcome = (trade.get("outcome") or "Yes").strip()
        wallet = (trade.get("_trader_wallet") or "").strip().lower()
        if not cid or not wallet:
            return
        key = (wallet, cid, outcome)
        if key not in self._pending_buy_agg:
            self._pending_buy_agg[key] = {"first_ts": time.time(), "trade": dict(trade)}
        else:
            self._pending_buy_agg[key]["trade"] = merge_two_buy_trades(self._pending_buy_agg[key]["trade"], trade)

    def _flush_pending_aggregate_buys(self) -> None:
        """Execute or drop buffered small BUYs when risk passes or pending window expires."""
        if AGGREGATE_SMALL_BUYS_PENDING_MINUTES <= 0:
            return
        now = time.time()
        max_age = AGGREGATE_SMALL_BUYS_PENDING_MINUTES * 60.0
        for key in list(self._pending_buy_agg.keys()):
            buf = self._pending_buy_agg[key]
            merged = buf["trade"]
            age = now - buf["first_ts"]
            passes, reason = self.passes_risk_checks(merged)
            if passes:
                u = float(merged.get("usdcSize") or merged.get("_batch_leader_usdc") or 0)
                log.info(
                    "Pending BUY aggregate ready — executing merged leader $%.2f (%d fill line(s)) | age %.0fs",
                    u,
                    int(merged.get("_batch_fill_count", 1)),
                    age,
                )
                del self._pending_buy_agg[key]
                self.execute_copy(merged)
            elif age >= max_age:
                u = float(merged.get("usdcSize") or merged.get("_batch_leader_usdc") or 0)
                log.warning(
                    "Pending BUY expired after %.0f min (still blocked: %s) — dropping merged leader $%.2f",
                    AGGREGATE_SMALL_BUYS_PENDING_MINUTES,
                    reason,
                    u,
                )
                del self._pending_buy_agg[key]

    def _attempt_buy_copy_with_pending(self, trade: dict) -> None:
        """Run BUY copy; if only failing risk due to min size, buffer for cross-poll merge when enabled."""
        if AGGREGATE_SMALL_BUYS_PENDING_MINUTES <= 0:
            self.execute_copy(trade)
            return
        passes, reason = self.passes_risk_checks(trade)
        if not passes and reason.startswith("Trade too small"):
            self._pending_buy_buffer_add(trade)
            u = float(trade.get("usdcSize") or trade.get("_batch_leader_usdc") or 0)
            log.info(
                "SKIP (risk): %s — buffering for aggregate (leader $%.2f, %s) | pending window %.0f min",
                reason,
                u,
                f"{int(trade.get('_batch_fill_count', 1))} batch line(s)" if trade.get("_batch_fill_count") else "1 line",
                AGGREGATE_SMALL_BUYS_PENDING_MINUTES,
            )
            self._record_trade_activity(trade, "skipped", f"Buffered for aggregate: {reason}")
            return
        self.execute_copy(trade)

    def execute_copy(self, trade: dict) -> None:
        side = (trade.get("side") or "BUY").upper()
        _tp = _activity_row_price(trade)
        if _tp > 0:
            trade["price"] = _tp
        try:
            price = float(trade.get("price") or 0)
        except (TypeError, ValueError):
            price = 0.0
        condition_id = trade.get("conditionId") or trade.get("condition_id") or ""
        outcome = trade.get("outcome", "Yes")
        title = trade.get("title", "Unknown market")
        token_id = trade.get("asset", "")
        trader_name = trade.get("_trader_name", "?")
        trader_rank = trade.get("_trader_rank", "?")
        trader_wallet = (trade.get("_trader_wallet") or "").strip().lower()

        # For SELL, resolve to actual position key/outcome (activity API may use different outcome string)
        sell_pos_key = ""
        if side == "SELL" and condition_id:
            _pos_key, outcome = self._resolve_sell_position(condition_id, outcome)
            if not _pos_key:
                log.info("     skip: no position (we don't hold this market)")
                log.debug(f"SKIP: No matching position to sell (we don't hold this) | {title}")
                return
            sell_pos_key = _pos_key
            # Dedupe: skip if we already closed this market recently (duplicate/delayed activity or poll+WS)
            sell_dedupe_key = f"{condition_id}_{outcome}"
            now = time.time()
            closed_at = self._sell_closed_at.get(sell_dedupe_key, 0)
            if now - closed_at < 120:  # 2 min
                log.debug(f"SKIP: SELL for {title[:50]} already processed recently (dedupe)")
                return
            # Prune old entries
            self._sell_closed_at = {k: t for k, t in self._sell_closed_at.items() if now - t < 300}

        # Check if trader has been kicked
        if TRADER_KICK_ENABLED and trader_wallet and side == "BUY":
            perf = self.trader_performance.get(trader_wallet, {})
            if perf.get("kicked"):
                now = time.time()
                last_log = self._last_kicked_skip_log.get(trader_wallet, 0)
                if now - last_log >= 60:
                    log.info(f"SKIP (kicked): #{trader_rank} {trader_name} was removed for bad performance")
                    self._last_kicked_skip_log[trader_wallet] = now
                else:
                    log.debug(f"SKIP (kicked): #{trader_rank} {trader_name} (throttled)")
                self._record_trade_activity(trade, "skipped", "Trader kicked")
                return

        # Risk checks
        passes, reason = self.passes_risk_checks(trade)
        if not passes:
            # Liquidity/activity skips → WARNING (pool too small = likely stuck)
            is_liquidity_skip = reason.startswith("Market activity too low") or reason.startswith("Order book too thin") or reason.startswith("Spread too wide")
            if is_liquidity_skip:
                log.warning(f"SKIP (liquidity): {reason} | {title}")
            else:
                if reason.startswith("Trader daily cap"):
                    now = time.time()
                    dk = ("daily_cap", title)
                    last = self._last_startup_skip_risk_log.get(dk, 0)
                    if now - last < 60.0:
                        log.debug(
                            "SKIP (risk): %s | %s (suppressed duplicate within 60s)",
                            reason,
                            title,
                        )
                    else:
                        self._last_startup_skip_risk_log[dk] = now
                        if len(self._last_startup_skip_risk_log) > 300:
                            self._last_startup_skip_risk_log = {
                                k: v
                                for k, v in self._last_startup_skip_risk_log.items()
                                if now - v < 180
                            }
                        log.info(f"SKIP (risk): {reason} | {title}")
                elif (
                    reason.startswith("Startup: skip copy-SELL")
                    or reason.startswith("Market cap reached")
                    or reason.startswith("Leader copy-SELL disabled")
                ):
                    now = time.time()
                    dk = (reason, title)
                    last = self._last_startup_skip_risk_log.get(dk, 0)
                    if now - last < 3.0:
                        log.debug(
                            "SKIP (risk): %s | %s (suppressed duplicate within 3s)",
                            reason,
                            title,
                        )
                    else:
                        self._last_startup_skip_risk_log[dk] = now
                        if len(self._last_startup_skip_risk_log) > 300:
                            self._last_startup_skip_risk_log = {
                                k: v
                                for k, v in self._last_startup_skip_risk_log.items()
                                if now - v < 120
                            }
                        log.info(f"SKIP (risk): {reason} | {title}")
                else:
                    log.info(f"SKIP (risk): {reason} | {title}")
            self._record_trade_activity(trade, "skipped", reason)
            return

        copy_size = self.calculate_copy_size(trade)
        # SELL: close our entire position in one go (avoids multiple SELLs on same market from duplicate/delayed activity)
        if side == "SELL" and sell_pos_key and sell_pos_key in self.paper.positions:
            pos = self.paper.positions[sell_pos_key]
            copy_size = round(pos["size"], 2)
            if copy_size <= 0:
                log.debug(f"SKIP: position already closed (size 0) | {title}")
                return
        usdc_copy = copy_size * price
        # Defensive cap: ensure we never execute or log a trade over MAX_POSITION_USDC (float/rounding safety)
        effective_max_usdc = min(MAX_POSITION_USDC, MAX_POSITION_USDC_CAP) if MAX_POSITION_USDC_CAP > 0 else MAX_POSITION_USDC
        # Apply startup warmup cap if active
        if STARTUP_WARMUP_SECONDS > 0 and MAX_POSITION_USDC_STARTUP > 0:
            elapsed = time.time() - getattr(self, "_bot_start_time", 0)
            if elapsed < STARTUP_WARMUP_SECONDS:
                effective_max_usdc = min(effective_max_usdc, MAX_POSITION_USDC_STARTUP)
        # Sports cap: never exceed MAX_POSITION_USDC_SPORTS for sports markets (even with scaling)
        if side == "BUY" and MAX_POSITION_USDC_SPORTS > 0:
            is_sports = False
            if condition_id:
                try:
                    mkt = self.data_api.get_market_info(condition_id)
                    cat = (mkt.get("category") or "").upper()
                    tags = [t.get("label", "").upper() for t in mkt.get("tags", [])]
                    is_sports = cat == "SPORTS" or "SPORTS" in tags
                except Exception:
                    is_sports = _is_sports_by_title(title)
            else:
                is_sports = _is_sports_by_title(title)
            if is_sports:
                effective_max_usdc = min(effective_max_usdc, MAX_POSITION_USDC_SPORTS)
        if side == "BUY" and usdc_copy > effective_max_usdc + 0.01:  # small tolerance for float
            copy_size = math.floor(effective_max_usdc / price * 100) / 100
            usdc_copy = copy_size * price
            log.warning(f"Copy size capped to ${usdc_copy:.2f} (max ${effective_max_usdc}) for {title}")
        if side == "BUY" and copy_size < 1:
            log.info(f"SKIP: copy size too small ({copy_size} shares)")
            self._record_trade_activity(trade, "skipped", f"Copy size {copy_size} < 1")
            return
        if side == "BUY" and usdc_copy < MIN_TRADE_USDC:
            log.info(f"SKIP: copy too small (${usdc_copy:.2f} < ${MIN_TRADE_USDC})")
            self._record_trade_activity(trade, "skipped", f"Copy ${usdc_copy:.2f} < ${MIN_TRADE_USDC}")
            return

        weight_str = ""
        if WHALE_WEIGHTING_ENABLED:
            weight_str = f" [weight: {trade.get('_copy_weight', 1.0):.1f}x]"

        who = (trader_name or "").strip() or (f"0x…{trader_wallet[-6:]}" if (trader_wallet and len(trader_wallet) >= 6) else (trader_wallet or "?"))
        src_tag = "WS" if trade.get("from_ws") else "Poll"
        ts_local = now_local().strftime("%H:%M:%S %Z")
        is_crypto = self._is_crypto_up_down(title)
        _pl = _fmt_price_for_log(price) if price < 0.01 else f"{price:.3f}"
        if is_crypto:
            log.info(f"COPY from #{trader_rank} {who}: {side} {copy_size} "
                     f"'{title}' ({outcome}) @ {_pl}{weight_str} [{src_tag}] at {ts_local} (crypto up/down – counts toward kick)")
        else:
            log.info(f"COPY from #{trader_rank} {who}: {side} {copy_size} "
                     f"'{title}' ({outcome}) @ {_pl}{weight_str} [{src_tag}] at {ts_local}")

        self._record_trade_activity(trade, "copied", f"{side} {copy_size} @ {_pl}")

        success = False
        fill_price = None
        slippage_pct = None
        filled_size = copy_size
        from_ws = trade.get("from_ws", False)
        if TEST_MODE:
            result = self.paper.execute_trade(
                condition_id=condition_id, side=side, outcome=outcome,
                size=copy_size, price=price, title=title, token_id=token_id,
                trader_wallet=trader_wallet, trader_name=trader_name, from_ws=from_ws,
            )
            success = result["success"]
            if success:
                log.info(f"  PAPER ✓ | Balance: ${self.paper.balance:.2f}")
            else:
                log.warning(f"  PAPER failed: {result.get('reason')}")
        else:
            if not token_id:
                log.warning("  No token_id – cannot place live order")
                return
            # Skip if we recently got "orderbook does not exist" for this token (avoid repeat errors every poll)
            now_ts = time.time()
            until = self._dead_orderbook_until.get(token_id, 0)
            if until > now_ts:
                retry_min = int((until - now_ts) / 60)
                log.info("     skip: orderbook unavailable (retry in %d min) | %s", retry_min, (title or "")[:50])
                log.debug("SKIP: orderbook for token %s... recently failed (retry after %d min)", token_id[:20], retry_min)
                return
            # Prune old entries
            self._dead_orderbook_until = {k: t for k, t in self._dead_orderbook_until.items() if t > now_ts}
            result = self.live_trader.place_market_order(
                token_id, side, copy_size, price, condition_id=condition_id or None
            )
            success = result["success"]
            if not success and side == "SELL" and LIVE_SELL_RETRY_DELAY_SEC > 0:
                log.warning(f"  LIVE SELL failed, retrying in {LIVE_SELL_RETRY_DELAY_SEC}s...")
                time.sleep(LIVE_SELL_RETRY_DELAY_SEC)
                result = self.live_trader.place_market_order(
                    token_id, side, copy_size, price, condition_id=condition_id or None
                )
                success = result["success"]
            filled_size = result.get("filled_size", copy_size) if success else 0
            fill_price = result.get("fill_price") if success else None
            if success and fill_price is not None and price and price > 0:
                slippage_pct = (fill_price - price) / price if side == "BUY" else (price - fill_price) / price
            if success:
                parts = []
                if abs(filled_size - copy_size) > 0.01:
                    parts.append(f"filled {filled_size:.2f}")
                if slippage_pct is not None:
                    parts.append(f"slippage {slippage_pct:+.2%} (fill ${fill_price:.3f})")
                log.info(f"  LIVE ✓" + (f" ({' | '.join(parts)})" if parts else ""))
                # Use filled_size for paper update (handles partial fills); 0 = order resting, sync will correct
                update_size = filled_size if filled_size > 0 else 0
                paper_result = None
                if update_size > 0:
                    paper_result = self.paper.execute_trade(
                        condition_id=condition_id, side=side, outcome=outcome,
                        size=update_size, price=price, title=title, token_id=token_id,
                        trader_wallet=trader_wallet, trader_name=trader_name, from_ws=from_ws,
                    )
                if side == "SELL" and paper_result is not None:
                    result = paper_result
            else:
                reason_str = str(result.get("reason") or "")
                if "orderbook" in reason_str.lower() and "does not exist" in reason_str.lower():
                    self._dead_orderbook_until[token_id] = time.time() + 1800  # skip this token for 30 min
                    log.info("  LIVE failed: orderbook does not exist — skipping this market for 30 min")
                else:
                    log.warning(f"  LIVE failed: {reason_str[:120]}")

        # Update ensemble cache when we open/close a position (keeps consensus count accurate mid-cycle)
        if success and ENSEMBLE_VOTING_ENABLED and condition_id and outcome:
            key = f"{condition_id}_{outcome}"
            if side == "BUY":
                self._ensemble_cache[key] = self._ensemble_cache.get(key, 0) + 1
                log.debug(f"Ensemble cache +1: {key} = {self._ensemble_cache[key]}")
            elif side == "SELL":
                current = self._ensemble_cache.get(key, 0)
                if current > 0:
                    self._ensemble_cache[key] = current - 1
                    log.debug(f"Ensemble cache -1: {key} = {self._ensemble_cache[key]}")

        # Track trader performance on SELL (position closed). Copy-SELL = true outcome for kick attribution.
        if success and side == "SELL" and result:
            trade_record = result.get("trade", {})
            closed_wallet = trade_record.get("closed_trader_wallet", trader_wallet)
            trade_pnl = trade_record.get("pnl", 0)
            if closed_wallet:
                self._track_trader_performance(closed_wallet, trade_pnl, exit_type="copy")
            # Dedupe: mark this market as just closed so duplicate SELLs within 2 min are skipped
            if condition_id and outcome:
                self._sell_closed_at[f"{condition_id}_{outcome}"] = time.time()

        # Record cooldown
        if success and side == "BUY":
            self.cooldown.record_trade(condition_id, copy_size * price)
            if condition_id and trader_wallet and LEADER_BUY_COOLDOWN_SAME_MARKET_SEC > 0:
                self._leader_market_last_buy_ts[f"{trader_wallet.lower()}|{condition_id.strip()}"] = time.time()
                if len(self._leader_market_last_buy_ts) > 2000:
                    cutoff = time.time() - max(LEADER_BUY_COOLDOWN_SAME_MARKET_SEC * 4, 3600)
                    self._leader_market_last_buy_ts = {
                        k: t for k, t in self._leader_market_last_buy_ts.items() if t > cutoff
                    }

        # Record per-trader daily USDC (for cap)
        if success and trader_wallet and MAX_USDC_PER_TRADER_PER_DAY > 0:
            _record_trader_daily_usdc(trader_wallet, round(copy_size * price, 2))

        # Notify (include hold duration on SELL)
        duration_str = None
        if success and result and isinstance(result, dict) and side == "SELL":
            tr = result.get("trade") or {}
            duration_str = tr.get("duration")
            if duration_str:
                log.info(f"  Position closed after {duration_str} (PnL: ${tr.get('pnl', 0):+.2f})")
        self.notifier.trade_alert(
            side=side, title=title, outcome=outcome, size=copy_size,
            price=price, trader=trader_name, rank=str(trader_rank),
            mode="PAPER" if TEST_MODE else "LIVE", success=success,
            duration=duration_str,
        )

        # Log trade
        trade_log = load_json(TRADES_LOG_FILE, [])
        # Calculate PnL for display (only meaningful for SELLs)
        trade_pnl = 0.0
        trade_cost = round(copy_size * price, 2)
        if success and result and isinstance(result, dict):
            trade_record = result.get("trade", {})
            trade_pnl = trade_record.get("pnl", 0)
        # Never log a BUY cost above cap (float rounding can give 75.01; keep log within parameters)
        if side == "BUY":
            trade_cost = min(trade_cost, round(effective_max_usdc, 2))

        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "mode": "PAPER" if TEST_MODE else "LIVE",
            "trader": trader_name,
            "trader_wallet": trader_wallet,
            "trader_rank": trader_rank,
            "side": side,
            "outcome": outcome,
            "condition_id": condition_id,
            "from_ws": trade.get("from_ws", False),
            "title": title,
            "is_crypto_up_down": self._is_crypto_up_down(title),
            "original_size": trade.get("size", 0),
            "copy_size": copy_size,
            "price": price,
            "cost": trade_cost,
            "pnl": round(trade_pnl, 2),
            "copy_weight": trade.get("_copy_weight", 1.0),
            "success": success,
        }
        if fill_price is not None:
            entry["fill_price"] = round(fill_price, 4)
        if slippage_pct is not None:
            entry["slippage_pct"] = round(slippage_pct, 4)
        if fill_price is not None and filled_size and filled_size > 0:
            entry["actual_cost"] = round(filled_size * fill_price, 2)
        if success and result and isinstance(result, dict) and side == "SELL":
            tr = result.get("trade") or {}
            if tr.get("duration"):
                entry["duration"] = tr["duration"]
            if tr.get("duration_seconds") is not None:
                entry["duration_seconds"] = tr["duration_seconds"]
            entry["exit_type"] = "copy"
            if tr.get("closed_trader_wallet"):
                entry["closed_trader_wallet"] = tr["closed_trader_wallet"]
        trade_log.append(entry)
        save_json(TRADES_LOG_FILE, _prune_trades_log(trade_log))
        # Write daily PnL and running total to earnings log so dashboard PnL log shows it
        if success and side == "SELL":
            _append_pnl_log(self.paper.daily_pnl, self.paper.total_realized_pnl)

    def _record_trade_activity(self, act: dict, status: str, reason: str = ""):
        """Record trade activity for dashboard when LOG_ALL_TRADE_ACTIVITY is on."""
        if not LOG_ALL_TRADE_ACTIVITY or not act:
            return
        h = self._trade_hash(act)
        r = (reason or "").strip()
        dedupe_key = f"{h}|{status}|{r[:160]}"
        if dedupe_key in self._trade_activity_log_dedupe_keys:
            return
        try:
            sz = float(act.get("size") or 0)
            usd = float(act.get("usdcSize") or 0)
        except (TypeError, ValueError):
            sz, usd = 0.0, 0.0
        fill_implied = (usd / sz) if sz > 0 and usd > 0 else None
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "side": act.get("side", "BUY"),
            "status": status,
            "reason": r,
            "title": (act.get("title") or "")[:60],
            "outcome": act.get("outcome", "Yes"),
            "price": act.get("price"),
            "size": round(sz, 6) if sz else None,
            "usdcSize": round(usd, 6) if usd else None,
            "fill_implied": round(fill_implied, 6) if fill_implied is not None else None,
            "trader": act.get("_trader_name") or act.get("trader", ""),
            "trader_wallet": act.get("_trader_wallet") or act.get("trader_wallet", ""),
        }
        self._trade_activity.append(entry)
        self._trade_activity = self._trade_activity[-TRADE_ACTIVITY_MAX:]
        try:
            save_json(TRADE_ACTIVITY_FILE, self._trade_activity)
        except Exception:
            pass
        self._trade_activity_log_dedupe_keys.add(dedupe_key)
        if len(self._trade_activity_log_dedupe_keys) > 8000:
            self._trade_activity_log_dedupe_keys = set(list(self._trade_activity_log_dedupe_keys)[-6000:])
        # Fly / stdout: trade_activity.json alone is invisible in `fly logs`; optional one-line mirror (SKIP/COPY match trades.log filter)
        if LOG_LEADER_ACTIVITY_TO_BOT_LOG:
            n = getattr(self, "_leader_activity_bot_lines", 0)
            if n < LOG_LEADER_ACTIVITY_LINES_PER_POLL:
                self._leader_activity_bot_lines = n + 1
                tr = (act.get("_trader_name") or act.get("_trader_wallet") or "?")[:32]
                side = (act.get("side") or "?").upper()
                title = (act.get("title") or "")[:36]
                tag = "SKIP" if status == "skipped" else "COPY"
                rshow = r
                if len(rshow) > 72:
                    rshow = rshow[:69] + "..."
                sfx = _leader_fill_log_suffix(act)
                log.info("%s leader %s | %s | %s%s | %s", tag, tr, side, rshow, sfx, title)

    def _track_trader_performance(self, wallet: str, pnl: float, exit_type: str = None):
        """Track per-trader wins/losses and kick if too many consecutive losses or drawdown exceeds threshold.
        When TRADER_KICK_COUNT_RESOLUTION_ONLY=true, only count resolution/copy/take_profit (not stop-loss, trailing, near-resolution)
        so we don't ban traders for bot risk-management exits."""
        if not TRADER_KICK_ENABLED or not wallet:
            return
        wallet = wallet.strip().lower()
        if TRADER_KICK_COUNT_RESOLUTION_ONLY and exit_type not in (None, "copy", "resolution", "take_profit", "manual"):
            return  # Don't attribute bot exits (stop_loss, trailing_stop, near_resolution, low_liquidity, stale) to trader

        if wallet not in self.trader_performance:
            self.trader_performance[wallet] = {
                "wins": 0, "losses": 0, "streak": 0, "pnl": 0.0, "kicked": False
            }
        perf = self.trader_performance[wallet]
        perf["pnl"] = perf.get("pnl", 0) + pnl

        if pnl > 0:
            perf["wins"] += 1
            # Only reset losing streak on a meaningful win (>= half of MIN_TRADE_USDC)
            # Prevents tiny $0.01 near-resolution wins from resetting a bad streak
            if pnl >= max(1.0, MIN_TRADE_USDC / 2):
                perf["streak"] = 0
            # Still count it as a win either way
        elif pnl < 0:
            perf["losses"] += 1
            perf["streak"] += 1

        total = perf["wins"] + perf["losses"]
        if perf.get("kicked"):
            return

        # Kick on drawdown threshold (catches severe losses fast)
        if TRADER_KICK_DRAWDOWN_USD > 0 and perf.get("pnl", 0) <= -TRADER_KICK_DRAWDOWN_USD:
            perf["kicked"] = True
            reason = f"Drawdown ${perf['pnl']:.1f} <= -${TRADER_KICK_DRAWDOWN_USD:.0f} | Record: {perf['wins']}W/{perf['losses']}L"
            self._kick_trader(wallet, reason)
            return

        # Kick on fast streak (e.g. 6 losses in a row) even before MIN_TRADES
        if TRADER_KICK_FAST_STREAK > 0 and perf["streak"] >= TRADER_KICK_FAST_STREAK:
            perf["kicked"] = True
            reason = f"{perf['streak']} consecutive losses (fast kick) | Record: {perf['wins']}W/{perf['losses']}L"
            self._kick_trader(wallet, reason)
            return

        # Kick on normal streak (after MIN_TRADES)
        if (total >= TRADER_KICK_MIN_TRADES and
                perf["streak"] >= TRADER_KICK_LOSING_STREAK):
            perf["kicked"] = True
            reason = f"{perf['streak']} consecutive losses | Record: {perf['wins']}W/{perf['losses']}L"
            self._kick_trader(wallet, reason)

    def _record_blocked_keyword_block(self, wallet: str):
        """Count blocked-keyword skips in a 1h window; kick when threshold reached (mirrors crypto up/down)."""
        if not wallet or not TRADER_KICK_ENABLED or not KICK_BLOCKED_KEYWORD_ENABLED:
            return
        wallet = wallet.strip().lower()
        if self.trader_performance.get(wallet, {}).get("kicked"):
            return
        now = time.time()
        times = self._blocked_keyword_times.setdefault(wallet, [])
        times.append(now)
        self._blocked_keyword_times[wallet] = [t for t in times if t > now - 3600]
        self._maybe_kick_after_blocked_keyword(wallet)

    def _maybe_kick_after_blocked_keyword(self, wallet: str):
        """Kick if leader hits BLOCKED_MARKET_KEYWORDS too often in the last hour."""
        if not wallet or not TRADER_KICK_ENABLED or not KICK_BLOCKED_KEYWORD_ENABLED:
            return
        wallet = wallet.strip().lower()
        if self.trader_performance.get(wallet, {}).get("kicked"):
            return
        if KICK_BLOCKED_KEYWORD_MIN <= 0:
            return
        now = time.time()
        cutoff = now - 3600
        times = self._blocked_keyword_times.get(wallet, [])
        recent = [t for t in times if t > cutoff]
        if len(recent) >= KICK_BLOCKED_KEYWORD_MIN:
            perf = self.trader_performance.setdefault(
                wallet, {"wins": 0, "losses": 0, "streak": 0, "kicked": False}
            )
            if not perf.get("kicked"):
                perf["kicked"] = True
                self._blocked_keyword_times.pop(wallet, None)
                self._kick_trader(
                    wallet,
                    f"Too many blocked-keyword markets ({len(recent)} in last hour, min {KICK_BLOCKED_KEYWORD_MIN})",
                )

    def _maybe_kick_after_crypto_block(self, wallet: str):
        """If we've blocked many crypto trades from this trader recently, kick them now (don't wait for leaderboard refresh)."""
        if not wallet or not KICK_CRYPTO_HEAVY_ENABLED:
            return
        wallet = wallet.strip().lower()
        if self.trader_performance.get(wallet, {}).get("kicked"):
            return
        now = time.time()
        cutoff = now - 3600
        times = self._crypto_block_times.get(wallet, [])
        recent = [t for t in times if t > cutoff]
        if len(recent) >= KICK_CRYPTO_QUICK_MIN:
            perf = self.trader_performance.setdefault(wallet, {"wins": 0, "losses": 0, "streak": 0, "kicked": False})
            if not perf.get("kicked"):
                perf["kicked"] = True
                self._crypto_block_times.pop(wallet, None)
                self._kick_trader(wallet, f"Too many crypto up/down blocks ({len(recent)} in last hour)")

    def _on_circuit_breaker_pause(self, wallets: list[str]):
        """Called when circuit breaker soft-pauses. Kick bad traders and replace with new ones."""
        if not wallets:
            return
        for w in wallets:
            if w and not self.trader_performance.get(w, {}).get("kicked"):
                self._kick_trader(w, "Circuit breaker: contributed to losing streak")
        for _ in wallets:
            self._replace_kicked_trader()

    def _kick_trader(self, wallet: str, reason: str, trader_name: str = None):
        """Remove trader from list, notify, and try to find a replacement. Keeps their existing trades (we don't close positions).
        Replacement prefers same slot/source (e.g. DAY_MULTI) to avoid slot drift toward Day traders.
        When BAN_KICKED_TRADERS_ENABLED, adds wallet to banned list — except for stale kicks (they can be re-selected when active)."""
        if not wallet:
            return
        wallet = wallet.strip().lower()
        name = trader_name or wallet[:10]
        kicked_source = None
        for t in list(self.top_traders):
            if (t.get("proxyWallet") or "").strip().lower() == wallet:
                name = t.get("userName") or t.get("pseudonym") or wallet[:10]
                kicked_source = t.get("_source") or None
                break
        self.top_traders = [t for t in self.top_traders if (t.get("proxyWallet") or "").strip().lower() != wallet]
        self._crypto_block_times.pop(wallet, None)
        self._blocked_keyword_times.pop(wallet, None)
        _add_banned_trader(wallet, reason, name)
        log.warning(f"🚫 KICKED TRADER: {name} | {reason}")
        self.notifier.send(
            f"🚫 <b>Trader Kicked</b>\n{name}\n{reason}\nNow tracking {len(self.top_traders)} traders",
            "warning")
        self._replace_kicked_trader(preferred_source=kicked_source)

    def _is_crypto_up_down(self, title: str) -> bool:
        """True if market title looks like crypto up/down (same logic as BLOCK_CRYPTO_UP_DOWN)."""
        if not title or not CRYPTO_UP_DOWN_KEYWORDS:
            return False
        t = (title or "").lower()
        if "up or down" not in t:
            return False
        return any(kw in t for kw in CRYPTO_UP_DOWN_KEYWORDS)

    def _check_and_kick_crypto_stale_traders(self):
        """Kick traders who are mostly crypto up/down or stale (few trades in last N hours). Runs after leaderboard refresh.
        Fetches activities in parallel for speed."""
        if not self.top_traders:
            return
        lookback = max(KICK_CRYPTO_HEAVY_LOOKBACK, 20)
        stale_hours = max(1, KICK_STALE_TRADER_HOURS)
        cutoff_stale = datetime.now(timezone.utc) - timedelta(hours=stale_hours)
        market_cache = {}

        # Build list of traders to check
        to_check = []
        for trader in list(self.top_traders):
            wallet = (trader.get("proxyWallet") or "").strip().lower()
            if not wallet:
                continue
            if self.trader_performance.get(wallet, {}).get("kicked"):
                continue
            name = trader.get("userName") or trader.get("pseudonym") or wallet[:10]
            to_check.append((wallet, name))

        # Fetch activities in parallel (faster than sequential)
        def _fetch_one(item):
            w, _ = item
            try:
                return (w, self.data_api.get_user_activity(wallet=w, limit=lookback, trade_type="TRADE"))
            except Exception as e:
                log.debug(f"Activity fetch for {w[:10]}... failed: {e}")
                return (w, None)

        activity_map = {}
        if to_check:
            workers = min(8, len(to_check))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for w, acts in ex.map(_fetch_one, to_check):
                    activity_map[w] = acts

        for wallet, name in to_check:
            activities = activity_map.get(wallet)
            if activities is None:
                continue  # Fetch failed — skip (don't kick on API error)
            if not activities:
                if KICK_STALE_TRADER_ENABLED and KICK_STALE_MIN_TRADES > 0:
                    perf = self.trader_performance.setdefault(wallet, {"wins": 0, "losses": 0, "streak": 0, "kicked": False})
                    if not perf.get("kicked"):
                        perf["kicked"] = True
                        self._kick_trader(wallet, f"Stale: no trades in last {stale_hours}h", name)
                continue

            # Count trades in last N hours (stale check)
            in_window = 0
            for act in activities:
                trade_time = self._activity_timestamp(act)
                if trade_time is not None and trade_time >= cutoff_stale:
                    in_window += 1
            if KICK_STALE_TRADER_ENABLED and in_window < KICK_STALE_MIN_TRADES:
                perf = self.trader_performance.setdefault(wallet, {"wins": 0, "losses": 0, "streak": 0, "kicked": False})
                if not perf.get("kicked"):
                    perf["kicked"] = True
                    self._kick_trader(wallet, f"Stale: only {in_window} trade(s) in last {stale_hours}h (min {KICK_STALE_MIN_TRADES})", name)
                continue

            # Crypto-heavy check (only if not already kicked)
            if not KICK_CRYPTO_HEAVY_ENABLED or (KICK_CRYPTO_HEAVY_PCT <= 0 and KICK_CRYPTO_QUICK_PCT <= 0):
                continue
            perf = self.trader_performance.get(wallet, {})
            if perf.get("kicked"):
                continue
            crypto_count = 0
            total_checked = 0
            for act in activities[:lookback]:
                cid = (act.get("conditionId") or act.get("condition_id") or "").strip()
                if not cid:
                    continue
                if cid in market_cache:
                    is_crypto = market_cache[cid]
                else:
                    try:
                        market = self.data_api.get_market_info(cid)
                        title = market.get("question") or market.get("groupItemTitle") or ""
                        is_crypto = self._is_crypto_up_down(title)
                        market_cache[cid] = is_crypto
                    except Exception:
                        market_cache[cid] = False
                        is_crypto = False
                total_checked += 1
                if is_crypto:
                    crypto_count += 1
                # No extra sleep: cache hits skip API; misses are throttled by API_MIN_DELAY_SEC
            # Include our crypto blocks (trades we blocked) so traders we keep blocking get kicked even if API title differs
            now = time.time()
            block_cutoff = now - 3600
            block_times = self._crypto_block_times.get(wallet, [])
            blocks_recent = len([t for t in block_times if t > block_cutoff])
            total_crypto = crypto_count + blocks_recent
            total_checked = total_checked + blocks_recent
            if total_checked == 0:
                continue
            pct = total_crypto / total_checked
            # Quick kick: if that's all they do (small sample, most is crypto), kick sooner
            if total_checked >= KICK_CRYPTO_QUICK_MIN and pct >= KICK_CRYPTO_QUICK_PCT:
                do_kick = True
                reason = f"Mostly crypto up/down: {total_crypto}/{total_checked} recent ({100*pct:.0f}%)" + (
                    f" ({blocks_recent} blocks)" if blocks_recent else ""
                )
            elif pct >= KICK_CRYPTO_HEAVY_PCT:
                do_kick = True
                reason = f"Too much crypto up/down: {total_crypto}/{total_checked} recent trades ({100*pct:.0f}%)" + (
                    f" ({blocks_recent} blocks)" if blocks_recent else ""
                )
            else:
                do_kick = False
            if do_kick:
                perf = self.trader_performance.setdefault(wallet, {"wins": 0, "losses": 0, "streak": 0, "kicked": False})
                if not perf.get("kicked"):
                    perf["kicked"] = True
                    self._crypto_block_times.pop(wallet, None)
                    self._kick_trader(wallet, reason, name)

    def _replace_kicked_trader(self, preferred_source: str = None):
        """Try to find a replacement trader from the leaderboard. When preferred_source is set (e.g. DAY_MULTI),
        prefer candidates from the same slot to avoid slot drift toward Day traders."""
        target = self._get_effective_num_traders()
        if len(self.top_traders) >= target:
            return

        kicked_wallets = {w for w, p in self.trader_performance.items() if p.get("kicked")}
        current_wallets = {t.get("proxyWallet", "") for t in self.top_traders}

        try:
            # Fetch fresh candidates
            if MULTI_LEADERBOARD_ENABLED:
                candidates = self._fetch_multi_leaderboard()
            else:
                candidates = self.data_api.get_leaderboard(
                    time_period=LEADERBOARD_PERIOD,
                    category=LEADERBOARD_CATEGORY,
                    limit=30,
                )

            # Filter to traders we're not already tracking, haven't kicked, not blacklisted, not banned
            def _is_blacklisted(w):
                if not TRADER_BLACKLIST or not w:
                    return False
                wl = w.strip().lower()
                addr = wl.split("-")[0].strip() if "-" in wl else wl
                return wl in TRADER_BLACKLIST or addr in TRADER_BLACKLIST
            banned = _get_banned_wallets()
            def _is_banned(w):
                if not banned or not w:
                    return False
                wl = w.strip().lower()
                addr = wl.split("-")[0].strip() if "-" in wl else wl
                return wl in banned or addr in banned
            new_candidates = [t for t in candidates
                              if t.get("proxyWallet", "") not in current_wallets
                              and t.get("proxyWallet", "") not in kicked_wallets
                              and not _is_blacklisted(t.get("proxyWallet", ""))
                              and not _is_banned(t.get("proxyWallet", ""))]

            if WIN_RATE_FILTER_ENABLED and new_candidates:
                new_candidates = self.win_rate_analyzer.filter_traders(new_candidates)
                if not new_candidates:
                    log.info("  Retry with relaxed WR/positions (FALLBACK_*)...")
                    wr_floor = max(MIN_WR_FLOOR, 0.05)
                    new_candidates = self.win_rate_analyzer.filter_traders(
                        [t for t in candidates
                         if t.get("proxyWallet", "") not in current_wallets
                         and t.get("proxyWallet", "") not in kicked_wallets
                         and not _is_blacklisted(t.get("proxyWallet", ""))
                         and not _is_banned(t.get("proxyWallet", ""))],
                        override_min_wr=max(FALLBACK_MIN_WIN_RATE, wr_floor),
                        override_min_pos=max(FALLBACK_MIN_POSITIONS, 1))

            # Prefer same slot when multi-leaderboard: e.g. kicked DAY_MULTI → replace with DAY_MULTI
            if preferred_source and MULTI_LEADERBOARD_ENABLED and new_candidates:
                same_slot = [t for t in new_candidates
                             if (t.get("_source") or "").strip().upper() == (preferred_source or "").strip().upper()]
                if same_slot:
                    new_candidates = same_slot
                    log.info(f"  Replacement from same slot ({preferred_source})")
                else:
                    log.warning(
                        f"  No replacement in same slot ({preferred_source}) — using best available "
                        "(slot mix may drift until next leaderboard refresh)"
                    )

            if new_candidates:
                replacement = new_candidates[0]
                replacement["_copy_weight"] = 1.0
                self.top_traders.append(replacement)
                name = replacement.get("userName") or "anon"
                source = replacement.get("_source", "?")
                log.info(f"  Replacement found: #{replacement.get('rank','?')} "
                         f"{name} ({source})")
                self.notifier.send(
                    f"🔄 <b>Replacement Trader</b>\n"
                    f"#{replacement.get('rank','?')} {name} ({source})\n"
                    f"Now tracking {len(self.top_traders)} traders",
                    "info")
            else:
                log.info("  No suitable replacement found — slot will remain empty until next leaderboard refresh (relax MIN_WIN_RATE / FALLBACK_* or add categories for more candidates).")
        except Exception as e:
            log.warning(f"  Failed to find replacement: {e}")

    # ---- Status report ----

    def print_status(self, send_telegram: bool = True, log_to_console: bool = True):
        s = self.paper.summary(self.data_api)
        mode = "PAPER" if TEST_MODE else "LIVE"

        if log_to_console:
            pt = s.get("portfolio_total", s["balance"])
            pv = s.get("positions_value", 0)
            ur = s.get("unrealized_pnl", 0)
            rp = s.get("total_realized_pnl", 0)
            tp = s.get("total_pnl", 0)
            lab = "  %-18s "  # fixed-width label so values align
            log.info("")
            log.info("=" * 52)
            log.info("  STATUS REPORT")
            log.info("=" * 52)
            log.info("  Portfolio")
            log.info(lab % "Total:" + f"${float(pt):,.2f}")
            if TEST_MODE:
                log.info(lab % "Cash:" + f"${float(s['balance']):,.2f}")
                log.info(lab % "Positions value:" + f"${float(pv):,.2f}")
            else:
                live_bal = self.live_trader.get_balance() if self.live_trader else 0
                log.info(lab % "Live balance:" + f"${float(live_bal):,.2f}")
                log.info(lab % "Paper tracker cash:" + f"${float(s['balance']):,.2f}")
                log.info(lab % "Positions value:" + f"${float(pv):,.2f}")
            log.info("  PnL")
            log.info(lab % "Daily:" + f"${float(s['daily_pnl']):+,.2f}")
            log.info(lab % "Realized:" + f"${float(rp):+,.2f}")
            log.info(lab % "Unrealized:" + f"${float(ur):+,.2f}")
            log.info(lab % "Total PnL:" + f"${float(tp):+,.2f}")
            log.info("  Activity")
            log.info(lab % "Open positions:" + str(s["open_positions"]))
            log.info(lab % "Total trades:" + str(s["total_trades"]))
            log.info(lab % "Tracking traders:" + str(len(self.top_traders)))
            log.info(lab % "Seen trades (hash):" + str(len(self.seen_trades)))
            # Keep daily_pnl_history updated so dashboard PnL log shows today's PnL
            _update_daily_pnl_history(float(s["daily_pnl"]), float(s.get("total_realized_pnl", 0)))
            # Write balance staleness to bot_state so dashboard can show LIVE balance warning
            if not TEST_MODE and self.live_trader and BALANCE_STALE_PAUSE_MINUTES > 0:
                try:
                    last_ok = self.live_trader.get_last_successful_balance_time()
                    state = load_json(STATE_FILE, {})
                    if last_ok is not None:
                        state["last_successful_balance_time_iso"] = datetime.fromtimestamp(last_ok, tz=timezone.utc).isoformat()
                        state["balance_stale"] = (time.time() - last_ok) > (BALANCE_STALE_PAUSE_MINUTES * 60)
                    else:
                        state["last_successful_balance_time_iso"] = None
                        state["balance_stale"] = True
                    save_json(STATE_FILE, state)
                except Exception:
                    pass
            if self.balance_paused:
                log.info(lab % "Balance:" + "PAUSED (low balance)")
            compound_active, _, _ = self._is_scaling_active()
            if compound_active and COMPOUND_STARTING_BALANCE > 0:
                growth = float(pt) / COMPOUND_STARTING_BALANCE
                effective_ratio = min(max(COPY_RATIO * growth, COMPOUND_FLOOR_RATIO), COMPOUND_MAX_RATIO)
                log.info(lab % "Compound ratio:" + f"{COPY_RATIO:.2f} → {effective_ratio:.3f} ({growth:.2f}x)")
            log.info("=" * 52)
            log.info("")

        if send_telegram:
            self.notifier.status_alert(
                balance=s["balance"],
                positions=s["open_positions"],
                daily_pnl=s["daily_pnl"],
                traders=len(self.top_traders),
                mode=mode,
                positions_value=s.get("positions_value", 0),
                portfolio_total=s.get("portfolio_total", s["balance"]),
                realized_pnl=s.get("total_realized_pnl", 0),
                unrealized_pnl=s.get("unrealized_pnl", 0),
                total_pnl=s.get("total_pnl", 0),
            )

    def _get_ws_asset_ids(self) -> list:
        """Collect token IDs for WebSocket market subscription: from open positions + recent trader activity."""
        out = []
        seen = set()
        # From our open positions (we have token_id)
        try:
            for pos in self.paper.get_positions_for_tp_sl():
                tid = pos.get("token_id", "").strip()
                if tid and tid not in seen:
                    seen.add(tid)
                    out.append(tid)
        except Exception:
            pass
        # From recent activity of tracked traders (condition_id -> market -> both token IDs)
        # Use more activity per trader so we subscribe to more markets and catch WS events
        max_markets = int(os.getenv("WS_ASSET_MAX_MARKETS", "80"))
        activity_limit = int(os.getenv("WS_ASSET_ACTIVITY_PER_TRADER", "15"))
        try:
            for t in (self.top_traders or [])[:20]:
                if len(out) >= 200:
                    break
                wallet = t.get("proxyWallet", "")
                if not wallet:
                    continue
                try:
                    acts = self.data_api.get_user_activity(wallet=wallet, limit=activity_limit, trade_type="TRADE")
                except Exception:
                    continue
                for act in acts:
                    if len(out) >= 200:
                        break
                    cid = act.get("conditionId") or act.get("condition_id") or ""
                    if not cid or cid in seen:
                        continue
                    try:
                        m = self.data_api.get_market_info(cid)
                        clob = m.get("clobTokenIds") or m.get("clob_token_ids") or []
                        for tid in clob:
                            tid = str(tid).strip()
                            if tid and tid not in seen:
                                seen.add(tid)
                                out.append(tid)
                        if cid not in seen:
                            seen.add(cid)
                        max_markets -= 1
                        if max_markets <= 0:
                            break
                    except Exception:
                        continue
                # Rely on API_MIN_DELAY_SEC + market cache; no extra per-trader sleep
        except Exception:
            pass
        return out[:200]

    # ---- Main loop ----

    def run(self):
        log.info("Starting bot...")
        # Startup clock t0 — before leaderboard/sync so no-copy window runs during init (no artificial wait before main loop).
        self._bot_start_time = time.time()
        if STARTUP_NO_COPY_MINUTES > 0 or TP_SL_STARTUP_DELAY_SECONDS > 0 or STARTUP_WARMUP_SECONDS > 0:
            log.info(
                "Startup clock t0 (no-copy LIVE BUY %d min, TP/SL delay %ds, size warmup %ds) — starts now; "
                "leaderboard/sync run next, then main loop (no idle wait)",
                STARTUP_NO_COPY_MINUTES,
                TP_SL_STARTUP_DELAY_SECONDS,
                STARTUP_WARMUP_SECONDS,
            )
        # Log server time so we can see if host clock is wrong (logs "from a few days ago")
        _now_utc = datetime.now(timezone.utc)
        _now_local = datetime.now(LOCAL_TZ)
        log.info("Server time: UTC=%s | Local=%s (log timestamps use %s)", _now_utc.strftime("%Y-%m-%d %H:%M:%S"), _now_local.strftime("%Y-%m-%d %H:%M:%S %Z"), "UTC" if _use_utc_log_time else _tz_name)

        # Check if circuit breaker already triggered from a previous run
        if self.circuit_breaker.is_triggered():
            log.error(f"🚨 Circuit breaker is active: {self.circuit_breaker.trigger_reason}")
            state = load_json(STATE_FILE, {})
            failed = state.get("circuit_breaker_failed_closes") or []
            if failed:
                log.error(f"   {len(failed)} position(s) failed to close last run – check bot_state.json circuit_breaker_failed_closes")
            log.error("Bot will NOT trade. To reset:")
            log.error("  1. Review your portfolio and losses")
            log.error("  2. Delete 'circuit_breaker_triggered' from data/bot_state.json")
            log.error("  3. Or set CIRCUIT_BREAKER_ENABLED=false in .env")
            self.notifier.send(
                f"🚨 Bot started but CIRCUIT BREAKER is active.\n"
                f"Reason: {self.circuit_breaker.trigger_reason}\n"
                f"No trades will be made until reset.", "error")
            return

        # Initial leaderboard
        self.refresh_leaderboard()
        if not self.top_traders:
            log.error("No traders found. Check API connectivity.")
            self.notifier.send("❌ Bot failed to start – no traders found on leaderboard", "error")
            return

        # One circuit breaker check before main loop (like before: check then start loop)
        if CIRCUIT_BREAKER_ENABLED and self.circuit_breaker.should_check():
            log.info("Circuit breaker initial check before main loop...")
            if self.circuit_breaker.check():
                if CIRCUIT_BREAKER_CLOSE_POSITIONS:
                    log.info("Circuit breaker (hard) triggered on startup – not starting main loop")
                    self.notifier.send("Circuit breaker triggered on startup – bot not trading", "error")
                    return
                # Soft pause: must still run main loop — it clears new_trades while is_paused() and calls try_auto_resume().
                log.info(
                    "Circuit breaker (soft) triggered on startup — pausing new BUYs for %ds; "
                    "main loop continues (TP/SL still run; auto-resume when pause expires)",
                    CIRCUIT_BREAKER_PAUSE_SECONDS,
                )
            else:
                log.info("Circuit breaker OK, starting main loop")

        # Start WebSocket if enabled — WS-first: last_trade_price triggers immediate poll; scheduled poll is fallback
        poll_int = POLL_FALLBACK_INTERVAL_SECONDS if WEBSOCKET_ENABLED else POLL_INTERVAL_SECONDS
        _ws_grace = 0 if STARTUP_IMMEDIATE_FIRST_POLL else 15
        self._last_scheduled_poll_time = time.time() - poll_int + _ws_grace
        if _ws_grace:
            log.debug("First scheduled poll: %ds grace so WS can trigger before backup poll", _ws_grace)
        if WEBSOCKET_ENABLED:
            wallets = [t.get("proxyWallet", "") for t in self.top_traders if t.get("proxyWallet")]
            self.ws_detector = WebSocketTradeDetector(
                wallets, self._on_ws_trade, get_asset_ids=self._get_ws_asset_ids
            )
            self.ws_detector.start()

        self.sports_ws_client.start()

        cycle = 0
        status_interval = max(1, 600 // POLL_INTERVAL_SECONDS)  # log status every ~10 min
        telegram_status_interval = max(1, (TELEGRAM_STATUS_INTERVAL_MINUTES * 60) // POLL_INTERVAL_SECONDS)
        last_telegram_status = 0

        while self.running:
            try:
                cycle += 1
                n_traders = len(self.top_traders)
                # With WebSocket, backup activity polls are infrequent; log every 5 cycles (~POLL_FALLBACK) so fly logs don't look stuck
                _log_main_loop = (
                    cycle == 1
                    or cycle % 10 == 0
                    or cycle % 50 == 0
                    or (WEBSOCKET_ENABLED and cycle % 5 == 0)
                )
                if _log_main_loop:
                    log.info("Main loop cycle %d (tracking %d traders) %s", cycle, n_traders, now_local().strftime("%H:%M:%S %Z"))

                # Circuit breaker: try auto-resume if soft pause expired
                if self.circuit_breaker.try_auto_resume():
                    log.info("Refreshing leaderboard after circuit breaker resume...")
                    self.refresh_leaderboard()
                    self._check_and_kick_crypto_stale_traders()

                # CIRCUIT BREAKER CHECK (before any trading) — every once in a while per check_interval (e.g. 30s)
                if self.circuit_breaker.should_check():
                    log.info("Circuit breaker check starting (fetching portfolio value)...")
                    if self.circuit_breaker.check():
                        log.info("Circuit breaker triggered")
                        if CIRCUIT_BREAKER_CLOSE_POSITIONS:
                            log.error("Circuit breaker triggered — stopping bot")
                            self.running = False
                            break
                        # Else: soft pause (positions kept, bad traders kicked). Loop continues; no new BUYs until pause expires.
                    else:
                        log.info("Circuit breaker check done (no trigger)")

                # Refresh leaderboard
                if self.should_refresh_leaderboard():
                    log.info("Refreshing leaderboard...")
                    self.refresh_leaderboard()
                    # Kick crypto-heavy or stale traders (keeps their trades; replaces slot)
                    self._check_and_kick_crypto_stale_traders()

                # Balance check (before trading / exits)
                self.check_balance()

                # TP/SL before leader activity poll — stop-loss / trailing exits run right after balance,
                # not after the full detect_new_trades() pass (which can be slow with many traders + snapshots).
                past_startup_delay = (time.time() - self._bot_start_time) >= TP_SL_STARTUP_DELAY_SECONDS
                if past_startup_delay and TP_SL_ENABLED and self.tp_sl_manager.should_check():
                    self.tp_sl_manager.check_all_positions()

                # Periodic position sync (live only) — corrects drift from partial fills
                if (not TEST_MODE and self.live_trader and POSITION_SYNC_ENABLED
                        and POSITION_SYNC_INTERVAL_MINUTES > 0):
                    elapsed = (time.time() - getattr(self, "_last_position_sync_time", 0)) / 60
                    if elapsed >= POSITION_SYNC_INTERVAL_MINUTES:
                        sync_positions_on_startup(self.data_api, self.paper, self.live_trader)
                        self._last_position_sync_time = time.time()

                # Write portfolio summary (unrealized_pnl, etc.) for dashboard when live prices unavailable
                try:
                    s = self.paper.summary(self.data_api)
                    save_json(PORTFOLIO_SUMMARY_FILE, {
                        "unrealized_pnl": s.get("unrealized_pnl"),
                        "portfolio_total": s.get("portfolio_total"),
                        "positions_value": s.get("positions_value"),
                    })
                    # Also write unrealized_pnl into paper_portfolio.json so dashboard fallback works
                    self.paper._save(
                        unrealized_pnl=s.get("unrealized_pnl"),
                        portfolio_total=s.get("portfolio_total"),
                        positions_value=s.get("positions_value"),
                    )
                except Exception:
                    pass

                # Detect and copy new trades — WS-first: when enabled, scheduled poll is fallback only (less frequent)
                poll_interval = POLL_FALLBACK_INTERVAL_SECONDS if (WEBSOCKET_ENABLED and self.ws_detector) else POLL_INTERVAL_SECONDS
                now = time.time()
                last_poll = getattr(self, "_last_scheduled_poll_time", 0)
                new_trades = []
                poll_ran = False
                if now - last_poll >= poll_interval:
                    poll_ran = True
                    self._last_scheduled_poll_time = now
                    # WS / slow backup poll: INFO so fly logs show progress; fast poll-only mode stays DEBUG to avoid spam
                    _verbose_poll = WEBSOCKET_ENABLED or poll_interval >= 30
                    if _verbose_poll:
                        log.info(
                            "Activity poll: fetching leader activity API (%d traders, ~%ds until next poll)...",
                            len(self.top_traders),
                            poll_interval,
                        )
                    new_trades = self.detect_new_trades()
                    ts_local = now_local().strftime("%H:%M:%S %Z")
                    if new_trades:
                        log.info(
                            "Activity poll: %d new trade(s) (tracking %d traders) %s",
                            len(new_trades),
                            len(self.top_traders),
                            ts_local,
                        )
                    elif _verbose_poll:
                        log.info(
                            "Activity poll: 0 new (tracking %d traders) %s",
                            len(self.top_traders),
                            ts_local,
                        )
                        self._log_activity_poll_zero_new(_verbose_poll)
                    else:
                        log.debug(
                            "Activity poll: 0 new (tracking %d traders) %s",
                            len(self.top_traders),
                            ts_local,
                        )
                    # Log detected count before any clearing so logs always show what was seen
                    if new_trades:
                        sells_detected = sum(1 for t in new_trades if (t.get("side") or "BUY").upper() == "SELL")
                        buys_detected = len(new_trades) - sells_detected
                        log.info("Detected %d new trade(s) (%d BUY, %d SELL) %s", len(new_trades), buys_detected, sells_detected, ts_local)
                # Skip new BUYs when circuit breaker is soft-paused (TP/SL still runs)
                if self.circuit_breaker.is_paused():
                    if new_trades:
                        log.info("Skipping %d new trade(s) (circuit breaker paused)", len(new_trades))
                    new_trades = []
                if new_trades:
                    # Startup: build set of positions leaders already exited in this batch (critical for LIVE)
                    exited_in_batch = set()
                    if STARTUP_SKIP_COPY_SELL_MINUTES > 0:
                        elapsed_min = (time.time() - getattr(self, "_bot_start_time", 0)) / 60
                        if elapsed_min < STARTUP_SKIP_COPY_SELL_MINUTES:
                            for t in new_trades:
                                if (t.get("side") or "BUY").upper() == "SELL":
                                    tc = (t.get("conditionId") or t.get("condition_id") or "").strip()
                                    o = (t.get("outcome") or "Yes").strip()
                                    w = (t.get("_trader_wallet") or "").strip().lower()
                                    if tc and w:
                                        exited_in_batch.add((tc, o, w))
                    # One BUY per (market, outcome, trader) per batch — either SUM fills (VWAP) or largest single row
                    buy_groups = {}
                    for _t in new_trades:
                        if (_t.get("side") or "BUY").upper() != "BUY":
                            continue
                        _cid = (_t.get("conditionId") or _t.get("condition_id") or "").strip()
                        _out = (_t.get("outcome") or "Yes").strip()
                        _w = (_t.get("_trader_wallet") or "").strip().lower()
                        if not _cid or not _w:
                            continue
                        _k = (_cid, _out, _w)
                        buy_groups.setdefault(_k, []).append(_t)
                    buy_exec_by_key = {}
                    for _k, rows in buy_groups.items():
                        if AGGREGATE_SMALL_BUYS_SAME_MARKET:
                            merged = merge_batch_buy_rows(rows)
                            if merged is not None:
                                buy_exec_by_key[_k] = merged
                        else:
                            buy_exec_by_key[_k] = max(rows, key=lambda r: _leader_row_usdc_size(r)[0])
                    seen_buy_keys = set()
                    for trade in new_trades:
                        side = (trade.get("side") or "BUY").upper()
                        cid = (trade.get("conditionId") or trade.get("condition_id") or "").strip()
                        outcome = (trade.get("outcome") or "Yes").strip()
                        wallet = (trade.get("_trader_wallet") or "").strip().lower()
                        title_short = (trade.get("title") or "")[:50]
                        who = (trade.get("_trader_name") or "").strip() or (f"0x…{wallet[-6:]}" if wallet and len(wallet) >= 6 else "?")
                        leader_size = float(trade.get("size") or 0)
                        leader_price = _activity_row_price(trade)
                        leader_usdc = leader_size * leader_price if leader_price > 0 else (float(trade.get("usdcSize") or 0))
                        if leader_size > 0 and leader_price > 0 and leader_usdc > 0:
                            _lp = _fmt_price_for_log(leader_price) if leader_price < 0.01 else f"{leader_price:.2f}"
                            log.info("  → %s '%s' from %s — leader %.0f @ %s ($%.0f)", side, title_short, who, leader_size, _lp, leader_usdc)
                        elif leader_size > 0:
                            log.info("  → %s '%s' from %s — leader %.0f shares (price n/a)", side, title_short, who, leader_size)
                        else:
                            log.info("  → %s '%s' from %s", side, title_short, who)
                        # Startup: skip BUY if leader already exited in this batch (critical for LIVE — avoid buying into closed round-trip)
                        if side == "BUY" and exited_in_batch and cid and wallet:
                            if (cid, outcome, wallet) in exited_in_batch:
                                log.info(f"SKIP (startup): leader already exited — skip BUY | {(trade.get('title') or '')[:50]}")
                                self._record_trade_activity(trade, "skipped", "Startup: leader already exited (skip BUY)")
                                continue
                        if side == "BUY" and cid and wallet:
                            key = (cid, outcome, wallet)
                            if key in seen_buy_keys:
                                log.debug(
                                    "SKIP (batch): duplicate BUY for same market/outcome — using merged row (this line $%.2f)",
                                    leader_usdc,
                                )
                                self._record_trade_activity(trade, "skipped", "Batch: duplicate BUY (merged copy)")
                                continue
                            seen_buy_keys.add(key)
                            exec_trade = buy_exec_by_key[key]
                            if AGGREGATE_SMALL_BUYS_SAME_MARKET and int(exec_trade.get("_batch_fill_count", 1)) > 1:
                                log.info(
                                    "  → batch SUM %d leader BUY(s) → one VWAP copy: leader %.2f shares @ %.4f ($%.2f)",
                                    int(exec_trade["_batch_fill_count"]),
                                    float(exec_trade.get("size") or 0),
                                    float(exec_trade.get("price") or 0),
                                    float(exec_trade.get("usdcSize") or 0),
                                )
                            self._attempt_buy_copy_with_pending(exec_trade)
                            continue
                        self.execute_copy(trade)
                    # Refresh WS subscription so new positions get last_trade_price alerts
                    if self.ws_detector:
                        self.ws_detector.update_subscription()
                    # Run TP/SL check right after processing activity so stop loss catches faster (don't wait for timer)
                    if TP_SL_CHECK_AFTER_ACTIVITY and past_startup_delay and TP_SL_ENABLED and new_trades:
                        self.tp_sl_manager.check_all_positions()

                # Flush small-BUY pending buffer AFTER this poll's executes/buffers (was before new_trades — delayed merge by one poll)
                if poll_ran and AGGREGATE_SMALL_BUYS_PENDING_MINUTES > 0:
                    self._flush_pending_aggregate_buys()

                # Periodically refresh WS subscription (positions + trader activity)
                if (
                    self.ws_detector
                    and WS_SUBSCRIPTION_REFRESH_CYCLE > 0
                    and cycle % WS_SUBSCRIPTION_REFRESH_CYCLE == 0
                ):
                    self.ws_detector.update_subscription()

                # Profit withdrawal: move % of cash to another wallet on timer (day/week/month)
                if self.profit_withdrawal_manager.should_check():
                    self.profit_withdrawal_manager.check_and_withdraw()

                # Cooldown cleanup (expire past MARKET_COOLDOWN_SECONDS so cooldown actually resets)
                self.cooldown.cleanup_old()

                # Log file cleanup
                if cycle % 500 == 0:
                    cleanup_old_logs()

                # Daily email digest (guarded: min cycles + grace after restart — see EMAIL_* digest vars)
                if self.daily_digest.should_send(
                    cycle=cycle,
                    bot_start_time=getattr(self, "_bot_start_time", 0.0) or 0.0,
                ):
                    self.daily_digest.send_digest(
                        paper=self.paper,
                        traders=self.top_traders,
                        live_trader=self.live_trader,
                        data_api=self.data_api,
                    )

                # Status report (logs only — every ~10 min)
                if cycle % status_interval == 0:
                    self.print_status(send_telegram=False)

                # Telegram portfolio update (configurable interval)
                if (TELEGRAM_ENABLED and TELEGRAM_STATUS_INTERVAL_MINUTES > 0 and
                        cycle - last_telegram_status >= telegram_status_interval):
                    self.print_status(send_telegram=True, log_to_console=False)
                    last_telegram_status = cycle

                time.sleep(POLL_INTERVAL_SECONDS)

            except KeyboardInterrupt:
                log.info("Stopped by user (Ctrl+C)")
                self.running = False
            except Exception as e:
                log.error(f"Main loop error: {e}")
                log.error(traceback.format_exc())
                write_error_file(e, f"main_loop_cycle_{cycle}")
                self.notifier.send(f"⚠️ Bot error: {e}", "error")
                self.notifier.send_error_email(e, f"main_loop_cycle_{cycle}")
                time.sleep(60)

        # Cleanup
        if self.ws_detector:
            self.ws_detector.stop()
        self.sports_ws_client.stop()
        self.notifier.send("🛑 Bot shut down", "warning")
        log.info("Bot shut down cleanly.")

    def _convert_ws_to_trade(self, ws_data: dict) -> Optional[dict]:
        """
        Convert WebSocket trade message to execute_copy format.
        Supports: type=='trade' (maker/taker), event_type=='last_trade_price'.
        Returns None if we cannot identify the trader or build a valid trade.
        """
        try:
            # type=="trade" (maker/taker) - identify trader
            maker = (ws_data.get("maker") or "").lower()
            taker = (ws_data.get("taker") or "").lower()
            tracked = {t.get("proxyWallet", "").lower() for t in self.top_traders if t.get("proxyWallet")}
            trader_wallet = maker if maker in tracked else (taker if taker in tracked else None)
            if not trader_wallet:
                return None  # Not from a tracked trader

            # Resolve trader info
            trader = next((t for t in self.top_traders
                          if (t.get("proxyWallet") or "").lower() == trader_wallet), None)
            if not trader:
                return None

            # Common fields (support both formats)
            condition_id = ws_data.get("conditionId") or ws_data.get("condition_id") or ws_data.get("market") or ""
            asset_id = ws_data.get("asset") or ws_data.get("asset_id") or ""
            side = (ws_data.get("side") or "BUY").upper()
            try:
                price = float(ws_data.get("price") or 0.5)
            except (TypeError, ValueError):
                price = 0.5
            try:
                size = float(ws_data.get("size") or 0)
            except (TypeError, ValueError):
                size = 0

            if not condition_id or not asset_id or size <= 0:
                return None

            # Fetch market info for title and outcome (map asset_id → Yes/No)
            market = self.data_api.get_market_info(condition_id)
            title = market.get("question") or market.get("groupItemTitle") or "Unknown market"
            clob_ids = market.get("clobTokenIds") or market.get("clob_token_ids") or []
            # Determine outcome from clobTokenIds — normalize both sides to stripped strings
            asset_id_str = str(asset_id).strip()
            if clob_ids:
                yes_token = str(clob_ids[0]).strip()
                no_token = str(clob_ids[1]).strip() if len(clob_ids) > 1 else ""
                if asset_id_str == yes_token:
                    outcome = "Yes"
                elif no_token and asset_id_str == no_token:
                    outcome = "No"
                else:
                    outcome = "Yes"  # fallback
            else:
                outcome = "Yes"  # fallback when no token info

            trade = {
                "conditionId": condition_id,
                "asset": asset_id,
                "side": side,
                "price": price,
                "size": size,
                "outcome": outcome,
                "title": title,
                "timestamp": ws_data.get("timestamp", ""),
                "_trader_name": trader.get("userName") or trader.get("pseudonym") or trader_wallet[:10],
                "_trader_rank": trader.get("rank", "?"),
                "_trader_wallet": (trader.get("proxyWallet") or trader_wallet),
                "_copy_weight": trader.get("_copy_weight", 1.0),
                "_win_rate": trader.get("_win_rate", 0),
                "from_ws": True,
            }
            return trade
        except Exception as e:
            log.debug(f"WS trade conversion failed: {e}")
            return None

    def _on_ws_trade(self, ws_data: dict):
        """
        WebSocket-first: convert and execute trade immediately.
        Polling remains fallback for trades WS may miss.
        """
        trade = self._convert_ws_to_trade(ws_data)
        if trade:
            h = self._trade_hash(trade)
            if h in self.seen_trades:
                return  # Already executed
            self.seen_trades.add(h)
            # Persist seen_trades
            recent = list(self.seen_trades)[-5000:]
            self.seen_trades = set(recent)
            state = load_json(STATE_FILE, {})
            state["seen_trades"] = recent
            save_json(STATE_FILE, state)
            side = (trade.get("side") or "BUY").upper()
            title = (trade.get("title") or "")[:50] or (trade.get("condition_id") or "?")
            log.info(f"WebSocket: detected {side} — {title}")
            self.execute_copy(trade)
        else:
            # WS saw activity but couldn't convert (e.g. last_trade_price has no maker/taker)
            # Trigger immediate poll — WS-first: we get there before next scheduled poll
            # Short delay so activity API has time to include the new trade
            ws_delay = float(os.getenv("WS_POLL_DELAY_SEC", "1.5"))
            if ws_delay > 0:
                time.sleep(ws_delay)
            log.debug("WebSocket: last_trade_price — triggering poll")
            try:
                new_trades = self.detect_new_trades(ws_triggered=True)
                if new_trades:
                    log.info(f"WebSocket: activity detected — poll found {len(new_trades)} trade(s)")
                    copied_buy_keys = set()
                    for t in new_trades:
                        side = (t.get("side") or "BUY").upper()
                        cid = (t.get("conditionId") or t.get("condition_id") or "").strip()
                        outcome = (t.get("outcome") or "Yes").strip()
                        wallet = (t.get("_trader_wallet") or "").strip().lower()
                        if side == "BUY" and cid and wallet:
                            key = (cid, outcome, wallet)
                            if key in copied_buy_keys:
                                continue
                            copied_buy_keys.add(key)
                        self.execute_copy(t)
            except Exception as e:
                log.debug(f"WebSocket-triggered poll error: {e}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    bot = CopyTradingBot()
    bot.run()
