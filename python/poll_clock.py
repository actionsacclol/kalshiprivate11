"""How often the 15-minute engine really looks at prices.

The setting says every 4 seconds, but a pass also spends time fetching markets
and placing orders. A backtest that checks stops exactly every 4 seconds would
react faster than the bot it is testing, so the real spacing is measured here.
"""
from __future__ import annotations

import json
import time
from collections import deque
from statistics import median
from typing import Optional

import db

_KEEP = 200
_MIN = 20
_MAX_GAP = 60.0          # longer than any real pass: a pause, or a PC asleep

_gaps: deque = deque(maxlen=_KEEP)
_last: Optional[float] = None


def _path():
    return db.db_path().parent / "poll-clock.json"


def note_tick() -> None:
    """At the start of every engine pass. No disk: this is the stop-loss timer."""
    global _last
    now = time.monotonic()
    if _last is not None and now - _last <= _MAX_GAP:
        _gaps.append(now - _last)
    _last = now


def save() -> None:
    """Keep the result for a backtest that runs with the engine off, or in
    another process. Call it off the event loop."""
    if len(_gaps) >= _MIN:
        _path().write_text(json.dumps({"medianSec": round(median(list(_gaps)), 3)}),
                           encoding="utf-8")


def _measured() -> Optional[float]:
    if len(_gaps) >= _MIN:
        return median(list(_gaps))
    try:
        v = json.loads(_path().read_text(encoding="utf-8"))["medianSec"]
        return float(v) if 0 < float(v) <= _MAX_GAP else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def exit_sec(cfg: dict) -> float:
    """How often stops and take-profits are looked at: with fast exits, on every
    price Kalshi sends, which is once a second."""
    slow = max(1.0, interval_sec(cfg))
    return 1.0 if (cfg or {}).get("crypto15m_fast_exits", True) else slow


def interval_sec(cfg: dict) -> float:
    try:
        configured = float((cfg or {}).get("crypto15m_poll_sec") or 4)
    except (TypeError, ValueError):
        configured = 4.0
    measured = _measured()
    # Never faster than the setting: the timer cannot be, so a smaller figure
    # was measured under an older, quicker setting.
    return configured if measured is None else max(configured, measured)
