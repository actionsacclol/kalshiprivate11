"""Backtest the bot's own past orders and compare with what really happened.

A backtest is only as good as its idea of fills, stops and prices, and nothing
in it can show that it is wrong. These orders can: Kalshi filled them or did not.
So each one is replayed as it was sent (same market, side, limit, size, moment
and exit rules) and the two results are put side by side. The entry decision is
not tested here, only what the market did with the order.

Read-only. An order without recorded prices around it is counted as not checked,
never as a match.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

import crypto15m_trader
import db
import latency
import price_tape
import replay

# A price further away than this says nothing about the moment the order was sent.
_NEAR_SEC = 30.0
# Pairs hold two legs and scripts sell by their own code: neither is one order
# with the engine's exits.
_ENDINGS = ("stop_loss", "take_profit", "settlement", "unfilled_expired")
_SHOWN = 50
# "Backtests match your results" needs all of these. A small average alone is
# not agreement: 15 orders filled only in the test and 15 only for real came
# out at 0.0c and read as a match.
ENOUGH_ORDERS = 30           # filled for you or in the test: fewer is one or two lucky fills
MOSTLY = 0.8                 # share of orders that must agree on fill, and on ending
SMALL_GAP_CENTS = 0.5        # the average gap per contract traded, either way
TYPICAL_GAP_CENTS = 2.0      # the average size of the gap, per contract traded

VERDICT_TITLES = {
    "too-few": "Too few orders to judge",
    "nothing-filled": "No filled orders to compare",
    "better": "Backtests look better than your results",
    "worse": "Backtests look worse than your results",
    "fills-differ": "Backtests fill different orders than you got",
    "exits-differ": "Backtests end trades differently than yours did",
    "orders-differ": "Backtests are off order by order",
    "match": "Backtests match your results",
}


def _orders(since_days: int) -> list[dict]:
    with db.get_db() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT * FROM crypto15m_positions
               WHERE resolved = 1 AND kalshi_env IN ('production', 'paper')
                 AND status != 'error' AND COALESCE(exit_reason, '') != 'never_placed'
                 AND created_at >= datetime('now', ?)
               ORDER BY id""", (f"-{int(since_days)} days",))]


def _comparable(row: dict) -> bool:
    filled = int(row["filled_contracts"] or 0) > 0
    return (not row["script_id"] and row["strategy"] != "pair" and row["exit_reason"] in _ENDINGS
            and int(row["target_contracts"] or 0) > 0
            and (not filled or (row["pnl_usd"] is not None and row["avg_entry_cents"] is not None)))


def _sent(row: dict) -> Optional[float]:
    if row.get("sent_ms"):
        return row["sent_ms"] / 1000.0
    at = replay._epoch(row["created_at"])      # older rows only know the second
    return None if at is None else at + 0.5


def _replay_one(row: dict, cfg: dict, ticks: list[dict], tape: Any,
                delay: float) -> tuple[Optional[dict], bool]:
    """(what a backtest says about this order, was it detailed), or (None, _) when
    the recording cannot say. A dict without `cents` is an order that never filled."""
    sent, ticker, side = _sent(row), row["ticker"], row["side"]
    if sent is None:
        return None, False
    run = replay._Replay(cfg, tape_of=lambda _t: tape, delay=delay)
    run.feed({ticker: ticks}, [], lambda _k, t: t)       # registers the market
    if ticker not in run.meta:
        return None, False
    priced = tape is not None and tape.quote_at(sent + delay) != (None, None)
    # Detailed = the live order book. Paper's snapshots a few seconds apart have
    # a price at that moment too, and were counted as detailed. So was a book
    # that had stopped being recorded up to 30 s before (replay._behind).
    detailed = (priced and replay.tape_kind(tape) == "taped"
                and not replay._behind(tape, sent + delay, run.meta[ticker]["close"]))
    near = min(ticks, key=lambda t: abs((replay._row_epoch(t) or 0.0) - sent))
    if not priced and abs((replay._row_epoch(near) or 0.0) - sent) > _NEAR_SEC:
        return None, False
    asset_of = replay._asset_reader({ticker: ticks}, cfg)
    close = run.meta[ticker]["close"]
    expires = close - run.cancel_lead
    if row["strategy"] in crypto15m_trader._MARKETABLE_STRATEGIES:
        expires = min(expires, sent + crypto15m_trader._PAIR_ENTRY_TTL_SEC)
    run._send({"tape": tape, "seen": sent + delay, "ticker": ticker, "asset": row["asset"],
               "side": side, "status": "resting", "contracts": int(row["target_contracts"]),
               "limit": row["entry_limit_cents"] / 100.0, "expires": expires,
               "minsLeft": (close - sent) / 60.0},
              replay._side_ask(asset_of(ticker, near), side), sent, row["created_at"])
    for t in ticks:
        now = replay._row_epoch(t)
        if now is None or now <= sent:
            continue
        run._catch_up(now)
        if ticker in run.live and now < close:
            run._on_tick(ticker, t, now, asset_of)
    run.finish()
    if run.st["blind"] or run.st["exitUnknown"]:
        return None, detailed              # it had to guess the end
    if not run.trades:
        return {"cents": None, "contracts": 0, "exit": "unfilled_expired", "pnlUsd": 0.0}, detailed
    t = run.trades[0]
    return {"cents": t["costCents"], "contracts": t["contracts"],
            "exit": t["exitReason"], "pnlUsd": t["pnlUsd"]}, detailed


