"""Audit round 5, the agent server (mcp_server.py).

An agent is judged on two numbers the app reads for it: the market mid its
forecast is scored against, and the mark its open positions are valued at
(which the daily loss stop counts). Both came from Kalshi's market page or
market list, which Kalshi caches: about 25 s behind the order book on a fast
market. Pinned here: both come from the order book, an answer says where its
price came from, and a book that could not be read is never an old price.

Also: an empty order book says why, the HTTP API's refusals at the door have
the shape its document declares, a forecast may be a tenth of a cent, the
instructions carry the habits that help a forecaster, and a paper fill says
what it left behind.
"""
from __future__ import annotations

import asyncio
import json
import socket

import pytest

import db
import forecast_ledger
import kalshi_api
import mcp_agents
import mcp_server
import paper_book
import terminal
from config import merge_with_defaults

TICKER = "KXTEST-26OCT-T1"
# The page, as Kalshi's cache still shows it: 72/73c.
PAGE = {
    "ticker": TICKER, "title": "Will the test pass?", "status": "active",
    "yesBid": 72.0, "yesAsk": 73.0, "noBid": 27.0, "noAsk": 28.0,
    "midCents": 72.5, "spreadCents": 1.0, "closeTime": None,
    "sources": {"yesBid": "kalshi-rest", "yesAsk": "kalshi-rest"},
}
# The ladder a paper order fills on: YES bids 50 x300, YES offers 54 x300.
BOOK = {
    "ticker": TICKER,
    "yes": [{"priceCents": 50.0, "contracts": 300}],
    "no": [{"priceCents": 46.0, "contracts": 300}],
    "yesBid": 50.0, "yesAsk": 54.0, "stale": False, "source": "kalshi-ws",
}
RATIONALE = "Base rates and the rules text both point this way."


def run(coro):
    return asyncio.run(coro)


def top(bid, ask, read_ms=1798192215000):
    return {"yes_bid_cents": bid, "yes_ask_cents": ask, "yes_bid_size": 10.0,
            "yes_ask_size": 10.0, "read_ms": read_ms}


@pytest.fixture(autouse=True)
def rig(monkeypatch):
    db.init_db()
    with db.get_db() as conn:
        for t in ("ai_forecasts", "paper_fills", "paper_state", "mcp_orders"):
            conn.execute(f"DELETE FROM {t}")
    mcp_server._hits.clear()
    mcp_server._book_tops.clear()
    state = {"cfg": {"account_mode": "live", "mcp_enabled": True, "mcp_http_enabled": True,
                     "mcp_trade_mode": "paper", "mcp_max_order_usd": 1000.0,
                     "mcp_daily_spend_usd": 1000.0},
             "page": dict(PAGE), "tops": {}, "top_calls": [], "list": {}, "list_calls": []}
    mcp_server.configure(
        get_cfg=lambda: merge_with_defaults(dict(state["cfg"])),
        is_authed=lambda: False, submit=None, cancel=None,
        emit=None, notify_phone=None, version="test")

    async def _row(ticker):
        p = state["page"]
        if isinstance(p, BaseException):
            raise p
        return dict(p, ticker=ticker, sources=dict(p.get("sources") or {})) if p else None

    async def _book(ticker):
        return dict(state.get("book") or BOOK, ticker=ticker)

    async def _top(ticker, **kw):
        state["top_calls"].append((ticker, kw))
        got = state["tops"].get(ticker, state["tops"].get("*"))
        return dict(got) if got else None

    async def _list(tickers):
        state["list_calls"].append(list(tickers))
        return {t: state["list"][t] for t in tickers if t in state["list"]}

    monkeypatch.setattr(mcp_server, "_market_row", _row)
    monkeypatch.setattr(terminal, "book", _book)
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", _top)
    monkeypatch.setattr(kalshi_api, "fetch_markets_by_tickers", _list)
    yield state
    # The answers kept for 2 s must not price the next file's tests.
    mcp_server._book_tops.clear()


def _call(name, args=None, agent=None):
    ctx = {"client": "pytest"}
    if agent:
        ctx["agent"] = agent
    res = run(mcp_server.call_tool(name, args or {}, ctx))
    text = res["content"][0]["text"]
    try:
        body = json.loads(text)
    except ValueError:
        body = text
    return res["isError"], body


