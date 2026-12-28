"""Audit 3: downloaded history that follows the market's own trades.

What was wrong, measured before any of this (replay.HISTORY_CHECK): a test on
downloaded history had one bid and ask a minute. It decided at minute ends
only, walked a made-up 13-point path through each minute, sold a stop at a
price and a second nobody traded at, and never saw the final minute. Against
the full record of 114 markets it was up to 7.8 cents per contract off and a
stop-loss trade 4.6 cents off on average.

Kalshi's list of a market's trades says when the price was where. Each test
here pins one thing the replay now does with that list, or one place where it
must NOT pretend to know more than a minute's candle: no list, a quiet minute,
the part of a market before a cut list starts, the coin's price in between.

The tests from "what a review found" on pin what an independent review of the
first version showed to be wrong: a bot that saw each trade in the millisecond
it happened, error figures taken from one sample of markets, and a cut list
counted as a whole one.
"""
import json
import math
import time
import zlib
from pathlib import Path

import pytest

import db
import market_history as mh
import mcp_workbench
import price_tape as pt
import replay
import script_backtest as sb
from config import DEFAULT_CONFIG, merge_with_defaults

# An hour ago, on a quarter-hour: settled, and inside every keep limit.
CLOSE = float(int(time.time()) // 900 * 900 - 3600)
OPEN = CLOSE - 900
ETH, SOL, XRP = "KXETH15M-X-00", "KXSOL15M-X-00", "KXXRP15M-X-00"


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "k.db")
    monkeypatch.setattr(pt, "_markets", {})
    monkeypatch.setattr(pt, "_enabled", True)
    monkeypatch.setattr(pt, "_last_prune", time.monotonic())


def minute(k, bid, low=None, coin=101.0):
    """Minute `k` (1 to 15) of a market as the download keeps it: the bid's
    open, high, low, close and the ask's a cent above, in tenths of a cent.
    `bid`: one price, or (open, close)."""
    first, last = (round(x * 1000) for x in (bid if isinstance(bid, tuple) else (bid, bid)))
    lo = min(first, last) if low is None else round(low * 1000)
    hi = max(first, last)
    return [int(OPEN) + 60 * k, first, hi, lo, last, first + 10, hi + 10, lo + 10, last + 10, coin, {}]


def save(ticker, minutes, trades=None, up_won=1, since=0.0):
    """One finished market in the history file and, with `trades` (seconds
    after the open, YES price, the taker bought), Kalshi's list of its trades,
    whole from `since` seconds after the open."""
    mh._save([(ticker, ticker[2:5], int(CLOSE), up_won, 100.0, zlib.compress(json.dumps(minutes).encode()))])
    if trades is not None:
        pt.save_prints(ticker, [[round((OPEN + s) * 1000), round(p * 1000), 1 if bought else 0, 1.0]
                                for s, p, bought in trades],
                       True, int((OPEN + since) * 1000), cut=since > 0)


def loaded(ticker, step=4.0):
    """(rows, tape) of one market as the history replay reads it."""
    part = [m for m in mh.markets(2) if m["ticker"] == ticker]
    rows, tapes, _n, _cut = replay.with_trades(*mh.load(part, prints=True), {ticker: CLOSE}, step)
    return rows[ticker], tapes[ticker]


def cfg(coin, **over):
    return {**DEFAULT_CONFIG, "crypto15m_assets": [coin], "crypto15m_entry_threshold": .8,
            "crypto15m_entry_max": .95, "crypto15m_exit_threshold": .4, "crypto15m_entry_style": "taker",
            "crypto15m_direction_mode": "favorite", "crypto15m_model_midwindow": False,
            "crypto15m_order_size": 1, **over}


def run(coin, **over):
    return replay.replay(cfg(coin, **over), source="history")


DROP = [minute(k, .85) for k in range(1, 8)] + [minute(8, (.85, .35))] + [minute(k, .35) for k in range(9, 16)]
# In minute 8 the bid really fell: a seller hit 39c at 7:41.250.
DROP_TRADES = [(427.3, .85, False), (461.25, .39, False), (470.0, .35, False)]
FLICKER = [minute(k, .85) for k in range(1, 8)] + [minute(8, .85, low=.30)] + [minute(k, .85) for k in range(9, 16)]
JUMP = [minute(k, .60) for k in range(1, 11)] + [minute(11, .60)] + [minute(k, .60) for k in range(12, 16)]


# ───────── the tape: where the price is known ───────────────────────────────

