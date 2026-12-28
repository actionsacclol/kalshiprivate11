"""Kalshi's public series of the settlement index (kalshi_index).

In Paper the coin price was Coinbase's alone. Kalshi publishes, with no key,
the 60-second average of the index its crypto markets settle on; the app now
reads it about once per coin and quarter-hour, measures how far Coinbase's
price stands from it, and knows the final minute from the series itself.
"""
from __future__ import annotations

import asyncio
import random
import time

import httpx
import pytest

import cf_ws
import crypto15m
import db
import kalshi_api
import kalshi_auth
import kalshi_index as ki
import kalshi_ws
import latency
import mcp_workbench
import price_tape as pt
import script_backtest
import script_docs
import spot_ws
from config import merge_with_defaults

run = asyncio.run

CLOSE = 1783080900          # 2026-07-03T12:15:00Z
ISO = "2026-07-03T12:15:00Z"
T, EVENT = "KXBNB15M-26JUL030815-15", "KXBNB15M-26JUL030815"
BNB = {"asset": "BNB", "series": "KXBNB15M", "cg": "binancecoin"}


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    ki.reset()
    # The PC's clock and Kalshi's agree, unless a test says otherwise.
    monkeypatch.setattr(ki, "_skew", lambda: 0)
    yield
    ki.reset()


def _walk(start: float, n: int, seed: int = 7, step_bp: float = 0.6) -> list[float]:
    """A price a second, moving about `step_bp` basis points a second."""
    rng, x, out = random.Random(seed), start, []
    for _ in range(n):
        x *= 1.0 + rng.gauss(0.0, step_bp / 1e4)
        out.append(x)
    return out


def _world(offset_bp: float = 0.0, seconds: int = 900, last: int = CLOSE - 300, noise_bp: float = 0.0,
           seed: int = 7):
    """(the index series Kalshi would publish, the app's samples): a raw index
    walking for `seconds` up to `last`, its 60-second average, and a venue
    price `offset_bp` away from the raw index."""
    first = last - seconds + 1
    raw = dict(zip(range(first, last + 1), _walk(465.0, seconds, seed)))
    series = {t: sum(raw[u] for u in range(t - 59, t + 1)) / 60.0 for t in range(first + 59, last + 1)}
    rng = random.Random(seed + 1)
    samples = [(t, x * (1.0 + offset_bp / 1e4) * (1.0 + rng.gauss(0.0, noise_bp / 1e4))) for t, x in raw.items()]
    return raw, series, samples


def _answer(series: dict, kind: str = "crypto") -> dict:
    return {"type": kind, "is_historical": False,
            "details": {"coin": "BNB", "timeseries": [{"t": t * 1000, "v": v} for t, v in sorted(series.items())]}}


# ── the answer ───────────────────────────────────────────────────────────────

def test_only_a_crypto_series_with_real_numbers_is_read():
    _raw, series, _s = _world(seconds=200)
    assert ki.parse(_answer(series)) == series
    live = _answer(series)
    live["details"]["timeseries"] += [{"t": 5000, "v": 0}, {"t": "x", "v": 1}, {"v": 2}, {"t": 6000, "v": float("nan")},
                                      {"t": 7000, "v": None}, {"t": -1, "v": 3.0}]
    assert ki.parse(live) == series             # a zero or a blank is not a price
    assert ki.parse(_answer(series, kind="bls")) is None        # an economics series is another thing
    assert ki.parse({"type": "crypto", "details": {}}) is None
    assert ki.parse(None) is None and ki.parse([]) is None


class _Pub:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    async def get(self, url, **kw):
        self.calls.append((url, kw))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, json=body, request=httpx.Request("GET", url))


def _pub(monkeypatch, *answers):
    client = _Pub(*answers)

    async def _get_client():
        return client
    monkeypatch.setattr(kalshi_api, "_get_pub_client", _get_client)
    return client


def test_the_reader_asks_once_unsigned_and_says_how_much_came_back(monkeypatch):
    _raw, series, _s = _world(seconds=200)
    client = _pub(monkeypatch, (200, {"live_data": _answer(series)}))
    live, size, status = run(kalshi_api.fetch_event_live_data(EVENT))
    assert status == 200 and ki.parse(live) == series and size > 1000
    (url, kw), = client.calls
    assert url == f"{kalshi_api.PUBLIC_BASE}/live_data/events/{EVENT}" and not kw      # no parameter, no header of ours
    # A missing series, a refusal and a broken body are answers with nothing in them.
    for status, body in ((404, {"error": "not found"}), (429, {}), (200, {"live_data": 5}), (200, [])):
        _pub(monkeypatch, (status, body))
        got = run(kalshi_api.fetch_event_live_data(EVENT))
        assert got[0] is None and got[2] == status
    # No answer in time is None, and it is asked once: no retry of 160 KB.
    client = _pub(monkeypatch, httpx.ConnectTimeout("slow"), (200, {"live_data": _answer(series)}))
    assert run(kalshi_api.fetch_event_live_data(EVENT)) is None and len(client.calls) == 1


@pytest.mark.parametrize("bad", ["", "a/b", "../markets", "KXBTC15M?x=1", "KX BTC", "x" * 90, None])
def test_only_a_ticker_becomes_part_of_the_address(monkeypatch, bad):
    client = _pub(monkeypatch)
    assert run(kalshi_api.fetch_event_live_data(bad)) is None and client.calls == []


# ── the gap ──────────────────────────────────────────────────────────────────

