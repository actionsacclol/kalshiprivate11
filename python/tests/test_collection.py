"""Recording: what is collected, how it is resolved, and what a reset keeps."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import crypto15m
import crypto15m_record as rec
import db
import heavy_jobs
import kalshi_api
import kalshi_auth
import kalshi_ws
import poll_clock
import price_tape
import scanner
import service
import trader

run = asyncio.run


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    path = tmp_path / "data" / "krypt-trader.db"
    path.parent.mkdir()
    monkeypatch.setattr(db, "db_path", lambda: path)
    db.init_db()
    monkeypatch.setattr(crypto15m, "known_windows", {})
    monkeypatch.setattr(rec, "_tries", {})
    monkeypatch.setattr(rec, "_backfill_below", None)
    monkeypatch.setattr(rec, "_quality", (-1e9, {}))
    for name in ("_seen_to", "_coverage", "_asked_at"):
        monkeypatch.setattr(scanner, name, {})
    monkeypatch.setattr(poll_clock, "_last", None)
    poll_clock._gaps.clear()
    yield path
    poll_clock._gaps.clear()


def _kalshi(monkeypatch, live: dict, archive: dict | None = None) -> list:
    """Kalshi's two market lists. None as `live` = nobody answers."""
    calls: list = []

    async def _get(url, params=None):
        path = url.replace(kalshi_api.PUBLIC_BASE, "")
        calls.append((path, params))
        if live is None:
            return None
        source = archive or {} if path.startswith("/historical") else live
        return {"markets": [{"ticker": t, **source[t]}
                            for t in params["tickers"].split(",") if t in source]}

    monkeypatch.setattr(kalshi_api, "_pub_get", _get)
    return calls


def _rows(sql: str) -> list[dict]:
    with db.get_db() as conn:
        return [dict(r) for r in conn.execute(sql)]


# ───────── windows ──────────────────────────────────────────────────────────

