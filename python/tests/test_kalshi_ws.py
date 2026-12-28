"""Unit tests for the kalshi_ws client's pure message-handling + read logic.

These exercise the in-memory book maintenance, seq-gap recovery, dollar/fp
parsing, and the read APIs WITHOUT opening a socket — by driving a `_Client`
instance with the message dicts Kalshi would send.
"""
from __future__ import annotations

import asyncio
import json
import random

import pytest

import kalshi_ws
from kalshi_ws import _Client, _cents


def _trade(ticker="M", tid="a", ts=1):
    return {"type": "trade", "msg": {
        "market_ticker": ticker, "trade_id": tid, "count_fp": "5.00",
        "yes_price_dollars": "0.30", "no_price_dollars": "0.70",
        "taker_side": "yes", "ts_ms": ts,
    }}


class _FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def _subs_for(ws, channel):
    return [m for m in ws.sent
            if m.get("cmd") == "subscribe"
            and channel in (m.get("params") or {}).get("channels", [])]


def _booked(*tickers):
    """A connected client whose book subscription (sid 2) covers `tickers`."""
    c = _Client()
    c.connected = True
    c._ob_sid, c._ob_have = 2, set(tickers)
    c.set_orderbook_markets(tickers)
    return c


def _snapshot(ticker="T1", seq=5):
    return {
        "type": "orderbook_snapshot", "sid": 2, "seq": seq,
        "msg": {
            "market_ticker": ticker,
            "yes_dollars_fp": [["0.40", "100.00"], ["0.42", "50.00"]],
            # A no bid at 55c, on the scale the client asks for by name
            # (use_yes_price false: its own price).
            "no_dollars_fp": [["0.55", "30.00"]],
        },
    }


def _delta(ticker, seq, price, delta, side):
    return {
        "type": "orderbook_delta", "sid": 2, "seq": seq,
        "msg": {"market_ticker": ticker, "price_dollars": price,
                "delta_fp": delta, "side": side},
    }


def test_cents_parses_dollar_strings():
    assert _cents("0.40") == 40
    # Deci-cent resolution: 96.5c is a REAL tick on tapered_deci_cent series —
    # rounding it to 96 was the never-fill exit bug (fixed 2026-07-16).
    assert _cents("0.965") == 96.5
    assert _cents("0.9470") == 94.7
    assert _cents("1.00") == 100
    assert _cents(None) is None
    assert _cents("nope") is None


def test_snapshot_builds_book_and_best_bid():
    c = _booked("T1")
    c._handle(_snapshot("T1", seq=5))
    ob = c.orderbook("T1")
    assert ob is not None
    assert sorted(ob["yes"]) == [[40, 100.0], [42, 50.0]]
    assert ob["no"] == [[55, 30.0]]
    # best bid on a side = max price (matches REST get_orderbook consumers)
    assert c.best_bid_cents("T1", "yes") == 42
    assert c.best_bid_cents("T1", "no") == 55


def test_delta_add_and_remove_levels():
    c = _booked("T1")
    c._handle(_snapshot("T1", seq=5))
    # add 25 contracts at 0.42 → 50 + 25 = 75
    c._handle(_delta("T1", 6, "0.42", "25.00", "yes"))
    assert dict(c.books["T1"]["yes"])[42] == 75.0
    # remove all 100 at 0.40 → level drops out
    c._handle(_delta("T1", 7, "0.40", "-100.00", "yes"))
    assert 40 not in c.books["T1"]["yes"]
    assert c.best_bid_cents("T1", "yes") == 42


def test_stale_or_duplicate_delta_ignored():
    c = _booked("T1")
    c._handle(_snapshot("T1", seq=5))
    c._handle(_delta("T1", 6, "0.42", "10.00", "yes"))  # seq 6 ok
    before = dict(c.books["T1"]["yes"])
    c._handle(_delta("T1", 6, "0.42", "999.00", "yes"))  # duplicate seq → ignored
    c._handle(_delta("T1", 4, "0.42", "999.00", "yes"))  # older seq → ignored
    assert dict(c.books["T1"]["yes"]) == before


def test_seq_gap_invalidates_book_and_queues_resnapshot():
    c = _booked("T1")
    c._handle(_snapshot("T1", seq=5))
    assert c.orderbook("T1") is not None
    # jump from seq 5 to 9 (missed 6,7,8) → book can't be trusted
    c._handle(_delta("T1", 9, "0.42", "10.00", "yes"))
    assert c.orderbook("T1") is None              # caller will REST-fall-back
    assert c.best_bid_cents("T1", "yes") is None
    ws = _FakeWS()
    asyncio.run(c._reconcile_books(ws))
    assert ws.sent[0]["params"]["action"] == "get_snapshot"
    # a fresh snapshot re-validates the book
    c._handle(_snapshot("T1", seq=20))
    assert c.orderbook("T1") is not None