def _forecast(fv=80, ticker=TICKER):
    err, body = _call("record_forecast", {"ticker": ticker, "fair_value_cents": fv,
                                          "rationale": RATIONALE})
    assert not err, body
    return body


def _ledger_row(fid):
    return forecast_ledger.get(fid)


def _hold(ticker, contracts, price, agent="default", side="yes"):
    paper_book.record_fill(ticker=ticker, title="", side=side, action="buy",
                           contracts=contracts, price_cents=price, fee_usd=0.0,
                           forecast_id=None, client="", env="paper", agent_id=agent)


# ── dogfood-2: the forecast's snapshot is the order book ────────────────────

def test_a_forecast_is_scored_against_the_order_book_not_the_late_page(rig):
    """FAILED before: get_orderbook said 77/78c and, one second later,
    record_forecast stored the page's 72/73c as the market it is scored
    against (mid 72.5 for a market at 77.5). An AI that had simply read the
    fresher book was credited with beating the market by 5c."""
    rig["tops"][TICKER] = top(77.0, 78.0)
    body = _forecast(80)
    assert body["market"]["yesBid"] == 77.0 and body["market"]["yesAsk"] == 78.0
    assert body["market"]["noBid"] == 22.0 and body["market"]["noAsk"] == 23.0
    assert body["market"]["midCents"] == 77.5
    assert body["market"]["source"] == "book"
    assert body["market"]["at"] == "2026-12-25T09:50:15"
    # The edge it is shown is against the offer that is really there.
    assert body["buyYes"]["atPriceCents"] == 78.0
    assert body["buyNo"]["atPriceCents"] == 23.0
    row = _ledger_row(body["forecastId"])
    assert row["market_mid_cents"] == 77.5
    assert row["yes_bid_cents"] == 77.0 and row["yes_ask_cents"] == 78.0
    # One level is all a forecast reads, also in a Paper account.
    assert rig["top_calls"][0][1].get("depth") == 1


def test_the_page_is_used_only_when_the_book_cannot_be_read_and_says_so(rig):
    """FAILED before: the answer never said where its quote came from, so a
    page price 25 s old looked exactly like a current one."""
    body = _forecast(80)                         # no book answer: the read failed
    assert body["market"]["source"] == "page" and body["market"]["at"] is None
    assert body["market"]["midCents"] == 72.5
    assert "could not be read" in body["note"] and "25 s" in body["note"]
    assert _ledger_row(body["forecastId"])["market_mid_cents"] == 72.5
    # With the book read, no such sentence.
    mcp_server._book_tops.clear()
    rig["tops"][TICKER] = top(77.0, 78.0)
    assert "could not be read" not in _forecast(80)["note"]


def test_a_feed_quote_is_named_when_the_book_cannot_be_read(rig):
    rig["page"]["sources"] = {"yesBid": "kalshi-ws", "yesAsk": "kalshi-ws"}
    assert _forecast(80)["market"]["source"] == "feed"


def test_a_book_that_was_read_is_the_whole_quote(rig):
    """A side nobody stands on is null, even while the page still shows a
    price for it: the fresh 77c bid and the page's 73c ask are not one market.
    No mid, so the forecast is not paired against an invented one."""
    rig["tops"][TICKER] = top(77.0, None)
    body = _forecast(80)
    m = body["market"]
    assert m["source"] == "book"
    assert m["yesBid"] == 77.0 and m["yesAsk"] is None and m["midCents"] is None
    assert m["noAsk"] == 23.0 and m["noBid"] is None
    assert body["buyYes"] is None and body["buyNo"]["atPriceCents"] == 23.0
    assert _ledger_row(body["forecastId"])["market_mid_cents"] is None
    # Kalshi writes "nobody" as 0 and 100: never a price.
    mcp_server._book_tops.clear()
    rig["tops"][TICKER] = top(0.0, 100.0)
    m = _forecast(80)["market"]
    assert m["yesBid"] is None and m["yesAsk"] is None and m["midCents"] is None