def test_a_trade_sets_the_price_at_its_own_millisecond():
    """Before: the price inside a minute was a walk from the open to the low
    to the high to the close, in twelve even steps. 41 seconds into a minute
    whose bid fell from 85c to 35c it read some point of that walk; the market
    was still at 85c, and at 39c only from the trade at 7:41.250 on."""
    save(ETH, DROP, DROP_TRADES, up_won=0)
    _rows, tape = loaded(ETH)
    assert isinstance(tape, replay.TradedPath) and tape.source == "history" and not tape.has_sizes
    at = OPEN + 461.25
    assert tape.quote_at(at - 0.001) == (.85, .86)          # the seller at 7:07.3 hit 85c
    assert tape.quote_at(at) == (.39, .40)
    assert tape.quote_at(OPEN + 470.0)[0] == .35
    assert tape.quote_at(OPEN + 480.0) == (.35, .36)        # the minute's published close
    # The trades themselves are on the tape too, for an order that rests.
    assert [round(t[1], 2) for t in tape.trades(OPEN, CLOSE)] == [.85, .39, .35]
    assert replay.tape_kind(tape) == "traded"


def test_the_side_nobody_traded_on_follows_at_the_last_published_distance():
    """Before this was chosen the untraded side stayed where it was until a
    trade crossed it: after a seller hit 39c the ask still read 86c. Against
    the real order book that way was up to 52c off (0.7c on average); following
    at the distance bid and ask had at the last minute's close, up to 9c (0.4c)."""
    wide = [minute(k, .85) for k in range(1, 8)] + [minute(8, (.85, .35))] + [minute(k, .35) for k in range(9, 16)]
    for m in wide[:7]:
        m[5:9] = [880] * 4                                   # ask 88c: three cents over the bid
    save(ETH, wide, DROP_TRADES, up_won=0)
    _rows, tape = loaded(ETH)
    assert tape.quote_at(OPEN + 427.3) == (.85, .88)         # a seller says nothing about a nearer ask
    assert tape.quote_at(OPEN + 461.25) == (.39, .42)        # three cents, as last published
    # A buyer above the bid pulls the bid up the same way.
    save(SOL, JUMP, [(620.5, .86, True)])
    assert loaded(SOL)[1].quote_at(OPEN + 620.5) == (.85, .86)


def test_a_quiet_stretch_keeps_the_price_it_had_and_is_not_a_tape_that_fell_behind():
    """Before a fix in this round the price written through a quiet stretch was
    the NEXT trade's: 30 seconds before a seller hit 39c the tape already said
    39c. And with nothing written at all, a price 12 seconds old counted as a
    tape that is behind (replay._behind) and the order went unchecked."""
    save(ETH, DROP, DROP_TRADES, up_won=0)
    _rows, tape = loaded(ETH)
    for s in (430.0, 445.0, 460.0):
        assert tape.quote_at(OPEN + s) == (.85, .86)
        assert tape.quote_source_at(OPEN + s, 12.0) is not None     # no older than 12 s
    assert not tape.known_at(OPEN + 445.0)                   # but nobody traded for 17 seconds
    assert tape.known_at(OPEN + 436.0) and tape.known_at(OPEN + 463.0)


def test_without_a_list_and_in_a_minute_nobody_traded_in_the_minute_path_stands():
    """A market whose trades were not downloaded is tested as before, and says
    so. So is a minute with no trade in it: nothing says when its low was."""
    save(ETH, FLICKER)
    rows, tape = loaded(ETH)
    assert not isinstance(tape, replay.TradedPath) and replay.tape_kind(tape) == "history"
    assert len(rows) == 15 and not any(r.get("between") for r in rows)
    low = min(tape.quote_at(OPEN + 420 + s)[0] for s in range(1, 61))
    assert low == .30                                        # the walk reaches the candle's low
    # With a list that has trades in minute 3 only, minute 8 is still the walk.
    save(ETH, FLICKER, [(130.0, .85, False)])
    _rows, tape = loaded(ETH)
    assert isinstance(tape, replay.TradedPath)
    assert min(tape.quote_at(OPEN + 420 + s)[0] for s in range(1, 61)) == .30
    # A list with nothing in it tells no time at all.
    save(SOL, FLICKER, [])
    assert not isinstance(loaded(SOL)[1], replay.TradedPath)


def test_a_low_nobody_traded_at_is_not_a_price_the_bot_sold_at():
    """Before: a best bid that fell to 30c for a moment inside a minute (it is
    in the candle's low) set off the 40c stop, and the position was sold near
    the low, though every trade in that minute was at 85c and 86c. Stop-loss
    trades were the worst part of a history test: 4.8c off on average."""
    save(SOL, FLICKER)
    alone = run("SOL")
    assert alone["n"] == 1 and alone["trades"][0]["exitReason"] == "stop_loss"
    save(SOL, FLICKER, [(430.0, .85, False), (455.0, .86, True)])
    r = run("SOL")
    assert r["n"] == 1 and r["trades"][0]["exitReason"] == "settlement" and r["trades"][0]["won"]
    assert r["fills"]["stopLoss"] == 0 and r["fills"]["traded"] == 1


