"""Moving collateral to the Kalshi exchange shard an order needs.

Kalshi keeps collateral PER matching-engine shard and does not rebalance a
retail account (that is an institutional feature). Cash on the general shard
cannot back a crypto order, and the rejection names nothing the user can act
on. Every engine that trades across markets — the auto-trader, 15-minute
crypto, scripts, the terminal, AI agents — hit this the moment it left the
shard the money happened to sit on.

Two ways money moves here, both through `kalshi_api.transfer_between_shards`
(overdraw guard, whole cents rounded DOWN, never retried — the endpoint has no
idempotency key, so a retry after a lost response moves the money twice):

* `ensure_collateral` — the app's own rail, called from the one live order
  path (`kalshi_api.place_limit_order`) before a BUY is signed. It moves only
  the shortfall: what the order can cost (price plus a fee allowance) minus
  what the shard already holds, from the shards with the most spare cash. On
  by default whenever the account is Live (`shard_auto_move`); Paper has one
  pool of money and nothing to move.
* `move` — an explicit transfer, for an AI agent's `move_funds` tool.

Both share one lock (two orders racing for the same shortfall would each move
it) and one daily cap (`shard_auto_move_max_usd_day`), read from the
`shard_transfers` audit table so a restart cannot reset it. Money never leaves
the account here: it moves between the user's own shards, and every move is
logged and audited.

Fails OPEN on unknowns, like the rest of the shard handling: an unknown shard
for the ticker, a key with no per-shard breakdown, a balance read that failed —
the order goes as it would have, and Kalshi decides. Blocking trading on a
number we could not read would be worse than the rejection it prevents.
"""
from __future__ import annotations

import asyncio
import logging
import math
from typing import Callable, Optional

import db
import kalshi_api
import kalshi_auth

logger = logging.getLogger(__name__)

# Per contract, on top of the limit price: Kalshi's taker fee peaks at
# 0.07 x 0.5 x 0.5 = 1.75c a contract (rounded up per order), so two cents a
# contract always covers it.
FEE_ALLOWANCE_CENTS = 2

# A transfer is accepted before the destination shard can spend it: the
# real-account test moved 3c to crypto and the order sent right behind it was
# refused "insufficient balance", with the 3c showing on crypto a moment
# later. So after moving, wait (briefly, bounded) until the shard shows it.
LAND_TIMEOUT_S = 4.0
LAND_POLL_S = 0.4

# One balance read the rail makes. get_balance alone is a 25 s timeout with
# three retries and backoff (~80 s), and the rail runs under one app-wide lock
# — so during a Kalshi slowdown every buy in the app, 15m entries seconds
# before the close included, queued behind one hung read. A read that does
# not answer in time is unknown, and unknown fails open.
BALANCE_READ_TIMEOUT_S = 5.0

# A transfer that left but had not shown on its shard when the landing wait
# gave up. The next buy's fresh read cannot see it either, so without a
# credit it moved the same shortfall again. Credited for this long, and only
# until a read shows it arrived.
UNLANDED_TTL_S = 60.0

# Agents' explicit moves (move_funds) share the daily cap with the app's own
# rail. A looping or injected agent shuffling money between shards could use
# all of it, and every automatic move — the thing that keeps engine and ticket
# buys funded — was refused for the rest of the UTC day. Agents together get
# this share of the cap, and each waits this long between moves.
AGENT_CAP_SHARE = 0.5
AGENT_MOVE_MIN_INTERVAL_S = 30.0

# A transfer whose reply never came back (timeout, network, 5xx) may well have
# been applied. It is recorded ok=0 — it is not a confirmed move — with this
# note prefix, and counted against the daily cap: the endpoint has no
# idempotency key, so treating it as "did not happen" let the cap undercount
# exactly the moves most likely to repeat.
UNKNOWN_NOTE = "unknown outcome: "

# Set by service.py: the merged config.
GET_CFG: Callable[[], dict] = lambda: {}

# What the rail has let through that a balance read may not show yet. Without
# this the rail worked once: the cached split is refreshed about once a
# minute and placing an order never lowers it, so after a 15m entry spent the
# crypto shard's $9 of $10 the next entry still "saw" $10, moved nothing and
# was refused for insufficient balance while general held $500. And under the
# lock, a fresh read taken while buy A's order was still in flight counted
# A's just-moved money as free for buy B.
#
# One hold per order (keyed by its client_order_id), marked `sent` once the
# order call returns. A balance read taken AFTER that shows the order's
# collateral, so only holds still in flight, or sent after the snapshot, are
# subtracted. Over-counting (a rejected order, a reply racing the read) only
# sends the check to a fresh read or moves a little early — never short.
HOLD_TTL_S = 180.0
_holds: dict[str, dict] = {}


