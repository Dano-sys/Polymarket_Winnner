#!/usr/bin/env python3
"""
Brier score / calibration (STRATEGY_REFERENCES: Gemchange).
Log predictions (token_id, p, outcome when resolved) and compute BS = (1/M) * sum((p_i - o_i)^2).
"""

import json
import os
from typing import List, Optional


DEFAULT_CALIBRATION_LOG = "calibration_log.jsonl"


def log_prediction(
    token_id: str,
    p: float,
    condition_id: str = "",
    title: str = "",
    log_path: str = DEFAULT_CALIBRATION_LOG,
) -> None:
    """Append a prediction (to be matched with outcome later)."""
    entry = {
        "token_id": token_id,
        "condition_id": condition_id,
        "p": round(float(p), 4),
        "title": (title or "")[:80],
    }
    with open(log_path, "a") as f:
        f.write(json.dumps(entry) + "\n")


def log_outcome(token_id: str, outcome: float, log_path: str = DEFAULT_CALIBRATION_LOG) -> None:
    """outcome: 1 = YES, 0 = NO. Match by token_id to latest prediction or append outcome-only row."""
    entry = {"token_id": token_id, "outcome": float(outcome)}
    with open(log_path, "a") as f:
        f.write(json.dumps(entry) + "\n")


def brier_score(log_path: str = DEFAULT_CALIBRATION_LOG) -> Optional[float]:
    """
    Compute Brier score from logged (p, outcome) pairs.
    Expects lines with both "p" and "outcome". Returns None if no pairs.
    """
    result = brier_score_and_count(log_path)
    return result[0] if result else None


def brier_score_and_count(log_path: str = DEFAULT_CALIBRATION_LOG) -> Optional[tuple]:
    """
    Returns (brier_score, n_pairs) or None if no pairs.
    Use n_pairs to gate Brier only when we have enough history (e.g. n >= 10).
    """
    pairs: List[tuple] = []
    if not os.path.isfile(log_path):
        return None
    with open(log_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                if "p" in row and "outcome" in row:
                    pairs.append((float(row["p"]), float(row["outcome"])))
            except Exception:
                continue
    if not pairs:
        return None
    bs = sum((p - o) ** 2 for p, o in pairs) / len(pairs)
    return (bs, len(pairs))
