"""Second audit round, Paper: a paper order is booked on Kalshi's order book.

Round one made Paper DECIDE on the order book. It still BOOKED fills, stops,
take-profits and script sales on the single-market page, which Kalshi serves
from a cache (measured 5 to 9c behind the book on 2026-12-24). So here the book
and the page always disagree by 10c, and every booking has to follow the book.

Also here: a script's manage() is not called for a coin with no price in a
pass, and the 3 s limit of kalshi_api.fetch_top_of_book covers the whole read.
"""
from __future__ import annotations

import asyncio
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
import script_engine as se
import trader
from config import merge_with_defaults

T = "KXETH15M-A2"


def run(coro):
    return asyncio.run(coro)


def _close(mins: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def _own_memory(monkeypatch):
    """Tests share tickers: one test's remembered book must not price the next."""
    monkeypatch.setattr(ct, "_paper_books", {}, raising=False)
    monkeypatch.setattr(ct, "_paper_book_failed", {}, raising=False)
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: None)
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: None)
    monkeypatch.setattr(se, "_compiled", {})


@pytest.fixture
def paper(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "audit2-paper.db")
    db.init_db()
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PAPER)
    monkeypatch.setattr(trader, "get_env", lambda: "paper")
    return "paper"


@pytest.fixture
def cfg():
    c = merge_with_defaults({})
    c.update({"kalshi_env": "paper", "crypto15m_enabled": True,
              "crypto15m_entry_style": "taker", "crypto15m_indicator_detect": False})
    return c


class Kalshi:
    """Kalshi's two public reads of one market. `book` is the order book now,
    `page` the cached single-market page: (yes bid, yes ask) in cents, None =
    the read fails. Both count who asked."""

    def __init__(self, monkeypatch, book=(90.0, 91.0), page=(80.0, 81.0), result=""):
        self.book, self.page, self.result = book, page, result
        self.read_ms = None            # None = stamped when it is read
        self.book_reads, self.page_reads = [], []
        monkeypatch.setattr(kalshi_api, "fetch_top_of_book", self._top)
        monkeypatch.setattr(kalshi_api, "fetch_market", self._market)

    async def _top(self, ticker, **_kw):
        self.book_reads.append(ticker)
        await asyncio.sleep(0.01)
        if self.book is None:
            return None
        bid, ask = self.book
        return {"yes_bid_cents": bid, "yes_ask_cents": ask,
                "yes_bid_size": None if bid is None else 50.0,
                "yes_ask_size": None if ask is None else 50.0,
                "read_ms": self.read_ms or latency.engine_now_ms()}

    async def _market(self, ticker):
        self.page_reads.append(ticker)
        if self.page is None:
            raise RuntimeError("api down")
        bid, ask = self.page
        return {"ticker": ticker, "status": "finalized" if self.result else "active",
                "result": self.result, "yes_bid_dollars": f"{bid / 100:.4f}",
                "yes_ask_dollars": f"{ask / 100:.4f}", "last_price_dollars": f"{bid / 100:.4f}"}

    def later(self, book="same"):
        """The next pass, seconds later: a remembered book is no longer current."""
        if book != "same":
            self.book = book
        getattr(ct, "_paper_books", {}).clear()
        getattr(ct, "_paper_book_failed", {}).clear()


def _pos(status="submitted", *, limit=93, side="up", env="paper", dry_run=True,
         mins=5.0, entry=91.0, n=10, ticker=T, **over) -> dict:
    row = {"asset": "ETH", "series": "KXETH15M", "ticker": ticker, "side": side,
           "direction": "yes" if side == "up" else "no", "target_contracts": n,
           "entry_limit_cents": limit, "client_order_id": f"a2-{uuid.uuid4().hex[:8]}",
           "close_time": _close(mins), "kalshi_env": env, "status": status,
           "dry_run": dry_run, "confidence": 90.0,
           # placed five seconds ago, as an order met by a later pass is
           "sent_ms": latency.engine_now_ms() - 5000}
    if status == "filled":
        row.update({"filled_contracts": n, "avg_entry_cents": entry, "cost_usd": n * entry / 100.0})
    row.update(over)
    with db.get_db() as conn:
        return db.fetch_crypto15m_by_id(conn, db.insert_crypto15m_position(conn, row))


def _row(pid: int) -> dict:
    with db.get_db() as conn:
        return db.fetch_crypto15m_by_id(conn, pid)


# ───────── fills ─────────────────────────────────────────────────────────────

def test_a_paper_taker_pays_the_books_ask_not_the_pages(paper, cfg, monkeypatch):
    """FAILED before: filled at the page's 81c while the book offered 91c."""
    k = Kalshi(monkeypatch)
    row = run(ct._manage_position(_pos(limit=93), cfg, "paper"))
    assert (row["status"], row["avg_entry_cents"]) == ("filled", 91.0)
    assert row["cost_usd"] == pytest.approx(9.10)
    assert row["fees_usd"] == ct._paper_fee_usd(91.0, 10, "taker") > 0
    assert k.page_reads == []          # the page priced nothing