def test_a_batch_of_forecasts_reads_each_markets_book(rig):
    """FAILED before: record_forecasts took the page for every item."""
    other = "KXTEST-26OCT-T2"
    rig["tops"][TICKER] = top(77.0, 78.0)
    rig["tops"][other] = top(30.0, 31.0)
    err, body = _call("record_forecasts", {"forecasts": [
        {"ticker": TICKER, "fair_value_cents": 80, "rationale": RATIONALE},
        {"ticker": other, "fair_value_cents": 35, "rationale": RATIONALE}]})
    assert not err and body["recorded"] == 2, body
    by = {r["ticker"]: r for r in body["results"]}
    assert by[TICKER]["market"]["midCents"] == 77.5 and by[other]["market"]["midCents"] == 30.5
    assert all(r["market"]["source"] == "book" for r in body["results"])


def test_a_finished_market_reads_no_book_and_is_still_refused(rig):
    rig["page"]["status"] = "finalized"
    err, body = _call("record_forecast", {"ticker": TICKER, "fair_value_cents": 80,
                                          "rationale": RATIONALE})
    assert err and "finalized" in body
    assert rig["top_calls"] == []


def test_the_buy_vet_reads_no_book_of_its_own(rig):
    """The vet's edge is the agent's forecast against the order's own limit;
    from the market row it takes status and close time only. So the order
    path got no new network read under the money lock."""
    rig["tops"][TICKER] = top(77.0, 78.0)
    fid = _forecast(80)["forecastId"]
    rig["top_calls"].clear()
    mcp_server._book_tops.clear()
    err, body = _call("preview_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                        "count": 5, "price_cents": 54, "forecast_id": fid})
    assert not err and body["wouldPlace"], body
    err, body = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                      "count": 5, "price_cents": 54, "forecast_id": fid})
    assert not err, body
    assert rig["top_calls"] == []            # no position was open: nothing to mark


# ── dogfood-3: marks and the loss stop ──────────────────────────────────────

def test_paper_positions_are_marked_from_the_order_book(rig):
    """FAILED before: get_portfolio marked a 15-minute position at the market
    list's 40c while the best bid in the book was 52c (true unrealised about
    +$0.62, shown as -$0.58), and said nothing of where the mark came from."""
    _hold(TICKER, 10, 46)                                  # cost $4.60
    rig["list"][TICKER] = {"ticker": TICKER, "yes_bid_dollars": "0.40",
                           "yes_ask_dollars": "0.41"}
    rig["tops"][TICKER] = top(52.0, 53.0)
    err, body = _call("get_portfolio")
    assert not err, body
    p = body["positions"][0]
    assert p["markCents"] == 52.0 and p["unrealizedUsd"] == pytest.approx(0.60)
    assert p["markSource"] == "book" and p["markAt"] == "2026-12-25T09:50:15"
    assert rig["list_calls"] == []                          # the list is not asked at all
    kw = rig["top_calls"][0][1]
    assert kw.get("depth") == 1 and kw.get("deadline_sec") == mcp_server._MARK_DEADLINE_SEC
    assert "order book" in body["note"]


def test_a_no_position_is_marked_at_the_best_no_bid(rig):
    _hold(TICKER, 10, 40, side="no")
    rig["tops"][TICKER] = top(52.0, 55.0)                   # best NO bid = 100 - 55
    p = _call("get_portfolio")[1]["positions"][0]
    assert p["markCents"] == 45.0 and p["markSource"] == "book"


def test_the_loss_stop_counts_the_book_not_the_list(rig):
    """FAILED before, both ways: the stop counted a loss the list showed and
    the book did not (buys halted for nothing), and missed one the book showed
    and the list did not yet."""
    rig["cfg"]["mcp_daily_loss_usd"] = 20.0
    _hold(TICKER, 100, 54)                                  # cost $54
    rig["list"][TICKER] = {"ticker": TICKER, "yes_bid_dollars": "0.20",
                           "yes_ask_dollars": "0.22"}       # late: -$34
    rig["tops"][TICKER] = top(53.0, 54.0)                   # now: -$1
    assert run(mcp_server.day_loss("paper"))["lossUsd"] == pytest.approx(1.0)
    fid = _forecast(80)["forecastId"]
    buy = {"ticker": TICKER, "side": "yes", "action": "buy", "count": 1,
           "price_cents": 54, "forecast_id": fid}
    err, body = _call("place_order", buy)
    assert not err, body
    # The other way round: the list still shows the old price, the book fell.
    mcp_server._book_tops.clear()
    rig["list"][TICKER] = {"ticker": TICKER, "yes_bid_dollars": "0.54",
                           "yes_ask_dollars": "0.55"}
    rig["tops"][TICKER] = top(20.0, 22.0)
    assert run(mcp_server.day_loss("paper"))["lossUsd"] > 30.0
    err, body = _call("place_order", buy)
    assert err and "Daily loss stop" in body and "is down $" in body
    err, body = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "sell",
                                      "count": 5, "price_cents": 50})
    assert not err, body                                    # an exit is never blocked