def test_the_gap_is_the_venues_distance_from_the_index():
    for offset in (-5.25, 0.0, 2.3):
        _raw, series, samples = _world(offset)
        gap, n = ki.measure_gap(series, samples, max(series))
        assert gap == pytest.approx(offset, abs=0.01) and n == ki.GAP_WINDOW_SEC


def test_a_burst_on_one_venue_does_not_move_the_gap():
    _raw, series, samples = _world(-4.0)
    last = max(series)
    spiked = [(t, p * 1.01 if last - 40 <= t <= last - 20 else p) for t, p in samples]    # 100 bp for 20 s
    gap, _n = ki.measure_gap(series, spiked, last)
    assert gap == pytest.approx(-4.0, abs=0.3)


def test_a_pc_clock_that_is_off_is_lined_up_with_kalshis(monkeypatch):
    """FAILED before: in Paper the samples are stamped on the PC's own clock.
    Twenty seconds off in a trending market, the series was compared with the
    wrong seconds and a gap of a basis point and more appeared from nothing."""
    last = CLOSE - 300
    first = last - 899
    raw = {t: 465.0 * (1.0 + 1e-5 * (t - first)) for t in range(first, last + 1)}        # 30 bp per 5 minutes
    series = {t: sum(raw[u] for u in range(t - 59, t + 1)) / 60.0 for t in range(first + 59, last + 1)}
    ahead = [(t + 20, x) for t, x in raw.items()]             # the same prices, stamped by a clock 20 s ahead
    wrong, _n = ki.measure_gap(series, ahead, last)
    assert abs(wrong) > 1.5                                   # a "gap" that is only the trend
    right, _n = ki.measure_gap(series, ahead, last, skew=20)
    assert right == pytest.approx(0.0, abs=0.01)
    monkeypatch.setattr(ki, "_skew", lambda: 20)
    ki.take("BNB", series, float(last + 22), ahead)
    assert ki.view("BNB", float(last + 22))["gapBp"] == pytest.approx(0.0, abs=0.01) and ki.shift("BNB", last + 22.0) == 1.0
    # Too far off to line anything up: nothing is measured, nothing is moved.
    ki.reset()
    monkeypatch.setattr(ki, "_skew", lambda: None)
    ki.take("BNB", series, float(last + 2), [(t, x * 0.9995) for t, x in raw.items()])
    assert ki.view("BNB", float(last + 2))["gapBp"] is None
    assert ki.settle_partial("BNB", CLOSE, float(CLOSE - 10), ahead, 1.0) is None


def test_the_skew_is_the_sample_clock_against_the_engine_clock(monkeypatch):
    monkeypatch.undo()                                        # the real _skew
    ki.reset()
    monkeypatch.setattr(kalshi_auth, "server_now", lambda: 1_000_020.4)
    monkeypatch.setattr(latency, "engine_now_ms", lambda: 1_000_000_000)
    assert ki._skew() == 20
    monkeypatch.setattr(latency, "engine_now_ms", lambda: 1_000_000_000 - 900_000)
    assert ki._skew() is None                                 # a quarter of an hour: not a clock to line up by


def test_the_final_minute_is_counted_on_kalshis_clock(monkeypatch):
    raw, samples, r, now = _final(-5.25, read_left=25, now_left=10)
    want_sum, want_n = ki.settle_partial("BNB", CLOSE, float(now), samples, 1.0)
    # The same world seen from a PC whose clock is 20 s ahead.
    monkeypatch.setattr(ki, "_skew", lambda: 20)
    psum, n = ki.settle_partial("BNB", CLOSE, float(now + 20), [(t + 20, x) for t, x in samples], 1.0)
    assert n == want_n and psum == pytest.approx(want_sum, rel=1e-12)


def test_too_little_overlap_measures_nothing():
    _raw, series, samples = _world(-4.0)
    last = max(series)
    assert ki.measure_gap(series, samples[-150:], last) is None        # under 120 seconds with a full minute behind them
    assert ki.measure_gap(series, [], last) is None
    assert ki.measure_gap({}, samples, last) is None
    # A feed that was silent half of each minute gives no 60-second mean to compare.
    assert ki.measure_gap(series, [s for s in samples if s[0] % 60 < 25], last) is None


def test_the_price_is_moved_only_by_a_clear_recent_gap():
    now = float(CLOSE - 290)
    for offset, by in ((-5.25, 1 - 5.25e-4), (2.3, 1 + 2.3e-4), (0.6, 1.0), (-0.9, 1.0), (16.0, 1.0)):
        ki.reset()
        _raw, series, samples = _world(offset)
        ki.take("BNB", series, now, samples)
        assert ki.shift("BNB", now) == pytest.approx(by, abs=2e-6)
        assert ki.view("BNB", now)["gapBp"] == pytest.approx(offset, abs=0.01)     # shown either way
    # A measurement from before the last quarter-hour says nothing about now.
    ki.reset()
    _raw, series, samples = _world(-5.25)
    ki.take("BNB", series, now, samples)
    assert ki.shift("BNB", now + ki.GAP_KEEP_SEC + 1) == 1.0
    assert ki.view("BNB", now + ki.GAP_KEEP_SEC + 1) == {"avg60": None, "ageSec": None, "gapBp": None}
    assert ki.shift("ETH", now) == 1.0          # a coin never read


