"""Round four, Paper: a paper 15m order trades only what the order book shows.

Until now a paper 15m order and a paper script order filled IN FULL at one
price, whatever size stood there: 20 contracts "bought" at the best ask where 4
were offered, and a stop "sold" all 20 to a bid for 6. One contract (the default
size) was booked right; anything larger was booked better than a real order
could do, and the backtest, which already takes only the contracts on offer,
disagreed with Paper.

Every book here is thin on purpose. `Kalshi` answers the order book request the
way kalshi_api.fetch_top_of_book does: the best price and size of each side,
and with `depth` over 1 also the levels.
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

import crypto15m
import crypto15m_trader as ct
import db
import kalshi_api
import kalshi_auth
import kalshi_ws
import latency
import paper_book
import paper_exchange
import price_tape
import script_engine as se
import trader
from config import merge_with_defaults

T = "KXETH15M-A3"
HIGH = [(90, 40), (89, 60)]          # buyers of YES while nothing is wrong


def run(coro):
    return asyncio.run(coro)


def _close(mins: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def _own_memory(monkeypatch):
    """Tests share tickers: one test's remembered book must not price the next."""
    monkeypatch.setattr(ct, "_paper_books", {}, raising=False)
    monkeypatch.setattr(ct, "_paper_book_failed", {}, raising=False)
    monkeypatch.setattr(crypto15m, "_book_reads", {}, raising=False)
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: None)
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: None)
    monkeypatch.setattr(se, "_compiled", {})
    monkeypatch.setattr(price_tape, "_enabled", False)


@pytest.fixture
def paper(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "audit3-paper.db")
    db.init_db()
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PAPER)
    monkeypatch.setattr(trader, "get_env", lambda: "paper")
    paper_exchange.set_bankroll(1000.0)
    return "paper"


@pytest.fixture
def cfg():
    c = merge_with_defaults({})
    c.update({"kalshi_env": "paper", "crypto15m_enabled": True,
              "crypto15m_entry_style": "taker", "crypto15m_indicator_detect": False})
    return c


class Kalshi:
    """One market's public order book: `bids` and `asks` of YES as [(cents,
    contracts)], None = the read fails. The page only says how it settled."""

    def __init__(self, monkeypatch, bids=HIGH, asks=((91, 50),), result=""):
        self.bids, self.asks, self.result = bids, asks, result
        self.reads, self.page_reads = [], []
        self.trades, self.trade_reads = [], []      # None = the list cannot be read
        monkeypatch.setattr(kalshi_api, "fetch_top_of_book", self._top)
        monkeypatch.setattr(kalshi_api, "fetch_market", self._market)
        monkeypatch.setattr(kalshi_api, "fetch_trades_since", self._trades)

    async def _trades(self, ticker, since_sec, pages=2):
        self.trade_reads.append(since_sec)
        await asyncio.sleep(0.001)
        return None if self.trades is None else list(reversed(self.trades))

    def traded(self, yes_cents, n, taker):
        """A trade in Kalshi's public list, now. taker "no": somebody SOLD YES
        into a bid; "yes": somebody BOUGHT YES from an offer."""
        at = datetime.fromtimestamp(latency.engine_now_ms() / 1000.0, timezone.utc)
        self.trades.append({"trade_id": uuid.uuid4().hex, "ticker": T,
                            "created_time": at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                            "yes_price_dollars": f"{yes_cents / 100.0:.4f}",
                            "count_fp": f"{n:.2f}", "taker_side": taker})
        time.sleep(0.002)

    def top(self, depth: int = 1, read_ms=None) -> dict:
        yes = sorted(([float(c), float(n)] for c, n in self.bids), reverse=True)
        no = sorted(([round(100.0 - c, 1), float(n)] for c, n in self.asks), reverse=True)
        out = {"yes_bid_cents": yes[0][0] if yes else None,
               "yes_ask_cents": round(100.0 - no[0][0], 1) if no else None,
               "yes_bid_size": yes[0][1] if yes else None,
               "yes_ask_size": no[0][1] if no else None,
               "read_ms": read_ms or latency.engine_now_ms()}
        if depth > 1:
            out["levels"] = {"yes": yes[:depth], "no": no[:depth]}
            out["cut"] = {"yes": len(yes) >= depth, "no": len(no) >= depth}
        return out

    async def _top(self, ticker, **kw):
        # as the reader: all the levels in a Paper account, one unless asked in Live
        depth = kw.get("depth") or (100 if kalshi_auth.is_paper() else 1)
        self.reads.append(depth)
        await asyncio.sleep(0.01)
        return None if self.bids is None else self.top(depth)

    async def _market(self, ticker):
        self.page_reads.append(ticker)
        return {"ticker": ticker, "status": "finalized" if self.result else "active",
                "result": self.result, "yes_bid_dollars": "0.5000", "yes_ask_dollars": "0.5100",
                "last_price_dollars": "0.5000"}

    def later(self, bids="same", asks="same"):
        """The next pass, seconds later: a remembered book is no longer current."""
        if bids != "same":
            self.bids = bids
        if asks != "same":
            self.asks = asks
        getattr(ct, "_paper_books", {}).clear()
        getattr(ct, "_paper_book_failed", {}).clear()
        getattr(ct, "_paper_trade_reads", {}).clear()

    def asset(self, *, ticker=T, source="book", levels=True) -> dict:
        """The asset a snapshot hands the engine after reading this book now."""
        top = self.top(100 if levels else 1)
        if source == "book":
            getattr(crypto15m, "_keep_book_read", lambda *_a: None)(ticker, top)
        bid, ask = (top["yes_bid_cents"] or 0) / 100.0, (top["yes_ask_cents"] or 100) / 100.0
        return {"asset": "ETH", "series": "KXETH15M", "ticker": ticker, "hasMarket": True,
                "closeTime": _close(5), "minsLeft": 5.0, "yesBid": bid or None, "yesAsk": ask,
                "upAsk": ask if ask < 1 else None, "downAsk": round(1 - bid, 4) if bid else None,
                "favorite": "up", "favoritePrice": bid, "entryCost": ask, "inWindow": True,
                "signal": False, "error": None, "quoteSource": source, "quoteMs": top["read_ms"],
                "yesBidSize": top["yes_bid_size"] if source == "book" else None,
                "yesAskSize": top["yes_ask_size"] if source == "book" else None}


def _pos(status="submitted", *, limit=93, side="up", env="paper", dry_run=True,
         mins=5.0, entry=91.0, n=20, ticker=T, **over) -> dict:
    row = {"asset": "ETH", "series": "KXETH15M", "ticker": ticker, "side": side,
           "direction": "yes" if side == "up" else "no", "target_contracts": n,
           "entry_limit_cents": limit, "client_order_id": f"a3-{uuid.uuid4().hex[:8]}",
           "close_time": _close(mins), "kalshi_env": env, "status": status,
           "dry_run": dry_run, "confidence": 90.0,
           # placed five seconds ago, as an order met by a later pass is
           "sent_ms": latency.engine_now_ms() - 5000}
    if status == "filled":
        row.update({"filled_contracts": n, "avg_entry_cents": entry, "cost_usd": n * entry / 100.0})
    row.update(over)
    # columns a new row never starts with (fees, what a sale has brought in)
    later = {k: row.pop(k) for k in ("fees_usd", "exit_filled_contracts", "proceeds_usd",
                                     "exit_fees_usd") if k in row}
    with db.get_db() as conn:
        pid = db.insert_crypto15m_position(conn, row)
        if later:
            db.update_crypto15m_position(conn, pid, **later)
        return db.fetch_crypto15m_by_id(conn, pid)


def _row(pid: int) -> dict:
    with db.get_db() as conn:
        return db.fetch_crypto15m_by_id(conn, pid)


def _fee(*parts) -> float:
    """Taker fees of [(cents, contracts)], each level charged on its own."""
    return round(sum(ct._paper_fee_usd(px, n, "taker") for px, n in parts), 4)


def _moved(row: dict) -> float:
    """The cash one row has moved so far, from its own columns."""
    return (float(row.get("proceeds_usd") or 0) - float(row.get("exit_fees_usd") or 0)
            - float(row.get("cost_usd") or 0) - float(row.get("fees_usd") or 0))


# ───────── the reader ────────────────────────────────────────────────────────

