"""Round 4: Kalshi's public trades, for BTC, for the whole quarter-hour, and for
downloaded history (2026-12-25).

What was wrong before, each pinned by a test below:

* BTC trades were never downloaded and only the last 8 minutes of the other
  coins were, so most orders of a backtest rested on no trade at all.
* A list longer than the page cap was thrown away after it was paid for.
* The daily allowance was a calendar-day byte count: it counted no requests,
  started again at midnight UTC, and a download the user clicked spent it.
* Downloaded history had one price a minute and no way to get a market's
  trades; the price tape counted trades of markets it never recorded as its
  own recording, and never said when it kept no trades at all.
* A live trade without the deprecated `taker_side` was dropped, and ticks whose
  trend fields were rebuilt afterwards looked like recorded ones.

No test here touches the network: Kalshi is an httpx.MockTransport.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx
import pytest

import crypto15m_backfill
import crypto15m_record as rec
import db
import market_history as mh
import price_tape as pt
import public_prints as pp

run = asyncio.run
# The class itself: a test that starts the worker or a clicked download puts
# its fake Kalshi in httpx.AsyncClient's place, and a second fake built after
# that would be the first one again.
_CLIENT = httpx.AsyncClient

# An hour ago, on a quarter-hour: old enough to be settled, young enough for
# every reach and keep limit whenever the test runs.
CLOSE = float(int(time.time()) // 900 * 900 - 3600)
OPEN_MS = int((CLOSE - 900) * 1000)


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "k.db")
    for name in ("_PACE_SEC", "_LOW_BUDGET_PAUSE_SEC", "_HOLD_SEC", "_MAX_WAIT_SEC", "_IDLE_SEC"):
        monkeypatch.setattr(pp, name, 0.0)
    monkeypatch.setattr(pp, "_spent", {})
    # raising=False: run against the code from before this round, each test
    # then fails on what it is about and not here.
    monkeypatch.setattr(pp, "_foreground", 0, raising=False)
    monkeypatch.setattr(mh, "_TRADE_PACE_SEC", 0.0, raising=False)
    monkeypatch.setattr(mh, "_state", {"running": False, "kind": None, "done": 0, "total": 0,
                                       "message": None, "requests": 0, "downloaded": 0})
    monkeypatch.setattr(mh, "_held", (None, None), raising=False)
    monkeypatch.setattr(mh, "_task", None)
    monkeypatch.setattr(pt, "_markets", {})
    monkeypatch.setattr(pt, "_enabled", True)
    monkeypatch.setattr(pt, "_last_prune", time.monotonic())


def trade(i, ms, px="0.4500", side="yes", n="2.00", **kw):
    """One trade as Kalshi lists it (scout fact 24), created at `ms`."""
    at = datetime.fromtimestamp(ms / 1000.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
    return {"trade_id": str(i), "ticker": "T", "created_time": at + "Z", "count_fp": n,
            "yes_price_dollars": px, "no_price_dollars": f"{1 - float(px):.4f}",
            "taker_outcome_side": side, "taker_side": side, "is_block_trade": False, **kw}


def kalshi(lists, log=None, refuse=(), on_ask=None, status=400):
    """lists: ticker -> its pages, the newest first as Kalshi sends them; the
    cursor is the next page's number and empty after the last. `refuse`:
    tickers whose trades are answered with `status` and no data."""
    def handle(req):
        path = req.url.path.removeprefix("/trade-api/v2")
        p = dict(req.url.params)
        if log is not None:
            log.append((path, p))
        if path == "/historical/cutoff":
            body = {"trades_created_ts": iso(CLOSE - 40 * 86400)}
        elif path == pp._LIVE:
            if on_ask:
                on_ask(p["ticker"])
            if p["ticker"] in refuse:
                return httpx.Response(status)
            pages = lists.get(p["ticker"]) or [[]]
            i = int(p.get("cursor") or 0)
            body = {"trades": pages[i], "cursor": str(i + 1) if i + 1 < len(pages) else ""}
        else:
            body = {"trades": [], "cursor": ""}

        async def stream():    # streamed, so httpx counts the bytes
            yield json.dumps(body).encode()
        return httpx.Response(200, content=stream())
    return _CLIENT(transport=httpx.MockTransport(handle))


def asked(log):
    return [p["ticker"] for path, p in log if path == pp._LIVE and "cursor" not in p]


@pytest.fixture
def recorded(monkeypatch):
    """The main database as _todo reads it: recorded markets and the user's orders."""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE crypto15m_signals (ticker, asset, close_time, kalshi_env)")
    conn.execute("CREATE TABLE crypto15m_ticks (ticker)")
    conn.execute("CREATE TABLE crypto15m_positions (ticker, close_time)")

    def add(ticker, ago, asset="ETH", order=False):
        at = iso(CLOSE - ago)
        conn.execute("INSERT INTO crypto15m_signals VALUES (?,?,?,'production')", (ticker, asset, at))
        conn.execute("INSERT INTO crypto15m_ticks VALUES (?)", (ticker,))
        if order:
            conn.execute("INSERT INTO crypto15m_positions VALUES (?,?)", (ticker, at))

    @contextmanager
    def get_db():
        yield conn
    monkeypatch.setattr(pp.db, "get_db", get_db)
    add.conn = conn
    return add


