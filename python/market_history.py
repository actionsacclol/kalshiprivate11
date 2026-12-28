"""Finished 15-minute markets the user never recorded, downloaded on request.

A new user has nothing to backtest on for weeks. Kalshi publishes every finished
market with its result and its bid and ask for each minute (open, high, low,
close), and Coinbase the coin's price by the minute. Together that is what a
backtest needs, coarser than a recording and always labelled as such.

Two rules came out of comparing this with real recordings and real trades:

* The bot DECIDES on minute closes only. Offering it a minute's high and low as
  moments to buy at invents prices that never stood together.
* Orders FILL, and stops fire, on the path the minute took: open, low, high,
  close, with the low and the high themselves on it. Without it a resting
  order misses every dip inside a minute.

The same file keeps the prices around each signal of the main bot (`moment`):
older signals were saved without the price an order would have met.

Kept apart from what the user recorded, and never mixed with it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import zlib
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import httpx

import crypto15m
import crypto15m_record
import db
import indicators
import outside_data
import price_tape
import public_prints

logger = logging.getLogger("market_history")

MAX_DAYS = 45                  # older markets are one request each: days of waiting
_WINDOW = 900
_BLOCK = 9 * _WINDOW           # 7 coins x 135 minutes stays under Kalshi's 10,000 a request
_SETTLE_SEC = 900              # results take a few minutes
_WARMUP = 90                   # minutes of coin prices the live indicators use
_COIN_URL = "https://api.exchange.coinbase.com/products/{asset}-USD/candles"
_COIN_CHUNK = 300              # minutes, the most one answer holds
_COIN_PACE_SEC = 0.35
# Minutes left at which a downloaded market's strike counts as published: 14.5
# is 30 seconds after the open. It was 13.0 ("about two minutes in"), so a test
# on history had no strike, move or model for the first two of fifteen minutes
# while the running bot has them after seconds. Measured, never later than 18 s:
#   * the app's own recordings, 77 markets over 11 quarter-hours (2026-12-24/25,
#     one tick about every 25 s): of 21 ticks in the first 20 s, 5 had no
#     strike yet, the latest 15.6 s in; all 446 ticks from 20 s to 3 minutes
#     had Kalshi's.
#   * the public market list read twice a second at the 10:45 UTC open of
#     2026-12-25, all seven coins: six had it by 8 to 12 s, BNB at 17.9 s
#     (17.4 s was the last read without it).
#   * three single markets timed by hand the same morning: 3.3, 6.1 and 7.2 s.
# 30 s leaves a margin over the slowest seen. It is a few openings on two days,
# not a bound: measure again before going lower.
_STRIKE_AFTER_MIN = 14.5

_COLS = {"macd": "macd", "macdSignal": "macd_signal", "macdHist": "macd_hist",
         "macdCross": "macd_cross", "rsi": "rsi", "sigma1m": "sigma1m", "vwap1h": "vwap1h",
         "ema12": "ema12", "sma20": "sma20", "sma50": "sma50",
         "priceVsVwapPct": "price_vs_vwap_pct", "ema12VsSma20Pct": "ema12_vs_sma20_pct",
         "ema1VsSma5Pct": "ema1_vs_sma5_pct", "velocity1mPct": "velocity1m_pct",
         "change5mPct": "change5m_pct", "change15mPct": "change15m_pct"}


# ───────── storage ──────────────────────────────────────────────────────────

def path() -> Path:
    return db.db_path().parent / "market-history.db"


@contextmanager
def _conn():
    c = sqlite3.connect(path(), timeout=10)
    try:
        c.execute("""CREATE TABLE IF NOT EXISTS market (
            ticker TEXT PRIMARY KEY, asset TEXT NOT NULL, close INTEGER NOT NULL,
            up_won INTEGER NOT NULL, strike REAL, data BLOB NOT NULL)""")
        c.execute("CREATE INDEX IF NOT EXISTS market_close ON market(close)")
        c.execute("""CREATE TABLE IF NOT EXISTS moment (
            ticker TEXT NOT NULL, minute INTEGER NOT NULL, data BLOB NOT NULL,
            PRIMARY KEY (ticker, minute))""")
        yield c
        c.commit()
    finally:
        c.close()


def _save(rows: list[tuple]) -> None:
    with _conn() as c:
        c.executemany("INSERT OR REPLACE INTO market VALUES (?,?,?,?,?,?)", rows)


def _have(since: float) -> set[str]:
    if not path().exists():
        return set()
    with _conn() as c:
        return {r[0] for r in c.execute("SELECT ticker FROM market WHERE close >= ?", (since,))}


def markets(since_days: int, assets=None) -> list[dict]:
    """Downloaded markets in the order they closed, shaped like
    replay._settled_markets."""
    if not path().exists():
        return []
    with _conn() as c:
        rows = c.execute("SELECT ticker, asset, close, up_won, strike FROM market "
                         "WHERE close >= ? ORDER BY close, ticker",
                         (time.time() - since_days * 86400,)).fetchall()
    return [{"ticker": t, "asset": a, "close": float(c), "up_won": u, "strike": s,
             "close_time": _iso(c)} for t, a, c, u, s in rows if assets is None or a in assets]


def load(part: list[dict], prints: bool = False
         ) -> tuple[dict[str, list[dict]], dict[str, price_tape.Tape]]:
    """(rows the bot decides on, the path its orders meet) for these markets.

    `prints=True`: each tape also carries the market's real trades, where they
    were downloaded (the "trades" download below, or the background download
    of a market this app recorded too: one store, price_tape.load_prints).
    `tape.prints_complete_from_ms` then says from which millisecond the list
    is Kalshi's whole one (0: the whole market) and is None for a market
    without a downloaded list; `tape.trades(a, b)` reads them, and
    first_fill() and rest() use them as they do on a recording. Off unless
    asked: replay.HISTORY_CHECK's figures were measured on the minute path
    alone, and with trades on the tape a waiting order fills differently."""
    rows, tapes = {}, {}
    by = {m["ticker"]: m for m in part}
    traded = price_tape.load_prints(by) if prints else {}
    # Funding paid on each coin's perp, downloaded with the markets.
    closes = [m["close"] for m in part] or [0.0]
    outside = outside_data.history({m["asset"] for m in part}, min(closes) - _WINDOW, max(closes))
    with _conn() as c:
        for ticker, data in c.execute(
                f"SELECT ticker, data FROM market WHERE ticker IN ({','.join('?' * len(by))})", (*by,)):
            minutes = json.loads(zlib.decompress(data))
            if minutes:
                rows[ticker] = [_row(by[ticker], m, outside) for m in minutes]
                trades, whole_from = traded.get(ticker, ([], None))
                # Trades the live feed happened to record (no downloaded list)
                # are left out: with holes nobody can see, they would pass for
                # "nothing traded here" on a market called history.
                tapes[ticker] = price_tape.Tape(
                    _walk(minutes), trades if whole_from is not None else [],
                    source="history", prints_from_ms=whole_from)
    return rows, tapes


# A coin is named in the result once this share of its minutes has no current price.
_GAP_SHARE = 0.03


def count_coin_gaps(by_window: dict[str, list[dict]], tally: dict[str, list[int]]) -> None:
    """Add to `tally` {coin: [minutes with no current coin price, minutes]} for
    rows from load(). Coinbase lists no candle for a minute nobody traded in,
    which is one BNB minute in eight."""
    for rows in by_window.values():
        for r in rows:
            t = tally.setdefault(r.get("asset") or "?", [0, 0])
            t[0] += r.get("spot") is None or bool(r.get("spot_age_min"))
            t[1] += 1


def coin_gap_caveat(tally: dict[str, list[int]]) -> Optional[str]:
    """One sentence naming the coins whose downloaded coin price is patchy."""
    thin = [f"{a} {gaps / n:.0%}" for a, (gaps, n) in sorted(tally.items())
            if n and gaps / n >= _GAP_SHARE]
    if not thin:
        return None
    return (f"No current coin price for part of the downloaded minutes: {', '.join(thin)}. Coinbase lists no "
            "trade there, so the move from the strike, the trend values and the model are missing or a "
            "minute old in those minutes, and the minimum-move check lets them through unmeasured. "
            "Trust results for these coins less.")


# The fields worked out from one-minute coin candles: the trend values, and the
# model and edge that use sigma1m.
_CANDLE_FIELDS = frozenset(_COLS) | {"modelProb", "edgeNetCents"}


def indicator_source_caveat(fields=None) -> Optional[str]:
    """What a result on downloaded history must say about its trend values:
    they are not from the source the running bot uses.

    Here they come from Coinbase's SPOT candles (_COIN_URL); live they come
    from Hyperliquid's PERPETUAL candles (crypto15m._fetch_closes). Same
    minute, same indicators.compute, measured twice on 2026-12-25 (live /
    here): DOGE sigma1m 7.3 / 11.6 and 8.9 / 12.5 bp, BNB 5.0 / 8.5 and
    7.1 / 9.7 bp, BNB RSI 68 / 57, priceVsVwapPct of opposite sign for DOGE
    and BNB; BTC and HYPE agreed both times. No result said so, and a rule on
    rsi or modelProb was tested on one set of numbers and run on another.

    `fields`: the names a rule or script read (ctx names, as in
    script_backtest.CTX_KEYS). None = not known, so the sentence is given;
    given and none of them from candles, there is nothing to say."""
    if fields is not None and not _CANDLE_FIELDS & set(fields):
        return None
    return ("The trend values in this data (RSI, MACD, the moving averages, and the 1-minute volatility "
            "behind modelProb) are worked out from Coinbase's spot price by the minute. The running bot "
            "works them out from Hyperliquid's perpetual-futures price. Compared on 2026-12-25 the two "
            "agreed for BTC and HYPE and differed for DOGE and BNB (DOGE's 1-minute volatility: 7 to 9 "
            "basis points live, 12 here), so a rule that reads them is tested on other numbers than it "
            "runs on. Trust such a result less, most of all for DOGE and BNB.")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ───────── from candles to what the replay reads ────────────────────────────
# One stored minute: [end, bid o,h,l,c, ask o,h,l,c, coin price, {indicators}],
# prices in deci-cents, None for a side nobody quoted.

def _price(candle: dict, side: str, key: str) -> Optional[int]:
    q = candle.get(side) or {}
    v = q.get(f"{key}_dollars", q.get(key))      # the archive leaves the suffix out
    px = round(float(v) * 1000) if v is not None else 0
    return px if 0 < px < 1000 else None


def _minutes(candles: list[dict], coin: dict[int, tuple[float, float]]) -> list[list]:
    out = []
    for c in sorted(candles, key=lambda c: int(c["end_period_ts"])):
        end = int(c["end_period_ts"])
        # Coinbase stamps a minute with its start, so these are all over by `end`.
        # It leaves out a minute nobody traded in. The price stood still there,
        # so the last close is carried into it with no volume: dropping the
        # minute stretched "the last 5 minutes" over more time than that.
        seen, last = [], None
        for t in range(end - _WARMUP * 60, end, 60):
            if t in coin:
                last = coin[t]
                seen.append(last)
            elif last is not None:
                seen.append((last[0], 0.0))
        # Minutes since Coinbase last traded: older than one, and it is no price.
        age = 0 if end - 60 in coin else 1 if end - 120 in coin else None
        ind = indicators.compute([p for p, _v in seen], [v for _p, v in seen]) if age is not None else {}
        kept = {col: ind[k] for k, col in _COLS.items() if ind.get(k) is not None}
        if age:
            kept["spot_age_min"] = age
        out.append([end, *(_price(c, s, k) for s in ("yes_bid", "yes_ask")
                           for k in ("open", "high", "low", "close")),
                    seen[-1][0] if age is not None else None, kept])
    return out


def _row(market: dict, m: list, outside: Optional[outside_data.History] = None) -> dict:
    """The market at a minute's end, as a crypto15m_ticks row."""
    end, bid, ask, spot = m[0], m[4], m[8], m[9]
    bid, ask = (None if p is None else p / 1000.0 for p in (bid, ask))
    left = (market["close"] - end) / 60.0
    strike = market["strike"] if left <= _STRIKE_AFTER_MIN else None
    moved = (spot - strike) / strike if spot and strike else None
    model = crypto15m.settlement_up_prob(spot, strike, m[10].get("sigma1m"), left)
    no_ask = None if bid is None else round(1.0 - bid, 4)
    return {**dict.fromkeys(_COLS.values()), **m[10],
            "ticker": market["ticker"], "asset": market["asset"],
            "observed_at": price_tape._second(end), "observed_ms": end * 1000,
            "mins_left": round(left, 2), "yes_bid": bid, "yes_ask": ask, "no_ask": no_ask,
            "up_prob": None if bid is None and ask is None else round(crypto15m._mid_up(bid or 0, ask or 0, 0), 4),
            "spot": spot, "strike": strike, "strike_unknown": strike is None,
            "delta_signed_pct": moved, "delta_pct": None if moved is None else abs(moved),
            "model_prob": model, "edge_net_cents": crypto15m.model_edge_net_cents(model, ask, no_ask),
            "ext": outside.at(market["asset"], end) if outside else None,
            "up_won": market["up_won"], "sig_close": market["close_time"], "sig_strike": market["strike"]}


