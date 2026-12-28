"""A script must be tested on what it gets live, and the result must say what
its prices and fills rest on.

From the December 2026 audit of the script backtest: the same rule written in a
helper function was tested on other inputs, signals with no result yet vanished
from the stream, every tape was called 'the detailed price recording', a 500
contract order filled at one price without a word, and live and the test handed
the script different keys and a different time budget."""
import asyncio
import json
import time
import types
import zlib
from datetime import datetime, timedelta, timezone

import pytest

import crypto15m
import db
import indicators
import kalshi_api
import market_history as mh
import price_tape
import replay
import script_backtest as sb
import script_engine as se
import script_sandbox
import trader
from config import merge_with_defaults

UP = "def decide(ctx):\n    return {'side': 'up', 'price': 'ask'}\n"
T0 = datetime(2026, 7, 3, 12, 0, tzinfo=timezone.utc)
CLOSE = (int(time.time()) // 900 - 8) * 900
COINS = crypto15m.ALL_ASSETS


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "scripts.db")
    db.init_db()
    se._compiled.clear()


def _market(coin="BTC", start=T0, up_won=1, quotes=((60, .49, .50), (300, .49, .50), (600, .49, .50))):
    """One recorded quarter-hour market: quotes are (seconds in, yes bid, yes ask)."""
    close = start + timedelta(minutes=15)
    ticker = f"KX{coin}15M-{start:%y%m%d%H%M}"
    return ticker, [{
        "ticker": ticker, "asset": coin, "yes_bid": b, "yes_ask": a, "up_prob": (a + b) / 2,
        "observed_at": f"{start + timedelta(seconds=s):%Y-%m-%d %H:%M:%S}",
        "mins_left": 15 - s / 60, "up_won": up_won, "sig_close": f"{close:%Y-%m-%dT%H:%M:%SZ}",
    } for s, b, a in quotes]


@pytest.fixture
def play(monkeypatch):
    """A script over recorded markets (no price tape unless a test gives one)."""
    def _play(markets, code, **cfg):
        by_window = dict(markets)
        monkeypatch.setattr(sb, "_history", lambda *a: [(by_window, replay._snapshots(by_window), 0)])
        return sb.run(merge_with_defaults({"script_max_open": 99, "crypto15m_order_size": 1, **cfg}), code)
    return _play


def _tape(monkeypatch, tape):
    monkeypatch.setattr(price_tape, "loader", lambda **k: lambda ticker: tape)


def _download(prices, n=1):
    """`n` finished quarter-hours of every coin in `prices` (coin -> yes bid in
    tenths of a cent), as the download keeps them: one price a minute."""
    rows = []
    for k in range(n):
        at = CLOSE - k * 900
        for coin, price in prices.items():
            minutes = [[at - (14 - i) * 60, *[price] * 4, *[price + 10] * 4, 101.0,
                        {"change5m_pct": 0.5, "sigma1m": 0.001}] for i in range(14)]
            rows.append((f"KX{coin}15M-{at}", coin, at, 1, 100.0, zlib.compress(json.dumps(minutes).encode())))
    mh._save(rows)


def _text(out):
    return " ".join(out["caveats"])


# ── the same rule, however it is written (scripts-20) ──

PACK = """
def decide(ctx):
    pa = ctx["peersAgree"]
    log("peers", pa)
    if pa is not None and pa < 0.8:
        return None
    return {"side": ctx["favorite"], "price": "ask"}
"""
PACK_HELPER = """
def pick(c):
    pa = c["peersAgree"]
    log("peers", pa)
    if pa is not None and pa < 0.8:
        return None
    return {"side": c["favorite"], "price": "ask"}
def decide(ctx):
    return pick(ctx)
"""


def test_a_rule_in_a_helper_function_is_tested_on_the_same_inputs():
    # Four coins lean up and three down: nobody has 80% of the others on its side.
    _download({c: (700 if i < 4 else 300) for i, c in enumerate(COINS)}, n=3)
    cfg = merge_with_defaults({"script_max_open": 99})
    direct = sb.run(cfg, PACK, since_days=7)
    helper = sb.run(cfg, PACK_HELPER, since_days=7)
    assert direct["source"] == helper["source"] == "history"
    assert "peers None" not in helper["scriptLogs"]            # it was empty for the helper
    assert helper["scriptLogs"] == direct["scriptLogs"]
    assert (helper["n"], helper["totalPnlUsd"]) == (direct["n"], direct["totalPnlUsd"]) == (0, 0)


