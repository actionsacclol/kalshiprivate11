"""The bot's own orders, replayed: the backtest has to answer for its errors."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import db
import price_tape as pt
import reality_check as rc
from config import merge_with_defaults

CLOSE = (datetime.now(timezone.utc) - timedelta(days=2)).replace(hour=12, minute=15, second=0, microsecond=0)
T0 = CLOSE - timedelta(minutes=5)
T = "KXBTC15M-A"


def _stamp(sec):
    return (T0 + timedelta(seconds=sec)).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "db_path", lambda: tmp_path / "krypt.db")
    db.init_db()
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO crypto15m_signals (asset, series, ticker, close_time, resolved, up_won, kalshi_env)
               VALUES ('BTC','KXBTC15M',?,?,1,1,'production')""", (T, CLOSE.strftime("%Y-%m-%dT%H:%M:%SZ")))
        for sec, bid, ask in ((0, .84, .86), (150, .88, .90), (280, .97, .98)):
            conn.execute(
                """INSERT INTO crypto15m_ticks (asset, ticker, observed_at, mins_left, yes_bid, yes_ask,
                   up_prob, kalshi_env) VALUES ('BTC',?,?,?,?,?,?,'production')""",
                (T, _stamp(sec), 5 - sec / 60, bid, ask, (bid + ask) / 2))

    def order(at=0, **kw):
        row = {"asset": "BTC", "series": "KXBTC15M", "ticker": T, "side": "up", "direction": "yes",
               "target_contracts": 10, "filled_contracts": 10, "entry_limit_cents": 86,
               "avg_entry_cents": 86, "cost_usd": 8.6, "client_order_id": f"c{order.n}", "status": "settled",
               "exit_reason": "settlement", "kalshi_env": "production", "strategy": "favorite",
               "sent_ms": int((T0.timestamp() + at) * 1000),
               "mgmt_config": json.dumps({"crypto15m_exit_threshold": 0.4}), **kw}
        pnl = row.pop("pnl", 1.3)
        order.n += 1
        with db.get_db() as conn:
            pid = db.insert_crypto15m_position(conn, row)
            conn.execute("UPDATE crypto15m_positions SET resolved=1, pnl_usd=?, created_at=? WHERE id=?",
                         (pnl, _stamp(at), pid))
    order.n = 0
    return order


def _tape(quotes, trades=(), book=False):
    base = T0.timestamp() * 1000
    rows = [[base + ms, *q, None] for ms, *q in quotes]
    # book: the same rows as the live order book. Only that is "detailed".
    return pt.Tape([] if book else rows, [[base + ms, *t] for ms, *t in trades], rows if book else None)


def _run(tape=None):
    return rc.run(merge_with_defaults({}), since_days=10, tape_of=lambda _t: tape, delay=0.0)


STEADY = [(ms, 840, 860, 50, 50) for ms in range(0, 300_000, 20_000)]


def test_an_order_that_went_as_the_backtest_says(world):
    world()
    s = _run(_tape(STEADY, book=True))["live"]
    assert (s["orders"], s["checked"], s["detailed"], s["sameFill"], s["sameExit"]) == (1, 1, 1, 1, 1)
    assert s["entryGapCents"] == 0 and abs(s["tooGoodCents"]) < 1.5


def test_a_fill_you_never_got_counts_against_the_backtest(world):
    world(filled_contracts=0, avg_entry_cents=None, status="canceled", exit_reason="unfilled_expired", pnl=None)
    s = _run(_tape(STEADY))["live"]
    assert (s["onlyTest"], s["sameFill"], s["realPnlUsd"]) == (1, 0, 0.0)
    assert s["tooGoodCents"] > 10 and s["rows"][0]["real"]["cents"] is None


def test_the_order_keeps_the_exit_rules_it_was_opened_with(world):
    drop = STEADY[:3] + [(ms, 500, 520, 50, 50) for ms in range(60_000, 300_000, 20_000)]
    world(mgmt_config=json.dumps({"crypto15m_exit_threshold": 0.6}))
    world(mgmt_config=json.dumps({"crypto15m_exit_threshold": 0.0}))
    held, stopped = _run(_tape(drop))["live"]["rows"]          # newest first
    assert held["test"]["exit"] == "settlement" and stopped["test"]["exit"] == "stop_loss"


def test_what_cannot_be_checked_is_not_a_match(world):
    world(at=75)                                        # 75 s from the nearest price
    world(strategy="pair")
    world(exit_reason="script_exit", script_id="s")
    world(status="error", exit_reason=None)             # never an order at all
    s = _run()["live"]
    assert (s["orders"], s["checked"]) == (3, 0)
    assert s["realPnlUsd"] is s["tooGoodCents"] is s["entryGapCents"] is None


def test_snapshots_alone_are_not_called_detailed_and_paper_stays_apart(world):
    world(kalshi_env="paper", dry_run=True)
    # Snapshots at the recorder's pace. With the fixture's three alone the position
    # goes 150 s without a price, and such a trade now counts as unchecked.
    with db.get_db() as conn:
        for sec, bid, ask in ((50, .85, .87), (100, .86, .88), (215, .92, .94)):
            conn.execute(
                """INSERT INTO crypto15m_ticks (asset, ticker, observed_at, mins_left, yes_bid, yes_ask,
                   up_prob, kalshi_env) VALUES ('BTC',?,?,?,?,?,?,'production')""",
                (T, _stamp(sec), 5 - sec / 60, bid, ask, (bid + ask) / 2))
    out = _run()
    assert out["live"]["orders"] == 0
    assert (out["paper"]["checked"], out["paper"]["detailed"]) == (1, 0)
