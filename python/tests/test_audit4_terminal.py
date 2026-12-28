"""Audit round 5, the Terminal's own reads: closing soon, search, the order
book's age, price history, the settlement check, order direction, the rules'
over-sell guard, refusals, and cross-venue pairing.

Each test says what was wrong ("FAILED before"). Nothing here touches the
network: Kalshi is a stub of `kalshi_api._pub_get` or of one reader.
"""
from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

import crossvenue as cv
import db
import kalshi_api
import kalshi_auth
import kalshi_ws
import terminal


def run(coro):
    return asyncio.run(coro)


def _iso_in(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)) \
        .strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def _clean_terminal(monkeypatch):
    """The terminal keeps a cache, a host gate and the event titles it has
    read for the life of the process. No test may inherit another's."""
    terminal._cache.clear()
    terminal._EVENT_TITLES.clear()
    terminal._public_gate.note_ok()
    monkeypatch.setattr(terminal._public_gate, "_min_gap", 0.0)
    yield
    terminal._cache.clear()
    terminal._EVENT_TITLES.clear()
    terminal._public_gate.note_ok()


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    path = tmp_path / "t.sqlite"
    monkeypatch.setattr(db, "db_path", lambda: path)
    monkeypatch.setattr(kalshi_auth, "get_env", lambda: "paper")
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    c.executescript(db.SCHEMA)
    c.commit()
    yield c
    c.close()


# ── kalshi-api-4: taker_side has a fallback ─────────────────────────────────

def test_public_trades_keep_their_side_when_kalshi_drops_the_old_name(monkeypatch):
    """FAILED before: the four public trade readers returned Kalshi's rows as
    they came, and the scanner and the terminal tape read only `taker_side`,
    which Kalshi has deprecated for `taker_outcome_side`. On the day the old
    name goes every REST print has no side: no whale alert, no flow count."""
    def page():
        return {"cursor": "", "trades": [
            {"trade_id": "a", "ticker": "KXA-1", "taker_outcome_side": "no",
             "taker_book_side": "ask"},
            {"trade_id": "b", "ticker": "KXA-1", "taker_book_side": "bid"},
            {"trade_id": "c", "ticker": "KXA-1", "taker_side": "yes",
             "taker_outcome_side": "yes"},
            {"trade_id": "d", "ticker": "KXA-1"},
        ]}

    async def pub_get(url, params=None):
        assert url == f"{kalshi_api.PUBLIC_BASE}/markets/trades"
        return page()
    monkeypatch.setattr(kalshi_api, "_pub_get", pub_get)

    async def no_client():
        raise AssertionError("no request may leave a test")
    # conftest answers fetch_trades_since with [] unless a test brings its own
    # public client; this one does, so the real reader runs on the stub above.
    monkeypatch.setattr(kalshi_api, "_get_pub_client", no_client)

    for rows in (
        run(kalshi_api.fetch_recent_trades(1000)),
        run(kalshi_api.fetch_trades_page())[0],
        run(kalshi_api.fetch_trades_for_market("KXA-1")),
        run(kalshi_api.fetch_trades_since("KXA-1", 0)),
    ):
        assert [t.get("taker_side") for t in rows] == ["no", "yes", "yes", None]
    # And the terminal's tape row reads it.
    assert terminal._tape_row({"taker_outcome_side": "no"}, "kalshi-rest")["takerSide"] == "no"


# ── kalshi-api-2: closing soon reads past page one ──────────────────────────

class _ClosingKalshi:
    """GET /markets as Kalshi answers it with a close-time window: sorted by
    close time LATEST first, a thousand to a page, with a cursor."""

    def __init__(self, markets):
        self.markets = sorted(markets, key=lambda m: m["close_time"], reverse=True)
        self.calls: list[dict] = []

    async def pub_get(self, url, params=None):
        if url == f"{kalshi_api.PUBLIC_BASE}/markets/trades":
            return {"trades": []}        # nothing printing: no games to add
        assert url == f"{kalshi_api.PUBLIC_BASE}/markets"
        p = dict(params or {})
        self.calls.append(p)

        def ts(m):
            return datetime.fromisoformat(
                m["close_time"].replace("Z", "+00:00")).timestamp()
        rows = [m for m in self.markets
                if ts(m) <= p["max_close_ts"] and ts(m) >= p.get("min_close_ts", 0)]
        if p.get("mve_filter") == "exclude":
            rows = [m for m in rows if not m["ticker"].startswith("KXMVE")]
        start = int(p.get("cursor") or 0)
        limit = int(p.get("limit") or 100)
        chunk = rows[start:start + limit]
        nxt = str(start + limit) if start + limit < len(rows) else ""
        return {"markets": chunk, "cursor": nxt}


def _mk(ticker, event, close_in_sec, **extra):
    return {"ticker": ticker, "event_ticker": event, "status": "active",
            "title": ticker, "close_time": _iso_in(close_in_sec),
            "yes_bid_dollars": "0.4000", "yes_ask_dollars": "0.4200",
            "volume_fp": "50.00", **extra}


def test_closing_soon_shows_the_markets_that_close_next(monkeypatch):
    """FAILED before: the column asked for the next six hours and read page 1.
    Kalshi sorts that list latest first, so with more than a thousand markets
    in the window page 1 was the far end of it and the markets closing in the
    next minutes (hourly and 15-minute crypto) were never fetched."""
    far = [_mk(f"KXFAR-{i}-T", f"KXFAR-{i}", 5 * 3600 + i) for i in range(1000)]
    ladder = [_mk(f"KXLAD-1-T{i}", "KXLAD-1", 40 * 60) for i in range(1200)]
    combos = [_mk(f"KXMVE-{i}", f"KXMVE-{i}", 8 * 60) for i in range(50)]
    soon = [_mk(f"KXSOON{i}-1-T", f"KXSOON{i}-1", 6 * 60 + 60 * i) for i in range(5)]
    k = _ClosingKalshi(far + ladder + combos + soon)
    monkeypatch.setattr(kalshi_api, "_pub_get", k.pub_get)

    out = run(terminal._closing(8))
    got = [r["ticker"] for r in out["rows"]]
    assert got[:5] == [f"KXSOON{i}-1-T" for i in range(5)], got
    # Then the ladder closing at 40 minutes, three rungs of it, never the
    # markets five hours out.
    assert all(t.startswith("KXLAD-1-") for t in got[5:]) and len(got) == 8
    assert not any(t.startswith("KXMVE") for t in got)
    assert all(c.get("mve_filter") == "exclude" for c in k.calls)
    # The ladder's step held 1,200 markets: its second page was read.
    assert any(c.get("cursor") for c in k.calls)
    assert out["truncated"] is False
    assert "next 1h" in out["note"]


# ── a game ends days before its stated close ────────────────────────────────

def _game(ticker, event, end_in_sec, close_in_sec=2 * 86400, **extra):
    """A game market as Kalshi lists it: may close early, expected to end
    hours after it starts, stated close days later."""
    return _mk(ticker, event, close_in_sec, can_close_early=True,
               expected_expiration_time=_iso_in(end_in_sec), **extra)


def test_a_game_ends_at_its_expected_end_not_its_stated_close():
    """FAILED before: KXNBAGAME-26DEC25PHILAL, played that night, closed on
    paper two days later (read 2026-12-25). The app knew the close alone and
    said "2d"."""
    r = terminal.market_row(_game("KXNBAGAME-26DEC25PHILAL-PHI", "KXNBAGAME-26DEC25PHILAL", 3 * 3600))
    assert r["endsBeforeClose"] is True
    assert 179 <= r["minutesToEnd"] <= 180 and 2879 <= r["minutesToClose"] <= 2880
    assert r["endsAt"] != r["closeTime"] and r["endsAt"].endswith("Z")
    # Trading is open until the close: order checks still read that.
    assert terminal.mins_to_end(r) == r["minutesToEnd"]


def test_the_expected_time_is_used_only_when_it_comes_first():
    # A temperature or 15-minute market stops trading at its close and is
    # expected to SETTLE after it.
    later = terminal.market_row(_mk("KXHIGHNY-26DEC26-T51", "KXHIGHNY-26DEC26", 30 * 3600,
                                    can_close_early=True, expected_expiration_time=_iso_in(45 * 3600)))
    assert later["endsBeforeClose"] is False and later["minutesToEnd"] == later["minutesToClose"]
    assert later["endsAt"] == later["closeTime"]
    # Kalshi does not close this one early: its close is its end.
    fixed = terminal.market_row(_mk("KXFIX-1-T", "KXFIX-1", 30 * 3600, can_close_early=False,
                                    expected_expiration_time=_iso_in(3600)))
    assert fixed["endsBeforeClose"] is False and fixed["minutesToEnd"] == fixed["minutesToClose"]
    # Nothing said: as it was, and a row with no close has no end either.
    plain = terminal.market_row(_mk("KXPLAIN-1-T", "KXPLAIN-1", 600))
    assert plain["endsBeforeClose"] is False and plain["minutesToEnd"] == plain["minutesToClose"]
    none = terminal.market_row({"ticker": "KXNONE-1-T", "status": "active"})
    assert none["minutesToEnd"] is None and none["endsAt"] is None and none["endsBeforeClose"] is False


