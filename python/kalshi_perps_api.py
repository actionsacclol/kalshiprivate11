"""Kalshi perpetual-futures ("margin") REST client.

Sibling of kalshi_api.py for the perps API (https://docs.kalshi.com/margin).
Same RSA-PSS signing (kalshi_auth.sign_headers), same retry/429/clock-resync
ladder, but a DIFFERENT host pair and price convention:

  * Hosts: external-api.kalshi.com for everything signed, and
    external-api-read.kalshi.com for the public reads (see PUBLIC_BASE) —
    NOT the event-contract host. Paths live under /trade-api/v2/margin/*.
  * Prices are FIXED-POINT DOLLAR STRINGS up to 4dp on the wire (tick 0.0001,
    responses may carry 6dp); quantities are fixed-point count strings
    ("1200.00"). NEVER the event API's 1-99 integer cents — and never floats:
    wire strings are parsed with Decimal into integer micro-dollars
    (usd_micro) / centi-contracts (cc), the units the perp_* DB tables store.
  * Public market data (markets, orderbook, candlesticks, trades, funding
    rates) is UNAUTHENTICATED and always read from PRODUCTION — research data
    keeps flowing whatever mode the app is in, creds or not. Signed
    portfolio calls need Live: Paper has no perps book, and in Paper every
    signed perps call is refused before anything is signed.
  * Timestamps: REST query params are unix SECONDS (start_ts/end_ts);
    responses mix RFC3339 date-times and unix-second ints; WS uses epoch-ms.

No batch endpoints, no queue position, no RFQs on margin.
"""
from __future__ import annotations

import asyncio
import logging
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional
import uuid

import httpx

from kalshi_api import KalshiAPIError, LOOKUP_WAITS_SEC, _paper_mode_error
from kalshi_auth import sign_headers, get_env, sync_server_time, ENV_LOCK, PAPER

logger = logging.getLogger(__name__)

_PERPS_BASES = {
    "production": "https://external-api.kalshi.com",
}
# Public reads ALWAYS prod (see docstring), and on Kalshi's READ host: since
# 2026-12-24 Kalshi wants every GET there and will stop answering GETs on the
# trading host "in the coming weeks" (changelog, api_environments). Same paths,
# same answers: checked 2026-12-25 with each public read this file makes
# (markets, one market, orderbook, candlesticks, trades, both funding reads,
# exchange status, risk parameters), all 200 with the same fields on both.
# The SIGNED reads (balance, positions, fills, order lookups) are still on the
# trading host above. Kalshi says they belong on the read host too, with the
# same signature, but that takes a signed request to check, and an order
# lookup right after a send decides whether we think the order exists. Move
# them (GET only, never POST or DELETE) once one signed read there is seen.
PUBLIC_BASE = "https://external-api-read.kalshi.com"

PATH_PREFIX = "/trade-api/v2"
REQUEST_TIMEOUT = 25.0
MAX_RETRIES = 3
RETRY_BACKOFF = 1.5
# Same hot-path budget rationale as kalshi_api: order place/cancel and
# orderbook reads must fail in seconds, not ride out 3 × 25s.
HOT_TIMEOUT = httpx.Timeout(connect=4.0, read=6.0, write=6.0, pool=6.0)
KEEPALIVE_SEC = 60.0
# 1m candles per request window. The event API caps pages at 5000; the perps
# spec documents NO cap — chunk defensively and detect truncation instead of
# trusting one call.
CANDLE_CHUNK = 3000
PERIOD_MIN_VALID = (1, 60, 1440)  # Kalshi perps have NO 15m granularity

_pub_client: Optional[httpx.AsyncClient] = None
_signed_client: Optional[httpx.AsyncClient] = None
_signed_env: str = ""


# ───────── fixed-point money/count helpers (Decimal, never float) ───────────

_MICRO = Decimal("1000000")
_CC = Decimal("100")


