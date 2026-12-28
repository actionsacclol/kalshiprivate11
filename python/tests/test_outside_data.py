"""Outside data for strategies (7.0.0): the coin's own futures market.

Nothing here reaches a network: the parsers get the answers read from
Hyperliquid's public API on 2026-12-26 and Kraken Futures' on 2026-12-27,
trimmed, and the one HTTP client is a fake that counts what it was asked.
"""
from __future__ import annotations

import asyncio
import json
import types

import pytest

import crypto15m
import db
import mcp_workbench
import outside_data as od
import replay
import script_backtest
import script_docs
from config import DEFAULT_CONFIG, merge_with_defaults

NOW = 1_798_333_000.0      # 40 s short of 20:44 UTC, well inside an hour

# metaAndAssetCtxs, two of the seven coins and one the app does not trade.
CTX = [
    {"universe": [{"name": "BTC"}, {"name": "PEPE"}, {"name": "BNB"}, {"name": "ETH"}]},
    [
        {"funding": "0.0000091705", "openInterest": "51146.19498", "premium": "-0.0004062811",
         "oraclePx": "49227.0", "markPx": "49206.0"},
        {"funding": "0.0000125", "openInterest": "1", "oraclePx": "1", "markPx": "1"},
        {"funding": "0.0000105799", "openInterest": "43522.748", "oraclePx": "466.111",
         "markPx": "465.92"},
        # No mark: a premium over nothing is not a premium.
        {"funding": "0.00001", "openInterest": "5", "oraclePx": "1577.01", "markPx": None},
    ],
]


def run(coro):
    return asyncio.run(coro)


class _Client:
    """Stands in for httpx: answers by request type and keeps what was asked."""

    def __init__(self, ctx=CTX, paid=None, fail=False, bars=None, page=2000):
        self.ctx, self.paid, self.fail, self.asked = ctx, paid or {}, fail, []
        self.bars, self.page, self.got = bars or {}, page, []

    async def get(self, url, params=None):
        """Kraken Futures' charts, answered from a table of buckets."""
        self.got.append((url, dict(params or {})))
        if self.fail:
            raise OSError("host down")
        if url.startswith(od._KP_URL + "/"):
            return _Answer(kp_answer(url, params, self.bars))
        return _Answer(kf_answer(url, params, self.bars, self.page))

    async def post(self, url, json=None):
        self.asked.append((url, dict(json or {})))
        if self.fail:
            raise OSError("host down")
        body = self.ctx if json["type"] == "metaAndAssetCtxs" else self.paid.get(json["coin"], [])
        if callable(body):
            body = body(json)
        return _Answer(body)


class _Answer:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


@pytest.fixture
def live(monkeypatch):
    """The real kick (conftest switches it off for every other test)."""
    monkeypatch.undo()
    od.reset()
    od.configure({})
    # The ladder is read through kalshi_api: never the real one from a test.
    od.ladder_asked, od.ladder_answer = [], None

    async def ladder_get(series):
        od.ladder_asked.append(series)
        return od.ladder_answer
    monkeypatch.setattr(od, "_ladder_get", ladder_get)
    yield od
    od.reset()
    od.use_client(None)
    od.configure({})


# ── reading ─────────────────────────────────────────────────────────────────

def test_a_reading_is_funding_a_year_premium_in_bp_and_open_interest_in_usd():
    got = od.parse_perp(CTX, NOW)
    assert set(got) == {"BTC", "BNB"}                 # not PEPE, and ETH had no mark
    btc = got["BTC"]
    assert btc["nextApr"] == pytest.approx(0.0000091705 * 24 * 365 * 100, abs=1e-4)
    assert btc["premiumBp"] == pytest.approx((49206.0 - 49227.0) / 49227.0 * 1e4, abs=1e-3)
    assert btc["oiUsd"] == round(51146.19498 * 49206.0, 0)
    # Anything that is not the answer's shape is no reading, never a crash.
    for junk in (None, {}, [], [{}], [{"universe": "x"}, None], "text"):
        assert od.parse_perp(junk, NOW) == {}


def test_the_newest_payment_wins_and_a_broken_row_is_skipped():
    rows = [{"time": 1_794_020_400_010, "fundingRate": "0.0000125"},
            {"time": "x", "fundingRate": "0.5"}, "junk",
            {"time": 1_794_024_000_056, "fundingRate": "-0.0000068214"}]
    at, apr = od.parse_paid(rows)
    assert at == pytest.approx(1_794_024_000.056) and apr == pytest.approx(-5.9755, abs=1e-3)
    assert od.parse_paid([]) is None and od.parse_paid(None) is None


def test_values_come_from_memory_and_an_old_one_is_none(live):
    client = _Client(paid={a: [{"time": (NOW - NOW % 3600 + 0.01) * 1000, "fundingRate": "0.0000125"}]
                           for a in od.ASSETS})
    od.use_client(lambda: client)

    async def go():
        od.kick(NOW)
        await od._state["task"]
    run(go())
    v = od.values("BTC", NOW + 5)
    assert v["perpFundingAprPct"] == 10.95 and v["perpFundingNextAprPct"] == pytest.approx(8.0334, abs=1e-3)
    assert v["perpPremiumBp"] == pytest.approx(-4.266, abs=1e-3) and v["perpOiUsd"] > 2e9
    assert v["perpOiChange15mPct"] is None            # 15 minutes of samples do not exist yet
    # A coin the answer had no reading for is all None, and so is an unknown one.
    assert od.values("ETH", NOW)["perpPremiumBp"] is None
    assert od.values("PEPE", NOW) == od.BLANK and od.values(None, NOW) == od.BLANK
    # Three minutes on, with no newer read, it is no longer "now". The payment
    # of this hour still is.
    late = od.values("BTC", NOW + od.PERP_STALE_SEC + 1)
    assert late["perpPremiumBp"] is None and late["perpOiUsd"] is None
    assert late["perpFundingAprPct"] == 10.95
    assert od.values("BTC", NOW + 2 * 3600)["perpFundingAprPct"] is None
    # One request for all coins, one per coin for the payment, all to the one host.
    assert {u for u, _b in client.asked} == {od._HL_URL}
    assert [b["type"] for _u, b in client.asked].count("metaAndAssetCtxs") == 1
    assert sorted(b["coin"] for _u, b in client.asked if b["type"] == "fundingHistory") == sorted(od.ASSETS)


