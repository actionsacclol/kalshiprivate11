"""Millisecond price tape for the 15-minute crypto markets.

crypto15m_ticks is a snapshot every ~25s. A resting bid that fills on a dip, or
a stop that trips, between two snapshots is invisible to a backtest, and that
blind spot was wider than the edges being measured. Kalshi already pushes what
happened in between to our websocket; this keeps it instead of throwing it away.

Four series per market:
  * book: the best bid and ask with their sizes, a row for every price change,
    at the millisecond Kalshi recorded it. What an order would really meet;
  * quotes: Kalshi's ticker, which it sends about once a second, and in Paper
    (which never dials the websocket) the top of the public order book the
    engine read for each snapshot, with its sizes. What the live engine looks
    at when it decides, so a backtest must decide on these. Paper snapshots
    recorded by v6.5.0 and older came from Kalshi's market list instead: about
    25 s late and without sizes. They cannot be repaired, only recognised
    (late_snapshots);
  * prints: trades in milliseconds, live or downloaded later (public_prints);
  * decisions: every snapshot the engine worked from, as crypto15m_ticks rows.

The top of the live book is repeated every ~10s, so "nothing changed" and "we
were not listening" never look the same.

Stored in its OWN file. The nightly backup copies the whole main database seven
deep, and a tape in there would cost every user its size eight times over.
"""
from __future__ import annotations

import asyncio
import csv
import json
import logging
import math
import os
import sqlite3
import struct
import threading
import time
import zlib
from array import array
from bisect import bisect_right
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from itertools import accumulate
from operator import sub
from pathlib import Path
from typing import Callable, Iterable, Optional

import cf_ws
import db
import kalshi_auth
import kalshi_index
import kalshi_ws
import latency
import outside_data
import spot_ws

logger = logging.getLogger("price_tape")

# Nothing is kept longer than this, but the size cap usually bites first: all
# seven coins around the clock come to about 16 MB a day, so roughly 19 days with
# prints and a month without. status() tells what is really there.
KEEP_DAYS = 60
MAX_BYTES = 300 * 1024 * 1024  # a hard ceiling on a stranger's disk
_FLUSH_SEC = 60.0
_REPEAT_MS = 10_000
_SIZE_MS = 1_000               # a change in size alone is worth a row this often
# A quote older than this is unknown, not unchanged (see the repeats above).
STALE_SEC = 30.0
# The live book's top is written at every change, and again once it is 10 s old
# at the first look after that (_pulse looks every 10 s): a quiet book has a row
# every 10 to 25 s. A stretch longer than this without one was not recorded.
BOOK_QUIET_SEC = 30.0
# The live engine asks REST once its ticker quote is older than this.
_DECIDE_SEC = 15.0
_MAX_EVENTS = 50_000           # per market per flush; a runaway feed can't eat RAM
_MAX_WAITING = 28              # finished markets kept while the disk refuses writes
# BTC trades 50,000 times in a quarter hour. Only the best price per side in each
# of these steps is kept, at its own millisecond: enough to say whether a resting
# order was reached, and when to within a step.
_SLIM_MS = 250
_PRUNE_EVERY_SEC = 3600.0

_UNKNOWN = -1                  # a size nobody sent
_NO_BID, _NO_ASK = -1, 2000    # deci-cents; sentinels no real price can cross

# crypto15m_ticks column -> field of a snapshot's asset. The same values
# crypto15m_record._capture_ticks stores.
DECISION_FIELDS = {
    "mins_left": "minsLeft", "yes_bid": "yesBid", "yes_ask": "yesAsk", "no_ask": "downAsk",
    "up_prob": "upProb", "spot": "spotUsd", "open_spot": "open15mUsd", "strike": "strikeUsd",
    "strike_source": "strikeSource", "delta_pct": "deltaPct",
    "delta_signed_pct": "deltaSignedPct", "model_prob": "modelProb",
    "edge_net_cents": "edgeNetCents", "settle_prints": "settlePrints", "macd": "macd",
    "macd_signal": "macdSignal", "macd_hist": "macdHist", "macd_cross": "macdCross",
    "rsi": "rsi", "sigma1m": "sigma1m", "vwap1h": "vwap1h", "ema12": "ema12", "sma20": "sma20",
    "sma50": "sma50", "price_vs_vwap_pct": "priceVsVwapPct",
    "ema12_vs_sma20_pct": "ema12VsSma20Pct", "ema1_vs_sma5_pct": "ema1VsSma5Pct",
    "velocity1m_pct": "velocity1mPct", "change5m_pct": "change5mPct",
    "change15m_pct": "change15mPct",
}


class _Market:
    __slots__ = ("asset", "close", "quotes", "trades", "book", "decisions",
                 "last_quote", "last_book", "held_quote", "held_book")

    def __init__(self, asset: str, close: float) -> None:
        self.asset, self.close = asset, close
        self.quotes: list[list] = []   # [ms, bid, ask, bid size, ask size, spot]
        self.trades: list[list] = []   # [ms, yes price, 1 if the taker bought yes, count]
        self.book: list[list] = []     # [ms, bid, ask, bid size, ask size]; no prices = book lost
        self.decisions: list[dict] = []
        self.last_quote: Optional[list] = None
        self.last_book: Optional[list] = None
        # A change in size alone that came too soon after the last row (_SIZE_MS).
        self.held_quote: Optional[list] = None
        self.held_book: Optional[list] = None

    def parts(self) -> tuple:
        return self.quotes, self.trades, self.book, self.decisions


_markets: dict[str, _Market] = {}
_enabled = False
_last_pulse = 0.0
_last_flush = 0.0
_writing: Optional[asyncio.Task] = None


# ───────── recording (event loop only, must stay cheap) ─────────────────────

def _deci(cents) -> Optional[int]:
    """Cents to whole deci-cents. 0 and 100 are Kalshi's "no quote", not prices."""
    try:
        v = round(float(cents) * 10)
    except (TypeError, ValueError):
        return None
    return v if 0 < v < 1000 else None


def _spot(asset: str) -> Optional[float]:
    """The coin price a quote row carries: the one the snapshot of that moment
    shows. Coinbase's is moved onto Kalshi's index by the same factor
    (kalshi_index.shift), or one market's tape held two price levels: moved
    in the engine's rows and as it came in the feed's."""
    v = cf_ws.spot(asset)
    if v is not None:
        return v
    v = spot_ws.spot(asset)
    if v is None:
        return None
    try:
        return v / kalshi_index.shift(asset, kalshi_auth.server_now())
    except Exception:
        return v


def _whole(size) -> Optional[int]:
    """Whole contracts, rounded down: all the bot trades in, and the decimals
    would be a quarter of the tape."""
    return None if size is None else int(size)


def _late(rows: list[list], last: Optional[list], held: Optional[list],
          now_ms: int) -> tuple[Optional[list], Optional[list]]:
    """Write the held-back size once its second is up. It used to be dropped for
    good: 500 contracts stayed on the tape for up to 10 s after a taker had left
    5, and a backtest order bought them. Stamped when the second ends, which is
    never before the change itself."""
    if held is None or last is None or now_ms - last[0] < _SIZE_MS:
        return last, held
    held[0] = last[0] + _SIZE_MS
    if len(rows) >= _MAX_EVENTS:
        return last, None
    rows.append(held)
    return held, None