class _Pub:
    def __init__(self, body):
        self.body, self.calls = body, []

    async def get(self, url, params=None, timeout=None):
        self.calls.append(dict(params or {}))
        return httpx.Response(200, json=self.body, headers={}, request=httpx.Request("GET", url))


BOOK = {"orderbook_fp": {"yes_dollars": [["0.3200", "40.00"], ["0.3300", "120.50"], ["0.3100", "0.40"]],
                         "no_dollars": [["0.6500", "9.00"], ["0.6600", "7.50"]]}}


def _pub(monkeypatch, body=BOOK):
    client = _Pub(body)

    async def _get_client():
        return client
    monkeypatch.setattr(kalshi_api, "_get_pub_client", _get_client)
    return client


def test_the_order_book_read_gives_its_levels_in_the_same_one_request(monkeypatch):
    """FAILED before: the reader asked for one level and gave one size a side,
    so nothing could know how much stood behind the best price."""
    client = _pub(monkeypatch)
    top = run(kalshi_api.fetch_top_of_book(T, depth=50))
    assert client.calls == [{"depth": 50}]                  # one request, not two
    assert top["levels"] == {"yes": [[33.0, 120.5], [32.0, 40.0], [31.0, 0.4]],
                             "no": [[66.0, 7.5], [65.0, 9.0]]}
    assert top["cut"] == {"yes": False, "no": False}        # fewer than asked: the whole ladder
    assert (top["yes_bid_cents"], top["yes_ask_cents"], top["yes_bid_size"], top["yes_ask_size"]) == (
        33.0, 34.0, 120.5, 7.5)
    # exactly as many as asked may not be all of them
    assert run(kalshi_api.fetch_top_of_book(T, depth=2))["cut"] == {"yes": True, "no": True}
    # Kalshi refuses depth 101 with a 400: never asked for
    run(kalshi_api.fetch_top_of_book(T, depth=500))
    assert client.calls[-1] == {"depth": 100}


def test_a_real_money_caller_gets_the_request_and_the_answer_it_always_got(monkeypatch):
    """Guard: without `depth` nothing changes for Live, in the request or the answer."""
    client = _pub(monkeypatch)
    top = run(kalshi_api.fetch_top_of_book(T, deadline_sec=1.0))
    assert client.calls == [{"depth": 1}]
    assert sorted(top) == ["read_ms", "yes_ask_cents", "yes_ask_size", "yes_bid_cents", "yes_bid_size"]


def test_the_sockets_own_book_gives_the_levels_without_a_request(monkeypatch):
    client = _pub(monkeypatch)
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: {"yes": [[32.0, 4.0], [33.5, 2.0]],
                                                           "no": [[66.0, 11.0]]})
    top = run(kalshi_api.fetch_top_of_book(T, depth=100))
    assert top["levels"] == {"yes": [[33.5, 2.0], [32.0, 4.0]], "no": [[66.0, 11.0]]}
    assert client.calls == []


def test_paper_asks_for_the_levels_and_real_money_does_not(monkeypatch):
    """FAILED before: Paper read one level like Live. What Kalshi is asked, by
    the snapshot and by a position's own read, in each kind of account."""
    client = _pub(monkeypatch)
    monkeypatch.setattr(kalshi_api, "_top_parked_until", 0.0)
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PAPER)
    assert "levels" in run(crypto15m._read_top(T))
    assert run(ct._book_top_market(T))["levels"]["yes"] == [(33.0, 120), (32.0, 40)]
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PRODUCTION)
    assert "levels" not in run(crypto15m._read_top(T))             # the Live snapshot
    run(ct._book_top_market(T + "R", real=True))                   # a real position
    run(ct._book_top_market(T + "P"))                              # a Live account's paper row
    assert client.calls == [{"depth": 100}, {"depth": 100}, {"depth": 1}, {"depth": 1}, {"depth": 100}]


# ───────── an order that crosses ─────────────────────────────────────────────

THIN = ((91, 4), (92, 3), (94, 50))      # 7 contracts inside a 93c limit


def test_a_crossing_paper_order_takes_only_the_contracts_on_offer(paper, cfg, monkeypatch):
    """FAILED before: all 20 filled at 91c, where 4 were offered at 91c and 3 at
    92c. The rest of the order waits at its limit, as a real one does."""
    cfg["crypto15m_order_size"] = 20
    k = Kalshi(monkeypatch, asks=THIN)
    row = run(ct._open_entry(k.asset(), cfg, "paper", 0.0, paper=True))
    assert (row["status"], row["filled_contracts"], row["target_contracts"]) == ("submitted", 7, 20)
    assert row["entry_limit_cents"] == 93
    assert row["cost_usd"] == pytest.approx(4 * 0.91 + 3 * 0.92)         # each level its own price
    assert row["fees_usd"] == pytest.approx(_fee((91.0, 4), (92.0, 3)))  # and its own fee
    assert row["avg_entry_cents"] == pytest.approx(640 / 7, abs=1e-3)
    assert row["resolved"] == 0 and "7 of 20" in row["fill_note"]
    assert k.reads == [] and k.page_reads == []          # the decision's own read; nothing more


@pytest.mark.parametrize("side, asks, bids, paid", [
    ("up", ((91, 1), (92, 50)), HIGH, 91.0),
    ("down", ((91, 50),), ((90, 1), (89, 60)), 10.0),       # a NO ask is 100 less the YES bid
])
def test_one_contract_fills_as_it_always_did(paper, cfg, monkeypatch, side, asks, bids, paid):
    """Guard: the default order size, with at least one contract on offer."""
    k = Kalshi(monkeypatch, bids=bids, asks=asks)
    p = run(se._place_intent({"id": "a3one"}, k.asset(), {"side": side, "price": "ask"},
                             cfg, "paper", paper=True))
    assert (p["status"], p["filled_contracts"], p["avg_entry_cents"]) == ("filled", 1, paid)
    assert p["cost_usd"] == pytest.approx(paid / 100.0)
    assert p["fees_usd"] == ct._paper_fee_usd(paid, 1, "taker") > 0
    assert p.get("fill_note") is None


def test_a_down_order_takes_the_size_at_the_yes_bid(paper, cfg, monkeypatch):
    """FAILED before: filled whole. Buying DOWN lifts the YES bids (a 90c YES
    bid is a 10c NO offer), so its size is yesBidSize, not yesAskSize."""
    k = Kalshi(monkeypatch, bids=((90, 3), (89, 2), (80, 70)), asks=((91, 500),))
    p = run(se._place_intent({"id": "a3dn"}, k.asset(), {"side": "down", "price": "ask", "size": 10},
                             cfg, "paper", paper=True))
    assert (p["status"], p["filled_contracts"], p["entry_limit_cents"]) == ("submitted", 5, 11)
    assert p["cost_usd"] == pytest.approx(3 * 0.10 + 2 * 0.11)


def test_without_the_levels_the_size_the_decision_saw_is_all_it_takes(paper, cfg, monkeypatch):
    """FAILED before: filled whole. An asset that carries only the best price
    and its size (a Live read, an older snapshot): that size is the most."""
    cfg["crypto15m_order_size"] = 20
    k = Kalshi(monkeypatch, asks=((91, 6), (92, 30)))
    a = k.asset(levels=False)
    assert crypto15m.book_read(T, a["quoteMs"])["yes_ask_size"] == 6.0 and a["yesAskSize"] == 6.0
    row = run(ct._open_entry(a, cfg, "paper", 0.0, paper=True))
    assert (row["status"], row["filled_contracts"], row["avg_entry_cents"]) == ("submitted", 6, 91.0)
    # the 30 at 92c were there all along; the next whole read lets the rest have
    # them, at the 93c it waits at (it is a resting order by then)
    k.later()
    row = run(ct._manage_position(row, cfg, "paper"))
    assert (row["status"], row["filled_contracts"]) == ("filled", 20)
    assert row["cost_usd"] == pytest.approx(6 * 0.91 + 14 * 0.93)


