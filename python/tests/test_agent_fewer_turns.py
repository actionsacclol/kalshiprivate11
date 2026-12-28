"""Agent tools that cut model turns: price history, the other venue, batch
forecasts, one-call exits and cancel-all.

A tool call costs an agent a model turn (seconds); the read behind it costs a
fraction of one. These tools exist to save CALLS — so what is pinned here is
that none of them saves a rail along with the call: a batch forecast is
checked item by item exactly like record_forecast, an exit goes through
place_order's vet, cancel-all touches only the caller's own orders, the price
history keeps a no-trade period as a gap, and an unsure cross-venue match is
never priced.
"""
from __future__ import annotations

import asyncio
import json

import pytest

import db
import mcp_server
import paper_book
import terminal
from config import merge_with_defaults

# The real read, kept before the fixture stubs it: the batch tests below need
# what it does with a 404 and with a failed read.
REAL_MARKET_ROW = mcp_server._market_row

TICKER = "KXTEST-26OCT-T1"
SIBLING = "KXTEST-26OCT-T2"
MARKET = {
    "ticker": TICKER, "title": "Will the test pass?", "status": "active",
    "eventTicker": "KXTEST-26OCT",
    "yesBid": 50.0, "yesAsk": 54.0, "noBid": 46.0, "noAsk": 50.0,
    "midCents": 52.0, "spreadCents": 4.0, "closeTime": None,
}
# YES bids 50 x30, 48 x100. NO bids 46 x20, 44 x100 -> YES offers 54 x20, 56 x100.
BOOK = {
    "ticker": TICKER,
    "yes": [{"priceCents": 50.0, "contracts": 30}, {"priceCents": 48.0, "contracts": 100}],
    "no": [{"priceCents": 46.0, "contracts": 20}, {"priceCents": 44.0, "contracts": 100}],
    "yesBid": 50.0, "yesAsk": 54.0, "stale": False, "source": "kalshi-ws",
}
RATIONALE = "Base rates and the rules text both point this way."


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def state(monkeypatch):
    db.init_db()
    with db.get_db() as conn:
        for t in ("ai_forecasts", "paper_fills", "paper_state", "mcp_orders"):
            conn.execute(f"DELETE FROM {t}")
    mcp_server._hits.clear()
    st = {"cfg": {"account_mode": "live", "mcp_enabled": True, "mcp_trade_mode": "paper"},
          "authed": False, "book": dict(BOOK)}
    mcp_server.configure(
        get_cfg=lambda: merge_with_defaults(dict(st["cfg"])),
        is_authed=lambda: st["authed"], submit=None, cancel=None, rpc=None,
        emit=None, notify_phone=None, version="test")

    async def _row(ticker):
        return dict(MARKET, ticker=ticker) if ticker in (TICKER, SIBLING) else None

    async def _book(ticker):
        return st["book"]

    async def _no_marks(tickers):
        return {}

    monkeypatch.setattr(mcp_server, "_market_row", _row)
    monkeypatch.setattr(terminal, "book", _book)
    import kalshi_api
    monkeypatch.setattr(kalshi_api, "fetch_markets_by_tickers", _no_marks)
    yield st
    mcp_server.configure(rpc=None, submit=None, cancel=None)


def _call(name, args=None, ctx=None):
    res = run(mcp_server.call_tool(name, args or {}, ctx or {"client": "pytest"}))
    text = res["content"][0]["text"]
    try:
        body = json.loads(text)
    except ValueError:
        body = text
    return res["isError"], body


def _forecast(fv=70, ticker=TICKER):
    err, body = _call("record_forecast", {"ticker": ticker, "fair_value_cents": fv,
                                          "rationale": RATIONALE})
    assert not err, body
    return body["forecastId"]


def _rows(table):
    with db.get_db() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]


