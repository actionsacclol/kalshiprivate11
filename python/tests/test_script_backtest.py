"""A script must learn, order and fill in a backtest exactly when it would live.

The old replay played one market to its end before starting the next, so a script
could read one coin's result and bet on the others of the same quarter-hour."""
import json
import random
from datetime import datetime, timedelta, timezone

import pytest

import backtest as bt
import db
import price_tape
import replay
import script_backtest as sb
import script_engine
from config import merge_with_defaults

UP = "def decide(ctx):\n    return {'side': 'up', 'price': 'ask'}\n"
T0 = datetime(2026, 7, 3, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "scripts.db")
    db.init_db()


def _market(coin="BTC", start=T0, up_won=1, quotes=((60, .49, .50), (300, .49, .50), (600, .49, .50))):
    """One quarter-hour market: quotes are (seconds in, yes bid, yes ask)."""
    close = start + timedelta(minutes=15)
    ticker = f"KX{coin}15M-{start:%y%m%d%H%M}"
    return ticker, [{
        "ticker": ticker, "asset": coin, "yes_bid": b, "yes_ask": a, "up_prob": (a + b) / 2,
        "observed_at": f"{start + timedelta(seconds=s):%Y-%m-%d %H:%M:%S}",
        "mins_left": 15 - s / 60, "up_won": up_won, "sig_close": f"{close:%Y-%m-%dT%H:%M:%SZ}",
    } for s, b, a in quotes]


@pytest.fixture
def play(monkeypatch):
    def _play(markets, code, **cfg):
        by_window = dict(markets)
        monkeypatch.setattr(sb, "_history", lambda *a: [(by_window, replay._snapshots(by_window), 0)])
        return sb.run(merge_with_defaults({"script_max_open": 99, "crypto15m_order_size": 1, **cfg}), code)
    return _play


def test_a_result_arrives_after_every_coin_of_that_quarter_hour_decided(play):
    out = play([_market("BTC"), _market("ETH"), _market("BTC", T0 + timedelta(minutes=15))], """
def decide(ctx):
    log("decide", ctx["asset"], ctx["minsLeft"], ctx["portfolio"]["todayPnlUsd"])
    if ctx["asset"] == "BTC": return {"side": "up", "price": "ask"}
def on_fill(p, state): log("fill", p["asset"], p["won"], p["pnlUsd"])
def on_settle(p, state): log("settle", p["asset"], p["won"])
""")
    log = out["scriptLogs"]
    settled = log.index("settle BTC True")
    assert max(i for i, x in enumerate(log[:settled]) if x.startswith("decide ETH")) == \
        max(i for i, x in enumerate(log) if x.startswith("decide ETH"))
    assert "fill BTC None None" in log[:settled]       # and the fill never gives it away
    assert all(x.endswith(" 0.0") for x in log[:settled] if x.startswith("decide"))
    # The next market opens at the close, but Kalshi has not paid out yet.
    assert out["n"] == 2 and out["scriptError"] is None


def test_reading_same_quarter_hour_results_gains_nothing(play):
    rng = random.Random(4)
    markets = []
    for i in range(300):                               # every coin settles the same way
        up = rng.random() < .5
        markets += [_market(c, T0 + timedelta(minutes=15 * i), int(up)) for c in ("BTC", "ETH", "SOL")]
    out = play(markets, """
def on_settle(p, state):
    state[p["ticker"].split("-")[1]] = p["side"] if p["won"] else ("down" if p["side"] == "up" else "up")
def decide(ctx):
    k = state.get(ctx["ticker"].split("-")[1])
    if ctx["asset"] == "BTC" or k: return {"side": k or "up", "price": "ask"}
""", script_daily_loss_usd=0)
    # Betting the known side on ETH and SOL used to win every time.
    assert out["n"] == 300 and set(out["byAsset"]) == {"BTC"}
    assert out["evLowCents"] < 0


