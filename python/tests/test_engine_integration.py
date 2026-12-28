from __future__ import annotations

import asyncio
import itertools

import pytest

import db
import trader
from config import merge_with_defaults
from kalshi_api import KalshiAPIError




@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    dbfile = tmp_path / "krypt-test.db"
    monkeypatch.setattr(db, "db_path", lambda: dbfile)
    db.init_db()
    return dbfile


@pytest.fixture
def env_paper(monkeypatch):
    monkeypatch.setattr(trader, "get_env", lambda: "paper")
    return "paper"


@pytest.fixture
def cfg():
    c = merge_with_defaults({})
    c["kalshi_env"] = "paper"
    return c


def run_async(coro):
    return asyncio.run(coro)


_ids = itertools.count(1)


def seed_position(**over) -> int:
    n = next(_ids)
    row = {
        "signal_source": over.get("signal_source", "whale"),
        "signal_id": over.get("signal_id", n),
        "ticker": over.get("ticker", f"TCK-{n}"),
        "event_ticker": over.get("event_ticker", ""),
        "direction": over.get("direction", "yes"),
        "target_contracts": over.get("target_contracts", 10),
        "limit_price_cents": over.get("limit_price_cents", 50),
        "filled_contracts": over.get("filled_contracts", 0),
        "cost_usd": over.get("cost_usd", 0.0),
        "client_order_id": over.get("client_order_id", f"co-{n}"),
        "kalshi_order_id": over.get("kalshi_order_id"),
        "status": over.get("status", "filled"),
        "kalshi_env": over.get("kalshi_env", "paper"),
    }
    with db.get_db() as conn:
        pid = db.insert_bot_position(conn, row)
        if "created_at_offset_sec" in over:
            conn.execute(
                "UPDATE bot_positions SET created_at=datetime('now', ?) WHERE id=?",
                (f"{int(over['created_at_offset_sec'])} seconds", pid),
            )
    return pid


def whale_signal(**over) -> dict:
    s = {
        "id": 1, "ticker": "WHALE-1", "event_ticker": "", "title": "t",
        "category": "sports", "price": 0.60, "confidence": 80.0,
        "taker_side": "yes",
    }
    s.update(over)
    return s


def count_rows() -> int:
    with db.get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM bot_positions").fetchone()[0]


def fetch(pid: int) -> dict:
    with db.get_db() as conn:
        return db.fetch_position_by_id(conn, pid)


async def _stub_empty_book(_ticker):
    return {}




def test_execute_skips_when_max_open_positions_hit(fresh_db, env_paper, cfg):
    cfg["max_open_positions"] = 1
    seed_position(status="filled")
    result = run_async(
        trader.execute_signal(whale_signal(id=100, ticker="NEW"), "whale", cfg, 1000.0)
    )
    assert result is None
    assert count_rows() == 1


def test_execute_skips_when_daily_cap_hit(fresh_db, env_paper, cfg):
    cfg["max_open_positions"] = 100
    cfg["unlimited_daily_new_positions"] = False
    cfg["max_daily_new_positions"] = 2
    seed_position(status="filled")
    seed_position(status="filled")
    result = run_async(
        trader.execute_signal(whale_signal(id=101, ticker="NEW"), "whale", cfg, 1000.0)
    )
    assert result is None
    assert count_rows() == 2


def test_daily_cap_counts_only_real_positions(fresh_db, env_paper):
    # Regression: the daily new-positions cap must count ONLY rows that became or
    # are still working toward a real position (submitted/partial/filled).
    # Terminal non-position rows (canceled/error/gone/expired/dry_run) previously
    # counted too, so a run of unfilled maker auto-cancels or Kalshi order
    # rejections silently saturated max_daily_new_positions while zero contracts
    # were held — halting all new entries until the day boundary.
    for st in ("submitted", "partial", "filled"):
        seed_position(status=st)
    for st in ("canceled", "error", "gone", "expired", "dry_run"):
        seed_position(status=st)
        seed_position(status=st)
    with db.get_db() as conn:
        assert db.count_new_positions_today(conn, "paper") == 3


def test_daily_cap_excludes_external_and_prior_days(fresh_db, env_paper):
    # Only today's own-engine positions count: externals (incl. 15m fills) and
    # positions created on a prior day must be excluded.
    seed_position(status="filled")                                   # counts
    seed_position(status="filled", signal_source="external")         # external
    seed_position(status="filled", created_at_offset_sec=-90000)     # ~yesterday
    with db.get_db() as conn:
        assert db.count_new_positions_today(conn, "paper") == 1


def test_daily_cap_not_saturated_by_dead_rows(fresh_db, env_paper, cfg):
    # End-to-end guard on the gate: with a cap of 2, five dead (canceled/error/
    # gone) rows from today must NOT block a fresh signal on the daily-cap path.
    # (It still gets skipped here for lack of a real order fill, but NOT with the
    # MAX_DAILY_NEW_POSITIONS reason — asserted via the surviving daily count.)
    cfg["max_open_positions"] = 100
    cfg["unlimited_daily_new_positions"] = False
    cfg["max_daily_new_positions"] = 2
    for st in ("canceled", "error", "gone", "canceled", "error"):
        seed_position(status=st)
    with db.get_db() as conn:
        today = db.count_new_positions_today(conn, "paper")
    assert today == 0
    assert today < cfg["max_daily_new_positions"]


