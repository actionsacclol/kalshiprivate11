"""Live execution engine for user strategy scripts.

Ticked from the service master loop like every other engine. Each enabled
script's `decide(ctx)` runs against the shared crypto15m snapshot (already
~3s-cached, so scripts add no extra API load); returned order intents are
sanitized, pushed through the money rails, and placed via the same Kalshi
order path as the built-in engine. Positions are inserted into
`crypto15m_positions` with a `script:<id>` strategy tag and a `script_id`
column — the existing crypto15m manage pass (fill polling, settlement,
never-strand-a-position) then handles their lifecycle for free. With
`scripts_paper_mode` on, entries become dry_run rows simulated by the same
paper machinery as paper runners.

Safety rails apply to sandboxed AND trusted scripts (trusted bypasses only
the language sandbox, never the money rails):
  • script_max_entry_cents  — hard cap on the submit price
  • script_max_contracts    — per-order size cap
  • script_max_open         — open positions per script
  • script_daily_loss_usd   — per-script realized daily loss → auto-disable
  • one entry attempt per script per market window (attempted = a position
    row exists for that script+ticker, including 0-contract refusal rows)

Any script exception / budget breach auto-disables the script and surfaces
in the UI — the engine loop itself never sees a script error.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, Callable, Optional

from datetime import datetime, timezone

import crypto15m
import crypto15m_trader
import db
import kalshi_api
import kalshi_auth
import kalshi_index
import latency
import script_sandbox
import trader
from script_backtest import (
    DECIDE_BUDGET_MS, live_ctx, portfolio_ctx, position_lite,
    sanitize_intent, sanitize_manage, sanitize_signal_action, signal_to_js,
)

logger = logging.getLogger("krypt.script_engine")

# ── supervisor whitelist ─────────────────────────────────────────────────
# The ONLY config keys a supervise() hook may set. Everything else is
# rejected (and logged). Values are re-sanitized by merge_with_defaults when
# the patch round-trips through the settings store, so a script can never
# smuggle an out-of-range value past the normal config validation.
_SUPERVISE_KEYS: dict[str, str] = {
    # engine on/off switches — "dynamic engine switching"
    "enable_trading": "bool",
    "trade_whales": "bool",
    "trade_momentum": "bool",
    "crypto15m_enabled": "bool",
    # crypto strategy posture
    "crypto15m_direction_mode": "mode",     # favorite | contrarian | model
    "crypto15m_entry_threshold": "float",
    "crypto15m_entry_max": "float",
    "crypto15m_min_delta_pct": "float",
    "crypto15m_time_delay_min": "float",
}
_SUPERVISE_MIN_INTERVAL_S = 30.0   # per-script patch rate limit
_last_patch_t: dict[str, float] = {}

# High-water marks for the signal stream (whale_trades.id / alerts.id).
# Initialized to the current MAX on first pass so scripts never replay the
# historical backlog as "new" signals.
_sig_marks: dict[str, Optional[int]] = {"whale": None, "momentum": None}

# DECIDE_BUDGET_MS (50 ms a call) is script_backtest's: one number for the test
# and for live, so a script cannot pass one and be stopped by the other.
TRUSTED_TIMEOUT_S = 0.25       # coarse containment for untraced trusted hooks
# Compile (module body) + on_start get a one-time generous budget: trusted
# scripts legitimately `import requests`/`numpy` at top level and a cold
# import routinely blows past the per-tick caps (spinning disk, AV scan),
# which used to auto-disable the script on first arm and then "work on
# retry" once sys.modules had cached the import.
COMPILE_TIMEOUT_S = 5.0
# Wall-clock backstop for SANDBOXED hooks. The in-thread trace budget (50ms
# line budget) normally fires far sooner, but it counts only Python trace
# events — a single C-level op (pow(10, 10**8), "x"*10**9, sorted(range(...)))
# emits none and would otherwise run uninterrupted ON the service loop thread.
# Running every hook in a joined daemon thread means such an op is abandoned
# (thread leaks, logged) instead of freezing every engine.
SANDBOX_TIMEOUT_S = 0.75
STATE_SAVE_EVERY_S = 60.0

# Exit-management snapshot stamped on every script position: zeros = the
# ENGINE-wide stop-loss/take-profit/exit-threshold knobs never touch script
# rows (scripts hold to settlement unless the intent set tp/sl or manage()
# sells — that's the documented contract). Row-level tp_pct/sl_cents are
# honored by should_take_profit/should_stop_loss independently of these.
_SCRIPT_MGMT_SNAPSHOT = json.dumps({
    "crypto15m_exit_threshold": 0.0,
    "crypto15m_stop_loss_pct": 0.0,
    "crypto15m_take_profit_cents": 0,
    "crypto15m_stop_slippage_cents": 0,
    # Paper fills book with taker semantics (at the ask, like the backtest's
    # fill model) — scripts cross the book, they don't rest maker bids.
    "crypto15m_entry_style": "taker",
})

# script_id -> CompiledScript (compiled lazily, recompiled on hash change)
_compiled: dict[str, script_sandbox.CompiledScript] = {}
# position ids already delivered to on_fill / on_settle this process
_notified_fill: set[int] = set()
_notified_settle: set[int] = set()
# First lifecycle pass after a (re)start baselines the sets WITHOUT firing
# hooks — otherwise every open filled position and everything resolved in the
# query window re-fires on_fill/on_settle after a backend restart, and script
# state (which DOES persist across restarts) double-counts them.
_lifecycle_primed = False
_last_state_save = 0.0

# async event emitter injected by service.py (emit_event)
_emit: Optional[Callable] = None


def set_event_callback(cb: Callable) -> None:
    global _emit
    _emit = cb


async def _emit_event(name: str, data: Any) -> None:
    if _emit is None:
        return
    try:
        await _emit(name, data)
    except Exception:
        pass


def _disable(sid: str, reason: str) -> None:
    """Auto-disable a script and record why. Never raises."""
    try:
        with db.get_db() as conn:
            db.update_user_script(conn, sid, enabled=0, last_error=reason[:500])
        logger.warning(f"[scripts] disabled {sid[:8]}: {reason}")
    except Exception as e:
        logger.error(f"[scripts] failed to persist disable for {sid[:8]}: {e}")


async def _get_compiled(row: dict) -> Optional[script_sandbox.CompiledScript]:
    """Compiled module for a script row, (re)compiling on code/trusted
    change. Compile failure disables the script. Restores persisted state."""
    sid = str(row["id"])
    trusted = bool(row.get("trusted"))
    want = script_sandbox.code_hash(str(row.get("code") or ""), trusted)
    cur = _compiled.get(sid)
    if cur is not None and cur.hash == want:
        return cur
    saved_state: dict = {}
    try:
        saved_state = json.loads(row.get("state_json") or "{}")
        if not isinstance(saved_state, dict):
            saved_state = {}
    except Exception:
        saved_state = {}
    try:
        # Module body executes during construction; bound it (and on_start) on
        # a worker thread so a C-level hang there can't freeze the master loop.
        # One-time generous budget — cold imports are slow, ticks are not.
        mod = await _run_bounded(
            lambda: script_sandbox.CompiledScript(
                sid, str(row.get("code") or ""), trusted=trusted,
                state=saved_state),
            COMPILE_TIMEOUT_S, f"script-{sid[:8]}-compile")
        await _run_bounded(
            lambda: mod.call("on_start", mod.state, budget_ms=DECIDE_BUDGET_MS),
            COMPILE_TIMEOUT_S, f"script-{sid[:8]}-on_start")
    except Exception as e:  # ScriptError + any module-body/on_start exception
        _compiled.pop(sid, None)
        _disable(sid, f"compile/on_start failed: {e}")
        return None
    _compiled[sid] = mod
    return mod


async def _run_bounded(fn: Callable[[], Any], timeout_s: float, name: str) -> Any:
    """Run fn() in a joined daemon thread with a hard wall-clock timeout and
    surface its return/exception. A callable that blocks past the timeout — an
    un-interruptible C-level op the trace budget can't see, or a trusted hook
    that never returns — is ABANDONED (thread leaks, logged) so the engine
    master loop keeps running, and we raise ScriptBudgetExceeded so the caller
    auto-disables the script.

    The join happens OFF the event loop (asyncio.to_thread): a near-budget
    hook used to freeze the entire backend — RPC, WS, order polling, the 15m
    stop-loss cadence — for up to the full timeout, every tick. The hook still
    runs on its own raw daemon thread (never a pool slot), so an abandoned
    thread can't exhaust the shared executor."""
    import asyncio
    import threading
    result: dict[str, Any] = {}

    def _run() -> None:
        try:
            result["value"] = fn()
        except BaseException as e:  # noqa: BLE001 — ScriptError/Budget/anything
            result["error"] = e

    t = threading.Thread(target=_run, daemon=True, name=name)
    t.start()
    await asyncio.to_thread(t.join, timeout_s)
    if t.is_alive():
        raise script_sandbox.ScriptBudgetExceeded(
            f"{name} still running after {timeout_s:.2f}s (thread abandoned)")
    if "error" in result:
        raise result["error"]
    return result.get("value")