def _real(row: dict) -> dict:
    n = int(row["filled_contracts"] or 0)
    return {"cents": round(float(row["avg_entry_cents"]), 1) if n else None, "contracts": n,
            "exit": row["exit_reason"] if n else "unfilled_expired",
            "pnlUsd": round(float(row["pnl_usd"]), 4) if n else 0.0}


def _mean(values: list[float]) -> Optional[float]:
    return round(sum(values) / len(values), 2) if values else None


def _verdict(s: dict) -> Optional[dict]:
    """What the comparison shows, or None when nothing was checked. The card
    draws it by `id` (RealityCheckCard.tsx) and works nothing out itself.

    "match" only when the orders agree one by one: the same ones filled, they
    ended the same way, and the money per contract traded is close both on
    average and for a typical order. Otherwise it names what disagrees."""
    if not s["checked"]:
        return None
    gap, typical = s["gapPerTradedCents"], s["typicalGapCents"]
    fills = f"filled or not agrees on {s['sameFill']} of {s['checked']} orders"
    ends = f"the ending agrees on {s['sameExit']} of {s['bothFilled']} orders filled on both sides"
    if s["checked"] < ENOUGH_ORDERS:
        vid, reason = "too-few", f"{s['checked']} orders checked; {ENOUGH_ORDERS} or more give a fair comparison."
    elif gap is None:
        vid, reason = "nothing-filled", "None of the checked orders filled, for you or in the backtest."
    elif s["filled"] < ENOUGH_ORDERS:
        # 95 orders that filled for nobody agree on everything and compare
        # nothing: 5 filled ones behind them read as "match", in green.
        vid = "too-few"
        reason = (f"{s['checked']} orders checked, but only {s['filled']} of them filled, for you or in "
                  f"the backtest. {ENOUGH_ORDERS} or more filled orders give a fair comparison.")
    elif abs(gap) >= SMALL_GAP_CENTS:
        vid = "better" if gap > 0 else "worse"
        reason = (f"For the same orders the backtest made {abs(gap):.1f}¢ per contract traded "
                  f"{'more' if gap > 0 else 'less'} than you got; {fills}.")
    elif s["sameFill"] < MOSTLY * s["checked"]:
        vid = "fills-differ"
        reason = (f"The totals are close, but {fills}: {s['onlyTest']} filled only in the backtest "
                  f"and {s['onlyReal']} only for you.")
    elif s["bothFilled"] and s["sameExit"] < MOSTLY * s["bothFilled"]:
        vid, reason = "exits-differ", f"The totals are close, but {ends}."
    elif typical >= TYPICAL_GAP_CENTS:
        vid = "orders-differ"
        reason = (f"The totals are close only because the errors cancel: a typical order is "
                  f"{typical:.1f}¢ per contract away from what you got.")
    else:
        vid = "match"
        reason = (f"{fills[0].upper()}{fills[1:]}, " + (f"{ends}, " if s["bothFilled"] else "")
                  + f"and a typical order is within {typical:.1f}¢ per contract of what you got.")
    return {"id": vid, "title": VERDICT_TITLES[vid], "reason": reason,
            "tone": {"match": "good", "better": "bad"}.get(vid, "warn"),
            "needOrders": ENOUGH_ORDERS}


