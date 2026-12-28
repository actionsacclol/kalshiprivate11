"""Audit fixes in the recording path (2026-12-24).

recording-1 / history-5 / oracle-47: in Paper every recorded 15m price came from
Kalshi's market LIST, which runs about 25 s behind the market, and was stamped
as the price of that moment next to a live coin price. Backtests on it bought 4
to 11c a contract cheaper than anyone could. The price now comes from the order
book read at that moment, and a list price is never recorded.

recording-2: a tape did not know where its trades start (8 minutes before the
close in Paper, never for BTC), and dropped prints still counted as downloaded.

recording-3 / replay15-14: a change in size alone inside one second was lost.

history-9: the indicator backfill gave old ticks a coin price from their future.
"""
from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx
import pytest

import crypto15m
import crypto15m_backfill
import crypto15m_record as rec
import db
import kalshi_api
import kalshi_auth
import kalshi_ws
import latency
import price_tape as pt
import public_prints as pp

run = asyncio.run

T = "KXETH15M-A"
CLOSE = 1783080900.0          # 2026-07-03T12:15:00Z
ISO = "2026-07-03T12:15:00Z"
START = CLOSE - 300
MS = int(START * 1000)
ETH = {"asset": "ETH", "series": "KXETH15M", "cg": "ethereum"}
CFG = {"crypto15m_indicator_detect": False}


@pytest.fixture(autouse=True)
def tape_env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "krypt.db")
    monkeypatch.setattr(pt.kalshi_auth, "server_now", lambda: START)
    monkeypatch.setattr(pt, "_markets", {})
    monkeypatch.setattr(pt, "_enabled", True)
    monkeypatch.setattr(pt, "_last_pulse", time.monotonic())
    monkeypatch.setattr(pt, "_last_flush", time.monotonic())
    monkeypatch.setattr(pt, "_last_prune", time.monotonic())
    monkeypatch.setattr(pt, "_writing", None)
    monkeypatch.setattr(crypto15m, "known_windows", {})
    monkeypatch.setattr(crypto15m, "_window_open", {})
    monkeypatch.setattr(kalshi_api, "_top_parked_until", 0.0)
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: None)
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: None)
    yield
    kalshi_ws.set_on_book(None)


def _paper(monkeypatch):
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PAPER)


def _listed(monkeypatch, bid="0.44", ask="0.45"):
    """Kalshi's market list: it knows the market, and an old price."""
    market = {"ticker": T, "close_time": ISO, "floor_strike": 3000.0,
              "yes_bid_dollars": bid, "yes_ask_dollars": ask,
              "no_ask_dollars": str(round(1 - float(bid), 2)), "last_price_dollars": bid}

    async def _markets(**_k):
        return [market], ""
    monkeypatch.setattr(kalshi_api, "fetch_markets", _markets)


def _book(bid=33.0, ask=34.0, bid_size=120.0, ask_size=7.5, read_ms=MS + 900):
    asked = []

    async def read_top(ticker):
        asked.append(ticker)
        return None if bid is ask is None and bid_size is None else {
            "yes_bid_cents": bid, "yes_ask_cents": ask, "yes_bid_size": bid_size,
            "yes_ask_size": ask_size, "read_ms": read_ms}
    read_top.asked = asked
    return read_top


async def _no_book(_ticker):
    return None


def _snap(read_top, spot=3001.0):
    return run(crypto15m._asset_snapshot(ETH, spot, dict(CFG), START, read_top))


# ───────── recording-1: the price is the order book's, never the list's ──────

def test_paper_takes_price_and_sizes_from_the_order_book_not_the_list(monkeypatch):
    _paper(monkeypatch)
    _listed(monkeypatch)                       # the list still says 44/45
    read_top = _book()                         # the market is at 33/34
    a = _snap(read_top)
    assert read_top.asked == [T]               # one read per market per pass
    assert (a["yesBid"], a["yesAsk"], a["downAsk"]) == (0.33, 0.34, 0.67)
    assert a["upProb"] == pytest.approx(0.335)
    assert (a["quoteSource"], a["quoteMs"]) == ("book", MS + 900)
    assert (a["yesBidSize"], a["yesAskSize"]) == (120.0, 7.5)
    # the list is still what finds the market, its close and its strike
    assert (a["ticker"], a["closeTime"], a["strikeUsd"], a["strikeSource"]) == (T, ISO, 3000.0, "kalshi")


