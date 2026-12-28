"""One verdict, made in the engine, for the screen and for AI agents alike.

From the December 2026 audit: the words that made a backtest honest ("Not enough
data to judge", "Could be luck") lived only in the screen, so an agent got the
bare numbers; the range knew nothing of the data's own error, so +0.4c on minute
candles that are 3c off could read "Profitable"; 0 trades came back as a 0% win
rate; and the reality check called 30 of 40 orders filled differently a match,
in green, because the errors cancelled."""
import json
import os
import re
import time
import zlib
from datetime import datetime, timedelta, timezone

import pytest

import crypto15m
import db
import market_history as mh
import mcp_workbench as wb
import price_tape
import reality_check as rc
import replay
import script_backtest as sb
from config import merge_with_defaults

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src", "components")


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "verdict.db")
    db.init_db()


def _res(lo, hi, *, events=40, won=25, n=80, kind="recorded", fills=None, **kw):
    """A finished result as replay.replay leaves it, before the verdict."""
    return {"n": n, "evLowCents": lo, "evHighCents": hi, "events": events, "eventsWon": won,
            "eventsLost": events - won, "dataKind": kind, "windowsScanned": 7 * events,
            "fills": {"orders": n, "late": 0, "allFilledCents": None, **(fills or {})},
            "equity": [{"at": "2026-12-21 05:07:00", "value": 1.0}, {"at": "2026-12-24 04:44:00", "value": 2.0}],
            **kw}


def _id(*a, **kw):
    return replay.verdict(_res(*a, **kw))["id"]


# ── the rule ────────────────────────────────────────────────────────────────

def test_the_range_decides_and_says_what_it_counted():
    assert _id(1.0, 5.0) == "profitable"
    assert _id(-5.0, -1.0) == "losing"
    assert _id(-4.7, 0.7) == "could-be-luck"
    v = replay.verdict(_res(1.0, 5.0))
    assert (v["title"], v["tone"]) == ("Profitable in this data", "good")
    assert (v["events"], v["eventsWon"], v["eventsLost"]) == (40, 25, 15)
    # Title, reason, the events with winners and losers, and the data, in one text.
    assert v["text"].startswith("Profitable in this data. The likely edge is between +1.0¢ and +5.0¢")
    assert "40 separate quarter-hours: 25 made money, 15 did not." in v["text"]
    assert "the app's own recordings (280 markets)" in v["text"]
    assert "Trades from 2026-12-21 to 2026-12-24." in v["text"]
    assert replay.verdict(_res(-5.0, -1.0))["tone"] == "bad"
    assert replay.verdict(_res(-4.7, 0.7))["tone"] == "warn"


def test_nothing_reads_as_positive_on_fewer_events_than_a_range_needs():
    # Even when somebody hands in a range: 29 events, or 9 losing ones, prove nothing.
    assert (replay.MIN_EVENTS, replay.MIN_EACH) == (30, 10)
    for events, won in ((29, 15), (40, 31), (40, 9)):
        v = replay.verdict(_res(1.0, 5.0, events=events, won=won))
        assert v["id"] == "too-few" and v["tone"] == "warn"
        assert f"This run has {events}: {won} made money and {events - won} did not." in v["reason"]
    assert _id(1.0, 5.0, events=30, won=20) == "profitable"
    # No range at all, however many trades.
    v = replay.verdict(_res(None, None, n=67, events=30, won=28))
    assert v["id"] == "too-few" and "at least 30 separate quarter-hours, with 10 winning and 10 losing" in v["reason"]


