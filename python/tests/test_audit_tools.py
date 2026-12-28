"""Audit of what an AI agent is told: the research, backtest and script tools.

People let an AI write and judge strategies from these answers, so each of
these was a way for an honest AI to tell its user something false:

  * a backtest's lists were cut to their OLDEST rows, with a count of what was
    missing that was wrong (63 trades missing, "25 more not shown");
  * the 15m backtest was described as "held to settlement" while it sells on
    stops and take-profits, and it could only read the app's own recordings, so
    a user with 2,000 downloaded markets got "0 trades" and no reason;
  * no answer said what data a test ran on, which dates, or what a null range
    means;
  * a NO momentum alert was shown at its YES price beside the NO side's hit
    rate (-10c a contract read as +70c), next to a P&L column in two units;
  * the script guide told a connected agent to "reply with ONLY the code";
  * a misspelt ctx field validated clean and was called live-only.
"""
from __future__ import annotations

import asyncio
import json
import time
import zlib

import pytest

import db
import market_history as mh
import mcp_server
import mcp_workbench as wb
import replay
import script_backtest
import script_docs
import script_engine
import script_sandbox
from config import merge_with_defaults

CLOSE = (int(time.time()) // 900 - 8) * 900


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def app(tmp_path, monkeypatch):
    """A fresh profile, and an engine that answers with whatever the test put
    in `st["results"]` and remembers what it was asked."""
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "tools.db")
    db.init_db()
    st = {"results": {}, "asked": []}

    async def _rpc(method, params):
        st["asked"].append((method, params))
        return st["results"][method]

    hooks = ("get_cfg", "is_authed", "rpc", "emit", "notify_phone", "submit", "cancel")
    before = {k: getattr(mcp_server.HOOKS, k) for k in hooks}
    mcp_server.configure(get_cfg=lambda: merge_with_defaults({}), is_authed=lambda: False,
                         rpc=_rpc, emit=None, notify_phone=None, submit=None, cancel=None)
    yield st
    mcp_server.configure(**before)


def _downloaded(n=3):
    """`n` finished quarter-hours of BTC as a download keeps them."""
    rows = []
    for k in range(n):
        at = CLOSE - k * 900
        minutes = [[at - (14 - i) * 60, *[600] * 4, *[610] * 4, 101.0, {}] for i in range(14)]
        rows.append((f"KXBTC15M-{at}", "BTC", at, 1, 100.0, zlib.compress(json.dumps(minutes).encode())))
    mh._save(rows)


def _trades(n, losing_from=None):
    """One trade a day, oldest first; from `losing_from` on they lose."""
    losing_from = n if losing_from is None else losing_from
    return [{"ticker": f"K-{d}", "asset": "BTC", "side": "up", "costCents": 50.0, "minsLeft": 5.0,
             "won": d < losing_from, "pnlUsd": 0.48 if d < losing_from else -0.52, "contracts": 20,
             "at": f"2026-{1 + d // 28:02d}-{1 + d % 28:02d} 12:00:00", "exitReason": "settlement",
             "cluster": str(d)} for d in range(n)]


def _rows(lst):
    return [x for x in lst if isinstance(x, dict)]


# ── the size guard ──────────────────────────────────────────────────────────

def test_a_backtest_answer_keeps_the_newest_rows_and_counts_what_is_missing():
    res = replay._summarize(_trades(88, losing_from=60), 1, 88, [])
    assert len(res["trades"]) == 50                        # the engine's own cut
    out = wb._backtest_answer("note", res, {})["result"]
    shown = _rows(out["trades"])
    assert [t["ticker"] for t in shown] == [f"K-{d}" for d in range(63, 88)]
    # The sentence stands beside the list (tradesNote), never in it.
    assert out["tradesNote"] == "... 63 older not shown: these are the newest 25 of 88"
    # The curve an agent sees ends where the total does, not at the 25th trade.
    assert _rows(out["equity"])[-1]["value"] == pytest.approx(res["totalPnlUsd"], abs=0.01)
    # It is the whole curve in 25 points, from the first trade on, and says so:
    # a curve is not a list of the newest rows (test_audit2_scripts has the rest).
    assert out["equityNote"].startswith("... 25 points of the whole curve") and "(88 trades)" in out["equityNote"]
    assert _rows(out["equity"])[0] == res["equity"][0] and len(_rows(out["equity"])) == 25
    days = _rows(out["byDay"])
    assert len(days) == 25 and days[-1]["day"] == res["byDay"][-1]["day"]
    assert out["byDayNote"] == "... 63 older not shown: these are the newest 25 of 88"
    assert all(isinstance(x, dict) for key in ("trades", "equity", "byDay") for x in out[key])
    # The recent losing days are the ones shown.
    assert sum(d["pnlUsd"] for d in days) < 0


