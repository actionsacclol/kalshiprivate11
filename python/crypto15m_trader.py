from __future__ import annotations

import asyncio
import json
import logging
import math
import statistics
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Optional

import crypto15m
import db
import kalshi_api
import kalshi_auth
import kalshi_ws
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


def side_prob_from_market(market: Optional[dict], direction: str) -> Optional[float]:
    if not market:
        return None
    yes_bid = crypto15m._price_dollars(market, "yes_bid")
    yes_ask = crypto15m._price_dollars(market, "yes_ask")
    up = crypto15m._mid_up(yes_bid, yes_ask, crypto15m._price_dollars(market, "last_price"))
    return up if direction == "yes" else (1.0 - up)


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
    if side_prob < crypto15m._const(cfg, "exit_threshold"):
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
    locking a winner, the harmless direction.)"""
    bid_c = _paper_side_bid_cents(market, side or "")
    return (bid_c / 100.0) if bid_c is not None else mid_prob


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
        except Exception:
            pass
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

async def _open_entry(
    a: dict, cfg: dict, env: str, balance_usd: float,
    *, runner_id: str = "", paper: bool = False,
) -> Optional[dict]:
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
    direction = direction_for_favorite(side)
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
    }

    if paper:
        # Paper runner: no real order. Rest a dry_run row at the same limit the
        # live path would have placed — _paper_manage_position simulates the
        # fill against live quotes on the next tick (maker: fills when the
        # executable ask reaches the limit; unfilled by close → canceled). All
        # the gating above (sizing, exposure cap, wall-clock guard) already ran
        # identically to live, so paper P&L transfers to a live promotion.
        row.update({"status": "submitted", "dry_run": True})
        with db.get_db() as conn:
            pid = db.insert_crypto15m_position(conn, row)
            logger.info(
                f"[paper] entry {a['asset']} {direction} x{order_size} @ "
                f"{limit_cents}c (runner {runner_id or 'default'})"
            )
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
    except Exception:
        pass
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
    safety rail. Live rows only: paper fills are all-or-nothing."""
    with db.get_db() as conn:
        # _poll_entry may have just written fill progress — read the truth.
        fresh = db.fetch_crypto15m_by_id(conn, pos["id"]) or pos
    filled = int(fresh.get("filled_contracts") or 0)
    kid = fresh.get("kalshi_order_id")
    if filled <= 0 or not kid or fresh.get("dry_run") or fresh.get("resolved"):
        return None
    market = _ws_quote_market(fresh["ticker"])
    if market is None:
        try:
            market = await kalshi_api.fetch_market(fresh["ticker"])
        except Exception:
            return None
    mid = side_prob_from_market(market, fresh["direction"])
    # should_stop_loss gates on status=='filled'; evaluate a view of the filled
    # portion (cost_usd already reflects only the filled contracts — the
    # partial-progress branch of _poll_entry books the parsed fill cost).
    view = {**fresh, "status": "filled"}
    if not should_stop_loss(view, exec_side_prob(market, fresh.get("side"), mid), cfg):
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
        sp = side_prob_from_market(market, direction) or 0.0
        exit_cents = round(sp * 100, 1) - 2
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
    sold = int(parsed.get("filled") or 0)
    remaining = int(parsed.get("remaining") or 0)
    exit_fees = float(parsed.get("fees_usd") or 0.0)
    # Kalshi reports a SELL's taker/maker_fill_cost as the OFFSETTING-leg cost
    # basis (sold*(100-sell_price)), NOT the cash received. Actual cash proceeds =
    # face value (sold contracts * $1) minus that complement. (A BUY's cost_cents
    # IS the cost paid, so the entry path is unaffected — this is exit-only.)
    proceeds = sold - parsed["cost_cents"] / 100.0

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
        except Exception:
            pass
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
            sold_final = int(parsed.get("filled") or 0)
            if sold_final > int(pos.get("exit_filled_contracts") or 0):
                with db.get_db() as conn:
                    db.update_crypto15m_position(
                        conn, pos["id"],
                        exit_filled_contracts=sold_final,
                        proceeds_usd=sold_final - parsed["cost_cents"] / 100.0,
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
        except Exception:
            pass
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
        sold = int(parsed.get("filled") or 0)
        if sold > 0:
            # The cancelled order filled in the race — record/resolve instead of
            # placing a second sell for the same contracts. SELL fill_cost is the
            # offsetting-leg cost; cash proceeds = face value (sold * $1) minus
            # that complement (see _poll_exit).
            proceeds = sold - parsed["cost_cents"] / 100.0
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

_PAPER_FEE_COEFF = {"maker": 0.0175, "taker": 0.07}


def _paper_fee_usd(price_cents: int, contracts: int, style: str) -> float:
    """Estimate the Kalshi fee on a simulated fill, mirroring the backtest's
    fee model (coeff·P·(1−P) per contract). Maker rests cheaper than taker."""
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
    if px is None or px <= 0:
        return None
    return max(0.1, min(99.9, round(px * 100, 1)))  # deci-cent resolution


def _paper_side_bid_cents(market: Optional[dict], side: str) -> Optional[float]:
    """Executable bid in cents to SELL the held side (up→yes bid; down→no bid
    = 1−yes ask)."""
    if not market:
        return None
    yb = crypto15m._price_dollars(market, "yes_bid")
    ya = crypto15m._price_dollars(market, "yes_ask")
    px = yb if side == "up" else ((1.0 - ya) if ya is not None else None)
    if px is None or px <= 0:
        return None
    return max(0.1, min(99.9, round(px * 100, 1)))  # deci-cent resolution


async def _paper_manage_position(pos: dict, cfg: dict, env: str) -> Optional[dict]:
    pid = pos["id"]
    status = pos.get("status")
    direction = pos["direction"]
    side = pos.get("side")
    market = _ws_quote_market(pos["ticker"])
    if market is None:
        try:
            market = await kalshi_api.fetch_market(pos["ticker"])
        except Exception:
            market = None
    close_epoch = crypto15m._parse_close_epoch(pos.get("close_time") or "")
    closed = close_epoch is not None and kalshi_auth.server_now() >= close_epoch

    # Entry still resting: fill when the executable ask reaches our limit.
    if status in ("submitted", "placing"):
        ask_c = _paper_side_ask_cents(market, side)
        if ask_c is not None and ask_c <= int(pos.get("entry_limit_cents") or 0):
            contracts = int(pos.get("target_contracts") or 0)
            if contracts > 0:
                style = (cfg.get("crypto15m_entry_style") or "maker").lower()
                # A resting MAKER buy fills at OUR posted limit — a crossing
                # seller hits our bid at our price — not at the current ask.
                # Booking at ask_c (≤ limit) understated entry cost and biased
                # paper P&L optimistic vs live, so a paper-validated edge could
                # be net-negative live. A TAKER crosses and pays the ask.
                fill_c = ask_c if style == "taker" else int(pos.get("entry_limit_cents") or ask_c)
                cost = contracts * fill_c / 100.0
                fee = _paper_fee_usd(fill_c, contracts, style)
                with db.get_db() as conn:
                    db.update_crypto15m_position(
                        conn, pid, status="filled", filled_contracts=contracts,
                        avg_entry_cents=fill_c, cost_usd=cost, fees_usd=fee,
                    )
                    logger.info(f"[paper] fill {pos['asset']} x{contracts} @ {fill_c}c")
                    return db.fetch_crypto15m_by_id(conn, pid)
        # Unfilled and the window closed (or the maker-cancel lead hit): cancel.
        if closed or _entry_expired(pos, cfg):
            with db.get_db() as conn:
                _mark_resolved(conn, pid, status="canceled", exit_reason="unfilled_expired")
                return db.fetch_crypto15m_by_id(conn, pid)
        return None

    if status == "filled":
        if closed:
            return await _settle_if_closed(pos)
        side_prob = side_prob_from_market(market, direction)
        reason = None
        if should_take_profit(pos, side_prob, cfg):
            reason = "take_profit"
        # Same bid-based stop evaluation as live (exec_side_prob) — paper must
        # not flatter a stop the live engine would have missed, or vice versa.
        elif should_stop_loss(pos, exec_side_prob(market, side, side_prob), cfg):
            reason = "stop_loss"
        if reason:
            bid_c = _paper_side_bid_cents(market, side)
            if bid_c is None:
                return None  # no quote to exit against — retry next tick
            slip = _stop_slippage(cfg) if reason == "stop_loss" else 0
            exit_c = max(1, bid_c - slip)
            filled = int(pos.get("filled_contracts") or 0)
            cost = float(pos.get("cost_usd") or 0.0)
            proceeds = filled * exit_c / 100.0
            fee = _paper_fee_usd(exit_c, filled, "taker")  # exits sweep the book
            pnl = proceeds - cost - float(pos.get("fees_usd") or 0.0) - fee
            with db.get_db() as conn:
                _mark_resolved(
                    conn, pid, status="settled", exit_reason=reason,
                    settlement_usd=proceeds, proceeds_usd=proceeds,
                    exit_filled_contracts=filled, exit_fees_usd=fee, pnl_usd=pnl,
                    outcome_correct=1 if pnl > 0.01 else 0,
                )
                logger.info(f"[paper] {reason} {pos['asset']} pnl=${pnl:+.2f}")
                return db.fetch_crypto15m_by_id(conn, pid)
        return None

    # Any other state (legacy paper 'exiting'/'error') — book settlement once the
    # window closes so it can't sit open forever; otherwise wait.
    if closed:
        return await _settle_if_closed(pos)
    return None


async def _manage_position(pos: dict, cfg: dict, env: str) -> Optional[dict]:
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

    # While the window is still OPEN, settlement is impossible — so stop-loss/
    # take-profit detection can run off the live WS ticker quote instead of a
    # REST fetch_market per position per tick (0.2-0.5s each, and the reason
    # exit reaction was capped at REST cadence). Once close_time passes (or no
    # fresh quote exists) fall back to REST, which also detects settlement.
    market = None
    ws_market = False
    close_epoch = crypto15m._parse_close_epoch(pos.get("close_time") or "")
    if close_epoch is not None and kalshi_auth.server_now() < close_epoch - 2:
        market = _ws_quote_market(pos["ticker"])
        ws_market = market is not None
    if market is None:
        try:
            market = await kalshi_api.fetch_market(pos["ticker"])
        except Exception:
            market = None

    payout = trader._market_yes_payout(market) if (market and not ws_market) else None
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

    side_prob = side_prob_from_market(market, direction)
    if should_take_profit(pos, side_prob, cfg):
        return await _place_exit(pos, market, cfg, reason="take_profit")
    # Stop-loss evaluates on the executable BID, not the mid — see exec_side_prob.
    if should_stop_loss(pos, exec_side_prob(market, pos.get("side"), side_prob), cfg):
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
    updated: list[dict], held: set[str], errored: set[str], stopped: set[str],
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
            if t in errored or t in stopped:
                # errored: entry failed (e.g. exchange paused); stopped: already
                # stopped out of this window once — both die with the window.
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


async def run_tick(
    cfg: dict, *, authed: bool, session_start: Optional[str] = None
) -> list[dict]:
    env = trader.get_env()
    runners = _resolve_runners(cfg)

    with db.get_db() as conn:
        open_positions = db.get_open_crypto15m(conn, env)
        errored_tickers = db.crypto15m_errored_tickers(conn, env)
        stopped_tickers = db.crypto15m_stopped_tickers(conn, env)

    updated: list[dict] = []
    # The snapshot is only needed to OPEN entries and warm the pairs history —
    # skip the network call entirely when the feature is off (management still
    # runs below so open positions are never abandoned).
    feature_on = bool(cfg.get("crypto15m_enabled"))
    assets: dict = {}
    if feature_on:
        snap = await crypto15m.snapshot(cfg)
        assets = {a["asset"]: a for a in snap.get("assets", [])}
        # Keep the pairs engine's rolling ask history warm even before any runner
        # arms, so enabling one doesn't start from a cold baseline.
        _update_pair_hist(assets)

    # Manage EXISTING positions with their OWN runner's config, always — turning
    # a runner (or the feature) off must never abandon an open position.
    for pos in open_positions:
        try:
            row = await _manage_position(pos, _runner_cfg_for(pos, runners, cfg), env)
            if row:
                updated.append(row)
        except Exception as e:
            logger.warning(f"[crypto15m] manage {pos.get('asset')} failed: {e}")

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
    need_balance = any(_runner_needs_balance(r["cfg"]) for r in enabled)
    balance_usd = await _bankroll_usd(cfg, bool(authed)) if need_balance else 0.0

    # A coin already held by ANY runner is off-limits to the rest this tick.
    held = {p["asset"] for p in open_positions}
    for r in enabled:
        try:
            updated.extend(await _run_runner_entries(
                r, env, assets, open_positions, updated, held,
                errored_tickers, stopped_tickers, live_ok, balance_usd,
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
