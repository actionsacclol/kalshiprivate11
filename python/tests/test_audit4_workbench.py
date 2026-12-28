"""Audit round 4 of what an AI agent and a script author are told.

Two AIs used the app as a stranger's AI would: one through the agent tools, one
writing strategies from llms.txt alone. Each of these was something the app
told them that was not so, or did not tell them at all:

  * set_script_enabled said scripts run LIVE in a Paper account;
  * update_engine_config changed or dropped a value without a word, and the
    settings came as bare numbers in four units;
  * sample_research_rows returned rows of the retired demo exchange that the
    inventory said did not exist;
  * a backtest told an agent to "flip the script to Trusted";
  * a script with no decide() got the verdict of a test that was not run;
  * a crash on the first look came back with caveats about the data;
  * stop_loss_cents 0 ("no stop") switched a script off, live too;
  * three starter strategies did not do what their descriptions said;
  * a runtime error had no line, a result that traded nothing had no count of
    what the script was asked, and the lists of rows began with a sentence.
"""
from __future__ import annotations

import asyncio
import json
import time
import zlib

import pytest

import db
import kalshi_auth
import llms_txt
import market_history as mh
import mcp_server
import mcp_workbench as wb
import replay
import script_backtest as sb
import script_docs
import script_engine
import script_sandbox
from config import DEFAULT_CONFIG, merge_with_defaults
from script_examples import EXAMPLES

CLOSE = (int(time.time()) // 900 - 8) * 900
EX = {e["id"]: e for e in EXAMPLES}


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def app(tmp_path, monkeypatch):
    """A fresh profile, settings a test can change (st["cfg"]), and an engine
    that answers with whatever the test put in st["results"]."""
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "audit4.db")
    db.init_db()
    script_engine._compiled.clear()
    wb._last_patch = 0.0
    st = {"cfg": {}, "results": {}, "asked": [], "events": [], "authed": False}

    async def _rpc(method, params):
        st["asked"].append((method, params))
        got = st["results"][method]
        if isinstance(got, Exception):
            raise got
        return got

    async def _emit(name, data):
        st["events"].append((name, data))

    hooks = ("get_cfg", "is_authed", "rpc", "emit", "notify_phone", "submit", "cancel")
    before = {k: getattr(mcp_server.HOOKS, k) for k in hooks}
    mcp_server.configure(get_cfg=lambda: merge_with_defaults(dict(st["cfg"])),
                         is_authed=lambda: st["authed"], rpc=_rpc, emit=_emit,
                         notify_phone=None, submit=None, cancel=None)
    yield st
    mcp_server.configure(**before)


def _download(n=3, price=600):
    """`n` finished quarter-hours of BTC as a download keeps them, one price a minute."""
    rows = []
    for k in range(n):
        at = CLOSE - k * 900
        minutes = [[at - (14 - i) * 60, *[price] * 4, *[price + 10] * 4, 101.0,
                    {"change5m_pct": 0.5, "sigma1m": 0.001}] for i in range(14)]
        rows.append((f"KXBTC15M-{at}", "BTC", at, 1, 100.0, zlib.compress(json.dumps(minutes).encode())))
    mh._save(rows)


def _agent_script(sid="mcp-own", code="def decide(ctx):\n    return None\n"):
    with db.get_db() as conn:
        db.upsert_user_script(conn, {"id": sid, "name": "Mine", "code": code})
        conn.execute("UPDATE user_scripts SET author='mcp' WHERE id=?", (sid,))


# ── dogfood-6: what "switched on" means for money ───────────────────────────

@pytest.mark.parametrize("account,run_all,paper_mode,authed,word", [
    ("paper", True, False, False, "paper"),      # the one that said LIVE
    ("paper", True, True, False, "paper"),
    ("paper", False, True, False, "off"),        # said "paper" while nothing runs
    ("live", False, False, True, "off"),
    ("live", True, True, True, "paper"),
    ("live", True, False, True, "LIVE"),
    ("live", True, False, False, "off"),         # real orders need a verified key
])
def test_switching_a_script_on_says_what_money_it_runs_with(app, monkeypatch, account, run_all,
                                                            paper_mode, authed, word):
    """FAILED before: in a Paper account with "Run my strategies" on, the answer,
    the audit line and the app's announcement all said LIVE. The word came from
    two settings; script_engine.run_tick also asks whether the account is Paper
    (then every order is a paper order) and runs nothing without the master
    switch or, in Live, without a verified key."""
    monkeypatch.setattr(kalshi_auth, "_current_env",
                        kalshi_auth.PAPER if account == "paper" else kalshi_auth.PRODUCTION)
    app["cfg"] = {"account_mode": account, "scripts_live_enabled": run_all, "scripts_paper_mode": paper_mode}
    app["authed"] = authed
    app["results"]["scriptSetEnabled"] = {"script": {}}
    _agent_script()
    out = run(wb.t_set_script_enabled({"id": "mcp-own", "enabled": True}, {"client": "pytest"}))
    assert out["scriptsMode"] == word
    told = wb.actions()[0]["summary"] + " " + app["events"][-1][1]["message"]
    assert f"scripts mode {word}" in told and f"scripts mode: {word}" in told
    if word != "LIVE":
        assert "LIVE" not in told and "REAL" not in out["note"]
    else:
        assert "REAL orders" in out["note"]
    if account == "paper" and run_all:
        assert "imaginary money" in out["note"]


