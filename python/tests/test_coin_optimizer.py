"""Coin Optimizer: bucketing + aggregation logic (pure, network-free)."""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

import coin_optimizer as co
import strategy_generator
import turbine_import
from config import DEFAULT_CONFIG


def test_buckets_cover_24h():
    assert co._buckets(4) == [(0, 4), (4, 8), (8, 12), (12, 16), (16, 20), (20, 24)]
    assert co._buckets(24) == [(0, 24)]
    assert co._buckets(6) == [(0, 6), (6, 12), (12, 18), (18, 24)]
    # invalid granularity falls back to 4
    assert co._buckets(5) == co._buckets(4)


def test_bucket_of():
    b = co._buckets(4)
    assert co._bucket_of(3, b) == (0, 4)
    assert co._bucket_of(4, b) == (4, 8)
    assert co._bucket_of(23, b) == (20, 24)
    assert co._bucket_of(-1, b) is None


def test_hour_of_parses_observed_at():
    assert co._hour_of("2026-07-14 09:31:05") == 9
    assert co._hour_of(None) is None
    assert co._hour_of("garbage") is None


def test_agg_per_contract_and_winrate():
    trades = [{"pnlUsd": 0.30, "won": True}, {"pnlUsd": -0.80, "won": False},
              {"pnlUsd": 0.30, "won": True}]
    a = co._agg(trades)
    assert a["n"] == 3 and a["wins"] == 2
    assert a["winRate"] == round(2 / 3, 4)
    # net cents per contract = mean pnl * 100 (each trade is 1 contract in replay-normalized sweep)
    assert abs(a["netCents"] - (sum(t["pnlUsd"] for t in trades) / 3 * 100)) < 1e-2


def test_agg_empty():
    a = co._agg([])
    assert a["n"] == 0 and a["winRate"] is None
    assert a["netCents"] is None            # no trades is not a 0.0c edge


# ───────── the whole sweep on made-up markets ────────────────────────────

FOLLOW = {"crypto15m_use_rules": True, "crypto15m_entry_style": "taker", "crypto15m_order_size": 5,
          "crypto15m_rules": [{"field": "change5mPct", "op": ">", "value": 0}],
          "crypto15m_rules_no": [{"field": "change5mPct", "op": "<", "value": 0}]}


@pytest.fixture
def sweep(tmp_path, monkeypatch):
    """Markets quoted 49/50c whose 5-minute move is right `hit` of the time."""
    monkeypatch.setattr(co.replay.dbmod, "db_path", lambda: tmp_path / "x.db")

    def _sweep(hit, n=240, strategies=({"name": "follow", "config": FOLLOW},), quiet=0, **kw):
        rng, start, windows = random.Random(2), datetime(2026, 9, 1, tzinfo=timezone.utc), {}
        for i in range(n):
            up, right = rng.random() < .5, rng.random() < hit
            opened = start + timedelta(minutes=45 * i)
            t = {"ticker": f"KXBTC15M-{i:04d}", "asset": "BTC", "mins_left": 10.0, "yes_bid": .49,
                 "yes_ask": .50, "up_prob": .495, "up_won": int(up),
                 # the newest `quiet` markets give no signal, so nobody trades them
                 "change5m_pct": 0.0 if i >= n - quiet else (.1 if up == right else -.1),
                 "observed_at": f"{opened + timedelta(minutes=5):%Y-%m-%d %H:%M:%S}",
                 "sig_close": f"{opened + timedelta(minutes=15):%Y-%m-%dT%H:%M:%SZ}"}
            windows[t["ticker"]] = [t]
        monkeypatch.setattr(co.replay, "load_windows", lambda env, days, assets=None: windows)
        return co.optimize("BTC", strategies=list(strategies), granularity_h=12, **kw)
    return _sweep


