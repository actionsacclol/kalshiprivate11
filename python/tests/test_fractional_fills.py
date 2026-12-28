"""Kalshi trades hundredths of a contract at tenths of a cent or finer.

The app sends whole contracts, but the other side of a trade need not: a
10-lot can be filled 7.46 + 2.54, or 7.46 and then cancelled. Every reader of
a fill, an order or a position rounded both numbers to whole ones:

  * 10 at 95.7c was booked at 96c, and 10 at 99.6c had "no price";
  * 0.46 of a contract was no fill, and no position on the Positions screen;
  * 7.46 contracts for $3.73 read "7 at 53.3c";
  * 10.6 held read 11, and a sell of 11 does not fail on Kalshi: the 0.4 that
    is not there is bought on the other outcome.

These pin that the money is Kalshi's own, and that a whole-contract count is
never above what is held nor below what was sold.
"""
from __future__ import annotations

import asyncio

import pytest

import crypto15m_trader
import kalshi_api
import terminal
import trader


def run(c):
    return asyncio.run(c)


def _fill(count, yes="0.5000", **kw):
    no = f"{1 - float(yes):.4f}"
    return {"order_id": "o1", "count_fp": count, "yes_price_dollars": yes,
            "no_price_dollars": no, "action": "buy", **kw}


def test_a_fill_keeps_kalshis_price_and_count():
    """FAILED before on all four."""
    p = trader._parse_kalshi_fill(_fill("10.00", "0.9570"), default_side="yes")
    assert (p["count"], p["price_cents"]) == (10, 95.7)                 # was 96
    p = trader._parse_kalshi_fill(_fill("10.00", "0.9960"), default_side="yes")
    assert p["price_cents"] == 99.6                                     # was None: skipped
    p = trader._parse_kalshi_fill(_fill("0.46"), default_side="yes")
    assert p["count"] == 0.46                                           # was 0: no fill
    p = trader._parse_kalshi_fill(_fill("7.46"), default_side="yes")
    assert (p["count"], p["price_cents"]) == (7.46, 50)
    # The NO side of the same fill, and a whole count stays an int.
    p = trader._parse_kalshi_fill(_fill("3.00", "0.9570"), default_side="no")
    assert p["price_cents"] == 4.3 and p["count"] == 3 and isinstance(p["count"], int)


def test_a_price_that_is_not_one_stays_unknown():
    for yes in ("0.0000", "1.0000", "1.2000", "abc", ""):
        f = {"count_fp": "5.00", "yes_price_dollars": yes}
        assert trader._parse_kalshi_fill(f, default_side="yes")["price_cents"] is None
    # The old whole-cent fields still read, when the dollars are not there.
    p = trader._parse_kalshi_fill({"count": 4, "yes_price": 37, "no_price": 63}, default_side="no")
    assert (p["count"], p["price_cents"]) == (4, 63)


def test_a_fill_carries_kalshis_own_fee_when_it_states_one():
    assert trader._parse_kalshi_fill(_fill("10.00", fee_cost="0.1800"), "yes")["fee_usd"] == 0.18
    assert trader._parse_kalshi_fill(_fill("10.00"), "yes")["fee_usd"] is None
    assert trader._parse_kalshi_fill(_fill("10.00", fee_cost="x"), "yes")["fee_usd"] is None


def test_whole_contracts_are_never_above_what_is_held_nor_below_what_was_sold():
    assert [trader.whole_held(x) for x in (7.46, 7.56, 0.46, 10, "2.999", None)] == [7, 7, 0, 10, 2, 0]
    assert [trader.whole_sold(x) for x in (3.5, 3.01, 0.46, 10, 0, None)] == [4, 4, 1, 10, 0, 0]
    # Float dust must not move a whole number.
    assert trader.whole_held(0.1 + 0.2 + 2.7) == 3 and trader.whole_sold(0.1 + 0.2 + 2.7) == 3


def test_an_order_filled_in_part_of_a_contract():
    """FAILED before: 7.46 contracts for $3.73 read '7 at 53.3c', and 7.56
    read as 8 contracts held."""
    o = trader._parse_kalshi_order({
        "fill_count_fp": "7.46", "initial_count_fp": "10.00", "remaining_count_fp": "2.54",
        "taker_fill_cost_dollars": "3.7300", "maker_fill_cost_dollars": "0.0000", "status": "resting"})
    assert (o["filled"], o["sold"], o["filled_exact"]) == (7, 8, 7.46)
    assert o["cost_cents"] == 373.0 and o["avg_cents"] == pytest.approx(50.0)
    assert o["remaining"] == 3                                   # 2.54 still waiting is waiting
    o = trader._parse_kalshi_order({"fill_count_fp": "7.56", "taker_fill_cost_dollars": "3.78"})
    assert o["filled"] == 7                                      # was 8: a sell of 8 oversells
    o = trader._parse_kalshi_order({"fill_count_fp": "9.60", "remaining_count_fp": "0.40",
                                    "taker_fill_cost_dollars": "4.80", "status": "resting"})
    assert o["remaining"] == 1                                   # was 0: "nothing left to fill"
    # A whole fill reads exactly as it always did.
    o = trader._parse_kalshi_order({"fill_count_fp": "10.00", "initial_count_fp": "10.00",
                                    "remaining_count_fp": "0.00", "taker_fill_cost_dollars": "9.5700"})
    assert (o["filled"], o["sold"], o["filled_exact"], o["remaining"]) == (10, 10, 10, 0)
    assert o["avg_cents"] == pytest.approx(95.7)
    # The legacy whole-number shape.
    o = trader._parse_kalshi_order({"taker_fill_count": 3, "taker_fill_cost": 150, "place_count": 5,
                                    "remaining_count": 2})
    assert (o["filled"], o["sold"], o["filled_exact"], o["avg_cents"]) == (3, 3, 3, 50)


