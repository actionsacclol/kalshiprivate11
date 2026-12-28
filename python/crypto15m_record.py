from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import crypto15m
import db
import kalshi_auth
import outside_data
import price_tape
import scanner

logger = logging.getLogger(__name__)

CAPTURE_LOOKBACK_MIN = 8.0
# Markets asked about per pass, answered or not: one request to Kalshi, and one
# more to its archive when some are missing from the first.
_RESOLVE_PER_PASS = 50
_RETRY_MAX_SEC = 3600.0


def _settled_up_won(m: dict) -> Optional[bool]:
    """None while unsettled, and for a payout that is neither 0 nor 1."""
    payout = _payout(m)
    return None if payout is None or 0.0 < payout < 1.0 else payout == 1.0


def _payout(m: Optional[dict]) -> Optional[float]:
    """What one YES contract paid, 0..1; None while unsettled."""
    if not isinstance(m, dict):
        return None
    result = (m.get("result") or "").lower()
    if result in ("yes", "no"):
        return 1.0 if result == "yes" else 0.0
    if (m.get("status") or "").lower() not in ("settled", "finalized", "closed", "determined"):
        return None
    dollars = _number(m.get("settlement_value_dollars"))
    if dollars is None:
        cents = _number(m.get("settlement_value"))
        dollars = None if cents is None else cents / 100.0
    return dollars


def _number(v) -> Optional[float]:
    """Kalshi writes the odd settlement value with thousands commas."""
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _settlement(m: dict) -> tuple[Optional[float], Optional[float], Optional[str]]:
    return (_number(m.get("expiration_value")), _number(m.get("floor_strike")),
            m.get("settlement_ts") or None)


def _contradicts(up_won: Optional[bool], value: Optional[float],
                 strike: Optional[float]) -> bool:
    """Kalshi's result and the number it settled on disagree. A tie is no
    evidence: both are rounded."""
    if up_won is None or value is None or strike is None or value == strike:
        return False
    return (value > strike) != up_won


def _late_price(a: dict) -> bool:
    """The price is Kalshi's market list (Live, with no feed and no order book
    this pass): about 25 s old. Saved under the time of the snapshot it would
    hand a backtest a price nobody could trade at, so it is not saved."""
    return a.get("quoteSource") == "list"


def _capture_ticks(snap: dict, env: str) -> int:
    captured = 0
    with db.get_db() as conn:
        for a in snap.get("assets", []):
            if not a.get("hasMarket") or not a.get("ticker") or _late_price(a):
                continue
            db.insert_crypto15m_tick(conn, {
                "ticker": a["ticker"],
                "asset": a["asset"],
                "observed_ms": snap.get("fetchedMs"),
                "mins_left": a.get("minsLeft"),
                "yes_bid": a.get("yesBid"),
                "yes_ask": a.get("yesAsk"),
                "up_prob": a.get("upProb"),
                "spot": a.get("spotUsd"),
                "open_spot": a.get("open15mUsd"),
                "delta_pct": a.get("deltaPct"),
                "macd": a.get("macd"),
                "macd_signal": a.get("macdSignal"),
                "macd_hist": a.get("macdHist"),
                "macd_cross": a.get("macdCross"),
                "rsi": a.get("rsi"),
                "strike": a.get("strikeUsd"),
                "strike_source": a.get("strikeSource"),
                "delta_signed_pct": a.get("deltaSignedPct"),
                "sigma1m": a.get("sigma1m"),
                "model_prob": a.get("modelProb"),
                "edge_net_cents": a.get("edgeNetCents"),
                "settle_prints": a.get("settlePrints"),
                "no_ask": a.get("downAsk"),
                # trend / VWAP fields (Turbine strategy vocabulary)
                "vwap1h": a.get("vwap1h"),
                "ema12": a.get("ema12"),
                "sma20": a.get("sma20"),
                "sma50": a.get("sma50"),
                "price_vs_vwap_pct": a.get("priceVsVwapPct"),
                "ema12_vs_sma20_pct": a.get("ema12VsSma20Pct"),
                "ema1_vs_sma5_pct": a.get("ema1VsSma5Pct"),
                "velocity1m_pct": a.get("velocity1mPct"),
                "change5m_pct": a.get("change5mPct"),
                "change15m_pct": a.get("change15mPct"),
                # The coin's own source ('coinbase-ws+index' = moved onto
                # Kalshi's index, see price_tape.on_snapshot), else the
                # snapshot's label.
                "spot_source": a.get("spotSource") or snap.get("spotSource"),
                # Funding, premium, open interest: one JSON, so a new outside
                # field needs no new column.
                "ext": outside_data.pack(a),
                "kalshi_env": env,
            })
            captured += 1
    return captured