def test_the_scripts_mode_follows_the_engine_s_own_gate(monkeypatch):
    """The word is "off" exactly where run_tick returns before it reads a
    script. Guard: a new gate in run_tick that this label does not know fails here."""
    seen = []

    def _listed(_conn):
        seen.append(1)
        return []

    monkeypatch.setattr(db, "list_user_scripts", _listed)
    for paper_account in (True, False):
        monkeypatch.setattr(kalshi_auth, "_current_env",
                            kalshi_auth.PAPER if paper_account else kalshi_auth.PRODUCTION)
        for run_all in (True, False):
            for paper_mode in (True, False):
                for authed in (True, False):
                    cfg = merge_with_defaults({"scripts_live_enabled": run_all, "scripts_paper_mode": paper_mode})
                    seen.clear()
                    run(script_engine.run_tick(cfg, authed=authed))
                    mcp_server.configure(is_authed=lambda a=authed: a)
                    word, _ = wb._scripts_mode(cfg)
                    assert (word == "off") == (not seen), (paper_account, run_all, paper_mode, authed)


# ── dogfood-10: settings changes say what happened to each value ────────────

def test_a_clamped_value_and_a_value_the_app_cannot_use_are_both_reported(app):
    """FAILED before: {"crypto15m_entry_threshold": 75, "crypto15m_direction_mode":
    "sideways"} answered applied 1.0 with no word that 75 was asked for, and
    the mode left the answer altogether."""
    app["cfg"] = {"mcp_allow_config": True}
    out = run(wb.t_update_config({"patch": {"crypto15m_entry_threshold": 75,
                                            "crypto15m_direction_mode": "sideways"}}, {"client": "pytest"}))
    assert out["applied"] == {"crypto15m_entry_threshold": 1.0}
    assert out["adjusted"] == {"crypto15m_entry_threshold": {"asked": 75, "applied": 1.0}}
    assert set(out["ignored"]) == {"crypto15m_direction_mode"}
    assert '"sideways"' in out["ignored"]["crypto15m_direction_mode"] and '"favorite"' in out["ignored"]["crypto15m_direction_mode"]
    assert "adjusted" in out["note"] and "IS applied" in out["note"] and "ignored" in out["note"]
    # Only what the store will write went to main.
    assert [d["patch"] for n, d in app["events"] if n == "mcp:configPatch"] == [{"crypto15mEntryThreshold": 1.0}]


def test_a_change_that_is_taken_as_asked_reports_nothing_extra(app):
    """Guard: a plain change stays the short answer it was."""
    app["cfg"] = {"mcp_allow_config": True}
    out = run(wb.t_update_config({"patch": {"crypto15m_entry_threshold": 0.8, "max_entry_price_cents": "80"}},
                                 {"client": "pytest"}))
    assert out["applied"] == {"crypto15m_entry_threshold": 0.8, "max_entry_price_cents": 80}
    assert "adjusted" not in out and "ignored" not in out


def test_only_ignored_values_change_nothing_and_say_why(app):
    """FAILED before: the answer was {"applied": {}, "note": "Already set to those
    values."} for a value the app had thrown away."""
    app["cfg"] = {"mcp_allow_config": True}
    out = run(wb.t_update_config({"patch": {"crypto15m_direction_mode": "sideways"}}, {"client": "pytest"}))
    assert out["applied"] == {} and "crypto15m_direction_mode" in out["ignored"]
    assert "Already set" not in out["note"] and not app["events"]


@pytest.mark.parametrize("key,value,why", [
    ("max_entry_price_cents", "abc", "must be a number"),
    ("max_entry_price_cents", True, "must be a number"),
    ("max_entry_price_cents", [85], "must be a number"),
    ("crypto15m_use_rules", "false", "must be true or false"),
    ("trade_whales", 0, "must be true or false"),
])
def test_a_value_of_the_wrong_kind_is_refused_by_name(app, key, value, why):
    """FAILED before: "abc" for a number came back as nothing at all (or put the
    user's own limit back to the shipped default), and the text "false" for a
    switch was read with bool() and switched it ON."""
    app["cfg"] = {"mcp_allow_config": True, "mcp_allow_live_switches": True,
                  "max_entry_price_cents": 60, "trade_whales": True}
    with pytest.raises(mcp_server.ToolError) as e:
        run(wb.t_update_config({"patch": {key: value}}, {"client": "pytest"}))
    assert f"{key}: {why}" in str(e.value) and "nothing applied" in str(e.value)
    assert not app["events"]
    # With apply_partial the rest is applied and the refusal is listed.
    wb._last_patch = 0.0
    out = run(wb.t_update_config({"patch": {key: value, "crypto15m_entry_threshold": 0.8},
                                  "apply_partial": True}, {"client": "pytest"}))
    assert out["applied"] == {"crypto15m_entry_threshold": 0.8}
    assert any(r.startswith(f"{key}: {why}") for r in out["refusedKeys"])


def test_no_new_word_loosens_a_protected_key(app):
    """Guard: the kind check comes after the permission check, never in its place."""
    app["cfg"] = {"mcp_allow_config": True, "mcp_allow_live_switches": True}
    cfg = merge_with_defaults(app["cfg"])
    for key, value in (("account_mode", "live"), ("mcp_max_order_usd", 5000), ("paper_bankroll_usd", 1e6),
                       ("mcp_allow_live_switches", True), ("crypto15m_fast_exits", False)):
        patch, refusals = wb.vet_patch({key: value}, cfg)
        assert patch == {} and "never changeable" in refusals[0], key
    cfg = merge_with_defaults({"mcp_allow_config": True})
    patch, refusals = wb.vet_patch({"enable_trading": True}, cfg)
    assert patch == {} and "live switch" in refusals[0]


