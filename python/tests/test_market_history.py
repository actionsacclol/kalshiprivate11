"""Downloaded minute prices: what the bot may see of them, and when."""
import asyncio
import json

import pytest

import db
import market_history as mh
import price_tape
import public_prints
import replay
from config import DEFAULT_CONFIG

CLOSE = 1_798_000_200 // 900 * 900
TICKER = "KXBTC15M-26DEC230000-00"


@pytest.fixture(autouse=True)
def _own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "t.db")
    monkeypatch.setattr(mh.time, "time", lambda: CLOSE + 3600.0)
    monkeypatch.setattr(public_prints, "_PACE_SEC", 0.0)


def candle(end, bid, ask, suffix="_dollars"):
    def side(ohlc):
        return {k + suffix: f"{v:.4f}" for k, v in zip(("open", "high", "low", "close"), ohlc)}
    return {"end_period_ts": end, "yes_bid": side(bid), "yes_ask": side(ask)}


def market(**kw):
    return {"ticker": TICKER, "asset": "BTC", "close": float(CLOSE), "close_time": mh._iso(CLOSE),
            "up_won": 1, "strike": 100.0, **kw}


def test_both_kalshi_spellings_and_absent_prices():
    for suffix in ("_dollars", ""):
        m = mh._minutes([candle(CLOSE - 300, (0, .5, 0, .4), (1, 1, .45, .45), suffix)], {})[0]
        assert m[1:9] == [None, 500, None, 400, None, None, 450, 450]


def test_a_minute_never_sees_the_coin_price_that_came_after_it():
    end = CLOSE - 300
    coin = {t: (100.0 + (t - end) / 60, 1.0) for t in range(end - 6000, end + 600, 60)}
    assert mh._minutes([candle(end, (.5,) * 4, (.51,) * 4)], coin)[0][9] == 99.0   # the minute before


def test_old_coin_prices_are_not_passed_off_as_current():
    end = CLOSE - 300
    m = mh._minutes([candle(end, (.5,) * 4, (.51,) * 4)], {end - 900: (100.0, 1.0)})[0]
    assert m[9] is None and m[10] == {}


def test_the_strike_is_unknown_before_kalshi_publishes_it():
    # 20 s after the open Kalshi may not have published it (seen as late as 18 s).
    early = [CLOSE - 15 * 60 + 20, *[500] * 8, 101.0, {}]
    late = [CLOSE - 5 * 60, *[500] * 8, 101.0, {}]
    assert mh._row(market(), early)["delta_signed_pct"] is None
    assert mh._row(market(), late)["delta_signed_pct"] == pytest.approx(0.01)


def test_the_path_touches_the_minutes_extremes_and_ends_on_its_close():
    end = CLOSE - 300
    path = mh._walk([[end, 500, 700, 300, 600, 510, 710, 310, 610, None, {}]])
    bids = [p[1] for p in path]
    assert path[-1] == [end * 1000, 600, 610]
    assert min(bids) < 340 and max(bids) > 660
    assert bids.index(min(bids)) < bids.index(max(bids))       # it closed higher: low first
    assert all(p[1] < p[2] for p in path)


def save(minutes, **kw):
    m = market(**kw)
    mh._save([(m["ticker"], m["asset"], CLOSE, m["up_won"], m["strike"],
               mh.zlib.compress(json.dumps(minutes).encode()))])


CFG = {**DEFAULT_CONFIG, "crypto15m_entry_threshold": .8, "crypto15m_entry_max": .95,
       "crypto15m_exit_threshold": .4, "crypto15m_entry_style": "taker", "crypto15m_direction_mode": "favorite"}


def flat(price, n=8, start=8):
    p = round(price * 1000)
    return [[CLOSE - (start - i) * 60, *[p] * 4, *[p + 10] * 4, 101.0, {}] for i in range(n)]