def test_the_new_tools_are_offered_and_trade_ones_hide_when_trading_is_off(state):
    res = run(mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, {}))
    names = {t["name"] for t in res["result"]["tools"]}
    assert {"get_price_history", "get_cross_venue", "record_forecasts",
            "close_position", "cancel_all_orders"} <= names
    state["cfg"]["mcp_trade_mode"] = "off"
    res = run(mcp_server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, {}))
    names = {t["name"] for t in res["result"]["tools"]}
    assert "close_position" not in names and "place_order" not in names
    # Reading and forecasting stay available with trading off.
    assert {"get_price_history", "get_cross_venue", "record_forecasts"} <= names
    # So does withdrawing its own resting orders, in a Live account: after
    # Stop all a real limit order still rests on Kalshi and can fill.
    assert {"list_orders", "cancel_order", "cancel_all_orders"} <= names
    # In Paper nothing of an agent's rests, so there is nothing to offer.
    state["cfg"]["account_mode"] = "paper"
    res = run(mcp_server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, {}))
    names = {t["name"] for t in res["result"]["tools"]}
    assert not {"list_orders", "cancel_order", "cancel_all_orders"} & names


def test_instructions_say_kalshis_connector_is_the_real_account():
    text = mcp_server.INSTRUCTIONS
    assert "REAL Kalshi account" in text and "cannot place orders" in text


# ── Price history ───────────────────────────────────────────────────────────

def test_price_history_keeps_a_no_trade_period_as_a_gap(monkeypatch):
    seen = {}

    async def _candles(ticker, interval_min=1, lookback_min=240):
        seen.update(ticker=ticker, interval=interval_min, lookback=lookback_min)
        return {"candles": [
            {"ts": 1_790_000_000, "close": 40.0, "high": 41.0, "low": 39.0,
             "yesBidClose": 39.0, "yesAskClose": 41.0, "volume": 10},
            {"ts": 1_790_003_600, "close": None, "high": None, "low": None,
             "yesBidClose": None, "yesAskClose": None, "volume": 0},
            {"ts": 1_790_007_200, "close": 46.0, "high": 47.0, "low": 44.0,
             "yesBidClose": 45.0, "yesAskClose": 47.0, "volume": 5},
        ], "note": "1 of 3 periods had no trades"}
    monkeypatch.setattr(terminal, "candles", _candles)
    err, body = _call("get_price_history", {"ticker": TICKER.lower(), "interval": "1h",
                                            "lookback_hours": 99999})
    assert not err, body
    # 1h candles, lookback clamped to the 14-day maximum.
    assert seen == {"ticker": TICKER, "interval": 60, "lookback": 14 * 24 * 60}
    assert body["candles"][1]["close"] is None        # a gap, not 40 carried forward
    assert body["summary"]["changeCents"] == 6.0
    assert body["summary"]["periodsWithTrades"] == 2
    assert body["summary"]["high"] == 47.0 and body["summary"]["low"] == 39.0


def test_price_history_with_no_trades_has_no_change_not_zero(monkeypatch):
    async def _candles(ticker, interval_min=1, lookback_min=240):
        return {"candles": [{"ts": 1_790_000_000, "close": None, "high": None,
                             "low": None, "volume": None}], "note": None}
    monkeypatch.setattr(terminal, "candles", _candles)
    err, body = _call("get_price_history", {"ticker": TICKER})
    assert not err
    assert body["summary"]["changeCents"] is None and body["summary"]["volume"] is None


def test_price_history_refuses_an_unknown_interval():
    err, body = _call("get_price_history", {"ticker": TICKER, "interval": "5m"})
    assert err and "1m, 1h or 1d" in body


# ── Cross venue ─────────────────────────────────────────────────────────────