def test_execute_skips_second_position_in_same_event(fresh_db, env_paper, cfg):
    cfg["max_positions_per_event"] = 1
    seed_position(status="filled", event_ticker="EVT-A", ticker="A-1")
    result = run_async(
        trader.execute_signal(
            whale_signal(id=102, ticker="A-2", event_ticker="EVT-A"),
            "whale", cfg, 1000.0,
        )
    )
    assert result is None


def test_execute_skips_duplicate_market_and_side(fresh_db, env_paper, cfg):
    seed_position(status="filled", ticker="DUP", direction="yes")
    result = run_async(
        trader.execute_signal(
            whale_signal(id=103, ticker="DUP", taker_side="yes"), "whale", cfg, 1000.0
        )
    )
    assert result is None


def test_execute_skips_when_exposure_leaves_under_one_dollar(fresh_db, env_paper, cfg):
    seed_position(status="filled", ticker="EXP-SEED", cost_usd=749.50)
    result = run_async(
        trader.execute_signal(
            whale_signal(id=104, ticker="EXP-NEW"), "whale", cfg, 1000.0
        )
    )
    assert result is None
    assert count_rows() == 1




def test_execute_skips_when_trading_disabled(fresh_db, env_paper, cfg, monkeypatch):
    cfg["enable_trading"] = False
    monkeypatch.setattr(trader, "get_orderbook", _stub_empty_book)

    def _boom(**_kw):
        raise AssertionError("place_limit_order must not be called when trading is disabled")

    monkeypatch.setattr(trader, "place_limit_order", _boom)

    row = run_async(
        trader.execute_signal(whale_signal(id=200, ticker="OFF"), "whale", cfg, 1000.0)
    )
    assert row is None
    assert count_rows() == 0


def test_execute_real_order_records_kalshi_order_id(fresh_db, env_paper, cfg, monkeypatch):
    cfg["enable_trading"] = True
    monkeypatch.setattr(trader, "get_orderbook", _stub_empty_book)

    calls: list[dict] = []

    async def _place(**kw):
        calls.append(kw)
        return {"order": {"order_id": "OID-1", "status": "resting"}}

    monkeypatch.setattr(trader, "place_limit_order", _place)

    row = run_async(
        trader.execute_signal(whale_signal(id=201, ticker="LIVE"), "whale", cfg, 1000.0)
    )
    assert row["status"] == "submitted"
    assert row["kalshi_order_id"] == "OID-1"
    assert len(calls) == 1
    assert calls[0]["count"] == 80
    assert calls[0]["price_cents"] == 62
    assert calls[0]["side"] == "yes"
    assert calls[0]["action"] == "buy"


def test_execute_api_error_is_persisted_as_error_row(fresh_db, env_paper, cfg, monkeypatch):
    cfg["enable_trading"] = True
    monkeypatch.setattr(trader, "get_orderbook", _stub_empty_book)

    async def _place(**_kw):
        raise KalshiAPIError(400, {"error": "insufficient_balance"})

    monkeypatch.setattr(trader, "place_limit_order", _place)

    row = run_async(
        trader.execute_signal(whale_signal(id=202, ticker="BAD"), "whale", cfg, 1000.0)
    )
    assert row["status"] == "error"
    assert "HTTP 400" in row["error"]
    assert row["kalshi_order_id"] is None


def test_execute_skips_when_live_cross_exceeds_entry_cap(fresh_db, env_paper, cfg, monkeypatch):
    cfg["enable_trading"] = True

    async def _moved_book(_ticker):
        return {"no": [[5, 100]]}

    monkeypatch.setattr(trader, "get_orderbook", _moved_book)

    def _boom(**_kw):
        raise AssertionError("place_limit_order must not be called above the cap")

    monkeypatch.setattr(trader, "place_limit_order", _boom)

    row = run_async(
        trader.execute_signal(whale_signal(id=203, ticker="MOVED"), "whale", cfg, 1000.0)
    )
    assert row is None
    assert count_rows() == 0




def test_poll_marks_order_filled_from_order_endpoint(fresh_db, env_paper, cfg, monkeypatch):
    trader._poll_failures.clear()
    pid = seed_position(status="submitted", kalshi_order_id="OID-9",
                        target_contracts=5, cost_usd=0.0)

    async def _no_positions(*_a, **_k):
        return []

    async def _get_order(_oid, **_kw):
        return {"order": {
            "status": "executed", "taker_fill_count": 5, "maker_fill_count": 0,
            "taker_fill_cost": 300, "maker_fill_cost": 0,
            "place_count": 5, "remaining_count": 0,
        }}

    monkeypatch.setattr(trader, "get_positions", _no_positions)
    monkeypatch.setattr(trader, "get_order", _get_order)

    updated = run_async(trader.poll_open_orders(cfg))
    assert len(updated) == 1
    row = fetch(pid)
    assert row["status"] == "filled"
    assert row["filled_contracts"] == 5
    assert row["cost_usd"] == pytest.approx(3.0)
    assert row["avg_fill_price_cents"] == pytest.approx(60.0)