def test_a_pass_never_waits_and_a_dead_host_costs_only_the_fields(live):
    client = _Client(fail=True)
    od.use_client(lambda: client)

    async def go():
        od.kick(NOW)
        assert od.values("BTC", NOW) == od.BLANK      # answered before the read ran
        od.kick(NOW)                                  # a second pass starts no second read
        await od._state["task"]
        od.kick(NOW + 5)                              # nor one five seconds after a failure
        od.kick(NOW + od._RETRY_SEC + 1)
        await od._state["task"]
    run(go())
    assert len(client.asked) == 2 and od.status(NOW)["error"].startswith("OSError")
    assert od.values("BTC", NOW + 30) == od.BLANK
    # No running loop (a worker process, a plain call): nothing starts, nothing raises.
    od.reset()
    od.kick(NOW)
    assert od._state["task"] is None


def test_switched_off_it_reads_nothing_and_says_nothing(live):
    client = _Client()
    od.use_client(lambda: client)
    od.configure({"crypto15m_outside_data": False})

    async def go():
        od.kick(NOW)
        await asyncio.sleep(0)
    run(go())
    assert client.asked == [] and od.values("BTC", NOW) == od.BLANK
    assert DEFAULT_CONFIG["crypto15m_outside_data"] is True
    assert merge_with_defaults({"crypto15m_outside_data": 0})["crypto15m_outside_data"] is False
    # An agent cannot switch a feed, and switching it is not "another version".
    assert "crypto15m_outside_data" in mcp_workbench.PROTECTED
    import backtest_tries
    code = "def decide(ctx):\n    return None\n"
    assert (backtest_tries.version(code, {"crypto15m_outside_data": True})
            == backtest_tries.version(code, {"crypto15m_outside_data": False}))


def test_open_interest_change_needs_a_sample_from_fifteen_minutes_ago():
    od.reset()
    od._note_oi("BTC", NOW - 900, 50_000.0)
    od._note_oi("BTC", NOW - 400, 50_400.0)
    od._note_oi("BTC", NOW, 50_500.0)
    assert od._oi_change("BTC", NOW) == pytest.approx(1.0)
    # The nearest sample is five minutes off: no figure, not a 5-minute one called 15.
    od.reset()
    od._note_oi("ETH", NOW - 600, 100.0)
    od._note_oi("ETH", NOW, 101.0)
    assert od._oi_change("ETH", NOW) is None
    # And nothing newer than three minutes: the change is of no "now".
    od._note_oi("SOL", NOW - 900, 100.0)
    od._note_oi("SOL", NOW - 300, 101.0)
    assert od._oi_change("SOL", NOW) is None
    od.reset()


# ── recorded, and read back ─────────────────────────────────────────────────

def test_a_recorded_row_gives_back_what_the_snapshot_held(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "t.db")
    db.init_db()
    asset = {"asset": "BTC", "perpFundingAprPct": 10.95, "perpPremiumBp": -4.1,
             "perpOiUsd": None, "perpOiChange15mPct": 0.0}
    packed = od.pack(asset)
    assert json.loads(packed) == {"perpFundingAprPct": 10.95, "perpPremiumBp": -4.1,
                                  "perpOiChange15mPct": 0.0}       # a real zero is kept
    assert od.pack({"asset": "BTC"}) is None
    with db.get_db() as conn:
        db.insert_crypto15m_tick(conn, {"ticker": "KXBTC15M-A", "asset": "BTC", "ext": packed,
                                        "kalshi_env": "paper"})
        db.insert_crypto15m_tick(conn, {"ticker": "KXBTC15M-A", "asset": "BTC", "kalshi_env": "paper"})
        rows = [dict(r) for r in conn.execute(
            f"SELECT {', '.join(replay._TICK_COLS)} FROM crypto15m_ticks ORDER BY id")]
    got = od.from_row(rows[0])
    assert got["perpFundingAprPct"] == 10.95 and got["perpOiChange15mPct"] == 0.0
    assert got["perpOiUsd"] is None
    assert od.from_row(rows[1]) == od.ROW_BLANK       # a row from before the column
    # A decision row of the price tape carries one key a field.
    keys = od.tape_keys(asset)
    assert keys["x_perpPremiumBp"] == -4.1 and set(keys) == {"x_" + k for k in od.CARRIED}
    assert od.from_row(keys)["perpPremiumBp"] == -4.1
    # Text that is not JSON is no value, not an error in the middle of a test.
    assert od.from_row({"ext": "{broken"}) == od.ROW_BLANK
    # And the replay hands them to a strategy.
    ctx = replay.tick_to_asset({"asset": "BTC", "ticker": "KXBTC15M-A", "mins_left": 5.0,
                                "yes_bid": 0.5, "yes_ask": 0.52, "no_ask": 0.5, "up_prob": 0.51,
                                "ext": packed},
                               merge_with_defaults({}), "2026-12-26T21:00:00Z")
    assert ctx["perpFundingAprPct"] == 10.95 and ctx["perpOiUsd"] is None


