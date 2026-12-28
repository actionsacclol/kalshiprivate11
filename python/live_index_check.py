"""LIVE check of the settlement-index reads (kalshi_index). Run by hand.

In Paper the coin price is Coinbase's. The app reads Kalshi's public series of
the index its 15-minute crypto markets settle on, about once per coin and
quarter-hour, moves the Coinbase price by the gap it measures, and in the
final minute takes the settlement prints from the series. This runs the real
snapshot (crypto15m.snapshot, in Paper, public reads only: no key is read and
nothing is signed) through whole quarter-hours and then answers, from Kalshi's
own numbers:

    HOW FAR WAS THE PRICE THE APP SHOWED FROM THE INDEX, WITH AND WITHOUT THIS?
    HOW FAR WAS ITS FINAL-MINUTE VIEW FROM THE VALUE THE MARKET SETTLED ON?
    HOW OFTEN WAS THE MODEL SURE OF THE WRONG SIDE?

"as it comes" is what the app did before (Coinbase's price and its own count
of the final minute); "app" is what it does now. Both are worked out on the
same seconds. It costs about 1 MB of reads per quarter-hour watched.

    python/.venv/Scripts/python.exe python/live_index_check.py [minutes=35] [out.jsonl]

Use a scratch profile (KRYPT_TRADER_USERDATA) so nothing lands in a real one.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).parent))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import crypto15m         # noqa: E402
import kalshi_api        # noqa: E402
import kalshi_auth       # noqa: E402
import kalshi_index      # noqa: E402
import spot_ws           # noqa: E402
from config import merge_with_defaults  # noqa: E402

MARKS = (45, 30, 20, 10)        # seconds before the close the final minute is judged at


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def _line(xs: list[float]) -> str:
    return "none" if not xs else f"median {median(xs):5.2f}  9 in 10 under {_pct(xs, .9):5.2f}  worst {max(xs):5.2f}"


async def watch(minutes: float, out) -> tuple[list[dict], dict]:
    kalshi_auth.set_env(kalshi_auth.PAPER)
    cfg = merge_with_defaults({})
    spot_ws.start()
    rows: list[dict] = []
    markets: dict[tuple[str, int], dict] = {}       # (coin, close) -> {event, strike}
    end = kalshi_auth.server_now() + minutes * 60
    while kalshi_auth.server_now() < end:
        crypto15m._snapshot_cache.update(at=0.0, data=None)
        kalshi_index.touch()            # as the open 15m page does
        try:
            snap = await crypto15m.snapshot(cfg)
        except Exception as e:
            print("snapshot failed:", repr(e), flush=True)
            await asyncio.sleep(3)
            continue
        now = kalshi_auth.server_now()
        raw_all = spot_ws.fresh_spots()
        for a in snap.get("assets", []):
            coin, close = a.get("asset"), crypto15m._parse_close_epoch(a.get("closeTime") or "")
            raw = raw_all.get(coin)
            if not (a.get("hasMarket") and close and raw and a.get("spotUsd")):
                continue
            close = int(round(close))
            markets.setdefault((coin, close), {"event": crypto15m._event_of.get(a["ticker"]),
                                               "strike": a.get("strikeUsd")})
            row = {"t": round(now, 2), "coin": coin, "close": close, "raw": raw, "spot": a["spotUsd"],
                   "src": a.get("spotSource"), "gap": a.get("spotVsIndexBp"), "prints": a.get("settlePrints"),
                   "model": a.get("modelProb"), "up": a.get("upProb")}
            left = close - now
            # The model as it was: Coinbase's price taken for the index, the
            # feed's own count of the final minute, no doubt about either.
            feed_sum, feed_n = spot_ws.window_partial(coin, float(close), now) if left <= 60 else (0.0, 0)
            row["plainModel"] = crypto15m.settlement_up_prob(
                raw, a.get("strikeUsd"), a.get("sigma1m"), left / 60.0, partial_sum=feed_sum, partial_count=feed_n)
            if 0 < left <= 60:
                # The final minute as the app adds it up, and as it did before.
                by = kalshi_index.shift(coin, now)
                own_sum, own_n = spot_ws.window_partial(coin, float(close), now)
                part = kalshi_index.settle_partial(coin, float(close), now, spot_ws.samples(coin), by)
                psum, n = part if part else (own_sum / by, own_n)
                row["left"] = round(left, 1)
                row["fromSeries"] = bool(part)
                row["appEnd"] = (psum + (60 - n) * raw / by) / 60 if n else raw / by
                row["plainEnd"] = (own_sum + (60 - own_n) * raw) / 60 if own_n else raw
            rows.append(row)
            if out:
                out.write(json.dumps(row) + "\n")
        if out:
            out.flush()
        await asyncio.sleep(max(0.2, 3.0 - (kalshi_auth.server_now() - now)))
    await asyncio.sleep(4)          # the last second of a close is published a few seconds late
    return rows, markets


async def settled(markets: dict) -> tuple[dict, dict]:
    """Kalshi's series for every market watched: {(coin, close): settled value}
    for the ones that closed, and {coin: {second: 60 s average}}."""
    ends, series = {}, {}
    for (coin, close), m in sorted(markets.items(), key=lambda kv: kv[0][1]):
        if not m["event"]:
            continue
        got = await kalshi_api.fetch_event_live_data(m["event"])
        s = kalshi_index.parse(got[0]) if got else None
        if not s:
            print(f"  no series for {m['event']}", flush=True)
            continue
        series.setdefault(coin, {}).update(s)
        if close - 1 in s:
            ends[(coin, close)] = s[close - 1]
        await asyncio.sleep(0.3)
    await spot_ws.stop()
    return ends, series


def report(rows: list[dict], markets: dict, ends: dict, series: dict) -> None:
    coins = sorted({r["coin"] for r in rows})
    print(f"\n{len(rows)} looks at {len(coins)} coins, {len(ends)} markets closed while watching. "
          f"Reads of the series by the app: {kalshi_index.bytes_today() / 1e6:.1f} MB.\n")

    print("1. The price shown against Kalshi's index, both averaged over 60 seconds (basis points; 1 = 0.01%)")
    print("   coin   looks moved | as it comes                                   | app")
    all_plain, all_app = [], []
    for coin in coins:
        mine = [r for r in rows if r["coin"] == coin]
        s = series.get(coin) or {}
        plain, app = [], []
        for i, r in enumerate(mine):
            t = int(r["t"])
            v = s.get(t)
            last = [x for x in mine[max(0, i - 30):i + 1] if r["t"] - x["t"] < 60]
            if v is None or len(last) < 15:
                continue
            plain.append(abs(sum(x["raw"] for x in last) / len(last) / v - 1) * 1e4)
            app.append(abs(sum(x["spot"] for x in last) / len(last) / v - 1) * 1e4)
        moved = sum(1 for r in mine if str(r["src"]).endswith("+index"))
        print(f"   {coin:5} {len(plain):5} {moved:5} | {_line(plain)} | {_line(app)}")
        all_plain += plain
        all_app += app
    print(f"   ALL   {len(all_plain):5}       | {_line(all_plain)} | {_line(all_app)}")

    print("\n2. The final minute: where the app expected the settlement average, against the value settled on")
    for mark in MARKS:
        plain, app, used, side_plain, side_app, n = [], [], 0, 0, 0, 0
        for (coin, close), end in ends.items():
            near = [r for r in rows if r["coin"] == coin and r["close"] == close and "left" in r and r["left"] <= mark]
            if not near:
                continue
            r = max(near, key=lambda x: x["left"])          # the first look at or inside the mark
            plain.append(abs(r["plainEnd"] / end - 1) * 1e4)
            app.append(abs(r["appEnd"] / end - 1) * 1e4)
            used += r["fromSeries"]
            strike = markets[(coin, close)]["strike"]
            if strike:
                n += 1
                side_plain += (r["plainEnd"] > strike) == (end > strike)
                side_app += (r["appEnd"] > strike) == (end > strike)
        print(f"   {mark:2} s left, {len(app):2} markets ({used} with the series read in that minute)")
        print(f"      as it comes: {_line(plain)}   right side of the strike {side_plain} of {n}")
        print(f"      app:         {_line(app)}   right side of the strike {side_app} of {n}")


def report_model(rows: list[dict], markets: dict, ends: dict) -> None:
    print("\n3. The model's chance of Up against what happened (looks in the last 8 minutes of closed markets)")
    for name, lo, hi in (("8 to 1 minute left", 60, 480), ("the final minute", 0, 60)):
        plain, app = [], []
        for r in rows:
            key = (r["coin"], r["close"])
            strike = (markets.get(key) or {}).get("strike")
            left = r["close"] - r["t"]
            if key not in ends or not strike or not lo < left <= hi or r.get("model") is None or r.get("plainModel") is None:
                continue
            up = 1.0 if ends[key] > strike else 0.0
            plain.append((r["plainModel"], up))
            app.append((r["model"], up))
        if not app:
            print(f"   {name}: no looks")
            continue

        def line(xs):
            brier = sum((p - u) ** 2 for p, u in xs) / len(xs)
            sure = [(p, u) for p, u in xs if p >= 0.97 or p <= 0.03]
            wrong = sum(1 for p, u in sure if (p >= 0.97) != (u == 1.0))
            return f"Brier {brier:.4f} (lower is better)   sure (97% or more) on {len(sure):4} looks, wrong on {wrong}"
        print(f"   {name}, {len(app)} looks")
        print(f"      as it was: {line(plain)}")
        print(f"      app:       {line(app)}")


async def main() -> None:
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 35.0
    out = open(sys.argv[2], "w", encoding="utf-8") if len(sys.argv) > 2 else None
    rows, markets = await watch(minutes, out)
    ends, series = await settled(markets)
    if out:
        json.dump({"ends": [[c, t, v] for (c, t), v in ends.items()],
                   "markets": [[c, t, m] for (c, t), m in markets.items()]}, out)
        out.close()
    report(rows, markets, ends, series)
    report_model(rows, markets, ends)


if __name__ == "__main__":
    asyncio.run(main())