def test_the_newest_value_is_shown_with_its_age_and_only_while_it_is_new():
    _raw, series, samples = _world(-5.25)
    last = max(series)
    ki.take("BNB", series, last + 2.0, samples)
    seen = ki.view("bnb", last + 2.0)
    assert seen["avg60"] == series[last] and seen["ageSec"] == 2.0
    late = ki.view("BNB", last + 31.0)
    assert late["avg60"] is None and late["ageSec"] is None and late["gapBp"] is not None
    # Only the last quarter-hour is kept.
    assert min(ki._coin("BNB").series) >= last - 900


# ── the final minute ─────────────────────────────────────────────────────────

def _final(offset_bp: float, read_left: int, now_left: int):
    """A market closing at CLOSE, the series read `read_left` seconds before
    it, asked `now_left` seconds before it."""
    raw, series, samples = _world(offset_bp, seconds=600, last=CLOSE - 1)
    r, now = CLOSE - read_left, CLOSE - now_left
    known = {t: v for t, v in series.items() if t <= r}
    ki.take("BNB", known, float(r), [s for s in samples if s[0] <= r])
    return raw, [s for s in samples if s[0] <= now], r, now


def test_the_prints_in_so_far_come_from_the_series_itself():
    raw, samples, r, now = _final(-5.25, read_left=25, now_left=10)
    by = 1 - 5.25e-4
    psum, count = ki.settle_partial("BNB", CLOSE, float(now), samples, by)
    assert count == 50                                          # the seconds close-60 .. close-11
    assert psum == pytest.approx(sum(raw[u] for u in range(CLOSE - 60, now)), rel=1e-9)


def test_a_steady_venue_gap_cancels_in_the_final_minute():
    """With the price left as it comes (no shift), what the model adds up for
    the whole minute is still the index's: as many samples go out as come in."""
    raw, samples, r, now = _final(-5.25, read_left=25, now_left=10)
    spot = dict(samples)[now]
    psum, count = ki.settle_partial("BNB", CLOSE, float(now), samples, 1.0)
    whole = psum + (60 - count) * spot                          # what settlement_up_prob counts as the minute
    true = sum(raw[u] for u in range(CLOSE - 60, now)) + (60 - count) * raw[now]
    assert whole / 60 == pytest.approx(true / 60, rel=2e-7)     # 0.002 bp; the venue gap is 5.25
    # The feed's own count of the same seconds is off by the whole gap.
    own = sum(p for t, p in samples if CLOSE - 60 <= t < now) + (60 - count) * spot
    assert abs(own / true - 1) * 1e4 == pytest.approx(5.25, abs=0.05)


def test_no_value_from_this_final_minute_means_no_partial():
    raw, samples, r, now = _final(-5.25, read_left=70, now_left=30)     # read before the minute began
    assert ki.settle_partial("BNB", CLOSE, float(now), samples, 1.0) is None
    ki.reset()
    raw, samples, r, now = _final(-5.25, read_left=25, now_left=10)
    assert ki.settle_partial("ETH", CLOSE, float(now), samples, 1.0) is None       # another coin
    assert ki.settle_partial("BNB", CLOSE + 900, float(now), samples, 1.0) is None  # the next market
    assert ki.settle_partial("BNB", CLOSE, float(now), samples, 0.0) is None
    # The app was not watching the seconds just before the minute: nothing to take out.
    holes = [s for s in samples if not CLOSE - 80 <= s[0] < CLOSE - 60]
    assert ki.settle_partial("BNB", CLOSE, float(now), holes, 1.0) is None


def test_a_value_from_the_last_second_is_the_whole_minute():
    raw, samples, r, now = _final(-5.25, read_left=1, now_left=1)
    psum, count = ki.settle_partial("BNB", CLOSE, float(now), samples, 1.0)
    assert count == 60 and psum / 60 == pytest.approx(sum(raw[u] for u in range(CLOSE - 60, CLOSE)) / 60, rel=1e-12)


# ── how sure the price is ────────────────────────────────────────────────────

def test_the_price_has_a_stated_uncertainty_only_where_it_was_measured():
    now = float(CLOSE - 290)
    assert ki.basis_sd_bp("BNB", now) is None                   # nothing measured: nothing claimed
    # A steady gap, applied: the floor, half a basis point.
    _raw, series, samples = _world(-5.25)
    ki.take("BNB", series, now, samples)
    assert ki.basis_sd_bp("BNB", now) == pytest.approx(0.5, abs=0.01)
    # A noisy venue: the spread it showed widens it.
    ki.reset()
    _raw, series, samples = _world(-5.25, noise_bp=8.0)
    ki.take("BNB", series, now, samples)
    c = ki._coin("BNB")
    assert c.gap_mad > 0.3 and ki.basis_sd_bp("BNB", now) == pytest.approx(
        (0.25 + (1.5 * 1.4826 * c.gap_mad) ** 2) ** 0.5, abs=0.002)
    # A gap that was measured and not applied is still there: it is part of the doubt.
    ki.reset()
    _raw, series, samples = _world(0.8)
    ki.take("BNB", series, now, samples)
    assert ki.shift("BNB", now) == 1.0 and ki.basis_sd_bp("BNB", now) == pytest.approx((0.25 + 0.64) ** 0.5, abs=0.01)
    assert ki.basis_sd_bp("BNB", now + ki.GAP_KEEP_SEC + 1) is None     # too old to say anything


