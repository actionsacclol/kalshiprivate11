from __future__ import annotations

import asyncio
import concurrent.futures as _cf
import io
import json
import logging
import logging.handlers
import multiprocessing as _mp
import os
import random
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

# An MCP client (Claude Desktop, Codex) launched THIS executable as a stdio
# bridge to the app that is already running. Dispatch before logging setup and
# before any engine import: the bridge must not open backend.log, read the
# credential store, or become a second trading engine on the same account.
if __name__ == "__main__" and "--mcp-stdio" in sys.argv[1:]:
    import mcp_bridge
    sys.exit(mcp_bridge.main(sys.argv[1:]))


_log_q: asyncio.Queue | None = None


class _StdoutHandler(logging.Handler):

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        source = "backend"
        if record.name.startswith("trader"):
            source = "trader"
        elif record.name.startswith("scanner"):
            source = "whale" if "whale" in msg.lower()[:20] else "momentum"
        elif record.name.startswith("remote"):
            source = "remote"
        elif record.name.startswith("terminal") or record.name.startswith("crossvenue"):
            source = "terminal"
        elif record.name.startswith("webhook") or record.name.startswith("discord"):
            source = "discord"
        try:
            evt = {
                "type": "log",
                "level": record.levelname,
                "source": source,
                "msg": msg,
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            sys.stdout.write(json.dumps(evt) + "\n")
            sys.stdout.flush()
        except Exception:
            pass


def _setup_logging() -> None:
    log_dir_base = os.environ.get("KRYPT_TRADER_USERDATA")
    if log_dir_base:
        log_dir = Path(log_dir_base) / "logs"
    else:
        log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter(
        "[%(asctime)s] %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    # Credentials must never reach a log file or the Logs page: a beta user
    # pasting their log into a chat is the most likely way a token escapes.
    #
    # The filter goes on the HANDLERS, not on the root logger. A filter
    # attached to a logger only runs for records created BY that logger —
    # records from `logging.getLogger("trader")` propagate straight to the
    # root's handlers without ever passing it. On the handlers it covers
    # everything, which is the whole point.
    try:
        import logscrub
        _scrub_filter = logscrub.ScrubFilter()
    except Exception:
        _scrub_filter = None
    fh = logging.handlers.RotatingFileHandler(
        log_dir / "backend.log", maxBytes=10 * 1024 * 1024,
        backupCount=5, encoding="utf-8",
    )
    fh.setFormatter(fmt)
    if _scrub_filter is not None:
        fh.addFilter(_scrub_filter)
    root.addHandler(fh)
    sh = _StdoutHandler()
    sh.setFormatter(fmt)
    if _scrub_filter is not None:
        sh.addFilter(_scrub_filter)
    root.addHandler(sh)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    # The AI SDKs run on httpx2 (see ai_providers.counted_client), whose
    # logger announces every request line at INFO -- the same chatter the two
    # lines above keep out of backend.log.
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpcore2").setLevel(logging.WARNING)




_setup_logging()
logger = logging.getLogger("service")


import db  # noqa: E402
import kalshi_api  # noqa: E402
import kalshi_auth  # noqa: E402
import scanner  # noqa: E402
import crypto15m  # noqa: E402
import trader  # noqa: E402
import crypto15m_trader  # noqa: E402
import crypto15m_record  # noqa: E402
import heavy_jobs  # noqa: E402
import latency  # noqa: E402
import poll_clock  # noqa: E402
import market_history  # noqa: E402
import price_tape  # noqa: E402
import public_prints  # noqa: E402
import script_engine  # noqa: E402
import script_sandbox  # noqa: E402
import perps_ws  # noqa: E402
import perps_farmer  # noqa: E402
import kalshi_perps_api  # noqa: E402
import webhook  # noqa: E402
import cf_ws  # noqa: E402
import kalshi_ws  # noqa: E402
import kalshi_index  # noqa: E402
import kalshi_fees  # noqa: E402
import spot_ws  # noqa: E402
import terminal  # noqa: E402
import remote  # noqa: E402
import ai_analyst  # noqa: E402
import forecast_ledger  # noqa: E402
import paper_book  # noqa: E402
import paper_exchange  # noqa: E402
import mcp_server  # noqa: E402
import mcp_agents  # noqa: E402
import mcp_workbench  # noqa: E402  (registers the research/scripts/settings tools)
import shard_rail  # noqa: E402
import autopilot  # noqa: E402
import health  # noqa: E402
import kalshi_key_check  # noqa: E402
import remote_discord  # noqa: E402
import remote_telegram  # noqa: E402
from config import DEFAULT_CONFIG, merge_with_defaults, scope_env  # noqa: E402

# Research data (recorded 15m signals/ticks, backtests over them) is market
# data from Kalshi PRODUCTION whatever mode the app trades in. The ledger
# scope (paper | production) only ever applies to positions and money.
DATA_ENV = "production"


def _iso_utc(s: Any) -> Any:
    if not s:
        return s
    if not isinstance(s, str):
        return s
    s = s.strip()
    if not s:
        return s
    if s.endswith("Z") or "+" in s[10:] or s.count("-") > 2:
        return s.replace(" ", "T")
    return s.replace(" ", "T") + "Z"




class State:
    cfg: dict[str, Any] = dict(DEFAULT_CONFIG)
    auth_ok: bool = False
    paused: bool = False
    last_whale_scan_at: str | None = None
    last_momentum_scan_at: str | None = None
    last_trade_scan_at: str | None = None
    started_at: str = ""
    active_run_id: int = 0
    # Set by the kalshi_ws callbacks to wake an immediate poll/resolve instead of
    # waiting for the timer (WS pushes the event; REST stays the source of truth).
    ws_fill_pending: bool = False
    ws_resolve_pending: bool = False
    # A whale-sized trade just hit the WS tape → run the whale scan (and the
    # trade scan behind it) NOW instead of waiting out the scan timers. The
    # timers alone added ~70s average from tape-print to our order — fatal for
    # whale-following, where being late means worse prices.
    ws_whale_pending: bool = False
    # A WS fill arrived → wake the 15m executor tick immediately (entry-fill
    # recognition arms the stop-loss/TP up to one poll interval sooner).
    ws_c15_pending: bool = False
    # The bot's trade scan is running, so an order may be going out this moment.
    trade_scan_running: bool = False
    # Kalshi API usage tier (basic|advanced|expert|…) + last upgrade attempt time.
    # Advanced (3x write throughput) is auto-requested once eligible.
    api_tier: str = ""
    last_api_upgrade_at: float = 0.0


STATE = State()
# The shard rail reads the live config at the moment an order goes out.
shard_rail.GET_CFG = lambda: merge_with_defaults(dict(STATE.cfg or {}))

# How often forecasts are checked for settlement and paper positions paid out.
FORECAST_RESOLVE_SEC = 300.0




_stdout_lock = asyncio.Lock()


async def _send(obj: dict) -> None:
    line = json.dumps(obj, default=str) + "\n"
    async with _stdout_lock:
        sys.stdout.write(line)
        sys.stdout.flush()


async def emit_event(name: str, data: Any = None) -> None:
    await _send({"type": "event", "name": name, "data": data})


async def respond_ok(req_id: str, result: Any = None) -> None:
    await _send({"type": "rpc", "id": req_id, "ok": True, "result": result})


async def respond_err(req_id: str, msg: str, code: Optional[str] = None) -> None:
    out = {"type": "rpc", "id": req_id, "ok": False, "error": msg}
    if code:
        out["code"] = code
    await _send(out)


def human_error(e: BaseException) -> str:
    """What a failed RPC tells the user: the exception's own words, never
    "KeyError: 'x'" or "TimeoutError: " — the class goes in the response's
    `code` and the full detail in the log. Scrubbed like a log line, because
    an exception message can quote whatever the failing call was handed."""
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        msg = str(e).strip() or "Timed out waiting for a reply. Try again."
    elif isinstance(e, KeyError):
        msg = f"Missing value: {e.args[0]}" if e.args else "A required value was missing."
    else:
        msg = str(e).strip() or "Something went wrong in the backend. Details are in the log."
    try:
        import logscrub
        msg = logscrub.scrub(msg)
    except Exception:
        pass
    return msg[:500]




async def _start_run_if_balance_known(env: str, cents: int) -> None:
    """Start a bot_run only when the balance is actually known. A cold/failed
    balance fetch returns (0,0); recording that as start_total would poison
    bot_runs (the per-run P&L shown on History), so defer instead."""
    if trader.cached_balance(env) is None:
        logger.warning(f"deferring bot_run start ({env}): balance not yet known")
        return
    with db.get_db() as conn:
        stats = db.aggregate_stats(conn, env)
        # Account-wide, not bot-only — see the note below; a manual fill moves
        # cash, so the portfolio term has to include it or the total drops.
        port_usd = (db.open_filled_cost_usd(conn, env)
                    + db.open_crypto15m_filled_cost_usd(conn, env))
        STATE.active_run_id = db.start_bot_run(
            conn, env=env,
            cash_usd=cents / 100.0,
            portfolio_usd=port_usd,
            lifetime_trades=int(stats.get("total_opened") or 0),
            lifetime_wins=int(stats.get("wins") or 0),
            lifetime_losses=int(stats.get("losses") or 0),
        )
    logger.info(
        f"Bot run #{STATE.active_run_id} started "
        f"(env={env}, start_total=${cents / 100.0 + port_usd:.2f})"
    )


async def _build_account_snapshot() -> dict:
    env = kalshi_auth.get_env()
    cash_cents = 0
    balance_known = False
    if STATE.auth_ok:
        try:
            await trader.refresh_balance(STATE.cfg, force=False)
        except Exception:
            pass
        # Read the displayed balance from the last-known-good per-env cache, NOT
        # from the refresh return value: a failed poll on a cold cache returns
        # (0,0), which would flash the UI balance to $0 and back. The cache holds
        # the last successful fetch and is only overwritten by another success.
        bal = trader.cached_balance(env)
        if bal is not None:
            cash_cents = int(bal.get("cents", 0))
            balance_known = True
    cash_usd = cash_cents / 100.0
    # Kalshi's /portfolio/balance returns ONLY cash, and does NOT reduce it for
    # resting/unfilled orders — so value open positions at the cost basis of
    # FILLED contracts (open_cost). Counting unfilled committed notional would
    # double-count cash that's still in `balance` (it briefly inflated total, e.g.
    # $212 on a $142 balance). A filled buy already reduced cash, so
    # cash + filled-cost reconstructs the account and stays P&L-neutral as an
    # order goes submitted -> filled; total moves only on a real settlement,
    # which is what keeps daily P&L and the daily stop-loss correct.
    with db.get_db() as conn:
        stats_env = db.aggregate_stats(conn, env)
        stats_paper = db.aggregate_stats(conn, db.PAPER_ENV)
        stats_prod = db.aggregate_stats(conn, db.LIVE_ENV)
        stats_retired = db.aggregate_stats(conn, db.RETIRED_ENV)
        crypto_open_cost = db.open_crypto15m_filled_cost_usd(conn, env)
        # aggregate_stats deliberately EXCLUDES manual rows (db.py:2461) — it
        # measures the bot. But cash_usd comes from Kalshi and does fall when a
        # hand-placed order fills, so using the bot-only figure for the account
        # total broke the cash+filled-cost identity this snapshot is built on:
        # every manual buy read as an instant loss of its full cost. That total
        # feeds the daily stop-loss, so a $60 hand-buy on a $500 account tripped
        # a 5% day stop and halted the main engine, the 15m engine and every
        # user script — with nothing actually lost. open_filled_cost_usd is the
        # account-wide value, and its own docstring says so.
        account_open_cost = db.open_filled_cost_usd(conn, env)
        # A just-filled entry or just-resolved settlement means the exchange's
        # cash and our open-cost ledger are momentarily out of step — flag it
        # so the UI can say "syncing" instead of flashing a phantom dip.
        balance_syncing = db.recent_balance_transition(conn, env)
    open_cost = stats_env["open_cost"]          # bot-only, for the bot stats
    # Include 15m-crypto held cost (those positions are excluded from the main
    # bot_positions reconcile import, so add their cost here or the total would
    # under-count the cash already spent on them).
    port_usd = account_open_cost + crypto_open_cost
    if env == db.PAPER_ENV:
        # One paper bankroll: the agents' open paper positions were bought
        # out of the same cash, so they are part of the account's value.
        try:
            port_usd += paper_book.agents_open_cost_usd()
        except Exception as e:
            logger.debug(f"paper agents' open cost unavailable: {e}")
    total = cash_usd + port_usd

    paper = env == db.PAPER_ENV
    user_start = float(STATE.cfg.get("start_bankroll_usd", 0.0) or 0.0)
    if paper:
        # The paper account's bankroll IS its baseline: it is the number the
        # user chose to start from, and Reset puts the book back on it.
        baseline = paper_exchange.bankroll()
        baseline_source = "paper"
    elif user_start > 0:
        baseline = user_start
        baseline_source = "user"
    else:
        with db.get_db() as conn:
            earliest = db.earliest_pnl_total(conn, env)
        if earliest and earliest > 0:
            baseline = earliest
            baseline_source = "auto"
        else:
            baseline = total if total > 0 else 0.0
            baseline_source = "live"
    roi = ((total - baseline) / baseline * 100.0) if baseline > 0 else 0.0

    wl = stats_env["wins"] + stats_env["losses"]
    wr = (stats_env["wins"] / wl * 100.0) if wl else 0.0
    # Open positions are valued at cost (no live mark-to-market), so there is no
    # unrealized P&L to report.
    unrealized = 0.0

    with db.get_db() as conn:
        first_today = db.first_snapshot_of_today(
            conn, env, int(STATE.cfg.get("trading_timezone_offset_min", 0) or 0))
        bankroll_baseline_snap = db.earliest_pnl_total(conn, env)
        active_run = db.get_active_run(conn, env) if STATE.active_run_id else None

    today_balance_baseline = (
        float(first_today["total_usd"]) if first_today else None
    )
    today_balance_pnl = (
        total - today_balance_baseline
        if today_balance_baseline is not None else 0.0
    )
    alltime_balance_baseline = (
        float(bankroll_baseline_snap)
        if bankroll_baseline_snap is not None else baseline
    )
    alltime_balance_pnl = total - alltime_balance_baseline

    if active_run:
        session_baseline = float(active_run.get("start_total_usd") or 0.0)
        session_started_at = _iso_utc(
            active_run.get("started_at") or STATE.started_at
        )
        session_run_id = int(active_run.get("id") or 0)
    else:
        session_baseline = total
        session_started_at = STATE.started_at
        session_run_id = 0
    session_pnl = total - session_baseline if session_baseline > 0 else 0.0
    session_roi = (
        (session_pnl / session_baseline * 100.0)
        if session_baseline > 0 else 0.0
    )

    # Where the cash actually SITS. Kalshi allocates collateral per exchange
    # shard and does not rebalance for retail accounts, so `cashUsd` above is
    # an account total that no single order can spend — an order fills only
    # against the shard hosting its market, and the rejection does not say so.
    # Read from the balance cache trader.refresh_balance already populated, so
    # this costs no extra request.
    #
    # None, not {}: cached_shard_balances returns None for UNKNOWN (no
    # successful read yet, or a subaccount-restricted key whose response
    # carries no breakdown). Rendering an unknown split as "every shard is
    # empty" is the confident-zero this app refuses to print.
    shard_cash = None
    if STATE.auth_ok:
        shards = trader.cached_shard_balances(env)
        if shards:
            shard_cash = {
                str(idx): {
                    "name": kalshi_api.shard_name(idx),
                    "cashUsd": round(float(dollars), 2),
                }
                for idx, dollars in sorted(shards.items())
            }

    return {
        # Keyed by index so a transfer can be addressed without mapping a
        # display name back to one. null = unknown, never "all zero".
        "shardCash": shard_cash,
        # Sent with the data rather than hardcoded in the renderer, like
        # every other Kalshi link (the renderer names no hosts).
        "shardTransferUrl": kalshi_api.web_exchange_indexes_url(env),
        # Which book these numbers are: the paper account or the real one.
        "accountMode": "paper" if paper else "live",
        # False until a balance read has succeeded for this book. Until then
        # cash_usd above is a placeholder 0 while the session baseline comes
        # from the stored run, so every delta below reads as a total loss —
        # the real-key smoke test showed "-$1.18 / -100%" for the first
        # seconds of every Live launch. The renderer dashes all of it.
        "balanceKnown": balance_known,
        "cashUsd": cash_usd,
        "portfolioUsd": port_usd,
        "totalUsd": total,
        "apiTier": STATE.api_tier or None,
        "balanceSyncing": balance_syncing,
        "startBankrollUsd": baseline,
        "bankrollSource": baseline_source,
        "roiPct": roi,
        "realizedPnlUsd": stats_env["realized_pnl"],
        "todayPnlUsd": today_balance_pnl,
        "alltimePnlUsd": alltime_balance_pnl,
        "todayBaselineUsd": today_balance_baseline,
        "alltimeBaselineUsd": alltime_balance_baseline,
        "sessionPnlUsd": session_pnl,
        "sessionRoiPct": session_roi,
        "sessionBaselineUsd": session_baseline,
        "sessionStartedAt": session_started_at,
        "sessionRunId": session_run_id,
        "todayWins": stats_env["today_wins"],
        "todayLosses": stats_env["today_losses"],
        "unrealizedPnlUsd": unrealized,
        "openCostUsd": open_cost,
        "feesUsd": stats_env["fees"],
        "wins": stats_env["wins"],
        "losses": stats_env["losses"],
        "winRate": wr,
        "pendingCount": stats_env["pending"],
        "openCount": stats_env["open_filled"],
        "resolvedCount": stats_env["resolved_count"],
        "totalOpened": stats_env["total_opened"],
        "byEnv": {
            "paper": {
                "wins": stats_paper["wins"],
                "losses": stats_paper["losses"],
                "realizedPnl": stats_paper["realized_pnl"],
            },
            # Kalshi's retired demo exchange: history only, counted nowhere.
            "demo": {
                "wins": stats_retired["wins"],
                "losses": stats_retired["losses"],
                "realizedPnl": stats_retired["realized_pnl"],
            },
            "production": {
                "wins": stats_prod["wins"],
                "losses": stats_prod["losses"],
                "realizedPnl": stats_prod["realized_pnl"],
            },
        },
    }




def _live_pnl_usd(r: dict) -> float | None:
    """Unrealized (mark-to-market) P&L for an OPEN filled position: held
    contracts valued at the live mark price minus cost. None for resolved rows
    (use realized pnl), unfilled rows, or rows without a mark yet."""
    if r.get("resolved"):
        return None
    mark = r.get("mark_price_cents")
    if mark is None:
        return None
    filled = int(r.get("filled_contracts") or 0)
    if filled <= 0:
        return None
    market_value = filled * float(mark) / 100.0
    return round(market_value - float(r.get("cost_usd") or 0.0), 2)


def _position_row_to_js(r: dict) -> dict:
    return {
        "id": int(r["id"]),
        "signalSource": r["signal_source"],
        "signalId": int(r["signal_id"]),
        "ticker": r["ticker"],
        "eventTicker": r.get("event_ticker") or "",
        "title": r.get("title") or "",
        "category": r.get("category") or "",
        "direction": r["direction"],
        "action": r.get("action") or "buy",
        "targetContracts": int(r.get("target_contracts") or 0),
        "limitPriceCents": int(r.get("limit_price_cents") or 0),
        "filledContracts": int(r.get("filled_contracts") or 0),
        "avgFillPriceCents": (
            float(r["avg_fill_price_cents"])
            if r.get("avg_fill_price_cents") is not None
            else None
        ),
        "costUsd": float(r.get("cost_usd") or 0),
        "feesUsd": float(r.get("fees_usd") or 0),
        "clientOrderId": r.get("client_order_id") or "",
        "kalshiOrderId": r.get("kalshi_order_id"),
        "status": r["status"],
        "confidence": float(r.get("confidence") or 0),
        # A hand-placed order had no signal, so it has no edge: the row
        # stores 0.0, which read as "zero edge" — a number nobody produced.
        "edgePts": (None if (r.get("signal_source") or "") == "manual"
                    or r.get("edge_pts") is None else float(r["edge_pts"])),
        "signalPriceCents": float(r.get("signal_price") or 0),
        "resolved": bool(r.get("resolved") or 0),
        "outcomeCorrect": (
            int(r["outcome_correct"])
            if r.get("outcome_correct") is not None
            else None
        ),
        "settlementUsd": (
            float(r["settlement_usd"])
            if r.get("settlement_usd") is not None
            else None
        ),
        "pnlUsd": float(r["pnl_usd"]) if r.get("pnl_usd") is not None else None,
        "markPriceCents": (
            float(r["mark_price_cents"])
            if r.get("mark_price_cents") is not None
            else None
        ),
        # Unrealized mark-to-market P&L for a still-open filled position (held
        # contracts at the live mark minus cost). None until filled + marked;
        # resolved rows use the realized `pnlUsd` instead.
        "livePnlUsd": _live_pnl_usd(r),
        "balanceBeforeUsd": (
            float(r["balance_before_usd"])
            if r.get("balance_before_usd") is not None
            else None
        ),
        "kalshiEnv": r.get("kalshi_env") or db.RETIRED_ENV,
        "createdAt": _iso_utc(r.get("created_at")) or "",
        "lastUpdated": _iso_utc(r.get("last_updated")) or "",
        "resolvedAt": _iso_utc(r.get("resolved_at")),
        "error": r.get("error"),
    }


def _signal_row_to_js(r: dict, source: str, traded: bool) -> dict:
    if source == "whale":
        price_frac = float(r.get("price") or 0)
        price_c = int(round(price_frac * 100))
        return {
            "id": int(r["id"]),
            "source": "whale",
            "ticker": r["ticker"],
            "eventTicker": r.get("event_ticker") or "",
            "title": r.get("title") or r.get("ticker", ""),
            "category": r.get("category") or "",
            "direction": (r.get("taker_side") or "yes").lower(),
            "priceCents": price_c,
            "confidence": float(r.get("confidence") or 0),
            "edgePts": float(r.get("confidence") or 0) - price_c,
            "dollarValue": float(r.get("dollar_value") or 0),
            "createdAt": _iso_utc(r.get("created_at")) or "",
            "resolved": bool(r.get("resolved") or 0),
            "outcomeCorrect": (
                int(r["outcome_correct"])
                if r.get("outcome_correct") is not None
                else None
            ),
            "pnlEstimate": (
                float(r["pnl_estimate"])
                if r.get("pnl_estimate") is not None
                else None
            ),
            "traded": traded,
        }
    direction = (r.get("direction") or "yes").lower()
    price_frac = float(r.get("price") or 0)
    yes_c = int(round(price_frac * 100))
    cost_c = yes_c if direction == "yes" else max(0, 100 - yes_c)
    implied = yes_c if direction == "yes" else 100 - yes_c
    return {
        "id": int(r["id"]),
        "source": "momentum",
        "ticker": r["ticker"],
        "eventTicker": r.get("event_ticker") or "",
        "title": r.get("title") or r.get("ticker", ""),
        "category": r.get("category") or "",
        "direction": direction,
        "priceCents": cost_c,
        "confidence": float(r.get("confidence") or 0),
        "edgePts": float(r.get("confidence") or 0) - implied,
        "signalType": r.get("signal_type") or "",
        "createdAt": _iso_utc(r.get("created_at")) or "",
        "resolved": bool(r.get("resolved") or 0),
        "outcomeCorrect": (
            int(r["outcome_correct"])
            if r.get("outcome_correct") is not None
            else None
        ),
        "pnlEstimate": (
            float(r["pnl_estimate"])
            if r.get("pnl_estimate") is not None
            else None
        ),
        "traded": traded,
    }




_loop_task: asyncio.Task | None = None
_c15_task: asyncio.Task | None = None
_fast_exit_task: asyncio.Task | None = None
_script_task: asyncio.Task | None = None
_recorder_task: asyncio.Task | None = None
_prints_task: asyncio.Task | None = None
_loop_stop: asyncio.Event | None = None

_bg_tasks: set[asyncio.Task] = set()


def _fire_and_forget(coro) -> None:
    """Run a notification coroutine (Discord webhook) as a background task —
    a slow or unreachable Discord must never stall the trading loop (inline
    awaits cost up to 8s per send, multiplied by event bursts). Errors are
    swallowed (webhooks are best-effort); a strong reference is kept so the
    task can't be garbage-collected mid-flight."""
    async def _quiet():
        try:
            await coro
        except Exception:
            pass
    try:
        t = asyncio.get_event_loop().create_task(_quiet())
    except RuntimeError:
        return
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)


_event_webhook_last: dict[int, str] = {}


def _should_fire_event_webhook(pos_id: int, kind: str, filled: int = 0) -> bool:
    if not pos_id:
        return True
    # A partial fill is keyed by how much has filled. Keyed by kind alone, an
    # order that filled 5, then 10, then 15 posted the first partial and
    # dropped the rest: the channel showed 5 of 20 until the order completed.
    key = f"{kind}:{int(filled or 0)}" if kind == "partial" else kind
    if _event_webhook_last.get(pos_id) == key:
        return False
    _event_webhook_last[pos_id] = key
    # Cap the dedup memory so a 24/7 session can't grow it without bound; evict
    # the oldest entries (dict preserves insertion order).
    if len(_event_webhook_last) > 2000:
        for old in list(_event_webhook_last)[:500]:
            _event_webhook_last.pop(old, None)
    return True


def _on_ws_fill(_msg: dict) -> None:
    """A WebSocket fill arrived — wake the order poll on the next loop tick
    instead of waiting out the 30s timer. REST poll remains the accounting
    truth; this only removes the detection latency."""
    STATE.ws_fill_pending = True
    STATE.ws_c15_pending = True


# The markets _subscribe_ws last asked the lifecycle channel for: what we hold,
# the live 15m windows, and what is open in the terminal.
_lifecycle_watch: set[str] = set()


def _on_ws_lifecycle(msg: dict) -> None:
    """A market we hold or watch was determined/settled — wake the resolution
    check immediately.

    Only OUR markets. Kalshi documents market_lifecycle_v2 as covering every
    market on the exchange, with the market filter we send not supported, and
    it settles one about every 17 seconds. Waking on any of them ran the full
    resolution pass (several public reads plus one per open position, meant
    for every 300 s) on nearly every main-loop pass, for nothing. A message
    with no ticker cannot be ours to act on; the 300 s timer still covers it."""
    m = msg or {}
    if m.get("event_type") not in ("determined", "settled"):
        return
    if str(m.get("market_ticker") or "") not in _lifecycle_watch:
        return
    STATE.ws_resolve_pending = True


def _on_ws_trade(trade: dict) -> None:
    """Per-trade WS hook (sync, must stay cheap): flag whale-sized prints so the
    scanner runs immediately instead of waiting out whale_scan_interval."""
    price_tape.on_trade(trade)
    try:
        count = float(trade.get("count_fp") or 0)
        side = trade.get("taker_side") or ""
        price = float(
            (trade.get("yes_price_dollars") if side == "yes"
             else trade.get("no_price_dollars")) or 0
        )
        if count * price >= float(STATE.cfg.get("min_whale_usd", 2500) or 2500):
            STATE.ws_whale_pending = True
    except (TypeError, ValueError):
        pass


def _ws_held_tickers() -> set[str]:
    """Tickers we currently hold/work (open bot positions + open 15m positions),
    for the env in play — the set the WS subscribes orderbook/ticker/lifecycle to."""
    env = kalshi_auth.get_env()
    out: set[str] = set()
    try:
        with db.get_db() as conn:
            for r in db.get_open_bot_positions(conn):
                if r.get("kalshi_env") == env and r.get("ticker"):
                    out.add(r["ticker"])
            for r in db.get_open_crypto15m(conn, env):
                if r.get("ticker"):
                    out.add(r["ticker"])
    except Exception:
        pass
    return out


async def _maybe_upgrade_api_level() -> None:
    """Auto-request Kalshi's Advanced API usage level (3x order throughput, free).

    Self-healing: reads the current tier; if it's still `basic`, POSTs the
    upgrade. Kalshi requires >=1 API-placed order in the last 100 (else 403), so
    a brand-new account can't upgrade until the bot has traded once — this keeps
    trying (rate-limited to ~5 min) and lands right after the first order. Never
    raises into the loop. Fully skippable via `auto_upgrade_api_level`."""
    if not STATE.cfg.get("auto_upgrade_api_level", True) or not STATE.auth_ok:
        return
    try:
        lim = await kalshi_api.get_account_limits()
    except Exception:
        return
    tier = str((lim or {}).get("usage_tier") or "").lower()
    if tier:
        STATE.api_tier = tier
    if tier and tier != "basic":
        return  # already Advanced or higher — nothing to do
    now = asyncio.get_event_loop().time()
    # 0.0 means "never attempted", and it is compared against a MONOTONIC
    # clock -- loop.time() counts from boot, not from the epoch. Testing the
    # sentinel directly throttled the very FIRST attempt on any machine with
    # under 5 minutes of uptime (a fresh CI runner, a user right after a
    # reboot), so the upgrade silently never fired at all.
    if STATE.last_api_upgrade_at and now - STATE.last_api_upgrade_at < 300:
        return  # don't spend write tokens spamming
    STATE.last_api_upgrade_at = now
    try:
        await kalshi_api.upgrade_api_usage_level()
        logger.info("[api] upgraded to Advanced API usage level (3x order throughput)")
        try:
            lim2 = await kalshi_api.get_account_limits()
            STATE.api_tier = str((lim2 or {}).get("usage_tier") or STATE.api_tier).lower()
        except Exception:
            pass
    except kalshi_api.KalshiAPIError as e:
        if e.status == 403:
            logger.info("[api] API-level upgrade deferred — needs 1 API-placed order first; will auto-retry")
        else:
            logger.debug(f"[api] API-level upgrade failed ({e.status})")
    except Exception as e:
        logger.debug(f"[api] API-level upgrade error: {e}")


async def _reverify_auth_if_needed() -> bool:
    """Self-heal a latched-off auth state.

    The one-shot startup verify in _main() sets STATE.auth_ok=False on a single
    transient failure (network stack not ready when Electron spawns Python at cold
    boot/resume, a Kalshi 5xx/429 burst that outlasts the in-call retry window).
    Every live path — trade scan, order poll, reconcile, resolution — is gated on
    STATE.auth_ok, and nothing else in the loop ever flips it back True, so one
    boot blip silently disables trading for the whole session until the user
    manually re-tests credentials. This re-primes and re-verifies against Kalshi;
    on success it re-enables trading. Returns True iff it flipped auth_ok True.
    """
    if STATE.auth_ok:
        return False
    if kalshi_auth.is_paper():
        # The paper account is always ready: it needs no key and signs nothing.
        STATE.auth_ok = True
        await emit_event("backend:authChanged", {"authOk": True})
        return True
    if not kalshi_auth.credentials_present():
        return False
    # Serialize credential priming with env changes, but do the slow parts —
    # the blocking 5s clock-sync HEAD and the balance probe's retry ladder —
    # OUTSIDE the lock (and off the event loop for the HEAD): while auth is
    # down this retries every 60s, and holding ENV_LOCK across it blocked
    # every order placement's env read behind a dead network.
    async with kalshi_auth.ENV_LOCK:
        env0 = kalshi_auth.get_env()
        kalshi_auth.prime_credentials(sync_time=False)
    await asyncio.to_thread(kalshi_auth.sync_server_time, True)
    bal = await kalshi_api.get_balance(pin_env=env0)
    int(bal.get("balance", 0))  # shape check; raises if the poll was malformed
    STATE.auth_ok = True
    await emit_event("backend:authChanged", {"authOk": True})
    return True


async def _scanner_and_trader_loop() -> None:
    last_whale = 0.0
    last_momentum = 0.0
    last_auth_retry = 0.0
    last_api_level_check = 0.0
    last_trade = 0.0
    last_poll = 0.0
    last_resolve = 0.0
    last_market_sync = 0.0
    last_event_sync = 0.0
    last_account_emit = 0.0
    last_snapshot_persist = 0.0
    last_reconcile = 0.0
    last_terminal_rules = 0.0
    last_remote_sync = 0.0
    last_forecast_resolve = 0.0
    last_autopilot_check = 0.0
    _consec_reconcile_fails = 0
    last_perps_farm = 0.0
    last_paper_sweep = 0.0
    last_cleanup = 0.0
    last_stats_push = asyncio.get_event_loop().time()

    try:
        cnt = await scanner.sync_markets(max_pages=10)
        logger.info(f"Initial market sync: {cnt} markets")
    except Exception as e:
        logger.warning(f"initial market sync failed: {e}")


    while not (_loop_stop and _loop_stop.is_set()):
        now = asyncio.get_event_loop().time()
        cfg = STATE.cfg

        # Keep the WS pointed at the live env (no-op unless it changed).
        kalshi_ws.set_env(kalshi_auth.get_env())
        perps_ws.set_env(kalshi_auth.get_env())

        if STATE.paused:
            await asyncio.sleep(1)
            continue

        # Auth self-heal: recover from a boot-time verify blip that latched
        # auth_ok False (see _reverify_auth_if_needed). Without this, a single
        # transient failure at startup silently disables trading/poll/reconcile/
        # resolution for the entire session. Retry ~every 60s while latched off.
        try:
            if not STATE.auth_ok and now - last_auth_retry >= 60:
                last_auth_retry = now
                if await _reverify_auth_if_needed():
                    logger.info("auth re-verified — trading re-enabled")
        except Exception as e:
            logger.debug(f"auth re-verify failed (will retry): {e}")

        # Auto-upgrade to the Advanced API usage level once eligible (checks the
        # tier ~every 2 min; the helper only POSTs when still 'basic', rate-limited
        # internally). Stops touching the endpoint once Advanced+.
        try:
            if STATE.auth_ok and not kalshi_auth.is_paper() \
                    and STATE.api_tier not in ("advanced", "expert", "premier", "paragon", "prime", "prestige") \
                    and now - last_api_level_check >= 120:
                last_api_level_check = now
                # Hard cap so a slow/flapping Kalshi API can't stall the loop.
                await asyncio.wait_for(_maybe_upgrade_api_level(), 12)
        except Exception as e:
            logger.debug(f"api-level check failed: {e}")

        try:
            if now - last_market_sync >= float(cfg.get("market_refresh_interval", 300)):
                await scanner.sync_markets(max_pages=10)
                last_market_sync = now
            if now - last_event_sync >= 600:
                await scanner.sync_events()
                last_event_sync = now
        except Exception as e:
            logger.warning(f"sync error: {e}")

        try:
            # Timer OR event-driven: a whale-sized WS trade wakes the scan now
            # (2s floor paces bursts) — the timers alone averaged ~70s from
            # tape-print to order, throwing away the whole point of following.
            # Collection toggle: scanning stops only when BOTH collection and
            # trading are off — live trading cannot run blind.
            collect_main = bool(cfg.get("main_record_signals", True)) or bool(
                cfg.get("enable_trading")
            )
            whale_due = collect_main and (
                now - last_whale >= float(cfg.get("whale_scan_interval", 120))
                or (STATE.ws_whale_pending and now - last_whale >= 2)
                or (scanner.full_tape_on(cfg)
                    and now - last_whale >= scanner.FULL_TAPE_EVERY_SEC)
            )
            if whale_due:
                STATE.ws_whale_pending = False
                cnt, rows = await scanner.scan_whales(cfg)
                last_whale = now
                STATE.last_whale_scan_at = datetime.now(timezone.utc).isoformat()
                if cnt:
                    logger.info(f"whale scan: {cnt} new")
                    # Chain straight into the trade scan this same iteration —
                    # a fresh whale signal shouldn't sit in the DB for up to
                    # trade_scan_interval before the gate even looks at it.
                    last_trade = 0.0
                with db.get_db() as conn:
                    seen = db.already_traded_signal_ids(
                        conn, "whale", kalshi_auth.get_env()
                    )
                for row in rows:
                    js = _signal_row_to_js(row, "whale", int(row["id"]) in seen)
                    await emit_event("signal:new", js)
                    if cfg.get("enable_discord"):
                        _fire_and_forget(webhook.send_whale(
                            cfg.get("whale_webhook_url", ""), row
                        ))
        except Exception as e:
            logger.warning(f"whale scan error: {e}")

        try:
            if collect_main and now - last_momentum >= float(cfg.get("momentum_scan_interval", 90)):
                cnt, rows = await scanner.scan_momentum(cfg)
                last_momentum = now
                STATE.last_momentum_scan_at = datetime.now(timezone.utc).isoformat()
                if cnt:
                    logger.info(f"momentum scan: {cnt} new")
                    last_trade = 0.0     # as for whales: trade on the price just read
                with db.get_db() as conn:
                    seen = db.already_traded_signal_ids(
                        conn, "momentum", kalshi_auth.get_env()
                    )
                for row in rows:
                    js = _signal_row_to_js(row, "momentum", int(row["id"]) in seen)
                    await emit_event("signal:new", js)
                    if cfg.get("enable_discord"):
                        _fire_and_forget(webhook.send_momentum(
                            cfg.get("momentum_webhook_url", ""), row
                        ))
        except Exception as e:
            logger.warning(f"momentum scan error: {e}")

        try:
            if (
                STATE.auth_ok
                and now - last_trade >= float(cfg.get("trade_scan_interval", 20))
            ):
                STATE.trade_scan_running = True
                try:
                    placed = await trader.scan_for_trades(cfg)
                finally:
                    STATE.trade_scan_running = False
                last_trade = now
                STATE.last_trade_scan_at = datetime.now(timezone.utc).isoformat()
                for row in placed:
                    js = _position_row_to_js(row)
                    await emit_event("position:new", js)
                    # The scan returns refused and unconfirmed rows too. They
                    # were all posted as "Order Placed"; a refused order is
                    # never polled again, so no correction ever followed.
                    kind = webhook.placed_kind(row)
                    if (
                        cfg.get("enable_discord")
                        and _should_fire_event_webhook(int(row.get("id") or 0), kind)
                    ):
                        _fire_and_forget(webhook.send_event(
                            cfg.get("event_webhook_url", ""),
                            kind, row, kalshi_auth.get_env(),
                        ))
        except Exception as e:
            logger.error(f"trade scan error: {e}", exc_info=True)

        try:
            if (
                STATE.auth_ok
                and (now - last_poll >= float(cfg.get("position_poll_interval", 30))
                     or STATE.ws_fill_pending)
            ):
                STATE.ws_fill_pending = False
                updated = await trader.poll_open_orders(cfg)
                last_poll = now
                for row in updated:
                    js = _position_row_to_js(row)
                    await emit_event("position:update", js)
                    if cfg.get("enable_discord"):
                        kind = row["status"]
                        if (
                            kind in ("filled", "partial", "canceled", "gone", "error")
                            and _should_fire_event_webhook(
                                int(row.get("id") or 0), kind,
                                int(row.get("filled_contracts") or 0),
                            )
                        ):
                            _fire_and_forget(webhook.send_event(
                                cfg.get("event_webhook_url", ""),
                                kind, row, kalshi_auth.get_env(),
                            ))
        except Exception as e:
            logger.error(f"poll error: {e}", exc_info=True)

        try:
            if STATE.auth_ok and now - last_reconcile >= 30:
                summary, changed = await trader.reconcile_positions_with_kalshi()
                last_reconcile = now
                _consec_reconcile_fails = 0
                if any(summary.values()):
                    logger.info(f"reconcile: {summary}")
                    await emit_event("backend:reconciled", summary)
                for row in changed:
                    await emit_event(
                        "position:update", _position_row_to_js(row),
                    )
        except Exception as e:
            # DEBUG for a blip, but a reconcile that fails FOREVER silently
            # stops orphan-closing/rescue/import — the open-count inflates and
            # max_open_positions quietly blocks all new entries with no trace
            # at the default log level. Escalate after 10 straight failures
            # (~5 min) and tell the renderer so the UI can badge it.
            _consec_reconcile_fails += 1
            if _consec_reconcile_fails == 10:
                logger.warning(
                    f"periodic reconcile has failed {_consec_reconcile_fails}x "
                    f"in a row ({e}) — positions may be stale; open-count "
                    f"gating may block new entries"
                )
                await emit_event("backend:degraded", {
                    "component": "reconcile", "error": str(e)[:200],
                    "action": "retrying",
                })
            else:
                logger.debug(f"periodic reconcile failed: {e}")

        try:
            if (
                STATE.auth_ok
                and (now - last_resolve >= float(cfg.get("resolution_check_interval", 300))
                     or STATE.ws_resolve_pending)
            ):
                STATE.ws_resolve_pending = False
                resolved_pos = await trader.mark_resolved_positions(cfg)
                await scanner.resolve_alerts_from_markets()
                await scanner.resolve_whales_from_markets()
                last_resolve = now
                for row in resolved_pos:
                    js = _position_row_to_js(row)
                    await emit_event("position:update", js)
                    if cfg.get("enable_discord"):
                        kind = "won" if row.get("outcome_correct") == 1 else (
                            "lost" if row.get("outcome_correct") == 0 else "na"
                        )
                        if _should_fire_event_webhook(
                            int(row.get("id") or 0), kind
                        ):
                            _fire_and_forget(webhook.send_event(
                                cfg.get("event_webhook_url", ""),
                                kind, row, kalshi_auth.get_env(),
                            ))
        except Exception as e:
            logger.error(f"resolution error: {e}", exc_info=True)

        # (the 15m executor tick runs in its own task — see _crypto15m_loop —
        # so a slow market sync / scan / 5xx storm here can never stall a
        # stop-loss that needs its 4s cadence)

        # Perps volume farmer — the ONE remaining perps engine (the recorder +
        # strategy research program was removed 2026-07-16 after every mechanism
        # was killed and all re-check triggers came back cold; the farmer stays
        # as the public one-time-reward feature). It owns the margin-WS quote
        # feed now: ensure_ws also STOPS the WS when the toggle goes off, so it
        # runs every pass. farm_tick's own gates + halts never raise.
        try:
            perps_farmer.ensure_ws(cfg, kalshi_auth.get_env())
            if (
                cfg.get("perps_farm_enabled", False)
                and STATE.auth_ok
                # Perps have no paper book: in Paper the farmer stands down
                # (and every signed perps call is refused regardless).
                and not kalshi_auth.is_paper()
                and now - last_perps_farm >= 2.5
            ):
                await perps_farmer.farm_tick(cfg)
                last_perps_farm = now
            elif not cfg.get("perps_farm_enabled", False):
                await perps_farmer.ensure_stopped()
        except Exception as e:
            logger.debug(f"perps farm error: {e}")

        try:
            if now - last_cleanup >= float(cfg.get("db_cleanup_interval", 3600)):
                summary = await asyncio.get_event_loop().run_in_executor(
                    None, db.run_maintenance
                )
                if summary.get("deleted") or summary.get("vacuumed"):
                    logger.info(
                        f"db maintenance: pruned {summary['deleted']} rows, "
                        f"vacuumed={summary['vacuumed']} "
                        f"(reclaimable {summary['reclaimable_mb']}MB)"
                    )
                last_cleanup = now
        except Exception as e:
            logger.warning(f"db maintenance failed: {e}")

        # Our own top-of-book tape for whatever market a screen has open. Cheap,
        # synchronous, and a no-op when nothing is subscribed.
        try:
            if now - last_remote_sync >= 10:
                last_remote_sync = now
                await _sync_remote_bots()
        except Exception as e:
            logger.debug(f"remote bot sync error: {e}")

        # The paper account's resting orders: fill what the real books now
        # cross, cancel what sits on a closed market. Paper mode only — while
        # Live, paper orders freeze like any other scope's rows.
        try:
            if kalshi_auth.is_paper() and now - last_paper_sweep >= 10:
                last_paper_sweep = now
                res = await paper_exchange.sweep()
                if res.get("filled"):
                    STATE.ws_fill_pending = True   # let the poll book them now
        except Exception as e:
            logger.debug(f"paper sweep error: {e}")

        # Score AI forecasts and settle the paper book. Settlement is
        # slow news — every few minutes is plenty, and both passes are a
        # handful of batched public reads.
        try:
            if now - last_forecast_resolve >= FORECAST_RESOLVE_SEC:
                last_forecast_resolve = now
                await forecast_ledger.resolve_pending()
                await paper_book.settle_pending()
        except Exception as e:
            logger.debug(f"forecast/paper settlement error: {e}")

        # Autopilot. Started as a task, never awaited here: a run is minutes of
        # model round trips and must not hold up stops, rules or the 15m loop.
        try:
            if now - last_autopilot_check >= 30:
                last_autopilot_check = now
                acfg = merge_with_defaults(dict(cfg or {}))
                if autopilot.due(acfg) and autopilot.blocked_reason(acfg) is None:
                    t = asyncio.create_task(autopilot.run_once(acfg, "schedule"))
                    _bg_tasks.add(t)
                    t.add_done_callback(_bg_tasks.discard)
        except Exception as e:
            logger.debug(f"autopilot schedule error: {e}")

        try:
            terminal.sample_microstructure()
        except Exception as e:
            logger.debug(f"terminal microstructure sample error: {e}")

        # Standing instructions the USER wrote down: stop losses, take profits,
        # alerts. Nothing here decides to trade — it notices when a sentence the
        # user typed became true. Gated identically to a hand-placed order.
        try:
            if now - last_terminal_rules >= terminal.RULE_CHECK_SEC:
                last_terminal_rules = now
                fired = await terminal.evaluate_rules(
                    cfg, authed=STATE.auth_ok, on_event=_rule_event,
                )
                del fired
        except Exception as e:
            logger.warning(f"terminal rule evaluation failed: {e}")

        try:
            if now - last_account_emit >= 15:
                snap = await _build_account_snapshot()
                # Only PERSIST a snapshot/heartbeat when the balance is actually
                # known. Startup auth-verify is lenient, so auth_ok can be True
                # while the balance fetch has never succeeded (cached_balance is
                # None) -> snap totals are $0, which would poison today's baseline
                # and silently defeat the daily stop-loss. Still emit for display.
                # Persist at 60s (display stays 15s): 15s inserts × 45-day
                # retention was a ~260k-row table feeding the P&L chart.
                balance_known = trader.cached_balance(kalshi_auth.get_env()) is not None
                if STATE.auth_ok and balance_known and now - last_snapshot_persist >= 60:
                    last_snapshot_persist = now
                    with db.get_db() as conn:
                        db.insert_pnl_snapshot(
                            conn,
                            cash_usd=snap["cashUsd"],
                            portfolio_usd=snap["portfolioUsd"],
                            realized_pnl_usd=snap["realizedPnlUsd"],
                            wins=snap["wins"], losses=snap["losses"],
                            open_positions=snap["openCount"] + snap["pendingCount"],
                            env=kalshi_auth.get_env(),
                        )
                        if STATE.active_run_id:
                            db.heartbeat_bot_run(
                                conn, STATE.active_run_id,
                                cash_usd=snap["cashUsd"],
                                portfolio_usd=snap["portfolioUsd"],
                                lifetime_trades=snap["totalOpened"],
                                lifetime_wins=snap["wins"],
                                lifetime_losses=snap["losses"],
                            )
                await emit_event("account:update", snap)
                last_account_emit = now
        except Exception as e:
            logger.debug(f"account snapshot error: {e}")

        try:
            push_iv = float(cfg.get("stats_push_interval", 3600) or 3600)
            if (
                cfg.get("enable_discord")
                and cfg.get("stats_webhook_url")
                and now - last_stats_push >= push_iv
            ):
                snap_for_stats = await _build_account_snapshot()
                try:
                    if not snap_for_stats.get("balanceKnown"):
                        # A $0 placeholder posted to the user's channel is the
                        # same fabricated loss; try again next interval.
                        raise RuntimeError("balance not read yet")
                    await webhook.send_stats(
                        cfg.get("stats_webhook_url", ""),
                        snap_for_stats,
                        kalshi_auth.get_env(),
                        push_iv,
                    )
                    logger.info(
                        f"stats webhook fired (next in "
                        f"{int(push_iv // 60)}m)"
                    )
                except Exception as e:
                    logger.debug(f"stats webhook send failed: {e}")
                last_stats_push = now
        except Exception as e:
            logger.debug(f"stats webhook scheduler error: {e}")


        await asyncio.sleep(1)


async def _crypto15m_loop() -> None:
    """Dedicated 15m-executor loop, ISOLATED from the main scanner/trader loop.

    The main loop is one long serial iteration (market sync, scans, order poll,
    reconcile, resolution) — a Kalshi 5xx storm or a slow 10-page market sync
    stalled the 15m tick 5-80s, exactly the windows where a stop-loss needed
    its 4s cadence to protect capital in a fast drop. run_tick manages its own
    concurrency through DB state, and only this task calls it, so ticks never
    overlap. A WS fill wakes the next tick within ~0.5s (STATE.ws_c15_pending)
    so a just-filled entry arms its stop-loss/TP without waiting out the poll."""
    last_tick = 0.0
    while not (_loop_stop and _loop_stop.is_set()):
        try:
            cfg = STATE.cfg
            now = asyncio.get_event_loop().time()
            # Here, not in the main loop: a slow market sync there would leave
            # a gap in the tape. Cheap; the write itself is off this thread.
            price_tape.pulse(bool(cfg.get("crypto15m_record_signals", True)))
            # Reconcile the spot feeds against the config toggle so flipping it
            # in Settings takes effect without a backend restart. One toggle
            # governs both: the cfbenchmarks_value channel on the Kalshi socket
            # (the exact settlement index) and the Coinbase proxy fallback.
            want_spot_ws = bool(cfg.get("crypto15m_spot_ws", True))
            kalshi_ws.set_cf_enabled(want_spot_ws)
            if want_spot_ws and not spot_ws.is_running():
                spot_ws.start()
            elif not want_spot_ws and spot_ws.is_running():
                await spot_ws.stop()
            # The enabled flag gates ENTRIES inside run_tick, not the loop:
            # open live positions must keep being managed (stops/settlement)
            # even after the user turns the 15m feature off.
            due = (
                not STATE.paused
                and (
                    now - last_tick >= float(cfg.get("crypto15m_poll_sec", 4))
                    or (STATE.ws_c15_pending and now - last_tick >= 1)
                )
            )
            if due:
                STATE.ws_c15_pending = False
                # Off, a pass skips the market reads and would look too quick.
                if cfg.get("crypto15m_enabled"):
                    poll_clock.note_tick()
                changed = await crypto15m_trader.run_tick(
                    cfg, authed=STATE.auth_ok, session_start=STATE.started_at
                )
                last_tick = asyncio.get_event_loop().time()
                if changed:
                    # A fill/exit/settlement just moved money — refresh the
                    # cash cache NOW instead of waiting out the balance poll,
                    # shrinking the "balance dipped by one position" window
                    # from ~60s to seconds. Fire-and-forget: an inline await
                    # would ride the 25s×3 retry ladder (~80s worst case)
                    # during a Kalshi API storm and stall THIS loop — exactly
                    # the stop-loss cadence it exists to protect.
                    _fire_and_forget(trader.refresh_balance(cfg, force=True))
        except Exception as e:
            logger.error(f"crypto15m tick error: {e}", exc_info=True)
        await asyncio.sleep(0.5)


async def _fast_exit(pos: dict, cfg: dict) -> None:
    if await crypto15m_trader.fast_exit(pos, cfg):
        await trader.refresh_balance(cfg, force=True)


async def _fast_exit_loop() -> None:
    """15m stops and take-profits, as soon as a new price calls for one. Its own
    task because a pass of the 15m loop fetches markets first and can take
    seconds. Each sell runs apart, so a slow one never holds up the others."""
    while not (_loop_stop and _loop_stop.is_set()):
        try:
            if not STATE.paused:
                cfg = STATE.cfg
                for pos in crypto15m_trader.fast_exits_due(cfg):
                    _fire_and_forget(_fast_exit(pos, cfg))
        except Exception as e:
            logger.error(f"fast exit check error: {e}", exc_info=True)
        await asyncio.sleep(0.25)


async def _script_loop() -> None:
    """User-script executor (Scripts tab), in ITS OWN task for the same
    reason the 15m loop is isolated from the main loop: script hooks can
    legally run near their per-call wall budgets, and when they ticked
    serially inside _crypto15m_loop a heavy script delayed the 15m stop-loss
    cadence that exists to protect capital in fast drops. Positions scripts
    open are still managed to settlement by the crypto15m pass, so a slow or
    disabled script never strands an open bet. Script errors auto-disable
    the script — they can never take this loop down."""
    last_script = 0.0
    while not (_loop_stop and _loop_stop.is_set()):
        try:
            if (
                not STATE.paused
                and STATE.cfg.get("scripts_live_enabled")
                and asyncio.get_event_loop().time() - last_script
                >= float(STATE.cfg.get("script_poll_sec", 5))
            ):
                await script_engine.run_tick(STATE.cfg, authed=STATE.auth_ok)
                last_script = asyncio.get_event_loop().time()
        except Exception as e:
            logger.error(f"script engine tick error: {e}", exc_info=True)
        await asyncio.sleep(0.5)


def _subscribe_ws() -> None:
    """Keep the WS on the markets we hold/work PLUS the live 15m windows — so
    the stop-loss chase reads a live local book, resolution fires instantly,
    and entry/pairs decisions price off real-time quotes instead of the REST
    snapshot cache."""
    if not kalshi_ws.is_connected():
        return
    # The terminal's set is whatever market page / watchlist the user currently
    # has open, and it expires on its own a couple of minutes after they
    # navigate away — recording every entity forever is a memory leak with a
    # UI attached.
    watch = (
        _ws_held_tickers()
        | crypto15m.active_tickers()
        | terminal.subscribed_tickers()
    )
    kalshi_ws.set_orderbook_markets(watch)
    kalshi_ws.set_ticker_markets(watch)
    kalshi_ws.set_lifecycle_markets(watch)
    # Kept here too: _on_ws_lifecycle drops messages for any other market.
    _lifecycle_watch.clear()
    _lifecycle_watch.update(t for t in watch if t)


async def _save_measurements() -> None:
    await asyncio.to_thread(scanner.save_coverage)
    await asyncio.to_thread(poll_clock.save)


async def _recorder_loop() -> None:
    """Everything that collects data, apart from anything that trades.

    The main loop is one long serial pass, so recording there left gaps of 40s
    and more, and stopped altogether while trading was paused. Pausing stops
    trading only. Each job runs on its own, one at a time, so a slow answer
    from Kalshi costs that job and not the others."""
    jobs: dict[str, asyncio.Task] = {}
    started: dict[str, float] = {}

    async def _bounded(name: str, coro) -> None:
        try:
            await asyncio.wait_for(coro, 60)
        except Exception as e:
            logger.debug(f"recorder: {name} failed: {type(e).__name__}: {e}")

    def every(sec: float, name: str, make) -> None:
        now = asyncio.get_event_loop().time()
        if now - started.get(name, -1e9) >= sec and (name not in jobs or jobs[name].done()):
            started[name] = now
            jobs[name] = asyncio.create_task(_bounded(name, make()))

    last_subs = -1e9
    try:
        while not (_loop_stop and _loop_stop.is_set()):
            try:
                cfg = STATE.cfg
                if cfg.get("crypto15m_record_signals", True):
                    every(25, "ticks", lambda: crypto15m_record.record_tick(cfg))
                    every(25, "outcomes", crypto15m_record.resolve)
                    if crypto15m.next_windows_due():
                        every(10, "next windows", crypto15m.learn_next_windows)
                every(60, "measurements", _save_measurements)
                now = asyncio.get_event_loop().time()
                if now - last_subs >= 5:
                    last_subs = now
                    _subscribe_ws()
            except Exception as e:
                logger.debug(f"recorder error: {e}")
            await asyncio.sleep(1)
    finally:
        for t in jobs.values():
            t.cancel()


def _prints_may_run() -> bool:
    """May the background download of public trades use Kalshi's request budget
    now? It shares that budget with orders, so not while one is out."""
    if not STATE.cfg.get("crypto15m_record_signals", True) or STATE.trade_scan_running:
        return False
    try:
        with db.get_db() as conn:
            return not db.order_resting(conn, kalshi_auth.get_env())
    except Exception:
        return False


def _watchdog_restart(name: str, factory):
    """Done-callback for the core loop tasks: if one DIES (a loop-killing
    exception like MemoryError escaping the per-section try/excepts), the
    process previously kept serving RPCs — balances refreshed, the UI stayed
    green — while all scanning/trading/exits were silently dead. Log loud,
    tell the renderer, and restart the loop after a short breather."""
    def _cb(task: asyncio.Task) -> None:
        if task.cancelled() or (_loop_stop and _loop_stop.is_set()):
            return
        exc = task.exception()
        logger.critical(
            f"{name} DIED unexpectedly ({type(exc).__name__ if exc else 'no exception'}: "
            f"{exc}) — restarting in 5s", exc_info=exc,
        )

        async def _restart():
            await asyncio.sleep(5)
            if _loop_stop and _loop_stop.is_set():
                return
            await emit_event("backend:degraded", {
                "component": name, "error": str(exc)[:200] if exc else "",
                "action": "restarted",
            })
            factory()
        _fire_and_forget(_restart())
    return _cb


def _spawn_main_loop() -> None:
    global _loop_task
    try:
        import logscrub
        logscrub.refresh_known_secrets()
    except Exception:
        pass
    _loop_task = asyncio.create_task(_scanner_and_trader_loop())
    _loop_task.add_done_callback(_watchdog_restart("trader loop", _spawn_main_loop))


def _spawn_c15_loop() -> None:
    global _c15_task
    _c15_task = asyncio.create_task(_crypto15m_loop())
    _c15_task.add_done_callback(_watchdog_restart("crypto15m loop", _spawn_c15_loop))


def _spawn_fast_exit_loop() -> None:
    global _fast_exit_task
    _fast_exit_task = asyncio.create_task(_fast_exit_loop())
    _fast_exit_task.add_done_callback(_watchdog_restart("fast exit loop", _spawn_fast_exit_loop))


def _spawn_script_loop() -> None:
    global _script_task
    _script_task = asyncio.create_task(_script_loop())
    _script_task.add_done_callback(_watchdog_restart("script loop", _spawn_script_loop))


def _spawn_recorder_loop() -> None:
    global _recorder_task
    _recorder_task = asyncio.create_task(_recorder_loop())
    _recorder_task.add_done_callback(_watchdog_restart("recorder loop", _spawn_recorder_loop))


async def _start_loop() -> None:
    global _loop_task, _c15_task, _loop_stop, _prints_task
    if _loop_task and not _loop_task.done():
        return
    _loop_stop = asyncio.Event()
    _spawn_main_loop()
    _spawn_c15_loop()
    _spawn_fast_exit_loop()
    _spawn_script_loop()
    _spawn_recorder_loop()
    _prints_task = asyncio.create_task(public_prints.run_worker(
        _prints_may_run, lambda: merge_with_defaults(dict(STATE.cfg or {}))))


async def _stop_loop() -> None:
    global _loop_task, _c15_task, _loop_stop
    if _loop_stop:
        _loop_stop.set()
    # Cancelled, not waited for: nothing here can be left half done, and the
    # app gives a closing backend very little time.
    for task in (_recorder_task, _prints_task, market_history._task):
        if task:
            task.cancel()
    for task in (_loop_task, _c15_task, _fast_exit_task, _script_task):
        if task:
            try:
                await asyncio.wait_for(task, timeout=5)
            except Exception:
                pass




async def _h_ping(_p: dict) -> dict:
    return {"pong": True, "ts": datetime.now(timezone.utc).isoformat()}


async def _h_setConfig(p: dict) -> dict:
    cfg = merge_with_defaults(p.get("config") or {})
    STATE.cfg = cfg
    logger.info(
        f"setConfig applied: enable_trading={cfg.get('enable_trading')} "
        f"trade_whales={cfg.get('trade_whales')} "
        f"trade_momentum={cfg.get('trade_momentum')} "
        f"max_open={cfg.get('max_open_positions')} "
        f"max_daily="
        f"{'∞' if cfg.get('unlimited_daily_new_positions') else cfg.get('max_daily_new_positions')} "
        f"stop_loss={cfg.get('stop_loss_on_day')} "
        f"account={cfg.get('account_mode')}"
    )
    paper_exchange.set_bankroll(cfg.get("paper_bankroll_usd"))
    # The account mode decides the scope: Paper trades the paper book, Live
    # the real account. kalshi_auth's env IS that scope (see kalshi_auth.PAPER).
    new_env = scope_env(cfg)
    # Live -> Paper: pull the perps farmer's resting quotes FIRST, while the
    # account can still sign. After the flip every signed perps call is
    # refused and the loop skips the farmer, so its quotes stayed on Kalshi's
    # book as real orders nobody managed. Outside ENV_LOCK (the cancel takes
    # it), bounded, never raises — the switch goes ahead either way.
    if new_env == kalshi_auth.PAPER and kalshi_auth.get_env() != kalshi_auth.PAPER:
        try:
            await perps_farmer.stand_down_before_paper(timeout=5.0)
        except Exception as e:
            logger.warning(f"perps farm stand-down before Paper failed: {e}")
    # Hold ENV_LOCK across the env flip so a concurrent credential test can't
    # desync the global signing env (which would route a live order to the
    # wrong account). Only the FAST parts run inside the lock: the clock-sync
    # HEAD is a blocking 5s-timeout call that froze the whole event loop (all
    # RPCs, WS handling, the 15m stop-loss cadence) when run inline here, so —
    # mirroring _reverify_auth_if_needed — it runs via asyncio.to_thread after
    # release, and the verifying balance fetch is pinned to new_env so a
    # concurrent env flip aborts it instead of misrouting it. refresh_balance
    # below takes the same (non-reentrant) lock, so it must also run AFTER
    # this block, not inside it.
    verify_auth = False
    async with kalshi_auth.ENV_LOCK:
        prev_env = kalshi_auth.get_env()
        kalshi_auth.set_env(new_env)
        kalshi_auth.set_paper_data_feed(STATE.cfg.get("paper_live_data") is True)
        env_changed = new_env != prev_env
        if env_changed:
            kalshi_auth.reset_credential_cache()
            # Live is not verified until the balance read below says so.
            # Paper's auth_ok=True used to stand through that read (a clock
            # sync and a retried balance call), and every engine gated on
            # auth_ok could sign live orders with a key nobody had checked
            # yet — or one about to fail. Paper needs no key at all.
            STATE.auth_ok = new_env == kalshi_auth.PAPER
            if new_env != kalshi_auth.PAPER and kalshi_auth.credentials_present():
                try:
                    kalshi_auth.prime_credentials(sync_time=False)
                    verify_auth = True
                except Exception as e:
                    logger.warning(f"env-switch auth failed: {e}")

    if env_changed and verify_auth:
        try:
            await asyncio.to_thread(kalshi_auth.sync_server_time, True)
            bal = await kalshi_api.get_balance(pin_env=new_env)
            int(bal.get("balance", 0))
            ok = True
        except Exception as e:
            logger.warning(f"env-switch auth failed: {e}")
            ok = False
        # Only for the scope it verified: a switch back to Paper during the
        # read has already set its own answer.
        if kalshi_auth.get_env() == new_env:
            STATE.auth_ok = ok

    if env_changed:
        await emit_event("backend:authChanged", {"authOk": STATE.auth_ok})

        try:
            if STATE.active_run_id:
                with db.get_db() as conn:
                    db.end_bot_run(conn, STATE.active_run_id)
                STATE.active_run_id = 0
            if STATE.auth_ok:
                cents, _ = await trader.refresh_balance(STATE.cfg, force=True)
                await _start_run_if_balance_known(new_env, cents)
        except Exception as e:
            logger.warning(f"could not roll bot_run on env switch: {e}")

    # Apply remote-control config immediately. Without this a change only
    # reached the 10s tick — which, before the identity check above, then
    # no-op'd on liveness and never applied it at all. Correcting a paired
    # Discord user id left the OLD one holding trade authority indefinitely.
    try:
        await _sync_remote_bots()
    except Exception as e:
        logger.warning(f"could not sync remote bots after config change: {e}")
    # Same for the MCP listener: switching it off in the UI must close the
    # port now, not whenever something next happens to sync it. A deleted
    # agent's token file is removed here — only from a config that lists the
    # user's agents (see _names_agents).
    try:
        _prune_deleted_agent_tokens(p.get("config"),
                                    prune=p.get("pruneAgentTokens") is True)
    except Exception as e:
        logger.warning(f"could not remove deleted agents' tokens: {type(e).__name__}")
    try:
        await _sync_mcp()
    except Exception as e:
        logger.warning(f"could not sync MCP server after config change: {e}")
    return {"ok": True}


async def _h_setCredentials(p: dict) -> dict:
    p = p or {}
    api_key = p.get("apiKey", "")
    rsa_pem = p.get("rsaPem", "")
    if p.get("env") not in (None, "production"):
        raise ValueError("Kalshi keys are saved for production only")
    kalshi_auth.save_credentials(api_key, rsa_pem)
    # The scrubber redacts the loaded Kalshi key id by VALUE. Without this a
    # key saved now was only registered at the next trader-loop restart, so
    # the first-run test right after saving logged it unredacted.
    try:
        import logscrub
        logscrub.refresh_known_secrets()
    except Exception:
        pass
    status = kalshi_auth.credentials_status_all()
    await emit_event("credentials:changed", status)
    return status


async def _h_clearCredentials(p: dict) -> dict:
    kalshi_auth.clear_credentials()
    if not kalshi_auth.is_paper():
        STATE.auth_ok = False
        await emit_event("backend:authChanged", {"authOk": False})
    status = kalshi_auth.credentials_status_all()
    await emit_event("credentials:changed", status)
    return status


async def _h_credentialStatus(_p: dict) -> dict:
    return kalshi_auth.credentials_status_all()


async def _h_testCredentials(p: dict) -> dict:
    """One signed balance read with the saved key, on the user's click.

    Works in Paper too — checking the key is the step before going live — and
    never flips the global env to do it (kalshi_api.verify_saved_key signs
    with the key pair directly), so no engine sees "production" mid-test."""
    if not kalshi_auth.credentials_present():
        raise RuntimeError("Kalshi credentials not set")
    bal = await kalshi_api.verify_saved_key()
    # total_balance_cents, not `balance` — the latter is scoped to ONE
    # exchange shard, so an account holding its collateral on the crypto
    # shard verified as "balance $0.00".
    cents = int(bal.get("total_balance_cents", bal.get("balance", 0)))
    if not kalshi_auth.is_paper() and not STATE.auth_ok:
        async with kalshi_auth.ENV_LOCK:
            kalshi_auth.reset_credential_cache()
            try:
                kalshi_auth.prime_credentials(sync_time=False)
            except Exception:
                pass
        STATE.auth_ok = True
        await emit_event("backend:authChanged", {"authOk": True})
    return {"env": "production", "balanceUsd": cents / 100.0}


async def _h_verifyCredentials(p: dict) -> dict:
    """testCredentials, but a failure is an ANSWER rather than an exception:
    {ok: False, code, title, fix}, from kalshi_key_check.

    Runs only on the user's click (the setup wizard's save, or Test on the API
    Keys page) — a signed read is account traffic."""
    try:
        res = await _h_testCredentials({})
        return {"ok": True, **res}
    except Exception as e:
        d = kalshi_key_check.diagnose(e)
        try:
            import logscrub
            d = {k: (logscrub.scrub(v) if isinstance(v, str) else v) for k, v in d.items()}
        except Exception:
            pass
        logger.info(f"credential check failed: {d['code']}")
        return {"ok": False, "env": "production", **d}


async def _h_account(_p: dict) -> dict:
    return await _build_account_snapshot()


async def _h_pnlSeries(p: dict) -> list:
    hours = int((p or {}).get("sinceHours", 168))
    env = kalshi_auth.get_env()
    with db.get_db() as conn:
        rows = db.get_pnl_snapshots(conn, since_hours=hours, env=env)
    return [
        {
            "at": _iso_utc(r["at"]),
            "cashUsd": float(r["cash_usd"] or 0),
            "portfolioUsd": float(r["portfolio_usd"] or 0),
            "totalUsd": float(r["total_usd"] or 0),
            "realizedPnlUsd": float(r["realized_pnl_usd"] or 0),
            "openPositions": int(r["open_positions"] or 0),
        }
        for r in rows
    ]


_POSITION_ENVS = (db.PAPER_ENV, kalshi_auth.PRODUCTION, db.RETIRED_ENV)


async def _h_positions(p: dict) -> list:
    f = p or {}
    status = f.get("status")
    resolved = f.get("resolved")
    src = f.get("signalSource")
    limit = int(f.get("limit") or 500)
    # One book unless asked: the book the app is on now. Unfiltered, the
    # Dashboard's open positions and "Recent resolutions" mixed paper rows
    # into a Live view (and the reverse) with nothing saying which was which.
    # 'all' is every book; each row carries kalshiEnv for its badge.
    env = str(f.get("env") or "").strip().lower() or kalshi_auth.get_env()
    if env != "all" and env not in _POSITION_ENVS:
        raise ValueError("env must be paper, production, demo or all")

    sql = "SELECT * FROM bot_positions WHERE 1=1"
    args: list = []
    if env != "all":
        sql += " AND kalshi_env = ?"
        args.append(env)
    if status:
        placeholders = ",".join("?" for _ in status)
        sql += f" AND status IN ({placeholders})"
        args.extend(status)
    if resolved is not None:
        sql += " AND resolved = ?"
        args.append(1 if resolved else 0)
    if src:
        sql += " AND signal_source = ?"
        args.append(src)
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)

    with db.get_db() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_position_row_to_js(dict(r)) for r in rows]


