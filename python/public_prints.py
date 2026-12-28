"""Kalshi's public trade list for finished 15-minute markets, in the background.

A resting order fills on a dip that the ~25s snapshots never show, and Paper has
no websocket to see it with. Kalshi publishes every trade of a finished market,
stamped to the microsecond, free and unsigned. This fetches them for the markets
this user recorded and hands them to price_tape, so old recordings and Paper
replay their fills on what really traded.

It shares the user's IP, and so Kalshi's public request budget, with the engine
that trades real money. That is why it is slow on purpose, has its own client,
and steps aside whenever the budget runs low.

What it costs, counted on 2026-12-25 (18 finished markets read to their last
trade, 244 pages; Kalshi sends a page of 1,000 trades as about 26 KB gzipped
and charges a keyless caller 50 of its 600 request tokens for it):

    BTC   56,331 trades in a market of median volume (57 pages, 1.5 MB), and
          100,378 in the busiest of ten days (101 pages, 2.6 MB). One trade
          per 100 contracts in both.
    ETH   2,900 to 11,500 trades (3 to 12 pages)
    SOL, XRP, DOGE, HYPE, BNB   1,600 to 13,100 trades (2 to 14 pages)

Scaled by the contracts traded in each of the last 1,000 markets of every coin
(an estimate, not a count), a day of all seven coins is about 7,260 pages and
186 MB, 70% of it BTC. That is more than this may spend (DAILY_REQUESTS,
DAILY_BYTES), so the order of the work decides what a busy recorder gets:
markets the user's bot, runners or scripts placed an order in, then the other
coins, then BTC, the newest first each time. Whatever is not fetched has no
trades and says so (price_tape.Tape.prints_from_ms).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import httpx

import crypto15m
import db
import kalshi_auth
import price_tape

logger = logging.getLogger("public_prints")

_BASE = "https://api.elections.kalshi.com/trade-api/v2"
_LIVE, _ARCHIVE = "/markets/trades", "/historical/trades"

# One BTC market costs as much as about fourteen of any other coin (see the
# counts above). It is fetched, but after the others. In line by time alone it
# would take 70% of the allowance, and a recorder that runs all day would be
# left with about half its quarter-hours covered for every coin and the other
# half for none.
LAST_ASSETS = frozenset({"BTC"})

# What the background download may spend, both ways of counting it. Bytes are
# what the user's line carries; requests are what Kalshi counts, and a day of
# small or empty answers stays far under the bytes while still being thousands
# of requests. Not a calendar day: the allowance comes back evenly over 24
# hours (see _spent). A counter that starts again at midnight UTC is used up
# by a recorder that runs all day within about 13 hours, and then the same
# hours of every day, the afternoon and evening UTC, would never get trades.
#
# These are a rate, not a cap on any 24 hours: a full allowance can be spent at
# once and a day's worth comes back while it is. Played through with this
# module's own functions and unlimited work, the first 24 hours after a start
# with nothing spent took 7,316 requests and about 210 MB, every day after
# that about 3,660 and 105 MB. A real cap with the same steady share would
# have to start empty, and then an evening's use would get a sixth of it.
DAILY_BYTES = 100 * 1024 * 1024
DAILY_REQUESTS = 4000
_PAGE_BYTES = 30 * 1024        # a full page of 1,000 trades on the wire, gzipped (measured 25 to 27 KB)
_PACE_SEC = 2.0
_LOW_BUDGET_PAUSE_SEC = 10.0   # under half of Kalshi's budget left: engine first
_MAX_WAIT_SEC = 300.0
_ATTEMPTS = 5
# Pages per market and list. The busiest BTC market of ten days took 101. A
# list that is still going here is kept as its newest part (Kalshi sends the
# newest trades first) and stored as starting there: see fetch_newest.
_MAX_PAGES = 120
_IDLE_SEC = 120.0
_HOLD_SEC = 5.0                # how often a paused download looks again
# A long market (BTC: two to four minutes of paging) must not keep a market
# the user just traded waiting behind a whole batch.
_REPLAN_SEC = 120.0
# The live tape writes a market's last rows up to two minutes after its close.
# Replacing its prints before that would leave those rows in twice.
_SETTLE_SEC = 300.0
_MARKET_SEC = 900.0            # how long a 15-minute market is open
# Markets nobody placed an order in are only fetched this far back. Without
# it, the first start with BTC included would go back through two months of
# BTC markets: about 300,000 requests from every installed copy.
_REACH_DAYS = 7
_BATCH = 20
# Kalshi moves trades to the archive around a cutoff date, and near it either
# list can be missing some.
_CUTOFF_MARGIN_SEC = 86400.0
_CUTOFF_TTL_SEC = 6 * 3600.0

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MS = timedelta(milliseconds=1)


class _GaveUp(Exception):
    """Kalshi could not be reached. Nothing is wrong with the market itself."""


class _Refused(ValueError):
    """Kalshi answered, and not with the data: any status but 200, 429 and
    5xx. A ValueError, as it was raised before it had a name, so whoever skips
    one unreadable market still does. `blocks`: it says something about this
    address or this request, not about the one market (a 404)."""

    def __init__(self, status: int, path: str) -> None:
        super().__init__(f"HTTP {status} from {path}")
        self.status = status
        self.blocks = status != 404


class Blocked(Exception):
    """REFUSALS_IN_A_ROW answers in a row were refusals: the download stops."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


