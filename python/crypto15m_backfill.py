"""Backfill the trend/VWAP tick fields for HISTORICAL crypto15m_ticks.

The new indicator columns (priceVsVwapPct, change5mPct, ema12VsSma20Pct, …) are
NULL on every row recorded before they existed, so a rule over them fails closed
in replay (0 trades). This recomputes them by re-fetching Hyperliquid 1-minute
candles ending at each tick's observation time — the SAME source and math the
live path uses — and writes them back.

Efficient + resumable: only rows still missing the fields are processed, grouped
by (asset, minute) so one candle fetch serves every tick in that minute; a
bounded `--limit` lets it run in chunks. Read-mostly on the DB (additive UPDATE
of the new columns only). Never touches trades/positions.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Optional

import httpx

import db as dbmod
import indicators

logger = logging.getLogger("crypto15m_backfill")

_HYPERLIQUID_URL = "https://api.hyperliquid.xyz/info"
_LOOKBACK_MIN = 90  # enough for a 60-min VWAP + a stable MACD warm-up

_NEW_COLS = [
    "vwap1h", "ema12", "sma20", "sma50", "price_vs_vwap_pct",
    "ema12_vs_sma20_pct", "ema1_vs_sma5_pct", "velocity1m_pct",
    "change5m_pct", "change15m_pct",
]

# snapshot key (from indicators.compute) -> tick column
_KEY_TO_COL = {
    "vwap1h": "vwap1h", "ema12": "ema12", "sma20": "sma20", "sma50": "sma50",
    "priceVsVwapPct": "price_vs_vwap_pct", "ema12VsSma20Pct": "ema12_vs_sma20_pct",
    "ema1VsSma5Pct": "ema1_vs_sma5_pct", "velocity1mPct": "velocity1m_pct",
    "change5mPct": "change5m_pct", "change15mPct": "change15m_pct",
}


# Set to 1 on every tick whose trend fields this tool wrote. They come from
# Hyperliquid candles asked for afterwards and end up to a minute before the
# tick, while a live row holds what the engine saw at that second. Without the
# mark the two could not be told apart, and a backtest on old ticks passed
# rebuilt values off as recorded ones. NULL: recorded live, or never filled.
MARK_COL = "indicators_backfilled"


def _ensure_mark(conn) -> None:
    """Add the mark's column where it is missing. Here and not in db.py's list
    of migrations, so the tool marks its rows on any database it is run on."""
    try:
        conn.execute(f"ALTER TABLE crypto15m_ticks ADD COLUMN {MARK_COL} INTEGER")
    except sqlite3.OperationalError:
        pass                   # it is there already


def backfilled(tickers) -> dict[str, tuple[int, int]]:
    """{ticker: (ticks whose trend fields were filled in afterwards, ticks)}
    for a backtest that wants to say what its trend values are. Markets with
    no tick are left out; on a database the tool never ran on, every count of
    backfilled ticks is 0."""
    wanted = list(tickers)
    out: dict[str, tuple[int, int]] = {}
    with dbmod.get_db() as conn:
        marked = any(r[1] == MARK_COL for r in conn.execute("PRAGMA table_info(crypto15m_ticks)"))
        for i in range(0, len(wanted), 500):
            part = wanted[i:i + 500]
            for ticker, filled, n in conn.execute(
                    f"""SELECT ticker, {f"SUM({MARK_COL} IS NOT NULL)" if marked else "0"}, COUNT(*)
                        FROM crypto15m_ticks WHERE ticker IN ({','.join('?' * len(part))})
                        GROUP BY ticker""", part):
                out[ticker] = (int(filled or 0), int(n))
    return out


def _epoch_ms(observed_at: str) -> Optional[int]:
    try:
        dt = datetime.strptime(observed_at[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


async def _fetch_candles(asset: str, client: httpx.AsyncClient, end_ms: int) -> tuple[list[float], list[float]]:
    """(closes, volumes) of the one-minute candles that had CLOSED by end_ms,
    from the 90 minutes before it, oldest→newest. Asked after the fact, the
    candle still open at end_ms comes back finished, and its close is a price
    from up to a minute later: it is left out."""
    body = {"type": "candleSnapshot", "req": {
        "coin": asset, "interval": "1m",
        "startTime": end_ms - _LOOKBACK_MIN * 60_000, "endTime": end_ms}}
    resp = await client.post(_HYPERLIQUID_URL, json=body, timeout=15.0)
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list):
        return [], []
    closes, vols = [], []
    for r in rows:
        if not isinstance(r, dict) or not r.get("c"):
            continue
        try:
            if float(r["t"]) + 60_000 > end_ms + 1:      # `t`: when the candle opened
                continue
        except (KeyError, TypeError, ValueError):
            pass
        try:
            closes.append(float(r["c"]))
        except (TypeError, ValueError):
            continue
        try:
            vols.append(float(r.get("v")) if r.get("v") is not None else 0.0)
        except (TypeError, ValueError):
            vols.append(0.0)
    return closes, vols


def _pending_groups(env: str, since_days: int, limit: int) -> dict[tuple[str, str], list[int]]:
    """(asset, minute) -> [tick ids] for rows still missing the fields."""
    with dbmod.get_db() as conn:
        rows = conn.execute(
            f"""SELECT id, asset, observed_at FROM crypto15m_ticks
                WHERE kalshi_env=? AND price_vs_vwap_pct IS NULL
                  AND observed_at >= datetime('now', ?)
                ORDER BY observed_at DESC""",
            (env, f"-{int(since_days)} days"),
        ).fetchall()
    groups: dict[tuple[str, str], list[int]] = {}
    for r in rows:
        minute = str(r["observed_at"])[:16]  # YYYY-MM-DD HH:MM
        key = (str(r["asset"]), minute)
        groups.setdefault(key, []).append(int(r["id"]))
        if len(groups) >= limit and key not in groups:
            break
    # Trim to `limit` groups (dict preserves insertion order).
    if len(groups) > limit:
        groups = dict(list(groups.items())[:limit])
    return groups


async def backfill(env: str = "production", since_days: int = 90, limit: int = 500,
                   concurrency: int = 8) -> dict:
    groups = _pending_groups(env, since_days, limit)
    if not groups:
        return {"groups": 0, "rowsUpdated": 0, "fetchErrors": 0, "noData": 0}
    sem = asyncio.Semaphore(concurrency)

    async def fetch_group(client: httpx.AsyncClient, key: tuple[str, str]):
        asset, minute = key
        # The last millisecond BEFORE the tick's own minute. Ending mid-minute
        # gave every tick of that minute the minute's final price: a tick seen
        # at :05 got trend fields built on the coin price of :59. Backfilled
        # values are now up to a minute older than live ones, never newer.
        end_ms = _epoch_ms(minute + ":00")
        if end_ms is None:
            return ("skip", key)
        end_ms -= 1
        async with sem:
            try:
                closes, vols = await _fetch_candles(asset, client, end_ms)
            except Exception as e:
                logger.debug(f"backfill fetch {asset} {minute}: {e}")
                return ("err", key)
        data = indicators.compute(closes, vols)
        sets = {col: data.get(k) for k, col in _KEY_TO_COL.items()}
        if all(v is None for v in sets.values()):
            return ("nodata", key)  # outside Hyperliquid's ~5-day retention
        return ("ok", sets, groups[key])

    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(*[fetch_group(client, k) for k in groups])

    updated = errors = nodata = 0
    with dbmod.get_db() as conn:  # writes serialized in one connection
        _ensure_mark(conn)
        for r in results:
            tag = r[0]
            if tag == "err":
                errors += 1
            elif tag == "nodata":
                nodata += 1
            elif tag == "ok":
                _, sets, ids = r
                cols_sql = ", ".join(f"{c}=?" for c in sets)
                q = "?, " * (len(ids) - 1) + "?"
                conn.execute(
                    f"UPDATE crypto15m_ticks SET {cols_sql}, {MARK_COL}=1 WHERE id IN ({q})",
                    list(sets.values()) + ids,
                )
                updated += len(ids)
    return {"groups": len(groups), "rowsUpdated": updated,
            "fetchErrors": errors, "noData": nodata}


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser(description="Backfill trend/VWAP tick fields from Hyperliquid.")
    ap.add_argument("--env", default="production")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--limit", type=int, default=500, help="max (asset,minute) groups per run")
    ap.add_argument("--loop", action="store_true", help="repeat until nothing pending")
    args = ap.parse_args()
    total = {"groups": 0, "rowsUpdated": 0, "fetchErrors": 0}
    while True:
        res = asyncio.run(backfill(args.env, args.days, args.limit))
        for k in total:
            total[k] += res[k]
        print(f"pass: {res}")
        if not args.loop or res["groups"] == 0:
            break
    print(f"TOTAL: {total}")


if __name__ == "__main__":
    main()