def test_cross_venue_prices_only_a_confident_match():
    asked = []

    async def _rpc(method, params):
        asked.append((method, params))
        return {"available": True, "scanned": 900, "polymarketAgeSec": 12.0,
                "venueNote": "different venues", "note": None, "matches": [
                    {"confident": True, "confidence": 0.9, "reasons": ["same names"],
                     "market": {"question": "Will the test pass?", "yesBid": 49.0,
                                "yesAsk": 51.0, "midCents": 50.0,
                                "url": "https://polymarket.com/market/x"},
                     "comparison": {"kalshiMid": 52.0, "polyMid": 50.0,
                                    "differenceCents": 2.0}},
                    {"confident": False, "confidence": 0.4, "reasons": ["shared words only"],
                     "market": {"question": "Will a different test pass?", "yesBid": 20.0,
                                "yesAsk": 22.0, "midCents": 21.0, "lastPrice": 21.0},
                     # Even if the matcher ever sent one, an unsure pair gets none.
                     "comparison": {"differenceCents": 31.0}},
                ]}
    mcp_server.configure(rpc=_rpc)
    err, body = _call("get_cross_venue", {"ticker": TICKER})
    assert not err, body
    assert asked == [("crossVenue", {"ticker": TICKER})]
    sure, unsure = body["matches"]
    assert sure["comparison"]["differenceCents"] == 2.0
    assert unsure["comparison"] is None
    # Unpriced means no Polymarket price at all, not just no comparison: a
    # model handed 20c against Kalshi's 52c works the "spread" out itself.
    for k in ("yesBid", "yesAsk", "midCents", "lastPrice"):
        assert k not in unsure["polymarket"]
    assert unsure["polymarket"]["question"] == "Will a different test pass?"
    assert sure["polymarket"]["yesBid"] == 49.0
    assert "url" not in sure["polymarket"]
    assert "never as free money" in body["explain"]


def test_cross_venue_is_on_the_agent_rpc_allowlist_and_nothing_else_new():
    import service
    assert "crossVenue" in service._MCP_RPC_ALLOWED
    assert "pause" not in service._MCP_RPC_ALLOWED


def test_cross_venue_unavailable_is_said_not_faked():
    async def _rpc(method, params):
        return {"available": False, "note": "Polymarket timed out", "matches": []}
    mcp_server.configure(rpc=_rpc)
    err, body = _call("get_cross_venue", {"ticker": TICKER})
    assert not err and body["available"] is False and "timed out" in body["note"]


# ── Batch forecasts ─────────────────────────────────────────────────────────

def test_batch_forecasts_check_each_item_like_a_single_call():
    err, body = _call("record_forecasts", {"model": "test-model", "forecasts": [
        {"ticker": TICKER, "fair_value_cents": 70, "rationale": RATIONALE},
        {"ticker": SIBLING, "fair_value_cents": 40, "rationale": RATIONALE},
        {"ticker": "KXNOPE-1", "fair_value_cents": 40, "rationale": RATIONALE},
        {"ticker": TICKER, "fair_value_cents": 71, "rationale": RATIONALE},
        {"ticker": SIBLING, "fair_value_cents": 100, "rationale": RATIONALE},
        {"ticker": SIBLING, "fair_value_cents": 40, "rationale": "short"},
    ]})
    assert not err, body
    assert body["recorded"] == 2 and body["refused"] == 4
    errors = [r["error"] for r in body["results"] if not r["ok"]]
    assert any("no market called KXNOPE-1" in e for e in errors)
    assert any("appears twice" in e for e in errors)
    assert any("certainty" in e for e in errors)
    assert any("rationale" in e for e in errors)
    # Two ledger rows, each scored on its own, with the model recorded.
    rows = _rows("ai_forecasts")
    assert [r["ticker"] for r in rows] == [TICKER, SIBLING]
    assert all(r["model"] == "test-model" for r in rows)
    # Same event: the sum is reported as a check, stated as a condition.
    assert body["sumOfFairValuesByEvent"] == {"KXTEST-26OCT": 110.0}
    assert "mutually exclusive" in body["eventNote"]


def test_a_batch_forecast_backs_a_buy_like_a_single_one():
    err, body = _call("record_forecasts", {"forecasts": [
        {"ticker": TICKER, "fair_value_cents": 70, "rationale": RATIONALE}]})
    fid = body["results"][0]["forecastId"]
    err, res = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                     "count": 5, "price_cents": 54, "forecast_id": fid})
    assert not err, res
    assert res["filled"] == 5


def test_batch_size_is_capped_and_an_empty_batch_refused():
    many = [{"ticker": TICKER, "fair_value_cents": 50, "rationale": RATIONALE}] * (
        mcp_server.BATCH_FORECAST_MAX + 1)
    err, body = _call("record_forecasts", {"forecasts": many})
    assert err and "At most" in body
    err, body = _call("record_forecasts", {"forecasts": []})
    assert err
    assert _rows("ai_forecasts") == []