async def _h_signals(p: dict) -> list:
    f = p or {}
    src = f.get("source")
    min_conf = float(f.get("minConfidence") or 0)
    limit = int(f.get("limit") or 200)

    out: list[dict] = []
    env = kalshi_auth.get_env()
    with db.get_db() as conn:
        if src in (None, "whale"):
            rows = conn.execute(
                # Combo-market rows saved by 6.x and early 7.0 are not signals
                # (categorize.is_combo_market): out of the list and the win rate.
                """SELECT * FROM whale_trades
                   WHERE confidence >= ? AND ticker NOT LIKE 'KXMVE%'
                   ORDER BY created_at DESC LIMIT ?""",
                (min_conf, limit),
            ).fetchall()
            seen = db.already_traded_signal_ids(conn, "whale", env)
            for r in rows:
                d = dict(r)
                out.append(_signal_row_to_js(d, "whale", int(d["id"]) in seen))
        if src in (None, "momentum"):
            rows = conn.execute(
                """SELECT * FROM alerts
                   WHERE confidence >= ? AND ticker NOT LIKE 'KXMVE%'
                   ORDER BY created_at DESC LIMIT ?""",
                (min_conf, limit),
            ).fetchall()
            seen = db.already_traded_signal_ids(conn, "momentum", env)
            for r in rows:
                d = dict(r)
                out.append(_signal_row_to_js(d, "momentum", int(d["id"]) in seen))
    out.sort(key=lambda s: s["createdAt"], reverse=True)
    return out[:limit]


