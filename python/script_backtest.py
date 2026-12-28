"""Backtest a user strategy script over recorded or downloaded 15m markets.

Same data, order handling and fees as `replay.py`, but the entry decision comes
from the script's `decide(ctx)` instead of the built-in gates, inside the limits
script_engine enforces live. `state` persists across the whole run and
`on_start` / `on_fill` / `on_settle` fire when live would fire them.

Structurally order-free: this module never imports kalshi_api and the
sandbox exposes no order functions — decide() returns data, the harness
does the accounting. A backtest cannot place an order by construction.
"""
from __future__ import annotations

import math
import time
from array import array
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional

import backtest as bt
import backtest_tries
import crypto15m
import latency
import market_history
import outside_data
import price_tape
import replay
import script_sandbox

# Hard wall-clock cap for one backtest run; hit it and the payload comes
# back partial + flagged rather than wedging the RPC until timeout.
MAX_RUN_SECS = 240.0
# One number for the test and for live (script_engine imports this one). The
# test used to allow 20 ms where live allows 50: a loop that took 25 ms ran
# live, but stopped the backtest at a random market, with a caveat saying that
# live would switch the script off too.
DECIDE_BUDGET_MS = 50.0
# A day of quarter-hours of own recordings. The number is replay's (pick_source);
# this is only the name older callers and tests use.
ENOUGH_WINDOWS = replay.ENOUGH_WINDOWS


def sanitize_intent(raw: Any) -> tuple[Optional[dict], Optional[str]]:
    """Coerce whatever decide() returned into a clean order intent, or a
    human-readable rejection. Shared by backtest and the live engine so the
    two can never disagree on the contract.

    take_profit_pct 0 and stop_loss_cents 0 mean "none", as None and a missing
    key do: the key is left out of the intent, which is an order with no
    take-profit / no stop. In manage() 0 has always cleared a target, and the
    row-level checks read 0 as off (crypto15m_trader.should_stop_loss); here
    it was "malformed", so a script written with STOP = 0 for "no stop" was
    switched off on its first order, live too. Only an exact 0: 0.4 is still
    refused, never rounded down to "no stop" where the script asked for one.

    A size of 0 is still refused. Leaving it out would send the default size,
    an order the script did not ask for."""
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        return None, f"decide() returned {type(raw).__name__}, expected dict or None"
    side = str(raw.get("side") or "").lower()
    if side not in ("up", "down"):
        return None, f"intent side must be 'up' or 'down', got {raw.get('side')!r}"
    price = raw.get("price")
    if price != "ask":
        try:
            price = int(price)
        except (TypeError, ValueError, OverflowError):     # int(1e999): a script's own bug, not ours
            return None, "intent price must be \"ask\" or an integer 1-99 (cents)"
        if not (1 <= price <= 99):
            return None, f"intent price {price}c out of range 1-99"
    out: dict[str, Any] = {"side": side, "price": price}
    if raw.get("size") is not None:
        try:
            size = int(raw["size"])
        except (TypeError, ValueError, OverflowError):
            return None, "intent size must be an integer"
        if size < 1:
            return None, (f"intent size {size} must be 1 or more (leave size out for the "
                          "default size; return None to place no order)")
        out["size"] = size
    if raw.get("take_profit_pct") is not None and raw["take_profit_pct"] != 0:
        try:
            tpp = float(raw["take_profit_pct"])
        except (TypeError, ValueError):
            return None, "take_profit_pct must be a number (e.g. 0.15 = +15%)"
        if not (0.0 < tpp <= 10.0):
            return None, f"take_profit_pct {tpp} out of range (0, 10] (0 or None = no take-profit)"
        out["take_profit_pct"] = tpp
    if raw.get("stop_loss_cents") is not None and raw["stop_loss_cents"] != 0:
        try:
            slc = int(raw["stop_loss_cents"])
        except (TypeError, ValueError, OverflowError):
            return None, "stop_loss_cents must be an integer 1-99 (0 or None = no stop)"
        if not (1 <= slc <= 99):
            # What the script gave: 0.4 is cut to 0 above, and "0 out of range"
            # beside "0 = no stop" would send its author looking for a bug here.
            return None, (f"stop_loss_cents {raw['stop_loss_cents']} out of range: whole cents "
                          "1-99 (0 or None = no stop)")
        out["stop_loss_cents"] = slc
    if raw.get("reason") is not None:
        out["reason"] = str(raw["reason"])[:200]
    return out, None


def sanitize_manage(raw: Any) -> tuple[Optional[dict], Optional[str]]:
    """Coerce whatever manage() returned into a clean action, or a rejection.
    None / "hold" = keep holding; "sell" (or {"action":"sell"}) = flatten the
    whole position at the bid now; {"action":"update", take_profit_pct?,
    stop_loss_cents?} = retune the exit targets (0 clears one)."""
    if raw is None or raw == "hold":
        return None, None
    if raw == "sell":
        return {"action": "sell"}, None
    if not isinstance(raw, dict):
        return None, f"manage() returned {type(raw).__name__}, expected None/'hold'/'sell'/dict"
    action = str(raw.get("action") or "").lower()
    if action == "sell":
        return {"action": "sell"}, None
    if action != "update":
        return None, f"unknown manage action {raw.get('action')!r}"
    out: dict[str, Any] = {"action": "update"}
    if "take_profit_pct" in raw:
        try:
            tpp = float(raw["take_profit_pct"] or 0.0)
        except (TypeError, ValueError):
            return None, "take_profit_pct must be a number (0 clears it)"
        if not (0.0 <= tpp <= 10.0):
            return None, f"take_profit_pct {tpp} out of range [0, 10]"
        out["take_profit_pct"] = tpp
    if "stop_loss_cents" in raw:
        try:
            slc = int(raw["stop_loss_cents"] or 0)
        except (TypeError, ValueError):
            return None, "stop_loss_cents must be an integer 0-99 (0 clears it)"
        if not (0 <= slc <= 99):
            return None, f"stop_loss_cents {slc} out of range 0-99"
        out["stop_loss_cents"] = slc
    return out, None


def sanitize_signal_action(raw: Any) -> tuple[Optional[dict], Optional[str]]:
    """decide_signal() contract: None = skip; True (or {"follow": True,
    "sizeUsd"?}) = follow the signal's own side with follower economics.
    Scripts FILTER and SIZE signals — they can't flip sides (side-flipped
    fills aren't derivable from the recorded data, so they'd be
    unbacktestable)."""
    if raw is None or raw is False:
        return None, None
    if raw is True:
        return {"follow": True}, None
    if not isinstance(raw, dict):
        return None, f"decide_signal() returned {type(raw).__name__}, expected None/True/dict"
    if not raw.get("follow"):
        return None, None
    out: dict[str, Any] = {"follow": True}
    if raw.get("sizeUsd") is not None:
        try:
            sz = float(raw["sizeUsd"])
        except (TypeError, ValueError):
            return None, "sizeUsd must be a number"
        if not (1.0 <= sz <= 100_000.0):
            return None, f"sizeUsd {sz} out of range [1, 100000]"
        out["sizeUsd"] = sz
    return out, None