def test_a_stop_inside_a_minute_is_seen():
    minutes = flat(.85)
    minutes[4][3] = 100                                    # the bid's low
    minutes[4][7] = 110
    save(minutes)
    r = replay.replay(CFG, source="history")
    assert r["n"] == 1 and r["fills"]["stopLoss"] == 1
    assert r["trades"][0]["pnlUsd"] < 0                    # although Up won in the end


def test_history_and_recordings_stay_apart(monkeypatch):
    save(flat(.85))
    monkeypatch.setattr(replay, "_settled_markets", lambda *_a: [])
    assert replay.replay(CFG, source="history")["windowsScanned"] == 1
    assert replay.replay(CFG)["windowsScanned"] == 0


def test_history_says_what_it_is():
    save(flat(.85))
    text = " ".join(replay.replay(CFG, source="history")["caveats"])
    assert "one price a minute" in text and "detailed price recording" not in text


# ── the download ──

class Client:
    def __init__(self, routes):
        self.routes, self.asked = routes, []

    async def get(self, url, params=None):
        self.asked.append((url, dict(params or {})))
        body = next(v for k, v in self.routes.items() if k in url)
        body = body(params) if callable(body) else body

        class R:
            status_code, headers, num_bytes_downloaded = 200, {}, 10
            content = json.dumps(body).encode()

            def json(self):
                return body

            def raise_for_status(self):
                pass
        return R()


def routes(tickers):
    return {
        "/historical/cutoff": {"market_settled_ts": "2026-11-05T00:00:00Z", "trades_created_ts": "2026-11-05T00:00:00Z"},
        "/markets/candlesticks": lambda p: {"markets": [
            {"market_ticker": t, "candlesticks": [candle(CLOSE - 60 * i, (.5,) * 4, (.51,) * 4) for i in range(5)]}
            for t in p["market_tickers"].split(",")]},
        "coinbase": [],
        "/markets": lambda p: {"cursor": "", "markets": [
            {"ticker": t, "close_time": mh._iso(CLOSE), "result": "yes", "status": "finalized",
             "settlement_value_dollars": "1.0000", "floor_strike": 100} for t in tickers
            if t.startswith(p["series_ticker"])]},
    }


def test_a_download_is_stored_once_and_continues_where_it_stopped(monkeypatch):
    monkeypatch.setattr(mh, "_COIN_PACE_SEC", 0.0)
    c = Client(routes([TICKER, "KXETH15M-26DEC230000-00"]))
    asyncio.run(mh._download(c, 3, lambda: True))
    assert [m["ticker"] for m in mh.markets(30)] == [TICKER, "KXETH15M-26DEC230000-00"]
    again = Client(routes([TICKER, "KXETH15M-26DEC230000-00"]))
    asyncio.run(mh._download(again, 3, lambda: True))
    # (Kalshi's perpetuals have candles of their own, asked for by outside_data.)
    assert not any("candlesticks" in u and "/margin/" not in u for u, _p in again.asked)


def test_only_one_download_runs_and_stop_keeps_the_rest():
    async def go():
        async def forever(_client):
            await asyncio.sleep(60)
        mh._begin("markets", forever)
        first = mh._task
        mh._begin("moments", forever)
        assert mh._task is first and mh.status()["kind"] == "markets"
        out = await mh.stop()
        assert out["running"] is False and "kept" in out["message"]
    asyncio.run(go())


# ── prices around a signal ──

AT = CLOSE - 1000 // 60 * 60 + 30.0


def moment(prints=(), before=500, after=600):
    base = int(AT) // 60 * 60
    row = lambda end, p: [end, *[p] * 4, *[p + 20] * 4]
    return mh.Moment({"minutes": [row(base, before), row(base + 60, after)], "prints": [list(p) for p in prints]})


def test_a_buyer_seconds_ago_is_the_price():
    m = moment([[int(AT * 1000) - 2000, 555, 1, 10.0]])
    assert m.ask("yes", AT) == .555
    assert m.ask("no", AT) == pytest.approx(1 - .55, abs=.001)     # nobody bought NO: between the closes


def test_a_later_trade_is_never_used():
    assert moment([[int(AT * 1000) + 500, 900, 1, 10.0]]).ask("yes", AT) == pytest.approx(.57, abs=.001)


