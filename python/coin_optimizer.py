"""Coin Optimizer: sweep strategies across hour-buckets for one coin, elect a
per-hour winner, and assemble a best-24h schedule — with a walk-forward holdout.

Method: each strategy is replayed ONCE over the coin's recorded windows, with the
entry style and exits it would be saved with. Every trade carries its UTC hour,
so bucketing those trades by hour is close to running each strategy per bucket,
at N replays instead of N×buckets.

Overfit guard, in two parts. Winners are ELECTED on the older two thirds of the
recorded quarter-hours, and only if they beat what luck finds when this many
strategies are tried on this very data (see _luck). The schedule is then scored
on the newest third, which had no say. Most runs should elect nobody.
"""
from __future__ import annotations

import math
import random
import time
from typing import Optional

import backtest as bt
import crypto15m
import latency
import price_tape
import replay
import turbine_import
from config import merge_with_defaults
from turbine_backtest import _rank_score, _tstat

_ALLOWED_GRANULARITY = (1, 2, 3, 4, 6, 8, 12, 24)
_MIN_SIDE = 30          # quarter-hours needed on each side of the holdout split
_LUCK_DRAWS = 200
_LUCK_LEVEL = 0.10      # share of no-edge runs that may still elect anybody
_ALL_DAY = None         # the bucket key for a strategy's whole day


def _hour_of(at: Optional[str]) -> Optional[int]:
    try:
        return int(str(at)[11:13])
    except ValueError:
        return None


def _buckets(granularity_h: int) -> list[tuple[int, int]]:
    g = granularity_h if granularity_h in _ALLOWED_GRANULARITY else 4
    return [(s, min(24, s + g)) for s in range(0, 24, g)]


def _bucket_of(hour: Optional[int], buckets: list[tuple[int, int]]) -> Optional[tuple[int, int]]:
    if hour is None:
        return None
    for b in buckets:
        if b[0] <= hour < b[1]:
            return b
    return None


def _agg(trades: list[dict]) -> dict:
    n = len(trades)
    if n == 0:
        return {"n": 0, "wins": 0, "winRate": None, "netCents": None, "t": None, "pnlUsd": 0.0}
    wins = sum(1 for t in trades if t.get("won"))
    pnl = sum(float(t["pnlUsd"]) for t in trades)
    # per-contract cents: replay trades are flat-sized; costCents present per trade.
    contracts = sum(int(t.get("contracts", 1) or 1) for t in trades)
    net_cents = (pnl / contracts * 100.0) if contracts else 0.0
    t = _tstat(trades)
    return {"n": n, "wins": wins, "winRate": round(wins / n, 4),
            "netCents": round(net_cents, 3), "t": round(t, 2) if t is not None else None,
            "pnlUsd": round(pnl, 4)}


def _checked(trades: list[dict], scanned: int = 0, late_of=None,
             every: Optional[list[dict]] = None, bare_of=None) -> dict:
    """Held-out result with its 95% range (null when there is too little data)
    and the engine's own judgement of it under `verdict` (replay.verdict, the
    one a backtest gets), so the screen does not work out its own.

    What that verdict reads is given as it is for these trades:
      `scanned`  recorded markets the trades could have come from;
      `late_of`  ticker -> was it recorded with late prices (old Paper
                 recordings): only those trades carry that error;
      `bare_of`  ticker -> has it no price recording at all, only saved
                 snapshots: nothing tells whether those were late;
      `every`    the same strategies' held-out trades if every resting order
                 had filled, or None when none went unfilled. A profit that
                 turns into a loss there depends on fills.
    Orders are one contract each here, so no size is assumed."""
    res = replay._summarize(trades, 1, scanned, [])
    late = sum(1 for t in trades if late_of(t["ticker"])) if late_of else 0
    # Filled orders only: the ones that did not fill are in `every`.
    res["fills"] = {"orders": len(trades), "late": late,
                    "noTape": sum(1 for t in trades if bare_of(t["ticker"])) if bare_of else 0,
                    "allFilledCents": _agg(every)["netCents"] if every is not None else None}
    res["dataKind"] = replay.data_kind(res["fills"], "recorded")
    return {**_agg(trades), "evLowCents": res["evLowCents"], "evHighCents": res["evHighCents"],
            "verdict": replay.verdict(res)}


def _by_bucket(trades: list[dict], buckets: list) -> dict:
    out: dict = {_ALL_DAY: trades}
    for t in trades:
        b = _bucket_of(_hour_of(t.get("at")), buckets)
        if b is not None:
            out.setdefault(b, []).append(t)
    return out


