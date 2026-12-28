"""Fourth audit round, outside data: every price says where it comes from, and
no feed passes off an old number as a current one.

D1  CryptoCompare is gone from the coin price sources: it answers 401 to every
    keyless call, and was still asked first on every refresh.
D2  HYPE and BNB are on the Coinbase feed. The feed's price is the LAST TRADE,
    and a trade the market has moved away from is not a current price.
D3  The order book subscribe names its price scale (`use_yes_price`) instead of
    relying on a default Kalshi will flip, and the parser reads that scale.
D4  Public perps reads go to Kalshi's read host; everything signed stays put.
D5  A downloaded market has its strike 30 s after the open, not after two
    minutes, and a history result can say where its trend values come from.

Nothing here reaches the network.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import pytest

import crypto15m
import kalshi_perps_api as papi
import kalshi_ws
import market_history as mh
import spot_ws


def run(coro):
    return asyncio.run(coro)


# ───────── D1: the coin price sources ────────────────────────────────────────

class _Resp:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class _SpotClient:
    """Coinbase's REST answer for every coin; remembers what was asked."""

    def __init__(self):
        self.urls: list[str] = []

    async def get(self, url, params=None):
        self.urls.append(str(url))
        return _Resp({"data": {"amount": "12.5", "base": "X", "currency": "USD"}})


def test_cryptocompare_is_not_asked_for_coin_prices(monkeypatch):
    """FAILED before: the first source was CryptoCompare, which answers 401
    "API key required" to every keyless call (checked 2026-12-25). Every 10 s
    refresh made one outside request that could only fail."""
    client = _SpotClient()
    monkeypatch.setattr(crypto15m, "_get_spot_client", lambda: client)
    monkeypatch.setattr(crypto15m, "_spot_cache", {"at": 0.0, "spots": {}, "source": "none"})
    monkeypatch.setattr(spot_ws, "fresh_spots", lambda: {})
    monkeypatch.setattr(crypto15m.cf_ws, "fresh_spots", lambda: {})

    spots, source = run(crypto15m.fetch_spots())

    assert [name for name, _fn in crypto15m._SPOT_SOURCES] == ["coinbase", "coingecko"]
    assert source == "coinbase" and set(spots) == set(crypto15m.ALL_ASSETS)
    assert client.urls and all("api.coinbase.com" in u for u in client.urls)
    assert not any("cryptocompare" in u for u in client.urls)


# ───────── D2: the Coinbase feed ─────────────────────────────────────────────

def _tick(product, price, bid=None, ask=None, kind="update"):
    """Coinbase Advanced Trade `ticker`: the last trade's price with the best
    bid and ask of the moment. It is sent on every change of the bid or ask."""
    tk = {"type": "ticker", "product_id": product, "price": str(price)}
    if bid is not None:
        tk.update(best_bid=str(bid), best_ask=str(ask))
    return {"channel": "ticker", "timestamp": "2026-12-25T10:32:16Z",
            "events": [{"type": kind, "tickers": [tk]}]}


@pytest.fixture
def feed(monkeypatch):
    """A connected feed and a clock the test moves."""
    clock = {"t": 1_800_000_000.0}
    monkeypatch.setattr(spot_ws.time, "time", lambda: clock["t"])
    c = spot_ws._Client()
    c.connected = True
    return c, clock


def test_hype_and_bnb_are_on_the_coinbase_feed(feed):
    """FAILED before: PRODUCTS had five coins and a comment that HYPE and BNB
    "are not listed". Both are, so both ran on a polled price up to 10 s old and
    never got a final-minute sample."""
    c, _clock = feed
    assert spot_ws.PRODUCTS["HYPE"] == "HYPE-USD" and spot_ws.PRODUCTS["BNB"] == "BNB-USD"
    assert set(spot_ws.PRODUCTS) == set(crypto15m.ALL_ASSETS)
    c.handle_message(_tick("HYPE-USD", 70.04, 70.03, 70.05))
    c.handle_message(_tick("BNB-USD", 473.14, 473.10, 473.20))
    assert c.fresh_spots() == {"HYPE": 70.04, "BNB": 473.14}
    c._sample_once(time.time())
    assert len(c.samples["HYPE"]) == 1 and len(c.samples["BNB"]) == 1


