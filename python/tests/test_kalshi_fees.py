"""What Kalshi charges, by series (kalshi_fees).

The app had one formula for every market: the taker fee of Kalshi's general
table. Kalshi's own list of series (18,356 on 2026-12-25) says otherwise:
most charge nothing on an order that waits, 160 (the big sports leagues, the
Fed and CPI markets) charge a quarter of the fee on one, 14 charge nothing at
all. These pin that each of those is quoted and booked as Kalshi charges it,
and that a series nobody has read is called an estimate.
"""
from __future__ import annotations

import asyncio
import time

import pytest

import db
import kalshi_api
import kalshi_fees as kf
import paper_exchange
import terminal


def run(c):
    return asyncio.run(c)


NBA = {"ticker": "KXNBAGAME", "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1}
BTC15 = {"ticker": "KXBTC15M", "fee_type": "quadratic", "fee_multiplier": 1}
FREE = {"ticker": "KXBTCY", "fee_type": "quadratic", "fee_multiplier": 0}
HALF = {"ticker": "KXMLBEXTRAS", "fee_type": "quadratic", "fee_multiplier": 0.5}
COMBO = {"ticker": "KXMVECROSSCATEGORY", "fee_type": "quadratic_with_combo_maker_fees", "fee_multiplier": 1}


def _learn(*recs):
    for r in recs:
        kf.note_series(r)


def test_each_kind_of_series_pays_what_kalshi_charges():
    _learn(NBA, BTC15, FREE, HALF, COMBO)
    # 100 contracts at 50c: 0.07 x 100 x 0.5 x 0.5 = $1.75 for an order that trades at once.
    assert kf.fee_usd(50, 100, "KXBTC15M-26DEC251715-15") == 1.75
    assert kf.fee_usd(50, 100, "KXNBAGAME-26DEC25PHILAL-PHI") == 1.75
    # An order that waited: nothing on a plain series, a quarter on the NBA
    # one (43.75c, up to the next cent), half on a combo.
    assert kf.fee_usd(50, 100, "KXBTC15M-26DEC251715-15", maker=True) == 0.0
    assert kf.fee_usd(50, 100, "KXNBAGAME-26DEC25PHILAL-PHI", maker=True) == 0.44
    assert kf.fee_usd(50, 100, "KXMVECROSSCATEGORY-X", maker=True) == 0.88
    # No fee at all, and half of it.
    assert kf.fee_usd(50, 100, "KXBTCY-27") == 0.0 and kf.fee_usd(50, 100, "KXBTCY-27", maker=True) == 0.0
    assert kf.fee_usd(50, 100, "KXMLBEXTRAS-1") == 0.88
    # Rounded UP per order: one contract at 95c pays a whole cent.
    assert kf.fee_usd(95, 1, "KXBTC15M-1") == 0.01
    assert kf.fee_usd(50, 4, "KXBTC15M-1") == 0.07              # exactly 7c, not 8
    assert kf.fee_usd(50, 0, "KXBTC15M-1") == 0.0


def test_a_series_nobody_read_is_the_general_formula_and_says_it_is_an_estimate():
    assert kf.describe("KXNEW-1") == {"known": False, "feeType": None, "multiplier": None,
                                      "restingShare": None, "waived": False}
    assert kf.fee_usd(50, 100, "KXNEW-1") == 1.75                # as the app always charged
    assert kf.fee_usd(50, 100) == 1.75                           # no ticker given at all
    # A waiting order on it: the dearer of the two usual cases, never the full fee.
    assert kf.fee_usd(50, 100, "KXNEW-1", maker=True) == 0.44
    _learn({"ticker": "KXNEW", "fee_type": "quadratic", "fee_multiplier": 1})
    assert kf.describe("KXNEW-1")["known"] is True and kf.describe("KXNEW-1")["restingShare"] == 0.0
    assert kf.fee_usd(50, 100, "KXNEW-1", maker=True) == 0.0


def test_a_record_that_cannot_be_a_fee_teaches_nothing():
    for bad in ({"ticker": "KXA", "fee_type": "flat", "fee_multiplier": 1},      # its table is not in the API
                {"ticker": "KXA", "fee_type": "brand_new", "fee_multiplier": 1},
                {"ticker": "KXA", "fee_type": "quadratic", "fee_multiplier": None},
                {"ticker": "KXA", "fee_type": "quadratic", "fee_multiplier": -1},
                {"ticker": "", "fee_type": "quadratic", "fee_multiplier": 1},
                None, "KXA"):
        kf.note_series(bad)
    assert kf.schedule("KXA-1") is None and kf.describe("KXA-1")["known"] is False


def test_what_was_learned_is_kept_for_a_day():
    _learn(FREE)
    now = time.time()
    assert kf.schedule("KXBTCY-27", now=now + kf.KEEP_SEC - 60) == ("quadratic", 0.0)
    assert kf.schedule("KXBTCY-27", now=now + kf.KEEP_SEC + 60) is None      # Kalshi may have changed it


def test_an_event_can_carry_its_own_fee_and_lose_it_again():
    _learn(BTC15)
    kf.note_event({"event_ticker": "KXBTC15M-26DEC251715", "fee_type_override": "quadratic",
                   "fee_multiplier_override": 0})
    assert kf.fee_usd(50, 100, "KXBTC15M-26DEC251715-15", event="KXBTC15M-26DEC251715") == 0.0
    assert kf.fee_usd(50, 100, "KXBTC15M-26DEC251730-30", event="KXBTC15M-26DEC251730") == 1.75
    kf.note_event({"event_ticker": "KXBTC15M-26DEC251715"})                  # read again without one
    assert kf.fee_usd(50, 100, "KXBTC15M-26DEC251715-15", event="KXBTC15M-26DEC251715") == 1.75


def test_a_waived_fee_is_no_fee_until_the_waiver_ends():
    _learn(BTC15)
    soon = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    past = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
    kf.note_market({"ticker": "KXBTC15M-A", "fee_waiver_expiration_time": soon})
    kf.note_market({"ticker": "KXBTC15M-B", "fee_waiver_expiration_time": past})
    assert kf.fee_usd(50, 100, "KXBTC15M-A") == 0.0 and kf.describe("KXBTC15M-A")["waived"] is True
    assert kf.fee_usd(50, 100, "KXBTC15M-B") == 1.75
    kf.note_market({"ticker": "KXBTC15M-A"})                                  # the record no longer has it
    assert kf.fee_usd(50, 100, "KXBTC15M-A") == 1.75


def test_a_series_is_learned_from_one_small_read_and_any_series_read_teaches(monkeypatch):
    asked = []

    async def pub_get(url, params=None):
        asked.append(url)
        if url.endswith("/series/KXNBAGAME"):
            return {"series": dict(NBA)}
        return None
    monkeypatch.setattr(kalshi_api, "_pub_get", pub_get)
    monkeypatch.setattr(kalshi_api, "_series_cache", {})
    assert run(kf.learn("KXNBAGAME-26DEC25PHILAL-PHI")) == ("quadratic_with_maker_fees", 1.0)
    assert run(kf.learn("KXNBAGAME-26DEC25PHILAL-LAL")) == ("quadratic_with_maker_fees", 1.0)
    assert len(asked) == 1                                       # known: not asked again
    # A read that fails is not an error and is not repeated at once.
    assert run(kf.learn("KXGONE-1")) is None and run(kf.learn("KXGONE-2")) is None
    assert asked.count(f"{kalshi_api.PUBLIC_BASE}/series/KXGONE") == 1
    # The market page reads the series for its rules: that teaches the fee too.
    kf.reset()
    monkeypatch.setattr(kalshi_api, "_series_cache", {})
    run(kalshi_api.fetch_series("KXNBAGAME"))
    assert kf.schedule("KXNBAGAME-X") == ("quadratic_with_maker_fees", 1.0)


def test_learning_never_raises_and_never_waits_long(monkeypatch):
    async def slow(series):
        await asyncio.sleep(30)
    monkeypatch.setattr(kalshi_api, "fetch_series", slow)
    monkeypatch.setattr(kf, "_LEARN_DEADLINE_SEC", 0.05)
    t0 = time.monotonic()
    assert run(kf.learn("KXSLOW-1")) is None and time.monotonic() - t0 < 2

    async def broken(series):
        raise RuntimeError("offline")
    monkeypatch.setattr(kalshi_api, "fetch_series", broken)
    assert run(kf.learn("KXBROKEN-1")) is None


# ── the ticket ──────────────────────────────────────────────────────────────

CFG = {"terminal_max_contracts": 1000, "terminal_max_notional_usd": 5000.0}


def _preview(ticker, count=100, price=50):
    return terminal.preview({"ticker": ticker, "side": "yes", "action": "buy", "count": count,
                             "priceCents": price}, cfg=CFG, authed=True,
                            market={"status": "active", "minutesToClose": 600.0}, book_snapshot=None,
                            position=None, exchange_status={})


def test_the_ticket_shows_both_fees_and_totals_on_the_dearer_one():
    """FAILED before: the ticket quoted $1.75 for an order that pays $0.44 if
    it waits on an NBA game, nothing if it waits on most markets, and nothing
    either way on KXBTCY."""
    _learn(NBA, BTC15, FREE)
    nba = _preview("KXNBAGAME-26DEC25PHILAL-PHI")
    assert (nba["feeUsd"], nba["feeRestingUsd"], nba["feeKnown"]) == (1.75, 0.44, True)
    assert nba["totalUsd"] == 51.75                              # the caps see the dearer fee
    plain = _preview("KXBTC15M-26DEC251715-15")
    assert (plain["feeUsd"], plain["feeRestingUsd"]) == (1.75, 0.0)
    free = _preview("KXBTCY-27")
    assert (free["feeUsd"], free["feeRestingUsd"], free["totalUsd"]) == (0.0, 0.0, 50.0)
    unknown = _preview("KXNEVERREAD-1")
    assert (unknown["feeUsd"], unknown["feeKnown"]) == (1.75, False)


# ── Paper fills ─────────────────────────────────────────────────────────────

@pytest.fixture
def paper(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "fees.db")
    db.init_db()
    paper_exchange.set_bankroll(1000.0)
    state = {"book": None}

    async def book(ticker):
        return state["book"]
    monkeypatch.setattr(paper_exchange, "_book", book)

    # The sweep asks Kalshi whether a waiting order's market has closed. The
    # tickers below are real ones: left to the network, this test passed while
    # those markets were open and failed the evening they closed (the waiting
    # order was cancelled, correctly).
    async def still_open(tickers):
        return {}
    monkeypatch.setattr(kalshi_api, "fetch_markets_by_tickers", still_open)
    return state


def _book(yes_asks=()):
    # Kalshi's book is bids only: somebody selling YES at 50c is a NO bid at 50c.
    return {"yes": [], "no": [{"priceCents": 100 - p, "contracts": n} for p, n in yes_asks]}


def _place(ticker, price, count=100, coid="c1"):
    return run(paper_exchange.place_order(ticker=ticker, side="yes", action="buy", count=count,
                                          price_cents=price, client_order_id=coid))


def _fees(order):
    o = order.get("order", order)
    return float(o["taker_fees_dollars"]) + float(o["maker_fees_dollars"])


def test_a_paper_order_that_trades_at_once_pays_the_series_taker_fee(paper):
    _learn(NBA, FREE)
    paper["book"] = _book(yes_asks=[(50, 500)])
    assert _fees(_place("KXNBAGAME-26DEC25PHILAL-PHI", 50, coid="a")) == 1.75
    assert _fees(_place("KXBTCY-27", 50, coid="b")) == 0.0


def test_a_paper_order_that_waited_pays_what_a_waiting_order_pays(paper):
    """FAILED before: a waiting Paper order was booked with the full taker
    fee, which Kalshi charges a waiting order on no series at all."""
    _learn(NBA, BTC15)
    for ticker, coid, want in (("KXNBAGAME-26DEC25PHILAL-PHI", "n", 0.44),
                               ("KXBTC15M-26DEC251715-15", "p", 0.0)):
        paper["book"] = _book(yes_asks=[(60, 500)])              # nothing at 50c: it waits
        placed = _place(ticker, 50, coid=coid)
        oid = placed.get("order", placed)["order_id"]
        assert _fees(placed) == 0.0
        paper["book"] = _book(yes_asks=[(50, 500)])              # sellers come down to it
        run(paper_exchange.sweep())
        got = run(paper_exchange.get_order(oid))
        assert float(got.get("order", got)["fill_count_fp"]) == 100.0
        assert _fees(got) == want, (ticker, _fees(got))