def test_an_edge_inside_the_error_of_downloaded_minutes_is_not_a_profit():
    # honesty-45: results on downloaded history were up to about 3c off real trades
    # (7.8 since 2026-12-25: the widest gap on 114 markets against a full record that
    # looks at the bot's pace, with that record up to a second behind).
    v = replay.verdict(_res(0.4, 2.1, kind="history"))
    assert (v["id"], v["title"], v["tone"]) == ("within-data-error", "Too close to call on this data", "warn")
    assert "up to about 7.8¢ per contract off" in v["reason"] and "cannot tell a profit from a loss" in v["reason"]
    # The largest gap measured (replay.HISTORY_CHECK), it was 3.0 by eye.
    assert (v["dataErrorCents"], v["dataErrorBothWays"]) == (7.8, True)
    assert "downloaded history (280 markets): one price a minute" in v["data"]["text"]
    assert _id(7.8, 9.0, kind="history") == "within-data-error"
    assert _id(7.9, 9.0, kind="history") == "profitable"
    # The same holds for a loss that small: the data cannot tell.
    assert _id(-2.0, -0.5, kind="history") == "within-data-error"
    assert _id(-9.0, -7.9, kind="history") == "losing"
    assert _id(-2.0, 0.5, kind="history") == "could-be-luck"
    # The app's own good recordings carry no such figure.
    assert _id(0.4, 2.1) == "profitable"
    assert replay.verdict(_res(0.4, 2.1))["dataErrorCents"] is None


def test_old_late_recordings_cannot_show_a_profit_inside_what_they_flatter():
    late = {"orders": 80, "late": 80}
    v = replay.verdict(_res(5.0, 9.0, kind="late-snapshots", fills=late))
    assert v["id"] == "within-data-error" and v["dataErrorCents"] == 11.0 and not v["dataErrorBothWays"]
    assert "flatter this result by up to about 11.0¢" in v["reason"]
    assert "about 25 seconds late" in v["data"]["text"]
    assert _id(11.5, 15.0, kind="late-snapshots", fills=late) == "profitable"
    # They flatter, so a loss on them is a loss.
    assert _id(-5.0, -1.0, kind="late-snapshots", fills=late) == "losing"
    # Half the orders in old recordings: half the error.
    half = {"orders": 80, "late": 40}
    assert _id(5.0, 9.0, kind="mixed", fills=half) == "within-data-error"
    assert _id(6.0, 9.0, kind="mixed", fills=half) == "profitable"
    assert "40 of 80 orders" in replay.verdict(_res(6.0, 9.0, kind="mixed", fills=half))["data"]["text"]


def test_both_fill_assumptions_must_agree():
    assert _id(-5.0, -1.0, fills={"allFilledCents": 1.4}) == "depends-on-fills"
    assert _id(1.0, 5.0, fills={"allFilledCents": -0.5}) == "depends-on-fills"
    assert _id(-5.0, -1.0, fills={"allFilledCents": -0.5}) == "losing"
    v = replay.verdict(_res(-5.0, -1.0, fills={"allFilledCents": 1.4}))
    assert "+1.4¢ if every order had filled" in v["reason"] and v["allFilledCents"] == 1.4


def test_what_cannot_be_tested_and_no_trades_are_said_as_such():
    v = replay.verdict(_res(None, None, n=0, events=0, won=0, noVerdict="The final minute is not in downloaded history."))
    assert (v["id"], v["reason"]) == ("cannot-judge", "The final minute is not in downloaded history.")
    # A reason not to judge outranks any range.
    assert _id(1.0, 5.0, noVerdict="why") == "cannot-judge"
    v = replay.verdict(_res(None, None, n=0, events=0, won=0))
    assert (v["id"], v["title"]) == ("no-trades", "No trades to judge")


def _trades(n, clusters, losing=0):
    return [{"ticker": f"KXBTC15M-{i}", "asset": "BTC", "side": "up", "costCents": 90.0, "minsLeft": 5.0,
             "won": i >= losing, "pnlUsd": 0.08 if i >= losing else -0.92, "contracts": 20,
             "at": f"2026-12-{20 + i % 4:02d} 12:{i % 60:02d}:00", "exitReason": "settlement",
             "cluster": f"q{i % clusters}"} for i in range(n)]