def test_lists_that_are_newest_first_still_keep_their_head():
    """The Terminal's history has a `trades` list too, newest first."""
    out = wb.trim({"trades": list(range(100))}, 50)
    assert out["trades"][:50] == list(range(50)) and "50 more not shown" in out["trades"][-1]


def test_a_verdict_and_caveats_are_never_cut():
    caveats = [f"caveat {i}" for i in range(40)]
    verdict = {"id": "luck", "text": "Could be luck", "reasons": [f"r{i}" for i in range(40)]}
    res = {"n": 3, "caveats": caveats, "verdict": verdict,
           "signalResult": {"n": 0, "caveats": list(caveats), "verdict": dict(verdict)}}
    assert wb.trim(res, 10) == res
    out = wb._backtest_answer("note", res, {})
    assert list(out)[:2] == ["note", "verdict"] and out["verdict"] == verdict
    assert out["result"]["verdict"] == verdict and out["result"]["caveats"] == caveats
    assert out["result"]["signalResult"]["verdict"] == verdict
    assert out["result"]["signalResult"]["caveats"] == caveats


@pytest.mark.parametrize("tool,method", [(wb.t_backtest_c15, "c15Backtest"),
                                         (wb.t_backtest_signals, "mainBacktest"),
                                         (wb.t_backtest_script, "scriptBacktest")])
def test_every_backtest_tool_passes_the_verdict_through(app, tool, method):
    verdict = {"id": "not_enough", "text": "Not enough data to judge"}
    app["results"][method] = {**replay._summarize(_trades(40), 1, 40, ["a caveat"]),
                              "verdict": verdict, "source": "recorded"}
    out = run(tool({"code": "def decide(ctx):\n    return None\n"}, {}))
    assert out["verdict"] == verdict and "a caveat" in out["result"]["caveats"]
    assert "evLowCents" in out["howToRead"] and out["data"]["sinceDays"] == 60


def test_no_rate_is_reported_over_zero_trades(app):
    empty = replay._summarize([], 1, 0, [])
    app["results"]["scriptBacktest"] = {**empty, "source": "recorded", "signalResult": dict(empty)}
    out = run(wb.t_backtest_script({"code": "def decide_signal(signal):\n    return None\n"}, {}))
    for part in (out["result"], out["result"]["signalResult"]):
        assert part["n"] == 0 and part["winRate"] is None and part["netEvCentsPerContract"] is None


# ── what a test ran on ──────────────────────────────────────────────────────

def test_the_15m_backtest_uses_downloaded_markets_when_nothing_is_recorded(app):
    _downloaded(3)
    app["results"]["c15Backtest"] = replay._summarize([], 1, 21, [])
    out = run(wb.t_backtest_c15({}, {}))
    assert app["asked"] == [("c15Backtest", {"config": {}, "sinceDays": 60, "source": "history"})]
    cover = out["data"]["markets15m"]
    assert cover["used"] == "downloaded" and "nothingToTest" not in cover
    assert cover["downloaded"]["markets"] == 3 and cover["downloaded"]["quarterHours"] == 3
    assert cover["downloaded"]["to"] == wb._iso(CLOSE) and cover["downloaded"]["from"] == wb._iso(CLOSE - 1800)
    assert cover["recorded"] == {"markets": 0, "quarterHours": 0, "from": None, "to": None}
    assert "downloaded 15m markets (one price a minute)" in out["note"]


