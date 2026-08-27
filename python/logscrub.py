"""Keep credentials out of the logs.

This matters more now than it did. The app holds a Kalshi API key, an RSA
private key, a Discord bot token and a Telegram bot token — and it is about to
be handed to beta users who will, reasonably, paste their logs into a chat
window when something breaks. A log line is the most likely way a secret
escapes this app, and it escapes to exactly the people trying to help.

Two independent passes, because each catches what the other misses:

  * **By value.** The literal secrets currently loaded are redacted wherever
    they appear, whatever the surrounding text. This is exact and catches a
    token logged by a library we do not control.
  * **By shape.** Discord and Telegram token patterns, PEM private-key blocks
    and bearer headers are redacted even when the value is one we have never
    seen — a token the user pasted into the wrong box, or a second account's.

Deliberately NOT scrubbed: bare UUIDs. Kalshi order ids are UUIDs and they are
the single most useful thing in a trading log; blanket-redacting them would
make every bug report unreadable to save nothing, since the API key is caught
by value anyway.
"""
from __future__ import annotations

import logging
import re
from typing import Iterable

REDACTED = "[redacted]"

# Discord bot token: base64ish id . timestamp . hmac
_DISCORD = re.compile(r"\b[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,40}\b")
# Telegram bot token: <numeric id>:<35 char secret>
_TELEGRAM = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,45}\b")
# Any PEM private key, however it got into a string.
_PEM = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.S)
# Authorization headers, in case a client ever logs its own request.
#
# Two patterns, because `Authorization: Bot <token>` puts the SCHEME between the
# header name and the value. A single "name, colon, one word" rule matched only
# the word "Bot" and left the token in the clear — caught by test.
_AUTH_HEADER = re.compile(r"(?i)\b(authorization|x-api-key)\s*[:=]\s*\S.*")
_SCHEME_TOKEN = re.compile(r"(?i)\b(?:bearer|bot)\s+[A-Za-z0-9._\-]{8,}")
# Telegram puts the token in the URL PATH, so a logged request line leaks it.
_TG_URL = re.compile(r"(api\.telegram\.org/bot)[^/\s]+")

# Discord webhook URL. Unlike a bot token this has no distinctive shape of its
# own — the credential IS the last path segment — so only the surrounding URL
# identifies it. The webhook a user pastes into Settings is never registered as
# a known VALUE either (refresh_known_secrets knows only the two bot tokens and
# the Kalshi key), so without this rule NEITHER pass caught it: a rejected URL
# logged in full came back from scrub() byte-identical, and that line ships
# inside the diagnostics bundle.
_DISCORD_WEBHOOK_URL = re.compile(
    r"(discord(?:app)?\.com/api/webhooks/\d+/)[A-Za-z0-9_\-]+")

# Order matters: the header rule consumes the rest of the line, so the
# specific token shapes get their chance at a longer match first.
_SHAPES = (_PEM, _DISCORD, _TELEGRAM, _SCHEME_TOKEN, _AUTH_HEADER)

# Literal values to redact. Refreshed when a secret is saved or cleared.
_values: list[str] = []


def set_known_secrets(values: Iterable[str]) -> None:
    """Register the literal secrets currently loaded, longest first so a
    substring of one cannot mask a longer match."""
    global _values
    vals = sorted({v.strip() for v in values if v and len(v.strip()) >= 12},
                  key=len, reverse=True)
    _values = vals


def refresh_known_secrets() -> None:
    """Re-read every secret this app holds. Cheap; called after any change."""
    try:
        import kalshi_auth
        found: list[str] = []
        # The AI provider keys belong here for the same reason the bot tokens
        # do: shape rules alone would not catch them, and an API key that
        # reaches backend.log is one the user has to go and rotate.
        for name in ("discord_bot_token", "telegram_bot_token",
                     "ai_anthropic_key", "ai_openai_key"):
            v = kalshi_auth.read_secret(name)
            if v:
                found.append(v)
        # The Kalshi API key for whichever env is loaded. Read through the
        # module's own loader so the DPAPI/plaintext handling stays in one
        # place; a failure here is not fatal, the shape rules still apply.
        try:
            key = kalshi_auth._load_api_key()
            if key:
                found.append(key)
        except Exception:
            pass
        set_known_secrets(found)
    except Exception:
        # Never let scrubber maintenance break logging itself.
        pass


def scrub(text: str) -> str:
    if not text:
        return text
    out = text
    for v in _values:
        if v in out:
            out = out.replace(v, REDACTED)
    for pattern in _SHAPES:
        if pattern is _AUTH_HEADER:
            # Keep the header NAME so the line stays diagnosable; everything
            # after the colon is the credential.
            out = pattern.sub(lambda m: f"{m.group(1)}: {REDACTED}", out)
        else:
            out = pattern.sub(REDACTED, out)
    # Both of these keep the identifying prefix so the line stays
    # diagnosable, and drop only the secret tail.
    out = _TG_URL.sub(r"\1" + REDACTED, out)
    out = _DISCORD_WEBHOOK_URL.sub(r"\1" + REDACTED, out)
    return out


class ScrubFilter(logging.Filter):
    """Attach to the ROOT logger so every handler — file and stdout — is
    covered by one thing, rather than each remembering to scrub."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            # Format the message here so args are interpolated before the
            # scrub; a secret passed as a lazy %s arg would otherwise slip
            # through and be interpolated later by the handler.
            msg = record.getMessage()
            cleaned = scrub(msg)
            if cleaned != msg:
                record.msg = cleaned
                record.args = ()
        except Exception:
            pass
        return True