def test_a_game_running_late_ends_any_moment_and_a_postponed_one_goes_by_its_close():
    late = terminal.market_row(_game("KXLATE-1-A", "KXLATE-1", -30 * 60))
    assert late["endsBeforeClose"] is True and late["minutesToEnd"] == 0.0
    postponed = terminal.market_row(_game("KXPP-1-A", "KXPP-1", -13 * 3600))
    assert postponed["endsBeforeClose"] is False
    assert postponed["minutesToEnd"] == postponed["minutesToClose"] > 2000
    # Closed is closed, whatever was expected.
    closed = terminal.market_row(_game("KXDONE-1-A", "KXDONE-1", -3 * 3600, close_in_sec=-60))
    assert closed["minutesToEnd"] == closed["minutesToClose"] < 0


class _TapeKalshi(_ClosingKalshi):
    """The same, with a trade tape and the lookup of markets by ticker."""

    def __init__(self, markets, tape, by_ticker):
        super().__init__(markets)
        self.tape, self.by_ticker, self.lookups = tape, by_ticker, []

    async def pub_get(self, url, params=None):
        if url == f"{kalshi_api.PUBLIC_BASE}/markets/trades":
            return None if self.tape is None else {"trades": [{"ticker": t} for t in self.tape]}
        if (params or {}).get("tickers"):
            want = str(params["tickers"]).split(",")
            self.lookups.append(want)
            return {"markets": [self.by_ticker[t] for t in want if t in self.by_ticker], "cursor": ""}
        return await super().pub_get(url, params)


def test_ending_soon_shows_tonights_game(monkeypatch):
    """FAILED before: the column is a query by stated close, so a game ending
    in twenty minutes (close in two days) was not in it at any step. On
    2026-12-25, 127 of the 150 busiest markets on the tape were such games."""
    game = _game("KXNBAGAME-1-PHI", "KXNBAGAME-1", 20 * 60)
    far_game = _game("KXNBAGAME-2-BOS", "KXNBAGAME-2", 30 * 3600)
    soon = [_mk(f"KXSOON{i}-1-T", f"KXSOON{i}-1", 10 * 60 + 60 * i) for i in range(2)]
    later = [_mk(f"KXLATER{i}-1-T", f"KXLATER{i}-1", 40 * 60 + 60 * i) for i in range(4)]
    tape = ["KXNBAGAME-1-PHI"] * 3 + ["KXNBAGAME-2-BOS", "KXSOON0-1-T", "KXMVE-COMBO-1"]
    k = _TapeKalshi(soon + later, tape,
                    {m["ticker"]: m for m in (game, far_game, soon[0])})
    monkeypatch.setattr(kalshi_api, "_pub_get", k.pub_get)

    out = run(terminal._closing(4))
    got = [r["ticker"] for r in out["rows"]]
    # In the order they are over: two markets, then the game, then the rest.
    assert got == ["KXSOON0-1-T", "KXSOON1-1-T", "KXNBAGAME-1-PHI", "KXLATER0-1-T"], got
    assert "expected to finish" in out["note"] and "missing" not in out["note"]
    row = out["rows"][2]
    assert row["endsBeforeClose"] is True and row["minutesToClose"] > 2000
    # One lookup for the tape's markets, combos left out, busiest first.
    assert k.lookups == [["KXNBAGAME-1-PHI", "KXNBAGAME-2-BOS", "KXSOON0-1-T"]]


def test_ending_soon_without_the_tape_says_games_are_missing(monkeypatch):
    soon = [_mk(f"KXSOON{i}-1-T", f"KXSOON{i}-1", 5 * 60 + i) for i in range(6)]
    k = _TapeKalshi(soon, None, {})
    monkeypatch.setattr(kalshi_api, "_pub_get", k.pub_get)
    out = run(terminal._closing(4))
    assert len(out["rows"]) == 4                       # the column itself is whole
    assert "games expected to finish soon are missing" in out["note"]


def test_ends_within_six_hours_finds_the_game_and_ranks_it_by_its_end():
    game = terminal.market_row(_game("KXNBAGAME-1-PHI", "KXNBAGAME-1", 3 * 3600))
    week = terminal.market_row(_mk("KXWEEK-1-T", "KXWEEK-1", 7 * 86400))
    hour = terminal.market_row(_mk("KXHOUR-1-T", "KXHOUR-1", 3600))
    kept, skipped, _ = terminal.apply_filters([game, week, hour], {"maxHoursToClose": 6})
    assert [r["ticker"] for r in kept] == ["KXNBAGAME-1-PHI", "KXHOUR-1-T"] and skipped == 0
    ranked, _, _ = terminal._rank([game, week, hour], "closing", 10)
    assert [r["ticker"] for r in ranked] == ["KXHOUR-1-T", "KXNBAGAME-1-PHI", "KXWEEK-1-T"]


def test_an_agents_time_rule_goes_by_the_expected_end():
    """FAILED before: the Sports agent ("within 48h") refused every game,
    because a game's stated close is days after it is played."""
    import mcp_agents
    import mcp_server
    sam = {"name": "Sports Sam", "rules": {"maxHoursToClose": 48}}
    game = terminal.market_row(_game("KXNBAGAME-1-PHI", "KXNBAGAME-1", 3 * 3600, close_in_sec=6 * 86400))
    left = mcp_server._time_left(game)
    assert left["by_expected_end"] is True and 2.9 < left["hours_left"] <= 3.0
    assert mcp_agents.entry_blockers(sam, side="yes", price_cents=50, category=None, **left) == []
    # Stricter the other way: a game about to end is not "at least a day out".
    out = mcp_agents.entry_blockers({"name": "Sam", "rules": {"minHoursToClose": 24}},
                                    side="yes", price_cents=50, category=None, **left)
    assert out and "is expected to end in 3.0h" in out[0]
    # A market that is not a game is checked on its close, as before.
    week = terminal.market_row(_mk("KXWEEK-1-T", "KXWEEK-1", 6 * 86400))
    left = mcp_server._time_left(week)
    assert left["by_expected_end"] is False
    out = mcp_agents.entry_blockers(sam, side="yes", price_cents=50, category=None, **left)
    assert out and "closes in 6.0 days" in out[0]
    assert "endsAt" in mcp_server._compact(game) and "minutesToEnd" in mcp_server._compact(game)


def test_the_ai_and_the_phone_are_told_when_a_game_ends(monkeypatch):
    import ai_analyst
    import remote
    game = terminal.market_row(_game("KXNBAGAME-1-PHI", "KXNBAGAME-1", 3 * 3600))
    text = ai_analyst._market_line(game)
    assert "expected to end" in text and "only the latest it can run to" in text
    plain = terminal.market_row(_mk("KXPLAIN-1-T", "KXPLAIN-1", 3 * 3600))
    assert "expected to end" not in ai_analyst._market_line(plain)

    async def detail(ticker, authed=False):
        return {"market": {"KXNBAGAME-1-PHI": game, "KXPLAIN-1-T": plain}[ticker],
                "risk": {"score": None, "resolvedCount": 0, "totalCount": 0}}
    monkeypatch.setattr(terminal, "market_detail", detail)
    assert "Expected to end in 3.0h" in run(remote._quote(["KXNBAGAME-1-PHI"]))
    said = run(remote._quote(["KXPLAIN-1-T"]))
    assert "Closes in 3.0h" in said and "Expected" not in said


def test_closing_soon_stops_at_the_first_step_that_fills_the_column(monkeypatch):
    soon = [_mk(f"KXSOON{i}-1-T", f"KXSOON{i}-1", 5 * 60 + i) for i in range(6)]
    far = [_mk(f"KXFAR-{i}-T", f"KXFAR-{i}", 3 * 3600) for i in range(30)]
    k = _ClosingKalshi(soon + far)
    monkeypatch.setattr(kalshi_api, "_pub_get", k.pub_get)
    out = run(terminal._closing(4))
    assert len(out["rows"]) == 4 and len(k.calls) == 1
    assert "next 15 minutes" in out["note"]