def signal_to_js(sig: dict, source: str) -> dict:
    """The dict handed to decide_signal(signal) — shared by the live engine
    and the backtest so they can never drift. Confidence/edge/cost come from
    the same helpers the main engine's gates use."""
    import trader as trader_mod
    try:
        _, cost_cents = trader_mod._signal_cost_cents(sig, source)
    except Exception:
        cost_cents = None
    try:
        edge = trader_mod._compute_edge(sig, source)
    except Exception:
        edge = None
    ts = str(sig.get("created_at") or "")
    hour = None
    try:
        hour = int(ts[11:13])
    except (ValueError, IndexError):
        pass
    price = sig.get("price")
    direction = (sig.get("direction") or "yes").lower()
    if source == "momentum" and direction == "no" and price is not None:
        price = 1.0 - float(price)   # cost of the signal's actual side
    return {
        "source": source,
        "ticker": sig.get("ticker") or "",
        "category": sig.get("category") or "",
        "title": sig.get("title") or sig.get("yes_sub_title") or "",
        "price": float(price) if price is not None else None,
        "side": sig.get("taker_side") or sig.get("direction") or "",
        "dollarValue": sig.get("dollar_value"),
        "confidence": float(sig.get("confidence") or 0.0),
        "edgePts": edge,
        "costCents": cost_cents,
        "signalType": sig.get("signal_type") or "",
        "hourUtc": hour,
        "createdAt": ts,
    }


# ───────── what a script is handed, live and here ───────────────────────────

# Every key of a live snapshot asset, from the snapshot's own list, plus the
# trend fields it only adds while indicators are switched on. Both sides start
# from this, so ctx["x"] can never be a KeyError on one side only: the test
# lacked six keys that live has and stopped on the first read of one.
#
# CTX_KEYS is THE list of ctx fields. The guide (script_docs.FIELD_DOCS and
# CTX_KNOWN), the warnings on saving and llms.txt all read it, so a real field
# can no longer be called "not a ctx field" by one of them.
CTX_KEYS = tuple(crypto15m._blank_asset({"asset": None, "series": None}, None)) + (
    "vwap1h", "ema12", "sma20", "sma50", "priceVsVwapPct", "ema12VsSma20Pct",
    "ema1VsSma5Pct", "velocity1mPct", "change5mPct", "change15mPct")
_CTX_NONE = dict.fromkeys(CTX_KEYS)
# What live fills in and no recording holds. Always None in a backtest; the
# result says so when the script read one. THE list of live-only fields: the
# guide, the warnings on saving, the app's field list and llms.txt mark a
# field as live-only from this and from nothing else.
LIVE_ONLY = ("open15mUsd", "openMarketCount", "quoteSource", "quoteMs", "yesBidSize", "yesAskSize",
             "spotSource")
# What the app's own recordings hold and downloaded history does not
# (outside_data): None in a test on history, filled in a test on recordings
# made since 7.0.0. The guide and llms.txt mark them from this.
RECORDED_ONLY = outside_data.RECORDED_ONLY
# None live as well whenever there is a market, so never worth a warning.
_EMPTY_LIVE_TOO = {"error"}


class _LiveCtx(dict):
    """The live ctx. With indicators switched off the snapshot carries no trend
    fields (vwap1h, ema12VsSma20Pct and the others): ctx["ema12"] then reads
    None, as the guide says, where it used to be a KeyError that switched the
    script off. The keys themselves stay absent, so ctx.get("ema12", 0.0) still
    answers 0.0 as it always did: filling them in with None made that read
    None, the comparison after it raised, and a script that had run for weeks
    was switched off while holding positions."""
    __slots__ = ()

    def __missing__(self, key: Any) -> Any:
        if key in _CTX_NONE:
            return None
        raise KeyError(key)


def live_ctx(asset: dict, portfolio: dict) -> dict:
    """decide(ctx) / manage(position, ctx) as the live engine builds it."""
    return _LiveCtx({**asset, "portfolio": portfolio})


def backtest_ctx(asset: dict, portfolio: dict) -> dict:
    """The same ctx in a backtest: every field is a key, None when no recording
    holds it, so a read of one can be noted and named in the result."""
    return {**_CTX_NONE, **asset, "portfolio": portfolio}


def portfolio_ctx(balance_usd: Optional[float], open_positions: list, open_count: int,
                  today_pnl_usd: float) -> dict:
    """ctx["portfolio"], live and in a backtest. The test once had a fifth key,
    totalPnlUsd: a total-loss stop written with it worked in every backtest and
    never live (.get), or switched the script off on its first live tick ([])."""
    return {"balanceUsd": balance_usd, "openCount": open_count,
            "openPositions": open_positions, "todayPnlUsd": round(today_pnl_usd, 2)}


def position_lite(pid: Any, ticker: Any, asset: Any, side: Any, contracts: int,
                  avg_entry_cents: Optional[float], status: Any, pnl_usd: Optional[float] = None,
                  exit_reason: Optional[str] = None, won: Any = None) -> dict:
    """The position dict on_fill / on_settle and portfolio["openPositions"] get,
    live and in a backtest."""
    return {"id": pid, "ticker": ticker, "asset": asset, "side": side, "contracts": contracts,
            "avgEntryCents": avg_entry_cents, "status": status, "pnlUsd": pnl_usd,
            "exitReason": exit_reason, "won": won}


class _Ctx(dict):
    """The same dict, which also notes each field the script read and whether it
    held a value. What a script reads cannot be told from its text: the scan for
    `ctx["x"]` missed every read made in a helper, `def pick(c): c["x"]`.

    Kept to a few lines on purpose: under the sandbox every line here is a step
    of the script's own budget, about a microsecond a read."""
    __slots__ = ("_reads",)

    def __getitem__(self, key: Any) -> Any:
        value = dict.__getitem__(self, key)
        return self._reads[value is None].add(key) or value     # add() is None

    def get(self, key: Any, default: Any = None) -> Any:
        if key not in self:
            return self._reads[2].add(key) or default           # not a ctx field at all
        value = dict.__getitem__(self, key)
        return self._reads[value is None].add(key) or value


# ───────── 15m markets: decide() and manage() ───────────────────────────────

# Script positions ignore the app-wide stop and take-profit: only the script's
# own exits count (script_engine._SCRIPT_MGMT_SNAPSHOT).
_EXIT_CFG = {
    "crypto15m_exit_threshold": 0.0, "crypto15m_stop_loss_pct": 0.0,
    "crypto15m_take_profit_cents": 0, "crypto15m_stop_slippage_cents": 0,
}


class _DailyLoss:
    """The per-script daily loss stop. Live switches the script off until the
    user turns it on again; here that is assumed to happen the next day."""

    def __init__(self, cfg: dict) -> None:
        cap = cfg.get("script_daily_loss_usd")
        self.cap = float(cap) if cap is not None else 25.0     # 0 = off, as live
        self.pnl: dict[str, float] = {}
        self.off_days: set[str] = set()

    @staticmethod
    def day(at: float) -> str:
        return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%d")

    def add(self, at: float, pnl_usd: float) -> None:
        day = self.day(at)
        self.pnl[day] = self.pnl.get(day, 0.0) + pnl_usd

    def today(self, now: float) -> float:
        return self.pnl.get(self.day(now), 0.0)

    def blocks(self, now: float) -> bool:
        day = self.day(now)
        if self.cap > 0 and self.pnl.get(day, 0.0) <= -self.cap:
            self.off_days.add(day)
        return day in self.off_days


