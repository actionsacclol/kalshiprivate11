"""Remote control: one command engine, two chat transports.

The point is to leave the terminal running on a desktop and check on it — or
act — from a phone. That makes this the most dangerous surface in the app: a
text message that can spend money, arriving over somebody else's network, from
a device that lives in a pocket.

So the design starts from what can go wrong, not from what is convenient.

  1. **Bound to one person.** Discord replies only to a direct message from the
     exact user id you paired; Telegram only to the chat id that completed a
     one-time pairing code. Group and guild channels are ignored outright —
     they have other members in them, and a bot that answers "what are my
     positions" in a shared channel has already failed.

  2. **Reading and trading are different permissions.** Trading is OFF by
     default and has its own switch. Turning on alerts does not turn on
     spending.

  3. **No order fires from a single message.** Every trade is quoted first and
     needs an explicit confirmation carrying a short code tied to that exact
     order. A fat-fingered message, an autocorrect, or a message sent to the
     wrong window cannot trade.

  4. **The same rails as the desktop.** Orders run through terminal.preview and
     terminal.submit, so the size cap, the notional cap, market status, and the
     "you cannot sell what you do not hold" checks all apply identically. This
     module adds rails; it never removes any.

  5. **A leaked bot token is not a trading key.** Whoever holds the token can
     read what the bot was told, but cannot command it without also being the
     paired identity.

What this cannot protect against, stated plainly rather than glossed: your
positions, balance and orders travel through Discord's or Telegram's servers in
plaintext-to-them. That is inherent to using a chat app as a terminal, it is
named in the Privacy panel, and it is why this is off until you switch it on.
"""
from __future__ import annotations

import logging
import re
import secrets
import string
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger("remote")

# A pairing code is short enough to type on a phone and short-lived enough that
# guessing it inside the window is not a plan.
PAIR_CODE_LEN = 6
PAIR_CODE_TTL = 600.0

# Order confirmations expire quickly: a stale "yes" should never execute
# against a market that has moved on.
CONFIRM_TTL = 120.0

# Per-sender flood limit. Also caps the damage of a wedged client retrying.
RATE_WINDOW = 60.0
RATE_MAX = 30

READ_COMMANDS = ("help", "status", "balance", "positions", "orders", "quote",
                 "rules", "history", "agents")
# approve/reject answer an AI agent's queued live order. Approving spends
# money, so it sits behind the same trading switch as buy/sell.
TRADE_COMMANDS = ("buy", "sell", "cancel", "confirm", "approve", "reject")


@dataclass
class Pending:
    """A quoted order waiting for its confirmation code."""
    code: str
    req: dict
    summary: str
    created: float = field(default_factory=time.monotonic)
    # The account scope (paper | production) the quote was made in. A quote
    # that said "PAPER — nothing is sent to Kalshi" must never be confirmed
    # into a real order after a Go live, nor a live quote into paper.
    env: str = ""

    def expired(self) -> bool:
        return time.monotonic() - self.created > CONFIRM_TTL


@dataclass
class RemoteState:
    telegram_code: Optional[str] = None
    telegram_code_at: float = 0.0
    pending: dict[str, Pending] = field(default_factory=dict)
    hits: dict[str, list] = field(default_factory=dict)
    # rule id -> (reason it last triggered without selling, when that was last
    # seen). See rule_event_is_news.
    rule_notices: dict[int, dict] = field(default_factory=dict)


STATE = RemoteState()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S UTC")


def new_pair_code() -> str:
    """A fresh Telegram pairing code. Regenerating invalidates the old one."""
    alphabet = string.ascii_uppercase + string.digits
    # Ambiguous glyphs removed: this gets read off a screen and typed on a phone.
    alphabet = "".join(c for c in alphabet if c not in "O0I1")
    STATE.telegram_code = "".join(secrets.choice(alphabet) for _ in range(PAIR_CODE_LEN))
    STATE.telegram_code_at = time.monotonic()
    return STATE.telegram_code


def pair_code_valid() -> Optional[str]:
    if not STATE.telegram_code:
        return None
    if time.monotonic() - STATE.telegram_code_at > PAIR_CODE_TTL:
        return None
    return STATE.telegram_code