def test_only_the_seconds_not_read_from_the_series_carry_the_doubt():
    assert ki.open_share("BNB", CLOSE) == 1.0                   # nothing read
    _final(-5.25, read_left=70, now_left=30)                    # read before the minute began
    assert ki.open_share("BNB", CLOSE) == 1.0
    ki.reset()
    _final(-5.25, read_left=30, now_left=20)                    # 31 of the 60 prints are in the value read
    assert ki.open_share("BNB", CLOSE) == pytest.approx(29 / 60)
    assert ki.open_share("BNB", CLOSE + 900) == 1.0             # the next market: none of its minute
    ki.reset()
    _final(-5.25, read_left=1, now_left=1)
    assert ki.open_share("BNB", CLOSE) == 0.0


def test_the_model_is_less_sure_by_what_the_price_may_be_off():
    """FAILED before (live check, BNB, 2026-12-25): Coinbase's price 0.7 bp over
    the strike with 11 s left read "100% Up". The market said 8% and it settled
    Down: the index stood 0.9 bp from where Coinbase put it."""
    strike, spot, sigma = 464.51, 464.51 * (1 + 0.7e-4), 0.0002
    psum, n = 49 * spot, 49
    sure = crypto15m.settlement_up_prob(spot, strike, sigma, 11 / 60, partial_sum=psum, partial_count=n)
    honest = crypto15m.settlement_up_prob(spot, strike, sigma, 11 / 60, partial_sum=psum, partial_count=n,
                                          basis_sd=0.5e-4)
    assert sure > 0.999 and 0.85 < honest < 0.95
    # Never the other way: it only moves the answer toward one half, on both sides.
    below = 464.51 * (1 - 0.7e-4)
    assert crypto15m.settlement_up_prob(below, strike, sigma, 11 / 60, partial_sum=49 * below, partial_count=49,
                                        basis_sd=0.5e-4) == pytest.approx(1 - honest, abs=1e-4)
    # Before the final minute too, and nothing changes where nothing was measured.
    far = crypto15m.settlement_up_prob(spot, strike, sigma, 5.0)
    assert 0.5 < crypto15m.settlement_up_prob(spot, strike, sigma, 5.0, basis_sd=2e-4) < far
    assert crypto15m.settlement_up_prob(spot, strike, sigma, 5.0, basis_sd=0.0) == far
    assert crypto15m.settlement_up_prob(spot, strike, sigma, 5.0, basis_sd=None) == far


# ── when it reads ────────────────────────────────────────────────────────────

NOW = float(CLOSE - 9 * 60)


def test_one_read_per_market_for_the_gap_shortly_before_the_entry_window():
    ready = dict(event=EVENT, samples=400)
    # Measured once already: the next market is read as its entry window nears, not before.
    c = ki._coin("BNB")
    c.gap_bp, c.gap_at, c.event = -4.0, NOW - 900, "KXBNB15M-EARLIER"
    assert not ki.want("BNB", 14.0, NOW, **ready)
    assert not ki.want("BNB", 9.6, NOW, **ready)
    assert ki.want("BNB", 9.5, NOW, **ready)
    assert ki.want("BNB", 13.5, NOW, entry_min=12.0, **ready)       # a longer entry window starts earlier
    c.event = EVENT                                                 # this market has been read
    for mins in (9.0, 5.0, 2.0, 1.2):
        assert not ki.want("BNB", mins, NOW, **ready)
    # Never measured (the app has just started): at once, whatever the minute.
    ki.reset()
    assert ki.want("BNB", 14.0, NOW, **ready)


def test_no_read_the_app_could_not_measure_against():
    assert not ki.want("BNB", 5.0, NOW, event=EVENT, samples=0)
    assert not ki.want("BNB", 5.0, NOW, event=EVENT, samples=179)
    assert ki.want("BNB", 5.0, NOW, event=EVENT, samples=180)
    assert not ki.want("BNB", None, NOW, event=EVENT, samples=400)
    assert not ki.want("BNB", 0.0, NOW, event=EVENT, samples=400)


def test_the_final_minute_is_read_once_and_only_while_the_result_is_open():
    c = ki._coin("BNB")
    c.gap_bp, c.gap_at, c.event = -4.0, NOW, EVENT
    assert not ki.want("BNB", 40 / 60, NOW, event=EVENT, undecided=True, samples=400)     # not yet
    assert not ki.want("BNB", 25 / 60, NOW, event=EVENT, undecided=False, samples=400)    # decided: not worth it
    assert ki.want("BNB", 25 / 60, NOW, event=EVENT, undecided=True, samples=400)
    c.final_done = (EVENT, 1)
    assert not ki.want("BNB", 18 / 60, NOW, event=EVENT, undecided=True, samples=400)
    assert not ki.want("BNB", 8 / 60, NOW, event=EVENT, undecided=True, samples=400)
    # Too late to be of use to anyone.
    c.final_done = (EVENT, 0)
    assert not ki.want("BNB", 3 / 60, NOW, event=EVENT, undecided=True, samples=400)
    # The next market starts its own count.
    c.final_done = (EVENT, 1)
    assert ki.want("BNB", 25 / 60, NOW, event="KXBNB15M-NEXT", undecided=True, samples=400)


def test_a_gap_too_old_to_use_is_measured_again_at_once():
    """FAILED before: with a gap from three hours ago (the page was closed) the
    next read waited until 9.5 minutes were left: up to five minutes on the
    unmoved price, then a step just before the entry window."""
    ready = dict(event=EVENT, samples=400)
    c = ki._coin("BNB")
    c.gap_bp, c.gap_at, c.event = -4.0, NOW - 3 * 3600, "KXBNB15M-EARLIER"
    assert ki.shift("BNB", NOW) == 1.0
    assert ki.want("BNB", 14.0, NOW, **ready)
    c.gap_at = NOW - 600                         # still in use: wait for the entry window
    assert not ki.want("BNB", 14.0, NOW, **ready)