def test_a_missing_range_says_why_with_thirty_trades_or_more():
    # ai-journey-30 / honesty-40: 57 trades in 9 quarter-hours got no range and no word.
    res = replay.judged(replay._summarize(_trades(57, 9), 20, 63, ["a caveat"]))
    assert res["evLowCents"] is None and (res["events"], res["eventsWon"]) == (9, 9)
    assert res["verdict"]["id"] == "too-few" and "This run has 9: 9 made money and 0 did not." in res["verdict"]["reason"]
    assert res["caveats"][0].startswith(
        "No likely range could be given: 57 trades are 9 separate events (9 made money, 0 did not)")
    assert res["caveats"][-1] == "a caveat"
    # With a range there is nothing to explain.
    ok = replay._summarize(_trades(80, 40, losing=15), 20, 280, [])
    assert ok["evLowCents"] is not None and not any("separate events" in c for c in ok["caveats"])


def test_no_trades_is_no_rate_and_no_edge():
    # honesty-43: 0.0 was shown as a 0% win rate and a 0.00c edge.
    empty = replay._summarize([], 20, 63, [])
    assert empty["winRate"] is None and empty["netEvCentsPerContract"] is None
    assert (empty["n"], empty["totalPnlUsd"], empty["contractsTraded"]) == (0, 0.0, 0)
    some = replay._summarize(_trades(3, 3), 1, 3, [])
    # `contracts` stays the setting; contractsTraded is what the trades held.
    assert (some["contracts"], some["contractsTraded"], some["winRate"]) == (1, 60, 1.0)


# ── every backtest carries it ───────────────────────────────────────────────

