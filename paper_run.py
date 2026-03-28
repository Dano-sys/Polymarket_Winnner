#!/usr/bin/env python3
"""
Paper run: run the bot in paper (simulated) mode. No real orders.
Edit the PAPER_ARGS list below to change behavior, or pass CLI args after --.
Usage:
  python3 paper_run.py              # continuous paper run (Ctrl+C to stop)
  python3 paper_run.py --once     # one cycle then exit
  python3 paper_run.py -- --verbose --paper-demo   # pass through to run_bot
"""

import os
import sys

# Ensure project root is on path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Force paper mode (no live)
os.environ["POLYMARKET_LIVE"] = "0"

# Default args for paper run (Anthropic/guides: paper first, full pipeline). Customize here.
PAPER_ARGS = [
    "run_bot.py",
    "--interval", "5",
    "--paper-balance", "1000",
    "--paper-demo",       # synthetic p so paper trades without probabilities.json (follows rules)
    "--min-depth", "50",  # lower so more pools pass in paper; increase for live
    # "--once",
    # "--verbose",
    # "--no-extra-strats",
]

if __name__ == "__main__":
    # Pass-through: args after -- go to run_bot; else any args after paper_run.py go through
    if "--" in sys.argv:
        i = sys.argv.index("--")
        passthrough = sys.argv[i + 1 :]
    else:
        passthrough = sys.argv[1:]  # e.g. paper_run.py --once -> --once

    sys.argv = ["run_bot.py"] + PAPER_ARGS[1:] + passthrough

    from run_bot import main

    main()