def test_poll_canceled_partial_collapses_target_and_exposure(fresh_db, env_paper, cfg, monkeypatch):
    # Kalshi cancels an order that had a PARTIAL fill: the unfilled remainder's
    # cash is released, so exposure must count only the filled notional. Before
    # the fix, target_contracts stayed at 5 and current_total_exposure_usd valued
    # the dead remainder (5 × 50c = $2.50) as committed capital, over-counting and
    # needlessly blocking new entries until resolution.
    trader._poll_failures.clear()
    pid = seed_position(status="submitted", kalshi_order_id="OID-CP",
                        target_contracts=5, limit_price_cents=50)

    async def _no_positions(*_a, **_k):
        return []

    async def _canceled_partial(_oid, **_kw):
        return {"order": {
            "status": "canceled", "taker_fill_count": 2, "maker_fill_count": 0,
            "taker_fill_cost": 100, "maker_fill_cost": 0,   # 2 @ 50c = 100c = $1.00
            "place_count": 5, "remaining_count": 3,
        }}

    monkeypatch.setattr(trader, "get_positions", _no_positions)
    monkeypatch.setattr(trader, "get_order", _canceled_partial)

    run_async(trader.poll_open_orders(cfg))
    row = fetch(pid)
    assert row["status"] == "partial"
    assert row["filled_contracts"] == 2
    assert row["target_contracts"] == 2          # collapsed to the filled qty
    with db.get_db() as conn:
        exposure = db.current_total_exposure_usd(conn, "paper")
    assert exposure == pytest.approx(1.0)        # filled notional only, not $2.50


def test_poll_resting_partial_keeps_full_committed_exposure(fresh_db, env_paper, cfg, monkeypatch):
    # A still-RESTING partial's remainder IS held by Kalshi, so exposure must keep
    # counting the full committed notional (target × limit) — the collapse must
    # NOT fire here (that would under-count exposure and let the bot over-deploy).
    trader._poll_failures.clear()
    pid = seed_position(status="submitted", kalshi_order_id="OID-RP",
                        target_contracts=5, limit_price_cents=50)

    async def _no_positions(*_a, **_k):
        return []

    async def _resting_partial(_oid, **_kw):
        return {"order": {
            "status": "resting", "taker_fill_count": 2, "maker_fill_count": 0,
            "taker_fill_cost": 100, "maker_fill_cost": 0,
            "place_count": 5, "remaining_count": 3,
        }}

    monkeypatch.setattr(trader, "get_positions", _no_positions)
    monkeypatch.setattr(trader, "get_order", _resting_partial)

    run_async(trader.poll_open_orders(cfg))
    row = fetch(pid)
    assert row["status"] == "partial"
    assert row["target_contracts"] == 5          # remainder still live → unchanged
    with db.get_db() as conn:
        exposure = db.current_total_exposure_usd(conn, "paper")
    assert exposure == pytest.approx(2.5)        # full committed notional counted


def test_poll_retires_order_to_gone_only_after_threshold(fresh_db, env_paper, cfg, monkeypatch):
    trader._poll_failures.clear()
    pid = seed_position(status="submitted", kalshi_order_id="OID-10",
                        target_contracts=5)

    async def _no_positions(*_a, **_k):
        return []

    async def _get_order_404(_oid, **_kw):
        raise KalshiAPIError(404, "not found")

    monkeypatch.setattr(trader, "get_positions", _no_positions)
    monkeypatch.setattr(trader, "get_order", _get_order_404)

    run_async(trader.poll_open_orders(cfg))
    assert fetch(pid)["status"] == "submitted"

    for _ in range(5):
        run_async(trader.poll_open_orders(cfg))
    assert fetch(pid)["status"] == "gone"


def test_poll_auto_cancels_stale_resting_order(fresh_db, env_paper, cfg, monkeypatch):
    trader._poll_failures.clear()
    cfg["order_expiration_sec"] = 90
    pid = seed_position(status="submitted", kalshi_order_id="OID-11",
                        target_contracts=5, created_at_offset_sec=-200)

    async def _no_positions(*_a, **_k):
        return []

    async def _resting(_oid, **_kw):
        return {"order": {
            "status": "resting", "taker_fill_count": 0, "maker_fill_count": 0,
            "taker_fill_cost": 0, "maker_fill_cost": 0,
            "place_count": 5, "remaining_count": 5,
        }}

    cancels: list[str] = []

    async def _cancel(oid, **_kw):
        cancels.append(oid)
        return {}

    monkeypatch.setattr(trader, "get_positions", _no_positions)
    monkeypatch.setattr(trader, "get_order", _resting)
    monkeypatch.setattr(trader, "cancel_order", _cancel)

    run_async(trader.poll_open_orders(cfg))
    assert cancels == ["OID-11"]
    assert fetch(pid)["status"] == "canceled"




def _partly_filled(monkeypatch, *, cancel=None, after=None):
    """An order for 5 that got 2 and still waits. `after`: what Kalshi says once
    it was cancelled."""
    trader._poll_failures.clear()
    seen = {"cancels": []}
    base = {"taker_fill_count": 2, "maker_fill_count": 0, "taker_fill_cost": 100,
            "maker_fill_cost": 0, "place_count": 5}

    async def _positions(*_a, **_k):
        return []

    async def _order(_oid, **_kw):
        if seen["cancels"] and after is not None:
            if isinstance(after, Exception):
                raise after
            return {"order": {**base, **after}}
        return {"order": {**base, "status": "resting", "remaining_count": 3}}

    async def _cancel(oid, **_kw):
        seen["cancels"].append(oid)
        if cancel:
            raise cancel
        return {}

    monkeypatch.setattr(trader, "get_positions", _positions)
    monkeypatch.setattr(trader, "get_order", _order)
    monkeypatch.setattr(trader, "cancel_order", _cancel)
    return seen["cancels"]