async def _h_scannerStats(_p: dict) -> dict:
    with db.get_db() as conn:
        markets = conn.execute(
            "SELECT COUNT(*) FROM markets WHERE status IN ('active','open')"
        ).fetchone()[0]
        wt = conn.execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN discord_sent=1 THEN 1 ELSE 0 END) AS sent,
                      SUM(CASE WHEN resolved=1 THEN 1 ELSE 0 END) AS resolved,
                      SUM(CASE WHEN outcome_correct=1 THEN 1 ELSE 0 END) AS wins,
                      COUNT(outcome_correct) AS decided
               FROM whale_trades WHERE ticker NOT LIKE 'KXMVE%'"""
        ).fetchone()
        al = conn.execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN discord_sent=1 THEN 1 ELSE 0 END) AS sent,
                      SUM(CASE WHEN resolved=1 THEN 1 ELSE 0 END) AS resolved,
                      SUM(CASE WHEN outcome_correct=1 THEN 1 ELSE 0 END) AS wins,
                      COUNT(outcome_correct) AS decided
               FROM alerts WHERE ticker NOT LIKE 'KXMVE%'"""
        ).fetchone()

    def wr(d) -> dict:
        total = int(d["total"] or 0)
        resolved = int(d["resolved"] or 0)
        wins = int(d["wins"] or 0)
        decided = int(d["decided"] or 0)
        return {
            "total": total,
            "sent": int(d["sent"] or 0),
            "resolved": resolved,
            # A market that paid a fraction was neither won nor lost.
            "winRate": (wins / decided * 100.0) if decided else 0.0,
        }

    return {
        "whales": wr(wt),
        "momentum": wr(al),
        "marketsTracked": int(markets or 0),
        "lastWhaleScanAt": STATE.last_whale_scan_at,
        "lastMomentumScanAt": STATE.last_momentum_scan_at,
        "lastTradeScanAt": STATE.last_trade_scan_at,
    }


