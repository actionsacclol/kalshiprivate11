"""The Perps page's market browser and positions & risk panel.

Kalshi sends "0.0000" for a price nobody is quoting — every inactive FX perp
has bid = ask = price = 0 — and leaves estimated_liquidation_price null for
positions margined together. These pin that none of those reach the page as
a number (invariant 1), that a failed read is a reason and not a row of
zeros, and that Paper is answered in words before anything is signed.
"""
from __future__ import annotations

import asyncio

import pytest

import kalshi_auth
import kalshi_perps_api as papi
from kalshi_api import KalshiAPIError


def run(c):
    return asyncio.run(c)


BTC = {
    "ticker": "KXBTCPERP", "title": "0.0001 BTC", "asset_class": "Crypto", "status": "active",
    "halt_sources": [], "bid": "5.9621", "ask": "5.9624", "price": "5.9622",
    "contract_size": "0.000100", "tick_size": "0.0001", "minimum_quantity": "1.00",
    "reference_price": {"price": "5.9612", "ts_ms": 1796244304000},
    "settlement_mark_price": {"price": "5.9628", "ts_ms": 1796244300568},
    "liquidation_mark_price": {"price": "5.9620", "ts_ms": 1796244304253},
    "volume_24h_notional_value_dollars": "365828788.851500",
    "open_interest_notional_value_dollars": "14140203.932400",
    "taker_long_volume_24h": "30115116.00", "taker_short_volume_24h": "31091451.00",
    "long_leverage_estimates": {"1000": 6.7712, "1000000": 6.5801},
    "short_leverage_estimates": {"10000": 6.29, "1000": 6.3015},
    "funding_cap": 0.02, "schedule": None,
}
AUD = {  # exactly what Kalshi sends for a staged, inactive FX market
    "ticker": "KXAUDUSDPERP", "title": "AUD/USD FX", "asset_class": "FX", "status": "inactive",
    "halt_sources": ["initial_setup"], "bid": "0.0000", "ask": "0.0000", "price": "0.0000",
    "contract_size": "1.000000", "reference_price": {"price": "0.6644", "ts_ms": 1},
    "volume_24h_notional_value_dollars": "0.000000", "open_interest_notional_value_dollars": "0.0",
    "long_leverage_estimates": {"1000": 26.5}, "funding_cap": 0.02,
}


def test_an_unquoted_price_is_none_never_zero():
    one_sided = {**BTC, "bid": "0.0000"}
    r = papi.shape_market(one_sided, {})
    assert r["bid"] is None and r["ask"] == 5.9624
    assert r["mid"] is None and r["basisBps"] is None     # no mid without both sides


def test_kalshis_no_seller_number_is_not_a_price():
    """FAILED before: 74 of the 151 perps in the public list (2026-12-25)
    carried ask 922337203685477.5807, and the page showed
    $922,337,203,685,477.60 as what the contract costs."""
    nobody_sells = {**BTC, "ask": "922337203685477.5807"}
    r = papi.shape_market(nobody_sells, {})
    assert r["ask"] is None and r["bid"] == 5.9621 and r["last"] == 5.9622
    assert r["mid"] is None and r["basisBps"] is None
    assert papi.quote_micro("922337203685477.5807") is None
    assert papi.quote_micro("0.0000") is None and papi.quote_micro(None) is None
    assert papi.quote_micro("5.9624") == 5_962_400
    assert papi.quote_micro("99999.0000") == 99_999_000_000     # a dear contract is still a price


def test_an_inactive_market_shows_no_prices_and_no_activity():
    r = papi.shape_market(AUD, {})
    assert r["active"] is False
    assert r["bid"] is r["ask"] is r["last"] is None
    assert r["volume24hUsd"] is None and r["openInterestUsd"] is None
    assert r["leverageLong"] is None                         # nothing to lever into
    assert r["indexPrice"] == 0.6644                         # the index is real either way


def test_an_active_market_row():
    funding = papi.latest_funding([
        {"market_ticker": "KXBTCPERP", "funding_rate": 0.0003, "funding_time": "2026-12-02T05:00:00Z"},
        {"market_ticker": "KXBTCPERP", "funding_rate": 0, "funding_time": "2026-12-02T13:00:00Z"},
    ])
    r = papi.shape_market(BTC, funding)
    assert r["indexPerUnit"] == pytest.approx(59612.0)
    assert r["fundingRateBps"] == 0.0                        # newest print; a finalized 0 is real
    assert r["fundingTime"] == "2026-12-02T13:00:00Z"
    assert r["leverageLong"] == 6.7712 and r["leverageShort"] == 6.3015   # smallest bucket
    assert r["basisBps"] == pytest.approx((5.96225 - 5.9612) / 5.9612 * 1e4)
    assert r["volume24hUsd"] == pytest.approx(365828788.8515)
    assert 0 < r["takerLongShare"] < 1
    assert r["sessionOpen"] is None                          # no schedule given: unknown, not "open"


def test_no_funding_print_is_none():
    assert papi.shape_market(BTC, {})["fundingRateBps"] is None


@pytest.fixture
def pub(monkeypatch):
    papi._view_cache.update({"markets": None, "markets_at": 0.0, "funding": None,
                             "funding_at": 0.0, "risk": {}})
    calls = {"n": 0, "fail": False}

    async def _get(path, params=None):
        calls["n"] += 1
        if calls["fail"]:
            return None
        if path == "/margin/markets":
            return {"markets": [BTC, AUD]}
        return {"funding_rates": []}
    monkeypatch.setattr(papi, "_pub_get", _get)
    return calls


