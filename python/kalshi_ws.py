"""Kalshi WebSocket client — low-latency real-time market data + account events.

A single persistent, multiplexed connection to Kalshi's WebSocket API
(`/trade-api/ws/v2`) that the rest of the bot reads from to avoid REST polling
on the latency-critical paths. It is a STRICT ACCELERATOR: every consumer falls
back to REST when the socket is down or a given market isn't subscribed yet, so
the bot is never *more* fragile than the pure-REST version — only faster.

Channels (https://docs.kalshi.com/websockets):
  * orderbook_delta — ONE subscription for every wanted market, because Kalshi
    allows one per channel per connection. Its snapshots, deltas and replies
    share one `seq`, maintained into local books; powers the 15m stop-loss/TP
    chase and limit pricing. On a `seq` gap every book is dropped and asked for
    again, and `orderbook()` returns None meanwhile so the caller transparently
    REST-falls-back rather than acting on a stale book.
  * ticker — one sub, many markets; latest yes bid/ask/last per market.
  * trade — one sub, ALL markets; a recent-trade ring buffer feeding the
    whale/momentum scanner (no 1000-row REST cap, no missed bursts).
  * fill — account fills, pushed instantly → wakes an immediate order re-poll
    (REST stays the accounting source of truth; WS only removes the latency).
  * market_lifecycle_v2 — `determined`/`settled` → wakes an immediate resolution
    check instead of waiting for the 5-min timer.
  * market_positions — account position deltas (kept for stats; cash balance has
    no WS channel and stays on REST).

Auth: the handshake reuses the REST RSA-PSS signing verbatim — sign
`timestamp + "GET" + "/trade-api/ws/v2"` via
``kalshi_auth.sign_data_feed_handshake`` and send the KALSHI-ACCESS-* headers
on the upgrade. A Paper account connects only with the user's switch "Live
Kalshi data in Paper" on, and then for market data alone (`data_only`): no
account channel is subscribed and a private message is dropped. The same clock-drift resync
(``now_ms``) that protects REST protects the handshake.

Wire format note: Kalshi WS payloads are DOLLAR strings (``yes_price_dollars``)
and fixed-point quantity strings (``count_fp``), not 1–99 cents. Prices are
converted to DECI-CENT floats here (94.7 = $0.9470; whole-cent markets come out
as x.0) so the book matches what REST callers expect — see ``_cents``.

Opt out entirely with ``KRYPT_KALSHI_WS=0`` (or off/false/no); override the URL
with ``KRYPT_KALSHI_WS_URL``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections import deque
from typing import Awaitable, Callable, Optional

import cf_ws
import kalshi_auth
import latency
import ws_ssl

logger = logging.getLogger("kalshi_ws")

try:
    import websockets  # type: ignore
    _WS_IMPORT_OK = True
except Exception:  # pragma: no cover - websockets missing
    websockets = None  # type: ignore
    _WS_IMPORT_OK = False

# Dedicated WS hosts (recommended by the docs); the legacy app hosts still work.
_WS_BASES = {
    "production": "wss://external-api-ws.kalshi.com/trade-api/ws/v2",
}
_WS_PATH = "/trade-api/ws/v2"  # the signed path is constant across hosts

_DISABLED = os.environ.get("KRYPT_KALSHI_WS", "1").strip().lower() in (
    "0", "off", "false", "no",
)

# Account-wide channels carry no market filter — subscribed once on connect.
_ACCOUNT_CHANNELS = ("trade", "fill", "market_positions")
# A Paper account with "Live Kalshi data in Paper" on: market data only. The
# account's own fills and positions are never asked for there (the paper book
# is the account), and a message of theirs that arrived anyway is dropped.
_DATA_ONLY_CHANNELS = ("trade",)
_PRIVATE_TYPES = ("fill", "user_order", "market_position")
# cfbenchmarks_value is account-style too (no market filter; index_ids param
# instead) but OPTIONAL — subscribed only when the 15m spot feed is enabled.
_CF_CHANNEL = "cfbenchmarks_value"
# Market-scoped channels managed as one shared subscription (no per-message book
# to keep, so multi-market on a single sid is safe).
_MULTI_CHANNELS = ("ticker", "market_lifecycle_v2")

_TRADE_BUF_MAX = 8000
_RECONNECT_MAX_SEC = 60.0
_SILENT_TIMEOUT_SEC = 30.0  # no message for this long → force a reconnect
# Trade ring-buffer freshness. If no `trade` message has arrived on the socket
# for this long, recent_trades() returns None so the scanner REST-falls-back
# rather than serving a stale buffer. This guards the case where the account
# `trade` subscribe was dropped/NAK'd (or the channel half-dies) while ticker/
# orderbook traffic keeps the 30s silent-link watchdog from firing: the socket
# still looks "connected" yet no new trades arrive, silently starving the
# whale/momentum scanner. Generous vs. active-market trade rates.
_TRADE_STALE_SEC = 120.0
# Account-channel (re)subscribe retry. A channel counts as live only once the
# server ACKs it; until then _reconcile re-attempts it — at most
# _ACCOUNT_RESUB_MAX_TRIES times, spaced _ACCOUNT_RESUB_THROTTLE_SEC apart — so a
# dropped/NAK'd subscribe self-heals within the connection instead of leaving the
# feed dead until the next physical reconnect, without spamming the server.
_ACCOUNT_RESUB_THROTTLE_SEC = 10.0
_ACCOUNT_RESUB_MAX_TRIES = 4

# How long the server gets to answer a book command before it is sent again.
_OB_RETRY_SEC = 5.0
# Kalshi sends a book change at once and the ticker on a one-second flush. If
# the newest quote still differs from our book this long after the book's last
# message, the book has stopped following the market.
_BOOK_LAG_SEC = 3.0
# Every trade on Kalshi arrives on this socket, so a silence this long means the
# link is in doubt well before the watchdog above gives up on it.
_BOOK_SILENT_SEC = 5.0
# The price scale of the NO side of the book, said in every book subscribe
# (`use_yes_price`) and followed by the parser (`_no_leg`), so the two cannot
# disagree. Kalshi has two scales (docs.kalshi.com/getting_started/
# order_direction, asyncapi `use_yes_price`):
#   False: no-leg, the long-standing default. A no bid at 30c is sent as 0.30.
#   True:  yes-leg. The same level is sent as 0.70, the yes price it matches.
# The subscribe used to send neither, and Kalshi has announced that the default
# will flip to True and that the flag will then go, leaving True only. Read on
# the old scale, a yes-leg book puts the best no bid at the far end of the no
# side: a yes ask near zero, and stops priced off a no bid nobody is bidding.
# False asks BY NAME for the scale this parser was measured on (signed in over
# one close, 2026-12-25: the book's top agreed with the ticker on every one of
# 1,069 messages), so the flip of the default changes nothing here. True is
# the scale that survives the flag's removal too, and the parser reads it
# (tests/test_audit4_data.py), but nobody has seen a yes-leg book on a signed
# connection, and the crossed-book check below only catches a wrong scale when
# the yes bid is at or over the no bid: under 50c a book on the wrong scale
# looks fine and real stops would be priced off it. So: set this to True only
# after a signed session shows `_book_top` equal to the ticker's bid and ask
# with it on, and before Kalshi removes the flag.
_OB_YES_PRICE = False

FillCb = Callable[[dict], Optional[Awaitable]]
LifecycleCb = Callable[[dict], Optional[Awaitable]]
QuoteCb = Callable[[str, dict], None]  # sync, called per ticker frame — must be cheap
TradeCb = Callable[[dict], None]  # sync, called per trade frame — must be cheap
# (ticker, yes bid, yes ask in cents, their sizes, engine ms), when the top of a
# book changes. All None = this book can no longer be trusted. Sync, cheap.
BookCb = Callable[[str, Optional[float], Optional[float], Optional[float],
                   Optional[float], Optional[int]], None]

# Under steady message traffic recv() rarely times out, so the TimeoutError
# branch's _reconcile could STARVE — a just-entered position's book subscribe
# waited behind a busy tape. Reconcile at least this often regardless.
_RECONCILE_MIN_INTERVAL_SEC = 1.0


def _fp_or_none(v) -> Optional[float]:
    """Kalshi fixed-point count, or None when the field is absent/unreadable.

    Downstream, 0 and "not sent" mean very different things."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _cents(price_dollars) -> Optional[float]:
    """Dollars → cents at DECI-CENT resolution (1 decimal). The 15m crypto
    series use tapered_deci_cent pricing (0.1c ticks below 10c and above 90c —
    exactly the band the settlement sniper trades); quantizing to whole cents
    made a resting stop-loss look 'at the bid' while the true bid sat 0.1-0.5c
    lower, so the exit never filled (live-verified 2026-07-16). Whole-cent
    markets simply come out as x.0."""
    try:
        return round(float(price_dollars) * 100, 1)
    except (TypeError, ValueError):
        return None


