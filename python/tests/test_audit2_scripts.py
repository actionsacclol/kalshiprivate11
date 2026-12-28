"""Second pass over the script test, the script guide and the agent tools.

What two reviewers still found after the December 2026 audit fixes:

  * three lists of ctx fields that disagreed, so real fields (strikeSource,
    quoteMs, ...) were called "not ctx fields", and an agent read the same
    warning twice;
  * the guide did not say what strikeSource means, or which fields no test
    can fill;
  * a script test on downloaded history lacked two warnings the 15m test has;
  * the script test kept its own copy of the data picker and of the accuracy
    sentence, asked the script more often than live does, and counted an
    order as "assumed to fill in full" when it was sent, not when it filled;
  * an agent's equity list was 25 thinned points of a whole run under a
    marker that said "the newest 25 of 1765";
  * a script with no decide() came back as "0 trades, $0.00".
"""
from __future__ import annotations

import asyncio
import json
import time
import zlib
from datetime import datetime, timedelta, timezone

import pytest

import crypto15m
import db
import market_history as mh
import mcp_server
import mcp_workbench as wb
import price_tape
import replay
import script_backtest as sb
import script_docs
import script_engine as se
import script_sandbox
from config import merge_with_defaults

UP = "def decide(ctx):\n    return {'side': 'up', 'price': 'ask'}\n"
T0 = datetime(2026, 7, 3, 12, 0, tzinfo=timezone.utc)
CLOSE = (int(time.time()) // 900 - 8) * 900
REAL_FIELDS = ["strikeSource", "quoteSource", "quoteMs", "yesBidSize", "yesAskSize", "arbSignal",
               "deltaUsd", "error", "open15mUsd", "openMarketCount"]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def app(tmp_path, monkeypatch):
    """A fresh profile, and an app that answers an agent tool with whatever the
    test put in `st["results"]`."""
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "audit2.db")
    db.init_db()
    se._compiled.clear()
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


def _market(coin="BTC", start=T0, up_won=1, quotes=((60, .49, .50), (300, .49, .50), (600, .49, .50))):
    """One recorded quarter-hour market: quotes are (seconds in, yes bid, yes ask)."""
    close = start + timedelta(minutes=15)
    ticker = f"KX{coin}15M-{start:%y%m%d%H%M}"
    return ticker, [{
        "ticker": ticker, "asset": coin, "yes_bid": b, "yes_ask": a, "up_prob": (a + b) / 2,
        "observed_at": f"{start + timedelta(seconds=s):%Y-%m-%d %H:%M:%S}",
        "mins_left": 15 - s / 60, "up_won": up_won, "sig_close": f"{close:%Y-%m-%dT%H:%M:%SZ}",
    } for s, b, a in quotes]


@pytest.fixture
def play(monkeypatch):
    """A script over recorded markets (no price tape unless a test gives one)."""
    def _play(markets, code, **cfg):
        by_window = dict(markets)
        monkeypatch.setattr(sb, "_history", lambda *a: [(by_window, replay._snapshots(by_window), 0)])
        return sb.run(merge_with_defaults({"script_max_open": 99, "crypto15m_order_size": 1, **cfg}), code)
    return _play


def _tape(monkeypatch, tape):
    monkeypatch.setattr(price_tape, "loader", lambda **k: lambda ticker: tape)


def _ms(seconds):
    return T0.timestamp() * 1000 + seconds * 1000


def _download(prices, n=1, no_coin_price=(), extra=None):
    """`n` finished quarter-hours of every coin in `prices` (coin -> yes bid in
    tenths of a cent), as the download keeps them: one price a minute. Coins in
    `no_coin_price` have no coin price in every second minute."""
    rows = []
    for k in range(n):
        at = CLOSE - k * 900
        for coin, price in prices.items():
            minutes = [[at - (14 - i) * 60, *[price] * 4, *[price + 10] * 4,
                        None if coin in no_coin_price and i % 2 else 101.0,
                        {"change5m_pct": 0.5, "sigma1m": 0.001, **(extra or {})}] for i in range(14)]
            rows.append((f"KX{coin}15M-{at}", coin, at, 1, 100.0, zlib.compress(json.dumps(minutes).encode())))
    mh._save(rows)


def _text(out):
    return " ".join(out["caveats"])


