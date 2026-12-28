"""Audit 4 (v7.0.0), what the app sends out: Discord webhooks, the phone bots,
the backend log.

Every payload here is built in-process from made-up rows and read. Nothing is
sent anywhere: the transports get a fake HTTP client and webhook._post a stub.

  * outbound-1   a slow chat host delayed the next stop loss
  * outbound-2   a refused stop messaged the phone every 3 seconds
  * outbound-3   a refused or unconfirmed order was posted as "Order Placed"
  * outbound-4   trade embeds printed rounded, zeroed and malformed numbers
  * outbound-5   the stats post mixed two books and printed unmeasured zeros
  * outbound-8   the log carried the chat id and the cash balance
  * outbound-10  long or rate-limited phone messages were dropped
  * kalshi-api-6 any market settling anywhere woke the resolution pass
  * ai-brain-14  the panel recorded a forecast on a closed market
(outbound-9, the scrubber, is in test_logscrub.py.)
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time

import pytest

import kalshi_auth
import remote
import remote_discord
import remote_telegram
import service
import webhook


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clean():
    remote.STATE.rule_notices.clear()
    service._event_webhook_last.clear()
    service._lifecycle_watch.clear()
    yield
    remote.STATE.rule_notices.clear()
    service._event_webhook_last.clear()
    service._lifecycle_watch.clear()


def _fields(embed: dict) -> dict:
    return {f["name"]: f["value"] for f in embed["fields"]}


ROW = dict(id=7, signal_source="momentum", ticker="KXA-1", title="A market",
           direction="yes", target_contracts=20, limit_price_cents=61,
           client_order_id="abcdef0123456789xyz")


def _rule(status: str, last_error=None, kind="stop", rid=3) -> dict:
    return {"id": rid, "kind": kind, "ticker": "KXA-1", "title": "A market",
            "side": "yes", "status": status, "lastError": last_error}


REFUSED = ("Kalshi refused this exit and nothing was sent: Kalshi rejected the "
           "order: exchange is paused for maintenance Still armed — it will "
           "try again on the next pass.")
NO_CREDS = ("Triggered, but there are no verified credentials for this "
            "environment, so nothing was sent.")


# ── outbound-1: the phone push must not hold up the rules pass ──────────────

def test_a_rule_event_does_not_wait_for_the_phone(monkeypatch):
    """FAILED before: _rule_event awaited the push. The rules pass is serial,
    so with two stops firing together the second one's sell order waited
    behind the first one's message for as long as the chat host took (up to
    35 s for Telegram). Here the push takes 2 s and the event must return at
    once, and the message must still go out."""
    sent, window = [], []

    async def slow_push(text):
        await asyncio.sleep(2.0)
        sent.append(text)

    async def emit(name, data):
        window.append(name)
    monkeypatch.setattr(service, "_remote_push", slow_push)
    monkeypatch.setattr(service, "emit_event", emit)

    async def scenario():
        t0 = time.monotonic()
        for rid in (1, 2):      # two stops in one pass
            await service._rule_event("terminal:rule", {
                "rule": _rule("triggered", rid=rid),
                "message": "STOP fired on A market: Sell order sent."})
        took = time.monotonic() - t0
        assert sent == [], "the push must be in the background"
        await asyncio.sleep(2.3)
        return took
    took = run(scenario())
    assert took < 0.5, f"two rule events took {took:.2f}s: the push was awaited"
    assert window == ["terminal:rule"] * 2
    assert len(sent) == 2, "the messages must still be sent"


class _Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = {"ok": True, "result": {"message_id": 1}} if body is None else body
        self.headers = headers or {}
        self.text = str(self._body)

    def json(self):
        return self._body


class _Client:
    """Stands in for httpx.AsyncClient: records every POST, answers from a queue."""
    is_closed = False

    def __init__(self, answers=()):
        self.calls = []
        self.answers = list(answers)

    async def post(self, url, json=None, **kw):
        self.calls.append({"url": url, "json": json, "kw": kw})
        return self.answers.pop(0) if self.answers else _Resp()


def _telegram(client) -> remote_telegram.TelegramBot:
    bot = remote_telegram.TelegramBot()
    bot.token, bot.chat_id, bot._client = "T", "555", client
    return bot


def _discord(client) -> remote_discord.DiscordBot:
    bot = remote_discord.DiscordBot()
    bot.token, bot.user_id, bot._client = "T", "111", client
    bot._dm_channel = "c1"
    return bot


def test_sending_a_message_has_its_own_short_timeout():
    """FAILED before: sendMessage used the client's long-poll timeout (25 + 10
    s) and Discord's send the client's 15 s, so one message to a slow host
    held whoever awaited it that long. The long poll keeps its own timeout."""
    tg = _Client()
    bot = _telegram(tg)
    assert run(bot.send("hello")) is True
    assert tg.calls[0]["kw"].get("timeout") == remote_telegram.SEND_TIMEOUT
    assert remote_telegram.SEND_TIMEOUT <= 8 < remote_telegram.POLL_TIMEOUT
    run(bot._call("getUpdates", offset=0, timeout=remote_telegram.POLL_TIMEOUT))
    # The long poll: no per-request override, and Telegram's own `timeout`
    # parameter still travels in the body.
    assert "timeout" not in tg.calls[1]["kw"]
    assert tg.calls[1]["json"]["timeout"] == remote_telegram.POLL_TIMEOUT
    assert "_timeout" not in tg.calls[0]["json"] and "_retry_429" not in tg.calls[0]["json"]

    dc = _Client([_Resp(200, {"id": "9"})])
    assert run(_discord(dc).send("hello")) is True
    assert dc.calls[0]["kw"].get("timeout") == remote_discord.SEND_TIMEOUT
    assert remote_discord.SEND_TIMEOUT <= 8


# ── outbound-2: once per rule per change of reason ──────────────────────────

def _passes(monkeypatch, events):
    """Run rule events through service._rule_event as the rules pass would.
    Returns (phone messages, window events)."""
    phone, window = [], []

    async def push(text):
        phone.append(text)

    async def emit(name, data):
        window.append(data)
    monkeypatch.setattr(service, "_remote_push", push)
    monkeypatch.setattr(service, "emit_event", emit)

    async def scenario():
        for e in events:
            await service._rule_event("terminal:rule", e)
        await asyncio.sleep(0.05)
    run(scenario())
    return phone, window


def test_a_refused_stop_is_told_once_not_every_pass(monkeypatch):
    """FAILED before: a stop that Kalshi refused stays armed and is tried
    again every 3 s, and every pass sent "[STOP] STOP fired on ..." to the
    phone and a toast to the window: 5 passes, 5 messages (1,200 an hour),
    none saying that nothing was sold or which account it was."""
    ev = {"rule": _rule("armed", REFUSED),
          "message": "STOP fired on A market: Kalshi rejected the order: "
                     "exchange is paused for maintenance"}
    phone, window = _passes(monkeypatch, [dict(ev) for _ in range(5)])
    assert len(phone) == 1, phone
    assert len(window) == 1
    first = phone[0].splitlines()[0]
    assert first == ("LIVE STOP triggered, NOT sold: Kalshi rejected the order: "
                     "exchange is paused for maintenance. Still armed.")
    assert "fired" not in phone[0]
    assert "KXA-1" in phone[0]


def test_a_new_reason_a_sale_and_a_later_refusal_are_each_told(monkeypatch):
    refused = {"rule": _rule("armed", REFUSED), "message": "STOP fired on A market: x"}
    unread = {"rule": _rule("armed", "could not read the position: timed out"),
              "message": "m"}
    sold = {"rule": _rule("triggered"), "message": "STOP fired on A market: Sell order sent."}
    phone, _w = _passes(monkeypatch, [refused, refused, unread, unread, refused,
                                      sold, refused, refused])
    kinds = ["NOT sold" in p for p in phone]
    # refused, then a different reason, then the sale, then a refusal after
    # the sale. The first reason coming BACK inside five minutes is not told
    # again: a rule whose refusal flips between two reasons each pass was a
    # message every pass.
    assert kinds == [True, True, False, True], phone
    assert "could not read the position: timed out. Still armed." in phone[1]
    assert phone[2].startswith("LIVE [STOP] STOP fired on A market: Sell order sent.")


def test_two_reasons_taking_turns_are_two_messages_not_one_a_pass(monkeypatch):
    refused = {"rule": _rule("armed", REFUSED), "message": "m"}
    unread = {"rule": _rule("armed", "could not read the position: timed out"), "message": "m"}
    phone, _w = _passes(monkeypatch, [refused, unread] * 6)
    assert len(phone) == 2, phone


def test_only_prices_and_sizes_are_folded_out_of_a_reason():
    """FAILED before: every digit was folded, so "HTTP 409" and "HTTP 503"
    were one reason and the second was never told."""
    remote.STATE.rule_notices.clear()
    say = lambda text: remote.rule_event_is_news({"rule": _rule("armed", text)}, now=10.0)
    assert say("Kalshi answered HTTP 409") is True
    assert say("Kalshi answered HTTP 503") is True
    assert say("the bid is 41c, under the 45c limit") is True
    assert say("the bid is 40c, under the 45c limit") is False
    assert say("only 3 contracts are free") is True
    assert say("only 2 contracts are free") is False


def test_the_two_branches_that_used_to_be_silent_are_deduped_too(monkeypatch):
    """terminal.py now reports "no verified credentials" and "position could
    not be read" on every pass with a stable reason. Each is one message per
    rule, and two rules are two messages."""
    a = {"rule": _rule("armed", NO_CREDS, rid=1), "message": "m"}
    b = {"rule": _rule("armed", NO_CREDS, rid=2, kind="take"), "message": "m"}
    # A row still marked 'firing' did not sell either.
    c = {"rule": _rule("firing", "could not read the position: boom", rid=4),
         "message": "m", "reason": "position_unreadable"}
    phone, window = _passes(monkeypatch, [a, b, c] * 4)
    assert len(phone) == 3 and len(window) == 3, phone
    assert phone[0].splitlines()[0] == (
        "LIVE STOP triggered, NOT sold: there are no verified credentials for "
        "this environment, so nothing was sent. Still armed.")
    assert phone[1].startswith("LIVE TAKE triggered, NOT sold:")


def test_a_moving_number_in_the_reason_is_not_a_new_reason(monkeypatch):
    evs = [{"rule": _rule("armed", f"Kalshi refused this exit and nothing was "
                                   f"sent: the bid is {c}c, below your floor."),
            "message": "m"} for c in (41, 40.5, 39)]
    phone, _w = _passes(monkeypatch, evs)
    assert len(phone) == 1, phone


def test_the_same_refusal_after_a_long_quiet_spell_is_told_again():
    """The price came back, then fell through the stop again an hour later:
    that is a new event, not a repeat. While it keeps coming every pass it
    stays quiet however long that lasts."""
    ev = {"rule": _rule("armed", REFUSED), "message": "m"}
    assert remote.rule_event_is_news(ev, now=0.0) is True
    t = 0.0
    while t < 3 * remote.RULE_NOTICE_GAP_SEC:       # every pass, for 15 minutes
        t += 3.0
        assert remote.rule_event_is_news(ev, now=t) is False
    assert remote.rule_event_is_news(ev, now=t + remote.RULE_NOTICE_GAP_SEC + 1) is True


def test_every_rule_message_starts_with_paper_or_live(monkeypatch):
    """FAILED before: "[STOP] STOP fired on ..." with no account. Paper trades
    production's tickers, so a practice stop and a real one read the same."""
    alert = {"rule": _rule("triggered", kind="alert"), "message": "A market: YES is 30c."}
    refused = {"rule": _rule("armed", REFUSED), "message": "m"}
    for env, word in (("paper", "PAPER"), ("production", "LIVE")):
        monkeypatch.setattr(kalshi_auth, "_current_env", env, raising=False)
        assert remote.format_rule_event(alert).startswith(f"{word} [ALERT] A market")
        assert remote.format_rule_event(refused).startswith(f"{word} STOP triggered, NOT sold:")
    # An env given by the caller or the event wins over the current one.
    assert remote.format_rule_event(alert, "paper").startswith("PAPER ")
    assert remote.format_rule_event({**alert, "env": "paper"}, "production").startswith("PAPER ")