_STEPS = 4                     # quotes from one corner of a minute to the next


def _walk(minutes: list[list]) -> list[list]:
    """Thirteen quotes a minute along open, low, high, close, evenly spaced, the
    last one at the minute's end. Which extreme came first is not published:
    the one further from the close is taken.

    The open, the low, the high and the close are on it as Kalshi stored them.
    Twelve even steps used to pass between the low and the high without touching
    either: a resting order at the minute's low never filled (one in four of the
    orders reported unfilled), and a close was lost when the corner before it was
    empty. The close is what the bot decides on, so it is never worked out.

    A stop sells at the point where it is first seen breached, which between two
    corners is a price nobody quoted. Selling at the worse of that point and the
    next corner was measured against real trades and is further from them: see
    replay.HISTORY_CHECK before changing it."""
    out = []
    n = 3 * _STEPS + 1
    for m in minutes:
        legs = []
        falling = (m[4] or 0) < (m[1] or 0)
        for o, h, l, c in (m[1:5], m[5:9]):
            legs.append((o, h, l, c) if falling else (o, l, h, c))
        start = (m[0] - 60) * 1000
        for i in range(n):
            leg, step = divmod(i, _STEPS)
            px = []
            for side in legs:
                a = side[leg]
                if step:                 # between two corners: both must be known
                    b = side[leg + 1]
                    a = None if a is None or b is None else round(a + (b - a) * step / _STEPS)
                px.append(a)
            out.append([start + round(60_000 * (i + 1) / n), *px])
    return out