def test_the_other_coins_are_read_even_when_only_one_trades():
    _download({c: 700 for c in COINS})
    out = sb.run(merge_with_defaults({"crypto15m_assets": ["BTC"]}), PACK_HELPER, since_days=7)
    assert set(out["scriptLogs"]) == {"peers 1.0"}             # all six others agree
    assert set(out["byAsset"]) == {"BTC"}                      # and only the one coin trades


# ── signals with no result yet (scripts-21) ──

def _signals(rows):
    with db.get_db() as conn:
        for i, (at, event, won) in enumerate(rows):
            conn.execute(
                """INSERT INTO whale_trades (trade_id, ticker, event_ticker, taker_side, price, count_fp,
                       dollar_value, resolved, outcome_correct, resolved_at, created_at)
                   VALUES (?,?,?,'yes',0.6,1,5000,?,?,?,?)""",
                (f"t{i}", f"{event}-M", event, 0 if won is None else 1, won,
                 None if won is None else f"{at + timedelta(hours=2):%Y-%m-%d %H:%M:%S}",
                 f"{at:%Y-%m-%d %H:%M:%S}"))


def test_a_follow_with_no_result_yet_keeps_its_place_and_stays_out_of_the_profit():
    now = datetime.now(timezone.utc) - timedelta(days=5)
    # Two markets that never settle in the data, then three that do.
    _signals([(now + timedelta(hours=3 * i), f"EV{i}", None if i < 2 else 1) for i in range(5)])
    code = "def decide_signal(s):\n    log('asked', s['ticker'])\n    return True\n"
    out = sb.run(merge_with_defaults({"script_daily_loss_usd": 0, "script_max_open": 2}), code)
    r = out["signalResult"]
    # Live both places are taken from the second signal on: nothing else is bought.
    assert (r["n"], r["stillOpen"], r["totalPnlUsd"]) == (0, 2, 0)
    assert out["scriptLogs"] == ["asked EV0-M", "asked EV1-M"]
    text = " ".join(r["caveats"])
    assert "2 followed signal(s) have no result yet" in text and "3 signal(s) arrived while" in text
    assert "left out" not in text
    # With room for them all, the settled ones are traded and the open ones still counted.
    r = sb.run(merge_with_defaults({"script_daily_loss_usd": 0, "script_max_open": 9}), code)["signalResult"]
    assert (r["n"], r["stillOpen"]) == (3, 2)


# ── what the prices and fills rest on (scripts-23, scripts-19, honesty-46) ──

def _ms(seconds):
    return T0.timestamp() * 1000 + seconds * 1000


def test_an_old_paper_recording_is_called_late_not_detailed(play, monkeypatch):
    # Prices only, no size and no order book: Kalshi's market list, about 25 s old.
    _tape(monkeypatch, price_tape.Tape([[_ms(s), 490, 500] for s in range(60, 890, 25)], []))
    out = play([_market()], UP)
    assert (out["fills"]["late"], out["fills"]["taped"], out["fills"]["snapshots"]) == (1, 0, 0)
    text = _text(out)
    assert "25 seconds old" in text and "looks better here than it can be" in text
    assert "snapshots about 25s apart" in text and "detailed price recording" not in text
    assert "no list of Kalshi's trades" in text             # this tape has none


def test_order_book_snapshots_are_called_snapshots(play, monkeypatch):
    _tape(monkeypatch, price_tape.Tape([[_ms(s), 490, 500, 40, 40] for s in range(60, 890, 4)],
                                       [[_ms(30), 495, 1, 1.0]]))
    out = play([_market()], UP)
    assert (out["fills"]["snapshots"], out["fills"]["late"], out["fills"]["taped"]) == (1, 0, 0)
    text = _text(out)
    assert "snapshots about 4s apart, not the live order book" in text
    assert "25 seconds old" not in text and "detailed price recording" not in text
    assert "no list of Kalshi's trades" not in text         # trades cover the order's time
    assert "that is an estimate" in text                    # sizes: the queue estimate is used


