"""The starter strategies: small scripts a user can open, test and change.

One list feeds the Strategies page, the AI pack and the script guide, so an
example shown to a person is the example an AI learns from. Each one shows ONE
idea, checks every value before using it, and is a lesson, not a tip: none has a
proven edge, and none may carry a number that says otherwise.

`group` is what it can trade: "crypto15m" (decide), "signals" (decide_signal: big
trades and fast moves in any category) or "app" (supervise: trades nothing).
"""
from __future__ import annotations

LATE_FAVORITE = '''\
# krypt-script v1
# name: Late Favorite Follow
# description: Buys the favorite in the last 3 minutes when it is 80-95c with an executable ask.

def decide(ctx):
    ml = ctx["minsLeft"]
    if ml is None or ml > 3.0:
        return None
    fav = ctx["favorite"]
    if fav not in ("up", "down"):
        return None
    ask = ctx["upAsk"] if fav == "up" else ctx["downAsk"]
    if ask is None:
        return None          # no executable quote this tick - never trade blind
    if 0.80 <= ask <= 0.95:
        return {"side": fav, "price": "ask", "reason": "late favorite"}
    return None
'''

EARLY_UNDERDOG = '''\
# krypt-script v1
# name: Early Underdog
# description: Buys the cheap side while there is still time for the price to turn around.

def decide(ctx):
    ml = ctx["minsLeft"]
    if ml is None or ml < 7.0:
        return None          # too late for a comeback
    for side, ask in (("up", ctx["upAsk"]), ("down", ctx["downAsk"])):
        if ask is not None and 0.15 <= ask <= 0.30:
            return {"side": side, "price": "ask",
                    "take_profit_pct": 0.60, "reason": "cheap side early"}
    return None
'''

MOMENTUM = '''\
# krypt-script v1
# name: Momentum Confirm
# description: Buys the direction of a sustained 5-minute move once two looks in a row at the same market agree, with a stop.

def on_start(state):
    state["last"] = {}

def decide(ctx):
    ch = ctx["change5mPct"]
    ml = ctx["minsLeft"]
    if ch is None or ml is None or ml > 8.0 or ml < 2.0:
        return None
    direction = "up" if ch > 0.05 else ("down" if ch < -0.05 else None)
    # Keep the market and the time with the direction: one remembered from the
    # market before, or from minutes ago, confirms nothing.
    prev = state["last"].get(ctx["asset"])
    state["last"][ctx["asset"]] = [ctx["closeTime"], ml, direction]
    if direction is None or prev is None:
        return None
    if prev[0] != ctx["closeTime"] or prev[1] - ml > 1.5 or prev[2] != direction:
        return None          # need two looks in a row at this market that agree
    ask = ctx["upAsk"] if direction == "up" else ctx["downAsk"]
    if ask is None or ask > 0.65:
        return None          # only take it while the book still prices doubt
    return {"side": direction, "price": "ask",
            "stop_loss_cents": 20, "reason": "5m momentum x2"}
'''

MODEL_GAP = '''\
# krypt-script v1
# name: Model Against Price
# description: Buys a side when the app's own estimate is at least 8c above what it costs.

GAP = 0.08                   # change this first: a bigger gap trades less often

def decide(ctx):
    if ctx["strikeSource"] != "kalshi":
        return None          # no published strike yet: the estimate would rest on a guess
    up = ctx["modelProb"]    # the app's estimate that the price ends up
    ml = ctx["minsLeft"]
    if up is None or ml is None or not (1.5 <= ml <= 10.0):
        return None
    for side, chance, ask in (("up", up, ctx["upAsk"]),
                              ("down", 1.0 - up, ctx["downAsk"])):
        if ask is not None and 0.20 <= ask <= 0.85 and chance - ask >= GAP:
            return {"side": side, "price": "ask", "reason": "model above price"}
    return None
'''

PATIENT_BUYER = '''\
# krypt-script v1
# name: Patient Buyer
# description: Offers 4c less than the asking price for the favorite and waits. It may never fill.

def decide(ctx):
    ml = ctx["minsLeft"]
    if ml is None or not (5.0 <= ml <= 12.0):
        return None
    fav = ctx["favorite"]
    if fav not in ("up", "down"):
        return None
    ask = ctx["upAsk"] if fav == "up" else ctx["downAsk"]
    if ask is None or not (0.55 <= ask <= 0.80):
        return None
    # A whole number is a price to wait at. The orders that fill are mostly
    # the ones where the price is moving against you.
    return {"side": fav, "price": int(round(ask * 100)) - 4, "reason": "waiting for 4c off"}
'''