def test_before_a_cut_list_starts_the_market_is_tested_on_its_minutes():
    """A list cut at the page cap is whole only from its first trade on. Before
    that point nothing is known but the candles, so an order sent there is a
    'history' order, not a 'traded' one."""
    save(ETH, DROP, DROP_TRADES, up_won=0, since=450.0)
    rows, tape = loaded(ETH)
    assert isinstance(tape, replay.TradedPath) and tape.trades_from == OPEN + 450.0
    assert replay.tape_kind(tape, OPEN + 449.0) == "history"
    assert replay.tape_kind(tape, OPEN + 450.0) == "traded"
    assert not tape.known_at(OPEN + 430.0)                   # the trade at 7:07.3 is before the list
    assert not [r for r in rows if r.get("between") and r["observed_ms"] < (OPEN + 450) * 1000]
    assert tape.quote_at(OPEN + 461.25) == (.39, .40)


# ───────── the rows: when the bot looks ─────────────────────────────────────

def test_the_bot_looks_between_minute_ends_only_where_a_price_was_seen():
    """Before: one row a minute, so a bot that looks every 4 seconds was asked
    15 times in a market. Now it is asked at its own pace, but only within
    KNOWN_SEC of a trade or a minute's close: 17 seconds after the last trade
    the tape's price is a guess, and a guess is not shown as a look."""
    save(ETH, DROP, DROP_TRADES, up_won=0)
    rows, tape = loaded(ETH, step=4.0)
    between = [r for r in rows if r.get("between")]
    assert len(rows) - len(between) == 15
    secs = [round(r["observed_ms"] / 1000 - OPEN, 1) for r in between]
    # After each minute's close (two looks), and around the three trades of minute 8.
    assert [s for s in secs if 420 < s < 480] == [424.0, 428.0, 432.0, 436.0, 464.0, 468.0, 472.0, 476.0]
    assert all(tape.known_at(OPEN + s) for s in secs)
    # The last look in between is a whole step before the minute's end: a clock
    # at that pace (LookClock) must never pass the full row over.
    assert max(s % 60 for s in secs) <= 56.0
    at = next(r for r in between if round(r["observed_ms"] / 1000 - OPEN) == 464)
    assert (at["yes_bid"], at["yes_ask"], at["no_ask"]) == (.39, .40, .61)
    assert at["mins_left"] == pytest.approx((900 - 464) / 60, abs=1e-3)
    assert at["ticker"] == ETH and at["asset"] == "ETH" and at["up_won"] == 0


def test_between_two_minute_ends_nothing_about_the_coin_is_known():
    """Coinbase's price is one a minute here. A row in between must not carry
    the last minute's coin price, move or model as if they were current: a
    value nobody could produce is None. BETWEEN_UNKNOWN is the list of them a
    rule or a script reads, and it must cover what tick_to_asset passes on."""
    save(ETH, DROP, DROP_TRADES, up_won=0)
    rows, _tape = loaded(ETH)
    full = next(r for r in rows if not r.get("between") and r["mins_left"] <= 8)
    row = next(r for r in rows if r.get("between") and r["mins_left"] <= 8)
    assert full["spot"] == 101.0 and row["spot"] is None
    c = replay._replay_cfg(merge_with_defaults(cfg("ETH")))
    asset = replay.tick_to_asset(row, c, "x")
    assert asset["upAsk"] is not None and asset["minsLeft"] is not None and asset["strikeUsd"] == 100.0
    known = replay.tick_to_asset({**full, **{k: 1.0 for k, v in full.items() if v is None}}, c, "x")
    # Every field that comes from the coin and only from it is in the list...
    coin_fields = {k for k in known if k in replay.BETWEEN_UNKNOWN}
    assert {"spotUsd", "deltaPct", "deltaSignedPct", "sigma1m", "modelProb", "edgeNetCents",
            "rsi", "macd", "change5mPct", "velocity1mPct"} <= coin_fields
    # ...and every one of them is None in between.
    assert [k for k in coin_fields if asset.get(k) is not None] == []


def test_the_bot_buys_between_two_minute_ends_as_live():
    """Before: a favourite that was over the entry price inside a minute and
    back under it at the minute's end was never bought, and one that stayed was
    bought up to a minute late. The built-in strategies traded or skipped 420
    of 462 markets like the full record; with the looks in between, 460."""
    save(XRP, JUMP)
    assert run("XRP")["n"] == 0                              # 60c at every minute's end
    save(XRP, JUMP, [(620.5, .86, True), (640.0, .86, True)])
    r = run("XRP")
    assert r["n"] == 1 and r["fills"]["traded"] == 1
    t = r["trades"][0]
    assert t["costCents"] == 86.0 and 4.0 < t["minsLeft"] < 5.0 and t["minsLeft"] != round(t["minsLeft"])


def test_a_gate_on_the_coins_move_is_not_waved_through_between_minute_ends():
    """With a minimum move from the strike set, a look in between cannot
    measure the move (no coin price). Letting such a look through would buy on
    every look what the same settings refuse at the minute's end."""
    save(XRP, JUMP, [(620.5, .86, True), (640.0, .86, True)])
    assert run("XRP")["n"] == 1
    assert run("XRP", crypto15m_min_delta_pct=0.01)["n"] == 0