def test_every_field_is_in_the_one_list_and_says_how_a_test_gets_it():
    assert set(od.NAMES) <= set(script_backtest.CTX_KEYS)
    assert set(script_docs.FIELD_DOCS) == set(script_backtest.CTX_KEYS)
    blank = crypto15m._blank_asset({"asset": "BTC", "series": "KXBTC15M"}, None)
    assert all(blank[k] is None for k in od.NAMES)
    # The paid funding is the one field history holds; the rest are marked.
    assert "perpFundingAprPct" not in script_backtest.RECORDED_ONLY
    assert set(script_backtest.RECORDED_ONLY) == (
        set(od.NAMES) - {"perpFundingAprPct"} - set(od.FUT_NAMES) - set(od.KP_NAMES)) | set(od.ALSO_RECORDED)
    assert {"ladderSigma1m", "ladderMinsLeft"} <= set(script_backtest.RECORDED_ONLY)
    assert len(od.FUT_NAMES) == 7 and script_docs.field_flag("futFlow15mPct") == ""
    assert len(od.KP_NAMES) == 2 and script_docs.field_flag("kalshiPerpVolume5mUsd") == ""
    # Kalshi's index values were live-only until the recordings kept them.
    assert "RECORDED-ONLY" in script_docs.field_flag("indexAvg60Usd")
    assert not set(od.ALSO_RECORDED) & set(script_backtest.LIVE_ONLY)
    assert set(od.ALSO_RECORDED) <= set(script_backtest.CTX_KEYS) and not set(od.ALSO_RECORDED) & set(od.BLANK)
    assert not set(script_backtest.RECORDED_ONLY) & set(script_backtest.LIVE_ONLY)
    assert "RECORDED-ONLY" in script_docs.field_flag("perpPremiumBp")
    assert script_docs.field_flag("perpFundingAprPct") == ""
    warned = script_docs.ctx_warnings(
        'def decide(ctx):\n    if ctx["perpPremiumBp"] is None or ctx["perpFundingAprPct"] is None:\n'
        '        return None\n    return None\n')
    assert len(warned) == 1 and "perpPremiumBp" in warned[0] and "perpFundingAprPct" not in warned[0]
    assert "downloaded history" in warned[0]


# ── history ─────────────────────────────────────────────────────────────────

def test_funding_history_is_downloaded_once_and_read_as_it_was_known(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "t.db")
    first, last = NOW - 10 * 3600.0, NOW
    hour0 = first - first % 3600.0

    def paid(req):
        lo, hi = req["startTime"] / 1000.0, req["endTime"] / 1000.0
        return [{"time": int((hour0 + i * 3600.0) * 1000) + 12, "fundingRate": f"{0.00001 * (i + 1):.7f}"}
                for i in range(0, 12) if lo <= hour0 + i * 3600.0 <= hi]
    client = _Client(paid={"BTC": paid})
    saved = run(od.download(client, ["BTC", "PEPE"], first, last))
    assert saved >= 10 and {b["coin"] for _u, b in client.asked} == {"BTC"}   # never a coin of the caller's
    assert {u for u, _b in client.asked} == {od._HL_URL}
    asked = len(client.asked)
    assert run(od.download(client, ["BTC"], first, last)) == 0 and len(client.asked) == asked
    h = od.history(["BTC"], first, last)
    # At 20 minutes past an hour the script knows that hour's payment, not the next one.
    at = hour0 + 5 * 3600.0 + 1200.0
    assert h.at("BTC", at) == {"perpFundingAprPct": od.apr_pct(0.00006)}
    assert h.at("BTC", hour0 + 5 * 3600.0 - 1.0) == {"perpFundingAprPct": od.apr_pct(0.00005)}
    assert h.at("ETH", at) is None and h.at("BTC", hour0 - 86400.0) is None
    # A hole in what was downloaded is None, never the last payment carried on.
    assert h.at("BTC", hour0 + 11 * 3600.0 + od._PAID_VALID_SEC + 60.0) is None


def test_a_download_that_cannot_reach_the_host_is_not_a_failed_download(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "t.db")
    assert run(od.download(_Client(fail=True), ["BTC"], NOW - 7200.0, NOW)) == 0
    assert od.history(["BTC"], NOW - 7200.0, NOW).at("BTC", NOW) is None


def test_a_downloaded_minute_carries_the_funding_of_its_hour(tmp_path, monkeypatch):
    import market_history
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "t.db")
    end = int(NOW - NOW % 60)
    od._save([("BTC", "perpFundingAprPct", end - 600, 7.5)])
    market = {"ticker": "KXBTC15M-A", "asset": "BTC", "close": float(end + 300), "up_won": 1,
              "strike": 49000.0, "close_time": "2026-12-26T21:00:00Z"}
    minute = [end, 400, 420, 390, 410, 430, 450, 420, 440, 49100.0, {}]
    row = market_history._row(market, minute, od.history(["BTC"], end - 900, end + 300))
    assert row["ext"] == {"perpFundingAprPct": 7.5}
    assert od.from_row(row)["perpFundingAprPct"] == 7.5 and od.from_row(row)["perpPremiumBp"] is None
    assert market_history._row(market, minute)["ext"] is None