def _push(rows: list[list], last: Optional[list], row: list,
          held: Optional[list] = None) -> tuple[Optional[list], Optional[list]]:
    """Append a price row if it says something new. Returns (the latest row, a
    change in size alone that has to wait for its second: see _late)."""
    last, held = _late(rows, last, held, row[0])
    if last is not None:
        same = last[1] == row[1] and last[2] == row[2]
        if same and row[0] - last[0] < (_REPEAT_MS if last[3:5] == row[3:5] else _SIZE_MS):
            # Only the newest waits; back at the recorded sizes, nothing does.
            return last, (row if last[3:5] != row[3:5] else None)
        waiting = bool(rows) and rows[-1] is last      # not handed to the writer yet
        if row[0] <= last[0]:
            # What came later must stay later. A row we stamped ourselves (a
            # repeat, a snapshot) can sit just ahead of Kalshi's own stamps.
            if waiting:
                for r in reversed(rows):
                    if r[0] <= row[0]:
                        break
                    r[0] = row[0]
            else:
                row[0] = last[0]
            if waiting and last[0] == row[0]:
                rows[-1] = row     # one trade sweeping levels: only where it ended
                return row, None
    if len(rows) >= _MAX_EVENTS:
        return last, None
    rows.append(row)
    return row, None


def on_quote(ticker: str, quote: dict) -> None:
    m = _markets.get(ticker)
    if not _enabled or m is None:
        return
    # When Kalshi sent it: until then nobody, the live engine included, saw it.
    ms = quote.get("sent_ms") or quote.get("ts_ms") or latency.engine_now_ms()
    # Sizes only while there is no book, which has them better.
    booked = m.last_book is not None and m.last_book[1:3] != [None, None]
    m.last_quote, m.held_quote = _push(m.quotes, m.last_quote, [
        int(ms), _deci(quote.get("yes_bid_cents")), _deci(quote.get("yes_ask_cents")),
        None if booked else _whole(quote.get("yes_bid_size")),
        None if booked else _whole(quote.get("yes_ask_size")), _spot(m.asset)], m.held_quote)


def on_book(ticker: str, bid: Optional[float], ask: Optional[float], bid_size: Optional[float],
            ask_size: Optional[float], ts_ms: Optional[int]) -> None:
    """The top of the live book in yes cents. All None: the book was lost."""
    m = _markets.get(ticker)
    if not _enabled or m is None:
        return
    m.last_book, m.held_book = _push(m.book, m.last_book, [
        int(ts_ms or latency.engine_now_ms()), _deci(bid), _deci(ask),
        _whole(bid_size), _whole(ask_size)], m.held_book)


def on_trade(trade: dict) -> None:
    m = _markets.get(trade.get("ticker") or "")
    # A block trade is negotiated off the book: it fills nobody's resting order.
    if not _enabled or m is None or trade.get("is_block_trade"):
        return
    # `taker_side` is deprecated; Kalshi's replacement says the same. Read alone,
    # the day the old name goes every live trade would be dropped without a word.
    side = trade.get("taker_side") or trade.get("taker_outcome_side")
    if side not in ("yes", "no") or len(m.trades) >= _MAX_EVENTS:
        return
    try:
        px = _deci(float(trade.get("yes_price_dollars")) * 100)
        ms = float(trade.get("created_time") or trade.get("observed_ms"))
        count = float(trade.get("count_fp") or 0)
    except (TypeError, ValueError):
        return
    if px is None:
        return
    if ms < 1e12:              # the older `ts` field is in seconds
        ms *= 1000
    m.trades.append([int(ms), px, 1 if side == "yes" else 0, count])


def on_snapshot(assets: list[dict], ms: int, parse_close: Callable,
                spot_source: Optional[str] = None) -> None:
    """Learn the live markets, keep what the engine decides on, and record its
    quotes when the websocket can't. An asset says where its price came from
    (`quoteSource`, crypto15m._asset_snapshot); one from Kalshi's market list is
    about 25 s old and is not recorded at all."""
    if not _enabled:
        return
    clock = latency.clock_source()
    for a in assets:
        ticker = a.get("ticker")
        if not a.get("hasMarket") or not ticker:
            continue
        m = _markets.get(ticker)
        if m is None:
            close = parse_close(a.get("closeTime") or "")
            if close is None:
                continue
            m = _markets[ticker] = _Market(str(a.get("asset") or ""), close)
        if a.get("quoteSource") == "list":
            # Live, with no feed and no order book this pass. Stamped as now, the
            # list's old price paid backtests 4 to 11c a contract that nobody
            # could have had. A gap in the tape is the truth.
            continue
        if len(m.decisions) < _MAX_EVENTS:
            m.decisions.append({
                "observed_ms": int(ms), "asset": m.asset, "clock": clock,
                # The coin's own source where the snapshot gives one: it says
                # whether this row's coin price was moved onto Kalshi's index
                # ('coinbase-ws+index'), which only happens while somebody
                # uses the prices (kalshi_index.touch).
                "spot_source": a.get("spotSource") or spot_source,
                **{col: a.get(field) for col, field in DECISION_FIELDS.items()},
                **outside_data.tape_keys(a)})
        if kalshi_ws.ticker_quote(ticker) is None:
            # The order book the engine read, at the moment it was read (never
            # later than `ms`). Sizes only while there is no live book.
            read = a.get("quoteSource") == "book"
            sized = read and (m.last_book is None or m.last_book[1:3] == [None, None])
            m.last_quote, m.held_quote = _push(m.quotes, m.last_quote, [
                min(int(read and a.get("quoteMs") or ms), int(ms)),
                _deci((a.get("yesBid") or 0) * 100),
                _deci((a.get("yesAsk") or 0) * 100),
                _whole(a.get("yesBidSize")) if sized else None,
                _whole(a.get("yesAskSize")) if sized else None, a.get("spotUsd")], m.held_quote)


def _repeat_book(ticker: str, ms: int) -> None:
    """Proof that we are still listening, from the live book only. Not from the
    cached ticker quote: that survives a reconnect, and repeating it would record
    a stale price as a live one."""
    book = kalshi_ws.orderbook(ticker)
    if book is None:
        return
    bid, bid_size = max(book["yes"], default=(None, None))
    no, ask_size = max(book["no"], default=(None, None))
    on_book(ticker, bid, None if no is None else 100 - no, bid_size, ask_size, ms)


def pulse(enabled: bool) -> None:
    """Called every pass of the 15m loop. Never raises: that loop is the
    stop-loss timer, and an exception here would skip its tick."""
    try:
        _pulse(enabled)
    except Exception as e:
        logger.debug(f"price tape pulse failed: {e}")


def _pulse(enabled: bool) -> None:
    global _enabled, _last_pulse, _last_flush, _writing
    if enabled != _enabled:
        kalshi_ws.set_on_book(on_book if enabled else None)
    if not enabled:
        if _enabled:
            _enabled = False
            batch = _take()
            _markets.clear()
            _writing = asyncio.get_running_loop().create_task(_save(batch, _writing))
        return
    _enabled = True
    now = time.monotonic()
    ms = latency.engine_now_ms()
    for m in _markets.values():
        _catch_up(m, ms)
    if now - _last_pulse >= _REPEAT_MS / 1000.0:
        _last_pulse = now
        for ticker, m in _markets.items():
            if ms / 1000.0 < m.close:
                _repeat_book(ticker, ms)
    if now - _last_flush >= _FLUSH_SEC and (_writing is None or _writing.done()):
        _last_flush = now
        _writing = asyncio.get_running_loop().create_task(_save(_take()))


def _catch_up(m: _Market, ms: int) -> None:
    """A size change that had to wait is written once its second is up, also
    when nothing else happens in that market."""
    m.last_quote, m.held_quote = _late(m.quotes, m.last_quote, m.held_quote, ms)
    m.last_book, m.held_book = _late(m.book, m.last_book, m.held_book, ms)