def test_the_15m_note_no_longer_says_held_to_settlement(app):
    app["results"]["c15Backtest"] = replay._summarize([], 1, 0, [])
    out = run(wb.t_backtest_c15({}, {}))
    assert "held to settlement" not in out["note"]
    assert "stops" in out["note"] and "take-profits" in out["note"]
    desc = mcp_server._BY_NAME["backtest_crypto15m"].description
    assert "stops" in desc and "take-profits" in desc


def test_zero_trades_on_an_empty_profile_comes_with_the_reason(app):
    app["results"]["c15Backtest"] = replay._summarize([], 1, 0, [])
    out = run(wb.t_backtest_c15({}, {}))
    assert app["asked"][0][1]["source"] == "recorded"
    why = out["data"]["markets15m"]["nothingToTest"]
    assert "No finished 15m markets" in why and "Only the user can download" in why
    app["results"]["mainBacktest"] = replay._summarize([], 1, 0, [])
    why = run(wb.t_backtest_signals({}, {}))["data"]["signals"]["nothingToTest"]
    assert "only while it runs" in why and "download does not bring any" in why


def test_an_asked_for_source_is_used_and_an_empty_one_points_at_the_other(app):
    _downloaded(2)
    app["results"]["c15Backtest"] = replay._summarize([], 1, 0, [])
    out = run(wb.t_backtest_c15({"source": "recorded"}, {}))
    assert app["asked"][0][1]["source"] == "recorded"
    assert 'pass source="downloaded"' in out["data"]["markets15m"]["nothingToTest"]
    with pytest.raises(mcp_server.ToolError):
        run(wb.t_backtest_c15({"source": "https://example.com"}, {}))


def test_the_script_backtest_says_which_data_it_ran_on(app):
    _downloaded(3)
    with db.get_db() as conn:
        conn.execute("INSERT INTO whale_trades (trade_id, ticker, price, resolved, outcome_correct) "
                     "VALUES ('a','X',0.6,1,1)")
    both = "def decide(ctx):\n    return None\n\ndef decide_signal(signal):\n    return None\n"
    app["results"]["scriptBacktest"] = {**replay._summarize([], 1, 21, []), "source": "history"}
    out = run(wb.t_backtest_script({"code": both}, {}))
    assert "recorded resolved windows" not in out["note"]
    assert out["data"]["markets15m"]["used"] == "downloaded"
    assert out["data"]["signals"]["whales"] == {
        "recorded": 1, "settled": 1, "from": out["data"]["signals"]["whales"]["from"],
        "to": out["data"]["signals"]["whales"]["to"]}
    assert "nothingToTest" not in out["data"]["signals"]
    # A script that only follows signals has no 15m test, and is told so.
    app["results"]["scriptBacktest"] = {**replay._summarize([], 1, 0, []), "source": "recorded"}
    out = run(wb.t_backtest_script({"code": "def decide_signal(signal):\n    return True\n"}, {}))
    assert "no decide()" in out["note"] and "markets15m" not in out["data"]


def test_the_inventory_counts_downloaded_history(app):
    _downloaded(4)
    app["results"]["collectionStats"] = {"c15": {"windows": 0, "recent": list(range(30))}}
    out = run(wb.t_inventory({}, {}))
    got = out["downloaded"]
    assert got["markets15m"] == 4 and got["to"] == mh._iso(CLOSE) and got["signalMoments"] == 0
    assert "Only the user" in got["note"]
    assert len(out["c15"]["recent"]) == 11           # still cut, newest first


def test_the_pick_rule_in_the_texts_is_the_code_s():
    for name in ("backtest_crypto15m", "backtest_script"):
        assert f"({script_backtest.ENOUGH_WINDOWS} quarter-hours)" in mcp_server._BY_NAME[name].description
        assert "source" in mcp_server._BY_NAME[name].schema["properties"]
    assert f"{script_backtest.ENOUGH_WINDOWS} quarter-hours" in wb._SOURCE_ARG["description"]


# ── how to read it: each claim, against the engine ──────────────────────────

def _clusters(wins, losses):
    return [{"pnlUsd": 0.4, "contracts": 1, "costCents": 60.0, "cluster": f"w{i}"} for i in range(wins)] + \
           [{"pnlUsd": -0.6, "contracts": 1, "costCents": 60.0, "cluster": f"l{i}"} for i in range(losses)]