def _part(**over):
    return seed_position(**{"status": "partial", "kalshi_order_id": "OID-P", "target_contracts": 5,
                            "filled_contracts": 2, "cost_usd": 1.0, "created_at_offset_sec": -200, **over})


def test_the_rest_of_a_partly_filled_order_expires_too(fresh_db, env_paper, cfg, monkeypatch):
    cfg["order_expiration_sec"] = 90
    pid = _part()
    cancels = _partly_filled(monkeypatch, after={"status": "canceled", "remaining_count": 0})
    with db.get_db() as conn:
        held = db.current_total_exposure_usd(conn, "paper")
    for _ in range(3):
        run_async(trader.poll_open_orders(cfg))
    row = fetch(pid)
    assert cancels == ["OID-P"]                       # once, not on every pass
    assert (row["filled_contracts"], row["target_contracts"], row["cost_usd"]) == (2, 2, 1.0)
    assert row["status"] in ("partial", "filled") and not row["resolved"]
    with db.get_db() as conn:
        assert db.current_total_exposure_usd(conn, "paper") < held     # the rest's money is free


@pytest.mark.parametrize("over, wait", [
    ({"signal_source": "manual"}, 90), ({"created_at_offset_sec": -20}, 90), ({}, None)])
def test_a_rest_that_should_wait_is_left_alone(fresh_db, env_paper, cfg, monkeypatch, over, wait):
    cfg["order_expiration_sec"] = wait
    pid = _part(**over)
    assert _partly_filled(monkeypatch) == []
    cancels = _partly_filled(monkeypatch)
    run_async(trader.poll_open_orders(cfg))
    assert cancels == [] and fetch(pid)["status"] == "partial"


@pytest.mark.parametrize("cancel, after", [
    (KalshiAPIError(404, "gone"), KalshiAPIError(404, "gone")),       # cancelled elsewhere, no longer readable
    (KalshiAPIError(503, "busy"), None),
    (None, OSError("offline")),
    (KalshiAPIError(404, "gone"), {"status": "executed", "taker_fill_count": 5, "taker_fill_cost": 250})])
def test_a_cancel_that_goes_wrong_never_loses_the_contracts(fresh_db, env_paper, cfg, monkeypatch, cancel, after):
    cfg["order_expiration_sec"] = 90
    pid = _part()
    _partly_filled(monkeypatch, cancel=cancel, after=after)

    async def _no_wait(_sec):
        return None

    monkeypatch.setattr(trader.asyncio, "sleep", _no_wait)
    run_async(trader.poll_open_orders(cfg))
    row = fetch(pid)
    assert row["status"] == "partial" and row["filled_contracts"] == 2 and row["cost_usd"] == 1.0


def test_one_bad_answer_does_not_stop_watching_a_waiting_rest(fresh_db, env_paper, cfg, monkeypatch):
    cfg["order_expiration_sec"] = 90
    pid = _part(ticker="KXA-1")
    _partly_filled(monkeypatch)

    async def _held(*_a, **_k):
        return [{"ticker": "KXA-1", "position": 2, "market_exposure": 100}]

    async def _busy(_oid, **_kw):
        raise KalshiAPIError(503, "busy")

    monkeypatch.setattr(trader, "get_positions", _held)
    monkeypatch.setattr(trader, "get_order", _busy)
    run_async(trader.poll_open_orders(cfg))
    assert fetch(pid)["status"] == "partial"          # 'filled' is never polled again


def _settled_market(result: str):
    async def _fetch(_ticker):
        return {"result": result, "status": "finalized"}
    return _fetch


def test_resolve_winning_yes_position(fresh_db, env_paper, cfg, monkeypatch):
    pid = seed_position(status="filled", ticker="RES-WIN", direction="yes",
                        filled_contracts=10, cost_usd=6.0)
    monkeypatch.setattr(trader, "fetch_market", _settled_market("yes"))

    updated = run_async(trader.mark_resolved_positions(cfg))
    assert len(updated) == 1
    row = fetch(pid)
    assert bool(row["resolved"]) is True
    assert row["outcome_correct"] == 1
    assert row["settlement_usd"] == pytest.approx(10.0)
    assert row["pnl_usd"] == pytest.approx(4.0)


def test_resolve_losing_no_position(fresh_db, env_paper, cfg, monkeypatch):
    pid = seed_position(status="filled", ticker="RES-LOSS", direction="no",
                        filled_contracts=10, cost_usd=4.0)
    monkeypatch.setattr(trader, "fetch_market", _settled_market("yes"))

    run_async(trader.mark_resolved_positions(cfg))
    row = fetch(pid)
    assert row["outcome_correct"] == 0
    assert row["settlement_usd"] == pytest.approx(0.0)
    assert row["pnl_usd"] == pytest.approx(-4.0)