def test_a_failing_endpoint_is_left_alone_and_the_allowance_is_shared(monkeypatch):
    ready = dict(event=EVENT, samples=400)
    c = ki._coin("BNB")
    c.busy = True
    assert not ki.want("BNB", 5.0, NOW, **ready)
    c.busy, c.fails, c.tried_at = False, 1, NOW - 30
    assert not ki.want("BNB", 5.0, NOW, **ready)          # a minute after a failure
    c.tried_at = NOW - 61
    assert ki.want("BNB", 5.0, NOW, **ready)
    c.parked_until = NOW + 500
    assert not ki.want("BNB", 5.0, NOW, **ready)
    c.parked_until = 0.0
    ki._spent.append((time.time(), ki.MAX_BYTES_DAY - ki._FINAL_BYTES_DAY, False))
    assert not ki.want("BNB", 5.0, NOW, **ready) and not ki.want("ETH", 5.0, NOW, **ready)
    ki._spent.clear()
    ki._spent.append((time.time() - 86401, ki.MAX_BYTES_DAY, False))        # a day ago: gone
    assert ki.want("BNB", 5.0, NOW, **ready) and ki.bytes_today() == 0


def test_final_minute_reads_cannot_use_up_the_gap_reads_allowance():
    """FAILED before: one pot. Around the clock the final-minute reads emptied
    it, and for hours a day no gap was measured with the switch still on."""
    ready = dict(event=EVENT, samples=400)
    final = dict(event=EVENT, undecided=True, samples=400)
    ki._coin("BNB").event = "KXBNB15M-EARLIER"
    ki._spent.append((time.time(), ki._FINAL_BYTES_DAY, True))
    assert not ki.want("BNB", 25 / 60, NOW, **final)            # their own part is spent
    assert ki.want("BNB", 5.0, NOW, **ready)                    # the gap reads go on
    assert ki.bytes_today(final=True) == ki._FINAL_BYTES_DAY and ki.bytes_today(final=False) == 0
    # Both parts together are the figure the Privacy page and the switch state.
    assert ki.MAX_BYTES_DAY == 150_000_000 and 7 * 96 * 160_000 < ki.MAX_BYTES_DAY - ki._FINAL_BYTES_DAY


def test_a_read_stores_the_series_measures_the_gap_and_counts_its_bytes(monkeypatch):
    _raw, series, samples = _world(-5.25)
    last = max(series)
    monkeypatch.setattr(kalshi_auth, "server_now", lambda: last + 2.0)
    monkeypatch.setattr(spot_ws, "samples", lambda asset: samples if asset == "BNB" else [])
    asked = []

    async def live(event):
        asked.append(event)
        return _answer(series), 160_000, 200
    monkeypatch.setattr(kalshi_api, "fetch_event_live_data", live)
    assert run(ki.refresh("BNB", EVENT)) is True and asked == [EVENT]
    assert ki.bytes_today(final=False) == 160_000 and ki.bytes_today(final=True) == 0
    c = ki._coin("BNB")
    assert c.gap_bp == pytest.approx(-5.25, abs=0.01) and c.event == EVENT and not c.busy and c.fails == 0
    assert ki.bytes_today() == 160_000
    assert ki.stats()["coins"]["BNB"]["gapBp"] == c.gap_bp


def test_a_read_that_gave_nothing_changes_no_price(monkeypatch):
    monkeypatch.setattr(kalshi_auth, "server_now", lambda: NOW)
    answers = iter([None, None, None, ({"type": "bls"}, 4000, 200), (None, 30, 404)])

    async def live(_event):
        return next(answers)
    monkeypatch.setattr(kalshi_api, "fetch_event_live_data", live)
    c = ki._coin("BNB")
    for n in (1, 2):
        assert run(ki.refresh("BNB", EVENT)) is False and c.fails == n and c.parked_until == 0.0
    run(ki.refresh("BNB", EVENT))
    assert c.fails == 3 and c.parked_until == NOW + 600            # three in a row: left alone for ten minutes
    for _ in range(2):                                              # another kind of data, and "no such series"
        c.parked_until = 0.0
        assert run(ki.refresh("BNB", EVENT)) is False and c.parked_until == NOW + 600
    assert ki.view("BNB", NOW) == {"avg60": None, "ageSec": None, "gapBp": None} and ki.shift("BNB", NOW) == 1.0
    assert not c.busy and c.event == ""

    async def boom(_event):
        raise RuntimeError("boom")
    monkeypatch.setattr(kalshi_api, "fetch_event_live_data", boom)
    assert run(ki.refresh("BNB", EVENT)) is False and not c.busy    # never raises into a pass


def test_a_due_read_runs_in_the_background_and_never_twice_at_once(monkeypatch):
    _raw, series, samples = _world(-5.25)
    last = max(series)
    monkeypatch.setattr(kalshi_auth, "server_now", lambda: last + 2.0)
    monkeypatch.setattr(spot_ws, "samples", lambda asset: samples)
    started = []

    async def live(event):
        started.append(event)
        await asyncio.sleep(0)
        return _answer(series), 160_000, 200
    monkeypatch.setattr(kalshi_api, "fetch_event_live_data", live)

    async def go():
        first = ki.kick("BNB", EVENT, 5.0, last + 2.0, samples=400)
        again = ki.kick("BNB", EVENT, 5.0, last + 2.0, samples=400)      # the same pass, or the next one
        assert ki.shift("BNB", last + 2.0) == 1.0                         # nothing waited for the answer
        await asyncio.gather(*list(ki._tasks))
        return first, again
    assert run(go()) == (True, False) and started == [EVENT]
    assert ki.shift("BNB", last + 2.0) == pytest.approx(1 - 5.25e-4, abs=1e-6)
    assert not ki.kick("BNB", "", 5.0, last + 20.0, samples=400)          # no event ticker, no read
    assert not ki.kick("BNB", None, 5.0, last + 20.0, samples=400)