def _stopped_at_once(cfg: dict) -> bool:
    """Every price this strategy may pay is already at or below its own stop, so
    it would sell on the next look. There is nothing to score."""
    if not cfg.get("crypto15m_use_rules"):
        return False

    def cap(key: str, field: str) -> float:
        return min((float(r["value"]) for r in cfg.get(key) or []
                    if r.get("field") == field and r.get("op") in ("<", "<=")), default=1.0)

    top = max(cap("crypto15m_rules", "upAsk"), cap("crypto15m_rules_no", "downAsk"))
    return top <= crypto15m._const(cfg, "exit_threshold")


# ───────── is it better than luck? ──────────────────────────────────────────

def _fair_bets(trades: list[dict]) -> list[tuple[str, bool, float, float]]:
    """Each trade as the bet it was: (market, bought up, gain if right, loss if
    wrong). A strategy with a stop loses less than its whole stake, so what its
    own stops really sold for is used."""
    stops = [t["pnlUsd"] + t["costCents"] / 100.0 for t in trades if t.get("exitReason") == "stop_loss"]
    stop_px = sum(stops) / len(stops) if stops else 0.0
    out = []
    for t in trades:
        pnl, cost = float(t["pnlUsd"]), t["costCents"] / 100.0
        settled = t.get("exitReason", "settlement") == "settlement"
        if settled:
            up, down = (pnl, pnl - 1.0) if pnl > 0 else (pnl + 1.0, pnl)
        else:
            up = pnl if pnl > 0 else 1.0 - cost - bt.kalshi_fee_per_contract(cost)
            down = pnl if pnl < 0 else -cost
        if pnl > 0 and stop_px < cost:
            down = max(down, stop_px - cost)
        if up > 0 > down:
            out.append((t["ticker"], t["side"] == "up", up, down))
    return out


def _spread(bets: list[tuple]) -> float:
    """How far the total of these bets moves by chance alone. Taken from the
    prices, not from the results: 40 wins in a row at 96c have almost no spread
    between them and would look like certainty."""
    return math.sqrt(sum(-up * down for _m, _s, up, down in bets))


def _luck(cells: list[list[tuple]], eligible: list[bool], draws: int = _LUCK_DRAWS) -> list[float]:
    """The best score any eligible cell reaches, in each of `draws` replays of the
    same trades with every bet made exactly fair after fees.

    One random number per market decides all strategies that traded it, so
    strategies that are variations of each other win and lose together here as
    they do in the real data. Trying 170 of them is then as hard or easy to fool
    as it really is, which no fixed cutoff can know."""
    index: dict[str, int] = {}
    packed = []
    for bets, ok in zip(cells, eligible):
        if not ok or not bets:
            continue
        rows, base = [], 0.0
        for market, bought_up, up, down in bets:
            i = index.setdefault(market, len(index))
            p = -down / (up - down)            # the chance that makes it fair
            lo, hi = (-1.0, p) if bought_up else (1.0 - p, 2.0)
            rows.append((i, lo, hi, up - down))
            base += down
        packed.append((rows, base, _spread(bets)))
    rng = random.Random(1)                     # the same data gives the same answer
    best = []
    for _ in range(draws if packed else 0):
        u = [rng.random() for _ in index]
        best.append(max((base + sum([w for i, lo, hi, w in rows if lo < u[i] < hi])) / sd
                        for rows, base, sd in packed))
        time.sleep(0)                          # let the service loop in when run as a thread
    return best


