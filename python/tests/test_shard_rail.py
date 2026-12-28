"""The shard rail: collateral moved to the exchange an order needs.

Kalshi keeps collateral per matching-engine shard and does not rebalance a
retail account, so cross-market auto-trading stalls the moment an engine
leaves the shard the money sits on. The rail moves the SHORTFALL before a live
buy; AI agents can move funds themselves with `move_funds`. These pin the
money rules: only the shortfall, richest source first, never in Paper, never
retried, a daily cap shared by both and kept across restarts, sells untouched.
"""
from __future__ import annotations

import asyncio

import pytest

import db
import kalshi_api
import kalshi_auth
import shard_rail
import trader
from config import merge_with_defaults


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def live(tmp_path, monkeypatch):
    dbfile = tmp_path / "rail.db"
    monkeypatch.setattr(db, "db_path", lambda: dbfile)
    db.init_db()
    monkeypatch.setattr(kalshi_auth, "_current_env", "production", raising=False)
    cfg = {"shard_auto_move": True, "shard_auto_move_max_usd_day": 1000.0}
    monkeypatch.setattr(shard_rail, "GET_CFG", lambda: cfg)
    monkeypatch.setattr(kalshi_api, "shard_for_ticker", lambda t: 2)
    monkeypatch.setattr(trader, "cached_shard_balances", lambda env=None: None)
    # Another test's balance poll can leave a production entry with no shard
    # breakdown, which the rail now skips on: pin "no cache" here.
    monkeypatch.setattr(trader, "cached_balance", lambda env=None: None)
    monkeypatch.setattr(shard_rail, "_holds", {})
    monkeypatch.setattr(shard_rail, "_unlanded", {})
    monkeypatch.setattr(shard_rail, "_agent_last_move", {})

    async def _refresh(*a, **k):
        return (0, 0)
    monkeypatch.setattr(trader, "refresh_balance", _refresh)

    state = {"shards": {0: 50.0, 2: 0.10}, "reads": 0, "moves": [], "fail": False}

    async def _bal(pin_env=None):
        state["reads"] += 1
        return {"shard_balances": dict(state["shards"])}
    monkeypatch.setattr(kalshi_api, "get_balance", _bal)

    async def _xfer(*, amount_usd, source_shard, destination_shard):
        state["moves"].append((amount_usd, source_shard, destination_shard))
        if state["fail"] == "refused":
            raise kalshi_api.KalshiAPIError(400, {"error": {"message": "insufficient balance"}})
        if state["fail"]:
            raise RuntimeError("timeout")
        state["shards"][source_shard] -= amount_usd
        state["shards"][destination_shard] = state["shards"].get(destination_shard, 0) + amount_usd
        return {"transfer_id": "t"}
    monkeypatch.setattr(kalshi_api, "transfer_between_shards", _xfer)
    return state, cfg


def ensure(count=10, price=40):
    return run(shard_rail.ensure_collateral(ticker="KXBTC-X", count=count, price_cents=price, env="production"))


def test_moves_only_the_shortfall_from_the_richest_shard(live):
    state, _ = live
    note = ensure()                         # 10 x (40c + 2c fee allowance) = $4.20
    assert state["moves"] == [(4.10, 0, 2)]  # $4.20 needed, $0.10 already there
    assert note.startswith("moved $4.10")


def test_spreads_the_move_over_several_shards(live):
    state, _ = live
    state["shards"] = {0: 2.0, 1: 3.0, 2: 0.0}
    ensure()
    assert state["moves"] == [(3.0, 1, 2), (1.2, 0, 2)]


def test_a_shard_that_already_covers_it_costs_no_network(live, monkeypatch):
    state, _ = live
    monkeypatch.setattr(trader, "cached_shard_balances", lambda env=None: {0: 1.0, 2: 99.0})
    monkeypatch.setattr(trader, "cached_balance", lambda env=None: {"at": 0.0})
    assert ensure() is None
    assert state["reads"] == 0 and state["moves"] == []