async def _h_cancelAllOpen(_p: dict) -> dict:
    if not STATE.auth_ok:
        raise RuntimeError("not authenticated")
    n = await trader.cancel_all_open()
    return {"canceled": n}


async def _h_flatten(_p: dict) -> dict:
    if not STATE.auth_ok:
        raise RuntimeError("not authenticated")
    canceled = await trader.cancel_all_open()
    return {"closed": canceled}


async def _h_runOnce(p: dict) -> dict:
    action = (p or {}).get("action")
    if action == "syncMarkets":
        cnt = await scanner.sync_markets(max_pages=10)
        return {"summary": f"Synced {cnt} markets"}
    if action == "pollOrders":
        upd = await trader.poll_open_orders(STATE.cfg)
        return {"summary": f"Polled, {len(upd)} updates"}
    if action == "resolveAll":
        rp = await trader.mark_resolved_positions(STATE.cfg)
        ra = await scanner.resolve_alerts_from_markets(limit=None)
        rw = await scanner.resolve_whales_from_markets(limit=None)
        return {"summary": f"Positions:{len(rp)} alerts:{ra} whales:{rw}"}
    if action == "reconcilePositions":
        s, changed = await trader.reconcile_positions_with_kalshi()
        for row in changed:
            await emit_event("position:update", _position_row_to_js(row))
        return {
            "summary": (
                f"Reconciled — rescued {s.get('rescued', 0)}, "
                f"resurrected {s.get('resurrected', 0)}, "
                f"imported {s.get('imported_unknowns', 0)}"
            ),
        }
    if action == "recomputePnl":
        s = await trader.recompute_pnl_from_kalshi()
        return {
            "summary": f"Re-resolved {s['recomputed']} of {s['cleared']} positions from Kalshi",
        }
    if action == "reconcileFills":
        s = await trader.reconcile_fills_from_kalshi()
        return {
            "summary": (
                f"Reconciled {s['fills_reconciled']} orders from Kalshi fills, "
                f"re-resolved {s['pnl_recomputed']} of {s['pnl_cleared']}"
            ),
        }
    if action == "auditPnl":
        s = await trader.audit_pnl(200)
        worst_lines = []
        for x in s.get("samples", [])[:8]:
            worst_lines.append(
                f"  {x['ticker']} {x['direction']}: stored ${x['stored_pnl']:+.2f} → fresh ${x['fresh_pnl']:+.2f} (Δ ${x['delta']:+.2f})"
            )
        msg = (
            f"Audited {s['checked']} resolved positions: {s['flagged']} flagged. "
            f"Sum stored=${s['sum_stored_pnl']:+.2f} vs fresh=${s['sum_recompute_pnl']:+.2f} "
            f"(Δ ${s['delta']:+.2f})"
        )
        if worst_lines:
            msg += "\n" + "\n".join(worst_lines)
        return {"summary": msg, "audit": s}
    raise ValueError(f"unknown action: {action}")


async def _h_pause(p: dict) -> dict:
    STATE.paused = bool((p or {}).get("paused", False))
    return {"paused": STATE.paused}


def _run_row_to_js(r: dict) -> dict:
    return {
        "id": int(r["id"]),
        "kalshiEnv": r.get("kalshi_env") or db.RETIRED_ENV,
        "startedAt": _iso_utc(r.get("started_at")) or "",
        "endedAt": _iso_utc(r.get("ended_at")),
        "startCashUsd": float(r.get("start_cash_usd") or 0),
        "startPortfolioUsd": float(r.get("start_portfolio_usd") or 0),
        "startTotalUsd": float(r.get("start_total_usd") or 0),
        "endCashUsd": (
            float(r["end_cash_usd"])
            if r.get("end_cash_usd") is not None else None
        ),
        "endPortfolioUsd": (
            float(r["end_portfolio_usd"])
            if r.get("end_portfolio_usd") is not None else None
        ),
        "endTotalUsd": (
            float(r["end_total_usd"])
            if r.get("end_total_usd") is not None else None
        ),
        "pnlUsd": float(r.get("pnl_usd") or 0),
        "tradesOpened": int(r.get("trades_opened") or 0),
        "tradesWon": int(r.get("trades_won") or 0),
        "tradesLost": int(r.get("trades_lost") or 0),
        "isActive": r.get("ended_at") is None,
    }


async def _h_botRuns(p: dict) -> dict:
    env = (p or {}).get("env")
    limit = int((p or {}).get("limit") or 100)
    with db.get_db() as conn:
        rows = db.get_recent_runs(conn, env=env, limit=limit)
        active = (
            db.get_active_run(conn, kalshi_auth.get_env())
            if STATE.active_run_id else None
        )
    return {
        "runs": [_run_row_to_js(r) for r in rows],
        "activeRunId": STATE.active_run_id,
        "activeRun": _run_row_to_js(active) if active else None,
    }


async def _h_shutdown(_p: dict) -> dict:
    asyncio.create_task(_shutdown())
    return {"shutting_down": True}


async def _h_factoryReset(p: dict) -> dict:
    """`withoutCopy` is the user's answer to a failed copy, never a default."""
    logger.warning("factory reset: STARTING — pausing trader loop")
    await price_tape.flush()   # so the copy has the last minute too
    await _stop_loop()

    try:
        summary = await asyncio.to_thread(
            db.factory_reset, without_copy=(p or {}).get("withoutCopy") is True)
    except db.ResearchCopyError as e:
        logger.error(f"factory reset: STOPPED, nothing wiped — copy failed: {e}")
        await _start_loop()
        return {
            "ok": False, "copyFailed": True,
            "message": "Nothing was deleted. The app could not save a copy of your "
                       f"collected data first ({e}). Free up some disk space and try "
                       "again, or reset without a copy.",
        }

    if STATE.active_run_id:
        try:
            with db.get_db() as conn:
                db.end_bot_run(conn, STATE.active_run_id)
        except Exception as e:
            logger.warning(f"factoryReset: end_bot_run: {e}")
        STATE.active_run_id = 0

    deleted_total = sum(
        v for k, v in summary.items()
        if not k.startswith("_") and isinstance(v, int) and v > 0
    )
    if summary.get("_errors"):
        logger.error(
            f"factory reset: PARTIAL — deleted {deleted_total} rows, "
            f"errors={summary['_errors']}"
        )
    else:
        logger.warning(
            f"factory reset: COMPLETE — deleted {deleted_total} rows "
            f"({summary})"
        )

    STATE.last_whale_scan_at = ""
    STATE.last_momentum_scan_at = ""
    STATE.last_trade_scan_at = ""

    if STATE.auth_ok:
        try:
            cents, _ = await trader.refresh_balance(STATE.cfg, force=True)
            await _start_run_if_balance_known(kalshi_auth.get_env(), cents)
        except Exception as e:
            logger.warning(f"factoryReset: post-reset run start: {e}")

    await emit_event("data:reset", {"summary": summary})
    snap = await _build_account_snapshot()
    await emit_event("account:update", snap)

    await _start_loop()
    logger.info("factory reset: trader loop resumed")

    return {"ok": True, "deleted": summary}


async def _h_crypto15m(_p: dict) -> dict:
    # The 15m page, or an agent, is looking at these prices.
    kalshi_index.touch()
    return await crypto15m.snapshot(STATE.cfg)


async def _h_crypto15mStatus(_p: dict) -> dict:
    return await crypto15m_trader.status(
        STATE.cfg, authed=STATE.auth_ok, session_start=STATE.started_at
    )


async def _h_kalshiMarketUrl(p: dict) -> dict:
    url = await kalshi_api.web_market_url(
        event_ticker=str(p.get("eventTicker") or ""),
        ticker=str(p.get("ticker") or ""),
        env=str(p.get("env") or "production"),
    )
    return {"url": url}



async def _h_trading_status(p: dict) -> dict:
    """Ordered gate checklist for both engines — the "why isn't it trading"
    panel. Each row: {id, label, state: ok|blocked|off, reason}. The first
    blocked row is the answer."""
    cfg = STATE.cfg
    env = trader.get_env()
    main: list[dict] = []

    def gate(gid: str, label: str, ok: bool, reason: str = "", off: bool = False) -> None:
        main.append({
            "id": gid, "label": label,
            "state": "off" if off else ("ok" if ok else "blocked"),
            "reason": reason if not ok else "",
        })

    gate("paused", "Engine running", not STATE.paused, "paused by you")
    if env == db.PAPER_ENV:
        gate("auth", "Paper account", True)
    else:
        gate("auth", "Kalshi auth", bool(STATE.auth_ok), "auth failed — check API keys")
    enabled = bool(cfg.get("enable_trading"))
    gate("master", "Main bot switched on", enabled, "off: press Start Trading", off=not enabled)
    # A diagnostics endpoint must never take the panel down with it.
    try:
        blocked, why = trader._is_blocked_by_daily_risk(cfg, env)
        gate("dailyRisk", "Daily stop/take-profit", not blocked, why or "")
    except Exception:
        gate("dailyRisk", "Daily stop/take-profit", True)
    try:
        hblocked, hwhy = trader._is_blocked_by_trading_hours(cfg)
        gate("hours", "Trading hours", not hblocked, hwhy or "")
    except Exception:
        gate("hours", "Trading hours", True)
    lc = dict(getattr(trader, "last_cycle", {}) or {})
    if lc.get("skipReason"):
        gate("cycle", "Last scan", False, str(lc.get("skipReason")), off=bool(lc.get("idle")))
    else:
        gate("cycle", "Last scan", True)

    c15 = await crypto15m_trader.status(cfg, authed=STATE.auth_ok, session_start=STATE.started_at)
    return {
        "main": main,
        "mainFilterCounts": lc.get("filterCounts") or {},
        "mainCandidates": lc.get("candidates") or 0,
        "mainPlaced": lc.get("placed") or 0,
        "c15": {
            "enabled": c15.get("enabled"),
            "live": c15.get("live"),
            "authed": bool(STATE.auth_ok),
            "env": env,
            "blockReasons": c15.get("blockReasons") or {},
            "takeProfitHalted": c15.get("takeProfitHalted"),
        },
    }



async def _h_order_speed(p: dict) -> dict:
    return {"latency": latency.summary()}


async def _h_order_speed_test(p: dict) -> dict:
    """Sends real 1c orders, so only the user's own click reaches it: never in
    _MCP_RPC_ALLOWED, never on a timer. Same gates as a hand-placed order."""
    def no(message: str) -> dict:
        return {"ok": False, "message": message, "latency": latency.summary()}
    if kalshi_auth.is_paper():
        return no("Paper never sends orders to Kalshi. Switch to Live to test your speed.")
    if STATE.paused:
        return no("The bot is paused, and the test sends real orders. Resume it first.")
    if not STATE.auth_ok:
        return no("Connect your Kalshi key first.")
    snap = await crypto15m.snapshot(merge_with_defaults(dict(STATE.cfg or {})))
    return await latency.run_test(snap.get("assets") or [])


def _backtest_params(p: dict, env: str) -> dict:
    """Everything a worker process needs, since it sees none of STATE."""
    cfg = dict(STATE.cfg or {})
    patch = (p or {}).get("config") or {}
    if isinstance(patch, dict):
        cfg.update(patch)
    return {"cfg": merge_with_defaults(cfg), "env": env, "dbPath": str(db.db_path()),
            "sinceDays": int((p or {}).get("sinceDays") or 60)}


async def _h_c15_backtest(p: dict) -> dict:
    """Replay the CURRENT (or supplied) 15m config over recorded ticks using
    the live entry gates."""
    env = str((p or {}).get("env") or DATA_ENV)
    source = "history" if (p or {}).get("source") == "history" else "recorded"
    return await _run_heavy(heavy_jobs.c15_backtest, {**_backtest_params(p, env), "source": source})


def _history_may_run() -> bool:
    """The user asked for this download, but an order or a scan still goes first."""
    if STATE.trade_scan_running:
        return False
    try:
        with db.get_db() as conn:
            return not db.order_resting(conn, kalshi_auth.get_env())
    except Exception:
        return False


async def _h_history_status(_p: dict) -> dict:
    return await asyncio.to_thread(market_history.status)