# A refusal used to count as "this market cannot be read, the next one can".
# With Kalshi answering 403 to everything, a clicked download of 48 markets
# sent 49 requests and ended with "Done.", and a week of all coins would have
# sent about 4,700 into the block. Three in a row with no good answer between
# them is not one odd market.
REFUSALS_IN_A_ROW = 3
# How long the background download then leaves Kalshi alone.
_REFUSED_PAUSE_SEC = 6 * 3600.0
# A market that gave nothing to store is asked again after this long, not at
# every app start (price_tape.note_no_prints).
_RETRY_EMPTY_SEC = 86400.0


class Refusals:
    """Counts refusals in a row for one download. `seen(e)` raises Blocked on
    the REFUSALS_IN_A_ROW'th; `ok()` after any market that was answered."""

    def __init__(self) -> None:
        self.n = 0

    def ok(self) -> None:
        self.n = 0

    def seen(self, e: _Refused) -> None:
        if not e.blocks:
            return
        self.n += 1
        if self.n >= REFUSALS_IN_A_ROW:
            raise Blocked(e.status) from e


# ───────── requests ─────────────────────────────────────────────────────────

def _header(resp: httpx.Response, name: str) -> Optional[float]:
    try:
        v = float(resp.headers[name])
    except (KeyError, ValueError):
        return None
    return v if 0 <= v < float("inf") else None


def _backoff_sec(attempt: int, resp: Optional[httpx.Response] = None) -> float:
    """What Kalshi asked for, but never less than our own growing wait: its
    reset header can say 0.25s, which would hammer a budget we just emptied."""
    asked = None
    if resp is not None:
        asked = _header(resp, "retry-after")
        if asked is None:
            asked = _header(resp, "x-ratelimit-reset")
    return min(_MAX_WAIT_SEC, max(asked or 0.0, 5.0 * 2 ** attempt))


def _pace_sec(resp: httpx.Response, pace: Optional[float] = None) -> float:
    left, limit = _header(resp, "x-ratelimit-remaining"), _header(resp, "x-ratelimit-limit")
    low = left is not None and limit is not None and left < limit / 2
    return _LOW_BUDGET_PAUSE_SEC if low else _PACE_SEC if pace is None else pace


async def _get(client: httpx.AsyncClient, path: str, params: dict,
               allowed: Callable[[], bool], spent: Optional[Callable[[int], None]] = None,
               pace: Optional[float] = None) -> bytes:
    """One answer from Kalshi. `spent`: who counts its bytes. The background
    worker's daily allowance by default; a download the user clicked counts
    its own (market_history), or a week of clicked history would leave the
    worker waiting for days. `pace`: seconds to wait after it, _PACE_SEC by
    default; the wait for a low budget is never shortened."""
    for attempt in range(_ATTEMPTS):
        while not allowed():
            await asyncio.sleep(_HOLD_SEC)
        try:
            resp = await client.get(_BASE + path, params=params)
        except httpx.TransportError:
            await asyncio.sleep(_backoff_sec(attempt))
            continue
        (spent or _add_spent)(resp.num_bytes_downloaded)
        if resp.status_code == 429 or resp.status_code >= 500:
            await asyncio.sleep(_backoff_sec(attempt, resp))
            continue
        await asyncio.sleep(_pace_sec(resp, pace))
        if resp.status_code != 200:
            raise _Refused(resp.status_code, path)
        return resp.content
    raise _GaveUp(path)


