"""Faults four first-time users found in 7.0.0 (2026-12-26): a newcomer, a
manual Kalshi trader, a trader who runs their own bots, and an AI connected
through the agent server. Each test is one of the things they hit."""
import asyncio

import pytest

import mcp_server
import terminal


def _row(ticker, mins, volume=1000, category="Sports"):
    return {"ticker": ticker, "minutesToEnd": mins, "minutesToClose": mins,
            "volume": volume, "category": category, "midCents": 50.0}


# ── "find markets that end in the next 48 hours" ────────────────────────────

def test_a_market_about_to_end_can_be_left_out():
    rows = [_row("A", 4), _row("B", 90), _row("C", 60 * 30), _row("D", 60 * 72)]
    kept, skipped, _ = terminal.apply_filters(rows, {"maxHoursToClose": 48, "minMinutesToEnd": 60})
    assert [r["ticker"] for r in kept] == ["B", "C"] and skipped == 0


def test_a_market_with_no_end_time_is_skipped_not_called_soon():
    kept, skipped, _ = terminal.apply_filters(
        [{"ticker": "X", "minutesToEnd": None, "minutesToClose": None, "volume": 5}],
        {"minMinutesToEnd": 60})
    assert kept == [] and skipped == 1


def test_the_agent_tool_hands_its_filters_to_the_terminal(monkeypatch):
    seen = {}

    async def discover(column, limit=60, refresh=False, watchlist=None, filters=None):
        seen.update(column=column, limit=limit, filters=filters)
        return {"rows": [], "note": "n", "categories": ["Sports", "Politics"]}

    monkeypatch.setattr(terminal, "discover", discover)
    out = asyncio.run(mcp_server.t_discover(
        {"column": "volume", "within_hours": 48, "min_minutes": 60, "min_volume": 500, "category": "Sports"}, {}))
    assert seen["column"] == "volume"
    assert seen["filters"] == {"maxHoursToClose": 48, "minMinutesToEnd": 60, "minVolume": 500,
                               "categories": ["Sports"]}
    # Nothing found in a category: the categories that exist come back.
    assert out["markets"] == [] and out["categories"] == ["Sports", "Politics"]


def test_no_filter_asked_for_is_no_filter(monkeypatch):
    seen = {}

    async def discover(column, limit=60, refresh=False, watchlist=None, filters=None):
        seen["filters"] = filters
        return {"rows": []}

    monkeypatch.setattr(terminal, "discover", discover)
    asyncio.run(mcp_server.t_discover({"column": "closing"}, {}))
    assert seen["filters"] is None


@pytest.mark.parametrize("bad", [{"within_hours": "48"}, {"min_minutes": -1}, {"min_volume": True}])
def test_a_filter_that_is_not_a_number_is_refused(bad):
    with pytest.raises(mcp_server.ToolError):
        asyncio.run(mcp_server.t_discover({"column": "volume", **bad}, {}))


# ── What a connected AI could not find out ──────────────────────────────────

def test_get_status_names_each_switch_that_is_off_as_the_app_names_it():
    import os
    off = mcp_server.switched_off({"mcp_allow_research": True})
    assert [o["switch"] for o in off] == [
        "Write & backtest strategy scripts", "Switch its own scripts on and off",
        "Change strategy settings", "Engine switches, live mode & risk limits"]
    assert mcp_server.switched_off({p: True for p in mcp_server.PERMISSIONS}) == []
    assert set(mcp_server.PERMISSION_SWITCHES) == set(mcp_server.PERMISSIONS)
    tsx = open(os.path.join(os.path.dirname(__file__), "..", "..", "src", "components", "agents",
                            "LimitsPanel.tsx"), encoding="utf-8").read()
    for label, _ in mcp_server.PERMISSION_SWITCHES.values():
        assert f"label: '{label}'" in tsx, label
    assert "Trading and limits" in mcp_server.PERMISSIONS_WHERE