# ───────── P1: BTC, the whole quarter-hour, and the order of the work ────────

def test_btc_is_fetched_and_the_users_own_orders_come_first(recorded):
    """Before: BTC was skipped whatever happened in it (SKIP_ASSETS), and a
    market the bot had an order in waited its turn by age like any other."""
    recorded("ETH-NEW", 0)
    recorded("BTC-NEW", 0, asset="BTC")
    recorded("SOL-OLD", 3 * 900, asset="SOL")
    recorded("BTC-ORDER", 5 * 900, asset="BTC", order=True)
    recorded("ETH-ORDER-OLDER", 30 * 86400, order=True)
    recorded("ETH-LONG-AGO", 30 * 86400)
    todo = [t for t, _c in pp._todo(set(), CLOSE + 3600)]
    # the user's orders, then the other coins, then BTC: the newest first each time
    assert todo == ["BTC-ORDER", "ETH-ORDER-OLDER", "ETH-NEW", "SOL-OLD", "BTC-NEW"]
    # a market nobody traded is only fetched a week back: with BTC in, going
    # back the whole two months would be hundreds of thousands of requests
    assert "ETH-LONG-AGO" not in todo


def test_no_positions_table_is_no_reason_to_stop(recorded):
    """The order of work must not depend on a table being readable."""
    recorded("A", 0)
    recorded.conn.execute("DROP TABLE crypto15m_positions")
    assert [t for t, _c in pp._todo(set(), CLOSE + 3600)] == ["A"]


def test_a_market_is_fetched_from_its_first_minute_and_says_so():
    """Before: min_ts was the close minus 8 minutes, and the tape's trades were
    said to start there. An order placed earlier had none to rest on."""
    log = []
    pages = {"T": [[trade(2, OPEN_MS + 800_000, "0.6000", "no"), trade(1, OPEN_MS + 5_000)]]}

    async def go():
        async with kalshi(pages, log) as c:
            return await pp.save_market(c, "T", CLOSE, CLOSE - 40 * 86400, lambda: True)
    assert run(go()) is True
    assert log[0][1]["min_ts"] == str(int(CLOSE - 900))
    assert pt.prints_span(["T", "NONE"]) == {"T": (OPEN_MS, False)}
    tape = pt.loader()("T")
    assert tape.prints_from_ms == tape.prints_complete_from_ms == OPEN_MS
    assert tape.trades(CLOSE - 900, CLOSE) == [
        (OPEN_MS / 1000 + 5, 0.45, True, 2.0), (OPEN_MS / 1000 + 800, 0.6, False, 2.0)]


def test_a_list_past_the_page_cap_keeps_its_end_and_says_where_it_starts(monkeypatch):
    """Before: a list still going at the cap gave None. Everything read was
    thrown away and the market was asked for again at the next app start. With
    BTC in, the busiest market counted (100,378 trades, 101 pages) is near the
    cap, so that would be the dearest markets of all, over and over."""
    monkeypatch.setattr(pp, "_MAX_PAGES", 2)
    ms = OPEN_MS + 600_000
    pages = {"T": [[trade(5, ms + 900), trade(4, ms + 800)],
                   # the break falls inside one millisecond: 700 is on both sides
                   [trade(3, ms + 700), trade(2, ms + 700, "0.4600")],
                   [trade(1, ms + 700, "0.4700"), trade(0, ms + 100)]]}
    log = []

    async def go(call):
        async with kalshi(pages, log) as c:
            return await call(c)
    got = run(go(lambda c: pp.fetch_newest(c, "T", CLOSE, OPEN_MS, CLOSE - 40 * 86400, lambda: True)))
    # whole from just after the oldest trade read; that millisecond itself is given up
    assert got == ([[ms + 800, 450, 1, 2.0], [ms + 900, 450, 1, 2.0]], ms + 701, True)
    assert len(log) == 2                                    # and not one page more
    # the old reader of whole lists still refuses it
    assert run(go(lambda c: pp.fetch(c, "T", CLOSE, OPEN_MS, CLOSE - 40 * 86400, lambda: True))) is None
    # stored as what it is ...
    assert run(go(lambda c: pp.save_market(c, "T", CLOSE, CLOSE - 40 * 86400, lambda: True)))
    assert pt.prints_span(["T"]) == {"T": (ms + 701, True)}
    assert pt.loader()("T").prints_complete_from_ms == ms + 701
    assert pt.load_prints(["T"])["T"][1] == ms + 701
    # ... and not asked for again, though it does not reach the market's start
    assert pt.prints_done(["T"], {"T": OPEN_MS}) == {"T"}


