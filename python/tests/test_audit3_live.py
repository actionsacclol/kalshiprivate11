"""Third audit round, Live: real orders and real exits never go by a price that
is old or that nobody quotes.

L1  No new order (real or paper) on Kalshi's cached market list
    (asset quoteSource 'list', about 25 s behind when measured).
L2  A held real position is priced on the live ticker, then the order book,
    and on the cached market page only as the last resort. The page still
    says how a market settled.
L3  One-sided books. "Nobody" (bid 0, ask 1.00, or a field the ticker left
    out) is never a price a real stop or take-profit is judged on.

Kalshi is a fake here and counts every read. Nothing reaches the network.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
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

T = "KXETH15M-A3"


def run(coro):
    return asyncio.run(coro)


def _close(mins: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def live(tmp_path, monkeypatch):
    """A Live account with its own database and nothing remembered."""
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "audit3-live.db")
    db.init_db()
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PRODUCTION)
    monkeypatch.setattr(trader, "get_env", lambda: "production")
    monkeypatch.setattr(trader, "_is_blocked_by_daily_risk", lambda _c, _e: (False, ""))

    async def _bal(_cfg, force=False):
        return 100000, None
    monkeypatch.setattr(trader, "refresh_balance", _bal)
    monkeypatch.setattr(ct, "_paper_books", {})
    monkeypatch.setattr(ct, "_paper_book_failed", {})
    monkeypatch.setattr(ct, "_snapshot_missed_books", {})
    monkeypatch.setattr(ct, "_pair_ask_hist", {})
    monkeypatch.setattr(ct, "_block_reasons", {})
    monkeypatch.setattr(ct, "_fast_next", {})
    monkeypatch.setattr(ct, "_warn_at", {})
    monkeypatch.setattr(se, "_compiled", {})
    monkeypatch.setattr(se, "_lifecycle_primed", False)
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: None)
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: None)
    monkeypatch.setattr(kalshi_ws, "best_bid_cents", lambda _t, _s: None)


@pytest.fixture
def cfg():
    c = merge_with_defaults({})
    c.update({"kalshi_env": "production", "crypto15m_enabled": True, "crypto15m_live": True,
              "crypto15m_entry_style": "taker", "crypto15m_indicator_detect": False,
              "start_bankroll_usd": 1000.0})
    return c


class Kalshi:
    """One market the four ways Kalshi shows it. feed / book / page are
    (yes bid, yes ask) in cents, None for a side nobody quotes; a whole source
    None = it cannot be read. `full` is the full order book _place_exit reads
    ("same" = what `book` says, None = unreadable). `form` is how the ticker
    writes an empty side: "zero" (0 / 100, as REST does) or "none" (left out)."""

    def __init__(self, monkeypatch, *, feed=None, book=None, page=None, full="same",
                 form="zero", result="", status=None):
        self.feed, self.book, self.page, self.form = feed, book, page, form
        self.full = book if full == "same" else full
        self.result, self.status = result, status
        self.reads, self.orders, self.deadlines = [], [], []
        # what the ticker says the last trade was; how long a book read and a
        # page read take; a book that answers once per market and then never
        self.last, self.top_wait, self.page_wait, self.book_once = 50.0, 0.005, 0.0, False
        self.flying = self.most_flying = 0      # book reads under way at one time
        monkeypatch.setattr(kalshi_ws, "ticker_quote", self._ticker)
        monkeypatch.setattr(kalshi_api, "fetch_top_of_book", self._top)
        monkeypatch.setattr(kalshi_api, "fetch_market", self._market)
        monkeypatch.setattr(kalshi_api, "get_orderbook", self._full)
        monkeypatch.setattr(kalshi_api, "place_limit_order", self._place)
        monkeypatch.setattr(kalshi_api, "find_order_by_client_id", self._none)
        monkeypatch.setattr(kalshi_api, "cancel_order", self._none)
        monkeypatch.setattr(kalshi_api, "get_order", self._resting)

    def _ticker(self, _ticker):
        if self.feed is None:
            return None
        bid, ask = self.feed
        if self.form == "zero":
            bid, ask = (0.0 if bid is None else bid), (100.0 if ask is None else ask)
        return {"ts_ms": time.time() * 1000, "yes_bid_cents": bid, "yes_ask_cents": ask,
                "last_cents": self.last}

    async def _top(self, ticker, **kw):
        again = ("top", ticker) in self.reads
        self.reads.append(("top", ticker))
        self.deadlines.append(kw.get("deadline_sec"))
        self.flying += 1
        self.most_flying = max(self.most_flying, self.flying)
        try:
            await asyncio.sleep(self.top_wait)
        finally:
            self.flying -= 1
        if self.book is None or (self.book_once and again):
            return None
        bid, ask = self.book
        return {"yes_bid_cents": bid, "yes_ask_cents": ask, "yes_bid_size": 50.0,
                "yes_ask_size": 50.0, "read_ms": latency.engine_now_ms()}

    async def _market(self, ticker):
        self.reads.append(("page", ticker))
        if self.page_wait:
            await asyncio.sleep(self.page_wait)
        if self.page is None:
            raise RuntimeError("api down")
        bid, ask = self.page
        return {"ticker": ticker, "result": self.result,
                "status": self.status or ("finalized" if self.result else "active"),
                "yes_bid_dollars": f"{(bid or 0) / 100:.4f}",
                "yes_ask_dollars": f"{(100 if ask is None else ask) / 100:.4f}",
                "last_price_dollars": "0.5000"}

    async def _full(self, ticker):
        self.reads.append(("full", ticker))
        if self.full is None:
            return {"yes": [], "no": []}
        bid, ask = self.full
        return {"yes": [] if bid is None else [[bid, 50.0]],
                "no": [] if ask is None else [[round(100 - ask, 1), 50.0]]}

    async def _place(self, **kw):
        self.orders.append(kw)
        return {"order": {"order_id": f"K{len(self.orders)}"}}

    async def _none(self, *_a, **_k):
        return None

    async def _resting(self, *_a, **_k):
        return {"order": {"status": "resting", "remaining_count": 10, "fill_count": 0}}

    def asked(self, kind):
        return [t for k, t in self.reads if k == kind]

    def later(self):
        """Seconds later: a remembered book is no longer current."""
        ct._paper_books.clear()
        ct._paper_book_failed.clear()
        ct._snapshot_missed_books.clear()


def _held(*, side="up", entry=50.0, n=10, status="filled", dry_run=False, mins=5.0,
          ticker=T, **over) -> dict:
    row = {"asset": "ETH", "series": "KXETH15M", "ticker": ticker, "side": side,
           "direction": "yes" if side == "up" else "no", "target_contracts": n,
           "entry_limit_cents": int(entry), "client_order_id": f"a3-{uuid.uuid4().hex[:8]}",
           "close_time": _close(mins), "kalshi_env": "production", "status": status,
           "dry_run": dry_run, "confidence": 90.0, "kalshi_order_id": None if dry_run else "K0",
           "sent_ms": latency.engine_now_ms() - 5000}
    if status == "filled":
        row.update({"filled_contracts": n, "avg_entry_cents": entry, "cost_usd": n * entry / 100.0})
    row.update(over)
    with db.get_db() as conn:
        return db.fetch_crypto15m_by_id(conn, db.insert_crypto15m_position(conn, row))


def _row(pid: int) -> dict:
    with db.get_db() as conn:
        return db.fetch_crypto15m_by_id(conn, pid)


def _yes(side: str, bid, ask):
    """The held side's (bid, ask) as the YES (bid, ask) Kalshi quotes."""
    if side == "up":
        return (bid, ask)
    return (None if ask is None else round(100 - ask, 1), None if bid is None else round(100 - bid, 1))


