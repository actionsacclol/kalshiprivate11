"""The 15m and main-bot backtests must trade what the live engines trade.

Each test here pins a way the old replay scored a strategy nobody was running:
no stops, every order filled, no position limits, one event counted many times.
"""
import random

import pytest

import backtest as bt
import crypto15m_trader as ct
import db
import price_tape
import replay
from config import merge_with_defaults


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "replay.db")
    db.init_db()


def _tick(sec, bid, ask, asset="BTC"):
    return {"asset": asset, "observed_at": f"2026-07-03 12:{10 + sec // 60:02d}:{sec % 60:02d}",
            "mins_left": 5 - sec / 60, "yes_bid": bid, "yes_ask": ask, "no_ask": None,
            "up_prob": (bid + ask) / 2, "up_won": 1, "sig_close": "2026-07-03T12:15:00Z"}


def _cfg(**kw):
    return replay._replay_cfg(merge_with_defaults({
        "crypto15m_direction_mode": "favorite", "crypto15m_entry_threshold": 0.8,
        "crypto15m_entry_style": "taker", "crypto15m_exit_threshold": 0.4,
        **{f"crypto15m_{k}": v for k, v in kw.items()}}))


def _run(windows, cfg, **kw):
    st = {}
    trades, _n = replay.replay_windows(windows, cfg, st, **kw)
    return trades, st


def test_a_stop_books_the_loss_even_when_the_market_later_wins():
    w = {"KXBTC15M-A": [_tick(0, .84, .85), _tick(30, .30, .33), _tick(200, .95, .96)]}
    trades, st = _run(w, _cfg())
    assert st["stopLoss"] == 1 and trades[0]["exitReason"] == "stop_loss"
    fees = bt.kalshi_fee_per_contract(.85, contracts=1) + bt.kalshi_fee_per_contract(.30, contracts=1)
    assert trades[0]["pnlUsd"] == pytest.approx(.30 - .85 - fees)
    # no stop configured -> the same window is a winner
    assert _run(w, _cfg(exit_threshold=0.0))[0][0]["won"] is True


def test_a_resting_bid_fills_only_when_the_ask_comes_to_it():
    cfg = _cfg(entry_style="maker")
    never = {"KXBTC15M-A": [_tick(0, .84, .86), _tick(30, .88, .90), _tick(290, .97, .98)]}
    trades, st = _run(never, cfg)
    assert trades == [] and st["unfilled"] >= 1
    dips = {"KXBTC15M-A": [_tick(0, .84, .86), _tick(30, .82, .83), _tick(290, .97, .98)]}
    trades, _ = _run(dips, cfg)
    assert [t["costCents"] for t in trades] == [84.0]      # our limit, not the ask
    # the other end of the range: assume it filled
    assert _run(never, cfg, assume_filled=True)[0][0]["costCents"] == 84.0


def test_a_resting_bid_is_cancelled_before_the_close():
    late = {"KXBTC15M-A": [_tick(0, .84, .86), _tick(270, .82, .83)]}   # 30s left, lead is 60s
    trades, st = _run(late, _cfg(entry_style="maker"))
    assert trades == [] and st["unfilled"] == 1


def test_coins_share_the_open_position_limit():
    w = {f"KX{a}15M-A": [_tick(i, .84, .85, a), _tick(290, .97, .98, a)]
         for i, a in enumerate(("BTC", "ETH", "SOL"))}
    assert len(_run(w, _cfg(max_concurrent=2))[0]) == 2
    assert len(_run(w, _cfg(max_concurrent=3))[0]) == 3


def test_fee_rounding_ignores_float_dust():
    assert bt.kalshi_fee_per_contract(.5, contracts=4) * 4 == pytest.approx(.07)
    # charged to $0.0001 on Kalshi itself; whole cents only through a broker
    assert bt.kalshi_fee_per_contract(.95) == pytest.approx(.0034)
    assert bt.kalshi_fee_per_contract(.95, tick=.01) == pytest.approx(.01)