def test_an_old_trade_the_market_left_is_not_a_current_price(feed):
    """FAILED before: every ticker was stamped "now". Coinbase sends one on each
    change of the bid or ask, repeating the last trade's price, so BNB's trade
    at 473.06 was served as current for 90 s while the bid went to 473.57
    (public feed, 2026-12-25: 537 tickers, 21 trades)."""
    c, clock = feed
    c.handle_message(_tick("BNB-USD", 473.06, 473.05, 473.12))      # trade inside the book
    assert c.spot("BNB") == 473.06
    for i in range(1, 60):                                           # the book walks away, no trade
        clock["t"] += 0.5
        c.handle_message(_tick("BNB-USD", 473.06, 473.20 + i * 0.01, 473.40 + i * 0.01))
        # Never the old trade: the middle of the bid and ask it came with.
        assert c.spot("BNB") == pytest.approx(473.30 + i * 0.01)
    assert c.fresh_spots()["BNB"] == pytest.approx(473.89)
    c._sample_once(clock["t"])
    assert c.samples["BNB"][-1][1] == pytest.approx(473.89)          # the settlement print is the market's too


def test_a_new_trade_is_current_even_when_the_book_has_moved_on(feed):
    c, clock = feed
    c.handle_message(_tick("BNB-USD", 473.06, 473.05, 473.12))
    clock["t"] += 30
    c.handle_message(_tick("BNB-USD", 473.06, 473.50, 473.70))      # old trade, book elsewhere
    assert c.spot("BNB") == pytest.approx(473.60)                    # the middle, not 473.06
    c.handle_message(_tick("BNB-USD", 473.57, 473.58, 473.70))      # the price changed: a trade
    assert c.spot("BNB") == 473.57


def test_a_trade_inside_the_bid_and_ask_stays_current(feed):
    """BTC's price repeats between trades too; it must not go dark for that."""
    c, clock = feed
    c.handle_message(_tick("BTC-USD", 50471.38, 50471.37, 50471.38))
    for _ in range(40):
        clock["t"] += 0.5
        c.handle_message(_tick("BTC-USD", 50471.38, 50471.30, 50471.45))
    assert c.spot("BTC") == 50471.38
    assert clock["t"] - c.prices["BTC"][0] == 0


def test_the_first_message_after_a_subscribe_is_not_a_fresh_trade(feed):
    """The snapshot's trade can be any age (BNB's was 50 s old when measured),
    and a price that changed while the socket was down did not just trade."""
    c, clock = feed
    c.handle_message(_tick("BNB-USD", 473.07, 473.11, 473.41, kind="snapshot"))
    assert c.spot("BNB") == pytest.approx(473.26)                   # the middle, not the old 473.07
    c.handle_message(_tick("BNB-USD", 473.07, 473.15, 473.41))
    assert c.spot("BNB") == pytest.approx(473.28)
    # Reconnect: the price seen before it is forgotten, as _connect_once does.
    c.handle_message(_tick("BNB-USD", 473.20, 473.15, 473.41))
    assert c.spot("BNB") == 473.20
    clock["t"] += 60
    c._seen.clear()
    c.handle_message(_tick("BNB-USD", 474.90, 475.20, 475.40))      # traded while we were away
    assert c.spot("BNB") == pytest.approx(475.30)


def test_a_ticker_without_a_bid_and_ask_is_taken_as_before(feed):
    c, _clock = feed
    c.handle_message(_tick("ETH-USD", 1617.38))
    c.handle_message(_tick("ETH-USD", 1617.38))
    c.handle_message({"channel": "ticker", "events": [{"type": "update", "tickers": [
        {"product_id": "SOL-USD", "price": "62.5", "best_bid": "0", "best_ask": ""}]}]})
    assert c.fresh_spots() == {"ETH": 1617.38, "SOL": 62.5}