def test_a_paper_bid_at_the_best_bid_waits_for_a_seller(paper, cfg, monkeypatch):
    """FAILED before: a 90c bid in a 90/91 book 'filled' at once, with no fee,
    because the cached page still showed an 81c ask."""
    cfg["crypto15m_entry_style"] = "maker"
    k = Kalshi(monkeypatch)
    pos = _pos(limit=90)
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    k.later()
    assert run(ct._manage_position(pos, cfg, "paper")) is None       # still 90/91
    assert _row(pos["id"])["status"] == "submitted"
    k.later(book=(89.0, 90.0))                                       # sold down to our bid
    row = run(ct._manage_position(pos, cfg, "paper"))
    assert (row["status"], row["avg_entry_cents"], row["fees_usd"]) == ("filled", 90.0, 0.0)
    assert k.page_reads == []


def test_an_order_does_not_fill_on_a_book_read_before_it_was_placed(paper, cfg, monkeypatch):
    """FAILED before (filled on the page). The book the entry was decided on is
    kept for the pass; the order itself needs a read that came after it."""
    k = Kalshi(monkeypatch)
    sent = latency.engine_now_ms()
    getattr(ct, "note_snapshot_books", lambda _a: None)([{"hasMarket": True, "ticker": T, "quoteSource": "book",
                             "quoteMs": sent - 300, "yesBid": 0.90, "yesAsk": 0.91}])
    pos = _pos(limit=93, sent_ms=sent)
    k.read_ms = sent - 100             # an answer stamped before the order
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    assert k.book_reads == [T]         # the snapshot's read was too old for it
    k.read_ms = None
    k.later()
    assert run(ct._manage_position(pos, cfg, "paper"))["avg_entry_cents"] == 91.0


def test_nothing_fills_after_the_close(paper, cfg, monkeypatch):
    """FAILED before: the page was read after the close too, and an ask at or
    under the limit there still 'filled' an order nobody could have matched."""
    k = Kalshi(monkeypatch, page=(80.0, 81.0))
    row = run(ct._manage_position(_pos(limit=93, mins=-0.5), cfg, "paper"))
    assert (row["status"], row["exit_reason"], row["filled_contracts"]) == (
        "canceled", "unfilled_expired", 0)
    assert k.book_reads == []


# ───────── stops and take-profits ────────────────────────────────────────────

def test_a_paper_stop_follows_the_book_not_the_page(paper, cfg, monkeypatch):
    """FAILED before: bought at 91c, the page's old 80c bid fired the 10% stop
    while Kalshi's book still bid 90c."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch)
    pos = _pos("filled", entry=91.0)
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    assert _row(pos["id"])["resolved"] == 0
    k.later(book=(70.0, 71.0))
    row = run(ct._manage_position(pos, cfg, "paper"))
    assert (row["exit_reason"], row["proceeds_usd"]) == ("stop_loss", pytest.approx(7.0))
    assert k.page_reads == []


def test_a_paper_take_profit_follows_the_book_not_the_page(paper, cfg, monkeypatch):
    """FAILED before: the page's 96c took profit at a price the book never bid."""
    cfg["crypto15m_take_profit_cents"] = 95
    k = Kalshi(monkeypatch, book=(90.0, 91.0), page=(96.0, 97.0))
    pos = _pos("filled", entry=88.0)
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    k.later(book=(96.0, 97.0))
    row = run(ct._manage_position(pos, cfg, "paper"))
    assert (row["exit_reason"], row["proceeds_usd"]) == ("take_profit", pytest.approx(9.6))
    assert k.page_reads == []


def test_a_down_position_is_sold_at_the_books_no_bid(paper, cfg, monkeypatch):
    """FAILED before (sold on the page). NO bid = 100 - YES ask."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch, book=(69.0, 70.0), page=(10.0, 11.0))
    pos = _pos("filled", side="down", entry=88.0)       # NO bought at 88c, page says 89c
    row = run(ct._manage_position(pos, cfg, "paper"))
    assert (row["exit_reason"], row["proceeds_usd"]) == ("stop_loss", pytest.approx(3.0))
    assert k.page_reads == []


# ───────── no current book: nothing is booked ────────────────────────────────

@pytest.mark.parametrize("book", [None, (None, None)])
def test_without_a_current_book_paper_books_nothing(paper, cfg, monkeypatch, book):
    """FAILED before: with the book unreadable (None) or empty, the page's
    80/81 filled the entry and its 50c stopped the position."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch, book=book, page=(50.0, 51.0))
    resting, held = _pos(limit=93), _pos("filled", entry=91.0, ticker=T + "B")
    assert run(ct._manage_position(resting, cfg, "paper")) is None
    assert run(ct._manage_position(held, cfg, "paper")) is None
    assert _row(resting["id"])["status"] == "submitted" and _row(held["id"])["resolved"] == 0
    assert k.page_reads == []          # no falling back to the page for a price
    # ...and the next pass tries again
    k.later(book=(90.0, 91.0))
    assert run(ct._manage_position(resting, cfg, "paper"))["avg_entry_cents"] == 91.0