class _ScriptReplay(replay._Replay):
    """A script in place of the built-in gate. Orders, fills, exits, the tape
    and the order delay are the 15m replay's own; this adds what
    script_engine.run_tick does around them.

    Everything runs in time order across all coins. Playing one market to its
    end before starting the next handed the script a result while the other
    coins of the same quarter-hour, which mostly settle the same way, were
    still open to bet on."""

    def __init__(self, script: "script_sandbox.CompiledScript", cfg: dict, *,
                 deadline: float, downloaded: bool = False, **kw: Any) -> None:
        super().__init__({**cfg, **_EXIT_CFG}, **kw)
        # taped / snapshots / late / printed / noSize / noTrades / noTape are the
        # 15m replay's own counts, kept the same way here (see _order).
        # asked: decide() calls. answered: those that returned an order.
        # notSent: orders that could not be sent at all (see _order). With
        # none of them, "0 trades" could not be told apart: a rule that never
        # passed, and a rule that passed while nobody was selling.
        self.st.update(scriptExit=0, refused=0, asked=0, answered=0, notSent=0)
        self.script, self.deadline, self.downloaded = script, deadline, downloaded
        self.arb_min = float(cfg.get("crypto15m_arb_min_edge_cents", 1.0) or 0.0)
        # Fields the script read with a value, read empty, and names it asked
        # for that are no ctx field.
        self.reads: tuple[set, set, set] = (set(), set(), set())
        self.closest = math.inf               # fewest minutes left the script was shown
        self.ids = 0
        self.default_size = self.contracts
        self.max_size = max(1, int(cfg.get("script_max_contracts") or 20))
        self.max_cents = int(cfg.get("script_max_entry_cents") or 97)
        self.max_open = int(cfg.get("script_max_open") or 2)
        # The script engine asks once every script_poll_sec. The base set this
        # clock to the 15m bot's own pace; a minimum gap of half a pass asked
        # the script more often than live does on dense recordings.
        self.pace = replay.LookClock(float(cfg.get("script_poll_sec") or 5))
        self.loss = _DailyLoss(cfg)
        self.error: Optional[str] = None
        self.partial = False
        # Set to the error when the script failed between two minute ends of a
        # downloaded market on a value that is only known at a minute's end
        # there (replay.paced_rows). From then on it is asked at minute ends
        # only, as it was before trades were downloaded: a script that ran on
        # one price a minute must not die on the finer data.
        self.minute_only: Optional[str] = None
        # Orders the script asked for on a look between two minute ends in
        # which it had read a value that is empty there (BETWEEN_UNKNOWN), and
        # those values. `ctx["deltaPct"] or 0` does not fail, so such a script
        # was asked in between and traded on a move of 0 that nobody measured,
        # while the result said its rule was "decided once a minute".
        self.unseen_orders = 0
        self.unseen_fields: set[str] = set()
        self.seen: set[str] = set()           # markets the script could look at
        # A held-back check plays the whole period and reports its newest part
        # alone (run). split_at: when the first held-back market opens.
        # st_split: the counts as they stood then, so the part's own orders
        # can be told from the ones before it.
        self.split_at: Optional[float] = None
        self.st_split: Optional[dict] = None
        self.attempted: set[str] = set()      # one order per market, as live
        self.slots: dict[str, dict] = {}      # orders the script has not seen the end of
        self.refused: list[dict] = []         # orders over the price cap, not reported yet
        self.outcomes: dict[str, tuple] = {}  # ticker -> (when live would know, pnl, won, reason)

    @property
    def over(self) -> bool:
        return self.partial or self.error is not None

    def feed(self, by_window: dict, snaps: list, asset_of: Callable) -> None:
        super().feed(by_window, [], asset_of)      # registers the markets
        for now, rows in snaps:
            if self.over and not self.live:
                return
            self._catch_up(now)
            if self.split_at is not None and self.st_split is None and now >= self.split_at:
                self.st_split = dict(self.st)
            rows = [(k, t) for k, t in rows if k in self.meta and now < self.meta[k]["close"]]
            for ticker, t in rows:
                if ticker in self.live:
                    self._on_tick(ticker, t, now, asset_of)
            # A script that died leaves its open positions to the engine.
            # due() moves the clock, so it comes last: only a snapshot the
            # script would really be asked on counts as a look.
            between = bool(rows) and all(t.get("between") for _k, t in rows)
            if self.over or not rows or (between and self.minute_only) or not self.pace.due(now):
                continue
            if time.perf_counter() > self.deadline:
                self.partial = True
                continue
            self.looked = now
            self.seen.update(k for k, _t in rows)
            try:
                self._script_pass(now, rows, asset_of)
            except script_sandbox.ScriptError as e:
                if between and self.reads[1] & set(replay.BETWEEN_UNKNOWN):
                    self.minute_only = str(e)
                else:
                    self.error = str(e)

    # ── one pass of the script engine ──

    def _call(self, hook: str, *args: Any) -> Any:
        return self.script.call(hook, *args, budget_ms=DECIDE_BUDGET_MS)

    def _script_pass(self, now: float, rows: list, asset_of: Callable) -> None:
        self._deliver(now)
        if self.downloaded:
            self.closest = min(self.closest, *(t.get("mins_left") or math.inf for _k, t in rows))
        if self.loss.blocks(now):
            return
        portfolio = portfolio_ctx(None, [self._lite(s) for s in self.slots.values()],
                                  len(self.slots), self.loss.today(now))
        # A look between two minute ends keeps its own list of what was read,
        # so an order can be set against what the script read for it.
        between = self.downloaded and all(t.get("between") for _k, t in rows)
        reads = (set(), set(), set()) if between else self.reads
        asked = self.ids

        def ctx(ticker: str, t: dict) -> dict:
            out = _Ctx(backtest_ctx(self._as_live(t, asset_of(ticker, t)), portfolio))
            out._reads = reads
            return out

        try:
            self._ask_script(now, rows, asset_of, ctx)
        finally:
            if between:
                for mine, here in zip(self.reads, reads):
                    mine |= here               # also when the script failed: feed() reads them
                blind = reads[1] & set(replay.BETWEEN_UNKNOWN)
                if blind and self.ids > asked:
                    self.unseen_orders += self.ids - asked
                    self.unseen_fields |= blind

    def _ask_script(self, now: float, rows: list, asset_of: Callable, ctx: Callable) -> None:
        if "manage" in self.script.hooks:
            for ticker, t in rows:
                pos = self.live.get(ticker)
                if pos is not None and pos["status"] == "filled":
                    self._manage(pos, t, now, ctx(ticker, t))
        ask = [(k, t) for k, t in rows if k not in self.attempted]
        while ask and len(self.slots) < self.max_open:
            i, answer = self.script.first_answer(
                "decide", [ctx(k, t) for k, t in ask], budget_ms=DECIDE_BUDGET_MS)
            self.st["asked"] += min(i + 1, len(ask))
            if i == len(ask):
                break
            intent, err = sanitize_intent(answer)
            if err:
                raise script_sandbox.ScriptError(f"malformed intent: {err}")
            (ticker, t), ask = ask[i], ask[i + 1:]
            if intent is not None:
                self.st["answered"] += 1
                self._order(ticker, t, now, asset_of(ticker, t), intent)

    def _deliver(self, now: float) -> None:
        """Fills and results reach the script when live would have seen them."""
        heard = not self.loss.blocks(now)      # a script that is off hears nothing
        ended = [{**self._lite(s), "status": "canceled", "exitReason": "script_refused"}
                 for s in self.refused]
        self.refused.clear()
        for ticker, slot in list(self.slots.items()):
            pos = self.live.get(ticker)
            filled = ticker in self.outcomes or (pos is not None and pos["status"] != "resting")
            if filled and not slot["told"]:
                slot["told"] = True
                if heard:
                    self._call("on_fill", self._lite(slot), self.script.state)
            if filled:
                if ticker not in self.outcomes or self.outcomes[ticker][0] > now:
                    continue
                at, pnl, won, reason = self.outcomes.pop(ticker)
                self.loss.add(at, pnl)
                end = {"status": "settled", "pnlUsd": pnl, "won": won, "exitReason": reason}
            elif pos is None:
                end = {"status": "canceled", "exitReason": "unfilled_expired"}
            else:
                continue
            del self.slots[ticker]
            ended.append({**self._lite(slot), **end})
        for lite in ended if heard else ():
            self._call("on_settle", lite, self.script.state)

    @staticmethod
    def _lite(slot: dict) -> dict:
        """What the script may know about its order: never a result that has not
        been published yet."""
        order, cents = slot["order"], slot["cost_cents"]
        return position_lite(slot["id"], order["ticker"], order["asset"], order["side"],
                             slot.get("got", 0), cents, "submitted" if cents is None else "filled")

    def _as_live(self, t: dict, asset: dict) -> dict:
        """The recorded snapshot with the fields live works out on the spot. The
        ones no recording holds (LIVE_ONLY) stay None."""
        spot, strike, arb = asset.get("spotUsd"), asset.get("strikeUsd"), asset.get("arbEdgeCents")
        return {**asset,
                # 'open' = Kalshi had not published the strike yet. Live then puts
                # its own first price in strikeUsd; here that guess is left out.
                "strikeSource": "open" if t.get("strike_unknown") else ("kalshi" if strike is not None else None),
                "deltaUsd": abs(spot - strike) if spot is not None and strike is not None else None,
                "arbSignal": None if arb is None else arb >= self.arb_min}

    def _manage(self, pos: dict, t: dict, now: float, ctx: dict) -> None:
        bid = replay._held_bid(t, pos["side"])
        cost = pos["cost"]
        act, err = sanitize_manage(self._call("manage", {
            "ticker": pos["ticker"], "asset": pos["asset"], "side": pos["side"],
            "contracts": pos["contracts"], "avgEntryCents": pos["avg_entry_cents"],
            "curBidCents": round(bid * 100, 1) if bid is not None else None,
            "minsLeft": dict.get(ctx, "minsLeft"),       # our read, not the script's
            "tpPct": pos["tp_pct"], "slCents": pos["sl_cents"],
            "unrealizedPct": round((bid - cost) / cost, 4) if bid is not None else None,
        }, ctx))
        if err:
            raise script_sandbox.ScriptError(f"manage(): {err}")
        if act is None:
            return
        if act["action"] == "sell":
            self._sell(pos, bid, now)      # nobody to sell to: the script is asked again
            return
        if "take_profit_pct" in act:
            pos["tp_pct"] = act["take_profit_pct"] or None
        if "stop_loss_cents" in act:
            pos["sl_cents"] = act["stop_loss_cents"] or None

    # ── orders ──

    def _order(self, ticker: str, t: dict, now: float, asset: dict, intent: dict) -> None:
        """script_engine._place_intent, with the recorded market on the other end."""
        side, close = intent["side"], self.meta[ticker]["close"]
        ask = replay._side_ask(asset, side)
        if intent["price"] == "ask":
            if ask is None:
                self.st["notSent"] += 1
                return                     # nothing to buy: live asks again later
            limit_c = int(round(ask * 100)) + 1
        else:
            limit_c = int(intent["price"])
        size = min(int(intent.get("size") or self.default_size), self.max_size)
        order = {"ticker": ticker, "asset": asset.get("asset"), "side": side,
                 "status": "resting", "limit": limit_c / 100.0, "contracts": size,
                 "tp_pct": intent.get("take_profit_pct"),
                 "sl_cents": intent.get("stop_loss_cents"),
                 "minsLeft": asset.get("minsLeft"), "tape": None,
                 "seen": now + self.delay, "expires": close - self.cancel_lead,
                 # Asks replay to count it in noSize when it FILLS with no record
                 # of the size on offer (_unsized). Counting at the send put
                 # orders that never filled into "assumed to fill in full".
                 "unsized": False}
        self.ids += 1
        slot = {"order": order, "told": False, "cost_cents": None, "id": self.ids}
        if limit_c > self.max_cents:
            self.attempted.add(ticker)
            self.st["refused"] += 1
            self.refused.append(slot)
            return
        if close - now < 10.0:             # the same order-time guard as live
            self.st["notSent"] += 1
            return
        self.attempted.add(ticker)
        self.slots[ticker] = slot
        self.st["orders"] += 1
        tape = order["tape"] = self.tape_of(ticker) if self.tape_of is not None else None
        # What its fills and exits rest on, under the name replay counts it by
        # (replay.tape_kind; a minute's path is "history" and is not counted).
        kind = order["kind"] = replay.tape_kind(tape, now)
        if kind in self.st:
            self.st[kind] += 1
        self.st["noTape"] += tape is None
        if tape is not None:
            since = tape.prints_from_ms
            traded = since is not None and now * 1000.0 >= since
            if kind in ("snapshots", "late"):
                self.snap_gaps.append(tape.spacing_sec or 0.0)
                self.st["noTrades"] += not traded
            # Sizes or trades on the tape: the queue estimate decides this fill.
            self.queued = self.queued or traded or tape.has_sizes
        self._send(order, ask, order["seen"], t.get("observed_at"))

    def _sell(self, pos: dict, bid: Optional[float], now: float) -> None:
        tape = pos["tape"]
        # A tape that is behind the row the script just read cannot price the
        # sale (replay._behind): the script sold on a 30c bid and got the 49c
        # the tape still held. With the close, the last rows of an order book
        # recording do not count as a hole.
        if (tape is not None and tape.quote_at(now) != (None, None)
                and not replay._behind(tape, now, self.meta[pos["ticker"]]["close"])):
            bid = replay._bid_at(tape, pos["side"], now)
            if bid is not None:
                pos.update(status="exiting", reason="script_exit", ask=replay._sell_limit(bid))
                self._sell_arrives(pos, now)
        elif bid is not None:
            pos["reason"] = "script_exit"
            self._off_tape(pos)            # sold at the snapshot's price, size unseen
            self._sold(pos, bid, now)

    # ── what the script gets to know about them ──

    def _fill(self, o: dict, at: Any, cost: float, coeff: float, n: Optional[int] = None) -> dict:
        out = super()._fill(o, at, cost, coeff, n)
        cents = round(out["cost"] * 100, 1)
        self.slots[o["ticker"]].update(cost_cents=cents, got=out["got"])
        return {**out, "avg_entry_cents": cents}

    def _sold(self, pos: dict, price: float, sent: float,
              coeff: float = bt.DEFAULT_FEE_COEFF, n: Optional[int] = None) -> bool:
        pos["known"] = sent + self.poll        # the next look at the order
        done = super()._sold(pos, price, sent, coeff, n)
        if done and pos["reason"] == "script_exit":     # counted as a take-profit
            self.st["takeProfit"] -= 1
            self.st["scriptExit"] += 1
        return done

    def _book(self, pos: dict, pnl: float, won: bool, reason: str) -> None:
        super()._book(pos, pnl, won, reason)
        known = (self.meta[pos["ticker"]]["close"] + replay.SETTLE_LAG_SEC
                 if reason == "settlement" else pos["known"])
        self.outcomes[pos["ticker"]] = (known, round(pnl * pos["contracts"], 4), won, reason)


