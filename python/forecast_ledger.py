"""Every AI fair value, kept until the market settles, then scored.

The question this answers is the only one that matters before anybody sizes a
position off a model: *does it beat the price?* Not "is it usually right" — a
model that says 90% on every market priced at 90c is usually right and has no
edge at all. The benchmark is the market's own mid at the moment the forecast
was made, and the score is the Brier score of each against what actually
happened.

Rules this module holds to:

  * The comparison is PAIRED. A forecast is scored against the mid that existed
    when it was made, never a later one — scoring a 2pm forecast against the
    5pm price would hand the market the afternoon's news for free, or take it
    away.
  * A forecast made when there was no two-sided quote has no market to beat.
    Its market Brier is None (invariant 1), it is counted in the AI-only score,
    and it is excluded from the head-to-head rather than compared against an
    invented 50c.
  * One forecast per market per source is scored — the most recent. A user who
    re-runs the analysis five times on one market must not get five correlated
    samples counted as five pieces of evidence.
  * "The AI beat the market" is a claim that needs a sample. Under
    MIN_SCORED the verdict is "too few", and inside two standard errors it is
    "indistinguishable". A scoreboard that crowns a winner after six markets is
    a confident lie with a chart on it.
  * Saying the AI is AHEAD needs more than saying it is behind (AHEAD_SE,
    AHEAD_MIN_SCORED). The verdict is read again after every settlement, for
    every agent, right before real money is switched on; at two standard
    errors and 30 markets a forecaster with exactly the market's skill was
    shown as ahead at some point 11% of the time, and one of twelve such
    agents 82% of the time.
  * The sample is EVENTS, not markets. The strikes of one ladder settle on
    one outcome; their differences are averaged into one.
  * A mid is a price only when the quote is tight (MAX_SPREAD_CENTS). The
    middle of a 2c/40c book is 21c that nobody offered; a forecast made
    there is left out of the head-to-head, and counted as left out.

Outcomes come from Kalshi's public market record, which is always production
(kalshi_api.PUBLIC_BASE) — so a forecast is scored the same way whichever
environment the app happened to be pointed at.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Optional

import db

logger = logging.getLogger("forecast_ledger")

SOURCES = ("panel", "mcp")

# Below this many paired, settled markets the scoreboard declines to say who is
# better. Brier differences on prediction markets are small and noisy; 30 is
# already generous to the reader.
MIN_SCORED = 30
# What "ahead of the market" takes: this many events AND this many standard
# errors. "Behind" keeps two standard errors at MIN_SCORED -- wrongly telling
# someone their AI is behind costs them nothing; wrongly telling them it is
# ahead is the reason they give it real money.
AHEAD_MIN_SCORED = 100
AHEAD_SE = 3.0
BEHIND_SE = 2.0
# The widest bid-ask spread at which the mid still counts as the market's
# forecast. Kalshi's traded markets sit at 1-5c; past 10c the mid is the
# middle of two orders that are not trying to meet.
MAX_SPREAD_CENTS = 10.0

# How many pending tickers one resolver pass will look up. The lookups are
# batched 50 per request, so this is at most a handful of public GETs.
RESOLVE_BATCH = 200


def _f(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _cents_or_none(v: Any) -> Optional[float]:
    """0.1..99.9 or None. 0 and 100 are settled outcomes, not prices.

    It was 1..99, which the terminal dropped when Kalshi began quoting tenths
    of a cent: a market at 99.7c, or a long shot at 0.4c, had "no mid" here
    and its forecasts never met the price. Those are Kalshi's busiest
    near-certain and long-shot markets."""
    x = _f(v)
    if x is None or x < 0.1 or x > 99.9:
        return None
    return x


def _event_of(r: dict) -> str:
    """The event a forecast row belongs to: the one stored with it, else read
    off the ticker. Kalshi names a market <event>-<leg>
    (KXXRPD-26DEC2505-T0.8399), so for a row saved before the event was
    stored, everything before the last dash is the event when there are two
    dashes or more. A ticker with fewer is its own event."""
    ev = str(r.get("event_ticker") or "").strip().upper()
    if ev:
        return ev
    t = str(r.get("ticker") or "").strip().upper()
    return t.rsplit("-", 1)[0] if t.count("-") >= 2 else t


def market_side(r: dict) -> tuple[Optional[float], bool]:
    """(the mid this forecast is scored against or None, left out for a wide
    spread?). No mid stored: (None, False). A mid stored with a bid and an
    ask further apart than MAX_SPREAD_CENTS: (None, True). A mid whose bid or
    ask was not kept (rows from before tenths were stored) is still used: the
    spread is unknown, not wide."""
    mid = _cents_or_none(r.get("market_mid_cents"))
    if mid is None:
        return None, False
    bid = _cents_or_none(r.get("yes_bid_cents"))
    ask = _cents_or_none(r.get("yes_ask_cents"))
    if bid is not None and ask is not None and ask - bid > MAX_SPREAD_CENTS + 1e-9:
        return None, True
    return mid, False


def _title(m: dict) -> str:
    """The market's name with the answer it is about: "Where will oil end?" is
    shared by every range of the event, and "55% yes" to it says nothing."""
    title, answer = str(m.get("title") or ""), str(m.get("yesSubTitle") or "")
    if not answer or answer.lower() in title.lower():
        return title
    return f"{title} {answer}".strip()


def record(*, ticker: str, prob_yes: float, source: str, model: str = "",
           market: Optional[dict] = None, rationale: str = "",
           env: str = "", client: str = "", agent_id: Optional[str] = None) -> int:
    """Store one forecast with the market as it stood at that moment.

    `market` is a terminal MarketSummary row. Its absent fields stay absent:
    a market with no bid has no mid, and the row says so.

    `agent_id` is the user's named agent that made it (mcp source); the
    panel's forecasts belong to no agent. It is what lets a buy cite only a
    forecast ITS OWN agent made, and the scoreboard say which agent is any
    good."""
    if source not in SOURCES:
        raise ValueError(f"source must be one of {SOURCES}")
    p = _f(prob_yes)
    # Tenths of a cent, like the prices. Never 0 or 1: certainty is not a
    # forecast, and its Brier score against any price is not a comparison.
    if p is None or not (0.001 <= p <= 0.999):
        raise ValueError("probability must be between 0.001 and 0.999")
    ticker = (ticker or "").strip().upper()
    if not ticker:
        raise ValueError("ticker required")
    m = market or {}
    if source == "mcp":
        agent_id = str(agent_id or "") or "default"
    else:
        agent_id = None
    with db.get_db() as conn:
        cur = conn.execute(
            """INSERT INTO ai_forecasts
               (kalshi_env, ticker, title, source, model, client, prob_yes,
                market_mid_cents, yes_bid_cents, yes_ask_cents, close_time,
                rationale, agent_id, event_ticker, quote_source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (env or "", ticker, _title(m)[:300], source,
             str(model or "")[:80], str(client or "")[:80], round(p, 4),
             _cents_or_none(m.get("midCents")),
             _cents_or_none(m.get("yesBid")),
             _cents_or_none(m.get("yesAsk")),
             m.get("closeTime"), str(rationale or "")[:2000], agent_id,
             (str(m.get("eventTicker") or "").strip().upper()[:120] or None),
             (str(m.get("quoteSource") or "").strip().lower()[:16] or None)),
        )
        return int(cur.lastrowid)