# ───────── the download ─────────────────────────────────────────────────────

# `requests` and `downloaded` (bytes on the wire): what the running download,
# or the last one, has used so far.
_state: dict = {"running": False, "kind": None, "done": 0, "total": 0, "message": None,
                "requests": 0, "downloaded": 0}
_task: Optional[asyncio.Task] = None


def _count(n: int) -> None:
    """One answer of `n` bytes for the download the user clicked. Counted here
    and not against the background worker's daily allowance (public_prints)."""
    _state["requests"] += 1
    _state["downloaded"] += n


def status() -> dict:
    n = first = last = moments = None
    size = 0
    if path().exists():
        with _conn() as c:
            n, first, last = c.execute("SELECT COUNT(*), MIN(close), MAX(close) FROM market").fetchone()
            moments = c.execute("SELECT COUNT(*) FROM moment").fetchone()[0]
        size = path().stat().st_size
    return {**_state, "markets": n or 0, "moments": moments or 0, "from": _iso(first) if first else None,
            "to": _iso(last) if last else None, "bytes": size,
            "trades": _trades_held(), "tradeCostPerDay": TRADE_COST_PER_DAY,
            "tradeSecPerRequest": _TRADE_PACE_SEC + _TRADE_ANSWER_SEC, "maxTradeDays": MAX_TRADE_DAYS}