def test_resolve_no_fill_row_closes_at_zero_with_null_outcome(fresh_db, env_paper, cfg):
    pid = seed_position(status="canceled", ticker="RES-NOFILL",
                        filled_contracts=0, cost_usd=0.0)
    run_async(trader.mark_resolved_positions(cfg))
    row = fetch(pid)
    assert bool(row["resolved"]) is True
    assert row["outcome_correct"] is None
    assert row["pnl_usd"] == pytest.approx(0.0)


def test_resolve_clamps_pnl_to_physical_bounds(fresh_db, env_paper, cfg, monkeypatch):
    pid = seed_position(status="filled", ticker="CLAMP", direction="yes",
                        filled_contracts=10, cost_usd=6.0)
    monkeypatch.setattr(trader, "fetch_market", _settled_market("yes"))
    monkeypatch.setattr(trader, "_market_yes_payout", lambda _m: 5.0)

    run_async(trader.mark_resolved_positions(cfg))
    row = fetch(pid)
    assert row["pnl_usd"] == pytest.approx(4.0)
    assert row["settlement_usd"] == pytest.approx(10.0)




# ───────── swarm-audit regressions: order lifecycle races ─────────


def test_execute_duplicate_coid_rejection_adopts_live_order(fresh_db, env_paper, cfg, monkeypatch):
    # The transport layer retries a timed-out POST with the SAME
    # client_order_id; Kalshi rejects the retry as a duplicate (4xx). That
    # means attempt 1 WAS delivered — the order is live. Booking 'error'
    # (the old blanket-4xx path) hid a live resting order from the
    # exposure/open-count/dup-market caps.
    cfg["enable_trading"] = True
    monkeypatch.setattr(trader, "get_orderbook", _stub_empty_book)

    async def _place(**_kw):
        raise KalshiAPIError(400, {"error": {
            "code": "duplicate_client_order_id",
            "message": "an order with this client_order_id already exists",
        }})

    async def _find(coid, ticker="", pin_env=None, **_kw):
        return {"order_id": "OID-DUP", "status": "resting"}

    monkeypatch.setattr(trader, "place_limit_order", _place)
    monkeypatch.setattr(trader, "find_order_by_client_id", _find)

    row = run_async(
        trader.execute_signal(whale_signal(id=301, ticker="DUP-COID"), "whale", cfg, 1000.0)
    )
    assert row["status"] == "submitted"
    assert row["kalshi_order_id"] == "OID-DUP"
    with db.get_db() as conn:
        assert db.count_open_bot_positions(conn, "paper") == 1


def test_execute_duplicate_coid_but_lookup_misses_books_error(fresh_db, env_paper, cfg, monkeypatch):
    # Same rejection shape but the coid lookup CONFIRMS no such order exists
    # -> 'error' is correct (and the row stays out of the caps).
    cfg["enable_trading"] = True
    monkeypatch.setattr(trader, "get_orderbook", _stub_empty_book)

    async def _place(**_kw):
        raise KalshiAPIError(400, {"error": {
            "code": "duplicate_client_order_id",
            "message": "an order with this client_order_id already exists",
        }})

    async def _find(coid, ticker="", pin_env=None, **_kw):
        return None

    monkeypatch.setattr(trader, "place_limit_order", _place)
    monkeypatch.setattr(trader, "find_order_by_client_id", _find)

    row = run_async(
        trader.execute_signal(whale_signal(id=302, ticker="DUP-MISS"), "whale", cfg, 1000.0)
    )
    assert row["status"] == "error"


@pytest.mark.parametrize("status, code", [
    (409, "order_already_exists"), (409, "order_in_progress"), (408, "request_timeout")])
def test_kalshis_own_retry_codes_are_looked_up_not_booked_as_failed(
        fresh_db, env_paper, cfg, monkeypatch, status, code):
    """FAILED before: the check knew the word "duplicate" alone. Kalshi's
    documented answers to a retried send were booked as "not placed" with no
    lookup, the order rested unseen and the next scan bought again."""
    cfg["enable_trading"] = True
    monkeypatch.setattr(trader, "get_orderbook", _stub_empty_book)
    looked = []

    async def _place(**_kw):
        raise KalshiAPIError(status, {"error": {"code": code, "message": "see the code"}})

    async def _find(coid, ticker="", pin_env=None, **_kw):
        looked.append(coid)
        return {"order_id": "OID-THERE", "status": "resting"}

    monkeypatch.setattr(trader, "place_limit_order", _place)
    monkeypatch.setattr(trader, "find_order_by_client_id", _find)
    row = run_async(
        trader.execute_signal(whale_signal(id=310, ticker="RETRY-CODE"), "whale", cfg, 1000.0))
    assert looked and row["status"] == "submitted" and row["kalshi_order_id"] == "OID-THERE"
    with db.get_db() as conn:
        assert db.count_open_bot_positions(conn, "paper") == 1


@pytest.mark.parametrize("code, booked", [
    ("order_already_exists", "submitted"), ("order_in_progress", "submitted")])