def _pick_source(env: str, since_days: int, assets: Optional[list],
                 notes: Optional[list] = None) -> str:
    """"recorded" or "history" for a test whose source nobody chose. The rule is
    replay.pick_source, the same one the 15m test uses: there is no second copy.

    `notes` gets a line for the result when downloaded history was picked while
    some of the user's own recordings are old late ones (replay.late_share):
    those are why they did not count, and a user who sees "downloaded" beside
    days of own recordings is owed the reason."""
    source = replay.pick_source(env, since_days, assets)
    if source == "history" and notes is not None:
        markets = replay._settled_markets(env, since_days, assets)
        own = len({m["close"] for m in markets})
        late = round(own * replay.late_share(markets))
        if late:
            notes.append(
                f"About {late} of your {own} recorded quarter-hours do not count as your own recordings: an "
                "older version of the app recorded them from Kalshi's market list, with prices about 25 "
                "seconds old, which flatters a script that follows the coin. Downloaded history is used "
                "instead.")
    return source


def _coin_gap_note(tally: dict) -> Optional[str]:
    """The coins whose downloaded coin price is patchy, for a script. Which
    coins and how much is market_history's own sentence (coin_gap_caveat); the
    rest of that sentence is about the built-in bot's minimum-move check, which
    a script does not have."""
    text = market_history.coin_gap_caveat(tally)
    if not text:
        return None
    return (text.partition(". ")[0] + ". Coinbase lists no trade there, so the coin price, the move from "
            "the strike, the trend values and modelProb are missing or a minute old for the script in those "
            "minutes. Trust results for these coins less.")