def test_only_the_live_order_book_is_the_detailed_recording(play, monkeypatch):
    _tape(monkeypatch, price_tape.Tape([], [], [[_ms(s), 490, 500, 40, 40] for s in (60, 300, 600)]))
    out = play([_market()], UP)
    assert (out["fills"]["taped"], out["fills"]["late"], out["fills"]["snapshots"]) == (1, 0, 0)
    assert "detailed price recording (the live order book)" in _text(out)


def test_an_order_is_not_filled_at_a_price_older_than_the_one_the_script_saw(play, monkeypatch):
    # The rule is replay's (_behind); the script test has its own loop over the
    # rows and must keep it. The tape stops at 40c, 15 s before the row the
    # script decides on (50c).
    _tape(monkeypatch, price_tape.Tape([[_ms(s), 390, 400, 9, 9] for s in range(0, 290, 5)], []))
    out = play([_market(quotes=((300, .49, .50), (600, .49, .50)))], UP)
    assert out["trades"][0]["costCents"] == 50.0            # was 40.0: 10c too cheap


def _late_markets(n):
    return [{"ticker": f"KXBTC15M-{i}", "close": float(i), "up_won": 1, "strike": 1.0, "close_time": "x"}
            for i in range(n)]


def test_late_recordings_are_not_preferred_to_downloaded_history(monkeypatch):
    _download({"BTC": 600}, n=3)
    monkeypatch.setattr(replay, "_settled_markets", lambda *_a: _late_markets(sb.ENOUGH_WINDOWS + 4))
    _tape(monkeypatch, price_tape.Tape([[1000.0 * s, 490, 500] for s in range(0, 250, 25)], []))
    notes = []
    assert sb._pick_source("production", 7, None, notes) == "history"
    assert "25 seconds old" in notes[0] and "Downloaded history is used instead" in notes[0]
    # The same number of recordings made with sizes are the better source, as before.
    _tape(monkeypatch, price_tape.Tape([[1000.0 * s, 490, 500, 9, 9] for s in range(0, 250, 25)], []))
    assert sb._pick_source("production", 7, None, notes := []) == "recorded" and not notes
    # No tape at all cannot be told apart: it counts as fine, as before.
    monkeypatch.setattr(price_tape, "loader", lambda **k: lambda ticker: None)
    assert sb._pick_source("production", 7, None) == "recorded"


def test_with_only_late_recordings_they_are_used_and_the_result_says_so(play, monkeypatch):
    monkeypatch.setattr(replay, "_settled_markets", lambda *_a: _late_markets(5))
    _tape(monkeypatch, price_tape.Tape([[_ms(s), 490, 500] for s in (60, 85, 110, 300, 600)], []))
    assert sb._pick_source("production", 7, None) == "recorded"      # nothing was downloaded
    assert "25 seconds old" in _text(play([_market()], UP))


BIG = "def decide(ctx):\n    return {'side': 'up', 'price': 'ask', 'size': 500}\n"


def test_a_large_order_with_no_recorded_depth_says_its_fill_is_a_guess(play, monkeypatch):
    for tape in (None, price_tape.Tape([[_ms(s), 490, 500] for s in (60, 300, 600)], [])):
        _tape(monkeypatch, tape)
        out = play([_market()], BIG, script_max_contracts=10_000)
        assert out["trades"][0]["contracts"] == 500 and out["fills"]["noSize"] == 1
        assert "more than one contract (up to 500)" in _text(out) and "fill in full at one price" in _text(out)
        one = play([_market()], UP)
        assert one["fills"]["noSize"] == 0 and "more than one contract" not in _text(one)


def test_downloaded_history_says_the_same_about_size():
    _download({"BTC": 600})
    out = sb.run(merge_with_defaults({"script_max_contracts": 10_000}), BIG, since_days=7)
    assert out["source"] == "history" and out["trades"][0]["contracts"] == 500
    assert out["fills"]["noSize"] == 1 and "more than one contract (up to 500)" in _text(out)
    # A minute's path is not a recording of any kind.
    assert not any(out["fills"][k] for k in ("taped", "printed", "snapshots", "late"))


