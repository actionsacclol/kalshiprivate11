"""Kalshi's own public record of the number its crypto markets settle on.

A 15-minute crypto market settles on the average of the CF Benchmarks index
over the 60 seconds before its close. The live index itself comes over the
signed socket (cf_ws), which Paper dials only with "Live Kalshi data in Paper"
switched on (then nothing here is read: the index itself is the price), so without it the coin price
was Coinbase's: one venue of several, off the index by a steady 2 to 5 basis
points on some coins (BNB, XRP), which near the strike is worth tens of cents
of model probability.

Kalshi also publishes, with no key, the series its own charts are drawn from
(`GET /live_data/events/{event_ticker}`, in its API reference with no security
requirement): one value a second for the last hour, each the average of the
index over the 60 seconds before it. The value one second before a close IS
the settled value (28 of 28 closes, 7 coins, 2026-12-25). This module reads
that series, sparingly, and gives two things:

  * the gap: how far the coin price the app uses (the Coinbase feed, averaged
    the same way) stood from the index over the last minutes, in basis
    points. The snapshot moves its price by that gap when the gap is clear
    (see `shift`), and shows it either way;
  * inside the final minute, the part of the settlement average that is
    already fixed (`settle_partial`);
  * how sure the price is (`basis_sd_bp`). Moved or not, Coinbase's price is
    not the index: it wanders around it by half a basis point to two. The
    model took it for the index exactly, and 0.7 bp over a strike with 11 s
    left it said "100% Up" on a market that settled Down (BNB, live check,
    2026-12-25). It now allows for the wander that was measured.

It is 160 KB an answer, not compressed, and no parameter shortens it. So it is
never polled: one read per coin and quarter-hour, shortly before the entry
window, and one more in the final minute for a coin whose result is still
open. Only while somebody uses the prices (`touch`: the 15m page, the
15m engine, a running script, an agent): the recorder takes a snapshot every
few seconds in every running app, and reading for it alone would be 100 MB a
day for a user who never opens the 15m page. The reads have an allowance over
24 hours, with the final-minute reads' share kept apart: out of one pot they
used up the gap reads' part, and for some hours a day every coin went back to
Coinbase's price with the switch still on. A read runs in its own task and
the snapshot never waits for one.

Nothing here can place an order, and no caller names a host: the event ticker
comes from Kalshi's own market list.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from statistics import median
from typing import Optional

logger = logging.getLogger("kalshi_index")

MAX_BYTES_DAY = 150_000_000     # all reads together, over any 24 hours
# Of that, the final-minute reads' own part. The gap reads need 108 MB a day
# when all seven coins are in use around the clock (7 x 96 x 160 KB).
_FINAL_BYTES_DAY = 40_000_000
_KEEP_SEC = 900                 # seconds of the series kept per coin
_SHOW_SEC = 30.0                # the newest value is shown this long
_AVG_SEC = 60                   # each value averages this many seconds

# The gap.
GAP_WINDOW_SEC = 300            # seconds of overlap one measurement uses
_GAP_MIN_POINTS = 120           # fewer overlapping seconds measure nothing
_GAP_MIN_SAMPLES = 50           # seconds with a price a 60 s mean needs
GAP_KEEP_SEC = 1200.0           # a measurement older than this is forgotten
# A gap smaller than this is inside its own drift from one measurement to the
# next, and moving the price by it made it worse as often as better when
# measured (see SHIFT_CHECK). One larger than MAX is not a venue difference:
# something is wrong with one of the two prices.
SHIFT_MIN_BP = 1.0
SHIFT_MAX_BP = 15.0             # the largest seen was 6.9 (BNB)
# The app's samples are stamped on kalshi_auth.server_now(), which in Paper is
# the PC's own clock: nothing signed ever sets it. Compared second for second
# with the series, a PC 20 s off turned a trend into a gap that was not there.
# The engine clock (latency.engine_now_ms: the dates of Kalshi's public
# answers narrow it to well under a second) says how far off, and the samples
# are lined up by it. Further off than this and nothing is measured at all.
_SKEW_MAX_SEC = 240
# How sure the price is, as a standard deviation in basis points: a floor, the
# spread the gap showed inside its own window (1.4826 x its median absolute
# deviation, times _SD_SPREAD because the minutes after a measurement wander
# more than the minutes inside it), and a gap that was measured and not
# applied. Checked on the same 80 minutes: the price was inside 1 / 1.64 /
# 2.58 of these in 74% / 93% / 98.6% of seconds (an honest one: 68 / 90 / 99).
# A floor of 0.3 gave 57 / 80 / 94: too sure.
_SD_FLOOR_BP = 0.5
_SD_SPREAD = 1.5

# What was measured (2026-12-25, 80 minutes, all seven coins, 27,703
# coin-seconds, the app's own feed beside the series; `live_index_check.py`
# repeats it on the running code). Basis points between the 60-second mean of
# the price and the index: (median, 9 in 10 under, worst). These are one
# quiet afternoon's figures, not bounds.
SHIFT_CHECK: dict = {
    "asItComes": (0.79, 3.32, 6.88), "moved": (0.52, 1.41, 4.95),
    # Helped: the coins with a steady gap. Not moved (gap under 1 bp): ETH,
    # SOL, DOGE. BTC was moved in one quarter-hour and came out 0.04 worse.
    "byCoin": {"BNB": ((4.07, 5.05, 6.88), (0.70, 2.01, 2.94)), "XRP": ((1.43, 2.40, 3.24), (0.75, 1.50, 2.23)),
               "HYPE": ((1.40, 2.37, 3.25), (0.53, 1.35, 2.92)), "BTC": ((0.41, 0.79, 1.21), (0.45, 0.88, 1.21))},
    # The settlement average as expected 10 s before the close, against the
    # settled value, 36 closes: the feed alone, the feed moved by the gap, and
    # with the prints so far taken from the series (read 5 s earlier).
    "finalMinute10s": {"asItComes": (0.69, 3.00, 4.26), "moved": (0.43, 1.63, 2.47),
                       "fromSeries": (0.20, 0.68, 1.61)},
    # live_index_check.py on the running code, two runs of 21 closes each:
    # the shown price (as it comes, app), and the model's Brier score in the
    # last 8 minutes and in the final minute (as it was, app).
    "live": [{"price": ((0.80, 2.79, 5.63), (0.65, 1.70, 5.47))},
             {"price": ((0.98, 3.59, 6.82), (0.80, 2.19, 4.41)),
              "brier": {"entryWindow": (0.0846, 0.0732), "finalMinute": (0.0111, 0.0071)}}],
}

# When to read.
_RETRY_SEC = 60.0               # after a read that failed
_PARK_SEC = 600.0               # after three in a row, or a refusal
_CALIBRATE_LEAD_MIN = 1.5       # minutes before the entry window opens
_FINAL_READS = (30.0,)          # seconds left: at most one read at each mark
_FINAL_GAP_SEC = 12.0


class _Coin:
    __slots__ = ("series", "last_t", "read_at", "tried_at", "fails", "parked_until",
                 "busy", "gap_bp", "gap_at", "gap_n", "gap_mad", "event", "final_done")

    def __init__(self) -> None:
        self.series: dict[int, float] = {}
        self.last_t = 0                     # newest second of the series
        self.read_at = 0.0                  # Kalshi's clock when it was read
        self.tried_at = 0.0
        self.fails = 0
        self.parked_until = 0.0
        self.busy = False
        self.gap_bp: Optional[float] = None
        self.gap_at = 0.0
        self.gap_n = 0
        self.gap_mad = 0.0                  # median absolute deviation of the gap in its window, bp
        self.event = ""
        self.final_done: tuple[str, int] = ("", 0)   # (event, final-minute reads made)


_coins: dict[str, _Coin] = {}
_spent: deque = deque()         # (wall time, bytes, a final-minute read?) of each answer
_tasks: set = set()
_IN_USE_SEC = 1200.0            # reads go on this long after the last use
_used_at = 0.0                  # time.monotonic() of the last touch; 0 = never


def touch() -> None:
    """Somebody is using the 15m prices now: the page asked for them, the 15m
    engine may buy on them, a script is being run on them, an agent read them."""
    global _used_at
    _used_at = time.monotonic()


def in_use() -> bool:
    return bool(_used_at) and time.monotonic() - _used_at <= _IN_USE_SEC


def _skew() -> Optional[int]:
    """Whole seconds the samples' clock runs ahead of Kalshi's, as far as this
    PC can know it; None when it is too far off to line anything up."""
    try:
        import kalshi_auth
        import latency
        skew = int(round(kalshi_auth.server_now() - latency.engine_now_ms() / 1000.0))
    except Exception:
        return 0
    return skew if abs(skew) <= _SKEW_MAX_SEC else None


def _on_kalshis_clock(samples, skew: int) -> dict[int, float]:
    return {int(s) - skew: float(p) for s, p in samples}


def _coin(asset: str) -> _Coin:
    return _coins.setdefault((asset or "").upper(), _Coin())


def reset() -> None:
    """Forget everything (tests, and a Paper<->Live switch has no need to)."""
    global _used_at, _on
    _coins.clear()
    _spent.clear()
    _used_at, _on = 0.0, True


_on = True      # the switch, as the last snapshot read it (for callers with no settings at hand)


def enabled(cfg: Optional[dict]) -> bool:
    global _on
    _on = bool((cfg or {}).get("crypto15m_index_reads", True))
    return _on


def bytes_today(now: Optional[float] = None, final: Optional[bool] = None) -> int:
    """Bytes read in the last 24 hours; `final`: only the final-minute reads
    (True) or only the others (False)."""
    now = time.time() if now is None else now
    while _spent and _spent[0][0] < now - 86400.0:
        _spent.popleft()
    return sum(b for _t, b, f in _spent if final is None or f == final)


# ── reading ──────────────────────────────────────────────────────────────────

def parse(live_data) -> Optional[dict[int, float]]:
    """{second: 60 s average} from one answer, or None when it is not a crypto
    series. A value that is not a positive number is left out, never 0."""
    if not isinstance(live_data, dict) or live_data.get("type") != "crypto":
        return None
    rows = (live_data.get("details") or {}).get("timeseries")
    if not isinstance(rows, list):
        return None
    out: dict[int, float] = {}
    for r in rows:
        try:
            t, v = int(r["t"]) // 1000, float(r["v"])
        except (KeyError, TypeError, ValueError):
            continue
        if t > 0 and v > 0 and v == v:
            out[t] = v
    return out or None


def want(asset: str, mins_left: Optional[float], now: float, *, entry_min: float = 8.0,
         undecided: bool = False, event: str = "", samples: int = 0) -> bool:
    """Is a read of this coin's series due? `now` is Kalshi's clock.
    `undecided`: the market's result is still open (only then is the final
    minute worth a read). `samples`: seconds of its own price the app holds
    for this coin, which is what a gap is measured against."""
    c = _coin(asset)
    if c.busy or now < c.parked_until or mins_left is None or mins_left <= 0:
        return False
    if c.tried_at and now - c.tried_at < (_RETRY_SEC if c.fails else _FINAL_GAP_SEC):
        return False
    secs_left = mins_left * 60.0
    if undecided and secs_left <= _FINAL_READS[0]:
        if bytes_today(final=True) >= _FINAL_BYTES_DAY:
            return False
        done = c.final_done[1] if c.final_done[0] == event else 0
        marks = sum(1 for m in _FINAL_READS if secs_left <= m)
        # Nothing read after the last few seconds could be used before the close.
        return done < marks and secs_left > 4.0
    # One read per market for the gap, and none the app could not measure
    # against: right after a start it holds too few seconds of its own price,
    # and a read then was 160 KB for nothing, every few seconds.
    if c.event == event or samples < _GAP_MIN_POINTS + _AVG_SEC:
        return False
    if bytes_today(final=False) >= MAX_BYTES_DAY - _FINAL_BYTES_DAY:
        return False
    # No gap in use (the app has just started, or the last one is too old: the
    # page was closed for an hour): now. Until 9.5 minutes were left it used to
    # wait on the unmoved price, and then step. Otherwise shortly before the
    # entry window, so the gap is at its freshest while orders can go out.
    known = c.gap_bp is not None and now - c.gap_at <= GAP_KEEP_SEC
    return not known or mins_left <= entry_min + _CALIBRATE_LEAD_MIN


def kick(asset: str, event_ticker: Optional[str], mins_left: Optional[float], now: float, *,
         entry_min: float = 8.0, undecided: bool = False, samples: int = 0) -> bool:
    """Start a read in the background when one is due. The caller goes on at
    once: the snapshot before a pass of stops must never wait for 160 KB."""
    event = str(event_ticker or "")
    if not event or not want(asset, mins_left, now, entry_min=entry_min, undecided=undecided,
                             event=event, samples=samples):
        return False
    c = _coin(asset)
    c.busy, c.tried_at = True, now
    final = bool(undecided and mins_left is not None and mins_left * 60.0 <= _FINAL_READS[0])
    if final:
        c.final_done = (event, (c.final_done[1] if c.final_done[0] == event else 0) + 1)
    try:
        task = asyncio.get_event_loop().create_task(refresh(asset, event, final))
    except RuntimeError:
        c.busy = False
        return False
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return True


async def refresh(asset: str, event_ticker: str, final: bool = False) -> bool:
    """One read of the series for this coin. True when it gave values.
    `final`: a final-minute read (counted against that part of the allowance)."""
    import kalshi_api
    import kalshi_auth
    import spot_ws
    c = _coin(asset)
    c.busy = True
    try:
        got = await kalshi_api.fetch_event_live_data(event_ticker)
        now = kalshi_auth.server_now()
        if got is None:
            c.fails += 1
            if c.fails >= 3:
                c.parked_until = now + _PARK_SEC
            return False
        live_data, size, status = got
        _spent.append((time.time(), int(size), bool(final)))
        series = parse(live_data)
        if not series:
            # 404 (no series for this event), a refusal, or another kind of
            # live data: not something a retry in a minute changes.
            c.fails += 1
            c.parked_until = now + _PARK_SEC
            if status not in (200, 404):
                logger.info("kalshi_index: %s answered %s", event_ticker, status)
            return False
        c.fails, c.event = 0, event_ticker
        take(asset, series, now, spot_ws.samples(asset))
        return True
    except Exception as e:      # a failed read is a missing extra, never an error upstream
        logger.debug("kalshi_index: read of %s failed: %s", event_ticker, e)
        c.fails += 1
        return False
    finally:
        c.busy = False


def take(asset: str, series: dict[int, float], now: float, samples) -> None:
    """Store one read and measure the gap against the app's own price samples
    (`samples`: (second, price), one a second, on Kalshi's clock)."""
    c = _coin(asset)
    c.series.update(series)
    c.last_t = max(c.series)
    for t in [t for t in c.series if t < c.last_t - _KEEP_SEC]:
        del c.series[t]
    c.read_at = now
    skew = _skew()
    gap = None if skew is None else measure(c.series, samples, c.last_t, skew=skew)
    if gap is not None:
        c.gap_bp, c.gap_n, c.gap_mad = gap
        c.gap_at = now


def _mean60(by_sec: dict[int, float], t: int) -> Optional[float]:
    xs = [by_sec[u] for u in range(t - _AVG_SEC + 1, t + 1) if u in by_sec]
    return sum(xs) / len(xs) if len(xs) >= _GAP_MIN_SAMPLES else None


def measure_gap(series: dict[int, float], samples, last_t: int,
                window: int = GAP_WINDOW_SEC, skew: int = 0) -> Optional[tuple[float, int]]:
    """(gap in basis points, seconds it was measured on); see `measure`."""
    got = measure(series, samples, last_t, window, skew)
    return None if got is None else got[:2]


def measure(series: dict[int, float], samples, last_t: int,
            window: int = GAP_WINDOW_SEC, skew: int = 0) -> Optional[tuple[float, int, float]]:
    """(gap in basis points, seconds it was measured on, its spread): the
    median, over the last `window` seconds both have, of how far the 60-second
    mean of the app's price stood above (+) or below (-) the index's, and the
    median absolute deviation around it. None with too little overlap. A
    median, so a burst on one venue does not move it. `skew`: see _skew (the
    samples' seconds minus Kalshi's)."""
    by_sec = _on_kalshis_clock(samples, skew)
    gaps = []
    for t in range(last_t - window + 1, last_t + 1):
        v = series.get(t)
        if not v:
            continue
        m = _mean60(by_sec, t)
        if m is not None:
            gaps.append((m - v) / v * 1e4)
    if len(gaps) < _GAP_MIN_POINTS:
        return None
    mid = median(gaps)
    return round(mid, 3), len(gaps), round(median(abs(g - mid) for g in gaps), 3)


# ── what the snapshot asks ───────────────────────────────────────────────────

def view(asset: str, now: float) -> dict:
    """{avg60, ageSec, gapBp} for the snapshot; each None when unknown or old."""
    c = _coins.get((asset or "").upper())
    out = {"avg60": None, "ageSec": None, "gapBp": None}
    if c is None:
        return out
    if c.last_t and now - c.last_t <= _SHOW_SEC:
        out["avg60"] = c.series.get(c.last_t)
        out["ageSec"] = round(max(0.0, now - c.last_t), 1)
    if c.gap_bp is not None and now - c.gap_at <= GAP_KEEP_SEC:
        out["gapBp"] = c.gap_bp
    return out


def shift(asset: str, now: float) -> float:
    """What to divide the app's coin price by to put it on the index's level:
    1 + gap. 1.0 (leave it) with no recent measurement, or a gap too small to
    be told from its own drift, or too large to be a venue difference."""
    if not _on:
        return 1.0
    gap = view(asset, now)["gapBp"]
    if gap is None or not SHIFT_MIN_BP <= abs(gap) <= SHIFT_MAX_BP:
        return 1.0
    return 1.0 + gap / 1e4


def basis_sd_bp(asset: str, now: float) -> Optional[float]:
    """How far the coin price the snapshot shows may stand from the index, as
    a standard deviation in basis points (see _SD_FLOOR_BP). None without a
    recent measurement: then nothing is known, and nothing is claimed."""
    c = _coins.get((asset or "").upper())
    if not _on or c is None or c.gap_bp is None or now - c.gap_at > GAP_KEEP_SEC:
        return None
    applied = SHIFT_MIN_BP <= abs(c.gap_bp) <= SHIFT_MAX_BP
    left = 0.0 if applied else c.gap_bp
    return round((_SD_FLOOR_BP ** 2 + (_SD_SPREAD * 1.4826 * c.gap_mad) ** 2 + left ** 2) ** 0.5, 3)


def open_share(asset: str, close_epoch: float) -> float:
    """The share of this market's settlement minute that the newest value read
    does NOT hold (1.0: none of it was read). Those seconds come from the
    feed, and only they carry its distance from the index."""
    c = _coins.get((asset or "").upper())
    close = int(round(close_epoch))
    if c is None or not c.last_t:
        return 1.0
    k = min(c.last_t, close - 1) - (close - _AVG_SEC) + 1
    return 1.0 if k <= 0 else max(0.0, (_AVG_SEC - min(k, _AVG_SEC)) / _AVG_SEC)


def settle_partial(asset: str, close_epoch: float, now: float, samples,
                   by: float = 1.0) -> Optional[tuple[float, int]]:
    """(sum, count) of the settlement prints already in, for the market closing
    at `close_epoch`, from the series itself. None unless a value from inside
    this final minute was read.

    The newest value read, at second r, averages the index over the 60 seconds
    up to r. The k of those that lie in the final minute are settlement
    prints; the other 60-k came before it. So the prints in so far sum to
    60 x that value, minus the earlier seconds, plus the seconds since r. Both
    of those come from the app's own samples, moved onto the index by `by`
    (what the caller divides its price by). A steady venue gap cancels: with
    the rest of the minute counted at the caller's price, as many samples are
    taken out as put in."""
    c = _coins.get((asset or "").upper())
    close = int(round(close_epoch))
    skew = _skew()
    if c is None or not c.last_t or by <= 0 or skew is None:
        return None
    now -= skew                                 # Kalshi's clock from here on, as the series is
    r = min(c.last_t, close - 1)
    start = close - _AVG_SEC                    # first settlement second
    avg = c.series.get(r)
    if r < start or avg is None or now < r or now - r > _AVG_SEC:
        return None
    by_sec = _on_kalshis_clock(samples, skew)
    k = r - start + 1                           # settlement prints inside the value
    before = range(r - _AVG_SEC + 1, start)     # the 60-k seconds ahead of the minute
    seen = [by_sec[u] for u in before if u in by_sec]
    if len(before) and len(seen) < 0.9 * len(before):
        return None                             # the app was not watching then
    earlier = (sum(seen) / len(seen) * len(before) / by) if seen else 0.0
    # Up to the second before this one, as the feed's own count does
    # (spot_ws.window_partial): the model counts the second in progress with
    # the seconds still to come, at the price of now.
    since = [by_sec[u] / by for u in range(r + 1, close) if u < now and u in by_sec]
    return _AVG_SEC * avg - earlier + sum(since), k + len(since)


def stats() -> dict:
    now = time.time()
    return {"bytesToday": bytes_today(now), "maxBytesDay": MAX_BYTES_DAY, "inUse": in_use(),
            "coins": {a: {"gapBp": c.gap_bp, "points": c.gap_n, "fails": c.fails}
                      for a, c in sorted(_coins.items())}}
