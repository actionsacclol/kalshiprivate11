"""Kalshi's public trade list, fetched for the markets the user recorded."""
import asyncio
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

import httpx
import pytest

import price_tape
import public_prints as pp

CLOSE = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc).timestamp()
SINCE = int((CLOSE - 480) * 1000)
ENDED = {"cursor": "", "trades": []}


def _t(i, off_ms, px="0.4500", side="yes", n="2.50", **kw):
    at = datetime.fromtimestamp(CLOSE - 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return {"trade_id": str(i), "created_time": f"{at}.{off_ms:03d}999Z", "count_fp": n,
            "yes_price_dollars": px, "taker_side": side, "is_block_trade": False, **kw}


def _ms(off):
    return int((CLOSE - 60) * 1000) + off


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    for name in ("_PACE_SEC", "_LOW_BUDGET_PAUSE_SEC", "_HOLD_SEC", "_MAX_WAIT_SEC", "_IDLE_SEC"):
        monkeypatch.setattr(pp, name, 0.0)
    monkeypatch.setattr(pp, "_spent", {})
    monkeypatch.setattr(pp.db, "db_path", lambda: tmp_path / "k.db")


def _client(pages, log=None):
    """pages: path -> responses in order; the last one repeats."""
    def handle(req):
        path = req.url.path.removeprefix("/trade-api/v2")
        if log is not None:
            log.append((path, dict(req.url.params)))
        left = pages.get(path) or [ENDED]
        body = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(body, httpx.Response):
            return body

        async def stream():    # streamed, so httpx counts the bytes
            yield json.dumps(body).encode()
        return httpx.Response(200, content=stream())
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def _fetch(pages, cutoff=CLOSE - 10 * 86400, log=None):
    return asyncio.run(pp.fetch(_client(pages, log), "T", CLOSE, SINCE, cutoff, lambda: True))


def test_pages_are_joined_merged_and_blocks_dropped():
    log = []
    got = _fetch({pp._LIVE: [
        {"cursor": "c1", "trades": [_t(3, 20, side="no"), _t(9, 30, is_block_trade=True)]},
        {"cursor": "", "trades": [_t(2, 10), _t(1, 10)]}]}, log=log)
    assert got == [[_ms(10), 450, 1, 5.0], [_ms(20), 450, 0, 2.5]]
    assert [p.get("cursor") for _path, p in log] == [None, "c1"]
    assert log[0][1]["min_ts"] == str(SINCE // 1000)


def test_near_the_cutoff_both_lists_are_asked_and_a_trade_counts_once():
    got = _fetch({pp._LIVE: [{"cursor": "", "trades": [_t(1, 10), _t(2, 11)]}],
                  pp._ARCHIVE: [{"cursor": "", "trades": [_t(1, 10), _t(3, 12)]}]}, cutoff=CLOSE)
    assert [p[0] for p in got] == [_ms(10), _ms(11), _ms(12)]
    assert all(p[3] == 2.5 for p in got)


def test_old_markets_use_the_archive_and_fall_back_when_it_is_empty():
    log = []
    one = {"cursor": "", "trades": [_t(1, 10)]}
    assert _fetch({pp._ARCHIVE: [one]}, cutoff=CLOSE + 10 * 86400, log=log)
    assert [p for p, _ in log] == [pp._ARCHIVE]
    assert _fetch({pp._LIVE: [one]}, cutoff=CLOSE + 10 * 86400)


def test_a_list_that_is_empty_or_never_ends_is_not_a_result(monkeypatch):
    assert _fetch({}) is None
    monkeypatch.setattr(pp, "_MAX_PAGES", 3)
    assert _fetch({pp._LIVE: [{"cursor": "more", "trades": [_t(1, 10)]}]}) is None


def test_an_unreadable_trade_fails_the_market():
    with pytest.raises(ValueError):
        _fetch({pp._LIVE: [{"cursor": "", "trades": [_t(1, 10, side="?")]}]})


def test_429_is_retried_and_an_unreachable_kalshi_gives_up():
    one = {"cursor": "", "trades": [_t(1, 10)]}
    assert len(_fetch({pp._LIVE: [httpx.Response(429), httpx.Response(502), one]})) == 1
    with pytest.raises(pp._GaveUp):
        _fetch({pp._LIVE: [httpx.Response(429)]})


def test_waits_follow_the_headers(monkeypatch):
    monkeypatch.setattr(pp, "_MAX_WAIT_SEC", 300.0)
    monkeypatch.setattr(pp, "_PACE_SEC", 2.0)
    monkeypatch.setattr(pp, "_LOW_BUDGET_PAUSE_SEC", 10.0)

    def r(**h):
        return httpx.Response(429, headers={k.replace("_", "-"): v for k, v in h.items()})
    assert pp._backoff_sec(0, r(retry_after="30", x_ratelimit_reset="60")) == 30
    assert pp._backoff_sec(0, r(x_ratelimit_reset="60")) == 60
    assert pp._backoff_sec(0, r(x_ratelimit_reset="0.25")) == 5
    assert pp._backoff_sec(0, r(retry_after="Wed, 21 Oct 2026 07:28:00 GMT")) == 5
    assert pp._backoff_sec(9, r()) == 300
    assert pp._pace_sec(r(x_ratelimit_remaining="299", x_ratelimit_limit="600")) == 10
    assert pp._pace_sec(r(x_ratelimit_remaining="300", x_ratelimit_limit="600")) == 2
    assert pp._pace_sec(r()) == 2


def test_the_daily_limit_survives_a_restart_and_comes_back_within_a_day(monkeypatch):
    # Round 4: the allowance comes back evenly over 24 hours instead of all at
    # once at midnight UTC (see test_audit3_prints.py for why).
    pp._add_spent(pp.DAILY_BYTES)
    assert pp._over_limit()
    pp._save_spent()
    monkeypatch.setattr(pp, "_spent", {})
    assert not pp._over_limit()
    pp._load_spent()
    assert pp._over_limit()
    later = pp.time.time() + 86400
    monkeypatch.setattr(pp, "_now", lambda: later)
    assert not pp._over_limit()


def test_the_whole_quarter_hour_is_fetched_whatever_the_entry_window():
    # Round 4: it was the last 8 minutes, or the longest entry window in use.
    assert pp._since_ms(CLOSE) == int((CLOSE - 900) * 1000)


@pytest.fixture
def recorded(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE crypto15m_signals (ticker, asset, close_time, kalshi_env)")
    conn.execute("CREATE TABLE crypto15m_ticks (ticker)")

    def add(ticker, ago, asset="ETH", ticks=True):
        iso = datetime.fromtimestamp(CLOSE - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute("INSERT INTO crypto15m_signals VALUES (?,?,?,'production')", (ticker, asset, iso))
        if ticks:
            conn.execute("INSERT INTO crypto15m_ticks VALUES (?)", (ticker,))

    @contextmanager
    def get_db():
        yield conn
    saved = {}
    monkeypatch.setattr(pp.db, "get_db", get_db)
    monkeypatch.setattr(price_tape, "status",
                        lambda: {"since_ms": None, "bytes": None, "markets": None}, raising=False)
    monkeypatch.setattr(price_tape, "prints_done", lambda ts, since=None: set(ts) & set(saved), raising=False)
    monkeypatch.setattr(price_tape, "save_prints",
                        lambda t, p, complete, since_ms=None: saved.update({t: (p, complete, since_ms)}),
                        raising=False)
    add.saved = saved
    return add


def test_newest_recorded_markets_first_btc_last_without_done_open_or_expired(recorded, monkeypatch):
    recorded("OLD", 2000)
    recorded("NEW", 1000)
    recorded("BTC", 1000, asset="BTC")
    recorded("NOTICKS", 1000, ticks=False)
    recorded("JUST-CLOSED", 100)
    recorded("EXPIRED", 60 * 86400)
    recorded("DONE", 1500)
    recorded.saved["DONE"] = ()
    tried = set()
    # Round 4: BTC is fetched too, after the other coins (it costs fourteen of them).
    assert [t for t, _c in pp._todo(tried, CLOSE)] == ["NEW", "OLD", "BTC"]
    assert tried == {"DONE"}
    # A full tape would drop anything older than the prints it already holds.
    monkeypatch.setattr(price_tape, "status", lambda: {
        "since_ms": (CLOSE - 1200) * 1000, "bytes": price_tape.MAX_BYTES, "markets": 1})
    monkeypatch.setattr(price_tape, "prints_floor_ms", lambda: None)
    monkeypatch.setattr(price_tape, "oldest_prints_ms", lambda: (CLOSE - 1200) * 1000)
    assert [t for t, _c in pp._todo(set(), CLOSE)] == ["NEW", "BTC"]
    # Where its oldest PRICE starts says nothing about prints (audit 2, money
    # re-check 4): that was the fallback, and it let every market through.
    monkeypatch.setattr(price_tape, "oldest_prints_ms", lambda: None)
    assert [t for t, _c in pp._todo(set(), CLOSE)] == ["NEW", "OLD", "BTC"]


def _work(monkeypatch, pages, until, should_run=lambda: True, log=None):
    monkeypatch.setattr(pp.time, "time", lambda: CLOSE)
    client = _client(pages, log)
    monkeypatch.setattr(pp.httpx, "AsyncClient", lambda **_kw: client)

    async def go():
        job = asyncio.create_task(pp.run_worker(should_run))
        for _ in range(2000):
            await asyncio.sleep(0.001)
            if job.done() or until():
                break
        assert not job.done()
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    asyncio.run(go())
    assert client.is_closed


def test_worker_saves_each_market_once_and_survives_a_bad_one(recorded, monkeypatch):
    recorded("BAD", 1000)
    recorded("GOOD", 2000)
    bad = {"cursor": "", "trades": [_t(1, 10, side="?")]}
    good = {"cursor": "", "trades": [_t(1, 10)]}
    cut = {"trades_created_ts": "2026-11-02T00:00:00Z"}
    log = []
    _work(monkeypatch, {"/historical/cutoff": [cut], pp._LIVE: [bad, good]},
          lambda: "GOOD" in recorded.saved and pp._spent_path().exists(), log=log)
    since = int((CLOSE - 2000 - 900) * 1000)       # round 4: the whole quarter-hour, not 8 minutes
    assert recorded.saved == {"GOOD": ([[_ms(10), 450, 1, 2.5]], True, since)}
    assert [p["ticker"] for path, p in log if path == pp._LIVE] == ["BAD", "GOOD"]
    assert json.loads(pp._spent_path().read_text())["bytes"] > 0


def test_worker_sends_nothing_while_it_may_not_run(recorded, monkeypatch):
    recorded("A", 1000)
    asked, log = [], []

    def no():
        asked.append(1)
        raise RuntimeError("service not ready")
    _work(monkeypatch, {}, lambda: len(asked) > 5, should_run=no, log=log)
    assert log == []