def test_a_closing_step_too_big_to_read_says_so(monkeypatch):
    """A step that still has pages left after the bound is told, not passed
    off as the whole window."""
    monkeypatch.setattr(terminal, "CLOSING_MAX_PAGES", 2)
    monkeypatch.setattr(terminal, "CLOSING_STEPS_SEC", (3600,))
    ladder = [_mk(f"KXLAD-1-T{i}", "KXLAD-1", 40 * 60) for i in range(2500)]
    k = _ClosingKalshi(ladder)
    monkeypatch.setattr(kalshi_api, "_pub_get", k.pub_get)
    out = run(terminal._closing(60))
    assert out["truncated"] is True and len(k.calls) == 2
    assert "some are missing" in out["note"]


def test_the_closing_query_that_does_not_answer_is_an_error_not_an_empty_list(monkeypatch):
    async def dead(url, params=None):
        return None
    monkeypatch.setattr(kalshi_api, "_pub_get", dead)
    with pytest.raises(RuntimeError, match="did not answer"):
        run(terminal._closing(10))


# ── kalshi-api-3: order direction, and the over-sell guard ──────────────────

NEW_ONLY_SELL_YES = {      # a resting SELL of YES at 30c, new fields only
    "order_id": "o-new", "ticker": "KXA-1", "status": "resting",
    "outcome_side": "no", "book_side": "ask",
    "yes_price_dollars": "0.3000", "no_price_dollars": "0.7000",
    "initial_count_fp": "10.00", "remaining_count_fp": "10.00",
}
OLD_ONLY_SELL_YES = {
    "order_id": "o-old", "ticker": "KXA-1", "status": "resting",
    "side": "yes", "action": "sell",
    "yes_price_dollars": "0.3000", "no_price_dollars": "0.7000",
    "initial_count_fp": "10.00", "remaining_count_fp": "10.00",
}
NEITHER = {
    "order_id": "o-none", "ticker": "KXA-1", "status": "resting",
    "yes_price_dollars": "0.3000", "no_price_dollars": "0.7000",
    "initial_count_fp": "10.00", "remaining_count_fp": "10.00",
}


def test_order_direction_reads_the_new_fields_and_never_guesses():
    """FAILED before: there was no such reading. terminal._order_row took the
    deprecated `side` and `action` and defaulted a missing one to "buy yes"."""
    d = kalshi_api.order_direction
    assert d(OLD_ONLY_SELL_YES) == {"side": "yes", "action": "sell", "outcome": "no"}
    assert d({"side": "no", "action": "buy"}) == {"side": "no", "action": "buy", "outcome": "no"}
    assert d({"side": "no", "action": "sell"}) == \
        {"side": "no", "action": "sell", "outcome": "yes"}
    # New fields only: the outcome is known, buy or sell is not (Kalshi: "buy-no
    # and sell-yes produce 'no'"), so neither is the contract.
    assert d(NEW_ONLY_SELL_YES) == {"side": None, "action": None, "outcome": "no"}
    assert d({"book_side": "bid"}) == {"side": None, "action": None, "outcome": "yes"}
    assert d(NEITHER) == {"side": None, "action": None, "outcome": None}
    assert d(None) == {"side": None, "action": None, "outcome": None}
    # Both: the outcome decides the contract, as it does for fills, whose
    # deprecated `side` follows the outcome (a sell of YES came back side=no).
    assert d({"action": "sell", "side": "no", "outcome_side": "no"}) == \
        {"side": "yes", "action": "sell", "outcome": "no"}
    assert d({"action": "buy", "side": "yes", "outcome_side": "yes", "book_side": "bid"}) == \
        {"side": "yes", "action": "buy", "outcome": "yes"}


def test_a_resting_order_without_the_old_fields_is_not_listed_as_buy_yes():
    """FAILED before: a resting SELL of YES at 30c carrying only the new
    fields listed as {'side': 'yes', 'action': 'buy'}."""
    row = terminal._order_row(NEW_ONLY_SELL_YES)
    assert row["action"] == "unknown"
    assert (row["side"], row["outcome"], row["priceCents"]) == ("no", "no", 70.0)
    assert row["remaining"] == 10

    old = terminal._order_row(OLD_ONLY_SELL_YES)
    assert (old["side"], old["action"], old["outcome"], old["priceCents"]) == \
        ("yes", "sell", "no", 30.0)

    none = terminal._order_row(NEITHER)
    assert (none["side"], none["action"], none["outcome"]) == ("unknown", "unknown", None)
    assert none["priceCents"] is None      # no side, so no price of a side


def _stop_with_resting(monkeypatch, resting: list, held: int = 10):
    """Arm a stop on 10 held YES, trigger it, and return (sell requests, rule)."""
    terminal.create_rule({"kind": "stop", "ticker": "KXA-1", "side": "yes",
                          "thresholdCents": 40})

    async def fake_book(t):
        return {"yesBid": 35.0, "yesAsk": 37.0, "source": "kalshi-ws"}

    async def fake_portfolio(authed):
        return {"positions": [{"ticker": "KXA-1", "side": "yes", "contracts": held}]}

    async def fetch_orders(**kw):
        return [dict(o) for o in resting]
    sent: list = []

    async def fake_submit(req, *, cfg, authed, scope=None):
        sent.append(req)
        return {"ok": True, "message": "sold", "orderId": "ord-1"}
    monkeypatch.setattr(terminal, "book", fake_book)
    monkeypatch.setattr(terminal, "portfolio", fake_portfolio)
    monkeypatch.setattr(kalshi_api, "fetch_orders", fetch_orders)
    monkeypatch.setattr(terminal, "submit", fake_submit)
    run(terminal.evaluate_rules({}, authed=True))
    return sent, terminal.list_rules()["rules"][0]


def test_a_resting_sell_with_only_the_new_fields_blocks_a_second_sell(conn, monkeypatch):
    """FAILED before: the guard skipped every resting order whose `action` was
    not literally "sell". With the deprecated field gone the 10 contracts
    already resting as a sell were invisible, and the stop sold 10 more: 20
    sold against 10 held."""
    sent, rule = _stop_with_resting(monkeypatch, [NEW_ONLY_SELL_YES])
    assert sent == []
    assert rule["status"] == "armed"
    assert "did not label as a buy or a sell" in rule["lastError"]


def test_a_resting_order_with_no_direction_at_all_blocks_a_sell(conn, monkeypatch):
    sent, rule = _stop_with_resting(monkeypatch, [NEITHER])
    assert sent == [] and rule["status"] == "armed"
    assert "did not label as a buy or a sell" in rule["lastError"]


def test_a_resting_sell_with_only_the_old_fields_still_blocks(conn, monkeypatch):
    sent, rule = _stop_with_resting(monkeypatch, [OLD_ONLY_SELL_YES])
    assert sent == [] and rule["status"] == "armed"
    assert "did not label" not in rule["lastError"]


def test_orders_that_cannot_take_from_the_position_do_not_block_the_stop(conn, monkeypatch):
    """The guard must not turn every resting order into a reason to hold a
    stop back: a labelled buy, and an order long YES (which cannot take
    contracts off a YES position), leave all 10 free. An unlabelled order
    counts only for what it could take."""
    long_yes = {**NEW_ONLY_SELL_YES, "outcome_side": "yes", "book_side": "bid"}
    old_buy = {**OLD_ONLY_SELL_YES, "action": "buy"}
    other_market = {**NEW_ONLY_SELL_YES, "ticker": "KXB-2"}
    part = {**NEW_ONLY_SELL_YES, "remaining_count_fp": "4.00"}
    sent, rule = _stop_with_resting(
        monkeypatch, [long_yes, old_buy, other_market, part])
    assert len(sent) == 1 and sent[0]["count"] == 6
    assert sent[0]["action"] == "sell" and sent[0]["side"] == "yes"
    assert rule["status"] == "triggered"


# ── dogfood-5: the settlement check ─────────────────────────────────────────

def _delay_check(market: dict) -> dict:
    risk = terminal.resolution_risk(ticker="X", market=market, series=None)
    return next(c for c in risk["checks"] if c["id"] == "settlement_delay")