def test_the_settings_come_with_their_limits_and_units(app):
    """FAILED before: get_engine_config was 114 bare values in four units (0.7, 85,
    0.02, -50.0) with no range, so 75 for a 0-1 threshold looked reasonable."""
    out = run(wb.t_get_config({}, {}))
    limits = out["limits"]
    assert limits["crypto15m_entry_threshold"] == [0, 1] and limits["script_max_entry_cents"] == [1, 99]
    assert limits["stop_loss_on_day"] == [None, 0]             # dollars lost: 0 or negative, no floor
    assert limits["fixed_trade_usd"] == [0, None]
    for word in ("_cents", "_usd", "_pct", "fraction of 1", "0.7 = 70c", "adjusted"):
        assert word in out["units"], word
    # Only numbers have limits, and every one shown is a setting that was shown.
    shown = {**out["settings"], **out["liveSwitchesAndRiskLimits"]}
    assert set(limits) <= set(shown)
    assert all(isinstance(shown[k], (int, float)) and not isinstance(shown[k], bool) for k in limits)
    assert "enable_trading" not in limits and "crypto15m_direction_mode" not in limits
    # The keys filter narrows the limits with the values.
    one = run(wb.t_get_config({"keys": ["crypto15mEntryThreshold"]}, {}))
    assert list(one["limits"]) == ["crypto15m_entry_threshold"]


def test_the_limits_are_the_clamps_own(app):
    """Guard: each limit is where the settings store itself stops a number."""
    cfg = merge_with_defaults({})
    limits = wb._limits(cfg, sorted(wb.SETTINGS | wb.LIVE))
    assert len(limits) > 40
    flipped = {"stop_loss_on_day", "stop_loss_on_day_pct"}     # config drops the wrong sign first
    assert merge_with_defaults({**cfg, "stop_loss_on_day": 50})["stop_loss_on_day"] == -50
    assert merge_with_defaults({**cfg, "stop_loss_on_day_pct": -0.03})["stop_loss_on_day_pct"] == 0.03
    assert all(key in wb._UNITS for key in flipped) and "50 is read as -50" in wb._UNITS
    for key, (lo, hi) in limits.items():
        if key in flipped:
            continue
        if lo is not None:
            assert merge_with_defaults({**cfg, key: lo - 1000})[key] == lo, key
            assert merge_with_defaults({**cfg, key: lo})[key] == lo, key
        if hi is not None:
            assert merge_with_defaults({**cfg, key: hi + 1000})[key] == hi, key
            assert merge_with_defaults({**cfg, key: hi})[key] == hi, key
    # A limit that is another setting follows the user's own value of it.
    tight = merge_with_defaults({"max_entry_price_cents": 40})
    assert wb._limits(tight, ["min_entry_price_cents"]) == {"min_entry_price_cents": [1, 40]}


def test_every_unit_ending_the_note_names_is_true_of_the_defaults():
    """Guard for the units sentence: a fraction is within 0..1 by default."""
    for key in wb.SETTINGS | wb.LIVE:
        value = DEFAULT_CONFIG[key]
        if key.endswith(("_pct", "_fraction", "_frac")):
            assert isinstance(value, float) and 0.0 <= value <= 1.0, key
    for key in ("crypto15m_entry_threshold", "crypto15m_entry_max", "crypto15m_exit_threshold",
                "crypto15m_entry_diff", "crypto15m_model_min_prob"):
        assert key in wb._UNITS and 0.0 <= DEFAULT_CONFIG[key] <= 1.0
    assert DEFAULT_CONFIG["stop_loss_on_day"] <= 0


# ── dogfood-16: sample rows of the exchange the inventory counts ────────────

def _signal(env, ticker):
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO crypto15m_signals (ticker, asset, close_time, favorite, entry_cost, resolved, "
            "up_won, kalshi_env, observed_at) VALUES (?,?,?,?,?,?,?,?,datetime('now'))",
            (ticker, "BTC", "2026-10-04T12:15:00Z", "up", 0.6, 1, 1, env))
        conn.execute(
            "INSERT INTO crypto15m_ticks (ticker, asset, kalshi_env, observed_at) "
            "VALUES (?,?,?,datetime('now'))", (ticker, "BTC", env))


@pytest.mark.parametrize("dataset", ["crypto15m_signals", "crypto15m_ticks"])
def test_sample_rows_leave_out_the_retired_demo_exchange(dataset):
    """FAILED before: a profile that came from v6 holds rows with kalshi_env 'demo'.
    get_data_inventory counts production rows only and said 0; this tool
    returned the demo rows as research data, with no word about where they
    were from."""
    _signal("demo", "KXBTC15M-OLD")
    out = run(wb.t_sample({"dataset": dataset, "since_days": 365}, {}))
    assert out["count"] == 0 and out["rows"] == []
    _signal("production", "KXBTC15M-NEW")
    out = run(wb.t_sample({"dataset": dataset, "since_days": 365}, {}))
    assert [r["ticker"] for r in out["rows"]] == ["KXBTC15M-NEW"]
    assert all(r["kalshi_env"] == "production" for r in out["rows"])
    assert "production" in out["note"] and "demo exchange" in out["note"]


