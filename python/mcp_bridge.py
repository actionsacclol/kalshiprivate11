"""stdio <-> local HTTP bridge for MCP clients that only speak stdio.

Claude Desktop launches an MCP server as a child process and talks
JSON-RPC over its stdin/stdout. The trading engine cannot be that child — it is
already a child of the Electron app, holding the decrypted Kalshi key, the
websocket books and the rails. Starting a SECOND engine per AI client would
mean two processes placing orders against one account, which is exactly the
double-backend failure python-backend.ts exists to prevent.

So the client launches this instead: the same frozen executable with
`--mcp-stdio`, which forwards each line to the running app's loopback MCP
endpoint and writes the reply back. It holds no state beyond the session id,
imports nothing but the standard library, and never touches the engine.

It is dispatched from the very top of service.py, BEFORE logging is set up and
before any engine module is imported — the bridge must not open backend.log,
read credentials, or take a second copy of anything.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import sys
import time

DEFAULT_PORT = 47821
_LOOPBACK = "127.0.0.1"
# A place_order runs the full submit path (fresh market read, book, exchange
# status, the order, a fills reconcile). Submit's own IPC budget is 45s.
_TIMEOUT = 120.0
# An AI app opened with the computer starts its servers before Krypt Trader is up,
# and gives up on one that fails its first request.
_WAIT_FOR_APP = 20.0


def _post(port: int, body: bytes, headers: dict, wait: float):
    until = time.monotonic() + wait
    while True:
        conn = http.client.HTTPConnection(_LOOPBACK, port, timeout=_TIMEOUT)
        try:
            conn.request("POST", "/mcp", body=body, headers=headers)
            resp = conn.getresponse()
            return resp, resp.read()
        except ConnectionRefusedError:             # nothing was sent, so asking again is safe
            if time.monotonic() >= until:
                raise
            time.sleep(0.5)
        finally:
            conn.close()


def _port(argv: list[str]) -> int:
    for i, a in enumerate(argv):
        if a == "--port" and i + 1 < len(argv):
            try:
                return int(argv[i + 1])
            except ValueError:
                pass
    try:
        return int(os.environ.get("KRYPT_MCP_PORT") or DEFAULT_PORT)
    except ValueError:
        return DEFAULT_PORT


def _err(msg_id, text: str) -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "id": msg_id,
                        "error": {"code": -32000, "message": text}})
            + "\n").encode("utf-8")


def _modern_headers(msg) -> dict:
    """The headers 2026-07-28 requires to mirror the body."""
    params = msg.get("params") if isinstance(msg, dict) else None
    meta = params.get("_meta") if isinstance(params, dict) else None
    ver = meta.get("io.modelcontextprotocol/protocolVersion") if isinstance(meta, dict) else None
    if not ver:
        return {}

    def enc(v) -> str:
        v = str(v or "")
        if v.isascii() and v.isprintable() and v == v.strip() and not v.startswith("=?base64?"):
            return v
        return "=?base64?" + base64.b64encode(v.encode("utf-8")).decode() + "?="
    out = {"MCP-Protocol-Version": enc(ver), "Mcp-Method": enc(msg.get("method"))}
    if msg.get("method") == "tools/call":
        out["Mcp-Name"] = enc(params.get("name"))
    return out


def main(argv: list[str]) -> int:
    port = _port(argv)
    token = (os.environ.get("KRYPT_MCP_TOKEN") or "").strip()
    out = sys.stdout.buffer
    if not token:
        sys.stderr.write(
            "krypt-trader MCP bridge: KRYPT_MCP_TOKEN is not set. Copy the "
            "client config from Krypt Trader -> AI Agents; it includes it.\n")
        return 2
    session = None
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        msg_id = msg.get("id") if isinstance(msg, dict) else None
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
        }
        if session:
            headers["Mcp-Session-Id"] = session
        headers.update(_modern_headers(msg))
        try:
            first = isinstance(msg, dict) and msg.get("method") in ("initialize", "server/discover")
            resp, body = _post(port, line, headers, _WAIT_FOR_APP if first else 0)
            sid = resp.getheader("Mcp-Session-Id")
            if sid:
                session = sid
        except (OSError, http.client.HTTPException) as e:
            if msg_id is not None:
                # Only a refused connection means the app is closed. A timeout or
                # a dropped reply comes AFTER the request went out: an order in
                # it may have been placed, and saying "not running" invites a retry.
                out.write(_err(msg_id, (
                    f"Krypt Trader is not running, or its MCP server is off "
                    f"(port {port}). Open the app -> AI Agents and switch it on."
                    if isinstance(e, ConnectionRefusedError) else
                    "Krypt Trader got the request but the reply was lost "
                    f"({type(e).__name__}). It MAY have been carried out: check "
                    "get_portfolio and list_orders before trying again.")))
                out.flush()
            continue
        if resp.status == 202 or not body:
            continue
        if resp.status != 200:
            if msg_id is not None:
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict) and parsed.get("jsonrpc") == "2.0":
                        # A protocol error the client itself must read (2026-07-28
                        # answers these with 400/404), not one to rewrap.
                        out.write((json.dumps(parsed) + "\n").encode("utf-8"))
                        out.flush()
                        continue
                    detail = parsed.get("error") or body.decode("utf-8", "replace")
                except ValueError:
                    detail = body.decode("utf-8", "replace")
                out.write(_err(msg_id, f"Krypt Trader refused the request "
                                       f"(HTTP {resp.status}): {detail}"))
                out.flush()
            continue
        try:
            # Re-serialised so the reply is guaranteed to be ONE line: stdio
            # MCP framing is newline-delimited and a pretty-printed body would
            # arrive as a dozen broken messages.
            out.write((json.dumps(json.loads(body)) + "\n").encode("utf-8"))
        except ValueError:
            if msg_id is not None:
                out.write(_err(msg_id, "Krypt Trader returned a malformed reply."))
        out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