CLOSE = (int(time.time()) // 900 - 8) * 900
UP = "def decide(ctx):\n    return {'side': 'up', 'price': 'ask'}\n"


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


def test_the_15m_backtest_is_judged_on_what_it_ran_on(monkeypatch):
    _download({c: 700 for c in crypto15m.ALL_ASSETS}, n=3)
    cfg = merge_with_defaults({"crypto15m_direction_mode": "favorite", "crypto15m_entry_threshold": 0.6,
                               "crypto15m_entry_style": "taker", "crypto15m_use_rules": False})
    out = replay.replay(cfg, since_days=7, source="history")
    v = out["verdict"]
    assert out["n"] > 0 and (v["id"], v["eventUnit"]) == ("too-few", "quarter-hour")
    assert (v["events"], v["eventsWon"] + v["eventsLost"]) == (out["events"], out["events"])
    assert v["events"] <= 3 and v["data"]["kind"] == "history" and v["dataErrorCents"] == replay.HISTORY_ERROR_CENTS
    # Settings downloaded history cannot test: said in the verdict, with no trades.
    sniper = merge_with_defaults({"crypto15m_direction_mode": "model", "crypto15m_use_rules": False,
                                  "crypto15m_model_midwindow": False})
    out = replay.replay(sniper, since_days=7, source="history")
    assert out["n"] == 0 and out["verdict"]["id"] == "cannot-judge"
    assert out["verdict"]["reason"] == out["noVerdict"]
    # Nothing recorded at all.
    monkeypatch.setattr(price_tape, "loader", lambda **k: lambda ticker: None)
    out = replay.replay(cfg, since_days=7, source="recorded")
    assert (out["n"], out["winRate"], out["verdict"]["id"]) == (0, None, "no-trades")


def test_a_script_test_is_judged_too_and_says_what_it_ran_on():
    _download({c: 700 for c in crypto15m.ALL_ASSETS}, n=3)
    out = sb.run(merge_with_defaults({"script_max_open": 99}), UP, since_days=7)
    assert out["source"] == "history" and out["dataKind"] == "history" and out["n"] > 0
    v = out["verdict"]
    assert v["id"] == "too-few" and v["data"]["kind"] == "history" and v["events"] == out["events"] <= 3
    text = " ".join(out["caveats"])
    # The measured figures, in replay's own words (history_caveats), not the old
    # "off by 1 to 5c" or "within about 3¢ ... about 19 in 20 orders".
    assert all(c in out["caveats"] for c in replay.history_caveats(script=True))
    assert "1 to 5" not in text and "within about 3" not in text and "19 in 20" not in text
    assert "the limit this test ran with" in text and "as your script settings say" not in text


def test_a_test_with_no_orders_still_says_its_recordings_were_late(monkeypatch):
    close = (datetime.now(timezone.utc) - timedelta(days=2)).replace(minute=15, second=0, microsecond=0)
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO crypto15m_signals (asset, series, ticker, close_time, resolved, up_won, kalshi_env)
               VALUES ('BTC','KXBTC15M','KXBTC15M-A',?,1,1,'production')""", (close.strftime("%Y-%m-%dT%H:%M:%SZ"),))
    # Prices only, no size and no order book: an old Paper recording.
    late = price_tape.Tape([[(close.timestamp() - 600 + 25 * i) * 1000, 490, 500, None] for i in range(20)], [])
    monkeypatch.setattr(price_tape, "loader", lambda **k: lambda _t: late)
    monkeypatch.setattr(sb, "_history", lambda *a: [])
    out = sb.run(merge_with_defaults({}), "def decide(ctx):\n    return None\n", source="recorded")
    assert (out["n"], out["fills"]["orders"], out["dataKind"]) == (0, 0, "late-snapshots")
    assert out["verdict"]["id"] == "no-trades" and "about 25 seconds late" in out["verdict"]["data"]["text"]
    monkeypatch.setattr(price_tape, "loader", lambda **k: lambda _t: None)
    out = sb.run(merge_with_defaults({}), "def decide(ctx):\n    return None\n", source="recorded")
    assert out["dataKind"] == "recorded"


def _signals(rows):
    with db.get_db() as conn:
        for i, (ticker, event, won) in enumerate(rows):
            conn.execute(
                """INSERT INTO whale_trades (trade_id, ticker, event_ticker, taker_side, price, count_fp,
                       dollar_value, resolved, outcome_correct, resolved_at, created_at)
                   VALUES (?,?,?,'yes',0.6,1,5000,1,?,?,?)""",
                (f"t{i}", ticker, event, won,
                 f"{datetime.now(timezone.utc) - timedelta(days=4):%Y-%m-%d %H:%M:%S}",
                 f"{datetime.now(timezone.utc) - timedelta(days=5) + timedelta(minutes=i):%Y-%m-%d %H:%M:%S}"))


FOLLOW = "def decide_signal(s):\n    return True\n"


def test_a_script_that_only_follows_signals_is_judged_there():
    # honesty-40 (f): the zeroed 15m block beside the real result read as "never traded".
    _signals([("KXNCAAFGAME-26DEC24WYOTULN-WYO", "KXNCAAFGAME-26DEC24WYOTULN", 1),
              ("KXNCAAF1H-26DEC24WYOTULN-WYO", "KXNCAAF1H-26DEC24WYOTULN", 1)])
    out = sb.run(merge_with_defaults({"script_daily_loss_usd": 0, "script_max_open": 9}), FOLLOW)
    assert out["n"] == 0 and out["winRate"] is None
    assert out["verdict"]["id"] == "no-trades" and "no decide()" in out["verdict"]["reason"]
    assert "signalResult" in out["verdict"]["text"]
    sig = out["signalResult"]
    # The winner and the first half of one game win and lose together: one event.
    assert (sig["n"], sig["events"]) == (2, 1)
    v = sig["verdict"]
    assert (v["id"], v["eventUnit"], v["data"]["kind"], v["events"]) == ("too-few", "event", "signals", 1)
    assert "separate events" in v["reason"] and "2 signals the app saved" in v["data"]["text"]


def test_the_main_bots_backtest_is_judged():
    _signals([("KXNCAAFGAME-26DEC24WYOTULN-WYO", "KXNCAAFGAME-26DEC24WYOTULN", 1)])
    out = replay.replay_main(merge_with_defaults({}), since_days=30)
    v = out["verdict"]
    assert v["eventUnit"] == "event" and v["data"]["kind"] == "signals"
    assert v["id"] == ("too-few" if out["n"] else "no-trades") and "trades_all" not in out


# ── a script's sale is not priced on a tape that is behind (scripts-22, rest) ──

def test_a_script_sale_is_not_priced_on_a_stale_tape(monkeypatch):
    start = datetime(2026, 7, 3, 12, 0, tzinfo=timezone.utc)
    close = start + timedelta(minutes=15)
    ticker = f"KXBTC15M-{start:%y%m%d%H%M}"
    rows = [{"ticker": ticker, "asset": "BTC", "yes_bid": b, "yes_ask": a, "up_prob": (a + b) / 2,
             "observed_at": f"{start + timedelta(seconds=s):%Y-%m-%d %H:%M:%S}", "mins_left": 15 - s / 60,
             "up_won": 0, "sig_close": f"{close:%Y-%m-%dT%H:%M:%SZ}"}
            for s, b, a in ((60, .49, .50), (300, .30, .31), (600, .30, .31))]
    ms = lambda s: start.timestamp() * 1000 + s * 1000     # noqa: E731
    # The tape is half a minute behind the row the script reads: it still holds 49c.
    tape = price_tape.Tape([[ms(60), 490, 500, None], [ms(270), 490, 500, None]], [])
    monkeypatch.setattr(price_tape, "loader", lambda **k: lambda _t: tape)
    by_window = {ticker: rows}
    monkeypatch.setattr(sb, "_history", lambda *a: [(by_window, replay._snapshots(by_window), 0)])
    code = UP + ("def manage(pos, ctx):\n"
                 "    if pos['curBidCents'] is not None and pos['curBidCents'] <= 35:\n"
                 "        return {'action': 'sell'}\n")
    out = sb.run(merge_with_defaults({"script_max_open": 99, "crypto15m_order_size": 1}), code, source="recorded")
    assert out["n"] == 1 and out["fills"]["scriptExit"] == 1
    # Bought at 50c, sold on the 30c bid the script saw: about 23c lost, not the
    # 4.5c of a sale at the tape's old 49c.
    assert out["totalPnlUsd"] < -0.15


# ── agents: the verdict first, and how to read it ───────────────────────────

def test_an_agent_gets_the_verdict_first_and_whole():
    res = replay.judged(replay._summarize(_trades(57, 9), 20, 63, ["a caveat"]))
    out = wb._backtest_answer("note", res, {"sinceDays": 60})
    assert list(out)[:2] == ["note", "verdict"]
    assert out["verdict"] == res["verdict"] == out["result"]["verdict"]
    assert out["verdict"]["title"] == "Not enough data to judge"


def test_the_reading_note_names_every_verdict_and_the_new_fields():
    text = wb._HOW_TO_READ
    for vid in replay.VERDICT_TITLES:
        assert vid in text, vid
    assert f"about {replay.HISTORY_ERROR_CENTS:.0f} cents on downloaded minute" in text
    assert f"up to {replay.LATE_ERROR_CENTS:.0f} on old recordings" in text
    for word in ("contractsTraded", "eventsWon", "dataKind", "late-snapshots", "noSize", "noTrades"):
        assert word in text, word


def test_a_patch_key_the_app_does_not_know_is_reported():
    # ai-journey-33: {"max_open": 7} changed nothing and said nothing.
    note = wb._patch_note({"script_max_open": 7, "max_open": 7, "script_max_positions": 7})
    assert note["configPatch"]["applied"] == ["script_max_open"]
    assert note["configPatch"]["ignored"] == ["max_open", "script_max_positions"]
    assert "changed nothing" in note["configPatch"]["note"]
    assert wb._patch_note({}) == {}
    assert "ignored" not in wb._patch_note({"script_max_open": 7})["configPatch"]


# ── the screen draws the engine's words ─────────────────────────────────────

def _tsx(name):
    with open(os.path.join(SRC, name), encoding="utf-8") as f:
        return f.read()


def test_the_screen_has_a_title_for_every_verdict_and_decides_nothing():
    tsx = _tsx("BacktestVerdict.tsx")
    # The ids are typed once, in the contract both sides share.
    with open(os.path.join(SRC, "..", "..", "shared", "types.ts"), encoding="utf-8") as f:
        ids = f.read().split("export interface BacktestVerdictData", 1)[1].split("title: string", 1)[0]
    for vid, title in replay.VERDICT_TITLES.items():
        if vid != "no-trades":                       # the page says that one itself
            assert f"'{title}'" in tsx, title
        assert f"'{vid}'" in ids, vid
    # Its sentence about too few events states the engine's own numbers.
    assert (f"at least {replay.MIN_EVENTS} separate events, with {replay.MIN_EACH} winning "
            f"and {replay.MIN_EACH} losing ones") in tsx
    # It reads the verdict and never compares the range with zero itself.
    assert not re.search(r"(evLowCents|evHighCents|lo|hi)\s*\??\??\s*\)?\s*[<>]=?\s*0", tsx)
    # The title of a loss inside the data's error is the engine's, word for word.
    assert f"'{replay.LOST_BUT_CLOSE_TITLE}'" in tsx


def test_the_reality_card_has_a_title_for_every_verdict():
    tsx = _tsx("RealityCheckCard.tsx")
    for vid, title in rc.VERDICT_TITLES.items():
        assert f"'{title}'" in tsx and (f"'{vid}'" in tsx or f"{vid}:" in tsx), vid
    assert "tooGoodCents" not in tsx and "< 0.5" not in tsx


# ── the reality check (honesty-41) ──────────────────────────────────────────

def _pair(i, real, test, ordered=10):
    return {"id": i, "ordered": ordered, "detailed": True, "real": real, "test": test}


def _f(cents, n, pnl, exit="settlement"):
    return {"cents": cents, "contracts": n, "exit": exit, "pnlUsd": pnl}


NO = {"cents": None, "contracts": 0, "exit": "unfilled_expired", "pnlUsd": 0.0}


def test_the_gap_is_told_per_contract_that_traded():
    # 150 resting orders, 120 never fill for anybody; the 30 that do are 2c a
    # contract better in the backtest. Per contract ORDERED that is 0.4c: "match".
    # (30 filled, not 20: with fewer the check now says too few, audit 2.)
    pairs = [_pair(i, NO, NO) for i in range(120)] + \
            [_pair(200 + i, _f(90.0, 10, 0.30), _f(90.0, 10, 0.50)) for i in range(30)]
    s = rc._summary(pairs, 150)
    assert (s["tooGoodCents"], s["gapPerTradedCents"], s["traded"]) == (0.4, 2.0, 300)
    assert (s["verdict"]["id"], s["verdict"]["tone"]) == ("better", "bad")
    assert "2.0¢ per contract traded more than you got" in s["verdict"]["reason"]


def test_errors_that_cancel_are_not_a_match():
    # The backtest fills 15 orders that never filled and misses 15 that did.
    pairs = ([_pair(i, NO, _f(90.0, 10, 1.0)) for i in range(15)]
             + [_pair(50 + i, _f(90.0, 10, 1.0), NO) for i in range(15)]
             + [_pair(90 + i, _f(90.0, 10, 1.0), _f(90.0, 10, 1.0)) for i in range(10)])
    s = rc._summary(pairs, 40)
    assert (s["gapPerTradedCents"], s["sameFill"], s["typicalGapCents"]) == (0.0, 10, 7.5)
    v = s["verdict"]
    assert (v["id"], v["tone"]) == ("fills-differ", "warn")
    assert "agrees on 10 of 40 orders" in v["reason"] and "15 filled only in the backtest" in v["reason"]


def test_a_match_needs_the_orders_to_agree_one_by_one():
    same = [_pair(i, _f(90.0, 10, 1.0), _f(90.0, 10, 1.01)) for i in range(40)]
    s = rc._summary(same, 40)
    assert (s["verdict"]["id"], s["verdict"]["tone"], s["verdict"]["needOrders"]) == ("match", "good", 30)
    # Same fills, same endings, same total, but every order 5c a contract off one way or the other.
    apart = [_pair(i, _f(90.0, 10, 1.0), _f(90.0, 10, 1.5 if i % 2 else 0.5)) for i in range(40)]
    s = rc._summary(apart, 40)
    assert (s["gapPerTradedCents"], s["typicalGapCents"]) == (0.0, 5.0)
    assert s["verdict"]["id"] == "orders-differ" and "errors cancel" in s["verdict"]["reason"]
    # Filled alike, but most ended differently.
    ends = [_pair(i, _f(90.0, 10, 1.0), _f(90.0, 10, 1.0, "stop_loss" if i < 20 else "settlement"))
            for i in range(40)]
    assert rc._summary(ends, 40)["verdict"]["id"] == "exits-differ"
    # The other direction, too few, nothing filled, nothing checked.
    worse = [_pair(i, _f(90.0, 10, 1.0), _f(90.0, 10, 0.5)) for i in range(40)]
    assert rc._summary(worse, 40)["verdict"]["id"] == "worse"
    assert rc._summary(same[:29], 29)["verdict"]["id"] == "too-few"
    assert rc._summary([_pair(i, NO, NO) for i in range(40)], 40)["verdict"]["id"] == "nothing-filled"
    assert rc._summary([], 12)["verdict"] is None


def test_only_the_live_order_book_counts_as_detailed(monkeypatch):
    # Snapshots with sizes, 20 s apart, have a price at the moment too. That is not "detailed".
    close = (datetime.now(timezone.utc) - timedelta(days=2)).replace(hour=12, minute=15, second=0, microsecond=0)
    t0, ticker = close - timedelta(minutes=5), "KXBTC15M-A"
    stamp = lambda sec: (t0 + timedelta(seconds=sec)).strftime("%Y-%m-%d %H:%M:%S")     # noqa: E731
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO crypto15m_signals (asset, series, ticker, close_time, resolved, up_won, kalshi_env)
               VALUES ('BTC','KXBTC15M',?,?,1,1,'production')""", (ticker, close.strftime("%Y-%m-%dT%H:%M:%SZ")))
        for sec, bid, ask in ((0, .84, .86), (150, .88, .90), (280, .97, .98)):
            conn.execute(
                """INSERT INTO crypto15m_ticks (asset, ticker, observed_at, mins_left, yes_bid, yes_ask,
                   up_prob, kalshi_env) VALUES ('BTC',?,?,?,?,?,?,'production')""",
                (ticker, stamp(sec), 5 - sec / 60, bid, ask, (bid + ask) / 2))
        pid = db.insert_crypto15m_position(conn, {
            "asset": "BTC", "series": "KXBTC15M", "ticker": ticker, "side": "up", "direction": "yes",
            "target_contracts": 10, "filled_contracts": 10, "entry_limit_cents": 86, "avg_entry_cents": 86,
            "cost_usd": 8.6, "client_order_id": "c0", "status": "settled", "exit_reason": "settlement",
            "kalshi_env": "production", "strategy": "favorite", "sent_ms": int(t0.timestamp() * 1000),
            "mgmt_config": json.dumps({"crypto15m_exit_threshold": 0.4})})
        conn.execute("UPDATE crypto15m_positions SET resolved=1, pnl_usd=1.3, created_at=? WHERE id=?",
                     (stamp(0), pid))
    base = t0.timestamp() * 1000
    rows = [[base + ms, 840, 860, 50, 50, None] for ms in range(0, 300_000, 20_000)]
    for tape, detailed in ((price_tape.Tape(list(rows), []), 0), (price_tape.Tape([], [], list(rows)), 1)):
        s = rc.run(merge_with_defaults({}), since_days=10, tape_of=lambda _t: tape, delay=0.0)["live"]
        assert (s["checked"], s["detailed"]) == (1, detailed)


def test_a_loss_inside_the_error_says_it_lost():
    # A first-time user read "Too close to call" over 5570 trades and -$135 as "maybe fine".
    v = replay.verdict(_res(-3.4, -1.8, kind="history"))
    assert (v["id"], v["tone"]) == ("within-data-error", "warn")
    assert v["title"] == "Lost money in this test, but too close to call"
    assert "cannot tell a profit from a loss" in v["reason"]