# ── Kraken Futures: five-minute buckets ─────────────────────────────────────

B0 = int(NOW) - int(NOW) % od.BAR_SEC     # the bucket running at NOW (100 s in)


def _bar(i):
    return {"oi": 2000.0 + 2 * i, "buy": 3.0 + i, "sell": 1.0, "liq": 0.5 if i == 8 else 0.0,
            "long_pct": 70.0 + i / 10, "mark": 50_010.0 + i, "idx": 50_000.0 + i}


# Ten finished buckets and the one still running, which holds a figure nobody
# may ever read.
TABLE = {B0 - (10 - i) * od.BAR_SEC: _bar(i) for i in range(10)}
TABLE[B0] = {**_bar(10), "buy": 999.0}
CLOSED = {ts: b for ts, b in TABLE.items() if ts < B0}


def kp_answer(url, params, table):
    """Kalshi's one-minute perp candles for the same table: five a bucket,
    each stamped with its end, the open interest climbing through the bucket."""
    assert url.split("/")[-1] == "candlesticks" and params["period_interval"] == 1
    out = []
    for ts in sorted(table):
        for m in range(1, 6):
            end = ts + 60 * m
            if params["start_ts"] <= end <= params["end_ts"]:
                out.append({"end_period_ts": end, "volume_notional_value_dollars": f"{table[ts]['buy'] * 100:.6f}",
                            "open_interest": f"{table[ts]['oi'] * 10 + m - 5:.2f}",
                            "price": {"close": None}, "volume": "1.00"})
    return {"candlesticks": out}


def kf_answer(url, params, table, page):
    """The answer Kraken Futures gives for one series, in its own shape."""
    assert url.startswith(od._KF_URL + "/")
    parts = url[len(od._KF_URL) + 1:].split("/")
    if parts[0] == "analytics":
        series, lo, hi = parts[2], params["since"], params["to"]
        assert params["interval"] == od.BAR_SEC
    else:
        series, lo, hi = parts[0], params["from"], params["to"]
        assert parts[2] == "5m"
    times = sorted(ts for ts in table if lo <= ts <= hi)
    more, times = len(times) > page, times[:page]
    rows = [table[ts] for ts in times]
    if series in ("mark", "spot"):
        col = "mark" if series == "mark" else "idx"
        return {"candles": [{"time": ts * 1000, "close": str(r[col])} for ts, r in zip(times, rows)],
                "more_candles": more}
    data = {"open-interest": [["0", "0", "0", str(r["oi"])] for r in rows],
            "cvd": {"buy_volume": [str(r["buy"]) for r in rows],
                    "sell_volume": [str(r["sell"]) for r in rows], "cvd": ["0"] * len(rows)},
            "liquidation-volume": [str(r["liq"]) for r in rows],
            "long-short-info": {"longPercent": [str(r["long_pct"]) for r in rows]}}[series]
    return {"result": {"timestamp": times, "data": data, "more": more}, "errors": []}


READS = 7 * len(od.ASSETS)                # one live read: six of Kraken's and one of Kalshi's a coin
# What Kalshi's candles of that table fold into.
KP_CLOSED = {ts: {"vol": b["buy"] * 500, "oi": b["oi"] * 10} for ts, b in CLOSED.items()}


def v_kp(values):
    return {k: values[k] for k in od.KP_NAMES if values[k] is not None}


def test_kalshis_perp_candles_fold_into_whole_buckets_only():
    # As answered on 2026-12-27 (KXBTCPERP), trimmed to what is read.
    def candle(end, vol, oi):
        return {"end_period_ts": end, "open_interest": oi, "volume_notional_value_dollars": vol,
                "ask": {"close": "4.9150"}, "bid": {"close": "4.9147"}, "volume": "12226.57"}
    ts = 1798340400
    whole = [candle(ts + 60 * m, "60097.259521", f"48019{m}.30") for m in range(1, 6)]
    part = [candle(ts + 300 + 60 * m, "10.5", "4801972.30") for m in range(1, 4)]     # still running
    got = od.parse_kperp({"candlesticks": whole + part + [{"end_period_ts": "x"}, candle(ts + 7, "1", "1")]})
    assert got == {ts: {"vol": round(5 * 60097.259521, 2), "oi": 480195.30}}
    for junk in (None, [], "text", {"candlesticks": "x"}, {"candlesticks": [None]}):
        assert od.parse_kperp(junk) == {}
    # The fields: the bucket's volume, and open interest against 15 minutes before.
    f = od.kperp_fields(KP_CLOSED, B0 - od.BAR_SEC)
    assert f == {"kalshiPerpVolume5mUsd": 6000.0,
                 "kalshiPerpOiChange15mPct": pytest.approx((20180 - 20120) / 20120 * 100, abs=1e-4)}
    assert od.kperp_fields(KP_CLOSED, min(KP_CLOSED)) == {"kalshiPerpVolume5mUsd": 1500.0}
    assert od.fields_at(KP_CLOSED, NOW, od.kperp_fields) == f
    assert od.History({}, None, {"BTC": KP_CLOSED}).at("BTC", NOW) == f


