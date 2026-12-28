from __future__ import annotations

import os as _os

# Stamped into stats payloads so a webhook consumer can key results by build.
APP_VERSION = _os.environ.get("KRYPT_APP_VERSION", "")

import asyncio
import logging
import math
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

# Webhooks may be set by importing a shared profile, so only allow https POSTs to
# real Discord webhook hosts. A fixed allowlist also blocks SSRF to internal /
# loopback targets (they can never match) and exfiltration to an attacker host.
# Exactly the host the Privacy catalogue names. The aliases (discordapp.com,
# canary./ptb.discord.com) were accepted while appearing nowhere in
# terminal.HOSTS — so a user pasting a legacy discordapp.com webhook sent
# their cash, portfolio, P&L and per-position cost to a hostname the "Every
# host this app can contact" screen never showed. Same organisation and same
# disclosed data, but the app's own standard is that the list is complete.
# Rejecting is better than widening the catalogue: Discord serves the canonical
# host, and the rejection message tells the user to re-copy the URL.
_ALLOWED_WEBHOOK_HOSTS = frozenset({"discord.com"})


def _is_allowed_webhook(url: str) -> bool:
    try:
        u = urlparse(url)
    except (ValueError, TypeError):
        return False
    return u.scheme == "https" and (u.hostname or "").lower() in _ALLOWED_WEBHOOK_HOSTS

COLOR = {
    "placed":   0x6366F1,
    "filled":   0x22C55E,
    "partial":  0xF1C40F,
    "canceled": 0x95A5A6,
    "gone":     0x7F8C8D,
    "error":    0xEF4444,
    "won":      0x22C55E,
    "lost":     0xEF4444,
    "na":       0x71717A,
    "unconfirmed": 0xF97316,
    "startup":  0xA855F7,
    "shutdown": 0x52525B,
    "stats":    0x6366F1,
}