def _cache(monkeypatch, shards, at):
    monkeypatch.setattr(trader, "cached_shard_balances", lambda env=None: dict(shards))
    monkeypatch.setattr(trader, "cached_balance", lambda env=None: {"at": at})


def _ensure_held(key, count=10, price=40):
    return run(shard_rail.ensure_collateral(ticker="KXBTC-X", count=count, price_cents=price,
                                            env="production", hold_key=key))


def test_an_order_since_the_cached_snapshot_is_not_counted_twice(live, monkeypatch):
    """The rail used to work once: the cached split is ~a minute old and an
    order never lowers it, so the second entry saw money the first had spent,
    moved nothing, and Kalshi refused it while another shard held plenty."""
    state, _ = live
    _cache(monkeypatch, {0: 500.0, 2: 10.0}, at=0.0)     # snapshot older than any order
    state["shards"] = {0: 500.0, 2: 10.0}
    assert _ensure_held("a", count=20) is None           # $8.40 of the cached $10: no network
    assert state["reads"] == 0
    shard_rail.mark_sent("a")
    state["shards"][2] -= 8.40                            # Kalshi now holds it for order a
    note = _ensure_held("b", count=20)                    # cache still says $10
    assert state["reads"] >= 1                            # went to a fresh read instead
    assert state["moves"] == [(6.80, 0, 2)]              # $8.40 needed, $1.60 really left
    assert note.startswith("moved $6.80")


def test_an_order_still_in_flight_is_not_spare_cash_for_the_next(live):
    """Under the lock a fresh read cannot show an order that has not reached
    Kalshi yet; counting its money as free under-funded the next buy."""
    state, _ = live
    state["shards"] = {0: 50.0, 2: 5.0}
    assert _ensure_held("a") is None                      # $4.20 of $5: nothing to move
    note = _ensure_held("b")                              # a not sent: only $0.80 is free
    assert state["moves"] == [(3.40, 0, 2)]
    assert note.startswith("moved $3.40")
    shard_rail.mark_sent("a")
    shard_rail.mark_sent("b")


def test_a_snapshot_taken_after_the_order_already_shows_it(live, monkeypatch):
    state, _ = live
    _cache(monkeypatch, {0: 1.0, 2: 9.0}, at=0.0)
    assert _ensure_held("a") is None
    shard_rail.mark_sent("a")
    _cache(monkeypatch, {0: 1.0, 2: 9.0}, at=10**12)      # refreshed after a was sent
    assert _ensure_held("b") is None and state["reads"] == 0


def test_enough_on_a_fresh_read_moves_nothing(live):
    state, _ = live
    state["shards"] = {0: 5.0, 2: 10.0}
    assert ensure() is None
    assert state["moves"] == []


def test_paper_never_moves_anything(live, monkeypatch):
    state, _ = live
    monkeypatch.setattr(kalshi_auth, "_current_env", "paper", raising=False)
    assert run(shard_rail.ensure_collateral(ticker="KXBTC-X", count=10, price_cents=40, env="paper")) is None
    assert state["moves"] == [] and state["reads"] == 0


def test_switched_off_moves_nothing(live):
    state, cfg = live
    cfg["shard_auto_move"] = False
    assert ensure() is None
    assert state["moves"] == []


def test_unknown_shard_fails_open(live, monkeypatch):
    state, _ = live
    monkeypatch.setattr(kalshi_api, "shard_for_ticker", lambda t: None)

    async def _no_market(t):
        raise RuntimeError("offline")
    monkeypatch.setattr(kalshi_api, "fetch_market", _no_market)
    assert ensure() is None
    assert state["moves"] == []