def _rows(lst):
    return [x for x in lst if isinstance(x, dict)]


# ── one list of ctx fields (task 1) ─────────────────────────────────────────

def test_every_ctx_field_is_known_and_documented_and_none_is_called_a_typo():
    # Was: CTX_KNOWN held the documented fields only, ten fewer than live hands a script.
    assert script_docs.CTX_KNOWN == set(sb.CTX_KEYS) | {"portfolio"}
    assert set(script_docs.FIELD_DOCS) == set(sb.CTX_KEYS)          # each one is in the guide
    assert script_docs.unknown_ctx_fields(REAL_FIELDS + ["portfolio", "minsLeft"]) == []
    assert script_docs.unknown_ctx_fields(["minutesLeft", "spot"]) == [
        "minutesLeft (did you mean minsLeft?)", "spot (did you mean spotUsd?)"]
    # The same holds for the fields a backtest really hands out.
    assert set(replay.tick_to_asset({}, merge_with_defaults({}), "")) <= script_docs.CTX_KNOWN


def test_live_only_is_one_list_for_the_guide_the_app_and_llms_txt():
    import llms_txt
    import service
    live_only = set(sb.LIVE_ONLY)
    pack = script_docs.build_context_pack(merge_with_defaults({}))
    flagged = {line.split('"')[1] for line in pack.splitlines()
               if line.startswith('- ctx["') and "[LIVE-ONLY: None during backtests]" in line}
    assert flagged == live_only
    in_llms = {line.split("`")[1] for line in llms_txt._fields().splitlines()
               if "(live only, None in backtests)" in line}
    assert in_llms == live_only
    panel = run(service._h_script_api_docs({}))["fields"]
    assert {f["name"] for f in panel if not f["backtestable"]} == live_only
    assert {f["name"] for f in panel} == set(sb.CTX_KEYS)
    # A field the test works out itself is not live-only anywhere.
    assert not live_only & {"strikeSource", "deltaUsd", "arbSignal"}


CHECKS = '''# krypt-script v1
# name: t
def decide(ctx):
    if ctx["strikeSource"] != "kalshi":
        return None
    if ctx.get("quoteSource") == "list":
        return None
    if ctx.get("yesAskSize") is not None and ctx["yesAskSize"] < 5:
        return None
    return None
'''


def _validate_as_the_app_does(app, code):
    import service
    app["results"]["scriptValidate"] = run(service._h_script_validate({"code": code, "trusted": False}))
    return run(wb.t_validate({"code": code}, {}))


def test_an_agent_reads_each_warning_once(app):
    import service
    out = _validate_as_the_app_does(app, CHECKS)
    # Was: also "Not ctx fields ...: quoteSource, strikeSource, yesAskSize (did you mean yesAsk?)".
    assert out["warnings"] == ["Reads ctx fields that are LIVE-ONLY (None during backtests): quoteSource, yesAskSize"]
    assert out["warnings"] == service._script_warnings(CHECKS) == script_docs.ctx_warnings(CHECKS)
    typo = "def decide(ctx):\n    return ctx.get('minutesLeft') or ctx['quoteMs']\n"
    out = _validate_as_the_app_does(app, typo)
    assert len(out["warnings"]) == len(set(out["warnings"])) == 2          # was 3: the typo line twice
    assert sum("Not ctx fields" in w for w in out["warnings"]) == 1
    assert sum("LIVE-ONLY" in w for w in out["warnings"]) == 1
    # An app that answers without them (an older one) still gets the lines, once.
    app["results"]["scriptValidate"] = {"ok": True, "errors": [], "warnings": ["kept"]}
    assert run(wb.t_validate({"code": typo}, {}))["warnings"] == script_docs.ctx_warnings(typo) + ["kept"]


# ── what the guide says (task 2) ────────────────────────────────────────────