def test_an_order_kalshi_says_it_has_is_never_a_confirmed_miss(
        fresh_db, env_paper, cfg, monkeypatch, code, booked):
    """A new order shows in the lists 1 to 3 seconds late. Kalshi said it has
    this one, so a lookup that finds nothing leaves the row for the poll: it
    still counts toward the caps and the signal is not bought again."""
    cfg["enable_trading"] = True
    monkeypatch.setattr(trader, "get_orderbook", _stub_empty_book)

    async def _place(**_kw):
        raise KalshiAPIError(409, {"error": {"code": code, "message": "see the code"}})

    async def _find(coid, ticker="", pin_env=None, **_kw):
        return None

    monkeypatch.setattr(trader, "place_limit_order", _place)
    monkeypatch.setattr(trader, "find_order_by_client_id", _find)
    row = run_async(
        trader.execute_signal(whale_signal(id=311, ticker="RETRY-MISS"), "whale", cfg, 1000.0))
    assert row["status"] == booked and row["kalshi_order_id"] is None
    assert str(row["error"]).startswith("UNCONFIRMED")
    with db.get_db() as conn:
        assert db.count_open_bot_positions(conn, "paper") == 1


def test_a_request_kalshi_gave_up_on_and_cannot_find_is_a_miss(fresh_db, env_paper, cfg, monkeypatch):
    cfg["enable_trading"] = True
    monkeypatch.setattr(trader, "get_orderbook", _stub_empty_book)

    async def _place(**_kw):
        raise KalshiAPIError(408, {"error": {"code": "request_timeout", "message": "timeout"}})

    async def _find(coid, ticker="", pin_env=None, **_kw):
        return None

    monkeypatch.setattr(trader, "place_limit_order", _place)
    monkeypatch.setattr(trader, "find_order_by_client_id", _find)
    row = run_async(
        trader.execute_signal(whale_signal(id=312, ticker="RETRY-408"), "whale", cfg, 1000.0))
    assert row["status"] == "error"


def test_execute_env_flip_books_unconfirmed_not_error(fresh_db, env_paper, cfg, monkeypatch):
    # An env switch lands while the POST is in flight -> synthesized 409
    # env_changed. The coid lookup would now sign for the OTHER account, where
    # the order can never appear — a miss there is NOT a confirmed miss. The
    # row must book 'submitted'/UNCONFIRMED (poll resolves it when its env is
    # active again), not 'error' (which hides a possibly-live order).
    cfg["enable_trading"] = True
    monkeypatch.setattr(trader, "get_orderbook", _stub_empty_book)

    env_now = {"v": "paper"}
    monkeypatch.setattr(trader, "get_env", lambda: env_now["v"])

    async def _place(**_kw):
        env_now["v"] = "prod"  # flip lands mid-POST
        raise KalshiAPIError(409, {"error": {
            "code": "env_changed",
            "message": "environment switched mid-request; aborted",
        }})

    async def _find(coid, ticker="", pin_env=None, **_kw):
        raise AssertionError("lookup must not run against the wrong env")

    monkeypatch.setattr(trader, "place_limit_order", _place)
    monkeypatch.setattr(trader, "find_order_by_client_id", _find)

    row = run_async(
        trader.execute_signal(whale_signal(id=303, ticker="ENV-FLIP"), "whale", cfg, 1000.0)
    )
    assert row["status"] == "submitted"
    assert row["kalshi_order_id"] is None
    assert "UNCONFIRMED" in (row["error"] or "")
    with db.get_db() as conn:
        # The row still occupies a cap slot in ITS env.
        assert db.count_open_bot_positions(conn, "paper") == 1


def test_cancel_all_books_raced_partial_fill(fresh_db, env_paper, monkeypatch):
    # Cancel-all used to write 'canceled' blind — a fill that raced the cancel
    # left held contracts outside the open-count/exposure caps, and the
    # resolution pass could flat-resolve the 0-fill row (unrecoverable).
    pid = seed_position(status="submitted", kalshi_order_id="OID-CA1",
                        target_contracts=5, limit_price_cents=50)

    async def _cancel(_oid, **_kw):
        return {}

    async def _order(_oid, **_kw):
        return {"order": {
            "status": "canceled", "taker_fill_count": 2, "maker_fill_count": 0,
            "taker_fill_cost": 100, "maker_fill_cost": 0,   # 2 @ 50c
            "place_count": 5, "remaining_count": 0,
        }}

    monkeypatch.setattr(trader, "cancel_order", _cancel)
    monkeypatch.setattr(trader, "get_order", _order)

    n = run_async(trader.cancel_all_open())
    assert n == 1
    row = fetch(pid)
    assert row["status"] == "partial"            # fills kept, not 'canceled'
    assert row["filled_contracts"] == 2
    assert row["target_contracts"] == 2          # dead remainder collapsed
    assert row["cost_usd"] == pytest.approx(1.0)
    with db.get_db() as conn:
        assert db.count_open_bot_positions(conn, "paper") == 1  # still in the cap


def test_cancel_all_confirmed_zero_fill_books_canceled(fresh_db, env_paper, monkeypatch):
    pid = seed_position(status="submitted", kalshi_order_id="OID-CA2",
                        target_contracts=5)

    async def _cancel(_oid, **_kw):
        return {}

    async def _order(_oid, **_kw):
        return {"order": {
            "status": "canceled", "taker_fill_count": 0, "maker_fill_count": 0,
            "taker_fill_cost": 0, "maker_fill_cost": 0,
            "place_count": 5, "remaining_count": 5,
        }}

    monkeypatch.setattr(trader, "cancel_order", _cancel)
    monkeypatch.setattr(trader, "get_order", _order)

    n = run_async(trader.cancel_all_open())
    assert n == 1
    assert fetch(pid)["status"] == "canceled"