def test_a_cut_list_at_the_archive_date_is_not_kept(monkeypatch):
    """Within a day of Kalshi's archive date either list can be missing trades.
    Part of one of them cannot say from where it is whole."""
    monkeypatch.setattr(pp, "_MAX_PAGES", 1)
    pages = {"T": [[trade(2, OPEN_MS + 9)], [trade(1, OPEN_MS + 5)]]}

    async def go():
        async with kalshi(pages) as c:
            return await pp.fetch_newest(c, "T", CLOSE, OPEN_MS, CLOSE, lambda: True)
    assert run(go()) is None
    # Also when the part that was read has trades to keep: with one page and
    # one trade there was nothing left after giving up the oldest millisecond,
    # so the line above held even with the archive check taken out.
    pages["T"] = [[trade(3, OPEN_MS + 900), trade(2, OPEN_MS + 800)], [trade(1, OPEN_MS + 5)]]
    assert run(go()) is None


def test_the_allowance_counts_requests_and_comes_back_evenly(monkeypatch):
    """Before: only bytes were counted, so thousands of small answers cost
    nothing, and the count started again at midnight UTC: a recorder that
    never stops would spend it in the first half of every day."""
    now = [1_800_000_000.0]
    monkeypatch.setattr(pp, "_now", lambda: now[0])
    for _ in range(pp.DAILY_REQUESTS):
        pp._add_spent(200)                                  # an empty answer
    assert pp._over_limit()
    now[0] += 6 * 3600                                      # a quarter of a day later
    assert not pp._over_limit()
    assert pp._spent["requests"] == pytest.approx(pp.DAILY_REQUESTS * 0.75)
    # bytes alone still stop it
    pp._add_spent(pp.DAILY_BYTES)
    assert pp._over_limit()
    pp._save_spent()
    monkeypatch.setattr(pp, "_spent", {})
    pp._load_spent()
    assert pp._over_limit()                                 # a restart keeps it
    now[0] += 2 * 86400
    assert not pp._over_limit() and pp._spent["bytes"] == 0


def test_what_an_older_version_spent_today_still_counts(monkeypatch):
    pp._spent_path().write_text(json.dumps(
        {"day": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "bytes": pp.DAILY_BYTES}))
    pp._load_spent()
    assert pp._over_limit()
    monkeypatch.setattr(pp, "_spent", {})
    pp._spent_path().write_text(json.dumps({"day": "2020-01-01", "bytes": pp.DAILY_BYTES}))
    pp._load_spent()
    assert not pp._over_limit()


def test_a_clicked_download_is_not_taken_from_the_workers_allowance():
    """Before: every answer of the history download was added to the worker's
    daily count. A week of clicked trades would have stopped it for days."""
    mine = []

    async def go():
        async with kalshi({}) as c:
            await pp._get(c, pp._LIVE, {"ticker": "T"}, lambda: True, spent=mine.append)
            assert not pp._spent
            await pp._get(c, pp._LIVE, {"ticker": "T"}, lambda: True)
    run(go())
    assert len(mine) == 1 and mine[0] > 0 and pp._spent["requests"] == 1


def _worker(monkeypatch, pages, until, log, during=None, **kalshi_kw):
    client = kalshi(pages, log, **kalshi_kw)
    monkeypatch.setattr(pp.httpx, "AsyncClient", lambda **_kw: client)

    async def go():
        job = asyncio.create_task(pp.run_worker(lambda: True))
        if during:
            await during()
        for _ in range(3000):
            await asyncio.sleep(0.001)
            if job.done() or until():
                break
        assert not job.done()
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    run(go())


def test_the_worker_waits_while_a_clicked_download_runs(recorded, monkeypatch):
    """Two downloads at once are twice the requests from one address."""
    recorded("A", 0)
    monkeypatch.setattr(pp.time, "time", lambda: CLOSE + 3600)
    log = []

    async def clicked():
        pp.foreground(True)
        await asyncio.sleep(0.05)
        assert log == []
        pp.foreground(False)
    _worker(monkeypatch, {"A": [[trade(1, OPEN_MS + 5)]]}, lambda: bool(pt.prints_span(["A"])),
            log, during=clicked)
    assert asked(log) == ["A"]