def test_a_level_showing_less_than_one_contract_trades_nothing(paper, cfg, monkeypatch):
    """FAILED before: one contract "bought" at 91c from 0.4 of a contract."""
    k = Kalshi(monkeypatch, asks=((91, 0.4), (92, 5)))
    p = run(se._place_intent({"id": "a3fr"}, k.asset(), {"side": "up", "price": "ask"},
                             cfg, "paper", paper=True))
    assert (p["status"], p["avg_entry_cents"], p["entry_limit_cents"]) == ("filled", 92.0, 92)
    k2 = Kalshi(monkeypatch, asks=((91, 0.4), (95, 5)))
    q = run(se._place_intent({"id": "a3fs"}, k2.asset(ticker=T + "F"), {"side": "up", "price": "ask"},
                             cfg, "paper", paper=True))
    assert (q["status"], q["filled_contracts"]) == ("submitted", 0)


# ───────── the rest of it, waiting ───────────────────────────────────────────

def _part_filled(k, cfg) -> dict:
    cfg["crypto15m_order_size"] = 20
    row = run(ct._open_entry(k.asset(), cfg, "paper", 0.0, paper=True))
    assert row["filled_contracts"] == 7
    time.sleep(0.005)                  # the next book is read after the order was placed
    return row


def test_the_rest_fills_only_from_contracts_that_were_not_there_before(paper, cfg, monkeypatch):
    """FAILED before (nothing waited: 20 filled at once). A paper fill takes
    nothing out of the real book, so the 7 it bought are still on screen: only
    what crosses the limit beyond them is new."""
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)
    k.later()                                               # the same offers
    assert run(ct._manage_position(row, cfg, "paper")) is None
    assert _row(row["id"])["filled_contracts"] == 7
    k.later(asks=((91, 4), (92, 3), (93, 5), (94, 50)))      # 5 new at 93c
    r = run(ct._manage_position(row, cfg, "paper"))
    assert (r["status"], r["filled_contracts"]) == ("submitted", 12)
    assert r["cost_usd"] == pytest.approx(6.40 + 5 * 0.93)
    # 7 more, offered at 92c: the order was resting at 93c when they came, so
    # the seller met it at 93c, and a resting order pays no fee
    k.later(asks=((91, 4), (92, 10), (93, 5), (94, 50)))
    r = run(ct._manage_position(row, cfg, "paper"))
    assert r["filled_contracts"] == 19 and r["cost_usd"] == pytest.approx(6.40 + 12 * 0.93)
    k.later(asks=((91, 4), (92, 11), (93, 5), (94, 50)))     # and one
    r = run(ct._manage_position(row, cfg, "paper"))
    assert (r["status"], r["filled_contracts"], r["fill_note"]) == ("filled", 20, None)
    assert r["cost_usd"] == pytest.approx(6.40 + 13 * 0.93)
    assert r["fees_usd"] == pytest.approx(_fee((91.0, 4), (92.0, 3)))
    assert r["avg_entry_cents"] == pytest.approx(92.45)
    assert k.page_reads == []


def test_the_rest_pays_its_own_price_when_the_market_falls_through_it(paper, cfg, monkeypatch):
    """Guard on the rule for the rest: priced at the ask of the later book, the
    13 still wanted at 93c were "bought" at 72c after a fall, 21c a contract
    better than the real order, which is filled at 93c on the way down."""
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)
    k.later(bids=((70, 50),), asks=((72, 50),))
    r = run(ct._manage_position(row, cfg, "paper"))
    assert (r["status"], r["filled_contracts"]) == ("filled", 20)
    assert r["cost_usd"] == pytest.approx(6.40 + 13 * 0.93)
    assert r["fees_usd"] == pytest.approx(_fee((91.0, 4), (92.0, 3)))


def test_an_order_meeting_its_first_book_late_still_pays_the_ask(paper, cfg, monkeypatch):
    """Guard: an order that never saw a book with sizes (seen_cross_qty NULL,
    and every row from before this version) arrives when it first does, and
    pays the offers it lifts with the taker fee, as it always did. One that
    has looked and found nothing inside its limit is resting from then on."""
    k = Kalshi(monkeypatch, asks=((91, 50),))
    first = _pos(limit=93, n=1)
    r = run(ct._manage_position(first, cfg, "paper"))
    assert (r["status"], r["avg_entry_cents"], r["fees_usd"]) == (
        "filled", 91.0, ct._paper_fee_usd(91.0, 1, "taker"))
    k2 = Kalshi(monkeypatch, asks=((95, 50),))
    waited = _pos(limit=93, n=1, ticker=T + "W")
    assert run(ct._manage_position(waited, cfg, "paper")) is None
    assert _row(waited["id"])["seen_cross_qty"] == 0
    k2.later(asks=((91, 50),))
    r = run(ct._manage_position(waited, cfg, "paper"))
    assert (r["status"], r["avg_entry_cents"], r["fees_usd"]) == ("filled", 93.0, 0.0)


def test_offers_that_leave_and_come_back_count_again(paper, cfg, monkeypatch):
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)
    k.later(asks=((95, 50),))                               # all of it gone
    assert run(ct._manage_position(row, cfg, "paper")) is None
    assert _row(row["id"])["seen_cross_qty"] == 0
    # Six new sellers AT its 93c. (Under it they would have come through the
    # order: the tests of _through and of the trade list, below.)
    k.later(asks=((93, 6), (95, 50)))
    assert run(ct._manage_position(row, cfg, "paper"))["filled_contracts"] == 13


def test_a_failed_read_does_not_make_the_same_offer_new(paper, cfg, monkeypatch):
    """Guard (invariant 11): an unreadable book is not an empty one. Read as
    empty it would forget the 7, and the next good read would fill them again."""
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)
    k.later(bids=None)
    assert run(ct._manage_position(row, cfg, "paper")) is None
    assert _row(row["id"])["seen_cross_qty"] == 7
    k.later(bids=HIGH)
    assert run(ct._manage_position(row, cfg, "paper")) is None
    assert _row(row["id"])["filled_contracts"] == 7


def test_what_it_saw_survives_a_restart(paper, cfg, monkeypatch):
    """Guard: the count is on the row, not only in memory."""
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)
    paper_exchange._consumed.clear()                        # a new process
    k.later()
    assert run(ct._manage_position(row, cfg, "paper")) is None
    assert _row(row["id"])["filled_contracts"] == 7


def test_a_read_of_the_best_price_alone_does_not_forget_the_deeper_ones(paper, cfg, monkeypatch):
    """Guard: a real position's read has one level a side and is remembered for
    2 s. Taken as "the deeper offers left", the next whole read would hand the
    same contracts out a second time."""
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)
    k.later()
    ct._keep_paper_book(T, ct._book_market(90.0, 91.0, latency.engine_now_ms(),
                                           *ct._levels_of_top(k.top(1))))
    assert run(ct._manage_position(row, cfg, "paper")) is None
    assert _row(row["id"])["seen_cross_qty"] == 7
    k.later()
    assert run(ct._manage_position(row, cfg, "paper")) is None
    assert _row(row["id"])["filled_contracts"] == 7


def test_a_resting_bid_fills_at_its_own_price_for_what_crosses_it(paper, cfg, monkeypatch):
    """FAILED before: all 10 filled the moment the ask touched the bid, whatever
    stood there. One contract with one on offer is as it was: at the limit,
    with no fee."""
    cfg["crypto15m_entry_style"] = "maker"
    k = Kalshi(monkeypatch, bids=((89, 30),), asks=((90, 4), (91, 50)))
    pos = _pos(limit=90, n=10)
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["filled_contracts"], r["avg_entry_cents"], r["fees_usd"]) == ("submitted", 4, 90.0, 0.0)
    k.later(asks=((90, 9), (91, 50)))
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["filled_contracts"], r["cost_usd"]) == (9, pytest.approx(8.10))
    one = _pos(limit=90, n=1, ticker=T + "1")
    r = run(ct._manage_position(one, cfg, "paper"))
    assert (r["status"], r["filled_contracts"], r["avg_entry_cents"], r["fees_usd"]) == ("filled", 1, 90.0, 0.0)


def test_two_waiting_paper_orders_do_not_fill_from_the_same_contracts(paper, cfg, monkeypatch):
    """FAILED before: both filled in full from one offer of five."""
    cfg["crypto15m_entry_style"] = "maker"
    Kalshi(monkeypatch, bids=((89, 30),), asks=((90, 5), (91, 50)))
    first, second = _pos(limit=90, n=5), _pos(limit=90, n=5, script_id="a3two")
    assert run(ct._manage_position(first, cfg, "paper"))["status"] == "filled"
    assert run(ct._manage_position(second, cfg, "paper")) is None
    assert _row(second["id"])["filled_contracts"] == 0