def test_a_refused_transfer_is_recorded_not_retried_and_never_raises(live):
    state, _ = live
    state["fail"] = "refused"
    note = ensure()
    assert len(state["moves"]) == 1          # once: the endpoint has no idempotency key
    assert "failed" in note
    with db.get_db() as conn:
        rows = conn.execute("SELECT ok, by FROM shard_transfers").fetchall()
    assert [(r["ok"], r["by"]) for r in rows] == [(0, "auto")]
    assert shard_rail.moved_today_usd("production") == 0.0   # Kalshi said no: nothing moved


def test_a_408_is_no_answer_not_a_refusal():
    """Kalshi gave up on a request it had taken in: the money may have moved."""
    assert shard_rail._refused(kalshi_api.KalshiAPIError(400, {"error": {"code": "bad"}}))
    assert shard_rail._refused(kalshi_api.KalshiAPIError(409, {}))
    assert not shard_rail._refused(kalshi_api.KalshiAPIError(408, {}))
    assert not shard_rail._refused(kalshi_api.KalshiAPIError(503, {}))
    assert not shard_rail._refused(RuntimeError("timeout"))


def test_a_transfer_with_no_answer_counts_against_the_cap(live):
    """A timeout may have moved the money. Booked as plain failed it fell
    outside the daily cap, and the next buy moved the same shortfall again."""
    state, cfg = live
    state["fail"] = True                     # RuntimeError("timeout"): no answer
    note = ensure()
    assert len(state["moves"]) == 1          # still never retried
    assert "may or may not" in note
    with db.get_db() as conn:
        row = conn.execute("SELECT ok, note FROM shard_transfers").fetchone()
    assert row["ok"] == 0 and row["note"].startswith(shard_rail.UNKNOWN_NOTE)
    assert shard_rail.moved_today_usd("production") == 4.10
    cfg["shard_auto_move_max_usd_day"] = 4.10
    state["fail"] = False
    assert "cap" in ensure()                 # the unknown move used the whole cap
    assert len(state["moves"]) == 1


def test_the_daily_cap_binds_and_survives_a_restart(live):
    state, cfg = live
    cfg["shard_auto_move_max_usd_day"] = 5.0
    shard_rail.record("production", 0, 2, 4.0, "auto", True)   # earlier today (a previous run)
    note = ensure()
    assert state["moves"] == [(1.0, 0, 2)]                     # only the $1 left
    assert "daily cap" in note
    state["moves"].clear()
    state["shards"][2] = 0.0
    note = ensure()
    assert state["moves"] == []
    assert "used up" in note


def test_the_users_own_moves_do_not_count_against_the_cap(live):
    state, cfg = live
    cfg["shard_auto_move_max_usd_day"] = 5.0
    shard_rail.record("production", 0, 2, 500.0, "you", True)
    ensure()
    assert state["moves"] == [(4.10, 0, 2)]


def test_place_limit_order_runs_the_rail_on_buys_only(live, monkeypatch):
    calls = []

    async def _rail(**kw):
        calls.append(kw)
        return "moved $1.00 to the crypto exchange for this order"
    monkeypatch.setattr(shard_rail, "ensure_collateral", _rail)

    async def _signed(method, path, **kw):
        return {"order": {"order_id": "o1"}}
    monkeypatch.setattr(kalshi_api, "_signed_request", _signed)

    res = run(kalshi_api.place_limit_order(ticker="KXBTC-X", side="yes", action="buy", count=3, price_cents=40))
    assert len(calls) == 1 and calls[0]["count"] == 3
    assert res["krypt_shard_note"].startswith("moved")
    run(kalshi_api.place_limit_order(ticker="KXBTC-X", side="yes", action="sell", count=3, price_cents=40))
    assert len(calls) == 1                   # an exit never waits on a transfer
    assert shard_rail._holds == {}            # the stub booked nothing; a real hold is released below