def check_pair_code(supplied: str) -> bool:
    """Constant-time compare against the live code, then burn it. A pairing
    code is single-use: a code that still works after it was used is a code
    somebody else can use."""
    live = pair_code_valid()
    if not live:
        return False
    ok = secrets.compare_digest(live.upper(), (supplied or "").strip().upper())
    if ok:
        STATE.telegram_code = None
    return ok


def rate_ok(sender: str) -> bool:
    now = time.monotonic()
    hits = [t for t in STATE.hits.get(sender, []) if now - t < RATE_WINDOW]
    hits.append(now)
    STATE.hits[sender] = hits
    if len(STATE.hits) > 200:
        STATE.hits.clear()
    return len(hits) <= RATE_MAX


# ── Formatting ──────────────────────────────────────────────────────────────
# Plain text, no markdown: it has to render the same in Discord and Telegram,
# and a stray asterisk in a market title must not mangle the message.

def _cents(v: Optional[float]) -> str:
    """The em-dash rule reaches the phone too. An unknown price must not read
    as zero just because the screen is small."""
    if v is None:
        return "—"
    return f"{v:g}c"


def _usd(v: Optional[float]) -> str:
    if v is None:
        return "—"
    return f"${v:,.2f}"


HELP = """Krypt Terminal — remote

Reading:
  status          engine, environment, connection
  balance         cash and portfolio value
  positions       what you hold
  orders          resting orders
  quote TICKER    live bid/ask and the resolution-risk score
  rules           armed stop losses, take profits and alerts
  history         your last hand-placed trades
  agents          AI agent orders waiting for your approval

Trading (only if you switched it on in the app):
  buy TICKER yes|no COUNT PRICE
  sell TICKER yes|no COUNT PRICE
  cancel ORDER_ID
  confirm CODE    the second step every order needs
  approve N       send AI agent order #N (re-checked first)
  reject N        refuse AI agent order #N

Prices are in cents, 1-99. Nothing trades without a confirm."""


async def handle(text: str, sender: str, *, cfg: dict, authed: bool,
                 trading_enabled: bool) -> str:
    """Run one command. Returns the reply text.

    `sender` is already authenticated by the transport — this function is never
    reached by a message from anyone but the paired user."""
    raw = (text or "").strip()
    if not raw:
        return HELP
    if not rate_ok(sender):
        return ("Too many messages in a minute — ignoring the rest of this "
                "burst. Nothing was executed.")

    parts = raw.split()
    cmd = parts[0].lstrip("/").lower()
    args = parts[1:]

    if cmd in ("help", "start", "commands"):
        return HELP

    if cmd in TRADE_COMMANDS and not trading_enabled:
        return ("Remote trading is switched OFF. Turn it on in the app under "
                "Remote if you want to trade from here — reading is separate "
                "from spending, on purpose.")

    try:
        if cmd == "status":
            return await _status(authed, trading_enabled)
        if cmd == "balance":
            return await _balance(authed)
        if cmd == "positions":
            return await _positions(authed)
        if cmd == "orders":
            return await _orders(authed)
        if cmd == "quote":
            return await _quote(args)
        if cmd == "rules":
            return await _rules()
        if cmd == "history":
            return await _history()
        if cmd in ("buy", "sell"):
            return await _stage_order(cmd, args, sender, cfg=cfg, authed=authed)
        if cmd == "confirm":
            return await _confirm(args, sender, cfg=cfg, authed=authed)
        if cmd == "cancel":
            return await _cancel(args, authed)
        if cmd == "agents":
            return _agents()
        if cmd in ("approve", "reject"):
            return await _agent_decide(cmd, args)
    except Exception as e:
        logger.warning("remote command %r failed: %s", cmd, e)
        return f"That failed: {e}"

    return f"Unknown command {cmd!r}. Send 'help' for the list."


# ── Read-only ───────────────────────────────────────────────────────────────

