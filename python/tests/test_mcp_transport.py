"""What different AI apps really send, against the real listener and bridge."""
import asyncio
import io
import json
import socket
import sys
import threading
import time

import pytest

import db
import mcp_bridge
import mcp_server
from config import merge_with_defaults

NEW = "2026-07-28"
META = {"io.modelcontextprotocol/protocolVersion": NEW,
        "io.modelcontextprotocol/clientInfo": {"name": "cursor", "version": "9"}}


@pytest.fixture(autouse=True)
def _hooks():
    db.init_db()
    mcp_server._hits.clear()
    mcp_server.configure(
        get_cfg=lambda: merge_with_defaults({"mcp_enabled": True, "mcp_trade_mode": "paper"}),
        is_authed=lambda: False, submit=None, cancel=None, emit=None, notify_phone=None, version="test")


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def served(check):
    port, token = _port(), mcp_server.rotate_token()

    async def main():
        await mcp_server.start(port)
        try:
            return await asyncio.to_thread(check, port, token)
        finally:
            await mcp_server.stop()
    return asyncio.run(main())


def send(port, token, body, headers=(), path="/mcp", frame=None):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    head = [f"POST {path} HTTP/1.1", f"Host: 127.0.0.1:{port}", f"Authorization: Bearer {token}",
            "Content-Type: application/json", "Connection: close", *headers]
    if frame is None:
        head.append(f"Content-Length: {len(data)}")
        frame = data
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall("\r\n".join(head).encode() + b"\r\n\r\n" + frame)
        raw = b""
        while chunk := s.recv(65536):
            raw += chunk
    top, _, payload = raw.partition(b"\r\n\r\n")
    return int(top.split()[1]), json.loads(payload) if payload else None


def modern(method, params=None, **over):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {**(params or {}), "_meta": META}}
    head = {"MCP-Protocol-Version": NEW, "Mcp-Method": method,
            **({"Mcp-Name": params["name"]} if method == "tools/call" else {}), **over}
    return body, [f"{k}: {v}" for k, v in head.items()]


def bridge(monkeypatch, port, token, *msgs):
    out = io.BytesIO()
    lines = "".join(json.dumps(m) + "\n" for m in msgs).encode()
    monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": io.BytesIO(lines)})())
    monkeypatch.setattr(sys, "stdout", type("S", (), {"buffer": out})())
    monkeypatch.setenv("KRYPT_MCP_TOKEN", token)
    assert mcp_bridge.main(["--port", str(port)]) == 0
    return [json.loads(x) for x in out.getvalue().decode().splitlines()]


def test_two_settings_pushes_at_once_start_one_server():
    port = _port()

    async def main():
        cfg = {"mcp_enabled": True, "mcp_port": port}
        await asyncio.gather(mcp_server.sync(cfg), mcp_server.sync(cfg))
        try:
            return mcp_server.seen()["server"]
        finally:
            await mcp_server.stop()
    assert asyncio.run(main()) == {"running": True, "error": None}


def test_the_newest_protocol_needs_no_handshake():
    def check(port, token):
        code, r = send(port, token, *modern("server/discover"))
        assert code == 200 and NEW in r["result"]["supportedVersions"]
        code, r = send(port, token, *modern("tools/list"))
        assert r["result"]["resultType"] == "complete" and r["result"]["cacheScope"] == "private"
        assert "place_order" in {t["name"] for t in r["result"]["tools"]}
        code, r = send(port, token, *modern("tools/call", {"name": "get_status", "arguments": {}}))
        assert code == 200 and not r["result"]["isError"]
        # The app it named is who the connect screen says was seen.
        assert any("cursor" in c["client"] for c in mcp_server.seen()["clients"])
        # server/discover is optional: an app that starts with its tool list counts too.
        body, head = modern("tools/list")
        body["params"]["_meta"] = {**META, "io.modelcontextprotocol/clientInfo": {"name": "zed", "version": "1"}}
        send(port, token, body, head)
        assert any("zed" in c["client"] for c in mcp_server.seen()["clients"])
    served(check)


def test_the_newest_protocol_refuses_headers_that_disagree_with_the_body():
    def check(port, token):
        code, r = send(port, token, *modern("tools/call", {"name": "place_order", "arguments": {}},
                                            **{"Mcp-Name": "get_status"}))
        assert code == 400 and r["error"]["code"] == -32020
        body, head = modern("tools/list")
        assert send(port, "wrong", body, head)[0] == 401
    served(check)


def test_a_chunked_body_is_read_and_a_huge_one_gets_an_answer():
    ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()

    def check(port, token):
        parts = b"".join(b"%x\r\n%s\r\n" % (len(p), p) for p in (ping[:9], ping[9:])) + b"0\r\n\r\n"
        code, r = send(port, token, b"", ["Transfer-Encoding: chunked"], frame=parts)
        assert code == 200 and r["id"] == 1
        assert send(port, token, b"", ["Transfer-Encoding: chunked"], frame=b"zz\r\n")[0] == 413
        assert send(port, token, b" " * (mcp_server.MAX_BODY + 1))[0] == 413
        assert send(port, token, ping, path="/mcp/")[0] == 200
        code, r = send(port, token, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": ["x"]})
        assert r["error"]["code"] == -32602
    served(check)


def test_the_bridge_speaks_the_newest_protocol_too(monkeypatch):
    def check(port, token):
        r, = bridge(monkeypatch, port, token, modern("tools/list")[0])
        assert r["result"]["tools"]
    served(check)


def test_the_bridge_waits_for_an_app_that_is_still_starting(monkeypatch):
    """Claude Desktop starts with the computer, before Krypt Trader is up."""
    port = _port()

    def app():
        time.sleep(0.8)
        with socket.create_server(("127.0.0.1", port)) as srv:
            c, _ = srv.accept()
            got = b""
            while b'"initialize"' not in got:
                got += c.recv(65536)
            body = b'{"jsonrpc":"2.0","id":1,"result":{}}'
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
            c.close()
    threading.Thread(target=app, daemon=True).start()
    r, = bridge(monkeypatch, port, "x", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert r["result"] == {}


def test_a_lost_reply_is_never_called_not_sent(monkeypatch):
    """An order in that request may be live: "not running" would invite a second one."""
    port, hits = _port(), []

    def app(srv):
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.recv(65536)
            hits.append(1)
            c.close()
    with socket.create_server(("127.0.0.1", port)) as srv:
        threading.Thread(target=app, args=(srv,), daemon=True).start()
        r, = bridge(monkeypatch, port, "x", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "place_order", "arguments": {}}})
    assert "MAY have been carried out" in json.dumps(r)
    assert len(hits) == 1                      # and it was not sent again