def _begin(kind: str, job: Callable) -> dict:
    """One download at a time: they share Kalshi's request budget."""
    global _task
    if _task is None or _task.done():
        _state.update(running=True, kind=kind, done=0, total=0, message=None,
                      requests=0, downloaded=0)
        _task = asyncio.create_task(_run(job))
    return status()


def start(days: int, allowed: Callable[[], bool]) -> dict:
    days = max(1, min(MAX_DAYS, int(days)))
    return _begin("markets", lambda client: _download(client, days, allowed))


def start_trades(days: int, allowed: Callable[[], bool], assets=None) -> dict:
    """Every trade of the downloaded markets of the last `days` days (at most
    MAX_TRADE_DAYS), for `assets` (None: every coin). The markets themselves
    must be downloaded first (start)."""
    days = max(1, min(MAX_TRADE_DAYS, int(days)))
    return _begin("trades", lambda client: _download_trades(client, days, allowed, assets))


def start_moments(wanted: list, allowed: Callable[[], bool]) -> dict:
    """`wanted`: [(ticker, epoch seconds)] the main bot would have traded at."""
    return _begin("moments", lambda client: _download_moments(client, wanted, allowed))


async def stop() -> dict:
    if _task is not None and not _task.done():
        _task.cancel()
        await asyncio.wait([_task])
        # A task cancelled before its first step never reaches its own clean-up.
        _state.update(running=False, message="Stopped. What was downloaded is kept.")
    return status()


async def _run(job: Callable) -> None:
    # The background download of trades waits while this one runs: together
    # they would send Kalshi twice the requests from one address.
    public_prints.foreground(True)
    try:
        client = await asyncio.to_thread(httpx.AsyncClient, timeout=20.0, headers={
            "Accept": "application/json", "User-Agent": "KryptTrader/1.0"})
        async with client:
            await job(client)
    except asyncio.CancelledError:
        _state["message"] = "Stopped. What was downloaded is kept."
        raise
    except (public_prints._GaveUp, httpx.HTTPError):
        _state["message"] = "The download was interrupted. Start it again to continue where it stopped."
    except (public_prints.Blocked, public_prints._Refused) as e:
        # Said as what it is. As "this market cannot be read", a download went
        # on asking for every market while Kalshi answered 403 to each.
        _state["message"] = f"Kalshi refused the request (HTTP {e.status}). Stopped. Try again later."
    except Exception as e:
        logger.warning(f"history download failed: {e!r}")
        _state["message"] = "The download failed. What was downloaded is kept."
    finally:
        _state["running"] = False
        public_prints.foreground(False)