def test_the_guide_explains_the_strike_source_and_the_fields_no_test_fills():
    doc, fields = script_docs.CONTRACT_DOC, script_docs.FIELD_DOCS
    strike = doc[doc.index("Early in a market"):doc.index("OPTIONAL HOOKS")]
    for word in ('"open"', '"kalshi"', "strikeUsd", "deltaUsd", "deltaPct", "deltaSignedPct", "modelProb",
                 "edgeNetCents", "None"):
        assert word in strike, word
    assert "'kalshi'" in fields["strikeSource"] and "'open'" in fields["strikeSource"]
    for name in REAL_FIELDS:
        assert fields[name].split(" — ")[1], name
    # What a test really hands out while the strike is not published (replay._label).
    row = {"strike": 5.0, "delta_pct": 1.0, "delta_signed_pct": 1.0, "model_prob": 0.5, "edge_net_cents": 1.0,
           "strike_source": "open"}
    labelled = replay._label(dict(row), {"up_won": 1, "close_time": "x", "strike": 5.0})
    assert labelled["strike_unknown"] and all(labelled[k] is None for k in replay._STRIKE_FIELDS)


def test_the_guide_says_when_manage_is_called_and_how_downloaded_history_asks():
    doc = script_docs.CONTRACT_DOC
    manage = doc[doc.index("def manage"):doc.index("def decide_signal")]
    assert "minsLeft can be None" in manage and "manage() is not called" in manage
    assert "result is not booked yet" in manage
    decide = doc[doc.index("`decide(ctx)` is called"):doc.index("`ctx` is a plain dict")]
    assert "once a minute, at the whole minute" in decide and "settlePrints is always 0" in decide
    assert "always 0 in downloaded history" in script_docs.FIELD_DOCS["settlePrints"]
    # The key that only a test had is in no text.
    pack = script_docs.build_context_pack(merge_with_defaults({}))
    assert "totalPnlUsd" not in pack and "totalPnlUsd" not in sb.portfolio_ctx(None, [], 0, 0.0)


def test_the_guide_s_one_budget_is_the_engine_s():
    assert script_docs.LIVE_BUDGET_MS == script_docs.TEST_BUDGET_MS == sb.DECIDE_BUDGET_MS == se.DECIDE_BUDGET_MS


# ── downloaded history: the two warnings of the 15m test (task 3) ───────────

MOVE = "def pick(c):\n    return c['velocity1mPct']\ndef decide(ctx):\n    pick(ctx)\n    return {'side': 'up', 'price': 'ask'}\n"


def test_a_script_that_reads_a_one_minute_coin_value_is_warned_on_downloaded_history():
    _download({"BTC": 600}, extra={"velocity1m_pct": 0.1})
    cfg = merge_with_defaults({})
    out = sb.run(cfg, MOVE, since_days=7)                      # read in a helper, under another name
    assert out["source"] == "history" and out["n"] == 1
    assert ("The script read velocity1mPct. In downloaded history this value comes from finished minutes; "
            "live it includes the minute still forming") in _text(out)
    both = MOVE.replace("return c['velocity1mPct']", "return c['velocity1mPct'], c['ema1VsSma5Pct']")
    assert "The script read velocity1mPct and ema1VsSma5Pct. In downloaded history these values" in _text(
        sb.run(cfg, both, since_days=7))
    # Only when it read one, and the names are replay's own list.
    assert "minute still forming" not in _text(sb.run(cfg, UP, since_days=7))
    assert set(replay.HISTORY_COARSE_FIELDS) == {"velocity1mPct", "ema1VsSma5Pct"}


def test_a_script_test_names_the_coins_with_no_coin_price_for_part_of_the_minutes():
    _download({"BTC": 600, "BNB": 600}, no_coin_price={"BNB"})
    out = sb.run(merge_with_defaults({}), UP, since_days=7)
    text = _text(out)
    assert "No current coin price for part of the downloaded minutes: BNB 50%." in text
    assert "modelProb are missing or a minute old for the script" in text
    assert "minimum-move check" not in text                    # the 15m bot's check, not a script's
    # A coin that does not trade is read for the others, and is not named.
    only_btc = sb.run(merge_with_defaults({"crypto15m_assets": ["BTC"]}), UP, since_days=7)
    assert "No current coin price" not in _text(only_btc)
    # The share and the coins are market_history's own.
    tally = {}
    mh.count_coin_gaps(mh.load(mh.markets(7, ["BNB"]))[0], tally)
    assert sb._coin_gap_note(tally).startswith(mh.coin_gap_caveat(tally).partition(". ")[0] + ". ")
    assert sb._coin_gap_note({"BTC": [0, 14]}) is None


# ── replay's rules, not copies of them (task 4) ─────────────────────────────