def get(forecast_id: int) -> Optional[dict]:
    with db.get_db() as conn:
        row = conn.execute(
            "SELECT * FROM ai_forecasts WHERE id=?", (int(forecast_id),)).fetchone()
    return dict(row) if row else None


def outcome_of(market: Optional[dict]) -> Optional[float]:
    """Raw Kalshi market record -> YES payout in 0..1, or None if unsettled.

    Delegates to the trader's reader so the bot, the paper book and this
    scoreboard can never disagree about what a market paid."""
    from trader import _market_yes_payout
    return _market_yes_payout(market)


class _Outcomes(dict):
    """{ticker: payout or None}, plus the event each market belongs to as
    Kalshi's record named it (`events`), for rows saved without one."""
    events: dict


async def fetch_outcomes(tickers: list[str]) -> dict[str, Optional[float]]:
    """{ticker: payout or None}. A ticker Kalshi did not return is omitted —
    'we could not read it' is not 'it has not settled'."""
    import kalshi_api
    out = _Outcomes()
    out.events = {}
    if not tickers:
        return out
    found = await kalshi_api.fetch_markets_by_tickers(tickers) or {}
    for t, m in found.items():
        out[t] = outcome_of(m)
        ev = str((m or {}).get("event_ticker") or "").strip().upper()
        if ev:
            out.events[t] = ev[:120]
    return out