def test_a_rule_event_that_cannot_be_read_never_raises_into_the_rules_pass(monkeypatch):
    phone, window = _passes(monkeypatch, [None, {}, {"rule": "x"}, {"rule": {"id": "?"}}])
    assert len(window) == 4          # nothing swallowed, nothing raised


# ── outbound-3: a failed or unconfirmed order is not "Order Placed" ─────────

def test_a_refused_or_unconfirmed_order_is_not_announced_as_placed():
    """FAILED before: the trade scan returns the rows Kalshi refused (status
    'error') and the ones nobody could confirm (error "UNCONFIRMED: ..."),
    and every one was posted as "Order Placed". A refused row is never polled
    again, so nothing ever corrected it."""
    refused = {**ROW, "status": "error", "error": "HTTP 400: insufficient balance"}
    unconfirmed = {**ROW, "status": "submitted", "error": "UNCONFIRMED: ReadTimeout"}
    ok = {**ROW, "status": "submitted", "error": None}
    assert webhook.placed_kind(refused) == "error"
    assert webhook.placed_kind(unconfirmed) == "unconfirmed"
    assert webhook.placed_kind(ok) == "placed"

    e = webhook.event_embed(webhook.placed_kind(refused), refused, "production")
    assert "Order Error" in e["title"] and "Placed" not in e["title"]
    assert _fields(e)["Details"] == "HTTP 400: insufficient balance"

    u = webhook.event_embed(webhook.placed_kind(unconfirmed), unconfirmed, "production")
    text = (u["title"] + " " + " ".join(_fields(u).values())).lower()
    assert "unconfirmed, check kalshi" in u["title"].lower()
    assert "placed" not in u["title"].lower()
    # It may be live: never called failed or an error.
    assert "failed" not in u["title"].lower() and "error" not in u["title"].lower()
    assert "may be live" in text and "check your orders on kalshi" in text

    assert "Order Placed" in webhook.event_embed("placed", ok, "production")["title"]