def test_a_15_minute_market_is_not_said_to_lock_capital_for_a_week():
    """FAILED before: the check read `expiration_time`, which the market
    record no longer has, and fell back to latest_expiration_time, Kalshi's
    outer limit. Every 15-minute crypto market got "[warn] Capital is locked
    for about 7 days after close" while it settled six seconds after it."""
    c = _delay_check({
        "close_time": "2026-12-25T09:45:00Z",
        "expected_expiration_time": "2026-12-25T09:50:00Z",
        "latest_expiration_time": "2027-01-01T09:45:00Z",
        "settlement_timer_seconds": 1,
    })
    assert c["verdict"] == "pass"
    assert "within 5 minutes of close" in c["detail"]
    assert "locked for about 7 days" not in c["detail"]
    assert "outer limit is 7 days after close" in c["detail"]


def test_a_game_expected_to_end_before_its_stated_close_waits_only_for_the_timer():
    c = _delay_check({
        "close_time": "2026-12-27T18:00:00Z",
        "expected_expiration_time": "2026-12-25T21:00:00Z",
        "latest_expiration_time": "2026-12-27T18:00:00Z",
        "settlement_timer_seconds": 60,
    })
    assert c["verdict"] == "pass" and "within 1 minute of close" in c["detail"]
    assert "outer limit" not in c["detail"]


def test_a_long_expected_wait_is_still_a_warning():
    c = _delay_check({
        "close_time": "2026-12-25T00:00:00Z",
        "expected_expiration_time": "2026-12-28T00:00:00Z",
        "latest_expiration_time": "2026-12-28T00:00:00Z",
    })
    assert c["verdict"] == "warn" and "about 3 days after close" in c["detail"]


def test_with_only_the_outer_limit_the_check_says_it_is_a_limit():
    c = _delay_check({"close_time": "2026-12-25T09:45:00Z",
                      "latest_expiration_time": "2027-01-01T09:45:00Z"})
    assert c["verdict"] == "warn"
    assert "no expected settlement time" in c["detail"]
    assert "outer limit of 7 days" in c["detail"]
    assert _delay_check({"close_time": "2026-12-25T09:45:00Z"})["verdict"] == "unknown"


# ── dogfood-8 / ai-brain-7: a REST book has an age, not a STALE flag ────────

def test_a_rest_book_read_this_second_is_not_stale(monkeypatch):
    """FAILED before: every fresh REST read came back stale=True with a note
    about the websocket book that "subscribes a moment after you open the
    page". Paper never has the websocket, so every book an agent or the
    analyst read there was printed as STALE, while the same book from the
    cache a moment later said stale=False."""
    monkeypatch.setattr(kalshi_ws, "orderbook", lambda t: None)
    reads: list = []

    async def get_orderbook(ticker):
        reads.append(ticker)
        return {"yes": [[40, 10]], "no": [[58, 7]]}
    monkeypatch.setattr(kalshi_api, "get_orderbook", get_orderbook)

    fresh = run(terminal.book("KXA-1"))
    assert fresh["source"] == "kalshi-rest"
    assert fresh["stale"] is False and fresh["ageSec"] == 0.0
    assert fresh["note"] == "REST snapshot, read just now."
    assert "page" not in fresh["note"] and "websocket" not in fresh["note"]

    cached = run(terminal.book("KXA-1"))
    assert reads == ["KXA-1"]                      # served from the cache
    assert cached["source"] == "kalshi-cache"
    assert cached["stale"] is False                # the same rule as fresh
    assert 0.0 <= cached["ageSec"] <= terminal.BOOK_TTL
    assert cached["note"].startswith("REST snapshot, read ")
    assert (cached["yesBid"], cached["yesAsk"]) == (40.0, 42.0)


def test_the_live_websocket_book_has_no_age(monkeypatch):
    monkeypatch.setattr(kalshi_ws, "orderbook",
                        lambda t: {"yes": [[40, 10]], "no": [[58, 7]]})
    b = run(terminal.book("KXA-1"))
    assert b["source"] == "kalshi-ws" and b["stale"] is False
    assert b["ageSec"] is None and b["note"] is None


# ── dogfood-13: price history includes the period in progress ───────────────