def test_what_it_bought_is_the_position_when_the_rest_runs_out(paper, cfg, monkeypatch):
    """FAILED before (there was no part-filled paper row). As for a real order:
    the unfilled rest is cancelled, the 7 are held and settle."""
    cfg["crypto15m_maker_cancel_min"] = 1.0
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)
    with db.get_db() as conn:
        db.update_crypto15m_position(conn, row["id"], close_time=_close(0.5))
    k.later()
    r = run(ct._manage_position(_row(row["id"]), cfg, "paper"))
    assert (r["status"], r["filled_contracts"], r["target_contracts"], r["resolved"]) == ("filled", 7, 20, 0)
    assert "7 of 20" in r["fill_note"]
    with db.get_db() as conn:
        db.update_crypto15m_position(conn, row["id"], close_time=_close(-0.1))
    k.result = "yes"
    r = run(ct._manage_position(_row(row["id"]), cfg, "paper"))
    assert (r["status"], r["exit_reason"], r["settlement_usd"]) == ("settled", "settlement", 7.0)
    assert r["pnl_usd"] == pytest.approx(7.0 - 6.40 - _fee((91.0, 4), (92.0, 3)))


def test_a_part_filled_order_at_the_close_settles_what_it_holds(paper, cfg, monkeypatch):
    """The close comes with the rest still waiting: one pass books it all."""
    k = Kalshi(monkeypatch, asks=THIN, result="no")
    row = _part_filled(k, cfg)
    with db.get_db() as conn:
        db.update_crypto15m_position(conn, row["id"], close_time=_close(-0.1))
    r = run(ct._manage_position(_row(row["id"]), cfg, "paper"))
    assert (r["status"], r["filled_contracts"], r["settlement_usd"]) == ("settled", 7, 0.0)
    assert r["pnl_usd"] == pytest.approx(-6.40 - _fee((91.0, 4), (92.0, 3)))
    nothing = _pos(mins=-0.1)
    r = run(ct._manage_position(nothing, cfg, "paper"))
    assert (r["status"], r["exit_reason"]) == ("canceled", "unfilled_expired")


def test_the_stop_guards_the_part_that_filled(paper, cfg, monkeypatch):
    """FAILED before (no part-filled paper row). A real part-filled entry is
    guarded by its stop while the rest waits (_protect_partial_entry)."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)
    k.later(bids=((70, 50),), asks=((94, 50),))      # nothing more to buy inside 93c
    r = run(ct._manage_position(row, cfg, "paper"))
    assert (r["status"], r["exit_reason"], r["exit_filled_contracts"], r["filled_contracts"]) == (
        "settled", "stop_loss", 7, 7)
    assert r["target_contracts"] == 20
    assert r["pnl_usd"] == pytest.approx(4.90 - 6.40 - _fee((91.0, 4), (92.0, 3)) - _fee((70.0, 7)))


# ───────── no size ───────────────────────────────────────────────────────────

FEED = {"yes_bid_cents": 90.0, "yes_ask_cents": 91.0, "last_cents": 90.0}


def test_a_price_without_a_size_fills_nothing_and_the_row_says_so(paper, cfg, monkeypatch):
    """FAILED before: a Live account's paper runner, deciding on the ticker,
    filled in full on a price with nothing known about the size behind it.
    Now: the socket's own book says how much, else one order book read does,
    and when neither can be had nothing is booked."""
    cfg["crypto15m_order_size"] = 20
    a = Kalshi(monkeypatch, asks=THIN).asset(source="feed")
    k = Kalshi(monkeypatch, bids=None)                      # the order book cannot be read
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: {"ts_ms": time.time() * 1000, **FEED})
    row = run(ct._open_entry(a, cfg, "production", 0.0, paper=True))
    assert (row["status"], row["filled_contracts"]) == ("submitted", 0)
    assert "could not be read with its sizes" in row["fill_note"]
    r = run(ct._manage_position(row, cfg, "production"))    # ticker says 91c; still no size
    assert r is None and _row(row["id"])["filled_contracts"] == 0
    assert k.reads == [100]                                 # it asked for them, once
    # the socket's book arrives: 4 at 91c and 3 at 92c
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: {
        "yes": [[90.0, 40.0]], "no": [[9.0, 4.0], [8.0, 3.0], [6.0, 50.0]]})
    r = run(ct._manage_position(row, cfg, "production"))
    assert (r["status"], r["filled_contracts"]) == ("submitted", 7)
    assert "7 of 20" in r["fill_note"] and k.reads == [100]


def test_a_live_accounts_paper_runner_buys_what_the_sockets_book_shows(paper, cfg, monkeypatch):
    """FAILED before: filled whole on the ticker. No request is made for it."""
    cfg["crypto15m_order_size"] = 20
    a = Kalshi(monkeypatch, asks=THIN).asset(source="feed")
    k = Kalshi(monkeypatch, bids=None)
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: {"ts_ms": time.time() * 1000, **FEED})
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: {
        "yes": [[90.0, 40.0]], "no": [[9.0, 4.0], [8.0, 3.0], [6.0, 50.0]]})
    row = run(ct._open_entry(a, cfg, "production", 0.0, paper=True))
    assert (row["status"], row["filled_contracts"], row["kalshi_env"]) == ("submitted", 7, "production")
    assert k.reads == []


def test_a_paper_runner_on_the_ticker_alone_reads_the_order_book_for_sizes(paper, cfg, monkeypatch):
    """A Live account whose socket has the ticker and no order book: one read
    (the Live pass's own 1 s limit), and the sale is what that book shows."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PRODUCTION)
    asked = []
    k = Kalshi(monkeypatch, bids=((70, 6), (60, 50)), asks=((71, 50),))
    real_top = k._top

    async def _top(ticker, **kw):
        asked.append(kw)
        return await real_top(ticker, **kw)
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", _top)
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: {
        "ts_ms": time.time() * 1000, "yes_bid_cents": 70.0, "yes_ask_cents": 71.0, "last_cents": 70.0})
    pos = _pos("filled", entry=91.0, env="production")
    r = run(ct._manage_position(pos, cfg, "production"))
    assert (r["status"], r["exit_filled_contracts"], r["proceeds_usd"]) == ("exiting", 6, pytest.approx(4.20))
    assert asked == [{"deadline_sec": 1.0, "depth": 100}]
    # and with that read failing too: nothing is sold, and the row says why
    k2 = Kalshi(monkeypatch, bids=None)
    other = _pos("filled", entry=91.0, env="production", ticker=T + "N")
    assert run(ct._manage_position(other, cfg, "production")) is None
    row = _row(other["id"])
    assert (row["status"], row["exit_filled_contracts"] or 0) == ("filled", 0)
    assert "could not be read with its sizes" in row["fill_note"] and k2.page_reads == []


# ───────── sales ─────────────────────────────────────────────────────────────

def _held(n=20, entry=92.05, **kw) -> dict:
    return _pos("filled", n=n, entry=entry, fees_usd=0.1025, **kw)


def test_a_paper_stop_sells_only_to_the_buyers_shown(paper, cfg, monkeypatch):
    """FAILED before: all 20 "sold" at 79c (the 80c bid less the 1c slippage
    setting) to a bid for 6. Now 6 sell at 80c and 5 at 79c, and the other 9
    wait at 79c as the unsold rest of a real stop does."""
    cfg.update({"crypto15m_stop_loss_pct": 0.10, "crypto15m_stop_slippage_cents": 1})
    k = Kalshi(monkeypatch, bids=((80, 6), (79, 5), (70, 30)), asks=((82, 5),))
    pos = _held(cost_usd=18.41)
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["resolved"], r["exit_reason"]) == ("exiting", 0, "stop_loss")
    assert (r["exit_filled_contracts"], r["exit_limit_cents"]) == (11, 79)
    assert r["proceeds_usd"] == pytest.approx(6 * 0.80 + 5 * 0.79)
    assert r["exit_fees_usd"] == pytest.approx(_fee((80.0, 6), (79.0, 5)))
    assert r["pnl_usd"] is None and "11 of 20" in r["fill_note"]
    k.later()                                               # the same buyers: nothing more
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    k.later(bids=((80, 10), (79, 5), (70, 30)))             # 4 new at 80c
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["exit_filled_contracts"]) == ("exiting", 15)
    # the rest was resting at 79c: it sells there, as the resting side, with no fee
    assert r["proceeds_usd"] == pytest.approx(8.75 + 4 * 0.79)
    assert r["exit_fees_usd"] == pytest.approx(_fee((80.0, 6), (79.0, 5)))
    k.later(bids=((78, 500),))                              # nobody at 79c: it is not walked down
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    k.later(bids=((81, 12), (70, 30)))
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["resolved"], r["exit_reason"], r["exit_filled_contracts"]) == (
        "settled", 1, "stop_loss", 20)
    assert r["proceeds_usd"] == pytest.approx(15.86) and r["fill_note"] is None
    assert r["pnl_usd"] == pytest.approx(15.86 - 18.41 - 0.1025 - _fee((80.0, 6), (79.0, 5)))
    assert k.page_reads == []