def test_reads_return_none_when_disconnected():
    c = _booked("T1")
    c._handle(_snapshot("T1", seq=5))   # book exists...
    c.connected = False                 # ...but link is down
    assert c.orderbook("T1") is None
    assert c.best_bid_cents("T1", "yes") is None
    assert c.recent_trades() is None
    assert c.ticker_quote("T1") is None


def test_ticker_quote_parsed_to_cents():
    c = _Client()
    c.connected = True
    c._handle({"type": "ticker", "msg": {
        "market_ticker": "T1", "yes_bid_dollars": "0.45",
        "yes_ask_dollars": "0.53", "price_dollars": "0.48",
        "volume_fp": "100.00", "open_interest_fp": "50.00",
    }})
    q = c.ticker_quote("T1")
    assert q["yes_bid_cents"] == 45
    assert q["yes_ask_cents"] == 53
    assert q["last_cents"] == 48


def test_trade_buffer_matches_rest_shape_newest_first():
    c = _Client()
    c.connected = True
    for i, side in enumerate(("yes", "no")):
        c._handle({"type": "trade", "msg": {
            "market_ticker": f"M{i}", "trade_id": f"id{i}",
            "count_fp": "5.00", "yes_price_dollars": "0.30",
            "no_price_dollars": "0.70", "taker_side": side, "ts_ms": 100 + i,
        }})
    rt = c.recent_trades(10)
    assert len(rt) == 2
    # newest first
    assert rt[0]["trade_id"] == "id1"
    # REST /markets/trades shape the scanner reads (note: `ticker`, not market_ticker)
    assert rt[0]["ticker"] == "M1"
    assert rt[0]["count_fp"] == "5.00"
    assert rt[0]["yes_price_dollars"] == "0.30"
    assert rt[0]["taker_side"] == "no"


def test_recent_trades_goes_stale_then_recovers():
    # Freshness gate: a 'connected' socket whose trade channel has gone quiet
    # (dropped/NAK'd sub) must not serve its stale buffer — recent_trades returns
    # None so the scanner REST-falls-back, then recovers when trades resume.
    c = _Client()
    c.connected = True
    clock = {"t": 1000.0}
    c._loop_time = lambda: clock["t"]
    c._handle(_trade(tid="a"))
    assert c.recent_trades() is not None                     # fresh
    clock["t"] += kalshi_ws._TRADE_STALE_SEC + 1             # channel silent
    assert c.recent_trades() is None                         # stale → REST fallback
    c._handle(_trade(tid="b"))                                # trades resume
    assert c.recent_trades() is not None


def test_reset_sub_state_clears_trade_buffer():
    # A pre-reconnect trade must not be served as "recent" after reconnect.
    c = _Client()
    c.connected = True
    c._handle(_trade(tid="a"))
    assert c.recent_trades() is not None
    c._reset_sub_state()
    assert len(c.trades) == 0
    assert c.recent_trades() is None                         # cold until fresh WS trades


def test_account_sub_acked_once_is_not_retried():
    c = _Client()
    clock = {"t": 0.0}
    c._loop_time = lambda: clock["t"]
    ws = _FakeWS()
    asyncio.run(c._subscribe_account(ws))
    assert len(_subs_for(ws, "trade")) == 1                  # first attempt
    trade_cid = next(m["id"] for m in ws.sent
                     if "trade" in m["params"]["channels"])
    c._on_subscribed({"id": trade_cid, "msg": {}})           # server ACK (no sid)
    assert "trade" in c._account_subbed
    clock["t"] += kalshi_ws._ACCOUNT_RESUB_THROTTLE_SEC + 1
    asyncio.run(c._subscribe_account(ws))
    assert len(_subs_for(ws, "trade")) == 1                  # acked → never re-sent


def test_account_sub_retries_then_gives_up_when_never_acked():
    # A NAK'd/dropped subscribe (never ACKed) is retried, throttled, up to the cap.
    c = _Client()
    clock = {"t": 0.0}
    c._loop_time = lambda: clock["t"]
    ws = _FakeWS()
    for _ in range(kalshi_ws._ACCOUNT_RESUB_MAX_TRIES + 3):
        asyncio.run(c._subscribe_account(ws))
        clock["t"] += kalshi_ws._ACCOUNT_RESUB_THROTTLE_SEC + 1
    assert len(_subs_for(ws, "trade")) == kalshi_ws._ACCOUNT_RESUB_MAX_TRIES
    assert "trade" not in c._account_subbed