def _source(monkeypatch, source: str, quote, **kw) -> Kalshi:
    """`quote` as the price of a real row, arriving by one of its sources."""
    if source == "feed-zero":
        return Kalshi(monkeypatch, feed=quote, full=quote, **kw)
    if source == "feed-none":       # the book cannot be read, so the ticker stands alone
        return Kalshi(monkeypatch, feed=quote, form="none", full=quote, **kw)
    if source == "book":
        return Kalshi(monkeypatch, book=quote, page=(44.0, 46.0), **kw)
    return Kalshi(monkeypatch, page=quote, full=quote, **kw)


SOURCES = ["feed-zero", "feed-none", "book", "page"]


# ───────── L1: no new order on Kalshi's cached list ──────────────────────────

def _asset(source="list", **over) -> dict:
    a = {"asset": "ETH", "series": "KXETH15M", "spotUsd": 100.0, "open15mUsd": 100.0,
         "deltaUsd": 0.5, "hasMarket": True, "ticker": T, "closeTime": _close(6),
         "minsLeft": 6.0, "upProb": 0.955, "downProb": 0.045, "favorite": "up",
         "favoritePrice": 0.955, "entryCost": 0.96, "yesBid": 0.95, "yesAsk": 0.96,
         "upAsk": 0.96, "downAsk": 0.05, "inWindow": True, "signal": True,
         "openMarketCount": 1, "error": None, "hourUtc": None,
         "quoteSource": source, "quoteMs": latency.engine_now_ms() - 200,
         "modelProb": 0.999, "edgeNetCents": 3.0, "settlePrints": 0}
    a.update(over)
    return a


def _snapshot(monkeypatch, *assets):
    async def snap(_cfg):
        return {"assets": list(assets), "constants": {}, "fetchedAt": "", "spotOk": True,
                "spotSource": "stub"}
    monkeypatch.setattr(crypto15m, "snapshot", snap)


def _paper_rows() -> list:
    with db.get_db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM crypto15m_positions WHERE dry_run=1").fetchall()]


ENTRY_MODES = {
    "favorite": {},
    "rules": {"crypto15m_use_rules": True,
              "crypto15m_rules": [{"field": "favoritePrice", "op": ">=", "value": 0.9}]},
    "model": {"crypto15m_direction_mode": "model", "crypto15m_model_midwindow": True,
              "crypto15m_model_autopause": False},
    "multi-run live": {"crypto15m_runners": [
        {"id": "r1", "name": "R1", "mode": "live", "enabled": True, "coins": ["ETH"], "config": {}}]},
}


@pytest.mark.parametrize("mode", list(ENTRY_MODES))
def test_no_new_real_15m_order_on_the_list_price(cfg, monkeypatch, mode):
    """FAILED before: with the ticker quiet and the order book unreadable the
    snapshot carried Kalshi's cached list price (about 25 s old) and Live sent
    a real buy on it, by every strategy. Now the coin says why and waits."""
    cfg.update(ENTRY_MODES[mode])
    k = Kalshi(monkeypatch)
    _snapshot(monkeypatch, _asset("list"))
    run(ct.run_tick(cfg, authed=True))
    assert k.orders == []
    assert ct._block_reasons["ETH"] == ct.LIST_PRICE_REASON
    status = run(ct.status(cfg, authed=True))            # where the page reads it
    assert status["blockReasons"] == {"ETH": ct.LIST_PRICE_REASON}
    # guard: the same coin on a price read just now is bought as always
    _snapshot(monkeypatch, _asset("book"))
    run(ct.run_tick(cfg, authed=True))
    assert [(o["action"], o["side"]) for o in k.orders] == [("buy", "yes")]
    assert "ETH" not in ct._block_reasons


def test_a_live_accounts_paper_runner_does_not_decide_on_the_list_price(cfg, monkeypatch):
    """FAILED before: a paper runner in a Live account rested a paper order on
    the list price, and its record then stood for a strategy nobody could run."""
    cfg["crypto15m_runners"] = [
        {"id": "p1", "name": "P1", "mode": "paper", "enabled": True, "coins": ["ETH"], "config": {}}]
    k = Kalshi(monkeypatch)
    _snapshot(monkeypatch, _asset("list"))
    run(ct.run_tick(cfg, authed=True))
    assert _paper_rows() == [] and k.orders == []
    assert ct._block_reasons["ETH"] == ct.LIST_PRICE_REASON
    _snapshot(monkeypatch, _asset("feed"))
    run(ct.run_tick(cfg, authed=True))
    assert len(_paper_rows()) == 1 and k.orders == []


def test_no_pair_leg_on_the_list_price_and_it_stays_out_of_the_dip_history(cfg, monkeypatch):
    """FAILED before: the pairs engine bought a first leg on the list's ask, and
    the list's asks stood in the history a "dip" is measured against."""
    cfg.update({"crypto15m_pairs_enabled": True, "crypto15m_directional_enabled": False})
    k = Kalshi(monkeypatch)
    dip = {"upAsk": 0.45, "downAsk": 0.57, "yesBid": 0.43, "yesAsk": 0.45, "minsLeft": 8.0,
           "modelProb": None, "favorite": "down", "favoritePrice": 0.56, "signal": False}

    def warm():
        ct._pair_ask_hist[T] = {"yes": deque([50.0] * 25, maxlen=45), "no": deque([48.0] * 25, maxlen=45)}
    warm()
    _snapshot(monkeypatch, _asset("list", **dip))
    run(ct.run_tick(cfg, authed=True))
    assert k.orders == []
    assert ct._block_reasons["ETH"] == ct.LIST_PRICE_REASON
    assert list(ct._pair_ask_hist[T]["yes"]) == [50.0] * 25      # 45c was never offered "now"
    warm()
    _snapshot(monkeypatch, _asset("book", **dip))
    run(ct.run_tick(cfg, authed=True))
    assert [(o["side"], o["count"], o["price_cents"]) for o in k.orders] == [("yes", 5, 46)]


COUNTING_BUYER = '''
def decide(ctx):
    state["asked"] = state.get("asked", 0) + 1
    return {"side": "up", "size": 2, "price": "ask", "reason": "a3"}
'''