async def _status(authed: bool, trading_enabled: bool) -> str:
    import kalshi_auth
    import kalshi_ws
    import terminal
    paper = kalshi_auth.is_paper()
    ws = kalshi_ws.stats()
    lines = [
        f"Account: {'PAPER (imaginary money)' if paper else 'LIVE (real money)'}",
        f"Credentials: {'not needed on paper' if paper else ('verified' if authed else 'MISSING')}",
        f"Remote trading: {'ON' if trading_enabled else 'off'}",
        f"Websocket: {'connected' if ws.get('connected') else 'off'}",
        f"Watching: {len(terminal.subscribed_tickers())} market(s)",
        f"As of {_now()}",
    ]
    return "\n".join(lines)


async def _balance(authed: bool) -> str:
    import terminal
    pf = await terminal.portfolio(authed)
    if not authed:
        return pf["note"] or "No verified credentials."
    lines = [
        f"Cash: {_usd(pf['cashUsd'])}",
        f"Cost basis: {_usd(pf['totalCostBasisUsd'])}",
        f"Market value: {_usd(pf['totalMarketValueUsd'])}",
        f"Unrealised: {_usd(pf['totalUnrealizedUsd'])}",
        f"Environment: {pf['env']}",
    ]
    if pf["unreconciledCount"]:
        lines.append(
            f"NOTE: {pf['unreconciledCount']} position(s) have no readable cost "
            f"basis and are excluded from those totals.")
    return "\n".join(lines)


async def _positions(authed: bool) -> str:
    import terminal
    pf = await terminal.portfolio(authed)
    rows = pf["positions"]
    if not rows:
        return pf["note"] or "No open positions."
    out = []
    for p in rows[:20]:
        out.append(
            f"{p['ticker']}\n"
            f"  {p['side'].upper()} {(p.get('contractsExact') or p['contracts']):g} @ {_cents(p['avgCostCents'])} "
            f"avg | mark {_cents(p['markCents'])} | "
            f"unreal {_usd(p['unrealizedUsd'])}"
        )
    if len(rows) > 20:
        out.append(f"…and {len(rows) - 20} more.")
    return "\n".join(out)


async def _orders(authed: bool) -> str:
    import terminal
    res = await terminal.resting_orders(authed)
    rows = res["orders"]
    if not rows:
        return res.get("note") or "Nothing resting."
    # The FULL id. Kalshi order ids are 36-char UUIDs and `cancel` passes the
    # token straight through to DELETE /portfolio/orders/{id}, with no prefix
    # resolution anywhere — so a truncated id 404s and the only risk-reducing
    # command available away from the desk could not be used at all.
    out = [f"{o['orderId']}\n  {o['action']} {o['remaining'] or o['count']} "
           f"{o['side'].upper()} {o['ticker']} @ {_cents(o['priceCents'])}"
           for o in rows[:20]]
    out.append("Cancel one with: cancel ORDER_ID")
    return "\n".join(out)


async def _quote(args: list[str]) -> str:
    import terminal
    if not args:
        return "Usage: quote TICKER"
    ticker = args[0].strip().upper()
    detail = await terminal.market_detail(ticker, authed=False)
    m = detail["market"]
    risk = detail["risk"]
    lines = [
        m["title"][:120],
        f"{ticker}",
        f"YES bid {_cents(m['yesBid'])} / ask {_cents(m['yesAsk'])}"
        + (f"  (spread {_cents(m['spreadCents'])})" if m["spreadCents"] is not None else ""),
        f"Last {_cents(m['lastPrice'])} | volume {m['volume'] if m['volume'] is not None else '—'}",
    ]
    mins = m["minutesToClose"]
    # A game is over days before its stated close: say when it is expected to
    # end, which is what "how long is my money in this" means.
    end = m.get("minutesToEnd") if m.get("endsBeforeClose") else None
    if end is not None:
        lines.append("Expected to end any moment" if end <= 0
                     else f"Expected to end in {end / 60:.1f}h" if end > 90
                     else f"Expected to end in {end:.0f}m")
    elif mins is not None:
        lines.append(f"Closes in {mins / 60:.1f}h" if mins > 90 else f"Closes in {mins:.0f}m")
    lines.append(
        f"Resolution risk: {risk['score'] if risk['score'] is not None else '—'}"
        f" ({risk['resolvedCount']}/{risk['totalCount']} checks resolved)")
    return "\n".join(lines)