def test_the_reading_note_matches_the_engine():
    text = wb._HOW_TO_READ
    assert "fewer than 30 separate events" in text and "fewer than 10 winning or 10 losing" in text
    assert replay._edge_range(_clusters(19, 10), 1)["evLowCents"] is None       # 29 events
    assert replay._edge_range(_clusters(21, 9), 1)["evLowCents"] is None        # 9 losing
    assert replay._edge_range(_clusters(9, 21), 1)["evLowCents"] is None        # 9 winning
    assert replay._edge_range(_clusters(20, 10), 1)["evLowCents"] is not None
    # Trades of one event count once, however many there are.
    same = [{**t, "cluster": "one"} for t in _clusters(40, 40)]
    assert replay._edge_range(same, 1)["evLowCents"] is None
    # "The top-level contracts is a setting, not what was traded."
    assert "contracts is a setting" in text
    assert replay._summarize(_trades(3), 1, 3, [])["contracts"] == 1


# ── research ────────────────────────────────────────────────────────────────

def _signals(n=100, right=80):
    """`n` NO signals that cost 90c, `right` of them correct: -10c a contract."""
    with db.get_db() as conn:
        for i in range(n):
            ok = 1 if i < right else 0
            conn.execute("INSERT INTO alerts (ticker, category, direction, price, resolved, "
                         "outcome_correct, pnl_estimate) VALUES (?,?,?,?,?,?,?)",
                         (f"A{i}", "sports", "no", 0.10, 1, ok, ok - 0.90))
            conn.execute("INSERT INTO whale_trades (trade_id, ticker, category, taker_side, price, "
                         "dollar_value, resolved, outcome_correct, pnl_estimate) VALUES (?,?,?,?,?,?,?,?,?)",
                         (f"w{i}", f"W{i}", "sports", "no", 0.90, 5000.0, 1, ok, 5000 / 0.9 * ok - 5000))


@pytest.mark.parametrize("dataset", ["momentum_alerts", "whale_trades"])
def test_a_signal_summary_shows_what_its_own_side_cost(dataset):
    _signals()
    out = run(wb.t_summarize({"dataset": dataset, "group_by": "side"}, {}))
    assert out["buckets"] == [{"bucket": "no", "n": 100, "hit_rate": 0.8,
                               "avg_side_cost_cents": 90.0, "gross_edge_cents": -10.0}]
    assert "avg_side_cost_cents" in out["note"] and "GROSS" in out["note"]
    by_price = run(wb.t_summarize({"dataset": dataset, "group_by": "price_bucket"}, {}))
    assert [b["bucket"] for b in by_price["buckets"]] == [90]


def test_a_yes_alert_and_an_old_cents_price_keep_their_own_cost():
    with db.get_db() as conn:
        conn.execute("INSERT INTO alerts (ticker, category, direction, price, resolved, outcome_correct) "
                     "VALUES ('Y','sports','yes',0.62,1,1)")
        conn.execute("INSERT INTO alerts (ticker, category, direction, price, resolved, outcome_correct) "
                     "VALUES ('N','sports','no',30,1,0)")          # cents, as old rows were saved
    out = run(wb.t_summarize({"dataset": "momentum_alerts", "group_by": "side"}, {}))
    cost = {b["bucket"]: b["avg_side_cost_cents"] for b in out["buckets"]}
    assert cost == {"yes": 62.0, "no": 70.0}


def test_sample_rows_say_what_price_means_in_that_dataset():
    _signals(2, 1)
    alerts = run(wb.t_sample({"dataset": "momentum_alerts"}, {}))["note"]
    assert "YES price" in alerts and "1 - price" in alerts
    whales = run(wb.t_sample({"dataset": "whale_trades"}, {}))["note"]
    assert "taker_side" in whales and "whale's own result" in whales
    assert "FRACTIONS" in run(wb.t_sample({"dataset": "crypto15m_signals"}, {}))["note"]
    assert set(wb._SAMPLE_NOTES) == set(wb._DATASETS)


# ── the script guide ────────────────────────────────────────────────────────