# ── close_position ──────────────────────────────────────────────────────────

def _paper_buy(count=20, fv=70):
    fid = _forecast(fv)
    err, res = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                     "count": count, "price_cents": 54, "forecast_id": fid})
    assert not err, res
    return res


def test_close_position_sells_what_the_agent_holds_at_the_best_bid():
    _paper_buy(20)
    assert paper_book.held(TICKER, "yes", "default") == 20
    err, res = _call("close_position", {"ticker": TICKER, "side": "yes"})
    assert not err, res
    assert res["closing"] == {"ticker": TICKER, "side": "yes", "count": 20,
                              "held": 20, "limitCents": 50.0}
    assert res["filled"] == 20 and res["avgFillCents"] == 50.0
    assert paper_book.held(TICKER, "yes", "default") == 0
    # It went through place_order: audited like any other sell.
    assert _rows("mcp_orders")[-1]["action"] == "sell"


def test_close_position_never_sells_what_the_agent_did_not_open():
    err, body = _call("close_position", {"ticker": TICKER, "side": "yes"})
    assert err and "only its own" in body
    _paper_buy(5)
    err, body = _call("close_position", {"ticker": TICKER, "side": "yes", "count": 6})
    assert err and "cannot close 6" in body
    # Holding YES is not holding NO.
    err, body = _call("close_position", {"ticker": TICKER, "side": "no"})
    assert err


def test_close_position_with_no_bid_invents_no_price(state):
    _paper_buy(5)
    state["book"] = dict(BOOK, yes=[], yesBid=None)
    err, body = _call("close_position", {"ticker": TICKER, "side": "yes"})
    assert err and "Nobody is bidding" in body
    assert paper_book.held(TICKER, "yes", "default") == 5


def test_close_position_is_refused_with_trading_off(state):
    _paper_buy(5)
    state["cfg"]["mcp_trade_mode"] = "off"
    err, body = _call("close_position", {"ticker": TICKER, "side": "yes"})
    assert err


# ── cancel_all_orders ───────────────────────────────────────────────────────

@pytest.fixture
def live(state, monkeypatch):
    state["cfg"]["mcp_trade_mode"] = "live"
    state["authed"] = True
    sent, cancelled = [], []

    async def _submit(req, scope=None):
        sent.append(req)
        return {"ok": True, "orderId": f"ord-{len(sent)}", "message": "Placed.",
                "filledContracts": 0, "avgFillCents": None, "status": "resting"}

    async def _cancel(oid):
        cancelled.append(oid)
        return {"ok": True, "message": "Cancelled."}

    async def _pf(authed):
        return {"positions": []}

    async def _resting(authed):
        return {"orders": [{"orderId": "ord-1"}, {"orderId": "users-own"}]}

    async def _no_fills(order_id, side, pin_env=None):
        return None, None

    mcp_server.configure(submit=_submit, cancel=_cancel)
    monkeypatch.setattr(terminal, "portfolio", _pf)
    monkeypatch.setattr(terminal, "resting_orders", _resting)
    monkeypatch.setattr(terminal, "manual_history", lambda limit=300: {"trades": []})
    monkeypatch.setattr(terminal, "_reconcile_fills", _no_fills)
    return {"sent": sent, "cancelled": cancelled}


def test_cancel_all_withdraws_waiting_approvals_and_frees_the_cap(live):
    fid = _forecast(80)
    err, q = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                   "count": 3, "price_cents": 54, "forecast_id": fid})
    assert not err and q["pending"]
    assert mcp_server.spent_today("live") > 0
    err, res = _call("cancel_all_orders")
    assert not err, res
    assert res["withdrawnApprovals"] == [q["approvalId"]]
    assert mcp_server.spent_today("live") == 0
    # The user approving it afterwards sends nothing.
    assert not run(mcp_server.decide(q["approvalId"], True))["ok"]
    assert live["sent"] == []


