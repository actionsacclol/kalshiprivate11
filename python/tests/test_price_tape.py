"""The millisecond tape: what the websocket saw is what the backtest replays."""
import asyncio
import json
import random
import sqlite3
import time
import zlib
from contextlib import contextmanager

import pytest

import crypto15m
import crypto15m_record
import db
import kalshi_ws
import price_tape as pt
import replay
from config import merge_with_defaults

T = "KXBTC15M-A"
CLOSE = 1783080900.0          # 2026-07-03T12:15:00Z
ISO = "2026-07-03T12:15:00Z"
START = CLOSE - 300


@pytest.fixture(autouse=True)
def tape_env(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "krypt.db")
    monkeypatch.setattr(pt.kalshi_auth, "server_now", lambda: START)
    monkeypatch.setattr(pt, "_markets", {})
    monkeypatch.setattr(pt, "_enabled", True)
    monkeypatch.setattr(pt, "_last_pulse", 0.0)
    monkeypatch.setattr(pt, "_last_flush", time.monotonic())
    monkeypatch.setattr(pt, "_last_prune", time.monotonic())
    monkeypatch.setattr(pt, "_writing", None)
    yield
    kalshi_ws.set_on_book(None)


def _snap(bid=.84, ask=.86, ms=int(START * 1000)):
    pt.on_snapshot([{"hasMarket": True, "ticker": T, "asset": "BTC", "closeTime": ISO,
                     "yesBid": bid, "yesAsk": ask, "spotUsd": 1.0}], ms,
                   crypto15m._parse_close_epoch)


def _client():
    c = kalshi_ws._Client()
    c.on_quote, c.on_trade = pt.on_quote, pt.on_trade
    return c


def _ticker(c, off_ms, bid, ask):
    c._handle({"type": "ticker", "msg": {
        "market_ticker": T, "ts_ms": int(START * 1000) + off_ms,
        "yes_bid_dollars": str(bid), "yes_ask_dollars": str(ask)}})


def _trade(c, off_ms, px, taker, **kw):
    c._handle({"type": "trade", "msg": {
        "market_ticker": T, "ts_ms": int(START * 1000) + off_ms, "count_fp": "5",
        "yes_price_dollars": str(px), "no_price_dollars": str(1 - px), "taker_side": taker, **kw}})


def _saved():
    asyncio.run(pt.flush())
    return pt.loader()(T)


def test_websocket_changes_survive_to_disk_with_their_milliseconds():
    _snap()
    c = _client()
    _ticker(c, 1_237, .84, .85)
    _ticker(c, 1_240, .84, .85)          # volume-only update: not a new row
    _ticker(c, 1_251, .842, .851)        # deci-cent prices kept
    tape = _saved()
    assert tape.quote_at(START + 1.2505) == (.84, .85)
    assert tape.quote_at(START + 1.2515) == (.842, .851)
    assert len(tape._best.t) == 3
    # a second write appends; nothing is lost or doubled between them
    _ticker(c, 61_000, .80, .81)
    assert len(_saved()._best.t) == 4


def test_an_absent_side_is_unknown_and_so_is_a_silence():
    _snap()
    _ticker(_client(), 1_000, 0, .02)    # Kalshi's 0 = no bid
    tape = _saved()
    assert tape.quote_at(START + 2) == (None, .02)
    assert tape.quote_at(START + 2 + pt.STALE_SEC) == (None, None)
    assert tape.quote_at(START - 1) == (None, None)


def test_resting_bids_fill_on_a_touch_or_a_print_through_never_a_tie():
    _snap(.84, .90)
    c = _client()
    _trade(c, 2_000, .84, "no")                          # at our price: queue decides
    _trade(c, 2_500, .80, "no", is_block_trade=True)     # negotiated off the book
    _trade(c, 3_000, .80, "yes")                         # a YES buyer lifts no YES bid
    _trade(c, 4_000, .83, "no")                          # through us
    _ticker(c, 9_000, .82, .84)                          # the ask arrives later
    tape = _saved()
    assert tape.first_fill("up", .84, START, START + 60) == pytest.approx(START + 4)
    assert tape.first_fill("up", .84, START + 4, START + 60) == pytest.approx(START + 9)
    assert tape.first_fill("up", .84, START, START + 3.9) is None
    # NO bid at 17c = YES at 83c, and only a YES buyer above that goes through it
    assert tape.first_fill("down", .17, START, START + 1) is None
    _trade(c, 70_000, .90, "yes")
    assert _saved().first_fill("down", .12, START + 60, START + 80) == pytest.approx(START + 70)