def _no_leg(c: float) -> float:
    """A no-side level's price as the feed sent it → no-leg cents, the scale
    the local book keeps (best no bid = highest price, as REST gives it), so
    nothing that reads the book changes with the wire's scale."""
    return round(100 - c, 1) if _OB_YES_PRICE else c


def _top(bid: Optional[float], ask: Optional[float]) -> tuple:
    """Best yes prices with Kalshi's "nobody" (0 or 100) as None."""
    return tuple(p if p is not None and 0 < p < 100 else None for p in (bid, ask))


class _Client:
    def __init__(self) -> None:
        self.env: str = "production"
        self.connected: bool = False
        self._stop: bool = False
        self._task: Optional[asyncio.Task] = None
        self._ws = None
        self._gen: int = 0  # bumped to force a reconnect (e.g. env switch)
        self.data_only: bool = False  # this connection: a Paper account's, data alone
        self._id: int = 0
        self._loop_time: Callable[[], float] = lambda: 0.0
        self.last_msg_t: float = 0.0
        self.last_trade_msg_t: float = 0.0  # last `trade` frame (freshness gate)

        # desired vs live subscription state
        self.want_orderbook: set[str] = set()      # tickers needing a live book
        self.want_ticker: set[str] = set()
        self.want_lifecycle: set[str] = set()
        self._ob_sid: Optional[int] = None          # the one book subscription
        self._ob_seq: Optional[int] = None          # last seq seen on it
        self._ob_have: set[str] = set()             # markets asked for on it
        self._ob_wait: Optional[tuple[str, float]] = None  # unanswered (cmd, sent at)
        self._ob_hold: float = 0.0                  # refused: no new command before this
        self._multi_sids: dict[str, int] = {}       # channel -> sid
        self._multi_have: dict[str, set[str]] = {c: set() for c in _MULTI_CHANNELS}
        self._account_subbed: set[str] = set()      # ACKed account channels
        self._account_attempt: dict[str, float] = {}  # channel -> last subscribe t
        self._account_tries: dict[str, int] = {}     # channel -> attempts this conn
        self._inflight: dict[int, tuple] = {}       # cmd id -> (kind, key)

        # market-data state
        self.books: dict[str, dict[str, dict[int, float]]] = {}
        self._book_valid: dict[str, bool] = {}
        self._best: dict[str, dict[str, Optional[float]]] = {}  # best bid per side
        self._book_at: dict[str, float] = {}        # last book message per ticker
        self._quote_at: dict[str, float] = {}       # last ticker message per ticker
        self._snap_asked: dict[str, float] = {}     # awaited snapshot -> asked at
        self._ob_scale_warned: bool = False         # crossed book said once a connection
        self.quotes: dict[str, dict] = {}
        self.trades: deque = deque(maxlen=_TRADE_BUF_MAX)

        self.on_fill: Optional[FillCb] = None
        self.on_lifecycle: Optional[LifecycleCb] = None
        self.on_trade: Optional[TradeCb] = None
        self.on_quote: Optional[QuoteCb] = None
        self.on_book: Optional[BookCb] = None
        # CF Benchmarks value channel (the exact settlement index) — desired?
        self.want_cf: bool = False

    # ───────── lifecycle ─────────────────────────────────────────────

    def start(self, env: str, *, on_fill=None, on_lifecycle=None, on_trade=None,
              on_quote=None) -> None:
        if _DISABLED or not _WS_IMPORT_OK:
            if not _WS_IMPORT_OK and not _DISABLED:
                logger.warning("kalshi_ws: `websockets` not installed — staying on REST")
            return
        self.env = env if (env in _WS_BASES or env == "paper") else "production"
        self.on_fill = on_fill
        self.on_lifecycle = on_lifecycle
        self.on_trade = on_trade
        self.on_quote = on_quote
        self._stop = False
        loop = asyncio.get_event_loop()
        self._loop_time = loop.time
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._run(), name="kalshi_ws")
            logger.info(f"kalshi_ws: starting ({self.env})")

    async def stop(self) -> None:
        self._stop = True
        self._gen += 1
        await self._close_ws()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self.connected = False

    def set_env(self, env: str) -> None:
        env = env if (env in _WS_BASES or env == "paper") else "production"
        if env != self.env:
            self.env = env
            self._gen += 1  # force reconnect to the new host
            logger.info(f"kalshi_ws: env → {env}, reconnecting")
        elif self.connected and self.data_only and not _paper_feed_allowed():
            # The switch went off, or the key was removed: the connection the
            # user no longer wants closes within a pass, not at the next drop.
            self._gen += 1
            logger.info("kalshi_ws: live data in Paper switched off, disconnecting")

    def set_cf_enabled(self, enabled: bool) -> None:
        """Toggle the cfbenchmarks_value channel (the exact settlement index
        feed consumed by cf_ws). Retried by _subscribe_account when turned on
        mid-connection; turning OFF forces a reconnect so the server stops
        streaming ~1 msg/sec/index we'd just discard."""
        enabled = bool(enabled)
        if enabled == self.want_cf:
            return
        self.want_cf = enabled
        logger.info(f"kalshi_ws: cfbenchmarks_value → {'on' if enabled else 'off'}")
        if not enabled and self.connected:
            self._gen += 1
        elif enabled:
            # A capped earlier attempt (before the flag flipped) must not block
            # the fresh subscribe.
            self._account_tries.pop(_CF_CHANNEL, None)
            self._account_attempt.pop(_CF_CHANNEL, None)

    async def _close_ws(self) -> None:
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass

    # ───────── connection loop ───────────────────────────────────────

    async def _run(self) -> None:
        attempt = 0
        while not self._stop:
            gen = self._gen
            try:
                await self._connect_once(gen)
                attempt = 0  # clean exit (gen bump) → reconnect immediately
            except asyncio.CancelledError:
                raise
            except Exception as e:
                attempt += 1
                # Jitter de-syncs the user base so a Kalshi blip doesn't make
                # every installed bot reconnect on the same second.
                backoff = min(2.0 ** attempt, _RECONNECT_MAX_SEC)
                backoff *= random.uniform(0.75, 1.25)
                logger.warning(
                    f"kalshi_ws: disconnected ({type(e).__name__}: {e}); "
                    f"reconnect in {backoff:.0f}s"
                )
                self.connected = False
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    raise

    async def _connect_once(self, gen: int) -> None:
        # Paper dials only when the user switched live data on for it
        # (kalshi_auth.sign_data_feed_handshake signs the opening and nothing
        # else). Otherwise market data stays on public REST, labelled as such.
        # Asked of the signing module too: its mode changes first on a switch
        # to Paper, and a connection signed in that moment must be data-only.
        paper = self.env == "paper" or kalshi_auth.is_paper()
        # One key slot, the production pair, whichever mode asks.
        if (paper and not _paper_feed_allowed()) or not kalshi_auth.credentials_present():
            # No creds for this env yet — wait and let a later tick retry.
            await asyncio.sleep(5)
            return
        url = os.environ.get("KRYPT_KALSHI_WS_URL") or _WS_BASES["production"]
        headers = kalshi_auth.sign_data_feed_handshake()
        self.data_only = paper
        # ssl= is not decoration: a frozen macOS build has no usable OpenSSL
        # default verify paths, so the stock context fails every wss
        # handshake while REST keeps working. See python/ws_ssl.py.
        kwargs = dict(ping_interval=10, ping_timeout=10, close_timeout=5,
                      max_size=2 ** 23, ssl=ws_ssl.client_context())
        # websockets >=12 uses additional_headers; older uses extra_headers.
        try:
            conn = websockets.connect(url, additional_headers=headers, **kwargs)
        except TypeError:
            conn = websockets.connect(url, extra_headers=headers, **kwargs)

        # try/finally, not a trailing assignment: the silent-link watchdog
        # below exits with a bare `return` from INSIDE this block, so the
        # clean-up that used to sit after it was skipped entirely. The flag
        # stayed True with no socket, and orderbook()/ticker_quote() gate only
        # on it — so a >=30s-old book was served to the order path as live for
        # the length of the close plus the next connect. perps_ws.py:280 has
        # always had the try/finally; this is the same shape.
        try:
            async with conn as ws:
                try:
                    self._ws = ws
                    self.connected = True
                    self.last_msg_t = self._loop_time()
                    self._reset_sub_state()
                    logger.info(f"kalshi_ws: connected → {url}")
                    await self._subscribe_account(ws)
                    await self._reconcile(ws)
                    last_reconcile = self._loop_time()
                    while not self._stop and gen == self._gen:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            # idle tick: reconcile desired subs + watchdog the link
                            await self._reconcile(ws)
                            last_reconcile = self._loop_time()
                            if self._loop_time() - self.last_msg_t > _SILENT_TIMEOUT_SEC:
                                logger.warning("kalshi_ws: silent link — forcing reconnect")
                                return
                            continue
                        self.last_msg_t = self._loop_time()
                        try:
                            self._handle(json.loads(raw))
                        except Exception as e:
                            logger.debug(f"kalshi_ws: handle error: {e}")
                        # Under a busy tape recv() never times out, so the idle-branch
                        # reconcile above could starve for minutes — leaving a freshly
                        # entered position without its orderbook subscription (every
                        # stop-loss chase then paid the REST fallback) and gapped books
                        # un-resnapshotted. Reconcile on a floor cadence regardless.
                        if self._loop_time() - last_reconcile >= _RECONCILE_MIN_INTERVAL_SEC:
                            await self._reconcile(ws)
                            last_reconcile = self._loop_time()
                finally:
                    # Leaving this block runs the close handshake, and on a busy
                    # stream it takes the whole close_timeout: measured
                    # 2026-12-27, 5.06 s after the Paper switch went off, with
                    # the frozen books of all seven coins served as live for
                    # every one of them. Nothing is read from here on, so
                    # nothing may be served either.
                    self.connected = False
                    self._lose_books()
        finally:
            self.connected = False
            self._ws = None
            self._lose_books()

    def _reset_sub_state(self) -> None:
        # Subscriptions never survive a reconnect — clear live state; the books
        # are invalidated so reads REST-fall-back until fresh snapshots arrive.
        self._ob_closed()
        self._ob_hold = 0.0
        self._ob_scale_warned = False
        self._multi_sids.clear()
        for c in _MULTI_CHANNELS:
            self._multi_have[c] = set()
        self._account_subbed.clear()
        self._account_attempt.clear()
        self._account_tries.clear()
        self._inflight.clear()
        # Drop quotes for tickers we no longer care about (see _drop_book) —
        # kept-ticker quotes stay so the 15m WS fast path isn't cold across a
        # brief reconnect (they carry ts_ms; consumers gate on freshness).
        for t in [q for q in self.quotes if q not in self.want_ticker]:
            self.quotes.pop(t, None)
            self._quote_at.pop(t, None)
        # Drop the trade buffer too: a pre-reconnect trade must not be served as
        # "recent" after we reconnect (it would suppress the REST fallback while
        # the new connection's trade sub is still cold). recent_trades() returns
        # None until fresh WS trades arrive.
        self.trades.clear()
        self.last_trade_msg_t = 0.0

    # ───────── outbound commands ──────────────────────────────────────

    def _next_id(self) -> int:
        self._id += 1
        return self._id

    async def _send(self, ws, obj: dict) -> None:
        await ws.send(json.dumps(obj))

    async def _subscribe_account(self, ws) -> None:
        # Subscribe (and RETRY) the account-wide channels. A channel is live only
        # once the server ACKs it (_on_subscribed adds it to _account_subbed);
        # until then this re-attempts it — called on connect and again from every
        # _reconcile idle tick — throttled and attempt-capped so a dropped/NAK'd
        # subscribe (e.g. transient rate-limit on a reconnect) can't leave the
        # `trade` feed silently dead for the whole connection.
        now = self._loop_time()
        chans = ((_DATA_ONLY_CHANNELS if self.data_only else _ACCOUNT_CHANNELS)
                 + ((_CF_CHANNEL,) if self.want_cf else ()))
        for ch in chans:
            if ch in self._account_subbed:
                continue  # already ACKed / live
            last = self._account_attempt.get(ch)
            if last is not None and (now - last) < _ACCOUNT_RESUB_THROTTLE_SEC:
                continue  # an attempt is still in flight; give it time to ACK
            if self._account_tries.get(ch, 0) >= _ACCOUNT_RESUB_MAX_TRIES:
                continue  # gave up for this connection; freshness gate + REST cover it
            # Drop any stale in-flight record for this channel before re-sending.
            for cid in [c for c, kk in self._inflight.items() if kk == ("account", ch)]:
                self._inflight.pop(cid, None)
            cid = self._next_id()
            self._inflight[cid] = ("account", ch)
            self._account_attempt[ch] = now
            self._account_tries[ch] = self._account_tries.get(ch, 0) + 1
            params: dict = {"channels": [ch]}
            if ch == _CF_CHANNEL:
                # Index-filtered, not market-filtered; "all" and we map the
                # index ids we recognize (BRTI, <SYM>USD_RTI) to assets.
                params["index_ids"] = ["all"]
            await self._send(ws, {"id": cid, "cmd": "subscribe",
                                  "params": params})

    async def _reconcile(self, ws) -> None:
        """Bring live subscriptions in line with the desired market sets."""
        # Re-attempt any account channel that hasn't ACKed yet (throttled/capped).
        await self._subscribe_account(ws)
        await self._reconcile_books(ws)
        # ticker / lifecycle: one shared sub each, kept in sync via add/remove.
        await self._reconcile_multi(ws, "ticker", self.want_ticker)
        await self._reconcile_multi(ws, "market_lifecycle_v2", self.want_lifecycle)

    async def _ob_send(self, ws, cmd: str, params: dict, tickers=()) -> None:
        cid = self._next_id()
        self._inflight[cid] = ("ob", params.get("action") or cmd, tuple(tickers))
        await self._send(ws, {"id": cid, "cmd": cmd, "params": params})

    async def _reconcile_books(self, ws) -> None:
        """Keep the one orderbook subscription on exactly the wanted markets."""
        now, want = self._loop_time(), set(self.want_orderbook)
        for t in self._ob_have - want:
            self._drop_book(t)
        if self._ob_wait is not None and now - self._ob_wait[1] < _OB_RETRY_SEC:
            return   # until Kalshi answers we do not know what the subscription is
        self._ob_wait = None
        if now < self._ob_hold:
            return
        sid = self._ob_sid
        if sid is None:
            if want:
                self._ob_wait = ("subscribe", now)
                self._ob_asked(want, now)
                await self._ob_send(ws, "subscribe", {
                    "channels": ["orderbook_delta"], "market_tickers": sorted(want),
                    "use_yes_price": _OB_YES_PRICE}, want)
            return
        if not want:
            # The next subscribe waits for the 'unsubscribed' reply: before it,
            # Kalshi would apply the subscribe to the one that is going away.
            self._ob_wait = ("unsubscribe", now)
            self._ob_have = set()
            await self._ob_send(ws, "unsubscribe", {"sids": [sid]})
            return
        # Add before delete, so the subscription is never empty in between.
        for action, tickers in (("add_markets", want - self._ob_have),
                                ("delete_markets", self._ob_have - want)):
            if tickers:
                await self._ob_send(ws, "update_subscription", {
                    "sids": [sid], "market_tickers": sorted(tickers), "action": action}, tickers)
        self._ob_asked(want - self._ob_have, now)
        self._ob_have = want
        # Every wanted market without a trusted book, whatever cost it that.
        due = [t for t in sorted(want) if not self._book_valid.get(t)
               and now - self._snap_asked.get(t, -_OB_RETRY_SEC) >= _OB_RETRY_SEC]
        # All together first. A market that got no answer is asked for alone, so
        # one that Kalshi refuses cannot keep the others without a book.
        first = [t for t in due if t not in self._snap_asked]
        for group in ([first] if first else []) + [[t] for t in due if t in self._snap_asked]:
            await self._ob_send(ws, "update_subscription", {
                "sids": [sid], "market_tickers": group, "action": "get_snapshot"}, group)
        self._snap_asked.update((t, now) for t in due)

    def _ob_asked(self, tickers: set[str], now: float) -> None:
        """Kalshi sends a snapshot for each newly named market by itself."""
        self._ob_have = self._ob_have | tickers
        self._snap_asked.update((t, now) for t in tickers)

    async def _reconcile_multi(self, ws, channel: str, want: set[str]) -> None:
        have = self._multi_have[channel]
        sid = self._multi_sids.get(channel)
        if not want:
            if sid:
                cid = self._next_id()
                await self._send(ws, {"id": cid, "cmd": "unsubscribe",
                                      "params": {"sids": [sid]}})
                self._multi_sids.pop(channel, None)
                self._multi_have[channel] = set()
            return
        if sid is None:
            cid = self._next_id()
            self._inflight[cid] = ("multi", channel)
            await self._send(ws, {"id": cid, "cmd": "subscribe",
                                  "params": {"channels": [channel],
                                             "market_tickers": sorted(want)}})
            self._multi_have[channel] = set(want)
            return
        add = sorted(want - have)
        rem = sorted(have - want)
        if add:
            cid = self._next_id()
            await self._send(ws, {"id": cid, "cmd": "update_subscription",
                                  "params": {"sids": [sid], "market_tickers": add,
                                             "action": "add_markets"}})
        if rem:
            cid = self._next_id()
            await self._send(ws, {"id": cid, "cmd": "update_subscription",
                                  "params": {"sids": [sid], "market_tickers": rem,
                                             "action": "delete_markets"}})
        if add or rem:
            self._multi_have[channel] = set(want)

    # ───────── inbound dispatch ───────────────────────────────────────

    def _handle(self, m: dict) -> None:
        t = m.get("type")
        if t in _PRIVATE_TYPES and (self.data_only or kalshi_auth.is_paper()):
            # Never asked for on a Paper connection. Also the last message of a
            # Live connection that is closing because the app went to Paper:
            # the real account's fills are not the paper book's business.
            return
        if t in ("orderbook_delta", "trade", "ticker", "orderbook_snapshot"):
            # When Kalshi queued it. Without that field only a trade is known to
            # be sent at once; a ticker's own stamp can be a second old.
            sent = m.get("sending_ts_ms")
            if not sent and t == "trade":
                sent = (m.get("msg") or {}).get("ts_ms")
            if sent:
                latency.note_feed(sent)
        if t == "subscribed":
            self._on_subscribed(m)
        elif t == "orderbook_snapshot":
            self._on_snapshot(m)
        elif t == "orderbook_delta":
            self._on_delta(m)
        elif t == "ticker":
            self._on_ticker(m)
        elif t == "trade":
            self._on_trade(m)
        elif t in ("fill", "user_order"):
            self._on_fill(m)
        elif t == "market_lifecycle_v2":
            self._on_lifecycle(m)
        elif t == "cfbenchmarks_value":
            cf_ws.handle_message(m)  # exact settlement index → 15m model state
        elif t == "cfbenchmarks_value_indexlist":
            pass  # discovery reply — we subscribe ["all"] and filter by id
        elif t == "market_position":
            pass  # position deltas — REST reconcile remains the source of truth
        elif t == "error":
            msg = m.get("msg") or {}
            logger.debug(f"kalshi_ws: server error {msg.get('code')}: {msg.get('msg')}")
            # A refused subscribe must release its reservation, or it is never
            # retried for the connection's lifetime.
            cid = m.get("id")
            cmd = self._inflight.pop(cid, None) if cid is not None else None
            if cmd and cmd[0] == "ob":
                self._ob_refused(cmd[1], cmd[2], msg.get("code"))
            elif cmd and cmd[0] == "multi":
                self._multi_have[cmd[1]] = set()
            if self._ob_reply(m) and cmd is None:
                # The subscription itself failed; 'unsubscribed' follows.
                self._lose_books()
        elif t == "ok":
            self._on_ok(m)
        elif t == "unsubscribed":
            self._on_unsubscribed(m)

    def _on_subscribed(self, m: dict) -> None:
        cid = m.get("id")
        cmd = self._inflight.pop(cid, None) if cid is not None else None
        if not cmd:
            return
        kind, key = cmd[:2]
        if kind == "account":
            # Matched by our own echoed command id, so mark live regardless of
            # whether an account ack carries a sid (market subs need the sid).
            self._account_subbed.add(key)
            return
        sid = (m.get("msg") or {}).get("sid")
        if sid is None:
            return
        if kind == "ob":
            self._ob_opened(sid)
        elif kind == "multi":
            self._multi_sids[key] = sid

    # ── the order book subscription ──

    def _ob_opened(self, sid: int) -> None:
        if sid != self._ob_sid:
            self._ob_sid, self._ob_seq = sid, None
        self._ob_wait = None

    def _ob_closed(self) -> None:
        self._lose_books()
        self._ob_sid = self._ob_seq = self._ob_wait = None
        self._ob_have = set()
        self._snap_asked.clear()

    def _on_ok(self, m: dict) -> None:
        cid = m.get("id")
        cmd = self._inflight.pop(cid, None) if cid is not None else None
        if cmd and cmd[0] == "ob" and cmd[1] == "subscribe" and m.get("sid"):
            # Our first subscribe did arrive and only its reply was lost. No
            # snapshots follow this one; _reconcile_books asks for them.
            self._ob_opened(m["sid"])
        if not self._ob_reply(m) or not cmd or cmd[1] not in ("add_markets", "delete_markets"):
            return
        # The reply lists every market still streaming. A book that is not on it
        # gets no more changes.
        listed = (m.get("msg") or {}).get("market_tickers")
        if listed:
            for t in self._ob_have.difference(listed):
                self._lose_book(t)

    def _on_unsubscribed(self, m: dict) -> None:
        self._inflight.pop(m.get("id"), None)
        sid = m.get("sid")
        if sid is None:
            return
        if sid == self._ob_sid:
            if self._ob_wait is None:   # Kalshi ended it, not us
                self._ob_hold = self._loop_time() + _OB_RETRY_SEC
            self._ob_closed()
        for channel, s in list(self._multi_sids.items()):
            if s == sid:
                self._multi_sids.pop(channel)
                self._multi_have[channel] = set()

    def _ob_refused(self, action: str, tickers: tuple, code) -> None:
        if code == 7 or action == "subscribe":   # 7 = no such subscription
            self._ob_closed()
        elif action == "add_markets":
            for t in tickers:
                self._drop_book(t)
            self._ob_have = self._ob_have.difference(tickers)
        if action in ("subscribe", "add_markets"):
            self._ob_hold = self._loop_time() + _OB_RETRY_SEC

    def _ob_reply(self, m: dict) -> bool:
        """Count a reply that belongs to the book subscription, if it does. A
        reply may repeat the last number; only a jump forward means a loss."""
        if self._ob_sid is None or m.get("sid") != self._ob_sid:
            return False
        seq = int(m.get("seq") or 0)
        if seq and (self._ob_seq is None or seq > self._ob_seq):
            self._ob_in_order(seq)
        return True

    def _ob_in_order(self, seq: int) -> bool:
        """False when a message was missed. Everything on the subscription
        shares one count, so the lost message may belong to ANY market: no book
        can be trusted until Kalshi sends it again."""
        prev, self._ob_seq = self._ob_seq, seq
        if seq and prev in (None, seq - 1):
            return True
        logger.debug(f"kalshi_ws: book seq gap ({prev}→{seq}); asking for every book again")
        self._lose_books()
        return False

    def _ob_message(self, m: dict) -> bool:
        """Is this snapshot or delta from the live subscription?"""
        sid = m.get("sid")
        if self._ob_sid is None and sid and self._ob_wait and self._ob_wait[0] == "subscribe":
            self._ob_opened(sid)        # it overtook the 'subscribed' reply
        return sid is not None and sid == self._ob_sid

    def _tell_book(self, *args) -> None:
        # Same contract as on_quote: a recorder's bug must not cost us the book.
        if self.on_book is not None:
            try:
                self.on_book(*args)
            except Exception as e:
                logger.debug(f"kalshi_ws: on_book cb error: {e}")

    def _tell_top(self, t: str, ts_ms) -> None:
        if self.on_book is None:
            return
        book, best = self.books[t], self._best[t]
        self._tell_book(t, *self._book_top(t), book["yes"].get(best["yes"]),
                        book["no"].get(best["no"]), ts_ms)

    def _book_top(self, t: str) -> tuple:
        yes, no = self._best[t]["yes"], self._best[t]["no"]
        return _top(yes, None if no is None else round(100 - no, 1))

    def _lose_book(self, t: str) -> None:
        if self._book_valid.get(t):
            self._book_valid[t] = False
            self._tell_book(t, None, None, None, None, None)

    def _lose_books(self) -> None:
        for t in list(self._book_valid):
            self._lose_book(t)

    def _drop_book(self, t: str) -> None:
        self._lose_book(t)
        for d in (self.books, self._book_valid, self._best, self._book_at,
                  self._quote_at, self._snap_asked):
            d.pop(t, None)
        # The quote cache was never pruned: with 15m crypto that's a new ticker
        # per asset per 15 minutes forever (~20k entries/month). A ticker being
        # dropped from the book set is also done as a quote consumer.
        self.quotes.pop(t, None)

    def _on_snapshot(self, m: dict) -> None:
        msg = m.get("msg") or {}
        t = msg.get("market_ticker")
        if not self._ob_message(m):
            return
        self._inflight.pop(m.get("id"), None)
        # A gap costs the other books. A snapshot is whole by itself.
        self._ob_in_order(int(m.get("seq") or 0))
        if t not in self._ob_have or t not in self.want_orderbook:
            return
        book: dict = {"yes": {}, "no": {}}
        try:
            for side, key in (("yes", "yes_dollars_fp"), ("no", "no_dollars_fp")):
                for price, size in msg.get(key) or []:
                    if float(size) > 0:
                        c = round(float(price) * 100, 1)
                        book[side][c if side == "yes" else _no_leg(c)] = round(float(size), 2)
        except (TypeError, ValueError):
            self._lose_book(t)          # a level we cannot read: not a whole book
            return
        best = {side: max(book[side], default=None) for side in book}
        if None not in best.values() and round(best["yes"] + best["no"], 1) >= 100:
            # A yes bid and a no bid that add up to a dollar would have traded:
            # no book stands like that. It is what a no side on the OTHER price
            # scale looks like (_OB_YES_PRICE), so this is not the market.
            # Refused, the caller reads REST, and it is asked for again.
            if not self._ob_scale_warned:
                self._ob_scale_warned = True
                logger.warning(
                    f"kalshi_ws: the order book of {t} arrived crossed (yes bid {best['yes']}c, "
                    f"no bid {best['no']}c), so the feed's no side is probably on the other price "
                    "scale (use_yes_price). Books like this are not used; prices come from REST.")
            self._lose_book(t)
            return
        self.books[t] = book
        self._best[t] = best
        self._book_at[t] = self._loop_time()
        self._book_valid[t] = True
        self._snap_asked.pop(t, None)
        self._tell_top(t, None)

    def _on_delta(self, m: dict) -> None:
        if not self._ob_message(m) or not self._ob_in_order(int(m.get("seq") or 0)):
            return
        msg = m.get("msg") or {}
        t = msg.get("market_ticker")
        if t not in self._ob_have or not self._book_valid.get(t):
            return  # no trusted snapshot yet — ignore until one arrives
        side = msg.get("side")
        c, change = _cents(msg.get("price_dollars")), _fp_or_none(msg.get("delta_fp"))
        if side == "no" and c is not None:
            c = _no_leg(c)
        levels = self.books[t].get(side)
        # Rounded to Kalshi's two decimals: a float remainder of 1e-14 contracts
        # would stay behind as a best bid that nobody is bidding.
        size = (None if levels is None or c is None or change is None
                else round(levels.get(c, 0.0) + change, 2))
        if size is None or size < 0:
            self._lose_book(t)          # unreadable, or it does not fit our book
            return
        best = self._best[t]
        old = best[side]
        if size > 0:
            levels[c] = size
            if old is None or c > old:
                best[side] = c
        else:
            levels.pop(c, None)
            if c == old:
                best[side] = max(levels, default=None)
        self._book_at[t] = self._loop_time()
        if old is None or c >= old:
            self._tell_top(t, msg.get("ts_ms"))

    def _book_current(self, t: str) -> bool:
        """Can this book be shown to be the market as it is now? Exits are
        priced from it, so any doubt means no: the caller then asks REST."""
        if not self.connected or not self._book_valid.get(t) or t not in self._ob_have:
            return False
        now = self._loop_time()
        if now - self.last_msg_t > _BOOK_SILENT_SEC:
            return False
        q, at = self.quotes.get(t), self._book_at[t]
        if (q is not None and now - at > _BOOK_LAG_SEC and self._quote_at.get(t, -1.0) >= at
                and _top(q["yes_bid_cents"], q["yes_ask_cents"]) != self._book_top(t)):
            logger.debug(f"kalshi_ws: book of {t} stopped following its quote")
            self._lose_book(t)
            return False
        return True

    def _on_ticker(self, m: dict) -> None:
        msg = m.get("msg") or {}
        t = msg.get("market_ticker")
        if not t:
            return
        self.quotes[t] = {
            "yes_bid_cents": _cents(msg.get("yes_bid_dollars")),
            "yes_ask_cents": _cents(msg.get("yes_ask_dollars")),
            "last_cents": _cents(msg.get("price_dollars")),
            # Absent must not become 0: a ticker message that omits volume_fp
            # would publish a confident 0, and terminal._apply_live_quote overwrites
            # the REST volume with any non-None value — so a market with real
            # volume would render "0" attributed to our own websocket. Absent
            # stays absent; the REST read then survives.
            "volume": _fp_or_none(msg.get("volume_fp")),
            "open_interest": _fp_or_none(msg.get("open_interest_fp")),
            "ts_ms": msg.get("ts_ms") or 0,
            "yes_bid_size": _fp_or_none(msg.get("yes_bid_size_fp")),
            "yes_ask_size": _fp_or_none(msg.get("yes_ask_size_fp")),
            # When Kalshi sent this, up to a second after ts_ms; None if unsaid.
            "sent_ms": m.get("sending_ts_ms"),
        }
        self._quote_at[t] = self._loop_time()
        self._book_current(t)   # a frozen book is found here, before an exit reads it
        # Same contract as on_trade: a recorder's bug must not cost us a quote.
        if self.on_quote is not None:
            try:
                self.on_quote(t, self.quotes[t])
            except Exception as e:
                logger.debug(f"kalshi_ws: on_quote cb error: {e}")

    def _on_trade(self, m: dict) -> None:
        msg = m.get("msg") or {}
        t = msg.get("market_ticker")
        if not t:
            return
        # Stamp trade-channel liveness (drives recent_trades' freshness gate).
        self.last_trade_msg_t = self._loop_time()
        # Match the REST /markets/trades shape the scanner consumes (it already
        # reads count_fp / yes_price_dollars / taker_side). REST calls it `ticker`.
        trade = {
            "trade_id": msg.get("trade_id", ""),
            "ticker": t,
            "count_fp": msg.get("count_fp", "0"),
            "yes_price_dollars": msg.get("yes_price_dollars", "0"),
            "no_price_dollars": msg.get("no_price_dollars", "0"),
            # `taker_side` is deprecated; `taker_outcome_side` says the same (yes/no).
            # Copied alone, the day the old name goes the live tape records no trades.
            "taker_side": msg.get("taker_side") or msg.get("taker_outcome_side") or "",
            # Carried through because the whale scanner PREFERS this tape over
            # REST — a flag that only survived the REST path would leave the
            # primary one unfiltered, which is the same as not filtering.
            "is_block_trade": bool(msg.get("is_block_trade")),
            "created_time": msg.get("ts_ms") or msg.get("ts") or "",
            # LOCAL arrival stamp — when OUR socket received the print, not
            # when Kalshi says it happened. This is the one timestamp no hosted
            # competitor can show, and the terminal's tape renders it alongside
            # the exchange stamp so the user can see indexer lag directly.
            "observed_ms": int(time.time() * 1000),
        }
        self.trades.append(trade)
        # Event hook (whale-sized trades wake the scanner instead of waiting out
        # its timer). Sync + cheap by contract; errors never poison the feed.
        if self.on_trade is not None:
            try:
                self.on_trade(trade)
            except Exception as e:
                logger.debug(f"kalshi_ws: on_trade cb error: {e}")

    def _on_fill(self, m: dict) -> None:
        if self.on_fill is None:
            return
        try:
            res = self.on_fill(m.get("msg") or {})
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)
        except Exception as e:
            logger.debug(f"kalshi_ws: on_fill cb error: {e}")

    def _on_lifecycle(self, m: dict) -> None:
        if self.on_lifecycle is None:
            return
        try:
            res = self.on_lifecycle(m.get("msg") or {})
            if asyncio.iscoroutine(res):
                asyncio.create_task(res)
        except Exception as e:
            logger.debug(f"kalshi_ws: on_lifecycle cb error: {e}")

    # ───────── desired-subscription setters (called from the loop) ────

    def set_orderbook_markets(self, tickers) -> None:
        self.want_orderbook = {t for t in tickers if t}

    def set_ticker_markets(self, tickers) -> None:
        self.want_ticker = {t for t in tickers if t}

    def add_ticker_markets(self, tickers) -> None:
        """UNION extra tickers into the ticker set without clobbering what the
        main loop already wants — so a secondary consumer (e.g. the HF recorder)
        can ensure its markets are subscribed without dropping held tickers.
        The main loop's periodic set_ticker_markets still owns the baseline."""
        self.want_ticker |= {t for t in tickers if t}

    def add_orderbook_markets(self, tickers) -> None:
        """UNION extra tickers into the orderbook set — same contract as
        add_ticker_markets. The terminal's open market page uses this so
        watching a market does not clobber the executor's held tickers; the
        main loop's periodic set_orderbook_markets still owns the baseline
        (and re-unions the terminal's set every pass)."""
        self.want_orderbook |= {t for t in tickers if t}

    def set_lifecycle_markets(self, tickers) -> None:
        self.want_lifecycle = {t for t in tickers if t}

    # ───────── sync read APIs (consumed by kalshi_api / scanner) ──────

    def orderbook(self, ticker: str) -> Optional[dict]:
        """Live book as {"yes":[[cents,size]...],"no":[[cents,size]...]} or None
        when it cannot be shown to be current (see _book_current) — callers
        then REST-fall-back. Best bid on a side = max price (matches REST)."""
        if not self._book_current(ticker):
            return None
        b = self.books[ticker]
        return {
            "yes": [[c, s] for c, s in b["yes"].items()],
            "no": [[c, s] for c, s in b["no"].items()],
        }

    def best_bid_cents(self, ticker: str, side: str) -> Optional[float]:
        if side not in ("yes", "no") or not self._book_current(ticker):
            return None
        return self._best[ticker][side]

    def ticker_quote(self, ticker: str) -> Optional[dict]:
        return self.quotes.get(ticker) if self.connected else None

    def recent_trades(self, limit: int = 1000) -> Optional[list]:
        """Newest-first recent trades in the REST /markets/trades shape, or None
        when the buffer is cold OR stale — so the scanner REST-falls-back on
        startup and whenever the `trade` channel has gone quiet on the socket
        (dropped/NAK'd sub, half-dead channel) even though we're still
        'connected'. Never serve a stale buffer as if it were live."""
        if not self.connected or not self.trades:
            return None
        if self._loop_time() - self.last_trade_msg_t > _TRADE_STALE_SEC:
            return None
        out = list(self.trades)[-limit:]
        out.reverse()
        return out

    def stats(self) -> dict:
        return {
            "enabled": not _DISABLED and _WS_IMPORT_OK,
            "connected": self.connected,
            "env": self.env,
            "dataOnly": bool(self.connected and self.data_only),
            "paperOn": kalshi_auth.paper_data_feed(),
            "books": sum(1 for v in self._book_valid.values() if v),
            "orderbookSubs": len(self._ob_have),
            "tickerCache": len(self.quotes),
            "tradeBuf": len(self.trades),
            "lastMsgAgeSec": round(max(0.0, self._loop_time() - self.last_msg_t), 1)
            if self.connected else None,
        }