def test_the_trade_scan_chooses_the_message_from_the_row():
    """The wiring: service's loop must ask webhook.placed_kind, not send the
    literal kind 'placed' for every row."""
    src = inspect.getsource(service._scanner_and_trader_loop)
    assert "webhook.placed_kind(row)" in src
    assert '"placed", row' not in src


# ── outbound-4: one formatter ───────────────────────────────────────────────

def test_cents_keep_one_decimal_and_unknown_is_a_dash():
    """FAILED before: an average of 95.7c printed "96¢"."""
    assert webhook._fmt_cents(95.7) == "95.7¢"
    assert webhook._fmt_cents(96) == "96¢"
    assert webhook._fmt_cents(96.0) == "96¢"
    assert webhook._fmt_cents(None) == "—"
    assert webhook._fmt_cents("") == "—"
    assert webhook._fmt_cents(float("nan")) == "—"
    e = webhook.event_embed("partial", {
        **ROW, "filled_contracts": 10, "avg_fill_price_cents": 95.7,
        "cost_usd": 9.57, "fees_usd": 0.07}, "production")
    assert _fields(e)["Got"] == "10/20 @ 95.7¢ ($9.57)"
    assert _fields(e)["Fee"] == "$0.07"


def test_what_nobody_measured_is_a_dash_not_money():
    """FAILED before: an unread balance printed "$0.00", an unknown fill
    "20/20 @ — ($0.00)", an unsettled row "**$+0.00**  (+0.0%)" and
    "Settlement $0.00"."""
    placed = _fields(webhook.event_embed("placed", {**ROW, "edge_pts": 4.2,
                                                    "confidence": 94.5}, "production"))
    assert placed["Balance"] == "—"
    assert placed["Size"] == "20 @ 61¢ = $12.20"

    filled = _fields(webhook.event_embed("filled", {
        **ROW, "filled_contracts": 20, "avg_fill_price_cents": None,
        "cost_usd": 0, "fees_usd": 0}, "production"))
    assert "$0.00" not in filled["Got"] and filled["Got"].startswith("20/20 @ —")
    assert filled["Fee"] == "—"

    lost = _fields(webhook.event_embed("lost", {
        **ROW, "filled_contracts": 20, "avg_fill_price_cents": 95.7,
        "cost_usd": 19.14, "pnl_usd": None, "settlement_usd": None}, "production"))
    assert lost["P&L"] == "**—**"
    assert lost["Settlement"] == "—"
    assert "0.00" not in " ".join(lost.values()).replace("19.14", "")