def _pending_tickers(conn, limit: int) -> list[str]:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    # A NULL close time is looked up anyway: better one wasted read than a
    # forecast that can never be scored because the record lacked a date.
    rows = conn.execute(
        """SELECT ticker, MIN(COALESCE(last_checked_at, '')) AS lc
           FROM ai_forecasts
           WHERE outcome IS NULL
             AND (close_time IS NULL OR substr(close_time, 1, 19) <= ?)
           GROUP BY ticker ORDER BY lc ASC LIMIT ?""",
        (now, int(limit)),
    ).fetchall()
    return [r["ticker"] for r in rows]


async def resolve_pending() -> int:
    """Look up settled outcomes for forecasts whose markets have closed.
    Returns how many forecast rows were resolved."""
    with db.get_db() as conn:
        tickers = _pending_tickers(conn, RESOLVE_BATCH)
    if not tickers:
        return 0
    outcomes = await fetch_outcomes(tickers)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    n = 0
    with db.get_db() as conn:
        # Rows saved before the event was stored get it from Kalshi's own
        # record here, settled or not, so one ladder counts once.
        for t, ev in (getattr(outcomes, "events", None) or {}).items():
            conn.execute(
                "UPDATE ai_forecasts SET event_ticker=? WHERE ticker=? "
                "AND (event_ticker IS NULL OR event_ticker='')", (ev, t))
        for t in tickers:
            o = outcomes.get(t)
            if o is None:
                conn.execute(
                    "UPDATE ai_forecasts SET last_checked_at=? "
                    "WHERE ticker=? AND outcome IS NULL", (stamp, t))
                continue
            cur = conn.execute(
                "UPDATE ai_forecasts SET outcome=?, resolved_at=?, last_checked_at=? "
                "WHERE ticker=? AND outcome IS NULL", (o, stamp, stamp, t))
            n += cur.rowcount or 0
    if n:
        logger.info("[forecast] resolved %d forecast(s) across %d market(s)",
                    n, sum(1 for t in tickers if outcomes.get(t) is not None))
    return n


# ── Scoring ─────────────────────────────────────────────────────────────────

def _latest_per_market(rows: list[dict], per_source: bool = True) -> list[dict]:
    seen: dict[tuple, dict] = {}
    for r in rows:   # rows arrive oldest-first, so the last write wins
        seen[(r["source"] if per_source else "", r["ticker"])] = r
    return list(seen.values())


def _verdict(n: int, mean: Optional[float], se: Optional[float]) -> str:
    """`n` is paired EVENTS. The difference is AI minus market, so negative
    means the AI's squared error was smaller."""
    if n < MIN_SCORED or mean is None:
        return "too-few"
    if se is None or mean == 0:
        return "indistinguishable"
    # se == 0 with a nonzero mean is a perfectly CONSISTENT difference, the
    # most decisive case there is — not an undefined one.
    if mean > 0:
        return "market-better" if mean >= BEHIND_SE * se else "indistinguishable"
    # Ahead is the verdict someone acts on with real money, and it is read
    # after every settlement: it takes more events and a wider margin.
    if n >= AHEAD_MIN_SCORED and -mean >= AHEAD_SE * se:
        return "ai-better"
    return "indistinguishable"


