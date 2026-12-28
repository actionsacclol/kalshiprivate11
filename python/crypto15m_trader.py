from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import math
import statistics
import time
import uuid
import weakref
from collections import deque
from datetime import datetime, timezone
from typing import Optional

import crypto15m
import db
import kalshi_api
import kalshi_auth
import kalshi_index
import kalshi_ws
import latency
import paper_exchange
import rules as rules_engine
import shard_rail
import trader

logger = logging.getLogger("crypto15m")

# Kalshi order statuses that mean the order can never fill again. Anything
# else — "resting", "pending", "" from an unreadable body — means it may still
# be working, and must never be booked as canceled.
_DEAD_ORDER_STATUSES = frozenset({"canceled", "cancelled", "executed", "expired"})

# How long after a market's close a still-'resting' order is treated as dead.
# Kalshi stops matching at the close; the margin only covers clock skew and a
# slow status update on their side.
_CLOSED_ORDER_GRACE_SEC = 60.0

# Throttle for lines that sit inside a poll loop.
_warn_at: dict[str, float] = {}


def _warn_once(key: str, every_sec: float) -> bool:
    """True at most once per `every_sec` for this key.

    A warning inside a ~4s poll is not a warning, it is a denial of service on
    the log file — and on the diagnostics bundle, which carries a fixed number
    of lines and would otherwise be entirely one repeated message."""
    now = time.monotonic()
    last = _warn_at.get(key, 0.0)
    if now - last < every_sec:
        return False
    _warn_at[key] = now
    if len(_warn_at) > 500:
        _warn_at.clear()
    return True

# Last tick's per-asset entry-block reasons — read by status() so the UI can
# answer "why isn't it trading" instead of the reasons dying in a local var.
_block_reasons: dict[str, str] = {}

# ───────── model-calibration drift monitor (the sniper's lifeline) ──────────
# The model edge exists ONLY while ">=97% predicted" keeps delivering >=~96%
# realized. Nothing else in the system watches that assumption — a regime
# change or degraded settlement feed would bleed quietly at high confidence.
# Rolling check over the last _CAL_WINDOW resolved windows where the model was
# sniper-confident in the entry band; if the Wilson lower bound of the realized
# hit rate drops below break-even, model-mode entries auto-pause (and resume
# with hysteresis once calibration recovers).
_CAL_CACHE: dict = {"at": 0.0, "ok": True, "n": 0, "rate": None, "lb": None}
_CAL_CHECK_SEC = 300.0
_CAL_WINDOW = 40          # rolling windows considered
_CAL_MIN_N = 20           # below this, not enough evidence to pause
# Bounds are on the WILSON LOWER BOUND, which sits well under the observed
# rate at these sample sizes: a PERFECT record's LB is n/(n+z²) — 0.886 at
# 21/21 and only 0.937 at 40/40 (the rolling-window ceiling). The old bars
# (pause 0.955 / resume 0.965) were ABOVE that ceiling, so the sniper
# auto-paused forever once n reached 20 even at a 100% hit rate (observed
# live 2026-07-03: "hit only 100% over the last 21 windows"). Correct
# framing: break-even at ~93c entries + fee is ~94% observed; 0.85 LB ≈
# observed ~95% at n=40, so a record at/under ~90% observed (a real
# money-loser) pauses while a healthy 97%+ record clears with room.
# Resume: 0.90 was itself unreachable (wilson_lb(39,40)=0.8954 — only a
# literally perfect 40/40 cleared it, so one miss anywhere in the trailing
# 40 kept a recovered model paused for days). 0.88 resumes at 39/40
# (observed 97.5%, healthy) while 38/40 (LB 0.8597) stays paused —
# hysteresis preserved: pause at ≤37/40, resume at ≥39/40.
_CAL_PAUSE_LB = 0.85
_CAL_RESUME_LB = 0.88


def _wilson_lb(wins: int, n: int, z: float = 1.645) -> float:
    if n <= 0:
        return 0.0
    p = wins / n
    denom = 1.0 + z * z / n
    center = p + z * z / (2 * n)
    rad = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (center - rad) / denom)


def check_model_calibration(env: str) -> dict:
    now = time.time()
    if now - _CAL_CACHE["at"] < _CAL_CHECK_SEC:
        return dict(_CAL_CACHE)
    try:
        with db.get_db() as conn:
            rows = conn.execute(
                """SELECT t.ticker, t.model_prob, s.up_won
                   FROM crypto15m_ticks t
                   JOIN crypto15m_signals s
                     ON s.ticker = t.ticker AND s.kalshi_env = t.kalshi_env
                   WHERE s.resolved = 1 AND s.up_won IS NOT NULL
                     AND t.kalshi_env = ? AND t.model_prob IS NOT NULL
                     AND t.observed_at >= datetime('now', '-3 days')
                     AND t.mins_left <= 5 AND t.mins_left >= 0.5
                     AND (t.model_prob >= 0.97 OR t.model_prob <= 0.03)
                   ORDER BY t.observed_at""",
                (env,),
            ).fetchall()
    except Exception:
        return dict(_CAL_CACHE)
    # last qualifying tick per window = the prediction the sniper would act on
    last_by_ticker: dict = {}
    for r in rows:
        last_by_ticker[r["ticker"]] = r
    recent = list(last_by_ticker.values())[-_CAL_WINDOW:]
    n = len(recent)
    wins = sum(
        1 for r in recent
        if (float(r["model_prob"]) >= 0.5) == bool(r["up_won"])
    )
    lb = _wilson_lb(wins, n)
    prev_ok = bool(_CAL_CACHE.get("ok", True))
    if n < _CAL_MIN_N:
        ok = True  # not enough evidence to pause on
    elif prev_ok:
        ok = lb >= _CAL_PAUSE_LB
    else:
        ok = lb >= _CAL_RESUME_LB
    if prev_ok and not ok:
        logger.warning(
            f"[crypto15m] MODEL CALIBRATION DEGRADED: {wins}/{n} recent "
            f"sniper-band predictions hit (LB {lb:.3f} < {_CAL_PAUSE_LB}) — "
            f"auto-pausing model-mode entries"
        )
    elif not prev_ok and ok:
        logger.info(f"[crypto15m] model calibration recovered (LB {lb:.3f}) — resuming")
    _CAL_CACHE.update({
        "at": now, "ok": ok, "n": n,
        "rate": round(wins / n, 4) if n else None, "lb": round(lb, 4),
    })
    return dict(_CAL_CACHE)




def edge_health(env: str) -> dict:
    """Rolling forward measurement of every strategy class this account has
    actually traded — the honest answer to "is the edge holding?".

    Per (strategy, paper|live, window ∈ 7d/30d/90d): n, win rate, net ¢/ct
    after fees, t-stat, avg entry price, windows since the last loss — plus a
    plain-words verdict. Built after the 2026-07-16 historical replay showed
    the mid-window model edge DECAYED within two months of launch: on this
    venue an edge must be re-measured continuously, never trusted from a
    one-time backtest. Paper and live are never conflated."""
    with db.get_db() as conn:
        rows = db.crypto15m_resolved_for_health(conn, env, since_days=90)
    now = time.time()

    def _age_days(iso: str) -> float:
        try:
            dt = datetime.strptime(iso[:19], "%Y-%m-%d %H:%M:%S")
            return (now - dt.replace(tzinfo=timezone.utc).timestamp()) / 86400.0
        except Exception:
            return 1e9

    buckets: dict = {}
    for r in rows:
        strat = (r.get("strategy") or "legacy") or "legacy"
        mode = "paper" if r.get("dry_run") else "live"
        filled = int(r.get("filled_contracts") or 0)
        if filled <= 0:
            continue
        ppc = float(r["pnl_usd"]) * 100.0 / filled       # net cents/contract
        age = _age_days(r.get("resolved_at") or "")
        b = buckets.setdefault((strat, mode), [])
        b.append((age, ppc, float(r.get("avg_entry_cents") or 0.0)))

    def _agg(obs: list) -> Optional[dict]:
        if not obs:
            return None
        n = len(obs)
        vals = [o[1] for o in obs]
        mean = sum(vals) / n
        sd = (sum((v - mean) ** 2 for v in vals) / n) ** 0.5
        t = (mean / (sd / math.sqrt(n))) if (sd > 0 and n > 1) else None
        wins = sum(1 for v in vals if v > 0)
        losses = n - wins
        # positions since the most recent loss (obs are appended oldest-first)
        since_loss = 0
        for _, v, _px in reversed(obs):
            if v <= 0:
                break
            since_loss += 1
        return {
            "n": n, "wins": wins, "losses": losses,
            "winRate": round(wins / n, 4),
            "netCentsPerContract": round(mean, 2),
            "t": round(t, 2) if t is not None else None,
            "avgEntryCents": round(sum(o[2] for o in obs) / n, 1),
            "sinceLastLoss": since_loss if losses else n,
        }

    def _verdict(w30: Optional[dict], w90: Optional[dict]) -> str:
        a = w30 or w90
        if a is None:
            return "no resolved positions"
        if a["n"] < 30:
            return f"n too small ({a['n']}) — keep collecting"
        t = a.get("t")
        if t is None:
            # Zero variance: every outcome identical (e.g. a pure win streak of
            # equal-priced entries) — judge by sign, not by a t we can't form.
            if a["losses"] == 0 and a["netCentsPerContract"] > 0:
                return "edge holding (unbroken streak — tail unobserved)"
            if a["wins"] == 0 and a["netCentsPerContract"] < 0:
                return "measured NEGATIVE — stop"
            return "degenerate sample"
        if t >= 2.0:
            return "edge holding (significant so far)"
        if t <= -2.0:
            return "measured NEGATIVE — stop"
        # decay hint: 90d positive but 30d flat/negative
        if w90 and w30 and w90.get("t") and w90["t"] >= 2.0 \
                and w30["netCentsPerContract"] <= 0:
            return "possible decay — 30d flat vs positive 90d"
        return "no significant edge yet"

    out = []
    for (strat, mode), obs in sorted(buckets.items()):
        w7 = _agg([o for o in obs if o[0] <= 7])
        w30 = _agg([o for o in obs if o[0] <= 30])
        w90 = _agg(obs)
        out.append({
            "strategy": strat, "mode": mode,
            "w7": w7, "w30": w30, "w90": w90,
            "verdict": _verdict(w30, w90),
        })
    cal = check_model_calibration(env)
    return {
        "rows": out,
        "calibration": {
            "ok": bool(cal.get("ok", True)),
            "rate": cal.get("rate"), "n": cal.get("n"), "lb": cal.get("lb"),
        },
        "note": (
            "Measured on YOUR resolved positions, rolling windows, after fees. "
            "Paper and live are separate rows. On this venue edges decay — a "
            "one-time backtest is never evidence an edge still exists."
        ),
    }


def direction_for_favorite(favorite: str) -> str:
    return "yes" if favorite == "up" else "no"


def evaluate_rules(asset: dict, rules: list) -> tuple[bool, str]:
    """Evaluate the crypto entry rule-set against an asset snapshot (fields are
    snapshot keys like favoritePrice / macdHist / rsi / minsLeft / arbEdgeCents).
    Thin wrapper over the shared engine so crypto and the main bot evaluate
    rules identically."""
    return rules_engine.evaluate_rules(asset, rules)


def entry_limit_cents(entry_cost: float, entry_diff: float) -> int:
    cents = round((float(entry_cost) + float(entry_diff)) * 100)
    return max(1, min(99, int(cents)))


def maker_limit_cents(side: str, yes_bid, yes_ask, entry_cost: float) -> int:
    bid = None
    if side == "up":
        bid = yes_bid
    elif side == "down" and yes_ask:
        bid = 1.0 - float(yes_ask)
    if not bid or bid <= 0:
        bid = max(0.01, float(entry_cost) - 0.01)
    return max(1, min(99, int(round(float(bid) * 100))))


def _real_quote_dollars(market: dict, key: str) -> float:
    """`key` ('yes_bid' | 'yes_ask') in dollars when somebody really quotes it,
    else 0.0. Kalshi's market rows write a side nobody quotes as a bid of
    "0.0000" or an ask of "1.0000", and a market that has not opened as an ask
    of "0.0000" (read from its public rows, 2026-12-24). The live ticker
    writes them the same way and always sends both fields (1,069 messages over
    one close, signed in, 2026-12-25: 342 empty asks, all "1.0000" with size
    "0.00", 7 empty bids, all "0.0000", and the order book agreed every time),
    so kalshi_ws stores 0 / 100. A field left out (None) was never seen and is
    still handled. None of those is a price: 0 < p < 1 is."""
    p = crypto15m._price_dollars(market, key)
    return p if 0.0 < p < 1.0 else 0.0


def side_prob_from_market(market: Optional[dict], direction: str) -> Optional[float]:
    """The middle of the book for `direction`, from the prices somebody really
    quotes. An ask of 1.00 means nobody offers, so it is left out, as a bid of 0
    always was: averaged in, a YES bid of 60c with no ask read as 80c, a REAL
    take-profit at 75c fired and sold at the 60c bid (a loss booked as a
    take-profit), and a held DOWN position read as half of what its sellers
    asked, so its stop fired and rested a sell far under them. One real side
    alone is that side; with neither it is the last trade, which no stop or
    take-profit is judged on (exit_marks)."""
    if not market:
        return None
    up = crypto15m._mid_up(_real_quote_dollars(market, "yes_bid"),
                           _real_quote_dollars(market, "yes_ask"),
                           crypto15m._price_dollars(market, "last_price"))
    return up if direction == "yes" else (1.0 - up)


# ── no new order on Kalshi's cached list ────────────────────────────────────
# When a coin's live ticker is quiet and its order book cannot be read, the
# snapshot still shows the market list's price (quoteSource 'list'), which
# Kalshi serves from a cache: about 25 s behind when measured (2026-12-24: list
# 44/45c while the book and the trades were 33/34c). Live went on BUYING on it:
# a favorite, a rule, a pair leg or a script that looked right at a price the
# market had left 25 s ago. Nothing new is bought on it now, real or paper; the
# coin says why (status blockReasons) and is looked at again in the next pass.
# Exits and settlement never read the snapshot and carry on.
LIST_PRICE_REASON = "this coin's current price can't be read from Kalshi right now, so no new trades"


def on_list_price(asset: dict) -> bool:
    return (asset or {}).get("quoteSource") == "list"


_WS_QUOTE_MAX_AGE_MS = 15_000.0


def _ws_quote_market(ticker: str) -> Optional[dict]:
    """The live WS ticker quote as a market-shaped dict (yes_bid/ask/last in
    dollars) usable by side_prob_from_market / _place_exit's price fallback —
    or None when the socket is down, the ticker isn't subscribed, or the quote
    is stale (> ~15s), in which case the caller REST-falls-back. The loop
    subscribes every HELD ticker to the WS `ticker` channel, so this replaces a
    per-position REST fetch_market on every 4s tick with a local read."""
    q = kalshi_ws.ticker_quote(ticker)
    if not q:
        return None
    ts = float(q.get("ts_ms") or 0)
    if ts <= 0 or (time.time() * 1000.0 - ts) > _WS_QUOTE_MAX_AGE_MS:
        return None
    out: dict = {}
    for src, dst in (("yes_bid_cents", "yes_bid_dollars"),
                     ("yes_ask_cents", "yes_ask_dollars"),
                     ("last_cents", "last_price_dollars")):
        v = q.get(src)
        out[dst] = (v / 100.0) if v is not None else None
    if not (out["yes_bid_dollars"] or out["yes_ask_dollars"] or out["last_price_dollars"]):
        return None
    return out


def _is_directional_rules(cfg: dict) -> bool:
    """Directional rule mode is on when custom rules are enabled AND a NO-side
    rule-set exists — then the rules pick the side (yes→up / no→down)."""
    return bool(cfg.get("crypto15m_use_rules")) and bool(cfg.get("crypto15m_rules_no"))


def _directional_rules_side(asset: dict, cfg: dict) -> tuple[Optional[str], str]:
    """Which side the YES/NO rule-sets select for this asset. YES-side rules
    (crypto15m_rules) → 'up'; NO-side rules (crypto15m_rules_no) → 'down';
    None when neither matches. YES wins if both somehow match (deterministic)."""
    ok_y, _ = evaluate_rules(asset, cfg.get("crypto15m_rules") or [])
    if ok_y:
        return "up", "yes-rules matched"
    ok_n, _ = evaluate_rules(asset, cfg.get("crypto15m_rules_no") or [])
    if ok_n:
        return "down", "no-rules matched"
    return None, "no directional rule matched"


def _bought_side(asset: dict, cfg: dict) -> Optional[str]:
    """The side the executor would BUY for this asset — the favorite, its
    opposite in contrarian mode, the settlement model's side in model (sniper)
    mode, or the side the directional rule-sets select. None until the relevant
    signal exists."""
    if _is_directional_rules(cfg):
        return _directional_rules_side(asset, cfg)[0]
    mode = (cfg.get("crypto15m_direction_mode") or "favorite").lower()
    if mode == "model":
        mp = asset.get("modelProb")
        if mp is None:
            return None
        return "up" if float(mp) >= 0.5 else "down"
    fav = asset.get("favorite")
    if fav not in ("up", "down"):
        return None
    if mode == "contrarian":
        return "down" if fav == "up" else "up"
    return fav


def momentum_filters_ok(asset: dict, cfg: dict) -> tuple[bool, str]:
    """Direction-aware RSI/MACD confirmation layered on the built-in favorite
    gate: the underlying momentum must AGREE with the side being bought. An
    up-bet needs rsi>=min_rsi and macdHist>=min_macd; a down-bet needs the
    mirror (rsi<=100-min_rsi and macdHist<=-min_macd). Each threshold 0 = off.
    A filter that's on but whose indicator isn't populated (detector off or too
    few candles yet) rejects the entry, matching the rule builder's
    missing-field behaviour."""
    try:
        min_rsi = float(cfg.get("crypto15m_min_rsi", 0.0) or 0.0)
    except (TypeError, ValueError):
        min_rsi = 0.0
    try:
        min_macd = float(cfg.get("crypto15m_min_macd_hist", 0.0) or 0.0)
    except (TypeError, ValueError):
        min_macd = 0.0
    if min_rsi <= 0 and min_macd <= 0:
        return True, "ok"
    side = _bought_side(asset, cfg)
    if side is None:
        return False, "no favorite"
    up = side == "up"
    if min_rsi > 0:
        rsi = asset.get("rsi")
        if rsi is None:
            return False, "rsi unavailable (turn on Detect MACD/RSI)"
        rsi = float(rsi)
        if up and rsi < min_rsi:
            return False, f"rsi {rsi:.0f} < {min_rsi:.0f}"
        if (not up) and rsi > (100.0 - min_rsi):
            return False, f"rsi {rsi:.0f} > {100.0 - min_rsi:.0f}"
    if min_macd > 0:
        mh = asset.get("macdHist")
        if mh is None:
            return False, "macd unavailable (turn on Detect MACD/RSI)"
        mh = float(mh)
        if up and mh < min_macd:
            return False, f"macdHist {mh:.3f} < {min_macd:.3f}"
        if (not up) and mh > -min_macd:
            return False, f"macdHist {mh:.3f} > {-min_macd:.3f}"
    return True, "ok"


# Final-minute sniper gates (model mode only). 30+ of 60 prints locked means
# remaining settlement variance has collapsed ~87%; 0.9985 ≈ a 3-sigma
# distance between the projected average and the strike; 54 prints max leaves
# ~6s for the order round-trip before the close tick.
_FM_MIN_PRINTS = 30
_FM_MAX_PRINTS = 54
_FM_MIN_PROB = 0.9985


def should_enter(asset: dict, cfg: dict, *, has_open: bool, open_count: int) -> tuple[bool, str]:
    if not cfg.get("crypto15m_enabled"):
        return False, "disabled"
    if has_open:
        return False, "already open"
    max_conc = int(cfg.get("crypto15m_max_concurrent", len(crypto15m.SERIES)))
    if open_count >= max_conc:
        return False, "max concurrent"
    if not asset.get("hasMarket"):
        return False, "no market"
    # Before every strategy's own gate (favorite, rules, model): none of them
    # may buy on a price that is about 25 s old. A replayed tick never carries
    # this (list prices are not recorded), so backtests are unchanged.
    if on_list_price(asset):
        return False, LIST_PRICE_REASON
    if asset.get("favorite") not in ("up", "down"):
        return False, "no favorite"
    # The trading-hours gate is a HARD time control and always applies — even
    # with custom rules, which replace only the favorite/signal EDGE (the rule
    # vocabulary can't express a wrapping overnight window). Without this,
    # use_rules would silently trade 24h. The snapshot's hourUtc is passed
    # through so REPLAY evaluates each tick's recorded hour, not the wall
    # clock at backtest run time (live snapshots always stamp hourUtc, and
    # hours_ok falls back to now() when it's None).
    if not crypto15m.hours_ok(cfg, hour=asset.get("hourUtc")):
        return False, "outside trading hours"
    # Custom rule-set (rule builder): the user's composed conditions REPLACE the
    # built-in favorite/signal gate. The side bought still comes from
    # direction_mode; the rules decide WHEN to enter (they can gate on minsLeft
    # themselves, so the entry window is theirs to control).
    if cfg.get("crypto15m_use_rules"):
        # User rules replace the built-in gate but NOT the safety rails: a
        # naive rule-set could otherwise buy a 99c contract 30 seconds before
        # close (max-gamma, the -$7.12 lesson). Final minute stays model-mode-
        # only, and the executable ask must respect the entry cap.
        ml = asset.get("minsLeft")
        if ml is not None and float(ml) < 1.0:
            return False, "final minute (custom rules are blocked here — model mode only)"
        if _is_directional_rules(cfg):
            # YES/NO rule-sets pick the side; entry only when one matches.
            side, why = _directional_rules_side(asset, cfg)
            if side is None:
                return False, why
        else:
            ok, why = evaluate_rules(asset, cfg.get("crypto15m_rules") or [])
            if not ok:
                return ok, why
        rside = _bought_side(asset, cfg)
        rask = asset.get("upAsk") if rside == "up" else (
            asset.get("downAsk") if rside == "down" else None
        )
        if rask and float(rask) > crypto15m._const(cfg, "entry_max"):
            return False, f"ask {float(rask)*100:.0f}c above the entry cap"
        return True, "ok"
    # Settlement sniper (model mode): its own gate, independent of the
    # favorite/signal machinery — enter only when the settlement model calls
    # the outcome near-certain AND the quote still leaves fee-adjusted edge.
    # Backtest on recorded ticks: 0.97 gate ≤5min → 97.7% win, +3.9c/ct net.
    if (cfg.get("crypto15m_direction_mode") or "favorite").lower() == "model":
        mp = asset.get("modelProb")
        if mp is None:
            return False, "model unavailable (needs indicators + spot feed)"
        mp = float(mp)
        p_side = mp if mp >= 0.5 else 1.0 - mp
        if cfg.get("crypto15m_model_autopause", True):
            cal = check_model_calibration(trader.get_env())
            if not cal.get("ok", True):
                return False, (
                    f"model calibration degraded ({cal.get('rate', 0):.0%} hit over "
                    f"last {cal.get('n', 0)} windows) — auto-paused"
                )
        ml = asset.get("minsLeft")
        final_minute = ml is not None and 0.0 < float(ml) < 1.0
        if final_minute:
            # The largest measured edge in our data (+22.8c/ct, 27/27 wins):
            # inside the last 60s the settlement average is being REALIZED
            # print-by-print while stale quotes linger — but only trade it
            # with real prints in hand, ~3-sigma certainty, and enough runway
            # for the order round-trip. Model mode only; other modes keep the
            # hard final-minute block (that block exists because BLIND
            # favorite-buying here is max-gamma — trade #250's −$7.12).
            if not cfg.get("crypto15m_model_final_minute", True):
                return False, "final minute (disabled)"
            prints = int(asset.get("settlePrints") or 0)
            if prints < _FM_MIN_PRINTS:
                return False, f"only {prints}/{_FM_MIN_PRINTS} settlement prints in"
            if prints > _FM_MAX_PRINTS:
                return False, "too close to the close for an order round-trip"
            if p_side < _FM_MIN_PROB:
                return False, f"model {p_side:.4f} < {_FM_MIN_PROB} (3-sigma gate)"
        elif not asset.get("inWindow"):
            return False, "outside entry window"
        elif not cfg.get("crypto15m_model_midwindow", False):
            # Mid-window model entries are OFF by default: the 2026-07-16
            # historical replay (19,819 windows, Dec-2025→Jul-2026, the real
            # settlement_up_prob over Coinbase 1-min spot) measured this class
            # at −0.12c/ct (t=−0.31, n=1,504) — its conditional loss rate
            # (2.39%) matches the blind base rate; whatever launch-era edge
            # existed decayed by Feb 2026. The FINAL-MINUTE sniper above (the
            # realized-prints mechanism, live t=8.75) is the surviving thesis.
            # This knob re-enables mid-window entries for paper experiments.
            return False, "mid-window model entries disabled (no measured edge)"
        else:
            min_p = float(cfg.get("crypto15m_model_min_prob", 0.97) or 0.97)
            if p_side < min_p:
                return False, f"model {p_side:.3f} < {min_p:.2f}"
        edge = asset.get("edgeNetCents")
        min_e = float(cfg.get("crypto15m_model_min_edge_cents", 2.0) or 0.0)
        if edge is None or float(edge) < min_e:
            return False, f"net edge {edge}c < {min_e:.1f}c"
        ask = asset.get("upAsk") if mp >= 0.5 else asset.get("downAsk")
        if not ask or not (0.0 < float(ask) <= crypto15m._const(cfg, "entry_max")):
            return False, "no executable ask under the entry cap"
        return True, "ok"
    if not asset.get("signal"):
        return False, "no signal"
    # Optional direction-aware RSI/MACD confirmation on top of the favorite gate.
    return momentum_filters_ok(asset, cfg)