def _now() -> float:
    return asyncio.get_running_loop().time()


def _hold(key: Optional[str], env: str, shard: int, usd: float) -> None:
    if key:
        _holds[key] = {"env": env, "shard": int(shard), "usd": float(usd), "sent": None, "at": _now()}


def mark_sent(key: Optional[str]) -> None:
    """The order call for `key` returned (accepted, refused or failed)."""
    h = _holds.get(key or "")
    if h is not None and h["sent"] is None:
        try:
            h["sent"] = _now()
        except RuntimeError:
            h["sent"] = h["at"]


def _held(env: str, shard: int, snapshot_at: Optional[float]) -> float:
    """Dollars on `shard` a balance read taken at `snapshot_at` cannot show:
    in-flight orders, plus those sent after it (None = a read taken now)."""
    now = _now()
    for k in [k for k, h in _holds.items() if now - h["at"] > HOLD_TTL_S]:
        _holds.pop(k, None)
    total = 0.0
    for h in _holds.values():
        if h["env"] != env or h["shard"] != shard:
            continue
        if h["sent"] is None or (snapshot_at is not None and h["sent"] >= snapshot_at):
            total += h["usd"]
    return total

_lock_by_loop: dict = {}


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _lock_by_loop.get(id(loop))
    if lk is None or lk[0] is not loop:
        lk = (loop, asyncio.Lock())
        _lock_by_loop[id(loop)] = lk
    return lk[1]


def enabled(cfg: Optional[dict] = None) -> bool:
    """The app moves funds by itself: Live account, rail switched on."""
    cfg = cfg if cfg is not None else GET_CFG()
    if kalshi_auth.is_paper():
        return False
    return cfg.get("shard_auto_move", True) is not False


def daily_cap_usd(cfg: Optional[dict] = None) -> float:
    cfg = cfg if cfg is not None else GET_CFG()
    try:
        v = float(cfg.get("shard_auto_move_max_usd_day", 1000.0))
    except (TypeError, ValueError):
        v = 1000.0
    return v if math.isfinite(v) and v > 0 else 1000.0


def moved_today_usd(env: str, *, agents_only: bool = False) -> float:
    """Automatic and agent moves today (UTC), counting a move whose outcome is
    unknown as made. The user's own are uncapped. `agents_only`: just the
    agents' explicit moves (by is neither 'auto' nor 'you')."""
    who = "AND by NOT IN ('you','auto')" if agents_only else "AND by<>'you'"
    with db.get_db() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(amount_usd), 0) FROM shard_transfers "
            "WHERE kalshi_env=? AND (ok=1 OR (ok=0 AND note LIKE ?)) "
            f"{who} AND date(created_at)=date('now')",
            (env, UNKNOWN_NOTE + "%"),
        ).fetchone()
    return float(row[0] or 0.0)


def record(env: str, src: int, dst: int, amount: float, by: str, ok: bool, note: str = "") -> None:
    try:
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO shard_transfers (kalshi_env, from_shard, to_shard, amount_usd, by, ok, note) "
                "VALUES (?,?,?,?,?,?,?)",
                (env, int(src), int(dst), round(float(amount), 2), by[:80], 1 if ok else 0, note[:300]),
            )
    except Exception as e:  # an audit write must never undo a transfer
        logger.warning(f"shard transfer audit write failed: {type(e).__name__}")


def _cents_up(usd: float) -> float:
    return math.ceil(round(usd * 100, 6)) / 100.0


async def _fresh_shards(env: str, timeout: Optional[float] = None) -> Optional[dict[int, float]]:
    """{shard: dollars} read now, or None (unknown: fail open). Bounded."""
    if timeout is None:
        timeout = BALANCE_READ_TIMEOUT_S
    if timeout <= 0:
        return None
    try:
        bal = await asyncio.wait_for(kalshi_api.get_balance(pin_env=env), timeout=timeout)
    except Exception as e:
        logger.info(f"shard rail: balance read failed ({type(e).__name__}); not moving funds")
        return None
    shards = (bal or {}).get("shard_balances") or {}
    return {int(k): float(v) for k, v in shards.items()} or None