def test_kalshis_index_values_are_recorded_and_read_back_where_they_were_held():
    asset = {"asset": "BNB", "indexAvg60Usd": 465.12, "indexAgeSec": 4.0, "spotVsIndexBp": 3.9,
             "perpPremiumBp": None}
    assert json.loads(od.pack(asset)) == {"indexAvg60Usd": 465.12, "indexAgeSec": 4.0, "spotVsIndexBp": 3.9}
    assert od.tape_keys(asset)["x_indexAvg60Usd"] == 465.12
    ctx = replay.tick_to_asset({"asset": "BNB", "ticker": "KXBNB15M-A", "mins_left": 5.0, "yes_bid": 0.5,
                                "yes_ask": 0.52, "no_ask": 0.5, "up_prob": 0.51, "ext": od.pack(asset)},
                               merge_with_defaults({}), "2026-12-26T21:00:00Z")
    assert ctx["indexAvg60Usd"] == 465.12 and ctx["spotVsIndexBp"] == 3.9 and ctx["indexAgeSec"] == 4.0
    # A row that held none shows none: never the last one carried on.
    bare = replay.tick_to_asset({"asset": "BNB", "ticker": "KXBNB15M-A", "mins_left": 5.0, "yes_bid": 0.5,
                                 "yes_ask": 0.52, "no_ask": 0.5, "up_prob": 0.51},
                                merge_with_defaults({}), "2026-12-26T21:00:00Z")
    assert bare["indexAvg60Usd"] is None and bare["spotVsIndexBp"] is None
    # The live snapshot's own values are not wiped by the futures fields.
    snap = {**crypto15m._blank_asset({"asset": "BNB", "series": "KXBNB15M"}, None), "indexAvg60Usd": 465.12}
    snap.update(od.values("BNB", NOW))
    assert snap["indexAvg60Usd"] == 465.12


def _strike(k, bid, ask, kind="greater"):
    return {"floor_strike": k, "yes_bid_dollars": bid, "yes_ask_dollars": ask, "strike_type": kind,
            "ticker": f"KXBTCD-26DEC2700-T{k}"}


# KXBTCD-26DEC2700 as listed on 2026-12-27 at 04:10 UTC, 50 minutes before its
# close: the strikes around the price, and three of the 183 that say "certainly".
LADDER = [_strike(48999.99, "0.9900", "1.0000"), _strike(49099.99, "0.9600", "0.9700"),
          _strike(49199.99, "0.8800", "0.8900"), _strike(49299.99, "0.6000", "0.6100"),
          _strike(49399.99, "0.2500", "0.2600"), _strike(49499.99, "0.0900", "0.1000"),
          _strike(49599.99, "0.0500", "0.0600"), _strike(49699.99, "0.0000", "0.0100")]
LADDER_CLOSE = "2026-12-27T05:00:00Z"


def test_a_ladders_prices_are_read_as_a_bell_curve_or_as_nothing():
    mean, sd = od.ladder_fit(LADDER)
    # Half the chance sits between the 60c and the 25c strike, and one standard
    # deviation is about a strike and a bit.
    assert 49300 < mean < 49400 and 120 < sd < 160
    # Fewer than four strikes with a real quote is no curve.
    assert od.ladder_fit(LADDER[:5]) is None
    # Strikes that do not line up (a stale quote left behind) are no curve either.
    odd = [dict(m) for m in LADDER]
    odd[3].update(yes_bid_dollars="0.1000", yes_ask_dollars="0.1100")
    odd[5].update(yes_bid_dollars="0.7000", yes_ask_dollars="0.7100")
    assert od.ladder_fit(odd) is None
    # A wide quote is nobody's price; "between" markets are another question.
    wide = [dict(m, yes_bid_dollars="0.2000", yes_ask_dollars="0.8000") for m in LADDER]
    assert od.ladder_fit(wide) is None
    assert od.ladder_fit([dict(m, strike_type="between") for m in LADDER]) is None
    for junk in (None, "text", {}, [None, 3, {"floor_strike": "x"}]):
        assert od.ladder_fit(junk) is None

    at = od._iso_epoch(LADDER_CLOSE) - 50 * 60.0
    far = {"strike_date": "2026-12-27T22:00:00Z", "markets": LADDER}
    got = od.parse_ladder({"events": [far, {"strike_date": LADDER_CLOSE, "markets": LADDER}]}, at)
    assert got["close"] == od._iso_epoch(LADDER_CLOSE)            # the nearest one
    assert got["sigma1m"] == pytest.approx(sd / mean / 50 ** 0.5, abs=1e-6)
    assert 0.0002 < got["sigma1m"] < 0.0006                       # the unit of sigma1m
    # Under five minutes from its close the nearest is skipped for the next.
    late = od.parse_ladder({"events": [far, {"strike_date": LADDER_CLOSE, "markets": LADDER}]},
                           od._iso_epoch(LADDER_CLOSE) - 240.0)
    assert late["close"] == od._iso_epoch("2026-12-27T22:00:00Z")
    for junk in (None, [], {"events": "x"}, {"events": [None, {"strike_date": "soon"}]}):
        assert od.parse_ladder(junk, at) is None