async def _call_hook(mod: script_sandbox.CompiledScript, hook: str, *args: Any) -> Any:
    """Call a hook with a wall-clock backstop regardless of trust mode, so a
    hook the deterministic trace budget can't interrupt (any C-level op) can
    never wedge the service master loop. Sandboxed hooks additionally run under
    the in-thread line/time trace budget inside mod.call()."""
    timeout = TRUSTED_TIMEOUT_S if mod.trusted else SANDBOX_TIMEOUT_S
    return await _run_bounded(
        lambda: mod.call(hook, *args, budget_ms=DECIDE_BUDGET_MS),
        timeout, f"script-{mod.script_id[:8]}-{hook}")


def _script_daily_pnl(conn, sid: str, env: str, *, paper: bool) -> float:
    """Realized P&L today across BOTH position tables (crypto windows +
    main-market signal follows) — the per-script daily-loss breaker's input.

    Scoped to the CURRENT mode: paper (dry_run) and live rows must never share
    the breaker's bucket, or a morning of simulated paper wins would let real
    live losses run past script_daily_loss_usd the same day. Signal follows
    (bot_positions) are real orders in Live, and paper orders in a Paper account
    (env 'paper'); a Live account's own paper mode has none."""
    total = 0.0
    try:
        row = conn.execute(
            """SELECT COALESCE(SUM(pnl_usd), 0) FROM crypto15m_positions
               WHERE script_id=? AND kalshi_env=? AND resolved=1 AND dry_run=?
                 AND date(COALESCE(resolved_at, last_updated)) = date('now')""",
            (sid, env, 1 if paper else 0),
        ).fetchone()
        total += float(row[0] or 0.0)
    except Exception:
        pass
    if not paper or env == kalshi_auth.PAPER:
        try:
            row = conn.execute(
                """SELECT COALESCE(SUM(pnl_usd), 0) FROM bot_positions
                   WHERE script_id=? AND kalshi_env=? AND resolved=1
                     AND date(COALESCE(resolved_at, last_updated)) = date('now')""",
                (sid, env),
            ).fetchone()
            total += float(row[0] or 0.0)
        except Exception:
            pass
    return total


def _count_open_for_script(conn, sid: str, env: str, *, paper: bool) -> int:
    """Open positions gating script_max_open — mode-scoped like the daily
    P&L, so resting paper rows never consume live slots (or vice versa)."""
    n = 0
    try:
        n += conn.execute(
            """SELECT COUNT(*) FROM crypto15m_positions
               WHERE script_id=? AND kalshi_env=? AND resolved=0 AND dry_run=?""",
            (sid, env, 1 if paper else 0),
        ).fetchone()[0]
    except Exception:
        pass
    if not paper or env == kalshi_auth.PAPER:
        try:
            n += conn.execute(
                """SELECT COUNT(*) FROM bot_positions
                   WHERE script_id=? AND kalshi_env=? AND resolved=0""",
                (sid, env),
            ).fetchone()[0]
        except Exception:
            pass
    return n