def test_an_unfilled_entry_still_expires_without_a_book(paper, cfg, monkeypatch):
    """Guard: cancelling needs no price, so a dead read cannot keep an order alive."""
    cfg["crypto15m_maker_cancel_min"] = 1.0
    Kalshi(monkeypatch, book=None, page=None)
    row = run(ct._manage_position(_pos(limit=93, mins=0.5), cfg, "paper"))
    assert (row["status"], row["exit_reason"]) == ("canceled", "unfilled_expired")


# ───────── one read, shared ──────────────────────────────────────────────────

def _snap_asset(bid, ask, *, source="book", age_ms=200.0, ticker=T):
    # yesBidSize / yesAskSize: an asset priced on the order book always carries
    # the contracts at its best prices (crypto15m._asset_snapshot). This helper
    # left them out, and since round four a paper order trades only with
    # contracts it can see (tests/test_audit3_paper.py), so it filled nothing.
    return {"asset": "ETH", "series": "KXETH15M", "ticker": ticker, "hasMarket": True,
            "closeTime": _close(5), "minsLeft": 5.0, "yesBid": bid, "yesAsk": ask,
            "upAsk": ask, "downAsk": round(1 - bid, 4), "favorite": "up",
            "favoritePrice": bid, "entryCost": ask, "inWindow": True, "signal": False,
            "error": None, "quoteSource": source,
            "yesBidSize": 50.0, "yesAskSize": 50.0,
            "quoteMs": latency.engine_now_ms() - age_ms}


def _pass_with(monkeypatch, cfg, asset):
    async def _snap(_cfg):
        return {"assets": [asset]}
    monkeypatch.setattr(crypto15m, "snapshot", _snap)
    cfg["crypto15m_runners"] = []
    return run(ct.run_tick(cfg, authed=False))


def test_a_pass_books_on_the_book_its_snapshot_read(paper, cfg, monkeypatch):
    """FAILED before (stopped on the page's 80c). The snapshot has just read the
    book, so the pass does not ask Kalshi again."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch, book=(90.0, 91.0))
    pos = _pos("filled", entry=91.0)
    rows = _pass_with(monkeypatch, cfg, _snap_asset(0.70, 0.71))
    assert [(r["id"], r["exit_reason"], r["proceeds_usd"]) for r in rows] == [
        (pos["id"], "stop_loss", pytest.approx(7.0))]
    assert k.book_reads == [] and k.page_reads == []


@pytest.mark.parametrize("asset_kw", [{"age_ms": 9000.0}, {"source": "list"}])
def test_an_old_or_listed_snapshot_price_is_not_booked_on(paper, cfg, monkeypatch, asset_kw):
    """FAILED before (stopped on the page). A snapshot price that is not a
    current book (too old, or from Kalshi's cached market list) is not used:
    the position gets one read of its own, here still 90/91, so no stop."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch, book=(90.0, 91.0))
    pos = _pos("filled", entry=91.0)
    assert _pass_with(monkeypatch, cfg, _snap_asset(0.70, 0.71, **asset_kw)) == []
    assert _row(pos["id"])["resolved"] == 0
    assert k.book_reads == [T] and k.page_reads == []


def test_positions_in_one_market_share_one_read(paper, cfg, monkeypatch):
    """FAILED before (no book read at all). A runner's position and a script's
    in the same market, handled at the same moment by two fast exits."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch, book=(70.0, 71.0))
    a, b = _pos("filled", entry=91.0), _pos("filled", entry=90.0)

    async def both():
        return await asyncio.gather(ct._manage_position(a, cfg, "paper"),
                                    ct._manage_position(b, cfg, "paper"))
    assert [r["exit_reason"] for r in run(both())] == ["stop_loss", "stop_loss"]
    assert k.book_reads == [T]


def test_a_failed_read_is_not_repeated_within_a_second(paper, cfg, monkeypatch):
    """FAILED before (no book read at all)."""
    k = Kalshi(monkeypatch, book=None)
    a, b = _pos("filled", entry=91.0), _pos("filled", entry=90.0)
    assert run(ct._manage_position(a, cfg, "paper")) is None
    assert run(ct._manage_position(b, cfg, "paper")) is None
    assert k.book_reads == [T]
    ct._paper_book_failed[T] -= ct._PAPER_BOOK_RETRY_SEC + 0.01
    assert run(ct._manage_position(a, cfg, "paper")) is None
    assert k.book_reads == [T, T]


# ───────── after the close, and Live: as before ──────────────────────────────

def test_settlement_after_the_close_still_comes_from_the_page(paper, cfg, monkeypatch):
    """Guard: the page says how a market settled. No book is read for it."""
    k = Kalshi(monkeypatch, page=(99.0, 100.0), result="yes")
    row = run(ct._manage_position(_pos("filled", entry=91.0, mins=-1.0), cfg, "paper"))
    assert (row["status"], row["exit_reason"]) == ("settled", "settlement")
    assert row["pnl_usd"] == pytest.approx(10.0 - 9.10)
    assert k.book_reads == [] and set(k.page_reads) == {T}


def test_a_real_position_without_the_feed_reads_the_book_before_the_page(paper, cfg, monkeypatch):
    """Round three changed what this pinned. It said "Live unchanged": a REAL
    position whose websocket quote is missing was stopped on the market page
    (80c here) while the order book stood at 90c. Now the book is read first
    and the page is not asked for a price (tests/test_audit3_live.py)."""
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PRODUCTION)
    monkeypatch.setattr(trader, "get_env", lambda: "production")
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch, book=(90.0, 91.0), page=(80.0, 81.0))
    exits = []

    async def _exit(pos, market, cfg, *, reason):
        exits.append((pos["id"], market["yes_bid_dollars"], reason))
    monkeypatch.setattr(ct, "_place_exit", _exit)
    pos = _pos("filled", entry=91.0, env="production", dry_run=False, kalshi_order_id="K1")
    run(ct._manage_position(pos, cfg, "production"))
    assert exits == []                       # 90c at the bid is over the 81.9c stop
    assert k.book_reads == [T] and k.page_reads == []


def test_a_real_partial_fill_without_the_feed_reads_the_book_before_the_page(paper, cfg, monkeypatch):
    """As above, for the stop on the filled part of a resting order: it was
    judged on the page's 80c, and is now judged on the book's 90c."""
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PRODUCTION)
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch, book=(90.0, 91.0), page=(80.0, 81.0))
    seen = []

    async def _cancel(pos, kid, filled):
        seen.append((kid, filled))
    monkeypatch.setattr(ct, "_cancel_entry_and_finalize", _cancel)
    pos = _pos("submitted", env="production", dry_run=False, kalshi_order_id="K2",
               filled_contracts=4, avg_entry_cents=91.0, cost_usd=3.64)
    run(ct._protect_partial_entry(pos, cfg))
    assert seen == []
    assert k.book_reads == [T] and k.page_reads == []


def test_a_live_accounts_paper_runner_keeps_its_feed(paper, cfg, monkeypatch):
    """Guard: a paper runner in a Live account has the live ticker and goes on
    using it; nothing else is read. Since round four it sells only to the
    contracts the socket's own order book shows (a local read), so the socket
    has one here, as a Live account's does; without it the order book is read
    once (tests/test_audit3_paper.py)."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    k = Kalshi(monkeypatch, book=(90.0, 91.0))
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: {
        "ts_ms": time.time() * 1000, "yes_bid_cents": 70.0, "yes_ask_cents": 71.0,
        "last_cents": 70.0})
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: {"yes": [[70.0, 50.0]], "no": [[29.0, 50.0]]})
    pos = _pos("filled", entry=91.0, env="production")
    row = run(ct._manage_position(pos, cfg, "production"))
    assert (row["exit_reason"], row["proceeds_usd"]) == ("stop_loss", pytest.approx(7.0))
    assert k.book_reads == [] and k.page_reads == []