def stop_loss_pct(cfg: dict) -> float:
    """Per-bet stop-loss as a FRACTION of the entry cost (`crypto15m_stop_loss_pct`,
    stored 0..1). 0 = off. E.g. 0.20 stops out once a position is down 20% from
    what it cost. Independent of the cents/price stop (`exit_threshold`)."""
    try:
        return max(0.0, min(1.0, float(cfg.get("crypto15m_stop_loss_pct", 0.0) or 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _bought_at_or_under(position: dict, price: float) -> bool:
    """Was this position's average price at or under `price`? Unknown: no."""
    try:
        filled = float(position.get("filled_contracts") or 0)
        cost = float(position.get("cost_usd") or 0.0)
    except (TypeError, ValueError):
        return False
    return filled > 0 and cost > 0 and cost / filled <= float(price) + 1e-9


def should_stop_loss(position: dict, side_prob: Optional[float], cfg: dict) -> bool:
    if side_prob is None:
        return False
    if position.get("status") != "filled":
        return False
    if int(position.get("filled_contracts") or 0) <= 0:
        return False
    # Row-level stop (user-script positions): sell once the held side's
    # executable bid reaches sl_cents. Independent of the engine-wide knobs —
    # script rows zero those out via their mgmt snapshot.
    slc = position.get("sl_cents")
    if slc:
        try:
            if float(side_prob) * 100.0 <= float(slc):
                return True
        except (TypeError, ValueError):
            pass
    # Cents/price stop: the held side has fallen to (or below) the exit price.
    # Not for a position bought at or under that price: it stood under its
    # stop the moment it filled, and the stop sold it straight back for less.
    # The default 40c stop did that to every "Contrarian fade" buy (the cheap
    # side, 2 to 10c) for anyone who picked the mode from the dropdown, which
    # left the stop as it was. The percent stop below still guards it.
    stop_at = crypto15m._const(cfg, "exit_threshold")
    if side_prob < stop_at and not _bought_at_or_under(position, stop_at):
        return True
    # Percent-of-entry stop: the position is down >= X% from its entry cost. 0=off.
    # A binary contract's current mark ≈ side_prob dollars, so current value is
    # filled*side_prob vs the cost_usd we paid.
    slp = stop_loss_pct(cfg)
    if slp > 0:
        filled = int(position.get("filled_contracts") or 0)
        cost = float(position.get("cost_usd") or 0.0)
        if cost > 0 and filled > 0:
            cur_value = filled * float(side_prob)
            if (cost - cur_value) / cost >= slp:
                return True
    return False


def take_profit_cents(cfg: dict) -> int:
    """Per-bet take-profit price in cents (`crypto15m_take_profit_cents`). 0 =
    off. Clamped to a valid sell price."""
    try:
        return max(0, min(99, int(cfg.get("crypto15m_take_profit_cents", 0) or 0)))
    except (TypeError, ValueError):
        return 0


def should_take_profit(position: dict, side_prob: Optional[float], cfg: dict) -> bool:
    """Lock in a winner: sell once the held side's market probability reaches the
    per-bet take-profit price. 0 = off. (Set it ABOVE the entry price, or it
    would sell the instant a position fills.)"""
    if side_prob is None:
        return False
    if position.get("status") != "filled":
        return False
    if int(position.get("filled_contracts") or 0) <= 0:
        return False
    # Row-level take-profit (user-script positions): sell once the mark is
    # tp_pct above the position's own entry cost.
    tpp = position.get("tp_pct")
    if tpp:
        try:
            entry_c = float(position.get("avg_entry_cents")
                            or position.get("entry_limit_cents") or 0)
            if entry_c > 0 and side_prob * 100.0 >= entry_c * (1.0 + float(tpp)):
                return True
        except (TypeError, ValueError):
            pass
    tp = take_profit_cents(cfg)
    if tp <= 0:
        return False
    return side_prob * 100.0 >= tp


def exec_side_prob(market: Optional[dict], side: Optional[str],
                   mid_prob: Optional[float]) -> Optional[float]:
    """The held side's EXECUTABLE sell value (best bid, as a 0..1 fraction) —
    what the position is actually worth if it must be liquidated now. The
    stop-loss must evaluate on this, not the mid: the exit sells at the bid
    (− slippage), and in a fast drop the spread widens so the mid lingers
    above the threshold while the sellable value has already fallen through
    it — the configured stop was silently bypassed and the position rode to
    settlement. Falls back to the mid when the book can't price the bid.
    (Take-profit stays on the mid: firing TP off the bid would only delay
    locking a winner, the harmless direction.)

    The engine itself now asks exit_marks, which gives this number when
    somebody bids and never a middle made of "nobody" when nobody does."""
    bid_c = _paper_side_bid_cents(market, side or "")
    return (bid_c / 100.0) if bid_c is not None else mid_prob


def exit_marks(market: Optional[dict], direction: str) -> tuple[Optional[float], Optional[float]]:
    """(take-profit mark, stop mark) of a held position, as 0..1 fractions, from
    prices somebody really quotes. None = not judged on this quote. One rule for
    real rows, paper rows, the fast exits and the stop on a part-filled entry.

      our side has a bid   take-profit on the middle of the book (the bid alone
                           when nobody offers), stop on the bid: what a sale
                           would bring now (see exec_side_prob).
      nobody bids for it   no take-profit: there is nobody to sell to. The stop
                           is judged on our side's lowest ASK, the most anyone
                           could get: other sellers already ask that little, so
                           the position is worth less still. _place_exit then
                           rests a sell 2c under that ask.
      nobody quotes at all neither. The last trade is not a quote.

    Before this, real rows read "nobody" (bid 0, ask 1.00, or a field the
    ticker left out) as a price. An empty book made a held UP position worth
    100c (take-profit, a sell rested at 98c and then followed down to the first
    bid) and a held DOWN position worth 0c (stop, a sell rested at 0.1c: the
    next buyer at any price got it for a tenth of a cent). With the ask left out
    by the ticker a DOWN position's bid came out as 100 - 0 = 99.9c and its
    stop could not fire at all."""
    if not market:
        return None, None
    side = "up" if direction == "yes" else "down"
    bid_c = _paper_side_bid_cents(market, side)
    if bid_c is not None:
        return side_prob_from_market(market, direction), bid_c / 100.0
    ask_c = _paper_side_ask_cents(market, side)
    return None, (ask_c / 100.0 if ask_c is not None else None)


def _stop_slippage(cfg: dict) -> int:
    """Cents below the bid to price a stop-loss SELL (user setting
    `crypto15m_stop_slippage_cents`), so it sweeps book depth and fills in a fast
    drop instead of resting at the top of a falling book. 0 = sell at the bid.
    Clamped 0..50."""
    try:
        return max(0, min(50, int(cfg.get("crypto15m_stop_slippage_cents", 0) or 0)))
    except (TypeError, ValueError):
        return 0


def _clamp01(v) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    if f != f:
        return 0.0
    return max(0.0, min(1.0, f))


# Exit-management config keys snapshotted onto each position at entry so its
# stop-loss / take-profit / exit threshold follow the strategy that OPENED it —
# not whatever config a later roster edit or scheduled-slot rollover resolves.
_MGMT_KEYS = (
    "crypto15m_exit_threshold",
    "crypto15m_stop_loss_pct",
    "crypto15m_take_profit_cents",
    "crypto15m_stop_slippage_cents",
)


def _mgmt_snapshot_json(cfg: dict) -> str:
    return json.dumps({k: cfg[k] for k in _MGMT_KEYS if k in cfg})


def _with_mgmt_snapshot(pos: dict, cfg: dict) -> dict:
    """Overlay a position's entry-time exit-management snapshot onto cfg, so its
    protection rules can't silently change when its runner is deleted/renamed or
    a scheduled slot rolls over mid-window. Legacy rows with no snapshot fall
    through to the live cfg unchanged."""
    raw = pos.get("mgmt_config")
    if not raw:
        return cfg
    try:
        snap = json.loads(raw)
    except (TypeError, ValueError):
        return cfg
    return {**cfg, **snap} if isinstance(snap, dict) and snap else cfg


def compute_entry_contracts(
    cfg: dict, *, entry_limit_cents: int, balance_usd: float, order_size: int
) -> int:
    price = max(0.01, int(entry_limit_cents) / 100.0)
    bal = max(0.0, float(balance_usd or 0.0))
    mode = (cfg.get("crypto15m_sizing_mode") or "fixed").lower()

    if mode == "balance_pct" and bal > 0:
        pct = _clamp01(cfg.get("crypto15m_balance_pct", 0.02))
        contracts = int((bal * pct) // price)
    else:
        contracts = max(1, int(order_size))

    max_loss = _clamp01(cfg.get("crypto15m_max_loss_pct", 0.0))
    if max_loss > 0 and bal > 0:
        contracts = min(contracts, int((bal * max_loss) // price))

    return max(0, contracts)


def _crypto_shard_cash_usd() -> Optional[float]:
    """Cash on the exchange shard hosting the 15m crypto markets, or None.

    None means UNKNOWN — no successful balance read, a key whose response
    carries no per-shard breakdown, or a series we have not seen a market from
    yet — and every caller must fail OPEN on it.
    """
    series = crypto15m.SERIES[0]["series"] if crypto15m.SERIES else ""
    idx = kalshi_api.shard_for_ticker(series)
    if idx is None:
        return None
    shards = trader.cached_shard_balances()
    if not shards:
        return None
    return shards.get(int(idx))


async def _balance_readable(cfg: dict, env: str) -> bool:
    if trader.balance_is_recent(cfg, env):
        return True
    try:
        # Bounded: its own retries run past a minute, and this is the pass that
        # also looks after open positions.
        await asyncio.wait_for(trader.refresh_balance(cfg, force=True), 5.0)
    except Exception as e:
        logger.info("15m balance check failed: %s", type(e).__name__)
    return trader.balance_is_recent(cfg, env)


async def _bankroll_usd(cfg: dict, authed: bool) -> float:
    """Money this engine can actually deploy.

    Kalshi's balance is the account-wide sum across every exchange shard, but a
    15m crypto order can only be collateralised by cash sitting on the CRYPTO
    shard. Sizing from the account total therefore computed orders the exchange
    would refuse: $1,950 on the general shard and $50 on crypto, at a 5%
    balance_pct, asked for ~$99 of contracts against $50 — rejected, booked as
    an error, and recomputed identically every 15-minute window while the UI
    showed a healthy bankroll. The starved-shard banner did not fire either,
    because that test is for an affirmative ZERO, not for "not enough".

    Clamped only when the shard balance is KNOWN, preserving the fail-open the
    rest of the shard handling documents. Only `balance_pct` sizing reads this;
    the default `fixed` mode is balance-independent and unaffected.
    """
    if authed:
        try:
            cents, _port = await trader.refresh_balance(cfg, force=False)
            if cents > 0:
                usd = cents / 100.0
                # With the shard rail on (Live, the default), an order's
                # shortfall is moved onto the crypto shard before it is sent,
                # so the whole account can back it; the clamp is for a user
                # who switched the rail off.
                here = None if shard_rail.enabled(cfg) else _crypto_shard_cash_usd()
                return min(usd, here) if here is not None else usd
        except Exception as e:
            # The configured start bankroll stands in below, so a %-of-balance
            # order is then sized from a number that may not match the account.
            logger.warning("15m bankroll: balance read failed, sizing from "
                           "start_bankroll_usd instead: %s", e)
    return max(0.0, float(cfg.get("start_bankroll_usd", 0.0) or 0.0))




def _iso(s):
    if not s or not isinstance(s, str):
        return s
    s = s.strip()
    if not s:
        return s
    if s.endswith("Z") or "+" in s[10:]:
        return s.replace(" ", "T")
    return s.replace(" ", "T") + "Z"


def _pos_to_js(r: dict) -> dict:
    def _f(k):
        return float(r[k]) if r.get(k) is not None else None
    return {
        "id": int(r["id"]),
        "asset": r["asset"], "series": r.get("series") or "",
        "ticker": r.get("ticker") or "",
        "side": r.get("side") or "", "direction": r.get("direction") or "",
        "targetContracts": int(r.get("target_contracts") or 0),
        "filledContracts": int(r.get("filled_contracts") or 0),
        "entryLimitCents": float(r.get("entry_limit_cents") or 0),
        "avgEntryCents": _f("avg_entry_cents"),
        "costUsd": float(r.get("cost_usd") or 0.0),
        "status": r.get("status") or "",
        "exitReason": r.get("exit_reason"),
        "exitLimitCents": float(r["exit_limit_cents"]) if r.get("exit_limit_cents") is not None else None,
        "proceedsUsd": _f("proceeds_usd"),
        "feesUsd": float(r.get("fees_usd") or 0.0) + float(r.get("exit_fees_usd") or 0.0),
        "confidence": float(r.get("confidence") or 0.0),
        "entryDeltaUsd": _f("entry_delta_usd"),
        "outcomeCorrect": int(r["outcome_correct"]) if r.get("outcome_correct") is not None else None,
        "settlementUsd": _f("settlement_usd"),
        "pnlUsd": _f("pnl_usd"),
        "resolved": bool(r.get("resolved") or 0),
        "dryRun": bool(r.get("dry_run") or 0),
        "closeTime": _iso(r.get("close_time")) or "",
        "strategy": r.get("strategy") or "",
        "runnerId": r.get("runner_id") or "",
        "kalshiEnv": r.get("kalshi_env") or db.RETIRED_ENV,
        "createdAt": _iso(r.get("created_at")) or "",
        "resolvedAt": _iso(r.get("resolved_at")),
        "error": r.get("error"),
        # Why a paper row holds fewer contracts than it asked for (or none
        # yet): the order book showed no more. None = nothing to say.
        "fillNote": r.get("fill_note"),
    }




def _unfunded_shard(ticker: str) -> Optional[str]:
    """The engine hosting `ticker` if it holds none of our collateral.

    Kalshi allocates collateral PER SHARD and crypto lives on its own one, so
    an account whose cash all sits on the general shard cannot open a crypto
    position — and the rejection says only `user_not_found: <uuid>`, naming
    nothing the user can act on. A beta user hit exactly that on a BTC entry
    (2026-08-25). Catching it here turns a doomed order, repeated every cycle,
    into one clear line.

    FAILS OPEN, deliberately. Three different unknowns — no successful balance
    read, a key whose response carries no per-shard breakdown, or a series we
    have not seen a market from yet — all return None and let the order go.
    Blocking trading on a number we could not read would be a worse failure
    than the rejection it prevents.
    """
    idx = kalshi_api.shard_for_ticker(ticker)
    if idx is None:
        return None
    shards = trader.cached_shard_balances()
    if not shards:
        return None
    here = shards.get(int(idx))
    if here is None or here > 0:
        return None
    return kalshi_api.shard_name(idx)

def plan_entry(a: dict, cfg: dict) -> Optional[dict]:
    """Side, order style and limit for an entry the gate accepted, or None when
    the price rules refuse it. Pure, and shared with replay.py: the backtest
    used to price entries by its own rule (always filled, at the ask) while the
    engine rested maker bids, so it scored a strategy nobody was running."""
    mode = (cfg.get("crypto15m_direction_mode") or "favorite").lower()
    favorite = a.get("favorite")
    fav_price = float(a.get("favoritePrice") or 0.0)
    if _is_directional_rules(cfg):
        # Directional rules chose the side (yes→up / no→down); pay its ask.
        side = _directional_rules_side(a, cfg)[0]
        if side not in ("up", "down"):
            return None
        ask = a.get("upAsk") if side == "up" else a.get("downAsk")
        entry_cost = float(ask or a.get("entryCost") or (fav_price if side == favorite else 1.0 - fav_price))
        conf = entry_cost * 100.0
    elif mode == "contrarian":
        side = "down" if favorite == "up" else "up"
        entry_cost = max(0.01, 1.0 - fav_price)
        conf = entry_cost * 100.0
    elif mode == "model":
        # NOT `or 0.5`: modelProb of EXACTLY 0.0 (down near-certain — the
        # strongest snipe there is) is falsy, and the fallback flipped the
        # side to UP at 50/50 (real trade #346 bought UP with the model at
        # 0.0000). None can't reach here (should_enter gates it), but guard.
        mp_raw = a.get("modelProb")
        mp = float(mp_raw) if mp_raw is not None else 0.5
        side = "up" if mp >= 0.5 else "down"
        ask = a.get("upAsk") if side == "up" else a.get("downAsk")
        entry_cost = float(ask or a.get("entryCost") or fav_price)
        conf = (mp if side == "up" else 1.0 - mp) * 100.0
    else:
        side = favorite
        entry_cost = float(a.get("entryCost") or fav_price)
        conf = fav_price * 100.0
    style = (cfg.get("crypto15m_entry_style") or "maker").lower()
    if mode == "model":
        # The sniper's edge is minutes from expiry — a resting maker bid would
        # miss the window. Always take the ask.
        style = "taker"
    if style == "maker":
        limit_cents = maker_limit_cents(side, a.get("yesBid"), a.get("yesAsk"), entry_cost)
    else:
        limit_cents = entry_limit_cents(entry_cost, crypto15m._const(cfg, "entry_diff"))
    # HARD threshold floor (strict mode, favorite strategy only): the user's
    # entry_threshold applies to the price actually PAID, not just the
    # mid-derived favorite probability. On a thin/one-sided book the mid can say
    # "85c favorite" while the executable ask is far lower (the 71c NO case) —
    # a favorite that cheap isn't really that strong, so skip. A maker bid is
    # floored AT the threshold so a fill can never land below it either.
    # (Model mode has its own gates; flooring its limit at the favorite
    # threshold would be interference.)
    if (
        mode == "favorite"
        and not cfg.get("crypto15m_use_rules")
        and bool(cfg.get("crypto15m_strict_threshold", True))
    ):
        thr_cents = int(round(crypto15m._const(cfg, "entry_threshold") * 100))
        if int(round(entry_cost * 100)) < thr_cents:
            logger.info(
                f"[crypto15m] skip {a.get('asset')}: strict threshold — buy price "
                f"{entry_cost * 100:.0f}c below the {thr_cents}c floor "
                f"(thin book: mid says favorite, ask disagrees)"
            )
            return None
        limit_cents = max(limit_cents, min(99, thr_cents))
    return {"side": side, "style": style, "limit_cents": limit_cents,
            "conf": conf, "mode": mode}


async def _open_entry(
    a: dict, cfg: dict, env: str, balance_usd: float,
    *, runner_id: str = "", paper: bool = False,
) -> Optional[dict]:
    if on_list_price(a):
        return None       # should_enter refuses it first; no caller gets past this
    plan = plan_entry(a, cfg)
    if plan is None:
        return None
    side, limit_cents, conf, mode = (
        plan["side"], plan["limit_cents"], plan["conf"], plan["mode"])
    direction = direction_for_favorite(side)
    order_size = compute_entry_contracts(
        cfg,
        entry_limit_cents=limit_cents,
        balance_usd=balance_usd,
        order_size=max(1, int(cfg.get("crypto15m_order_size", 1))),
    )
    # Aggregate 15m exposure cap: the assets' windows are one correlated crypto
    # bet, so total committed 15m cost is capped at a fraction of the bankroll.
    # Bankroll = cash + FILLED 15m cost only: Kalshi's balance is NOT reduced
    # by resting orders (see trader.refresh_balance), so counting resting entry
    # notional in the bankroll too counted that cash twice and loosened the cap
    # by resting_notional × cap_pct. The full committed total (filled + resting)
    # still consumes the budget. Trim the order to the remaining budget rather
    # than skipping outright.
    cap_pct = _clamp01(cfg.get("crypto15m_max_total_pct", 0.0))
    # Fail-safe: the cap is ARMED but the bankroll is unreadable (balance fetch
    # failed and no start bankroll) — the cap math can't run, and silently
    # skipping it is exactly the degraded state where an uncapped fixed-size
    # runner does the most damage. Block LIVE entries until balance reads;
    # paper keeps trading (its money is simulated, and blocking paper would
    # strand unauthed users who can't fetch a balance at all).
    if cap_pct > 0 and balance_usd <= 0 and not paper:
        logger.info(
            f"[crypto15m] skip {a.get('asset')}: exposure cap armed "
            f"({cap_pct:.0%}) but bankroll unreadable — blocking LIVE entry"
        )
        return None
    if cap_pct > 0 and balance_usd > 0:
        with db.get_db() as conn:
            committed = db.open_crypto15m_committed_usd(conn, env)
            filled_cost = db.open_crypto15m_filled_cost_usd(conn, env)
        budget = (balance_usd + filled_cost) * cap_pct - committed
        price = max(0.01, limit_cents / 100.0)
        order_size = min(order_size, int(max(0.0, budget) // price))
        if order_size < 1:
            logger.info(
                f"[crypto15m] skip {a.get('asset')}: aggregate 15m exposure cap "
                f"(${committed:.2f} committed >= {cap_pct:.0%} of bankroll)"
            )
            return None
    if order_size < 1:
        logger.info(
            f"[crypto15m] skip {a.get('asset')}: sizing yielded 0 contracts "
            f"(risk budget too small at {limit_cents}c)"
        )
        return None
    # HARD wall-clock guard at ORDER time (not snapshot time — the snapshot
    # can be ~3-7s stale): never place an entry within 10s of the close. Real
    # trade #402 went out at T−2s, its cancel raced a maker fill, and 8
    # untracked contracts rode into settlement (−$6.56 off the books). Nothing
    # good happens ordering into the last seconds of the settlement window.
    close_epoch = crypto15m._parse_close_epoch(a.get("closeTime") or "")
    if close_epoch is not None and close_epoch - kalshi_auth.server_now() < 10.0:
        logger.info(f"[crypto15m] skip {a.get('asset')}: <10s to close at order time")
        return None
    ticker = a.get("ticker")
    coid = f"krypt-c15-{a['asset']}-{uuid.uuid4().hex[:8]}"
    # Stamp WHICH strategy opened this row so per-strategy P&L is computable
    # (before this, sniper results were indistinguishable from favorite-follow).
    ml = a.get("minsLeft")
    strategy = "rules" if cfg.get("crypto15m_use_rules") else mode
    if mode == "model" and ml is not None and float(ml) < 1.0:
        strategy = "model_fm"  # final-minute strike — its own risk profile
    row = {
        "asset": a["asset"], "series": a["series"], "ticker": ticker,
        "side": side, "direction": direction,
        "target_contracts": order_size, "entry_limit_cents": limit_cents,
        "client_order_id": coid, "close_time": a.get("closeTime") or "",
        "confidence": conf, "strategy": strategy,
        "entry_delta_usd": a.get("deltaUsd"), "kalshi_env": env,
        "runner_id": runner_id,
        # Freeze the exit rules THIS strategy is opening with (see
        # _with_mgmt_snapshot) so a later roster/schedule change can't silently
        # disable the stop-loss/TP on an already-open position.
        "mgmt_config": _mgmt_snapshot_json(cfg),
        "sent_ms": latency.engine_now_ms(),
    }

    if paper:
        # Paper runner: no real order. Rest a dry_run row at the same limit the
        # live path would have placed — _paper_manage_position simulates the
        # fill against live quotes on the next tick (maker: fills when the
        # executable ask reaches the limit; unfilled by close → canceled). All
        # the gating above (sizing, exposure cap, wall-clock guard) already ran
        # identically to live, so paper P&L transfers to a live promotion.
        # It buys only the contracts the order book shows inside the limit
        # (paper_cross_at_once now, _paper_manage_position later), so a row
        # can hold fewer than target_contracts, as a real part-filled one does.
        row.update({"status": "submitted", "dry_run": True})
        with db.get_db() as conn:
            pid = db.insert_crypto15m_position(conn, row)
            logger.info(
                f"[paper] entry {a['asset']} {direction} x{order_size} @ "
                f"{limit_cents}c (runner {runner_id or 'default'})"
            )
        paper_cross_at_once(pid, a, side, limit_cents, order_size)
        with db.get_db() as conn:
            return db.fetch_crypto15m_by_id(conn, pid)

    # Insert the row BEFORE the POST. If the process dies between the POST and
    # the insert (Electron watchdog SIGKILL, crash, locked DB), the live order
    # would have NO row and — because this series is excluded from the main
    # reconcile — zero recovery path: real fills settling completely off-book.
    # A 'placing' row costs nothing and lets _poll_entry resolve the truth via
    # the coid on the next tick no matter where we died.
    row.update({"status": "placing", "dry_run": False})
    with db.get_db() as conn:
        pid = db.insert_crypto15m_position(conn, row)

    # Collateral lives per exchange shard. Placing into one that holds none of
    # it is rejected with an opaque `user_not_found`, so refuse it here where
    # we can say why. Cached balance + cached shard map: no network call in a
    # path that runs seconds before the market closes.
    # ...unless the shard rail is on: then place_limit_order moves the
    # shortfall onto that shard first (shard_rail.py).
    starved = None if shard_rail.enabled(cfg) else _unfunded_shard(ticker or "")
    if starved and not paper:
        logger.error(
            f"[crypto15m] skip {a.get('asset')}: Kalshi holds $0.00 of your "
            f"collateral on the {starved} exchange shard, which hosts "
            f"{ticker}. Kalshi allocates collateral per shard — move funds to "
            f"{starved} at "
            f"{kalshi_api.web_exchange_indexes_url(kalshi_auth.get_env())} "
            f"and entries will place. Nothing was sent."
        )
        with db.get_db() as conn:
            db.update_crypto15m_position(
                conn, pid,
                error=f"no collateral on the {starved} exchange shard")
            _mark_resolved(conn, pid, status="error")
            return db.fetch_crypto15m_by_id(conn, pid)

    try:
        resp = await kalshi_api.place_limit_order(
            ticker=ticker, side=direction, action="buy",
            count=order_size, price_cents=limit_cents, client_order_id=coid,
            pin_env=env,
        )
    except Exception as e:
        # The POST may have reached Kalshi with the response lost (timeout, or a
        # retry rejected as a duplicate client_order_id). Look the order up by
        # our coid before booking 'error' — an unacknowledged LIVE order would
        # otherwise trade real money with no stop-loss, no take-profit and no
        # settlement booking.
        if kalshi_api.is_scope_changed(e):
            recovered, lookup_ok = None, True   # refused before sending
        else:
            recovered, lookup_ok = await _lookup_lost_order(coid, ticker or "", pin_env=env)
        # An opaque rejection strands the user: Kalshi's `user_not_found:
        # <uuid>` names nothing they can act on, and a beta report on
        # 2026-08-25 was exactly this on a BTC entry. Explained once here,
        # before anything is written, so the log line and the position's
        # stored error both say what to actually do about it.
        detail = str(e)
        if kalshi_api.is_user_not_found(e):
            try:
                detail = await kalshi_api.explain_order_rejection(
                    e, ticker=ticker or "")
            except Exception:
                pass
        with db.get_db() as conn:
            if isinstance(recovered, dict) and recovered.get("order_id"):
                db.update_crypto15m_position(
                    conn, pid, status="submitted",
                    kalshi_order_id=recovered.get("order_id"),
                )
                logger.warning(
                    f"[crypto15m] entry {a['asset']} recovered via client_order_id "
                    f"after order error: {e}"
                )
            elif lookup_ok:
                # Lookup succeeded and found nothing — the POST never landed.
                db.update_crypto15m_position(conn, pid, error=detail[:400])
                _mark_resolved(conn, pid, status="error")
                logger.error(f"[crypto15m] entry order failed {a['asset']}: {detail}")
            else:
                # Couldn't check (network down) — leave 'placing'; _poll_entry's
                # placing branch resolves the truth on the next tick.
                db.update_crypto15m_position(conn, pid, error=f"UNCONFIRMED: {detail[:160]}")
            return db.fetch_crypto15m_by_id(conn, pid)

    order = (resp.get("order") if isinstance(resp, dict) else None) or resp or {}
    with db.get_db() as conn:
        db.update_crypto15m_position(
            conn, pid, status="submitted",
            kalshi_order_id=order.get("order_id") if isinstance(order, dict) else None,
        )
        logger.info(f"[live] entry {a['asset']} {direction} x{order_size} @ {limit_cents}c")
        return db.fetch_crypto15m_by_id(conn, pid)




def _mark_resolved(conn, pid: int, **fields) -> None:
    db.update_crypto15m_position(conn, pid, resolved=1, **fields)
    conn.execute(
        "UPDATE crypto15m_positions SET resolved_at=datetime('now') WHERE id=?", (pid,)
    )


async def _poll_entry(pos: dict, cfg: dict) -> Optional[dict]:
    pid, kid = pos["id"], pos.get("kalshi_order_id")
    if not kid:
        # 'placing' (crash between insert and POST resolution) or a lost
        # response with an unconfirmable lookup: resolve the truth by coid.
        coid = pos.get("client_order_id")
        if not coid:
            return None
        found, confirmed = await _lookup_lost_order(coid, pos.get("ticker") or "",
                                                    pin_env=pos.get("kalshi_env") or None)
        with db.get_db() as conn:
            if found and found.get("order_id"):
                db.update_crypto15m_position(
                    conn, pid, status="submitted",
                    kalshi_order_id=found.get("order_id"),
                )
                logger.warning(f"[crypto15m] adopted orphan entry via coid ({pos.get('asset')})")
            elif confirmed:
                # Confirmed absent — the order never existed; free the slot.
                _mark_resolved(conn, pid, status="canceled", exit_reason="never_placed")
            return db.fetch_crypto15m_by_id(conn, pid)
    parsed = None
    try:
        resp = await kalshi_api.get_order(kid, pin_env=pos.get("kalshi_env") or None)
        order = (resp.get("order") if isinstance(resp, dict) else resp) or {}
        parsed = trader._parse_kalshi_order(order)
    except Exception as e:
        logger.debug(f"[crypto15m] entry poll {kid}: {e}")

    filled = int(parsed.get("filled") or 0) if parsed else 0
    remaining = int(parsed.get("remaining") or 0) if parsed else 0

    if filled > 0 and remaining <= 0:
        with db.get_db() as conn:
            db.update_crypto15m_position(
                conn, pid, status="filled",
                filled_contracts=filled,
                cost_usd=parsed["cost_cents"] / 100.0,
                avg_entry_cents=parsed["avg_cents"],
                fees_usd=float(parsed.get("fees_usd") or 0.0),
            )
            return db.fetch_crypto15m_by_id(conn, pid)

    if filled > 0 and filled != int(pos.get("filled_contracts") or 0):
        with db.get_db() as conn:
            db.update_crypto15m_position(
                conn, pid,
                filled_contracts=filled,
                cost_usd=parsed["cost_cents"] / 100.0,
                avg_entry_cents=parsed["avg_cents"],
                fees_usd=float(parsed.get("fees_usd") or 0.0),
            )

    if _entry_expired(pos, cfg):
        return await _cancel_entry_and_finalize(pos, kid, filled)
    return None


async def _cancel_entry_and_finalize(pos: dict, kid: str, filled: int) -> Optional[dict]:
    """Cancel a resting entry and book its CONFIRMED final state: any filled
    portion becomes a real (smaller) 'filled' position, a confirmed zero fill
    books 'canceled', an unconfirmable read keeps the row open to retry.
    Shared by the expiry path and the partial-fill stop-loss path.

    Reads the FINAL fill state with retries — the cancel can race a fill, and
    a single stale/failed read here once booked a maker-FILLED order as
    "canceled 0/8" (real order a18e5ca1: 8 untracked contracts rode into
    settlement, −$6.56 off the books). Never book canceled without a CONFIRMED
    zero-fill read (a second cancel next tick just 404s)."""
    pid = pos["id"]
    # Cancel and re-read pinned to the ROW's scope: a Paper<->Live switch
    # between ticks otherwise asks the other book about this id, and its 404
    # reads as "gone" here.
    try:
        await kalshi_api.cancel_order(kid, ticker=pos.get("ticker"), pin_env=pos.get("kalshi_env") or None)
    except Exception as e:
        # Often just "already gone"; the read below decides what happened.
        logger.info("15m cancel of entry %s failed: %s", kid, e)
    final_filled, final_cost, final_avg, final_fees = filled, None, None, None
    read_ok = False
    # A zero-fill read is NOT enough to book "canceled". The cancel above
    # swallows its exception, and _signed_request re-raises after retrying, so
    # a cancel that 5xx'd or timed out leaves the buy RESTING — and the
    # follow-up read then says exactly what an unfilled resting order says:
    # status "resting", fill 0. Booking that as canceled resolves the row, and
    # get_open_crypto15m filters resolved=0 while the main reconcile skips the
    # crypto15m series entirely, so the order stays live, fills, and settles
    # with no row, no stop-loss and no P&L. That is the -$6.56 incident this
    # docstring already records. Require a TERMINAL status, exactly as
    # _chase_exit does, and otherwise fall through to the UNCONFIRMED branch
    # that keeps the row open to retry.
    final_dead = False
    final_status = ""
    # The terminating condition a status check alone does not give you: Kalshi
    # stops matching at the close, so a resting order on a CLOSED market can
    # never fill again regardless of what get_order still reports. Requiring a
    # terminal status without this left a row whose status stayed 'resting'
    # retrying every poll forever — seen in a beta log at ~4s intervals for the
    # same order id. The zero-fill branch below still gates on `read_ok` and on
    # `final_filled > 0` being handled first, so a fill is never booked away.
    _close_epoch = crypto15m._parse_close_epoch(pos.get("close_time") or "")
    market_closed = (_close_epoch is not None
                     and time.time() > _close_epoch + _CLOSED_ORDER_GRACE_SEC)
    for attempt in range(3):
        try:
            resp2 = await kalshi_api.get_order(kid, pin_env=pos.get("kalshi_env") or None)
            order2 = (resp2.get("order") if isinstance(resp2, dict) else resp2) or {}
            p2 = trader._parse_kalshi_order(order2)
            read_ok = True
            final_status = str(p2.get("status") or "").lower()
            # Terminal status, OR nothing left that could ever fill. The second
            # test keeps this working if a body arrives with no status field at
            # all; "resting with N remaining" is the one shape that must NOT
            # count as dead.
            final_dead = (
                final_status in _DEAD_ORDER_STATUSES
                or int(p2.get("remaining") or 0) <= 0
            )
            if int(p2.get("filled") or 0) >= final_filled:
                final_filled = int(p2["filled"])
                final_cost = p2["cost_cents"] / 100.0
                final_avg = p2["avg_cents"]
                final_fees = float(p2.get("fees_usd") or 0.0)
            break
        except Exception:
            if attempt < 2:
                await asyncio.sleep(0.5)
    with db.get_db() as conn:
        if final_filled > 0:
            upd = {"status": "filled", "filled_contracts": final_filled}
            if final_cost is not None:
                upd["cost_usd"] = final_cost
                upd["avg_entry_cents"] = final_avg
                upd["fees_usd"] = final_fees
            db.update_crypto15m_position(conn, pid, **upd)
        elif read_ok and (final_dead or market_closed):
            _mark_resolved(conn, pid, status="canceled", exit_reason="unfilled_expired")
        else:
            # Throttled: this branch runs on every poll (~4s) for as long as the
            # order stays unconfirmable, and one stuck row filled a beta user's
            # log with the same line hundreds of times.
            if _warn_once(f"cancel-unconfirmed:{pid}", 120.0):
                logger.warning(
                    f"[crypto15m] {pos.get('asset')} entry {kid}: cancel sent "
                    f"but the order is not confirmed dead "
                    f"(read_ok={read_ok}, status={final_status or '?'!r}) — "
                    f"keeping row open to retry"
                )
        return db.fetch_crypto15m_by_id(conn, pid)


def _entry_expired(pos: dict, cfg: dict) -> bool:
    if _pair_entry_stale(pos):
        return True
    close_epoch = crypto15m._parse_close_epoch(pos.get("close_time") or "")
    if close_epoch is None:
        return False
    lead = max(0.0, float(cfg.get("crypto15m_maker_cancel_min", 0.0) or 0.0)) * 60.0
    return kalshi_auth.server_now() >= close_epoch - lead


# A MARKETABLE entry limit (ask + markup) that hasn't filled within this
# long means the book moved away and the order is now a resting bid that
# only fills when price comes DOWN through it — adverse by construction.
# Cancel and let a fresh gate pass re-enter on a genuine dip (partials keep
# their fills via the normal expiry path). Applies to pair entries AND
# model/sniper entries: the sniper's edge is the stale-quote NOW — a snipe
# that rested 4 minutes is no longer the trade the model priced (it was
# left exposed until close−cancel_min before this generalization).
_PAIR_ENTRY_TTL_SEC = 30.0
_MARKETABLE_STRATEGIES = ("pair", "model", "model_fm")


def _pair_entry_stale(pos: dict) -> bool:
    if (pos.get("strategy") or "") not in _MARKETABLE_STRATEGIES:
        return False
    ca = str(pos.get("created_at") or "")
    try:
        dt = datetime.strptime(ca[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return (datetime.now(timezone.utc) - dt).total_seconds() > _PAIR_ENTRY_TTL_SEC


async def _protect_partial_entry(pos: dict, cfg: dict) -> Optional[dict]:
    """Stop-loss protection for the FILLED portion of a still-resting entry.

    A partial fill deliberately keeps status='submitted' while the remainder
    rests — but those filled contracts are real exposure, and the stop-loss
    path only ran on status=='filled', so a partial rode unprotected until the
    entry expired (with maker_cancel_min=0 that promotion happens AT the
    close: the configured stop was silently bypassed). When the stop fires on
    the filled portion: cancel the resting remainder, book the confirmed
    filled portion as a real (smaller) position, and place the exit.

    Take-profit is deliberately NOT evaluated here — missing a TP on a partial
    leaves profit on the table (the harmless direction); the stop is the
    safety rail. Live rows only: a part-filled PAPER entry gets the same stop
    in _paper_manage_position, on the order book it fills from."""
    with db.get_db() as conn:
        # _poll_entry may have just written fill progress — read the truth.
        fresh = db.fetch_crypto15m_by_id(conn, pos["id"]) or pos
    filled = int(fresh.get("filled_contracts") or 0)
    kid = fresh.get("kalshi_order_id")
    if filled <= 0 or not kid or fresh.get("dry_run") or fresh.get("resolved"):
        return None
    # The ticker, else the order book, else (last) the cached page: exit_quote.
    market = await exit_quote(fresh["ticker"])
    if market is None:
        return None
    _tp_mark, stop_mark = exit_marks(market, fresh["direction"])
    # should_stop_loss gates on status=='filled'; evaluate a view of the filled
    # portion (cost_usd already reflects only the filled contracts — the
    # partial-progress branch of _poll_entry books the parsed fill cost).
    view = {**fresh, "status": "filled"}
    if not should_stop_loss(view, stop_mark, cfg):
        return None
    logger.warning(
        f"[crypto15m] stop-loss on PARTIAL entry {fresh.get('asset')} "
        f"({filled}/{fresh.get('target_contracts')} filled) — canceling the "
        f"resting remainder and exiting the filled portion"
    )
    row = await _cancel_entry_and_finalize(fresh, kid, filled)
    if not row or row.get("status") != "filled" or int(row.get("filled_contracts") or 0) <= 0:
        # canceled outright, or the final state is unconfirmed — the row stays
        # in its booked state and the next tick re-evaluates.
        return row
    return await _place_exit(row, market, cfg, reason="stop_loss") or row


async def _place_exit(
    pos: dict, market: Optional[dict], cfg: dict, *, reason: str = "stop_loss"
) -> Optional[dict]:
    """Sell the held position at the best bid. Shared by the stop-loss and the
    per-bet take-profit; `reason` ('stop_loss' | 'take_profit') tags the exit leg
    so _chase_exit/_settle_if_closed preserve it and the UI can label it. A
    stop-loss prices `crypto15m_stop_slippage_cents` THROUGH the bid to sweep a
    falling book; a take-profit sells AT the bid (it's already a winner — no need
    to give up extra cents)."""
    pid, ticker, direction = pos["id"], pos["ticker"], pos["direction"]
    filled = int(pos.get("filled_contracts") or 0)
    slippage = _stop_slippage(cfg) if reason == "stop_loss" else 0
    # Deci-cent aware: 15m books tick in 0.1c in the deep-favorite band, and a
    # real bid level is tick-valid by construction — selling AT it (minus the
    # whole-cent slippage) stays on the grid. Quantizing to whole cents rested
    # exits up to 0.5c ABOVE the true bid, where they never filled.
    exit_cents: Optional[float] = None
    try:
        book = await kalshi_api.get_orderbook(ticker)
        bids = book.get(direction) or []
        if bids:
            exit_cents = max(float(b[0]) for b in bids if b and b[0] is not None)
    except Exception:
        exit_cents = None
    if exit_cents is None:
        # The full book shows no bid for our side, or could not be read: price
        # from the quote the exit was judged on, 2c under its middle (the bid
        # alone when nobody offers). When nobody BIDS that is 2c under our
        # side's lowest ask: the sell rests first in line, _chase_exit leaves
        # it there while nobody bids, and moves it down to the first bid under
        # it (within a second with fast exits). Never the last trade, and never
        # no number at all: that came out as -2c, floored to 0.1c, and a real
        # position rested for sale at a tenth of a cent for the next buyer at
        # any price. With nobody quoting either side nothing is sent, and the
        # next pass looks again.
        tp_mark, stop_mark = exit_marks(market, direction)
        mark = tp_mark if tp_mark is not None else stop_mark
        if mark is None:
            if _warn_once(f"exit-no-quote:{pid}", 30.0):
                logger.warning(
                    f"[live] {reason} sell {pos['asset']}: nobody quotes this "
                    f"market right now, so there is no price to sell at. "
                    f"Nothing was sent; trying again on the next pass.")
            return None
        exit_cents = round(mark * 100, 1) - 2
    # Price `slippage` cents THROUGH the bid so a stop-loss sweeps depth and fills
    # instead of resting at the top of a falling book (0 for a take-profit).
    exit_cents = round(max(0.1, min(99.9, exit_cents - slippage)), 1)

    coid = f"krypt-c15x-{pos['asset']}-{uuid.uuid4().hex[:8]}"
    try:
        resp = await kalshi_api.place_limit_order(
            ticker=ticker, side=direction, action="sell",
            count=filled, price_cents=exit_cents, client_order_id=coid,
            pin_env=pos.get("kalshi_env") or None,
        )
    except Exception as e:
        # The POST may have been DELIVERED despite the exception (timeout after
        # delivery; the transport retry re-sends the same coid and Kalshi
        # rejects it as a duplicate). If we book only an error note, the next
        # tick re-fires the stop with a NEW coid alongside the live sell —
        # selling more than held on Kalshi's single book BUYS the opposite
        # side with real cash. Adopt-or-confirm before giving up.
        found, confirmed = await _lookup_lost_order(coid, ticker,
                                                    pin_env=pos.get("kalshi_env") or None)
        with db.get_db() as conn:
            if found:
                db.update_crypto15m_position(
                    conn, pid, status="exiting", exit_reason=reason,
                    exit_client_order_id=coid,
                    exit_kalshi_order_id=found.get("order_id"),
                    exit_limit_cents=exit_cents,
                )
                logger.warning(f"[live] {reason} sell {pos['asset']}: response lost, recovered via coid")
            elif confirmed:
                # Lookup succeeded and no order exists — the POST really never
                # landed. Safe to leave 'filled' so the exit re-fires fresh.
                db.update_crypto15m_position(conn, pid, error=f"{reason} sell failed: {str(e)[:160]}")
            else:
                # Couldn't even check (network down). Park as 'exiting' with no
                # kid — _poll_exit's no-kid branch resolves the truth before
                # any second sell can be placed.
                db.update_crypto15m_position(
                    conn, pid, status="exiting", exit_reason=reason,
                    exit_client_order_id=coid,
                    error=f"{reason} sell UNCONFIRMED: {str(e)[:120]}",
                )
            return db.fetch_crypto15m_by_id(conn, pid)

    order = (resp.get("order") if isinstance(resp, dict) else None) or resp or {}
    label = reason.upper().replace("_", "-")
    with db.get_db() as conn:
        db.update_crypto15m_position(
            conn, pid, status="exiting", exit_reason=reason,
            exit_client_order_id=coid,
            exit_kalshi_order_id=order.get("order_id") if isinstance(order, dict) else None,
            exit_limit_cents=exit_cents,
        )
        logger.info(f"[live] {label} sell {pos['asset']} x{filled} @ {exit_cents}c")
        return db.fetch_crypto15m_by_id(conn, pid)


async def _lookup_lost_order(coid: str, ticker: str,
                             pin_env: Optional[str] = None) -> tuple[Optional[dict], bool]:
    """After a place-order exception, find out whether the POST actually
    landed. Returns (order_or_None, confirmed): confirmed=True means the
    lookup itself succeeded, so a None order is a REAL absence — only then is
    it safe to re-place without risking a double order.

    `pin_env`: the scope the order was sent under. Looked up anywhere else (a
    live order looked for in the paper book after a switch) a miss proves
    nothing, so a pinned lookup across a switch fails instead of confirming."""
    try:
        found = await kalshi_api.find_order_by_client_id(coid, ticker=ticker, pin_env=pin_env)
        return found, True
    except Exception:
        return None, False


async def _poll_exit(pos: dict) -> Optional[dict]:
    pid, kid = pos["id"], pos.get("exit_kalshi_order_id")
    if not kid:
        # An exit whose POST response was lost parks here with the coid but no
        # order id (see _place_exit / _chase_exit). Resolve the truth before
        # anything else may sell again.
        coid = pos.get("exit_client_order_id")
        if not coid:
            return None
        found, confirmed = await _lookup_lost_order(coid, pos.get("ticker") or "",
                                                    pin_env=pos.get("kalshi_env") or None)
        with db.get_db() as conn:
            if found:
                db.update_crypto15m_position(
                    conn, pid, exit_kalshi_order_id=found.get("order_id")
                )
            elif confirmed:
                # Confirmed absent — the sell never landed; go back to 'filled'
                # so the stop/TP logic re-fires a fresh exit next tick.
                db.update_crypto15m_position(conn, pid, status="filled")
        return None
    try:
        resp = await kalshi_api.get_order(kid, pin_env=pos.get("kalshi_env") or None)
        order = (resp.get("order") if isinstance(resp, dict) else resp) or {}
        parsed = trader._parse_kalshi_order(order)
    except Exception:
        return None
    # A SALE: whole contracts rounded up (never believe fewer were sold than
    # were), and the cash from Kalshi's exact count.
    sold = _sold(parsed)
    remaining = int(parsed.get("remaining") or 0)
    exit_fees = float(parsed.get("fees_usd") or 0.0)
    # Kalshi reports a SELL's taker/maker_fill_cost as the OFFSETTING-leg cost
    # basis (sold*(100-sell_price)), NOT the cash received. Actual cash proceeds =
    # face value (sold contracts * $1) minus that complement. (A BUY's cost_cents
    # IS the cost paid, so the entry path is unaffected — this is exit-only.)
    proceeds = _sold_exact(parsed) - parsed["cost_cents"] / 100.0

    held = int(pos.get("filled_contracts") or 0)
    # A position is fully exited ONLY when every held contract is confirmed
    # sold. `remaining <= 0` alone is NOT that: Kalshi zeroes remaining_count on
    # a CANCELED order, so a partially-filled exit whose remainder was canceled
    # (by the chase, by market close, or manually) would be booked as a full
    # exit while the residual contracts ride on Kalshi unbooked — their
    # settlement cash would never be recorded. A canceled partial stays
    # 'exiting' so _settle_if_closed books partial proceeds + residual payout.
    if sold > 0 and remaining <= 0 and sold >= held:
        pnl = (
            proceeds - float(pos.get("cost_usd") or 0.0)
            - float(pos.get("fees_usd") or 0.0) - exit_fees
        )
        with db.get_db() as conn:
            _mark_resolved(
                conn, pid, status="exited",
                exit_filled_contracts=sold, proceeds_usd=proceeds,
                exit_fees_usd=exit_fees,
                pnl_usd=pnl, outcome_correct=1 if pnl > 0 else 0,
            )
            return db.fetch_crypto15m_by_id(conn, pid)

    if sold > 0 and sold != int(pos.get("exit_filled_contracts") or 0):
        with db.get_db() as conn:
            db.update_crypto15m_position(
                conn, pid, exit_filled_contracts=sold, proceeds_usd=proceeds,
                exit_fees_usd=exit_fees,
            )
    return None


async def _settle_if_closed(pos: dict, *, pin_env: Optional[str] = None) -> Optional[dict]:
    """pin_env: sign the exit-order cancel/re-read against the position's OWN
    env. The cross-env settlement sweep manages the non-active env's rows —
    signing those order lookups with the active env 404s forever, so the
    exiting row could never confirm its final fills and was eventually reaped
    to 'error' despite being cleanly settleable."""
    try:
        market = await kalshi_api.fetch_market(pos["ticker"])
    except Exception:
        return None
    payout = trader._market_yes_payout(market) if market else None
    if payout is None:
        return None

    kid = pos.get("exit_kalshi_order_id")
    if not kid and pos.get("exit_client_order_id") and pos.get("status") == "exiting":
        # A lost-response exit is still unresolved — settling now would use
        # numbers that may be missing its fills. _poll_exit adopts/reverts it
        # first; settle on a later tick.
        return None
    if kid:
        try:
            await kalshi_api.cancel_order(kid, ticker=pos.get("ticker"), pin_env=pin_env)
        except Exception as e:
            logger.info("15m cancel of exit %s before settling failed: %s", kid, e)
        # The exit may have (partially) filled between the last poll and this
        # cancel — re-read its FINAL fills so the settlement books the real
        # partial proceeds instead of a stale zero (a same-tick partial fill
        # would otherwise value already-sold contracts at the settlement payout,
        # booking a losing trade as a win). If the re-read fails outright,
        # DO NOT settle from the stale row — a wrong settlement is permanent
        # (resolved rows are never revisited); retry next tick instead.
        try:
            resp = await kalshi_api.get_order(kid, pin_env=pin_env)
            parsed = trader._parse_kalshi_order(
                (resp.get("order") if isinstance(resp, dict) else resp) or {}
            )
            sold_final = _sold(parsed)
            if sold_final > int(pos.get("exit_filled_contracts") or 0):
                with db.get_db() as conn:
                    db.update_crypto15m_position(
                        conn, pos["id"],
                        exit_filled_contracts=sold_final,
                        proceeds_usd=_sold_exact(parsed) - parsed["cost_cents"] / 100.0,
                        exit_fees_usd=float(parsed.get("fees_usd") or 0.0),
                    )
                    pos = db.fetch_crypto15m_by_id(conn, pos["id"]) or pos
        except Exception:
            return None

    filled = int(pos.get("filled_contracts") or 0)
    cost_usd = float(pos.get("cost_usd") or 0.0)
    sold = int(pos.get("exit_filled_contracts") or 0)
    partial_proceeds = float(pos.get("proceeds_usd") or 0.0)
    residual = max(0, filled - sold)
    our = payout if pos["direction"] == "yes" else (1.0 - payout)
    settlement = residual * our
    pnl = (
        partial_proceeds + settlement - cost_usd
        - float(pos.get("fees_usd") or 0.0)
        - float(pos.get("exit_fees_usd") or 0.0)
    )
    correct = 1 if our >= 0.99 else (0 if our <= 0.01 else (1 if pnl > 0.01 else 0))
    with db.get_db() as conn:
        _mark_resolved(
            conn, pos["id"], status="settled",
            exit_reason=pos.get("exit_reason") or "settlement",
            outcome_correct=correct, settlement_usd=settlement, pnl_usd=pnl,
        )
        logger.info(
            f"[crypto15m] exiting->settled {pos['asset']} pnl=${pnl:+.2f} "
            f"(exit sold {sold}/{filled} before close)"
        )
        return db.fetch_crypto15m_by_id(conn, pos["id"])


async def _chase_exit(pos: dict, cfg: dict) -> Optional[dict]:
    """Re-price a resting stop-loss SELL that has gone stale so it actually fills.

    A stop-loss fires precisely when the held side is dropping, so a limit sell
    placed at the best bid is, within seconds, left ABOVE the now-lower bid and
    rests UNFILLED — the position then rides to settlement at the full loss (the
    #1 'stop-loss didn't work' complaint). While the market is still open and the
    resting exit has NOT partially filled, cancel it and re-place the full size
    at the current best bid, walking the order down with the market until it
    clears (a marketable sell AT the bid is a taker and matches immediately).

    Only a zero-fill order is chased (safe to fully re-place). A partially-filled
    exit is left to ride to settlement, where _settle_if_closed credits the
    partial and settles only the residual — so we can never double-sell. A
    race-guard re-reads the cancelled order's FINAL fill in case it filled
    between the last poll and the cancel."""
    if int(pos.get("exit_filled_contracts") or 0) > 0:
        return None
    filled = int(pos.get("filled_contracts") or 0)
    if filled <= 0:
        return None
    direction = pos["direction"]
    reason = pos.get("exit_reason") or "stop_loss"
    cur_limit = float(pos.get("exit_limit_cents") or 0)

    # Deci-cent comparison: whole-cent quantization here made a 95.0c resting
    # sell look "at the bid" while the TRUE bid was 94.7c — judged marketable
    # forever, never filled, rode to settlement (live-verified 2026-07-16).
    try:
        book = await kalshi_api.get_orderbook(pos["ticker"])
        bids = book.get(direction) or []
        best_bid = max((float(b[0]) for b in bids if b and b[0] is not None), default=0.0)
    except Exception:
        best_bid = 0.0
    if best_bid <= 0:
        return None  # no liquidity to sell into — settlement will flatten it
    if cur_limit and cur_limit <= best_bid + 1e-9:
        return None  # our sell is at/under the top bid → still marketable, hold

    # Re-price `slippage` cents through the bid as well, matching the initial stop.
    new_cents = round(max(0.1, min(99.9, best_bid - _stop_slippage(cfg))), 1)
    kid = pos.get("exit_kalshi_order_id")
    if not kid:
        # 'exiting' with no order id = a lost-response sell parked for
        # resolution (_poll_exit adopts or reverts it). Placing a fresh sell
        # here could double-sell against the unconfirmed one.
        return None
    if kid:
        try:
            await kalshi_api.cancel_order(kid, ticker=pos.get("ticker"), pin_env=pos.get("kalshi_env") or None)
        except Exception as e:
            logger.info("15m cancel of exit %s before re-pricing failed: %s", kid, e)
        # CONFIRM the old order is dead before placing a replacement. If its
        # state can't be read, or it's somehow still live (cancel timed out or
        # 5xx'd while the order kept resting), skip this tick and retry on the
        # next one — placing a second full-size sell alongside a live one can
        # OVERSELL and flip the account into an unintended opposite position.
        try:
            resp = await kalshi_api.get_order(kid, pin_env=pos.get("kalshi_env") or None)
            parsed = trader._parse_kalshi_order(
                (resp.get("order") if isinstance(resp, dict) else resp) or {}
            )
        except Exception:
            return None
        sold = _sold(parsed)
        if sold > 0:
            # The cancelled order filled in the race — record/resolve instead of
            # placing a second sell for the same contracts. SELL fill_cost is the
            # offsetting-leg cost; cash proceeds = face value (sold * $1) minus
            # that complement (see _poll_exit).
            proceeds = _sold_exact(parsed) - parsed["cost_cents"] / 100.0
            exit_fees = float(parsed.get("fees_usd") or 0.0)
            with db.get_db() as conn:
                if sold >= filled:
                    pnl = (
                        proceeds - float(pos.get("cost_usd") or 0.0)
                        - float(pos.get("fees_usd") or 0.0) - exit_fees
                    )
                    _mark_resolved(
                        conn, pos["id"], status="exited",
                        exit_filled_contracts=sold, proceeds_usd=proceeds,
                        exit_fees_usd=exit_fees,
                        pnl_usd=pnl, outcome_correct=1 if pnl > 0 else 0,
                    )
                else:
                    db.update_crypto15m_position(
                        conn, pos["id"],
                        exit_filled_contracts=sold, proceeds_usd=proceeds,
                        exit_fees_usd=exit_fees,
                    )
                return db.fetch_crypto15m_by_id(conn, pos["id"])
        # Re-place ONLY on a CONFIRMED dead order with zero fills. 'executed'
        # with a zero parsed fill would mean the fill fields changed shape —
        # re-placing against an executed exit oversells; let the next tick's
        # re-read sort it out instead.
        if parsed.get("status") not in ("canceled", "cancelled") or sold > 0:
            return None

    coid = f"krypt-c15x-{pos['asset']}-{uuid.uuid4().hex[:8]}"
    try:
        resp = await kalshi_api.place_limit_order(
            ticker=pos["ticker"], side=direction, action="sell",
            count=filled, price_cents=new_cents, client_order_id=coid,
            pin_env=pos.get("kalshi_env") or None,
        )
    except Exception as e:
        # Same lost-response hazard as _place_exit: the old order is confirmed
        # dead, but this POST may have landed. Adopt-or-confirm; never leave a
        # state where the next tick re-places blind.
        found, confirmed = await _lookup_lost_order(coid, pos["ticker"],
                                                    pin_env=pos.get("kalshi_env") or None)
        with db.get_db() as conn:
            if found:
                db.update_crypto15m_position(
                    conn, pos["id"], status="exiting", exit_reason=reason,
                    exit_client_order_id=coid,
                    exit_kalshi_order_id=found.get("order_id"),
                    exit_limit_cents=new_cents,
                )
                logger.warning(f"[live] {reason} re-price {pos['asset']}: response lost, recovered via coid")
            elif confirmed:
                db.update_crypto15m_position(
                    conn, pos["id"], error=f"{reason} re-price failed: {str(e)[:140]}"
                )
            else:
                db.update_crypto15m_position(
                    conn, pos["id"], status="exiting", exit_reason=reason,
                    exit_client_order_id=coid, exit_kalshi_order_id=None,
                    error=f"{reason} re-price UNCONFIRMED: {str(e)[:120]}",
                )
            return db.fetch_crypto15m_by_id(conn, pos["id"])
    order = (resp.get("order") if isinstance(resp, dict) else None) or resp or {}
    with db.get_db() as conn:
        db.update_crypto15m_position(
            conn, pos["id"], status="exiting", exit_reason=reason,
            exit_client_order_id=coid,
            exit_kalshi_order_id=order.get("order_id") if isinstance(order, dict) else None,
            exit_limit_cents=new_cents,
        )
        logger.info(
            f"[live] {reason.upper().replace('_', '-')} re-price {pos['asset']} "
            f"x{filled} @ {new_cents}c (was {cur_limit}c — chasing the bid down)"
        )
        return db.fetch_crypto15m_by_id(conn, pos["id"])


# ───────── paper (dry-run) simulation ───────────────────────────────────────
# A Multi-Run runner in "paper" mode places no real orders: it rests dry_run
# rows and simulates fills against the SAME live quotes the live path trades on,
# through the SAME entry gates and stop-loss/take-profit rules. So a strategy's
# paper record is an honest preview of what live would have done — which is what
# lets users race many strategies risk-free and promote only the winners.

# Kalshi charges resting orders nothing on the 15m series (fee_type "quadratic").
_PAPER_FEE_COEFF = {"maker": 0.0, "taker": 0.07}


def _sold(parsed: dict) -> int:
    """Whole contracts a SELL order sold, rounded up (trader.whole_sold)."""
    return int(parsed.get("sold", parsed.get("filled")) or 0)


def _sold_exact(parsed: dict) -> float:
    """What Kalshi says it sold, to the hundredth of a contract: the cash is
    worked out from this. Rounded, 3.5 contracts sold was booked as $4.00 of
    face value, 50c that never arrived."""
    return float(parsed.get("filled_exact", parsed.get("filled")) or 0)


def _paper_fee_usd(price_cents: int, contracts: int, style: str) -> float:
    """Estimate the Kalshi fee on a simulated fill, mirroring the backtest's
    fee model (coeff·P·(1−P) per contract). A resting (maker) fill is free."""
    p = max(0.0, min(1.0, price_cents / 100.0))
    coeff = _PAPER_FEE_COEFF.get(style, 0.07)
    return round(coeff * p * (1.0 - p) * max(0, contracts), 4)


def _paper_side_ask_cents(market: Optional[dict], side: str) -> Optional[float]:
    """Executable ask in cents to BUY the bought side (up→yes ask; down→no ask
    = 1−yes bid). None when the quote can't price it."""
    if not market:
        return None
    yb = crypto15m._price_dollars(market, "yes_bid")
    ya = crypto15m._price_dollars(market, "yes_ask")
    px = ya if side == "up" else ((1.0 - yb) if yb is not None else None)
    if px is None or px <= 0 or px >= 1.0:
        return None       # 1.00 is how a side nobody offers is written
    return max(0.1, min(99.9, round(px * 100, 1)))  # deci-cent resolution


def _paper_side_bid_cents(market: Optional[dict], side: str) -> Optional[float]:
    """Executable bid in cents to SELL the held side (up→yes bid; down→no bid
    = 1−yes ask). None when nobody bids for it. Real rows read it too
    (exit_marks, exec_side_prob), straight from the ticker or the page, so
    "nobody" is checked here and not left to the caller: a YES ask the ticker
    left out read as 0, and a held DOWN position's bid came out as 100 - 0 =
    99.9c, on which a real stop-loss could never fire."""
    if not market:
        return None
    if side == "up":
        px = _real_quote_dollars(market, "yes_bid")
    else:
        ya = _real_quote_dollars(market, "yes_ask")
        px = (1.0 - ya) if ya else 0.0
    if px <= 0:
        return None
    return max(0.1, min(99.9, round(px * 100, 1)))  # deci-cent resolution


# ── the price a paper order is booked on ────────────────────────────────────
# Paper DECIDES on Kalshi's order book (crypto15m._asset_snapshot), so it has
# to fill, stop and take profit on the order book too. It booked on the
# single-market page instead, which Kalshi serves from a cache (measured 5 to
# 9c behind the book, 2026-12-24): a taker "bought" at 81c while the book
# offered 91c, a bid at the best bid "filled" at once with no fee, and a stop
# fired one pass later on a bid that was no longer there. The page is still
# what says how a market settled (_settle_if_closed); it never prices a paper
# order again.
#
# A book is current for this long: the same limit kalshi_api.fetch_top_of_book
# puts on its own answer. The remembered books below are shared with real rows
# (real_quote), which read the order book when their ticker is quiet.
_PAPER_BOOK_MAX_AGE_MS = 2000.0
# After a read that failed, nobody asks for that market again before this. A
# pass and the fast exits of several positions would otherwise each wait out
# the same dead read, one after the other.
_PAPER_BOOK_RETRY_SEC = 1.0
_paper_books: dict[str, dict] = {}          # ticker -> the newest top of book
# Monotonic time of a failed read, under two kinds of key. `ticker`: any read
# of that book failed, and no PAPER row asks again before the retry time.
# `("real", ticker)`: a read made for a REAL position failed, and no real row
# asks again. Apart, because they are not the same request: a Live account's
# paper runner asks for 100 levels, and when that heavier read failed, a real
# position in the same market was kept from its own one-level read for a
# second and its stop went by the cached page (80c against a book at 90c).
_paper_book_failed: dict = {}
_paper_book_locks: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


def _book_market(yes_bid_cents, yes_ask_cents, quote_ms,
                 levels: Optional[dict] = None, floors: Optional[dict] = None) -> dict:
    """A top of book in the shape side_prob_from_market and the _paper_side_*
    helpers read. A side nobody quotes is written the way Kalshi's own pages
    and crypto15m._asset_snapshot write it: bid 0, ask 1.00. As None it was
    read as 0, so with no YES ask a held DOWN position's bid came out as
    100 - 0 = 99.9c: a script's paper sale of a position nobody would buy was
    booked at 99.9c, and its paper stop could not fire.

    `levels` / `floors` (see _levels_of_top): the contracts behind the prices,
    which is all a paper order may trade with. Without them no size is known."""
    def cents_of(value) -> Optional[float]:
        try:
            c = float(value)
        except (TypeError, ValueError):
            return None
        return c if 0.0 < c < 100.0 else None
    bid, ask = cents_of(yes_bid_cents), cents_of(yes_ask_cents)
    return {"yes_bid_dollars": 0.0 if bid is None else bid / 100.0,
            "yes_ask_dollars": 1.0 if ask is None else ask / 100.0,
            "last_price_dollars": None, "quote_ms": int(quote_ms),
            "levels": levels if levels is not None else {"yes": None, "no": None},
            "level_floors": floors or {}}


def _book_is_empty(market: dict) -> bool:
    return not market["yes_bid_dollars"] and market["yes_ask_dollars"] >= 1.0


def _quoted_market(market: dict, source: Optional[str] = None) -> dict:
    """A quote from the live ticker or the market page with a side nobody
    quotes written as _book_market writes it (bid 0, ask 1.00), and where it
    came from ('feed' | 'book' | 'page'). First made for paper rows: with the
    ask None or 0 a held DOWN paper position's bid came out as 99.9c on the
    ticker's path. Real rows go through it too now (real_quote): they had the
    same 99.9c, and their stop could not fire."""
    out = dict(market)
    out["yes_bid_dollars"] = _real_quote_dollars(market, "yes_bid")
    out["yes_ask_dollars"] = _real_quote_dollars(market, "yes_ask") or 1.0
    if source:
        out["source"] = source
    return out


def _keep_paper_book(ticker: str, market: dict) -> None:
    if len(_paper_books) > 64:       # markets last 15 minutes; drop the old ones
        now_ms = latency.engine_now_ms()
        for t in [t for t, m in _paper_books.items()
                  if abs(now_ms - m["quote_ms"]) > _PAPER_BOOK_MAX_AGE_MS]:
            _paper_books.pop(t, None)
            _paper_book_failed.pop(t, None)
            _paper_book_failed.pop(("real", t), None)
            _snapshot_missed_books.pop(t, None)
    _paper_books[ticker] = market


def note_snapshot_books(assets, fetched_ms=None) -> None:
    """Keep the order book tops a snapshot has just read. The pass that decided
    on them then books on the same read, and Kalshi is not asked twice.

    `fetched_ms`: the engine time the snapshot was built (its `fetchedMs`). A
    snapshot is shared for 3 s (crypto15m.snapshot) by the 15m pass, the script
    loop and the open page, so "this snapshot could not read the book" has to
    be dated by the snapshot, not by each time it is handed in: dated "now", a
    2.5 s old snapshot kept a real position off a book that answered again
    (90c), and its stop was judged on the cached page (80c) and sold.

    It only warms a memory, so nothing in one coin's numbers may raise out of
    it: the real positions of every coin are managed right after."""
    age = 0.0
    if fetched_ms:
        try:
            age = max(0.0, (latency.engine_now_ms() - float(fetched_ms)) / 1000.0)
        except (TypeError, ValueError):
            age = 0.0
    for a in assets or []:
        try:
            _note_snapshot_book(a, time.monotonic() - age)
        except Exception as e:
            logger.debug(f"[crypto15m] snapshot book of {a.get('asset')} not kept: {e}")


def _note_snapshot_book(a: dict, built_at: float) -> None:
    ticker, ms = a.get("ticker"), a.get("quoteMs")
    if ticker and on_list_price(a):
        # The snapshot has just waited out its deadline for this book and
        # got nothing. A real position in that market must not wait the
        # same second again a moment later, with every other position's
        # stop behind it: it goes to its last resort, the page. Paper rows
        # are not told: they come last and still get their one read.
        if len(_snapshot_missed_books) > 64:     # markets last 15 minutes
            cutoff = time.monotonic() - _PAPER_BOOK_RETRY_SEC
            for t in [t for t, at in _snapshot_missed_books.items() if at < cutoff]:
                _snapshot_missed_books.pop(t, None)
        _snapshot_missed_books[ticker] = max(built_at, _snapshot_missed_books.get(ticker, built_at))
        return
    # 'feed' is read from the socket directly; 'list' is not a current price.
    if not (a.get("hasMarket") and ticker and ms and a.get("quoteSource") == "book"):
        return
    held = _paper_books.get(ticker)
    if held is not None and held["quote_ms"] >= ms:
        return
    yb, ya = a.get("yesBid"), a.get("yesAsk")
    _keep_paper_book(ticker, _book_market(
        round(float(yb) * 100, 2) if yb else None,
        round(float(ya) * 100, 2) if ya else None, ms, *_asset_levels(a)))


async def paper_quote(ticker: str, *, after_ms: Optional[float] = None) -> Optional[dict]:
    """The price a PAPER (dry_run) position is booked on right now, as a
    market-shaped dict, or None when there is no current price. On None the
    caller books nothing in this pass (no fill, no stop, no take-profit, no
    script sale) and tries again in the next one. Never the market page.

    A Live account's paper runner keeps the live ticker it always used; a Paper
    account has no feed and gets the top of the order book: the one this pass's
    snapshot read if it is still current, otherwise one read of its own.
    `after_ms`: only a book read after this engine time counts. An order cannot
    fill on a book that was read before the order existed.

    The answer carries `levels`: how many contracts stand at each price, which
    is all a paper order may trade with (_paper_take). The ticker has prices
    and no sizes, so beside it the socket's own order book is read (local, no
    request), and when that is missing, one order book read as in Paper. Only
    when that fails too does the ticker's price come back alone, with sizes
    unknown: the caller then books nothing and the row says why."""
    market = _ws_quote_market(ticker)
    if market is not None:
        quote = _quoted_market(market, "feed")
        book = kalshi_ws.orderbook(ticker)
        if book is not None and (book["yes"] or book["no"]):
            quote["levels"] = {"yes": _whole_ladder(book["yes"]), "no": _whole_ladder(book["no"])}
            quote["level_floors"] = {"yes": 0.0, "no": 0.0}
            return quote
        held = await _book_top_market(ticker, after_ms=after_ms)
        if held is not None and not _book_is_empty(held):
            return held
        quote["levels"], quote["level_floors"] = {"yes": None, "no": None}, {}
        return quote
    held = await _book_top_market(ticker, after_ms=after_ms)
    if held is None or _book_is_empty(held):
        return None       # an empty book is not a price
    return held


# How long a real position may wait for order books in ONE 15m pass.
#
# A held real row whose ticker is quiet reads the order book (real_quote), and
# a read that never answers costs _LIVE_TOP_DEADLINE_SEC. Done row by row that
# was one second PER held market, one after the other, with every later stop
# and the pass's new orders behind it: seven real positions, stops due, a book
# request that hung and a page that took 300 ms put the last stop out 6.3 s
# after the pass began (3.2 s before real rows read a book at all), 7.5 s with
# the 15m switch off, and a new real buy left 4.0 s after the snapshot it was
# decided on. A 5xx, a 429 or a refused connection answer at once; only a
# hanging request costs this. So a pass now waits like this:
#   * a book the snapshot of this pass could not read is not asked again by
#     any real row for the WHOLE pass (it used to be forgotten after 1 s, in
#     the middle of the pass);
#   * the books of all held real markets that need one are read TOGETHER
#     before the first row is managed (_read_books_together): one wait of at
#     most a second, however many markets;
#   * a book that failed there is not asked again in this pass, and after one
#     more failed read later in the pass (a book that answered at the start
#     and is over 2 s old by the time its row comes up) no real row waits for
#     any book again until the next pass.
# So a real row waits about two seconds in one pass at the very worst, and its
# last resort is then what it always was: the ticker's one side, else the page.
#
# Markets whose book could not be read for a real row in the pass that is
# running now (None between passes).
_pass_missed_books: Optional[set] = None
_pass_opened = False        # the rows are being managed: the opening read is over
_pass_reads_off = False     # a book failed after that: no real row waits again
# True in the 15m pass's own task and the reads it starts, and nowhere else.
# The fast exits and a script's own sale run in other tasks while a pass is
# under way: they keep to their own rules, and a read of theirs that failed
# must not switch the pass's reads off (or the other way round).
_in_pass: contextvars.ContextVar[bool] = contextvars.ContextVar("crypto15m_in_pass", default=False)
# True inside fast_exit: see real_quote.
_no_book_wait: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "crypto15m_no_book_wait", default=False)
# ticker -> monotonic time at which a snapshot showed the list price for it,
# which says its own read of that book had just failed (note_snapshot_books).
_snapshot_missed_books: dict[str, float] = {}


def _held_book(ticker: str, after_ms: Optional[float] = None) -> Optional[dict]:
    """The remembered top of book while it is current, else None. No request."""
    held = _paper_books.get(ticker)
    if held is not None and (
            abs(latency.engine_now_ms() - held["quote_ms"]) > _PAPER_BOOK_MAX_AGE_MS
            or (after_ms is not None and held["quote_ms"] <= after_ms)):
        return None
    return held


async def _book_top_market(ticker: str, *, after_ms: Optional[float] = None,
                           real: bool = False) -> Optional[dict]:
    """The top of the order book as _book_market writes it, or None when no
    current book could be read. A book that WAS read and holds nobody is
    returned (see _book_is_empty): that is an answer, not a failed read.

    The one this pass's snapshot read is used while it is current, so usually
    Kalshi is not asked again. `after_ms`: only a read after this engine time
    counts. `real`: for a real position, which never waits longer than the
    Live pass's own deadline, whatever mode the account is in."""
    global _pass_reads_off
    lock = _paper_book_locks.get(ticker)
    if lock is None:
        lock = _paper_book_locks[ticker] = asyncio.Lock()
    async with lock:      # one read per market, however many positions wait
        held = _held_book(ticker, after_ms)
        if held is None:
            now = time.monotonic()
            failed = _paper_book_failed.get(("real", ticker) if real else ticker)
            if failed is not None and now - failed < _PAPER_BOOK_RETRY_SEC:
                return None
            in_pass = real and _in_pass.get() and _pass_missed_books is not None
            if in_pass and (_pass_reads_off or ticker in _pass_missed_books):
                return None
            missed = _snapshot_missed_books.get(ticker) if real else None
            if missed is not None and now - missed < _PAPER_BOOK_RETRY_SEC:
                return None
            try:
                if real:
                    top = await kalshi_api.fetch_top_of_book(
                        ticker, deadline_sec=crypto15m._LIVE_TOP_DEADLINE_SEC)
                elif kalshi_auth.is_paper():
                    # With the levels a paper order could trade with, in the
                    # same one request: in a Paper account the reader asks
                    # for crypto15m.PAPER_BOOK_DEPTH of them by itself.
                    top = await kalshi_api.fetch_top_of_book(ticker)
                else:
                    # A Live account's paper runner with the feed down: real
                    # positions are checked in the same pass, so no paper row
                    # holds it up longer than the snapshot's own read does.
                    top = await kalshi_api.fetch_top_of_book(
                        ticker, deadline_sec=crypto15m._LIVE_TOP_DEADLINE_SEC,
                        depth=crypto15m.PAPER_BOOK_DEPTH)
            except Exception as e:
                logger.debug(f"[crypto15m] top of book {ticker} failed: {e}")
                top = None
            if top is None:
                _paper_book_failed[ticker] = time.monotonic()
                if real:
                    _paper_book_failed[("real", ticker)] = _paper_book_failed[ticker]
                if in_pass and _pass_missed_books is not None:
                    _pass_missed_books.add(ticker)
                    _pass_reads_off = _pass_reads_off or _pass_opened
                return None
            _paper_book_failed.pop(ticker, None)
            _paper_book_failed.pop(("real", ticker), None)
            held = _book_market(top.get("yes_bid_cents"), top.get("yes_ask_cents"),
                                top.get("read_ms") or latency.engine_now_ms(),
                                *_levels_of_top(top))
            _keep_paper_book(ticker, held)
            if after_ms is not None and held["quote_ms"] <= after_ms:
                return None
    return held


# ── the price a REAL position is managed on ─────────────────────────────────
# A real position's stop and take-profit were judged on the live ticker and,
# when it was quiet, on the single-market page, which Kalshi serves from a
# cache (about 25 s behind the order book when measured, 2026-12-24). A stop
# then fired on a price the market had left, or did not fire on one it had
# reached. The order now: the ticker, then the order book (the read this pass
# already made if it is at most 2 s old, else one read with the Live pass's 1 s
# deadline), and the page only when neither can be had. The page is still the
# one that says how a market settled.

async def real_quote(ticker: str) -> Optional[dict]:
    """The freshest quote for a real position as a market-shaped dict with
    `source` ('feed' | 'book'), or None when neither could be read (the caller's
    last resort is the market page, see exit_quote). A side nobody quotes is
    bid 0 / ask 1.00; with both like that nobody quotes at all, and exit_marks
    then judges nothing: an empty book is an answer, so the page (older, and
    maybe still showing the quotes that just left) is NOT asked instead.

    The ticker counts when it says both sides: Kalshi is not known to send
    "nobody" on it in one fixed way (0 / 1.00 by what REST does; a field left
    out is possible), and a side left out is not known to be empty. The order
    book says which. The ticker's one real side is used alone:
      * when the book cannot be read: it is still fresher than the page;
      * when the book reads EMPTY: the ticker spoke in the last 15 s and showed
        somebody, and before real rows read the book at all a stop was sold on
        that bid. Reading "nobody at all" over it left a position with a 30c
        bid on the ticker with no stop, for as long as the book read empty;
      * in a fast exit (_no_book_wait) with no current book in memory: a fast
        exit is there to act within the second, and with a book request that
        hung it sold 1004 ms after the price that called for it (2 ms before).
        One side is enough to act on: a stop due on the bid is due whatever
        the ask is, and with no bid it is judged on the ask, which is at most
        what a bid could be (exit_marks)."""
    feed = _ws_quote_market(ticker)
    if (feed is not None and feed.get("yes_bid_dollars") is not None
            and feed.get("yes_ask_dollars") is not None):
        return _quoted_market(feed, "feed")
    one_side = _quoted_market(feed, "feed") if feed is not None else None
    if one_side is not None and _book_is_empty(one_side):
        one_side = None
    if one_side is not None and _no_book_wait.get():
        book = _held_book(ticker)
    else:
        book = await _book_top_market(ticker, real=True)
    if book is not None and not (one_side is not None and _book_is_empty(book)):
        return {**book, "source": "book"}
    return one_side


async def exit_quote(ticker: str) -> Optional[dict]:
    """real_quote, and when neither the ticker nor the order book can be read,
    the market page as the last resort. None = no price at all: sell nothing."""
    market = await real_quote(ticker)
    if market is not None:
        return market
    try:
        page = await kalshi_api.fetch_market(ticker)
    except Exception:
        return None
    return _quoted_market(page, "page") if page else None


# ── how many contracts a paper order may trade ──────────────────────────────
# A paper order filled IN FULL at one price, whatever the order book showed: 20
# contracts "bought" at the best ask where 2 were offered, and a stop "sold"
# all 20 to a bid for 3. One contract (the default size) was booked right;
# anything larger was booked better than a real order could do, and better
# than the backtest, which already takes only what was on offer. Now a paper
# row trades only with contracts the order book shows, the way the paper
# account's own orders do (paper_exchange):
#   * an order that crosses takes the levels inside its limit, best first, each
#     at its own price with the taker fee, and the rest waits at the limit.
#     Never contracts another paper row took while they stayed on screen
#     (_paper_take): two orders arriving on one book share what it shows;
#   * what waits fills only from contracts that cross its limit on a later
#     book and were not there before (seen_cross_qty / exit_seen_qty on the
#     row), and that no other paper order took (paper_exchange's memory): a
#     paper fill takes nothing out of the real book, so the same offer is
#     still on screen at the next read. It pays its own limit and no fee: it
#     was resting when the seller came, as the backtest books it (replay);
#   * a sale takes the bids down to its limit, and the unsold rest waits there
#     until the close, as the unsold rest of a real sale does (_chase_exit
#     only moves a sale that has sold nothing);
#   * one exception, and it is an assumption: when the price goes THROUGH a
#     waiting order, the whole rest of it fills at its own price (_through).
# Whole contracts only, each level rounded down: it is all the bot orders in,
# and what the paper account and the price tape do. A level showing under one
# contract trades nothing.
# No size, no fill. Where a price is known but not how many contracts stand
# behind it (a Live account's paper runner on the ticker alone, with no order
# book to be had), nothing is booked and the row says so (fill_note). Filling
# it whole is the assumption this replaces; filling one contract would still
# be a guess. The backtest calls a profit that rests on such fills unproven
# (verdict depends-on-fills), and Paper has no verdict to carry that warning.

_NOTE_NO_SIZE = ("waiting: Kalshi's order book could not be read with its sizes, "
                 "so nothing is booked yet")


def _whole_ladder(raw) -> list:
    """One ladder's bids, best first, as (cents, whole contracts). Levels
    showing less than one contract are left out, and so is a level whose size
    is not a number: int() of an infinite size raises OverflowError, which was
    not caught here, and since a snapshot's sizes are read before the real
    positions are managed (note_snapshot_books) one such size in ANY coin
    ended the pass before a single real stop was looked at."""
    out = []
    for lvl in raw or []:
        try:
            px, n = round(float(lvl[0]), 1), int(float(lvl[1]))
        except (TypeError, ValueError, IndexError, OverflowError, KeyError):
            continue
        if 0.0 < px < 100.0 and n >= 1:
            out.append((px, n))
    out.sort(reverse=True)
    return out


def _levels_of_top(top: dict) -> tuple[dict, dict]:
    """(levels, floors) of an order book answer (kalshi_api.fetch_top_of_book):
    for each of Kalshi's two bid ladders ('yes', 'no') its whole-contract
    levels, or None when that side has a price but no size; and the price down
    to which the list is complete (0 = all of the ladder). An answer with no
    `levels` knows the best price of each side only.

    Never raises: sizes are read for paper fills only, but the same answer
    prices a held REAL position (real_quote), and its stop must not be lost to
    a size or a level in a form this cannot read. Then no size is known."""
    try:
        return _read_levels(top)
    except (TypeError, ValueError, IndexError, OverflowError, KeyError, AttributeError):
        return {"yes": None, "no": None}, {}


def _read_levels(top: dict) -> tuple[dict, dict]:
    given = top.get("levels") if isinstance(top.get("levels"), dict) else {}
    cut = top.get("cut") if isinstance(top.get("cut"), dict) else {}
    ask = top.get("yes_ask_cents")
    levels: dict = {}
    floors: dict = {}
    for ladder, best, size in (
            ("yes", top.get("yes_bid_cents"), top.get("yes_bid_size")),
            ("no", None if ask is None else round(100.0 - float(ask), 1), top.get("yes_ask_size"))):
        raw = given.get(ladder)
        if isinstance(raw, list):
            levels[ladder] = _whole_ladder(raw)
            floors[ladder] = (min((float(lv[0]) for lv in raw), default=0.0)
                              if cut.get(ladder) else 0.0)
        elif best is None:
            levels[ladder], floors[ladder] = [], 0.0      # nobody there: an answer
        elif size is None:
            levels[ladder], floors[ladder] = None, 100.0  # a price, and no size
        else:
            levels[ladder], floors[ladder] = _whole_ladder([[best, size]]), float(best)
    return levels, floors


def _asset_levels(a: dict) -> tuple[dict, dict]:
    """_levels_of_top for the order book a snapshot's asset was priced on: the
    answer the snapshot kept (crypto15m.book_read), else the best price and
    size the asset itself carries."""
    top = crypto15m.book_read(a.get("ticker"), a.get("quoteMs"))
    if top is None:
        yb, ya = a.get("yesBid"), a.get("yesAsk")
        top = {"yes_bid_cents": round(float(yb) * 100, 2) if yb else None,
               "yes_ask_cents": round(float(ya) * 100, 2) if ya and float(ya) < 1.0 else None,
               "yes_bid_size": a.get("yesBidSize"), "yes_ask_size": a.get("yesAskSize")}
    return _levels_of_top(top)


def _decision_levels(a: dict) -> dict:
    """The contracts on offer when an entry was decided on asset `a`, in the
    shape _paper_take reads. A Paper account decided on an order book read; a
    Live account's paper runner on the ticker, and the socket's own order book
    (a local read) says how much stands there. Without it the size is unknown."""
    if a.get("quoteSource") == "feed":
        book = kalshi_ws.orderbook(a.get("ticker") or "")
        if book is None or not (book["yes"] or book["no"]):
            return {"levels": {"yes": None, "no": None}, "level_floors": {}}
        return {"levels": {"yes": _whole_ladder(book["yes"]), "no": _whole_ladder(book["no"])},
                "level_floors": {"yes": 0.0, "no": 0.0}}
    levels, floors = _asset_levels(a)
    return {"levels": levels, "level_floors": floors}


def _paper_take(ticker: str, market: dict, direction: str, action: str, limit_c: float,
                want: int, *, resting: bool, seen: int = 0) -> Optional[tuple[int, list, bool]]:
    """What a paper order for `want` contracts gets from the order book in
    `market`: (contracts on screen that cross `limit_c`, [(cents, contracts),
    ...] taken best first, whether that count is the whole of what crosses).
    None when the book has no sizes for that side: nothing may be booked.

    `resting`: the order was already there when this book was read. It gets
    only what crosses beyond the `seen` contracts it has met before.

    Nobody gets contracts another paper row already took while they stayed on
    screen (paper_exchange's memory), whether the order waits or has just
    arrived. Only waiting orders used to look: two scripts deciding on one book
    with 7 contracts on offer bought 7 each, a third order a pass later bought
    them again, and three rows sold 18 contracts to 6 buyers. 15m runners
    cannot meet in one market (a coin held by one is closed to the rest), but
    scripts can, with each other and with a runner. The paper ACCOUNT's own
    orders (paper_exchange) still take the book as it stands on arrival; they
    write the same memory, so a 15m row never takes what one of them did."""
    ladder = paper_exchange._ladder_of(direction, action)
    levels = (market.get("levels") or {}).get(ladder)
    if levels is None:
        return None
    buy = action == "buy"
    crossing = []          # (traded cents, the ladder's own cents, contracts)
    for px, n in levels:
        traded = round(100.0 - px, 1) if buy else px
        if (traded > limit_c + 1e-9) if buy else (traded < limit_c - 1e-9):
            break
        crossing.append((traded, px, n))
    cross = sum(n for _, _, n in crossing)
    floor = float((market.get("level_floors") or {}).get(ladder) or 0.0)
    # The list may stop short of the limit (Kalshi answers 100 levels at most;
    # a real position's read has one). Then more may cross than was counted.
    whole = floor <= ((100.0 - limit_c) if buy else limit_c) + 1e-9
    paper_exchange.reconcile_taken(ticker, ladder, levels, floor)
    if resting:
        want = min(want, max(0, cross - seen))
    parts = []
    for traded, px, n in crossing:
        if want <= 0:
            break
        free = n - paper_exchange.taken_from(ticker, ladder, px)
        k = min(free, want)
        if k > 0:
            parts.append((traded, k))
            paper_exchange.note_taken(ticker, ladder, px, k, n)
            want -= k
    return cross, parts, whole


def _seen_after(seen: int, cross: int, whole: bool) -> int:
    """What a resting paper order has now seen crossing its limit. A read that
    stopped short of the limit cannot show that contracts left: taking its
    smaller count as "they left" made the next whole read look like a refill,
    and the same offer filled the order again."""
    return cross if whole else max(seen, cross)


# ── when the price goes THROUGH a waiting paper order ───────────────────────
# A waiting order got only the contracts newly on screen inside its limit, by
# one count (seen_cross_qty). When the market fell through a resting bid that
# count hardly moved: what stands under the bid is small and REPLACES what
# stood there, so it read as "not new". A bid for 100 at 90c with the price
# falling to 80c bought 12 and lost $0.87, where the same order before sizes
# were read bought 100 and lost $11.12; the rest of a 93c order saw an ask of
# 82c and bought nothing. Those are the fills a real resting order always
# gets, and they are the losing ones: Paper made large resting orders look far
# safer in a fall than they are.
# A real bid cannot still be there while somebody offers for less: Kalshi
# would have matched it first. So when the other side's best price is
# strictly better than the order's limit AND than anything the order has met
# before, the order was in those sellers' way and the whole rest is filled at
# its own limit (resting side, no fee), as far as contracts are proven for it
# (below). "Than anything it has met": a paper
# fill takes nothing out of the real book, so the asks an order bought on
# arrival stay on screen under its limit, and they are not sellers coming
# through it. At exactly the limit, and for offers no better than ones
# already met, the count rule above stands. The same for the rest of a sale
# when buyers bid over it.
# How MUCH it gets was an assumption until 2026-12-25: the whole rest, however
# large. Right for an order small against the flow; for one that would itself
# have stopped the fall it booked contracts nobody sold. Now it is counted:
#   * the contracts standing inside its limit that no paper row has taken
#     (each level once, paper_exchange's memory), and
#   * the contracts Kalshi's own trade list shows SOLD under its limit since
#     the order last looked (_traded_through): a taker who sold our side for
#     less than this bid would have been matched with it first. Only the
#     taker's side counts. A trade where somebody BOUGHT our side under our
#     limit lifted an offer standing there, and standing offers are the first
#     count: both would book the same contracts twice.
# The trade list is read while the other side's best price is strictly inside
# the limit, one unsigned request per market and pass. Not read (a failure, or
# a fast exit, which never waits): nothing is booked for that order on that
# look and the next pass asks again. A dip under the limit and back between
# two looks is still missed: nothing triggers the read.
# (the order's client id, "buy" | "sell") -> the best price on the other side
# this order has met inside its limit, in the held side's cents. By the order's
# own id, not the row's number: a Reset empties the table and the numbers
# start again. In memory only: after a restart an order that had met something
# (seen > 0) starts from what it sees then and is not filled whole on that look.
_paper_met: dict[tuple[str, str], float] = {}


def _met_key(pos: dict, action: str) -> tuple[str, str]:
    return (str(pos.get("client_order_id") or pos.get("id")), action)


def _through(pos: dict, action: str, best_c: float, limit_c: float, seen: int) -> tuple[bool, float]:
    """(did the price go through this waiting order, the best price it has now
    met). `best_c`: the other side's best price now, already inside the limit.
    Nothing is remembered here: the caller keeps the second value (_met) once
    the book it came from has been booked."""
    met = _paper_met.get(_met_key(pos, action))
    better = (lambda a, b: a < b - 1e-9) if action == "buy" else (lambda a, b: a > b + 1e-9)
    if met is None:
        # Nothing met since the last book that did not cross (seen 0): judged
        # against the limit. Something met that this process does not remember
        # (a restart): not judged on this look.
        return (seen <= 0 and better(best_c, limit_c)), best_c
    return better(best_c, met), (best_c if better(best_c, met) else met)


def _met(pos: dict, action: str, price_c: Optional[float]) -> None:
    """Remember (or with None forget) the best price an order has met."""
    if price_c is None:
        _paper_met.pop(_met_key(pos, action), None)
        return
    if len(_paper_met) > 512:          # rows last 15 minutes; forgetting is safe
        for k in list(_paper_met)[:256]:
            _paper_met.pop(k, None)
    _paper_met[_met_key(pos, action)] = float(price_c)


# (order key, "buy" | "sell") -> (ms, ids of the trades at that ms): the newest
# trade this order has counted. In memory only: an order this process did not
# see placed starts from its first look, so a restart counts nothing twice.
_paper_trade_cursor: dict[tuple[str, str], tuple[int, frozenset]] = {}
# ticker -> (monotonic time, since_sec, rows): one request serves every paper
# order waiting in that market in the same pass.
_paper_trade_reads: dict[str, tuple[float, int, list]] = {}
_paper_trades_failed_at = 0.0
_TRADES_FRESH_SEC = 2.0
# Paper rows are managed one after another, and a later row's stop waits behind
# this read: one second for the whole call, and after a failure nobody asks
# again for three.
_TRADES_DEADLINE_SEC = 1.0
_TRADES_PARK_SEC = 3.0
_STARTED_MS = latency.engine_now_ms()
_NEED_TRADES = object()      # "this look needs the trade list first"
_UNREAD = object()


def _keep_trade_cursor(key: tuple[str, str], cur: tuple[int, frozenset]) -> None:
    if len(_paper_trade_cursor) > 512:       # rows last 15 minutes
        for k in list(_paper_trade_cursor)[:256]:
            _paper_trade_cursor.pop(k, None)
    _paper_trade_cursor[key] = cur


def _trade_ms(trade: dict) -> int:
    # Parsed, never sliced: Kalshi writes 2 to 6 decimals.
    at = datetime.fromisoformat(str(trade["created_time"]).replace("Z", "+00:00"))
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return round(at.timestamp() * 1000.0)


def _count_through(rows: list, cur: tuple[int, frozenset], direction: str,
                   action: str, limit_c: float) -> tuple[float, tuple[int, frozenset]]:
    """(contracts in `rows` that traded strictly through a waiting order since
    `cur`, the cursor after them). For a bid: takers who SOLD the held side
    under its limit. For a resting sale: takers who BOUGHT it over its limit.
    A trade that cannot be read counts as nothing."""
    last_ms, last_ids = cur
    top_ms, top_ids = last_ms, set(last_ids)
    n = 0.0
    for t in rows:
        try:
            ms = _trade_ms(t)
            yes_c = float(t["yes_price_dollars"]) * 100.0
            k = float(t.get("count_fp") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        tid = t.get("trade_id")
        if ms < last_ms or (ms == last_ms and tid in last_ids):
            continue
        if ms > top_ms:
            top_ms, top_ids = ms, {tid}
        elif ms == top_ms:
            top_ids.add(tid)
        # A block trade is negotiated off the book: it fills no resting order.
        if t.get("is_block_trade") or not 0.0 < yes_c < 100.0:
            continue
        taker = t.get("taker_side") or t.get("taker_outcome_side")
        if taker not in ("yes", "no"):
            continue
        px = yes_c if direction == "yes" else 100.0 - yes_c
        if action == "buy":
            hit = taker != direction and px < limit_c - 1e-9
        else:
            hit = taker == direction and px > limit_c + 1e-9
        if hit:
            n += k
    return n, (top_ms, frozenset(top_ids))


async def _traded_through(pos: dict, action: str, limit_c: float):
    """(contracts, cursor) that Kalshi's public trades show going strictly
    through this waiting paper order since it last looked, or None when the
    list was not read. The caller keeps the cursor once it has booked them."""
    global _paper_trades_failed_at
    if _no_book_wait.get():
        return None                  # a fast exit waits for nothing
    key = _met_key(pos, action)
    cur = _paper_trade_cursor.get(key)
    if cur is None:
        sent = pos.get("sent_ms")
        if not (action == "buy" and sent and float(sent) >= _STARTED_MS):
            # An order this process did not see placed (a restart): what it
            # counted before is not known, so it starts from this look.
            return 0.0, (latency.engine_now_ms(), frozenset())
        cur = (int(sent), frozenset())
    ticker, since = pos["ticker"], cur[0] // 1000
    hit = _paper_trade_reads.get(ticker)
    now = time.monotonic()
    if hit and now - hit[0] <= _TRADES_FRESH_SEC and hit[1] <= since:
        rows = hit[2]
    else:
        if now - _paper_trades_failed_at < _TRADES_PARK_SEC:
            return None
        try:
            rows = await asyncio.wait_for(
                kalshi_api.fetch_trades_since(ticker, since), _TRADES_DEADLINE_SEC)
        except Exception as e:       # a timeout too: asked again on a later pass
            logger.debug(f"[paper] trades of {ticker} not read: {e!r}")
            rows = None
        if rows is None:
            _paper_trades_failed_at = time.monotonic()
            return None
        if len(_paper_trade_reads) > 64:
            _paper_trade_reads.clear()
        _paper_trade_reads[ticker] = (time.monotonic(), since, rows)
    return _count_through(rows, cur, pos["direction"], action, float(limit_c))


def _entry_fill_fields(row: dict, parts: list, style: str) -> dict:
    """The row after buying `parts` [(cents, contracts)] more, in the shape a
    real part-filled entry has (_poll_entry): filled_contracts, cost_usd,
    avg_entry_cents and fees_usd are those of the contracts held so far, and
    status stays 'submitted' while the rest of the order waits."""
    had = int(row.get("filled_contracts") or 0)
    filled = had + sum(k for _, k in parts)
    cost = float(row.get("cost_usd") or 0.0) + sum(k * px / 100.0 for px, k in parts)
    fees = float(row.get("fees_usd") or 0.0) + sum(_paper_fee_usd(px, k, style) for px, k in parts)
    target = int(row.get("target_contracts") or 0)
    limit = int(row.get("entry_limit_cents") or 0)
    done = filled >= target
    return {
        "status": "filled" if done else "submitted", "filled_contracts": filled,
        # One price: that price, exactly as it was always written.
        "avg_entry_cents": (parts[0][0] if had == 0 and len(parts) == 1
                            else round(cost / filled * 100.0, 4)),
        "cost_usd": cost, "fees_usd": round(fees, 4),
        "fill_note": None if done else (
            f"bought {filled} of {target}: all the order book showed up to "
            f"{limit}c. The rest waits at {limit}c"),
    }


def _parts_text(parts: list) -> str:
    return ", ".join(f"{k}@{px:g}c" for px, k in parts)


def paper_cross_at_once(pid: int, a: dict, side: str, limit_cents, contracts: int) -> bool:
    """Fill a paper order that crosses the ask it was decided on, now, with the
    taker fee: a real order at or over the ask trades the moment it arrives.
    Left to the next pass, a paper taker bought about 4 s later at whatever
    the ask was by then: cheaper than the real order when the price fell, and
    not at all when it rose past the limit.

    It takes only the contracts the decision's order book showed inside the
    limit, each level at its own price (see "how many contracts a paper order
    may trade" above). The rest waits at the limit as status 'submitted', and
    _paper_manage_position fills it from later books. True when it bought any.

    Only on a price this pass really read (the feed or the order book, at most
    as old as a paper book may be). An order under the ask rests, and fills
    later only on a book read after it was placed (paper_quote)."""
    if a.get("quoteSource") not in ("feed", "book") or contracts <= 0:
        return False
    ms = a.get("quoteMs")
    if not ms or abs(latency.engine_now_ms() - float(ms)) > _PAPER_BOOK_MAX_AGE_MS:
        return False
    ask = a.get("upAsk") if side == "up" else a.get("downAsk")
    try:
        ask = float(ask)
    except (TypeError, ValueError):
        return False
    if not 0.0 < ask < 1.0:
        return False
    ask_c = max(0.1, min(99.9, round(ask * 100, 1)))
    if ask_c > float(limit_cents or 0):
        return False
    book = _decision_levels(a)
    with db.get_db() as conn:
        row = db.fetch_crypto15m_by_id(conn, pid)
        if (not row or not row.get("dry_run") or row.get("status") != "submitted"
                or int(row.get("filled_contracts") or 0) > 0):
            return False      # never a real order, never a row already booked
        got = _paper_take(row["ticker"], book, row["direction"], "buy",
                          float(limit_cents), int(contracts), resting=False)
        if got is None:
            db.update_crypto15m_position(conn, pid, fill_note=_NOTE_NO_SIZE)
            logger.info(f"[paper] {a.get('asset')} x{contracts}: no order book sizes, "
                        "nothing filled at once")
            return False
        cross, parts, _whole = got
        fields = {"seen_cross_qty": cross}
        if parts:
            fields.update(_entry_fill_fields(row, parts, "taker"))
        db.update_crypto15m_position(conn, pid, **fields)
    _met(row, "buy", ask_c)       # these asks stay on screen: see _through
    if not parts:
        return False
    logger.info(f"[paper] fill at once {a.get('asset')} "
                f"x{sum(k for _, k in parts)} of {contracts} @ {_parts_text(parts)}")
    return True


def _paper_fill_resting(pos: dict, market: dict, cfg: dict, came=_UNREAD):
    """Fill what a waiting paper entry gets from `market`, an order book read
    after it was placed. The row when it bought something, else None.
    `came`: what _traded_through answered. Left out, and the look needs it
    (sellers stand under the limit): _NEED_TRADES, and nothing was changed."""
    pid, side = pos["id"], pos.get("side")
    limit = int(pos.get("entry_limit_cents") or 0)
    want = int(pos.get("target_contracts") or 0) - int(pos.get("filled_contracts") or 0)
    seen = int(pos.get("seen_cross_qty") or 0)
    # Has this order already met a book (at the decision, or on an earlier
    # pass)? Then it was resting when the contracts it gets now arrived.
    rested = pos.get("seen_cross_qty") is not None
    if want <= 0:
        return None
    ask_c = _paper_side_ask_cents(market, side)
    if ask_c is None or ask_c > limit:
        # A book was read and nothing in it crosses: whatever crossed before
        # has gone, and the next offer inside the limit is a new one. The
        # shared memory of contracts taken is told too, or an offer that left
        # and came back stayed "already bought" for every paper order.
        _paper_take(pos["ticker"], market, pos["direction"], "buy", float(limit), 0,
                    resting=True, seen=seen)
        _met(pos, "buy", None)
        if seen or not rested:
            with db.get_db() as conn:
                db.update_crypto15m_position(conn, pid, seen_cross_qty=0)
        return None
    style = (cfg.get("crypto15m_entry_style") or "maker").lower()
    # Was the order resting when this book's sellers came? A taker meeting its
    # first book is arriving: it pays the asks it finds, and nothing went
    # "through" an order that was not there yet.
    waited = style != "taker" or rested
    through, met = _through(pos, "buy", ask_c, float(limit), seen) if waited else (False, ask_c)
    under = waited and ask_c < float(limit) - 1e-9
    if under and came is _UNREAD:
        return _NEED_TRADES
    if under and came is None:
        return None          # the trade list was not read: asked again next pass
    got = _paper_take(pos["ticker"], market, pos["direction"], "buy", float(limit), want,
                      resting=not through, seen=seen)
    if got is None:
        if pos.get("fill_note") != _NOTE_NO_SIZE:
            with db.get_db() as conn:
                db.update_crypto15m_position(conn, pid, fill_note=_NOTE_NO_SIZE)
        return None
    _met(pos, "buy", met)
    cross, parts, whole = got
    fields: dict = {}
    if pos.get("fill_note") == _NOTE_NO_SIZE:
        fields["fill_note"] = None         # the sizes are known now
    if _seen_after(seen, cross, whole) != seen:
        fields["seen_cross_qty"] = _seen_after(seen, cross, whole)
    if under:
        # Sellers stand under this bid. It gets the contracts standing there
        # (above; all of them when they are under everything it has met, see
        # _through) and the contracts that were SOLD under it since its last
        # look, as Kalshi's trade list has them. No more: the whole rest used
        # to be booked here, sold by nobody.
        more = min(int(came[0]), want - sum(k for _, k in parts))
        if more > 0:
            parts = list(parts) + [(limit, more)]
        _keep_trade_cursor(_met_key(pos, "buy"), came[1])
    if parts:
        if waited:
            # A resting MAKER buy fills at OUR posted limit — a crossing
            # seller hits our bid at our price — not at the current ask.
            # Booking at the ask (≤ limit) understated entry cost and biased
            # paper P&L optimistic vs live, so a paper-validated edge could
            # be net-negative live. A TAKER crosses and pays each ask, but
            # only on arrival: what is left of it rests at its limit like any
            # bid. Priced at the ask, the rest of a 93c order "bought" at 72c
            # when the price fell through it, where the real one had been
            # filled at 93c on the way down, and its stop was then judged
            # from an entry 21c better than a real one.
            parts = [(limit, sum(k for _, k in parts))]
            style = "maker"
        fields.update(_entry_fill_fields(pos, parts, style))
    if not fields:
        return None
    with db.get_db() as conn:
        db.update_crypto15m_position(conn, pid, **fields)
        if not parts:
            return None
        logger.info(f"[paper] fill {pos['asset']} x{sum(k for _, k in parts)} "
                    f"@ {_parts_text(parts)} ({fields['filled_contracts']} of "
                    f"{pos.get('target_contracts')})")
        return db.fetch_crypto15m_by_id(conn, pid)


def _paper_book_sale(pos: dict, parts: list, reason: str, limit_c: float,
                     seen: int, style: str) -> dict:
    """Book `parts` [(cents, contracts)] sold from a paper position. All of it
    sold: resolved, in the shape a paper sale always had. Part of it: the row
    a real part-filled exit has (status 'exiting' with exit_filled_contracts,
    proceeds_usd and exit_fees_usd so far), and the rest waits at `limit_c`
    until it sells or the market closes (_settle_if_closed books the rest)."""
    pid = pos["id"]
    filled = int(pos.get("filled_contracts") or 0)
    sold = int(pos.get("exit_filled_contracts") or 0) + sum(k for _, k in parts)
    proceeds = float(pos.get("proceeds_usd") or 0.0) + sum(k * px / 100.0 for px, k in parts)
    exit_fees = round(float(pos.get("exit_fees_usd") or 0.0)
                      + sum(_paper_fee_usd(px, k, style) for px, k in parts), 4)
    with db.get_db() as conn:
        if sold >= filled:
            pnl = (proceeds - float(pos.get("cost_usd") or 0.0)
                   - float(pos.get("fees_usd") or 0.0) - exit_fees)
            fields = {}
            if pos.get("status") == "exiting" or pos.get("fill_note") == _NOTE_NO_SIZE:
                fields["fill_note"] = None      # it said "part sold" or "waiting"
            _mark_resolved(
                conn, pid, status="settled", exit_reason=reason,
                settlement_usd=proceeds, proceeds_usd=proceeds,
                exit_filled_contracts=filled, exit_fees_usd=exit_fees, pnl_usd=pnl,
                outcome_correct=1 if pnl > 0.01 else 0, **fields,
            )
            logger.info(f"[paper] {reason} {pos['asset']} pnl=${pnl:+.2f}")
        else:
            db.update_crypto15m_position(
                conn, pid, status="exiting", exit_reason=reason,
                exit_limit_cents=limit_c, exit_filled_contracts=sold,
                proceeds_usd=proceeds, exit_fees_usd=exit_fees, exit_seen_qty=seen,
                fill_note=(f"sold {sold} of {filled}: all that buyers took at "
                           f"{limit_c:g}c or better. The rest waits at {limit_c:g}c "
                           f"until it sells or the market closes"),
            )
            logger.info(f"[paper] {reason} {pos['asset']} sold {sold} of {filled} "
                        f"({_parts_text(parts)}), the rest waits at {limit_c:g}c")
            if _met_key(pos, "sell") not in _paper_trade_cursor:
                # The rest rests from now: buyers who trade over it later count.
                _keep_trade_cursor(_met_key(pos, "sell"),
                                   (latency.engine_now_ms(), frozenset()))
        return db.fetch_crypto15m_by_id(conn, pid)


def paper_sell(pos: dict, market: Optional[dict], reason: str, slip: int = 0) -> Optional[dict]:
    """Sell a held paper position into the bids `market` shows: each level at
    its own price with the taker fee, down to the best bid less `slip` cents
    (the stop's slippage setting). The caller holds position_lock and has just
    read `pos` again. None when nothing could be sold: nobody bids, the bid is
    for less than one contract, or the book has no sizes. The position is then
    still held, and the next pass judges it again.

    It used to book the whole position at the best bid less the slippage,
    whatever stood there."""
    bid_c = _paper_side_bid_cents(market, pos.get("side") or "")
    if bid_c is None:
        return None       # no quote to exit against — retry next tick
    held = int(pos.get("filled_contracts") or 0) - int(pos.get("exit_filled_contracts") or 0)
    if pos.get("status") != "filled" or held <= 0:
        return None
    # The slippage is counted from the best bid that holds a whole contract.
    # From the very best bid, one showing 0.4 of a contract at 80c over 50
    # contracts at 79c blocked the whole sale at slippage 0: nothing crossed
    # "80c" that could be sold, pass after pass, where a real sale would have
    # been moved down to the 79c buyers (_chase_exit).
    levels = (market.get("levels") or {}).get(paper_exchange._ladder_of(pos["direction"], "sell"))
    best_c = min(bid_c, levels[0][0]) if levels else bid_c
    # These markets quote tenths of a cent near 0 and 100, and 0.1c is the
    # least a sale can ask (_place_exit floors a real one there too). Floored
    # at 1c, a position whose only buyers stood at 0.1c never sold.
    limit_c = max(0.1, round(best_c - slip, 1))
    got = _paper_take(pos["ticker"], market, pos["direction"], "sell", limit_c, held,
                      resting=False)
    if got is None:
        if pos.get("fill_note") != _NOTE_NO_SIZE:
            with db.get_db() as conn:
                db.update_crypto15m_position(conn, pos["id"], fill_note=_NOTE_NO_SIZE)
        return None
    cross, parts, _whole = got
    if not parts:
        return None
    _met(pos, "sell", bid_c)           # these bids stay on screen: see _through
    return _paper_book_sale(pos, parts, reason, limit_c, cross, "taker")


def _paper_sell_rest(pos: dict, market: dict, came=_UNREAD):
    """The unsold rest of a paper sale, resting at its limit: it sells only to
    buyers at that price or better who were not there before, at its own
    price and as the resting side (no fee on this series). `came` and
    _NEED_TRADES as in _paper_fill_resting, for buyers who bid over it."""
    limit_c = float(pos.get("exit_limit_cents") or 0.0)
    rest = int(pos.get("filled_contracts") or 0) - int(pos.get("exit_filled_contracts") or 0)
    if limit_c <= 0 or rest <= 0:
        return None
    seen = int(pos.get("exit_seen_qty") or 0)
    bid_c = _paper_side_bid_cents(market, pos.get("side") or "")
    crosses = bid_c is not None and bid_c >= limit_c - 1e-9
    # Buyers bid more than this sale asks: it was in their way. It sells the
    # contracts they bid for on screen and the contracts that were BOUGHT over
    # its price since its last look (see _through and _traded_through).
    through, met = _through(pos, "sell", bid_c, limit_c, seen) if crosses else (False, None)
    over = crosses and bid_c > limit_c + 1e-9
    if over and came is _UNREAD:
        return _NEED_TRADES
    if over and came is None:
        return None
    got = _paper_take(pos["ticker"], market, pos["direction"], "sell", limit_c, rest,
                      resting=not through, seen=seen)
    if got is None:
        return None       # sizes unknown: the row already says what it waits for
    _met(pos, "sell", met)
    cross, parts, whole = got
    now_seen = _seen_after(seen, cross, whole)
    if over:
        more = min(int(came[0]), rest - sum(k for _, k in parts))
        if more > 0:
            parts = list(parts) + [(limit_c, more)]
        _keep_trade_cursor(_met_key(pos, "sell"), came[1])
    if parts:
        return _paper_book_sale(pos, [(limit_c, sum(k for _, k in parts))],
                                pos.get("exit_reason") or "stop_loss", limit_c, now_seen, "maker")
    if now_seen != seen:
        with db.get_db() as conn:
            db.update_crypto15m_position(conn, pos["id"], exit_seen_qty=now_seen)
    return None


def _note_at_close(pos: dict, settled: Optional[dict]) -> Optional[dict]:
    """A paper row's note, once the row is settled. The note of a part-sold row
    said "the rest waits at 80c until it sells or the market closes" for good,
    on a row that had settled; and "waiting ... nothing is booked yet" stayed
    on a position that had been booked at the close."""
    if not settled or not settled.get("resolved") or not settled.get("fill_note"):
        return settled
    note = settled["fill_note"]
    if pos.get("status") == "exiting":
        new = (f"sold {int(pos.get('exit_filled_contracts') or 0)} of "
               f"{int(pos.get('filled_contracts') or 0)} before the market closed. "
               "The rest was held to the close")
    elif note == _NOTE_NO_SIZE:
        new = None
    else:
        return settled
    with db.get_db() as conn:
        db.update_crypto15m_position(conn, settled["id"], fill_note=new)
        return db.fetch_crypto15m_by_id(conn, settled["id"])


async def _paper_manage_position(pos: dict, cfg: dict, env: str) -> Optional[dict]:
    pid = pos["id"]
    status = pos.get("status")
    direction = pos["direction"]
    close_epoch = crypto15m._parse_close_epoch(pos.get("close_time") or "")
    closed = close_epoch is not None and kalshi_auth.server_now() >= close_epoch
    resting = status in ("submitted", "placing")
    # Nothing trades after the close, so no price is read then: the result
    # comes from the market page in _settle_if_closed, as it always has.
    market = None
    if not closed and (resting or status in ("filled", "exiting")):
        market = await paper_quote(
            pos["ticker"], after_ms=pos.get("sent_ms") if resting else None)

    # Entry still resting (all of it, or the rest of a part-filled one): it
    # fills from what crosses its limit. With no current price (market is None)
    # nothing fills.
    if resting:
        row = _paper_fill_resting(pos, market, cfg) if market is not None else None
        if row is _NEED_TRADES:
            row = _paper_fill_resting(pos, market, cfg, came=await _traded_through(
                pos, "buy", float(pos.get("entry_limit_cents") or 0)))
        cur = row or pos
        if cur.get("status") == "filled":
            return cur
        held = int(cur.get("filled_contracts") or 0)
        # The window closed (or the maker-cancel lead hit): the order is
        # cancelled. What it bought before that is the position, as for a real
        # part-filled entry (_cancel_entry_and_finalize).
        if closed or _entry_expired(cur, cfg):
            with db.get_db() as conn:
                if held > 0:
                    db.update_crypto15m_position(
                        conn, pid, status="filled",
                        fill_note=(f"bought {held} of {cur.get('target_contracts')}: "
                                   "the rest did not fill before the order ran out"))
                else:
                    _mark_resolved(conn, pid, status="canceled", exit_reason="unfilled_expired")
                cur = db.fetch_crypto15m_by_id(conn, pid)
            if held > 0 and closed:
                return await _settle_if_closed(cur) or cur
            return cur
        if held > 0 and market is not None:
            # The stop guards the contracts already bought while the rest
            # still waits, as _protect_partial_entry does for a real order:
            # the rest is cancelled and what is held is sold.
            _tp_mark, stop_mark = exit_marks(market, direction)
            if should_stop_loss({**cur, "status": "filled"}, stop_mark, cfg):
                with db.get_db() as conn:
                    db.update_crypto15m_position(
                        conn, pid, status="filled",
                        fill_note=(f"bought {held} of {cur.get('target_contracts')}: "
                                   "its stop fired, so the rest was cancelled"))
                    cur = db.fetch_crypto15m_by_id(conn, pid)
                return paper_sell(cur, market, "stop_loss", _stop_slippage(cfg)) or cur
        return row

    if status == "filled":
        if closed:
            return _note_at_close(pos, await _settle_if_closed(pos))
        if market is None:
            return None  # no current price: no stop, no take-profit this pass
        # The same marks a real row is judged on (exit_marks): paper must not
        # flatter a stop the live engine would have missed, or the other way
        # round. Paper books a sale only against a bid (paper_sell), so without
        # one nothing is booked whichever mark says "due".
        tp_mark, stop_mark = exit_marks(market, direction)
        reason = None
        if should_take_profit(pos, tp_mark, cfg):
            reason = "take_profit"
        elif should_stop_loss(pos, stop_mark, cfg):
            reason = "stop_loss"
        if reason:
            return paper_sell(pos, market, reason,
                              _stop_slippage(cfg) if reason == "stop_loss" else 0)
        return None

    if closed:
        # 'exiting': part of it was sold and the rest rode to the close. Any
        # other state (legacy paper 'error'): book the settlement once the
        # window closes so it can't sit open forever.
        return _note_at_close(pos, await _settle_if_closed(pos))
    if status == "exiting" and market is not None:
        row = _paper_sell_rest(pos, market)
        if row is _NEED_TRADES:
            row = _paper_sell_rest(pos, market, came=await _traded_through(
                pos, "sell", float(pos.get("exit_limit_cents") or 0)))
        return row
    return None


# One at a time per position. The normal pass, the fast exits and a script's own
# sell run in separate tasks, and two of them selling the same contracts would
# sell more than is held, which on Kalshi buys the other side with real cash.
_position_locks: "weakref.WeakValueDictionary[int, asyncio.Lock]" = weakref.WeakValueDictionary()


def position_lock(pid: int) -> asyncio.Lock:
    lock = _position_locks.get(pid)
    if lock is None:
        lock = _position_locks[pid] = asyncio.Lock()
    return lock


async def _manage_position(pos: dict, cfg: dict, env: str) -> Optional[dict]:
    async with position_lock(pos["id"]):
        # Whoever held the lock before may have sold it already.
        with db.get_db() as conn:
            pos = db.fetch_crypto15m_by_id(conn, pos["id"]) or pos
        if pos.get("resolved"):
            return None
        return await _manage_position_locked(pos, cfg, env)


async def _manage_position_locked(pos: dict, cfg: dict, env: str) -> Optional[dict]:
    status = pos.get("status")
    # Manage with the exit rules this position was OPENED under — immune to a
    # runner being deleted/renamed or a scheduled slot rolling over mid-window.
    cfg = _with_mgmt_snapshot(pos, cfg)

    if pos.get("dry_run"):
        # Paper runner (or a legacy sim row): simulate against live quotes.
        return await _paper_manage_position(pos, cfg, env)

    if status in ("submitted", "placing"):
        row = await _poll_entry(pos, cfg)
        if row is None and status == "submitted":
            # The entry is still resting — protect any already-filled portion
            # (see _protect_partial_entry; the stop must not wait for expiry).
            row = await _protect_partial_entry(pos, cfg)
        return row
    if status == "exiting":
        row = await _poll_exit(pos)
        if row:
            return row
        # _poll_exit may have written a partial fill to the DB and returned None
        # — re-fetch before chasing/settling. Handing the STALE dict onward made
        # _chase_exit see exit_filled_contracts=0, cancel the partially-filled
        # live stop-loss without re-placing it (the residual then rode to
        # settlement unprotected), and let _settle_if_closed book settlement
        # from zeroed fill/proceeds numbers.
        with db.get_db() as conn:
            pos = db.fetch_crypto15m_by_id(conn, pos["id"]) or pos
        # Chase the bid down if the resting stop-loss has gone stale, so it fills
        # instead of riding to settlement at the full loss.
        row = await _chase_exit(pos, cfg)
        if row:
            return row
        return await _settle_if_closed(pos)
    if status == "error" and int(pos.get("filled_contracts") or 0) <= 0:
        with db.get_db() as conn:
            _mark_resolved(conn, pos["id"], status="error")
            return db.fetch_crypto15m_by_id(conn, pos["id"])
    if status != "filled":
        return None

    # Pair legs: settlement only — no stop-loss, no take-profit, no WS
    # quote management (see _manage_pair).
    if (pos.get("strategy") or "") == "pair":
        return await _manage_pair(pos)

    pid = pos["id"]
    direction = pos["direction"]
    filled = int(pos.get("filled_contracts") or 0)
    cost_usd = float(pos.get("cost_usd") or 0.0)

    # The price: the live ticker, else the order book, and the market page only
    # when neither can be read (real_quote says why). While the window is open
    # that needs no page at all, which was a REST read per position per pass.
    # Nothing trades after the close, so no price is read then: the page the
    # CDN still serves for some seconds shows the last quotes of the open
    # market (a read 1.8 s after a close still said active, 2026-12-24), a stop
    # judged on them sent a sell into a market that had closed, and an empty
    # book after the close read as "worth 0c".
    close_epoch = crypto15m._parse_close_epoch(pos.get("close_time") or "")
    now = kalshi_auth.server_now()
    closed = close_epoch is not None and now >= close_epoch
    market = None if closed else await real_quote(pos["ticker"])
    if (market is not None and _book_is_empty(market) and close_epoch is not None
            and close_epoch - now > 5 and _warn_once(f"empty-book:{pid}", 60.0)):
        # Nobody on either side with time left is rare, and it is also what a
        # misread order book looks like. Said in the log, so that a position
        # whose stop is not being judged is never a silent one.
        logger.warning(
            f"[live] {pos.get('asset')}: nobody quotes this market on either side "
            f"({'the order book' if market.get('source') == 'book' else 'the live ticker'}) "
            f"with {int(close_epoch - now)} s to go, so this position's stop and "
            f"take-profit are not judged until somebody does")

    # The page says how a market settled, and only the page does. It is read
    # from 2 s before the close (as it always was), and earlier only as the
    # price of last resort.
    if market is None or close_epoch is None or now >= close_epoch - 2:
        try:
            page = await kalshi_api.fetch_market(pos["ticker"])
        except Exception:
            page = None
        payout = trader._market_yes_payout(page) if page else None
        if payout is not None:
            our = payout if direction == "yes" else (1.0 - payout)
            settlement = filled * our
            pnl = settlement - cost_usd - float(pos.get("fees_usd") or 0.0)
            correct = 1 if our >= 0.99 else (0 if our <= 0.01 else (1 if pnl > 0.01 else 0))
            with db.get_db() as conn:
                _mark_resolved(
                    conn, pid, status="settled",
                    exit_reason=(pos.get("exit_reason") or "settlement"),
                    outcome_correct=correct, settlement_usd=settlement, pnl_usd=pnl,
                )
                return db.fetch_crypto15m_by_id(conn, pid)
        if market is None and page and not closed:
            market = _quoted_market(page, "page")

    # Take-profit on the middle of the book, stop on the executable bid, and
    # neither on a price nobody quotes: see exit_marks.
    tp_mark, stop_mark = exit_marks(market, direction)
    if should_take_profit(pos, tp_mark, cfg):
        return await _place_exit(pos, market, cfg, reason="take_profit")
    if should_stop_loss(pos, stop_mark, cfg):
        return await _place_exit(pos, market, cfg, reason="stop_loss")

    return None




# ───────── pairs: temporal complement accumulation ──────────────────────────
#
# Both sides of one 15m binary seesaw: when UP dips, DOWN peaks, and vice
# versa. Buy each side on ITS OWN cheap moment at different times in the
# window; once both legs are held, each matched YES+NO pair settles at exactly
# $1 regardless of direction — so a blended pair cost below $1 − fees is
# LOCKED profit. Instantaneous ask_up + ask_down < $1 essentially never
# happens; the temporal version has opportunities every window.
#
# Rules (adapted from the spread-capture playbook):
#   * a leg buys only on a DIP: its ask ≥ `pairs_dip_cents` below its rolling
#     median over the last ~3 minutes of ticks
#   * second leg only if ask ≤ ceiling − (what the first leg actually cost) —
#     the hard constraint that keeps the blended pair below the ceiling
#   * first leg only early in the window (≥5 min left — there must be time to
#     catch the complement), below `pairs_first_leg_max_cents`, and only when
#     the OTHER side's recent prices make completion plausible
#   * NO mid-window exits, no stop-loss, no take-profit: selling a leg
#     converts locked margin into a naked directional bet. Both legs ride to
#     settlement (the existing per-row settlement booking nets them correctly).
#   * an unmatched window (second leg never came cheap) is the accepted
#     failure mode: one clip rides to settlement like any directional bet.

_PAIR_FIRST_LEG_MIN_MINS = 5.0   # first leg needs time to catch the complement
_PAIR_LEG_MIN_MINS = 1.0         # final minute = settlement sampling, stay out
_PAIR_HIST_MIN = 8               # ~30s of ticks before a "dip" means anything
# First legs need a LONGER baseline (~80s of ticks): in a window's first
# minute the book is still finding its level, so early "dips" are price
# discovery / the opening drift — the 04:45:54-entry knife-catches — not the
# seesaw. Second legs keep the short warm-up (they reduce risk).
_PAIR_FIRST_HIST_MIN = 20
# Max windows allowed to sit with an UNMATCHED first leg at once. Until its
# complement fills, a first leg is a small directional bet — and cheap "dips"
# cluster in trending regimes, so unmatched legs across assets are one
# correlated reversal bet. Second legs are always allowed (they REDUCE risk).
_PAIR_MAX_UNMATCHED = 2

# ticker -> {"yes": deque[ask_cents], "no": deque[ask_cents]} — rolling ask
# history fed once per executor tick (~4s), so maxlen 45 ≈ the last 3 minutes.
_pair_ask_hist: dict[str, dict[str, deque]] = {}


def _update_pair_hist(assets: dict) -> None:
    live_tickers = set()
    for a in assets.values():
        t = a.get("ticker")
        if not a.get("hasMarket") or not t:
            continue
        live_tickers.add(t)
        hist = _pair_ask_hist.setdefault(
            t, {"yes": deque(maxlen=45), "no": deque(maxlen=45)}
        )
        if on_list_price(a):
            # Kalshi's cached list price, about 25 s old: kept out of the
            # history a "dip" is measured against, or an old ask would stand
            # in it as if it had just been offered.
            continue
        ya, na = a.get("upAsk"), a.get("downAsk")
        if ya:
            hist["yes"].append(round(float(ya) * 100.0, 1))
        if na:
            hist["no"].append(round(float(na) * 100.0, 1))
    # Windows roll every 15 minutes — drop histories for dead tickers.
    for t in [t for t in _pair_ask_hist if t not in live_tickers]:
        _pair_ask_hist.pop(t, None)


def _pair_leg_ok(
    ask_cents: float,
    own_hist,
    other_hist,
    *,
    other_cost_cents: Optional[float],
    ceiling_cents: float,
    dip_cents: float,
    first_leg_max_cents: float,
    mins_left: float,
    first_leg_min_cents: float = 35.0,
) -> tuple[bool, str]:
    """Decide one pair leg. `other_cost_cents` is what the other side has
    (or will, for a resting order) cost — None means this is the FIRST leg."""
    if mins_left < _PAIR_LEG_MIN_MINS:
        return False, "final minute"
    if len(own_hist) < _PAIR_HIST_MIN:
        return False, "history warming up"
    med = statistics.median(own_hist)
    if med - ask_cents < dip_cents:
        return False, f"no dip (ask {ask_cents:.0f}c vs median {med:.0f}c)"
    if other_cost_cents is not None:
        # Gate on the MARKETABLE LIMIT we actually send (ask + 1c), not the
        # raw ask — a leg gated at ask=64 but filled at its 65c limit produced
        # a 96c blended pair, 1c through the ceiling (real trade #285).
        if ask_cents + 1 > ceiling_cents - other_cost_cents:
            return False, (
                f"pair would cost up to {ask_cents + 1 + other_cost_cents:.0f}c "
                f"> {ceiling_cents:.0f}c ceiling"
            )
        return True, "ok"
    # First leg: there must be time and a plausible path to completion.
    if mins_left < _PAIR_FIRST_LEG_MIN_MINS:
        return False, "too late to start a pair"
    if len(own_hist) < _PAIR_FIRST_HIST_MIN or len(other_hist) < _PAIR_FIRST_HIST_MIN:
        return False, "window too young for a first leg (~80s of ticks needed)"
    # Price BAND, not just a cap. Pairs only pay where the two sides genuinely
    # oscillate — near coin-flip. A "dip" below the floor usually means a
    # strong favorite is trending and this is its LOSING side making new lows:
    # buying it is a knife-catch whose complement only arrives if the whole
    # trend reverses (the 20-33c first legs that motivated this band).
    if ask_cents < first_leg_min_cents:
        return False, (
            f"first leg {ask_cents:.0f}c < {first_leg_min_cents:.0f}c floor "
            f"(strong favorite against — trend, not seesaw)"
        )
    if ask_cents > first_leg_max_cents:
        return False, f"first leg {ask_cents:.0f}c > {first_leg_max_cents:.0f}c max"
    if len(other_hist) < _PAIR_HIST_MIN:
        return False, "other side history warming up"
    # Plausibility uses the other side's recent LOW, not its median — median
    # asks sum to >100c (the book's overround), so a median-based check would
    # never pass. The seesaw is the whole edge: when this side is on a dip the
    # other is peaking, and its recent low marks where its own next dip
    # plausibly lands. Without that path this is just a naked directional buy.
    expected_other = min(other_hist)
    if ask_cents > ceiling_cents - expected_other:
        return False, (
            f"complement unlikely to fit (other side's recent low "
            f"{expected_other:.0f}c, needs ≤ {ceiling_cents - ask_cents:.0f}c)"
        )
    return True, "ok"


async def _open_pair_leg(
    a: dict, cfg: dict, env: str, *, direction: str, count: int, limit_cents: int,
    runner_id: str = "",
) -> Optional[dict]:
    ticker = a["ticker"]
    coid = f"krypt-c15p-{a['asset']}-{direction}-{uuid.uuid4().hex[:8]}"
    row = {
        "asset": a["asset"], "series": a["series"], "ticker": ticker,
        "side": "up" if direction == "yes" else "down", "direction": direction,
        "target_contracts": count, "entry_limit_cents": limit_cents,
        "client_order_id": coid, "close_time": a.get("closeTime") or "",
        "confidence": float(limit_cents), "kalshi_env": env,
        "strategy": "pair", "runner_id": runner_id,
    }
    try:
        resp = await kalshi_api.place_limit_order(
            ticker=ticker, side=direction, action="buy",
            count=count, price_cents=limit_cents, client_order_id=coid,
            pin_env=env,
        )
    except Exception as e:
        # Same unacked-order recovery as directional entries: the POST may have
        # reached Kalshi with the response lost.
        # `find_order_by_client_id` RAISES when the request fails and returns
        # None only on a confirmed absence, so collapsing both into None here
        # read "the lookup broke" as "no such order exists". The row was then
        # inserted resolved+error while the buy was live on Kalshi — the same
        # off-book settlement as an entry booked canceled, plus the ticker
        # lands in crypto15m_errored_tickers and blocks its partner leg, so the
        # untracked clip is naked-directional instead of paired.
        # _lookup_lost_order draws that distinction; the directional path has
        # always used it and this leg was the sole exception.
        recovered, lookup_ok = await _lookup_lost_order(coid, ticker or "", pin_env=env)
        if isinstance(recovered, dict) and recovered.get("order_id"):
            row.update({"status": "submitted",
                        "kalshi_order_id": recovered.get("order_id"),
                        "dry_run": False})
            with db.get_db() as conn:
                pid = db.insert_crypto15m_position(conn, row)
                logger.warning(
                    f"[pairs] {a['asset']} {direction} leg recovered via "
                    f"client_order_id after order error: {e}"
                )
                return db.fetch_crypto15m_by_id(conn, pid)
        if not lookup_ok:
            # We could not ask, so we do not know. Park it UNRESOLVED in
            # 'placing' and let _poll_entry's adopt-by-coid path settle it on
            # the next tick, rather than declaring a possibly-live order dead.
            row.update({"status": "placing", "dry_run": False,
                        "error": f"UNCONFIRMED: {str(e)[:160]}"})
            with db.get_db() as conn:
                pid = db.insert_crypto15m_position(conn, row)
                logger.warning(
                    f"[pairs] {a['asset']} {direction} leg: POST failed ({e}) "
                    f"AND the lookup failed — order may be LIVE; keeping the "
                    f"row open to resolve next tick"
                )
                return db.fetch_crypto15m_by_id(conn, pid)

        row.update({"status": "error", "error": str(e)[:200], "dry_run": False})
        with db.get_db() as conn:
            pid = db.insert_crypto15m_position(conn, row)
            _mark_resolved(conn, pid, status="error")
            logger.error(f"[pairs] {a['asset']} {direction} leg failed: {e}")
            return db.fetch_crypto15m_by_id(conn, pid)

    order = (resp.get("order") if isinstance(resp, dict) else None) or resp or {}
    row.update({
        "status": "submitted",
        "kalshi_order_id": order.get("order_id") if isinstance(order, dict) else None,
        "dry_run": False,
    })
    with db.get_db() as conn:
        pid = db.insert_crypto15m_position(conn, row)
        logger.info(
            f"[live] PAIR {a['asset']} {direction} x{count} @ {limit_cents}c"
        )
        return db.fetch_crypto15m_by_id(conn, pid)


async def _run_pairs(
    cfg: dict, env: str, assets: dict, open_positions: list[dict],
    balance_usd: float, runner_id: str = "",
) -> list[dict]:
    """One pass of the complement-accumulation engine (already gated on live +
    daily-risk + session-TP by run_tick). At most one clip per side per window."""
    # The trading-hours window gates pairs exactly like directional entries.
    if not crypto15m.hours_ok(cfg):
        return []
    ceiling = float(cfg.get("crypto15m_pairs_ceiling_cents", 95.0) or 95.0)
    dip = float(cfg.get("crypto15m_pairs_dip_cents", 2.0) or 2.0)
    clip = max(1, int(cfg.get("crypto15m_pairs_clip", 5) or 5))
    first_min = float(cfg.get("crypto15m_pairs_first_leg_min_cents", 35.0) or 35.0)
    first_max = float(cfg.get("crypto15m_pairs_first_leg_max_cents", 60.0) or 60.0)
    cap_pct = _clamp01(cfg.get("crypto15m_max_total_pct", 0.0))

    # Pair rows by (ticker, direction); directional rows block the whole asset.
    pair_rows: dict[tuple[str, str], dict] = {}
    directional_assets: set[str] = set()
    for p in open_positions:
        if (p.get("strategy") or "") == "pair":
            pair_rows[(p.get("ticker") or "", p.get("direction") or "")] = p
        else:
            directional_assets.add(p.get("asset") or "")

    def _unmatched_count() -> int:
        tickers: dict[str, int] = {}
        for (tk, _d) in pair_rows:
            tickers[tk] = tickers.get(tk, 0) + 1
        return sum(1 for n in tickers.values() if n == 1)

    with db.get_db() as conn:
        errored = db.crypto15m_errored_tickers(conn, env)

    updated: list[dict] = []
    for sym, a in assets.items():
        t = a.get("ticker")
        if not a.get("hasMarket") or not t or t in errored:
            continue
        if not crypto15m.asset_enabled(cfg, sym):
            continue
        if sym in directional_assets:
            continue  # the directional strategy owns this asset's window
        if on_list_price(a):
            # No pair leg on a price about 25 s old (see LIST_PRICE_REASON).
            _block_reasons.setdefault(sym, LIST_PRICE_REASON)
            continue
        mins_left = a.get("minsLeft")
        if mins_left is None:
            continue
        hist = _pair_ask_hist.get(t) or {"yes": deque(), "no": deque()}

        for direction, ask_key in (("yes", "upAsk"), ("no", "downAsk")):
            if (t, direction) in pair_rows:
                continue  # this leg already placed for this window
            ask = a.get(ask_key)
            if not ask or not (0.0 < float(ask) < 1.0):
                continue
            ask_c = round(float(ask) * 100.0, 1)
            other_dir = "no" if direction == "yes" else "yes"
            other = pair_rows.get((t, other_dir))
            other_cost: Optional[float] = None
            count = clip
            if other is not None:
                filled = int(other.get("filled_contracts") or 0)
                if filled <= 0:
                    # NEVER hedge an unfilled first leg. Second legs skip the
                    # band/floor protections because they offset held
                    # inventory — but if the resting first leg dies unfilled
                    # (book moved away), the "hedge" becomes a naked knife
                    # bought with no protections at all (real trade #290:
                    # down@48 never filled, up@23 rode to zero). Wait for the
                    # fill; the 30s entry TTL recycles dead first legs fast.
                    continue
                other_cost = float(other.get("avg_entry_cents") or
                                   other.get("entry_limit_cents") or 0)
                count = filled  # match the inventory that actually exists
            elif _unmatched_count() >= _PAIR_MAX_UNMATCHED:
                # Enough windows already waiting on their complement — every
                # unmatched first leg is directional risk, and cheap dips
                # cluster in trends, so they'd all be the SAME bet.
                continue
            else:
                # Model conviction gate on FIRST legs (fail-open when the
                # settlement model is unavailable): never open the side the
                # spot-vs-strike model says is being run over — that "dip" is
                # a trend leg making new lows, not a seesaw (the down@59 /
                # down@53 strands). This is the PBOT-6/Bonereaper lesson:
                # no-edge balanced entries are the drag.
                mp = a.get("modelProb")
                if mp is not None and (
                    (direction == "yes" and mp < 0.35)
                    or (direction == "no" and mp > 0.65)
                ):
                    continue
            ok, why = _pair_leg_ok(
                ask_c, hist.get(direction) or [], hist.get(other_dir) or [],
                other_cost_cents=other_cost, ceiling_cents=ceiling,
                dip_cents=dip, first_leg_max_cents=first_max,
                mins_left=float(mins_left),
                first_leg_min_cents=first_min,
            )
            if not ok:
                continue
            limit_cents = max(1, min(99, int(round(ask_c)) + 1))  # marketable taker
            # Aggregate 15m budget applies to pair legs too. Bankroll = cash +
            # FILLED cost only (resting-order cash is still inside balance_usd
            # — Kalshi doesn't hold cash for resting orders); the full
            # committed total (filled + resting) still consumes the budget.
            if cap_pct > 0 and balance_usd > 0:
                with db.get_db() as conn:
                    committed = db.open_crypto15m_committed_usd(conn, env)
                    filled_cost = db.open_crypto15m_filled_cost_usd(conn, env)
                budget = (balance_usd + filled_cost) * cap_pct - committed
                if count * limit_cents / 100.0 > budget:
                    logger.info(
                        f"[pairs] skip {sym} {direction}: aggregate 15m cap "
                        f"(${committed:.2f} committed)"
                    )
                    continue
            row = await _open_pair_leg(
                a, cfg, env, direction=direction, count=count,
                limit_cents=limit_cents, runner_id=runner_id,
            )
            if row:
                updated.append(row)
                pair_rows[(t, direction)] = row
                if other is not None and (row.get("status") or "") != "error":
                    oc = other_cost or 0.0
                    logger.info(
                        f"[pairs] {sym} pair complete: blended ≤ "
                        f"{limit_cents + oc:.0f}c vs {ceiling:.0f}c ceiling "
                        f"({count} matched)"
                    )
    return updated


async def _manage_pair(pos: dict) -> Optional[dict]:
    """Pair legs have NO stop-loss and NO take-profit — a matched pair pays $1
    at settlement, and selling one leg would turn locked margin into a naked
    directional bet. Only settlement is checked (REST, after the close)."""
    close_epoch = crypto15m._parse_close_epoch(pos.get("close_time") or "")
    if close_epoch is not None and kalshi_auth.server_now() < close_epoch - 2:
        return None
    try:
        market = await kalshi_api.fetch_market(pos["ticker"])
    except Exception:
        return None
    payout = trader._market_yes_payout(market) if market else None
    if payout is None:
        return None
    filled = int(pos.get("filled_contracts") or 0)
    cost_usd = float(pos.get("cost_usd") or 0.0)
    our = payout if pos["direction"] == "yes" else (1.0 - payout)
    settlement = filled * our
    pnl = settlement - cost_usd - float(pos.get("fees_usd") or 0.0)
    correct = 1 if our >= 0.99 else (0 if our <= 0.01 else (1 if pnl > 0.01 else 0))
    with db.get_db() as conn:
        _mark_resolved(
            conn, pos["id"], status="settled", exit_reason="settlement",
            outcome_correct=correct, settlement_usd=settlement, pnl_usd=pnl,
        )
        return db.fetch_crypto15m_by_id(conn, pos["id"])


def session_take_profit_target(cfg: dict) -> float:
    """Dollar target for the session take-profit (`crypto15m_session_take_profit_usd`).
    0 = off."""
    try:
        return max(0.0, float(cfg.get("crypto15m_session_take_profit_usd", 0.0) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def session_realized_pnl(env: str, session_start: Optional[str]) -> float:
    """Realized 15m P&L for `env` since the backend started (`session_start`)."""
    with db.get_db() as conn:
        return db.crypto15m_session_realized_pnl(conn, env, session_start)


def is_blocked_by_session_take_profit(
    cfg: dict, env: str, session_start: Optional[str]
) -> tuple[bool, str, float]:
    """Halt NEW 15m entries once realized session P&L reaches the take-profit
    target (open positions keep being managed). Returns (blocked, reason, pnl)."""
    target = session_take_profit_target(cfg)
    pnl = session_realized_pnl(env, session_start)
    if target > 0 and pnl >= target:
        return True, (
            f"15m session take-profit hit (session pnl=${pnl:+.2f}, "
            f"target=${target:+.2f})"
        ), pnl
    return False, "", pnl


def _runner_needs_balance(cfg: dict) -> bool:
    return (
        (cfg.get("crypto15m_sizing_mode") or "fixed").lower() == "balance_pct"
        or float(cfg.get("crypto15m_max_loss_pct") or 0.0) > 0.0
        or _clamp01(cfg.get("crypto15m_max_total_pct", 0.0)) > 0.0
        or bool(cfg.get("crypto15m_pairs_enabled"))
    )


def _resolve_runners(cfg: dict) -> list[dict]:
    """Resolve `crypto15m_runners` into concrete, coin-DISJOINT runners.

    Each returned runner is {id, name, mode, enabled, coins:[symbols], cfg},
    where cfg is the effective config (base cfg + that runner's overrides).
    None/empty crypto15m_runners → ONE implicit 'default' runner over all enabled
    assets, governed by the legacy crypto15m_live/_assets keys — so existing
    installs and the whole test suite behave exactly as before. When two ENABLED
    runners claim the same coin the earlier one wins (a coin belongs to at most
    one runner), which is what lets different strategies trade different coins in
    parallel without fighting over a market."""
    raw = cfg.get("crypto15m_runners")
    all_assets = list(crypto15m.ALL_ASSETS)
    if not raw:
        coins = [a for a in all_assets if crypto15m.asset_enabled(cfg, a)]
        return [{
            "id": "", "name": "Default", "mode": "live",
            "enabled": bool(cfg.get("crypto15m_live")),
            "coins": coins, "cfg": cfg,
        }]
    valid = set(all_assets)
    claimed: set[str] = set()
    # Current UTC hour (clock-synced) — picks a scheduled runner's active slot.
    cur_hour = datetime.fromtimestamp(kalshi_auth.server_now(), timezone.utc).hour
    out: list[dict] = []
    for r in raw:
        rid = str(r.get("id") or "")
        rc = r.get("coins")
        if rc is None:
            cand = [a for a in all_assets if a not in claimed]
        else:
            cand = [a for a in rc if a in valid and a not in claimed]
        # A scheduled runner (Coin Optimizer output) swaps its config by the
        # current UTC hour: the active slot's strategy layers over the base. If
        # no slot covers this hour, the runner is IDLE (owns its coins so no one
        # else grabs them, but opens nothing until its next slot). A coin can
        # only belong to one runner, so claim BEFORE the idle check.
        if r.get("enabled"):
            claimed.update(cand)
        active_cfg = dict(r.get("config") or {})
        entry_coins = cand
        sched = r.get("schedule")
        if sched:
            slot = next((s for s in sched
                         if int(s.get("startHour", 0)) <= cur_hour < int(s.get("endHour", 0))), None)
            if slot is None:
                entry_coins = []  # idle this hour; open positions still managed
            else:
                active_cfg.update(slot.get("config") or {})
        out.append({
            "id": rid,
            "name": r.get("name") or rid or "runner",
            "mode": (r.get("mode") or "paper"),
            "enabled": bool(r.get("enabled")),
            "coins": entry_coins,
            "cfg": {**cfg, **active_cfg},
            "scheduled": bool(sched),
        })
    return out


def _runner_cfg_for(pos: dict, runners: list[dict], base_cfg: dict) -> dict:
    """The effective config to MANAGE a position with — its runner's config so
    each position keeps the stop-loss/take-profit rules of the strategy that
    opened it. Falls back to the base config for unknown/legacy runner ids."""
    rid = pos.get("runner_id") or ""
    for r in runners:
        if r["id"] == rid:
            return r["cfg"]
    return base_cfg


async def _run_runner_entries(
    r: dict, env: str, assets: dict, open_positions: list[dict],
    updated: list[dict], held: set[str], errored: set[str], exited: set[str],
    live_ok: bool, balance_usd: float, live_why: str = "",
    force_paper: bool = False,
) -> list[dict]:
    """One runner's entry pass over its own coins with its own config/mode.

    `live_ok` is decided ONCE from the BASE config (run_tick), never from the
    runner's merged cfg: a runner's config overrides may carry any crypto15m_*
    key, and a runner must not be able to arm itself.

    `force_paper`: the app is in Paper mode. Every runner — live-set ones
    included — trades the paper simulation, because in Paper the whole app is
    paper; a live runner sitting idle there would make Paper a worse rehearsal
    of Live than it has to be. It can only narrow: force_paper never makes a
    runner live, and live_ok is False in Paper regardless."""
    rcfg = r["cfg"]
    paper = r["mode"] == "paper" or force_paper
    rlive = (r["mode"] == "live") and live_ok and not force_paper
    if not (paper or rlive):
        # A live runner that can't arm: surface the reason per coin for the
        # "why isn't it trading" panel. It does NOT fall back to paper — a
        # runner the user set to live quietly booking paper P&L would be its
        # own kind of lie on the stats card.
        why = live_why or "live runner not armed (needs production + auth)"
        for sym in r["coins"]:
            _block_reasons.setdefault(sym, why)
        return []
    out: list[dict] = []
    # max_concurrent is per-runner: each runner counts only ITS own directional
    # (non-pair) open positions.
    open_count = len([
        p for p in open_positions
        if (p.get("runner_id") or "") == r["id"] and (p.get("strategy") or "") != "pair"
    ])
    if rcfg.get("crypto15m_directional_enabled", True):
        for sym in r["coins"]:
            a = assets.get(sym)
            if a is None or sym in held:
                continue
            t = a.get("ticker")
            if t in errored:
                # Entry failed (e.g. exchange paused). Dies with the window.
                continue
            if t in exited:
                _block_reasons[sym] = "already sold in this market"
                continue
            ok, why = should_enter(a, rcfg, has_open=False, open_count=open_count)
            if not ok:
                _block_reasons[sym] = why
                continue
            try:
                row = await _open_entry(
                    a, rcfg, env, balance_usd, runner_id=r["id"], paper=paper
                )
                if row:
                    out.append(row)
                    held.add(sym)  # no other runner may also open this coin
                    open_count += 1
            except Exception as e:
                logger.warning(f"[crypto15m] entry {sym} failed: {e}")
    # Pairs run as REAL orders only (paper pair simulation is deferred), scoped
    # to this runner's coins.
    if rcfg.get("crypto15m_pairs_enabled") and not paper:
        scoped = {s: assets[s] for s in r["coins"] if s in assets}
        live_rows = open_positions + [x for x in (updated + out) if x and not x.get("resolved")]
        try:
            out.extend(await _run_pairs(rcfg, env, scoped, live_rows, balance_usd, runner_id=r["id"]))
        except Exception as e:
            logger.warning(f"[pairs] runner {r['id'] or 'default'} tick failed: {e}")
    return out


# A closed row that still can't be settled/confirmed this long after its close
# is pathological (15m markets settle within seconds) — reap it so it stops
# leaking a slot / exposure budget / coin lock. Generous so a transient outage
# never reaps a still-recoverable settlement.
_STALE_GIVEUP_SEC = 60 * 60


async def _reap_stale(pos: dict) -> Optional[dict]:
    """Last-resort resolution for a position stuck well past its close that the
    settle path can't resolve (market result never became readable, or an
    unconfirmable order). Frees the slot / exposure budget / coin lock. Never
    invents a payout: an unfilled row books 'canceled'; a filled-but-
    unsettleable row books 'error' with PnL left NULL and flagged for manual
    review, rather than guessing a win/loss."""
    pid = pos["id"]
    filled = int(pos.get("filled_contracts") or 0)
    with db.get_db() as conn:
        if filled <= 0:
            _mark_resolved(conn, pid, status="canceled", exit_reason="unfilled_expired")
        else:
            _mark_resolved(conn, pid, status="error",
                           error="stale: unsettleable >1h past close (manual review)")
        row = db.fetch_crypto15m_by_id(conn, pid)
    logger.warning(
        f"[crypto15m] REAPED stale {pos.get('asset')} id={pid} filled={filled} "
        f"env={pos.get('kalshi_env')} — freed slot/cap (PnL left for manual review)"
    )
    return row


async def _sweep_other_envs_and_reap(active_env: str) -> list[dict]:
    """run_tick manages only the ACTIVE env's rows, so a mid-window env switch
    would strand the other env's positions — settlement never booked, slot/cap/
    coin leaked forever. 15m markets resolve IDENTICALLY across envs and
    settlement places no orders, so book the non-active envs' CLOSED positions
    here (the active env's are settled by _manage_position); then reap any row,
    in any env, stuck long past close that settlement still can't resolve."""
    out: list[dict] = []
    now = kalshi_auth.server_now()
    for env in (db.LIVE_ENV, db.PAPER_ENV):
        with db.get_db() as conn:
            rows = db.get_open_crypto15m(conn, env)
        for pos in rows:
            ce = crypto15m._parse_close_epoch(pos.get("close_time") or "")
            if ce is None or now < ce:
                continue  # not closed yet — nothing to settle or reap
            if env != active_env:
                try:
                    # Pin order lookups to the row's OWN env — signing with the
                    # active env 404s the other env's exit order forever.
                    row = await _settle_if_closed(pos, pin_env=env)
                except Exception as e:
                    logger.warning(f"[crypto15m] cross-env settle {pos.get('asset')} ({env}) failed: {e}")
                    row = None
                if row:
                    out.append(row)
                    continue  # settled — done with this row
            if now - ce >= _STALE_GIVEUP_SEC:
                reaped = await _reap_stale(pos)
                if reaped:
                    out.append(reaped)
    return out


_FAST_EXIT_SEC = 1.0
_fast_next: dict[int, float] = {}     # position id -> not looked at before this


def _fast_exit_due(pos: dict, cfg: dict, env: str) -> bool:
    """Does the newest live price call for a sell? Local reads only, so it can be
    asked many times a second; _manage_position then decides on the same rules."""
    close = crypto15m._parse_close_epoch(pos.get("close_time") or "")
    if (pos.get("strategy") or "") == "pair" or close is None or kalshi_auth.server_now() >= close - 2:
        return False
    status, real = pos.get("status"), not pos.get("dry_run")
    if status == "exiting":
        # The sell order is priced above the best buyer: it has to follow the
        # price down.
        bid = kalshi_ws.best_bid_cents(pos["ticker"], pos["direction"])
        limit = pos.get("exit_limit_cents")
        return bool(real and pos.get("exit_kalshi_order_id") and bid and limit
                    and float(limit) > bid + 1e-9)
    partial = real and status == "submitted" and int(pos.get("filled_contracts") or 0) > 0
    if status != "filled" and not partial:
        return False
    market = _ws_quote_market(pos["ticker"])
    if market is None:
        # Paper never has the live feed: _manage_position asks for the price. In
        # Live a dead feed is left to the normal pass, which does the same.
        return env == db.PAPER_ENV and status == "filled"
    cfg = _with_mgmt_snapshot(pos, cfg)
    # Only "is it worth a look": _manage_position decides, on real_quote (which
    # asks the order book when the ticker left a side out).
    tp_mark, stop_mark = exit_marks(market, pos["direction"])
    if should_take_profit(pos, tp_mark, cfg):
        return True
    return should_stop_loss({**pos, "status": "filled"}, stop_mark, cfg)


def fast_exits_due(cfg: dict) -> list[dict]:
    """Open positions whose stop or take-profit should be handled now instead of
    at the next pass (`crypto15m_fast_exits`)."""
    if not cfg.get("crypto15m_fast_exits", True):
        return []
    env, now = trader.get_env(), time.monotonic()
    with db.get_db() as conn:
        rows = db.get_open_crypto15m(conn, env)
    if not rows:
        _fast_next.clear()
        return []
    runners = _resolve_runners(cfg)
    return [p for p in rows
            if now >= _fast_next.get(p["id"], 0.0) and not position_lock(p["id"]).locked()
            and _fast_exit_due(p, _runner_cfg_for(p, runners, cfg), env)]


async def fast_exit(pos: dict, cfg: dict) -> Optional[dict]:
    """Handle one position from fast_exits_due."""
    row = None
    waits = _no_book_wait.set(True)       # see real_quote
    try:
        row = await _manage_position(
            pos, _runner_cfg_for(pos, _resolve_runners(cfg), cfg), pos.get("kalshi_env") or "")
    except Exception as e:
        logger.warning(f"[crypto15m] fast exit {pos.get('asset')} failed: {e}")
    finally:
        _no_book_wait.reset(waits)
    # A refused sell leaves the position held. Trying again every second would
    # only burn the request budget the other exits need.
    refused = pos.get("status") == "filled" and row is not None and row.get("status") == "filled"
    _fast_next[pos["id"]] = time.monotonic() + (
        float(cfg.get("crypto15m_poll_sec") or 4) if refused else _FAST_EXIT_SEC)
    return row


def _wants_a_book(pos: dict) -> Optional[tuple[bool, Optional[float]]]:
    """Will managing this open position ask Kalshi for its order book in this
    pass? (real, after_ms) as _book_top_market takes them, or None when it
    will not: it is closed, its ticker or the socket's own book answers, or
    its state reads no price. Local reads only. A wrong "no" costs nothing but
    the wait this spares: the row still reads for itself."""
    close = crypto15m._parse_close_epoch(pos.get("close_time") or "")
    if close is not None and kalshi_auth.server_now() >= close:
        return None
    status, ticker = pos.get("status"), pos["ticker"]
    feed = _ws_quote_market(ticker)
    if pos.get("dry_run"):
        if status not in ("submitted", "placing", "filled", "exiting"):
            return None
        book = kalshi_ws.orderbook(ticker) if feed is not None else None
        if book is not None and (book["yes"] or book["no"]):
            return None          # paper_quote: the ticker and the socket's book
        return False, (pos.get("sent_ms") if status in ("submitted", "placing") else None)
    part = status == "submitted" and int(pos.get("filled_contracts") or 0) > 0
    if (pos.get("strategy") or "") == "pair" or not (status == "filled" or part):
        return None
    if (feed is not None and feed.get("yes_bid_dollars") is not None
            and feed.get("yes_ask_dollars") is not None):
        return None              # real_quote: the ticker says both sides
    return True, None


async def _read_books_together(rows: list[dict]) -> None:
    """Read at once the order books these held positions are about to ask for,
    each market once, so the pass waits for the slowest of them and not for
    the sum (see _pass_missed_books). The answers land in the memory the rows
    read first (_book_top_market), failures in the memory that keeps a row
    from asking again. Real rows first and on their own: a paper row's read
    may take 3 s in a Paper account, and no real stop waits behind it. Paper
    rows had the same sum: one second per market in a Live account's pass."""
    wants: dict[tuple[str, bool], Optional[float]] = {}
    for pos in rows:
        want = _wants_a_book(pos)
        if want is None:
            continue
        key = (pos["ticker"], want[0])
        # The latest of the rows' "only a book read after this" is the one
        # read that serves them all.
        afters = [ms for ms in (wants.get(key), want[1]) if ms is not None]
        wants[key] = max(afters) if afters else None
    if wants:
        await asyncio.gather(
            *[_book_top_market(t, after_ms=after, real=real) for (t, real), after in wants.items()],
            return_exceptions=True)


async def run_tick(
    cfg: dict, *, authed: bool, session_start: Optional[str] = None
) -> list[dict]:
    env = trader.get_env()
    runners = _resolve_runners(cfg)

    with db.get_db() as conn:
        open_positions = db.get_open_crypto15m(conn, env)
        errored_tickers = db.crypto15m_errored_tickers(conn, env)
        exited_tickers = db.crypto15m_exited_tickers(conn, env)

    updated: list[dict] = []
    # The snapshot is only needed to OPEN entries and warm the pairs history —
    # skip the network call entirely when the feature is off (management still
    # runs below so open positions are never abandoned).
    feature_on = bool(cfg.get("crypto15m_enabled"))
    assets: dict = {}
    if feature_on:
        kalshi_index.touch()        # entries may go out on these prices
        snap = await crypto15m.snapshot(cfg)
        assets = {a["asset"]: a for a in snap.get("assets", [])}
        # Paper positions are booked below on the books this snapshot read.
        note_snapshot_books(snap.get("assets", []), snap.get("fetchedMs"))
        # Keep the pairs engine's rolling ask history warm even before any runner
        # arms, so enabling one doesn't start from a cold baseline.
        _update_pair_hist(assets)

    # Manage EXISTING positions with their OWN runner's config, always — turning
    # a runner (or the feature) off must never abandon an open position.
    # Real positions first: a paper row may wait up to 3 s for an order book
    # read (paper_quote), and a real stop must never sit behind that. With the
    # feed down and Kalshi slow, three paper rows held a real position's check
    # back by 9 s.
    # A real row reads the order book when its ticker is quiet (real_quote).
    # How long a pass may wait for that is said at _pass_missed_books: the
    # books are read together first, and a book that failed is not asked again.
    global _pass_missed_books, _pass_opened, _pass_reads_off
    now = time.monotonic()
    _pass_missed_books = {t for t, at in _snapshot_missed_books.items()
                          if now - at < _PAPER_BOOK_RETRY_SEC}
    _pass_opened = _pass_reads_off = False
    in_pass = _in_pass.set(True)
    try:
        real_rows = [p for p in open_positions if not p.get("dry_run")]
        paper_rows = [p for p in open_positions if p.get("dry_run")]
        for rows in (real_rows, paper_rows):
            try:
                await _read_books_together(rows)
            except Exception as e:      # the rows below still read for themselves
                logger.debug(f"[crypto15m] reading the held books together failed: {e}")
            _pass_opened = True
            for pos in rows:
                try:
                    row = await _manage_position(pos, _runner_cfg_for(pos, runners, cfg), env)
                    if row:
                        updated.append(row)
                except Exception as e:
                    logger.warning(f"[crypto15m] manage {pos.get('asset')} failed: {e}")
    finally:
        _in_pass.reset(in_pass)
        _pass_missed_books = None
        _pass_opened = _pass_reads_off = False

    # Settle other envs' closed positions + reap stale rows (env-switch orphan
    # guard + leak reaper). Runs even when the feature is off — open money must
    # always resolve.
    try:
        updated.extend(await _sweep_other_envs_and_reap(env))
    except Exception as e:
        logger.warning(f"[crypto15m] stale sweep failed: {e}")

    if not feature_on:
        return updated
    enabled = [r for r in runners if r["enabled"]]
    if not enabled:
        return updated

    # The daily stop-loss / take-profit is an ACCOUNT-wide loss limit — it gates
    # every runner (they share one Kalshi account). Exits above already ran; only
    # block NEW entries here.
    blocked, why = trader._is_blocked_by_daily_risk(cfg, env)
    if blocked:
        logger.info(f"[crypto15m] skip entries: {why}")
        return updated

    _block_reasons.clear()
    tp_blocked, tp_why, _tp_pnl = is_blocked_by_session_take_profit(cfg, env, session_start)
    if tp_blocked:
        logger.info(f"[crypto15m] skip entries: {tp_why}")
        return updated

    # A runner's "live" can only NARROW the 15m master switch, never widen it.
    # This used to be authed + production alone, so a Multi-Run runner set to
    # live placed real orders with "Real orders (LIVE)" off — and every 15m
    # live indicator, the banner and both of its stop buttons read that switch,
    # so none of them saw it or could stop it. Now the master switch governs
    # every runner, and turning it off stops them all.
    #
    # And the account mode is the master over that switch: in Paper (env
    # "paper") live_ok is False whatever the 15m switch says, and every runner
    # is forced onto the paper simulation.
    paper_account = env == db.PAPER_ENV
    live_ok = (bool(authed) and env == db.LIVE_ENV and not paper_account
               and bool(cfg.get("crypto15m_live")))
    live_why = ("" if live_ok else
                "live runner waiting for the 15m 'Real orders (LIVE)' switch"
                if not cfg.get("crypto15m_live") else
                "live runner not armed (needs Live mode + a verified key)")
    # Without a balance there is nothing to size or cap a bet against, so no new
    # real order goes out. Exits above ran already, and paper runners carry on.
    if live_ok and not await _balance_readable(cfg, env):
        live_ok, live_why = False, "your Kalshi balance can't be read right now, so no new real trades"
    need_balance = any(_runner_needs_balance(r["cfg"]) for r in enabled)
    balance_usd = await _bankroll_usd(cfg, bool(authed)) if need_balance else 0.0

    # A coin already held by ANY runner is off-limits to the rest this tick.
    held = {p["asset"] for p in open_positions}
    for r in enabled:
        try:
            updated.extend(await _run_runner_entries(
                r, env, assets, open_positions, updated, held,
                errored_tickers, exited_tickers, live_ok, balance_usd,
                live_why=live_why, force_paper=paper_account,
            ))
        except Exception as e:
            logger.warning(f"[crypto15m] runner {r.get('id') or 'default'} failed: {e}")

    return updated


async def _sizing_preview(cfg: dict, authed: bool) -> dict:
    mode = (cfg.get("crypto15m_sizing_mode") or "fixed").lower()
    balance_pct = _clamp01(cfg.get("crypto15m_balance_pct", 0.02))
    max_loss_pct = _clamp01(cfg.get("crypto15m_max_loss_pct", 0.0))
    order_size = max(1, int(cfg.get("crypto15m_order_size", 1)))
    bal = await _bankroll_usd(cfg, bool(authed))

    thr = crypto15m._const(cfg, "entry_threshold")
    mode_now = (cfg.get("crypto15m_direction_mode") or "favorite").lower()
    if mode_now == "contrarian":
        base = 1.0 - thr
    elif mode_now == "model":
        base = 0.93  # sniper's observed average entry cost
    else:
        base = thr
    if (cfg.get("crypto15m_entry_style") or "maker") == "maker":
        est_price_cents = max(1, min(99, int(round(base * 100)) - 1))
    else:
        est_price_cents = entry_limit_cents(base, crypto15m._const(cfg, "entry_diff"))
    est_contracts = compute_entry_contracts(
        cfg, entry_limit_cents=est_price_cents, balance_usd=bal, order_size=order_size,
    )
    est_cost = est_contracts * est_price_cents / 100.0

    note = ""
    if mode == "balance_pct" and bal <= 0:
        note = "No balance yet — using fixed order size. Connect Kalshi or set a start bankroll to size by %."
    elif max_loss_pct > 0 and bal > 0 and est_contracts < 1:
        note = f"Max-loss budget too small to fund a contract at ~{est_price_cents}c."

    return {
        "mode": mode,
        "balancePct": balance_pct,
        "maxLossPct": max_loss_pct,
        "balanceUsd": bal,
        "estPriceCents": est_price_cents,
        "estContracts": est_contracts,
        "estCostUsd": est_cost,
        "note": note,
    }


def _shard_funding(cfg: dict) -> dict:
    """Where the 15m crypto markets settle their collateral, and whether the
    account actually has any there.

    Kalshi allocates collateral PER EXCHANGE SHARD and the 15m crypto series
    live on their own one, so an account whose cash all sits on the general
    shard is refused with `user_not_found: <uuid>` — a message naming nothing
    the user can act on. A beta user hit exactly that on 2026-08-25. The bot
    page is where they were looking when it happened, so the answer belongs
    here and not only on the portfolio screen.

    Every field is None when unknown. `starved` is True ONLY on an
    affirmative zero, never on a number we could not read.
    """
    series = crypto15m.SERIES[0]["series"] if crypto15m.SERIES else ""
    idx = kalshi_api.shard_for_ticker(series)
    shards = trader.cached_shard_balances()
    here = None
    if shards and idx is not None:
        here = shards.get(int(idx))

    size = max(1, int(cfg.get("crypto15m_order_size", 1)))
    concurrent = max(1, int(cfg.get("crypto15m_max_concurrent",
                                    len(crypto15m.SERIES))))
    # A contract can cost at most 99c, so these are upper bounds rather than
    # estimates — the number a user needs is the one that is definitely
    # enough, not the one that usually is.
    return {
        "index": idx,
        "name": kalshi_api.shard_name(idx) if idx is not None else None,
        "cashUsd": round(here, 2) if here is not None else None,
        "starved": bool(here is not None and here <= 0),
        "known": bool(idx is not None and here is not None),
        "perEntryMaxUsd": round(size * 1.0, 2),
        "allOpenMaxUsd": round(size * concurrent * 1.0, 2),
        # A LIST carrying the index, not a name->amount map: the renderer needs
        # the index to address a transfer, and mapping a display name back to
        # an index in the UI would break the moment Kalshi renames a shard.
        "shards": ([{"index": int(i), "name": kalshi_api.shard_name(i),
                     "cashUsd": round(v, 2)}
                    for i, v in sorted(shards.items())] if shards else []),
        "transferUrl": kalshi_api.web_exchange_indexes_url(trader.get_env()),
    }

async def status(
    cfg: dict, *, authed: bool = False, session_start: Optional[str] = None
) -> dict:
    env = trader.get_env()
    with db.get_db() as conn:
        open_rows = db.get_open_crypto15m(conn, env)
        recent = db.recent_crypto15m(conn, env, limit=40)
        by_strategy = db.crypto15m_strategy_stats(conn, env)
        runner_stats = db.crypto15m_runner_stats(conn, env)
        stats = db.crypto15m_stats(conn, env)
    # Combine each runner's config with its measured P&L (paper + live buckets
    # summed) so the Multi-Run panel can rank strategies as they compete.
    agg: dict[str, dict] = {}
    for s in runner_stats:
        b = agg.setdefault(s["runner_id"], {"n": 0, "wins": 0, "losses": 0, "pnlUsd": 0.0, "openN": 0})
        b["n"] += s["n"]
        b["wins"] += s["wins"]
        b["losses"] += s["losses"]
        b["pnlUsd"] += s["pnl_usd"] or 0.0
        b["openN"] += s["open_n"]
    live_armed = bool(cfg.get("crypto15m_live"))
    live_supported = env == db.LIVE_ENV
    # The same gate run_tick applies, so what the page says is live is what
    # places real orders: feature on, master armed, production, connected.
    engine_live = (bool(cfg.get("crypto15m_enabled")) and live_armed
                   and bool(authed) and live_supported)
    runners_out = []
    for r in _resolve_runners(cfg):
        st = agg.get(r["id"], {})
        live_mode = r["mode"] == "live"
        runners_out.append({
            "id": r["id"], "name": r["name"], "mode": r["mode"],
            "enabled": r["enabled"], "coins": r["coins"],
            # Would this runner's next entry be a REAL order? A runner set to
            # live with the master switch off is waiting, not live.
            "realOrders": bool(r["enabled"] and live_mode and engine_live),
            "n": st.get("n", 0), "wins": st.get("wins", 0), "losses": st.get("losses", 0),
            "pnlUsd": round(st.get("pnlUsd", 0.0), 4), "openN": st.get("openN", 0),
        })
    live_runners = sum(1 for r in runners_out if r["realOrders"])
    tp_target = session_take_profit_target(cfg)
    session_pnl = session_realized_pnl(env, session_start)
    return {
        "enabled": bool(cfg.get("crypto15m_enabled")),
        "blockReasons": dict(_block_reasons),
        "modelCalibration": dict(_CAL_CACHE),
        # True only when some runner would place a REAL order. Armed with a
        # roster of paper runners is not live; neither is a live runner with
        # the master switch off (it places nothing).
        "live": engine_live and live_runners > 0,
        "liveRunners": live_runners,
        "liveArmed": live_armed,
        "liveSupported": live_supported,
        "authed": bool(authed),
        "orderSize": int(cfg.get("crypto15m_order_size", 1)),
        "maxConcurrent": int(cfg.get("crypto15m_max_concurrent", len(crypto15m.SERIES))),
        "takeProfitCents": take_profit_cents(cfg),
        "sessionTakeProfitUsd": tp_target,
        "sessionPnlUsd": session_pnl,
        "takeProfitHalted": bool(tp_target > 0 and session_pnl >= tp_target),
        "sizing": await _sizing_preview(cfg, authed),
        "shardFunding": _shard_funding(cfg),
        "env": env,
        # Paper mode: every runner trades the paper simulation (see run_tick).
        "paperAccount": env == db.PAPER_ENV,
        "stats": stats,
        "byStrategy": by_strategy,
        "runners": runners_out,
        "open": [_pos_to_js(r) for r in open_rows],
        "recent": [_pos_to_js(r) for r in recent],
    }