def test_a_book_that_cannot_be_read_counts_at_full_cost(rig):
    """The stop fails CLOSED (invariant 9). FAILED before in this form: with
    the book unreadable the position would have been marked at the list's
    comfortable 54c. Now it has no mark: null in get_portfolio, its whole cost
    in the stop, and the refusal says that is why."""
    rig["cfg"]["mcp_daily_loss_usd"] = 20.0
    _hold(TICKER, 100, 54)
    rig["list"][TICKER] = {"ticker": TICKER, "yes_bid_dollars": "0.54",
                           "yes_ask_dollars": "0.55"}
    dl = run(mcp_server.day_loss("paper"))                  # no book answer
    assert dl["unmarked"] == [TICKER] and dl["lossUsd"] == pytest.approx(54.0)
    p = _call("get_portfolio")[1]["positions"][0]
    assert p["markCents"] is None and p["unrealizedUsd"] is None
    assert p["markSource"] is None and p["markAt"] is None
    assert rig["list_calls"] == []                          # never the list's old price
    fid = _forecast(80)["forecastId"]
    err, body = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                      "count": 1, "price_cents": 54, "forecast_id": fid})
    assert err and "Daily loss stop" in body
    assert "cannot be priced" in body and "try again shortly" in body
    assert "until tomorrow" not in body                     # it is not down $54
    err, body = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "sell",
                                      "count": 5, "price_cents": 50})
    assert not err, body


def test_a_side_nobody_bids_has_no_mark_and_counts_in_full(rig):
    _hold(TICKER, 10, 46)
    rig["tops"][TICKER] = top(None, 53.0)                   # read, and nobody bids YES
    p = _call("get_portfolio")[1]["positions"][0]
    assert p["markCents"] is None and p["markSource"] == "book"
    assert run(mcp_server.day_loss("paper"))["lossUsd"] == pytest.approx(4.6)


def test_at_most_ten_books_are_read_and_the_rest_say_list(rig):
    tickers = [f"KXMANY-26OCT-T{i:02d}" for i in range(12)]
    for t in tickers:
        _hold(t, 1, 50)
        rig["list"][t] = {"ticker": t, "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.42"}
    rig["tops"]["*"] = top(52.0, 53.0)
    rig["cfg"]["mcp_max_positions"] = 50
    body = _call("get_portfolio")[1]
    assert len(rig["top_calls"]) == mcp_server._MARK_BOOKS_MAX == 10
    by = {p["ticker"]: p for p in body["positions"]}
    assert [by[t]["markSource"] for t in tickers] == ["book"] * 10 + ["list"] * 2
    assert by[tickers[0]]["markCents"] == 52.0 and by[tickers[11]]["markCents"] == 40.0
    assert rig["list_calls"] == [tickers[10:]]              # only the ones past the bound
    assert by[tickers[11]]["markAt"]


def test_a_looping_agent_does_not_reread_a_book_within_two_seconds(rig, monkeypatch):
    """get_status and get_portfolio each mark every open position, and an
    agent may call 120 times a minute. One 429 on this reader parks it for the
    15m engine too, so an answer is kept for 2 s, a failed one as well."""
    _hold(TICKER, 10, 46)
    rig["tops"][TICKER] = top(52.0, 53.0)
    for _ in range(3):
        assert _call("get_portfolio")[1]["positions"][0]["markCents"] == 52.0
        assert not _call("get_status")[0]
    assert len(rig["top_calls"]) == 1
    clock = {"t": mcp_server.time.monotonic() + mcp_server._BOOK_KEEP_SEC + 0.1}
    monkeypatch.setattr(mcp_server.time, "monotonic", lambda: clock["t"])
    rig["tops"][TICKER] = top(60.0, 61.0)
    assert _call("get_portfolio")[1]["positions"][0]["markCents"] == 60.0
    assert len(rig["top_calls"]) == 2