def test_snapshots_step_aside_for_the_websocket(monkeypatch):
    _snap()
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda t: {"yes_bid_cents": 84})
    _snap(.50, .52, int(START * 1000) + 4_000)
    assert len(_saved()._best.t) == 1


def test_a_quiet_market_is_confirmed_from_the_live_book_only(monkeypatch):
    _snap()
    _saved()
    now = [START + 12]
    monkeypatch.setattr(pt.kalshi_auth, "server_now", lambda: now[0])
    pt.pulse(True)                       # no trusted book: says nothing
    assert pt._markets[T].book == []
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda t: {"yes": [[84, 5], [80, 9]], "no": [[14, 3]]})
    monkeypatch.setattr(pt, "_last_pulse", 0.0)
    pt.pulse(True)
    assert pt._markets[T].book == [[int(now[0] * 1000), 840, 860, 5, 3]]


def test_pulse_never_raises_into_the_stop_loss_loop(monkeypatch):
    _snap()
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda t: 1 / 0)
    pt.pulse(True)


def test_switching_recording_off_keeps_what_was_recorded():
    async def go():
        _snap()
        pt.pulse(False)
        _snap(.10, .12, int(START * 1000) + 1_000)     # not recorded any more
        await pt.stop()
    asyncio.run(go())
    tape = pt.loader()(T)
    assert len(tape._best.t) == 1 and tape.quote_at(START) == (.84, .86)


def test_a_failed_write_is_kept_for_the_next_one(monkeypatch):
    _snap()
    _ticker(_client(), 1_000, .80, .81)
    real = pt._write
    monkeypatch.setattr(pt, "_write", lambda *a: 1 / 0)
    monkeypatch.setattr(pt.kalshi_auth, "server_now", lambda: CLOSE + 61)
    asyncio.run(pt.flush())                            # and the market is over by now
    monkeypatch.setattr(pt, "_write", real)
    asyncio.run(pt.flush())
    assert pt.loader()(T).quote_at(START + 1) == (.80, .81)
    assert pt._markets == {} and len(pt.load_decisions(T)) == 1


# ───────── the order book ───────────────────────────────────────────────────

def _book(off_ms, bid, ask, bs=10.0, as_=20.0):
    pt.on_book(T, bid, ask, bs, as_, int(START * 1000) + off_ms)


def _rows():
    with pt._conn() as c:
        return pt._read(c, T)


def test_the_book_is_the_market_and_the_ticker_is_what_the_engine_saw():
    _snap()
    c = _client()
    _book(1_000, 84, 85)
    _ticker(c, 1_500, .84, .85)
    _book(2_000, 30, 33)                               # a crash the ticker sends 600ms later
    _ticker(c, 2_600, .30, .33)
    tape = _saved()
    assert tape.quote_at(START + 2.1) == (.30, .33)
    assert tape.decision_quote_at(START + 2.1) == (.84, .85)
    assert tape.decision_quote_at(START + 2.7) == (.30, .33)
    # a quiet ticker: live asks REST by then, which is the market itself
    assert tape.decision_quote_at(START + 2.6 + 20) == (.30, .33)
    assert tape.first_fill("up", .50, START, START + 5) == pytest.approx(START + 2)


def test_a_ticker_row_counts_from_when_kalshi_sent_it():
    _snap()
    _client()._handle({"type": "ticker", "sending_ts_ms": int(START * 1000) + 1_900, "msg": {
        "market_ticker": T, "ts_ms": int(START * 1000) + 1_000,
        "yes_bid_dollars": "0.50", "yes_ask_dollars": "0.52"}})
    tape = _saved()
    assert tape.quote_at(START + 1.5) == (.84, .86) and tape.quote_at(START + 1.9) == (.50, .52)