def _asset(ticker, asset, close_epoch, has=True):
    return {"asset": asset, "hasMarket": has, "ticker": ticker if has else None,
            "closeTime": datetime.fromtimestamp(close_epoch, timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ") if has else None}


def test_a_failed_fetch_keeps_a_live_market_subscribed(fresh_db, monkeypatch):
    close = kalshi_auth.server_now() // 1 + 300
    answers = [[_asset("BTC-1", "BTC", close)], [_asset(None, "BTC", close, has=False)]]

    async def _spots():
        return {}, "x"

    async def _one(entry, *_a):
        return answers[0][0] if entry["asset"] == "BTC" else crypto15m._blank_asset(entry, None)

    monkeypatch.setattr(crypto15m, "fetch_spots", _spots)
    monkeypatch.setattr(crypto15m, "_asset_snapshot", _one)
    monkeypatch.setattr(crypto15m, "_snapshot_cache", {"at": 0.0, "data": None})
    run(crypto15m.snapshot({}))
    answers.pop(0)
    crypto15m._snapshot_cache["at"] = 0.0
    snap = run(crypto15m.snapshot({}))
    assert not any(a.get("hasMarket") for a in snap["assets"])
    assert crypto15m.active_tickers() == {"BTC-1"}
    monkeypatch.setattr(kalshi_auth, "server_now", lambda: close + 6)
    assert crypto15m.active_tickers() == set()


def test_the_next_window_is_subscribed_early_but_never_traded(fresh_db, monkeypatch):
    opens = 1_800_000_000 // 900 * 900 + 900
    clock = [opens - 200.0]
    monkeypatch.setattr(kalshi_auth, "server_now", lambda: clock[0])
    monkeypatch.setattr(crypto15m, "_snapshot_cache", {"at": 0.0, "data": {"assets": []}})
    monkeypatch.setattr(price_tape, "_enabled", True)
    monkeypatch.setattr(price_tape, "_markets", {})
    calls = []

    async def _get(url, params=None):
        calls.append(params["series_ticker"])
        end = datetime.fromtimestamp(opens + 900, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"markets": [{"ticker": params["series_ticker"] + "-N", "close_time": end}]}

    monkeypatch.setattr(kalshi_api, "_pub_get", _get)
    assert not crypto15m.next_windows_due()
    clock[0] = opens - 60.0
    assert crypto15m.next_windows_due()
    run(crypto15m.learn_next_windows())
    assert len(calls) == len(crypto15m.SERIES) == len(price_tape._markets)
    assert not crypto15m.next_windows_due()          # asked once, not every pass
    assert "KXBTC15M-N" in crypto15m.active_tickers()
    assert crypto15m._snapshot_cache["data"] == {"assets": []}


def test_the_strike_says_where_it_came_from(monkeypatch, fresh_db):
    now = kalshi_auth.server_now()
    market = {"ticker": "T", "close_time": _asset("T", "BTC", now // 1 + 800)["closeTime"],
              "yes_bid_dollars": "0.4", "yes_ask_dollars": "0.5"}

    async def _markets(**_k):
        return [market], ""

    monkeypatch.setattr(kalshi_api, "fetch_markets", _markets)
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: None)
    cfg = {"crypto15m_indicator_detect": False}
    snap = lambda spot: run(crypto15m._asset_snapshot(crypto15m.SERIES[0], spot, cfg, now))
    monkeypatch.setattr(crypto15m, "_window_open", {})
    assert snap(None)["strikeSource"] is None
    early = snap(100.0)
    assert (early["strikeUsd"], early["strikeSource"]) == (100.0, "open")
    market["floor_strike"] = 101.0
    assert snap(100.0)["strikeSource"] == "kalshi"
    # No order book reader was passed, so `early` holds Kalshi's list price, and
    # that is no longer saved as a tick. Say it was read from the book.
    assert early["quoteSource"] == "list"
    rec._capture_ticks({"assets": [{**early, "quoteSource": "book"}]}, "production")
    assert _rows("SELECT strike_source FROM crypto15m_ticks") == [{"strike_source": "open"}]


# ───────── 15m outcomes ─────────────────────────────────────────────────────

def _signal(ticker, close="2026-01-01T00:00:00Z"):
    with db.get_db() as conn:
        db.insert_crypto15m_signal(conn, {"ticker": ticker, "asset": "BTC",
                                          "close_time": close, "kalshi_env": "production"})


def test_outcomes_come_in_one_batch_with_the_archive_behind_it(fresh_db, monkeypatch):
    for t in ("NEW", "OLD", "SPLIT", "ODD", "GONE"):
        _signal(t)
    _signal("RUNNING", "2099-01-01T00:00:00Z")
    done = {"status": "finalized", "settlement_ts": "2026-01-01T00:00:04Z"}
    calls = _kalshi(monkeypatch, {
        "NEW": {**done, "result": "yes", "expiration_value": "79,604.96", "floor_strike": 79600.0},
        "SPLIT": {**done, "result": "scalar", "settlement_value_dollars": "0.5000"},
        "ODD": {**done, "result": "yes", "expiration_value": "5", "floor_strike": 6},
    }, {"OLD": {**done, "result": "no", "expiration_value": "5", "floor_strike": 6}})
    assert run(rec.resolve()) == 4
    assert [c[0] for c in calls] == ["/markets", "/historical/markets"]
    assert "RUNNING" not in calls[0][1]["tickers"]
    got = {r["ticker"]: r for r in _rows("SELECT * FROM crypto15m_signals")}
    assert (got["NEW"]["up_won"], got["OLD"]["up_won"]) == (1, 0)
    assert got["NEW"]["expiration_value"] == pytest.approx(79604.96)
    assert got["NEW"]["settlement_ts"] == "2026-01-01T00:00:04Z"
    for t in ("SPLIT", "ODD"):      # settled, and out of every backtest
        assert (got[t]["resolved"], got[t]["up_won"]) == (1, None)
    assert got["GONE"]["resolved"] == 0


def test_a_market_that_never_answers_is_not_asked_every_pass(fresh_db, monkeypatch):
    for i in range(70):
        _signal(f"T{i:02}")
    calls = _kalshi(monkeypatch, {})
    run(rec.resolve())
    run(rec.resolve())
    run(rec.resolve())
    asked = [t for path, p in calls if path == "/markets" for t in p["tickers"].split(",")]
    assert len(asked) == len(set(asked)) == 70


def test_old_rows_get_their_settlement_value_once(fresh_db, monkeypatch):
    _signal("A")
    with db.get_db() as conn:
        db.resolve_crypto15m_signal(conn, "A", up_won=1)
    monkeypatch.setattr(rec, "_backfill_below", 1 << 62)
    calls = _kalshi(monkeypatch, {"A": {
        "result": "yes", "status": "finalized", "expiration_value": "7", "floor_strike": 6,
        "settlement_ts": "x"}})
    for _ in range(3):
        run(rec.resolve())
    assert len(calls) == 1
    row = _rows("SELECT * FROM crypto15m_signals")[0]
    assert (row["up_won"], row["expiration_value"], row["settlement_ts"]) == (1, 7.0, "x")


# ───────── main-engine outcomes ─────────────────────────────────────────────

def _whale(ticker, side="yes", **kw):
    with db.get_db() as conn:
        return db.insert_whale_trade(conn, {
            "trade_id": f"{ticker}-{side}", "ticker": ticker, "taker_side": side,
            "count_fp": 100, "price": 0.6, "dollar_value": 60, "confidence": 70, **kw})


def test_signals_resolve_from_the_archive_and_from_fractions(fresh_db, monkeypatch):
    _whale("OLD")
    _whale("HALF")
    with db.get_db() as conn:
        conn.execute("UPDATE whale_trades SET created_at = datetime('now', '-50 days')")
        db.insert_alert(conn, {"ticker": "HALF", "direction": "no", "price": 0.6})
    _kalshi(monkeypatch,
            {"HALF": {"status": "finalized", "result": "scalar", "settlement_ts": "h",
                      "settlement_value_dollars": "0.5000"}},
            {"OLD": {"status": "finalized", "result": "yes", "settlement_ts": "o"}})
    assert run(scanner.resolve_whales_from_markets()) == 2
    assert run(scanner.resolve_alerts_from_markets()) == 1
    old, half = _rows("SELECT * FROM whale_trades ORDER BY ticker DESC")
    assert (old["outcome_correct"], old["pnl_estimate"], old["settled_at"]) == (1, pytest.approx(40), "o")
    assert half["outcome_correct"] is None and half["resolved"] == 1
    assert (half["resolved_price"], half["pnl_estimate"]) == (0.5, pytest.approx(-10))
    alert = _rows("SELECT * FROM alerts")[0]          # a NO bought at 40c paid 50c
    assert alert["outcome_correct"] is None
    assert alert["pnl_estimate"] == pytest.approx(0.1)
    stats = run(service._h_scannerStats({}))
    assert stats["whales"]["winRate"] == 100.0


def test_pending_signals_take_turns(fresh_db, monkeypatch):
    for i in range(5):
        _whale(f"T{i}")
    calls = _kalshi(monkeypatch, {})
    run(scanner.resolve_whales_from_markets(limit=3))
    run(scanner.resolve_whales_from_markets(limit=3))
    first, second = [set(p["tickers"].split(",")) for path, p in calls if path == "/markets"]
    assert first | second == {f"T{i}" for i in range(5)}


def test_no_answer_is_not_taken_for_archived(fresh_db, monkeypatch):
    calls = _kalshi(monkeypatch, None)
    assert run(scanner.fetch_markets_anywhere(["A"])) == {}
    assert len(calls) == 1


# ───────── what a signal remembers ──────────────────────────────────────────

def test_a_whale_keeps_its_print_and_arrival_time(fresh_db, monkeypatch):
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    monkeypatch.setattr(kalshi_ws, "recent_trades", lambda limit=1000: [
        {"trade_id": "t", "ticker": "KXA-1", "count_fp": "9000", "yes_price_dollars": "0.6",
         "no_price_dollars": "0.4", "taker_side": "yes", "created_time": now_ms - 400,
         "observed_ms": now_ms - 100}])

    async def _none(*_a, **_k):
        return {}

    async def _category(*_a):
        return "sports"

    monkeypatch.setattr(kalshi_api, "fetch_markets_map", _none)
    monkeypatch.setattr(scanner, "_resolve_category", _category)
    _n, rows = run(scanner.scan_whales({}))
    assert (rows[0]["print_ms"], rows[0]["seen_ms"]) == (now_ms - 400, now_ms - 100)
    assert rows[0]["yes_bid"] is rows[0]["book_ms"] is None


def test_the_traders_book_is_saved_after_the_orders(fresh_db, monkeypatch):
    first, second = _whale("KXA-1"), _whale("KXB-1")
    order: list[str] = []
    books = {"KXA-1": {"yes": [[55.0, 9]], "no": [[41.5, 9]]}, "KXB-1": {"yes": [], "no": []}}

    async def _book(ticker):
        return books[ticker]

    async def _balance(*_a, **_k):
        return 100_000, 0

    async def _place(**kw):
        order.append(kw["ticker"])
        assert _rows("SELECT * FROM whale_trades WHERE book_ms IS NOT NULL") == []
        return {"order": {"order_id": kw["ticker"], "status": "resting"}}

    monkeypatch.setattr(trader, "get_orderbook", _book)
    monkeypatch.setattr(trader, "refresh_balance", _balance)
    monkeypatch.setattr(trader, "place_limit_order", _place)
    from config import merge_with_defaults
    cfg = merge_with_defaults({
        "enable_trading": True, "trade_whales": True, "min_confidence_whale": 50,
        "min_edge_pts_whale": -50, "max_signal_age_sec": 600})
    run(trader.scan_for_trades(cfg))
    assert "KXA-1" in order
    got = {r["id"]: r for r in _rows("SELECT * FROM whale_trades")}
    assert (got[first]["yes_bid"], got[first]["yes_ask"]) == (0.55, 0.585)
    assert json.loads(got[first]["book_levels"]) == {"yes": [[55.0, 9.0]], "no": [[41.5, 9.0]]}
    assert got[second]["book_ms"] is None      # an empty read is unknown, not "no quote"
    with db.get_db() as conn:                  # a later try keeps the first book
        db.save_signal_book(conn, "whale_trades", first, {"yes_bid": 0.1, "yes_ask": 0.2, "book_ms": 9})
    assert _rows(f"SELECT yes_bid FROM whale_trades WHERE id={first}")[0]["yes_bid"] == 0.55


def test_a_price_without_sizes_gives_way_to_the_traders_book(fresh_db):
    a = _whale("KXA-1")
    with db.get_db() as conn:
        db.save_signal_book(conn, "whale_trades", a, {"yes_bid": .5, "yes_ask": .6, "book_ms": 1})
        db.save_signal_book(conn, "whale_trades", a, {"yes_bid": .5, "yes_ask": .7, "book_ms": 2})
        db.save_signal_book(conn, "whale_trades", a, trader._book_top({"yes": [[55.0, 9]], "no": [[41.0, 3]]}))
    row = _rows("SELECT * FROM whale_trades")[0]
    assert row["yes_ask"] == .59 and row["book_levels"]


def test_odd_levels_never_cost_the_order_its_price():
    top = trader._book_top({"yes": [[55.0]], "no": [[41.0, None]]})
    assert (top["yes_bid"], top["yes_ask"], top["levels"]) == (.55, .59, None)


def test_coverage_is_seconds_seen_of_seconds_passed(fresh_db):
    ms = 1_800_000_000_000
    page = lambda a, b: [{"created_time": b}, {"created_time": a}]
    scanner._note_coverage("whale", page(ms - 5000, ms))            # first: no baseline
    scanner._note_coverage("whale", page(ms + 95_000, ms + 100_000))
    scanner._note_coverage("whale", page(ms + 95_000, ms + 100_000))  # nothing new
    scanner._note_coverage("whale", page(ms + 99_000, ms + 110_000))
    scanner.save_coverage()
    row = _rows("SELECT SUM(seen_sec) seen, SUM(gap_sec) gap FROM scan_coverage")[0]
    assert (row["seen"], row["gap"]) == (15.0, 110.0)
    assert not scanner._coverage


# ───────── poll clock ───────────────────────────────────────────────────────

def test_poll_clock_measures_real_spacing(fresh_db, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(poll_clock.time, "monotonic", lambda: clock[0])
    cfg = {"crypto15m_poll_sec": 4}
    assert poll_clock.interval_sec(cfg) == 4.0
    for step in [5.5] * 25 + [500.0]:          # the last one is a pause, not a pass
        poll_clock.note_tick()
        clock[0] += step
    poll_clock.note_tick()
    assert poll_clock.interval_sec(cfg) == 5.5
    assert poll_clock.interval_sec({"crypto15m_poll_sec": 10}) == 10.0
    poll_clock.save()
    poll_clock._gaps.clear()                   # as a worker process sees it
    assert poll_clock.interval_sec(cfg) == 5.5


# ───────── backups and reset ────────────────────────────────────────────────

def test_nightly_copies_keep_three_days_and_two_weeks(fresh_db):
    bdir = db._backup_dir()
    today = datetime.now(timezone.utc)
    for d in range(1, 30):
        (bdir / f"research-{today - timedelta(days=d):%Y%m%d}.db").write_bytes(b"")
    reset = bdir / "research-reset-20200101-000000.db"
    reset.write_bytes(b"")
    made = db.backup_research()
    left = [d for d, _f in db._dated(bdir)]
    assert len(left) == 5 and reset.exists()
    assert len({d.isocalendar()[:2] for d in left[2:]}) == 3
    assert sqlite3.connect(made).execute("SELECT COUNT(*) FROM alerts").fetchone() == (0,)
    assert not list(bdir.glob("*.tmp"))


def test_a_reset_takes_a_fresh_copy_even_if_today_has_one(fresh_db):
    db.backup_research()
    _whale("LATE")
    db.factory_reset()
    copy = next(db._backup_dir().glob("research-reset-*.db"))
    assert sqlite3.connect(copy).execute("SELECT ticker FROM whale_trades").fetchone() == ("LATE",)
    assert _rows("SELECT * FROM whale_trades") == []


def test_a_reset_without_a_copy_empties_the_tape_too(fresh_db):
    price_tape.save_prints("T", [[1_800_000_000_000, 500, 1, 3]], True)
    summary = db.factory_reset(without_copy=True)
    assert "_errors" not in summary and summary["price_tape"] > 0
    assert price_tape.status()["markets"] is None
    assert not list(fresh_db.parent.glob("backups/*"))


def test_a_reset_whose_copy_fails_wipes_nothing_until_told_to(fresh_db, monkeypatch):
    _whale("KEEP")

    def _full(_dest):
        raise OSError("disk full")

    monkeypatch.setattr(db, "_copy_db", _full)
    started = []

    async def _start():
        started.append(1)

    monkeypatch.setattr(service, "_start_loop", _start)
    out = run(service._h_factoryReset({}))
    assert out["copyFailed"] and "disk full" in out["message"] and started
    assert len(_rows("SELECT * FROM whale_trades")) == 1
    db.factory_reset(without_copy=True)
    assert _rows("SELECT * FROM whale_trades") == []


def test_vacuum_waits_for_space_and_for_no_open_position(fresh_db, monkeypatch):
    assert not db._worth_vacuuming(150.0)
    assert db._worth_vacuuming(500.0)
    with db.get_db() as conn:
        conn.execute("""INSERT INTO crypto15m_positions (asset, series, ticker, side, direction,
            target_contracts, entry_limit_cents, client_order_id, status, kalshi_env)
            VALUES ('BTC','S','T','up','yes',1,50,'c','filled','production')""")
        assert not db.order_resting(conn, "production")
    assert not db._worth_vacuuming(500.0)
    with db.get_db() as conn:
        conn.execute("UPDATE crypto15m_positions SET status='submitted'")
        assert db.order_resting(conn, "production") and not db.order_resting(conn, "paper")


# ───────── service ──────────────────────────────────────────────────────────

def test_the_recorder_runs_while_trading_is_paused(fresh_db, monkeypatch):
    seen = {"ticks": 0, "subs": 0}

    async def _tick(_cfg):
        seen["ticks"] += 1

    async def _nothing(*_a):
        return 0

    monkeypatch.setattr(service.STATE, "paused", True)
    monkeypatch.setattr(service.STATE, "cfg", {})
    monkeypatch.setattr(rec, "record_tick", _tick)
    monkeypatch.setattr(rec, "resolve", _nothing)
    monkeypatch.setattr(crypto15m, "next_windows_due", lambda: False)
    monkeypatch.setattr(service, "_subscribe_ws",
                        lambda: seen.__setitem__("subs", seen["subs"] + 1))

    async def _go():
        t = asyncio.create_task(service._recorder_loop())
        await asyncio.sleep(0.05)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)

    run(_go())
    assert seen == {"ticks": 1, "subs": 1}


def test_prints_step_aside_for_orders(fresh_db, monkeypatch):
    monkeypatch.setattr(service.STATE, "cfg", {})
    assert service._prints_may_run()
    monkeypatch.setattr(service.STATE, "trade_scan_running", True)
    assert not service._prints_may_run()
    monkeypatch.setattr(service.STATE, "trade_scan_running", False)
    monkeypatch.setattr(service.STATE, "cfg", {"crypto15m_record_signals": False})
    assert not service._prints_may_run()


def test_a_real_worker_process_reads_the_database_it_is_given(fresh_db, monkeypatch):
    # The parent's db_path is a test stub the worker cannot see; only the path
    # in the params can bring it to this row.
    _whale("ONLY-HERE")

    async def _go():
        try:
            return await service._run_heavy(
                heavy_jobs.export_research, {"dbPath": str(fresh_db), "tape": False})
        finally:
            service._PROC_POOL.shutdown(wait=True)
            service._PROC_POOL = None

    out = run(_go())
    csvs = {os.path.basename(f): open(f, encoding="utf-8").read() for f in out["files"]}
    assert "ONLY-HERE" in csvs["whale_trades.csv"]
    assert csvs["alerts.csv"].startswith("id,ticker")
    assert str(fresh_db.parent) in out["dir"]


def test_a_dead_worker_is_reported_not_repeated_in_the_trading_process(monkeypatch):
    async def _go():
        try:
            return await service._run_heavy(os._exit, 3)
        finally:
            service._PROC_POOL = None

    with pytest.raises(RuntimeError, match="Try fewer days"):
        run(_go())


def test_a_pool_broken_by_the_job_before_is_replaced(monkeypatch):
    # Not run in a thread beside the stop-loss timer: only a pool that cannot
    # start at all justifies that.
    async def _go():
        with pytest.raises(RuntimeError):
            await service._run_heavy(os._exit, 3)
        broken = service._get_proc_pool()
        with pytest.raises(Exception):
            await asyncio.get_running_loop().run_in_executor(broken, os._exit, 3)
        assert service._PROC_POOL is broken
        try:
            return await service._run_heavy(eval, "__import__('os').getpid()")
        finally:
            service._PROC_POOL.shutdown(wait=True)
            service._PROC_POOL = None

    assert run(_go()) != os.getpid()


def test_a_job_that_hangs_is_ended_with_its_process():
    async def _go():
        await service._run_alone(time.sleep, 60, 1.0)

    t = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        run(_go())
    assert time.monotonic() - t < 40


def test_the_optimizer_scores_on_the_users_settings(monkeypatch):
    got = {}

    async def _heavy(_fn, params):
        got.update(params)

    monkeypatch.setattr(service, "_run_heavy", _heavy)
    monkeypatch.setattr(service.STATE, "cfg", {"crypto15m_entry_max": .9})
    run(service._h_coin_optimize({"coin": "BTC"}))
    assert got["config"] == {"crypto15m_entry_max": .9} and got["coin"] == "BTC"


def test_no_pool_falls_back_to_a_thread(monkeypatch):
    def _broken():
        raise OSError("no processes here")

    monkeypatch.setattr(service, "_get_proc_pool", _broken)
    main = threading.get_ident()
    assert run(service._run_heavy(lambda _p: threading.get_ident(), {})) != main


def test_quality_is_unknown_when_empty_and_measured_when_not(fresh_db, monkeypatch):
    empty = rec.quality()
    assert empty["tape"] == {"sinceMs": None, "bytes": None, "markets": None}
    assert empty["medianGapSec"] is empty["followedPct"] is empty["whaleTapeSeenPct"] is None
    monkeypatch.setattr(rec, "_quality", (-1e9, {}))
    start = datetime.now(timezone.utc) - timedelta(hours=2)
    with db.get_db() as conn:
        for t, upto in (("FULL", 15), ("CUT", 9)):
            for i in range(upto * 2):
                db.insert_crypto15m_tick(conn, {"ticker": t, "asset": "BTC",
                                                "mins_left": 15 - i / 2, "kalshi_env": "production"})
                conn.execute("UPDATE crypto15m_ticks SET observed_at=? WHERE id=last_insert_rowid()",
                             ((start + timedelta(seconds=30 * i)).strftime("%Y-%m-%d %H:%M:%S"),))
        db.add_scan_coverage(conn, f"{start:%Y-%m-%d %H}", "whale", 6, 100)
    q = rec.quality()
    assert (q["medianGapSec"], q["windows"], q["followedPct"]) == (30.0, 2, 50.0)
    assert (q["whaleTapeSeenPct"], q["momentumTapeSeenPct"]) == (6.0, None)