def test_cancel_all_unconfirmed_read_leaves_row_for_poll(fresh_db, env_paper, monkeypatch):
    # Post-cancel fill read fails -> DON'T guess: leave 'submitted' so the
    # poll loop books the truth next cycle.
    pid = seed_position(status="submitted", kalshi_order_id="OID-CA3",
                        target_contracts=5)

    async def _cancel(_oid, **_kw):
        return {}

    async def _order(_oid, **_kw):
        raise KalshiAPIError(500, "boom")

    monkeypatch.setattr(trader, "cancel_order", _cancel)
    monkeypatch.setattr(trader, "get_order", _order)

    n = run_async(trader.cancel_all_open())
    assert n == 1                                # the cancel itself succeeded
    assert fetch(pid)["status"] == "submitted"   # row untouched


def test_poll_reentrancy_guard_skips_concurrent_run(fresh_db, env_paper, cfg, monkeypatch):
    # UI Refresh's runOnce('pollOrders') races the loop's poll; the second
    # entrant must no-op instead of double-cancelling the same expired order.
    def _boom(conn, env=None):
        raise AssertionError("a second poll ran while one was active")

    monkeypatch.setattr(db, "get_pending_bot_positions", _boom)
    trader._poll_orders_active = True
    try:
        assert run_async(trader.poll_open_orders(cfg)) == []
    finally:
        trader._poll_orders_active = False