def _found(env: str, since_days: int, assets: Optional[list], downloaded: bool) -> list[dict]:
    return (market_history.markets(since_days, assets) if downloaded
            else replay._settled_markets(env, since_days, assets))


def _history(env: str, since_days: int, assets: Optional[list], paths: Optional[dict] = None,
             step: float = 5.0, followed: Optional[list] = None,
             until: Optional[float] = None) -> Iterator[tuple]:
    """(markets, snapshots, markets with the bot's own price checks), a few hours
    at a time: two months of an always-on PC do not fit in memory. With `paths`,
    downloaded markets, whose price paths are left in it for the orders. A
    market whose trades were downloaded follows them, with a row every `step`
    seconds for the script to be asked on (replay.with_trades); `followed`
    counts [such markets, all of them, those whose list starts part-way in].
    `until`: only markets that close before it (the held-back part starts there)."""
    found = _found(env, since_days, assets, paths is not None)
    if until is not None:
        found = [m for m in found if m["close"] < until]
    for part in replay._chunks(found, replay._CHUNK):
        if paths is not None:
            by_window, tapes, n, cut = replay.with_trades(
                *market_history.load(part, prints=True), {m["ticker"]: m["close"] for m in part}, step)
            if followed is not None:
                followed[0] += n
                followed[1] += len(tapes)
                followed[2] += cut
            paths.clear()                          # orders keep the path they need
            paths.update(tapes)
            decided = 0
        else:
            by_window = replay._read_ticks(env, since_days, part)
            decided = replay._with_decisions(by_window)
        snaps = replay._snapshots(by_window)
        if assets is None:
            replay._stamp_cross_fields(snaps)      # needs every coin
        yield by_window, snaps, decided


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run(cfg: dict, code: str, *, trusted: bool = False,
        env: str = "production", since_days: int = 60, source: Optional[str] = None,
        held_back: bool = False) -> dict:
    """Backtest `code` over finished 15m markets. Returns the standard
    Crypto15mBacktest payload extended with scriptLogs / scriptError.
    `source`: "recorded", "history" (downloaded), or None to pick.

    The newest third of the quarter-hours is held back (backtest_tries): a
    normal test stops before it. `held_back` True is the deliberate check on
    it: the whole period is played, so the script arrives there with the state
    it would have, and the result is the held-back part's alone."""
    started = time.perf_counter()
    cfg = dict(cfg)
    contracts = max(1, int(cfg.get("crypto15m_order_size") or 1))

    def _compile() -> "script_sandbox.CompiledScript":
        s = script_sandbox.CompiledScript("backtest", code, trusted=trusted)
        s.call("on_start", s.state, budget_ms=DECIDE_BUDGET_MS)
        return s

    try:
        script = _compile()
    except script_sandbox.ScriptError as e:
        return replay.judged({**replay._summarize([], contracts, 0, [f"The script could not start: {e}"]),
                              "scriptError": str(e), "scriptLogs": []})

    # Every coin is read, whichever ones trade: peersAgree and marketBias compare
    # them all, and live always fills them in. Whether a script reads them was
    # guessed from its text, and the same rule written in a helper function was
    # tested with both fields empty: 467 trades at -1.3c became 524 at +0.8c.
    trading = [a for a in crypto15m.ALL_ASSETS if crypto15m.asset_enabled(cfg, a)]
    notes: list[str] = []
    if source not in ("recorded", "history"):
        source = (_pick_source(env, since_days, trading, notes)
                  if "decide" in script.hooks else "recorded")
    paths: Optional[dict] = {} if source == "history" else None
    tape_of = price_tape.loader(cache_size=2 * replay._CHUNK) if paths is None else paths.get
    speed = latency.summary()
    delay = speed["delayMs"] / 1000.0 if speed else 0.0
    gaps = array("f")
    decided = 0
    coin_gaps: dict[str, list[int]] = {}      # downloaded minutes with no current coin price
    # Downloaded markets: that follow their trades from the open, all of them,
    # and that follow them only from part-way in (replay.with_trades).
    followed = [0, 0, 0]
    step = float(cfg.get("script_poll_sec") or 5)
    # Where the held-back part starts (None: too little data to hold any back),
    # from every quarter-hour of the period, whichever coins trade.
    closes = (sorted({m["close"] for m in _found(env, since_days, None, paths is not None)})
              if "decide" in script.hooks else [])
    cut = backtest_tries.split(closes)
    held_back = bool(held_back and cut is not None)

    def _play(s: "script_sandbox.CompiledScript", first: bool) -> _ScriptReplay:
        nonlocal decided
        sim = _ScriptReplay(s, cfg, deadline=started + MAX_RUN_SECS, tape_of=tape_of,
                            delay=delay, assume_filled=not first, downloaded=paths is not None)
        if held_back:
            sim.split_at = cut - backtest_tries.QUARTER_SEC
        # A script with only signal or supervisor hooks has no market replay.
        # A normal test stops where the held-back part starts.
        stop = {} if held_back or cut is None else {"until": cut}
        for by_window, snaps, n in (_history(env, since_days, None, paths, step, followed if first else None,
                                             **stop)
                                    if "decide" in s.hooks else ()):
            if first:
                decided += n
                gaps.extend(replay._gaps(by_window))
                if paths is not None:      # of the coins that trade, as the 15m test counts them
                    # Of the minutes themselves: a row in between never has a coin price.
                    market_history.count_coin_gaps(
                        {k: [r for r in rows if not r.get("between")] for k, rows in by_window.items()
                         if rows and rows[0].get("asset") in trading}, coin_gaps)
            sim.feed(by_window, snaps, replay._asset_reader(by_window, cfg, share=True))
            if sim.over and not sim.live:
                break
        sim.finish()
        return sim

    def _held(s: _ScriptReplay) -> list[dict]:
        """The trades in held-back markets (all of them in a normal test's
        terms: it has none there)."""
        return ([t for t in s.trades if s.meta[t["ticker"]]["close"] >= cut] if held_back else s.trades)

    sim = _play(script, True)
    if held_back:
        # From here on `sim` speaks for the held-back part only: its trades,
        # its markets, and the orders counted after the split. The counts of
        # the older part were the same test's a moment ago and are not its result.
        reached = sim.st_split is not None
        before = sim.st_split if reached else dict(sim.st)
        sim.st = {k: v - before.get(k, 0) for k, v in sim.st.items()}
        sim.seen = {k for k in sim.seen if sim.meta[k]["close"] >= cut}
        sim.trades = _held(sim)
    st, n_windows = sim.st, len(sim.seen)
    all_filled = None
    # Only with time left for it: a second run that gets cut off tells nothing.
    if st["unfilled"] and not sim.over and time.perf_counter() - started < MAX_RUN_SECS * 0.45:
        # The other end of the range: the same script if every order had filled.
        every = _play(_compile(), False)
        if not every.over:
            all_filled = replay._summarize(_held(every), contracts, n_windows, [])["netEvCentsPerContract"]
    if st["unfilled"] and not sim.over and all_filled is None:
        # Without this line the screen shows the result as if no order had gone
        # unfilled: the comparison just disappears.
        notes.append(
            f"{st['unfilled']} order(s) did not fill, and the result if every order had filled could not "
            "be worked out in the time left. So how much this result depends on your fills is not known.")

    out = replay._summarize(sim.trades, contracts, n_windows, notes + _caveats(
        sim, script, cfg, n_windows, decided, replay._median(gaps), speed, since_days,
        downloaded=paths is not None, coin_gaps=coin_gaps, traded=tuple(followed)))
    out["source"] = source
    out["fills"] = {**st, "allFilledCents": all_filled}
    # What the result was made on, for the verdict (replay.data_kind). With no
    # order to count, a sample of the markets says whether they were recorded late.
    out["dataKind"] = replay.data_kind(st, source, (
        replay.late_share(replay._settled_markets(env, since_days, trading), tape_of)
        if paths is None and not st["orders"] and "decide" in script.hooks else 0.0), traded=tuple(followed))
    if paths is not None:
        # Which markets were tested which way: with their own trades, or on one price a minute.
        out["historyMarkets"] = replay.history_markets(followed)
    out["scriptError"] = sim.error
    if held_back and not reached:
        # Cut off (time, or an error) in the older part: the held-back part was
        # never played. Zero trades here is not "no trades in it", and nothing
        # was shown, so it is not a look either (no `tested`).
        out["noVerdict"] = ("The test stopped before it reached the held-back part, so there is no result "
                            "for it. Nothing was read from it.")
    elif held_back:
        out["caveats"] = list(out.get("caveats") or []) + [
            "The trades, the result and the order counts are the held-back part's. Notes about gaps, "
            "prices and days the script was switched off cover the whole period that was played."]
    if closes and "decide" in script.hooks:
        work = [c for c in closes if cut is None or c < cut]
        held = [c for c in closes if cut is not None and c >= cut]
        shown = held if held_back else work
        # What this answer is a result on: backtest_tries counts tries by it.
        out["part"] = "held" if held_back else "work" if cut is not None else "all"
        if not out.get("noVerdict"):
            out["tested"] = {"part": out["part"], "fromTs": shown[0] - backtest_tries.QUARTER_SEC,
                             "toTs": shown[-1], "quarterHours": len(shown)}
        out["heldBack"] = ({
            "available": True, "shown": held_back,
            "quarterHours": len(held), "from": _iso(held[0] - backtest_tries.QUARTER_SEC), "to": _iso(held[-1]),
            "fromTs": held[0] - backtest_tries.QUARTER_SEC, "toTs": held[-1],
            "workQuarterHours": len(work), "workFrom": _iso(work[0] - backtest_tries.QUARTER_SEC),
            "workTo": _iso(work[-1]),
            "text": (
                f"This is the result on the held-back part alone: the newest {len(held)} quarter-hours "
                f"({_iso(held[0])[:10]} to {_iso(held[-1])[:10]}), which a normal test of this period does "
                "not read. The script "
                "was played through the older part first, so it arrives with the state it would have. "
                "Every version checked here is counted, and a part many versions were checked on is no "
                "longer unseen data."
                if held_back else
                f"This test ran on the older {len(work)} quarter-hours ({_iso(work[0])[:10]} to "
                f"{_iso(work[-1])[:10]}). The newest {len(held)} ({_iso(held[0])[:10]} to {_iso(held[-1])[:10]}) "
                "were held back and not read. Check a script you mean to keep on them once, when you "
                "have stopped changing it: a result that holds there was not fitted to it.")}
            if cut is not None else {
            "available": False, "shown": False, "quarterHours": 0, "haveQuarterHours": len(closes),
            "needQuarterHours": backtest_tries.MIN_SIDE * backtest_tries.HELD_ONE_IN,
            "text": (
                f"No data was held back: this period has {len(closes)} quarter-hours and holding back the "
                f"newest third needs {backtest_tries.MIN_SIDE * backtest_tries.HELD_ONE_IN}. So nothing "
                "here says whether the result holds on data the script was not tuned on.")})
    replay.judged(out)
    if "decide" not in script.hooks:
        # No 15m test was run. Zeros at this level read as "0 trades, $0.00", a
        # strategy that was tested and never traded: nobody produced those
        # numbers, so they are None, with a line that says where the result is.
        where = ("Its result is in signalResult." if "decide_signal" in script.hooks else
                 "It has no decide_signal() either, so nothing was tested.")
        why = "This script has no decide(), so no 15m markets were tested. " + where
        out.update(dict.fromkeys(("winRate", "netEvCentsPerContract", "totalPnlUsd", "maxDrawdownUsd",
                                  "source", "dataKind")),
                   **({"historyMarkets": None} if "historyMarkets" in out else {}),
                   note=why + " The numbers at this level are empty: they are not a result.")
        out["verdict"].update(reason=why, text="No trades to judge. " + why)
        out["verdict"]["data"]["text"] = "No 15m markets were tested."
    logs = script.drain_logs()
    # Whale/momentum signal replay (decide_signal hook) — separate economics,
    # reported as its own payload beside the crypto result.
    if "decide_signal" in script.hooks and not sim.error:
        try:
            out["signalResult"] = _replay_signals(
                # A fresh copy: this starts at the first signal again, and the one
                # that played the 15m markets already knows how they all ended.
                (follower := _compile()), cfg, since_days=since_days, started=started)
            logs += follower.drain_logs()
        except script_sandbox.ScriptError as e:
            out["signalResult"] = {**replay._summarize([], 1, 0, [f"decide_signal() failed: {e}"]),
                                   "scriptError": str(e)}
        replay.judged(out["signalResult"], "event")
    out["scriptLogs"] = logs[-200:]
    return out