def test_a_limit_order_rests_and_fills_at_its_own_price(play):
    bid = "def decide(ctx):\n    return {'side': 'up', 'price': 45}\n" \
          "def on_settle(p, state): log(p['status'], p['contracts'], p['won'])\n"
    later = _market("ETH", T0 + timedelta(minutes=30))
    out = play([_market(quotes=((60, .49, .50), (300, .42, .43), (600, .90, .91))), later], bid)
    assert out["n"] == 1 and out["trades"][0]["costCents"] == 45.0
    assert out["trades"][0]["pnlUsd"] == pytest.approx(.55)      # resting orders pay no fee here
    assert out["fills"]["unfilled"] == 1
    assert out["fills"]["allFilledCents"] == pytest.approx(55.0)
    # An order that never filled holds its slot, then ends as cancelled.
    out = play([_market(), later], bid, script_max_open=1)
    assert out["n"] == 0 and out["scriptLogs"] == ["canceled 0 None"]


def test_one_order_per_market_even_after_it_expires(play):
    out = play([_market(quotes=((60, .49, .50), (300, .49, .50), (870, .2, .21)))],
               "def decide(ctx):\n    log('asked')\n    return {'side': 'up', 'price': 30}\n")
    assert out["n"] == 0 and out["scriptLogs"] == ["asked"]


def test_the_open_position_limit_holds(play):
    coins = [_market(c) for c in ("BTC", "ETH", "SOL", "XRP")]
    assert play(coins, UP, script_max_open=2)["n"] == 2
    assert play(coins, UP, script_max_open=3)["n"] == 3


def test_the_daily_loss_limit_switches_the_script_off_for_the_day(play):
    markets = [_market(start=T0 + timedelta(minutes=30 * i), up_won=0) for i in range(30)]
    out = play(markets, UP, script_daily_loss_usd=2.0)
    days = {d["day"]: d["n"] for d in out["byDay"]}
    assert days == {"2026-07-03": 4, "2026-07-04": 4}      # 51.75c lost each time
    assert any("daily loss limit" in c for c in out["caveats"])
    assert play(markets, UP, script_daily_loss_usd=0)["n"] == 30


def test_script_exits(play):
    path = _market(quotes=((60, .49, .50), (300, .60, .62), (600, .30, .32)))
    fee = bt.kalshi_fee_per_contract
    buy = "def decide(ctx):\n    return {'side': 'up', 'price': 'ask'%s}\n"
    # The app-wide 40c stop does not touch script positions.
    assert play([path], buy % "")["trades"][0]["exitReason"] == "settlement"
    out = play([path], buy % ", 'stop_loss_cents': 35")
    assert out["trades"][0]["pnlUsd"] == pytest.approx(.30 - .50 - fee(.50) - fee(.30), abs=1e-4)
    assert play([path], buy % ", 'take_profit_pct': 0.2")["trades"][0]["exitReason"] == "take_profit"
    out = play([path], buy % "" + "def manage(p, ctx):\n    if p['curBidCents'] >= 60: return 'sell'\n")
    assert out["trades"][0]["exitReason"] == "script_exit"
    assert out["fills"]["scriptExit"] == 1 and out["fills"]["takeProfit"] == 0


def test_script_positions_use_the_same_exit_settings_as_live():
    live = json.loads(script_engine._SCRIPT_MGMT_SNAPSHOT)
    assert {k: live[k] for k in sb._EXIT_CFG} == sb._EXIT_CFG


def test_the_recorded_tape_and_the_order_delay_are_used(play, monkeypatch):
    t0 = T0.timestamp() * 1000
    # 50c when the script looks, 60c by the time the order lands; back at 51c later.
    # Order book rows with sizes: prices alone, with no size and no book, are an
    # old Paper snapshot recording, and that is no longer called detailed.
    tape = price_tape.Tape([], [], [[t0 + 60_000, 490, 500, 5, 5], [t0 + 60_050, 590, 600, 5, 5],
                                    [t0 + 90_000, 500, 510, 5, 5]])
    monkeypatch.setattr(price_tape, "loader", lambda **k: lambda ticker: tape)
    assert play([_market()], UP)["trades"][0]["costCents"] == 50.0
    monkeypatch.setattr(sb.latency, "summary", lambda: {"delayMs": 100})
    out = play([_market()], UP)
    assert out["fills"]["taped"] == 1
    assert out["trades"][0]["costCents"] == 51.0       # it rested at its 51c limit


