"""Second audit round, backtest side (2026-12-24).

What the first round of fixes left open: an order finished on a snapshot row
still counted as tested on the order book; a lost minute of a live order book
looked like a quiet one; looks 6 s apart where the bot looks every 4 s; a full
tape that downloaded every market's trades again at each app start; a reality
check that read "match" on 5 filled orders; a verdict of "profitable" on big
orders nobody saw the size for; no verdict on the optimizer's held-out result.

Every test fails on the code as it was before this round, unless it says guard.
"""
from __future__ import annotations

import math
import random
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

import db
import price_tape as pt
import public_prints as pp
import reality_check as rc
import replay
from config import merge_with_defaults
from test_audit_replay import CLOSE, book, quote, row, run, steady
from test_audit_verdict import NO, _f, _pair, _res
from test_coin_optimizer import sweep  # noqa: F401  (fixture)
from test_reality_check import STEADY, _run as _reality, _tape as _reality_tape, world  # noqa: F401  (fixture)

T0 = CLOSE - 300


# ───────── 1. oracle-52(c): an order finished on a snapshot row ──────────────

def _quiet_tape_run():
    """Ten contracts at 82c or better. The order book shows 3 at 80c and is then
    no longer recorded; a snapshot row 25 s later fills the other 7."""
    tape = pt.Tape([], [], [book(T0 + s, .79, .80, 20, 3) for s in (0, 5, 10)])
    rows = [row(T0, .60, .61), row(T0 + 10, .79, .80), *steady(T0 + 35, .79, .80, n=10)]
    return run(rows, over={"crypto15m_order_size": 10}, tape=tape)


def test_an_order_finished_on_a_snapshot_row_is_not_counted_as_taped():
    r = _quiet_tape_run()
    assert [(t["costCents"], t["contracts"]) for t in r.trades] == [(81.4, 10)]   # 3 at 80c, 7 at the limit
    # Before: taped 1, so the result said "1 of 1 orders use the detailed price recording".
    assert (r.st["orders"], r.st["taped"], r.st["noSize"]) == (1, 0, 1)
    assert r.biggest == 10


def test_a_script_order_filled_off_its_tape_is_counted_once():
    # The script test counts its own orders when they are sent, by their tape,
    # and gives them no "unsized" or "kind": one on a tape with sizes was never
    # counted as unsized, whatever filled it (exp3 g1: noSize 0, taped 1).
    tape = pt.Tape([], [], [book(T0, .79, .80, 20, 3)])
    r = replay._Replay(replay._replay_cfg(merge_with_defaults({})))
    r.st["taped"] = 1                                  # as the script test counted it
    order = {"contracts": 10, "tape": tape}
    r._off_tape(order)
    r._off_tape(order)                                 # its sale off the tape too: still once
    assert (r.st["taped"], r.st["noSize"], r.biggest) == (0, 1, 10)
    # One contract assumes no size, and is still not a tape-tested order.
    r.st["taped"] = 1
    r._off_tape({"contracts": 1, "tape": tape})
    assert (r.st["taped"], r.st["noSize"]) == (0, 1)
    # A script order on a tape without sizes was counted when it was sent.
    r.st["snapshots"] = 1
    r._off_tape({"contracts": 10, "tape": pt.Tape([quote(T0, .79, .80)], [])})
    assert (r.st["snapshots"], r.st["noSize"]) == (1, 1)


# ───────── 4. replay15-15: one look a pass ───────────────────────────────────

def _looks(times, poll):
    clock = replay.LookClock(poll)
    return [t for t in times if clock.due(t)]


def test_the_look_clock_looks_once_a_pass_on_average():
    # Snapshots 3 s apart, a pass of 4 s. A minimum gap of 0.9 passes looked
    # every 6 s: [0, 6, 12, 18, 24].
    looks = _looks([3.0 * i for i in range(400)], 4.0)
    assert looks[:7] == [0.0, 6.0, 9.0, 12.0, 18.0, 21.0, 24.0]
    assert (looks[-1] - looks[0]) / (len(looks) - 1) == pytest.approx(4.0, abs=.02)
    for step in (1.0, 2.0, 2.5, 3.5):
        looks = _looks([step * i for i in range(2000)], 4.0)
        assert (looks[-1] - looks[0]) / (len(looks) - 1) == pytest.approx(4.0, abs=.02), step
    # Snapshots a pass or more apart are all looked at.
    for step in (4.0, 5.0, 25.0):
        assert len(_looks([step * i for i in range(50)], 4.0)) == 50, step