@pytest.mark.parametrize("paper_mode", [False, True])
def test_a_script_is_not_asked_to_decide_on_the_list_price(cfg, monkeypatch, paper_mode):
    """FAILED before: decide() got the list price as ctx and its real order (or,
    in a Live account's Paper mode, its paper order) went out on it. Now it is
    not asked in that pass, and the market is not counted as tried."""
    cfg.update({"scripts_live_enabled": True, "scripts_paper_mode": paper_mode,
                "crypto15m_enabled": False})
    row = {"id": "a3s", "enabled": 1, "code": COUNTING_BUYER, "trusted": 0,
           "state_json": "{}", "name": "Buyer"}
    monkeypatch.setattr(db, "list_user_scripts", lambda conn: [row])
    k = Kalshi(monkeypatch)
    _snapshot(monkeypatch, _asset("list"))
    run(se.run_tick(cfg, authed=True))
    assert se._compiled["a3s"].state.get("asked") is None
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM crypto15m_positions").fetchone()[0] == 0
    assert k.orders == []
    # the next pass has a price again: asked once, and the order goes out
    _snapshot(monkeypatch, _asset("book"))
    run(se.run_tick(cfg, authed=True))
    assert se._compiled["a3s"].state["asked"] == 1
    if paper_mode:
        assert k.orders == [] and len(_paper_rows()) == 1
    else:
        assert [(o["action"], o["count"], o["price_cents"]) for o in k.orders] == [("buy", 2, 97)]


def test_place_intent_itself_refuses_a_list_price(cfg, monkeypatch):
    """Guard for any caller that gets past run_tick: no row, no order."""
    k = Kalshi(monkeypatch)
    intent = {"side": "up", "size": 2, "price": "ask"}
    assert run(se._place_intent({"id": "a3s"}, _asset("list"), intent, cfg, "production", paper=False)) is None
    assert run(se._place_intent({"id": "a3s"}, _asset("list"), intent, cfg, "production", paper=True)) is None
    assert run(ct._open_entry(_asset("list"), cfg, "production", 1000.0)) is None
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM crypto15m_positions").fetchone()[0] == 0
    assert k.orders == []


def test_a_list_pass_still_manages_what_is_held(cfg, monkeypatch):
    """Guard: the rule is about NEW orders. A held real position's stop does
    not read the snapshot and fires in the same pass."""
    k = Kalshi(monkeypatch, feed=(30.0, 32.0), full=(30.0, 32.0))
    _snapshot(monkeypatch, _asset("list"))
    pos = _held(entry=50.0)
    run(ct.run_tick(cfg, authed=True))
    assert _row(pos["id"])["exit_reason"] == "stop_loss"
    assert [(o["action"], o["price_cents"]) for o in k.orders] == [("sell", 30.0)]


def test_a_replayed_tick_is_not_refused(cfg):
    """Guard: recorded ticks carry no quoteSource (a list price is never
    recorded), so the backtest's should_enter is what it was."""
    a = _asset()
    del a["quoteSource"]
    assert ct.should_enter(a, cfg, has_open=False, open_count=0) == (True, "ok")
    assert ct.should_enter(_asset("list"), cfg, has_open=False, open_count=0) == (False, ct.LIST_PRICE_REASON)


# ───────── L2: ticker, then the order book, then the page ────────────────────

def _stop10(cfg):
    cfg.update({"crypto15m_stop_loss_pct": 0.10, "crypto15m_exit_threshold": 0.0})
    return cfg


def test_a_real_stop_is_judged_on_the_order_book_not_the_page(cfg, monkeypatch):
    """FAILED before: with the ticker quiet the cached page's 80c set off the
    stop of a position the order book still priced at 90c, and it was sold."""
    k = Kalshi(monkeypatch, book=(90.0, 91.0), page=(80.0, 81.0))
    pos = _held(entry=91.0)
    assert run(ct._manage_position(pos, _stop10(cfg), "production")) is None
    assert k.orders == [] and _row(pos["id"])["status"] == "filled"
    assert k.asked("top") == [T] and k.asked("page") == []
    assert k.deadlines == [crypto15m._LIVE_TOP_DEADLINE_SEC]
    # and the other way round: the book has fallen, the page has not caught up
    k.book = k.full = (70.0, 71.0)
    k.page = (90.0, 91.0)
    k.later()
    row = run(ct._manage_position(pos, cfg, "production"))
    assert (row["status"], row["exit_reason"]) == ("exiting", "stop_loss")
    assert [(o["action"], o["count"], o["price_cents"]) for o in k.orders] == [("sell", 10, 70.0)]
    assert k.asked("page") == []


def test_the_pass_reuses_the_book_its_snapshot_read(cfg, monkeypatch):
    """Usually no extra request: the snapshot reads the book of a coin whose
    ticker is quiet, and the stop is judged on that read while it is current."""
    k = Kalshi(monkeypatch, book=(90.0, 91.0), page=(80.0, 81.0))
    ct.note_snapshot_books([{"hasMarket": True, "ticker": T, "quoteSource": "book",
                             "quoteMs": latency.engine_now_ms() - 300, "yesBid": 0.70, "yesAsk": 0.71}])
    pos = _held(entry=91.0)
    row = run(ct._manage_position(pos, _stop10(cfg), "production"))
    assert row["exit_reason"] == "stop_loss"          # the 70c the snapshot read
    assert k.asked("top") == [] and k.asked("page") == []


def test_a_book_the_snapshot_could_not_read_is_not_waited_for_again(cfg, monkeypatch):
    """The snapshot waited its second for this coin's book and got the list
    price. The held real position does not wait the same second again: its
    stop goes to the page at once (FAILED without the note: one more read)."""
    k = Kalshi(monkeypatch, book=None, page=(80.0, 81.0), full=(80.0, 81.0))
    _snapshot(monkeypatch, _asset("list"))
    pos = _held(entry=91.0)
    run(ct.run_tick(_stop10(cfg), authed=True))
    assert k.asked("top") == [] and k.asked("page") == [T]
    assert _row(pos["id"])["exit_reason"] == "stop_loss"
    assert [(o["action"], o["price_cents"]) for o in k.orders] == [("sell", 80.0)]


def test_the_page_is_only_the_last_resort_for_a_price(cfg, monkeypatch):
    """With no ticker and no readable book the page still prices the stop, as
    it did: a late stop is better than none."""
    k = Kalshi(monkeypatch, book=None, page=(80.0, 81.0), full=(80.0, 81.0))
    pos = _held(entry=91.0)
    row = run(ct._manage_position(pos, _stop10(cfg), "production"))
    assert row["exit_reason"] == "stop_loss"
    assert [kind for kind, _t in k.reads] == ["top", "page", "full"]