def test_one_contract_sells_as_it_always_did(paper, cfg, monkeypatch):
    """Guard: the default size, sold whole at the bid in one booking."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    Kalshi(monkeypatch, bids=((70, 1), (60, 9)), asks=((71, 5),))
    pos = _pos("filled", n=1, entry=91.0)
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["resolved"], r["exit_reason"]) == ("settled", 1, "stop_loss")
    assert (r["proceeds_usd"], r["settlement_usd"], r["exit_filled_contracts"]) == (0.70, 0.70, 1)
    assert r["exit_fees_usd"] == ct._paper_fee_usd(70.0, 1, "taker")
    assert r["pnl_usd"] == pytest.approx(0.70 - 0.91 - r["exit_fees_usd"])


def test_the_unsold_rest_settles_at_the_close(paper, cfg, monkeypatch):
    """FAILED before (a paper sale was all or nothing). What was sold keeps its
    price; only the contracts still held are paid the result."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch, bids=((70, 8),), asks=((72, 5),), result="yes")
    pos = _held(cost_usd=18.41)
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["exit_filled_contracts"]) == ("exiting", 8)
    with db.get_db() as conn:
        db.update_crypto15m_position(conn, pos["id"], close_time=_close(-0.1))
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["exit_reason"], r["settlement_usd"], r["proceeds_usd"]) == (
        "settled", "stop_loss", 12.0, pytest.approx(5.60))
    assert r["pnl_usd"] == pytest.approx(5.60 + 12.0 - 18.41 - 0.1025 - _fee((70.0, 8)))


def test_a_take_profit_sells_at_the_bid_and_no_lower(paper, cfg, monkeypatch):
    """FAILED before: all 20 sold at 96c to a bid for 4."""
    cfg.update({"crypto15m_take_profit_cents": 95, "crypto15m_stop_loss_pct": 0.0})
    Kalshi(monkeypatch, bids=((96, 4), (95, 50)), asks=((97, 5),))
    pos = _held(cost_usd=18.41)
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["exit_reason"], r["exit_filled_contracts"], r["exit_limit_cents"]) == (
        "exiting", "take_profit", 4, 96)
    assert r["proceeds_usd"] == pytest.approx(3.84)


def test_a_bid_for_less_than_one_contract_sells_nothing(paper, cfg, monkeypatch):
    cfg["crypto15m_stop_loss_pct"] = 0.10
    Kalshi(monkeypatch, bids=((70, 0.5),), asks=((72, 5),))
    pos = _held(cost_usd=18.41)
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    row = _row(pos["id"])
    assert (row["status"], row["exit_filled_contracts"] or 0, row["exit_reason"]) == ("filled", 0, None)


def test_a_script_sale_sells_what_the_bid_shows_and_never_twice(paper, cfg, monkeypatch):
    """FAILED before: all 10 sold at the 90c bid for 4. A second sale, and the
    15m pass looking at the same book, sell nothing more of it."""
    k = Kalshi(monkeypatch, bids=((90, 4), (89, 50)), asks=((91, 5),))
    pos = _pos("filled", n=10, entry=80.0, strategy="script:a3s", script_id="a3s")
    run(se._paper_script_sell(pos, "paper"))
    row = _row(pos["id"])
    assert (row["status"], row["exit_reason"], row["exit_filled_contracts"]) == ("exiting", "script_exit", 4)
    assert row["proceeds_usd"] == pytest.approx(3.60)
    assert row["exit_fees_usd"] == ct._paper_fee_usd(90.0, 4, "taker")
    run(se._paper_script_sell(pos, "paper"))
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    assert _row(pos["id"])["exit_filled_contracts"] == 4
    k.later(bids=((90, 11), (89, 50)))                      # 7 more buyers at 90c
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["exit_filled_contracts"], r["proceeds_usd"]) == ("settled", 10, pytest.approx(9.0))
    assert r["pnl_usd"] == pytest.approx(9.0 - 8.0 - ct._paper_fee_usd(90.0, 4, "taker"))


def test_three_tasks_at_once_never_sell_more_than_is_held(paper, cfg, monkeypatch):
    """Guard (position_lock): the pass, a fast exit and a script's own sale look
    at one position in the same moment. One of them sells the 6 that are bid
    for; nothing is sold twice."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    Kalshi(monkeypatch, bids=((70, 6),), asks=((72, 5),))
    pos = _pos("filled", n=10, entry=91.0, strategy="script:a3t", script_id="a3t",
               mgmt_config='{"crypto15m_stop_loss_pct": 0.10}')

    async def _all():
        return await asyncio.gather(ct._manage_position(pos, cfg, "paper"), ct.fast_exit(pos, cfg),
                                    se._paper_script_sell(pos, "paper"),
                                    ct._manage_position(pos, cfg, "paper"))
    run(_all())
    row = _row(pos["id"])
    assert (row["status"], row["exit_filled_contracts"]) == ("exiting", 6)
    assert row["proceeds_usd"] == pytest.approx(4.20)
    assert row["exit_fees_usd"] == ct._paper_fee_usd(70.0, 6, "taker")


def test_a_part_sold_paper_row_is_left_to_the_pass(paper, cfg, monkeypatch):
    """Guard: the fast exits chase a REAL resting sell down; the rest of a paper
    one waits at its price and is looked at once a pass."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    Kalshi(monkeypatch, bids=((70, 6),), asks=((72, 5),))
    pos = _held(cost_usd=18.41)
    row = run(ct._manage_position(pos, cfg, "paper"))
    assert row["status"] == "exiting"
    assert ct._fast_exit_due(row, cfg, "paper") is False
    with db.get_db() as conn:
        assert db.crypto15m_exited_tickers(conn, "paper") == {T}     # and it is not bought back


# ───────── the money ─────────────────────────────────────────────────────────

def test_paper_cash_is_what_the_rows_have_moved_at_every_step(paper, cfg, monkeypatch):
    """FAILED before: an open row's fees, and what a part-sold row had already
    been paid, were not in the cash until the row closed (the sold part read as
    having come back at exactly its cost)."""
    cfg.update({"crypto15m_stop_loss_pct": 0.10, "crypto15m_stop_slippage_cents": 1})
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)

    def check():
        r = _row(row["id"])
        assert paper_book.book_cash(1000.0) == pytest.approx(1000.0 + _moved(r), abs=1e-6)
        return r
    assert check()["filled_contracts"] == 7
    for asks in (((91, 4), (92, 3), (93, 5), (94, 50)), ((91, 4), (92, 11), (93, 5), (94, 50))):
        k.later(asks=asks)
        run(ct._manage_position(row, cfg, "paper"))
        check()
    assert check()["status"] == "filled"
    k.later(bids=((80, 6), (79, 5), (70, 30)), asks=((94, 5),))
    run(ct._manage_position(row, cfg, "paper"))
    assert check()["status"] == "exiting"
    k.later(bids=((81, 20), (70, 30)))               # 9 buyers more than it has met
    run(ct._manage_position(row, cfg, "paper"))
    r = check()
    assert (r["status"], r["resolved"]) == ("settled", 1)
    # bought 4@91 3@92 13@93, sold 6@80 5@79 9@79; fees 3.84c in and 12.53c out
    assert r["pnl_usd"] == pytest.approx(_moved(r)) == pytest.approx(15.86 - 18.49 - 0.0384 - 0.1253)
    assert paper_book.book_cash(1000.0) == pytest.approx(1000.0 - 2.7937, abs=1e-4)