def _capture(snap: dict, env: str) -> int:
    captured = 0
    for a in snap.get("assets", []):
        if not a.get("hasMarket") or not a.get("ticker") or _late_price(a):
            continue
        ml = a.get("minsLeft")
        fav = a.get("favorite")
        if ml is None or ml > CAPTURE_LOOKBACK_MIN or fav not in ("up", "down"):
            continue
        row = {
            "ticker": a["ticker"],
            "asset": a["asset"],
            "series": a.get("series", ""),
            "close_time": a.get("closeTime", ""),
            "mins_left": ml,
            "favorite": fav,
            "favorite_price": a.get("favoritePrice"),
            "entry_cost": a.get("entryCost"),
            "up_prob": a.get("upProb"),
            "delta_pct": a.get("deltaPct"),
            "open_spot": a.get("open15mUsd"),
            "obs_spot": a.get("spotUsd"),
            "macd": a.get("macd"),
            "macd_signal": a.get("macdSignal"),
            "macd_hist": a.get("macdHist"),
            "macd_cross": a.get("macdCross"),
            "rsi": a.get("rsi"),
            "strike": a.get("strikeUsd"),
            "model_prob": a.get("modelProb"),
            "edge_net_cents": a.get("edgeNetCents"),
            "kalshi_env": env,
        }
        with db.get_db() as conn:
            if db.insert_crypto15m_signal(conn, row):
                captured += 1
    return captured


async def record_tick(cfg: dict) -> dict:
    """One snapshot of every live window. Shares crypto15m's 3-second cache."""
    # Market data is production's in either account mode; filing it under the
    # paper scope would hide it from every research reader (they read
    # 'production').
    env = kalshi_auth.PRODUCTION
    out = {"captured": 0, "ticks": 0}
    try:
        snap = await crypto15m.snapshot(cfg)
    except Exception as e:
        logger.debug(f"crypto15m snapshot failed: {e}")
        return out
    # In a thread: the stop-loss timer shares this event loop.
    for key, save in (("ticks", _capture_ticks), ("captured", _capture)):
        try:
            out[key] = await asyncio.to_thread(save, snap, env)
        except Exception as e:
            logger.debug(f"crypto15m {key} not saved: {e}")
    return out


# ───────── outcomes ─────────────────────────────────────────────────────────

_tries: dict[str, tuple[int, float]] = {}      # ticker -> (tries, ask again at)
_backfill_below: Optional[int] = 1 << 62       # None once every old row was asked about


def _due(tickers: list[str]) -> list[str]:
    now = time.monotonic()
    return [t for t in tickers if _tries.get(t, (0, 0.0))[1] <= now][:_RESOLVE_PER_PASS]


def _pending() -> list[str]:
    now = kalshi_auth.server_now()
    with db.get_db() as conn:
        rows = db.unresolved_crypto15m_signals(conn, limit=5000)
    closes = {r["ticker"]: crypto15m._parse_close_epoch(r.get("close_time") or "") for r in rows}
    for gone in _tries.keys() - closes.keys():
        del _tries[gone]
    return [t for t, close in closes.items() if close is None or close <= now]


async def resolve() -> int:
    """Look up how finished windows settled. Every ticker asked about counts
    toward the pass and waits longer each time, so markets that never answer
    cannot be re-requested on every pass."""
    tickers = _due(await asyncio.to_thread(_pending))
    if not tickers:
        return await _backfill_settlements()
    found = await scanner.fetch_markets_anywhere(tickers)
    for t in tickers:
        n = _tries.get(t, (0, 0.0))[0] + 1
        _tries[t] = (n, time.monotonic() + min(_RETRY_MAX_SEC, 10.0 * 2 ** min(n, 10)))
    return await asyncio.to_thread(_save_outcomes, found)