async def _h_history_start(p: dict) -> dict:
    """Download finished 15m markets, or Kalshi's prices around the signals the
    main bot would trade with these settings. Public data, no key used."""
    if (p or {}).get("kind") == "moments":
        wanted = await _run_heavy(heavy_jobs.signals_to_price, _backtest_params(p, DATA_ENV))
        return market_history.start_moments(wanted, _history_may_run)
    if (p or {}).get("kind") == "trades":
        # Kalshi's list of every trade for the downloaded markets, for the
        # coins the settings under test trade. BTC alone is 70% of the cost.
        cfg = _backtest_params(p, DATA_ENV)["cfg"]
        coins = [a for a in crypto15m.ALL_ASSETS if crypto15m.asset_enabled(cfg, a)]
        return market_history.start_trades(int((p or {}).get("sinceDays") or 1), _history_may_run, coins)
    return market_history.start(int((p or {}).get("sinceDays") or 30), _history_may_run)


async def _h_history_stop(_p: dict) -> dict:
    return await market_history.stop()


async def _h_reality_check(p: dict) -> dict:
    """The bot's own past 15m orders, replayed next to what really happened."""
    return await _run_heavy(heavy_jobs.reality_check, _backtest_params(p, DATA_ENV))


async def _h_main_backtest(p: dict) -> dict:
    """Replay recorded whale/momentum signals through the live should_trade
    gates with follower economics."""
    known = trader.cached_balance() or {}
    cash = float(known.get("cents") or 0) / 100.0
    return await _run_heavy(heavy_jobs.main_backtest, {
        **_backtest_params(p, DATA_ENV), "bankroll": cash if cash >= 5.0 else None})


async def _h_collection_stats(p: dict) -> dict:
    """Inventory of the passively collected research data — what the Backtest
    page's "view data" area shows. Counts + spans + a recent sample per
    stream, all cheap indexed queries."""
    def _q() -> dict:
        with db.get_db() as conn:
            c15 = conn.execute(
                """SELECT COUNT(*) n, SUM(resolved) r, MIN(observed_at) a,
                          MAX(observed_at) b
                   FROM crypto15m_signals WHERE kalshi_env='production'"""
            ).fetchone()
            ticks = conn.execute(
                "SELECT COUNT(*) FROM crypto15m_ticks WHERE kalshi_env='production'"
            ).fetchone()[0]
            recent_c15 = conn.execute(
                """SELECT ticker, asset, favorite, favorite_price, up_won,
                          resolved, close_time
                   FROM crypto15m_signals WHERE kalshi_env='production'
                   ORDER BY id DESC LIMIT 12"""
            ).fetchall()
            wh = conn.execute(
                """SELECT COUNT(*) n, SUM(resolved) r, MIN(created_at) a,
                          MAX(created_at) b FROM whale_trades"""
            ).fetchone()
            al = conn.execute(
                """SELECT COUNT(*) n, SUM(resolved) r, MIN(created_at) a,
                          MAX(created_at) b FROM alerts"""
            ).fetchone()
            cats = conn.execute(
                """SELECT category, COUNT(*) n FROM whale_trades
                   GROUP BY category ORDER BY n DESC LIMIT 6"""
            ).fetchall()
            recent_main = conn.execute(
                """SELECT ticker, category, taker_side, price, dollar_value,
                          outcome_correct, resolved, created_at
                   FROM whale_trades ORDER BY id DESC LIMIT 12"""
            ).fetchall()
        return {
            "c15": {
                "windows": int(c15["n"] or 0),
                "resolved": int(c15["r"] or 0),
                "ticks": int(ticks or 0),
                "firstAt": c15["a"], "lastAt": c15["b"],
                "recent": [dict(r) for r in recent_c15],
            },
            "main": {
                "whales": int(wh["n"] or 0), "whalesResolved": int(wh["r"] or 0),
                "alerts": int(al["n"] or 0), "alertsResolved": int(al["r"] or 0),
                "firstAt": wh["a"] or al["a"], "lastAt": wh["b"] or al["b"],
                "topCategories": [dict(r) for r in cats],
                "recent": [dict(r) for r in recent_main],
            },
            "collecting": {
                "c15": bool((STATE.cfg or {}).get("crypto15m_record_signals", True)),
                "main": True,
            },
            "quality": crypto15m_record.quality(),
            "downloaded": _downloaded_history(),
        }
    return await asyncio.to_thread(_q)


def _downloaded_history() -> Optional[dict]:
    """The downloaded history file (market-history.db) for the inventory: the
    finished 15-minute markets in it and the prices saved around signals. The
    Backtest page listed only what the app recorded itself, so a user with
    2,000 downloaded markets saw "nothing collected yet" while a test ran on
    them. Same keys as the agent's get_data_inventory. None when the file
    cannot be read: that says nothing about what is in it."""
    try:
        s = market_history.status()
    except Exception as e:
        logger.debug(f"collection stats: downloaded history not read: {e}")
        return None
    return {"markets15m": int(s.get("markets") or 0), "from": s.get("from"), "to": s.get("to"),
            "signalMoments": int(s.get("moments") or 0), "downloadRunning": bool(s.get("running"))}



async def _h_c15_history(p: dict) -> dict:
    limit = min(500, int((p or {}).get("limit") or 200))
    include_paper = bool((p or {}).get("includePaper"))
    env = trader.get_env()
    def _q():
        with db.get_db() as conn:
            rows = db.recent_crypto15m_resolved(conn, env, limit=limit, include_paper=include_paper)
        return {"rows": [crypto15m_trader._pos_to_js(r) for r in rows]}
    return await asyncio.to_thread(_q)


async def _h_turbine_library(p: dict) -> dict:
    """The imported Turbine strategy library joined with the last saved
    backtest results (net-of-fee edge on OUR data). Each entry carries the
    crypto15m config slice so the UI can drop it straight into a Multi-Run
    runner. Optionally re-runs the backtest when p.rerun is set."""
    import json as _json
    import os as _os

    def _q():
        import turbine_import  # noqa: E402 (lazy: keeps it out of the hot path)
        imported, skipped = turbine_import.import_all()
        results: dict = {}
        rpath = _os.path.join(_os.path.dirname(__file__), "data", "research",
                              "turbine_backtest_results.json")
        if (p or {}).get("rerun"):
            try:
                import turbine_backtest
                for r in turbine_backtest.run(env=DATA_ENV, since_days=int((p or {}).get("days") or 90)):
                    results[r["name"]] = r
            except Exception as e:
                logger.warning(f"turbine rerun failed: {e}")
        if not results:
            try:
                with open(rpath, "r", encoding="utf-8") as f:
                    for r in (_json.load(f) or []):
                        results[r["name"]] = r
            except Exception:
                pass
        out = []
        for it in imported:
            r = results.get(it["name"]) or {}
            out.append({
                "name": it["name"], "asset": it["asset"], "archetype": it["archetype"],
                "turbine": it["turbine"], "config": it["config"],
                "backtest": ({
                    "netCentsPerContract": r.get("netCentsPerContract"),
                    "t": r.get("t"), "n": r.get("n"), "winRate": r.get("winRate"),
                    "rankScore": r.get("rankScore"),
                } if r else None),
            })
        # House ★ settlement-edge strategies first (the measured, holdout-robust
        # edge), then best-in-sample. In-sample rank flatters overfit momentum,
        # so the honest signal is the Coin Optimizer's holdout, not this order.
        out.sort(key=lambda x: (str(x["name"]).startswith("★"),
                                (x["backtest"] or {}).get("rankScore", -999)), reverse=True)
        return {"strategies": out, "skipped": [s["name"] for s in skipped]}
    return await asyncio.to_thread(_q)


# ── heavy-CPU RPC offload ────────────────────────────────────────────────────
# The strategy sweeps (Coin Optimizer, Turbine backtest) are minutes of pure-CPU
# work. Run in-process they hold the GIL and starve the service event loop —
# snapshot/positions RPCs then time out. Run them in a SEPARATE process (spawn +
# a path/cwd initializer so the top-level imports resolve) so the loop is
# untouched. Falls back to a worker THREAD if the pool can't start (e.g. a
# frozen-build edge case), where the sweeps' own GIL-yield keeps things moving.
_PROC_POOL: "_cf.ProcessPoolExecutor | None" = None


def _proc_init() -> None:
    import os as _os
    import sys as _sys
    d = getattr(_sys, "_MEIPASS", _os.path.dirname(_os.path.abspath(__file__)))
    if d not in _sys.path:
        _sys.path.insert(0, d)
    try:
        _os.chdir(d)
    except Exception:
        pass


def _get_proc_pool() -> "_cf.ProcessPoolExecutor":
    global _PROC_POOL
    if _PROC_POOL is None:
        _PROC_POOL = _cf.ProcessPoolExecutor(
            # Two, so a long optimizer run or export doesn't hold up a backtest.
            max_workers=2, mp_context=_mp.get_context("spawn"), initializer=_proc_init,
        )
    return _PROC_POOL


async def _run_heavy(fn, params: dict):
    """Run a picklable module-level worker in the process pool. Only a pool that
    cannot start falls back to a thread. A worker that dies half way most likely
    ran out of memory, and repeating that inside the trading process could take
    the bot down with it."""
    global _PROC_POOL
    loop = asyncio.get_event_loop()

    def _drop(pool) -> None:
        global _PROC_POOL
        pool.shutdown(wait=False, cancel_futures=True)
        if _PROC_POOL is pool:
            _PROC_POOL = None

    for fresh in (False, True):
        pool = None
        try:
            pool = _get_proc_pool()
            await loop.run_in_executor(pool, os.getpid)
            break
        except Exception as e:
            if pool is not None:
                _drop(pool)
            # A broken pool may only mean the job before this one ran out of
            # memory. One that is new and still won't start never will.
            if isinstance(e, _cf.BrokenExecutor) and not fresh:
                continue
            logger.warning(f"[heavy] process pool failed ({e}); running "
                           f"{getattr(fn, '__name__', fn)} in a thread")
            return await asyncio.to_thread(fn, params)
    try:
        return await loop.run_in_executor(pool, fn, params)
    except _cf.BrokenExecutor as e:
        logger.error(f"[heavy] {getattr(fn, '__name__', fn)} worker died: {e}")
        _drop(pool)
        raise RuntimeError(
            "This took more memory than your PC had free. Try fewer days.") from e


_SCRIPT_RUNS = asyncio.Semaphore(2)     # each is a process of its own


async def _run_alone(fn, params: dict, timeout: float):
    """One job in its own process, which is ended when it takes too long. A
    shared worker could not be: that would take the other running job with it."""
    loop = asyncio.get_running_loop()
    pool = _cf.ProcessPoolExecutor(
        max_workers=1, mp_context=_mp.get_context("spawn"), initializer=_proc_init)
    workers: list = []
    try:
        try:
            await loop.run_in_executor(pool, os.getpid)
            workers = list((pool._processes or {}).values())
        except Exception as e:
            logger.warning(f"[heavy] no process for {fn.__name__} ({e}); using a thread")
            return await asyncio.wait_for(asyncio.to_thread(fn, params), timeout)
        return await asyncio.wait_for(loop.run_in_executor(pool, fn, params), timeout)
    except _cf.BrokenExecutor as e:
        raise RuntimeError(
            "This took more memory than your PC had free. Try fewer days.") from e
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        for w in workers:
            w.kill()


async def _h_coin_optimize(p: dict) -> dict:
    """Sweep the strategy library across hour-buckets for one coin and assemble
    a best-24h schedule (walk-forward holdout). Heavy CPU → runs in a subprocess
    off the event loop (see _run_heavy)."""
    import coin_optimizer  # noqa: E402
    # With the user's settings: a saved runner is layered over them when it trades.
    return await _run_heavy(coin_optimizer.run_optimize, {
        **(p or {}), "env": DATA_ENV, "config": dict(STATE.cfg or {})})


async def _h_export_research(p: dict) -> dict:
    """Dump the collected research data as CSVs the user can analyze anywhere.
    Written under data/exports/<stamp>/; the renderer reveals the folder. The
    price tape is only added on request: it can be hundreds of MB."""
    tape = (p or {}).get("tape") is True
    if tape:
        await price_tape.flush()
    return await _run_heavy(heavy_jobs.export_research,
                            {"dbPath": str(db.db_path()), "tape": tape})


async def _h_edge_health(p: dict) -> dict:
    """Rolling per-strategy forward measurement (Edge Health panel)."""
    return await asyncio.to_thread(crypto15m_trader.edge_health, trader.get_env())


async def _h_perps_status(p: dict) -> dict:
    """Perps page status: the farmer (the public one-time-reward feature) and
    its wallet. The recorder/strategy research program was removed 2026-07-16
    (every backtested mechanism dead; re-check triggers cold)."""
    cfg = STATE.cfg or {}
    return {
        "farmer": await asyncio.to_thread(perps_farmer.status, cfg),
        "wallet": await perps_farmer.wallet(kalshi_auth.get_env()),
    }


async def _h_perps_farm_flatten(p: dict) -> dict:
    return await perps_farmer.flatten(STATE.cfg or {})


async def _h_perps_markets(p: dict) -> dict:
    """The Perps page's market browser: every margin market, public data only
    (unsigned, the hardcoded production host), so it works in Paper too. The
    renderer sends nothing — no ticker, no host, no column."""
    return await kalshi_perps_api.markets_view()


PERPS_PAPER_REASON = (
    "Paper has no perps book, so there are no perps positions, margin or "
    "liquidation prices to show. Market data above is real in both modes; "
    "positions appear here in Live.")


async def _h_perps_risk(p: dict) -> dict:
    """Live-only positions & risk. Refused in Paper BEFORE any signing — the
    signed layer would refuse anyway (invariant 11), but the page should say
    why in words instead of showing an error or a row of zeros."""
    env = kalshi_auth.get_env()
    if kalshi_auth.is_paper():
        return {"available": False, "reason": PERPS_PAPER_REASON}
    if not kalshi_auth.credentials_present(env):
        return {"available": False,
                "reason": "Add your Kalshi API key on API Keys to see perps positions."}
    if not STATE.auth_ok:
        return {"available": False,
                "reason": "Your Kalshi key isn't verified yet, so positions can't be read."}
    return await kalshi_perps_api.risk_view(env)


# ────────────────────────────────────────────────────────────────────
# User strategy scripts (Scripts tab)
# ────────────────────────────────────────────────────────────────────


def _script_row_js(r: dict, stats: dict | None = None) -> dict:
    return {
        "id": r.get("id"), "name": r.get("name"),
        "description": r.get("description") or "",
        "code": r.get("code") or "",
        "enabled": bool(r.get("enabled")),
        "trusted": bool(r.get("trusted")),
        "notes": r.get("notes") or "",
        "lastError": r.get("last_error"),
        "lastErrorAt": _iso_utc(r.get("last_error_at")),
        "createdAt": _iso_utc(r.get("created_at")),
        "updatedAt": _iso_utc(r.get("updated_at")),
        "stats": (stats or {}).get(str(r.get("id"))) or None,
    }


async def _h_scripts_list(_p: dict) -> dict:
    env = kalshi_auth.get_env()
    with db.get_db() as conn:
        rows = db.list_user_scripts(conn)
        stats = db.script_live_stats(conn, env)
    return {"scripts": [_script_row_js(r, stats) for r in rows]}


def _script_warnings(code: str) -> list[str]:
    # Only the fields live fills in and no recording holds. This used to be
    # "every name not in the rule builder's list", which called
    # ctx["portfolio"] empty in backtests (it never is) and a misspelt name
    # live-only (it is None live too), and it only looked at a variable spelt
    # `ctx`, so a read inside a helper function got no warning.
    # The two lines are made in script_docs.ctx_warnings, from the one list of
    # ctx fields (script_backtest.CTX_KEYS) and the one list of live-only ones
    # (script_backtest.LIVE_ONLY), for this editor and for the agent tools.
    import script_docs
    return script_docs.ctx_warnings(code)


async def _h_script_save(p: dict) -> dict:
    """Create or update a script. Validation runs in the script's declared
    trust mode; an invalid script still SAVES (so work isn't lost) but comes
    back with the errors and is force-disabled."""
    sid = str(p.get("id") or "").strip() or os.urandom(8).hex()
    code = str(p.get("code") or "")
    meta = script_sandbox.parse_header(code)
    name = str(p.get("name") or "").strip() or meta.get("name") or "Untitled script"
    desc = str(p.get("description") or "").strip() or meta.get("description") or ""
    with db.get_db() as conn:
        existing = db.get_user_script(conn, sid)
        trusted = bool(existing.get("trusted")) if existing else False
        errors = script_sandbox.validate(code, trusted=trusted)
        db.upsert_user_script(conn, {
            "id": sid, "name": name, "description": desc, "code": code,
            "notes": str(p.get("notes") or ""),
        })
        if errors:
            # A script that no longer validates must not keep trading.
            db.update_user_script(conn, sid, enabled=0,
                                  last_error="; ".join(errors[:3])[:500])
        else:
            db.update_user_script(conn, sid, last_error=None)
        row = db.get_user_script(conn, sid)
    return {"script": _script_row_js(row or {}), "errors": errors,
            "warnings": _script_warnings(code)}


async def _h_script_delete(p: dict) -> dict:
    with db.get_db() as conn:
        db.delete_user_script(conn, str(p.get("id") or ""))
    return {"ok": True}


async def _h_script_set_enabled(p: dict) -> dict:
    sid = str(p.get("id") or "")
    enabled = bool(p.get("enabled"))
    with db.get_db() as conn:
        row = db.get_user_script(conn, sid)
        if not row:
            raise ValueError("script not found")
        if enabled:
            errors = script_sandbox.validate(
                str(row.get("code") or ""), trusted=bool(row.get("trusted")))
            if errors:
                raise ValueError("script does not validate: " + errors[0])
            db.update_user_script(conn, sid, enabled=1, last_error=None)
        else:
            db.update_user_script(conn, sid, enabled=0)
        row = db.get_user_script(conn, sid)
    return {"script": _script_row_js(row or {})}


async def _h_script_set_trusted(p: dict) -> dict:
    """Flip the trusted (full-Python) flag. The renderer shows the scary
    consent modal BEFORE calling this; flipping re-validates in the new mode
    and always drops back to disabled so the user consciously re-arms."""
    sid = str(p.get("id") or "")
    trusted = bool(p.get("trusted"))
    with db.get_db() as conn:
        row = db.get_user_script(conn, sid)
        if not row:
            raise ValueError("script not found")
        db.update_user_script(conn, sid, trusted=1 if trusted else 0, enabled=0)
        row = db.get_user_script(conn, sid)
    return {"script": _script_row_js(row or {})}


async def _h_script_validate(p: dict) -> dict:
    """Validate code (editor button + the AI-output import path). Returns
    parsed metadata so the import flow can prefill name/description."""
    code = str(p.get("code") or "")
    trusted = bool(p.get("trusted"))
    errors = script_sandbox.validate(code, trusted=trusted)
    meta = script_sandbox.parse_header(code)
    return {
        "ok": not errors, "errors": errors,
        "warnings": _script_warnings(code),
        "name": meta.get("name") or "", "description": meta.get("description") or "",
        "hasHeader": bool(meta.get("version")),
        "ctxFields": script_sandbox.find_ctx_fields(code),
    }


async def _h_script_backtest(p: dict) -> dict:
    """Backtest a script (by id, or raw code from the editor) over the
    recorded tick corpus. Never places orders — script_backtest is
    structurally order-free."""
    import script_backtest
    cfg = dict(STATE.cfg or {})
    patch = (p or {}).get("config") or {}
    if isinstance(patch, dict):
        cfg.update(patch)
    cfg = merge_with_defaults(cfg)
    since = int((p or {}).get("sinceDays") or 60)
    env = DATA_ENV
    code = p.get("code")
    trusted = False
    if not code:
        with db.get_db() as conn:
            row = db.get_user_script(conn, str(p.get("id") or ""))
        if not row:
            raise ValueError("script not found")
        code = row.get("code") or ""
        trusted = bool(row.get("trusted"))
    # Hard wall-clock cap: no trace budget can interrupt a script wedged in a
    # single C-level op, so it runs in a process that can be ended.
    try:
        async with _SCRIPT_RUNS:
            res = await _run_alone(heavy_jobs.script_backtest, {
                "cfg": cfg, "code": str(code), "trusted": trusted, "env": env,
                "sinceDays": since, "dbPath": str(db.db_path()), "source": p.get("source"),
                "heldBack": (p or {}).get("heldBack") is True,
            }, script_backtest.MAX_RUN_SECS + 30)
        # Counted here, in the one process that writes the database: how many
        # versions were tested on this data, by the user ("you": the window
        # cannot say otherwise, main drops the field) or by an agent.
        import backtest_tries
        who = str((p or {}).get("by") or "you")
        # In a thread: it writes the database, and the stop-loss timer shares this loop.
        res = await asyncio.to_thread(
            backtest_tries.apply, res, code=str(code), cfg=cfg, who=who, since_days=since)
        # The Brain's test log: what this version came out as, kept so the next
        # chat (or the next AI) does not start from nothing. Never changes a result.
        await asyncio.to_thread(_brain_log_test, res, str(code), cfg, who,
                                str((p or {}).get("id") or (p or {}).get("scriptId") or ""))
        return res
    except asyncio.TimeoutError:
        raise ValueError(
            f"backtest exceeded {script_backtest.MAX_RUN_SECS + 30:.0f}s — "
            "the script likely contains an unbounded operation")