def test_a_switch_to_paper_during_the_rail_is_a_plain_refusal(live, monkeypatch):
    """The rail can take seconds. A Paper switch in that gap used to come back
    as env_changed ("may have been delivered") and book an unconfirmed LIVE
    order that was never signed."""
    async def _rail(**kw):
        monkeypatch.setattr(kalshi_auth, "_current_env", "paper", raising=False)
        shard_rail._hold(kw["hold_key"], "production", 2, 1.0)
        return None
    monkeypatch.setattr(shard_rail, "ensure_collateral", _rail)
    signed = []

    async def _signed(method, path, **kw):
        signed.append(path)
        return {"order": {"order_id": "o1"}}
    monkeypatch.setattr(kalshi_api, "_signed_request", _signed)

    with pytest.raises(kalshi_api.KalshiAPIError) as e:
        run(kalshi_api.place_limit_order(ticker="KXBTC-X", side="yes", action="buy", count=3, price_cents=40))
    assert kalshi_api.is_scope_changed(e.value)
    assert signed == []
    # The hold is released either way, so it never blocks a later buy.
    assert all(h["sent"] is not None for h in shard_rail._holds.values())


# ── move_funds (an AI agent's explicit move) ─────────────────────────────────

def test_agent_move_records_under_the_agent_and_shares_the_cap(live):
    state, cfg = live
    res = run(shard_rail.move(amount_usd=10, to_shard=2, from_shard=None, by="agent:alpha"))
    assert res["movedUsd"] == 10.0 and res["to"] == "crypto"
    assert state["moves"] == [(10.0, 0, 2)]
    assert shard_rail.moved_today_usd("production") == 10.0
    cfg["shard_auto_move_max_usd_day"] = 10.0
    shard_rail._agent_last_move.clear()      # past the per-agent interval
    with pytest.raises(ValueError, match="cap"):
        run(shard_rail.move(amount_usd=1, to_shard=2, from_shard=0, by="agent:alpha"))


def test_agents_get_only_their_share_of_the_cap(live):
    """A looping agent shuffling money between shards could use the whole
    shared cap, and every automatic move was refused for the rest of the day."""
    state, cfg = live
    state["shards"] = {0: 900.0, 2: 0.0}
    cfg["shard_auto_move_max_usd_day"] = 100.0
    res = run(shard_rail.move(amount_usd=80, to_shard=2, from_shard=0, by="agent:alpha"))
    assert res["movedUsd"] == 50.0           # half the cap is the agents' share
    shard_rail._agent_last_move.clear()
    with pytest.raises(ValueError, match="share"):
        run(shard_rail.move(amount_usd=1, to_shard=2, from_shard=0, by="agent:beta"))
    # The app's own rail still has the other half.
    state["shards"][2] = 0.0
    assert ensure(count=100, price=40).startswith("moved $42.00")


def test_an_agent_waits_between_moves(live):
    run(shard_rail.move(amount_usd=1, to_shard=2, from_shard=0, by="agent:alpha"))
    with pytest.raises(ValueError, match="one every"):
        run(shard_rail.move(amount_usd=1, to_shard=2, from_shard=0, by="agent:alpha"))
    # Another agent has its own clock; the user's own moves are not limited.
    run(shard_rail.move(amount_usd=1, to_shard=2, from_shard=0, by="agent:beta"))
    run(shard_rail.move(amount_usd=1, to_shard=2, from_shard=0, by="you"))
    run(shard_rail.move(amount_usd=1, to_shard=2, from_shard=0, by="you"))