def score(rows: list[dict]) -> dict:
    """Score already-resolved, already-deduplicated forecasts. Pure.

    `n` and `brierAi` count every scored forecast. The head-to-head
    (`nPaired`, `brierMarket`, `brierAiPaired`, `diffMean`, `diffSe`,
    `verdict`) counts EVENTS: the legs of one event are averaged first. It
    was per market, and 30 strikes of one ladder -- one real-world outcome,
    30 identical differences -- read as n=30 with a standard error of zero
    and the verdict "ai-better"."""
    ai_sq: list[float] = []
    by_event: dict[str, list[tuple[float, float]]] = {}
    n_markets = n_wide = 0
    for r in rows:
        o = _f(r.get("outcome"))
        p = _f(r.get("prob_yes"))
        if o is None or p is None:
            continue
        a = (p - o) ** 2
        ai_sq.append(a)
        mid, wide = market_side(r)
        if wide:
            n_wide += 1
        if mid is not None:
            m = (mid / 100.0 - o) ** 2
            # A row that names neither event nor ticker stands alone: lumped
            # under "" they would all be one event.
            by_event.setdefault(_event_of(r) or f"\0{n_markets}", []).append((m, a - m))
            n_markets += 1
    mkt_sq = [sum(m for m, _ in legs) / len(legs) for legs in by_event.values()]
    diffs = [sum(d for _, d in legs) / len(legs) for legs in by_event.values()]

    n_pair = len(diffs)
    mean = se = None
    if n_pair:
        mean = sum(diffs) / n_pair
        if n_pair > 1:
            var = sum((d - mean) ** 2 for d in diffs) / (n_pair - 1)
            se = math.sqrt(var / n_pair)
    brier_mkt = (sum(mkt_sq) / len(mkt_sq)) if mkt_sq else None
    brier_ai_paired = (brier_mkt + mean) if (brier_mkt is not None and mean is not None) else None
    skill = None
    if brier_mkt and brier_ai_paired is not None:
        # Brier skill vs the market: >0 means the AI's error was smaller.
        skill = 1.0 - brier_ai_paired / brier_mkt
    return {
        "n": len(ai_sq),
        "nPaired": n_pair,
        # Forecasts behind those events, and forecasts kept out of the
        # head-to-head because the quote was wider than MAX_SPREAD_CENTS.
        "nPairedMarkets": n_markets,
        "nWideSpread": n_wide,
        "brierAi": round(sum(ai_sq) / len(ai_sq), 4) if ai_sq else None,
        "brierAiPaired": round(brier_ai_paired, 4) if brier_ai_paired is not None else None,
        "brierMarket": round(brier_mkt, 4) if brier_mkt is not None else None,
        "skill": round(skill, 4) if skill is not None else None,
        "diffMean": round(mean, 5) if mean is not None else None,
        "diffSe": round(se, 5) if se is not None else None,
        "verdict": _verdict(n_pair, mean, se),
    }


def buckets(rows: list[dict], width: float = 0.1) -> list[dict]:
    """Reliability table: of the times the AI said ~30%, how often was it YES?
    Empty buckets are omitted rather than drawn at zero."""
    out: dict[int, list] = {}
    for r in rows:
        o = _f(r.get("outcome"))
        p = _f(r.get("prob_yes"))
        if o is None or p is None:
            continue
        k = min(int(p / width), int(1 / width) - 1)
        out.setdefault(k, []).append((p, o))
    res = []
    for k in sorted(out):
        pts = out[k]
        res.append({
            "lo": round(k * width, 2), "hi": round((k + 1) * width, 2),
            "n": len(pts),
            "meanForecast": round(sum(p for p, _ in pts) / len(pts), 4),
            "hitRate": round(sum(o for _, o in pts) / len(pts), 4),
        })
    return res


# A forecaster's OPEN calls (unsettled, recent) are what the Council seats
# quote on the market in front of it. Older than this and the price it was
# argued against has moved on; the forecast still counts on the scoreboard.
OPEN_WINDOW_HOURS = 48
OPEN_PER_FORECASTER = 20
MAX_FORECASTERS = 24


def _who(r: dict) -> tuple[str, str, str, Optional[str]]:
    # The named agent is part of who: two of the user's agents driven from the
    # same client and model are two forecasters with two records, and the
    # Agent Hub's Council seats each as itself. Legacy agent rows (no
    # agent_id) are the Default agent's, exactly as _agent_key reads them.
    return (r["source"], (r.get("client") or "").strip(), (r.get("model") or "").strip(),
            _agent_key(r))


def _ts(v: Any) -> Optional[float]:
    """SQLite's datetime('now') text ("2026-10-06 12:00:00", UTC) to epoch."""
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "").replace(" ", "T")[:19])
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc).timestamp()


def by_forecaster(all_rows: list[dict], now: Optional[datetime] = None) -> list[dict]:
    """One row per distinct (source, client, model, named agent): its own
    paired score on its own latest forecast per settled market, plus its open
    calls. Pure.

    The headline score answers "does AI beat the price"; this answers "does
    THIS one" — an agent losing to the market should not be able to hide
    behind one that is winning."""
    now = now or datetime.now(timezone.utc)
    cutoff = now.timestamp() - OPEN_WINDOW_HOURS * 3600
    groups: dict[tuple, list[dict]] = {}
    for r in all_rows:   # oldest first
        groups.setdefault(_who(r), []).append(r)
    out = []
    for (source, client, model, agent_id), rows in groups.items():
        resolved = _latest_per_market([r for r in rows if r.get("outcome") is not None])
        open_by_ticker: dict[str, dict] = {}
        for r in rows:   # the last write per ticker wins
            if r.get("outcome") is not None:
                continue
            ts = _ts(r.get("created_at"))
            if ts is None or ts < cutoff:
                continue
            open_by_ticker[r["ticker"]] = r
        open_rows = sorted(open_by_ticker.values(), key=lambda r: r["id"], reverse=True)
        out.append({
            "source": source, "client": client or None, "model": model or None,
            "agentId": agent_id,
            "total": len(rows),
            "pending": sum(1 for r in rows if r.get("outcome") is None),
            "lastAt": rows[-1].get("created_at"),
            **score(resolved),
            "open": [{
                "ticker": r["ticker"],
                "fairValueCents": round(float(r["prob_yes"]) * 100, 1),
                "marketMidCents": market_side(r)[0],
                "createdAt": r.get("created_at"),
            } for r in open_rows[:OPEN_PER_FORECASTER]],
        })
    out.sort(key=lambda f: f["lastAt"] or "", reverse=True)
    return out[:MAX_FORECASTERS]