def test_signed_values_are_written_with_one_sign():
    """FAILED before: a negative edge printed "+-1.5 / 94.5", a momentum
    edge "+-10.0 pts", and a loss "$-8.00"."""
    placed = _fields(webhook.event_embed("placed", {**ROW, "edge_pts": -1.5,
                                                    "confidence": 94.5}, "production"))
    assert placed["Edge / Conf"] == "-1.5 / 94.5"
    up = _fields(webhook.event_embed("placed", {**ROW, "edge_pts": 4.25,
                                                "confidence": 94.5}, "production"))
    assert up["Edge / Conf"] == "+4.2 / 94.5" or up["Edge / Conf"] == "+4.3 / 94.5"
    assert _fields(webhook.whale_embed({"category": "x", "title": "t", "price": 0.9,
                                        "confidence": 80}))["Edge"] == "-10.0 pts"
    assert _fields(webhook.momentum_embed({"category": "x", "title": "t", "price": 0.9,
                                           "direction": "yes",
                                           "confidence": 80}))["Edge"] == "-10.0 pts"
    lost = _fields(webhook.event_embed("lost", {
        **ROW, "filled_contracts": 20, "avg_fill_price_cents": 40, "cost_usd": 8.0,
        "pnl_usd": -8.0, "settlement_usd": 0.0}, "production"))
    assert lost["P&L"] == "**-$8.00**  (-100.0%)"
    assert lost["Settlement"] == "$0.00"         # a measured zero stays a zero
    assert webhook._fmt_pnl(0.58) == "+$0.58" and webhook._fmt_pnl(None) == "—"
    assert webhook._fmt_usd(-0.001) == "$0.00"