def test_a_live_accounts_paper_rows_are_not_the_paper_accounts_money(paper, monkeypatch):
    """Guard: scoped 'production', they never were part of the paper cash."""
    _pos("exiting", env="production", filled_contracts=10, cost_usd=9.0, fees_usd=0.05,
         exit_filled_contracts=4, proceeds_usd=2.8, exit_fees_usd=0.06)
    assert paper_book.book_cash(1000.0) == pytest.approx(1000.0)


# ───────── old data ──────────────────────────────────────────────────────────

def test_rows_from_before_the_new_columns_keep_working(paper, cfg, monkeypatch):
    """A database made by an older version: the migration adds the columns as
    NULL, and an order that was waiting in it fills by the new rule."""
    pos = _pos(n=3)
    con = sqlite3.connect(str(db.db_path()))
    for col in ("seen_cross_qty", "exit_seen_qty", "fill_note"):
        con.execute(f"ALTER TABLE crypto15m_positions DROP COLUMN {col}")
    con.commit()
    cols = {r[1] for r in con.execute("PRAGMA table_info(crypto15m_positions)")}
    con.close()
    assert "seen_cross_qty" not in cols
    db.init_db()
    row = _row(pos["id"])
    assert (row["seen_cross_qty"], row["exit_seen_qty"], row["fill_note"]) == (None, None, None)
    Kalshi(monkeypatch, asks=((91, 2), (95, 9)))
    r = run(ct._manage_position(row, cfg, "paper"))
    assert (r["status"], r["filled_contracts"], r["seen_cross_qty"]) == ("submitted", 2, 2)
    assert ct._pos_to_js(r)["fillNote"] == r["fill_note"] and "2 of 3" in r["fill_note"]


# ───────── the whole pass ────────────────────────────────────────────────────

class _Exchange:
    """Kalshi's public order book endpoint itself, so kalshi_api's own reader
    and the snapshot run. One book per pass."""

    def __init__(self, monkeypatch, books):
        self.books, self.i, self.calls, self.trade_calls = books, 0, [], []
        close = _close(5)

        async def _client():
            return self

        async def _markets(series_ticker="", **_k):
            row = {"ticker": T, "close_time": close, "yes_bid_dollars": "0.5000",
                   "yes_ask_dollars": "0.5100", "no_ask_dollars": "0.5000",
                   "last_price_dollars": "0.5000", "floor_strike": 3000.0, "status": "active"}
            return ([row] if series_ticker == "KXETH15M" else []), ""

        async def _spots():
            return {"ETH": 3010.0}, "test"

        async def _page(_t):
            raise AssertionError("the market page must not price a paper order")
        monkeypatch.setattr(kalshi_api, "_get_pub_client", _client)
        monkeypatch.setattr(kalshi_api, "fetch_markets", _markets)
        monkeypatch.setattr(kalshi_api, "fetch_market", _page)
        monkeypatch.setattr(crypto15m, "fetch_spots", _spots)

    async def get(self, url, params=None, timeout=None):
        if url.endswith("/markets/trades"):
            self.trade_calls.append(dict(params or {}))
            return httpx.Response(200, json={"trades": [], "cursor": ""}, headers={},
                                  request=httpx.Request("GET", url))
        self.calls.append(dict(params or {}))
        await asyncio.sleep(0.005)
        depth = int((params or {}).get("depth") or 0) or 10_000
        bids, asks = self.books[self.i]
        yes = sorted(bids, reverse=True)[:depth]
        no = sorted(((100 - c, n) for c, n in asks), reverse=True)[:depth]
        body = {"orderbook_fp": {
            "yes_dollars": [[f"{c / 100:.4f}", f"{n:.2f}"] for c, n in reversed(yes)],
            "no_dollars": [[f"{c / 100:.4f}", f"{n:.2f}"] for c, n in reversed(no)]}}
        return httpx.Response(200, json=body, headers={}, request=httpx.Request("GET", url))


def test_twenty_contracts_against_a_thin_book_end_to_end(paper, cfg, monkeypatch):
    """FAILED before: 20 bought at 91c in the first pass and 20 sold at 79c in
    the sixth, with one level read each time. Ten passes of the engine itself
    (crypto15m_trader.run_tick): a part fill, the rest over three later books,
    a stop that sells over three, and the cash right to the cent at each step.
    (The stop fires at 80c on a 92.45c entry; the engine's own snapshot read is
    the only request of each pass.)"""
    low = [(80, 6), (79, 5), (70, 30)]
    ex = _Exchange(monkeypatch, [
        (HIGH, [(91, 4), (92, 3), (94, 50)]),
        (HIGH, [(91, 4), (92, 3), (94, 50)]),
        (HIGH, [(91, 4), (92, 3), (93, 5), (94, 50)]),
        (HIGH, [(91, 4), (92, 10), (93, 5), (94, 50)]),
        (HIGH, [(91, 4), (92, 11), (93, 5), (94, 50)]),
        (low, [(82, 5)]),
        (low, [(82, 5)]),
        ([(80, 10), (79, 5), (70, 30)], [(82, 5)]),
        ([(79, 3), (70, 30)], [(82, 5)]),
        ([(81, 12), (70, 30)], [(82, 5)]),
    ])
    cfg.update({"crypto15m_order_size": 20, "crypto15m_stop_loss_pct": 0.10,
                "crypto15m_stop_slippage_cents": 1, "crypto15m_assets": ["ETH"],
                "crypto15m_max_total_pct": 0.0, "crypto15m_live": True})
    seen = []
    for i in range(len(ex.books)):
        ex.i = i
        monkeypatch.setattr(crypto15m, "_snapshot_cache", {"at": 0.0, "data": None})
        ct._paper_books.clear()
        run(ct.run_tick(cfg, authed=False))
        with db.get_db() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM crypto15m_positions")]
        assert len(rows) == 1
        r = rows[0]
        assert paper_book.book_cash(1000.0) == pytest.approx(1000.0 + _moved(r), abs=1e-6)
        seen.append((r["status"], r["filled_contracts"], r["exit_filled_contracts"] or 0,
                     round(r["cost_usd"], 4), round(r["proceeds_usd"] or 0.0, 4)))
    assert seen == [
        ("submitted", 7, 0, 6.40, 0.0), ("submitted", 7, 0, 6.40, 0.0),
        ("submitted", 12, 0, 11.05, 0.0), ("submitted", 19, 0, 17.56, 0.0),
        ("filled", 20, 0, 18.49, 0.0),
        ("exiting", 20, 11, 18.49, 8.75), ("exiting", 20, 11, 18.49, 8.75),
        ("exiting", 20, 15, 18.49, 11.91), ("exiting", 20, 15, 18.49, 11.91),
        ("settled", 20, 20, 18.49, 15.86)]
    # fees: 4@91c and 3@92c bought as a taker, 6@80c and 5@79c sold as one;
    # everything that filled while resting paid none
    assert (r["fees_usd"], r["exit_fees_usd"]) == (pytest.approx(0.0384), pytest.approx(0.1253))
    assert r["pnl_usd"] == pytest.approx(15.86 - 18.49 - 0.0384 - 0.1253)
    assert paper_book.book_cash(1000.0) == pytest.approx(997.2063, abs=1e-4)
    assert ex.calls == [{"depth": 100}] * 10             # one book read a pass, the snapshot's own
    # and the market's trades, while the other side stood inside the waiting
    # order's price: at most one read in each of those seven passes (one answer
    # serves two seconds, and these ten passes take less). Nobody had traded.
    assert 1 <= len(ex.trade_calls) <= 7
    assert all(sorted(c) == ["limit", "min_ts", "ticker"] for c in ex.trade_calls)


# ───────── after the review of round four ────────────────────────────────────
# A reviewer who did not write the code ran paper orders against fake books
# and the code before. Each test below is one of the findings.