def test_an_order_placed_meanwhile_does_not_wait_behind_the_batch(recorded, monkeypatch):
    """Before: twenty markets were planned at once and worked off in that
    order. With BTC at two to four minutes a market, one the user just traded
    could wait an hour."""
    for i, name in enumerate(("A", "B", "C")):
        recorded(name, i * 900)
    monkeypatch.setattr(pp.time, "time", lambda: CLOSE + 3600)
    monkeypatch.setattr(pp, "_REPLAN_SEC", -1.0)            # every market took "long"
    log = []

    def on_ask(ticker):
        if ticker == "A" and not asked(log)[1:]:
            recorded("MINE", 5 * 900, order=True)
    pages = {t: [[trade(1, OPEN_MS + 5)]] for t in ("A", "B", "C", "MINE")}
    _worker(monkeypatch, pages, lambda: len(pt.prints_span(list(pages))) == 4, log, on_ask=on_ask)
    assert asked(log) == ["A", "MINE", "B", "C"]


# ───────── P2: the trades of downloaded history ──────────────────────────────

def _downloaded(*markets):
    """Put finished markets into the history file as its own download does."""
    rows = []
    for ticker, asset, close in markets:
        minutes = [[int(close) - 60 * i, *[500] * 4, *[510] * 4, None, {}] for i in (1, 0)]
        rows.append((ticker, asset, int(close), 1, 100.0,
                     zlib.compress(json.dumps(minutes, separators=(",", ":")).encode())))
    mh._save(rows)


def _history_trades(pages, days=2, assets=None, log=None, **kw):
    async def go():
        async with kalshi(pages, log, **kw) as c:
            await mh._download_trades(c, days, lambda: True, assets)
    run(go())


def test_trades_of_downloaded_markets_newest_first_resumed_and_read_by_one_reader():
    """Before: downloaded history had one bid and ask a minute and nothing
    else. There was no way to get a market's trades unless this app had
    recorded it, and nothing a history replay could read them from."""
    older = CLOSE - 900
    _downloaded(("BTC-2", "BTC", CLOSE), ("ETH-2", "ETH", CLOSE), ("ETH-1", "ETH", older),
                ("SOL-1", "SOL", older), ("OLD", "ETH", CLOSE - 5 * 86400))
    pages = {t: [[trade(2, OPEN_MS + 700_000, "0.5200", "no", "3.00")],
                 [trade(1, OPEN_MS + 1_000, "0.5100")]] for t in ("BTC-2", "ETH-2", "ETH-1")}
    log = []
    _history_trades(pages, log=log, refuse={"SOL-1"})
    # newest quarter-hour first, BTC last inside it; five days ago was not asked for
    assert asked(log) == ["ETH-2", "BTC-2", "ETH-1", "SOL-1"]
    st = mh.status()
    # Kalshi's archive date once, two pages each for three markets, one refusal
    assert (st["done"], st["total"]) == (4, 4) and st["requests"] == 8 and st["downloaded"] > 0
    assert "1 of 4 markets" in st["message"]
    assert st["trades"] == {"markets": 3, "from": iso(older)}
    assert not pp._spent                                    # none of it from the worker's allowance

    # one store, one reader
    got = pt.load_prints(["ETH-2", "SOL-1", "NOWHERE"])
    assert got == {"ETH-2": ([[OPEN_MS + 1_000, 510, 1, 2.0], [OPEN_MS + 700_000, 520, 0, 3.0]], OPEN_MS)}
    part = [m for m in mh.markets(2) if m["ticker"] in ("ETH-2", "SOL-1")]
    _rows, tapes = mh.load(part, prints=True)
    assert tapes["ETH-2"].source == "history" and tapes["ETH-2"].prints_complete_from_ms == OPEN_MS
    assert tapes["ETH-2"].trades(CLOSE - 900, CLOSE) == [
        (OPEN_MS / 1000 + 1, 0.51, True, 2.0), (OPEN_MS / 1000 + 700, 0.52, False, 3.0)]
    assert tapes["SOL-1"].prints_complete_from_ms is None and tapes["SOL-1"].trades(0, CLOSE) == []
    # unless asked, a history tape is the minute path alone, as it was measured
    assert mh.load(part)[1]["ETH-2"].prints_from_ms is None

    # again: only what is missing is asked for
    log.clear()
    _history_trades({**pages, "SOL-1": [[trade(9, int((older - 400) * 1000))]]}, log=log)
    assert asked(log) == ["SOL-1"] and mh.status()["trades"]["markets"] == 4
    log.clear()
    _history_trades(pages, log=log)
    assert log == [] and "already" in mh.status()["message"]


def test_trades_are_fetched_for_the_chosen_coins_only():
    _downloaded(("BTC-2", "BTC", CLOSE), ("ETH-2", "ETH", CLOSE))
    log = []
    _history_trades({"ETH-2": [[trade(1, OPEN_MS + 5)]]}, assets=["ETH"], log=log)
    assert asked(log) == ["ETH-2"]


def test_no_markets_and_a_full_tape_are_said_not_hidden(monkeypatch):
    _history_trades({})
    assert "Download the price history first" in mh.status()["message"]
    _downloaded(("ETH-2", "ETH", CLOSE))
    monkeypatch.setattr(pp, "worth_keeping_from", lambda _now: None)    # the tape keeps no trades
    log = []
    _history_trades({"ETH-2": [[trade(1, OPEN_MS + 5)]]}, log=log)
    assert log == [] and "recording is full" in mh.status()["message"]


