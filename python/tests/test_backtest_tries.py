"""Tries are counted and the newest third of the data is held back.

A script changed until its backtest looks good is fitted to the past. Before
this, an agent could test forty versions of a rule and each answer judged its
own run alone: the best of them read "Profitable in this data", and nothing in
the loop told a result found on the data from one that holds on other data.
"""
from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime, timedelta, timezone

import pytest

import backtest_tries as bt_tries
import db
import mcp_server
import mcp_workbench as wb
import replay
import script_backtest as sb
import service
from config import merge_with_defaults

UP = "def decide(ctx):\n    return {'side': 'up', 'price': 'ask'}\n"
T0 = datetime(2026, 7, 3, 12, 0, tzinfo=timezone.utc)
NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def profile(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "tries.db")
    db.init_db()


# ── which version, which stretch ─────────────────────────────────────────────

def test_a_comment_or_a_blank_line_is_not_a_new_version():
    cfg = merge_with_defaults({})
    same = "# buys up\n\ndef decide(ctx):\n    return {'side': 'up',   'price': 'ask'}  # always\n"
    assert bt_tries.version(UP, cfg) == bt_tries.version(same, cfg)


def test_another_rule_or_another_test_setting_is_a_new_version():
    cfg = merge_with_defaults({})
    down = UP.replace("'up'", "'down'")
    assert bt_tries.version(UP, cfg) != bt_tries.version(down, cfg)
    assert bt_tries.version(UP, cfg) != bt_tries.version(UP, {**cfg, "crypto15m_order_size": 7})
    assert bt_tries.version(UP, cfg) != bt_tries.version(UP, {**cfg, "script_max_open": 9})
    # A setting no script test reads is the same test again.
    assert bt_tries.version(UP, cfg) == bt_tries.version(UP, {**cfg, "min_edge_cents": 99})
    # Code that does not parse still gets a name of its own, it does not raise.
    assert bt_tries.version("def decide(:", cfg) != bt_tries.version("def decide(::", cfg)


def test_the_newest_third_is_held_back_only_when_both_parts_can_be_judged():
    closes = [900.0 * i for i in range(1, 97)]
    assert bt_tries.split(closes) == closes[-32]
    assert bt_tries.split(closes[:90]) == closes[60]
    # 89 quarter-hours: the held-back part would have 29, under what a range needs.
    assert bt_tries.split(closes[:89]) is None
    assert bt_tries.split([]) is None
    # Seven coins close together: a quarter-hour counts once.
    assert bt_tries.split(closes * 7) == closes[-32]


def test_only_different_versions_on_the_same_stretch_are_counted():
    day = 86400.0
    for ver, who, frm, to in (
            ("a", "you", NOW - 40 * day, NOW),
            ("a", "you", NOW - 40 * day, NOW),              # the same test again
            ("b", "mcp:sam", NOW - 40 * day, NOW),
            ("c", "mcp", NOW - 8 * day, NOW),               # under a quarter of a 40-day stretch
            ("d", "you", NOW - 90 * day, NOW - 50 * day)):  # an older stretch altogether
        bt_tries.note("script15m", ver, who, "work", frm, to, now=NOW)
    bt_tries.note("signals", "z", "you", "work", NOW - 40 * day, NOW, now=NOW)
    assert bt_tries.count("script15m", NOW - 40 * day, NOW) == {"total": 2, "byAgents": 1}
    # The short test covered all of a short stretch, and so did the long ones.
    assert bt_tries.count("script15m", NOW - 10 * day, NOW) == {"total": 3, "byAgents": 2}
    assert bt_tries.count("signals", NOW - 40 * day, NOW) == {"total": 1, "byAgents": 0}
    assert bt_tries.count("script15m", NOW - 40 * day, NOW, part="held") == {"total": 0, "byAgents": 0}