def test_the_page_still_settles_and_no_price_is_read_after_the_close(cfg, monkeypatch):
    k = Kalshi(monkeypatch, book=(90.0, 91.0), page=(0.0, None), result="yes")
    pos = _held(entry=91.0, mins=-0.2)
    row = run(ct._manage_position(pos, _stop10(cfg), "production"))
    assert (row["status"], row["exit_reason"], row["settlement_usd"]) == ("settled", "settlement", 10.0)
    assert k.asked("top") == [] and k.asked("page") == [T]


def test_nothing_is_judged_after_the_close_on_a_page_that_still_shows_quotes(cfg, monkeypatch):
    """FAILED before: for some seconds after the close the CDN's page still
    says active with the last quotes. A stop was judged on them and a sell
    went to a market that had closed."""
    k = Kalshi(monkeypatch, book=(None, None), page=(30.0, 32.0))
    pos = _held(entry=91.0, mins=-0.2)
    assert run(ct._manage_position(pos, _stop10(cfg), "production")) is None
    assert k.orders == [] and _row(pos["id"])["status"] == "filled"
    assert k.asked("top") == [] and k.asked("page") == [T]     # only asked how it settled


def test_a_ticker_that_leaves_a_side_out_asks_the_order_book(cfg, monkeypatch):
    """A field the ticker left out is not known to be an empty side. The book
    says which; before, the missing ask read as 0."""
    k = Kalshi(monkeypatch, feed=(70.0, None), form="none", book=(88.0, 90.0))
    pos = _held(entry=91.0)
    assert run(ct._manage_position(pos, _stop10(cfg), "production")) is None     # the book: 88c
    assert k.asked("top") == [T] and k.orders == []
    quote = run(ct.real_quote(T))
    assert (quote["source"], quote["yes_bid_dollars"], quote["yes_ask_dollars"]) == ("book", 0.88, 0.90)
    # the book cannot be read: the ticker's one real side is still fresher than the page
    k.book = None
    k.later()
    quote = run(ct.real_quote(T))
    assert (quote["source"], quote["yes_bid_dollars"], quote["yes_ask_dollars"]) == ("feed", 0.70, 1.0)
    # a ticker that says both sides is used as it is, and nothing is asked
    k2 = Kalshi(monkeypatch, feed=(60.0, 62.0), book=(88.0, 90.0))
    assert run(ct.real_quote(T))["source"] == "feed" and k2.reads == []


def test_a_pass_waits_one_second_at_most_and_once_per_market(cfg, monkeypatch):
    """The stop of every other position waits behind this read, so: the Live
    deadline, and a market whose book failed is not asked again in the same
    pass, however long the page then took. Real rows still come first."""
    monkeypatch.setattr(ct, "_PAPER_BOOK_RETRY_SEC", 0.0)      # as if each page read took over a second
    k = Kalshi(monkeypatch, book=None, page=(90.0, 91.0))
    cfg["crypto15m_enabled"] = False                           # no snapshot: only what is held
    paper = _held(entry=91.0, dry_run=True, ticker=T + "P")    # inserted first, handled last
    a, b, c = _held(entry=91.0), _held(entry=91.0), _held(entry=91.0, ticker=T + "2")
    run(ct.run_tick(_stop10(cfg), authed=True))
    real_tops = [t for t in k.asked("top") if t != T + "P"]
    # Sorted: rows made in the same instant come back in either order, and the
    # test failed about one run in three on which market was asked first.
    assert sorted(real_tops) == [T, T + "2"]                   # FAILED without the pass memory: T twice
    assert set(k.deadlines) == {crypto15m._LIVE_TOP_DEADLINE_SEC}
    assert sorted(k.asked("page")) == [T, T, T + "2"]
    assert k.reads.index(("top", T + "P")) > max(i for i, r in enumerate(k.reads) if r[0] == "page")
    assert ct._pass_missed_books is None                       # nothing is carried past the pass
    assert all(_row(p["id"])["status"] == "filled" for p in (paper, a, b, c))


def test_the_stop_on_a_part_filled_entry_reads_the_book_first(cfg, monkeypatch):
    """FAILED before: the page's old 80c cancelled the resting rest of an entry
    and sold the filled part while the book stood at 90c."""
    k = Kalshi(monkeypatch, book=(90.0, 91.0), page=(80.0, 81.0))
    seen = []

    async def _cancel(pos, kid, filled):
        seen.append((kid, filled))
    monkeypatch.setattr(ct, "_cancel_entry_and_finalize", _cancel)
    pos = _held(status="submitted", entry=91.0, kalshi_order_id="K2",
                filled_contracts=4, avg_entry_cents=91.0, cost_usd=3.64)
    run(ct._protect_partial_entry(pos, _stop10(cfg)))
    assert seen == [] and k.asked("top") == [T] and k.asked("page") == []
    k.book = (70.0, 71.0)
    k.later()
    run(ct._protect_partial_entry(pos, cfg))
    assert seen == [("K2", 4)] and k.asked("page") == []
    # neither ticker nor book: the page, as before
    k.book = None
    k.later()
    run(ct._protect_partial_entry(pos, cfg))
    assert seen == [("K2", 4), ("K2", 4)] and k.asked("page") == [T]


SELLER = '''
def manage(position, ctx):
    return {"action": "sell"}
'''


def test_a_scripts_real_sale_is_priced_from_the_book_not_the_page(cfg, monkeypatch):
    """FAILED before: with the ticker quiet, the fallback price of a script's
    real sale came from the cached page (here 80c against a 60c book)."""
    k = Kalshi(monkeypatch, book=(60.0, 62.0), page=(80.0, 81.0), full=None)
    pos = _held(entry=50.0, script_id="a3s", strategy="script:a3s",
                mgmt_config=se._SCRIPT_MGMT_SNAPSHOT)
    mod = se.script_sandbox.CompiledScript("a3s", SELLER, trusted=False)
    run(se._manage_pass({"id": "a3s", "enabled": 1}, mod, cfg, "production", {T: _asset("book")}, {}))
    assert k.asked("page") == []
    # the full book could not be read, so 2c under the middle of the top that was: 61 - 2
    assert [(o["action"], o["count"], o["price_cents"]) for o in k.orders] == [("sell", 10, 59.0)]
    assert _row(pos["id"])["exit_reason"] == "script_exit"


def test_a_sale_is_never_priced_when_nobody_quotes(cfg, monkeypatch):
    """FAILED before: with no bid in the book and no price in the quote the
    limit came out as 0 - 2c, floored to 0.1c, and a real position rested for
    sale at a tenth of a cent. Now nothing is sent and the row stays held."""
    k = Kalshi(monkeypatch, book=(None, None))
    pos = _held(entry=50.0, side="down")
    for market in (None, {}, ct._book_market(None, None, 1),
                   {"yes_bid_dollars": "0.0000", "yes_ask_dollars": "1.0000", "last_price_dollars": "0.4500"}):
        assert run(ct._place_exit(pos, market, cfg, reason="stop_loss")) is None
    assert k.orders == [] and _row(pos["id"])["status"] == "filled"
    # a script's real sale into an empty book: asked again next pass, nothing sent
    mod = se.script_sandbox.CompiledScript("a3s", SELLER, trusted=False)
    scripted = _held(entry=50.0, ticker=T + "S", script_id="a3s", strategy="script:a3s",
                     mgmt_config=se._SCRIPT_MGMT_SNAPSHOT)
    run(se._manage_pass({"id": "a3s", "enabled": 1}, mod, cfg, "production",
                        {T + "S": _asset("book", ticker=T + "S")}, {}))
    assert k.orders == [] and _row(scripted["id"])["status"] == "filled"