def test_markets_are_cached_between_polls(pub):
    a = run(papi.markets_view())
    n = pub["n"]
    b = run(papi.markets_view())
    assert a is b and pub["n"] == n
    assert [r["ticker"] for r in a["rows"]] == ["KXBTCPERP", "KXAUDUSDPERP"]


def test_a_failed_refresh_serves_the_last_list_marked_stale(pub):
    run(papi.markets_view())
    pub["fail"] = True
    v = run(papi.markets_view(force=True))
    assert v["stale"] is True and len(v["rows"]) == 2


def test_a_first_failure_says_so_instead_of_an_empty_venue(pub):
    pub["fail"] = True
    v = run(papi.markets_view())
    assert v["rows"] == [] and v["stale"] is True and "didn't load" in v["error"]


POS = {"positions": [
    {"subaccount": 0, "market_ticker": "KXBTCPERP", "position": "10.00", "entry_price": "5.9000",
     "unrealized_pnl": "0.6280", "fees": "0.0300", "is_portfolio": False,
     "margin_used": "9.5000", "roe": 6.6},
    {"subaccount": 0, "market_ticker": "KXETHPERP", "position": "-4.00", "entry_price": "3.0000",
     "unrealized_pnl": "0.0000", "fees": "0.01", "is_portfolio": True, "margin_used": None, "roe": None},
]}
RISK = {"account_leverage": 3.1, "total_position_notional": "71.6", "total_maintenance_margin": "9.0",
        "positions": [
            {"subaccount": 0, "market_ticker": "KXBTCPERP", "position": "10", "mark_price": "5.9628",
             "position_notional": "59.628", "maintenance_margin_required": "5.0",
             "position_leverage": 6.2, "estimated_liquidation_price": "5.0000", "is_portfolio": False},
            {"subaccount": 0, "market_ticker": "KXETHPERP", "position": "-4", "mark_price": "3.0000",
             "position_notional": "12.0", "maintenance_margin_required": None,
             "position_leverage": None, "estimated_liquidation_price": None, "is_portfolio": True},
        ]}


def test_positions_join_kalshis_own_risk_numbers():
    rows = papi.shape_positions(POS["positions"], RISK, [
        {"market_ticker": "KXBTCPERP", "funding_amount": "-0.0200"},
        {"market_ticker": "KXBTCPERP", "funding_amount": "0.0050"},
    ])
    btc, eth = rows
    assert btc["side"] == "long" and btc["contracts"] == 10
    assert btc["liquidationPrice"] == 5.0
    assert btc["liqDistancePct"] == pytest.approx((5.9628 - 5.0) / 5.9628 * 100)
    assert btc["liqDistanceUsd"] == pytest.approx(0.9628 * 10)
    assert btc["funding30dUsd"] == pytest.approx(-0.015)
    assert btc["nearLiquidation"] is False
    # Margined together: Kalshi reports no liq price — a dash, not 0, and no distance.
    assert eth["side"] == "short" and eth["isPortfolio"] is True
    assert eth["liquidationPrice"] is None and eth["liqDistancePct"] is None
    assert eth["leverage"] is None and eth["maintenanceMarginUsd"] is None
    assert eth["funding30dUsd"] == 0.0                     # read fine, paid nothing: a real 0


def test_a_short_close_to_its_liquidation_is_flagged():
    risk = {"positions": [{**RISK["positions"][0], "market_ticker": "KXETHPERP", "is_portfolio": False,
                           "mark_price": "3.0000", "estimated_liquidation_price": "3.0600"}]}
    pos = [{**POS["positions"][1], "is_portfolio": False}]
    (row,) = papi.shape_positions(pos, risk, [])
    assert row["liqDistancePct"] == pytest.approx(2.0)
    assert row["nearLiquidation"] is True


def test_failed_reads_are_none_not_zero():
    assert papi.shape_positions(None, RISK, []) is None       # positions failed: the panel says so
    (btc, _) = papi.shape_positions(POS["positions"], None, None)
    assert btc["markPrice"] is None and btc["liquidationPrice"] is None
    assert btc["funding30dUsd"] is None                       # funding read failed: unknown
    assert btc["unrealizedPnlUsd"] == pytest.approx(0.628)    # positions' own fields still stand


def test_risk_view_reports_each_failed_section_alone(monkeypatch):
    papi._view_cache["risk"] = {}

    async def _signed(method, path, **kw):
        if path == "/margin/risk":
            raise KalshiAPIError(503, {"error": "down"})
        if path == "/margin/positions":
            return POS
        return {"funding_history": []}
    monkeypatch.setattr(papi, "_signed_request", _signed)
    v = run(papi.risk_view("production"))
    assert v["available"] is True
    assert v["errors"]["risk"] == "Kalshi answered HTTP 503"
    assert v["errors"]["positions"] is None and v["account"] is None
    assert len(v["positions"]) == 2 and v["positions"][0]["liquidationPrice"] is None


def test_paper_is_answered_in_words_before_anything_is_signed(monkeypatch):
    import service
    monkeypatch.setattr(kalshi_auth, "_current_env", "paper", raising=False)

    async def _never(*a, **k):
        raise AssertionError("signed in Paper")
    monkeypatch.setattr(papi, "_signed_request", _never)
    v = run(service._h_perps_risk({}))
    assert v["available"] is False and "Paper has no perps book" in v["reason"]
