"""What Kalshi charges on a trade, by series.

The app had one formula for everything: 0.07 x P x (1 - P) a contract, the
taker fee of Kalshi's general table. Read from Kalshi's public list of series
on 2026-12-25 (18,356 of them):

  * 18,178  `quadratic`, multiplier 1: that formula for an order that trades
            at once, and NOTHING for an order that waits and is filled later.
  *    160  `quadratic_with_maker_fees` (the big sports leagues, the Fed and
            CPI markets and more; about 40% of all volume ever traded): the
            same taker fee, and a quarter of it on an order that waits.
  *      3  `quadratic_with_combo_maker_fees` (combos): half of it on one that
            waits.
  *     14  multiplier 0 (KXBTCY, KXETHY, ...): no fee at all.
  *      1  multiplier 0.5.

So the ticket quoted the full fee for an order that would pay none or a
quarter, charged a fee on markets that have none, and a Paper order that
waited was booked with the taker fee. The 15-minute crypto series are plain
`quadratic` x 1, where the 15m engine's own rule (taker fee, nothing for a
resting order) was already right.

The whole list is 24 MB, so it is never downloaded. A series is learned from
its own record (1.6 KB, `learn`, at most once a day) or from any series
record that passes through `kalshi_api.fetch_series`. An event can override
its series (`note_event`) and a market can have its fee waived until a time
(`note_market`). A series nobody has read yet is NOT known: it gets the
general taker formula, a resting order on it gets the quarter (the dearer of
the two usual cases), and `describe` says it is an estimate.

`flat` is in Kalshi's list of fee types and on no series today; its table is
not in the API, so it is treated as not known.

Rounding is the caller's: `tick=0.01` (up to the next cent per order) for
every live check, as before.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Optional

import backtest as _bt

TAKER_COEFF = _bt.DEFAULT_FEE_COEFF
# The share of the taker fee an order pays when it WAITED and was filled later
# (Kalshi's API reference, Series.fee_type).
MAKER_SHARE = {
    "quadratic": 0.0,
    "quadratic_with_maker_fees": 0.25,
    "quadratic_with_combo_maker_fees": 0.5,
}
# A waiting order on a series not read yet: the dearer usual case.
UNKNOWN_MAKER_SHARE = 0.25
KEEP_SEC = 24 * 3600.0
_LEARN_DEADLINE_SEC = 3.0
_MAX = 5000

_series: dict[str, tuple[str, float, float]] = {}          # series -> (type, multiplier, learned at)
_events: dict[str, tuple[str, float, float]] = {}          # event -> the same, an override
_waived: dict[str, float] = {}                             # market -> epoch its waiver ends
_tried: dict[str, float] = {}                              # series -> last failed learn


def reset() -> None:
    _series.clear()
    _events.clear()
    _waived.clear()
    _tried.clear()


def series_of(ticker: Any) -> str:
    return str(ticker or "").strip().upper().split("-")[0]


def _clean(fee_type: Any, multiplier: Any) -> Optional[tuple[str, float]]:
    ft = str(fee_type or "").strip().lower()
    try:
        mult = float(multiplier)
    except (TypeError, ValueError):
        return None
    if ft not in MAKER_SHARE or not (0.0 <= mult <= 10.0):
        return None                 # `flat`, a new type, a number that cannot be one
    return ft, mult


def _put(table: dict, key: str, value: tuple) -> None:
    if key and (key in table or len(table) < _MAX):
        table[key] = value


def note_series(rec: Any) -> None:
    """Learn a series' fee from its record, wherever it was read."""
    if not isinstance(rec, dict):
        return
    got = _clean(rec.get("fee_type"), rec.get("fee_multiplier"))
    key = series_of(rec.get("ticker"))
    if got and key:
        _put(_series, key, (*got, time.time()))


def note_event(ev: Any) -> None:
    """An event's own fee, when Kalshi set one over its series'. A record
    without one clears what was known: the override was lifted."""
    if not isinstance(ev, dict):
        return
    key = str(ev.get("event_ticker") or "").strip().upper()
    if not key:
        return
    got = _clean(ev.get("fee_type_override"), ev.get("fee_multiplier_override"))
    if got:
        _put(_events, key, (*got, time.time()))
    else:
        _events.pop(key, None)