def test_the_instructions_say_what_a_strategy_can_trade():
    assert "Scripts trade only 15-minute crypto markets" in mcp_server.INSTRUCTIONS
    # The part some apps cut to still stands alone.
    assert mcp_server.INSTRUCTIONS[:512].startswith("Krypt Trader: Kalshi prediction markets")


def test_an_agent_sees_what_its_script_did(monkeypatch):
    import mcp_workbench as wb
    monkeypatch.setattr(wb, "_results", lambda: {"mcp-1": {"n": 2, "open": 1, "wins": 1, "losses": 0, "pnlUsd": 0.34}})
    monkeypatch.setattr(wb, "_script", lambda sid: {"id": sid, "name": "Mine", "code": "x", "author": "agent:a"})
    got = asyncio.run(wb.t_get_script({"id": "mcp-1"}, {}))
    assert got["results"] == {"n": 2, "open": 1, "wins": 1, "losses": 0, "pnlUsd": 0.34}
    assert "not in get_portfolio" in got["note"]
    # A script that placed nothing has no result: null, never zeros.
    assert asyncio.run(wb.t_get_script({"id": "mcp-2"}, {}))["results"] is None


def test_saving_under_an_id_nobody_gave_out_is_refused(monkeypatch):
    import mcp_workbench as wb
    monkeypatch.setattr(wb, "_script", lambda sid: None)
    monkeypatch.setattr(wb, "_author", lambda ctx: "agent:a")
    monkeypatch.setattr(wb, "_forecast_only", lambda ctx: None)
    with pytest.raises(mcp_server.ToolError, match="No script with that id"):
        asyncio.run(wb.t_save_script({"code": "def decide(ctx):\n    return None\n", "id": "user-123"}, {}))


def test_a_paper_script_says_what_going_live_does(monkeypatch):
    import kalshi_auth
    import mcp_workbench as wb
    monkeypatch.setattr(kalshi_auth, "is_paper", lambda: True)
    word, means = wb._scripts_mode({"scripts_live_enabled": True, "scripts_paper_mode": False})
    assert word == "paper" and "the user's own money" in means and "Tell the user" in means
    word, means = wb._scripts_mode({"scripts_live_enabled": True, "scripts_paper_mode": True})
    assert word == "paper" and "own money" not in means


# ── "Whale wins 100.0%" ─────────────────────────────────────────────────────

def test_a_combo_market_print_is_never_a_whale_signal(monkeypatch):
    import categorize
    import kalshi_ws
    import scanner
    assert categorize.is_combo_market("KXMVECROSSCATEGORY-S2026KO3TE4PZQUFZCYNI-AE2K7DN4V")
    assert categorize.is_micro_market("kxmvesportsmultigame-1-2")
    assert not categorize.is_micro_market("KXNFLGAME-26DEC27NENYJ-NE")
    prints = [
        # The maker's side of a parlay, $7,691 at 96c.
        {"trade_id": "a", "ticker": "KXMVECROSSCATEGORY-S1-X", "count_fp": "8012", "taker_side": "no",
         "yes_price_dollars": "0.04", "no_price_dollars": "0.96"},
        # Nothing left to win at 99c, in any market.
        {"trade_id": "b", "ticker": "KXNFLGAME-1-MIN", "count_fp": "9000", "taker_side": "yes",
         "yes_price_dollars": "0.99", "no_price_dollars": "0.01"},
    ]
    monkeypatch.setattr(kalshi_ws, "recent_trades", lambda limit=1000: prints)
    monkeypatch.setattr(scanner, "_note_coverage", lambda *a, **k: None)
    monkeypatch.setattr(scanner, "_trade_age_sec", lambda t, now=None: 1.0)
    assert asyncio.run(scanner.scan_whales({"min_whale_usd": 2500})) == (0, [])


# ── New installs: the main bot follows nothing until its owner picks what ────

