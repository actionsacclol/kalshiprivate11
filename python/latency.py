"""How long this user's orders take to reach Kalshi, for honest backtests.

A replay that trades the instant a price is recorded grades somebody sitting
inside Kalshi's data centre. What matters is the time from a price changing in
the matching engine to OUR order arriving there. Both ends are stamped by that
engine, so the PC's clock error cancels instead of being guessed:

    feed lag  = our clock when a message arrived - Kalshi's stamp on sending it
    order lag = engine stamp on the order      - our clock when we sent it
    react     = feed lag + order lag

Samples come from the speed test (five 1c post-only bids, each cancelled at
once) and, for free, from every real order the app sends afterwards.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from statistics import median
from typing import Optional

import db
import kalshi_auth

logger = logging.getLogger("latency")

ROUNDS = 5
_KEEP = 50
_TYPICAL_OF = 20               # newest samples that decide the typical figure
_MIN_FEED = 20
_FEED_MAX_AGE = 600
_DATE_WIDTH = 0.4              # a guess from HTTP dates wider than this is no better
_EXPIRE_SEC = 30               # Kalshi drops the order itself if our cancel can't

_VERSION = 2                   # 1 measured reactMs against a feed up to a second late

# [our epoch second, smallest lag in it (ms), samples]: a busy book sends
# hundreds a second, and keeping each would remember only the last few seconds.
_feed: deque = deque(maxlen=_FEED_MAX_AGE)
_CLOCK_STEP_SEC = 0.1
_clock = 0.0                   # the PC's clock minus one that only counts up
_testing = False


# ───────── samples ──────────────────────────────────────────────────────────

def note_feed(ts_ms) -> None:
    """Every message Kalshi sent at once, by its own stamp. Hot path."""
    global _clock
    now = time.time()
    clock = now - time.monotonic()
    if abs(clock - _clock) > _CLOCK_STEP_SEC:
        # The PC's clock was corrected: lags measured on the old one would put
        # every stamp off by the correction until they age out.
        _feed.clear()
        _clock = clock
    try:
        lag = now * 1000.0 - float(ts_ms)
    except (TypeError, ValueError):
        return
    sec = int(now)
    if _feed and _feed[-1][0] == sec:
        last = _feed[-1]
        last[1] = min(last[1], lag)
        last[2] += 1
    else:
        _feed.append([sec, lag, 1])


def _feed_baseline() -> Optional[float]:
    """Our clock minus the engine's plus the fastest delivery (ms), or None. The
    fastest, because everything above it is waiting, not distance."""
    since = time.time() - _FEED_MAX_AGE
    seen = [e for e in _feed if e[0] >= since]
    return min(e[1] for e in seen) if sum(e[2] for e in seen) >= _MIN_FEED else None


def _engine_clock() -> tuple[str, float]:
    """(source, our epoch ms minus the engine's)."""
    lag = _feed_baseline()
    if lag is not None:
        return "feed", lag
    date = kalshi_auth.date_offset()
    if date is not None and date[1] <= _DATE_WIDTH:
        return "date", -date[0] * 1000.0
    return "coarse", (time.time() - kalshi_auth.server_now()) * 1000.0


def engine_now_ms() -> int:
    """The matching engine's time as far as this PC can know it: the stamp a
    quote would carry if it arrived right now. Without a feed it comes from the
    HTTP dates of public answers, and before those from server_now(), which is
    only good to about a second."""
    return round(time.time() * 1000.0 - _engine_clock()[1])


def clock_source() -> str:
    """What engine_now_ms() rests on: 'feed' (milliseconds), 'date' (a few
    tenths) or 'coarse' (about a second)."""
    return _engine_clock()[0]


def note_order(sent_at: float, done_at: float, res) -> Optional[dict]:
    """Time one accepted order. `sent_at`/`done_at` are time.time(). Never
    raises: it sits between Kalshi accepting a real order and us booking it."""
    try:
        return _note_order(sent_at, done_at, res)
    except Exception as e:
        logger.debug(f"latency sample failed: {e}")
        return None


def _note_order(sent_at: float, done_at: float, res) -> Optional[dict]:
    ts = res.get("ts_ms") if isinstance(res, dict) else None
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or ts <= 0:
        return None
    round_ms = (done_at - sent_at) * 1000.0
    lag = _feed_baseline()     # the same clock engine_now_ms() stamps prices with
    react = None if lag is None else float(ts) - (sent_at * 1000.0 - lag)
    # The PC's clock was corrected mid-measurement, or the feed lag is not from
    # this clock. The round trip needs neither: use it, and say so.
    if react is not None and not 0.0 < react < 5000.0:
        react = None
    sample = {"at": round(done_at, 3), "roundMs": round(round_ms, 1),
              "reactMs": None if react is None else round(react, 1), "v": _VERSION}
    try:
        samples = (_load() + [sample])[-_KEEP:]
        _path().write_text(json.dumps(samples), encoding="utf-8")
    except OSError as e:
        logger.debug(f"latency sample not saved: {e}")
    return sample


def _path():
    return db.db_path().parent / "latency.json"


def _load() -> list[dict]:
    try:
        raw = json.loads(_path().read_text(encoding="utf-8"))
        return [s if s.get("v") == _VERSION else {**s, "reactMs": None} for s in raw
                if isinstance(s, dict) and isinstance(s.get("roundMs"), (int, float))]
    except (OSError, ValueError, TypeError):
        return []


def summary() -> Optional[dict]:
    """What the UI shows and the replay uses; None until something was timed."""
    recent = _load()[-_TYPICAL_OF:]
    if not recent:
        return None
    react = [s["reactMs"] for s in recent if s.get("reactMs") is not None]
    round_ms = median(s["roundMs"] for s in recent)
    return {"delayMs": round(median(react) if react else round_ms),
            "roundMs": round(round_ms), "exact": bool(react),
            "samples": len(recent), "at": recent[-1]["at"]}


def delay_sec() -> float:
    s = summary()
    return s["delayMs"] / 1000.0 if s else 0.0


# ───────── the speed test (real orders, user's click only) ──────────────────

def pick_market(assets: list[dict]) -> Optional[dict]:
    """The live 15m market closest to 50/50, with time left: a 1c bid there has
    the whole book in front of it."""
    fit = [a for a in assets
           if a.get("hasMarket") and a.get("ticker")
           and (a.get("minsLeft") or 0) >= 3
           and 0.20 <= (a.get("yesBid") or 0) and 0 < (a.get("yesAsk") or 0) <= 0.80]
    return min(fit, key=lambda a: abs(a["yesBid"] + a["yesAsk"] - 1.0), default=None)


async def run_test(assets: list[dict], *, rounds: int = ROUNDS) -> dict:
    """Place and cancel `rounds` 1c bids. {ok, message, latency}.

    Never throws a half-finished test at the user: each order is post-only (it
    cannot take a price), one contract, cancelled straight away, and expires by
    itself at Kalshi if the cancel is lost."""
    global _testing
    import kalshi_api
    if _testing:
        return {"ok": False, "message": "A speed test is already running.", "latency": summary()}
    env = kalshi_auth.get_env()
    if env == kalshi_auth.PAPER:
        return {"ok": False, "latency": summary(),
                "message": "Paper never sends orders to Kalshi. Switch to Live to test your speed."}
    market = pick_market(assets)
    if market is None:
        return {"ok": False, "latency": summary(),
                "message": "No 15-minute market is close enough to 50/50 right now. Try again in a few minutes."}
    ticker = market["ticker"]
    _testing = True
    done = 0
    try:
        for i in range(rounds):
            if i:
                await asyncio.sleep(0.3)
            t0 = time.time()
            try:
                res = await kalshi_api.place_probe_order(
                    ticker, pin_env=env, client_order_id=f"krypt-speed-{uuid.uuid4().hex[:12]}",
                    expires_at=int(kalshi_auth.server_now()) + _EXPIRE_SEC)
            except Exception as e:
                logger.warning(f"speed test order failed: {e}")
                return _stopped(done, _why(e))
            t1 = time.time()
            filled = await _withdraw(kalshi_api, res, ticker, env)
            if filled is None:
                return _stopped(done, (
                    "Kalshi did not confirm that a 1¢ test order was cancelled. It expires by itself within "
                    f"{_EXPIRE_SEC} seconds; check your open orders on Kalshi."))
            if filled:
                return _stopped(done, "A 1¢ test order was filled. You now hold 1 contract that cost about 1¢.")
            if note_order(t0, t1, res) is None:
                return _stopped(done, "Kalshi did not send a timestamp back, so nothing could be measured.")
            done += 1
    finally:
        _testing = False
    return {"ok": True, "message": f"{done} test orders placed and cancelled.", "latency": summary()}


def _stopped(done: int, why: str) -> dict:
    return {"ok": False, "message": why + (f" {done} order(s) were timed before that." if done else ""),
            "latency": summary()}


def _why(e: Exception) -> str:
    import kalshi_api
    if kalshi_api.is_scope_changed(e):
        return "The app switched to Paper, so the test stopped."
    if isinstance(e, kalshi_api.KalshiAPIError):
        if "insufficient" in str(e).lower() or kalshi_api.is_user_not_found(e):
            return ("Kalshi refused the 1¢ order because there is no cash where the 15-minute crypto "
                    "markets trade. Use Move funds, then try again.")
        return "Kalshi refused the test order. Nothing was bought."
    # No answer: it may or may not have landed. It is 1c and it expires.
    return (f"Kalshi did not answer. If a 1¢ order did land, it expires by itself within "
            f"{_EXPIRE_SEC} seconds.")


async def _withdraw(kalshi_api, res, ticker: str, env: str) -> Optional[bool]:
    """Cancel one test order. False = gone unfilled, True = it filled, None = unknown."""
    oid = res.get("order_id") if isinstance(res, dict) else None
    if not oid:
        return None
    for attempt in range(3):
        try:
            out = await kalshi_api.cancel_order(oid, ticker=ticker, pin_env=env)
            return float(out.get("reduced_by")) < 1.0
        except Exception as e:
            logger.warning(f"speed test cancel failed ({attempt + 1}/3): {e}")
            await asyncio.sleep(0.3 * (attempt + 1))
    return None