def test_the_live_model_gate_still_rounds_its_fee_to_whole_cents():
    # Changing it makes the sniper place more real orders: the owner's decision.
    import crypto15m
    assert crypto15m._fee_cents(95) == pytest.approx(1.0)


def test_plan_entry_is_what_open_entry_sends():
    # The engine and the backtest must keep reading one pricing function.
    import inspect
    assert "plan_entry(a, cfg)" in inspect.getsource(ct._open_entry)
    assert "plan_entry(asset, cfg)" in inspect.getsource(replay._Replay)


def test_edge_range_counts_events_not_trades():
    def mk(cluster):
        return [{"won": i % 2 == 0, "pnlUsd": .5 if i % 2 == 0 else -.45, "contracts": 1,
                 "cluster": cluster(i)} for i in range(400)]
    lone = replay._edge_range(mk(lambda i: i), 1)
    # ten same-result trades per event: far less evidence, so a wider range
    tied = replay._edge_range(mk(lambda i: (i // 20, i % 2)), 1)
    assert tied["evHighCents"] - tied["evLowCents"] > 2 * (lone["evHighCents"] - lone["evLowCents"])
    # nothing to measure -> None, never a confident zero-width range
    wins = [{"won": True, "pnlUsd": .03, "contracts": 1, "cluster": i} for i in range(100)]
    assert replay._edge_range(wins, 1)["evLowCents"] is None
    assert replay._edge_range(mk(lambda i: i % 5), 1)["evLowCents"] is None


def test_main_replay_buys_one_market_once(fresh_db):
    def add(conn, ticker, event, at, resolved=1):
        conn.execute(
            """INSERT INTO whale_trades (trade_id, ticker, event_ticker, title, category,
               taker_side, count_fp, price, dollar_value, market_volume, confidence,
               resolved, outcome_correct, resolved_at, created_at)
               VALUES (?,?,?,'t','sports','yes',100,0.75,3000,50000,70,?,?,?,?)""",
            (f"{ticker}{at}", ticker, event, resolved, 1 if resolved else None,
             "2026-07-02 18:00:00" if resolved else None, f"2026-07-02 {at}"))
    with db.get_db() as conn:
        for m in range(5):
            add(conn, "KXA-1", "KXA", f"14:0{m}:00")        # one market, five prints
        add(conn, "KXA-2", "KXA", "14:06:00")               # same event
        add(conn, "KXB-1", "KXB", "14:07:00")
        add(conn, "KXC-1", "KXC", "14:08:00", resolved=0)   # holds a slot, no result
        add(conn, "KXD-1", "KXD", "14:09:00")               # no slot left
        add(conn, "KXD-1", "KXD", "19:00:00")               # slots freed at 18:00
    cfg = merge_with_defaults({
        "trade_whales": True, "min_confidence_whale": 0, "min_edge_pts_whale": -100,
        "min_market_volume": 0, "min_entry_price_cents": 1, "max_entry_price_cents": 99,
        "allowed_categories": None, "allowed_whale_categories": None,
        "max_open_positions": 3, "max_positions_per_event": 1,
        "max_daily_new_positions": 50, "trading_hours_enabled": False})
    out = replay.replay_main(cfg, since_days=3650)
    assert [t["ticker"] for t in out["trades"]] == ["KXA-1", "KXB-1", "KXD-1"]
    assert any("1 accepted trade(s) have not settled" in c for c in out["caveats"])


def test_resting_fills_are_free_and_exits_are_not():
    dips = {"KXBTC15M-A": [_tick(0, .84, .86), _tick(30, .82, .83), _tick(290, .97, .98)]}
    assert _run(dips, _cfg(entry_style="maker"))[0][0]["pnlUsd"] == pytest.approx(.16)


def test_the_last_slots_go_to_the_coins_the_engine_asks_first():
    # listed backwards, one of them written a second later
    w = {f"KX{a}15M-A": [_tick(i, .84, .85, a), _tick(290, .97, .98, a)]
         for i, a in ((0, "XRP"), (1, "SOL"), (0, "ETH"), (1, "BTC"))}
    assert [t["asset"] for t in _run(w, _cfg(max_concurrent=3))[0]] == ["BTC", "ETH", "SOL"]


def test_a_sold_market_is_not_bought_again():
    up = [_tick(0, .84, .85), _tick(30, .96, .97), _tick(60, .84, .85), _tick(290, .97, .98)]
    trades, st = _run({"KXBTC15M-A": up}, _cfg(take_profit_cents=95, entry_max=.9))
    assert [t["exitReason"] for t in trades] == ["take_profit"]
    down = [_tick(0, .84, .85), _tick(30, .30, .33), _tick(60, .84, .85), _tick(290, .97, .98)]
    assert len(_run({"KXBTC15M-A": down}, _cfg())[0]) == 1


def _ms(rows, start=1783080600.0):
    return [{**_tick(int(s), b, a, coin), "observed_ms": int((start + s) * 1000)}
            for s, b, a, coin in rows]


def test_a_sold_position_holds_its_slot_until_the_second_poll(monkeypatch):
    monkeypatch.setattr(replay.poll_clock, "interval_sec", lambda cfg: 4.0)
    btc = _ms([(0, .84, .85, "BTC"), (4, .96, .97, "BTC")])
    eth = _ms([(s, *((.84, .85) if s > 0 else (.5, .52)), "ETH") for s in (0, 4, 8, 12)])
    trades, _ = _run({"KXBTC15M-A": btc, "KXETH15M-A": eth},
                     _cfg(take_profit_cents=95, max_concurrent=1))
    assert [t["asset"] for t in trades] == ["BTC", "ETH"]
    assert trades[1]["minsLeft"] == pytest.approx(5 - 12 / 60)


def test_decisions_replace_the_sparse_ticks_and_ticks_fill_the_holes(monkeypatch):
    ticks = [replay._label(t, {"up_won": 1, "close_time": "2026-07-03T12:15:00Z", "strike": 100.0})
             for t in _ms([(0, .5, .52, "BTC"), (26, .5, .52, "BTC"), (200, .5, .52, "BTC")])]
    saved = _ms([(4 * i, .84, .85, "BTC") for i in range(10)])
    monkeypatch.setattr(price_tape, "load_decisions", lambda t: saved)
    w = {"KXBTC15M-A": ticks}
    assert replay._with_decisions(w) == 1
    rows = w["KXBTC15M-A"]
    assert len(rows) == 11 and rows[-1]["observed_ms"] == ticks[-1]["observed_ms"]
    assert all(r["up_won"] == 1 and r["sig_close"] for r in rows)


def test_a_guessed_strike_is_unknown_and_fails_the_move_filter():
    row = {**_tick(0, .84, .85), "strike": 99.0, "delta_signed_pct": .5, "model_prob": .99}
    real = {"up_won": 1, "close_time": "2026-07-03T12:15:00Z", "strike": 100.0}
    a = replay.tick_to_asset(replay._label(dict(row), real), _cfg(min_delta_pct=.1), "")
    assert a["strikeUsd"] is a["modelProb"] is a["deltaSignedPct"] is None and not a["signal"]
    same = replay._label({**row, "strike": 100.0}, real)
    assert replay.tick_to_asset(same, _cfg(min_delta_pct=.1), "")["signal"]


def test_rules_that_compare_coins_need_the_whole_snapshot():
    coins = replay.crypto15m.ALL_ASSETS
    w = {f"KX{a}15M-A": [_tick(0, *((.2, .22) if a == coins[-1] else (.84, .85)), a)] for a in coins}
    replay._stamp_cross_fields(replay._snapshots(w))
    first = replay.tick_to_asset(w[f"KX{coins[0]}15M-A"][0], _cfg(), "")
    assert first["peersAgree"] == pytest.approx(5 / 6, abs=.001)
    assert first["marketBias"] == pytest.approx(5 / 7, abs=.001)
    assert first["arbEdgeCents"] == pytest.approx(-1.0)
    w = {k: [_tick(0, .84, .85, v[0]["asset"])] for k, v in list(w.items())[1:]}
    replay._stamp_cross_fields(replay._snapshots(w))
    assert next(iter(w.values()))[0].get("peers_agree") is None


def test_missing_fields_are_reported_from_both_rule_sets():
    cfg = {**_cfg(), "crypto15m_use_rules": True,
           "crypto15m_rules": [{"field": "rsi"}], "crypto15m_rules_no": [{"field": "nope"}]}
    assert replay._missing_rule_fields(cfg) == ["nope"]


def _store(env="production"):
    with db.get_db() as conn:
        for q in range(3):
            for a in ("BTC", "ETH"):
                tk, close = f"KX{a}15M-{q}", f"2026-07-03T1{q}:15:00Z"
                conn.execute(
                    """INSERT INTO crypto15m_signals (ticker, asset, close_time, resolved, up_won, kalshi_env)
                       VALUES (?,?,?,1,1,?)""", (tk, a, close, env))
                for s, b in ((0, .84), (290, .97)):
                    conn.execute(
                        """INSERT INTO crypto15m_ticks (ticker, asset, observed_at, mins_left,
                           yes_bid, yes_ask, up_prob, kalshi_env) VALUES (?,?,?,?,?,?,?,?)""",
                        (tk, a, f"2026-07-03 1{q}:{10 + s // 60}:{s % 60:02d}", 5 - s / 60, b, b + .01, b, env))


def test_streaming_gives_the_same_trades_as_loading_everything(fresh_db, monkeypatch):
    _store()
    cfg = _cfg()
    everything, _ = _run(replay.load_windows("production", 3650), cfg)
    monkeypatch.setattr(replay, "_CHUNK", 1)
    out = replay.replay(cfg, since_days=3650)
    assert out["n"] == 6 and out["windowsScanned"] == 6
    assert sorted(t["ticker"] for t in out["trades"]) == sorted(t["ticker"] for t in everything)
    assert set(replay.load_windows("production", 3650, ["ETH"])) == {f"KXETH15M-{q}" for q in range(3)}


def test_a_worthless_90c_strategy_is_rarely_called_profitable():
    rng = random.Random(7)
    for quarters in (60, 200):
        hits = 0
        for _ in range(1500):
            trades = []
            for q in range(quarters):
                shared = rng.random()       # the three coins mostly move together
                for _coin in range(3):
                    won = (shared if rng.random() < .7 else rng.random()) < .90
                    trades.append({"won": won, "pnlUsd": .1 if won else -.9,
                                   "costCents": 90.0, "cluster": q})
            low = replay._edge_range(trades, 1)["evLowCents"]
            hits += low is not None and low > 0
        assert hits / 1500 <= .04, quarters


def _signal(conn, table, ticker, **kw):
    row = {"ticker": ticker, "event_ticker": ticker, "category": "sports", "confidence": 70,
           "price": .75, "resolved": 1, "outcome_correct": 1, "resolved_price": 1.0,
           "resolved_at": "2026-07-02 18:00:00", "created_at": "2026-07-02 14:00:00",
           **({"trade_id": ticker, "taker_side": "yes", "count_fp": 100, "dollar_value": 3000,
               "market_volume": 50000} if table == "whale_trades" else
              {"signal_type": "trade_cluster", "direction": "yes", "price": .40}), **kw}
    conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                 tuple(row.values()))


def _main(**kw):
    return replay.replay_main(merge_with_defaults({
        "trade_whales": True, "trade_momentum": True, "min_confidence_whale": 0,
        "min_confidence_momentum": 0, "min_edge_pts_whale": -100, "min_edge_pts_momentum": -100,
        "min_market_volume": 0, "min_entry_price_cents": 1, "max_entry_price_cents": 90,
        "allowed_categories": None, "allowed_whale_categories": None,
        "max_open_positions": 50, "max_daily_new_positions": 50,
        "trading_hours_enabled": False, **kw}), since_days=3650)


def test_main_replay_applies_the_scanner_settings(fresh_db):
    with db.get_db() as conn:
        _signal(conn, "whale_trades", "SMALL")
        _signal(conn, "whale_trades", "BIG", dollar_value=9000)
        _signal(conn, "whale_trades", "CHEAP", dollar_value=9000, price=.55)
    names = lambda out: {t["ticker"] for t in out["trades"]}
    assert names(_main()) == {"SMALL", "BIG", "CHEAP"}
    assert names(_main(min_whale_usd=5000, min_entry_price_frac=.6)) == {"BIG"}
    assert any("smallest whale trade saved is $3,000" in c for c in _main(min_whale_usd=500)["caveats"])


def test_momentum_without_a_saved_price_is_left_out_and_counted(fresh_db):
    with db.get_db() as conn:
        _signal(conn, "alerts", "OLD")
        _signal(conn, "alerts", "NEW", yes_bid=.41, yes_ask=.43)
        _signal(conn, "alerts", "RAN", yes_bid=.55, yes_ask=.57)      # past the 5c cap
        _signal(conn, "alerts", "HIGH", price=.70, yes_bid=.70, yes_ask=.71)
    out = _main()
    assert [(t["ticker"], t["costCents"]) for t in out["trades"]] == [("NEW", 43.0)]
    assert any("1 momentum alert(s) were left out" in c for c in out["caveats"])
    assert {t["ticker"] for t in _main(contrarian_only=False)["trades"]} == {"NEW", "HIGH"}


def test_a_market_settled_at_a_fraction_pays_the_fraction(fresh_db):
    with db.get_db() as conn:
        _signal(conn, "whale_trades", "HALF", outcome_correct=None, resolved_price=.5)
    t = _main()["trades"][0]
    assert t["pnlUsd"] == pytest.approx(
        (.5 - .76 - bt.kalshi_fee_per_contract(.76, contracts=t["contracts"])) * t["contracts"], abs=.001)


def test_a_slot_is_free_when_the_market_settled_not_when_the_app_noticed(fresh_db):
    with db.get_db() as conn:
        _signal(conn, "whale_trades", "A", settled_at="2026-07-02T15:00:00Z")
        _signal(conn, "whale_trades", "B", created_at="2026-07-02 16:00:00")
    assert _main(max_open_positions=1)["n"] == 2


def test_order_styles_are_mirrored_or_get_no_verdict(fresh_db):
    with db.get_db() as conn:
        _signal(conn, "whale_trades", "FAR")
        _signal(conn, "whale_trades", "NEAR", price=.87)
        _signal(conn, "whale_trades", "RAN", yes_bid=.80, yes_ask=.82)     # past the 5c cap
    assert [t["ticker"] for t in _main(order_style="market")["trades"]] == ["FAR", "NEAR"]
    out = _main(order_style="limit_mid", trade_convergence=True)
    assert out["noVerdict"] and out["evLowCents"] is None
    assert any("Convergence" in c for c in out["caveats"])


def test_a_held_coin_stays_taken_until_kalshi_publishes_the_result():
    run = replay._Replay(_cfg())
    run.meta["A"] = {"up_won": 1, "close": 1000.0, "last": 1000.0, "close_iso": ""}
    run.live["A"] = {"status": "filled", "side": "up", "asset": "BTC", "ticker": "A", "tape": None,
                     "contracts": 1, "cost": .5, "fee": 0.0, "minsLeft": 1, "at": "2026-07-03 12:00:00"}
    run._close_out("A")
    assert run.busy == {"BTC": 1000.0 + replay.SETTLE_LAG_SEC}