def test_the_data_picker_is_replay_s(app, monkeypatch):
    assert sb.ENOUGH_WINDOWS is replay.ENOUGH_WINDOWS
    assert not hasattr(sb, "_late_share") and not hasattr(sb, "_LATE_SAMPLE")
    for tool in ("backtest_script", "backtest_crypto15m"):     # guard: the number in the tool text is that one
        assert f"({replay.ENOUGH_WINDOWS} quarter-hours)" in mcp_server._BY_NAME[tool].description
    asked = []
    monkeypatch.setattr(replay, "pick_source", lambda *a: asked.append(a) or "history")
    assert sb._pick_source("production", 7, ["BTC"]) == "history" and asked == [("production", 7, ["BTC"])]
    # The agent's 15m test picks with the same function (was: script_backtest's own copy).
    app["results"]["c15Backtest"] = replay._summarize([], 1, 0, [])
    run(wb.t_backtest_c15({}, {}))
    assert app["asked"][0][1]["source"] == "history" and len(asked) == 2
    assert asked[1][:2] == ("production", 60)
    # The line for the result uses replay's count of late recordings.
    monkeypatch.setattr(replay, "_settled_markets", lambda *_a: [
        {"ticker": f"K-{i}", "close": float(i)} for i in range(100)])
    monkeypatch.setattr(replay, "late_share", lambda markets, tape_of=None: 0.25)
    notes = []
    sb._pick_source("production", 7, None, notes)
    assert notes and notes[0].startswith("About 25 of your 100 recorded quarter-hours do not count")
    monkeypatch.setattr(replay, "pick_source", lambda *a: "recorded")
    assert sb._pick_source("production", 7, None, notes := []) == "recorded" and not notes


def test_the_accuracy_sentence_is_replay_s_measured_one():
    _download({"BTC": 600})
    out = sb.run(merge_with_defaults({}), UP, since_days=7)
    assert all(line in out["caveats"] for line in replay.history_caveats(script=True))
    assert "19 in 20" not in _text(out) and "within about 3" not in _text(out)
    assert str(replay.HISTORY_CHECK["markets"]) in _text(out)


ASK = "def decide(ctx):\n    log('asked')\n"


def test_a_script_is_asked_once_a_pass_of_its_own_engine(play):
    # A price every 2 s for ten minutes. Live asks every script_poll_sec (5 s).
    times = range(60, 661, 2)
    out = play([_market(quotes=[(s, .49, .50) for s in times])], ASK)
    clock = replay.LookClock(5.0)
    want = sum(clock.due(float(s)) for s in times)
    assert want == 121
    assert out["scriptLogs"].count("asked") == want            # was 151: once every 4 s
    slow = play([_market(quotes=[(s, .49, .50) for s in times])], ASK, script_poll_sec=10)
    assert slow["scriptLogs"].count("asked") == 61             # was 101: once every 6 s
    # The clock is the script engine's, not the 15m bot's (the base sets that one).
    sim = sb._ScriptReplay(script_sandbox.CompiledScript("t", ASK, trusted=False),
                           merge_with_defaults({"script_poll_sec": 7, "crypto15m_poll_sec": 4}),
                           deadline=time.perf_counter() + 60)
    assert isinstance(sim.pace, replay.LookClock) and sim.pace.poll == 7.0


SELL_LATE = UP + "def manage(position, ctx):\n    if position['minsLeft'] is not None and position['minsLeft'] < 1:\n        return 'sell'\n"


def test_a_sale_near_the_close_of_a_quiet_order_book_uses_the_order_book(play, monkeypatch):
    # The live order book, quiet: a row every 20 s to the end, 59c bid. The row
    # the script sells on is 15 s after the last one and shows another price.
    book = [[_ms(s), 590, 600, 40, 40] for s in range(60, 881, 20)]
    _tape(monkeypatch, price_tape.Tape([], [], book))
    out = play([_market(quotes=((60, .59, .60), (895, .69, .70)))], SELL_LATE)
    trade = out["trades"][0]
    assert trade["exitReason"] == "script_exit" and trade["costCents"] == 60.0
    # Sold at the order book's 59c. Without the market's close, the last rows of
    # the tape counted as a hole and the sale took the row's 69c: +5.8c.
    assert trade["pnlUsd"] == pytest.approx(0.59 - 0.60 - 0.07 * 0.6 * 0.4 - 0.07 * 0.59 * 0.41, abs=0.0006)
    assert out["fills"]["taped"] == 1