def test_paper_orders_arriving_on_one_book_share_what_it_shows(paper, cfg, monkeypatch):
    """FAILED before: only WAITING orders looked at what other paper rows had
    taken. Two scripts deciding on one book with 7 contracts on offer bought 7
    each, and a third order a pass later bought the same 7 again."""
    k = Kalshi(monkeypatch, asks=THIN)
    a = k.asset()
    want = {"side": "up", "price": "ask", "size": 20}            # limit 92c: 4@91 and 3@92 cross
    one = run(se._place_intent({"id": "a3x"}, a, dict(want), cfg, "paper", paper=True))
    two = run(se._place_intent({"id": "a3y"}, a, dict(want), cfg, "paper", paper=True))
    assert (one["filled_contracts"], two["filled_contracts"] or 0) == (7, 0)
    assert two["status"] == "submitted"
    # a third order, a pass later, on the offers that are still on screen
    k.later()
    cfg["crypto15m_order_size"] = 20
    three = run(ct._open_entry(k.asset(), cfg, "paper", 0.0, paper=True))
    assert (three["status"], three["filled_contracts"] or 0) == ("submitted", 0)
    # two more sellers at 91c: one of the waiting orders gets them, once
    time.sleep(0.005)
    k.later(asks=((91, 6), (92, 3), (94, 50)))
    got = [(run(ct._manage_position(r, cfg, "paper")) or _row(r["id"]))["filled_contracts"] or 0
           for r in (two, one, three)]
    assert got == [2, 7, 0]                                       # 9 bought of the 9 ever shown


def test_paper_sales_into_one_book_share_its_buyers(paper, cfg, monkeypatch):
    """FAILED before: a first sale took the bids as they stood, whoever had
    sold to them already: three rows sold 18 contracts to 6 buyers."""
    cfg.update({"crypto15m_stop_loss_pct": 0.10, "crypto15m_stop_slippage_cents": 0})
    Kalshi(monkeypatch, bids=((80, 6), (70, 30)), asks=((82, 5),))
    a, b = _held(cost_usd=18.41), _held(cost_usd=18.41)
    assert run(ct._manage_position(a, cfg, "paper"))["exit_filled_contracts"] == 6
    assert run(ct._manage_position(b, cfg, "paper")) is None
    row = _row(b["id"])
    assert (row["status"], row["exit_filled_contracts"] or 0) == ("filled", 0)


def test_a_waiting_bid_gets_what_was_sold_under_it_and_no_more(paper, cfg, monkeypatch):
    """A real bid cannot be left standing while somebody sells for less. Two
    failures, one each way. First: a bid for 100 at 90c got only the contracts
    newly on screen by one count, and a fall from 91c to 80c bought 12 of the
    100. Then (FAILED before this rule): the whole rest was booked the moment
    the price went under it, 97 contracts where 7 stood there and 40 had been
    sold. It gets the 7 and the 40, as Kalshi's own trade list has them."""
    cfg["crypto15m_entry_style"] = "maker"
    k = Kalshi(monkeypatch, bids=((89, 30),), asks=((91, 50),))
    pos = _pos(limit=90, n=100)
    assert run(ct._manage_position(pos, cfg, "paper")) is None          # 91c: nothing crosses
    k.later(bids=((88, 30),), asks=((90, 3), (91, 50)))
    r = run(ct._manage_position(pos, cfg, "paper"))                      # AT its price: the 3 shown
    assert (r["status"], r["filled_contracts"]) == ("submitted", 3)
    k.traded(86, 40, "no")                                               # 40 sold at 86c
    k.later(bids=((84, 30),), asks=((85, 5), (86, 2)))                   # and 7 stand under it
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["filled_contracts"], r["fees_usd"]) == ("submitted", 50, 0.0)
    assert r["cost_usd"] == pytest.approx(45.0) and r["avg_entry_cents"] == pytest.approx(90.0)
    # the same trades and the same offers are not counted again; and somebody
    # BUYING under its price lifted an offer standing there, counted above
    k.traded(86, 30, "yes")
    k.traded(90, 30, "no")                                               # AT its price: the queue
    k.later()
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    assert _row(pos["id"])["filled_contracts"] == 50
    k.traded(84, 200.5, "no")                                            # the fall goes on
    k.later()
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["filled_contracts"], r["fees_usd"], r["fill_note"]) == ("filled", 100, 0.0, None)
    assert r["cost_usd"] == pytest.approx(90.0) and r["avg_entry_cents"] == pytest.approx(90.0)


def test_no_trade_list_no_fill_on_that_look(paper, cfg, monkeypatch):
    """Guard: a list that could not be read is not "nobody sold". Nothing is
    booked for the order on that look, the standing offers neither (they are
    there on the next one), and the next pass asks again."""
    cfg["crypto15m_entry_style"] = "maker"
    k = Kalshi(monkeypatch, bids=((89, 30),), asks=((91, 50),))
    pos = _pos(limit=90, n=100)
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    k.traded(86, 40, "no")
    k.later(bids=((84, 30),), asks=((85, 5), (86, 2)))
    k.trades, sold = None, k.trades
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    assert (_row(pos["id"])["filled_contracts"] or 0) == 0
    k.trades = sold
    k.later()
    monkeypatch.setattr(ct, "_paper_trades_failed_at", 0.0)              # three seconds on
    assert run(ct._manage_position(pos, cfg, "paper"))["filled_contracts"] == 47


@pytest.mark.parametrize("direction,action,limit,yes_cents,taker,counts", [
    ("yes", "buy", 90, 86, "no", True),      # YES sold under our YES bid
    ("yes", "buy", 90, 86, "yes", False),    # YES bought there: an offer was lifted
    ("yes", "buy", 90, 90, "no", False),     # at our price: we are behind the queue
    ("yes", "buy", 90, 93, "no", False),
    ("no", "buy", 30, 74, "yes", True),      # YES bought at 74c = NO sold at 26c
    ("no", "buy", 30, 74, "no", False),
    ("no", "buy", 30, 68, "yes", False),     # NO sold at 32c: over our 30c bid
    ("yes", "sell", 70, 76, "yes", True),    # YES bought over our resting YES sale
    ("yes", "sell", 70, 76, "no", False),
    ("yes", "sell", 70, 70, "yes", False),
    ("no", "sell", 30, 64, "no", True),      # NO bought at 36c, over our 30c sale
    ("no", "sell", 30, 64, "yes", False),
])
def test_which_trades_went_through_a_waiting_order(direction, action, limit, yes_cents, taker, counts):
    row = {"trade_id": "t1", "created_time": "2026-12-25T08:40:39.78Z", "count_fp": "12.50",
           "yes_price_dollars": f"{yes_cents / 100.0:.4f}", "taker_outcome_side": taker}
    ms = ct._trade_ms(row)
    n, cur = ct._count_through([row], (ms - 1, frozenset()), direction, action, limit)
    assert n == (12.5 if counts else 0.0)
    assert cur == (ms, frozenset({"t1"}))
    # counted once: the cursor it gave back leaves the same trade out
    assert ct._count_through([row], cur, direction, action, limit)[0] == 0.0
    # a block trade fills no resting order, and an unreadable row counts as nothing
    assert ct._count_through([dict(row, is_block_trade=True), {"trade_id": "x"}],
                             (ms - 1, frozenset()), direction, action, limit)[0] == 0.0


def test_the_rest_of_a_taker_is_not_run_through_by_the_offers_it_bought(paper, cfg, monkeypatch):
    """The asks a paper order bought on arrival stay on screen under its limit
    (a paper fill takes nothing out of the real book). They are not sellers
    coming through it. Sellers under everything it has met are. FAILED before
    on the last step: the rest of a 93c order saw an ask of 82c, counted 5
    contracts where it had counted 13, and bought nothing."""
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)                             # 4@91c 3@92c bought, 13 wait at 93c
    k.later()
    assert run(ct._manage_position(row, cfg, "paper")) is None
    k.later(asks=((91, 4), (92, 9), (94, 50)))             # six more at 92c: by the count
    assert run(ct._manage_position(row, cfg, "paper"))["filled_contracts"] == 13
    k.traded(85, 2, "no")                                  # two sold on the way down
    k.later(bids=((80, 50),), asks=((82, 5), (94, 50)))    # under the 91c it met
    r = run(ct._manage_position(row, cfg, "paper"))
    assert (r["status"], r["filled_contracts"]) == ("filled", 20)
    assert r["cost_usd"] == pytest.approx(6.40 + 13 * 0.93)
    assert r["fees_usd"] == pytest.approx(_fee((91.0, 4), (92.0, 3)))     # the rest rested: no fee
    # and on the very next look after it arrived: what it met then is remembered
    k2 = Kalshi(monkeypatch, asks=THIN)
    cfg["crypto15m_order_size"] = 20
    late = run(ct._open_entry(k2.asset(ticker=T + "L"), cfg, "paper", 0.0, paper=True))
    assert late["filled_contracts"] == 7
    time.sleep(0.005)
    k2.later(bids=((80, 50),), asks=((82, 2), (94, 50)))
    assert run(ct._manage_position(late, cfg, "paper"))["filled_contracts"] == 9
    k2.traded(81, 11, "no")
    k2.later()
    assert run(ct._manage_position(late, cfg, "paper"))["filled_contracts"] == 20