def test_a_connected_agent_is_told_to_validate_and_test_not_to_reply_with_code(app):
    pasted = script_docs.build_context_pack(merge_with_defaults({}))
    assert pasted.rstrip().endswith("Reply with ONLY the fenced python block.")
    assert "Your reply must be EXACTLY one fenced" in pasted
    app["results"]["scriptContextPack"] = {"text": pasted}
    guide = run(wb.t_script_guide({}, {}))
    assert "ONLY the fenced" not in guide and "EXACTLY one fenced" not in guide
    for word in ("validate_script", "backtest_script", "save_script", "caveats", "howToRead",
                 "nothingToTest", "saved switched off", 'Never suggest "Trusted"'):
        assert word in guide, word
    # Nothing else was lost on the way.
    assert guide.replace(script_docs.AGENT_STEPS, "") in pasted.replace(script_docs._PASTE_RULE, "")
    assert "# krypt-script v1" in guide and "MARKET CONTEXT FIELDS" in guide


def test_the_guide_lists_downloaded_markets_and_signals():
    _downloaded(3)
    _signals(2, 1)
    text = script_docs._inventory("production")
    assert "Downloaded by the user: 3 finished 15m markets, one price a minute" in text
    assert "2 whale trades (2 settled) and 2 momentum alerts (2 settled)" in text
    assert f"{script_backtest.ENOUGH_WINDOWS} quarter-hours" in text
    assert "nothing recorded" not in text


def test_the_guide_s_budget_is_the_code_s():
    assert script_docs.LIVE_BUDGET_MS == script_engine.DECIDE_BUDGET_MS
    pack = script_docs.build_context_pack(merge_with_defaults({}))
    live, test = script_engine.DECIDE_BUDGET_MS, script_backtest.DECIDE_BUDGET_MS
    want = f"~{live:.0f}ms" if live == test else f"~{live:.0f}ms live and ~{test:.0f}ms in a backtest"
    assert f"Per-call budget {want} / {script_sandbox.MAX_TRACE_EVENTS // 1000}k steps" in pack


def test_the_hook_fields_in_the_guide_are_the_engine_s():
    doc = script_docs.CONTRACT_DOC
    on_settle = doc[doc.index("def on_settle"):doc.index("Available globals")]
    for key in script_engine._pos_lite({}):
        if key != "id":                                     # live only, not for scripts to rely on
            assert key in on_settle, key
    assert '"canceled"' in on_settle and "pnlUsd is None" in on_settle
    sig = doc[doc.index("def decide_signal"):doc.index("def supervise")]
    for key in script_backtest.signal_to_js({"price": 0.5, "direction": "no"}, "momentum"):
        assert key in sig, key
    assert '"yes"|"no"' in sig and "0-100" in sig and "1 to 100000" in sig and "ask" in sig
    assert script_backtest.sanitize_signal_action({"follow": True, "sizeUsd": 0.5})[1]
    assert script_backtest.sanitize_signal_action({"follow": True, "sizeUsd": 100000})[1] is None
    manage = doc[doc.index("def manage"):doc.index("def decide_signal")]
    assert "tpPct and unrealizedPct are fractions" in manage
    assert "Read only these four keys" in doc


# ── a misspelt field ────────────────────────────────────────────────────────

TYPO = "def decide(ctx):\n    if ctx.get('minutesLeft') and ctx['portfolio']['todayPnlUsd'] > -5:\n        return None\n"


def test_a_misspelt_ctx_field_is_named_as_one(app):
    assert script_docs.unknown_ctx_fields(["minutesLeft", "portfolio", "minsLeft", "qq"]) == [
        "minutesLeft (did you mean minsLeft?)", "qq"]
    assert script_docs.CTX_KNOWN == set(script_docs.FIELD_DOCS) | {"portfolio"}
    app["results"]["scriptValidate"] = {"ok": True, "errors": [], "warnings": ["kept"]}
    out = run(wb.t_validate({"code": TYPO}, {}))
    assert out["ok"] is True and out["warnings"][-1] == "kept"
    assert "Not ctx fields" in out["warnings"][0] and "did you mean minsLeft?" in out["warnings"][0]
    assert "portfolio" not in out["warnings"][0]
    clean = run(wb.t_validate({"code": "def decide(ctx):\n    return ctx['minsLeft']\n"}, {}))
    assert clean["warnings"] == ["kept"]