def test_money_still_in_transit_is_not_moved_again(live, monkeypatch):
    """When the landing wait gave up, the next buy's fresh read could not see
    the money either and moved the same shortfall a second time."""
    state, _ = live
    monkeypatch.setattr(shard_rail, "LAND_TIMEOUT_S", 0.05)
    monkeypatch.setattr(shard_rail, "LAND_POLL_S", 0.01)
    real = dict(state["shards"])
    in_transit = {"on": True}

    async def _bal(pin_env=None):
        state["reads"] += 1
        sh = dict(state["shards"])
        if in_transit["on"]:
            sh[2] = real[2]                   # the move has not shown yet
        return {"shard_balances": sh}
    monkeypatch.setattr(kalshi_api, "get_balance", _bal)
    ensure()                                  # moves $4.10; never shows within the wait
    assert state["moves"] == [(4.10, 0, 2)]
    ensure()                                  # same need, same stale read
    assert state["moves"] == [(4.10, 0, 2)]   # credited as on its way, not moved again
    in_transit["on"] = False                  # it lands
    ensure(count=20)                          # $8.40 now: $4.20 on the shard -> move $4.20
    assert state["moves"][-1] == (4.20, 0, 2)
    assert shard_rail._unlanded == {}


def test_a_hung_balance_read_does_not_hold_the_rail(live, monkeypatch):
    """get_balance alone can take ~80s (timeouts, retries, backoff), all
    under the app-wide rail lock."""
    state, _ = live
    monkeypatch.setattr(shard_rail, "BALANCE_READ_TIMEOUT_S", 0.05)

    async def _hang(pin_env=None):
        await asyncio.sleep(30)
    monkeypatch.setattr(kalshi_api, "get_balance", _hang)
    import time
    t0 = time.monotonic()
    assert ensure() is None                   # unknown: fails open
    assert time.monotonic() - t0 < 2
    assert state["moves"] == []


def test_a_key_with_no_shard_breakdown_skips_the_rail(live, monkeypatch):
    state, _ = live
    monkeypatch.setattr(trader, "cached_balance", lambda env=None: {"at": 0.0, "shards": {}})
    assert ensure() is None
    assert state["reads"] == 0 and state["moves"] == []


def test_agent_move_refusals(live, monkeypatch):
    with pytest.raises(ValueError, match="same exchange"):
        run(shard_rail.move(amount_usd=1, to_shard=2, from_shard=2, by="agent:a"))
    with pytest.raises(ValueError, match="holds"):
        run(shard_rail.move(amount_usd=999, to_shard=2, from_shard=0, by="agent:a"))
    with pytest.raises(ValueError, match="at least"):
        run(shard_rail.move(amount_usd=0, to_shard=2, from_shard=None, by="agent:a"))
    monkeypatch.setattr(kalshi_auth, "_current_env", "paper", raising=False)
    with pytest.raises(ValueError, match="Paper"):
        run(shard_rail.move(amount_usd=1, to_shard=2, from_shard=None, by="agent:a"))


def test_exchanges_by_name_or_number():
    assert shard_rail.parse_shard("crypto") == 2
    assert shard_rail.parse_shard("General") == 0
    assert shard_rail.parse_shard(3) == 3
    assert shard_rail.parse_shard("1") == 1
    for bad in ("moon", True, -1, 500):
        with pytest.raises(ValueError):
            shard_rail.parse_shard(bad)


def test_move_funds_summary_shows_only_whitelisted_fields():
    import mcp_server
    s = mcp_server.summarize_call("move_funds", {"amount_usd": 5, "to_exchange": "crypto; token=abc"},
                                  {"movedUsd": 5.0, "to": "crypto"}, "live")
    assert s["summary"] == "move funds $5.00 to crypto"
    s = mcp_server.summarize_call("move_funds", {}, {"movedUsd": 5.0, "to": "<script>"}, "live")
    assert "<script>" not in s["summary"]


# ── config ────────────────────────────────────────────────────────────────────

def test_on_by_default_and_only_an_explicit_false_turns_it_off():
    assert merge_with_defaults({})["shard_auto_move"] is True
    assert merge_with_defaults({"shardAutoMove": "nope"})["shard_auto_move"] is True
    assert merge_with_defaults({"shardAutoMove": False})["shard_auto_move"] is False
    assert merge_with_defaults({"shardAutoMoveMaxUsdDay": -5})["shard_auto_move_max_usd_day"] == 1.0