def test_a_live_accounts_paper_runner_without_the_feed_reads_the_book(paper, cfg, monkeypatch):
    """FAILED before: with the socket quiet, its PAPER fill came off the page."""
    k = Kalshi(monkeypatch)
    row = run(ct._manage_position(_pos(limit=93, env="production"), cfg, "production"))
    assert row["avg_entry_cents"] == 91.0 and k.page_reads == []


# ───────── scripts ───────────────────────────────────────────────────────────

TIME_EXIT = '''# krypt-script v1
# name: Time exit
def decide(ctx):
    return None

def manage(position, ctx):
    state["calls"] = state.get("calls", 0) + 1
    if position["minsLeft"] < 1.0:
        return "sell"
    return None
'''

COUNTER = '''# krypt-script v1
# name: Counter
def decide(ctx):
    return None

def manage(position, ctx):
    state["seen"] = [ctx["hasMarket"], position["minsLeft"], position["curBidCents"]]
    return None
'''


def _script_pos(sid="a2s", **kw) -> dict:
    return _pos("filled", **{"entry": 80.0, "strategy": f"script:{sid}", "script_id": sid, **kw})


def test_a_paper_script_sale_is_booked_at_the_books_bid(paper, cfg, monkeypatch):
    """FAILED before: sold at the page's 80c with the book bidding 90c."""
    k = Kalshi(monkeypatch)
    pos = _script_pos()
    run(se._paper_script_sell(pos, "paper"))
    row = _row(pos["id"])
    assert (row["exit_reason"], row["proceeds_usd"]) == ("script_exit", pytest.approx(9.0))
    assert row["exit_fees_usd"] == ct._paper_fee_usd(90.0, 10, "taker")
    assert k.page_reads == []


def test_a_paper_script_sale_without_a_book_books_nothing(paper, cfg, monkeypatch):
    """FAILED before: booked at the page's bid."""
    k = Kalshi(monkeypatch, book=None)
    pos = _script_pos()
    run(se._paper_script_sell(pos, "paper"))
    assert _row(pos["id"])["resolved"] == 0 and k.page_reads == []