def _take() -> list[tuple]:
    """Hand over what is buffered, and forget markets that are over:
    [(ticker, _Market or None once it is over, its parts)]."""
    now = kalshi_auth.server_now()
    out = []
    for ticker, m in list(_markets.items()):
        over = now > m.close + 60.0
        _catch_up(m, latency.engine_now_ms())
        if over or any(m.parts()):
            out.append((ticker, None if over else m, m.parts()))
            m.quotes, m.trades, m.book, m.decisions = [], [], [], []
        if over:
            del _markets[ticker]
    return out


async def _save(batch: list[tuple], after: Optional[asyncio.Task] = None) -> None:
    if after is not None and not after.done():
        await asyncio.wait({after})
    if not batch:
        return
    try:
        # Off the loop: this shares a process with the stop-loss timer.
        await asyncio.to_thread(_write, [(t, *parts) for t, _m, parts in batch],
                                [t for t, m, _p in batch if m is None])
    except Exception as e:
        logger.warning(f"price tape: {len(batch)} market(s) not saved yet: {e}")
        _give_back(batch)


def _give_back(batch: list[tuple]) -> None:
    """The write failed (a full or locked disk): try again with the next one."""
    for ticker, m, parts in batch:
        # A market that was already forgotten comes back as one that is over.
        m = _markets.setdefault(ticker, m or _Market("", 0.0))
        for name, old in zip(("quotes", "trades", "book", "decisions"), parts):
            setattr(m, name, (old + getattr(m, name))[:_MAX_EVENTS])
    waiting = [t for t, m in _markets.items() if not m.close]
    if len(waiting) > _MAX_WAITING:
        # The disk has refused for an hour. This process also runs the stops, so
        # give up the oldest prices rather than its memory.
        drop = waiting[:-_MAX_WAITING]
        logger.warning(f"price tape: prices of {len(drop)} market(s) dropped, the disk takes no writes")
        for ticker in drop:
            del _markets[ticker]


async def flush() -> None:
    """Everything recorded so far is on disk when this returns."""
    await _save(_take(), _writing)


stop = flush


# ───────── storage ──────────────────────────────────────────────────────────

# One writer at a time: compaction and downloaded prints read a market, then
# replace it.
_lock = threading.Lock()
_last_prune = time.monotonic()

# What a row of `tape` holds. Prints can be downloaded again and are the first
# to go when space runs out; the rest exists only here.
_QUOTES, _PRINTS, _DECISIONS = "q", "t", "d"


def path() -> Path:
    return db.db_path().parent / "price-tape.db"


_prepared: set[str] = set()     # files whose tables are known to be up to date


@contextmanager
def _conn():
    where = str(path())
    fresh = where not in _prepared or not path().exists()
    c = sqlite3.connect(where, timeout=10)
    try:
        c.execute("PRAGMA synchronous=NORMAL")
        if fresh:                # once: a backtest opens this for every market
            _prepare(c)
            _prepared.add(where)
        yield c
        c.commit()
    finally:
        c.close()


def _prepare(c) -> None:
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("""CREATE TABLE IF NOT EXISTS tape (
        id INTEGER PRIMARY KEY, ticker TEXT NOT NULL,
        start_ms INTEGER NOT NULL, data BLOB NOT NULL, kind TEXT)""")
    try:
        c.execute("ALTER TABLE tape ADD COLUMN kind TEXT")   # NULL = first format
    except sqlite3.OperationalError:
        pass
    c.execute("CREATE INDEX IF NOT EXISTS idx_tape_ticker ON tape(ticker)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_tape_start ON tape(start_ms)")
    # Markets whose downloaded prints are whole, and from when on. `cut`: the
    # list was longer than the download's page cap, so it starts at since_ms
    # because the older pages were never fetched (not because that was asked).
    c.execute("""CREATE TABLE IF NOT EXISTS prints_done (
        ticker TEXT PRIMARY KEY, since_ms INTEGER, saved_ms INTEGER NOT NULL, cut INTEGER)""")
    try:
        c.execute("ALTER TABLE prints_done ADD COLUMN cut INTEGER")   # files from before the cap
    except sqlite3.OperationalError:
        pass
    # What prune had to give up for lack of room (prints_floor_ms).
    c.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, value INTEGER)")
    # Markets whose trades were asked for and gave nothing to store, and when
    # (note_no_prints). A table of its own, not a column or a row of
    # prints_done: a row there says "the whole list is here", and a new column
    # there is what stopped v6.5.0 from saving trades into a file this version
    # had opened (its INSERT names no columns).
    c.execute("CREATE TABLE IF NOT EXISTS prints_none (ticker TEXT PRIMARY KEY, asked_ms INTEGER NOT NULL)")
    c.commit()


# (stored as a step from the row before?, scale, what stands for None)
_PRICE_COLS = ((True, 1, None), (True, 1, 0), (True, 1, 0), (False, 1, -1), (False, 1, -1))
_QUOTE_COLS = _PRICE_COLS + ((True, 1_000_000, 0),)
_PRINT_COLS = ((True, 1, None), (True, 1, None), (False, 1, None), (False, 100, None))
_MARK = b"\x02"               # format 2. The first format is zlib alone, which starts 0x78


def _pack(*tables: tuple) -> bytes:
    """Rows as compressed columns: [(rows, column formats), ...]. Every number is
    a small whole one after stepping and scaling, and its bytes are stored plane
    by plane, which zlib shrinks to a fifth of the same rows as JSON."""
    out = []
    for rows, cols in tables:
        out.append(struct.pack("<I", len(rows)))
        for i, (step, scale, none) in enumerate(cols):
            xs = [none if r[i] is None else r[i] if scale == 1 else round(r[i] * scale)
                  for r in rows]
            if step:
                xs = list(map(sub, xs, [0] + xs[:-1]))
            zigzag = array("Q", [x * 2 if x >= 0 else -2 * x - 1 for x in xs])
            width = (max(zigzag, default=0).bit_length() + 7) // 8
            raw = zigzag.tobytes()
            out.append(bytes([width]) + b"".join(raw[p::8] for p in range(width)))
    return _MARK + zlib.compress(b"".join(out), 9)


def _unpack(data: bytes, *formats: tuple) -> list[list[list]]:
    buf, at, tables = zlib.decompress(data[1:]), 0, []
    for cols in formats:
        n = struct.unpack_from("<I", buf, at)[0]
        at += 4
        columns = []
        for step, scale, none in cols:
            width, raw = buf[at], bytearray(8 * n)
            at += 1
            for p in range(width):
                raw[p::8] = buf[at:at + n]
                at += n
            xs: Iterable = (x >> 1 if not x & 1 else -(x >> 1) - 1
                            for x in array("Q", bytes(raw)))
            if step:
                xs = accumulate(xs)
            columns.append([None if x == none else x if scale == 1 else x / scale for x in xs])
        tables.append([list(r) for r in zip(*columns)])
    return tables


def _round(v):
    return float(f"{v:.8g}") if isinstance(v, float) else v


def _implied(r: dict) -> dict:
    """Fields that normally follow from others in the same row."""
    bid, ask, signed = r.get("yes_bid"), r.get("yes_ask"), r.get("delta_signed_pct")
    return {"up_prob": round((bid + ask) / 2, 4) if bid and ask else None,
            "no_ask": round(1 - bid, 4) if bid else None,
            "delta_pct": None if signed is None else abs(signed)}