SELL_MID = ("def decide(ctx):\n    return {'side': 'up', 'price': 'ask', 'size': 5}\n"
            "def manage(position, ctx):\n    if position['minsLeft'] is not None and position['minsLeft'] < 6:\n"
            "        return 'sell'\n")


def test_a_sale_on_a_snapshot_row_is_not_counted_as_tested_on_the_order_book(play, monkeypatch):
    # The order book stops at 300 s (the app was closed). The script sells on a
    # saved snapshot at 600 s: that price is not the tape's, and its size is unseen.
    book = [[_ms(s), 590, 600, 40, 40] for s in range(60, 301, 20)]
    _tape(monkeypatch, price_tape.Tape([], [], book))
    out = play([_market(quotes=((60, .59, .60), (600, .79, .80)))], SELL_MID, script_max_contracts=20)
    assert out["trades"][0]["exitReason"] == "script_exit" and out["trades"][0]["contracts"] == 5
    fills = out["fills"]
    assert (fills["taped"], fills["noSize"]) == (0, 1)         # was (1, 0)
    assert "only price snapshots" in _text(out) and "detailed price recording" not in _text(out)
    assert "more than one contract (up to 5)" in _text(out)


# ── noSize is counted at the fill (task 5) ──────────────────────────────────

def test_an_order_that_never_fills_is_not_counted_as_assumed_to_fill(play, monkeypatch):
    never = "def decide(ctx):\n    return {'side': 'up', 'price': 30, 'size': 10}\n"       # 30c is never reached
    for tape in (None, price_tape.Tape([[_ms(s), 490, 500] for s in (60, 300, 600)], [])):
        _tape(monkeypatch, tape)
        out = play([_market()], never, script_max_contracts=20)
        assert (out["fills"]["orders"], out["fills"]["unfilled"], out["n"]) == (1, 1, 0)
        assert out["fills"]["noSize"] == 0                     # was 1: counted when it was sent
        assert "more than one contract" not in _text(out)
        # One that fills is still counted, once.
        big = play([_market()], "def decide(ctx):\n    return {'side': 'up', 'price': 'ask', 'size': 10}\n",
                   script_max_contracts=20)
        assert (big["fills"]["noSize"], big["n"]) == (1, 1)
        assert "more than one contract (up to 10)" in _text(big)


def test_orders_in_markets_with_no_tape_are_counted_and_said(play, monkeypatch):
    _tape(monkeypatch, None)
    out = play([_market()], UP)
    assert out["fills"]["noTape"] == 1                         # was 0: the script test never counted it
    assert replay.tapeless_caveat(1, 1) in out["caveats"]
    assert out["verdict"]["data"]["bareOrders"] == 1
    # A market with a tape is not one of them.
    _tape(monkeypatch, price_tape.Tape([[_ms(s), 490, 500, 9, 9] for s in range(60, 890, 4)], []))
    assert play([_market()], UP)["fills"]["noTape"] == 0


def test_downloaded_history_has_no_order_without_a_tape():
    # Guard: a minute's path is its tape, so the line about saved snapshots never shows there.
    _download({"BTC": 600})
    hist = sb.run(merge_with_defaults({}), UP, since_days=7, source="history")
    assert hist["fills"]["noTape"] == 0 and "no price recording" not in _text(hist)


# ── what an agent is shown (task 6) ─────────────────────────────────────────

def _trades(n):
    """`n` trades a minute apart that win for the first 60% and then lose."""
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [{"ticker": f"K-{i}", "asset": "BTC", "side": "up", "costCents": 50.0, "minsLeft": 5.0,
             "won": i < n * 0.6, "pnlUsd": 0.48 if i < n * 0.6 else -0.52, "contracts": 1,
             "at": f"{start + timedelta(minutes=i):%Y-%m-%d %H:%M:%S}", "exitReason": "settlement",
             "cluster": str(i)} for i in range(n)]