# ───────── D3: the order book's price scale ─────────────────────────────────

class _WS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def _book_client(*tickers):
    c = kalshi_ws._Client()
    c.connected = True
    c._loop_time = lambda: 100.0
    c.last_msg_t = 100.0
    c.set_orderbook_markets(tickers)
    return c


def _subscribe(c):
    """Send the book subscribe and answer it as Kalshi does (sid 2)."""
    ws = _WS()
    run(c._reconcile_books(ws))
    sub = next(m for m in ws.sent if m["cmd"] == "subscribe")
    c._handle({"type": "subscribed", "id": sub["id"], "msg": {"channel": "orderbook_delta", "sid": 2}})
    return sub


def _snap(seq, yes, no, ticker="KXBTC15M-A4"):
    return {"type": "orderbook_snapshot", "sid": 2, "seq": seq, "msg": {
        "market_ticker": ticker, "market_id": "9b0f6b43-5b68-4f9f-9f02-9a2d1b8ac1a1", "clock": 4182057,
        "yes_dollars_fp": yes, "no_dollars_fp": no}}


def _delta(seq, side, price, change, ticker="KXBTC15M-A4"):
    return {"type": "orderbook_delta", "sid": 2, "seq": seq, "msg": {
        "market_ticker": ticker, "market_id": "9b0f6b43-5b68-4f9f-9f02-9a2d1b8ac1a1", "clock": 4182061,
        "price_dollars": price, "delta_fp": change, "side": side, "ts_ms": 1669149841000}}


def test_the_book_subscribe_names_its_price_scale():
    """FAILED before: the subscribe sent channels and tickers only, so the no
    side's scale was whatever Kalshi's default is, and Kalshi has announced it
    will flip that default (asyncapi `use_yes_price`)."""
    c = _book_client("KXBTC15M-A4")
    sub = _subscribe(c)
    assert sub["params"] == {"channels": ["orderbook_delta"], "market_tickers": ["KXBTC15M-A4"],
                             "use_yes_price": False}
    # The scale the parser was measured on with a real signed connection. True
    # is read correctly too (the tests below), but nobody has seen it live.
    assert kalshi_ws._OB_YES_PRICE is False


@pytest.fixture
def yes_scale(monkeypatch):
    """The scale Kalshi is moving to, switched on as it will be one day."""
    monkeypatch.setattr(kalshi_ws, "_OB_YES_PRICE", True)


def test_a_yes_priced_snapshot_and_delta_build_the_right_book(yes_scale):
    """With use_yes_price a no bid is sent at the yes price it matches (docs,
    order_direction: the level that was 0.30 is sent as 0.70). FAILED before:
    read on the old scale, these no bids at 45c and 44c became 55c and 56c and
    the yes ask 44c where it is 55c, two cents over the bid: a book that looks
    fine, so nothing would have refused it."""
    tops = []
    c = _book_client("KXBTC15M-A4")
    c.on_book = lambda *a: tops.append(a)
    _subscribe(c)
    # yes bids 40c and 42c; no bids 45c (x30) and 44c (x10): sent as 0.55 and 0.56.
    c._handle(_snap(1, [["0.4000", "100.00"], ["0.4200", "50.00"]],
                    [["0.5500", "30.00"], ["0.5600", "10.00"]]))
    assert c.orderbook("KXBTC15M-A4") == {"yes": [[40.0, 100.0], [42.0, 50.0]],
                                          "no": [[45.0, 30.0], [44.0, 10.0]]}
    assert c.best_bid_cents("KXBTC15M-A4", "no") == 45.0
    assert c._book_top("KXBTC15M-A4") == (42.0, 55.0)
    assert tops[-1] == ("KXBTC15M-A4", 42.0, 55.0, 50.0, 30.0, None)

    # A better no bid, 46c: the delta names it by its yes price, 0.54.
    c._handle(_delta(2, "no", "0.5400", "7.00"))
    assert c.best_bid_cents("KXBTC15M-A4", "no") == 46.0
    assert c._book_top("KXBTC15M-A4") == (42.0, 54.0)
    assert tops[-1] == ("KXBTC15M-A4", 42.0, 54.0, 50.0, 7.0, 1669149841000)
    # It is taken again, then part of the 45c level: back to 45c with 20 left.
    c._handle(_delta(3, "no", "0.5400", "-7.00"))
    c._handle(_delta(4, "no", "0.5500", "-10.00"))
    assert c.orderbook("KXBTC15M-A4")["no"] == [[45.0, 20.0], [44.0, 10.0]]
    # The yes side is on the same scale as ever.
    c._handle(_delta(5, "yes", "0.4300", "5.00"))
    assert c._book_top("KXBTC15M-A4") == (43.0, 55.0)