TRAILING_EXIT = '''\
# krypt-script v1
# name: Trailing Exit
# description: Buys cheap momentum, then trails a stop up behind the bid instead of holding to settlement.

def decide(ctx):
    ml = ctx["minsLeft"]
    ch = ctx["change5mPct"]
    if ml is None or ch is None or ml > 10.0 or ml < 4.0:
        return None
    direction = "up" if ch > 0.1 else ("down" if ch < -0.1 else None)
    if direction is None:
        return None
    ask = ctx["upAsk"] if direction == "up" else ctx["downAsk"]
    if ask is None or ask > 0.55:
        return None
    return {"side": direction, "price": "ask",
            "stop_loss_cents": 25, "reason": "cheap momentum"}

def manage(position, ctx):
    bid = position["curBidCents"]
    if bid is None:
        return None
    sl = position["slCents"] or 0
    trail = int(bid) - 12            # keep the stop ~12c under the bid
    if trail > sl:
        return {"action": "update", "stop_loss_cents": trail}
    if position["minsLeft"] is not None and position["minsLeft"] < 1.0 and bid >= 85:
        return "sell"                # bank a near-certain win before the wire
    return None
'''

BIG_SPORTS = '''\
# krypt-script v1
# name: Big Sports Trades
# description: When somebody puts $5,000 or more on a sports market at 40-75c, buys the same side for $5.

def decide_signal(signal):
    if signal["source"] != "whale" or signal["category"] != "sports":
        return None
    cost = signal["costCents"]
    size = signal["dollarValue"]
    if cost is None or size is None:
        return None
    if size >= 5000 and 40 <= cost <= 75:
        return {"follow": True, "sizeUsd": 5}
    return None
'''

NEWS_MOVES = '''\
# krypt-script v1
# name: Fast Moves In The News
# description: Follows sudden price moves in politics and economics markets for $5, once per market.

def decide_signal(signal):
    if signal["source"] != "momentum":
        return None
    if signal["category"] not in ("politics", "economics"):
        return None
    cost = signal["costCents"]
    if cost is None or not (25 <= cost <= 70):
        return None          # past 70c most of the move is already paid for
    seen = state.setdefault("seen", [])
    if signal["ticker"] in seen:
        return None
    state["seen"] = (seen + [signal["ticker"]])[-200:]
    return {"follow": True, "sizeUsd": 5}
'''

NIGHT_SHIFT = '''\
# krypt-script v1
# name: Night Shift
# description: Runs the crypto engine in model mode only when volatility is high, and switches momentum off from 2am UTC. You switch it back on.

def supervise(app):
    changes = {}
    vols = [a["sigma1m"] for a in app["assets"] if a["sigma1m"] is not None]
    if vols:
        hot = max(vols) > 0.002
        want_mode = "model" if hot else "favorite"
        if app["config"]["crypto15m_direction_mode"] != want_mode:
            changes["crypto15m_direction_mode"] = want_mode
    quiet = 2 <= app["hourUtc"] < 8
    if app["engines"]["momentum"] and quiet:
        changes["trade_momentum"] = False    # a script can switch an engine off, never on
    return {"set": changes} if changes else None
'''


def _entry(eid: str, group: str, code: str) -> dict:
    meta = {}
    for line in code.splitlines():
        key, _, value = line.lstrip("# ").partition(": ")
        if key in ("name", "description"):
            meta.setdefault(key, value.strip())
    return {"id": eid, "group": group, "code": code, **meta}


EXAMPLES: list[dict] = [
    _entry("late-favorite", "crypto15m", LATE_FAVORITE),
    _entry("early-underdog", "crypto15m", EARLY_UNDERDOG),
    _entry("momentum", "crypto15m", MOMENTUM),
    _entry("model-gap", "crypto15m", MODEL_GAP),
    _entry("patient-buyer", "crypto15m", PATIENT_BUYER),
    _entry("trailing-exit", "crypto15m", TRAILING_EXIT),
    _entry("big-sports", "signals", BIG_SPORTS),
    _entry("news-moves", "signals", NEWS_MOVES),
    _entry("night-shift", "app", NIGHT_SHIFT),
]