def optimize(coin: str, *, strategies: Optional[list[dict]] = None,
             granularity_h: int = 4, since_days: int = 30,
             min_trades: int = 12, min_trades_coin: int = 30,
             holdout: str = "auto", env: str = "production",
             base: Optional[dict] = None) -> dict:
    """`base` is the user's saved config. A saved runner is layered over it live,
    so strategies are scored on top of it too; without one, on the defaults."""
    coin = (coin or "BTC").upper()
    if strategies is None:
        # Default corpus = the imported Turbine strategies PLUS a generated
        # parameter sweep (the self-sufficient stand-in for Turbine's ~324
        # published variants). The optimizer keeps only what survives per bucket.
        import strategy_generator
        imported, _ = turbine_import.import_all()
        strategies = [{"name": s["name"], "config": s["config"]} for s in imported]
        strategies += [{"name": g["name"], "config": g["config"]} for g in strategy_generator.generate()]
    buckets = _buckets(granularity_h)
    base = merge_with_defaults(dict(base or {}))
    # One set of exits for every strategy: the runner they are saved into has one.
    execution = {k: base[k] for k in turbine_import.EXIT_KEYS}

    # Load the coin's windows ONCE, then replay every strategy over the shared
    # in-memory set, put in time order once.
    windows = replay.load_windows(env, since_days, assets=[coin])
    snaps = replay._snapshots(windows)
    close_of = {k: str(ticks[0].get("sig_close") or "") for k, ticks in windows.items()}
    # Split on what was recorded, not on the calendar: a PC that was off lately
    # would leave the newest days, and so the check, empty.
    closes = sorted(set(close_of.values()))
    n_test = len(closes) // 3 if holdout != "off" else 0
    if n_test < _MIN_SIDE:
        n_test = 0
    cutoff = closes[-n_test] if n_test else None

    tape_of = price_tape.loader()
    delay = latency.delay_sec()
    swept: list[dict] = []
    below_stop = 0
    seen = {"orders": 0, "late": 0}            # what the orders' recordings were
    for s in strategies:
        # Force 1 contract so pnlUsd IS the per-contract P&L — strategies carry
        # wildly different order sizes (a 117-contract scalp would otherwise
        # dwarf a 1-contract sniper). Edge is compared per contract.
        cfg = replay._replay_cfg(merge_with_defaults(
            {**base, **dict(s["config"]), **execution,
             "crypto15m_assets": [coin], "crypto15m_order_size": 1}))
        if _stopped_at_once(cfg):
            below_stop += 1
            continue
        try:
            run = replay._Replay(cfg, tape_of=tape_of, delay=delay)
            run.feed(windows, snaps, replay._asset_reader(windows, cfg))
            run.finish()
        except Exception:
            continue
        trades = run.trades
        seen["orders"] += run.st["orders"]
        seen["late"] += run.st["late"]
        # Release the GIL between strategies so the service event loop keeps
        # servicing snapshot/positions RPCs while this runs in a worker thread
        # (~168 strategies × 1ms = negligible; avoids RPC-timeout starvation).
        time.sleep(0.001)
        newer = [cutoff is not None and close_of[t["ticker"]] >= cutoff for t in trades]
        swept.append({
            "name": s["name"],
            # To play it once more if it is elected (see every_fill).
            "cfg": cfg, "unfilled": run.st["unfilled"],
            # What a schedule slot saves: the strategy as it was scored. The
            # exits are the same for all and go on the runner (`execution`).
            "config": {**{k: v for k, v in s["config"].items() if k not in execution},
                       "crypto15m_entry_style": cfg["crypto15m_entry_style"]},
            "train": _by_bucket([t for t, new in zip(trades, newer) if not new], buckets),
            "test": _by_bucket([t for t, new in zip(trades, newer) if new], buckets)})

    # Every strategy-and-hours pair that could be elected, scored on the older data.
    cells = []
    for s in swept:
        for b, trades in s["train"].items():
            if len(trades) < (min_trades_coin if b is _ALL_DAY else min_trades):
                continue
            a, bets = _agg(trades), _fair_bets(trades)
            spread = _spread(bets)
            cells.append({"s": s, "bucket": b, "train": a, "bets": bets,
                          "score": _rank_score(a["netCents"], a["t"], a["n"]),
                          "z": a["pnlUsd"] / spread if spread > 0 else None})
    luck = _luck([c["bets"] for c in cells], [c["z"] is not None for c in cells])

    def by_luck(z: float) -> float:
        return (1 + sum(x >= z for x in luck)) / (1 + len(luck))

    def elect(bucket) -> Optional[dict]:
        ok = [c for c in cells if c["bucket"] == bucket and c["z"] is not None
              and c["score"] > 0 and c["train"]["netCents"] > 0 and by_luck(c["z"]) <= _LUCK_LEVEL]
        return max(ok, key=lambda c: c["score"], default=None)

    # ── what the verdict on a held-out result needs to know (see _checked) ──
    def late_of(ticker: str) -> bool:
        tape = tape_of(ticker)
        return tape is not None and price_tape.late_snapshots(tape)

    def bare_of(ticker: str) -> bool:
        return tape_of(ticker) is None

    hour_of = {k: _hour_of(ticks[0].get("observed_at")) for k, ticks in windows.items()}

    def held_markets(bucket) -> int:
        """Recorded markets of the held-back part in these hours."""
        return sum(1 for k, close in close_of.items() if cutoff is not None and close >= cutoff
                   and (bucket is _ALL_DAY or _bucket_of(hour_of[k], buckets) == bucket))

    def every_fill(s: dict, bucket) -> Optional[list[dict]]:
        """The strategy's held-out trades in these hours if every resting order
        had filled; None when none went unfilled. Played once more for that,
        which only an elected strategy costs."""
        if not s["unfilled"]:
            return None
        if "every" not in s:
            run = replay._Replay(s["cfg"], tape_of=tape_of, delay=delay, assume_filled=True)
            run.feed(windows, snaps, replay._asset_reader(windows, s["cfg"]))
            run.finish()
            s["every"] = _by_bucket([t for t in run.trades if close_of[t["ticker"]] >= cutoff], buckets)
        return s["every"].get(bucket, [])

    schedule: list[dict] = []
    assembled: list[dict] = []
    assembled_every: list[dict] = []
    any_unfilled, assembled_markets = False, 0
    for b in buckets:
        best = elect(b)
        # The elected winner's trades in these hours that had no say in electing it.
        held = best["s"]["test"].get(b, []) if best else []
        every = every_fill(best["s"], b) if best and cutoff else None
        assembled += held
        assembled_every += held if every is None else every
        any_unfilled = any_unfilled or every is not None
        assembled_markets += held_markets(b) if best else 0
        schedule.append({
            "bucket": f"{b[0]:02d}:00", "start": b[0], "end": b[1],
            "winner": best["s"]["name"] if best else None,
            "config": best["s"]["config"] if best else None,
            "train": best["train"] if best else None,
            "holdout": _checked(held, held_markets(b), late_of, every, bare_of) if best and cutoff else None})

    def whole_day(c: Optional[dict]) -> Optional[dict]:
        return c and {"name": c["s"]["name"], "score": c["score"], **c["train"],
                      "holdout": _checked(c["s"]["test"][_ALL_DAY], held_markets(_ALL_DAY), late_of,
                                          every_fill(c["s"], _ALL_DAY), bare_of) if cutoff else None}

    coin_winner = whole_day(elect(_ALL_DAY))
    # With no winner, still say what came closest, so "nobody" is not a mystery.
    closest = None if coin_winner else whole_day(max(
        (c for c in cells if c["bucket"] is _ALL_DAY), key=lambda c: c["score"], default=None))
    zs = [c["z"] for c in cells if c["z"] is not None]
    luck_pct = round(by_luck(max(zs)) * 100) if zs else None

    checked = _checked(assembled, assembled_markets, late_of,
                       assembled_every if any_unfilled else None, bare_of)
    if not zs:
        caveat = "Too few trades to compare strategies yet. Let the app record for longer."
    elif not any(r["winner"] for r in schedule) and coin_winner is None:
        caveat = ("No strategy did clearly better than luck, so none was picked. "
                  f"Trying this many on fair bets finds one this good in {luck_pct}% of tries.")
    elif not cutoff:
        caveat = (f"Only {len(closes)} quarter-hours are recorded and {3 * _MIN_SIDE} are needed to keep "
                  "some back, so these numbers come from the data the winner was picked on.")
    elif not checked["n"]:
        caveat = "No held-out trades, so these numbers come from the data the winner was picked on."
    else:
        caveat = (f"Picked on the older data, then checked on {checked['n']} trades "
                  "from newer data that had no say in the pick.")

    kind = replay.data_kind(seen, "recorded")
    if kind != "recorded":
        # A pick made on such prices is a pick of whatever follows the coin
        # price best, and the held-back part has the same flaw, so it proves nothing.
        caveat = (("All" if kind == "late-snapshots" else "Some") + " of these markets were recorded by an "
                  "older version of the app, with prices about 25 seconds old next to a current coin price. "
                  "Strategies that follow the coin price look better there than they can be, "
                  "so do not rely on this pick. " + caveat)

    span = [crypto15m._parse_close_epoch(closes[i]) for i in (-n_test, -1)] if cutoff else []
    return {
        "dataKind": kind,
        "coin": coin, "granularityH": granularity_h, "sinceDays": since_days,
        "holdoutDays": math.ceil((span[1] - span[0]) / 86400.0) if span and all(span) else 0,
        "trainWindows": len(closes) - n_test, "holdoutWindows": n_test,
        "holdoutFrom": cutoff, "holdoutTo": closes[-1] if cutoff else None,
        "strategiesSwept": len(swept), "skippedBelowStop": below_stop,
        "execution": execution, "luckPct": luck_pct,
        "schedule": schedule, "coinWinner": coin_winner, "closest": closest,
        "assembled": checked, "caveat": caveat,
    }


def run_optimize(params: dict) -> dict:
    """Picklable entrypoint for the service process pool (params in, dict out).
    Resolves the optional strategy-name filter inside the worker; env is passed
    explicitly (a spawned worker doesn't share the parent's runtime env)."""
    strategies = None
    names = params.get("strategyNames")
    if names:
        import turbine_import
        wanted = set(names)
        imported, _ = turbine_import.import_all()
        strategies = [{"name": s["name"], "config": s["config"]}
                      for s in imported if s["name"] in wanted]
    return optimize(
        str(params.get("coin") or "BTC"),
        strategies=strategies,
        granularity_h=int(params.get("granularityH") or 4),
        since_days=int(params.get("sinceDays") or 30),
        min_trades=int(params.get("minTrades") or 12),
        min_trades_coin=int(params.get("minTradesCoin") or 30),
        holdout=str(params.get("holdout") or "auto"),
        env=str(params.get("env") or "production"),
        base=params.get("config"),
    )