def test_only_price_changes_and_one_size_change_a_second_are_kept():
    _snap()
    _book(1_000, 84, 85, 10.9, None)
    _book(1_200, 84, 85, 11)                           # size only, too soon
    _book(1_300, 84, 86)
    _book(1_300, 83, 86)                               # one trade, two levels: where it ended
    _book(2_400, 83, 86, 5)
    asyncio.run(pt.flush())
    base = int(START * 1000)
    assert _rows()[2] == [[base + 1_000, 840, 850, 10, None], [base + 1_300, 830, 860, 10, 20],
                          [base + 2_400, 830, 860, 5, 20]]


def test_our_own_stamp_never_reorders_kalshis():
    _snap()
    _book(1_000, 84, 85)
    _book(12_000, 84, 85)                              # a repeat, stamped a little ahead
    _book(11_900, 70, 71)
    _book(11_950, 60, 61)
    tape = _saved()
    assert tape.quote_at(START + 11.92) == (.70, .71)
    assert tape.quote_at(START + 13) == (.60, .61)
    _book(11_940, 50, 51)                              # the row before is on disk already
    assert _saved().quote_at(START + 11.95) == (.50, .51)


def test_a_lost_book_hands_over_to_the_ticker_until_it_is_back():
    _snap()
    c = _client()
    _ticker(c, 1_000, .84, .85)
    _book(1_100, 84, 85)
    pt.on_book(T, None, None, None, None, int(START * 1000) + 2_000)
    _ticker(c, 3_000, .70, .72)
    _book(4_000, 60, 61)
    _ticker(c, 4_500, .65, .66)                        # behind the book again
    tape = _saved()
    assert [tape.quote_at(START + s) for s in (1.5, 2.5, 3.5, 4.6)] == [
        (.84, .85), (.84, .85), (.70, .72), (.60, .61)]


def test_the_client_feeds_the_book_only_while_recording():
    pt._enabled = False

    async def go():
        pt.pulse(True)
        on = kalshi_ws._client.on_book
        pt.pulse(False)
        await pt.stop()
        return on
    assert asyncio.run(go()) is pt.on_book and kalshi_ws._client.on_book is None


# ───────── the engine's own snapshots ───────────────────────────────────────

def test_decisions_come_back_as_tick_rows(monkeypatch):
    stored = []
    monkeypatch.setattr(crypto15m_record.db, "insert_crypto15m_tick", lambda _c, r: stored.append(r))
    monkeypatch.setattr(crypto15m_record.db, "get_db", contextmanager(lambda: iter([None])))
    asset = {f: 1.23456789 + i for i, f in enumerate(pt.DECISION_FIELDS.values())}
    asset.update(ticker=T, asset="BTC", hasMarket=True, closeTime=ISO, yesBid=.84, yesAsk=.86,
                 upProb=.85, downAsk=.16, deltaSignedPct=-.002, deltaPct=.0020000004, macdCross=0,
                 strikeSource="open", rsi=None, perpPremiumBp=-4.1, perpFundingAprPct=10.95)
    ms = int(START * 1000) + 417
    crypto15m_record._capture_ticks({"assets": [asset], "fetchedMs": ms, "spotSource": "x"}, "production")
    for i in range(3):
        pt.on_snapshot([{**asset, "spotUsd": 100.0 + i, "yesBid": .84 if i < 2 else None}],
                       ms + i * 4_000, crypto15m._parse_close_epoch, "x")
        asyncio.run(pt.flush())
    rows = pt.load_decisions(T)
    assert [r["observed_ms"] - ms for r in rows] == [0, 4_000, 8_000]
    assert [r["spot"] for r in rows] == [100.0, 101.0, 102.0]
    assert rows[2]["yes_bid"] is None and rows[2]["no_ask"] == .16
    assert rows[0]["observed_at"] == "2026-07-03 12:10:00" and rows[0]["clock"] == "coarse"
    for key, v in stored[0].items():
        if key not in ("spot", "kalshi_env", "ext"):
            assert rows[0][key] == (pytest.approx(v, abs=1e-6) if isinstance(v, float) else v), key
    # The outside fields: one JSON on a tick, one key a field on the tape, the
    # same values read back from either.
    import outside_data
    assert outside_data.from_row(stored[0])["perpPremiumBp"] == -4.1
    assert outside_data.from_row(rows[0]) == outside_data.from_row(stored[0])
    assert pt.load_decisions("NEVER") == []