def _agent_key(r: dict) -> Optional[str]:
    if r.get("source") != "mcp":
        return None
    return str(r.get("agent_id") or "") or "default"


def by_agent(all_rows: list[dict]) -> list[dict]:
    """One row per named agent (mcp forecasts only): its own paired score on
    its own latest forecast per settled market. Pure.

    The forecaster rows above split by client and model — "Claude Code ·
    opus". This splits by the user's own agents, which is what the user
    compares when deciding which one goes live: two agents on the same model
    with different guides are two records, and one agent driven from two
    clients is one. Every agent is scored only on markets IT forecast."""
    groups: dict[str, list[dict]] = {}
    for r in all_rows:   # oldest first
        k = _agent_key(r)
        if k is not None:
            groups.setdefault(k, []).append(r)
    out = []
    for aid, rows in groups.items():
        resolved = _latest_per_market([r for r in rows if r.get("outcome") is not None])
        out.append({
            "agentId": aid,
            "total": len(rows),
            "pending": sum(1 for r in rows if r.get("outcome") is None),
            "lastAt": rows[-1].get("created_at"),
            **score(resolved),
        })
    out.sort(key=lambda f: f["lastAt"] or "", reverse=True)
    return out


def scoreboard(recent: int = 40) -> dict:
    with db.get_db() as conn:
        all_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM ai_forecasts ORDER BY id ASC").fetchall()]
    resolved = [r for r in all_rows if r.get("outcome") is not None]
    deduped = _latest_per_market(resolved)
    # The headline counts each MARKET once even when both the panel and an
    # agent forecast it; the per-source rows below each count it for
    # themselves.
    overall_rows = _latest_per_market(resolved, per_source=False)

    by_source = []
    for s in SOURCES:
        rows = [r for r in deduped if r["source"] == s]
        by_source.append({"source": s, **score(rows)})

    def _row(r: dict) -> dict:
        o = _f(r.get("outcome"))
        p = _f(r.get("prob_yes"))
        mid, wide = market_side(r)
        return {
            "id": int(r["id"]),
            "createdAt": r.get("created_at"),
            "ticker": r["ticker"],
            "title": r.get("title") or None,
            "source": r["source"],
            "model": r.get("model") or None,
            "client": r.get("client") or None,
            "agentId": _agent_key(r),
            "fairValueCents": round(p * 100, 1) if p is not None else None,
            "marketMidCents": mid,
            # True: there was a quote, but too wide to call its middle a price.
            "wideSpread": wide,
            # book / feed / page, or None when nobody said where it came from.
            "quoteSource": r.get("quote_source") or None,
            "outcome": o,
            "resolvedAt": r.get("resolved_at"),
            "brierAi": round((p - o) ** 2, 4) if (o is not None and p is not None) else None,
            "brierMarket": round((mid / 100 - o) ** 2, 4) if (o is not None and mid is not None) else None,
        }

    return {
        "totalForecasts": len(all_rows),
        "pending": sum(1 for r in all_rows if r.get("outcome") is None),
        "resolved": len(resolved),
        "scoredMarkets": len(overall_rows),
        "minScored": MIN_SCORED,
        "minScoredAhead": AHEAD_MIN_SCORED,
        "maxSpreadCents": MAX_SPREAD_CENTS,
        "overall": score(overall_rows),
        "bySource": by_source,
        "buckets": buckets(overall_rows),
        "byForecaster": by_forecaster(all_rows),
        "byAgent": by_agent(all_rows),
        "recent": [_row(r) for r in reversed(all_rows[-recent:])],
    }