# ───────── stops, at the trade ──────────────────────────────────────────────

def test_a_stop_is_sold_at_the_price_somebody_really_traded_at():
    """Before: the 40c stop of a position bought at 86c was sold at a point of
    the made-up walk. With the market's trades it is sold when the bid really
    was under 40c, at that bid: 39c, from the seller at 7:41.250."""
    save(ETH, DROP, up_won=0)
    walk = run("ETH")
    assert walk["dataKind"] == "history" and walk["trades"][0]["exitReason"] == "stop_loss"
    save(ETH, DROP, DROP_TRADES, up_won=0)
    r = run("ETH")
    t = r["trades"][0]
    assert (r["n"], t["exitReason"], t["costCents"]) == (1, "stop_loss", 86.0)
    # 39c back for 86c paid, less the two fees (under 3c together).
    assert -0.47 - 0.03 < t["pnlUsd"] <= -0.47
    assert abs(t["pnlUsd"] - walk["trades"][0]["pnlUsd"]) > 0.02
    assert r["fills"] == {**r["fills"], "orders": 1, "stopLoss": 1, "traded": 1, "noTape": 0}


# ───────── what a result says it was tested on ──────────────────────────────

def test_a_result_says_which_markets_were_tested_which_way():
    """Before: every result on downloaded history was 'history', whatever was
    behind it. Now the markets and the orders are counted by kind, and the
    caveats are those of the data that was really used."""
    save(ETH, DROP, up_won=0)
    save(SOL, FLICKER)
    none = run("ETH")
    assert none["dataKind"] == "history" and none["historyMarkets"] == {
        "withTrades": 0, "partTrades": 0, "minutesOnly": 1}
    assert none["verdict"]["data"]["kind"] == "history" and none["fills"]["traded"] == 0
    assert none["caveats"][1].startswith("This is downloaded history: one price a minute.")
    assert any(c.startswith("The trades of these markets were not downloaded.") for c in none["caveats"])

    save(ETH, DROP, DROP_TRADES, up_won=0)
    every = run("ETH")
    assert every["dataKind"] == "history-trades" and every["historyMarkets"] == {
        "withTrades": 1, "partTrades": 0, "minutesOnly": 0}
    assert every["caveats"][1].startswith("This is downloaded history with Kalshi's list of every trade")
    assert not any("one price a minute. The bot" in c or "were not downloaded" in c for c in every["caveats"])
    v = every["verdict"]
    assert v["data"]["kind"] == "history-trades" and v["data"]["tradeOrders"] == 1
    assert v["data"]["historyMarkets"] == every["historyMarkets"] and v["data"]["bareOrders"] == 0

    some = replay.replay({**cfg("ETH"), "crypto15m_assets": ["ETH", "SOL"]}, source="history")
    assert some["n"] == 2 and some["fills"]["traded"] == 1
    assert some["dataKind"] == "history-mixed" and some["historyMarkets"] == {
        "withTrades": 1, "partTrades": 0, "minutesOnly": 1}
    assert some["caveats"][1].startswith("1 of 2 downloaded markets have Kalshi's list of their trades")
    assert sum(c.startswith("This is downloaded history") for c in some["caveats"]) == 2


def test_a_market_on_minutes_that_got_no_order_still_makes_the_result_a_mix():
    """Counting orders alone, two orders in the two markets with trades, with
    a third market on one price a minute that got none, came out as a result
    'with trades'. That third market is where the test may have missed a
    trade: the kind goes by markets too, and so does the error."""
    assert replay.data_kind({"orders": 2, "traded": 2}, "history", traded=(2, 3)) == "history-mixed"
    assert replay.data_kind({"orders": 2, "traded": 2}, "history", traded=(3, 3)) == "history-trades"
    assert replay.data_kind({"orders": 0}, "history", traded=(3, 3)) == "history-trades"
    assert replay.data_kind({"orders": 0}, "history", traded=(0, 3)) == "history"
    assert replay.data_kind({"orders": 0}, "history") == "history"
    # An order sent before a cut list starts was tested on its minutes.
    assert replay.data_kind({"orders": 2, "traded": 1}, "history", traded=(3, 3)) == "history-mixed"
    assert replay.data_kind({"orders": 3, "late": 0}, "recorded") == "recorded"


def _res(lo, hi, kind, traded=0, markets=None, n=400, events=120):
    return {"n": n, "evLowCents": lo, "evHighCents": hi, "events": events, "eventsWon": events // 2,
            "windowsScanned": 280, "dataKind": kind, "source": "history",
            "historyMarkets": markets and {"withTrades": markets[0], "minutesOnly": markets[1],
                                           "partTrades": markets[2] if len(markets) > 2 else 0},
            "fills": {"orders": n, "unfilled": 0, "late": 0, "noSize": 0, "traded": traded, "allFilledCents": None}}