def test_the_ladder_is_read_every_five_minutes_while_in_use_and_never_carried_on(live, monkeypatch):
    client = _Client(bars=TABLE)
    od.use_client(lambda: client)
    monkeypatch.setattr(od, "_FUT_PACE_SEC", 0.0)
    at = od._iso_epoch(LADDER_CLOSE) - 50 * 60.0
    od.ladder_answer = {"events": [{"strike_date": LADDER_CLOSE, "markets": LADDER}]}

    async def go(now):
        od.kick(now)
        if od._lad["task"] is not None:
            await od._lad["task"]
    monkeypatch.setattr(od, "_in_use", lambda: False)
    run(go(at))
    assert od.ladder_asked == []                                  # nobody is looking
    monkeypatch.setattr(od, "_in_use", lambda: True)
    run(go(at))
    assert od.ladder_asked == ["KXBTCD"]                          # one request, BTC's
    v = od.values("BTC", at + 60)
    assert v["ladderSigma1m"] == pytest.approx(0.0004, abs=0.00005) and v["ladderMinsLeft"] == 49.0
    assert od.values("ETH", at + 60)["ladderSigma1m"] is None
    run(go(at + od.LADDER_TTL_SEC - 1))
    assert len(od.ladder_asked) == 1
    # A read that found no curve empties the field: the old figure is not "now".
    od.ladder_answer = {"events": []}
    run(go(at + od.LADDER_TTL_SEC))
    assert len(od.ladder_asked) == 2 and od.values("BTC", at + od.LADDER_TTL_SEC + 1)["ladderSigma1m"] is None
    # Kalshi not answering: the figure ages out, and the retry waits a minute.
    od.ladder_answer = {"events": [{"strike_date": LADDER_CLOSE, "markets": LADDER}]}
    run(go(at + 2 * od.LADDER_TTL_SEC))
    od.ladder_answer = None
    run(go(at + 3 * od.LADDER_TTL_SEC))
    assert od._lad["error"] and len(od.ladder_asked) == 4
    run(go(at + 3 * od.LADDER_TTL_SEC + 30))
    assert len(od.ladder_asked) == 4
    assert od.values("BTC", at + 2 * od.LADDER_TTL_SEC + od.LADDER_STALE_SEC)["ladderSigma1m"] is not None
    assert od.values("BTC", at + 2 * od.LADDER_TTL_SEC + od.LADDER_STALE_SEC + 1)["ladderSigma1m"] is None
    # It is recorded with the row and read back from it.
    asset = {"asset": "BTC", **od.values("BTC", at + 2 * od.LADDER_TTL_SEC + 60)}
    assert od.from_row({"ext": od.pack(asset)})["ladderSigma1m"] == asset["ladderSigma1m"]
    assert "RECORDED-ONLY" in script_docs.field_flag("ladderSigma1m")


def test_each_series_is_read_in_its_own_shape_and_junk_is_no_bucket():
    # As answered on 2026-12-27 (PF_XBTUSD, one-minute buckets, trimmed).
    oi = {"result": {"timestamp": [1798340040, 1798340100], "data": [
        ["2372.4869", "2372.603", "2372.4044", "2372.5001"],
        ["2372.5001", "2372.6555", "2372.4088", "2372.6477"]], "more": False}, "errors": []}
    assert od.parse_bars("open-interest", oi) == (
        {1798340040: {"oi": 2372.5001}, 1798340100: {"oi": 2372.6477}}, False)      # the close
    cvd = {"result": {"timestamp": [1798340040], "data": {
        "buy_volume": ["1.632"], "sell_volume": ["1.086"], "cvd": ["0.546"]}, "more": True}, "errors": []}
    assert od.parse_bars("cvd", cvd) == ({1798340040: {"buy": 1.632, "sell": 1.086}}, True)
    liq = {"result": {"timestamp": [1798340040, 1798340100], "data": ["0", "70"], "more": False}}
    assert od.parse_bars("liquidation-volume", liq)[0] == {1798340040: {"liq": 0.0}, 1798340100: {"liq": 70.0}}
    info = {"result": {"timestamp": [1798340040], "data": {
        "longCount": [4223], "shortCount": [1784], "longPercent": ["70.30"], "ratio": ["0.70"]}}}
    assert od.parse_bars("long-short-info", info)[0] == {1798340040: {"long_pct": 70.3}}
    # The candles stamp milliseconds; a close of nothing is no price.
    mark = {"candles": [{"time": 1798340340000, "close": "49176.75840269750", "volume": "0"},
                        {"time": 1798340400000, "close": "0"}, {"time": None, "close": "5"}],
            "more_candles": False}
    assert od.parse_bars("mark", mark) == ({1798340340: {"mark": 49176.7584026975}}, False)
    assert od.parse_bars("spot", mark)[0] == {1798340340: {"idx": 49176.7584026975}}
    for junk in (None, {}, [], "text", {"result": None}, {"result": {"timestamp": [1], "data": None}}):
        for series, _cols in od._KF_SERIES:
            assert od.parse_bars(series, junk) == ({}, False)
    assert od.parse_bars("funding", oi) == ({}, False)         # a series this app does not read


def test_the_futures_fields_of_a_finished_bucket():
    ts = B0 - od.BAR_SEC                              # the newest finished one, i = 9
    f = od.bar_fields(CLOSED, ts)
    assert f["futFlow5mPct"] == pytest.approx((12 - 1) / 13 * 100, abs=0.01)
    assert f["futFlow15mPct"] == pytest.approx((12 + 11 + 10 - 3) / (13 + 12 + 11) * 100, abs=0.01)
    assert f["futVolume5mUsd"] == round(13 * 50_019.0, 0)
    assert f["futPremiumBp"] == pytest.approx((50_019 / 50_009 - 1) * 1e4, abs=1e-3)
    assert f["futOiChange15mPct"] == pytest.approx((2018 - 2012) / 2012 * 100, abs=1e-4)
    assert f["futLiq15mUsd"] == round(0.5 * 50_019.0, 0) and f["futLongPct"] == 70.9
    assert set(f) == set(od.FUT_NAMES)
    # A bucket nothing traded in: volume is a real 0, flow is unknown, and a
    # 15-minute figure with a bucket missing is not a 10-minute one called 15.
    bars = {ts: {"buy": 0.0, "sell": 0.0, "mark": 100.0}, ts - od.BAR_SEC: {"buy": 1.0, "sell": 0.0}}
    quiet = od.bar_fields(bars, ts)
    assert quiet == {"futVolume5mUsd": 0.0}
    assert od.bar_fields(bars, ts - od.BAR_SEC) == {"futFlow5mPct": 100.0}       # no mark: no USD
    assert od.bar_fields({}, ts) == {} and od.bar_fields(CLOSED, ts + 7) == {}