def test_both_signal_switches_are_off_by_default():
    from config import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["trade_whales"] is False and DEFAULT_CONFIG["trade_momentum"] is False
    import os
    ts = open(os.path.join(os.path.dirname(__file__), "..", "..", "electron", "system", "settings-store.ts"),
              encoding="utf-8").read()
    assert "tradeWhales: false," in ts and "tradeMomentum: false," in ts


def test_a_backtest_of_settings_with_no_signal_on_runs_with_both_and_says_so_first(monkeypatch):
    import replay
    from config import DEFAULT_CONFIG
    seen = []

    def run(cfg, *_a, **_k):
        seen.append((cfg["trade_whales"], cfg["trade_momentum"]))
        return ({"n": 0, "caveats": ["another"], "trades_all": [], "totalPnlUsd": 0.0}, 0)
    monkeypatch.setattr(replay, "_run_main", run)
    monkeypatch.setattr(replay, "judged", lambda out, _unit: out)
    out = replay.replay_main(dict(DEFAULT_CONFIG))
    assert seen == [(True, True)]
    assert out["caveats"][0] == replay.SIGNALS_OFF_CAVEAT
    # Settings that follow one signal are tested as they are, with no such note.
    seen.clear()
    out = replay.replay_main({**DEFAULT_CONFIG, "trade_whales": True})
    assert seen == [(True, False)] and replay.SIGNALS_OFF_CAVEAT not in out["caveats"]


# ── The AI seat, second round ───────────────────────────────────────────────

def test_the_long_field_guide_comes_once_and_again_on_request(monkeypatch):
    """FAILED before: 6,000 characters of howToRead rode on every backtest
    answer, ten times for ten versions tested."""
    import mcp_workbench as wb
    wb._how_sent.clear()
    ctx = {"agent": "sam"}
    assert wb._how_to_read(ctx, {}) == wb._HOW_TO_READ
    short = wb._how_to_read(ctx, {})
    assert short == wb._HOW_SHORT and len(short) < 600
    # What no result may be read without is in the short form too.
    for word in ("verdict", "profitable", "not zero", "caveats", "explain true"):
        assert word in short, word
    assert wb._how_to_read(ctx, {"explain": True}) == wb._HOW_TO_READ
    # Per agent, and whole again once it is old.
    assert wb._how_to_read({"agent": "other"}, {}) == wb._HOW_TO_READ
    wb._how_sent["sam"] -= wb.HOW_AGAIN_SEC + 1
    assert wb._how_to_read(ctx, {}) == wb._HOW_TO_READ
    # A caller nobody named (no token behind it) always gets the whole guide.
    assert wb._how_to_read({}, {}) == wb._how_to_read({}, {}) == wb._HOW_TO_READ
    out = wb._backtest_answer("n", {"n": 0}, {}, how=wb._HOW_SHORT)
    assert out["howToRead"] == wb._HOW_SHORT
    tools = {t.name: t for t in mcp_server.TOOLS}
    for name in ("backtest_crypto15m", "backtest_signal_following", "backtest_script"):
        assert "explain" in tools[name].schema["properties"], name


def test_price_history_says_when_it_gave_less_than_was_asked(monkeypatch):
    """FAILED before: 720 hours of minutes came back as 6 hours with no word."""
    async def candles(ticker, interval_min=60, lookback_min=0):
        return {"candles": []}
    monkeypatch.setattr(terminal, "candles", candles)
    out = asyncio.run(mcp_server.t_price_history(
        {"ticker": "KXA-1", "interval": "1m", "lookback_hours": 720}, {}))
    assert out["lookbackHours"] == 6
    assert "asked for 720 hours" in out["cut"] and "1d up to 2160 hours" in out["cut"]
    out = asyncio.run(mcp_server.t_price_history(
        {"ticker": "KXA-1", "interval": "1m", "lookback_hours": 2}, {}))
    assert "cut" not in out
    out = asyncio.run(mcp_server.t_price_history(
        {"ticker": "KXA-1", "interval": "1d", "lookback_hours": 99999}, {}))
    assert out["cut"].endswith("this is the last 2160.")