def test_signal_tables_have_no_exchange_column_to_filter_on():
    """Guard: whale trades and alerts are public prints with no kalshi_env, so
    their samples and summaries have nothing to scope by. If one gains the
    column, it belongs in _ENV_TABLES."""
    with db.get_db() as conn:
        for name, (table, _t, _f) in wb._DATASETS.items():
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            assert ("kalshi_env" in cols) == (table in wb._ENV_TABLES), name
            assert ("demo exchange" in run(wb.t_sample({"dataset": name}, {}))["note"]) == (table in wb._ENV_TABLES)


# ── strategy-dogfood-1: no "flip to Trusted" for an agent ───────────────────

IMPORTS = "import os\n\ndef decide(ctx):\n    return None\n"


def test_a_backtest_never_tells_an_agent_to_flip_to_trusted(app):
    """FAILED before: scriptError and a caveat of backtest_script both ended with
    "; flip the script to Trusted for full Python". validate_script and
    save_script cut that hint; the test tool passed it on."""
    res = sb.run(merge_with_defaults({}), IMPORTS, since_days=7)
    assert script_sandbox.TRUSTED_HINT in res["scriptError"]          # true for the user at the desk
    app["results"]["scriptBacktest"] = res
    out = run(wb.t_backtest_script({"code": IMPORTS}, {}))
    assert "Trusted" not in json.dumps(out)
    assert "imports are not allowed" in out["result"]["scriptError"]
    assert any("imports are not allowed" in c for c in out["result"]["caveats"])


def test_a_failed_signal_replay_is_cut_the_same_way(app):
    hint = "decide_signal() failed: x" + script_sandbox.TRUSTED_HINT
    app["results"]["scriptBacktest"] = {
        "n": 0, "caveats": [], "scriptError": None,
        "signalResult": {"n": 0, "caveats": [hint, 7], "scriptError": hint}}
    out = run(wb.t_backtest_script({"code": "def decide_signal(signal):\n    return None\n"}, {}))
    assert "Trusted" not in json.dumps(out)
    assert out["result"]["signalResult"]["caveats"] == ["decide_signal() failed: x", 7]


def test_no_other_script_tool_passes_the_hint_on_either(app):
    """FAILED before: set_script_enabled refuses a script that does not validate
    with the validator's own sentence, and list_scripts shows the engine's
    last error. Both ended with the hint."""
    _agent_script(code=IMPORTS)
    error = "script does not validate: " + script_sandbox.validate(IMPORTS)[0]
    assert script_sandbox.TRUSTED_HINT in error
    app["results"]["scriptSetEnabled"] = ValueError(error)
    with pytest.raises(mcp_server.ToolError) as e:
        run(wb.t_set_script_enabled({"id": "mcp-own", "enabled": True}, {"client": "pytest"}))
    assert "Trusted" not in str(e.value) and "imports are not allowed" in str(e.value)
    with db.get_db() as conn:
        db.update_user_script(conn, "mcp-own", last_error="compile/on_start failed: " + error)
    listed = run(wb.t_list_scripts({}, {}))["scripts"][0]
    assert "Trusted" not in listed["lastError"] and "imports are not allowed" in listed["lastError"]
    assert run(wb.t_get_script({"id": "mcp-own"}, {}))["lastError"] == listed["lastError"]


# ── strategy-dogfood-6: the verdict of the test that was run ────────────────

def test_a_signal_only_script_gets_its_signal_verdict_first(app):
    """FAILED before: the verdict at the top was the 15m block's "No trades to judge",
    of a test that was never run, above a signal test with its own verdict."""
    res = sb.run(merge_with_defaults({}), EX["big-sports"]["code"], since_days=7)
    res["signalResult"]["verdict"] = {**res["signalResult"]["verdict"], "id": "too-few", "title": "theirs"}
    app["results"]["scriptBacktest"] = res
    out = run(wb.t_backtest_script({"code": EX["big-sports"]["code"]}, {}))
    assert list(out)[:2] == ["note", "verdict"]
    assert out["verdict"] == res["signalResult"]["verdict"] and out["verdict"]["eventUnit"] == "event"
    assert "the verdict at the top is result.signalResult's" in out["note"]
    assert out["result"]["verdict"]["id"] == "no-trades"                  # still where the engine put it
    assert "verdict at the top of this answer is then signalResult's" in wb._HOW_TO_READ


def test_a_script_with_nothing_to_test_is_told_so(app):
    """FAILED before: Night Shift (supervise only) was told "only result.signalResult
    counts", and its result has no signalResult."""
    res = sb.run(merge_with_defaults({}), EX["night-shift"]["code"], since_days=7)
    assert "signalResult" not in res
    app["results"]["scriptBacktest"] = res
    out = run(wb.t_backtest_script({"code": EX["night-shift"]["code"]}, {}))
    assert "signalResult" not in out["note"] and "nothing was tested" in out["note"]
    assert out["verdict"] == res["verdict"] and "nothing was tested" in out["verdict"]["reason"]