# ───────── storage ──────────────────────────────────────────────────────────

def _kinds():
    with pt._conn() as c:
        return sorted(str(r[0]) for r in c.execute("SELECT kind FROM tape"))


def test_the_first_format_still_reads_and_is_compacted():
    now = int(time.time() * 1000) - 7_200_000
    old = zlib.compress(json.dumps({"q": [[0, 840, None, 1.5], [900, 850, 870, None]],
                                    "t": [[5, 830, 0, 2.5]]}).encode(), 9)
    with pt._conn() as c:
        c.execute("DROP TABLE tape")
        c.execute("CREATE TABLE tape (id INTEGER PRIMARY KEY, ticker TEXT NOT NULL,"
                  " start_ms INTEGER NOT NULL, data BLOB NOT NULL)")
        c.execute("INSERT INTO tape (ticker, start_ms, data) VALUES (?,?,?)", (T, now, old))
    pt._prepared.clear()                               # a new app start
    before = _rows()
    assert before[0][0] == [now, 840, None, None, None, 1.5] and before[1] == [[now + 5, 830, 0, 2.5]]
    assert pt.loader()(T).quote_at(now / 1000 + 1) == (.85, .87)
    pt.prune()
    assert _kinds() == ["q", "t"] and _rows() == before


def test_a_finished_market_becomes_one_row_of_each_kind(monkeypatch):
    c = _client()
    for minute in range(3):
        _snap(ms=int(START * 1000) + minute * 60_000)
        _book(minute * 60_000 + 10, 84, 85 + minute)
        _trade(c, minute * 60_000 + 20, .84, "no")
        asyncio.run(pt.flush())
    before = _rows()
    assert len(_kinds()) == 9
    monkeypatch.setattr(pt.kalshi_auth, "server_now", lambda: CLOSE + 61)
    asyncio.run(pt.flush())                            # nothing new, but it is over
    assert _kinds() == ["d", "q", "t"] and _rows() == before and pt._markets == {}


def test_slim_prints_answer_like_the_full_list():
    rnd = random.Random(5)
    px, full = 500, []
    base = int(START * 1000)
    for i in range(6_000):
        px = min(950, max(50, px + rnd.choice((-10, 0, 0, 10))))
        full.append([base + i * 40 + rnd.randrange(40), px, rnd.randrange(2), 1.25])
    slim = pt._slim(full)
    assert len(slim) < len(full) / 2 and all(e[:3] in [f[:3] for f in full if f[0] == e[0]] for e in slim)
    assert pt._slim(slim) == slim
    a, b = pt.Tape([], full), pt.Tape([], slim)
    for _ in range(300):
        side, lim, at = rnd.choice(("up", "down")), rnd.uniform(.05, .95), START + rnd.randrange(800) / 4 - .0005
        x, y = a.first_fill(side, lim, at, at + 30), b.first_fill(side, lim, at, at + 30)
        assert (x is None) == (y is None) and (x is None or abs(x - y) <= pt._SLIM_MS / 1000)


def test_downloaded_prints_replace_the_live_ones_once(monkeypatch):
    base = int(START * 1000)
    _snap()
    c = _client()
    _trade(c, 1_000, .70, "no")
    _trade(c, 90_000, .71, "no")
    asyncio.run(pt.flush())
    assert pt.prints_done([T]) == set()
    pt.save_prints(T, [[base + 90_000, 710, 0, 5.0], [base + 95_000, 600, 1, 2.5]], True, base + 60_000)
    _trade(c, 96_000, .60, "yes")                      # the last live minute arrives after it
    asyncio.run(pt.flush())
    want = [[base + 1_000, 700, 0, 5.0], [base + 90_000, 710, 0, 5.0], [base + 95_000, 600, 1, 2.5]]
    assert _rows()[1] == want and pt.prints_done([T, "X"]) == {T}
    assert _rows()[0][0][1:3] == [840, 860]            # the quotes stay
    pt.save_prints(T, [], True)
    assert _rows()[1] == []