def _summary(pairs: list[dict], orders: int) -> dict:
    both = [p for p in pairs if p["real"]["contracts"] and p["test"]["contracts"]]
    ordered = sum(p["ordered"] for p in pairs)
    # Contracts that traded for you or in the backtest. The backtest's own edge
    # is per contract traded, and with resting orders most of what is ordered
    # never trades: 2c per traded contract too good showed as 0.4c.
    traded = sum(max(p["real"]["contracts"], p["test"]["contracts"]) for p in pairs)
    real, test = (sum(p[k]["pnlUsd"] for p in pairs) for k in ("real", "test"))
    apart = sum(abs(p["test"]["pnlUsd"] - p["real"]["pnlUsd"]) for p in pairs)
    out = {
        "orders": orders, "checked": len(pairs),
        # Filled for you, in the backtest, or both: what a verdict can rest on.
        "filled": sum(bool(p["real"]["contracts"] or p["test"]["contracts"]) for p in pairs),
        "detailed": sum(p["detailed"] for p in pairs),
        "sameFill": sum(bool(p["real"]["contracts"]) == bool(p["test"]["contracts"]) for p in pairs),
        "onlyReal": sum(bool(p["real"]["contracts"] and not p["test"]["contracts"]) for p in pairs),
        "onlyTest": sum(bool(p["test"]["contracts"] and not p["real"]["contracts"]) for p in pairs),
        "bothFilled": len(both),
        "sameExit": sum(p["real"]["exit"] == p["test"]["exit"] for p in both),
        # Positive: you paid more than the backtest thought.
        "entryGapCents": _mean([p["real"]["cents"] - p["test"]["cents"] for p in both]),
        "realPnlUsd": round(real, 2) if pairs else None,
        "testPnlUsd": round(test, 2) if pairs else None,
        # Per contract ordered. Positive: the backtest promised more than you got.
        "tooGoodCents": round((test - real) / ordered * 100.0, 2) if ordered else None,
        "traded": traded,
        # The same per contract traded, and the average SIZE of the gap order by
        # order, which opposite errors cannot cancel.
        "gapPerTradedCents": round((test - real) / traded * 100.0, 2) if traded else None,
        "typicalGapCents": round(apart / traded * 100.0, 2) if traded else None,
        "rows": pairs[-_SHOWN:][::-1],
    }
    out["verdict"] = _verdict(out)
    return out


def run(cfg: dict, *, since_days: int = 60,
        tape_of: Optional[Callable[[str], Any]] = None, delay: Optional[float] = None) -> dict:
    """{"live": summary, "paper": summary}; the two never mix, because Paper's
    fills are themselves a simulation."""
    rows = _orders(since_days)
    if delay is None:
        speed = latency.summary()
        delay = speed["delayMs"] / 1000.0 if speed else 0.0
    if tape_of is None:
        tape_of = price_tape.loader(cache_size=2 * replay._CHUNK)
    runners = crypto15m_trader._resolve_runners(cfg)
    wanted = {r["ticker"] for r in rows if _comparable(r)}
    # A day more than asked: an order can be sent just inside the limit in a
    # market whose first prices lie just outside it.
    markets = [m for m in replay._settled_markets("production", since_days + 1) if m["ticker"] in wanted]
    ticks: dict[str, list[dict]] = {}
    for part in replay._chunks(markets, replay._CHUNK):
        got = replay._read_ticks("production", since_days + 1, part)
        replay._with_decisions(got)
        ticks.update(got)

    pairs: dict[bool, list[dict]] = {True: [], False: []}
    count = {True: 0, False: 0}
    for row in rows:
        paper = bool(row["dry_run"]) or row["kalshi_env"] == "paper"
        count[paper] += 1
        if not _comparable(row) or not ticks.get(row["ticker"]):
            continue
        base = crypto15m_trader._runner_cfg_for(row, runners, cfg)
        # Every coin, whatever is switched on today: this order was sent.
        own = {**crypto15m_trader._with_mgmt_snapshot(row, base), "crypto15m_assets": None}
        test, detailed = _replay_one(row, own, ticks[row["ticker"]], tape_of(row["ticker"]), delay)
        if test is None:
            continue
        pairs[paper].append({
            "id": row["id"], "at": row["created_at"], "asset": row["asset"], "side": row["side"],
            "ordered": int(row["target_contracts"]), "limitCents": row["entry_limit_cents"],
            "detailed": detailed, "real": _real(row), "test": test})
    return {"sinceDays": since_days, "ranAt": int(time.time()),
            "live": _summary(pairs[False], count[False]),
            "paper": _summary(pairs[True], count[True])}