def test_the_equity_an_agent_gets_is_the_whole_curve_and_says_so():
    res = replay._summarize(_trades(1000), 1, 1000, [])
    assert len(res["equity"]) < 1000                           # the engine thinned it already
    out = wb._backtest_answer("note", res, {})["result"]
    marker, points = out["equityNote"], out["equity"]       # the sentence stands beside the list
    # Was: "... 975 older not shown: these are the newest 25 of 1000", over 25
    # thinned points that covered far more than 25 trades.
    assert "newest" not in marker and "older not shown" not in marker
    assert marker.startswith("... 25 points of the whole curve") and "(1000 trades)" in marker
    assert len(points) == 25 and all(p in res["equity"] for p in points)
    values = [p["value"] for p in res["equity"]]
    assert points[0] == res["equity"][0] and points[-1] == res["equity"][-1]
    assert max(p["value"] for p in points) == max(values) and min(p["value"] for p in points) == min(values)
    assert points[-1]["value"] == pytest.approx(res["totalPnlUsd"], abs=0.01)
    assert [p["at"] for p in points] == sorted(p["at"] for p in points)
    # The lists of rows keep their newest, as before.
    assert out["tradesNote"] == "... 975 older not shown: these are the newest 25 of 1000"
    # A short curve is given whole, with no marker.
    short = wb._backtest_answer("note", replay._summarize(_trades(20), 1, 20, []), {})["result"]
    assert len(short["equity"]) == 20 and all(isinstance(p, dict) for p in short["equity"])
    assert "equityNote" not in short and "tradesNote" not in short
    assert "equity shows points spread over the whole run" in wb._HOW_TO_READ


def test_the_reading_note_explains_the_counts_it_sends():
    text = wb._HOW_TO_READ
    for word in ("snapshots", "late", "noSize", "noTrades", "noTape", "printed", "taped", "eventsWon",
                 "eventsLost", "dataKind", "source says", "contractsTraded", "stillOpen", "sizeAssumed"):
        assert word in text, word
    # Every count the engine sends in `fills` for an order's recording is named.
    st = replay._Replay(merge_with_defaults({})).st
    for key in ("taped", "printed", "snapshots", "late", "noSize", "noTrades", "noTape"):
        assert key in st and key in text, key
    assert f"about {replay.HISTORY_ERROR_CENTS:.0f} cents on downloaded minute" in text


def test_a_patch_says_what_the_test_really_ran_with():
    patch = {"script_max_open": 100000, "script_max_contracts": 50, "max_open": 7}
    note = wb._patch_note(patch, wb._patched(patch))["configPatch"]
    assert note["applied"] == ["script_max_contracts", "script_max_open"] and note["ignored"] == ["max_open"]
    assert note["ranWith"] == {"script_max_open": 100}         # the app's own limit; was not said
    assert "changed nothing" in note["note"] and "ranWith" in note["note"]
    plain = wb._patch_note({"script_max_open": 7}, wb._patched({"script_max_open": 7}))["configPatch"]
    assert "ranWith" not in plain and "ignored" not in plain


def test_an_agent_s_15m_test_reports_the_limited_value(app):
    app["results"]["scriptBacktest"] = {**replay._summarize([], 1, 0, []), "source": "recorded"}
    out = run(wb.t_backtest_script({"code": UP, "config_patch": {"script_max_open": 100000}}, {}))
    assert out["data"]["configPatch"]["ranWith"] == {"script_max_open": 100}


def test_an_agent_is_not_told_to_flip_a_script_to_trusted(app):
    errors = script_sandbox.validate("import os\ndef decide(ctx):\n    return None\n")
    # The mode exists in the app (Strategies page), so the user at the desk still reads the hint.
    assert len(errors) == 1 and errors[0].endswith(
        "(math and statistics are already available" + script_sandbox.TRUSTED_HINT + ")")
    app["results"]["scriptValidate"] = {"ok": False, "errors": errors, "warnings": []}
    out = run(wb.t_validate({"code": "import os\n"}, {}))
    assert out["errors"] == ["line 1: imports are not allowed in sandboxed scripts "
                             "(math and statistics are already available)"]
    app["results"]["scriptSave"] = {"script": {"name": "x"}, "errors": errors, "warnings": []}
    saved = run(wb.t_save_script({"code": "import os\n"}, {"client": "pytest"}))
    assert "Trusted" not in " ".join(saved["errors"]) and "imports are not allowed" in saved["errors"][0]


# ── a script with no decide() (task 7) ──────────────────────────────────────