def test_a_script_with_decide_keeps_the_15m_verdict_first(app):
    """Guard: with decide() the top verdict is the 15m one, as before."""
    both = EX["late-favorite"]["code"] + "\ndef decide_signal(signal):\n    return None\n"
    _download()
    res = sb.run(merge_with_defaults({}), both, since_days=7)
    app["results"]["scriptBacktest"] = res
    out = run(wb.t_backtest_script({"code": both}, {}))
    assert out["verdict"] == res["verdict"] and out["verdict"]["eventUnit"] == "quarter-hour"
    assert "as result.signalResult" in out["note"] and "no decide()" not in out["note"]


def test_a_signal_script_that_did_not_start_is_not_promised_a_signal_result(app):
    code = "import os\ndef decide_signal(signal):\n    return True\n"
    app["results"]["scriptBacktest"] = sb.run(merge_with_defaults({}), code, since_days=7)
    out = run(wb.t_backtest_script({"code": code}, {}))
    assert "decide_signal() was not replayed" in out["note"] and "signalResult's" not in out["note"]
    assert "as result.signalResult" not in out["note"]


# ── strategy-dogfood-14: every answer field has a line, lists hold rows ─────

def test_how_to_read_explains_every_count_a_script_test_returns():
    """FAILED before: exitMissed, blind, exitUnknown, partial, refused, scriptExit,
    stopLoss, takeProfit, unfilled, tStat, maxDrawdownUsd and cluster were in
    the answer and in no sentence of howToRead."""
    _download()
    res = sb.run(merge_with_defaults({}), EX["late-favorite"]["code"], since_days=7)
    for key in res["fills"]:
        assert key in wb._HOW_TO_READ, key
    for key in ("tStat", "maxDrawdownUsd", "cluster", "exitReason", "costCents", "pnlUsd",
                "settlement", "stop_loss", "take_profit", "script_exit",
                "tradesNote", "equityNote", "byDayNote", "scriptLogsNote"):
        assert key in wb._HOW_TO_READ, key
    # The exit reasons it names are the ones a row can carry.
    code = open(replay.__file__, encoding="utf-8").read() + open(sb.__file__, encoding="utf-8").read()
    for reason in ("settlement", "stop_loss", "take_profit", "script_exit"):
        assert f'"{reason}"' in code, reason


def test_a_cut_list_holds_rows_only_and_says_so_beside_it():
    """FAILED before: the first item of trades, equity and scriptLogs was a sentence
    ("... 666 older not shown: ...") in a list of rows, which broke every
    reader that expected a row there."""
    trades = [{"ticker": f"K-{d}", "asset": "BTC", "side": "up", "costCents": 50.0, "minsLeft": 5.0,
               "won": True, "pnlUsd": 0.48, "contracts": 1, "at": f"2026-01-{1 + d % 28:02d} 12:{d % 60:02d}:00",
               "exitReason": "settlement", "cluster": str(d)} for d in range(60)]
    res = {**replay._summarize(trades, 1, 60, []), "scriptLogs": [f"line {i}" for i in range(40)]}
    out = wb._backtest_answer("note", res, {})["result"]
    assert all(isinstance(x, dict) for x in out["trades"] + out["equity"] + out["byDay"])
    assert out["scriptLogs"] == [f"line {i}" for i in range(15, 40)]
    assert out["tradesNote"] == "... 35 older not shown: these are the newest 25 of 60"
    assert out["scriptLogsNote"] == "... 15 older not shown: these are the newest 25 of 40"
    assert out["equityNote"].startswith("... 25 points of the whole curve")
    # The sentence is read before the rows it is about.
    keys = list(out)
    assert keys.index("tradesNote") < keys.index("trades") and keys.index("equityNote") < keys.index("equity")
    # Nothing was cut: no sentence.
    short = wb._backtest_answer("note", replay._summarize(trades[:5], 1, 5, []), {})["result"]
    assert not [k for k in short if k.endswith("Note")]


# ── strategy-dogfood-5: 0 means "none" in an order, as in manage() ──────────

BASE = {"side": "up", "price": "ask"}


@pytest.mark.parametrize("key", ["stop_loss_cents", "take_profit_pct"])
@pytest.mark.parametrize("zero", [0, 0.0, None])
def test_zero_is_not_set_for_a_stop_or_a_take_profit(key, zero):
    """FAILED before (0 and 0.0): "malformed intent: stop_loss_cents 0 out of range
    1-99". Live that switched the script off on its first order, while
    manage() has always read 0 as "none"."""
    intent, err = sb.sanitize_intent({**BASE, key: zero})
    assert err is None and intent == BASE            # the same order as with the key left out
    assert sb.sanitize_manage({"action": "update", key: zero or 0})[0][key] == 0


@pytest.mark.parametrize("bad", [
    {"stop_loss_cents": 0.4}, {"stop_loss_cents": -1}, {"stop_loss_cents": 100}, {"stop_loss_cents": "x"},
    {"take_profit_pct": -0.1}, {"take_profit_pct": 10.5}, {"take_profit_pct": float("nan")},
    {"size": 0}, {"size": 0.4}, {"size": -3}, {"size": "many"},
])
def test_a_value_outside_its_range_is_still_refused(bad):
    """Guard on the money path: only an exact 0 is "not set". A stop of 0.4 is
    never cut down to "no stop", and a size of 0 is never turned into the
    default size, an order the script did not ask for."""
    intent, err = sb.sanitize_intent({**BASE, **bad})
    assert intent is None and err