def test_a_side_nobody_quotes_is_not_filled_in_from_the_list(monkeypatch):
    _paper(monkeypatch)
    _listed(monkeypatch)
    a = _snap(_book(bid=99.9, ask=None, ask_size=None))
    assert a["yesBid"] == 0.999 and a["downAsk"] == pytest.approx(0.001)
    # Kalshi's own way of writing "no ask", as the list always gave it: no rule
    # may take the list's 45c for an offer, and nothing is on offer to buy.
    assert a["yesAsk"] == 1.0 and a["yesAskSize"] is None and a["signal"] is False
    a = _snap(_book(bid=None, ask=0.5, bid_size=None))
    assert a["yesBid"] is None and a["yesAsk"] == 0.005 and a["downAsk"] == 1.0


def test_an_ask_nobody_made_is_not_averaged_into_the_chance(monkeypatch):
    """FAILED before. Kalshi writes "nobody offers" as an ask of 1.00, on its
    lists, its order book and its live ticker (signed in over one close,
    2026-12-25: 342 of 1,069 ticker messages, each "1.0000" with size "0.00").
    The snapshot averaged that 1.00 in: a 60c bid with no seller showed as an
    80% favourite, which is over a 75% entry setting."""
    _paper(monkeypatch)
    _listed(monkeypatch)
    a = _snap(_book(bid=60.0, ask=None, ask_size=None))
    assert a["yesAsk"] == 1.0                       # still said the way Kalshi says it
    assert a["upProb"] == pytest.approx(0.60) and a["favoritePrice"] == pytest.approx(0.60)
    assert a["signal"] is False


def test_paper_has_no_price_at_all_when_the_book_cannot_be_read(monkeypatch):
    _paper(monkeypatch)
    _listed(monkeypatch)
    for reader in (_no_book, None):
        a = _snap(reader)
        assert a["hasMarket"] is False and a["signal"] is False
        assert a["yesBid"] is a["yesAsk"] is a["upProb"] is a["quoteSource"] is None
        assert "No current price" in a["error"]
    assert T in crypto15m.known_windows        # still followed for the next pass
    # and nothing of it reaches the tape or the tick table
    pt.on_snapshot([a], MS + 1000, crypto15m._parse_close_epoch)
    assert pt._markets == {}


def test_live_reads_the_book_when_the_feed_is_quiet_and_never_asks_when_it_is_not(monkeypatch):
    _listed(monkeypatch)
    quote = {"yes_bid_cents": 30, "yes_ask_cents": 31, "last_cents": 30, "ts_ms": START * 1000 - 500}
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: quote)
    read_top = _book()
    a = _snap(read_top)
    assert read_top.asked == [] and (a["yesBid"], a["quoteSource"]) == (0.30, "feed")
    assert a["quoteMs"] == int(START * 1000 - 500)
    quote["ts_ms"] = START * 1000 - 11_000      # the ticker went quiet
    a = _snap(read_top)
    assert read_top.asked == [T]
    assert (a["yesBid"], a["yesAsk"], a["quoteSource"]) == (0.33, 0.34, "book")


def test_a_feed_price_without_an_ask_is_never_topped_up_from_the_list(monkeypatch):
    """FAILED before: the ticker's bid with the LIST's ask (about 25 s old) went
    out under the name "feed", and a paper order could fill at once at it."""
    _listed(monkeypatch)                        # the list says 44/45
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: {
        "yes_bid_cents": 33, "yes_ask_cents": None, "last_cents": 33, "ts_ms": START * 1000 - 500})
    read_top = _book(bid=33.0, ask=None, ask_size=None)
    a = _snap(read_top)
    assert read_top.asked == [T]
    assert (a["quoteSource"], a["yesBid"], a["yesAsk"], a["upAsk"]) == ("book", 0.33, 1.0, 1.0)