# ── in the snapshot ──────────────────────────────────────────────────────────

@pytest.fixture
def market(tmp_path, monkeypatch):
    """One BNB market five minutes from its close, in a Paper account, with a
    Coinbase feed price of 465.00 and an order book at 44/45."""
    start = float(CLOSE - 300)
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "krypt.db")
    monkeypatch.setattr(kalshi_auth, "_current_env", kalshi_auth.PAPER)
    monkeypatch.setattr(kalshi_auth, "server_now", lambda: start)
    monkeypatch.setattr(pt, "_enabled", False)
    monkeypatch.setattr(crypto15m, "SERIES", [BNB])
    monkeypatch.setattr(crypto15m, "known_windows", {})
    monkeypatch.setattr(crypto15m, "_window_open", {})
    monkeypatch.setattr(crypto15m, "_event_of", {})
    monkeypatch.setattr(crypto15m, "_spot_cache", {"at": 0.0, "spots": {}, "source": "none"})
    monkeypatch.setattr(kalshi_ws, "ticker_quote", lambda _t: None)
    monkeypatch.setattr(latency, "engine_now_ms", lambda: int(start * 1000))
    state = {"cf": {}, "cb": {"BNB": 465.0}, "kicks": [], "start": start}
    monkeypatch.setattr(cf_ws, "fresh_spots", lambda: dict(state["cf"]))
    monkeypatch.setattr(spot_ws, "fresh_spots", lambda: dict(state["cb"]))
    monkeypatch.setattr(spot_ws, "samples", lambda asset: [(0, 1.0)] * 400)

    async def rest(_client):
        return {"BNB": 464.0}
    monkeypatch.setattr(crypto15m, "_SPOT_SOURCES", [("coinbase", rest)])

    async def markets(**_k):
        return [{"ticker": T, "event_ticker": EVENT, "close_time": ISO, "floor_strike": 465.0,
                 "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.41", "no_ask_dollars": "0.60"}], ""
    monkeypatch.setattr(kalshi_api, "fetch_markets", markets)

    async def top(_ticker, **_k):
        return {"yes_bid_cents": 44.0, "yes_ask_cents": 45.0, "yes_bid_size": 10.0, "yes_ask_size": 10.0,
                "read_ms": int(start * 1000)}
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", top)
    monkeypatch.setattr(ki, "kick", lambda *a, **k: state["kicks"].append((a, k)) or True)
    ki.touch()                                  # the 15m page is open

    def snap(**cfg):
        monkeypatch.setattr(crypto15m, "_snapshot_cache", {"at": 0.0, "data": None})
        return run(crypto15m.snapshot({"crypto15m_indicator_detect": False, **cfg}))["assets"][0]
    state["snap"] = snap
    return state


def _measured(offset_bp: float, now: float) -> None:
    _raw, series, samples = _world(offset_bp, last=int(now) - 2)
    ki.take("BNB", series, now, samples)


def test_a_coin_priced_from_coinbase_is_moved_onto_the_index_and_says_so(market):
    a = market["snap"]()
    # Nothing measured yet: the price is Coinbase's as it comes, and a read is started.
    assert (a["spotUsd"], a["spotSource"], a["spotVsIndexBp"], a["indexAvg60Usd"]) == (465.0, "coinbase-ws", None, None)
    (args, kw), = market["kicks"]
    assert args[:2] == ("BNB", EVENT) and args[2] == 5.0 and kw == {"entry_min": 8.0, "undecided": True, "samples": 400}
    _measured(-5.25, market["start"])
    a = market["snap"]()
    assert a["spotSource"] == "coinbase-ws+index" and a["spotVsIndexBp"] == pytest.approx(-5.25, abs=0.01)
    assert a["spotUsd"] == pytest.approx(465.0 / (1 - 5.25e-4), rel=1e-9)          # 24 cents of BNB higher
    assert a["indexAvg60Usd"] is not None and a["indexAgeSec"] == 2.0
    # Everything worked out from the price follows it: the move from the strike is now up.
    assert a["deltaSignedPct"] == pytest.approx(5.25e-4, rel=0.01) and a["strikeUsd"] == 465.0


def test_a_small_gap_is_shown_and_the_price_left_alone(market):
    _measured(0.6, market["start"])
    a = market["snap"]()
    assert (a["spotUsd"], a["spotSource"]) == (465.0, "coinbase-ws")
    assert a["spotVsIndexBp"] == pytest.approx(0.6, abs=0.01)


def test_the_index_itself_and_a_polled_price_are_never_moved(market):
    _measured(-5.25, market["start"])
    market["cf"]["BNB"] = 465.3                 # a Live account's feed: the settlement index itself
    a = market["snap"]()
    assert (a["spotUsd"], a["spotSource"], a["spotVsIndexBp"], a["indexAvg60Usd"]) == (465.3, "kalshi-cf", None, None)
    assert market["kicks"] == []                # and nothing is read for it
    market["cf"].clear()
    market["cb"].clear()                        # the Coinbase feed is down: the polled price
    a = market["snap"]()
    assert (a["spotUsd"], a["spotSource"], a["spotVsIndexBp"]) == (464.0, "coinbase", None)
    assert market["kicks"] == []


