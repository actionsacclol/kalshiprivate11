"""Replay recorded ticks through the LIVE entry gates.

The old backtest harness reimplemented the gates and drifted (it could not
even express the shipped sniper). This module builds a snapshot-shaped asset
dict from each recorded tick and calls the real ``crypto15m_trader.
should_enter`` — so what the backtest trades is, by construction, what the
live engine would have traded under the same config.

Honesty is part of the contract: orders are priced, filled, cancelled and
exited by the live engine's own functions, but only on recorded ticks (their
measured spacing is reported), and everything is in-sample. Those caveats ship
in the result payload, not a docstring.
"""
from __future__ import annotations

import json
import math
import time
from array import array
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta, timezone
from statistics import NormalDist
from typing import Callable, Optional

import backtest as bt
import capturetrail as ct
import crypto15m
import crypto15m_backfill
import crypto15m_trader
import db as dbmod
import latency
import market_history
import outside_data
import poll_clock
import price_tape
import scanner

# Every field the live gates (built-in modes + rule vocabulary) can read,
# derivable from a recorded tick. Rules referencing anything else fail closed
# (0 trades) — replay detects that and says so instead of returning a silent
# zero.
_DERIVABLE = {
    "hasMarket", "favorite", "favoritePrice", "entryCost", "minsLeft",
    "inWindow", "signal", "modelProb", "edgeNetCents", "settlePrints",
    "upAsk", "downAsk", "yesBid", "yesAsk", "upProb", "downProb",
    "deltaPct", "deltaSignedPct", "sigma1m", "spotUsd", "strikeUsd",
    "macd", "macdSignal", "macdHist", "macdCross", "rsi", "hourUtc",
    "closeTime", "ticker", "asset", "series",
    # trend / VWAP vocabulary
    "vwap1h", "ema12", "sma20", "sma50", "priceVsVwapPct", "ema12VsSma20Pct",
    "ema1VsSma5Pct", "velocity1mPct", "change5mPct", "change15mPct",
    # both asks together, and this coin against the others in its snapshot
    "arbEdgeCents", "peersAgree", "marketBias",
}


def tick_to_asset(row: dict, cfg: dict, close_iso: str) -> dict:
    """Map a crypto15m_ticks row onto the exact snapshot field names the live
    gates read. What was not recorded stays None, so rule evaluation fails
    closed, same as live."""
    up_prob = row.get("up_prob")
    yes_bid, yes_ask = row.get("yes_bid"), row.get("yes_ask")
    no_ask = row.get("no_ask")
    if no_ask is None and yes_bid is not None:
        no_ask = round(1.0 - float(yes_bid), 4)  # single complementary book
    fav = None
    fav_price = None
    if up_prob is not None:
        fav = "up" if float(up_prob) >= 0.5 else "down"
        fav_price = float(up_prob) if fav == "up" else 1.0 - float(up_prob)
    ml = row.get("mins_left")
    in_window = (
        ml is not None
        and 1.0 <= float(ml) <= float(crypto15m._const(cfg, "time_delay_min"))
    )
    hour = weekday = None
    ts = row.get("observed_at") or ""
    try:
        hour = int(ts[11:13])
        weekday = date(int(ts[0:4]), int(ts[5:7]), int(ts[8:10])).weekday()
    except (ValueError, TypeError):
        pass
    entry_cost = None
    if fav == "up":
        entry_cost = yes_ask
    elif fav == "down":
        entry_cost = no_ask
    # Rebuild the built-in favorite signal EXACTLY as the live snapshot does
    # (crypto15m.py signal expression): window + hours + threshold + the
    # entry_max cap + direction-aware min-delta + strict-threshold (the
    # executable ask must itself clear the threshold on a two-sided book).
    # Omitting the last three made replay trade entries live would reject.
    strict = bool(cfg.get("crypto15m_strict_threshold", True))
    two_sided = bool(yes_bid and yes_ask)
    min_dp = crypto15m._const(cfg, "min_delta_pct")
    ds = row.get("delta_signed_pct")
    if min_dp <= 0:
        delta_ok = True
    elif ds is None:
        # No strike yet: no move to measure. Between two minute ends of a
        # downloaded market the coin price is not known at all (paced_rows), and
        # there the check fails: letting it through unmeasured would buy on
        # every look what the same settings refuse at the minute's end.
        delta_ok = not row.get("strike_unknown") and not row.get("between")
    elif fav == "up":
        delta_ok = float(ds) >= min_dp
    else:
        delta_ok = float(ds) <= -min_dp
    signal = bool(
        in_window
        and fav_price is not None
        and fav_price >= crypto15m._const(cfg, "entry_threshold")
        and entry_cost is not None
        and float(entry_cost) <= crypto15m._const(cfg, "entry_max")
        and delta_ok
        and (hour is None or crypto15m.hours_ok(cfg, hour=hour))
        and (not strict or (two_sided and float(entry_cost) >= crypto15m._const(cfg, "entry_threshold")))
    )
    return {
        "asset": row.get("asset"), "ticker": row.get("ticker"),
        "series": f"KX{row.get('asset')}15M", "hasMarket": True,
        "closeTime": close_iso,
        "favorite": fav, "favoritePrice": fav_price, "entryCost": entry_cost,
        "minsLeft": float(ml) if ml is not None else None,
        "inWindow": in_window, "signal": signal, "hourUtc": hour, "weekdayUtc": weekday,
        "modelProb": row.get("model_prob"),
        "edgeNetCents": row.get("edge_net_cents"),
        "settlePrints": int(row.get("settle_prints") or 0),
        "upAsk": yes_ask, "downAsk": no_ask,
        "yesBid": yes_bid, "yesAsk": yes_ask,
        "upProb": up_prob,
        "downProb": (1.0 - float(up_prob)) if up_prob is not None else None,
        "deltaPct": row.get("delta_pct"),
        "deltaSignedPct": row.get("delta_signed_pct"),
        "sigma1m": row.get("sigma1m"),
        "spotUsd": row.get("spot"), "strikeUsd": row.get("strike"),
        "macd": row.get("macd"), "macdSignal": row.get("macd_signal"),
        "macdHist": row.get("macd_hist"), "macdCross": row.get("macd_cross"),
        "rsi": row.get("rsi"),
        # trend / VWAP fields (Turbine strategy vocabulary) — None on rows
        # recorded/backfilled before these existed, so rules fail closed there.
        "vwap1h": row.get("vwap1h"), "ema12": row.get("ema12"),
        "sma20": row.get("sma20"), "sma50": row.get("sma50"),
        "priceVsVwapPct": row.get("price_vs_vwap_pct"),
        "ema12VsSma20Pct": row.get("ema12_vs_sma20_pct"),
        "ema1VsSma5Pct": row.get("ema1_vs_sma5_pct"),
        "velocity1mPct": row.get("velocity1m_pct"),
        "change5mPct": row.get("change5m_pct"),
        "change15mPct": row.get("change15m_pct"),
        "arbEdgeCents": (
            round(100.0 - round(yes_ask * 100.0, 1) - round(no_ask * 100.0, 1), 1)
            if yes_ask and no_ask and cfg.get("crypto15m_arb_detect", True) else None),
        "peersAgree": row.get("peers_agree"), "marketBias": row.get("market_bias"),
        # The coin's futures market and Kalshi's index values as they were
        # read then (None on rows from before 7.0.0; downloaded history holds
        # the fields outside_data marks "history").
        **outside_data.from_row(row),
    }


def _missing_rule_fields(cfg: dict) -> list[str]:
    return sorted(_rule_fields(cfg) - _DERIVABLE)


def _rule_fields(cfg: dict) -> set[str]:
    if not cfg.get("crypto15m_use_rules"):
        return set()
    return {str(c.get("field")) for key in ("crypto15m_rules", "crypto15m_rules_no")
            for c in (cfg.get(key) or [])}


# ───────── reading what was recorded ────────────────────────────────────────

# Only what tick_to_asset and the replay read: a 60-day table is over a million
# rows, and t.* made every one of them carry columns nobody looked at.
_TICK_COLS = (
    "ticker", "asset", "observed_at", "observed_ms", "mins_left", "yes_bid",
    "yes_ask", "no_ask", "up_prob", "spot", "strike", "strike_source", "delta_pct",
    "delta_signed_pct", "sigma1m", "model_prob", "edge_net_cents",
    "settle_prints", "macd", "macd_signal", "macd_hist", "macd_cross", "rsi",
    "vwap1h", "ema12", "sma20", "sma50", "price_vs_vwap_pct",
    "ema12_vs_sma20_pct", "ema1_vs_sma5_pct", "velocity1m_pct", "change5m_pct",
    "change15m_pct", "ext",
)
_STRIKE_FIELDS = ("strike", "delta_pct", "delta_signed_pct", "model_prob", "edge_net_cents")
_CHUNK = 112      # markets read at a time: four hours of all seven coins

_COIN_ORDER = {a: i for i, a in enumerate(crypto15m.ALL_ASSETS)}
# Fields that compare one coin with the others, so they need the whole snapshot.
_CROSS_FIELDS = {"peersAgree", "marketBias"}


def _settled_markets(env: str, since_days: int, assets=None) -> list[dict]:
    """Markets with a known result, in the order they closed."""
    where, args = "", [env]
    if assets is not None:
        assets = list(assets)
        where = f" AND asset IN ({','.join('?' * len(assets))})"
        args += assets
    with dbmod.get_db() as conn:
        rows = [dict(r) for r in conn.execute(
            f"""SELECT ticker, up_won, close_time, strike, observed_at
                FROM crypto15m_signals
                WHERE resolved = 1 AND up_won IS NOT NULL AND kalshi_env = ?{where}""", args)]
    for r in rows:
        r["close"] = (crypto15m._parse_close_epoch(r["close_time"] or "")
                      or _epoch(r["observed_at"]) or 0.0)
    oldest = time.time() - since_days * 86400.0
    return sorted((r for r in rows if r["close"] >= oldest),
                  key=lambda r: (r["close"], r["ticker"]))


def _read_ticks(env: str, since_days: int, markets: list[dict]) -> dict[str, list[dict]]:
    by_ticker = {m["ticker"]: m for m in markets}
    out: dict[str, list[dict]] = {}
    with dbmod.get_db() as conn:
        for r in conn.execute(
                f"""SELECT {', '.join(_TICK_COLS)} FROM crypto15m_ticks
                    WHERE ticker IN ({','.join('?' * len(by_ticker))})
                      AND kalshi_env = ? AND observed_at >= datetime('now', ?)
                    ORDER BY ticker, observed_at""",
                (*by_ticker, env, f"-{int(since_days)} days")):
            t = dict(r)
            out.setdefault(t["ticker"], []).append(_label(t, by_ticker[t["ticker"]]))
    return out


def _label(t: dict, market: dict) -> dict:
    """Attach the market's result. A tick whose strike is not the market's own
    was taken before Kalshi published one: the app put its spot price there, so
    everything worked out from it is unknown."""
    t["up_won"], t["sig_close"] = market["up_won"], market["close_time"]
    t["sig_strike"] = real = market["strike"]
    if t.get("strike_source") == "open" or (
            real and t.get("strike") and not math.isclose(t["strike"], real, rel_tol=1e-9)):
        t.update(dict.fromkeys(_STRIKE_FIELDS), strike_unknown=True)
    return t


def _chunks(markets: list[dict], size: int):
    """Split without ever separating coins that close together."""
    part: list[dict] = []
    for m in markets:
        if len(part) >= size and m["close"] != part[-1]["close"]:
            yield part
            part = []
        part.append(m)
    if part:
        yield part


def load_windows(env: str, since_days: int, assets=None) -> dict[str, list[dict]]:
    """Recorded ticks with their settled outcome, grouped by market. Everything
    at once, for callers that replay many strategies over it (the Coin
    Optimizer); replay() streams instead. `assets` limits it to those coins, and
    then the fields that compare coins stay unknown."""
    by_window: dict[str, list[dict]] = {}
    for part in _chunks(_settled_markets(env, since_days, assets), _CHUNK):
        ticks = _read_ticks(env, since_days, part)
        if assets is None:
            _stamp_cross_fields(_snapshots(ticks))
        by_window.update(ticks)
    return by_window


def _with_decisions(by_window: dict[str, list[dict]]) -> int:
    """Swap in the engine's own decision snapshots where they were recorded:
    they are seconds apart, the ticks about 25s. Ticks only stay where no
    decision was saved nearby. Returns how many markets had them."""
    n = 0
    for ticker, ticks in by_window.items():
        rows = price_tape.load_decisions(ticker)
        if not rows:
            continue
        n += 1
        first = ticks[0]
        market = {"up_won": first["up_won"], "close_time": first["sig_close"],
                  "strike": first["sig_strike"]}
        rows = [_label({**r, "ticker": ticker}, market) for r in rows]
        times = [e for r in rows if (e := _row_epoch(r)) is not None]
        for t in ticks:
            at = _row_epoch(t)
            i = bisect_left(times, at) if at is not None else 0
            if at is not None and not any(abs(at - x) <= 15.0 for x in times[max(0, i - 1):i + 1]):
                rows.append(t)
        by_window[ticker] = sorted(rows, key=lambda r: _row_epoch(r) or 0.0)
    _with_outside(by_window)
    return n


def _with_outside(by_window: dict[str, list[dict]]) -> None:
    """Recorded rows get the outside fields that downloaded history holds and
    the row was recorded without (outside_data.with_known): the futures read
    runs only while the 15m prices are in use, and a recording older than a
    field has none of it. Live and history work such a field out the same
    way, so this is the value live would have shown. What a row recorded
    itself always wins."""
    at = [e for rows in by_window.values() for r in (rows[:1] + rows[-1:])
          if (e := _row_epoch(r)) is not None]
    assets = {t: a for t, rows in by_window.items()
              if (a := next((r["asset"] for r in rows if r.get("asset")), None))}
    if not at or not assets:
        return
    known = outside_data.history(set(assets.values()), min(at), max(at))
    if not known:
        return
    for ticker, rows in by_window.items():
        asset = assets.get(ticker)
        for r in rows if asset else ():
            if (e := _row_epoch(r)) is not None:
                outside_data.with_known(r, known.at(asset, e))


def _epoch(ts) -> Optional[float]:
    try:
        # fromisoformat, not strptime: this runs per tick, per strategy, and
        # the Coin Optimizer replays ~170 strategies.
        return datetime.fromisoformat(str(ts)[:19]).replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _row_epoch(t: dict) -> Optional[float]:
    ms = t.get("observed_ms")
    return float(ms) / 1000.0 if ms else _epoch(t.get("observed_at"))


def _snapshots(by_window: dict[str, list[dict]]) -> list[tuple[float, list[tuple[str, dict]]]]:
    """All rows in time order, put back into the snapshots they were taken in:
    [(time, [(ticker, row), ...])], coins in the engine's own order. When several
    qualify at once that order decides who gets the last free slot."""
    rows = [(e, bool(t.get("observed_ms")), ticker, t)
            for ticker, ticks in by_window.items() for t in ticks
            if (e := _row_epoch(t)) is not None]
    rows.sort(key=lambda r: r[0])
    out: list[tuple[float, list[tuple[str, dict]]]] = []
    group: list[tuple] = []

    def _done() -> None:
        group.sort(key=lambda r: _COIN_ORDER.get(r[3].get("asset"), 99))
        out.append((max(r[0] for r in group), [(r[2], r[3]) for r in group]))

    for r in rows:
        if group:
            start = group[0]
            # Older rows only know the second they were written in, and one
            # snapshot's rows can straddle two of them.
            together = (r[0] == start[0] if r[1] and start[1]
                        else r[0] - start[0] <= 2.0 and not r[1] and not start[1])
            if not together or any(r[2] == g[2] for g in group):
                _done()
                group = []
        group.append(r)
    if group:
        _done()
    return out


def _stamp_cross_fields(snaps: list[tuple[float, list[tuple[str, dict]]]]) -> None:
    """peersAgree and marketBias, worked out by the live function. Left unknown
    when a coin is missing: live would have counted it."""
    for now, rows in snaps:
        if len({t.get("asset") for _k, t in rows}) < len(crypto15m.ALL_ASSETS):
            continue
        view = [{"hasMarket": True, "favorite": None if t.get("up_prob") is None
                 else ("up" if t["up_prob"] >= 0.5 else "down")} for _k, t in rows]
        crypto15m._apply_cross_asset(view, now)
        for (_k, t), v in zip(rows, view):
            t["peers_agree"], t["market_bias"] = v["peersAgree"], v["marketBias"]


# ───────── the simulation ───────────────────────────────────────────────────

_MAKER_FEE_COEFF = crypto15m_trader._PAPER_FEE_COEFF["maker"]
# Kalshi publishes a result some time after the close. Until then the live bot
# still holds the position, and the coin's slot with it.
SETTLE_LAG_SEC = 60.0


def _side_ask(asset: dict, side: str) -> Optional[float]:
    a = asset.get("upAsk") if side == "up" else asset.get("downAsk")
    return float(a) if a is not None and 0.0 < float(a) < 1.0 else None