def test_a_market_this_app_recorded_is_not_downloaded_twice():
    """The background download and the clicked one write the same store."""
    _downloaded(("ETH-2", "ETH", CLOSE))
    pt.save_prints("ETH-2", [[OPEN_MS + 5, 450, 1, 1.0]], True, OPEN_MS)
    log = []
    _history_trades({}, log=log)
    assert log == []


def test_trades_the_live_feed_happened_to_record_are_not_passed_off_as_a_list():
    """A recording can have holes nobody sees. On a market called history its
    trades would read as "nothing else traded"."""
    _downloaded(("ETH-2", "ETH", CLOSE))
    pt._write([("ETH-2", [], [[OPEN_MS + 5, 450, 1, 1.0]])])
    assert pt.load_prints(["ETH-2"]) == {"ETH-2": ([[OPEN_MS + 5, 450, 1, 1.0]], None)}
    tape = mh.load(mh.markets(2), prints=True)[1]["ETH-2"]
    assert tape.prints_complete_from_ms is None and tape.trades(0, CLOSE) == []


def test_the_cost_is_known_before_the_click_and_a_week_is_the_most(monkeypatch):
    """45 days of every coin's trades is about 327,000 requests and 8 GB."""
    all_day = mh.trade_cost(1)
    assert all_day["requests"] == sum(c[0] for c in mh.TRADE_COST_PER_DAY.values()) == 7250
    assert mh.trade_cost(1, ["BTC"])["requests"] / all_day["requests"] == pytest.approx(0.70, abs=0.01)
    assert mh.trade_cost(7, ["ETH", "SOL"]) == {
        "requests": 7 * 805, "megabytes": pytest.approx(147.7), "minutes": pytest.approx(7 * 805 * 0.09 / 60, abs=0.1)}
    st = mh.status()
    assert st["tradeCostPerDay"]["BTC"] == [5070, 130.0] and st["maxTradeDays"] == 7
    seen = []

    async def fake(_client, days, _allowed, assets):
        seen.append((days, assets))

    class Client:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            pass
    monkeypatch.setattr(mh, "_download_trades", fake)
    monkeypatch.setattr(mh.httpx, "AsyncClient", Client)

    async def go():
        out = mh.start_trades(99, lambda: True, ["ETH"])
        assert out["kind"] == "trades" and out["running"]
        assert pp._foreground == 0                          # the task has not started yet
        await mh._task
    run(go())
    assert seen == [(7, ["ETH"])] and pp._foreground == 0 and not mh.status()["running"]


def test_the_screen_asks_for_trades_of_the_coins_under_test(monkeypatch):
    import service
    seen = []
    monkeypatch.setattr(mh, "start_trades", lambda days, allowed, coins: seen.append((days, coins)) or {})
    monkeypatch.setattr(service.STATE, "cfg", {"crypto15m_assets": ["BTC", "ETH", "SOL"]})
    run(service._h_history_start({"kind": "trades", "sinceDays": 3,
                                  "config": {"crypto15m_assets": ["ETH", "SOL"]}}))
    run(service._h_history_start({"kind": "trades"}))
    assert seen == [(3, ["ETH", "SOL"]), (1, ["BTC", "ETH", "SOL"])]


# ───────── P3: a recording that claims no more than it holds ─────────────────

def test_downloaded_trades_are_not_counted_as_this_apps_recording():
    """Before: status() took the oldest row of any kind. With the trades of
    downloaded markets on the same tape, the screen would say "exact prices
    since" a day the app recorded nothing on."""
    ms = int(time.time() * 1000)
    pt.save_prints("HISTORY-ONLY", [[ms - 6 * 86_400_000, 450, 1, 1.0]], True, ms - 6 * 86_400_000)
    st = pt.status()
    assert st["since_ms"] is None and st["markets"] is None and st["bytes"] > 0
    assert pt.prints_status() == {"since_ms": ms - 6 * 86_400_000, "markets": 1, "listed": 1, "fit": True}
    pt._write([("MINE", [[ms - 1000, 840, 860, 5, 5, None]], [[ms - 900, 850, 0, 1.0]])])
    st = pt.status()
    assert st["since_ms"] == ms - 1000 and st["markets"] == 1
    assert pt.prints_status()["markets"] == 2 and pt.prints_status()["listed"] == 1


