"""Outside data a strategy can read beside Kalshi's prices and the coin's price.

A 15-minute crypto market is a bet on where a coin stands a few minutes from
now. The app gave a script the coin's price, its trend and Kalshi's own quotes,
and nothing about the market the coin itself trades in: whether longs or
shorts are paying to hold, whether futures stand over or under the coin,
who is buying and who is being closed out. Those are public, keyless and free,
and this module reads them.

Three rules, each from a fault this codebase already paid for:

* **A field is worth what a test can say about it.** Each field says how a
  backtest gets it (`FIELDS`): "history" = downloaded with the markets, from
  the same definition live uses; "recorded" = held only by the app's own
  recordings, None in a test on downloaded history, and the result says so.
  A field that live fills from one definition and a test from another is the
  trend-values fault over again (perp candles live, spot candles in history).
  So the funding a script reads is the last one PAID, the one figure both
  sides have, and the futures fields (`fut*`) are worked out from five-minute
  buckets that are over: live and a test read the same answer of the same
  host through the same function (`bar_fields`, `fields_at`), and both see a
  bucket from the same second on (`BAR_LAG_SEC` after it closed).
* **Nothing here waits.** `kick()` starts the reads that are due in their own
  tasks and `values()` answers from memory. A slow host can cost a field,
  never a pass: stops and take-profits share that loop.
* **A value nobody could read is None**, and so is one too old to mean "now".
  Never the last good one carried on, never zero.

No host comes from a caller (invariant 3): the hosts are constants, and the
coin names sent are the app's own seven.

Every field travels as one unit: live in the snapshot's asset, recorded as the
JSON column `ext` of crypto15m_ticks and as `x_<name>` keys in the price tape's
decision rows, read back by `from_row`. A new feed adds its fields to `FIELDS`,
its read to `kick`, its values to `values` and, where it has one, its history
to `download` and `History`. `ALSO_RECORDED` are fields the snapshot holds for
other reasons (the settlement index of kalshi_index) that no recording kept:
they ride in the same column, so a test on recordings has them too.

What these fields are NOT: a proven edge. The checks run while they were
chosen (30 days of BTC, 2,878 quarter-hours, 2026-12-26) found none of them
calling the next 15 minutes on its own. They are here so an idea can be
tested honestly, not because one of them works.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from bisect import bisect_right
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from statistics import NormalDist
from typing import Any, Callable, Optional

import httpx

logger = logging.getLogger("outside_data")

# The host crypto15m already reads its one-minute perp candles from.
_HL_URL = "https://api.hyperliquid.xyz/info"
ASSETS = ("BTC", "ETH", "SOL", "XRP", "DOGE", "HYPE", "BNB")

# One answer holds every perp (235 of them, 72 KB, about 15 KB compressed;
# read 2026-12-26) and nothing shortens it, so it is read once a minute for
# all seven coins: about 20 MB a day while the app runs.
PERP_TTL_SEC = 60.0
PERP_STALE_SEC = 180.0         # older than this it is not "now"
_RETRY_SEC = 20.0              # after a failed read
# Funding is paid on the hour. The record of a payment shows a few seconds
# after it; asked for 45 s in, then every minute until it is there.
_PAID_AFTER_SEC = 45.0
_PAID_VALID_SEC = 3600.0 + 600.0   # one hour and the wait for the next record
_PAID_PACE_SEC = 0.25
_OI_WINDOW_SEC = 900.0
_OI_SLACK_SEC = 120.0          # a sample this far from 15 minutes ago still counts
_YEAR_HOURS = 24.0 * 365.0

# Kraken Futures' public charts: the one keyless host found (2026-12-26) where
# taker flow, open interest, liquidations, the long share and the perp's mark
# and index all have history past 45 days for all seven coins, from the venue
# that serves them live. Answers are small (0.3 to 0.7 KB for half an hour).
_KF_URL = "https://futures.kraken.com/api/charts/v1"
_KF_SYMBOL = {"BTC": "PF_XBTUSD", "ETH": "PF_ETHUSD", "SOL": "PF_SOLUSD", "XRP": "PF_XRPUSD",
              "DOGE": "PF_DOGEUSD", "HYPE": "PF_HYPEUSD", "BNB": "PF_BNBUSD"}
BAR_SEC = 300                  # the bucket every fut* field is built from
# A bucket counts from this long after it closed, live and in a test alike.
# Live asks for it _FUT_FETCH_AFTER_SEC in, so it is normally there by then.
BAR_LAG_SEC = 30.0
_FUT_FETCH_AFTER_SEC = 10.0
_FUT_PACE_SEC = 0.15           # between coins; one coin's six series go together
# Kalshi's own perpetuals (public, the host the Perpetuals page reads): one-minute
# candles with volume and open interest, folded into the same five-minute
# buckets. They trade on the index the 15m markets settle on.
_KP_URL = "https://external-api-read.kalshi.com/trade-api/v2/margin/markets"
_KP_TICKER = {a: f"KX{a}PERP" for a in ASSETS}
_KP_PAGE_MIN = 5000            # candles in one answer (Kalshi's cap; 367 KB compressed)
_KP_COLS = ("oi", "vol")
# Kalshi's hourly price ladders ("BTC price at 5pm?", a market every $100) on
# the same index. Their prices are a bell curve of where the coin will stand
# at the hour, and its width is the volatility the market is pricing in. BTC
# only: read 2026-12-27 its next hour had 4 to 5 strikes with a two-sided
# quote between 5 and 95c, ETH's and SOL's had 3, which is a line through
# three points and no measure of anything (15 KB a read for a None).
_LADDER_SERIES = {"BTC": "KXBTCD"}
LADDER_TTL_SEC = 300.0         # the width moves slowly, and an answer is up to 17 KB compressed
LADDER_STALE_SEC = 660.0
_LADDER_MIN_STRIKES = 4
_LADDER_MIN_MINS = 5.0         # nearer its close a ladder is two prices, not a curve
_LADDER_MAX_SPREAD = 0.06
_LADDER_MIN_FIT = 0.9          # R² of the strikes against a bell curve
# series -> the columns of a bucket it fills
_KF_SERIES = (
    ("open-interest", ("oi",)), ("cvd", ("buy", "sell")), ("liquidation-volume", ("liq",)),
    ("long-short-info", ("long_pct",)), ("mark", ("mark",)), ("spot", ("idx",)))
_BAR_COLS = ("oi", "buy", "sell", "liq", "long_pct", "mark", "idx")

HISTORY, RECORDED = "history", "recorded"

_FUT = ("Kraken Futures' perpetual on this coin, over the last full 5-minute bucket (known 30 s after "
        "it closed, so up to 5.5 minutes old)")

# name -> (what a script is told, how a backtest gets it)
FIELDS: dict[str, tuple[str, str]] = {
    "perpFundingAprPct": (
        "float|None — the last hourly funding PAID on this coin's perpetual future (Hyperliquid), "
        "as percent a year: positive = longs paid shorts (futures were bid over the coin), negative "
        "= shorts paid. It changes once an hour and moves slowly: a measure of how crowded one side "
        "is, not a timing signal. None when it could not be read", HISTORY),
    "perpFundingNextAprPct": (
        "float|None — the funding the same perp is running at for the payment at the end of this "
        "hour, percent a year. Follows the premium through the hour", RECORDED),
    "perpPremiumBp": (
        "float|None — how far the perp's price stands over (+) or under (-) the coin's own price "
        "(Hyperliquid's mark against its oracle), in basis points (1 = 0.01%). Futures traders "
        "leaning one way show here first", RECORDED),
    "perpOiUsd": (
        "float|None — open interest of the perp in USD: the size of all positions open on it. "
        "Compare a coin with itself over time, not coins with each other", RECORDED),
    "perpOiChange15mPct": (
        "float|None — percent change of that open interest (in coins, so a price move alone is not "
        "a change) over the last 15 minutes. Rising with the price = new money behind the move; "
        "falling = positions closing. None until the app has run for 15 minutes", RECORDED),
    "futFlow5mPct": (
        "float|None — taker buying minus taker selling as a percent of everything traded "
        f"(-100 to +100) on {_FUT}. +100 = every trade was a buyer lifting an offer. None when "
        "nothing traded: BNB and DOGE often trade nothing there for minutes", HISTORY),
    "futFlow15mPct": (
        "float|None — the same over the last three full buckets (15 minutes). None unless all "
        "three were read", HISTORY),
    "futVolume5mUsd": (
        "float|None — USD traded on that perpetual in the last full 5-minute bucket. A measure of "
        "how busy the coin is; compare a coin with itself", HISTORY),
    "futPremiumBp": (
        "float|None — how far that perpetual's mark price stood over (+) or under (-) its own "
        "index at the end of the last full 5-minute bucket, in basis points (1 = 0.01%)", HISTORY),
    "futOiChange15mPct": (
        "float|None — percent change of that perpetual's open interest (in coins) over the last "
        "three full buckets. Rising = positions being opened, falling = closed", HISTORY),
    "futLiq15mUsd": (
        "float|None — USD of positions the exchange closed by force (liquidations) on that "
        "perpetual in the last three full buckets. 0 most of the time; a jump means traders on "
        "one side were just pushed out", HISTORY),
    "futLongPct": (
        "float|None — percent of accounts with a position on that perpetual that are long "
        "(50 = even). Accounts, not money: it moves slowly", HISTORY),
    "kalshiPerpVolume5mUsd": (
        "float|None — USD traded on Kalshi's own perpetual on this coin in the last full "
        "5-minute bucket (known 30 s after it closed). It trades on the same index these "
        "markets settle on. BTC and ETH are busy; DOGE, HYPE and BNB often trade nothing", HISTORY),
    "kalshiPerpOiChange15mPct": (
        "float|None — percent change of the open interest of Kalshi's own perpetual on this "
        "coin over the last three full 5-minute buckets", HISTORY),
    "ladderSigma1m": (
        "float|None — BTC only: the volatility Kalshi's own hourly price ladder is pricing in: "
        "the spread of prices its strikes imply for the ladder's close, "
        "scaled to one minute so it compares with sigma1m. Above sigma1m = the market expects more "
        "movement than the last minutes showed. Read every 5 minutes from Kalshi's market list, "
        "which can be half a minute behind. None with under 5 minutes to the ladder's close, with "
        "fewer than 4 strikes quoted between 5 and 95c, or when they do not line up", RECORDED),
    "ladderMinsLeft": (
        "float|None — minutes until that ladder closes (None with ladderSigma1m)", RECORDED),
}
NAMES = tuple(FIELDS)
FUT_NAMES = tuple(k for k in NAMES if k.startswith("fut"))
KP_NAMES = tuple(k for k in NAMES if k.startswith("kalshiPerp"))
DOCS = {k: doc for k, (doc, _kind) in FIELDS.items()}
BLANK: dict[str, Any] = dict.fromkeys(NAMES)
# What the snapshot holds from kalshi_index and no recording kept until 7.0.0:
# Kalshi's own value of the settlement average, its age, and Coinbase's gap to
# it. Live they show for half a minute after each read (about twice a market),
# so a test must show them exactly where the recording did, never in between.
ALSO_RECORDED = ("indexAvg60Usd", "indexAgeSec", "spotVsIndexBp")
CARRIED = NAMES + ALSO_RECORDED
ROW_BLANK: dict[str, Any] = dict.fromkeys(CARRIED)
# None in a test on downloaded history; the app's own recordings hold them.
RECORDED_ONLY = tuple(k for k, (_doc, kind) in FIELDS.items() if kind == RECORDED) + ALSO_RECORDED

# What a test on downloaded history is told when the script read a field only
# recordings hold.
RECORDED_ONLY_NOTE = (
    "only the app's own recordings hold them, so they are empty in a test on downloaded history")


# ───────── switch ────────────────────────────────────────────────────────────

_on = True


def configure(cfg: Optional[dict]) -> None:
    global _on
    _on = bool((cfg or {}).get("crypto15m_outside_data", True))


def enabled(cfg: Optional[dict] = None) -> bool:
    return bool(cfg.get("crypto15m_outside_data", True)) if cfg is not None else _on


def _in_use() -> bool:
    """Somebody is using the 15m prices now (the page, the 15m engine, a
    script, an agent). The futures read is 42 small requests every five
    minutes: not sent for the recorder alone, on thousands of PCs nobody is
    looking at. A recording made meanwhile gets the fields from downloaded
    history (`with_known`), which is the same answer."""
    try:
        import kalshi_index
        return kalshi_index.in_use()
    except Exception:
        return False


# ───────── live ──────────────────────────────────────────────────────────────

# asset -> {"at": epoch, "nextApr": .., "premiumBp": .., "oiUsd": .., "oi": coins}
_perp: dict[str, dict] = {}
# asset -> (paid epoch, percent a year)
_paid: dict[str, tuple[float, float]] = {}
# asset -> (epoch, open interest in coins), a little over the window
_oi: dict[str, deque] = {}
# asset -> {bucket start: {column: value}}, the last few closed buckets
_bars: dict[str, dict[int, dict]] = {}
_kbars: dict[str, dict[int, dict]] = {}       # the same of Kalshi's own perpetual
# asset -> {"at": epoch, "sigma1m": .., "close": epoch}
_ladder: dict[str, dict] = {}
_lad: dict[str, Any] = {"task": None, "tried": 0.0, "ok": 0.0, "error": None}
_state: dict[str, Any] = {"task": None, "tried": 0.0, "ok": 0.0, "error": None, "paid_tried": 0.0}
_fut: dict[str, Any] = {"task": None, "tried": 0.0, "ok": 0.0, "done": 0, "error": None}
_client: Optional[httpx.AsyncClient] = None
_client_factory: Optional[Callable[[], httpx.AsyncClient]] = None


def use_client(factory: Callable[[], httpx.AsyncClient]) -> None:
    """The caller's counted client (crypto15m._get_spot_client), so these
    requests show in the app's own count of what it sends."""
    global _client_factory
    _client_factory = factory