def test_a_script_with_no_decide_does_not_come_back_as_zero_trades_and_zero_dollars():
    out = sb.run(merge_with_defaults({}), "def decide_signal(signal):\n    return None\n")
    # Was: totalPnlUsd 0.0 and maxDrawdownUsd 0.0, a strategy that was tested and never traded.
    for key in ("winRate", "netEvCentsPerContract", "totalPnlUsd", "maxDrawdownUsd", "source", "dataKind"):
        assert out[key] is None, key
    assert "no decide()" in out["note"] and "Its result is in signalResult." in out["note"]
    assert "not a result" in out["note"]
    assert out["verdict"]["id"] == "no-trades" and out["verdict"]["reason"] in out["note"]
    assert out["verdict"]["data"]["text"] == "No 15m markets were tested."
    assert out["signalResult"]["verdict"]["id"] == "no-trades" and out["signalResult"]["totalPnlUsd"] == 0
    # With no decide_signal() either, it does not point at a result that is not there.
    only = sb.run(merge_with_defaults({}), "def supervise(app):\n    return None\n")
    assert "signalResult" not in only and "signalResult" not in only["note"]
    assert "nothing was tested" in only["note"] and only["totalPnlUsd"] is None
    # A script with decide() that makes no trade keeps its plain zeros: it WAS tested.
    _download({"BTC": 600})
    quiet = sb.run(merge_with_defaults({}), "def decide(ctx):\n    return None\n", since_days=7)
    assert quiet["totalPnlUsd"] == 0 and "note" not in quiet and quiet["source"] == "history"


# ── llms.txt prose (task 9) ─────────────────────────────────────────────────

def test_llms_txt_takes_the_budget_from_the_code_and_excepts_tp_pct(monkeypatch):
    import llms_txt
    text = llms_txt.build()
    assert f"About {sb.DECIDE_BUDGET_MS:.0f} ms a call." in text
    assert "a position's `tpPct` and `unrealizedPct`, which are fractions" in text
    monkeypatch.setattr(sb, "DECIDE_BUDGET_MS", 80.0)
    assert "About 80 ms a call." in llms_txt.build()           # was the words "About 50 ms"
    # What the sentence says of tpPct is what the engine does with it.
    assert "tpPct and unrealizedPct are fractions" in script_docs.CONTRACT_DOC


# ── the inventory counts the downloaded file (task 10) ──────────────────────

def test_the_app_s_inventory_counts_downloaded_history(app):
    import service
    _download({"BTC": 600, "ETH": 600}, n=2)
    stats = run(service._h_collection_stats({}))
    got = stats["downloaded"]                                  # was: no such key
    assert got == {"markets15m": 4, "from": mh._iso(CLOSE - 900), "to": mh._iso(CLOSE),
                   "signalMoments": 0, "downloadRunning": False}
    assert got == wb._downloaded()
    # The agent tool shows that same block, with its note.
    app["results"]["collectionStats"] = stats
    out = run(wb.t_inventory({}, {}))
    assert {k: v for k, v in out["downloaded"].items() if k != "note"} == got
    assert "Only the user" in out["downloaded"]["note"]


def test_an_unreadable_download_file_is_not_called_empty(monkeypatch):
    import service

    def broken():
        raise OSError("locked")

    monkeypatch.setattr(mh, "status", broken)
    assert service._downloaded_history() is None


# ── the activity label (task 11) ────────────────────────────────────────────

def test_a_backtest_s_activity_label_shows_its_days():
    label = lambda args: mcp_server.summarize_call("backtest_script", args, {}, "paper")["summary"]
    assert label({"since_days": 30}) == "backtest script · 30d"            # was "backtest script"
    assert label({}) == "backtest script"
    assert label({"days": 30}) == "backtest script"                         # never the tools' argument
    # Only a whole number the tool runs as given: nothing else is echoed.
    for odd in ("sk-ant-api03-secret", True, 0, -3, 400, 30.5, [30]):
        assert label({"since_days": odd}) == "backtest script", odd
    assert mcp_server.summarize_call("backtest_crypto15m", {"since_days": 7}, {}, "paper")["summary"] == (
        "backtest crypto15m · 7d")
    assert "since_days" in mcp_server._BY_NAME["backtest_script"].schema["properties"]