def test_rows_about_data_no_test_can_reach_are_dropped():
    old = NOW - (bt_tries.KEEP_DAYS + 1) * 86400.0
    bt_tries.note("script15m", "a", "you", "work", old - 100, old, now=old)
    bt_tries.note("script15m", "b", "you", "work", NOW - 100, NOW, now=NOW)
    with db.get_db() as conn:
        assert [r["version"] for r in conn.execute("SELECT version FROM backtest_tries")] == ["b"]


# ── the verdict knows the count ──────────────────────────────────────────────

def _result(edge_cents: float, events: int = 80, seed: int = 1, cost: float = 0.5) -> dict:
    """One contract a quarter-hour at `cost`, won often enough for about
    `edge_cents` a contract."""
    rng = random.Random(seed)
    p = cost + edge_cents / 100.0
    trades = []
    for i in range(events):
        won = rng.random() < p
        trades.append({
            "ticker": f"KXBTC15M-{i:05d}", "asset": "BTC", "side": "up", "costCents": cost * 100,
            "minsLeft": 5.0, "won": won, "pnlUsd": (1 - cost) if won else -cost, "contracts": 1,
            "at": f"{T0 + timedelta(minutes=15 * i):%Y-%m-%dT%H:%M:%SZ}", "exitReason": "settlement",
            "cluster": f"{i:05d}"})
    res = replay._summarize(trades, 1, events, [])
    res["fills"] = {"orders": events, "unfilled": 0}
    return res


def _with_tries(res: dict, tries: int) -> dict:
    return replay.verdict({**res, "tries": {"total": tries, "byAgents": 0}})


def test_a_thin_profit_is_luck_once_it_is_one_of_many_versions():
    res = next(r for s in range(200) if (r := _result(14.0, seed=s))["evLowCents"] is not None
               and 0 < r["evLowCents"] < 2)
    one = _with_tries(res, 1)
    assert one["id"] == "profitable" and one["triesLowCents"] is None and one["tries"] == 1
    many = _with_tries(res, 20)
    assert many["id"] == "could-be-luck" and many["tone"] == "warn"
    assert many["tries"] == 20 and many["triesLowCents"] <= 0 < many["lowCents"]
    assert many["triesHeld"] is False and one["triesHeld"] is None
    # The reason says how many versions and where the range starts with them.
    assert "20 versions" in many["reason"] and "20 tries" in many["text"]
    assert replay._cents(many["triesLowCents"]) in many["reason"]
    # The plain range is still there, unchanged: the count widens a second one.
    assert many["lowCents"] == one["lowCents"] and many["highCents"] == one["highCents"]


def test_a_real_edge_survives_the_count_and_says_so():
    res = _result(30.0, events=200, seed=3)
    v = _with_tries(res, 50)
    assert v["id"] == "profitable" and v["triesLowCents"] > 0 and v["triesHeld"] is True
    assert "50 script versions" in v["reason"]
    # More tries can only move the low end down.
    lows = [replay.tries_low_cents(res, n) for n in (2, 5, 20, 100, 1000)]
    assert lows == sorted(lows, reverse=True) and lows[0] < res["evLowCents"]


def test_the_count_changes_no_other_verdict():
    losing = _result(-30.0, events=200, seed=4)
    assert _with_tries(losing, 30)["id"] == _with_tries(losing, 1)["id"] == "losing"
    few = _result(10.0, events=12, seed=5)
    v = _with_tries(few, 30)
    assert v["id"] == "too-few" and v["triesLowCents"] is None
    # Still told: thirty versions on twelve events is worth knowing.
    assert "30 versions of a script have been tested on this data." in v["text"]
    none = replay.verdict({**replay._summarize([], 1, 0, []), "tries": {"total": 30}})
    assert none["id"] == "no-trades" and "30 versions" not in none["text"]