def test_a_bucket_counts_thirty_seconds_after_it_closed_live_and_in_a_test_alike():
    newest, before = od.bar_fields(CLOSED, B0 - od.BAR_SEC), od.bar_fields(CLOSED, B0 - 2 * od.BAR_SEC)
    assert newest != before
    assert od.fields_at(CLOSED, B0 + od.BAR_LAG_SEC - 1) == before
    assert od.fields_at(CLOSED, B0 + od.BAR_LAG_SEC) == newest
    assert od.fields_at(CLOSED, B0 + od.BAR_SEC + od.BAR_LAG_SEC - 1) == newest
    # The read of the next bucket failed: the one before still counts for
    # five more minutes, and after that nothing does.
    assert od.fields_at(CLOSED, B0 + od.BAR_SEC + od.BAR_LAG_SEC) == newest
    assert od.fields_at(CLOSED, B0 + 2 * od.BAR_SEC + od.BAR_LAG_SEC) == {}
    # Downloaded history answers through the same function.
    h = od.History({}, {"BTC": CLOSED})
    assert h and h.at("BTC", NOW) == newest and h.at("ETH", NOW) is None
    assert not od.History({}) and od.History({}).at("BTC", NOW) is None


def test_the_futures_read_runs_only_while_the_prices_are_in_use(live, monkeypatch):
    client = _Client(bars=TABLE)
    od.use_client(lambda: client)
    monkeypatch.setattr(od, "_FUT_PACE_SEC", 0.0)
    monkeypatch.setattr(od, "_in_use", lambda: False)

    async def idle():
        od.kick(NOW)
        await od._state["task"]
    run(idle())
    assert client.got == [] and od.values("BTC", NOW)["futFlow5mPct"] is None
    monkeypatch.setattr(od, "_in_use", lambda: True)

    async def go(at):
        od.kick(at)
        if od._fut["task"] is not None:
            await od._fut["task"]
    run(go(NOW + 1))
    # Six small requests a coin to Kraken Futures and one to Kalshi's perps,
    # for the app's own seven coins and nothing else.
    kraken = [u for u, _p in client.got if u.startswith(od._KF_URL + "/")]
    kalshi = [u for u, _p in client.got if u.startswith(od._KP_URL + "/")]
    assert len(kraken) == 6 * len(od.ASSETS) and len(kalshi) == len(od.ASSETS)
    assert len(client.got) == READS
    # .../analytics/<symbol>/<series>, .../<mark|spot>/<symbol>/5m, .../<ticker>/candlesticks
    assert {u.split("/")[-2] for u in kraken} == set(od._KF_SYMBOL.values())
    assert {u.split("/")[-2] for u in kalshi} == {f"KX{a}PERP" for a in od.ASSETS}
    assert v_kp(od.values("BTC", NOW + 1)) == od.kperp_fields(KP_CLOSED, B0 - od.BAR_SEC)
    assert B0 not in od._kbars["BTC"]
    v = od.values("BTC", NOW + 1)
    assert {k: v[k] for k in od.FUT_NAMES} == od.bar_fields(CLOSED, B0 - od.BAR_SEC)
    assert B0 not in od._bars["BTC"]                  # the running bucket was never kept
    assert od.status(NOW + 1)["futures"]["coins"] == sorted(od.ASSETS)
    # The same bucket is not asked for twice; the next one is, ten seconds after it closed.
    run(go(NOW + 60))
    run(go(B0 + od.BAR_SEC + od._FUT_FETCH_AFTER_SEC - 1))
    assert len(client.got) == READS
    run(go(B0 + od.BAR_SEC + od._FUT_FETCH_AFTER_SEC))
    assert len(client.got) == 2 * READS
    # The bucket that was running is over now, and counts from 30 s after its end.
    assert od.values("BTC", B0 + od.BAR_SEC + od.BAR_LAG_SEC - 1)["futFlow5mPct"] == pytest.approx(84.62)
    assert od.values("BTC", B0 + od.BAR_SEC + od.BAR_LAG_SEC)["futFlow5mPct"] == pytest.approx(99.8)
    # With no read after it, it is too old two buckets on: None, not carried on.
    assert od.values("BTC", B0 + 3 * od.BAR_SEC + od.BAR_LAG_SEC)["futFlow5mPct"] is None


def test_a_futures_host_that_is_down_is_left_alone(live, monkeypatch):
    client = _Client(fail=True)
    od.use_client(lambda: client)
    monkeypatch.setattr(od, "_in_use", lambda: True)

    async def go(at):
        od.kick(at)
        for state in (od._state, od._fut):
            if state["task"] is not None:
                await state["task"]
    run(go(NOW))
    assert len(client.got) == 6 + 1                   # one coin of each host, not seven
    assert od.status(NOW)["futures"]["error"].startswith("OSError")
    assert od.values("BTC", NOW) == od.BLANK
    run(go(NOW + 5))
    assert len(client.got) == 7
    run(go(NOW + od._RETRY_SEC + 1))
    assert len(client.got) == 14