def _http() -> httpx.AsyncClient:
    global _client
    if _client_factory is not None:
        return _client_factory()
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=8.0, headers={
            "Accept": "application/json", "User-Agent": "KryptTrader/1.0"})
    return _client


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def apr_pct(hourly_rate: Any) -> Optional[float]:
    r = _f(hourly_rate)
    return None if r is None else round(r * _YEAR_HOURS * 100.0, 4)


def parse_perp(data: Any, now: float) -> dict[str, dict]:
    """Hyperliquid's metaAndAssetCtxs as {asset: reading}. A coin whose mark
    or oracle is missing or not positive gets no reading at all: a premium
    over a price of 0 is not a premium."""
    out: dict[str, dict] = {}
    try:
        names = [str(u.get("name")) for u in data[0]["universe"]]
        ctxs = data[1]
    except (TypeError, KeyError, IndexError, AttributeError):
        return out
    for name, c in zip(names, ctxs):
        if name not in ASSETS or not isinstance(c, dict):
            continue
        mark, oracle, oi = _f(c.get("markPx")), _f(c.get("oraclePx")), _f(c.get("openInterest"))
        if not mark or not oracle or mark <= 0 or oracle <= 0:
            continue
        out[name] = {
            "at": now,
            "nextApr": apr_pct(c.get("funding")),
            "premiumBp": round((mark - oracle) / oracle * 1e4, 3),
            "oiUsd": None if oi is None or oi < 0 else round(oi * mark, 0),
            "oi": None if oi is None or oi < 0 else oi,
        }
    return out