def test_a_partly_filled_order_is_reported(play, monkeypatch):
    # Three on offer at 50c, then the price runs away: the other 7 never fill.
    book = [[_ms(60), 490, 500, 9, 3]] + [[_ms(s), 690, 700, 9, 9] for s in (61, 300, 600, 880)]
    _tape(monkeypatch, price_tape.Tape([], [], book))
    out = play([_market()], "def decide(ctx):\n    return {'side': 'up', 'price': 'ask', 'size': 10}\n")
    assert out["trades"][0]["contracts"] == 3 and out["fills"]["partial"] == 1
    assert "1 order(s) were only partly filled" in _text(out)
    assert out["fills"]["noSize"] == 0 and "more than one contract" not in _text(out)


def test_exits_priced_on_a_guess_are_reported(play):
    script = script_sandbox.CompiledScript("t", UP, trusted=False)
    sim = sb._ScriptReplay(script, merge_with_defaults({}), deadline=time.perf_counter() + 60)
    sim.st.update(orders=3, exitUnknown=2)
    text = " ".join(sb._caveats(sim, script, {}, 3, 0, None, None, 60))
    assert "2 exit(s) came while no prices were being recorded, so their sale price is a guess" in text


def test_a_skipped_every_order_filled_run_is_not_silent(play, monkeypatch):
    bid = "def decide(ctx):\n    return {'side': 'up', 'price': 30}\n"       # never reached
    assert "did not fill" not in _text(play([_market()], bid))
    # The same test with 150 of its 240 seconds gone after the first run.
    clock = iter([0.0])
    monkeypatch.setattr(sb, "time", types.SimpleNamespace(perf_counter=lambda: next(clock, 150.0)))
    out = play([_market()], bid)
    assert out["fills"]["unfilled"] == 1 and out["fills"]["allFilledCents"] is None
    assert "1 order(s) did not fill" in _text(out) and "is not known" in _text(out)


def test_plain_recordings_keep_the_plain_sentences(play):
    text = _text(play([_market()], UP))
    assert "only when the market reached its price" in text      # no sizes, no trades: no queue estimate
    assert "final minute" not in text                            # recordings do have it


# ── the final minute on downloaded history (ai-journey-37) ──

def test_downloaded_history_says_it_cannot_show_the_final_minute():
    _download({"BTC": 600})
    out = sb.run(merge_with_defaults({}), "def decide(ctx):\n    log(ctx['minsLeft'])\n", since_days=7)
    assert out["source"] == "history" and min(map(float, out["scriptLogs"])) == 1.0
    assert "The final minute is not in this data" in _text(out) and "settlePrints is always 0" in _text(out)


# ── the same keys, live and in a test (scripts-24, scripts-25) ──

KEYS = """
def decide(ctx):
    for k in ctx: log("ctx", k)
    for k in ctx["portfolio"]: log("portfolio", k)
    return {"side": "up", "price": "ask"}
def on_fill(p, state):
    for k in p: log("position", k)
"""


def _live_ctx(monkeypatch, **cfg_over):
    """The ctx the live engine hands decide(), from a real snapshot of a faked market."""
    cfg = merge_with_defaults({"scripts_live_enabled": True, "scripts_paper_mode": True, **cfg_over})
    close = datetime.now(timezone.utc) + timedelta(minutes=5)
    market = {"ticker": "KXBTC15M-T1", "close_time": f"{close:%Y-%m-%dT%H:%M:%SZ}", "status": "open",
              "yes_bid_dollars": "0.6200", "yes_ask_dollars": "0.6400", "no_ask_dollars": "0.3800",
              "last_price_dollars": "0.63", "floor_strike": 100000.0}

    async def markets(**_k):
        return [market], ""

    async def top(_ticker):
        return {"yes_bid_cents": 62.0, "yes_ask_cents": 64.0, "yes_bid_size": 5.0, "yes_ask_size": 7.0,
                "read_ms": int(time.time() * 1000)}

    async def ind(_asset):
        return indicators.compute([100000.0 + i for i in range(91)], [1.0] * 91)

    monkeypatch.setattr(kalshi_api, "fetch_markets", markets)
    monkeypatch.setattr(crypto15m, "asset_indicators", ind)
    asset = asyncio.run(crypto15m._asset_snapshot(
        {"asset": "BTC", "series": "KXBTC15M"}, 100050.0, cfg, time.time(), top))
    assert asset["hasMarket"] and asset["quoteSource"] == "book"
    seen = {}

    async def snap(_cfg):
        return {"assets": [asset]}

    async def hook(mod, name, *args):
        seen[name] = args[0]

    async def no_balance(_cfg, force=False):
        return 0, None

    monkeypatch.setattr(crypto15m, "snapshot", snap)
    monkeypatch.setattr(se, "_call_hook", hook)
    monkeypatch.setattr(trader, "refresh_balance", no_balance)
    row = {"id": "s1", "enabled": 1, "code": UP, "trusted": 0, "state_json": "{}", "name": "x"}
    monkeypatch.setattr(db, "list_user_scripts", lambda conn: [row])
    asyncio.run(se.run_tick(cfg, authed=False))
    return seen["decide"]