def _pack_decisions(rows: list[dict]) -> bytes:
    """Each field as [steps to the row where it changed, its new value]: the
    indicators change once a minute, so they cost next to nothing. "=" stands for
    the value _implied works out."""
    rows = [{**r, **{k: "=" for k, v in _implied(r).items()
                     if v is not None and r.get(k) is not None and abs(r[k] - v) < 1e-6}}
            for r in rows]
    cols: dict[str, list[list]] = {}
    for key in rows[0]:
        steps, values, last = [], [], 0
        for i, r in enumerate(rows):
            v = _round(r.get(key))
            if not values or v != values[-1]:
                steps.append(i - last)
                values.append(v)
                last = i
        cols[key] = [steps, values]
    return _MARK + zlib.compress(
        json.dumps({"n": len(rows), "c": cols}, separators=(",", ":")).encode(), 9)


def _unpack_decisions(data: bytes) -> list[dict]:
    body = json.loads(zlib.decompress(data[1:]))
    rows: list[dict] = [{} for _ in range(body["n"])]
    for key, (steps, values) in body["c"].items():
        starts = list(accumulate(steps))
        for start, end, v in zip(starts, starts[1:] + [len(rows)], values):
            for r in rows[start:end]:
                r[key] = v
    for r in rows:
        r.update((k, v) for k, v in _implied(r).items() if r.get(k) == "=")
    return rows