def test_the_fee_is_shown_so_the_numbers_add_up():
    """FAILED before: no fee anywhere, so P&L $0.58 sat beside settlement
    $20.00 and cost $19.14 and did not add up."""
    won = _fields(webhook.event_embed("won", {
        **ROW, "filled_contracts": 20, "avg_fill_price_cents": 95.7,
        "cost_usd": 19.14, "fees_usd": 0.28, "pnl_usd": 0.58,
        "settlement_usd": 20.0}, "production"))
    assert won["Fee"] == "$0.28"
    assert won["Bought"] == "20 @ 95.7¢ = $19.14"
    assert won["Settlement"] == "$20.00"
    assert won["P&L"].startswith("**+$0.58**")


def test_paper_or_live_is_in_the_title():
    """FAILED before: the account showed only in the small footer, and Live
    read "PRODUCTION"."""
    live = webhook.event_embed("filled", {**ROW, "filled_contracts": 20}, "production")
    paper = webhook.event_embed("filled", {**ROW, "filled_contracts": 20}, "paper")
    assert live["title"].split(" · ")[0].endswith("LIVE")
    assert paper["title"].split(" · ")[0].endswith("PAPER")
    assert "LIVE" in live["footer"]["text"] and "PRODUCTION" not in live["footer"]["text"]
    # The row's own book wins over the app's current one.
    booked_live = webhook.event_embed("won", {**ROW, "kalshi_env": "production"}, "paper")
    assert " LIVE " in booked_live["title"] and "PAPER" not in booked_live["title"]


def test_nothing_is_posted_for_an_order_that_never_filled(monkeypatch):
    """FAILED before: an order cancelled without a fill is later closed out
    with no result, and that posted a second, empty embed titled "— Na"."""
    posts = []

    async def fake_post(url, payload):
        posts.append(payload)
    monkeypatch.setattr(webhook, "_post", fake_post)
    url = "https://discord.com/api/webhooks/1/x"
    run(webhook.send_event(url, "na", {**ROW, "filled_contracts": 0}, "production"))
    assert posts == []
    # A settled row with fills and no win or loss still reports, with numbers.
    run(webhook.send_event(url, "na", {
        **ROW, "filled_contracts": 5, "avg_fill_price_cents": 50, "cost_usd": 2.5,
        "pnl_usd": 0.0, "settlement_usd": 2.5}, "production"))
    assert len(posts) == 1
    e = posts[0]["embeds"][0]
    assert "Settled" in e["title"] and "Na" not in e["title"]
    assert _fields(e)["Bought"] == "5 @ 50¢ = $2.50"


def test_each_new_partial_fill_is_posted():
    """FAILED before: the dedupe was on the kind alone, so partial, partial,
    partial, filled fired [True, False, False, True]."""
    fire = service._should_fire_event_webhook
    assert [fire(9, "partial", 5), fire(9, "partial", 10), fire(9, "partial", 10),
            fire(9, "partial", 15), fire(9, "filled", 20), fire(9, "filled", 20)] == \
        [True, True, False, True, True, False]
    # Other kinds are still once each.
    assert [fire(10, "placed"), fire(10, "placed"), fire(10, "canceled")] == [True, False, True]


# ── outbound-5: the stats post ──────────────────────────────────────────────

SNAP = {"cashUsd": 100, "portfolioUsd": 42.5, "totalUsd": 142.5,
        "todayPnlUsd": -1.25, "todayBaselineUsd": 143.75,
        "sessionPnlUsd": 2.5, "sessionRoiPct": 1.79, "sessionBaselineUsd": 140,
        "alltimePnlUsd": 42.5, "alltimeBaselineUsd": 100,
        "startBankrollUsd": 100, "roiPct": 42.5,
        "realizedPnlUsd": 3.2, "unrealizedPnlUsd": 0.0, "wins": 3, "losses": 1,
        "winRate": 75.0, "openCount": 2, "pendingCount": 1, "totalOpened": 9,
        "todayWins": 1, "todayLosses": 0}