def test_a_real_edge_is_picked_and_checked_on_newer_data(sweep):
    r = sweep(.80)
    w = r["coinWinner"]
    assert w["name"] == "follow" and w["n"] == 160 and w["holdout"]["n"] == 80
    assert (r["trainWindows"], r["holdoutWindows"]) == (160, 80)
    assert r["assembled"]["n"] == 80 and r["assembled"]["evLowCents"] > 0
    assert "had no say" in r["caveat"]
    # What is saved is what was scored.
    slot = next(s for s in r["schedule"] if s["winner"])
    assert slot["config"]["crypto15m_entry_style"] == "taker"
    assert r["execution"] == {k: DEFAULT_CONFIG[k] for k in turbine_import.EXIT_KEYS}


def test_no_edge_elects_nobody(sweep):
    r = sweep(.50)
    assert r["coinWinner"] is None and all(s["winner"] is None for s in r["schedule"])
    assert r["assembled"]["n"] == 0 and r["assembled"]["netCents"] is None
    assert r["closest"]["name"] == "follow" and r["luckPct"] > 10


def test_an_empty_holdout_is_said_out_loud(sweep):
    r = sweep(.80, quiet=80)
    assert r["coinWinner"]["holdout"]["n"] == 0 and r["assembled"]["netCents"] is None
    assert r["caveat"].startswith("No held-out trades")
    r = sweep(.80, n=80)              # 26 newer quarter-hours prove nothing
    assert r["holdoutWindows"] == 0 and r["holdoutFrom"] is None
    assert r["coinWinner"]["holdout"] is None and "80 quarter-hours" in r["caveat"]


def test_the_users_own_stop_is_scored_and_returned(sweep):
    r = sweep(.80, base={"crypto15m_exit_threshold": 0.0, "crypto15m_take_profit_cents": 95})
    assert r["execution"]["crypto15m_exit_threshold"] == 0.0
    assert r["execution"]["crypto15m_take_profit_cents"] == 95


def test_strategies_that_only_buy_below_their_stop_are_left_out(sweep):
    cheap = next(g for g in strategy_generator.generate() if g["name"] == "gen meanrev <=35c")
    r = sweep(.5, strategies=[cheap])
    assert (r["strategiesSwept"], r["skippedBelowStop"]) == (0, 1)
    r = sweep(.5, strategies=[cheap], base={"crypto15m_exit_threshold": 0.0})
    assert (r["strategiesSwept"], r["skippedBelowStop"]) == (1, 0)


def _held(p, n, rng, tag=""):
    out = []
    for i in range(n):
        won = rng.random() < p
        out.append({"ticker": f"{tag}{i}", "side": "up", "costCents": p * 100, "won": won,
                    "pnlUsd": (1.0 if won else 0.0) - p, "exitReason": "settlement"})
    return out


def test_an_unbroken_run_of_favorites_is_not_proof():
    trades = [{"ticker": str(i), "side": "up", "costCents": 95.0, "won": True, "pnlUsd": .05,
               "exitReason": "settlement"} for i in range(46)]
    bets = co._fair_bets(trades)
    z = sum(t["pnlUsd"] for t in trades) / co._spread(bets)
    luck = co._luck([bets], [True])
    assert z < 2 and sum(x >= z - 1e-9 for x in luck) > 0.05 * len(luck)


def test_the_luck_bar_is_beaten_by_luck_about_as_often_as_promised():
    rng, beaten, runs = random.Random(7), 0, 150
    for _ in range(runs):
        cells = [_held(p, 60, rng, tag=str(j)) for j, p in enumerate((.3, .5, .5, .7, .9))]
        bets = [co._fair_bets(c) for c in cells]
        best = max(sum(t["pnlUsd"] for t in c) / co._spread(b) for c, b in zip(cells, bets))
        luck = co._luck(bets, [True] * len(bets), draws=99)
        beaten += (1 + sum(x >= best for x in luck)) / 100 <= co._LUCK_LEVEL
    assert beaten / runs <= 0.16      # 10% promised, two standard errors of room