# ───────── L3: one-sided books ───────────────────────────────────────────────

def test_exit_marks_never_take_nobody_for_a_price():
    """(take-profit mark, stop mark) for every shape of quote. FAILED before on
    each line marked: the old numbers are in the comments."""
    def marks(bid, ask, direction, last=None):
        return ct.exit_marks({"yes_bid_dollars": bid, "yes_ask_dollars": ask,
                              "last_price_dollars": last}, direction)
    assert marks(0.60, 0.62, "yes") == (pytest.approx(0.61), 0.60)
    assert marks(0.60, 0.62, "no") == (pytest.approx(0.39), 0.38)
    # nobody offers YES, written as 1.00, as None and as 0 (a market not open yet)
    for ask in (1.0, None, 0.0, "1.0000"):
        assert marks(0.60, ask, "yes") == (0.60, 0.60)           # was 0.80 with 1.00
        assert marks(0.60, ask, "no") == (None, pytest.approx(0.40))   # NO has no bid: was 0.999 / 0.20
    # nobody bids YES
    for bid in (0.0, None, "0.0000"):
        assert marks(bid, 0.30, "yes") == (None, 0.30)           # stop on the ask, no take-profit
        assert marks(bid, 0.30, "no") == (pytest.approx(0.70), 0.70)
    # nobody at all: the last trade is not a quote
    for bid, ask in ((0.0, 1.0), (None, None), ("0.0000", "1.0000"), (0.0, 0.0)):
        assert marks(bid, ask, "yes", last=0.55) == (None, None)      # was 1.00 (take-profit)
        assert marks(bid, ask, "no", last=0.55) == (None, None)       # was 0.00 (stop)
    assert ct.exit_marks(None, "yes") == (None, None) == ct.exit_marks({}, "no")
    # the two helpers under it
    assert ct.side_prob_from_market({"yes_bid_dollars": 0.60, "yes_ask_dollars": 1.0}, "yes") == 0.60
    assert ct._paper_side_bid_cents({"yes_bid_dollars": 0.99, "yes_ask_dollars": None}, "down") is None
    assert ct._paper_side_bid_cents({"yes_bid_dollars": 0.99}, "down") is None      # was 99.9


@pytest.mark.parametrize("source", ["feed-zero", "book", "page"])
@pytest.mark.parametrize("side", ["up", "down"])
def test_a_real_take_profit_is_not_fired_by_an_ask_nobody_makes(cfg, monkeypatch, source, side):
    """FAILED before (UP, ticker and page): a 60c bid with no ask read as 80c,
    the 75c take-profit fired and the position was sold at the 60c bid."""
    cfg["crypto15m_take_profit_cents"] = 75
    k = _source(monkeypatch, source, _yes(side, 60.0, None))
    pos = _held(side=side, entry=50.0)
    assert run(ct._manage_position(pos, cfg, "production")) is None
    assert k.orders == [] and _row(pos["id"])["status"] == "filled"
    # guard: a bid that is really at the target still takes the profit, at the bid
    k2 = _source(monkeypatch, source, _yes(side, 80.0, None))
    k2.later()
    row = run(ct._manage_position(pos, cfg, "production"))
    assert row["exit_reason"] == "take_profit"
    assert [(o["action"], o["price_cents"]) for o in k2.orders] == [("sell", 80.0)]


@pytest.mark.parametrize("source", SOURCES)
def test_a_real_down_stop_fires_when_nobody_bids_and_rests_under_the_ask(cfg, monkeypatch, source):
    """Held DOWN, nobody bids for it, others offer it at 30c: under the 40c
    stop. FAILED before: with the ask left out by the ticker the DOWN bid read
    as 99.9c and the stop could not fire; written as 1.00 it was averaged in
    and the sell rested at 13c, under sellers asking 30c. Now 2c under them."""
    k = _source(monkeypatch, source, _yes("down", None, 30.0))
    pos = _held(side="down", entry=50.0)
    row = run(ct._manage_position(pos, cfg, "production"))
    assert (row["status"], row["exit_reason"], row["exit_limit_cents"]) == ("exiting", "stop_loss", 28.0)
    assert [(o["action"], o["side"], o["count"], o["price_cents"]) for o in k.orders] == [("sell", "no", 10, 28.0)]


@pytest.mark.parametrize("source", SOURCES)
def test_an_up_stop_with_nobody_bidding_is_what_it_was(cfg, monkeypatch, source):
    """Guard: this row of the table was right and has not moved (28c)."""
    k = _source(monkeypatch, source, _yes("up", None, 30.0))
    pos = _held(side="up", entry=50.0)
    row = run(ct._manage_position(pos, cfg, "production"))
    assert (row["exit_reason"], row["exit_limit_cents"]) == ("stop_loss", 28.0)
    assert len(k.orders) == 1


@pytest.mark.parametrize("source", ["feed-zero", "book", "page"])
def test_a_real_down_position_is_not_stopped_at_half_of_what_sellers_ask(cfg, monkeypatch, source):
    """FAILED before: nobody bid for DOWN and sellers asked 70c. The 1.00 was
    averaged in, DOWN read as 35c, the 40c stop fired and a sell rested at 33c:
    the next buyer got for 33c what everyone else offered at 70c."""
    k = _source(monkeypatch, source, _yes("down", None, 70.0))
    pos = _held(side="down", entry=50.0)
    assert run(ct._manage_position(pos, cfg, "production")) is None
    assert k.orders == [] and _row(pos["id"])["status"] == "filled"


@pytest.mark.parametrize("source", ["feed-zero", "book", "page"])
@pytest.mark.parametrize("side", ["up", "down"])
def test_an_empty_book_judges_nothing(cfg, monkeypatch, source, side):
    """FAILED before (ticker and page): with nobody on either side a held UP
    position read as 100c (take-profit, a sell rested at 98c and was then
    followed down to the first bid) and a held DOWN one as 0c (stop, a sell
    rested at 0.1c)."""
    cfg["crypto15m_take_profit_cents"] = 75
    k = _source(monkeypatch, source, (None, None))
    pos = _held(side=side, entry=50.0)
    assert run(ct._manage_position(pos, cfg, "production")) is None
    assert k.orders == [] and _row(pos["id"])["status"] == "filled"
    if source == "book":
        assert k.asked("page") == []      # an empty book is an answer: the page is not asked instead