def test_the_best_of_twenty_no_edge_versions_rarely_reads_profitable():
    """What the count is for. Twenty versions with no edge, each on the same 80
    quarter-hours, 400 times over: judged alone, some version reads
    "profitable" in a large share of the runs; judged with the count, in few."""
    runs, versions = 400, 20
    alone = counted = at_the_end = 0
    for r in range(runs):
        tests = [_result(0.0, seed=r * 1000 + k) for k in range(versions)]
        alone += any(replay.verdict(t)["id"] == "profitable" for t in tests)
        # As it happens: the k-th version is judged knowing of k.
        counted += any(_with_tries(t, k + 1)["id"] == "profitable" for k, t in enumerate(tests))
        # And the user's last look, when all twenty are known.
        at_the_end += any(_with_tries(t, versions)["id"] == "profitable" for t in tests)
    assert alone / runs > 0.20
    assert counted / runs < 0.10
    assert at_the_end / runs < 0.05


# ── the script test holds the newest third back ──────────────────────────────

def _markets(n: int = 96):
    out = {}
    for i in range(n):
        start = T0 + timedelta(minutes=15 * i)
        close = start + timedelta(minutes=15)
        ticker = f"KXBTC15M-{start:%y%m%d%H%M}"
        out[ticker] = [{
            "ticker": ticker, "asset": "BTC", "yes_bid": .49, "yes_ask": .50, "up_prob": .495,
            "observed_at": f"{start + timedelta(seconds=s):%Y-%m-%d %H:%M:%S}",
            "mins_left": 15 - s / 60, "up_won": i % 2, "sig_close": f"{close:%Y-%m-%dT%H:%M:%SZ}",
        } for s in (60, 300, 600)]
    return out