def test_a_tape_that_keeps_no_trades_says_so(monkeypatch):
    """Before: a tape full with prices alone dropped every trade at each prune
    and nothing told the screen. It showed "exact prices since" a date while
    no order on those days had a trade to be checked on."""
    assert pt.prints_status() == {"since_ms": None, "markets": None, "listed": None, "fit": None}
    ms = int(time.time() * 1000)
    for i in range(3):
        at = ms - (3 - i) * 900_000
        pt._write([(f"M{i}", [[at + k * 1000, 840, 860, 5, 5, None] for k in range(60)], [])])
        pt.save_prints(f"M{i}", [[at + k * 500, 840, 0, 1.0] for k in range(40)], True, at)
    assert pt.prints_status()["fit"] is True and pt.prints_status()["markets"] == 3
    with pt._conn() as c:
        prices = c.execute("SELECT SUM(length(data) + 80) FROM tape WHERE kind IS NOT 't'").fetchone()[0]
    pt.prune(max_bytes=prices - 1)                          # not even the prices fit
    assert pt.prints_status() == {"since_ms": None, "markets": None, "listed": None, "fit": False}
    db.init_db()
    monkeypatch.setattr(rec, "_quality", (-1e9, {}))
    assert rec.quality()["tapeTrades"] == {"sinceMs": None, "markets": None, "listed": None, "fit": False}


def test_a_live_trade_without_the_old_side_field_is_recorded(monkeypatch):
    """Before: only the deprecated `taker_side` was read. The day Kalshi stops
    sending it, every live trade would be dropped without a word."""
    monkeypatch.setattr(pt, "_markets", {"T": pt._Market("ETH", CLOSE)})
    pt.on_trade({"ticker": "T", "taker_outcome_side": "no", "yes_price_dollars": "0.4400",
                 "count_fp": "3", "created_time": OPEN_MS + 7})
    assert pt._markets["T"].trades == [[OPEN_MS + 7, 440, 0, 3.0]]


def test_ticks_whose_trend_fields_were_rebuilt_are_marked(monkeypatch):
    """Before: the backfill wrote into the same columns as the recorder and
    left no trace. Its values end up to a minute before the tick, and nothing
    could tell them from what the engine saw live."""
    db.init_db()
    with db.get_db() as conn:
        for ticker, asset in (("A", "ETH"), ("A", "ETH"), ("B", "SOL")):
            db.insert_crypto15m_tick(conn, {"ticker": ticker, "asset": asset, "mins_left": 5.0,
                                            "kalshi_env": "production"})
    assert crypto15m_backfill.backfilled(["A", "B", "C"]) == {"A": (0, 2), "B": (0, 1)}

    async def candles(asset, _client, _end_ms):
        return ([1.0] * 5, [1.0] * 5) if asset == "ETH" else ([], [])

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            pass
    monkeypatch.setattr(crypto15m_backfill, "_fetch_candles", candles)
    monkeypatch.setattr(crypto15m_backfill.httpx, "AsyncClient", Client)
    monkeypatch.setattr(crypto15m_backfill.indicators, "compute",
                        lambda closes, _vols: {"priceVsVwapPct": 0.5} if closes else {})
    out = run(crypto15m_backfill.backfill())
    assert out["rowsUpdated"] == 2 and out["noData"] == 1
    with db.get_db() as conn:                               # a tick recorded live afterwards
        db.insert_crypto15m_tick(conn, {"ticker": "A", "asset": "ETH", "mins_left": 4.0,
                                        "price_vs_vwap_pct": 0.1, "kalshi_env": "production"})
    assert crypto15m_backfill.backfilled(["A", "B"]) == {"A": (2, 3), "B": (0, 1)}


# ───────── what a review found ──────────────────────────────────────────────

def _clicked(monkeypatch, client, days=2):
    """A trades download as the click starts it, to its last message."""
    monkeypatch.setattr(mh.httpx, "AsyncClient", lambda **_kw: client)
    run(mh._run(lambda c: mh._download_trades(c, days, lambda: True, None)))
    return mh.status()


def test_a_clicked_download_stops_when_kalshi_refuses_three_times_in_a_row(monkeypatch):
    """Before: a refusal was 'this market cannot be read, the next one can'.
    With Kalshi answering 403 to everything, 48 markets cost 49 requests, the
    message was 'Done.', and a week of all coins would have sent about 4,700
    requests into the block."""
    names = [f"ETH-{i}" for i in range(8)]
    _downloaded(*[(t, "ETH", CLOSE - 900 * i) for i, t in enumerate(names)])
    log = []
    st = _clicked(monkeypatch, kalshi({}, log, refuse=set(names), status=403))
    assert asked(log) == names[:3]
    assert st["message"] == "Kalshi refused the request (HTTP 403). Stopped. Try again later."
    assert not st["running"] and st["done"] == 2
    assert pt.prints_none(names, 0) == set()                # nothing was learned about these markets
    # One odd market in three is skipped, as before: never three in a row.
    log.clear()
    good = {t: [[trade(1, OPEN_MS + 5)]] for t in names}
    st = _clicked(monkeypatch, kalshi(good, log, refuse={names[0], names[1], names[3], names[4]}, status=403))
    assert asked(log) == names and st["message"].startswith("Done. For 4 of 8 markets no trades were stored")
    # "Not found" is about the one market, however often it comes.
    log.clear()
    st = _clicked(monkeypatch, kalshi({}, log, refuse=set(names), status=404))
    assert len(asked(log)) == 4 and st["message"].startswith("Done.")