def _brain_log_test(res: Any, code: str, cfg: dict, who: str, sid: str) -> None:
    try:
        import backtest_tries
        import brain
        import mcp_agents
        name = None
        if sid:
            with db.get_db() as conn:
                row = db.get_user_script(conn, sid)
            name = (row or {}).get("name")
            if not row:
                sid = ""
        who_name = None
        if brain.is_agent(who):
            a = mcp_agents.get(cfg, who[4:] if who.startswith("mcp:") else "default")
            who_name = (a or {}).get("name")
        brain.log_test(res, version=backtest_tries.version(code, cfg), who=who, who_name=who_name,
                       script_id=sid or None, script_name=name)
    except Exception:
        logger.exception("brain: test not logged")


# The Brain panel (brain.py). The window is always "you": who wrote a note is
# never taken from the caller, and none of these is in _MCP_RPC_ALLOWED (an
# agent has its own two tools, which can neither delete nor pin).
async def _h_brain_list(p: dict) -> dict:
    import brain
    p = p or {}

    def read() -> dict:
        return {
            "notes": brain.notes(kind=p.get("kind"), query=p.get("query"),
                                 script_id=p.get("scriptId"), limit=200),
            "tests": brain.tests(script_id=p.get("scriptId"), limit=100),
            "counts": brain.counts(),
            "limits": {"title": brain.TITLE_MAX, "body": brain.BODY_MAX},
        }
    return await asyncio.to_thread(read)


async def _h_brain_save(p: dict) -> dict:
    import brain
    p = p or {}
    try:
        note = await asyncio.to_thread(
            lambda: brain.save(p.get("kind"), p.get("title"), p.get("body"), who=brain.YOU,
                               script_id=p.get("scriptId"), note_id=p.get("id")))
    except brain.BrainError as e:
        raise ValueError(str(e))
    return {"note": note}


async def _h_brain_delete(p: dict) -> dict:
    import brain
    return {"ok": await asyncio.to_thread(brain.remove, (p or {}).get("id"))}


async def _h_brain_pin(p: dict) -> dict:
    import brain
    note = await asyncio.to_thread(brain.pin, (p or {}).get("id"), (p or {}).get("on") is True)
    if note is None:
        raise ValueError("No note with that id.")
    return {"note": note}


async def _h_script_context_pack(_p: dict) -> dict:
    import script_docs
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    text = await asyncio.to_thread(script_docs.build_context_pack, cfg, DATA_ENV)
    return {"text": text}


async def _h_script_api_docs(_p: dict) -> dict:
    """Structured script-API reference for the in-app docs panel. Rendered
    FROM the live modules (same sources as the context pack) so the panel can
    never drift from what the sandbox/engine/backtester actually do."""
    import script_backtest
    import script_docs
    import script_examples
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    return {
        # Without the sentence written for a chat AI ("Your reply must be EXACTLY
        # one fenced code block"): on the docs tab it read as an instruction to the user.
        "contract": script_docs.CONTRACT_DOC.removeprefix(script_docs._PASTE_RULE),
        "fields": [
            # Not backtestable = live fills it in and no recording holds it: the
            # same list the warnings on saving and the guide use.
            {"name": n, "doc": d, "backtestable": n not in script_backtest.LIVE_ONLY,
             "recordedOnly": n in script_backtest.RECORDED_ONLY}
            for n, d in script_docs.FIELD_DOCS.items()
        ],
        "builtins": sorted(
            k for k in script_sandbox.SAFE_BUILTINS
            if k not in ("True", "False", "None")
        ),
        "rails": {
            "maxEntryCents": int(cfg.get("script_max_entry_cents") or 97),
            "maxContracts": int(cfg.get("script_max_contracts") or 20),
            "maxOpen": int(cfg.get("script_max_open") or 2),
            "dailyLossUsd": float(cfg.get("script_daily_loss_usd") or 25.0),
            "defaultOrderSize": int(cfg.get("crypto15m_order_size") or 1),
        },
        "examples": script_examples.EXAMPLES,
    }


# ── Manual terminal ─────────────────────────────────────────────────────────
# Note what these handlers accept: a ticker, a column name, an interval, a
# ticket. Never a URL, never a host. terminal.py picks the endpoint from
# kalshi_api's hardcoded bases, so there is no request for a validator to get
# wrong. Every money path re-checks its rails here rather than trusting the
# preview the renderer already saw.


async def _h_terminal_discover(p: dict) -> dict:
    return await terminal.discover(
        str((p or {}).get("column") or "trending"),
        limit=int((p or {}).get("limit") or 60),
        refresh=bool((p or {}).get("refresh")),
        watchlist=[str(t) for t in ((p or {}).get("watchlist") or []) if t],
        filters=(p or {}).get("filters") or None,
    )


async def _h_terminal_search(p: dict) -> dict:
    return await terminal.search(
        str((p or {}).get("query") or ""), limit=int((p or {}).get("limit") or 60),
    )


async def _h_terminal_market(p: dict) -> dict:
    return await terminal.market_detail(
        str((p or {}).get("ticker") or ""), authed=STATE.auth_ok,
    )


async def _h_terminal_book(p: dict) -> dict:
    return await terminal.book(str((p or {}).get("ticker") or ""))


async def _h_terminal_candles(p: dict) -> dict:
    return await terminal.candles(
        str((p or {}).get("ticker") or ""),
        interval_min=int((p or {}).get("intervalMin") or 1),
        lookback_min=int((p or {}).get("lookbackMin") or 240),
    )


async def _h_terminal_tape(p: dict) -> dict:
    return await terminal.tape(
        str((p or {}).get("ticker") or ""), limit=int((p or {}).get("limit") or 50),
    )


async def _h_terminal_portfolio(_p: dict) -> dict:
    return await terminal.portfolio(STATE.auth_ok)


async def _h_terminal_orders(p: dict) -> dict:
    return await terminal.resting_orders(
        STATE.auth_ok, ticker=str((p or {}).get("ticker") or ""),
    )


async def _h_terminal_history(p: dict) -> dict:
    return await asyncio.to_thread(
        terminal.manual_history, int((p or {}).get("limit") or 300),
    )


async def _h_terminal_rules(p: dict) -> dict:
    return await asyncio.to_thread(
        terminal.list_rules, int((p or {}).get("limit") or 300),
    )


async def _h_terminal_rule_create(p: dict) -> dict:
    ticker = str((p or {}).get("ticker") or "").strip().upper()
    market = None
    # 'missing' (Kalshi says no such market) refuses the rule; 'unreachable'
    # (we could not ask) does not — see create_rule.
    status = "unreachable"
    try:
        raw, status = await terminal._public_gate.run(
            kalshi_api.fetch_market_checked, ticker)
        market = terminal.market_row(raw) if raw else None
    except Exception as e:
        logger.debug(f"terminal rule: market read failed for {ticker}: {e}")
    return await asyncio.to_thread(
        terminal.create_rule, p or {}, market=market, market_status=status)


async def _h_terminal_rule_cancel(p: dict) -> dict:
    return await asyncio.to_thread(
        terminal.cancel_rule, int((p or {}).get("id") or 0),
    )


async def _h_terminal_micro(p: dict) -> dict:
    probe = (p or {}).get("probeCents")
    return await asyncio.to_thread(
        terminal.microstructure,
        str((p or {}).get("ticker") or ""),
        float(probe) if probe is not None else None,
    )


# ── Remote control ──────────────────────────────────────────────────────────


async def _remote_command(text: str, sender: str) -> str:
    """Every chat message that survives its transport's identity check lands
    here. Trading is gated on its own switch, separately from reading.

    Every command is logged, including the read-only ones. For a control
    surface that can spend money from a phone, "what did the phone ask for,
    and when" is exactly the record you want afterwards — and it is the only
    place that history exists, since the chat app's own history is on a device
    that may be the thing you are trying to explain."""
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    first = (text or "").strip().split()[:1]
    verb = (first[0] if first else "?")[:24]
    # The transport, never the id. `sender` is "discord:<user id>" or
    # "telegram:<chat id>", and this log is what Copy diagnostics pastes into a
    # support chat, which masks those same ids as (set) / (paired).
    via = str(sender or "").split(":", 1)[0] or "?"
    logger.info(f"[remote] {via} -> {verb}")
    try:
        reply = await remote.handle(
            text, sender, cfg=cfg, authed=STATE.auth_ok,
            trading_enabled=bool(cfg.get("remote_trading_enabled")),
        )
    except Exception as e:
        logger.warning(f"[remote] {via} {verb} FAILED: {e}")
        raise
    # A reply's first line is logged for the TRADING commands only: that line
    # is the record of what the phone did ("Sent.", "Rejected.", the quote).
    # For everything else the verb is the record. The first line of `balance`
    # is the cash balance and of `history` the realised P&L, and both went
    # into the log and from there into the diagnostics paste.
    if verb.lstrip("/").lower() in remote.TRADE_COMMANDS:
        head = (reply or "").strip().splitlines()[:1]
        logger.info(f"[remote] {via} {verb} ok — {(head[0] if head else '')[:80]}")
    else:
        logger.info(f"[remote] {via} {verb} ok")
    return reply


def _remote_set_telegram_chat(chat_id: str) -> None:
    """Persist the chat id the pairing handshake bound, so a restart does not
    ask the user to pair again."""
    STATE.cfg["remote_telegram_chat_id"] = str(chat_id)
    asyncio.create_task(emit_event("remote:paired", {"chatId": str(chat_id)}))


async def _sync_remote_bots() -> None:
    """Start/stop the bots to match the config. Called on every config change
    and periodically, so flipping a switch in the app takes effect without a
    restart."""
    cfg = merge_with_defaults(dict(STATE.cfg or {}))

    # Liveness alone is NOT enough to decide nothing needs doing. `start()`
    # returns early when a task is already running, so it never re-assigns the
    # identity — and this used to skip calling it at all. Correcting a mistyped
    # Discord user id therefore did nothing: DMs from the OLD id kept executing
    # buy/sell/confirm while the new one was silently ignored, with the status
    # panel reporting the new value from config and no way to see the live one.
    # The same path meant a ROTATED bot token was never applied to a running
    # bot, while the toast said "token saved". Compare against what the bot is
    # actually running with, and restart it when they differ.
    want_d = bool(cfg.get("remote_discord_enabled"))
    token_d = kalshi_auth.read_secret("discord_bot_token") or ""
    uid = str(cfg.get("remote_discord_user_id") or "")
    if want_d and token_d and uid:
        live_d = bool(remote_discord.BOT.task and not remote_discord.BOT.task.done())
        stale_d = live_d and (
            remote_discord.BOT.user_id != uid or remote_discord.BOT.token != token_d)
        if stale_d:
            logger.info("[remote] discord identity/token changed — restarting bot")
            await remote_discord.BOT.stop()
        if stale_d or not live_d:
            remote_discord.BOT.start(token_d, uid, _remote_command)
    elif remote_discord.BOT.task:
        await remote_discord.BOT.stop()

    want_t = bool(cfg.get("remote_telegram_enabled"))
    token_t = kalshi_auth.read_secret("telegram_bot_token") or ""
    if want_t and token_t:
        # Telegram's chat id is assigned inside the running bot by the pairing
        # handshake, so only the TOKEN can go stale here.
        if (remote_telegram.BOT.task and not remote_telegram.BOT.task.done()
                and remote_telegram.BOT.token != token_t):
            logger.info("[remote] telegram token changed — restarting bot")
            await remote_telegram.BOT.stop()
        if not (remote_telegram.BOT.task and not remote_telegram.BOT.task.done()):
            remote_telegram.BOT.start(
                token_t, str(cfg.get("remote_telegram_chat_id") or ""),
                _remote_command, remote.check_pair_code,
                _remote_set_telegram_chat)
    elif remote_telegram.BOT.task:
        await remote_telegram.BOT.stop()


async def _remote_push(text: str) -> None:
    """Send an alert to whichever bots are live. Best effort: a chat outage
    must never affect trading."""
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    if not cfg.get("remote_alerts_enabled"):
        return
    for bot in (remote_discord.BOT, remote_telegram.BOT):
        try:
            if bot.task and not bot.task.done():
                await bot.send(text)
        except Exception as e:
            logger.debug(f"remote push failed: {e}")


async def _rule_event(name: str, data: Any) -> None:
    """A standing instruction fired: tell the window AND the phone. The whole
    point of the remote is to hear about this when you are not at the desk.

    Called from inside the rules pass, between one rule and the next, so
    nothing here may wait on the network or raise.
      * The phone push is NOT awaited. It was, and the pass is serial: with
        two stops firing together, the second one's sell order waited behind
        the first one's message for as long as Telegram or Discord took to
        time out (35 s and 15 s) while the price kept moving.
      * A stop that triggered and could not sell stays armed and comes back
        every pass (3 s). It is told once per rule per change of reason, to
        the window and the phone alike, not 1,200 times an hour."""
    try:
        if not remote.rule_event_is_news(data or {}):
            return
    except Exception as e:
        logger.debug(f"rule event dedupe failed, sending it: {e}")
    await emit_event(name, data)
    try:
        text = remote.format_rule_event(data or {}, kalshi_auth.get_env())
    except Exception as e:
        logger.debug(f"remote rule push failed: {e}")
        return
    _fire_and_forget(_remote_push(text))


# —— AI market analysis ────────────────────────────────────────
# The renderer sends a TICKER and nothing else. It does not send the market
# payload it already has on screen, and it cannot send prompt text: the whole
# prompt is built here, from a detail this process fetched itself. That is the
# same shape as every other terminal handler (invariant 3) and it means no
# renderer path can steer what the model is asked.

async def _h_ai_status(_p: dict) -> dict:
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    return await asyncio.to_thread(ai_analyst.status, cfg)


async def _h_ai_set_key(p: dict) -> dict:
    provider = str((p or {}).get("provider") or "")
    # Only the providers that HAVE a key. A local provider takes none, and a
    # key "saved" for one would be a secret sitting in the store for nothing.
    if provider not in ai_analyst.SECRET_NAMES:
        raise ValueError("provider must be one of " + ", ".join(ai_analyst.SECRET_NAMES))
    key = str((p or {}).get("key") or "").strip()
    has = await asyncio.to_thread(ai_analyst.save_key, provider, key)
    # Never the key itself, only that one was set or cleared.
    logger.info(f"[ai] {provider} API key {'saved' if key else 'cleared'}")
    return {"ok": True, "provider": provider, "hasKey": has}


async def _h_ai_check_provider(p: dict) -> dict:
    """Settings' "Test connection". The renderer names a provider id; the
    host, the key and the endpoint are all chosen here. Free endpoints only
    (model listings), so pressing it never bills the user."""
    provider = str((p or {}).get("provider") or "").strip().lower()
    if provider not in ai_analyst.PROVIDERS:
        raise ValueError("unknown AI provider")
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    res = await asyncio.to_thread(ai_analyst.check_provider, provider, cfg)
    logger.info(f"[ai] connection check {provider}: {'ok' if res.get('ok') else 'failed'}")
    return res


async def _h_ai_analyze(p: dict) -> dict:
    ticker = str((p or {}).get("ticker") or "").strip()
    if not ticker:
        raise ValueError("ticker required")
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    # `authed` is keyword-only and was missing here, so every click on
    # Analyse raised TypeError before reaching the provider.
    detail = await terminal.market_detail(ticker, authed=STATE.auth_ok)
    try:
        # Blocking SDK call with a 180s ceiling — web search turns one
        # analysis into several round trips. Off the loop, or the whole
        # backend (quotes, rules, the 15m cadence) stalls behind it.
        analysis = await asyncio.to_thread(ai_analyst.analyze, detail, cfg)
    except ai_analyst.AiError as e:
        # Already written for a human. Returned rather than raised so the
        # panel renders "set your key in Settings" as a state, not a crash.
        return {"ok": False, "error": str(e)}
    except Exception as e:
        logger.warning(f"[ai] analysis failed for {ticker}: {type(e).__name__}: {e}")
        return {"ok": False, "error": f"The analysis failed: {type(e).__name__}."}
    # Into the forecast ledger, against the mid the model was shown. A
    # declined fair value (None) is not a forecast and is not recorded —
    # scoring it as 50c would put a number in the model's mouth.
    fair = analysis.get("fairValueCents")
    # Not for a market that is already closed or decided. The agent path
    # refuses those (mcp_server._record_forecast) and this one did not, so a
    # panel forecast made after the outcome was knowable was scored as if it
    # had been a prediction. The analysis is still shown; it is just not put
    # on the record.
    m_status = str((detail.get("market") or {}).get("status") or "").lower()
    if fair is not None and m_status not in mcp_server._DEAD_STATUSES:
        try:
            fid = forecast_ledger.record(
                ticker=ticker, prob_yes=float(fair) / 100.0, source="panel",
                model=str(analysis.get("model") or ""),
                market=detail.get("market") or {},
                rationale=str(analysis.get("summary") or ""),
                env=DATA_ENV,   # argued against production's book in either mode
            )
            analysis["forecastId"] = fid
        except Exception as e:
            logger.warning(f"[ai] could not record forecast for {ticker}: {e}")
    return {"ok": True, "analysis": analysis}


# ── Forecast scoreboard + AI agents (MCP) ───────────────────────────────────

async def _h_ai_scoreboard(_p: dict) -> dict:
    return await asyncio.to_thread(forecast_ledger.scoreboard)


async def _h_mcp_status(_p: dict) -> dict:
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    st = await asyncio.to_thread(mcp_server.status, cfg)
    mode = mcp_server.trade_mode(cfg)
    st["lossToday"] = None
    if mode != "off":
        try:
            st["lossToday"] = await mcp_server.day_loss(mode)
        except Exception as e:
            logger.debug(f"mcp loss-today read failed: {e}")
    return st


async def _h_mcp_seen(p: dict) -> dict:
    """Which agent clients connected or called this session — memory only.
    Onboarding asks this instead of mcpStatus, which runs the agent day-loss
    check and so can fetch Kalshi marks when trade mode is on. `start`: try the
    server again first, for a port that was taken and may be free now."""
    if p.get("start"):
        await mcp_server.sync(merge_with_defaults(dict(STATE.cfg or {})))
    return mcp_server.seen()


async def _h_autopilot_status(_p: dict) -> dict:
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    st = await asyncio.to_thread(autopilot.status, cfg)
    st["runs"] = await asyncio.to_thread(autopilot.runs, 30)
    return st


async def _h_autopilot_run_now(_p: dict) -> dict:
    """A run on the user's click. Started in the background: the renderer
    gets an answer now and watches the run on the status poll."""
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    if autopilot.STATE.running:
        return {"ok": False, "message": "Autopilot is already running."}
    why = autopilot.blocked_reason(cfg)
    if not why:
        # A model that cannot call tools is refused HERE, so the click gets
        # the reason rather than "run started" followed by a silent failure.
        why = await asyncio.to_thread(autopilot.tool_refusal, cfg)
    if why:
        return {"ok": False, "message": why}
    t = asyncio.create_task(autopilot.run_once(cfg, "manual"))
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)
    return {"ok": True, "message": "Autopilot run started."}


async def _h_mcp_decide(p: dict) -> dict:
    """The user's answer to a live agent order waiting for approval. The
    renderer only names the row and yes/no; the order itself is the one the
    backend recorded, re-vetted here before anything is sent."""
    try:
        rid = int((p or {}).get("id"))
    except (TypeError, ValueError):
        raise ValueError("id required")
    return await mcp_server.decide(rid, bool((p or {}).get("approve")), via="app")


def _mcp_agent_param(p: dict, cfg: dict) -> dict:
    """The named agent a token request is for. Unknown is refused, never
    defaulted: copying Default's token when the user clicked "Connect" on
    Sports Sam would wire their client up as the wrong trader."""
    aid = str((p or {}).get("agentId") or "").strip().lower()
    agent = mcp_agents.get(cfg, aid) if mcp_agents.valid_id(aid) else None
    if agent is None:
        raise ValueError("No such agent. Refresh the AI Agents page.")
    return agent


async def _h_mcp_rotate_token(p: dict) -> dict:
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    agent = _mcp_agent_param(p, cfg)
    await asyncio.to_thread(mcp_server.rotate_token, agent["id"])
    logger.info(f"[mcp] token rotated for agent {agent['id']} — every client "
                f"configured as it must be updated")
    return {"ok": True}


async def _h_mcp_client_config(p: dict) -> dict:
    """The snippet WITH the token. Electron main calls this and puts the text
    on the clipboard; it is never forwarded to the renderer."""
    client = str((p or {}).get("client") or "")
    if client not in mcp_server.CLIENTS:
        raise ValueError(f"client must be one of {', '.join(mcp_server.CLIENTS)}")
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    agent = _mcp_agent_param(p, cfg)
    token = await asyncio.to_thread(mcp_server.get_token, True, agent["id"])
    return {"client": client,
            "text": mcp_server.client_config(client, int(cfg["mcp_port"]), token, agent,
                                             form="file" if (p or {}).get("form") == "file" else "")}


async def _h_mcp_http_snippet(p: dict) -> dict:
    """curl + Python examples for the HTTP API, WITH the token. Same rule as
    mcpClientConfig: only Electron main calls this, and it goes straight to
    the clipboard — the renderer never sees the text."""
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    agent = _mcp_agent_param(p, cfg)
    token = await asyncio.to_thread(mcp_server.get_token, True, agent["id"])
    return {"text": mcp_server.http_snippet(int(cfg["mcp_port"]), token)}