async def _await_landed(env: str, dst: int, need: float) -> tuple[bool, Optional[float]]:
    """Poll until shard `dst` holds `need`, or the timeout. Returns (landed,
    the last balance seen on dst — None if no read answered). Each read gets
    only the time that is left, so the whole wait stays inside the timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LAND_TIMEOUT_S
    last: Optional[float] = None
    while True:
        shards = await _fresh_shards(env, min(BALANCE_READ_TIMEOUT_S, deadline - loop.time()))
        if shards:
            last = float(shards.get(dst, 0.0))
            if last + 1e-9 >= need:
                return True, last
        if loop.time() >= deadline:
            logger.info(f"[shards] moved funds not showing on {kalshi_api.shard_name(dst)} after "
                        f"{LAND_TIMEOUT_S:.0f}s; sending the order anyway")
            return False, last
        await asyncio.sleep(min(LAND_POLL_S, max(0.0, deadline - loop.time())))


_unlanded: dict[tuple[str, int], dict] = {}
_agent_last_move: dict[str, float] = {}


def _note_unlanded(env: str, dst: int, usd: float, seen: Optional[float]) -> None:
    """Remember money that left for `dst` but had not shown there yet."""
    if usd <= 0:
        return
    key = (env, int(dst))
    cur = _unlanded.get(key)
    base = seen if seen is not None else (cur or {}).get("seen")
    _unlanded[key] = {"usd": round((cur or {}).get("usd", 0.0) + usd, 2), "seen": base,
                      "at": asyncio.get_running_loop().time()}


def _unlanded_credit(env: str, dst: int, now_seen: float) -> float:
    """Dollars of an earlier move still on their way to `dst`, judged by a
    read taken now. Dropped once the shard shows it (or after the TTL): it
    can only be an estimate, and an over-credit costs one refused order —
    the old failure, never money moved twice."""
    key = (env, int(dst))
    u = _unlanded.get(key)
    if not u:
        return 0.0
    if asyncio.get_running_loop().time() - u["at"] > UNLANDED_TTL_S:
        _unlanded.pop(key, None)
        return 0.0
    if u["seen"] is not None and now_seen + 1e-9 >= u["seen"] + u["usd"] - 0.005:
        _unlanded.pop(key, None)   # it arrived; the read already counts it
        return 0.0
    return float(u["usd"])


def _refused(e: Exception) -> bool:
    """Kalshi answered and said no (4xx): the money did not move. Anything
    else — a timeout, a dropped connection, a 5xx — may have moved it. So may
    a 408: that is Kalshi giving up on a request it had already taken in."""
    st = getattr(e, "status", None)
    return (isinstance(e, kalshi_api.KalshiAPIError) and isinstance(st, int)
            and 400 <= st < 500 and st != 408)


async def _refresh_cache() -> None:
    try:
        import trader
        await trader.refresh_balance(GET_CFG(), force=True)
    except Exception as e:
        logger.warning("shard rail: balance refresh failed: %s", e)


async def _shard_of(ticker: str) -> Optional[int]:
    idx = kalshi_api.shard_for_ticker(ticker)
    if idx is None:
        # The series map fills from market reads; one public read teaches it.
        try:
            await kalshi_api.fetch_market(ticker)
        except Exception:
            return None
        idx = kalshi_api.shard_for_ticker(ticker)
    return int(idx) if idx is not None else None


async def _move_locked(env: str, dst: int, need_usd: float, by: str, shards: dict[int, float],
                       src: Optional[int] = None, room_cap: Optional[float] = None
                       ) -> tuple[float, list[str]]:
    """Move up to `need_usd` onto `dst`, richest source first (or only `src`).
    Returns (moved, notes). Caller holds the lock. `room_cap` narrows the
    room further (an agent's own share of the cap)."""
    notes: list[str] = []
    room = daily_cap_usd() - moved_today_usd(env)
    if room_cap is not None:
        room = min(room, room_cap)
    if room <= 0:
        notes.append("the daily cap on automatic moves is used up")
        return 0.0, notes
    want = min(need_usd, room)
    if want < need_usd:
        notes.append(f"the daily cap allows ${room:,.2f} more today")
    sources = [src] if src is not None else sorted(
        (i for i in shards if i != dst), key=lambda i: shards.get(i, 0.0), reverse=True)
    moved = 0.0
    for s in sources:
        left = round(want - moved, 2)
        if left < 0.01:
            break
        have = math.floor(round(shards.get(s, 0.0) * 100, 6)) / 100.0
        take = round(min(left, have), 2)
        if take < 0.01:
            continue
        try:
            await kalshi_api.transfer_between_shards(amount_usd=take, source_shard=s, destination_shard=dst)
        except Exception as e:
            # NOT retried: the endpoint has no idempotency key. A refusal
            # (4xx) moved nothing. Anything else may have moved it, and it
            # used to be booked as plain failed — outside the daily cap, and
            # invisible to the next buy's fresh read while it was still in
            # transit (funds land seconds after the transfer is accepted), so
            # that buy moved the same shortfall again. Unknown counts as moved
            # for the cap; it is not credited as landed, because it may not
            # exist.
            unknown = not _refused(e)
            record(env, s, dst, take, by, False,
                   ((UNKNOWN_NOTE if unknown else "") + f"{type(e).__name__}: {e}")[:300])
            notes.append(f"moving ${take:,.2f} from {kalshi_api.shard_name(s)} "
                         + ("may or may not have gone through (no answer from Kalshi)"
                            if unknown else f"failed: {kalshi_api.rejection_text(e)}"))
            break
        record(env, s, dst, take, by, True)
        logger.info(f"[shards] moved ${take:,.2f} {kalshi_api.shard_name(s)} -> "
                    f"{kalshi_api.shard_name(dst)} ({by})")
        moved = round(moved + take, 2)
        shards[s] = round(shards.get(s, 0.0) - take, 2)
        shards[dst] = round(shards.get(dst, 0.0) + take, 2)
    if moved:
        await _refresh_cache()
    return moved, notes


async def ensure_collateral(*, ticker: str, count: int, price_cents: float, env: str,
                            hold_key: Optional[str] = None) -> Optional[str]:
    """Before a live BUY: make sure the shard hosting `ticker` can cover it.

    Returns a short note when it moved money or could not, else None. Never
    raises: the order goes either way, and Kalshi has the last word.
    `hold_key` (the order's client_order_id) books what this order will take
    until `mark_sent(hold_key)`, so the next buy does not count it as free.
    """
    try:
        if env == kalshi_auth.PAPER or not enabled():
            return None
        import trader
        # A key whose balance carries no per-shard breakdown (a subaccount-
        # restricted one): a fresh read can never show a shortfall to move,
        # so skip the signed read and the lock instead of paying both on
        # every buy. Fail open, as for any unknown.
        cb = trader.cached_balance(env)
        if isinstance(cb, dict) and cb.get("shards") == {}:
            return None
        need = _cents_up(max(0, int(count)) * (float(price_cents) + FEE_ALLOWANCE_CENTS) / 100.0)
        if need <= 0:
            return None
        dst = await _shard_of(ticker)
        if dst is None:
            return None
        # The cached split first: no network in the common case, where the
        # shard already holds enough — less what orders since that snapshot
        # took. (No await between the check and the hold: atomic on the loop.)
        cached = trader.cached_shard_balances(env)
        snap = (trader.cached_balance(env) or {}).get("at") if cached else None
        if cached and snap is not None and float(cached.get(dst, 0.0)) - _held(env, dst, snap) >= need:
            _hold(hold_key, env, dst, need)
            return None
        async with _lock():
            shards = await _fresh_shards(env)
            if not shards:
                _hold(hold_key, env, dst, need)
                return None
            # A fresh read already shows every order that was sent; only the
            # ones still in flight are not in it yet — and money an earlier
            # move sent that has not landed is on its way, not missing.
            raw = float(shards.get(dst, 0.0))
            have = raw - _held(env, dst, None) + _unlanded_credit(env, dst, raw)
            short = _cents_up(need - have)
            if short <= 0:
                _hold(hold_key, env, dst, need)
                return None
            moved, notes = await _move_locked(env, dst, short, "auto", shards)
            if moved:
                # Net of in-flight orders: the worst case is that they all
                # land first, and the shard must still show what we moved.
                landed, seen = await _await_landed(env, dst, have + moved)
                if not landed:
                    _note_unlanded(env, dst, moved, seen if seen is not None else raw)
            # Booked before the lock is released: the next buy waiting on it
            # must not count this order's money as spare.
            _hold(hold_key, env, dst, need)
        name = kalshi_api.shard_name(dst)
        if moved:
            msg = f"moved ${moved:,.2f} to the {name} exchange for this order"
            return msg + (f" ({'; '.join(notes)})" if notes else "")
        return f"could not fund the {name} exchange: {'; '.join(notes) or 'no other exchange has spare cash'}"
    except Exception as e:
        logger.warning(f"shard rail error (order goes as-is): {type(e).__name__}: {e}")
        return None


async def move(*, amount_usd: float, to_shard: int, from_shard: Optional[int], by: str) -> dict:
    """An explicit move (an AI agent's `move_funds`). Live only, capped by the
    same daily budget as the automatic rail. Raises ValueError with a sentence
    the agent can act on."""
    if kalshi_auth.is_paper():
        raise ValueError("Paper mode has one pool of money; there is nothing to move between exchanges.")
    try:
        amt = float(amount_usd)
    except (TypeError, ValueError):
        raise ValueError("amount_usd must be a number of dollars.")
    if not math.isfinite(amt) or amt < 0.01:
        raise ValueError("amount_usd must be at least $0.01.")
    amt = math.floor(round(amt * 100, 6)) / 100.0
    env = kalshi_auth.get_env()
    agent = by not in ("you", "auto")
    if agent:
        last = _agent_last_move.get(by)
        now = asyncio.get_running_loop().time()
        if last is not None and now - last < AGENT_MOVE_MIN_INTERVAL_S:
            raise ValueError(f"Moves are limited to one every {AGENT_MOVE_MIN_INTERVAL_S:.0f}s per agent; "
                             f"try again in {AGENT_MOVE_MIN_INTERVAL_S - (now - last):.0f}s. Orders move "
                             "the collateral they need by themselves.")
    async with _lock():
        agent_room = None
        if agent:
            agent_room = round(daily_cap_usd() * AGENT_CAP_SHARE - moved_today_usd(env, agents_only=True), 2)
            if agent_room < 0.01:
                raise ValueError("Agents have used their share of today's automatic-move cap "
                                 f"(${daily_cap_usd() * AGENT_CAP_SHARE:,.2f}); the rest is kept for the "
                                 "app's own orders. Nothing was moved — try again tomorrow (UTC).")
        shards = await _fresh_shards(env)
        if not shards:
            raise ValueError("Kalshi did not return a per-exchange balance, so nothing was moved.")
        if to_shard not in shards and to_shard not in kalshi_api.SHARD_NAMES:
            raise ValueError(f"There is no exchange {to_shard} on this account.")
        if from_shard is not None:
            if from_shard == to_shard:
                raise ValueError("Source and destination are the same exchange.")
            have = shards.get(from_shard, 0.0)
            if amt > have + 1e-9:
                raise ValueError(f"The {kalshi_api.shard_name(from_shard)} exchange holds ${have:,.2f}; "
                                 f"cannot move ${amt:,.2f} from it.")
        else:
            spare = sum(v for i, v in shards.items() if i != to_shard)
            if amt > spare + 1e-9:
                raise ValueError(f"The other exchanges hold ${spare:,.2f} between them; cannot move ${amt:,.2f}.")
        before_dst = float(shards.get(to_shard, 0.0))
        moved, notes = await _move_locked(env, to_shard, amt, by, shards, src=from_shard,
                                          room_cap=agent_room)
        if agent:
            _agent_last_move[by] = asyncio.get_running_loop().time()
        after = dict(shards)
        # Back to the agent only once it can spend it: an order sent before
        # the money lands would see a shortfall and move it again.
        if moved:
            landed, seen = await _await_landed(env, to_shard, before_dst + moved)
            if not landed:
                _note_unlanded(env, to_shard, moved, seen if seen is not None else before_dst)
    if not moved:
        raise ValueError("Nothing was moved: " + ("; ".join(notes) or "no exchange had spare cash") + ".")
    return {
        "movedUsd": moved,
        "to": kalshi_api.shard_name(to_shard),
        "notes": notes,
        "exchanges": {kalshi_api.shard_name(i): round(v, 2) for i, v in sorted(after.items())},
    }


def parse_shard(v) -> int:
    """An exchange named by number or by name ("crypto", "general", ...)."""
    if isinstance(v, bool):
        raise ValueError("Name the exchange by number or name.")
    if isinstance(v, (int, float)) and float(v).is_integer():
        i = int(v)
    else:
        s = str(v or "").strip().lower()
        if s.isdigit():
            i = int(s)
        else:
            by_name = {n.lower(): k for k, n in kalshi_api.SHARD_NAMES.items()}
            if s not in by_name:
                raise ValueError("Unknown exchange. Use one of: "
                                 + ", ".join(sorted(kalshi_api.SHARD_NAMES.values())) + ", or its number.")
            i = by_name[s]
    if not 0 <= i <= 100:
        raise ValueError("Exchange number out of range.")
    return i