# ───────── one market ───────────────────────────────────────────────────────

def _merge(raw: bytes, since_ms: int, seen: set, into: dict) -> str:
    """Add one page to `into` and return the next cursor. Trades of the same
    millisecond, price and side become one: a replay cannot tell them apart, and
    one large order can print hundreds of them. Raises on a trade it cannot
    read, because a list with a hole in it must not be stored as complete."""
    page = json.loads(raw)
    for t in page["trades"] or []:
        if t["trade_id"] in seen:
            continue
        seen.add(t["trade_id"])
        # A block trade is negotiated off the book: it fills no resting order.
        if t.get("is_block_trade"):
            continue
        side = t.get("taker_side") or t.get("taker_outcome_side")
        if side not in ("yes", "no"):
            raise ValueError(f"unknown taker side {side!r}")
        ms = (datetime.fromisoformat(t["created_time"]) - _EPOCH) // _MS
        px = round(float(t["yes_price_dollars"]) * 1000)
        if ms < since_ms or not 0 < px < 1000:
            continue
        key = (ms, px, 1 if side == "yes" else 0)
        into[key] = into.get(key, 0.0) + float(t["count_fp"])
    return page.get("cursor") or ""


def _tiers(close: float, cutoff: Optional[float]) -> list[str]:
    if cutoff is None or abs(close - cutoff) < _CUTOFF_MARGIN_SEC:
        return [_LIVE, _ARCHIVE]
    return [_LIVE] if close > cutoff else [_ARCHIVE]