def test_no_agent_can_change_the_rail_or_its_cap():
    import mcp_workbench
    assert mcp_workbench.classify("shard_auto_move") == "protected"
    assert mcp_workbench.classify("shard_auto_move_max_usd_day") == "protected"


# ── through the agent's own door ─────────────────────────────────────────────

def _agent_call(monkeypatch, cfg_over: dict, args: dict):
    import json
    import mcp_server
    monkeypatch.setattr(mcp_server, "HOOKS", mcp_server.Hooks())
    monkeypatch.setattr(mcp_server, "_THROTTLE", mcp_server._Throttle())

    async def _emit(*a, **k):
        return None
    base = {"mcp_enabled": True, "accountMode": "live", **cfg_over}
    mcp_server.configure(get_cfg=lambda: merge_with_defaults(dict(base)),
                         is_authed=lambda: True, emit=_emit)
    res = run(mcp_server.call_tool("move_funds", dict(args), {"client": "pytest"}))
    text = res["content"][0]["text"]
    try:
        return res.get("isError", False), json.loads(text)
    except ValueError:
        return res.get("isError", False), text


def test_a_paper_agent_cannot_move_funds(live, monkeypatch):
    state, _ = live
    err, body = _agent_call(monkeypatch, {"mcpTradeMode": "paper"}, {"amount_usd": 5, "to_exchange": "crypto"})
    assert err and "live trading" in str(body)
    assert state["moves"] == []


def test_a_live_agent_moves_funds_and_it_is_audited_as_that_agent(live, monkeypatch):
    state, _ = live
    err, body = _agent_call(monkeypatch, {"mcpTradeMode": "live"}, {"amount_usd": 5, "to_exchange": "crypto"})
    assert not err, body
    assert body["movedUsd"] == 5.0 and body["to"] == "crypto"
    assert state["moves"] == [(5.0, 0, 2)]
    with db.get_db() as conn:
        by = conn.execute("SELECT by FROM shard_transfers WHERE ok=1").fetchone()["by"]
    assert by.startswith("agent:")


def test_15m_sizes_from_the_whole_account_when_the_rail_can_move_it(live, monkeypatch):
    import crypto15m_trader

    async def _bal(cfg, force=False):
        return (200_000, 0)                     # $2,000 across the account
    monkeypatch.setattr(trader, "refresh_balance", _bal)
    monkeypatch.setattr(crypto15m_trader, "_crypto_shard_cash_usd", lambda: 50.0)
    on = {"shard_auto_move": True}
    off = {"shard_auto_move": False}
    assert run(crypto15m_trader._bankroll_usd(on, authed=True)) == 2000.0
    assert run(crypto15m_trader._bankroll_usd(off, authed=True)) == 50.0


def test_the_order_waits_until_the_moved_money_lands(live, monkeypatch):
    """Kalshi accepts a transfer before the destination can spend it: on the
    real account an order sent right behind a 3c move was refused for
    insufficient balance, the 3c showing on crypto a moment later."""
    state, _ = live
    monkeypatch.setattr(shard_rail, "LAND_POLL_S", 0.01)
    lag = {"reads_after_move": 0}
    real_bal = kalshi_api.get_balance

    async def _lagging(pin_env=None):
        res = await real_bal(pin_env)
        if state["moves"]:
            lag["reads_after_move"] += 1
            if lag["reads_after_move"] < 3:          # not landed yet, twice
                res["shard_balances"][2] = 0.10
        return res
    monkeypatch.setattr(kalshi_api, "get_balance", _lagging)
    ensure()
    assert state["moves"] == [(4.10, 0, 2)]           # moved ONCE, however long it took to land
    assert lag["reads_after_move"] >= 3               # and waited until it showed