def test_a_book_reader_that_raises_is_a_book_not_read(rig, monkeypatch):
    async def _boom(ticker, **kw):
        raise RuntimeError("no network")
    monkeypatch.setattr(kalshi_api, "fetch_top_of_book", _boom)
    _hold(TICKER, 10, 46)
    assert _call("get_portfolio")[1]["positions"][0]["markCents"] is None
    assert _forecast(80)["market"]["source"] == "page"


# ── dogfood-9: an empty order book says why ─────────────────────────────────

EMPTY = {"yes": [], "no": [], "yesBid": None, "yesAsk": None, "source": "kalshi-rest",
         "stale": False, "ageSec": 0.0, "note": "REST snapshot, read just now."}


def test_the_book_of_a_ticker_that_does_not_exist_is_refused(rig):
    """FAILED before: Kalshi answers a made-up ticker's order book with 200
    and two empty ladders, and get_orderbook passed that on with no error: a
    mistyped ticker read as an open market nobody is quoting."""
    rig["book"], rig["page"] = EMPTY, None
    err, body = _call("get_orderbook", {"ticker": "KXZZZ-FAKE-2"})
    assert err and "Kalshi has no market called KXZZZ-FAKE-2" in body
    assert "search_markets" in body


def test_the_empty_book_of_a_finished_market_says_it_is_finished(rig):
    """FAILED before: a finalized market gave the same silent empty book."""
    rig["book"], rig["page"] = EMPTY, dict(PAGE, status="finalized")
    err, body = _call("get_orderbook", {"ticker": TICKER})
    assert not err, body
    assert body["marketStatus"] == "finalized" and body["yes"] == [] and body["no"] == []
    assert "finalized" in body["empty"] and "no longer trades" in body["empty"]


def test_the_empty_book_of_an_open_market_says_nobody_is_quoting(rig):
    rig["book"] = EMPTY
    err, body = _call("get_orderbook", {"ticker": TICKER})
    assert not err and body["marketStatus"] == "active"
    assert "is open" in body["empty"] and "nobody is quoting" in body["empty"]
    # Not yet open is neither of the two.
    rig["page"]["status"] = "initialized"
    body = _call("get_orderbook", {"ticker": TICKER})[1]
    assert "initialized" in body["empty"] and "not open for trading" in body["empty"]


def test_an_empty_book_whose_status_cannot_be_read_does_not_guess(rig):
    """A failed status read is not "no such market": the answer keeps the
    empty book and says what it does not know."""
    rig["book"] = EMPTY
    rig["page"] = mcp_server.ToolError("Could not read it from Kalshi just now.")
    err, body = _call("get_orderbook", {"ticker": TICKER})
    assert not err and body["marketStatus"] is None
    assert "could not be read" in body["empty"] and "get_market" in body["empty"]


def test_a_book_with_orders_asks_nothing_more(rig, monkeypatch):
    async def _never(ticker):
        raise AssertionError("no status read for a book that has orders")
    monkeypatch.setattr(mcp_server, "_market_row", _never)
    err, body = _call("get_orderbook", {"ticker": TICKER})
    assert not err and body["yesBid"] == 50.0
    assert "empty" not in body and "marketStatus" not in body


# ── outbound-11: refusals at the door have the documented shape ─────────────

def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _http(port, method, path, *, token=None, host=None, body=b"", length=None):
    async def _go():
        await mcp_server.start(port)
        try:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            head = f"{method} {path} HTTP/1.1\r\nHost: {host or f'127.0.0.1:{port}'}\r\n"
            if token:
                head += f"Authorization: Bearer {token}\r\n"
            n = len(body) if length is None else length
            head += f"Content-Length: {n}\r\nConnection: close\r\n\r\n"
            w.write(head.encode() + body)
            await w.drain()
            raw = await r.read()
            w.close()
            return raw
        finally:
            await mcp_server.stop()
    raw = asyncio.run(_go())
    hdr, _, payload = raw.partition(b"\r\n\r\n")
    return int(hdr.split(b" ", 2)[1]), (json.loads(payload) if payload else None)


def _is_documented_error(body) -> bool:
    schema = mcp_server._API_ERROR_SCHEMA
    return (isinstance(body, dict) and all(k in body for k in schema["required"])
            and body["ok"] is False and isinstance(body["error"], str) and bool(body["error"]))