def _open_crypto_for_script(conn, sid: str, env: str) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM crypto15m_positions
           WHERE script_id=? AND kalshi_env=? AND resolved=0""",
        (sid, env),
    ).fetchall()
    return [dict(r) for r in rows]


def _already_attempted(conn, sid: str, ticker: str, env: str) -> bool:
    return conn.execute(
        """SELECT 1 FROM crypto15m_positions
           WHERE script_id=? AND ticker=? AND kalshi_env=? LIMIT 1""",
        (sid, ticker, env),
    ).fetchone() is not None


def _record_refusal(sid: str, a: dict, side: str, env: str, reason: str,
                    *, paper: bool = False) -> None:
    """0-contract canceled row: marks the ticker attempted for this script's
    window and shows the refusal in the position history."""
    with db.get_db() as conn:
        pid = db.insert_crypto15m_position(conn, {
            "asset": a["asset"], "series": a.get("series") or "",
            "ticker": a["ticker"], "side": side,
            "direction": crypto15m_trader.direction_for_favorite(side),
            "target_contracts": 0, "entry_limit_cents": 1,
            "client_order_id": f"krypt-scr-{uuid.uuid4().hex[:12]}",
            "close_time": a.get("closeTime") or "", "confidence": 0.0,
            "kalshi_env": env, "status": "canceled",
            "dry_run": 1 if paper else 0,
            "error": reason, "strategy": f"script:{sid[:8]}",
            "script_id": sid,
        })
        crypto15m_trader._mark_resolved(conn, pid, status="canceled",
                                        exit_reason="script_refused")


async def _place_intent(s: dict, a: dict, intent: dict, cfg: dict,
                        env: str, *, paper: bool) -> Optional[dict]:
    """Push a sanitized intent through the rails and place the order.
    Returns the inserted position row (any status) or None on a quiet skip.
    Mirrors _open_entry's crash-safety: the row is inserted BEFORE the POST
    so a lost response can always be reconciled via the client_order_id."""
    sid = str(s["id"])
    if crypto15m_trader.on_list_price(a):
        # run_tick does not ask decide() on Kalshi's cached list price; this is
        # for any other caller. A quiet skip: not an attempt, so the script is
        # asked again once the coin has a current price.
        return None
    side = intent["side"]
    direction = crypto15m_trader.direction_for_favorite(side)
    ticker = a.get("ticker")
    max_cents = int(cfg.get("script_max_entry_cents") or 97)

    if intent["price"] == "ask":
        ask = a.get("upAsk") if side == "up" else a.get("downAsk")
        if not ask or not (0.0 < float(ask) < 1.0):
            return None  # no executable book — retry a later tick, like live
        # Cross WITH a 1c markup so a 1-tick ask move between snapshot and
        # submit still fills (mirrors the built-in taker path's entry_diff).
        limit_cents = min(max_cents + 1, int(round(float(ask) * 100)) + 1)
    else:
        limit_cents = int(intent["price"])

    if limit_cents > max_cents:
        _record_refusal(sid, a, side, env,
                        f"entry {limit_cents}c > script_max_entry_cents {max_cents}c",
                        paper=paper)
        return None

    size_cap = max(1, int(cfg.get("script_max_contracts") or 20))
    contracts = min(
        int(intent.get("size") or max(1, int(cfg.get("crypto15m_order_size", 1)))),
        size_cap,
    )

    # Same hard wall-clock guard as the built-in engine: never order into the
    # last seconds of the settlement window (cancel/fill races settle off-book).
    close_epoch = crypto15m._parse_close_epoch(a.get("closeTime") or "")
    if close_epoch is not None and close_epoch - kalshi_auth.server_now() < 10.0:
        return None

    coid = f"krypt-scr-{a['asset']}-{uuid.uuid4().hex[:8]}"
    row = {
        "asset": a["asset"], "series": a.get("series") or "",
        "ticker": ticker, "side": side, "direction": direction,
        "target_contracts": contracts, "entry_limit_cents": limit_cents,
        "client_order_id": coid, "close_time": a.get("closeTime") or "",
        "confidence": float(a.get("favoritePrice") or 0.0) * 100.0,
        "kalshi_env": env, "strategy": f"script:{sid[:8]}", "script_id": sid,
        "tp_pct": intent.get("take_profit_pct"),
        "sl_cents": intent.get("stop_loss_cents"),
        "mgmt_config": _SCRIPT_MGMT_SNAPSHOT,
    }

    if paper:
        # Paper mode: rest a dry_run row at the same limit the live path would
        # have placed — _paper_manage_position simulates the fill against live
        # quotes on the next crypto15m tick, exactly like paper runners.
        # sent_ms: a paper order that RESTS fills only on an order book read
        # after it was placed (crypto15m_trader.paper_quote).
        row.update({"status": "submitted", "dry_run": True,
                    "sent_ms": latency.engine_now_ms()})
        with db.get_db() as conn:
            pid = db.insert_crypto15m_position(conn, row)
            logger.info(
                f"[scripts] {sid[:8]} PAPER entry {a['asset']} {direction} "
                f"x{contracts} @ {limit_cents}c ({intent.get('reason') or 'no reason'})"
            )
        # An order at or over the ask it was decided on trades at once with
        # the taker fee (when that price is at most 2 s old): as many
        # contracts as the order book showed inside the limit, each at its own
        # price, and the rest waits. Left to the next pass it bought at
        # whatever the ask was by then.
        crypto15m_trader.paper_cross_at_once(pid, a, side, limit_cents, contracts)
        with db.get_db() as conn:
            return db.fetch_crypto15m_by_id(conn, pid)

    # Insert BEFORE the POST (see _open_entry: a crash between POST and insert
    # would otherwise leave a live order with no row and no recovery path).
    row.update({"status": "placing", "dry_run": False})
    with db.get_db() as conn:
        pid = db.insert_crypto15m_position(conn, row)

    try:
        resp = await kalshi_api.place_limit_order(
            ticker=ticker, side=direction, action="buy",
            count=contracts, price_cents=limit_cents, client_order_id=coid,
            pin_env=env,
        )
    except Exception as e:
        # The POST may have landed with the response lost — reconcile by coid
        # before booking an error (an unacknowledged LIVE order would trade
        # real money with no tracking).
        recovered, lookup_ok = await crypto15m_trader._lookup_lost_order(
            coid, ticker or "", pin_env=env)
        with db.get_db() as conn:
            if isinstance(recovered, dict) and recovered.get("order_id"):
                db.update_crypto15m_position(
                    conn, pid, status="submitted",
                    kalshi_order_id=recovered.get("order_id"),
                )
                logger.warning(
                    f"[scripts] {sid[:8]} entry {a['asset']} recovered via "
                    f"client_order_id after order error: {e}")
            elif lookup_ok:
                db.update_crypto15m_position(conn, pid, error=str(e)[:200])
                crypto15m_trader._mark_resolved(conn, pid, status="error")
                logger.error(f"[scripts] {sid[:8]} entry failed {a['asset']}: {e}")
            else:
                # Couldn't check (network down) — leave 'placing'; the crypto
                # manage pass resolves the truth via the coid next tick.
                db.update_crypto15m_position(
                    conn, pid, error=f"UNCONFIRMED: {str(e)[:160]}")
            return db.fetch_crypto15m_by_id(conn, pid)

    order = (resp.get("order") if isinstance(resp, dict) else None) or resp or {}
    with db.get_db() as conn:
        db.update_crypto15m_position(
            conn, pid, status="submitted",
            kalshi_order_id=order.get("order_id") if isinstance(order, dict) else None,
        )
        logger.info(
            f"[scripts] {sid[:8]} entry {a['asset']} {direction} "
            f"x{contracts} @ {limit_cents}c ({intent.get('reason') or 'no reason'})"
        )
        return db.fetch_crypto15m_by_id(conn, pid)


def _pos_lite(r: dict) -> dict:
    """Compact position dict handed to on_fill / on_settle hooks. Built by the
    function the backtest uses, so the two cannot grow different keys."""
    return position_lite(
        r.get("id"), r.get("ticker"), r.get("asset"), r.get("side"),
        r.get("filled_contracts") or 0, r.get("avg_entry_cents"), r.get("status"),
        r.get("pnl_usd"), r.get("exit_reason"), r.get("outcome_correct"))


def _snake_to_camel(k: str) -> str:
    parts = k.split("_")
    return parts[0] + "".join(p.title() for p in parts[1:])


def _sanitize_supervise(raw) -> tuple[dict, list[str]]:
    """(clean snake-key patch limited to the whitelist, rejection notes)."""
    if raw is None:
        return {}, []
    if not isinstance(raw, dict) or not isinstance(raw.get("set"), dict):
        return {}, ["supervise() must return None or {\"set\": {key: value}}"]
    patch: dict = {}
    notes: list[str] = []
    for k, v in raw["set"].items():
        kind = _SUPERVISE_KEYS.get(str(k))
        if kind is None:
            notes.append(f"key '{k}' is not supervisable (ignored)")
            continue
        try:
            if kind == "bool":
                # Engine on/off switches are DISABLE-ONLY from a script: turning
                # an engine OFF is a risk-off action, but turning one ON would
                # deploy the account through an engine that has none of the
                # per-script money rails — an escalation past the script's own
                # caps. Ignore enable attempts; allow disables.
                if bool(v):
                    notes.append(f"'{k}': scripts may turn engines off, not on "
                                 "(ignored)")
                    continue
                patch[str(k)] = False
            elif kind == "float":
                fv = float(v)
                if fv != fv or fv in (float("inf"), float("-inf")):
                    notes.append(f"'{k}': non-finite value (ignored)")
                    continue
                patch[str(k)] = fv
            elif kind == "mode":
                mv = str(v).lower()
                if mv not in ("favorite", "contrarian", "model"):
                    notes.append(f"'{k}' must be favorite|contrarian|model (ignored)")
                    continue
                patch[str(k)] = mv
        except (TypeError, ValueError):
            notes.append(f"'{k}' got a non-{kind} value (ignored)")
    return patch, notes


async def _run_supervise(s: dict, mod: script_sandbox.CompiledScript,
                         cfg: dict, app: dict) -> None:
    """One supervise() call: sanitize the returned patch against the
    whitelist, drop no-ops, rate-limit, and hand the survivors to the host
    (which persists them + pushes the merged config back). Every applied
    patch is audit-logged."""
    sid = str(s["id"])
    raw = await _call_hook(mod, "supervise", dict(app))
    patch, notes = _sanitize_supervise(raw)
    for n in notes:
        logger.info(f"[scripts] {sid[:8]} supervise: {n}")
    if not patch:
        return
    # Drop keys already at the requested value — a script asserting steady
    # state every tick must not spam config writes.
    patch = {k: v for k, v in patch.items() if cfg.get(k) != v}
    if not patch:
        return
    if time.time() - _last_patch_t.get(sid, 0.0) < _SUPERVISE_MIN_INTERVAL_S:
        return
    _last_patch_t[sid] = time.time()
    camel = {_snake_to_camel(k): v for k, v in patch.items()}
    logger.warning(
        f"[scripts] {s.get('name')} ({sid[:8]}) SUPERVISOR config change: {patch}"
    )
    await _emit_event("script:configPatch", {
        "id": sid, "name": s.get("name"), "patch": camel,
    })


async def _paper_script_sell(pos: dict, env: str) -> None:
    """Book a simulated sell for a dry_run script position at the current
    executable bid — the paper counterpart of _place_exit, same booking shape
    as _paper_manage_position's tp/sl sells.

    The bid is the order book's (crypto15m_trader.paper_quote), the price
    manage() was shown. It used to be the single-market page, which Kalshi
    caches: measured 5 to 9c behind the book. No current book, or a market
    that has closed, books nothing: manage() asks again next tick, and after
    the close the 15m pass books the settlement.

    Only the contracts that bid shows are sold (crypto15m_trader.paper_sell):
    the whole position used to sell at the best bid, however few stood there.
    The unsold rest waits at that price as status 'exiting' until it sells or
    the market closes, which is what a real script sale does, and like a real
    one it is no longer handed to manage()."""
    close = crypto15m._parse_close_epoch(pos.get("close_time") or "")
    if close is not None and kalshi_auth.server_now() >= close:
        return
    # The paper stop of the 15m pass and its fast exits book the same row from
    # their own tasks: one at a time, and look at the row again first.
    async with crypto15m_trader.position_lock(int(pos["id"])):
        with db.get_db() as conn:
            pos = db.fetch_crypto15m_by_id(conn, int(pos["id"])) or pos
        if pos.get("resolved") or pos.get("status") != "filled":
            return
        market = await crypto15m_trader.paper_quote(pos["ticker"])
        # None: no quote to exit against (or no contracts shown at it).
        # manage() will re-ask next tick.
        row = crypto15m_trader.paper_sell(pos, market, "script_exit")
    if row is None:
        return
    if row.get("resolved"):
        logger.info(f"[scripts] PAPER script_exit {pos.get('asset')} "
                    f"pnl=${float(row.get('pnl_usd') or 0.0):+.2f}")
    else:
        logger.info(f"[scripts] PAPER script_exit {pos.get('asset')}: sold "
                    f"{row.get('exit_filled_contracts')} of {row.get('filled_contracts')}, "
                    "the rest waits for a buyer")


async def _manage_pass(s: dict, mod: script_sandbox.CompiledScript, cfg: dict,
                       env: str, assets_by_ticker: dict, portfolio: dict) -> None:
    """Run manage(position, ctx) over this script's open FILLED crypto
    positions. 'sell' rides the engine's shared exit machinery (_place_exit →
    exit-fill polling → booking; paper rows book a simulated sell); 'update'
    retunes the row-level tp/sl the exit checks already honor."""
    sid = str(s["id"])
    with db.get_db() as conn:
        rows = _open_crypto_for_script(conn, sid, env)
    for pos in rows:
        if pos.get("status") != "filled" or int(pos.get("filled_contracts") or 0) <= 0:
            continue
        a = assets_by_ticker.get(str(pos.get("ticker")))
        if a is None:
            # The market is not in this pass's snapshot: the coin has no price
            # right now (Paper: "No current price from Kalshi right now."), or
            # the market has closed and its result is not booked yet. manage()
            # would get a position with no minsLeft and no bid; a script that
            # compares them raised and was switched off, for one failed read or
            # after every close, and a script that is off no longer manages
            # what it holds. There is nothing it could sell on either: not
            # called this pass. The row's own stop and take-profit, and the
            # settlement, are the 15m pass's work and carry on.
            logger.debug(
                f"[scripts] {sid[:8]} manage {pos.get('asset')}: no market data "
                "this pass, not called")
            continue
        ctx = live_ctx(a, portfolio)
        bid_cents = None
        if pos.get("side") == "up":
            yb = a.get("yesBid")
            bid_cents = round(float(yb) * 100, 1) if yb else None
        else:
            ya = a.get("yesAsk")
            # An ask of 1.00 is nobody offering YES: no bid for DOWN, so None,
            # as the guide says and as an UP position has always had it. It
            # came out as a bid of 0.0 and unrealizedPct -1.0.
            bid_cents = (round((1.0 - float(ya)) * 100, 1)
                         if ya and float(ya) < 1.0 else None)
        entry_c = float(pos.get("avg_entry_cents") or pos.get("entry_limit_cents") or 0)
        pos_lite = {
            "ticker": pos.get("ticker"), "asset": pos.get("asset"),
            "side": pos.get("side"),
            "contracts": int(pos.get("filled_contracts") or 0),
            "avgEntryCents": entry_c, "curBidCents": bid_cents,
            "minsLeft": ctx.get("minsLeft"),
            "tpPct": pos.get("tp_pct"), "slCents": pos.get("sl_cents"),
            "unrealizedPct": round((bid_cents - entry_c) / entry_c, 4)
            if bid_cents is not None and entry_c > 0 else None,
        }
        act_raw = await _call_hook(mod, "manage", pos_lite, ctx)
        act, err = sanitize_manage(act_raw)
        if err:
            raise script_sandbox.ScriptError(f"manage(): {err}")
        if act is None:
            continue
        if act["action"] == "sell":
            if pos.get("dry_run"):
                await _paper_script_sell(pos, env)
            else:
                # _place_exit prices at the real orderbook bid, falling back to
                # the quote handed to it. That quote is the live ticker, else
                # the order book, and the cached market page only when neither
                # can be read (crypto15m_trader.exit_quote): it used to be the
                # page whenever the ticker was quiet, about 25 s behind. With
                # no quote at all nothing is sent (a stale snapshot bid is not
                # a substitute) and manage() is asked again next tick;
                # _place_exit itself sends nothing when nobody quotes the
                # market, where it once rested the whole position at 0.1c.
                market = await crypto15m_trader.exit_quote(pos["ticker"])
                if market is None:
                    logger.info(
                        f"[scripts] {sid[:8]} manage sell {pos.get('asset')}: "
                        "no market quote — retry next tick")
                    continue
                # 'script_exit' sells AT the bid — slippage-through only
                # applies to stop_loss.
                async with crypto15m_trader.position_lock(pos["id"]):
                    with db.get_db() as conn:
                        now_pos = db.fetch_crypto15m_by_id(conn, pos["id"])
                    # Its stop may have sold it while the script was thinking.
                    if now_pos and now_pos.get("status") == "filled" and not now_pos.get("resolved"):
                        await crypto15m_trader._place_exit(
                            now_pos, market, cfg, reason="script_exit")
        else:  # update
            fields = {}
            if "take_profit_pct" in act:
                fields["tp_pct"] = act["take_profit_pct"] or None
            if "stop_loss_cents" in act:
                fields["sl_cents"] = act["stop_loss_cents"] or None
            if fields:
                with db.get_db() as conn:
                    db.update_crypto15m_position(conn, int(pos["id"]), **fields)


def _fetch_new_signals() -> list[tuple[dict, str]]:
    """New whale/momentum signals since the last pass (high-water marks).
    First pass just baselines the marks — scripts never replay the backlog."""
    out: list[tuple[dict, str]] = []
    try:
        with db.get_db() as conn:
            for table, source in (("whale_trades", "whale"), ("alerts", "momentum")):
                mark = _sig_marks[source]
                if mark is None:
                    row = conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()
                    _sig_marks[source] = int(row[0] or 0)
                    continue
                rows = conn.execute(
                    f"""SELECT * FROM {table} WHERE id > ?
                        ORDER BY id ASC LIMIT 50""",
                    (mark,),
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    _sig_marks[source] = max(_sig_marks[source] or 0, int(d["id"]))
                    out.append((d, source))
    except Exception as e:
        logger.debug(f"[scripts] signal fetch: {e}")
    return out


async def _place_signal_follow(s: dict, sig: dict, source: str, act: dict,
                               cfg: dict, env: str) -> Optional[dict]:
    """Follow a signal on ITS side (scripts filter/size, never side-flip):
    a bot_positions row tagged with the script id, managed to settlement by
    the main engine's poll/reconcile machinery like any signal trade."""
    sid = str(s["id"])
    ticker = str(sig.get("ticker") or "")
    direction = str(sig.get("taker_side") or sig.get("direction") or "").lower()
    if not ticker or direction not in ("yes", "no"):
        return None
    max_cents = int(cfg.get("script_max_entry_cents") or 97)
    ask = None
    try:
        m = await kalshi_api.fetch_market(ticker)
        if m:
            ya = crypto15m._price_dollars(m, "yes_ask")
            yb = crypto15m._price_dollars(m, "yes_bid")
            if direction == "yes":
                ask = trader.reach_cents(ya * 100) if ya else None
            else:
                ask = trader.reach_cents((1.0 - yb) * 100) if yb else None
    except Exception as e:
        logger.debug(f"[scripts] signal quote {ticker}: {e}")
    if not ask or not (1 <= int(ask) <= 99):
        return None
    limit_cents = int(ask)
    if limit_cents > max_cents:
        return None
    spend = float(act.get("sizeUsd") or cfg.get("fixed_trade_usd") or 5.0)
    contracts = int(spend // (limit_cents / 100.0))
    contracts = min(max(contracts, 1), max(1, int(cfg.get("script_max_contracts") or 20)))
    coid = f"krypt-scrs-{uuid.uuid4().hex[:10]}"
    # bot_positions is UNIQUE(signal_source, signal_id, kalshi_env).
    # whale_trades.id and alerts.id are independent sequences, and every
    # enabled script is handed the same signal list — so a bare source of
    # "script" collides whenever two scripts follow one signal, or a whale id
    # equals an alert id. Scope the source to this script + stream so the key
    # is always unique.
    row = {
        "signal_source": f"script:{sid[:8]}:{source}",
        "signal_id": int(sig.get("id") or 0),
        "ticker": ticker, "event_ticker": sig.get("event_ticker") or "",
        "title": sig.get("title") or ticker,
        "category": sig.get("category") or "",
        "direction": direction, "action": "buy",
        "target_contracts": contracts, "limit_price_cents": limit_cents,
        "client_order_id": coid, "confidence": 0.0, "edge_pts": 0.0,
        "signal_price": float(limit_cents), "kalshi_env": env,
        # 'submitted' with a NULL kalshi_order_id: the main poll loop's
        # NULL-kid recovery resolves the truth via the coid (same contract
        # _book_lost_entry relies on).
        "status": "submitted",
    }
    # Insert BEFORE the POST (same crash-safety as _place_intent/_open_entry:
    # a timed-out-but-delivered POST or a crash mid-placement must never leave
    # a live order with no row — it would be invisible to every money rail).
    with db.get_db() as conn:
        pid = db.insert_bot_position(conn, row)
        conn.execute("UPDATE bot_positions SET script_id=? WHERE id=?",
                     (sid, pid))
    try:
        resp = await kalshi_api.place_limit_order(
            ticker=ticker, side=direction, action="buy",
            count=contracts, price_cents=limit_cents, client_order_id=coid,
            pin_env=env,
        )
    except Exception as e:
        # The POST may have landed with the response lost — reconcile by coid
        # before booking an error.
        found, confirmed = await crypto15m_trader._lookup_lost_order(coid, ticker, pin_env=env)
        with db.get_db() as conn:
            if isinstance(found, dict) and found.get("order_id"):
                db.update_bot_position(
                    conn, pid, kalshi_order_id=found.get("order_id"))
                logger.warning(
                    f"[scripts] {sid[:8]} signal follow {ticker} recovered via "
                    f"client_order_id after order error: {e}")
            elif confirmed:
                # Confirmed absent — the order never landed.
                db.update_bot_position(
                    conn, pid, status="error", resolved=1,
                    error=str(e)[:200])
                logger.error(
                    f"[scripts] {sid[:8]} signal follow {ticker} failed: {e}")
            else:
                # Couldn't check (network down) — leave 'submitted' with no
                # order id; the poll loop's coid recovery resolves it.
                db.update_bot_position(
                    conn, pid, error=f"UNCONFIRMED: {str(e)[:160]}")
            return db.fetch_position_by_id(conn, pid)
    order = (resp.get("order") if isinstance(resp, dict) else None) or resp or {}
    oid = order.get("order_id") if isinstance(order, dict) else None
    with db.get_db() as conn:
        if oid:
            db.update_bot_position(conn, pid, kalshi_order_id=oid)
        # No order id in an accepted response: keep the row — the NULL-kid
        # coid recovery finds the real order instead of silently dropping it.
        logger.info(
            f"[scripts] {sid[:8]} follows {source} signal: {ticker} "
            f"{direction} x{contracts} @ {limit_cents}c"
        )
        return db.fetch_position_by_id(conn, pid)


async def _notify_lifecycle(scripts_by_id: dict[str, dict], env: str) -> None:
    """Deliver on_fill / on_settle for script positions whose lifecycle moved
    since we last looked (managed by the crypto15m pass, so we observe)."""
    with db.get_db() as conn:
        rows = conn.execute(
            """SELECT * FROM crypto15m_positions
               WHERE script_id IS NOT NULL AND kalshi_env=?
                 AND (
                   (resolved=0 AND filled_contracts > 0)
                   OR (resolved=1 AND datetime(COALESCE(resolved_at, last_updated))
                       >= datetime('now', '-1 hour'))
                 )""",
            (env,),
        ).fetchall()
    global _lifecycle_primed
    if not _lifecycle_primed:
        # Baseline pass: everything already filled/resolved predates this
        # process — mark delivered without calling hooks (at-most-once).
        for r in rows:
            r = dict(r)
            pid = int(r.get("id") or 0)
            if (r.get("filled_contracts") or 0) > 0:
                _notified_fill.add(pid)
            if r.get("resolved"):
                _notified_settle.add(pid)
        _lifecycle_primed = True
        return
    for r in rows:
        r = dict(r)
        sid = str(r.get("script_id") or "")
        s = scripts_by_id.get(sid)
        if not s or not s.get("enabled"):
            continue
        mod = _compiled.get(sid)
        if mod is None:
            continue
        pid = int(r.get("id") or 0)
        try:
            if (r.get("filled_contracts") or 0) > 0 and pid not in _notified_fill:
                _notified_fill.add(pid)
                await _call_hook(mod, "on_fill", _pos_lite(r), mod.state)
            if r.get("resolved") and pid not in _notified_settle:
                _notified_settle.add(pid)
                await _call_hook(mod, "on_settle", _pos_lite(r), mod.state)
        except script_sandbox.ScriptError as e:
            _disable(sid, str(e))
            await _emit_event("script:status",
                              {"id": sid, "enabled": False, "lastError": str(e)})
    # Bound the sets by dropping ids that left the query window (resolved
    # >1h ago can never be re-selected, so dropping them can't re-deliver —
    # unlike the old wholesale clear(), which re-fired the last hour).
    current = {int(dict(r).get("id") or 0) for r in rows}
    _notified_fill.intersection_update(current)
    _notified_settle.intersection_update(current)


def _save_states() -> None:
    global _last_state_save
    if time.time() - _last_state_save < STATE_SAVE_EVERY_S:
        return
    _last_state_save = time.time()
    for sid, mod in list(_compiled.items()):
        try:
            blob = json.dumps(mod.state)[:64 * 1024]
            with db.get_db() as conn:
                db.update_user_script(conn, sid, state_json=blob)
        except (TypeError, ValueError):
            pass  # non-JSON state — skipped, documented limitation
        except Exception as e:
            logger.debug(f"[scripts] state save {sid[:8]}: {e}")


async def _drain_logs(sid: str, mod: script_sandbox.CompiledScript) -> None:
    lines = mod.drain_logs()
    if lines:
        await _emit_event("script:log", {"id": sid, "lines": lines[-40:]})


async def run_tick(cfg: dict, *, authed: bool) -> None:
    """One engine pass: for each enabled script × asset, ask decide() and
    place qualifying intents. Called from the service master loop; every
    failure path is contained per-script."""
    if not cfg.get("scripts_live_enabled"):
        return
    # Paper mode is the master: every script entry is simulated, whatever
    # scripts_paper_mode says. That switch can only narrow Live, never widen
    # Paper.
    paper = bool(cfg.get("scripts_paper_mode")) or kalshi_auth.is_paper()
    if not authed and not paper:
        return  # real orders need auth; paper mode can simulate without it
    with db.get_db() as conn:
        scripts = db.list_user_scripts(conn)
    enabled = [s for s in scripts if s.get("enabled")]
    max_enabled = int(cfg.get("script_max_enabled") or 10)
    enabled = enabled[:max_enabled]
    if not enabled:
        return
    env = kalshi_auth.get_env()
    scripts_by_id = {str(s["id"]): s for s in scripts}

    # The account-wide daily stop-loss/take-profit halts every engine trading
    # this account (main + crypto15m) — scripts share the same account and
    # must respect it too. Blocks NEW live entries only: manage()/exits,
    # lifecycle hooks, and paper simulation all keep running.
    risk_blocked = False
    # A signal follow is an ordinary order, and in a Paper account orders go to
    # the paper exchange like the main bot's. Only a Live account's own "Paper
    # mode" cannot simulate one, so there the hook is not called.
    follows = authed and (not paper or env == kalshi_auth.PAPER)
    if not paper or follows:
        try:
            risk_blocked, risk_reason = trader._is_blocked_by_daily_risk(cfg, env)
            if risk_blocked:
                logger.info(f"[scripts] entries blocked by daily risk: {risk_reason}")
        except Exception:
            risk_blocked = False

    # Lifecycle notifications first (fills/settlements since last tick).
    try:
        await _notify_lifecycle(scripts_by_id, env)
    except Exception as e:
        logger.debug(f"[scripts] lifecycle notify: {e}")

    kalshi_index.touch()            # a script is about to decide on these prices
    snap = await crypto15m.snapshot(cfg)
    assets = [a for a in (snap.get("assets") or [])
              if a.get("hasMarket") and a.get("ticker")]
    # A paper sale a script asks for below is booked on the book it was shown.
    crypto15m_trader.note_snapshot_books(assets, snap.get("fetchedMs"))
    assets_by_ticker = {str(a.get("ticker")): a for a in assets}
    # Fetched once per tick, shared by every signal script.
    new_signals = _fetch_new_signals()
    balance_usd = None
    if authed:
        try:
            cents, _port = await trader.refresh_balance(cfg, force=False)
            if cents > 0:
                balance_usd = round(cents / 100.0, 2)
        except Exception:
            pass

    for s in enabled:
        sid = str(s["id"])
        mod = await _get_compiled(s)
        if mod is None:
            await _emit_event("script:status", {
                "id": sid, "enabled": False,
                "lastError": "compile failed (see script page)"})
            continue
        # Per-script daily loss circuit breaker (both position tables).
        try:
            with db.get_db() as conn:
                day_pnl = _script_daily_pnl(conn, sid, env, paper=paper)
                open_count = _count_open_for_script(conn, sid, env, paper=paper)
                open_crypto = _open_crypto_for_script(conn, sid, env)
            # 0 explicitly means "off" (documented), so only default when the
            # key is missing — `or 25.0` would silently re-arm a user-set 0.
            _lc = cfg.get("script_daily_loss_usd")
            loss_cap = float(_lc) if _lc is not None else 25.0
            if loss_cap > 0 and day_pnl <= -loss_cap:
                reason = (f"daily loss cap hit ({day_pnl:.2f} <= "
                          f"-{loss_cap:.2f} USD) — re-enable tomorrow or raise the cap")
                _disable(sid, reason)
                await _emit_event("script:status",
                                  {"id": sid, "enabled": False, "lastError": reason})
                continue
        except Exception as e:
            logger.debug(f"[scripts] risk query {sid[:8]}: {e}")
            continue

        portfolio = portfolio_ctx(
            balance_usd, [_pos_lite(p) for p in open_crypto], open_count, day_pnl)

        # ── manage(): dynamic exits over open crypto positions ────────
        try:
            if "manage" in mod.hooks and open_crypto:
                await _manage_pass(s, mod, cfg, env, assets_by_ticker, portfolio)
        except script_sandbox.ScriptError as e:
            _disable(sid, str(e))
            await _emit_event("script:status",
                              {"id": sid, "enabled": False, "lastError": str(e)})
            await _drain_logs(sid, mod)
            continue

        # ── decide(): crypto window entries ───────────────────────────
        max_open = int(cfg.get("script_max_open") or 2)
        died = False
        if "decide" in mod.hooks and (paper or not risk_blocked):
            for a in assets:
                if open_count >= max_open:
                    break
                if not crypto15m.asset_enabled(cfg, str(a.get("asset") or "")):
                    continue
                if crypto15m_trader.on_list_price(a):
                    # Kalshi's cached market list, about 25 s behind (the
                    # ticker is quiet and the order book could not be read):
                    # decide() is not asked on it, in Live or in a Live
                    # account's Paper mode, as it is not asked about a coin
                    # with no market. Scripts bought on that old price. Not an
                    # attempt: the coin is offered again in the next pass.
                    # manage() and the row's own stop are not touched.
                    if crypto15m_trader._warn_once(f"script-list:{a.get('asset')}", 60.0):
                        logger.info(
                            f"[scripts] {a.get('asset')}: no current price from "
                            "Kalshi this pass, so decide() is not asked about it")
                    continue
                try:
                    with db.get_db() as conn:
                        if _already_attempted(conn, sid, str(a.get("ticker")), env):
                            continue
                except Exception:
                    continue
                ctx = live_ctx(a, portfolio)
                try:
                    raw = await _call_hook(mod, "decide", ctx)
                except script_sandbox.ScriptError as e:
                    _disable(sid, str(e))
                    await _emit_event("script:status",
                                      {"id": sid, "enabled": False, "lastError": str(e)})
                    died = True
                    break
                if raw is None:
                    continue
                intent, err = sanitize_intent(raw)
                if err:
                    _disable(sid, f"malformed intent: {err}")
                    await _emit_event("script:status",
                                      {"id": sid, "enabled": False,
                                       "lastError": f"malformed intent: {err}"})
                    died = True
                    break
                try:
                    placed = await _place_intent(s, a, intent, cfg, env, paper=paper)
                except Exception as e:
                    logger.error(f"[scripts] place {sid[:8]} {a.get('asset')}: {e}")
                    continue
                if placed is not None:
                    open_count += 1
        if died:
            await _drain_logs(sid, mod)
            continue

        # ── decide_signal(): whale/momentum signal follows ────────────
        if ("decide_signal" in mod.hooks and new_signals
                and follows and not risk_blocked):
            for sig, source in new_signals:
                if open_count >= max_open:
                    break
                try:
                    raw = await _call_hook(mod, "decide_signal", signal_to_js(sig, source))
                except script_sandbox.ScriptError as e:
                    _disable(sid, str(e))
                    await _emit_event("script:status",
                                      {"id": sid, "enabled": False, "lastError": str(e)})
                    died = True
                    break
                act, err = sanitize_signal_action(raw)
                if err:
                    _disable(sid, f"malformed decide_signal return: {err}")
                    died = True
                    break
                if act is None:
                    continue
                try:
                    placed = await _place_signal_follow(s, sig, source, act, cfg, env)
                except Exception as e:
                    logger.error(f"[scripts] signal follow {sid[:8]}: {e}")
                    continue
                if placed is not None:
                    open_count += 1
        if died:
            await _drain_logs(sid, mod)
            continue

        # ── supervise(): whitelisted config / engine switching ────────
        try:
            if "supervise" in mod.hooks:
                app = {
                    "hourUtc": datetime.now(timezone.utc).hour,
                    "balanceUsd": balance_usd,
                    "scriptTodayPnlUsd": round(day_pnl, 2),
                    "engines": {
                        "mainTrading": bool(cfg.get("enable_trading")),
                        "whales": bool(cfg.get("trade_whales")),
                        "momentum": bool(cfg.get("trade_momentum")),
                        "crypto15m": bool(cfg.get("crypto15m_enabled")),
                    },
                    "config": {k: cfg.get(k) for k in _SUPERVISE_KEYS},
                    "assets": [{
                        "asset": a.get("asset"), "minsLeft": a.get("minsLeft"),
                        "sigma1m": a.get("sigma1m"), "modelProb": a.get("modelProb"),
                        "favoritePrice": a.get("favoritePrice"),
                    } for a in assets],
                }
                await _run_supervise(s, mod, cfg, app)
        except script_sandbox.ScriptError as e:
            _disable(sid, str(e))
            await _emit_event("script:status",
                              {"id": sid, "enabled": False, "lastError": str(e)})

        await _drain_logs(sid, mod)
    _save_states()