def test_landing_gives_up_after_the_timeout(live, monkeypatch):
    state, _ = live
    monkeypatch.setattr(shard_rail, "LAND_POLL_S", 0.01)
    monkeypatch.setattr(shard_rail, "LAND_TIMEOUT_S", 0.05)
    real_bal = kalshi_api.get_balance

    async def _never(pin_env=None):
        res = await real_bal(pin_env)
        if state["moves"]:
            res["shard_balances"][2] = 0.10
        return res
    monkeypatch.setattr(kalshi_api, "get_balance", _never)
    note = ensure()
    assert state["moves"] == [(4.10, 0, 2)]
    assert note.startswith("moved")


# ── cancels are routed to the order's shard ──────────────────────────────────

def test_a_cancel_names_its_market_so_kalshi_routes_it_to_the_right_shard(monkeypatch):
    """The real-key test cancelled a resting order on the crypto shard by id
    alone and got 404 "not found": the v2 cancel defaults to shard 0."""
    monkeypatch.setattr(kalshi_auth, "_current_env", "production", raising=False)
    sent = {}

    async def _signed(method, path, **kw):
        sent.update(method=method, path=path, params=kw.get("params"))
        return {}
    monkeypatch.setattr(kalshi_api, "_signed_request", _signed)
    run(kalshi_api.cancel_order("o1", ticker="kxbtcprice-130000-27mar18"))
    assert sent["method"] == "DELETE" and sent["path"].endswith("/o1")
    assert sent["params"] == {"exchange_index": -1, "market_ticker": "KXBTCPRICE-130000-27MAR18"}
    run(kalshi_api.cancel_order("o2"))
    assert sent["params"] is None


def test_the_terminal_cancel_looks_up_the_orders_market(monkeypatch):
    import terminal
    monkeypatch.setattr(kalshi_auth, "_current_env", "production", raising=False)
    got = {}

    async def _resting(authed, ticker=""):
        return {"orders": [{"orderId": "o9", "ticker": "KXBTCPRICE-X"}]}

    async def _cancel(oid, *, ticker=None, pin_env=None):
        got.update(oid=oid, ticker=ticker)
        return {}
    monkeypatch.setattr(terminal, "resting_orders", _resting)
    monkeypatch.setattr(kalshi_api, "cancel_order", _cancel)
    run(terminal.cancel("o9", authed=True))
    assert got == {"oid": "o9", "ticker": "KXBTCPRICE-X"}


def test_a_factory_reset_keeps_the_transfer_audit_and_the_cap(live, monkeypatch):
    """Wiping shard_transfers reset the daily cap mid-day, and erased the only
    record of real money moved between the user's exchanges."""
    state, _ = live
    monkeypatch.setattr(db, "backup_research", lambda: None)
    ensure()
    assert shard_rail.moved_today_usd("production") == 4.10
    db.factory_reset()
    assert shard_rail.moved_today_usd("production") == 4.10


def test_a_terminal_cancel_the_walk_missed_asks_for_the_one_order(monkeypatch):
    """The walk fails or misses (past its 1000-order cap): the cancel used to
    go by id alone, to shard 0, and 404 an order resting on crypto."""
    import terminal
    monkeypatch.setattr(kalshi_auth, "_current_env", "production", raising=False)
    got = {}

    async def _resting(authed, ticker=""):
        raise RuntimeError("network blip")

    async def _get_order(oid, pin_env=None):
        return {"order": {"order_id": oid, "ticker": "kxbtcprice-x"}}

    async def _cancel(oid, *, ticker=None, pin_env=None):
        got.update(oid=oid, ticker=ticker)
        return {}
    monkeypatch.setattr(terminal, "resting_orders", _resting)
    monkeypatch.setattr(kalshi_api, "get_order", _get_order)
    monkeypatch.setattr(kalshi_api, "cancel_order", _cancel)
    assert run(terminal.cancel("o9", authed=True))["ok"] is True
    assert got == {"oid": "o9", "ticker": "KXBTCPRICE-X"}