def test_no_seller_is_none():
    m = moment()
    m.minutes[1][8] = None
    assert m.ask("yes", AT) is None


# ── the main bot on those prices ──

def signal(i=1, at=AT, **kw):
    return (at, {"id": i, "ticker": f"KXA-{i}", "event_ticker": f"E{i}", "taker_side": "yes", "price": .60,
                 "dollar_value": 9000.0, "confidence": 99.0, "resolved": 1, "outcome_correct": 1,
                 "resolved_price": 1.0, "settled_at": mh._iso(at + 600).replace("T", " "),
                 "created_at": mh._iso(at).replace("T", " "), **kw}, "whale")


def main(monkeypatch, signals, cfg=None, moments=None, **kw):
    import trader
    monkeypatch.setattr(trader, "should_trade", lambda *_a: (True, ""))
    monkeypatch.setattr(replay, "_recorded_signals", lambda _d: signals)
    monkeypatch.setattr(mh, "moments", lambda: (lambda _t, _at: moments))
    return replay.replay_main({**DEFAULT_CONFIG, "trade_whales": True, "trade_momentum": True,
                               **(cfg or {})}, **kw)


def test_the_real_price_replaces_the_guess(monkeypatch):
    m = moment([[int(AT * 1000) - 1000, 640, 1, 5.0]])
    assert main(monkeypatch, [signal()])["trades"][0]["costCents"] == 61.0
    assert main(monkeypatch, [signal()], moments=m)["trades"][0]["costCents"] == 64.0
    dear = moment([[int(AT * 1000) - 1000, 700, 1, 5.0]])           # 10c past the signal: live refuses
    assert main(monkeypatch, [signal()], moments=dear)["n"] == 0


def test_a_waiting_order_fills_only_when_somebody_comes(monkeypatch):
    mid = {"order_style": "limit_mid"}
    quiet = moment(before=590, after=590)
    r = main(monkeypatch, [signal()], mid, quiet)
    assert r["n"] == 0 and not r.get("noVerdict")
    assert any("never filled" in c for c in r["caveats"])
    hit = moment([[int(AT * 1000) + 5000, 570, 0, 900.0]], 590, 590)
    r = main(monkeypatch, [signal()], mid, hit)
    assert r["n"] == 1 and r["trades"][0]["costCents"] == 60.0


def test_orders_are_sized_from_the_money_that_is_left(monkeypatch):
    cfg = {"sizing_mode": "percent", "min_size_fraction": .02, "max_size_fraction": .02, "hard_max_position_usd": 1e9}
    small = main(monkeypatch, [signal()], cfg, bankroll=100.0)["trades"][0]["contracts"]
    large = main(monkeypatch, [signal()], cfg, bankroll=1000.0)["trades"][0]["contracts"]
    assert (small, large) == (3, 32)


def test_the_daily_loss_stop_ends_the_day(monkeypatch):
    lost = dict(outcome_correct=0, resolved_price=0.0)
    cfg = {"sizing_mode": "fixed", "fixed_trade_usd": 20.0, "stop_loss_on_day": -10.0, "stop_loss_on_day_pct": 0}
    r = main(monkeypatch, [signal(1, **lost), signal(2, AT + 700)], cfg)
    assert r["n"] == 1 and any("daily loss or profit limit" in c for c in r["caveats"])


def test_only_signals_without_a_saved_price_are_downloaded(monkeypatch):
    main(monkeypatch, [signal(1), signal(2, **book((60, 5000)))])
    assert [t for t, _at in replay.signals_to_price(DEFAULT_CONFIG)] == ["KXA-1"]


def test_agents_cannot_start_a_download():
    import service
    assert not {"historyStart", "historyStop"} & set(service._MCP_RPC_ALLOWED)


# ── how many contracts were on offer ──

FIFTY = {"sizing_mode": "fixed", "fixed_trade_usd": 30.0, "hard_max_position_usd": 1e9}    # 50 at 60c


