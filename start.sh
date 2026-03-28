#!/usr/bin/env bash
# Single entry point: start the bot (paper or live from .env). No separate steps.
set -e
cd "$(dirname "$0")"

if [ -f .env ]; then
  set -a
  source .env
  set +a
fi

# Live if POLYMARKET_LIVE=1 and key is set; otherwise paper
if [ -n "$POLYMARKET_PRIVATE_KEY" ] && [ "$POLYMARKET_LIVE" = "1" ]; then
  exec python3 run_bot.py --live
else
  exec python3 run_bot.py
fi