def test_the_look_clock_keeps_the_bots_own_passes():
    # guard: the bot's own passes come a little early as often as late, and a
    # script's poll time is the usual spacing of such passes. None is skipped.
    rng, t, own = random.Random(7), 0.0, []
    for _ in range(3000):
        t += 4.0 + rng.uniform(-.3, .3)
        own.append(t)
    assert len(_looks(own, 4.0)) == len(own)
    assert len(_looks([3.9 * i for i in range(500)], 4.0)) == 500
    # A second writer's rows in between do not add looks.
    both = sorted(own + [rng.uniform(0, own[-1]) for _ in range(3000)])
    looks = _looks(both, 4.0)
    assert (looks[-1] - looks[0]) / (len(looks) - 1) == pytest.approx(4.0, abs=.05)


def test_the_replay_looks_with_that_clock():
    looks = []

    def spy(r):
        seen = r._maybe_enter

        def look(ticker, t, now, asset_of):
            looks.append(now - T0)
            return seen(ticker, t, now, asset_of)
        r._maybe_enter = look

    r = run([row(T0 + 3.0 * i, .60, .61) for i in range(60)], spy=spy)
    assert isinstance(r.pace, replay.LookClock) and r.pace.poll == r.poll == 4.0
    assert looks[:5] == [0.0, 6.0, 9.0, 12.0, 18.0] and r.looked == T0 + looks[-1]


# ───────── 6. scripts-22: what the tape answers with, and holes in a book ────

def test_the_tape_says_when_and_what_its_answer_is():
    live = pt.Tape([quote(T0 + 40, .70, .72)], [], [book(T0, .79, .80, 20, 3), book(T0 + 20, .79, .80, 20, 3)])
    assert live.quote_source_at(T0 + 15) == (T0, "book")
    assert live.quote_source_at(T0 + 45) == (T0 + 20, "book")           # the book still stands: not the ticker
    assert live.quote_source_at(T0 - 1) is None
    assert live.quote_source_at(T0 + 120) is None                       # as quote_at: too old
    assert live.quote_at(T0 + 120) == (None, None)
    assert live.quote_source_at(T0 + 120, math.inf) is not None         # the last row, whatever its age
    paper = pt.Tape([quote(T0, .79, .80), quote(T0 + 10, .79, .80)], [])
    assert paper.quote_source_at(T0 + 12) == (T0 + 10, "snapshot")
    assert paper.quote_source_at(T0 + 12)[0] == paper._best.t[1]        # the public way to that time


def test_a_ticker_row_on_a_book_tape_is_told_apart():
    # The book is lost from +20 on; the ticker stands in at +60.
    live = pt.Tape([quote(T0 + 60, .70, .72)], [], [book(T0, .79, .80, 20, 3), book(T0 + 20, .79, .80, 20, 3)])
    when, what = live.quote_source_at(T0 + 65)
    assert (when, what) == (T0 + 60, "ticker")
    assert not live.book_hole_at(T0 + 65)               # only the book's own rows can tell


def test_a_quiet_order_book_is_not_behind_but_a_hole_is():
    # Rows 20 s apart: a book where nothing changes. Then the app is killed and
    # 70 s are missing, then it records again.
    live = pt.Tape([], [], [book(T0 + s, .65, .67, 20, 9) for s in (0, 20, 40, 110, 130)])
    assert not live.book_hole_at(T0 + 35) and not replay._behind(live, T0 + 35, CLOSE)   # 15 s old, and right
    assert live.book_hole_at(T0 + 55) and replay._behind(live, T0 + 55, CLOSE)           # 15 s old, in the hole
    assert not replay._behind(live, T0 + 45, CLOSE)     # in the hole, but a row 5 s old is as new as a snapshot
    assert not replay._behind(live, T0 + 125, CLOSE)
    # The last rows: repeats stop at the close, so only the close can tell.
    assert not live.book_hole_at(T0 + 145, T0 + 150) and live.book_hole_at(T0 + 145, CLOSE)
    assert live.book_hole_at(T0 + 145)                  # no close given: a hole
    # guard: a snapshot tape is behind as before.
    paper = pt.Tape([quote(T0, .65, .67), quote(T0 + 50, .90, .91)], [])
    assert replay._behind(paper, T0 + 25) and not replay._behind(paper, T0 + 10)