def test_fast_exits_go_by_the_same_marks(cfg, monkeypatch):
    """FAILED before: an empty ticker quote made a DOWN position's fast exit
    due every second (worth 0c) and an UP one's with a take-profit (100c)."""
    cfg["crypto15m_take_profit_cents"] = 75
    k = Kalshi(monkeypatch, feed=(None, None))
    up, down = _held(side="up"), _held(side="down", ticker=T + "D")
    assert ct.fast_exits_due(cfg) == []
    # Nobody quotes, and the last TRADE was under UP's stop, then over its
    # take-profit and under DOWN's stop. The last trade is not a quote. (With
    # the last trade at 50c, as this fake always had it, this test passed with
    # the fast exits back on the old marks: a review found that.)
    k.last = 30.0
    assert ct.fast_exits_due(cfg) == []
    k.last = 80.0
    assert ct.fast_exits_due(cfg) == []
    Kalshi(monkeypatch, feed=(60.0, None))                      # 60c bid, no ask: not 80c
    assert ct.fast_exits_due(cfg) == []
    Kalshi(monkeypatch, feed=(30.0, 32.0))                      # UP under its stop, DOWN fine
    assert [p["id"] for p in ct.fast_exits_due(cfg)] == [up["id"]]
    Kalshi(monkeypatch, feed=(70.0, None), form="none")         # DOWN: nobody bids, sellers at 30c
    assert [p["id"] for p in ct.fast_exits_due(cfg)] == [down["id"]]


def test_a_stop_with_nobody_bidding_is_one_resting_sell_and_follows_the_first_bid(cfg, monkeypatch):
    """What the engine does when a stop is due and nobody bids: ONE sell rests
    2c under the lowest ask. While nobody bids it is left alone; the first bid
    under it moves it there. The pass and the fast exit never send a second
    sell for the same contracts (position_lock, the row is read again)."""
    k = Kalshi(monkeypatch, feed=(None, 30.0), full=(None, 30.0))
    pos = _held(side="up", entry=50.0)

    async def together():
        await asyncio.gather(ct.fast_exit(pos, cfg), ct._manage_position(pos, cfg, "production"),
                             ct._manage_position(pos, cfg, "production"))
    run(together())
    assert [(o["action"], o["count"], o["price_cents"]) for o in k.orders] == [("sell", 10, 28.0)]
    run(ct._manage_position(pos, cfg, "production"))             # still nobody bids
    assert len(k.orders) == 1 and _row(pos["id"])["exit_limit_cents"] == 28.0

    # a buyer shows at 20c: the old sell is confirmed cancelled, then one new one at the bid
    async def _cancelled(*_a, **_k):
        return {"order": {"status": "canceled", "remaining_count": 0, "fill_count": 0}}
    monkeypatch.setattr(kalshi_api, "get_order", _cancelled)
    k.full = (20.0, 30.0)
    row = run(ct._manage_position(pos, cfg, "production"))
    assert [(o["count"], o["price_cents"]) for o in k.orders] == [(10, 28.0), (10, 20.0)]
    assert (row["status"], row["exit_reason"], row["exit_limit_cents"]) == ("exiting", "stop_loss", 20.0)


# ───────── after the review of round four ────────────────────────────────────
# A reviewer who did not write L1 to L3 measured what they cost and where they
# could fail without a word. Each test below is one of those findings.

MARKETS = [f"{T}-{i}" for i in range(7)]


def test_held_real_books_are_read_together_not_one_after_the_other(cfg, monkeypatch):
    """FAILED before: seven real positions, their tickers quiet and an order
    book request that never answers. Each row waited out its own second before
    the next was looked at: with the 15m switch off the last stop went out
    7.5 s after the pass began (0.46 s before real rows read a book at all).
    Now the seven books are asked at once, before the first row is managed."""
    k = Kalshi(monkeypatch, book=None, page=(80.0, 81.0), full=(80.0, 81.0))
    k.top_wait = 0.1
    cfg["crypto15m_enabled"] = False                 # no snapshot: nothing says "already failed"
    rows = [_held(entry=91.0, ticker=t) for t in MARKETS]
    run(ct.run_tick(_stop10(cfg), authed=True))
    assert sorted(k.asked("top")) == MARKETS          # each market once
    assert k.most_flying == 7                         # one after the other: 1
    last_top = max(i for i, (kind, _t) in enumerate(k.reads) if kind == "top")
    assert last_top < k.reads.index(("page", MARKETS[0]))
    assert set(k.deadlines) == {crypto15m._LIVE_TOP_DEADLINE_SEC}
    # the page is still the last resort, and every stop went out
    assert all(_row(p["id"])["exit_reason"] == "stop_loss" for p in rows)
    assert (ct._pass_missed_books, ct._pass_opened, ct._pass_reads_off) == (None, False, False)


def test_a_book_the_snapshot_missed_stays_missed_for_the_whole_pass(cfg, monkeypatch):
    """FAILED before: "the snapshot could not read this book" was forgotten
    after a second, in the middle of the pass. With page reads of 300 ms, the
    stops of rows five to seven each waited their own second again (last sell
    6.3 s after the pass began, 3.2 s before). Here the note lasts 0.2 s and a
    page takes 0.1 s, so the old code asked for a book from the third row on."""
    monkeypatch.setattr(ct, "_PAPER_BOOK_RETRY_SEC", 0.2)
    k = Kalshi(monkeypatch, book=None, page=(80.0, 81.0), full=(80.0, 81.0))
    k.page_wait = 0.1
    _snapshot(monkeypatch, *[_asset("list", asset=f"C{i}", ticker=t) for i, t in enumerate(MARKETS)])
    rows = [_held(entry=91.0, ticker=t) for t in MARKETS]
    run(ct.run_tick(_stop10(cfg), authed=True))
    assert k.asked("top") == []
    assert sorted(k.asked("page")) == sorted(MARKETS)   # read together: any order
    assert all(_row(p["id"])["exit_reason"] == "stop_loss" for p in rows)


def test_one_more_failed_read_and_no_real_row_waits_again_in_that_pass(cfg, monkeypatch):
    """The books answered when the pass began, and each is too old when its row
    comes up (a pass with many sells takes seconds), so the row asks again. If
    that read fails, Kalshi has stopped answering: the rows behind it do not
    each wait a second to learn the same. FAILED without that rule: 4 + 4
    reads. (Before the review each row read alone: 4.)"""
    monkeypatch.setattr(ct, "_PAPER_BOOK_MAX_AGE_MS", -1.0)     # every remembered book is too old
    k = Kalshi(monkeypatch, book=(90.0, 91.0), page=(90.0, 91.0))
    k.book_once = True                                           # answers once, then never
    cfg["crypto15m_enabled"] = False
    for t in MARKETS[:4]:
        _held(entry=91.0, ticker=t)
    run(ct.run_tick(_stop10(cfg), authed=True))
    assert k.asked("top") == MARKETS[:4] + [MARKETS[0]]
    assert k.asked("page") == MARKETS[:4]
    # the next pass starts again
    k.book_once = False
    k.later()
    run(ct.run_tick(cfg, authed=True))
    assert k.asked("top")[5:] == MARKETS[:4] * 2          # together, then each row its own