def test_the_stats_post_says_which_book_each_number_is():
    """FAILED before: the main bot's counts (bot_positions only) sat beside
    the account-wide total under plain names, the title said "Hourly"
    whatever the interval, and "Unrealized +$0.00" was a hard-coded zero."""
    e = webhook.stats_embed(SNAP, "paper", 1800)
    f = _fields(e)
    assert "Hourly" not in e["title"] and "Hourly" not in e["footer"]["text"]
    assert "PAPER" in e["title"] and "every 30 min" in e["footer"]["text"]
    assert not any("Unrealized" in k for k in f)
    for k in f:
        assert k.startswith("Account · ") or k.startswith("Main bot · "), k
    assert f["Account · Today P&L"] == "-$1.25"
    assert f["Account · Session P&L"] == "+$2.50 (+1.79%)"
    assert f["Account · All-time P&L"] == "+$42.50 (+42.50%)"
    assert f["Main bot · Realized"] == "+$3.20"
    assert f["Main bot · All-time W/L"] == "3 / 1"
    assert f["Main bot · Win rate"] == "75.0%"
    assert f["Main bot · Open / Pending"] == "2 / 1"
    assert "$142.50" in e["description"]
    assert "every 1 h" in webhook.stats_embed(SNAP, "production", 3600)["footer"]["text"]
    assert "LIVE" in webhook.stats_embed(SNAP, "production")["title"]


def test_the_stats_post_prints_a_dash_for_what_nobody_measured():
    """FAILED before: "Win rate 0.0%" over zero trades, "(+0.00%)" with no
    baseline, and "$0.00" for anything missing (invariant 1)."""
    no_trades = {**SNAP, "wins": 0, "losses": 0, "winRate": 0.0,
                 "todayBaselineUsd": None, "todayPnlUsd": 0.0,
                 "startBankrollUsd": 0.0, "roiPct": 0.0,
                 "sessionBaselineUsd": 0.0, "sessionPnlUsd": 0.0, "sessionRoiPct": 0.0}
    f = _fields(webhook.stats_embed(no_trades, "production", 1800))
    assert f["Main bot · Win rate"] == "—"
    assert f["Main bot · All-time W/L"] == "0 / 0"          # a true count
    assert f["Account · Today P&L"] == "—"
    assert f["Account · Session P&L"] == "—"
    assert f["Account · All-time P&L"] == "+$42.50"         # known; its rate is not
    empty = webhook.stats_embed({}, "production")
    assert "0.00" not in str(empty["fields"]) and "0.0%" not in str(empty["fields"])
    assert "$0.00" not in empty["description"]


# ── outbound-8: the log ─────────────────────────────────────────────────────

def test_the_log_names_the_transport_not_the_person_and_no_balance(monkeypatch, caplog):
    """FAILED before: "[remote] telegram:5551234567 balance ok — Cash:
    $1,234.56". The backend log is what Copy diagnostics pastes into a
    support chat, which masks the same ids on purpose."""
    async def fake_handle(text, sender, **kw):
        verb = text.split()[0]
        return {"balance": "Cash: $1,234.56\nCost basis: $10.00",
                "history": "Settled: 1 | hit rate — | realised $-1.25",
                "confirm": "Sent.\nFilled 10 at 45c"}[verb]
    monkeypatch.setattr(remote, "handle", fake_handle)
    monkeypatch.setattr(service.STATE, "cfg", {})
    with caplog.at_level(logging.INFO):
        for sender in ("telegram:5551234567", "discord:123456789012345678"):
            for text in ("balance", "history", "confirm 1234"):
                assert run(service._remote_command(text, sender))
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "5551234567" not in log and "123456789012345678" not in log
    assert "1,234.56" not in log and "Cash" not in log
    assert "1.25" not in log and "realised" not in log
    # Still a record of what was asked, over which transport.
    assert "[remote] telegram -> balance" in log
    assert "[remote] discord history ok" in log
    # A trading command keeps its outcome line: it is the record of an action.
    assert "[remote] telegram confirm ok — Sent." in log


def test_a_failed_remote_command_is_logged_without_the_id(monkeypatch, caplog):
    async def boom(text, sender, **kw):
        raise RuntimeError("nope")
    monkeypatch.setattr(remote, "handle", boom)
    monkeypatch.setattr(service.STATE, "cfg", {})
    with caplog.at_level(logging.INFO), pytest.raises(RuntimeError):
        run(service._remote_command("balance", "telegram:5551234567"))
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "5551234567" not in log and "telegram balance FAILED" in log