@pytest.mark.parametrize("indicators_on", [True, False])
def test_a_test_hands_the_script_the_keys_live_does(play, monkeypatch, indicators_on):
    out = play([_market()], KEYS)
    test_keys, test_portfolio, test_position = (
        sorted(line.split()[1] for line in out["scriptLogs"] if line.startswith(kind))
        for kind in ("ctx", "portfolio", "position"))
    live = _live_ctx(monkeypatch, crypto15m_indicator_detect=indicators_on)
    trend = set(sb.CTX_KEYS[-10:])
    if indicators_on:
        assert sorted(live) == test_keys
    else:
        # With indicators off the snapshot has no trend fields. A read is None,
        # never a KeyError, and a default still works: filling the keys with
        # None made ctx.get("rsi", 50) answer None, and a live script that
        # compared it was switched off.
        assert sorted(set(live) | trend) == test_keys and not trend & set(live)
        assert live["ema12VsSma20Pct"] is None and live.get("ema12VsSma20Pct", 0.0) == 0.0
        with pytest.raises(KeyError):
            live["notAField"]
    assert sorted(live["portfolio"]) == test_portfolio == ["balanceUsd", "openCount", "openPositions", "todayPnlUsd"]
    assert sorted(se._pos_lite({})) == test_position
    assert "costCents" not in test_position and "totalPnlUsd" not in test_portfolio
    # Every field the guide documents is a key on both sides, never a KeyError.
    import script_docs
    assert all(live[name] is None or name in live for name in script_docs.FIELD_DOCS)


def test_every_snapshot_field_is_recorded_worked_out_or_named_as_live_only():
    given = set(replay.tick_to_asset({}, merge_with_defaults({}), "")) | {"strikeSource", "deltaUsd", "arbSignal"}
    assert set(sb.CTX_KEYS) - given - set(sb.LIVE_ONLY) == {"error"}
    assert given <= set(sb.CTX_KEYS)                       # and a test has no key of its own


def test_live_only_fields_are_none_not_an_error_and_the_result_names_them(play):
    out = play([_market()], """
def helper(c):
    return c["quoteMs"], c.get("yesAskSize"), c["strikeSource"], c["portfolio"]["todayPnlUsd"]
def decide(ctx):
    log(helper(ctx))
    return {"side": "up", "price": "ask"}
""")
    assert out["scriptError"] is None and out["n"] == 1
    assert out["scriptLogs"][0] == "(None, None, None, 0.0)"
    text = _text(out)
    assert "they were empty every time in this data: quoteMs, strikeSource, yesAskSize" in text
    assert "(quoteMs, yesAskSize: never recorded" in text
    assert "portfolio" not in text                         # it is filled in every test


def test_the_strike_source_is_there_to_be_checked():
    _download({"BTC": 600})
    out = sb.run(merge_with_defaults({}), "def decide(ctx):\n    log(ctx['minsLeft'], ctx['strikeSource'], "
                                         "ctx['strikeUsd'], ctx['deltaUsd'])\n", since_days=7)
    # Kalshi publishes the strike within about 20 seconds of the open (measured,
    # market_history._STRIKE_AFTER_MIN), so the first minute's close has it.
    assert out["scriptLogs"][0] == "14.0 kalshi 100.0 1.0" and out["scriptLogs"][-1] == "1.0 kalshi 100.0 1.0"
    assert out["scriptError"] is None and "empty every time" not in _text(out)