def test_a_live_accounts_paper_rows_read_together_and_after_the_real_rows(cfg, monkeypatch):
    """FAILED before: a Live account's paper rows on markets whose socket has
    no order book each read Kalshi in turn, a second each when it hung, and
    the next look at the real rows waited for the sum."""
    k = Kalshi(monkeypatch, book=None, page=(90.0, 91.0))
    k.top_wait = 0.05
    cfg["crypto15m_enabled"] = False
    for i in range(3):
        _held(entry=91.0, dry_run=True, ticker=f"{T}-P{i}")
    _held(entry=91.0)
    run(ct.run_tick(_stop10(cfg), authed=True))
    assert k.most_flying == 3
    assert k.reads.index(("page", T)) < k.reads.index(("top", T + "-P0"))    # real rows first


class _Pub:
    def __init__(self, body):
        self.body = body

    async def get(self, url, params=None, timeout=None):
        return httpx.Response(200, json=self.body, headers={}, request=httpx.Request("GET", url))


def _reader(monkeypatch, body):
    client = _Pub(body)

    async def _get_client():
        return client
    monkeypatch.setattr(kalshi_api, "_get_pub_client", _get_client)
    monkeypatch.setattr(kalshi_api, "_top_parked_until", 0.0)
    return run(kalshi_api.fetch_top_of_book(T))