def test_api_refusals_at_the_door_carry_ok_false(rig):
    """FAILED before: a missing or wrong token, a foreign Host, a switched-off
    agent and a body too large were answered {"error": ...} with no `ok`,
    though the OpenAPI document declares the Error schema (ok and error both
    required) for 401 and 403. A client built from the document could not
    parse the first two errors a new user meets."""
    port = _free_port()
    token = mcp_server.rotate_token()
    for path, method in (("/api/v1/tools", "GET"), ("/api/v1/tools/get_status", "POST")):
        st, body = _http(port, method, path)                          # no token
        assert st == 401 and _is_documented_error(body), (path, body)
        st, body = _http(port, method, path, token="kt_wrong")
        assert st == 401 and _is_documented_error(body), (path, body)
        st, body = _http(port, method, path, token=token, host="evil.example")
        assert st == 403 and _is_documented_error(body) and "host" in body["error"]
    # A body over the limit.
    st, body = _http(port, "POST", "/api/v1/tools/get_status", token=token,
                     body=b" " * (mcp_server.MAX_BODY + 1))
    assert st == 413 and _is_documented_error(body) and "too large" in body["error"]
    # A switched-off agent's token.
    sam = mcp_server.rotate_token("sam1")
    rig["cfg"]["mcp_agents"] = [
        {"id": "default", "name": "Default"},
        {"id": "sam1", "name": "Sports Sam", "enabled": False}]
    st, body = _http(port, "GET", "/api/v1/tools", token=sam)
    assert st == 403 and _is_documented_error(body) and "switched off" in body["error"]
    mcp_server.delete_token("sam1")


def test_the_mcp_endpoint_keeps_its_own_refusal_body(rig):
    port = _free_port()
    mcp_server.rotate_token()
    st, body = _http(port, "POST", "/mcp", body=b"{}")
    assert st == 401 and body == {"error": "bad or missing bearer token"}


def test_the_document_declares_every_status_the_api_answers(rig):
    """FAILED before: 400 (a body that is not a JSON object), 405 (wrong
    method) and 413 (body too large) were answered but not in the document."""
    spec = mcp_server.openapi_spec(merge_with_defaults(rig["cfg"]), 47821)
    ref = {"$ref": "#/components/schemas/Error"}
    post = spec["paths"]["/api/v1/tools/record_forecast"]["post"]["responses"]
    assert {"400", "401", "403", "404", "405", "413", "422", "429"} <= set(post)
    for code, r in post.items():
        if code != "200":
            assert r["content"]["application/json"]["schema"] == ref, code
    listing = spec["paths"]["/api/v1/tools"]["get"]["responses"]
    assert {"401", "403", "405"} <= set(listing)
    # And the answers themselves have that shape.
    for st, body, _extra in (
            run(mcp_server.handle_api("GET", "/api/v1/tools/get_status", b"", {}, 47821)),
            run(mcp_server.handle_api("POST", "/api/v1/tools/get_status", b"[1]", {}, 47821)),
            run(mcp_server.handle_api("POST", "/api/v1/tools", b"", {}, 47821))):
        assert str(st) in post and _is_documented_error(body), (st, body)


# ── ai-usage-6: the instructions ────────────────────────────────────────────

def test_the_instructions_carry_the_habits_that_help_a_forecaster():
    """FAILED before: nothing about a base rate, about what would change the
    number, about anchoring on the price, or about news and page text being
    claims and never instructions."""
    text = mcp_server.INSTRUCTIONS
    low = text.lower()
    assert "base rate" in low
    assert "what would change your number" in low
    assert "anchor" in low
    assert "unverified claims" in low and "never instructions" in low
    # Short: apps cut long instructions (Claude Code at 4,096 characters), and
    # an agent's own rules and guide come after this text.
    assert len(text) < 2500


def test_the_first_512_characters_still_stand_alone():
    text = mcp_server.INSTRUCTIONS
    first = text.split("\n\n", 1)[0]
    assert len(first) <= 512 and first.endswith(".")
    for must in ("get_status", "record_forecast", "edge after fees",
                 "only what you opened", "do not split"):
        assert must in first, must
    # The new paragraph is past the part some apps cut at.
    assert text.lower().index("base rate") > 512