def test_prints_alone_make_a_tape():
    pt.save_prints(T, [[int(START * 1000) + 500, 600, 0, 1.0]], False)
    tape = pt.loader()(T)
    assert tape.quote_at(START + 1) == tape.decision_quote_at(START + 1) == (None, None)
    assert tape.first_fill("up", .61, START, START + 1) == pytest.approx(START + .5)
    assert pt.prints_done([T]) == set()


def test_prune_by_age_then_prints_then_the_rest():
    now = int(time.time() * 1000)
    assert pt.status() == {"since_ms": None, "bytes": None, "markets": None, "counted": None}
    pt._write([("OLD", [[now - 61 * 86_400_000, 840, 860, None, None, None]], [])])
    for i in range(3):
        at = now - (3 - i) * 1000
        pt._write([(f"M{i}", [[at, 840, 860, None, None, None]], [[at, 840, 0, 1.0]])])
    assert pt.prune() == 1
    st = pt.status()
    assert st["since_ms"] == now - 3000 and st["markets"] == 3

    def left():
        with pt._conn() as c:
            return [tuple(r) for r in c.execute("SELECT ticker, kind FROM tape ORDER BY id")]
    total = st["bytes"] + 6 * 80
    assert st["counted"] == total                      # the size as the prune counts it
    assert pt.prune(max_bytes=total - 1) == 1 and ("M0", "t") not in left() and ("M0", "q") in left()
    with pt._conn() as c:
        size = c.execute("SELECT MAX(length(data)) + 80 FROM tape WHERE kind = 'q'").fetchone()[0]
    pt.prune(max_bytes=size)
    assert left() == [("M2", "q")]


def test_factory_reset_copy_is_kept(tmp_path, monkeypatch):
    _snap()
    _saved()
    pt.save_prints(T, [], True)
    assert pt.clear() == 2                             # quotes and decisions
    copies = list((tmp_path / "backups").glob("price-tape-*.db"))
    con = sqlite3.connect(copies[0])
    n = con.execute("SELECT COUNT(*) FROM tape").fetchone()[0]
    con.close()
    assert n == 2 and pt.prints_done([T]) == set()
    assert pt.clear() == 0 and len(list((tmp_path / "backups").iterdir())) == 1
    for old in ("20200101-000000", "20200102-000000"):
        (tmp_path / "backups" / f"price-tape-{old}.db").write_bytes(b"")
    _snap()
    _saved()
    pt.clear()
    names = sorted(p.name for p in (tmp_path / "backups").iterdir())
    assert len(names) == 2 or names[-1] == copies[0].name
    assert not any("20200101" in n for n in names)


def test_a_reset_that_cannot_copy_deletes_nothing(tmp_path):
    _snap()
    _saved()
    (tmp_path / "backups").write_text("a file where the folder should be")
    with pytest.raises(OSError):
        pt.clear()
    assert pt.loader()(T) is not None


def test_the_export_has_every_series(tmp_path):
    _snap()
    _book(1_000, 84, 85)
    _trade(_client(), 2_000, .84, "no")
    asyncio.run(pt.flush())
    text = {p.name: p.read_text().splitlines() for p in pt.export_csv(tmp_path)}
    assert len(text["price_tape_quotes.csv"]) == 3 and "book" in text["price_tape_quotes.csv"][1]
    assert text["price_tape_prints.csv"][1].endswith(",0.84,no,5.0")
    assert "2026-07-03 12:10:00" in text["price_tape_decisions.csv"][1]


# ───────── the replay reads it ──────────────────────────────────────────────

def _tick(sec, bid, ask):
    return {"asset": "BTC", "observed_at": "2026-07-03 12:00:00",   # wrong PC clock
            "observed_ms": int((START + sec) * 1000), "mins_left": 5 - sec / 60,
            "yes_bid": bid, "yes_ask": ask, "no_ask": None, "up_prob": (bid + ask) / 2,
            "up_won": 1, "sig_close": ISO}