def test_after_a_restart_a_waiting_order_is_not_filled_whole_on_its_first_look(paper, cfg, monkeypatch):
    """Guard: what an order has met is kept in memory. A new process sees the
    offers the order already bought standing under its limit; it must not take
    them for sellers who came through it."""
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)
    k.traded(90, 5, "no")                                   # sold before the restart
    ct._paper_met.clear()                                   # a new process
    ct._paper_trade_cursor.clear()
    monkeypatch.setattr(ct, "_STARTED_MS", latency.engine_now_ms() + 1)
    paper_exchange._consumed.clear()
    k.later()
    assert run(ct._manage_position(row, cfg, "paper")) is None
    assert _row(row["id"])["filled_contracts"] == 7
    # which trades it counted before is not known either: it counts from here
    assert k.trade_reads == []
    k.traded(90, 5, "no")
    k.later()
    assert run(ct._manage_position(row, cfg, "paper"))["filled_contracts"] == 12


def test_the_rest_of_a_sale_sells_what_was_bought_over_it(paper, cfg, monkeypatch):
    """FAILED before: the rest of a stop waited at 70c, buyers came back at 75c
    with 2 on screen (8 had been counted), nothing sold, and the 12 rode to the
    close. A real resting sell cannot be left while somebody bids more. And
    (FAILED before this rule) all 12 were then booked on the 2: it sells the 2
    and what Kalshi's trade list shows bought over its price."""
    cfg.update({"crypto15m_stop_loss_pct": 0.10, "crypto15m_stop_slippage_cents": 0})
    k = Kalshi(monkeypatch, bids=((70, 8), (60, 30)), asks=((72, 5),))
    pos = _held(cost_usd=18.41)
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["exit_filled_contracts"], r["exit_limit_cents"]) == ("exiting", 8, 70)
    k.later(bids=((70, 3), (60, 30)))                       # fewer of the same buyers
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    k.later(bids=((75, 2), (60, 30)), asks=((77, 5),))      # buyers over its 70c
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["exit_filled_contracts"]) == ("exiting", 10)
    k.traded(76, 4, "no")                                   # somebody SOLD at 76c: not a buyer
    k.traded(76, 10, "yes")                                 # ten bought over it
    k.later()
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["exit_reason"], r["exit_filled_contracts"]) == ("settled", "stop_loss", 20)
    assert r["proceeds_usd"] == pytest.approx(5.60 + 12 * 0.70)
    assert r["exit_fees_usd"] == pytest.approx(_fee((70.0, 8)))           # the rest rested: no fee
    # and on the very next look after the first sale: the bid it met is remembered
    k2 = Kalshi(monkeypatch, bids=((70, 8), (60, 30)), asks=((72, 5),))
    other = _held(cost_usd=18.41, ticker=T + "L")
    assert run(ct._manage_position(other, cfg, "paper"))["exit_filled_contracts"] == 8
    k2.traded(74, 3, "yes")
    k2.later(bids=((75, 2), (60, 30)), asks=((77, 5),))
    assert run(ct._manage_position(other, cfg, "paper"))["exit_filled_contracts"] == 13


def test_what_a_sale_saw_survives_a_restart(paper, cfg, monkeypatch):
    """Guard (a review took the row's count away and nothing failed): the
    buyers a sale has already sold to are on the row, not only in memory."""
    cfg.update({"crypto15m_stop_loss_pct": 0.10, "crypto15m_stop_slippage_cents": 0})
    k = Kalshi(monkeypatch, bids=((70, 8), (60, 30)), asks=((72, 5),))
    pos = _held(cost_usd=18.41)
    assert run(ct._manage_position(pos, cfg, "paper"))["exit_filled_contracts"] == 8
    paper_exchange._consumed.clear()                        # a new process
    ct._paper_met.clear()
    k.later()
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    assert _row(pos["id"])["exit_filled_contracts"] == 8


def test_the_note_of_a_part_sold_row_is_true_after_the_close(paper, cfg, monkeypatch):
    """FAILED before: a settled row went on saying "the rest waits at 70c until
    it sells or the market closes"."""
    cfg.update({"crypto15m_stop_loss_pct": 0.10, "crypto15m_stop_slippage_cents": 0})
    Kalshi(monkeypatch, bids=((70, 8),), asks=((72, 5),), result="yes")
    pos = _held(cost_usd=18.41)
    assert "The rest waits at 70c" in run(ct._manage_position(pos, cfg, "paper"))["fill_note"]
    with db.get_db() as conn:
        db.update_crypto15m_position(conn, pos["id"], close_time=_close(-0.1))
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["settlement_usd"]) == ("settled", 12.0)
    assert r["fill_note"] == "sold 8 of 20 before the market closed. The rest was held to the close"
    # and a row that was waiting for sizes says nothing once it is booked
    held = _held(cost_usd=18.41, ticker=T + "N", mins=-0.1)
    with db.get_db() as conn:
        db.update_crypto15m_position(conn, held["id"], fill_note=ct._NOTE_NO_SIZE)
    r = run(ct._manage_position(held, cfg, "paper"))
    assert (r["status"], r["fill_note"]) == ("settled", None)


def test_a_bid_of_a_tenth_of_a_cent_can_be_sold_to(paper, cfg, monkeypatch):
    """FAILED before: the sale's price was floored at 1c. These markets quote
    tenths of a cent, and with buyers at 0.1c only (a real XRP book 45 s before
    a close: 14,347 contracts bid there) nothing crossed and nothing sold."""
    cfg.update({"crypto15m_stop_loss_pct": 0.10, "crypto15m_stop_slippage_cents": 0})
    Kalshi(monkeypatch, bids=((0.1, 14347),), asks=((0.2, 500),))
    pos = _held(cost_usd=18.41)
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["exit_reason"], r["exit_filled_contracts"]) == ("settled", "stop_loss", 20)
    assert r["proceeds_usd"] == pytest.approx(20 * 0.001)


def test_a_best_bid_for_less_than_one_contract_does_not_block_the_sale(paper, cfg, monkeypatch):
    """FAILED before: 0.4 of a contract bid at 80c over 50 contracts at 79c.
    At slippage 0 the sale asked 80c, where nothing whole stood, and sold
    nothing pass after pass."""
    cfg.update({"crypto15m_stop_loss_pct": 0.10, "crypto15m_stop_slippage_cents": 0})
    Kalshi(monkeypatch, bids=((80, 0.4), (79, 50)), asks=((82, 5),))
    pos = _held(cost_usd=18.41)
    r = run(ct._manage_position(pos, cfg, "paper"))
    assert (r["status"], r["exit_filled_contracts"], r["proceeds_usd"]) == ("settled", 20, pytest.approx(15.80))
    assert r["exit_fees_usd"] == pytest.approx(_fee((79.0, 20)))


def test_a_read_of_the_best_level_does_not_forget_what_was_taken_deeper():
    """Guard (a review removed the rule and nothing failed): a real position's
    read has one level a side. It says nothing about the levels under it."""
    paper_exchange.note_taken(T, "no", 8.0, 3, 3)           # 3 taken from a NO bid at 8c
    paper_exchange.reconcile_taken(T, "no", [(9.0, 4)], 9.0)        # the best level only
    assert paper_exchange.taken_from(T, "no", 8.0) == 3
    paper_exchange.reconcile_taken(T, "no", [(9.0, 4)], 0.0)        # the whole ladder: that level left
    assert paper_exchange.taken_from(T, "no", 8.0) == 0


def test_an_order_meets_the_book_at_once_only_once(paper, cfg, monkeypatch):
    """Guard (the same review): a part-filled order is never handed to the
    fill-at-once path again, where it would take the book as a new arrival."""
    k = Kalshi(monkeypatch, asks=THIN)
    row = _part_filled(k, cfg)
    paper_exchange._consumed.clear()
    assert ct.paper_cross_at_once(row["id"], k.asset(), "up", 93, 20) is False
    assert _row(row["id"])["filled_contracts"] == 7