def test_an_error_from_a_value_that_is_only_empty_here_is_not_blamed_on_live(play):
    out = play([_market()], "def decide(ctx):\n    if ctx['quoteMs'] > 5: return None\n")
    assert out["scriptError"] and "TypeError" in out["scriptError"]
    assert "may come from a value that is empty only in this test: quoteMs" in _text(out)
    assert "Live, the same error switches the script off" not in _text(out)
    # An error that has nothing to do with it is still said to stop the script live.
    out = play([_market()], "def decide(ctx):\n    return 1 / 0\n")
    assert "Live, the same error switches the script off" in _text(out)


def test_a_misspelt_name_is_called_that(play):
    out = play([_market()], "def decide(ctx):\n    if ctx.get('minutesLeft', 9) > 5: return None\n")
    assert "names that are not ctx fields: minutesLeft" in _text(out) and "empty live too" in _text(out)
    assert "empty every time" not in _text(out)


def test_the_warning_on_saving_is_only_about_real_live_only_fields():
    import service
    assert service._script_warnings("def decide(ctx):\n    return ctx['portfolio']['todayPnlUsd']\n") == []
    assert service._script_warnings("def decide(ctx):\n    return ctx['strikeSource'], ctx['minsLeft']\n") == []
    # Read through a helper, under another name.
    helper = "def pick(c):\n    return c['quoteMs'] or c.get('open15mUsd')\ndef decide(ctx):\n    return pick(ctx)\n"
    assert service._script_warnings(helper) == [
        "Reads ctx fields that are LIVE-ONLY (None during backtests): open15mUsd, quoteMs"]
    typo = service._script_warnings("def decide(ctx):\n    return ctx.get('minutesLeft')\n")
    assert len(typo) == 1 and "Not ctx fields" in typo[0] and "did you mean minsLeft?" in typo[0]
    assert "LIVE-ONLY" not in typo[0]
    assert script_sandbox.find_key_reads("def f(s):\n    return s['quoteMs'], state['x']\n", sb.LIVE_ONLY) == ["quoteMs"]


def test_a_total_loss_stop_cannot_work_in_a_test_and_not_live(play):
    code = UP.replace("return", "if ctx['portfolio'].get('totalPnlUsd', 0) < -0.2: return None\n    return")
    markets = [_market(start=T0 + timedelta(minutes=30 * i), up_won=0) for i in range(6)]
    assert play(markets, code, script_daily_loss_usd=0)["n"] == 6      # as live: the key is not there


# ── one time budget (scripts-26) ──

def test_the_test_and_live_share_one_time_budget(play, monkeypatch):
    assert sb.DECIDE_BUDGET_MS == se.DECIDE_BUDGET_MS == 50.0
    asked = []
    real = script_sandbox.CompiledScript.first_answer
    monkeypatch.setattr(script_sandbox.CompiledScript, "first_answer",
                        lambda self, hook, args, budget_ms=0.0: asked.append(budget_ms) or real(self, hook, args, budget_ms))
    play([_market()], UP)
    assert set(asked) == {se.DECIDE_BUDGET_MS}


# ── MACD of a cheap coin (scripts-28) ──

def test_macd_keeps_its_digits_for_a_coin_worth_cents():
    import math
    btc = [100_000.0 * (1 + 0.0004 * math.sin(i / 3.0) + 0.00001 * i) for i in range(91)]
    doge = [p * 5e-7 for p in btc]                           # the same moves at 5 cents
    big, small = indicators.macd(btc), indicators.macd(doge)
    for key in ("macd", "signal", "hist"):
        assert small[key] / 5e-7 == pytest.approx(big[key], rel=1e-4), key      # was off by up to 30%
        assert big[key] == round(big[key], 6)                # large values are rounded as before
    assert small["cross"] == big["cross"]
    # A flat price is still exactly 0, not what is left over from the arithmetic.
    flat = indicators.macd([0.05] * 91)
    assert flat["hist"] == 0.0 and flat["macd"] == 0.0