def test_an_order_decided_in_a_hole_of_the_order_book_gets_the_snapshots_price():
    # The book stood at 67c when the app was killed. 25 s later a saved snapshot
    # shows 86c, and the bot buys on it. It was filled at 67c from the tape,
    # 19c too cheap, and counted as tested on the order book.
    live = pt.Tape([], [], [book(T0 + s, .65, .67, 20, 50) for s in (0, 10)]
                   + [book(T0 + s, .90, .91, 20, 50) for s in range(70, 300, 10)])
    rows = [row(T0, .65, .67), row(T0 + 35, .85, .86), *steady(T0 + 60, .90, .91, n=9)]
    r = run(rows, tape=live)
    assert r.trades[0]["costCents"] == 86.0 and r.st["taped"] == 0
    # guard: the same book kept being recorded, and its own price stands.
    whole = pt.Tape([], [], [book(T0 + s, .65, .67, 20, 50) for s in (0, 10, 25)]
                    + [book(T0 + s, .85, .86, 20, 50) for s in (34, 50)]
                    + [book(T0 + s, .90, .91, 20, 50) for s in range(70, 300, 10)])
    r = run(rows, tape=whole)
    assert r.trades[0]["costCents"] == 86.0 and r.st["taped"] == 1


# ───────── 7. a full tape and the prints it dropped ──────────────────────────

@pytest.fixture
def tape_file(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "krypt.db")
    monkeypatch.setattr(pt, "_markets", {})
    return tmp_path


def _fill_tape(n=4):
    """`n` markets a quarter-hour apart, the oldest first, with prices and prints."""
    now = int(time.time() * 1000)
    starts = [now - (n - i) * 900_000 - 3_600_000 for i in range(n)]
    for i, at in enumerate(starts):
        pt._write([(f"M{i}", [[at + k * 1000, 840, 860, 5, 5, None] for k in range(60)], [])])
        pt.save_prints(f"M{i}", [[at + k * 500, 840, 0, 1.0] for k in range(40)], True, at)
    with pt._conn() as c:
        size = dict(c.execute("SELECT kind IS 't', SUM(length(data) + 80) FROM tape GROUP BY 1"))
    return starts, size[0], size[1]              # starts, bytes of prices, bytes of prints


def test_a_full_tape_remembers_the_prints_it_dropped(tape_file):
    starts, prices, prints = _fill_tape()
    assert pt.prints_floor_ms() is None
    assert pt.status()["counted"] == prices + prints
    pt.prune(max_bytes=prices + prints - 1)              # one market's prints too many
    assert pt.oldest_prints_ms() == starts[1] and pt.prints_floor_ms() == starts[0]
    pt.prune(max_bytes=prices + 1)                       # room for the prices alone
    assert pt.oldest_prints_ms() is None                 # nothing left to go by ...
    assert pt.prints_floor_ms() == starts[3]             # ... but this
    pt.prune(max_bytes=prices - 1)                       # not even the prices fit
    assert pt.prints_floor_ms() == math.inf
    pt.prune(max_bytes=prices + prints)                  # room again
    assert pt.prints_floor_ms() == starts[3]
    pt.clear()
    assert pt.prints_floor_ms() is None