def test_the_verdicts_error_is_the_one_measured_for_the_data_used():
    """Before: 3.2c for every result on downloaded history. With the markets'
    trades the same strategies were measured far nearer the full record, and on
    one price a minute further from it than 3.2c: each kind has the figure that
    was measured for it, and never one by assumption."""
    c, t = replay.HISTORY_CHECK, replay.HISTORY_CHECK["trades"]
    assert replay.HISTORY_ERROR_CENTS == max(-c["lowCents"], c["highCents"])
    assert replay.HISTORY_TRADES_ERROR_CENTS == max(-t["lowCents"], t["highCents"])
    assert 0 < replay.HISTORY_TRADES_ERROR_CENTS < replay.HISTORY_ERROR_CENTS
    lo = replay.HISTORY_TRADES_ERROR_CENTS + 0.1             # outside one error, inside the other

    v = replay.verdict(_res(lo, lo + 3, "history-trades", traded=400, markets=(280, 0)))
    assert v["id"] == "profitable" and v["dataErrorCents"] == replay.HISTORY_TRADES_ERROR_CENTS
    assert v["dataErrorBothWays"] and v["data"]["measured"] == {
        "markets": c["markets"], "lowCents": t["lowCents"], "highCents": t["highCents"]}
    assert "with Kalshi's list of every trade" in v["data"]["text"]
    inside = replay.verdict(_res(0.1, 3.0, "history-trades", traded=400, markets=(280, 0)))
    assert inside["id"] == "within-data-error" and "the markets' own trades" in inside["reason"]

    v = replay.verdict(_res(lo, lo + 3, "history"))
    assert v["id"] == "within-data-error" and v["dataErrorCents"] == replay.HISTORY_ERROR_CENTS
    assert v["data"]["measured"]["lowCents"] == c["lowCents"] and v["data"]["tradeOrders"] == 0

    # A mix: the two errors by the share on trades, counted the way that says less.
    half = round((replay.HISTORY_TRADES_ERROR_CENTS + replay.HISTORY_ERROR_CENTS) / 2, 1)
    v = replay.verdict(_res(lo, lo + 3, "history-mixed", traded=200, markets=(140, 140)))
    assert v["dataErrorCents"] == half and v["id"] == "within-data-error" and "no list of their trades" in v["reason"]
    assert "140 of 280 markets with Kalshi's list of every trade" in v["data"]["text"]
    assert replay.verdict(_res(lo, lo + 3, "history-mixed", traded=400, markets=(140, 140)))["dataErrorCents"] == half
    assert replay.verdict(_res(lo, lo + 3, "history-mixed", traded=200, markets=(280, 0)))["dataErrorCents"] == half
    # The app's own recordings carry none of this.
    own = replay.verdict({**_res(lo, lo + 3, "recorded"), "source": "recorded"})
    assert own["dataErrorCents"] is None and own["data"]["historyMarkets"] is None


def test_the_sentences_about_history_state_what_was_measured_for_each_kind():
    c, t, q = replay.HISTORY_CHECK, replay.HISTORY_CHECK["trades"], replay.HISTORY_CHECK["quotes"]
    data, measured = replay.history_caveats()
    assert replay.history_caveats(traded=(0, 0)) == [data, measured]
    assert f"the same way {c['sameFill'][0]} times in {c['sameFill'][1]}" in measured
    hint = replay.history_caveats(traded=(0, 5))
    assert hint[:2] == [data, measured] and "Trades of downloaded markets" in hint[2] and len(hint) == 3
    with_trades = replay.history_caveats(traded=(5, 5))
    assert len(with_trades) == 2 and "final minute included" in with_trades[0]
    assert "only known at the end of a minute here" in with_trades[0]
    assert f"the same way {t['sameFill'][0]} times in {t['sameFill'][1]}" in with_trades[1]
    assert f"{t['stopOffCents']:.1f}¢ off on average and {t['stopWorstCents']:.1f}¢ at worst" in with_trades[1]
    assert f"read every 10 seconds on {q['markets']} markets" in with_trades[1]
    assert "The side nobody traded on is an estimate" in with_trades[1]
    mixed = replay.history_caveats(script=True, traded=(2, 5))
    assert mixed[0].startswith("2 of 5 downloaded markets have Kalshi's list of their trades; the other 3")
    assert "The script is asked at its own pace" in mixed[1] and "The script here is only asked" in mixed[3]
    assert not any("—" in s for s in hint + with_trades + mixed)
    # Trades were measured better than minutes on every count, or the words above are wrong.
    assert t["sameFill"][0] > c["sameFill"][0] and t["stopOffCents"] < c["stopOffCents"]
    assert q["trades"]["offCents"] < q["minutes"]["offCents"] and q["trades"]["within1"] > q["minutes"]["within1"]