def test_price_history_asks_past_now_and_marks_the_period_in_progress(monkeypatch):
    """FAILED before: candles were asked up to "now". A candle is stamped
    with the END of its period, so the period in progress was left out (the
    daily view of a game stopped the morning before it), and nothing said
    that a candle's time is its period's end."""
    asked: dict = {}
    now = int(time.time())
    hour_end = (now // 3600 + 1) * 3600           # the hour now in progress

    async def fetch_candlesticks(*, ticker, series_ticker, start_ts, end_ts,
                                 period_interval):
        asked.update(start_ts=start_ts, end_ts=end_ts, interval=period_interval)
        raw = [
            {"end_period_ts": hour_end - 7200,
             "price": {"close_dollars": "0.4100"}, "volume_fp": "5.00"},
            # Nobody traded in this hour: it must stay null.
            {"end_period_ts": hour_end - 3600, "price": {},
             "yes_bid": {"close_dollars": "0.4000"}, "volume_fp": "0.00"},
            {"end_period_ts": hour_end,
             "price": {"close_dollars": "0.4400"}, "volume_fp": "9.00"},
        ]
        return [c for c in raw if start_ts <= c["end_period_ts"] <= end_ts]
    monkeypatch.setattr(kalshi_api, "fetch_candlesticks", fetch_candlesticks)

    out = run(terminal.candles("KXA-1", interval_min=60, lookback_min=72 * 60))
    assert asked["end_ts"] >= now + 3600 and asked["interval"] == 60
    assert asked["start_ts"] <= now - 72 * 3600 + 5
    rows = out["candles"]
    assert [c["ts"] for c in rows] == [hour_end - 7200, hour_end - 3600, hour_end]
    assert rows[-1]["close"] == 44.0 and rows[-1].get("partial") is True
    assert "partial" not in rows[0] and "partial" not in rows[1]
    # A no-trade period is a gap, never the last price carried forward.
    assert rows[1]["close"] is None and rows[1]["yesBidClose"] == 40.0
    assert out["emptyPeriods"] == 1
    assert out["tsIs"] == "period-end"
    assert "END of its period" in out["note"]
    assert "still in progress" in out["note"]
    assert "1 of 3 periods had no trades" in out["note"]


def test_a_history_with_no_candles_keeps_its_own_note(monkeypatch):
    async def none_yet(**kw):
        return []
    monkeypatch.setattr(kalshi_api, "fetch_candlesticks", none_yet)
    out = run(terminal.candles("KXA-1", interval_min=60, lookback_min=120))
    assert out["candles"] == [] and "no 60m candles" in out["note"]
    assert "END of its period" not in out["note"]


# ── dogfood-4: search ───────────────────────────────────────────────────────

NFL_EVENT = {
    "event_ticker": "KXNFLGAME-26DEC25GBCHI", "series_ticker": "KXNFLGAME",
    "title": "Green Bay vs Chicago", "category": "Sports",
    "markets": [
        {"ticker": "KXNFLGAME-26DEC25GBCHI-CHI", "title": "Chicago wins",
         "yes_sub_title": "Chicago", "status": "active",
         "event_ticker": "KXNFLGAME-26DEC25GBCHI",
         "yes_bid_dollars": "0.6200", "yes_ask_dollars": "0.6300",
         "volume_24h_fp": "791898.69"},
        {"ticker": "KXNFLGAME-26DEC25GBCHI-GB", "title": "Green Bay wins",
         "yes_sub_title": "Green Bay", "status": "active",
         "event_ticker": "KXNFLGAME-26DEC25GBCHI",
         "yes_bid_dollars": "0.3700", "yes_ask_dollars": "0.3800",
         "volume_24h_fp": "500000.00"},
        # Settled legs of an event are not open markets.
        {"ticker": "KXNFLGAME-26DEC25GBCHI-OLD", "title": "Chicago wins (old)",
         "status": "finalized", "event_ticker": "KXNFLGAME-26DEC25GBCHI"},
    ],
}
BTC_EVENT = {
    "event_ticker": "KXBTC15M-26DEC250545", "series_ticker": "KXBTC15M",
    "title": "BTC 15 min · $50,473.55 target", "category": "Crypto",
    "markets": [
        {"ticker": "KXBTC15M-26DEC250545-45", "status": "active",
         "title": "BTC price up in next 15 mins?",
         "event_ticker": "KXBTC15M-26DEC250545",
         "yes_bid_dollars": "0.4400", "yes_ask_dollars": "0.4500",
         "volume_24h_fp": "90000.00"},
    ],
}
FED_EVENT = {
    "event_ticker": "KXFED-27JAN", "series_ticker": "KXFED",
    "title": "Fed funds rate after Jan 2027 meeting?", "category": "Economics",
    "markets": [
        {"ticker": "KXFED-27JAN-T3.50", "status": "active",
         "title": "Will the upper bound of the federal funds rate be above 3.50%?",
         "event_ticker": "KXFED-27JAN",
         "yes_bid_dollars": "0.2000", "yes_ask_dollars": "0.2200",
         "volume_24h_fp": "1200.00"},
    ],
}


class _SearchKalshi:
    """What search can reach: a cut sweep that holds only city futures, the
    public tape, and Kalshi's events by ticker or by series."""

    def __init__(self, monkeypatch, tape_ok=True):
        self.calls: list[tuple] = []
        self.tape_ok = tape_ok
        city = [terminal.market_row(
            {"ticker": f"KXCITYCHAMPS-27-CHI{i}", "title": "Chicago wins a title in 2027?",
             "status": "active", "volume_24h_fp": f"{10 + i}.00",
             "yes_bid_dollars": "0.0500", "yes_ask_dollars": "0.0700"},
            ctx={"category": "Sports", "eventTicker": "KXCITYCHAMPS-27",
                 "eventTitle": "City with the most titles in 2027?"}) for i in range(3)]

        async def sweep(refresh=False):
            return {"markets": city, "eventCount": 1, "categories": ["Sports"],
                    "truncated": True, "fetchedAt": "now", "ageSec": 0.0}

        async def fetch_market(ticker):
            self.calls.append(("market", ticker))
            return None

        async def fetch_recent_trades(limit=1000):
            self.calls.append(("tape", limit))
            if not self.tape_ok:
                return None
            return [
                {"ticker": "KXNFLGAME-26DEC25GBCHI-CHI", "count_fp": "900.00",
                 "yes_price_dollars": "0.6300"},
                {"ticker": "KXBTC15M-26DEC250545-45", "count_fp": "300.00",
                 "yes_price_dollars": "0.4500"},
                {"ticker": "KXMVECROSS-1-2", "count_fp": "5000.00",
                 "yes_price_dollars": "0.5000"},
            ]

        async def fetch_events(status="open", limit=200, cursor="",
                               with_nested_markets=False, *, series_ticker="",
                               event_tickers=None):
            self.calls.append(("events", series_ticker, tuple(event_tickers or ())))
            assert status == "open" and with_nested_markets is True
            if event_tickers:
                known = {e["event_ticker"]: e for e in (NFL_EVENT, BTC_EVENT)}
                return [known[t] for t in event_tickers if t in known], ""
            return ({"KXFED": [FED_EVENT], "KXBTC15M": [BTC_EVENT],
                     "KXNFLGAME": [NFL_EVENT], "KXHIGHCHI": [TEMP_CHI_EVENT],
                     "KXHIGHNY": [TEMP_NY_EVENT]}.get(series_ticker, []), "")

        async def fetch_search_tags():
            self.calls.append(("tags",))
            return {"Climate and Weather": ["Daily temperature", "Rain"],
                    "Sports": ["Football", "Basketball"], "Economics": ["Fed"]}

        async def fetch_series_tagged(tag):
            self.calls.append(("tagged", tag))
            return {"Daily temperature": [
                {"ticker": "KXHIGHNY", "title": "Highest temperature in NYC",
                 "volume_fp": "900.00"},
                {"ticker": "KXHIGHCHI", "title": "Highest temperature in Chicago",
                 "volume_fp": "500.00"},
                {"ticker": "KXHIGHAUS", "title": "Highest temperature in Austin",
                 "volume_fp": "400.00"},
                {"ticker": "KXHIGHDEN", "title": "Highest temperature in Denver",
                 "volume_fp": "300.00"},
            ], "Football": [
                {"ticker": "KXNFLGAME", "title": "Pro Football Game", "volume_fp": "9000.00"},
            ]}.get(tag, [])

        monkeypatch.setattr(kalshi_api, "fetch_search_tags", fetch_search_tags)
        monkeypatch.setattr(kalshi_api, "fetch_series_tagged", fetch_series_tagged)
        monkeypatch.setattr(terminal, "_sweep", sweep)
        monkeypatch.setattr(kalshi_api, "fetch_market", fetch_market)
        monkeypatch.setattr(kalshi_api, "fetch_recent_trades", fetch_recent_trades)
        monkeypatch.setattr(kalshi_api, "fetch_events", fetch_events)


def _tickers(res: dict) -> list[str]:
    return [r["ticker"] for r in res["rows"]]


def _temp_event(series: str, city: str, vol: str) -> dict:
    return {
        "event_ticker": f"{series}-26DEC26", "series_ticker": series,
        "category": "Climate and Weather",
        "title": f"Highest temperature in {city} on Dec 26, 2026?",
        "markets": [{"ticker": f"{series}-26DEC26-B41.5", "status": "active",
                     "title": "Will the maximum temperature be 41-42 on Dec 26, 2026?",
                     "volume_24h_fp": vol, "yes_bid_dollars": "0.3000",
                     "yes_ask_dollars": "0.3300"}],
    }


TEMP_CHI_EVENT = _temp_event("KXHIGHCHI", "Chicago", "120.00")
TEMP_NY_EVENT = _temp_event("KXHIGHNY", "New York City", "700.00")


def test_a_plain_word_finds_the_series_kalshi_files_under_it(monkeypatch):
    """FAILED before: an agent searched "temperature" and got nothing
    (2026-12-26). The daily temperature markets are in neither the sweep nor
    the top of the tape, and the word guessed a series KXTEMPERATURE that
    Kalshi does not have. "weather" found energy futures, "nasdaq" nothing."""
    k = _SearchKalshi(monkeypatch)
    res = run(terminal.search("temperature"))
    assert _tickers(res) == ["KXHIGHNY-26DEC26-B41.5", "KXHIGHCHI-26DEC26-B41.5"]
    # Four series are filed there and three were read: the answer says which.
    assert "4 series" in res["note"] and "KXHIGHNY" in res["note"]
    assert ("tagged", "Daily temperature") in k.calls
    # A plural, and a word people use for a tag Kalshi names another way.
    assert _tickers(run(terminal.search("temperatures")))[0] == "KXHIGHNY-26DEC26-B41.5"
    assert _tickers(run(terminal.search("weather")))[0] == "KXHIGHNY-26DEC26-B41.5"
    # The other word picks the series inside the tag, and still has to be in
    # the market's own text.
    assert _tickers(run(terminal.search("temperature chicago"))) == [
        "KXHIGHCHI-26DEC26-B41.5"]
    # A game's own text never says "football": the tag's word stands for it.
    assert _tickers(run(terminal.search("football")))[:2] == [
        "KXNFLGAME-26DEC25GBCHI-CHI", "KXNFLGAME-26DEC25GBCHI-GB"]
    assert _tickers(run(terminal.search("football chicago")))[0] == "KXNFLGAME-26DEC25GBCHI-CHI"


def test_a_search_that_finds_nothing_names_the_word_that_failed(monkeypatch):
    _SearchKalshi(monkeypatch)
    res = run(terminal.search("Chicago zebra"))
    assert res["rows"] == []
    assert "'zebra'" in res["note"] and "'chicago'" not in res["note"]
    assert "one plain word" in res["note"]


def test_the_tag_readers_only_ever_send_kalshis_own_tag(monkeypatch):
    seen: list = []

    async def pub_get(url, params=None):
        seen.append((url, dict(params or {})))
        return {"series": []}
    monkeypatch.setattr(kalshi_api, "_pub_get", pub_get)
    run(kalshi_api.fetch_series_tagged("Fed/../x?host=evil.example&a=1"))
    url, params = seen[0]
    assert url == f"{kalshi_api.PUBLIC_BASE}/series"
    assert params["tags"] == "Fedxhostevilexample&a1"
    assert not set(params["tags"]) & set("/:?=#.")
    # And search hands it a tag from Kalshi's list, never the query's words.
    k = _SearchKalshi(monkeypatch)
    run(terminal.search("weather http://evil.example/football?x=1"))
    assert [c[1] for c in k.calls if c[0] == "tagged"] == ["Daily temperature", "Rain"]


def test_search_finds_the_markets_people_actually_look_for(monkeypatch):
    """FAILED before: search tested the whole query as one substring of each
    row of a sweep cut at 12 pages. That sweep held no 15-minute crypto market
    and no NFL game, so "BTC price up", "Chicago Green Bay", "Green Bay",
    "Fed rate" and "KXBTC15M" all returned nothing."""
    _SearchKalshi(monkeypatch)
    # Words in any order, and the event's title counts: the market itself is
    # only called "Chicago wins".
    both = _tickers(run(terminal.search("Chicago Green Bay")))
    assert both == ["KXNFLGAME-26DEC25GBCHI-CHI", "KXNFLGAME-26DEC25GBCHI-GB"]
    assert _tickers(run(terminal.search("green bay")))[:2] == both
    assert _tickers(run(terminal.search("BTC price up"))) == ["KXBTC15M-26DEC250545-45"]
    # A series named in words, or by its ticker.
    assert _tickers(run(terminal.search("Fed rate"))) == ["KXFED-27JAN-T3.50"]
    assert _tickers(run(terminal.search("KXBTC15M"))) == ["KXBTC15M-26DEC250545-45"]
    assert _tickers(run(terminal.search("nfl game")))[0] == "KXNFLGAME-26DEC25GBCHI-CHI"
    # A word nothing has still finds nothing.
    assert _tickers(run(terminal.search("Chicago zebra"))) == []


def test_search_ranks_by_24h_volume_and_leaves_settled_markets_out(monkeypatch):
    """FAILED before: "Chicago" returned untraded city-championship futures,
    in sweep order, and not the game that had traded 791,898 contracts."""
    _SearchKalshi(monkeypatch)
    res = run(terminal.search("Chicago"))
    got = _tickers(res)
    assert got[0] == "KXNFLGAME-26DEC25GBCHI-CHI"
    assert got[1] == "KXNFLGAME-26DEC25GBCHI-GB"          # its event names Chicago
    assert got[2:] == ["KXCITYCHAMPS-27-CHI2", "KXCITYCHAMPS-27-CHI1",
                       "KXCITYCHAMPS-27-CHI0"]
    assert "KXNFLGAME-26DEC25GBCHI-OLD" not in got
    assert res["rows"][0]["eventTitle"] == "Green Bay vs Chicago"
    assert "markets trading right now" in res["note"]
    assert run(terminal.search("Chicago", limit=2))["rows"][1]["ticker"] == got[1]


def test_search_stays_within_a_handful_of_requests_and_names_no_host(monkeypatch):
    """Invariant 3: a query's words only ever become a series filter on the
    hardcoded host, and a search costs a fixed, small number of requests."""
    k = _SearchKalshi(monkeypatch)
    hostile = "fed/../x rate?host=evil.example http://evil.example/a b c d e f"
    run(terminal.search(hostile))
    events = [c for c in k.calls if c[0] == "events"]
    by_series = [c[1] for c in events if c[1]]
    assert 1 <= len(by_series) <= terminal.SEARCH_SERIES_GUESSES
    assert all(s.isalnum() and s == s.upper() and len(s) <= 26 for s in by_series)
    # One exact-ticker lookup, the tape, the tape's events, the series guesses,
    # and for the words that name a tag: the tag list, each tag's series and
    # the series read from each.
    assert len(k.calls) <= (3 + terminal.SEARCH_SERIES_GUESSES + 1
                            + terminal.SEARCH_TAGS_PER_QUERY * (1 + terminal.SEARCH_SERIES_GUESSES))
    # The same search again reads only the exact-ticker lookup: the rest is
    # cached.
    n = len(k.calls)
    run(terminal.search(hostile))
    assert len(k.calls) <= n + 1
    assert [c for c in k.calls[n:] if c[0] != "market"] == []


def test_the_events_reader_only_ever_sends_ticker_characters(monkeypatch):
    seen: dict = {}

    async def pub_get(url, params=None):
        seen.update(url=url, params=dict(params or {}))
        return {"events": [], "cursor": ""}
    monkeypatch.setattr(kalshi_api, "_pub_get", pub_get)
    run(kalshi_api.fetch_events(
        "open", 200, "", True, series_ticker="kx/../fed?x=1&host=evil.example",
        event_tickers=["KXA-1", "http://evil.example/?", ""]))
    assert seen["url"] == f"{kalshi_api.PUBLIC_BASE}/events"
    assert seen["params"]["series_ticker"] == "KX..FEDX1HOSTEVIL.EXAMPLE"
    assert seen["params"]["tickers"] == "KXA-1,HTTPEVIL.EXAMPLE"
    for v in (seen["params"]["series_ticker"], seen["params"]["tickers"]):
        assert not set(v) & set("/:?&=# ")


def test_search_says_when_the_live_markets_could_not_be_added(monkeypatch):
    _SearchKalshi(monkeypatch, tape_ok=False)
    res = run(terminal.search("Chicago"))
    assert _tickers(res)[0].startswith("KXCITYCHAMPS")
    assert "Could not add the markets trading right now" in res["note"]


def test_a_market_row_carries_its_events_title_once_it_has_been_read():
    """The cross-venue handler builds its row from a bare market record, which
    has no event title. Once the event has been read (the market's page, a
    search, the sweep) the row picks it up."""
    raw = {"ticker": "KXNFLGAME-26DEC25GBCHI-CHI", "title": "Chicago wins",
           "event_ticker": "KXNFLGAME-26DEC25GBCHI"}
    assert terminal.market_row(raw)["eventTitle"] is None
    terminal.market_row(raw, ctx={"eventTitle": "Green Bay vs Chicago"})
    assert terminal.market_row(raw)["eventTitle"] == "Green Bay vs Chicago"
    other = {**raw, "ticker": "KXX-1", "event_ticker": "KXX"}
    assert terminal.market_row(other)["eventTitle"] is None


# ── dogfood-1: cross-venue refuses a different question ─────────────────────

# Polymarket questions as its public list had them on 2026-12-25 (plus the
# Sydney Kings spread from the audit's own run, which had no quote any more).
POLY = [
    ("Will the highest temperature in Chicago be 33°F or below on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Chicago be between 34°F and 35°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Chicago be between 36°F and 37°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Spread: Sydney Kings (-4.5)", "2026-12-25T08:30:00Z"),
    ("Sydney Kings vs. Illawarra Hawks: O/U 190.5", "2026-12-25T08:30:00Z"),
    ("Sydney Kings vs. Illawarra Hawks", "2026-12-25T08:30:00Z"),
    ("Packers vs. Bears", "2026-12-25T18:00:00Z"),
    ("Spread: Packers (-3.5)", "2026-12-25T18:00:00Z"),
    ("Spread: Bears (-3.5)", "2026-12-25T18:00:00Z"),
    ("Packers vs. Bears: O/U 48.5", "2026-12-25T18:00:00Z"),
    ("Will the Green Bay Packers win the 2027 NFL league championship?", "2027-04-01T03:59:00Z"),
    ("Will the Chicago Bears win the 2027 NFL league championship?", "2027-04-01T03:59:00Z"),
    ("Will the Chicago Bears make the 2027 NFL Playoffs?", "2027-01-05T00:00:00Z"),
    ("Marshall vs. Central Michigan: O/U 46.5", "2026-12-26T22:30:00Z"),
    ("Map Handicap: NEM (-1.5) vs Young27 (+1.5)", "2026-12-25T21:00:00Z"),
    ("Will the highest temperature in Kuala Lumpur be 32°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Guangzhou be 16°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Houston be between 62°F and 63°F on December 25?", "2026-12-25T12:00:00Z"),
    ("Will Ethereum dip to $1,400 December 21-27?", "2026-12-28T05:00:00Z"),
    ("Will NVIDIA be the largest company in the world by market cap on December 31?", "2027-01-01T04:59:00Z"),
    ("Will the Fear & Greed Index be between 66 and 75 on December 31?", "2027-01-01T04:59:00Z"),
    ("Will Frank Ocean release a new song in 2026?", "2027-01-02T07:59:00Z"),
    ("Will Shunji Kono win the 2026 Miyazaki gubernatorial election?", "2026-12-28T04:59:00Z"),
    ("Spread: Buccaneers (-2.5)", "2026-12-27T18:00:00Z"),
    ("Will the price of Bitcoin be between $46,000 and $48,000 on December 28?", "2026-12-28T17:00:00Z"),
    ("Will the total domestic gross for \"Dune: Part Three\" be between $275M and $300M by January 31?", "2027-02-01T04:59:00Z"),
    ("GTA VI Online released by June 30, 2027?", "2027-07-01T03:59:00Z"),
    ("Will the price of Ethereum be above $1,600 on December 25?", "2026-12-25T17:00:00Z"),
    ("Military action against Crimean Bridge by June 30, 2027?", "2027-06-30T20:59:00Z"),
    ("Cuban regime falls by June 30, 2027?", "2027-07-01T03:59:00Z"),
    ("Will Elon Musk post 40-64 tweets from December 24 to December 26, 2026?", "2026-12-26T17:00:00Z"),
    ("Will OpenAI be the best AI lab on January 15, 2027?", "2027-01-16T04:59:00Z"),
    ("Spread: Nuggets (-3.5)", "2026-12-26T03:30:00Z"),
    ("Will the Democrats win the Maryland Senate race in 2028?", "2028-11-08T04:59:00Z"),
    ("Will Anthropic announce bankruptcy by December 31, 2027?", "2028-01-01T04:59:00Z"),
    ("Will Marco Rubio win the 2028 Republican presidential nomination?", "2028-11-07T00:00:00Z"),
    ("Will J.D. Vance win the 2028 Republican presidential nomination?", "2028-11-07T00:00:00Z"),
    ("Will Gavin Newsom win the 2028 Democratic presidential nomination?", "2028-11-07T00:00:00Z"),
]
# The live list was 1,500 questions and 273 of them were temperature markets
# for other cities. That share is what made "Chicago" the one rare word of
# the Chicago row, so the fixture keeps it: 60 of those rows, as they were.
POLY += [
    ("Will the highest temperature in Shanghai be 10°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Lucknow be 26°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Miami be between 76°F and 77°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Milan be 17°C or higher on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Houston be between 58°F and 59°F on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Lucknow be 22°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Kuala Lumpur be 30°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in New York City be between 56°F and 57°F on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Singapore be 30°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Tel Aviv be 21°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Seoul (Incheon) be -6°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Atlanta be between 54°F and 55°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Istanbul be 8°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Los Angeles be between 70°F and 71°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Karachi be 20°C on December 24?", "2026-12-24T12:00:00Z"),
    ("Will the highest temperature in Madrid be 17°C or higher on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Madrid be 16°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Guangzhou be 15°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Shenzhen be 16°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Milan be 16°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Shanghai be 8°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Beijing be -2°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Moscow be -2°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Guangzhou be 15°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the lowest temperature in Miami be between 56°F and 57°F on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in New York City be between 60°F and 61°F on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Ankara be 9°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the lowest temperature in Beijing be -16°C or below on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Dallas be between 60°F and 61°F on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Shanghai be 3°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in New York City be between 46°F and 47°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Shenzhen be 20°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Tokyo be 8°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Warsaw be 6°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Chongqing be 8°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Miami be 65°F or below on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the lowest temperature in Tokyo be 4°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Atlanta be between 52°F and 53°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Munich be 9°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Atlanta be between 44°F and 45°F on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in New York City be between 44°F and 45°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the lowest temperature in Hong Kong be 14°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the lowest temperature in Hong Kong be 13°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Mexico City be 23°C or higher on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Beijing be 0°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Seoul (Incheon) be 2°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Paris be 11°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Hong Kong be 20°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in New York City be between 48°F and 49°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Warsaw be 4°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Guangzhou be 14°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Busan be 1°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Busan be 10°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Denver be between 42°F and 43°F on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Miami be between 74°F and 75°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Austin be between 66°F and 67°F on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Moscow be -2°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Manila be 31°C on December 25?", "2026-12-25T12:00:00Z"),
    ("Will the highest temperature in Toronto be 3°C on December 26?", "2026-12-26T12:00:00Z"),
    ("Will the highest temperature in Austin be 63°F or below on December 26?", "2026-12-26T12:00:00Z"),
]
POLY_ROWS = [{"question": q, "endDate": e, "yesBid": 40.0, "yesAsk": 42.0}
             for q, e in POLY]

CHICAGO = {"title": "Chicago wins", "yesSubTitle": "Chicago",
           "closeTime": "2026-12-27T18:00:00Z", "yesBid": 62.0, "yesAsk": 63.0}
SYDNEY = {"title": "Sydney Kings wins", "yesSubTitle": "Sydney Kings",
          "closeTime": "2026-12-27T08:30:00Z", "yesBid": 60.0, "yesAsk": 65.0}


def _match(k: dict, question: str):
    for m in cv.find_matches(k, POLY_ROWS, limit=len(POLY_ROWS)):
        if m["market"]["question"] == question:
            return m
    return None


@pytest.mark.parametrize("kalshi, question, why", [
    # The audit's three live pairs (2026-12-25), each confident and priced.
    (CHICAGO, "Will the highest temperature in Chicago be 33°F or below on December 26?",
     "temperature market"),
    (SYDNEY, "Spread: Sydney Kings (-4.5)", "point-spread market"),
    (SYDNEY, "Sydney Kings vs. Illawarra Hawks: O/U 190.5", "over/under market"),
])
def test_a_game_is_never_confidently_paired_with_another_kind_of_market(kalshi, question, why):
    """FAILED before: a football game's "Chicago wins" was a CONFIDENT match
    for a Chicago temperature market (62c against 0.5c on screen), and a
    basketball moneyline for the same game's point spread and its over/under.
    A shared name was the whole identity."""
    for k in (kalshi, {**kalshi, "eventTitle": "Green Bay vs Chicago"
                       if kalshi is CHICAGO else "Illawarra Hawks vs Sydney Kings"}):
        m = _match(k, question)
        if m is None:
            continue                       # not even offered: fine
        assert m["confident"] is False and m["confidence"] <= cv.UNSURE_CAP, m
        assert any(why in r for r in m["reasons"]), m["reasons"]


def test_the_three_pairs_were_confident_without_the_new_rules(monkeypatch):
    """The fixture would prove nothing if the old scorer had refused these
    pairs anyway. With the kind-of-market rule and the cap switched off, each
    is CONFIDENT, as it was live."""
    monkeypatch.setattr(cv, "market_type", lambda text: None)
    monkeypatch.setattr(cv, "UNSURE_CAP", 1.0)
    for k, q in ((CHICAGO, POLY[0][0]), (SYDNEY, POLY[3][0]), (SYDNEY, POLY[4][0])):
        m = _match(k, q)
        assert m is not None and m["confident"] is True, (q, m)


def test_one_distinctive_word_is_not_enough_to_be_confident():
    """ "Chicago wins" names one thing. Against a market that is no other
    kind (the Bears making the playoffs) it may be offered, never priced."""
    m = _match(CHICAGO, "Will the Chicago Bears make the 2027 NFL Playoffs?")
    assert m is None or (m["confident"] is False and any(
        "only one distinctive word (chicago)" in r for r in m["reasons"]))
    conf, why = cv.score_pair(
        "Chicago wins Chicago", POLY[0][0],
        cv.build_idf([cv.tokens("Chicago wins Chicago")] + [cv.tokens(q) for q, _ in POLY]),
        "2026-12-27T18:00:00Z", "2026-12-26T12:00:00Z")
    assert conf <= cv.UNSURE_CAP < cv.CONFIDENT
    assert any("only one distinctive word (chicago)" in r for r in why), why


def test_a_two_sided_polymarket_game_is_never_priced_against_one_team():
    """Polymarket lists a game as ONE market between two teams, with one
    price, for one of them. Kalshi's two markets for that game ("Sydney Kings
    wins", "Illawarra Hawks wins") both share its names, so at most one of
    them is the side the price is for. With the event's title in the Kalshi
    text both would otherwise score as the same question."""
    for team in ("Sydney Kings", "Illawarra Hawks"):
        k = {"title": f"{team} wins", "yesSubTitle": team,
             "eventTitle": "Illawarra Hawks vs Sydney Kings",
             "closeTime": "2026-12-27T08:30:00Z"}
        m = _match(k, "Sydney Kings vs. Illawarra Hawks")
        assert m is not None and m["confident"] is False, m
        assert any("between two sides" in r for r in m["reasons"])
    assert cv.lists_two_sides("Packers vs. Bears")
    assert cv.lists_two_sides("Dota 2: RISE vs LEGION - Game 1 Winner")
    assert not cv.lists_two_sides("P vs NP proven unequal by end of 2027?")
    assert not cv.lists_two_sides("Will Trump vs. Harris be the 2028 matchup")


def test_the_same_question_still_pairs_and_the_event_title_is_read():
    """The new rules must not cost the true pairs: same person, same race."""
    for name in ("Marco Rubio", "J.D. Vance"):
        k = {"title": f"Will {name} be the nominee for the Presidency for the "
                      f"Republican Party?", "yesSubTitle": name,
             "eventTitle": "2028 Republican nominee for President?",
             "closeTime": "2028-11-07T00:00:00Z"}
        top = cv.find_matches(k, POLY_ROWS, limit=1)[0]
        assert top["confident"] is True, top
        assert top["market"]["question"] == \
            f"Will {name} win the 2028 Republican presidential nomination?"
    # With its event's title the football market names both teams: nothing
    # about Chicago alone is offered for it any more.
    k = {**CHICAGO, "eventTitle": "Green Bay vs Chicago"}
    assert all(not m["confident"] for m in cv.find_matches(k, POLY_ROWS, limit=10))


def test_market_type_reads_the_kinds_the_audit_met():
    assert cv.market_type("Spread: Sydney Kings (-4.5)") == "point-spread"
    assert cv.market_type("Map Handicap: NEM (-1.5) vs Young27 (+1.5)") == "point-spread"
    assert cv.market_type("Green Bay wins by over 3.5 points?") == "point-spread"
    assert cv.market_type("Sydney Kings vs. Illawarra Hawks: O/U 190.5") == "over/under"
    assert cv.market_type("Will the highest temperature in Chicago be 33°F or below?") == "temperature"
    assert cv.market_type("Will the high temp in Chicago be >33° on Dec 26, 2026?") == "temperature"
    assert cv.market_type("Sydney Kings wins") is None
    # "total" alone is an ordinary word.
    assert cv.market_type('Will the total domestic gross for "Dune" be over $275M?') is None


# ── outbound-2 (the terminal's half): a stop that cannot sell says so ───────

def _triggered_stop(monkeypatch, *, authed: bool, portfolio_error: str = ""):
    terminal.create_rule({"kind": "stop", "ticker": "KXA-1", "side": "yes",
                          "thresholdCents": 40}, market={"title": "A market"})

    async def fake_book(t):
        return {"yesBid": 35.0, "yesAsk": 37.0, "source": "kalshi-ws"}

    async def fake_portfolio(a):
        if portfolio_error:
            raise RuntimeError(portfolio_error)
        return {"positions": []}

    async def no_orders(**kw):
        return []

    def no_submit(*a, **k):
        raise AssertionError("nothing may be sent here")
    monkeypatch.setattr(terminal, "book", fake_book)
    monkeypatch.setattr(terminal, "portfolio", fake_portfolio)
    monkeypatch.setattr(kalshi_api, "fetch_orders", no_orders)
    monkeypatch.setattr(terminal, "submit", no_submit)
    sent: list = []

    async def on_event(name, data):
        sent.append((name, data))
    for _ in range(2):                                   # two passes
        run(terminal.evaluate_rules({}, authed=authed, on_event=on_event))
    return sent


def test_a_stop_that_triggers_with_no_verified_key_tells_someone(conn, monkeypatch):
    """FAILED before: the branch wrote "Triggered, but there are no verified
    credentials" on the rule's row and continued. No event, so no toast and
    no phone message: the protection had failed and nobody was told."""
    sent = _triggered_stop(monkeypatch, authed=False)
    assert [n for n, _ in sent] == ["terminal:rule"] * 2      # every pass
    for _name, data in sent:
        assert data["reason"] == "no_credentials"
        assert data["env"] == "paper"
        assert data["rule"]["status"] == "armed" and data["rule"]["kind"] == "stop"
        assert "no verified credentials" in data["rule"]["lastError"]
        assert data["message"].startswith("STOP triggered on A market, NOT sold: ")
        assert data["message"].endswith(" Still armed.")
        assert "fired" not in data["message"]


def test_a_stop_whose_position_could_not_be_read_tells_someone(conn, monkeypatch):
    """FAILED before: "could not read the position" was written on the row
    and nothing was sent. The reason is a fixed word: the error text inside
    it can differ on every pass."""
    sent = _triggered_stop(monkeypatch, authed=True, portfolio_error="timed out after 6.1s")
    assert len(sent) == 2
    assert {d["reason"] for _n, d in sent} == {"position_unreadable"}
    assert "could not read the position: timed out after 6.1s" in sent[0][1]["rule"]["lastError"]
    assert sent[0][1]["rule"]["status"] == "armed"


def test_a_failing_listener_does_not_stop_the_rules_pass(conn, monkeypatch):
    terminal.create_rule({"kind": "stop", "ticker": "KXA-1", "side": "yes",
                          "thresholdCents": 40})

    async def fake_book(t):
        return {"yesBid": 35.0, "yesAsk": 37.0, "source": "kalshi-ws"}

    async def no_orders(**kw):
        return []

    async def boom(name, data):
        raise RuntimeError("the phone is on fire")
    monkeypatch.setattr(terminal, "book", fake_book)
    monkeypatch.setattr(kalshi_api, "fetch_orders", no_orders)
    assert run(terminal.evaluate_rules({}, authed=False, on_event=boom)) == []
    assert terminal.list_rules()["rules"][0]["status"] == "armed"


# ── kalshi-api-16 (the small part): Kalshi's 409 codes ──────────────────────

def _refusal(code: str, message: str = "x") -> kalshi_api.KalshiAPIError:
    return kalshi_api.KalshiAPIError(409, {"error": {"code": code, "message": message}})


def test_the_weekly_pause_is_explained_not_passed_on():
    """FAILED before: rejection_text handed back Kalshi's own short message
    for `trading_is_paused`, which does not say that it ends by itself or
    that cancels still work, and nothing matched the codes at all."""
    text = kalshi_api.rejection_text(_refusal("trading_is_paused", "trading is paused"))
    assert "every Thursday from 3 to 5 AM New York time" in text
    assert "cancels still work" in text
    assert "cancels included" in kalshi_api.rejection_text(_refusal("exchange_is_paused"))
    for code in ("order_in_progress", "order_already_exists"):
        assert "Do not send it again" in kalshi_api.rejection_text(_refusal(code))
        assert kalshi_api.rejection_code(_refusal(code)) == code
    # Matched on the code, wherever the body carries it, never on wording.
    odd = kalshi_api.KalshiAPIError(409, "conflict: TRADING_IS_PAUSED")
    assert kalshi_api.rejection_code(odd) == "trading_is_paused"
    assert kalshi_api.rejection_code(RuntimeError("trading_is_paused")) == ""
    # Any other refusal keeps Kalshi's own words.
    assert kalshi_api.rejection_text(_refusal("market_inactive", "market is closed")) \
        == "market is closed."


def _submit_with_refusal(monkeypatch, err, found=None):
    async def fetch_market(t):
        return {"ticker": t, "title": "A market", "status": "active",
                "close_time": _iso_in(3600), "yes_bid_dollars": "0.4000",
                "yes_ask_dollars": "0.4200"}

    async def fake_book(t):
        return {"yesBid": 40.0, "yesAsk": 42.0, "spreadCents": 2.0}

    async def fake_portfolio(a):
        return {"positions": []}

    async def status(*a, **k):
        return None

    async def place(**kw):
        raise err

    async def find(coid, **kw):
        return found
    booked: list = []
    monkeypatch.setattr(kalshi_api, "fetch_market", fetch_market)
    monkeypatch.setattr(terminal, "book", fake_book)
    monkeypatch.setattr(terminal, "portfolio", fake_portfolio)
    monkeypatch.setattr(kalshi_api, "fetch_exchange_status", status)
    monkeypatch.setattr(kalshi_api, "place_limit_order", place)
    monkeypatch.setattr(kalshi_api, "find_order_by_client_id", find)
    monkeypatch.setattr(terminal, "record_manual_buy",
                        lambda **kw: booked.append(kw))
    res = run(terminal.submit(
        {"ticker": "KXA-1", "side": "yes", "action": "buy", "count": 5,
         "priceCents": 42}, cfg={}, authed=True))
    return res, booked


@pytest.mark.parametrize("code", ["order_in_progress", "order_already_exists"])
def test_an_order_kalshi_says_is_already_there_is_never_called_rejected(monkeypatch, code):
    """FAILED before: Kalshi answers the retry of a send whose first reply
    was lost with 409 `order_in_progress` or `order_already_exists`. When the
    lookup did not see the order yet (it takes 1 to 3 seconds to show), the
    ticket said "Kalshi rejected the order" about an order that may be
    working, and booked nothing."""
    res, booked = _submit_with_refusal(monkeypatch, _refusal(code))
    assert res["ok"] is False and res["status"] == "unconfirmed"
    assert "rejected the order" not in res["message"]
    assert "It may be LIVE" in res["message"]
    assert len(booked) == 1 and booked[0]["status"] == "unconfirmed"


def test_a_paused_exchange_is_a_plain_refusal_with_the_reason(monkeypatch):
    res, booked = _submit_with_refusal(monkeypatch, _refusal("trading_is_paused"))
    assert res["ok"] is False and res["status"] is None and booked == []
    assert res["message"].startswith("Kalshi rejected the order: Kalshi has paused trading.")