def test_switching_on_a_script_nobody_tested_says_so(monkeypatch, tmp_path):
    import backtest_tries
    import db
    import mcp_workbench as wb
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "tries.db")
    db.init_db()
    code = "def decide(ctx):\n    return None\n"
    monkeypatch.setattr(wb, "_script", lambda sid: {"id": sid, "name": "Mine", "code": code,
                                                    "author": wb._author({})})
    monkeypatch.setattr(wb, "_forecast_only", lambda ctx: None)

    async def rpc(method, params=None):
        return {"ok": True}

    async def announce(text):
        return None
    monkeypatch.setattr(wb, "_rpc", rpc)
    monkeypatch.setattr(wb, "_announce", announce)
    monkeypatch.setattr(wb, "audit", lambda *a, **k: None)
    cfg = wb.HOOKS.get_cfg()
    out = asyncio.run(wb.t_set_script_enabled({"id": "mcp-1", "enabled": True}, {}))
    assert out["untested"] is True and "No test of this exact version" in out["note"]
    # Switching OFF needs no such word.
    off = asyncio.run(wb.t_set_script_enabled({"id": "mcp-1", "enabled": False}, {}))
    assert "untested" not in off and "No test of" not in off["note"]
    # Once a test that traded is on record, neither does switching on.
    backtest_tries.note("script15m", backtest_tries.version(code, cfg), "you", "work", 0.0, 900.0)
    out = asyncio.run(wb.t_set_script_enabled({"id": "mcp-1", "enabled": True}, {}))
    assert "untested" not in out


def test_an_agent_can_read_the_live_crypto_markets_a_script_reads(monkeypatch):
    """FAILED before: an agent asked to forecast a 15m crypto market had no coin
    price, no strike distance and no volatility to forecast from."""
    import crypto15m
    import mcp_workbench as wb
    import script_backtest
    btc = {**crypto15m._blank_asset({"asset": "BTC", "series": "KXBTC15M"}, None), "ticker": "KXBTC15M-26DEC262100-00", "hasMarket": True,
           "spotUsd": 49210.5, "strikeUsd": 49180.0, "strikeSource": "kalshi", "minsLeft": 6.5,
           "sigma1m": 0.0004, "modelProb": 0.61, "yesBid": 0.58, "yesAsk": 0.6, "rsi": 55.0}
    eth = {**crypto15m._blank_asset({"asset": "ETH", "series": "KXETH15M"}, None), "error": "no open market"}
    seen = []

    async def rpc(method, params=None):
        seen.append(method)
        return {"assets": [btc, eth]}
    monkeypatch.setattr(wb, "_rpc", rpc)
    out = asyncio.run(wb.t_crypto_markets({}, {}))
    assert seen == ["crypto15m"]
    row = out["markets"][0]
    assert row["spotUsd"] == 49210.5 and row["strikeUsd"] == 49180.0 and row["modelProb"] == 0.61
    assert "rsi" not in row and len(out["markets"]) == 2
    # What nobody could produce stays null.
    assert out["markets"][1]["spotUsd"] is None and out["markets"][1]["error"] == "no open market"
    assert "not zero" in out["explain"] and "no proven edge" in out["explain"]
    one = asyncio.run(wb.t_crypto_markets({"asset": "btc"}, {}))
    assert one["market"]["rsi"] == 55.0 and "rsi" in one["fields"]
    assert set(one["liveOnly"]) <= set(script_backtest.LIVE_ONLY) and "quoteSource" in one["liveOnly"]
    with pytest.raises(mcp_server.ToolError):
        asyncio.run(wb.t_crypto_markets({"asset": "PEPE"}, {}))
    # Offered with every permission switch off, and reachable through the one door.
    from config import merge_with_defaults
    import service
    assert "get_crypto_markets" in {t.name for t in mcp_server.visible_tools(merge_with_defaults({}))}
    assert "crypto15m" in service._MCP_RPC_ALLOWED