# ── Connection health ───────────────────────────────────────────────────────
# One list of every connection with a fix for each broken one. `deep` is set
# only by the "Run checks" click: it is the only path here that touches the
# network (a signed Kalshi read, the AI provider's free key check, a loopback
# call to our own HTTP API). The panel's open-time run is local state only.

async def _health_kalshi(deep: bool) -> dict:
    env = kalshi_auth.get_env()
    present = kalshi_auth.credentials_present()
    if not (deep and present):
        return health.check_kalshi(env, present, STATE.auth_ok)
    try:
        # The SAME test the API Keys page runs, so a green row here means what
        # a green "Test" there means.
        await _h_testCredentials({})
    except Exception as e:
        return health.check_kalshi(env, True, STATE.auth_ok, probed=True,
                                   probe_ok=False, probe_error=e)
    return health.check_kalshi(env, True, STATE.auth_ok, probed=True, probe_ok=True)


async def _health_ai(deep: bool, cfg: dict) -> list:
    # Guarded: check_provider ({ok, message, models?}, free model-listing
    # endpoints only) arrives with the multi-provider work. Until it exists the
    # row says "configured" and nothing touches the network. Even on a deep
    # run only the ACTIVE provider is probed (see below).
    check = getattr(ai_analyst, "check_provider", None)
    can_probe = callable(check)
    # Normalised the way the Analyse call normalises it, so "the active
    # provider" here is the one a click would actually use.
    active = ai_analyst._norm_provider(cfg.get("ai_provider"))
    out = []
    for prov in ai_analyst.PROVIDERS:
        try:
            local = not ai_analyst.needs_key(prov)
        except Exception:
            local = False
        # A local provider has no key, so "has a key" can't be the gate for it.
        # Only the active one gets a row: an idle Ollama/LM Studio row per
        # check is noise, and probing a server the user never chose is pointless.
        if local and prov != active:
            continue
        try:
            has = True if local else bool(ai_analyst.has_key(prov))
        except Exception:
            has = False
        if not (deep and has and can_probe):
            # A missing key only needs attention when something is waiting
            # on it: Autopilot switched on with this provider. Otherwise the
            # default-selected provider of a user who never set up AI read
            # as a yellow problem in a panel about connections.
            needed = prov == active and bool(cfg.get("autopilot_enabled"))
            out.append(health.check_ai(prov, active=prov == active, has_key=has,
                                       can_probe=can_probe, local=local, needed=needed))
            continue
        if prov != active:
            # Only the provider selected in Settings is contacted. Run checks
            # used to send EVERY saved cloud key to its vendor, while the
            # Privacy page says only the selected one is ever contacted.
            out.append(health.check_ai(prov, active=False, has_key=True,
                                       can_probe=True, local=local, idle=True))
            continue
        try:
            import inspect
            # With cfg, so the check tests the user's provider AND model.
            # Without it check_provider fell back to the default model, and
            # an Ollama user with qwen3 pulled got a red "llama3.1 isn't
            # pulled" row and a fix telling them to paste a key.
            if inspect.iscoroutinefunction(check):
                res = await asyncio.wait_for(check(prov, cfg), 30.0)
            else:
                res = await asyncio.wait_for(asyncio.to_thread(check, prov, cfg), 30.0)
            out.append(health.check_ai(prov, active=prov == active, has_key=True,
                                       can_probe=True, probed=True, local=local,
                                       probe=res if isinstance(res, dict) else {}))
        except Exception as e:
            out.append(health.check_ai(prov, active=prov == active, has_key=True,
                                       can_probe=True, probed=True, probe_error=e,
                                       local=local))
    return out


async def _health_agents(deep: bool, cfg: dict) -> list:
    st = await asyncio.to_thread(mcp_server.status, cfg)
    rows = [health.check_mcp(st)]
    probe = None
    if deep and st.get("enabled") and st.get("httpEnabled") and st.get("running"):
        # Probe as an agent the listener will actually accept: Default if it
        # is on, else the first switched-on agent that has a token. A probe
        # with a switched-off agent's token would report the API as broken.
        token = None
        for a in mcp_agents.agents(cfg):
            if a.get("enabled", True):
                token = await asyncio.to_thread(mcp_server.get_token, False, a["id"])
                if token:
                    break
        probe = (await health.probe_http(int(st["port"]), token) if token
                 else {"ok": False, "status": 401, "error": "no token"})
    rows.append(health.check_http(st, probed=probe is not None, probe=probe))
    return rows


def _health_local(cfg: dict) -> list:
    rows = [health.check_autopilot(autopilot.status(cfg))]
    for which, bot, paired in (
            ("discord", remote_discord.BOT, bool(cfg.get("remote_discord_user_id"))),
            ("telegram", remote_telegram.BOT,
             bool(cfg.get("remote_telegram_chat_id") or remote_telegram.BOT.chat_id))):
        rows.append(health.check_remote(
            which, enabled=bool(cfg.get(f"remote_{which}_enabled")),
            has_token=kalshi_auth.has_secret(f"{which}_bot_token"),
            paired=paired, bot=bot.status()))
    try:
        stats = kalshi_ws.stats()
    except Exception:
        stats = None
    rows.append(health.check_ws(stats, authed=STATE.auth_ok))
    return rows