async def _read_all(client: httpx.AsyncClient, path: str, ticker: str, since_ms: int,
                    seen: set, into: dict, allowed: Callable[[], bool], **how) -> bool:
    """Page one list to its end. False when it was still going at _MAX_PAGES.
    `how`: `spent` and `pace` for _get."""
    params = {"ticker": ticker, "limit": 1000, "min_ts": since_ms // 1000}
    for _ in range(_MAX_PAGES):
        raw = await _get(client, path, params, allowed, **how)
        # A page is ~300 KB of JSON: off the loop, which is the stop-loss timer.
        cursor = await asyncio.to_thread(_merge, raw, since_ms, seen, into)
        if not cursor:
            return True
        params["cursor"] = cursor
    return False


async def fetch_newest(client: httpx.AsyncClient, ticker: str, close: float, since_ms: int,
                       cutoff: Optional[float], allowed: Callable[[], bool],
                       **how) -> Optional[tuple[list[list], int, bool]]:
    """(prints, from_ms, cut): every print from `from_ms` to the close.

    `from_ms` is `since_ms` when the list ended by itself. A list still going
    at _MAX_PAGES is cut: Kalshi sends the newest trades first, so what was
    read is the END of the market, whole from just after the oldest trade
    read. That trade's own millisecond is given up, because trades of one
    millisecond can lie on both sides of a page break. Thrown away, as a list
    that did not end was before BTC was fetched, it would be paid for in full
    and asked for again at every app start.

    None when the list was empty, so whatever the live feed recorded is kept.
    Also None when a list is cut within a day of Kalshi's archive date: there
    either list can be missing trades and only the two together are whole,
    and a part of one of them cannot say from where."""
    into: dict = {}
    seen: set = set()
    expected = _tiers(close, cutoff)
    for path in expected + [p for p in (_LIVE, _ARCHIVE) if p not in expected]:
        if into and path not in expected:
            break              # the other list is only asked when this one was empty
        if not await _read_all(client, path, ticker, since_ms, seen, into, allowed, **how):
            if len(expected) > 1 or not into:
                return None
            from_ms = min(key[0] for key in into) + 1
            part = [[*key, round(n, 2)] for key, n in sorted(into.items()) if key[0] >= from_ms]
            return (part, from_ms, True) if part else None
    prints = [[*key, round(n, 2)] for key, n in sorted(into.items())]
    return (prints, since_ms, False) if prints else None


async def fetch(client: httpx.AsyncClient, ticker: str, close: float, since_ms: int,
                cutoff: Optional[float], allowed: Callable[[], bool]) -> Optional[list[list]]:
    """Every print from `since_ms` to the close, or None when the list was
    empty or did not end within the page cap: for callers that can only use a
    whole list."""
    got = await fetch_newest(client, ticker, close, since_ms, cutoff, allowed)
    return None if got is None or got[2] else got[0]


async def _read_cutoff(client: httpx.AsyncClient, allowed: Callable[[], bool],
                       **how) -> Optional[float]:
    raw = await _get(client, "/historical/cutoff", {}, allowed, **how)
    try:
        return datetime.fromisoformat(json.loads(raw)["trades_created_ts"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None            # unknown: both lists are asked


# ───────── what is left to fetch ────────────────────────────────────────────

def worth_keeping_from(now: float) -> Optional[float]:
    """Markets that closed before this (epoch seconds) are not worth fetching:
    the tape would not keep their trades. None when it keeps none at all."""
    oldest = now - (price_tape.KEEP_DAYS - 1) * 86400
    tape = price_tape.status()
    # Full by prune's own count: with small rows the bytes alone stay under it.
    if (tape.get("counted") or tape["bytes"] or 0) > 0.9 * price_tape.MAX_BYTES:
        # A full tape drops prints first, the oldest first, and a market whose
        # prints were dropped counts as not downloaded again. Anything older
        # than the prints it still holds, or than the newest ones it dropped,
        # would be deleted and downloaded again, on the request budget the
        # live orders share. When it dropped them all there was no "still
        # holds" to go by, and every market was fetched again at each app start.
        dropped = price_tape.prints_floor_ms()
        if dropped == math.inf:
            return None        # no prints fit at all: a download would not last the hour
        kept = price_tape.oldest_prints_ms()
        if kept is not None:
            oldest = max(oldest, kept / 1000.0)
        if dropped is not None:
            # A market that was open when those prints began is as old as they are.
            oldest = max(oldest, dropped / 1000.0 + _MARKET_SEC)
    return oldest


def _ordered(conn, since_iso: str) -> set[str]:
    """Markets the user's bot, a runner or a script placed a 15m order in, on
    paper or for real: all of them are rows of crypto15m_positions. Their
    trades are what the reality check and the user's own results are judged
    on, so they are fetched first. Empty when the table cannot be read: then
    the order of work is by time alone, which is no reason to stop."""
    try:
        return {r[0] for r in conn.execute(
            "SELECT DISTINCT ticker FROM crypto15m_positions WHERE close_time > ?", (since_iso,))}
    except Exception as e:
        logger.debug(f"public prints: own orders not read: {e}")
        return set()


def _todo(tried: set, now: float) -> list[tuple[str, float]]:
    """The next recorded markets without their trades, as (ticker, close):
    those with an order of the user's first, then the other coins, then
    LAST_ASSETS, the newest first each time."""
    oldest = worth_keeping_from(now)
    if oldest is None:
        return []
    iso = [datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
           for t in (oldest, now - _SETTLE_SEC)]
    with db.get_db() as conn:
        rows = conn.execute(
            """SELECT s.ticker, s.asset, s.close_time FROM crypto15m_signals s
               WHERE s.kalshi_env = ? AND s.close_time > ? AND s.close_time < ?
                 AND EXISTS (SELECT 1 FROM crypto15m_ticks t WHERE t.ticker = s.ticker)
               ORDER BY s.close_time DESC""", (kalshi_auth.PRODUCTION, *iso)).fetchall()
        mine = _ordered(conn, iso[0])
    reach = now - _REACH_DAYS * 86400
    wanted = []
    for r in rows:
        close = crypto15m._parse_close_epoch(r["close_time"])
        if r["ticker"] in tried or close is None:
            continue
        own = r["ticker"] in mine
        if own or close >= reach:
            wanted.append((not own, not own and r["asset"] in LAST_ASSETS, -close, r["ticker"]))
    wanted.sort()
    out: list[tuple[str, float]] = []
    for i in range(0, len(wanted), 500):
        part = [(w[3], -w[2]) for w in wanted[i:i + 500]]
        done = price_tape.prints_done([t for t, _c in part], {t: _since_ms(c) for t, c in part})
        tried |= done          # complete stays complete: never ask again
        # Asked within the last day and nothing to store: not again yet.
        done |= price_tape.prints_none([t for t, _c in part], (now - _RETRY_EMPTY_SEC) * 1000)
        out += [w for w in part if w[0] not in done]
        if len(out) >= _BATCH:
            break
    return out[:_BATCH]


def _since_ms(close: float) -> int:
    """Where a market's trades are wanted from: its whole quarter-hour. Only
    the last 8 minutes used to be fetched, the default entry window, and an
    order a script or a longer window placed earlier had no trades to rest on."""
    return int((close - _MARKET_SEC) * 1000)


# ───────── daily download limit ─────────────────────────────────────────────

# {"at", "bytes", "requests"}: what was spent and has not come back yet, as of
# `at` (epoch seconds). It comes back evenly, a full day's allowance in 24
# hours, so somebody who opens the app for an evening has the whole of it and
# a recorder that never stops gets a steady share around the clock. On disk so
# a restart keeps it.
_spent: dict = {}
_DAY_SEC = 86400.0


def _spent_path():
    return db.db_path().parent / "public-prints.json"


def _now() -> float:
    return time.time()


def _settle() -> None:
    """Bring `_spent` up to now: give back what the time since `at` allows."""
    now = _now()
    back = max(0.0, now - float(_spent.get("at") or now)) / _DAY_SEC
    _spent.update(at=now,
                  bytes=max(0.0, float(_spent.get("bytes") or 0) - back * DAILY_BYTES),
                  requests=max(0.0, float(_spent.get("requests") or 0) - back * DAILY_REQUESTS))


def _sane(v, most: float) -> float:
    """A count read from the file, as a number between 0 and `most`. A file
    holding NaN loaded as NaN, and NaN plus anything is never over the limit:
    the allowance was off from then on and was saved back as NaN."""
    v = float(v or 0)
    if not math.isfinite(v):
        raise ValueError("not a number")
    return min(max(v, 0.0), most)


def _load_spent() -> None:
    try:
        raw = json.loads(_spent_path().read_text(encoding="utf-8"))
        now = _now()
        if "at" in raw:
            # A time in the future would hold the count back until then.
            _spent.update(at=min(_sane(raw["at"], math.inf), now), bytes=_sane(raw["bytes"], DAILY_BYTES),
                          requests=_sane(raw.get("requests"), DAILY_REQUESTS))
        elif raw["day"] == datetime.now(timezone.utc).strftime("%Y-%m-%d"):
            # Written by a version that counted per calendar day: what it had
            # spent today still counts, from now.
            _spent.update(at=now, bytes=_sane(raw["bytes"], DAILY_BYTES), requests=0.0)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass


def _save_spent() -> None:
    try:
        _spent_path().write_text(json.dumps(_spent), encoding="utf-8")
    except OSError as e:
        logger.debug(f"download count not saved: {e}")


def _add_spent(n: int) -> None:
    """One answer of `n` bytes."""
    _settle()
    _spent["bytes"] += n
    _spent["requests"] += 1


def _over_limit() -> bool:
    """No room for another page. A market that was started is finished all the
    same (at most _MAX_PAGES), and that is paid back before the next one."""
    _settle()
    return (_spent["bytes"] + _PAGE_BYTES > DAILY_BYTES
            or _spent["requests"] + 1 > DAILY_REQUESTS)


# Downloads the user clicked (market_history) that are running now. The worker
# waits for them: two downloads at once would double what Kalshi sees from
# this address, and the clicked one is the one somebody is waiting for.
_foreground = 0


def foreground(running: bool) -> None:
    global _foreground
    _foreground = max(0, _foreground + (1 if running else -1))


# ───────── the worker ───────────────────────────────────────────────────────

async def save_market(client: httpx.AsyncClient, ticker: str, close: float,
                      cutoff: Optional[float], allowed: Callable[[], bool], **how) -> bool:
    """Fetch one finished market's trades for its whole quarter-hour and store
    them on the price tape. False when Kalshi listed none. Also used by the
    history download (market_history), so both write the one store a replay
    reads. `how`: `spent` and `pace` for _get."""
    got = await fetch_newest(client, ticker, close, _since_ms(close), cutoff, allowed, **how)
    if got is None:
        await asyncio.to_thread(price_tape.note_no_prints, ticker)
        return False
    prints, from_ms, cut = got
    # `cut` only when it is: the stored row then says the list starts where the
    # page cap stopped it, and nobody takes it for the whole market.
    await asyncio.to_thread(price_tape.save_prints, ticker, prints, True, from_ms,
                            **({"cut": True} if cut else {}))
    return True


async def run_worker(should_run: Callable[[], bool],
                     get_cfg: Optional[Callable[[], dict]] = None) -> None:
    """Runs until cancelled and never raises. `get_cfg` is no longer read: it
    said how long the user's entry window is, and the whole market is fetched
    now. Kept so a caller that still passes it keeps working."""
    def allowed() -> bool:
        try:
            return not _foreground and bool(should_run())
        except Exception:
            return False

    client: Optional[httpx.AsyncClient] = None
    cutoff, cutoff_at = None, None
    # One go per market and app start: a market that cannot be read or saved
    # must not be downloaded over and over.
    tried: set[str] = set()
    refusals = Refusals()
    resume_at = 0.0            # monotonic: no request before this, after Kalshi refused
    try:
        while True:
            try:
                if client is None:
                    await asyncio.to_thread(_load_spent)
                    # In a thread: loading the certificates takes a while.
                    client = await asyncio.to_thread(
                        httpx.AsyncClient, timeout=20.0,
                        headers={"Accept": "application/json", "User-Agent": "KryptTrader/1.0"})
                work = []
                if allowed() and not _over_limit() and time.monotonic() >= resume_at:
                    work = await asyncio.to_thread(_todo, tried, time.time())
                if not work:
                    await asyncio.sleep(_IDLE_SEC)
                    continue
                if cutoff_at is None or time.monotonic() - cutoff_at > _CUTOFF_TTL_SEC:
                    cutoff = await _read_cutoff(client, allowed)
                    cutoff_at = time.monotonic()
                planned = time.monotonic()
                for ticker, close in work:
                    if _over_limit():
                        break
                    try:
                        await save_market(client, ticker, close, cutoff, allowed)
                        refusals.ok()
                    except _GaveUp:
                        raise
                    except _Refused as e:
                        logger.debug(f"public prints for {ticker} refused: {e}")
                        refusals.seen(e)
                    except (ValueError, KeyError, TypeError) as e:
                        # The list cannot be read: asking again tomorrow is soon enough.
                        logger.debug(f"public prints for {ticker} not read: {e}")
                        await asyncio.to_thread(price_tape.note_no_prints, ticker)
                    except Exception as e:
                        logger.debug(f"public prints for {ticker} not saved: {e}")
                    tried.add(ticker)
                    await asyncio.to_thread(_save_spent)
                    if time.monotonic() - planned > _REPLAN_SEC:
                        break      # look again: an order may have been placed meanwhile
            except (Blocked, _Refused) as e:
                # Also the archive date's own request, which every round begins
                # with: refused, it was sent again every two minutes for good.
                if isinstance(e, _Refused):
                    try:
                        refusals.seen(e)
                    except Blocked as blocked:
                        e = blocked
                if isinstance(e, Blocked):
                    resume_at = time.monotonic() + _REFUSED_PAUSE_SEC
                    refusals.ok()
                    logger.info(f"public prints: Kalshi refused the request ({e}); no more for "
                                f"{_REFUSED_PAUSE_SEC / 3600:.0f} hours")
                await asyncio.sleep(_IDLE_SEC)
            except Exception as e:
                logger.debug(f"public prints paused: {e!r}")
                await asyncio.sleep(_IDLE_SEC)
    finally:
        if client is not None:
            await client.aclose()