def test_the_screen_and_the_agents_know_the_new_kinds():
    """A kind the verdict can give and the screen has no sentence for falls
    through to the words for the app's own recordings."""
    root = Path(__file__).resolve().parents[2]
    tsx = (root / "src" / "components" / "BacktestVerdict.tsx").read_text(encoding="utf-8")
    types = (root / "shared" / "types.ts").read_text(encoding="utf-8")
    for kind in ("history-trades", "history-mixed"):
        assert f"d.kind === '{kind}'" in tsx and f"'{kind}'" in types
    assert "historyMarkets" in types and "tradeOrders" in types
    text = mcp_workbench._HOW_TO_READ
    assert "history-trades" in text and "history-mixed" in text and "fills.traded" in text
    assert f"about {replay.HISTORY_TRADES_ERROR_CENTS:.1f} where the markets' own trades were downloaded" in text


# ───────── scripts ──────────────────────────────────────────────────────────

LAST_MINUTE = '''# krypt-script v1
# name: last minute
def decide(ctx):
    ml = ctx["minsLeft"]
    if ml is None or ml >= 1.0 or ctx["upAsk"] is None:
        return None
    if ctx["upAsk"] >= 0.80:
        return {"side": "up", "price": "ask", "reason": "last minute"}
'''

READS_THE_COIN = '''# krypt-script v1
# name: reads the coin
def decide(ctx):
    if ctx["spotUsd"] > 0 and ctx["upAsk"] is not None and ctx["upAsk"] >= 0.80:
        return {"side": "up", "price": "ask", "reason": "x"}
'''

LATE = [minute(k, .60) for k in range(1, 15)] + [minute(15, (.60, .90))]


def script(code, coin="XRP"):
    return sb.run(merge_with_defaults({**cfg(coin), "script_max_open": 9}), code, source="history")


def test_a_script_sees_the_final_minute():
    """Before: a script's last look at a downloaded market was a full minute
    before it closed, so a rule for the last minute never fired and its '0
    trades' said nothing."""
    save(XRP, LATE)
    r = script(LAST_MINUTE)
    assert r["n"] == 0 and any(c.startswith("The final minute is not in this data") for c in r["caveats"])
    save(XRP, LATE, [(860.5, .86, True), (875.0, .90, False)])
    r = script(LAST_MINUTE)
    assert r["n"] == 1 and r["trades"][0]["minsLeft"] < 1.0 and r["trades"][0]["costCents"] == 86.0
    assert (r["dataKind"], r["historyMarkets"]) == (
        "history-trades", {"withTrades": 1, "partTrades": 0, "minutesOnly": 0})
    assert r["fills"]["traded"] == 1 and not r.get("scriptError")
    assert not any(c.startswith("The final minute is not in this data") for c in r["caveats"])
    assert any("The script is asked at its own pace" in c for c in r["caveats"])


def test_a_script_that_cannot_take_an_empty_coin_price_is_asked_at_minute_ends():
    """The looks between two minute ends have no coin price. A script that
    compares it without checking for None raised there, and the whole test
    ended at the first such look with '0 trades'. That error is the data's
    doing: from there the script is asked at minute ends, where the value is
    known, and the result says so."""
    busy = [minute(k, .60) for k in range(1, 6)] + [minute(6, (.60, .85))] + [minute(k, .85) for k in range(7, 16)]
    save(XRP, busy, [(60.0 * k + 5.5, .60 if k < 6 else .85, False) for k in range(1, 15)])
    r = script(READS_THE_COIN)
    assert not r.get("scriptError") and r["n"] == 1
    assert r["trades"][0]["minsLeft"] == round(r["trades"][0]["minsLeft"])      # bought at a minute's end
    said = [c for c in r["caveats"] if c.startswith("The script failed between two minute ends")]
    assert len(said) == 1 and "spotUsd is only known at the end of a minute" in said[0]
    assert "check them for None first" in said[0]
    # An error at a minute's end is the script's own and still ends the test.
    bad = READS_THE_COIN.replace('ctx["spotUsd"] > 0', 'ctx["nothing"] > 0')
    assert "KeyError" in (script(bad).get("scriptError") or "")


# ───────── what a review found ──────────────────────────────────────────────

# Minute 8 again, with trades close enough together that a look is made right
# after the fall: 85c at 7:40.0, 39c from 7:43.5, 35c in the last half second.
LAGGED = [(427.3, .85, False), (460.0, .85, False), (463.5, .39, False), (475.0, .39, False), (479.6, .35, False)]


def _look(rows, sec, between=True):
    return next(r for r in rows if bool(r.get("between")) == between
                and round(r["observed_ms"] / 1000 - OPEN, 1) == sec)