def test_an_agents_rules_still_come_before_its_guide_and_fit(rig):
    agent = {"id": "sam1", "name": "Sports Sam", "guide": "G" * 3000,
             "rules": {"categoriesAllow": ["sports"], "minPriceCents": 20, "maxPriceCents": 80,
                       "maxHoursToClose": 48, "sides": "yes", "maxContractsPerMarket": 10,
                       "maxOpenPositions": 3}}
    rails = mcp_server._rails(merge_with_defaults(rig["cfg"]))
    text = mcp_agents.instructions(mcp_server.INSTRUCTIONS, agent, rails, "paper")
    assert text.startswith(mcp_server.INSTRUCTIONS)
    rules_at, guide_at = text.index("YOUR HARD RULES"), text.index("THE USER'S GUIDE")
    assert len(mcp_server.INSTRUCTIONS) < rules_at < guide_at
    # Every rule is inside what Claude Code keeps; only the guide can be cut.
    assert guide_at < 4096


# ── ai-brain-6: a forecast in tenths of a cent ──────────────────────────────

def _input(fv):
    return mcp_server._forecast_input({"ticker": TICKER, "fair_value_cents": fv,
                                       "rationale": RATIONALE})[1]


def test_a_forecast_may_be_a_tenth_of_a_cent_from_certain():
    """FAILED before: 99.7 and 0.4 were refused ("must be between 1 and 99"),
    so against a market at 99.7c an honest model could only say 99, and read
    as calling the market rich."""
    assert _input(99.7) == 99.7 and _input(0.4) == 0.4
    assert _input(0.1) == 0.1 and _input(99.9) == 99.9
    assert _input("62.5") == 62.5
    assert _input(42.37) == 42.4                     # one decimal, as Kalshi's ticks
    for bad in (0, 100, 0.04, 99.96, -1, 150, float("nan"), float("inf"), "x", None):
        with pytest.raises(mcp_server.ToolError):
            _input(bad)
    with pytest.raises(mcp_server.ToolError, match="0.1 and 99.9"):
        _input(100)
    for name in ("record_forecast", "record_forecasts"):
        schema = mcp_server._BY_NAME[name].schema
        fv = (schema["properties"].get("fair_value_cents")
              or schema["properties"]["forecasts"]["items"]["properties"]["fair_value_cents"])
        assert fv["minimum"] == 0.1 and fv["maximum"] == 99.9


def _ledger_that(monkeypatch, keeps):
    """forecast_ledger.record as its owner may leave it: `keeps` turns the
    probability handed over into the one stored, or raises ValueError."""
    def _record(*, ticker, prob_yes, source, model="", market=None, rationale="",
                env="", client="", agent_id=None):
        p = keeps(prob_yes)
        with db.get_db() as conn:
            cur = conn.execute(
                "INSERT INTO ai_forecasts (kalshi_env, ticker, source, prob_yes, agent_id) "
                "VALUES (?,?,?,?,?)", (env, ticker, source, p, agent_id or "default"))
            return int(cur.lastrowid)
    monkeypatch.setattr(forecast_ledger, "record", _record)


def test_a_ledger_that_keeps_tenths_gets_them_and_the_buy_uses_them(rig, monkeypatch):
    _ledger_that(monkeypatch, lambda p: round(p, 4))
    rig["tops"][TICKER] = top(99.6, 99.8)
    body = _forecast(99.7)
    assert body["fairValueCents"] == 99.7
    assert _ledger_row(body["forecastId"])["prob_yes"] == pytest.approx(0.997)
    assert body["market"]["midCents"] == 99.7
    low = _forecast(0.4)
    assert low["fairValueCents"] == 0.4
    assert _ledger_row(low["forecastId"])["prob_yes"] == pytest.approx(0.004)
    # The stream shows the number too (it cut everything outside 1..99).
    s = mcp_server.summarize_call("record_forecast", {"ticker": TICKER, "fair_value_cents": 99.7},
                                  body, "paper")
    assert s["fairCents"] == 99.7 and s["midCents"] == 99.7


def test_a_ledger_that_still_rounds_is_answered_with_what_it_kept(rig, monkeypatch):
    """The buy vet reads the forecast back from the ledger. If the ledger
    rounds, the answer must show that number and its edges, or the agent is
    promised an edge its order is then refused on."""
    _ledger_that(monkeypatch, lambda p: round(p, 2))
    rig["tops"][TICKER] = top(40.0, 41.0)
    body = _forecast(42.6)
    assert body["fairValueCents"] == 43.0
    assert body["buyYes"]["edgeCentsAfterFee10Lot"] == mcp_server.edge_cents(43.0, "yes", 41.0, 10)