def test_cancel_all_cancels_only_this_agents_resting_orders(live, state):
    state["cfg"]["mcp_live_approval"] = False
    fid = _forecast(80)
    err, res = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                     "count": 3, "price_cents": 54, "forecast_id": fid})
    assert not err, res
    # Another agent's approval waits in the queue: not this agent's to withdraw.
    other = mcp_server._audit(mode="live", client="x", req={"ticker": TICKER, "side": "yes",
                              "action": "buy", "count": 1, "priceCents": 54},
                              ok=False, message="waiting", status="pending",
                              agent_id="someone-else")
    err, res = _call("cancel_all_orders")
    assert not err, res
    assert live["cancelled"] == ["ord-1"]            # never the user's own order
    assert res["cancelledOrders"] == ["ord-1"] and res["withdrawnApprovals"] == []
    with db.get_db() as conn:
        assert conn.execute("SELECT status FROM mcp_orders WHERE id=?",
                            (other,)).fetchone()[0] == "pending"


def test_summaries_for_the_new_tools_carry_counts_not_free_text():
    s = mcp_server.summarize_call(
        "record_forecasts",
        {"forecasts": [{"ticker": "sk-ant-secret", "rationale": "sk-ant-secret"}]},
        {"recorded": 1, "refused": 1, "results": [{"error": "no market sk-ant-secret"}]},
        "paper")
    assert s["summary"] == "forecast batch · 1 recorded · 1 refused"
    s = mcp_server.summarize_call("close_position", {"ticker": TICKER, "side": "yes"},
                                  {"pending": True}, "live")
    assert s["summary"] == f"close YES {TICKER} · awaiting approval" and s["mode"] == "live"


# ── Audit fixes: batch reads, model memory, expiry, unwinding after Stop all ─

@pytest.fixture
def real_reads(monkeypatch):
    """The real _market_row over a fresh, gap-free public gate; Kalshi stubbed."""
    import kalshi_api
    gate = terminal._HostGate(0.0)
    monkeypatch.setattr(terminal, "_public_gate", gate)
    monkeypatch.setattr(mcp_server, "_market_row", REAL_MARKET_ROW)
    answers = {}

    async def _checked(ticker):
        return answers.get(ticker, (None, "missing"))

    async def _plain(ticker):              # the old path: a 404 was just None
        m, _st = answers.get(ticker, (None, "missing"))
        return m
    monkeypatch.setattr(kalshi_api, "fetch_market_checked", _checked)
    monkeypatch.setattr(kalshi_api, "fetch_market", _plain)
    monkeypatch.setattr(terminal, "market_row", lambda raw: dict(MARKET, ticker=raw["ticker"]))
    monkeypatch.setattr(terminal, "_apply_live_quote", lambda row: row)
    return gate, answers


def _batch(tickers, **extra):
    return _call("record_forecasts", {**extra, "forecasts": [
        {"ticker": t, "fair_value_cents": 40, "rationale": RATIONALE} for t in tickers]})


def test_a_batch_of_unknown_tickers_does_not_park_the_apps_public_reads(real_reads):
    """25 guessed tickers used to be 25 gate failures: every public read in the
    app (Terminal, phone quotes, every agent's vet) parked for two minutes."""
    gate, _answers = real_reads
    err, body = _batch([f"KXNOPE-{i}" for i in range(25)])
    assert not err, body
    assert body["refused"] == 25
    assert all("no market called" in r["error"] for r in body["results"])
    assert gate.parked_sec() == 0 and gate._fails == 0


def test_a_failed_read_is_reported_as_one_not_as_a_missing_market(real_reads):
    gate, answers = real_reads
    answers[TICKER] = (None, "unreachable")
    answers[SIBLING] = ({"ticker": SIBLING}, "found")
    err, body = _batch([TICKER, SIBLING])
    assert not err, body
    bad, good = body["results"]
    assert good["ok"] and not bad["ok"]
    assert "Could not read" in bad["error"] and "no market called" not in bad["error"]
    # A parked gate says so, in its own words.
    gate._parked_until = terminal.time.monotonic() + 60
    err, body = _batch([SIBLING])
    assert not err and "rate-limiting" in body["results"][0]["error"]