def test_the_bot_is_shown_each_price_a_second_after_it_happened():
    """Before: a look at 7:44.0 was shown the 39c of a trade half a second
    earlier, and a stop was judged on the price of the same millisecond. The
    real bot reads a ticker Kalshi sends once a second. The first accuracy
    figure (0.7c) could not see this, because the record it was checked
    against was just as fast: with the record one second late, results moved
    by up to 4.6c per contract on the same 66 markets."""
    assert replay.SEEN_LAG_SEC == 1.0
    save(ETH, DROP, LAGGED, up_won=0)
    rows, tape = loaded(ETH, step=4.0)
    at = OPEN + 464.0
    assert tape.quote_at(at) == (.39, .40)                   # what an order meets: the market as it was
    assert tape.decision_quote_at(at) == (.85, .86)          # what a stop is judged on: the price of 7:43
    assert tape.shown_at(at) == (.85, .86)
    assert replay._Replay._read(tape, at)["yes_bid"] == .85
    look = _look(rows, 464.0)
    assert (look["yes_bid"], look["yes_ask"], look["no_ask"]) == (.85, .86, .15)
    assert (_look(rows, 468.0)["yes_bid"], _look(rows, 468.0)["yes_ask"]) == (.39, .40)
    # The minute's own row as well: its candle closes at 35c, the price of the
    # very moment the bot looks. Its coin values are the minute's own.
    end = _look(rows, 480.0, between=False)
    assert (end["yes_bid"], end["yes_ask"], end["no_ask"], end["spot"]) == (.39, .40, .61, 101.0)
    assert tape.quote_at(OPEN + 480.0) == (.35, .36)
    # Where no price was seen shortly before, the candle's close is all there is.
    quiet = _look(rows, 420.0, between=False)
    assert tape.shown_at(OPEN + 420.0) is None and (quiet["yes_bid"], quiet["yes_ask"]) == (.85, .86)
    # Before a cut list starts the minute path is read as it is, like a market without trades.
    save(SOL, DROP, LAGGED, up_won=0, since=450.0)
    cut = loaded(SOL)[1]
    assert cut.decision_quote_at(OPEN + 440.0) == cut.quote_at(OPEN + 440.0)
    assert cut.decision_quote_at(OPEN + 464.0) == (.85, .86)


def test_a_look_in_a_minute_nobody_traded_in_reads_the_last_price_seen():
    """Before: in the first seconds of a minute without trades the look read
    the tape's row for that moment, which there is a point of the made-up walk
    toward the minute's low. Nobody saw that price."""
    save(ETH, FLICKER, [(130.0, .85, False)])               # trades in minute 3 only
    rows, tape = loaded(ETH, step=5.0)
    assert tape.quote_at(OPEN + 429.5)[0] < .85              # the walk is on its way to the 30c low
    assert tape.shown_at(OPEN + 430.0) == (.85, .86)         # the close of minute 7, as published
    look = _look(rows, 430.0)
    assert (look["yes_bid"], look["yes_ask"]) == (.85, .86)
    assert not [r for r in rows if r.get("between") and 432 < r["observed_ms"] / 1000 - OPEN < 480]


def test_a_list_that_starts_part_way_in_is_not_counted_as_every_trade():
    """Before: a market whose list the downloader cut at its page cap counted
    as 'with Kalshi's list of every trade'. 48 such markets read '48 of 48'
    while 45 of 46 orders had run on minute prices, and a run whose orders all
    came after the cut was 'history-trades' with the small error."""
    save(XRP, JUMP, [(620.5, .86, True), (640.0, .86, True)], since=600.0)
    r = run("XRP")
    assert r["n"] == 1 and r["fills"]["traded"] == 1         # the one order was placed on trades
    assert r["historyMarkets"] == {"withTrades": 0, "partTrades": 1, "minutesOnly": 0}
    assert r["dataKind"] == "history-mixed"
    text = r["verdict"]["data"]["text"]
    assert "0 of 1 markets with Kalshi's list of every trade, 1 with their trades only from part-way in" in text
    assert "the others" not in text and "1 of 1 orders were placed where the market's trades are known" in text
    assert any(c.startswith("0 of 1 downloaded markets have Kalshi's list of their trades; 1 more has it only "
                            "from part-way in") for c in r["caveats"])
    # The error is the one of minute prices: no market here is known from its open.
    v = replay.verdict(_res(4.0, 7.0, "history-mixed", traded=400, markets=(0, 0, 280)))
    assert v["dataErrorCents"] == replay.HISTORY_ERROR_CENTS and v["id"] == "within-data-error"
    assert "only from part-way in" in v["reason"]
    half = replay.verdict(_res(4.0, 7.0, "history-mixed", traded=400, markets=(140, 0, 140)))
    assert half["dataErrorCents"] == round((replay.HISTORY_TRADES_ERROR_CENTS + replay.HISTORY_ERROR_CENTS) / 2, 1)
    assert replay.data_kind({"orders": 2, "traded": 2}, "history", traded=(0, 3, 3)) == "history-mixed"
    assert replay.data_kind({"orders": 2, "traded": 2}, "history", traded=(2, 3, 1)) == "history-mixed"
    assert replay.data_kind({"orders": 0}, "history", traded=(0, 3, 3)) == "history-mixed"
    assert replay.history_markets([2, 5, 1]) == {"withTrades": 2, "partTrades": 1, "minutesOnly": 2}
    mixed = replay.history_caveats(traded=(2, 5, 1))
    assert mixed[0].startswith("2 of 5 downloaded markets have Kalshi's list of their trades; 1 more has it only "
                               "from part-way in") and "the other 2 have one price a minute" in mixed[0]
    # The screen has words for it, and agents are told the count's name.
    root = Path(__file__).resolve().parents[2]
    tsx = (root / "src" / "components" / "BacktestVerdict.tsx").read_text(encoding="utf-8")
    assert "partTrades" in tsx and "with their trades only from part-way in" in tsx
    assert "partTrades" in mcp_workbench._HOW_TO_READ