def usd_micro(s) -> int | None:
    """Wire dollar string → integer micro-dollars ('6.3500' → 6_350_000).
    Decimal end-to-end: usd_micro('0.0001') == 100 exactly. None-safe."""
    if s is None:
        return None
    try:
        return int((Decimal(str(s)) * _MICRO).to_integral_value(ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return None


# Kalshi writes "nobody is selling" as the largest number its price type can
# hold: ask 922337203685477.5807 (2^63 - 1 ten-thousandths of a dollar), on 74
# of the 151 perps in the public list on 2026-12-25. Taken for a price it
# stood on the Perps page as $922,337,203,685,477.60, and the reward farmer
# would have "joined the best ask" there or bought back a short at it. No
# contract is worth a billion dollars: at or over that, nobody is quoting.
NO_QUOTE_MICRO = 10 ** 9 * 1_000_000


def quote_micro(s) -> int | None:
    """A QUOTED price in micro-dollars, or None when nobody quotes it: absent,
    0 or negative (a missing bid) and Kalshi's "no seller" number alike."""
    m = usd_micro(s)
    return m if (m is not None and 0 < m < NO_QUOTE_MICRO) else None


def micro_str(m: int, dp: int = 4) -> str:
    """Integer micro-dollars → wire string (6_350_000 → '6.3500')."""
    q = Decimal(int(m)) / _MICRO
    return f"{q:.{dp}f}"


def cc(s) -> int | None:
    """Wire FixedPointCount string → integer centi-contracts ('1200.00' → 120_000)."""
    if s is None:
        return None
    try:
        return int((Decimal(str(s)) * _CC).to_integral_value(ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return None


def cc_str(c: int) -> str:
    """Integer centi-contracts → wire count string. Whole contracts are emitted
    without decimals (fractional_trading_enabled is false on all live perps)."""
    q = Decimal(int(c)) / _CC
    if q == q.to_integral_value():
        return str(int(q))
    return f"{q.normalize()}"


def micro_to_usd(m) -> float | None:
    """Loader-side convenience: 6_350_000 → 6.35 (research code wants floats)."""
    if m is None:
        return None
    return int(m) / 1_000_000


def cc_to_contracts(c) -> float | None:
    if c is None:
        return None
    return int(c) / 100


def rfc3339_to_sqlite(s: str) -> str:
    """'2026-07-05T20:00:00Z' / '...T20:00:00.123456Z' → '2026-07-05 20:00:00'
    (the repo-wide SQLite TEXT format replay's bucketizers slice)."""
    s = (s or "").strip().replace("T", " ").rstrip("Z")
    if "." in s:
        s = s.split(".", 1)[0]
    if "+" in s:
        s = s.split("+", 1)[0]
    return s[:19]


def env_ticker(symbol: str, env: str) -> str:
    """Symbol → wire ticker. Production is the only perps venue, so this is
    the upper-cased symbol; kept as a function so callers stay unchanged."""
    return (symbol or "").upper()


# ───────── HTTP plumbing ─────────────────────────────────────────────────────

async def _get_pub_client() -> httpx.AsyncClient:
    global _pub_client
    if _pub_client is None or _pub_client.is_closed:
        _pub_client = httpx.AsyncClient(
            base_url=PUBLIC_BASE,
            timeout=REQUEST_TIMEOUT,
            headers={
                "Accept": "application/json",
                "User-Agent": "KryptTrader/1.0",
            },
            limits=httpx.Limits(
                max_connections=10, max_keepalive_connections=5,
                keepalive_expiry=KEEPALIVE_SEC,
            ),
            follow_redirects=True,
        )
    return _pub_client


async def _get_signed_client() -> httpx.AsyncClient:
    global _signed_client, _signed_env
    env = get_env()
    if (
        _signed_client is None
        or _signed_client.is_closed
        or _signed_env != env
    ):
        if _signed_client is not None and not _signed_client.is_closed:
            try:
                await _signed_client.aclose()
            except Exception:
                pass
        _signed_client = httpx.AsyncClient(
            base_url=_PERPS_BASES[env],
            timeout=REQUEST_TIMEOUT,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "KryptTrader/1.0",
            },
            limits=httpx.Limits(
                max_connections=10, max_keepalive_connections=5,
                keepalive_expiry=KEEPALIVE_SEC,
            ),
        )
        _signed_env = env
    return _signed_client


async def close_clients() -> None:
    global _pub_client, _signed_client
    for c in (_pub_client, _signed_client):
        if c and not c.is_closed:
            try:
                await c.aclose()
            except Exception:
                pass
    _pub_client = None
    _signed_client = None


async def _pub_get(path: str, params: dict | None = None) -> Any:
    """Unauthenticated GET against the PROD perps host. Soft-fails to None
    (kalshi_api._pub_get semantics: 429 honors retry-after, 5xx backoff,
    network errors → None, never raises)."""
    assert path.startswith("/")
    url = f"{PATH_PREFIX}{path}"
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            client = await _get_pub_client()
            resp = await client.get(url, params=params)
            if resp.status_code == 429:
                wait = float(resp.headers.get("retry-after", 5))
                await asyncio.sleep(min(wait, 10))
                continue
            if resp.status_code >= 500 and attempt < MAX_RETRIES:
                await asyncio.sleep(RETRY_BACKOFF * attempt)
                continue
            try:
                return resp.json() if resp.status_code < 400 else None
            except Exception:
                return None
        except (httpx.NetworkError, httpx.TimeoutException) as e:
            if attempt < MAX_RETRIES:
                await asyncio.sleep(RETRY_BACKOFF * attempt)
                continue
            logger.warning(f"perps public GET failed {path}: {e}")
            return None
    return None


async def _signed_request(
    method: str,
    path: str,
    *,
    json: dict | None = None,
    params: dict | None = None,
    timeout: httpx.Timeout | float | None = None,
    pin_env: str | None = None,
) -> Any:
    """Signed request with the kalshi_api retry ladder (429 wait, 5xx backoff,
    timestamp-401 clock resync) against the perps host for the current env.

    Env safety mirrors kalshi_api._signed_request: the env is pinned to
    `pin_env` (or the env seen on the first attempt) and an env switch
    mid-flight ABORTS instead of silently signing for the other account.
    """
    assert path.startswith("/")
    signed_path = f"{PATH_PREFIX}{path}"
    method = method.upper()
    last_exc: Optional[Exception] = None
    env0: Optional[str] = pin_env
    if env0 == PAPER:
        raise _paper_mode_error()

    for attempt in range(1, MAX_RETRIES + 1):
        cur_env = get_env()
        if env0 is None:
            env0 = cur_env
        elif cur_env != env0:
            raise KalshiAPIError(
                409, {"error": {"code": "env_changed",
                                "message": "environment switched mid-request; aborted"}},
            )
        if cur_env == PAPER:
            raise _paper_mode_error()
        headers = sign_headers(method, signed_path)
        client = await _get_signed_client()
        try:
            resp = await client.request(
                method, signed_path, headers=headers, json=json, params=params,
                **({"timeout": timeout} if timeout is not None else {}),
            )
        except (httpx.TimeoutException, httpx.NetworkError) as e:
            last_exc = e
            if attempt < MAX_RETRIES:
                await asyncio.sleep(RETRY_BACKOFF * attempt)
                continue
            raise

        if resp.status_code == 429:
            wait = float(resp.headers.get("retry-after", 2.0))
            await asyncio.sleep(min(wait, 10))
            continue

        if 500 <= resp.status_code < 600 and attempt < MAX_RETRIES:
            await asyncio.sleep(RETRY_BACKOFF * attempt)
            continue

        try:
            body = resp.json()
        except Exception:
            body = resp.text

        if resp.status_code == 401 and attempt < MAX_RETRIES:
            code = ((body.get("error") or {}).get("code") or "") if isinstance(body, dict) else ""
            if "timestamp" in code:
                await asyncio.to_thread(sync_server_time, True)
                await asyncio.sleep(0.2)
                continue

        if resp.status_code >= 400:
            raise KalshiAPIError(resp.status_code, body)
        return body

    if last_exc:
        raise last_exc
    raise RuntimeError("exhausted retries without response")


# ───────── public market data (always prod, soft-fail) ──────────────────────

async def fetch_perps_markets(status: str = "") -> list[dict]:
    """All perps markets with live bid/ask/price, reference/settlement/
    liquidation mark prices, OI, volume, contract_size, leverage_estimates."""
    params = {"status": status} if status else None
    data = await _pub_get("/margin/markets", params=params)
    if not isinstance(data, dict):
        return []
    return data.get("markets", []) or []


async def fetch_perps_market(ticker: str) -> dict | None:
    data = await _pub_get(f"/margin/markets/{ticker}")
    if not isinstance(data, dict):
        return None
    return data.get("market", data)


async def fetch_perps_orderbook(ticker: str) -> dict | None:
    """Raw book: {'orderbook': {'bids': [[px_str, count_str]...], 'asks': ...}}
    — price levels stay dollar strings; convert with usd_micro at ingest."""
    data = await _pub_get(f"/margin/markets/{ticker}/orderbook")
    return data if isinstance(data, dict) else None


async def fetch_perps_candlesticks(
    ticker: str,
    start_ts: int,
    end_ts: int,
    period_interval: int = 1,
) -> list[dict]:
    """One request. Candles carry bid/ask quote OHLC (always present) + trade
    OHLC/mean (null when no trades) + volume + OI. Timestamps unix seconds;
    candles included are those ENDING in [start_ts, end_ts]."""
    if period_interval not in PERIOD_MIN_VALID:
        raise ValueError(f"period_interval must be one of {PERIOD_MIN_VALID}, got {period_interval}")
    data = await _pub_get(
        f"/margin/markets/{ticker}/candlesticks",
        params={
            "start_ts": int(start_ts),
            "end_ts": int(end_ts),
            "period_interval": int(period_interval),
        },
    )
    if not isinstance(data, dict):
        return []
    return data.get("candlesticks", []) or []


async def fetch_perps_candlesticks_range(
    ticker: str,
    start_ts: int,
    end_ts: int,
    period_interval: int = 1,
    *,
    sleep_between: float = 0.3,
    max_requests: int = 60,
) -> list[dict]:
    """Chunked fetch of an arbitrary window (backfill/top-up). Windows of
    CANDLE_CHUNK candles; if a non-empty page ends short of its window
    (undocumented server page cap), continue from the last candle instead of
    trusting the window was complete. Deduped on end_period_ts."""
    period_s = int(period_interval) * 60
    out: dict[int, dict] = {}
    cursor = int(start_ts)
    end_ts = int(end_ts)
    for _ in range(max_requests):
        if cursor > end_ts:
            break
        window_end = min(end_ts, cursor + CANDLE_CHUNK * period_s)
        batch = await fetch_perps_candlesticks(
            ticker, cursor, window_end, period_interval,
        )
        if not batch:
            cursor = window_end + period_s
            if window_end >= end_ts:
                break
            continue
        max_end = 0
        for c in batch:
            try:
                ets = int(c.get("end_period_ts") or 0)
            except (TypeError, ValueError):
                continue
            if ets:
                out[ets] = c
                max_end = max(max_end, ets)
        # Truncated page (ended early with data) → resume after the last
        # candle; complete page → next window.
        cursor = (max_end + period_s) if 0 < max_end < window_end else (window_end + period_s)
        if cursor > end_ts:
            break
        await asyncio.sleep(sleep_between)
    return [out[k] for k in sorted(out)]


async def fetch_perps_trades(
    ticker: str,
    *,
    min_ts: int | None = None,
    max_ts: int | None = None,
    limit: int = 1000,
    max_pages: int = 10,
) -> list[dict]:
    out: list[dict] = []
    cursor = ""
    for _ in range(max_pages):
        params: dict = {"ticker": ticker, "limit": min(int(limit), 1000)}
        if min_ts is not None:
            params["min_ts"] = int(min_ts)
        if max_ts is not None:
            params["max_ts"] = int(max_ts)
        if cursor:
            params["cursor"] = cursor
        data = await _pub_get("/margin/trades", params=params)
        if not isinstance(data, dict):
            break
        out.extend(data.get("trades", []) or [])
        cursor = data.get("cursor") or ""
        if not cursor:
            break
        await asyncio.sleep(0.15)
    return out


async def fetch_funding_rate_estimate(ticker: str) -> dict | None:
    """In-progress window estimate: time-weighted premium-index average over
    [last_funding_time, now), finalized at next_funding_time. Carries
    funding_rate (double), mark_price (FP$), computed_time, next_funding_time."""
    data = await _pub_get(
        "/margin/funding_rates/estimate", params={"ticker": ticker},
    )
    return data if isinstance(data, dict) else None


async def fetch_funding_rates_historical(
    ticker: str = "",
    *,
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> list[dict]:
    """Finalized funding rates (+ mark price at funding). Empty ticker = ALL
    markets; omitted timestamps = full available history (verified tiny)."""
    params: dict = {}
    if ticker:
        params["ticker"] = ticker
    if start_ts is not None:
        params["start_ts"] = int(start_ts)
    if end_ts is not None:
        params["end_ts"] = int(end_ts)
    data = await _pub_get("/margin/funding_rates/historical", params=params or None)
    if not isinstance(data, dict):
        return []
    return data.get("funding_rates", []) or []


async def fetch_perps_exchange_status() -> dict | None:
    data = await _pub_get("/margin/exchange/status")
    return data if isinstance(data, dict) else None


async def fetch_perps_risk_parameters() -> dict | None:
    data = await _pub_get("/margin/risk_parameters")
    return data if isinstance(data, dict) else None


# ───────── signed account/portfolio (follows the active env) ────────────────

async def get_perps_enabled() -> bool:
    try:
        data = await _signed_request("GET", "/margin/enabled")
    except (KalshiAPIError, httpx.HTTPError):
        return False
    return bool(isinstance(data, dict) and data.get("enabled"))


async def get_perps_balance(*, compute_available_balance: bool = True,
                            pin_env: str | None = None) -> dict:
    # available_balance is 0 unless compute_available_balance is passed —
    # never read the cheap call's 0 as "broke" (balance-flash-zero bug class).
    params = {"compute_available_balance": "true"} if compute_available_balance else None
    return await _signed_request(
        "GET", "/margin/balance", params=params, pin_env=pin_env,
    )


async def get_perps_positions(ticker: str = "") -> list[dict]:
    params: dict = {}
    if ticker:
        params["ticker"] = ticker
    data = await _signed_request("GET", "/margin/positions", params=params or None)
    if isinstance(data, dict):
        return data.get("positions", []) or []
    return data or []


async def get_perps_fills(
    *, min_ts: int | None = None, limit: int = 1000, max_pages: int = 5,
) -> list[dict]:
    out: list[dict] = []
    cursor = ""
    for _ in range(max_pages):
        params: dict = {"limit": min(int(limit), 1000)}
        if min_ts is not None:
            params["min_ts"] = int(min_ts)
        if cursor:
            params["cursor"] = cursor
        try:
            data = await _signed_request("GET", "/margin/fills", params=params)
        except KalshiAPIError:
            return out
        chunk = (data.get("fills") if isinstance(data, dict) else data) or []
        out.extend(chunk)
        cursor = (data.get("cursor") if isinstance(data, dict) else "") or ""
        if not cursor:
            break
    return out


async def get_perps_funding_history(
    start_date: str, end_date: str, ticker: str = "",
) -> list[dict]:
    """Our paid/received funding payments joined with rates.
    Dates are inclusive UTC YYYY-MM-DD (both required by the API)."""
    params: dict = {"start_date": start_date, "end_date": end_date}
    if ticker:
        params["ticker"] = ticker
    try:
        data = await _signed_request("GET", "/margin/funding_history", params=params)
    except (KalshiAPIError, httpx.HTTPError) as e:
        logger.warning(f"perps funding_history fetch failed: {e}")
        return []
    if not isinstance(data, dict):
        return []
    return data.get("funding_history", data.get("payments", [])) or []


async def get_perps_fee_tiers() -> dict | None:
    try:
        data = await _signed_request("GET", "/margin/fee_tiers")
    except (KalshiAPIError, httpx.HTTPError):
        return None
    return data if isinstance(data, dict) else None


async def get_perps_risk() -> dict | None:
    try:
        data = await _signed_request("GET", "/margin/risk")
    except (KalshiAPIError, httpx.HTTPError):
        return None
    return data if isinstance(data, dict) else None


async def get_perps_notional_risk_limit() -> dict | None:
    try:
        data = await _signed_request("GET", "/margin/notional_risk_limit")
    except (KalshiAPIError, httpx.HTTPError):
        return None
    return data if isinstance(data, dict) else None


# ───────── signed orders ────────────────────────────────────────────────────
# NOT wired into any strategy yet — present so a lifecycle rehearsal and
# the eventual perps trader share one audited order path from day one.

async def place_perps_limit_order(
    *,
    ticker: str,
    side: str,                  # "bid" (buy/long) | "ask" (sell/short)
    count_cc: int,              # centi-contracts (100 = 1 contract)
    price_usd_micro: int,       # micro-dollars (tick = 100 micro = $0.0001)
    time_in_force: str = "good_till_canceled",
    post_only: bool = False,
    reduce_only: bool = False,
    client_order_id: Optional[str] = None,
) -> dict:
    side = side.lower()
    if side not in ("bid", "ask"):
        raise ValueError(f"side must be bid|ask, got {side}")
    if time_in_force not in ("good_till_canceled", "immediate_or_cancel", "fill_or_kill"):
        raise ValueError(f"bad time_in_force: {time_in_force}")
    if count_cc <= 0:
        raise ValueError(f"count_cc must be positive, got {count_cc}")
    if price_usd_micro <= 0:
        raise ValueError(f"price_usd_micro must be positive, got {price_usd_micro}")
    if reduce_only and time_in_force == "good_till_canceled":
        # The API rejects reduce_only GTC outright — fail fast with a clear message.
        raise ValueError("reduce_only requires immediate_or_cancel or fill_or_kill")

    body: dict = {
        "ticker": ticker,
        "client_order_id": client_order_id or str(uuid.uuid4()),
        "side": side,
        "count": cc_str(int(count_cc)),
        "price": micro_str(int(price_usd_micro)),
        "time_in_force": time_in_force,
        "self_trade_prevention_type": "taker_at_cross",
    }
    if post_only:
        body["post_only"] = True
    if reduce_only:
        body["reduce_only"] = True
    # Same env-flip serialization as kalshi_api.place_limit_order: read the env
    # under ENV_LOCK, pin every attempt to it; a switch mid-flight aborts.
    async with ENV_LOCK:
        env0 = get_env()
    return await _signed_request(
        "POST", "/margin/orders", json=body, timeout=HOT_TIMEOUT, pin_env=env0,
    )


async def cancel_perps_order(order_id: str) -> dict:
    async with ENV_LOCK:
        env0 = get_env()
    return await _signed_request(
        "DELETE", f"/margin/orders/{order_id}", timeout=HOT_TIMEOUT, pin_env=env0,
    )


async def get_perps_order(order_id: str) -> dict:
    data = await _signed_request(
        "GET", f"/margin/orders/{order_id}", timeout=HOT_TIMEOUT,
    )
    if isinstance(data, dict):
        return data.get("order", data)
    return data


async def get_perps_orders(ticker: str = "", *, limit: int = 200) -> list[dict]:
    params: dict = {"limit": int(limit)}
    if ticker:
        params["ticker"] = ticker
    data = await _signed_request("GET", "/margin/orders", params=params)
    if isinstance(data, dict):
        return data.get("orders", []) or []
    return data or []


async def find_perps_order_by_client_id(
    client_order_id: str, *, ticker: str = "", pin_env: str | None = None,
) -> dict | None:
    """Lost-response recovery, mirroring kalshi_api.find_order_by_client_id:
    after a POST whose response was lost the order may be live — look it up by
    our client id before booking an error."""
    params: dict = {"limit": 200}
    if ticker:
        params["ticker"] = ticker
    for wait in LOOKUP_WAITS_SEC:
        await asyncio.sleep(wait)
        data = await _signed_request(
            "GET", "/margin/orders", params=params, pin_env=pin_env,
        )
        orders = (data.get("orders") if isinstance(data, dict) else data) or []
        for o in orders:
            if isinstance(o, dict) and str(o.get("client_order_id") or "") == str(client_order_id):
                return o
    return None


# ───────── Perps page views: market browser + positions/risk ────────────────
# Shaped here (not in a new module) so the frozen build needs no new
# --hidden-import. The rule that runs through all of it is invariant 1: Kalshi
# sends "0.0000" for a price nobody is quoting (every inactive FX market has
# bid = ask = price = 0), and a zero price on a screen is a confident lie
# somebody sizes from. Every price here is None unless it is > 0. A count or
# a dollar total that is genuinely zero (no 24h volume on an open market, no
# funding paid) stays 0 — Kalshi produced that number.

MARKETS_TTL_S = 15.0        # the page polls; Kalshi is asked at most this often
FUNDING_TTL_S = 300.0       # finalized funding prints arrive hourly at most
FUNDING_LOOKBACK_S = 26 * 3600  # newest print of every market, daily-funded ones too
RISK_TTL_S = 10.0
MY_FUNDING_DAYS = 30
# Warn when a position is this close (in % of its mark) to Kalshi's own
# estimated liquidation price. At 5x a 20% move liquidates; 5% is "act now".
LIQ_WARN_PCT = 5.0

_view_cache: dict = {
    "markets": None, "markets_at": 0.0,
    "funding": None, "funding_at": 0.0,
    "risk": {},  # env -> (monotonic_at, view)
}


def _now_ms() -> int:
    import time
    return int(time.time() * 1000)


def _mono() -> float:
    import time
    return time.monotonic()


def _usd(s) -> float | None:
    """A dollar amount Kalshi produced (0 stays 0); None when absent/garbled."""
    m = usd_micro(s)
    return None if m is None else m / 1_000_000


def _price(s) -> float | None:
    """A PRICE: 0 / negative means nobody is quoting it → None, never 0. So
    does Kalshi's "no seller" number (see NO_QUOTE_MICRO)."""
    m = quote_micro(s)
    return None if m is None else m / 1_000_000


def _qty(s) -> float | None:
    c = cc(s)
    return None if c is None else c / 100


def _finite(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def _stamped(obj) -> tuple[float | None, int | None]:
    """{'price': '5.9612', 'ts_ms': 1796...} → (price or None, ts_ms or None)."""
    if not isinstance(obj, dict):
        return None, None
    ts = obj.get("ts_ms")
    return _price(obj.get("price")), (int(ts) if isinstance(ts, (int, float)) and ts > 0 else None)


def _smallest_bucket(d) -> float | None:
    """Leverage estimates keyed by position notional ("1000", "10000", ...):
    the smallest bucket is the one a retail-size position gets."""
    if not isinstance(d, dict) or not d:
        return None
    try:
        k = min(d, key=lambda x: Decimal(str(x)))
    except (InvalidOperation, ValueError):
        return None
    v = _finite(d.get(k))
    return v if (v is not None and v > 0) else None


def latest_funding(rows: list) -> dict[str, dict]:
    """Newest finalized print per market from /margin/funding_rates/historical.
    A finalized rate of exactly 0 is REAL (the deadband zeroed it; nobody paid)
    — unlike the per-second premium index, where 0 means unmeasured."""
    out: dict[str, dict] = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        t = str(r.get("market_ticker") or r.get("ticker") or "")
        rate = _finite(r.get("funding_rate"))
        when = str(r.get("funding_time") or "")
        if not t or rate is None or not when:
            continue
        if t not in out or when > out[t]["time"]:
            out[t] = {"rate": rate, "time": when}
    return out


def shape_market(m: dict, funding: dict[str, dict] | None) -> dict | None:
    """One row of the market browser. Public fields only, no signing."""
    if not isinstance(m, dict) or not m.get("ticker"):
        return None
    ticker = str(m["ticker"])
    status = str(m.get("status") or "")
    halts = m.get("halt_sources") or []
    active = status == "active" and not halts
    bid = _price(m.get("bid")) if active else None
    ask = _price(m.get("ask")) if active else None
    last = _price(m.get("price")) if active else None
    mid = (bid + ask) / 2 if (bid is not None and ask is not None and ask >= bid) else None
    index, index_ts = _stamped(m.get("reference_price"))
    mark, mark_ts = _stamped(m.get("settlement_mark_price"))
    liq_mark, _ = _stamped(m.get("liquidation_mark_price"))
    size = _price(m.get("contract_size"))
    # The index is quoted per CONTRACT (index x contract_size); per unit is
    # what a person recognises ("BTC at $59,612").
    per_unit = None
    if index is not None and size:
        try:
            per_unit = float(Decimal(str(m["reference_price"]["price"])) / Decimal(str(m["contract_size"])))
        except Exception:
            per_unit = None
    basis_bps = ((mid - index) / index * 1e4) if (mid is not None and index) else None
    lt, st = _qty(m.get("taker_long_volume_24h")), _qty(m.get("taker_short_volume_24h"))
    long_share = (lt / (lt + st)) if (lt is not None and st is not None and lt + st > 0) else None
    sched = m.get("schedule")
    session = (bool(sched.get("is_open")) if isinstance(sched, dict) and "is_open" in sched else None)
    f = (funding or {}).get(ticker)
    cap = _finite(m.get("funding_cap"))
    return {
        "ticker": ticker,
        "title": str(m.get("title") or ticker),
        "assetClass": str(m.get("asset_class") or "Other"),
        "status": status or None,
        "active": active,
        "sessionOpen": session,
        "last": last, "bid": bid, "ask": ask, "mid": mid,
        "indexPrice": index, "indexAtMs": index_ts,
        "indexPerUnit": per_unit,
        "markPrice": mark, "markAtMs": mark_ts,
        "liquidationMark": liq_mark,
        "basisBps": basis_bps,
        "contractSize": size,
        "tickSize": _price(m.get("tick_size")),
        "minQty": _qty(m.get("minimum_quantity")) or None,
        # Dollar totals: a real 0 on an open market; nothing at all on one
        # that can't trade.
        "volume24hUsd": _usd(m.get("volume_24h_notional_value_dollars")) if active else None,
        "openInterestUsd": _usd(m.get("open_interest_notional_value_dollars")) if active else None,
        "takerLongShare": long_share if active else None,
        "leverageLong": _smallest_bucket(m.get("long_leverage_estimates")) if active else None,
        "leverageShort": _smallest_bucket(m.get("short_leverage_estimates")) if active else None,
        "fundingRateBps": (f["rate"] * 1e4) if f else None,
        "fundingTime": f["time"] if f else None,
        "fundingCapPct": (cap * 100) if (cap is not None and cap > 0) else None,
    }


async def markets_view(*, force: bool = False) -> dict:
    """Every perps market for the browser, cached MARKETS_TTL_S. Public reads
    from the hardcoded production host only (invariant 3); works in Paper.
    A failed refresh serves the last good list marked stale, never an empty
    one that reads as "Kalshi lists no perps"."""
    now = _mono()
    c = _view_cache
    if not force and c["markets"] is not None and now - c["markets_at"] < MARKETS_TTL_S:
        return c["markets"]

    async def _funding():
        if c["funding"] is not None and now - c["funding_at"] < FUNDING_TTL_S:
            return c["funding"]
        end = int(_now_ms() / 1000)
        data = await _pub_get("/margin/funding_rates/historical",
                              params={"start_ts": end - FUNDING_LOOKBACK_S, "end_ts": end})
        if isinstance(data, dict) and isinstance(data.get("funding_rates"), list):
            c["funding"] = {"by": latest_funding(data["funding_rates"]), "asOf": _now_ms()}
            c["funding_at"] = now
        return c["funding"]

    data, funding = await asyncio.gather(_pub_get("/margin/markets"), _funding())
    rows_raw = data.get("markets") if isinstance(data, dict) else None
    if not isinstance(rows_raw, list) or not rows_raw:
        prev = c["markets"]
        if prev is not None:
            return {**prev, "stale": True}
        return {"asOf": None, "stale": True, "fundingAsOf": None, "rows": [],
                "error": "Kalshi's perps market list didn't load. It retries on the next refresh."}
    by = (funding or {}).get("by")
    rows = [r for r in (shape_market(m, by) for m in rows_raw) if r is not None]
    view = {
        "asOf": _now_ms(), "stale": False, "source": "kalshi-rest",
        "fundingAsOf": (funding or {}).get("asOf"),
        "rows": rows,
    }
    c["markets"], c["markets_at"] = view, now
    return view


def _err_text(e: Exception) -> str:
    if isinstance(e, KalshiAPIError):
        return f"Kalshi answered HTTP {e.status}"
    return f"no answer from Kalshi ({type(e).__name__})"


def shape_positions(positions: list | None, risk: dict | None,
                    funding: list | None) -> list[dict] | None:
    """Positions joined with Kalshi's own risk numbers. None = the positions
    read failed (the panel says so); risk/funding None = those reads failed,
    so their fields are None on every row — never 0."""
    if positions is None:
        return None
    risk_rows: dict = {}
    if isinstance(risk, dict):
        for r in risk.get("positions") or []:
            if isinstance(r, dict):
                risk_rows[(int(r.get("subaccount") or 0), str(r.get("market_ticker") or ""))] = r
    paid: dict[str, float] | None = None
    if funding is not None:
        paid = {}
        for f in funding:
            if isinstance(f, dict):
                amt = _usd(f.get("funding_amount"))
                t = str(f.get("market_ticker") or "")
                if amt is not None and t:
                    paid[t] = paid.get(t, 0.0) + amt
    out = []
    for p in positions:
        if not isinstance(p, dict):
            continue
        t = str(p.get("market_ticker") or "")
        q = _qty(p.get("position"))
        if not t or not q:
            continue
        sub = int(p.get("subaccount") or 0)
        r = risk_rows.get((sub, t)) if isinstance(risk, dict) else None
        portfolio = bool(p.get("is_portfolio") or (r or {}).get("is_portfolio"))
        mark = _price((r or {}).get("mark_price"))
        liq = None if portfolio else _price((r or {}).get("estimated_liquidation_price"))
        long = q > 0
        dist_pct = dist_usd = None
        if mark is not None and liq is not None:
            dist_pct = ((mark - liq) if long else (liq - mark)) / mark * 100
            dist_usd = abs(mark - liq) * abs(q)
        out.append({
            "ticker": t, "subaccount": sub,
            "side": "long" if long else "short",
            "contracts": abs(q),
            "entryPrice": _price(p.get("entry_price")),
            "markPrice": mark,
            "unrealizedPnlUsd": _usd(p.get("unrealized_pnl")),
            "feesUsd": _usd(p.get("fees")),
            "isPortfolio": portfolio,
            "marginUsedUsd": _usd(p.get("margin_used")),
            "roePct": _finite(p.get("roe")),
            "notionalUsd": _usd((r or {}).get("position_notional")),
            "maintenanceMarginUsd": None if portfolio else _usd((r or {}).get("maintenance_margin_required")),
            "leverage": None if portfolio else _finite((r or {}).get("position_leverage")),
            "liquidationPrice": liq,
            "liqDistancePct": dist_pct,
            "liqDistanceUsd": dist_usd,
            "nearLiquidation": dist_pct is not None and dist_pct < LIQ_WARN_PCT,
            "funding30dUsd": None if paid is None else round(paid.get(t, 0.0), 6),
        })
    return out


async def risk_view(env: str, *, force: bool = False) -> dict:
    """Live-only positions & risk (signed). The caller has already refused
    Paper; the signed layer refuses it again regardless (invariant 11)."""
    now = _mono()
    hit = _view_cache["risk"].get(env)
    if not force and hit and now - hit[0] < RISK_TTL_S:
        return hit[1]
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone.utc).date()
    start = (today - timedelta(days=MY_FUNDING_DAYS)).isoformat()

    async def _get(path, params=None):
        try:
            return await _signed_request("GET", path, params=params, pin_env=env), None
        except Exception as e:  # each section fails alone, with its reason
            return None, _err_text(e)

    (pos, pe), (risk, re_), (fund, fe) = await asyncio.gather(
        _get("/margin/positions"),
        _get("/margin/risk"),
        _get("/margin/funding_history", {"start_date": start, "end_date": today.isoformat()}),
    )
    positions = (pos.get("positions") if isinstance(pos, dict) else None) if pe is None else None
    if pe is None and positions is None:
        pe = "Kalshi's positions answer was malformed"
    risk_d = risk if (re_ is None and isinstance(risk, dict)) else None
    funding = None
    if fe is None and isinstance(fund, dict):
        funding = fund.get("funding_history", fund.get("payments"))
        if not isinstance(funding, list):
            funding, fe = None, "Kalshi's funding answer was malformed"
    view = {
        "available": True,
        "asOf": _now_ms(),
        "positions": shape_positions(positions, risk_d, funding),
        "account": None if risk_d is None else {
            "accountLeverage": _finite(risk_d.get("account_leverage")),
            "totalNotionalUsd": _usd(risk_d.get("total_position_notional")),
            "totalMaintenanceUsd": _usd(risk_d.get("total_maintenance_margin")),
        },
        "fundingDays": MY_FUNDING_DAYS,
        "liqWarnPct": LIQ_WARN_PCT,
        "errors": {"positions": pe, "risk": re_ if risk_d is None else None, "funding": fe},
    }
    _view_cache["risk"][env] = (now, view)
    return view
