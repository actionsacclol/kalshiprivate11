"""Every starter strategy has to work when a new user presses Test, and none
may promise anything."""
import json
import re
import time
import zlib

import pytest

import db
import market_history as mh
import replay
import script_backtest as sb
import script_docs
import script_engine
import script_sandbox
from config import merge_with_defaults
from script_examples import EXAMPLES

CLOSE = (int(time.time()) // 900 - 8) * 900
CFG = merge_with_defaults({"script_max_open": 99})


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "examples.db")
    db.init_db()


def _save(n=1, price=600, close=CLOSE, up=1):
    """`n` finished markets as the download keeps them, one price a minute."""
    rows = []
    for k in range(n):
        at = close - k * 900
        minutes = [[at - (14 - i) * 60, *[price] * 4, *[price + 10] * 4, 101.0,
                    {"change5m_pct": 0.5, "sigma1m": 0.001}] for i in range(14)]
        rows.append((f"KXBTC15M-{at}", "BTC", at, up, 100.0, zlib.compress(json.dumps(minutes).encode())))
    mh._save(rows)


@pytest.mark.parametrize("ex", EXAMPLES, ids=lambda e: e["id"])
def test_an_example_is_valid_and_plays(ex):
    _save(3)
    assert not script_sandbox.validate(ex["code"])
    assert ex["name"] and ex["description"]
    r = sb.run(CFG, ex["code"], since_days=7)
    assert r["scriptError"] is None
    if ex["group"] == "crypto15m":
        assert r["source"] == "history" and r["windowsScanned"] == 3


HOOK = {"crypto15m": "decide", "signals": "decide_signal", "app": "supervise"}


def test_examples_do_what_their_group_says_and_promise_nothing():
    assert len({e["id"] for e in EXAMPLES}) == len(EXAMPLES)
    for e in EXAMPLES:
        assert f"def {HOOK[e['group']]}(" in e["code"]
        for word in ("profit", "edge", "win rate", "guarantee"):
            assert word not in (e["name"] + e["description"]).lower()


@pytest.mark.parametrize("eid,price,side", [
    ("late-favorite", 850, "up"), ("early-underdog", 200, "up"),
    ("momentum", 550, "up"), ("model-gap", 600, "up"), ("trailing-exit", 500, "up")])
def test_an_example_buys_when_its_moment_comes(eid, price, side):
    _save(price=price)
    code = next(e["code"] for e in EXAMPLES if e["id"] == eid)
    trades = sb.run(CFG, code, since_days=7)["trades"]
    assert trades and trades[0]["side"] == side


def test_the_patient_buyer_waits_below_the_asking_price():
    _save(price=700)
    code = next(e["code"] for e in EXAMPLES if e["id"] == "patient-buyer")
    r = sb.run(CFG, code, since_days=7)
    assert r["fills"]["orders"] == 1 and r["fills"]["unfilled"] == 1


@pytest.mark.parametrize("eid,signal,follows", [
    ("big-sports", {"source": "whale", "category": "sports", "costCents": 60, "dollarValue": 9000}, True),
    ("big-sports", {"source": "whale", "category": "politics", "costCents": 60, "dollarValue": 9000}, False),
    ("big-sports", {"source": "whale", "category": "sports", "costCents": None, "dollarValue": 9000}, False),
    ("news-moves", {"source": "momentum", "category": "politics", "costCents": 50, "ticker": "A"}, True),
    ("news-moves", {"source": "momentum", "category": "sports", "costCents": 50, "ticker": "A"}, False)])
def test_a_signal_example_follows_only_its_own_kind(eid, signal, follows):
    s = script_sandbox.CompiledScript("t", next(e["code"] for e in EXAMPLES if e["id"] == eid), trusted=False)
    act, err = script_engine.sanitize_signal_action(s.call("decide_signal", dict(signal), budget_ms=50))
    assert err is None and (act is not None) == follows
    if eid == "news-moves" and follows:
        assert s.call("decide_signal", dict(signal), budget_ms=50) is None      # once per market


def test_the_ai_pack_teaches_the_same_examples():
    pack = script_docs.build_context_pack(CFG)
    assert all(e["code"] in pack for e in EXAMPLES if e["id"] in ("late-favorite", "momentum", "trailing-exit"))


# ── which prices a test uses ──

BUY = "def decide(ctx):\n    return {'side': 'up', 'price': 'ask'}\n"


def test_downloaded_prices_fill_in_until_there_are_enough_recordings(monkeypatch):
    _save(3)
    own = []
    monkeypatch.setattr(replay, "_settled_markets", lambda *_a: own)
    assert sb.run(CFG, BUY, since_days=7)["source"] == "history"
    own += [{"ticker": f"T{i}", "close": float(i), "up_won": 1, "strike": 1.0, "close_time": "x"} for i in range(2)]
    assert sb._pick_source("production", 7, None) == "history"
    own += [{"close": float(i)} for i in range(2, sb.ENOUGH_WINDOWS)]
    assert sb._pick_source("production", 7, None) == "recorded"


def test_asking_for_recordings_never_mixes_in_downloads():
    _save(3)
    assert sb.run(CFG, BUY, since_days=7, source="recorded")["windowsScanned"] == 0


def test_a_downloaded_test_says_so_and_claims_no_recording():
    _save(3)
    text = " ".join(sb.run(CFG, BUY, since_days=7)["caveats"])
    assert "one price a minute" in text
    assert not re.search("detailed price recording|recorded snapshots", text)