def _caveats(sim: _ScriptReplay, script: "script_sandbox.CompiledScript", cfg: dict,
             n_windows: int, decided: int, gap: Optional[float],
             speed: Optional[dict], since_days: int, downloaded: bool = False,
             coin_gaps: Optional[dict] = None, traded: Optional[tuple] = None) -> list[str]:
    st = sim.st
    orders, taped, printed = st["orders"], st["taped"], st["printed"]
    snaps, late = st["snapshots"], st["late"]
    bare = orders - taped - printed - snaps - late
    if downloaded:
        bare = 0                                   # a minute's path is no recording
    spacing = f" about {gap:.0f}s apart" if gap else ""
    # Fields the script read that never once held a value in this data.
    empty = sorted(sim.reads[True] - sim.reads[False] - _EMPTY_LIVE_TOO)
    out: list[str] = []
    if sim.error:
        out.append(f"The script stopped with an error: {sim.error}. The results end there. "
                   + ("Live, an error switches the script off too, but this one may come from a value "
                      f"that is empty only in this test: {', '.join(empty)}." if empty else
                      "Live, the same error switches the script off."))
    if sim.partial:
        until = (datetime.fromtimestamp(sim.looked, timezone.utc).strftime("%Y-%m-%d")
                 if math.isfinite(sim.looked) else "no day at all")
        out.append(f"PARTIAL RESULT: the test hit its {MAX_RUN_SECS:.0f}s limit after {n_windows} markets. "
                   f"It covers your history up to {until}. Pick fewer days or simplify the script.")
    if n_windows == 0 and "decide" in script.hooks and not sim.error:
        out.append(f"No finished 15m markets were found in the last {since_days} days. "
                   "Download prices, or let the app record some while it runs.")
    elif downloaded:
        # After an error the run stops reading (run._play), so what it knows of
        # the data is the first hours only: `traded` counts those markets and
        # `closest` is where the script died. A script that failed on its first
        # look was told "The trades of these markets were not downloaded" (52
        # of the 2009 had them) and that its last look was 14 minutes before
        # the close, and its author went looking for a data problem. The error
        # is the result then; the verdict still says what data this was.
        whole = not sim.error
        # What the data is and how far it was from real trades when measured:
        # replay's sentences, the same ones the 15m test gives.
        if whole:
            out += replay.history_caveats(script=True, traded=traded)
            # Only when the script read a trend value or the model: they are
            # Coinbase's here and Hyperliquid's in the running bot.
            other_source = market_history.indicator_source_caveat(sim.reads[False] | sim.reads[True])
            if other_source:
                out.append(other_source)
        if sim.unseen_orders:
            fields = sorted(sim.unseen_fields)
            out.append(
                f"{sim.unseen_orders} order(s) were asked for on a look between two minute ends in which the "
                f"script read {', '.join(fields)}. {'That value is' if len(fields) == 1 else 'Those values are'} "
                "empty there in this data. If the script turns an empty value into a number (for example "
                f"ctx[\"{fields[0]}\"] or 0), those orders were decided on a number nobody measured. Check for "
                "None and return nothing, and the rule is decided at the end of each minute.")
        if sim.minute_only:
            fields = sorted(sim.reads[1] & set(replay.BETWEEN_UNKNOWN))
            out.append(
                f"The script failed between two minute ends ({sim.minute_only}). In this data "
                f"{', '.join(fields)} {'is' if len(fields) == 1 else 'are'} only known at the end of a minute "
                "and empty in between, so from there the script was only asked at minute ends. Live these "
                "values can be empty too (a failed price fetch) and the same error switches the script off: "
                "check them for None first.")
        if whole and 1.0 <= sim.closest < math.inf:
            out.append("The final minute is not in this data: the script's last look at a market is "
                       f"{sim.closest:.0f} minute(s) before it closes, and settlePrints is always 0. "
                       "A rule for the last minute cannot fire here, so no trades from such a rule "
                       "says nothing about it.")
        # Only when the script read one: what it reads cannot be told from its
        # text, so the reads the test itself saw decide.
        coarse = [f for f in replay.HISTORY_COARSE_FIELDS if f in sim.reads[False] | sim.reads[True]]
        if coarse and whole:
            out.append(
                f"The script read {' and '.join(coarse)}. In downloaded history "
                + ("these values come from finished minutes; live they include the minute still forming, "
                   "and the two often disagree. Do not judge a rule that uses them on downloaded history."
                   if len(coarse) > 1 else
                   "this value comes from finished minutes; live it includes the minute still forming, "
                   "and the two often disagree. Do not judge a rule that uses it on downloaded history."))
        thin = _coin_gap_note(coin_gaps or {}) if whole else None
        if thin:
            out.append(thin)
    if not downloaded and not sim.error:       # as above: only of a run that read all its data
        # Only when the script read one, as above: the reads the test saw decide.
        rebuilt = replay.backfill_caveat(list(sim.meta), sim.reads[False] | sim.reads[True])
        if rebuilt:
            out.append(rebuilt)
    if "decide" in script.hooks and not sim.error and not orders and st["asked"]:
        # "No trades were made" had no number behind it: asked and never
        # answered, or answered and nothing could be sent.
        out.append(
            f"decide() was called {st['asked']} time(s) and returned an order {st['answered']} time(s). "
            + ("So no order was sent. To see why, log() the values the script compares: the lines "
               "come back in scriptLogs." if not st["answered"] else
               f"None was sent: {st['refused']} refused by the price limit, {st['notSent']} with nothing "
               "to send (an \"ask\" order while nobody was selling that side, or under 10 seconds to "
               "the close)."))
    if late:
        out.append(
            (f"{late} of {orders} orders are" if late < orders else "These orders are")
            + " in markets an older version of the app recorded from Kalshi's market list. Those prices "
            "were about 25 seconds old, next to a current coin price, so a script that follows the coin "
            "looks better here than it can be: by 4 to 11¢ per contract when measured.")
    if sim.reads[2]:
        out.append(
            f"The script asked for names that are not ctx fields: {', '.join(sorted(map(str, sim.reads[2])))}. "
            "They are empty live too, so a check on one never passes.")
    if empty and not sim.error:
        never = [f for f in empty if f in LIVE_ONLY]
        own = [f for f in empty if f in RECORDED_ONLY]
        why = [f"{', '.join(never)}: never recorded, so always empty in a test"] if never else []
        if own:
            why.append(f"{', '.join(own)}: " + (
                outside_data.RECORDED_ONLY_NOTE if downloaded else
                "recorded since version 7.0.0 only, and only while their reads are switched on"))
        out.append(
            f"The script read these values and they were empty every time in this data: {', '.join(empty)}. "
            "Checks on them were not tested. Live they can hold a value"
            + (f" ({'; '.join(why)})." if why else "."))
    if st["noSize"]:
        out.append(
            (f"{st['noSize']} of {orders} orders" if st["noSize"] < orders else "These orders")
            + f" are for more than one contract (up to {sim.biggest}) in markets with no record of how much "
            "was on offer, so each is assumed to fill in full at one price. In a thin market part of it "
            "would cost more or not fill, so the total profit is an estimate that is too high for that size.")
    if st["partial"]:
        out.append(f"{st['partial']} order(s) were only partly filled: there was not enough on offer "
                   "at a price the order accepts.")
    if st["exitUnknown"]:
        out.append(f"{st['exitUnknown']} exit(s) came while no prices were being recorded, "
                   "so their sale price is a guess.")
    if st["blind"]:
        out.append(f"{st['blind']} trade(s) went more than 90s with no recorded price while "
                   "they were open, so a stop there could not be seen.")
    if st["refused"]:
        out.append(f"{st['refused']} order(s) refused by the safety rails "
                   f"(price above {sim.max_cents}¢). Live refuses them too.")
    if sim.loss.off_days:
        out.append(f"The daily loss limit (${sim.loss.cap:g}) switched the script off on "
                   f"{len(sim.loss.off_days)} day(s). Live it stays off until you turn it on again; "
                   "this test turns it on the next day.")
    if bare:
        out.append(
            (f"{bare} of {orders} orders have" if bare < orders else "These orders have")
            + f" only price snapshots{spacing} behind them, so fills and exits in between are missed.")
    if st["noTape"] and not downloaded:
        out.append(replay.tapeless_caveat(st["noTape"], orders))
    if snaps + late:
        every = replay._median([g for g in sim.snap_gaps if g])
        out.append(
            (f"{snaps + late} of {orders} orders have" if snaps + late < orders else "These orders have")
            + " a price recording made of snapshots"
            + (f" about {every:.0f}s apart" if every else "")
            + ", not the live order book, so fills and exits between two snapshots are missed."
            + (f" For {st['noTrades']} of them there is no list of Kalshi's trades either, so a waiting "
               "order is only seen filling on a snapshot." if st["noTrades"] else ""))
    if printed:
        out.append(
            f"{printed} of {orders} orders use Kalshi's public list of trades to see if they filled. "
            f"Their exits are only checked on price snapshots{spacing}.")
    if taped:
        out.append(f"{taped} of {orders} orders use the detailed price recording (the live order book) "
                   "for fills and exits.")
        out.append(
            f"Those orders reach the market {speed['delayMs']} ms after the decision, your measured order speed."
            if speed else
            "Orders are assumed to reach Kalshi instantly. Run the order speed test to use your real delay.")
    if orders and not downloaded:
        out.append(f"The script is asked on recorded snapshots{spacing}"
                   + (f"; {decided} markets have the bot's own price checks." if decided else
                      ". Live it is asked every few seconds."))
    if orders:
        # With sizes or trades on the tape the queue estimate decides, not the price alone.
        out.append(
            "A resting order counts as filled when the market passed its price, or when enough traded at "
            "that price to get through everyone who could be ahead of it. Your place in the queue is not "
            "published, so that is an estimate."
            if sim.queued else
            "A resting order counts as filled only when the market reached its price. "
            "Your place in the queue is not visible.")
        # Not "as your settings say": an agent's test can run with other ones.
        out.append(f"At most {sim.max_open} position(s) are open at once, the limit this test ran with. "
                   "Your account-wide daily limits are not simulated.")
    if "supervise" in script.hooks:
        out.append("supervise() is not tested: changing the app's settings cannot be replayed.")
    out.append("Tuning a script until this looks good fits it to the past. Run it on paper first.")
    return out