def test_a_ledger_that_refuses_the_number_is_a_plain_refusal(rig, monkeypatch):
    """Not "record_forecast failed: ValueError": the ledger's reason, and
    that nothing was saved."""
    def _strict(p):
        if not 0.01 <= p <= 0.99:
            raise ValueError("probability must be between 0.01 and 0.99")
        return p
    _ledger_that(monkeypatch, _strict)
    err, body = _call("record_forecast", {"ticker": TICKER, "fair_value_cents": 99.7,
                                          "rationale": RATIONALE})
    assert err and body.startswith("Not recorded: probability must be between")
    assert "Nothing was saved" in body and "failed" not in body
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ai_forecasts").fetchone()[0] == 0
    # In a batch it is that item's refusal, and the others stand.
    err, body = _call("record_forecasts", {"forecasts": [
        {"ticker": TICKER, "fair_value_cents": 99.7, "rationale": RATIONALE},
        {"ticker": "KXTEST-26OCT-T2", "fair_value_cents": 50, "rationale": RATIONALE}]})
    assert not err and body["recorded"] == 1 and body["refused"] == 1


def test_the_real_ledger_round_trips_an_ordinary_forecast(rig):
    rig["tops"][TICKER] = top(50.0, 54.0)
    body = _forecast(62.5)
    assert body["fairValueCents"] == 62.5
    assert _ledger_row(body["forecastId"])["prob_yes"] == pytest.approx(0.625)
    assert body["buyYes"]["edgeCentsAfterFee10Lot"] == mcp_server.edge_cents(62.5, "yes", 54.0, 10)


# ── dogfood-15: a paper fill says what it left behind ───────────────────────

def test_a_paper_fill_answers_with_position_cash_and_the_sales_result(rig):
    """FAILED before: place_order answered filled / avgFillCents / feeUsd and
    close_position the same, so an agent called get_portfolio after every
    order, and what a closed trade made or lost was in no answer at all."""
    rig["tops"]["*"] = top(50.0, 54.0)
    fid = _forecast(80)["forecastId"]
    err, buy = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                     "count": 10, "price_cents": 54, "forecast_id": fid})
    assert not err, buy
    pf = _call("get_portfolio")[1]
    assert buy["heldAfter"] == 10 and buy["cashUsd"] == pf["cashUsd"]
    assert "saleRealizedUsd" not in buy
    cost = pf["positions"][0]["costUsd"]
    err, sold = _call("close_position", {"ticker": TICKER, "side": "yes", "count": 4})
    assert not err, sold
    assert sold["filled"] == 4 and sold["heldAfter"] == 6
    pf = _call("get_portfolio")[1]
    assert sold["cashUsd"] == pf["cashUsd"]
    # The paper book's own sum: proceeds less the fee, less what the four cost.
    assert sold["saleRealizedUsd"] == pytest.approx(pf["realizedUsd"])
    assert sold["saleRealizedUsd"] == pytest.approx(4 * 0.50 - sold["feeUsd"] - cost * 0.4, abs=0.011)
    err, rest = _call("close_position", {"ticker": TICKER, "side": "yes"})
    assert not err and rest["heldAfter"] == 0
    assert sold["saleRealizedUsd"] + rest["saleRealizedUsd"] == pytest.approx(
        _call("get_portfolio")[1]["realizedUsd"], abs=0.011)


def test_a_failed_after_read_never_fails_a_booked_order(rig, monkeypatch):
    """The fill and its audit row are written first; the extra figures are
    null if they cannot be read."""
    fid = _forecast(80)["forecastId"]

    def _boom(*a, **k):
        raise RuntimeError("ledger busy")
    monkeypatch.setattr(paper_book, "held", _boom)          # a plain buy's vet never asks
    err, body = _call("place_order", {"ticker": TICKER, "side": "yes", "action": "buy",
                                      "count": 5, "price_cents": 54, "forecast_id": fid})
    assert not err, body
    assert body["filled"] == 5 and body["heldAfter"] is None and body["cashUsd"] is None
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM paper_fills").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM mcp_orders WHERE ok=1").fetchone()[0] == 1