def test_a_script_sale_does_not_rebook_what_the_stop_just_sold(paper, cfg, monkeypatch):
    """FAILED before: the script's sale overwrote the stop's booking, because it
    never looked at the row again and held no lock."""
    Kalshi(monkeypatch)
    pos = _script_pos()
    with db.get_db() as conn:
        ct._mark_resolved(conn, pos["id"], status="settled", exit_reason="stop_loss",
                          proceeds_usd=7.0, pnl_usd=-1.0)
    run(se._paper_script_sell(pos, "paper"))       # `pos` is the copy from before
    row = _row(pos["id"])
    assert (row["exit_reason"], row["proceeds_usd"], row["pnl_usd"]) == ("stop_loss", 7.0, -1.0)


def test_a_paper_script_order_is_stamped_and_a_real_one_is_not(paper, cfg, monkeypatch):
    """FAILED before for the paper row (no sent_ms, so it could fill on the book
    it was decided on). The real row is as before: nothing added."""
    async def _place(**kw):
        return {"order": {"order_id": "o1"}}
    monkeypatch.setattr(kalshi_api, "place_limit_order", _place)
    a = _snap_asset(0.90, 0.91)
    intent = {"side": "up", "price": "ask"}
    before = latency.engine_now_ms()
    p = run(se._place_intent({"id": "a2p"}, a, intent, cfg, "paper", paper=True))
    assert p["dry_run"] == 1 and before <= p["sent_ms"] <= latency.engine_now_ms()
    live = run(se._place_intent({"id": "a2l"}, a, intent, cfg, "production", paper=False))
    assert live["dry_run"] == 0 and live["sent_ms"] is None


def test_manage_is_not_called_for_a_coin_with_no_price_this_pass(paper, cfg, monkeypatch):
    """FAILED before: manage() got minsLeft None, raised, and the script was
    switched off for one failed order book read."""
    _script_pos()
    mod = se.script_sandbox.CompiledScript("a2s", TIME_EXIT, trusted=False)
    run(se._manage_pass({"id": "a2s", "enabled": 1}, mod, cfg, "paper", {}, {}))
    assert "calls" not in mod.state


def test_a_pass_without_a_price_never_switches_a_script_off(paper, cfg, monkeypatch):
    """FAILED before: the whole pass, as the engine runs it."""
    cfg["scripts_live_enabled"] = True
    Kalshi(monkeypatch, book=None)
    pos = _script_pos()
    blank = crypto15m._blank_asset({"asset": "ETH", "series": "KXETH15M"}, 3010.0,
                                   "No current price from Kalshi right now.")

    async def _snap(_cfg):
        return {"assets": [blank]}
    disabled = []
    script = {"id": "a2s", "enabled": 1, "code": TIME_EXIT, "trusted": 0,
              "state_json": "{}", "name": "Time exit"}
    monkeypatch.setattr(crypto15m, "snapshot", _snap)
    monkeypatch.setattr(db, "list_user_scripts", lambda conn: [script])
    monkeypatch.setattr(se, "_disable", lambda sid, why: disabled.append((sid, why)))
    run(se.run_tick(cfg, authed=False))
    assert disabled == []
    assert "calls" not in se._compiled["a2s"].state
    assert _row(pos["id"])["resolved"] == 0
    # the price is back: manage() runs again and its time exit can sell
    Kalshi(monkeypatch, book=(90.0, 91.0))
    with db.get_db() as conn:
        db.update_crypto15m_position(conn, pos["id"], close_time=_close(0.5))
    asset = {**_snap_asset(0.90, 0.91), "closeTime": _close(0.5), "minsLeft": 0.5}

    async def _snap2(_cfg):
        return {"assets": [asset]}
    monkeypatch.setattr(crypto15m, "snapshot", _snap2)
    run(se.run_tick(cfg, authed=False))
    assert disabled == [] and se._compiled["a2s"].state["calls"] == 1
    assert _row(pos["id"])["exit_reason"] == "script_exit"


def test_after_the_close_manage_is_not_called_either(paper, cfg, monkeypatch):
    """FAILED before the third round: from the close until the result was booked
    manage() got minsLeft None, the time exit raised on it, and the script was
    switched off after every market it held to the end."""
    _script_pos(mins=-0.5)
    for code in (COUNTER, TIME_EXIT):
        mod = se.script_sandbox.CompiledScript("a2s", code, trusted=False)
        run(se._manage_pass({"id": "a2s", "enabled": 1}, mod, cfg, "paper", {}, {}))
        assert mod.state == {}


# ───────── third round: what the second reviewer found ──────────────────────

def test_a_down_position_is_not_sold_into_a_book_with_no_yes_ask(paper, cfg, monkeypatch):
    """FAILED before: the missing ask read as 0, the NO bid came out as 99.9c,
    and a script's sale of a position nobody would buy booked $9.99."""
    Kalshi(monkeypatch, book=(99.0, None))
    pos = _script_pos(side="down", entry=30.0)
    run(se._paper_script_sell(pos, "paper"))
    assert _row(pos["id"])["resolved"] == 0
    market = run(ct.paper_quote(T))
    assert ct._paper_side_bid_cents(market, "down") is None
    assert ct._paper_side_ask_cents(market, "down") == pytest.approx(1.0)   # NO ask = 100 - 99
    # and the mirror: nobody bids YES, so an UP position has no buyer
    Kalshi(monkeypatch, book=(None, 2.0)).later()
    up = _script_pos(side="up", entry=30.0, ticker=T + "B")
    run(se._paper_script_sell(up, "paper"))
    assert _row(up["id"])["resolved"] == 0
    assert ct._paper_side_bid_cents(run(ct.paper_quote(T + "B")), "up") is None