def test_an_order_book_answer_nobody_can_read_is_not_an_empty_book(monkeypatch):
    """FAILED before: ladders under a name the reader does not know, null
    ladders and levels in another form all came back as "nobody on either
    side". A real row takes that as an answer and judges nothing, so one
    renamed key at Kalshi (it has renamed these before) would have switched
    off every real stop with a quiet ticker, silently. Empty is only what
    Kalshi writes for it: the ladder is there and holds nothing."""
    def prices(body):
        top = _reader(monkeypatch, body)
        return None if top is None else (top["yes_bid_cents"], top["yes_ask_cents"])
    # what Kalshi sends (its public answers, 2026-12-24)
    assert prices({"orderbook_fp": {"yes_dollars": [["0.3000", "5.00"]], "no_dollars": [["0.6800", "4.00"]]}}) == (30.0, 32.0)
    assert prices({"orderbook_fp": {"yes_dollars": [["0.3000", "5.00"]], "no_dollars": []}}) == (30.0, None)
    assert prices({"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}) == (None, None)     # an answer
    assert prices({"orderbook": {"yes": [[30, 5]], "no": None}}) == (30.0, None)               # the older form
    # not an answer
    assert prices({"orderbook_fp": {"yes_levels": [["0.3000", "5.00"]], "no_levels": []}}) is None
    assert prices({"orderbook_fp": {"yes_dollars": None, "no_dollars": None}}) is None
    assert prices({"orderbook": {"yes": None, "no": None}}) is None
    assert prices({"orderbook_fp": {}}) is None
    assert prices({"orderbook_fp": {"yes_dollars": [{"price": "0.30", "count": "5"}], "no_dollars": []}}) is None
    assert prices({"orderbook_fp": {"yes_dollars": "0.3000", "no_dollars": []}}) is None


def test_a_real_stop_survives_an_order_book_in_an_unknown_form(cfg, monkeypatch):
    """The same finding from the position's side: ticker quiet, the book answer
    unreadable, the page at 30c. FAILED before: nothing was judged."""
    k = Kalshi(monkeypatch, page=(30.0, 32.0), full=(30.0, 32.0))
    real_reader = kalshi_api.__dict__["_orderbook_was_read"]
    assert real_reader({"orderbook_fp": {"yes_bids": [], "no_bids": []}}) is False

    async def _top(ticker, **kw):                       # what the reader now says for such a body
        k.reads.append(("top", ticker))
        return None
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", _top)
    pos = _held(entry=50.0)
    row = run(ct._manage_position(pos, cfg, "production"))
    assert row["exit_reason"] == "stop_loss" and [kind for kind, _t in k.reads] == ["top", "page", "full"]


def test_a_book_that_reads_empty_does_not_hide_the_bid_the_ticker_shows(cfg, monkeypatch):
    """FAILED before: the ticker showed a 30c bid (its ask left out) and the
    order book read empty. "Nobody at all" won, nothing was judged, and a
    position under its stop was held; before real rows read the book it was
    sold at 30c. The ticker's one real side is used."""
    k = Kalshi(monkeypatch, feed=(30.0, None), form="none", book=(None, None), full=(30.0, 32.0))
    pos = _held(entry=50.0)
    quote = run(ct.real_quote(T))
    assert (quote["source"], quote["yes_bid_dollars"], quote["yes_ask_dollars"]) == ("feed", 0.30, 1.0)
    k.later()
    row = run(ct._manage_position(pos, cfg, "production"))
    assert row["exit_reason"] == "stop_loss"
    assert [(o["action"], o["count"], o["price_cents"]) for o in k.orders] == [("sell", 10, 30.0)]
    # guard: with the ticker quiet an empty book is still the answer (nothing judged)
    k2 = Kalshi(monkeypatch, book=(None, None), page=(30.0, 32.0))
    k2.later()
    other = _held(entry=50.0, ticker=T + "E")
    assert run(ct._manage_position(other, cfg, "production")) is None and k2.orders == []


def test_a_size_that_is_not_a_number_does_not_end_the_pass(cfg, monkeypatch):
    """FAILED before: the snapshot's sizes are read for paper fills before the
    real positions are managed. An infinite size in ANOTHER coin raised
    OverflowError out of run_tick, and no real stop was looked at for as long
    as that size stood there."""
    k = Kalshi(monkeypatch, feed=(30.0, 32.0), full=(30.0, 32.0))
    _snapshot(monkeypatch, _asset("book", asset="BTC", ticker=T + "X", signal=False, inWindow=False,
                                  yesBidSize=float("inf"), yesAskSize=float("inf")))
    pos = _held(entry=50.0)
    run(ct.run_tick(cfg, authed=True))
    assert _row(pos["id"])["exit_reason"] == "stop_loss"
    assert ("sell", 10, 30.0) in [(o["action"], o["count"], o["price_cents"]) for o in k.orders]
    # one coin's numbers in a form nobody can read do not cost the others their note
    ct.note_snapshot_books([
        {"hasMarket": True, "ticker": T + "Z", "quoteSource": "book", "quoteMs": latency.engine_now_ms(),
         "yesBid": "x", "yesAsk": [0.5]},
        {"hasMarket": True, "ticker": T + "G", "quoteSource": "book", "quoteMs": latency.engine_now_ms(),
         "yesBid": 0.70, "yesAsk": 0.71}])
    assert T + "Z" not in ct._paper_books and ct._paper_books[T + "G"]["yes_bid_dollars"] == 0.70
    # the two readers under it
    assert ct._whole_ladder([[50, float("inf")], [49, float("nan")], [48, "x"], [47, 3], {"p": 1}]) == [(47.0, 3)]
    unknown = ({"yes": None, "no": None}, {})
    assert ct._levels_of_top({"yes_bid_cents": 50, "yes_ask_cents": 52, "cut": {"yes": True},
                              "levels": {"yes": [None], "no": [[1]]}}) == unknown
    # and a real row's own read of such an answer still gives it its price
    k.feed, k.book = None, (88.0, 90.0)

    async def _odd(ticker, **kw):
        return {"yes_bid_cents": 88.0, "yes_ask_cents": 90.0, "read_ms": latency.engine_now_ms(),
                "cut": {"yes": True}, "levels": {"yes": [None], "no": 7}}
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", _odd)
    k.later()
    quote = run(ct.real_quote(T + "Y"))
    assert (quote["source"], quote["yes_bid_dollars"], quote["levels"]) == ("book", 0.88, {"yes": None, "no": None})


def test_a_shared_snapshot_is_dated_by_when_it_was_built(cfg, monkeypatch):
    """FAILED before: a snapshot is shared for 3 s, and "it could not read this
    book" was dated by each time it was handed in. Built 2.5 s ago with the
    book unreadable, it kept a real position off a book that answered again
    (90c): the stop was judged on the page's old 80c and the position sold."""
    k = Kalshi(monkeypatch, book=(90.0, 91.0), page=(80.0, 81.0))
    pos = _held(entry=91.0)
    ct.note_snapshot_books([_asset("list")], latency.engine_now_ms() - 2500)
    assert run(ct._manage_position(pos, _stop10(cfg), "production")) is None
    assert k.asked("top") == [T] and k.asked("page") == [] and k.orders == []
    # guard: built just now, it still spares the row the same second's wait
    k.later()
    ct.note_snapshot_books([_asset("list")], latency.engine_now_ms())
    row = run(ct._manage_position(pos, cfg, "production"))
    assert k.asked("top") == [T] and k.asked("page") == [T]
    assert row["exit_reason"] == "stop_loss"             # the page, the last resort


def test_a_paper_rows_failed_read_does_not_keep_a_real_row_off_the_book(cfg, monkeypatch):
    """FAILED before: one memory of failed reads for both. A Live account's
    paper runner asks for 100 levels; when that read failed, a real position
    in the same market made no read of its own for a second and its stop was
    judged on the page's 80c with the book at 90c."""
    k = Kalshi(monkeypatch, book=None, page=(80.0, 81.0))
    pos = _held(entry=91.0)
    assert run(ct._book_top_market(T)) is None            # the paper row's read fails
    assert run(ct._book_top_market(T)) is None            # and it does not ask again at once
    assert k.asked("top") == [T]
    k.book = (90.0, 91.0)
    assert run(ct._manage_position(pos, _stop10(cfg), "production")) is None
    assert k.asked("top") == [T, T] and k.asked("page") == [] and k.orders == []
    # guard: after a REAL read that failed, neither kind asks again for a second
    k.book = None
    k.later()
    assert run(ct._book_top_market(T, real=True)) is None
    assert run(ct._book_top_market(T, real=True)) is None and run(ct._book_top_market(T)) is None
    assert k.asked("top") == [T, T, T]


def test_a_fast_exit_does_not_wait_for_a_book(cfg, monkeypatch):
    """FAILED before: the ticker showed a 30c bid and left the ask out, so the
    fast exit asked for the order book first; with a request that hung it sold
    1004 ms after the price that called for it (2 ms before real rows read a
    book). A stop due on the bid is due whatever the ask is: it goes at once."""
    k = Kalshi(monkeypatch, feed=(30.0, None), form="none", book=None, full=(30.0, 32.0))
    pos = _held(entry=50.0)
    assert [p["id"] for p in ct.fast_exits_due(cfg)] == [pos["id"]]
    row = run(ct.fast_exit(pos, cfg))
    assert k.asked("top") == []
    assert row["exit_reason"] == "stop_loss"
    assert [(o["action"], o["count"], o["price_cents"]) for o in k.orders] == [("sell", 10, 30.0)]
    # a book already in memory is still what it goes by: 88c there, so no stop
    held = _held(entry=91.0, ticker=T + "C")
    k.feed = (70.0, None)
    ct._keep_paper_book(T + "C", ct._book_market(88.0, 90.0, latency.engine_now_ms()))
    assert run(ct.fast_exit(held, _stop10(cfg))) is None
    assert k.asked("top") == [] and len(k.orders) == 1
    # guard: the 4 s pass still asks the book for a ticker that left a side out
    passed = _held(entry=91.0, ticker=T + "B")
    run(ct._manage_position(passed, cfg, "production"))
    assert k.asked("top") == [T + "B"]
    assert ct._no_book_wait.get() is False


def test_a_real_row_is_never_judged_on_a_remembered_book_over_two_seconds_old(cfg, monkeypatch):
    """No test said so (a review reverted the age check and nothing failed): a
    book remembered 2.5 s ago said 70c, the book now says 90c. The row reads
    again and is not stopped."""
    k = Kalshi(monkeypatch, book=(90.0, 91.0), page=(80.0, 81.0))
    ct._keep_paper_book(T, ct._book_market(70.0, 71.0, latency.engine_now_ms() - 2500))
    pos = _held(entry=91.0)
    assert run(ct._manage_position(pos, _stop10(cfg), "production")) is None
    assert k.asked("top") == [T] and k.orders == []
    # guard: 1.5 s old is current, and is used without a request
    ct._keep_paper_book(T + "N", ct._book_market(70.0, 71.0, latency.engine_now_ms() - 1500))
    fresh = _held(entry=91.0, ticker=T + "N")
    row = run(ct._manage_position(fresh, cfg, "production"))
    assert row["exit_reason"] == "stop_loss" and k.asked("top") == [T]


def test_a_read_outside_the_pass_does_not_touch_the_pass(cfg, monkeypatch):
    """The fast exits and a script's own sale read books from their own tasks
    while a pass is under way. A read of theirs that fails must not put the
    market on the pass's list, nor switch the pass's own reads off (a review
    found the list was shared with them)."""
    k = Kalshi(monkeypatch, book=None, page=(90.0, 91.0))
    monkeypatch.setattr(ct, "_pass_missed_books", set())      # a pass is running, in another task
    monkeypatch.setattr(ct, "_pass_opened", True)
    assert run(ct._book_top_market(T, real=True)) is None
    assert ct._pass_missed_books == set() and ct._pass_reads_off is False
    # and what the pass has given up on does not stop a fast exit's own read
    ct._pass_missed_books.add(T + "F")
    monkeypatch.setattr(ct, "_pass_reads_off", True)
    k.book = (90.0, 91.0)
    assert run(ct._book_top_market(T + "F", real=True)) is not None
