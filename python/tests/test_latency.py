"""The order speed test sends real orders, so its rails are pinned here."""
import asyncio
import time
from email.utils import formatdate

import httpx
import pytest

import kalshi_api
import kalshi_auth
import latency
import price_tape as pt
import replay
import service
from config import merge_with_defaults

ASSETS = [
    {"hasMarket": True, "ticker": "FAR", "minsLeft": 9, "yesBid": .90, "yesAsk": .92},
    {"hasMarket": True, "ticker": "LATE", "minsLeft": 1, "yesBid": .50, "yesAsk": .51},
    {"hasMarket": True, "ticker": "EVEN", "minsLeft": 9, "yesBid": .47, "yesAsk": .49},
    {"hasMarket": True, "ticker": "OK", "minsLeft": 9, "yesBid": .40, "yesAsk": .42},
]


class Exchange:
    """Kalshi's engine with its clock 7s ahead of this PC, 60ms away each way."""
    CLOCK = 7.0

    def __init__(self):
        self.calls, self.reduced, self.cancel_error = [], "1.00", None

    async def request(self, method, path, **kw):
        self.calls.append((method, path, kw))
        await asyncio.sleep(0.06)
        ts = int((time.time() + self.CLOCK) * 1000)
        if method == "DELETE":
            if self.cancel_error:
                raise self.cancel_error
            return {"order_id": "o1", "reduced_by": self.reduced, "ts_ms": ts}
        await asyncio.sleep(0.06)
        return {"order_id": "o1", "fill_count": "0.00", "remaining_count": "1.00", "ts_ms": ts}


@pytest.fixture(autouse=True)
def _no_dates_seen():
    kalshi_auth._date_bounds.clear()
    yield
    kalshi_auth._date_bounds.clear()


@pytest.fixture
def ex(monkeypatch):
    x = Exchange()
    monkeypatch.setattr(kalshi_api, "_signed_request", x.request)
    real = asyncio.sleep
    monkeypatch.setattr(latency.asyncio, "sleep", lambda s: real(min(s, .06)))
    return x


def _feed(lag_ms=60, clock=Exchange.CLOCK, n=30):
    for _ in range(n):
        latency.note_feed((time.time() + clock) * 1000 - lag_ms)


def _go(**kw):
    return asyncio.run(latency.run_test(ASSETS, **kw))


def test_every_probe_is_harmless_and_withdrawn(ex):
    out = _go()
    assert out["ok"] and out["latency"]["samples"] == latency.ROUNDS
    posts = [kw["json"] for m, _p, kw in ex.calls if m == "POST"]
    cancels = [c for c in ex.calls if c[0] == "DELETE"]
    assert len(posts) == len(cancels) == latency.ROUNDS
    for b in posts:
        assert (b["ticker"], b["side"], b["price"], b["count"]) == ("EVEN", "bid", "0.0100", "1.00")
        assert b["post_only"] is True and 0 < b["expiration_time"] - time.time() <= 31
    assert all(kw["retry"] is False for m, _p, kw in ex.calls if m == "POST")
    assert len({b["client_order_id"] for b in posts}) == latency.ROUNDS


def test_a_wrong_pc_clock_cancels_out(ex):
    _feed(60)
    s = _go(rounds=3)["latency"]
    assert s["exact"] is True
    assert 100 <= s["delayMs"] <= 220          # 60 in + 60 out, not 7000
    assert latency.engine_now_ms() == pytest.approx((time.time() + 7) * 1000 - 60, abs=40)


def test_without_a_feed_it_is_the_round_trip_and_says_so(ex):
    s = _go(rounds=2)["latency"]
    assert s["exact"] is False and s["delayMs"] == s["roundMs"] >= 115


def test_never_in_paper_and_never_without_a_safe_market(ex, monkeypatch):
    assert asyncio.run(latency.run_test(ASSETS[:2]))["ok"] is False
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PAPER)
    assert _go()["ok"] is False
    assert asyncio.run(service._h_order_speed_test({}))["ok"] is False
    assert ex.calls == []


def test_paused_or_keyless_sends_nothing(ex, monkeypatch):
    monkeypatch.setattr(service.STATE, "paused", True)
    assert "paused" in asyncio.run(service._h_order_speed_test({}))["message"]
    monkeypatch.setattr(service.STATE, "paused", False)
    monkeypatch.setattr(service.STATE, "auth_ok", False)
    assert asyncio.run(service._h_order_speed_test({}))["ok"] is False
    assert ex.calls == []