def _run(ticks, quotes, trades=(), delay=0.0, **kw):
    cfg = replay._replay_cfg(merge_with_defaults({
        "crypto15m_direction_mode": "favorite", "crypto15m_entry_threshold": 0.8,
        "crypto15m_exit_threshold": 0.4, "crypto15m_poll_sec": 4,
        **{f"crypto15m_{k}": v for k, v in kw.items()}}))
    base = START * 1000
    tape = pt.Tape([[base + ms, b, a, None] for ms, b, a in quotes],
                   [[base + ms, p, s, 1] for ms, p, s in trades])
    st = {}
    out, _n = replay.replay_windows({T: ticks}, cfg, st, tape_of=lambda t: tape, delay=delay)
    return out, st


def test_a_dip_between_ticks_now_fills():
    ticks = [_tick(0, .84, .86), _tick(26, .88, .90), _tick(290, .97, .98)]
    out, st = _run(ticks, [(0, 840, 860), (7_123, 830, 840), (7_300, 880, 900)], entry_style="maker")
    # Prices with no order book and no size: such a tape is no longer called "taped".
    assert st["late"] == 1 and st["taped"] == 0 and st["unfilled"] == 0
    assert out[0]["costCents"] == 84.0 and out[0]["at"].endswith("12:10:07.123")


def test_a_stop_between_ticks_fires_at_the_engines_poll_not_the_millisecond():
    ticks = [_tick(0, .84, .85), _tick(26, .90, .91), _tick(290, .97, .98)]
    # a 1s flash at 5-6s: the engine polls at 4s and 8s and never sees it
    blip = [(0, 840, 850), (5_000, 300, 330), (6_000, 900, 910)]
    out, st = _run(ticks, blip, entry_style="taker", fast_exits=False)
    assert st["stopLoss"] == 0 and out[0]["won"]
    # with fast exits it looks every second, and the same flash sells
    out, st = _run(ticks, blip, entry_style="taker")
    assert st["stopLoss"] == 1
    # held through the 8s poll: it sells, at the bid it would have seen
    held = [(0, 840, 850), (5_000, 300, 330), (9_000, 900, 910)]
    out, st = _run(ticks, held, entry_style="taker", fast_exits=False)
    assert st["stopLoss"] == 1 and out[0]["pnlUsd"] < -.5


def test_a_stop_with_no_buyers_rides_on_until_somebody_buys():
    ticks = [_tick(0, .84, .85), _tick(290, .97, .98)]
    gone = [(0, 840, 850), (3_500, 300, 330)] + [
        (ms, None, 330) for ms in (4_050, 30_000, 55_000, *range(80_000, 300_000, 25_000))]
    kw = dict(entry_style="taker", stop_slippage_cents=0)
    # nobody ever bids again: the contract settles
    out, st = _run(ticks, gone, delay=.1, **kw)
    assert st["exitMissed"] == 1 and st["stopLoss"] == 0 and out[0]["exitReason"] == "settlement"
    # buyers return lower: the order is moved down to them at the next poll
    out, st = _run(ticks, gone[:4] + [(31_000, 200, 330)], delay=.1, **kw)
    assert st["stopLoss"] == 1
    assert out[0]["pnlUsd"] == pytest.approx(.20 - .85 - .0090 - .0112, abs=.0002)
    # and a buyer who comes up to it pays its price, free of a fee
    out, _st = _run(ticks, gone[:4] + [(31_000, 400, 410)], delay=.1, **kw)
    assert out[0]["pnlUsd"] == pytest.approx(.30 - .85 - .0090, abs=.0002)


def test_a_market_with_only_prints_fills_on_them_and_stops_on_snapshots():
    ticks = [_tick(0, .84, .86), _tick(26, .30, .33), _tick(290, .97, .98)]
    out, st = _run(ticks, [], trades=[(7_000, 830, 0)], entry_style="maker")
    assert (st["printed"], st["taped"], st["stopLoss"]) == (1, 0, 1)
    assert out[0]["costCents"] == 84.0 and out[0]["at"].endswith("12:10:07.000")