def _replay_signals(script: "script_sandbox.CompiledScript", cfg: dict, *,
                    since_days: int = 60, slippage_cents: float = 1.0,
                    started: Optional[float] = None) -> dict:
    """Replay recorded whale prints + momentum alerts through the script's
    decide_signal(signal) filter with follower economics, in time order and
    under the limits of script_engine._place_signal_follow. Shares the run's
    MAX_RUN_SECS wall-clock cap via `started` — a large corpus must not pin the
    backtest worker past the promised cap.

    Live does not check whether the script already holds the market, so neither
    does this; the open-position limit is what bounds repeats.

    A signal with no result yet is played like any other. Live, the script is
    asked about it, and a follow is an open position until its market settles,
    so it keeps one of the script's places. Leaving those signals out handed the
    places to later signals live would never have asked about: on 78 recorded
    signals, 43 of them open, the test made 3 trades where live could make 1
    and hold 2 more open."""
    if started is None:
        started = time.perf_counter()
    partial = False
    fixed_usd = float(cfg.get("fixed_trade_usd") or 5.0)
    max_cents = float(cfg.get("script_max_entry_cents") or 97)
    max_contracts = max(1, int(cfg.get("script_max_contracts") or 20))
    max_open = int(cfg.get("script_max_open") or 2)
    signals = replay._recorded_signals(since_days)
    import trader as trader_mod

    loss = _DailyLoss(cfg)
    open_pos: list[tuple[float, float]] = []       # (when it paid out, pnl)
    trades: list[dict] = []
    scanned = limited = refused = unpriced = unsold = quoted = waiting = 0
    for now, sig, source in signals:
        if time.perf_counter() - started > MAX_RUN_SECS:
            partial = True
            break
        scanned += 1
        for until, pnl in [p for p in open_pos if p[0] <= now]:
            loss.add(until, pnl)
        open_pos = [p for p in open_pos if p[0] > now]
        if len(open_pos) >= max_open or loss.blocks(now):
            limited += 1                           # live does not even ask the script
            continue
        signal = signal_to_js(sig, source)
        act, err = sanitize_signal_action(
            script.call("decide_signal", dict(signal), budget_ms=DECIDE_BUDGET_MS))
        if err:
            raise script_sandbox.ScriptError(f"malformed decide_signal return: {err}")
        price = signal.get("price")
        if act is None or price is None or not (0.0 < float(price) < 1.0):
            continue
        side = str(sig.get("taker_side") or sig.get("direction") or "").lower()
        ask = replay._signal_ask(sig, side)
        if ask is None and sig.get("book_ms"):
            unsold += 1                            # the book was read and nobody was selling
            continue
        if ask is None and source == "momentum":
            unpriced += 1                          # the alert's own price can be minutes old
            continue
        cost = ask if ask is not None else min(0.99, float(price) + slippage_cents / 100.0)
        if trader_mod.reach_cents(cost * 100) > max_cents:
            refused += 1
            continue
        payout = replay._payout(sig)
        if payout is None:
            open_pos.append((math.inf, 0.0))       # bought, and not paid out in this data
            waiting += 1
            continue
        quoted += ask is not None
        spend = float(act.get("sizeUsd") or fixed_usd)
        n_ct = min(max(1, int(spend / cost + 1e-9)), max_contracts)
        fee = bt.kalshi_fee_per_contract(cost, contracts=n_ct)
        pnl = payout - cost - fee
        pnl_usd = round(pnl * n_ct, 4)
        paid = replay._epoch(str(sig.get("settled_at") or sig.get("resolved_at") or "").replace("T", " "))
        open_pos.append((paid if paid is not None else math.inf, pnl_usd))
        trades.append({
            "ticker": sig.get("ticker"), "asset": sig.get("category") or source,
            "side": signal.get("side") or "?",
            "costCents": round(cost * 100, 1), "minsLeft": None,
            "won": replay._won(payout, pnl), "pnlUsd": pnl_usd, "contracts": n_ct, "at": sig.get("created_at"),
            # Signals on one event win and lose together, whatever market of it
            # they are in (winner, first half, total of one game).
            "cluster": replay.event_cluster(sig.get("event_ticker"), sig.get("ticker")),
        })
    caveats = [
        f"{limited} signal(s) arrived while the script was at its limit of {max_open} open "
        "position(s) or its daily loss limit, so it was not asked. Live works the same way.",
        "The script buys the signal's own side and holds to the result. Every order is assumed to fill in full.",
        "Signals exist only for times the app was running.",
    ]
    if waiting:
        caveats.insert(1, (
            f"{waiting} followed signal(s) have no result yet: the market has not settled, or the app has "
            f"not looked it up. Each one keeps one of the script's {max_open} open position(s) from then on, "
            "as it does live, and is not in the profit shown. Live, an order that never fills gives its "
            "place back when it expires; this test assumes every order fills."))
    if "decide" in script.hooks:
        caveats.append("Live, these trades and the 15m trades share one open-position limit and one `state`. "
                       "Here each has its own.")
    if quoted < len(trades):
        caveats.insert(0, (
            f"{len(trades) - quoted} of {len(trades)} trades are assumed to fill at the signal price "
            f"+{slippage_cents:.0f}¢, because the market price at that moment was not saved."))
    if unsold:
        caveats.insert(0, f"{unsold} signal(s) were skipped because nobody was selling at that moment.")
    if unpriced:
        caveats.insert(0, (
            f"{unpriced} momentum alert(s) were left out: the market price at that moment was not saved, "
            "so the result would be a guess."))
    if refused:
        caveats.insert(0, f"{refused} signal(s) skipped: price above {max_cents:g}¢. Live refuses them too.")
    if partial:
        caveats.insert(0, (
            f"PARTIAL RESULT: the test hit its {MAX_RUN_SECS:.0f}s limit "
            f"after {scanned} of {len(signals)} signals."))
    # stillOpen: follows with no result yet. They hold a place and are in no total.
    return {**replay._summarize(trades, 1, scanned, caveats), "stillOpen": waiting}