def parse_paid(rows: Any) -> Optional[tuple[float, float]]:
    """The newest payment in a fundingHistory answer: (epoch, percent a year)."""
    best: Optional[tuple[float, float]] = None
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        at, apr = _f(r.get("time")), apr_pct(r.get("fundingRate"))
        if at is None or apr is None:
            continue
        if best is None or at / 1000.0 > best[0]:
            best = (at / 1000.0, apr)
    return best


def _note_oi(asset: str, now: float, oi: Optional[float]) -> None:
    if oi is None:
        return
    q = _oi.setdefault(asset, deque())
    q.append((now, oi))
    while q and now - q[0][0] > _OI_WINDOW_SEC + _OI_SLACK_SEC:
        q.popleft()


def _oi_change(asset: str, now: float) -> Optional[float]:
    q = _oi.get(asset)
    if not q or now - q[-1][0] > PERP_STALE_SEC:
        return None
    want = now - _OI_WINDOW_SEC
    then = min(q, key=lambda s: abs(s[0] - want))
    if abs(then[0] - want) > _OI_SLACK_SEC or not then[1]:
        return None
    return round((q[-1][1] - then[1]) / then[1] * 100.0, 4)


def _paid_due(now: float) -> list[str]:
    """Coins whose last payment on record is not the one of this hour."""
    hour = now - now % 3600.0
    if now - hour < _PAID_AFTER_SEC:
        hour -= 3600.0             # this hour's record is not out yet
    # A record is stamped a few ms after the hour, never before it.
    return [a for a in ASSETS if _paid.get(a, (0.0, 0.0))[0] < hour - 1.0]


async def _refresh(now: float) -> None:
    client = _http()
    try:
        r = await client.post(_HL_URL, json={"type": "metaAndAssetCtxs"})
        r.raise_for_status()
        got = parse_perp(r.json(), now)
        if not got:
            raise ValueError("no coin in the answer")
        for asset, reading in got.items():
            _perp[asset] = reading
            _note_oi(asset, now, reading["oi"])
        _state.update(ok=now, error=None)
    except Exception as e:
        _state["error"] = f"{type(e).__name__}: {e}"[:160]
        logger.debug(f"outside data: perp read failed: {e!r}")
        return                          # the same host: no point asking it more now
    due = _paid_due(now)
    if not due or now - _state["paid_tried"] < PERP_TTL_SEC - 1.0:
        return
    _state["paid_tried"] = now
    for asset in due:
        try:
            r = await client.post(_HL_URL, json={
                "type": "fundingHistory", "coin": asset,
                "startTime": int((now - 3 * 3600.0) * 1000)})
            r.raise_for_status()
            paid = parse_paid(r.json())
            if paid:
                _paid[asset] = paid
        except Exception as e:
            logger.debug(f"outside data: funding of {asset} not read: {e!r}")
            return
        await asyncio.sleep(_PAID_PACE_SEC)