def test_a_known_ticker_skips_the_lookup(monkeypatch):
    import terminal
    monkeypatch.setattr(kalshi_auth, "_current_env", "production", raising=False)
    got = {}

    async def _no_walk(authed, ticker=""):
        raise AssertionError("walked the resting list with the ticker in hand")

    async def _cancel(oid, *, ticker=None, pin_env=None):
        got.update(ticker=ticker)
        return {}
    monkeypatch.setattr(terminal, "resting_orders", _no_walk)
    monkeypatch.setattr(kalshi_api, "cancel_order", _cancel)
    run(terminal.cancel("o9", authed=True, ticker="KXBTCPRICE-X"))
    assert got == {"ticker": "KXBTCPRICE-X"}


def test_an_unroutable_cancel_still_goes_and_a_404_says_why(monkeypatch):
    """Unknown market: sent by id anyway (shard 0 holds most markets), and a
    404 is explained rather than read as "Kalshi refused"."""
    import terminal
    monkeypatch.setattr(kalshi_auth, "_current_env", "production", raising=False)
    sent = []

    async def _resting(authed, ticker=""):
        return {"orders": []}

    async def _get_order(oid, pin_env=None):
        raise kalshi_api.KalshiAPIError(404, {})

    async def _cancel(oid, *, ticker=None, pin_env=None):
        sent.append(ticker)
        raise kalshi_api.KalshiAPIError(404, {"error": {"message": "not found"}})
    monkeypatch.setattr(terminal, "resting_orders", _resting)
    monkeypatch.setattr(kalshi_api, "get_order", _get_order)
    monkeypatch.setattr(kalshi_api, "cancel_order", _cancel)
    out = run(terminal.cancel("o9", authed=True))
    assert sent == [None] and out["ok"] is False
    assert "may still be resting" in out["message"]


def test_an_agents_cancel_all_routes_each_order_to_its_shard(tmp_path, monkeypatch):
    """cancel_all_orders has each order's market in hand; it called the
    cancel with the id alone, which re-walked the whole list per order."""
    import mcp_server
    import terminal
    dbfile = tmp_path / "ca.db"
    monkeypatch.setattr(db, "db_path", lambda: dbfile)
    db.init_db()
    calls = []

    async def _cancel(oid, ticker=None):
        calls.append((oid, ticker))
        return {"ok": True, "message": "Cancelled."}

    async def _resting(authed, ticker=""):
        return {"orders": [{"orderId": "o1", "ticker": "KXBTC-A"}, {"orderId": "users", "ticker": "KX-B"}]}

    async def _noop(oid):
        return None
    monkeypatch.setattr(mcp_server.HOOKS, "cancel", _cancel)
    monkeypatch.setattr(mcp_server.HOOKS, "get_cfg", lambda: merge_with_defaults({}))
    monkeypatch.setattr(mcp_server.HOOKS, "is_authed", lambda: True)
    monkeypatch.setattr(mcp_server, "_require_agent", lambda ctx, cfg: {"id": "default"})
    monkeypatch.setattr(mcp_server, "_agent_mode", lambda cfg, agent: "live")
    monkeypatch.setattr(mcp_server, "_live_agent_order_ids", lambda aid=None: {"o1"})
    monkeypatch.setattr(mcp_server, "_note_cancelled", _noop)
    monkeypatch.setattr(terminal, "resting_orders", _resting)
    run(mcp_server.t_cancel_all({}, {}))
    assert calls == [("o1", "KXBTC-A")]       # its own order only, with its market


def test_the_service_cancel_hook_passes_the_ticker_on(monkeypatch):
    import service
    import terminal
    got = {}

    async def _cancel(oid, *, authed, ticker=None):
        got.update(oid=oid, ticker=ticker)
        return {"ok": True, "orderId": oid}
    monkeypatch.setattr(terminal, "cancel", _cancel)
    run(service._mcp_cancel("o1", ticker="KXBTC-A"))
    assert got == {"oid": "o1", "ticker": "KXBTC-A"}