async def _download(client: httpx.AsyncClient, days: int, allowed: Callable[[], bool]) -> None:
    now = time.time()
    raw = json.loads(await public_prints._get(client, "/historical/cutoff", {}, allowed, spent=_count))
    oldest = max(now - days * 86400,
                 datetime.fromisoformat(raw["market_settled_ts"].replace("Z", "+00:00")).timestamp() + _WINDOW)
    have = await asyncio.to_thread(_have, oldest)
    wanted: dict[int, list[tuple]] = {}
    for s in crypto15m.SERIES:
        params = {"series_ticker": s["series"], "status": "settled", "limit": 1000,
                  "min_close_ts": int(oldest), "max_close_ts": int(now - _SETTLE_SEC)}
        while True:
            page = json.loads(await public_prints._get(client, "/markets", params, allowed, spent=_count))
            for m in page.get("markets") or []:
                close = crypto15m._parse_close_epoch(m.get("close_time") or "")
                won = crypto15m_record._settled_up_won(m)
                if close and won is not None and m["ticker"] not in have:
                    wanted.setdefault(int(close) // _BLOCK, []).append(
                        (m["ticker"], s["asset"], int(close), int(won), crypto15m._market_strike(m)))
            if not page.get("cursor") or not page.get("markets"):
                break
            params["cursor"] = page["cursor"]
    _state["total"] = sum(map(len, wanted.values()))
    if outside_data.enabled():
        # The funding paid and the futures buckets over the whole period asked
        # for, markets already held included: about 45 small requests a coin
        # for 45 days the first time (25 s), a handful after. Never fails the
        # download (outside_data.download).
        await outside_data.download(client, crypto15m.ALL_ASSETS, oldest - _WINDOW, now, allowed)
    coins: OrderedDict = OrderedDict()
    for block in sorted(wanted, reverse=True):          # the newest first: it is what matters most
        rows = wanted[block]
        first, last = min(r[2] for r in rows) - _WINDOW, max(r[2] for r in rows)
        got, _ = await asyncio.gather(
            _candles(client, [r[0] for r in rows], first, last, allowed),
            _coins(client, sorted({r[1] for r in rows}), first - _WARMUP * 60, last, coins, allowed))
        await asyncio.to_thread(_store, rows, got, coins)
        _state["done"] += len(rows)
    _state["message"] = "Done."


async def _candles(client, tickers: list[str], first: int, last: int, allowed) -> dict:
    out: dict = {}
    for i in range(0, len(tickers), 70):
        page = json.loads(await public_prints._get(client, "/markets/candlesticks", {
            "market_tickers": ",".join(tickers[i:i + 70]), "start_ts": first, "end_ts": last,
            "period_interval": 1}, allowed, spent=_count))
        out.update({m["market_ticker"]: m.get("candlesticks") or [] for m in page["markets"]})
    return out