async def _h_health_check(p: dict) -> dict:
    deep = (p or {}).get("deep") is True
    cfg = merge_with_defaults(dict(STATE.cfg or {}))

    async def _guard(label: str, coro) -> list:
        # One broken check must not blank the panel: it becomes its own row.
        try:
            r = await coro
            return r if isinstance(r, list) else [r]
        except Exception as e:
            logger.warning(f"[health] {label} check failed: {type(e).__name__}: {e}")
            return [health.row(label.lower().replace(" ", "-"), label, health.FAIL,
                               f"The check itself failed: {type(e).__name__}.",
                               "Copy diagnostics from Settings, Privacy & logs, if this persists.")]

    async def _local() -> list:
        return await asyncio.to_thread(_health_local, cfg)

    parts = await asyncio.gather(
        _guard("Kalshi", _health_kalshi(deep)),
        _guard("AI providers", _health_ai(deep, cfg)),
        _guard("AI agents", _health_agents(deep, cfg)),
        _guard("Local services", _local()),
    )
    rows = [r for part in parts for r in part]
    if deep:
        bad = [r["id"] for r in rows if r["status"] in (health.FAIL, health.WARN)]
        logger.info(f"[health] checks run: {len(rows)} rows, attention: {bad or 'none'}")
    return {"checkedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "deep": deep, "rows": rows}


async def _h_mcp_activity(p: dict) -> dict:
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    limit = max(1, min(int((p or {}).get("limit") or 100), 500))
    rows = await asyncio.to_thread(mcp_server.activity, limit)
    tickers = await asyncio.to_thread(paper_book.open_tickers, None, agents_only=True)
    marks: dict = {}
    if tickers:
        try:
            found = await terminal._public_gate.run(
                kalshi_api.fetch_markets_by_tickers, tickers) or {}
            marks = {t: terminal.market_row(m) for t, m in found.items()}
        except Exception as e:
            logger.debug(f"paper marks failed: {e}")
    paper = await asyncio.to_thread(
        paper_book.portfolio, float(cfg["paper_bankroll_usd"]), marks)
    # Each named agent's paper record, marked with the SAME marks — no extra
    # Kalshi read. Deleted agents that still have fills are included: their
    # record is history, not something to hide.
    ids = {a["id"] for a in mcp_agents.agents(cfg)}
    ids |= set(await asyncio.to_thread(paper_book.agent_ids))
    by_agent = {aid: await asyncio.to_thread(paper_book.agent_summary, aid, marks)
                for aid in sorted(ids)}
    acts = await asyncio.to_thread(mcp_workbench.actions, limit)
    return {"orders": rows, "paper": paper, "paperByAgent": by_agent, "actions": acts}


async def _h_paper_status(_p: dict) -> dict:
    """The paper account at a glance: mode, bankroll, cash, open orders.
    Local only — no network."""
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    bal = await paper_exchange.balance()
    with db.get_db() as conn:
        resting = conn.execute(
            "SELECT COUNT(*) FROM paper_orders WHERE status='resting'").fetchone()[0]
    return {
        "accountMode": cfg.get("account_mode"),
        "bankrollUsd": round(paper_exchange.bankroll(), 2),
        # What the next Reset starts from (the setting), when it differs.
        "nextBankrollUsd": round(float(cfg.get("paper_bankroll_usd") or 0.0), 2),
        "cashUsd": round(int(bal["balance"]) / 100.0, 2),
        "restingOrders": int(resting or 0),
        "hasKalshiKey": kalshi_auth.credentials_present(),
        "liveData": _paper_live_data(cfg),
    }


def _paper_live_data(cfg: dict) -> dict:
    """"Live Kalshi data in Paper" as the screen shows it: the switch, whether
    the data connection is up, and whether the settlement index is arriving
    on it. Local only."""
    try:
        st = kalshi_ws.stats()
    except Exception:
        st = {}
    paper = kalshi_auth.is_paper()
    up = bool(st.get("connected")) and (not paper or bool(st.get("dataOnly")))
    return {"on": cfg.get("paper_live_data") is True,
            "available": bool(st.get("enabled")),
            "connected": up,
            "index": up and bool(cf_ws.fresh_spots()),
            "books": int(st.get("books") or 0) if up else 0}


async def _h_paper_reset(_p: dict) -> dict:
    """Start the paper account over at the bankroll. Confirmed in the app
    before it is sent; touches nothing live."""
    removed = await paper_exchange.reset_account()
    # The paper scope's daily-risk breach streak belonged to the old book.
    for k in [k for k in trader._day_risk_breach if k and k[0] == db.PAPER_ENV]:
        trader._day_risk_breach.pop(k, None)
    if kalshi_auth.is_paper():
        # The run that measured the old book is gone with it; open a fresh
        # one on the bankroll so session P&L starts from zero.
        STATE.active_run_id = 0
        try:
            cents, _ = await trader.refresh_balance(STATE.cfg, force=True)
            await _start_run_if_balance_known(kalshi_auth.get_env(), cents)
        except Exception as e:
            logger.warning(f"paper reset: could not open a new run: {e}")
    await emit_event("data:reset", {"summary": removed, "scope": "paper"})
    try:
        await emit_event("account:update", await _build_account_snapshot())
    except Exception:
        pass
    return {"ok": True, "removed": removed}


async def _h_mcp_paper_reset(p: dict) -> dict:
    # One paper book: resetting the agents' paper is resetting the account.
    return await _h_paper_reset(p)


async def _h_mcp_agent_close_paper(p: dict) -> dict:
    """The user closing one agent's PAPER positions at the bid — the only
    way out for a deleted or switched-off agent's, which nothing it can call
    will sell. The app's own button; never in _MCP_RPC_ALLOWED, so no agent
    reaches it. Touches the paper book only."""
    return await mcp_server.close_agent_paper((p or {}).get("agentId"))


async def _mcp_submit(req: dict, scope: Optional[str] = None) -> dict:
    # The SAME wrapper the desktop ticket uses: pause gate, fill wake-up, log.
    # `scope` is the account mode the agent's order was decided (or queued
    # for approval) in; terminal.submit refuses it in any other. Without it
    # an approval clicked as the app flipped to Paper went out on paper, was
    # recorded as a LIVE agent fill, and later authorised the agent to sell
    # the user's real contracts.
    return await _h_terminal_submit(req, scope=scope)


async def _mcp_cancel(order_id: str, ticker: Optional[str] = None) -> dict:
    # The ticker, when the agent tool already has it, routes the cancel to the
    # order's shard without walking every resting order again per order.
    return await _h_terminal_cancel({"orderId": order_id, "ticker": ticker})


async def _mcp_rpc(method: str, params: dict) -> Any:
    # Only the read/backtest/script handlers the workbench names; this is not
    # a general door into _HANDLERS (no setConfig, no credentials, no submit).
    if method not in _MCP_RPC_ALLOWED:
        raise ValueError(f"{method} is not available to agents")
    return await _HANDLERS[method](params or {})


_MCP_RPC_ALLOWED = frozenset({
    "collectionStats", "c15Backtest", "mainBacktest", "terminalHistory",
    "c15History", "scriptContextPack", "scriptValidate", "scriptBacktest",
    "scriptSave", "scriptSetEnabled", "tradingStatus",
    # get_crypto_markets: the live 15m snapshot a script reads, read-only.
    "crypto15m",
    # get_cross_venue: the Terminal's own read-only Polymarket comparison, so
    # an agent sees the matcher's confidence rules, not a looser copy of them.
    "crossVenue",
})


async def _sync_mcp() -> None:
    await mcp_server.sync(merge_with_defaults(dict(STATE.cfg or {})))


# The agent ids in the last config MAIN sent (None until the first one). A
# token file is deleted only for an agent that was in that config and is gone
# from the next — see mcp_server.deleted_agents for why never "everything not
# in the current list".
_MAIN_AGENT_IDS: list = [None]


def _names_agents(raw_cfg: Any) -> Optional[set]:
    """The agent ids a config main sent lists, or None if it lists none (an
    old settings file): that config knows nothing about the user's agents."""
    if not isinstance(raw_cfg, dict):
        return None
    lst = raw_cfg.get("mcpAgents", raw_cfg.get("mcp_agents"))
    if not isinstance(lst, list) or not lst:
        return None
    return {str(a.get("id") or "").strip().lower() for a in lst if isinstance(a, dict)}


def _prune_deleted_agent_tokens(raw_cfg: Any, prune: bool = True) -> None:
    """`prune` False only moves the baseline. setConfig passes it from main's
    `pruneAgentTokens` flag, which main sets when the USER removed agents —
    never on a Settings reset or a profile replace. "Reset all trading
    settings" sent a Default-only list, and pruning against it deleted every
    named agent's token: their clients stopped working and could not be
    brought back by restoring the settings. The baseline still moves, so a
    later real deletion is measured from the config in force, not from
    before the reset."""
    after = _names_agents(raw_cfg)
    gone = mcp_server.deleted_agents(_MAIN_AGENT_IDS[0], after) if prune else set()
    if after is not None:
        _MAIN_AGENT_IDS[0] = after
    if gone:
        removed = mcp_server.delete_tokens(gone)
        logger.info(f"[mcp] removed the tokens of {len(removed)} deleted agent(s)")


async def _h_remote_status(_p: dict) -> dict:
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    return {
        "discord": {
            **remote_discord.BOT.status(),
            "enabled": bool(cfg.get("remote_discord_enabled")),
            "hasToken": kalshi_auth.has_secret("discord_bot_token"),
            "userId": str(cfg.get("remote_discord_user_id") or ""),
        },
        "telegram": {
            **remote_telegram.BOT.status(),
            "enabled": bool(cfg.get("remote_telegram_enabled")),
            "hasToken": kalshi_auth.has_secret("telegram_bot_token"),
            "chatId": str(cfg.get("remote_telegram_chat_id") or ""),
            "pairCode": remote.pair_code_valid(),
        },
        "tradingEnabled": bool(cfg.get("remote_trading_enabled")),
        "alertsEnabled": bool(cfg.get("remote_alerts_enabled")),
    }


async def _h_remote_set_token(p: dict) -> dict:
    which = str((p or {}).get("which") or "")
    token = str((p or {}).get("token") or "").strip()
    if which not in ("discord", "telegram"):
        raise ValueError("which must be discord or telegram")
    name = f"{which}_bot_token"
    if token:
        kalshi_auth.save_secret(name, token)
    else:
        kalshi_auth.clear_secret(name)
    # The scrubber redacts known secrets by literal value; a token it has never
    # been told about is only covered by the shape rules.
    try:
        import logscrub
        logscrub.refresh_known_secrets()
    except Exception:
        pass
    logger.info(f"[remote] {which} bot token {'saved' if token else 'cleared'}")
    await _sync_remote_bots()
    return {"ok": True, "hasToken": kalshi_auth.has_secret(name)}


async def _h_remote_pair_code(_p: dict) -> dict:
    return {"code": remote.new_pair_code(), "ttlSec": int(remote.PAIR_CODE_TTL)}


async def _h_remote_unpair(p: dict) -> dict:
    which = str((p or {}).get("which") or "")
    if which == "telegram":
        STATE.cfg["remote_telegram_chat_id"] = ""
        remote_telegram.BOT.chat_id = ""
        await remote_telegram.BOT.stop()
    elif which == "discord":
        STATE.cfg["remote_discord_user_id"] = ""
        await remote_discord.BOT.stop()
    await _sync_remote_bots()
    return {"ok": True}


async def _h_remote_test(_p: dict) -> dict:
    """Prove the round trip end to end, from the app, before trusting it."""
    sent = []
    for name, bot in (("discord", remote_discord.BOT),
                      ("telegram", remote_telegram.BOT)):
        if bot.task and not bot.task.done():
            ok = await bot.send(
                "Test message from Krypt Terminal. If you can read this, the "
                "link works — send 'help' for what it can do.")
            sent.append({"which": name, "ok": bool(ok),
                         "error": bot.last_error if not ok else None})
    return {"sent": sent}


async def _h_crossvenue(p: dict) -> dict:
    """The same question, priced on Polymarket.

    Read-only: this app never sends an order to Polymarket. Pairing is done
    locally because Gamma's search parameter is silently ignored, and a pair is
    only priced when the matcher is confident — an unconfident candidate is
    shown as a candidate, with its reasons, for the user to judge."""
    import crossvenue
    import polymarket_public
    ticker = str((p or {}).get("ticker") or "").strip().upper()
    if not ticker:
        raise ValueError("no ticker")

    raw = await terminal._public_gate.run(kalshi_api.fetch_market, ticker)
    if not raw:
        raise RuntimeError(f"Kalshi has no market called {ticker}.")
    # The matcher reads the EVENT's title too: for a game it is the only place
    # the other team is named ("Chicago wins" / "Green Bay vs Chicago").
    # market_row knows it only once something in this process has read that
    # event, so an agent's first call on a market compared one word. One
    # public read when it is not known yet; without it the pair is merely
    # judged on less, as before.
    ev_ticker = str(raw.get("event_ticker") or "")
    ev_title = terminal._EVENT_TITLES.get(ev_ticker)
    if ev_ticker and not ev_title:
        try:
            ev = await terminal._public_gate.run(kalshi_api.fetch_event, ev_ticker, False)
            ev_title = str((ev or {}).get("title") or "").strip() or None
        except Exception as e:
            logger.info("crossVenue: could not read the event %s: %s", ev_ticker, e)
    krow = terminal._apply_live_quote(
        terminal.market_row(raw, ctx={"eventTitle": ev_title} if ev_title else None))

    try:
        sweep = await polymarket_public.sweep()
    except Exception as e:
        return {
            "ticker": ticker,
            "available": False,
            "geoblocked": polymarket_public.geoblocked(),
            "matches": [], "scanned": None,
            "note": str(e),
            "venueNote": crossvenue.VENUE_NOTE,
            "fetchedAt": terminal._now_iso(),
        }

    quoted = [m for m in sweep["markets"] if m["yesBid"] is not None]
    matches = await asyncio.to_thread(
        crossvenue.find_matches, krow, quoted, 4)
    out = []
    for m in matches:
        out.append({
            "confidence": m["confidence"],
            "confident": m["confident"],
            "reasons": m["reasons"],
            "market": m["market"],
            # Only priced when confident. A comparison against a pair we are
            # not sure of is the number that does the damage.
            "comparison": (crossvenue.compare(krow, m["market"])
                           if m["confident"] else None),
        })

    note = None
    if sweep.get("truncated"):
        note = (
            f"Searched the {len(sweep['markets']):,} most-traded open "
            f"Polymarket markets. A thinner market that is not in that slice "
            f"would not be found."
        )
    return {
        "ticker": ticker,
        "available": True,
        "geoblocked": polymarket_public.geoblocked(),
        "matches": out,
        "scanned": len(quoted),
        # How old the Polymarket side is. The Kalshi quote is read live on
        # every call, but the Polymarket sweep is cached for 90s and the panel
        # re-renders on a 30s poll — so a comparison could assert one side was
        # "currently" cheaper using a number up to ~2 minutes old, with no age
        # shown for either. sweep() already measures this; it was simply
        # dropped here.
        "polymarketAgeSec": sweep.get("ageSec"),
        "kalshiObservedAt": krow.get("observedAt"),
        "note": note,
        "venueNote": crossvenue.VENUE_NOTE,
        "fetchedAt": terminal._now_iso(),
    }


async def _h_terminal_hosts(_p: dict) -> dict:
    return await asyncio.to_thread(terminal.network_report)


async def _h_terminal_preview(p: dict) -> dict:
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    ticker = str((p or {}).get("ticker") or "").strip().upper()
    market = book = position = None
    try:
        raw = await terminal._public_gate.run(kalshi_api.fetch_market, ticker)
        market = terminal._apply_live_quote(terminal.market_row(raw)) if raw else None
    except Exception as e:
        logger.debug(f"terminal preview: market read failed for {ticker}: {e}")
    try:
        book = await terminal.book(ticker)
    except Exception as e:
        logger.debug(f"terminal preview: book read failed for {ticker}: {e}")
    if STATE.auth_ok:
        try:
            pf = await terminal.portfolio(True)
            position = next(
                (x for x in pf["positions"] if x["ticker"] == ticker), None)
        except Exception as e:
            logger.debug(f"terminal preview: portfolio read failed: {e}")
    ex_status = None
    try:
        ex_status = await terminal._public_gate.run(
            kalshi_api.fetch_exchange_status)
    except Exception as e:
        logger.debug(f"terminal preview: exchange status read failed: {e}")
    # This series' own fee, or the ticket quotes the general one for a market
    # that charges none, or a quarter of it on an order that waits.
    await kalshi_fees.learn(ticker)
    return terminal.preview(
        p or {}, cfg=cfg, authed=STATE.auth_ok, market=market,
        book_snapshot=book, position=position, exchange_status=ex_status,
    )


async def _h_shard_transfer(p: dict) -> dict:
    """Move collateral between exchange shards. Real money — the renderer
    confirms, but every rail is enforced in kalshi_api regardless."""
    if kalshi_auth.is_paper():
        return {"ok": False, "message": "Paper mode has one pool of money — "
                "there is nothing to move between exchanges."}
    if not STATE.auth_ok:
        return {"ok": False, "message": "No verified Kalshi credentials."}
    p = p or {}
    try:
        res = await kalshi_api.transfer_between_shards(
            amount_usd=p.get("amountUsd"),
            source_shard=p.get("fromShard"),
            destination_shard=p.get("toShard"),
        )
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    except Exception as e:
        logger.warning(f"shard transfer failed: {e}")
        return {"ok": False, "message": f"Kalshi refused the transfer: {kalshi_api.rejection_text(e)}"}
    # Audited like the automatic moves, but never counted against their cap.
    try:
        shard_rail.record(kalshi_auth.get_env(), int(p.get("fromShard")), int(p.get("toShard")),
                          float(p.get("amountUsd") or 0), "you", True)
    except Exception:
        pass

    # Re-read the balance immediately so the split the user sees is the one
    # that now exists — a cached one would invite them to move it twice.
    try:
        await trader.refresh_balance(merge_with_defaults(dict(STATE.cfg or {})),
                                     force=True)
    except Exception:
        pass
    return {
        "ok": True,
        "transferId": str((res or {}).get("transfer_id") or ""),
        "message": (
            f"Moved ${float(p.get('amountUsd') or 0):,.2f} to "
            f"{kalshi_api.shard_name(p.get('toShard'))}."
        ),
    }

async def _h_terminal_submit(p: dict, scope: Optional[str] = None) -> dict:
    """The desktop ticket's send, and every other manual-style order's.
    `scope` is never taken from the renderer's params (the ticket names the
    mode it expects as `expectMode`, which can only refuse): it comes from an
    in-process caller that decided the order in that scope."""
    if STATE.paused:
        return {
            "ok": False,
            "message": (
                "The backend is paused. Manual orders are gated the same way "
                "automated ones are."
            ),
            "orderId": None, "clientOrderId": "", "status": None,
            "filledContracts": None, "avgFillCents": None, "feesUsd": None,
            "reconciled": False,
        }
    cfg = merge_with_defaults(dict(STATE.cfg or {}))
    out = await terminal.submit(p or {}, cfg=cfg, authed=STATE.auth_ok, scope=scope)
    if out.get("ok"):
        # Wake the account/position pollers so the rest of the app reflects a
        # hand-placed order as fast as it reflects a bot-placed one.
        STATE.ws_fill_pending = True
        # A live fill moved Kalshi's cash, and the ledger already holds the new
        # position at cost — so until the next balance poll the snapshot paired
        # new contracts with the OLD cash. The real-key smoke test watched a 2c
        # buy read as "+$0.02" session P&L for ~15s before the fee loss showed.
        # Re-read the balance now (one signed call) and push the snapshot.
        if (out.get("filledContracts") or 0) > 0 and not kalshi_auth.is_paper():
            try:
                await trader.refresh_balance(STATE.cfg, force=True)
                await emit_event("account:update", await _build_account_snapshot())
            except Exception as e:
                logger.debug(f"post-fill balance refresh failed: {e}")
        logger.info(
            f"[terminal] manual order {out.get('orderId')} "
            f"{(p or {}).get('action')} {(p or {}).get('count')} "
            f"{(p or {}).get('side')} {(p or {}).get('ticker')} "
            f"@ {(p or {}).get('priceCents')}c — {out.get('message')}"
        )
    return out


async def _h_terminal_cancel(p: dict) -> dict:
    # terminal.cancel shape-checks the ticker; a bad one is just looked up.
    out = await terminal.cancel(str((p or {}).get("orderId") or ""), authed=STATE.auth_ok,
                                ticker=(p or {}).get("ticker") or None)
    if out.get("ok"):
        logger.info(f"[terminal] manual cancel {out.get('orderId')}")
    return out


_HANDLERS = {
    "ping": _h_ping,
    "terminalDiscover": _h_terminal_discover,
    "terminalSearch": _h_terminal_search,
    "terminalMarket": _h_terminal_market,
    "terminalBook": _h_terminal_book,
    "terminalCandles": _h_terminal_candles,
    "terminalTape": _h_terminal_tape,
    "terminalPortfolio": _h_terminal_portfolio,
    "terminalOrders": _h_terminal_orders,
    "terminalHistory": _h_terminal_history,
    "terminalRules": _h_terminal_rules,
    "terminalRuleCreate": _h_terminal_rule_create,
    "terminalRuleCancel": _h_terminal_rule_cancel,
    "terminalMicro": _h_terminal_micro,
    "terminalHosts": _h_terminal_hosts,
    "crossVenue": _h_crossvenue,
    "aiStatus": _h_ai_status,
    "aiSetKey": _h_ai_set_key,
    "aiCheckProvider": _h_ai_check_provider,
    "aiAnalyze": _h_ai_analyze,
    "aiScoreboard": _h_ai_scoreboard,
    "mcpStatus": _h_mcp_status,
    "mcpSeen": _h_mcp_seen,
    "mcpRotateToken": _h_mcp_rotate_token,
    "mcpClientConfig": _h_mcp_client_config,
    "mcpHttpSnippet": _h_mcp_http_snippet,
    "healthCheck": _h_health_check,
    "mcpActivity": _h_mcp_activity,
    "mcpPaperReset": _h_mcp_paper_reset,
    "mcp_agent_close_paper": _h_mcp_agent_close_paper,
    "paperStatus": _h_paper_status,
    "paperReset": _h_paper_reset,
    "mcpDecide": _h_mcp_decide,
    "autopilotStatus": _h_autopilot_status,
    "autopilotRunNow": _h_autopilot_run_now,
    "remoteStatus": _h_remote_status,
    "remoteSetToken": _h_remote_set_token,
    "remotePairCode": _h_remote_pair_code,
    "remoteUnpair": _h_remote_unpair,
    "remoteTest": _h_remote_test,
    "terminalPreview": _h_terminal_preview,
    "terminalSubmit": _h_terminal_submit,
    "shardTransfer": _h_shard_transfer,
    "terminalCancel": _h_terminal_cancel,
    "crypto15m": _h_crypto15m,
    "crypto15mStatus": _h_crypto15mStatus,
    "tradingStatus": _h_trading_status,
    "c15Backtest": _h_c15_backtest,
    "realityCheck": _h_reality_check,
    "historyStatus": _h_history_status,
    "historyStart": _h_history_start,
    "historyStop": _h_history_stop,
    "orderSpeed": _h_order_speed,
    "orderSpeedTest": _h_order_speed_test,
    "mainBacktest": _h_main_backtest,
    "scriptsList": _h_scripts_list,
    "brainList": _h_brain_list,
    "brainSave": _h_brain_save,
    "brainDelete": _h_brain_delete,
    "brainPin": _h_brain_pin,
    "scriptSave": _h_script_save,
    "scriptDelete": _h_script_delete,
    "scriptSetEnabled": _h_script_set_enabled,
    "scriptSetTrusted": _h_script_set_trusted,
    "scriptValidate": _h_script_validate,
    "scriptBacktest": _h_script_backtest,
    "scriptContextPack": _h_script_context_pack,
    "scriptApiDocs": _h_script_api_docs,
    "collectionStats": _h_collection_stats,
    "edgeHealth": _h_edge_health,
    "perpsStatus": _h_perps_status,
    "perpsFarmFlatten": _h_perps_farm_flatten,
    "perpsMarkets": _h_perps_markets,
    "perpsRisk": _h_perps_risk,
    "c15History": _h_c15_history,
    "turbineLibrary": _h_turbine_library,
    "coinOptimize": _h_coin_optimize,
    "exportResearch": _h_export_research,
    "kalshiMarketUrl": _h_kalshiMarketUrl,
    "setConfig": _h_setConfig,
    "setCredentials": _h_setCredentials,
    "clearCredentials": _h_clearCredentials,
    "credentialStatus": _h_credentialStatus,
    "testCredentials": _h_testCredentials,
    "verifyCredentials": _h_verifyCredentials,
    "account": _h_account,
    "pnlSeries": _h_pnlSeries,
    "positions": _h_positions,
    "signals": _h_signals,
    "scannerStats": _h_scannerStats,
    "cancelAllOpen": _h_cancelAllOpen,
    "flatten": _h_flatten,
    "runOnce": _h_runOnce,
    "pause": _h_pause,
    "shutdown": _h_shutdown,
    "botRuns": _h_botRuns,
    "factoryReset": _h_factoryReset,
}


async def _dispatch_request(req: dict) -> None:
    rid = req.get("id", "")
    method = req.get("method", "")
    params = req.get("params") or {}
    h = _HANDLERS.get(method)
    if not h:
        await respond_err(rid, f"unknown method: {method}")
        return
    try:
        result = await h(params)
        await respond_ok(rid, result)
    except Exception as e:
        # Surface state-changing handler failures in backend.log (was debug, which
        # the log level filters out, so RPC errors were invisible).
        logger.warning(
            f"RPC {method} failed: {e}\n{traceback.format_exc(limit=3)}"
        )
        await respond_err(rid, human_error(e), code=type(e).__name__)




async def _stdin_reader() -> None:
    loop = asyncio.get_event_loop()

    def _readline() -> str:
        return sys.stdin.readline()

    while True:
        line = await loop.run_in_executor(None, _readline)
        if not line:
            await asyncio.sleep(0.1)
            await _shutdown()
            return
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        if not isinstance(req, dict):
            continue
        if req.get("type") != "rpc":
            continue
        # Keep a strong reference: a bare create_task can be garbage-collected
        # while pending (documented asyncio footgun), losing the RPC — the
        # renderer then just sees an opaque 30s timeout.
        t = asyncio.create_task(_dispatch_request(req))
        _bg_tasks.add(t)
        t.add_done_callback(_bg_tasks.discard)


_shutting_down = False


async def _shutdown() -> None:
    global _shutting_down
    if _shutting_down:
        return
    _shutting_down = True
    # Electron kills us after 1.5 s, so what matters most goes first: real perps
    # quotes nobody would manage any more. The tape is saved alongside, and must
    # never hold that up on a slow disk.
    saving = asyncio.ensure_future(price_tape.flush())
    try:
        await perps_farmer.ensure_stopped()
    except Exception:
        pass
    try:
        await asyncio.wait({saving}, timeout=0.5)
    except Exception:
        pass
    try:
        await _stop_loop()
    except Exception:
        pass
    try:
        if STATE.active_run_id:
            with db.get_db() as conn:
                db.end_bot_run(conn, STATE.active_run_id)
            STATE.active_run_id = 0
    except Exception:
        pass
    try:
        await kalshi_api.close_clients()
    except Exception:
        pass
    try:
        import polymarket_public
        await polymarket_public.close_clients()
    except Exception:
        pass
    for _bot in (remote_discord.BOT, remote_telegram.BOT):
        try:
            await _bot.stop()
        except Exception:
            pass
    try:
        await mcp_server.stop()
    except Exception:
        pass
    try:
        await crypto15m.close_clients()
    except Exception:
        pass
    try:
        await kalshi_ws.stop()
    except Exception:
        pass
    try:
        await price_tape.stop()  # save the last partial minute
    except Exception:
        pass
    try:
        await perps_ws.stop()
    except Exception:
        pass
    try:
        await kalshi_perps_api.close_clients()
    except Exception:
        pass
    try:
        await spot_ws.stop()
    except Exception:
        pass
    await emit_event("backend:shutdown", {})
    sys.stdout.flush()
    await asyncio.sleep(0.1)
    os._exit(0)




async def _main() -> None:
    sys.stdout = io.TextIOWrapper(
        sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True
    )
    STATE.started_at = datetime.now(timezone.utc).isoformat()
    db.init_db()
    # Script engine events (auto-disable, log lines, supervisor config
    # patches) ride the same event bus as everything else.
    script_engine.set_event_callback(emit_event)
    logger.info("Krypt Trader backend starting")

    # Paper until the user's settings say Live (they arrive by setConfig right
    # after ready). The paper account is always "authenticated": it needs no
    # key and signs nothing.
    active_env = scope_env(STATE.cfg)
    try:
        kalshi_auth.set_env(active_env)
        kalshi_auth.set_paper_data_feed(STATE.cfg.get("paper_live_data") is True)
    except Exception:
        pass

    # Live starts unverified, explicitly: nothing may sign until the balance
    # read below has answered for this key.
    STATE.auth_ok = active_env == kalshi_auth.PAPER
    if active_env != kalshi_auth.PAPER and kalshi_auth.credentials_present():
        try:
            kalshi_auth.prime_credentials(sync_time=True)
            bal = await kalshi_api.get_balance()
            int(bal.get("balance", 0))
            STATE.auth_ok = True
            logger.info("Saved credentials verified")
        except Exception as e:
            logger.warning(f"saved-credential verify failed: {e}")
            STATE.auth_ok = False

    await emit_event("backend:ready", {"startedAt": STATE.started_at})
    await emit_event("backend:authChanged", {"authOk": STATE.auth_ok})
    try:
        await emit_event(
            "credentials:changed", kalshi_auth.credentials_status_all(),
        )
    except Exception:
        pass

    if STATE.auth_ok:
        try:
            summary, changed = await trader.reconcile_positions_with_kalshi()
            if any(summary.values()):
                logger.info(f"Eager startup reconcile: {summary}")
            await emit_event("backend:reconciled", summary)
            for row in changed:
                await emit_event("position:update", _position_row_to_js(row))
        except Exception as e:
            logger.warning(f"eager startup reconcile failed: {e}")

    if STATE.auth_ok:
        try:
            cents, _ = await trader.refresh_balance(STATE.cfg, force=True)
            await _start_run_if_balance_known(kalshi_auth.get_env(), cents)
        except Exception as e:
            logger.warning(f"could not open bot_run: {e}")

    # Start the real-time WebSocket feed (orderbook/ticker/trade/fill/lifecycle).
    # Self-gates on credentials and auto-reconnects; a no-op if KRYPT_KALSHI_WS=0
    # or `websockets` isn't installed. REST polling stays as the fallback.
    try:
        kalshi_ws.start(
            kalshi_auth.get_env(),
            on_fill=_on_ws_fill, on_lifecycle=_on_ws_lifecycle,
            on_trade=_on_ws_trade, on_quote=price_tape.on_quote,
        )
    except Exception as e:
        logger.warning(f"kalshi_ws start failed (staying on REST): {e}")

    # Spot feeds for the 15m settlement model: the cfbenchmarks_value channel
    # on the Kalshi socket (the EXACT settlement index + live final-minute
    # average) with the keyless Coinbase proxy as fallback. Same strict-
    # accelerator contract: any failure leaves the REST spot chain as the
    # source. The 15m loop reconciles these against the config toggle.
    try:
        if STATE.cfg.get("crypto15m_spot_ws", True):
            kalshi_ws.set_cf_enabled(True)
            spot_ws.start()
    except Exception as e:
        logger.warning(f"spot feeds start failed (staying on REST spots): {e}")

    # AI agents over MCP. Hooks are injected so a live agent order takes the
    # exact path a hand-placed one does (_h_terminal_submit: pause gate, fill
    # wake-up, logging) rather than a second route to terminal.submit.
    mcp_server.configure(
        get_cfg=lambda: merge_with_defaults(dict(STATE.cfg or {})),
        is_authed=lambda: STATE.auth_ok,
        submit=_mcp_submit,
        cancel=_mcp_cancel,
        rpc=_mcp_rpc,
        emit=emit_event,
        notify_phone=_remote_push,
        version=os.environ.get("KRYPT_APP_VERSION", ""),
    )
    try:
        await _sync_mcp()
    except Exception as e:
        logger.warning(f"MCP server start failed: {e}")

    await _start_loop()
    try:
        await _stdin_reader()
    except Exception as e:
        logger.error(f"reader crashed: {e}")
    finally:
        await _shutdown()


# ---------------------------------------------------------------------------
# Frozen-bundle selftest
# ---------------------------------------------------------------------------
# Run by scripts/build-python.mjs against the FROZEN exe, before
# electron-builder packages it. It exists because the v5 macOS build shipped
# broken and nobody found out until users did: every wss:// feed failed the TLS
# handshake (no certifi CA bundle in the frozen macOS Python — see
# python/ws_ssl.py), while REST kept working, so the app opened and simply
# never showed a price. A build that produces a bundle like that must fail
# LOUDLY at build time, not silently at a user's.
#
# Everything here is offline and platform-independent: import the modules the
# bundle must carry, and prove the WebSocket SSL context has real CA roots in
# it. No network, so it can't make the build flaky.
def _selftest() -> int:
    failures: list[str] = []

    mods = [
        "db", "scanner", "trader", "kalshi_api", "kalshi_auth", "categorize",
        "config", "webhook", "kalshi_ws", "crypto15m", "crypto15m_trader",
        "crypto15m_record", "price_tape", "market_history", "latency", "poll_clock", "public_prints",
        "heavy_jobs", "reality_check", "backtest", "spot_ws", "cf_ws", "indicators",
        "kalshi_index", "backtest_tries", "kalshi_fees", "outside_data", "brain",
        "replay", "rules", "turbine_import", "turbine_backtest",
        "crypto15m_backfill", "coin_optimizer", "strategy_generator",
        "script_sandbox", "script_engine", "script_backtest", "script_docs", "script_examples",
        "statistics", "terminal", "crossvenue", "polymarket_public", "remote",
        "remote_discord", "remote_telegram", "logscrub", "kalshi_perps_api",
        "perps_ws", "perps_farmer", "ws_ssl", "certifi",
        "ai_analyst", "ai_providers", "anthropic", "openai", "httpx",
        # What both AI SDKs are built on. httpx2 imports httpcore2 and
        # truststore inside functions, so static analysis can miss them.
        "httpx2", "httpcore2", "truststore",
        "forecast_ledger", "paper_book", "paper_exchange", "shard_rail", "mcp_server", "mcp_bridge",
        "mcp_workbench", "mcp_agents", "autopilot", "health", "kalshi_key_check",
        "capturetrail", "tzdata",
    ]
    import importlib
    for name in mods:
        try:
            importlib.import_module(name)
        except Exception as e:
            failures.append(f"import {name}: {type(e).__name__}: {e}")

    # logscrub is imported under try/except in three places here, each falling
    # back to NO redaction. A bundle missing it writes the Kalshi key and both
    # bot tokens to backend.log in the clear, with no error anywhere.
    try:
        import logscrub
        probe = "selftest-secret-abcdef123456"
        logscrub.set_known_secrets([probe])
        if probe in logscrub.scrub(f"api key {probe} loaded"):
            failures.append("logscrub.scrub() did not redact a registered secret")
        logscrub.set_known_secrets([])
    except Exception as e:
        failures.append(f"logscrub check: {type(e).__name__}: {e}")

    # The one that actually shipped broken.
    try:
        import certifi
        import ws_ssl
        where = certifi.where()
        if not os.path.exists(where):
            failures.append(f"certifi CA bundle missing from the bundle at {where}")
        ctx = ws_ssl.client_context()
        if ctx is None:
            failures.append("ws_ssl.client_context() returned None — no certifi in the bundle")
        else:
            roots = ctx.cert_store_stats().get("x509_ca", 0)
            if roots < 1:
                failures.append(f"WebSocket SSL context loaded {roots} CA roots — every wss:// handshake will fail")
    except Exception as e:
        failures.append(f"websocket TLS check: {type(e).__name__}: {e}")

    # The perps farmer's maintenance window is Eastern time. Without zone data
    # (tzdata's files not collected — the module can import while its data is
    # missing) it silently falls back to the wider fail-closed UTC window.
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo("America/New_York")
    except Exception as e:
        failures.append(f"time-zone data (tzdata) missing from the bundle: {type(e).__name__}: {e}")

    # The REAL Anthropic and OpenAI clients on our counting HTTP client, plus
    # one mocked call each. Importing the SDKs is not enough: anthropic 1.x
    # rejected the httpx.Client we handed it with a TypeError, so every
    # Analyse and every Autopilot run on the default provider failed while
    # every import succeeded. The mocked calls also walk the request path
    # through modules that --collect-submodules (not --collect-all) brings.
    try:
        import ai_providers
        failures.extend(f"AI SDK: {f}" for f in ai_providers.sdk_selfcheck())
    except Exception as e:
        failures.append(f"AI SDK check: {type(e).__name__}: {e}")

    if failures:
        print("SELFTEST FAILED:", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        return 1
    print(f"SELFTEST OK ({len(mods)} modules, certifi CA store loaded, AI SDK clients built)")
    return 0


if __name__ == "__main__":
    _mp.freeze_support()  # required for the ProcessPoolExecutor under a frozen build
    if "--selftest" in sys.argv[1:]:
        sys.exit(_selftest())
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
    finally:
        if _PROC_POOL is not None:
            try:
                _PROC_POOL.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
