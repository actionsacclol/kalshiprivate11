"""Credentials must never reach a log.

A beta user pasting their log into a chat window is the most likely way a
secret escapes this app — and it escapes to exactly the people trying to help.
So this tests the real logging path, not just the regexes: a record logged on a
CHILD logger has to come out of the handler scrubbed.
"""
from __future__ import annotations

import io
import logging

import logscrub

# Fakes, assembled from parts at runtime rather than written as literals: a
# token-SHAPED string in a committed file trips GitHub push protection and
# the push is rejected as a leaked secret. The shape still has to be exact --
# these tests exist to prove the by-shape pass fires on a token the app has
# never seen, and a placeholder like "token" would pass while testing nothing.
DISCORD = "N0tAR3alD1scordBotToken1" + "." + "F4k3Ts" + "." + "n0tAR3alHmacSignatureXXXXXXXXX"
TELEGRAM = "1234567890" + ":" + "N0tAR3alT3l3gramBotTokenXXXXXXXXXX"


def setup_function():
    logscrub.set_known_secrets([])


# ── By shape ───────────────────────────────────────────────────────────────

def test_a_discord_token_is_redacted_even_if_never_registered():
    out = logscrub.scrub(f"connecting with {DISCORD} now")
    assert DISCORD not in out
    assert logscrub.REDACTED in out


def test_a_telegram_token_is_redacted_even_if_never_registered():
    out = logscrub.scrub(f"getMe failed for {TELEGRAM}")
    assert TELEGRAM not in out


def test_a_telegram_token_in_a_url_path_is_redacted():
    # Telegram puts the token in the PATH, so any logged request line leaks it.
    out = logscrub.scrub(
        f"POST https://api.telegram.org/bot{TELEGRAM}/getUpdates -> 200")
    assert TELEGRAM not in out
    assert "api.telegram.org/bot" in out       # the host stays legible


def test_a_discord_webhook_url_is_redacted_in_every_form_discord_serves():
    """FAILED before: the rule needed "/api/webhooks/" exactly, so the
    versioned form (/api/v10/webhooks/<id>/<token>), which the webhook
    allow-list accepts because it checks the host only, came back from
    scrub() with its token intact."""
    token = "N0tAR3alW3bhookT0ken" + "_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    for path in ("api/webhooks", "api/v10/webhooks", "api/v9/webhooks"):
        for host in ("discord.com", "discordapp.com"):
            line = f"POST https://{host}/{path}/123456789012345678/{token} -> 404"
            out = logscrub.scrub(line)
            assert token not in out, line
            assert token[-12:] not in out, line
            # The host and the id stay, so the line is still diagnosable.
            assert f"{host}/{path}/123456789012345678/" in out, out
            assert out.endswith("-> 404"), out


def test_a_private_key_block_is_redacted():
    pem = ("-----BEGIN RSA PRIVATE KEY-----\n"
           "MIIEowIBAAKCAQEAxxxxxxxxxxxxxxxxxxxx\n"
           "-----END RSA PRIVATE KEY-----")
    out = logscrub.scrub(f"loaded key: {pem}")
    assert "MIIEow" not in out
    assert logscrub.REDACTED in out


def test_authorization_headers_are_redacted():
    out = logscrub.scrub("headers: Authorization: Bot abcdef.ghijkl.mnopqr")
    assert "abcdef.ghijkl.mnopqr" not in out


# ── By value ───────────────────────────────────────────────────────────────

def test_a_registered_secret_is_redacted_in_any_context():
    # An API key has no distinctive shape, so only the by-value pass catches
    # it — including when a library we do not control logs it.
    key = "e1f2a3b4-c5d6-7890-abcd-ef1234567890"
    logscrub.set_known_secrets([key])
    out = logscrub.scrub(f"signing request with key={key} for /portfolio")
    assert key not in out
    assert "/portfolio" in out                 # context survives


def test_longer_secrets_are_redacted_before_shorter_ones():
    # Otherwise a short secret that is a substring of a long one masks part of
    # it and leaves the rest of the longer secret in the clear.
    logscrub.set_known_secrets(["abcdef123456", "abcdef123456789012"])
    out = logscrub.scrub("token=abcdef123456789012")
    assert "789012" not in out


def test_trivially_short_values_are_not_registered():
    # Registering "demo" would redact the word from every line in the log.
    logscrub.set_known_secrets(["demo", "abc"])
    assert logscrub.scrub("running on demo env") == "running on demo env"


# ── What must NOT be scrubbed ──────────────────────────────────────────────

def test_order_ids_survive():
    """Kalshi order ids are UUIDs and are the single most useful thing in a
    trading log. Blanket-redacting UUIDs would make every bug report
    unreadable to protect nothing — the API key is caught by value."""
    line = "order 0720ec42-ea21-b6b6-87ac-c5b4e2732435 filled 10 @ 45c"
    assert logscrub.scrub(line) == line


def test_ordinary_trading_lines_are_untouched():
    line = "[terminal] manual order buy 10 YES KXBTCD-26AUG24-T90000 @ 45c"
    assert logscrub.scrub(line) == line


def test_empty_and_none_are_safe():
    assert logscrub.scrub("") == ""
    assert logscrub.scrub(None) is None


# ── Through the real logging path ──────────────────────────────────────────

def test_a_child_loggers_record_is_scrubbed_at_the_handler():
    """The bug this pins: a Filter attached to the ROOT LOGGER only runs for
    records created by that logger. Records from logging.getLogger("trader")
    propagate straight to the root's handlers without passing it — so the
    filter has to live on the HANDLERS."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(logscrub.ScrubFilter())
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        logging.getLogger("remote.telegram").warning(
            "token rejected: %s", TELEGRAM)
        handler.flush()
        out = stream.getvalue()
    finally:
        root.removeHandler(handler)

    assert TELEGRAM not in out
    assert logscrub.REDACTED in out
    assert "token rejected" in out


def test_a_secret_passed_as_a_lazy_arg_is_still_scrubbed():
    # logger.info("x %s", secret) leaves the secret in record.args; scrubbing
    # only record.msg would miss it entirely and the handler would interpolate
    # it back in at format time.
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(logscrub.ScrubFilter())
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        logging.getLogger("kalshi_api").info("auth header %s", DISCORD)
        handler.flush()
        out = stream.getvalue()
    finally:
        root.removeHandler(handler)
    assert DISCORD not in out