def _exit_marks(t: dict, side: str) -> tuple[Optional[float], Optional[float]]:
    """(take-profit mark, stop mark) of a held `side` on this tick: the live
    engine's own rule (crypto15m_trader.exit_marks), so a side nobody quotes is
    never averaged in as a price. A tick saved without its bid and ask (old
    recordings) has only its middle, and is judged on that as it always was."""
    if t.get("yes_bid") is None and t.get("yes_ask") is None:
        up = t.get("up_prob")
        mid = None if up is None else (float(up) if side == "up" else 1.0 - float(up))
        return mid, mid
    return crypto15m_trader.exit_marks(
        {"yes_bid_dollars": t.get("yes_bid") or 0.0, "yes_ask_dollars": t.get("yes_ask") or 0.0},
        "yes" if side == "up" else "no")


def _exit_reason(t: dict, pos: dict, cfg: dict) -> Optional[str]:
    """Would the live engine close `pos` on this tick? Same functions, same
    order: take-profit on the middle of the prices somebody quotes, stop on the
    bid a sale would get (our side's lowest ask when nobody bids)."""
    tp_mark, stop_mark = _exit_marks(t, pos["side"])
    if crypto15m_trader.should_take_profit(pos, tp_mark, cfg):
        return "take_profit"
    if crypto15m_trader.should_stop_loss(pos, stop_mark, cfg):
        return "stop_loss"
    return None


# A tape fed by snapshots or the ticker writes an unchanged price again after
# 10 s (price_tape._REPEAT_MS). A last row older than this, next to a snapshot
# row, means the tape missed what the snapshot saw.
_BEHIND_SEC = 12.0
# This long without any recorded price while contracts are held, and a stop or
# take-profit in between could not be seen.
_DARK_SEC = 90.0


def _behind(tape, at: float, close: Optional[float] = None) -> bool:
    """Is the tape's price at `at` older than a snapshot row taken at `at`?
    The tape is written up to a minute late and loses that minute when the app
    is killed, while snapshot rows are saved at once. The orders decided on
    those rows were filled at the tape's price from before the move: 19c too
    cheap in one recorded case, always in favour of whoever follows the price.

    A row of the live order book may be older than _BEHIND_SEC and still right:
    a quiet book is written again only every 10 to 25 s. There the tape is
    behind when no row follows in time (price_tape.Tape.book_hole_at), which is
    what a lost minute looks like. `close`: when the market closed; without it
    the last rows of a tape count as such a hole."""
    seen = tape.quote_source_at(at, math.inf)
    if seen is None:
        return False
    when, what = seen
    if at - when <= _BEHIND_SEC:
        return False
    return what != "book" or tape.book_hole_at(at, close)


def tape_kind(tape, at: Optional[float] = None) -> Optional[str]:
    """What an order's fills and exits rest on, by what its tape really holds,
    under the name it is counted by in `fills`. Every tape with a price in it
    used to count as 'the detailed price recording', and in Paper that was one
    list price every 25 s with no sizes.
      taped      the live order book, to the millisecond;
      snapshots  order book readings a few seconds apart, with sizes;
      late       old Paper snapshots of Kalshi's market list, about 25 s behind;
      printed    only Kalshi's list of trades;
      traded     downloaded minute candles with the market's own list of
                 trades laid over them (TradedPath), for an order sent at
                 `at` or later than where that list is whole;
      history    downloaded minute candles alone (not counted: a history run's
                 other orders are these);
      None       no tape at all, only the snapshot rows.
    `at`: when the order was sent. Without it a TradedPath counts as traded."""
    if tape is None:
        return None
    if tape.source == "history":
        since = getattr(tape, "trades_from", None)
        return "traded" if since is not None and (at is None or at >= since) else "history"
    if not tape.end:
        return "printed"
    if tape.has_book:
        return "taped"
    return "late" if price_tape.late_snapshots(tape) else "snapshots"


class LookClock:
    """When a bot that looks once every `poll_sec` is due, for a replay that is
    fed recorded snapshots. The app's screens and other engines save snapshots
    too, so there can be several inside one pass; the bot acts on one.

    `due(now)` is asked for every snapshot in time order and says yes for the
    first one at or after the next look, which then moves on by one pass. So
    with snapshots closer together than a pass the looks are one pass apart on
    average, whatever the spacing (a fixed minimum gap looked every 6 s at
    snapshots 3 s apart, with a pass of 4 s). Snapshots a pass or more apart are
    all looked at.

    The bot's own passes come a little early as often as late. A snapshot up to
    a tenth of a pass early is looked at too, when none was passed over since
    the last look: that is such a pass, and the clock goes on from it. So
    snapshots between 0.9 and 1 pass apart are all looked at as well."""

    __slots__ = ("poll", "next", "last", "passed")

    def __init__(self, poll_sec: float) -> None:
        self.poll = max(0.0, float(poll_sec))
        self.next = self.last = -math.inf
        self.passed = False                # a snapshot was passed over since the last look

    def due(self, now: float) -> bool:
        if now < self.next:
            if self.passed or now - self.last < 0.9 * self.poll:
                self.passed = True
                return False
            self.next = now                # the bot's own pass, a little early
        self.next += self.poll
        if self.next <= now:               # a whole pass or more went by unseen
            self.next = now + self.poll
        self.last, self.passed = now, False
        return True


class _Replay:
    """One strategy over recorded snapshots, fed in time order (see
    replay_windows for the rules). Holds only the markets that are open, so a
    long history can be streamed through it."""

    def __init__(self, cfg: dict, *, assume_filled: bool = False,
                 tape_of: Optional[Callable] = None, delay: float = 0.0) -> None:
        self.cfg, self.assume_filled = cfg, assume_filled
        self.tape_of, self.delay = tape_of, delay
        self.contracts = max(1, int(cfg.get("crypto15m_order_size") or 1))
        self.slip = crypto15m_trader._stop_slippage(cfg) / 100.0
        self.cancel_lead = max(0.0, float(cfg.get("crypto15m_maker_cancel_min", 0.0) or 0.0)) * 60.0
        self.poll = max(1.0, poll_clock.interval_sec(cfg))
        self.exit_poll = poll_clock.exit_sec(cfg)
        # taped / snapshots / late / printed / traded: see tape_kind. noSize: orders for
        # more than one contract filled with no record of how many were on
        # offer. noTrades: orders on snapshots that no list of trades covers.
        # noTape: orders in markets with no tape at all (see tapeless_caveat).
        self.st = {"orders": 0, "unfilled": 0, "stopLoss": 0, "takeProfit": 0,
                   "blind": 0, "taped": 0, "printed": 0, "traded": 0, "partial": 0,
                   "exitUnknown": 0, "exitMissed": 0,
                   "snapshots": 0, "late": 0, "noSize": 0, "noTrades": 0, "noTape": 0}
        self.biggest = 0                    # largest order counted in noSize
        self.snap_gaps: list[float] = []    # seconds between snapshots, per such order
        self.queued = False                 # an order met a tape with sizes or trades
        self.clock: Optional[float] = None  # the snapshot being played
        self.trades: list[dict] = []
        self.meta: dict[str, dict] = {}
        self.live: dict[str, dict] = {}     # ticker -> resting order or open position
        self.busy: dict[str, float] = {}    # coin -> when its slot is free again
        self.exited: set[str] = set()
        self.pace = LookClock(self.poll)    # when the next entry look is due
        self.looked = -math.inf             # the last snapshot looked at for entries
        # Outside the entry window only custom rules can buy. Knowing that before
        # building a row's snapshot halves the time of a long backtest.
        self.window = (None if cfg.get("crypto15m_use_rules")
                       else crypto15m._const(cfg, "time_delay_min"))

    def feed(self, by_window: dict[str, list[dict]], snaps: list, asset_of: Callable) -> None:
        for ticker, ticks in by_window.items():
            # Honor the per-asset Trade toggles: live entries are filtered by
            # asset_enabled in run_tick, so a "My current settings" replay must
            # skip disabled assets too (they don't count as scanned either).
            if not crypto15m.asset_enabled(self.cfg, str(ticks[0].get("asset") or "")):
                continue
            stamped = [(e, t) for t in ticks if (e := _row_epoch(t)) is not None]
            if not stamped:
                continue
            close_iso = str(ticks[0].get("sig_close") or "")
            close = crypto15m._parse_close_epoch(close_iso)
            if close is None:
                close = stamped[-1][0] + float(stamped[-1][1].get("mins_left") or 0.0) * 60.0
            self.meta[ticker] = {"up_won": int(ticks[0].get("up_won") or 0),
                                 "close_iso": close_iso, "close": close,
                                 "last": stamped[-1][0]}
        for now, rows in snaps:
            rows = [(k, t) for k, t in rows if k in self.meta and now < self.meta[k]["close"]]
            # Every open market first, not just this one: a slot freed between two
            # ticks is a slot the live engine could use on this one.
            self._catch_up(now)
            if not rows:
                continue
            for ticker, t in rows:
                if ticker in self.live:
                    self._on_tick(ticker, t, now, asset_of)
            # The app's screens refresh prices too; the engine decides at its own
            # pace, once a pass (LookClock).
            if not self.pace.due(now):
                continue
            self.looked = now
            for ticker, t in rows:
                self._maybe_enter(ticker, t, now, asset_of)

    def finish(self) -> None:
        self._catch_up(math.inf)

    def _catch_up(self, now: float) -> None:
        if now < math.inf:
            self.clock = now
        for k in list(self.live):
            self._advance(k, now)
        for k, pos in list(self.live.items()):
            if self.meta[k]["close"] <= now:
                self._close_out(k)
            elif pos["status"] == "resting" and pos["expires"] <= now:
                del self.live[k]           # cancelled; the gate may order again
                self.st["unfilled"] += 1
                self.busy[pos["asset"]] = pos["expires"] + self.poll

    # ── entries ──

    def _maybe_enter(self, ticker: str, t: dict, now: float, asset_of: Callable) -> None:
        close, coin, cfg = self.meta[ticker]["close"], t.get("asset"), self.cfg
        if ticker in self.exited or close - now < 10.0:   # same order-time guard as _open_entry
            return
        left = t.get("mins_left")
        if self.window is not None and (left is None or float(left) > self.window):
            return
        self.busy = {a: until for a, until in self.busy.items() if until > now}
        if coin in self.busy or any(p["asset"] == coin for p in self.live.values()):
            return
        asset = asset_of(ticker, t)
        try:
            ok, _why = crypto15m_trader.should_enter(
                asset, cfg, has_open=False, open_count=len(self.live) + len(self.busy))
            plan = crypto15m_trader.plan_entry(asset, cfg) if ok else None
        except Exception:
            plan = None
        if plan is None:
            return
        self.st["orders"] += 1
        expires = close - self.cancel_lead
        if plan["mode"] == "model" and not cfg.get("crypto15m_use_rules"):
            expires = min(expires, now + crypto15m_trader._PAIR_ENTRY_TTL_SEC)
        tape = self.tape_of(ticker) if self.tape_of is not None else None
        kind = tape_kind(tape, now)
        if kind in self.st:
            self.st[kind] += 1
        self.st["noTape"] += tape is None
        if tape is not None:
            since = tape.prints_from_ms
            traded = since is not None and now * 1000.0 >= since
            if kind in ("snapshots", "late"):
                self.snap_gaps.append(tape.spacing_sec or 0.0)
                self.st["noTrades"] += not traded
            self.queued = self.queued or traded or tape.has_sizes
        order = {"tape": tape, "seen": now + self.delay, "ticker": ticker, "asset": coin,
                 "side": plan["side"], "status": "resting", "contracts": self.contracts,
                 "limit": plan["limit_cents"] / 100.0,
                 "expires": expires, "minsLeft": asset["minsLeft"],
                 "kind": kind,          # what it was counted as (see _off_tape)
                 "unsized": False}      # asks to be counted in noSize (see _unsized)
        self._send(order, _side_ask(asset, plan["side"]), now, t.get("observed_at"))

    def _send(self, order: dict, ask: Optional[float], now: float, stamp) -> None:
        """An order decided on at `now` meets the market. It buys what is on offer
        within its limit, and the rest of it waits there."""
        tape, side, arrives, taken = order["tape"], order["side"], order["seen"], None
        order.setdefault("priced", arrives)
        answers = False                 # the tape has a price for this moment
        if tape is not None:
            # The price it meets on arrival. It may have run past the limit, and
            # then the order rests instead of filling.
            b, a = tape.quote_at(arrives)
            met = a if side == "up" else (None if b is None else 1.0 - b)
            if (self.clock is not None and abs(arrives - self.delay - self.clock) < 1e-6
                    and _behind(tape, self.clock, self.meta[order["ticker"]]["close"])):
                # Decided on the snapshot being played, and the tape has nothing
                # as new: the snapshot's own price stands, with no size known.
                if met is not None:
                    taken = (met, math.inf)     # the tape's old offer is not there to rest against
            elif b is not None or a is not None:
                ask, answers = met, True
        if ask is not None and ask <= order["limit"] + 1e-9:
            offered = tape.offered(arrives, side) if answers else None
            n = order["contracts"] if offered is None else min(order["contracts"], offered)
            if n > 0:
                if tape is not None and not answers:
                    self._off_tape(order)       # bought at the snapshot's price
                elif offered is None:
                    self._unsized(order)
                order, taken = self._fill(order, stamp, ask, bt.DEFAULT_FEE_COEFF, n), (ask, n)
        if order["status"] == "filled":
            order["seen"] = now
        elif self.assume_filled:
            order = self._fill(order, stamp, order["limit"], _MAKER_FEE_COEFF)
        elif tape is not None:
            order["look"] = arrives + self.poll
            order["queue"] = tape.rest(side, order["limit"], order["contracts"] - order.get("got", 0),
                                       arrives, taken)
        self.live[order["ticker"]] = order

    def _fill(self, o: dict, at, cost: float, coeff: float, n: Optional[int] = None) -> dict:
        """`n` more contracts bought at `cost`; all that are missing by default."""
        n = n or o["contracts"] - o.get("got", 0)
        got = o.get("got", 0) + n
        spent = o.get("cost_usd", 0.0) + cost * n
        fees = o.get("fees", 0.0) + bt.kalshi_fee_per_contract(cost, coeff, n) * n
        return {**o, "status": "filled" if got >= o["contracts"] else "resting",
                "cost": spent / got, "fee": fees / got, "fees": fees, "got": got,
                "at": o.get("at") or at,
                # the field names should_stop_loss / should_take_profit read
                "filled_contracts": got, "cost_usd": spent}

    def _keep(self, pos: dict) -> None:
        """The rest of the order was cancelled: what it bought is the position."""
        pos.update(status="filled", contracts=pos["got"])
        self.st["partial"] += 1

    def _unsized(self, order: dict, off_tape: bool = False) -> None:
        """More than one contract, given with no record of how many were on
        offer: all of them at one price is an assumption. Only orders that ask
        for it are counted here (the built-in entries). The script test counts
        its own orders when they are sent, by their tape: one whose tape has
        sizes was not counted there, so it is counted here when a snapshot row
        fills it after all (`off_tape`)."""
        if order["contracts"] <= 1 or order.get("unsized"):
            return
        tape = order.get("tape")
        if order.get("unsized") is False or (off_tape and tape is not None and tape.has_sizes):
            order["unsized"] = True
            self.st["noSize"] += 1
            self.biggest = max(self.biggest, order["contracts"])

    def _off_tape(self, order: dict) -> None:
        """A snapshot row filled or sold this order, because its tape had no
        price for that moment. Its size was not on that row, and it was not
        tested on the live order book: it used to stay counted as "taped", and
        now falls to the orders with only snapshots behind them."""
        self._unsized(order, off_tape=True)
        kind = order["kind"] if "kind" in order else tape_kind(order.get("tape"))
        if kind == "taped" and not order.get("offTape") and self.st["taped"] > 0:
            self.st["taped"] -= 1
        order["offTape"] = True

    @staticmethod
    def _priced(pos: dict, at: float) -> None:
        """A price was recorded at `at`. Keeps the longest stretch without one
        while contracts were held (see _DARK_SEC)."""
        last = pos.get("priced")
        if last is not None and at <= last:
            return
        if last is not None and pos.get("got"):
            pos["dark"] = max(pos.get("dark", 0.0), at - last)
        pos["priced"] = at

    # ── orders and positions ──

    def _on_tick(self, ticker: str, t: dict, now: float, asset_of: Callable) -> None:
        """What a recorded snapshot shows, for markets the tape cannot answer for."""
        pos = self.live[ticker]
        self._priced(pos, now)
        tape = pos["tape"]
        # A tape that is behind this row cannot answer for it (see _behind).
        if (tape is not None and tape.quote_at(now) != (None, None)
                and not _behind(tape, now, self.meta[ticker]["close"])):
            return
        if pos["status"] == "resting":
            ask = _side_ask(asset_of(ticker, t), pos["side"])
            if ask is not None and ask <= pos["limit"] + 1e-9:
                self._off_tape(pos)
                self.live[ticker] = self._fill(pos, t.get("observed_at"), pos["limit"], _MAKER_FEE_COEFF)
        elif pos["status"] == "exiting":
            bid = _held_bid(t, pos["side"])
            if bid is not None:
                self._off_tape(pos)
            if bid is not None and bid >= pos["ask"]:
                self._sold(pos, pos["ask"], now, _MAKER_FEE_COEFF)   # it was resting there
            elif bid is not None:
                self._sold(pos, max(0.01, bid - self.slip), now)
        else:
            self._try_exit(pos, t, now, on_row=True)

    def _advance(self, ticker: str, now: float) -> None:
        """Play the recorded tape for an order or position up to `now`."""
        pos = self.live[ticker]
        tape, now = pos["tape"], min(now, self.meta[ticker]["close"])
        if tape is None:
            return
        if pos["status"] == "resting":
            pos = self.live[ticker] = self._wait(pos, min(now, pos["expires"]))
            if pos["status"] == "resting":
                if not pos.get("got") or now < pos["expires"]:
                    return
                self._keep(pos)
            elif pos["status"] == "exiting" and self._sell_arrives(pos, pos["seen"]):
                return
        while pos["seen"] + self.exit_poll <= now:
            at = pos["seen"] = pos["seen"] + self.exit_poll
            if pos["status"] == "exiting":
                if self._chase(pos, at):
                    return
                continue
            t = self._read(tape, at)
            if t is not None:
                self._priced(pos, at)
                if self._try_exit(pos, t, at):
                    return

    @staticmethod
    def _read(tape, at: float) -> Optional[dict]:
        """What the engine goes by at `at`: a ticker about a second behind. It
        still trades against what the market really was."""
        bid, ask = tape.decision_quote_at(at)
        if bid is None and ask is None:
            bid, ask = tape.quote_at(at)
        if bid is None and ask is None:
            return None
        return {"yes_bid": bid, "yes_ask": ask,
                "up_prob": (bid + ask) / 2 if bid and ask else (bid or ask)}

    def _wait(self, pos: dict, upto: float) -> dict:
        """A resting order up to `upto`: filled, still waiting, or, when the part
        it already bought hit the stop, on its way out."""
        while pos["status"] == "resting":
            end = min(upto, pos["look"]) if pos.get("got") else upto
            hit = pos["queue"].next(end)
            if hit is not None:
                at, n = hit
                stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                if not pos.get("got"):
                    pos["look"] = at + self.exit_poll
                    pos["priced"] = at        # held from here on, and the fill is a price
                else:
                    self._priced(pos, at)
                if (n > 1 and n >= pos["contracts"] - pos.get("got", 0)
                        and pos["tape"].offered(at, pos["side"]) is None):
                    self._unsized(pos)        # given all that was missing, size unseen
                pos = self._fill(pos, stamp, pos["limit"], _MAKER_FEE_COEFF, n)
                pos["seen"] = max(pos["seen"], at)
                continue
            pos["seen"] = max(pos["seen"], end)
            if not pos.get("got") or end < pos["look"]:
                break
            pos["look"] += self.exit_poll
            # Live guards a half-filled order with the stop only (_protect_partial_entry).
            t = self._read(pos["tape"], end)
            if t is not None:
                self._priced(pos, end)
            bid = None if t is None else _held_bid(t, pos["side"])
            if bid is not None and crypto15m_trader.should_stop_loss(
                    {**pos, "status": "filled"}, bid, self.cfg):
                self._keep(pos)
                self._ask(pos, t, end, "stop_loss")
        return pos

    def _try_exit(self, pos: dict, t: dict, at: float, on_row: bool = False) -> bool:
        """Sell if the live rules say so. True once it is sold. `on_row`: `t` is a
        snapshot row the tape could not answer for, so it is sold on the row."""
        reason = _exit_reason(t, pos, self.cfg)
        if reason is None:
            return False
        bid = _held_bid(t, pos["side"])
        if pos["tape"] is None or on_row or pos["tape"].quote_at(at) == (None, None):
            if bid is None:
                return False
            pos["reason"] = reason
            self._off_tape(pos)
            return self._sold(pos, max(0.01, bid - (self.slip if reason == "stop_loss" else 0.0)), at)
        self._ask(pos, t, at, reason)
        return self._sell_arrives(pos, at)

    def _ask(self, pos: dict, t: dict, at: float, reason: str) -> None:
        """The same price _place_exit asks: the best buyer less the slippage, or
        with no buyer 2c under the mark the exit was judged on (our side's
        lowest ask when nobody bids for it)."""
        slip = self.slip if reason == "stop_loss" else 0.0
        best = _bid_at(pos["tape"], pos["side"], at)
        if best is None:
            tp_mark, stop_mark = _exit_marks(t, pos["side"])
            mark = tp_mark if tp_mark is not None else stop_mark
            if mark is None:               # never reached through _exit_reason
                up = float(t["up_prob"])
                mark = up if pos["side"] == "up" else 1.0 - up
            best = mark - 0.02
        pos.update(status="exiting", reason=reason, ask=_sell_limit(best - slip))

    def _sell_arrives(self, pos: dict, sent: float) -> bool:
        """The exit order meets the market `delay` after it was sent."""
        at, tape = sent + self.delay, pos["tape"]
        if tape.quote_at(at) == (None, None):
            self.st["exitUnknown"] += 1
            return self._sold(pos, pos["ask"], sent)
        bid, left = _bid_at(tape, pos["side"], at), pos.get("left", pos["contracts"])
        buyer = "down" if pos["side"] == "up" else "up"      # of the other side, as Kalshi books it
        eaten = pos.get("eaten")
        if bid is not None and bid >= pos["ask"] - 1e-9:
            wanted = tape.offered(at, buyer)
            if wanted is None:
                # How deep that bid was is not known, so a larger order is booked
                # at the worst price it accepted.
                self._unsized(pos)
                return self._sold(pos, bid if left == 1 else pos["ask"], sent)
            # The recording still shows the buyers we already sold to.
            used = eaten[1] if eaten and eaten[0] == bid else 0
            n = min(left, max(0, wanted - used))
            if n and self._sold(pos, bid, sent, n=n):
                return True
            left -= n
            eaten = pos["eaten"] = (bid, used + n)
        # A sell resting at X is a bid for the other side at 1 - X.
        pos["queue"] = tape.rest(buyer, 1.0 - pos["ask"], left, at,
                                 (1.0 - eaten[0], eaten[1]) if eaten else None)
        return False

    def _chase(self, pos: dict, at: float) -> bool:
        """One poll with an unfilled exit, as _poll_exit then _chase_exit do it."""
        if self._sold_waiting(pos, at, at - self.exit_poll):
            return True
        # Live only moves an exit that has sold nothing (_chase_exit). The unsold
        # rest of a partly filled one stays at its price until the close, and
        # walking it down here capped a loss that live takes in full.
        if pos.get("left", pos["contracts"]) < pos["contracts"]:
            return False
        bid = _bid_at(pos["tape"], pos["side"], at)
        if bid is None or pos["ask"] <= bid + 1e-9:
            return False
        pos["ask"] = _sell_limit(bid - self.slip)
        return self._sell_arrives(pos, at)

    def _sold_waiting(self, pos: dict, until: float, sent: float) -> bool:
        """What buyers took of a resting exit. True once all of it is gone."""
        while (hit := pos["queue"].next(until)) is not None:
            if self._sold(pos, pos["ask"], sent, _MAKER_FEE_COEFF, hit[1]):
                return True
        return False

    def _sold(self, pos: dict, price: float, sent: float,
              coeff: float = bt.DEFAULT_FEE_COEFF, n: Optional[int] = None) -> bool:
        """`n` contracts sold, all that are left by default. True once none are."""
        size = pos["contracts"]
        n = n or pos.get("left", size)
        pos["left"] = pos.get("left", size) - n
        pos["back"] = pos.get("back", 0.0) + (price - bt.kalshi_fee_per_contract(price, coeff, n)) * n
        if pos["left"] > 0:
            return False
        pnl = pos["back"] / size - pos["cost"] - pos["fee"]
        self._book(pos, pnl, pnl > 0, pos["reason"])
        self.st["stopLoss" if pos["reason"] == "stop_loss" else "takeProfit"] += 1
        del self.live[pos["ticker"]]
        self.exited.add(pos["ticker"])     # live never buys back what it sold
        # Live sees the sale on the next poll and counts the slot as taken until
        # the one after.
        self.busy[pos["asset"]] = sent + 1.5 * self.poll
        return True

    def _close_out(self, ticker: str) -> None:
        pos, m = self.live[ticker], self.meta[ticker]
        if pos["status"] == "resting":
            if not pos.get("got"):
                del self.live[ticker]
                self.st["unfilled"] += 1
                return
            self._keep(pos)
        if pos["status"] == "exiting":
            if self._sold_waiting(pos, m["close"], m["close"]):
                return
            self.st["exitMissed"] += 1
        del self.live[ticker]
        # The app stopped recording well before the close: a stop could have
        # fired unseen, so this result is a guess at "held to the end" (_book
        # counts it, with the holes in the middle of a recording).
        pos["dark"] = max(pos.get("dark", 0.0),
                          m["close"] - max(m["last"], pos["tape"].end if pos["tape"] else 0.0))
        self.busy[pos["asset"]] = m["close"] + SETTLE_LAG_SEC
        won = bool(m["up_won"] if pos["side"] == "up" else 1 - m["up_won"])
        size, left = pos["contracts"], pos.get("left", pos["contracts"])
        pnl = (pos.get("back", 0.0) + (left if won else 0)) / size - pos["cost"] - pos["fee"]
        if left == size:
            self._book(pos, pnl, won, "settlement")
        else:                    # part of it was sold in time
            self._book(pos, pnl, pnl > 0, pos["reason"])

    def _book(self, pos: dict, pnl: float, won: bool, reason: str) -> None:
        # Minutes with no price while it was held were booked as a plain win or
        # loss: with them present the same trade was a stop-loss.
        if pos.get("dark", 0.0) > _DARK_SEC:
            self.st["blind"] += 1
        self.trades.append({
            "ticker": pos["ticker"], "asset": pos["asset"], "side": pos["side"],
            "costCents": round(pos["cost"] * 100, 1), "minsLeft": pos["minsLeft"],
            "won": won, "pnlUsd": round(pnl * pos["contracts"], 4),
            "contracts": pos["contracts"], "at": pos["at"], "exitReason": reason,
            # Every coin's window for one quarter-hour shares this suffix.
            "cluster": pos["ticker"].split("-", 1)[-1],
        })