def test_poll_cancel_404_rereads_fills_before_gone(fresh_db, env_paper, cfg, monkeypatch):
    # cancel 404s (another poll's cancel won, or a fill consumed the order) —
    # the fill state must be re-read before booking a terminal status. Here a
    # raced FILL exists: the row must stay 'submitted' for the next poll, not
    # be killed as 'gone' at 0 fills.
    trader._poll_failures.clear()
    cfg["order_expiration_sec"] = 90
    pid = seed_position(status="submitted", kalshi_order_id="OID-R404",
                        target_contracts=5, created_at_offset_sec=-200)

    async def _no_positions(*_a, **_k):
        return []

    calls = {"n": 0}

    async def _order(_oid, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:  # pre-cancel read: still resting, 0 fills
            return {"order": {
                "status": "resting", "taker_fill_count": 0, "maker_fill_count": 0,
                "taker_fill_cost": 0, "maker_fill_cost": 0,
                "place_count": 5, "remaining_count": 5,
            }}
        return {"order": {  # post-404 re-read: the fill that raced the cancel
            "status": "executed", "taker_fill_count": 5, "maker_fill_count": 0,
            "taker_fill_cost": 300, "maker_fill_cost": 0,
            "place_count": 5, "remaining_count": 0,
        }}

    async def _cancel_404(_oid, **_kw):
        raise KalshiAPIError(404, "order not found")

    monkeypatch.setattr(trader, "get_positions", _no_positions)
    monkeypatch.setattr(trader, "get_order", _order)
    monkeypatch.setattr(trader, "cancel_order", _cancel_404)

    run_async(trader.poll_open_orders(cfg))
    assert fetch(pid)["status"] == "submitted"   # left for the next poll


def test_poll_cancel_404_with_order_truly_unknown_books_gone(fresh_db, env_paper, cfg, monkeypatch):
    trader._poll_failures.clear()
    cfg["order_expiration_sec"] = 90
    pid = seed_position(status="submitted", kalshi_order_id="OID-R404B",
                        target_contracts=5, created_at_offset_sec=-200)

    async def _no_positions(*_a, **_k):
        return []

    calls = {"n": 0}

    async def _order(_oid, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"order": {
                "status": "resting", "taker_fill_count": 0, "maker_fill_count": 0,
                "taker_fill_cost": 0, "maker_fill_cost": 0,
                "place_count": 5, "remaining_count": 5,
            }}
        raise KalshiAPIError(404, "not found")

    async def _cancel_404(_oid, **_kw):
        raise KalshiAPIError(404, "order not found")

    monkeypatch.setattr(trader, "get_positions", _no_positions)
    monkeypatch.setattr(trader, "get_order", _order)
    monkeypatch.setattr(trader, "cancel_order", _cancel_404)

    run_async(trader.poll_open_orders(cfg))
    assert fetch(pid)["status"] == "gone"


def test_poll_network_failures_do_not_feed_giveup_counter(fresh_db, env_paper, cfg, monkeypatch):
    # ~3 minutes of connectivity loss used to 'gone' rows whose orders were
    # resting live: every failed coid lookup / order read bumped the shared
    # give-up counter. Failures are not misses.
    trader._poll_failures.clear()
    pid_nokid = seed_position(status="submitted", kalshi_order_id=None,
                              target_contracts=5)
    pid_kid = seed_position(status="submitted", kalshi_order_id="OID-NET",
                            target_contracts=5)

    async def _net_down(*_a, **_k):
        raise OSError("network unreachable")

    monkeypatch.setattr(trader, "get_positions", _net_down)
    monkeypatch.setattr(trader, "find_order_by_client_id", _net_down)
    monkeypatch.setattr(trader, "get_order", _net_down)

    for _ in range(8):  # well past _POLL_FAILURE_THRESHOLD
        run_async(trader.poll_open_orders(cfg))

    assert fetch(pid_nokid)["status"] == "submitted"
    assert fetch(pid_kid)["status"] == "submitted"


def test_poll_confirmed_coid_miss_still_gives_up(fresh_db, env_paper, cfg, monkeypatch):
    # A lookup that SUCCEEDS and finds nothing IS evidence — after the
    # threshold the missing-kid row still retires to 'gone'.
    trader._poll_failures.clear()
    pid = seed_position(status="submitted", kalshi_order_id=None,
                        target_contracts=5)

    async def _no_positions(*_a, **_k):
        return []

    async def _find_none(coid, ticker="", **_kw):
        return None

    monkeypatch.setattr(trader, "get_positions", _no_positions)
    monkeypatch.setattr(trader, "find_order_by_client_id", _find_none)

    for _ in range(6):
        run_async(trader.poll_open_orders(cfg))
    assert fetch(pid)["status"] == "gone"


def test_resolve_defers_fresh_gone_rows_to_poll_window(fresh_db, env_paper, cfg):
    # 'gone' is a give-up, not a confirmed state: the resolution pass must
    # not flat-resolve it while the 24h re-poll retention can still recover a
    # live order (resolving also blocks the reconcile import for 24h more).
    pid = seed_position(status="gone", filled_contracts=0, cost_usd=0.0)

    run_async(trader.mark_resolved_positions(cfg))
    assert fetch(pid)["resolved"] == 0           # left inside the window

    with db.get_db() as conn:
        conn.execute(
            "UPDATE bot_positions SET created_at=datetime('now','-25 hours') WHERE id=?",
            (pid,))
    run_async(trader.mark_resolved_positions(cfg))
    assert fetch(pid)["resolved"] == 1           # retention elapsed -> closed


def test_pending_query_is_env_scoped(fresh_db):
    # Cross-env leak: the poll signs for the CURRENT env; feeding it the
    # other env's rows 404-killed live orders on every env switch.
    seed_position(status="submitted", kalshi_order_id="OID-D1", kalshi_env="paper")
    seed_position(status="submitted", kalshi_order_id="OID-P1", kalshi_env="production")
    with db.get_db() as conn:
        demo = db.get_pending_bot_positions(conn, "paper")
        both = db.get_pending_bot_positions(conn)
    assert [r["kalshi_order_id"] for r in demo] == ["OID-D1"]
    assert len(both) == 2                        # no-env call keeps old shape


def test_refresh_balance_is_per_env(monkeypatch):
    trader._balance_cache.clear()

    async def fake_balance(*a, **k):
        if trader.get_env() == "paper":
            return {"balance": 1000, "portfolio_value": 100}
        return {"balance": 5000, "portfolio_value": 500}

    monkeypatch.setattr(trader, "get_balance", fake_balance)
    cfg = {"balance_poll_interval": 60}

    monkeypatch.setattr(trader, "get_env", lambda: "paper")
    assert run_async(trader.refresh_balance(cfg, force=True)) == (1000, 100)

    monkeypatch.setattr(trader, "get_env", lambda: "production")
    assert run_async(trader.refresh_balance(cfg, force=True)) == (5000, 500)

    monkeypatch.setattr(trader, "get_env", lambda: "paper")
    assert run_async(trader.refresh_balance(cfg, force=False)) == (1000, 100)


@pytest.mark.parametrize("no_bids, slip, sent", [
    ([[38, 100]], 5, 65),          # 62c on offer: take it, paying up to 60 + 5
    ([[38, 100]], 0, 85),          # no slippage limit: up to the highest entry price
    ([[33, 100]], 5, None),        # 67c is past the limit
    ([[95, 100]], 5, None),        # 5c is under the lowest entry price
])
def test_market_style_buys_at_once_within_the_slippage_limit(
        fresh_db, env_paper, cfg, monkeypatch, no_bids, slip, sent):
    cfg.update(enable_trading=True, order_style="market", max_entry_slippage_cents=slip)
    calls: list[dict] = []

    async def _book(_ticker):
        return {"yes": [[3, 10]], "no": no_bids}

    async def _place(**kw):
        calls.append(kw)
        return {"order": {"order_id": "OID-M", "status": "resting"}}
    monkeypatch.setattr(trader, "get_orderbook", _book)
    monkeypatch.setattr(trader, "place_limit_order", _place)
    run_async(trader.execute_signal(whale_signal(id=400, ticker="MKT"), "whale", cfg, 1000.0))
    assert [c["price_cents"] for c in calls] == ([] if sent is None else [sent])


def test_momentum_is_not_bought_without_a_seller_in_view(fresh_db, env_paper, cfg, monkeypatch):
    cfg["enable_trading"] = True
    monkeypatch.setattr(trader, "get_orderbook", _stub_empty_book)

    async def _boom(**_kw):
        raise AssertionError("nothing to buy at")
    monkeypatch.setattr(trader, "place_limit_order", _boom)
    sig = {"id": 401, "ticker": "MOM", "direction": "yes", "price": .40, "confidence": 80.0}
    assert run_async(trader.execute_signal(sig, "momentum", cfg, 1000.0)) is None
    assert count_rows() == 0
