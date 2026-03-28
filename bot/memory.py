#!/usr/bin/env python3
"""
Memory store: persistent per-market notes, p estimates, and pass/skip reasons.
From ANTHROPIC_AND_BOT_IDEAS: "Memory tool — store per-market notes, your p (probability)
estimates, and 'why I passed/skipped' so the next run can reuse them."
Used by the signal generator (optional p overlay) and by an optional LLM layer (read/write).
"""

import json
import os
import time
from typing import Any, Dict, Optional

DEFAULT_MEMORIES_PATH = "memories.json"


def _load(path: str) -> Dict[str, Any]:
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _save(path: str, data: Dict[str, Any]) -> None:
    if not path:
        return
    try:
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def get_memory(path: str, key: str) -> Optional[Dict[str, Any]]:
    """Get stored data for condition_id or token_id. Returns None if missing."""
    data = _load(path)
    return data.get(key)


def set_memory(path: str, key: str, value: Dict[str, Any]) -> None:
    """Write per-market entry. Merges with existing; value can include p, notes, reasons, last_seen."""
    data = _load(path)
    existing = data.get(key) or {}
    if isinstance(value, dict):
        existing.update(value)
    existing["last_updated"] = time.time()
    data[key] = existing
    _save(path, data)


def get_all_memories(path: str) -> Dict[str, Any]:
    """Return full memory map (condition_id/token_id -> { p?, notes?, reasons?, ... })."""
    return _load(path)


def get_stored_p(path: str, key: str) -> Optional[float]:
    """Convenience: get stored probability p for a market (for EV/Kelly)."""
    entry = get_memory(path, key)
    if not entry:
        return None
    p = entry.get("p")
    if p is None:
        return None
    try:
        return max(0.0, min(1.0, float(p)))
    except (TypeError, ValueError):
        return None


def record_scan_result(
    path: str,
    condition_id: str,
    token_id: str,
    pass_: bool,
    reasons: list,
    mid: Optional[float] = None,
    p: Optional[float] = None,
    notes: Optional[str] = None,
) -> None:
    """
    Record why we passed or skipped a market so next run (or LLM) can reuse.
    Keys by condition_id; also stores token_id for lookup.
    """
    for key in (condition_id, token_id):
        if not key:
            continue
        set_memory(path, key, {
            "pass": pass_,
            "reasons": reasons,
            "mid": mid,
            "condition_id": condition_id,
            "token_id": token_id,
            **({"p": p} if p is not None else {}),
            **({"notes": notes} if notes else {}),
        })


def get_p_overrides(path: str, keys: list) -> Dict[str, float]:
    """
    Return dict of key -> p for keys that have a stored p in memory.
    Use as extra_probs overlay in signal generator (e.g. from LLM or prior run).
    """
    data = _load(path)
    out = {}
    for key in keys:
        entry = data.get(key)
        if not entry:
            continue
        p = entry.get("p")
        if p is not None:
            try:
                out[key] = max(0.0, min(1.0, float(p)))
            except (TypeError, ValueError):
                pass
    return out