def test_futures_history_is_downloaded_in_pages_once_without_the_running_bucket(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "t.db")
    monkeypatch.setattr(od, "time", types.SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(od, "_HIST_PACE_SEC", 0.0)
    first = float(min(TABLE) + 3 * od.BAR_SEC)
    client = _Client(bars=TABLE, page=4)
    saved = run(od.download(client, ["BTC", "PEPE"], first, NOW))
    # Six series a bucket and Kalshi's perp, the running bucket left out of both.
    assert saved == 7 * len(CLOSED)
    assert all("PF_XBTUSD" in u or "KXBTCPERP" in u for u, _p in client.got)
    assert len(client.got) == 6 * 3 + 1               # ten buckets, four an answer; Kalshi's in one
    h = od.history(["BTC"], first, NOW)
    assert set(h._bars["BTC"]) == set(CLOSED)         # with the three buckets a 15-minute field needs
    assert h._kbars["BTC"] == KP_CLOSED
    both = {**od.bar_fields(CLOSED, B0 - od.BAR_SEC), **od.kperp_fields(KP_CLOSED, B0 - od.BAR_SEC)}
    assert h.at("BTC", NOW) == both and set(both) == set(od.FUT_NAMES) | set(od.KP_NAMES)
    assert h.at("BTC", first + od.BAR_SEC + od.BAR_LAG_SEC) == {
        **od.bar_fields(CLOSED, int(first)), **od.kperp_fields(KP_CLOSED, int(first))}
    # Again: only the end is asked for, one request a series.
    asked = len(client.got)
    run(od.download(client, ["BTC"], first, NOW))
    assert len(client.got) == asked + 7
    assert all(p.get("since", p.get("from", p.get("start_ts"))) >= max(CLOSED) - 2 * od.BAR_SEC
               for _u, p in client.got[asked:])
    # A longer period than last time is read from its start.
    asked = len(client.got)
    run(od.download(client, ["BTC"], first - 86400.0, NOW))
    assert min(p.get("since", p.get("from", p.get("start_ts"))) for _u, p in client.got[asked:]) < min(TABLE)
    # A host that is down costs the fields, never the download.
    assert run(od.download(_Client(fail=True), ["ETH"], first, NOW)) == 0


def test_a_recording_made_without_the_futures_read_gets_it_from_history(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "t.db")
    rows = {"KXBTC15M-A": [
        {"asset": "BTC", "observed_ms": int(NOW * 1000), "ext": None},
        {"asset": "BTC", "observed_ms": int(NOW * 1000) + 5000,
         "ext": json.dumps({"futFlow5mPct": 1.5, "perpPremiumBp": -4.1})},
        {"observed_ms": int(NOW * 1000) + 9000, "x_futFlow5mPct": 2.5, "x_futLongPct": None}]}
    replay._with_outside(rows)                        # nothing downloaded: nothing changes
    assert rows["KXBTC15M-A"][0]["ext"] is None
    od._save_bars("BTC", CLOSED)
    replay._with_outside(rows)
    od._save_bars("BTC", KP_CLOSED, "kperp_bars")
    replay._with_outside(rows)
    known = od.bar_fields(CLOSED, B0 - od.BAR_SEC)
    a, b, c = (od.from_row(r) for r in rows["KXBTC15M-A"])
    assert a["kalshiPerpVolume5mUsd"] == 6000.0 and b["kalshiPerpVolume5mUsd"] == 6000.0
    assert {k: a[k] for k in od.FUT_NAMES} == known and a["perpPremiumBp"] is None
    # What the row recorded itself wins, and its other fields are kept.
    assert b["futFlow5mPct"] == 1.5 and b["perpPremiumBp"] == -4.1 and b["futLongPct"] == known["futLongPct"]
    assert c["futFlow5mPct"] == 2.5 and c["futLongPct"] == known["futLongPct"]
    # A coin with nothing downloaded is left as it was.
    other = {"KXETH15M-A": [{"asset": "ETH", "observed_ms": int(NOW * 1000), "ext": None}]}
    replay._with_outside(other)
    assert other["KXETH15M-A"][0]["ext"] is None


def test_the_day_of_the_week_is_the_same_live_and_in_a_test():
    # 2026-12-26 21:00 UTC is a Saturday (5); half an hour before midnight in
    # New York it is still Saturday there and already Sunday in UTC.
    row = {"asset": "BTC", "ticker": "KXBTC15M-A", "mins_left": 5.0, "yes_bid": 0.5, "yes_ask": 0.52,
           "no_ask": 0.5, "up_prob": 0.51}
    cfg = merge_with_defaults({})
    sat = replay.tick_to_asset({**row, "observed_at": "2026-12-26T21:00:00Z"}, cfg, "2026-12-26T21:15:00Z")
    sun = replay.tick_to_asset({**row, "observed_at": "2026-12-27T04:30:00.123Z"}, cfg, "2026-12-27T04:45:00Z")
    assert (sat["weekdayUtc"], sat["hourUtc"]) == (5, 21) and (sun["weekdayUtc"], sun["hourUtc"]) == (6, 4)
    assert replay.tick_to_asset(row, cfg, "2026-12-26T21:15:00Z")["weekdayUtc"] is None
    blank = crypto15m._blank_asset({"asset": "BTC", "series": "KXBTC15M"}, None)
    assert blank["weekdayUtc"] is None and "weekdayUtc" in script_backtest.CTX_KEYS
    crypto15m._apply_cross_asset([blank], 1798318800.0)           # 2026-12-26 21:00:00 UTC
    assert (blank["weekdayUtc"], blank["hourUtc"]) == (5, 21)
    assert script_docs.field_flag("weekdayUtc") == ""