def book(*offers):
    """What a YES buyer finds: [(cents, contracts)]."""
    return {"yes_ask": offers[0][0] / 100, "yes_bid": .5, "book_ms": 1,
            "book_levels": json.dumps({"yes": [[50.0, 9]], "no": [[100 - c, n] for c, n in offers]})}


def test_an_order_buys_only_what_is_on_offer_at_its_price(monkeypatch):
    t = main(monkeypatch, [signal(**book((60, 20), (61, 500)))], FIFTY)
    assert (t["trades"][0]["contracts"], t["trades"][0]["costCents"]) == (20, 60.0)
    assert any("filled only in part" in c for c in t["caveats"])
    # A "market" order goes on to the dearer offers, up to the slippage limit.
    t = main(monkeypatch, [signal(**book((60, 20), (61, 500)))], {**FIFTY, "order_style": "market"})["trades"][0]
    assert t["contracts"] == 46 and t["costCents"] == pytest.approx(60.6, abs=.05)      # 30 / 65c


def test_the_rest_of_an_order_waits_for_what_comes_next(monkeypatch):
    ms = int(AT * 1000)
    later = moment([[ms + 5000, 600, 1, 25.0],         # five more than the 20 we took were sold to buyers
                    [ms + 9000, 600, 0, 7.0],          # and seven came to our bid
                    [ms + 9500, 620, 1, 900.0]], 610, 610)      # dearer than our price: not ours
    t = main(monkeypatch, [signal(**book((60, 20)))], FIFTY, later)["trades"][0]
    assert t["contracts"] == 32


def test_an_unsaved_book_gives_both_ends_of_the_truth(monkeypatch):
    m = moment([[int(AT * 1000) - 1000, 600, 1, 5.0], [int(AT * 1000) + 5000, 600, 1, 12.0]])
    r = main(monkeypatch, [signal()], FIFTY, m)
    assert r["trades"][0]["contracts"] == 50 and "trades_all" not in r
    assert "1 of 1 trades" in r["caveats"][0] and "1 trades, 12 contracts" in r["caveats"][0]


def test_a_price_in_tenths_is_reached_and_paid_exactly(monkeypatch):
    t = main(monkeypatch, [signal(**book((60.4, 500)))], FIFTY)["trades"][0]
    assert (t["contracts"], t["costCents"]) == (49, 60.4)           # sized on the 61c limit, paid 60.4c
    combo = moment([[int(AT * 1000) - 1000, 604, 1, 5.0]], 590, 604)
    t = main(monkeypatch, [signal()], FIFTY, combo)["trades"][0]
    assert (t["contracts"], t["costCents"]) == (49, 60.4)


def test_the_unfilled_rest_holds_its_money_until_it_expires(monkeypatch):
    cfg = {"sizing_mode": "percent", "min_size_fraction": .5, "max_size_fraction": .5, "hard_max_position_usd": 1e9,
           "max_total_exposure_fraction": 1.0, "min_cash_reserve_fraction": 0}

    def second(after, **kw):
        two = [signal(1, **book((60, 1))), signal(2, AT + after, **book((60, 9999)))]
        return main(monkeypatch, two, {**cfg, **kw}, bankroll=1000.0)["trades"][1]["contracts"]
    assert second(1) == 416                            # half of the $500 left, not of $999
    assert second(120) == 832                          # cancelled after 90 seconds
    assert second(120, order_expiration_sec=None) == 416


def test_what_comes_after_the_order_expired_is_not_ours(monkeypatch):
    late = moment([[int(AT * 1000) + 100_000, 600, 0, 40.0]], 610, 610)
    t = main(monkeypatch, [signal(**book((60, 20)))], FIFTY, late)["trades"][0]
    assert t["contracts"] == 20


def test_trades_are_downloaded_when_the_saved_book_is_too_small(monkeypatch):
    main(monkeypatch, [signal(1, **book((60, 20))), signal(2, **book((60, 5000)))])
    assert [t for t, _at in replay.signals_to_price({**DEFAULT_CONFIG, **FIFTY})] == ["KXA-1"]