def test_the_worker_leaves_kalshi_alone_after_three_refusals(recorded, monkeypatch):
    """Before: the background download asked for every market it knew, once
    each, while every answer was a refusal, and again after each app start."""
    names = [f"M{i}" for i in range(8)]
    for i, name in enumerate(names):
        recorded(name, i * 900)
    monkeypatch.setattr(pp.time, "time", lambda: CLOSE + 3600)
    log = []

    async def a_while():
        for _ in range(40):
            await asyncio.sleep(0.005)
    _worker(monkeypatch, {}, lambda: True, log, during=a_while, refuse=set(names), status=403)
    assert asked(log) == names[:3]
    assert pp._REFUSED_PAUSE_SEC >= 3600 and pt.prints_none(names, 0) == set()


def test_a_market_that_gave_nothing_is_not_asked_for_again_at_the_next_start(recorded, monkeypatch):
    """Before: what had been tried was kept in memory only. A market Kalshi
    lists no trades for cost a request at every app start, an unreadable list
    its pages, and a cut list near the archive date up to 120 pages that were
    then thrown away."""
    recorded("EMPTY", 0)
    recorded("ODD", 900)
    recorded("GOOD", 1800)
    now = [CLOSE + 3600]
    monkeypatch.setattr(pp.time, "time", lambda: now[0])
    pages = {"GOOD": [[trade(1, OPEN_MS + 5)]], "ODD": [[trade(2, OPEN_MS + 5, taker_side="maybe")]]}
    log = []
    _worker(monkeypatch, pages, lambda: bool(pt.prints_span(["GOOD"])), log)
    assert asked(log) == ["EMPTY", "ODD", "GOOD"]
    assert pt.prints_none(["EMPTY", "ODD", "GOOD"], 0) == {"EMPTY", "ODD"}
    assert pt.prints_done(["EMPTY", "ODD"]) == set()         # never "the whole list is here"

    async def a_while():
        for _ in range(30):
            await asyncio.sleep(0.005)
    log.clear()
    _worker(monkeypatch, pages, lambda: True, log, during=a_while)      # the app was started again
    assert asked(log) == []
    # A day later each is worth one more try, and a list that is there now is kept.
    now[0] += 86400 + 60
    pages["EMPTY"] = [[trade(3, OPEN_MS + 9)]]
    log.clear()
    _worker(monkeypatch, pages, lambda: bool(pt.prints_span(["EMPTY"])) and len(asked(log)) == 2, log)
    assert asked(log) == ["EMPTY", "ODD"]
    assert pt.prints_none(["EMPTY"], 0) == set() and pt.prints_span(["EMPTY"]) == {"EMPTY": (OPEN_MS, False)}


def test_a_click_does_not_ask_again_for_markets_kalshi_listed_no_trades_for():
    _downloaded(("ETH-2", "ETH", CLOSE), ("SOL-2", "SOL", CLOSE))
    pages = {"ETH-2": [[trade(1, OPEN_MS + 5)]]}
    log = []
    _history_trades(pages, log=log)
    assert asked(log) == ["ETH-2", "SOL-2"] and "1 of 2 markets" in mh.status()["message"]
    log.clear()
    _history_trades(pages, log=log)
    assert log == []
    assert mh.status()["message"] == ("Done. These markets already have their trades, except 1 for which "
                                      "Kalshi listed none when it was asked in the last day.")


def test_a_damaged_allowance_file_does_not_switch_the_limit_off(monkeypatch):
    """Before: a file holding NaN loaded as NaN, and NaN plus anything is never
    over the limit: the download had no allowance from then on, and saved the
    NaN back. Negative numbers loaded as they were."""
    now = [1_800_000_000.0]
    monkeypatch.setattr(pp, "_now", lambda: now[0])
    for bad in ('{"at": 1800000000.0, "bytes": NaN, "requests": NaN}',
                '{"at": 1800000000.0, "bytes": -1e12, "requests": -1e9}',
                '{"at": NaN, "bytes": 5, "requests": 5}', '{"at": "x"}', "[1, 2]", "not json"):
        monkeypatch.setattr(pp, "_spent", {})
        pp._spent_path().write_text(bad)
        pp._load_spent()
        assert not pp._over_limit(), bad
        pp._add_spent(pp.DAILY_BYTES)
        assert pp._over_limit(), bad
        assert all(isinstance(v, float) and v == v and v >= 0 for v in pp._spent.values()), bad
    # More than a day's worth is a day's worth, and a time in the future is now.
    monkeypatch.setattr(pp, "_spent", {})
    pp._spent_path().write_text(json.dumps({"at": now[0] + 30 * 86400, "bytes": 1e15, "requests": 1e9}))
    pp._load_spent()
    assert pp._over_limit()
    now[0] += 86400 + 1
    assert not pp._over_limit()