def test_a_sale_filled_in_part_books_the_cash_that_arrived():
    """FAILED before: 3.5 contracts sold at 60c was booked as 4 x $1 of face
    value less the other side's cost, 50c more than Kalshi paid."""
    parsed = trader._parse_kalshi_order({
        "fill_count_fp": "3.50", "remaining_count_fp": "0.00", "status": "canceled",
        "taker_fill_cost_dollars": "1.4000"})                    # a SELL reports 3.5 x (100 - 60)c
    assert crypto15m_trader._sold(parsed) == 4                   # the row gives up 4, never 3
    assert crypto15m_trader._sold_exact(parsed) - parsed["cost_cents"] / 100.0 == pytest.approx(2.10)
    # A record parsed before this change (no exact count) still works.
    assert crypto15m_trader._sold({"filled": 5}) == 5 and crypto15m_trader._sold_exact({"filled": 5}) == 5.0


def test_a_position_parser_keeps_the_part():
    p = trader._parse_kalshi_position({"position_fp": "-7.46", "market_exposure_dollars": "3.7300",
                                       "fees_paid_dollars": "0.1400"})
    assert (p["side"], p["filled"], p["filled_exact"]) == ("no", 7, 7.46)
    assert p["avg_cents"] == pytest.approx(50.0)                 # was 53.3


# ── the Terminal ────────────────────────────────────────────────────────────

MARK = {"midCents": 60.0, "lastPrice": 60.0, "title": "T"}


def test_the_positions_screen_shows_what_kalshi_holds_and_sizes_sells_from_whole_ones():
    """FAILED before: 10.6 read 11 contracts (so "sell all" sold 11), with the
    cost of 10.6 divided by 11."""
    r = terminal._position_row({"ticker": "KXA-1", "position_fp": "10.60",
                                "market_exposure_dollars": "5.3000"}, MARK)
    assert (r["contracts"], r["contractsExact"]) == (10, 10.6)
    assert r["avgCostCents"] == 50.0 and r["marketValueUsd"] == 6.36 and r["unrealizedUsd"] == 1.06
    assert "0.6 of one cannot be sold" in r["partNote"]
    whole = terminal._position_row({"ticker": "KXA-1", "position_fp": "10.00",
                                    "market_exposure_dollars": "5.0000"}, MARK)
    assert (whole["contracts"], whole["contractsExact"], whole["partNote"]) == (10, None, None)
    assert whole["avgCostCents"] == 50.0 and whole["marketValueUsd"] == 6.0


def test_under_one_contract_is_still_a_position(monkeypatch):
    """FAILED before: 0.46 of a contract was dropped from the list, with its
    cost and its payout."""
    r = terminal._position_row({"ticker": "KXA-1", "position_fp": "-0.46",
                                "market_exposure_dollars": "0.2300"}, MARK)
    assert (r["side"], r["contracts"], r["contractsExact"], r["reconciled"]) == ("no", 0, 0.46, True)
    assert r["avgCostCents"] == 50.0 and r["costBasisUsd"] == 0.23

    async def positions(limit=200):
        return [{"ticker": "KXA-1", "position_fp": "0.46", "market_exposure_dollars": "0.23"},
                {"ticker": "KXB-1", "position_fp": "0.00", "market_exposure_dollars": "0"}]

    async def no_marks(tickers):
        return {}

    async def balance():
        return {"balance": 1000}
    monkeypatch.setattr(kalshi_api, "get_positions", positions)
    monkeypatch.setattr(kalshi_api, "fetch_markets_by_tickers", no_marks)
    monkeypatch.setattr(kalshi_api, "get_balance", balance)
    pf = run(terminal.portfolio(True))
    assert [(p["ticker"], p["contractsExact"]) for p in pf["positions"]] == [("KXA-1", 0.46)]


def test_an_orders_fills_are_summed_exactly(monkeypatch):
    """FAILED before: fills of 3.5, 3.5 and 3 summed to 11 (each rounded on
    its own), at whole-cent prices."""
    async def fills(order_id, limit=200, *, pin_env=None):
        return [_fill("3.50", "0.9570"), _fill("3.50", "0.9570"), _fill("3.00", "0.9600")]
    monkeypatch.setattr(kalshi_api, "get_fills_for_order", fills)
    n, avg = run(terminal._reconcile_fills("o1", "yes"))
    assert n == 10 and isinstance(n, int) and avg == 95.79

    async def part(order_id, limit=200, *, pin_env=None):
        return [_fill("7.46")]
    monkeypatch.setattr(kalshi_api, "get_fills_for_order", part)
    assert run(terminal._reconcile_fills("o1", "yes")) == (7.46, 50.0)