@pytest.mark.parametrize("body", ["return {'side': 'sideways', 'price': 'ask'}", "return 1 / 0"])
def test_what_switches_a_script_off_live_ends_the_test(play, body):
    out = play([_market()], f"def decide(ctx):\n    {body}\n")
    assert out["scriptError"] and out["n"] == 0


def _signals(rows):
    with db.get_db() as conn:
        for i, (at, event, won) in enumerate(rows):
            conn.execute(
                """INSERT INTO whale_trades (trade_id, ticker, event_ticker, taker_side, price, count_fp,
                       dollar_value, resolved, outcome_correct, resolved_at, created_at)
                   VALUES (?,?,?,'yes',0.6,1,5000,1,?,?,?)""",
                (f"t{i}", f"{event}-M", event, won, f"{at + timedelta(hours=2):%Y-%m-%d %H:%M:%S}",
                 f"{at:%Y-%m-%d %H:%M:%S}"))


def test_signal_follows_respect_the_limit_and_count_events_once():
    now = datetime.now(timezone.utc) - timedelta(days=5)
    # 40 events, 5 prints each within minutes; every print of an event has one result.
    _signals([(now + timedelta(hours=3 * e, minutes=m), f"EV{e}", e % 2)
              for e in range(30) for m in range(5)])
    code = "def decide_signal(s):\n    return True\n"
    r = sb.run(merge_with_defaults({"script_daily_loss_usd": 0}), code)["signalResult"]
    assert r["n"] == 60                                # two open at a time, not five
    many = sb.run(merge_with_defaults({"script_daily_loss_usd": 0, "script_max_open": 99}), code)["signalResult"]
    assert many["n"] == 150
    # Buying one event five times is not five times the evidence.
    assert many["tStat"] == pytest.approx(r["tStat"], abs=0.05)


def test_signals_do_not_meet_a_script_that_already_saw_every_result(play):
    _signals([(datetime.now(timezone.utc) - timedelta(days=5), "EV", 1)])
    code = UP + ("def on_settle(p, state): state['seen'] = 1\n"
                 "def decide_signal(s):\n    log('knows', 'seen' in state)\n    return True\n")
    out = play([_market()], code)
    assert out["n"] == 1 and "knows False" in out["scriptLogs"]


def test_a_signal_nobody_was_selling_is_not_bought():
    _signals([(datetime.now(timezone.utc) - timedelta(days=5), "EV", 1)])
    with db.get_db() as conn:
        conn.execute("UPDATE whale_trades SET book_ms = 1")
    r = sb.run(merge_with_defaults({}), "def decide_signal(s):\n    return True\n")["signalResult"]
    assert r["n"] == 0 and any("nobody was selling" in c for c in r["caveats"])


def test_public_trades_alone_are_not_called_a_detailed_recording(play, monkeypatch):
    tape = price_tape.Tape([], [[T0.timestamp() * 1000 + 90_000, 500, 1, 1.0]])
    monkeypatch.setattr(price_tape, "loader", lambda **k: lambda ticker: tape)
    out = play([_market()], UP)
    assert (out["fills"]["taped"], out["fills"]["printed"]) == (0, 1)
    assert any("public list of trades" in c for c in out["caveats"])


def test_each_coin_gets_its_own_cpu_budget():
    import script_sandbox as box
    slow = "def decide(ctx):\n    for i in range(ctx['n']): pass\n    return ctx.get('go')\n"
    s = box.CompiledScript("t", slow, trusted=False)
    n = box.MAX_TRACE_EVENTS // 3            # two steps a turn: one call fits, two would not
    assert s.first_answer("decide", [{"n": n}] * 3, budget_ms=60_000) == (3, None)
    assert s.first_answer("decide", [{"n": 1}, {"n": 1, "go": 7}, {"n": 1}]) == (1, 7)
    with pytest.raises(box.ScriptError):
        s.first_answer("decide", [{"n": 1}, {"n": 3 * n}], budget_ms=60_000)