def test_live_keeps_deciding_on_the_list_when_the_book_fails_but_never_records_it(monkeypatch):
    _listed(monkeypatch)

    async def _broken(_ticker):
        raise RuntimeError("boom")
    for reader in (_broken, _no_book):
        a = _snap(reader)
        # trading decisions are what they were before (no riskier than they were)
        assert a["hasMarket"] and (a["yesBid"], a["yesAsk"], a["quoteSource"]) == (0.44, 0.45, "list")
        assert a["quoteMs"] is None and a["error"] is None
    # ... but the 25-second-old price is not written as the price of this moment
    pt.on_snapshot([a], MS + 1000, crypto15m._parse_close_epoch)
    m = pt._markets[T]                          # the market itself is still learned
    assert m.quotes == [] and m.decisions == []
    stored = []
    monkeypatch.setattr(rec.db, "insert_crypto15m_tick", lambda _c, r: stored.append(r))
    monkeypatch.setattr(rec.db, "insert_crypto15m_signal", lambda _c, r: stored.append(r))
    monkeypatch.setattr(rec.db, "get_db", contextmanager(lambda: iter([None])))
    snap = {"assets": [{**a, "minsLeft": 5.0}], "fetchedMs": MS + 1000}
    assert rec._capture_ticks(snap, "production") == 0 and rec._capture(snap, "production") == 0
    assert stored == []
    snap["assets"][0]["quoteSource"] = "book"   # a current price is saved as always
    assert rec._capture_ticks(snap, "production") == 1 and len(stored) == 1


def test_a_paper_snapshot_records_the_book_with_sizes_at_the_time_it_was_read(monkeypatch):
    _paper(monkeypatch)
    _listed(monkeypatch)
    reads = iter([_book(read_ms=MS + 900), _book(bid=35.0, ask=36.0, ask_size=3.0, read_ms=MS + 4_900)])

    async def _spots():
        return {"ETH": 3001.0}, "x"

    async def read_top(ticker):
        return await next(reads)(ticker) if ticker == T else None
    monkeypatch.setattr(crypto15m, "fetch_spots", _spots)
    monkeypatch.setattr(crypto15m, "SERIES", [ETH])
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", read_top)
    stamps = iter([MS + 1_300, MS + 5_400])
    monkeypatch.setattr(latency, "engine_now_ms", lambda: next(stamps))
    for _ in range(2):
        monkeypatch.setattr(crypto15m, "_snapshot_cache", {"at": 0.0, "data": None})
        snap = run(crypto15m.snapshot(dict(CFG)))
        assert snap["assets"][0]["quoteSource"] == "book"
    m = pt._markets[T]
    # [ms the book was read, bid, ask, bid size, ask size, coin price]
    assert m.quotes == [[MS + 900, 330, 340, 120, 7, 3001.0], [MS + 4_900, 350, 360, 120, 3, 3001.0]]
    assert [d["observed_ms"] for d in m.decisions] == [MS + 1_300, MS + 5_400]
    tape = pt.Tape([list(r) for r in m.quotes], [])
    assert tape.offered(START + 2, "up") == 7 and tape.offered(START + 5, "up") == 3
    assert tape.has_sizes and not pt.late_snapshots(tape)


# ───────── recording-1: the reader itself ────────────────────────────────────

