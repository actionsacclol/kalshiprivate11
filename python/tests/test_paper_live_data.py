"""Live Kalshi data in Paper (7.0.0): the one thing a Paper account may sign.

Paper signed nothing at all, so it never had Kalshi's websocket: no live order
book, no real settlement index. With the user's switch on (`paper_live_data`)
it signs the OPENING of that connection and nothing else. These tests hold the
line that makes that safe: no request can be signed in Paper, the signer takes
no method and no path, one module calls it, and the connection it opens asks
for nothing of the account's.

Keys are generated here and thrown away. Nothing reaches a network: the
websocket is a fake that keeps what it was sent.
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import re
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

import backtest_tries
import health
import kalshi_auth as ka
import kalshi_ws
import mcp_workbench
from config import DEFAULT_CONFIG, merge_with_defaults

KEY_ID = "0f1e2d3c-4b5a-4968-8776-a5b4c3d2e1f0"
PY = Path(__file__).resolve().parent.parent


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def paper_with_key(tmp_path, monkeypatch):
    """A Paper account with a key saved, the switch off."""
    monkeypatch.setenv("KRYPT_TRADER_USERDATA", str(tmp_path))
    ka.reset_credential_cache()
    old = ka.get_env()
    ka.set_env("production")
    key = ed25519.Ed25519PrivateKey.generate()
    ka.save_credentials(KEY_ID, key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode())
    ka.reset_credential_cache()
    ka.set_env("paper")
    ka.set_paper_data_feed(False)
    yield key
    ka.set_paper_data_feed(False)
    ka.set_env(old)
    ka.reset_credential_cache()


# ── the signer ───────────────────────────────────────────────────────────────

def test_off_by_default_and_then_paper_signs_nothing_at_all(paper_with_key):
    assert DEFAULT_CONFIG["paper_live_data"] is False and not ka.paper_data_feed()
    with pytest.raises(ka.PaperModeError):
        ka.sign_data_feed_handshake()
    with pytest.raises(ka.PaperModeError):
        ka.sign_headers("GET", "/trade-api/ws/v2")


def test_switched_on_it_signs_the_opening_of_the_data_connection_and_only_that(paper_with_key):
    ka.set_paper_data_feed(True)
    h = ka.sign_data_feed_handshake()
    assert h["KALSHI-ACCESS-KEY"] == KEY_ID
    # Kalshi's documented string, and no other: timestamp + GET + the ws path.
    signed = (h["KALSHI-ACCESS-TIMESTAMP"] + "GET" + "/trade-api/ws/v2").encode()
    paper_with_key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), signed)
    # Every request is still refused, the same path with another method too,
    # and the key never enters the cache a request would sign from.
    for method, path in (("POST", "/trade-api/v2/portfolio/orders"),
                         ("DELETE", "/trade-api/v2/portfolio/orders/x"),
                         ("GET", "/trade-api/v2/portfolio/balance"),
                         ("POST", "/trade-api/ws/v2"), ("GET", "/trade-api/ws/v2")):
        with pytest.raises(ka.PaperModeError):
            ka.sign_headers(method, path)
    with pytest.raises(ka.PaperModeError):
        ka.prime_credentials(sync_time=False)
    assert ka._cached_api_key is None and ka._cached_private_key is None
    assert ka.get_env() == "paper"
    # Off again: nothing.
    ka.set_paper_data_feed(False)
    with pytest.raises(ka.PaperModeError):
        ka.sign_data_feed_handshake()


def test_only_an_explicit_true_switches_it_on(paper_with_key):
    for junk in ("true", 1, "on", None, {}, [1]):
        ka.set_paper_data_feed(junk)
        assert not ka.paper_data_feed()
        assert merge_with_defaults({"paper_live_data": junk})["paper_live_data"] is False
    assert merge_with_defaults({"paper_live_data": True})["paper_live_data"] is True
    assert merge_with_defaults({"paperLiveData": True})["paper_live_data"] is True


def test_the_signer_cannot_be_pointed_at_anything_else():
    """What it signs is two constants in kalshi_auth. A parameter here would be
    a way to sign an order from Paper."""
    assert list(inspect.signature(ka.sign_data_feed_handshake).parameters) == []
    assert (ka._DATA_FEED_METHOD, ka._DATA_FEED_PATH) == ("GET", "/trade-api/ws/v2")
    assert kalshi_ws._WS_PATH == ka._DATA_FEED_PATH
    src = inspect.getsource(ka.sign_data_feed_handshake)
    assert src.count("sign_headers_with(") == 1
    assert "sign_headers_with(key_id, key, _DATA_FEED_METHOD, _DATA_FEED_PATH)" in src


def test_one_module_opens_the_connection_and_nothing_else_reads_the_key_in_paper():
    callers, readers = [], []
    for f in sorted(PY.glob("*.py")):
        text = f.read_text(encoding="utf-8")
        if re.search(r"sign_data_feed_handshake\(", text) and f.name != "kalshi_auth.py":
            callers.append(f.name)
        # The key read off disk with the global env left alone: the key test
        # the user clicks, and the signer above. A third reader is a new way
        # to sign from Paper and must be argued for here.
        if re.search(r"load_env_credentials\(", text) and f.name != "kalshi_auth.py":
            readers.append(f.name)
    assert callers == ["kalshi_ws.py"]
    assert readers == ["kalshi_api.py"]
    assert inspect.getsource(ka).count("load_env_credentials(PRODUCTION)") == 1


def test_no_agent_and_no_profile_can_switch_it_on():
    assert "paper_live_data" in mcp_workbench.PROTECTED
    # It changes no price a test is shown, so it is not another script version.
    assert "paper_live_data" in backtest_tries._CFG_NOT_READ


# ── the connection ───────────────────────────────────────────────────────────

class _Socket:
    """Stands in for the websocket: keeps what was sent, hands out the queued
    messages, then ends the connection the way a mode switch does."""

    def __init__(self, client, incoming=()):
        self.client, self.incoming, self.sent = client, list(incoming), []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        if self.incoming:
            return json.dumps(self.incoming.pop(0))
        self.client._gen += 1
        raise asyncio.TimeoutError

    async def close(self):
        pass


def _dial(monkeypatch, client, incoming=()):
    """Run one _connect_once against a fake Kalshi. Returns (socket, dialled)."""
    sock, dialled = _Socket(client, incoming), []

    class _Conn:
        async def __aenter__(self):
            return sock

        async def __aexit__(self, *a):
            return False

    def connect(url, **kw):
        dialled.append((url, kw.get("additional_headers") or kw.get("extra_headers")))
        return _Conn()

    async def nap(_s):
        return None
    monkeypatch.setattr(kalshi_ws.websockets, "connect", connect)
    monkeypatch.setattr(kalshi_ws.asyncio, "sleep", nap)
    monkeypatch.delenv("KRYPT_KALSHI_WS_URL", raising=False)

    async def go():
        client._loop_time = asyncio.get_event_loop().time
        await client._connect_once(client._gen)
    run(go())
    return sock, dialled


def _channels(sock):
    return [ch for m in sock.sent if m.get("cmd") == "subscribe" for ch in m["params"]["channels"]]


def test_paper_does_not_dial_until_the_switch_is_on(paper_with_key, monkeypatch):
    c = kalshi_ws._Client()
    c.set_env("paper")
    _sock, dialled = _dial(monkeypatch, c)
    assert dialled == [] and not c.connected


def test_paper_with_the_switch_on_but_no_key_does_not_dial(tmp_path, monkeypatch):
    monkeypatch.setenv("KRYPT_TRADER_USERDATA", str(tmp_path))
    old = ka.get_env()
    ka.set_env("paper")
    ka.set_paper_data_feed(True)
    try:
        c = kalshi_ws._Client()
        c.set_env("paper")
        _sock, dialled = _dial(monkeypatch, c)
        assert dialled == []
    finally:
        ka.set_paper_data_feed(False)
        ka.set_env(old)


def test_a_paper_connection_asks_for_market_data_and_nothing_of_the_account(paper_with_key, monkeypatch):
    ka.set_paper_data_feed(True)
    c = kalshi_ws._Client()
    c.set_env("paper")
    c.want_cf = True
    c.want_ticker = {"KXBTC15M-A"}
    c.want_orderbook = {"KXBTC15M-A"}
    fills, trades = [], []
    c.on_fill, c.on_trade = fills.append, trades.append
    incoming = [
        {"type": "fill", "msg": {"order_id": "real-account-fill"}},
        {"type": "user_order", "msg": {"order_id": "real-account-order"}},
        {"type": "market_position", "msg": {"position": 5}},
        {"type": "trade", "msg": {"market_ticker": "KXBTC15M-A", "yes_price_dollars": "0.5000",
                                  "no_price_dollars": "0.5000", "count_fp": "3.00", "taker_side": "yes",
                                  "ts": 1798344000}},
    ]
    sock, dialled = _dial(monkeypatch, c, incoming)
    assert len(dialled) == 1
    url, headers = dialled[0]
    assert url == kalshi_ws._WS_BASES["production"] and headers["KALSHI-ACCESS-KEY"] == KEY_ID
    asked = _channels(sock)
    # Public market data, and the settlement index.
    assert "trade" in asked and "cfbenchmarks_value" in asked
    assert "ticker" in asked and "orderbook_delta" in asked
    # Nothing that carries the real account.
    for private in ("fill", "market_positions", "user_orders", "order_group_updates", "communications"):
        assert private not in asked
    # Only subscriptions were sent: the socket has no other kind of command.
    assert {m["cmd"] for m in sock.sent} <= {"subscribe", "update_subscription", "unsubscribe"}
    # A private message that arrived anyway reached nobody; the trade did.
    assert fills == [] and len(trades) == 1
    assert c.data_only and not c.connected          # closed again, and it was data-only


def test_a_live_connection_is_what_it_always_was(paper_with_key, monkeypatch):
    ka.set_env("production")
    c = kalshi_ws._Client()
    c.set_env("production")
    fills = []
    c.on_fill = fills.append
    sock, dialled = _dial(monkeypatch, c, [{"type": "fill", "msg": {"order_id": "o1"}}])
    assert len(dialled) == 1 and not c.data_only
    asked = _channels(sock)
    assert {"trade", "fill", "market_positions"} <= set(asked)
    assert fills == [{"order_id": "o1"}]


def test_a_connection_signed_in_the_moment_of_going_to_paper_is_data_only(paper_with_key, monkeypatch):
    """The signing module's mode changes first; the socket hears of it a pass
    later. A connection opened in between must not ask for the account."""
    ka.set_paper_data_feed(True)
    c = kalshi_ws._Client()
    c.set_env("production")                         # not told yet
    assert ka.is_paper()
    sock, dialled = _dial(monkeypatch, c)
    assert len(dialled) == 1 and c.data_only
    assert "fill" not in _channels(sock) and "market_positions" not in _channels(sock)
    # And with the switch off in that moment: nothing is signed, nothing dialled.
    ka.set_paper_data_feed(False)
    c2 = kalshi_ws._Client()
    c2.set_env("production")
    _sock, dialled2 = _dial(monkeypatch, c2)
    assert dialled2 == []


def test_a_live_connections_last_fill_is_dropped_once_the_app_is_in_paper(paper_with_key):
    c = kalshi_ws._Client()
    c.env, c.data_only = "production", False
    fills = []
    c.on_fill = fills.append
    assert ka.is_paper()
    c._handle({"type": "fill", "msg": {"order_id": "late"}})
    assert fills == []


def test_a_closing_connection_serves_nothing_while_it_says_goodbye(paper_with_key, monkeypatch):
    """Leaving the socket's block runs the close handshake. On the real feed
    it took the whole close_timeout (5.06 s, 2026-12-27) and the frozen books
    of all seven coins were served as live for every second of it."""
    ka.set_paper_data_feed(True)
    c = kalshi_ws._Client()
    c.set_env("paper")
    at_goodbye = {}

    class _Busy(_Socket):
        async def recv(self):
            c._book_valid["KXBTC15M-T"] = True      # a book the feed was keeping
            return await super().recv()             # then the switch goes off

    sock = _Busy(c, [])

    class _Conn:
        async def __aenter__(self):
            return sock

        async def __aexit__(self, *a):
            at_goodbye["connected"] = c.connected
            at_goodbye["books"] = [t for t, ok in c._book_valid.items() if ok]
            return False

    async def nap(_s):
        return None
    monkeypatch.setattr(kalshi_ws.websockets, "connect", lambda url, **kw: _Conn())
    monkeypatch.setattr(kalshi_ws.asyncio, "sleep", nap)
    monkeypatch.delenv("KRYPT_KALSHI_WS_URL", raising=False)

    async def go():
        c._loop_time = asyncio.get_event_loop().time
        await c._connect_once(c._gen)
    run(go())
    assert at_goodbye == {"connected": False, "books": []}


def test_switching_it_off_or_removing_the_key_closes_the_connection(paper_with_key):
    ka.set_paper_data_feed(True)
    c = kalshi_ws._Client()
    c.env, c.connected, c.data_only = "paper", True, True
    gen = c._gen
    c.set_env("paper")
    assert c._gen == gen                            # allowed: left alone
    ka.set_paper_data_feed(False)
    c.set_env("paper")
    assert c._gen == gen + 1                        # closes within a pass
    ka.set_paper_data_feed(True)
    ka.clear_credentials()
    c.set_env("paper")
    assert c._gen == gen + 2
    # A Live connection is not touched by any of this.
    c.env, c.data_only = "production", False
    c.set_env("production")
    assert c._gen == gen + 2


# ── what the screens are told ────────────────────────────────────────────────

def test_the_connections_panel_says_which_of_the_three_it_is():
    off = health.check_ws({"enabled": True, "connected": False, "env": "paper", "paperOn": False}, authed=True)
    assert off["status"] == health.OFF and "Live Kalshi data in Paper" in off["fix"]
    down = health.check_ws({"enabled": True, "connected": False, "env": "paper", "paperOn": True}, authed=True)
    assert down["status"] == health.WARN and "not up" in down["detail"]
    up = health.check_ws({"enabled": True, "connected": True, "env": "paper", "dataOnly": True,
                          "paperOn": True, "books": 7, "lastMsgAgeSec": 0.2}, authed=True)
    assert up["status"] == health.OK and "market data only" in up["detail"]
    live = health.check_ws({"enabled": True, "connected": True, "env": "production", "dataOnly": False,
                            "books": 3, "lastMsgAgeSec": 0.2}, authed=True)
    assert live["status"] == health.OK and "production" in live["detail"]


def test_the_paper_status_reports_the_switch_and_the_connection(paper_with_key, monkeypatch):
    import service
    monkeypatch.setattr(kalshi_ws, "stats", lambda: {"enabled": True, "connected": False, "dataOnly": False})
    assert service._paper_live_data({"paper_live_data": False}) == {
        "on": False, "available": True, "connected": False, "index": False, "books": 0}
    monkeypatch.setattr(kalshi_ws, "stats", lambda: {"enabled": True, "connected": True, "dataOnly": True,
                                                     "books": 7})
    monkeypatch.setattr(service.cf_ws, "fresh_spots", lambda: {"BTC": 49300.0})
    assert service._paper_live_data({"paper_live_data": True}) == {
        "on": True, "available": True, "connected": True, "index": True, "books": 7}
    # A full Live connection still closing while the app is already in Paper
    # is not "live data in Paper".
    monkeypatch.setattr(kalshi_ws, "stats", lambda: {"enabled": True, "connected": True, "dataOnly": False})
    assert service._paper_live_data({"paper_live_data": True})["connected"] is False


# --- A coin priced from the feed keeps its sizes -----------------------------

def test_a_feed_price_takes_its_sizes_from_the_feeds_own_book(monkeypatch):
    """Seen on the first real run: with live data on, every coin said
    quoteSource 'feed' and yesBidSize / yesAskSize None, values a Paper script
    had before the switch. The feed's own book holds them."""
    import crypto15m
    book = {"yes": [(69.0, 800.5), (68.0, 40.0)], "no": [(30.0, 320.0), (29.0, 12.0)]}
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t: book)
    assert crypto15m._feed_sizes("T", 69.0, 70.0) == (800.5, 320.0)
    # The ticker and the book arrive apart: a size at another price is no size.
    assert crypto15m._feed_sizes("T", 68.0, 70.0) == (None, 320.0)
    assert crypto15m._feed_sizes("T", 69.0, 71.0) == (800.5, None)
    assert crypto15m._feed_sizes("T", None, None) == (None, None)
    for missing in (None, {"yes": [], "no": []}):
        monkeypatch.setattr(kalshi_ws, "orderbook", lambda _t, b=missing: b)
        assert crypto15m._feed_sizes("T", 69.0, 70.0) == (None, None)