def test_a_crash_on_one_item_keeps_the_others_and_says_which(monkeypatch):
    import forecast_ledger
    real = forecast_ledger.record
    calls = []

    def _flaky(**kw):
        calls.append(kw["ticker"])
        if kw["ticker"] == SIBLING:
            raise RuntimeError("database is locked")
        return real(**kw)
    monkeypatch.setattr(forecast_ledger, "record", _flaky)
    err, body = _batch([TICKER, SIBLING])
    assert not err, body                  # not "record_forecasts failed" for the lot
    first, second = body["results"]
    assert first["ok"] and first["forecastId"]
    assert not second["ok"] and "Not recorded" in second["error"]
    assert body["recorded"] == 1


def test_a_model_named_in_a_batch_is_remembered_for_later_forecasts():
    mcp_server._MODELS.clear()
    err, body = _batch([TICKER], model="batch-model")
    assert not err and body["recorded"] == 1, body
    _forecast(ticker=SIBLING)             # no model this time
    with db.get_db() as conn:
        models = [r[0] for r in conn.execute("SELECT model FROM ai_forecasts ORDER BY id")]
    assert models == ["batch-model", "batch-model"]


def test_cancel_all_leaves_an_expired_approval_expired(live):
    fid = _forecast(80)
    err, q = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                   "count": 3, "price_cents": 54, "forecast_id": fid})
    assert not err and q["pending"]
    with db.get_db() as conn:
        conn.execute("UPDATE mcp_orders SET created_at=datetime('now', ?) WHERE id=?",
                     (f"-{mcp_server.APPROVAL_TTL_SEC + 60} seconds", q["approvalId"]))
    err, res = _call("cancel_all_orders")
    assert not err, res
    assert res["withdrawnApprovals"] == []
    with db.get_db() as conn:
        row = conn.execute("SELECT * FROM mcp_orders WHERE id=?", (q["approvalId"],)).fetchone()
    assert row["status"] == "pending" and "withdrawn" not in (row["message"] or "")
    assert mcp_server._effective_status(row) == "expired"


def test_after_stop_all_an_agent_can_still_withdraw_its_own_live_orders(live, state):
    """Stop all sets the trade mode off. A live limit order the agent placed
    still rests on Kalshi and can fill — cancel used to answer "paper orders
    never rest" and the tools to withdraw it were hidden."""
    state["cfg"]["mcp_live_approval"] = False
    fid = _forecast(80)
    err, res = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                     "count": 3, "price_cents": 54, "forecast_id": fid})
    assert not err, res
    state["cfg"]["mcp_trade_mode"] = "off"
    err, res = _call("cancel_order", {"order_id": "users-own"})
    assert err and "the user's" in res                 # still only its own
    err, res = _call("cancel_order", {"order_id": "ord-1"})
    assert not err and res["ok"], res
    err, res = _call("cancel_all_orders")
    assert not err and res["cancelledOrders"] == ["ord-1"], res
    assert live["cancelled"] == ["ord-1", "ord-1"]
    # Nothing else came back with it: no buys, no sells.
    fid = _forecast(80)
    err, res = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                     "count": 1, "price_cents": 54, "forecast_id": fid})
    assert err
    err, res = _call("close_position", {"ticker": TICKER, "side": "yes"})
    assert err


def test_in_paper_there_is_still_nothing_to_cancel(state):
    state["cfg"].update(account_mode="paper", mcp_trade_mode="paper")
    err, res = _call("cancel_order", {"order_id": "ord-1"})
    assert err and "paper orders never rest" in res


def test_a_forecast_is_stored_with_the_answer_it_is_about():
    # "Where will oil end?" is shared by every range of the event.
    import forecast_ledger
    name = forecast_ledger._title
    assert name({"title": "Where will oil end?", "yesSubTitle": "Below $60"}) == "Where will oil end? Below $60"
    assert name({"title": "Will it rain?", "yesSubTitle": None}) == "Will it rain?"
    assert name({"title": "Will BTC be above $90,000?", "yesSubTitle": "above $90,000"}) == "Will BTC be above $90,000?"