async def _rules() -> str:
    import terminal
    res = await __import__("asyncio").to_thread(terminal.list_rules, 100)
    rows = [r for r in res["rules"] if r["status"] == "armed"]
    if not rows:
        return "No armed instructions."
    out = []
    for r in rows[:20]:
        seen = _cents(r["lastPriceCents"])
        out.append(
            f"{r['kind']} {r['ticker']} {r['side'].upper()} "
            f"{'<=' if r['direction'] == 'below' else '>='} "
            f"{_cents(r['thresholdCents'])} | last seen {seen}"
        )
    return "\n".join(out)


async def _history() -> str:
    import asyncio
    import terminal
    h = await asyncio.to_thread(terminal.manual_history, 40)
    closed = [t for t in h["trades"] if t["resolved"]]
    if not closed:
        return "No settled hand-placed trades yet."
    # Built without nested f-strings: those only parse on 3.12+, and the
    # bundled interpreter is not guaranteed to be that new.
    rate = h["winRate"]
    rate_txt = "—" if rate is None else f"{rate * 100:.0f}%"
    lines = [
        f"Settled: {h['closedCount']} | hit rate {rate_txt} | "
        f"realised {_usd(h['realizedUsd'])}",
    ]
    for t in closed[:10]:
        lines.append(
            f"  {t['ticker']} {t['side'].upper()} {t['contracts']} @ "
            f"{_cents(t['avgCostCents'])} -> {_usd(t['pnlUsd'])}")
    return "\n".join(lines)


# ── Trading: quote, then confirm ────────────────────────────────────────────

def _order_code() -> str:
    return "".join(secrets.choice(string.digits) for _ in range(4))


async def _stage_order(action: str, args: list[str], sender: str, *,
                       cfg: dict, authed: bool) -> str:
    """Price the order and hold it. Nothing is sent until `confirm`."""
    import terminal
    if len(args) < 4:
        return (f"Usage: {action} TICKER yes|no COUNT PRICE\n"
                f"e.g. {action} KXBTCD-26AUG24-T90000 yes 10 45")
    ticker = args[0].strip().upper()
    side = args[1].strip().lower()
    if side not in ("yes", "no"):
        return "Side must be yes or no."
    try:
        count = int(args[2])
        price = float(args[3])
    except ValueError:
        return "COUNT must be a whole number and PRICE a number in cents (1-99)."

    req = {"ticker": ticker, "side": side, "action": action,
           "count": count, "priceCents": price}

    market = book = position = None
    try:
        raw = await terminal._public_gate.run(
            __import__("kalshi_api").fetch_market, ticker)
        market = terminal._apply_live_quote(terminal.market_row(raw)) if raw else None
    except Exception:
        pass
    try:
        book = await terminal.book(ticker)
    except Exception:
        pass
    if authed:
        try:
            pf = await terminal.portfolio(True)
            position = next((p for p in pf["positions"] if p["ticker"] == ticker), None)
        except Exception:
            pass

    # Quoted with the same shard-halt check submit will re-run, so the phone
    # never quotes an order the desktop rails would refuse a moment later.
    ex_status = None
    try:
        ex_status = await terminal._public_gate.run(
            __import__("kalshi_api").fetch_exchange_status)
    except Exception:
        pass

    import kalshi_fees
    await kalshi_fees.learn(ticker)      # this series' own fee, as on the desktop ticket
    pv = terminal.preview(req, cfg=cfg, authed=authed, market=market,
                          book_snapshot=book, position=position,
                          exchange_status=ex_status)
    if pv["blockers"]:
        return "Cannot place that:\n" + "\n".join(f"  - {b}" for b in pv["blockers"])

    code = _order_code()
    summary_lines = [
        f"{action.upper()} {count} {side.upper()} @ {price:g}c",
        (market or {}).get("title", ticker)[:100],
        ticker,
        f"{'Cost' if action == 'buy' else 'Proceeds'}: {_usd(pv['costUsd'])}"
        f" | fee {_usd(pv['feeUsd'])} | "
        f"{'total out' if action == 'buy' else 'net in'} {_usd(pv['totalUsd'])}",
    ]
    if pv["breakevenProb"] is not None:
        summary_lines.append(f"Breakeven: {pv['breakevenProb'] * 100:.1f}%")
    for w in pv["warnings"]:
        summary_lines.append(f"! {w}")
    summary = "\n".join(summary_lines)

    import kalshi_auth
    STATE.pending[sender] = Pending(code=code, req=req, summary=summary,
                                    env=kalshi_auth.get_env())
    return (summary + f"\n\nReply:  confirm {code}\n"
            f"(expires in {int(CONFIRM_TTL // 60)} minutes; nothing has been sent)")