def test_a_paper_stop_on_a_down_position_fires_when_nobody_offers_yes(paper, cfg, monkeypatch):
    """FAILED before: judged on 99.9c, the stop could not fire. With no YES ask
    the NO side has no bid, which the stop reads as worthless."""
    cfg["crypto15m_stop_loss_pct"] = 0.10
    Kalshi(monkeypatch, book=(99.0, None))
    pos = _pos("filled", side="down", entry=30.0)
    market = run(ct.paper_quote(T))
    assert ct.exec_side_prob(market, "down", ct.side_prob_from_market(market, "no")) < 0.05
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    row = _row(pos["id"])           # the stop fires, and with no bid nothing is sold
    assert (row["status"], row["resolved"], row["exit_reason"], row["proceeds_usd"]) == ("filled", 0, None, None)


def test_a_paper_order_over_the_ask_trades_at_once_at_that_ask(paper, cfg, monkeypatch):
    """FAILED before: it waited a pass and bought at whatever the ask was then
    (86c after a fall, nothing after a rise), where a real order pays 91c now."""
    k = Kalshi(monkeypatch, book=(85.0, 86.0))          # what a later read would say
    a = _snap_asset(0.90, 0.91)
    row = run(ct._open_entry(a, cfg, "paper", 0.0, paper=True))
    assert (row["status"], row["avg_entry_cents"], row["filled_contracts"]) == ("filled", 91.0, row["target_contracts"])
    assert row["fees_usd"] == ct._paper_fee_usd(91.0, row["target_contracts"], "taker") > 0
    assert k.book_reads == [] and k.page_reads == []


def test_a_paper_bid_under_the_ask_still_rests(paper, cfg, monkeypatch):
    cfg["crypto15m_entry_style"] = "maker"
    Kalshi(monkeypatch)
    row = run(ct._open_entry(_snap_asset(0.90, 0.91), cfg, "paper", 0.0, paper=True))
    assert row["status"] == "submitted" and row["entry_limit_cents"] < 91


def test_an_order_decided_on_an_old_price_does_not_trade_at_once(paper, cfg, monkeypatch):
    """Guard: only a price this pass really read fills on the spot."""
    Kalshi(monkeypatch)
    row = run(ct._open_entry(_snap_asset(0.90, 0.91, age_ms=9000.0), cfg, "paper", 0.0, paper=True))
    assert row["status"] == "submitted"


def test_no_order_at_all_on_the_list_price(paper, cfg, monkeypatch):
    """Was the second case of the test above (a paper order on Kalshi's cached
    list price rested instead of filling at once). Since round three nothing
    is ordered on a list price, paper or real (tests/test_audit3_live.py)."""
    Kalshi(monkeypatch)
    assert run(ct._open_entry(_snap_asset(0.90, 0.91, source="list"), cfg, "paper", 0.0, paper=True)) is None
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM crypto15m_positions").fetchone()[0] == 0


def test_a_paper_script_order_at_the_ask_pays_the_ask_and_the_taker_fee(paper, cfg, monkeypatch):
    """FAILED before: it waited a pass and bought at whatever the ask was by
    then, where a real order at the ask pays that ask now."""
    Kalshi(monkeypatch)
    p = run(se._place_intent({"id": "a2p"}, _snap_asset(0.90, 0.91), {"side": "up", "price": "ask"},
                             cfg, "paper", paper=True))
    assert (p["status"], p["entry_limit_cents"], p["avg_entry_cents"]) == ("filled", 92, 91.0)
    assert p["fees_usd"] == ct._paper_fee_usd(91.0, p["filled_contracts"], "taker") > 0
    down = run(se._place_intent({"id": "a2q"}, _snap_asset(0.90, 0.91, ticker=T + "D"),
                                {"side": "down", "price": "ask"}, cfg, "paper", paper=True))
    assert (down["status"], down["avg_entry_cents"]) == ("filled", 10.0)     # NO ask = 100 - 90


def test_real_positions_are_managed_before_paper_ones(paper, cfg, monkeypatch):
    """FAILED before: rows went in table order, and each paper row in front of a
    real one could wait 3 s for an order book."""
    order = []

    async def _manage(pos, _cfg, _env):
        order.append("paper" if pos["dry_run"] else "real")
    monkeypatch.setattr(ct, "_manage_position", _manage)
    cfg["crypto15m_enabled"] = False
    for dry in (True, True, False, True, False):
        _pos("filled", dry_run=dry, ticker=f"{T}-{len(order)}-{uuid.uuid4().hex[:4]}")
    run(ct.run_tick(cfg, authed=False))
    assert order == ["real", "real", "paper", "paper", "paper"]