def _save_outcomes(found: dict) -> int:
    done = 0
    with db.get_db() as conn:
        for ticker, m in found.items():
            if _payout(m) is None:
                continue
            up_won = _settled_up_won(m)
            value, strike, at = _settlement(m)
            if _contradicts(up_won, value, strike):
                logger.warning(f"{ticker}: Kalshi's result and its settlement value disagree, "
                               "so backtests leave this window out")
                up_won = None
            db.resolve_crypto15m_signal(
                conn, ticker, None if up_won is None else int(up_won), value, strike, at)
            done += 1
    return done


async def _backfill_settlements() -> int:
    """Rows from before the settlement value was kept: one batch per idle pass,
    each row asked about once per run of the app."""
    global _backfill_below
    if _backfill_below is None:
        return 0

    def _next() -> list[dict]:
        with db.get_db() as conn:
            return db.crypto15m_signals_without_settlement(
                conn, _backfill_below, _RESOLVE_PER_PASS)

    rows = await asyncio.to_thread(_next)
    if not rows:
        _backfill_below = None
        return 0
    found = await scanner.fetch_markets_anywhere([r["ticker"] for r in rows])
    _backfill_below = rows[-1]["id"]

    def _save() -> None:
        with db.get_db() as conn:
            for r in rows:
                m = found.get(r["ticker"])
                if _payout(m) is not None:
                    db.save_crypto15m_settlement(conn, r["ticker"], *_settlement(m))

    await asyncio.to_thread(_save)
    return 0


# ───────── what the Backtest page says about the data ───────────────────────

QUALITY_DAYS = 7
_quality: tuple[float, dict] = (-1e9, {})


def quality() -> dict:
    """How good the recording has been this past week. None = not known yet."""
    global _quality
    if time.monotonic() - _quality[0] < 60:
        return _quality[1]
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=QUALITY_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    hour_ago = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with db.get_db() as conn:
        gaps = [r[0] for r in conn.execute(
            """SELECT gap FROM (
                   SELECT (julianday(observed_at) - julianday(LAG(observed_at) OVER (
                              PARTITION BY ticker ORDER BY observed_at))) * 86400.0 AS gap
                     FROM crypto15m_ticks
                    WHERE observed_at >= ? AND kalshi_env = 'production')
               WHERE gap IS NOT NULL ORDER BY gap""", (since,))]
        # Followed = seen in both its first and its last 90 seconds. Windows
        # still running are not a miss.
        windows, followed = conn.execute(
            """SELECT COUNT(*), SUM(first >= 13.5 AND last <= 1.5) FROM (
                   SELECT MAX(mins_left) AS first, MIN(mins_left) AS last,
                          MAX(observed_at) AS seen
                     FROM crypto15m_ticks
                    WHERE observed_at >= ? AND kalshi_env = 'production'
                    GROUP BY ticker)
               WHERE julianday(seen) + last / 1440.0 < julianday('now')""", (since,)).fetchone()
        stuck = conn.execute(
            """SELECT COUNT(*) FROM crypto15m_signals
                WHERE resolved = 0 AND kalshi_env = 'production' AND close_time < ?""",
            (hour_ago,)).fetchone()[0]
        scans = {r["source"]: r["pct"] for r in conn.execute(
            """SELECT source, 100.0 * SUM(seen_sec) / SUM(gap_sec) AS pct
                 FROM scan_coverage WHERE hour >= ? GROUP BY source HAVING SUM(gap_sec) > 0""",
            (since[:13],))}

    def pct(v) -> Optional[float]:
        return None if v is None else round(v, 1)

    tape = price_tape.status()
    # The trades on it are told apart: a full tape drops them first, and "exact
    # prices since" alone says the same whether or not one trade is left.
    trades = price_tape.prints_status()
    out = {
        "days": QUALITY_DAYS,
        "medianGapSec": round(gaps[len(gaps) // 2], 1) if gaps else None,
        "p90GapSec": round(gaps[int(len(gaps) * 0.9)], 1) if gaps else None,
        "windows": windows,
        "followedPct": pct(100.0 * followed / windows) if windows else None,
        "pendingOverHour": stuck,
        "tape": {"sinceMs": tape["since_ms"], "bytes": tape["bytes"], "markets": tape["markets"]},
        "tapeTrades": {"sinceMs": trades["since_ms"], "markets": trades["markets"],
                       "listed": trades["listed"], "fit": trades["fit"]},
        "whaleTapeSeenPct": pct(scans.get("whale")),
        "momentumTapeSeenPct": pct(scans.get("momentum")),
    }
    _quality = (time.monotonic(), out)
    return out
