"""Telegram transport: long polling.

Simpler than Discord in every way — plain HTTPS, no gateway, no intents, and
`getUpdates` blocks server-side so idle costs one held request rather than a
poll loop. httpx is already a dependency, so this adds nothing to the build.

── Pairing ─────────────────────────────────────────────────────────────────
Discord has a stable user id you can read off your own profile and type into
the app. Telegram does not really: the number you need is a CHAT id, most
people cannot find it, and the obvious workaround — "accept the first person
who messages the bot" — hands control to whoever finds the bot first.

So the app shows a short code, you send `pair <code>` to your bot, and the chat
id that used the code is bound. The code is single-use and expires in ten
minutes; until one is claimed, the bot answers nothing to anyone. After
pairing, every message from any other chat is dropped.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Optional

import httpx

import kalshi_api

logger = logging.getLogger("remote.telegram")

API = "https://api.telegram.org"
POLL_TIMEOUT = 25          # seconds Telegram holds the request open
# sendMessage has its own, short limit. It used to share the client's 35 s
# long-poll timeout, so one message to a slow or unreachable Telegram held its
# caller for 35 s; a caller in the rules pass was the next stop loss.
SEND_TIMEOUT = 5.0
# The longest "retry after" a send waits out before giving up. Telegram can ask
# for minutes after a flood; a reply that late is worse than a stated failure.
MAX_RATE_WAIT = 10.0
_RECONNECT_MIN = 2.0
_RECONNECT_MAX = 60.0


class TelegramBot:
    def __init__(self) -> None:
        self.token: str = ""
        self.chat_id: str = ""
        self.task: Optional[asyncio.Task] = None
        self.connected = False
        self.last_error: Optional[str] = None
        self.last_message_at: Optional[float] = None
        self.bot_name: Optional[str] = None
        self._offset = 0
        self._stop = asyncio.Event()
        self._client: Optional[httpx.AsyncClient] = None
        self._on_command: Optional[Callable] = None
        self._on_paired: Optional[Callable] = None
        self._check_code: Optional[Callable] = None

    def start(self, token: str, chat_id: str, on_command: Callable,
              check_code: Callable, on_paired: Callable) -> None:
        if self.task and not self.task.done():
            return
        self.token = (token or "").strip()
        self.chat_id = (chat_id or "").strip()
        self._on_command = on_command
        self._check_code = check_code
        self._on_paired = on_paired
        self._stop = asyncio.Event()
        self.task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
        self.task = None
        self.connected = False
        if self._client is not None and not self._client.is_closed:
            try:
                await self._client.aclose()
            except Exception:
                pass
        self._client = None

    def status(self) -> dict:
        return {
            "configured": bool(self.token),
            "paired": bool(self.chat_id),
            "running": bool(self.task and not self.task.done()),
            "connected": self.connected,
            "botName": self.bot_name,
            "lastError": self.last_error,
            "lastMessageAt": self.last_message_at,
        }

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=POLL_TIMEOUT + 10,
                event_hooks=kalshi_api.counting_hooks(),
            )
        return self._client

    async def _call(self, method: str, *, _timeout: Optional[float] = None,
                    _retry_429: bool = False, **params) -> Any:
        c = await self._http()
        kw = {} if _timeout is None else {"timeout": _timeout}
        for attempt in (0, 1):
            try:
                r = await c.post(f"{API}/bot{self.token}/{method}", json=params, **kw)
            except Exception as e:
                self.last_error = f"{method}: {e}"
                return None
            # Rate limited: Telegram says how long to wait. Wait that long ONCE
            # and resend. A 429 used to be handled like any other failure, so a
            # reply or an alert sent during a burst was simply lost.
            if r.status_code == 429 and _retry_429 and attempt == 0:
                wait = _retry_after(r)
                if wait is not None and wait <= MAX_RATE_WAIT:
                    await asyncio.sleep(wait)
                    continue
            break
        if r.status_code >= 400:
            body = r.text[:160]
            self.last_error = f"{method}: HTTP {r.status_code} {body}"
            if r.status_code == 401:
                self.last_error = "Telegram rejected the bot token."
            elif r.status_code == 429:
                self.last_error = (
                    "Telegram is rate limiting this bot, so a message was not "
                    "sent. It clears by itself; send fewer messages at once.")
            elif r.status_code == 409:
                # Telegram allows exactly one getUpdates consumer per token.
                # Raw, this surfaces as "HTTP 409 Conflict", which tells the
                # user nothing about the actual cause: a second copy of the app
                # (or another bot process) polling the same token.
                self.last_error = (
                    "Another program is already using this Telegram bot token "
                    "— Telegram allows only one. Close the other copy of Krypt "
                    "Trader, or make a second bot with @BotFather.")
            return None
        try:
            data = r.json()
        except Exception:
            return None
        return data.get("result") if data.get("ok") else None

    async def send(self, text: str, chat: Optional[str] = None) -> bool:
        target = chat or self.chat_id
        if not target:
            return False
        for chunk in _chunks(text, 3900):     # Telegram's limit is 4096
            res = await self._call("sendMessage", _timeout=SEND_TIMEOUT,
                                   _retry_429=True, chat_id=target, text=chunk,
                                   disable_web_page_preview=True)
            if res is None:
                return False
        return True

    async def _run(self) -> None:
        backoff = _RECONNECT_MIN
        me = await self._call("getMe")
        if me:
            self.bot_name = me.get("username")
            self.connected = True
            self.last_error = None
        while not self._stop.is_set():
            try:
                updates = await self._call(
                    "getUpdates", offset=self._offset, timeout=POLL_TIMEOUT,
                    allowed_updates=["message"])
                if updates is None:
                    self.connected = False
                    await asyncio.sleep(backoff)
                    backoff = min(_RECONNECT_MAX, backoff * 2)
                    continue
                self.connected = True
                backoff = _RECONNECT_MIN
                for u in updates:
                    self._offset = max(self._offset, int(u.get("update_id", 0)) + 1)
                    await self._handle(u)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.connected = False
                self.last_error = str(e)
                logger.info("telegram poll: %s", e)
                await asyncio.sleep(backoff)
                backoff = min(_RECONNECT_MAX, backoff * 2)

    async def _handle(self, update: dict) -> None:
        msg = update.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        text = (msg.get("text") or "").strip()
        if not chat_id or not text:
            return

        # Only one-to-one chats. A group has other members in it, and this bot
        # answers questions about someone's money.
        if chat.get("type") != "private":
            return

        if not self.chat_id:
            # Unpaired: the ONLY thing that works is claiming the code. Every
            # other message gets a generic line that tells a stranger nothing
            # about what this bot is attached to.
            parts = text.split()
            cmd = parts[0].lstrip("/").lower() if parts else ""
            if cmd == "pair" and len(parts) > 1 and self._check_code:
                if self._check_code(parts[1]):
                    self.chat_id = chat_id
                    if self._on_paired:
                        self._on_paired(chat_id)
                    # Not the chat id: it is the user's Telegram identity,
                    # and this log is what Copy diagnostics pastes into a
                    # support chat (which masks the same id as "(paired)").
                    logger.info("telegram: paired with a chat")
                    await self.send(
                        "Paired. This chat can now reach your terminal.\n"
                        "Send 'help' for what it can do.", chat=chat_id)
                    return
                await self.send("That pairing code is not valid.", chat=chat_id)
                return
            await self.send(
                "This bot is not paired. Open Krypt Trader, go to Remote, and "
                "send the code it shows you as:  pair CODE", chat=chat_id)
            return

        if chat_id != self.chat_id:
            return                            # someone else found the bot

        self.last_message_at = time.time()
        if self._on_command is None:
            return
        try:
            reply = await self._on_command(text, f"telegram:{chat_id}")
        except Exception as e:
            logger.warning("telegram command failed: %s", e)
            reply = f"That failed: {e}"
        if reply:
            await self.send(reply)


def _retry_after(r) -> Optional[float]:
    """Seconds a 429 said to wait, or None when it did not say. Telegram puts
    it in the body (parameters.retry_after); the header is the fallback."""
    v = None
    try:
        v = ((r.json() or {}).get("parameters") or {}).get("retry_after")
    except Exception:
        v = None
    if v is None:
        v = r.headers.get("retry-after")
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v >= 0 else None


def _chunks(text: str, size: int):
    if len(text) <= size:
        yield text
        return
    buf = ""
    for line in text.splitlines(keepends=True):
        # One line longer than the limit cannot be saved by breaking between
        # lines: it went out whole, the API refused it (HTTP 400), and the
        # whole message was lost. Cut such a line by length.
        while len(line) > size:
            if buf:
                yield buf
                buf = ""
            yield line[:size]
            line = line[size:]
        if len(buf) + len(line) > size:
            if buf:
                yield buf
            buf = line
        else:
            buf += line
    if buf:
        yield buf


BOT = TelegramBot()