def test_a_real_stop_size_and_take_profit_pass_through_untouched():
    intent, err = sb.sanitize_intent({**BASE, "size": 3, "take_profit_pct": 0.2, "stop_loss_cents": 30})
    assert err is None and intent == {**BASE, "size": 3, "take_profit_pct": 0.2, "stop_loss_cents": 30}
    # One 0 does not take the other key with it.
    intent, _ = sb.sanitize_intent({**BASE, "take_profit_pct": 0, "stop_loss_cents": 30, "size": 3})
    assert intent == {**BASE, "stop_loss_cents": 30, "size": 3}


def test_a_script_with_stop_zero_trades_in_a_backtest():
    """FAILED before: scriptError "malformed intent: stop_loss_cents 0 out of range
    1-99" and no trade."""
    _download(price=850)
    code = EX["late-favorite"]["code"].replace('"reason": "late favorite"',
                                               '"stop_loss_cents": 0, "take_profit_pct": 0')
    assert '"stop_loss_cents": 0' in code
    res = sb.run(merge_with_defaults({}), code, since_days=7)
    assert res["scriptError"] is None and res["n"] >= 1
    assert res["fills"]["stopLoss"] == 0 and res["fills"]["takeProfit"] == 0


def test_the_live_order_of_a_zero_stop_is_the_order_with_no_stop(monkeypatch):
    """What script_engine does with the cleaned order: no stop and no take-profit
    on the row, and the size the script asked for."""
    monkeypatch.setattr(script_engine.crypto15m_trader, "paper_cross_at_once", lambda *a, **k: False)
    asset = {"asset": "BTC", "ticker": "KXBTC15M-X", "upAsk": 0.6, "downAsk": 0.41, "quoteSource": "book",
             "closeTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 600))}

    def _placed(raw):
        intent, err = sb.sanitize_intent(raw)
        assert err is None
        return run(script_engine._place_intent({"id": "s1"}, asset, intent, merge_with_defaults({}),
                                               "paper", paper=True))

    row = _placed({**BASE, "size": 4, "stop_loss_cents": 0, "take_profit_pct": 0})
    assert row["target_contracts"] == 4 and row["tp_pct"] is None and row["sl_cents"] is None
    # A real stop still reaches the row.
    row = _placed({**BASE, "size": 4, "stop_loss_cents": 30, "take_profit_pct": 0})
    assert row["sl_cents"] == 30 and row["tp_pct"] is None


def test_the_contract_prints_the_ranges_and_what_a_bad_order_costs():
    """FAILED before: the guide listed size, take_profit_pct and stop_loss_cents with
    no range, and nowhere said that an order outside them switches the script off."""
    doc = script_docs.CONTRACT_DOC
    intent = doc[doc.index('{"side": "up" | "down"'):doc.index("Winning contracts settle")]
    for word in ("1 or more", "above 0 up to 10", "1-99", "0 means the same", "malformed order",
                 "switches the script off", "return None", "69c"):
        assert word in intent, word
    assert "0 means the same" in llms_txt.build()
    # The ranges in the text are the ones the code refuses outside of.
    for inside in ({"size": 1}, {"take_profit_pct": 10}, {"stop_loss_cents": 1}, {"stop_loss_cents": 99}):
        assert sb.sanitize_intent({**BASE, **inside})[1] is None
    for outside in ({"size": 0}, {"take_profit_pct": 10.01}, {"stop_loss_cents": 100}):
        assert sb.sanitize_intent({**BASE, **outside})[1]


# ── strategy-dogfood-4 and -7: the examples do what they say ────────────────

def _look(script, **fields):
    ctx = sb.backtest_ctx({"asset": "BTC", "change5mPct": 0.5, "upAsk": 0.5, "downAsk": 0.52, **fields},
                          sb.portfolio_ctx(None, [], 0, 0.0))
    return script.call("decide", ctx)


def _momentum():
    s = script_sandbox.CompiledScript("momentum", EX["momentum"]["code"], trusted=False)
    s.call("on_start", s.state)
    return s


def test_momentum_confirm_needs_both_looks_in_the_same_market():
    """FAILED before: the direction was remembered per coin and only inside minutes
    2 to 8, so the first look at a NEW market was "confirmed" by the last look
    at the market before it. In the audit's run that was 142 of 600 entries."""
    s = _momentum()
    assert _look(s, closeTime="2026-12-25T10:15:00Z", minsLeft=3.0) is None       # first look, market A
    assert _look(s, closeTime="2026-12-25T10:30:00Z", minsLeft=8.0) is None       # first look, market B
    order = _look(s, closeTime="2026-12-25T10:30:00Z", minsLeft=7.9)              # second look, market B
    assert order and order["side"] == "up" and order["stop_loss_cents"] == 20


def test_momentum_confirm_needs_both_looks_close_together():
    """FAILED before: decide() is not called while the script is at its position
    limit, so the "tick before" could be minutes old (43 of 600 entries)."""
    s = _momentum()
    assert _look(s, closeTime="2026-12-25T10:30:00Z", minsLeft=8.0) is None
    assert _look(s, closeTime="2026-12-25T10:30:00Z", minsLeft=5.0) is None       # 3 minutes later
    assert _look(s, closeTime="2026-12-25T10:30:00Z", minsLeft=4.0) is not None   # a minute apart, as in a download
    # A look that saw no move, or the other way, confirms nothing.
    s = _momentum()
    assert _look(s, closeTime="x", minsLeft=8.0, change5mPct=-0.5) is None
    assert _look(s, closeTime="x", minsLeft=7.9) is None
    assert "two looks in a row at the same market" in EX["momentum"]["description"]


def test_model_against_price_waits_for_the_published_strike():
    """FAILED before: the guide says to wait for strikeSource "kalshi" before using
    modelProb, and this example, printed in llms.txt, bought on the app's own
    guess while it was "open"."""
    s = script_sandbox.CompiledScript("model", EX["model-gap"]["code"], trusted=False)
    look = dict(modelProb=0.75, minsLeft=9.0, upAsk=0.60, downAsk=0.42)
    assert _look(s, strikeSource="open", **look) is None
    assert _look(s, strikeSource=None, **look) is None
    assert _look(s, strikeSource="kalshi", **look)["side"] == "up"
    assert 'ctx["strikeSource"] != "kalshi"' in llms_txt.build()


def test_night_shift_says_that_momentum_stays_off():
    """FAILED before: "pauses momentum overnight". A script can switch an engine off
    and never on, so momentum stayed off for good after the first night."""
    text = EX["night-shift"]["description"]
    assert "pause" not in text and "switches momentum off" in text and "You switch it back on" in text
    s = script_sandbox.CompiledScript("night", EX["night-shift"]["code"], trusted=False)
    app = {"assets": [], "config": {"crypto15m_direction_mode": "favorite"}, "engines": {"momentum": False}}
    # Morning, momentum off: the script does not (and could not) switch it on.
    assert s.call("supervise", {**app, "hourUtc": 9}) is None
    night = s.call("supervise", {**app, "hourUtc": 3, "engines": {"momentum": True}})
    assert night == {"set": {"trade_momentum": False}}
    # And the engine would ignore it if it tried.
    patch, notes = script_engine._sanitize_supervise({"set": {"trade_momentum": True}})
    assert patch == {} and "not on" in notes[0]


# ── strategy-dogfood-15, -10 and -8: what a result says about a script ──────

TYPO = '''\
# krypt-script v1
# name: typo

def cash(c):
    return c["portfolio"]["cashUsd"]

def decide(ctx):
    if cash(ctx) > 5:
        return {"side": "up", "price": "ask"}
    return None
'''


def test_a_crash_comes_back_with_its_error_and_no_caveats_about_the_data():
    """FAILED before: a script that died on its first look was also told "The trades
    of these markets were not downloaded" and "the script's last look at a
    market is 14 minute(s) before it closes". Both were worked out from the
    few markets read before it died."""
    _download()
    good = sb.run(merge_with_defaults({}), EX["late-favorite"]["code"], since_days=7)
    data_lines = [c for c in replay.history_caveats(script=True, traded=(0, 3, 0))]
    assert data_lines and all(c in good["caveats"] for c in data_lines)      # a whole run still has them
    assert any("The final minute is not in this data" in c for c in good["caveats"])
    bad = sb.run(merge_with_defaults({}), TYPO, since_days=7)
    assert "KeyError" in bad["scriptError"]
    assert any(c.startswith("The script stopped with an error") for c in bad["caveats"])
    assert not [c for c in bad["caveats"] if c in data_lines]
    text = " ".join(bad["caveats"])
    assert "final minute" not in text and "not downloaded" not in text and "one price a minute" not in text
    # What the data was is still said, once, by the verdict.
    assert "downloaded history" in bad["verdict"]["data"]["text"]


def test_a_runtime_error_names_the_line_of_the_script():
    """FAILED before: "decide() raised KeyError: 'cashUsd'", and its author guessed
    the line, at the cost of another test run."""
    _download()
    bad = sb.run(merge_with_defaults({}), TYPO, since_days=7)
    assert bad["scriptError"] == "decide() raised KeyError: 'cashUsd' (line 5 of the script)"
    s = script_sandbox.CompiledScript("abcdefghij", TYPO, trusted=False)
    with pytest.raises(script_sandbox.ScriptError, match=r"\(line 5 of the script\)$"):
        s.call("decide", {"portfolio": {}})
    with pytest.raises(script_sandbox.ScriptError, match=r"\(line 5 of the script\)$"):
        s.first_answer("decide", [{"portfolio": {}}])
    # A script's own raise is named the same way; a hook that returns is not touched.
    own = script_sandbox.CompiledScript("own", "def decide(ctx):\n    x = 1\n    raise ValueError('no')\n", trusted=False)
    with pytest.raises(script_sandbox.ScriptError, match=r"^decide\(\) raised ValueError: no \(line 3 of the script\)$"):
        own.call("decide", {})
    assert s.call("decide", {"portfolio": {"cashUsd": 1}}) is None


def test_the_sandbox_still_keeps_frames_and_tracebacks_from_the_script():
    """Guard: the line is read outside the sandbox. A script still cannot."""
    for attr in ("tb_frame", "tb_lineno", "f_back", "f_lineno", "gi_frame"):
        code = f"def decide(ctx):\n    try:\n        return ctx['x']\n    except Exception as e:\n        return e.{attr}\n"
        assert any(attr in err for err in script_sandbox.validate(code)), attr
    assert any("__traceback__" in err for err in script_sandbox.validate(
        "def decide(ctx):\n    try:\n        return ctx['x']\n    except Exception as e:\n        return e.__traceback__\n"))


def test_a_result_with_no_trades_says_how_often_the_script_was_asked():
    """FAILED before: "No trades were made, so there is nothing to judge." and no
    number that told a rule that never passed from a rule nobody was asked."""
    _download()
    never = sb.run(merge_with_defaults({}), "def decide(ctx):\n    return None\n", since_days=7)
    asked = never["fills"]["asked"]
    assert asked >= 3 * 14 and never["fills"]["answered"] == 0 and never["fills"]["notSent"] == 0
    line = [c for c in never["caveats"] if c.startswith("decide() was called")]
    assert line == [f"decide() was called {asked} time(s) and returned an order 0 time(s). So no order was "
                    "sent. To see why, log() the values the script compares: the lines come back in scriptLogs."]
    # An order that is over the price limit: answered, refused, none sent.
    dear = sb.run(merge_with_defaults({}), "def decide(ctx):\n    return {'side': 'up', 'price': 99}\n", since_days=7)
    f = dear["fills"]
    assert f["orders"] == 0 and f["answered"] == f["refused"] == 3 and f["notSent"] == 0
    assert any(c.startswith(f"decide() was called {f['asked']} time(s) and returned an order 3 time(s). "
                            "None was sent: 3 refused by the price limit, 0 with nothing to send")
               for c in dear["caveats"])


def test_the_counts_add_up_when_a_script_trades():
    """Guard: every order decide() returned is sent, refused or not sent."""
    _download(price=850)
    res = sb.run(merge_with_defaults({"script_max_open": 99}), EX["late-favorite"]["code"], since_days=7)
    f = res["fills"]
    assert f["orders"] >= 1 and f["answered"] == f["orders"] + f["refused"] + f["notSent"]
    assert f["asked"] >= f["answered"]
    assert not [c for c in res["caveats"] if c.startswith("decide() was called")]    # only when nothing was sent


# ── strategy-dogfood-11: llms.txt has what the in-app guide has ─────────────

def test_llms_txt_has_the_rules_the_in_app_guide_has():
    """FAILED before: "Do not rely on ctx.get(name, default)", "Positions hold to
    settlement unless ..." and "apply the open-position and daily-loss limits"
    were in get_script_guide and not in llms.txt, the only guide an AI in a
    web chat has."""
    text, pack = llms_txt.build(), script_docs.build_context_pack(merge_with_defaults({}))
    flat = " ".join(pack.split())
    for line in ("Do not rely on ctx.get(name, default): the default is not used when the field is there and None",
                 "Positions hold to settlement unless you set take_profit_pct / stop_loss_cents",
                 "apply the open-position and daily-loss limits"):
        assert line in text, line
        assert line in flat, line                # one text, two guides
    assert len(text.encode()) <= llms_txt.MAX_BYTES


def test_the_guide_says_the_basics_an_author_had_to_guess():
    """FAILED before: neither guide said what take_profit_pct is measured on, how long
    a waiting order waits, that decide() is not asked at the position limit,
    how a position can end, or that state outlives a restart."""
    doc = script_docs.CONTRACT_DOC
    for line in ("measured from the average price paid", "cancelled shortly before the close",
                 "decide() is not called at all", "BTC first", "Test exitReason, not",
                 "given back after a\nrestart", "A backtest starts with\nan empty `state`",
                 "id (the same number in on_fill and on_settle"):
        assert line in doc, line
    assert all(line in llms_txt.build() for line in ("decide() is not called at all", "Test exitReason, not"))
    # Each of those sentences against the code it describes.
    assert script_engine.crypto15m.ALL_ASSETS[0] == "BTC" and replay._COIN_ORDER["BTC"] == 0
    assert DEFAULT_CONFIG["crypto15m_maker_cancel_min"] == 1.0
    assert script_engine.STATE_SAVE_EVERY_S == 60.0
    source = open(script_engine.crypto15m_trader.__file__, encoding="utf-8").read() + \
        open(script_engine.__file__, encoding="utf-8").read() + open(sb.__file__, encoding="utf-8").read()
    for reason in ("settlement", "stop_loss", "take_profit", "script_exit", "unfilled_expired",
                   "script_refused", "never_placed"):
        assert f'"{reason}"' in doc and f'"{reason}"' in source, reason
    assert 'status="exited"' in source and '"id": pid' in source
    # 0.15 on a 60c entry sells once the middle is 69c (crypto15m_trader.should_take_profit).
    held = {"status": "filled", "filled_contracts": 1, "avg_entry_cents": 60.0, "tp_pct": 0.15}
    off = merge_with_defaults({"crypto15m_take_profit_cents": 0})
    assert script_engine.crypto15m_trader.should_take_profit(held, 0.69, off)
    assert not script_engine.crypto15m_trader.should_take_profit(held, 0.68, off)
    assert not script_engine.crypto15m_trader.should_take_profit({**held, "tp_pct": 0}, 0.99, off)


def test_null_is_not_a_value_for_a_number_or_a_switch():
    """Review of the round. {"max_entry_price_cents": null} was still written
    as the shipped 85 over the user's own 70 (the text "abc" was refused for
    exactly that). A list setting that ships as None still takes it."""
    assert wb._wrong_kind("max_entry_price_cents", None) == "must be a number, not null"
    assert wb._wrong_kind("enable_trading", None) == "must be true or false, not null"
    assert wb._wrong_kind("allowed_categories", None) is None
    assert wb._wrong_kind("max_entry_price_cents", 70) is None