def test_the_live_pass_waits_one_second_for_a_book_and_paper_three(monkeypatch):
    """FAILED before: Live waited as long as Paper, and its stops come after."""
    asked = []

    async def _top(ticker, **kw):
        asked.append(kw)
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", _top)
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PRODUCTION)
    run(crypto15m._read_top(T))
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PAPER)
    run(crypto15m._read_top(T))
    assert asked == [{"deadline_sec": 1.0}, {}]
    assert crypto15m._LIVE_TOP_DEADLINE_SEC < kalshi_api._TOP_DEADLINE_SEC


# ───────── the order book read has one deadline ──────────────────────────────

class _SlowPub:
    """Kalshi answering in `after` seconds, whatever timeout it was given: what
    an answer that dribbles in piece by piece does to httpx's own timeout."""

    def __init__(self, after):
        self.after, self.cancelled = after, False

    async def get(self, url, params=None, timeout=None):
        try:
            await asyncio.sleep(self.after)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        body = {"orderbook_fp": {"yes_dollars": [["0.4400", "10.00"]],
                                 "no_dollars": [["0.5500", "7.00"]]}}
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))


def _slow_kalshi(monkeypatch, after):
    client = _SlowPub(after)

    async def _get_client():
        return client
    monkeypatch.setattr(kalshi_api, "_get_pub_client", _get_client)
    monkeypatch.setattr(kalshi_api, "_top_parked_until", 0.0)
    monkeypatch.setattr(kalshi_api, "NET_STATS", {})
    monkeypatch.setattr(kalshi_api, "_TOP_DEADLINE_SEC", 0.2, raising=False)
    return client


def test_a_late_order_book_answer_is_dropped_and_counted_as_failed(monkeypatch):
    """FAILED before: the answer was waited for (15 s against a slow local
    server) and then used as the current price."""
    client = _slow_kalshi(monkeypatch, after=0.8)
    t0 = time.monotonic()
    assert run(kalshi_api.fetch_top_of_book(T)) is None
    assert time.monotonic() - t0 < 0.6
    assert client.cancelled            # nothing is left waiting for the late answer
    (stats,) = kalshi_api.NET_STATS.values()
    assert (stats["calls"], stats["errors"]) == (1, 1)
    assert stats["lastError"].startswith("TimeoutError")


def test_an_order_book_answer_inside_the_deadline_is_used(monkeypatch):
    """Guard."""
    _slow_kalshi(monkeypatch, after=0.01)
    top = run(kalshi_api.fetch_top_of_book(T))
    assert (top["yes_bid_cents"], top["yes_ask_cents"]) == (44.0, 45.0)
    (stats,) = kalshi_api.NET_STATS.values()
    assert (stats["calls"], stats["errors"]) == (1, 0)


# ───────── fourth round: what the third reviewer found ───────────────────────

def test_a_paper_take_profit_does_not_fire_on_a_book_with_no_ask(paper, cfg, monkeypatch):
    """FAILED before (round three's own mistake): "no YES ask" written as 1.00
    was averaged in, a 60c bid read as 80c, and the 75c take-profit sold 10
    contracts bought at 70c at the 60c bid: a loss booked as a take-profit."""
    cfg.update({"crypto15m_take_profit_cents": 75, "crypto15m_stop_loss_pct": 0.0})
    k = Kalshi(monkeypatch, book=(60.0, None))
    pos = _pos("filled", entry=70.0)
    assert run(ct._manage_position(pos, cfg, "paper")) is None
    assert _row(pos["id"])["resolved"] == 0
    script_row = _script_pos(entry=70.0, tp_pct=0.20, ticker=T + "S")     # its own target: 84c
    assert run(ct._manage_position(script_row, cfg, "paper")) is None
    assert _row(script_row["id"])["resolved"] == 0
    # guard: with a real two-sided book over the target it still takes profit
    k.later(book=(76.0, 78.0))
    assert run(ct._manage_position(pos, cfg, "paper"))["exit_reason"] == "take_profit"


@pytest.mark.parametrize("ask", [None, 0.0])
def test_a_feed_with_no_ask_does_not_sell_a_paper_down_position_at_999(paper, cfg, monkeypatch, ask):
    """FAILED before: on the live ticker's path (a Live account's paper runner
    and script Paper mode) a missing ask still read as 0, so the DOWN bid was
    100 - 0 = 99.9c."""
    k = Kalshi(monkeypatch)
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: {
        "ts_ms": time.time() * 1000, "yes_bid_cents": 99.0, "yes_ask_cents": ask, "last_cents": 99.0})
    # The socket's own order book, as a Live account has it beside the ticker:
    # since round four a paper row reads its sizes there, and reads Kalshi's
    # order book itself when the socket has none (tests/test_audit3_paper.py).
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: {"yes": [[99.0, 50.0]], "no": []})
    market = run(ct.paper_quote(T))
    assert ct._paper_side_bid_cents(market, "down") is None
    assert ct._paper_side_bid_cents(market, "up") == 99.0
    pos = _script_pos(side="down", entry=30.0, env="production")
    run(se._paper_script_sell(pos, "production"))
    assert _row(pos["id"])["resolved"] == 0
    cfg["crypto15m_take_profit_cents"] = 90
    runner = _pos("filled", side="down", entry=30.0, env="production", ticker=T + "R")
    assert run(ct._manage_position(runner, cfg, "production")) is None
    assert _row(runner["id"])["resolved"] == 0
    assert k.book_reads == [] and k.page_reads == []