def test_account_sub_throttled_within_window():
    c = _Client()
    clock = {"t": 0.0}
    c._loop_time = lambda: clock["t"]
    ws = _FakeWS()
    asyncio.run(c._subscribe_account(ws))
    asyncio.run(c._subscribe_account(ws))                    # immediate → throttled
    assert len(_subs_for(ws, "trade")) == 1


def test_set_market_sets_filter_blanks():
    c = _Client()
    c.set_orderbook_markets({"A", "B", "", None})
    assert c.want_orderbook == {"A", "B"}
    c.set_ticker_markets(["X", "X", "Y"])
    assert c.want_ticker == {"X", "Y"}


def test_stats_shape():
    s = kalshi_ws.stats()
    assert "enabled" in s and "connected" in s and "env" in s


def test_sizes_add_up_without_a_float_ghost_level():
    c = _booked("T1")
    c._handle(_snapshot("T1", seq=5))
    c._handle(_delta("T1", 6, "0.45", "0.10", "yes"))
    c._handle(_delta("T1", 7, "0.45", "0.20", "yes"))
    c._handle(_delta("T1", 8, "0.45", "-0.30", "yes"))    # 0.1 + 0.2 - 0.3 != 0 in floats
    assert c.best_bid_cents("T1", "yes") == 42


# ───────── against a server that follows Kalshi's documented rules ──────────

class FakeKalshi:
    """docs.kalshi.com: one orderbook_delta subscription per connection, 'ok' to
    a repeated subscribe, snapshots only for newly added markets, one `seq` for
    everything on the subscription, 'unsubscribed' when it ends. `truth` holds
    each side's bids at their own prices; the no side goes out on the scale the
    subscribe named (`use_yes_price`: the yes price a no bid matches), and on
    the old one, the default, when it names none."""

    def __init__(self, seed=0):
        self.yes_price = False   # the default until Kalshi flips it
        self.rnd = random.Random(seed)
        self.truth, self.live, self.sid, self.seq = {}, [], None, 0
        self.next_sid, self.out, self.log = 7, [], []
        self.lose = 0            # drop this many outgoing messages
        self.refuse = None       # error code for the next add_markets
        self.mute = False        # stream frozen without a sign of it

    async def send(self, raw):
        m = json.loads(raw)
        self.log.append(m)
        p, cmd = m["params"], m["cmd"]
        if cmd == "subscribe" and p["channels"] != ["orderbook_delta"]:
            return
        if cmd == "subscribe":
            if self.sid is None:
                self.sid, self.seq, self.live = self.next_sid, 0, []
                self.yes_price = bool(p.get("use_yes_price", False))
                self.next_sid += 1
                self.out.append({"type": "subscribed", "id": m["id"],
                                 "msg": {"channel": "orderbook_delta", "sid": self.sid}})
                self._add(p["market_tickers"])
            else:
                self._add(p["market_tickers"], m["id"])
            return
        sid = p["sids"][0]
        if sid != self.sid:
            self.out.append({"type": "error", "id": m["id"], "msg": {"code": 7, "msg": "Unknown"}})
        elif cmd == "unsubscribe":
            self.end(m["id"])
        elif p["action"] == "add_markets" and self.refuse:
            self.out.append({"type": "error", "id": m["id"], "sid": sid,
                             "msg": {"code": self.refuse, "msg": "Too many requests"}})
            self.refuse = None
        elif p["action"] == "add_markets":
            self._add(p["market_tickers"], m["id"])
        elif p["action"] == "delete_markets":
            self.live = [t for t in self.live if t not in p["market_tickers"]]
            self._ok(m["id"])
        elif p["action"] == "get_snapshot":
            for t in p["market_tickers"]:
                self._snap(t)

    def _emit(self, m, **kw):
        self.seq += 1
        if self.lose:
            self.lose -= 1
        elif not self.mute:
            self.out.append({**m, "sid": self.sid, "seq": self.seq, **kw})

    def _ok(self, cid):
        self._emit({"type": "ok", "id": cid, "msg": {"market_tickers": list(self.live)}})

    def _add(self, tickers, cid=None):
        new = [t for t in tickers if t not in self.live]
        self.live += new
        if cid is not None:
            self._ok(cid)
        for t in new:
            self._snap(t)

    def _wire(self, side, c):
        """A level's price as Kalshi writes it for this subscription."""
        return f"{(100 - c if side == 'no' and self.yes_price else c) / 100:.4f}"

    def _snap(self, t):
        b = self.truth.setdefault(t, {"yes": {40.0: 9.0}, "no": {55.0: 9.0}})
        self._emit({"type": "orderbook_snapshot", "msg": {"market_ticker": t, **{
            f"{s}_dollars_fp": [[self._wire(s, c), f"{n:.2f}"] for c, n in b[s].items()]
            for s in b}}})

    def end(self, cid=None):
        self._emit({"type": "unsubscribed", **({"id": cid} if cid else {})})
        self.sid, self.live = None, []

    def determine(self, t):
        self.truth[t] = {"yes": {}, "no": {}}
        self._snap(t)
        self.live.remove(t)

    def trade(self, n=1):
        """`n` random book changes in the markets being streamed."""
        for _ in range(n if self.live else 0):
            t, side = self.rnd.choice(self.live), self.rnd.choice(("yes", "no"))
            c = float(self.rnd.randint(30, 45)) + self.rnd.choice((0, .1, .5))
            have = self.truth[t][side].get(c, 0.0)
            change = -have if have and self.rnd.random() < .5 else round(self.rnd.uniform(.01, 9), 2)
            size = round(have + change, 2)
            self.truth[t][side].pop(c, None)
            if size:
                self.truth[t][side][c] = size
            self._emit({"type": "orderbook_delta", "msg": {
                "market_ticker": t, "price_dollars": self._wire(side, c), "delta_fp": f"{change:.2f}",
                "side": side, "ts_ms": 1_000 + self.seq}})

    def ticker(self, t):
        b = self.truth[t]
        bid, no = max(b["yes"], default=0), max(b["no"], default=0)
        return {"type": "ticker", "msg": {"market_ticker": t, "ts_ms": 5,
                                          "yes_bid_dollars": f"{bid / 100:.4f}",
                                          "yes_ask_dollars": f"{(100 - no) / 100:.4f}"}}