def _sell_limit(price: float) -> float:
    return round(max(0.001, min(0.999, price)), 3)


def _bid_at(tape, side: str, at: float) -> Optional[float]:
    b, a = tape.quote_at(at)
    return _held_bid({"yes_bid": b, "yes_ask": a}, side)


def _asset_reader(by_window: dict, cfg: dict, share: bool = False) -> Callable:
    """(ticker, row) -> the snapshot the gates read. `share` keeps each one, for
    when a second replay of the same rows follows."""
    kept: dict[int, dict] = {}

    def get(ticker: str, t: dict) -> dict:
        a = kept.get(id(t))
        if a is None:
            a = tick_to_asset(t, cfg, str(by_window[ticker][0].get("sig_close") or ""))
            if share:
                kept[id(t)] = a
        return a

    return get


def replay_windows(by_window: dict[str, list[dict]], cfg: dict,
                   stats: Optional[dict] = None,
                   assume_filled: bool = False,
                   tape_of: Optional[Callable] = None,
                   delay: float = 0.0) -> tuple[list[dict], int]:
    """Run recorded ticks through the live entry gate, order pricing, fill rule
    and exits. Returns (trades, n_windows); `stats` is filled with order counts.
    Pure CPU, no DB. cfg should already have the arm/autopause overrides
    applied (see replay()).

    All coins advance together in time order, because max_concurrent is shared:
    replaying window by window took trades the live engine had no slot for.
    Fill rule, matching the engine's own paper simulation: a limit at or above
    the ask fills now at the ask (taker); otherwise it rests and fills only when
    a LATER tick's ask reaches it, at its limit (maker), or is cancelled.

    `assume_filled` fills every resting order at once instead. Neither is the
    truth: a dip between two recorded ticks fills live and is invisible here
    (thinning the ticks makes results worse), while assuming every fill
    ignores that the orders left behind are mostly the winners. replay()
    reports both.

    `tape_of(ticker)` gives the market's price_tape when one was recorded. With
    it a resting order fills at the moment the market reached it, and stops
    are checked at the live engine's own poll spacing: sampling them any finer
    would grade a faster bot than the one that ships. Entries are still decided
    on the rows given here, the only ones that carry the indicators.

    `delay` (seconds) is the user's own measured reaction time (latency.py): an
    order meets the market as it was that much AFTER the decision, going in and
    coming out. It needs the tape; a snapshot has no "100 ms later"."""
    run = _Replay(cfg, assume_filled=assume_filled, tape_of=tape_of, delay=delay)
    run.feed(by_window, _snapshots(by_window), _asset_reader(by_window, cfg))
    run.finish()
    if stats is not None:
        stats.update(run.st)
    return run.trades, len(run.meta)


def _replay_cfg(cfg: dict) -> dict:
    """Apply the replay-only overrides (arm switches + autopause off)."""
    cfg = dict(cfg)
    cfg["crypto15m_enabled"] = True
    cfg["crypto15m_model_autopause"] = False
    return cfg


ENOUGH_WINDOWS = 96            # quarter-hours of own recordings: a day, enough for a verdict
_LATE_SAMPLE = 40