def note_market(m: Any) -> None:
    """A market whose fee is waived until a time pays none before it."""
    if not isinstance(m, dict):
        return
    key = str(m.get("ticker") or "").strip().upper()
    raw = m.get("fee_waiver_expiration_time")
    if not key:
        return
    until = None
    if raw:
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            until = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
        except ValueError:
            until = None
    if until and until > time.time():
        _put(_waived, key, until)
    else:
        _waived.pop(key, None)


def schedule(ticker: Any, event: Any = None, now: Optional[float] = None) -> Optional[tuple[str, float]]:
    """(fee type, multiplier) for a market or series ticker, or None when it
    has not been read in the last day."""
    now = time.time() if now is None else now
    ev = _events.get(str(event or "").strip().upper())
    if ev and now - ev[2] <= KEEP_SEC:
        return ev[0], ev[1]
    s = _series.get(series_of(ticker))
    if s and now - s[2] <= KEEP_SEC:
        return s[0], s[1]
    return None


async def learn(ticker: Any) -> Optional[tuple[str, float]]:
    """Read the series' record if its fee is not known: one small public
    request, at most 3 s, and never an error. A failed read is not tried again
    for a minute."""
    key = series_of(ticker)
    got = schedule(key)
    if got or not key:
        return got
    if time.time() - _tried.get(key, 0.0) < 60.0:
        return None
    try:
        import kalshi_api
        # Its cache has no age: an entry kept for longer than a day is read
        # again here, or a fee Kalshi changed would never arrive.
        kalshi_api._series_cache.pop(key, None)
        rec = await asyncio.wait_for(kalshi_api.fetch_series(key), timeout=_LEARN_DEADLINE_SEC)
        note_series(rec if isinstance(rec, dict) and rec.get("ticker") else
                    ({**rec, "ticker": key} if isinstance(rec, dict) else None))
    except Exception:
        pass
    got = schedule(key)
    if not got:
        _put(_tried, key, time.time())
    return got


def waived(ticker: Any, now: Optional[float] = None) -> bool:
    until = _waived.get(str(ticker or "").strip().upper())
    return bool(until and until > (time.time() if now is None else now))


def coeff(ticker: Any = None, *, maker: bool = False, event: Any = None) -> tuple[float, bool]:
    """(the number in front of C x P x (1 - P), is it Kalshi's own). Not
    known: the general taker rate, and for a waiting order a quarter of it."""
    if ticker and waived(ticker):
        return 0.0, True
    got = schedule(ticker, event) if ticker else None
    if got is None:
        return TAKER_COEFF * (UNKNOWN_MAKER_SHARE if maker else 1.0), False
    fee_type, mult = got
    return TAKER_COEFF * mult * (MAKER_SHARE[fee_type] if maker else 1.0), True


def fee_usd(price_cents: float, contracts: float, ticker: Any = None, *,
            maker: bool = False, event: Any = None, tick: float = 0.01) -> float:
    """The fee on `contracts` at `price_cents`, in dollars, rounded UP to
    `tick` for the order. `maker`: the order waited and was filled later."""
    c, _known = coeff(ticker, maker=maker, event=event)
    n = max(0.0, float(contracts or 0))
    if c <= 0 or n <= 0:
        return 0.0
    p = max(0.01, min(0.99, float(price_cents) / 100.0))
    per = _bt.kalshi_fee_per_contract(p, fee_coeff=c, contracts=max(1, n), tick=tick)
    return round(per * n, 4 if tick < 0.01 else 2)


def describe(ticker: Any, event: Any = None) -> dict:
    """What is known about a market's fee, for the ticket and for agents."""
    got = schedule(ticker, event)
    if ticker and waived(ticker):
        return {"known": True, "feeType": got[0] if got else None, "multiplier": 0.0,
                "restingShare": 0.0, "waived": True}
    if got is None:
        return {"known": False, "feeType": None, "multiplier": None,
                "restingShare": None, "waived": False}
    return {"known": True, "feeType": got[0], "multiplier": got[1],
            "restingShare": MAKER_SHARE[got[0]], "waived": False}