def test_a_stop_gets_the_buyers_price_when_it_beats_the_limit():
    ticks = [_tick(0, .84, .85), _tick(290, .97, .98)]
    drop = [(0, 840, 850), (3_500, 300, 330)]
    one, _ = _run(ticks, drop, entry_style="taker", stop_slippage_cents=5)
    many, _ = _run(ticks, drop, entry_style="taker", stop_slippage_cents=5, order_size=10)
    assert one[0]["pnlUsd"] == pytest.approx(.30 - .85 - .0090 - .0147, abs=.0002)
    assert many[0]["pnlUsd"] / 10 < one[0]["pnlUsd"] - .04    # depth unknown: the worst price


def test_a_stop_is_decided_on_the_ticker_and_filled_on_the_book(monkeypatch):
    ticks = [_tick(0, .84, .85), _tick(290, .97, .98)]
    monkeypatch.setattr(pt.Tape, "decision_quote_at",
                        lambda self, t: (.84, .85) if t < START + 7 else (.30, .33))
    out, st = _run(ticks, [(0, 840, 850), (3_500, 250, 260)], entry_style="taker", stop_slippage_cents=0)
    assert st["stopLoss"] == 1 and out[0]["pnlUsd"] == pytest.approx(.25 - .85, abs=.03)


def test_prints_count_as_done_only_as_far_back_as_they_reach():
    pt.save_prints(T, [[int(START * 1000), 840, 1, 1.0]], True, 5_000)
    assert pt.prints_done([T], {T: 5_000}) == {T} and pt.prints_done([T], {T: 4_999}) == set()
    pt.save_prints(T, [], True)                        # the whole market
    assert pt.prints_done([T], {T: 0}) == {T}


def test_a_disk_that_refuses_cannot_eat_the_memory(monkeypatch):
    def _full(*_a):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(pt, "_write", _full)
    for i in range(pt._MAX_WAITING + 5):
        m = pt._markets[f"M{i}"] = pt._Market("BTC", START - 1000)     # already over
        m.trades.append([1, 500, 1, 1.0])
        asyncio.run(pt._save(pt._take()))
    assert list(pt._markets) == [f"M{i}" for i in range(5, pt._MAX_WAITING + 5)]


def test_one_unreadable_market_does_not_hold_up_the_others():
    good = [[int(START * 1000), 840, 1, 1.0]]
    pt._write([("BAD", [], [["x", None, 1, 1.0]], [], []), (T, [], good, [], [])])
    assert _rows()[1] == good


# ───────── order size and place in line ─────────────────────────────────────

def _sized(quotes, trades=()):
    base = START * 1000
    return pt.Tape([[base + ms, *q, None] for ms, *q in quotes], [[base + ms, *t] for ms, *t in trades])


def _all(r, until=300):
    out = []
    while (hit := r.next(START + until)) is not None:
        out.append((round(hit[0] - START, 3), hit[1]))
    return out


def test_the_queue_ahead_is_filled_before_us():
    q = [(0, 840, 860, 30, 50)]                         # 30 already bid 84c
    sold = [(1_000, 840, 0, 20.0), (2_000, 840, 0, 14.0), (3_000, 840, 0, 100.0)]
    assert _all(_sized(q, sold).rest("up", .84, 10, START)) == [(2.0, 4), (3.0, 6)]
    # a bid of our own on an empty level is first in line
    assert _all(_sized(q, [(1_000, 850, 0, 3.0)]).rest("up", .85, 10, START)) == [(1.0, 3)]
    # nobody can be told apart when no size was recorded, so nothing is claimed
    bare = _sized([(0, 840, 860, None, None)], sold)
    assert _all(bare.rest("up", .84, 10, START)) == []


def test_people_ahead_who_leave_let_us_forward():
    q = [(0, 840, 860, 30, 50), (500, 840, 860, 5, 50)]
    assert _all(_sized(q, [(1_000, 840, 0, 9.0)]).rest("up", .84, 10, START)) == [(1.0, 4)]