def test_the_error_of_downloaded_history_is_the_widest_gap_of_all_markets_checked():
    """Before: 3.5c for one price a minute, the worst of 13 strategies on one
    set of 66 markets, used as if no result could be further off. On 48 other
    markets the same test was 6.5c off. And 0.7c with trades, measured against
    a record that saw each trade as fast as the test did. The figures are now
    the widest gap seen on either set or both, against records 0 to 1 second
    behind, and the words say that it is a gap that was seen, not a limit."""
    c, t = replay.HISTORY_CHECK, replay.HISTORY_CHECK["trades"]
    assert (c["markets"], c["quarterHours"], c["strategies"]) == (114, 97, 18)
    assert (replay.HISTORY_ERROR_CENTS, replay.HISTORY_TRADES_ERROR_CENTS) == (7.8, 3.8)
    for m in (c, t):                                         # one set alone is never narrower than all together
        assert m["lowCents"] <= m["pooled"]["lowCents"] < 0 < m["pooled"]["highCents"] <= m["highCents"]
    same = t["sameLag"]
    assert t["lowCents"] < same["lowCents"] < 0 < same["highCents"] < t["highCents"]
    assert same["sameFill"][0] > t["sameFill"][0] > c["sameFill"][0]
    # What used to be a profit on this data is inside its error.
    v = replay.verdict(_res(3.6, 6.0, "history"))
    assert v["id"] == "within-data-error" and "up to about 7.8¢ per contract off" in v["reason"]
    assert replay.verdict(_res(7.9, 9.5, "history"))["id"] == "profitable"
    v = replay.verdict(_res(0.8, 3.0, "history-trades", traded=400, markets=(280, 0)))
    assert v["id"] == "within-data-error" and v["dataErrorCents"] == 3.8
    assert replay.verdict(_res(3.9, 6.0, "history-trades", traded=400, markets=(280, 0)))["id"] == "profitable"
    _data, measured = replay.history_caveats()
    assert "between 6.5¢ per contract below and 7.8¢ above what the full record gives" in measured
    assert "the widest gap any of the strategies showed" in measured and "not a limit" in measured
    assert "on all of them together it was 3.4¢ below to 5.4¢ above" in measured
    trades = replay.history_caveats(traded=(5, 5))
    assert "is shown each price 1 second after it happened" in trades[0]
    assert "on all of them together it was 2.2¢ below to 2.3¢ above" in trades[1]
    assert ("against a record exactly as far behind as this test, results were between 1.4¢ below and "
            "0.6¢ above") in trades[1]
    # The record estimates the untraded side the way the test does, and says so.
    assert "made the same way in the full record, so only those order book readings check it" in trades[1]
    q = replay.HISTORY_CHECK["quotes"]
    assert (q["markets"], q["readings"], q["trades"]["worstCents"]) == (18, 1620, 9.0)


OR_ZERO = '''# krypt-script v1
# name: or zero
def decide(ctx):
    move = ctx["deltaPct"] or 0
    if move < 0.5 and ctx["upAsk"] is not None and ctx["upAsk"] >= 0.80:
        return {"side": "up", "price": "ask", "reason": "x"}
'''


def test_an_order_decided_on_an_empty_coin_value_is_said():
    """Before: only a script that FAILED on an empty value was moved to minute
    ends. One that turns it into a number, ctx["deltaPct"] or 0, did not fail:
    it was asked between two minute ends, read the coin's move as 0 and
    bought, while the result said such a rule is 'decided once a minute, or
    not at all'."""
    save(XRP, JUMP, [(620.5, .86, True), (640.0, .86, True)])
    r = script(OR_ZERO)
    assert r["n"] == 1 and r["trades"][0]["minsLeft"] != round(r["trades"][0]["minsLeft"])
    said = [c for c in r["caveats"] if "on a look between two minute ends in which the script read" in c]
    assert len(said) == 1 and said[0].startswith("1 order(s) were asked for") and "deltaPct" in said[0]
    assert 'ctx["deltaPct"] or 0' in said[0] and "Check for None" in said[0]
    # A script that checks for None is decided at minute ends, and is told nothing.
    careful = OR_ZERO.replace('move = ctx["deltaPct"] or 0',
                              'move = ctx["deltaPct"]\n    if move is None:\n        return None')
    r = script(careful)
    assert r["n"] == 0 and not r.get("scriptError")
    assert not any("in which the script read" in c for c in r["caveats"])