def test_the_allowance_is_a_rate_and_the_first_day_can_spend_twice_of_it(monkeypatch):
    """Not a change: a count, so that what the allowance is called matches what
    it does. '4,000 requests and 100 MB a day' is what comes back in 24 hours.
    A full allowance can be spent at once on top of that, so the first 24
    hours with unlimited work take up to twice as much, and no day more."""
    now = [1_800_000_000.0]
    monkeypatch.setattr(pp, "_now", lambda: now[0])
    page, start, days = 28_656, now[0], [[0, 0] for _ in range(4)]     # a full page as measured on the wire
    while now[0] < start + 4 * 86400:
        if pp._over_limit():
            now[0] += 60.0
            continue
        pp._add_spent(page)
        day = days[int((now[0] - start) // 86400)]
        day[0] += 1
        day[1] += page
        now[0] += 2.0                                       # _PACE_SEC as it ships
    assert pp.DAILY_REQUESTS < days[0][0] <= 2 * pp.DAILY_REQUESTS
    assert pp.DAILY_BYTES < days[0][1] <= 2 * pp.DAILY_BYTES + page
    for n, size in days[1:]:
        assert n <= pp.DAILY_REQUESTS and 0.95 * pp.DAILY_BYTES < size <= pp.DAILY_BYTES + page


def test_a_test_on_recordings_says_when_trend_values_were_filled_in_afterwards():
    """Before: the backfill tool marked the ticks it wrote and nothing read
    the mark, so a backtest on rebuilt trend values still passed them off as
    what the bot saw."""
    import replay
    db.init_db()
    with db.get_db() as conn:
        for ticker in ("A", "A", "A", "B"):
            db.insert_crypto15m_tick(conn, {"ticker": ticker, "asset": "ETH", "mins_left": 5.0,
                                            "kalshi_env": "production"})
    # A database the tool never ran on has no mark to read.
    assert replay.backfill_caveat(["A", "B"], {"ema12", "upAsk"}) is None
    with db.get_db() as conn:
        crypto15m_backfill._ensure_mark(conn)
        conn.execute(f"UPDATE crypto15m_ticks SET {crypto15m_backfill.MARK_COL} = 1 WHERE id IN "
                     "(SELECT id FROM crypto15m_ticks WHERE ticker = 'A' LIMIT 2)")
    said = replay.backfill_caveat(["A", "B"], {"ema12", "priceVsVwapPct", "upAsk"})
    assert said.startswith("2 of 4 recorded price checks in these markets had their trend values filled in afterwards")
    assert "This test read ema12, priceVsVwapPct, so what hangs on them" in said
    assert replay.backfill_caveat(["A", "B"], {"upAsk", "minsLeft"}) is None      # read no trend value
    assert replay.backfill_caveat(["B"], {"ema12"}) is None                       # none of its rows is marked
    # And a backtest on these recordings says it, when its rules read such a value.
    from config import merge_with_defaults
    with db.get_db() as conn:
        conn.execute("INSERT INTO crypto15m_signals (ticker, asset, close_time, resolved, up_won, kalshi_env) "
                     "VALUES ('KXETH15M-Q', 'ETH', '2026-07-03T12:15:00Z', 1, 1, 'production')")
        for sec, bid in ((0, .84), (290, .97)):
            conn.execute(
                "INSERT INTO crypto15m_ticks (ticker, asset, observed_at, mins_left, yes_bid, yes_ask, up_prob, "
                f"kalshi_env, {crypto15m_backfill.MARK_COL}) VALUES ('KXETH15M-Q', 'ETH', ?, ?, ?, ?, ?, "
                "'production', 1)", (f"2026-07-03 12:{10 + sec // 60}:{sec % 60:02d}", 5 - sec / 60, bid, bid + .01, bid))
    base = {"crypto15m_direction_mode": "favorite", "crypto15m_entry_threshold": 0.8,
            "crypto15m_entry_style": "taker"}
    rules = {"crypto15m_use_rules": True,
             "crypto15m_rules": [{"field": "priceVsVwapPct", "op": ">", "value": 0.0}]}
    told = replay.replay(merge_with_defaults({**base, **rules}), since_days=3650)["caveats"]
    assert [c for c in told if c.startswith("2 of 2 recorded price checks in these markets had their trend values")]
    plain = replay.replay(merge_with_defaults(base), since_days=3650)
    assert plain["n"] == 1 and not any("filled in afterwards" in c for c in plain["caveats"])