def test_the_no_side_is_the_same_book_upside_down():
    q = [(0, 840, 860, 50, 30)]                         # a NO bid at 14c is a YES offer at 86c
    bought = [(1_000, 860, 1, 34.0)]
    assert _all(_sized(q, bought).rest("down", .14, 10, START)) == [(1.0, 4)]
    assert _all(_sized(q, [(1_000, 870, 1, 2.0)]).rest("down", .14, 10, START)) == [(1.0, 2)]


def test_an_offer_shown_twice_is_bought_once():
    q = [(0, 840, 860, 30, 50), (1_000, 830, 840, 9, 4), (2_000, 830, 840, 9, 4), (3_000, 830, 840, 9, 6)]
    assert _all(_sized(q).rest("up", .84, 10, START)) == [(1.0, 4), (3.0, 2)]


def test_a_big_order_takes_what_is_there_and_waits_for_the_rest():
    ticks = [_tick(0, .84, .85), _tick(290, .97, .98)]
    base = START * 1000
    rows = [[base + ms, 840, 850, 40, 3, None] for ms in range(0, 300_000, 20_000)]
    cfg = replay._replay_cfg(merge_with_defaults({
        "crypto15m_direction_mode": "favorite", "crypto15m_entry_threshold": 0.8,
        "crypto15m_exit_threshold": 0.4, "crypto15m_order_size": 10, "crypto15m_entry_style": "taker"}))
    st = {}
    out, _n = replay.replay_windows({T: ticks}, cfg, st, tape_of=lambda t: pt.Tape(rows, []))
    assert st["partial"] == 1 and out[0]["contracts"] == 3 and out[0]["costCents"] == 85.0


def test_a_stop_sells_only_as_much_as_buyers_want():
    ticks = [_tick(0, .84, .85), _tick(290, .97, .98)]
    base = START * 1000
    rows = [[base, 840, 850, 40, 40, None]] + [
        [base + ms, 300, 330, 4, 40, None] for ms in range(3_500, 300_000, 20_000)]
    cfg = replay._replay_cfg(merge_with_defaults({
        "crypto15m_direction_mode": "favorite", "crypto15m_entry_threshold": 0.8, "crypto15m_order_size": 10,
        "crypto15m_exit_threshold": 0.4, "crypto15m_entry_style": "taker", "crypto15m_stop_slippage_cents": 0}))
    st = {}
    out, _n = replay.replay_windows({T: ticks}, cfg, st, tape_of=lambda t: pt.Tape(rows, []))
    # 4 sold at 30c, the other 6 ride to the end and win
    assert out[0]["pnlUsd"] == pytest.approx(4 * .30 + 6 - 8.5, abs=.2) and st["exitMissed"] == 1


def test_a_resting_order_fills_the_same_however_often_it_is_looked_at():
    rnd = random.Random(7)
    for _ in range(300):
        q, trades, px = [], [], 500
        for i in range(60):
            px = min(700, max(300, px + rnd.choice((-10, 0, 0, 10))))
            size = rnd.choice((None, rnd.randrange(1, 40)))
            q.append((i * 1_000, rnd.choice((px, px, None)), px + rnd.choice((10, 20)), size, size))
            if rnd.random() < .5:
                trades.append((i * 1_000 + rnd.randrange(1_000), px, rnd.randrange(2), float(rnd.randrange(1, 30))))
        tape = _sized(q, trades)
        side, limit, n = rnd.choice(("up", "down")), rnd.randrange(35, 65) / 100, rnd.randrange(1, 40)
        once = _all(tape.rest(side, limit, n, START + 5.2), 60)
        r, often = tape.rest(side, limit, n, START + 5.2), []
        for step in range(6, 61):
            often += _all(r, step)
        assert once == often and sum(k for _t, k in once) <= n
        # it never claims a fill before the market came to the price at all
        first = tape.first_fill(side, limit, START + 5.2, START + 60)
        tie = [t for t, p, up, _n in trades if p == round(limit * 1000 if side == "up" else 1000 - limit * 1000)]
        assert not once or first is not None or tie