def test_the_windows_first_price_follows_the_level_the_spot_is_on(market):
    """FAILED before: the first price of a window was kept as it was shown, so
    when the gap arrived mid-window the coin "moved" by the gap against it."""
    a = market["snap"]()
    assert a["open15mUsd"] == 465.0 == a["spotUsd"]
    _measured(-5.25, market["start"])
    a = market["snap"]()
    assert a["spotSource"] == "coinbase-ws+index"
    assert a["open15mUsd"] == pytest.approx(a["spotUsd"], rel=1e-12)       # the coin has not moved


def test_a_recorded_row_says_when_its_price_was_moved(market, monkeypatch):
    import crypto15m_record as rec
    _measured(-5.25, market["start"])
    a = market["snap"]()
    rows = []
    monkeypatch.setattr(rec.db, "insert_crypto15m_tick", lambda _c, r: rows.append(r))
    assert rec._capture_ticks({"assets": [a], "spotSource": "coinbase-ws+coinbase", "fetchedMs": 1}, "production") == 1
    assert rows[0]["spot_source"] == "coinbase-ws+index" and rows[0]["spot"] == a["spotUsd"]
    # No source of its own (an older snapshot): the snapshot's label, as before.
    rows.clear()
    rec._capture_ticks({"assets": [{**a, "spotSource": None}], "spotSource": "coinbase-ws+coinbase"}, "production")
    assert rows[0]["spot_source"] == "coinbase-ws+coinbase"
    monkeypatch.setattr(pt, "_enabled", True)
    monkeypatch.setattr(pt, "_markets", {})
    pt.on_snapshot([a], 5, crypto15m._parse_close_epoch, "coinbase-ws+coinbase")
    assert pt._markets[T].decisions[0]["spot_source"] == "coinbase-ws+index"


def test_switched_off_nothing_is_read_and_nothing_is_moved(market):
    _measured(-5.25, market["start"])
    a = market["snap"](crypto15m_index_reads=False)
    assert (a["spotUsd"], a["spotSource"], a["spotVsIndexBp"], a["indexAvg60Usd"]) == (465.0, "coinbase-ws", None, None)
    assert market["kicks"] == []
    assert ki.shift("BNB", market["start"]) == 1.0      # for the tape too, which has no settings at hand


def test_the_tapes_own_quote_rows_carry_the_same_price_as_the_snapshot(market, monkeypatch):
    """A Live account whose coin is priced from Coinbase for a while: the
    feed's quote rows and the engine's rows of one market must not hold two
    price levels in the same column."""
    monkeypatch.setattr(cf_ws, "spot", lambda asset: None)
    monkeypatch.setattr(spot_ws, "spot", lambda asset: 465.0)
    assert pt._spot("BNB") == 465.0                     # no gap: as it comes
    _measured(-5.25, market["start"])
    a = market["snap"]()
    assert pt._spot("BNB") == pytest.approx(a["spotUsd"], rel=1e-12)
    monkeypatch.setattr(cf_ws, "spot", lambda asset: 465.3)
    assert pt._spot("BNB") == 465.3                     # the index itself is never moved


def test_nothing_is_read_for_the_recorder_alone(market, monkeypatch):
    """The recorder takes this snapshot every few seconds in every running app.
    Reading the index for it would be 100 MB a day for somebody who never opens
    the 15m page."""
    ki.reset()                                  # nobody has used the prices
    market["snap"]()
    assert market["kicks"] == [] and not ki.in_use()
    # A gap measured while it was in use still moves the price.
    _measured(-5.25, market["start"])
    assert market["snap"]()["spotSource"] == "coinbase-ws+index" and market["kicks"] == []
    # The page asks (service._h_crypto15m): reads go on, and for a while after.
    import service
    asked = []

    async def snapshot(cfg):
        asked.append(ki.in_use())
        return {"assets": []}
    monkeypatch.setattr(service.crypto15m, "snapshot", snapshot)
    run(service._h_crypto15m({}))
    assert asked == [True]
    clock = [time.monotonic()]
    monkeypatch.setattr(ki.time, "monotonic", lambda: clock[0])
    clock[0] += ki._IN_USE_SEC - 1
    assert ki.in_use()
    clock[0] += 2
    assert not ki.in_use()
    # The 15m engine (only when it may enter) and a running script count too.
    import inspect
    import crypto15m_trader
    import script_engine
    engine = inspect.getsource(crypto15m_trader.run_tick)
    assert engine.index("if feature_on:") < engine.index("kalshi_index.touch()") < engine.index("crypto15m.snapshot(cfg)")
    scripts = inspect.getsource(script_engine.run_tick)
    assert scripts.index("if not enabled:") < scripts.index("kalshi_index.touch()") < scripts.index("crypto15m.snapshot(cfg)")
    import crypto15m_record
    assert "touch" not in inspect.getsource(crypto15m_record)


def test_a_market_whose_price_is_decided_gets_no_final_minute_read(market, monkeypatch):
    async def top(_ticker, **_k):
        return {"yes_bid_cents": 98.0, "yes_ask_cents": 99.0, "yes_bid_size": 10.0, "yes_ask_size": 10.0,
                "read_ms": int(market["start"] * 1000)}
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", top)
    market["snap"]()
    assert market["kicks"][-1][1]["undecided"] is False