def test_tenth_of_a_cent_no_levels_survive_the_change_of_scale(yes_scale):
    c = _book_client("KXBTC15M-A4")
    _subscribe(c)
    c._handle(_snap(1, [["0.9650", "5.00"]], [["0.9670", "8.00"], ["0.9700", "2.00"]]))   # no bids 3.3c, 3.0c
    assert c.orderbook("KXBTC15M-A4")["no"] == [[3.3, 8.0], [3.0, 2.0]]
    assert c._book_top("KXBTC15M-A4") == (96.5, 96.7)
    c._handle(_delta(2, "no", "0.9670", "-8.00"))
    assert c._book_top("KXBTC15M-A4") == (96.5, 97.0)


def test_a_book_on_the_other_scale_is_refused_not_served(caplog, yes_scale):
    """The scale cannot be checked without a signed connection. If Kalshi sends
    the no side on the scale we did not ask for, the deepest no bid reads as the
    best one and the book crosses itself. FAILED before: there was no such
    check; a crossed book was served, with a yes ask under the yes bid."""
    tops = []
    c = _book_client("KXBTC15M-A4")
    c.on_book = lambda *a: tops.append(a)
    _subscribe(c)
    c._handle(_snap(1, [["0.4200", "50.00"]], [["0.5500", "30.00"]]))
    assert c.orderbook("KXBTC15M-A4") is not None
    with caplog.at_level(logging.WARNING, logger="kalshi_ws"):
        # No bids at 55c, 30c and 1c on the OLD scale: read as yes prices, the 1c bid is "99c".
        c._handle(_snap(2, [["0.4200", "50.00"]], [["0.5500", "30.00"], ["0.3000", "5.00"], ["0.0100", "9.00"]]))
        c._handle(_snap(3, [["0.4200", "50.00"]], [["0.0100", "9.00"]]))
    assert c.orderbook("KXBTC15M-A4") is None
    assert c.best_bid_cents("KXBTC15M-A4", "no") is None
    assert tops[-1] == ("KXBTC15M-A4", None, None, None, None, None)
    said = [r.getMessage() for r in caplog.records if "use_yes_price" in r.getMessage()]
    assert len(said) == 1 and "crossed" in said[0]                 # once a connection, not per book
    # The next good snapshot is taken again.
    c._handle(_snap(4, [["0.4200", "50.00"]], [["0.5500", "30.00"]]))
    assert c._book_top("KXBTC15M-A4") == (42.0, 55.0)


def test_the_old_scale_is_one_switch_and_asks_for_what_it_reads(monkeypatch):
    """Subscribe and parser follow one constant, so they cannot disagree: set
    to False it asks for the old scale by name and reads the documented
    no-leg shape into the same book."""
    monkeypatch.setattr(kalshi_ws, "_OB_YES_PRICE", False)
    c = _book_client("KXBTC15M-A4")
    assert _subscribe(c)["params"]["use_yes_price"] is False
    c._handle(_snap(1, [["0.4000", "100.00"], ["0.4200", "50.00"]],
                    [["0.4500", "30.00"], ["0.4400", "10.00"]]))
    c._handle(_delta(2, "no", "0.4600", "7.00"))
    assert c.orderbook("KXBTC15M-A4")["no"] == [[45.0, 30.0], [44.0, 10.0], [46.0, 7.0]]
    assert c._book_top("KXBTC15M-A4") == (42.0, 54.0)