async def _confirm(args: list[str], sender: str, *, cfg: dict, authed: bool) -> str:
    import terminal
    pending = STATE.pending.get(sender)
    if not pending:
        return "Nothing waiting to confirm."
    if pending.expired():
        STATE.pending.pop(sender, None)
        return ("That order expired — the market may have moved. Send it again "
                "if you still want it.")
    if not args:
        return f"Reply: confirm {pending.code}"
    if not secrets.compare_digest(args[0].strip(), pending.code):
        # Do NOT burn the pending order on a wrong code; a typo should not
        # force the user to re-quote. The TTL is the backstop.
        return "That code does not match the order waiting. Check and resend."

    STATE.pending.pop(sender, None)
    import kalshi_auth
    now = kalshi_auth.get_env()
    if pending.env and pending.env != now:
        return (f"Not sent: that order was quoted on {_mode_label(pending.env)} and the "
                f"app is now {_mode_label(now)}. Quote it again if you still want it.")
    res = await terminal.submit(pending.req, cfg=cfg, authed=authed)
    logger.info("[remote] %s -> %s", pending.req, res.get("message"))
    return ("Sent.\n" + res["message"]) if res["ok"] else ("Rejected.\n" + res["message"])


async def _cancel(args: list[str], authed: bool) -> str:
    import terminal
    if not args:
        return "Usage: cancel ORDER_ID  (see: orders)"
    oid = args[0].strip()
    # Cancelling reduces risk, so unlike placing an order it needs no second
    # step — the dangerous direction is the one that spends money.
    res = await terminal.cancel(oid, authed=authed)
    return res["message"]


# ── AI agent approvals ──────────────────────────────────────────────────────

def _mode_label(env) -> str:
    return {"paper": "PAPER", "production": "LIVE"}.get(str(env or ""), "?")


def _agents() -> str:
    import mcp_server
    rows = mcp_server.pending()
    if not rows:
        return "No agent orders waiting."
    # The account mode leads each line: paper trades production's tickers,
    # so without it a practice order and a real-money one read identically.
    # And the agent: approving is a judgement about THAT agent's record.
    out = [f"#{r['id']} [{_mode_label(r.get('env'))}] "
           f"{(r.get('agentName') or 'agent')}: {r['action']} {r['count']} "
           f"{r['side'].upper()} {r['ticker']} "
           f"@ {_cents(r['priceCents'])}  ({_usd(r['committedUsd'])})" for r in rows[:10]]
    out.append("Reply: approve N  or  reject N")
    return "\n".join(out)


async def _agent_decide(cmd: str, args: list[str]) -> str:
    import mcp_server
    try:
        rid = int((args or [""])[0].lstrip("#"))
    except ValueError:
        return f"Usage: {cmd} N   (see: agents)"
    res = await mcp_server.decide(rid, cmd == "approve", via="phone")
    return res["message"]


# ── Push notifications ──────────────────────────────────────────────────────

# A stop or a take that triggered and sold NOTHING stays armed and is tried
# again on every rules pass (3 s). Each pass sent a message that said the stop
# "fired": about 1,200 an hour during an exchange pause, none of them saying
# that nothing was sold, or whether this was the Paper or the Live account.

_EXIT_KINDS = ("stop", "take")
# After this long with no trigger from a rule, the next one is told again even
# if the reason is the same: the price came back and fell through a second
# time, and that is a new event, not a repeat of the old one.
RULE_NOTICE_GAP_SEC = 300.0