def test_agents_cannot_reach_it():
    assert not {"orderSpeed", "orderSpeedTest"} & service._MCP_RPC_ALLOWED


def test_a_lost_cancel_or_a_fill_stops_and_says_so(ex):
    ex.cancel_error = kalshi_api.KalshiAPIError(404, "not found")
    out = _go()
    assert not out["ok"] and "expires by itself" in out["message"]
    assert sum(m == "POST" for m, *_ in ex.calls) == 1
    ex.cancel_error, ex.reduced = None, "0.00"
    assert "filled" in _go()["message"]


def test_real_orders_add_samples_and_a_timing_bug_never_loses_the_reply(ex, monkeypatch):
    sell = dict(ticker="T", side="yes", action="sell", count=1, price_cents=50)
    assert asyncio.run(kalshi_api.place_limit_order(**sell))["order_id"] == "o1"
    assert latency.summary()["samples"] == 1
    monkeypatch.setattr(latency, "_load", lambda: 1 / 0)
    assert asyncio.run(kalshi_api.place_limit_order(**sell))["order_id"] == "o1"


def test_nothing_measured_is_none_not_zero():
    assert latency.summary() is None
    latency._path().write_text("{broken")
    assert latency.summary() is None


def test_a_busy_feed_still_remembers_ten_minutes(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(latency.time, "time", lambda: now[0])
    monkeypatch.setattr(latency.time, "monotonic", lambda: now[0] - 999_000)
    latency.note_feed(now[0] * 1000 - 40)               # the one fast delivery
    for _ in range(300):
        now[0] += 1
        for _ in range(20):
            latency.note_feed(now[0] * 1000 - 90)
    assert latency._feed_baseline() == pytest.approx(40)
    now[0] += 301
    for _ in range(20):
        latency.note_feed(now[0] * 1000 - 90)
    assert latency._feed_baseline() == pytest.approx(90)
    assert latency.engine_now_ms() == round(now[0] * 1000 - 90) and latency.clock_source() == "feed"


def test_an_order_is_timed_against_the_clock_the_tape_uses(ex, monkeypatch):
    """A feed that is often late must not make the order look slower."""
    for lag in [60] + [900] * 40:
        latency.note_feed((time.time() + ex.CLOCK) * 1000 - lag)
    assert 100 <= _go(rounds=1)["latency"]["delayMs"] <= 220


def test_old_samples_keep_only_their_round_trip():
    latency._path().write_text('[{"at": 1, "roundMs": 80, "reactMs": 900}]')
    s = latency.summary()
    assert s["exact"] is False and s["delayMs"] == 80


def test_a_retry_wait_is_not_order_speed(monkeypatch):
    class Client:
        calls = 0

        async def request(self, *_a, **_kw):
            Client.calls += 1
            ok = Client.calls > 1
            return httpx.Response(200 if ok else 429, headers={} if ok else {"retry-after": "0.4"},
                                  json={"order_id": "o", "ts_ms": int(time.time() * 1000)})

    async def client():
        return Client()
    monkeypatch.setattr(kalshi_api, "_get_signed_client", client)
    monkeypatch.setattr(kalshi_api, "sign_headers", lambda m, p: {})
    asyncio.run(kalshi_api.place_limit_order(ticker="T", side="yes", action="sell", count=1,
                                             price_cents=50))
    assert Client.calls == 2 and latency.summary()["roundMs"] < 200


# ───────── Kalshi's clock from HTTP dates ───────────────────────────────────

def _http(epoch):
    return formatdate(int(epoch), usegmt=True)


def test_many_dates_narrow_the_clock_and_a_changed_pc_clock_starts_over(monkeypatch):
    assert latency.clock_source() == "coarse"
    base = 1_800_000_000.0
    for i in range(20):                                 # the PC is 3.3s behind Kalshi
        t = base + i * 1.13
        kalshi_auth.note_date(t, t + .08, _http(t + 3.34))
    off, width = kalshi_auth.date_offset()
    assert off == pytest.approx(3.3, abs=.2) and width < .4
    assert latency.clock_source() == "date"
    assert latency.engine_now_ms() == pytest.approx((time.time() + off) * 1000, abs=30)
    kalshi_auth.note_date(base, base + 1.5, _http(base + 50))      # too slow to say anything
    kalshi_auth.note_date(base, base + .1, "nonsense")
    assert kalshi_auth.date_offset() == (off, width)
    kalshi_auth.note_date(base, base + .1, _http(base - 60))
    off, width = kalshi_auth.date_offset()
    assert off < -58 and width > .4 and latency.clock_source() == "coarse"
    assert kalshi_auth._server_offset_ms == 0           # what signing uses is untouched


def test_public_answers_feed_the_clock_unless_cached(monkeypatch):
    answers = [{"x-cache": "Hit from cloudfront"}, {"age": "4"}, {"x-cache": "Miss from cloudfront"}]

    async def client():
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(
            200, json={}, headers={"date": _http(time.time()), **answers.pop(0)})))
    monkeypatch.setattr(kalshi_api, "_get_pub_client", client)
    for want in (0, 0, 1):
        asyncio.run(kalshi_api._pub_get("https://x.test/"))
        assert len(kalshi_auth._date_bounds) == want