def _close(rows) -> float:
    return datetime.strptime(rows[0]["sig_close"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def _at(trade) -> str:
    """A trade's time in the form heldBack.from has."""
    return str(trade["at"]).replace(" ", "T")[:19] + "Z"


@pytest.fixture
def play(monkeypatch):
    def _play(n=96, code=UP, **kw):
        by_window = _markets(n)
        found = [{"ticker": k, "close": _close(rows)} for k, rows in by_window.items()]
        monkeypatch.setattr(sb, "_found", lambda *a: found)

        def history(*a, until=None):
            part = {k: rows for k, rows in by_window.items() if until is None or _close(rows) < until}
            return [(part, replay._snapshots(part), 0)]
        monkeypatch.setattr(sb, "_history", history)
        return sb.run(merge_with_defaults({"script_max_open": 99, "crypto15m_order_size": 1}), code, **kw)
    return _play


def test_a_normal_test_stops_before_the_held_back_part(play):
    out = play()
    assert out["part"] == "work" and out["n"] == 64 and out["windowsScanned"] == 64
    hb = out["heldBack"]
    assert hb["available"] and not hb["shown"]
    assert (hb["quarterHours"], hb["workQuarterHours"]) == (32, 64)
    first_held = T0 + timedelta(minutes=15 * 64)
    assert hb["from"] == f"{first_held:%Y-%m-%dT%H:%M:%SZ}"
    # No trade in a market of the held-back part, by its own time.
    assert all(_at(t) < hb["from"] for t in out["trades"])
    assert out["tested"] == {"part": "work", "fromTs": T0.timestamp(),
                             "toTs": (first_held).timestamp(), "quarterHours": 64}
    assert "held back and not read" in hb["text"]


def test_the_check_shows_the_held_back_part_alone_with_its_own_counts(play):
    work, held = play(), play(held_back=True)
    assert held["part"] == "held" and held["heldBack"]["shown"]
    assert held["n"] == 32 and held["windowsScanned"] == 32
    assert held["fills"]["orders"] == 32 and work["fills"]["orders"] == 64
    assert held["trades"] and all(_at(t) >= held["heldBack"]["from"] for t in held["trades"])
    assert held["tested"]["fromTs"] == held["heldBack"]["fromTs"] == work["heldBack"]["fromTs"]
    assert held["verdict"]["heldBack"] is True and "held-back part" in held["verdict"]["text"]
    assert work["verdict"]["heldBack"] is False
    # Together they are the whole period, each market once.
    assert work["eventsWon"] + held["eventsWon"] == 48


def test_too_little_data_holds_nothing_back_and_says_so(play):
    out = play(n=60)
    assert out["part"] == "all" and out["n"] == 60
    hb = out["heldBack"]
    assert not hb["available"] and (hb["haveQuarterHours"], hb["needQuarterHours"]) == (60, 90)
    assert "No data was held back" in hb["text"]
    # Asked for anyway: there is no held-back part, so it is the normal test.
    again = play(n=60, held_back=True)
    assert again["part"] == "all" and again["n"] == 60 and not again["heldBack"]["shown"]


def test_a_script_with_no_decide_has_nothing_to_hold_back(play):
    out = play(code="def decide_signal(sig):\n    return None\n")
    assert "heldBack" not in out and "part" not in out


# ── counted where the test is asked for ──────────────────────────────────────

def test_each_new_version_adds_a_try_and_a_repeat_does_not(play):
    cfg = merge_with_defaults({})
    down = UP.replace("'up'", "'down'")
    first = bt_tries.apply(play(), code=UP, cfg=cfg)
    assert first["tries"] == {"total": 1, "byAgents": 0} and first["verdict"]["tries"] == 1
    again = bt_tries.apply(play(), code=UP, cfg=cfg)
    assert again["tries"]["total"] == 1
    by_ai = bt_tries.apply(play(code=down), code=down, cfg=cfg, who="mcp:sam")
    assert by_ai["tries"] == {"total": 2, "byAgents": 1} and by_ai["verdict"]["tries"] == 2
    # The user opening the AI's script is not at "one try": the count is of the data.
    mine = bt_tries.apply(play(code=down), code=down, cfg=cfg, who="you")
    assert mine["tries"] == {"total": 2, "byAgents": 1}
    assert mine["heldBack"]["looks"] == 0


def test_the_count_does_not_follow_switches_no_test_reads():
    """FAILED before: Stop all (crypto15m_enabled off), or a feed switch, made
    the same script "another version" and widened its range for nothing."""
    base = {"crypto15m_enabled": True, "crypto15m_spot_ws": True, "crypto15m_index_reads": True,
            "crypto15m_record_signals": True, "crypto15m_live": False, "crypto15m_stop_loss_pct": 0.3,
            "script_max_contracts": 20, "crypto15m_order_size": 1}
    v = bt_tries.version(UP, base)
    for key in ("crypto15m_enabled", "crypto15m_spot_ws", "crypto15m_index_reads", "crypto15m_record_signals",
                "crypto15m_live", "crypto15m_stop_loss_pct"):
        assert bt_tries.version(UP, {**base, key: not base[key] if isinstance(base[key], bool) else 0.9}) == v, key
    # What a test does read still makes a version.
    assert bt_tries.version(UP, {**base, "script_max_contracts": 5}) != v
    assert bt_tries.version(UP, {**base, "crypto15m_order_size": 3}) != v
    assert bt_tries.version(UP, {**base, "fixed_trade_usd": 7}) != v
    # The exits a script test overrides are exactly the ones left out.
    assert set(sb._EXIT_CFG) <= bt_tries._CFG_NOT_READ


def test_versions_tuned_on_another_period_are_counted():
    """FAILED before: forty versions on an agent's 60 days (older two thirds:
    days -60..-20) and the user's first test on the page's 30 days (-30..-10)
    said "one try": the two share half, a hair under the old bar."""
    day, now = 86400.0, 2_000_000_000.0
    for i in range(40):
        bt_tries.note("script15m", f"v{i}", "mcp:sam", "work", now - 60 * day, now - 20 * day - 900, now=now)
    got = bt_tries.count("script15m", now - 30 * day, now - 10 * day - 900)
    assert got == {"total": 40, "byAgents": 40}
    # Tuned on data this stretch barely touches: not this stretch's tries.
    assert bt_tries.count("script15m", now - 22 * day, now)["total"] == 0
    # A longer period's held-back third (-20..0) that shorter periods' normal
    # tests reached into is not unseen: each of those is a look at it.
    for i, days in enumerate((30, 28)):          # their older parts end 10 and 9.3 days ago
        bt_tries.note("script15m", f"short{i}", "you", "work", now - days * day, now - days * day / 3, now=now)
    assert bt_tries.count("script15m", now - 20 * day, now)["total"] == 2


def test_a_script_that_traded_and_then_failed_is_a_try():
    """FAILED before: an error on the last call left the whole result on the
    answer and no row, so any number of versions, and any number of looks at
    the held-back part, were free."""
    res = {"n": 28, "scriptError": "ZeroDivisionError: division by zero (line 9)", "source": "recorded",
           "tested": {"part": "held", "fromTs": 1000.0, "toTs": 30_000.0}, "heldBack": {"fromTs": 1000.0, "toTs": 30_000.0}}
    out = bt_tries.apply(dict(res), code=UP, cfg={}, who="mcp:sam")
    assert out["tries"] == {"total": 1, "byAgents": 1} and out["heldBack"]["looks"] == 1
    assert "verdict" in out


def test_a_range_the_tries_push_inside_the_datas_error_is_not_a_profit():
    """FAILED before: on downloaded prices (up to 7.8c off) a low end of +9.3c
    that five tries bring to +7.7c read "profitable ... stays above zero"."""
    found = None
    for seed in range(300):
        res = _result(18.0, events=200, seed=seed)
        res.update(source="history", dataKind="history")
        many = _with_tries(res, 1000)
        if replay.verdict(res)["id"] == "profitable" and 0 < (many["triesLowCents"] or 0) <= replay.HISTORY_ERROR_CENTS:
            found = many
            break
    assert found is not None, "no such result in 300 seeds: the helper's numbers moved"
    assert found["id"] == "could-be-luck" and found["triesHeld"] is False
    assert "inside what this data can be off by" in found["reason"]


def test_a_version_that_made_no_trade_or_failed_is_not_a_try(play):
    cfg = merge_with_defaults({})
    quiet = "def decide(ctx):\n    return None\n"
    out = bt_tries.apply(play(code=quiet), code=quiet, cfg=cfg)
    assert out["n"] == 0 and out["tries"]["total"] == 0 and out["verdict"]["id"] == "no-trades"
    broken = "def decide(ctx):\n    return 1 / 0\n"
    out = bt_tries.apply(play(code=broken), code=broken, cfg=cfg)
    assert out["scriptError"] and out["tries"]["total"] == 0
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM backtest_tries").fetchone()[0] == 0


def test_looks_at_the_held_back_part_are_counted_on_it(play):
    cfg = merge_with_defaults({})
    down = UP.replace("'up'", "'down'")
    bt_tries.apply(play(), code=UP, cfg=cfg)
    one = bt_tries.apply(play(held_back=True), code=UP, cfg=cfg)
    assert one["heldBack"]["looks"] == 1 and one["tries"]["total"] == 1
    two = bt_tries.apply(play(code=down, held_back=True), code=down, cfg=cfg, who="mcp")
    assert two["heldBack"]["looks"] == 2 and two["verdict"]["tries"] == 2
    # A normal test afterwards is told the part is no longer unseen.
    later = bt_tries.apply(play(), code=UP, cfg=cfg)
    assert later["heldBack"]["looks"] == 2
    # The older part's own count is of the normal tests on it: one version.
    assert later["tries"]["total"] == 1


def test_a_held_check_that_never_reached_the_held_part_shows_nothing_and_is_no_look(play):
    """FAILED before: stopped in the older part, it answered "0 trades" for the
    held-back part, as if the script had sat it out, and counted a look."""
    cfg = merge_with_defaults({})
    early = ("calls = [0]\n\ndef decide(ctx):\n    calls[0] += 1\n    if calls[0] > 5:\n        return 1 / 0\n"
             "    return {'side': 'up', 'price': 'ask'}\n")
    out = bt_tries.apply(play(code=early, held_back=True), code=early, cfg=cfg)
    assert out["scriptError"] and out["n"] == 0 and "tested" not in out
    assert out["verdict"]["id"] == "cannot-judge" and "before it reached the held-back part" in out["verdict"]["reason"]
    assert out["heldBack"]["looks"] == 0
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM backtest_tries").fetchone()[0] == 0
    # One that got there and failed in it was shown its trades: a look.
    late = early.replace("> 5", "> 80")
    out = bt_tries.apply(play(code=late, held_back=True), code=late, cfg=cfg)
    assert out["scriptError"] and out["n"] > 0 and out["heldBack"]["looks"] == 1
    assert any("cover the whole period that was played" in c for c in out["caveats"])


def test_a_count_that_fails_never_costs_the_test(play, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(bt_tries, "note", boom)
    out = bt_tries.apply(play(), code=UP, cfg=merge_with_defaults({}))
    assert out["n"] == 64 and out["verdict"]["id"]
    # ... and the result says its verdict does not allow for the tries.
    assert out["tries"] is None and out["caveats"][-1] == bt_tries.NOT_COUNTED
    assert bt_tries.apply(None, code=UP, cfg={}) is None


# ── the two doors: the page and an agent ─────────────────────────────────────

def test_the_handler_counts_the_window_as_you_and_passes_the_check_on(monkeypatch):
    seen = {}

    async def run_alone(job, params, timeout):
        seen.update(params)
        return {"n": 3, "source": "recorded", "netEvCentsPerContract": 1.0, "events": 3, "eventsWon": 2,
                "tested": {"part": "held" if params["heldBack"] else "work", "fromTs": NOW - 9000, "toTs": NOW},
                "heldBack": {"available": True, "fromTs": NOW - 9000, "toTs": NOW}, "equity": []}
    monkeypatch.setattr(service, "_run_alone", run_alone)
    out = asyncio.run(service._h_script_backtest({"code": UP, "sinceDays": 30}))
    assert seen["heldBack"] is False and out["tries"] == {"total": 1, "byAgents": 0}
    out = asyncio.run(service._h_script_backtest({"code": UP + "\n", "sinceDays": 30, "heldBack": True,
                                                  "by": "mcp:sam"}))
    assert seen["heldBack"] is True and out["heldBack"]["looks"] == 1
    assert out["tries"] == {"total": 1, "byAgents": 1}
    # Anything but a literal true is a normal test.
    asyncio.run(service._h_script_backtest({"code": UP, "heldBack": "yes"}))
    assert seen["heldBack"] is False


def test_an_agents_test_is_counted_as_that_agents_and_told_what_was_held_back():
    asked = []

    async def rpc(method, params):
        asked.append(params)
        return {"n": 0, "source": "recorded", "caveats": [],
                "heldBack": {"available": True, "shown": bool(params["heldBack"]), "text": "HELD-BACK TEXT."}}
    hooks = ("get_cfg", "is_authed", "rpc", "emit", "notify_phone", "submit", "cancel")
    before = {k: getattr(mcp_server.HOOKS, k) for k in hooks}
    mcp_server.configure(get_cfg=lambda: merge_with_defaults({}), is_authed=lambda: False,
                         rpc=rpc, emit=None, notify_phone=None, submit=None, cancel=None)
    try:
        out = asyncio.run(wb.t_backtest_script({"code": UP}, {"agent": "sam"}))
        assert asked[-1]["by"] == "mcp:sam" and asked[-1]["heldBack"] is False
        assert "HELD-BACK TEXT." in out["note"]
        asyncio.run(wb.t_backtest_script({"code": UP, "held_back": True}, {}))
        assert asked[-1]["by"] == "mcp" and asked[-1]["heldBack"] is True
        # A truthy string is not a deliberate check.
        asyncio.run(wb.t_backtest_script({"code": UP, "held_back": "true"}, {}))
        assert asked[-1]["heldBack"] is False
    finally:
        mcp_server.configure(**before)
    tool = next(t for t in mcp_server.TOOLS if t.name == "backtest_script")
    assert "held_back" in tool.schema["properties"] and "result.tries" in tool.description
    assert "verdict.tries" in wb._HOW_TO_READ and "heldBack" in wb._HOW_TO_READ