def _clean_reason(text) -> str:
    """The reason alone, so it fits inside "NOT sold: <reason>. Still armed."
    Only trims words that sentence already says; if the wording upstream
    changes, the message gets longer, never wrong."""
    t = " ".join(str(text or "").split())
    i = t.find("Still armed")
    if i > 0:
        t = t[:i]
    for lead in ("Triggered, but ", "Kalshi refused this exit and nothing was sent: "):
        if t.startswith(lead):
            t = t[len(lead):]
    t = t.strip().rstrip(".:—- ").strip()
    return t[:300] or "no reason was given"


def rule_not_sold_reason(data: dict) -> Optional[str]:
    """Why an exit rule triggered and sold nothing, or None when this event is
    not that case (an alert, a sale, or a rule that stopped for a human).

    A rule event is only ever sent for a rule that triggered. So an exit rule
    that is still armed afterwards (or still marked 'firing') did not sell."""
    rule = (data or {}).get("rule") or {}
    if str(rule.get("kind") or "").lower() not in _EXIT_KINDS:
        return None
    if str(rule.get("status") or "").lower() not in ("armed", "firing"):
        return None
    return _clean_reason(rule.get("lastError") or data.get("reason")
                         or data.get("message"))


def rule_event_is_news(data: dict, now: Optional[float] = None) -> bool:
    """False for a repeat the user has already been told about.

    One message per rule per change of reason. A sale, an alert and an
    unconfirmed exit are always news, and clear the rule's memory so the next
    refusal on it is told too."""
    rule = (data or {}).get("rule") or {}
    try:
        rid = int(rule.get("id") or 0)
    except (TypeError, ValueError):
        rid = 0
    reason = rule_not_sold_reason(data or {})
    if reason is None or not rid:
        STATE.rule_notices.pop(rid, None)
        return True
    # An event may name its reason itself; otherwise it is the text. Prices,
    # sizes and ages are folded so "the bid is 41c" moving by a cent does not
    # make every pass a "new" reason. Only those: with every digit folded,
    # "HTTP 409" and "HTTP 503" were one reason and the second was never told.
    key = re.sub(r"\$\d[\d,]*(?:\.\d+)?|\d+(?:\.\d+)?(?=\s?(?:c\b|¢|%|s\b|contracts?\b))",
                 "#", str(data.get("reason") or reason).lower())
    now = time.monotonic() if now is None else now
    # The reasons told for this rule in the last five minutes, not only the
    # last one: a rule whose refusal flipped between two reasons each pass
    # ("no bid" / "spread too wide") was news every time.
    told = {k: at for k, at in (STATE.rule_notices.get(rid) or {}).items()
            if now - at < RULE_NOTICE_GAP_SEC}
    is_news = key not in told
    # Stamped on every sighting: a refusal that repeats each pass is told
    # once, and again only after it has been quiet for five minutes.
    told[key] = now
    while len(told) > 8:
        told.pop(min(told, key=told.get))
    STATE.rule_notices[rid] = told
    if len(STATE.rule_notices) > 500:
        for old in list(STATE.rule_notices)[:250]:
            STATE.rule_notices.pop(old, None)
    return is_news


def format_rule_event(data: dict, env: Optional[str] = None) -> str:
    """The phone message for one rule event. PAPER or LIVE comes first: paper
    trades production's tickers, so without it a practice stop and a real one
    read the same."""
    rule = data.get("rule") or {}
    if not (data.get("env") or env):
        import kalshi_auth
        env = kalshi_auth.get_env()
    mode = _mode_label(data.get("env") or env)
    kind = str(rule.get("kind") or "rule").upper()
    ticker = rule.get("ticker", "")
    reason = rule_not_sold_reason(data)
    if reason is not None:
        lines = [f"{mode} {kind} triggered, NOT sold: {reason}. Still armed."]
        if rule.get("title"):
            lines.append(str(rule["title"])[:120])
        lines.append(f"{ticker} {str(rule.get('side') or '').upper()}".strip())
        return "\n".join(lines)
    return f"{mode} [{kind}] {data.get('message', '')}\n{ticker}"