def test_at_once_never_touches_a_real_row_or_one_already_booked(paper, cfg, monkeypatch):
    """Guard: only a paper row that still waits can be filled this way."""
    a = _snap_asset(0.90, 0.91)
    real = _pos(dry_run=False)
    assert ct.paper_cross_at_once(real["id"], a, "up", 93, 10) is False
    assert (_row(real["id"])["status"], _row(real["id"])["filled_contracts"] or 0) == ("submitted", 0)
    done = _pos("filled", entry=80.0)
    assert ct.paper_cross_at_once(done["id"], a, "up", 93, 10) is False
    assert _row(done["id"])["avg_entry_cents"] == 80.0
    # a side nobody offers is no ask, whichever side is bought
    assert ct._paper_side_ask_cents(ct._book_market(60.0, None, 1), "up") is None
    assert ct._paper_side_ask_cents(ct._book_market(None, 40.0, 1), "down") is None
    assert ct._paper_side_ask_cents(ct._book_market(60.0, 61.0, 1), "up") == 61.0


def test_a_live_accounts_paper_row_waits_one_second_for_a_book(paper, cfg, monkeypatch):
    """FAILED before: each paper row of a Live account could hold the pass up
    for 3 s when the feed was down, with real positions checked in that pass."""
    asked = []

    async def _top(ticker, **kw):
        asked.append(kw)
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", _top)
    assert run(ct.paper_quote(T)) is None
    monkeypatch.setattr(ct, "_paper_book_failed", {})
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PRODUCTION)
    assert run(ct.paper_quote(T)) is None
    # depth: in a Live account the reader gives one level unless asked, and a
    # paper row needs the levels its order fills from.
    assert asked == [{}, {"deadline_sec": crypto15m._LIVE_TOP_DEADLINE_SEC,
                          "depth": crypto15m.PAPER_BOOK_DEPTH}]


def test_a_caller_can_shorten_the_order_book_deadline_and_never_lengthen_it(monkeypatch):
    """FAILED before: nothing held the deadline argument to its word."""
    client = _slow_kalshi(monkeypatch, after=0.6)
    monkeypatch.setattr(kalshi_api, "_TOP_DEADLINE_SEC", 5.0)
    t0 = time.monotonic()
    assert run(kalshi_api.fetch_top_of_book(T, deadline_sec=0.15)) is None
    assert time.monotonic() - t0 < 0.5 and client.cancelled
    monkeypatch.setattr(kalshi_api, "_TOP_DEADLINE_SEC", 0.15)
    t0 = time.monotonic()
    assert run(kalshi_api.fetch_top_of_book(T, deadline_sec=30.0)) is None
    assert time.monotonic() - t0 < 0.5


def test_the_snapshot_hands_every_coin_the_reader_with_the_live_deadline(cfg, monkeypatch):
    """FAILED before: nothing noticed when snapshot() went back to the 3 s reader."""
    got = []

    async def _asset(series, spot, _cfg, now, read_top=None, spot_by=1.0):
        got.append(read_top)
        raise RuntimeError("stop here")

    async def _spots():
        return {}, "none"
    monkeypatch.setattr(crypto15m, "_asset_snapshot", _asset)
    monkeypatch.setattr(crypto15m, "fetch_spots", _spots)
    monkeypatch.setattr(crypto15m, "_snapshot_cache", {"at": 0.0, "data": None})
    monkeypatch.setattr(crypto15m.price_tape, "on_snapshot", lambda *a, **k: None)
    run(crypto15m.snapshot(cfg))
    assert len(got) == len(crypto15m.SERIES) and all(r is crypto15m._read_top for r in got)


def test_manage_sees_no_bid_as_none_for_a_down_position_too(paper, cfg, monkeypatch):
    """FAILED before: with nobody offering YES (ask 1.00) a DOWN position's
    curBidCents came out as 0.0 and unrealizedPct as -100%, where the guide,
    the test and an UP position all say None."""
    _script_pos(side="down", entry=30.0)
    mod = se.script_sandbox.CompiledScript("a2s", COUNTER, trusted=False)
    asset = _snap_asset(0.99, 1.0)
    run(se._manage_pass({"id": "a2s", "enabled": 1}, mod, cfg, "paper", {T: asset}, {}))
    assert mod.state["seen"][2] is None
    asset = _snap_asset(0.60, 0.62)
    run(se._manage_pass({"id": "a2s", "enabled": 1}, mod, cfg, "paper", {T: asset}, {}))
    assert mod.state["seen"][2] == 38.0