def test_pairing_does_not_log_the_chat_id(caplog):
    """FAILED before: "telegram: paired with chat 5551234567"."""
    bot = remote_telegram.TelegramBot()

    async def fake_send(text, chat=None):
        return True
    bot.send = fake_send                                   # type: ignore
    bot._check_code = remote.check_pair_code
    bot._on_paired = lambda cid: None
    code = remote.new_pair_code()
    with caplog.at_level(logging.INFO):
        run(bot._handle({"message": {"chat": {"id": "5551234567", "type": "private"},
                                     "text": f"pair {code}"}}))
    assert bot.chat_id == "5551234567"
    log = "\n".join(r.getMessage() for r in caplog.records)
    assert "paired" in log and "5551234567" not in log


# ── outbound-10: long and rate-limited messages ─────────────────────────────

@pytest.mark.parametrize("mod", [remote_discord, remote_telegram])
def test_a_line_longer_than_the_limit_is_cut(mod):
    """FAILED before: _chunks only broke between lines, so one 5,000
    character line went out whole ([5000]), over Discord's 2,000 and
    Telegram's 4,096, and the API refused the whole message."""
    text = "x" * 5000
    chunks = list(mod._chunks(text, 1900))
    assert [len(c) for c in chunks] == [1900, 1900, 1200]
    assert "".join(chunks) == text
    mixed = "head\n" + "y" * 450 + "\ntail line\n" + "z" * 30
    chunks = list(mod._chunks(mixed, 200))
    assert all(0 < len(c) <= 200 for c in chunks)
    assert "".join(chunks) == mixed             # nothing lost, nothing reordered
    # Ordinary text still breaks between lines.
    lines = "\n".join(f"line {i}" for i in range(100))
    assert all(c.endswith("\n") for c in list(mod._chunks(lines, 200))[:-1])


def test_a_long_line_reaches_telegram_and_discord_in_pieces():
    tg = _Client()
    assert run(_telegram(tg).send("x" * 9000)) is True
    assert [len(c["json"]["text"]) for c in tg.calls] == [3900, 3900, 1200]
    dc = _Client([_Resp(200, {"id": "1"})] * 3)
    assert run(_discord(dc).send("x" * 5000)) is True
    assert [len(c["json"]["content"]) for c in dc.calls] == [1900, 1900, 1200]


def _no_real_sleep(monkeypatch, mod) -> list:
    waits = []

    async def fake_sleep(sec):
        waits.append(sec)
    monkeypatch.setattr(mod.asyncio, "sleep", fake_sleep)
    return waits


def test_telegram_waits_the_stated_time_once_when_rate_limited(monkeypatch):
    """FAILED before: an HTTP 429 was handled like any other failure, so a
    message sent during a burst was dropped. Telegram says how long to wait."""
    waits = _no_real_sleep(monkeypatch, remote_telegram)
    limited = _Resp(429, {"ok": False, "error_code": 429,
                          "description": "Too Many Requests: retry after 3",
                          "parameters": {"retry_after": 3}})
    tg = _Client([limited, _Resp()])
    assert run(_telegram(tg).send("hello")) is True
    assert waits == [3.0] and len(tg.calls) == 2
    assert tg.calls[1]["json"]["text"] == "hello"

    # Once only: a second 429 is a failure, stated in plain words.
    waits.clear()
    tg = _Client([limited, limited, _Resp()])
    bot = _telegram(tg)
    assert run(bot.send("hello")) is False
    assert waits == [3.0] and len(tg.calls) == 2
    assert "rate limiting" in bot.last_error

    # A wait longer than the cap is not sat through.
    waits.clear()
    long = _Resp(429, {"ok": False, "parameters": {"retry_after": 600}})
    tg = _Client([long, _Resp()])
    assert run(_telegram(tg).send("hello")) is False
    assert waits == [] and len(tg.calls) == 1

    # The long poll is not retried here: its own loop backs off.
    waits.clear()
    tg = _Client([limited, _Resp()])
    assert run(_telegram(tg)._call("getUpdates", offset=0)) is None
    assert waits == [] and len(tg.calls) == 1


def test_discord_waits_the_stated_time_once_when_rate_limited(monkeypatch):
    waits = _no_real_sleep(monkeypatch, remote_discord)
    limited = _Resp(429, {"message": "You are being rate limited.",
                          "retry_after": 1.5, "global": False})
    dc = _Client([limited, _Resp(200, {"id": "1"})])
    assert run(_discord(dc).send("hello")) is True
    assert waits == [1.5] and len(dc.calls) == 2

    waits.clear()
    dc = _Client([limited, limited])
    bot = _discord(dc)
    assert run(bot.send("hello")) is False
    assert waits == [1.5] and len(dc.calls) == 2
    assert "rate limiting" in bot.last_error

    # The header is read when the body does not say.
    waits.clear()
    dc = _Client([_Resp(429, {}, {"retry-after": "2"}), _Resp(200, {"id": "1"})])
    assert run(_discord(dc).send("hello")) is True
    assert waits == [2.0]

    # No stated time: no guess, no retry.
    waits.clear()
    dc = _Client([_Resp(429, {}), _Resp(200, {"id": "1"})])
    assert run(_discord(dc).send("hello")) is False
    assert waits == [] and len(dc.calls) == 1