EMOJI = {
    "placed":   "📥",
    "filled":   "✅",
    "partial":  "🟡",
    "canceled": "⏱️",
    "gone":     "👻",
    "error":    "⚠️",
    "won":      "🎯",
    "lost":     "💔",
    "na":       "—",
    "unconfirmed": "❓",
    "startup":  "🚀",
    "shutdown": "⏹️",
    "stats":    "📊",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── One formatter for every number a channel reads ──────────────────────────
# The embeds used to format inline with `float(x or 0)`, so whatever nobody had
# measured printed as money: an unread balance as "$0.00", an unsettled P&L as
# "$+0.00 (+0.0%)", an unknown fill as "@ — ($0.00)". An average of 95.7c was
# rounded to "96¢" and a negative edge printed "+-1.5". Everything below goes
# through these: unknown is a dash (invariant 1), cents keep one decimal, and
# a sign is written once.

DASH = "—"


def _num(v) -> Optional[float]:
    """A finite number, or None for everything else (None, "", NaN, a bool)."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _fmt_cents(v) -> str:
    n = _num(v)
    if n is None:
        return DASH
    r = round(n, 1)
    return f"{int(r)}¢" if r == int(r) else f"{r:.1f}¢"


def _fmt_usd(v) -> str:
    n = _num(v)
    if n is None:
        return DASH
    r = round(n, 2) or 0.0          # no "-$0.00"
    return f"-${abs(r):.2f}" if r < 0 else f"${r:.2f}"


def _fmt_pnl(v) -> str:
    """A signed dollar amount: "+$0.58", "-$1.25". Unknown is a dash."""
    n = _num(v)
    if n is None:
        return DASH
    r = round(n, 2) or 0.0
    return f"-${abs(r):.2f}" if r < 0 else f"+${r:.2f}"


def _fmt_signed(v, digits: int = 1, suffix: str = "") -> str:
    """A signed plain number: "+4.2", "-1.5". Unknown is a dash."""
    n = _num(v)
    if n is None:
        return DASH
    return f"{n:+.{digits}f}{suffix}"


def _mode_label(env) -> str:
    """PAPER or LIVE, the two words the app uses. The footer used to say
    "PRODUCTION" for the real account and the title said nothing, so a
    practice fill and a real one looked the same at a glance."""
    e = str(env or "").strip().lower()
    if e == "paper":
        return "PAPER"
    if e in ("production", "live"):
        return "LIVE"
    return e.upper() or "?"


def placed_kind(row: dict) -> str:
    """Which message a row returned by the trade scan gets.

    The scan returns every row it booked, including an order Kalshi refused
    (status 'error') and one whose outcome is unknown (error text starting
    UNCONFIRMED). All of them used to be posted as "Order Placed". An
    unconfirmed order is NOT a failed one: it may be live, so it gets its own
    message that says to check, never "error"."""
    if str(row.get("error") or "").strip().upper().startswith("UNCONFIRMED"):
        return "unconfirmed"
    if str(row.get("status") or "").strip().lower() == "error":
        return "error"
    return "placed"


def _describe_url(url: str) -> str:
    """Enough of a URL to diagnose it, never enough to use it.

    A rejected webhook still has to be identifiable in a log — "we refused
    something" with no hint of what is not a usable message — so this reports
    the scheme and host when they parse, and otherwise only how long the string
    was. A path is NEVER included: for a Discord webhook the path IS the
    credential, and a URL that failed the allow-list could be anything at all.
    """
    try:
        p = urlparse((url or "").strip())
    except Exception:
        return "unparseable"
    if p.hostname:
        return f"{p.scheme or 'no-scheme'}://{p.hostname}"
    return f"unparseable, {len(url or '')} chars"


async def _post(url: str, payload: dict) -> None:
    if not url:
        return
    if not _is_allowed_webhook(url):
        # Never the raw URL. `urlparse` returns hostname=None for a scheme-less
        # paste, so the old `or url!r` fallback printed the WHOLE string — and a
        # Discord webhook's token is its last path segment, so that line was the
        # credential. It goes to backend.log, to the Logs page, and into the
        # diagnostics bundle, which says in the same breath that secrets are
        # never included. logscrub now has a shape rule for Discord webhook URLs
        # as well, but this URL is by definition NOT a Discord one, so the only
        # reliable fix is to not write it.
        logger.warning(
            "Refusing to send webhook to non-Discord/insecure URL "
            f"({_describe_url(url)}); only https Discord webhooks are allowed."
        )
        return
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(
                url, json=payload, headers={"Content-Type": "application/json"}
            )
        if r.status_code >= 300:
            logger.debug(f"discord webhook HTTP {r.status_code}: {r.text[:160]}")
    except Exception as e:
        logger.debug(f"discord webhook failed: {e}")


def _krypt_footer(env: str, pos_id: int | str = "?", coid: str = "") -> dict:
    return {
        "text": f"Krypt Trader · {_mode_label(env)} · pos#{pos_id}"
        + (f" · {coid[:14]}" if coid else "")
    }


def event_embed(kind: str, pos: dict, env: str, note: str = "") -> dict:
    src = (pos.get("signal_source") or "?").upper()
    ticker = pos.get("ticker") or "?"
    title = pos.get("title") or ""
    direction = (pos.get("direction") or "?").upper()
    emoji = EMOJI.get(kind, "•")

    if kind == "placed":
        header = "Order Placed"
    elif kind == "filled":
        header = "Filled"
    elif kind == "partial":
        header = "Partial Fill"
    elif kind == "canceled":
        header = "Canceled"
    elif kind == "gone":
        header = "Disappeared"
    elif kind == "error":
        header = "Order Error"
    elif kind == "unconfirmed":
        header = "Unconfirmed, check Kalshi"
    elif kind == "na":
        header = "Settled"
    elif kind == "won":
        header = "Won"
    elif kind == "lost":
        header = "Lost"
    else:
        header = kind.title()

    # The row's own book when it says one: a row booked in Live and reported
    # after a switch to Paper is still a real-money row.
    env = pos.get("kalshi_env") or env
    embed: dict = {
        "title": f"{emoji} {_mode_label(env)} · {header} · {src}",
        "color": COLOR.get(kind, 0x6366F1),
        "timestamp": _now_iso(),
        "footer": _krypt_footer(env, pos.get("id", "?"), pos.get("client_order_id", "")),
        "fields": [],
    }

    desc = [f"**{ticker}** · {direction}"]
    if title:
        desc.append(title[:240])
    embed["description"] = "\n".join(desc)

    target = int(_num(pos.get("target_contracts")) or 0)
    filled = int(_num(pos.get("filled_contracts")) or 0)
    avg = pos.get("avg_fill_price_cents")
    limit = pos.get("limit_price_cents")
    # cost_usd and fees_usd default to 0 in the table, so a 0 there is "not
    # written yet" as often as it is a measurement. Contracts cost at least a
    # cent each, so a cost of 0 beside a fill is unknown and prints as a dash;
    # a fee of 0 cannot be told from "Kalshi reported none yet" and prints as
    # a dash too, never as a measured "$0.00".
    cost = _num(pos.get("cost_usd"))
    if not (filled > 0 and cost is not None and cost > 0):
        cost = None
    fee = _num(pos.get("fees_usd"))
    if not (fee is not None and fee > 0):
        fee = None
    limit_n = _num(limit)
    size = f"{target} @ {_fmt_cents(limit)}"
    if target > 0 and limit_n is not None:
        size += f" = {_fmt_usd(target * limit_n / 100)}"
    fee_field = {"name": "Fee", "value": _fmt_usd(fee), "inline": True}

    if kind == "placed":
        conf = _num(pos.get("confidence"))
        conf_txt = DASH if conf is None else f"{conf:.1f}"
        embed["fields"] = [
            {"name": "Size", "value": size, "inline": True},
            {"name": "Edge / Conf",
             "value": f"{_fmt_signed(pos.get('edge_pts'))} / {conf_txt}",
             "inline": True},
            {"name": "Balance",
             "value": _fmt_usd(pos.get("balance_before_usd")),
             "inline": True},
        ]
    elif kind in ("filled", "partial"):
        got = f"{filled}/{target}"
        if filled > 0:
            got += f" @ {_fmt_cents(avg)} ({_fmt_usd(cost)})"
        embed["fields"] = [
            {"name": "Got", "value": got, "inline": True},
            {"name": "Limit", "value": _fmt_cents(limit), "inline": True},
            fee_field,
        ]
    elif kind in ("canceled", "gone"):
        reason = note or pos.get("error") or "stale"
        embed["fields"] = [
            {"name": "Reason", "value": str(reason)[:1000], "inline": False},
        ]
    elif kind == "error":
        embed["fields"] = [
            {"name": "Details", "value": str(pos.get("error") or "unknown")[:1000], "inline": False},
        ]
    elif kind == "unconfirmed":
        embed["fields"] = [
            {"name": "Size", "value": size, "inline": True},
            {"name": "What to do",
             "value": ("The app sent this order and got no answer, so it may "
                       "be live. Check your orders on Kalshi. The app keeps "
                       "looking for it."),
             "inline": False},
            {"name": "Details",
             "value": str(pos.get("error") or "unknown")[:1000], "inline": False},
        ]
    elif kind in ("won", "lost", "na"):
        pnl = _num(pos.get("pnl_usd"))
        pnl_txt = f"**{_fmt_pnl(pnl)}**"
        if pnl is not None and cost is not None:
            pnl_txt += f"  ({_fmt_signed(pnl / cost * 100, 1, '%')})"
        embed["fields"] = [
            {"name": "P&L", "value": pnl_txt, "inline": True},
            {"name": "Bought",
             "value": (f"{filled} @ {_fmt_cents(avg)} = {_fmt_usd(cost)}"
                       if filled else DASH),
             "inline": True},
            {"name": "Settlement",
             "value": _fmt_usd(pos.get("settlement_usd")), "inline": True},
            fee_field,
        ]
    return embed


def whale_embed(whale: dict) -> dict:
    cat = whale.get("category", "?")
    title = whale.get("title", whale.get("ticker", ""))
    side = (whale.get("taker_side") or "yes").upper()
    price = float(whale.get("price") or 0)
    dollar = float(whale.get("dollar_value") or 0)
    conf = float(whale.get("confidence") or 0)
    return {
        "title": f"🐳 Whale · {cat.title()}",
        "color": 0xA855F7,
        "timestamp": _now_iso(),
        "description": f"**{title[:240]}**\n{side} @ {price*100:.0f}¢ · ${dollar:,.0f}",
        "fields": [
            {"name": "Confidence", "value": f"{conf:.1f}%", "inline": True},
            {"name": "Edge", "value": _fmt_signed(conf - price*100, 1, " pts"), "inline": True},
        ],
        "footer": {"text": "Krypt Trader · Whale Scanner"},
    }


def momentum_embed(alert: dict) -> dict:
    cat = alert.get("category", "?")
    title = alert.get("title", alert.get("ticker", ""))
    direction = (alert.get("direction") or "yes").upper()
    price = float(alert.get("price") or 0)
    conf = float(alert.get("confidence") or 0)
    sig = alert.get("signal_type", "")
    implied = (price if direction == "YES" else 1 - price) * 100
    return {
        "title": f"📈 Momentum · {cat.title()}",
        "color": 0xEC4899,
        "timestamp": _now_iso(),
        "description": f"**{title[:240]}**\n{direction} @ market {price*100:.0f}¢ · {sig}",
        "fields": [
            {"name": "Confidence", "value": f"{conf:.1f}%", "inline": True},
            {"name": "Edge", "value": _fmt_signed(conf - implied, 1, " pts"), "inline": True},
        ],
        "footer": {"text": "Krypt Trader · Momentum Scanner"},
    }




async def send_event(url: str, kind: str, pos: dict, env: str, note: str = "") -> None:
    if not url:
        return
    # An order that was cancelled without a fill is later closed out with no
    # result (kind "na"). There is nothing to report about it: it used to post
    # a second, empty embed titled "Na" after the "Canceled" one.
    if kind == "na" and int(_num(pos.get("filled_contracts")) or 0) <= 0:
        return
    payload = {"username": "Krypt Trader", "embeds": [event_embed(kind, pos, env, note)]}
    await _post(url, payload)


async def send_whale(url: str, whale: dict) -> None:
    if not url:
        return
    payload = {"username": "Krypt Trader · Whale", "embeds": [whale_embed(whale)]}
    await _post(url, payload)


async def send_momentum(url: str, alert: dict) -> None:
    if not url:
        return
    payload = {"username": "Krypt Trader · Momentum", "embeds": [momentum_embed(alert)]}
    await _post(url, payload)


async def send_startup(url: str, env: str, balance_usd: float, portfolio_usd: float) -> None:
    if not url:
        return
    embed = {
        "title": f"{EMOJI['startup']} Krypt Trader online",
        "color": COLOR["startup"],
        "timestamp": _now_iso(),
        "description": (
            f"Env **{env.upper()}** · Cash **${balance_usd:.2f}** · "
            f"Portfolio **${portfolio_usd:.2f}**"
        ),
        "footer": {"text": "krypt.cc/tools/trader"},
    }
    await _post(url, {"username": "Krypt Trader", "embeds": [embed]})


async def send_shutdown(url: str, note: str = "clean exit") -> None:
    if not url:
        return
    embed = {
        "title": f"{EMOJI['shutdown']} Krypt Trader offline",
        "color": COLOR["shutdown"],
        "timestamp": _now_iso(),
        "description": str(note)[:1000],
    }
    await _post(url, {"username": "Krypt Trader", "embeds": [embed]})


def _fmt_count(v) -> str:
    n = _num(v)
    return DASH if n is None else f"{int(n)}"


def _every(interval_sec) -> str:
    """ "every 30 min" / "every 2 h", or "" when the interval is not known."""
    n = _num(interval_sec)
    if n is None or n <= 0:
        return ""
    mins = max(1, int(round(n / 60.0)))
    if mins >= 60 and mins % 60 == 0:
        return f"every {mins // 60} h"
    return f"every {mins} min"


def stats_embed(snap: dict, env: str, interval_sec: Optional[float] = None) -> dict:
    """The periodic stats post.

    Two different books are in the snapshot and the post used to print them
    side by side under one set of names. The total and the Today / Session /
    All-time P&L are ACCOUNT-wide (balance deltas). Realized, the win/loss
    counts, the win rate and the open/pending counts come from
    db.aggregate_stats, which reads the MAIN BOT's rows only: someone trading
    only the 15m engine or scripts read "W/L 0 / 0, win rate 0.0%, realized
    +$0.00" beside a moving total. Those are now named "Main bot".

    Unknown is a dash, by the same rules the app's own Dashboard uses
    (src/utils/balance.ts): a P&L needs its baseline, a rate needs at least
    one decided trade. "Unrealized" is gone: the snapshot hard-codes it to 0
    (positions are valued at cost), so the post was printing a figure nobody
    computed. The title said "Hourly" whatever the interval was."""
    mode = _mode_label(env)

    # A balance delta with no baseline is not 0.
    today_pnl = (_num(snap.get("todayPnlUsd"))
                 if _num(snap.get("todayBaselineUsd")) is not None else None)
    session_base = _num(snap.get("sessionBaselineUsd"))
    has_session = session_base is not None and session_base > 0
    session_pnl = _num(snap.get("sessionPnlUsd")) if has_session else None
    session_roi = _num(snap.get("sessionRoiPct")) if session_pnl is not None else None
    alltime_pnl = (_num(snap.get("alltimePnlUsd"))
                   if _num(snap.get("alltimeBaselineUsd")) is not None else None)
    start = _num(snap.get("startBankrollUsd"))
    roi = _num(snap.get("roiPct")) if (start is not None and start > 0) else None

    wins = _num(snap.get("wins"))
    losses = _num(snap.get("losses"))
    decided = (wins or 0) + (losses or 0)
    win_rate = _num(snap.get("winRate")) if decided > 0 else None

    def with_pct(pnl, pct) -> str:
        if pnl is None or pct is None:
            return _fmt_pnl(pnl)
        return f"{_fmt_pnl(pnl)} ({_fmt_signed(pct, 2, '%')})"

    color = (
        COLOR["won"] if (today_pnl or 0) > 0
        else COLOR["lost"] if (today_pnl or 0) < 0
        else COLOR["stats"]
    )
    every = _every(interval_sec)
    return {
        "title": f"{EMOJI['stats']} {mode} · Krypt Trader · Stats",
        "color": color,
        "timestamp": _now_iso(),
        "description": (
            f"**{mode}** · Total **{_fmt_usd(snap.get('totalUsd'))}** "
            f"(cash {_fmt_usd(snap.get('cashUsd'))} · "
            f"portfolio {_fmt_usd(snap.get('portfolioUsd'))})"
        ),
        "fields": [
            # Account-wide: every engine and every hand-placed order.
            {"name": "Account · Today P&L", "value": _fmt_pnl(today_pnl), "inline": True},
            {"name": "Account · Session P&L",
             "value": with_pct(session_pnl, session_roi), "inline": True},
            {"name": "Account · All-time P&L",
             "value": with_pct(alltime_pnl, roi), "inline": True},
            # Main bot only (whale and momentum signals). Not the 15m engine,
            # not scripts, not hand-placed orders, not AI agents.
            {"name": "Main bot · Realized",
             "value": _fmt_pnl(snap.get("realizedPnlUsd")), "inline": True},
            {"name": "Main bot · Today W/L",
             "value": f"{_fmt_count(snap.get('todayWins'))} / "
                      f"{_fmt_count(snap.get('todayLosses'))}", "inline": True},
            {"name": "Main bot · All-time W/L",
             "value": f"{_fmt_count(wins)} / {_fmt_count(losses)}", "inline": True},
            {"name": "Main bot · Win rate",
             "value": DASH if win_rate is None else f"{win_rate:.1f}%",
             "inline": True},
            {"name": "Main bot · Open / Pending",
             "value": f"{_fmt_count(snap.get('openCount'))} / "
                      f"{_fmt_count(snap.get('pendingCount'))}", "inline": True},
            {"name": "Main bot · Orders opened",
             "value": _fmt_count(snap.get("totalOpened")), "inline": True},
        ],
        "footer": {"text": f"Krypt Trader · {mode} · Stats"
                           + (f" {every}" if every else "")},
    }


async def send_stats(url: str, snap: dict, env: str,
                     interval_sec: Optional[float] = None) -> None:
    if not url:
        return
    payload = {
        "username": "Krypt Trader · Stats",
        # Machine-readable version — lets a webhook consumer key
        # results by build and nudge users off releases with known bugs.
        "appVersion": APP_VERSION,
        "embeds": [stats_embed(snap, env, interval_sec)],
    }
    await _post(url, payload)