async def _coins(client, assets: list[str], first: int, last: int, cache: OrderedDict, allowed) -> None:
    """Coin prices by the minute into `cache`, {(asset, chunk): {start: (close, volume)}}."""
    step = _COIN_CHUNK * 60
    for asset in assets:
        for chunk in range(first // step, last // step + 1):
            if (asset, chunk) in cache:
                continue
            while not allowed():
                await asyncio.sleep(public_prints._HOLD_SEC)
            for attempt in range(5):
                r = await client.get(_COIN_URL.format(asset=asset), params={
                    "granularity": 60, "start": chunk * step, "end": (chunk + 1) * step - 60})
                if r.status_code != 429 and r.status_code < 500:
                    break
                await asyncio.sleep(2.0 * 2 ** attempt)
            r.raise_for_status()
            cache[asset, chunk] = {int(k[0]): (float(k[4]), float(k[5])) for k in r.json()}
            await asyncio.sleep(_COIN_PACE_SEC)
    while len(cache) > 6 * len(crypto15m.ALL_ASSETS):
        cache.popitem(last=False)


def _store(rows: list[tuple], got: dict, coins: dict) -> None:
    by_asset: dict[str, dict] = {}
    for (asset, _chunk), prices in list(coins.items()):
        by_asset.setdefault(asset, {}).update(prices)
    out = []
    for ticker, asset, close, won, strike in rows:
        candles = [c for c in got.get(ticker, []) if close - _WINDOW < int(c["end_period_ts"]) <= close]
        minutes = _minutes(candles, by_asset.get(asset, {}))
        # Stored even when empty, so it is not asked for again.
        out.append((ticker, asset, close, won, strike,
                    zlib.compress(json.dumps(minutes, separators=(",", ":")).encode())))
    _save(out)


# ───────── every trade of the downloaded markets ────────────────────────────
# A minute candle cannot say when inside the minute a waiting order was
# reached or a stop was hit. Kalshi's public trade list can, to the
# millisecond. It is far bigger than the candles, so it is its own download,
# for a few days, on the user's click only.
#
# Stored on the price tape (price_tape.save_prints), the same place the
# background download puts the trades of the markets this app recorded. So a
# market that is in both is fetched once, and a replay reads one thing:
# load(part, prints=True), or price_tape.load_prints(tickers).

# Requests and megabytes one day of markets costs, by coin. Counted on
# 2026-12-25: 18 markets read to their last trade (244 pages of 1,000 trades,
# about 26 KB each on the wire), then scaled by the contracts traded in each
# of the last 1,000 finished markets of every coin. The scaling is an
# estimate: trades per contract held within 1% between two BTC markets, and
# within a factor of two for the other coins. All seven: about 7,260 requests
# and 186 MB a day, so 45 days would be 327,000 requests and 8 GB. That is why
# this stops at MAX_TRADE_DAYS and the screen shows the cost before the click.
TRADE_COST_PER_DAY = {"BTC": [5070, 130.0], "ETH": [350, 9.0], "SOL": [455, 12.1],
                      "XRP": [445, 11.5], "DOGE": [385, 10.0], "HYPE": [355, 9.1],
                      "BNB": [190, 4.3]}
MAX_TRADE_DAYS = 7
# Faster than the background download (2 s): somebody is waiting for this one.
# A page costs a keyless caller 50 of 600 request tokens, which Kalshi's own
# headers showed coming back at about 200 a second; at one page a second the
# budget stayed at 540 to 550 through 244 pages. public_prints._get still
# waits 10 s whenever less than half is left, so the engine's own reads win.
_TRADE_PACE_SEC = 1.0
_TRADE_ANSWER_SEC = 0.09       # how long Kalshi took to answer a page (median 60 to 150 ms)


def trade_cost(days: int, assets=None) -> dict:
    """About what the trades of `days` days cost to download: requests,
    megabytes and minutes. An estimate (TRADE_COST_PER_DAY), not a promise."""
    coins = [a for a in TRADE_COST_PER_DAY if assets is None or a in assets]
    requests = days * sum(TRADE_COST_PER_DAY[a][0] for a in coins)
    return {"requests": requests,
            "megabytes": round(days * sum(TRADE_COST_PER_DAY[a][1] for a in coins), 1),
            "minutes": round(requests * (_TRADE_PACE_SEC + _TRADE_ANSWER_SEC) / 60.0, 1)}


_held: tuple = (None, None)     # (what it was worked out for, _trades_held's answer)


def _trades_held() -> dict:
    """{"markets", "from"}: how many downloaded markets have a downloaded list
    of their trades, and when the oldest of them closed. Worked out again when
    a download moves on, at most every 30 s: the screen asks every 2 s."""
    global _held
    key = (str(path()), _state["done"], _state["running"], int(time.monotonic() // 30))
    if _held[0] == key:
        return _held[1]
    out = {"markets": 0, "from": None}
    if path().exists():
        with _conn() as c:
            rows = c.execute("SELECT ticker, close FROM market WHERE close >= ?",
                             (time.time() - price_tape.KEEP_DAYS * 86400,)).fetchall()
        try:
            span = price_tape.prints_span([t for t, _c in rows])
        except sqlite3.Error as e:
            logger.debug(f"trades of downloaded markets not counted: {e}")
            span = {}
        closes = [c for t, c in rows if t in span]
        out = {"markets": len(closes), "from": _iso(min(closes)) if closes else None}
    _held = (key, out)
    return out


def _missing_trades(days: int, assets, now: float) -> tuple[list[tuple[str, float]], int, int]:
    """(downloaded markets of the last `days` days without their trades as
    (ticker, close), how many more the price tape has no room for, how many
    more gave nothing when asked within the last day). The newest first;
    inside a quarter-hour the costly coins last, so a download that is stopped
    early leaves the most markets finished.

    A market that gave nothing to store when it was asked within the last day
    (price_tape.note_no_prints) is left out: every click asked for each of
    those again.

    A full price tape drops trades first, the oldest first (price_tape.prune).
    What it would drop again is not fetched: the same rule as the background
    download, or a click would buy megabytes that are gone within the hour."""
    floor = public_prints.worth_keeping_from(now)
    found = [m for m in markets(days, assets) if m["close"] <= now - public_prints._SETTLE_SEC]
    found.sort(key=lambda m: (-m["close"], m["asset"] in public_prints.LAST_ASSETS, m["ticker"]))
    kept = [m for m in found if floor is not None and m["close"] >= floor]
    todo: list[tuple[str, float]] = []
    empty = 0
    for i in range(0, len(kept), 500):
        part = kept[i:i + 500]
        done = price_tape.prints_done(
            [m["ticker"] for m in part],
            {m["ticker"]: public_prints._since_ms(m["close"]) for m in part})
        none = price_tape.prints_none([m["ticker"] for m in part],
                                      (now - public_prints._RETRY_EMPTY_SEC) * 1000) - done
        empty += len(none)
        todo += [(m["ticker"], m["close"]) for m in part if m["ticker"] not in done | none]
    return todo, len(found) - len(kept), empty


async def _download_trades(client: httpx.AsyncClient, days: int, allowed: Callable[[], bool],
                           assets=None) -> None:
    """Resumable by construction: a market is stored when its list is whole
    and is not asked for again (price_tape.prints_done), so stopping loses at
    most the market under way."""
    todo, no_room, empty = await asyncio.to_thread(_missing_trades, days, assets, time.time())
    _state["total"] = len(todo)
    full = (" The price recording is full and would drop older trades again, so "
            f"{no_room} markets were left out.")
    if not todo:
        have = await asyncio.to_thread(markets, days, assets)
        _state["message"] = (
            "No downloaded markets in these days. Download the price history first." if not have
            else "Nothing was downloaded." + full if no_room
            else "Done. These markets already have their trades." if not empty
            else f"Done. These markets already have their trades, except {empty} for which Kalshi "
                 "listed none when it was asked in the last day.")
        return
    cutoff = await public_prints._read_cutoff(client, allowed, spent=_count)
    none = unread = 0
    refusals = public_prints.Refusals()
    for ticker, close in todo:
        try:
            saved = await public_prints.save_market(
                client, ticker, close, cutoff, allowed, spent=_count, pace=_TRADE_PACE_SEC)
            none += not saved
            refusals.ok()
        except public_prints._Refused as e:
            logger.debug(f"trades of {ticker} refused: {e}")
            unread += 1
            refusals.seen(e)               # the third in a row stops the download (_run says why)
        except ValueError as e:            # this market cannot be read; the next one can
            logger.debug(f"trades of {ticker} not read: {e}")
            unread += 1
            await asyncio.to_thread(price_tape.note_no_prints, ticker)
        _state["done"] += 1
    _state["message"] = "Done." + (
        f" For {none + unread} of {len(todo)} markets no trades were stored: Kalshi listed none, "
        "or the list could not be read." if none or unread else ""
    ) + (full if no_room else "")


# ───────── prices around one signal ─────────────────────────────────────────

_BEFORE_SEC, _AFTER_SEC = 60, 200      # the default order waits 90 seconds
KNOWN_SEC = _AFTER_SEC - 60            # known after any signal, whatever its second
_FRESH_SEC = 5.0                       # a trade this recent is the price


def missing_moments(wanted: list) -> list[tuple[str, float]]:
    """The newest first, one per market and minute, without what is stored."""
    have = set()
    if path().exists():
        with _conn() as c:
            have = {tuple(r) for r in c.execute("SELECT ticker, minute FROM moment")}
    out = {}
    for ticker, at in sorted(wanted, key=lambda w: -w[1]):
        key = (ticker, int(at) // 60)
        if key not in have:
            out.setdefault(key, (ticker, float(at)))
    return list(out.values())


async def _download_moments(client: httpx.AsyncClient, wanted: list, allowed: Callable[[], bool]) -> None:
    todo = await asyncio.to_thread(missing_moments, wanted)
    _state["total"] = len(todo)
    cutoff = await public_prints._read_cutoff(client, allowed) if todo else None
    refusals = public_prints.Refusals()
    for ticker, at in todo:
        try:
            data = await _moment(client, ticker, at, cutoff, allowed)
        except public_prints._Refused as e:
            logger.debug(f"prices for {ticker} refused: {e}")
            refusals.seen(e)               # the third in a row stops the download (_run says why)
        except ValueError as e:            # this market cannot be read; the next one can
            logger.debug(f"prices for {ticker} not read: {e}")
        else:
            refusals.ok()
            await asyncio.to_thread(_save_moment, ticker, at, data)
        _state["done"] += 1
    _state["message"] = "Done."


async def _moment(client, ticker: str, at: float, cutoff: Optional[float], allowed) -> dict:
    start = int(at) // 60 * 60
    span = {"start_ts": start - 60, "end_ts": start + _AFTER_SEC + 60, "period_interval": 1}
    candles = (await _candles(client, [ticker], span["start_ts"], span["end_ts"], allowed)).get(ticker)
    if not candles:
        raw = await public_prints._get(client, f"/historical/markets/{ticker}/candlesticks", span, allowed, spent=_count)
        candles = json.loads(raw).get("candlesticks") or []
    prints: dict = {}
    seen: set = set()
    for where in public_prints._tiers(at, cutoff):
        params = {"ticker": ticker, "limit": 1000, "min_ts": int(at) - _BEFORE_SEC,
                  "max_ts": int(at) + _AFTER_SEC}
        for _ in range(public_prints._MAX_PAGES):
            raw = await public_prints._get(client, where, params, allowed, spent=_count)
            params["cursor"] = public_prints._merge(raw, 0, seen, prints)
            if not params["cursor"]:
                break
    return {"minutes": [m[:9] for m in _minutes(candles, {})],
            "prints": [[*k, round(n, 2)] for k, n in sorted(prints.items())]}


def _save_moment(ticker: str, at: float, data: dict) -> None:
    with _conn() as c:
        c.execute("INSERT OR REPLACE INTO moment VALUES (?,?,?)",
                  (ticker, int(at) // 60, zlib.compress(json.dumps(data, separators=(",", ":")).encode())))


class Moment:
    """The market around one signal: what an order met on arrival, and whether
    anybody came to one that waited."""

    def __init__(self, data: dict) -> None:
        self.minutes, self.prints = data["minutes"], data["prints"]
        self.tape = price_tape.Tape(_walk(self.minutes), [list(p) for p in self.prints],
                                    source="history")

    def ask(self, side: str, at: float) -> Optional[float]:
        """What buying `side` cost at `at`, in dollars. The last buyer's price when
        that is seconds old, else between the two minute closes around it. Against
        real purchases this is 0.1c off at the median, 2c in one of ten."""
        yes = side == "yes"
        for ms, px, taker_yes, _n in reversed(self.prints):
            if ms / 1000.0 <= at and bool(taker_yes) == yes:
                if at - ms / 1000.0 <= _FRESH_SEC:
                    return (px if yes else 1000 - px) / 1000.0
                break
        return self._quote(8 if yes else 4, yes, at)

    def tenths(self) -> bool:
        """Does this market trade in tenths of a cent?"""
        return (any(p[1] % 10 for p in self.prints)
                or any(px % 10 for m in self.minutes for px in m[1:9] if px is not None))

    def came(self, side: str, limit_c: float, after: float, until: float, shown: float = 0) -> int:
        """Contracts others traded at `limit_c` or better for a buyer of `side`:
        what an order at that price would have been given. Sellers would have
        come to it; buyers took offers that were there for it too, apart from the
        first `shown`, which the order had already bought."""
        yes, sold, bought = side == "yes", 0.0, 0.0
        for ms, px, taker_yes, n in self.prints:
            if after < ms / 1000.0 <= until and (px if yes else 1000 - px) <= limit_c * 10 + 1e-6:
                if bool(taker_yes) == yes:
                    bought += n
                else:
                    sold += n
        return int(sold + max(0.0, bought - shown) + 1e-9)

    def bid(self, side: str, at: float) -> Optional[float]:
        """The best waiting bid for `side`: the other side's ask, seen from here."""
        other = self.ask("no" if side == "yes" else "yes", at)
        return None if other is None else round(1.0 - other, 4)

    def _quote(self, col: int, yes: bool, at: float) -> Optional[float]:
        before = [m for m in self.minutes if m[0] <= at]
        after = [m for m in self.minutes if m[0] > at]
        a = before[-1][col] if before and at - before[-1][0] < 60 else None
        b = after[0][col] if after and after[0][0] - at <= 60 else None
        if b is None:
            return None              # nobody was selling when the minute ended
        px = b if a is None else a + (b - a) * (at - before[-1][0]) / 60.0
        return (px if yes else 1000 - px) / 1000.0


def moments() -> Callable[[str, float], Optional[Moment]]:
    """(ticker, epoch) -> Moment, or None when it was not downloaded."""
    if not path().exists():
        return lambda _t, _at: None
    with _conn() as c:
        known = {(t, m): data for t, m, data in c.execute("SELECT ticker, minute, data FROM moment")}

    def get(ticker: str, at: float) -> Optional[Moment]:
        data = known.get((ticker, int(at) // 60))
        return None if data is None else Moment(json.loads(zlib.decompress(data)))
    return get