class Rig:
    def __init__(self, seed=0):
        self.srv, self.c, self.now = FakeKalshi(seed), _Client(), 100.0
        self.c._loop_time = lambda: self.now
        self.connect()

    def connect(self):
        self.c.connected = True
        self.c._reset_sub_state()

    def step(self, trades=5, sec=1.0):
        """One second: reconcile, let the market trade, deliver everything."""
        self.now += sec
        asyncio.run(self.c._reconcile_books(self.srv))
        self.srv.trade(trades)
        self.deliver()

    def deliver(self):
        self.c.last_msg_t = self.now
        while self.srv.out:
            self.c._handle(json.loads(json.dumps(self.srv.out.pop(0))))

    def readable(self):
        """Markets whose book is served, each checked against the real one."""
        out = set()
        for t in self.srv.truth:
            ob = self.c.orderbook(t)
            if ob is not None:
                assert {s: {c: n for c, n in ob[s]} for s in ob} == self.srv.truth[t], t
                for s in ("yes", "no"):
                    assert self.c.best_bid_cents(t, s) == max(self.srv.truth[t][s], default=None)
                out.add(t)
        return out


def _window(n):
    return {f"{a}-{n}" for a in ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE")}


def test_seven_coins_stay_live_through_every_rollover():
    r = Rig()
    for n in range(4):
        r.c.set_orderbook_markets(_window(n))
        for i in range(20):
            r.step()
            assert r.readable() == _window(n), (n, i)
        assert sorted(r.srv.live) == sorted(_window(n))
    assert sum(m["cmd"] == "subscribe" for m in r.srv.log) == 1


def test_one_lost_message_costs_every_book_until_it_is_sent_again():
    r = Rig()
    r.c.set_orderbook_markets({"A", "B"})
    r.step()
    r.srv.lose = 1
    r.srv.trade(1)
    r.srv.trade(1)
    r.deliver()
    assert r.readable() == set()         # the lost change could be either market's
    r.step()
    assert r.readable() == {"A", "B"}


@pytest.mark.parametrize("seed", range(12))
def test_a_served_book_is_always_the_real_one(seed):
    """Random losses, set changes, refusals, ends and reconnects."""
    r, rnd = Rig(seed), random.Random(seed)
    pool = sorted(_window(0) | _window(1))
    served = 0
    for _ in range(250):
        what = rnd.random()
        if what < .10:
            r.c.set_orderbook_markets(rnd.sample(pool, rnd.randint(0, 9)))
        elif what < .16:
            r.srv.lose = rnd.randint(1, 3)
        elif what < .18:
            r.srv.refuse = 27
        elif what < .20 and r.srv.sid:
            r.srv.end()
        elif what < .22:
            r.srv.out.clear()
            r.srv.sid, r.srv.live = None, []
            r.connect()
        elif what < .24 and len(r.srv.live) > 1:
            r.srv.determine(rnd.choice(r.srv.live))
        r.step(rnd.randint(0, 8))
        # A loss at the very end of the stream shows at the next message only.
        r.srv.lose = 0
        r.srv.trade(1)
        r.deliver()
        served += len(r.readable())
        assert not {t for t in r.srv.truth if r.c.orderbook(t)} - r.c.want_orderbook
    r.c.set_orderbook_markets(_window(2))
    for _ in range(20):
        r.step()
    assert served and r.readable() == _window(2)


def test_a_new_subscribe_waits_for_unsubscribed():
    r = Rig()
    r.c.set_orderbook_markets({"A"})
    r.step()
    r.c.set_orderbook_markets(())
    asyncio.run(r.c._reconcile_books(r.srv))        # unsubscribe sent, reply not read yet
    r.c.set_orderbook_markets({"A"})
    asyncio.run(r.c._reconcile_books(r.srv))
    assert r.srv.log[-1]["cmd"] == "unsubscribe"
    assert r.c.orderbook("A") is None
    r.deliver()
    r.step()
    assert r.readable() == {"A"} and r.srv.sid == 8


def test_a_lost_subscribe_reply_is_recovered_from_the_ok():
    r = Rig()
    r.c.set_orderbook_markets({"A", "B"})
    asyncio.run(r.c._reconcile_books(r.srv))
    r.srv.out.clear()                               # reply and both snapshots lost
    for _ in range(12):
        r.step(trades=0)
    assert r.readable() == {"A", "B"}
    assert [m["cmd"] for m in r.srv.log if m["cmd"] == "subscribe"] == ["subscribe"] * 2


def test_a_frozen_book_is_not_served_once_the_quote_moves_on():
    r = Rig()
    r.c.set_orderbook_markets({"A"})
    r.step(trades=0)
    r.c._handle(r.srv.ticker("A"))
    assert r.readable() == {"A"}
    r.srv.mute = True
    r.srv.truth["A"]["yes"] = {20.0: 5.0}           # the market crashed; no delta came
    r.now += 1.0
    r.c.last_msg_t = r.now
    r.c._handle(r.srv.ticker("A"))                  # may still be the flush lag
    r.now += kalshi_ws._BOOK_LAG_SEC
    r.c.last_msg_t = r.now
    assert r.c.orderbook("A") is None and r.c.best_bid_cents("A", "yes") is None
    r.srv.mute = False
    r.srv.seq = r.c._ob_seq                         # frozen without a gap in seq
    r.step(trades=0)
    assert r.readable() == {"A"}


def test_a_silent_link_serves_no_book():
    r = Rig()
    r.c.set_orderbook_markets({"A"})
    r.step()
    r.now += kalshi_ws._BOOK_SILENT_SEC + .1
    assert r.c.orderbook("A") is None


def test_the_top_of_the_book_is_told_with_sizes_and_losses():
    r, seen = Rig(), []
    r.c.on_book = lambda *a: seen.append(a)
    r.c.set_orderbook_markets({"T1"})
    r.srv.truth["T1"] = {"yes": {40.0: 9.0, 39.0: 4.0}, "no": {55.0: 3.0}}
    r.step(trades=0)
    assert seen == [("T1", 40.0, 45.0, 9.0, 3.0, None)]
    sid = r.srv.sid
    r.c._handle({**_delta("T1", 2, "0.39", "1.00", "yes"), "sid": sid})     # below the top
    d = {**_delta("T1", 3, "0.40", "-9.00", "yes"), "sid": sid}
    d["msg"]["ts_ms"] = 77
    r.c._handle(d)
    assert seen[1:] == [("T1", 39.0, 45.0, 5.0, 3.0, 77)]
    r.c.on_book = lambda *a: 1 / 0                  # a recorder's bug costs no book
    r.c._handle({**_delta("T1", 4, "0.39", "1.00", "yes"), "sid": sid})
    assert r.c.best_bid_cents("T1", "yes") == 39.0


def test_a_market_channel_kalshi_ended_is_subscribed_again():
    c, ws = _Client(), _FakeWS()
    c.set_ticker_markets({"A"})
    asyncio.run(c._reconcile_multi(ws, "ticker", c.want_ticker))
    c._handle({"type": "subscribed", "id": ws.sent[0]["id"], "msg": {"sid": 3}})
    c._handle({"type": "unsubscribed", "sid": 3, "seq": 9})
    asyncio.run(c._reconcile_multi(ws, "ticker", c.want_ticker))
    assert [m["cmd"] for m in ws.sent] == ["subscribe", "subscribe"]