def _slim(prints: list) -> list[list]:
    """The best price each side traded at per _SLIM_MS, at its own millisecond,
    with the contracts that traded at that price: what a queue there lost. An
    order at a worse price was traded through, and needs no count."""
    best: dict[tuple, list] = {}
    for ms, px, buy, count in prints:
        e = best.setdefault((ms // _SLIM_MS, buy), [ms, px, buy, 0.0])
        if px > e[1] if buy else px < e[1]:
            e[:] = [ms, px, buy, count]
        elif px == e[1]:
            e[0], e[3] = min(ms, e[0]), e[3] + count
    return sorted(best.values(), key=lambda e: e[0])


def _read(c, ticker: str, kinds: Optional[tuple] = None) -> tuple[list, list, list, list]:
    """(quotes, prints, book, decisions) of one market, each in time order."""
    quotes: list = []
    prints: list = []
    book: list = []
    decisions: list = []
    for start, data, kind in c.execute(
            "SELECT start_ms, data, kind FROM tape WHERE ticker = ? ORDER BY id", (ticker,)):
        if kinds is not None and kind not in kinds:
            continue
        try:
            if kind == _QUOTES:
                b, q = _unpack(data, _PRICE_COLS, _QUOTE_COLS)
                book += b
                quotes += q
            elif kind == _PRINTS:
                prints += _unpack(data, _PRINT_COLS)[0]
            elif kind == _DECISIONS:
                decisions += _unpack_decisions(data)
            elif kind is None:
                old = json.loads(zlib.decompress(data))      # [ms, bid, ask, spot]
                quotes += [[start + e[0], e[1], e[2], None, None, e[3]] for e in old["q"]]
                prints += [[start + e[0], *e[1:]] for e in old["t"]]
        except (zlib.error, ValueError, KeyError, IndexError, struct.error):
            continue       # one damaged minute must not sink the backtest
    for rows in (quotes, prints, book):
        rows.sort(key=lambda e: e[0])
    decisions.sort(key=lambda r: r["observed_ms"])
    return quotes, prints, book, decisions


def _insert(c, ticker: str, quotes: list, prints: list, book: list, decisions: list) -> None:
    rows = []
    if quotes or book:
        rows.append((min(r[0] for r in book[:1] + quotes[:1]), _QUOTES,
                     _pack((book, _PRICE_COLS), (quotes, _QUOTE_COLS))))
    if prints:
        prints = _slim(prints)
        rows.append((prints[0][0], _PRINTS, _pack((prints, _PRINT_COLS))))
    if decisions:
        rows.append((decisions[0]["observed_ms"], _DECISIONS, _pack_decisions(decisions)))
    c.executemany("INSERT INTO tape (ticker, start_ms, kind, data) VALUES (?,?,?,?)",
                  [(ticker, *r) for r in rows])


def _rewrite(c, ticker: str, prints_from: Callable[[list], list] = list) -> None:
    """A market as one row of each kind: fifteen one-minute rows compress badly."""
    quotes, prints, book, decisions = _read(c, ticker)
    c.execute("DELETE FROM tape WHERE ticker = ?", (ticker,))
    _insert(c, ticker, quotes, prints_from(prints), book, decisions)


def _each(step: Callable, c, ticker: str, *args) -> None:
    """One market whose rows cannot be stored must not hold up the others: only
    a refusal by the disk or the database is worth trying again."""
    try:
        step(c, ticker, *args)
    except (sqlite3.Error, OSError, MemoryError):
        raise
    except Exception as e:
        logger.warning(f"price tape: {ticker} not saved: {e!r}")


def _write(batch: list[tuple], over: Iterable[str] = ()) -> None:
    """batch: [(ticker, quotes, prints[, book, decisions]), ...]. `over`: markets
    that will get nothing more."""
    with _lock, _conn() as c:
        done = dict(c.execute(
            f"SELECT ticker, since_ms FROM prints_done WHERE ticker IN ({','.join('?' * len(batch))})",
            [b[0] for b in batch]))
        for ticker, quotes, prints, *rest in batch:
            book, decisions = rest or ([], [])
            if ticker in done:     # the downloaded list has these already
                prints = [p for p in prints if p[0] < (done[ticker] or 0)]
            _each(_insert, c, ticker, quotes, prints, book, decisions)
        for ticker in over:
            _each(_rewrite, c, ticker)
    _maybe_prune()


def save_prints(ticker: str, prints: list[list], complete: bool,
                since_ms: Optional[int] = None, cut: bool = False) -> None:
    """Replace this market's prints from `since_ms` on (None = all of them) with
    a downloaded list of [ms, yes price in deci-cents, taker bought yes, count].
    `complete`: every trade from `since_ms` on is in it. `cut`: it starts at
    `since_ms` only because the download stopped at its page cap there."""
    with _lock, _conn() as c:
        _rewrite(c, ticker, lambda old: (
            [p for p in old if since_ms is not None and p[0] < since_ms] + list(prints)))
        if complete:
            c.execute("INSERT OR REPLACE INTO prints_done (ticker, since_ms, saved_ms, cut) "
                      "VALUES (?,?,?,?)",
                      (ticker, since_ms, int(time.time() * 1000), 1 if cut else None))
            c.execute("DELETE FROM prints_none WHERE ticker = ?", (ticker,))
    _maybe_prune()


def note_no_prints(ticker: str) -> None:
    """Kalshi was asked for this market's trades just now and there was nothing
    to store: it listed none, the list could not be read, or it was cut where
    a part of it cannot be used. Remembered in the file, so the next app start
    does not ask again: an empty list cost a request at every start, and a cut
    one near Kalshi's archive date up to 120 pages that were then thrown away."""
    with _lock, _conn() as c:
        c.execute("INSERT OR REPLACE INTO prints_none (ticker, asked_ms) VALUES (?,?)",
                  (ticker, int(time.time() * 1000)))


def prints_none(tickers: Iterable[str], asked_since_ms: float) -> set[str]:
    """Those of `tickers` that gave nothing (note_no_prints) when asked at or
    after `asked_since_ms`. Older answers are not returned: the market is
    worth one more try."""
    wanted = list(tickers)
    if not wanted or not path().exists():
        return set()
    out: set[str] = set()
    with _conn() as c:
        for i in range(0, len(wanted), 500):
            part = wanted[i:i + 500]
            out |= {t for (t,) in c.execute(
                f"SELECT ticker FROM prints_none WHERE asked_ms >= ? AND ticker IN ({','.join('?' * len(part))})",
                (int(asked_since_ms), *part))}
    return out


def prints_done(tickers: Iterable[str], since: Optional[dict[str, float]] = None) -> set[str]:
    """Those the downloader is finished with: their prints were downloaded whole
    at least from `since` (ms) on, or the list was cut at the page cap, which
    asking again would not change. A cut list is NOT whole from `since`: where
    it starts is prints_span()'s and Tape.prints_complete_from_ms's to say."""
    wanted = list(tickers)
    if not wanted or not path().exists():
        return set()
    out: set[str] = set()
    with _conn() as c:
        for i in range(0, len(wanted), 500):
            part = wanted[i:i + 500]
            out |= {t for t, start, cut in c.execute(
                f"SELECT ticker, since_ms, cut FROM prints_done WHERE ticker IN ({','.join('?' * len(part))})", part)
                if start is None or since is None or start <= since[t] or cut}
    return out


def prints_span(tickers: Iterable[str]) -> dict[str, tuple[int, bool]]:
    """{ticker: (complete from this ms on, cut at the page cap)} for the markets
    whose trades were downloaded from Kalshi's public list; the others are left
    out. 0 = the whole market."""
    wanted = list(tickers)
    if not wanted or not path().exists():
        return {}
    out: dict[str, tuple[int, bool]] = {}
    with _conn() as c:
        for i in range(0, len(wanted), 500):
            part = wanted[i:i + 500]
            out.update((t, (start or 0, bool(cut))) for t, start, cut in c.execute(
                f"SELECT ticker, since_ms, cut FROM prints_done WHERE ticker IN ({','.join('?' * len(part))})", part))
    return out


def load_prints(tickers: Iterable[str]) -> dict[str, tuple[list[list], Optional[int]]]:
    """The stored trades of finished markets, for a replay:
    {ticker: (trades, complete_from_ms)}; a market with neither is left out.

    trades: [ms, yes price in deci-cents (1..999), 1 if the taker bought YES
    (0: the taker sold YES, that is bought NO), contracts], oldest first, times
    in Kalshi's own milliseconds. They are stored slimmed (_slim): for each
    quarter second and taker side only the best price that traded (the highest
    a buyer paid, the lowest a seller took), at the millisecond it first traded
    there, with the contracts that traded at that price in that quarter second.
    Enough to say whether and when a price was reached and how much traded
    there; not a count of every trade, and not the volume at worse prices.
    Block trades are left out: they fill nobody's resting order.

    complete_from_ms: from this millisecond to the close the list is Kalshi's
    whole public list (0: the whole market). Later than the market's start
    when the list was cut at the downloader's page cap or only the end was
    asked for. None: nothing was downloaded, the trades are what the live feed
    happened to record and may have holes; never treat that as complete.

    The same store serves markets this app recorded and markets that were only
    downloaded (market_history), so a replay reads one thing."""
    wanted = list(tickers)
    if not wanted or not path().exists():
        return {}
    spans = prints_span(wanted)
    out: dict[str, tuple[list[list], Optional[int]]] = {}
    with _conn() as c:
        for ticker in wanted:
            prints = _read(c, ticker, (_PRINTS, None))[1]
            if prints or ticker in spans:
                out[ticker] = (prints, spans[ticker][0] if ticker in spans else None)
    return out


def status() -> dict:
    """What the tape really holds. All None when it is empty. `counted` is its
    size as prune counts it against MAX_BYTES, 80 bytes a row on top.

    `since_ms` and `markets` count recorded prices only. The trades of markets
    that were only downloaded (market_history) sit in the same file, up to 45
    days back: counted in, the screen said "exact prices since" a day on which
    the app was not even installed."""
    row = (None, None, 0, 0)
    if path().exists():
        with _conn() as c:
            row = c.execute(
                "SELECT MIN(CASE WHEN kind IS NOT 't' THEN start_ms END), SUM(length(data)), "
                "COUNT(DISTINCT CASE WHEN kind IS NOT 't' THEN ticker END), COUNT(*) FROM tape").fetchone()
    return {"since_ms": row[0], "bytes": row[1], "markets": row[2] or None,
            "counted": None if row[1] is None else row[1] + 80 * row[3]}


def prints_status() -> dict:
    """The trades on the tape, which status() does not tell apart:
      since_ms  when the oldest trades still on it start, None without any;
      markets   markets with trades, None without any;
      listed    of those, with Kalshi's public list downloaded (from where on
                is prints_span's to say); the rest have only what the live
                feed recorded;
      fit    False when the last prune dropped every trade and still had to
                drop prices: the tape is full with prices alone and keeps no
                trades at all, recorded or downloaded, until old rows age out.
                None when there is no tape.
    A full tape drops trades first, and status() alone reads the same with or
    without them: the screen said "exact prices since" a date while orders on
    those days could be judged without one trade."""
    if not path().exists():
        return {"since_ms": None, "markets": None, "listed": None, "fit": None}
    with _conn() as c:
        since, markets = c.execute(
            "SELECT MIN(start_ms), COUNT(DISTINCT ticker) FROM tape WHERE kind = 't'").fetchone()
        listed = c.execute(
            "SELECT COUNT(*) FROM prints_done d WHERE EXISTS "
            "(SELECT 1 FROM tape t WHERE t.ticker = d.ticker AND t.kind = 't')").fetchone()[0]
        fit = c.execute("SELECT value FROM notes WHERE key = 'prints_fit'").fetchone()
    return {"since_ms": since, "markets": markets or None, "listed": listed if markets else None,
            "fit": not (fit is not None and fit[0] == 0)}


def _maybe_prune() -> None:
    """Between the nightly prunes, so a day of downloads cannot pass the cap."""
    global _last_prune
    if time.monotonic() - _last_prune >= _PRUNE_EVERY_SEC:
        prune()


def prune(max_bytes: int = MAX_BYTES) -> int:
    """Drop what is past KEEP_DAYS, then, over the size cap, the oldest prints
    and only after those the oldest quotes and decisions."""
    global _last_prune
    if not path().exists():
        return 0
    _last_prune = time.monotonic()
    now = int(time.time() * 1000)
    cutoff = now - KEEP_DAYS * 86_400_000
    with _lock, _conn() as c:
        # Left in one-minute rows by a crash, or by the first format.
        for (ticker,) in c.execute(
                """SELECT ticker FROM tape WHERE start_ms >= ? GROUP BY ticker
                   HAVING (COUNT(*) > 3 OR SUM(kind IS NULL) > 0) AND MAX(start_ms) < ? LIMIT 100""",
                (cutoff, now - 3_600_000)).fetchall():
            _rewrite(c, ticker)
        gone = c.execute("DELETE FROM tape WHERE start_ms < ?", (cutoff,)).rowcount or 0
        c.execute("DELETE FROM prints_done WHERE saved_ms < ?", (cutoff,))
        c.execute("DELETE FROM prints_none WHERE asked_ms < ?", (cutoff,))
        over = (c.execute("SELECT SUM(length(data) + 80) FROM tape").fetchone()[0] or 0) - max_bytes
        doomed, no_prints = [], set()
        newest, short = None, False    # the newest prints dropped; all of them were not enough
        for rowid, size, kind, ticker, start in c.execute(
                "SELECT id, length(data) + 80, kind, ticker, start_ms FROM tape "
                "ORDER BY kind IS NOT 't', start_ms"):
            if over <= 0:
                break
            over -= size
            doomed.append((rowid,))
            if kind == _PRINTS:
                no_prints.add((ticker,))
                newest = start
            else:
                short = True
        c.executemany("DELETE FROM tape WHERE id = ?", doomed)
        # Its prints are gone, so it is no longer "downloaded whole": the row
        # used to stay and the market looked complete for good.
        c.executemany("DELETE FROM prints_done WHERE ticker = ?", no_prints)
        if doomed:
            # Remembered, so the downloader does not fetch again what was just
            # dropped. With every print gone it had no floor left and asked
            # for every market again at each app start.
            before = c.execute("SELECT value FROM notes WHERE key = 'prints_dropped_ms'").fetchone()
            if newest is not None and (before is None or before[0] is None or newest > before[0]):
                c.execute("INSERT OR REPLACE INTO notes VALUES ('prints_dropped_ms', ?)", (newest,))
            c.execute("INSERT OR REPLACE INTO notes VALUES ('prints_fit', ?)", (0 if short else 1,))
        else:
            # Room again (old rows aged out): prints may fit, so let them be tried.
            c.execute("UPDATE notes SET value = 1 WHERE key = 'prints_fit' AND value = 0")
    return gone + len(doomed)


def oldest_prints_ms() -> Optional[int]:
    """When the oldest prints still on the tape start; None without any. A full
    tape drops prints oldest first, so older ones are not worth downloading."""
    if not path().exists():
        return None
    with _conn() as c:
        return c.execute("SELECT MIN(start_ms) FROM tape WHERE kind = 't'").fetchone()[0]


def prints_floor_ms() -> Optional[float]:
    """Prints that start at or before this were dropped by prune for lack of
    room, so downloading them again only gets them dropped again. math.inf when
    the last prune dropped every print and still had to drop prices: then no
    prints fit at all, until a prune finds room again. None when no prune ever
    had to drop prints (and after clear()). Only a tape that is still full
    should go by it."""
    if not path().exists():
        return None
    with _conn() as c:
        notes = dict(c.execute("SELECT key, value FROM notes"))
    if notes.get("prints_fit") == 0:
        return math.inf
    return notes.get("prints_dropped_ms")


def clear() -> int:
    """Factory reset. Copied aside first, like the rest of the research data: if
    that fails this raises and nothing is deleted."""
    if not path().exists():
        return 0
    bdir = path().parent / "backups"
    with _lock:
        with _conn() as c:
            n = c.execute("SELECT COUNT(*) FROM tape").fetchone()[0]
            if not n:
                return 0       # no empty copy, which would push out a real one
            bdir.mkdir(parents=True, exist_ok=True)
            copy = bdir / f"price-tape-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.db"
            out = sqlite3.connect(str(copy))
            try:
                c.backup(out)
            except BaseException:
                out.close()
                copy.unlink(missing_ok=True)
                raise
            out.close()
            c.execute("DELETE FROM tape")
            c.execute("DELETE FROM prints_done")
            c.execute("DELETE FROM prints_none")
            c.execute("DELETE FROM notes")
        for old in sorted(bdir.glob("price-tape-*.db"))[:-2]:
            try:
                os.remove(old)
            except OSError:
                pass
        try:                       # give the space back; the rows are gone either way
            c = sqlite3.connect(str(path()), timeout=10, isolation_level=None)
            try:
                c.execute("VACUUM")
            finally:
                c.close()
        except sqlite3.Error as e:
            logger.debug(f"price tape not shrunk: {e}")
    return n


def export_csv(folder: Path) -> list[Path]:
    """The tape as three CSV files, one market in memory at a time."""
    if not path().exists():
        return []
    heads = {
        "quotes": ["ticker", "source", "ms", "yes_bid", "yes_ask", "bid_size", "ask_size", "spot"],
        "prints": ["ticker", "ms", "yes_price", "taker_side", "contracts"],
        "decisions": ["ticker", "observed_ms", "observed_at", "asset", "clock", "spot_source",
                      *DECISION_FIELDS, *(f"x_{k}" for k in outside_data.CARRIED)],
    }
    files = {name: Path(folder) / f"price_tape_{name}.csv" for name in heads}
    handles = {name: open(p, "w", newline="", encoding="utf-8") for name, p in files.items()}
    try:
        out = {name: csv.writer(h) for name, h in handles.items()}
        for name, w in out.items():
            w.writerow(heads[name])

        def price(v):
            return None if v is None else v / 1000.0
        with _conn() as c:
            for (ticker,) in c.execute("SELECT DISTINCT ticker FROM tape ORDER BY ticker").fetchall():
                quotes, prints, book, decisions = _read(c, ticker)
                for source, rows in (("book", book), ("ticker", quotes)):
                    out["quotes"].writerows([ticker, source, r[0], price(r[1]), price(r[2]), *r[3:]]
                                            for r in rows)
                out["prints"].writerows([ticker, ms, price(px), "yes" if buy else "no", n]
                                        for ms, px, buy, n in prints)
                for r in decisions:
                    r["ticker"], r["observed_at"] = ticker, _second(int(r["observed_ms"] // 1000))
                    out["decisions"].writerow([r.get(k) for k in heads["decisions"]])
    finally:
        for h in handles.values():
            h.close()
    return list(files.values())


# ───────── reading (backtests) ──────────────────────────────────────────────

def _best_known(quotes: list[list], book: list[list]) -> list[list]:
    """One series: the order book, and the ticker for as long as there is none."""
    return _best_rows(quotes, book)[0]


def _best_rows(quotes: list[list], book: list[list]) -> tuple[list[list], bytes]:
    """(_best_known's series, 1 for each of its rows that is the live order
    book's own). A row that only says the book was lost is not: it carries the
    ticker's price, or none."""
    if not book:
        return quotes, bytes(len(quotes))
    out: list[list] = []
    own = bytearray()
    live, quote, until = False, None, 0
    for from_book, row in sorted([(True, r) for r in book] + [(False, r) for r in quotes],
                                 key=lambda e: e[1][0]):
        if from_book:
            live, until = row[1] is not None or row[2] is not None, row[0] + STALE_SEC * 1000
            if not live and quote is not None and row[0] - quote[0] <= _DECIDE_SEC * 1000:
                row = [row[0], *quote[1:]]
            out.append(row)
            own.append(live)
        else:
            quote = row
            if not live or row[0] > until:
                out.append(row)
                own.append(0)
    return out, bytes(own)


def _size(row: list, i: int) -> int:
    return _UNKNOWN if len(row) <= i or row[i] is None else row[i]


class _Quotes:
    """Prices in force, by time. Times are epoch seconds."""

    def __init__(self, rows: list[list]) -> None:
        rows.sort(key=lambda e: e[0])
        self.t = array("d", [e[0] / 1000.0 for e in rows])
        self.bid = array("h", [_NO_BID if e[1] is None else e[1] for e in rows])
        self.ask = array("h", [_NO_ASK if e[2] is None else e[2] for e in rows])
        self.bid_size = array("q", [_size(e, 3) for e in rows])
        self.ask_size = array("q", [_size(e, 4) for e in rows])

    def at(self, t: float, max_age: float) -> Optional[tuple[Optional[float], Optional[float]]]:
        i = bisect_right(self.t, t) - 1
        if i < 0 or t - self.t[i] > max_age:
            return None
        b, a = self.bid[i], self.ask[i]
        return (None if b == _NO_BID else b / 1000.0, None if a == _NO_ASK else a / 1000.0)


class Tape:
    """One market's recorded prices. Times are epoch seconds, prices 0..1.
    Rows are [ms, bid, ask, ...] in deci-cents; `book` is the order book's top.

    What it holds, worked out once and read-only, so a result can say what its
    fills rest on instead of calling every tape "detailed":
      source          'recorded' (this app's own tape) or 'history' (minute
                      candles downloaded later, market_history);
      has_book        it has rows from the live order book (millisecond prices);
      has_sizes       at least one quote or book row says how many contracts
                      were there. Without any, every fill size is a guess;
      prints_from_ms  the first millisecond from which trades were recorded or
                      downloaded, None when it has none. Before it a resting
                      order is only checked on the quote rows;
      prints_complete_from_ms
                      from this millisecond on its trades are Kalshi's whole
                      public list, downloaded after the market closed (0: the
                      whole market). None when nothing was downloaded: then
                      the trades are what the live feed happened to record,
                      and a silence in them may be a dropped connection. Never
                      earlier than what was fetched: a list longer than the
                      downloader's page cap is whole only from where the
                      fetched part starts;
      spacing_sec     median seconds between its quote rows, None under two.
    See late_snapshots() for recordings whose prices were stamped late.

    `prints_from_ms` (argument): where a downloaded trade list starts, when
    that is known (prints_done); the recorded trades may start earlier."""

    def __init__(self, quotes: list[list], trades: list[list],
                 book: Optional[list[list]] = None, *, source: str = "recorded",
                 prints_from_ms: Optional[int] = None) -> None:
        self.source = source
        self.has_book = any(r[1] is not None or r[2] is not None for r in book or [])
        self.has_sizes = any(_size(r, 3) != _UNKNOWN or _size(r, 4) != _UNKNOWN
                             for rows in (quotes, book or []) for r in rows)
        # Already in time order, so _Quotes leaves the rows where `_own` has them.
        rows, self._own = _best_rows(quotes, book or [])
        self._best = _Quotes(rows)
        self._ticker = _Quotes(quotes) if book and quotes else None
        trades.sort(key=lambda e: e[0])
        sells = [e for e in trades if not e[2]]
        buys = [e for e in trades if e[2]]
        self._sell_t = array("d", [e[0] / 1000.0 for e in sells])
        self._sell = array("h", [e[1] for e in sells])
        self._sell_n = array("d", [e[3] for e in sells])
        self._buy_t = array("d", [e[0] / 1000.0 for e in buys])
        self._buy = array("h", [e[1] for e in buys])
        self._buy_n = array("d", [e[3] for e in buys])
        self.end = self._best.t[-1] if self._best.t else 0.0
        first = int(trades[0][0]) if trades else None
        self.prints_from_ms = first if first is None or prints_from_ms is None else min(
            first, int(prints_from_ms))
        self.prints_complete_from_ms = None if prints_from_ms is None else int(prints_from_ms)
        gaps = sorted(map(sub, self._best.t[1:], self._best.t))
        self.spacing_sec = (gaps[(len(gaps) - 1) // 2] + gaps[len(gaps) // 2]) / 2 if gaps else None

    def quote_at(self, t: float) -> tuple[Optional[float], Optional[float]]:
        """The market at `t`, (yes bid, yes ask); None for a side nobody quoted,
        and for both when we were not listening."""
        return self._best.at(t, STALE_SEC) or (None, None)

    def quote_source_at(self, t: float, max_age: float = STALE_SEC) -> Optional[tuple[float, str]]:
        """(when, what) of the row quote_at(t) answers with; None when it has no
        answer. `when` is the row's own time, so t - when is how old the answer
        is. `max_age`: how old the row may be, quote_at's own limit by default
        (math.inf: the last row with a price, whatever its age). `what` says
        how far that age can be trusted:
          'book'      the live order book's own row (Live, websocket). Written
                      at every change and again every 10 to 25 s while nothing
                      changes, so an old row is still right unless nobody was
                      recording (book_hole_at);
          'ticker'    Kalshi's ticker, on a tape that has order book rows too:
                      what stands in while the book is lost. Nothing repeats
                      it, so an old one may be out of date;
          'snapshot'  a tape with no order book rows: the price the engine read
                      for each snapshot (Paper). An unchanged price is written
                      again after 10 s;
          'candle'    a point on the path of a downloaded minute.
        On a tape with order book rows every other row counts as 'ticker': the
        file does not mark the few a Live engine wrote from its own reads of
        the order book while the socket was down."""
        q = self._best
        i = bisect_right(q.t, t) - 1
        if i < 0 or t - q.t[i] > max_age or (q.bid[i] == _NO_BID and q.ask[i] == _NO_ASK):
            return None
        if self.source == "history":
            return q.t[i], "candle"
        return q.t[i], "book" if self._own[i] else "ticker" if self.has_book else "snapshot"

    def book_hole_at(self, t: float, end: Optional[float] = None) -> bool:
        """Was the live order book not being recorded at `t`? True when the
        order book row in force at `t` has no row after it for longer than
        BOOK_QUIET_SEC: a quiet book is written again well within that, so the
        app had stopped, or lost the rows it had not written yet (up to a
        minute when it is killed). False when the row in force is not the
        book's own: only the book is repeated, so only it can tell.

        `end`: when the market closed, where the repeats stop. Pass it, or the
        last rows of every tape look like a hole."""
        q = self._best
        i = bisect_right(q.t, t) - 1
        if i < 0 or not self._own[i]:
            return False
        after = q.t[i + 1] if i + 1 < len(q.t) else math.inf if end is None else end
        return after - q.t[i] > BOOK_QUIET_SEC

    def decision_quote_at(self, t: float) -> tuple[Optional[float], Optional[float]]:
        """What the live engine believes at `t`. It reads Kalshi's one-second
        ticker, so it is up to a second behind quote_at; when that has been quiet
        for longer it reads the order book itself (not Kalshi's market list,
        which runs about 25 s behind)."""
        seen = self._ticker.at(t, _DECIDE_SEC) if self._ticker is not None else None
        return self.quote_at(t) if seen is None else seen

    def offered(self, t: float, side: str) -> Optional[int]:
        """Contracts at the best price for somebody buying `side` at `t`, or None
        when no size was recorded."""
        i = bisect_right(self._best.t, t) - 1
        if i < 0 or t - self._best.t[i] > STALE_SEC:
            return None
        n = (self._best.ask_size if side == "up" else self._best.bid_size)[i]
        return None if n == _UNKNOWN else n

    def trades(self, a: float, b: float) -> list[tuple[float, float, bool, float]]:
        """Its trades in (a, b], oldest first: (time, yes price 0..1, True when
        the taker bought YES, contracts). A taker who SOLD yes hit the best yes
        bid, so that price was the bid at that moment; a taker who BOUGHT yes
        paid the ask. Stored slimmed (see load_prints): per quarter second and
        side the best price only, so the lowest bid that was hit and the
        highest ask that was lifted, which is what a stop or a resting order
        needs. Whether a silence means "no trade" is prints_complete_from_ms's
        to say."""
        out = []
        for times, px, sizes, bought in ((self._sell_t, self._sell, self._sell_n, False),
                                         (self._buy_t, self._buy, self._buy_n, True)):
            i, j = bisect_right(times, a), bisect_right(times, b)
            out += [(times[k], px[k] / 1000.0, bought, sizes[k]) for k in range(i, j)]
        out.sort(key=lambda e: e[0])
        return out

    def rest(self, side: str, limit: float, contracts: int, start: float,
             taken: Optional[tuple[float, int]] = None) -> "Resting":
        return Resting(self, side, limit, contracts, start, taken)

    def first_fill(self, side: str, limit: float, a: float, b: float) -> Optional[float]:
        """When, in (a, b], the market first came to a bid resting at `limit` for
        `side`: the other side's quote reached it, or a print went THROUGH it. A
        print exactly at our price may have filled somebody ahead of us (see
        Resting)."""
        lim = round(limit * 1000)
        if side == "up":
            # A NO buyer is a YES seller: they lift bids downwards.
            legs = ((self._best.t, self._best.ask, min, lambda p: p <= lim),
                    (self._sell_t, self._sell, min, lambda p: p < lim))
        else:
            cap = 1000 - lim   # our NO bid seen from the YES side of the one book
            legs = ((self._best.t, self._best.bid, max, lambda p: p >= cap),
                    (self._buy_t, self._buy, max, lambda p: p > cap))
        found = None
        for times, px, extreme, hit in legs:
            i, j = bisect_right(times, a), bisect_right(times, b)
            if i < j and hit(extreme(px[i:j])):
                at = next(times[k] for k in range(i, j) if hit(px[k]))
                found = at if found is None else min(found, at)
        return found


class Resting:
    """A bid for `side` waiting at `limit`, and how much of it the recorded market
    must have filled.

    Orders at one price are filled oldest first. How many were ahead of ours is
    not published, but never more than the size shown there at any moment since we
    joined, and what trades at that price comes off it. When the price drops below
    ours, everybody ahead is gone. Someone ahead who cancels is only seen when the
    shown size falls under our count, so this errs towards filling late.

    `taken`: (price, size) that this same order already bought on arrival. The
    recording still shows those contracts, and they must not be bought twice."""

    def __init__(self, tape: Tape, side: str, limit: float, contracts: int, start: float,
                 taken: Optional[tuple[float, int]] = None) -> None:
        self.left, self.t = contracts, start
        self.ahead = math.inf
        up, lim = side == "up", round(limit * 1000)
        # Our NO bid is an offer at 100 minus its price on the YES side of the one
        # book. Flipping the sign makes smaller the better price for us both ways.
        self.sign, self.lim = (1, lim) if up else (-1, lim - 1000)
        q = tape._best
        self.qt = q.t
        self.ours, self.our_size = (q.bid, q.bid_size) if up else (q.ask, q.ask_size)
        self.theirs, self.their_size = (q.ask, q.ask_size) if up else (q.bid, q.bid_size)
        self.pt, self.px, self.pn = ((tape._sell_t, tape._sell, tape._sell_n) if up
                                     else (tape._buy_t, tape._buy, tape._buy_n))
        # What the other side has already given us, at which of their prices.
        self.at_px = self.used = 0
        if taken:
            self.at_px = round(taken[0] * 1000) if up else 1000 - round(taken[0] * 1000)
            self.used = taken[1]
        self.qi, self.pi = bisect_right(q.t, start), bisect_right(self.pt, start)
        if self.qi and start - q.t[self.qi - 1] <= STALE_SEC:
            self.qi -= 1                  # the book we joined
        self.seen_q, self.seen_p = self.qi, self.pi

    def next(self, until: float) -> Optional[tuple[float, int]]:
        """The next (time, contracts) filled up to `until`, or None. Call it again
        for the rest."""
        until = max(until, self.t)
        end_q, end_p = bisect_right(self.qt, until), bisect_right(self.pt, until)
        # Most orders are never reached, and that can be told without walking the
        # tape. What is skipped is walked later: the queue is worked out from it.
        if not self._reached(self.seen_q, end_q, self.seen_p, end_p):
            self.seen_q, self.seen_p, self.t = end_q, end_p, until
            return None
        while self.left > 0 and (self.qi < end_q or self.pi < end_p):
            # A trade before the quote of the same moment: that quote is what the
            # trade left behind.
            if self.pi < end_p and (self.qi >= end_q or self.pt[self.pi] <= self.qt[self.qi]):
                at, got = self.pt[self.pi], self._print(self.pi)
                self.pi += 1
            else:
                at, got = self.qt[self.qi], self._quote(self.qi)
                self.qi += 1
            if got > 0:
                self.seen_q, self.seen_p = self.qi, self.pi
                self.left -= got
                self.t = max(self.t, at)
                return self.t, got
        self.seen_q, self.seen_p, self.t = end_q, end_p, until
        return None

    def _reached(self, q0: int, q1: int, p0: int, p1: int) -> bool:
        best = min if self.sign > 0 else max
        return any(rows and self.sign * best(rows) <= self.lim
                   for rows in (self.theirs[q0:q1], self.px[p0:p1]))

    def _print(self, i: int) -> int:
        px, n = self.sign * self.px[i], self.pn[i]
        if px > self.lim:
            return 0
        if px < self.lim:                 # through our price: nobody was left ahead
            self.ahead = 0.0
            return min(self.left, max(1, int(n)))
        ours, self.ahead = n - self.ahead, max(0.0, self.ahead - n)
        return min(self.left, int(ours + 1e-9)) if ours > 0 else 0

    def _quote(self, i: int) -> int:
        ours, theirs = self.ours[i], self.theirs[i]
        alone, nobody = ours in (_NO_BID, _NO_ASK), theirs in (_NO_BID, _NO_ASK)
        if alone and nobody:
            return 0                      # we were not listening
        if alone or self.sign * ours < self.lim:
            self.ahead = 0.0
        elif self.sign * ours == self.lim and self.our_size[i] != _UNKNOWN:
            self.ahead = min(self.ahead, self.our_size[i])
        if nobody or self.sign * theirs > self.lim:
            self.at_px = self.used = 0
            return 0
        n = self.their_size[i]
        if theirs != self.at_px:
            self.at_px, self.used = theirs, 0
        elif n == _UNKNOWN:
            return 0                      # the same offer again, for all we know
        if n == _UNKNOWN:
            return self.left
        # An offer is shown again with every quote. Only what it grew by is new.
        got = min(self.left, max(0, n - self.used))
        self.used += got
        return got


def late_snapshots(tape: Tape) -> bool:
    """True for a recording whose prices were stamped late: Paper snapshots made
    by v6.5.0 and older (and Live ones while the socket was down) took Kalshi's
    market list, about 25 s old, as the price of that second. They have quote
    rows but no order book and not one size; everything recorded since has
    sizes. Never true for downloaded history (source 'history'), whose minute
    candles are timed by Kalshi."""
    return bool(tape.source == "recorded" and tape.end
                and not tape.has_book and not tape.has_sizes)


def loader(cache_size: int = 1500) -> Callable[[str], Optional[Tape]]:
    """ticker -> Tape, read on first use. The Coin Optimizer asks for the same
    markets ~170 times over; loading every market up front would not fit in RAM."""
    known: set[str] = set()
    if path().exists():
        with _conn() as c:
            known = {r[0] for r in c.execute("SELECT DISTINCT ticker FROM tape")}
    cache: OrderedDict[str, Optional[Tape]] = OrderedDict()

    def get(ticker: str) -> Optional[Tape]:
        if ticker not in known:
            return None
        if ticker in cache:
            cache.move_to_end(ticker)
            return cache[ticker]
        with _conn() as c:
            quotes, prints, book, _d = _read(c, ticker, (_QUOTES, _PRINTS, None))
            done = c.execute("SELECT since_ms FROM prints_done WHERE ticker = ?",
                             (ticker,)).fetchone()
        # A list downloaded whole (since_ms NULL) covers the market from its start.
        since = None if done is None else (done[0] or 0)
        cache[ticker] = (Tape(quotes, prints, book, prints_from_ms=since)
                         if quotes or prints or book else None)
        if len(cache) > cache_size:
            cache.popitem(last=False)
        return cache[ticker]

    return get


@lru_cache(maxsize=4096)        # every coin of a snapshot shares its second
def _second(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def load_decisions(ticker: str) -> list[dict]:
    """Every snapshot the engine worked from in this market, as crypto15m_ticks
    rows, oldest first. `clock` says how good observed_ms is (latency.py)."""
    if not path().exists():
        return []
    with _conn() as c:
        rows = _read(c, ticker, (_DECISIONS,))[3]
    for r in rows:
        r["ticker"], r["observed_at"] = ticker, _second(int(r["observed_ms"] // 1000))
    return rows