def _paper_feed_allowed() -> bool:
    """Paper may hold the connection: the user's switch is on and a key is saved."""
    return kalshi_auth.paper_data_feed() and kalshi_auth.credentials_present()


_client = _Client()

# Module-level delegators (the rest of the bot imports these).
def start(env: str, *, on_fill=None, on_lifecycle=None, on_trade=None, on_quote=None) -> None:
    _client.start(env, on_fill=on_fill, on_lifecycle=on_lifecycle, on_trade=on_trade,
                  on_quote=on_quote)


async def stop() -> None:
    await _client.stop()


def set_env(env: str) -> None:
    _client.set_env(env)


def set_on_book(cb: Optional[BookCb]) -> None:
    _client.on_book = cb


def set_cf_enabled(enabled: bool) -> None:
    _client.set_cf_enabled(enabled)


def is_connected() -> bool:
    return _client.connected


def set_orderbook_markets(tickers) -> None:
    _client.set_orderbook_markets(tickers)


def set_ticker_markets(tickers) -> None:
    _client.set_ticker_markets(tickers)


def add_ticker_markets(tickers) -> None:
    _client.add_ticker_markets(tickers)


def add_orderbook_markets(tickers) -> None:
    _client.add_orderbook_markets(tickers)


def set_lifecycle_markets(tickers) -> None:
    _client.set_lifecycle_markets(tickers)


def orderbook(ticker: str) -> Optional[dict]:
    return _client.orderbook(ticker)


def best_bid_cents(ticker: str, side: str) -> Optional[float]:
    return _client.best_bid_cents(ticker, side)


def ticker_quote(ticker: str) -> Optional[dict]:
    return _client.ticker_quote(ticker)


def recent_trades(limit: int = 1000) -> Optional[list]:
    return _client.recent_trades(limit)


def stats() -> dict:
    return _client.stats()