def test_the_snapshots_model_allows_for_the_measured_doubt(market, monkeypatch):
    async def ind(_asset):
        return {"sigma1m": 0.0002}
    monkeypatch.setattr(crypto15m, "asset_indicators", ind)
    market["cb"]["BNB"] = 465.0 * (1 + 1.0e-4)                  # one basis point over the strike, 5 minutes left
    before = market["snap"](crypto15m_indicator_detect=True)["modelProb"]
    _raw, series, samples = _world(0.0, last=int(market["start"]) - 2, noise_bp=10.0)
    ki.take("BNB", series, market["start"], samples)            # measured: no gap to apply, but a noisy venue
    assert ki.shift("BNB", market["start"]) == 1.0 and ki.basis_sd_bp("BNB", market["start"]) > 0.6
    after = market["snap"](crypto15m_indicator_detect=True)["modelProb"]
    assert 0.5 < after < before
    # The index itself is taken as it is.
    market["cf"]["BNB"] = 465.0 * (1 + 1.0e-4)
    assert market["snap"](crypto15m_indicator_detect=True)["modelProb"] == before
    # Switched off, the model is the one it was.
    market["cf"].clear()
    assert market["snap"](crypto15m_indicator_detect=True, crypto15m_index_reads=False)["modelProb"] == before


def test_a_fault_in_the_index_never_costs_the_pass_its_prices(market, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(ki, "view", boom)
    a = market["snap"]()
    assert a["hasMarket"] and a["spotUsd"] == 465.0 and a["yesBid"] == 0.44


def test_the_final_minute_uses_the_series_when_it_was_read_in_it(market, monkeypatch):
    """Twenty seconds from the close, with the series read ten seconds ago:
    the model is given the prints from the index, not the feed's own count."""
    raw, samples, r, now = _final(-5.25, read_left=30, now_left=20)
    monkeypatch.setattr(kalshi_auth, "server_now", lambda: float(now))
    monkeypatch.setattr(spot_ws, "samples", lambda asset: samples)
    monkeypatch.setattr(spot_ws, "window_partial", lambda *a, **k: (_ for _ in ()).throw(AssertionError("the feed's count")))

    async def ind(_asset):
        return {"sigma1m": 0.0007}
    monkeypatch.setattr(crypto15m, "asset_indicators", ind)
    a = market["snap"](crypto15m_indicator_detect=True)
    assert a["settlePrints"] == 40 and a["modelProb"] is not None
    # Without a read from this minute it is the feed's count, moved by the same gap.
    ki.reset()
    _measured(-5.25, float(CLOSE - 100))        # the gap, from a read before the minute began
    seen = {}

    def partial(asset, close):
        seen["asked"] = (asset, close)
        return 465.0 * 39, 39
    monkeypatch.setattr(spot_ws, "window_partial", partial)
    a = market["snap"](crypto15m_indicator_detect=True)
    assert seen["asked"] == ("BNB", float(CLOSE)) and a["settlePrints"] == 39
    assert a["spotSource"] == "coinbase-ws+index"
    # A Live account whose feed is the index itself, with no print of its own
    # yet: the series' sum is built on Coinbase's samples and is not used.
    ki.reset()
    raw, samples, r, now = _final(-5.25, read_left=30, now_left=20)
    market["cf"]["BNB"] = 465.3
    monkeypatch.setattr(ki, "settle_partial", lambda *a, **k: (_ for _ in ()).throw(AssertionError("used")))
    a = market["snap"](crypto15m_indicator_detect=True)
    assert a["spotSource"] == "kalshi-cf" and a["settlePrints"] == 39


# ── the lists that must know the new fields and the new setting ──────────────

NEW = ("spotSource", "indexAvg60Usd", "indexAgeSec", "spotVsIndexBp")


def test_the_new_fields_are_ctx_fields_only_a_recording_can_fill():
    # spotSource is known live alone. The three index values are kept by the
    # app's own recordings since 7.0.0 (outside_data.ALSO_RECORDED) and are
    # never rebuilt from downloaded history.
    for f in NEW:
        assert f in script_backtest.CTX_KEYS and f in script_docs.FIELD_DOCS
        assert (f in script_backtest.LIVE_ONLY) == (f == "spotSource")
        assert (f in script_backtest.RECORDED_ONLY) == (f != "spotSource")
    assert "spotSource" in script_docs.FIELD_DOCS["spotUsd"]
    assert "terminal-spot" not in script_docs.FIELD_DOCS["modelProb"]


def test_the_setting_is_on_by_default_a_real_switch_and_not_an_agents():
    cfg = merge_with_defaults({})
    assert cfg["crypto15m_index_reads"] is True and ki.enabled(cfg) and ki.enabled({})
    assert merge_with_defaults({"crypto15m_index_reads": 0})["crypto15m_index_reads"] is False
    assert not ki.enabled({"crypto15m_index_reads": False})
    assert "crypto15m_index_reads" in mcp_workbench.PROTECTED


def test_the_feed_keeps_enough_of_its_own_price_to_measure_against():
    assert spot_ws._SAMPLES_MAX >= ki.GAP_WINDOW_SEC + 60 + 120
    c = spot_ws._Client()
    for sec in range(1000, 1700):
        c.prices["BNB"] = (float(sec), 465.0 + sec / 1000)
        c._sample_once(now=float(sec))
    ring = c.samples["BNB"]
    assert len(ring) == spot_ws._SAMPLES_MAX and ring[-1][0] == 1699
