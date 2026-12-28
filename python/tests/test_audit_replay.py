"""Audit of the 15m backtest and of downloaded history.

Each test pins a number or a sentence that was wrong: a path that never reached
the minute's low, a sale the live bot does not make, a result that called 25 s
snapshots "the detailed price recording", a strategy the data could not test
coming back as "0 trades".
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import coin_optimizer as co
import db
import market_history as mh
import price_tape
import replay
from config import DEFAULT_CONFIG, merge_with_defaults

CLOSE = 1798142400.0                      # a quarter-hour
T = "KXBTC15M-X-00"


def _iso(e):
    return datetime.fromtimestamp(e, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def row(t, bid, ask, up_won=1, asset="BTC", **kw):
    return {"ticker": f"KX{asset}15M-X-00", "asset": asset, "observed_ms": int(t * 1000),
            "observed_at": datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "mins_left": round((CLOSE - t) / 60.0, 2), "yes_bid": bid, "yes_ask": ask,
            "no_ask": round(1 - bid, 4), "up_prob": round((bid + ask) / 2, 4), "up_won": up_won,
            "sig_close": _iso(CLOSE), "sig_strike": 100.0, "strike": 100.0, **kw}


def book(t, bid, ask, bid_size, ask_size):
    return [int(t * 1000), round(bid * 1000), round(ask * 1000), bid_size, ask_size]


def quote(t, bid, ask):
    """A price with no size: what an old Paper recording holds."""
    return [int(t * 1000), round(bid * 1000), round(ask * 1000), None]


FAVOURITE = {"crypto15m_direction_mode": "favorite", "crypto15m_entry_threshold": 0.7,
             "crypto15m_entry_style": "taker", "crypto15m_exit_threshold": 0.0, "crypto15m_poll_sec": 4}


def run(rows, over=None, tape=None, spy=None):
    cfg = replay._replay_cfg(merge_with_defaults({**FAVOURITE, **(over or {})}))
    r = replay._Replay(cfg, tape_of=(lambda _t: tape) if tape is not None else None)
    if spy:
        spy(r)
    windows = {T: rows}
    r.feed(windows, replay._snapshots(windows), replay._asset_reader(windows, cfg))
    r.finish()
    return r


def steady(t0, bid=.79, ask=.80, n=12, step=25.0, **kw):
    return [row(t0 + step * i, bid, ask, **kw) for i in range(n)]


# ───────── downloaded history: the minute path ──────────────────────────────

H_CLOSE = 1_798_000_200 // 900 * 900
H_TICKER = "KXBTC15M-26DEC230000-00"


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "t.db")
    monkeypatch.setattr(mh.time, "time", lambda: H_CLOSE + 3600.0)


def candle(end, bid, ask):
    def side(ohlc):
        return {k + "_dollars": f"{v:.4f}" for k, v in zip(("open", "high", "low", "close"), ohlc)}
    return {"end_period_ts": end, "yes_bid": side(bid), "yes_ask": side(ask)}


def save(minutes, ticker=H_TICKER, asset="BTC", up_won=1):
    mh._save([(ticker, asset, H_CLOSE, up_won, 100.0, mh.zlib.compress(json.dumps(minutes).encode()))])


def flat(price, n=8, start=8):
    p = round(price * 1000)
    return [[H_CLOSE - (start - i) * 60, *[p] * 4, *[p + 10] * 4, 101.0, {}] for i in range(n)]


H_CFG = {**DEFAULT_CONFIG, "crypto15m_entry_threshold": .8, "crypto15m_entry_max": .95,
         "crypto15m_exit_threshold": .4, "crypto15m_entry_style": "taker",
         "crypto15m_direction_mode": "favorite", "crypto15m_model_midwindow": False}


def test_the_minute_path_reaches_the_low_the_high_and_the_stored_close():
    # history-6: twelve even steps passed between the low and the high.
    end = H_CLOSE - 300
    path = mh._walk([[end, 500, 520, 300, 500, 510, 530, 310, 510, None, {}]])
    assert min(p[1] for p in path) == 300 and max(p[1] for p in path) == 520
    assert min(p[2] for p in path) == 310 and max(p[2] for p in path) == 530
    times = [p[0] for p in path]
    assert times == sorted(set(times)) and (end - 60) * 1000 < times[0]
    assert path[-1] == [end * 1000, 500, 510]              # the bot decides on this one
    # A close Kalshi stored is on the path even when the corner before it is empty.
    assert mh._walk([[end, 2, 8, None, 1, 3, 10, 1, 2, None, {}]])[-1] == [end * 1000, 1, 2]


def test_a_resting_order_at_the_minutes_low_fills(history):
    minutes = flat(.85)
    minutes[3][3], minutes[3][7] = 800, 810                # one dip: the ask's low is 81c
    save(minutes)
    # The ask goes 86c, 81c, 86c in that minute: a bid of 81c is met only at the low
    # itself. One in four of the orders reported unfilled was such an order.
    tape = mh.load(mh.markets(60))[1][H_TICKER]
    waiting = price_tape.Resting(tape, "up", 0.81, 1, float(minutes[2][0]), None)
    hit = waiting.next(float(minutes[4][0]))
    assert hit is not None and hit[1] == 1 and minutes[2][0] < hit[0] <= minutes[3][0]


def test_downloaded_minutes_are_their_own_kind_of_data(history):
    save(flat(.85))
    tape = mh.load(mh.markets(60))[1][H_TICKER]
    assert tape.source == "history" and not price_tape.late_snapshots(tape)
    assert replay.tape_kind(tape) == "history"


def test_a_minute_coinbase_left_out_keeps_its_price_and_its_age():
    # history-11: the missing minute was dropped, so "5 minutes ago" was 6 minutes ago.
    end = H_CLOSE - 300
    full = {t: (100.0 + i * i / 50.0, 1.0) for i, t in enumerate(range(end - 6000, end, 60))}
    holed = {t: v for t, v in full.items() if t != end - 180}
    one = [candle(end, (.5,) * 4, (.51,) * 4)]
    whole, patched = mh._minutes(one, full)[0], mh._minutes(one, holed)[0]
    assert patched[10]["change5m_pct"] == pytest.approx(whole[10]["change5m_pct"])
    assert "spot_age_min" not in patched[10]
    # A price one minute old is still used, and now says so.
    stale = mh._minutes(one, {t: v for t, v in full.items() if t != end - 60})[0]
    assert stale[9] == full[end - 120][0] and stale[10]["spot_age_min"] == 1
    market = {"ticker": H_TICKER, "asset": "BNB", "close": float(H_CLOSE), "close_time": mh._iso(H_CLOSE),
              "up_won": 1, "strike": 100.0}
    assert mh._row(market, stale)["spot_age_min"] == 1


def test_coins_with_patchy_prices_are_named():
    tally: dict = {}
    mh.count_coin_gaps({
        "a": [{"asset": "BNB", "spot": None}, {"asset": "BNB", "spot": 1.0, "spot_age_min": 1},
              *[{"asset": "BNB", "spot": 1.0}] * 8],
        "b": [{"asset": "BTC", "spot": 1.0}] * 10}, tally)
    assert tally == {"BNB": [2, 10], "BTC": [0, 10]}
    text = mh.coin_gap_caveat(tally)
    assert "BNB 20%" in text and "BTC" not in text
    assert mh.coin_gap_caveat({"BTC": [0, 10]}) is None


def test_history_names_the_coin_whose_price_is_missing(history):
    minutes = flat(.85)
    for m in minutes[:3]:
        m[9] = None
    save(minutes)
    assert any(c.startswith("No current coin price") and "BTC" in c
               for c in replay.replay(H_CFG, source="history")["caveats"])


def test_history_says_when_it_cannot_test_the_final_minute_sniper(history):
    # history-10, replay15-18: "0 trades" with no reason read as "this strategy does nothing".
    save(flat(.85))
    sniper = {**H_CFG, "crypto15m_direction_mode": "model"}
    r = replay.replay(sniper, source="history")
    assert r["n"] == 0 and "final minute" in r["noVerdict"] and r["noVerdict"] in r["caveats"]
    r = replay.replay({**sniper, "crypto15m_model_midwindow": True}, source="history")
    assert "noVerdict" not in r and any("final-minute entries" in c for c in r["caveats"])
    r = replay.replay(H_CFG, source="history")
    assert "noVerdict" not in r and not any("final minute" in c for c in r["caveats"])


def test_history_warns_about_values_that_differ_from_live(history):
    # history-8: one-minute coin values are a different number live.
    save(flat(.85))
    rules = {**H_CFG, "crypto15m_use_rules": True,
             "crypto15m_rules": [{"field": "velocity1mPct", "op": ">", "value": 0}],
             "crypto15m_rules_no": [{"field": "settlePrints", "op": ">", "value": 5}]}
    caveats = replay.replay(rules, source="history")["caveats"]
    assert any("velocity1mPct" in c and "Do not judge" in c for c in caveats)
    assert any("settlePrints is always 0" in c for c in caveats)
    plain = {**rules, "crypto15m_rules": [{"field": "change15mPct", "op": ">", "value": 0}],
             "crypto15m_rules_no": []}
    assert not any("Do not judge" in c for c in replay.replay(plain, source="history")["caveats"])


def test_history_says_the_size_is_assumed_and_never_calls_itself_detailed(history):
    # history-7, honesty-39, oracle-49: 50 contracts at one price, and not a word about it.
    save(flat(.85))
    r = replay.replay({**H_CFG, "crypto15m_order_size": 50}, source="history")
    assert r["n"] == 1 and r["fills"]["noSize"] == 1 and r["fills"]["taped"] == 0
    assert "all 50 contracts are assumed to fill at one price" in r["caveats"][1]   # [0] is "Only 1 trades"
    assert "estimate" in r["caveats"][1]
    assert not any("detailed price recording" in c for c in r["caveats"])
    assert (r["source"], r["dataKind"]) == ("history", "history")
    one = replay.replay({**H_CFG, "crypto15m_order_size": 1}, source="history")
    assert one["fills"]["noSize"] == 0 and not any("assumed to fill at one price" in c for c in one["caveats"])
    # The agreement figures are the measured ones, stops included.
    assert any("114 markets" in c and "stop-loss in both was 4.6¢ off on average" in c for c in r["caveats"])


# ───────── what the live bot does ───────────────────────────────────────────

def _partial_exit(recover):
    t0, n = CLOSE - 300, 10
    prices = ([(.79, .80), (.55, .57), (.70, .72), (.85, .87), (.95, .97)] if recover else
              [(.79, .80), (.55, .57), (.30, .32), (.20, .22), (.10, .12)])
    rows = [row(t0 + 25 * i, b, a, up_won=int(recover)) for i, (b, a) in enumerate(prices)]
    rows_book = [book(t0 - 5, .79, .80, 50, n), *[book(t0 + 5 + i * 5, .79, .80, 50, n) for i in range(3)],
                 book(t0 + 20, .60, .62, 2, 40),       # the stop fires: only 2 contracts are bid for
                 book(t0 + 22, .55, .57, 100, 40)]     # 2 s later the bid is 5c lower
    path = [.70, .85, .95, .97] if recover else [.30, .20, .10, .05]
    for i in range(27):
        b = path[min(len(path) - 1, i // 7)]
        rows_book.append(book(t0 + 30 + i * 10, b, b + .02, 100, 100))
    return run(rows, {"crypto15m_order_size": n, "crypto15m_stop_loss_pct": 0.2},
               price_tape.Tape([], [], rows_book))


def test_the_rest_of_a_partly_filled_exit_is_not_chased_down():
    # replay15-12: live leaves it resting (crypto15m_trader._chase_exit). The replay
    # sold the other 8 on the way down and booked -$2.68 where live loses $6.95.
    r = _partial_exit(recover=False)
    assert r.trades[0]["pnlUsd"] == pytest.approx(-6.9456, abs=.01)
    assert (r.st["stopLoss"], r.st["exitMissed"]) == (0, 1)
    r = _partial_exit(recover=True)                       # the price comes back to the resting sale
    assert r.trades[0]["pnlUsd"] == pytest.approx(-2.1456, abs=.01) and r.st["stopLoss"] == 1


def test_entries_are_looked_at_once_a_pass():
    # replay15-15: with a 4 s pass, every snapshot 2 s apart was a decision moment.
    t0 = CLOSE - 300
    prices = [(.66, .67), (.71, .72), (.75, .76), (.75, .76)] + [(.80, .81)] * 60
    looks = []

    def spy(r):
        seen = r._maybe_enter

        def look(ticker, t, now, asset_of):
            looks.append(now - t0)
            return seen(ticker, t, now, asset_of)
        r._maybe_enter = look

    r = run([row(t0 + 3.0 * i, b, a) for i, (b, a) in enumerate(prices)], spy=spy)
    # One look a pass on average (audit 2: a minimum gap of 0.9 passes made
    # that one look every 6 s here, half slower than the bot).
    assert looks[:6] == [0.0, 6.0, 9.0, 12.0, 18.0, 21.0]
    assert (looks[-1] - looks[0]) / (len(looks) - 1) == pytest.approx(r.poll, abs=.15)
    assert r.trades[0]["costCents"] == 76.0               # not the 72c a faster bot would get


def test_a_tape_price_older_than_the_snapshot_is_not_the_fill():
    # scripts-22: the tape missed half a minute. The order decided on an 86c ask
    # was filled at the 67c the tape still held.
    t0 = CLOSE - 300
    rows = [row(t0, .65, .67), row(t0 + 25, .85, .86), *steady(t0 + 50, .90, .91, n=9)]
    tape = price_tape.Tape([quote(t0, .65, .67), quote(t0 + 50, .90, .91), quote(t0 + 75, .90, .91)], [])
    r = run(rows, tape=tape)
    assert r.trades[0]["costCents"] == 86.0


def test_a_dark_stretch_while_a_position_is_open_is_counted():
    # replay15-16: only a recording that ended early counted as blind.
    t0 = CLOSE - 420
    holed = [row(t0, .79, .80), *[row(CLOSE - 100 + 25 * i, .90, .91) for i in range(4)]]
    assert run(holed).st["blind"] == 1
    tape = price_tape.Tape([], [], [book(t0 - 2, .79, .80, 50, 50), book(t0 + 8, .79, .80, 50, 50),
                                    *[book(CLOSE - 100 + 10 * i, .90, .91, 50, 50) for i in range(10)]])
    assert run(holed, tape=tape).st["blind"] == 1
    assert run(steady(t0, n=17)).st["blind"] == 0          # a price every 25 s is not dark


# ───────── what a result says about its own data ────────────────────────────

def _one_order(tape, size=5):
    t0 = CLOSE - 300
    return run(steady(t0), {"crypto15m_order_size": size}, tape).st


def test_an_order_is_labelled_by_what_its_tape_holds():
    # replay15-13, oracle-48: any tape with a price in it was "taped".
    t0 = CLOSE - 300
    late = price_tape.Tape([quote(t0 - 1 + 25 * i, .79, .80) for i in range(12)], [])
    st = _one_order(late)
    assert (st["late"], st["taped"], st["snapshots"]) == (1, 0, 0)
    assert (st["noSize"], st["noTrades"]) == (1, 1)
    assert _one_order(late, size=1)["noSize"] == 0         # one contract needs no size

    sized = [[*quote(t0 - 1 + 4 * i, .79, .80), 40, 40] for i in range(75)]
    st = _one_order(price_tape.Tape(sized, []))
    assert (st["snapshots"], st["late"], st["taped"], st["noSize"]) == (1, 0, 0, 0)

    live = price_tape.Tape([], [], [book(t0 - 1 + 4 * i, .79, .80, 40, 40) for i in range(75)])
    st = _one_order(live)
    assert (st["taped"], st["late"], st["snapshots"], st["noSize"]) == (1, 0, 0, 0)

    st = _one_order(None)
    assert (st["taped"], st["late"], st["snapshots"], st["printed"]) == (0, 0, 0, 0)


def test_data_kind():
    assert replay.data_kind({"orders": 4, "late": 4}, "recorded") == "late-snapshots"
    assert replay.data_kind({"orders": 4, "late": 1}, "recorded") == "mixed"
    assert replay.data_kind({"orders": 4, "late": 0}, "recorded") == "recorded"
    assert replay.data_kind({"orders": 4, "late": 4}, "history") == "history"
    assert replay.data_kind({"orders": 0, "late": 0}, "recorded", 1.0) == "late-snapshots"


@pytest.fixture
def recorded(monkeypatch):
    """replay.replay() on one recorded market whose tape the test chooses."""
    def _recorded(tape, **cfg):
        t0 = CLOSE - 300
        market = {"ticker": T, "close": CLOSE, "close_time": _iso(CLOSE), "up_won": 1, "strike": 100.0}
        monkeypatch.setattr(replay, "_settled_markets", lambda *_a, **_k: [market])
        monkeypatch.setattr(replay, "_read_ticks", lambda *_a, **_k: {T: steady(t0)})
        monkeypatch.setattr(replay, "_with_decisions", lambda _w: 0)
        monkeypatch.setattr(replay.price_tape, "loader", lambda **_k: lambda _t: tape)
        monkeypatch.setattr(replay.latency, "summary", lambda: None)
        return replay.replay(merge_with_defaults({**FAVOURITE, "crypto15m_order_size": 5, **cfg}))
    return _recorded


def test_old_paper_recordings_are_called_what_they_are(recorded):
    t0 = CLOSE - 300
    r = recorded(price_tape.Tape([quote(t0 - 1 + 25 * i, .79, .80) for i in range(12)], []))
    assert r["n"] == 1 and r["dataKind"] == "late-snapshots" and r["source"] == "recorded"
    said = r["caveats"]
    assert "about 25 seconds old" in said[1] and "too good" in said[1]         # [0] is "Only 1 trades"
    assert any("all 5 contracts are assumed to fill at one price" in c for c in said)
    assert any("snapshots about 25s apart, not the live order book" in c for c in said)
    assert not any("detailed price recording" in c or "once a second" in c for c in said)
    assert not any("order speed" in c for c in said)       # the delay is only used on the live book


def test_the_live_order_book_is_still_called_detailed(recorded):
    t0 = CLOSE - 300
    r = recorded(price_tape.Tape([], [], [book(t0 - 1 + 4 * i, .79, .80, 40, 40) for i in range(75)]))
    assert r["n"] == 1 and r["dataKind"] == "recorded" and r["fills"]["taped"] == 1
    assert any("detailed price recording (the live order book)" in c for c in r["caveats"])
    assert not any("25 seconds old" in c or "assumed to fill at one price" in c for c in r["caveats"])


def test_old_late_recordings_do_not_beat_downloaded_history(monkeypatch):
    # Decision 4: 200 quarter-hours of 25-s-late Paper snapshots hid weeks of honest candles.
    own = [{"ticker": f"KXBTC15M-{i}", "close": CLOSE + 900.0 * i} for i in range(200)]
    got = [{"ticker": f"KXBTC15M-H{i}", "close": CLOSE + 900.0 * i} for i in range(150)]
    late = price_tape.Tape([quote(CLOSE - 300 + 25 * i, .5, .51) for i in range(12)], [])
    live = price_tape.Tape([], [], [book(CLOSE - 300 + i, .5, .51, 9, 9) for i in range(12)])
    monkeypatch.setattr(replay, "_settled_markets", lambda *_a, **_k: own)
    monkeypatch.setattr(replay.market_history, "markets", lambda *_a, **_k: got)
    for tape, picked in ((late, "history"), (live, "recorded"), (None, "recorded")):
        monkeypatch.setattr(replay.price_tape, "loader", lambda tape=tape, **_k: lambda _t: tape)
        assert replay.pick_source("production", 60) == picked
        assert replay.late_share(own) == (1.0 if tape is late else 0.0)
    # With nothing downloaded, the old recordings are still better than nothing.
    monkeypatch.setattr(replay.price_tape, "loader", lambda **_k: lambda _t: late)
    monkeypatch.setattr(replay.market_history, "markets", lambda *_a, **_k: [])
    assert replay.pick_source("production", 60) == "recorded"


def test_the_optimizer_says_when_its_markets_were_recorded_late(tmp_path, monkeypatch):
    monkeypatch.setattr(co.replay.dbmod, "db_path", lambda: tmp_path / "x.db")
    start, windows, tapes = datetime(2026, 9, 1, tzinfo=timezone.utc), {}, {}
    for i in range(60):
        seen = start + timedelta(minutes=45 * i + 5)
        name = f"KXBTC15M-{i:04d}"
        windows[name] = [{"ticker": name, "asset": "BTC", "mins_left": 10.0, "yes_bid": .49, "yes_ask": .50,
                          "up_prob": .495, "up_won": i % 2, "change5m_pct": .1 if i % 2 else -.1,
                          "observed_at": f"{seen:%Y-%m-%d %H:%M:%S}",
                          "sig_close": f"{seen + timedelta(minutes=10):%Y-%m-%dT%H:%M:%SZ}"}]
        tapes[name] = price_tape.Tape([quote(seen.timestamp() - 1 + 25 * k, .49, .50) for k in range(20)], [])
    follow = {"name": "follow", "config": {
        "crypto15m_use_rules": True, "crypto15m_entry_style": "taker",
        "crypto15m_rules": [{"field": "change5mPct", "op": ">", "value": 0}],
        "crypto15m_rules_no": [{"field": "change5mPct", "op": "<", "value": 0}]}}
    monkeypatch.setattr(co.replay, "load_windows", lambda env, days, assets=None: windows)
    monkeypatch.setattr(co.price_tape, "loader", lambda **_k: tapes.get)
    r = co.optimize("BTC", strategies=[follow], granularity_h=12)
    assert r["dataKind"] == "late-snapshots" and r["caveat"].startswith("All of these markets were recorded")
    assert "do not rely on this pick" in r["caveat"]
    monkeypatch.setattr(co.price_tape, "loader", lambda **_k: lambda _t: None)
    r = co.optimize("BTC", strategies=[follow], granularity_h=12)
    assert r["dataKind"] == "recorded" and "25 seconds" not in r["caveat"]


# ───────── facts for the verdict ────────────────────────────────────────────

def _trade(i, pnl, cluster=None):
    return {"at": f"2026-07-03 12:{i // 60:02d}:{i % 60:02d}", "won": pnl > 0, "pnlUsd": pnl,
            "costCents": 50.0, "asset": "BTC", **({} if cluster is None else {"cluster": cluster})}


def test_a_result_counts_independent_events_not_markets():
    # Decision 5: seven coins of one quarter-hour are one event.
    trades = [_trade(0, .5, "q1"), _trade(1, .5, "q1"), _trade(2, -.5, "q1"),
              _trade(3, -.5, "q2"), _trade(4, -.5, "q2"), _trade(5, .5, "q3"), _trade(6, 0.0, "q4")]
    r = replay._summarize(trades, 1, 4, [])
    assert (r["n"], r["events"], r["eventsWon"], r["eventsLost"]) == (7, 4, 2, 2)
    alone = replay._summarize([_trade(0, .5), _trade(1, -.5)], 1, 2, [])
    assert (alone["events"], alone["eventsWon"], alone["eventsLost"]) == (2, 1, 1)


def test_the_equity_curve_is_the_whole_run_not_its_last_400_trades():
    # honesty-44: a run that climbed for 1,100 trades and then crashed was drawn as the crash alone.
    trades = [_trade(i, .5 if i < 1100 else -.6) for i in range(1700)]
    r = replay._summarize(trades, 1, 1700, [])
    curve = [e["value"] for e in r["equity"]]
    assert len(curve) <= 400
    assert curve[0] == .5 and curve[-1] == pytest.approx(1100 * .5 - 600 * .6)
    assert max(curve) == pytest.approx(550.0)              # the peak the drawdown is measured from
    assert max(curve) - curve[-1] == pytest.approx(-r["maxDrawdownUsd"])
    assert [e["at"] for e in r["equity"]] == sorted(e["at"] for e in r["equity"])
    short = replay._summarize(trades[:300], 1, 300, [])
    assert len(short["equity"]) == 300


def test_one_game_is_one_event_whatever_market_it_is():
    # honesty-42: winner, first half and total of one game were three "independent events".
    game = replay.event_cluster("KXNCAAFGAME-26DEC24WYOTULN")
    assert game == replay.event_cluster("KXNCAAF1H-26DEC24WYOTULN") == "26DEC24WYOTULN"
    assert replay.event_cluster("KXNCAAFGAME-26DEC24AAABBB") != game
    assert replay.event_cluster(None, "KXBTC15M-26DEC241500-00") == "26DEC241500"
    assert replay.event_cluster("LONE") == "LONE"


def test_the_main_bots_backtest_counts_a_game_once(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "replay.db")
    db.init_db()
    with db.get_db() as conn:
        for name, event in (("KXNCAAFGAME-26DEC24WYOTULN-WYO", "KXNCAAFGAME-26DEC24WYOTULN"),
                            ("KXNCAAF1H-26DEC24WYOTULN-WYO", "KXNCAAF1H-26DEC24WYOTULN")):
            sig = {"ticker": name, "event_ticker": event, "category": "sports", "confidence": 70,
                   "price": .75, "resolved": 1, "outcome_correct": 1, "resolved_price": 1.0,
                   "resolved_at": "2026-07-02 18:00:00", "created_at": "2026-07-02 14:00:00",
                   "trade_id": name, "taker_side": "yes", "count_fp": 100, "dollar_value": 3000,
                   "market_volume": 50000}
            conn.execute(f"INSERT INTO whale_trades ({','.join(sig)}) VALUES ({','.join('?' * len(sig))})",
                         tuple(sig.values()))
    out = replay.replay_main(merge_with_defaults({
        "trade_whales": True, "trade_momentum": True, "min_confidence_whale": 0,
        "min_confidence_momentum": 0, "min_edge_pts_whale": -100, "min_edge_pts_momentum": -100,
        "min_market_volume": 0, "min_entry_price_cents": 1, "max_entry_price_cents": 90,
        "allowed_categories": None, "allowed_whale_categories": None, "max_open_positions": 50,
        "max_daily_new_positions": 50, "trading_hours_enabled": False}), since_days=3650)
    assert out["n"] == 2 and out["events"] == 1 and out["dataKind"] == "recorded"