def _signals(monkeypatch, markets):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE crypto15m_signals (ticker, asset, close_time, kalshi_env)")
    conn.execute("CREATE TABLE crypto15m_ticks (ticker)")
    for ticker, close in markets:
        iso = datetime.fromtimestamp(close, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute("INSERT INTO crypto15m_signals VALUES (?,?,?,'production')", (ticker, "ETH", iso))
        conn.execute("INSERT INTO crypto15m_ticks VALUES (?)", (ticker,))
    monkeypatch.setattr(pp.db, "get_db", contextmanager(lambda: iter([conn])))


def test_trades_a_full_tape_dropped_are_not_downloaded_at_every_start(tape_file, monkeypatch):
    # The reviewers' case: the prices alone fill the tape, so a prune drops every
    # print. 12 markets were downloaded again at each of three app starts.
    now = time.time() // 900 * 900
    markets = [(f"KXETH15M-M{i:02d}", now - 3600 - i * 900) for i in range(12)]
    _signals(monkeypatch, markets)
    for ticker, close in markets:
        ms0 = int((close - 900) * 1000)
        pt._write([(ticker, [[ms0 + k * 1000, 400 + k % 300, 410 + k % 300, 5, 7, None] for k in range(900)], [])])
    monkeypatch.setattr(pt, "MAX_BYTES", pt.status()["counted"])
    downloads = []
    for _start in range(3):
        todo = pp._todo(set(), now)
        for ticker, close in todo:
            since = int((close - 480) * 1000)
            pt.save_prints(ticker, [[since + k * 500, 450, k % 2, 3.0] for k in range(200)], True, since)
        downloads.append(len(todo))
        pt.prune(max_bytes=pt.MAX_BYTES)
    assert downloads == [12, 0, 0]                        # it was [12, 12, 12]
    # A market that opens after the dropped ones is still fetched: its prints are newer.
    _signals(monkeypatch, markets + [("KXETH15M-NEW", now - 900)])
    assert [t for t, _c in pp._todo(set(), now)] == ["KXETH15M-NEW"]


def test_no_download_when_no_prints_fit_and_none_older_than_the_dropped(tape_file, monkeypatch):
    now = time.time() // 900 * 900
    _signals(monkeypatch, [("OLDER", now - 5400), ("SAME", now - 4500), ("NEWER", now - 3600)])
    monkeypatch.setattr(pt, "prints_done", lambda ts, since=None: set())
    full = {"since_ms": (now - 86_400) * 1000, "bytes": pt.MAX_BYTES, "counted": pt.MAX_BYTES, "markets": 9}
    monkeypatch.setattr(pt, "status", lambda: full)
    monkeypatch.setattr(pt, "oldest_prints_ms", lambda: None)
    # Prints that began 8 minutes before SAME closed were dropped.
    monkeypatch.setattr(pt, "prints_floor_ms", lambda: (now - 4500 - 480) * 1000)
    assert [t for t, _c in pp._todo(set(), now)] == ["NEWER"]
    monkeypatch.setattr(pt, "prints_floor_ms", lambda: math.inf)
    assert pp._todo(set(), now) == []
    # guard: with room, all of them, whatever was dropped once.
    monkeypatch.setattr(pt, "status", lambda: {**full, "bytes": 1, "counted": 1})
    assert [t for t, _c in pp._todo(set(), now)] == ["NEWER", "SAME", "OLDER"]


def test_full_is_counted_the_way_the_prune_counts(tape_file, monkeypatch):
    # Small rows: 80 bytes a row on top is most of what the prune counts, and
    # by the stored bytes alone the tape never looked full.
    now = time.time() // 900 * 900
    _signals(monkeypatch, [("OLD", now - 7200)])
    monkeypatch.setattr(pt, "prints_done", lambda ts, since=None: set())
    monkeypatch.setattr(pt, "oldest_prints_ms", lambda: None)
    monkeypatch.setattr(pt, "prints_floor_ms", lambda: (now - 3600) * 1000)
    monkeypatch.setattr(pt, "status", lambda: {
        "since_ms": 1, "bytes": pt.MAX_BYTES // 2, "counted": pt.MAX_BYTES, "markets": 9})
    assert pp._todo(set(), now) == []


# ───────── 3. honesty-41: a reality check needs filled orders ────────────────

def test_orders_that_filled_for_nobody_do_not_make_a_match():
    # 100 orders checked, 95 never filled for anybody. The 5 that did agree, and
    # the check said "match" in green: on five orders.
    same = _f(90.0, 10, 1.0)
    s = rc._summary([_pair(i, NO, NO) for i in range(95)] + [_pair(200 + i, same, same) for i in range(5)], 100)
    v = s["verdict"]
    assert (s["checked"], s["filled"]) == (100, 5)
    assert (v["id"], v["tone"], v["needOrders"]) == ("too-few", "warn", 30)
    assert v["reason"] == ("100 orders checked, but only 5 of them filled, for you or in the backtest. "
                           "30 or more filled orders give a fair comparison.")
    # Filled on one side only counts: that is a difference the check must show.
    s = rc._summary([_pair(i, NO, NO) for i in range(70)] + [_pair(200 + i, NO, same) for i in range(30)], 100)
    assert s["filled"] == 30 and s["verdict"]["id"] != "too-few"
    # guard: 30 filled alike is a match, as before.
    s = rc._summary([_pair(i, NO, NO) for i in range(70)] + [_pair(200 + i, same, same) for i in range(30)], 100)
    assert (s["filled"], s["verdict"]["id"]) == (30, "match")
    # guard: none filled at all keeps its own verdict.
    assert rc._summary([_pair(i, NO, NO) for i in range(40)], 40)["verdict"]["id"] == "nothing-filled"


def test_an_order_sent_into_a_hole_of_the_order_book_is_not_detailed(world):  # noqa: F811
    # guard for the first half: a book recorded right through is detailed.
    world(at=35)
    assert _reality(_reality_tape(STEADY, book=True))["live"]["detailed"] == 1
    # The book stops being recorded 15 s before the order and comes back 65 s later.
    holed = [q for q in STEADY if not 20_000 < q[0] < 100_000]
    s = _reality(_reality_tape(holed, book=True))["live"]
    assert (s["checked"], s["detailed"]) == (1, 0)


# ───────── 5. big orders with no size behind them ────────────────────────────

def test_a_profit_on_orders_assumed_to_fill_whole_is_not_called_proven():
    fills = {"orders": 80, "unfilled": 0, "noSize": 80}
    v = replay.verdict(_res(1.0, 5.0, fills=fills))
    assert (v["id"], v["title"], v["tone"], v["sizeAssumed"]) == (
        "depends-on-fills", "Depends on your fills", "warn", True)
    assert ("80 of 80 filled orders were for more than one contract with no record of how much was on offer, so each was "
            "assumed to fill in full at one price") in v["reason"]
    assert "the profit shown is too high for that size and is not proven" in v["reason"]
    # Most of the FILLED orders: 30 of 50 filled, out of 80 sent.
    v = replay.verdict(_res(1.0, 5.0, fills={"orders": 80, "unfilled": 30, "noSize": 30}))
    assert v["id"] == "depends-on-fills" and "30 of 50 filled orders were for more than one" in v["reason"]
    assert (v["sizeAssumedOrders"], v["filledOrders"]) == (30, 50)
    # Half or fewer: the range decides as before, but the reason still says it.
    # 40 of 80 used to read "Profitable" without a word about size.
    v = replay.verdict(_res(1.0, 5.0, fills={"orders": 80, "unfilled": 0, "noSize": 40}))
    assert (v["id"], v["sizeAssumed"]) == ("profitable", False)
    assert "Also, 40 of 80 filled orders were for more than one contract" in v["reason"]
    assert "not proven" not in v["reason"]
    # guard: one contract an order assumes nothing.
    v = replay.verdict(_res(1.0, 5.0))
    assert (v["id"], v["sizeAssumed"]) == ("profitable", False) and "assumed" not in v["reason"]
    # Any other verdict keeps its id and says it too.
    v = replay.verdict(_res(-5.0, -1.0, fills=fills))
    assert v["id"] == "losing" and v["sizeAssumed"] and "assumed to fill in full at one price" in v["reason"]
    v = replay.verdict(_res(-4.7, 0.7, fills=fills))
    assert v["id"] == "could-be-luck" and "assumed to fill in full at one price" in v["reason"]
    # Nothing to add where nothing was judged.
    v = replay.verdict(_res(None, None, n=0, events=0, won=0, fills={"orders": 0}))
    assert v["id"] == "no-trades" and not v["sizeAssumed"]


# ───────── 2. oracle-50: what the history caveat states ──────────────────────

def test_the_history_caveat_states_what_was_measured():
    c = replay.HISTORY_CHECK
    data, measured = replay.history_caveats()
    assert data.startswith("This is downloaded history: one price a minute. The bot here only decides")
    # Re-measured 2026-12-25 against the full record at the bot's real pace, on two
    # sets of markets and with the record up to a second behind: the figures before
    # (63 markets, 3.2¢ to 0.8¢) had the truth decide once a minute too, and the first
    # re-measure (66 markets, 3.5¢ to 2.7¢) did not hold on a second set.
    assert ("the full record of 114 markets (every trade Kalshi lists, with a look every few seconds "
            "at prices up to a second old), with 18 strategies and one contract an order") in measured
    assert "traded or skipped a market the same way 1887 times in 2052" in measured
    assert "between 6.5¢ per contract below and 7.8¢ above what the full record gives" in measured
    assert "A trade that ended in a stop-loss in both was 4.6¢ off on average, 1.1¢ too low on average" in measured
    assert "more than 15¢ off in 24 of 478" in measured
    assert "Counting the trades only one of the two stopped, 12.1¢ off on average" in measured
    assert "within about 3" not in data + measured
    # The script test says the same, about a script.
    theirs = replay.history_caveats(script=True)
    assert theirs[1] == measured and theirs[0].startswith(
        "This is downloaded history: one price a minute. The script here is only asked")
    # The verdict's margin is the largest gap measured, and its data line says the range.
    assert replay.HISTORY_ERROR_CENTS == 7.8 == c["highCents"]
    v = replay.verdict(_res(0.4, 2.1, kind="history"))
    assert "between 6.5¢ per contract below and 7.8¢ above what those trades give" in v["data"]["text"]
    assert "within about 3" not in v["data"]["text"]
    # The same figures as numbers, for a screen that writes its own sentence.
    assert v["data"]["measured"] == {"markets": 114, "lowCents": -6.5, "highCents": 7.8}
    assert replay.verdict(_res(0.4, 2.1))["data"]["measured"] is None


# ───────── 9. old recordings with no tape at all ─────────────────────────────

def test_orders_in_markets_with_no_tape_are_counted_and_said():
    r = run([row(T0, .60, .61), *steady(T0 + 25)])        # ticks only: no tape
    assert (r.st["orders"], r.st["noTape"]) == (1, 1)
    taped = run([row(T0, .60, .61), *steady(T0 + 25)], tape=pt.Tape([quote(T0 + 25, .79, .80)], []))
    assert taped.st["noTape"] == 0
    text = replay.tapeless_caveat(3, 8)
    assert text.startswith("3 of 8 orders are in markets with no price recording, only saved snapshots.")
    assert "Whether those prices were current when they were saved is not recorded." in text
    assert replay.tapeless_caveat(8, 8).startswith("These orders are in markets with no price recording")
    # The verdict's line about the data says it too.
    v = replay.verdict(_res(1.0, 5.0, fills={"orders": 80, "noTape": 20}))
    assert "20 of 80 orders are in markets with only saved snapshots" in v["data"]["text"]
    assert v["data"]["bareOrders"] == 20
    plain = replay.verdict(_res(1.0, 5.0))
    assert "saved snapshots" not in plain["data"]["text"] and plain["data"]["bareOrders"] == 0


# ───────── 8. the optimizer's held-out result carries the verdict ────────────

def test_the_held_out_result_carries_the_engines_verdict(sweep):  # noqa: F811
    r = sweep(.80)
    for held in (r["coinWinner"]["holdout"], r["assembled"],
                 next(s for s in r["schedule"] if s["winner"])["holdout"]):
        v = held["verdict"]
        assert v["id"] in replay.VERDICT_TITLES and v["title"] == replay.VERDICT_TITLES[v["id"]]
        assert (v["lowCents"], v["highCents"]) == (held["evLowCents"], held["evHighCents"])
    v = r["assembled"]["verdict"]
    # 80 held-out quarter-hours, right 4 times in 5 at 50c: a profit, by the same rule as a backtest.
    assert (v["id"], v["events"], v["sizeAssumed"]) == ("profitable", 80, False)
    assert "80 markets" in v["data"]["text"] and "only saved snapshots" in v["data"]["text"]
    # Nothing held out to judge is said as that, never as a profit.
    r = sweep(.80, quiet=80)
    assert r["coinWinner"]["holdout"]["verdict"]["id"] == "no-trades"
    assert r["assembled"]["verdict"]["id"] == "no-trades"
    r = sweep(.80, n=80)
    assert r["coinWinner"]["holdout"] is None            # as before: no held-out part at all