# ───────── D4: perps hosts ───────────────────────────────────────────────────

def test_public_perps_reads_use_the_read_host_and_signed_calls_do_not(monkeypatch):
    """FAILED before: every perps GET went to external-api.kalshi.com, where
    Kalshi will stop answering GETs (changelog 2026-12-24). Orders, cancels and
    the signed reads stay on the trading host: only the public reads could be
    shown to answer the same on the read host."""
    assert papi.PUBLIC_BASE == "https://external-api-read.kalshi.com"
    assert papi._PERPS_BASES == {"production": "https://external-api.kalshi.com"}

    async def hosts():
        monkeypatch.setattr(papi, "get_env", lambda: "production")
        pub, signed = await papi._get_pub_client(), await papi._get_signed_client()
        try:
            return pub.base_url.host, signed.base_url.host
        finally:
            await papi.close_clients()

    assert run(hosts()) == ("external-api-read.kalshi.com", "external-api.kalshi.com")


def test_a_public_perps_read_keeps_its_path_on_the_read_host(monkeypatch):
    asked = []

    class _Client:
        async def get(self, url, params=None):
            asked.append((url, params))
            return type("R", (), {"status_code": 200, "headers": {},
                                  "json": lambda self: {"exchange_active": True}})()

    async def client():
        return _Client()

    monkeypatch.setattr(papi, "_get_pub_client", client)
    assert run(papi.fetch_perps_exchange_status()) == {"exchange_active": True}
    assert asked == [("/trade-api/v2/margin/exchange/status", None)]


# ───────── D5: downloaded history ────────────────────────────────────────────

CLOSE = 1_798_000_200


def _market():
    return {"ticker": "KXBTC15M-A4", "asset": "BTC", "close": float(CLOSE),
            "close_time": mh._iso(CLOSE), "up_won": 1, "strike": 100.0}


def _minute(secs_after_open: int, spot=101.0):
    return [CLOSE - 900 + secs_after_open, *[500] * 8, spot, {"sigma1m": 0.0008}]


def test_a_downloaded_market_has_its_strike_after_thirty_seconds():
    """FAILED before: the strike was hidden until 13 minutes were left, so the
    minute that ends one minute in had no strike, move or model. Kalshi had
    published it within 18 s in every opening measured."""
    first = mh._row(_market(), _minute(60))
    assert (first["mins_left"], first["strike"], first["strike_unknown"]) == (14.0, 100.0, False)
    assert first["delta_signed_pct"] == pytest.approx(0.01)
    assert first["model_prob"] is not None
    early = mh._row(_market(), _minute(20))
    assert early["strike"] is None and early["strike_unknown"] is True
    assert early["delta_signed_pct"] is None and early["model_prob"] is None
    assert mh._row(_market(), _minute(30))["strike"] == 100.0
    assert mh._STRIKE_AFTER_MIN == 14.5


def test_history_can_say_where_its_trend_values_come_from():
    """FAILED before: there was no such sentence. Live trend values come from
    Hyperliquid's perpetual candles, downloaded ones from Coinbase's spot
    candles, and for DOGE and BNB the two gave different numbers."""
    text = mh.indicator_source_caveat()
    assert "Coinbase's spot price" in text and "Hyperliquid's perpetual-futures price" in text
    assert "DOGE and BNB" in text
    assert mh.indicator_source_caveat(["rsi", "minsLeft"]) == text
    assert mh.indicator_source_caveat({"modelProb"}) == text
    assert mh.indicator_source_caveat(["minsLeft", "upProb", "yesAsk"]) is None
    assert mh.indicator_source_caveat([]) is None
    # Every candle field of the download is covered, by the names scripts use.
    assert set(mh._COLS) <= mh._CANDLE_FIELDS