def test_a_429_waits_as_long_as_kalshi_says():
    def wait(**h):
        return kalshi_api._wait_after_429(
            httpx.Response(429, headers={k.replace("_", "-"): v for k, v in h.items()}), 5.0)
    assert 1.0 < wait(x_ratelimit_reset="1.0") < 1.3
    assert 2.0 < wait(retry_after="2", x_ratelimit_reset="1.0") < 2.3
    assert wait(retry_after="600") == 10.0
    assert wait() == wait(x_ratelimit_reset="soon") == 5.0


# ───────── the replay applies it ────────────────────────────────────────────

CLOSE = 1783080900.0
START = CLOSE - 300


def _run(quotes, delay, tape=True, **kw):
    cfg = replay._replay_cfg(merge_with_defaults({
        "crypto15m_direction_mode": "favorite", "crypto15m_entry_threshold": 0.8,
        "crypto15m_exit_threshold": 0.4, "crypto15m_entry_style": "taker",
        "crypto15m_stop_slippage_cents": 0, **kw}))
    ticks = [{"asset": "BTC", "observed_at": "2026-07-03 12:00:00",
              "observed_ms": int((START + s) * 1000), "mins_left": 5 - s / 60, "yes_bid": b,
              "yes_ask": a, "no_ask": None, "up_prob": (a + b) / 2, "up_won": 1,
              "sig_close": "2026-07-03T12:15:00Z"} for s, b, a in ((0, .84, .85), (290, .97, .98))]
    t = pt.Tape([[START * 1000 + ms, b, a, None] for ms, b, a in quotes], [])
    st = {}
    out, _n = replay.replay_windows({"KXBTC15M-A": ticks}, cfg, st,
                                    tape_of=(lambda _t: t) if tape else None, delay=delay)
    return out, st


def test_a_slow_order_pays_the_price_it_meets():
    q = [(0, 840, 850), (100, 830, 840)]
    assert _run(q, 0)[0][0]["costCents"] == 85.0
    assert _run(q, .2)[0][0]["costCents"] == 84.0
    assert _run(q, .2, tape=False)[0][0]["costCents"] == 85.0   # a snapshot has no "later"


def test_a_slow_order_can_miss():
    out, st = _run([(0, 840, 850), (100, 950, 960)], .2)
    assert out == [] and st["unfilled"] == 1


def test_a_slow_stop_sells_lower():
    q = [(0, 840, 850), (3_000, 350, 370), (3_100, 200, 220)]
    fast, slow = _run(q, 0)[0][0], _run(q, .2)[0][0]
    assert fast["exitReason"] == slow["exitReason"] == "stop_loss"
    assert fast["pnlUsd"] - slow["pnlUsd"] == pytest.approx(.15, abs=.02)


def test_a_corrected_pc_clock_starts_the_measurement_over(monkeypatch):
    now, step = [1_000_000.0], [0.0]
    monkeypatch.setattr(latency.time, "time", lambda: now[0] + step[0])
    monkeypatch.setattr(latency.time, "monotonic", lambda: now[0] - 999_000)

    def _feed():
        for _ in range(30):
            now[0] += 1
            latency.note_feed(now[0] * 1000 - 50)

    _feed()
    step[0] = 2.0                                       # Windows sets the clock 2 s forward
    _feed()
    assert latency.engine_now_ms() == pytest.approx(now[0] * 1000 - 50, abs=1)