class _Pub:
    """Kalshi's public API, answering from a list of (status, json, headers)."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body, headers = answer
        return httpx.Response(status, json=body, headers=headers,
                              request=httpx.Request("GET", url))


def _pub(monkeypatch, *answers):
    client = _Pub(*answers)

    async def _get_client():
        return client
    monkeypatch.setattr(kalshi_api, "_get_pub_client", _get_client)
    monkeypatch.setattr(kalshi_api.latency, "engine_now_ms", lambda: MS)
    return client


BOOK = {"orderbook_fp": {"yes_dollars": [["0.3200", "40.00"], ["0.3300", "120.50"]],
                         "no_dollars": [["0.6500", "9.00"], ["0.6600", "7.50"]]}}


def test_the_top_of_book_is_one_small_unsigned_read(monkeypatch):
    client = _pub(monkeypatch, (200, BOOK, {}))
    top = run(kalshi_api.fetch_top_of_book(T))
    assert top == {"yes_bid_cents": 33.0, "yes_ask_cents": 34.0, "yes_bid_size": 120.5,
                   "yes_ask_size": 7.5, "read_ms": MS}
    assert client.calls == [(f"{kalshi_api.PUBLIC_BASE}/markets/{T}/orderbook", {"depth": 1})]
    # an empty book is an answer: nobody is quoting
    _pub(monkeypatch, (200, {"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}, {}))
    assert run(kalshi_api.fetch_top_of_book(T)) == {
        "yes_bid_cents": None, "yes_ask_cents": None, "yes_bid_size": None,
        "yes_ask_size": None, "read_ms": MS}


@pytest.mark.parametrize("answer", [
    httpx.ConnectTimeout("slow"),
    httpx.RemoteProtocolError("cut"),
    (503, {}, {}),
    (404, {"error": "x"}, {}),
    (200, {"markets": []}, {}),                               # not an order book
    (200, BOOK, {"x-cache": "Hit from cloudfront", "age": "9"}),   # somebody's old copy
])
def test_no_current_book_is_no_price_and_is_not_asked_again(monkeypatch, answer):
    client = _pub(monkeypatch, answer)
    assert run(kalshi_api.fetch_top_of_book(T)) is None
    assert len(client.calls) == 1               # one try: a late answer is not "now"


def test_a_rate_limit_keeps_the_reader_away_for_as_long_as_kalshi_asks(monkeypatch):
    client = _pub(monkeypatch, (429, {}, {"x-ratelimit-reset": "3"}), (200, BOOK, {}))
    assert run(kalshi_api.fetch_top_of_book(T)) is None
    assert run(kalshi_api.fetch_top_of_book("KXBTC15M-B")) is None
    assert len(client.calls) == 1               # the second one never went out
    assert 3.0 < kalshi_api._top_parked_until - time.monotonic() <= 3.3
    monkeypatch.setattr(kalshi_api, "_top_parked_until", time.monotonic() - 0.01)
    assert run(kalshi_api.fetch_top_of_book(T))["yes_bid_cents"] == 33.0


def test_the_live_feed_book_is_used_before_any_request(monkeypatch):
    client = _pub(monkeypatch)
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: {"yes": [[32.0, 4.0], [33.5, 2.0]],
                                                           "no": [[66.0, 11.0]]})
    assert run(kalshi_api.fetch_top_of_book(T)) == {
        "yes_bid_cents": 33.5, "yes_ask_cents": 34.0, "yes_bid_size": 2.0,
        "yes_ask_size": 11.0, "read_ms": MS}
    assert client.calls == []


# ───────── what a tape holds ─────────────────────────────────────────────────

def _old_paper_quotes(n=6, gap_ms=25_000):
    """What Paper recorded before the fix: list prices, no sizes."""
    return [[MS + i * gap_ms, 440 - i, 450 - i, None, None, 3000.0] for i in range(n)]


def test_old_paper_snapshots_are_recognised_and_history_is_not_called_late():
    old = pt.Tape(_old_paper_quotes(), [])
    assert (old.source, old.has_sizes, old.has_book) == ("recorded", False, False)
    assert old.spacing_sec == 25.0 and pt.late_snapshots(old)
    # the same rows built by market_history from Kalshi's minute candles
    candles = pt.Tape(_old_paper_quotes(gap_ms=15_000), [], source="history")
    assert candles.source == "history" and not candles.has_sizes and not pt.late_snapshots(candles)
    # a fresh Paper recording: one size is enough
    fresh = _old_paper_quotes()
    fresh[2][4] = 12
    assert pt.Tape(fresh, []).has_sizes and not pt.late_snapshots(pt.Tape(fresh, []))
    # a Live recording has the order book
    live = pt.Tape(_old_paper_quotes(), [], [[MS + 10, 440, 450, 5, 6], [MS + 310, 440, 451, 5, 2]])
    assert live.has_book and live.has_sizes and not pt.late_snapshots(live)
    # only Kalshi's trade list: nothing was stamped late, there are no quotes
    prints = pt.Tape([], [[MS + 5, 440, 0, 1.0]])
    assert not pt.late_snapshots(prints) and prints.spacing_sec is None and not prints.has_sizes


def test_an_old_paper_recording_comes_back_from_disk_marked_late():
    pt._write([(T, _old_paper_quotes(), [])])
    tape = pt.loader()(T)
    assert pt.late_snapshots(tape) and tape.prints_from_ms is None and tape.spacing_sec == 25.0


# ───────── recording-2: where the trades start ───────────────────────────────

def test_a_tape_knows_where_its_trades_start():
    since = MS + 420_000                        # Paper: 8 minutes before the close
    pt._write([(T, _old_paper_quotes(), []), ("KXBTC15M-A", _old_paper_quotes(), [])])
    pt.save_prints(T, [[since + 2_000, 440, 0, 3.0], [since + 9_000, 430, 0, 1.0]], True, since)
    load = pt.loader()
    assert load(T).prints_from_ms == since      # the downloaded list starts here, not at its first trade
    assert load("KXBTC15M-A").prints_from_ms is None      # BTC is never downloaded
    # trades the live feed recorded before the download begins count too
    pt._write([("LIVE", _old_paper_quotes(), [[MS + 50, 440, 1, 2.0]])])
    assert pt.loader()("LIVE").prints_from_ms == MS + 50
    pt.save_prints("LIVE", [[since + 1, 440, 0, 1.0]], True, since)
    assert pt.loader()("LIVE").prints_from_ms == MS + 50
    # a whole list (no start given) covers the market from its beginning
    pt.save_prints("WHOLE", [[MS + 77, 500, 1, 1.0]], True)
    assert pt.loader()("WHOLE").prints_from_ms == 0
    # built by hand, as market_history does: the first trade
    assert pt.Tape([], [[MS + 9, 1, 1, 1.0], [MS + 3, 1, 1, 1.0]]).prints_from_ms == MS + 3


def test_prints_dropped_for_space_no_longer_count_as_downloaded():
    now = int(time.time() * 1000)
    for i, ticker in enumerate(("M0", "M1")):
        at = now - (2 - i) * 1000
        pt._write([(ticker, [[at, 840, 860, None, None, None]], [])])
        pt.save_prints(ticker, [[at, 840, 0, 1.0]], True, at)
    assert pt.prints_done(["M0", "M1"]) == {"M0", "M1"}
    assert pt.oldest_prints_ms() == now - 2000
    with pt._conn() as c:
        total = c.execute("SELECT SUM(length(data) + 80) FROM tape").fetchone()[0]
    assert pt.prune(max_bytes=total - 1) == 1   # the oldest prints go first
    assert pt.prints_done(["M0", "M1"]) == {"M1"}
    load = pt.loader()
    assert load("M0").prints_from_ms is None and load("M1").prints_from_ms == now - 1000
    assert pt.oldest_prints_ms() == now - 1000
    pt.prune(max_bytes=1)
    assert pt.oldest_prints_ms() is None and pt.prints_done(["M0", "M1"]) == set()


def test_a_full_tape_does_not_download_again_what_it_just_dropped(monkeypatch):
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE crypto15m_signals (ticker, asset, close_time, kalshi_env)")
    conn.execute("CREATE TABLE crypto15m_ticks (ticker)")
    for ticker, ago in (("DROPPED", 3000), ("KEPT", 1000)):
        iso = datetime.fromtimestamp(CLOSE - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute("INSERT INTO crypto15m_signals VALUES (?,?,?,'production')", (ticker, "ETH", iso))
        conn.execute("INSERT INTO crypto15m_ticks VALUES (?)", (ticker,))
    monkeypatch.setattr(pp.db, "get_db", contextmanager(lambda: iter([conn])))
    monkeypatch.setattr(pt, "prints_done", lambda ts, since=None: set())
    # the quotes go back a long way, the prints that survived only 2000 s
    monkeypatch.setattr(pt, "status", lambda: {
        "since_ms": (CLOSE - 86_400) * 1000, "bytes": pt.MAX_BYTES, "markets": 9})
    monkeypatch.setattr(pt, "oldest_prints_ms", lambda: (CLOSE - 2000) * 1000)
    assert [t for t, _c in pp._todo(set(), CLOSE)] == ["KEPT"]
    monkeypatch.setattr(pt, "status", lambda: {"since_ms": 1, "bytes": 1, "markets": 9})
    assert [t for t, _c in pp._todo(set(), CLOSE)] == ["KEPT", "DROPPED"]   # with room, both


# ───────── recording-3 / replay15-14: a size change is late, never lost ──────

def _market(ticker=T):
    return pt._markets.setdefault(ticker, pt._Market("ETH", CLOSE))


def _pulse_at(monkeypatch, ms):
    monkeypatch.setattr(latency, "engine_now_ms", lambda: ms)
    pt.pulse(True)


def test_a_size_change_inside_the_second_is_written_when_the_second_is_up(monkeypatch):
    m = _market()
    pt.on_book(T, 48.0, 50.0, 300, 500, MS)             # 500 offered at 50c
    pt.on_book(T, 48.0, 50.0, 300, 5, MS + 400)         # a taker lifts 495 of them
    assert m.book == [[MS, 480, 500, 300, 500]]         # the one-second rule still holds
    _pulse_at(monkeypatch, MS + 900)
    assert len(m.book) == 1
    _pulse_at(monkeypatch, MS + 1_100)                  # ... and nothing else happens
    assert m.book == [[MS, 480, 500, 300, 500], [MS + 1_000, 480, 500, 300, 5]]
    tape = pt.Tape([], [], [list(r) for r in m.book])
    assert tape.offered(START + 3, "up") == 5 and tape.offered(START + 9, "up") == 5
    _pulse_at(monkeypatch, MS + 5_000)
    assert len(m.book) == 2                             # written once


def test_only_the_last_size_of_a_burst_waits_and_the_next_event_brings_it(monkeypatch):
    m = _market()
    for off, size in ((0, 50), (200, 40), (800, 30), (900, 2)):
        pt.on_book(T, 79.0, 80.0, 50, size, MS + off)
    assert [r[4] for r in m.book] == [50]
    pt.on_book(T, 79.0, 80.0, 50, 2, MS + 10_000)       # the 10 s repeat
    # never stamped before the change itself (+900), never before the last row
    assert [(r[0] - MS, r[4]) for r in m.book] == [(0, 50), (1_000, 2)]
    # the bid side, which a resting order's queue is read from
    q = _market("Q")
    pt.on_book("Q", 48.0, 50.0, 10, 500, MS)
    pt.on_book("Q", 48.0, 50.0, 3000, 500, MS + 300)
    _pulse_at(monkeypatch, MS + 1_000)
    assert [(r[0] - MS, r[3]) for r in q.book] == [(0, 10), (1_000, 3000)]


def test_what_waited_is_dropped_only_when_it_is_no_longer_true(monkeypatch):
    m = _market()
    pt.on_book(T, 48.0, 50.0, 300, 500, MS)
    pt.on_book(T, 48.0, 50.0, 300, 5, MS + 200)
    pt.on_book(T, 48.0, 50.0, 300, 500, MS + 400)       # back to what the tape says
    _pulse_at(monkeypatch, MS + 2_000)
    assert m.book == [[MS, 480, 500, 300, 500]]
    pt.on_book(T, 48.0, 50.0, 300, 5, MS + 2_100)       # a second has passed: at once
    pt.on_book(T, 48.0, 50.0, 300, 4, MS + 2_300)
    pt.on_book(T, 48.0, 51.0, 300, 9, MS + 2_500)       # a new price is never held back
    _pulse_at(monkeypatch, MS + 9_000)
    assert [(r[0] - MS, r[2], r[4]) for r in m.book] == [(0, 500, 500), (2_100, 500, 5), (2_500, 510, 9)]


def test_a_size_that_waited_is_saved_with_the_market(monkeypatch):
    _market()
    pt.on_book(T, 48.0, 50.0, 300, 500, MS)
    pt.on_book(T, 48.0, 50.0, 300, 5, MS + 400)
    monkeypatch.setattr(latency, "engine_now_ms", lambda: MS + 60_000)
    run(pt.flush())
    assert pt.loader()(T).offered(START + 2, "up") == 5
    # the ticker's own sizes (no order book) go the same way
    k = _market("K")
    pt.on_quote("K", {"ts_ms": MS, "yes_bid_cents": 48, "yes_ask_cents": 50, "yes_bid_size": 9, "yes_ask_size": 80})
    pt.on_quote("K", {"ts_ms": MS + 500, "yes_bid_cents": 48, "yes_ask_cents": 50, "yes_bid_size": 9, "yes_ask_size": 1})
    _pulse_at(monkeypatch, MS + 61_000)
    assert [(r[0] - MS, r[4]) for r in k.quotes] == [(0, 80), (1_000, 1)]


# ───────── history-9: no coin price from a tick's future ─────────────────────

def test_the_backfill_only_uses_candles_that_had_closed_before_the_tick(monkeypatch):
    minute = "2026-07-03 12:10"
    start = int(datetime(2026, 7, 3, 12, 10, tzinfo=timezone.utc).timestamp() * 1000)
    asked = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            # Asked after the fact, Hyperliquid also hands back the candle of the
            # tick's own minute, finished: its close is the price at 12:10:59.
            return [{"t": start - 60_000 * (40 - i), "c": str(100 + i), "v": "1"} for i in range(41)]

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            pass

        async def post(self, _url, json=None, timeout=None):
            asked.append(json["req"])
            return _Resp()

    used = []
    monkeypatch.setattr(crypto15m_backfill.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(crypto15m_backfill, "_pending_groups", lambda *_a: {("ETH", minute): [7]})
    monkeypatch.setattr(crypto15m_backfill.indicators, "compute",
                        lambda closes, vols: used.append(list(closes)) or {})
    out = run(crypto15m_backfill.backfill())
    assert out["groups"] == 1
    assert asked[0]["endTime"] == start - 1     # not 12:10:30
    assert used[0][-1] == 139.0 and 140.0 not in used[0]     # the 12:09 candle is the newest