def late_share(markets: list[dict], tape_of: Optional[Callable] = None) -> float:
    """The share of these recorded markets whose tape is old late snapshots
    (price_tape.late_snapshots), from a sample spread evenly over them: reading
    every tape of a long history takes minutes. A market with no tape at all
    cannot be told, and counts as fine."""
    tickers = [m["ticker"] for m in markets if m.get("ticker")]
    if not tickers:
        return 0.0
    n = min(_LATE_SAMPLE, len(tickers))
    tape_of = tape_of or price_tape.loader(cache_size=_LATE_SAMPLE)
    late = sum(1 for i in range(n)
               if (tape := tape_of(tickers[i * len(tickers) // n])) is not None
               and price_tape.late_snapshots(tape))
    return late / n


def pick_source(env: str, since_days: int, assets=None) -> str:
    """"recorded" or "history", for a 15m test whose source nobody chose. Own
    recordings are the more exact ones and win once there is a day of them.
    Old Paper recordings do not count as own: their prices were about 25 s
    behind the coin price beside them, which flatters anything that follows the
    coin, and preferring them hid weeks of honest downloaded markets."""
    markets = _settled_markets(env, since_days, assets)
    own = len({m["close"] for m in markets})
    good = own - round(own * late_share(markets))
    if good >= ENOUGH_WINDOWS:
        return "recorded"
    got = len({m["close"] for m in market_history.markets(since_days, assets)})
    return "history" if got > good else "recorded"


def data_kind(st: dict, source: str, sampled: float = 0.0, traded: Optional[tuple] = None) -> str:
    """What a result was made on, for whoever gives the verdict:
      "history"         downloaded minute candles alone;
      "history-trades"  downloaded minute candles, every market following its
                        own list of trades (tape_kind 'traded');
      "history-mixed"   some markets did;
      "late-snapshots"  every order sat in an old Paper recording (prices about
                        25 s old: too good for anything that follows the coin);
      "mixed"           some orders did;
      "recorded"        none did.
    `st` is a run's order counts. With no orders, `sampled` decides: the late
    share of the markets it looked at (late_share). `traded`: (markets that
    follow their trades from the open, markets[, markets that follow them
    only from part-way in]) of a history run. There the markets decide,
    not the orders: a market tested on one price a minute that got no order
    is one where the test may have missed a trade, so two orders in the two
    markets with trades, out of three markets, is not a result on trades. A
    market whose list starts part-way in is such a market for its first
    minutes, so a run with one is a mix at best."""
    if source == "history":
        with_trades, markets, *rest = traded or (0, 0)
        part = rest[0] if rest else 0
        orders = st.get("traded", 0)
        if with_trades and with_trades >= markets and orders >= (st.get("orders") or 0):
            return "history-trades"
        return "history-mixed" if with_trades or part or orders else "history"
    share = st["late"] / st["orders"] if st.get("orders") else sampled
    return "late-snapshots" if share >= 1.0 else "mixed" if share > 0.0 else "recorded"


# Coin values that are not the same number live and in downloaded history. Live
# works them out with the minute still forming, from a feed up to a minute old;
# history from finished minutes. On 353 moments the two agreed on the sign of
# velocity1mPct 64% of the time (correlation 0.41, ema1VsSma5Pct 0.74).
HISTORY_COARSE_FIELDS = ("velocity1mPct", "ema1VsSma5Pct")


# Downloaded history against the full record of the same markets, measured
# 2026-12-25 (scratch notes: swarm/r4/fix-data/report.md; the first figures of
# that day, on 66 markets, are in swarm/r4/history/report.md). The full record
# is every trade Kalshi lists for the market, one by one in the order they
# happened (by microsecond, then the reverse of Kalshi's newest-first list),
# each setting the side it hit, with each minute's published close, and a bot
# that looks every pass (4 s; a script every 5 s) at prices 0, 0.5 and 1
# second old. Three records, because the real bot reads a ticker Kalshi sends
# once a second: its price is somewhere in that range and nobody knows where.
# 114 whole markets in 97 quarter-hours, in two sets that were picked and
# fetched apart (66: 2 BTC and 10 to 12 of each other coin; 48: 8 of each
# coin but BTC), the seven built-in strategies of the first check, five more
# and the six 15m script examples, one contract an order: 2,052 cases.
#
# "lowCents" and "highCents" are the widest gap any strategy showed, on either
# set or on all markets together, against any of the three records. That is
# not a bound. It is the worst of 18 strategies of 13 to 66 trades each on a
# set, and one trade that goes the other way moves it by cents: the first check took
# the worst of 13 strategies on its 66 markets (3.5c for one price a minute)
# as the data's error, and the other 48 markets then gave 6.5c. "pooled" is
# the same gap on all 114 markets together. The counts (sameFill, the stops)
# are against the record half a second behind, on all markets.
#
# One price a minute, as a market without downloaded trades is tested:
# results 6.5c per contract below to 7.8c above the record (4.6c to 4.1c on
# the 66, 6.5c to 7.8c on the 48, 3.4c to 5.4c on all). Most of that is the
# pace: with the same once-a-minute decisions on both sides the first check
# found all cases alike and results 2.4c below to 1.0c above.
# Minutes with the market's trades (TradedPath, paced_rows): the test's own
# bot is one second behind (SEEN_LAG_SEC). Against the record exactly that far
# behind, 2,047 cases of 2,052 alike, results 0.5c below to 0.4c above on all
# markets (1.4c to 0.6c on either set) and a stop 0.6c off on average: that is
# what the data itself costs (the slimmed trade list, price_tape._slim; the
# look that is skipped when no price was seen for KNOWN_SEC; a quiet minute's
# made-up path). Against the records 0 and 0.5 s behind, 3.6c below to 3.8c
# above (2.2c to 2.3c on all markets). So what is left is mostly not knowing
# how old the real bot's price was, and better data does not shrink it: before
# the test had a lag it was within 0.5c of the record with none on the 48
# markets, and 2.8c below to 2.7c above the record half a second behind.
# Against a bot 2 s behind, the oldest price a Paper pass can act on: with
# trades 5.0c below to 3.2c above, one price a minute 6.7c below to 8.7c above.
# Not counted in the error: Live's ticker is never that old.
#
# "quotes": the real order book, read every 10 s through a quarter-hour
# (public, unsigned; bid and ask), against the price each kind of test fills
# at at that moment. Three quarter-hours of 6 markets, 90 readings a market;
# the rule for the untraded side was chosen on the first of them. The only
# check here against something that is not Kalshi's trade list. Each one alone:
# 0.41c, 0.29c and 0.42c off with trades (within 1c 93%, 96%, 92%; worst 9.0c,
# 4.0c, 6.0c) and 4.9c, 4.7c and 5.8c on one price a minute. The record above
# estimates the untraded side by the same rule as the test, so the gaps to it
# cannot test that rule; these readings can, and with the side left where it
# was they were 0.65c, 0.52c and 0.66c off and up to 58c. No recording of the
# live order book was at hand to play a strategy on, so how far the full
# record itself is from what the bot would have met is known as a price, not
# as a result.
#
# Earlier findings that still hold for the minute path: selling a stop at the
# worse of the path's point and the next real corner was measured on 64 stops
# and is further from real trades (6.2c off, 6.1c too low), so the point stays.
HISTORY_CHECK = {
    "markets": 114, "quarterHours": 97, "strategies": 18,
    "sameFill": (1887, 2052), "lowCents": -6.5, "highCents": 7.8,
    "pooled": {"lowCents": -3.4, "highCents": 5.4},
    "stops": 478, "stopOffCents": 4.6, "stopHighCents": -1.1, "stopWorstCents": 35.9, "stopsOver15": 24,
    "anyStops": 576, "anyStopOffCents": 12.1,
    "trades": {"sameFill": (2015, 2052), "lowCents": -3.6, "highCents": 3.8,
               "pooled": {"lowCents": -2.2, "highCents": 2.3},
               # Against the record as far behind as the test itself (SEEN_LAG_SEC).
               "sameLag": {"sameFill": (2047, 2052), "lowCents": -1.4, "highCents": 0.6},
               "stops": 582, "stopOffCents": 1.9, "stopHighCents": 0.2, "stopWorstCents": 43.7,
               "stopsOver15": 10, "anyStops": 597, "anyStopOffCents": 2.8},
    "quotes": {"markets": 18, "readings": 1620,
               "minutes": {"offCents": 5.1, "within1": 0.28, "worstCents": 66.9},
               "trades": {"offCents": 0.4, "within1": 0.93, "worstCents": 9.0}},
}


def history_caveats(script: bool = False, traded: Optional[tuple] = None) -> list[str]:
    """What every result on downloaded history must say: what the data is, and
    how far it was from the full record of the same markets when measured
    (HISTORY_CHECK). One place, so the 15m test and the script test
    (`script=True`) say the same.

    `traded`: (markets that follow their own trades from the open, markets[,
    markets that follow them only from part-way in]) of the run. None or no
    such market: the sentences for one price a minute; with a run that had
    none, also where to get the trades. All of them from the open: the
    sentences for minutes with trades. Otherwise both, and how many of each.

    The range is called what it is, the widest gap seen: as "results were
    between 3.5¢ below and 2.7¢ above" it read as a bound, and other markets
    were 6.5¢ off."""
    c, t, q = HISTORY_CHECK, HISTORY_CHECK["trades"], HISTORY_CHECK["quotes"]
    who = "script" if script else "bot"
    record = (f"the full record of {c['markets']} markets (every trade Kalshi lists, with a look every few "
              f"seconds at prices up to a second old), with {c['strategies']} strategies and one contract an order")

    def widest(m: dict) -> str:
        return (" That is the widest gap any of the strategies showed, on either half of those markets or on "
                f"all of them, not a limit: on all of them together it was {-m['pooled']['lowCents']:.1f}¢ "
                f"below to {m['pooled']['highCents']:.1f}¢ above, and other markets can be further off.")
    minute = [
        "This is downloaded history: one price a minute. "
        + ("The script here is only asked at the end of a minute, while live it is asked every few seconds."
           if script else
           "The bot here only decides at the end of a minute, while the real one looks every few seconds."),
        "Fills and stops follow each minute's open, low, high and close. Checked against "
        f"{record}: the test traded or skipped a market the same way {c['sameFill'][0]} times in "
        f"{c['sameFill'][1]}, and its results were between {-c['lowCents']:.1f}¢ per contract below and "
        f"{c['highCents']:.1f}¢ above what the full record gives.{widest(c)} A trade that ended in a stop-loss in both "
        f"was {c['stopOffCents']:.1f}¢ off on average, {abs(c['stopHighCents']):.1f}¢ too "
        f"{'good' if c['stopHighCents'] > 0 else 'low'} on average, and more than 15¢ off in "
        f"{c['stopsOver15']} of {c['stops']}. Counting the trades only one of the two stopped, "
        f"{c['anyStopOffCents']:.1f}¢ off on average. So a result that hangs on a few stops is rough.",
    ]
    n, of, *rest = traded or (0, 0)
    part = rest[0] if rest else 0      # markets whose list starts part-way in (with_trades)
    if not n and not part:
        return minute + ([
            "The trades of these markets were not downloaded. With them (Backtest page, Trades of downloaded "
            f"markets) fills and stops are placed on real trades and the {who} "
            + ("is asked" if script else "looks") + " at its own pace."
        ] if of else [])
    trade = [
        "This is downloaded history with Kalshi's list of every trade: the price at each trade, to the "
        f"millisecond, and at the end of each minute. The {who} "
        + ("is asked" if script else "looks")
        + f" at its own pace wherever one of those was seen in the last {KNOWN_SEC:.0f} seconds, the final "
        f"minute included, and is shown each price {SEEN_LAG_SEC:.0f} second after it happened: the real one "
        "reads prices that are up to a second old (in Paper up to two). "
        "The coin's price and what is worked out from it (the move from the strike, the "
        "trend values, the model) are only known at the end of a minute here, and settlePrints is always 0: "
        "a rule that reads them is decided once a minute, or not at all.",
        "Fills, stops and take-profits follow those trades. Checked against "
        f"{record}: the test traded or skipped a market the same way {t['sameFill'][0]} times in "
        f"{t['sameFill'][1]}, and its results were between {-t['lowCents']:.1f}¢ per contract below and "
        f"{t['highCents']:.1f}¢ above what the full record gives.{widest(t)} Most of it is not knowing how "
        "old the real bot's price is: against a record exactly as far behind as this test, results were "
        f"between {-t['sameLag']['lowCents']:.1f}¢ below and {t['sameLag']['highCents']:.1f}¢ above. "
        "A trade that ended in a stop-loss was "
        f"{t['stopOffCents']:.1f}¢ off on average and {t['stopWorstCents']:.1f}¢ at worst. Against the real "
        f"order book, read every 10 seconds on {q['markets']} markets, the price used here was "
        f"{q['trades']['offCents']:.1f}¢ off on average and within 1¢ {q['trades']['within1']:.0%} of the "
        f"time (one price a minute: {q['minutes']['offCents']:.1f}¢ and {q['minutes']['within1']:.0%}). "
        "The side nobody traded on is an estimate, made the same way in the full record, so only those "
        "order book readings check it. No size on offer is known.",
    ]
    if n >= of:
        return trade
    counts = [f"{n} of {of} downloaded markets have Kalshi's list of their trades"]
    if part:
        counts.append(f"{part} more {'has' if part == 1 else 'have'} it only from part-way in, because the list "
                      f"was too long to download whole, and {'is' if part == 1 else 'are'} tested on one price a "
                      "minute before that")
    if of - n - part > 0:
        counts.append(f"the other {of - n - part} have one price a minute")
    return ["; ".join(counts) + ". What follows is said of each kind in turn.", *trade, *minute]


def backfill_caveat(tickers, fields) -> Optional[str]:
    """For a test on the app's own recordings that read trend values (`fields`,
    by the names a rule or a script reads) in markets (`tickers`) where some
    of them were written afterwards by the backfill tool. Those come from
    candles that end up to a minute before the price check, while a recorded
    row holds what the bot saw at that second. The tool has marked its rows
    since this round, and nothing read the mark: a result on rebuilt values
    still passed them off as recorded. None when the test read no such value,
    or no row is marked (rows the tool filled before it marked them cannot be
    told apart)."""
    read = sorted(set(fields) & set(crypto15m_backfill._KEY_TO_COL))
    if not read:
        return None
    try:
        counts = crypto15m_backfill.backfilled(tickers)
    except Exception:
        return None            # an old or busy database: say nothing rather than fail the test
    filled, ticks = (sum(c[i] for c in counts.values()) for i in (0, 1))
    if not filled:
        return None
    return (f"{filled} of {ticks} recorded price checks in these markets had their trend values filled in "
            "afterwards, from one-minute candles that end up to a minute before the check. Live the bot had "
            f"what it saw at that second. This test read {', '.join(read)}, so what hangs on "
            f"{'it' if len(read) == 1 else 'them'} is less certain than the rest.")


def tapeless_caveat(n: int, orders: int) -> str:
    """For `n` of `orders` orders in recorded markets that have no tape at all,
    only saved snapshots. Those cannot be recognised as late (price_tape.
    late_snapshots needs a tape), and the snapshot table does not say whether
    the app was in Paper or Live, so all that can be said is this."""
    return ((f"{n} of {orders} orders are" if n < orders else "These orders are")
            + " in markets with no price recording, only saved snapshots. Whether those prices were current "
            "when they were saved is not recorded. An older version of the app saved prices in Paper that "
            "were about 25 seconds old, and such prices make anything that follows the coin price look "
            "better than it can be.")


def history_blind_spots(cfg: dict, traded: bool = False) -> tuple[Optional[str], list[str]]:
    """(why downloaded history cannot test these settings at all, other things
    it gets wrong for them). Its last price is one minute before the close and
    it has no settlement prints, so the final-minute sniper can never trade on
    it: that used to come back as 0 trades with no reason. `traded`: some of
    its markets follow their own trades. Those have Kalshi's prices in the
    final minute, but still no coin price and no settlement prints there, so
    the sniper stays untestable and the sentences stay true."""
    notes: list[str] = []
    rules = bool(cfg.get("crypto15m_use_rules"))
    fields = _rule_fields(cfg)
    never = None
    # With trades the final minute has Kalshi's prices, so "is not in" would be untrue.
    last = ("The coin's price in the final minute is not in downloaded history" if traded else
            "The final minute is not in downloaded history")
    if not rules and (cfg.get("crypto15m_direction_mode") or "favorite").lower() == "model":
        if not cfg.get("crypto15m_model_midwindow", False):
            never = (last + ", and with these settings the bot only "
                     "buys in the final minute. It cannot be tested on this data: no trades here says "
                     "nothing about it. Use the app's own recordings.")
        else:
            notes.append(last + ", so the final-minute entries of "
                         "this strategy are missing. Only its earlier entries are tested.")
    if "settlePrints" in fields:
        notes.append("settlePrints is always 0 in downloaded history, so a rule that needs it "
                     "never matches here.")
    coarse = [name for name in HISTORY_COARSE_FIELDS if name in fields]
    if coarse:
        notes.append(
            f"Your rules read {' and '.join(coarse)}. In downloaded history these come from finished "
            "minutes; live they include the minute still forming, and the two often disagree. "
            "Do not judge these rules on downloaded history.")
    return never, notes


# ───────── downloaded history with the market's own trades ──────────────────
# A minute candle says where the bid and the ask began, how far they went and
# where they ended, not when. Kalshi's list of the market's trades says when: a
# taker who sold YES hit the best bid of that millisecond, one who bought paid
# the ask. With the list downloaded (market_history's "trades" download) the
# replay follows those moments instead of a made-up walk through the minute.

MARKET_SEC = 900.0             # a 15-minute market is open this long
# A quote nobody traded against is written again this often, so a quiet
# stretch is never taken for a tape that is behind (_BEHIND_SEC) or silent.
_REPEAT_SEC = 10.0
# How long after a trade, or a minute's close, the price still counts as known
# for a decision. Set to the repeat spacing, not tuned: in two quarter-hours of
# real order book readings only 37 bids and asks were read 5 s or more after
# the last trade (all of them exact here), too few to place a limit by.
KNOWN_SEC = 10.0
# How old the price is that the bot goes by on a market's trades. The real bot
# reads Kalshi's ticker, sent once a second, so its price is up to a second old
# (in Paper an order book read of that pass, up to two). Shown each trade in the
# millisecond it happened, the test graded a faster bot than the one that
# ships: against the full record with decisions one second late its results
# moved by up to 4.6c per contract on 66 markets, which the first check could
# not see because its record was just as fast. Orders still meet the market as
# it was when they arrive; only what the bot believes is behind.
SEEN_LAG_SEC = 1.0
_TICK = 10                     # one cent, in the tape's tenths of a cent


class TradedPath(price_tape.Tape):
    """A downloaded market whose prices follow its real trades from
    `trades_from` (epoch seconds) to the close; before that, where the list was
    cut, the minute path. Every quote is either a price somebody traded at, at
    Kalshi's own millisecond, or a minute's close. The side nobody traded on
    is an estimate: it follows the trade at the distance bid and ask had at the
    last minute's close. Left where it was until a trade crossed it, it was
    0.7c from the real order book on average and up to 52c; following, 0.4c
    and up to 9c, on the quarter-hour this was chosen on. On the next one, the
    one HISTORY_CHECK["quotes"] counts: 0.3c and up to 4c.

    No sizes: a candle has none, and a trade's size is what was taken, not what
    was on offer."""

    def __init__(self, quotes: list[list], trades: list[list], *, complete_from_ms: int,
                 trades_from: float, seen: array) -> None:
        super().__init__(quotes, trades, source="history", prints_from_ms=complete_from_ms)
        self.trades_from = trades_from
        self._seen = seen               # when a price was really seen: a trade, or a minute's close

    def known_at(self, t: float) -> bool:
        """Was a price seen in the KNOWN_SEC before `t`? The bot is only shown
        the market between two minute ends where this holds: in a quiet stretch
        the last trade says less and less about the price."""
        i = bisect_right(self._seen, t) - 1
        return t >= self.trades_from and i >= 0 and t - self._seen[i] <= KNOWN_SEC

    def shown_at(self, t: float) -> Optional[tuple[Optional[float], Optional[float]]]:
        """(bid, ask) a look at `t` is shown: the price as it was last really
        seen (a trade, or a minute's close) up to SEEN_LAG_SEC before `t`. None
        when nothing was seen in the KNOWN_SEC before that, or before the list
        starts: the look is not made there.

        The price at that trade or close, never the tape's row for the moment
        itself: in a minute nobody traded in the tape keeps its made-up path
        through the minute's low and high, and a look in its first seconds
        read a point of that path as if it were a price somebody had seen."""
        at = t - SEEN_LAG_SEC
        if not self.known_at(at):
            return None
        return self.quote_at(self._seen[bisect_right(self._seen, at) - 1])

    def decision_quote_at(self, t: float) -> tuple[Optional[float], Optional[float]]:
        """What the bot believes at `t` when it checks a stop or a take-profit:
        the tape SEEN_LAG_SEC earlier, from where the trades are followed.
        Before that the minute path as it is, like a market without trades:
        its figures were measured that way."""
        return self.quote_at(t - SEEN_LAG_SEC if t >= self.trades_from else t)


# What a row between two minute ends does not know, by the names the gates and
# a script read (tick_to_asset; deltaUsd is the script test's). All of it is
# worked out from the coin's price, which downloaded history has once a minute.
BETWEEN_UNKNOWN = (
    "spotUsd", "deltaPct", "deltaSignedPct", "deltaUsd", "sigma1m", "modelProb", "edgeNetCents",
    "macd", "macdSignal", "macdHist", "macdCross", "rsi", "vwap1h", "ema12", "sma20", "sma50",
    "priceVsVwapPct", "ema12VsSma20Pct", "ema1VsSma5Pct", "velocity1mPct", "change5mPct", "change15mPct")


def _deci(v: Optional[float]) -> Optional[int]:
    return None if v is None else round(v * 1000)


def history_tape(path, close: float):
    """`path` (market_history.load(prints=True)) as a TradedPath when the
    market's whole trade list was downloaded; `path` itself when it was not, or
    when the list is empty, so that market is tested on its minutes as before.

    Minute by minute from where the list is whole: each trade sets the side it
    hit (a seller the bid, a buyer the ask) at its own millisecond, and the
    minute's close, which Kalshi publishes for both sides, ends it. A minute in
    which nothing traded keeps its path. The minute's low and high are not put
    in: a best bid that drops for a few milliseconds while a market maker
    requotes is in the candle's low, and treating lows as prices the bot would
    have acted on was measured worse than leaving them out (market_history._walk)."""
    whole = getattr(path, "prints_complete_from_ms", None)
    if path is None or path.source != "history" or whole is None:
        return path
    opened = close - MARKET_SEC
    start = max(opened, whole / 1000.0)
    every = path.trades(0.0, math.inf)
    times = [e[0] for e in every]
    if bisect_right(times, close) <= bisect_right(times, start):
        return path                         # a list with nothing in it tells no time
    per = 3 * market_history._STEPS + 1     # points of the path in a minute
    rows: list[list] = []
    seen = array("d")
    bid = ask = None
    gap = _TICK                             # between bid and ask, as the last minute's close had them

    def quiet(upto: int) -> None:
        while rows and rows[-1][0] + _REPEAT_SEC * 1000 < upto:
            rows.append([rows[-1][0] + round(_REPEAT_SEC * 1000), bid, ask])

    for k in range(int(MARKET_SEC // 60)):
        s = opened + 60.0 * k
        e, s_ms = s + 60.0, round(s * 1000)
        pts = []
        for i in range(per):
            ms = s_ms + round(60_000 * (i + 1) / per)
            if path.quote_source_at(ms / 1000.0, 0.0) is not None:
                pts.append((ms, *map(_deci, path.quote_at(ms / 1000.0))))
        i, j = bisect_right(times, max(s, start)), bisect_right(times, e)
        if e <= start or i == j:
            # Nothing says when: the minute's path stands.
            kept = [list(p) for p in pts if p[0] / 1000.0 > start or e <= start]
            rows += kept or []
            if kept:
                bid, ask = kept[-1][1], kept[-1][2]
                if kept[-1][0] == round(e * 1000) and e > start:
                    seen.append(kept[-1][0] / 1000.0)      # the row's own time: shown_at reads it back
                    if bid is not None and ask is not None:
                        gap = max(_TICK, ask - bid)
            continue
        before = [list(p) for p in pts if p[0] / 1000.0 <= start]
        rows += before
        if before:
            bid, ask = before[-1][1], before[-1][2]
        elif bid is None and ask is None and pts:
            # The first minute: its open is the price it began with.
            bid, ask = pts[0][1], pts[0][2]
            rows.append([round(max(s, start) * 1000), bid, ask])
        for t, px, bought, _n in every[i:j]:
            ms, px = round(t * 1000), round(px * 1000)
            quiet(ms)                       # the old quote stood until this trade
            if bought:
                ask = px
                if bid is not None and (bid >= px or px - bid > gap):
                    bid = px - gap if px > gap else None
            else:
                bid = px
                if ask is not None and (ask <= px or ask - px > gap):
                    ask = px + gap if px + gap < 1000 else None
            rows.append([ms, bid, ask])
            seen.append(ms / 1000.0)
        if pts and pts[-1][0] == round(e * 1000):
            quiet(pts[-1][0])
            bid, ask = pts[-1][1], pts[-1][2]
            if bid is not None and ask is not None:
                gap = max(_TICK, ask - bid)
            rows.append([pts[-1][0], bid, ask])
            seen.append(pts[-1][0] / 1000.0)
    return TradedPath(rows, [[round(t * 1000), round(px * 1000), 1 if bought else 0, n]
                             for t, px, bought, n in every],
                      complete_from_ms=int(whole), trades_from=start, seen=seen)


def paced_rows(rows: list[dict], tape, step: float, close: float) -> list[dict]:
    """The minute rows of a downloaded market, with a row every `step` seconds
    in between wherever its trades make the price known (TradedPath.known_at):
    the bot looks every few seconds, and shown one row a minute it bought up to
    a minute late and never saw the final minute.

    A row in between has Kalshi's prices and the time, and nothing that is
    worked out from the coin's price: Coinbase's minute is not over yet, so the
    coin price, the move from the strike, the trend values and the model are
    None there, and a rule that reads one is decided at the minute's end as
    before. The last row before a minute's end is a whole `step` before it, so
    a clock with that pace (LookClock) never passes the full row over.

    Every row shows Kalshi's prices as the bot would have had them, a second
    old (TradedPath.shown_at). The minute rows too, where a price was seen
    shortly before: their coin values are the minute's own, but the candle's
    close is the price of the very moment the bot looks."""
    if not rows or not isinstance(tape, TradedPath):
        return rows
    first, step = rows[0], max(1.0, float(step))
    blank = dict.fromkeys(first)
    static = {k: first.get(k) for k in ("ticker", "asset", "up_won", "sig_close", "sig_strike")}
    out = []
    for row in rows:
        at = _row_epoch(row)
        shown = None if at is None else tape.shown_at(at)
        if shown is not None and shown != (None, None):
            bid, ask = shown
            no_ask = None if bid is None else round(1.0 - bid, 4)
            row = {**row, "yes_bid": bid, "yes_ask": ask, "no_ask": no_ask,
                   "up_prob": round(crypto15m._mid_up(bid or 0, ask or 0, 0), 4),
                   "edge_net_cents": crypto15m.model_edge_net_cents(row.get("model_prob"), ask, no_ask)}
        out.append(row)
    for k in range(int(MARKET_SEC // 60)):
        s = close - MARKET_SEC + 60.0 * k
        n = 1
        while (t := s + n * step) <= s + 60.0 - step + 1e-6:
            n += 1
            shown = tape.shown_at(t)
            if shown is None:
                continue
            bid, ask = shown
            if bid is None and ask is None:
                continue
            left = (close - t) / 60.0
            strike = static["sig_strike"] if left <= market_history._STRIKE_AFTER_MIN else None
            out.append({
                **blank, **static, "between": True,
                "observed_at": price_tape._second(int(t)), "observed_ms": round(t * 1000),
                "mins_left": round(left, 3), "yes_bid": bid, "yes_ask": ask,
                "no_ask": None if bid is None else round(1.0 - bid, 4),
                "up_prob": round(crypto15m._mid_up(bid or 0, ask or 0, 0), 4),
                "strike": strike, "strike_unknown": strike is None})
    out.sort(key=lambda r: r["observed_ms"])
    return out


def with_trades(by_window: dict[str, list[dict]], tapes: dict, closes: dict[str, float],
                step: float) -> tuple[dict[str, list[dict]], dict, int, int]:
    """(rows, tapes, markets that follow their trades from the open, markets
    that follow them only from part-way in) for one part of a downloaded
    history, as market_history.load(part, prints=True) gave it. One place, so
    the 15m test and the script test read history the same way.

    The two counts are kept apart: a list the downloader cut at its page cap
    starts minutes into the market, and before that the market is tested on
    one price a minute. Counted together, 48 markets whose lists all began ten
    minutes in were reported as "48 of 48 markets with Kalshi's list of every
    trade" while 45 of their 46 orders had run on minute prices."""
    tapes = {k: history_tape(t, closes[k]) for k, t in tapes.items()}
    rows = {k: paced_rows(r, tapes.get(k), step, closes[k]) for k, r in by_window.items()}
    whole = sum(isinstance(t, TradedPath) and t.trades_from <= closes[k] - MARKET_SEC
                for k, t in tapes.items())
    return rows, tapes, whole, sum(isinstance(t, TradedPath) for t in tapes.values()) - whole


def history_markets(followed) -> dict:
    """A history run's markets by how they were tested, as a result carries
    them (`historyMarkets`). `followed`: [with their whole trade list, all of
    them, with a list that starts part-way in]."""
    whole, every, part = followed
    return {"withTrades": whole, "partTrades": part, "minutesOnly": every - whole - part}


def replay(cfg: dict, *, env: str = "production", since_days: int = 60,
           max_concurrent_ignored: bool = True, source: str = "recorded") -> dict:
    """Replay the live 15m engine over recorded ticks: gate, order, fill, exit,
    settlement. Returns aggregate stats + per-asset breakdown + caveats.
    `source="history"` plays downloaded markets instead (market_history.py);
    anything else than these two picks (pick_source). The result says which
    (`source`) and what the data was (`dataKind`, see data_kind)."""
    cfg = _replay_cfg(cfg)
    contracts = max(1, int(cfg.get("crypto15m_order_size") or 1))
    cross = bool(_rule_fields(cfg) & _CROSS_FIELDS)
    assets = None if cross else [a for a in crypto15m.ALL_ASSETS if crypto15m.asset_enabled(cfg, a)]
    if source not in ("recorded", "history"):
        source = pick_source(env, since_days, assets)
    history = source == "history"
    paths: dict = {}
    tape_of = paths.get if history else price_tape.loader(cache_size=2 * _CHUNK)
    speed = latency.summary()
    delay = speed["delayMs"] / 1000.0 if speed else 0.0
    # Both fill assumptions side by side, so the history is read once and only
    # a few hours of it are in memory at a time.
    run, every = (_Replay(cfg, assume_filled=f, tape_of=tape_of, delay=delay) for f in (False, True))
    gaps = array("f")
    decided = 0
    coin_gaps: dict[str, list[int]] = {}
    # Downloaded markets: that follow their trades from the open, all of them,
    # and that follow their trades only from part-way in (with_trades).
    followed = [0, 0, 0]
    found = (market_history.markets(since_days, assets) if history
             else _settled_markets(env, since_days, assets))
    for part in _chunks(found, _CHUNK):
        if history:
            by_window, tapes = market_history.load(part, prints=True)
            # Of the minutes themselves: the rows added in between never have a coin price.
            market_history.count_coin_gaps(by_window, coin_gaps)
            by_window, tapes, n, cut = with_trades(
                by_window, tapes, {m["ticker"]: m["close"] for m in part}, run.poll)
            followed[0] += n
            followed[1] += len(tapes)
            followed[2] += cut
            paths.clear()              # orders keep the path they need
            paths.update(tapes)
        else:
            by_window = _read_ticks(env, since_days, part)
            decided += _with_decisions(by_window)
        gaps.extend(_gaps(by_window))
        snaps = _snapshots(by_window)
        if cross:
            _stamp_cross_fields(snaps)
        asset_of = _asset_reader(by_window, cfg, share=True)
        for r in (run, every):
            r.feed(by_window, snaps, asset_of)
    run.finish()
    every.finish()

    stats, n_windows = run.st, len(run.meta)
    all_filled = (_summarize(every.trades, contracts, n_windows, [])["netEvCentsPerContract"]
                  if stats["unfilled"] else None)

    gap = _median(gaps)
    spacing = f" about {gap:.0f}s apart" if gap else ""
    # What each order's tape really held (tape_kind), never "a tape exists".
    taped, printed, orders = stats["taped"], stats["printed"], stats["orders"]
    snaps, late = stats["snapshots"], stats["late"]
    bare = 0 if history else orders - taped - printed - snaps - late

    def these(n: int) -> str:
        return f"{n} of {orders} orders" if n < orders else "These orders"

    caveats = []
    never = None
    if history:
        never, notes = history_blind_spots(cfg, traded=followed[0] + followed[2] > 0)
        thin = market_history.coin_gap_caveat(coin_gaps)
        caveats += [*history_caveats(traded=tuple(followed)), *notes, *([thin] if thin else [])]
        # Trend values here are Coinbase's, live they are Hyperliquid's: said
        # only when these settings read one (a rule on it, or the model).
        reads = _rule_fields(cfg)
        if not cfg.get("crypto15m_use_rules") and \
                (cfg.get("crypto15m_direction_mode") or "favorite").lower() == "model":
            reads = reads | {"modelProb"}
        other_source = market_history.indicator_source_caveat(reads)
        if other_source:
            caveats.append(other_source)
    elif bare:
        caveats.append(
            these(bare) + f" have only price snapshots{spacing} behind them, so fills and stops in "
            "between are missed. Markets recorded from now on keep the best prices with their sizes, "
            "so they are tested more precisely.")
    rebuilt = None if history else backfill_caveat(list(run.meta), _rule_fields(cfg))
    if rebuilt:
        caveats.append(rebuilt)
    if stats["noTape"] and not history:
        caveats.append(tapeless_caveat(stats["noTape"], orders))
    if snaps + late:
        every = _median([g for g in run.snap_gaps if g])
        caveats.append(
            these(snaps + late) + " have a price recording made of snapshots"
            + (f" about {every:.0f}s apart" if every else "")
            + ", not the live order book, so fills and stops between two snapshots are missed."
            + (f" For {stats['noTrades']} of them there is no list of Kalshi's trades either, so a waiting "
               "order is only seen filling on a snapshot." if stats["noTrades"] else ""))
    if printed:
        caveats.append(
            f"{printed} of {orders} orders use Kalshi's public list of trades to see if they filled. "
            f"Their stops are only checked on price snapshots{spacing}.")
    if taped:
        caveats.append(
            f"{taped} of {orders} orders use the detailed price recording (the live order book) for fills "
            f"and stops. Stops are checked every {run.exit_poll:.0f}s, as the bot does.")
        caveats.append(
            f"Those orders reach the market {speed['delayMs']} ms after the decision, your measured order speed."
            if speed else
            "Orders are assumed to reach Kalshi instantly. Run the order speed test to use your real delay.")
    if orders and not history:
        caveats.append(
            f"Entries are decided on recorded snapshots{spacing}"
            + (f"; {decided} of {n_windows} markets have the bot's own price checks." if decided else "."))
    caveats += [
        # With sizes or trades on the tape the queue estimate decides, not the price alone.
        ("A resting order counts as filled when the market passed its price, or when enough traded at "
         "that price to get through everyone who could be ahead of it. Your exact place in line is not "
         "public, so that is an estimate."
         if run.queued else
         "A resting order counts as filled only when the market reached its price. "
         "Your place in line is not visible."),
        "Tuning settings until this looks good fits them to the past. Paper-trade before arming.",
        "Daily and session loss limits, the exposure cap and the model's auto-pause are not simulated.",
    ]
    if stats["noSize"]:
        # Counted per order at its fill: downloaded history and tapes without
        # sizes used to count as "taped", and this warning never showed.
        caveats.insert(0, (
            these(stats["noSize"]) + f" have no record of how much was on offer, so all {contracts} "
            "contracts are assumed to fill at one price. In a thin market part of it would cost more or "
            "not fill, so the total is an estimate that is too high for that size."))
    if stats["partial"]:
        caveats.insert(0, (
            f"{stats['partial']} order(s) were only partly filled: there was not enough on offer "
            f"for all {contracts} contracts."))
    if stats["exitUnknown"]:
        caveats.insert(0, (
            f"{stats['exitUnknown']} exit(s) came while no prices were being recorded, "
            "so their sale price is a guess."))
    if stats["blind"]:
        caveats.insert(0, (
            f"{stats['blind']} trade(s) went more than {_DARK_SEC:.0f}s with no recorded price while "
            "they were open, so a stop there could not be seen."))
    if (cfg.get("crypto15m_sizing_mode") or "fixed") != "fixed" or cfg.get("crypto15m_max_loss_pct"):
        caveats.insert(0, f"Every trade is sized at {contracts} contract(s); your balance-based sizing is not simulated.")
    if cfg.get("crypto15m_runners"):
        caveats.insert(0, "Multi-Run is set up, but this tests the base 15m settings, not each runner.")
    missing = _missing_rule_fields(cfg)
    if missing:
        caveats.insert(0, (
            "Your rules use values that are not recorded, so those conditions "
            f"never match here (0 trades is expected): {', '.join(missing)}"
        ))
    if late:
        # First: it says how far everything below can be trusted.
        caveats.insert(0, (
            these(late) + " are in markets an older version of the app recorded from Kalshi's market "
            "list. Those prices were about 25 seconds old, next to a current coin price, so anything "
            "that follows the coin price looks better here than it can be: by 4 to 11¢ per contract "
            "when measured. Treat a result on them as too good."))
    if never:
        caveats.insert(0, never)
    out = {**_summarize(run.trades, contracts, n_windows, caveats),
           "fills": {**stats, "allFilledCents": all_filled}, "source": source,
           "dataKind": data_kind(stats, source, 0.0 if history or orders else late_share(found, tape_of),
                                  traded=tuple(followed))}
    if history:
        # Which markets were tested which way: with their own trades, or on one price a minute.
        out["historyMarkets"] = history_markets(followed)
    if never:
        out["noVerdict"] = never
    return judged(out)


def _gaps(by_window: dict[str, list[dict]]):
    for ticks in by_window.values():
        es = [e for t in ticks if (e := _row_epoch(t)) is not None]
        yield from (b - a for a, b in zip(es, es[1:]))


def _median(values) -> Optional[float]:
    return sorted(values)[len(values) // 2] if len(values) else None


def _median_gap_sec(by_window: dict[str, list[dict]]) -> Optional[float]:
    return _median(list(_gaps(by_window)))


def _held_bid(row: dict, side: str) -> Optional[float]:
    """Held-side taker-sell price (bid) from a tick, 0..1. Up sells YES at
    yes_bid; down sells NO at no_bid = 1 - yes_ask (single complementary book).
    None when the quote needed isn't recorded, so the caller skips that tick
    instead of marking to a fabricated price."""
    if side == "up":
        b = row.get("yes_bid")
        return float(b) if b and 0.0 < float(b) < 1.0 else None
    ya = row.get("yes_ask")
    if ya and 0.0 < float(ya) < 1.0:
        return round(1.0 - float(ya), 4)
    return None


def _simulate_capturetrail(ticks: list[dict], entry_i: int, side: str,
                           cost: float, params: ct.CTParams,
                           contracts: int) -> Optional[dict]:
    """Walk the ticks AFTER entry, marking the held side to its bid, and let
    CaptureTrail decide the exit. Returns the exit leg {price, at, reason} or
    None if it never fired (caller then holds to settlement).

    entry_mark is the ask we PAID (cost); the mark each tick is the bid we
    could SELL at — so the position is honestly down the spread from the first
    tick, the trail tracks the bid, and the exit books at the bid."""
    state = ct.CTState.open(cost)
    for row in ticks[entry_i + 1:]:
        bid = _held_bid(row, side)
        if bid is None:
            continue
        done, reason = ct.step(state, bid, params)
        if done:
            return {"price": bid, "at": row.get("observed_at"), "reason": reason}
    return None


def replay_capturetrail(cfg: dict, *, env: str = "production",
                        since_days: int = 60) -> dict:
    """Head-to-head: the SAME live entries, booked two ways.

    baseline    — held to settlement (what the live 15m trader does today).
    capturetrail — CaptureTrail's trailing exit walks the window's remaining
                   ticks; if it fires, the trade books at the held-side bid
                   with BOTH an entry and an exit fee; if not, it falls through
                   to settlement identically to the baseline.

    Returns {baseline, capturetrail, delta, params} so the UI/CLI can show the
    difference on the user's own recorded ticks. Same honesty caveats as
    replay() plus the exit-sim ones."""
    cfg = dict(cfg)
    cfg["crypto15m_enabled"] = True
    cfg["crypto15m_model_autopause"] = False
    params = ct.params_from_cfg(cfg, "crypto15m")
    contracts = max(1, int(cfg.get("crypto15m_order_size") or 1))

    by_window = load_windows(env, since_days)

    base_trades: list[dict] = []
    ct_trades: list[dict] = []
    n_windows = 0
    n_ct_exits = 0
    reasons: dict[str, int] = {}
    for ticker, ticks in by_window.items():
        if not crypto15m.asset_enabled(cfg, str(ticks[0].get("asset") or "")):
            continue
        n_windows += 1
        up_won = int(ticks[0].get("up_won") or 0)
        close_iso = str(ticks[0].get("sig_close") or "")
        for i, t in enumerate(ticks):
            asset = tick_to_asset(t, cfg, close_iso)
            try:
                ok, _why = crypto15m_trader.should_enter(
                    asset, cfg, has_open=False, open_count=0,
                )
            except Exception:
                ok = False
            if not ok:
                continue
            side = crypto15m_trader._bought_side(asset, cfg)
            if side not in ("up", "down"):
                break
            cost = asset["upAsk"] if side == "up" else asset["downAsk"]
            if not cost or not (0.0 < float(cost) < 1.0):
                break
            cost = float(cost)
            fee_in = bt.kalshi_fee_per_contract(cost, contracts=contracts)
            won = up_won if side == "up" else (1 - up_won)

            # (A) baseline — held to settlement, single (entry) fee.
            base_pnl = (1.0 - cost - fee_in) if won else (-cost - fee_in)
            base_trades.append({
                "ticker": ticker, "asset": asset["asset"], "side": side,
                "costCents": round(cost * 100, 1), "minsLeft": asset["minsLeft"],
                "won": bool(won), "pnlUsd": round(base_pnl * contracts, 4),
                "at": t.get("observed_at"),
            })

            # (B) CaptureTrail — trail the bid; if it fires, book at bid with an
            # exit fee too; else fall through to settlement (= baseline).
            exit_leg = _simulate_capturetrail(ticks, i, side, cost, params, contracts)
            if exit_leg is not None:
                px = float(exit_leg["price"])
                fee_out = bt.kalshi_fee_per_contract(px, contracts=contracts)
                ct_pnl = px - cost - fee_in - fee_out
                n_ct_exits += 1
                reasons[exit_leg["reason"]] = reasons.get(exit_leg["reason"], 0) + 1
                ct_trades.append({
                    "ticker": ticker, "asset": asset["asset"], "side": side,
                    "costCents": round(cost * 100, 1), "minsLeft": asset["minsLeft"],
                    "won": ct_pnl > 0, "pnlUsd": round(ct_pnl * contracts, 4),
                    "at": t.get("observed_at"), "reason": exit_leg["reason"],
                    "exitCents": round(px * 100, 1),
                })
            else:
                ct_trades.append({**base_trades[-1], "reason": "settled"})
            break  # one trade per window

    base_caveats = [
        "Baseline holds every position to settlement (the live 15m default).",
        f"Ticks are 4-25s apart over {since_days} days of app uptime only.",
        "In-sample: any threshold tuned against this panel is fit to the past.",
    ]
    ct_caveats = [
        "CaptureTrail marks to the held-side BID (yes_bid / 1-yes_ask) — the "
        "position is down the spread from tick 1, and exits book at the bid.",
        "The trail only sees recorded ticks (4-25s apart); a real reversal "
        "between ticks would fill worse. Both legs pay Kalshi's per-order fee.",
        f"CaptureTrail exited {n_ct_exits} of {len(ct_trades)} trades early; "
        f"reasons: {reasons or 'none'}. The rest settled identically to baseline.",
    ] + base_caveats
    if not params.active():
        ct_caveats.insert(0, (
            "CaptureTrail is OFF or has no active trigger in this config — the "
            "two columns are identical. Set crypto15m_ct_enabled + a reversal_pct."
        ))

    base = _summarize(base_trades, contracts, n_windows, base_caveats)
    capt = _summarize(ct_trades, contracts, n_windows, ct_caveats)
    return {
        "baseline": base,
        "capturetrail": capt,
        "delta": {
            "totalPnlUsd": round(capt["totalPnlUsd"] - base["totalPnlUsd"], 2),
            # None when either side made no trade: there is no rate to compare.
            "netEvCentsPerContract": _less(capt["netEvCentsPerContract"], base["netEvCentsPerContract"], 2),
            "winRate": _less(capt["winRate"], base["winRate"], 4),
            "maxDrawdownUsd": round(capt["maxDrawdownUsd"] - base["maxDrawdownUsd"], 2),
            "earlyExits": n_ct_exits,
            "exitReasons": reasons,
        },
        "params": {
            "enabled": params.enabled, "minArmPct": params.min_arm_pct,
            "unarmedStopPct": params.unarmed_stop_pct,
            "reversalPct": params.reversal_pct, "noisePct": params.noise_pct,
            "override": params.override,
        },
    }


def _bucketize(trades: list[dict]) -> dict:
    """Time anatomy: WHERE the profit lives. A strategy that prints in the
    first 12 UTC hours and bleeds in the last 12, or made all its money on
    one lucky day, looks identical in a single total - these buckets are how
    users catch that before arming."""
    by_hour = {h: {"n": 0, "wins": 0, "pnlUsd": 0.0} for h in range(24)}
    by_day: dict[str, dict] = {}
    for t in trades:
        ts = str(t.get("at") or "")
        try:
            hour = int(ts[11:13])
        except (ValueError, IndexError):
            hour = None
        day = ts[:10] if len(ts) >= 10 else None
        if hour is not None:
            b = by_hour[hour]
            b["n"] += 1
            b["wins"] += 1 if t["won"] else 0
            b["pnlUsd"] = round(b["pnlUsd"] + t["pnlUsd"], 4)
        if day:
            d = by_day.setdefault(day, {"n": 0, "wins": 0, "pnlUsd": 0.0})
            d["n"] += 1
            d["wins"] += 1 if t["won"] else 0
            d["pnlUsd"] = round(d["pnlUsd"] + t["pnlUsd"], 4)
    return {
        "byHourUtc": [{"hour": h, **by_hour[h]} for h in range(24)],
        "byDay": [{"day": d, **v} for d, v in sorted(by_day.items())],
    }


def event_cluster(event_ticker, ticker=None) -> str:
    """The name shared by markets that win and lose together: what follows the
    series in Kalshi's event ticker. One game is several events (winner, first
    half, total: KXNCAAFGAME-26DEC24WYOTULN, KXNCAAF1H-26DEC24WYOTULN), and each
    counted as a separate event made a verdict three times too easy to reach.
    Unrelated markets that share a date are merged too, which only makes the
    verdict more careful."""
    if event_ticker:
        return str(event_ticker).split("-", 1)[-1]
    parts = str(ticker or "").split("-")
    return parts[1] if len(parts) > 1 else parts[0]


def _events(trades: list[dict], contracts: int) -> dict[str, list[float]]:
    """{event: [dollars made, contracts, spread its prices call for]}. Trades
    with the same `cluster` are one event; a trade without one stands alone."""
    groups: dict[str, list[float]] = {}
    for i, t in enumerate(trades):
        key = t.get("cluster")
        g = groups.setdefault(str(i if key is None else key), [0.0, 0.0, 0.0])
        n_ct = int(t.get("contracts", contracts) or contracts)
        g[0] += float(t["pnlUsd"])
        g[1] += n_ct
        if t.get("costCents") and t.get("exitReason", "settlement") == "settlement":
            cost = min(1.0, float(t["costCents"]) / 100.0)
            g[2] += n_ct * math.sqrt(cost * (1.0 - cost))
    return groups


_EQUITY_POINTS = 400


def _thin(equity: list[dict], must: tuple = ()) -> list[dict]:
    """The whole curve in at most _EQUITY_POINTS points. Every stretch gives its
    lowest and its highest point, so the first and last trade, the peaks and the
    troughs are all there, with the two points of the largest drop (`must`).
    Sending the last 400 trades alone hid the whole climb of a longer run, or
    its whole crash, next to a drawdown figure worked out on all of it."""
    n = len(equity)
    if n <= _EQUITY_POINTS:
        return equity
    parts = (_EQUITY_POINTS - 4) // 2
    picked = {0, n - 1, *(i for i in must if i is not None)}
    for b in range(parts):
        part = range(b * n // parts, (b + 1) * n // parts)
        picked.add(min(part, key=lambda i: equity[i]["value"]))
        picked.add(max(part, key=lambda i: equity[i]["value"]))
    return [equity[i] for i in sorted(picked)]


def _less(a: Optional[float], b: Optional[float], places: int) -> Optional[float]:
    return None if a is None or b is None else round(a - b, places)


# A range needs this many independent events, and this many on each side.
MIN_EVENTS, MIN_EACH = 30, 10


def _edge_range(trades: list[dict], contracts: int) -> dict:
    """95% range for the per-contract edge, or None when the data can't give one.

    Trades sharing a `cluster` (all coins in one quarter-hour, all signals on
    one event) win and lose together, so the spread is measured between
    clusters; counting them as independent made noise look certain. A sample
    with few losing (or winning) clusters gets no range: ten 97c wins in a row
    have near-zero spread and would read as proof."""
    none = {"evLowCents": None, "evHighCents": None, "tStat": None, "evLowSeCents": None}
    groups = _events(trades, contracts)
    k = len(groups)
    wins = sum(p > 0 for p, _c, _s in groups.values())
    if k < MIN_EVENTS or min(wins, k - wins) < MIN_EACH:
        return none
    size = sum(c for _p, c, _s in groups.values())
    ev = sum(p for p, _c, _s in groups.values()) / size
    se = math.sqrt(k / (k - 1) * sum((p - ev * c) ** 2 for p, c, _s in groups.values())) / size
    if se <= 0:
        return none
    # Student's t for k-1 clusters (series approximation, exact to 0.001 here).
    z, df = 1.95996, k - 1
    q = z + (z**3 + z) / (4 * df) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)
    # A favorite's losses are rare and large, so a lucky sample shows too little
    # spread as well as too much profit. The prices paid say how much there
    # should be: "profitable" has to clear that too.
    priced = math.sqrt(sum(s * s for _p, _c, s in groups.values())) / size
    return {"evLowCents": round((ev - q * max(se, priced)) * 100, 2),
            "evHighCents": round((ev + q * se) * 100, 2),
            "tStat": round(ev / se, 2),
            # What the low end was built from, for a verdict that has to widen
            # it (tries_low_cents).
            "evLowSeCents": round(max(se, priced) * 100, 4)}


def _t_quantile(p: float, df: int) -> float:
    """Student's t at probability p, from the normal one (the same series as
    _edge_range, one term further: this is asked for far tails)."""
    z = NormalDist().inv_cdf(p)
    return (z + (z**3 + z) / (4 * df) + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * df**2)
            + (3 * z**7 + 19 * z**5 + 17 * z**3 - 15 * z) / (384 * df**3))


def tries_low_cents(res: dict, tries: int) -> Optional[float]:
    """The low end of the range when `tries` versions were tested on this data
    and this is the one being looked at. The chance that the BEST of N no-edge
    tries clears a 2.5% bar is up to N times 2.5%, so the bar is moved to
    2.5% / N. That is the most careful reading (versions of one script are much
    alike and share their luck), which is the side to err on before money.
    None when there is no range to widen."""
    ev, se, events = res.get("netEvCentsPerContract"), res.get("evLowSeCents"), int(res.get("events") or 0)
    if tries < 2 or ev is None or not se or events < 2 or res.get("evLowCents") is None:
        return None
    return round(ev - _t_quantile(1.0 - 0.025 / tries, events - 1) * se, 2)


def _summarize(trades: list[dict], contracts: int, n_windows: int,
               caveats: list[str]) -> dict:
    trades = sorted(trades, key=lambda t: str(t.get("at") or ""))
    n = len(trades)
    wins = sum(1 for t in trades if t["won"])
    total = sum(t["pnlUsd"] for t in trades)
    # Per-contract EV must divide by the contracts each trade ACTUALLY sized
    # (replay_main sizes n_ct = fixed_usd/cost per signal, ~2x the flat
    # default at mid prices — the hardcoded denominator inflated the FE
    # "Edge / contract" stat accordingly). Trades without a size fall back
    # to the flat `contracts` (the crypto15m path, which sizes uniformly).
    denom = sum(int(t.get("contracts", contracts) or contracts) for t in trades)
    # No trades: no rate and no edge. 0.0 here was shown as a 0% win rate and a
    # 0.00c edge, numbers nobody produced.
    ev_ct = (total / denom * 100.0) if denom else None
    by_asset: dict[str, dict] = {}
    for t in trades:
        a = by_asset.setdefault(t.get("asset") or "?", {"n": 0, "wins": 0, "pnlUsd": 0.0})
        a["n"] += 1
        a["wins"] += 1 if t["won"] else 0
        a["pnlUsd"] = round(a["pnlUsd"] + t["pnlUsd"], 4)
    equity, run = [], 0.0
    for t in trades:
        run += t["pnlUsd"]
        equity.append({"at": t.get("at"), "value": round(run, 4)})
    max_dd, peak = 0.0, 0.0
    top = drop = None                  # where the largest drop starts and ends
    for i, e in enumerate(equity):
        if e["value"] > peak:
            peak, top = e["value"], i
        if e["value"] - peak < max_dd:
            max_dd, drop = e["value"] - peak, (top, i)
    events = _events(trades, contracts)
    events_won = sum(g[0] > 0 for g in events.values())
    edge = _edge_range(trades, contracts)
    if n < 30:
        caveats = [f"Only {n} trades - far too few for a verdict; treat as anecdote."] + list(caveats)
    elif edge["evLowCents"] is None:
        # The only warning counted trades: 57 trades in 9 quarter-hours got none,
        # and a range that was missing gave no reason.
        caveats = [
            f"No likely range could be given: {n} trades are {len(events)} separate events "
            f"({events_won} made money, {len(events) - events_won} did not), and a range needs "
            f"{MIN_EVENTS} events with {MIN_EACH} winning and {MIN_EACH} losing ones. Trades in the same "
            "quarter-hour, or on the same event, win and lose together and count once. So this result "
            "proves nothing yet, whatever the win rate."] + list(caveats)
    return {
        "n": n, "wins": wins,
        "winRate": round(wins / n, 4) if n else None,
        "netEvCentsPerContract": None if ev_ct is None else round(ev_ct, 2),
        **edge,
        # Independent events (a quarter-hour, a game), not markets: what a
        # verdict may count. eventsLost is every event that made no money.
        "events": len(events), "eventsWon": events_won, "eventsLost": len(events) - events_won,
        "totalPnlUsd": round(total, 2),
        "maxDrawdownUsd": round(max_dd, 2),
        # `contracts` is the order-size setting; this is what the trades held.
        "contracts": contracts, "contractsTraded": denom,
        "windowsScanned": n_windows,
        "byAsset": by_asset,
        "equity": _thin(equity, drop or ()),
        "trades": trades[-50:],
        "caveats": caveats,
        **_bucketize(trades),
    }


# ── The verdict ──────────────────────────────────────────────────────────────
# What a result is worth, said once, here. The screen draws it by `id`
# (BacktestVerdict.tsx) and an agent reads `text`. While each side worked it out
# for itself, the screen said "Not enough data to judge" over numbers an agent
# received bare: 67 trades at a 97% win rate, no range, no reason.

# How far a result on this kind of data was from the full record when measured,
# in cents per contract. A range whose near edge is closer to zero than this
# lies inside the data's own error: it cannot tell a profit from a loss.
# The largest gap of HISTORY_CHECK, taken either way: for one price a minute,
# and for minutes with the market's own trades. Never a figure of its own: the
# second one must not be "3.2, like the first" by assumption.
HISTORY_ERROR_CENTS = max(-HISTORY_CHECK["lowCents"], HISTORY_CHECK["highCents"])
HISTORY_TRADES_ERROR_CENTS = max(-HISTORY_CHECK["trades"]["lowCents"], HISTORY_CHECK["trades"]["highCents"])
LATE_ERROR_CENTS = 11.0      # too good only: old Paper recordings, 4 to 11c measured
_HISTORY_KINDS = ("history", "history-trades", "history-mixed")

VERDICT_TITLES = {
    "no-trades": "No trades to judge",
    "cannot-judge": "Cannot be judged",
    "too-few": "Not enough data to judge",
    "depends-on-fills": "Depends on your fills",
    "within-data-error": "Too close to call on this data",
    "profitable": "Profitable in this data",
    "losing": "Losing in this data",
    "could-be-luck": "Could be luck",
}


LOST_BUT_CLOSE_TITLE = "Lost money in this test, but too close to call"


def _cents(v: float) -> str:
    return f"{'+' if v > 0 else ''}{v:.1f}¢"


def verdict(res: dict, unit: str = "quarter-hour") -> dict:
    """The one judgement of a finished result (its fills attached). `unit` is what
    an independent event is: a "quarter-hour" of 15m markets, or the "event" a
    signal belongs to.

    Never positive on fewer events than a range needs, even if a caller put a
    range in, and never positive or negative inside the data's known error:
    +0.4c on minute candles that are 3c off is not a profit anybody measured."""
    n = int(res.get("n") or 0)
    lo, hi = res.get("evLowCents"), res.get("evHighCents")
    fills = res.get("fills") or {}
    every = fills.get("allFilledCents")
    events, won = int(res.get("events") or 0), int(res.get("eventsWon") or 0)
    lost = events - won
    units = "quarter-hours" if unit == "quarter-hour" else "events"
    kind = (res.get("dataKind") or "recorded") if unit == "quarter-hour" else "signals"
    orders, late = int(fills.get("orders") or 0), int(fills.get("late") or 0)
    # Most filled orders were for more than one contract and were filled with no
    # record of how much was on offer (fills.noSize only counts such orders).
    unsized = int(fills.get("noSize") or 0)
    filled = orders - int(fills.get("unfilled") or 0)
    filled = filled if filled > 0 else n
    assumed = n > 0 and 2 * unsized > filled
    # Different script versions shown a result on this data (backtest_tries),
    # this one included, and the low end of the range when they are allowed for.
    tries = int((res.get("tries") or {}).get("total") or 0)
    low_tries = tries_low_cents(res, tries)
    tried = ""
    # Did a range above zero stay there when the tries were allowed for? None:
    # that is not what decided this verdict. The screen words its paragraph
    # from this and never compares a range with zero itself.
    tries_held: Optional[bool] = None
    # (how much this data can flatter a result, how much it can hide), in cents.
    history = kind in _HISTORY_KINDS
    # Orders in downloaded markets that follow their own trades (tape_kind 'traded').
    traded = int(fills.get("traded") or 0) if history else 0
    if history:
        # A mix carries both errors: by orders or by markets, whichever says less was on trades.
        # Two orders, both in markets with trades, while a third market had one
        # price a minute and got no order, is not a result with the small error.
        followed = res.get("historyMarkets") or {}
        some, rest = int(followed.get("withTrades") or 0), int(followed.get("minutesOnly") or 0)
        # A list that starts part-way in is not "with its trades" here: the
        # orders before it ran on one price a minute (with_trades).
        cut = int(followed.get("partTrades") or 0)
        by_market = some / (some + cut + rest) if some + cut + rest else 0.0
        share = 1.0 if kind == "history-trades" else 0.0 if kind == "history" else (
            min(traded / orders, by_market) if orders else by_market)
        up = down = round(HISTORY_TRADES_ERROR_CENTS * share + HISTORY_ERROR_CENTS * (1.0 - share), 1)
    else:
        # Only the orders in old recordings carry the error, so it is spread over all.
        up, down = (LATE_ERROR_CENTS * late / orders if late and orders else 0.0), 0.0
    if res.get("noVerdict"):
        vid, reason = "cannot-judge", str(res["noVerdict"])
    elif not n:
        vid, reason = "no-trades", "No trades were made, so there is nothing to judge."
    elif lo is None or hi is None or events < MIN_EVENTS or min(won, lost) < MIN_EACH:
        vid = "too-few"
        reason = (f"A likely range needs at least {MIN_EVENTS} separate {units}, with {MIN_EACH} winning "
                  f"and {MIN_EACH} losing ones. This run has {events}: {won} made money and {lost} did not.")
    else:
        span = (f"The likely edge is between {_cents(lo)} and {_cents(hi)} per contract, after fees"
                + (", counting only the fills we can see" if every is not None else ""))
        if every is not None and ((hi < 0 < every) or (lo > 0 > every)):
            vid = "depends-on-fills"
            reason = (f"{span}, but {_cents(every)} if every order had filled: "
                      "the two disagree about profit or loss.")
        elif 0 < lo <= up or 0 > hi >= -down:
            vid = "within-data-error"
            off = ("results on downloaded minute prices were up to about "
                   f"{HISTORY_ERROR_CENTS:.1f}¢ per contract off when checked against real trades"
                   if kind == "history" else
                   "results on downloaded prices with the markets' own trades were up to about "
                   f"{up:.1f}¢ per contract off when checked against the full list of those trades"
                   if kind == "history-trades" else
                   ("some of these downloaded markets have one price a minute and no list of their trades"
                    if rest or not cut else
                    "some of these downloaded markets have their trades only from part-way in and one "
                    "price a minute before that")
                   + f", and for this mix the measured error is about {up:.1f}¢ per contract"
                   if kind == "history-mixed" else
                   f"prices recorded late can flatter this result by up to about {up:.1f}¢ per contract")
            reason = f"{span}, but {off}, so this data cannot tell a profit from a loss."
        elif lo > 0 and low_tries is not None and low_tries <= up:
            # Not above zero, or (up > 0) above zero by less than this data can
            # be off by: the same bar `lo` itself has to clear two lines up.
            vid, tries_held = "could-be-luck", False
            tried = (f"But {tries} versions of a script have been tested on this data, and the best of "
                     f"{tries} tries looks better than it is. Allowing for that many tries the range starts "
                     f"at {_cents(low_tries)}, which is "
                     + ("not above zero." if low_tries <= 0 else
                        f"inside what this data can be off by (about {up:.1f}¢ per contract)."))
            reason = f"{span}. {tried}"
        elif lo > 0:
            vid, reason = "profitable", span + "."
            if low_tries is not None:
                tries_held = True
                tried = (f"It stays above zero (from {_cents(low_tries)}) when the {tries} script versions "
                         "tested on this data are allowed for.")
                reason += " " + tried
        elif hi < 0:
            vid, reason = "losing", span + "."
        else:
            vid = "could-be-luck"
            reason = span + ": the range includes zero, so the same trades fit a loss as well as a profit."
    # Said whenever any order was filled that way; it changes the verdict only
    # when it is most of them. 40 of 80 used to pass without a word.
    if unsized > 0 and n > 0 and vid not in ("cannot-judge", "no-trades"):
        sized = (f"{unsized} of {filled} filled orders were"
                 + " for more than one contract with no record of how much was on offer, so each was "
                 "assumed to fill in full at one price")
        thin = "In a thin market part of such an order costs more or does not fill"
        if assumed and vid == "profitable":
            # A profit that needs every large order filled whole at the best
            # price is not one this data shows. The same id as the other case
            # where the profit hangs on fills nobody saw.
            vid = "depends-on-fills"
            reason = (f"{span}, but {sized}. {thin}, so the profit shown is too high for that size "
                      "and is not proven.")
        else:
            reason += f" Also, {sized}. {thin}."
    equity = res.get("equity") or []
    first, last = (equity[0].get("at"), equity[-1].get("at")) if equity else (None, None)
    scanned = int(res.get("windowsScanned") or 0)
    if kind == "signals":
        data = f"Tested on {scanned} signals the app saved."
    elif kind == "history":
        data = (f"Tested on downloaded history ({scanned} markets): one price a minute. Checked against "
                f"Kalshi's list of every trade on {HISTORY_CHECK['markets']} markets, results were between "
                f"{-HISTORY_CHECK['lowCents']:.1f}¢ per contract below and {HISTORY_CHECK['highCents']:.1f}¢ "
                "above what those trades give.")
    elif kind == "history-trades":
        measured = HISTORY_CHECK["trades"]
        data = (f"Tested on downloaded history ({scanned} markets) with Kalshi's list of every trade: fills "
                "and stops are placed on those trades. Checked against the full list of trades on "
                f"{HISTORY_CHECK['markets']} markets, results were between {-measured['lowCents']:.1f}¢ per "
                f"contract below and {measured['highCents']:.1f}¢ above what that list gives.")
    elif kind == "history-mixed":
        data = (f"Tested on downloaded history ({scanned} markets): "
                + (f"{some} of {some + cut + rest} markets" if some + cut + rest else "some markets")
                + " with Kalshi's list of every trade"
                + (f", {cut} with their trades only from part-way in" if cut else "")
                + (", the others on one price a minute" if rest or not cut else "")
                + (f" ({traded} of {orders} orders were placed where the market's trades are known)"
                   if orders and cut else
                   f" ({traded} of {orders} orders were in a market with its trades)" if orders else "")
                + f". When checked, one price a minute was up to {HISTORY_ERROR_CENTS:.1f}¢ per contract off, "
                f"and with trades {HISTORY_TRADES_ERROR_CENTS:.1f}¢.")
    elif kind == "late-snapshots":
        data = (f"Tested on old recordings ({scanned} markets) whose prices were about 25 seconds late: "
                "results on them are too good.")
    elif kind == "mixed":
        data = (f"Tested on the app's own recordings ({scanned} markets); "
                + (f"{late} of {orders} orders are" if orders else "some are")
                + " in old ones whose prices were about 25 seconds late, which flatters a result.")
    else:
        data = f"Tested on the app's own recordings ({scanned} markets)."
    bare = int(fills.get("noTape") or 0)
    if bare and kind != "signals" and not history:
        # Nothing tells an old late recording from a good one without a tape.
        data += ((f" {bare} of {orders} orders are" if bare < orders else " The orders are")
                 + " in markets with only saved snapshots, where it is not recorded whether the prices "
                 "were current.")
    if first and last:
        a, b = str(first)[:10], str(last)[:10]
        data += f" Trades on {a}." if a == b else f" Trades from {a} to {b}."
    # "too-few" has just said the counts.
    counted = f"{events} separate {units}: {won} made money, {lost} did not." if n and vid != "too-few" else ""
    title = VERDICT_TITLES[vid]
    # A range wholly below zero under "Too close to call" read as "maybe fine":
    # 5570 trades, -$135, -3.4 to -1.8c. The title says which side it was on.
    if vid == "within-data-error" and hi is not None and hi < 0:
        title = LOST_BUT_CLOSE_TITLE
    if tries > 1 and not tried and n:
        tried = f"{tries} versions of a script have been tested on this data."
        counted = f"{counted} {tried}".strip()
    # The newest third of the data, which the tests before it never read.
    held = res.get("part") == "held"
    if held:
        data = "This is the held-back part of the data: a normal test of this period does not read it. " + data
    return {
        "id": vid, "title": title, "reason": reason,
        # Script tests only. tries: versions tested on this data, this one
        # included (None: not counted). triesLowCents: where the range starts
        # when they are allowed for; with lowCents above zero and this at or
        # under it, the verdict is could-be-luck (triesHeld False; True when
        # the profit stayed, None when the tries did not decide).
        "tries": tries or None, "triesLowCents": low_tries, "triesHeld": tries_held, "heldBack": held,
        # Colour follows the verdict and nothing else: good, bad, or a warning.
        "tone": {"profitable": "good", "losing": "bad"}.get(vid, "warn"),
        "events": events, "eventsWon": won, "eventsLost": lost, "eventUnit": unit,
        "needEvents": MIN_EVENTS, "needEach": MIN_EACH,
        "lowCents": lo, "highCents": hi, "allFilledCents": every,
        # True: most filled orders were assumed to fill whole at one price (see
        # reason): sizeAssumedOrders of filledOrders. A profit is then never
        # "profitable", it is "depends-on-fills".
        "sizeAssumed": assumed, "sizeAssumedOrders": unsized, "filledOrders": filled,
        # None: no measured error for this data. bothWays False: it only flatters.
        "dataErrorCents": round(up, 1) if up else None, "dataErrorBothWays": history,
        "data": {"kind": kind, "scanned": scanned, "orders": orders, "lateOrders": late,
                 # Orders in recorded markets with no tape: nothing says whether their prices were late.
                 "bareOrders": bare if kind != "signals" and not history else 0,
                 # Orders in downloaded markets tested on the market's own trades; the
                 # other orders of a history run had one price a minute.
                 "tradeOrders": traded,
                 # Downloaded markets by how they were tested (withTrades, minutesOnly); None for other data.
                 "historyMarkets": res.get("historyMarkets") if history else None,
                 # What this kind of downloaded history was measured against (HISTORY_CHECK):
                 # with trades the figures for trades, else those for one price a minute.
                 # None for other data.
                 "measured": ({"markets": HISTORY_CHECK["markets"],
                               **{k: (HISTORY_CHECK["trades"] if kind == "history-trades" else HISTORY_CHECK)[k]
                                  for k in ("lowCents", "highCents")}} if history else None),
                 "firstTrade": first, "lastTrade": last, "text": data},
        "text": " ".join(x for x in (title + ".", reason, counted, data) if x),
    }


def judged(res: dict, unit: str = "quarter-hour") -> dict:
    """`res` with its verdict attached. Call it last: the verdict reads the
    fills, the data kind and noVerdict."""
    res["verdict"] = verdict(res, unit)
    return res


def _signal_ask(sig: dict, side: str) -> Optional[float]:
    """What the buyer would have paid when the signal was seen, from the quote
    saved with it. None on older rows: nothing was saved."""
    if side == "yes":
        ask = sig.get("yes_ask")
    else:
        bid = sig.get("yes_bid")
        ask = None if not bid else 1.0 - float(bid)
    return float(ask) if ask is not None and 0.0 < float(ask) < 1.0 else None


def _scanner_passes(sig: dict, source: str, cfg: dict) -> bool:
    """The filters the scanner applies before a signal exists. The rows were
    saved under whatever settings applied then, so they are checked again."""
    price = float(sig.get("price") or 0.0)
    if source == "whale":
        return (float(sig.get("dollar_value") or 0.0) >= float(cfg.get("min_whale_usd", 2500))
                and price >= float(cfg.get("min_entry_price_frac", 0.50)))
    if not cfg.get("contrarian_only", True):
        return True
    if (sig.get("direction") or "yes").lower() == "yes":
        return price <= scanner.MOMENTUM_YES_MAX_YES_PRICE
    return price >= scanner.MOMENTUM_NO_MIN_YES_PRICE


def _recorded_signals(since_days: int) -> list[tuple[float, dict, str]]:
    """[(when the bot saw it, row, "whale" or "momentum")], oldest first."""
    signals: list[tuple[float, dict, str]] = []
    with dbmod.get_db() as conn:
        for table, source in (("whale_trades", "whale"), ("alerts", "momentum")):
            for r in conn.execute(
                    f"SELECT * FROM {table} WHERE created_at >= datetime('now', ?)",
                    (f"-{int(since_days)} days",)):
                sig = dict(r)
                seen = sig.get("seen_ms")
                now = float(seen) / 1000.0 if seen else _epoch(sig.get("created_at"))
                if now is not None:
                    signals.append((now, sig, source))
    signals.sort(key=lambda s: s[0])
    return signals


def _payout(sig: dict) -> Optional[float]:
    """What the held side was paid, 0..1, or None while unknown. Some markets
    settle at a fraction, where neither side is simply right."""
    paid = sig.get("resolved_price")
    if paid is None:
        paid = sig.get("outcome_correct")
    return float(paid) if sig.get("resolved") and paid is not None else None


def _won(payout: float, pnl: float) -> bool:
    return payout >= 0.99 or (payout > 0.01 and pnl > 0)


def _passing(signals: list, cfg: dict):
    """The signals the live gates let through: (when, row, source, local time)."""
    import trader as trader_mod
    offset = timedelta(minutes=int(cfg.get("trading_timezone_offset_min", 0) or 0))
    for now, sig, source in signals:
        if not _scanner_passes(sig, source, cfg):
            continue
        try:
            ok, _why = trader_mod.should_trade(sig, source, cfg)
        except Exception:
            ok = False
        local = datetime.fromtimestamp(now, timezone.utc) + offset
        if ok and not trader_mod._is_blocked_by_trading_hours(cfg, now=local)[0]:
            yield now, sig, source, local


def signals_to_price(cfg: dict, *, since_days: int = 60) -> list[tuple[str, float]]:
    """The moments replay_main would like Kalshi's real prices and trades for."""
    import trader as trader_mod
    waits = cfg.get("order_style") == "limit_mid"
    most_usd = float(cfg["hard_max_position_usd"])
    if cfg.get("sizing_mode") == "fixed":
        most_usd = min(most_usd, float(cfg.get("fixed_trade_usd", 5.0) or 0.0))

    def enough(sig: dict, source: str) -> bool:
        """The saved book alone fills the largest order these settings send."""
        offers = _offers(sig, trader_mod._signal_cost_cents(sig, source)[0])
        return offers == [] or bool(offers) and offers[0][1] >= most_usd * 100.0 / offers[0][0]
    return [(sig["ticker"], now) for now, sig, source, _l in _passing(_recorded_signals(since_days), cfg)
            if waits or not enough(sig, source)]


def _offers(sig: dict, side: str) -> Optional[list[tuple[float, float]]]:
    """[(cents, contracts)] on offer to a buyer of `side`, cheapest first, from the
    book saved with the signal. None when it was not saved."""
    try:
        levels = json.loads(sig.get("book_levels") or "null")
        return None if levels is None else [
            (round(100.0 - p, 1), n) for p, n in sorted(levels["no" if side == "yes" else "yes"], reverse=True)]
    except (ValueError, TypeError, KeyError):
        return None


def _take(offers: list[tuple[float, float]], limit_c: float, n: int) -> tuple[int, float]:
    """(contracts, dollars) an order for `n` buys on arrival. Offers can be parts
    of a contract; the order book counts, not how many offers it takes."""
    left, spent = float(n), 0.0
    for price, size in offers:
        if price > limit_c + 1e-6 or left <= 0:
            break
        got = min(left, size)
        left, spent = left - got, spent + got * price / 100.0
    whole = int(n - left + 1e-6)
    return whole, spent * whole / (n - left) if whole else 0.0


class _Account:
    """The money of the main bot: sized, capped and stopped by the rules
    execute_signal and _is_blocked_by_daily_risk use."""

    def __init__(self, cfg: dict, cash: float) -> None:
        self.cfg, self.cash, self.start = cfg, cash, cash
        self.open: list[dict] = []
        self.day, self.day_start = None, cash

    def _tied(self) -> float:
        return sum(p["cost"] for p in self.open)

    def total(self) -> float:
        return self.cash + self._tied()      # open positions at cost, as live counts them

    def advance(self, now: float, day: str) -> None:
        for p in self.open:
            if p["waiting"] and min(p["stops"], p["until"]) <= now:      # the unfilled rest was cancelled
                self.cash += p["waiting"]
                p["cost"], p["waiting"] = p["cost"] - p["waiting"], 0.0
            if p["until"] <= now:
                self.cash += p["back"]
        self.open = [p for p in self.open if p["until"] > now]
        if day != self.day:
            self.day, self.day_start = day, self.total()

    def stopped(self) -> bool:
        cfg, today = self.cfg, self.total() - self.day_start
        limits = [v for v in (float(cfg.get("stop_loss_on_day", 0) or 0),
                              -float(cfg.get("stop_loss_on_day_pct", 0) or 0) * self.day_start) if v < 0]
        goal = float(cfg.get("take_profit_on_day", 0) or 0)
        return bool(limits) and today <= max(limits) or 0 < goal <= today

    def size_usd(self, edge: float) -> float:
        import trader as trader_mod
        cfg, total = self.cfg, self.total()
        return min(trader_mod._compute_position_usd(self.cash, edge, cfg),
                   total * float(cfg["max_total_exposure_fraction"]) - self._tied(),
                   self.cash - total * float(cfg["min_cash_reserve_fraction"]))


# A resting order pays a quarter of the fee on sports and most other markets.
_MAIN_MAKER_COEFF = 0.0175


def _rest_mid(moment, side: str, ask_c: int, now: float, expires: float, n: int) -> tuple[int, int]:
    """(price in cents, contracts filled) for a bid halfway between the best
    prices, priced as _compute_limit_price_cents does."""
    bid = moment.bid(side, now)
    if bid:
        bid_c = math.floor(bid * 100 + 1e-6) if moment.tenths() else round(bid * 100)
    limit = max(1, min(99, (ask_c + bid_c) // 2)) if bid else ask_c
    queue, got = moment.tape.rest("up" if side == "yes" else "down", limit / 100.0, n, now), 0
    while got < n and (hit := queue.next(expires)) is not None:
        got += hit[1]
    return limit, got


SIGNALS_OFF_CAVEAT = ("Whale and momentum signals are switched off in these settings, so the bot trades "
                      "nothing now. This test ran with both switched on, to show what it would have done.")


def replay_main(cfg: dict, *, since_days: int = 60,
                slippage_cents: float = 1.0, bankroll: Optional[float] = None) -> dict:
    """The main bot's backtest. How many contracts were on offer is saved with
    newer signals only. For the older ones it runs twice: orders fill in full, and
    orders get only what later trades prove was there. The truth is in between,
    so the second result is told next to the first. Each run has its own account, so
    they can take different trades."""
    # Both signal switches are off on a new install (7.0.0). Tested as they
    # are, the bot trades nothing, on the page Settings sends people to BEFORE
    # they switch one on. So such settings are tested with both on, and the
    # result says so first.
    both_on = not (cfg.get("trade_whales") or cfg.get("trade_momentum") or cfg.get("trade_convergence"))
    if both_on:
        cfg = {**cfg, "trade_whales": True, "trade_momentum": True}
    out, assumed = _run_main(cfg, since_days, slippage_cents, bankroll, proven_only=False)
    if assumed:
        low, _ = _run_main(cfg, since_days, slippage_cents, bankroll, proven_only=True)
        n, had = (sum(t["contracts"] for t in r["trades_all"]) for r in (low, out))
        total = low["totalPnlUsd"]
        out["caveats"].insert(0, (
            f"{assumed} of {out['n']} trades are assumed to buy every contract ({had:,} in all), because how many "
            "were on offer was not saved. The same test with only the contracts that later trades prove were there: "
            + (f"{low['n']} trades, {n:,} contracts, {low['netEvCentsPerContract']:+.1f}¢ per contract, "
               f"{'-' if total < 0 else '+'}${abs(total):,.2f}." if low["n"] else "no trades.")
            + " Expect something between the two. New signals save the contracts on offer."))
    if both_on:
        out["caveats"].insert(0, SIGNALS_OFF_CAVEAT)
    out.pop("trades_all")
    return judged(out, "event")


def _run_main(cfg: dict, since_days: int, slippage_cents: float, bankroll: Optional[float],
              proven_only: bool) -> tuple[dict, int]:
    """Replay recorded whale prints + momentum alerts through the live
    trader.should_trade gates AND the live position limits, in time order.

    The limits are the point: a busy game prints dozens of whale signals, the
    live bot buys that market once, and this used to buy it every time — so one
    result was counted dozens of times. A slot is held from the signal until
    the market resolved.

    The price paid is the one saved with the signal, or Kalshi's own around that
    second when it was downloaded (market_history.Moment)."""
    import trader as trader_mod
    signals = _recorded_signals(since_days)
    moment_at = market_history.moments()
    speed = latency.summary()
    delay = speed["delayMs"] / 1000.0 if speed else 0.0

    max_open = int(cfg["max_open_positions"])
    max_event = int(cfg["max_positions_per_event"])
    max_day = None if cfg.get("unlimited_daily_new_positions") else int(cfg["max_daily_new_positions"])
    lo_c, hi_c = cfg["min_entry_price_cents"], min(cfg["max_entry_price_cents"], 99)
    max_slip = int(cfg.get("max_entry_slippage_cents", 0) or 0)
    style = cfg.get("order_style", "limit_cross")
    waits_sec = float(cfg.get("order_expiration_sec") or math.inf)      # None: never cancelled
    account = _Account(cfg, float(bankroll or cfg.get("paper_bankroll_usd") or 1000.0))

    trades: list[dict] = []
    per_day: dict[str, int] = {}
    limited = pending = unpriced = moved = unsold = quoted = priced = guessed_mid = 0
    unfilled = partial = stopped = broke = assumed = booked = cut_off = 0
    scanned = sum(_payout(sig) is not None for _now, sig, _source in signals)
    for now, sig, source, local in _passing(signals, cfg):
        payout = _payout(sig)
        settled = payout is not None
        side, sig_cents = trader_mod._signal_cost_cents(sig, source)
        ask, offers = _signal_ask(sig, side), _offers(sig, side)
        if ask is None and sig.get("book_ms"):
            unsold += 1            # the book was read and nobody was selling
            continue
        moment = moment_at(sig["ticker"], now)
        from_moment = moment is not None and (ask is None or style == "limit_mid")
        if ask is None and moment is not None:
            ask = moment.ask(side, now + delay)
            if ask is None:
                unsold += 1
                continue
        if ask is None and source == "momentum":
            # The alert's own price can be five minutes old. Assuming it was
            # still there booked trades the live bot would have refused.
            unpriced += 1
            continue
        paid_c = ask * 100.0 if ask is not None else sig_cents + slippage_cents
        if ask is None:
            limit_c = paid_c
        elif from_moment and not moment.tenths():
            limit_c = round(paid_c)        # worked out between two prices; the real one was whole
        else:
            limit_c = min(99, trader_mod.reach_cents(paid_c))
        if not lo_c <= limit_c <= hi_c:
            continue
        if max_slip > 0 and limit_c > sig_cents + max_slip:
            moved += 1
            continue
        if style == "market":      # sized on the most it may pay, as live does
            limit_c = trader_mod.market_top_cents(sig_cents, cfg)
        event = sig.get("event_ticker") or ""
        day = local.strftime("%Y-%m-%d")
        account.advance(now, day)
        if account.stopped():
            stopped += 1
            continue
        if (len(account.open) >= max_open
                or (max_day is not None and per_day.get(day, 0) >= max_day)
                or (event and sum(p["event"] == event for p in account.open) >= max_event)
                or any(p["key"] == (sig["ticker"], side) for p in account.open)):
            limited += 1
            continue
        usd = account.size_usd(trader_mod._compute_edge(sig, source))
        if usd < 1.0 or account.cash < 5.0:
            broke += 1
            continue
        wanted = max(1, int(usd * 100.0 / limit_c + 1e-9))
        until = _epoch(str(sig.get("settled_at") or sig.get("resolved_at") or "").replace("T", " "))
        until = until if settled and until else math.inf
        sent, stops = now + delay, min(now + waits_sec, until)
        parts: list[tuple[int, float, float]] = []       # (contracts, cents, fee rate)
        if style == "limit_mid":
            if moment is not None:
                limit_c, got = _rest_mid(moment, side, limit_c, sent, stops, wanted)
                parts = [(got, float(limit_c), _MAIN_MAKER_COEFF)]
            else:
                guessed_mid += 1
                parts = [(wanted, paid_c, bt.DEFAULT_FEE_COEFF)]
        else:
            at_once = shown = 0
            if offers is not None:
                booked += 1
                at_once, spent = _take(offers, limit_c, wanted)
                shown = sum(n for px, n in offers if px <= limit_c + 1e-6)
                if at_once:
                    parts.append((at_once, 100.0 * spent / at_once, bt.DEFAULT_FEE_COEFF))
            elif not proven_only:
                at_once = wanted
                parts.append((wanted, paid_c, bt.DEFAULT_FEE_COEFF))
            if at_once < wanted and moment is None:
                cut_off += 1
            elif at_once < wanted:
                came = min(wanted - at_once, moment.came(side, limit_c, sent, stops, shown))
                # With no saved book, these are the offers the order would have met.
                parts.append((came, paid_c, bt.DEFAULT_FEE_COEFF) if offers is None
                             else (came, float(limit_c), _MAIN_MAKER_COEFF))
        n_ct = sum(n for n, _c, _f in parts)
        if not n_ct:
            unfilled += 1
            # The order holds its slot until it is cancelled.
            account.open.append({"key": (sig["ticker"], side), "event": event,
                                 "until": stops, "cost": 0.0, "back": 0.0, "waiting": 0.0})
            continue
        partial += n_ct < wanted
        paid_c = sum(n * c for n, c, _f in parts) / n_ct
        cost = paid_c / 100.0
        fee = sum(n * bt.kalshi_fee_per_contract(c / 100.0, f, n) for n, c, f in parts if n) / n_ct
        # An accepted signal that hasn't resolved still holds its slot: the
        # live bot would be sitting in it. settled_at is when the market paid
        # out; resolved_at only when the app noticed.
        waiting = (wanted - n_ct) * limit_c / 100.0      # money the unfilled rest holds on to
        spent = (cost + fee) * n_ct + waiting
        account.cash -= spent
        account.open.append({"key": (sig["ticker"], side), "event": event, "cost": spent,
                             "back": (payout or 0.0) * n_ct, "waiting": waiting, "stops": stops,
                             "until": until})
        per_day[day] = per_day.get(day, 0) + 1
        if not settled:
            pending += 1
            continue
        assumed += style != "limit_mid" and offers is None and at_once == wanted
        quoted += ask is not None
        priced += from_moment
        pnl = payout - cost - fee
        trades.append({
            "ticker": sig.get("ticker"), "asset": sig.get("category") or source,
            "side": side, "costCents": round(paid_c, 1), "minsLeft": None,
            "won": _won(payout, pnl),
            "pnlUsd": round(pnl * n_ct, 4),
            "contracts": n_ct, "at": sig.get("created_at"),
            "cluster": event_cluster(event, sig.get("ticker")),
        })

    caveats = []
    if quoted < len(trades):
        caveats.append(
            f"{len(trades) - quoted} of {len(trades)} trades are assumed to fill at the signal price "
            f"+{slippage_cents:.0f}¢, because the market price at that moment was not saved. "
            "Download the real prices to replace that guess.")
    if priced:
        caveats.append(
            f"{priced} of {len(trades)} trades use Kalshi's own prices around that second. Checked "
            "on 15m crypto markets, half were within 0.1¢ and one in ten was 2¢ or more off.")
    caveats += [
        f"Starts with ${account.start:,.2f} and sizes every order as the bot does, with your exposure cap, "
        "cash reserve and daily limits. The daily loss stop here counts settled trades only.",
        f"{limited} more signal(s) passed your filters but were skipped, as live would skip them: "
        "already in that market, or at the open, per-event or daily position limit.",
        "Signals exist only for times the app was running, and tuning filters on them fits the past.",
        "The max-resolution-days setting is not simulated.",
    ]
    if stopped:
        caveats.insert(0, f"{stopped} signal(s) came after a daily loss or profit limit had stopped the bot.")
    if broke:
        caveats.insert(0, f"{broke} signal(s) were skipped because too little cash was free.")
    if unfilled or partial:
        caveats.insert(0, (
            f"{unfilled} order(s) never filled and {partial} filled only in part"
            + (". Your exact place in line is not public, so this is an estimate." if style == "limit_mid" else
               ", because too few contracts were on offer at the order's price.")))
    if (unfilled or partial) and waits_sec > market_history.KNOWN_SEC:
        caveats.append(f"Trades are known for about {market_history.KNOWN_SEC // 60} minutes after each signal. Your "
                       "orders wait longer than that, so more of them may fill than shown.")
    if booked:
        caveats.append(f"{booked} order(s) bought from the order book saved with the signal, price by price.")
    if cut_off:
        caveats.append(f"{cut_off} order(s) were larger than what was on offer, and what came later was not "
                       "downloaded. Download the real prices to count it.")
    if moved:
        caveats.insert(0, (
            f"{moved} signal(s) were skipped because your order price would be more than {max_slip}¢ "
            "above the signal price. Live skips them too."))
    if unsold:
        caveats.insert(0, f"{unsold} signal(s) were skipped because nobody was selling at that moment.")
    if unpriced:
        caveats.insert(0, (
            f"{unpriced} momentum alert(s) were left out: the market price at that moment was not saved, "
            "so the result would be a guess."))
    whales = [s for _now, s, source in signals if source == "whale"]
    if whales and cfg.get("trade_whales", True):
        least = min(float(s.get("dollar_value") or 0.0) for s in whales)
        cheapest = min(float(s.get("price") or 0.0) for s in whales)
        if float(cfg.get("min_whale_usd", 2500)) < 0.9 * least:
            caveats.insert(0, (
                f"The smallest whale trade saved is ${least:,.0f}. Smaller ones were never saved, "
                "so your lower minimum cannot be tested yet."))
        if float(cfg.get("min_entry_price_frac", 0.50)) < cheapest - 0.02:
            caveats.insert(0, (
                f"No whale trades below {cheapest * 100:.0f}¢ were saved, "
                "so your lower minimum price cannot be tested yet."))
    if cfg.get("trade_convergence"):
        caveats.insert(0, "Convergence trades are on, but they are not tested here.")
    if pending:
        caveats.insert(0, f"{pending} accepted trade(s) have not settled yet. They hold a slot but are left out of the results.")
    out = _summarize(trades, 1, scanned, caveats)
    out["dataKind"] = "recorded"       # the app's own signals; never candles or old snapshots
    if guessed_mid:
        # These bids rest between the best prices, and whether anyone came to
        # them was not recorded. The numbers are for buying at once instead.
        out.update(evLowCents=None, evHighCents=None, tStat=None, noVerdict=(
            "Your order style waits for a better price, and the data does not show which of those "
            "orders would have filled. Download the real prices to test it. These numbers are for buying "
            "straight away."))
    out["trades_all"] = trades
    return out, assumed