# ── kalshi-api-6: only our markets wake the resolution pass ─────────────────

def test_a_market_settling_elsewhere_on_kalshi_does_not_wake_the_resolution_pass(monkeypatch):
    """FAILED before: any determined/settled message set ws_resolve_pending.
    Kalshi documents the lifecycle channel as covering every market, with the
    filter we send unsupported, and settles one about every 17 seconds: the
    300-second resolution pass ran on nearly every loop pass."""
    monkeypatch.setattr(service, "_lifecycle_watch", {"KXHELD-1", "KXWATCH-2"})
    monkeypatch.setattr(service.STATE, "ws_resolve_pending", False)

    for msg in ({"event_type": "settled", "market_ticker": "KXSOMEONEELSE-9"},
                {"event_type": "determined", "market_ticker": "KXOTHER-1"},
                {"event_type": "settled"},                      # no ticker
                {"event_type": "activated", "market_ticker": "KXHELD-1"},
                {}, None):
        service._on_ws_lifecycle(msg)
        assert service.STATE.ws_resolve_pending is False, msg

    service._on_ws_lifecycle({"event_type": "determined", "market_ticker": "KXHELD-1"})
    assert service.STATE.ws_resolve_pending is True
    service.STATE.ws_resolve_pending = False
    service._on_ws_lifecycle({"event_type": "settled", "market_ticker": "KXWATCH-2"})
    assert service.STATE.ws_resolve_pending is True


def test_the_watch_set_is_what_the_socket_was_asked_for(monkeypatch):
    import crypto15m
    import kalshi_ws
    import terminal
    asked = {}
    monkeypatch.setattr(kalshi_ws, "is_connected", lambda: True)
    monkeypatch.setattr(kalshi_ws, "set_orderbook_markets", lambda t: None)
    monkeypatch.setattr(kalshi_ws, "set_ticker_markets", lambda t: None)
    monkeypatch.setattr(kalshi_ws, "set_lifecycle_markets",
                        lambda t: asked.update(lifecycle=set(t)))
    monkeypatch.setattr(service, "_ws_held_tickers", lambda: {"KXHELD-1"})
    monkeypatch.setattr(crypto15m, "active_tickers", lambda: {"KXBTC15M-1"})
    monkeypatch.setattr(terminal, "subscribed_tickers", lambda: {"KXWATCH-2", ""})
    monkeypatch.setattr(service, "_lifecycle_watch", set())
    service._subscribe_ws()
    assert service._lifecycle_watch == {"KXHELD-1", "KXBTC15M-1", "KXWATCH-2"}
    assert service._lifecycle_watch == asked["lifecycle"] - {""}


# ── ai-brain-14: no panel forecast on a market that is over ─────────────────

@pytest.mark.parametrize("status,recorded", [
    ("active", True), ("open", True), ("", True),
    ("closed", False), ("settled", False), ("finalized", False),
    ("determined", False), ("Closed", False),
])
def test_the_panel_does_not_record_a_forecast_on_a_market_that_is_over(
        monkeypatch, status, recorded):
    """FAILED before: the Analyse panel put its fair value in the forecast
    ledger whatever the market's status, so a "forecast" made after the
    outcome was knowable was scored like a prediction. The agent path
    (mcp_server._record_forecast) refuses the same four statuses."""
    import ai_analyst
    import forecast_ledger
    import terminal
    calls = []

    async def _detail(ticker, *, authed):
        return {"market": {"ticker": ticker, "status": status, "midCents": 52.0}}
    monkeypatch.setattr(terminal, "market_detail", _detail)
    monkeypatch.setattr(ai_analyst, "analyze", lambda d, c: {
        "model": "m", "fairValueCents": 61, "summary": "s", "verdict": "cheap"})
    monkeypatch.setattr(forecast_ledger, "record", lambda **kw: calls.append(kw) or 41)
    monkeypatch.setattr(service.STATE, "cfg", {})
    res = run(service._h_ai_analyze({"ticker": "KXA-1"}))
    # The analysis is still returned and shown either way.
    assert res["ok"] and res["analysis"]["fairValueCents"] == 61
    assert (len(calls) == 1) is recorded
    assert ("forecastId" in res["analysis"]) is recorded