# ── Kraken Futures: five-minute buckets ──

def _kf_request(series: str, symbol: str, first: float, last: float) -> tuple[str, dict]:
    if series in ("mark", "spot"):
        return f"{_KF_URL}/{series}/{symbol}/5m", {"from": int(first), "to": int(last)}
    return (f"{_KF_URL}/analytics/{symbol}/{series}",
            {"since": int(first), "to": int(last), "interval": BAR_SEC})


def _sec(ts: Any) -> Optional[int]:
    """A bucket's start in seconds. The candles stamp milliseconds, the
    analytics seconds (and its funding series milliseconds again)."""
    t = _f(ts)
    if t is None or t <= 0:
        return None
    return int(t // 1000) if t > 1e11 else int(t)


def parse_bars(series: str, data: Any) -> tuple[dict[int, dict], bool]:
    """One answer as ({bucket start: {column: value}}, "there is more").
    Stamps mark the START of a bucket (read 2026-12-27: 38 s into a bucket
    the newest stamp was 38 s old). An answer of another shape is no buckets,
    never a guess."""
    out: dict[int, dict] = {}
    try:
        if series in ("mark", "spot"):
            col = "mark" if series == "mark" else "idx"
            for c in data.get("candles") or []:
                ts, v = _sec(c.get("time")), _f(c.get("close"))
                if ts is not None and v is not None and v > 0:
                    out[ts] = {col: v}
            return out, bool(data.get("more_candles"))
        res = data["result"]
        times, d = res["timestamp"], res["data"]
        if series == "open-interest":           # open, high, low, close of each bucket
            cols = {"oi": [row[3] if isinstance(row, (list, tuple)) and len(row) >= 4 else None
                           for row in d]}
        elif series == "cvd":
            cols = {"buy": d["buy_volume"], "sell": d["sell_volume"]}
        elif series == "liquidation-volume":
            cols = {"liq": d}
        elif series == "long-short-info":
            cols = {"long_pct": d["longPercent"]}
        else:
            return {}, False
        for i, stamp in enumerate(times):
            ts = _sec(stamp)
            if ts is None:
                continue
            bar = {}
            for col, vals in cols.items():
                v = _f(vals[i]) if i < len(vals) else None
                if v is not None and v >= 0:
                    bar[col] = v
            if bar:
                out[ts] = bar
        return out, bool(res.get("more"))
    except (TypeError, KeyError, IndexError, AttributeError):
        return {}, False


def bar_fields(bars: dict[int, dict], ts: int) -> dict:
    """The fut* fields as they stand once the bucket starting at `ts` is
    over. The ONE place they are worked out, for live and for a test.
    Volumes are in coins (BTC flow in BTC, DOGE flow in DOGE), so USD is
    through the bucket's own mark price."""
    out: dict[str, float] = {}
    b = bars.get(ts)
    if not b:
        return out
    last3 = [bars.get(ts - k * BAR_SEC) or {} for k in range(3)]
    mark, idx = b.get("mark"), b.get("idx")
    if mark and idx:
        out["futPremiumBp"] = round((mark / idx - 1.0) * 1e4, 3)
    buy, sell = b.get("buy"), b.get("sell")
    if buy is not None and sell is not None:
        if buy + sell > 0:
            out["futFlow5mPct"] = round((buy - sell) / (buy + sell) * 100.0, 2)
        if mark:
            out["futVolume5mUsd"] = round((buy + sell) * mark, 0)
    if all(x.get("buy") is not None and x.get("sell") is not None for x in last3):
        total = sum(x["buy"] + x["sell"] for x in last3)
        if total > 0:
            out["futFlow15mPct"] = round(sum(x["buy"] - x["sell"] for x in last3) / total * 100.0, 2)
    if mark and all(x.get("liq") is not None for x in last3):
        out["futLiq15mUsd"] = round(sum(x["liq"] for x in last3) * mark, 0)
    then = bars.get(ts - 3 * BAR_SEC) or {}
    if b.get("oi") is not None and then.get("oi"):
        out["futOiChange15mPct"] = round((b["oi"] - then["oi"]) / then["oi"] * 100.0, 4)
    if b.get("long_pct") is not None:
        out["futLongPct"] = b["long_pct"]
    return out


def parse_kperp(data: Any) -> dict[int, dict]:
    """Kalshi's one-minute perp candles as five-minute buckets. A candle is
    stamped with its END. A bucket is kept only when all five of its minutes
    are there: four minutes of volume is not the bucket's volume. Open
    interest is the last minute's."""
    parts: dict[int, list] = {}
    try:
        for c in data.get("candlesticks") or []:
            end = _sec(c.get("end_period_ts"))
            vol, oi = _f(c.get("volume_notional_value_dollars")), _f(c.get("open_interest"))
            if end is None or end % 60 or vol is None or vol < 0:
                continue
            ts = ((end - 60) // BAR_SEC) * BAR_SEC
            part = parts.setdefault(ts, [0, 0.0, None])
            part[0] += 1
            part[1] += vol
            if end == ts + BAR_SEC:
                part[2] = oi
    except (TypeError, AttributeError):
        return {}
    return {ts: {"vol": round(vol, 2), **({} if oi is None or oi < 0 else {"oi": oi})}
            for ts, (n, vol, oi) in parts.items() if n == BAR_SEC // 60}


def kperp_fields(bars: dict[int, dict], ts: int) -> dict:
    """The kalshiPerp* fields once the bucket starting at `ts` is over."""
    out: dict[str, float] = {}
    b = bars.get(ts)
    if not b:
        return out
    if b.get("vol") is not None:
        out["kalshiPerpVolume5mUsd"] = round(b["vol"], 0)
    then = bars.get(ts - 3 * BAR_SEC) or {}
    if b.get("oi") is not None and then.get("oi"):
        out["kalshiPerpOiChange15mPct"] = round((b["oi"] - then["oi"]) / then["oi"] * 100.0, 4)
    return out


def _closed_bucket(now: float, lag: float) -> int:
    """Start of the newest bucket that closed at least `lag` seconds ago."""
    return (int(now - lag) // BAR_SEC) * BAR_SEC - BAR_SEC


def fields_at(bars: dict[int, dict], epoch: float, of: Callable = bar_fields) -> dict:
    """What was known at `epoch`: the newest bucket closed BAR_LAG_SEC before
    it, or the one before when that one is missing (one read that failed).
    Nothing older: it would not be "now"."""
    ts = _closed_bucket(epoch, BAR_LAG_SEC)
    return of(bars, ts) or of(bars, ts - BAR_SEC)


def _keep(bars: dict[int, dict], got: dict[int, dict], target: int) -> None:
    for ts, b in got.items():
        if ts <= target:                # the bucket still running is not a bucket yet
            bars.setdefault(ts, {}).update(b)
    for ts in [t for t in bars if t < target - 8 * BAR_SEC]:
        del bars[ts]


async def _refresh_futures(now: float, target: int) -> None:
    client = _http()
    first, got, error = target - 6 * BAR_SEC, 0, None
    for asset in ASSETS:
        symbol = _KF_SYMBOL[asset]

        async def one(series: str) -> dict[int, dict]:
            url, params = _kf_request(series, symbol, first, now)
            r = await client.get(url, params=params)
            r.raise_for_status()
            return parse_bars(series, r.json())[0]

        answers = await asyncio.gather(*(one(s) for s, _cols in _KF_SERIES), return_exceptions=True)
        bars = _bars.setdefault(asset, {})
        failed = 0
        for a in answers:
            if isinstance(a, BaseException):
                failed += 1
                error = f"{type(a).__name__}: {a}"[:160]
                continue
            _keep(bars, a, target)
        got += target in bars
        if failed == len(answers):          # the host is not answering: leave it be
            break
        await asyncio.sleep(_FUT_PACE_SEC)
    # Kalshi's own perpetuals: one small answer a coin. Another host, so its
    # trouble is its own: it costs these two fields and nothing above.
    for asset in ASSETS:
        try:
            r = await client.get(f"{_KP_URL}/{_KP_TICKER[asset]}/candlesticks", params={
                "start_ts": first, "end_ts": int(now), "period_interval": 1})
            r.raise_for_status()
            _keep(_kbars.setdefault(asset, {}), parse_kperp(r.json()), target)
            got += target in _kbars[asset]
        except Exception as e:
            error = error or f"{type(e).__name__}: {e}"[:160]
            logger.debug(f"outside data: Kalshi perp read failed: {e!r}")
            break
        await asyncio.sleep(_FUT_PACE_SEC)
    if got:
        _fut.update(done=target, ok=now, error=None)
    else:
        _fut["error"] = error or "no finished bucket in the answer"
        logger.debug(f"outside data: futures read failed: {_fut['error']}")


# ── Kalshi's hourly ladder ──

def _iso_epoch(s: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def ladder_fit(markets: Any) -> Optional[tuple[float, float]]:
    """(mean, standard deviation) in USD of the bell curve a ladder's prices
    describe. Each "above K" market's price is the chance of closing above K;
    on a bell curve the chances line up straight against K once they are
    turned into standard deviations, and the slope of that line is the width.
    Only strikes with a real two-sided quote between 5 and 95c count (the
    rest say "certainly" and carry no width), at least four of them, and they
    must line up: a ladder that does not is no figure, never a rough one."""
    pts: list[tuple[float, float]] = []
    for m in markets if isinstance(markets, list) else []:
        if not isinstance(m, dict) or m.get("strike_type") != "greater":
            continue
        k, bid, ask = _f(m.get("floor_strike")), _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
        if k is None or bid is None or ask is None or not 0.0 < bid <= ask < 1.0:
            continue
        mid = (bid + ask) / 2.0
        if ask - bid <= _LADDER_MAX_SPREAD and 0.05 <= mid <= 0.95:
            pts.append((k, NormalDist().inv_cdf(mid)))
    if len(pts) < _LADDER_MIN_STRIKES:
        return None
    n = len(pts)
    mk, mz = sum(k for k, _z in pts) / n, sum(z for _k, z in pts) / n
    skk = sum((k - mk) ** 2 for k, _z in pts)
    szz = sum((z - mz) ** 2 for _k, z in pts)
    skz = sum((k - mk) * (z - mz) for k, z in pts)
    if skk <= 0 or szz <= 0 or skz >= 0:        # a higher strike must be less likely
        return None
    if skz * skz / (skk * szz) < _LADDER_MIN_FIT:
        return None
    sd = -skk / skz
    return mk + mz * sd, sd


def parse_ladder(data: Any, now: float) -> Optional[dict]:
    """The nearest ladder with time left, from /events with nested markets,
    as {"sigma1m", "close"}: its width as a share of the price, per square
    root of a minute, the unit of the snapshot's own sigma1m."""
    best: Optional[tuple[float, list]] = None
    for e in (data.get("events") if isinstance(data, dict) else None) or []:
        close = _iso_epoch(e.get("strike_date")) if isinstance(e, dict) else None
        if close is None or close - now < _LADDER_MIN_MINS * 60.0:
            continue
        if best is None or close < best[0]:
            best = (close, e.get("markets"))
    if best is None:
        return None
    fit = ladder_fit(best[1])
    if not fit or fit[0] <= 0:
        return None
    mean, sd = fit
    return {"sigma1m": round(sd / mean / ((best[0] - now) / 60.0) ** 0.5, 7), "close": best[0]}


async def _ladder_get(series: str) -> Any:
    import kalshi_api
    return await kalshi_api._pub_get(f"{kalshi_api.PUBLIC_BASE}/events", params={
        "series_ticker": series, "status": "open", "with_nested_markets": "true", "limit": 5})


async def _refresh_ladders(now: float) -> None:
    got = 0
    for asset, series in _LADDER_SERIES.items():
        try:
            data = await _ladder_get(series)
        except Exception as e:
            data = None
            logger.debug(f"outside data: ladder of {asset} not read: {e!r}")
        if data is None:
            _lad["error"] = "Kalshi's ladder list was not read"
            break                           # the same host: no point asking it more now
        got += 1
        fit = parse_ladder(data, now)
        if fit:
            _ladder[asset] = {"at": now, **fit}
        else:
            _ladder.pop(asset, None)        # read, and no curve in it: None, not the old one
        await asyncio.sleep(_FUT_PACE_SEC)
    if got:
        _lad.update(ok=now, error=None)


def _start(state: dict, coro) -> None:
    try:
        state["task"] = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        state["task"] = None            # no loop: a test, or a worker process


def _running(state: dict) -> bool:
    task = state["task"]
    return task is not None and not task.done()


def kick(now: Optional[float] = None) -> None:
    """Start the reads that are due. Returns at once; needs a running loop."""
    if not _on:
        return
    now = time.time() if now is None else now
    if not _running(_state):
        fresh = now - _state["ok"] < PERP_TTL_SEC
        if not fresh and now - _state["tried"] >= (_RETRY_SEC if _state["error"] else PERP_TTL_SEC):
            _state["tried"] = now
            _start(_state, _refresh(now))
    if not _running(_fut):
        target = _closed_bucket(now, _FUT_FETCH_AFTER_SEC)
        if _fut["done"] < target and now - _fut["tried"] >= _RETRY_SEC and _in_use():
            _fut["tried"] = now
            _start(_fut, _refresh_futures(now, target))
    if not _running(_lad):
        due = LADDER_TTL_SEC if not _lad["error"] else 3 * _RETRY_SEC
        if now - _lad["ok"] >= LADDER_TTL_SEC and now - _lad["tried"] >= due and _in_use():
            _lad["tried"] = now
            _start(_lad, _refresh_ladders(now))


def values(asset: Optional[str], now: Optional[float] = None) -> dict:
    """Every field for one coin as it is known now; None where it is not."""
    out = dict(BLANK)
    if not _on or not asset:
        return out
    now = time.time() if now is None else now
    p = _perp.get(asset)
    if p and now - p["at"] <= PERP_STALE_SEC:
        out["perpFundingNextAprPct"] = p["nextApr"]
        out["perpPremiumBp"] = p["premiumBp"]
        out["perpOiUsd"] = p["oiUsd"]
        out["perpOiChange15mPct"] = _oi_change(asset, now)
    paid = _paid.get(asset)
    if paid and 0.0 <= now - paid[0] <= _PAID_VALID_SEC:
        out["perpFundingAprPct"] = paid[1]
    out.update(fields_at(_bars.get(asset) or {}, now))
    out.update(fields_at(_kbars.get(asset) or {}, now, kperp_fields))
    lad = _ladder.get(asset)
    if lad and 0.0 <= now - lad["at"] <= LADDER_STALE_SEC and lad["close"] - now >= _LADDER_MIN_MINS * 60.0:
        out["ladderSigma1m"] = lad["sigma1m"]
        out["ladderMinsLeft"] = round((lad["close"] - now) / 60.0, 2)
    return out


def status(now: Optional[float] = None) -> dict:
    now = time.time() if now is None else now
    return {"on": _on, "source": "Hyperliquid (public)",
            "ageSec": round(now - _state["ok"], 1) if _state["ok"] else None,
            "coins": sorted(a for a, p in _perp.items() if now - p["at"] <= PERP_STALE_SEC),
            "error": _state["error"],
            "futures": {"source": "Kraken Futures (public)",
                        "ageSec": round(now - _fut["ok"], 1) if _fut["ok"] else None,
                        "coins": sorted(a for a, b in _bars.items() if fields_at(b, now)),
                        "error": _fut["error"]},
            "kalshiPerps": {"source": "Kalshi perpetuals (public)",
                            "coins": sorted(a for a, b in _kbars.items() if fields_at(b, now, kperp_fields))},
            "ladder": {"source": "Kalshi hourly BTC ladder (public)",
                       "ageSec": round(now - _lad["ok"], 1) if _lad["ok"] else None,
                       "coins": sorted(a for a, l in _ladder.items() if now - l["at"] <= LADDER_STALE_SEC),
                       "error": _lad["error"]}}


def reset() -> None:
    """Forget everything read (tests, and a switch-off)."""
    _perp.clear()
    _paid.clear()
    _oi.clear()
    _bars.clear()
    _kbars.clear()
    _ladder.clear()
    _lad.update(task=None, tried=0.0, ok=0.0, error=None)
    _state.update(task=None, tried=0.0, ok=0.0, error=None, paid_tried=0.0)
    _fut.update(task=None, tried=0.0, ok=0.0, done=0, error=None)


# ───────── a recorded row ────────────────────────────────────────────────────

def pack(asset: dict) -> Optional[str]:
    """The JSON a recorded tick keeps: only the fields that hold a value."""
    held = {k: asset[k] for k in CARRIED if asset.get(k) is not None}
    return json.dumps(held, separators=(",", ":")) if held else None


def tape_keys(asset: dict) -> dict:
    """The same for a price-tape decision row, one key a field: they change
    once a minute at most, and the tape stores a value only where it changes."""
    return {f"x_{k}": asset.get(k) for k in CARRIED}


def _ext(row: dict) -> Optional[dict]:
    ext = row.get("ext")
    if isinstance(ext, str) and ext:
        try:
            ext = json.loads(ext)
        except ValueError:
            ext = None
    return ext if isinstance(ext, dict) else None


def from_row(row: dict) -> dict:
    """The fields of a recorded or downloaded row. `ext` is a tick's JSON (or
    the dict a downloaded minute was given); `x_<name>` a decision row's."""
    out = dict(ROW_BLANK)
    ext = _ext(row)
    if ext:
        out.update((k, ext[k]) for k in CARRIED if ext.get(k) is not None)
    for k in CARRIED:
        v = row.get("x_" + k)
        if v is not None:
            out[k] = v
    return out


def with_known(row: dict, known: Optional[dict]) -> None:
    """Give a recorded row the history-backed fields it was recorded without
    (the futures read runs only while the prices are in use, and recordings
    older than a field have none of it). What the row recorded always wins;
    `known` is `History.at()` for its coin and second, the same answer live
    would have had."""
    if not known:
        return
    row["ext"] = {**known, **(_ext(row) or {})}


# ───────── history (market-history.db, downloaded with the markets) ──────────

_HIST_PAGE = 500               # payments in one answer (read 2026-12-26: 120 for 5 days)
_HIST_PACE_SEC = 0.3
_BAR_LOOKBACK = 3 * BAR_SEC    # a 15-minute field needs the three buckets before


def _path() -> Path:
    import db
    return db.db_path().parent / "market-history.db"


@contextmanager
def _conn():
    c = sqlite3.connect(_path(), timeout=10)
    try:
        c.execute("""CREATE TABLE IF NOT EXISTS outside (
            asset TEXT NOT NULL, field TEXT NOT NULL, ts INTEGER NOT NULL, value REAL NOT NULL,
            PRIMARY KEY (asset, field, ts))""")
        # Kraken Futures' five-minute buckets as they were read, one row a
        # bucket (ts = its start): 45 days of seven coins is 91,000 rows.
        c.execute(f"""CREATE TABLE IF NOT EXISTS futures_bars (
            asset TEXT NOT NULL, ts INTEGER NOT NULL, {', '.join(f'{k} REAL' for k in _BAR_COLS)},
            PRIMARY KEY (asset, ts)) WITHOUT ROWID""")
        c.execute(f"""CREATE TABLE IF NOT EXISTS kperp_bars (
            asset TEXT NOT NULL, ts INTEGER NOT NULL, {', '.join(f'{k} REAL' for k in _KP_COLS)},
            PRIMARY KEY (asset, ts)) WITHOUT ROWID""")
        yield c
        c.commit()
    finally:
        c.close()


def _held(asset: str, field: str, first: float, last: float) -> list[int]:
    with _conn() as c:
        return [r[0] for r in c.execute(
            "SELECT ts FROM outside WHERE asset = ? AND field = ? AND ts BETWEEN ? AND ? ORDER BY ts",
            (asset, field, int(first), int(last)))]


def _gaps(held: list[int], first: float, last: float) -> list[tuple[float, float]]:
    """Stretches of [first, last] with no payment on record for over two hours."""
    out, at = [], first
    for ts in [*held, last]:
        if ts - at > 2 * 3600.0:
            out.append((at, float(ts)))
        at = float(ts)
    return out


def _save(rows: list[tuple]) -> None:
    with _conn() as c:
        c.executemany("INSERT OR REPLACE INTO outside VALUES (?,?,?,?)", rows)


_TABLE_COLS = {"futures_bars": _BAR_COLS, "kperp_bars": _KP_COLS}


def _bar_span(asset: str, col: str, table: str = "futures_bars") -> tuple[Optional[int], Optional[int]]:
    """The oldest and newest bucket that holds this column."""
    assert col in _TABLE_COLS[table]
    with _conn() as c:
        lo, hi = c.execute(
            f"SELECT MIN(ts), MAX(ts) FROM {table} WHERE asset = ? AND {col} IS NOT NULL",
            (asset,)).fetchone()
    return lo, hi


def _save_bars(asset: str, bars: dict[int, dict], table: str = "futures_bars") -> None:
    """Each series fills its own columns of a bucket and leaves the others."""
    with _conn() as c:
        for ts, b in bars.items():
            cols = [k for k in _TABLE_COLS[table] if k in b]
            if not cols:
                continue
            c.execute(
                f"INSERT INTO {table} (asset, ts, {', '.join(cols)}) "
                f"VALUES (?, ?, {', '.join('?' * len(cols))}) ON CONFLICT(asset, ts) DO UPDATE SET "
                + ", ".join(f"{k} = excluded.{k}" for k in cols),
                (asset, int(ts), *(b[k] for k in cols)))


async def _download_funding(client: httpx.AsyncClient, asset: str, first: float, last: float,
                            allowed: Callable[[], bool]) -> int:
    saved = 0
    held = await asyncio.to_thread(_held, asset, "perpFundingAprPct", first - 3600.0, last)
    for start, end in _gaps(held, first - 3600.0, last):
        while start < end:
            while not allowed():
                await asyncio.sleep(1.0)
            r = await client.post(_HL_URL, json={
                "type": "fundingHistory", "coin": asset,
                "startTime": int(start * 1000), "endTime": int(end * 1000)})
            r.raise_for_status()
            rows = [(asset, "perpFundingAprPct", int(at / 1000.0), apr)
                    for x in (r.json() or []) if isinstance(x, dict)
                    for at, apr in [(_f(x.get("time")), apr_pct(x.get("fundingRate")))]
                    if at is not None and apr is not None]
            if not rows:
                break
            await asyncio.to_thread(_save, rows)
            saved += len(rows)
            newest = max(row[2] for row in rows)
            if len(rows) < _HIST_PAGE or newest <= start:
                break
            start = newest + 1.0
            await asyncio.sleep(_HIST_PACE_SEC)
        await asyncio.sleep(_HIST_PACE_SEC)
    return saved


async def _download_bars(client: httpx.AsyncClient, asset: str, first: float, last: float,
                         allowed: Callable[[], bool]) -> int:
    """One coin's buckets of [first, last], each series from where it stops.
    An answer holds 2,000 buckets (a week), so 45 days is 7 requests a series
    and about 300 for all seven coins, 2 MB in all (read 2026-12-27)."""
    saved = 0
    first = (int(first) // BAR_SEC) * BAR_SEC - _BAR_LOOKBACK
    closed_to = time.time() - BAR_LAG_SEC
    symbol = _KF_SYMBOL[asset]
    for series, cols in _KF_SERIES:
        try:
            lo, hi = await asyncio.to_thread(_bar_span, asset, cols[0])
            # Held from the start asked for: only what came after. Else all of
            # it again (a longer period was asked for than last time).
            start = float(first) if lo is None or lo > first + _BAR_LOOKBACK else float(max(first, hi - 2 * BAR_SEC))
            while start < last:
                while not allowed():
                    await asyncio.sleep(1.0)
                url, params = _kf_request(series, symbol, start, last)
                r = await client.get(url, params=params)
                r.raise_for_status()
                bars, more = parse_bars(series, r.json())
                # A bucket still running would be kept as if it were whole.
                bars = {ts: b for ts, b in bars.items() if ts + BAR_SEC <= closed_to}
                if not bars:
                    break
                await asyncio.to_thread(_save_bars, asset, bars)
                saved += len(bars)
                newest = max(bars)
                if not more or newest < start:
                    break
                start = float(newest + BAR_SEC)
                await asyncio.sleep(_HIST_PACE_SEC)
        except Exception as e:
            logger.info(f"outside data: {series} history of {asset} not downloaded: {e!r}")
        await asyncio.sleep(_HIST_PACE_SEC)
    return saved


async def _download_kperp(client: httpx.AsyncClient, asset: str, first: float, last: float,
                          allowed: Callable[[], bool]) -> int:
    """One coin's buckets of Kalshi's own perpetual. 45 days is 13 answers a
    coin, 367 KB each (read 2026-12-27): 33 MB for all seven the first time."""
    saved = 0
    first = (int(first) // BAR_SEC) * BAR_SEC - _BAR_LOOKBACK
    closed_to = time.time() - BAR_LAG_SEC
    lo, hi = await asyncio.to_thread(_bar_span, asset, "vol", "kperp_bars")
    start = first if lo is None or lo > first + _BAR_LOOKBACK else max(first, hi - 2 * BAR_SEC)
    # Less than a bucket left is nothing to ask for (and start past end is a 400).
    while start + BAR_SEC <= last:
        while not allowed():
            await asyncio.sleep(1.0)
        end = min(int(last), start + _KP_PAGE_MIN * 60)
        # Candles ENDING in [start_ts, end_ts]: one more minute gives a whole first bucket.
        r = await client.get(f"{_KP_URL}/{_KP_TICKER[asset]}/candlesticks", params={
            "start_ts": start + 60, "end_ts": end, "period_interval": 1})
        r.raise_for_status()
        bars = {ts: b for ts, b in parse_kperp(r.json()).items() if ts + BAR_SEC <= closed_to}
        if bars:
            await asyncio.to_thread(_save_bars, asset, bars, "kperp_bars")
            saved += len(bars)
        # A page that ended early is carried on from its last bucket; an empty
        # one (the perpetual did not exist yet) is stepped over.
        nxt = max(bars) + BAR_SEC if bars and max(bars) + BAR_SEC < end - BAR_SEC else end
        if nxt <= start:
            break
        start = nxt
        await asyncio.sleep(_HIST_PACE_SEC)
    return saved


async def download(client: httpx.AsyncClient, assets, first: float, last: float,
                   allowed: Callable[[], bool] = lambda: True) -> int:
    """Everything a test needs for [first, last] that is not held yet: the
    funding paid and the futures buckets. Returns how many rows were saved.
    Never raises: a market download that got its prices is not a failure
    because this did not answer."""
    saved = 0
    for asset in [a for a in assets if a in ASSETS]:
        try:
            saved += await _download_funding(client, asset, first, last, allowed)
        except Exception as e:
            logger.info(f"outside data: funding history of {asset} not downloaded: {e!r}")
        try:
            saved += await _download_bars(client, asset, first, last, allowed)
        except Exception as e:
            logger.info(f"outside data: futures history of {asset} not downloaded: {e!r}")
        try:
            saved += await _download_kperp(client, asset, first, last, allowed)
        except Exception as e:
            logger.info(f"outside data: Kalshi perp history of {asset} not downloaded: {e!r}")
    return saved


class History:
    """What downloaded history knew at a moment: `at(asset, epoch)`."""

    def __init__(self, series: dict[tuple[str, str], tuple[list[int], list[float]]],
                 bars: Optional[dict[str, dict[int, dict]]] = None,
                 kbars: Optional[dict[str, dict[int, dict]]] = None):
        self._s = series
        self._bars = bars or {}
        self._kbars = kbars or {}

    def __bool__(self) -> bool:
        return bool(self._s or self._bars or self._kbars)

    def at(self, asset: str, epoch: float) -> Optional[dict]:
        out = {}
        for (a, field), (times, vals) in self._s.items():
            if a != asset:
                continue
            i = bisect_right(times, epoch) - 1
            # A payment counts from the second it was made until the next one.
            if i >= 0 and epoch - times[i] <= _PAID_VALID_SEC:
                out[field] = vals[i]
        bars = self._bars.get(asset)
        if bars:
            out.update(fields_at(bars, epoch))
        kbars = self._kbars.get(asset)
        if kbars:
            out.update(fields_at(kbars, epoch, kperp_fields))
        return out or None


def history(assets, first: float, last: float) -> History:
    series: dict[tuple[str, str], tuple[list[int], list[float]]] = {}
    bars: dict[str, dict[int, dict]] = {}
    kbars: dict[str, dict[int, dict]] = {}
    if not _path().exists():
        return History(series)
    try:
        with _conn() as c:
            for asset in set(assets):
                for field, ts, value in c.execute(
                        "SELECT field, ts, value FROM outside WHERE asset = ? AND ts BETWEEN ? AND ? "
                        "ORDER BY ts", (asset, int(first - _PAID_VALID_SEC), int(last))):
                    times, vals = series.setdefault((asset, field), ([], []))
                    times.append(ts)
                    vals.append(value)
                for ts, *vals in c.execute(
                        f"SELECT ts, {', '.join(_BAR_COLS)} FROM futures_bars WHERE asset = ? "
                        "AND ts BETWEEN ? AND ?",
                        (asset, int(first - _BAR_LOOKBACK - 3 * BAR_SEC), int(last))):
                    bars.setdefault(asset, {})[ts] = {
                        k: v for k, v in zip(_BAR_COLS, vals) if v is not None}
                for ts, *vals in c.execute(
                        f"SELECT ts, {', '.join(_KP_COLS)} FROM kperp_bars WHERE asset = ? "
                        "AND ts BETWEEN ? AND ?",
                        (asset, int(first - _BAR_LOOKBACK - 3 * BAR_SEC), int(last))):
                    kbars.setdefault(asset, {})[ts] = {
                        k: v for k, v in zip(_KP_COLS, vals) if v is not None}
    except sqlite3.Error as e:
        logger.info(f"outside data: history not read: {e!r}")
    return History(series, bars, kbars)
